"""tests/waits.py: a pause costs a wait at most one heartbeat, and a hang still fails.

2026-09-27: clamshell-guard SIGSTOPped pytest and the daemon for 30 minutes to 5
hours, and waits bounded by elapsed real time failed as soon as they resumed.
The review of PR #40 reproduced it with a plugin that paused a test 20 ms after
its receipt was published and resumed it 11 s later. These tests pause this
process for real (tests/suspend.py): every wait survives a pause longer than
its budget, the old real-time forms fail under the same pause, and a genuine
hang still runs its budget out.

Invariants (for every input):
  P1 `pause_in_tick` is 0 for an interval of ordinary length, never more than the
     interval's lateness, never more than the lateness no CPU time accounts for,
     and all of the lateness when no CPU time was used.
  P2 `Pauses.unrun(a, b)` lies in [0, b - a], is additive over adjacent windows,
     is monotone in the window, and credits a whole interval's pause to a window
     that covers it.
  P3 a budget is charged its real elapsed time minus the recorded pauses, and
     nothing a test does to `time.monotonic` or `time.sleep` moves it.
  P4 `waits.run` returns what `subprocess.run` returns (differential).
"""

from __future__ import annotations

import os
import queue
import socket
import subprocess
import sys
import textwrap
import threading
import time

from hypothesis import given, settings, strategies as st
import pytest

from tests import waits

PAUSE_S = 2.0           # longer than every budget below
BUDGET_S = 1.0
WORK_S = 0.3            # running time each awaited thing needs


# --- P1, P2: the accounting ----------------------------------------------------------

seconds = st.floats(min_value=0, max_value=1e4, allow_nan=False)


@given(gap=seconds, cpu=seconds, more=seconds)
def test_a_tick_is_charged_everything_but_its_uncomputed_lateness(gap, cpu, more):
    unrun = waits.pause_in_tick(gap, cpu)
    lateness = max(0.0, gap - waits.TICK_S)
    assert 0 <= unrun <= lateness
    assert unrun <= max(0.0, lateness - cpu) + 1e-9
    if gap <= waits.STALL_S:
        assert unrun == 0
    else:
        assert waits.pause_in_tick(gap, 0) == pytest.approx(lateness)
    assert waits.pause_in_tick(gap, cpu + more) <= unrun      # more CPU, less forgiven


@st.composite
def recorded_pauses(draw):
    """Pauses as the heartbeat records them: disjoint, in order, unrun <= span."""
    clock, items = 0.0, []
    for _ in range(draw(st.integers(0, 8))):
        start = clock + draw(st.floats(0, 10))
        span = draw(st.floats(1e-3, 10))
        unrun = draw(st.floats(0, 1)) * span
        items.append((start, start + span, unrun))
        clock = start + span
    return items


@given(recorded_pauses(), st.lists(st.floats(-5, 100), min_size=3, max_size=3))
def test_a_window_is_credited_exactly_the_pauses_inside_it(items, points):
    pauses = waits.Pauses()
    for item in items:
        pauses.add(*item)
    a, b, c = sorted(points)
    assert 0 <= pauses.unrun(a, b) <= (b - a) + 1e-9
    assert pauses.unrun(a, c) == pytest.approx(pauses.unrun(a, b) + pauses.unrun(b, c), abs=1e-6)
    assert pauses.unrun(a, c) + 1e-9 >= pauses.unrun(b, c)
    for start, end, unrun in items:
        if a <= start and end <= c:
            assert pauses.unrun(start, end) == pytest.approx(unrun, abs=1e-6)
    everything = sum(unrun for _, _, unrun in items)
    assert pauses.unrun(-10, 200) == pytest.approx(everything, abs=1e-6)


# --- P3: the budget ----------------------------------------------------------------

def test_a_budget_is_not_charged_for_a_recorded_pause(monkeypatch):
    monkeypatch.setattr(waits._HEARTBEAT, "pauses", waits.Pauses())
    budget = waits.Budget(BUDGET_S)
    # As the heartbeat would record a pause over the whole wait so far.
    waits._HEARTBEAT.pauses.add(budget.start - 1, budget.start + 3600, 3601)
    time.sleep(.2)
    assert budget.spent() < .05 and not budget.expired()


