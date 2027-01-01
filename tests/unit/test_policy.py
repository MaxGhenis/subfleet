"""Routing policy data validation and compatibility names (C-11.1)."""

import hashlib
import json
import tempfile
from pathlib import Path

import pytest
from hypothesis import given, settings, strategies as st

from subfleet.contracts import DEFAULT_CAPS, HEADROOM_FLOOR, READING_TTL_S, Exit
from subfleet.policy import (
    DEFAULT_POLICY_PATH, PolicyError, admission_settings, default_model, flatten_chain, load_policy,
    policy_hash, resolve_model, review_family_defaults, routing_chain,
)


@pytest.fixture
def policy_data():
    return json.loads(DEFAULT_POLICY_PATH.read_bytes())


def write_policy(tmp_path, value):
    path = tmp_path / "custom-policy.json"
    path.write_text(json.dumps(value), encoding="utf-8")
    return path


@pytest.mark.parametrize("alias,old_id,current_id", [
    ("opus", "claude-opus-5-5", "claude-opus-5-6"),
    ("sonnet", "claude-sonnet-5", "claude-sonnet-5-6"),
    ("sonnet", "claude-sonnet-5-5", "claude-sonnet-5-6"),
    ("haiku", "claude-haiku-4-5-20251001", "claude-haiku-5-5"),
])
def test_shipped_claude_pins_select_current_model(alias, old_id, current_id):
    """C-17.2: all three spellings of a fresh -m pin reach the same policy entry."""
    from subfleet import cli
    from subfleet.daemon import _pinned_model

    policy = load_policy(DEFAULT_POLICY_PATH)
    parser = cli.build_parser()
    for pin in (alias, old_id, current_id):
        args = parser.parse_args(["run", "-m", pin])
        cli._apply_deprecations(args)
        short = _pinned_model(policy, args.m)
        assert (short, policy["models"][short]["id"]) == (alias, current_id)


@pytest.mark.parametrize("alias,legacy,old_id", [
    ("fable", "fable51_resume", "claude-fable-5-1"),
    ("opus", "opus55_resume", "claude-opus-5-5"),
    ("sonnet", "sonnet55_resume", "claude-sonnet-5-5"),
])
def test_shipped_resume_is_excluded_from_fresh_choices(alias, legacy, old_id):
    from subfleet.conversations.service import policy_model
    from subfleet.daemon import _resume_pin
    from subfleet.scheduler import _higher_model_scopes

    policy = load_policy(DEFAULT_POLICY_PATH)
    assert policy["models"][legacy] == {**policy["models"][alias], "id": old_id, "resume_only": True}
    assert resolve_model(policy, old_id, note=False) == alias
    assert _resume_pin(policy, alias, old_id) == legacy
    for suffix in ("", "[1m]"):
        assert policy_model(policy, "claude", old_id + suffix, continuation=True) == legacy
    assert all(legacy not in flatten_chain(chain) for chain in policy["chains"].values())
    assert legacy not in review_family_defaults(policy).values()
    assert default_model(policy, "claude") == "opus"
    assert old_id not in _higher_model_scopes(policy, "haiku")
    assert policy["models"]["fable"]["id"] in _higher_model_scopes(policy, "opus")


def test_unavailable_builtin_reviewers_are_skipped(tmp_path, policy_data):
    policy_data.pop("review_family_defaults")
    policy_data["chains"] = {"review": [["astra", "sonnet"]] * len(policy_data["tiers"])}
    for name in ("sol62", "opus"):
        policy_data["models"][name]["resume_only"] = True
    policy_data["retired"].pop("sol")
    policy_data["retired"].pop("claude-opus-5-5")
    policy_data["permissions"] = {"*": "read-only"}
    policy = load_policy(write_policy(tmp_path, policy_data))
    assert review_family_defaults(policy) == {"claude": None, "codex": None}
    assert routing_chain(policy, "review", caller_family="claude") == ["astra"]
    assert routing_chain(policy, "review", caller_family="codex") == ["sonnet"]


@settings(deadline=None, max_examples=100)
@given(st.lists(st.tuples(st.sampled_from(["nonexistent-id-a", "nonexistent-id-b"]), st.booleans()),
                min_size=1, max_size=4), st.booleans())
def test_model_identity_for_small_policies(entries, alias):
    """C-11.11: shared IDs, a retired ID and every possible short-name hint."""
    from subfleet import refusals
    from subfleet.adapters.base import AdapterError
    from subfleet.conversations.service import policy_model
    from subfleet.daemon import _resume_pin

    models = {f"nonexistent-{index}": {"id": model_id, "provider": "claude", "resume_only": legacy}
              for index, (model_id, legacy) in enumerate(entries)}
    ordinary = [name for name, entry in models.items() if not entry["resume_only"]]
    retired = {"nonexistent-id-a": ordinary[-1]} if alias and ordinary else {}
    policy = {"models": models, "retired": retired}
    for pin in {*models, *retired, *(entry["id"] for entry in models.values())}:
        short = resolve_model(policy, pin, note=False)
        assert policy_model(policy, "claude", pin + "[1m]") == short
        stored = policy_model(policy, "claude", pin + "[1m]", continuation=True)
        matches = [name for name in models if models[name]["id"] == pin]
        assert stored == next((name for name in matches if name in ordinary), matches[0] if matches else short)
        expected = (pin if pin in models else retired.get(pin)
                    or next((name for name in ordinary if models[name]["id"] == pin), None))
        try:
            refusals.check_fresh_model(policy, short)
        except AdapterError as exc:
            assert exc.reason == "resume-only-model" and expected not in ordinary
        else:
            assert short == expected and short in ordinary
    for source in ("nonexistent-id-a", "nonexistent-id-b"):
        matches = [name for name in models if models[name]["id"] == source]
        for hint in (None, *models, *retired):
            if not matches:
                with pytest.raises(AdapterError, match=source):
                    _resume_pin(policy, hint, source)
                continue
            short = _resume_pin(policy, hint, source)
            assert models[short]["id"] == source
            if any(name in ordinary for name in matches):
                assert short in ordinary


@pytest.mark.parametrize("value", [None, 0, 1, "false", [], {}])
def test_resume_only_requires_a_boolean(tmp_path, policy_data, value):
    policy_data["models"]["astra"]["resume_only"] = value
    with pytest.raises(PolicyError) as error:
        load_policy(write_policy(tmp_path, policy_data))
    assert error.value.key == "models.astra.resume_only"


@pytest.mark.parametrize("key", ["chains.lookup[0]", "chains.review[3][1]",
                                 "review_family_defaults.claude", "retired.nonexistent"])
