"""C-15.4: a `wait` rides out a daemon restart (defect D-WT1, 2026-10-10).

The 2.1.11.4 install (09:06Z) and a `launchctl kickstart -k` (09:08Z) each ended
all five of the Subfleet hub's `subfleet wait`s with "the daemon closed the
connection without a response" while their jobs ran on, waking the hub. A `wait`
only reads, so once it has reached a daemon it asks again after a lost answer
(dropped, or too late from a starved daemon: D-DS1) or a socket gone or
refused, for `RESTART_WINDOW_S` and always within `--timeout`.

The first half drives the real CLI, the real client and the PostToolUse hook over
a Unix socket held by `FakeDaemon`, which each test stops and starts. The second
half states the loops' invariants as properties over every interleaving
Hypothesis draws of busy, lost, refused, gone and answered polls on a fake clock,
each run checked against `reference`, an independent statement of the rule:

* W1 the exit is 0 only when every requested job was answered terminal and
  succeeded; once all were answered, the exit is theirs;
* W2 with `--timeout T` the wait ends by T and exits 124 only once T has passed;
* W3 the wait stops at the first poll the rule stops it at, so never inside the
  restart window, and no poll or pause runs past the end of that window;
* W4 no job outside the requested set changes the exit, the polls or the time
  (C-17.3);
* W5 nothing is sent but `wait`, for requested jobs only;
* W6 one stderr line per outage that ended with an answer, saying "restarted"
  exactly when `daemon.lock` names another process than at the answer before;
  and every other line about the daemon is one the rule calls for (a poll cut
  by the wait's own `--timeout` is no outage: review of 2c1a0f0e, P2).
"""

from __future__ import annotations

import contextlib
import io
import json
import re
import socket
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from hypothesis import given, settings, strategies as st

from subfleet import cli, hooks
from subfleet import client as client_module
from subfleet.client import Client, DaemonError, DaemonUnavailable, ResponseLost
from subfleet.contracts import WAIT_POLL_MAX_S, Exit
from subfleet.protocol import ProtocolError

JOB = "20261010-090600-restart-proof"
#: The transport budget of one poll of a wait with no `--timeout` (`wait_jobs`).
POLL_BUDGET_S = WAIT_POLL_MAX_S + 15
LINE = re.compile(r"subfleet wait: daemon (restarted|answered again); still waiting")


# --- a daemon socket this test restarts ------------------------------------------

