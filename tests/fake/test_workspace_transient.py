"""C-6.8: a workspace preparation failure is recorded, and a transient one waits.

Incident, 2026-09-20: under a load average near 10 a writable job went from
queued to failed in 19 s with "workspace preparation failed", no attempt, and
nothing in daemon.log. The snapshot's git calls were capped at 15 s, the
exception was discarded, and the failure was terminal. Twelve jobs since
2026-09-19 ended that way, read-only ones included.
"""

import errno
import json
import os
import shutil
import signal
import stat
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

from subfleet.adapters.base import AdapterError
from subfleet.daemon import after
from subfleet.salvage import SalvageError
from tests.fake.notice_invariant import notice_without_capability
from tests.fake.test_state_contract import state_daemon
from tests.fake.test_workspace_contract import repository
from tests.unit.test_salvage import git

REAL_GIT = shutil.which("git")


@pytest.fixture
def slow_git(tmp_path, monkeypatch):
    """A `git` first on PATH that sleeps past any cap while its marker exists."""
    bindir = tmp_path / "fake-bin"
    bindir.mkdir()
    marker = tmp_path / "git-is-slow"
    script = bindir / "git"
    # `exec`: the sleep is the process the cap kills, so no orphan outlives a test.
    script.write_text(f'#!/bin/sh\nif [ -e "{marker}" ]; then exec sleep 30; fi\nexec "{REAL_GIT}" "$@"\n')
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ['PATH']}")
    return marker


def events(daemon, job_id, kind):
    return [json.loads(row["data_json"]) for row in daemon.store.list_events(job_id) if row["kind"] == kind]


def due(daemon, job_id):
    """Make the job's next check due without sleeping through its backoff."""
    daemon.store.update_job(job_id, next_check_at=after(-1))


def log_text(daemon):
    daemon._log_handler.flush()
    return (daemon.root / "daemon.log").read_text()


@pytest.mark.parametrize("sandbox,in_place", [("workspace-write", True), ("read-only", False)])
def test_c6_8_git_past_its_cap_requeues_and_the_next_pass_admits(state_daemon, slow_git, sandbox, in_place):
    """C-6.8 the incident itself: git runs past the cap, the job waits, then it is admitted."""
    daemon, harness = state_daemon
    repository(daemon, harness)
    daemon.policy["caps"]["workspace_git_timeout_s"] = 1
    job_id = daemon.dispatch("submit", harness.submit_args(sandbox=sandbox, in_place=in_place))["job_id"]

    slow_git.touch()
    daemon._admit()

    job = daemon.store.get_job(job_id)
    assert (job["state"], job["wait_reason"], job["rc"]) == ("waiting", "workspace", None)
    assert job["next_check_at"] > after(0) and job["finished_at"] is None
    assert daemon.store.list_attempts(job_id) == []
    assert daemon.store.list_notices() == [] and daemon.store.list_leases() == []
    [record] = events(daemon, job_id, "job.workspace_deferred")
    assert record["error_type"] == "TimeoutExpired"
    assert "timed out after 1 s" in record["error"] and record["deferrals"] == 1
    shown = daemon.dispatch("show", {"job_id": job_id})["workspace"]
    assert shown["event"] == "job.workspace_deferred" and shown["error_type"] == "TimeoutExpired"
    text = log_text(daemon)
    assert job_id in text and "TimeoutExpired" in text and "deferred 1/" in text

    # Until its retry the job keeps its start on the lane it would take (C-6.9, `start_lane`):
    # a later job that selects that lane waits behind it.
    slow_git.unlink()
    other = daemon.dispatch("submit", harness.submit_args())["job_id"]
    daemon._admit()
    hold = daemon._holds[other]
    assert daemon.store.list_attempts(other) == [] and daemon.store.get_job(job_id)["state"] == "waiting"
    assert (hold["reason"], hold["behind"]) == ("behind-older-job", job_id)

    due(daemon, job_id)
    daemon._admit()
    job = daemon.store.get_job(job_id)
    assert (job["state"], job["wait_reason"], job["next_check_at"]) == ("running", None, None)
    [attempt] = daemon.store.list_attempts(job_id)
    assert attempt["state"] == "reserved" and attempt["baseline_tree"]
    assert events(daemon, job_id, "job.workspace_ready") == [{}]
    assert daemon._workspace_deferrals == {}
    # It has started, so it keeps nothing: the later job starts on that lane too.
    [later] = daemon.store.list_attempts(other)
    assert (later["state"], later["lane_id"]) == ("reserved", hold["start_lane"])