def test_resume_only_cannot_be_a_route(tmp_path, policy_data, key):
    name = "nonexistent-legacy"
    model = policy_data["models"][name] = {"provider": "codex", "id": "nonexistent-model-id"}
    if key == "chains.lookup[0]":
        policy_data["chains"]["lookup"][0] = name
    elif key == "chains.review[3][1]":
        policy_data["chains"]["review"][3] = ["astra", name]
    elif key == "review_family_defaults.claude":
        policy_data["review_family_defaults"]["claude"] = name
    else:
        policy_data["retired"]["nonexistent"] = name
    for flag in (None, False):
        if flag is not None:
            model["resume_only"] = flag
        assert resolve_model(load_policy(write_policy(tmp_path, policy_data)), model["id"]) == name
    model["resume_only"] = True
    with pytest.raises(PolicyError, match="resume.only") as error:
        load_policy(write_policy(tmp_path, policy_data))
    assert error.value.key == key


def test_mirror_ultracode_default_is_opt_in(tmp_path, policy_data):
    """C-23.28: shipped and omitted settings both leave sessions alone."""
    key = "mirror_ultracode_default"
    assert policy_data["sessions"].pop(key) is False
    assert load_policy(write_policy(tmp_path, policy_data))["sessions"][key] is False
    for mode in (True, False, "off"):
        policy_data["sessions"][key] = mode
        assert load_policy(write_policy(tmp_path, policy_data))["sessions"][key] == mode


@pytest.mark.parametrize("value", ["on", "false", 0, 1, None, [], {}])
def test_invalid_mirror_ultracode_default_names_key_and_choices(tmp_path, policy_data, value):
    """C-23.28: only booleans and the literal string "off" are valid."""
    policy_data["sessions"]["mirror_ultracode_default"] = value
    with pytest.raises(PolicyError, match='must be true, false, or "off"') as caught:
        load_policy(write_policy(tmp_path, policy_data))
    assert caught.value.key == "sessions.mirror_ultracode_default"


#: D-PROBE-DEADLINE1 r2: what the loader says for every refused `probe_deadline_s`.
WHOLE_SECONDS = "must be a whole number of seconds from 1 to 900"


@pytest.mark.parametrize("value", [0, -1, True, False, "180", float("nan"), None,
                                   float("inf"), float("-inf"), 901, 10**1000,
                                   0.5, 1.25, 1/3, 0.999, 900.5, 1.0, 180.0, 900.0])
def test_probe_deadline_rejects_invalid_seconds(tmp_path, policy_data, value):
    """D-PROBE-DEADLINE1: a whole number of seconds, 1 to 900; every float is refused,
    integral ones too, because a durable deadline is compared at whole seconds (#269 r1, P2)."""
    policy_data["admission"]["probe_deadline_s"] = value
    with pytest.raises(PolicyError) as caught:
        load_policy(write_policy(tmp_path, policy_data))
    assert caught.value.key == "admission.probe_deadline_s"
    assert str(caught.value).endswith(f"admission.probe_deadline_s: {WHOLE_SECONDS}")


@pytest.mark.parametrize("value", [1, 2, 59, 60, 180, 899, 900])
def test_probe_deadline_accepts_whole_seconds_from_1_through_900(tmp_path, policy_data, value):
    policy_data["admission"]["probe_deadline_s"] = value
    loaded = load_policy(write_policy(tmp_path, policy_data))
    assert loaded["admission"]["probe_deadline_s"] == value
    assert type(loaded["admission"]["probe_deadline_s"]) is int


@settings(max_examples=150, deadline=None, derandomize=True, database=None)
@given(value=st.one_of(st.integers(-2000, 2000), st.integers(), st.booleans(), st.floats(), st.none(),
                       st.text(max_size=4), st.integers(1, 900).map(float)))
def test_probe_deadline_loads_exactly_the_whole_seconds_from_1_to_900(value):
    """D-PROBE-DEADLINE1: the loader keeps exactly the `int` values 1 to 900, never a bool or
    a float (integral ones included), and refuses everything else naming the key."""
    data = json.loads(DEFAULT_POLICY_PATH.read_bytes())
    data["admission"]["probe_deadline_s"] = value
    whole = isinstance(value, int) and not isinstance(value, bool) and 1 <= value <= 900
    with tempfile.TemporaryDirectory(prefix="probe-deadline-") as tmp:
        path = write_policy(Path(tmp), data)
        if whole:
            assert load_policy(path)["admission"]["probe_deadline_s"] == value
        else:
            with pytest.raises(PolicyError) as caught:
                load_policy(path)
            assert (caught.value.key, str(caught.value).rsplit(": ", 1)[-1]) == (
                "admission.probe_deadline_s", WHOLE_SECONDS)


def test_default_probe_age_preserves_the_shipped_decision_and_signature(policy_data):
    from subfleet import scheduler

    policy = load_policy(DEFAULT_POLICY_PATH)
    assert policy["admission"]["probe_reading_age_s"] is None
    legacy = {**policy, "admission": policy_data["admission"],
              "_policy_hash": "b25915f388ad03a95e5eca10a22b837add47db45d0edbe9c918cb09663ee6448"}
    view = {"now": "2026-12-15T12:00:00Z", "lanes": []}
    job = {"pinned_model": "astra", "sandbox": "workspace-write"}
    before = scheduler.evaluate(legacy, view, job)
    current = scheduler.evaluate(policy, view, job)
    assert current == before
    assert scheduler.verdict_signature(current) == scheduler.verdict_signature(before)
    assert "probe_reading_age_s" not in policy_data["admission"]


@pytest.mark.parametrize("ttl,age", [(120, None), (120, 120), (120, 1800), (90, 90), (3600, 3600), (3601, None)])
def test_probe_reading_age_uses_the_policys_ttl(tmp_path, policy_data, ttl, age):
    policy_data["caps"]["reading_ttl_s"] = ttl
    policy_data["admission"]["probe_reading_age_s"] = age
    assert load_policy(write_policy(tmp_path, policy_data))["admission"]["probe_reading_age_s"] == age


@pytest.mark.parametrize("ttl,age", [(120, 0), (120, 119), (1801, 1800), (120, 3601),
                                     (120, 1800.0), (1, True), (120, "1800")])
def test_probe_reading_age_refuses_invalid_seconds(tmp_path, policy_data, ttl, age):
    policy_data["caps"]["reading_ttl_s"] = ttl
    policy_data["admission"]["probe_reading_age_s"] = age
    with pytest.raises(PolicyError) as caught:
        load_policy(write_policy(tmp_path, policy_data))
    assert caught.value.key == "admission.probe_reading_age_s"


