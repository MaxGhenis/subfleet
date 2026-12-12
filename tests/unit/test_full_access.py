"""C-12.12, D-FULL-ACCESS1: a per-job opt-in to Codex's `danger-full-access`.

Max, 2026-11-30: "why doesnt codex have full access, can you start a session to
give it". d260 (2026-09-24) gave writable Codex jobs the network instead of
making full access the default; this keeps that default and adds full access as
an opt-in a caller asks for (`run -s danger-full-access`) and the policy allows
per task (`full_access.tasks`, none by default).
"""

from __future__ import annotations

import dataclasses
import json
import sqlite3
from pathlib import Path

import pytest

from subfleet import cli, protocol
from subfleet.adapters.base import AdapterError
from subfleet.adapters.codex import CodexAdapter
from subfleet.contracts import FULL_ACCESS, JobSpec, Sandbox
from subfleet.policy import DEFAULT_POLICY_PATH, PolicyError, full_access_permitted, load_policy
from subfleet.store import FULL_ACCESS_MIGRATION, SCHEMA_VERSION, Store
from tests.conftest import make_job
from tests.fake.test_state_contract import state_daemon  # noqa: F401  (fixture)
from tests.unit.test_codex_adapter import GUARD_OVERRIDE, MODEL, _job, _lane
from tests.unit.test_policy import policy_data, write_policy  # noqa: F401  (fixture)
from tests.unit.test_store_migration_2 import _migration_adding, _schema_before_migration


def _overrides(launch) -> list[str]:
    return [launch.argv[i + 1] for i, value in enumerate(launch.argv) if value == "-c"]


def _codex(tmp_path: Path, job: JobSpec, guard: str | None = GUARD_OVERRIDE):
    tmp_path.mkdir(parents=True, exist_ok=True)
    (tmp_path / "prompt").write_bytes(b"Caller prompt.\n")
    return CodexAdapter(codex_bin="/test/bin/codex").build_launch(
        job, "job/a1", tmp_path / "a1", _lane(tmp_path / "home"), {"CODEX_HOME": str(tmp_path / "home")},
        MODEL, None, tmp_path / "prompt", guard)


def _writer(tmp_path: Path, **changes) -> JobSpec:
    return dataclasses.replace(_job(tmp_path, tmp_path / "prompt", Sandbox.WORKSPACE_WRITE), **changes)


# --- the request spelling ----------------------------------------------------


def test_full_access_is_a_request_spelling_never_a_stored_sandbox():
    """An older daemon builds `Sandbox(args.sandbox)` and so refuses the spelling,
    rather than running the job with less access than it asked for."""
    assert FULL_ACCESS == "danger-full-access"
    assert FULL_ACCESS not in {item.value for item in Sandbox}
    with pytest.raises(ValueError):
        Sandbox(FULL_ACCESS)


def test_run_and_batch_entries_take_danger_full_access():
    assert FULL_ACCESS in cli.SANDBOX_CHOICES
    assert cli.BATCH_CHOICES["sandbox"] == cli.SANDBOX_CHOICES
    parser = cli.build_parser()
    args = parser.parse_args(["run", "--task", "build", "--tier", "standard", "-s", FULL_ACCESS, "-p", "x.md"])
    assert args.s == FULL_ACCESS


def test_run_sends_the_spelling_as_the_sandbox(tmp_path, monkeypatch):
    """The client says what the caller asked; the daemon decides (C-12.12)."""
    (tmp_path / "prompt.md").write_text("Record it.\n")
    monkeypatch.setenv("SUBFLEET_HOME", str(tmp_path / "state"))
    args = cli.build_parser().parse_args(["run", "--task", "build", "--tier", "standard", "-s", FULL_ACCESS,
                                          "-C", str(tmp_path), "-p", str(tmp_path / "prompt.md")])
    submit, error = cli._prepare_submit(args)
    assert error is None and submit.sandbox == FULL_ACCESS


