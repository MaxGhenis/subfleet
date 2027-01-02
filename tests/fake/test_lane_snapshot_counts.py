"""C-6.8: admission counts failed workspace checks and start snapshots separately."""

import subprocess

import pytest

from subfleet import daemon as daemon_module
from subfleet.adapters.registry import register
from tests.fake import test_state_contract
from tests.fake.test_admission_liveness import _turn_in
from tests.fake.test_salvage_finalization import TransientAdapter, events, job_notices
from tests.fake.test_state_contract import receipt_fixture, reserve
from tests.fake.test_workspace_contract import repository

state_daemon = test_state_contract.state_daemon


def timeout(*args, **kwargs):
    raise subprocess.TimeoutExpired(["git", "-C", ".", "rev-parse", "HEAD"], 1)


def writer(daemon, harness):
    repository(daemon, harness)
    return daemon.dispatch("submit", harness.submit_args(sandbox="workspace-write", in_place=True))["job_id"]


def look(daemon, job):
    daemon.store.update_job(job, next_check_at=None)
    daemon._admit()
    return daemon._job(job)["state"]


@pytest.mark.parametrize("kind", ["in-place", "retry", "turn"])
def test_good_looks_without_a_lane_clear_timeouts(state_daemon, monkeypatch, kind):
    daemon, harness = state_daemon
    if kind == "turn":
        root = repository(daemon, harness)
        monkeypatch.setattr(daemon.conversations, "admission_hold", lambda job: None)
        job = _turn_in(daemon, harness, 1, workdir=root)
        monkeypatch.setitem(daemon.policy["conversations"], "max_active_turns", 0)
    elif kind == "retry":
        repository(daemon, harness)
        job, attempt, adir = reserve(daemon, harness, sandbox="workspace-write", in_place=False)
        register("codex", TransientAdapter)
        daemon._finalize(receipt_fixture(daemon, attempt, adir))
        assert daemon._job(job)["worktree"] and not daemon._job(job)["in_place"]
    else:
        job = writer(daemon, harness)
    monkeypatch.setitem(daemon.policy["caps"], "max_active_attempts", 0)
    monkeypatch.setitem(daemon.policy["caps"], "workspace_retry_max", 2)
    for _ in range(3):
        with monkeypatch.context() as slow:
            slow.setattr(daemon_module, "git_head", timeout)
            assert look(daemon, job) == "waiting"
            assert daemon._job(job)["wait_reason"] == "workspace"
        for _ in range(5):
            assert look(daemon, job) == "waiting"
            assert daemon._job(job)["wait_reason"] == "capacity"
    assert [e["deferrals"] for e in events(daemon, job, "job.workspace_deferred")] == [1, 1, 1]


@pytest.mark.parametrize("mixed", [False, True])
def test_snapshot_timeouts_exhaust_only_their_own_retries(state_daemon, monkeypatch, mixed):
    daemon, harness = state_daemon
    job = writer(daemon, harness)
    monkeypatch.setitem(daemon.policy["caps"], "workspace_retry_max", 2)

    def slow_snapshot(*args, **kwargs):
        raise subprocess.TimeoutExpired(["git", "-C", ".", "add", "-A"], 1)

    monkeypatch.setattr(daemon_module, "working_tree", slow_snapshot)
    for _ in range(2):
        assert look(daemon, job) == "waiting"
        if mixed:
            with monkeypatch.context() as slow:
                slow.setattr(daemon_module, "git_head", timeout)
                assert look(daemon, job) == "waiting"
            with monkeypatch.context() as full:
                full.setitem(daemon.policy["caps"], "max_active_attempts", 0)
                assert look(daemon, job) == "waiting"
    assert look(daemon, job) == "failed"
    counts = [e["deferrals"] for e in events(daemon, job, "job.workspace_deferred")]
    assert counts == ([1, 1, 2, 1] if mixed else [1, 2])
    assert "workspace preparation failed after 2 retries: TimeoutExpired: git add" in job_notices(daemon, job)[0]
    assert not daemon.store.list_attempts(job) and not daemon.store.list_leases()


def test_withdrawal_during_a_retry_forgets_both_counts(state_daemon, monkeypatch):
    daemon, harness = state_daemon
    job = writer(daemon, harness)
    monkeypatch.setattr(daemon_module, "working_tree", timeout)
    assert look(daemon, job) == "waiting"
    monkeypatch.setattr(daemon_module, "git_head", timeout)
    assert look(daemon, job) == "waiting"
    assert [e["deferrals"] for e in events(daemon, job, "job.workspace_deferred")] == [1, 1]

    def withdraw(*args, **kwargs):
        daemon.dispatch("kill", {"job_id": job})
        timeout()

    monkeypatch.setattr(daemon_module, "git_head", withdraw)
    assert look(daemon, job) == "cancelled"
    assert job not in daemon._workspace_deferrals and job not in daemon._snapshot_deferrals


def test_first_snapshot_timeout_counts_when_the_cut_tree_is_reused(state_daemon, monkeypatch):
    daemon, harness = state_daemon
    repository(daemon, harness)
    job = daemon.dispatch("submit", harness.submit_args(sandbox="workspace-write", in_place=False))["job_id"]
    monkeypatch.setitem(daemon.policy["caps"], "workspace_retry_max", 1)
    monkeypatch.setattr(daemon_module, "working_tree", timeout)
    assert look(daemon, job) == "waiting"
    assert (daemon.root / "worktrees" / job).is_dir()
    assert look(daemon, job) == "failed"
    assert job not in daemon._workspace_deferrals and job not in daemon._snapshot_deferrals
