"""C-6.25: synthetic streams, transcript files, process groups and store only."""

from __future__ import annotations

import copy
import json
import os
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from subfleet import activity, cli, procs, protocol, render
from subfleet.contracts import attempt_dir
from subfleet.procs import operator_processes
from subfleet.sessions import registry
from subfleet.offline import Offline
from subfleet.policy import DEFAULT_POLICY_PATH, PolicyError, admission_settings, load_policy
from tests.fake.test_state_contract import state_daemon  # noqa: F401

NOW = datetime(2001, 12, 1, 17, tzinfo=timezone.utc)
JOB = "nonexistent-notice-429"
GROUP = 987651
OLD = "2001-12-01T16:00:00Z"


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
def listing(monkeypatch):
    calls = []
    table = procs.ProcessTable({GROUP: (1, GROUP, "S", "guardian"),
                                GROUP + 1: (GROUP, GROUP, "S", "provider")})

    def read(*, groups=None, pids=None):
        assert pids is None, "these fixtures have no registry entries"
        calls.append(groups)
        return table

    monkeypatch.setattr(procs, "operator_processes", read)
    return table, calls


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


def test_app_server_tail_is_bounded_and_partial_last_record_is_ignored(tmp_path, directory, monkeypatch):
    stream = directory / "stdout"
    stream.write_bytes(b"x" * 200_000 + b'\n{"method":"item/completed","params":{"timestamp":"'
                       + OLD.encode() + b'"}}\n{"method":')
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
    assert observe(tmp_path)["last_activity_at"] == OLD
    assert reads == [(stream.stat().st_size - 65536, 65536)]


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
    assert listing[1] == [{GROUP}]


@pytest.mark.parametrize("recorded", [True, False])
def test_claude_transcript_write_with_stored_or_launch_path(tmp_path, directory, recorded):
    transcript = tmp_path / "nonexistent-session.jsonl"
    transcript.write_text(event(OLD))
    row = attempt(provider="claude")
    if recorded:
        row["transcript_path"] = str(transcript)
    else:
        (directory / "launch.json").write_text(json.dumps({"notes": {"transcript_path": str(transcript)}}))
    for age in (3600, 10):
        stamp = NOW - timedelta(seconds=age)
        os.utime(transcript, (stamp.timestamp(), stamp.timestamp()))
        assert observe(tmp_path, row) == {
            "last_activity_source": "claude-transcript", "stalled": age > 1800,
            "last_activity_at": stamp.isoformat().replace("+00:00", "Z")}
    transcript.unlink()
    transcript.symlink_to(directory / "stdout")
    (directory / "stdout").write_text(event(OLD))
    assert observe(tmp_path, row)["last_activity_source"] == "none"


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


@pytest.mark.parametrize("recorded", [None, GROUP + 1])
def test_live_child_prevents_notice_zombie_does_not(tmp_path, directory, listing, recorded):
    (directory / "stdout").write_text(event(OLD))
    table, _ = listing
    table.rows[GROUP + 2] = (GROUP + 1, GROUP, "S", "worker")
    assert not observe(tmp_path, attempt(child_pid=recorded))["stalled"]
    table.rows[GROUP + 2] = (GROUP + 1, GROUP, "Z", "worker")
    assert observe(tmp_path, attempt(child_pid=recorded))["stalled"]


def test_disabled_terminal_and_unknown_membership(tmp_path, directory, listing, monkeypatch):
    (directory / "stdout").write_text(event(OLD))
    assert not observe(tmp_path, threshold=None)["stalled"]
    assert not observe(tmp_path, attempt(state="succeeded"))["stalled"]
    assert not observe(tmp_path, attempt(pgid=None))["stalled"]
    assert not listing[1]

    def unavailable(**kwargs):
        raise procs.InspectionError("unavailable")

    monkeypatch.setattr(procs, "operator_processes", unavailable)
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

    def state():
        return ({name: store.query(f"SELECT * FROM {name}") for name in (
            "jobs", "attempts", "lanes", "leases", "decisions", "events", "notices", "closures")},
            copy.deepcopy((service._admission, service._holds, service._capacity_waits)))

    before = state()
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
    status = service.dispatch("daemon.status", {})
    assert status["jobs"][0]["stalled"] and "stalled" in status["status"]
    offline = Offline(service.root)
    assert offline.show_job(JOB)["attempts"][0]["stalled"]
    assert offline.status()["running"][0]["stalled"]
    assert state() == before


