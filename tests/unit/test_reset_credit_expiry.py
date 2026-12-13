"""C-23.16 (h): use expiring gifts with the ordinary reset-credit action fence."""
from __future__ import annotations

import json
import threading
import time
from datetime import datetime, timedelta, timezone
from uuid import UUID

import pytest

from subfleet import actions as reset_actions
from subfleet.actions import ResetCredits, credit_expiry, lane_hold, reset_credit_op_keys
from subfleet.adapters.codex import CodexAdapter, WHAM_RESET_CREDITS_CONSUME_URL, WHAM_RESET_CREDITS_URL
from subfleet.contracts import ClockSource, Closure, ClosureReason
from subfleet.policy import DEFAULT_POLICY_PATH, PolicyError, load_policy
from subfleet.timers import Timers, iso
from tests.fake.test_reset_credit_incident import FakeWham, _fleet, limit, open_lane, patched  # noqa: F401


class ExpiryWham(FakeWham):
    """The incident transport with an editable listing per fixture account."""

    def __init__(self):
        super().__init__()
        self.entries: dict[str, list[dict]] = {}
        self.list_status: dict[str, int] = {}
        self.request_ids: list[str] = []
        self.consumed_credit_ids: list[str] = []
        self.consume_response: tuple[int, bytes] | None = None

    def __call__(self, request, timeout):
        status, body = super().__call__(request, timeout)
        account = request.get_header("Chatgpt-account-id")
        if request.full_url == WHAM_RESET_CREDITS_URL:
            return self.list_status.get(account, status), json.dumps({"credits": self.entries.get(account, [])}).encode()
        if request.full_url == WHAM_RESET_CREDITS_CONSUME_URL:
            payload = json.loads(request.data)
            self.request_ids.append(payload["redeem_request_id"])
            self.consumed_credit_ids.append(payload["credit_id"])
            if self.consume_response is not None:
                return self.consume_response
        return status, body


@pytest.fixture
def expiry_fleet(tmp_path, patched):
    service, _ = _fleet(tmp_path, min_interval_min=30)
    http = ExpiryWham()
    instant = datetime.now(timezone.utc).replace(microsecond=0)
    service.timers.now = lambda: instant
    service.timers.adapter_factory = lambda provider: CodexAdapter(opener=http)
    # Unbanked accounts in this fixture have a successful zero-credit probe.
    # Tests modelling an unknown count explicitly replace/remove that verdict.
    for number in range(1, 7):
        service.timers.metadata[f"codex-{number}"] = {
            "probe_status": "ok", "verdict": "ok", "limit_reached": False,
            "checked_at": iso(instant), "account_key": f"codex:fake-{number}",
            "reset_credits": {"available": 0, "applicable": 0},
        }
    try:
        yield service, http
    finally:
        service.close()


def _gift(account, expires_at):
    return {"id": f"gift-{account}", "status": "available", "reset_type": "codex_rate_limits",
            "expires_at": iso(expires_at) if expires_at is not None else None}


def _bank(service, http, minutes, *, number=1, limited=True):
    if limited:
        limit(service, number)
    else:
        open_lane(service, number, measured=True)
    account = f"fake-{number}"
    expires_at = service.timers.now() + timedelta(minutes=minutes) if minutes is not None else None
    http.entries[account] = [_gift(account, expires_at)]
    return expires_at


def _evaluate(service, **options):
    timer = service.timers
    return timer.actions.evaluate(timer.snapshot(), now=timer.now(), demand=[], **options)


def _actions(service):
    return service.store.query("SELECT * FROM actions ORDER BY created_at,action_id")


def _published_lane(service, lane_id):
    status = json.loads((service.root / "status.json").read_text())
    return next(lane for lane in status["codex"]["homes"] if lane["lane_id"] == lane_id)


def _existing_action(service, state, *, credit_id="prior-gift", legacy_key=False, lane_id="codex-1"):
    now = iso(service.timers.now())
    lane = service.store.get_lane(lane_id)
    service.store.add_action(action_id="prior", kind="reset-credit", subject=lane_id, state=state,
                             op_key=reset_credit_op_keys(lane.account_key, credit_id)[legacy_key],
                             created_at=now, updated_at=now)


def _hold(service, *, hold_row):
    """The two forms of operator hold from the reset-credit properties fixture."""
    lane_id = "codex-1"
    end = iso(service.timers.now() + timedelta(hours=48 if hold_row else 23))
    with service.store.transaction("lane.held", lane_id=lane_id, data={"until": end}) as conn:
        if hold_row:
            service.store.add_closure(Closure(lane_id, "account", end, ClosureReason.OPERATOR_HOLD,
                                              ClockSource.REPORTED, "operator"))
        else:
            conn.execute("UPDATE closures SET until_at=until_at WHERE lane_id=? AND released_at IS NULL",
                         (lane_id,))


@pytest.mark.parametrize("limit_reached", [False, None, "unknown"])
def test_expiring_gift_spends_without_demand_or_a_fresh_limit(expiry_fleet, limit_reached):
    service, http = expiry_fleet
    expires = _bank(service, http, 360, limited=False)
    service.timers.metadata["codex-1"]["limit_reached"] = limit_reached
    service.timers.reset_credit_listing_cycle()
    assert not service.store.list_jobs()
    [weekly] = service.store.list_readings("codex-1")

    result = _evaluate(service)

    [action] = _actions(service)
    request = json.loads(action["request_json"])
    assert result["status"] == action["state"] == "confirmed"
    assert result["trigger_reason"] == request["trigger_reason"] == "expiry"
    assert result["lane_id"] == request["lane_id"] == "codex-1"
    assert result["job_id"] is request["job_id"] is None
    assert request["expires_at"] == iso(expires)
    assert request["usage_before"] == {"limit_reached": limit_reached, "weekly_reset_at": weekly["resets_at"]}
    assert UUID(request["redeem_request_id"]).version == 4
    assert http.request_ids == [request["redeem_request_id"]]
    assert [(method, url) for method, url, _ in http.calls] == [
        ("GET", WHAM_RESET_CREDITS_URL), ("GET", WHAM_RESET_CREDITS_URL),
        ("POST", WHAM_RESET_CREDITS_CONSUME_URL),
    ]
    assert {"action.pending", "action.executing", "action.result", "reset-credit.confirmed"} <= {
        event["kind"] for event in service.store.list_events()
    }


@pytest.mark.parametrize("prior_minutes", [0, 31], ids=["inside-min-interval", "reset-lanes-open"])
def test_expiry_spend_skips_interval_and_open_recent_reset(expiry_fleet, prior_minutes):
    service, http = expiry_fleet
    _bank(service, http, 60)
    open_lane(service, 2, measured=True)
    _existing_action(service, "confirmed", lane_id="codex-2")
    later = service.timers.now() + timedelta(minutes=prior_minutes)
    service.timers.now = lambda: later
    timer = service.timers
    assert timer.actions.reset_lanes_open(timer.snapshot()["lanes"], now=later) == ["codex-2"]
    assert _evaluate(service)["status"] == ("interval-blocked" if prior_minutes == 0 else "reset-lane-open")
    timer.reset_credit_listing_cycle()

    assert _evaluate(service)["status"] == "confirmed"
    assert http.consumed() == ["fake-1"]


def test_confirmed_expiry_spend_counts_toward_later_waiting_demand_guards(expiry_fleet):
    service, http = expiry_fleet
    _bank(service, http, 60)
    service.timers.reset_credit_listing_cycle()
    assert _evaluate(service)["status"] == "confirmed"
    assert _evaluate(service)["status"] == "interval-blocked"
    later = service.timers.now() + timedelta(minutes=31)
    service.timers.now = lambda: later
    result = _evaluate(service)
    assert result["status"] == "reset-lane-open"
    assert result["reset_lanes"] == ["codex-1"]
    assert http.consumed() == ["fake-1"]


@pytest.mark.parametrize("minutes", [361, 2, 1, -1, None],
                         ids=["past-window", "two-minute-boundary", "within-margin", "expired", "no-expiry"])
def test_gift_outside_expiry_window_does_not_spend_or_relist(expiry_fleet, minutes):
    service, http = expiry_fleet
    _bank(service, http, minutes)
    timer = service.timers
    timer.reset_credit_listing_cycle()
    assert http.listed() == ["fake-1"]

    timer.reset_credits_cycle()

    assert http.listed() == ["fake-1"]
    assert not http.consumed() and not _actions(service)


def test_zero_window_disables_the_spend(expiry_fleet):
    service, http = expiry_fleet
    _bank(service, http, 60)
    service.timers.reset_credit_listing_cycle()
    service.policy["reset_credits"]["expiry_window_h"] = 0

    _evaluate(service)

    assert http.listed() == ["fake-1"]
    assert not http.consumed() and not _actions(service)


@pytest.mark.parametrize("state", ["pending", "executing", "unknown"])
def test_unsettled_action_blocks_expiry_spend(expiry_fleet, state):
    service, http = expiry_fleet
    _bank(service, http, 60)
    service.timers.reset_credit_listing_cycle()
    _existing_action(service, state)

    assert _evaluate(service)["status"] == "unsettled-action"
    assert http.listed() == ["fake-1"]
    assert not http.consumed()
    assert [action["action_id"] for action in _actions(service)] == ["prior"]


def test_unsettled_action_arriving_during_listing_blocks_expiry_spend(expiry_fleet, monkeypatch):
    service, http = expiry_fleet
    _bank(service, http, 60)
    service.timers.reset_credit_listing_cycle()
    list_credits = CodexAdapter.list_reset_credits

    def list_with_concurrent_action(*args, **kwargs):
        result = list_credits(*args, **kwargs)
        _existing_action(service, "pending")
        return result

    monkeypatch.setattr(CodexAdapter, "list_reset_credits", list_with_concurrent_action)

    assert _evaluate(service)["status"] == "unsettled-action"
    assert http.listed() == ["fake-1", "fake-1"]
    assert not http.consumed()
    assert [action["action_id"] for action in _actions(service)] == ["prior"]


@pytest.mark.parametrize("legacy_key", [False, True], ids=["canonical-key", "legacy-key"])
def test_attempted_credit_is_skipped(expiry_fleet, legacy_key):
    service, http = expiry_fleet
    _bank(service, http, 60)
    service.timers.reset_credit_listing_cycle()
    _existing_action(service, "failed", credit_id="gift-fake-1", legacy_key=legacy_key)

    _evaluate(service)

    assert http.listed() == ["fake-1"]
    assert not http.consumed()
    assert [action["action_id"] for action in _actions(service)] == ["prior"]


@pytest.mark.parametrize("gate", ["disabled", "inhibited", "cancelled", "deadline"])
def test_expiry_keeps_global_gates(expiry_fleet, gate):
    service, http = expiry_fleet
    _bank(service, http, 60)
    service.timers.reset_credit_listing_cycle()
    options = {}
    if gate == "disabled":
        service.policy["reset_credits"]["enabled"] = False
    elif gate == "inhibited":
        (service.root / "no-reset").touch()
    elif gate == "cancelled":
        options["cancel"] = threading.Event()
        options["cancel"].set()
    else:
        options["deadline"] = time.monotonic()

    assert _evaluate(service, **options)["status"] == ("cancelled" if gate == "deadline" else gate)
    assert http.listed() == ["fake-1"]
    assert not http.consumed() and not _actions(service)


def test_marker_appearing_after_claim_stops_consume(expiry_fleet, monkeypatch):
    service, http = expiry_fleet
    _bank(service, http, 60)
    service.timers.reset_credit_listing_cycle()
    actions = service.timers.actions.actions
    claim = actions.claim

    def claim_and_inhibit(*args, **kwargs):
        claimed = claim(*args, **kwargs)
        assert claimed
        (service.root / "no-reset").touch()
        return claimed

    monkeypatch.setattr(actions, "claim", claim_and_inhibit)

    result = _evaluate(service)

    [action] = _actions(service)
    assert result["status"] == action["state"] == "failed"
    assert json.loads(action["result_json"])["status"] == "inhibited"
    assert http.listed() == ["fake-1", "fake-1"]
    assert not http.consumed()


@pytest.mark.parametrize("change", ["missing", "too-late", "too-soon", "unavailable", "paid"])
def test_fresh_credit_must_still_be_an_available_gift_inside_window(expiry_fleet, change):
    service, http = expiry_fleet
    _bank(service, http, 60)
    service.timers.reset_credit_listing_cycle()
    entries = http.entries["fake-1"]
    if change == "missing":
        entries.clear()
    elif change == "too-late":
        entries[0]["expires_at"] = iso(service.timers.now() + timedelta(hours=7))
    elif change == "too-soon":
        entries[0]["expires_at"] = iso(service.timers.now() + timedelta(minutes=1))
    elif change == "paid":
        entries[0]["source"] = "purchased"
    else:
        entries[0]["status"] = "redeemed"

    _evaluate(service)

    assert http.listed() == ["fake-1", "fake-1"]
    assert not http.consumed() and not _actions(service)


