"""Native picker contracts: conservative recommendation, no launch side effects."""

import copy
import json

import pytest

from subfleet import cli, compat, picker
from subfleet.capacity import build_view
from subfleet.client import DaemonUnavailable
from subfleet.policy import DEFAULT_POLICY_PATH, load_policy
from tests.caps import capped


NOW = "2026-09-20T16:00:00Z"
LATER = "2026-09-21T16:00:00Z"


@pytest.fixture
def policy():
    """The count caps of before 2026-09-27 (`tests/caps.py`): these cases rank
    lanes under them, and a policy may still set them."""
    return capped(load_policy(DEFAULT_POLICY_PATH))


def lane(name="codex-1", **kw):
    provider = name.split("-")[0]
    return {"lane_id": name, "provider": provider, "home": "/lanes/" + name,
            "account_key": provider + ":" + name, "label": name + "@example.org",
            "owner": "v2", "enabled": True, "desktop": False, **kw}


def reading(name="codex-1", used=.2, **kw):
    return {"lane_id": name, "scope": "account", "window": "seven_day",
            "utilization": used, "observed_at": NOW, "resets_at": LATER,
            "label": "provider", "source": "fixture", **kw}


def view(lanes=None, readings=None, **kw):
    return build_view(lanes or [lane()], readings if readings is not None else [reading()], now=NOW, **kw)


def test_codex_uses_weekly_reset_order_and_preserves_input(policy):
    """C-11.5: fresh distinct subscription accounts drain by weekly reset."""
    data = view([lane(), lane("codex-2")], [reading(), reading("codex-2", .8,
                resets_at="2026-09-20T20:00:00Z")])
    saved = copy.deepcopy((policy, data))
    result = picker.rank(policy, data)
    assert result["best"] == "/lanes/codex-2"
    assert [row["lane_id"] for row in result["ranked"]] == ["codex-2", "codex-1"]
    assert result["ranked"][0]["weekly_used_percent"] == 80
    assert result["ranked"][0]["five_hour_used_percent"] is None
    assert (policy, data) == saved
    assert result["advisory"] is True


@pytest.mark.parametrize("family,model", [("codex", "astra"), ("claude", "opus")])
def test_picker_and_daemon_agree_on_near_equal_resets(policy, family, model):
    """C-11.3, C-11.5: exact and unspecified model picks use the daemon's order."""
    from subfleet.scheduler import evaluate

    first, second = f"{family}-1", f"{family}-2"
    policy["reserve"]["models"] = []
    data = view([lane(first), lane(second)], [reading(first, .70, resets_at="2026-09-20T21:59:06Z"),
                                             reading(second, .01, resets_at="2026-09-20T22:05:09Z")])
    decision = evaluate(policy, data, {"pinned_model": model, "sandbox": "read-only"})
    expected = decision.evaluations[0]["candidates"]
    assert expected == [second, first]
    for requested in (model, None):
        result = picker.rank(policy, data, family=family, model=requested)
        assert [row["lane_id"] for row in result["ranked"]] == expected


def test_picker_and_why_explain_each_candidates_reserve_and_binding_window(policy, monkeypatch, capsys):
    """C-11.5: real decisions expose the scoped window that supplies the reset."""
    from dataclasses import asdict
    from subfleet.scheduler import evaluate

    policy["headroom_floor"] = 0
    model = policy["models"]["astra"]["id"]
    data = view([lane(), lane("codex-2")], [
        reading(used=.2),
        reading(used=.985, scope=model, resets_at="2026-09-20T20:00:00Z"),
        reading(used=.96, window="five_hour", observed_at="2026-09-20T15:59:30Z"),
        reading("codex-2", .4),
        reading("codex-2", .3, window="five_hour"),
    ])
    result = picker.rank(policy, data, model="astra")
    assert [row["lane_id"] for row in result["ranked"]] == ["codex-2", "codex-1"]
    detail = result["ranked"][1]
    assert detail["reserve_class"] == "weekly+five-hour"
    assert detail["weekly_scope"] == model
    assert detail["weekly_reset_at"] == "2026-09-20T20:00:00Z"
    assert detail["weekly_headroom"] == pytest.approx(.015)
    assert detail["five_hour_headroom"] == pytest.approx(.04)
    assert detail["reading_age_s"] == 30

    class Client:
        def call(self, op, args):
            return result

    monkeypatch.setattr(cli, "_client", lambda args: Client())
    assert cli.main(["pick", "--model", "astra", "--all"]) == 0
    captured = capsys.readouterr()
    assert captured.out == "/lanes/codex-2\n"
    for identity in ("codex-1", "codex-2"):
        assert f"{identity}: reserve=" in captured.err
    assert f"weekly-scope={model}" in captured.err
    assert "weekly-headroom=1.5% five-hour-headroom=4.0% reading-age=30.0s" in captured.err
    decision = json.loads(json.dumps(asdict(evaluate(policy, data,
        {"pinned_model": "astra", "sandbox": "read-only"}))))
    text = cli._format_decision(decision)
    assert "codex-1: reserve=weekly+five-hour" in text
    assert "codex-2: reserve=clear" in text
    assert "weekly-reset=2026-09-20T20:00:00Z" in text
    assert "reading-age=30.0s" in text


