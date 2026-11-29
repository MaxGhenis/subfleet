"""C-6.25: rolling start limits applied by the daemon's admission passes."""

import hashlib
import json
from datetime import datetime
from types import SimpleNamespace

import pytest

from subfleet import cli, daemon as daemon_module, offline
from subfleet.policy import PolicyError, load_policy
from tests.fake.test_admission_latency import add_codex_lanes, submit_turn
from tests.fake.test_admission_priority import LIVE_SESSION, live_session, reservation_order, submit
from tests.fake.test_admission_properties import end
from tests.fake.test_admission_ramp import save_policy
from tests.fake.test_admission_ramp_retention import clock_at, stamp
from tests.fake.test_state_contract import state_daemon  # noqa: F401 (fixture)


@pytest.fixture
def fleet(state_daemon, monkeypatch):
    service, harness = state_daemon
    monkeypatch.setenv("SUBFLEET_HOME", str(service.root))
    return service, harness, clock_at(monkeypatch, 0)


def limits(service, *, lane=None, window=30, global_=None):
    service.policy["admission"].update(lane_starts_per_window=lane,
                                       lane_start_window_s=window, global_starts_per_min=global_)


def ended_start(service, harness, state, *, lane_id="codex-1", when=0):
    job_id = submit(service, harness, f"earlier-{state}-{lane_id}", pinned_lane=lane_id)
    service.store.update_job(job_id, state=state, finished_at=stamp(when + 1))
    service.store.add_attempt(attempt_id=f"{job_id}/a1", job_id=job_id, seq=1, lane_id=lane_id,
                              model_requested="gpt-6-astra", state=state,
                              reserved_at=stamp(when), finished_at=stamp(when + 1))
    return job_id


def assert_budget_wait(service, job_id):
    job = service.store.get_job(job_id)
    assert (job["state"], job["wait_reason"]) == ("waiting", "start-budget")
    assert job["next_check_at"]
    return datetime.fromisoformat(job["next_check_at"])


def freeze_datetime(monkeypatch, module, clock):
    class ClockDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            instant = datetime.fromisoformat(stamp(clock[0]))
            return instant.astimezone(tz) if tz is not None else instant.astimezone().replace(tzinfo=None)

    monkeypatch.setattr(module, "datetime", ClockDatetime)


def test_one_pass_stops_at_lane_limit_in_queue_order(fleet):
    service, harness, _ = fleet
    limits(service, lane=2)
    jobs = [submit(service, harness, f"one-lane-{i}") for i in range(5)]

    service._admit()

    assert reservation_order(service) == jobs[:2]
    for job_id in jobs[2:]:
        assert_budget_wait(service, job_id)


def test_consecutive_passes_wait_until_the_oldest_start_expires(fleet):
    service, harness, clock = fleet
    limits(service, lane=2)
    first = submit(service, harness, "first")
    service._admit()
    clock[0] = 5
    second = submit(service, harness, "second")
    service._admit()
    waiting = submit(service, harness, "waiting")

    for instant in (5, 15, 29):
        clock[0] = instant
        service._admit()
        assert reservation_order(service) == [first, second]
        assert assert_budget_wait(service, waiting) <= datetime.fromisoformat(stamp(30))
    clock[0] = 30
    service._admit()
    assert reservation_order(service) == [first, second, waiting]


def test_one_pass_stops_at_global_limit_across_lanes_in_queue_order(fleet):
    service, harness, clock = fleet
    add_codex_lanes(service, "codex-2", "codex-3")
    limits(service, lane=2, global_=2)
    jobs = [submit(service, harness, f"across-{i}", pinned_lane=f"codex-{i}") for i in (1, 2, 3)]

    service._admit()

    assert reservation_order(service) == jobs[:2]
    assert assert_budget_wait(service, jobs[2]) <= datetime.fromisoformat(stamp(60))
    clock[0] = 59
    service._admit()
    assert reservation_order(service) == jobs[:2]
    clock[0] = 60
    service._admit()
    assert reservation_order(service) == jobs


@pytest.mark.parametrize("limit", [None, 3], ids=["off", "three-starts"])
def test_budget_admits_the_existing_class_tier_and_fifo_prefix(fleet, tmp_path, monkeypatch, limit):
    service, harness, _ = fleet
    live_session(tmp_path, monkeypatch)
    limits(service, global_=limit)
    background = submit(service, harness, "background", caller_session="gone", tier="trivial")
    standard = submit(service, harness, "standard", caller_session=LIVE_SESSION, tier="standard")
    first = submit(service, harness, "first-easy", caller_session=LIVE_SESSION, tier="easy")
    second = submit(service, harness, "second-easy", caller_session=LIVE_SESSION, tier="easy")

    service._admit()

    assert reservation_order(service) == [first, second, standard, background][:limit]
    if limit is not None:
        assert_budget_wait(service, background)


