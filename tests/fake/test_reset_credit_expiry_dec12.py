"""C-23.16 (h): the six-lane December 12 deadline, on real timer cycles.

All accounts and HTTP responses are synthetic. The clock drives Timers.start()
and tick(), including their completion-based probe and independent listing
schedules. The only executor replaced is the cycle dispatcher, so a fake
minute cannot elapse while the real cycle or its per-lane workers are running.
"""
from __future__ import annotations

import json
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from subfleet import actions as actions_module, daemon as daemon_module, timers as timers_module
from subfleet.adapters import codex as codex_module
from subfleet.adapters.codex import (
    CodexAdapter, WHAM_RESET_CREDITS_CONSUME_URL, WHAM_RESET_CREDITS_URL, WHAM_USAGE_URL,
)
from subfleet.contracts import ClockSource, Closure, ClosureReason, Credential, Lane, LaneOwner
from subfleet.daemon import Daemon
from subfleet.timers import iso
from tests.fake.test_reset_credit_incident import _policy, patched  # noqa: F401


START = datetime(2026, 12, 12, 16, tzinfo=timezone.utc)
END = START + timedelta(hours=7)
EXPIRIES = {n: START.replace(hour=22, minute=m) for n, m in
            ((1, 30), (2, 26), (3, 28), (4, 50), (5, 41), (6, 40))}
FAR = {1, 5, 6}
LANES = set(EXPIRIES)


class Clock:
    def __init__(self):
        self.at = START

    def now(self):
        return self.at

    def monotonic(self):
        return (self.at - START).total_seconds()


class CycleQueue:
    """Run scheduled cycles synchronously *after* tick releases its lock."""

    def __init__(self):
        self.pending = []
        self.active = "direct"

    def submit(self, callback, *args):
        self.pending.append((callback, args))

    def drain(self):
        while self.pending:
            callback, args = self.pending.pop(0)
            self.active = args[1]  # Timers._run_worker(Timers._run, name)
            try:
                callback(*args)
            finally:
                self.active = "direct"

    def shutdown(self, *, wait, cancel_futures):
        assert not self.pending


def account(n):
    return f"fake-{n}"


def near(n):
    return f"fixture-dec12-{n}"


def far(n):
    return f"fixture-dec26-{n}"


def gift(credit_id, expiry):
    return {"id": credit_id, "status": "available", "reset_type": "codex_rate_limits",
            "expires_at": iso(expiry)}


class DecemberWham:
    """The real Codex adapter's transport, with an editable account binding.

    Usage stays open even after an ambiguous POST (it was already open).
    Remove a credit only when the provider actually consumes it. Put far-off
    gifts first to catch mistaken selection by provider order.
    """

    def __init__(self, clock, cycles):
        self.clock, self.cycles = clock, cycles
        self.lock = threading.Lock()
        self.usage_errors = set()
        self.list_errors = set()
        self.unknown = {}
        self.entries = {
            account(n): ([gift(far(n), EXPIRIES[n] + timedelta(days=14))] if n in FAR else [])
            + [gift(near(n), EXPIRIES[n])]
            for n in LANES
        }
        self.calls = []
        self.spends = []

    def __call__(self, request, timeout):
        acct = request.get_header("Chatgpt-account-id")
        url = request.full_url
        # Fail closed: only these fake requests are handled, never transport
        # a request to an actual provider or inspect an authorization header.
        assert acct in self.entries
        assert url in (WHAM_USAGE_URL, WHAM_RESET_CREDITS_URL, WHAM_RESET_CREDITS_CONSUME_URL)
        with self.lock:
            self.calls.append((self.clock.now(), self.cycles.active, url, acct))
            entries = self.entries[acct]
            if url == WHAM_USAGE_URL:
                assert request.get_method() == "GET"
                if acct in self.usage_errors:
                    return 503, b'{"error":{"code":"fixture-unavailable"}}'
                payload = {
                    "rate_limit": {"limit_reached": False, "allowed": True,
                                   "primary_window": {"window_minutes": 10080, "used_percent": 15,
                                                      "reset_at": int((self.clock.now() + timedelta(days=3)).timestamp())}},
                    "rate_limit_reset_credits": {"available_count": len(entries),
                                                 "applicable_available_count": len(entries)},
                }
                return 200, json.dumps(payload).encode()
            if url == WHAM_RESET_CREDITS_URL:
                assert request.get_method() == "GET"
                if acct in self.list_errors:
                    return 503, b'{"error":{"code":"fixture-unavailable"}}'
                return 200, json.dumps({"credits": entries}).encode()
            assert request.get_method() == "POST"
            credit_id = json.loads(request.data)["credit_id"]
            self.spends.append((self.clock.now(), self.cycles.active, acct, credit_id))
            if acct not in self.unknown or self.unknown[acct]:
                self.entries[acct] = [entry for entry in entries if entry["id"] != credit_id]
            if acct in self.unknown:
                return 502, b'{"error":{"code":"fixture-unfamiliar"}}'
            return 200, b'{"code":"reset","windows_reset":2}'

    def requests(self, url, *, acct=None):
        return [call for call in self.calls if call[2] == url and (acct is None or call[3] == acct)]


