"""D-DAEMON-QUIET1: durable liveness stays bounded without a write per census."""

from __future__ import annotations

import copy
import dataclasses
import json
import random
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from subfleet import daemon as daemon_module, procs
from subfleet.store import Store
from tests.kill4_world import World, birth
from tests.unit.test_daemon_settle import (  # noqa: F401
    ATTEMPT, EMPTY, JOB, STARTED, attempt, daemon, publish_receipt, with_launch,
)


class Clock:
    def __init__(self, monkeypatch):
        self.seconds = 0.0
        self.wall_seconds = 0.0
        monkeypatch.setattr(daemon_module, "time", SimpleNamespace(monotonic=lambda: self.seconds))
        monkeypatch.setattr(daemon_module, "utcnow_ms", self.stamp)

    def stamp(self):
        at = datetime(2026, 10, 22, 11, tzinfo=timezone.utc) + timedelta(seconds=self.wall_seconds)
        return at.isoformat(timespec="milliseconds").replace("+00:00", "Z")

    def age(self, stamp):
        return (datetime.fromisoformat(self.stamp().replace("Z", "+00:00"))
                - datetime.fromisoformat(stamp.replace("Z", "+00:00"))).total_seconds()

    def set(self, seconds, *, wall=None):
        self.seconds = seconds
        self.wall_seconds = seconds if wall is None else wall


def table(*, extra_owned=False, escaped=(4400,)):
    rows = {4242: (1, 4242, "S", STARTED), 4243: (4242, 4242, "S", STARTED)}
    if extra_owned:
        rows[4250] = (4242, 4242, "S", STARTED)
    rows.update({pid: (4243, pid, "S", STARTED) for pid in escaped})
    return procs.ProcessTable(rows, "boot")


def evidence(core):
    return json.loads(attempt(core)["evidence_json"])


def liveness_events(core):
    return [row for row in core.store.list_events(JOB) if row["kind"] == "attempt.observed_alive"]


def saved_liveness_age(core, clock):
    saved = datetime.fromisoformat(evidence(core)["last_observed_alive_at"].replace("Z", "+00:00"))
    current = datetime.fromisoformat(clock.stamp().replace("Z", "+00:00"))
    return (current - saved).total_seconds()


def test_liveness_writes_at_the_minute_boundary_and_keeps_writing(daemon, monkeypatch):
    clock = Clock(monkeypatch)
    daemon._record_owned(attempt(daemon), table())
    initial = clock.stamp()
    generation = daemon.store.generation
    for seconds in (1, 30, 59.999):
        clock.set(seconds)
        daemon._record_owned(attempt(daemon), table())
        assert evidence(daemon)["last_observed_alive_at"] == initial
        assert daemon.store.generation == generation
    for seconds in (60, 120, 180):
        clock.set(seconds)
        daemon._record_owned(attempt(daemon), table())
        assert evidence(daemon)["last_observed_alive_at"] == clock.stamp()
    assert len(liveness_events(daemon)) == 3



def test_ownership_write_resets_the_liveness_pace_with_newest_observation(daemon, monkeypatch):
    clock = Clock(monkeypatch)
    daemon._record_owned(attempt(daemon), table())
    clock.set(59)
    daemon._record_owned(attempt(daemon), table(extra_owned=True))
    assert evidence(daemon)["last_observed_alive_at"] == clock.stamp()
    clock.set(60)
    daemon._record_owned(attempt(daemon), table(extra_owned=True))
    assert not liveness_events(daemon)
    clock.set(119)
    daemon._record_owned(attempt(daemon), table(extra_owned=True))
    assert evidence(daemon)["last_observed_alive_at"] == clock.stamp()
    assert len(liveness_events(daemon)) == 1


def test_liveness_pacing_is_independent_for_each_attempt(daemon, monkeypatch):
    clock = Clock(monkeypatch)
    second_id = JOB + "/a2"
    row = attempt(daemon)
    second = {key: value for key, value in row.items() if key in daemon.store._columns["attempts"]}
    second.update(attempt_id=second_id, seq=2)
    daemon.store.add_attempt(second)
    daemon._record_owned(attempt(daemon), table())
    clock.set(30)
    daemon._record_owned(dict(daemon.store.get_attempt(second_id)), table())
    clock.set(60)
    daemon._record_owned(attempt(daemon), table())
    daemon._record_owned(dict(daemon.store.get_attempt(second_id)), table())
    assert evidence(daemon)["last_observed_alive_at"] == clock.stamp()
    second_saved = json.loads(daemon.store.get_attempt(second_id)["evidence_json"])["last_observed_alive_at"]
    assert second_saved != clock.stamp()
    clock.set(90)
    daemon._record_owned(dict(daemon.store.get_attempt(second_id)), table())
    assert json.loads(daemon.store.get_attempt(second_id)["evidence_json"])["last_observed_alive_at"] == clock.stamp()
    assert [row["attempt_id"] for row in liveness_events(daemon)] == [ATTEMPT, second_id]


def test_liveness_age_stays_within_one_minute_plus_inspection_interval(daemon, monkeypatch):
    clock = Clock(monkeypatch)
    daemon.inspect_interval_s = 1.3
    daemon._record_owned(attempt(daemon), table())
    for inspection in range(1, 301):
        clock.set(inspection * daemon.inspect_interval_s)
        daemon._record_owned(attempt(daemon), table())
        saved = datetime.fromisoformat(evidence(daemon)["last_observed_alive_at"].replace("Z", "+00:00"))
        current = datetime.fromisoformat(clock.stamp().replace("Z", "+00:00"))
        assert 0 <= (current - saved).total_seconds() <= 60 + daemon.inspect_interval_s
    assert len(liveness_events(daemon)) == 6


def test_liveness_wall_clock_rollback_never_moves_saved_observation_backwards(daemon, monkeypatch):
    clock = Clock(monkeypatch)
    clock.set(100)
    daemon._record_owned(attempt(daemon), table())
    saved = evidence(daemon)["last_observed_alive_at"]
    clock.set(160, wall=95)
    daemon._record_owned(attempt(daemon), table())
    assert evidence(daemon)["last_observed_alive_at"] == saved
    # Ownership changes still commit, and must respect the same durable floor.
    clock.set(161, wall=94)
    daemon._record_owned(attempt(daemon), table(extra_owned=True))
    assert evidence(daemon)["last_observed_alive_at"] == saved
    assert "4250" in evidence(daemon)["owned_identities"]
    clock.set(222, wall=101)
    daemon._record_owned(attempt(daemon), table(extra_owned=True))
    assert evidence(daemon)["last_observed_alive_at"] == clock.stamp()


