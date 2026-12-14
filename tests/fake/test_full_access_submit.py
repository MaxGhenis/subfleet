"""C-12.12, D-FULL-ACCESS1: submit takes `danger-full-access` only where the policy allows it.

The job is stored as a writer (`workspace-write`) marked `full_access`, so its
worktree, salvage, holds and retention are a writer's; only the Codex launch
differs (tests/unit/test_full_access.py).
"""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from subfleet import protocol
from subfleet.adapters.base import AdapterError
from subfleet.adapters.codex import CodexAdapter
from subfleet.contracts import FULL_ACCESS, Credential, Reading, ReadingLabel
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


def test_explicit_writer_pin_wins_over_wildcard_full_access(state_daemon):
    daemon, harness = state_daemon
    daemon.policy["permissions"] = {"*": FULL_ACCESS}
    result = daemon.dispatch("submit", harness.submit_args(sandbox="workspace-write"))
    assert result["sandbox"] == "workspace-write" and result["worktree"]
    assert not daemon.store.get_job(result["job_id"])["full_access"]


@pytest.mark.parametrize("kind,sandbox", [("revive", "workspace-write"), ("handoff", "workspace-write"),
                                          ("handoff", "read-only")])
def test_session_capability_keeps_old_clients_concrete_requests(state_daemon, monkeypatch, kind, sandbox):
    daemon, harness = state_daemon
    daemon.policy["permissions"] = {"*": FULL_ACCESS}
    assert protocol.SESSION_SANDBOX_CAPABILITY in daemon.conversations.handle("capabilities", {}, None)["capabilities"]
    monkeypatch.setattr("subfleet.sessions.revive.recorded_model", lambda _: None)
    ask = harness.submit_args(kind=kind, sandbox=sandbox, in_place=kind == "revive",
                              no_preamble=kind == "revive", max_attempts=1)
    assert daemon.dispatch("submit", ask)["sandbox"] == sandbox


def test_handoff_preview_resolves_daemon_policy_without_staging_or_submission(state_daemon):
    daemon, harness = state_daemon
    daemon.policy["permissions"] = {"*": FULL_ACCESS}
    args = protocol.SubmitArgs("no-such-preview", "handoff", str(harness.workdir), "", "policy", dry_run=True)
    assert daemon.submit(args) == {"dry_run": True, "sandbox": FULL_ACCESS}
    assert not daemon.store.list_jobs()


def test_handoff_preview_probes_only_conditional_permissions(state_daemon, monkeypatch):
    from subfleet.salvage import SalvageError

    def unavailable(*a, **kw):
        raise SalvageError("no such repository")

    daemon, harness = state_daemon
    monkeypatch.setattr("subfleet.daemon.git_head", unavailable)
    args = protocol.SubmitArgs("no-such-preview", "handoff", str(harness.workdir), "", "policy", dry_run=True)
    assert daemon.submit(args)["sandbox"] == "read-only"
    with pytest.raises(AdapterError) as error:
        daemon.submit(replace(args, task="review"))
    assert error.value.reason == "handoff-git"
    assert protocol.refuse("no-such-id", error.value).error.fix == "retry the handoff, or pass -s read-only"


@pytest.mark.parametrize("kind,shipped", [("handoff", "read-only"), ("revive", "workspace-write")])
@pytest.mark.parametrize("full", [False, True])
def test_daemon_resolves_unpinned_taskless_sessions(state_daemon, monkeypatch, kind, shipped, full):
    daemon, harness = state_daemon
    if full:
        daemon.policy["permissions"] = {"*": FULL_ACCESS}
    monkeypatch.setattr("subfleet.sessions.revive.recorded_model", lambda _: None)
    result = daemon.dispatch("submit", harness.submit_args(kind=kind, sandbox=protocol.POLICY_SANDBOX,
        caller_session="nonexistent-session"))
    assert result["sandbox"] == (FULL_ACCESS if full else shipped)
    if kind == "revive":
        job = daemon.store.get_job(result["job_id"])
        assert job["in_place"] and job["max_attempts"] == 1 and result["worktree"] is None
        assert daemon._launch_dir(job) == str(harness.workdir)
        path = daemon.root / "jobs" / job["job_id"]
        assert json.loads((path / "manifest.json").read_bytes())["preamble"] is False
        assert not (path / "prompt.prepared.md").exists()


@pytest.mark.parametrize("sandbox", [protocol.POLICY_SANDBOX, "workspace-write", FULL_ACCESS])
def test_revive_with_no_native_identity_cannot_start_a_fresh_job(state_daemon, sandbox):
    daemon, harness = state_daemon
    daemon.policy["permissions"] = {"*": FULL_ACCESS}
    ask = harness.submit_args(kind="revive", sandbox=sandbox)
    del ask["caller_session"]
    with pytest.raises(AdapterError) as error:
        daemon.dispatch("submit", ask)
    assert (error.value.reason, error.value.code) == ("revive-no-session", 7)
    assert not daemon.store.list_jobs()