def test_probe_deadline_defaults_in_bundled_loaded_and_raw_policies(tmp_path, policy_data):
    assert policy_data["admission"]["probe_deadline_s"] == 180
    for admission in ({}, None):
        if admission is None:
            policy_data.pop("admission")
        else:
            policy_data["admission"] = admission
        assert admission_settings(policy_data)["probe_deadline_s"] == 180
        assert load_policy(write_policy(tmp_path, policy_data))["admission"]["probe_deadline_s"] == 180


@pytest.mark.parametrize("key", [
    "tiers", "chains", "fallback", "permissions", "models", "retired",
    "desktop_login", "caps", "reset_credits",
])
def test_missing_required_key_names_file_and_key(tmp_path, policy_data, key):
    """C-11.1: each required routing key fails with its policy file and key."""
    del policy_data[key]
    path = write_policy(tmp_path, policy_data)
    with pytest.raises(PolicyError) as caught:
        load_policy(path)
    assert str(path) in str(caught.value)
    assert caught.value.key == key
    assert caught.value.code == Exit.INVALID_INPUT


@pytest.mark.parametrize("key,value,error_key", [
    ("tiers", "standard", "tiers"),
    ("tiers", [], "tiers"),
    ("tiers", ["standard", "standard"], "tiers[1]"),
    ("tiers", ["standard", []], "tiers[1]"),
    ("tiers", [" "], "tiers[0]"),
    ("models", [], "models"),
    ("models", {}, "models"),
    ("models.opus", "claude-opus-5", "models.opus"),
    ("models.opus.provider", "other", "models.opus.provider"),
    ("models.opus.provider", [], "models.opus.provider"),
    ("models.opus.id", "", "models.opus.id"),
    ("models.opus.effort", None, "models.opus.effort"),
    ("models.opus.scope", [], "models.opus.scope"),
    ("models.opus.priority", -1, "models.opus.priority"),
    ("models.opus.priority", True, "models.opus.priority"),
    ("models.opus.priority", "3", "models.opus.priority"),
    ("chains", [], "chains"),
    ("chains", {}, "chains"),
    ("chains.research", ["opus"], "chains.research"),
    ("chains.research", ["haiku", "sonnet", "typo", "astra"], "chains.research[2]"),
    ("chains.research", ["haiku", "sonnet", [], "astra"], "chains.research[2]"),
    ("chains.research", ["haiku", "sonnet", "sol", "astra"], "chains.research[2]"),
    ("fallback", "downward", "fallback"),
    ("desktop_login", "sometimes", "desktop_login"),
    ("permissions", [], "permissions"),
    ("permissions", {}, "permissions.lookup"),
    ("permissions.build", "danger-full-access", "permissions.build"),
    ("permissions.typo", "read-only", "permissions.typo"),
    ("retired", [], "retired"),
    ("retired.sol", "typo", "retired.sol"),
    ("retired.sol", [], "retired.sol"),
    ("retired.opus", "astra", "retired.opus"),
    ("caps", [], "caps"),
    ("caps.max_active_attempts", 0, "caps.max_active_attempts"),
    ("caps.max_active_attempts_per_parent", -1, "caps.max_active_attempts_per_parent"),
    ("caps.reading_ttl_s", True, "caps.reading_ttl_s"),
    ("caps.max_in_flight_unmeasured", 1.5, "caps.max_in_flight_unmeasured"),
    ("caps.max_tokens_observed", False, "caps.max_tokens_observed"),
    ("caps.workspace_git_timeout_s", 0, "caps.workspace_git_timeout_s"),
    ("caps.worktree_add_timeout_s", 2.5, "caps.worktree_add_timeout_s"),
    ("caps.workspace_retry_max", -1, "caps.workspace_retry_max"),
    ("headroom_floor", -0.1, "headroom_floor"),
    ("headroom_floor", 1.1, "headroom_floor"),
    ("headroom_floor", True, "headroom_floor"),
    ("headroom_floor", float("nan"), "headroom_floor"),
    ("reset_credits", [], "reset_credits"),
    ("reset_credits", {}, "reset_credits.enabled"),
    ("reset_credits.enabled", "true", "reset_credits.enabled"),
    ("reset_credits.headroom_floor_pct", 101, "reset_credits.headroom_floor_pct"),
    ("reset_credits.headroom_floor_pct", float("inf"), "reset_credits.headroom_floor_pct"),
    ("reset_credits.min_interval_min", 0, "reset_credits.min_interval_min"),
    ("reset_credits.min_interval_min", False, "reset_credits.min_interval_min"),
    ("network", [], "network"),
    ("network.codex_workspace_write", "yes", "network.codex_workspace_write"),
    ("network.claude", True, "network.claude"),
])
def test_invalid_nested_shape_names_exact_key(tmp_path, policy_data, key, value, error_key):
    """C-11.1, C-6.4, C-11.3: malformed routing fields fail before admission."""
    parts = key.split(".")
    parent = policy_data
    for part in parts[:-1]:
        parent = parent[part]
    parent[parts[-1]] = value
    path = write_policy(tmp_path, policy_data)
    with pytest.raises(PolicyError) as caught:
        load_policy(path)
    assert caught.value.key == error_key
    assert str(path) in str(caught.value)
    assert error_key in str(caught.value)
    assert isinstance(caught.value, ValueError)


@pytest.mark.parametrize("raw", [b"[]", b"null", b'{"tiers":', b"\xff"])
def test_invalid_json_document_names_file_and_root(tmp_path, raw):
    """C-11.1: malformed JSON or a non-object root is an exit-2 policy error."""
    path = tmp_path / "bad-policy.json"
    path.write_bytes(raw)
    with pytest.raises(PolicyError) as caught:
        load_policy(path)
    assert caught.value.key == "$"
    assert str(path) in str(caught.value)
    assert caught.value.code == Exit.INVALID_INPUT


def test_unreadable_policy_names_file(tmp_path):
    """C-11.1: an unreadable policy reports its file as invalid input."""
    path = tmp_path / "absent-policy.json"
    with pytest.raises(PolicyError, match="absent-policy.json"):
        load_policy(path)


def test_defaults_preserve_optional_caps_and_floor(tmp_path, policy_data):
    """C-6.4, C-11.1, C-11.3: omitted cap fields and floor use contract defaults."""
    policy_data["caps"] = {"max_active_attempts_per_parent": 2}
    policy = load_policy(write_policy(tmp_path, policy_data))
    assert all(policy["caps"][key] == value for key, value in DEFAULT_CAPS.items()
               if key != "max_active_attempts_per_parent")
    assert policy["caps"]["reading_ttl_s"] == READING_TTL_S
    assert policy["caps"]["max_tokens_observed"] is None
    assert policy["caps"]["max_active_attempts_per_parent"] == 2
    assert policy["headroom_floor"] == HEADROOM_FLOOR