def test_rollback_floor_can_increase_lost_charge_relative_to_old_implementation(
        daemon, monkeypatch, tmp_path):
    clock = Clock(monkeypatch)
    monkeypatch.setattr(daemon_module, "age", clock.age)
    daemon.store.update_attempt(ATTEMPT, started_at=clock.stamp())
    reference_store = Store(tmp_path / "reference.sqlite3")
    daemon.store.connection.backup(reference_store.connection)
    # _lost records the charge endpoint before finalization; isolate that
    # decision from stream capture, salvage and terminal-state publication.
    reference = SimpleNamespace(store=reference_store, _finalize=lambda *args, **kwargs: None)
    monkeypatch.setattr(daemon, "_finalize", lambda *args, **kwargs: None)
    try:
        for monotonic, wall in ((100, 100), (160, 95)):
            clock.set(monotonic, wall=wall)
            snapshot = table()
            _record_owned_before_pacing(reference, attempt(reference), snapshot)
            daemon._record_owned(attempt(daemon), snapshot)
        clock.set(170, wall=110)
        daemon_module.Daemon._lost(reference, attempt(reference), census=EMPTY)
        daemon._lost(attempt(daemon), census=EMPTY)
        assert daemon_module.Daemon._running_s(reference, JOB) == 95
        assert daemon._running_s(JOB) == 100
        assert attempt(reference)["finished_at"] == evidence(reference)["last_observed_alive_at"]
        assert attempt(daemon)["finished_at"] == evidence(daemon)["last_observed_alive_at"]
    finally:
        reference_store.close()


def test_rollback_future_saved_observation_caps_lost_charge_at_current_wall_time(daemon, monkeypatch):
    clock = Clock(monkeypatch)
    monkeypatch.setattr(daemon_module, "age", clock.age)
    daemon.store.update_attempt(ATTEMPT, started_at=clock.stamp())
    monkeypatch.setattr(daemon, "_finalize", lambda *args, **kwargs: None)
    clock.set(100)
    daemon._record_owned(attempt(daemon), table())
    saved = evidence(daemon)["last_observed_alive_at"]
    clock.set(101, wall=90)
    daemon._record_owned(attempt(daemon), table())
    assert evidence(daemon)["last_observed_alive_at"] == saved
    assert clock.age(saved) == -10
    daemon._lost(attempt(daemon), census=EMPTY)
    assert attempt(daemon)["finished_at"] == clock.stamp()
    assert daemon._running_s(JOB) == 90


@pytest.mark.parametrize("refresh_after_step", [False, True], ids=["before-refresh", "after-refresh"])
def test_forward_wall_clock_step_has_no_minute_freshness_or_charge_bound(
        daemon, monkeypatch, refresh_after_step):
    clock = Clock(monkeypatch)
    monkeypatch.setattr(daemon_module, "age", clock.age)
    daemon.store.update_attempt(ATTEMPT, started_at=clock.stamp())
    monkeypatch.setattr(daemon, "_finalize", lambda *args, **kwargs: None)
    daemon._record_owned(attempt(daemon), table())
    # Monotonic time advances normally, while the observation's wall clock
    # jumps forward. Pacing therefore cannot give a wall-clock freshness bound.
    clock.set(1, wall=3600)
    daemon._record_owned(attempt(daemon), table())
    assert saved_liveness_age(daemon, clock) == 3600
    assert not liveness_events(daemon)
    if refresh_after_step:
        clock.set(60, wall=3659)
        daemon._record_owned(attempt(daemon), table())
        assert saved_liveness_age(daemon, clock) == 0
        assert len(liveness_events(daemon)) == 1
    daemon._lost(attempt(daemon), census=EMPTY)
    # A loss before refresh retains the old endpoint. A loss after refresh
    # includes the wall-clock step in its charge, despite only 60 monotonic s.
    assert daemon._running_s(JOB) == (3659 if refresh_after_step else 0)
    assert attempt(daemon)["finished_at"] == evidence(daemon)["last_observed_alive_at"]


def test_liveness_first_fresh_observation_after_restart_writes(daemon, monkeypatch):
    clock = Clock(monkeypatch)
    daemon._record_owned(attempt(daemon), table())
    clock.set(1)
    daemon._record_owned(attempt(daemon), table())
    assert not liveness_events(daemon)
    # Restart forgets both table identities and pace, but retains durable evidence.
    daemon._counted_tables.clear()
    daemon._last_observed_alive_write.clear()
    clock.set(2)
    daemon._record_owned(attempt(daemon), table())
    assert evidence(daemon)["last_observed_alive_at"] == clock.stamp()
    assert len(liveness_events(daemon)) == 1


def test_failed_liveness_commit_retries_the_same_table_and_observation(daemon, monkeypatch):
    clock = Clock(monkeypatch)
    daemon._record_owned(attempt(daemon), table())
    original_pace = dict(daemon._last_observed_alive_write)
    saved = evidence(daemon)
    snapshot = table()
    clock.set(60)
    real_transaction = daemon.store.transaction

    @contextmanager
    def fail_at_commit(kind="state.changed", **kwargs):
        with real_transaction(kind, **kwargs) as tx:
            yield tx
            if kind == "attempt.observed_alive":
                raise sqlite3.OperationalError("injected commit refusal")

    monkeypatch.setattr(daemon.store, "transaction", fail_at_commit)
    a = attempt(daemon)
    with pytest.raises(sqlite3.OperationalError, match="injected commit refusal"):
        daemon._record_owned(a, snapshot)
    assert evidence(daemon) == saved
    assert json.loads(a["evidence_json"]) == saved
    assert daemon._last_observed_alive_write == original_pace
    assert daemon._counted_tables[ATTEMPT] is not snapshot
    monkeypatch.setattr(daemon.store, "transaction", real_transaction)
    daemon._record_owned(a, snapshot)
    assert evidence(daemon)["last_observed_alive_at"] == clock.stamp()
    assert len(liveness_events(daemon)) == 1
    assert daemon._counted_tables[ATTEMPT] is snapshot



@pytest.mark.parametrize(
    ("kind", "changed"),
    [("attempt.processes_recorded", {"extra_owned": True}),
     ("attempt.counted_recorded", {"escaped": (4400, 4401)})],
    ids=["owned", "counted"],
)
def test_failed_identity_commit_does_not_consume_pace(daemon, monkeypatch, kind, changed):
    clock = Clock(monkeypatch)
    daemon._record_owned(attempt(daemon), table())
    original_pace = dict(daemon._last_observed_alive_write)
    saved = evidence(daemon)
    previous_table = daemon._counted_tables[ATTEMPT]
    snapshot = table(**changed)
    clock.set(59)
    real_transaction = daemon.store.transaction

    @contextmanager
    def fail_at_commit(event_kind="state.changed", **kwargs):
        with real_transaction(event_kind, **kwargs) as tx:
            yield tx
            if event_kind == kind:
                raise sqlite3.OperationalError("injected identity commit refusal")

    monkeypatch.setattr(daemon.store, "transaction", fail_at_commit)
    a = attempt(daemon)
    with pytest.raises(sqlite3.OperationalError, match="injected identity commit refusal"):
        daemon._record_owned(a, snapshot)
    assert daemon._last_observed_alive_write == original_pace
    assert evidence(daemon) == saved
    assert json.loads(a["evidence_json"]) == saved
    assert daemon._counted_tables[ATTEMPT] is previous_table

    monkeypatch.setattr(daemon.store, "transaction", real_transaction)
    daemon._record_owned(a, snapshot)
    assert evidence(daemon)["last_observed_alive_at"] == clock.stamp()
    assert daemon._last_observed_alive_write[ATTEMPT] == 59
    assert daemon._counted_tables[ATTEMPT] is snapshot
    clock.set(60)
    daemon._record_owned(attempt(daemon), table(**changed))
    assert not liveness_events(daemon)
    clock.set(119)
    daemon._record_owned(attempt(daemon), table(**changed))
    assert evidence(daemon)["last_observed_alive_at"] == clock.stamp()
    assert len(liveness_events(daemon)) == 1