@pytest.mark.parametrize("sandbox", ["workspace-write", FULL_ACCESS, None], ids=["ordinary", "full", "legacy"])
@pytest.mark.parametrize("worktree_state", ["existing", "missing", "unreported"])
@pytest.mark.parametrize("json_output", [False, True], ids=["text", "json"])
def test_submit_response_reports_access_and_worktree(tmp_path, capsys, sandbox, worktree_state, json_output):
    job_id = "no-such-job-access-description"
    request_id = "no-such-request-access-description"
    worktree = tmp_path / "no-such-job-worktree"
    result = {"job_id": job_id, "state": "queued"}
    if sandbox is not None:
        result["sandbox"] = sandbox
    if worktree_state != "unreported":
        result["worktree"] = str(worktree)
    if worktree_state == "existing":
        worktree.mkdir()
    argv = ["run", "-d", "synthetic prompt"]
    if json_output:
        argv.append("--json")
    args = cli.build_parser().parse_args(argv)
    submit = protocol.SubmitArgs(request_id, "dispatch", str(tmp_path), str(tmp_path / "no-such-prompt"),
                                 sandbox or protocol.POLICY_SANDBOX)

    assert cli._report_run_submission(args, submit, result, job_id, tmp_path, minted=True) is False
    captured = capsys.readouterr()
    if json_output:
        assert json.loads(captured.out) == {
            "job_id": job_id, "run_id": job_id, "request_id": request_id,
            "created": True, "outcome": "created", "requeried": False,
            "state": "queued", "model": None, "lane": None,
            "detached": True, "wait_inline": False, "reason": "-d",
            "out": str(tmp_path / "jobs" / job_id / "a1" / "deliverable.md"),
            "log": str(tmp_path / "jobs" / job_id / "a1" / "lane.log"),
            "sandbox": sandbox, "worktree": result.get("worktree"),
        }
        assert captured.err == ""
        return

    assert captured.out == f"{job_id}\n"
    access_lines = [line for line in captured.err.splitlines() if line.startswith("  sandbox:")]
    if sandbox == FULL_ACCESS:
        assert len(access_lines) == 1 and access_lines[0].startswith(f"  sandbox: {FULL_ACCESS} ")
        assert "write anywhere the OS user can" in access_lines[0]
        assert "network and local sockets" in access_lines[0]
    elif sandbox == "workspace-write":
        assert len(access_lines) == 1 and access_lines[0].startswith("  sandbox: workspace-write ")
        assert "within the workspace and permitted writable roots" in access_lines[0]
    else:
        assert access_lines == []
    assert captured.err.count(str(worktree)) == int(worktree_state != "unreported")
    if worktree_state != "unreported":
        location = "starts in" if sandbox == FULL_ACCESS else "writes in"
        assert f"  {location} {worktree} (a copy of this repository's HEAD" in captured.err


@pytest.mark.parametrize("resume", [False, True], ids=["dispatch", "resume"])
def test_full_access_policy_refusal_explains_the_available_repair(resume):
    error = protocol.ProtocolError("private diagnostic", code=7, reason="full-access-policy",
                                   details={"task": "no-such-task", "full_access_resume": resume})
    reply = json.loads(protocol.encode(protocol.refuse("no-such-request", error)))
    repair = "submit the work as a new dispatch with -s workspace-write" if resume else "pass -s workspace-write"
    assert reply["error"] == {
        "code": 7, "reason": "full-access-policy", "message": "the policy does not allow full access for no-such-task jobs",
        "fix": f'add the task to full_access.tasks in policy.json ("*" allows every job), or {repair}',
    }


def test_an_isolated_review_with_full_access_is_refused_by_the_client(tmp_path, capsys):
    (tmp_path / "prompt.md").write_text("Review it.\n")
    args = cli.build_parser().parse_args(["run", "-I", "-D", str(tmp_path), "-m", "astra", "-s", FULL_ACCESS,
                                          "-C", str(tmp_path), "-p", str(tmp_path / "prompt.md")])
    _, error = cli._validate_run(args)
    assert error == 7 and "requires -s read-only" in capsys.readouterr().err


# --- policy ------------------------------------------------------------------


def test_the_shipped_policy_allows_full_access_for_no_task():
    policy = load_policy(DEFAULT_POLICY_PATH)
    assert "full_access" not in policy
    for task in (None, *policy["chains"]):
        assert full_access_permitted(policy, task) is False


@pytest.mark.parametrize("tasks,task,expected", [
    ([], "build", False),
    (["build"], "build", True),
    (["build"], "research", False),
    (["build"], None, False),
    (["*"], "research", True),
    (["*"], None, True),
])
def test_only_the_tasks_the_policy_names_may_ask(tmp_path, policy_data, tasks, task, expected):
    policy_data["full_access"] = {"tasks": tasks}
    assert full_access_permitted(load_policy(write_policy(tmp_path, policy_data)), task) is expected