@settings(max_examples=5, deadline=None)
@given(st.sampled_from([0.0, 1e9]))
def test_a_patched_clock_moves_no_budget(frozen):
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(time, "monotonic", lambda: frozen)
        patch.setattr(time, "sleep", lambda s: None)
        elapsed = waits.Stopwatch()
        with pytest.raises(waits.WaitTimeout):
            waits.until(lambda: False, .2)
        assert .2 <= elapsed() < 2


def test_a_hang_uses_its_budget_without_a_pause():
    never = threading.Event()
    stuck = threading.Thread(target=never.wait, daemon=True)
    stuck.start()
    elapsed = waits.Stopwatch()
    assert not waits.join(stuck, .3)
    assert not waits.wait_event(never, .3)
    with pytest.raises(queue.Empty):
        waits.get(queue.Queue(), .3)
    with pytest.raises(waits.WaitTimeout, match="condition timed out after 0.3s"):
        waits.until(lambda: False, .3)
    sleeper = subprocess.Popen(["/bin/sleep", "60"])
    try:
        with pytest.raises(subprocess.TimeoutExpired):
            waits.wait_process(sleeper, .3)
    finally:
        sleeper.kill()
        sleeper.wait()
    with pytest.raises(subprocess.TimeoutExpired):
        waits.run(["/bin/sleep", "60"], timeout=.3)
    left, right = socket.socketpair()
    with left, right, pytest.raises(TimeoutError):
        waits.recv_line(left, .3)
    assert 7 * .3 <= elapsed() < 7 * .3 + 3
    never.set()


# --- a real pause ----------------------------------------------------------------------

def needs_running_time():
    """A thread that finishes after WORK_S of this process's running time."""
    done = threading.Event()
    threading.Thread(target=lambda: (waits.sleep(WORK_S), done.set()), daemon=True).start()
    return done


def test_every_wait_outlasts_a_pause_longer_than_its_budget(suspender):
    """Each wait needs WORK_S of running time and has BUDGET_S; the process is
    paused for PAUSE_S in the middle of all of them. The two real-time controls
    fail under the same pause, which shows it fell inside the waits."""
    child = subprocess.Popen([sys.executable, "-c",
                              "import time\nfor _ in range(30): time.sleep(.01)"])
    pause = suspender([os.getpid(), child.pid])
    outcomes, running = {}, time.monotonic

    def attempt(name, wait):
        try:
            outcomes[name] = wait()
        except BaseException as exc:          # noqa: BLE001 (recorded, then asserted)
            outcomes[name] = exc

    def old_deadline_loop():
        done = needs_running_time()
        deadline = running() + BUDGET_S
        while not done.is_set():
            if running() >= deadline:
                return "timed out"
            time.sleep(.01)
        return "done"

    def with_queue():
        items = queue.Queue()
        threading.Thread(target=lambda: (waits.sleep(WORK_S), items.put("item")), daemon=True).start()
        return waits.get(items, BUDGET_S)

    def with_socket():
        left, right = socket.socketpair()
        with left, right:
            threading.Thread(target=lambda: (waits.sleep(WORK_S), right.sendall(b"line\nrest")),
                             daemon=True).start()
            return waits.recv_line(left, BUDGET_S)

    def with_thread():
        done = needs_running_time()
        worker = threading.Thread(target=done.wait)
        worker.start()
        return waits.join(worker, BUDGET_S)

    def with_clock():
        clock = waits.RunningTime()
        start = clock.monotonic()
        waits.sleep(WORK_S)
        return clock.monotonic() - start

    def with_stopwatch():
        elapsed = waits.Stopwatch()
        waits.sleep(WORK_S)
        return elapsed()

    script = "import time; time.sleep(.3); print('ran')"
    waits_under_test = {
        "until": lambda: waits.until(needs_running_time().is_set, BUDGET_S),
        "join": with_thread,
        "wait_event": lambda: waits.wait_event(needs_running_time(), BUDGET_S),
        "get": with_queue,
        "recv_line": with_socket,
        "wait_process": lambda: waits.wait_process(child, BUDGET_S),
        "run": lambda: waits.run([sys.executable, "-c", script], timeout=BUDGET_S,
                                 capture_output=True, text=True).stdout,
        "RunningTime": with_clock,
        "Stopwatch": with_stopwatch,
        "old deadline loop": old_deadline_loop,
        "old subprocess.run": lambda: subprocess.run([sys.executable, "-c", script], timeout=BUDGET_S,
                                                     capture_output=True, text=True).stdout,
    }
    threads = [threading.Thread(target=attempt, args=item, daemon=True) for item in waits_under_test.items()]
    for thread in threads:
        thread.start()
    pause.arm(.1, PAUSE_S)
    assert pause.paused() >= PAUSE_S
    for thread in threads:
        assert waits.join(thread, 10), thread
    child.wait()

    assert outcomes["until"] is True
    assert outcomes["join"] is True
    assert outcomes["wait_event"] is True
    assert outcomes["get"] == "item"
    assert outcomes["recv_line"] == b"line\n"
    assert outcomes["wait_process"] == 0
    assert outcomes["run"] == "ran\n"
    assert WORK_S <= outcomes["RunningTime"] < BUDGET_S
    assert WORK_S <= outcomes["Stopwatch"] < BUDGET_S
    # The old forms, under the same pause.
    assert outcomes["old deadline loop"] == "timed out"
    assert isinstance(outcomes["old subprocess.run"], subprocess.TimeoutExpired)