class Fleet:
    def __init__(self, service, clock, cycles, provider, bindings):
        self.service, self.clock, self.cycles, self.provider = service, clock, cycles, provider
        self.bindings = bindings
        self.timer = service.timers
        self.store = service.store

    def seed_usage(self):
        """A genuine pre-hold probe; no listing has run yet."""
        self.timer.probe_cycle()

    def hold(self, numbers):
        for n in numbers:
            self.store.put_closure(Closure(f"codex-{n}", "account", iso(END + timedelta(days=1)),
                                           ClosureReason.OPERATOR_HOLD, ClockSource.REPORTED, "fixture"))

    def drive(self, until=END):
        self.timer.start()
        while self.clock.now() <= until:
            self.timer.tick()
            self.cycles.drain()
            # A due listing and probe share the reset worker guard. The next
            # scheduler tick runs the waiting listing after the probe completes.
            if self.clock.now() == until:
                return
            self.clock.at += min(timedelta(seconds=1), until - self.clock.now())

    def status(self, n):
        data = json.loads((self.service.root / "status.json").read_text())
        return next(row for row in data["codex"]["homes"] if row["lane_id"] == f"codex-{n}")

    def assert_spent(self, numbers):
        ids = [credit_id for _, _, _, credit_id in self.provider.spends]
        assert sorted(ids) == sorted(near(n) for n in numbers)
        assert all(source == "probe" for _, source, _, _ in self.provider.spends)
        for at, _, acct, credit_id in self.provider.spends:
            n = int(acct.removeprefix("fake-"))
            # Do not merely beat the deadline by a minute: prove each healthy
            # lane was serviced close to its own window opening, despite a
            # permanently failing or unknown neighbor.
            assert EXPIRIES[n] - timedelta(hours=6) <= at <= EXPIRIES[n] - timedelta(hours=5, minutes=45)
            assert credit_id == near(n)
        for n in FAR:
            assert far(n) in {entry["id"] for entry in self.provider.entries[account(n)]}
        rows = self.store.query("SELECT subject,request_json,state FROM actions WHERE kind='reset-credit'")
        assert len(rows) == len(numbers)
        for row in rows:
            request = json.loads(row["request_json"])
            n = int(row["subject"].removeprefix("codex-"))
            assert request["credit_id"] == near(n) and request["trigger_reason"] == "expiry"

    def assert_admission_refuses(self, numbers):
        """C-6.3's actual in-reservation route check (no attempt is launched)."""
        for n in numbers:
            job = {"job_id": "fixture-admission-check", "tier": "hard", "kind": "dispatch",
                   "sandbox": "read-only", "pinned_model": "astra", "pinned_lane": f"codex-{n}"}
            basis = {}
            early = self.service._pick(job, basis=basis)
            assert early.chosen_lane is None
            with self.store.transaction("fixture.reservation"):
                why, _, decision = self.service._route_stands(basis, early)
            assert why is None and decision.chosen_lane is None