@pytest.mark.parametrize("model", ["astra", "opus"])
@pytest.mark.parametrize("when", ["submit", "reservation"])
def test_direct_revive_cannot_continue_an_isolated_lane(state_daemon, monkeypatch, model, when):
    daemon, harness = state_daemon
    if model == "opus":
        _add_claude_lane(daemon)
    lane = daemon.policy["models"][model]["provider"] + "-1"
    session = "00000000-0000-4000-8000-00000000abcf"
    source = _finished(daemon, harness, pinned_model=model, sandbox="read-only",
                       isolated_review=True, review_root=str(harness.workdir))
    attempt = f"{source}/a1"
    monkeypatch.setattr("subfleet.sessions.revive.recorded_model", lambda _: None)
    ask = harness.submit_args(kind="revive", pinned_model=model, caller_session=session.upper(), sandbox="policy")
    if when == "submit":
        daemon.store.update_attempt(attempt, native_session_id=session)
        with pytest.raises(AdapterError) as error:
            daemon.dispatch("submit", ask)
        assert (error.value.reason, error.value.code) == ("revive-lane-session", 7)
        return
    # Race the early check. The lane identity first appears during routing.
    job = daemon.dispatch("submit", ask)["job_id"]

    def prepare(*args):
        daemon.store.update_attempt(attempt, native_session_id=session)
        return {(lane, model)}, daemon._desktop_identity()

    monkeypatch.setattr(daemon, "_prepare_route", prepare)
    daemon._admit()
    assert daemon.store.get_job(job)["rc"] == 7 and not daemon.store.list_attempts(job)
    assert any("headless lane" in n["text"] for n in daemon.store.list_notices() if n["job_id"] == job)


def test_completed_resumes_keep_the_original_native_session_provenance(state_daemon, monkeypatch):
    from subfleet.conversations.catalog import _attempt_native_ids
    daemon, harness = state_daemon
    monkeypatch.setattr("subfleet.sessions.revive.recorded_model", lambda _: None)
    native = "no-such-operator-session"
    ask = dict(kind="revive", caller_session=native, sandbox="policy")
    source = _finished(daemon, harness, **ask)
    daemon.store.update_attempt(f"{source}/a1", native_session_id=native)
    for _ in range(2):
        source = _finished(daemon, harness, kind="resume", parent_job_id=source)
        daemon.store.update_attempt(f"{source}/a1", native_session_id=native)
    assert daemon.dispatch("submit", harness.submit_args(**ask))["created"]
    assert native not in daemon._lane_session_ids()
    assert native not in _attempt_native_ids(daemon.root)


@pytest.mark.parametrize("origin", ["dispatch", "revive", "turn"])
def test_lane_provenance_follows_resume_links_even_with_a_legacy_root(state_daemon, origin):
    from subfleet.conversations.catalog import _attempt_native_ids
    daemon, harness = state_daemon
    root = _finished(daemon, harness)
    native = "no-such-continuation"
    parent = root
    for _ in range(2):
        parent = _finished(daemon, harness, kind="resume", parent_job_id=parent)
        daemon.store.update_attempt(f"{parent}/a1", native_session_id=native)
    # Imported roots can have their native ID recovered from artifacts only.
    daemon.store.update_attempt(f"{root}/a1", native_session_id=None)
    daemon.store.update_job(root, kind=origin)
    for listing in (daemon._lane_session_ids(), _attempt_native_ids(daemon.root)):
        assert (native in listing) is (origin == "dispatch")


@pytest.mark.parametrize("alias", ["00000000-0000-4000-8000-00000000ABCF", "0000000000004000800000000000abcf"])
def test_direct_revive_recognizes_a_headless_transcript_without_a_retained_attempt(
        state_daemon, monkeypatch, tmp_path, alias):
    from tests import sessions_fixtures as fx
    daemon, harness = state_daemon
    home = fx.claude_home(tmp_path, monkeypatch)
    fx.transcript(home, "00000000-0000-4000-8000-00000000abcf", fx.headless())
    monkeypatch.setattr("subfleet.sessions.revive.recorded_model", lambda _: None)
    with pytest.raises(AdapterError) as caught:
        daemon.dispatch("submit", harness.submit_args(kind="revive", caller_session=alias, sandbox="policy"))
    assert (caught.value.reason, caught.value.code) == ("revive-lane-session", 7)
    assert not daemon.store.list_jobs()


