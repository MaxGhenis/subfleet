"""C-12.12, D-FULL-ACCESS1: submit takes `danger-full-access` only where the policy allows it.

The job is stored as a writer (`workspace-write`) marked `full_access`, so its
worktree, salvage, holds and retention are a writer's; only the Codex launch
differs (tests/unit/test_full_access.py).
"""

from __future__ import annotations

import pytest

from subfleet import protocol
from subfleet.adapters.base import AdapterError
from subfleet.contracts import FULL_ACCESS
from tests.fake.test_state_contract import receipt_fixture, state_daemon  # noqa: F401  (fixture)
from tests.fake.test_workspace_contract import repository


def _allow(daemon, *tasks):
    daemon.policy["full_access"] = {"tasks": list(tasks)}


def test_the_shipped_policy_refuses_full_access_and_creates_no_job(state_daemon):
    daemon, harness = state_daemon
    repository(daemon, harness)
    assert "full_access" not in daemon.policy
    with pytest.raises(AdapterError) as error:
        daemon.dispatch("submit", harness.submit_args(sandbox=FULL_ACCESS, task="build", tier="standard"))
    assert error.value.reason == "full-access-policy"
    assert "full_access.tasks" in error.value.fix and "-s workspace-write" in error.value.fix
    assert daemon.store.list_jobs() == []


def test_an_allowed_job_is_a_writer_marked_full_access(state_daemon):
    daemon, harness = state_daemon
    repository(daemon, harness)
    _allow(daemon, "build")
    answer = daemon.dispatch("submit", harness.submit_args(sandbox=FULL_ACCESS, task="build", tier="standard"))
    assert answer["sandbox"] == FULL_ACCESS and answer["worktree"]
    job = daemon.store.get_job(answer["job_id"])
    assert job["sandbox"] == "workspace-write" and job["full_access"] is True and not job["in_place"]
    spec = daemon._spec(job)
    assert spec.full_access is True and spec.sandbox.value == "workspace-write"

    # Another session: a session holds one live writer (C-6.5).
    plain = daemon.dispatch("submit", harness.submit_args(sandbox="workspace-write", task="build", tier="standard",
                                                          caller_session="other-session"))
    assert plain["sandbox"] == "workspace-write"
    plain_job = daemon.store.get_job(plain["job_id"])
    assert plain_job["full_access"] is False and daemon._spec(plain_job).full_access is False


def test_full_access_is_part_of_the_request(state_daemon):
    """C-6.2: a retry is answered from its job; the same id asking for less is another request."""
    daemon, harness = state_daemon
    repository(daemon, harness)
    _allow(daemon, "build")
    args = harness.submit_args(sandbox=FULL_ACCESS, task="build", tier="standard")
    first = daemon.dispatch("submit", args)
    again = daemon.dispatch("submit", args)
    assert again["job_id"] == first["job_id"] and again["created"] is False and again["sandbox"] == FULL_ACCESS
    with pytest.raises(protocol.ProtocolError) as error:
        daemon.dispatch("submit", {**args, "sandbox": "workspace-write"})
    assert error.value.reason == "different-payload"
    assert len(daemon.store.list_jobs()) == 1


@pytest.mark.parametrize("tasks,overrides,allowed", [
    (["build"], {"task": "research", "tier": "standard"}, False),
    (["build"], {}, False),                                   # a pinned job with no task
    (["*"], {}, True),
    (["*"], {"task": "research", "tier": "standard"}, True),
])
def test_the_policy_names_the_tasks(state_daemon, tasks, overrides, allowed):
    daemon, harness = state_daemon
    repository(daemon, harness)
    _allow(daemon, *tasks)
    args = harness.submit_args(sandbox=FULL_ACCESS, **overrides)
    if allowed:
        job = daemon.store.get_job(daemon.dispatch("submit", args)["job_id"])
        assert job["full_access"] is True
    else:
        with pytest.raises(AdapterError) as error:
            daemon.dispatch("submit", args)
        assert error.value.reason == "full-access-policy"
        assert daemon.store.list_jobs() == []


def test_a_review_never_gets_full_access_whatever_the_policy(state_daemon):
    daemon, harness = state_daemon
    repository(daemon, harness)
    _allow(daemon, "*")
    with pytest.raises(AdapterError) as error:
        daemon.dispatch("submit", harness.submit_args(sandbox=FULL_ACCESS, task="review", tier="standard"))
    assert error.value.reason == "full-access-review"
    assert daemon.store.list_jobs() == []


@pytest.mark.parametrize("changes,reason", [
    ({"kind": "revive"}, "full-access-kind"),
    ({"kind": "handoff"}, "full-access-kind"),
    ({"kind": "gate-review"}, "full-access-kind"),
    ({"isolated_review": True}, "full-access-isolated"),
    ({"review_subject": "MaxGhenis/subfleet-v2#1"}, "full-access-review"),
])
def test_only_a_dispatch_or_its_resume_may_ask(state_daemon, changes, reason):
    daemon, _harness = state_daemon
    _allow(daemon, "*")
    args = protocol.SubmitArgs(request_id="r", kind="dispatch", workdir="/w", prompt_path="/p",
                               sandbox="workspace-write", task="build", tier="standard")
    with pytest.raises(AdapterError) as error:
        daemon._refuse_full_access(protocol.SubmitArgs(**{**args.__dict__, **changes}))
    assert error.value.reason == reason


def test_a_writable_job_outside_git_is_refused_as_any_writer_is(state_daemon):
    daemon, harness = state_daemon
    _allow(daemon, "build")
    with pytest.raises(AdapterError) as error:
        daemon.dispatch("submit", harness.submit_args(sandbox=FULL_ACCESS, task="build", tier="standard"))
    assert error.value.reason == "writable-repository"
    assert daemon.store.list_jobs() == []


def _finished(daemon, harness, **overrides) -> str:
    source = daemon.dispatch("submit", harness.submit_args(**overrides))["job_id"]
    daemon._admit()
    attempt, = daemon.store.list_attempts(source)
    daemon._pending_launches.discard(attempt["attempt_id"])
    daemon.store.update_attempt(attempt["attempt_id"], native_session_id="source-session")
    adir = daemon.root / "jobs" / source / "a1"
    adir.mkdir()
    daemon._finalize(receipt_fixture(daemon, attempt, adir))
    assert daemon.store.get_job(source)["state"] == "succeeded"
    return source


def test_a_resume_keeps_its_sources_full_access_while_the_policy_allows_it(state_daemon):
    daemon, harness = state_daemon
    repository(daemon, harness)
    _allow(daemon, "*")
    source = _finished(daemon, harness, sandbox=FULL_ACCESS)
    plain_source = _finished(daemon, harness, sandbox="workspace-write")
    resumed = daemon.dispatch("submit", harness.submit_args(kind="resume", parent_job_id=source,
                                                            sandbox="workspace-write", caller_session="s1"))
    assert resumed["sandbox"] == FULL_ACCESS
    assert daemon.store.get_job(resumed["job_id"])["full_access"] is True
    plain = daemon.dispatch("submit", harness.submit_args(kind="resume", parent_job_id=plain_source,
                                                          sandbox="workspace-write", caller_session="s2"))
    assert daemon.store.get_job(plain["job_id"])["full_access"] is False
    _allow(daemon)
    with pytest.raises(AdapterError) as error:
        daemon.dispatch("submit", harness.submit_args(kind="resume", parent_job_id=source,
                                                      sandbox="workspace-write", caller_session="s3"))
    assert error.value.reason == "full-access-policy"
