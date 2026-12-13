"""C-12.12, D-FULL-ACCESS1: submit takes `danger-full-access` only where the policy allows it.

The job is stored as a writer (`workspace-write`) marked `full_access`, so its
worktree, salvage, holds and retention are a writer's; only the Codex launch
differs (tests/unit/test_full_access.py).
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from subfleet import protocol
from subfleet.adapters.base import AdapterError
from subfleet.adapters.codex import CodexAdapter
from subfleet.contracts import FULL_ACCESS, Reading, ReadingLabel
from subfleet.daemon import Daemon, after, utcnow
from tests.conftest import make_lane
from tests.fake.test_state_contract import state_daemon  # noqa: F401  (fixture)

FAKE_CODEX = str(Path(__file__).resolve().parents[1] / "bin" / "codex")


def _allow(daemon, *tasks):
    daemon.policy["full_access"] = {"tasks": list(tasks)}


@pytest.fixture(autouse=True)
def synthetic_repository(state_daemon, monkeypatch):
    """Give the daemon committed-workspace evidence without running Git or a provider."""
    from subfleet import daemon as module
    from subfleet.adapters import isolation

    daemon, harness = state_daemon
    head = "a" * 40

    def committed(folder, **_options):
        folder = Path(folder)
        return head if folder == harness.workdir or daemon.root / "worktrees" in folder.parents else None

    def workspace(job):
        if job["sandbox"] == "read-only" or job["in_place"]:
            path = Path(job["workdir"])
        else:
            path = daemon.root / "worktrees" / job["job_id"]
            path.mkdir(exist_ok=True)
        return str(path), committed(path), None, []

    monkeypatch.setattr(module, "git_head", committed)
    monkeypatch.setattr(module, "git_toplevel", lambda path, **opts: str(path) if committed(path, **opts) else None)
    monkeypatch.setattr(module, "git_common_dir", lambda *_args, **_opts: None)
    monkeypatch.setattr(module, "_git_prefix", lambda *_args: ".")
    monkeypatch.setattr(module, "validate_writable_workdir", lambda *_args, **_opts: None)
    monkeypatch.setattr(isolation, "broad_places", lambda *_args: [])
    monkeypatch.setattr(daemon, "_desktop_identity", lambda: module.capacity.desktop_identity(None))
    monkeypatch.setattr(daemon, "_scan_observers", lambda *_args: frozenset())
    monkeypatch.setattr(daemon, "_workspace", workspace)
    monkeypatch.setattr(daemon, "_salvage", lambda *_args, **_opts: ([], None, {}))
    daemon.store.add_reading(Reading("codex-1", "account", "seven_day", .1,
                                    after(3600), ReadingLabel.PROVIDER, "fixture", utcnow()))


def test_the_shipped_policy_refuses_full_access_and_creates_no_job(state_daemon):
    daemon, harness = state_daemon
    assert "full_access" not in daemon.policy
    with pytest.raises(AdapterError) as error:
        daemon.dispatch("submit", harness.submit_args(sandbox=FULL_ACCESS, task="build", tier="standard"))
    assert error.value.reason == "full-access-policy"
    assert "full_access.tasks" in error.value.fix and "-s workspace-write" in error.value.fix
    assert daemon.store.list_jobs() == []


def test_an_allowed_job_is_a_writer_marked_full_access(state_daemon):
    daemon, harness = state_daemon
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
    _allow(daemon, "build")
    args = harness.submit_args(sandbox=FULL_ACCESS, task="build", tier="standard")
    first = daemon.dispatch("submit", args)
    again = daemon.dispatch("submit", args)
    assert again["job_id"] == first["job_id"] and again["created"] is False and again["sandbox"] == FULL_ACCESS
    with pytest.raises(protocol.ProtocolError) as error:
        daemon.dispatch("submit", {**args, "sandbox": "workspace-write"})
    assert error.value.reason == "different-payload"
    assert len(daemon.store.list_jobs()) == 1
    saved = _resume_snapshot(daemon)
    _allow(daemon, "review")
    with pytest.raises(AdapterError) as error:
        daemon.dispatch("submit", args)
    assert error.value.reason == "full-access-policy"
    assert _resume_snapshot(daemon) == saved


def test_task_default_and_explicit_full_access_have_one_digest(state_daemon):
    daemon, harness = state_daemon
    daemon.policy["permissions"] = {"build": FULL_ACCESS, "*": "read-only"}
    ask = harness.submit_args(task="build", sandbox=protocol.POLICY_SANDBOX)
    first = daemon.dispatch("submit", ask)
    assert first["sandbox"] == FULL_ACCESS
    assert daemon.dispatch("submit", {**ask, "sandbox": FULL_ACCESS}) == {**first, "created": False}
    with pytest.raises(protocol.ProtocolError, match="different payload"):
        daemon.dispatch("submit", {**ask, "sandbox": "workspace-write"})


@pytest.mark.parametrize("gate", [False, True])
def test_isolated_full_access_launch_keeps_the_review_folder_and_hooks(state_daemon, monkeypatch, gate, adapter):
    """Capture the actual launch record before hook self-test or any child process."""
    from subfleet.guard.preflight import override_string
    from subfleet.review_publish import installed_publish_hooks

    daemon, harness = state_daemon
    daemon.policy["permissions"] = {"*": FULL_ACCESS}
    neutral = daemon.root / "no-such-review"
    neutral.mkdir()
    ask = harness.submit_args(kind="gate-review" if gate else "dispatch", task=None if gate else "review",
        workdir=str(neutral), isolated_review=True, review_root=str(harness.workdir), caller_family="claude",
        round_lease="gate:no-such-gate:round:1" if gate else None, sandbox=protocol.POLICY_SANDBOX)
    result = daemon.dispatch("submit", ask)
    daemon._admit()
    attempt, = daemon.store.list_attempts(result["job_id"])
    codex = CodexAdapter(codex_bin=FAKE_CODEX)
    codex.isolation_inspector = lambda *a, **kw: (
        {"requirements": None}, {"layers": [{"name": {"type": "user"}, "config": {}}]}, [])
    monkeypatch.setattr(daemon, "_adapter", lambda _: codex)
    monkeypatch.setattr(daemon, "_credential_environment", lambda _: {})
    guard = "/nonexistent-guard"
    monkeypatch.setattr(daemon, "_guard_override", lambda *a, publish_command, **kw:
                        override_string(guard, publish_command=publish_command))
    captured = []

    class LaunchBuilt(Exception):
        pass

    def capture(lane, launch, attempt):
        captured.append(launch)
        raise LaunchBuilt

    monkeypatch.setattr(daemon, "_publish_self_test", capture)
    with pytest.raises(LaunchBuilt):
        Daemon._launch(daemon, attempt)
    launch, = captured
    assert launch.cwd == str(neutral) and launch.env_add["CODEX_HOME"] == str(daemon.root / "home")
    assert launch.argv[launch.argv.index("--sandbox") + 1] == FULL_ACCESS
    assert {"--ephemeral", "--ignore-user-config", "--ignore-rules", "--skip-git-repo-check",
            "features.hooks=true", "features.unified_exec=false"} <= set(launch.argv)
    assert "features.hooks=false" not in launch.argv
    assert installed_publish_hooks(launch.argv) and any(guard in arg for arg in launch.argv)
    job = daemon.store.get_job(result["job_id"])
    assert Daemon._salvage(daemon, job, attempt) == ([], None, {})

    # The same stored sandbox on a Claude lane keeps the review root and empty MCP config.
    claude = adapter.build_launch(daemon._spec(job), "no-such-job/a1", daemon.root / "claude-attempt",
        make_lane(account="no-such-user@example.invalid"), {}, "no-such-model", None, Path(job["prompt_path"]), None)
    assert claude.cwd == str(neutral) and claude.notes["publish_denied"]
    assert "--dangerously-skip-permissions" in claude.argv and "--permission-mode" not in claude.argv
    assert claude.argv[claude.argv.index("--add-dir") + 1] == str(harness.workdir)
    assert json.loads(claude.argv[claude.argv.index("--mcp-config") + 1]) == {"mcpServers": {}}
    assert "CLAUDE_MEMORY_STORES" in claude.env_remove


@pytest.mark.parametrize("tasks,overrides,allowed", [
    (["build"], {"task": "research", "tier": "standard"}, False),
    (["build"], {}, False),                                   # a pinned job with no task
    (["*"], {}, True),
    (["*"], {"task": "research", "tier": "standard"}, True),
])
def test_the_policy_names_the_tasks(state_daemon, tasks, overrides, allowed):
    daemon, harness = state_daemon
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


@pytest.mark.parametrize("kind,task,isolated", [
    pytest.param("dispatch", "build", False, id="dispatch"),
    pytest.param("dispatch", "review", False, id="review"),
    pytest.param("dispatch", "review", True, id="isolated-review"),
    pytest.param("gate-review", None, True, id="gate-round"),
    pytest.param("revive", "build", False, id="revive"),
    pytest.param("handoff", "build", False, id="handoff"),
])
@pytest.mark.parametrize("policy,sandbox", [
    ("allowing", FULL_ACCESS), ("missing", FULL_ACCESS), ("excluding", FULL_ACCESS),
    ("default", FULL_ACCESS), ("default", protocol.POLICY_SANDBOX), ("default", "read-only"),
    ("allowing", "read-only"),
])
def test_task_policy_and_explicit_access_across_submissions(state_daemon, kind, task, isolated, policy, sandbox):
    daemon, harness = state_daemon
    if policy == "allowing":
        _allow(daemon, task or "*")
    elif policy == "excluding":
        _allow(daemon, "research")
    elif policy == "default":
        daemon.policy["permissions"] = {"*": FULL_ACCESS}
    changes = {}
    if kind == "revive":
        changes.update(in_place=True, no_preamble=True)
    if isolated:
        changes.update(isolated_review=True, review_root=str(harness.workdir))
    if kind == "gate-review":
        neutral = daemon.root / "neutral-fixture"
        neutral.mkdir()
        changes.update(workdir=str(neutral), round_lease="gate:nonexistent-fixture:round:1")
    if task == "review":
        changes.update(review_subject="nonexistent-review-subject", caller_family="claude")
    ask = harness.submit_args(kind=kind, task=task, sandbox=sandbox, **changes)
    if sandbox == FULL_ACCESS and policy in ("missing", "excluding"):
        before = _resume_snapshot(daemon)
        reply = _submit_on_wire(daemon, ask)
        assert not reply.ok and reply.error.code == 7
        assert reply.error.reason == "full-access-policy" and reply.error.details is None
        if isolated:
            assert reply.error.fix == "use read-only access for an isolated review or gate round"
        assert _resume_snapshot(daemon) == before
        return
    result = daemon.dispatch("submit", ask)
    job = daemon.store.get_job(result["job_id"])
    full = sandbox != "read-only"
    assert result["sandbox"] == (FULL_ACCESS if full else "read-only")
    assert job["full_access"] is full
    assert daemon._spec(job).full_access is full
    assert job["sandbox"] == ("workspace-write" if full else "read-only")
    if isolated:
        assert result["worktree"] is None and daemon._launch_dir(job) == ask["workdir"]
        if kind == "gate-review":
            assert not (daemon.root / "jobs" / job["job_id"] / "prompt.prepared.md").exists()
    elif full and kind != "revive":
        assert result["worktree"] == str(daemon.root / "worktrees" / job["job_id"])
    assert job["kind"] == kind and job["task"] == task
    assert bool(job["isolated_review"]) is isolated
    if task == "review":
        assert job["review_subject"] == "nonexistent-review-subject" and job["review_round"] == 1
        prepared = daemon.root / "jobs" / job["job_id"] / "prompt.prepared.md"
        assert "Do not commit, push or publish" in prepared.read_text()


@pytest.mark.parametrize("policy,overrides,reason", [
    ("allowing", {"caller_family": "codex"}, "review-same-family"),
    ("allowing", {"push_branch": "nonexistent-remote-branch"}, "review-publish"),
    ("missing", {"push_branch": "nonexistent-remote-branch"}, "review-publish"),
    ("missing", {"workdir": "/nonexistent-fixture/review"}, "full-access-policy"),
])
def test_review_refusal_precedence(state_daemon, policy, overrides, reason):
    daemon, harness = state_daemon
    if policy == "allowing":
        _allow(daemon, "review")
    ask = harness.submit_args(task="review", sandbox=FULL_ACCESS, **overrides)
    with pytest.raises(AdapterError) as error:
        daemon.dispatch("submit", ask)
    assert error.value.reason == reason
    assert daemon.store.list_jobs() == []


def test_a_writable_job_without_a_committed_repository_is_refused_as_any_writer_is(state_daemon, monkeypatch):
    from subfleet import daemon as module

    daemon, harness = state_daemon
    monkeypatch.setattr(module, "git_head", lambda *_args, **_opts: None)
    _allow(daemon, "build")
    with pytest.raises(AdapterError) as error:
        daemon.dispatch("submit", harness.submit_args(sandbox=FULL_ACCESS, task="build", tier="standard"))
    assert error.value.reason == "writable-repository"
    assert daemon.store.list_jobs() == []


def _finished(daemon, harness, **overrides) -> str:
    result = daemon.dispatch("submit", harness.submit_args(**overrides))
    source = result["job_id"]
    worktree = result["worktree"]
    if worktree:
        Path(worktree).mkdir()
    attempt_id = f"{source}/a1"
    model = daemon.policy["models"]["astra"]["id"]
    daemon.store.add_attempt(attempt_id=attempt_id, job_id=source, seq=1, lane_id="codex-1",
                             model_requested=model, state="succeeded", rc=0,
                             native_session_id=f"nonexistent-session-{source}",
                             evidence_json=json.dumps({"model_short": "astra"}))
    daemon.store.update_job(source, state="succeeded", rc=0, finished_at=utcnow(),
                            accepted_attempt_id=attempt_id, worktree=worktree)
    return source


@pytest.mark.parametrize("original,current", [
    ("read-only", FULL_ACCESS), ("workspace-write", FULL_ACCESS),
    (FULL_ACCESS, "read-only"), (FULL_ACCESS, "workspace-write"),
    ("workspace-write", "read-only"), ("read-only", "workspace-write"),
])
@pytest.mark.parametrize("legacy", [False, True])
def test_resume_uses_current_source_task_policy_and_same_folder(state_daemon, original, current, legacy):
    daemon, harness = state_daemon
    daemon.policy["permissions"] = {"build": original, "*": "read-only"}
    source = _finished(daemon, harness, task="build", sandbox=protocol.POLICY_SANDBOX)
    row = daemon.store.get_job(source)
    daemon.policy["permissions"] = {"build": current, "*": original}
    result = daemon.dispatch("submit", harness.submit_args(kind="resume", parent_job_id=source,
        task="research", sandbox=original if legacy else protocol.POLICY_SANDBOX))
    resumed = daemon.store.get_job(result["job_id"])
    assert result["sandbox"] == current
    assert resumed["task"] == "build" and resumed["full_access"] is (current == FULL_ACCESS)
    assert resumed["workdir"] == (row["worktree"] or row["workdir"])
    assert resumed["in_place"] and result["worktree"] is None
    from tests.unit.test_codex_adapter import GUARD_OVERRIDE
    launch = CodexAdapter(codex_bin=FAKE_CODEX).resume_launch(daemon._spec(resumed),
        "no-such-resume/a1", daemon.root / "resume-attempt", daemon.store.get_lane("codex-1"), {},
        f"nonexistent-session-{source}", Path(resumed["prompt_path"]), GUARD_OVERRIDE)
    assert launch.argv.count("--sandbox") == 1 and launch.argv.index("--sandbox") < launch.argv.index("resume")
    assert launch.argv[launch.argv.index("--sandbox") + 1] == current
    assert launch.cwd == resumed["workdir"]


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


def test_a_capacity_probe_is_not_a_submittable_full_access_job(state_daemon):
    daemon, harness = state_daemon
    daemon.policy["permissions"] = {"*": FULL_ACCESS}
    with pytest.raises(protocol.ProtocolError, match="requires a job"):
        daemon.submit(protocol.SubmitArgs(**harness.submit_args(kind="probe", sandbox=protocol.POLICY_SANDBOX)))
    assert daemon.store.list_jobs() == []


@pytest.mark.parametrize("provider,permission", [
    ("codex", "bypass"), ("claude", "bypass"), ("codex", "ask"),
    ("claude", "accept-edits"), ("codex", "read-only"),
])
def test_turn_policy_keeps_persons_permission_choice(state_daemon, monkeypatch, adapter, provider, permission):
    from subfleet.conversations.launch import claude_launch, spec_from_manifest
    from tests.unit.test_codex_turn import CodexTurn, HASH, MID, hooks_ok, to_running

    daemon, harness = state_daemon
    daemon.policy["permissions"] = {"*": FULL_ACCESS}
    daemon.policy["network"] = {"codex_workspace_write": False}
    service = daemon.conversations
    monkeypatch.setattr(service.store, "message_text", lambda _: "Synthetic turn")
    monkeypatch.setattr(service, "_check_workspace", lambda *a: None)
    conversation = dict(conversation_id="no-such-conversation", provider=provider, workspace=str(harness.workdir),
                        lane_id="codex-1", native_session_id=None, allow_main=False)
    message = dict(message_id=MID, attachments=[], text_path=harness.submit_args()["prompt_path"],
                   turn_seq=1, digest="d" * 64, settings={"model": "astra" if provider == "codex" else "opus",
                                                         "permission": permission, "effort": "high"})
    job = service._submit_turn(conversation, message)
    turn = json.loads((daemon.root / "jobs" / job["job_id"] / "manifest.json").read_text())["turn"]
    assert bool(job["full_access"]) is (permission == "bypass")
    assert job["sandbox"] == ("read-only" if permission == "read-only" else "workspace-write")
    if provider == "codex":
        monkeypatch.setattr("tests.unit.test_codex_turn.hooks_ok", lambda: hooks_ok(cwd=turn["cwd"]))
        spec = spec_from_manifest(turn, lane_email=None, guard_hash=HASH, model_ref="gpt-6-astra")
        params = to_running(CodexTurn(spec))["params"]
        assert params["sandboxPolicy"]["type"] == {
            "bypass": "dangerFullAccess", "ask": "workspaceWrite", "read-only": "readOnly"}[permission]
        guard = SimpleNamespace(override="hooks={}", executable=FAKE_CODEX, hooks_hash=HASH)
        launch = service.launch(job, {"attempt_id": "no-such-job/a1"}, daemon.store.get_lane("codex-1"),
                                {}, daemon.root, "gpt-6-astra", guard_result=guard)
        assert ("features.unified_exec=false" in launch.argv) is (permission == "bypass")
    else:
        launch = claude_launch(turn, attempt_id="no-such-job/a1", attempt_dir=daemon.root,
            lane=make_lane(account="no-such-user@example.invalid"), credential_env={},
            model_id="no-such-model", adapter=adapter)
        assert ("--dangerously-skip-permissions" in launch.argv) is (permission == "bypass")
        assert ("acceptEdits" in launch.argv) is (permission == "accept-edits")


@pytest.mark.parametrize("kind", ["dispatch", "resume", "handoff", "revive"])
def test_queued_full_access_is_refused_if_the_current_policy_withdraws_it(state_daemon, monkeypatch, kind):
    """C-12.12: a queue entry does not confer access under a later policy."""
    from dataclasses import replace

    from subfleet import daemon as module
    from tests.fake.test_resume_contract import reload_policy
    from tests.fake_adapter import FakeAdapter

    daemon, harness = state_daemon
    daemon.policy["permissions"]["build"] = FULL_ACCESS
    reload_policy(daemon)
    ask = dict(sandbox=protocol.POLICY_SANDBOX, task="build", tier="standard", pinned_lane="codex-1", in_place=True)
    if kind == "resume":
        source = _finished(daemon, harness, **ask)
        ask.update(kind="resume", parent_job_id=source, sandbox=protocol.POLICY_SANDBOX)
    else:
        ask.update(kind=kind, no_preamble=kind == "revive")
    if kind == "revive":
        # Revives always require a probe, even with measured usage. Supply
        # its same-pass approval without starting a provider.
        monkeypatch.setattr(daemon, "_prepare_route", lambda *_: ({("codex-1", "astra")}, daemon._desktop_identity()))
    daemon.dispatch("lanes", {"action": "hold", "lane_id": "codex-1", "until": after(3600)})
    job_id = daemon.dispatch("submit", harness.submit_args(**ask))["job_id"]
    job = daemon.store.get_job(job_id)
    assert job["kind"] == kind and job["full_access"] is True
    daemon._admit()
    assert daemon.store.get_job(job_id)["state"] in ("queued", "waiting")
    assert daemon.store.list_attempts(job_id) == []

    daemon.policy["permissions"]["build"] = "workspace-write"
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

    def no_guard(*_args, **_kwargs):
        pytest.fail("policy refusal must precede guard preparation")

    refused_job = daemon._refused_job

    def observe_refusal(job_id, exc):
        reasons.append(exc.reason)
        return refused_job(job_id, exc)

    monkeypatch.setattr(module, "get_adapter", lambda _: ObserveLaunch())
    monkeypatch.setattr(daemon, "_guard_override", no_guard)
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


def test_revoked_full_access_cannot_launch_a_recovered_retry(state_daemon, monkeypatch):
    from tests.fake.test_resume_contract import reload_policy

    daemon, harness = state_daemon
    _allow(daemon, "review")
    reload_policy(daemon)
    result = daemon.dispatch("submit", harness.submit_args(task="review", sandbox=FULL_ACCESS,
                                                          caller_family="claude", max_attempts=2))
    job_id = result["job_id"]
    workspace = Path(result["worktree"])
    workspace.mkdir()
    evidence = workspace / "synthetic-review-scratch.txt"
    evidence.write_text("kept for the same job\n")
    daemon._admit()
    first, = daemon.store.list_attempts(job_id)
    daemon._pending_launches.discard(first["attempt_id"])
    daemon._process_attempt(first["attempt_id"])
    recovered = daemon.store.get_attempt(first["attempt_id"])
    assert recovered["outcome_detail"] == "reserved-no-launch"
    assert daemon.store.get_job(job_id)["state"] == "queued"

    _allow(daemon, "build")
    reload_policy(daemon)
    daemon._admit()
    old, retry = daemon.store.list_attempts(job_id)
    assert old == recovered and retry["seq"] == 2

    def unexpected(*_args, **_kwargs):
        pytest.fail("policy refusal must precede adapter work and guardian preparation")

    with monkeypatch.context() as blocked:
        blocked.setattr(daemon, "_adapter", unexpected)
        blocked.setattr(daemon, "_guard_override", unexpected)
        blocked.setattr(daemon, "_spawn_guardian", unexpected)
        Daemon._launch(daemon, retry)
    daemon._finalize(daemon.store.get_attempt(retry["attempt_id"]))
    job = daemon.store.get_job(job_id)
    assert (job["state"], job["rc"], job["full_access"]) == ("failed", 7, True)
    assert job["accepted_attempt_id"] is None
    assert Path(job["worktree"]) == workspace and evidence.read_text() == "kept for the same job\n"
    ended = daemon.store.get_attempt(retry["attempt_id"])
    assert ended["attempt_id"] == retry["attempt_id"] and ended["lane_id"] == first["lane_id"]
    assert ended["outcome_detail"].startswith("full-access-policy: ")
    assert ended["child_pid"] is None and not daemon._saved_launch(ended).argv


def _resume_snapshot(daemon):
    return {table: daemon.store.query(f"SELECT * FROM {table} ORDER BY rowid")
            for table in ("leases", "events", "jobs")}


def test_a_resume_can_opt_in_on_a_plain_source(state_daemon):
    daemon, harness = state_daemon
    _allow(daemon, "build")
    source = _finished(daemon, harness, sandbox="workspace-write", task="build", tier="standard")
    reply = _submit_on_wire(daemon, harness.submit_args(kind="resume", parent_job_id=source, sandbox=FULL_ACCESS))
    assert reply.ok and reply.result["sandbox"] == FULL_ACCESS


@pytest.mark.parametrize("tasks", [None, ["research"]], ids=["missing", "excluding"])
def test_policy_refusal_of_a_resume_writes_no_retention_fence(state_daemon, tasks):
    daemon, harness = state_daemon
    _allow(daemon, "build")
    source = _finished(daemon, harness, sandbox="workspace-write", task="build", tier="standard")
    if tasks is None:
        daemon.policy.pop("full_access")
    else:
        _allow(daemon, *tasks)
    before = _resume_snapshot(daemon)
    args = harness.submit_args(kind="resume", parent_job_id=source, sandbox=FULL_ACCESS, task="research")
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
