"""Waits that a paused test process cannot run out (2026-09-27).

Max's Mac runs `com.maxghenis.clamshell-guard`, which SIGSTOPs command-line
processes using 20% CPU or more while the lid is closed on battery, and
SIGCONTs them when the lid opens or power returns. On 2026-09-27 pytest runs
and the subfleet daemon sat stopped (state T) for 30 minutes to 5 hours. A
wait bounded by elapsed real time fails the moment such a process resumes,
although nothing it waited on was late: `thread.join(timeout=10)` returns at
once with the thread alive, `Popen.wait(timeout=3)` raises, a `monotonic()`
deadline has passed.

Every wait here is charged only for time this process could run. A heartbeat
thread wakes every `TICK_S`. A wake-up more than `STALL_S` late, during which
the process used no CPU, means the whole process was stopped (or not
scheduled). No wait is charged for that time. A wake-up that is late because
another thread held the CPU (the GIL, a busy loop) shows that CPU time and is
charged. So a suspension of any length costs a wait at most one heartbeat,
`STALL_S + TICK_S`, never its whole budget. A genuine hang still fails: a hung
waiter keeps running, so every slice of its wait is charged.

A wait may also watch other processes, such as a harness daemon and its
descendants. Time during which a watched process was seen stopped on two
samples `WATCH_S` apart is not charged either, so a stopped daemon costs a
wait at most one sample. Watching is opt-in: never watch a process the test
stops on purpose, because a wait on it could then never run out.

The clocks and `sleep` are bound at import, so a test that monkeypatches
`time.monotonic` or `time.sleep` (for example `test_guard_trust` and
`test_procs`) cannot move them.
"""

from __future__ import annotations

from collections import deque
from contextlib import suppress
import ctypes
import ctypes.util
import os
from pathlib import Path
import queue as queue_module
import socket
import struct
import subprocess
import sys
import threading
from time import monotonic as _monotonic, process_time as _process_time, sleep as _sleep
from typing import Any, Callable, Iterable

#: How often the heartbeat wakes.
TICK_S = 0.02
#: A wake-up later than this is a candidate pause. Below it, late wake-ups are
#: ordinary scheduling and are always charged.
STALL_S = 0.1
#: The longest single blocking step a wait takes before looking at its budget.
SLICE_S = 0.05
#: How often a wait samples the processes it watches.
WATCH_S = 0.1
#: The most stopped time of watched processes one wait forgives, so a wait on a
#: process stopped for good still ends. clamshell-guard's log for 2026-09-27
#: has processes paused at 09:46 and resumed at 14:56, 5 h 10 min.
WATCH_LIMIT_S = 6 * 3600.0

#: Stands for "the helper's own default" where `watch=None` means "watch nothing".
DEFAULT = object()


class WaitTimeout(AssertionError):
    """A wait used its whole budget of running time. It is an AssertionError, as the
    harness `until` helpers' timeouts always were, so pytest reports a failure."""


# --- where running time went ------------------------------------------------------

def pause_in_tick(gap: float, cpu: float) -> float:
    """Seconds of one heartbeat interval the process did not run.

    `gap` is the real time between two wake-ups that were `TICK_S` apart, and
    `cpu` is the process CPU time used in between. An interval no longer than
    `STALL_S` is ordinary scheduling: all of it is charged. Beyond that, the part
    of the lateness that no thread of this process spent on a CPU was a pause.
    """
    if gap <= STALL_S:
        return 0.0
    return max(0.0, gap - TICK_S - cpu)


class Pauses:
    """The intervals in which this process did not run, in the order they ended.

    Each interval `(start, end, unrun)` says `unrun` of its `end - start` seconds
    were a pause. A window that covers part of an interval is credited that
    fraction of `unrun`, so `unrun(a, b)` never exceeds `b - a`.
    """

    def __init__(self, limit: int = 100_000):
        self._lock = threading.Lock()
        self._items: deque[tuple[float, float, float]] = deque(maxlen=limit)

    def add(self, start: float, end: float, unrun: float) -> None:
        if end > start and unrun > 0:
            with self._lock:
                self._items.append((start, end, min(unrun, end - start)))

    def unrun(self, start: float, end: float) -> float:
        """Seconds of `[start, end]` in which this process did not run."""
        if end <= start:
            return 0.0
        total = 0.0
        with self._lock:
            for low, high, unrun in reversed(self._items):
                if high <= start:
                    break
                overlap = min(high, end) - max(low, start)
                if overlap > 0:
                    total += unrun * overlap / (high - low)
        return min(total, end - start)