def test_revive_reservation_checks_one_identity_with_sql_exists(state_daemon, monkeypatch):
    daemon, harness = state_daemon
    native = "00000000-0000-4000-8000-00000000abcf"
    source = _finished(daemon, harness)
    daemon.store.update_attempt(f"{source}/a1", native_session_id=native.upper())
    monkeypatch.setattr(daemon, "_lane_session_ids", lambda: pytest.fail("enumerated retained identities"))
    monkeypatch.setattr("subfleet.sessions.transcripts.transcript_path",
                        lambda *a: pytest.fail("read transcript during reservation"))
    checks = []
    one = daemon.store.one

    def observe(sql, params=()):
        if "EXISTS" in sql.upper() and "native_session_id" in sql:
            assert daemon.store._holds_writer()
            checks.append(params)
        return one(sql, params)

    monkeypatch.setattr(daemon.store, "one", observe)
    with daemon.store.transaction():
        with pytest.raises(AdapterError) as caught:
            daemon._check_native_session(native.replace("-", ""), "revive")
    assert caught.value.reason == "revive-lane-session"
    assert len(checks) == 1 and native in checks[0]


def test_shipped_isolated_dispatch_still_requires_explicit_read_only(state_daemon):
    daemon, harness = state_daemon
    ask = harness.submit_args(sandbox=protocol.ISOLATED_DEFAULT, isolated_review=True, review_root=str(harness.workdir))
    reply = _submit_on_wire(daemon, ask)
    assert not reply.ok and reply.error.code == 7 and "-s read-only" in reply.error.fix
    assert daemon.dispatch("submit", {**ask, "sandbox": "read-only"})["sandbox"] == "read-only"
    # A direct policy request, including the older gate path, can still resolve read-only.
    assert daemon.dispatch("submit", {**ask, "sandbox": protocol.POLICY_SANDBOX})["sandbox"] == "read-only"


@pytest.mark.parametrize("sandbox,reason", [("read-only", "mcp-read-only"), (FULL_ACCESS, "mcp-isolated")])
def test_isolated_mcp_refusal_is_specific_on_the_wire(state_daemon, sandbox, reason):
    daemon, harness = state_daemon
    daemon.policy["permissions"] = {"*": FULL_ACCESS}
    ask = harness.submit_args(sandbox=sandbox, isolated_review=True, review_root=str(harness.workdir),
                              pinned_model="opus", mcp_servers=["no-such-server"])
    with pytest.raises(AdapterError) as error:
        daemon.dispatch("submit", ask)
    assert (error.value.reason, error.value.code) == (reason, 7)
    reply = _submit_on_wire(daemon, ask)
    assert not reply.ok and reply.error.code == 7 and reply.error.fix == error.value.fix
    assert ("read-only" in reply.error.message) == (sandbox == "read-only")
    assert "MCP" in reply.error.message and "-s " not in reply.error.fix


def test_task_default_and_explicit_full_access_have_one_digest(state_daemon):
    daemon, harness = state_daemon
    daemon.policy["permissions"] = {"build": FULL_ACCESS, "*": "read-only"}
    ask = harness.submit_args(task="build", sandbox=protocol.POLICY_SANDBOX)
    first = daemon.dispatch("submit", ask)
    assert first["sandbox"] == FULL_ACCESS
    assert daemon.dispatch("submit", {**ask, "sandbox": FULL_ACCESS}) == {**first, "created": False}
    with pytest.raises(protocol.ProtocolError, match="different payload"):
        daemon.dispatch("submit", {**ask, "sandbox": "workspace-write"})


@pytest.mark.parametrize("model", ["astra", "opus"])
def test_taskless_isolated_publication_is_refused_before_host_validation(state_daemon, model):
    daemon, harness = state_daemon
    daemon.policy["permissions"] = {"*": FULL_ACCESS}
    ask = harness.submit_args(pinned_model=model, isolated_review=True, review_root=str(harness.workdir),
                              sandbox=protocol.POLICY_SANDBOX, push_branch="no-such-branch")
    with pytest.raises(AdapterError) as error:
        daemon.dispatch("submit", ask)
    assert (error.value.reason, error.value.code) == ("review-publish", 7)
    assert daemon.store.list_jobs() == []


@pytest.mark.parametrize("sandbox", ["read-only", FULL_ACCESS])
@pytest.mark.parametrize("model", ["astra", "opus"])
def test_host_refuses_an_already_stored_isolated_review(state_daemon, model, sandbox):
    from subfleet import host_push
    from subfleet.review_publish import publishing_denied

    daemon, harness = state_daemon
    daemon.policy["permissions"] = {"*": FULL_ACCESS}
    answer = daemon.dispatch("submit", harness.submit_args(pinned_model=model, isolated_review=True,
        review_root=str(harness.workdir), sandbox=sandbox))
    job = daemon.store.get_job(answer["job_id"])
    assert not job["task"] and job["kind"] == "dispatch"
    with pytest.raises(host_push.PushError, match="review publish: denied"):
        daemon._publish_bundle(job)
    assert publishing_denied(daemon._spec(job))


def _add_claude_lane(daemon):
    lane = daemon.store.get_lane("codex-1")
    daemon.store.put_lane(replace(lane, lane_id="claude-1", provider="claude",
        account_key="claude:no-such-user@example.invalid", credential=Credential("claude", lane.home, "home")))
    daemon.store.add_reading(Reading("claude-1", "account", "seven_day", .1,
                                    after(3600), ReadingLabel.PROVIDER, "fixture", utcnow()))