def failing_workspace(monkeypatch, daemon, exc):
    calls = []

    def raise_it(job):
        calls.append(job["job_id"])
        raise exc
    monkeypatch.setattr(daemon, "_workspace", raise_it)
    return calls


def test_c6_8_a_transient_failure_past_the_retry_limit_fails_with_its_cause(state_daemon, monkeypatch):
    """C-6.8 the wait is bounded, and the terminal notice names what kept failing."""
    daemon, harness = state_daemon
    repository(daemon, harness)
    daemon.policy["caps"]["workspace_retry_max"] = 2
    job_id = daemon.dispatch("submit", harness.submit_args())["job_id"]
    failing_workspace(monkeypatch, daemon, subprocess.TimeoutExpired(
        ["git", "-C", str(harness.workdir), "add", "-A"], 15))

    delays = []
    for _ in range(2):
        daemon._admit()
        assert daemon.store.get_job(job_id)["state"] == "waiting"
        due(daemon, job_id)
    daemon._admit()

    job = daemon.store.get_job(job_id)
    assert (job["state"], job["rc"]) == ("failed", 1) and job["started_at"] is None
    [notice] = daemon.store.list_notices()
    assert "workspace preparation failed after 2 retries: TimeoutExpired: git add timed out after 15 s" in notice["text"]
    assert [r["deferrals"] for r in events(daemon, job_id, "job.workspace_deferred")] == [1, 2]
    [failed] = events(daemon, job_id, "job.workspace_failed")
    assert failed["error_type"] == "TimeoutExpired" and failed["transient"] is True
    assert daemon.dispatch("show", {"job_id": job_id})["workspace"]["event"] == "job.workspace_failed"
    assert "workspace preparation failed: TimeoutExpired" in log_text(daemon)
    assert daemon._workspace_deferrals == {} and daemon.store.list_leases() == []


def test_c6_8_backoff_doubles_from_five_seconds_to_the_ceiling(state_daemon, monkeypatch):
    """C-6.8 5 s, doubling, never beyond 300 s."""
    daemon, harness = state_daemon
    repository(daemon, harness)
    daemon.policy["caps"]["workspace_retry_max"] = 9
    job_id = daemon.dispatch("submit", harness.submit_args())["job_id"]
    failing_workspace(monkeypatch, daemon, OSError(errno.EAGAIN, "Resource temporarily unavailable"))
    observed = []
    real_after = after
    monkeypatch.setattr("subfleet.daemon.after", lambda seconds: observed.append(seconds) or real_after(seconds))
    for _ in range(9):
        daemon._admit()
        due(daemon, job_id)
    assert observed == [5, 10, 20, 40, 80, 160, 300, 300, 300]
    assert {r["error_type"] for r in events(daemon, job_id, "job.workspace_deferred")} == {"BlockingIOError"}


@pytest.mark.parametrize("exc,expected", [
    (SalvageError("git read-tree failed: fatal: bad object deadbeef"), "SalvageError: git read-tree failed: fatal: bad object deadbeef"),
    (OSError(errno.EACCES, "Permission denied"), "PermissionError: [Errno 13] Permission denied"),
    (subprocess.CalledProcessError(128, ["git"]), "CalledProcessError"),
])
def test_c6_8_a_failure_that_says_something_about_the_repository_fails_at_once(state_daemon, monkeypatch, exc, expected):
    """C-6.8 only timeouts and transient OS errors wait; the rest fail now, with the cause."""
    daemon, harness = state_daemon
    repository(daemon, harness)
    job_id = daemon.dispatch("submit", harness.submit_args())["job_id"]
    calls = failing_workspace(monkeypatch, daemon, exc)
    daemon._admit()
    job = daemon.store.get_job(job_id)
    assert (job["state"], job["rc"]) == ("failed", 1) and calls == [job_id]
    [notice] = daemon.store.list_notices()
    assert "workspace preparation failed: " + expected in notice["text"]
    assert events(daemon, job_id, "job.workspace_deferred") == []
    [failed] = events(daemon, job_id, "job.workspace_failed")
    assert failed["transient"] is False and failed["deferrals"] == 0