def test_one_process_lookup_and_only_running_attempts_on_the_returned_page(state_daemon, monkeypatch, listing):
    service, _ = state_daemon
    plan = service.store.query("EXPLAIN QUERY PLAN " + activity.RUNNING)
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
    service.dispatch("list", {})
    assert sorted(inspected) == [JOB + "-0", JOB + "-1"]
    assert calls == [{GROUP, GROUP + 10}]
    calls.clear()
    inspected.clear()
    service.dispatch("list", {"request_id": "nonexistent-" + JOB + "-0"})
    assert inspected == [JOB + "-0"] and calls == [{GROUP}]
    for reader in (lambda: service.dispatch("daemon.status", {}), Offline(service.root).status):
        calls.clear()
        inspected.clear()
        reader()
        assert sorted(inspected) == [JOB + "-0", JOB + "-1", JOB + "-turn"]
        assert calls == [{GROUP, GROUP + 10, GROUP + 200}]
    calls.clear()
    service.policy["admission"]["stall_notice_s"] = None
    rows = service.dispatch("list", {})["jobs"]
    assert not any(row["stalled"] for row in rows) and not calls


def test_offline_waiting_retry_keeps_receipt_field_without_reading_old_files(state_daemon, monkeypatch, listing):
    service, _ = state_daemon
    seed(service, JOB, GROUP, state="failed")
    service.store.update_job(JOB, state="waiting")
    offline = Offline(service.root)
    monkeypatch.setattr(offline, "receipts", lambda *args: pytest.fail("read old receipts"))
    monkeypatch.setattr(activity, "_last_activity", lambda *args: pytest.fail("read old stream"))
    [job] = offline.list_jobs()
    assert job["receipts"] == {} and job["attempt_state"] == "failed"
    assert not job["stalled"] and not listing[1]


def test_registry_lookup_does_not_list_processes_and_groups_share_one_listing(monkeypatch):
    seen = []
    members = {GROUP: GROUP, GROUP + 1: GROUP, GROUP + 2: GROUP + 2, GROUP + 3: GROUP + 3}

    def inspect(pid):
        return procs.KernelProcess(pid, False, 1, "synthetic", ppid=GROUP)

    kernel = SimpleNamespace(pids=lambda: seen.append("list") or members.keys(), process=inspect)
    monkeypatch.setattr(procs, "kernel", kernel)
    monkeypatch.setattr(procs.os, "getpgid", members.__getitem__)
    monkeypatch.setattr(procs, "_read", lambda *a: pytest.fail("unexpected subprocess"))
    assert operator_processes(pids={GROUP}).group(GROUP) == {GROUP}
    assert not seen
    table = operator_processes(groups={GROUP, GROUP + 2})
    assert table.group(GROUP) == {GROUP, GROUP + 1}
    assert table.group(GROUP + 2) == {GROUP + 2}
    assert not table.group(GROUP + 3)
    assert seen == ["list"]


def test_status_and_why_validate_only_registry_pids_when_no_quiet_attempt(state_daemon, monkeypatch):
    service, _ = state_daemon
    seed(service, JOB, GROUP)
    service.policy["admission"]["stall_notice_s"] = None
    # The desktop check and priority caller names share one observation.
    service.policy["admission"]["priority_callers"] = ["nonexistent-caller"]
    service._registry = (0, None)
    seen = []
    monkeypatch.setattr(registry, "listing", lambda: registry.Listing((), (GROUP + 99,)))
    monkeypatch.setattr(procs, "snapshot", lambda: pytest.fail("unexpected process listing"))
    monkeypatch.setattr(procs, "operator_processes", lambda *, pids: seen.append(pids) or procs.ProcessTable({}))
    assert not service.dispatch("daemon.status", {})["jobs"][0]["stalled"]
    assert not service.dispatch("why", {"job_id": JOB})["attempts"][0]["stalled"]
    assert seen == [{GROUP + 99}, {GROUP + 99}]
    assert service._registry == (0, None)


def test_oversized_launch_or_unchanged_resumed_transcript_is_unknown(tmp_path, directory, listing):
    transcript = tmp_path / "nonexistent-resume.jsonl"
    transcript.write_text(event(OLD))
    row = attempt(provider="claude")
    launch = directory / "launch.json"
    notes = {"transcript_path": str(transcript), "transcript_offset": transcript.stat().st_size}
    launch.write_text(json.dumps({"notes": notes}))
    assert observe(tmp_path, row)["last_activity_source"] == "none"
    notes["transcript_offset"] = 0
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
        rows = service.dispatch(op, {"job_id": JOB})["attempts"]
        assert [(row["last_activity_at"], row["stalled"]) for row in rows] == [(OLD, False), (newer, True)]
    path = service.root / "policy.json"
    policy = json.loads(path.read_text())
    policy["admission"]["stall_notice_s"] = None
    path.write_text(json.dumps(policy))
    listing[1].clear()
    offline = Offline(service.root)
    assert not offline.list_jobs()[0]["stalled"]
    assert not offline.show_job(JOB)["attempts"][1]["stalled"]
    assert not offline.status()["running"][0]["stalled"]
    assert not listing[1]
