"""C-6.27: synthetic activity and process trees, plus one marked Darwin listing."""

from __future__ import annotations

import copy
import ctypes
import errno
import json
import os
import struct
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from subfleet import activity, cli, doctor, procs, protocol, render, state_files
from subfleet.conversations import peers
from subfleet.contracts import attempt_dir
from subfleet.sessions import registry
from subfleet.offline import Offline
from subfleet.policy import DEFAULT_POLICY_PATH, PolicyError, admission_settings, load_policy
from tests.fake.test_state_contract import state_daemon  # noqa: F401
from tests.fake_kernel import FakeKernel

NOW = datetime(2001, 12, 1, 17, tzinfo=timezone.utc)
JOB = "nonexistent-notice-429"
GROUP = 987651
PROVIDER, HELPER, TOOL = GROUP + 1, GROUP + 2, GROUP + 3
START = "Sat Dec  1 15:59:00 2001"
EARLY = "Sat Dec  1 15:59:12 2001"
LATE = "Sat Dec  1 16:00:01 2001"
OLD = "2001-12-01T16:00:00Z"
SESSION = "nonexistent-session"
ENDED = {"last_activity_at": None, "last_activity_source": "ended", "stalled": False}


def attempt(**changes):
    return {"job_id": JOB, "seq": 1, "attempt_id": f"{JOB}/a1", "provider": "codex",
            "state": "running", "pgid": GROUP, "guardian_pid": GROUP, "child_pid": None,
            **changes}


def event(stamp):
    return json.dumps({"type": "item.completed", "timestamp": stamp}) + "\n"


def observe(root, row=None, threshold=1800):
    [reading] = activity.observations(root, [row or attempt()], threshold, now=NOW).values()
    return reading


@pytest.fixture
def directory(tmp_path):
    path = attempt_dir(tmp_path, JOB, 1)
    path.mkdir(parents=True)
    return path


@pytest.fixture(autouse=True)
def listing(monkeypatch, request):
    if request.node.get_closest_marker("real_kern_proc"):
        return
    calls = []
    table = procs.ProcessTable({GROUP: (1, GROUP, "S", "guardian"),
                                GROUP + 1: (GROUP, GROUP, "S", "provider")})

    def pids():
        calls.append("pids")
        return frozenset(table.rows)

    def parent_pids():
        calls.append("parents")
        return {pid: row[0] for pid, row in table.rows.items()}

    def process(pid, *, require_access):
        assert require_access
        parent, _, _, start = table.rows[pid]
        if table.live(pid):
            return procs.KernelProcess(pid, False, pid, start, ppid=parent)

    def no_signal(*args):
        pytest.fail("an activity observation must never signal")

    monkeypatch.setattr(os, "kill", no_signal)
    monkeypatch.setattr(os, "killpg", no_signal)
    monkeypatch.setattr(peers, "executable_path", lambda pid: pytest.fail("unexpected executable lookup"))
    kernel = FakeKernel()
    monkeypatch.setattr(kernel, "parent_pids", parent_pids, raising=False)
    monkeypatch.setattr(kernel, "pids", pids)
    monkeypatch.setattr(kernel, "process", process)
    monkeypatch.setattr(procs, "kernel", kernel)
    monkeypatch.setattr(procs.os, "getpgid", lambda pid: table.rows[pid][1])
    return table, calls


@pytest.mark.real_kern_proc
@pytest.mark.skipif(sys.platform != "darwin", reason="requires Darwin KERN_PROC")
def test_kernel_listing_finds_own_child():
    child = subprocess.Popen(["/bin/sleep", "30"])
    try:
        assert procs.operator_processes().parents[child.pid] == os.getpid()
    finally:
        child.terminate()
        child.wait()


@pytest.mark.parametrize("case, reads", [
    ("complete", 1), ("retry", 2), ("denied", 1), ("short", 3),
    ("full", 3), ("partial", 1), ("wrong-size", 0), ("wrong-pid", 0),
])
def test_parent_listing_requires_complete_kernel_records(monkeypatch, case, reads):
    kernel = procs.Darwin()
    snapshots = 0

    def sysctl(name, count, buffer, length, new, newlen):
        nonlocal snapshots
        assert new is None and newlen == 0
        size = ctypes.cast(length, ctypes.POINTER(ctypes.c_size_t)).contents
        if list(name[:count]) == [1, 14, 1, os.getpid()]:
            size.value = 640 if case == "wrong-size" else 648
            struct.pack_into("=i", buffer, 40, 0 if case == "wrong-pid" else os.getpid())
            return 0
        assert case not in ("wrong-size", "wrong-pid")
        assert list(name[:count]) == [1, 14, 0]
        if buffer is None:
            size.value = 2 * 648
            return 0
        snapshots += 1
        if case in ("denied", "short") or (case == "retry" and snapshots == 1):
            ctypes.set_errno(errno.EPERM if case == "denied" else errno.ENOMEM)
            return -1
        if case != "full":
            size.value = 2 * 648 - (case == "partial")
            for offset, pid, parent in ((0, 1, 0), (648, PROVIDER, GROUP)):
                struct.pack_into("=i", buffer, offset + 40, pid)
                struct.pack_into("=i", buffer, offset + 560, parent)
        return 0

    monkeypatch.setattr(kernel, "_sysctl", sysctl)
    if case in ("complete", "retry"):
        assert kernel.parent_pids() == {1: 0, PROVIDER: GROUP}
    else:
        with pytest.raises(procs.InspectionError):
            kernel.parent_pids()
    assert snapshots == reads