@pytest.mark.parametrize("response,state", [
    ((409, b'{"error":{"code":"already_redeemed"}}'), "failed"),
    ((200, b'{"code":"unexpected","windows_reset":0}'), "unknown"),
], ids=["provider-refusal", "ambiguous-response"])
def test_expiry_consume_uses_existing_terminal_classification(expiry_fleet, response, state):
    service, http = expiry_fleet
    _bank(service, http, 60)
    service.timers.reset_credit_listing_cycle()
    http.consume_response = response

    result = _evaluate(service)

    [action] = _actions(service)
    assert result["status"] == action["state"] == state
    assert http.consumed() == ["fake-1"]


@pytest.mark.parametrize("hold_row", [True, False], ids=["closure-backed", "legacy"])
def test_operator_hold_preserves_reservation_fence(expiry_fleet, hold_row):
    service, http = expiry_fleet
    _bank(service, http, 60, number=1)
    _hold(service, hold_row=hold_row)
    before = service.store.list_closures("codex-1")
    timer = service.timers
    timer.reset_credit_listing_cycle()
    job = {"job_id": "probe-admission-fence", "tier": "hard", "kind": "dispatch",
           "sandbox": "read-only", "pinned_model": "astra", "pinned_lane": "codex-1"}
    basis = {}
    early = service._pick(job, basis=basis)
    assert early.chosen_lane is None

    result = _evaluate(service)

    with service.store.transaction("test.reservation"):
        why, _, standing = service._route_stands(basis, early)
    assert why is None and standing.chosen_lane is None
    after = service.store.list_closures("codex-1")
    if hold_row:
        assert result["status"] == "confirmed" and http.consumed() == ["fake-1"]
        [action] = _actions(service)
        assert json.loads(action["request_json"])["hold"] == "operator-hold"
        assert [row for row in after if row["reason"] == "operator-hold"] == [
            row for row in before if row["reason"] == "operator-hold"
        ]
        assert next(row for row in after if row["reason"] == "provider-limit")["released_at"]
    else:
        assert not http.consumed() and after == before


def test_legacy_hold_skips_expiry_without_listing(expiry_fleet):
    service, http = expiry_fleet
    _bank(service, http, 60)
    _hold(service, hold_row=False)
    service.timers.reset_credit_listing_cycle()
    [before] = service.store.list_closures("codex-1")

    assert _evaluate(service, dry_run=True)["expiry_skips"] == [{"lane_id": "codex-1", "reason": "legacy-hold"}]
    service.timers.reset_credits_cycle()

    assert http.listed() == ["fake-1"]
    assert not http.consumed() and not _actions(service)
    assert service.store.list_closures("codex-1") == [before]
    assert _published_lane(service, "codex-1")["reset_credit_expiry_skip"] == "legacy-hold"


@pytest.mark.parametrize(("hold_reason", "hold_row"), [
    pytest.param("disabled", False, id="disabled"),
    pytest.param("owner", False, id="owner"),
    pytest.param("auth-dead", False, id="auth-dead"),
    pytest.param("identity-mismatch", False, id="identity-mismatch"),
    pytest.param("revoked", False, id="revoked"),
    pytest.param("no-auth", False, id="no-auth"),
    pytest.param("auth-dead", True, id="operator-hold-auth-dead"),
    pytest.param("revoked", True, id="operator-hold-revoked"),
    pytest.param("identity-mismatch", True, id="operator-hold-identity-mismatch"),
])
def test_other_lane_holds_skip_expiry_without_listing(expiry_fleet, monkeypatch, hold_reason, hold_row):
    service, http = expiry_fleet
    _bank(service, http, 60)
    timer = service.timers
    timer.reset_credit_listing_cycle()
    lane_id = "codex-1"
    if hold_row:
        _hold(service, hold_row=True)
    expected = hold_reason
    if hold_reason == "disabled":
        service.store.update_lane(lane_id, enabled=0)
    elif hold_reason == "owner":
        service.store.update_lane(lane_id, owner="v1")
    elif hold_reason == "identity-mismatch":
        service.store.update_lane(lane_id, identity_status="mismatch")
    elif hold_reason == "auth-dead":
        end = iso(service.timers.now() + timedelta(hours=12))
        service.store.add_closure(Closure(lane_id, "gpt-6-astra", end, ClosureReason.AUTH_DEAD,
                                          ClockSource.GUESSED, "fixture"))
    else:
        service.timers.metadata[lane_id]["probe_status"] = hold_reason
        expected = "latched"

    if hold_row:
        row = next(row for row in timer.snapshot()["lanes"] if row["lane_id"] == lane_id)
        row["closures"] = service.store.list_closures(lane_id)
        assert lane_hold(row, now=timer.now()) == "operator-hold"
        if hold_reason == "auth-dead":
            # The store summary prefers the later row. Feed operator priority
            # to exercise the auth guard when that summary masks the auth row.
            monkeypatch.setattr(reset_actions, "store_holds", lambda *args, **kwargs: {lane_id: "operator-hold"})

    assert _evaluate(service, dry_run=True)["expiry_skips"] == [{"lane_id": lane_id, "reason": expected}]
    timer.reset_credits_cycle()

    assert http.listed() == ["fake-1"]
    assert not http.consumed() and not _actions(service)
    assert _published_lane(service, lane_id)["reset_credit_expiry_skip"] == expected


@pytest.mark.parametrize("target,selected", [(None, 2), ("codex-1", 1)], ids=["soonest-expiry", "operator-target"])
def test_expiry_chooses_one_credit_on_the_right_lane(expiry_fleet, target, selected):
    service, http = expiry_fleet
    _bank(service, http, 180, number=1)
    _bank(service, http, 60, number=2)
    service.timers.metadata["codex-2"]["app_shadowed"] = True
    service.timers.reset_credit_listing_cycle()

    assert _evaluate(service, target_lane_id=target)["lane_id"] == f"codex-{selected}"
    assert http.listed() == ["fake-1", "fake-2", f"fake-{selected}"]
    assert http.consumed() == [f"fake-{selected}"]
    [action] = _actions(service)
    request = json.loads(action["request_json"])
    if target is None:
        assert "operator" not in request
    else:
        assert request["operator"] is True


def test_expiry_preview_names_lane_and_time_without_credit_id(expiry_fleet):
    service, http = expiry_fleet
    expires = _bank(service, http, 60)
    service.timers.reset_credit_listing_cycle()

    result = _evaluate(service, dry_run=True)

    assert (result["status"], result["lane_id"], result["expires_at"]) == (
        "would-spend-expiring", "codex-1", iso(expires)
    )
    assert "gift-fake-1" not in json.dumps(result)
    assert http.listed() == ["fake-1"]
    assert not http.consumed() and not _actions(service)


def test_omitted_expiry_window_defaults_to_six_hours():
    assert load_policy(DEFAULT_POLICY_PATH)["reset_credits"]["expiry_window_h"] == 6


@pytest.mark.parametrize("hours", [0, 0.5, 24])
def test_policy_accepts_expiry_window_hours(tmp_path, hours):
    raw = json.loads(DEFAULT_POLICY_PATH.read_bytes())
    raw["reset_credits"]["expiry_window_h"] = hours
    path = tmp_path / "policy.json"
    path.write_text(json.dumps(raw))
    assert load_policy(path)["reset_credits"]["expiry_window_h"] == hours


@pytest.mark.parametrize("value", [-1, 25, "6", True], ids=["negative", "over-24", "string", "bool"])
def test_policy_rejects_invalid_expiry_window_hours(tmp_path, value):
    raw = json.loads(DEFAULT_POLICY_PATH.read_bytes())
    raw["reset_credits"]["expiry_window_h"] = value
    path = tmp_path / "policy.json"
    path.write_text(json.dumps(raw))
    with pytest.raises(PolicyError) as caught:
        load_policy(path)
    assert caught.value.key == "reset_credits.expiry_window_h"


PARSED_EXPIRY = datetime(2026, 12, 10, 16, 20, 0, 500_000, tzinfo=timezone.utc)


@pytest.mark.parametrize("key", [
    "expires_at", "expire_at", "expiration", "expiration_time", "expiry",
    "expiry_time", "expires", "valid_until", "expires_on",
])
def test_credit_expiry_accepts_each_key(key):
    assert credit_expiry({key: "2026-12-10T16:20:00.500Z"}) == PARSED_EXPIRY


def test_credit_expiry_uses_first_non_null_key_in_priority_order():
    assert credit_expiry({"expires_on": 1, "expiration": 2, "expire_at": 3, "expires_at": None}) == (
        datetime.fromtimestamp(3, tz=timezone.utc)
    )
    assert credit_expiry({"expires_on": 1, "expiration": 2, "expires_at": "junk"}) is None


@pytest.mark.parametrize("value", [
    "2026-12-10T11:20:00.500-05:00",
    PARSED_EXPIRY.timestamp(),
    int(PARSED_EXPIRY.timestamp() * 1_000),
], ids=["offset", "seconds", "milliseconds"])
def test_credit_expiry_accepts_offset_and_epochs(value):
    assert credit_expiry({"expires_at": value}) == PARSED_EXPIRY


@pytest.mark.parametrize("value", [
    "2026-12-10T16:20:00.500", True, float("nan"), float("inf"), "junk", [], 10**500,
], ids=["naive", "bool", "nan", "infinity", "junk", "list", "out-of-range"])
def test_credit_expiry_rejects_invalid_values(value):
    assert credit_expiry({"expires_at": value}) is None
    assert credit_expiry({}) is None


@pytest.fixture
def listing_clock(expiry_fleet):
    service, _ = expiry_fleet
    clock = [datetime.now(timezone.utc).replace(microsecond=0)]
    service.timers.now = lambda: clock[0]
    return clock


def test_listing_timer_refreshes_only_after_an_hour_and_lists_oldest_first(expiry_fleet, listing_clock):
    service, http = expiry_fleet
    start = listing_clock[0]
    limit(service, 2)
    service.timers.reset_credit_listing_cycle()
    assert http.listed() == ["fake-2"]

    listing_clock[0] = start + timedelta(minutes=5)
    limit(service, 1)
    service.timers.reset_credit_listing_cycle()
    assert http.listed() == ["fake-2", "fake-1"]

    listing_clock[0] = start + timedelta(minutes=60)
    service.timers.reset_credit_listing_cycle()
    assert http.listed() == ["fake-2", "fake-1"]

    listing_clock[0] = start + timedelta(minutes=65, seconds=1)
    # The unbanked lanes continue probing while the banked lanes wait for a
    # listing refresh, so their successful zero-credit verdicts remain fresh.
    for n in (3, 4, 5, 6):
        service.timers.metadata[f"codex-{n}"]["checked_at"] = iso(listing_clock[0])
    service.timers.reset_credit_listing_cycle()
    assert http.listed() == ["fake-2", "fake-1", "fake-2", "fake-1"]


def test_listing_timer_skips_ineligible_probes_and_lanes(expiry_fleet):
    service, http = expiry_fleet
    for number in range(1, 6):
        limit(service, number)
        service.timers.metadata[f"codex-{number}"]["checked_at"] = iso(service.timers.now())
    service.timers.metadata["codex-2"]["reset_credits"]["available"] = 0
    service.timers.metadata["codex-3"]["probe_status"] = "auth-revoked"
    service.timers.metadata["codex-4"]["probe_status"] = "no-auth"
    service.store.update_lane("codex-5", enabled=0)
    service.timers.reset_credit_listing_cycle()
    assert http.listed() == ["fake-1"]


@pytest.mark.parametrize("blocked_by", ["marker", "switch"])
def test_listing_timer_respects_kill_switches(expiry_fleet, blocked_by):
    service, http = expiry_fleet
    limit(service, 1)
    if blocked_by == "marker":
        (service.root / "no-reset").touch()
    else:
        service.timers.policy["reset_credits"]["enabled"] = False
    service.timers.reset_credit_listing_cycle()
    assert http.listed() == []


def test_listing_timer_interval_zero_disables_cycle(expiry_fleet):
    service, http = expiry_fleet
    limit(service, 1)
    existing = service.timers
    policy = {**existing.policy, "timers": {**existing.policy["timers"], "reset_credit_listing_interval_s": 0}}
    timers = Timers(service.store, service.root, policy, adapter_factory=existing.adapter_factory)
    timers.metadata = existing.metadata
    try:
        timers.start()
        assert "reset_credit_listing" not in timers.intervals
        assert timers.status()["reset_credit_listing"]["next_due"] is None
        timers.reset_credit_listing_cycle()
        assert http.listed() == []
    finally:
        timers.stop()