@pytest.mark.parametrize("case", ["review", "gate", "taskless"])
@pytest.mark.parametrize("provider,model", [("codex", "astra"), ("claude", "opus")])
def test_isolated_full_access_launch_keeps_the_review_folder_and_hooks(
        state_daemon, monkeypatch, case, provider, model, adapter):
    """Inspect the assembled provider environment without spawning the guardian or running a hook."""
    from subfleet.guard.preflight import override_string
    from subfleet.review_publish import installed_publish_hooks, pinned_environment

    daemon, harness = state_daemon
    daemon.policy["permissions"] = {"*": FULL_ACCESS}
    neutral = daemon.root / "no-such-review"
    neutral.mkdir()
    home = str(daemon.root / "home")
    if provider == "claude":
        _add_claude_lane(daemon)
    gate = case == "gate"
    ask = harness.submit_args(kind="gate-review" if gate else "dispatch", task="review" if case == "review" else None,
        pinned_model=model, workdir=str(neutral), isolated_review=True, review_root=str(harness.workdir),
        caller_family="claude" if provider == "codex" else "codex",
        round_lease="gate:no-such-gate:round:1" if gate else None,
        sandbox=protocol.POLICY_SANDBOX if gate else protocol.ISOLATED_DEFAULT)
    result = daemon.dispatch("submit", ask)
    daemon._admit()
    attempt, = daemon.store.list_attempts(result["job_id"])
    codex = CodexAdapter(codex_bin=FAKE_CODEX)
    codex.isolation_inspector = lambda *a, **kw: (
        {"requirements": None}, {"layers": [{"name": {"type": "user"}, "config": {}}]}, [])
    monkeypatch.setattr(daemon, "_adapter", lambda name: codex if name == "codex" else adapter)
    mandatory = {"CODEX_API_KEY", "OPENAI_API_KEY", "ANTHROPIC_API_KEY"}
    if provider == "claude":
        mandatory |= {"ANTHROPIC_AUTH_TOKEN", "CLAUDE_MEMORY_STORES", "CLAUDE_CODE_REMOTE_MEMORY_DIR",
                      "CLAUDE_CODE_ADDITIONAL_DIRECTORIES_CLAUDE_MD", "CLAUDE_COWORK_MEMORY_NONEXISTENT"}
    foreign = "CLAUDE_CODE_OAUTH_TOKEN" if provider == "codex" else "OPENAI_NONEXISTENT_TOKEN"
    additions = dict.fromkeys(mandatory | {foreign}, "nonexistent")
    if provider == "claude":
        additions["CLAUDE_CONFIG_DIR"] = home
    monkeypatch.setattr(daemon, "_credential_environment", lambda _: additions)
    guard = "/nonexistent-guard"
    monkeypatch.setattr(daemon, "_guard_override", lambda *a, publish_command, **kw:
                        override_string(guard, publish_command=publish_command) if provider == "codex" else None)
    captured = []

    class LaunchBuilt(Exception):
        pass

    def capture(lane, launch):
        captured.append((launch, Daemon._launch_environment(daemon, lane, launch)))
        raise LaunchBuilt

    monkeypatch.setattr(daemon, "_publish_self_test", lambda lane, launch, attempt: (launch, None))
    monkeypatch.setattr(daemon, "_launch_environment", capture)
    with pytest.raises(LaunchBuilt):
        Daemon._launch(daemon, attempt)
    (launch, env), = captured
    assert launch.cwd == str(neutral) and launch.notes["publish_denied"]
    assert (mandatory | {foreign}).isdisjoint(env)
    assert pinned_environment().items() <= env.items()
    hook, = installed_publish_hooks(launch.argv)
    assert "review-publish-hook" in hook
    if provider == "codex":
        assert env["CODEX_HOME"] == home
        assert launch.argv[launch.argv.index("--sandbox") + 1] == FULL_ACCESS
        assert {"--ephemeral", "--ignore-user-config", "--ignore-rules", "--skip-git-repo-check",
                "features.hooks=true", "features.unified_exec=false"} <= set(launch.argv)
        assert "features.hooks=false" not in launch.argv and any(guard in arg for arg in launch.argv)
    else:
        assert env["CLAUDE_CONFIG_DIR"] == home
        assert "--dangerously-skip-permissions" in launch.argv and "--permission-mode" not in launch.argv
        assert launch.argv[launch.argv.index("--add-dir") + 1] == str(harness.workdir)
        assert json.loads(launch.argv[launch.argv.index("--mcp-config") + 1]) == {"mcpServers": {}}
    job = daemon.store.get_job(result["job_id"])
    assert Daemon._salvage(daemon, job, attempt) == ([], None, {})