def test_unknown_model_picker_retains_each_models_scoped_evidence(policy):
    """An unspecified model still exposes each model's binding weekly bucket."""
    model = policy["models"]["terra"]["id"]
    data = view(readings=[reading(), reading(used=.7, scope=model,
                resets_at="2026-09-20T20:00:00Z")])
    detail = picker.rank(policy, data)["ranked"][0]
    assert detail["weekly_scope"] == model
    assert detail["weekly_headroom"] == pytest.approx(.3)
    assert detail["weekly_reset_at"] == "2026-09-20T20:00:00Z"
    assert detail["model_details"]["astra"]["weekly_scope"] == "account"
    assert detail["model_details"]["terra"]["weekly_scope"] == model


def test_unknown_model_picker_ranks_the_same_binding_evidence_it_displays(policy):
    """C-11.3, C-11.5: a later model's binding reset and reserve affect unknown-model order."""
    policy["headroom_floor"] = 0
    model = policy["models"]["terra"]["id"]
    data = view([lane(), lane("codex-2")], [reading(used=.1),
        reading(used=.9, scope=model, resets_at="2026-09-23T16:00:00Z"),
        reading("codex-2", .6, resets_at="2026-09-22T16:00:00Z")])
    assert picker.rank(policy, data, model="astra")["best"] == "/lanes/codex-1"
    result = picker.rank(policy, data)
    assert [row["lane_id"] for row in result["ranked"]] == ["codex-2", "codex-1"]
    assert result["ranked"][0]["weekly_reset_at"] < result["ranked"][1]["weekly_reset_at"]
    # A later model can also put an account under reserve despite an earlier reset.
    data["readings"][1].update(utilization=.99, resets_at=LATER)
    result = picker.rank(policy, data)
    assert [row["reserve_class"] for row in result["ranked"]] == ["clear", "weekly"]


def test_picker_keeps_admission_freshness_after_an_applicable_window_renews(policy):
    """Renewal uncertainty is a ranking preference, not a pick exclusion."""
    data = view(readings=[reading(), reading(used=.9, window="five_hour", resets_at=NOW)])
    assert [row["lane_id"] for row in picker.rank(policy, data)["ranked"]] == ["codex-1"]


@pytest.mark.parametrize("changes,reason", [
    ({"owner": "v1"}, "owner-v1"), ({"enabled": False}, "disabled"),
    ({"desktop": True}, "desktop"), ({"identity_status": "mismatch"}, "identity-mismatch"),
    ({"home": None}, "missing-home"), ({"home": "relative"}, "missing-home"),
])
def test_picker_preserves_lane_guards(policy, changes, reason):
    """C-10: the compatibility surface cannot bypass the scheduler's guards."""
    result = picker.rank(policy, view([lane(**changes)]))
    assert result["best"] is None
    assert reason in result["excluded"][0]["reasons"]


@pytest.mark.parametrize("readings", [[], [reading(label="admission-observed", utilization=None)],
    [reading(observed_at="2026-09-20T15:57:59Z")]])
def test_picker_requires_fresh_provider_evidence_without_probing(policy, readings):
    """C-9/C-11.4: a raw picker cannot satisfy a missing admission probe."""
    result = picker.rank(policy, view(readings=readings))
    assert result["best"] is None
    assert "fresh-usage-required" in result["excluded"][0]["reasons"]