@pytest.fixture
def december(tmp_path, patched, monkeypatch):
    root = tmp_path / "state"
    root.mkdir()
    _policy(root, min_interval_min=30)
    clock = Clock()
    cycles = CycleQueue()
    provider = DecemberWham(clock, cycles)
    bindings = {root / f"codex-{n}": account(n) for n in LANES}

    def fake_auth(home):
        acct = bindings.get(Path(home))
        return {"tokens": {"account_id": acct, "access_token": "synthetic-fixture"}} if acct else {}

    # Neither the lane's epoch observation nor the desktop identity check may
    # read any auth file. The real adapter parses a constructed in-memory
    # fixture instead. The only sockets/endpoints are its injected transport.
    monkeypatch.setattr(codex_module, "_read_auth", fake_auth)
    monkeypatch.setattr(timers_module.Timers, "_epoch", lambda self, lane: lane.credential.epoch)
    monkeypatch.setattr(timers_module, "time", clock)
    monkeypatch.setattr(actions_module, "time", clock)
    service = Daemon(root, desktop_prober=lambda: None)
    try:
        for home in bindings:
            home.mkdir()
            n = int(home.name.removeprefix("codex-"))
            service.store.put_lane(Lane(home.name, "codex", f"codex:{account(n)}",
                                        Credential("codex", str(home), "home"), str(home), LaneOwner.V2, False))
        timer = service.timers
        timer.now = clock.now
        timer.adapter_factory = lambda provider_name: CodexAdapter(opener=provider, now=clock.now)
        timer.desktop_in_use = lambda: False
        timer.demand = lambda: []
        # This test exercises only these two clocks; don't schedule unrelated
        # desktop mirrors, Claude cards, or keepalive turns.
        assert timer.intervals["probe"] == 60 and timer.intervals["reset_credit_listing"] == 600
        timer.intervals = {name: timer.intervals[name] for name in ("probe", "reset_credit_listing")}
        timer._cycles.shutdown(wait=True)
        timer._cycles = cycles

        # Admission's in-transaction check reads its own wall clock. Give it
        # the exact same clock as the timers (not the test host's calendar).
        class AdmissionTime(datetime):
            @classmethod
            def now(cls, tz=None):
                return clock.now().astimezone(tz) if tz is not None else clock.now().replace(tzinfo=None)

        monkeypatch.setattr(daemon_module, "datetime", AdmissionTime)
        yield Fleet(service, clock, cycles, provider, bindings)
    finally:
        service.close()


def test_dec12_all_healthy(december):
    december.drive()
    december.assert_spent(LANES)
    # Every successful spend has exactly one same-pass fresh listing.
    for at, source, acct, _ in december.provider.spends:
        assert december.provider.requests(WHAM_RESET_CREDITS_URL, acct=acct).count(
            (at, source, WHAM_RESET_CREDITS_URL, acct)) == 1
        assert len([call for call in december.provider.requests(WHAM_RESET_CREDITS_URL)
                    if call[0] == at and call[1] == "probe"]) == 1
        print(f"{acct}: spent {iso(at)}")
    # A restarted daemon lists by its first probe, not ten minutes later.
    periodic = [call for call in december.provider.requests(WHAM_RESET_CREDITS_URL)
                if call[1] == "reset_credit_listing"]
    assert min(call[0] for call in periodic) <= START + timedelta(seconds=61)
    # Every successful listing (including a fresh verification) starts its
    # hourly clock. A timer tick itself is not permission to re-list.
    for n in LANES:
        previous = None
        for at, source, _, _ in december.provider.requests(WHAM_RESET_CREDITS_URL, acct=account(n)):
            if source == "reset_credit_listing" and previous is not None:
                assert at - previous >= timedelta(hours=1)
            previous = at


def test_dec12_failed_verification_does_not_starve_other_lanes(december):
    december.drive(START + timedelta(minutes=20))
    december.provider.list_errors.add(account(2))  # initial listing succeeded
    december.drive(START + timedelta(hours=2))
    december.assert_spent(LANES - {2})
    assert december.status(2).get("reset_credit_expiry_skip") == "verify-failed:network-error"
    december.drive()
    december.assert_spent(LANES - {2})
    # In particular, do not hammer the failing verification endpoint every
    # probe cycle. Ignore the separate periodic listing requests here.
    attempts = [at for at, source, _, _ in december.provider.requests(
        WHAM_RESET_CREDITS_URL, acct=account(2)) if source == "probe"]
    assert attempts and all(b - a >= timedelta(seconds=300) for a, b in zip(attempts, attempts[1:]))
    skips = [data for row in december.store.query(
        "SELECT data_json FROM events WHERE kind='reset-credit.expiry-skip' AND lane_id='codex-2' ORDER BY event_id")
        if (data := json.loads(row["data_json"])).get("expires_at") == iso(EXPIRIES[2])]
    assert skips[-1] == {"lane_id": "codex-2", "reason": "missed", "expires_at": iso(EXPIRIES[2])}
    assert sum(event["reason"] == "missed" for event in skips) == 1
    assert all(event["reason"] != "cleared" for event in skips)