class FakeDaemon:
    """A `daemon.sock` that answers `wait`, and that a test stops and starts again.

    It answers from `states`: when every job asked for is there, at once; else
    `{"timeout": true}` after `hold` seconds. `stop()` does to its clients what
    the install and the kickstart did on 2026-10-10: each poll it holds is closed
    unanswered, and its socket file goes (`unlink=True`, a stop that cleans up) or
    stays with nothing listening (a crash), so a connect finds it gone or
    refused. `start()` writes the new process's identity to `daemon.lock` before
    it listens, as `Daemon.__init__` does before `serve_forever`.
    """

    def __init__(self, root: Path):
        self.root = root
        self.path = root / "daemon.sock"
        self.states: dict[str, tuple[str, int]] = {}
        self.requests: list[dict] = []
        self.answered = 0
        self.accepted = threading.Event()
        self.half_reply = False
        self.closed_unanswered = 0
        self.hold = 30.0
        self.drop = False                      # close every request unanswered
        self.late = 0.0                        # starved: answer only this long after reading
        self.late_answers = 0
        self._lock = threading.Lock()
        self._held: set[socket.socket] = set()
        self._stop: threading.Event | None = None
        self._thread: threading.Thread | None = None

    def start(self, identity: dict) -> "FakeDaemon":
        (self.root / "daemon.lock").write_text(json.dumps(identity))
        self.path.unlink(missing_ok=True)
        listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        listener.bind(str(self.path))
        listener.listen(16)
        # A short accept timeout: a close from another thread does not wake a
        # blocked accept on macOS, so the accepting thread closes its own listener.
        listener.settimeout(.02)
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._accept, args=(listener, self._stop), daemon=True)
        self._thread.start()
        return self

    def stop(self, *, unlink: bool) -> None:
        if self._stop is not None:
            self._stop.set()
            self._thread.join(5)
            self._stop = self._thread = None
        with self._lock:
            held, self._held = list(self._held), set()
            self.closed_unanswered += len(held)
        for conn in held:
            with contextlib.suppress(OSError):
                conn.shutdown(socket.SHUT_RDWR)
            with contextlib.suppress(OSError):
                conn.close()
        if unlink:
            self.path.unlink(missing_ok=True)

    def polls(self) -> int:
        with self._lock:
            return len(self.requests)

    def _accept(self, listener: socket.socket, stop: threading.Event) -> None:
        try:
            while not stop.is_set():
                try:
                    conn, _ = listener.accept()
                except TimeoutError:
                    continue
                except OSError:
                    return
                conn.settimeout(None)
                with self._lock:
                    self._held.add(conn)
                    self.accepted.set()
                threading.Thread(target=self._serve, args=(conn,), daemon=True).start()
        finally:
            listener.close()

    def _serve(self, conn: socket.socket) -> None:
        try:
            data = b""
            while not data.endswith(b"\n"):
                chunk = conn.recv(65536)
                if not chunk:
                    return
                data += chunk
            request = json.loads(data)
            with self._lock:
                self.requests.append(request)
            if self.drop:
                with self._lock:
                    self.closed_unanswered += 1
                return
            result = self._wait(conn, request.get("args") or {})
            if result is None:
                return                                   # closed by stop() while held
            wire = (json.dumps({"v": 1, "id": request.get("id", ""), "ok": True,
                                "result": result}) + "\n").encode()
            if self.half_reply:
                conn.sendall(wire[:len(wire) // 2])
                return
            conn.sendall(wire)
            with self._lock:
                self.answered += 1
        except (OSError, ValueError):
            pass
        finally:
            with self._lock:
                self._held.discard(conn)
            with contextlib.suppress(OSError):
                conn.close()

    def _wait(self, conn: socket.socket, args: dict) -> dict | None:
        ids = [str(job_id) for job_id in args.get("job_ids") or ()]
        read_at = time.monotonic()
        late = self.late > 0
        while time.monotonic() - read_at < self.late:      # starved (D-DS1)
            with self._lock:
                if conn not in self._held:
                    return None
            time.sleep(.01)
        if late:
            with self._lock:
                self.late_answers += 1
        ends = time.monotonic() + min(self.hold, float(args.get("deadline_s", 60)))
        while True:
            with self._lock:
                if conn not in self._held:
                    return None
                done = {job_id: self.states[job_id] for job_id in ids if job_id in self.states}
            if ids and len(done) == len(ids):
                return {"jobs": [{"job_id": job_id, "state": state, "rc": rc}
                                 for job_id, (state, rc) in done.items()]}
            if time.monotonic() >= ends:
                return {"timeout": True}
            time.sleep(.01)


def original_process() -> dict:
    return {"pid": 99999991, "proc_start": "original"}


def next_process(number: int) -> dict:
    return {**original_process(), "proc_start": f"restarted-{number}"}


def until(predicate, timeout: float = 10.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if value := predicate():
            return value
        time.sleep(.01)
    raise AssertionError("condition not reached in time")


def in_background(steps):
    """Run `steps()` on a thread, keeping what it raised for the test to re-raise."""
    raised: list[BaseException] = []

    def run():
        try:
            steps()
        except BaseException as exc:                    # noqa: BLE001 - re-raised below
            raised.append(exc)
    thread = threading.Thread(target=run, daemon=True)
    thread.start()

    def join():
        thread.join(30)
        assert not thread.is_alive(), "the daemon script did not finish"
        if raised:
            raise raised[0]
    return join


@pytest.fixture
def root(monkeypatch, tmp_path):
    # Relative paths fit macOS sun_path even in deeply nested worktrees.
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("SUBFLEET_HOME", str(tmp_path))
    monkeypatch.setattr(cli, "_root", lambda args: Path("."))
    # Probe only synthetic identities. The client still reads the lock to
    # distinguish a new process from the original one at each answer.
    monkeypatch.setattr(Client, "holder_report", lambda *a, **kw: (None, None, "fixture", None))
    return Path(".")


@pytest.fixture
def fake(root):
    daemon = FakeDaemon(root)
    try:
        yield daemon
    finally:
        daemon.stop(unlink=True)


def wait(*argv: str) -> int:
    return cli.main(["wait", *argv])


def only_waits_for(fake: FakeDaemon, ids: list[str]) -> bool:
    """W5 on the wire: every request was a `wait` for the requested jobs."""
    return all(request.get("op") == "wait" and request["args"]["job_ids"] == ids
               for request in fake.requests)


# --- the restarts of 2026-10-10, on a real socket ----------------------------------

@pytest.mark.parametrize("point", ["before-connect", "after-connect", "after-send", "half-reply"])
def test_c15_4_restart_at_each_poll_boundary(fake, monkeypatch, capsys, point):
    """Reach the service on poll one. Interrupt poll two at a precise wire boundary."""
    fake.hold = 0
    fake.start(original_process())
    connections = 0

    def restart():
        fake.stop(unlink=True)
        fake.half_reply = False
        fake.states[JOB] = ("failed", 3)
        fake.start(next_process(1))

    class PollSocket(socket.socket):
        def connect(self, path):
            nonlocal connections
            connections += 1
            if connections != 2:
                return super().connect(path)
            if point == "before-connect":
                fake.stop(unlink=True)
                try:
                    return super().connect(path)
                finally:
                    restart()
            fake.accepted.clear()
            super().connect(path)
            assert fake.accepted.wait(5)
            if point == "after-connect":
                restart()  # no request bytes have been written
            elif point == "after-send":
                fake.hold = 30
            else:
                fake.half_reply = True

        def sendall(self, payload):
            super().sendall(payload)
            if connections == 2 and point == "after-send":
                until(lambda: fake.polls() == 2)
                restart()

        def recv(self, size):
            chunk = super().recv(size)
            if connections == 2 and fake.half_reply:
                assert chunk and b"\\n" not in chunk
                restart()
            return chunk

    monkeypatch.setattr(client_module, "socket", SimpleNamespace(
        AF_UNIX=socket.AF_UNIX, SOCK_STREAM=socket.SOCK_STREAM, socket=PollSocket))
    assert wait(JOB, "--timeout", "15") == 3
    assert connections == 3 and only_waits_for(fake, [JOB])
    err = capsys.readouterr().err
    assert LINE.findall(err) == ["restarted"]
    assert f"{JOB} FAILED rc=3" in err and "unknown" not in err


def test_c15_4_a_wait_rides_out_a_restart_that_closes_its_poll_unanswered(fake, capsys):
    """The install and the kickstart: the held poll was closed with no answer and
    the socket went; launchd's next daemon answered seconds later. The wait asks
    again, says so once, and ends with the job's own exit."""
    fake.start(original_process())

    def restart():
        until(lambda: fake.polls() >= 1)
        time.sleep(.05)                                 # the poll is held
        fake.stop(unlink=True)
        time.sleep(.6)
        fake.states[JOB] = ("succeeded", 0)
        fake.start(next_process(1))
    joined = in_background(restart)
    assert wait(JOB, "--timeout", "60") == 0
    joined()
    err = capsys.readouterr().err
    assert fake.closed_unanswered >= 1                  # the old daemon dropped the poll
    assert LINE.findall(err) == ["restarted"]
    assert "without a response" not in err and "restart window" not in err
    assert only_waits_for(fake, [JOB]) and len(fake.requests) >= 2


def test_c15_4_a_wait_rides_out_refused_connects_until_a_daemon_listens(fake, capsys):
    """A crash under KeepAlive: the held poll is cut, the socket file stays with
    nothing listening, so each connect is refused until the next daemon binds it."""
    fake.start(original_process())
    outage = []

    def crash_then_restart():
        until(lambda: fake.polls() >= 1)
        time.sleep(.05)
        fake.stop(unlink=False)
        assert fake.path.exists()                       # refused, not gone
        began = time.monotonic()
        time.sleep(1.5)
        fake.states[JOB] = ("failed", 3)
        fake.start(next_process(1))
        outage.append(time.monotonic() - began)
    joined = in_background(crash_then_restart)
    started = time.monotonic()
    assert wait(JOB, "--timeout", "60") == 3            # the job's own exit (C-17.3)
    joined()
    assert time.monotonic() - started >= outage[0] >= 1.5
    err = capsys.readouterr().err
    assert LINE.findall(err) == ["restarted"]
    assert only_waits_for(fake, [JOB])


def test_c15_4_the_same_daemon_answering_again_is_not_called_a_restart(fake, capsys):
    """The line names a restart only when `daemon.lock` names another process."""
    identity = original_process()
    fake.start(identity)

    def blip():
        until(lambda: fake.polls() >= 1)
        time.sleep(.05)
        fake.stop(unlink=True)
        time.sleep(.3)
        fake.states[JOB] = ("succeeded", 0)
        fake.start(identity)
    joined = in_background(blip)
    assert wait(JOB, "--timeout", "60") == 0
    joined()
    assert LINE.findall(capsys.readouterr().err) == ["answered again"]


def test_c15_4_each_outage_has_its_own_window(fake, capsys, monkeypatch):
    """An install and then a kickstart two minutes later: the window starts again
    at the first poll each outage fails. Two outages of 1.2 s against a 2 s window
    pass; one window across both would have run out."""
    monkeypatch.setattr(client_module, "RESTART_WINDOW_S", 2.0)
    # Leave time for the daemon's .2 s answer inside each window. Random
    # backoff can otherwise put the first reconnect just before expiry.
    monkeypatch.setattr(cli, "busy_pause", lambda streak: .1)
    fake.start(original_process())
    fake.hold = .2

    def two_restarts():
        until(lambda: fake.polls() >= 1)
        fake.stop(unlink=True)
        time.sleep(1.2)
        fake.start(next_process(1))
        answered = fake.answered
        until(lambda: fake.answered > answered)          # the wait was answered between
        fake.stop(unlink=True)
        time.sleep(1.2)
        fake.states[JOB] = ("succeeded", 0)
        fake.start(next_process(2))
    joined = in_background(two_restarts)
    assert wait(JOB, "--timeout", "60") == 0
    joined()
    assert LINE.findall(capsys.readouterr().err) == ["restarted", "restarted"]
    assert only_waits_for(fake, [JOB])


def test_c15_4_a_daemon_gone_for_good_ends_the_wait_after_the_window(fake, capsys, monkeypatch):
    """A daemon that does not come back still ends a wait with no `--timeout`: after
    the window, with today's exit and message (69, `subfleet daemon start`)."""
    monkeypatch.setattr(client_module, "RESTART_WINDOW_S", 1.5)
    fake.start(original_process())
    stopped = []

    def stop_for_good():
        until(lambda: fake.polls() >= 1)
        time.sleep(.05)
        stopped.append(time.monotonic())                # before the stop cuts the poll
        fake.stop(unlink=True)
    joined = in_background(stop_for_good)
    assert wait(JOB) == int(Exit.DAEMON_UNAVAILABLE)
    ended = time.monotonic()
    joined()
    # The window and scheduling slack.
    assert 1.5 <= ended - stopped[0] <= 1.5 + 2.0, ended - stopped[0]
    err = capsys.readouterr().err
    assert err.splitlines()[-1] == f"subfleet wait: the job's state is unknown. Check with subfleet runs show {JOB}"
    assert "the 1.5s restart window from its first failed poll has passed" in err
    assert "no daemon at" in err and "subfleet daemon start" in err
    assert "jobs may still be running" in err
    assert not LINE.findall(err)


def test_c15_4_a_daemon_that_drops_every_poll_ends_the_wait_after_the_window(fake, capsys, monkeypatch):
    """Repeated lost answers also exhaust the restart window with exit 69."""
    monkeypatch.setattr(client_module, "RESTART_WINDOW_S", 1.5)
    fake.drop = True
    fake.start(original_process())
    started = time.monotonic()
    assert wait(JOB) == int(Exit.DAEMON_UNAVAILABLE)
    assert 1.5 <= time.monotonic() - started <= 1.5 + 2.0
    err = capsys.readouterr().err
    assert err.splitlines()[-1] == f"subfleet wait: the job's state is unknown. Check with subfleet runs show {JOB}"
    assert "the 1.5s restart window from its first failed poll has passed" in err
    assert "the daemon closed the connection without a response" in err
    assert "jobs may still be running" in err
    assert fake.polls() >= 3 and only_waits_for(fake, [JOB])


def test_c15_4_a_timeout_shorter_than_the_window_still_exits_124(fake, capsys):
    """`--timeout` bounds the reconnecting too: 124, and the stderr says why."""
    fake.start(original_process())

    def stop_for_good():
        until(lambda: fake.polls() >= 1)
        time.sleep(.05)
        fake.stop(unlink=True)
    joined = in_background(stop_for_good)
    started = time.monotonic()
    assert wait(JOB, "--timeout", "3") == int(Exit.WAIT_TIMEOUT)
    assert time.monotonic() - started <= 3 + 1.0
    joined()
    err = capsys.readouterr().err
    assert f"{JOB} not known to have ended after" in err and "(timeout)" in err
    assert "the daemon has not answered for" in err and "restart window" not in err


def test_c15_4_a_timeout_on_a_healthy_daemon_says_nothing_about_the_daemon(fake, capsys):
    """Review of 2c1a0f0e, P2: with under 1 s of `--timeout` left, the last poll asks
    the daemon to hold 1 s and has less than that to read the answer, so the answer
    is lost. That loss is the wait's own timeout, not an outage: 124, and no line
    saying the daemon has stopped answering. (2.5 s: the first poll is answered at
    2 s, the second has 0.5 s.)"""
    fake.start(original_process())
    assert wait(JOB, "--timeout", "2.5") == int(Exit.WAIT_TIMEOUT)
    err = capsys.readouterr().err
    assert f"{JOB} still running after" in err
    assert "has not answered" not in err and "restart window" not in err and not LINE.findall(err)
    assert 1 <= fake.polls() <= 2 and only_waits_for(fake, [JOB])   # 1 if the first answer came late


def test_c15_4_a_one_second_timeout_hears_from_a_healthy_daemon(fake, capsys):
    """The wait asked the daemon to hold its first poll for a second and left before
    the second was up, so it said `running` of a job it had heard nothing about."""
    fake.start(original_process())
    assert wait(JOB, "--timeout", "1") == int(Exit.WAIT_TIMEOUT)
    assert fake.answered >= 1 and fake.requests[0]["args"]["deadline_s"] == 0
    err = capsys.readouterr().err
    assert f"{JOB} still running after 1s (timeout)" in err and daemon_lines(err) == []


def test_c15_4_a_starved_daemon_that_answers_too_late_does_not_end_the_wait(fake, capsys, monkeypatch):
    """D-DS1, 2026-10-10 22:28Z to 22:32Z: with load1 about 465 on 18 CPUs the daemon
    took each poll and answered none within the 75 s budget ("no response from the
    daemon within 75s"), for about four minutes. A late answer is lost (C-16.3)
    like a dropped one, so it is an outage too. The budget here is shrunk to 2 s (a
    1 s deadline and 1 s of slack) and the starved daemon answers 3 s after reading,
    the shape of 90 s against 75 s; then it recovers."""
    monkeypatch.setattr(cli, "WAIT_POLL_MAX_S", 1)
    monkeypatch.setattr(cli, "WAIT_TRANSPORT_SLACK_S", 1)
    fake.late = 3.0
    fake.start(original_process())

    def recover():
        until(lambda: fake.polls() >= 3, timeout=60)     # two polls already timed out
        fake.states[JOB] = ("succeeded", 0)
        fake.late = 0.0
    joined = in_background(recover)
    assert wait(JOB) == 0
    joined()
    err = capsys.readouterr().err
    assert LINE.findall(err) == ["answered again"]       # slow, the same process
    assert "no response from the daemon" not in err and "restart window" not in err
    assert fake.late_answers >= 2 and only_waits_for(fake, [JOB])


def test_c15_4_a_wait_that_never_reached_a_daemon_reports_it_absent_at_once(root, capsys):
    """C-17.5: with no daemon from the start there is no restart to ride out; the
    wait says so at once, with `subfleet daemon start`, whatever its `--timeout`."""
    for argv in ([JOB], [JOB, "--timeout", "600"]):
        started = time.monotonic()
        assert wait(*argv) == int(Exit.DAEMON_UNAVAILABLE)
        assert time.monotonic() - started < 2.0
        err = capsys.readouterr().err
        assert "no daemon at" in err and "subfleet daemon start" in err
        assert "restart window" not in err and not LINE.findall(err)


def test_c15_4_run_and_kill_wait_have_reached_the_daemon_already(fake, capsys):
    """`run --wait` and `kill --wait` wait right after the daemon answered them, so
    a socket gone at their first poll is a restart (`reached=True`)."""
    fake.start(original_process())
    fake.stop(unlink=True)                              # it answered the submit, then went

    def come_back():
        time.sleep(.5)
        fake.states[JOB] = ("succeeded", 0)
        fake.start(next_process(1))
    joined = in_background(come_back)
    args = cli.build_parser().parse_args(["wait", JOB])
    assert cli.wait_jobs(args, [JOB], timeout=30, reached=True) == 0
    joined()
    assert LINE.findall(capsys.readouterr().err) == ["restarted"]


def test_c15_4_the_hook_rides_out_a_restart_silently(fake, monkeypatch):
    """C-15.2 layer 2: the PostToolUse hook's wait reconnects too, and still says
    nothing but the notice."""
    delivered = []
    monkeypatch.setattr(hooks, "_deliver",
                        lambda client, session, job, stderr, **kwargs: delivered.append(job) or 2)
    fake.start(original_process())

    def restart():
        until(lambda: fake.polls() >= 1)
        time.sleep(.05)
        fake.stop(unlink=True)
        time.sleep(.6)
        fake.states[JOB] = ("succeeded", 0)
        fake.start(next_process(1))
    joined = in_background(restart)
    stderr = io.StringIO()
    client = Client(fake.root, verify_lock=False)       # as `post_tool_use` builds it (C-15.6)
    assert hooks._wait_and_deliver(client, "s-1", JOB, time.monotonic() + 60, stderr=stderr,
                                   now=time.monotonic, sleep=time.sleep) == 2
    joined()
    assert [job["state"] for job in delivered] == ["succeeded"]
    assert stderr.getvalue() == ""
    assert only_waits_for(fake, [JOB])


def test_c15_2_the_hook_never_announces_a_job_it_was_not_waiting_for():
    """An answer after a reconnect that names only another job. The hook claimed that
    job's notice and printed it. It now asks again for its own."""
    clock, asked = Clock(), []
    replies = [ResponseLost(LOST), {"jobs": OUTSIDERS}, {"jobs": [*OUTSIDERS, {"job_id": JOB, "state": "failed"}]}]

    def call(op, args, **kwargs):
        asked.append((op, args.get("job_id")))
        if op == "notice.pending":
            return {"notices": [{"job_id": args["job_id"], "notice_id": 1, "text": f"{args['job_id']} failed"}]}
        reply = replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply

    stderr = io.StringIO()
    client = SimpleNamespace(call=call, root=Path("."), timeout=15)
    assert hooks._wait_and_deliver(client, "s-1", JOB, 300.0, stderr=stderr,
                                   now=clock.monotonic, sleep=clock.sleep) == 2
    assert stderr.getvalue() == f"{JOB} failed\n"
    assert asked == [("wait", None)] * 3 + [("notice.pending", JOB)]


def test_c15_4_the_hook_gives_up_quietly_after_the_window(fake, monkeypatch):
    monkeypatch.setattr(client_module, "RESTART_WINDOW_S", 1.0)
    fake.start(original_process())

    def stop_for_good():
        until(lambda: fake.polls() >= 1)
        time.sleep(.05)
        fake.stop(unlink=True)
    joined = in_background(stop_for_good)
    started = time.monotonic()
    stderr = io.StringIO()
    assert hooks._wait_and_deliver(Client(fake.root, verify_lock=False), "s-1", JOB,
                                   time.monotonic() + 60, stderr=stderr,
                                   now=time.monotonic, sleep=time.sleep) == 0
    joined()
    # It asked again for the whole window (before D-WT1 it returned at the first loss).
    assert 1.0 <= time.monotonic() - started <= 1.0 + 1.0 + 2.0
    assert fake.polls() == 1 and stderr.getvalue() == ""


def suspend_in_preflight(monkeypatch, check: int, seconds: float, then=lambda: None):
    """Stop this process for `seconds` in its `check`th look at the lock, before that
    poll is sent (a battery guard's SIGSTOP): the client's clock jumps past its budget."""
    skipped, checks = [0.0], []

    def check_available(self, *, deadline_at=None):
        checks.append(deadline_at)
        if len(checks) == check:
            skipped[0] += seconds
            then()
    monkeypatch.setattr(Client, "check_available", check_available)
    monkeypatch.setattr(client_module, "_clock", lambda: time.monotonic() + skipped[0])
    return checks


def test_c15_4_a_poll_that_was_never_sent_is_asked_again(fake, monkeypatch, capsys):
    """The wait had reached the daemon and then slept through one poll's budget before
    sending it. It ended with exit 1, though the daemon had answered all along."""
    fake.hold = 0
    fake.start(original_process())
    checks = suspend_in_preflight(monkeypatch, 2, POLL_BUDGET_S + 1,
                                  lambda: fake.states.update({JOB: ("failed", 3)}))
    assert wait(JOB) == 3
    assert len(checks) == 3 and fake.polls() == 2 and only_waits_for(fake, [JOB])
    assert daemon_lines(capsys.readouterr().err) == []


def test_c15_4_a_first_poll_that_was_never_sent_still_ends_the_wait(fake, monkeypatch, capsys):
    fake.start(original_process())
    checks = suspend_in_preflight(monkeypatch, 1, POLL_BUDGET_S + 1)
    assert wait(JOB) == int(Exit.OPERATIONAL)
    assert len(checks) == 1 and fake.polls() == 0
    assert "deadline elapsed before sending" in capsys.readouterr().err


def test_c15_4_the_hook_asks_again_after_a_poll_that_was_never_sent(fake, monkeypatch):
    delivered = []
    monkeypatch.setattr(hooks, "_deliver",
                        lambda client, session, job, stderr, **kwargs: delivered.append(job) or 2)
    fake.states[JOB] = ("succeeded", 0)
    fake.start(original_process())
    checks = suspend_in_preflight(monkeypatch, 1, WAIT_POLL_MAX_S + 11)
    now, stderr = client_module._clock, io.StringIO()
    client = Client(fake.root, verify_lock=False)
    assert hooks._wait_and_deliver(client, "s-1", JOB, now() + 595, stderr=stderr,
                                   now=now, sleep=time.sleep) == 2
    assert [job["job_id"] for job in delivered] == [JOB] and len(checks) == 2
    assert fake.polls() == 1 and stderr.getvalue() == ""


# --- properties over every interleaving (W1 to W6) -------------------------------

#: What a refused connect or a busy answer costs on the fake clock.
EPS = .001
JOBS = ("20261010-000001-a", "20261010-000002-b", "20261010-000003-c")
OUTSIDERS = [{"job_id": "20261010-999999-outsider", "state": "failed", "rc": 3},
             {"job_id": "20261010-999998-outsider", "state": "running"}]
BUSY = "the daemon is busy: it holds 512 client connections, its limit"
LOST = "the daemon closed the connection without a response"
REFUSED = "no daemon at daemon.sock: [Errno 61] Connection refused"
GONE = "no daemon at daemon.sock: [Errno 2] No such file or directory"


def busy_answer() -> DaemonError:
    return DaemonError(69, BUSY, "try again shortly")


def unavailable(cause: OSError) -> DaemonUnavailable:
    """What `_call_once` raises for a failed connect, with the cause it chains."""
    try:
        raise cause
    except OSError as caught:
        try:
            raise DaemonUnavailable(f"no daemon at daemon.sock: {caught}") from caught
        except DaemonUnavailable as exc:
            return exc


class Clock:
    def __init__(self):
        self.now = 0.0

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        assert seconds >= 0
        self.now += seconds


def test_c15_4_a_stopped_holder_after_contact_still_gets_its_repair(monkeypatch, capsys):
    """C-5.13: a verified stopped process cannot recover by itself."""
    polls = []
    monkeypatch.setattr(client_module, "paused_by", lambda pid: None)

    def call(op, args, **kwargs):
        polls.append(op)
        if len(polls) == 1:
            raise busy_answer()
        raise client_module.DaemonStopped(99999991, "T+")

    clock = Clock()
    monkeypatch.setattr(cli, "time", clock)
    monkeypatch.setattr(cli, "_client", lambda *a, **kw: SimpleNamespace(call=call))
    assert cli.wait_jobs(SimpleNamespace(), [JOB], timeout=20) == 69
    err = capsys.readouterr().err
    assert polls == ["wait", "wait"] and "99999991" in err
    assert "restart window" not in err and "subfleet daemon start" not in err


#: One `wait_jobs` against a script, for the ends the interleavings below don't draw.
def scripted_wait(monkeypatch, replies, *, ids=(JOB,), **options):
    """One `wait_jobs` on a fake clock. Each poll takes the next of `replies`: a
    result, or an error to raise. The last one answers every later poll. A lost
    answer takes the poll's whole budget."""
    clock, polls = Clock(), []
    options = {"timeout": None, **options}

    def call(op, args, *, timeout, **kwargs):
        reply = replies[min(len(polls), len(replies) - 1)]
        polls.append(args)
        if isinstance(reply, ResponseLost):
            clock.now += timeout
        if isinstance(reply, Exception):
            raise reply
        return reply

    monkeypatch.setattr(cli, "time", clock)
    monkeypatch.setattr(cli, "_client", lambda *a, **kw: SimpleNamespace(call=call))
    namespace = SimpleNamespace(json=options.pop("json", False))
    return cli.wait_jobs(namespace, ids, **options), polls


STILL_RUNNING = {"timeout": True, "jobs": [{"job_id": JOB, "state": "running"}]}


def test_c15_4_wait_mine_resolves_again_after_reconnect(monkeypatch, capsys):
    first = {"job_id": JOBS[1], "state": "succeeded", "rc": 0}
    new = {"job_id": JOBS[0], "state": "failed", "rc": 3}
    code, polls = scripted_wait(monkeypatch, [
        {"jobs": [first, *STILL_RUNNING["jobs"]], "timeout": True}, ResponseLost(LOST),
        {"timeout": True}, {"jobs": [new], "timeout": False}],
        ids=(), mine="nonexistent-session", timeout=200, json=True)
    out, err = capsys.readouterr()
    assert code == 3 and list(map(json.loads, out.splitlines())) == [new, first]
    assert [p["job_ids"] for p in polls] == [[], [JOB], [], []]
    assert all(p["mine"] == "nonexistent-session" for p in polls)
    assert LINE.findall(err) == ["answered again"]


def test_c15_4_wait_mine_still_times_out_after_partial_progress_and_reconnect(monkeypatch, capsys):
    first = {"job_id": JOBS[0], "state": "succeeded", "rc": 0}
    code, _ = scripted_wait(monkeypatch, [
        {"jobs": [first, *STILL_RUNNING["jobs"]], "timeout": True}, ResponseLost(LOST),
        {"timeout": True}], ids=(), mine="nonexistent-session", timeout=80, json=True)
    job, outstanding = map(json.loads, capsys.readouterr().out.splitlines())
    assert code == 124 and job == first and outstanding["timeout"]


def test_c15_4_wait_reports_a_job_finished_before_restart_once(monkeypatch, capsys):
    first = {"job_id": JOBS[0], "state": "failed", "rc": 3}
    last = {"job_id": JOB, "state": "succeeded", "rc": 0}
    code, polls = scripted_wait(monkeypatch, [
        {"jobs": [first], "timeout": True}, ResponseLost(LOST), {"jobs": [first, last]}],
        ids=(JOB, JOBS[0]), json=True)
    out, err = capsys.readouterr()
    assert code == 3 and list(map(json.loads, out.splitlines())) == [first, last]
    assert [p["job_ids"] for p in polls] == [[JOBS[0], JOB], [JOB], [JOB]]
    assert LINE.findall(err) == ["answered again"]


@pytest.mark.parametrize("window,timeout,expected", [
    (.01, None, 69), (.01, .01, 124), (3.0, .01, 124), (3.0, None, 69),
    (3.0, 2.0, 124), (3.0, 3.0, 124), (3.0, 4.0, 69)])
def test_c15_4_reconnect_bounds_each_pause_and_poll(monkeypatch, capsys, window, timeout, expected):
    clock, polls = Clock(), []

    def call(op, args, *, timeout, **kwargs):
        polls.append((clock.now, timeout))
        if len(polls) > 1:
            clock.sleep(timeout)
        raise ResponseLost(LOST)

    monkeypatch.setattr(cli, "time", clock)
    monkeypatch.setattr(cli, "busy_pause", lambda streak: .25)
    monkeypatch.setattr(client_module, "RESTART_WINDOW_S", window)
    monkeypatch.setattr(cli, "_client", lambda *a, **kw: SimpleNamespace(call=call))
    code = cli.wait_jobs(SimpleNamespace(), [JOB], timeout=timeout)
    end = min(window, timeout) if timeout is not None else window
    assert clock.now == end
    assert polls[1:] == ([] if end <= .25 else [(.25, end - .25)])
    assert code == expected
    err = capsys.readouterr().err
    assert ("jobs may still be running" in err) == (expected == 69)
    assert ("restart window" in err) == (expected == 69)


def test_c15_4_an_answer_just_after_the_restart_window_counts(monkeypatch, capsys):
    """The daemon answered, so the wait must not say that it hasn't."""
    clock, done = Clock(), {"jobs": [{"job_id": JOB, "state": "succeeded", "rc": 0}]}
    replies = iter([ResponseLost(LOST), done])

    def call(op, args, *, timeout, **kwargs):
        reply = next(replies)
        if isinstance(reply, Exception):
            raise reply
        clock.sleep(timeout + .01)
        return reply

    monkeypatch.setattr(cli, "time", clock)
    monkeypatch.setattr(cli, "busy_pause", lambda streak: .25)
    monkeypatch.setattr(client_module, "RESTART_WINDOW_S", 3.0)
    monkeypatch.setattr(cli, "_client", lambda *a, **kw: SimpleNamespace(call=call))
    assert cli.wait_jobs(SimpleNamespace(), [JOB], timeout=None) == 0
    err = capsys.readouterr().err
    assert f"{JOB} SUCCEEDED" in err and "restart window" not in err


@pytest.mark.parametrize("late, code", [(DaemonError(2, f"unknown job {JOB}", "check the id"), 2),
                                        (busy_answer(), 0)], ids=["refused", "busy"])
def test_c15_4_a_refusal_or_busy_just_after_the_restart_window_counts(monkeypatch, capsys, late, code):
    """Both are answers. The wait gave up on the outage they had just ended: an unknown
    job exited 69 and not 2, and a daemon back but busy was reported as gone."""
    clock, done = Clock(), {"jobs": [{"job_id": JOB, "state": "succeeded", "rc": 0}]}
    replies = iter([ResponseLost(LOST), late, done])

    def call(op, args, *, timeout, **kwargs):
        reply = next(replies)
        if reply is late:
            clock.sleep(timeout + .01)
        if isinstance(reply, Exception):
            raise reply
        return reply

    monkeypatch.setattr(cli, "time", clock)
    monkeypatch.setattr(client_module, "RESTART_WINDOW_S", 3.0)
    monkeypatch.setattr(cli, "_client", lambda *a, **kw: SimpleNamespace(call=call))
    assert cli.wait_jobs(SimpleNamespace(), [JOB], timeout=None) == code
    err = capsys.readouterr().err
    assert clock.now > 3 and "restart window" not in err and "state is unknown" not in err
    assert LINE.findall(err) == ([] if code else ["answered again"])


def test_c15_4_a_timeout_during_an_outage_does_not_say_running(monkeypatch, capsys):
    """The daemon went silent before the deadline, so the wait doesn't know."""
    code, _ = scripted_wait(monkeypatch, [STILL_RUNNING, unavailable(FileNotFoundError(2, "gone"))], timeout=20)
    err = capsys.readouterr().err.splitlines()
    assert code == 124
    assert any(line.startswith(f"subfleet wait: {JOB} not known to have ended after 20s (timeout)") for line in err)
    assert not any("still running" in line for line in err)
    assert err[-1] == f"subfleet wait: the job's state is unknown. Check with subfleet runs show {JOB}"


@pytest.mark.parametrize("ids, options", [((JOB,), {}), ((), {"last": True})])
def test_c15_4_a_json_timeout_during_an_outage_says_unknown(monkeypatch, capsys, ids, options):
    """A JSON caller reads `state` as a fact. `timeout` and the exit stay as they were."""
    gone = unavailable(FileNotFoundError(2, "gone"))
    code, _ = scripted_wait(monkeypatch, [gone], ids=ids, timeout=20, reached=True, json=True, **options)
    row = json.loads(capsys.readouterr().out)
    assert code == 124 and row["state"] == "unknown" and row["timeout"] is True
    code, _ = scripted_wait(monkeypatch, [{"timeout": True}], ids=ids, timeout=20, json=True, **options)
    row = json.loads(capsys.readouterr().out)
    assert code == 124 and row["state"] == "running"


@pytest.mark.parametrize("reached", [False, True])
@pytest.mark.parametrize("timeout", [0, 3])
def test_c15_4_a_timeout_before_any_answer_says_unknown(monkeypatch, capsys, timeout, reached):
    """No poll was answered, so `running` was made up. A poll cut by `--timeout` is still
    no outage, so nothing is said of the daemon."""
    code, polls = scripted_wait(monkeypatch, [ResponseLost(LOST)], timeout=timeout, reached=reached, json=True)
    out, err = capsys.readouterr()
    assert code == 124 and len(polls) == bool(timeout)
    assert json.loads(out)["state"] == "unknown" and json.loads(out)["timeout"] is True
    assert err == f"subfleet wait: the job's state is unknown. Check with subfleet runs show {JOB}\n"


@pytest.mark.parametrize("options, check", [({"last": True}, "subfleet runs --last 1"),
                                            ({"mine": "session-1"}, "subfleet runs --mine")])
def test_c15_4_a_resolver_that_gives_up_names_its_own_listing(monkeypatch, capsys, options, check):
    code, _ = scripted_wait(monkeypatch, [unavailable(FileNotFoundError(2, "gone"))], ids=(),
                            reached=True, **options)
    assert code == 69
    assert capsys.readouterr().err.splitlines()[-1] == (
        f"subfleet wait: the job's state is unknown. Check with {check}")


@pytest.mark.parametrize("error, code", [
    (client_module.DaemonStopped(99999991, "T+"), 69),
    (ProtocolError("the daemon speaks protocol 9", Exit.OPERATIONAL), 1),
])
def test_c15_4_every_way_to_lose_the_daemon_says_the_state_is_unknown(monkeypatch, capsys, error, code):
    """Contact, then an end that is neither a restart nor an answer about the job."""
    monkeypatch.setattr(client_module, "paused_by", lambda pid: None)
    ended, polls = scripted_wait(monkeypatch, [STILL_RUNNING, error])
    assert ended == code and len(polls) == 2
    assert "state is unknown" in capsys.readouterr().err.splitlines()[-1]


def test_c15_4_a_raw_socket_error_ends_by_saying_the_state_is_unknown(monkeypatch, capsys):
    """The same order as every other early end: the error, then the line about the jobs."""
    code, _ = scripted_wait(monkeypatch, [STILL_RUNNING, OSError(55, "no buffer space")])
    error, unknown = capsys.readouterr().err.splitlines()
    assert code == 1 and "no buffer space" in error and "state is unknown" in unknown
    code, _ = scripted_wait(monkeypatch, [OSError(55, "no buffer space")])
    assert code == 1 and "state is unknown" not in capsys.readouterr().err


@pytest.mark.parametrize("late", [DaemonError(2, f"unknown job {JOB!r}", "check the id"), STILL_RUNNING],
                         ids=["refused", "running"])
def test_c15_4_an_answer_just_after_the_deadline_ends_the_outage(monkeypatch, capsys, late):
    """The answer is too late to change what the wait returns, but the daemon isn't silent."""
    replies = iter([STILL_RUNNING, unavailable(FileNotFoundError(2, "gone")), late])
    clock, polls = Clock(), []

    def call(op, args, *, timeout, **kwargs):
        reply = next(replies)
        polls.append(op)
        if len(polls) == 3:         # by count: a late STILL_RUNNING is also the first reply
            clock.now += timeout + 0.1
        if isinstance(reply, Exception):
            raise reply
        return reply

    monkeypatch.setattr(cli, "time", clock)
    monkeypatch.setattr(cli, "_client", lambda *a, **kw: SimpleNamespace(call=call))
    code = cli.wait_jobs(SimpleNamespace(json=True), (JOB,), timeout=20)
    out, err = capsys.readouterr()
    assert code == 124 and polls == ["wait"] * 3 and json.loads(out)["state"] == "running"
    assert "has not answered" not in err and "state is unknown" not in err


@pytest.mark.parametrize("reply, state", [
    ({"timeout": False, "jobs": [{"job_id": JOB, "state": "succeeded", "rc": 0}]}, "unknown"),
    (STILL_RUNNING, "running")], ids=["ended", "running"])
def test_c15_4_a_first_answer_after_the_deadline_keeps_only_what_it_said(monkeypatch, capsys, reply, state):
    """`running` is reported only if the late answer said so; of one that reports an end it would be false."""
    clock, polls = Clock(), []

    def call(op, args, *, timeout, **kwargs):
        polls.append(op)
        clock.now += timeout + 0.1
        return reply

    monkeypatch.setattr(cli, "time", clock)
    monkeypatch.setattr(cli, "_client", lambda *a, **kw: SimpleNamespace(call=call))
    code = cli.wait_jobs(SimpleNamespace(json=True), (JOB,), timeout=20)
    out, _ = capsys.readouterr()
    assert code == 124 and polls == ["wait"] and json.loads(out)["state"] == state


def test_c15_3_a_refused_wait_marks_the_results_it_printed(monkeypatch, capsys):
    """The daemon is up, so a wake would otherwise repeat a result the caller just read.
    When the daemon is gone there is nothing to ask."""
    offered = []
    monkeypatch.setattr(cli, "_offer_waited", lambda client, jobs: offered.append([j["job_id"] for j in jobs]))
    ended = {"timeout": True, "jobs": [{"job_id": JOBS[0], "state": "failed", "rc": 3},
                                       {"job_id": JOB, "state": "running"}]}
    code, _ = scripted_wait(monkeypatch, [ended, DaemonError(2, f"unknown job {JOB!r}", "check the id")],
                            ids=(JOB, JOBS[0]))
    assert code == 2 and offered == [[JOBS[0]]]
    code, _ = scripted_wait(monkeypatch, [ended, unavailable(FileNotFoundError(2, "gone"))], ids=(JOB, JOBS[0]))
    assert code == 69 and len(offered) == 1


@pytest.mark.parametrize("as_json", [False, True])
def test_c15_4_a_wait_that_gives_up_still_reports_the_jobs_that_ended(monkeypatch, capsys, as_json):
    """Two jobs, one known to have failed when the daemon goes for good. The wait
    reports that one, and calls only the other unknown."""
    other = JOBS[0]
    ended = {"job_id": other, "state": "failed", "rc": 3}
    code, _ = scripted_wait(monkeypatch, [
        {"timeout": True, "jobs": [ended, {"job_id": JOB, "state": "running"}]},
        unavailable(FileNotFoundError(2, "gone"))], ids=(JOB, other), json=as_json)
    out, err = capsys.readouterr()
    assert code == 69
    if as_json:
        assert json.loads(out.splitlines()[0])["job_id"] == other
    else:
        assert f"{other} FAILED rc=3" in err
    assert err.splitlines()[-1] == f"subfleet wait: the job's state is unknown. Check with subfleet runs show {JOB}"


def test_c15_4_a_refusal_after_an_outage_is_not_called_still_waiting(monkeypatch, capsys):
    """The daemon came back and refused the poll: it answered, so nothing is unknown,
    and the wait ends, so nothing is still waiting."""
    code, polls = scripted_wait(monkeypatch, [
        STILL_RUNNING, unavailable(FileNotFoundError(2, "gone")),
        DaemonError(2, f"unknown job {JOB!r}", "check the id")])
    err = capsys.readouterr().err
    assert code == 2 and len(polls) == 3
    assert "unknown job" in err and "still waiting" not in err and "state is unknown" not in err


def test_c15_4_refusal_diagnosis_uses_the_wait_deadline(monkeypatch, capsys):
    """The last lock probe consumes the remaining time after a busy answer."""
    clock, polls = Clock(), []

    def call(op, args, **kwargs):
        polls.append(op)
        if len(polls) == 1:
            raise busy_answer()
        raise unavailable(ConnectionRefusedError(61, "Connection refused"))

    probes = []

    def probe(*, deadline_at):
        probes.append(deadline_at)
        clock.now = deadline_at
        return False

    monkeypatch.setattr(cli, "time", clock)
    monkeypatch.setattr(cli, "_client", lambda *a, **kw: SimpleNamespace(
        call=call, lock_info=lambda: {"pid": 4000}, lock_holder_alive=probe))
    assert cli.wait_jobs(SimpleNamespace(), [JOB], timeout=1.0) == 124
    assert probes == [1.0] and polls == ["wait", "wait"] and clock.now == 1.0
    assert "restart window" not in capsys.readouterr().err


@pytest.mark.parametrize("overtaken", [False, True, None], ids=["same-daemon", "overtaken", "missing_identity"])
def test_c16_7_busy_is_the_answer_of_the_daemon_that_was_asked(monkeypatch, capsys, overtaken):
    """A daemon answers busy and stops, and its successor takes the lock before the wait
    reads it. The successor lives and never listens. Taken for the busy daemon's full
    backlog, its refusals held a wait with no `--timeout` for ever. The same daemon's
    backlog is still no outage, however long it lasts."""
    clock, holder, polls = Clock(), [None if overtaken is None else 4000], []

    def call(op, args, **kwargs):
        polls.append(op)
        clock.now += EPS
        assert clock.now < 400, "still asking a daemon that never listened"
        if len(polls) == 1:
            holder[0] = None if overtaken is None else holder[0] + overtaken
            raise busy_answer()
        if not overtaken and clock.now > 350:
            return {"jobs": [{"job_id": JOB, "state": "succeeded", "rc": 0}]}
        raise unavailable(ConnectionRefusedError(61, "Connection refused"))

    monkeypatch.setattr(cli, "time", clock)
    monkeypatch.setattr(cli, "_client", lambda *a, **kw: SimpleNamespace(
        call=call, lock_info=lambda: {"pid": holder[0]}, lock_holder_alive=lambda **kw: True))
    code = cli.wait_jobs(SimpleNamespace(), [JOB], timeout=None)
    err = capsys.readouterr().err
    outage = overtaken is not False
    assert code == (69 if outage else 0) and ("restart window" in err) == outage
    assert clock.now == pytest.approx(300, abs=2) if outage else clock.now > 350


class ModelDaemon:
    """The daemon a property run waits on: a script of failures and answers, then a
    tail repeated for ever, on a fake clock.

    Steps: `busy` (answered busy); `refused` (connect refused, the socket file
    there, the same process); `respawned` (a new process has written
    `daemon.lock` and does not listen yet: connect refused); `gone` (the socket
    unlinked); `lost` (taken, then no answer after the step's seconds, at most
    the budget); `timeout` (answered with nothing new); `swap` (answered, by a new
    process: a restart this wait never saw); `progress` (the next requested job
    ends, and the answer reports every requested job ended so far); and as tails
    `done` (every job ends and the answer says so) and `lost` for ever (a starved
    or wedged daemon). An answer that would come after the caller's transport
    budget is lost (C-16.3). Each call is logged as (time after it, kind,
    `daemon.lock` generation, whether every requested job has been reported).
    The look at a timed-out wait's jobs is not a poll, so it takes no step and is
    kept in `looks`: the `lost` and `gone` tails leave it unanswered.
    """

    def __init__(self, clock: Clock, script, tail: str, alive, outcomes, requested,
                 outsiders: bool):
        self.clock, self.script, self.tail, self.alive = clock, list(script), tail, alive
        self.outcomes = dict(zip(requested, outcomes))
        self.requested = list(requested)
        self.outsiders = outsiders
        self.ended: dict[str, dict] = {}
        self.reported: set[str] = set()
        self.generation = 0
        self.calls: list[tuple[str, dict, object, object]] = []
        self.log: list[tuple[float, str, int, bool]] = []
        self.tail_started: float | None = None
        self.looks: list[str] = []

    def lock_info(self) -> dict:
        return {"pid": 4000 + self.generation, "proc_start": "Sat Oct 10 09:00:00 2026"}

    def lock_holder_alive(self, *, deadline_at=None):
        return self.alive

    def _end(self, job_id: str) -> None:
        state, rc = self.outcomes[job_id]
        self.ended.setdefault(job_id, {"job_id": job_id, "state": state, "rc": rc})

    def _record(self, kind: str) -> None:
        self.log.append((self.clock.now, kind, self.generation,
                         all(job_id in self.reported for job_id in self.requested)))

    def call(self, op, args=None, *, timeout=None, retry_busy=None, request_id=""):
        args = dict(args or {})
        if op == "capabilities" or self.looks:
            return self._look(op, args, timeout, retry_busy)
        self.calls.append((op, args, retry_busy, timeout))
        index = len(self.log)
        if index < len(self.script):
            kind, seconds = self.script[index]
        else:
            if self.tail_started is None:
                self.tail_started = self.clock.now
            kind, seconds = self.tail, (POLL_BUDGET_S if self.tail == "lost" else 0.0)
        budget = float(timeout)
        if kind in ("respawned", "swap"):
            self.generation += 1
        if kind in ("busy", "refused", "respawned", "gone"):
            self.clock.now += min(EPS, budget)
            self._record(kind)
            if kind == "busy":
                raise busy_answer()
            raise unavailable(FileNotFoundError(2, "No such file or directory") if kind == "gone"
                              else ConnectionRefusedError(61, "Connection refused"))
        if kind == "progress":
            pending = [job_id for job_id in self.requested if job_id not in self.ended]
            if pending:
                self._end(pending[0])
        elif kind == "done":
            for job_id in self.requested:
                self._end(job_id)
        if kind in ("timeout", "swap"):
            seconds = min(seconds, float(args.get("deadline_s", WAIT_POLL_MAX_S)))
        if kind == "lost" or seconds >= budget:
            self.clock.now += min(seconds, budget)
            self._record("lost")
            raise ResponseLost(LOST, op=op, request_id=request_id)
        self.clock.now += seconds
        rows = [self.ended[job_id] for job_id in args.get("job_ids") or () if job_id in self.ended]
        self.reported.update(row["job_id"] for row in rows)
        self._record("answer")
        return {"jobs": [dict(row) for row in rows] + (OUTSIDERS if self.outsiders else []),
                "timeout": not rows}


    def _look(self, op, args, timeout, retry_busy):
        assert retry_busy is False and 0 < timeout <= cli.WAIT_LOOK_S
        self.looks.append(op)
        if self.tail == "gone":
            raise unavailable(FileNotFoundError(2, "No such file or directory"))
        if self.tail == "lost":
            self.clock.now += timeout
            raise ResponseLost(LOST, op=op)
        if op == "capabilities":
            return {"capabilities": []}
        if op == "list":
            assert args == {"running": True}
            return {"jobs": [{"job_id": job_id, "state": "running"} for job_id in self.requested
                             if job_id not in self.ended]}
        assert args["job_ids"] == sorted(set(args["job_ids"]) & set(self.ended))
        self.reported.update(args["job_ids"])
        return {"jobs": [dict(self.ended[job_id]) for job_id in args["job_ids"]], "timeout": False}


FAILED_CONNECT = {"refused": REFUSED, "respawned": REFUSED, "gone": GONE}


def reference(log, *, reached: bool, alive, timeout, window: float, hook: bool = False, elapsed=None) -> dict:
    """C-15.4 and C-16.7 restated, in three passes over what each poll got, apart
    from the loop's own branches: what the wait must have done, and every line
    about the daemon it must have printed (CLI only; the hook prints none).

    1. Each poll is an `answer` (busy or not), `cut` (a lost poll whose budget ran
       to `--timeout`: the wait's own end, never an outage), `absent` (a connect
       that failed before any daemon answered this wait, C-17.5), `backlog` (a
       connect refused right after a busy answer, the lock still naming that
       busy daemon, and alive, or unknown under `--timeout`; the hook asks only
       that the lock not say dead), or `fail`.
    2. An outage is a run of `fail`s with no `answer` between; it starts when its
       first fail failed. The CLI gives up at the window boundary even between
       polls. The hook checks on failures. A simultaneous timeout wins.
    3. The wait stops at the first `absent`, `cut`, give-up, or answer after which
       every requested job has been reported; or at `--timeout` between polls.
    """
    kinds, last_answer, busy_gen, seen = [], None, None, reached
    for _at, kind, generation, _complete in log:
        if timeout is not None and _at >= timeout and kind != "answer":
            kinds.append("cut")
        elif kind in ("answer", "busy"):
            kinds.append("answer")
            busy_gen, seen = (generation if kind == "busy" else None), True
        elif kind in FAILED_CONNECT and not seen:
            kinds.append("absent")
        elif (kind in ("refused", "respawned") and busy_gen is not None
              and (hook or generation == busy_gen)
              and (alive is not False if hook else
                   alive is True or (alive is None and timeout is not None))):
            kinds.append("backlog")
        else:
            kinds.append("fail")
            busy_gen, seen = None, True
    verdicts, start = [], None
    for (at, _kind, _generation, _complete), kind in zip(log, kinds):
        if kind == "answer":
            start = None
        if kind != "fail":
            verdicts.append(kind)
            continue
        start = at if start is None else start
        if not hook and (timeout is None or start + window < timeout) and (
                at >= start + window or len(verdicts) == len(log) - 1 and elapsed >= start + window):
            verdicts.append("give-up")
        elif at - start <= window:
            verdicts.append("fail")
        elif timeout is not None and at >= timeout and not hook:
            verdicts.append("timeout")
        else:
            verdicts.append("give-up")
    stop = next((index for index, (verdict, entry) in enumerate(zip(verdicts, log))
                 if verdict in ("absent", "cut", "give-up", "timeout")
                 or (verdict == "answer" and entry[3])), None)
    # The lines about the daemon, in order.
    lines, generation_then, answered_then, failing, busy_then = [], 0, 0.0, None, False
    for index, ((at, kind, generation, _complete), verdict) in enumerate(zip(log, verdicts)):
        if verdict == "answer":
            if failing is not None:
                lines.append("subfleet wait: daemon "
                             + ("restarted" if generation != generation_then else "answered again")
                             + "; still waiting")
            generation_then, answered_then, failing, busy_then = generation, at, None, kind == "busy"
        elif verdict in ("fail", "give-up", "timeout"):
            failing, busy_then = kind, False
        if verdict == "give-up":
            end = at if hook else elapsed
            lines.append(f"subfleet wait: the daemon has not answered for {end - answered_then:.0f}s, "
                         f"and the {window:g}s restart window from its first failed poll has passed")
        if verdict in ("give-up", "absent"):
            lines += ([f"subfleet: {LOST}"] if kind == "lost"
                      else [f"subfleet: {FAILED_CONNECT[kind]}", "  fix: subfleet daemon start"])
        if index == stop:
            break
    return {"verdicts": verdicts, "stop": stop, "lines": lines, "answered_then": answered_then,
            "failing": failing, "busy_then": busy_then}


def daemon_lines(err: str) -> list[str]:
    return [line for line in err.splitlines() if "daemon" in line]


STEP = st.one_of(
    st.tuples(st.sampled_from(("busy", "refused", "respawned", "gone")), st.just(0.0)),
    st.tuples(st.sampled_from(("lost", "timeout", "swap", "progress")),
              st.floats(0.0, 80.0, allow_nan=False, allow_infinity=False)),
)
OUTCOME = st.sampled_from([("succeeded", 0), ("failed", 1), ("failed", 3), ("cancelled", 130)])


def run_wait(script, tail, alive, outcomes, count, timeout, reached, window, outsiders):
    clock = Clock()
    requested = list(JOBS[:count])
    model = ModelDaemon(clock, script, tail, alive, outcomes, requested, outsiders)
    stderr = io.StringIO()
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(cli, "time", SimpleNamespace(monotonic=clock.monotonic, sleep=clock.sleep))
        patch.setattr(cli, "_client", lambda *a, **k: model)
        patch.setattr(client_module, "RESTART_WINDOW_S", window)
        # The pause's jitter, fixed, so two runs of one interleaving are one run (W4).
        patch.setattr(client_module, "random", SimpleNamespace(random=lambda: .5))
        args = SimpleNamespace(json=False)
        with contextlib.redirect_stderr(stderr):
            code = cli.wait_jobs(args, requested, timeout=timeout, reached=reached)
    return code, model, clock.now, stderr.getvalue()


@settings(max_examples=300, deadline=None, derandomize=True)
@given(script=st.lists(STEP, max_size=24), tail=st.sampled_from(("gone", "lost", "done")),
       alive=st.sampled_from((True, False, None)), outcomes=st.lists(OUTCOME, min_size=3, max_size=3),
       count=st.integers(1, 3), reached=st.booleans(),
       timeout=st.one_of(st.none(), st.floats(.5, 400.0, allow_nan=False)),
       window=st.sampled_from((.5, 3.0, 300.0)))
def test_c15_4_wait_invariants_over_every_interleaving(script, tail, alive, outcomes, count,
                                                       reached, timeout, window):
    code, model, elapsed, err = run_wait(script, tail, alive, outcomes, count, timeout,
                                         reached, window, outsiders=True)
    requested = model.requested
    expected = reference(model.log, reached=reached, alive=alive, timeout=timeout, window=window, elapsed=elapsed)
    verdicts, stop = expected["verdicts"], expected["stop"]
    last = len(model.log) - 1

    # W5: only reads, only for requested jobs, each poll handing busy back to the loop.
    for op, args, retry_busy, _budget in model.calls:
        assert op == "wait" and retry_busy is False
        assert set(args["job_ids"]) <= set(requested) and args["mine"] is None and not args["last"]
        assert 0 <= args["deadline_s"] <= WAIT_POLL_MAX_S
    if "still running" in err:
        assert "answer" in [kind for _at, kind, *_ in model.log]

    # W3: the wait stopped at the first poll the rule stops at, never before (it asked
    # again inside the window) and never after.
    assert stop is None or stop == last, (stop, last, verdicts)
    lines = list(expected["lines"])
    if stop is not None and verdicts[stop] in ("absent", "give-up"):
        assert code == int(Exit.DAEMON_UNAVAILABLE)
        if verdicts[stop] == "absent":
            assert stop == 0                                     # C-17.5: at once
        else:
            assert "jobs may still be running" in err
            assert "state is unknown" in err.splitlines()[-1] and "subfleet runs" in err.splitlines()[-1]
    else:
        # W1: once every requested job was answered, the exit is theirs; else 124.
        rows = [model.ended[job_id] for job_id in requested if job_id in model.reported]
        exits = [cli.exit_for_job(row, quiet=True) for row in rows]
        missing = [job_id for job_id in requested if job_id not in model.reported]
        assert code == (int(Exit.WAIT_TIMEOUT) if missing else max(exits)), (code, verdicts)
        if missing:
            # W2: 124 only once `--timeout` has passed; and then the closing lines.
            assert timeout is not None and elapsed >= timeout - 1e-9
            if expected["busy_then"]:
                lines.append(f"subfleet wait: the daemon was still busy ({BUSY}); the jobs are unaffected")
            if expected["failing"] is not None:
                reason = LOST if expected["failing"] == "lost" else FAILED_CONNECT[expected["failing"]]
                lines.append(f"subfleet wait: the daemon has not answered for "
                             f"{elapsed - expected['answered_then']:.0f}s ({reason})")
        else:
            assert model.looks or verdicts[last] == "answer" and model.log[last][3]
    # The look: once, by a wait out of time with several jobs left, and never in an
    # outage. After it no job that has ended is called running.
    assert model.looks in ([], ["capabilities"], ["capabilities", "list"], ["capabilities", "list", "wait"])
    if model.looks:
        assert elapsed >= timeout and count > 1 and expected["failing"] is None
    if count > 1:
        assert not [job_id for job_id in model.ended if f"{job_id} still running" in err], err
    if code == 0:
        assert all(model.ended.get(job_id, {}).get("state") == "succeeded" and job_id in model.reported
                   for job_id in requested)

    # W6, and the review of 2c1a0f0e (P2): every line about the daemon is one the rule
    # calls for. One reconnect line per outage an answer ended, "restarted" exactly
    # when `daemon.lock` names another process than at the answer before.
    assert daemon_lines(err) == lines, (daemon_lines(err), lines, verdicts)

    # W2: `--timeout` bounds every path.
    if timeout is not None:
        look = cli.WAIT_LOOK_S if model.looks else 0
        assert elapsed <= timeout + look + 1e-9, (elapsed, timeout)
    # W3: every outage is bounded, even if the next poll would have succeeded.
    end = None
    for (at, *_), verdict in zip(model.log, verdicts):
        if end is not None:
            assert at <= end + 1e-9
        if verdict == "answer":
            end = None
        elif verdict in ("fail", "give-up") and end is None:
            end = at + window
    if end is not None:
        assert elapsed <= end + 1e-9

    # W4: the outsiders the daemon mentioned changed nothing.
    alone = run_wait(script, tail, alive, outcomes, count, timeout, reached, window, outsiders=False)
    assert (alone[0], alone[1].log, alone[2], alone[3]) == (code, model.log, elapsed, err)


def run_hook(script, tail, alive, budget, window):
    clock = Clock()
    clock.now = 1000.0
    model = ModelDaemon(clock, script, tail, alive, [("succeeded", 0)], [JOBS[0]], outsiders=False)
    delivered = []
    stderr = io.StringIO()
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(hooks, "_deliver", lambda client, session, job, stderr, **kwargs: delivered.append(job) or 2)
        patch.setattr(client_module, "RESTART_WINDOW_S", window)
        patch.setattr(client_module, "random", SimpleNamespace(random=lambda: .5))
        code = hooks._wait_and_deliver(model, "s-1", JOBS[0], clock.now + budget, stderr=stderr,
                                       now=clock.monotonic, sleep=clock.sleep)
    return code, model, clock.now, delivered, stderr.getvalue()


@settings(max_examples=300, deadline=None, derandomize=True)
@given(script=st.lists(STEP, max_size=24), tail=st.sampled_from(("gone", "lost", "done")),
       alive=st.sampled_from((True, False, None)),
       budget=st.floats(1.0, 600.0, allow_nan=False), window=st.sampled_from((.5, 3.0, 300.0)))
def test_c15_4_hook_wait_invariants_over_every_interleaving(script, tail, alive, budget, window):
    """The PostToolUse hook's wait: delivered only once its job was answered ended;
    silent otherwise; it stops where the rule stops it and nowhere earlier; bounded
    by its poll deadline, leaving time to claim the notice. Only `wait` is sent."""
    code, model, clock_end, delivered, err = run_hook(script, tail, alive, budget, window)
    deadline = 1000.0 + budget - min(hooks._NOTICE_RESERVE_S, budget / 2)
    expected = reference(model.log, reached=True, alive=alive, timeout=None, window=window, hook=True)
    verdicts, stop, last = expected["verdicts"], expected["stop"], len(model.log) - 1
    for op, args, retry_busy, _transport in model.calls:
        assert op == "wait" and retry_busy is False and args["job_ids"] == [JOBS[0]]
    assert err == ""
    assert stop is None or stop == last, (stop, last, verdicts)
    if code == 2:
        assert delivered and delivered[0]["job_id"] in model.reported
        assert verdicts[last] == "answer" and model.log[last][3]
    else:
        assert code == 0 and not delivered
        # Silent: past the window at its last poll, or out of time between polls.
        assert (stop == last and verdicts[last] == "give-up") or clock_end >= deadline - 1e-9, verdicts
    assert clock_end <= deadline + EPS