def test_a_hang_still_fails_across_a_pause(suspender):
    """The pause is forgiven; the hang on either side of it is not."""
    pause = suspender()
    elapsed, wall = waits.Stopwatch(), time.monotonic()
    pause.arm(.1, 1.5)
    with pytest.raises(waits.WaitTimeout):
        waits.until(lambda: False, .6)
    assert pause.paused() >= 1.5
    assert time.monotonic() - wall >= 1.5 + .6        # it waited out the pause and the budget
    assert .6 <= elapsed() < 1.5                       # and was charged the budget, not the pause


def test_a_watched_process_stopped_on_its_own_costs_one_sample(suspender):
    """clamshell-guard stops processes one by one: here the awaited child is stopped
    and this process is not. Watched, its stop is not charged; unwatched, it is."""
    script = "import time\nfor _ in range(30): time.sleep(.01)"
    watched = subprocess.Popen([sys.executable, "-c", script])
    unwatched = subprocess.Popen([sys.executable, "-c", script])
    try:
        pause = suspender([watched.pid, unwatched.pid])
        time.sleep(.15)                                  # both are running their loop
        pause.arm(0, PAUSE_S)
        results = {}
        other = threading.Thread(target=lambda: results.update(
            unwatched=pytest.raises(subprocess.TimeoutExpired, waits.wait_process, unwatched, BUDGET_S)))
        other.start()
        assert waits.wait_process(watched, BUDGET_S, watch=watched) == 0
        assert waits.join(other, 10)
        assert results["unwatched"].type is subprocess.TimeoutExpired
        pause.paused()
    finally:
        for child in (watched, unwatched):
            child.kill()
            child.wait()


def test_a_process_stopped_for_good_still_ends_a_watching_wait(suspender, monkeypatch):
    """Watching forgives at most WATCH_LIMIT_S of a watched process's stopped time."""
    monkeypatch.setattr(waits, "WATCH_LIMIT_S", .3)
    child = subprocess.Popen(["/bin/sleep", "60"])
    try:
        pause = suspender([child.pid])
        pause.arm(0, 1.5)
        waits.until(lambda: waits.PROCESSES.stopped(child.pid), 5)
        elapsed = waits.Stopwatch()
        with pytest.raises(subprocess.TimeoutExpired):
            waits.wait_process(child, .3, watch=child)
        assert .3 <= elapsed() < 2
    finally:
        child.kill()
        child.wait()