@pytest.mark.parametrize("gone", ["empty", "esrch", "denied", "partial"])
def test_bulk_size_denied_uses_one_pid_list_and_checked_parent_records(monkeypatch, gone):
    kernel = procs.Darwin()
    listings = []

    def pids():
        listings.append("pids")
        return frozenset((1, PROVIDER, HELPER, TOOL))

    def sysctl(name, count, buffer, length, new, newlen):
        assert new is None and newlen == 0
        if list(name[:count]) == [1, 14, 0]:
            assert buffer is None
            ctypes.set_errno(errno.EPERM)
            return -1
        assert count == 4 and list(name[:3]) == [1, 14, 1]
        pid = name[3]
        size = ctypes.cast(length, ctypes.POINTER(ctypes.c_size_t)).contents
        if pid == TOOL:
            if gone in ("denied", "esrch"):
                ctypes.set_errno(errno.EPERM if gone == "denied" else errno.ESRCH)
                return -1
            size.value = 0 if gone == "empty" else 640
            return 0
        parent = {os.getpid(): 1, 1: 0, PROVIDER: GROUP, HELPER: PROVIDER}[pid]
        struct.pack_into("=i", buffer, 40, pid)
        struct.pack_into("=i", buffer, 560, parent)
        return 0

    monkeypatch.setattr(kernel, "pids", pids)
    monkeypatch.setattr(kernel, "_sysctl", sysctl)
    if gone in ("denied", "partial"):
        with pytest.raises(procs.InspectionError):
            kernel.parent_pids()
    else:
        assert kernel.parent_pids() == {1: 0, PROVIDER: GROUP, HELPER: PROVIDER}
    assert listings == ["pids"]


@pytest.mark.parametrize("file", ["stream.jsonl", "stdout"])
def test_each_new_codex_event_is_visible_without_a_process_read(tmp_path, directory, listing, file):
    stream = directory / file
    for minutes in (12, 8, 4):
        stamp = (NOW - timedelta(minutes=minutes)).isoformat().replace("+00:00", "Z")
        with stream.open("a") as output:
            output.write(event(stamp))
        os.utime(stream, (1, 1))
        reading = observe(tmp_path)
        assert reading == {"last_activity_source": "codex-stream", "last_activity_at": stamp, "stalled": False}
        assert render.activity_text(reading, now=NOW).endswith(f"last activity {minutes}m ago")
    assert not listing[1]


@pytest.mark.parametrize("provider", ["codex", "claude"])
def test_tail_is_bounded_and_partial_last_record_is_ignored(tmp_path, directory, transcript, monkeypatch, provider):
    row = attempt(provider=provider, lane_home=str(tmp_path), native_session_id=SESSION,
                  transcript_path=str(transcript))
    stream = directory / "stdout" if provider == "codex" else transcript
    record = (json.dumps({"method": "item/completed", "params": {"timestamp": OLD}}) + "\n"
              if provider == "codex" else event(OLD))
    stream.write_bytes(b"x" * 200_000 + b"\n" + record.encode() + b'{"timestamp":"2001-12-01T16:59:59Z",')
    opened = activity.open_no_links
    reads = []

    class Counted:
        def __init__(self, path):
            self.handle = opened(path)

        def __enter__(self):
            return self

        def __exit__(self, *args):
            self.handle.close()

        def __getattr__(self, name):
            return getattr(self.handle, name)

        def read(self, size):
            reads.append((self.handle.tell(), size))
            return self.handle.read(size)

    monkeypatch.setattr(activity, "open_no_links", Counted)
    assert observe(tmp_path, row)["last_activity_at"] == OLD
    assert reads == [(stream.stat().st_size - 65536, 65536)]


def test_tail_skips_non_objects_and_bounds_failed_decodes(tmp_path, directory, monkeypatch):
    stream = directory / "stdout"
    stream.write_text(event(OLD) + "{broken\n" * 100 + "\n \n[]\nnoise\n" * 1000)
    os.utime(stream, (NOW.timestamp(), NOW.timestamp()))
    decode = json.loads
    calls = []

    def counted(line):
        calls.append(line)
        return decode(line)

    monkeypatch.setattr(activity.json, "loads", counted)
    assert observe(tmp_path)["last_activity_at"] == "2001-12-01T17:00:00Z"
    assert calls == [b"{broken"] * 64


def test_untimed_latest_event_uses_mtime_and_threshold_is_strict(tmp_path, directory, listing):
    stream = directory / "stdout"
    stream.write_text(event(OLD) + '{"type":"item.started"}\n')
    boundary = NOW.timestamp() - 1800
    os.utime(stream, (boundary, boundary))
    assert observe(tmp_path) == {"last_activity_source": "codex-stream",
                                 "last_activity_at": "2001-12-01T16:30:00Z", "stalled": False}
    assert not listing[1]
    os.utime(stream, (boundary - 1, boundary - 1))
    assert observe(tmp_path)["stalled"]
    with stream.open("a") as output:
        output.write(event("2001-12-01T16:59:59Z"))
    assert not observe(tmp_path)["stalled"]
    assert listing[1] == ["parents"]


@pytest.fixture
def transcript(tmp_path):
    path = tmp_path / "projects" / "nonexistent-project" / f"{SESSION}.jsonl"
    path.parent.mkdir(parents=True)
    return path


@pytest.mark.parametrize("recorded", [True, False])
def test_claude_transcript_write_with_stored_or_launch_path(tmp_path, directory, transcript, recorded):
    transcript.write_text(event(OLD))
    row = attempt(provider="claude", lane_home=str(tmp_path), native_session_id=SESSION)
    if recorded:
        row["transcript_path"] = str(transcript)
    else:
        (directory / "launch.json").write_text(json.dumps({"notes": {"transcript_path": str(transcript)}}))
    for stamp in (1, NOW.timestamp()):
        os.utime(transcript, (stamp, stamp))
        assert observe(tmp_path, row) == {
            "last_activity_source": "claude-transcript", "stalled": True, "last_activity_at": OLD}
    fresh = "2001-12-01T16:59:50Z"
    with transcript.open("a") as output:
        output.write(event(fresh) + '{"timestamp":"invalid"}\n{"type":"summary"}\n')
    assert observe(tmp_path, row) == {
        "last_activity_source": "claude-transcript", "stalled": False, "last_activity_at": fresh}
    transcript.unlink()
    transcript.symlink_to(directory / "stdout")
    (directory / "stdout").write_text(event(OLD))
    assert observe(tmp_path, row)["last_activity_source"] == "none"