def test_listing_timer_waits_for_reset_and_probe_workers(expiry_fleet, monkeypatch):
    service, http = expiry_fleet
    limit(service, 1)
    timers = service.timers
    timers.start()
    scheduled = []
    monkeypatch.setattr(timers._cycles, "submit", lambda callback, *args: scheduled.append((callback, args)))
    timers._due["reset_credit_listing"] = 0
    for running in ("probe", "reset_credits"):
        timers._running.add(running)
        timers.tick()
        assert scheduled == []
        timers._running.remove(running)

    timers.tick()
    assert len(scheduled) == 1
    assert timers.request("probe")["status"] == "already-running"
    assert timers.request("reset_credits")["status"] == "already-running"
    callback, args = scheduled.pop()
    callback(*args)
    assert http.listed() == ["fake-1"]
    assert "reset_credit_listing" not in timers._running


@pytest.mark.parametrize("boundary", ["cancel", "deadline"])
def test_listing_starts_no_http_after_its_boundary(expiry_fleet, boundary):
    service, http = expiry_fleet
    limit(service, 1)
    timers = service.timers
    if boundary == "cancel":
        timers.cancel.set()
    timers.actions.list_expiries(timers.snapshot(), now=timers.now(), cancel=timers.cancel,
                                 deadline_mono=0 if boundary == "deadline" else float("inf"))
    assert http.listed() == []


def test_listing_uses_the_evaluators_per_lane_http_slot(expiry_fleet):
    service, http = expiry_fleet
    limit(service, 1)
    limit(service, 2)
    service.timers.reset_credit_listing_cycle()
    timers = service.timers
    now = timers.now()
    timers.now = lambda: now + timedelta(hours=2)
    for n in (3, 4, 5, 6):
        timers.metadata[f"codex-{n}"]["checked_at"] = iso(timers.now())
    with timers.actions._http_slots["codex-1"]:
        timers.reset_credit_listing_cycle()
    assert http.listed() == ["fake-1", "fake-2", "fake-2"]


def _listed_gift(credit_id, expires_at, **extra):
    return {"id": credit_id, "status": "available", "reset_type": "codex_rate_limits",
            "expires_at": expires_at, **extra}


def _listing_status(service):
    raw = (service.root / "status.json").read_text()
    return raw, {lane["lane_id"]: lane for lane in json.loads(raw)["codex"]["homes"]}


def test_failed_listing_keeps_previous_expiries_and_keys(expiry_fleet, listing_clock):
    service, http = expiry_fleet
    limit(service, 1)
    http.entries["fake-1"] = [_listed_gift("gift-1", (listing_clock[0] + timedelta(days=1)).isoformat())]
    service.timers.reset_credit_listing_cycle()
    _, lanes = _listing_status(service)
    previous = lanes["codex-1"]
    assert previous["reset_credit_listing"]["status"] == "ok"

    listing_clock[0] += timedelta(hours=1, seconds=1)
    for n in (2, 3, 4, 5, 6):
        service.timers.metadata[f"codex-{n}"]["checked_at"] = iso(listing_clock[0])
    http.entries["fake-1"] = []
    http.list_status["fake-1"] = 500
    service.timers.reset_credit_listing_cycle()
    _, lanes = _listing_status(service)
    failed = lanes["codex-1"]
    assert http.listed() == ["fake-1", "fake-1"]
    assert failed["reset_credit_expiries"] == previous["reset_credit_expiries"]
    assert failed["reset_credit_listing"]["keys"] == previous["reset_credit_listing"]["keys"]
    assert failed["reset_credit_listing"]["status"] == "network-error"


def test_listing_without_demand_never_spends_and_reset_pass_does_not_list(expiry_fleet, listing_clock):
    service, http = expiry_fleet
    limit(service, 1)
    limit(service, 2)
    http.entries["fake-1"] = [_listed_gift("far-away", (listing_clock[0] + timedelta(days=1)).isoformat())]
    http.entries["fake-2"] = [_listed_gift("never-expires", None)]

    assert service.timers.reset_credits_cycle()["status"] in {"no-demand", "no-eligible-lane"}
    assert http.listed() == []

    service.timers.reset_credit_listing_cycle()
    assert http.listed() == ["fake-1", "fake-2"]
    assert http.consumed() == []
    assert service.store.query("SELECT * FROM actions") == []

    listing_clock[0] += timedelta(hours=1, seconds=1)
    assert service.timers.reset_credits_cycle()["status"] in {"no-demand", "no-eligible-lane"}
    assert http.listed() == ["fake-1", "fake-2"]
    assert http.consumed() == []
    assert service.store.query("SELECT * FROM actions") == []


def test_status_only_publishes_expiries_and_listing_key_names(expiry_fleet, listing_clock):
    service, http = expiry_fleet
    limit(service, 1)
    limit(service, 2)
    soon = listing_clock[0] + timedelta(hours=1)
    later = listing_clock[0] + timedelta(hours=2)
    http.entries["fake-1"] = [
        _listed_gift("gift-id-withheld", later.isoformat(), token="entry-token-withheld"),
        _listed_gift("other-id-withheld", soon.astimezone(timezone(timedelta(hours=2))).isoformat()),
        _listed_gift("paid-id-withheld", (soon - timedelta(minutes=10)).isoformat(), source="paid",
                     account_id="entry-account-withheld", note="entry-note-withheld"),
    ]
    http.entries["fake-2"] = [_listed_gift("no-expiry-id-withheld", None)]
    service.timers.reset_credit_listing_cycle()
    raw, lanes = _listing_status(service)
    listed = lanes["codex-1"]
    expiries = [datetime.fromisoformat(value) for value in listed["reset_credit_expiries"]]
    assert expiries == [soon, later]
    assert all(expiry.utcoffset() == timedelta(0) for expiry in expiries)
    metadata = listed["reset_credit_listing"]
    assert set(metadata) == {"listed_at", "status", "keys", "unparsed_expiries"}
    assert datetime.fromisoformat(metadata["listed_at"]) == listing_clock[0]
    assert metadata["status"] == "ok"
    assert metadata["unparsed_expiries"] == 0
    assert metadata["keys"] == ["account_id", "expires_at", "id", "note", "reset_type", "source", "status", "token"]
    assert lanes["codex-2"]["reset_credit_expiries"] == []
    assert "reset_credit_listing" in lanes["codex-2"]
    assert "reset_credit_expiries" not in lanes["codex-3"]
    assert "reset_credit_listing" not in lanes["codex-3"]
    assert "-withheld" not in raw


# Round 4: fresh account binding and expiry-specific hold/listing guards.

@pytest.fixture
def expiry_home_identity(monkeypatch):
    """Return only synthetic home identities; switching a lane needs no file I/O."""
    from subfleet.adapters import codex
    changed = {}

    def auth(home):
        lane_id = home.name
        if lane_id not in {f"codex-{number}" for number in range(1, 7)}:
            return {}
        account = changed.get(lane_id, "fake-" + lane_id.rsplit("-", 1)[1])
        return {} if account is None else {"tokens": {"account_id": account, "access_token": "FAKE-ONLY"}}

    monkeypatch.setattr(codex, "_read_auth", auth)
    return changed


@pytest.mark.parametrize("account", ["fake-99", None], ids=["different-account", "unreadable"])
def test_r4_expiry_timer_identity_mismatch_preserves_cached_listing(expiry_fleet, listing_clock,
                                                            expiry_home_identity, account):
    service, http = expiry_fleet
    expires = _bank(service, http, 180)
    _hold(service, hold_row=True)
    service.timers.reset_credit_listing_cycle()
    listing_clock[0] += timedelta(hours=1, seconds=1)
    expiry_home_identity["codex-1"] = account

    service.timers.reset_credit_listing_cycle()

    assert http.listed().count("fake-1") == 1
    assert "fake-99" not in http.listed()
    lane = _published_lane(service, "codex-1")
    assert lane["reset_credit_listing"]["status"] == "identity-mismatch"
    assert [datetime.fromisoformat(value) for value in lane["reset_credit_expiries"]] == [expires]


def test_r4_expiry_relist_checks_identity_before_request(expiry_fleet, expiry_home_identity):
    service, http = expiry_fleet
    expires = _bank(service, http, 60)
    _hold(service, hold_row=True)
    service.timers.reset_credit_listing_cycle()
    expiry_home_identity["codex-1"] = "fake-99"
    http.entries["fake-99"] = [_gift("fake-1", expires)]

    service.timers.reset_credits_cycle()

    assert http.listed().count("fake-1") == 1
    assert "fake-99" not in http.listed()
    assert not http.consumed() and not _actions(service)
    assert _published_lane(service, "codex-1")["reset_credit_expiry_skip"] == "identity-mismatch"


def test_r4_expiry_consume_checks_identity_before_action_row(expiry_fleet, expiry_home_identity, monkeypatch):
    service, http = expiry_fleet
    _bank(service, http, 60)
    _hold(service, hold_row=True)
    service.timers.reset_credit_listing_cycle()
    original = CodexAdapter.list_reset_credits

    def relist_then_switch(self, lane, *args, **kwargs):
        answer = original(self, lane, *args, **kwargs)
        if lane.lane_id == "codex-1":
            expiry_home_identity[lane.lane_id] = "fake-99"
        return answer

    monkeypatch.setattr(CodexAdapter, "list_reset_credits", relist_then_switch)
    service.timers.reset_credits_cycle()

    assert http.listed().count("fake-1") == 2
    assert not http.consumed() and not _actions(service)
    assert _published_lane(service, "codex-1")["reset_credit_expiry_skip"] == "identity-mismatch"


def test_expiry_consume_refuses_account_switch_after_claim(expiry_fleet, expiry_home_identity, monkeypatch):
    service, http = expiry_fleet
    timer = service.timers
    _bank(service, http, 60)
    timer.reset_credit_listing_cycle()
    closures = service.store.list_closures("codex-1")
    claim = timer.actions.actions.claim

    def claim_then_switch(action_id, holder, *, now):
        assert claim(action_id, holder, now=now)
        assert service.store.get_action(action_id)["state"] == "executing"
        expiry_home_identity["codex-1"] = "fake-99"
        return True

    monkeypatch.setattr(timer.actions.actions, "claim", claim_then_switch)

    result = _evaluate(service)

    [action] = _actions(service)
    assert result["status"] == action["state"] == "failed"
    assert json.loads(action["result_json"])["status"] == "identity-mismatch"
    assert action["op_key"] in reset_credit_op_keys("codex:fake-1", "gift-fake-1")
    assert service.store.list_closures("codex-1") == closures
    assert http.listed() == ["fake-1", "fake-1"]
    assert not http.consumed()

    expiry_home_identity.clear()
    calls = http.calls[:]
    _evaluate(service)
    assert _actions(service) == [action]
    assert http.calls == calls


@pytest.mark.parametrize("legacy", [False, True], ids=["model-only", "legacy-and-model"])
def test_r4_expiry_model_hold_is_not_account_fence(expiry_fleet, legacy):
    service, http = expiry_fleet
    _bank(service, http, 60)
    if legacy:
        _hold(service, hold_row=False)
    end = iso(service.timers.now() + timedelta(hours=48))
    service.store.add_closure(Closure("codex-1", "gpt-6.2-sol", end,
                                      ClosureReason.OPERATOR_HOLD, ClockSource.REPORTED, "operator"))
    before = service.store.list_closures("codex-1")
    service.timers.reset_credit_listing_cycle()
    # The provider-limit row initially fences every Codex model; the reservation
    # check, not just the reset evaluator, must still refuse every one afterwards.
    decisions = []
    for model, entry in service.policy["models"].items():
        if entry["provider"] != "codex":
            continue
        job = {"job_id": "model-hold-" + model, "tier": "hard", "kind": "dispatch",
               "sandbox": "read-only", "pinned_model": model, "pinned_lane": "codex-1"}
        basis = {}
        decision = service._pick(job, basis=basis)
        assert decision.chosen_lane is None
        decisions.append((basis, decision))

    service.timers.reset_credits_cycle()

    for basis, decision in decisions:
        with service.store.transaction("test.reservation"):
            why, _, standing = service._route_stands(basis, decision)
        assert why is None and standing.chosen_lane is None
    assert not http.consumed() and not _actions(service)
    assert service.store.list_closures("codex-1") == before
    skip = _published_lane(service, "codex-1")["reset_credit_expiry_skip"]
    assert skip in ({"legacy-hold", "model-scope-hold"} if legacy else {"model-scope-hold"})