@pytest.mark.parametrize("exempt", ["turn", "priority"])
def test_exempt_job_starts_with_both_budgets_full_and_uses_no_budget(fleet, exempt):
    service, harness, clock = fleet
    limits(service, lane=1, window=60, global_=1)
    if exempt == "priority":
        service.policy["admission"]["priority_callers"] = ["CHOSEN"]
        ancestor = submit(service, harness, "chosen", caller_session="chosen")
        service.store.update_job(ancestor, state="succeeded")
    first = submit(service, harness, "ordinary-first")
    service._admit()
    assert reservation_order(service) == [first]

    clock[0] = 10
    waiting = submit(service, harness, "ordinary-waiting")
    if exempt == "turn":
        exempt_job = submit_turn(service, harness, 1)
    else:
        exempt_job = submit(service, harness, "priority-descendant", parent_job_id=ancestor)
    service._admit()
    assert reservation_order(service) == [first, exempt_job]
    assert_budget_wait(service, waiting)

    clock[0] = 60
    service._admit()
    assert reservation_order(service) == [first, exempt_job, waiting]


@pytest.mark.parametrize("state", ["succeeded", "failed", "cancelled"])
def test_ended_attempts_still_use_budget(fleet, state):
    service, harness, clock = fleet
    limits(service, lane=1)
    ended = ended_start(service, harness, state, when=0.5)
    waiting = submit(service, harness, "waiting")
    clock[0] = 30

    service._admit()

    assert reservation_order(service) == [ended]
    assert assert_budget_wait(service, waiting) <= datetime.fromisoformat(stamp(30.5))
    clock[0] = 30.499999
    service._admit()
    assert reservation_order(service) == [ended]
    clock[0] = 30.5
    service._admit()
    assert reservation_order(service) == [ended, waiting]


def test_shipped_defaults_keep_reservation_order_and_decision_bytes(fleet, monkeypatch):
    service, harness, clock = fleet
    assert service.policy["admission"].get("lane_starts_per_window") is None
    assert service.policy["admission"].get("global_starts_per_min") is None
    freeze_datetime(monkeypatch, daemon_module, clock)
    # Harness rewrites a few settings before the daemon loads the shipped policy.
    base_policy_hash = "3306a6d0a18046aa8312157b4d8048bfbe0a9e3ea56ef71a75685151a7b58372"
    assert service.policy_digest == base_policy_hash
    jobs = [submit(service, harness, f"default-{i}") for i in range(6)]
    service._admit()

    assert reservation_order(service) == jobs
    decisions = []
    for job_id in jobs:
        decision, = service.store.list_decisions(job_id)
        assert decision["policy_hash"] == base_policy_hash
        decisions.append(decision["decision_json"].replace(base_policy_hash, "0" * 64))
    # The baseline fingerprint used zeroes for the separately verified policy digest.
    assert hashlib.sha256("\n".join(decisions).encode()).hexdigest() == (
        "3de31da54311931901709f368c3387ebe3d9f6828b38b4c2162bf5af16a9ebea"
    )


def test_unchanged_budget_wait_writes_no_event(fleet):
    service, harness, clock = fleet
    limits(service, lane=1)
    submit(service, harness, "first")
    waiting = submit(service, harness, "waiting")
    service._admit()
    check = assert_budget_wait(service, waiting)
    events = service.store.list_events(waiting)

    clock[0] = 1
    service._admit()

    assert assert_budget_wait(service, waiting) == check
    assert service.store.list_events(waiting) == events


