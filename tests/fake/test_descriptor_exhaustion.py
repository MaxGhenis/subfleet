"""C-16.6, C-16.7: a daemon with few descriptors, and more clients than it has, stays up and answers.

The incident (2026-09-24 and 2026-09-25): launchd started the daemon with a soft
limit of 256 descriptors; clients piled up behind 32 busy readers, `accept` raised
EMFILE, and the uncaught error ended the process. Here the real daemon runs as a
child whose soft and hard RLIMIT_NOFILE are both pinned low, so it cannot raise
them, and hundreds of concurrent clients (more than the limit) connect at once.
"""

from __future__ import annotations

from contextlib import suppress
import json
import re
import socket
import subprocess
import tempfile
import threading
import time
from pathlib import Path

import pytest

from subfleet import descriptors
from subfleet.client import SEND_MET_CLOSE_ERRNOS
from tests.fake.conftest import Harness


def open_fds(pid: int) -> int | None:
    """The child's open descriptors as lsof sees them from outside.

    Only rows whose FD column is a number count; lsof also lists the working
    directory, the executable and mapped files, which hold no descriptor.
    """
    try:
        out = subprocess.run(["/usr/sbin/lsof", "-n", "-P", "-p", str(pid)], capture_output=True,
                             text=True, timeout=10).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    rows = [line.split() for line in out.splitlines()[1:]]
    return sum(1 for row in rows if len(row) > 3 and row[3][:1].isdigit()) or None


def exchange(root: Path, message: dict | None, timeout: float) -> str:
    """One client: connect, maybe send, read one line. Says what happened, never raises."""
    sock = socket.socket(socket.AF_UNIX)
    sock.settimeout(timeout)
    try:
        try:
            sock.connect(str(root / "daemon.sock"))
        except OSError:
            return "connect-refused"          # the listen backlog was full for a moment
        if message is not None:
            try:
                sock.sendall((json.dumps(message) + "\n").encode())
            except OSError as exc:
                # Answered busy and closed before the request was read (C-16.7): the
                # send meets the close, on macOS now and then as ENOTCONN rather than
                # EPIPE (CI, 2026-09-25), and the answer is still there to read.
                if exc.errno not in SEND_MET_CLOSE_ERRNOS:
                    raise
        data = b""
        while not data.endswith(b"\n"):
            chunk = sock.recv(65536)
            if not chunk:
                return "closed" if not data else "partial"
            data += chunk
        answer = json.loads(data)
        if answer.get("ok"):
            return "answered"
        return "busy" if "busy" in answer["error"]["message"] else "error:" + answer["error"]["message"]
    except TimeoutError:
        return "silent"
    except OSError as exc:
        return f"oserror:{exc.errno}"
    finally:
        sock.close()


def logs(h: Harness) -> str:
    """The daemon's own log and the child's stdout and stderr."""
    path = h.root / "daemon.log"
    return (path.read_text(errors="replace") if path.exists() else "") + "\n" + h.log_text()


#: C-5.10's records that carry a failure's cause, traceback included: a worker's, the
#: control loop's and a request's. A traceback under any other line (an uncaught
#: exception, a thread's, an unraisable one's) is a crash.
CAUSE_RECORD = re.compile(r"^(worker \S+ failed: |control iteration failed: |request \S+ failed: )")
#: What running out of descriptors raises: the kernel's EMFILE, or SQLite's open
#: failure, which carries no errno. The store's database exists throughout the test,
#: so SQLite cannot open it only for want of a descriptor.
EXHAUSTION = ("OSError: [Errno 24] Too many open files",
              "sqlite3.OperationalError: unable to open database file")
CHAINED = ("The above exception was the direct cause of the following exception:",
           "During handling of the above exception, another exception occurred:")