@pytest.mark.parametrize("indefinite", [False, True], ids=["longer", "no-end"])
def test_r4_expiry_legacy_hold_outlasts_account_row(expiry_fleet, indefinite):
    service, http = expiry_fleet
    _bank(service, http, 60)
    if indefinite:
        with service.store.transaction("lane.held", lane_id="codex-1", data={"until": None}) as conn:
            conn.execute("UPDATE closures SET until_at=until_at WHERE lane_id=? AND released_at IS NULL",
                         ("codex-1",))
    else:
        _hold(service, hold_row=False)  # event until now + 23 h
    end = iso(service.timers.now() + timedelta(hours=12))
    service.store.add_closure(Closure("codex-1", "account", end, ClosureReason.OPERATOR_HOLD,
                                      ClockSource.REPORTED, "operator"))
    before = service.store.list_closures("codex-1")
    service.timers.reset_credit_listing_cycle()

    service.timers.reset_credits_cycle()

    assert not http.consumed() and not _actions(service)
    assert service.store.list_closures("codex-1") == before
    assert _published_lane(service, "codex-1")["reset_credit_expiry_skip"] == "legacy-hold"


def test_r4_expiry_null_end_account_hold_covers_legacy_event(expiry_fleet, monkeypatch):
    service, http = expiry_fleet
    _bank(service, http, 60)
    _hold(service, hold_row=False)
    end = iso(service.timers.now() + timedelta(hours=12))
    service.store.add_closure(Closure("codex-1", "account", end, ClosureReason.OPERATOR_HOLD,
                                      ClockSource.REPORTED, "operator"))
    service.timers.reset_credit_listing_cycle()
    snapshot = service.timers.snapshot()
    # The production schema currently prohibits NULL ends. Simulate a NULL in
    # the query's source rows without changing that schema, so SQL filtering
    # retains its real semantics (notably NULL > now is not true).
    query, one = service.store.query, service.store.one
    source = (
        " FROM (SELECT closure_id,lane_id,scope,CASE WHEN reason='operator-hold' "
        "THEN NULL ELSE until_at END AS until_at,reason,clock_source,source_event,"
        "created_at,released_at FROM closures) AS closures "
    )

    def nullable(sql):
        return sql.replace(" FROM closures ", source)

    monkeypatch.setattr(service.store, "query", lambda sql, params=(): query(nullable(sql), params))
    monkeypatch.setattr(service.store, "one", lambda sql, params=(): one(nullable(sql), params))

    result = service.timers.actions.evaluate(snapshot, now=service.timers.now(), demand=[])

    assert result["status"] == "confirmed"
    [action] = _actions(service)
    assert json.loads(action["request_json"])["hold"] == "operator-hold"
    assert http.consumed() == ["fake-1"]


@pytest.mark.parametrize("probe", ["network-error", "unprobed"])
def test_r4_expiry_listing_unknown_count_qualifies(expiry_fleet, probe):
    service, http = expiry_fleet
    expires = _bank(service, http, 60)
    _hold(service, hold_row=True)
    if probe == "unprobed":
        service.timers.metadata.pop("codex-1")
    else:
        service.timers.metadata["codex-1"] = {"probe_status": "network-error", "verdict": "network-error"}

    service.timers.reset_credit_listing_cycle()

    assert http.listed().count("fake-1") == 1
    assert not http.consumed() and not _actions(service)
    lane = _published_lane(service, "codex-1")
    assert [datetime.fromisoformat(value) for value in lane["reset_credit_expiries"]] == [expires]


def test_r4_expiry_timer_refreshes_cached_gift_even_when_usage_reads_zero(expiry_fleet, listing_clock):
    service, http = expiry_fleet
    _bank(service, http, 180, limited=False)
    service.timers.reset_credit_listing_cycle()
    service.timers.metadata["codex-1"]["reset_credits"]["available"] = 0
    listing_clock[0] += timedelta(hours=1, seconds=1)
    http.entries["fake-1"].clear()

    service.timers.reset_credit_listing_cycle()

    assert http.listed().count("fake-1") == 2
    assert _published_lane(service, "codex-1")["reset_credit_expiries"] == []


def test_r4_expiry_timer_retries_failure_after_five_minutes(expiry_fleet, listing_clock):
    service, http = expiry_fleet
    _bank(service, http, 60)
    http.list_status["fake-1"] = 503
    service.timers.reset_credit_listing_cycle()
    assert http.listed().count("fake-1") == 1
    listing_clock[0] += timedelta(seconds=299)
    service.timers.reset_credit_listing_cycle()
    assert http.listed().count("fake-1") == 1
    listing_clock[0] += timedelta(seconds=2)
    http.list_status["fake-1"] = 200

    service.timers.reset_credit_listing_cycle()

    assert http.listed().count("fake-1") == 2
    assert _published_lane(service, "codex-1")["reset_credit_listing"]["status"] == "ok"


def test_r4_expiry_listing_starts_with_first_probe_cycle(expiry_fleet):
    service, _ = expiry_fleet
    service.timers.start()
    status = service.timers.status()
    listing = datetime.fromisoformat(status["reset_credit_listing"]["next_due"])
    probe = datetime.fromisoformat(status["probe"]["next_due"])
    assert listing <= probe


def test_r4_expiry_failed_initial_listing_names_not_listed(expiry_fleet):
    service, http = expiry_fleet
    _bank(service, http, 180)
    http.list_status["fake-1"] = 503
    service.timers.reset_credit_listing_cycle()
    service.timers.reset_credits_cycle()

    lane = _published_lane(service, "codex-1")
    assert lane["reset_credit_listing"]["status"] == "network-error"
    assert lane["reset_credit_expiry_skip"] == "not-listed"


@pytest.mark.parametrize("payload", [{}, {"credits": None}, {"credits": {"id": "bad"}}],
                         ids=["missing", "null", "object"])
def test_r4_expiry_invalid_listing_response_preserves_cached_gift(expiry_fleet, listing_clock, monkeypatch, payload):
    service, http = expiry_fleet
    expires = _bank(service, http, 180)
    service.timers.reset_credit_listing_cycle()
    listing_clock[0] += timedelta(hours=1, seconds=1)
    original = ExpiryWham.__call__

    def malformed(self, request, timeout):
        status, body = original(self, request, timeout)
        if request.full_url == WHAM_RESET_CREDITS_URL and request.get_header("Chatgpt-account-id") == "fake-1":
            return 200, json.dumps(payload).encode()
        return status, body

    monkeypatch.setattr(ExpiryWham, "__call__", malformed)
    service.timers.reset_credit_listing_cycle()

    lane = _published_lane(service, "codex-1")
    assert lane["reset_credit_listing"]["status"] == "invalid-response"
    assert [datetime.fromisoformat(value) for value in lane["reset_credit_expiries"]] == [expires]


@pytest.mark.parametrize("probe_status", ["ok", "limited"])
@pytest.mark.parametrize("age_s", [3600, 3601], ids=["fresh", "stale"])
def test_r6_zero_probe_excludes_listing_only_if_fresh(expiry_fleet, listing_clock, probe_status, age_s):
    service, http = expiry_fleet
    timer = service.timers
    probe = timer.metadata["codex-1"]
    probe["probe_status"] = probe_status
    probe["checked_at"] = iso(listing_clock[0] - timedelta(seconds=age_s))
    _hold(service, hold_row=True)

    timer.reset_credits_cycle()
    # No listing has yet run on this account. Stale evidence no longer
    # justifies silence about the absence of a listing.
    skip = _published_lane(service, "codex-1").get("reset_credit_expiry_skip")
    timer.reset_credit_listing_cycle()
    if age_s == 3600:
        assert "fake-1" not in http.listed()
        assert skip is None
    else:
        assert "fake-1" in http.listed()
        assert skip == "not-listed"


@pytest.mark.parametrize("malformed", [
    None,
    "x",
    {"reset_type": "codex_rate_limits", "status": "available"},
    {"reset_type": "codex_rate_limits", "status": "available", "id": 5},
    {"reset_type": "codex_rate_limits", "status": "available", "id": ""},
    {"reset_type": "codex_rate_limits", "status": "available", "id": " \t"},
    {"reset_type": "codex_rate_limits", "status": "available", "id": None},
    {"reset_type": "codex_rate_limits", "id": None},
    {"reset_type": "codex_rate_limits", "status": " ", "id": None},
], ids=["null", "string", "missing-id", "numeric-id", "empty-id", "blank-id", "available-null-id",
        "missing-status-null-id", "blank-status-null-id"])
def test_r6_malformed_listing_member_preserves_unknown_action(expiry_fleet, listing_clock, malformed):
    service, http = expiry_fleet
    timer = service.timers
    expires = _bank(service, http, 60)
    timer.reset_credit_listing_cycle()
    http.consume_response = (502, b"{}")
    assert _evaluate(service)["status"] == "unknown"
    [action] = _actions(service)
    previous = timer.actions.expiry_listings["codex-1"]
    listing_clock[0] += timedelta(minutes=6)
    http.entries["fake-1"] = [malformed]

    timer.reset_credit_listing_cycle()

    lane = _published_lane(service, "codex-1")
    assert lane["reset_credit_listing"]["status"] == "invalid-response"
    assert lane["reset_credit_expiries"] == [iso(expires)]
    current = timer.actions.expiry_listings["codex-1"]
    assert current.credits == previous.credits
    assert current.last_success_at == previous.last_success_at
    assert current.keys == previous.keys
    assert _expiry_reconciliations(service) == []
    assert _actions(service) == [action]
    assert _evaluate(service)["status"] == "unsettled-action"


def test_r6_other_reset_type_without_id_still_lists_gift(expiry_fleet):
    service, http = expiry_fleet
    expires = _bank(service, http, 60)
    http.entries["fake-1"].insert(0, {"reset_type": "unfamiliar", "status": "available"})

    service.timers.reset_credit_listing_cycle()

    lane = _published_lane(service, "codex-1")
    assert lane["reset_credit_listing"]["status"] == "ok"
    assert lane["reset_credit_expiries"] == [iso(expires)]
    assert service.timers.actions.expiry_listings["codex-1"].credits == (("gift-fake-1", expires),)


@pytest.mark.parametrize("id_field", [{}, {"id": None}], ids=["missing-id", "null-id"])
def test_expiry_listing_offers_gift_beside_idless_consumed_entry(expiry_fleet, id_field):
    service, http = expiry_fleet
    timer = service.timers
    expires = _bank(service, http, 60)
    [gift] = http.entries["fake-1"]
    gift["id"] = " gift-fake-1 "
    http.entries["fake-1"].insert(0, {"reset_type": "codex_rate_limits", "status": "consumed", **id_field})
    lane = service.store.get_lane("codex-1")

    answer = CodexAdapter(opener=http).list_reset_credits(lane, {}, require_identity=True)
    assert answer["status"] == "ok"
    assert answer["credits"] == [gift]
    assert answer["ambiguous_entries"] == 0
    assert answer["credit_observations"] == [(gift["id"], "available-gift")]

    timer.reset_credit_listing_cycle()
    assert timer.actions.expiry_listings["codex-1"].credits == ((gift["id"], expires),)
    result = _evaluate(service)
    assert result["status"] == "confirmed" and result["trigger_reason"] == "expiry"
    [action] = _actions(service)
    assert json.loads(action["request_json"])["credit_id"] == gift["id"]
    assert http.consumed_credit_ids == [gift["id"]]
    assert http.consumed() == ["fake-1"]


# Round 4: cooldowns, account-local action gating, and listing reconciliation.


@pytest.mark.parametrize("failure", ["network-error", "missing", "outside-window"])
def test_expiry_verify_failure_defers_one_lane_for_five_minutes(expiry_fleet, listing_clock, failure):
    service, http = expiry_fleet
    timer = service.timers
    start = listing_clock[0]
    _bank(service, http, 60, number=1)
    _bank(service, http, 180, number=2)
    # A second valid gift remains on the first lane even when verification
    # returns OK but removes (or revises the expiry of) the chosen gift.
    http.entries["fake-1"].append(_listed_gift("second-fake-1", iso(start + timedelta(minutes=90))))
    timer.reset_credit_listing_cycle()
    if failure == "network-error":
        http.list_status["fake-1"] = 503
    elif failure == "missing":
        http.entries["fake-1"].pop(0)
    else:
        http.entries["fake-1"][0]["expires_at"] = iso(start + timedelta(days=1))

    timer.reset_credits_cycle()
    assert http.listed()[-1:] == ["fake-1"] and http.consumed() == []
    listing_clock[0] = start + timedelta(minutes=1)
    assert timer.reset_credits_cycle()["lane_id"] == "codex-2"
    assert http.listed()[-2:] == ["fake-1", "fake-2"]
    assert http.consumed() == ["fake-2"]
    reason = _published_lane(service, "codex-1")["reset_credit_expiry_skip"]
    assert reason.startswith("verify-failed:")
    if failure == "network-error":
        assert reason == "verify-failed:network-error"

    # At most one fresh list per pass; no extra attempt at the blocked lane.
    before = http.listed()
    listing_clock[0] = start + timedelta(seconds=299)
    timer.reset_credits_cycle()
    assert http.listed() == before
    assert http.consumed() == ["fake-2"]
    listing_clock[0] = start + timedelta(seconds=300)
    timer.reset_credits_cycle()
    assert http.listed() == before + ["fake-1"]