@pytest.mark.parametrize("scope", ["lane", "global"])
def test_budget_wait_gate_skips_routing_and_writes(fleet, monkeypatch, scope):
    """C-6.25 F1: passes before expiry only carry the budget wait forward."""
    service, harness, clock = fleet
    if scope == "global":
        add_codex_lanes(service, "codex-2")
    limits(service, lane=1 if scope == "lane" else None, global_=1 if scope == "global" else None)
    ended_start(service, harness, "succeeded", when=-1)
    jobs = [submit(service, harness, f"waiter-{i}",
                   pinned_lane="codex-2" if scope == "global" and i % 2 else "codex-1")
            for i in range(6)]
    deadline = datetime.fromisoformat(stamp(29 if scope == "lane" else 59))
    service._admit()
    assert all(assert_budget_wait(service, job_id) == deadline for job_id in jobs)
    generation = service.store.generation
    routes = dict(service._route_evaluations)
    events = {job_id: service.store.list_events(job_id) for job_id in jobs}
    decisions = {job_id: service.store.list_decisions(job_id) for job_id in jobs}
    picks, transactions = [], []
    pick, transaction = service._pick, service.store.transaction

    def count_pick(job, *args, **kwargs):
        picks.append(job["job_id"])
        return pick(job, *args, **kwargs)

    def count_transaction(*args, **kwargs):
        transactions.append(kwargs.get("job_id"))
        return transaction(*args, **kwargs)

    monkeypatch.setattr(service, "_pick", count_pick)
    monkeypatch.setattr(service.store, "transaction", count_transaction)
    for instant in (1, 2, 3):
        clock[0] = instant
        result = service._admit_kind_once("detached")

    assert not set(picks).intersection(jobs)
    assert service._route_evaluations == routes
    assert not set(transactions).intersection(jobs)
    assert service.store.generation == generation
    for job_id in jobs:
        assert service.store.list_events(job_id) == events[job_id]
        assert service.store.list_decisions(job_id) == decisions[job_id]
        assert assert_budget_wait(service, job_id) == deadline
    assert result == (0, deadline)


def test_physical_slot_release_hurries_lane_budget_waiter(fleet):
    """C-6.25 F1: a freed physical slot can end a lane-budget wait early."""
    service, harness, clock = fleet
    add_codex_lanes(service, "codex-2")
    service.policy["caps"]["max_in_flight_per_lane"] = 1
    limits(service, lane=1)
    clock[0] = -40
    blocker = submit(service, harness, "blocker", pinned_lane="codex-2")
    service._admit()
    attempt, = service.store.list_attempts(blocker)
    assert attempt["reserved_at"] == stamp(-40)
    service.store.update_attempt(attempt["attempt_id"], state="running")
    service.store.update_job(blocker, state="running")
    clock[0] = 0
    ended_start(service, harness, "succeeded", when=-1)
    waiting = submit(service, harness, "waiting")
    service._admit()
    assert assert_budget_wait(service, waiting) == datetime.fromisoformat(stamp(29))

    clock[0] = 5
    end(service, blocker)
    clock[0] = 6
    service._admit()

    placed, = service.store.list_attempts(waiting)
    assert (placed["lane_id"], placed["reserved_at"]) == ("codex-2", stamp(6))


def test_budget_wait_deadline_change_only_steps_generation(fleet):
    """C-6.25 F4: a due recheck that only moves the expiry writes no event."""
    service, harness, clock = fleet
    limits(service, lane=1)
    ended_start(service, harness, "succeeded", when=0)
    ended_start(service, harness, "failed", when=5)
    waiting = submit(service, harness, "waiting")
    clock[0] = 1
    service._admit()
    assert assert_budget_wait(service, waiting) == datetime.fromisoformat(stamp(30))
    events = service.store.list_events(waiting)
    assert sum(event["kind"] == "job.capacity_waiting" for event in events) == 1
    generation = service.store.generation

    clock[0] = 30
    service._admit()

    assert assert_budget_wait(service, waiting) == datetime.fromisoformat(stamp(35))
    assert service.store.list_events(waiting) == events
    assert service.store.generation == generation + 1


def test_global_budget_wait_uses_oldest_start_expiry(fleet):
    """C-6.25 F4: different start times use the earliest global expiry."""
    service, harness, clock = fleet
    add_codex_lanes(service, "codex-2")
    limits(service, global_=2)
    ended_start(service, harness, "succeeded", when=0)
    ended_start(service, harness, "succeeded", lane_id="codex-2", when=10)
    waiting = submit(service, harness, "waiting")
    clock[0] = 11

    service._admit()

    assert assert_budget_wait(service, waiting) == datetime.fromisoformat(stamp(60))


def test_start_budget_expiry_wakes_idle_admission(fleet, monkeypatch):
    service, harness, clock = fleet
    real_time = daemon_module.time
    origin = datetime.fromisoformat(stamp()).timestamp()
    monkeypatch.setattr(daemon_module, "time", SimpleNamespace(
        **{key: getattr(real_time, key) for key in dir(real_time) if key not in ("monotonic", "time")},
        monotonic=lambda: 1000 + clock[0], time=lambda: origin + clock[0],
    ))
    limits(service, lane=1)
    first = submit(service, harness, "first")
    waiting = submit(service, harness, "waiting")
    service._admit()
    clock[0] = 29
    service._admit()
    clock[0] = 29.5
    assert not service._admission_ready()

    clock[0] = 30
    assert service._admission_ready()
    service._admit()

    assert reservation_order(service) == [first, waiting]