def test_the_process_table_sees_a_stopped_descendant(suspender):
    shell = subprocess.Popen(["/bin/sh", "-c", "/bin/sleep 60 & wait"])
    try:
        grandchild = waits.until(lambda: waits.PROCESSES.children(shell.pid), 5)[0]
        assert not waits.PROCESSES.any_stopped([shell.pid])
        pause = suspender([grandchild])
        pause.arm(0, 1)
        waits.until(lambda: waits.PROCESSES.any_stopped([shell.pid]), 5)
        assert not waits.PROCESSES.stopped(shell.pid)
        pause.paused()
        waits.until(lambda: not waits.PROCESSES.any_stopped([shell.pid]), 5)
    finally:
        shell.kill()
        shell.wait()
        subprocess.run(["/usr/bin/pkill", "-P", str(shell.pid)], check=False)


# --- P4: run against subprocess.run --------------------------------------------------

@pytest.mark.parametrize("kwargs", [
    {"capture_output": True, "text": True, "input": "héllo\n"},
    {"capture_output": True, "input": b"bytes\n"},
    {"stdout": subprocess.PIPE, "stderr": subprocess.STDOUT, "text": True},
    {"capture_output": True, "text": True, "env": {**os.environ, "WAITS_VALUE": "7"}},
])
def test_run_answers_as_subprocess_run_does(kwargs):
    script = textwrap.dedent("""
        import os, sys
        data = sys.stdin.read() if not sys.stdin.isatty() else ""
        print("out", data.strip(), os.environ.get("WAITS_VALUE", "-"))
        print("err", file=sys.stderr)
        sys.exit(3)
    """)
    argv = [sys.executable, "-c", script]
    extra = {} if "input" in kwargs else {"stdin": subprocess.DEVNULL}
    expected = subprocess.run(argv, timeout=30, **extra, **kwargs)
    actual = waits.run(argv, timeout=30, **extra, **kwargs)
    assert (actual.args, actual.returncode, actual.stdout, actual.stderr) == \
        (expected.args, expected.returncode, expected.stdout, expected.stderr)
    with pytest.raises(subprocess.CalledProcessError) as raised:
        waits.run(argv, timeout=30, check=True, **extra, **kwargs)
    assert raised.value.returncode == 3 and raised.value.output == expected.stdout


def test_run_refuses_what_subprocess_run_refuses():
    with pytest.raises(ValueError):
        waits.run(["/usr/bin/true"], timeout=5, input="x", stdin=subprocess.DEVNULL)
    with pytest.raises(ValueError):
        waits.run(["/usr/bin/true"], timeout=5, capture_output=True, stdout=subprocess.DEVNULL)


def test_a_timed_out_run_kills_its_child_and_keeps_its_output():
    script = "import sys, time; print('started', flush=True); time.sleep(60)"
    with pytest.raises(subprocess.TimeoutExpired) as raised:
        waits.run([sys.executable, "-c", script], timeout=2, capture_output=True, text=True)
    assert raised.value.timeout == 2
    assert b"started" in (raised.value.output or b"")


# --- the plugin, as the review of PR #40 used it ------------------------------------------

PLUGIN_CASES = '''
import time
from tests import waits

def work():
    done = {}
    import threading
    threading.Thread(target=lambda: (waits.sleep(.3), done.setdefault("done", True)), daemon=True).start()
    return done

def test_running_time():
    done = work()
    waits.until(lambda: done.get("done"), 1)

def test_real_time():
    done = work()
    deadline = time.monotonic() + 1
    while not done.get("done"):
        assert time.monotonic() < deadline
        time.sleep(.01)
'''


def test_the_suspend_plugin_breaks_a_real_time_wait_and_not_a_running_time_one(tmp_path):
    """`-p tests.suspend` SIGSTOPs pytest itself 50 ms into each test for 1.5 s."""
    cases = tmp_path / "test_plugin_cases.py"
    cases.write_text(PLUGIN_CASES)
    root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    result = waits.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider",
                        "-p", "tests.suspend", "--suspend-for", "1.5", "--suspend-at", ".05",
                        "--rootdir", str(tmp_path), "-c", os.devnull, str(cases)],
                       cwd=root, env={**os.environ, "PYTHONPATH": root},
                       capture_output=True, text=True, timeout=60)
    assert "1 failed, 1 passed" in result.stdout, result.stdout + result.stderr
    assert "test_real_time" in result.stdout and "FAILED" in result.stdout
