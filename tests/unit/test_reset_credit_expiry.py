"""C-23.16 (h): use expiring gifts with the ordinary reset-credit action fence."""
from __future__ import annotations

import json
import threading
import time
from datetime import datetime, timedelta, timezone
from uuid import UUID

import pytest

from subfleet.actions import credit_expiry, reset_credit_op_keys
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
        self.consume_response: tuple[int, bytes] | None = None

    def __call__(self, request, timeout):
        status, body = super().__call__(request, timeout)
        account = request.get_header("Chatgpt-account-id")
        if request.full_url == WHAM_RESET_CREDITS_URL:
            return self.list_status.get(account, status), json.dumps({"credits": self.entries.get(account, [])}).encode()
        if request.full_url == WHAM_RESET_CREDITS_CONSUME_URL:
            self.request_ids.append(json.loads(request.data)["redeem_request_id"])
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


@pytest.mark.parametrize("hold_reason", ["disabled", "owner", "auth-dead", "identity-mismatch", "revoked", "no-auth"])
def test_other_lane_holds_skip_expiry_without_listing(expiry_fleet, hold_reason):
    service, http = expiry_fleet
    _bank(service, http, 60)
    service.timers.reset_credit_listing_cycle()
    lane_id = "codex-1"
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

    assert _evaluate(service, dry_run=True)["expiry_skips"] == [{"lane_id": lane_id, "reason": expected}]
    service.timers.reset_credits_cycle()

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
    assert len(_actions(service)) == 1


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
    service.timers.reset_credit_listing_cycle()
    assert http.listed() == ["fake-2", "fake-1", "fake-2", "fake-1"]


def test_listing_timer_skips_ineligible_probes_and_lanes(expiry_fleet):
    service, http = expiry_fleet
    for number in range(1, 6):
        limit(service, number)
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
    service.timers.reset_credit_listing_cycle()
    assert http.listed() == ["fake-1", "fake-2"]
    assert http.consumed() == []
    assert service.store.query("SELECT * FROM actions") == []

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
    assert set(metadata) == {"listed_at", "status", "keys"}
    assert datetime.fromisoformat(metadata["listed_at"]) == listing_clock[0]
    assert metadata["status"] == "ok"
    assert metadata["keys"] == ["account_id", "expires_at", "id", "note", "reset_type", "source", "status", "token"]
    assert lanes["codex-2"]["reset_credit_expiries"] == []
    assert "reset_credit_listing" in lanes["codex-2"]
    assert "reset_credit_expiries" not in lanes["codex-3"]
    assert "reset_credit_listing" not in lanes["codex-3"]
    assert "-withheld" not in raw
