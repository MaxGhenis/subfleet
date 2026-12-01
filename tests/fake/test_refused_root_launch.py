"""D-READ-ROOT1 (part 2): the daemon refuses a non-Claude launch whose job is in a refused root.

The job ends with code 7 and the fix, without another attempt and without a launch; the
same job on a Claude lane launches. Unit tests cover the matching (tests/unit/test_refused_roots.py).
"""

from __future__ import annotations

import json
import os

import pytest

from subfleet import daemon as module, protocol
from subfleet.procs import Containment
from subfleet.refusals import HANDLER_MESSAGES
from tests.fake.test_daemon_launch import launch_state  # noqa: F401
from tests.fake.test_prompt_seam import prepare


@pytest.mark.parametrize("model", ["astra", "haiku"])
@pytest.mark.parametrize("sandbox", ["read-only", "workspace-write"])
def test_a_job_in_a_refused_root_never_reaches_a_codex_lane(launch_state, monkeypatch, model, sandbox):
    from subfleet.cli import _wait_summary, exit_for_job

    daemon, harness, calls, lane = prepare(launch_state, monkeypatch, model, sandbox)
    # Finalizing the refused attempt looks for its processes: none ran (no guardian started).
    monkeypatch.setattr(module.procs, "snapshot", lambda: module.procs.ProcessTable(
        {os.getpid(): (1, os.getpgrp(), "S", "fixture-start")}, "fixture-boot"))
    monkeypatch.setattr(module.procs, "group_members", lambda *args: {})
    monkeypatch.setattr(module.procs, "containment", lambda *args, **kwargs: Containment())
    # Nothing ran in the folder, so there is nothing to salvage (the fixture's baseline is no commit).
    monkeypatch.setattr(daemon, "_salvage", lambda job, a, **kwargs: ([], None, {}))
    daemon.policy["read_root"] = {"refused_roots": [str(harness.workdir)]}
    job_id = daemon.dispatch("submit", harness.submit_args(pinned_model=model, sandbox=sandbox, in_place=True,
                                                           max_attempts=3))["job_id"]
    daemon._admit()
    attempt, = daemon.store.list_attempts(job_id)
    daemon._launch(attempt)
    if lane.provider == "claude":
        assert len(calls) == 1                     # Claude lanes are not limited by this policy
        return
    assert calls == []
    daemon._finalize(daemon.store.get_attempt(attempt["attempt_id"]))
    daemon._admit()
    assert daemon.store.get_job(job_id)["state"] == "failed"
    assert len(daemon.store.list_attempts(job_id)) == 1
    payload, = daemon.wait(protocol.WaitArgs(job_ids=[job_id], deadline_s=0))["jobs"]
    assert exit_for_job(payload) == 7
    assert HANDLER_MESSAGES["refused-root"][1] in _wait_summary(payload)


@pytest.mark.parametrize("held", ["submitted-folder", "common-folder"])
def test_a_worktree_of_a_refused_folder_is_refused_by_the_folder_submit_named(launch_state, monkeypatch, tmp_path,
                                                                              held):
    """A Codex job starts in its worktree, outside the refused folder; the daemon checks the folder
    submit named, and the repository common folder submit recorded, as well, so a checkout of the
    refused folder never reaches the lane."""
    daemon, harness, calls, lane = prepare(launch_state, monkeypatch, "astra", "read-only")
    monkeypatch.setattr(module.procs, "snapshot", lambda: module.procs.ProcessTable(
        {os.getpid(): (1, os.getpgrp(), "S", "fixture-start")}, "fixture-boot"))
    monkeypatch.setattr(module.procs, "group_members", lambda *args: {})
    monkeypatch.setattr(module.procs, "containment", lambda *args, **kwargs: Containment())
    elsewhere = tmp_path / "worktree-elsewhere"
    elsewhere.mkdir()
    monkeypatch.setattr(daemon, "_launch_dir", lambda job, provider=None: str(elsewhere))
    common = tmp_path / "held-repo" / ".git"
    common.mkdir(parents=True)
    refused = harness.workdir if held == "submitted-folder" else common.parent
    daemon.policy["read_root"] = {"refused_roots": [str(refused)]}
    job_id = daemon.dispatch("submit", harness.submit_args(pinned_model="astra", sandbox="read-only",
                                                           in_place=True))["job_id"]
    manifest_path = daemon.root / "jobs" / job_id / "manifest.json"
    manifest = json.loads(manifest_path.read_text())
    manifest.setdefault("workspace", {})["common_dir"] = str(common)
    manifest_path.write_text(json.dumps(manifest))
    daemon._admit()
    attempt, = daemon.store.list_attempts(job_id)
    daemon._launch(attempt)
    assert calls == []
    daemon._finalize(daemon.store.get_attempt(attempt["attempt_id"]))
    assert daemon.store.get_job(job_id)["state"] == "failed"
    # Beside the refused folder the same launch goes ahead.
    daemon.policy["read_root"] = {"refused_roots": [str(tmp_path / "other")]}
    second = daemon.dispatch("submit", harness.submit_args(pinned_model="astra", sandbox="read-only", in_place=True,
                                                           request_id="refused-root-second"))["job_id"]
    daemon._admit()
    attempt, = daemon.store.list_attempts(second)
    daemon._launch(attempt)
    assert len(calls) == 1
