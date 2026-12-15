"""C-6.25. Live priority bumps on the daemon's real admission and lease paths."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
import json
from threading import Barrier

import pytest
from hypothesis import given, settings, strategies as st

from subfleet import cli, scheduler
from subfleet.adapters.base import AdapterError
from subfleet.daemon import utcnow
from tests.fake.test_admission_latency import measure, submit, submit_turn
from tests.fake.test_admission_priority import BUSY, LIVE_SESSION, live_session, reservation_order
from tests.fake.test_idle_capacity_events import clock  # noqa: F401
from tests.fake.test_state_contract import state_daemon  # noqa: F401
from tests.machine_guard_reference import LEGACY_GUARD

CALLER = "fixture-bump-operator"


@pytest.fixture
def fleet(state_daemon):
    daemon, harness = state_daemon
    daemon.policy["admission"]["bump_callers"] = [CALLER]
    return daemon, harness


def bump(daemon, job, *, caller=CALLER, clear=False, reason=None):
    return daemon.dispatch("bump", dict(job_id=job, caller_session=caller, clear=clear, reason=reason))


def refused(code, *args, **kwargs):
    with pytest.raises(AdapterError) as error:
        bump(*args, **kwargs)
    assert error.value.reason == code


def events(daemon, job, kind):
    return [json.loads(row["data_json"]) for row in daemon.store.list_events(job) if row["kind"] == kind]


def lease(daemon, job):
    return daemon.store.one("SELECT * FROM leases WHERE lease_key=?", (f"bump:{job}",))


def test_bump_order_attended_then_oldest_bump_then_fifo_priority_session_background(
        fleet, tmp_path, monkeypatch, clock):
    daemon, harness = fleet
    live_session(tmp_path, monkeypatch)
    measure(daemon, "codex-1")
    monkeypatch.setattr(daemon.conversations, "admission_hold", lambda job: None)
    daemon.policy["admission"]["priority_callers"] = ["chosen"]
    background = submit(daemon, harness)
    session = submit(daemon, harness, caller_session=LIVE_SESSION)
    older = submit(daemon, harness, tier="hard", caller_session="chosen")
    newer = submit(daemon, harness, tier="trivial", caller_session="chosen")
    second = submit(daemon, harness, tier="trivial", caller_session="chosen")
    first = submit(daemon, harness, tier="hard")
    turn = submit_turn(daemon, harness, "fixture")
    bump(daemon, first)
    clock(1)
    bump(daemon, second)
    daemon._admit()
    assert reservation_order(daemon) == [turn, first, second, older, newer, session, background]


def test_dispatch_changes_next_pass_only_for_one_job_and_respects_cap(fleet, monkeypatch):
    daemon, harness = fleet
    monkeypatch.setattr(daemon, "_session_rows", lambda: None)
    daemon.policy["caps"]["max_active_attempts"] = 1
    peer = submit(daemon, harness)
    target = submit(daemon, harness)
    daemon.store.update_job(target, state="waiting", wait_reason="capacity")
    bump(daemon, target)
    assert reservation_order(daemon) == []
    assert daemon.dispatch("why", {"job_id": peer})["job"]["class"] == "session"
    daemon._admit()
    assert reservation_order(daemon) == [target]
    assert lease(daemon, target)


def test_bump_does_not_bypass_machine_guard(fleet, monkeypatch):
    daemon, harness = fleet
    monkeypatch.setattr("subfleet.machine.read", lambda: dict(BUSY, load1=400, memory_pressure=4))
    daemon.policy["admission"]["machine_guard"] = LEGACY_GUARD
    job = submit(daemon, harness)
    bump(daemon, job)
    daemon._admit()
    assert reservation_order(daemon) == []
    assert daemon._holds[job]["reason"] == "machine-busy"


def test_two_hour_grant_is_audited_and_idempotent_even_at_cap(fleet, clock):
    daemon, harness = fleet
    job = submit(daemon, harness)
    reason = "x" * 500
    grant = bump(daemon, job, caller=CALLER.upper(), reason=reason)
    start = datetime.fromisoformat(grant["bumped_at"])
    assert grant["bumped_at"].endswith("Z") and grant["expires_at"].endswith("Z")
    assert datetime.fromisoformat(grant["expires_at"]) - start == timedelta(hours=2)
    assert grant["caller_session"] == CALLER.upper()
    assert grant["job_id"] == job and grant["reason"] == reason
    row = dict(lease_key="bump:" + job, holder=job, acquired_at=grant["bumped_at"], expires_at=grant["expires_at"])
    assert lease(daemon, job) == row
    bump(daemon, submit(daemon, harness))
    clock(120)
    assert bump(daemon, job, reason="different") == grant
    assert lease(daemon, job) == row
    assert events(daemon, job, "job.bumped") == [grant]


@pytest.mark.parametrize("cause", ["clear", "expired", "terminal"])
def test_ending_restores_order_deletes_lease_logs_once_and_frees_cap(fleet, clock, cause):
    daemon, harness = fleet
    older, job, other, third = [submit(daemon, harness) for _ in range(4)]
    bump(daemon, job)
    clock(10)
    bump(daemon, other)
    refused("bump-cap", daemon, third)
    if cause == "clear":
        assert bump(daemon, job, clear=True)["cleared"] is True
        assert bump(daemon, job, clear=True)["cleared"] is False
    elif cause == "expired":
        clock(7191)
    else:
        daemon.store.update_job(job, state="succeeded", finished_at=utcnow())
        assert not lease(daemon, job)
    assert daemon.dispatch("why", {"job_id": job})["job"]["class"] != "priority"
    daemon._admit()
    assert reservation_order(daemon) == [other, older] + ([] if cause == "terminal" else [job]) + [third]
    assert not lease(daemon, job)
    assert [e["cause"] for e in events(daemon, job, "job.bump_cleared")] == [cause]
    fresh = submit(daemon, harness)
    assert bump(daemon, fresh)["job_id"] == fresh
    refused("bump-cap", daemon, submit(daemon, harness))


def test_expired_rows_do_not_count_before_sweep_and_regrant_keeps_new_reason(fleet, clock):
    daemon, harness = fleet
    job = submit(daemon, harness)
    bump(daemon, job, reason="old")
    bump(daemon, submit(daemon, harness))
    clock(7200)
    assert daemon.dispatch("daemon.status", {})["bumps"] == []
    grant = bump(daemon, job, reason="new")
    assert daemon.dispatch("daemon.status", {})["bumps"] == [grant]
    assert grant["reason"] == "new"
    assert events(daemon, job, "job.bump_cleared")[0]["cause"] == "expired"


def test_racing_grants_cannot_exceed_two_live_bumps(fleet):
    daemon, harness = fleet
    first, second, third = [submit(daemon, harness) for _ in range(3)]
    bump(daemon, first)
    start = Barrier(2)

    def race(job):
        start.wait(timeout=5)
        try:
            return bump(daemon, job)["job_id"]
        except AdapterError as exc:
            return exc.reason

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(race, [second, third]))
    assert results.count("bump-cap") == 1
    assert {job for job in [first, second, third] if lease(daemon, job)} == {first, *results} - {"bump-cap"}


@pytest.mark.parametrize("allowed,caller", [(None, CALLER), ([CALLER], "fixture-other"), ([CALLER], "")])
def test_grant_and_clear_require_a_nonempty_allowed_caller(fleet, allowed, caller):
    daemon, harness = fleet
    job = submit(daemon, harness)
    daemon.policy["admission"]["bump_callers"] = allowed
    for clear in (False, True):
        refused("bump-not-allowed", daemon, job, clear=clear, caller=caller)
    assert not lease(daemon, job)


def test_unknown_running_finished_or_turn_is_refused(fleet):
    daemon, harness = fleet
    refused("bump-unknown-job", daemon, "missing-fixture-job")
    running = submit(daemon, harness)
    daemon._admit()
    refused("bump-not-waiting", daemon, running)
    daemon.store.update_job(running, state="failed", finished_at=utcnow())
    refused("bump-not-waiting", daemon, running)
    refused("bump-not-waiting", daemon, submit_turn(daemon, harness, "fixture"))


def test_only_boolean_clear_and_optional_reason_up_to_500_characters(fleet):
    daemon, harness = fleet
    job = submit(daemon, harness)
    for options in ({"reason": "x" * 501}, {"reason": 1}, {"clear": "true"}):
        refused("invalid-args", daemon, job, **options)
    assert not lease(daemon, job)


@pytest.mark.parametrize("ending", ["expired", "clear"])
def test_launch_qos_rechecks_live_bump_and_never_promotes_utility(fleet, clock, ending):
    daemon, harness = fleet
    default = submit(daemon, harness, provider_qos="default")
    utility = submit(daemon, harness, provider_qos="utility")
    for job in (default, utility):
        bump(daemon, job)
    daemon._admit()
    row = daemon.store.get_job(default)
    assert daemon._launch_qos(row)[0] == "inherit"
    assert daemon._launch_qos(daemon.store.get_job(utility))[0] == "utility"
    if ending == "clear":
        assert bump(daemon, default, clear=True)["cleared"]
    else:
        clock(7201)
    assert daemon._launch_qos(row)[0] == "utility"


def test_retry_release_preserves_bump_until_terminal_state(fleet):
    daemon, harness = fleet
    job = submit(daemon, harness)
    bump(daemon, job)
    with daemon.store.transaction("test.retry") as tx:
        daemon._release_ending(tx, job, "fixture-attempt", frozenset(), convert=False)
    assert lease(daemon, job)
    assert not events(daemon, job, "job.bump_cleared")


def test_status_json_and_text_and_why_show_only_live_bump_details(fleet, clock, monkeypatch, capsys):
    daemon, harness = fleet
    old, job = [submit(daemon, harness) for _ in range(2)]
    bump(daemon, old, reason="gone")
    clock(1)
    grant = bump(daemon, job, reason="fixture\nreason")
    clock(7199)
    data = daemon.dispatch("daemon.status", {})
    assert data["bumps"] == [grant]
    monkeypatch.setattr(cli, "_client", lambda args: type("Status", (), {"call": staticmethod(daemon.dispatch)})())
    assert cli.main(["status", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["bumps"] == [grant]
    lines = [line for line in cli.format_status(data).splitlines() if "fixture reason" in line]
    assert len(lines) == 1 and job in lines[0] and grant["expires_at"] in lines[0]
    assert CALLER not in lines[0]
    why = daemon.dispatch("why", {"job_id": job})
    assert why["job"]["class"] == "priority"
    assert "admission.priority_callers" not in why["text"]
    for detail in ("class priority", "bumped", grant["bumped_at"], grant["expires_at"], CALLER):
        assert detail in why["text"]


def test_cli_parses_grant_and_clear_as_distinct_forms():
    parser = cli.build_parser()
    grant = parser.parse_args(["bump", "fixture-job", "--json", "--reason", "fixture"])
    clear = parser.parse_args(["bump", "--clear", "fixture-job", "--json"])
    assert grant.id == clear.id == "fixture-job" and grant.json and clear.json
    assert not grant.clear and grant.reason == "fixture"
    assert clear.clear and clear.reason is None


@settings(max_examples=150, deadline=None, derandomize=True)
@given(st.lists(st.tuples(st.sampled_from(["turn", "dispatch", "gate-review"]),
                          st.sampled_from(["chosen", "live", "gone"]),
                          st.sampled_from(["hard", "standard", "trivial"]),
                          st.integers(0, 20)), max_size=20), st.data())
def test_order_moves_only_live_bumps_in_time_order_behind_attended(specs, data):
    from subfleet import bumps
    policy = {"tiers": ["trivial", "standard", "hard"], "admission": {"priority_callers": ["chosen"]}}
    jobs = [dict(job_id=f"fixture-{i}", kind=kind, caller_session=session, tier=tier,
                 created_at=f"2026-12-01T00:00:{age:02}Z") for i, (kind, session, tier, age) in enumerate(specs)]
    ids = [job["job_id"] for job in jobs if job["kind"] != "turn"]
    selected = data.draw(st.permutations(ids))
    count = data.draw(st.integers(0, min(2, len(ids))))
    rows = []
    for i, job in enumerate(selected):
        second = data.draw(st.integers(0, 59))
        day = 14 if i < count else 13
        rows.append(dict(job_id=job, state="waiting", bumped_at=f"2026-12-{day}T00:00:{second:02}Z",
                         expires_at=f"2026-12-{day}T02:00:{second:02}Z"))
    now = "2026-12-14T01:00:00Z"
    active = bumps.live_times(rows, now)
    assert set(active) == set(selected[:count])
    assert active == bumps.live_times(rows[:count], now)
    sessions = frozenset({"live"})
    before = scheduler.ordered_jobs(policy, jobs, scheduler.Liveness(sessions=sessions))
    after = scheduler.ordered_jobs(policy, jobs, scheduler.Liveness(sessions=sessions, bumps=active))
    assert [job for job in after if job["job_id"] not in active] == [
        job for job in before if job["job_id"] not in active]
    start = sum(job["kind"] == "turn" for job in jobs)
    promoted = after[start:start + count]
    assert [active[job["job_id"]] for job in promoted] == sorted(active.values())
    assert promoted == sorted(promoted, key=lambda job: (active[job["job_id"]], job["created_at"]))
