"""Pause processes the way clamshell-guard does, to test the waits in tests/waits.py.

`Suspender` starts a helper process that, on request, sends SIGSTOP to a set of
pids (this test process by default), sleeps, and sends SIGCONT. The helper
runs in its own session and always sends SIGCONT on its way out, so a test
that fails mid-pause does not leave its process stopped.

Loaded as a plugin (`uv run pytest -p tests.suspend --suspend-for 11 ...`) it
pauses the whole run, to look for waits that a pause still breaks. The pause
comes a fixed time into each test's call (`--suspend-at`), or every
`--suspend-every` seconds throughout the run. `--suspend-tree` pauses pytest's
descendants with it (daemons, providers, CLIs), as the guard does when they
are all busy; without it only pytest stops, as when it alone is busy.
"""

from __future__ import annotations

from contextlib import suppress
import os
import subprocess
import sys
from typing import Iterable

import pytest

HELPER = r'''
import os, select, signal, sys, time

roots = [int(pid) for pid in sys.argv[1].split(",")]
tree = sys.argv[-1] == "tree"
pids = list(roots)

def descendants():
    import subprocess
    table = subprocess.run(["/bin/ps", "-axo", "pid=,ppid="], capture_output=True, text=True).stdout
    children = {}
    for line in table.splitlines():
        pid, ppid = map(int, line.split())
        children.setdefault(ppid, []).append(pid)
    found, pending = [], list(roots)
    while pending:
        pid = pending.pop()
        found.append(pid)
        pending.extend(child for child in children.get(pid, []) if child != os.getpid())
    return found

def signal_all(number):
    for pid in sorted(set(pids)):    # clamshell-guard resumes in pid order
        try:
            os.kill(pid, number)
        except ProcessLookupError:
            pass

def pause(duration):
    global pids
    pids = descendants() if tree else list(roots)
    signal_all(signal.SIGSTOP)
    started = time.monotonic()
    try:
        time.sleep(duration)
    finally:
        signal_all(signal.SIGCONT)
    return time.monotonic() - started

print("ready", flush=True)
try:
    if sys.argv[2] == "every":
        every, duration = float(sys.argv[3]), float(sys.argv[4])
        while not select.select([sys.stdin], [], [], every)[0]:   # stdin closes at the end
            pause(duration)
    else:
        for line in iter(sys.stdin.readline, ""):
            after, duration = map(float, line.split())
            time.sleep(after)
            print(f"{pause(duration):.6f}", flush=True)
finally:
    signal_all(signal.SIGCONT)
'''


def stops_a_shell_job() -> bool:
    """Whether SIGSTOP of this process would stop an interactive shell's job.

    An interactive shell waits on the process that leads its foreground job and
    would report it suspended and take the terminal back. Under `uv run`,
    pytest is not that process. pytest captures fds 0-2, so this asks the
    controlling terminal itself.
    """
    try:
        tty = os.open("/dev/tty", os.O_RDONLY | os.O_NOCTTY)
    except OSError:
        return False
    try:
        return os.tcgetpgrp(tty) == os.getpgrp() == os.getpid()
    except OSError:
        return False
    finally:
        os.close(tty)


class Suspender:
    """Pauses `pids` (default: this process) on request, from a helper process."""

    def __init__(self, pids: Iterable[int] | None = None, *, every: tuple[float, float] | None = None,
                 tree: bool = False):
        self.pids = list(pids) if pids is not None else [os.getpid()]
        mode = ["every", *map(str, every)] if every else ["on-request"]
        mode.append("tree" if tree else "pids")
        self.helper = subprocess.Popen(
            [sys.executable, "-c", HELPER, ",".join(map(str, self.pids)), *mode],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, start_new_session=True)
        assert self.helper.stdout.readline() == "ready\n"

    def arm(self, after: float, duration: float) -> None:
        """Pause `after` seconds from now, for `duration` seconds. Returns at once."""
        self.helper.stdin.write(f"{after} {duration}\n")
        self.helper.stdin.flush()

    def paused(self) -> float:
        """Block until the armed pause is over; returns how long the pids were stopped."""
        return float(self.helper.stdout.readline())

    def close(self) -> None:
        with suppress(OSError):
            self.helper.stdin.close()
        self.helper.wait()           # its last act is SIGCONT
        self.helper.stdout.close()


@pytest.fixture
def suspender():
    """A `Suspender` for this test process. Skipped where pausing it would stop an
    interactive shell's job (run under `uv run pytest` instead)."""
    if not hasattr(os, "getpgrp"):
        pytest.skip("pausing a process needs POSIX signals")
    if stops_a_shell_job():
        pytest.skip("pausing pytest would stop this shell's job; run it under `uv run pytest`")
    made: list[Suspender] = []

    def make(pids: Iterable[int] | None = None) -> Suspender:
        made.append(Suspender(pids))
        return made[-1]

    yield make
    for suspender in made:
        suspender.close()


# --- the opt-in plugin -------------------------------------------------------------

def pytest_addoption(parser):
    group = parser.getgroup("suspend", "pause the test process as clamshell-guard does")
    group.addoption("--suspend-for", type=float, default=None,
                    help="seconds each pause lasts; turns the plugin on")
    group.addoption("--suspend-at", type=float, default=0.02,
                    help="seconds into each test's call to pause (default 0.02)")
    group.addoption("--suspend-every", type=float, default=None,
                    help="pause every this many seconds throughout the run, instead of once per test")
    group.addoption("--suspend-tree", action="store_true",
                    help="pause pytest's descendants too, not only pytest")


def pytest_configure(config):
    duration = config.getoption("--suspend-for")
    if duration is None:
        return
    every = config.getoption("--suspend-every")
    config._suspender = Suspender(every=(every, duration) if every is not None else None,
                                  tree=config.getoption("--suspend-tree"))
    config.add_cleanup(config._suspender.close)


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_call(item):
    config = item.config
    duration = config.getoption("--suspend-for")
    if duration is None or config.getoption("--suspend-every") is not None:
        yield
        return
    config._suspender.arm(config.getoption("--suspend-at"), duration)
    try:
        yield
    finally:
        # A test shorter than the offset still takes its pause here, not in the next test.
        config._suspender.paused()