def stray_tracebacks(text: str) -> list[tuple[str, str]]:
    """Report the owner and the offending exception or group line.

    Only plain tracebacks from C-5.10 cause records of descriptor exhaustion pass.
    A chained traceback keeps the owner of its first traceback. Every exception in
    the chain must be exhaustion.
    """
    lines = text.splitlines()
    nonblank = [i for i, line in enumerate(lines) if line.strip()]
    stray, owner = [], ""
    checked = -1
    for pos, at in enumerate(nonblank):
        if at <= checked:
            continue
        line = lines[at]
        chained = pos > 0 and lines[nonblank[pos - 1]] in CHAINED
        grouped = line.lstrip(" \t+|") == "Exception Group Traceback (most recent call last):"
        # CPython omits the heading for an unraised group. Match the margin
        # and exception count, so source lines starting with operators pass.
        if grouped or re.match(r"^[ \t]*\| .*\(\d+ sub-exceptions?\)$", line):
            if not chained:
                owner = lines[at - 1] if at else ""
            stray.append((owner, line))
            checked = at
            while checked + 1 < len(lines) and re.match(r"^[ \t]*[+|][ -]", lines[checked + 1]):
                checked += 1
            continue
        if line == "Traceback (most recent call last):":
            checked = next((i for i in range(at + 1, len(lines))
                            if not lines[i].startswith((" ", "\t"))), len(lines))
        elif chained or (pos + 1 < len(nonblank) and lines[nonblank[pos + 1]] in CHAINED):
            # A plain cause may also have been printed without a traceback.
            checked = at
        else:
            continue
        if not chained:
            owner = lines[at - 1] if at else ""
        raised = lines[checked] if checked < len(lines) else ""
        if not (CAUSE_RECORD.match(owner) and raised.startswith(EXHAUSTION)):
            stray.append((owner, raised))
    return stray


@pytest.fixture
def harness(process_inspection_available):
    # This test process opens hundreds of sockets too; give it room first.
    descriptors.raise_open_file_limit(4096)
    with tempfile.TemporaryDirectory(prefix="sfx-", dir="/tmp") as directory:
        h = Harness(Path(directory))
        try:
            yield h
        finally:
            h.close()


def storm(root: Path, *, clients: int, kinds: dict, timeout: float) -> list[str]:
    """Start `clients` concurrent clients, round-robin over `kinds`, and collect every outcome."""
    outcomes: list[str] = []
    lock = threading.Lock()
    gate = threading.Barrier(clients)
    names = list(kinds)

    def run(index: int) -> None:
        name = names[index % len(names)]
        with suppress(threading.BrokenBarrierError):
            gate.wait(10)
        result = exchange(root, kinds[name], timeout)
        with lock:
            outcomes.append(f"{name}:{result}")
    threads = [threading.Thread(target=run, args=(i,)) for i in range(clients)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout + 30)
    return outcomes


def test_c16_7_more_clients_than_descriptors_get_answers_and_the_daemon_stays_up(harness):
    """C-16.6, C-16.7: with 128 descriptors and 300 concurrent clients, every client that
    connects is answered or refused at once, the job still runs, and the daemon recovers."""
    h = harness.start("--connection-idle-s", "2", open_files=128)
    pid = h.process.pid
    first = h.call("daemon.status")
    status = first["descriptors"]
    assert status["soft_limit"] == 128 and status["hard_limit"] == 128     # pinned: no raise possible
    assert status["max_connections"] == descriptors.max_connections(128) == 32
    baseline, pooled = status["open"], first["read_pool"]["open"]
    job = h.submit(delay_s=4)
    peak = []
    sampling = threading.Event()

    def sample():
        while not sampling.is_set():
            if (count := open_fds(pid)) is not None:
                peak.append(count)
            sampling.wait(.25)
    sampler = threading.Thread(target=sample)
    sampler.start()
    try:
        outcomes = storm(h.root, clients=300, timeout=20, kinds={
            "wait": {"v": 1, "id": "w", "op": "wait", "args": {"job_ids": [job], "deadline_s": 30}},
            "ping": {"v": 1, "id": "p", "op": "ping", "args": {}},
            "idle": None,                                  # connects and never sends a byte
        })
    finally:
        sampling.set()
        sampler.join()
    assert h.process.poll() is None, logs(h)
    tally: dict[str, int] = {}
    for outcome in outcomes:
        tally[outcome] = tally.get(outcome, 0) + 1
    # Nobody was left hanging: every client that connected got a line, or (idle) was closed.
    unanswered = {k: v for k, v in tally.items()
                  if not k.endswith((":answered", ":busy", ":connect-refused")) and k != "idle:closed"}
    print("outcomes:", tally, "peak descriptors (lsof):", max(peak, default=None))
    assert not unanswered, tally
    assert tally.get("ping:busy", 0) + tally.get("wait:busy", 0) + tally.get("idle:busy", 0) > 0, tally
    assert tally.get("wait:answered", 0) > 0 and tally.get("ping:answered", 0) > 0, tally
    # Within its own budget, not merely under the kernel's limit (which cannot be passed):
    # the connections it held plus the reserve for its own work (C-16.7).
    budget = descriptors.max_connections(128) + descriptors.DESCRIPTOR_RESERVE
    assert max(peak, default=0) <= budget, (peak, budget)
    # The job ran to success beside the storm: the reserve kept descriptors for the daemon's own work.
    assert h.finished(job)["state"] == "succeeded"
    counts = h.call("daemon.status")["descriptors"]
    assert counts["refused"] > 0 and counts["idle_closed"] > 0 and counts["accept_failures"] == 0, counts
    assert h.call("ping")["pong"] is True
    # Back to where it started: no descriptor outlived the storm (C-16.7), apart from
    # what the store's read pool (C-3.7) opened under the load and keeps, two for
    # each read connection (the database and its WAL), and a mirror pass's lock and
    # the file it copies (C-23.28), which the timers may be running.
    def settled():
        now = h.call("daemon.status")
        grown = max(0, now["read_pool"]["open"] - pooled)
        return (now["descriptors"]["connections"] <= 1
                and now["descriptors"]["open"] <= baseline + 4 + 2 * grown + 2)
    h.until(settled, timeout=10)
    assert "Traceback" not in logs(h)