def test_isolated_salvage_uses_the_repository_present_at_reservation(state_daemon, monkeypatch):
    from subfleet import daemon as module

    daemon, harness = state_daemon
    daemon.policy["permissions"] = {"*": FULL_ACCESS}
    folder = daemon.root / "no-such-review"
    folder.mkdir()
    answer = daemon.dispatch("submit", harness.submit_args(workdir=str(folder), isolated_review=True,
        review_root=str(harness.workdir), sandbox=protocol.POLICY_SANDBOX))
    baseline = "b" * 40
    monkeypatch.setattr(daemon, "_workspace", lambda job: (str(folder), baseline, None, []))
    daemon._admit()
    job = daemon.store.get_job(answer["job_id"])
    attempt, = daemon.store.list_attempts(job["job_id"])
    assert job["workdir_head"] is None and json.loads(attempt["evidence_json"])["baseline_commit"] == baseline

    class SnapshotRequested(Exception):
        pass

    def observe(workspace, head, *args, **kwargs):
        assert workspace == str(folder) and head == baseline
        raise SnapshotRequested

    monkeypatch.setattr(module, "salvage", observe)
    no_head = {**attempt, "evidence_json": json.dumps({"baseline_commit": None})}
    assert Daemon._salvage(daemon, {**job, "workdir_head": baseline}, no_head) == ([], None, {})
    with pytest.raises(SnapshotRequested):
        Daemon._salvage(daemon, job, attempt)
    with pytest.raises(SnapshotRequested):
        Daemon._salvage(daemon, {**job, "workdir_head": baseline}, {**attempt, "evidence_json": "{}"})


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
    if overrides.get("kind") == "resume":
        worktree = None if result["sandbox"] == "read-only" else daemon.store.get_job(source)["workdir"]
    elif worktree:
        Path(worktree).mkdir()
    attempt_id = f"{source}/a1"
    short = daemon.store.get_job(source)["pinned_model"]
    model = daemon.policy["models"][short]
    daemon.store.add_attempt(attempt_id=attempt_id, job_id=source, seq=1, lane_id=model["provider"] + "-1",
                             model_requested=model["id"], state="succeeded", rc=0,
                             native_session_id=f"nonexistent-session-{source}",
                             evidence_json=json.dumps({"model_short": short}))
    daemon.store.update_job(source, state="succeeded", rc=0, finished_at=utcnow(),
                            accepted_attempt_id=attempt_id, worktree=worktree)
    return source


@pytest.mark.parametrize("original,current", [
    ("read-only", FULL_ACCESS), ("workspace-write", FULL_ACCESS),
    (FULL_ACCESS, "read-only"), (FULL_ACCESS, "workspace-write"),
    ("workspace-write", "read-only"), ("read-only", "workspace-write"),
])
@pytest.mark.parametrize("legacy", [False, True])
def test_resume_keeps_source_access_or_upgrades_to_full(state_daemon, original, current, legacy):
    daemon, harness = state_daemon
    daemon.policy["permissions"] = {"build": original, "*": "read-only"}
    source = _finished(daemon, harness, task="build", sandbox=protocol.POLICY_SANDBOX)
    row = daemon.store.get_job(source)
    daemon.policy["permissions"] = {"build": current, "*": original}
    ask = harness.submit_args(kind="resume", parent_job_id=source,
                              task="research", sandbox=original if legacy else protocol.POLICY_SANDBOX)
    if original == FULL_ACCESS:
        before = _resume_snapshot(daemon)
        reply = _submit_on_wire(daemon, ask)
        assert not reply.ok and reply.error.reason == "full-access-policy"
        assert current in reply.error.message and "-s " not in reply.error.fix
        assert _resume_snapshot(daemon) == before
        _allow(daemon, "build")  # still authorized, despite the narrower default
    result = daemon.dispatch("submit", ask)
    resumed = daemon.store.get_job(result["job_id"])
    expected = FULL_ACCESS if FULL_ACCESS in (original, current) else original
    assert result["sandbox"] == expected
    assert resumed["task"] == "build" and resumed["full_access"] is (expected == FULL_ACCESS)
    assert resumed["workdir"] == (row["worktree"] or row["workdir"])
    assert bool(resumed["in_place"]) == (expected != "read-only") and result["worktree"] is None
    from tests.unit.test_codex_adapter import GUARD_OVERRIDE
    launch = CodexAdapter(codex_bin=FAKE_CODEX).resume_launch(daemon._spec(resumed),
        "no-such-resume/a1", daemon.root / "resume-attempt", daemon.store.get_lane("codex-1"), {},
        f"nonexistent-session-{source}", Path(resumed["prompt_path"]), GUARD_OVERRIDE)
    assert launch.argv.count("--sandbox") == 1 and launch.argv.index("--sandbox") < launch.argv.index("resume")
    assert launch.argv[launch.argv.index("--sandbox") + 1] == expected
    assert launch.cwd == resumed["workdir"]