class _Heartbeat:
    """One daemon thread per process that records `Pauses` as it notices them."""

    def __init__(self):
        self._reset()

    def _reset(self) -> None:
        self.pauses = Pauses()
        self.beat = _monotonic()              # when the last heartbeat finished
        self.pid = os.getpid()
        self._thread: threading.Thread | None = None
        self._start_lock = threading.Lock()

    def ensure(self) -> None:
        if self.pid != os.getpid():           # a forked child without the thread
            self._reset()
        thread = self._thread
        if thread is not None and thread.is_alive():
            return
        with self._start_lock:
            if self._thread is None or not self._thread.is_alive():
                self.beat = _monotonic()
                self._thread = threading.Thread(target=self._run, name="suspension-heartbeat",
                                                daemon=True)
                self._thread.start()

    def _run(self) -> None:
        before, used = _monotonic(), _process_time()
        while True:
            _sleep(TICK_S)
            now, cpu = _monotonic(), _process_time()
            unrun = pause_in_tick(now - before, cpu - used)
            if unrun:
                self.pauses.add(before + TICK_S, now, unrun)
            self.beat = now                   # only after the pause is on record
            before, used = now, cpu

    def settle(self, until: float) -> None:
        """Return once every pause that ended by `until` is on record.

        The heartbeat and the waiter resume together; this keeps a waiter from
        judging its budget before the heartbeat has noted the pause.
        """
        self.ensure()
        while self.beat < until and self._thread is not None and self._thread.is_alive():
            _sleep(TICK_S / 4)


_HEARTBEAT = _Heartbeat()


def unrun(start: float, end: float) -> float:
    """Seconds between two `time.monotonic()` readings this process was not running."""
    _HEARTBEAT.settle(end)
    return _HEARTBEAT.pauses.unrun(start, end)


# --- watching other processes ---------------------------------------------------

class _ProcessTable:
    """Children and stopped-state of processes, without forking `ps` on each sample."""

    SSTOP = 4                 # macOS <sys/proc.h>
    BSDINFO, BSDINFO_SIZE = 3, 136   # PROC_PIDTBSDINFO, sizeof(struct proc_bsdinfo)

    def __init__(self):
        self._lib = None
        if sys.platform == "darwin":
            with suppress(OSError, AttributeError):
                lib = ctypes.CDLL(ctypes.util.find_library("proc") or "/usr/lib/libproc.dylib")
                lib.proc_listchildpids.argtypes = [ctypes.c_int, ctypes.c_void_p, ctypes.c_int]
                lib.proc_pidinfo.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_uint64,
                                             ctypes.c_void_p, ctypes.c_int]
                self._lib = lib

    def children(self, pid: int) -> list[int]:
        if self._lib is not None:
            buffer = (ctypes.c_int * 1024)()
            count = self._lib.proc_listchildpids(pid, buffer, ctypes.sizeof(buffer))
            return [child for child in buffer[:max(count, 0)] if child > 0]
        if Path("/proc/self/stat").exists():
            found = []
            for entry in Path("/proc").iterdir():
                if entry.name.isdigit():
                    with suppress(OSError, ValueError, IndexError):
                        fields = (entry / "stat").read_text().rpartition(")")[2].split()
                        if int(fields[1]) == pid:
                            found.append(int(entry.name))
            return found
        return []

    def stopped(self, pid: int) -> bool:
        if self._lib is not None:
            buffer = ctypes.create_string_buffer(self.BSDINFO_SIZE)
            if self._lib.proc_pidinfo(pid, self.BSDINFO, 0, buffer, self.BSDINFO_SIZE) != self.BSDINFO_SIZE:
                return False                  # gone, or not ours to read
            return struct.unpack_from("<II", buffer.raw)[1] == self.SSTOP
        with suppress(OSError, IndexError):
            state = Path(f"/proc/{pid}/stat").read_text().rpartition(")")[2].split()[0]
            return state in {"T", "t"}
        return False

    def any_stopped(self, roots: Iterable[int]) -> bool:
        """Whether any root, or any of its descendants, is stopped now."""
        seen: set[int] = set()
        pending = [pid for pid in roots if pid and pid > 0]
        while pending:
            pid = pending.pop()
            if pid in seen:
                continue
            seen.add(pid)
            if self.stopped(pid):
                return True
            pending.extend(self.children(pid))
        return False


