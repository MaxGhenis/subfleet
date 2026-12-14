"""C-5.7, C-5.10, C-16.3: an operator's quarantine resolution survives a daemon stop.

`kill --confirm-dead|--force-release` used to schedule its resolution only as a
future on the in-memory worker pool and answer "resolution requested". A stop
before a worker took it cancelled the future (`pool.shutdown(cancel_futures=True)`),
logged `worker resolve:<job> failed: CancelledError`, and nothing offered it again:
the operator had been told it was requested, and it never happened (2026-09-27,
the review of the C-16.8 drain order). Now the request is an event committed
before the answer, the control loop performs it, and each daemon start resumes
the requests an earlier one answered and never performed.

Most tests here are in-process (no provider, stubbed process inspection); the
last one runs the real daemon and kills it at the moment its worker would start.
"""

from __future__ import annotations

from concurrent.futures import Future, ThreadPoolExecutor
import json
import os
import signal
import threading
import time
import uuid

import pytest

from subfleet import protocol, resolutions
from subfleet.daemon import Daemon
from subfleet.offline import Offline
from subfleet.procs import Containment
from tests.fake.test_state_contract import reserve, state_daemon  # noqa: F401 - the fixture

SURVIVOR = Containment(marker_pids=frozenset({42099}))
EMPTY = Containment()


class Inline:
    """A worker pool that runs the work in the caller, so no test waits on a thread or a clock."""

    def __init__(self, real):
        self.real = real

    def submit(self, fn, *args):
        future = Future()
        try:
            future.set_result(fn(*args))
        except Exception as exc:  # noqa: BLE001 - the future carries it, as a pool's would
            future.set_exception(exc)
        return future

    def shutdown(self, **options):
        self.real.shutdown(**options)


@pytest.fixture
def census(monkeypatch):
    """What C-5.5 finds for every attempt; `raises` makes the census itself fail."""
    state = {"now": SURVIVOR, "raises": False, "calls": 0, "during": None}

    def contain(self, attempt):
        state["calls"] += 1
        if state["during"] is not None:
            during, state["during"] = state["during"], None
            during()
        if state["raises"]:
            raise OSError("ps failed")
        return state["now"]
    monkeypatch.setattr(Daemon, "_contain", contain)
    return state


def quarantined(daemon, harness) -> tuple[str, dict]:
    job_id, attempt, _ = reserve(daemon, harness, out_path=str(harness.root / f"export-{uuid.uuid4().hex}.md"))
    daemon._quarantine(attempt, SURVIVOR, "escaped fixture")
    return job_id, daemon.store.get_attempt(attempt["attempt_id"])


def kill(daemon, job_id, *, force=False, note=None) -> dict:
    return daemon.dispatch("kill", {"job_id": job_id, "confirm_dead": not force,
                                    "force_release": force, "operator_note": note})


def one_pass(daemon) -> None:
    """What one control-loop tick does for resolutions, in the caller's thread."""
    for job_id in daemon._pending_resolutions():
        daemon._resolve_requested(job_id)


def offer(daemon) -> None:
    """One control-loop tick's offers, through `_schedule` (busy set and C-5.10 pacing)."""
    for job_id in daemon._pending_resolutions():
        daemon._schedule("resolve:" + job_id, daemon._resolve_requested, job_id, paced=True)


def events(daemon, job_id, *kinds) -> list[dict]:
    marks = ",".join("?" for _ in kinds)
    return [{**row, "data": json.loads(row["data_json"])} for row in daemon.store.query(
        f"SELECT * FROM events WHERE job_id=? AND kind IN ({marks}) ORDER BY event_id", (job_id, *kinds))]


def held(daemon, job_id, attempt_id) -> list[dict]:
    return daemon.store.query("SELECT * FROM leases WHERE holder IN (?,?)", (job_id, attempt_id))


