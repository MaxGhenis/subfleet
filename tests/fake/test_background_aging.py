"""C-6.26. A background job can earn a place in line while keeping its class."""

import json
from datetime import datetime, timedelta, timezone
from math import ceil
from types import SimpleNamespace

import pytest
from hypothesis import example, given, settings, strategies as st

from subfleet import cli, scheduler
from subfleet.contracts import ClockSource, Closure, ClosureReason
from subfleet.daemon import SalvageError, after, utcnow
from tests.fake.test_admission_latency import add_codex_lanes, submit, submit_turn
from tests.fake.test_admission_priority import BUSY, LIVE_SESSION, live_session, reservation_order
from tests.fake.test_admission_properties import end
from tests.fake.test_bump import CALLER, bump
from tests.fake.test_idle_capacity_events import clock, release  # noqa: F401
from tests.fake.test_state_contract import state_daemon  # noqa: F401
from tests.machine_guard_reference import LEGACY_GUARD


@pytest.fixture
def fleet(state_daemon, clock, tmp_path, monkeypatch):
    daemon, harness = state_daemon
    live_session(tmp_path, monkeypatch)
    monkeypatch.setattr("subfleet.daemon.git_head", lambda *args, **kwargs: None)
    monkeypatch.setattr("subfleet.daemon.git_toplevel", lambda *args, **kwargs: None)
    daemon.policy["admission"]["background_age_s"] = 3600

    def enqueue(seconds, caller="fixture-gone", **options):
        job = submit(daemon, harness, caller_session=caller, **options)
        daemon.store.update_job(job, created_at=after(-seconds))
        return job

    return daemon, enqueue


@pytest.mark.parametrize("threshold,minutes,position", [
    pytest.param(3600, 61, 1, id="aged-between-sessions"),
    pytest.param(3600, 59, 2, id="not-yet-aged"),
    pytest.param(None, 61, 2, id="null-keeps-background-last"),
])
def test_one_free_place_follows_the_time_background_joins_its_tier(fleet, threshold, minutes, position):
    daemon, enqueue = fleet
    daemon.policy["admission"]["background_age_s"] = threshold
    daemon.policy["caps"]["max_active_attempts"] = 1
    background = enqueue(minutes * 60)
    recent = enqueue(30, LIVE_SESSION)
    early = enqueue(300, LIVE_SESSION)
    expected = [early, recent]
    expected.insert(position, background)
    for i, job in enumerate(expected):
        daemon._admit()
        assert reservation_order(daemon) == expected[:i + 1]
        end(daemon, job)


def test_turn_bump_and_priority_still_start_before_aged_background(fleet, state_daemon, monkeypatch):
    daemon, enqueue = fleet
    daemon.policy["admission"].update(priority_callers=["fixture-chosen"], bump_callers=[CALLER])
    monkeypatch.setattr(daemon.conversations, "admission_hold", lambda job: None)
    aged = enqueue(3660, provider_qos="default")
    priority = enqueue(20, "fixture-chosen")
    bumped = enqueue(10)
    turn = submit_turn(daemon, state_daemon[1], "fixture-aging")
    bump(daemon, bumped)
    daemon._admit()
    assert reservation_order(daemon) == [turn, bumped, priority, aged]
    assert daemon._launch_qos(daemon.store.get_job(aged))[0] == "utility"


def test_background_guard_holds_aged_job_and_starts_later_session_in_same_pass(fleet, monkeypatch):
    daemon, enqueue = fleet
    daemon.policy["admission"]["machine_guard"] = LEGACY_GUARD
    monkeypatch.setattr("subfleet.machine.read", lambda: dict(BUSY))
    aged = enqueue(3660)
    later = enqueue(30, LIVE_SESSION)
    daemon._admit()
    assert daemon._holds[aged] == {"reason": "machine-busy", "class": "background",
                                   "load_per_cpu": 8.33, "load_threshold": 6.0}
    assert reservation_order(daemon) == [later]