@pytest.mark.parametrize("state", ["pending", "executing", "unknown"])
def test_unsettled_action_only_blocks_its_expiry_lane(expiry_fleet, state):
    service, http = expiry_fleet
    _bank(service, http, 60, number=1)
    _bank(service, http, 90, number=2)
    timer = service.timers
    timer.reset_credit_listing_cycle()
    _existing_action(service, state, lane_id="codex-1")

    assert timer.reset_credits_cycle()["status"] == "confirmed"
    assert http.consumed() == ["fake-2"]
    assert _published_lane(service, "codex-1")["reset_credit_expiry_skip"] == "unsettled-on-lane"
    # Demand redemption still has a fleet-wide gate.
    service.policy["reset_credits"]["expiry_window_h"] = 0
    assert _evaluate(service)["status"] == "unsettled-action"


def test_unsettled_action_on_other_lane_arriving_during_relist_does_not_block(expiry_fleet, monkeypatch):
    service, http = expiry_fleet
    _bank(service, http, 60)
    timer = service.timers
    timer.reset_credit_listing_cycle()
    original = CodexAdapter.list_reset_credits

    def inject_action(*args, **kwargs):
        answer = original(*args, **kwargs)
        _existing_action(service, "pending", lane_id="codex-2")
        return answer

    monkeypatch.setattr(CodexAdapter, "list_reset_credits", inject_action)
    assert timer.reset_credits_cycle()["status"] == "confirmed"
    assert http.consumed() == ["fake-1"]
    assert len(_actions(service)) == 2


def _expiry_reconciliations(service):
    # Store.add_event also emits a kind-only audit row; only the payload
    # carrying an action id is reconciliation evidence.
    return [data for event in service.store.list_events()
            if event["kind"] == "action.reconciled"
            and (data := json.loads(event["data_json"])).get("action_id")]


@pytest.mark.parametrize("state", ["unknown"])
def test_expiry_action_is_not_reconciled_by_usage(expiry_fleet, listing_clock, state):
    service, http = expiry_fleet
    _bank(service, http, 60, limited=False)
    timer = service.timers
    timer.reset_credit_listing_cycle()
    if state == "unknown":
        http.consume_response = (502, b"{}")
    assert _evaluate(service)["status"] == state
    listing_clock[0] += timedelta(minutes=3)
    result = timer.actions.settle_by_usage(
        "codex-1", {"status": "ok", "limit_reached": False, "checked_at": iso(listing_clock[0])},
        now=listing_clock[0],
    )
    assert result is None
    assert _expiry_reconciliations(service) == []
    assert _actions(service)[0]["state"] == state


def test_confirmed_expiry_settles_from_usage_and_retires_override(expiry_fleet, listing_clock):
    service, http = expiry_fleet
    timer = service.timers
    lane_id = "codex-1"
    _bank(service, http, 60, limited=False)
    timer.reset_credit_listing_cycle()
    assert _evaluate(service)["status"] == "confirmed"
    [action] = _actions(service)
    assert timer.actions.confirmed_override(lane_id, now=listing_clock[0])["action_id"] == action["action_id"]

    service.store.add_closure(Closure(lane_id, "gpt-6-astra", iso(listing_clock[0] + timedelta(hours=1)),
                                      ClosureReason.COOLDOWN, ClockSource.GUESSED, "fixture"))
    listing_clock[0] += timedelta(minutes=3)
    result = timer.actions.settle_by_usage(
        lane_id, {"status": "ok", "limit_reached": False, "checked_at": iso(listing_clock[0])},
        now=listing_clock[0],
    )

    assert result == {
        "action_id": action["action_id"], "effective_state": "settled", "outcome": "usage-open",
        "observed_at": iso(listing_clock[0]), "original_state": "confirmed", "reconciled_at": iso(listing_clock[0]),
    }
    assert _expiry_reconciliations(service) == [result]
    [cooldown] = service.store.list_closures(lane_id)
    assert cooldown["released_at"] == iso(listing_clock[0])
    assert timer.actions.confirmed_override(lane_id, now=listing_clock[0]) is None


def test_expiry_listing_after_restart_settles_unknown_with_zero_count(expiry_fleet, listing_clock):
    service, http = expiry_fleet
    timer = service.timers
    lane_id = "codex-1"
    _bank(service, http, 60, limited=False)
    timer.reset_credit_listing_cycle()
    http.consume_response = (502, b"{}")
    assert _evaluate(service)["status"] == "unknown"
    [action] = _actions(service)
    http.entries["fake-1"].clear()
    timer.metadata[lane_id]["reset_credits"] = {"available": 0, "applicable": 0}
    timer.actions = ResetCredits(service.store, timer.policy, adapter_factory=lambda lane: timer.adapter_factory(lane.provider),
                                 inhibit=timer.actions.inhibit)
    assert timer.actions.expiry_listings == {}
    listing_clock[0] += timedelta(seconds=121)
    assert _evaluate(service)["status"] == "unsettled-action"
    http.calls.clear()

    timer.reset_credit_listing_cycle()

    assert http.listed() == ["fake-1"]
    assert not http.consumed()
    [reconciliation] = _expiry_reconciliations(service)
    assert reconciliation["action_id"] == action["action_id"]
    assert reconciliation["outcome"] == "listing-absent"
    assert _evaluate(service)["status"] == "interval-blocked"


def test_unsettled_expiry_listing_retries_after_five_minutes_unless_latched(expiry_fleet, listing_clock):
    service, http = expiry_fleet
    timer = service.timers
    lane_id = "codex-1"
    _bank(service, http, 60, limited=False)
    timer.reset_credit_listing_cycle()
    http.consume_response = (502, b"{}")
    assert _evaluate(service)["status"] == "unknown"
    http.entries["fake-1"].clear()
    timer.metadata[lane_id]["reset_credits"] = {"available": 0, "applicable": 0}
    http.calls.clear()

    listing_clock[0] += timedelta(seconds=299)
    timer.reset_credit_listing_cycle()
    assert http.listed() == []

    listing_clock[0] += timedelta(seconds=2)
    timer.metadata[lane_id]["probe_status"] = "revoked"
    timer.reset_credit_listing_cycle()
    assert http.listed() == []

    timer.metadata[lane_id]["probe_status"] = "ok"
    timer.reset_credit_listing_cycle()
    assert http.listed() == ["fake-1"]
    [reconciliation] = _expiry_reconciliations(service)
    assert reconciliation["outcome"] == "listing-absent"


@pytest.mark.parametrize("outcome", ["listing-absent", "listing-absent-expired", "listing-still-available"])
def test_expiry_unknown_settles_only_from_a_delayed_successful_listing(expiry_fleet, listing_clock, outcome):
    service, http = expiry_fleet
    timer = service.timers
    start = listing_clock[0]
    _bank(service, http, 3 if outcome == "listing-absent-expired" else 60)
    _hold(service, hold_row=True)
    timer.reset_credit_listing_cycle()
    http.consume_response = (502, b"{}")
    assert _evaluate(service)["status"] == "unknown"
    [original] = _actions(service)
    if outcome != "listing-still-available":
        http.entries["fake-1"].clear()
    far = start + timedelta(days=14)
    http.entries["fake-1"].append(_listed_gift("far-away", iso(far)))

    # A restart discards listing memory; even a new successful listing
    # must not settle before updated_at + 120 seconds.
    timer.actions.expiry_listings.clear()
    listing_clock[0] = start + timedelta(seconds=119)
    timer.reset_credit_listing_cycle()
    assert _expiry_reconciliations(service) == []
    assert all(not row["released_at"] for row in service.store.list_closures("codex-1"))

    timer.actions.expiry_listings.clear()
    listing_clock[0] = start + timedelta(seconds=181 if outcome == "listing-absent-expired" else 120)
    timer.reset_credit_listing_cycle()
    [reconciliation] = _expiry_reconciliations(service)
    assert reconciliation == {
        "action_id": original["action_id"], "effective_state": "settled", "original_state": "unknown",
        "outcome": outcome, "observed_at": iso(listing_clock[0]), "reconciled_at": iso(listing_clock[0]),
    }
    assert _actions(service) == [original]
    closures = service.store.list_closures("codex-1")
    assert all(not row["released_at"] for row in closures if row["reason"] == "operator-hold")
    assert bool(next(row["released_at"] for row in closures if row["reason"] == "provider-limit")) == (
        outcome == "listing-absent"
    )
    if outcome != "listing-still-available":
        assert _published_lane(service, "codex-1")["reset_credit_expiries"] == [iso(far)]
    else:
        timer.reset_credits_cycle()
        assert _published_lane(service, "codex-1")["reset_credit_expiry_skip"] == "fenced-not-spent"
    assert http.consumed() == ["fake-1"]


def test_expiry_relist_can_settle_an_older_unsettled_action(expiry_fleet, listing_clock, monkeypatch):
    service, http = expiry_fleet
    timer = service.timers
    _bank(service, http, 60)
    timer.reset_credit_listing_cycle()
    original = CodexAdapter.list_reset_credits

    def inject_old_action(*args, **kwargs):
        answer = original(*args, **kwargs)
        lane = service.store.get_lane("codex-1")
        older = iso(listing_clock[0] - timedelta(seconds=120))
        service.store.add_action(
            action_id="older-expiry", kind="reset-credit", subject=lane.lane_id, state="unknown",
            op_key=reset_credit_op_keys(lane.account_key, "older-gift")[0], created_at=older, updated_at=older,
            request_json=json.dumps({"trigger_reason": "expiry", "job_id": None, "account_key": lane.account_key,
                                     "lane_id": lane.lane_id, "credit_id": "older-gift",
                                     "expires_at": iso(listing_clock[0] + timedelta(minutes=30))}),
        )
        return answer

    monkeypatch.setattr(CodexAdapter, "list_reset_credits", inject_old_action)
    assert _evaluate(service)["status"] == "confirmed"
    [reconciliation] = _expiry_reconciliations(service)
    assert reconciliation["outcome"] == "listing-absent"
    assert reconciliation["action_id"] == "older-expiry"
    assert http.consumed() == ["fake-1"]


def test_confirmed_expiry_spend_removes_only_spent_pair_from_status(expiry_fleet, listing_clock):
    service, http = expiry_fleet
    timer = service.timers
    _bank(service, http, 180)
    far = listing_clock[0] + timedelta(days=14)
    http.entries["fake-1"].insert(0, _listed_gift("far-withheld", iso(far)))
    timer.reset_credit_listing_cycle()

    assert timer.reset_credits_cycle()["status"] == "confirmed"
    raw, lanes = _listing_status(service)
    assert lanes["codex-1"]["reset_credit_expiries"] == [iso(far)]
    assert lanes["codex-1"]["reset_credit_listing"]["status"] == "ok"
    assert "far-withheld" not in raw and "gift-fake-1" not in raw
    [action] = _actions(service)
    assert json.loads(action["request_json"])["credit_id"] == "gift-fake-1"


def test_next_successful_listing_checks_confirmed_credit_is_gone(expiry_fleet, listing_clock):
    service, http = expiry_fleet
    timer = service.timers
    _bank(service, http, 180)
    timer.reset_credit_listing_cycle()
    assert timer.reset_credits_cycle()["status"] == "confirmed"

    # ExpiryWham intentionally leaves entries untouched after consume, so
    # this simulates the provider still listing a confirmed credit.
    listing_clock[0] += timedelta(hours=1, seconds=1)
    timer.reset_credit_listing_cycle()
    assert _published_lane(service, "codex-1")["reset_credit_expiry_skip"] == "spent-still-listed"
    timer.reset_credits_cycle()
    assert _published_lane(service, "codex-1")["reset_credit_expiry_skip"] == "spent-still-listed"
    assert http.consumed() == ["fake-1"] and len(_actions(service)) == 1


@pytest.mark.parametrize("refusal", ["429", "marker", "cancel"])
def test_not_spent_expiry_action_stays_fenced_and_names_the_forfeit(expiry_fleet, refusal, monkeypatch):
    service, http = expiry_fleet
    timer = service.timers
    _bank(service, http, 60)
    timer.reset_credit_listing_cycle()
    if refusal == "429":
        http.consume_response = (429, b'{"error":{"code":"rate_limited"}}')
    else:
        original = timer.actions.actions.claim
        def claim_then_refuse(*args, **kwargs):
            claimed = original(*args, **kwargs)
            assert claimed
            if refusal == "marker":
                (service.root / "no-reset").touch()
            else:
                timer.cancel.set()
            return claimed
        monkeypatch.setattr(timer.actions.actions, "claim", claim_then_refuse)
    assert timer.reset_credits_cycle()["status"] == "failed"
    (service.root / "no-reset").unlink(missing_ok=True)
    timer.cancel.clear()
    http.consume_response = None
    before = http.calls[:]

    timer.reset_credits_cycle()
    assert http.calls == before
    assert len(_actions(service)) == 1
    assert _published_lane(service, "codex-1")["reset_credit_expiry_skip"] == "fenced-not-spent"