def _old_reader(daemon, source, root):
    """A pre-write_preamble reader, independent of today's submit/manifest writer."""
    reader = "20200101-000000-nonexistent-reader"
    directory = daemon.root / "jobs" / reader
    directory.mkdir()
    parent = daemon.store.get_job(source)
    prior = daemon.store.get_attempt(parent["accepted_attempt_id"])
    daemon.store.add_job(parent, job_id=reader, request_id="no-such-reader-request", kind="resume",
                         parent_job_id=source, worktree=None, workdir=str(root), sandbox="read-only",
                         prompt_path=str(directory / "prompt.md"), accepted_attempt_id=None)
    daemon.store.add_attempt(attempt_id=f"{reader}/a1", job_id=reader, seq=1, state="succeeded", rc=0,
                             lane_id=prior["lane_id"], model_requested=prior["model_requested"],
                             evidence_json=prior["evidence_json"], native_session_id=prior["native_session_id"])
    daemon.store.update_job(reader, accepted_attempt_id=f"{reader}/a1")
    (directory / "prompt.md").write_bytes(b"Continue the synthetic task.")
    (directory / "manifest.json").write_bytes(
        b'{"job":{"workdir":%s},"workspace":{"worktree":null,"prefix":"pkg"},'
        b'"resume":{"source_job_id":%s,"source_attempt_id":%s,"native_session_id":%s,'
        b'"lane_id":%s,"model_id":%s}}' % tuple(json.dumps(v).encode() for v in (
            str(root), source, prior["attempt_id"], prior["native_session_id"],
            prior["lane_id"], prior["model_requested"])))
    return reader


@pytest.mark.parametrize("no_preamble", [False, True])
@pytest.mark.parametrize("legacy_reader", [False, True])
def test_second_resume_keeps_the_subfolder_and_writer_preference(
        state_daemon, monkeypatch, no_preamble, legacy_reader):
    from subfleet import daemon as module

    daemon, harness = state_daemon
    package = harness.workdir / "pkg"
    package.mkdir()
    monkeypatch.setattr(module, "git_head", lambda *a, **kw: "a" * 40)
    monkeypatch.setattr(module, "git_toplevel", lambda *a, **kw: str(harness.workdir))
    monkeypatch.setattr(module, "_git_prefix", lambda *a: "pkg")
    monkeypatch.setattr(module, "_commit_holds_dir", lambda *a: True)
    _add_claude_lane(daemon)
    source = _finished(daemon, harness, workdir=str(package), sandbox="workspace-write",
                       pinned_model="opus", no_preamble=no_preamble)
    root = Path(daemon.store.get_job(source)["worktree"])
    (root / "pkg").mkdir()
    if legacy_reader:
        first = _old_reader(daemon, source, root)
    else:
        first = _finished(daemon, harness, kind="resume", parent_job_id=source, sandbox=protocol.POLICY_SANDBOX)
    row = daemon.store.get_job(first)
    assert row["sandbox"] == ("read-only" if legacy_reader else "workspace-write")
    assert (row["worktree"] is None) == legacy_reader
    cwd = daemon._launch_dir(row, "claude")
    assert cwd == str(root / "pkg")
    if legacy_reader:
        assert not (daemon.root / "jobs" / first / "prompt.prepared.md").exists()
    attempt = daemon.root / "jobs" / first / "a1"
    attempt.mkdir(exist_ok=True)
    (attempt / "launch.json").write_text(json.dumps({"cwd": cwd}))
    daemon.policy["permissions"] = {"*": FULL_ACCESS}
    second = daemon.dispatch("submit", harness.submit_args(kind="resume", parent_job_id=first,
                                                           sandbox=protocol.POLICY_SANDBOX))
    job = daemon.store.get_job(second["job_id"])
    assert second["sandbox"] == FULL_ACCESS and daemon._launch_dir(job, "claude") == cwd
    assert daemon._launch_dir(job, "codex") == str(root)
    directory = daemon.root / "jobs" / second["job_id"]
    assert json.loads((directory / "manifest.json").read_text())["preamble"] is (not no_preamble)
    assert (directory / "prompt.prepared.md").exists() is (not no_preamble)


def test_legacy_reader_does_not_inherit_an_unrelated_writers_template(state_daemon):
    daemon, harness = state_daemon
    writer = _finished(daemon, harness, sandbox="workspace-write")
    reader = _old_reader(daemon, writer, Path(daemon.store.get_job(writer)["worktree"]))
    daemon.store.update_attempt(f"{writer}/a1", native_session_id="no-such-unrelated-session")
    daemon.policy["permissions"] = {"*": FULL_ACCESS}
    answer = daemon.dispatch("submit", harness.submit_args(kind="resume", parent_job_id=reader))
    manifest = daemon.root / "jobs" / answer["job_id"] / "manifest.json"
    assert json.loads(manifest.read_bytes())["preamble"] is False