def test_dec12_all_account_held(december):
    december.seed_usage()
    december.hold(LANES)
    before = december.store.list_closures()
    probes = december.provider.requests(WHAM_USAGE_URL)
    december.drive()
    december.assert_spent(LANES)
    assert december.provider.requests(WHAM_USAGE_URL) == probes
    assert december.store.list_closures() == before
    december.assert_admission_refuses(LANES)


def test_dec12_held_lane_with_countless_last_probe(december):
    december.provider.usage_errors.add(account(5))
    december.seed_usage()
    assert december.timer.metadata["codex-5"]["probe_status"] == "network-error"
    assert "reset_credits" not in december.timer.metadata["codex-5"]
    december.hold(LANES)
    december.provider.usage_errors.clear()
    probes = december.provider.requests(WHAM_USAGE_URL)
    december.drive()
    december.assert_spent(LANES)
    assert december.provider.requests(WHAM_USAGE_URL) == probes
    assert december.provider.requests(WHAM_RESET_CREDITS_URL, acct=account(5))


def test_dec12_held_lane_with_stale_zero_gets_new_gift(december):
    december.provider.entries[account(2)] = []
    december.seed_usage()
    probe = december.timer.metadata["codex-2"]
    assert probe["probe_status"] == "ok" and probe["reset_credits"]["available"] == 0
    december.hold({2})
    probes = december.provider.requests(WHAM_USAGE_URL, acct=account(2))
    december.provider.entries[account(2)] = [gift(near(2), EXPIRIES[2])]

    december.drive()

    # No probe refreshed the held lane's stale zero. Once that verdict aged
    # out it nevertheless qualified for a listing and spent before expiry.
    assert december.provider.requests(WHAM_USAGE_URL, acct=account(2)) == probes
    listed = december.provider.requests(WHAM_RESET_CREDITS_URL, acct=account(2))
    assert listed and listed[0][0] > START + timedelta(hours=1)
    [spend] = [item for item in december.provider.spends if item[2] == account(2)]
    assert spend[0] < EXPIRIES[2] and spend[3] == near(2)
    assert sorted(item[3] for item in december.provider.spends) == sorted(near(n) for n in LANES)
    december.assert_admission_refuses({2})


def test_dec12_offline_probe_still_runs_expiry_only(december, monkeypatch):
    december.seed_usage()
    december.hold(LANES - {2})
    december.provider.usage_errors.add(account(2))
    # This guard runs at the entrance to the demand-only branch, before the
    # demand callback (which would not run on these ineligible lanes anyway).
    demand_paths = []
    eligible = december.timer.actions._eligible

    def count_demand_path(*args, **kwargs):
        demand_paths.append(december.clock.now())
        return eligible(*args, **kwargs)

    monkeypatch.setattr(december.timer.actions, "_eligible", count_demand_path)
    december.drive()
    december.assert_spent(LANES)
    assert not demand_paths
    cycles = [data for row in december.store.query(
        "SELECT data_json FROM events WHERE kind='timer.cycle' ORDER BY event_id")
        if "offline" in (data := json.loads(row["data_json"]))]
    assert len(cycles) > 1 and all(data["offline"] for data in cycles[1:])


@pytest.mark.parametrize("removed,outcome", [(True, "listing-absent"), (False, "listing-still-available")],
                         ids=["absent", "still-available"])
def test_dec12_unknown_spend_is_settled_only_from_listing(december, removed, outcome):
    december.provider.unknown[account(3)] = removed
    december.drive(START + timedelta(minutes=29))
    unknown = december.store.one("SELECT * FROM actions WHERE subject='codex-3'")
    assert unknown["state"] == "unknown"
    updated = datetime.fromisoformat(unknown["updated_at"])
    assert any(at > updated for at, *_ in december.provider.requests(WHAM_USAGE_URL, acct=account(3)))
    assert not december.store.query("SELECT * FROM events WHERE kind='action.reconciled' AND lane_id='codex-3'")

    # The unsettled lane is due on the next listing tick, while the other
    # lanes still spend promptly.
    december.drive(START + timedelta(minutes=55))
    december.assert_spent(LANES)
    [data] = [data for event in december.store.query(
        "SELECT data_json FROM events WHERE kind='action.reconciled' AND lane_id='codex-3'")
        if (data := json.loads(event["data_json"])).get("action_id")]
    assert data["action_id"] == unknown["action_id"] and data["outcome"] == outcome
    [first_check, *_] = [at for at, source, *_ in december.provider.requests(
        WHAM_RESET_CREDITS_URL, acct=account(3))
        if source == "reset_credit_listing" and at >= updated + timedelta(seconds=120)]
    assert datetime.fromisoformat(data["observed_at"]) == first_check
    if not removed:
        assert december.status(3).get("reset_credit_expiry_skip") == "fenced-not-spent"
    else:
        assert december.status(3)["reset_credit_expiries"] == []
    december.drive()
    december.assert_spent(LANES)