def test_waiting_demand_spends_lanes_soonest_credit_not_provider_first(expiry_fleet, monkeypatch):
    from tests.fake.test_reset_credit_incident import submit, state_of

    service, http = expiry_fleet
    timer = service.timers
    now = timer.now()
    # All six are limited; the furthest reset is lane 6.
    for number in range(1, 7):
        limit(service, number)
        timer.metadata[f"codex-{number}"]["checked_at"] = iso(now)
    http.entries["fake-6"] = [
        _listed_gift("never", None),
        _listed_gift("far-away", iso(now + timedelta(days=14))),
        _listed_gift("first-to-expire", iso(now + timedelta(hours=7))),
    ]
    sent = []
    original = CodexAdapter.consume_reset_credit

    def capture(self, lane, credit, *args, **kwargs):
        sent.append(credit["id"])
        return original(self, lane, credit, *args, **kwargs)

    monkeypatch.setattr(CodexAdapter, "consume_reset_credit", capture)
    job = submit(service, "demand-expiry-order")
    service._admit()
    assert state_of(service, job) == ("waiting", "capacity")

    result = timer.reset_credits_cycle()
    assert result["status"] == "confirmed" and result["trigger_reason"] == "waiting-demand"
    assert sent == ["first-to-expire"]
    [action] = _actions(service)
    assert json.loads(action["request_json"])["credit_id"] == "first-to-expire"


@pytest.mark.parametrize("id_field", [{}, {"id": None}], ids=["missing-id", "null-id"])
def test_waiting_demand_offers_gift_beside_idless_consumed_entry(expiry_fleet, id_field):
    from tests.fake.test_reset_credit_incident import submit, state_of

    service, http = expiry_fleet
    timer = service.timers
    now = timer.now()
    for number in range(1, 7):
        limit(service, number)
        timer.metadata[f"codex-{number}"]["checked_at"] = iso(now)
    http.entries["fake-6"] = [
        {"reset_type": "codex_rate_limits", "status": "consumed", **id_field},
        _gift("fake-6", now + timedelta(hours=7)),
    ]
    job = submit(service, "demand-idless-consumed")
    service._admit()
    assert state_of(service, job) == ("waiting", "capacity")

    result = timer.reset_credits_cycle()

    assert result["status"] == "confirmed" and result["trigger_reason"] == "waiting-demand"
    [action] = _actions(service)
    assert json.loads(action["request_json"])["credit_id"] == "gift-fake-6"
    assert http.consumed() == ["fake-6"]


def test_expiry_status_does_not_call_a_confirmed_demand_credit_unspent(expiry_fleet, listing_clock):
    from tests.fake.test_reset_credit_incident import submit, state_of

    service, http = expiry_fleet
    timer = service.timers
    for number in range(1, 7):
        limit(service, number)
    listing_clock[0] = datetime.now(timezone.utc).replace(microsecond=0)
    near = listing_clock[0] + timedelta(hours=7)
    far = listing_clock[0] + timedelta(days=14)
    http.entries["fake-6"] = [_listed_gift("near-demand", iso(near)),
                             _listed_gift("far-demand", iso(far))]
    timer.reset_credit_listing_cycle()
    job = submit(service, "demand-expiry-status")
    service._admit()
    assert state_of(service, job) == ("waiting", "capacity")
    result = timer.reset_credits_cycle()
    assert result["status"] == "confirmed" and result["trigger_reason"] == "waiting-demand"
    assert _published_lane(service, "codex-6")["reset_credit_expiries"] == [iso(far)]

    # This fake still lists confirmed gifts. When the now in-window credit
    # reappears, it is a confirmation/listing discrepancy, not an unspent
    # refusal. The existing op-key fence still prevents a retry.
    listing_clock[0] += timedelta(hours=2)
    timer.reset_credit_listing_cycle()
    timer.reset_credits_cycle()
    assert _published_lane(service, "codex-6")["reset_credit_expiry_skip"] == "spent-still-listed"
    assert http.consumed() == ["fake-6"]


def test_expiry_op_key_fence_covers_every_action_kind(expiry_fleet):
    service, http = expiry_fleet
    _bank(service, http, 30, number=1)
    _bank(service, http, 60, number=2)
    service.timers.reset_credit_listing_cycle()
    lane = service.store.get_lane("codex-1")
    now = iso(service.timers.now())
    service.store.add_action(action_id="fixture-other-kind", kind="fixture-other",
                             subject=lane.lane_id, state="failed",
                             op_key=reset_credit_op_keys(lane.account_key, "gift-fake-1")[0],
                             created_at=now, updated_at=now)

    # C-19.1's op keys are globally unique, not just within reset-credit.
    # The earliest fenced credit must not prevent the next lane's selection.
    result = _evaluate(service)
    assert result["status"] == "confirmed" and result["lane_id"] == "codex-2"
    assert http.consumed() == ["fake-2"]


def _expiry_skip_events(service):
    return [json.loads(event["data_json"]) for event in service.store.list_events()
            if event["kind"] == "reset-credit.expiry-skip"]


def test_disabled_lane_without_listing_does_not_publish_latched_skip(expiry_fleet):
    service, http = expiry_fleet
    timer = service.timers
    lane_id = "codex-1"
    service.store.update_lane(lane_id, enabled=0)
    timer.metadata[lane_id]["probe_status"] = "expired-token"

    timer.reset_credits_cycle()

    assert lane_id not in timer.actions.expiry_listings
    assert _published_lane(service, lane_id).get("reset_credit_expiry_skip") is None
    assert _expiry_skip_events(service) == []
    assert not http.listed() and not http.consumed() and not _actions(service)


@pytest.mark.parametrize("probe_status", ["no-auth", "expired-token"])
def test_held_lane_without_listing_names_latched_skip(expiry_fleet, probe_status):
    service, http = expiry_fleet
    lane_id = "codex-1"
    _bank(service, http, 60)
    _hold(service, hold_row=True)
    timer = service.timers
    timer.metadata[lane_id]["probe_status"] = probe_status

    timer.reset_credit_listing_cycle()
    for _ in range(2):
        timer.reset_credits_cycle()

    assert lane_id not in timer.actions.expiry_listings
    assert not http.listed() and not http.consumed() and not _actions(service)
    assert _published_lane(service, lane_id)["reset_credit_expiry_skip"] == "latched"
    event = {"lane_id": lane_id, "reason": "latched", "expires_at": None}
    assert _expiry_skip_events(service) == [event]

    # A usable probe still reports not-listed until the listing timer runs.
    timer.metadata[lane_id]["probe_status"] = "limited"
    timer.reset_credits_cycle()

    assert _published_lane(service, lane_id)["reset_credit_expiry_skip"] == "not-listed"
    assert _expiry_skip_events(service) == [event, {**event, "reason": "not-listed"}]


def test_expiry_skip_events_record_changes_and_clear_once(expiry_fleet, listing_clock):
    service, http = expiry_fleet
    timer = service.timers
    expires = _bank(service, http, 60)
    http.entries["fake-1"].insert(0, _listed_gift("later-gift-withheld", iso(expires + timedelta(minutes=15))))
    _hold(service, hold_row=False)
    timer.reset_credit_listing_cycle()

    for _ in range(2):
        timer.reset_credits_cycle()

    event = {"lane_id": "codex-1", "reason": "legacy-hold", "expires_at": iso(expires)}
    assert _expiry_skip_events(service) == [event]

    service.store.update_lane("codex-1", enabled=0)
    timer.reset_credits_cycle()

    changed = {**event, "reason": "disabled"}
    assert _expiry_skip_events(service) == [event, changed]

    listing_clock[0] = expires + timedelta(minutes=15)
    for _ in range(2):
        timer.reset_credits_cycle()

    assert [item for item in _expiry_skip_events(service) if item["lane_id"] == "codex-1"] == [
        event, changed, {**event, "reason": "missed"},
    ]
    raw_events = json.dumps(service.store.list_events())
    assert "gift-fake-1" not in raw_events and "later-gift-withheld" not in raw_events
    assert http.listed() == ["fake-1"] and not http.consumed()


def test_expiry_skip_event_changes_when_soonest_expiry_changes(expiry_fleet, listing_clock):
    service, http = expiry_fleet
    timer = service.timers
    expires = _bank(service, http, 60)
    later = expires + timedelta(minutes=90)
    http.entries["fake-1"].insert(0, _listed_gift("later-gift-withheld", iso(later)))
    _hold(service, hold_row=False)
    timer.reset_credit_listing_cycle()
    timer.reset_credits_cycle()

    listing_clock[0] = expires - timedelta(minutes=2)
    timer.reset_credits_cycle()

    event = {"lane_id": "codex-1", "reason": "legacy-hold", "expires_at": iso(expires)}
    assert _expiry_skip_events(service) == [event, {**event, "expires_at": iso(later)}]
    listing_clock[0] = expires
    timer.reset_credits_cycle()
    assert [item for item in _expiry_skip_events(service) if item["lane_id"] == "codex-1"] == [
        event, {**event, "expires_at": iso(later)}, {**event, "reason": "missed"},
    ]


def test_expiry_skip_marks_missed_at_deadline_not_at_margin(expiry_fleet, listing_clock):
    service, http = expiry_fleet
    timer = service.timers
    expires = _bank(service, http, 30)
    _hold(service, hold_row=False)
    timer.reset_credit_listing_cycle()
    timer.reset_credits_cycle()

    event = {"lane_id": "codex-1", "reason": "legacy-hold", "expires_at": iso(expires)}
    assert _expiry_skip_events(service) == [event]

    listing_clock[0] = expires - timedelta(minutes=2)
    timer.reset_credits_cycle()
    assert _expiry_skip_events(service) == [event]

    listing_clock[0] = expires
    for _ in range(2):
        timer.reset_credits_cycle()
    assert _expiry_skip_events(service) == [event, {**event, "reason": "missed"}]
    assert not http.consumed()


def test_expiry_skip_marks_missed_when_successful_listing_drops_expired_gift(expiry_fleet, listing_clock):
    service, http = expiry_fleet
    timer = service.timers
    expires = _bank(service, http, 65)
    _hold(service, hold_row=False)
    timer.reset_credit_listing_cycle()
    timer.reset_credits_cycle()
    event = {"lane_id": "codex-1", "reason": "legacy-hold", "expires_at": iso(expires)}

    listing_clock[0] = expires - timedelta(minutes=1)
    timer.reset_credits_cycle()
    listing_clock[0] = expires
    http.entries["fake-1"].clear()
    timer.reset_credit_listing_cycle()
    assert timer.actions.expiry_listings["codex-1"].credits == ()
    for _ in range(2):
        timer.reset_credits_cycle()
    assert [item for item in _expiry_skip_events(service) if item["lane_id"] == "codex-1"] == [
        event, {**event, "reason": "missed"},
    ]


@pytest.mark.parametrize("outcome", ["confirmed", "listing-absent"])
def test_expiry_skip_is_not_missed_after_operator_spend_between_passes(expiry_fleet, listing_clock, outcome):
    service, http = expiry_fleet
    timer = service.timers
    expires = _bank(service, http, 30)
    timer.reset_credit_listing_cycle()
    http.list_status["fake-1"] = 503
    timer.reset_credits_cycle()
    event = {"lane_id": "codex-1", "reason": "verify-failed:network-error", "expires_at": iso(expires)}
    assert _expiry_skip_events(service) == [event]

    listing_clock[0] += timedelta(seconds=301)
    http.list_status["fake-1"] = 200
    if outcome == "listing-absent":
        http.consume_response = (502, b"{}")
    result = _evaluate(service, target_lane_id="codex-1")
    assert result["status"] == ("unknown" if outcome == "listing-absent" else "confirmed")
    http.entries["fake-1"].clear()
    if outcome == "listing-absent":
        listing_clock[0] += timedelta(seconds=301)
        timer.reset_credit_listing_cycle()
        assert _expiry_reconciliations(service)[0]["outcome"] == "listing-absent"
    # The next automatic reset pass is not until after the gift's deadline.
    listing_clock[0] = expires + timedelta(seconds=1)
    for _ in range(2):
        timer.reset_credits_cycle()
    assert _expiry_skip_events(service) == [event, {**event, "reason": "cleared"}]
    assert http.consumed() == ["fake-1"]


def test_initial_failed_listing_persists_one_null_expiry_skip(expiry_fleet, listing_clock):
    service, http = expiry_fleet
    _bank(service, http, 60)
    http.list_status["fake-1"] = 503
    timer = service.timers
    timer.reset_credit_listing_cycle()
    for _ in range(2):
        timer.reset_credits_cycle()

    event = {"lane_id": "codex-1", "reason": "not-listed", "expires_at": None}
    assert _expiry_skip_events(service) == [event]
    assert not http.consumed()
    # A successful listing clears that diagnostic; the spend is confirmed.
    http.list_status["fake-1"] = 200
    listing_clock[0] += timedelta(seconds=301)
    timer.reset_credit_listing_cycle()
    for _ in range(2):
        timer.reset_credits_cycle()
    assert _expiry_skip_events(service) == [event, {**event, "reason": "cleared"}]
    assert http.consumed() == ["fake-1"]