@pytest.mark.parametrize("kind", ["other-home", "sibling", "session", "parent-link", "unknown-home", "unknown-id"])
def test_claude_rejects_untrusted_launch_path(tmp_path, directory, transcript, kind, listing):
    row = attempt(provider="claude", lane_home=str(tmp_path), native_session_id=SESSION)
    if kind == "other-home":
        row["lane_home"] = str(tmp_path / "nonexistent-other-home")
    elif kind == "sibling":
        transcript = tmp_path / "projects-copy" / transcript.name
        transcript.parent.mkdir()
    elif kind == "session":
        row["native_session_id"] = "nonexistent-other-session"
    elif kind == "parent-link":
        link = tmp_path / "projects" / "link"
        link.symlink_to(transcript.parent, target_is_directory=True)
        transcript = link / transcript.name
    elif kind == "unknown-home":
        row["lane_home"] = None
    else:
        row["native_session_id"] = None
    transcript.write_text(event(OLD))
    notes = {"transcript_path": str(transcript), "projects_dir": str(transcript.parent.parent),
             "session_id": transcript.stem}
    (directory / "launch.json").write_text(json.dumps({"notes": notes}))
    assert observe(tmp_path, row) == {"last_activity_at": None, "last_activity_source": "none", "stalled": False}
    assert not listing[1]


@pytest.mark.parametrize("contents", ["", "earlier turn", '{"timestamp":"bad"}\n',
                                      json.dumps({"params": {"timestamp": OLD}, "ts": OLD}) + "\n",
                                      "incomplete" + event(OLD).rjust(65536),
                                      event(OLD) + json.dumps({"padding": "x" * 65536, "timestamp": OLD}) + "\n"],
                         ids=["empty", "noise", "invalid", "not-own-timestamp", "split", "oversized"])
def test_claude_unknown_without_a_timed_record_in_the_tail(tmp_path, transcript, listing, contents):
    row = attempt(provider="claude", lane_home=str(tmp_path), native_session_id=SESSION,
                  transcript_path=str(transcript), started_at=OLD)
    transcript.write_text(contents)
    os.utime(transcript, (1, 1))
    assert observe(tmp_path, row) == {"last_activity_at": None, "last_activity_source": "none", "stalled": False}
    assert not listing[1]


@pytest.mark.parametrize("provider,contents", [("claude", event(OLD)),
                                               ("codex", ""), ("codex", event(OLD))])
def test_stale_file_never_predates_attempt_start(tmp_path, directory, transcript, provider, contents, listing):
    start = "2001-12-01T16:50:00Z"
    row = attempt(provider=provider, started_at=start, lane_home=str(tmp_path), native_session_id=SESSION)
    if provider == "claude":
        source, path = "claude-transcript", transcript
        notes = {"transcript_path": str(path), "transcript_offset": len(contents)}
        (directory / "launch.json").write_text(json.dumps({"notes": notes}))
    else:
        source, path = "codex-stream", directory / "stdout"
    path.write_text(contents)
    os.utime(path, (1, 1))
    assert observe(tmp_path, row) == {"last_activity_at": start, "last_activity_source": source, "stalled": False}
    assert not listing[1]
    assert observe(tmp_path, row, threshold=599)["stalled"]


def test_ended_attempt_never_opens_shared_transcript_or_stream(tmp_path, transcript, monkeypatch):
    transcript.write_text(event(OLD))
    current = attempt(provider="claude", lane_home=str(tmp_path), native_session_id=SESSION,
                      transcript_path=str(transcript), seq=2, attempt_id=f"{JOB}/a2")
    assert observe(tmp_path, current)["last_activity_source"] == "claude-transcript"
    monkeypatch.setattr(activity, "open_no_links", lambda path: pytest.fail(f"read ended attempt {path}"))
    assert observe(tmp_path, {**current, "seq": 1, "attempt_id": f"{JOB}/a1", "state": "failed"}) == ENDED
    assert observe(tmp_path, attempt(state="succeeded")) == ENDED
    assert observe(tmp_path, attempt(finished_at=OLD)) == ENDED
    assert observe(tmp_path, attempt(state="reserved"))["last_activity_source"] == "none"


@pytest.mark.parametrize("kind", ["missing", "symlink", "parent", "fifo"])
def test_no_follow_and_no_invented_activity(tmp_path, directory, listing, kind):
    target = tmp_path / "target"
    target.write_text(event(OLD))
    stream = directory / "stream.jsonl"
    if kind == "symlink":
        stream.symlink_to(target)
        (directory / "stdout").write_text(event(OLD))
    elif kind == "parent":
        directory.rmdir()
        directory.symlink_to(tmp_path, target_is_directory=True)
        (tmp_path / "stdout").write_text(event(OLD))
    elif kind == "fifo":
        os.mkfifo(stream)
    assert observe(tmp_path) == {"last_activity_at": None, "last_activity_source": "none", "stalled": False}
    assert not listing[1]


def test_new_directory_fd_is_closed_when_closing_previous_fd_fails(monkeypatch, directory):
    opened, closed = [], []

    def fake_open(*args, **kwargs):
        fd = 987650 + len(opened)
        opened.append(fd)
        return fd

    def close(fd):
        closed.append(fd)
        if len(closed) == 1:
            raise OSError("close failed")

    monkeypatch.setattr(state_files, "os", SimpleNamespace(
        open=fake_open, close=close, O_RDONLY=os.O_RDONLY, O_DIRECTORY=os.O_DIRECTORY,
        O_NOFOLLOW=os.O_NOFOLLOW, O_CLOEXEC=os.O_CLOEXEC))
    with pytest.raises(OSError, match="close failed"):
        state_files.open_no_links(directory / "stdout")
    assert len(opened) == 2 and closed == opened