@pytest.mark.parametrize("value,key", [
    ([], "full_access"),
    ({"tasks": "build"}, "full_access.tasks"),
    ({"tasks": ["nonesuch"]}, r"full_access.tasks\[0\]"),
    ({"tasks": [3]}, r"full_access.tasks\[0\]"),
    ({"tasks": ["build", "build"]}, r"full_access.tasks\[1\]"),
    ({"tasks": [], "network": True}, "full_access.network"),
])
def test_a_malformed_full_access_section_names_its_key(tmp_path, policy_data, value, key):
    policy_data["full_access"] = value
    with pytest.raises(PolicyError, match=key):
        load_policy(write_policy(tmp_path, policy_data))


# --- the Codex launch --------------------------------------------------------


@pytest.mark.parametrize("network", [True, False])
def test_a_full_access_launch_drops_the_sandbox_and_keeps_the_guard(tmp_path, network):
    launch = _codex(tmp_path, _writer(tmp_path, full_access=True, network=network))
    assert launch.argv[launch.argv.index("--sandbox") + 1] == FULL_ACCESS
    assert launch.argv.count("--sandbox") == 1
    overrides = _overrides(launch)
    assert GUARD_OVERRIDE in overrides
    # The network is always open without a sandbox, so C-23.6 always applies; the
    # workspace-write network switch would name a sandbox that is not in force.
    assert "features.unified_exec=false" in overrides
    assert "sandbox_workspace_write.network_access=true" not in overrides
    assert launch.notes["full_access"] is True
    assert launch.notes["capability"] == "writable" and launch.notes["sandbox"] == "workspace-write"


def test_a_full_access_launch_still_requires_the_guard(tmp_path):
    with pytest.raises(AdapterError) as error:
        _codex(tmp_path, _writer(tmp_path, full_access=True), guard=None)
    assert error.value.reason == "codex-guard-required"


@pytest.mark.parametrize("network", [True, False])
def test_a_plain_writer_launches_exactly_as_before(tmp_path, network):
    """The default is unchanged: the same argv, byte for byte, as a job from before
    the field, and no `full_access` note."""
    before = _codex(tmp_path / "before", _writer(tmp_path / "before", network=network))
    plain = _codex(tmp_path / "plain", _writer(tmp_path / "plain", network=network, full_access=False))
    rebased = lambda launch, root: tuple(value.replace(str(root), "<root>") for value in launch.argv)
    assert rebased(plain, tmp_path / "plain") == rebased(before, tmp_path / "before")
    assert plain.argv[plain.argv.index("--sandbox") + 1] == "workspace-write"
    assert FULL_ACCESS not in plain.argv
    assert ("sandbox_workspace_write.network_access=true" in _overrides(plain)) is network
    assert ("features.unified_exec=false" in _overrides(plain)) is network
    assert "full_access" not in plain.notes


@pytest.mark.parametrize("changes", [
    {"sandbox": Sandbox.READ_ONLY},
    {"task": "review"},
    {"kind": "gate-review"},
    {"isolated_review": True},
], ids=["read-only", "review", "gate-round", "isolated"])
def test_a_launch_never_widens_a_job_submit_would_refuse(tmp_path, changes):
    with pytest.raises(AdapterError) as error:
        _codex(tmp_path, _writer(tmp_path, full_access=True, **changes))
    assert error.value.reason == "codex-full-access-refused"


def test_a_full_access_resume_launch_keeps_full_access(tmp_path):
    (tmp_path / "prompt").write_bytes(b"Continue.\n")
    launch = CodexAdapter().resume_launch(
        _writer(tmp_path, full_access=True), "job/a2", tmp_path / "a2", _lane(tmp_path / "home"),
        {"CODEX_HOME": str(tmp_path / "home")}, "01991c18-2680-7000-8000-000000000001", tmp_path / "prompt",
        GUARD_OVERRIDE)
    assert launch.argv[launch.argv.index("--sandbox") + 1] == FULL_ACCESS
    assert "resume" in launch.argv and GUARD_OVERRIDE in launch.argv


