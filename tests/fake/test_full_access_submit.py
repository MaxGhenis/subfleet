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


def test_a_writable_job_without_a_committed_repository_is_refused_as_any_writer_is(state_daemon):
    from tests.unit.test_salvage import git

    daemon, harness = state_daemon
    # The test basetemp may itself be inside the lane checkout; make the lack
    # of a committed repository independent of its ancestors.
    git(harness.workdir, "init", "-b", "task/example")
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


RESUME_POLICY_FIX = ('add the task to full_access.tasks in policy.json ("*" allows every job), '
                     'or submit the work as a new dispatch with -s workspace-write')


def _submit_on_wire(daemon, args):
    """Read a submit's actual handler response as a client decodes it."""
    import socket
    import threading

    server, client = socket.socketpair()
    with server, client:
        client.settimeout(5)
        daemon._answer(server, threading.Lock(), protocol.Request("submit", args, id="submit"),
                       None, lambda: False)
        with client.makefile("rb") as stream:
            return protocol.decode_response(stream.readline())


@pytest.mark.parametrize("kind", ["dispatch", "resume"])
def test_queued_full_access_is_refused_if_the_current_policy_withdraws_it(state_daemon, monkeypatch, kind):
    """C-12.12: a queue entry does not confer access under a later policy."""
    from dataclasses import replace

    from subfleet import daemon as module
    from subfleet.daemon import Daemon, after
    from tests.fake.test_resume_contract import reload_policy
    from tests.fake_adapter import FakeAdapter

    daemon, harness = state_daemon
    repository(daemon, harness)
    _allow(daemon, "build")
    reload_policy(daemon)
    ask = dict(sandbox=FULL_ACCESS, task="build", tier="standard", pinned_lane="codex-1")
    if kind == "resume":
        source = _finished(daemon, harness, **ask)
        ask.update(kind="resume", parent_job_id=source, sandbox=protocol.POLICY_SANDBOX)
    daemon.dispatch("lanes", {"action": "hold", "lane_id": "codex-1", "until": after(3600)})
    job_id = daemon.dispatch("submit", harness.submit_args(**ask))["job_id"]
    assert daemon.store.get_job(job_id)["full_access"] is True
    daemon._admit()
    assert daemon.store.get_job(job_id)["state"] in ("queued", "waiting")
    assert daemon.store.list_attempts(job_id) == []

    _allow(daemon)
    reload_policy(daemon)
    daemon.dispatch("lanes", {"action": "release", "lane_id": "codex-1"})
    daemon._admit()

    launches, spawned, reasons = [], [], []

    class ObserveLaunch(FakeAdapter):
        def build_launch(self, spec, *args, **kwargs):
            launches.append(spec.full_access)
            launch = super().build_launch(spec, *args, **kwargs)
            return replace(launch, notes={"full_access": spec.full_access})

    def no_spawn(*args, **kwargs):
        spawned.append(True)
        raise OSError("state fixture: never spawn a guardian")

    refused_job = daemon._refused_job

    def observe_refusal(job_id, exc):
        reasons.append(exc.reason)
        return refused_job(job_id, exc)

    monkeypatch.setattr(module, "get_adapter", lambda _: ObserveLaunch())
    monkeypatch.setattr(daemon, "_spawn_guardian", no_spawn)
    monkeypatch.setattr(daemon, "_refused_job", observe_refusal)

    attempts = daemon.store.list_attempts(job_id)
    attempt, = attempts
    Daemon._launch(daemon, attempt)  # the fixture itself never schedules real launches
    assert launches == []
    assert spawned == []
    assert daemon._children == {}
    assert reasons == ["full-access-policy"]
    for attempt in daemon.store.list_attempts(job_id):
        assert daemon._saved_launch(attempt).notes.get("full_access") is not True
        assert attempt["child_pid"] is None
    daemon._finalize(daemon.store.get_attempt(attempt["attempt_id"]))
    job = daemon.store.get_job(job_id)
    assert (job["state"], job["rc"]) == ("failed", 7)
    assert daemon.store.get_attempt(attempt["attempt_id"])["outcome_detail"].startswith("full-access-policy: ")
    notice, = [row for row in daemon.store.list_notices() if row["job_id"] == job_id]
    assert "the policy does not allow full access for build jobs" in notice["text"]
    assert RESUME_POLICY_FIX in notice["text"]