def test_recorded_provider_does_not_require_direct_parentage(tmp_path, directory, listing):
    (directory / "stdout").write_text(event(OLD))
    table, _ = listing
    table.rows[GROUP + 1] = (1, GROUP, "S", "reparented provider")
    assert observe(tmp_path, attempt(child_pid=PROVIDER))["stalled"]
    assert not observe(tmp_path)["stalled"]
    assert not observe(tmp_path, attempt(child_pid=GROUP + 2))["stalled"]


@pytest.mark.parametrize("recorded", [None, GROUP + 1])
def test_live_child_prevents_notice_zombie_does_not(tmp_path, directory, listing, recorded):
    (directory / "stdout").write_text(event(OLD))
    table, _ = listing
    table.rows[GROUP + 2] = (GROUP + 1, GROUP, "S", "worker")
    assert not observe(tmp_path, attempt(child_pid=recorded))["stalled"]
    table.rows[GROUP + 2] = (GROUP + 1, GROUP, "Z", "worker")
    assert observe(tmp_path, attempt(child_pid=recorded))["stalled"]


@pytest.fixture
def executables(tmp_path, monkeypatch):
    folder = tmp_path / "nonexistent-bin"
    folder.mkdir()
    paths = {PROVIDER: folder / "codex", HELPER: folder / "codex-code-mode-host", TOOL: tmp_path / "sh"}
    for path in paths.values():
        path.touch()
    monkeypatch.setattr(peers, "executable_path", lambda pid: str(paths[pid]) if paths[pid] else None)
    return paths


@pytest.fixture
def quiet_tree(directory, listing, executables):
    (directory / "stdout").write_text(event(OLD))
    table, _ = listing
    table.rows[PROVIDER] = (GROUP, GROUP, "S", START)
    table.rows[HELPER] = (PROVIDER, HELPER, "S", EARLY)
    return table.rows


@pytest.mark.parametrize("recorded", [None, PROVIDER])
def test_unrelated_denied_pid_does_not_hide_a_stall(tmp_path, quiet_tree, monkeypatch, recorded):
    quiet_tree[1] = (0, 1, "S", START)
    quiet_tree[TOOL] = (1, GROUP, "S", LATE)
    original = procs.kernel.process
    inspected = []

    def process(pid, *, require_access):
        inspected.append(pid)
        if pid == 1:
            raise procs.InspectionError("EPERM")
        return original(pid, require_access=require_access)

    monkeypatch.setattr(procs.kernel, "process", process)
    assert observe(tmp_path, attempt(child_pid=recorded))["stalled"]
    assert inspected == [PROVIDER, HELPER]


@pytest.mark.parametrize("started", [EARLY, "Sat Dec  1 16:00:00 2001"])
def test_quiet_tree_with_only_the_persistent_helper_is_stalled(tmp_path, quiet_tree, executables, started):
    quiet_tree[HELPER] = (PROVIDER, HELPER, "S", started)
    assert observe(tmp_path)["stalled"]
    # A common group neither turns the helper into work nor makes a stranger a descendant.
    quiet_tree[HELPER] = (PROVIDER, GROUP, "S", started)
    quiet_tree[TOOL] = (1, GROUP, "S", LATE)
    assert observe(tmp_path)["stalled"]
    # The real directory decides, including when the provider was reached via a link.
    alias = tmp_path / "codex-link"
    alias.symlink_to(executables[PROVIDER])
    executables[PROVIDER] = alias
    assert observe(tmp_path)["stalled"]


@pytest.mark.parametrize("missing", [PROVIDER, HELPER])
def test_unreadable_executable_is_work(tmp_path, quiet_tree, executables, missing):
    path = executables[missing]
    lossy = path.with_name("unreadable-\ufffd")
    lossy.touch()
    for value in (os.path.relpath(path), lossy, path.with_name("vanished"), None):
        executables[missing] = value
        assert not observe(tmp_path)["stalled"]


def test_early_shell_beside_provider_only_by_symlink_is_work(tmp_path, quiet_tree, executables):
    alias = executables[PROVIDER].parent / "sh"
    alias.symlink_to(executables[TOOL])
    executables[HELPER] = alias
    assert not observe(tmp_path)["stalled"]


def test_only_the_provider_and_its_eligible_child_need_paths(tmp_path, quiet_tree, executables, monkeypatch):
    quiet_tree[TOOL] = (1, GROUP, "S", EARLY)
    lookup = peers.executable_path
    reads = []
    monkeypatch.setattr(peers, "executable_path", lambda pid: reads.append(pid) or lookup(pid))
    assert observe(tmp_path)["stalled"]
    assert reads == [PROVIDER, HELPER]
    del quiet_tree[HELPER]
    assert observe(tmp_path)["stalled"]
    assert reads == [PROVIDER, HELPER]


@pytest.mark.parametrize("provider", ["codex", "claude"])
@pytest.mark.parametrize("recorded", [None, PROVIDER])
def test_quiet_tree_with_long_command_in_its_own_group(tmp_path, quiet_tree, transcript, provider, recorded):
    transcript.write_text(event(OLD))
    os.utime(transcript, (1, 1))
    row = attempt(provider=provider, child_pid=recorded, lane_home=str(tmp_path),
                  native_session_id=SESSION, transcript_path=str(transcript))
    assert observe(tmp_path, row)["stalled"]
    # time -> sh -> gfortran -> zsh -> clang, all in the first tool's group.
    for pid in range(TOOL, TOOL + 5):
        quiet_tree[pid] = (PROVIDER if pid == TOOL else pid - 1, TOOL, "S", LATE)
    assert not observe(tmp_path, row)["stalled"]