def test_c6_8_a_snapshot_failure_that_quotes_a_name_that_is_not_utf8_fails_the_job_with_it(state_daemon, monkeypatch):
    """Review of cda4c161, N1, at admission: the baseline snapshot's `add -A` quotes such a
    name (faked, as APFS refuses it; every other git call is real). Carried as a surrogate,
    it reached the job's notice, which SQLite could not encode: the admission pass raised
    on every try, holding every job behind it. The records now say how git ended and
    git's words are in daemon.log only (C-25.7), still as valid UTF-8."""
    from tests.unit.test_salvage_unindexable import fake_add
    daemon, harness = state_daemon
    repository(daemon, harness)
    job_id = daemon.dispatch("submit", harness.submit_args(sandbox="workspace-write", in_place=True))["job_id"]
    fake_add(monkeypatch, 128, b'error: open("caf\xe9.txt"): Permission denied\nfatal: adding files failed\n')
    daemon._admit()
    job = daemon.store.get_job(job_id)
    assert (job["state"], job["rc"]) == ("failed", 1) and daemon.store.list_attempts(job_id) == []
    error = "git add failed (exit 128); daemon.log has its output"
    assert f"workspace preparation failed: SalvageError: {error}" in daemon.store.list_notices()[0]["text"]
    [failed] = events(daemon, job_id, "job.workspace_failed")
    assert failed["error"] == error and failed["transient"] is False
    assert ('SalvageError: git add failed: error: open("caf\\xe9.txt"): Permission denied fatal: adding files failed'
            in log_text(daemon))


def test_c6_8_the_full_disk_the_live_daemon_failed_a_job_on_waits_instead(state_daemon, monkeypatch):
    """Live (daemon.log, 2026-09-22, job 20260922-164440-pb-fixverify-v4): the baseline
    snapshot's `write-tree` said `fatal: sha1 file '….lock' write error. Out of diskspace`,
    git's other wording for a full disk, and the job failed at once. It waits (C-6.8), and
    is admitted on the first pass after the disk has room. Only `write-tree` is faked."""
    from tests.unit.test_salvage_unindexable import OUT_OF_DISKSPACE, fake_write_tree
    daemon, harness = state_daemon
    repository(daemon, harness)
    job_id = daemon.dispatch("submit", harness.submit_args(sandbox="workspace-write", in_place=True))["job_id"]
    real_run = subprocess.run
    fake_write_tree(monkeypatch, OUT_OF_DISKSPACE)
    daemon._admit()
    job = daemon.store.get_job(job_id)
    assert (job["state"], job["wait_reason"], job["rc"]) == ("waiting", "workspace", None)
    [record] = events(daemon, job_id, "job.workspace_deferred")
    assert (record["error_type"], record["error"]) == (
        "SalvageError", "git write-tree failed (exit 128); daemon.log has its output")
    assert "write error. Out of diskspace" in log_text(daemon)        # what git said decides the wait
    assert daemon.store.list_notices() == []
    monkeypatch.setattr(subprocess, "run", real_run)       # the disk has room again
    due(daemon, job_id)
    daemon._admit()
    assert [a["state"] for a in daemon.store.list_attempts(job_id)] == ["reserved"]