def test_c16_6_emfile_from_accept_is_waited_out_under_a_real_kernel_limit(harness):
    """C-16.6: with the cap set above what 64 descriptors allow, `accept` really fails
    with EMFILE; the daemon waits it out, closes the idle connections, and answers again.

    On macOS the kernel drops the connection whose `accept` failed, so that client
    reads end of stream: surviving EMFILE protects the process and the next client,
    and C-16.7's cap is what keeps a client from meeting it at all."""
    h = harness.start("--connection-idle-s", "3", "--max-connections", "500", open_files=64)
    pid = h.process.pid
    held = []
    deadline = time.monotonic() + 15
    # Connect in small bursts, so the accept loop keeps up until descriptors run out;
    # on macOS a full listen backlog refuses a connect at once.
    while "accept failed: EMFILE" not in logs(h) and time.monotonic() < deadline:
        for _ in range(8):
            sock = socket.socket(socket.AF_UNIX)
            sock.settimeout(10)
            try:
                sock.connect(str(h.root / "daemon.sock"))
            except OSError:
                sock.close()
                continue
            held.append(sock)
        time.sleep(.05)
    assert "accept failed: EMFILE" in logs(h), (len(held), logs(h))
    assert len(held) > 40                               # the daemon held what 64 descriptors allow
    assert h.process.poll() is None, logs(h)
    # Idle connections are closed after 3 s, which frees descriptors for the backlog.
    closed = 0
    for sock in held:
        with suppress(OSError):
            if sock.recv(1) == b"":
                closed += 1
        sock.close()
    assert closed == len(held)                          # every one was closed or dropped, none hangs
    assert h.until(lambda: exchange(h.root, {"v": 1, "id": "p", "op": "ping", "args": {}}, 5) == "answered",
                   timeout=20)
    assert "accept recovered after" in logs(h)          # logged at the first accept that succeeds
    assert h.process.poll() is None
    counts = h.call("daemon.status")["descriptors"]
    assert counts["accept_failures"] > 0 and counts["idle_closed"] > 0, counts
    # The limit starves the daemon's own work too, which C-16.7's storm test above does
    # not: a worker that cannot open the store then logs its cause, traceback included
    # (C-5.10). Only such a traceback may appear; any other is a crash.
    assert not stray_tracebacks(logs(h)), logs(h)