def test_quiet_tree_with_nested_groups_below_an_early_child(tmp_path, quiet_tree):
    # Even a helper-shaped child can have work below it in other groups.
    quiet_tree[TOOL] = (HELPER, TOOL, "S", EARLY)
    quiet_tree[TOOL + 1] = (TOOL, TOOL, "S", EARLY)
    quiet_tree[TOOL + 2] = (TOOL + 1, TOOL + 2, "S", LATE)
    assert not observe(tmp_path)["stalled"]


def test_quiet_tree_with_a_second_early_leaf_is_working(tmp_path, quiet_tree, monkeypatch):
    monkeypatch.setattr(peers, "executable_path", lambda pid: pytest.fail("multiple descendants"))
    quiet_tree[TOOL] = (PROVIDER, TOOL, "S", EARLY)
    assert not observe(tmp_path)["stalled"]


@pytest.mark.parametrize("started", [LATE, "Sat Dec  1 15:58:59 2001", "", "unreadable"])
def test_quiet_tree_never_discounts_a_late_or_unknown_leaf(tmp_path, quiet_tree, started, monkeypatch):
    monkeypatch.setattr(peers, "executable_path", lambda pid: pytest.fail("ineligible child"))
    del quiet_tree[HELPER]
    quiet_tree[TOOL] = (PROVIDER, TOOL, "S", started)
    assert not observe(tmp_path)["stalled"]


@pytest.mark.parametrize("failure", ["denied", "unknown-parent"])
def test_quiet_tree_with_an_unreadable_descendant_in_another_group(tmp_path, quiet_tree, monkeypatch, failure):
    quiet_tree[TOOL] = (HELPER, TOOL, "S", LATE)
    original = procs.kernel.process

    def process(pid, *, require_access):
        if pid == TOOL:
            assert require_access
            if failure == "unknown-parent":
                return procs.KernelProcess(pid, False, pid, LATE, ppid=None)
            raise procs.InspectionError("denied")
        return original(pid, require_access=require_access)

    monkeypatch.setattr(procs.kernel, "process", process)
    assert not observe(tmp_path)["stalled"]


def test_quiet_tree_with_helper_and_finished_command_is_stalled(tmp_path, quiet_tree):
    quiet_tree[TOOL] = (PROVIDER, TOOL, "Z", LATE)
    assert observe(tmp_path)["stalled"]
    del quiet_tree[TOOL]
    assert observe(tmp_path)["stalled"]


@pytest.mark.parametrize("error", [procs.InspectionError, PermissionError])
def test_disabled_terminal_and_unknown_membership(tmp_path, directory, listing, monkeypatch, error):
    (directory / "stdout").write_text(event(OLD))
    assert not observe(tmp_path, threshold=None)["stalled"]
    assert not observe(tmp_path, attempt(state="succeeded"))["stalled"]
    assert not observe(tmp_path, attempt(pgid=None))["stalled"]
    assert not listing[1]

    def unavailable():
        raise error("unavailable")

    monkeypatch.setattr(procs.kernel, "parent_pids", unavailable)
    assert not observe(tmp_path)["stalled"]


@pytest.mark.parametrize("bad", [True, False, 0, -1, "1800", 1.0, [], {}])
def test_invalid_stall_notice_s(tmp_path, bad):
    policy = json.loads(DEFAULT_POLICY_PATH.read_bytes())
    policy["admission"]["stall_notice_s"] = bad
    path = tmp_path / "policy.json"
    path.write_text(json.dumps(policy))
    with pytest.raises(PolicyError, match=r"admission\.stall_notice_s"):
        load_policy(path)


def test_stall_notice_default_and_override(tmp_path):
    policy = json.loads(DEFAULT_POLICY_PATH.read_bytes())
    assert policy["admission"].pop("stall_notice_s") == admission_settings({})["stall_notice_s"] == 1800
    path = tmp_path / "policy.json"
    for expected in (1800, 1, None):
        if expected != 1800:
            policy["admission"]["stall_notice_s"] = expected
        path.write_text(json.dumps(policy))
        assert load_policy(path)["admission"]["stall_notice_s"] == expected


def seed(service, job_id, group, *, state="running", kind="dispatch"):
    store = service.store
    store.add_job(job_id=job_id, request_id=f"nonexistent-{job_id}", payload_digest="synthetic",
                  kind=kind, state=state, task="review", tier="standard", workdir=str(service.root),
                  prompt_path=str(service.root / "prompt.md"), sandbox="read-only")
    key = f"{job_id}/a1"
    store.add_attempt(attempt_id=key, job_id=job_id, lane_id="codex-1", seq=1, state=state,
                      model_requested="nonexistent-model", guardian_pid=group, pgid=group)
    store.add_decision(job_id, {"policy_hash": "synthetic", "chain": []}, key)
    if state == "running":
        store.acquire_lease(f"nonexistent-slot:{job_id}", key)
    directory = attempt_dir(service.root, job_id, 1)
    directory.mkdir(parents=True)
    (directory / "stdout").write_text(event(OLD))


def notice_state(service):
    return ({name: service.store.query(f"SELECT * FROM {name}") for name in (
        "jobs", "attempts", "lanes", "leases", "decisions", "events", "notices", "closures")},
        copy.deepcopy((service._admission, service._holds, service._capacity_waits)))


@pytest.mark.parametrize("case", ["shell", "helper", "touch", "partial", "oversized"])
def test_stall_observation_is_advisory(state_daemon, listing, executables, tmp_path, transcript, case):
    service, _ = state_daemon
    seed(service, JOB, GROUP)
    table, _ = listing
    table.rows[PROVIDER] = (GROUP, GROUP, "S", START)
    if case in ("shell", "helper"):
        child = TOOL if case == "shell" else HELPER
        table.rows[child] = (PROVIDER, child, "S", EARLY)
    else:
        with service.store.transaction("test.lane") as conn:
            conn.execute("UPDATE lanes SET provider='claude', home=? WHERE lane_id='codex-1'", (str(tmp_path),))
        service.store.update_attempt(f"{JOB}/a1", native_session_id=SESSION, transcript_path=str(transcript))
        transcript.write_text(event(OLD))
        if case == "partial":
            with transcript.open("a") as output:
                output.write('{"timestamp":"2001-12-01T16:59:59Z",')
        elif case == "oversized":
            transcript.write_text(json.dumps({"padding": "x" * 65536, "timestamp": OLD}) + "\n")
        transcript.touch()
    before = notice_state(service)
    [row] = service.dispatch("show", {"job_id": JOB, "activity": True})["attempts"]
    assert notice_state(service) == before
    assert row["last_activity_at"] == (None if case == "oversized" else OLD)
    assert row["stalled"] is (case in ("helper", "touch", "partial"))