def test_c6_8_a_worktree_add_that_quotes_a_name_that_is_not_utf8_fails_with_it(state_daemon, monkeypatch):
    """`git worktree add` prints a file it could not check out in its own bytes; read as
    strict UTF-8 that raised `UnicodeDecodeError` out of the admission pass on every try.
    The call is faked (APFS refuses such names) and decodes as `subprocess` would. What
    it printed is in daemon.log only (C-25.7); the notice reads `workspace-prepare`."""
    import subfleet.daemon as daemon_module
    daemon, harness = state_daemon
    repository(daemon, harness)
    job_id = daemon.dispatch("submit", harness.submit_args(sandbox="workspace-write"))["job_id"]
    real_popen = subprocess.Popen

    def popen(cmd, *args, **kwargs):
        if "worktree" in cmd and "add" in cmd:
            stderr = b"error: unable to create file caf\xe9.txt: Permission denied\nfatal: could not reset\n"
            return real_popen([sys.executable, "-c", f"import os; os.write(2, {stderr!r}); raise SystemExit(128)"],
                              *args, **kwargs)
        return real_popen(cmd, *args, **kwargs)
    monkeypatch.setattr(daemon_module.subprocess, "Popen", popen)
    daemon._admit()
    assert daemon.store.get_job(job_id)["state"] == "failed"
    assert daemon.store.list_notices()[0]["text"].splitlines()[1:] == [
        "could not allocate the worktree; daemon.log has git's output; fix: check repository and state-root permissions"]
    assert ("git worktree add exited 128: error: unable to create file caf\\xe9.txt: Permission denied"
            in log_text(daemon))


@pytest.mark.parametrize("stderr", [
    b"fatal: could not create work tree dir '/w/worktrees/j': No space left on device\n",
    b"fatal: Unable to create '/r/.git/index.lock': File exists.\n\n"
    b"Another git process seems to be running in this repository, e.g.\n",
    b"fatal: unable to write new index file\n",
])
def test_c6_8_a_worktree_add_on_a_full_disk_or_a_held_lock_waits(state_daemon, monkeypatch, stderr):
    """Review of 43b8bf29, F4: `git worktree add`'s failure was never classified, so a full
    disk or a lock another git process held at allocation failed the job at once, where
    C-6.8 waits. It runs under the C locale and its stderr is read as salvage's is; the
    half-made directory is removed, and the job is admitted once the call succeeds. The
    call is faked and decodes as `subprocess` would."""
    import subfleet.daemon as daemon_module
    daemon, harness = state_daemon
    repository(daemon, harness)
    job_id = daemon.dispatch("submit", harness.submit_args(sandbox="workspace-write"))["job_id"]
    real_popen = subprocess.Popen
    environments = []

    def popen(cmd, *args, **kwargs):
        if "worktree" in cmd and "add" in cmd:
            environments.append(kwargs.get("env") or {})
            Path(cmd[cmd.index("--detach") + 1]).mkdir(parents=True)     # what a cut-short add leaves
            return real_popen([sys.executable, "-c", f"import os; os.write(2, {stderr!r}); raise SystemExit(128)"],
                              *args, **kwargs)
        return real_popen(cmd, *args, **kwargs)
    monkeypatch.setattr(daemon_module.subprocess, "Popen", popen)
    daemon._admit()
    job = daemon.store.get_job(job_id)
    assert (job["state"], job["wait_reason"], job["rc"]) == ("waiting", "workspace", None)
    [record] = events(daemon, job_id, "job.workspace_deferred")
    assert (record["error_type"], record["error"]) == (
        "SalvageError", "could not allocate worktree: git worktree add exited 128; daemon.log has its output")
    assert "git worktree add exited 128: fatal: " in log_text(daemon)
    assert environments[0].get("LC_ALL") == "C" and "LANGUAGE" not in environments[0]
    assert not (daemon.root / "worktrees" / job_id).exists() and daemon.store.list_notices() == []
    monkeypatch.setattr(daemon_module.subprocess, "Popen", real_popen)          # the disk has room again
    due(daemon, job_id)
    daemon._admit()
    assert [a["state"] for a in daemon.store.list_attempts(job_id)] == ["reserved"]