def test_liveness_pace_starts_at_observation_before_a_slow_successful_commit(daemon, monkeypatch):
    clock = Clock(monkeypatch)
    monkeypatch.setattr(daemon_module, "age", clock.age)
    daemon.inspect_interval_s = 1
    daemon.store.update_attempt(ATTEMPT, started_at=clock.stamp())
    daemon._record_owned(attempt(daemon), table())
    real_transaction = daemon.store.transaction
    delayed = False

    @contextmanager
    def slow_commit(kind="state.changed", **kwargs):
        nonlocal delayed
        with real_transaction(kind, **kwargs) as tx:
            yield tx
            if kind == "attempt.observed_alive" and not delayed:
                delayed = True
                clock.set(70)  # The observation at 60 does not commit until 70.

    monkeypatch.setattr(daemon.store, "transaction", slow_commit)
    clock.set(60)
    daemon._record_owned(attempt(daemon), table())
    assert len(liveness_events(daemon)) == 1
    assert saved_liveness_age(daemon, clock) == 10
    for seconds in range(71, 130):
        clock.set(seconds)
        daemon._record_owned(attempt(daemon), table())
        assert saved_liveness_age(daemon, clock) <= 60 + daemon.inspect_interval_s
    assert len(liveness_events(daemon)) == 2
    assert saved_liveness_age(daemon, clock) == 9
    monkeypatch.setattr(daemon, "_finalize", lambda *args, **kwargs: None)
    daemon._lost(attempt(daemon), census=EMPTY)
    assert daemon._running_s(JOB) == 120


def test_replacing_commit_latency_is_included_in_saved_observation_age(daemon, monkeypatch):
    clock = Clock(monkeypatch)
    daemon.inspect_interval_s = 1
    daemon._record_owned(attempt(daemon), table())
    real_transaction = daemon.store.transaction
    durable_ages = []
    reader = sqlite3.connect(daemon.store.path.resolve().as_uri() + "?mode=ro", uri=True)

    @contextmanager
    def slow_commit(kind="state.changed", **kwargs):
        with real_transaction(kind, **kwargs) as tx:
            yield tx
            if kind == "attempt.observed_alive":
                clock.set(70 if not durable_ages else 129)
                saved = json.loads(reader.execute(
                    "SELECT evidence_json FROM attempts WHERE attempt_id=?", (ATTEMPT,)
                ).fetchone()[0])["last_observed_alive_at"]
                age = (datetime.fromisoformat(clock.stamp().replace("Z", "+00:00"))
                       - datetime.fromisoformat(saved.replace("Z", "+00:00"))).total_seconds()
                durable_ages.append(age)
                # The old observation remains durable while its replacement
                # commits, so that write's latency belongs in the bound.
                assert age <= 60 + daemon.inspect_interval_s + 10
                if len(durable_ages) == 2:
                    clock.set(130)

    monkeypatch.setattr(daemon.store, "transaction", slow_commit)
    try:
        clock.set(60)
        daemon._record_owned(attempt(daemon), table())
        for seconds in range(71, 121):
            clock.set(seconds)
            daemon._record_owned(attempt(daemon), table())
        assert durable_ages == [70, 69]
        assert saved_liveness_age(daemon, clock) == 10
        assert len(liveness_events(daemon)) == 2
    finally:
        reader.close()


def test_repeated_table_cannot_advance_saved_liveness_even_after_minute(daemon, monkeypatch):
    clock = Clock(monkeypatch)
    first = table()
    daemon._record_owned(attempt(daemon), first)
    saved = evidence(daemon)
    pace = dict(daemon._last_observed_alive_write)
    generation = daemon.store.generation
    clock.set(180)
    daemon._record_owned(attempt(daemon), first)
    assert evidence(daemon) == saved
    assert daemon._last_observed_alive_write == pace
    assert daemon.store.generation == generation
    daemon._record_owned(attempt(daemon), table())
    assert evidence(daemon)["last_observed_alive_at"] == clock.stamp()
    assert len(liveness_events(daemon)) == 1


@pytest.mark.parametrize("ending", ["succeeded", "lost", "quarantined"])
def test_ended_attempts_leave_no_liveness_pacing_entry(daemon, monkeypatch, ending):
    clock = Clock(monkeypatch)
    daemon._record_owned(attempt(daemon), table())
    assert ATTEMPT in daemon._last_observed_alive_write
    if ending == "quarantined":
        daemon._quarantine(attempt(daemon), EMPTY, "test ending")
    else:
        with_launch(daemon, monkeypatch)
        daemon._contain = lambda a: EMPTY
        if ending == "succeeded":
            publish_receipt(daemon, rc=0)
            daemon._finalize(attempt(daemon))
        else:
            daemon._lost(attempt(daemon), census=EMPTY)
    assert attempt(daemon)["state"] == ending
    assert ATTEMPT not in daemon._last_observed_alive_write
    # The control loop also prunes stale entries, preserving a different live attempt.
    daemon._last_observed_alive_write.update({ATTEMPT: 0.0, "still-live/a1": 1.0})
    daemon._forget_paced({"still-live/a1"})
    assert daemon._last_observed_alive_write["still-live/a1"] == 1.0
    assert ATTEMPT not in daemon._last_observed_alive_write


def test_terminal_attempt_worker_also_drops_liveness_pacing_entry(daemon, monkeypatch):
    Clock(monkeypatch)
    daemon._record_owned(attempt(daemon), table())
    with daemon.store.transaction("test.finished") as tx:
        tx.execute("UPDATE attempts SET state='succeeded' WHERE attempt_id=?", (ATTEMPT,))
    daemon._process_attempt(ATTEMPT)
    assert ATTEMPT not in daemon._last_observed_alive_write