def test_background_guard_releases_even_a_protected_start_to_the_later_session(fleet, monkeypatch):
    daemon, enqueue = fleet
    aged = enqueue(3660)
    later = enqueue(30, LIVE_SESSION)
    prepare = daemon._workspace

    def defer(job):
        if job["job_id"] == aged:
            raise SalvageError("fixture transient", transient=True)
        return prepare(job)

    # Establish a real C-6.9 start_lane hold. On the retry the guard must
    # release that start even if the session's own clock is still running.
    with monkeypatch.context() as patch:
        patch.setattr(daemon, "_workspace", defer)
        daemon._admit()
    assert reservation_order(daemon) == []
    hold = daemon._capacity_waits[later]["hold"]
    assert hold["behind"] == aged and hold["start_lane"] == "codex-1"
    daemon.store.update_job(aged, next_check_at=utcnow())
    daemon.store.update_job(later, next_check_at=after(30))
    daemon.policy["admission"]["machine_guard"] = LEGACY_GUARD
    monkeypatch.setattr("subfleet.machine.read", lambda: dict(BUSY))
    daemon._admit()
    assert daemon._holds[aged]["reason"] == "machine-busy"
    assert reservation_order(daemon) == [later]
    assert later not in daemon._capacity_waits


def close_lane(daemon):
    return daemon.store.add_closure(Closure("codex-1", "account", after(7200),
                                            ClosureReason.OPERATOR_HOLD, ClockSource.REPORTED, "fixture"))


def test_aged_job_with_no_open_lane_allows_session_on_another_lane(fleet):
    daemon, enqueue = fleet
    daemon.policy["caps"]["max_in_flight_per_lane"] = 1
    add_codex_lanes(daemon, "fixture-open")
    close_lane(daemon)
    aged = enqueue(3660, pinned_lane="codex-1")
    later = enqueue(30, LIVE_SESSION, pinned_lane="fixture-open")
    daemon._admit()
    assert aged in daemon._holds and not daemon.store.list_attempts(aged)
    assert reservation_order(daemon) == [later]


@pytest.mark.parametrize("caller", ["fixture-gone", LIVE_SESSION], ids=["aged", "session-control"])
@pytest.mark.parametrize("saved", [False, True], ids=["new-opening", "saved-opening"])
def test_lane_opening_advances_backed_off_head_before_due_session(fleet, caller, saved, monkeypatch):
    daemon, enqueue = fleet
    daemon.policy["caps"]["max_active_attempts"] = 1
    closure = close_lane(daemon)
    head = enqueue(3660, caller)
    daemon._admit()
    assert daemon._capacity_waits[head]["expedite"]
    deadline = daemon.store.get_job(head)["next_check_at"]
    release(daemon, closure)
    if saved:
        # Let a temporary door hold outlast the release census.
        with monkeypatch.context() as patch:
            patch.setitem(daemon.policy["admission"], "machine_guard", LEGACY_GUARD)
            patch.setattr("subfleet.machine.read", lambda: dict(BUSY, load1=400, load5=400))
            daemon._admit()
        assert daemon._capacity_news.get(head)
    later = enqueue(30, LIVE_SESSION)
    assert daemon.store.get_job(head)["next_check_at"] == deadline > utcnow()
    assert not daemon.store.get_job(later)["next_check_at"]
    daemon._admit()
    assert reservation_order(daemon) == [head]


@pytest.mark.parametrize("seconds,caller", [(3660, "fixture-gone"), (3540, "fixture-gone"), (3660, LIVE_SESSION)],
                         ids=["aged", "future", "session"])
def test_why_text_and_json_explain_when_background_joins_session_work(
        fleet, seconds, caller, monkeypatch, capsys):
    daemon, enqueue = fleet
    job = enqueue(seconds, caller)
    monkeypatch.setattr(cli, "_client", lambda args: SimpleNamespace(call=daemon.dispatch))
    assert cli.main(["why", job]) == 0
    text = capsys.readouterr().out
    assert cli.main(["why", job, "--json"]) == 0
    standing = json.loads(capsys.readouterr().out)["job"]
    if caller == LIVE_SESSION:
        assert standing["class"] == "session" and standing["aged_at"] is None
        assert "admission.background_age_s" not in text
        return
    when = after(3600 - seconds)
    assert standing["class"] == "background"
    assert "admission.background_age_s" in text
    if seconds >= 3600:
        assert standing["aged_at"] == when
        assert f"background job ordered with session work since {when}" in text
    else:
        assert standing["aged_at"] is None and standing["ages_at"] == when
        assert f"background job will be ordered with session work at {when}" in text