def test_expiry_skip_after_restart_uses_unsettled_action_expiry(expiry_fleet, listing_clock):
    service, http = expiry_fleet
    timer = service.timers
    expires = _bank(service, http, 60, limited=False)
    timer.reset_credit_listing_cycle()
    http.consume_response = (502, b"{}")
    assert _evaluate(service)["status"] == "unknown"

    timer.actions = ResetCredits(service.store, timer.policy,
                                 adapter_factory=lambda lane: timer.adapter_factory(lane.provider),
                                 inhibit=timer.actions.inhibit)
    timer.metadata["codex-1"]["reset_credits"] = {"available": 0, "applicable": 0}
    assert timer.actions.expiry_listings == {}
    before = len(_expiry_skip_events(service))
    listing_clock[0] += timedelta(seconds=121)
    for _ in range(2):
        assert timer.reset_credits_cycle()["status"] == "unsettled-action"
        assert _published_lane(service, "codex-1")["reset_credit_expiry_skip"] == "unsettled-on-lane"
    assert _expiry_skip_events(service)[before:] == [
        {"lane_id": "codex-1", "reason": "unsettled-on-lane", "expires_at": iso(expires)},
    ]


@pytest.mark.parametrize("options", [{"dry_run": True}, {"target_lane_id": "codex-1"}],
                         ids=["preview", "operator"])
def test_expiry_skip_events_only_record_automatic_passes(expiry_fleet, options):
    service, http = expiry_fleet
    _bank(service, http, 60)
    _hold(service, hold_row=False)
    service.timers.reset_credit_listing_cycle()

    result = _evaluate(service, **options)

    assert result["expiry_skips"] == [{"lane_id": "codex-1", "reason": "legacy-hold"}]
    assert _expiry_skip_events(service) == []


@pytest.mark.parametrize("gate", ["disabled", "inhibited"])
def test_automatic_global_gate_clears_published_expiry_skip(expiry_fleet, gate):
    service, http = expiry_fleet
    timer = service.timers
    _bank(service, http, 60)
    _hold(service, hold_row=False)
    timer.reset_credit_listing_cycle()
    timer.reset_credits_cycle()
    assert _published_lane(service, "codex-1")["reset_credit_expiry_skip"] == "legacy-hold"

    if gate == "disabled":
        service.policy["reset_credits"]["enabled"] = False
    else:
        (service.root / "no-reset").touch()

    assert timer.reset_credits_cycle()["status"] == gate
    assert "reset_credit_expiry_skip" not in _published_lane(service, "codex-1")
    assert timer.actions._expiry_skips == {}


def test_credit_expiry_accepts_lowercase_z():
    assert credit_expiry({"expires_at": "2026-12-10T16:20:00.500z"}) == PARSED_EXPIRY


def test_unparsed_expiry_is_counted_and_named_without_publishing_value(expiry_fleet, listing_clock):
    service, http = expiry_fleet
    timer = service.timers
    limit(service, 1)
    outside_window = listing_clock[0] + timedelta(days=1)
    http.entries["fake-1"] = [
        _listed_gift("bad-gift-withheld", "garbage-expiry-withheld"),
        _listed_gift("null-expiry-gift-withheld", None),
        _listed_gift("outside-window-gift-withheld", iso(outside_window)),
    ]
    timer.reset_credit_listing_cycle()
    timer.reset_credits_cycle()

    raw, lanes = _listing_status(service)
    lane = lanes["codex-1"]
    count = lane["reset_credit_listing"]["unparsed_expiries"]
    assert type(count) is int and count == 1
    assert lane["reset_credit_expiries"] == [iso(outside_window)]
    assert lane["reset_credit_expiry_skip"] == "unparsed-expiry"
    assert "-withheld" not in raw
    assert not http.consumed()


def test_listing_http_error_does_not_publish_provider_body(expiry_fleet, monkeypatch):
    service, http = expiry_fleet
    limit(service, 1)
    original = ExpiryWham.__call__

    def refused(self, request, timeout):
        status, body = original(self, request, timeout)
        if request.full_url == WHAM_RESET_CREDITS_URL and request.get_header("Chatgpt-account-id") == "fake-1":
            return 403, b'{"error":{"code":"code-withheld","message":"body-withheld"}}'
        return status, body

    monkeypatch.setattr(ExpiryWham, "__call__", refused)
    service.timers.reset_credit_listing_cycle()

    raw, lanes = _listing_status(service)
    assert lanes["codex-1"]["reset_credit_listing"]["status"] == "http-error"
    assert "-withheld" not in raw
    assert http.listed() == ["fake-1"] and not http.consumed()


def test_disabled_expiry_action_does_not_block_other_demand_forever(expiry_fleet, listing_clock):
    service, http = expiry_fleet
    timer = service.timers
    lane_id = "codex-1"
    _bank(service, http, 60)
    timer.reset_credit_listing_cycle()
    http.consume_response = (502, b"{}")
    assert _evaluate(service)["status"] == "unknown"
    [original] = _actions(service)
    closures = service.store.list_closures(lane_id)
    assert closures and all(row["released_at"] is None for row in closures)
    service.store.update_lane(lane_id, enabled=False)
    timer.actions = ResetCredits(service.store, timer.policy,
                                 adapter_factory=lambda lane: timer.adapter_factory(lane.provider),
                                 inhibit=timer.actions.inhibit)
    http.calls.clear()
    listing_clock[0] += timedelta(days=8)

    assert timer.reset_credits_cycle()["status"] != "unsettled-action"

    [reconciliation] = _expiry_reconciliations(service)
    assert reconciliation == {
        "action_id": original["action_id"], "effective_state": "settled", "original_state": "unknown",
        "outcome": "expired-unobserved", "observed_at": iso(listing_clock[0]),
        "reconciled_at": iso(listing_clock[0]),
    }
    assert _actions(service) == [original]  # preserve both the op-key fence and original consume result
    assert service.store.list_closures(lane_id) == closures
    assert not http.listed() and not http.consumed()
    timer.reset_credits_cycle()
    assert _expiry_reconciliations(service) == [reconciliation]


@pytest.mark.parametrize(("state", "gate"), [
    ("pending", None), ("executing", None), ("unknown", None),
    ("unknown", "disabled"), ("unknown", "inhibited"), ("unknown", "zero-window"),
], ids=["pending", "executing", "unknown", "disabled", "inhibited", "zero-window"])
def test_terminal_expiry_settlement_waits_for_grace_and_claims_no_spend(expiry_fleet, listing_clock, state, gate):
    service, http = expiry_fleet
    timer = service.timers
    lane_id = "codex-1"
    lane = service.store.get_lane(lane_id)
    expires = listing_clock[0] + timedelta(minutes=3)
    stamp = iso(listing_clock[0])
    service.store.add_action(
        action_id="unobservable", kind="reset-credit", subject=lane_id, state=state,
        created_at=stamp, updated_at=stamp, op_key=reset_credit_op_keys(lane.account_key, "gift-unobservable")[0],
        request_json=json.dumps({"trigger_reason": "expiry", "account_key": lane.account_key,
                                 "lane_id": lane_id, "credit_id": "gift-unobservable",
                                 "expires_at": iso(expires)}),
    )
    [original] = _actions(service)
    service.store.update_lane(lane_id, enabled=False)
    listing_clock[0] = expires + timedelta(seconds=3599)
    assert timer.reset_credits_cycle()["status"] == "unsettled-action"
    assert _expiry_reconciliations(service) == []

    if gate == "disabled":
        service.policy["reset_credits"]["enabled"] = False
    elif gate == "inhibited":
        (service.root / "no-reset").touch()
    elif gate == "zero-window":
        service.policy["reset_credits"]["expiry_window_h"] = 0
    listing_clock[0] = expires + timedelta(seconds=3601)
    assert timer.reset_credits_cycle()["status"] != "unsettled-action"

    [reconciliation] = _expiry_reconciliations(service)
    assert reconciliation["outcome"] == "expired-unobserved"
    assert reconciliation["original_state"] == state
    assert _actions(service) == [original]
    assert timer.actions._recent_resets(listing_clock[0]) == []
    assert timer.actions.confirmed_override(lane_id, now=listing_clock[0]) is None
    assert not http.consumed()


def test_expiry_listing_still_settles_before_terminal_grace(expiry_fleet, listing_clock):
    service, http = expiry_fleet
    timer = service.timers
    expires = _bank(service, http, 3)
    timer.reset_credit_listing_cycle()
    http.consume_response = (502, b"{}")
    assert _evaluate(service)["status"] == "unknown"
    [original] = _actions(service)
    closures = service.store.list_closures("codex-1")
    http.entries["fake-1"].clear()
    listing_clock[0] = expires + timedelta(minutes=5)
    assert timer.reset_credits_cycle()["status"] == "unsettled-action"

    timer.reset_credit_listing_cycle()

    [reconciliation] = _expiry_reconciliations(service)
    assert reconciliation["outcome"] == "listing-absent-expired"
    assert _actions(service) == [original]
    assert service.store.list_closures("codex-1") == closures
    listing_clock[0] = expires + timedelta(hours=2)
    timer.reset_credits_cycle()
    assert _expiry_reconciliations(service) == [reconciliation]


@pytest.mark.parametrize("new_evidence", ["new-closure", "repeat-report", "same-second", "none"])
def test_listing_settlement_preserves_newer_limit(expiry_fleet, listing_clock, monkeypatch, new_evidence):
    from subfleet import store as store_module

    service, http = expiry_fleet
    timer = service.timers
    lane_id = "codex-1"
    # The store's event timestamps must follow the same clock as action publication.
    monkeypatch.setattr(store_module, "utc_now", lambda: iso(listing_clock[0]))
    _bank(service, http, 60, limited=new_evidence != "new-closure")
    timer.reset_credit_listing_cycle()
    http.consume_response = (502, b"{}")
    assert _evaluate(service)["status"] == "unknown"
    [original] = _actions(service)
    http.entries["fake-1"].clear()
    if new_evidence != "same-second":
        listing_clock[0] += timedelta(minutes=1)
    if new_evidence == "new-closure":
        service.store.put_closure(Closure(lane_id, "account", iso(listing_clock[0] + timedelta(days=2)),
                                          ClosureReason.PROVIDER_LIMIT, ClockSource.REPORTED, "attempt"))
    elif new_evidence in ("repeat-report", "same-second"):
        # A later report of an existing closure can leave all closure fields unchanged;
        # the event is the only durable trace of the newer evidence.
        [old] = service.store.list_closures(lane_id)
        service.store.put_closure(Closure(lane_id, "account", old["until_at"],
                                          ClosureReason.PROVIDER_LIMIT, ClockSource.REPORTED, old["source_event"]))
        assert service.store.list_closures(lane_id) == [old]
    [closure] = service.store.list_closures(lane_id)
    listing_clock[0] += timedelta(seconds=301)

    timer.reset_credit_listing_cycle()

    [reconciliation] = _expiry_reconciliations(service)
    assert reconciliation["outcome"] == "listing-absent"
    assert _actions(service) == [original]
    [after] = service.store.list_closures(lane_id)
    assert after["closure_id"] == closure["closure_id"]
    assert after["released_at"] == (iso(listing_clock[0]) if new_evidence == "none" else None)


# Round 7: ambiguous listings, claim ordering, hold audits, and non-spend intervals.


@pytest.mark.parametrize(("ambiguous", "outcome"), [
    ({}, "listing-absent"),
    ({"reset_type": "codex_rate_limits", "id": "gift-fake-1"}, "listing-absent"),
    ({"reset_type": "", "id": "other", "status": "available"}, "listing-still-available"),
    ({"reset_type": 5}, "listing-absent-expired"),
    ({"reset_type": "codex_rate_limits", "id": "gift-fake-1", "status": ""}, "listing-absent"),
    ({"reset_type": "codex_rate_limits", "id": "gift-fake-1", "status": 5}, "listing-absent"),
    ({"reset_type": " ", "id": "other", "status": "available"}, "listing-absent"),
], ids=["empty-dict", "missing-status", "empty-reset-type", "numeric-reset-type",
        "empty-status", "numeric-status", "blank-reset-type"])