def test_c6_8_workspace_caps_default_and_follow_the_policy_file(tmp_path, policy_data):
    """C-6.8 the git caps are policy data: 60 s, 180 s and 8 retries unless the file says otherwise."""
    policy_data["caps"].pop("workspace_git_timeout_s", None)
    caps = load_policy(write_policy(tmp_path, policy_data))["caps"]
    assert (caps["workspace_git_timeout_s"], caps["worktree_add_timeout_s"], caps["workspace_retry_max"]) == (60, 180, 8)
    policy_data["caps"].update(workspace_git_timeout_s=300, workspace_retry_max=20)
    caps = load_policy(write_policy(tmp_path, policy_data))["caps"]
    assert (caps["workspace_git_timeout_s"], caps["worktree_add_timeout_s"], caps["workspace_retry_max"]) == (300, 180, 20)


def test_hash_is_stable_and_uses_exact_file_bytes(tmp_path, policy_data):
    """C-11.1: repeated loads keep exact-byte SHA-256, including whitespace."""
    path = write_policy(tmp_path, policy_data)
    raw = path.read_bytes()
    digest = hashlib.sha256(raw).hexdigest()
    first, second = load_policy(path), load_policy(path)
    assert first == second
    assert policy_hash(path) == first["_policy_hash"] == digest
    assert first["_policy_path"] == str(path)
    assert path.read_bytes() == raw
    path.write_bytes(raw + b"\n")
    assert policy_hash(path) != digest
    assert load_policy(path)["_policy_hash"] == policy_hash(path)


@pytest.mark.parametrize("configured", [None, 30, 300])
def test_probe_cadence_defaults_below_ttl_without_overriding_config(tmp_path, policy_data, configured):
    """C-18.1: the 60 s default fits TTL120; explicit polling intervals remain policy."""
    assert policy_data["timers"]["probe_interval_s"] == 60
    assert policy_data["caps"]["reading_ttl_s"] == 120
    if configured is None:
        policy_data.pop("timers")
    else:
        policy_data["timers"]["probe_interval_s"] = configured
    policy = load_policy(write_policy(tmp_path, policy_data))
    assert policy["timers"]["probe_interval_s"] == (60 if configured is None else configured)
    assert policy["caps"]["reading_ttl_s"] == 120


def test_reset_credit_listing_interval_defaults_and_validates(tmp_path, policy_data):
    key = "reset_credit_listing_interval_s"
    timers = policy_data["timers"]
    timers.pop(key, None)
    assert load_policy(write_policy(tmp_path, policy_data))["timers"][key] == 600

    timers[key] = 0
    assert load_policy(write_policy(tmp_path, policy_data))["timers"][key] == 0

    for value in (True, float("nan"), -1):
        timers[key] = value
        with pytest.raises(PolicyError) as caught:
            load_policy(write_policy(tmp_path, policy_data))
        assert caught.value.key == f"timers.{key}"


def test_serialized_metadata_cannot_override_file_hash(tmp_path, policy_data):
    """C-11.1: policy provenance always describes the bytes actually loaded."""
    policy_data.update(_policy_hash="spoofed", _policy_path="wrong.json")
    path = write_policy(tmp_path, policy_data)
    loaded = load_policy(path)
    assert loaded["_policy_hash"] == policy_hash(path)
    assert loaded["_policy_path"] == str(path)


def test_retired_sol_alias_resolves_to_sol62_with_note(capsys):
    """C-11.1: the shipped policy resolves the retired sol alias to Sol 6.2 with a stderr note."""
    policy = load_policy(DEFAULT_POLICY_PATH)
    assert resolve_model(policy, "sol") == "sol62"
    captured = capsys.readouterr()
    assert not captured.out
    assert "retired" in captured.err and "sol" in captured.err and "sol62" in captured.err


@pytest.mark.parametrize("name", ["astra", "gpt-6-astra"])
def test_current_name_and_exact_id_resolve_without_note(name, capsys):
    """C-11.1, C-11.2: current names and exact ids preserve model pins silently."""
    assert resolve_model(load_policy(DEFAULT_POLICY_PATH), name) == "astra"
    assert not capsys.readouterr().err


def test_retired_note_can_be_suppressed_for_repeat_evaluations(capsys):
    """C-11.1: reevaluation may suppress a retired alias note already emitted."""
    assert resolve_model(load_policy(DEFAULT_POLICY_PATH), "sol", note=False) == "sol62"
    assert not capsys.readouterr().err


@pytest.mark.parametrize("name", ["typo", "", None, []])
def test_unknown_model_is_exit_two_naming_input_key(name):
    """C-11.1, C-17.3: an unknown model is exit 2 and names the model input key."""
    policy = load_policy(DEFAULT_POLICY_PATH)
    with pytest.raises(PolicyError) as caught:
        resolve_model(policy, name, key="job.pinned_model")
    assert caught.value.code == Exit.INVALID_INPUT
    assert caught.value.key == "job.pinned_model"
    assert str(DEFAULT_POLICY_PATH) in str(caught.value)
    assert "unknown model" in str(caught.value)


def test_conversation_and_retention_sections_default_and_follow_the_policy_file(tmp_path, policy_data):
    """C-30.1, C-25.4, C-26.9, C-8.4, C-26.12: the catalog interval, compaction
    thresholds, approval wait and both retention budgets are policy data."""
    from subfleet.policy import CONVERSATION_DEFAULTS, RETENTION_DEFAULTS
    policy_data.pop("conversations", None)
    policy_data.pop("retention", None)
    policy = load_policy(write_policy(tmp_path, policy_data))
    assert policy["conversations"] == CONVERSATION_DEFAULTS
    assert policy["conversations"]["catalog_interval_s"] == 60
    assert policy["retention"] == RETENTION_DEFAULTS
    assert (policy["retention"]["jobs"], policy["retention"]["bytes"]) == (500, 2 * 1024 ** 3)
    assert (policy["retention"]["turn_jobs"], policy["retention"]["turn_bytes"],
            policy["retention"]["turn_keep_days"]) == (2000, 4 * 1024 ** 3, 14)
    assert policy["retention"]["remote_less_history_bytes"] == 64 * 1024 ** 2      # d635 N1
    assert policy["retention"]["notice_keep_days"] == 7                             # D-NOTICE-KEEP1
    policy_data["conversations"] = {"catalog_interval_s": 0, "compact_after_s": 0}
    policy_data["retention"] = {"turn_jobs": 50, "turn_keep_days": 0, "notice_keep_days": 0}
    policy = load_policy(write_policy(tmp_path, policy_data))
    assert policy["conversations"]["catalog_interval_s"] == 0 and policy["conversations"]["compact_after_s"] == 0
    assert policy["conversations"]["approval_wait_s"] is None
    assert policy["retention"]["turn_jobs"] == 50 and policy["retention"]["turn_keep_days"] == 0
    assert policy["retention"]["notice_keep_days"] == 0                             # 0: for ever
    policy_data["retention"] = {"notice_keep_days": 2.5}
    assert load_policy(write_policy(tmp_path, policy_data))["retention"]["notice_keep_days"] == 2.5
    assert policy["retention"]["jobs"] == 500