def test_c5_7_a_resolution_is_recorded_before_it_is_answered(state_daemon, census):
    """C-5.7, C-16.4: the answer follows the committed request; a worker, never the handler, acts."""
    daemon, harness = state_daemon
    job_id, attempt = quarantined(daemon, harness)
    answer = kill(daemon, job_id, note="checked by hand")
    assert answer == {"job_id": job_id, "status": "resolution requested", "mode": "confirm-dead",
                      "requested_at": answer["requested_at"], "pending": 1}
    [request] = events(daemon, job_id, resolutions.REQUESTED)
    assert request["attempt_id"] == attempt["attempt_id"]
    assert request["data"] == {"mode": "confirm-dead", "operator_note": "checked by hand"}
    assert census["calls"] == 0                                  # no census in a request handler
    assert daemon.store.get_attempt(attempt["attempt_id"])["state"] == "quarantined"
    assert job_id in daemon._pending_resolutions()
    shown = daemon.dispatch("show", {"job_id": job_id})["resolution"]
    assert shown["attempt_id"] == attempt["attempt_id"] and shown["mode"] == "confirm-dead"
    assert [(r["mode"], r["operator_note"]) for r in shown["pending"]] == [("confirm-dead", "checked by hand")]
    assert shown["last"] is None
    # The same view read offline, as `runs show` does with the daemon down (C-17.5).
    assert Offline(harness.root).show_job(job_id)["resolution"] == shown


def test_c5_7_a_stop_between_the_request_and_its_worker_loses_nothing(state_daemon, census):
    """C-5.7 (2026-09-27): a resolution queued, not started, when the daemon stops is not lost.

    The pool's only thread is busy, so the resolution the control loop offers is
    queued when `close()` cancels the queue. Nothing is performed and nothing is
    logged as a failure; the next daemon on the same store performs it.
    """
    daemon, harness = state_daemon
    job_id, attempt = quarantined(daemon, harness)
    census["now"] = EMPTY                                          # the operator killed the survivor
    gate = threading.Event()
    daemon.workers = ThreadPoolExecutor(max_workers=1, thread_name_prefix="test-io")
    daemon.workers.submit(gate.wait, 30)
    assert kill(daemon, job_id, note="checked by hand")["status"] == "resolution requested"
    offer(daemon)                                                  # what the control loop does
    assert "resolve:" + job_id in daemon._busy                     # queued behind the blocker
    closer = threading.Thread(target=daemon.close)
    closer.start()
    deadline = time.monotonic() + 10
    while "resolve:" + job_id in daemon._busy and time.monotonic() < deadline:
        time.sleep(.01)                                            # cancelled by close()
    assert "resolve:" + job_id not in daemon._busy
    gate.set()
    closer.join(10)
    assert not closer.is_alive()
    assert census["calls"] == 0                                    # it never ran
    log = (harness.root / "daemon.log").read_text()
    assert "CancelledError" not in log and "resolve:" not in log   # a cancel is not a failure
    second = Daemon(harness.root)
    try:
        assert second.store.get_attempt(attempt["attempt_id"])["state"] == "quarantined"
        assert second._pending_resolutions() == [job_id]           # loaded from the store
        one_pass(second)
        assert second.store.get_attempt(attempt["attempt_id"])["state"] == "lost"
        assert held(second, job_id, attempt["attempt_id"]) == []
        [confirmed] = events(second, job_id, "quarantine.confirmed_dead")
        assert confirmed["data"]["operator_note"] == "checked by hand"
        [handled] = events(second, job_id, resolutions.HANDLED)
        assert handled["data"]["outcome"] == "released" and len(handled["data"]["requests"]) == 1
        assert second._pending_resolutions() == []
        second._log_handler.flush()
        assert "resuming 1 quarantine resolution(s)" in (harness.root / "daemon.log").read_text()
    finally:
        second.close()


def test_c5_7_a_performed_resolution_is_covered_and_shown(state_daemon, census):
    """C-5.7: a pass performs every pending request once; `show` says what came of it."""
    daemon, harness = state_daemon
    job_id, attempt = quarantined(daemon, harness)
    kill(daemon, job_id, note="first look")
    one_pass(daemon)                                               # survivors: still quarantined
    assert daemon.store.get_attempt(attempt["attempt_id"])["state"] == "quarantined"
    assert [e["kind"] for e in events(daemon, job_id, "quarantine.still_live", resolutions.HANDLED)] == [
        "quarantine.still_live", resolutions.HANDLED]
    shown = daemon.dispatch("show", {"job_id": job_id})["resolution"]
    assert shown["pending"] == [] and shown["last"]["outcome"] == "still quarantined"
    assert daemon._pending_resolutions() == []
    one_pass(daemon)                                               # nothing pending: no census
    assert census["calls"] == 1
    census["now"] = EMPTY
    kill(daemon, job_id, note="second look")
    one_pass(daemon)
    assert daemon.store.get_attempt(attempt["attempt_id"])["state"] == "lost"
    shown = daemon.dispatch("show", {"job_id": job_id})["resolution"]
    assert shown["pending"] == [] and shown["last"]["outcome"] == "released"
    assert Offline(harness.root).show_job(job_id)["resolution"] == shown
    assert kill(daemon, job_id)["status"] == "already finished"    # nothing left to resolve
    assert len(events(daemon, job_id, resolutions.REQUESTED)) == 2