def test_ownership_events_match_the_original_flow_and_coalesce_fresh_observations(
        daemon, monkeypatch, tmp_path):
    clock = Clock(monkeypatch)
    reference_store = Store(tmp_path / "reference.sqlite3")
    daemon.store.connection.backup(reference_store.connection)
    reference = SimpleNamespace(store=reference_store)
    snapshots = [table(), table(extra_owned=True, escaped=(4400, 4401)),
                 table(extra_owned=True, escaped=(4401,)),
                 table(extra_owned=True, escaped=(4401,)),
                 table(extra_owned=True, escaped=(4401,))]
    try:
        for seconds, snapshot in enumerate(snapshots):
            clock.set(seconds)
            _record_owned_before_pacing(reference, dict(reference.store.get_attempt(ATTEMPT)), snapshot)
            daemon._record_owned(attempt(daemon), snapshot)
            if seconds < 4:
                assert evidence(daemon)["last_observed_alive_at"] == clock.stamp()
        kinds = {"attempt.processes_recorded", "attempt.counted_recorded"}
        owned_events = lambda core: [(row["kind"], row["data_json"])
                                    for row in core.store.list_events(JOB) if row["kind"] in kinds]
        expected = owned_events(reference)
        assert [kind for kind, _ in expected] == [
            "attempt.processes_recorded", "attempt.counted_recorded",
            "attempt.processes_recorded", "attempt.counted_recorded",
            "attempt.counted_recorded", "attempt.counted_recorded",
        ]
        assert owned_events(daemon) == expected[:3]
        daemon._flush_counted(ATTEMPT)
        assert counted_rows(daemon) == [{"pids": [4400]}, {"pids": [4401], "expired_pids": [4400]}]
        # No standalone observation is needed while ownership transactions carry it.
        assert not liveness_events(daemon)
    finally:
        reference_store.close()


COUNTED = "attempt.counted_recorded"


def counted_rows(core, aid=ATTEMPT):
    return [json.loads(row["data_json"]) for row in core.store.query(
        "SELECT data_json FROM events WHERE attempt_id=? AND kind=? ORDER BY event_id", (aid, COUNTED))]


def pending_changes(core, clock):
    core._record_owned(attempt(core), table())
    clock.set(1)
    core._record_owned(attempt(core), table(escaped=(4401,)))
    clock.set(2)
    core._record_owned(attempt(core), table(escaped=(4401, 4402)))


def test_counted_pace_uses_monotonic_minutes_per_attempt(daemon, monkeypatch):
    clock = Clock(monkeypatch)
    other = JOB + "/a2"
    row = {k: v for k, v in attempt(daemon).items() if k in daemon.store._columns["attempts"]}
    daemon.store.add_attempt({**row, "attempt_id": other, "seq": 2})

    def inspect(aid, pid):
        daemon._record_owned(dict(daemon.store.get_attempt(aid)), table(escaped=(pid,)))

    inspect(ATTEMPT, 4400)
    clock.set(30, wall=3600)
    inspect(other, 4500)
    clock.set(59.999, wall=7200)
    inspect(ATTEMPT, 4401)
    assert counted_rows(daemon) == [{"pids": [4400]}]
    assert counted_rows(daemon, other) == [{"pids": [4500]}]
    clock.set(60, wall=0)
    inspect(ATTEMPT, 4402)
    inspect(other, 4501)
    assert counted_rows(daemon)[1:] == [{"pids": [4401, 4402], "expired_pids": [4400]}]
    assert len(counted_rows(daemon, other)) == 1
    clock.set(90, wall=1)
    inspect(other, 4502)
    assert counted_rows(daemon, other)[1:] == [{"pids": [4501, 4502], "expired_pids": [4500]}]


def test_quiet_inspection_drains_a_burst_at_the_boundary(daemon, monkeypatch):
    clock = Clock(monkeypatch)
    pending_changes(daemon, clock)
    for t in (59, 60, 61):
        clock.set(t)
        daemon._record_owned(attempt(daemon), table(escaped=(4401, 4402)))
        assert len(counted_rows(daemon)) == (1 if t < 60 else 2)
    assert counted_rows(daemon)[1] == {"pids": [4401, 4402], "expired_pids": [4400]}
    assert not liveness_events(daemon)


def test_quiet_drain_uses_sample_before_slow_ownership_commit(daemon, monkeypatch):
    clock = Clock(monkeypatch)
    pending_changes(daemon, clock)
    transaction = daemon.store.transaction

    @contextmanager
    def slow_ownership(kind, **kwargs):
        with transaction(kind, **kwargs) as tx:
            yield tx
            if kind == "attempt.processes_recorded":
                clock.set(61)

    monkeypatch.setattr(daemon.store, "transaction", slow_ownership)
    clock.set(59)
    daemon._record_owned(attempt(daemon), table(extra_owned=True, escaped=(4401, 4402)))
    assert clock.seconds == 61
    assert counted_rows(daemon) == [{"pids": [4400]}]
    daemon._record_owned(attempt(daemon), table(extra_owned=True, escaped=(4401, 4402)))
    assert counted_rows(daemon)[1:] == [{"pids": [4401, 4402], "expired_pids": [4400]}]


def test_inspection_waits_only_for_its_own_claim(daemon, monkeypatch):
    clock = Clock(monkeypatch)
    pending_changes(daemon, clock)
    claims = daemon._counted_claims
    other = "synthetic-other/a1"
    claims.active.update((ATTEMPT, other))
    waited = []

    def finish_flush(timeout=None):
        # Complete just this attempt's forced flush at the condition wait.
        assert ATTEMPT in claims.active, "inspection waited for another attempt"
        waited.append(ATTEMPT)
        daemon._counted_audits[ATTEMPT] = daemon_module._CountedAudit(JOB, clock.seconds)
        claims.release(ATTEMPT)

    monkeypatch.setattr(claims.changed, "wait", finish_flush)
    daemon._record_owned(attempt(daemon), table(escaped=(4401, 4402, 4403)))
    assert waited == [ATTEMPT]
    assert claims.active == {other}
    assert daemon._counted_audits[ATTEMPT].pids == (4403,)


def test_live_flush_skips_an_active_claim(daemon, monkeypatch):
    clock = Clock(monkeypatch)
    pending_changes(daemon, clock)
    claims = daemon._counted_claims
    claims.active.add(ATTEMPT)
    daemon._flush_counted(ATTEMPT)
    assert counted_rows(daemon) == [{"pids": [4400]}]
    assert ATTEMPT in claims.active


def test_counted_caps_apply_to_first_paced_and_flushed_rows(daemon, monkeypatch):
    clock = Clock(monkeypatch)
    for t, start in [(0, 10000), (1, 11000), (2, 12000), (60, 13000), (61, 14000)]:
        clock.set(t)
        daemon._record_owned(attempt(daemon), table(escaped=range(start, start + 503)))
        assert len(daemon._counted_audits[ATTEMPT].pids) <= 500
        assert len(daemon._counted_audits[ATTEMPT].expired) <= 500
    daemon._flush_counted(ATTEMPT)
    assert counted_rows(daemon) == [
        {"pids": list(range(10000, 10500)), "pids_more": 3},
        {"pids": list(range(11000, 11500)), "pids_more": 1009,
         "expired_pids": list(range(10000, 10500)), "expired_more": 506},
        {"pids": list(range(14000, 14500)), "pids_more": 3,
         "expired_pids": list(range(12000, 12500)), "expired_more": 3},
    ]
    assert len(evidence(daemon)["counted_identities"]) == 1006