def test_inspection_never_acts_and_runs_json_lines_keep_the_job_fields(state_daemon, monkeypatch, capsys, listing):
    service, _ = state_daemon
    seed(service, JOB, GROUP)
    seed(service, JOB + "-done", GROUP + 10, state="succeeded")
    store = service.store

    def call(op, args):
        if op == "capabilities":
            return {"capabilities": [protocol.JOBS_KIND_CAPABILITY]}
        assert op in {"show", "list", "why", "daemon.status"}
        return service.dispatch(op, args)

    monkeypatch.setattr(cli, "_client", lambda args: SimpleNamespace(call=call))
    monkeypatch.setattr(cli, "session_id", lambda: None)
    monkeypatch.setattr(procs, "snapshot", lambda: pytest.fail("no ps on operator reads"))

    before = notice_state(service)
    for argv in (["runs", "show", JOB], ["why", JOB]):
        assert cli.main([*argv, "--json"]) == 0
        [row] = json.loads(capsys.readouterr().out)["attempts"]
        assert (row["attempt_id"], row["last_activity_at"], row["last_activity_source"], row["stalled"]) == (
            f"{JOB}/a1", OLD, "codex-stream", True)
        assert cli.main(argv) == 0
        output = capsys.readouterr()
        assert "last activity" in output.out + output.err and "stalled" in output.out + output.err

    assert cli.main(["runs", "--json"]) == 0
    rows = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert len(rows) == 2
    for row in rows:
        assert row.pop("stalled") is (row["job_id"] == JOB)
        row.pop("last_activity_source", None)
        row.pop("last_activity_at", None)
        expected = store.get_job(row["job_id"])
        expected.pop("full_access")
        assert row == {**expected, "review": None}
    for verb in ("runs", "status"):
        assert cli.main([verb]) == 0
        text = capsys.readouterr().out
        assert "RUNNING" in text and "stalled" in text and "last activity" in text
    status = service.dispatch("daemon.status", {"activity": True})
    assert status["jobs"][0]["stalled"] and "stalled" in status["status"]
    offline = Offline(service.root)
    assert offline.show_job(JOB, activity=True)["attempts"][0]["stalled"]
    assert offline.status(activity=True)["running"][0]["stalled"]
    assert notice_state(service) == before


def test_one_process_lookup_and_only_running_attempts_on_the_returned_page(state_daemon, monkeypatch, listing):
    service, _ = state_daemon
    plan = service.store.query("EXPLAIN QUERY PLAN " + activity.LIVE)
    assert any("attempts_live" in row["detail"] for row in plan), plan
    _, calls = listing
    for i in range(10):
        seed(service, f"{JOB}-{i}", GROUP + 10 * i, state="running" if i < 2 else "succeeded")
    seed(service, JOB + "-turn", GROUP + 200, kind="turn")
    inspected = []
    original = activity._last_activity

    def read(root, row):
        inspected.append(row["job_id"])
        return original(root, row)

    monkeypatch.setattr(activity, "_last_activity", read)
    service.dispatch("list", {"activity": True})
    assert sorted(inspected) == [JOB + "-0", JOB + "-1"]
    assert calls == ["parents"]
    calls.clear()
    inspected.clear()
    service.dispatch("list", {"request_id": "nonexistent-" + JOB + "-0", "activity": True})
    assert inspected == [JOB + "-0"] and calls == ["parents"]
    for reader in (lambda: service.dispatch("daemon.status", {"activity": True}),
                   lambda: Offline(service.root).status(activity=True)):
        calls.clear()
        inspected.clear()
        reader()
        assert sorted(inspected) == [JOB + "-0", JOB + "-1", JOB + "-turn"]
        assert calls == ["parents"]
    calls.clear()
    service.policy["admission"]["stall_notice_s"] = None
    rows = service.dispatch("list", {"activity": True})["jobs"]
    assert not any(row["stalled"] for row in rows) and not calls


def test_offline_waiting_retry_keeps_receipts_without_reading_old_output(state_daemon, monkeypatch, listing):
    service, _ = state_daemon
    seed(service, JOB, GROUP, state="failed")
    service.store.update_job(JOB, state="waiting")
    offline = Offline(service.root)
    (attempt_dir(service.root, JOB, 1) / "exit.json").write_text('{"rc": 1}')
    monkeypatch.setattr(activity, "_last_activity", lambda *args: pytest.fail("read old stream"))
    [job] = offline.list_jobs(activity=True)
    assert job["receipts"] == {"exit": {"rc": 1}} and job["attempt_state"] == "failed"
    assert not job["stalled"] and not listing[1]