@pytest.mark.parametrize("section, key, value", [
    ("conversations", "catalog_interval_s", -5),
    ("conversations", "catalog_interval_s", True),
    ("conversations", "compact_after_s", -1),
    ("conversations", "compact_per_tick", 2.5),
    ("retention", "turn_jobs", 0),
    ("retention", "bytes", "2GiB"),
    ("retention", "turn_keep_days", -1),
    ("retention", "notice_keep_days", -1),
    ("retention", "notice_keep_days", True),
    ("retention", "notice_keep_days", "7"),
    ("retention", "remote_less_history_bytes", -1),
    ("retention", "remote_less_history_bytes", 1.5),
])
def test_conversation_and_retention_values_are_validated(tmp_path, policy_data, section, key, value):
    """C-11.1: a bad value names its section and key; zero only where it means none."""
    policy_data[section] = {key: value}
    with pytest.raises(PolicyError, match=f"{section}.{key}"):
        load_policy(write_policy(tmp_path, policy_data))


def test_a_section_that_is_not_an_object_is_refused(tmp_path, policy_data):
    """C-11.1: `conversations` and `retention` are objects."""
    for section in ("conversations", "retention"):
        data = {**policy_data, section: [1]}
        with pytest.raises(PolicyError, match=section):
            load_policy(write_policy(tmp_path, data))


def test_d260_the_shipped_policy_lets_writable_codex_jobs_reach_the_network():
    assert load_policy(DEFAULT_POLICY_PATH)["network"] == {"codex_workspace_write": True}


def test_conversation_clocks_default_and_follow_the_policy_file(tmp_path, policy_data):
    """C-24.7, C-26.5, C-26.9: a policy without `conversations` gets the runner's
    defaults (10, 20, 30 and 135 s, approvals unlimited); a supplied section is kept
    and reaches the turn runner's clocks."""
    from subfleet.conversations.runner import Clocks

    del policy_data["conversations"]
    loaded = load_policy(write_policy(tmp_path, policy_data))
    clocks = ("approval_wait_s", "stop_sigint_after_s", "stop_close_after_s", "stop_contain_after_s", "after_result_s")
    assert {k: loaded["conversations"][k] for k in clocks} == {
        "approval_wait_s": None, "stop_sigint_after_s": 10, "stop_close_after_s": 20,
        "stop_contain_after_s": 30, "after_result_s": 135}
    assert Clocks.from_policy(loaded) == Clocks()
    policy_data["conversations"] = {"stop_sigint_after_s": 0.5, "stop_close_after_s": 1.5,
                                    "stop_contain_after_s": 2.5, "after_result_s": 4}
    loaded = load_policy(write_policy(tmp_path, policy_data))
    assert Clocks.from_policy(loaded) == Clocks(sigint_after_s=0.5, close_after_s=1.5, contain_after_s=2.5,
                                                after_result_s=4.0, approval_wait_s=None)


@pytest.mark.parametrize("section,expected", [({}, None), ({"approval_wait_s": None}, None),
                                           ({"approval_wait_s": 2.5}, 2.5)])
def test_approval_wait_accepts_no_limit_or_a_positive_number(tmp_path, policy_data, section, expected):
    """C-26.9: null and an omitted approval wait are unlimited; a finite policy
    limit reaches the runner unchanged, including fractional seconds."""
    from subfleet.conversations.runner import Clocks

    policy_data["conversations"] = section
    loaded = load_policy(write_policy(tmp_path, policy_data))
    assert loaded["conversations"]["approval_wait_s"] == expected
    assert Clocks.from_policy(loaded).approval_wait_s == expected
    assert Clocks.from_policy({"conversations": section}).approval_wait_s == expected
    assert Clocks.from_policy({}).approval_wait_s is None
    assert load_policy(DEFAULT_POLICY_PATH)["conversations"]["approval_wait_s"] is None


def test_turn_caps_default_to_no_cap_and_accept_null_or_a_whole_number(tmp_path, policy_data):
    """C-26.9: a policy that does not set the turn caps has none (null); null and a
    positive whole number are both kept; `turn_cap` reads a missing key as no cap."""
    from subfleet.policy import TURN_CAPS, turn_cap

    loaded = load_policy(write_policy(tmp_path, policy_data))
    assert {key: loaded["conversations"][key] for key in TURN_CAPS} == {
        "max_active_turns": None, "turn_slots_per_lane": None}
    del policy_data["conversations"]
    loaded = load_policy(write_policy(tmp_path, policy_data))
    assert loaded["conversations"]["max_active_turns"] is None
    assert turn_cap(loaded["conversations"], "turn_slots_per_lane") is None
    policy_data["conversations"] = {"max_active_turns": 4, "turn_slots_per_lane": None}
    loaded = load_policy(write_policy(tmp_path, policy_data))
    assert turn_cap(loaded["conversations"], "max_active_turns") == 4
    assert turn_cap(loaded["conversations"], "turn_slots_per_lane") is None
    assert turn_cap({}, "max_active_turns") is None and turn_cap(None, "turn_slots_per_lane") is None
    with pytest.raises(KeyError):
        turn_cap({"compact_per_tick": 20}, "compact_per_tick")