def test_policy_ttl_and_headroom_floor_are_not_overridden(policy):
    """C-6.4/C-11: explicit picker knobs can tighten but not weaken policy."""
    policy["caps"]["reading_ttl_s"] = 20
    assert picker.rank(policy, view(readings=[reading(observed_at="2026-09-20T15:59:40Z")]))["best"]
    assert not picker.rank(policy, view(readings=[reading(observed_at="2026-09-20T15:59:39Z")]))["best"]
    assert not picker.rank(policy, view(readings=[reading(used=.96)]), min_headroom=0)["best"]
    assert not picker.rank(policy, view(readings=[reading(used=.8)]), min_headroom=25)["best"]


def test_live_and_quarantined_leases_block_raw_picker(policy):
    """C-5/C-6: a raw caller cannot share a lane with a retained writer."""
    data = view()
    data["lane_leases"] = [{"lease_key": "lane:codex-1:slot:0", "holder": "quarantined/a1"}]
    assert picker.rank(policy, data)["best"] is None
    data.pop("lane_leases")
    data["in_flight"] = {"codex-1": 1}
    assert picker.rank(policy, data)["best"] is None


def test_fleet_cap_and_probe_reservations_apply(policy):
    """C-6.4: even a free lane cannot evade active fleet reservations."""
    data = view()
    data["reserved_probes"] = policy["caps"]["max_active_attempts"]
    assert picker.rank(policy, data)["best"] is None
    data["reserved_probes"] = 0
    data["unavailable_lanes"] = {"codex-1": "probe:held"}
    assert picker.rank(policy, data)["best"] is None


def test_unknown_model_picker_skips_only_exclusively_resume_only_ids(policy):
    closed = {"lane_id": "codex-1", "scope": "nonexistent-id", "until_at": LATER, "released_at": None}
    data = view(closures=[closed])
    assert picker.rank(policy, data)["best"] is None  # unknown scope
    policy["models"]["nonexistent-old"] = {"provider": "codex", "id": closed["scope"], "resume_only": True}
    assert picker.rank(policy, data)["best"]
    policy["models"]["nonexistent-new"] = {"provider": "codex", "id": closed["scope"]}
    assert picker.rank(policy, data)["best"] is None


def test_exact_model_keeps_unrelated_closure_out_but_unknown_model_is_conservative(policy):
    """C-11.2: exact scope is honored; unknown caller model cannot evade a closure."""
    closed = {"lane_id": "codex-1", "scope": policy["models"]["terra"]["id"],
              "until_at": LATER, "released_at": None}
    data = view(closures=[closed])
    assert picker.rank(policy, data, model="astra")["best"]
    assert picker.rank(policy, data, model="terra")["best"] is None
    assert picker.rank(policy, data)["best"] is None


def test_claude_email_exact_model_reserve_and_exclusion(policy):
    """C-11.7: no operator reserve authorization is inherited by a picker."""
    data = view([lane("claude-1")], [reading("claude-1")])
    assert picker.rank(policy, data, family="claude", model="fable")["best"] == "claude-1@example.org"
    assert picker.rank(policy, data, family="claude", model="opus")["best"] is None
    assert picker.rank(policy, data, family="claude")["best"] is None
    assert picker.rank(policy, data, family="claude", model="fable",
                       exclusions=["claude-1@example.org"])["best"] is None


def test_reserve_slack_requiring_probe_is_not_a_raw_pick(policy):
    """C-11.4: scoped closure evidence may require supervised admission."""
    data = view([lane("claude-1")], [reading("claude-1")], closures=[{
        "lane_id": "claude-1", "scope": policy["models"]["fable"]["id"],
        "reason": "provider-limit", "clock_source": "reported", "until_at": LATER,
    }])
    result = picker.rank(policy, data, family="claude", model="opus")
    assert result["best"] is None
    assert "admission-probe-required" in result["excluded"][0]["reasons"]


def test_matched_stream_windows_can_measure_real_opus_reserve_slack(policy):
    """C-11.7: same-event shared/Fable measurements need no unknown-quota waiver."""
    data = view([lane("claude-1")], [
        reading("claude-1", .2, source="rate_limit_event", attempt_id="old/a1"),
        reading("claude-1", .95, source="rate_limit_event", attempt_id="old/a1",
                scope=policy["models"]["fable"]["id"]),
    ])
    result = picker.rank(policy, data, family="claude", model="opus")
    assert result["best"] == "claude-1@example.org"
    assert result["ranked"][0]["weekly_used_percent"] == 20


def test_aliases_and_duplicate_accounts(policy):
    """C-1.4/C-11.2: repeated homes cannot create another account's capacity."""
    data = view([lane(), lane("codex-2", account_key="codex:codex-1")],
                [reading(), reading("codex-2")])
    result = picker.rank(policy, data, model="gpt-6-astra")
    assert len(result["ranked"]) == 1
    assert result["excluded"][0]["verdict"] == "duplicate-account"