def test_a_full_access_job_has_a_read_only_capacity_probe(state_daemon, monkeypatch):
    """C-11.4: the probe measures the requested model, not the job's access."""
    service, harness = state_daemon
    service.policy["full_access"] = {"tasks": ["build"]}
    _add_job(service.store, full_access=True)
    job = service.store.get_job("job")
    assert service._spec(job).full_access is True
    directory = harness.root / "probe"
    directory.mkdir()
    lane = _lane(harness.root / "home")
    record = {"directory": str(directory), "tmpdir": {"path": str(directory)}}
    monkeypatch.setattr(service, "_probe_record", lambda holder: record)
    monkeypatch.setattr(service, "_reusable_tmpdir", lambda tmpdir: True)
    monkeypatch.setattr(service, "_adapter", lambda provider: CodexAdapter(codex_bin="/test/bin/codex"))
    monkeypatch.setattr(service, "_guard_override", lambda *args, **kwargs: GUARD_OVERRIDE)

    class LaunchBuilt(Exception):
        pass

    def capture(lane, launch):
        # The actual probe spec has passed through CodexAdapter.build_launch;
        # stop here, before constructing or spawning any guardian.
        assert launch.argv[launch.argv.index("--sandbox") + 1] == "read-only"
        assert FULL_ACCESS not in launch.argv
        assert "full_access" not in launch.notes
        raise LaunchBuilt

    monkeypatch.setattr(service, "_launch_environment", capture)
    with pytest.raises(LaunchBuilt):
        service._execute_probe(job, lane, {"id": MODEL}, "probe:job")


def test_a_claude_launch_is_the_same_with_or_without_full_access(adapter, tmp_path):
    """A writable Claude launch (`--dangerously-skip-permissions`) has no OS sandbox
    to drop, so full access changes nothing there (C-12.12)."""
    (tmp_path / "work").mkdir()
    prompt = tmp_path / "prompt.md"
    prompt.write_text("Do the thing.\n")

    def argv(job, attempt):
        return adapter.build_launch(job, f"job-1/{attempt}", tmp_path / attempt, _claude_lane(),
                                    {"CLAUDE_CODE_OAUTH_TOKEN": "sk-ant-oat01-REDACTED"},
                                    "claude-opus-5", None, prompt, None).argv
    job = make_job(str(tmp_path / "work"), str(prompt), sandbox=Sandbox.WORKSPACE_WRITE)
    plain = argv(job, "a1")
    widened = argv(dataclasses.replace(job, full_access=True), "a2")
    assert [value.replace("/a2", "/a1") for value in widened] == list(plain)


def _claude_lane():
    from tests.conftest import make_lane
    return make_lane()


# --- the store ---------------------------------------------------------------


def test_full_access_is_slot_14_and_an_older_job_asked_for_none(tmp_path):
    # Slot 14: #330 merged first and took slot 13.
    assert _migration_adding("full_access") == FULL_ACCESS_MIGRATION == SCHEMA_VERSION == 14
    path = tmp_path / "old.sqlite3"
    with sqlite3.connect(path) as conn:
        _schema_before_migration(conn, FULL_ACCESS_MIGRATION)
        conn.execute("INSERT INTO schema_version VALUES (13,'before')")
        conn.execute("INSERT INTO jobs(job_id,request_id,payload_digest,kind,state,workdir,prompt_path,sandbox,"
                     "created_at) VALUES ('old','old','digest','dispatch','succeeded','/w','/p','workspace-write',"
                     "'before')")
    with Store(path, read_only=True) as old:
        # A read-only handle on a schema-13 store it may not migrate.
        assert old.get_job("old")["full_access"] is False
    with Store(path) as store:
        assert store.one("SELECT MAX(version) AS v FROM schema_version")["v"] == 14
        assert store.one("SELECT full_access FROM jobs WHERE job_id='old'") == {"full_access": 0}
        assert store.get_job("old")["full_access"] is False
        with pytest.raises(sqlite3.IntegrityError):
            store.update_job("old", full_access=2)


def test_fresh_and_migrated_stores_declare_full_access_alike(tmp_path):
    path = tmp_path / "old.sqlite3"
    with sqlite3.connect(path) as conn:
        _schema_before_migration(conn, FULL_ACCESS_MIGRATION)
        conn.execute("INSERT INTO schema_version VALUES (12,'before')")

    def column(store):
        return next((row["type"], row["notnull"], row["dflt_value"])
                    for row in store.query("PRAGMA table_info(jobs)") if row["name"] == "full_access")
    with Store(path) as migrated, Store(tmp_path / "fresh.sqlite3") as fresh:
        assert column(migrated) == column(fresh) == ("INTEGER", 1, "0")