@pytest.mark.parametrize("section,error_key", [
    ({"max_active_turns": 0}, "conversations.max_active_turns"),
    ({"max_active_turns": -1}, "conversations.max_active_turns"),
    ({"max_active_turns": True}, "conversations.max_active_turns"),
    ({"max_active_turns": "3"}, "conversations.max_active_turns"),
    ({"turn_slots_per_lane": 1.5}, "conversations.turn_slots_per_lane"),
    ({"turn_slots_per_lane": float("inf")}, "conversations.turn_slots_per_lane"),
    # Counts that are not caps still require a number.
    ({"compact_per_tick": None}, "conversations.compact_per_tick"),
])
def test_invalid_turn_caps_name_the_key(tmp_path, policy_data, section, error_key):
    """C-26.9, C-11.1: a turn cap is null or a positive whole number; nothing else is."""
    policy_data["conversations"] = section
    path = tmp_path / "custom-policy.json"
    path.write_text(json.dumps(policy_data), encoding="utf-8")
    with pytest.raises(PolicyError) as caught:
        load_policy(path)
    assert caught.value.key == error_key


@pytest.mark.parametrize("section,error_key", [
    ([], "conversations"),
    ({"stop_sigint_after_s": 0}, "conversations.stop_sigint_after_s"),
    ({"stop_close_after_s": -1}, "conversations.stop_close_after_s"),
    ({"stop_contain_after_s": True}, "conversations.stop_contain_after_s"),
    ({"after_result_s": "135"}, "conversations.after_result_s"),
    ({"approval_wait_s": float("inf")}, "conversations.approval_wait_s"),
    ({"approval_wait_s": 0}, "conversations.approval_wait_s"),
    ({"approval_wait_s": -1}, "conversations.approval_wait_s"),
    ({"approval_wait_s": True}, "conversations.approval_wait_s"),
    ({"approval_wait_s": "3600"}, "conversations.approval_wait_s"),
    ({"approval_wait_s": float("nan")}, "conversations.approval_wait_s"),
    # C-24.7: the escalation keeps its order.
    ({"stop_sigint_after_s": 20, "stop_close_after_s": 10}, "conversations.stop_close_after_s"),
    ({"stop_close_after_s": 30, "stop_contain_after_s": 30}, "conversations.stop_close_after_s"),
])
def test_invalid_conversation_clocks_name_the_key(tmp_path, policy_data, section, error_key):
    """C-24.7, C-26.5, C-26.9, C-11.1: the loader refuses a clock that is not a positive
    finite number of seconds, and an escalation out of order, naming the key."""
    policy_data["conversations"] = section
    path = tmp_path / "custom-policy.json"
    # json.dumps writes Infinity for inf, which Python's json reads back.
    path.write_text(json.dumps(policy_data), encoding="utf-8")
    with pytest.raises(PolicyError) as caught:
        load_policy(path)
    assert caught.value.key == error_key


def test_concurrency_caps_default_to_no_cap_and_accept_null_or_a_whole_number(tmp_path, policy_data):
    """C-6.4 (2026-09-27): a policy that does not set a concurrency cap has none; null
    and a positive whole number are both kept; `cap` reads a missing key as no cap,
    and `lane_slot_cap` has no fixed 1 beneath the unmeasured cap."""
    from subfleet.policy import CONCURRENCY_CAPS, cap, lane_slot_cap

    for key in CONCURRENCY_CAPS:
        policy_data["caps"].pop(key, None)
    loaded = load_policy(write_policy(tmp_path, policy_data))
    assert {key: loaded["caps"][key] for key in CONCURRENCY_CAPS} == dict.fromkeys(CONCURRENCY_CAPS)
    assert all(cap(loaded["caps"], key) is None for key in CONCURRENCY_CAPS)
    assert cap({}, "max_active_attempts") is None and cap(None, "max_in_flight_per_lane") is None
    assert lane_slot_cap(loaded["caps"], True) is None and lane_slot_cap(loaded["caps"], False) is None
    policy_data["caps"].update(max_active_attempts=64, max_in_flight_per_lane=6, max_in_flight_unmeasured=None)
    loaded = load_policy(write_policy(tmp_path, policy_data))
    assert cap(loaded["caps"], "max_active_attempts") == 64
    assert lane_slot_cap(loaded["caps"], True) == 6 and lane_slot_cap(loaded["caps"], False) == 6
    loaded["caps"]["max_in_flight_unmeasured"] = 3
    assert lane_slot_cap(loaded["caps"], False) == 3
    loaded["caps"].update(max_in_flight_per_lane=None)
    assert lane_slot_cap(loaded["caps"], False) == 3 and lane_slot_cap(loaded["caps"], True) is None
    with pytest.raises(KeyError):
        cap(loaded["caps"], "max_attempts")


@pytest.mark.parametrize("key,value", [
    ("max_active_attempts", 0), ("max_in_flight_per_lane", -1), ("max_in_flight_unmeasured", True),
    ("max_active_attempts_per_parent", "2"), ("max_active_attempts", 2.5),
    ("max_attempts", None), ("max_wall_s", None),              # not concurrency: never null
])
def test_invalid_caps_name_the_key(tmp_path, policy_data, key, value):
    """C-6.4, C-11.1: a concurrency cap is null or a positive whole number; every
    other cap is a positive whole number."""
    policy_data["caps"][key] = value
    with pytest.raises(PolicyError) as caught:
        load_policy(write_policy(tmp_path, policy_data))
    assert caught.value.key == f"caps.{key}"


@pytest.mark.parametrize("callers,expected", [
    (None, None), ([], []), (["92EC8BE9-ABCD", "  Other  "], ["92ec8be9-abcd", "other"]),
])
def test_priority_callers_validate_and_canonicalize(tmp_path, policy_data, callers, expected):
    policy_data["admission"] = {"priority_callers": callers}
    loaded = load_policy(write_policy(tmp_path, policy_data))
    assert loaded["admission"]["priority_callers"] == expected


@pytest.mark.parametrize("callers", ["session", {}, True, 12, [""], [" "], [None], [1], [True], [[], "ok"]])
def test_priority_callers_reject_invalid_values(tmp_path, policy_data, callers):
    policy_data["admission"] = {"priority_callers": callers}
    with pytest.raises(PolicyError) as caught:
        load_policy(write_policy(tmp_path, policy_data))
    assert caught.value.key == "admission.priority_callers"


def test_bump_callers_default_to_null_and_normalize_like_priority_callers(tmp_path, policy_data):
    from subfleet.policy import admission_settings

    assert admission_settings({})["bump_callers"] is None
    for callers, expected in [(None, None), ([], []), (["  Fixture-A ", "B"], ["fixture-a", "b"])]:
        policy_data["admission"] = {"bump_callers": callers, "priority_callers": callers}
        settings = load_policy(write_policy(tmp_path, policy_data))["admission"]
        assert settings["bump_callers"] == settings["priority_callers"] == expected


