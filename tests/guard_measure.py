"""CPU and memory measurements of a single guard harness process group."""

from __future__ import annotations

import ctypes
import errno
import functools
import json
import os
import resource
import signal
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

HOOK_TIMEOUT_S = 60
GROUP_RSS_LIMIT = 400_000_000
PROCESS_RSS_EMERGENCY = 2_000_000_000
SAMPLE_INTERVAL_S = 0.2


@dataclass(frozen=True)
class Measurement:
    cpu_s: float
    peak_bytes: int
    sampled_group_peak_bytes: int
    output: str | None
    kill_reason: str | None
    emergency: bool

    def summary(self) -> str:
        if self.kill_reason:
            return (f"killed at the {self.kill_reason} after at least {self.cpu_s:.3f} s of CPU "
                    f"(lower bound), sampled group peak {self.sampled_group_peak_bytes / 1e6:.1f} MB")
        return f"{self.cpu_s:.3f} s of CPU, {self.peak_bytes / 1e6:.1f} MB peak, reason {self.output!r}"


def _cpu_seconds(value: str) -> float:
    """Read ps's [[dd-]hh:]mm:ss.ss (Linux can omit fractional seconds)."""
    days, separator, clock = value.partition("-")
    seconds = float(days) * 86400 if separator else 0
    for place, part in enumerate(reversed((clock if separator else days).split(":"))):
        seconds += float(part) * 60 ** place
    return seconds


def _sample(group: int) -> list[tuple[int, int, float]]:
    try:
        listing = subprocess.run(["/bin/ps", "-A", "-o", "pgid=,pid=,rss=,time="],
                                 check=True, stdout=subprocess.PIPE, text=True, timeout=0.25)
    except (PermissionError, subprocess.TimeoutExpired):
        if sys.platform != "darwin":
            raise
        return _sample_darwin(group)
    members = []
    for row in listing.stdout.splitlines():
        pgid, pid, rss, cpu = row.split()
        if int(pgid) == group:
            members.append((int(pid), int(rss) * 1024, _cpu_seconds(cpu)))
    return members


class _DarwinTaskInfo(ctypes.Structure):
    # struct proc_taskinfo from <sys/proc_info.h>.
    _fields_ = [
        ("virtual_size", ctypes.c_uint64),
        ("resident_size", ctypes.c_uint64),
        ("total_user", ctypes.c_uint64),
        ("total_system", ctypes.c_uint64),
        ("threads_user", ctypes.c_uint64),
        ("threads_system", ctypes.c_uint64),
        ("counters", ctypes.c_int32 * 12),
    ]


@functools.cache
def _libproc():
    lib = ctypes.CDLL(None, use_errno=True)
    lib.proc_listpids.argtypes = [ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p, ctypes.c_int]
    lib.proc_listpids.restype = ctypes.c_int
    lib.proc_pidinfo.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_uint64, ctypes.c_void_p, ctypes.c_int]
    lib.proc_pidinfo.restype = ctypes.c_int
    return lib


@functools.cache
def _mach_seconds_per_tick() -> float:
    timebase = (ctypes.c_uint32 * 2)()
    mach_timebase_info = _libproc().mach_timebase_info
    mach_timebase_info.argtypes = [ctypes.c_void_p]
    mach_timebase_info.restype = ctypes.c_int
    assert mach_timebase_info(timebase) == 0, "cannot read the Mach timebase"
    numer, denom = timebase
    return numer / denom / 1e9