@pytest.mark.parametrize("when", [3, 60], ids=["suppressed", "due"])
def test_counted_rollback_keeps_pending_ids_and_clock(daemon, monkeypatch, when):
    clock = Clock(monkeypatch)
    pending_changes(daemon, clock)
    saved = attempt(daemon)
    original = daemon._counted_audits[ATTEMPT]
    clock.set(when)
    snapshot = table(escaped=(4401, 4402, 4403))
    transaction = daemon.store.transaction

    @contextmanager
    def refuse(kind, **kwargs):
        with transaction(kind, **kwargs) as tx:
            yield tx
            if kind == COUNTED:
                assert daemon._counted_audits[ATTEMPT] == original
                raise sqlite3.OperationalError("counted commit failed")

    with monkeypatch.context() as patch:
        patch.setattr(daemon.store, "transaction", refuse)
        with pytest.raises(sqlite3.OperationalError, match="counted commit failed"):
            daemon._record_owned(saved, snapshot)
    assert daemon._counted_audits[ATTEMPT] == original
    assert attempt(daemon) == saved
    assert counted_rows(daemon) == [{"pids": [4400]}]
    daemon._record_owned(saved, snapshot)
    if when < 60:
        assert len(counted_rows(daemon)) == 1
        daemon._flush_counted(ATTEMPT)
    assert counted_rows(daemon)[1:] == [{"pids": [4401, 4402, 4403], "expired_pids": [4400]}]


def test_expiry_only_flush_keeps_job_and_restarts_minute(daemon, monkeypatch):
    clock = Clock(monkeypatch)
    daemon._record_owned(attempt(daemon), table())
    for t in (1, 2):
        clock.set(t)
        daemon._record_owned(attempt(daemon), table(escaped=()))
    daemon._flush_counted(ATTEMPT)
    rows = [json.loads(row["data_json"]) for row in daemon.store.list_events(JOB) if row["kind"] == COUNTED]
    assert rows == [{"pids": [4400]}, {"pids": [], "expired_pids": [4400]}]
    # The old sample at zero must no longer make the next change due at 60.
    clock.set(60)
    daemon._record_owned(attempt(daemon), table(escaped=(4401,)))
    assert counted_rows(daemon) == rows
    clock.set(62)
    daemon._record_owned(attempt(daemon), table(escaped=(4401,)))
    assert counted_rows(daemon) == [*rows, {"pids": [4401]}]


@pytest.mark.parametrize("state", ["running", "finalizing"])
def test_flush_before_census_and_immediate_census_rows(daemon, monkeypatch, state):
    clock = Clock(monkeypatch)
    pending_changes(daemon, clock)
    daemon.store.update_attempt(ATTEMPT, state=state)
    world = World(ATTEMPT, str(daemon.root)).install(monkeypatch)
    flushed = {"pids": [4401, 4402], "expired_pids": [4400]}
    real = procs.containment

    def census(*args, **kwargs):
        assert counted_rows(daemon)[1] == flushed
        return real(*args, **kwargs)

    monkeypatch.setattr(procs, "containment", census)
    for pid in (4403, 4404):
        world.add(pid, 1, marked=True)
        daemon._contain(attempt(daemon))
    assert counted_rows(daemon) == [{"pids": [4400]}, flushed, {"pids": [4403]}, {"pids": [4404]}]