def test_older_job_uses_its_other_lane_before_a_younger_job(fleet):
    service, harness, _ = fleet
    add_codex_lanes(service, "codex-2")
    limits(service, lane=1)
    ended = ended_start(service, harness, "succeeded", when=-1)
    older = submit(service, harness, "older")
    younger = submit(service, harness, "younger", pinned_lane="codex-2")
    assert service._pick(service.store.get_job(older)).chosen_lane == "codex-1"

    service._admit()

    assert reservation_order(service) == [ended, older]
    assert service.store.list_attempts(older)[0]["lane_id"] == "codex-2"
    assert not json.loads(service.store.get_job(older)["exclusions"])
    assert_budget_wait(service, younger)


def test_lane_budget_waiter_does_not_block_a_different_lane(fleet):
    service, harness, _ = fleet
    add_codex_lanes(service, "codex-2")
    service.policy["caps"]["max_active_attempts"] = 5
    limits(service, lane=1)
    ended = ended_start(service, harness, "succeeded", when=-1)
    older = submit(service, harness, "older", pinned_lane="codex-1")
    younger = submit(service, harness, "younger", pinned_lane="codex-2")

    service._admit()

    assert reservation_order(service) == [ended, younger]
    assert_budget_wait(service, older)
    assert service.store.list_attempts(younger)[0]["lane_id"] == "codex-2"


def test_lane_budget_waiter_keeps_last_pool_slot(fleet, monkeypatch):
    """C-6.25 F2: the oldest waiter keeps its FIFO claim even before expiry."""
    service, harness, clock = fleet
    freeze_datetime(monkeypatch, daemon_module.scheduler, clock)
    add_codex_lanes(service, "codex-2")
    service.policy["caps"]["max_active_attempts"] = 1
    limits(service, lane=1)
    ended_start(service, harness, "succeeded", when=-1)
    older = submit(service, harness, "older", pinned_lane="codex-1")
    younger = submit(service, harness, "younger", pinned_lane="codex-2")

    service._admit()
    assert assert_budget_wait(service, older) == datetime.fromisoformat(stamp(29))
    assert not service.store.list_attempts(younger)
    assert service._holds[younger]["reason"] == "slot-kept"
    assert service._holds[younger]["kept_for"] == older
    recheck = datetime.fromisoformat(service.store.get_job(younger)["next_check_at"])
    clock[0] = (recheck - datetime.fromisoformat(stamp(0))).total_seconds()
    assert 0 < clock[0] < 29

    service._admit()
    assert assert_budget_wait(service, older) == datetime.fromisoformat(stamp(29))
    assert not service.store.list_attempts(younger)
    assert service._holds[younger]["reason"] == "slot-kept"
    assert service._holds[younger]["kept_for"] == older

    clock[0] = 29
    service._admit()
    placed, = service.store.list_attempts(older)
    assert (placed["lane_id"], placed["reserved_at"]) == ("codex-1", stamp(29))


def test_lane_budget_uses_capacity_hold_when_provider_slot_is_kept(fleet):
    """C-6.25 F3: a lease waiter can keep the last provider slot."""
    service, harness, _ = fleet
    add_codex_lanes(service, "codex-2")
    service.policy["providers"] = {"codex": {"max_active_attempts": 1}}
    limits(service, lane=1)
    ended_start(service, harness, "succeeded", when=-1)
    out = str(harness.root / "shared-out.md")
    older = submit(service, harness, "lease-waiter", pinned_lane="codex-2", out_path=out)
    assert service.store.acquire_lease(f"out:{out}", "other-writer")
    waiting = submit(service, harness, "budget-waiter", pinned_lane="codex-1")

    service._admit()

    assert service._holds[older]["reason"] == "lease-held"
    assert not service.store.list_attempts(waiting)
    assert service._holds[waiting]["reason"] == "no-slot"
    assert service.store.get_job(waiting)["wait_reason"] == "capacity"


