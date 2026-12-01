"""D-READ-ROOT1: a read-only Codex launch the profile cannot carry ends its job, code 7, with the fix.

The adapter refuses before anything is written (tests/unit/test_codex_profile.py); here the
daemon's side: the refusal is a launch failure, the job ends without another attempt (no
other lane, no fallback to `--sandbox read-only`), and `wait` shows the fix.
"""

from __future__ import annotations

from subfleet.adapters.base import AdapterError
from subfleet.refusals import HANDLER_MESSAGES
from tests.fake.test_state_contract import reserve, state_daemon  # noqa: F401


def test_a_read_profile_refusal_ends_the_job_with_its_fix(state_daemon, monkeypatch):
    from subfleet import daemon as module, protocol
    from subfleet.adapters.codex import CodexAdapter
    from subfleet.cli import _wait_summary, exit_for_job

    daemon, harness = state_daemon
    job_id, attempt, _ = reserve(daemon, harness, max_attempts=3)
    monkeypatch.setattr(module, "get_adapter", lambda _: CodexAdapter())
    message, fix = HANDLER_MESSAGES["codex-read-profile"]
    refusal = AdapterError(message, fix=fix, reason="codex-read-profile",
                           details={"why": "a job folder is the home folder or holds it"})
    daemon._launch_failure(attempt, daemon._refused_job(job_id, refusal), rc=refusal.code)
    daemon._finalize(daemon.store.get_attempt(attempt["attempt_id"]))
    daemon._admit()
    assert daemon.store.get_job(job_id)["state"] == "failed"
    assert len(daemon.store.list_attempts(job_id)) == 1
    payload, = daemon.wait(protocol.WaitArgs(job_ids=[job_id], deadline_s=0))["jobs"]
    assert exit_for_job(payload) == 7
    assert fix in _wait_summary(payload)