@pytest.mark.parametrize("damage", ["truncated", "symlink", "mismatch", "missing"])
def test_untrusted_ancestor_uses_the_original_sources_prepared_file(state_daemon, damage):
    daemon, harness = state_daemon
    prepared = damage == "missing"
    writer = _finished(daemon, harness, sandbox="workspace-write", no_preamble=prepared)
    reader = _old_reader(daemon, writer, Path(daemon.store.get_job(writer)["worktree"]))
    path = daemon.root / "jobs" / writer / "manifest.json"
    if damage == "truncated":
        path.write_bytes(b'{"job":')
    elif damage == "symlink":
        path.symlink_to(path.rename(path.with_suffix(".other")))
    elif damage == "mismatch":
        record = json.loads(path.read_bytes())
        record["job"]["job_id"] = "no-such-other-job"
        path.write_text(json.dumps(record))
    else:
        path.unlink()
        (daemon.root / "jobs" / reader / "prompt.prepared.md").write_text("synthetic")
    daemon.policy["permissions"] = {"*": FULL_ACCESS}
    answer = daemon.dispatch("submit", harness.submit_args(kind="resume", parent_job_id=reader))
    manifest = daemon.root / "jobs" / answer["job_id"] / "manifest.json"
    assert json.loads(manifest.read_bytes())["preamble"] is prepared


@pytest.mark.parametrize("turn", [False, True])
def test_resume_distinguishes_live_and_quarantined_lease_owners(state_daemon, turn):
    from subfleet import folders
    daemon, harness = state_daemon
    source = _finished(daemon, harness, sandbox="workspace-write", task="build")
    folder = daemon.store.get_job(source)["worktree"]
    owner = _finished(daemon, harness)
    key = folders.turn_key(folder, owner, writable=True) if turn else folders.exclusive_key(folder)
    daemon.store.update_job(owner, state="running", kind="turn" if turn else "dispatch")
    daemon.store.update_attempt(f"{owner}/a1", state="running")
    with daemon.store.transaction() as tx:
        tx.execute("INSERT INTO leases(lease_key,holder,acquired_at) VALUES(?,?,?)", (key, owner, utcnow()))

    def repair():
        ask = harness.submit_args(kind="resume", parent_job_id=source)
        with pytest.raises(AdapterError) as caught:
            daemon.dispatch("submit", ask)
        assert caught.value.reason == ("conversation-writer" if turn else "worktree-lease")
        reply = protocol.refuse("no-such-id", caught.value).error
        assert reply.fix == caught.value.fix
        return reply.fix

    assert "wait for the current writer" in repair()
    daemon.store.update_job(owner, state="lost")
    daemon.store.update_attempt(f"{owner}/a1", state="quarantined")
    fix = repair()
    assert "resolve" in fix and "quarantine" in fix and owner in fix and "wait" not in fix


@pytest.mark.parametrize("reason", ["worktree-writer", "path-lease", "conversation-writer"])
def test_resume_writer_conflict_repairs(state_daemon, monkeypatch, reason):
    from subfleet import folders
    daemon, harness = state_daemon
    source = _finished(daemon, harness, sandbox="workspace-write", task="build")
    target = daemon.store.get_job(source)["worktree"]
    if reason == "conversation-writer":
        monkeypatch.setattr(folders, "turn_holds", lambda *a: [("turn", "no-such-turn")])
    else:
        daemon.dispatch("submit", harness.submit_args(sandbox="workspace-write", workdir=target,
                                                      caller_session="no-such-writer", in_place=True))
        if reason == "path-lease":
            monkeypatch.setattr(daemon, "_writable_precheck", lambda *a: frozenset())
    ask = harness.submit_args(kind="resume", parent_job_id=source)
    with pytest.raises(AdapterError) as error:
        daemon.dispatch("submit", ask)
    assert error.value.reason == reason
    reply = protocol.refuse("no-such-id", error.value).error
    assert "current policy permission: workspace-write" in reply.message
    assert reply.fix == error.value.fix == "wait for the current writer to finish, then retry the resume"


def test_resume_launch_lost_mcp_config_offers_a_resume_repair(state_daemon, monkeypatch, adapter):
    from subfleet.adapters.claude_mcp import JOB_CONFIG_NAME

    daemon, harness = state_daemon
    _add_claude_lane(daemon)
    (harness.workdir / ".mcp.json").write_text('{"mcpServers":{"no-such-server":{"command":"no-such-command"}}}')
    source = _finished(daemon, harness, sandbox="workspace-write", pinned_model="opus",
                       mcp_servers=["no-such-server"])
    job = daemon.dispatch("submit", harness.submit_args(kind="resume", parent_job_id=source))["job_id"]
    daemon._admit()
    attempt, = daemon.store.list_attempts(job)
    (daemon.root / "jobs" / job / JOB_CONFIG_NAME).unlink()
    monkeypatch.setattr(daemon, "_adapter", lambda _: adapter)
    monkeypatch.setattr(daemon, "_credential_environment", lambda lane: {"CLAUDE_CONFIG_DIR": lane.home})
    monkeypatch.setattr(daemon, "_guard_override", lambda *a, **kw: None)
    monkeypatch.setattr(daemon, "_spawn_guardian", lambda *a, **kw: pytest.fail("unexpected launch"))
    Daemon._launch(daemon, attempt)
    exit_record = json.loads((daemon.root / "jobs" / job / "a1" / "exit.json").read_bytes())
    repair = exit_record["spawn_error"]
    assert exit_record["rc"] == 7 and "current policy" in repair
    assert "restore" in repair and "MCP" in repair and "fresh dispatch" in repair
    assert "--mcp" not in repair and "-s " not in repair


