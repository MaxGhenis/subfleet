"""D-COUNTED-WRITES1 coverage of one-sided batches and history storage."""

import json
import sqlite3
from contextlib import closing

from subfleet import store
from tests.unit.test_daemon_settle import ATTEMPT, attempt, daemon  # noqa: F401
from tests.unit.test_liveness_write_pacing import (
    COUNTED, Clock, _record_owned_before_pacing, counted_rows, pending_changes, restarted, table,
)


def test_counted_overflow_survives_a_drop_only_inspection(daemon, monkeypatch):
    clock = Clock(monkeypatch)
    daemon._record_owned(attempt(daemon), table())
    for second in (1, 2):
        clock.set(second)
        # First add 501, then expire 4400 without any further additions.
        daemon._record_owned(attempt(daemon), table(escaped=range(5000, 5501)))
    daemon._flush_counted(ATTEMPT)
    assert counted_rows(daemon)[1:] == [
        {"pids": list(range(5000, 5500)), "pids_more": 1, "expired_pids": [4400]},
    ]


def test_counted_drop_only_overflow_at_the_boundary(daemon, monkeypatch):
    clock = Clock(monkeypatch)
    daemon._record_owned(attempt(daemon), table(escaped=range(5000, 5501)))
    for second in (1, 60):
        clock.set(second)
        daemon._record_owned(attempt(daemon), table(escaped=()))
    assert counted_rows(daemon)[1:] == [
        {"pids": [], "expired_pids": list(range(5000, 5500)), "expired_more": 1},
    ]


def test_due_counted_history_drains_with_new_owned_processes(daemon, monkeypatch):
    clock = Clock(monkeypatch)
    pending_changes(daemon, clock)
    clock.set(60)
    daemon._record_owned(attempt(daemon), table(extra_owned=True, escaped=(4401, 4402)))
    assert "4250" in json.loads(attempt(daemon)["evidence_json"])["owned_identities"]
    assert counted_rows(daemon)[1:] == [{"pids": [4401, 4402], "expired_pids": [4400]}]


def _hour(daemon, clock, monkeypatch, period, paced):
    """Replay one hour of fresh inspections, with a one-second child every period."""
    with closing(sqlite3.connect(":memory:", isolation_level=None)) as db, monkeypatch.context() as patch:
        db.row_factory = sqlite3.Row
        daemon.store.connection.backup(db)
        patch.setattr(daemon.store, "connection", db)
        patch.setattr(store, "utc_now", lambda: clock.stamp()[:19] + "Z")
        core = restarted(daemon, daemon.store)
        row = attempt(core)
        for second in range(3600):
            clock.set(second)
            snapshot = table(escaped=(10000 + second,) if second % period == 0 else ())
            if paced:
                core._record_owned(row, snapshot)
            else:
                _record_owned_before_pacing(core, row, snapshot)
        if paced:
            clock.set(3600)
            core._forget_observations(ATTEMPT)
        return db.execute("SELECT ts, data_json FROM events WHERE kind=? ORDER BY event_id",
                          (COUNTED,)).fetchall()


def _history_size(daemon, rows):
    """Replay only counted events on a fresh copy of the real schema and indexes."""
    with closing(sqlite3.connect(":memory:")) as db:
        daemon.store.connection.backup(db)
        page_size = db.execute("PRAGMA page_size").fetchone()[0]
        initial = db.execute("PRAGMA page_count").fetchone()[0]
        db.executemany("INSERT INTO events(ts,kind,job_id,attempt_id,data_json) VALUES (?,?,?,?,?)",
                       sorted(rows))
        db.commit()
        peak = db.execute("PRAGMA page_count").fetchone()[0]
        return (peak - initial) * page_size, peak, page_size


def test_counted_history_one_hour_storage(daemon, monkeypatch):
    """Compare identical mixed workloads. Only the counted history is measured."""
    clock = Clock(monkeypatch)
    sizes = []
    for paced in (False, True):
        rows = []
        # Attempts within a cohort have identical churn. Run each trace once,
        # then interleave copies with distinct job and attempt IDs for SQLite.
        for period, count in ((1, 4), (5, 8), (60, 14)):
            trace = _hour(daemon, clock, monkeypatch, period, paced)
            assert len(trace) == (61 if paced else min(3600, 3 * (3600 // period)))
            for key, stop in (("pids", 3600), ("expired_pids", 3598)):
                ids = [pid for _, data in trace for pid in json.loads(data).get(key, [])]
                assert ids == list(range(10000, 10000 + stop, period))
            for index in range(count):
                job = f"20991231-235959-synthetic-counted-{period:02}-{index:02}"
                rows.extend((ts, COUNTED, job, job + "/a1", data) for ts, data in trace)
        growth, pages, page_size = _history_size(daemon, rows)
        sizes.append(growth)
        print(f"paced={paced} rows={len(rows)} growth={growth} bytes "
              f"GB/day={growth * 24 / 1e9:.6f} SQLite peak={pages} pages of {page_size} bytes")
    assert sizes[1] < sizes[0] / 5