def test_c6_8_a_worktree_add_killed_by_a_signal_waits(state_daemon, monkeypatch):
    """Adversarial review of the round-3 branch: a `git worktree add` killed by a signal (a
    memory-pressure kill: a negative return code, nothing on stderr) did not finish, so it
    waits as a timed-out one does, rather than failing the job at once."""
    import subfleet.daemon as daemon_module
    daemon, harness = state_daemon
    repository(daemon, harness)
    job_id = daemon.dispatch("submit", harness.submit_args(sandbox="workspace-write"))["job_id"]
    real_popen = subprocess.Popen

    def popen(cmd, *args, **kwargs):
        if "worktree" in cmd and "add" in cmd:
            Path(cmd[cmd.index("--detach") + 1]).mkdir(parents=True)
            return real_popen([sys.executable, "-c", "import os, signal; os.kill(os.getpid(), signal.SIGKILL)"],
                              *args, **kwargs)
        return real_popen(cmd, *args, **kwargs)
    monkeypatch.setattr(daemon_module.subprocess, "Popen", popen)
    daemon._admit()
    job = daemon.store.get_job(job_id)
    assert (job["state"], job["wait_reason"], job["rc"]) == ("waiting", "workspace", None)
    [record] = events(daemon, job_id, "job.workspace_deferred")
    assert record["error"] == "could not allocate worktree: git worktree was killed by SIGKILL"
    assert not (daemon.root / "worktrees" / job_id).exists()
    monkeypatch.setattr(daemon_module.subprocess, "Popen", real_popen)
    due(daemon, job_id)
    daemon._admit()
    assert [a["state"] for a in daemon.store.list_attempts(job_id)] == ["reserved"]


def test_c6_8_a_submit_that_cannot_read_the_checkouts_top_leaves_nothing_behind(state_daemon, monkeypatch):
    """C-6.8 "at submit it is exit 1 with nothing stored" (adversarial review of the round-3
    branch): the top level a worktree job's place is read against was looked up after the
    job's directory and prompt were written, outside the submit's handler, so a transient
    failure there left `jobs/<id>/` behind with no job, which retention never removes."""
    import subfleet.daemon as daemon_module
    daemon, harness = state_daemon
    repository(daemon, harness)

    def pressed(*args, **kwargs):
        raise SalvageError("git rev-parse failed: fatal: Out of memory, malloc failed", transient=True)
    monkeypatch.setattr(daemon_module, "git_toplevel", pressed)
    before = set((daemon.root / "jobs").iterdir()) if (daemon.root / "jobs").exists() else set()
    with pytest.raises(AdapterError, match="could not inspect the workdir: .*Out of memory") as caught:
        daemon.dispatch("submit", harness.submit_args(sandbox="workspace-write"))
    assert caught.value.code == 1
    assert set((daemon.root / "jobs").iterdir()) == before and daemon.store.query("SELECT * FROM jobs") == []


def test_c6_8_a_wrapped_timeout_is_transient_and_names_the_underlying_type(state_daemon, monkeypatch):
    """C-6.8 salvage wraps git's timeout; the record still says TimeoutExpired."""
    daemon, harness = state_daemon
    repository(daemon, harness)
    job_id = daemon.dispatch("submit", harness.submit_args())["job_id"]
    try:
        try:
            raise subprocess.TimeoutExpired(["git"], 60)
        except subprocess.TimeoutExpired as cause:
            raise SalvageError("git add timed out after 60 s", transient=True) from cause
    except SalvageError as exc:
        failing_workspace(monkeypatch, daemon, exc)
    daemon._admit()
    assert daemon.store.get_job(job_id)["wait_reason"] == "workspace"
    [record] = events(daemon, job_id, "job.workspace_deferred")
    assert record["error_type"] == "TimeoutExpired" and record["error"] == "git add timed out after 60 s"


