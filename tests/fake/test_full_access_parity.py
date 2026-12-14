"""Public submission under the shipped policy, frozen at 4ea49b943.

Extract with git archive 4ea49b943 subfleet tests pyproject.toml | tar -x -C "$base".
Copy this module to its tests/fake, run it there with pytest, recording each
_observe return keyed by case instead of comparing it, and sort the resulting
JSON by key. The synthetic Git listing feeds the real copy planner and keeper.
No provider, daemon process or network is required.

The old version has no isolated-default marker, session-resolution capability
or full-access default. Those requests live in test_full_access_submit. The
historical rows include even the direct revive and repair text superseded by
the explicit requirements below. A null sandbox denotes no resolution reported.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from subfleet import cli, protocol, uncommitted
from subfleet.adapters.base import AdapterError
from subfleet.contracts import FULL_ACCESS
from subfleet.gate.cli import MANAGED
from subfleet.policy import DEFAULT_POLICY_PATH, load_policy
from subfleet.sessions import handoff, revive
from subfleet.sessions.client import Sessions
from tests.fake.test_full_access_submit import _finished, synthetic_repository  # noqa: F401
from tests.fake.test_state_contract import state_daemon  # noqa: F401

TABLE = Path(__file__).with_name("full_access_parity.json")
SESSION = "00000000-0000-4000-8000-000000000427"
CASES = {
    "taskless": {}, "build": {"task": "build"}, "review": {"task": "review"},
    "unpinned-model": {"task": "build", "pinned_model": None},
    "no-route": {"pinned_model": None},
    "pinned-reader": {"task": "build", "sandbox": "read-only"},
    "pinned-writer": {"sandbox": "workspace-write"},
    "full": {"sandbox": FULL_ACCESS},
    "build-outside": {"task": "build", "tree": "outside"},
    "writer-outside": {"sandbox": "workspace-write", "tree": "outside"},
    "review-dirty": {"task": "review", "tree": "dirty"},
    "review-large": {"task": "review", "tree": "large"},
    "dry-build": {"task": "build", "dry_run": True},
    "dry-review-outside": {"task": "review", "tree": "outside", "dry_run": True},
    "dry-refusal": {"sandbox": FULL_ACCESS, "dry_run": True},
    "isolated": {"isolated_review": True},
    "isolated-review": {"isolated_review": True, "task": "review", "sandbox": "read-only"},
    "isolated-writer": {"isolated_review": True, "sandbox": "workspace-write"},
    "isolated-full": {"isolated_review": True, "sandbox": FULL_ACCESS},
    "isolated-publish": {"isolated_review": True, "push_branch": "no-such-branch"},
    "review-publish": {"task": "review", "push_branch": "no-such-branch"},
    "isolated-mcp": {"isolated_review": True, "mcp_servers": ["no-such-server"]},
    "isolated-shell": {"isolated_review": True, "pinned_model": "opus", "needs_shell": True},
    "reader-mcp": {"mcp_servers": ["no-such-server"]},
    "reader-shell": {"pinned_model": "opus", "needs_shell": True},
    "cli-unpinned-missing-prompt": {"cli_args": []},
    "cli-unpinned-valid-prompt": {"cli_args": ["synthetic"]},
    "cli-isolated-writer": {"cli_args": ["-s", "workspace-write"]},
    "cli-isolated-mcp": {"cli_args": ["-s", "read-only", "--mcp", "no-such-server"]},
    "cli-unpinned-mcp": {"cli_args": ["--mcp", "no-such-server"]},
    "resume-reader": {"source": "read-only", "task": "build"},
    "resume-writer": {"source": "workspace-write"},
    "resume-review": {"source": "workspace-write", "task": "review"},
    "resume-full": {"source": FULL_ACCESS, "task": "build"},
    "resume-isolated": {"source": "read-only", "isolated_review": True},
    "resume-no-source": {"kind": "resume"},
    "revive-client": {"client": "revive"},
    "revive-client-outside": {"client": "revive", "tree": "outside"},
    "revive-client-missing": {"client": "revive", "caller_session": ""},
    "revive-direct": {"kind": "revive"},
    "revive-direct-legacy": {"kind": "revive", "sandbox": "workspace-write",
                             "in_place": True, "no_preamble": True},
    "revive-direct-missing": {"kind": "revive", "caller_session": None},
    **{f"handoff-{task or 'taskless'}-{tree}{'-dry' if dry else ''}":
       {"client": "handoff", "task": task, "tree": tree, "dry_run": dry}
       for task, trees in [(None, ["clean"]), ("build", ["clean", "outside"]),
                           ("review", ["clean", "dirty", "large", "outside"])]
       for tree in trees for dry in [False, True]},
}


# Each mixed-version case reuses its historical row. Keep the original JSON
# and exercise the same request against both capability answers.
MIXED = {f"older-daemon-{case}": case for case, request in CASES.items() if "client" in request}
CASES.update({case: dict(CASES[original], older=True) for case, original in MIXED.items()})


def _observe(daemon, harness, monkeypatch, capsys, *, tree="clean", source=None,
             client=None, cli_args=None, older=False, **options):
    daemon.policy = load_policy(DEFAULT_POLICY_PATH)
    folder = harness.workdir if tree != "outside" else daemon.root
    names = []
    if tree in ("dirty", "large"):
        names.append("no-such-file")
        with (folder / names[0]).open("wb") as file:
            file.truncate(17 * 1024 * 1024 if tree == "large" else 17)
    monkeypatch.setattr(uncommitted, "_git", lambda top, verb, *a, **kw:
                        b"".join(name.encode() + b"\0" for name in names) if verb == "ls-files" else b"")
    monkeypatch.setattr(revive, "recorded_model", lambda _: None)
    monkeypatch.setattr(cli, "_review_caller_family", lambda *a: None)
    monkeypatch.setenv("SUBFLEET_HOME", str(daemon.root))
    for key in MANAGED:
        monkeypatch.delenv(key, raising=False)
    observation = dict(sandbox=None, copied=[], reason=None, exit=0, message=None, fix=None, json_sandbox=None)

    def submit(op, args, **kwargs):
        if op == "capabilities":
            if older:
                return {"capabilities": []}
            return daemon.conversations.handle(op, args, None)
        assert not older, "submitted policy access to an older daemon"
        result = daemon.dispatch(op, {**args, "allow_tmp": True} if op == "submit" else args)
        if op == "submit" and result.get("job_id"):
            job = daemon.store.get_job(result["job_id"])
            observation["sandbox"] = FULL_ACCESS if job["full_access"] else job["sandbox"]
            files = daemon.root / "jobs" / job["job_id"] / uncommitted.DIRECTORY / uncommitted.FILES
            observation["copied"] = sorted(str(p.relative_to(files)) for p in files.rglob("*") if p.is_file())
        return result

    class Local:
        call = call_settled = staticmethod(submit)

    pick = daemon._pick

    def dry_pick(job, **kw):
        observation["sandbox"] = job["sandbox"]
        return pick(job, **kw)

    monkeypatch.setattr(daemon, "_pick", dry_pick)
    if cli_args is not None:
        monkeypatch.setattr(cli, "_prompt_path", lambda *a: pytest.fail("prepared prompt before refusal"))
        monkeypatch.setattr(cli, "_client", lambda *a: pytest.fail("contacted daemon before refusal"))
        args = cli.build_parser().parse_args(["run", "-I", "-D", str(folder), "-C", str(folder),
                                              "-m", "astra", "--allow-tmp", *cli_args])
        observation["exit"] = args.handler(args)
        message, _, fix = capsys.readouterr().err.strip().partition("\n  fix: ")
        return {**observation, "message": message, "fix": fix or None}

    session = options.pop("caller_session", SESSION)
    if options.get("isolated_review"):
        options["review_root"] = str(folder)
    task = options.get("task")
    if task:
        options["tier"] = "standard"
    if source:
        if source == FULL_ACCESS:
            daemon.policy["full_access"] = {"tasks": ["*"]}
        parent = _finished(daemon, harness, sandbox=source, **options)
        daemon.policy.pop("full_access", None)
        options = dict(kind="resume", parent_job_id=parent)
    request = harness.submit_args(**{"sandbox": "policy", "workdir": str(folder),
                                     "caller_session": session, **options})
    sessions = Sessions(Local())
    try:
        if client == "handoff":
            path = Path(request["prompt_path"])
            brief = handoff.Brief("synthetic", "synthetic", SESSION, str(path), str(folder), str(folder))
            monkeypatch.setattr(handoff, "resolve_source", lambda *a, **kw: (SESSION, path))
            monkeypatch.setattr(handoff.registry, "is_lane_run", lambda *a, **kw: False)
            monkeypatch.setattr(handoff, "resolve_workdir", lambda *a: (folder, str(folder)))
            monkeypatch.setattr(handoff, "build_brief", lambda *a: brief)
            result = handoff.handoff(sessions, daemon.policy, session_id=SESSION, last=False,
                stage_prompt=lambda _: path, model="astra", **options).to_dict()
            if options["dry_run"]:
                observation["sandbox"] = result["sandbox"]
        elif client == "revive":
            args = revive.submit_args(revive.Candidate(session, cwd=str(folder)), model="astra",
                request_id=request["request_id"], prompt_path=request["prompt_path"])
            result = sessions.submit(args)
        else:
            result = submit("submit", request)
        observation["json_sandbox"] = json.loads(json.dumps(result)).get("sandbox")
    except (AdapterError, protocol.ProtocolError) as exc:
        error = protocol.refuse("no-such-request", exc).error
        observation.update(reason=exc.reason, exit=error.code, message=error.message, fix=error.fix)
    return observation


@pytest.mark.parametrize("case", CASES)
def test_shipped_policy(state_daemon, monkeypatch, capsys, case):
    actual = _observe(*state_daemon, monkeypatch, capsys, **CASES[case])
    expected = json.loads(TABLE.read_text())[MIXED.get(case, case)]
    # Keep the original observations intact. The native identity requirement,
    # automatic writer fallback and actionable repairs explicitly supersede them.
    if case in MIXED:
        expected.update(sandbox=None, copied=[], json_sandbox=None, exit=7,
                        reason="daemon-predates-policy-sandbox", message="the daemon predates policy access defaults",
                        fix="finish the install (restart the daemon), or pass -s explicitly")
    elif case in ("revive-client-missing", "revive-direct-missing"):
        expected.update(sandbox=None, json_sandbox=None, exit=7, reason="revive-no-session",
                        message="revive requires a native session", fix="name the session to revive")
    elif case == "revive-direct":
        expected.update(sandbox="workspace-write", json_sandbox="workspace-write")
    elif case == "isolated-shell":
        expected.update(fix="pin a shell-capable provider or drop the shell requirement")
    elif case == "resume-full":
        expected["message"] += " (current policy permission: workspace-write)"
        expected["fix"] = ('add the task to full_access.tasks in policy.json ("*" allows every job), '
                           'or submit a fresh dispatch under the current policy')
    assert actual == expected