@pytest.mark.parametrize("scope", ["lane", "global"])
def test_future_reservation_counts_toward_start_budget(fleet, monkeypatch, capsys, scope):
    """C-6.25 F5: admission and status count starts after a backward clock step."""
    service, harness, _ = fleet
    limits(service, lane=1 if scope == "lane" else None, global_=1 if scope == "global" else None)
    ended_start(service, harness, "succeeded", when=20)
    waiting = submit(service, harness, "waiting", pinned_lane="codex-1")
    monkeypatch.setattr(cli, "_client", lambda args: SimpleNamespace(call=service.dispatch))

    service._admit()

    assert assert_budget_wait(service, waiting) == datetime.fromisoformat(stamp(50 if scope == "lane" else 80))
    assert cli.main(["status", "--json"]) == 0
    used = json.loads(capsys.readouterr().out)["start_budget"][scope]["used"]
    assert used == ({"codex-1": 1} if scope == "lane" else 1)


@pytest.mark.parametrize(("key", "invalid"), [
    ("lane_starts_per_window", -1), ("lane_starts_per_window", 1.5), ("lane_starts_per_window", True),
    ("global_starts_per_min", -1), ("global_starts_per_min", 1.5), ("global_starts_per_min", True),
    ("lane_start_window_s", 0), ("lane_start_window_s", -1), ("lane_start_window_s", 1.5),
    ("lane_start_window_s", 3601),
])
def test_policy_refuses_invalid_start_budget(fleet, tmp_path, key, invalid):
    """C-6.25 F8: reject invalid limits and lane windows beyond one hour."""
    service, _, _ = fleet
    path = tmp_path / "invalid-policy.json"
    policy = json.loads((service.root / "policy.json").read_text())
    policy["admission"][key] = invalid
    path.write_text(json.dumps(policy))

    with pytest.raises(PolicyError, match="must be a positive") as error:
        load_policy(path)
    assert error.value.key == f"admission.{key}"


def test_policy_accepts_maximum_lane_start_window(fleet):
    """C-6.25 F8: the one-hour window is accepted at the inclusive limit."""
    service, _, _ = fleet
    limits(service, lane=1, window=3600)
    save_policy(service)
    assert load_policy(service.root / "policy.json")["admission"]["lane_start_window_s"] == 3600


@pytest.mark.parametrize("offline_status", [False, True], ids=["live", "offline"])
def test_cli_status_shows_enabled_budgets_and_current_counts(fleet, monkeypatch, capsys, offline_status):
    """C-6.25 F8: text summarizes near-limit lanes while JSON keeps all counts."""
    service, harness, clock = fleet

    class Client:
        def call(self, *args):
            if offline_status:
                raise cli.DaemonUnavailable("fixture daemon is offline")
            return service.dispatch(*args)

    monkeypatch.setattr(cli, "_client", lambda args: Client())
    freeze_datetime(monkeypatch, offline, clock)
    assert cli.main(["status", "--json"]) == 0
    assert "start_budget" not in json.loads(capsys.readouterr().out)
    assert cli.main(["status"]) == 0
    assert "start budget" not in capsys.readouterr().out

    limits(service, lane=2, global_=4)
    save_policy(service)
    add_codex_lanes(service, "codex-2")
    submit(service, harness, "first")
    service._admit()
    assert cli.main(["status", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["start_budget"] == {
        "lane": {"limit": 2, "window_s": 30, "used": {"codex-1": 1, "codex-2": 0}},
        "global": {"limit": 4, "window_s": 60, "used": 1},
    }
    assert cli.main(["status"]) == 0
    output = capsys.readouterr().out
    assert "lane start budget" in output and "1/2" in output and "codex-1" in output
    assert "global start budget" in output and "1/4" in output
    assert [line.strip() for line in output.splitlines() if "lane start budget" in line] == [
        "lane start budget: 2 per 30 s; at or near the limit: codex-1 1/2",
    ]

    clock[0] = 30
    assert cli.main(["status", "--json"]) == 0
    counts = json.loads(capsys.readouterr().out)["start_budget"]
    assert counts["lane"]["used"] == {"codex-1": 0, "codex-2": 0}
    assert counts["global"]["used"] == 1
    assert cli.main(["status"]) == 0
    assert "lane start budget: 2 per 30 s; no lane near its limit" in capsys.readouterr().out

    limits(service, lane=2)
    save_policy(service)
    assert cli.main(["status", "--json"]) == 0
    assert set(json.loads(capsys.readouterr().out)["start_budget"]) == {"lane"}

    limits(service, global_=4)
    save_policy(service)
    assert cli.main(["status", "--json"]) == 0
    assert set(json.loads(capsys.readouterr().out)["start_budget"]) == {"global"}