PROCESSES = _ProcessTable()

Watch = Any   # None, a pid, a Popen, an iterable of those, or a callable returning them


def _roots(watch: Watch) -> list[int]:
    if watch is None or watch is False or watch is DEFAULT:
        return []
    if watch is True:
        raise TypeError("watch=True names no process: pass the pid, Popen or a callable")
    if callable(watch) and not isinstance(watch, subprocess.Popen):
        return _roots(watch())
    if isinstance(watch, int):
        return [watch]
    if isinstance(watch, subprocess.Popen):
        return [watch.pid] if watch.returncode is None else []
    return [pid for item in watch for pid in _roots(item)]


# --- the budget -----------------------------------------------------------------

class Budget:
    """`seconds` of this process's running time, from now.

    Time the process spent stopped is not charged (see the module docstring),
    nor is time a watched process was seen stopped. A genuine hang is charged
    in full and so still runs the budget out.
    """

    def __init__(self, seconds: float, *, watch: Watch = None):
        _HEARTBEAT.ensure()
        self.seconds = seconds
        self.start = _monotonic()
        self._watch = watch
        self._watched_unrun = 0.0
        self._sampled_at = self.start
        self._stopped_before = False

    def _sample(self, now: float) -> None:
        if self._watch is None or self._watch is False or now - self._sampled_at < WATCH_S:
            return
        stopped = PROCESSES.any_stopped(_roots(self._watch))
        if stopped and self._stopped_before:
            span = now - self._sampled_at
            # A pause of this process in the same span is credited already.
            self._watched_unrun = min(WATCH_LIMIT_S, self._watched_unrun + max(
                0.0, span - _HEARTBEAT.pauses.unrun(self._sampled_at, now)))
        self._sampled_at, self._stopped_before = now, stopped

    def spent(self) -> float:
        """Running seconds charged so far."""
        now = _monotonic()
        self._sample(now)
        charged = now - self.start - _HEARTBEAT.pauses.unrun(self.start, now) - self._watched_unrun
        return max(0.0, charged)

    def remaining(self) -> float:
        return max(0.0, self.seconds - self.spent())

    def expired(self) -> bool:
        if self.spent() < self.seconds:
            return False
        _HEARTBEAT.settle(_monotonic())       # a pause that just ended may not be on record
        return self.spent() >= self.seconds

    def slice(self, longest: float = SLICE_S) -> float:
        """How long the next blocking step may take."""
        return max(0.001, min(longest, self.remaining()))


class Stopwatch:
    """Running seconds since it was made: `elapsed = Stopwatch(); ...; elapsed()`.

    For upper bounds on how long something took, which a pause would otherwise break.
    """

    def __init__(self):
        _HEARTBEAT.ensure()
        self.start = _monotonic()

    def __call__(self) -> float:
        now = _monotonic()
        return max(0.0, now - self.start - unrun(self.start, now))


class RunningTime:
    """A stand-in for the `time` module whose `monotonic()` leaves out pauses.

    Patch it over the module a test drives in-process, when that code's own real
    time deadline is not what the test is about:
    `monkeypatch.setattr(daemon_module, "time", waits.RunningTime())`. Every
    other attribute is the real `time` module's.
    """

    def __init__(self):
        import time
        self._time = time
        _HEARTBEAT.ensure()
        self._origin = self._last_real = _monotonic()
        self._last = self._origin
        self._lock = threading.Lock()

    def monotonic(self) -> float:
        now = _monotonic()
        with self._lock:
            if now - self._last_real > STALL_S:
                _HEARTBEAT.settle(now)        # a pause may have just ended
            self._last_real = now
            value = now - _HEARTBEAT.pauses.unrun(self._origin, now)
            self._last = max(self._last, value)
            return self._last

    def __getattr__(self, name: str) -> Any:
        return getattr(self._time, name)


# --- waits ----------------------------------------------------------------------

def until(predicate: Callable[[], Any], timeout: float, *, interval: float = .015,
          watch: Watch = None, describe: Callable[[], str] | None = None) -> Any:
    """Poll `predicate` until it returns something truthy, and return that.

    Raises `WaitTimeout` after `timeout` seconds of running time.
    """
    budget = Budget(timeout, watch=watch)
    while True:
        value = predicate()
        if value:
            return value
        if budget.expired():
            detail = describe() if describe is not None else ""
            raise WaitTimeout(f"condition timed out after {timeout}s\n{detail}".rstrip("\n"))
        _sleep(budget.slice(interval))