def test_c6_8_a_refusal_is_still_a_refusal(state_daemon, monkeypatch):
    """C-6.5 an AdapterError from preparation keeps its exit code and its reason's fix, and
    never waits. The notice reads the reason's template, as the wire does (C-25.7): the
    exception's own words and repair go to daemon.log only."""
    daemon, harness = state_daemon
    repository(daemon, harness)
    job_id = daemon.dispatch("submit", harness.submit_args())["job_id"]
    failing_workspace(monkeypatch, daemon, AdapterError("writable job refused on main: own words", code=7,
                                                        fix="branch first", reason="writable-branch",
                                                        details={"branch": "main"}))
    daemon._admit()
    job = daemon.store.get_job(job_id)
    assert (job["state"], job["rc"]) == ("failed", 7)
    assert daemon.store.list_notices()[0]["text"].splitlines()[1:] == [
        "writable job refused on main; fix: Check out a task branch before submitting a writable job."]
    assert f"job {job_id} refused (AdapterError): writable job refused on main: own words; fix: branch first" in log_text(daemon)


def test_c6_8_a_cancelled_job_is_not_put_back_to_waiting(state_daemon, monkeypatch):
    """C-6.8 the deferral never overwrites a cancellation that raced it."""
    daemon, harness = state_daemon
    repository(daemon, harness)
    job_id = daemon.dispatch("submit", harness.submit_args())["job_id"]
    job = daemon.store.get_job(job_id)
    daemon.store.update_job(job_id, cancel_requested_at=after(0))
    daemon._workspace_failed(job, subprocess.TimeoutExpired(["git", "-C", "x", "add"], 1))
    assert daemon.store.get_job(job_id)["state"] == "queued"
    assert events(daemon, job_id, "job.workspace_deferred") == []


def test_c6_8_submit_reports_a_git_timeout_instead_of_misreading_it(state_daemon, slow_git):
    """C-6.8 a timed-out rev-parse is not "not a repository" and not "not on main"."""
    daemon, harness = state_daemon
    workdir = repository(daemon, harness)
    git(workdir, "branch", "-m", "main")
    daemon.policy["caps"]["workspace_git_timeout_s"] = 1
    slow_git.touch()
    with pytest.raises(AdapterError) as error:
        daemon.dispatch("submit", harness.submit_args(sandbox="workspace-write", in_place=True))
    assert error.value.code == 1 and "timed out after 1 s" in str(error.value)
    assert "caps.workspace_git_timeout_s" in error.value.fix
    assert daemon.store.list_jobs() == []
    slow_git.unlink()
    with pytest.raises(AdapterError) as refused:
        daemon.dispatch("submit", harness.submit_args(sandbox="workspace-write", in_place=True))
    assert refused.value.code == 7 and "main" in str(refused.value)


def test_c6_8_a_half_made_worktree_is_rebuilt_before_admission(state_daemon):
    """C-6.8 a directory a killed `worktree add` left behind is never handed to a provider."""
    daemon, harness = state_daemon
    workdir = repository(daemon, harness)
    job_id = daemon.dispatch("submit", harness.submit_args(sandbox="workspace-write"))["job_id"]
    leftover = daemon.root / "worktrees" / job_id
    # Git registers and locks before writing files. Reproduce its registered leftover,
    # rather than inventing an unregistered directory holding somebody's extra path.
    git(workdir, "worktree", "add", "--detach", str(leftover), "HEAD")
    (workdir / ".git" / "worktrees" / job_id / "locked").write_bytes(b"initializing\n")
    (leftover / "tracked.txt").unlink()
    daemon._admit()
    [attempt] = daemon.store.list_attempts(job_id)
    assert attempt["state"] == "reserved"
    assert (leftover / ".git").is_file()
    assert git(leftover, "rev-parse", "HEAD") == git(workdir, "rev-parse", "HEAD")
    assert (leftover / "tracked.txt").read_text() == "baseline\n"