def test_wait_poll_and_cancel_lookup_do_not_request_activity(state_daemon, monkeypatch, listing):
    service, _ = state_daemon
    seed(service, JOB, GROUP)
    offline = Offline(service.root)

    def unexpected(*args, **kwargs):
        pytest.fail("internal lookup read activity, policy or processes")

    monkeypatch.setattr(activity, "observations", unexpected)
    monkeypatch.setattr(procs, "snapshot", unexpected)
    monkeypatch.setattr(procs, "operator_processes", unexpected)
    monkeypatch.setattr(offline, "_stall_notice_s", unexpected)
    assert service.dispatch("wait", {"last": True, "deadline_s": 0})["timeout"]
    assert "stalled" not in service.dispatch("list", {"activity": "true"})["jobs"][0]
    assert "stalled" not in service.dispatch("show", {"job_id": JOB})["attempts"][0]
    assert "attempts" not in service.dispatch("why", {"job_id": JOB})
    assert "stalled" not in service.dispatch("daemon.status", {})["jobs"][0]
    assert "stalled" not in offline.status()["running"][0]
    assert "stalled" not in offline.list_jobs(running=True, include_turns=True)[0]
    assert "stalled" not in offline.show_job(JOB)["attempts"][0]
    monkeypatch.setattr(offline, "show_job", unexpected)
    monkeypatch.setattr("subfleet.offline.load_policy", unexpected)
    state, target = offline._cancel_target(JOB)
    assert (state, target["attempt_id"], target["guardian_pid"]) == ("running", f"{JOB}/a1", GROUP)
    assert not listing[1]


def test_doctor_and_reap_use_plain_status_and_ledger(state_daemon, monkeypatch, listing):
    service, _ = state_daemon
    seed(service, JOB, GROUP)
    offline = Offline(service.root)

    def call(op, args=None):
        assert op == "daemon.status" and "activity" not in (args or {})
        return service.dispatch(op, args or {})

    client = SimpleNamespace(call=call)
    monkeypatch.setattr(doctor, "Client", lambda *a, **kw: client)
    monkeypatch.setattr(cli, "_client", lambda args: client)
    monkeypatch.setattr(cli, "_offline", lambda args: offline)
    monkeypatch.setattr(procs, "liveness", lambda *args: "alive")
    monkeypatch.setattr(activity, "observations", lambda *a: pytest.fail("unexpected activity"))
    monkeypatch.setattr(offline, "_stall_notice_s", lambda: pytest.fail("unexpected policy read"))
    for check in (doctor.check_daemon_environment, doctor.check_daemon_lane_credentials, doctor.check_descriptors_live):
        check(service.root)
    assert cli.main(["runs", "reap", "--json"]) == 0
    assert not listing[1]


def test_offline_cli_views_opt_in(state_daemon, monkeypatch, capsys, listing):
    service, _ = state_daemon
    seed(service, JOB, GROUP)

    def down(*args):
        raise cli.DaemonUnavailable("nonexistent daemon")

    monkeypatch.setattr(cli, "_client", down)
    monkeypatch.setattr(cli, "_offline", lambda args: Offline(service.root))
    for command, key in ((["runs"], None), (["runs", "show", JOB], "attempts"), (["status"], "running")):
        assert cli.main([*command, "--json"]) == 0
        result = json.loads(capsys.readouterr().out)
        assert (result[key][0] if key else result)["stalled"]
    assert listing[1] == ["parents"] * 3


@pytest.mark.parametrize("state", ["starting", "running", "finalizing"])
def test_exit_receipt_ends_activity_before_store_catches_up(state_daemon, state, monkeypatch, listing):
    service, _ = state_daemon
    seed(service, JOB, GROUP)
    service.store.update_attempt(f"{JOB}/a1", state=state)
    offline = Offline(service.root)
    args = {"job_id": JOB, "activity": True}
    before = service.dispatch("show", args)["attempts"][0]
    assert before["last_activity_at"] == OLD
    assert before["stalled"] is (state == "running")
    listing[1].clear()
    receipt = {"rc": 0, "child_pid": GROUP + 1}
    (attempt_dir(service.root, JOB, 1) / "exit.json").write_text(json.dumps(receipt))
    monkeypatch.setattr(activity, "_codex", lambda *_: pytest.fail("read output after exit"))
    for row in (service.dispatch("show", args)["attempts"][0], service.dispatch("why", args)["attempts"][0],
                service.dispatch("list", {"activity": True})["jobs"][0],
                service.dispatch("daemon.status", {"activity": True})["jobs"][0],
                offline.show_job(JOB, activity=True)["attempts"][0]):
        assert {k: row[k] for k in ENDED} == ENDED
    jobs, status = offline.list_jobs(activity=True), offline.status(activity=True)
    for row in (jobs[0], status["running"][0]):
        assert row["receipts"]["exit"] == receipt
        assert {k: row[k] for k in ENDED} == ENDED
    for text in (cli.format_runs(jobs), cli.format_status(status)):
        assert "EXITED" in text and "stalled" not in text
    assert not listing[1]


def test_ledger_binds_claude_path_and_start_to_attempt(state_daemon, listing):
    service, _ = state_daemon
    seed(service, JOB, GROUP)
    home = service.root / "nonexistent-lane"
    transcript = home / "projects" / "nonexistent-project" / f"{SESSION}.jsonl"
    transcript.parent.mkdir(parents=True)
    transcript.write_text(event("2001-12-01T15:59:59Z"))
    os.utime(transcript, (1, 1))
    with service.store.transaction("test.lane") as conn:
        conn.execute("UPDATE lanes SET provider='claude', home=? WHERE lane_id='codex-1'", (str(home),))
    service.store.update_attempt(f"{JOB}/a1", native_session_id=SESSION, started_at=OLD)
    launch = attempt_dir(service.root, JOB, 1) / "launch.json"
    launch.write_text(json.dumps({"notes": {"transcript_path": str(transcript)}}))
    args = {"job_id": JOB, "activity": True}
    for row in (service.dispatch("show", args)["attempts"][0], service.dispatch("why", args)["attempts"][0],
                service.dispatch("list", {"activity": True})["jobs"][0],
                Offline(service.root).show_job(JOB, activity=True)["attempts"][0]):
        assert row["last_activity_at"] == OLD and row["last_activity_source"] == "claude-transcript"
        assert "lane_home" not in row
    service.store.update_attempt(f"{JOB}/a1", native_session_id="nonexistent-different")
    assert service.dispatch("show", args)["attempts"][0]["last_activity_source"] == "none"