def test_c5_7_a_force_release_asked_first_is_not_replaced(state_daemon, census):
    """C-5.7: pending requests merge; a --force-release is never downgraded by a later --confirm-dead."""
    daemon, harness = state_daemon
    job_id, attempt = quarantined(daemon, harness)
    first = kill(daemon, job_id, force=True, note="census cannot complete; accepted")
    assert first["mode"] == "force-release" and "detail" not in first
    second = kill(daemon, job_id, note="looked again")
    assert second["mode"] == "force-release" and second["pending"] == 2
    assert second["detail"] == resolutions.ABSORBED
    one_pass(daemon)
    assert daemon.store.get_attempt(attempt["attempt_id"])["state"] == "lost"
    [override] = events(daemon, job_id, "quarantine.force_release")
    assert override["data"]["override"] is True
    assert override["data"]["operator_note"] == "census cannot complete; accepted"
    [handled] = events(daemon, job_id, resolutions.HANDLED)
    assert [(r["mode"], r["operator_note"]) for r in handled["data"]["requests"]] == [
        ("force-release", "census cannot complete; accepted"), ("confirm-dead", "looked again")]


def test_c5_7_a_request_asked_while_a_resolution_runs_is_performed_next(state_daemon, census):
    """C-5.7: a handled event covers only the requests read before the census, never a later one."""
    daemon, harness = state_daemon
    job_id, attempt = quarantined(daemon, harness)
    kill(daemon, job_id, note="confirm")
    census["during"] = lambda: kill(daemon, job_id, force=True, note="override while it ran")
    one_pass(daemon)
    assert daemon.store.get_attempt(attempt["attempt_id"])["state"] == "quarantined"
    [handled] = events(daemon, job_id, resolutions.HANDLED)
    assert [r["operator_note"] for r in handled["data"]["requests"]] == ["confirm"]
    assert daemon._pending_resolutions() == [job_id]              # the one asked meanwhile
    one_pass(daemon)
    assert daemon.store.get_attempt(attempt["attempt_id"])["state"] == "lost"
    handled = events(daemon, job_id, resolutions.HANDLED)[-1]
    assert [r["operator_note"] for r in handled["data"]["requests"]] == ["override while it ran"]


def test_c5_7_c5_10_a_resolution_that_raises_stays_pending_and_is_paced(state_daemon, census):
    """C-5.7, C-5.10: a failure delays a request and never drops it; a new request is not held back."""
    daemon, harness = state_daemon
    daemon.workers = Inline(daemon.workers)
    job_id, attempt = quarantined(daemon, harness)
    census["raises"] = True
    kill(daemon, job_id)
    offer(daemon)
    key = "resolve:" + job_id
    assert daemon._worker_failures[key] == 1 and key in daemon._worker_retry_at
    assert daemon._pending_resolutions() == [job_id]
    assert events(daemon, job_id, resolutions.HANDLED) == []
    offer(daemon)                                                  # held back by its clock
    assert census["calls"] == 1
    census["raises"], census["now"] = False, EMPTY
    kill(daemon, job_id, note="try again")                         # clears the clock
    assert key not in daemon._worker_retry_at
    offer(daemon)
    assert daemon.store.get_attempt(attempt["attempt_id"])["state"] == "lost"
    [handled] = events(daemon, job_id, resolutions.HANDLED)
    assert len(handled["data"]["requests"]) == 2                   # both, performed once


def test_c5_7_a_request_for_an_attempt_released_meanwhile_records_nothing(state_daemon, census):
    """C-5.7: the request transaction reads the attempt again; a released one gets no request."""
    daemon, harness = state_daemon
    job_id, attempt = quarantined(daemon, harness)
    stale = dict(attempt)
    kill(daemon, job_id, force=True)
    one_pass(daemon)
    answer = daemon._request_resolution(daemon.store.get_job(job_id), stale,
                                        protocol.KillArgs(job_id, confirm_dead=True))
    assert answer == {"job_id": job_id, "status": "already finished"}
    assert len(events(daemon, job_id, resolutions.REQUESTED)) == 1
    assert daemon._pending_resolutions() == []