def test_case_insensitive_claude_email_aliases_are_ambiguous(policy):
    """C-1.4: the email-only shell contract cannot distinguish case aliases."""
    data = view([lane("claude-1", label="Person@example.org"),
                 lane("claude-2", label="person@EXAMPLE.org")],
                [reading("claude-1"), reading("claude-2")])
    result = picker.rank(policy, data, family="claude", model="fable")
    assert result["best"] is None
    assert all("ambiguous-email" in row["reasons"] for row in result["excluded"])


@pytest.mark.parametrize("kwargs", [{"family": "other"}, {"model": ""}, {"model": "opus"},
    {"min_headroom": -1}, {"min_headroom": 101}, {"min_headroom": float("nan")},
    {"min_headroom": True}, {"exclusions": "codex-1"}])
def test_bad_picker_arguments_refuse(policy, kwargs):
    """C-16: malformed direct picker requests cannot relax admission."""
    with pytest.raises(ValueError):
        picker.rank(policy, view(), **kwargs)


def test_cli_preserves_path_json_and_no_candidate_exit(policy, monkeypatch, capsys):
    """Plan amendment 1: the PATH shim gets one path and rc0, or rc1."""
    result = picker.rank(policy, view([lane(), lane("codex-2")], [reading(), reading("codex-2")]))
    calls = []
    class Client:
        def call(self, op, args):
            calls.append((op, args))
            return result
    monkeypatch.setattr(cli, "_client", lambda args: Client())
    assert compat.dispatch(["pick", "codex", "--cached"], env={}) == 0
    assert capsys.readouterr().out == "/lanes/codex-1\n"
    assert calls == [("pick", {"family": "codex", "model": None, "exclusions": [], "min_headroom": None})]
    assert cli.main(["pick", "--json"]) == 0
    captured = capsys.readouterr()
    assert not captured.err
    assert len(json.loads(captured.out)["ranked"]) == 1
    assert cli.main(["pick", "--json", "--all"]) == 0
    assert len(json.loads(capsys.readouterr().out)["ranked"]) == 2
    result.update(best=None, ranked=[])
    assert cli.main(["pick", "--json"]) == 1
    assert json.loads(capsys.readouterr().out)["best"] is None


def test_cli_never_falls_back_to_v1_when_daemon_is_down(monkeypatch, capsys):
    """C-17.5: picker unavailability cannot dispatch through a different owner."""
    class Client:
        def call(self, *args):
            raise DaemonUnavailable("not running")
    monkeypatch.setattr(cli, "_client", lambda args: Client())
    monkeypatch.setattr(compat, "v1_binary", lambda: pytest.fail("v1 fallback"))
    assert compat.dispatch(["pick", "codex"], env={}) == 69
    assert not capsys.readouterr().out


@pytest.mark.parametrize("raw", [{"OPENAI_API_KEY": "fake-secret"}, {"CODEX_API_KEY": "fake-secret"},
    {"auth_mode": "api_key"}, {"auth_mode": "API-KEY"},
    {"tokens": {"account_id": "subscription"}, "OPENAI_API_KEY": "fake-secret"}])
def test_native_api_lane_check_refuses_all_known_key_forms(tmp_path, monkeypatch, capsys, raw):
    """C-10.2: explicit/mixed API homes refuse even with the v1 override."""
    (tmp_path / "auth.json").write_text(json.dumps(raw))
    monkeypatch.setenv("SUBFLEET_ALLOW_API_LANE", "1")
    monkeypatch.setattr(compat, "v1_binary", lambda: pytest.fail("v1 fallback"))
    assert compat.dispatch(["_api-lane-check", str(tmp_path)], env={}) == 7
    captured = capsys.readouterr()
    assert not captured.out and "legacy" in captured.err
    assert "fake-secret" not in captured.err


def test_native_api_lane_check_is_silent_for_subscription_and_unknown(tmp_path, capsys):
    """Plan amendment 1: API classification is not a provider login probe."""
    assert cli.main(["_api-lane-check", str(tmp_path)]) == 0
    assert capsys.readouterr() == ("", "")
    (tmp_path / "auth.json").write_text(json.dumps({"tokens": {"account_id": "example"}}))
    assert cli.main(["_api-lane-check", str(tmp_path)]) == 0
    assert capsys.readouterr() == ("", "")