def sleep(seconds: float) -> None:
    """Sleep for `seconds` of running time: a pause does not count toward it."""
    budget = Budget(seconds)
    while not budget.expired():
        _sleep(budget.slice())


def join(thread: threading.Thread, timeout: float) -> bool:
    """`thread.join(timeout)` in slices; True once the thread has finished."""
    budget = Budget(timeout)
    while True:
        thread.join(budget.slice())
        if not thread.is_alive():
            return True
        if budget.expired():
            return False


def wait_event(event: threading.Event, timeout: float) -> bool:
    """`event.wait(timeout)` in slices; True once the event is set."""
    budget = Budget(timeout)
    while True:
        if event.wait(budget.slice()):
            return True
        if budget.expired():
            return event.is_set()


def get(source: queue_module.Queue, timeout: float) -> Any:
    """`source.get(timeout=timeout)` in slices; raises `queue.Empty` when it runs out."""
    budget = Budget(timeout)
    while True:
        try:
            return source.get(timeout=budget.slice())
        except queue_module.Empty:
            if budget.expired():
                raise


def wait_process(process: subprocess.Popen, timeout: float, *, watch: Watch = None) -> int:
    """`process.wait(timeout)` in slices; raises `subprocess.TimeoutExpired` when it
    runs out. Pass `watch=process` to also leave out time the process sat stopped."""
    budget = Budget(timeout, watch=watch)
    while True:
        try:
            return process.wait(budget.slice())
        except subprocess.TimeoutExpired as exc:
            if budget.expired():
                exc.timeout = timeout
                raise


def communicate(process: subprocess.Popen, input: Any = None, *, timeout: float,
                watch: Watch = None) -> tuple[Any, Any]:
    """`process.communicate(input, timeout)` in slices. Raises
    `subprocess.TimeoutExpired`, carrying the output read so far, when it runs
    out; as with `Popen.communicate`, a retry loses no output."""
    budget = Budget(timeout, watch=watch)
    while True:
        try:
            return process.communicate(input, timeout=budget.slice(.1))
        except subprocess.TimeoutExpired as exc:
            input = None                      # sent already; a retry must not send it again
            if budget.expired():
                exc.timeout = timeout
                raise


def run(*popenargs: Any, timeout: float, input: Any = None, capture_output: bool = False,
        check: bool = False, watch: Watch = None, **kwargs: Any) -> subprocess.CompletedProcess:
    """`subprocess.run` whose `timeout` is running time. The child is watched
    (its stopped time is not charged) unless `watch=False`; `watch` may add others."""
    if input is not None:
        if kwargs.get("stdin") is not None:
            raise ValueError("stdin and input arguments may not both be used.")
        kwargs["stdin"] = subprocess.PIPE
    if capture_output:
        if kwargs.get("stdout") is not None or kwargs.get("stderr") is not None:
            raise ValueError("stdout and stderr arguments may not be used with capture_output.")
        kwargs["stdout"] = kwargs["stderr"] = subprocess.PIPE
    with subprocess.Popen(*popenargs, **kwargs) as process:
        watched = False if watch is False else [process, *([] if watch is None else [watch])]
        try:
            stdout, stderr = communicate(process, input, timeout=timeout, watch=watched)
        except subprocess.TimeoutExpired:
            # As `subprocess.run` does on POSIX: the exception already carries
            # the output read so far.
            process.kill()
            process.wait()
            raise
        except BaseException:
            process.kill()
            raise
        code = process.poll()
        if check and code:
            raise subprocess.CalledProcessError(code, process.args, output=stdout, stderr=stderr)
    return subprocess.CompletedProcess(process.args, code, stdout, stderr)


def recv_line(sock: socket.socket, timeout: float, *, watch: Watch = None) -> bytes:
    """One line from `sock`, like `sock.makefile("rb").readline()` bounded by
    running time: through the newline, or what arrived before the peer closed.
    Raises `TimeoutError` when the budget runs out."""
    budget = Budget(timeout, watch=watch)
    data = bytearray()
    while b"\n" not in data:
        sock.settimeout(budget.slice())
        try:
            chunk = sock.recv(65536)
        except TimeoutError:
            if budget.expired():
                raise TimeoutError(f"no line within {timeout}s of running time") from None
            continue
        if not chunk:
            break
        data += chunk
    line, newline, _ = bytes(data).partition(b"\n")
    return line + newline
