"""C-5.12: counted history borrows the shared writer for a nonblocking flush."""

import sqlite3
import threading
import time
from contextlib import closing

import pytest

from subfleet.daemon import _CountedAudit
from tests.unit.test_daemon_settle import ATTEMPT, JOB, daemon  # noqa: F401
from tests.unit.test_liveness_write_pacing import COUNTED, counted_rows


def interrupt_pragma(daemon, sql):
    """Interrupt just the first execution of this PRAGMA, after SQLite prepares it.

    SQLite applies busy_timeout at prepare time. Trace identifies the execution
    whose next progress callback should fail, leaving any retry untouched.
    """
    db = daemon.store.connection
    armed = interrupted = False

    def trace(statement):
        nonlocal armed
        armed = statement == sql

    def progress():
        nonlocal interrupted
        if armed and not interrupted:
            interrupted = True
            return 1
        return 0

    db.set_trace_callback(trace)
    db.set_progress_handler(progress, 1)
    try:
        daemon._flush_counted(ATTEMPT)
    finally:
        db.set_progress_handler(None, 0)
        db.set_trace_callback(None)
    assert interrupted, sql


def test_interrupted_restore_does_not_repeat_a_committed_flush(daemon):
    daemon._counted_audits = {ATTEMPT: _CountedAudit(JOB, pids=(151,))}
    generation = daemon.store.generation
    interrupt_pragma(daemon, "PRAGMA busy_timeout=5000")
    assert counted_rows(daemon) == [{"pids": [151]}]
    assert daemon.store.connection.execute("PRAGMA busy_timeout").fetchone()[0] == 5000
    daemon._flush_counted(ATTEMPT)
    assert counted_rows(daemon) == [{"pids": [151]}]
    assert daemon.store.generation == generation + 1


def test_interrupted_zero_restores_timeout_before_retry(daemon):
    daemon._counted_audits = {ATTEMPT: _CountedAudit(JOB, pids=(151,))}
    interrupt_pragma(daemon, "PRAGMA busy_timeout=0")
    assert counted_rows(daemon) == []
    db = daemon.store.connection
    assert db.execute("PRAGMA busy_timeout").fetchone()[0] == 5000
    daemon._flush_counted(ATTEMPT)
    assert counted_rows(daemon) == [{"pids": [151]}]
    assert db.execute("PRAGMA busy_timeout").fetchone()[0] == 5000


def test_interrupted_restore_then_next_flush_keeps_the_writer(daemon):
    # The next run of an interrupted PRAGMA's cached text can skip the setting.
    # The restore after the next flush must still verify 5000 and keep the writer.
    daemon._counted_audits = {ATTEMPT: _CountedAudit(JOB, pids=(151,))}
    interrupt_pragma(daemon, "PRAGMA busy_timeout=5000")
    db = daemon.store.connection
    assert db.execute("PRAGMA busy_timeout").fetchone()[0] == 5000
    daemon._counted_audits[ATTEMPT] = _CountedAudit(JOB, pids=(152,))
    daemon._flush_counted(ATTEMPT)
    assert counted_rows(daemon) == [{"pids": [151]}, {"pids": [152]}]
    assert db.execute("PRAGMA busy_timeout").fetchone()[0] == 5000


def test_counted_flush_never_queues_for_the_writer(daemon):
    daemon._counted_audits = {ATTEMPT: _CountedAudit(JOB, pids=(151,))}
    held, release = threading.Event(), threading.Event()

    def hold_writer():
        with daemon.store._lock:
            held.set()
            release.wait(5)  # Bound even a regression to blocking acquire.

    holder = threading.Thread(target=hold_writer)
    holder.start()
    try:
        assert held.wait(5)
        started = time.monotonic()
        daemon._flush_counted(ATTEMPT)
        assert time.monotonic() - started < 1
    finally:
        release.set()
        holder.join()
    assert counted_rows(daemon) == []
    daemon._flush_counted(ATTEMPT)
    assert counted_rows(daemon) == [{"pids": [151]}]