def test_fractional_wait_rounds_up_session_wins_tie_and_bad_timestamps_never_age():
    policy = {"tiers": ["standard"], "admission": {"background_age_s": 1.5}}
    live = scheduler.Liveness()
    jobs = [{"job_id": "missing"}, {"job_id": "bad", "created_at": "unreadable"},
            {"job_id": "old", "created_at": "2026-01-01T23:59:59Z"},
            {"job_id": "tie", "kind": "gate-review", "created_at": "2026-01-02T00:00:01Z"}]
    now = "2026-01-02T00:00:01Z"
    for unknown in (None, scheduler.Liveness(sessions=None)):
        assert scheduler.ordered_jobs(policy, jobs, unknown, now=now) == scheduler.ordered_jobs(policy, jobs, unknown)
    before = scheduler.ordered_jobs(policy, jobs, live, now="2026-01-02T00:00:00Z")
    assert before == scheduler.ordered_jobs(policy, jobs, live)
    assert scheduler.ordered_jobs(policy, jobs, live, now=now) == [jobs[3], jobs[2], jobs[0], jobs[1]]


TIERS = ["trivial", "standard", "hard"]


@settings(max_examples=150, deadline=None, derandomize=True, database=None)
@example([("attended", "hard", None), ("session", "standard", 61),
          ("background", "standard", 3601), ("priority", "trivial", 0)], 3600, [0, 10])
@given(st.lists(st.tuples(st.sampled_from(["attended", "priority", "bumped", "background", "session"]),
                          st.sampled_from(TIERS), st.one_of(st.none(), st.integers(0, 7200))), max_size=24),
       st.integers(1, 7200).map(lambda n: n / 2), st.lists(st.integers(0, 59), min_size=1, max_size=6))
def test_order_preserves_classes_tier_fifo_and_bounds_overtaking(specs, threshold, arrivals):
    now = datetime(2026, 12, 15, tzinfo=timezone.utc)

    def stamp(age):
        return (now - timedelta(seconds=age)).strftime("%Y-%m-%dT%H:%M:%SZ")

    # Every example includes an aged waiter, a tie and a live bump.
    delay = ceil(threshold)
    specs = [("background", "standard", delay + 60), ("session", "standard", 60),
             ("bumped", "hard", 1), *specs]
    jobs, bumps = [], {}
    for i, (kind, tier, age) in enumerate(specs):
        row = {"job_id": str(i), "tier": tier, "caller_session": kind}
        if age is not None:
            row["created_at"] = stamp(age)
        if kind == "attended":
            row["kind"] = "turn"
        if kind == "bumped":
            bumps[str(i)] = stamp(i)
        jobs.append(row)
    live = scheduler.Liveness(sessions=frozenset({"session"}), bumps=bumps)
    admission = {"priority_callers": ["priority"], "background_age_s": None}
    policy = {"tiers": TIERS, "admission": admission}
    original = scheduler.ordered_jobs(policy, jobs, live)
    assert scheduler.ordered_jobs(policy, jobs, live, now=stamp(0)) == original
    admission["background_age_s"] = threshold
    assert scheduler.ordered_jobs(policy, jobs, live) == original
    ordered = scheduler.ordered_jobs(policy, jobs, live, now=stamp(0))
    positions = {int(row["job_id"]): n for n, row in enumerate(ordered)}
    assert sorted(positions) == list(range(len(specs)))
    front = [i for i, (kind, _, _) in enumerate(specs) if kind in ("attended", "priority", "bumped")]
    sessions = [i for i, (kind, _, _) in enumerate(specs) if kind == "session"]
    aged = []
    for i, (kind, tier, age) in enumerate(specs):
        if kind != "background":
            continue
        assert all(positions[j] < positions[i] for j in front)
        if age is None or age < delay:
            assert all(positions[j] < positions[i] for j in sessions)
            continue
        aged.append(i)
        for j in sessions:
            _, other_tier, other_age = specs[j]
            if tier == other_tier:
                assert (positions[i] < positions[j]) == (other_age is not None and age - delay > other_age)
        if age > delay:
            extra = [{"job_id": f"extra-{j}", "tier": tier, "caller_session": "session",
                      "created_at": stamp(min(age - delay - 1, seconds))} for j, seconds in enumerate(arrivals)]
            expanded = scheduler.ordered_jobs(policy, jobs + extra, live, now=stamp(0))
            assert expanded.index(jobs[i]) == positions[i]
    for group in (aged, sessions):
        assert sorted(group, key=positions.get) == sorted(
            group, key=lambda i: (TIERS.index(specs[i][1]), jobs[i].get("created_at", "")))