def test_r7_ambiguous_listing_cannot_settle_unknown(expiry_fleet, listing_clock, ambiguous, outcome):
    service, http = expiry_fleet
    timer = service.timers
    expires = _bank(service, http, 3 if outcome == "listing-absent-expired" else 60)
    timer.reset_credit_listing_cycle()
    http.consume_response = (502, b"{}")
    assert _evaluate(service)["status"] == "unknown"
    [original] = _actions(service)
    closures = service.store.list_closures("codex-1")
    assert closures and all(row["released_at"] is None for row in closures)
    if outcome != "listing-still-available":
        http.entries["fake-1"].clear()
    http.entries["fake-1"].append(ambiguous)
    listing_clock[0] += timedelta(minutes=6)

    timer.reset_credit_listing_cycle()

    assert _expiry_reconciliations(service) == []
    assert _actions(service) == [original]
    assert service.store.list_closures("codex-1") == closures
    listing = timer.actions.expiry_listings["codex-1"]
    assert listing.status == "ok"
    assert listing.last_success_at == listing_clock[0]
    assert listing.credits == ((("gift-fake-1", expires),)
                               if outcome == "listing-still-available" else ())

    # Remove the ambiguous entry; the next authoritative listing can settle.
    http.entries["fake-1"].remove(ambiguous)
    listing_clock[0] += timedelta(minutes=6)
    timer.reset_credit_listing_cycle()
    [reconciliation] = _expiry_reconciliations(service)
    assert reconciliation["outcome"] == outcome


def test_r7_ambiguous_listing_still_offers_well_formed_gift(expiry_fleet):
    service, http = expiry_fleet
    timer = service.timers
    expires = _bank(service, http, 60)
    [gift] = http.entries["fake-1"]
    http.entries["fake-1"] = [
        {"id": "no-type", "status": "available", "expires_at": iso(expires)},
        {"reset_type": "codex_rate_limits", "id": "no-status", "expires_at": iso(expires)},
        {"reset_type": "unfamiliar"},  # well formed, but not a rate-limit entry
        gift,
    ]
    lane = service.store.get_lane("codex-1")

    answer = CodexAdapter(opener=http).list_reset_credits(lane, {}, require_identity=True)

    assert answer["status"] == "ok"
    assert answer["credits"] == [gift]
    assert answer["ambiguous_entries"] == 2
    timer.reset_credit_listing_cycle()
    assert timer.actions.expiry_listings["codex-1"].credits == (("gift-fake-1", expires),)
    assert _evaluate(service)["status"] == "confirmed"
    [action] = _actions(service)
    assert json.loads(action["request_json"])["credit_id"] == gift["id"]
    assert http.consumed() == ["fake-1"]


@pytest.mark.parametrize("entry", [
    {"reset_type": "codex_rate_limits", "status": "consumed", "id": 3141592718281},
    {"reset_type": "codex_rate_limits", "status": "unrecognized-value", "id": 3141592718281},
    {"reset_type": "codex_rate_limits", "status": "consumed", "id": " \t"},
    {"reset_type": "unfamiliar", "status": "available", "id": 3141592718281},
], ids=["numeric-consumed", "numeric-unrecognized-status", "blank-consumed", "numeric-other-reset-type"])
def test_expiry_malformed_present_id_cannot_settle_unknown(expiry_fleet, listing_clock, entry):
    service, http = expiry_fleet
    timer = service.timers
    lane_id = "codex-1"
    _bank(service, http, 60)
    http.entries["fake-1"][0]["id"] = "3141592718281"
    timer.reset_credit_listing_cycle()
    http.consume_response = (502, b"{}")
    assert _evaluate(service)["status"] == "unknown"
    [action] = _actions(service)
    assert http.consumed_credit_ids == ["3141592718281"]
    [closure] = service.store.list_closures(lane_id)
    assert closure["reason"] == "provider-limit" and closure["released_at"] is None

    http.entries["fake-1"] = [entry]
    listing_clock[0] += timedelta(minutes=6)
    timer.reset_credit_listing_cycle()

    assert _expiry_reconciliations(service) == []
    assert _actions(service) == [action]
    assert service.store.list_closures(lane_id) == [closure]
    assert timer.actions.expiry_listings[lane_id].last_success_at == listing_clock[0]

    gift = _gift("another", listing_clock[0] + timedelta(days=14))
    http.entries["fake-1"].append(gift)
    lane = service.store.get_lane(lane_id)
    answer = CodexAdapter(opener=http).list_reset_credits(lane, {}, require_identity=True)
    assert answer["status"] == "ok"
    assert answer["ambiguous_entries"] == 1
    assert answer["credits"] == [gift]
    assert answer["credit_observations"] == [(gift["id"], "available-gift")]


@pytest.mark.parametrize(("classification", "ambiguous_count"), [
    ({"status": " "}, 1),
    ({"status": "unrecognized-value"}, 0),
    ({"status": "available", "gifted": False}, 0),
    ({"status": "available", "source": "paid"}, 0),
], ids=["blank-status", "unrecognized-status", "not-gifted", "paid-source"])
def test_expiry_attempted_entry_makes_listing_inconclusive(expiry_fleet, listing_clock,
                                                            classification, ambiguous_count):
    service, http = expiry_fleet
    timer = service.timers
    lane_id = "codex-1"
    _bank(service, http, 60)
    [gift] = http.entries["fake-1"]
    timer.reset_credit_listing_cycle()
    http.consume_response = (502, b"{}")
    assert _evaluate(service)["status"] == "unknown"
    [action] = _actions(service)
    closures = service.store.list_closures(lane_id)
    assert closures and all(row["released_at"] is None for row in closures)
    far = listing_clock[0] + timedelta(days=14)
    http.entries["fake-1"] = [{**gift, **classification}, _listed_gift("far-away", iso(far))]

    for _ in range(2):
        listing_clock[0] += timedelta(minutes=6)
        timer.reset_credit_listing_cycle()

        assert _expiry_reconciliations(service) == []
        assert _actions(service) == [action]
        assert service.store.list_closures(lane_id) == closures
        listing = timer.actions.expiry_listings[lane_id]
        assert listing.last_success_at == listing_clock[0]
        assert listing.credits == (("far-away", far),)
        [event] = [row for row in service.store.list_events()
                   if row["kind"] == "reset-credit.listing-inconclusive"]
        assert event["lane_id"] == lane_id
        assert gift["id"] not in event["data_json"]
        assert json.loads(event["data_json"]) == {
            "action_id": action["action_id"], "outcome": "listing-inconclusive", "reason": "attempted-entry-other",
        }

    lane = service.store.get_lane(lane_id)
    answer = CodexAdapter(opener=http).list_reset_credits(lane, {}, require_identity=True)
    assert answer["ambiguous_entries"] == ambiguous_count
    assert http.consumed() == ["fake-1"]


@pytest.mark.parametrize("publication", ["orphan", "unknown", "no-claim-event", "pending-first", "orphan-no-claim-event"])
def test_r7_listing_watermark_starts_at_claim(expiry_fleet, listing_clock, monkeypatch, publication):
    from subfleet import store as store_module

    service, http = expiry_fleet
    timer = service.timers
    lane_id = "codex-1"
    lane = service.store.get_lane(lane_id)
    monkeypatch.setattr(store_module, "utc_now", lambda: iso(listing_clock[0]))
    expires = _bank(service, http, 60, limited=False)
    stamp = iso(listing_clock[0])
    service.store.add_action(
        action_id="attempt", kind="reset-credit", subject=lane_id,
        state={"no-claim-event": "unknown", "orphan-no-claim-event": "executing"}.get(publication, "pending"),
        created_at=stamp, updated_at=stamp,
        op_key=reset_credit_op_keys(lane.account_key, "gift-fake-1")[0],
        request_json=json.dumps({"trigger_reason": "expiry", "account_key": lane.account_key,
                                 "lane_id": lane_id, "credit_id": "gift-fake-1",
                                 "expires_at": iso(expires)}),
    )
    if publication == "pending-first":
        service.store.add_event("action.pending", lane_id=lane_id, data={"action_id": "attempt"})
    elif publication in ("orphan", "unknown"):
        assert timer.actions.actions.claim("attempt", "fixture-holder", now=stamp)
    # Model a spend followed by a fresh provider report, before publication or recovery.
    http.entries["fake-1"].clear()
    listing_clock[0] += timedelta(minutes=1)
    service.store.put_closure(Closure(lane_id, "account", iso(listing_clock[0] + timedelta(days=2)),
                                      ClosureReason.PROVIDER_LIMIT, ClockSource.REPORTED, "attempt"))
    [closure] = service.store.list_closures(lane_id)
    listing_clock[0] += timedelta(minutes=1)
    if publication == "pending-first":
        assert timer.actions.actions.claim("attempt", "fixture-holder", now=iso(listing_clock[0]))
    if publication in ("unknown", "pending-first"):
        assert timer.actions.actions.publish("attempt", "fixture-holder", "unknown",
                                             {"status": "timeout"}, now=iso(listing_clock[0]))
    elif publication in ("orphan", "orphan-no-claim-event"):
        timer.actions = ResetCredits(service.store, timer.policy,
                                     adapter_factory=lambda lane: timer.adapter_factory(lane.provider),
                                     inhibit=timer.actions.inhibit)
        assert timer.actions.recover(now=listing_clock[0]) == {"recovered": ["attempt"]}
    else:
        # An older imported action has no naming event. Its updated_at is
        # later than the closure report, but created_at still predates it.
        service.store.update_action("attempt", state="unknown")
    [original] = _actions(service)
    listing_clock[0] += timedelta(minutes=6)

    timer.reset_credit_listing_cycle()

    [reconciliation] = _expiry_reconciliations(service)
    assert reconciliation["outcome"] == "listing-absent"
    assert _actions(service) == [original]
    assert service.store.list_closures(lane_id) == [closure]


def test_r7_finite_hold_audit_expires(expiry_fleet, listing_clock):
    service, http = expiry_fleet
    timer = service.timers
    lane_id = "codex-1"
    _bank(service, http, 60)
    end = listing_clock[0] + timedelta(hours=2)
    service.store.put_closure(Closure(lane_id, "account", iso(end), ClosureReason.OPERATOR_HOLD,
                                      ClockSource.REPORTED, "operator"))
    service.store.add_event("lane.held", lane_id=lane_id, data={"until": iso(end)})
    timer.reset_credit_listing_cycle()

    assert _evaluate(service)["status"] == "confirmed"
    closures = service.store.list_closures(lane_id)
    [hold] = [row for row in closures if row["reason"] == "operator-hold"]
    assert hold["released_at"] is None
    assert reset_actions.store_holds(service.store, now=end - timedelta(seconds=1))[lane_id] == "operator-hold"
    assert lane_id not in reset_actions.store_holds(service.store, now=end + timedelta(seconds=1))


def test_r7_payload_free_hold_audit_does_not_make_finite_hold_indefinite(expiry_fleet, listing_clock):
    service, _ = expiry_fleet
    lane_id = "codex-1"
    end = listing_clock[0] + timedelta(hours=2)
    service.store.put_closure(Closure(lane_id, "account", iso(end), ClosureReason.OPERATOR_HOLD,
                                      ClockSource.REPORTED, "operator"))
    service.store.add_event("lane.held", lane_id=lane_id, data={"until": iso(end)})
    assert reset_actions.store_holds(service.store, now=end - timedelta(seconds=1))[lane_id] == "operator-hold"
    assert lane_id not in reset_actions.store_holds(service.store, now=end + timedelta(seconds=1))

    # Explicit null is different from a missing key, even alongside an audit row.
    service.store.add_event("lane.held", lane_id=lane_id, data={"until": None})
    assert reset_actions.store_holds(service.store, now=end + timedelta(days=365))[lane_id] == "operator-hold"


@pytest.mark.parametrize("outcome", ["expired-unobserved", "listing-absent-expired", "listing-still-available"])
def test_r7_non_spend_reconciliation_does_not_start_minimum_interval(expiry_fleet, listing_clock, outcome):
    service, http = expiry_fleet
    timer = service.timers
    service.policy["reset_credits"]["min_interval_min"] = 120
    expires = _bank(service, http, 3 if outcome != "listing-still-available" else 60)
    timer.reset_credit_listing_cycle()
    http.consume_response = (502, b"{}")
    assert _evaluate(service)["status"] == "unknown"
    closures = service.store.list_closures("codex-1")
    if outcome == "expired-unobserved":
        service.store.update_lane("codex-1", enabled=False)
        listing_clock[0] = expires + timedelta(seconds=3601)
    else:
        if outcome == "listing-absent-expired":
            http.entries["fake-1"].clear()
        listing_clock[0] += timedelta(minutes=6)
        timer.reset_credit_listing_cycle()

    result = _evaluate(service)

    [reconciliation] = _expiry_reconciliations(service)
    assert reconciliation["outcome"] == outcome
    assert timer.actions._recent_resets(listing_clock[0]) == []
    assert service.store.list_closures("codex-1") == closures
    assert result["status"] not in ("interval-blocked", "unsettled-action")
    assert http.consumed() == ["fake-1"]
