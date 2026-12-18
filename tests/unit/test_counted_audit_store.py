"""C-5.12: counted history borrows the shared writer for a nonblocking flush."""

import sqlite3
import threading
import time
from contextlib import closing, contextmanager

import pytest

from subfleet import store
from subfleet.daemon import _CountedAudit
from tests.unit.test_daemon_settle import ATTEMPT, JOB, attempt, daemon  # noqa: F401
from tests.unit.test_liveness_write_pacing import COUNTED, Clock, counted_rows, pending_changes, table
from tests.unit.test_store_incremental_vacuum import open_store


@contextmanager
def interrupt_statement(db, sql, *, callback=1):
    """Interrupt one progress callback of the selected statement.

    SQLite applies busy_timeout at prepare time. Trace identifies the execution
    to interrupt, leaving any retry untouched.
    """
    armed = interrupted = False
    calls = 0

    def trace(statement):
        nonlocal armed
        armed = statement == sql

    def progress():
        nonlocal interrupted, calls
        if armed:
            calls += 1
        if armed and calls == callback:
            interrupted = True
            return 1
        return 0

    db.set_trace_callback(trace)
    db.set_progress_handler(progress, 1)
    try:
        yield
    finally:
        db.set_progress_handler(None, 0)
        db.set_trace_callback(None)
    assert interrupted, sql


def interrupt_flush(daemon, sql, *, callback=1):
    with interrupt_statement(daemon.store.connection, sql, callback=callback):
        daemon._flush_counted(ATTEMPT)


def test_interrupted_restore_does_not_repeat_a_committed_flush(daemon):
    daemon._counted_audits = {ATTEMPT: _CountedAudit(JOB, pids=(151,))}
    generation = daemon.store.generation
    interrupt_flush(daemon, "PRAGMA busy_timeout=5000")
    assert counted_rows(daemon) == [{"pids": [151]}]
    assert daemon.store.connection.execute("PRAGMA busy_timeout").fetchone()[0] == 5000
    daemon._flush_counted(ATTEMPT)
    assert counted_rows(daemon) == [{"pids": [151]}]
    assert daemon.store.generation == generation + 1


def test_interrupted_zero_restores_timeout_before_retry(daemon):
    daemon._counted_audits = {ATTEMPT: _CountedAudit(JOB, pids=(151,))}
    interrupt_flush(daemon, "PRAGMA busy_timeout=0")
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
    interrupt_flush(daemon, "PRAGMA busy_timeout=5000")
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


@pytest.mark.parametrize("timeout", [0, 1234])
def test_counted_event_returns_insert_id_and_preserves_custom_timeout(daemon, timeout):
    db = daemon.store.connection
    db.execute(f"PRAGMA busy_timeout={timeout}")
    event_id = daemon.store.add_event(COUNTED, job_id=JOB, attempt_id=ATTEMPT, data={"pids": [151]})
    assert db.execute("PRAGMA busy_timeout").fetchone()[0] == timeout
    events = [row for row in daemon.store.list_events(JOB) if row["kind"] == COUNTED]
    assert [row["event_id"] for row in events] == [event_id]


@pytest.mark.parametrize("timeout", [5000, 1234])
@pytest.mark.parametrize("ignored", [1, 2])
def test_unconfirmed_restore_retries_once_then_closes_writer(daemon, monkeypatch, caplog, ignored, timeout):
    """A silently ignored PRAGMA requires a readback, even when execute succeeds."""
    daemon._counted_audits = {ATTEMPT: _CountedAudit(JOB, pids=(151,))}
    restores = 0

    def authorize(action, name, value, database, source):
        nonlocal restores
        if action == sqlite3.SQLITE_PRAGMA and name == "busy_timeout" and value == str(timeout):
            restores += 1
            if restores <= ignored:
                return sqlite3.SQLITE_IGNORE
        return sqlite3.SQLITE_OK

    # Prepare each PRAGMA anew so the authorizer sees the retry.
    with closing(sqlite3.connect(daemon.store.path, isolation_level=None, cached_statements=0)) as db:
        db.execute(f"PRAGMA busy_timeout={timeout}")
        db.set_authorizer(authorize)
        with monkeypatch.context() as patch:
            patch.setattr(daemon.store, "connection", db)
            daemon._flush_counted(ATTEMPT)
            assert restores == 2
            if ignored == 1:
                assert db.execute("PRAGMA busy_timeout").fetchone()[0] == timeout
            else:
                assert f"could not verify busy_timeout={timeout}" in caplog.text
                with pytest.raises(sqlite3.ProgrammingError, match="closed"):
                    db.execute("SELECT 1")
    daemon._flush_counted(ATTEMPT)
    assert counted_rows(daemon) == [{"pids": [151]}]