def test_c6_8_a_killed_worktree_add_waits_and_leaves_nothing_behind(state_daemon, slow_git, monkeypatch):
    """C-6.8 `git worktree add` past its cap is transient, and its directory is removed."""
    daemon, harness = state_daemon
    repository(daemon, harness)
    daemon.policy["caps"].update(workspace_git_timeout_s=1, worktree_add_timeout_s=1)
    job_id = daemon.dispatch("submit", harness.submit_args(sandbox="workspace-write"))["job_id"]
    daemon.policy["caps"]["workspace_git_timeout_s"] = 60   # only the add is slow
    real_popen = subprocess.Popen

    def popen(cmd, *args, **kwargs):
        if "worktree" in cmd and "add" in cmd:
            slow_git.touch()
        return real_popen(cmd, *args, **kwargs)
    import subfleet.daemon as daemon_module
    monkeypatch.setattr(daemon_module.subprocess, "Popen", popen)
    try:
        daemon._admit()
    finally:
        slow_git.unlink(missing_ok=True)
        monkeypatch.setattr(daemon_module.subprocess, "Popen", real_popen)
    job = daemon.store.get_job(job_id)
    assert (job["state"], job["wait_reason"]) == ("waiting", "workspace")
    assert not (daemon.root / "worktrees" / job_id).exists()
    [record] = events(daemon, job_id, "job.workspace_deferred")
    assert record["error"] == "git worktree timed out after 1 s"
    due(daemon, job_id)
    daemon._admit()
    assert [a["state"] for a in daemon.store.list_attempts(job_id)] == ["reserved"]


@pytest.mark.parametrize("max_attempts", [3, 1])
def test_c6_8_a_launch_time_branch_check_that_got_no_answer_is_retried_never_launched(
        state_daemon, monkeypatch, max_attempts):
    """Review of ceacf18b, P3-5: the main/master re-check at launch ran a git that was killed
    (a memory-pressure kill; EMFILE and ENOMEM read the same). The attempt ended as a spawn
    error, which both adapters classify `unknown`, never retried, so the job failed for good.
    Now nothing launches (C-13.2 fails closed) and the attempt ends as one whose guardian
    could not be started: the job is queued again while it has attempts left, after C-6.8's
    backoff (review of the P3-5 fix: queued at once, it was asked again on the next pass).
    Its next admission asks again, waiting under C-6.8's backoff while git gives no answer,
    and refuses the checkout, switched to `main` meanwhile, once git answers."""
    import subfleet.daemon as daemon_module
    from subfleet.daemon import Daemon
    from tests.fake.test_state_contract import reserve
    daemon, harness = state_daemon
    workdir = repository(daemon, harness)
    job_id, attempt, _ = reserve(daemon, harness, sandbox="workspace-write", in_place=True,
                                 max_attempts=max_attempts)
    git(workdir, "branch", "-m", "main")                  # what a git that answered would refuse
    real_run, killed = subprocess.run, [True]

    def run(cmd, *args, **kwargs):
        if killed[0] and "symbolic-ref" in cmd:
            return subprocess.CompletedProcess(cmd, -signal.SIGKILL, b"", b"")
        return real_run(cmd, *args, **kwargs)
    monkeypatch.setattr(daemon_module.subprocess, "run", run)
    Daemon._launch(daemon, attempt)                       # the fixture forbids scheduled launches
    assert daemon._children == {} and not (daemon.root / "jobs" / job_id / "a1" / "launch.json").exists()
    a1 = daemon.store.get_attempt(attempt["attempt_id"])
    detail = "workdir-branch-check-unfinished: git symbolic-ref was killed by SIGKILL"
    assert (a1["state"], a1["outcome_detail"]) == ("failed", detail)
    assert daemon.store.list_leases() == []
    job = daemon.store.get_job(job_id)
    if max_attempts == 1:
        assert (job["state"], job["rc"]) == ("failed", 1)
        assert notice_without_capability(daemon.store.list_notices()[-1]["text"]).split("\n")[1:] == [detail]
        return
    assert (job["state"], job["rc"], job["wait_reason"]) == ("waiting", None, "workspace")
    assert 0 < seconds_until(job["next_check_at"]) <= 5
    [deferred] = events(daemon, job_id, "job.workspace_deferred")
    assert deferred == {"stage": "launch", "deferrals": 1, "next_check_at": job["next_check_at"],
                        "error_type": "SalvageError", "error": "git symbolic-ref was killed by SIGKILL"}
    assert daemon.dispatch("show", {"job_id": job_id})["workspace"]["stage"] == "launch"
    daemon._admit()                                       # not due: git is not asked, nothing is reserved
    assert daemon.store.get_job(job_id)["next_check_at"] == job["next_check_at"]
    assert len(daemon.store.list_attempts(job_id)) == 1
    due(daemon, job_id)
    daemon._admit()                                       # due, and still no answer: admission's own wait
    job = daemon.store.get_job(job_id)
    assert (job["state"], job["wait_reason"]) == ("waiting", "workspace")
    assert len(daemon.store.list_attempts(job_id)) == 1
    latest = events(daemon, job_id, "job.workspace_deferred")[-1]
    assert latest["deferrals"] == 1 and "stage" not in latest
    killed[0] = False
    due(daemon, job_id)
    daemon._admit()
    job = daemon.store.get_job(job_id)
    assert (job["state"], job["rc"]) == ("failed", 7) and len(daemon.store.list_attempts(job_id)) == 1
    lines = notice_without_capability(daemon.store.list_notices()[-1]["text"]).split("\n")[1:]
    assert lines[0].startswith("failed while preparing the retry: writable job refused on main")
    assert lines[1:] == [f"attempt a1: unknown, rc=-: {detail}"]