@pytest.mark.parametrize("error", [sqlite3.OperationalError, ValueError])
def test_failed_flush_keeps_history_and_kill_proceeds(daemon, monkeypatch, caplog, error):
    clock = Clock(monkeypatch)
    pending_changes(daemon, clock)
    world = World(ATTEMPT, str(daemon.root)).install(monkeypatch)
    world.add(4402, 1, hidden=True, start=STARTED)
    original = daemon._counted_audits[ATTEMPT]
    real = daemon.store.add_event
    calls = []

    def fail(kind, **kwargs):
        if kind == COUNTED:
            calls.append("flush")
            assert daemon._counted_audits[ATTEMPT] == original
            raise error("flush refused")
        return real(kind, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(daemon.store, "add_event", fail)
        daemon._kill_attempt(attempt(daemon))
    assert calls and "flush refused" in caplog.text
    assert world.tables and world.signalled() == {4402}
    assert daemon._counted_audits[ATTEMPT] == original
    daemon._contain(attempt(daemon))
    assert counted_rows(daemon)[1:] == [{"pids": [4401, 4402], "expired_pids": [4400]}]


def test_flush_does_not_wait_for_a_busy_database(daemon, monkeypatch):
    clock = Clock(monkeypatch)
    pending_changes(daemon, clock)
    original = daemon._counted_audits[ATTEMPT]
    db = daemon.store.connection
    statements = []
    other = sqlite3.connect(daemon.store.path)
    try:
        other.execute("BEGIN IMMEDIATE")
        db.set_trace_callback(statements.append)
        daemon._flush_counted(ATTEMPT)
        assert daemon._counted_audits[ATTEMPT] == original
        assert "PRAGMA busy_timeout=0" in statements
        assert db.execute("PRAGMA busy_timeout").fetchone()[0] == 5000
    finally:
        db.set_trace_callback(None)
        other.close()
    daemon._flush_counted(ATTEMPT)
    assert counted_rows(daemon)[1:] == [{"pids": [4401, 4402], "expired_pids": [4400]}]


def test_quarantine_worker_and_control_tick_flush_once(daemon, monkeypatch):
    clock = Clock(monkeypatch)
    daemon._record_owned(attempt(daemon), table(escaped=(150,)))
    clock.set(1)
    daemon._record_owned(attempt(daemon), table(escaped=(150, 151)))
    a = attempt(daemon)
    control = threading.current_thread()
    busy, before_insert, resume = threading.Event(), threading.Event(), threading.Event()
    add_event = daemon.store.add_event

    def pause_worker(kind, **kwargs):
        if kind == COUNTED and threading.current_thread() is not control:
            if not busy.is_set():
                try:
                    return add_event(kind, **kwargs)
                except sqlite3.OperationalError:
                    busy.set()
                    raise
            # The worker has committed quarantine and copied the pending IDs.
            before_insert.set()
            if not resume.wait(5):
                pytest.fail("control tick blocked behind the worker's pending insert")
        return add_event(kind, **kwargs)

    monkeypatch.setattr(daemon.store, "add_event", pause_worker)
    with ThreadPoolExecutor(max_workers=1) as pool:
        with daemon.store._lock:
            worker = pool.submit(daemon._quarantine, a, EMPTY, "test ending")
            assert busy.wait(5)
        try:
            assert before_insert.wait(5)
            assert attempt(daemon)["state"] == "quarantined"
            live = {row["attempt_id"] for row in daemon.store.query(daemon_module.LIVE_TICK)}
            assert ATTEMPT not in live
            daemon._forget_paced(live)
        finally:
            resume.set()
        worker.result(timeout=5)
    assert counted_rows(daemon).count({"pids": [151]}) == 1
    assert ATTEMPT not in daemon._counted_audits


@contextmanager
def terminal_with_busy_writer(daemon):
    daemon.store.update_attempt(ATTEMPT, state="succeeded")
    writer = sqlite3.connect(daemon.store.path)
    try:
        writer.execute("BEGIN IMMEDIATE")
        daemon._process_attempt(ATTEMPT)
        yield
    finally:
        writer.close()


def test_terminal_history_pins_job_and_cannot_follow_reused_id(daemon, monkeypatch):
    clock = Clock(monkeypatch)
    store = daemon.store
    job = store.one("SELECT * FROM jobs WHERE job_id=?", (JOB,))
    row = store.one("SELECT * FROM attempts WHERE attempt_id=?", (ATTEMPT,))
    daemon.conversations = SimpleNamespace(retention_pins=lambda: {"other-job"})

    def retire(pins):
        if JOB in pins:
            return False
        with store.transaction("test.retired") as tx:
            for name in ("events", "attempts", "jobs"):
                tx.execute(f"DELETE FROM {name} WHERE job_id=?", (JOB,))
        return True

    daemon._record_owned(attempt(daemon), table(escaped=(110,)))
    assert daemon._retention_pins() == {"other-job"}  # Just a pacing clock.
    clock.set(1)
    daemon._record_owned(attempt(daemon), table(escaped=(110, 111)))
    live_pins = daemon._retention_pins()
    store.update_job(JOB, state="succeeded")
    clock.set(10)
    with terminal_with_busy_writer(daemon):
        daemon._forget_paced(set())
    assert ATTEMPT in daemon._counted_claims.deadlines
    pins = daemon._retention_pins()
    assert JOB in pins
    assert not retire(pins)
    assert JOB in live_pins

    # Bypass the pin to model reuse in the repeated local hour. The control
    # loop sees a live attempt with the same id before its next retry.
    assert retire(set())
    store.add_job(job, request_id="synthetic-repeated-hour")
    store.add_attempt(row)
    daemon._forget_paced({ATTEMPT})
    clock.set(605)
    daemon._record_owned(attempt(daemon), table(escaped=(222,)))
    assert counted_rows(daemon) == [{"pids": [222]}]
    assert ATTEMPT not in daemon._counted_claims.deadlines
    clock.set(606)
    daemon._record_owned(attempt(daemon), table(escaped=(222, 223)))
    clock.set(610)
    daemon._flush_counted(ATTEMPT)
    assert counted_rows(daemon) == [{"pids": [222]}, {"pids": [223]}]
    assert JOB not in daemon._retention_pins()


def test_quiet_first_inspection_cannot_flush_a_previous_attempt(daemon, monkeypatch):
    clock = Clock(monkeypatch)
    daemon.conversations = SimpleNamespace(retention_pins=set)
    claims = daemon_module._counted_claims(daemon)
    claims.deadlines[ATTEMPT] = 600
    # The deadline itself pins the job, even between publication and cleanup.
    assert daemon._retention_pins() == {JOB}
    daemon._counted_audits = {ATTEMPT: daemon_module._CountedAudit(JOB, last=0, pids=(111,))}
    clock.set(61)
    daemon._record_owned(attempt(daemon), table(escaped=()))
    assert not counted_rows(daemon)
    assert ATTEMPT not in claims.deadlines
    assert ATTEMPT not in daemon._counted_audits
    assert not daemon._retention_pins()


@pytest.mark.parametrize("added", [(), (4403,)], ids=["quiet", "merge"])
def test_terminal_observation_during_ownership_keeps_same_attempt_history(daemon, monkeypatch, added):
    clock = Clock(monkeypatch)
    pending_changes(daemon, clock)
    transaction = daemon.store.transaction

    @contextmanager
    def end_after_ownership(kind, **kwargs):
        with transaction(kind, **kwargs) as tx:
            yield tx
        if kind == "attempt.processes_recorded":
            with terminal_with_busy_writer(daemon):
                assert ATTEMPT in daemon._counted_claims.deadlines

    monkeypatch.setattr(daemon.store, "transaction", end_after_ownership)
    clock.set(59)
    daemon._record_owned(attempt(daemon), table(extra_owned=True, escaped=(4401, 4402, *added)))
    daemon._forget_paced(set())
    assert counted_rows(daemon)[1:] == [{"pids": [4401, 4402, *added], "expired_pids": [4400]}]
    assert ATTEMPT not in daemon._counted_claims.deadlines


def test_terminal_tick_during_inspection_leaves_no_retry_after_commit(daemon, monkeypatch):
    clock = Clock(monkeypatch)
    pending_changes(daemon, clock)
    other = "synthetic-other/a1"
    daemon._counted_claims.deadlines[other] = 650
    transaction = daemon.store.transaction

    @contextmanager
    def terminal_before_publication(kind, **kwargs):
        with transaction(kind, **kwargs) as tx:
            yield tx
        if kind == COUNTED:
            daemon.store.update_attempt(ATTEMPT, state="succeeded")
            daemon._forget_paced(set())

    clock.set(60)
    monkeypatch.setattr(daemon.store, "transaction", terminal_before_publication)
    daemon._record_owned(attempt(daemon), table(escaped=(4401, 4402, 4403)))
    daemon._forget_paced(set())
    assert ATTEMPT not in daemon._counted_audits
    assert ATTEMPT not in daemon._counted_claims.deadlines
    assert daemon._counted_claims.deadlines == {other: 650}
    assert counted_rows(daemon)[1:] == [{"pids": [4401, 4402, 4403], "expired_pids": [4400]}]


def test_counted_history_busy_past_deadline(daemon, monkeypatch, caplog):
    clock = Clock(monkeypatch)
    daemon._record_owned(attempt(daemon), table(escaped=range(5000, 5505)))
    for second in (1, 2):
        clock.set(second)
        daemon._record_owned(attempt(daemon), table(escaped=range(6000, 6503)))
    clock.set(100)
    with terminal_with_busy_writer(daemon):
        assert sum("could not flush counted" in msg for msg in caplog.messages) == 1
        clock.set(699)
        daemon._forget_paced(set())
        assert ATTEMPT in daemon._counted_audits
        assert ATTEMPT not in daemon._counted_claims.active
        assert sum("could not flush counted" in msg for msg in caplog.messages) == 1
        assert "dropping counted process history" not in caplog.text
        clock.set(700)
        daemon._forget_paced(set())
        assert ATTEMPT not in daemon._counted_audits
    clock.set(702)
    daemon._forget_paced(set())
    drops = [message for message in caplog.messages if "dropping counted process history" in message]
    assert len(drops) == 1
    assert ATTEMPT in drops[0] and "pids=503 expired=505" in drops[0]
    assert counted_rows(daemon) == [{"pids": list(range(5000, 5500)), "pids_more": 5}]


@pytest.mark.parametrize("ending", ["success", "kill", "wall", "quarantine", "loss", "unlaunched",
                                    "terminal-worker", "prune", "busy-retry"])
def test_counted_history_at_attempt_end(daemon, monkeypatch, ending):
    clock = Clock(monkeypatch)
    pending_changes(daemon, clock)
    with_launch(daemon, monkeypatch)
    world = World(ATTEMPT, str(daemon.root)).install(monkeypatch)
    if ending == "prune":
        daemon._forget_paced({"still-live/a1"})
    elif ending == "busy-retry":
        with terminal_with_busy_writer(daemon):
            clock.set(3)
            daemon._forget_paced(set())
            assert counted_rows(daemon) == [{"pids": [4400]}]
        for t in (4, 5):
            clock.set(t)
            daemon._forget_paced(set())
    elif ending == "terminal-worker":
        daemon.store.update_attempt(ATTEMPT, state="succeeded")
        daemon._process_attempt(ATTEMPT)
    elif ending == "loss":
        daemon._lost(attempt(daemon), census=EMPTY)
        assert attempt(daemon)["state"] == "lost"
    elif ending == "quarantine":
        daemon._quarantine(attempt(daemon), EMPTY, "test ending")
        assert attempt(daemon)["state"] == "quarantined"
        kinds = [row["kind"] for row in daemon.store.list_events(JOB)
                 if row["kind"] in (COUNTED, "attempt.quarantined")]
        assert kinds == [COUNTED, COUNTED, "attempt.quarantined"]
    elif ending == "unlaunched":
        daemon.store.update_attempt(ATTEMPT, state="starting")
        daemon._unlaunched(attempt(daemon), "starting-no-receipt", census=EMPTY)
        assert attempt(daemon)["state"] == "failed"
    elif ending == "success":
        publish_receipt(daemon)
        daemon._process_attempt(ATTEMPT)
        assert len(counted_rows(daemon)) == 2
        daemon._finalize(attempt(daemon))
        assert attempt(daemon)["state"] == "succeeded"
    else:
        world.add(4242, 1, start=STARTED)
        world.add(4402, 1, hidden=True, start=STARTED)
        if ending == "wall":
            with monkeypatch.context() as patch:
                patch.setattr(daemon, "_running_s", lambda job_id: 100)
                assert daemon._enforce_wall(attempt(daemon), {**daemon._job(JOB), "max_wall_s": 99})
        else:
            assert daemon._request_cancel(JOB, {"by": "client", "reason": "test"})
        daemon._kill_attempt(attempt(daemon))
        assert world.signalled() == {4242, 4402}
        daemon._finalize(attempt(daemon))
        assert attempt(daemon)["state"] == "interrupted"
        assert attempt(daemon)["killed_by"] == ("max_wall_s" if ending == "wall" else "operator")
    assert ATTEMPT not in daemon._counted_audits
    assert counted_rows(daemon) == [{"pids": [4400]}, {"pids": [4401, 4402], "expired_pids": [4400]}]


def restarted(core, store):
    fresh = object.__new__(daemon_module.Daemon)
    fresh.store, fresh.root, fresh.log = store, core.root, core.log
    fresh._boundary, fresh._notify, fresh._publish = core._boundary, core._notify, core._publish
    fresh.term_grace_s = fresh.kill_settle_s = 0
    fresh.stopping = SimpleNamespace(wait=lambda timeout: False)
    return fresh


def test_counted_restart_writes_first_change_immediately(daemon, monkeypatch):
    clock = Clock(monkeypatch)
    pending_changes(daemon, clock)
    fresh = restarted(daemon, daemon.store)
    clock.set(3)
    fresh._record_owned(attempt(fresh), table(escaped=(4401, 4402, 4403)))
    assert counted_rows(fresh) == [{"pids": [4400]}, {"pids": [4403]}]


@contextmanager
def frozen_store(daemon, tmp_path):
    store = Store(tmp_path / "frozen.sqlite3")
    try:
        daemon.store.connection.backup(store.connection)
        yield SimpleNamespace(store=store)
    finally:
        store.close()


def test_restart_kill_finds_every_hidden_orphan(daemon, monkeypatch, tmp_path):
    """Only persisted inspection seeds can find these processes after restart."""
    rng = random.Random(217)
    clock = Clock(monkeypatch)
    pids = rng.sample(range(100000, 200000), 15)
    world = World(ATTEMPT, str(daemon.root))
    world.add(4242, 1, start=STARTED)
    world.add(4243, 4242, 4242, start=STARTED)
    with frozen_store(daemon, tmp_path) as reference:
        for step, pid in enumerate(pids):
            clock.set(step * 3)
            child = world.add(pid, rng.choice([4243, *pids[:step]]), hidden=True)
            snapshot = world.snapshot()
            _record_owned_before_pacing(reference, attempt(reference), snapshot)
            daemon._record_owned(attempt(daemon), snapshot)
            child.ppid = 1
        assert counted_rows(daemon) == [{"pids": [pids[0]]}]
        world.procs[4242].alive = world.procs[4243].alive = False
        world.add(200001, 1, hidden=True)  # unrelated and must survive

        def kill_after_restart(store):
            core = restarted(daemon, store)
            core.root = store.path.parent
            daemon_module.attempt_dir(core.root, JOB, 1).mkdir(parents=True, exist_ok=True)
            host = copy.deepcopy(world).install(monkeypatch)
            core._kill_attempt(attempt(core))
            record = store.one("SELECT data_json FROM events WHERE kind='attempt.containment'")
            return set(json.loads(record["data_json"])["census"]["live_pids"]), host.signalled()

        expected = kill_after_restart(reference.store)
        assert expected == (set(pids), set(pids))
        assert kill_after_restart(daemon.store) == expected


def inspection_sequence(rng):
    """Churn on fresh tables, sometimes replaying the very same table.

    The frozen writer predates liveness pacing. Give each fresh table a
    new escape so both writers must store the same liveness observation.
    """
    now = 0
    previous = None
    for step in range(rng.randint(8, 14)):
        now += rng.choice([0.25, 1, 20, 59, 60, 61, 130])
        if previous is not None and rng.random() < .25:
            yield now, previous
            continue
        snapshot = table(extra_owned=rng.choice([True, False]), escaped=(5000 + step,))
        for pid in range(4500, 4506):
            if rng.random() < .6:
                snapshot.rows[pid] = (rng.choice([1, 4243]), pid, rng.choice(["S", "S", "Z"]),
                                      rng.choice([STARTED, birth(1), ""]))
        yield now, snapshot
        previous = snapshot


def test_random_inspection_history_matches_frozen_writer(daemon, monkeypatch, tmp_path):
    rng = random.Random(20261217)
    clock = Clock(monkeypatch)
    with frozen_store(daemon, tmp_path) as reference:
        for core in (daemon, reference):
            core.store.connection.execute("PRAGMA synchronous=OFF")
        for sequence in range(500):
            # Keep the databases small and start both writers from the same attempt.
            for core in (daemon, reference):
                core.store.connection.execute("DELETE FROM events")
                core.store.update_attempt(ATTEMPT, evidence_json="{}")
            paced = restarted(daemon, daemon.store)
            last = None
            count = 0
            for now, snapshot in inspection_sequence(rng):
                clock.set(now)
                generation = paced.store.generation
                before = reference.store.generation
                _record_owned_before_pacing(reference, attempt(reference), snapshot)
                paced._record_owned(attempt(paced), snapshot)
                assert attempt(paced)["evidence_json"] == attempt(reference)["evidence_json"], sequence
                assert paced.store.generation - generation == reference.store.generation - before
                rows = counted_rows(paced)
                if len(rows) != count:
                    assert len(rows) == count + 1
                    assert last is None or now - last >= 60
                    count, last = len(rows), now
            paced._flush_counted(ATTEMPT)
            for key in ("pids", "expired_pids"):
                def ids(core):
                    return sorted(pid for row in counted_rows(core) for pid in row.get(key, []))
                assert ids(paced) == ids(reference), (sequence, key)


# Frozen pre-change implementation: the differential fixture checks event count,
# order and payload against the prior ownership/absence flow.
def _record_owned_before_pacing(self, a: dict, table: procs.ProcessTable) -> None:
    """C-5.6, C-5.12: remember liveness, group ownership and walk evidence.

    A matching guardian birth confirms liveness even after it leaves the
    recorded group. Only group members observed while it still leads that
    group gain ownership. Other live walk members are counted evidence, so
    self-exit or a turn interrupt cannot erase a hidden-marker runner before
    finalization's first census.
    """
    guardian = a["guardian_pid"]
    if not table.is_process(guardian, a["boot_id"], a["proc_start"], legacy=True):
        return
    evidence = json.loads(a["evidence_json"] or "{}")
    members = ({pid: table.identity(pid) for pid in table.group(a["pgid"])}
               if table.rows[guardian][1] == a["pgid"] else {})
    owned = dict(evidence.get("owned_identities", {}))
    fresh_owned = {str(pid): dataclasses.asdict(ident) for pid, ident in members.items()
                   if ident and owned.get(str(pid)) != dataclasses.asdict(ident)}
    owned.update(fresh_owned)
    roots = {guardian}
    for kept in (owned, evidence.get("responsible_identities", {}), evidence.get("counted_identities", {})):
        for pid_text, known in kept.items():
            pid = int(pid_text)
            row = table.rows.get(pid)
            if ((not table.live(pid) and (row is None or row[3] == known.get("proc_start")))
                    or table.is_process(pid, known.get("boot_id"), known.get("proc_start"), legacy=True)):
                roots.add(pid)
    counted = {}
    for pid in table.descendants(roots) - members.keys() - {guardian}:
        ident = table.identity(pid)
        if ident is None:
            continue
        value = dataclasses.asdict(ident)
        if all(kept.get(str(pid)) != value for kept in
               (owned, evidence.get("responsible_identities", {}), evidence.get("counted_identities", {}))):
            counted[str(pid)] = value
    # Two distinct shared tables must prove absence/reuse. An unreadable
    # birth is no such proof. Persist the first miss beside its birth so
    # a restart cannot turn repeated short inspections into growing memory.
    # Only table deduplication is in memory; a restart reads a new table.
    history = getattr(self, '_counted_tables', None)
    if history is None:
        history = self._counted_tables = {}
    previous = evidence.get('counted_absent', {})
    previous_table = history.get(a['attempt_id'])
    # D-WALL1 needs a durable liveness bound for every fresh observation.
    # Retrying the same shared table must neither move that bound nor age
    # a counted identity twice, even if the clock has advanced meanwhile.
    observed = daemon_module.utcnow_ms() if previous_table is not table else None
    wrote = False
    absent = {}
    expired = {}
    aging = False
    if previous_table is not table:
        for pid_text, known in evidence.get('counted_identities', {}).items():
            pid = int(pid_text)
            row = table.rows.get(pid)
            if (not table.live(pid) or (row[3] and not table.is_process(
                    pid, known.get('boot_id'), known.get('proc_start'), legacy=True))):
                absent[pid_text] = known
                if previous.get(pid_text) == known:
                    expired[pid_text] = known
        absent = {pid: value for pid, value in absent.items() if pid not in expired}
        aging = absent != previous
    for key, kind, found in (("owned_identities", "attempt.processes_recorded", fresh_owned),
                              ("counted_identities", "attempt.counted_recorded", counted)):
        dropping = expired if key == 'counted_identities' else {}
        age_changed = key == 'counted_identities' and aging
        if not found and not dropping and not age_changed:
            continue
        with self.store.transaction(kind, job_id=a["job_id"], attempt_id=a["attempt_id"],
                                    data={"pids": sorted(map(int, found)),
                                          **({'expired_pids': sorted(map(int, dropping))} if dropping else {})}) as tx:
            actual = self.store.get_attempt(a["attempt_id"]) or a
            current = json.loads(actual.get("evidence_json") or "{}")
            # The deciding census already copied its seeds before asking
            # the OS. Never mutate that snapshot, or drop a newer birth.
            current[key] = {pid: value for pid, value in current.get(key, {}).items()
                            if dropping.get(pid) != value}
            current[key].update(found)
            if observed is not None:
                current['last_observed_alive_at'] = observed
            if key == 'counted_identities' and previous_table is not table:
                current['counted_absent'] = {pid: value for pid, value in absent.items()
                                            if current[key].get(pid) == value and pid not in found}
                if not current['counted_absent']:
                    current.pop('counted_absent')
            a["evidence_json"] = json.dumps(current)
            tx.execute("UPDATE attempts SET evidence_json=? WHERE attempt_id=?",
                       (a["evidence_json"], a["attempt_id"]))
        wrote = True
    if not wrote and observed is not None and evidence.get('last_observed_alive_at') != observed:
        with self.store.transaction('attempt.observed_alive', job_id=a['job_id'],
                                    attempt_id=a['attempt_id']) as tx:
            actual = self.store.get_attempt(a['attempt_id']) or a
            current = json.loads(actual.get('evidence_json') or '{}')
            current['last_observed_alive_at'] = observed
            a['evidence_json'] = json.dumps(current)
            tx.execute('UPDATE attempts SET evidence_json=? WHERE attempt_id=?',
                       (a['evidence_json'], a['attempt_id']))
    # A failed write must repeat this observation, rather than publishing
    # a table whose first-miss state never reached the store.
    history[a['attempt_id']] = table