def _add_job(store, *, full_access):
    store.add_job(job_id="job", request_id="request", payload_digest="digest",
                  kind="dispatch", task="build", workdir="/w", prompt_path="/p",
                  sandbox="workspace-write", full_access=full_access)


def _job_for_cli(root, daemon, request, *, online, full_access):
    if online:
        service, _ = request.getfixturevalue("state_daemon")
        _add_job(service.store, full_access=full_access)
        # Use the real daemon's view, on the short-path test socket the other
        # CLI tests use. Only its serving thread is fake, not the job record.
        def dispatch(req):
            return service.dispatch(req.op, req.args)
        daemon({"show": dispatch, "list": dispatch, "daemon.status": dispatch,
                "capabilities": lambda _: {"capabilities": ["jobs.kind.v1"]}})
    elif full_access:
        with Store(root / "state.sqlite3") as store:
            _add_job(store, full_access=True)
    else:
        # An offline CLI can't migrate this store, so even the column is absent.
        with sqlite3.connect(root / "state.sqlite3") as conn:
            _schema_before_migration(conn, FULL_ACCESS_MIGRATION)
            conn.execute("INSERT INTO schema_version VALUES (?,'before')", (FULL_ACCESS_MIGRATION - 1,))
            conn.execute("INSERT INTO jobs(job_id,request_id,payload_digest,kind,state,workdir,prompt_path,sandbox,"
                         "created_at) VALUES ('job','request','digest','dispatch','queued','/w','/p','workspace-write',"
                         "'before')")


@pytest.mark.parametrize("online", [True, False], ids=["online", "offline"])
@pytest.mark.parametrize("json_output", [False, True], ids=["bare", "json"])
def test_runs_show_names_full_access(root, daemon, request, capsys, online, json_output):
    _job_for_cli(root, daemon, request, online=online, full_access=True)
    assert cli.main(["runs", "show", "job", *(["--json"] if json_output else [])]) == 0
    output = capsys.readouterr().out
    if not json_output:
        output, separator, _ = output.partition("\n--- out.md ---")
        assert separator
    payload = json.loads(output)
    row = payload.get("job", payload)
    assert row["sandbox"] == FULL_ACCESS
    assert "full_access" not in row


@pytest.mark.parametrize("online", [True, False], ids=["online", "offline-before-full-access"])
def test_runs_show_keeps_plain_job_output(root, daemon, request, capsys, online):
    _job_for_cli(root, daemon, request, online=online, full_access=False)
    assert cli.main(["runs", "show", "job", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    row = payload.get("job", payload)
    assert row["sandbox"] == "workspace-write"
    assert "full_access" not in row
    if not online:
        with Store(root / "state.sqlite3", read_only=True) as store:
            assert store.one("SELECT MAX(version) AS v FROM schema_version")["v"] == FULL_ACCESS_MIGRATION - 1


@pytest.mark.parametrize("online", [True, False], ids=["online", "offline"])
@pytest.mark.parametrize("full_access", [True, False], ids=["full-access", "plain"])
def test_runs_lists_the_requested_sandbox(root, daemon, request, capsys, online, full_access):
    _job_for_cli(root, daemon, request, online=online, full_access=full_access)
    assert cli.main(["runs", "--json"]) == 0
    row = json.loads(capsys.readouterr().out)
    assert row["sandbox"] == (FULL_ACCESS if full_access else "workspace-write")
    assert "full_access" not in row


@pytest.mark.parametrize("online", [True, False], ids=["online", "offline"])
def test_status_json_lists_the_requested_sandbox(root, daemon, request, capsys, online):
    _job_for_cli(root, daemon, request, online=online, full_access=True)
    assert cli.main(["status", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    row, = payload.get("jobs", payload.get("running"))
    assert row["sandbox"] == FULL_ACCESS
    assert "full_access" not in row


def test_wait_answer_lists_the_requested_sandbox(state_daemon):
    service, _ = state_daemon
    _add_job(service.store, full_access=True)
    service.store.update_job("job", state="succeeded")
    row, = service._wait_answer(["job"])["jobs"]
    assert row["sandbox"] == FULL_ACCESS
    assert "full_access" not in row