@pytest.fixture
def quiet_groups(tmp_path, directory, listing):
    (directory / "stdout").write_text(event(OLD))
    table, _ = listing
    other = GROUP + 10
    table.rows[other] = (1, other, "S", START)
    table.rows[other + 1] = (other, other, "S", START)
    second = attempt_dir(tmp_path, JOB, 2)
    second.mkdir()
    (second / "stdout").write_text(event(OLD))
    return [attempt(), attempt(seq=2, attempt_id=f"{JOB}/a2", pgid=other, guardian_pid=other)]


def test_quiet_groups_share_one_listing(tmp_path, quiet_groups, listing, monkeypatch):
    table, calls = listing
    table.rows[TOOL] = (quiet_groups[1]["guardian_pid"] + 1, TOOL, "S", LATE)
    monkeypatch.setattr(procs, "_read", lambda *a: pytest.fail("unexpected subprocess"))
    idle, working = activity.observations(tmp_path, quiet_groups, 1800, now=NOW).values()
    assert idle["stalled"] and not working["stalled"]
    assert calls == ["parents"]


@pytest.mark.parametrize("failure", [errno.EPERM, errno.EACCES, errno.ESRCH])
@pytest.mark.parametrize("parent", [PROVIDER, HELPER])
def test_denied_descendant_is_not_a_vanished_process(tmp_path, quiet_tree, quiet_groups, monkeypatch,
                                                    listing, failure, parent):
    quiet_tree[TOOL] = (parent, TOOL, "S", LATE)
    kernel = procs.Darwin()
    inspected = []

    def denied(pid, *args):
        assert pid == TOOL
        inspected.append(pid)
        ctypes.set_errno(failure)
        return 0

    original = procs.kernel.process

    def process(pid, *, require_access):
        if pid == TOOL:
            return kernel.process(pid, require_access=require_access)
        return original(pid, require_access=require_access)

    monkeypatch.setattr(kernel, "readable", True)
    monkeypatch.setattr(kernel, "_pidinfo", denied)
    monkeypatch.setattr(procs.kernel, "process", process)
    if failure == errno.EPERM:
        assert kernel.process(TOOL) is None  # the census still skips other users
        inspected.clear()
    first, idle = activity.observations(tmp_path, quiet_groups, 1800, now=NOW).values()
    assert first["stalled"] is (failure == errno.ESRCH)
    assert idle["stalled"]
    assert listing[1] == ["parents"] and inspected == [TOOL]


@pytest.mark.parametrize("started", [EARLY, LATE])
def test_vanished_helper_cannot_hide_its_live_descendant(tmp_path, quiet_tree, monkeypatch, started):
    quiet_tree[TOOL] = (HELPER, TOOL, "S", started)
    monkeypatch.setattr(peers, "executable_path", lambda pid: pytest.fail("indirect child"))
    original = procs.kernel.process

    def process(pid, *, require_access):
        if pid != HELPER:
            return original(pid, require_access=require_access)

    monkeypatch.setattr(procs.kernel, "process", process)
    assert not observe(tmp_path)["stalled"]
    del quiet_tree[TOOL]
    assert observe(tmp_path)["stalled"]


def test_status_and_why_reuse_the_shared_registry(state_daemon, monkeypatch, listing):
    service, _ = state_daemon
    seed(service, JOB, GROUP)
    service.policy["admission"]["stall_notice_s"] = None
    # The desktop check and priority caller names share one observation.
    service.policy["admission"]["priority_callers"] = ["nonexistent-caller"]
    service._registry = (0, None)
    seen = []
    monkeypatch.setattr(registry, "listing", lambda: seen.append("registry") or registry.Listing((), (GROUP + 99,)))
    monkeypatch.setattr(procs, "snapshot", lambda: seen.append("snapshot") or procs.ProcessTable({}))
    for _ in range(2):
        assert not service.dispatch("daemon.status", {"activity": True})["jobs"][0]["stalled"]
    assert not service.dispatch("why", {"job_id": JOB, "activity": True})["attempts"][0]["stalled"]
    assert seen == ["registry", "snapshot"]
    assert service._registry[1] is not None
    assert not listing[1]


def test_oversized_launch_is_unknown(tmp_path, directory, transcript, listing):
    transcript.write_text(event(OLD))
    row = attempt(provider="claude", lane_home=str(tmp_path), native_session_id=SESSION)
    launch = directory / "launch.json"
    notes = {"transcript_path": str(transcript)}
    launch.write_text(json.dumps({"notes": notes}) + " " * 65536)
    assert observe(tmp_path, row)["last_activity_source"] == "none"
    assert not listing[1]


def test_retries_keep_separate_clocks_and_offline_policy_can_disable_notices(state_daemon, listing):
    service, _ = state_daemon
    seed(service, JOB, GROUP)
    service.store.update_attempt(f"{JOB}/a1", state="failed")
    service.store.add_attempt(job_id=JOB, attempt_id=f"{JOB}/a2", seq=2, state="running",
                              lane_id="codex-1", model_requested="nonexistent-model", pgid=GROUP,
                              guardian_pid=GROUP)
    second = attempt_dir(service.root, JOB, 2)
    second.mkdir()
    newer = "2001-12-01T16:20:00Z"
    (second / "stdout").write_text(event(newer))
    for op in ("show", "why"):
        rows = service.dispatch(op, {"job_id": JOB, "activity": True})["attempts"]
        assert [(row["last_activity_at"], row["stalled"]) for row in rows] == [(None, False), (newer, True)]
        assert rows[0]["last_activity_source"] == "ended"
    path = service.root / "policy.json"
    policy = json.loads(path.read_text())
    policy["admission"]["stall_notice_s"] = None
    path.write_text(json.dumps(policy))
    listing[1].clear()
    offline = Offline(service.root)
    assert not offline.list_jobs(activity=True)[0]["stalled"]
    assert not offline.show_job(JOB, activity=True)["attempts"][1]["stalled"]
    assert not offline.status(activity=True)["running"][0]["stalled"]
    assert not listing[1]