#: The worker record CI logged under the kernel limit at 7fd1546d1 (run 46175783856,
#: Python 3.12 shard 3/7), frames shortened.
CI_CAUSE = """accept failed: EMFILE (6 in a row, 47 connections open, 64 descriptors, next try in 0.5 s)
worker admission failed: OperationalError (1 in a row, next try in 0.5 s)
Traceback (most recent call last):
  File "subfleet/daemon.py", line 5773, in done
  File "subfleet/store.py", line 698, in _open_reader
sqlite3.OperationalError: unable to open database file
client connections: 1 idle connections closed so far (48 of 500 held)
accept recovered after 6 failures
"""


def test_c16_6_only_a_cause_record_of_exhaustion_may_carry_a_traceback():
    """The kernel-limit test's log check, read on texts: C-5.10's cause record of a
    descriptor shortfall passes, and every other traceback is reported."""
    assert stray_tracebacks(CI_CAUSE) == []
    assert stray_tracebacks("accept failed: EMFILE\naccept recovered after 3 failures\n") == []
    chained = CI_CAUSE.replace("sqlite3.OperationalError: unable to open database file\n",
                               "OSError: [Errno 24] Too many open files\n\n" + CHAINED[0] + "\n\n"
                               "Traceback (most recent call last):\n  File \"x.py\", line 1, in f\n"
                               "sqlite3.OperationalError: unable to open database file\n")
    assert stray_tracebacks(chained) == []
    # A thread that died, whatever it raised, is a crash.
    thread = CI_CAUSE.replace("worker admission failed: OperationalError (1 in a row, next try in 0.5 s)",
                              "Exception in thread lookups_0")
    assert stray_tracebacks(thread) == [("Exception in thread lookups_0",
                                         "sqlite3.OperationalError: unable to open database file")]
    uncaught = "uncaught exception\nTraceback (most recent call last):\n  File \"x.py\", line 1\nOSError: [Errno 24] Too many open files\n"
    assert len(stray_tracebacks(uncaught)) == 1
    # A cause record of anything but exhaustion is reported, and so is one chained to it.
    other = CI_CAUSE.replace("sqlite3.OperationalError: unable to open database file",
                             "sqlite3.OperationalError: database is locked")
    assert stray_tracebacks(other) == [("worker admission failed: OperationalError (1 in a row, next try in 0.5 s)",
                                        "sqlite3.OperationalError: database is locked")]
    mixed = chained.replace("line 1, in f\nsqlite3.OperationalError: unable to open database file",
                            "line 1, in f\nKeyError: 'job'")
    assert stray_tracebacks(mixed) == [("worker admission failed: OperationalError (1 in a row, next try in 0.5 s)",
                                        "KeyError: 'job'")]
    # A traceback with no line before it has no owner.
    assert len(stray_tracebacks("Traceback (most recent call last):\nOSError: [Errno 24] Too many open files\n")) == 1


def test_c16_6_grouped_traceback_is_rejected_under_a_cause_record():
    owner = "worker admission failed: ExceptionGroup (1 in a row, next try in 0.5 s)"
    heading = "  + Exception Group Traceback (most recent call last):"
    grouped = f"""{owner}
{heading}
  |   File "nonexistent_fixture.py", line 1, in run
  | ExceptionGroup: descriptor exhaustion (1 sub-exception)
  +-+---------------- 1 ----------------
    | OSError: [Errno 24] Too many open files
    +------------------------------------
"""
    assert stray_tracebacks(grouped) == [(owner, heading)]


@pytest.mark.parametrize("separator", CHAINED)
@pytest.mark.parametrize("cause", [
    "KeyError: 'nonexistent-job'",
    """  | ExceptionGroup: x (1 sub-exception)
  +-+---------------- 1 ----------------
    | KeyError: 'nonexistent-job'
    +------------------------------------""",
])
def test_c16_6_unraised_cause_cannot_borrow_an_earlier_exhaustion_record(separator, cause):
    owner = "worker admission failed: OSError (1 in a row, next try in 0.5 s)"
    tail = f"\n\n{separator}\n\nTraceback (most recent call last):\n{EXHAUSTION[0]}\n"
    assert stray_tracebacks(CI_CAUSE + f"{owner}\n{cause}" + tail) == [(owner, cause.splitlines()[0])]
    assert stray_tracebacks(CI_CAUSE + f"{owner}\n{EXHAUSTION[1]}" + tail) == []
    assert stray_tracebacks(CI_CAUSE + f"uncaught\n{EXHAUSTION[1]}" + tail)