def test_counted_event_returns_insert_id_and_preserves_custom_timeout(daemon):
    db = daemon.store.connection
    db.execute("PRAGMA busy_timeout=1234")
    event_id = daemon.store.add_event(COUNTED, job_id=JOB, attempt_id=ATTEMPT, data={"pids": [151]})
    assert db.execute("PRAGMA busy_timeout").fetchone()[0] == 1234
    events = [row for row in daemon.store.list_events(JOB) if row["kind"] == COUNTED]
    assert [row["event_id"] for row in events] == [event_id]


@pytest.mark.parametrize("ignored", [1, 2])
def test_unconfirmed_restore_retries_once_then_closes_writer(daemon, monkeypatch, caplog, ignored):
    """A silently ignored PRAGMA requires a readback, even when execute succeeds."""
    daemon._counted_audits = {ATTEMPT: _CountedAudit(JOB, pids=(151,))}
    restores = 0

    def authorize(action, name, value, database, source):
        nonlocal restores
        if action == sqlite3.SQLITE_PRAGMA and name == "busy_timeout" and value == "5000":
            restores += 1
            if restores <= ignored:
                return sqlite3.SQLITE_IGNORE
        return sqlite3.SQLITE_OK

    # Prepare each PRAGMA anew so the authorizer sees the retry.
    with closing(sqlite3.connect(daemon.store.path, isolation_level=None, cached_statements=0)) as db:
        db.set_authorizer(authorize)
        with monkeypatch.context() as patch:
            patch.setattr(daemon.store, "connection", db)
            daemon._flush_counted(ATTEMPT)
            assert restores == 2
            if ignored == 1:
                assert db.execute("PRAGMA busy_timeout").fetchone()[0] == 5000
            else:
                assert "could not verify busy_timeout=5000" in caplog.text
                with pytest.raises(sqlite3.ProgrammingError, match="closed"):
                    db.execute("SELECT 1")
    daemon._flush_counted(ATTEMPT)
    assert counted_rows(daemon) == [{"pids": [151]}]


def test_completed_claim_does_not_consume_a_replacement_batch(daemon, monkeypatch):
    daemon._counted_audits = {ATTEMPT: _CountedAudit(JOB, pids=(151,))}
    replacement = _CountedAudit(JOB, pids=(152,))
    add_event = daemon.store.add_event

    def replace_after_commit(*args, **kwargs):
        event = add_event(*args, **kwargs)
        daemon._counted_audits[ATTEMPT] = replacement
        return event

    with monkeypatch.context() as patch:
        patch.setattr(daemon.store, "add_event", replace_after_commit)
        daemon._flush_counted(ATTEMPT)
    assert daemon._counted_audits[ATTEMPT] is replacement
    daemon._flush_counted(ATTEMPT)
    assert counted_rows(daemon) == [{"pids": [151]}, {"pids": [152]}]


def test_ignored_zero_never_attempts_a_blocking_transaction(daemon, monkeypatch):
    daemon._counted_audits = {ATTEMPT: _CountedAudit(JOB, pids=(151,))}
    statements = []

    def authorize(action, name, value, database, source):
        if action == sqlite3.SQLITE_PRAGMA and name == "busy_timeout" and value == "0":
            return sqlite3.SQLITE_IGNORE
        return sqlite3.SQLITE_OK

    with closing(sqlite3.connect(daemon.store.path, isolation_level=None, cached_statements=0)) as db:
        db.set_authorizer(authorize)
        db.set_trace_callback(statements.append)
        with monkeypatch.context() as patch:
            patch.setattr(daemon.store, "connection", db)
            daemon._flush_counted(ATTEMPT)
        assert "BEGIN IMMEDIATE" not in statements
        assert db.execute("PRAGMA busy_timeout").fetchone()[0] == 5000
    assert counted_rows(daemon) == []
    daemon._flush_counted(ATTEMPT)
    assert counted_rows(daemon) == [{"pids": [151]}]