def test_c5_7_a_crash_before_the_handled_event_performs_the_requests_again_harmlessly(
        state_daemon, census, monkeypatch):
    """C-5.7: the handled event is separate, so a crash before it repeats the resolution, safely.

    Still live, the next daemon takes another census; released, the attempt is
    only recorded as already released.
    """
    daemon, harness = state_daemon
    job_id, attempt = quarantined(daemon, harness)
    kill(daemon, job_id, note="look")
    original = Daemon._record_handled

    def crash(self, *args, **kwargs):
        raise RuntimeError("the process died here")
    monkeypatch.setattr(Daemon, "_record_handled", crash)
    with pytest.raises(RuntimeError):
        one_pass(daemon)
    assert daemon._pending_resolutions() == [job_id]               # still offered by this daemon
    daemon.close()
    monkeypatch.setattr(Daemon, "_record_handled", original)
    second = Daemon(harness.root)
    try:
        one_pass(second)                                           # loaded, then a second census
        assert [e["kind"] for e in events(second, job_id, "quarantine.still_live", resolutions.HANDLED)] == [
            "quarantine.still_live", "quarantine.still_live", resolutions.HANDLED]
        assert second._pending_resolutions() == []
        census["now"] = EMPTY
        kill(second, job_id, note="gone now")
        monkeypatch.setattr(Daemon, "_record_handled", crash)
        with pytest.raises(RuntimeError):
            one_pass(second)                                       # released; its handled event lost
        assert second.store.get_attempt(attempt["attempt_id"])["state"] == "lost"
        monkeypatch.setattr(Daemon, "_record_handled", original)
        one_pass(second)                                           # the retry C-5.10 would make
        handled = events(second, job_id, resolutions.HANDLED)[-1]
        assert handled["data"]["outcome"] == "already released"
        assert len(events(second, job_id, "quarantine.confirmed_dead")) == 1   # released once
    finally:
        second.close()


def test_c5_7_the_process_dies_as_the_worker_starts_and_the_next_daemon_resolves(daemon):
    """C-5.7, end to end: `kill --confirm-dead` answered, the daemon SIGKILLed while its worker
    is parked where the resolution starts (the `resolving` boundary), and a fresh daemon on
    the same store performs it. The worker is held rather than crashed at the boundary so the
    answer has certainly reached the client first."""
    daemon.start("--hold-at", "resolving")
    job_id = daemon.submit("nested-setsid", out_path=str(daemon.root / "export.md"))
    daemon.attempt_state(job_id, "running")
    marker = daemon.root / "escaped.pid"
    daemon.until(lambda: marker.exists() and marker.read_text())
    escaped = int(marker.read_text())
    daemon.call("kill", job_id=job_id)
    attempt = daemon.attempt_state(job_id, "quarantined")
    os.kill(escaped, signal.SIGKILL)                               # what the operator checked for

    def gone():
        try:
            os.kill(escaped, 0)
        except ProcessLookupError:
            return True
        return False
    daemon.until(gone)
    note = "escaped fixture killed by the test"
    answer = daemon.call("kill", job_id=job_id, confirm_dead=True, operator_note=note)
    assert answer["status"] == "resolution requested" and answer["mode"] == "confirm-dead"
    hook = daemon.root / "hook-resolving.json"
    daemon.until(hook.exists)
    assert json.loads(hook.read_text())["job_id"] == job_id
    daemon.crash()                                                 # SIGKILL, the worker still parked
    assert daemon.attempts(job_id)[-1]["state"] == "quarantined"
    assert daemon.rows("SELECT * FROM events WHERE job_id=? AND kind=?", (job_id, resolutions.REQUESTED))
    assert not daemon.rows("SELECT * FROM events WHERE job_id=? AND kind='quarantine.confirmed_dead'", (job_id,))
    daemon.start()
    resolved = daemon.until(lambda: daemon.attempts(job_id)[-1]["state"] != "quarantined"
                            and daemon.attempts(job_id)[-1], timeout=15)
    assert resolved["state"] == "interrupted"                      # its job was cancelled
    assert not daemon.rows("SELECT * FROM leases WHERE holder IN (?,?)", (job_id, attempt["attempt_id"]))
    [confirmed] = daemon.rows("SELECT * FROM events WHERE job_id=? AND kind='quarantine.confirmed_dead'",
                              (job_id,))
    assert json.loads(confirmed["data_json"])["operator_note"] == note
    handled = daemon.until(lambda: daemon.rows("SELECT * FROM events WHERE job_id=? AND kind=?",
                                               (job_id, resolutions.HANDLED)))
    assert json.loads(handled[0]["data_json"])["outcome"] == "released"