@pytest.mark.parametrize("outside", ["wrong-root", "escaped-cwd", "escaped-prefix", None])
def test_resume_verifies_the_prior_root_before_reusing_a_subfolder(state_daemon, outside):
    daemon, harness = state_daemon
    root = harness.workdir
    source = {"kind": "resume", "worktree": None, "workdir": str(root)}
    manifest = {"workspace": {"worktree": None, "prefix": "pkg"},
                "job": {"workdir": str(daemon.root if outside == "wrong-root" else root)}}
    attempt = {"attempt_id": "no-such-resume/a1"}
    if outside == "escaped-cwd":
        path = daemon.root / "jobs" / attempt["attempt_id"]
        path.mkdir(parents=True)
        (path / "launch.json").write_text(json.dumps({"cwd": str(daemon.root)}))
    if outside == "escaped-prefix":
        manifest["workspace"]["prefix"] = "pkg/../.."
    assert daemon._source_launch_prefix(source, attempt, manifest) == (None if outside else "pkg")


def test_inherited_mcp_refusal_never_offers_flags_a_resume_cannot_take(state_daemon):
    daemon, harness = state_daemon
    _add_claude_lane(daemon)
    source = _finished(daemon, harness, sandbox="read-only", pinned_model="opus")
    # A legacy record with inherited servers and no write access.
    daemon.store.update_job(source, mcp_servers=json.dumps(["no-such-server"]))
    reply = _submit_on_wire(daemon, harness.submit_args(kind="resume", parent_job_id=source))
    assert not reply.ok and reply.error.code == 7
    assert "current policy" in reply.error.message and "read-only" in reply.error.message
    assert "fresh" in reply.error.fix and "-s " not in reply.error.fix and "--mcp" not in reply.error.fix


def test_resume_cannot_change_mcp_servers_through_the_request(state_daemon):
    daemon, harness = state_daemon
    source = _finished(daemon, harness, sandbox="workspace-write")
    reply = _submit_on_wire(daemon, harness.submit_args(kind="resume", parent_job_id=source,
                                                      mcp_servers=["no-such-server"]))
    assert not reply.ok and reply.error.code == 7
    assert "fresh dispatch" in reply.error.fix and "--mcp" not in reply.error.fix


def test_resume_upgrade_outside_git_explains_policy_and_a_fresh_dispatch(state_daemon):
    daemon, harness = state_daemon
    folder = daemon.root / "no-such-repo"
    folder.mkdir()
    source = _finished(daemon, harness, workdir=str(folder), sandbox="read-only")
    daemon.policy["permissions"] = {"*": FULL_ACCESS}
    reply = _submit_on_wire(daemon, harness.submit_args(kind="resume", parent_job_id=source))
    assert not reply.ok and reply.error.code == 7
    assert FULL_ACCESS in reply.error.message and "repository" in reply.error.message
    assert "fresh" in reply.error.fix and "-s " not in reply.error.fix


RESUME_POLICY_FIX = ('add the task to full_access.tasks in policy.json ("*" allows every job), '
                     'or submit a fresh dispatch under the current policy')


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


def test_public_conversation_bypass_turn_uses_its_message_digest(state_daemon, monkeypatch, tmp_path):
    daemon, _ = state_daemon
    daemon.policy["permissions"] = {"*": FULL_ACCESS}
    service = daemon.conversations
    monkeypatch.setattr(service, "_person", lambda *a: None)
    monkeypatch.setattr("subfleet.salvage.validate_writable_workdir", lambda *a, **kw: None)
    folder = tmp_path / "nonexistent-conversation"
    folder.mkdir()
    opened = service.handle("conversation.create", {
        "request_id": "no-such-conversation-request", "provider": "claude", "workspace": str(folder),
        "settings": {"permission": "bypass", "model": "opus", "effort": "high"}, "confirm_widen": True}, None)
    receipt = service.handle("message.submit", {"conversation_id": opened["conversation"]["conversation_id"],
        "message_id": "00000000-0000-4000-8000-000000000427", "text": "Synthetic turn"}, None)
    service._dispatch()
    message = service.store.message(receipt["message_id"])
    job = daemon.store.get_job(message["job_id"])
    assert job["kind"] == "turn" and job["full_access"]
    assert job["payload_digest"] == message["digest"]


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