@pytest.mark.parametrize("ending", [False, True])
def test_completed_claim_does_not_consume_a_replacement_batch(daemon, monkeypatch, ending):
    daemon._counted_audits = {ATTEMPT: _CountedAudit(JOB, pids=(151,))}
    replacement = _CountedAudit(JOB, pids=(152,))
    add_event = daemon.store.add_event

    def replace_after_commit(*args, **kwargs):
        event = add_event(*args, **kwargs)
        daemon._counted_audits[ATTEMPT] = replacement
        return event

    with monkeypatch.context() as patch:
        patch.setattr(daemon.store, "add_event", replace_after_commit)
        daemon._flush_counted(ATTEMPT, ending=ending)
    assert daemon._counted_audits[ATTEMPT] is replacement
    daemon._flush_counted(ATTEMPT)
    assert counted_rows(daemon) == [{"pids": [151]}, {"pids": [152]}]


@pytest.mark.parametrize("timeout", [5000, 1234])
@pytest.mark.parametrize("ignored", [1, 2])
def test_ignored_zero_never_attempts_a_blocking_transaction(daemon, monkeypatch, timeout, ignored):
    daemon._counted_audits = {ATTEMPT: _CountedAudit(JOB, pids=(151,))}
    statements = []
    settings = 0

    def authorize(action, name, value, database, source):
        nonlocal settings
        if action == sqlite3.SQLITE_PRAGMA and name == "busy_timeout" and value == "0":
            settings += 1
            if settings <= ignored:
                return sqlite3.SQLITE_IGNORE
        return sqlite3.SQLITE_OK

    with closing(sqlite3.connect(daemon.store.path, isolation_level=None, cached_statements=0)) as db:
        db.execute(f"PRAGMA busy_timeout={timeout}")
        db.set_authorizer(authorize)
        db.set_trace_callback(statements.append)
        with monkeypatch.context() as patch:
            patch.setattr(daemon.store, "connection", db)
            daemon._flush_counted(ATTEMPT)
        assert settings == 2
        assert statements.count("BEGIN IMMEDIATE") == (1 if ignored == 1 else 0)
        assert db.execute("PRAGMA busy_timeout").fetchone()[0] == timeout
    assert counted_rows(daemon) == ([{"pids": [151]}] if ignored == 1 else [])
    daemon._flush_counted(ATTEMPT)
    assert counted_rows(daemon) == [{"pids": [151]}]


@pytest.mark.parametrize("timeout", [5000, 0])
def test_interrupted_counted_pragma_then_vacuum(daemon, tmp_path, monkeypatch, timeout):
    # Keep a real incremental database and its statement cache across both calls.
    monkeypatch.setattr(store, "INCREMENTAL_VACUUM_THRESHOLD", 0)
    monkeypatch.setattr(store, "INCREMENTAL_VACUUM_BUDGET_S", 10)
    with open_store(tmp_path) as writer, monkeypatch.context() as patch:
        patch.setattr(daemon, "store", writer)
        db = writer.connection
        db.execute("CREATE TABLE free_me AS SELECT zeroblob(32768)")
        db.execute("DROP TABLE free_me")
        daemon._counted_audits = {ATTEMPT: _CountedAudit(JOB, pids=(151,))}
        at_begin = []

        def trace(sql):
            if sql == "BEGIN IMMEDIATE":
                at_begin.append(db.execute("PRAGMA busy_timeout").fetchone()[0])

        interrupt_flush(daemon, f"PRAGMA busy_timeout={timeout}")
        db.set_trace_callback(trace)
        try:
            assert writer.incremental_vacuum() > 0
        finally:
            db.set_trace_callback(None)
        assert db.execute("PRAGMA busy_timeout").fetchone()[0] == 5000
        assert at_begin == [0]


@pytest.mark.parametrize("callback", [1, 3], ids=["before-commit", "after-commit"])
def test_interrupted_counted_commit_is_resolved_once(daemon, tmp_path, monkeypatch, callback):
    with store.Store(tmp_path / "commit.sqlite3") as writer, monkeypatch.context() as patch:
        patch.setattr(daemon, "store", writer)
        daemon._counted_audits = {ATTEMPT: _CountedAudit(JOB, pids=(151,))}
        interrupt_flush(daemon, "COMMIT", callback=callback)
        expected = [{"pids": [151]}]
        assert counted_rows(daemon) == (expected if callback == 3 else [])
        daemon._flush_counted(ATTEMPT)
        assert counted_rows(daemon) == expected
        assert writer.generation == 1


def test_paced_inspection_recognizes_an_interrupted_committed_audit(daemon, monkeypatch):
    clock = Clock(monkeypatch)
    pending_changes(daemon, clock)
    clock.set(60)
    generation = daemon.store.generation
    with interrupt_statement(daemon.store.connection, "COMMIT", callback=3):
        daemon._record_owned(attempt(daemon), table(escaped=(4401, 4402, 4403)))
    daemon._flush_counted(ATTEMPT)
    assert counted_rows(daemon)[1:] == [{"pids": [4401, 4402, 4403], "expired_pids": [4400]}]
    assert daemon.store.generation == generation + 1