def _sample_darwin(group: int) -> list[tuple[int, int, float]]:
    """Sample only our process group where the macOS sandbox bars launching setuid ps, or where ps, which lists
    every process on the host, does not answer within its timeout under load."""
    proc_pgrp_only, proc_pidtaskinfo = 2, 4
    lib = _libproc()
    capacity = 16
    while True:
        pids = (ctypes.c_int * capacity)()
        ctypes.set_errno(0)
        used = lib.proc_listpids(proc_pgrp_only, group, pids, ctypes.sizeof(pids))
        error = ctypes.get_errno()
        if used < 0 or (used == 0 and error):
            error = error or errno.EIO
            raise OSError(error, os.strerror(error))
        if used < ctypes.sizeof(pids):
            break
        capacity *= 2
    members = []
    for pid in pids[:used // ctypes.sizeof(ctypes.c_int)]:
        info = _DarwinTaskInfo()
        size = ctypes.sizeof(info)
        ctypes.set_errno(0)
        received = lib.proc_pidinfo(pid, proc_pidtaskinfo, 0, ctypes.byref(info), size)
        if received == size:
            cpu = (info.total_user + info.total_system) * _mach_seconds_per_tick()
            members.append((pid, info.resident_size, cpu))
        else:
            error = ctypes.get_errno()
            if error not in (errno.ESRCH, errno.ENOENT):
                raise OSError(error, f"cannot sample owned process {pid}")
    return members


def _kill(group: int) -> None:
    try:
        os.killpg(group, signal.SIGKILL)
    except ProcessLookupError:
        pass


def timed(argv: list[str], stdin: str, env: dict, cwd: Path) -> Measurement:
    """Measure a fresh Python child's RUSAGE_CHILDREN while sampling from this process.

    The sampler's own ps processes stay outside the measured child's counters. The hook
    gets a new session so a kill reaches the subshell and awk too. Its unreaped descendants'
    last sampled CPU contributes to the lower bound on a kill.
    """
    stop_path = os.environ.get("GUARD_MEASURE_EMERGENCY")
    emergency_file = Path(stop_path) if stop_path else None
    assert emergency_file is None or not emergency_file.exists(), "guard measurement emergency stop is in effect"
    request = json.dumps({"argv": argv, "stdin": stdin, "env": env, "cwd": os.fspath(cwd)})
    with tempfile.TemporaryFile(mode="w+", encoding="utf-8", dir=cwd) as result:
        fd = result.fileno()
        with subprocess.Popen([sys.executable, __file__, str(fd)], stdin=subprocess.PIPE,
                              stdout=subprocess.PIPE, text=True, pass_fds=(fd,)) as runner:
            runner.stdin.write(request)
            runner.stdin.close()
            pid_text = runner.stdout.readline()
            assert pid_text, "guard measurement runner exited without starting the process group"
            group = int(pid_text)
            deadline = time.monotonic() + HOOK_TIMEOUT_S
            group_peak = 0
            extra_cpu = 0.0
            limit = None
            emergency = False
            try:
                while True:
                    remaining = max(0.0, deadline - time.monotonic())
                    try:
                        runner.wait(timeout=min(SAMPLE_INTERVAL_S, remaining))
                        break
                    except subprocess.TimeoutExpired:
                        members = _sample(group)
                        rss = sum(rss for _, rss, _ in members)
                        group_peak = max(group_peak, rss)
                        emergency = any(rss > PROCESS_RSS_EMERGENCY for _, rss, _ in members)
                        if emergency:
                            limit = "2 GB single-process RSS emergency limit"
                            if emergency_file is not None:
                                emergency_file.touch()
                        elif emergency_file is not None and emergency_file.exists():
                            limit = "sibling measurement emergency limit"
                        elif rss > GROUP_RSS_LIMIT:
                            limit = f"{GROUP_RSS_LIMIT // 1_000_000} MB sampled group RSS limit"
                        elif time.monotonic() >= deadline:
                            limit = f"{HOOK_TIMEOUT_S} s wall timeout"
                        if limit:
                            extra_cpu = sum(cpu for pid, _, cpu in members if pid != group)
                            _kill(group)
                            runner.wait(timeout=10)
                            break
            finally:
                if runner.poll() is None:
                    _kill(group)
            assert runner.returncode == 0, f"guard measurement runner exited {runner.returncode}"
        result.seek(0)
        cpu, peak, out, err, status = json.load(result)
    if peak > PROCESS_RSS_EMERGENCY:
        if emergency_file is not None:
            emergency_file.touch()
        emergency = True
        limit = "2 GB single-process RSS emergency limit"
    if limit:
        return Measurement(cpu + extra_cpu, peak, group_peak, None, limit, emergency)
    assert status == 0, err
    return Measurement(cpu, peak, group_peak, out, None, False)


def _run(result_fd: int) -> None:
    request = json.load(sys.stdin)
    stdin = request.pop("stdin")
    argv = request.pop("argv")
    before = resource.getrusage(resource.RUSAGE_CHILDREN)
    proc = subprocess.Popen(argv, **request, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, text=True, start_new_session=True)
    print(proc.pid, flush=True)
    out, err = proc.communicate(stdin)
    after = resource.getrusage(resource.RUSAGE_CHILDREN)
    cpu = (after.ru_utime - before.ru_utime) + (after.ru_stime - before.ru_stime)
    peak = after.ru_maxrss if sys.platform == "darwin" else after.ru_maxrss * 1024
    with os.fdopen(result_fd, "w", encoding="utf-8") as result:
        json.dump([cpu, peak, out, err, proc.returncode], result)


if __name__ == "__main__":
    _run(int(sys.argv[1]))