def _resume_snapshot(daemon):
    return {table: daemon.store.query(f"SELECT * FROM {table} ORDER BY rowid")
            for table in ("leases", "events", "jobs")}


def test_a_resume_cannot_ask_for_full_access_of_a_plain_source(state_daemon):
    daemon, harness = state_daemon
    repository(daemon, harness)
    _allow(daemon, "build")
    source = _finished(daemon, harness, sandbox="workspace-write", task="build", tier="standard")
    before = _resume_snapshot(daemon)
    reply = _submit_on_wire(daemon, harness.submit_args(kind="resume", parent_job_id=source,
                                                      sandbox=FULL_ACCESS))
    assert not reply.ok
    assert reply.error.code == 7
    assert reply.error.reason == "full-access-resume"
    assert reply.error.message == "a resume keeps its source's access; its source is not a full-access job"
    assert reply.error.fix == "submit a new dispatch with -s danger-full-access"
    assert reply.error.details is None
    assert _resume_snapshot(daemon) == before


def test_policy_refusal_of_a_resume_writes_no_retention_fence(state_daemon):
    daemon, harness = state_daemon
    repository(daemon, harness)
    _allow(daemon, "build")
    source = _finished(daemon, harness, sandbox=FULL_ACCESS, task="build", tier="standard")
    _allow(daemon)
    before = _resume_snapshot(daemon)
    args = harness.submit_args(kind="resume", parent_job_id=source, sandbox=protocol.POLICY_SANDBOX)
    with pytest.raises(AdapterError) as error:
        daemon.dispatch("submit", args)
    assert error.value.reason == "full-access-policy" and error.value.code == 7
    # In particular there must be no new retire lease, retention.fenced event
    # or job row. Check before the fix text so a fence regression is visible.
    assert _resume_snapshot(daemon) == before
    assert error.value.fix == RESUME_POLICY_FIX
    reply = _submit_on_wire(daemon, args)
    assert not reply.ok and reply.error.code == 7
    assert reply.error.reason == "full-access-policy"
    assert reply.error.fix == RESUME_POLICY_FIX
    assert reply.error.details is None
    assert _resume_snapshot(daemon) == before


@pytest.mark.parametrize("kind,reason", [
    ("dispatch", "full-access-isolated"),
    ("gate-review", "full-access-kind"),
])
@pytest.mark.parametrize("wire", [False, True], ids=["handler", "wire"])
def test_isolated_full_access_submits_have_the_specific_refusal(state_daemon, kind, reason, wire):
    daemon, harness = state_daemon
    # Both requests would be valid with read-only: a pinned model, an existing
    # review root and, for a gate round, a neutral cwd under the state root.
    _allow(daemon, "*")
    args = harness.submit_args(kind=kind, sandbox=FULL_ACCESS, isolated_review=True,
                               review_root=str(harness.workdir), task="review" if kind == "dispatch" else None)
    if kind == "gate-review":
        args["round_lease"] = "gate:fixture:round:1"
    if wire:
        reply = _submit_on_wire(daemon, args)
        assert not reply.ok and reply.error.code == 7
        assert reply.error.reason == reason
        assert reply.error.details is None
    else:
        with pytest.raises(AdapterError) as error:
            daemon.dispatch("submit", args)
        assert error.value.code == 7 and error.value.reason == reason
    assert daemon.store.list_jobs() == []


@pytest.mark.parametrize("task,reason", [
    ("build", "full-access-policy"),
    ("review", "full-access-review"),
])
def test_full_access_refusals_cross_the_wire_without_details(state_daemon, task, reason):
    daemon, harness = state_daemon
    repository(daemon, harness)
    reply = _submit_on_wire(daemon, harness.submit_args(sandbox=FULL_ACCESS, task=task, tier="standard"))
    assert not reply.ok and reply.error.code == 7
    assert reply.error.reason == reason
    assert reply.error.details is None
    assert daemon.store.list_jobs() == []