def test_dec12_held_home_changes_account(december):
    december.seed_usage()
    december.hold(LANES)
    december.bindings[december.service.root / "codex-1"] = "fake-other"
    december.provider.entries["fake-other"] = [gift("fixture-other-credit", EXPIRIES[1])]
    december.drive()
    assert not december.provider.requests(WHAM_RESET_CREDITS_URL, acct="fake-other")
    assert not december.provider.requests(WHAM_RESET_CREDITS_URL, acct=account(1))
    december.assert_spent(LANES - {1})
    assert december.status(1).get("reset_credit_expiry_skip") == "identity-mismatch"
    skips = [json.loads(row["data_json"]) for row in december.store.query(
        "SELECT data_json FROM events WHERE kind='reset-credit.expiry-skip' AND lane_id='codex-1' ORDER BY event_id")]
    mismatches = [event for event in skips if event["reason"] == "identity-mismatch"]
    assert mismatches == [{"lane_id": "codex-1", "reason": "identity-mismatch", "expires_at": None}]


# r3's safety invariants, applied to the same fake fleet. These are preservation
# tests (they should already pass at r3), unlike the r4 defect reproductions.


def _only_credit(december, *, minutes=60):
    for acct in december.provider.entries:
        december.provider.entries[acct] = []
    december.provider.entries[account(2)] = [gift(near(2), december.clock.now() + timedelta(minutes=minutes))]
    december.seed_usage()


def test_dec12_safety_margin(december):
    _only_credit(december, minutes=1)
    december.timer.reset_credit_listing_cycle()
    december.timer.reset_credits_cycle()
    assert not december.provider.spends


def test_dec12_marker_after_action_claim(december, monkeypatch):
    _only_credit(december)
    december.timer.reset_credit_listing_cycle()
    claim = december.timer.actions.actions.claim

    def claim_and_inhibit(*args, **kwargs):
        claimed = claim(*args, **kwargs)
        december.timer.actions.inhibit.touch()
        return claimed

    monkeypatch.setattr(december.timer.actions.actions, "claim", claim_and_inhibit)
    december.timer.reset_credits_cycle()
    assert not december.provider.spends
    assert december.store.one("SELECT state FROM actions")["state"] == "failed"


def test_dec12_same_lane_unsettled_blocks_new_credit(december):
    _only_credit(december)
    december.timer.reset_credit_listing_cycle()
    stamp = iso(december.clock.now())
    december.store.add_action(action_id="fixture-prior", kind="reset-credit", subject="codex-2", state="unknown",
                              op_key="codex:fake-2:fixture-prior-credit", created_at=stamp, updated_at=stamp,
                              request_json=json.dumps({"trigger_reason": "waiting-demand", "lane_id": "codex-2"}))
    december.timer.reset_credits_cycle()
    assert not december.provider.spends


def test_dec12_reset_pass_does_not_run_listing_timer(december):
    _only_credit(december)
    december.timer.reset_credits_cycle()
    assert not december.provider.requests(WHAM_RESET_CREDITS_URL)
    assert not december.provider.spends


def test_dec12_legacy_hold_preserves_admission_fence(december):
    _only_credit(december)
    end = iso(END + timedelta(days=1))
    december.store.put_closure(Closure("codex-2", "account", end, ClosureReason.PROVIDER_LIMIT,
                                       ClockSource.REPORTED, "fixture"))
    december.store.add_event("lane.held", lane_id="codex-2", data={"until": end})
    december.timer.reset_credit_listing_cycle()
    december.timer.reset_credits_cycle()
    assert not december.provider.spends
    december.assert_admission_refuses({2})