@pytest.mark.parametrize("callers", ["session", {}, True, 12, [""], [" "], [None], [1], [True], [[], "ok"]])
def test_bump_callers_reject_invalid_values_with_the_policy_key_and_message(tmp_path, policy_data, callers):
    policy_data["admission"] = {"bump_callers": callers}
    with pytest.raises(PolicyError, match="must be a list of nonempty caller session ids, or null") as caught:
        load_policy(write_policy(tmp_path, policy_data))
    assert caught.value.key == "admission.bump_callers"


@pytest.mark.parametrize("callers,expected", [
    ("*", "*"), ([], []), (["  Nonexistent-A  ", "OTHER"], ["nonexistent-a", "other"]),
])
def test_normal_qos_callers(tmp_path, policy_data, callers, expected):
    policy_data["admission"] = {"normal_qos": {"callers": callers, "max_running": 1}}
    loaded = load_policy(write_policy(tmp_path, policy_data))
    assert loaded["admission"]["normal_qos"] == {"callers": expected, "max_running": 1}
    assert loaded["admission"]["priority_callers"] is None


@pytest.mark.parametrize("value,key", [
    *[(value, "") for value in (True, 1, "*", [])],
    ({}, ".callers"), ({"callers": "*"}, ".max_running"),
    ({"callers": "*", "max_running": 1, "extra": False}, ".extra"),
    ({"callers": "*", "max_running": 1, " callers": []}, ". callers"),
    *[({"callers": value, "max_running": 2}, ".callers")
      for value in (None, "nonexistent", " * ", False, {}, [1], [None], [" "], ["ok", ""])],
    *[({"callers": "*", "max_running": value}, ".max_running")
      for value in (None, True, False, 0, -1, 1.0, 1.5, "2", [], {})],
])
def test_invalid_normal_qos_names_key(tmp_path, policy_data, value, key):
    policy_data["admission"] = {"normal_qos": value}
    with pytest.raises(PolicyError) as caught:
        load_policy(write_policy(tmp_path, policy_data))
    assert caught.value.key == "admission.normal_qos" + key


def test_admission_settings_default_and_validate(tmp_path, policy_data):
    """C-6.13, C-10.3, C-11.3: the `admission` section's defaults, and what it keeps."""
    from subfleet.policy import ADMISSION_DEFAULTS, DISK_DEFAULTS, admission_settings

    policy_data.pop("admission", None)
    loaded = load_policy(write_policy(tmp_path, policy_data))
    assert loaded["admission"] == ADMISSION_DEFAULTS == admission_settings(loaded)
    assert admission_settings({})["lane_spread"] == 2
    assert admission_settings({})["weekly_reserve"] == .02
    assert admission_settings({})["five_hour_reserve"] == .10
    assert admission_settings({})["priority_callers"] is None
    assert admission_settings({})["normal_qos"] is None
    assert admission_settings({})["pin_grace_s"] == 1800 and admission_settings({})["pin_hold_far_s"] == 7 * 86400
    assert admission_settings({})["prove_idle_s"] == 900          # C-6.14: on unless a policy turns it off
    assert admission_settings({})["prove_wait_s"] == 300          # C-6.14: how long a silent pilot holds its lane
    policy_data["admission"] = {"lane_spread": None, "machine_guard": None, "desktop_recent_s": 0,
                                "pin_grace_s": None, "pin_hold_far_s": 3600, "prove_idle_s": None,
                                "prove_wait_s": None}
    loaded = load_policy(write_policy(tmp_path, policy_data))
    assert loaded["admission"] == {"lane_spread": None, "machine_guard": None, "desktop_recent_s": 0,
                                   "pin_grace_s": None, "pin_hold_far_s": 3600, "prove_idle_s": None,
                                   "prove_wait_s": None, "background_age_s": None,
                                   "weekly_reserve": .02, "five_hour_reserve": .10,
                                   "probe_deadline_s": 180, "probe_reading_age_s": None, "stall_notice_s": 1800,
                                   "priority_callers": None, "bump_callers": None, "normal_qos": None,
                                   "disk": DISK_DEFAULTS,
                                   "ramp": {"enabled": False, "per_minute": 12, "window_s": 60}}
    policy_data["admission"] = {"prove_idle_s": 0.5, "prove_wait_s": 0.25}     # C-6.14: any positive spans
    loaded = load_policy(write_policy(tmp_path, policy_data))["admission"]
    assert (loaded["prove_idle_s"], loaded["prove_wait_s"]) == (0.5, 0.25)
    policy_data["admission"] = {"pin_grace_s": 0}             # C-11.8: 0 fails such a job on the pass that finds it
    assert load_policy(write_policy(tmp_path, policy_data))["admission"]["pin_grace_s"] == 0
    policy_data["admission"] = {"machine_guard": {"background": {"memory_pressure": "critical"}, "session": None}}
    assert load_policy(write_policy(tmp_path, policy_data))["admission"]["machine_guard"]["session"] is None


@pytest.mark.parametrize("key,value", [
    ("cpu_idle_min", -1), ("cpu_idle_min", 1.01), ("cpu_idle_min", True),
    ("cpu_idle_min", None), ("cpu_idle_min", "0.15"), ("cpu_idle_min", []),
    ("cpu_idle_min", float("nan")), ("cpu_idle_min", float("inf")),
    ("disk_busy_max", 0), ("disk_busy_max", -1), 
    ("disk_busy_max", False), ("disk_busy_max", None), ("disk_busy_max", "0.8"),
    ("disk_busy_max", {}), ("disk_busy_max", float("nan")), ("disk_busy_max", float("inf")),
])
def test_machine_signal_thresholds_reject_bad_values_naming_the_key(tmp_path, policy_data, key, value):
    policy_data["admission"] = {"machine_guard": {"background": {key: value}}}
    with pytest.raises(PolicyError) as caught:
        load_policy(write_policy(tmp_path, policy_data))
    assert caught.value.key == f"admission.machine_guard.background.{key}"


@pytest.mark.parametrize("thresholds", [
    {"cpu_idle_min": 0}, {"cpu_idle_min": 1}, {"disk_busy_max": 1}, {"disk_busy_max": 25}, {"disk_busy_max": 1e100},
    {"cpu_idle_min": .15, "disk_busy_max": .8, "load_per_cpu": 6, "memory_pressure": "warn"},
])
def test_machine_signals_accept_fraction_boundaries_and_mixed_legacy_keys(tmp_path, policy_data, thresholds):
    policy_data["admission"] = {"machine_guard": {"background": thresholds}}
    assert load_policy(write_policy(tmp_path, policy_data))["admission"]["machine_guard"]["background"] == thresholds