def seconds_until(stamp: str) -> float:
    return (datetime.fromisoformat(stamp.replace("Z", "+00:00")) - datetime.now(timezone.utc)).total_seconds()


def test_c6_8_launch_time_checks_that_get_no_answer_back_off_counted_in_a_row(state_daemon, monkeypatch):
    """Review of the P3-5 fix: if git kept giving no answer at launch while admission's own
    check got one (and reset admission's count), the job was queued at once each time and
    used up its attempts in as many passes. Each such wait now doubles with the attempts
    that ended so in a row, read from the store: 5 s, then 10 s. The attempts still bound
    it, and the notice names every attempt, none of which launched."""
    import subfleet.daemon as daemon_module
    from subfleet.daemon import Daemon
    from tests.fake.test_state_contract import reserve
    daemon, harness = state_daemon
    repository(daemon, harness)
    job_id, _, _ = reserve(daemon, harness, sandbox="workspace-write", in_place=True, max_attempts=3)
    real_run, killed = subprocess.run, [False]

    def run(cmd, *args, **kwargs):
        if killed[0] and "symbolic-ref" in cmd:
            return subprocess.CompletedProcess(cmd, -signal.SIGKILL, b"", b"")
        return real_run(cmd, *args, **kwargs)
    monkeypatch.setattr(daemon_module.subprocess, "run", run)
    waits = []
    for seq in (1, 2, 3):
        current = daemon.store.list_attempts(job_id)[-1]
        assert (current["seq"], current["state"]) == (seq, "reserved")
        killed[0] = True
        Daemon._launch(daemon, current)                   # the fixture forbids scheduled launches
        killed[0] = False
        assert daemon._children == {}
        job = daemon.store.get_job(job_id)
        if seq == 3:
            break
        assert (job["state"], job["wait_reason"]) == ("waiting", "workspace")
        waits.append(seconds_until(job["next_check_at"]))
        assert events(daemon, job_id, "job.workspace_deferred")[-1]["deferrals"] == seq
        due(daemon, job_id)
        daemon._admit()                                   # admission's check answers: the next attempt
    assert 0 < waits[0] <= 5 < waits[1] <= 10
    assert (job["state"], job["rc"]) == ("failed", 1) and len(events(daemon, job_id, "job.workspace_deferred")) == 2
    detail = "workdir-branch-check-unfinished: git symbolic-ref was killed by SIGKILL"
    assert notice_without_capability(daemon.store.list_notices()[-1]["text"]).split("\n")[1:] == [
        f"attempt a3: {detail}", f"attempt a2: unknown, rc=-: {detail}", f"attempt a1: unknown, rc=-: {detail}"]