@pytest.mark.parametrize("key", ["cpu_idle_min", "disk_busy_max", "load_per_cpu"])
def test_machine_signal_thresholds_reject_oversized_integers(tmp_path, policy_data, key):
    policy_data["admission"] = {"machine_guard": {"background": {key: 10**1000}}}
    with pytest.raises(PolicyError) as caught:
        load_policy(write_policy(tmp_path, policy_data))
    assert caught.value.key == f"admission.machine_guard.background.{key}"


@pytest.mark.parametrize("value", [None, .25, 3600])
def test_background_age_defaults_to_null_and_accepts_positive_seconds(tmp_path, policy_data, value):
    assert admission_settings({})["background_age_s"] is None
    policy_data["admission"] = {"background_age_s": value}
    assert load_policy(write_policy(tmp_path, policy_data))["admission"]["background_age_s"] == value


@pytest.mark.parametrize("value", [0, -1, True, "3600", float("inf"), float("nan")])
def test_background_age_rejects_invalid_seconds_and_explains_null(tmp_path, policy_data, value):
    policy_data["admission"] = {"background_age_s": value}
    with pytest.raises(PolicyError) as caught:
        load_policy(write_policy(tmp_path, policy_data))
    assert caught.value.key == "admission.background_age_s"
    assert str(caught.value).endswith(
        "admission.background_age_s: must be a positive finite number of seconds, "
        "or null to leave background jobs last (C-6.26)")


@pytest.mark.parametrize("section,error_key", [
    ([], "admission"),
    ({"lane_spred": 2}, "admission.lane_spred"),
    ({"lane_spread": 0}, "admission.lane_spread"),
    ({"lane_spread": 1.5}, "admission.lane_spread"),
    ({"lane_spread": True}, "admission.lane_spread"),
    ({"weekly_reserve": -.01}, "admission.weekly_reserve"),
    ({"weekly_reserve": 1.01}, "admission.weekly_reserve"),
    ({"weekly_reserve": True}, "admission.weekly_reserve"),
    ({"five_hour_reserve": None}, "admission.five_hour_reserve"),
    ({"five_hour_reserve": float("nan")}, "admission.five_hour_reserve"),
    ({"five_hour_reserve": float("inf")}, "admission.five_hour_reserve"),
    ({"desktop_recent_s": -1}, "admission.desktop_recent_s"),
    ({"desktop_recent_s": float("inf")}, "admission.desktop_recent_s"),
    ({"pin_grace_s": -1}, "admission.pin_grace_s"),
    ({"pin_grace_s": float("nan")}, "admission.pin_grace_s"),
    ({"pin_grace_s": True}, "admission.pin_grace_s"),
    ({"pin_grace_s": "1800"}, "admission.pin_grace_s"),
    ({"pin_hold_far_s": 0}, "admission.pin_hold_far_s"),
    ({"pin_hold_far_s": None}, "admission.pin_hold_far_s"),
    ({"pin_hold_far_s": float("inf")}, "admission.pin_hold_far_s"),
    ({"prove_idle_s": 0}, "admission.prove_idle_s"),
    ({"prove_idle_s": -60}, "admission.prove_idle_s"),
    ({"prove_idle_s": float("nan")}, "admission.prove_idle_s"),
    ({"prove_idle_s": True}, "admission.prove_idle_s"),
    ({"prove_idle_s": "900"}, "admission.prove_idle_s"),
    ({"prove_wait_s": 0}, "admission.prove_wait_s"),
    ({"prove_wait_s": float("inf")}, "admission.prove_wait_s"),
    ({"prove_wait_s": False}, "admission.prove_wait_s"),
    ({"machine_guard": []}, "admission.machine_guard"),
    ({"machine_guard": {"attended": {"load_per_cpu": 2}}}, "admission.machine_guard.attended"),
    ({"machine_guard": {"priority": {"load_per_cpu": 2}}}, "admission.machine_guard.priority"),
    ({"machine_guard": {"background": {}}}, "admission.machine_guard.background"),
    ({"machine_guard": {"background": {"load_per_cpu": 0}}}, "admission.machine_guard.background.load_per_cpu"),
    ({"machine_guard": {"session": {"memory_pressure": "normal"}}}, "admission.machine_guard.session.memory_pressure"),
    ({"machine_guard": {"session": {"load": 3}}}, "admission.machine_guard.session.load"),
])
def test_invalid_admission_settings_name_the_key(tmp_path, policy_data, section, error_key):
    """C-6.13, C-11.1: a turn is never held, so no guard names `attended`; the rest
    are refused with the key named."""
    policy_data["admission"] = section
    with pytest.raises(PolicyError) as caught:
        load_policy(write_policy(tmp_path, policy_data))
    assert caught.value.key == error_key


@pytest.mark.parametrize('requires,key', [
    ([], 'requires'), ({'missing': ['shell']}, 'requires.missing'),
    ({'review': 'shell'}, 'requires.review'),
    ({'review': ['network']}, 'requires.review[0]'),
    ({'review': [True]}, 'requires.review[0]'),
    ({'review': ['shell', 'shell']}, 'requires.review[1]'),
])
def test_c11_1_requires_refuses_unknown_or_malformed_requirements(tmp_path, policy_data, requires, key):
    policy_data['requires'] = requires
    with pytest.raises(PolicyError) as refused:
        load_policy(write_policy(tmp_path, policy_data))
    assert refused.value.key == key


def test_c11_1_requires_optional_and_reviews_do_not_require_shell_by_default(tmp_path, policy_data):
    assert load_policy(DEFAULT_POLICY_PATH).get('requires', {}) == {}
    policy_data.pop('requires', None)
    assert 'requires' not in load_policy(write_policy(tmp_path, policy_data))


def test_d_sh1_default_reviews_write_only_in_job_worktrees_and_shell_is_opt_in():
    policy = load_policy(DEFAULT_POLICY_PATH)
    assert policy['permissions']['review'] == 'worktree-write'
    assert policy.get('requires', {}) == {}


def test_job_keep_hours_policy(tmp_path, policy_data):
    policy_data["retention"] = {"turn_keep_days": 1}
    assert load_policy(write_policy(tmp_path, policy_data))["retention"]["job_keep_hours"] == 24
    for value in (0, 1.5):
        policy_data["retention"]["job_keep_hours"] = value
        assert load_policy(write_policy(tmp_path, policy_data))["retention"]["job_keep_hours"] == value
    for value in (-1, True, "24", None, float("inf")):
        policy_data["retention"]["job_keep_hours"] = value
        with pytest.raises(PolicyError, match="retention.job_keep_hours"):
            load_policy(write_policy(tmp_path, policy_data))
