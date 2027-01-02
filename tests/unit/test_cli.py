"""The CLI against a fake daemon: verbs, aliases, exit codes, JSON, the hint.

Every test names the clause it proves (C-20.5).
"""

from __future__ import annotations

import json
import io
import os
import socket
import sys
from types import SimpleNamespace
import threading
import time
from pathlib import Path

import pytest

from subfleet import cli, protocol
from subfleet.contracts import Exit

JOB = "20260905-120000-demo"


def submit_ok(request: protocol.Request) -> dict:
    return {"job_id": JOB, "request_id": request.args.get("request_id"),
            "created": True, "state": "queued"}


def review_capabilities(request: protocol.Request) -> dict:
    return {"capabilities": [protocol.REVIEW_SUBJECT_CAPABILITY, protocol.REVIEW_FAMILY_CAPABILITY]}


def terminal(state: str = "succeeded", **extra) -> dict:
    return {"jobs": {JOB: {"job_id": JOB, "state": state, **extra}}}


def run_cli(argv: list[str]) -> int:
    return cli.main(argv)


# --- JSON refusals (C-17.4) --------------------------------------------------

@pytest.mark.parametrize("error", [ValueError("nonexistent result"), OSError("nonexistent path"),
                                   BrokenPipeError("nonexistent peer")])
def test_unexpected_json_error_is_one_object_and_resets_the_mode(error, capsys):
    def unexpected(args):
        raise error

    args = cli.build_parser().parse_args(["why", "nonexistent-job", "--json"])
    assert cli.invoke(args, unexpected) == 1
    captured = capsys.readouterr()
    assert json.loads(captured.out) == {
        "ok": False, "code": 1, "message": f"{type(error).__name__}: {error}", "fix": None}
    assert "Traceback (most recent call last)" in captured.err
    cli.fail(1, "nonexistent")
    assert capsys.readouterr().out == ""


@pytest.mark.parametrize("verb, op, code, message, fix", [
    (["run", "--dry-run", "-s", "read-only", "-p", __file__, "-m", " mock-orbit"], "submit", 7,
     "unknown pinned model", "pin a model from the live policy"),
    (["why", "--task", "build", "--tier", "hard", "-m", " mock-orbit"], "why", 2,
     "operation: request was refused", None),
    (["why", "--task", "build", "--tier", "hard", "-m", " mock-orbit"], "why", 0,
     "operation: request was refused", None),
    (["wait", "nonexistent-job"], "wait", 2, "unknown job nonexistent-job", None),
    (["lanes", "list"], "lanes", 7, "nonexistent roster", "check the roster"),
    (["sessions", "list"], "sessions", 7, "nonexistent session", "check the session"),
])
@pytest.mark.parametrize("json_flag", [[], ["--json"]])
def test_handlers_read_old_daemon_refusals(daemon, capsys, verb, op, code, message, fix, json_flag):
    """C-17.3/4. Exercise transport and handlers, including the old pin and why wire forms."""
    server = daemon({op: lambda req: protocol.fail(req.id, code, message, fix)})
    assert run_cli([*verb, *json_flag]) == (code or 1)
    assert server.ops() == [op]
    captured = capsys.readouterr()
    expected = message if code else f"{message} (daemon reported code 0)"
    if json_flag:
        assert json.loads(captured.out) == {"ok": False, "code": code or 1, "message": expected, "fix": fix}
    else:
        assert captured.out == ""
    assert expected in captured.err
    if fix:
        assert f"  fix: {fix}" in captured.err.splitlines()


@pytest.mark.parametrize("pin, expected", [("sol", "astra"), ("", ""), (" mock-orbit", " mock-orbit")])
def test_run_and_why_send_the_same_exact_pin(daemon, capsys, pin, expected):
    def refused(req):
        return protocol.fail(req.id, 7, f"unknown pinned model {req.args['pinned_model']!r}",
                             "pin a model from the live policy")

    server = daemon({"submit": refused, "why": refused})
    for argv, op in [(["run", "--dry-run", "-p", __file__, "-s", "read-only"], "submit"),
                     (["run", "-t", "fable", "--dry-run", "-p", __file__, "-s", "read-only"], "submit"),
                     (["why", "--task", "build", "--tier", "hard"], "why")]:
        assert run_cli([*argv, "-m", pin, "--json"]) == 7
        assert server.args(op)["pinned_model"] == expected
        captured = capsys.readouterr()
        assert json.loads(captured.out)["message"] == f"unknown pinned model {expected!r}"
        assert ("retired" in captured.err) == (pin == "sol")


@pytest.mark.parametrize("action", ["enroll", "release"])
@pytest.mark.parametrize("json_flag", [[], ["--json"]])
def test_roster_only_is_no_lane_acknowledgement(action, json_flag, capsys):
    # Exercise response handling alone. No lane operation is issued.
    args = cli.build_parser().parse_args(["lanes", action, "nonexistent-lane", *json_flag])
    assert cli.invoke(args, lambda ns: cli._lanes_result(ns, {"lanes": []})) == 69
    captured = capsys.readouterr()
    message = f"the daemon did not {action} the lane; it is older than this CLI"
    if json_flag:
        assert json.loads(captured.out) == {
            "ok": False, "code": 69, "message": message, "fix": cli.RESTART_DAEMON}
    else:
        assert captured.out == ""
    assert f"  fix: {cli.RESTART_DAEMON}" in captured.err.splitlines()


@pytest.mark.parametrize("timeout", ["nan", "inf", "-inf"])
@pytest.mark.parametrize("verb", ["wait", "kill"])
def test_nonfinite_timeout_is_invalid_before_dispatch(verb, timeout, capsys):
    with pytest.raises(SystemExit) as error:
        cli.build_parser().parse_args([verb, "nonexistent-job", f"--timeout={timeout}", "--json"])
    captured = capsys.readouterr()
    assert error.value.code == 2 and "--timeout must be finite" in captured.err
    assert json.loads(captured.out) == {"ok": False, "code": 2, "message": "subfleet: invalid arguments",
                                      "fix": "see subfleet --help"}


def test_best_effort_notice_error_preserves_the_wait_result(monkeypatch, tmp_path, capsys):
    job = {"job_id": "nonexistent-job", "state": "failed", "rc": 5,
           "notices": [{"notice_id": 123, "state": "pending", "session_id": "nonexistent-session"}]}
    calls = []

    def reply(self, op, *args, **kwargs):
        calls.append(op)
        if op == "wait":
            return {"jobs": [job]}
        raise OSError("nonexistent socket")

    monkeypatch.setenv("SUBFLEET_HOME", str(tmp_path))
    monkeypatch.setenv("SUBFLEET_SESSION_ID", "nonexistent-session")
    monkeypatch.setattr(cli.Client, "call", reply)
    assert run_cli(["wait", "nonexistent-job", "--json"]) == 5
    assert calls == ["wait", "notice.mark"]
    assert json.loads(capsys.readouterr().out) == job


@pytest.mark.parametrize("error", [cli.DaemonError(7, "poll refused", "check the job"),
                                   RuntimeError("poll failed")])
def test_attached_run_distinguishes_wait_failure_after_acceptance(tmp_path, monkeypatch, error, capsys):
    args = cli.build_parser().parse_args(["run", "--attach", "--json"])
    submit = protocol.SubmitArgs("nonexistent-request", "dispatch", str(tmp_path), "nonexistent", "read-only")
    accepted = {"job_id": "nonexistent-job", "state": "queued", "created": True}

    def poll(self, op, *args, **kwargs):
        assert op == "wait"
        raise error

    monkeypatch.setenv("SUBFLEET_HOME", str(tmp_path))
    monkeypatch.setattr(cli.Client, "call", poll)
    code = cli.invoke(args, lambda ns: cli._run_result(ns, submit, accepted, tmp_path, minted=True))
    ack, refused = map(json.loads, capsys.readouterr().out.splitlines())
    assert ack["created"] and ack["wait_inline"] and ack["job_id"] == accepted["job_id"]
    assert ack["request_id"] == submit.request_id
    assert code == getattr(error, "code", 1)
    assert refused == {"ok": False, "stage": "wait", "code": code, "job_id": ack["job_id"],
                       "request_id": ack["request_id"], "fix": getattr(error, "fix", None),
                       "message": str(error) if code == 7 else "RuntimeError: poll failed"}


def test_json_refusal_local_and_parser_errors(capsys):
    assert run_cli(["why", "--task", "build", "--json"]) == 2
    assert json.loads(capsys.readouterr().out) == {
        "ok": False, "code": 2, "message": "why: --tier is required with --task", "fix": None}
    parser = cli.build_parser()
    with pytest.raises(SystemExit) as error:
        parser.parse_args(["why", "--json", "--tier", "nonexistent-tier"])
    assert error.value.code == 2
    parsed = json.loads(capsys.readouterr().out)
    assert parsed["ok"] is False and parsed["code"] == 2 and parsed["message"] and parsed["fix"]
    assert not cli.json_requested(["why", "--", "--json"])


def test_legacy_option_cannot_swallow_json_or_another_flag(capsys):
    from subfleet import compat
    assert compat.dispatch(["wait", "--interval", "--json", "nonexistent-job"], env={}) == 2
    assert json.loads(capsys.readouterr().out) == {
        "ok": False, "code": 2, "message": "subfleet wait: --interval requires a value", "fix": None}
    for rest in ([], ["--mine"], ["-h"]):
        kept, _, errors = compat.scan_flags(["wait", "--interval", *rest])
        assert kept == ["wait", *rest] and errors == ["subfleet wait: --interval requires a value"]
    assert compat.scan_flags(["wait", "--interval=", "--json"])[2]
    assert not compat.scan_flags(["wait", "--interval", "-1", "--json"])[2]


def test_module_entry_uses_the_canonical_json_context(monkeypatch, capsys, tmp_path):
    import hashlib
    import runpy
    import sys
    import warnings

    # A local check in another module calls the canonical cli.fail.
    path = tmp_path / "only"
    path.write_bytes(b"")
    only = f"{path}@{hashlib.sha256(b'').hexdigest()}"
    monkeypatch.setattr(sys, "argv", ["subfleet.cli", "retention", "offload", "--dry-run",
                                     "--only", only, "--to", "nonexistent-volume", "--limit", "0", "--json"])
    with warnings.catch_warnings(), pytest.raises(SystemExit) as done:
        warnings.filterwarnings("ignore", message=".*subfleet.cli.*found in sys.modules.*")
        runpy.run_module("subfleet.cli", run_name="__main__")
    assert done.value.code == 2
    assert json.loads(capsys.readouterr().out) == {
        "ok": False, "code": 2, "message": "retention offload: --limit must be at least 1", "fix": None}


@pytest.mark.parametrize("status", ["stopping", "recovering"])
def test_maintenance_error_keeps_the_timer_and_repair(daemon, capsys, status):
    from subfleet.timers import Timers
    timer = object.__new__(Timers)
    timer._lock, timer.started, timer.cancel = threading.Lock(), False, threading.Event()
    if status == "stopping":
        timer.cancel.set()
    current = timer.request("probe")
    assert current["ok"] is False and current["code"] == 1 and current["message"] and current["fix"]
    assert current["status"] == status and current["timer"] == "probe"
    older = {"status": status, "timer": "probe", "detail": "unavailable", "fix": "try later"}
    daemon({"operations": lambda request: older})
    assert run_cli(["watch", "--dry-run", "--json"]) == 1
    assert json.loads(capsys.readouterr().out) == {**older, "ok": False, "code": 1, "message": "unavailable"}


def test_gate_invalid_id_and_recovery_errors_keep_the_gate_status(tmp_path, monkeypatch, capsys):
    from subfleet.gate import cli as gate_cli, service
    monkeypatch.setenv("SUBFLEET_HOME", str(tmp_path))
    assert run_cli(["gate", "continue", "!", "--dry-run", "--json"]) == 2
    assert json.loads(capsys.readouterr().out) == {
        "ok": False, "code": 2, "message": "invalid gate id", "fix": None}
    daemon = SimpleNamespace(root=tmp_path, store=None)
    response = service._dispatch(daemon, "gate.poll", {"gate_id": "!"})
    assert response == {"ok": False, "code": 2, "status": "error", "message": "invalid gate id", "fix": None}
    daemon._recovery_complete = threading.Event()
    recovery = service._dispatch(daemon, "gate.poll", {"gate_id": "nonexistent-gate"})
    assert recovery["ok"] is False and recovery["code"] == 1 and recovery["message"] and recovery["fix"]
    for older in ({"code": 2, "status": "error", "message": "invalid gate id"},
                  {"code": 3, "status": "changes_requested", "gate_id": "nonexistent-gate", "round": 1}):
        gate_cli._emit(older, True)
        assert json.loads(capsys.readouterr().out) == {
            **older, "ok": False, "fix": None, "message": older.get("message", older["status"])}


@pytest.mark.parametrize("sample", [[], ["--sample", "1"]])
@pytest.mark.parametrize("newer", [False, True])
def test_retention_survey_store_errors(tmp_path, monkeypatch, capsys, newer, sample):
    from subfleet import retention_survey, store
    monkeypatch.setenv("SUBFLEET_HOME", str(tmp_path))
    if newer:
        def bad_store(*a, **kw):
            raise store.SchemaVersionError("store schema 989 is newer than supported schema 987")
        monkeypatch.setattr(retention_survey, "Store", bad_store)
    assert run_cli(["retention", "survey", "--no-holders", "--no-sizes", "--json", *sample]) == 1
    captured = capsys.readouterr()
    result = json.loads(captured.out)
    assert result["ok"] is False and result["code"] == 1 and "Traceback" not in captured.err
    if newer:
        assert "989" in result["message"] and "987" in result["message"]
        assert result["fix"] == "run the survey from the build that wrote the store"
    else:
        assert "state.sqlite3" in result["message"] and "SUBFLEET_HOME" in result["fix"]


@pytest.mark.parametrize("handler, operation", [(cli.cmd_wake, "conversation.wake"),
                                                (cli.cmd_run_batch, "_push_unsupported")])
def test_wake_and_batch_push_probe_use_the_daemon_error_handlers(handler, operation):
    """C-17.4. Check coverage without issuing wake or batch requests, even to a stub."""
    import ast
    import inspect

    tree = ast.parse(inspect.getsource(handler))
    guard, = [node for node in ast.walk(tree) if isinstance(node, ast.Try)
              and any(operation in ast.unparse(stmt) for stmt in node.body)]
    for exception, expected in [("ProtocolError", "_protocol_failure"), ("DaemonError", "_daemon_error"),
                                ("DaemonUnavailable", "_daemon_down")]:
        branch, = [b for b in guard.handlers if isinstance(b.type, ast.Name) and b.type.id == exception]
        assert any(isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == expected
                   for node in ast.walk(branch))


def test_batch_unresolvable_paths_are_input_errors(monkeypatch):
    def no_home(path):
        raise RuntimeError("nonexistent home")
    monkeypatch.setattr(Path, "expanduser", no_home)
    with pytest.raises(cli.BatchError, match="nonexistent home"):
        cli.load_batch("~nonexistent-user/jobs.json")
    with pytest.raises(cli.BatchError, match="nonexistent home"):
        cli._batch_values("defaults", {"prompt": "~nonexistent-user/prompt"}, Path("."))
    assert cli._batch_values("defaults", {"model": ""}, Path(".")) == {"m": ""}


def test_json_refusal_before_parser(capsys):
    from subfleet import compat
    assert compat.dispatch(["wait", "--cat", "--json", "nonexistent-job"], env={}) == 2
    captured = capsys.readouterr()
    result = json.loads(captured.out)
    assert result["ok"] is False and result["code"] == 2 and result["fix"] is None
    assert "--cat" in result["message"] and result["message"] in captured.err


# --- verb table and aliases (C-17.1) -----------------------------------------

def test_bare_subfleet_and_aliases_reach_the_v1_spellings():
    """C-17.1 jobs/show/capacity/notify/resume-codex are aliases, not replacements."""
    assert cli.rewrite_aliases([]) == ["status"]
    assert cli.rewrite_aliases(["--json"]) == ["status", "--json"]
    assert cli.rewrite_aliases(["jobs", "--mine"]) == ["runs", "--mine"]
    assert cli.rewrite_aliases(["show", "x", "--out"]) == ["runs", "show", "x", "--out"]
    assert cli.rewrite_aliases(["capacity"]) == ["status"]
    assert cli.rewrite_aliases(["notify", "hi"]) == ["ping", "hi"]
    assert cli.rewrite_aliases(["resume-codex", "x"]) == ["resume", "x"]
    assert cli.rewrite_aliases(["--help"]) == ["--help"]
    assert cli.rewrite_aliases(["run", "-p", "x"]) == ["run", "-p", "x"]


def test_status_help_documents_the_online_json_projection(capsys):
    with pytest.raises(SystemExit) as exited:
        cli.build_parser().parse_args(["status", "--help"])
    assert exited.value.code == 0
    help_text = " ".join(capsys.readouterr().out.split())
    assert "quarantined attempts (without evidence_json)" in help_text
    assert "nonterminal jobs and those attempts' jobs" in help_text
    assert "runs / runs show --json" in help_text


@pytest.mark.parametrize("argv,handler", [
    ([], "cmd_status"),
    (["status"], "cmd_status"),
    (["capacity"], "cmd_status"),
    (["run", "--task", "build", "--tier", "standard", "hi"], "cmd_run"),
    (["runs"], "cmd_runs"),
    (["jobs", "--mine", "--running", "--last", "5"], "cmd_runs"),
    (["runs", "show", "j"], "cmd_runs"),
    (["show", "j", "--out"], "cmd_runs"),
    (["runs", "reap"], "cmd_runs"),
    (["wait", "j", "--timeout", "1"], "cmd_wait"),
    (["kill", "j", "--wait"], "cmd_kill"),
    (["kill", "j", "--confirm-dead"], "cmd_kill"),
    (["kill", "j", "--force-release"], "cmd_kill"),
    (["resume", "j", "keep going"], "cmd_resume"),
    (["resume-codex", "j"], "cmd_resume"),
    (["lanes"], "cmd_lanes"),
    (["lanes", "list"], "cmd_lanes"),
    (["lanes", "probe"], "cmd_lanes"),
    (["lanes", "enroll", "max@example.org"], "cmd_lanes"),
    (["lanes", "hold", "codex-1", "--until", "2026-09-05T18:00:00Z"], "cmd_lanes"),
    (["lanes", "release", "codex-1"], "cmd_lanes"),
    (["lanes", "transfer", "codex-1", "--to", "v2"], "cmd_lanes"),
    (["why", "j"], "cmd_why"),
    (["why", "--task", "build", "--tier", "hard"], "cmd_why"),
    (["daemon", "start"], "cmd_daemon"),
    (["daemon", "stop"], "cmd_daemon"),
    (["daemon", "status"], "cmd_daemon"),
    (["daemon", "logs", "-n", "5"], "cmd_daemon"),
    (["daemon", "install", "--dry-run"], "cmd_daemon"),
    (["doctor"], "cmd_doctor"),
    (["doctor", "--live"], "cmd_doctor"),
    (["ping", "hello"], "cmd_ping"),
    (["notify", "--session", "s", "hello"], "cmd_ping"),
])
def test_every_verb_and_alias_parses_to_its_handler(argv, handler):
    """C-17.1 every verb and alias parses and reaches the right handler."""
    parsed = cli.build_parser().parse_args(cli.rewrite_aliases(argv))
    assert parsed.handler.__name__ == handler


def test_lanes_actions_reach_the_lanes_op_with_their_arguments(daemon, capsys):
    """C-17.1 lanes list|probe|enroll|hold|release|transfer reach op `lanes`."""
    # A `transfer` answer carries the transfer it performed; the CLI refuses to
    # report one the daemon did not do (subfleet/lanes_transfer.py).
    # Likewise an `enroll` answer carries the lane it made and a `hold`/`release`
    # answer names the lane it acted on; the CLI refuses to report a no-op as done.
    def answer(request):
        action = request.args.get("action")
        result = {"lanes": []}
        if action == "transfer":
            result["transfer"] = {"lane_id": request.args.get("lane_id"), "from": "v2",
                                  "to": request.args.get("owner"), "changed": True,
                                  "applied": True, "dry_run": False, "diff": "", "edits": [],
                                  "follow_up": []}
        elif action == "enroll":
            result["enrolled"] = {"lane_id": "claude-9", "provider": "claude", "owner": "v2",
                                  "account_key": "claude:a:o", "label": request.args.get("credential")}
        elif action in ("hold", "release"):
            result["held" if action == "hold" else "released"] = request.args.get("lane_id")
            result["closures"] = ([{"lane_id": request.args["lane_id"], "scope": "account",
                                   "reason": "operator-hold", "source_event": "operator",
                                   "until_at": request.args["until"]}] if action == "hold" else [])
        elif action == "release-limits":
            result.update(released=request.args.get("lane_id"), limits_released=[1], limits_reported=[2])
        return result
    server = daemon({"lanes": answer})
    cases = [
        (["lanes"], {"action": "list"}),
        (["lanes", "list"], {"action": "list"}),
        (["lanes", "probe", "codex-1"], {"action": "probe", "lane_id": "codex-1"}),
        (["lanes", "enroll", "max@example.org"],
         {"action": "enroll", "credential": "max@example.org"}),
        (["lanes", "hold", "codex-1", "--until", "2026-09-05T18:00:00Z"],
         {"action": "hold", "lane_id": "codex-1", "until": "2026-09-05T18:00:00Z"}),
        (["lanes", "release", "codex-1"], {"action": "release", "lane_id": "codex-1"}),
        (["lanes", "release", "codex-1", "--limits", "--note", "false positive"],
         {"action": "release-limits", "lane_id": "codex-1", "note": "false positive"}),
        (["lanes", "transfer", "codex-1", "--to", "v1"],
         {"action": "transfer", "lane_id": "codex-1", "owner": "v1"}),
    ]
    for argv, expected in cases:
        assert run_cli(argv) == 0
        sent = server.args("lanes")
        for key, value in expected.items():
            assert sent[key] == value, argv
    capsys.readouterr()


@pytest.mark.parametrize("argv,message", [
    (["lanes", "release", "codex-1", "--limits"], "--note is required"),
    (["lanes", "release", "codex-1", "--limits", "--note", "   "], "--note is required"),
    (["lanes", "release", "codex-1", "--note", "reason"], "--note requires --limits"),
])
def test_release_limits_requires_a_nonblank_note(argv, message, capsys):
    assert run_cli(argv) == 2
    assert message in capsys.readouterr().err


@pytest.mark.parametrize("json_flag", ([], ["--json"]))
def test_release_limits_refuses_an_older_daemon(daemon, capsys, json_flag):
    server = daemon({"lanes": lambda request: {"lanes": []}})
    assert run_cli(["lanes", "release", "codex-1", "--limits", "--note", "reason", *json_flag]) == 69
    assert server.args("lanes")["action"] == "release-limits"
    assert "older than this CLI" in capsys.readouterr().err


def test_release_limits_reports_clocks_kept(daemon, capsys):
    daemon({"lanes": lambda request: {"released": "codex-1", "limits_released": [1, 2], "limits_reported": [3]}})
    assert run_cli(["lanes", "release", "codex-1", "--limits", "--note", "reason"]) == 0
    output = capsys.readouterr().out
    assert "guessed limits released: 2" in output
    assert "reported clocks kept: 1; cannot release by hand" in output


def test_release_limits_help_names_reported_clock_rule(capsys):
    with pytest.raises(SystemExit) as done:
        cli.build_parser().parse_args(["lanes", "release", "--help"])
    assert done.value.code == 0
    output = " ".join(capsys.readouterr().out.split())
    assert "--limits" in output and "--note" in output
    assert "Provider-reported clocks cannot be released by hand" in output


@pytest.mark.parametrize("answer,expected", [
    ({"decision": None, "queue": ["Job: j is failed"], "route_error": None,
      "refused": "RouteError: pinned_lane: 'a@b.c' names 2 lanes (claude-1, codex-1)"},
     ["Job: j is failed", "Refused at admission: RouteError: pinned_lane: 'a@b.c' names 2 lanes (claude-1, codex-1)"]),
    ({"decision": None, "queue": ["Job: j is queued", "Held: no admission pass has reached this job yet"],
      "route_error": "KeyError: 'utilization'", "refused": None},
     ["Job: j is queued", "Held: no admission pass has reached this job yet",
      "Decision: none; this job's route could not be evaluated: KeyError: 'utilization'"]),
    ({"decision": None, "queue": ["Job: j is cancelled"]}, ["Job: j is cancelled", "No decision recorded."]),
])
def test_why_prints_a_refusal_or_a_route_error_not_no_decision(daemon, capsys, answer, expected):
    """C-6.12 on 2026-09-22 `why` said "No decision recorded." for the jobs that stopped admission."""
    daemon({"why": lambda request: answer})
    assert run_cli(["why", "j"]) == 0
    assert capsys.readouterr().out.splitlines() == expected


@pytest.mark.parametrize("decision", [None, {"chosen_model": "astra", "chosen_lane": "codex-1"}])
def test_why_prints_recorded_cut_off_attempt_with_or_without_routing(daemon, capsys, decision):
    """D-SHUT1: the CLI keeps the daemon's attempt reason alongside routing."""
    explanation = "Last attempt a1: Codex exited before its turn completed (last event: item.completed)"
    daemon({"why": lambda request: {"queue": [f"Job: {JOB} is failed"],
                                    "decision": decision, "attempt_explanation": explanation}})
    assert run_cli(["why", JOB]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines[0] == f"Job: {JOB} is failed"
    assert lines[-1] == explanation
    assert lines.count(explanation) == 1
    assert ("No decision recorded." in lines) == (decision is None)
    if decision is not None:
        assert any("astra on codex-1" in line for line in lines)


def test_why_and_ping_reach_their_ops(daemon, capsys):
    """C-17.1 `why` and `ping` carry their arguments to the daemon."""
    server = daemon({
        "why": lambda request: {"decision": {"chosen_model": "astra",
                                             "chosen_lane": "codex-2",
                                             "reason": "opus: no candidate lanes"}},
        "ping": lambda request: {"delivered": True, "name": "cli-1"},
    })
    assert run_cli(["why", "--task", "build", "--tier", "hard", "-x", "a@b.c"]) == 0
    assert server.args("why")["task"] == "build"
    assert server.args("why")["tier"] == "hard"
    assert server.args("why")["exclusions"] == ["a@b.c"]
    assert "astra" in capsys.readouterr().out
    assert run_cli(["notify", "--session", "s-1", "hello"]) == 0
    assert server.args("ping") == {"text": "hello", "session_id": "s-1"}


def test_c6_11_why_never_prints_null(daemon, capsys):
    """C-6.11 incident 2026-09-20: a queued job with no decision row printed `null`."""
    answers = iter([
        {"decision": None, "text": "No decision recorded."},                       # a daemon that predates `queue`
        {"decision": None, "queue": [f"Job: {JOB} is cancelled"], "text": "unused"},
        {"decision": {"chain": ["opus"], "chosen_model": None, "chosen_lane": None, "reason": "no lane"},
         "queue": [f"Job: {JOB} is queued", "Held: held behind 20260920-155803-older, an older standard job"]},
    ])
    daemon({"why": lambda request: next(answers)})
    assert run_cli(["why", JOB]) == 0
    assert capsys.readouterr().out.strip() == "No decision recorded."
    assert run_cli(["why", JOB]) == 0
    assert capsys.readouterr().out.strip().splitlines() == [f"Job: {JOB} is cancelled", "No decision recorded."]
    assert run_cli(["why", JOB]) == 0
    shown = capsys.readouterr().out
    assert shown.startswith(f"Job: {JOB} is queued\nHeld: held behind 20260920-155803-older")
    assert "chain: opus" in shown and "null" not in shown


def test_c6_11_status_counts_live_jobs_not_the_whole_store():
    """C-6.11 incident 2026-09-20: `daemon.status` carries every job as `jobs`; status said `running jobs: 519`."""
    rows = ([{"job_id": f"done-{n}", "state": state} for n, state in
             enumerate(["succeeded"] * 5 + ["failed", "cancelled", "lost"])]
            + [{"job_id": "live-running", "state": "running"}, {"job_id": "live-waiting", "state": "waiting"},
               {"job_id": "live-queued", "state": "queued"}])
    text = cli.format_status({"lanes": [], "jobs": rows})
    assert "running jobs: 3" in text
    assert "live-queued" in text and "done-0" not in text
    assert "admission:" not in text                                   # nothing pending and idle: no line
    idle = cli.format_status({"lanes": [], "jobs": rows, "admission": {
        "pending": 2, "idle_for_s": 4210, "reasons": {"reserve:fable:unmeasured": 9, "behind-older-job": 4},
        "open_lanes": ["claude-2", "claude-3"]}})
    assert ("admission: 2 pending, none placed for 4210 s; 2 lanes open; "
            "reserve:fable:unmeasured x9, behind-older-job x4") in idle
    assert "admission:" not in cli.format_status({"lanes": [], "jobs": rows, "admission": {
        "pending": 0, "idle_for_s": None, "reasons": {}, "open_lanes": []}})


def test_why_renders_exclusion_from_real_policy_decision():
    """C-11.5 why prints the actual policy decision's rejected lane and reason."""
    from dataclasses import asdict
    from subfleet.policy import DEFAULT_POLICY_PATH, load_policy, pick

    policy = load_policy(DEFAULT_POLICY_PATH)
    lanes = [{"lane_id": f"claude-{number}", "provider": "claude", "owner": "v2"}
             for number in (1, 2)]
    decision = asdict(pick(policy, lanes, pinned_model="fable",
                           exclusions=("claude-1",), policy_digest="recorded-policy"))
    # Match the JSON socket representation consumed by the CLI.
    decision = json.loads(json.dumps(decision))
    assert decision["chosen_lane"] == "claude-2"
    rendered = cli._format_decision(decision)
    assert "claude-1: excluded" in rendered
    assert "chosen: fable on claude-2" in rendered
    assert "policy: recorded-policy" in rendered


# --- run (C-17.2, C-17.4, C-17.6) --------------------------------------------

def test_run_inside_a_claude_session_is_detached_and_prints_the_hint(
        daemon, monkeypatch, capsys, root, workdir):
    """C-17.6 inside a Claude session `run` returns the job id at once with the hint."""
    server = daemon({"submit": submit_ok, "wait": lambda request: terminal("succeeded", rc=0),
                     "capabilities": review_capabilities})
    monkeypatch.setenv("CLAUDECODE", "1")
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "sess-9")
    assert run_cli(["run", "--task", "build", "--tier", "standard",
                    "-C", str(workdir), "do the thing"]) == 0
    captured = capsys.readouterr()
    assert captured.out.strip() == JOB                    # C-17.4 stdout is the contract
    hint = captured.err.splitlines()
    out_line = next(line for line in hint if line.startswith("  out: "))
    log_line = next(line for line in hint if line.startswith("  log: "))
    assert out_line.endswith(f"{root}/jobs/{JOB}/a1/deliverable.md")
    assert log_line.endswith(f"{root}/jobs/{JOB}/a1/lane.log")
    assert any(f"done → subfleet wait {JOB}" in line for line in hint)
    assert any(line == f"  status: subfleet runs --mine · details: subfleet runs "
               f"show {JOB} · cancel: subfleet kill {JOB}" for line in hint)
    args = server.args("submit")
    assert args["task"] == "build" and args["tier"] == "standard"
    assert args["caller_session"] == "sess-9"
    assert args["kind"] == "dispatch"
    assert Path(args["prompt_path"]).read_text() == "do the thing\n"


def test_the_hint_names_the_o_path_when_one_was_given(daemon, monkeypatch, capsys,
                                                     root, workdir):
    """C-17.6 the hint's out path is the caller's -o when there is one."""
    daemon({"submit": submit_ok, "capabilities": review_capabilities})
    monkeypatch.setenv("CLAUDECODE", "1")
    target = workdir / "answer.md"
    assert run_cli(["run", "-m", "opus", "-C", str(workdir), "-o", str(target),
                    "hi"]) == 0
    assert f"  out: {target}" in capsys.readouterr().err.splitlines()


def test_run_prints_the_request_id_back_and_generates_a_uuid4(daemon, capsys, root, workdir):
    """C-1.5 the request id is a UUID4 unless given, and is printed back."""
    server = daemon({"submit": submit_ok, "wait": lambda request: terminal("succeeded", rc=0)})
    assert run_cli(["run", "-m", "opus", "-C", str(workdir), "-d", "--json",
                    "hi"]) == 0
    payload = json.loads(capsys.readouterr().out.strip())
    import uuid
    assert uuid.UUID(payload["request_id"]).version == 4
    assert server.args("submit")["request_id"] == payload["request_id"]
    assert run_cli(["run", "-m", "opus", "-C", str(workdir), "-d", "--json",
                    "--request-id", "fixed-1", "hi"]) == 0
    payload = json.loads(capsys.readouterr().out.strip())
    assert payload["request_id"] == "fixed-1"


def test_run_json_is_json_objects_and_no_prose(daemon, capsys, root, workdir):
    """C-17.4 --json emits one JSON object per line and no prose.

    Detached, that is the single dispatch object. Waiting inline, the dispatch
    object still lands on stdout at once — the job id is the contract — and the
    terminal state follows it as a second object.
    """
    daemon({"submit": submit_ok, "wait": lambda request: terminal("succeeded", rc=0)})
    assert run_cli(["run", "-m", "opus", "-C", str(workdir), "-d", "--json",
                    "hi"]) == 0
    captured = capsys.readouterr()
    lines = [line for line in captured.out.splitlines() if line.strip()]
    assert len(lines) == 1
    payload = json.loads(lines[0])
    assert payload["job_id"] == JOB and payload["run_id"] == JOB
    assert captured.err == ""
    assert run_cli(["run", "-m", "opus", "-C", str(workdir), "--json", "hi"]) == 0
    captured = capsys.readouterr()
    lines = [line for line in captured.out.splitlines() if line.strip()]
    assert [json.loads(line)["job_id"] for line in lines] == [JOB, JOB]
    assert json.loads(lines[-1])["state"] == "succeeded"
    assert captured.err == ""


def test_run_wait_returns_the_jobs_mapped_rc(daemon, capsys, root, workdir):
    """C-17.3 `run --wait` returns the job's rc through the one exit-code table."""
    daemon({"submit": submit_ok,
            "wait": lambda request: terminal("failed", rc=4)})
    assert run_cli(["run", "-m", "opus", "-C", str(workdir), "--wait", "hi"]) == 4
    capsys.readouterr()


def test_run_outside_a_claude_session_waits_inline(daemon, capsys, root, workdir):
    """C-17.6 outside a session `run` keeps v1's synchronous behaviour."""
    daemon({"submit": submit_ok, "wait": lambda request: terminal("succeeded", rc=0)})
    assert run_cli(["run", "-m", "opus", "-C", str(workdir), "hi"]) == 0
    assert "waiting inline" in capsys.readouterr().err


def test_run_no_wait_queue_exits_75(daemon, capsys, root, monkeypatch, workdir):
    """C-17.3 exit 75 is queued, only with --json and --no-wait-queue."""
    daemon({"submit": lambda request: {"job_id": JOB, "created": True,
                                       "state": "queued"}, "capabilities": review_capabilities})
    monkeypatch.setenv("CLAUDECODE", "1")
    assert run_cli(["run", "-m", "opus", "-C", str(workdir), "--json",
                    "--no-wait-queue", "hi"]) == 75
    assert run_cli(["run", "-m", "opus", "-C", str(workdir), "--json", "hi"]) == 0
    capsys.readouterr()


def test_run_dry_run_prints_the_decision_and_dispatches_nothing(daemon, capsys, root, workdir):
    """C-11.5 --dry-run and --why print the decision without dispatching."""
    server = daemon({"submit": lambda request: {
        "decision": {"chain": ["opus", "astra"], "chosen_model": "astra",
                     "chosen_lane": "codex-2",
                     "reason": "opus: no candidate lanes after exclusions; promoted"}}})
    assert run_cli(["run", "--task", "build", "--tier", "standard",
                    "-C", str(workdir), "--dry-run", "hi"]) == 0
    assert server.args("submit")["dry_run"] is True
    assert "promoted" in capsys.readouterr().out
    assert run_cli(["run", "--task", "build", "--tier", "standard",
                    "-C", str(workdir), "--why", "hi"]) == 0
    assert server.args("submit")["dry_run"] is True
    assert "chosen_model" in capsys.readouterr().out


def test_run_prompt_file_is_sent_by_path(daemon, root, capsys, workdir):
    """C-17.2, C-16.2 `-p PROMPTFILE` puts the resolved path in SubmitArgs."""
    server = daemon({"submit": submit_ok, "wait": lambda request: terminal("succeeded", rc=0)})
    prompt = workdir / "prompt.md"
    prompt.write_text("from a file\n")
    assert run_cli(["run", "-m", "opus", "-C", str(workdir), "-p", str(prompt)]) == 0
    assert server.args("submit")["prompt_path"] == str(prompt.resolve())
    capsys.readouterr()


def test_run_carries_every_flag_in_the_table(daemon, root, capsys, workdir):
    """C-17.2 the `run` flags reach `submit` with the argument names of C-16.2."""
    server = daemon({"submit": submit_ok, "wait": lambda request: terminal("succeeded", rc=0)})
    out_dir = workdir / "out"
    out_dir.mkdir()
    assert run_cli([
        "run", "--task", "review", "--tier", "hard", "-C", str(workdir),
        "-o", str(out_dir / "r.md"), "-n", "review-1", "-s", "workspace-write",
        "-x", "a@b.c", "-x", "d@e.f", "--allow-desktop", "--in-place",
        "--independent", "--parent", "20260905-000000-parent",
        "--no-preamble", "--request-id", "rq-1", "hi"]) == 0
    args = server.args("submit")
    assert args["task"] == "review" and args["tier"] == "hard"
    assert args["out_path"] == str(out_dir / "r.md")
    assert args["name"] == "review-1" and args["sandbox"] == "workspace-write"
    assert args["exclusions"] == ["a@b.c", "d@e.f"]
    assert args["allow_desktop"] and args["in_place"] and args["independent"]
    assert args["parent_job_id"] == "20260905-000000-parent"
    assert args["no_preamble"] and args["request_id"] == "rq-1"
    capsys.readouterr()


def test_run_says_where_a_writable_job_writes(daemon, root, capsys, workdir):
    """Review of d261: the caller hears the job writes in its own worktree."""
    def submitted(request):
        return {**submit_ok(request), "sandbox": "workspace-write", "worktree": f"/state/worktrees/{JOB}"}
    daemon({"submit": submitted, "wait": lambda request: terminal("succeeded", rc=0)})
    assert run_cli(["run", "--task", "build", "--tier", "standard", "-C", str(workdir), "hi"]) == 0
    err = capsys.readouterr().err
    assert f"writes in /state/worktrees/{JOB}" in err and "--in-place writes here" in err


def test_run_without_s_lets_the_policy_choose_the_sandbox(daemon, root, capsys, workdir):
    """d261: no -s sends `policy`, so the daemon applies the task's permissions
    (build writes); -s still names it outright."""
    server = daemon({"submit": submit_ok, "wait": lambda request: terminal("succeeded", rc=0)})
    assert run_cli(["run", "--task", "build", "--tier", "standard", "-C", str(workdir), "hi"]) == 0
    assert server.args("submit")["sandbox"] == "policy"
    assert run_cli(["run", "--task", "build", "--tier", "standard", "-s", "read-only", "-C", str(workdir), "hi"]) == 0
    assert server.args("submit")["sandbox"] == "read-only"
    capsys.readouterr()


def test_pinned_lane_comes_from_a_or_h(daemon, root, capsys, workdir):
    """C-17.2 `-a EMAIL` and `-H CODEX_HOME` pin the lane."""
    server = daemon({"submit": submit_ok, "wait": lambda request: terminal("succeeded", rc=0)})
    assert run_cli(["run", "-a", "max@example.org", "-C", str(workdir), "hi"]) == 0
    assert server.args("submit")["pinned_lane"] == "max@example.org"
    assert server.args("submit")["pinned_provider"] == "claude"      # C-11.2: -a names a Claude account
    assert run_cli(["run", "-H", "/Users/x/.codex-3", "-C", str(workdir), "hi"]) == 0
    assert server.args("submit")["pinned_lane"] == "/Users/x/.codex-3"
    assert server.args("submit")["pinned_provider"] == "codex"
    assert run_cli(["run", "-m", "astra", "-C", str(workdir), "hi"]) == 0
    assert server.args("submit")["pinned_provider"] is None
    capsys.readouterr()


@pytest.mark.parametrize("pins", [["-a", "operator@example.org", "-m", "fable"],
                                  ["-H", "/Users/x/.codex-3", "-m", "astra"]])
@pytest.mark.parametrize("reason", ["Account page checked at 09:00; allow a probe.", "x" * 2000])
def test_unmeasured_reserve_authorization_is_explicit_and_carried_on_wire(
        daemon, workdir, pins, reason):
    server = daemon({"submit": submit_ok})
    assert run_cli(["run", *pins, "-C", str(workdir), "-d",
                    "--allow-unmeasured-reserve", reason, "hi"]) == 0
    assert server.args("submit")["unmeasured_reserve_reason"] == reason


@pytest.mark.parametrize("pins", [[], ["-m", "fable"], ["-a", "operator@example.org"],
                                  ["-H", "/Users/x/.codex-3"],
                                  ["-a", "operator@example.org", "-t", "fable"]])
def test_unmeasured_reserve_requires_explicit_model_and_lane_before_any_request(
        daemon, workdir, root, capsys, pins):
    server = daemon({"submit": submit_ok})
    assert run_cli(["run", *pins, "-C", str(workdir), "-d",
                    "--allow-unmeasured-reserve", "Operator checked usage.", "hi"]) == Exit.INVALID_INPUT
    assert "requires explicit -m and -a/-H" in capsys.readouterr().err
    assert server.requests == []
    assert not (root / "inbox").exists()


@pytest.mark.parametrize("reason", ["", " \t\n", "x" * 2001])
def test_unmeasured_reserve_requires_bounded_nonblank_evidence(
        daemon, workdir, capsys, reason):
    server = daemon({"submit": submit_ok})
    assert run_cli(["run", "-a", "operator@example.org", "-m", "fable", "-C", str(workdir),
                    "-d", "--allow-unmeasured-reserve", reason, "hi"]) == Exit.INVALID_INPUT
    assert "nonblank reason of at most 2000 characters" in capsys.readouterr().err
    assert server.requests == []


def test_unmeasured_reserve_has_no_environment_or_previous_run_default(
        daemon, workdir, monkeypatch):
    server = daemon({"submit": submit_ok})
    monkeypatch.setenv("SUBFLEET_ALLOW_UNMEASURED_RESERVE", "Inherited reason")
    monkeypatch.setenv("SUBFLEET_UNMEASURED_RESERVE_REASON", "Inherited reason")
    base = ["run", "-a", "operator@example.org", "-m", "fable", "-C", str(workdir), "-d"]
    assert run_cli([*base, "--allow-unmeasured-reserve", "This job only.", "hi"]) == 0
    assert server.args("submit")["unmeasured_reserve_reason"] == "This job only."
    assert run_cli([*base, "hi"]) == 0
    assert server.args("submit")["unmeasured_reserve_reason"] is None


def test_unmeasured_reserve_help_explains_probe_scope_and_known_limits(capsys):
    with pytest.raises(SystemExit) as exc:
        cli.build_parser().parse_args(["run", "--help"])
    assert exc.value.code == 0
    help_text = " ".join(capsys.readouterr().out.split())
    assert "--allow-unmeasured-reserve REASON" in help_text
    assert "same-model probe" in help_text
    assert "does not override known limits" in help_text


def test_unmeasured_reserve_evidence_remains_visible_in_job_metadata(daemon, capsys):
    reason = "Operator checked account page at 09:00."
    daemon({"show": lambda request: {"job": {"job_id": JOB, "state": "queued",
                                              "unmeasured_reserve_reason": reason}}})
    assert run_cli(["runs", "show", JOB, "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["job"]["unmeasured_reserve_reason"] == reason


# --- deprecations (C-17.2) ----------------------------------------------------

def test_retired_sol_is_remapped_to_astra_with_a_note(daemon, root, capsys, workdir):
    """C-17.2 `-m sol` is accepted, remapped to astra, and noted on stderr."""
    server = daemon({"submit": submit_ok, "wait": lambda request: terminal("succeeded", rc=0)})
    assert run_cli(["run", "-m", "sol", "-C", str(workdir), "hi"]) == 0
    assert server.args("submit")["pinned_model"] == "astra"
    assert "retired" in capsys.readouterr().err


def test_legacy_task_classes_are_accepted_with_a_note(daemon, root, capsys, workdir):
    """C-17.2 `-t CLASS` is deprecated but accepted; review routes at the standard tier."""
    server = daemon({"submit": submit_ok, "wait": lambda request: terminal("succeeded", rc=0)})
    assert run_cli(["run", "-t", "review", "-C", str(workdir), "hi"]) == 0
    args = server.args("submit")
    assert args["task"] == "review" and args["tier"] == "standard"
    assert "-t review is deprecated" in capsys.readouterr().err
    assert run_cli(["run", "-t", "fable", "-C", str(workdir), "hi"]) == 0
    assert server.args("submit")["pinned_model"] == "fable"
    capsys.readouterr()


def test_overflow_is_accepted_and_ignored(daemon, root, capsys, workdir):
    """C-17.2 `--overflow` is deprecated, accepted, and noted."""
    daemon({"submit": submit_ok, "wait": lambda request: terminal("succeeded", rc=0)})
    assert run_cli(["run", "-m", "opus", "-C", str(workdir), "--overflow", "hi"]) == 0
    assert "--overflow is deprecated" in capsys.readouterr().err


# --- exit codes (C-17.3) ------------------------------------------------------

@pytest.mark.parametrize("job,expected", [
    ({"state": "succeeded", "rc": 0}, 0),
    ({"state": "cancelled", "rc": 130}, 130),
    ({"state": "lost", "rc": None}, 125),
    ({"state": "failed", "rc": 3}, 3),
    ({"state": "failed", "rc": 7}, 7),
    ({"state": "failed", "rc": 69}, 69),
    ({"state": "failed", "rc": 42}, 1),
    ({"state": "failed", "rc": None}, 1),
])
def test_exit_code_table_has_one_meaning_each(job, expected, capsys):
    """C-17.3 the job's rc maps onto the one table; anything else is 1."""
    assert cli.exit_for_job({"job_id": JOB, **job}) == expected
    capsys.readouterr()


def test_wait_timeout_exits_124(daemon, capsys):
    """C-15.4, C-17.3 `wait --timeout` on a job that never finishes exits 124."""
    daemon({"wait": lambda request: {"timeout": True}})
    assert run_cli(["wait", JOB, "--timeout", "1"]) == 124
    assert "timeout" in capsys.readouterr().err


@pytest.mark.parametrize("state,expected", [("lost", 125), ("cancelled", 130),
                                            ("succeeded", 0)])
def test_wait_maps_each_terminal_state(daemon, capsys, state, expected):
    """C-17.3 a lost job exits 125, a cancelled one 130, a succeeded one 0."""
    daemon({"wait": lambda request: terminal(state, rc=0 if state == "succeeded"
                                             else None)})
    assert run_cli(["wait", JOB]) == expected
    capsys.readouterr()


def test_wait_deadline_never_exceeds_the_long_poll_cap(daemon, capsys):
    """C-15.4 each `wait` call carries a deadline of at most 60 s."""
    server = daemon({"wait": lambda request: terminal("succeeded", rc=0)})
    assert run_cli(["wait", JOB]) == 0
    assert server.args("wait")["deadline_s"] <= 60
    assert server.args("wait")["job_ids"] == [JOB]
    capsys.readouterr()


def test_wait_mine_needs_a_session_id(daemon, capsys):
    """C-17.3 invalid input is exit 2."""
    daemon({"wait": lambda request: terminal()})
    assert run_cli(["wait", "--mine"]) == 2
    assert "CLAUDE_CODE_SESSION_ID" in capsys.readouterr().err


def test_wait_mine_sends_the_session_id(daemon, monkeypatch, capsys):
    """C-17.1 `wait --mine` resolves the job set server-side."""
    server = daemon({"wait": lambda request: terminal("succeeded", rc=0)})
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "sess-7")
    assert run_cli(["wait", "--mine"]) == 0
    assert server.args("wait")["mine"] == "sess-7"
    capsys.readouterr()


def test_daemon_error_response_carries_its_exit_code(daemon, capsys, root, workdir):
    """C-16.1, C-17.3 an `ok: false` response exits with the daemon's code."""
    daemon({"submit": lambda request: protocol.fail(
        request.id, Exit.REFUSED, "a workdir under /tmp is refused",
        "pass --allow-tmp")})
    assert run_cli(["run", "-m", "opus", "-C", str(workdir), "hi"]) == 7
    captured = capsys.readouterr()
    assert "refused" in captured.err and "--allow-tmp" in captured.err


@pytest.mark.parametrize("body", (b"{not json at all\n", b"{password=SECRET7-left\n"))
def test_malformed_response_is_an_operational_error(daemon, capsys, root, workdir, body):
    """C-16.3 malformed replies resend once and name the unsettled submission."""
    server = daemon({"submit": lambda request: body})
    assert run_cli(["run", "-m", "opus", "-C", str(workdir), "hi"]) == 1
    err = capsys.readouterr().err
    assert "malformed response" in err
    assert "SECRET7-left" not in err and "sending the same submission again" in err
    submits = [request for request in server.requests if request.op == "submit"]
    assert len(submits) == 2 and submits[0].args == submits[1].args
    assert "outcome unknown" in err and submits[0].args["request_id"] in err
    assert "--request-id" in err


def test_empty_response_is_an_operational_error(daemon, capsys, root, workdir):
    """C-16.1 a connection closed without a response line is exit 1."""
    daemon({"submit": lambda request: b""})
    assert run_cli(["run", "-m", "opus", "-C", str(workdir), "hi"]) == 1
    assert "without a response" in capsys.readouterr().err


def test_invalid_input_is_exit_2(daemon, capsys, root, workdir):
    """C-17.3 exit 2 is invalid input, checked before any daemon call."""
    daemon({"submit": submit_ok, "wait": lambda request: terminal("succeeded", rc=0)})
    assert run_cli(["run", "--task", "build", "-C", str(workdir), "hi"]) == 2
    assert "--tier is required" in capsys.readouterr().err
    assert run_cli(["run", "-m", "opus", "-C", str(workdir / "missing"), "hi"]) == 2
    assert "not a directory" in capsys.readouterr().err
    assert run_cli(["run", "-C", str(workdir), "hi"]) == 2
    assert "name the work or pin the lane" in capsys.readouterr().err


def test_a_tmp_workdir_is_refused_with_exit_7(daemon, capsys):
    """C-2.4, C-6.5, C-17.3 a workdir under /tmp is refused and names the fix."""
    daemon({"submit": submit_ok, "wait": lambda request: terminal("succeeded", rc=0)})
    assert run_cli(["run", "-m", "opus", "-C", "/tmp", "hi"]) == 7
    captured = capsys.readouterr()
    assert "/tmp is refused" in captured.err and "--allow-tmp" in captured.err


# --- daemon liveness (C-5.8) --------------------------------------------------

def test_a_lock_whose_holder_is_dead_is_no_daemon(daemon, root, capsys, workdir, monkeypatch):
    """C-5.8 the CLI treats a lock with a dead recorded identity as no daemon."""
    from subfleet import client as client_module
    monkeypatch.setattr(client_module, "boot_id", lambda: "1")
    monkeypatch.setattr(client_module, "proc_status", lambda pid: ("", ""))
    daemon({"submit": submit_ok, "wait": lambda request: terminal("succeeded", rc=0)})                 # a socket that would answer
    (root / "daemon.lock").write_text(json.dumps(
        {"pid": 999999, "boot_id": "1", "proc_start": "Mon Jan  1 00:00:00 2001",
         "version": "2.0.0a0"}))
    assert run_cli(["run", "-m", "opus", "-C", str(workdir), "hi"]) == 69
    captured = capsys.readouterr()
    assert "is stale" in captured.err
    assert "no live process with pid 999999" in captured.err
    assert "subfleet daemon start" in captured.err
    from subfleet.client import boot_id
    (root / "daemon.lock").write_text(json.dumps(
        {"pid": 999999, "boot_id": boot_id(),
         "proc_start": "Mon Jan  1 00:00:00 2001"}))
    assert run_cli(["run", "-m", "opus", "-C", str(workdir), "hi"]) == 69
    assert "no live process with pid 999999" in capsys.readouterr().err


def test_daemon_down_run_exits_69_and_names_the_fix(root, capsys, workdir):
    """C-17.5 with no daemon, `run` exits 69 and prints `subfleet daemon start`."""
    assert run_cli(["run", "-m", "opus", "-C", str(workdir), "hi"]) == 69
    assert "subfleet daemon start" in capsys.readouterr().err


# --- runs, kill, resume -------------------------------------------------------

def test_runs_renders_the_table_and_json_lines(daemon, capsys):
    """C-17.1, C-17.4 `runs` prints the ledger; --json emits one object per line."""
    rows = [
        {"job_id": JOB, "state": "running", "provider": "claude", "model": "opus",
         "lane_id": "claude-2", "workdir": "/Users/x/repo", "caller_session": "sess-1"},
        {"job_id": "20260905-110000-other", "state": "succeeded", "rc": 0,
         "provider": "codex", "model": "astra", "lane_id": "codex-3",
         "out_bytes": 2048, "duration_s": 12.5, "workdir": "/Users/x/other"},
    ]
    server = daemon({"list": lambda request: {"jobs": rows},
                     "capabilities": lambda request: {"capabilities": ["jobs.kind.v1"]}})
    assert run_cli(["runs", "--last", "5", "--running"]) == 0
    table = capsys.readouterr().out
    assert "RUNNING" in table and JOB in table and "astra" in table
    # C-26.12: no turns unless asked; C-25.1: the fields only because `jobs.kind.v1` was advertised.
    # `request_id` is C-16.3's settling filter; `runs` never sets it.
    assert server.args("list") == {"mine": None, "running": True, "last": 5,
                                   "kind": None, "include_turns": False, "request_id": None, "activity": True}
    assert run_cli(["jobs", "--json"]) == 0
    lines = [line for line in capsys.readouterr().out.splitlines() if line.strip()]
    assert len(lines) == 2 and json.loads(lines[0])["job_id"] == JOB


def test_runs_mine_needs_a_session_id(daemon, capsys):
    """C-17.3 `runs --mine` outside a Claude session is invalid input."""
    daemon({"list": lambda request: {"jobs": []}})
    assert run_cli(["runs", "--mine"]) == 2
    assert "CLAUDE_CODE_SESSION_ID" in capsys.readouterr().err


def test_runs_show_prints_metadata_and_out(daemon, root, capsys):
    """C-17.1, C-17.4 `runs show --out` puts the deliverable on stdout."""
    deliverable = root / "deliverable.md"
    deliverable.write_text("# the answer\n")
    job = {"job_id": JOB, "state": "succeeded", "rc": 0, "workdir": "/Users/x/repo",
           "model_requested": "opus", "lane_id": "claude-2",
           "accepted_attempt_id": f"{JOB}/a1",
           "artifacts": [{"role": "deliverable", "path": str(deliverable),
                          "bytes": 13, "attempt_id": f"{JOB}/a1"}]}
    server = daemon({"show": lambda request: job})
    assert run_cli(["show", JOB]) == 0
    assert JOB in capsys.readouterr().out
    assert server.args("show") == {"job_id": JOB, "activity": True}
    assert run_cli(["runs", "show", JOB, "--out"]) == 0
    assert capsys.readouterr().out == "# the answer\n"
    assert run_cli(["runs", "show", JOB, "--json"]) == 0
    assert json.loads(capsys.readouterr().out.strip())["job_id"] == JOB


def test_kill_reaches_the_kill_op_with_its_resolutions(daemon, capsys):
    """C-7.1, C-5.7 `kill` records the cancel; --confirm-dead/--force-release ride along."""
    server = daemon({"kill": lambda request: {"status": "cancel requested"},
                     "wait": lambda request: terminal("cancelled")})
    assert run_cli(["kill", JOB]) == 0
    assert server.args("kill") == {"job_id": JOB, "confirm_dead": False,
                                   "force_release": False, "operator_note": None,
                                   "session_id": None, "reason": None}
    assert run_cli(["kill", JOB, "--confirm-dead", "--note", "checked"]) == 0
    assert server.args("kill")["confirm_dead"] is True
    assert server.args("kill")["operator_note"] == "checked"
    assert run_cli(["kill", JOB, "--force-release"]) == 0
    assert server.args("kill")["force_release"] is True
    assert run_cli(["kill", JOB, "--wait"]) == 130
    capsys.readouterr()


def _piped(monkeypatch, data, *, close=True):
    """A real pipe as stdin; `close=False` keeps its writer open."""
    read, write = os.pipe()
    os.write(write, data)
    if close:
        os.close(write)
    stream = os.fdopen(read, "r", encoding="utf-8")
    monkeypatch.setattr(sys, "stdin", stream)
    return stream, write


def test_run_dash_reads_the_whole_prompt_from_stdin(daemon, workdir, monkeypatch, capsys):
    """C-17.2: `-` stands for stdin; the text never becomes a lone dash."""
    server = daemon({"submit": submit_ok})
    stream, _ = _piped(monkeypatch, "Review the diff.\n\nZweite Zeile: für später.\n".encode())
    with stream:
        assert run_cli(["run", "-m", "opus", "-d", "-C", str(workdir), "-"]) == 0
    stored = Path(server.args("submit")["prompt_path"]).read_text(encoding="utf-8")
    assert stored == "Review the diff.\n\nZweite Zeile: für später.\n"
    capsys.readouterr()


@pytest.mark.parametrize("data", [b"", b" \n\t\n"])
def test_run_dash_with_nothing_on_stdin_is_refused(daemon, workdir, monkeypatch, capsys, data):
    """C-17.2: an empty prompt is never submitted, and the refusal names -p."""
    server = daemon({"submit": submit_ok})
    stream, _ = _piped(monkeypatch, data)
    with stream:
        assert run_cli(["run", "-m", "opus", "-d", "-C", str(workdir), "-"]) == 2
    assert "submit" not in server.ops()
    error = capsys.readouterr().err
    assert "the prompt is empty" in error and "-p PROMPTFILE" in error


@pytest.mark.parametrize("data", [b"only the first half", b""])
def test_run_dash_never_hangs_on_an_open_pipe(daemon, workdir, monkeypatch, capsys, data):
    """C-17.2: a pipe that nobody closes ends in a refusal, not in half a prompt."""
    server = daemon({"submit": submit_ok})
    monkeypatch.setattr(cli, "PROMPT_STDIN_WAIT_S", 0.2)
    monkeypatch.setattr(cli, "PING_STDIN_WAIT_S", 60.0)          # using ping's wait would show below
    stream, write = _piped(monkeypatch, data, close=False)
    began = time.monotonic()
    try:
        with stream:
            assert run_cli(["run", "-m", "opus", "-d", "-C", str(workdir), "-"]) == 2
    finally:
        os.close(write)
    assert time.monotonic() - began < 10          # the 0.2 s deadline, with room for a busy runner
    assert "submit" not in server.ops()
    error = capsys.readouterr().err
    assert "cannot read the prompt" in error and "-p PROMPTFILE" in error


def test_run_dash_refuses_bytes_that_are_not_utf8(daemon, workdir, monkeypatch, capsys):
    """C-17.2: a prompt is never stored with replacement characters in it."""
    server = daemon({"submit": submit_ok})
    stream, _ = _piped(monkeypatch, b"caf\xe9 latin-1")
    with stream:
        assert run_cli(["run", "-m", "opus", "-d", "-C", str(workdir), "-"]) == 2
    assert "submit" not in server.ops()
    assert "cannot read the prompt" in capsys.readouterr().err


@pytest.mark.parametrize("text", ["", "   "])
def test_run_blank_prompt_text_is_refused(daemon, workdir, capsys, text):
    """C-17.2: blank PROMPT_TEXT is no prompt."""
    server = daemon({"submit": submit_ok})
    assert run_cli(["run", "-m", "opus", "-d", "-C", str(workdir), text]) == 2
    assert "submit" not in server.ops()
    assert "the prompt is empty" in capsys.readouterr().err


def test_run_devnull_as_prompt_file_is_refused(daemon, workdir, capsys):
    """C-17.2: /dev/null is no prompt, although it is not a regular file."""
    server = daemon({"submit": submit_ok})
    assert run_cli(["run", "-m", "opus", "-d", "-C", str(workdir), "-p", os.devnull]) == 2
    assert "submit" not in server.ops()
    assert "the prompt file is empty" in capsys.readouterr().err


@pytest.mark.parametrize("data", [b"", b"\n \n", b"\xc2\xa0\n"])
def test_run_empty_prompt_file_is_refused(daemon, workdir, capsys, data):
    """C-17.2: an empty PROMPTFILE is refused before anything is submitted."""
    server = daemon({"submit": submit_ok})
    prompt = workdir / "prompt.md"
    prompt.write_bytes(data)
    assert run_cli(["run", "-m", "opus", "-d", "-C", str(workdir), "-p", str(prompt)]) == 2
    assert "submit" not in server.ops()
    assert "the prompt file is empty" in capsys.readouterr().err


def test_resume_dash_reads_stdin_and_a_bare_resume_keeps_its_default(daemon, root, monkeypatch, capsys):
    """C-17.2: `resume JOB -` reads stdin; without text the standing prompt stays."""
    server = daemon({"show": lambda request: {"job_id": JOB, "workdir": str(root), "sandbox": "workspace-write",
                                              "lane_id": "codex-3", "out_path": str(root / "o.md")},
                     "submit": submit_ok})
    stream, _ = _piped(monkeypatch, b"finish the second half\n")
    with stream:
        assert run_cli(["resume-codex", JOB, "-"]) == 0
    assert Path(server.args("submit")["prompt_path"]).read_text() == "finish the second half\n"
    stream, _ = _piped(monkeypatch, b"")
    with stream:
        assert run_cli(["resume-codex", JOB]) == 0
    submits = [request for request in server.requests if request.op == "submit"]
    assert len(submits) == 2
    assert Path(submits[1].args["prompt_path"]).read_text() == cli.RESUME_PROMPT.rstrip("\n") + "\n"
    capsys.readouterr()


def test_resume_with_an_explicitly_empty_prompt_is_refused(daemon, root, capsys):
    """C-17.2: only a resume without text gets the standing prompt."""
    server = daemon({"show": lambda request: {"job_id": JOB, "workdir": str(root), "sandbox": "workspace-write",
                                              "lane_id": "codex-3", "out_path": str(root / "o.md")},
                     "submit": submit_ok})
    assert run_cli(["resume-codex", JOB, ""]) == 2
    assert "submit" not in server.ops()
    assert "the prompt is empty" in capsys.readouterr().err


@pytest.mark.parametrize("text", ["-", " "])
def test_batch_refuses_a_prompt_text_without_a_prompt(daemon, tmp_path, monkeypatch, capsys, text):
    """C-17.2, C-17.7: a batch never reads stdin, so `-` there is refused before any submission."""
    server = daemon({"submit": submit_ok})
    path = tmp_path / "jobs.toml"
    path.write_text(f'[defaults]\nmodel="luna"\n[[jobs]]\nprompt_text="a real one"\n[[jobs]]\nprompt_text="{text}"\n')
    stream, _ = _piped(monkeypatch, b"unused")
    with stream:
        assert run_cli(["run", "--batch", str(path)]) == 2
        assert stream.read() == "unused"
    assert "submit" not in server.ops()
    assert "jobs[2]: prompt_text holds no prompt" in capsys.readouterr().err


def test_resume_submits_a_continuation_pinned_to_the_source_lane(daemon, root, capsys):
    """C-17.1 `resume` continues a job on the lane that owns its provider thread."""
    server = daemon({
        "show": lambda request: {"job_id": JOB, "workdir": str(root),
                                 "sandbox": "workspace-write", "lane_id": "codex-3",
                                 "name": "demo", "out_path": str(root / "o.md")},
        "submit": submit_ok})
    assert run_cli(["resume-codex", JOB, "keep going"]) == 0
    args = server.args("submit")
    assert args["kind"] == "resume" and args["parent_job_id"] == JOB
    assert args["pinned_lane"] == "codex-3" and args["workdir"] == str(root)
    assert Path(args["prompt_path"]).read_text() == "keep going\n"
    assert capsys.readouterr().out.strip() == JOB


def test_status_renders_lanes_readings_and_running_jobs(daemon, capsys):
    """C-17.1 `subfleet` and `subfleet status` print the fleet table."""
    daemon({"daemon.status": lambda request: {
        "lanes": [{"lane_id": "codex-1", "provider": "codex",
                   "account_key": "codex:acct-1", "owner": "v2", "in_flight": 1}],
        "readings": [{"lane_id": "codex-1", "scope": "account", "window": "five_hour",
                      "utilization": 0.42, "label": "provider"}],
        "closures": [{"lane_id": "codex-2", "scope": "account",
                      "until_at": "2026-09-05T18:00:00Z", "reason": "provider-limit",
                      "clock_source": "reported"}],
        "running": []}})
    assert run_cli([]) == 0
    table = capsys.readouterr().out
    assert "codex-1" in table and "42%" in table and "closures" in table
    assert run_cli(["capacity", "--json"]) == 0
    assert "codex-1" in json.loads(capsys.readouterr().out.strip())["lanes"][0]["lane_id"]


def test_status_falls_back_to_the_other_ops_when_daemon_status_is_thin(daemon, capsys):
    """C-16.2 a daemon that answers `daemon.status` without rows is still rendered."""
    server = daemon({
        "daemon.status": lambda request: {"version": "2.0.0a0"},
        "lanes": lambda request: {"lanes": []},
        "readings": lambda request: {"readings": []},
        "list": lambda request: {"jobs": []},
    })
    assert run_cli(["status"]) == 0
    assert set(server.ops()) == {"daemon.status", "lanes", "readings", "list"}
    assert "no lanes enrolled" in capsys.readouterr().out


def test_json_wait_output_stays_prose_free_on_a_provider_rc(daemon, capsys, workdir):
    """C-17.4 a provider rc outside the table maps to 1 without prose under --json."""
    daemon({"submit": submit_ok,
            "wait": lambda request: terminal("failed", rc=42)})
    assert run_cli(["run", "-m", "opus", "-C", str(workdir), "--json", "hi"]) == 1
    captured = capsys.readouterr()
    assert captured.err == ""
    assert json.loads(captured.out.splitlines()[-1])["rc"] == 42
    assert run_cli(["wait", JOB]) == 1
    assert "provider rc 42" in capsys.readouterr().err


def test_the_identity_check_is_fresh_and_paced_per_call(root, monkeypatch, poll_clock):
    """C-5.13 unverifiable observations also spend the four-token bucket."""
    from subfleet import client as client_module
    (root / "daemon.lock").write_text(json.dumps({"pid": os.getpid()}))
    calls: list[float] = []
    monkeypatch.setattr(client_module, "proc_status",
                        lambda *a, **k: calls.append(poll_clock.now) or (None, None))
    probe = client_module.Client(root)
    for _ in range(4):
        probe.check_available()
    assert calls == [0.0] * 4 and poll_clock.sleeps == []
    probe.check_available()
    assert calls == [0.0] * 4 + [1.0]
    assert poll_clock.sleeps == [1.0]


def test_boot_id_is_read_once(monkeypatch):
    """C-5.3 the stable boot-session UUID can be cached."""
    from subfleet import client as client_module
    monkeypatch.setattr(client_module, "_BOOT_ID", [])
    reads: list[int] = []
    monkeypatch.setattr(client_module, "_read_boot_id",
                        lambda: reads.append(1) or "66355737-51db-46d4-8f31-c928bc955e16")
    assert client_module.boot_id() == "66355737-51db-46d4-8f31-c928bc955e16"
    assert client_module.boot_id() == "66355737-51db-46d4-8f31-c928bc955e16"
    assert len(reads) == 1


def test_a_result_whose_shape_drifted_renders_instead_of_raising(daemon, capsys):
    """C-16.2 unknown fields are ignored; a drifting shape must not raise."""
    daemon({"list": lambda request: {"jobs": ["not a row", {"job_id": JOB,
                                                            "state": "running"}]},
            "daemon.status": lambda request: {"lanes": "not a list",
                                              "readings": None, "running": 7},
            "show": lambda request: {"job_id": JOB, "state": "succeeded",
                                     "artifacts": "not a list",
                                     "attempts": {"seq": 1, "state": "succeeded"}}})
    assert run_cli(["runs"]) == 0
    assert JOB in capsys.readouterr().out
    assert run_cli(["status"]) == 0
    assert "no lanes enrolled" in capsys.readouterr().out
    assert run_cli(["runs", "show", JOB]) == 0
    assert JOB in capsys.readouterr().out


def test_staged_prompts_are_private_and_pruned(daemon, root, workdir, capsys):
    """C-2.1, C-2.3 inline prompt text is staged in the state root, 0600, and pruned."""
    import time as _time
    daemon({"submit": submit_ok, "wait": lambda request: terminal("succeeded", rc=0)})
    assert run_cli(["run", "-m", "opus", "-C", str(workdir), "-d", "hi"]) == 0
    staged = list((root / "inbox").glob("*.md"))
    assert len(staged) == 1
    assert oct(staged[0].stat().st_mode)[-3:] == "600"
    assert oct((root / "inbox").stat().st_mode)[-3:] == "700"
    old = root / "inbox" / "ancient.md"
    old.write_text("old\n")
    os.utime(old, (0, _time.time() - cli.INBOX_KEEP_S - 60))
    assert run_cli(["run", "-m", "opus", "-C", str(workdir), "-d", "again"]) == 0
    assert not old.exists()
    capsys.readouterr()


def test_no_percentage_without_a_provider_reading(capsys):
    """C-9.1 a percentage is rendered only from a provider reading, stale marked."""
    table = cli.format_status({
        "lanes": [{"lane_id": "codex-1", "provider": "codex",
                   "account_key": "codex:a", "owner": "v2"},
                  {"lane_id": "codex-2", "provider": "codex",
                   "account_key": "codex:b", "owner": "v2"},
                  {"lane_id": "codex-3", "provider": "codex",
                   "account_key": "codex:c", "owner": "v2"}],
        "readings": [
            {"lane_id": "codex-1", "window": "five_hour", "utilization": 0.42,
             "label": "provider"},
            {"lane_id": "codex-2", "window": "five_hour", "utilization": 0.91,
             "label": "stale-provider"},
            {"lane_id": "codex-3", "window": "five_hour", "utilization": 0.77,
             "label": "admission-observed"},
        ]})
    assert "five_hour 42%" in table
    assert "five_hour 91% stale" in table
    assert "77%" not in table                 # admission-observed carries no percentage
    assert "five_hour admission-observed" in table


def test_runs_show_acknowledges_this_sessions_notices(daemon, monkeypatch, capsys):
    """C-15.3 a notice is acknowledged when its session runs `runs show <job>`."""
    job = {"job_id": JOB, "state": "succeeded", "rc": 0, "notices": [
        {"notice_id": 4, "session_id": "sess-9", "state": "offered", "text": "done"},
        {"notice_id": 5, "session_id": "sess-9", "state": "acknowledged", "text": "old"},
        {"notice_id": 6, "session_id": "other", "state": "pending", "text": "theirs"},
    ]}
    server = daemon({"show": lambda request: job,
                     "notice.ack": lambda request: {"acknowledged": 1}})
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "sess-9")
    assert run_cli(["runs", "show", JOB]) == 0
    assert server.args("notice.ack") == {"session_id": "sess-9", "notice_ids": [4]}
    capsys.readouterr()


def test_runs_show_outside_a_session_acknowledges_nothing(daemon, capsys):
    """C-15.3 acknowledgement belongs to a session; there is none to speak for here."""
    server = daemon({"show": lambda request: {
        "job_id": JOB, "state": "succeeded",
        "notices": [{"notice_id": 4, "session_id": "sess-9", "state": "offered"}]}})
    assert run_cli(["runs", "show", JOB]) == 0
    assert "notice.ack" not in server.ops()
    capsys.readouterr()


def test_a_failed_acknowledgement_does_not_change_the_show(daemon, monkeypatch, capsys):
    """C-15.3 acknowledgement is best effort; `runs show` still succeeds."""
    daemon({"show": lambda request: {
        "job_id": JOB, "state": "succeeded",
        "notices": [{"notice_id": 4, "session_id": "sess-9", "state": "offered"}]},
        "notice.ack": lambda request: protocol.fail(request.id, Exit.OPERATIONAL,
                                                    "the notice vanished")})
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "sess-9")
    assert run_cli(["runs", "show", JOB]) == 0
    assert JOB in capsys.readouterr().out


def test_wait_summary_names_the_deliverable(daemon, root, capsys):
    """C-17.4 the wait summary points at the artifact `runs show --out` prints."""
    daemon({"wait": lambda request: {"jobs": {JOB: {
        "job_id": JOB, "state": "succeeded", "rc": 0, "model": "astra",
        "lane_id": "codex-1",
        "artifacts": [{"role": "deliverable", "path": str(root / "d.md")}]}}}})
    assert run_cli(["wait", JOB]) == 0
    assert f"out={root / 'd.md'}" in capsys.readouterr().err


def test_ping_joins_unquoted_words(daemon, monkeypatch, capsys):
    """C-17.1 `ping TEXT` takes the rest of the line as the message."""
    server = daemon({"ping": lambda request: {"delivered": True}})
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "sess-1")
    assert run_cli(["ping", "the", "build", "is", "green"]) == 0
    assert server.args("ping")["text"] == "the build is green"
    capsys.readouterr()


def test_reap_blames_the_store_not_the_daemon_when_the_daemon_is_up(daemon, capsys):
    """C-17.3 an unreadable store while the daemon runs is operational, not 69."""
    daemon({"daemon.status": lambda request: {"version": "2.0.0a0"}})
    assert run_cli(["runs", "reap"]) == 1
    captured = capsys.readouterr()
    assert "the daemon is running but its store is not readable" in captured.err
    assert "subfleet daemon start" not in captured.err


def test_usage_errors_return_two_and_help_returns_zero(capsys):
    """C-17.3 a usage error is exit 2; main() returns a code, it never raises."""
    assert run_cli(["not-a-verb"]) == 2
    capsys.readouterr()
    assert run_cli(["run", "--tier", "nope"]) == 2
    capsys.readouterr()
    assert run_cli(["--help"]) == 0
    assert "subfleet run" in capsys.readouterr().out
    assert run_cli(["--version"]) == 0
    assert capsys.readouterr().out.startswith("subfleet 2.")


@pytest.mark.parametrize("envelope", [False, True])
def test_show_out_online_prefers_the_accepted_attempt(daemon, root, capsys, envelope):
    """C-8.2, C-4.3 a job with two attempts shows the accepted one's deliverable."""
    first, second = root / "a1.md", root / "a2.md"
    first.write_text("# the failed attempt\n")
    second.write_text("# the accepted attempt\n")
    response = {
        "job_id": JOB, "state": "succeeded", "accepted_attempt_id": f"{JOB}/a2",
        "artifacts": [
            {"role": "deliverable", "path": str(first), "attempt_id": f"{JOB}/a1"},
            {"role": "deliverable", "path": str(second), "attempt_id": f"{JOB}/a2"}]}
    if envelope:
        artifacts = response.pop("artifacts")
        response = {"job": response, "artifacts": artifacts}
    daemon({"show": lambda request: response})
    assert run_cli(["runs", "show", JOB, "--out"]) == 0
    assert capsys.readouterr().out == "# the accepted attempt\n"


@pytest.mark.parametrize("envelope", [False, True])
@pytest.mark.parametrize("accepted", [None, f"{JOB}/a2"])
@pytest.mark.parametrize("recorded_attempt", [None, f"{JOB}/a1"])
def test_show_out_never_falls_back_to_unaccepted_artifacts_or_export(
        daemon, root, capsys, envelope, accepted, recorded_attempt):
    interim = root / "a1.md"
    interim.write_text("unaccepted interim text\n")
    old_export = root / "out.md"
    old_export.write_text("previous job's output\n")
    response = {"job_id": JOB, "state": "failed" if accepted is None else "succeeded",
                "accepted_attempt_id": accepted, "out_path": str(old_export),
                "deliverable_path": str(interim), "artifacts": [
                    {"role": "deliverable", "path": str(interim), "attempt_id": recorded_attempt}]}
    if envelope:
        artifacts = response.pop("artifacts")
        response = {"job": response, "artifacts": artifacts}
    daemon({"show": lambda request: response})
    assert run_cli(["runs", "show", JOB, "--out"]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "no deliverable recorded" in captured.err


@pytest.mark.parametrize("state, code", [("failed", 1), ("running", 0)])
def test_bare_show_without_an_accepted_result_keeps_v1s_shape(daemon, root, capsys, state, code):
    """C-17.1, C-12.6: callers split the bare form at `--- out.md ---` and parse the
    metadata object before it; with no accepted result nothing follows the line, and
    the unaccepted evidence is named on stderr, never printed."""
    interim = root / "a1.md"
    interim.write_text("unaccepted interim text\n")
    daemon({"show": lambda request: {"job_id": JOB, "state": state, "accepted_attempt_id": None, "artifacts": [
        {"role": "deliverable", "path": str(interim), "attempt_id": f"{JOB}/a1"}]}})
    assert run_cli(["runs", "show", JOB]) == code
    captured = capsys.readouterr()
    metadata, result = captured.out.split("\n--- out.md ---\n")
    assert json.loads(metadata)["job_id"] == JOB
    assert result == ""
    assert "unaccepted interim text" not in captured.out
    assert f"Unaccepted evidence ({JOB}/a1): {interim}" in captured.err


@pytest.mark.parametrize("export_error", [None, "a newer owner holds the output"])
def test_show_out_of_an_accepted_job_with_no_recorded_deliverable_is_its_export(
        daemon, root, capsys, export_error):
    """C-8.3, C-12.6: with no deliverable recorded for any attempt (a v1 import whose
    run kept only its export), an accepted job's `-o` export is its result, unless
    that export failed and the file there is not this job's copy."""
    export = root / "out.md"
    export.write_text("the accepted export\n")
    daemon({"show": lambda request: {"job_id": JOB, "state": "succeeded", "rc": 0,
                                     "accepted_attempt_id": f"{JOB}/a1", "out_path": str(export),
                                     "export_error": export_error, "artifacts": []}})
    captured_code = run_cli(["runs", "show", JOB, "--out"])
    captured = capsys.readouterr()
    if export_error is None:
        assert (captured_code, captured.out) == (0, "the accepted export\n")
    else:
        assert (captured_code, captured.out) == (1, "")
        assert "no deliverable recorded" in captured.err


def test_last_zero_means_no_limit_on_both_sides(daemon, capsys):
    """C-17.1 `--last 0` is unbounded online exactly as it is offline."""
    server = daemon({"list": lambda request: {"jobs": []}})
    assert run_cli(["runs", "--last", "0"]) == 0
    assert server.args("list")["last"] is None
    capsys.readouterr()


def test_wait_keeps_polling_until_the_job_is_terminal(daemon, capsys):
    """C-15.4 `wait` loops the server-side long poll; one poll is not enough."""
    calls: list[int] = []

    def poll(request):
        calls.append(1)
        if len(calls) < 3:
            return {"timeout": True}
        return terminal("failed", rc=5)

    server = daemon({"wait": poll})
    assert run_cli(["wait", JOB]) == 5
    assert len(calls) == 3
    assert [op for op in server.ops() if op == "wait"] == ["wait"] * 3
    capsys.readouterr()


def test_wait_re_asks_for_a_job_that_is_still_running(daemon, capsys):
    """C-15.4 a non-terminal state in a poll answer keeps the job pending."""
    calls: list[int] = []

    def poll(request):
        calls.append(1)
        state = "running" if len(calls) < 2 else "succeeded"
        return {"jobs": {JOB: {"job_id": JOB, "state": state, "rc": 0}}}

    daemon({"wait": poll})
    assert run_cli(["wait", JOB]) == 0
    assert len(calls) == 2
    capsys.readouterr()


def test_wait_over_several_jobs_returns_the_worst_code(daemon, capsys):
    """C-17.3 `wait a b c` returns the worst of the mapped codes."""
    other, third = "20260905-120001-two", "20260905-120002-three"
    daemon({"wait": lambda request: {"jobs": {
        JOB: {"job_id": JOB, "state": "succeeded", "rc": 0},
        other: {"job_id": other, "state": "failed", "rc": 3},
        third: {"job_id": third, "state": "cancelled"}}}})
    assert run_cli(["wait", JOB, other, third]) == 130
    summaries = capsys.readouterr().err
    assert all(job in summaries for job in (JOB, other, third))


def test_wait_partial_timeout_reports_each_job(daemon, capsys):
    """C-17.3 a job still running at the deadline is 124 beside its finished peers."""
    other = "20260905-120001-two"
    daemon({"wait": lambda request: {"jobs": {
        JOB: {"job_id": JOB, "state": "succeeded", "rc": 0},
        other: {"job_id": other, "state": "running"}}}})
    assert run_cli(["wait", JOB, other, "--timeout", "1"]) == 124
    captured = capsys.readouterr().err
    assert f"{other} still running" in captured and f"{JOB} SUCCEEDED" in captured


def test_kill_over_several_jobs_returns_the_worst_code(daemon, capsys):
    """C-17.3 `kill a b` reports each job and returns the worst code."""
    other = "20260905-120001-two"

    def killer(request):
        if request.args["job_id"] == other:
            return protocol.fail(request.id, Exit.INVALID_INPUT, "no such job")
        return {"status": "cancel requested"}

    server = daemon({"kill": killer})
    assert run_cli(["kill", JOB, other]) == 2
    assert [r.args["job_id"] for r in server.requests if r.op == "kill"] == [JOB, other]
    captured = capsys.readouterr()
    assert f"{JOB} cancel requested" in captured.out
    assert "no such job" in captured.err


def test_run_wait_inside_a_claude_session_still_blocks(daemon, monkeypatch, capsys,
                                                       workdir):
    """C-17.6 `--wait` inside a session keeps the job detached but waits inline."""
    calls: list[int] = []

    def poll(request):
        calls.append(1)
        return terminal("failed", rc=6)

    daemon({"submit": submit_ok, "wait": poll, "capabilities": review_capabilities})
    monkeypatch.setenv("CLAUDECODE", "1")
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "sess-9")
    assert run_cli(["run", "-m", "opus", "-C", str(workdir), "--wait", "hi"]) == 6
    assert calls == [1]
    captured = capsys.readouterr()
    assert captured.out.strip() == JOB
    assert "waiting inline" in captured.err
    assert "--attach waits inline" in captured.err


# --- fixes from the adversarial review ----------------------------------------

def test_wait_mine_that_never_resolves_a_job_times_out(daemon, monkeypatch, capsys):
    """C-17.3 `wait --mine --timeout` expiring with no job named is still 124."""
    daemon({"wait": lambda request: {"timeout": True}})
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "sess-1")
    assert run_cli(["wait", "--mine", "--timeout", "1"]) == 124
    assert "nothing reached a terminal state" in capsys.readouterr().err


def test_wait_timeout_holds_even_when_the_daemon_wedges(daemon, capsys):
    """C-15.4, C-17.3 --timeout is a wall-clock bound, not a per-poll one."""
    import time as _time

    def wedged(request):
        _time.sleep(5)
        return {"timeout": True}

    daemon({"wait": wedged})
    started = _time.monotonic()
    assert run_cli(["wait", JOB, "--timeout", "1"]) == 124
    assert _time.monotonic() - started < 4.5
    capsys.readouterr()


def test_a_daemon_code_outside_the_table_becomes_one(daemon, capsys, workdir):
    """C-17.3 every exit code has one meaning; 256 would reach the shell as 0."""
    daemon({"submit": lambda request: protocol.fail(request.id, 256, "boom")})
    assert run_cli(["run", "-m", "opus", "-C", str(workdir), "hi"]) == 1
    captured = capsys.readouterr()
    assert "boom" in captured.err and "256" in captured.err


def test_a_daemon_failure_numbered_zero_is_not_success(daemon, capsys, workdir):
    """C-17.3 an `ok: false` answer can never exit 0."""
    daemon({"submit": lambda request: protocol.fail(request.id, 0, "refused")})
    assert run_cli(["run", "-m", "opus", "-C", str(workdir), "hi"]) == 1
    capsys.readouterr()


@pytest.mark.parametrize("body", [b"[1, 2, 3]\n", b'"a string"\n', b"null\n",
                                  b'{"v": 1, "ok": false, "error": 7}\n',
                                  b'{"v": "password=SECRET7-left", "ok": true}\n'])
def test_a_wrong_shaped_response_is_exit_one(daemon, capsys, workdir, body):
    """C-16.1 valid JSON of the wrong shape is an exit code, not a traceback."""
    server = daemon({"submit": lambda request: body})
    assert run_cli(["run", "-m", "opus", "-C", str(workdir), "hi"]) == 1
    err = capsys.readouterr().err
    assert "malformed response" in err
    assert "SECRET7-left" not in err and "sending the same submission again" in err
    submits = [request for request in server.requests if request.op == "submit"]
    assert len(submits) == 2 and submits[0].args == submits[1].args
    assert "outcome unknown" in err and submits[0].args["request_id"] in err
    assert "--request-id" in err


def test_a_response_from_another_protocol_version_is_refused(daemon, capsys, workdir):
    """C-16.1 the version is part of the wire contract in both directions."""
    daemon({"submit": lambda request: b'{"v": 2, "ok": true, "result": {}}\n'})
    assert run_cli(["run", "-m", "opus", "-C", str(workdir), "hi"]) == 1
    assert "protocol version 2" in capsys.readouterr().err


def test_an_unclosed_response_line_does_not_hang(daemon, capsys, workdir):
    """C-16.1 a peer that never sends a newline is bounded by the timeout."""
    daemon({"submit": lambda request: b'{"v": 1, "ok": true'})   # no newline
    import time as _time
    started = _time.monotonic()
    assert run_cli(["run", "-m", "opus", "-C", str(workdir), "hi"]) == 1
    assert _time.monotonic() - started < 30
    capsys.readouterr()


def test_a_request_id_can_never_name_a_path(daemon, root, workdir, capsys):
    """C-2.1, C-1.5: path-like keys stage only under a hashed inbox filename."""
    server = daemon({"submit": submit_ok, "wait": lambda request: terminal("succeeded", rc=0)})
    victim = root / "victim.md"
    victim.write_text("do not truncate me\n")
    assert run_cli(["run", "-m", "opus", "-C", str(workdir), "-d",
                    "--request-id", "../victim", "hi"]) == 0
    assert victim.read_text() == "do not truncate me\n"
    staged = list((root / "inbox").glob("*.md"))
    assert len(staged) == 1 and staged[0].parent == root / "inbox"
    assert server.args("submit")["request_id"] == "../victim"
    capsys.readouterr()


@pytest.mark.parametrize("identity", ("Caller-ID_09", "a" * 128))
def test_the_request_id_reaches_the_wire_unchanged(daemon, root, workdir, capsys, identity):
    """C-1.5 a valid caller id is unchanged in both wire fields."""
    server = daemon({"submit": submit_ok})
    assert run_cli(["run", "-m", "opus", "-C", str(workdir), "-d",
                    "--request-id", identity, "hi"]) == 0
    assert server.args("submit")["request_id"] == identity
    assert next(request.id for request in server.requests if request.op == "submit") == identity
    capsys.readouterr()


@pytest.mark.parametrize("identity", [
    "Caller:ID_09", "/victim", "folder/file", "folder\\file", "clé:résumé / 1",
])
def test_submission_request_id_is_separate_from_correlation_id(
        daemon, root, workdir, capsys, identity):
    """C-6.2: caller keys keep punctuation/Unicode while wire ids stay safe."""
    server = daemon({"submit": submit_ok})
    assert run_cli(["run", "-m", "opus", "-C", str(workdir), "-d",
                    "--request-id", identity, "hi"]) == 0
    request = next(request for request in server.requests if request.op == "submit")
    assert request.args["request_id"] == identity
    assert request.id and protocol.correlation_id(request.id) == request.id
    assert request.id != identity
    assert len(list((root / "inbox").glob("*.md"))) == 1
    capsys.readouterr()


@pytest.mark.parametrize("argv", [
    ["run", "-m", "opus", "hello"],
    ["resume", JOB],
    ["handoff", "--last", "--to", "astra"],
])
@pytest.mark.parametrize("identity", ["Caller:ID_09", "../victim", "clé:résumé / 1"])
def test_submission_commands_accept_opaque_request_ids(argv, identity):
    """C-6.2: run, resume and handoff share the submission-key rule."""
    parsed = cli.build_parser().parse_args([*argv, "--request-id", identity])
    assert parsed.request_id == identity


@pytest.mark.parametrize("second_prompt", ["first prompt", "different prompt"])
def test_pending_submission_prompts_never_overwrite_each_other(root, second_prompt):
    """C-6.2: repeated request ids preserve both inputs until digest comparison."""
    first = cli.stage_prompt("first prompt", "same-request", root)
    second = cli.stage_prompt(second_prompt, "same-request", root)
    # The first CLI can still be waiting for the daemon to read this path.
    assert first != second
    assert first.read_text() == "first prompt\n"
    assert second.read_text() == second_prompt + "\n"
    assert first.stat().st_mode & 0o777 == second.stat().st_mode & 0o777 == 0o600


@pytest.mark.parametrize("argv", [
    ["run", "-m", "opus", "hello"],
    ["resume", JOB],
    ["handoff", "--last", "--to", "astra"],
])
@pytest.mark.parametrize("identity", ["", "x" * 129,
                                      "password=SECRET7-left", "ghp_" + "A" * 36])
def test_invalid_request_ids_are_rejected_without_truncation(
        argv, identity, root, monkeypatch, capsys):
    """C-1.5, C-6.2: invalid caller ids cannot silently alias a different request."""
    def no_transport(*args, **kwargs):
        pytest.fail("invalid identity reached the daemon")

    monkeypatch.setattr(cli, "_client", no_transport)
    assert run_cli([*argv, "--request-id", identity]) == 2
    err = capsys.readouterr().err
    assert "--request-id" in err
    assert "SECRET7-left" not in err and "ghp_" + "A" * 36 not in err
    assert not (root / "inbox").exists()


def test_a_relative_out_path_is_resolved_for_the_daemon(daemon, workdir, monkeypatch,
                                                        capsys):
    """C-6.1 the daemon writes -o, and its cwd is not the caller's."""
    server = daemon({"submit": submit_ok})
    monkeypatch.chdir(workdir)
    assert run_cli(["run", "-m", "opus", "-C", str(workdir), "-d", "-o", "out.md",
                    "hi"]) == 0
    assert server.args("submit")["out_path"] == str(workdir / "out.md")
    capsys.readouterr()


def test_an_unambiguous_outcome_class_supplies_the_exit_code(capsys):
    """C-17.3 the job's rc rules when it is in the table; the class fills the gap.

    A provider rc outside the table, or none at all, would otherwise collapse to
    1 and lose the two classes that name exactly one code.
    """
    assert cli.exit_for_job({"job_id": JOB, "state": "failed", "rc": 127,
                             "outcome_class": "cli-too-old"}) == 6
    assert cli.exit_for_job({"job_id": JOB, "state": "failed", "rc": None,
                             "outcome_class": "auth-dead"}) == 5
    # The rc wins whenever it is one of the table's codes (C-17.3).
    assert cli.exit_for_job({"job_id": JOB, "state": "failed", "rc": 1,
                             "outcome_class": "auth-dead"}) == 1
    # `limited` is 3 or 4 depending on the pin, so only the daemon can say.
    assert cli.exit_for_job({"job_id": JOB, "state": "failed", "rc": 3,
                             "outcome_class": "limited"}) == 3
    assert cli.exit_for_job({"job_id": JOB, "state": "failed", "rc": 99,
                             "outcome_class": "limited"}) == 1
    assert cli.exit_for_job({"job_id": JOB, "state": "succeeded", "rc": 0,
                             "outcome_class": "ok"}) == 0
    capsys.readouterr()


def test_show_json_with_out_is_a_usage_error(daemon, capsys):
    """C-17.1 --json is the metadata object; it cannot also stream an artifact."""
    daemon({"show": lambda request: {"job_id": JOB, "state": "succeeded"}})
    assert run_cli(["runs", "show", JOB, "--out", "--json"]) == 2
    captured = capsys.readouterr()
    result = json.loads(captured.out)
    assert result["ok"] is False and result["code"] == 2
    assert result["fix"] == "run them separately: `runs show <id> --json` and `runs show <id> --out`"
    assert "cannot also stream" in result["message"] and result["message"] in captured.err


def test_resume_without_a_job_id_is_an_operational_error(daemon, root, capsys):
    """C-17.3 an empty job id on stdout would be a lie about what was created."""
    daemon({"show": lambda request: {"job_id": JOB, "workdir": str(root)},
            "submit": lambda request: {"created": False}})
    assert run_cli(["resume", JOB]) == 1
    captured = capsys.readouterr()
    assert captured.out == "" and "returned no job id" in captured.err


def test_formatters_survive_numbers_that_are_not_numbers(capsys):
    """C-17.4 a scalar of the wrong type renders, it does not raise."""
    table = cli.format_runs([{"job_id": JOB, "state": "succeeded", "rc": "0",
                              "out_bytes": "lots", "duration_s": "a while"}])
    assert JOB in table
    status = cli.format_status({
        "lanes": [{"lane_id": "codex-1", "in_flight": "two"}],
        "readings": [{"lane_id": "codex-1", "window": "five_hour",
                      "utilization": "high", "label": "provider"}]})
    assert "codex-1" in status and "?" in status
    capsys.readouterr()


def test_the_offline_banner_is_prose_on_stderr(root, capsys):
    """C-17.4 stdout carries the table; the offline banner is prose."""
    from test_offline import build_store
    build_store(root)
    assert run_cli(["status"]) == 0
    captured = capsys.readouterr()
    assert "offline" in captured.err and "offline" not in captured.out


def test_wait_ignores_jobs_the_caller_did_not_ask_about(daemon, capsys):
    """C-17.3 a daemon that names another job cannot change this call's exit code."""
    other = "20260905-999999-not-mine"
    daemon({"wait": lambda request: {"jobs": {
        JOB: {"job_id": JOB, "state": "succeeded", "rc": 0},
        other: {"job_id": other, "state": "failed", "rc": 7}}}})
    assert run_cli(["wait", JOB]) == 0
    captured = capsys.readouterr().err
    assert JOB in captured and other not in captured


def test_wait_mine_does_adopt_what_the_daemon_names(daemon, monkeypatch, capsys):
    """C-17.1 `--mine` is a resolver: the daemon decides which jobs are in scope."""
    other = "20260905-999999-mine-too"
    daemon({"wait": lambda request: {"jobs": {
        other: {"job_id": other, "state": "failed", "rc": 7}}}})
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "sess-1")
    assert run_cli(["wait", "--mine"]) == 7
    assert other in capsys.readouterr().err


def test_wait_backs_off_when_the_long_poll_returns_at_once(daemon, capsys):
    """C-15.4, C-16.4 an immediate long poll must not become a five-per-second loop."""
    import time as _time
    calls: list[float] = []

    def poll(request):
        calls.append(_time.monotonic())
        return {"timeout": True}

    daemon({"wait": poll})
    assert run_cli(["wait", JOB, "--timeout", "2"]) == 124
    assert len(calls) <= 6, f"{len(calls)} polls in two seconds"
    gaps = [b - a for a, b in zip(calls, calls[1:])]
    assert gaps == sorted(gaps)              # each pause is at least the last
    capsys.readouterr()


def test_resume_carries_the_source_routing_and_its_lane(daemon, root, capsys):
    """C-6.1, C-12.1 a resume keeps the source job's routing and its own lane."""
    server = daemon({
        "show": lambda request: {
            "job_id": JOB, "workdir": str(root), "sandbox": "workspace-write",
            "task": "build", "tier": "hard", "pinned_model": "astra",
            "exclusions": ["a@b.c"], "accepted_attempt_id": f"{JOB}/a2",
            "attempts": [{"attempt_id": f"{JOB}/a1", "lane_id": "codex-1"},
                         {"attempt_id": f"{JOB}/a2", "lane_id": "codex-9"}]},
        "submit": submit_ok})
    assert run_cli(["resume", JOB]) == 0
    args = server.args("submit")
    assert args["pinned_lane"] == "codex-9"          # the accepted attempt's lane
    assert args["task"] == "build" and args["tier"] == "hard"
    assert args["pinned_model"] == "astra" and args["exclusions"] == ["a@b.c"]
    assert args["sandbox"] == "workspace-write"
    capsys.readouterr()


def test_resume_unwraps_daemon_show_and_keeps_actual_workspace(daemon, root, capsys):
    """C-12.3/4: the real show envelope must resume the source lane and worktree."""
    server = daemon({
        "show": lambda request: {
            "job": {"job_id": JOB, "workdir": str(root / "source"),
                    "worktree": str(root / "allocated"), "sandbox": "workspace-write",
                    "state": "cancelled", "task": "build", "tier": "hard",
                    "exclusions": '["excluded@example.com"]',
                    "accepted_attempt_id": f"{JOB}/a2"},
            "attempts": [{"attempt_id": f"{JOB}/a1", "lane_id": "codex-1"},
                         {"attempt_id": f"{JOB}/a2", "lane_id": "codex-9"}]},
        "submit": submit_ok})
    assert run_cli(["resume", JOB]) == 0
    args = server.args("submit")
    assert args["workdir"] == str(root / "allocated")
    assert args["pinned_lane"] == "codex-9"
    assert args["sandbox"] == "workspace-write"
    assert args["exclusions"] == ["excluded@example.com"]
    assert args["parent_job_id"] == JOB and args["independent"] is True
    capsys.readouterr()


@pytest.mark.parametrize("envelope", [False, True])
def test_resume_never_inherits_unmeasured_reserve_authorization(daemon, root, envelope):
    source = {"job_id": JOB, "workdir": str(root), "sandbox": "read-only",
              "pinned_model": "fable", "pinned_lane": "claude-1",
              "unmeasured_reserve_reason": "Authorized only for the previous job."}
    server = daemon({"show": lambda request: {"job": source} if envelope else source,
                     "submit": submit_ok})
    assert run_cli(["resume", JOB]) == 0
    assert server.args("submit")["pinned_model"] == "fable"
    assert server.args("submit")["pinned_lane"] == "claude-1"
    assert server.args("submit")["unmeasured_reserve_reason"] is None


def test_resume_falls_back_to_the_job_rows_lane(daemon, root, capsys):
    """C-12.1 the lane may arrive on the job row instead of an attempt."""
    server = daemon({"show": lambda request: {"job_id": JOB, "workdir": str(root),
                                              "lane_id": "claude-3"},
                     "submit": submit_ok})
    assert run_cli(["resume", JOB]) == 0
    assert server.args("submit")["pinned_lane"] == "claude-3"
    capsys.readouterr()


def test_a_lane_id_that_is_not_a_string_still_renders(capsys):
    """C-16.2 a daemon field of the wrong type must not be used as a raw dict key."""
    table = cli.format_status({
        "lanes": [{"lane_id": ["odd"], "provider": "codex"}],
        "readings": [{"lane_id": ["odd"], "window": "five_hour",
                      "utilization": 0.5, "label": "provider"}]})
    assert "50%" in table
    capsys.readouterr()


def test_an_identity_mismatch_names_the_rendering_trap(root, capsys, workdir, monkeypatch):
    """C-5.3 a start time that differs is reported with why, not just as dead.

    The recorded value is rendered by whoever wrote it, so a mismatch is either
    a reused pid or two sides rendering `lstart` in different locales; the
    message has to let a reader tell those apart.
    """
    from subfleet import client as client_module
    monkeypatch.setattr(client_module, "proc_status", lambda pid: ("S", "Sun Oct 11 00:00:00 2026"))
    (root / "daemon.lock").write_text(json.dumps(
        {"pid": os.getpid(), "proc_start": "Sat Jan  1 00:00:00 2000"}))
    assert run_cli(["run", "-m", "opus", "-C", str(workdir), "hi"]) == 69
    captured = capsys.readouterr().err
    assert "not 'Sat Jan  1 00:00:00 2000' as recorded" in captured
    assert "LC_ALL=C and TZ=UTC" in captured


@pytest.mark.parametrize("json_flag", [[], ["--json"]])
def test_run_against_a_daemon_older_than_policy_sandboxes_says_restart(daemon, root, capsys, workdir, json_flag):
    """Review of d261: a daemon that cannot read `policy` is a version signal."""
    daemon({"submit": lambda request: protocol.fail(request.id, Exit.INVALID_INPUT,
                                                    "'policy' is not a valid Sandbox")})
    assert run_cli(["run", "--dry-run", "--task", "build", "--tier", "standard", "-C", str(workdir),
                    "-p", __file__, *json_flag]) == 69
    captured = capsys.readouterr()
    fix = "subfleet daemon stop && subfleet daemon start"
    assert f"  fix: {fix}" in captured.err.splitlines()
    if json_flag:
        result = json.loads(captured.out)
        assert result["ok"] is False and result["code"] == 69 and result["fix"] == fix
    else:
        assert captured.out == ""


# --- a daemon at its connection cap (C-16.1) ----------------------------------

def busy(request=None) -> bytes:
    """The daemon's own answer to a connection past its cap, sent before it reads
    the request."""
    from subfleet.daemon import busy_answer
    return busy_answer("the daemon is serving 512 connections")


def busy_then(answer, times: int):
    """A handler that answers busy `times` times, then as `answer` does."""
    calls = []

    def handler(request):
        calls.append(request)
        return busy() if len(calls) <= times else answer(request)
    handler.calls = calls
    return handler


def test_wait_asks_again_while_the_daemon_is_busy(daemon, capsys):
    """Review of the descriptor hotfix, F8: one busy answer (exit 69, "try again
    shortly") ended `wait` with 69 while the job ran on. It asks again, backing off."""
    poll = busy_then(lambda request: terminal("succeeded", rc=0), 3)
    daemon({"wait": poll})
    assert run_cli(["wait", JOB, "--timeout", "60"]) == 0
    assert len(poll.calls) == 4
    capsys.readouterr()


def test_kill_wait_asks_again_while_the_daemon_is_busy(daemon, capsys):
    """F8: `kill --wait` waits through `wait_jobs` too."""
    poll = busy_then(lambda request: terminal("cancelled"), 2)
    daemon({"kill": lambda request: {"status": "cancel requested"}, "wait": poll})
    assert run_cli(["kill", JOB, "--wait", "--timeout", "60"]) == 130
    assert len(poll.calls) == 3
    capsys.readouterr()


def test_a_daemon_busy_to_the_end_is_a_wait_timeout(daemon, capsys):
    """F8: the retries stay inside `--timeout`, which ends in 124 as a timeout does,
    and says the daemon was busy."""
    import time as _time
    poll = busy_then(lambda request: terminal(), 10**6)
    daemon({"wait": poll})
    started = _time.monotonic()
    assert run_cli(["wait", JOB, "--timeout", "2"]) == 124
    assert _time.monotonic() - started < 5
    # `Client.call` asks again in the first half of each poll's budget (C-16.7), 50 ms
    # doubling, and the loop again after it: backed off, a few dozen tries, not a spin.
    assert 2 <= len(poll.calls) <= 40, len(poll.calls)
    err = capsys.readouterr().err
    assert "still busy" in err and "not known to have ended" in err   # it never said more


def test_wait_still_ends_on_other_refusals(daemon, capsys):
    """Only the busy answer is asked again: any other refusal ends `wait` with its code."""
    daemon({"wait": lambda request: protocol.fail(request.id, Exit.INVALID_INPUT, "no such job")})
    assert run_cli(["wait", JOB, "--timeout", "60"]) == 2
    assert "no such job" in capsys.readouterr().err


class GateClient(cli.Client):
    """`gate.start` hands out a gate; `gate.poll` answers busy `busy` times first.
    Each send is scripted below `Client.call`, whose busy retry (C-16.7) runs."""

    def __init__(self, busy: int):
        super().__init__(Path("/nonexistent-gate-root"))
        self.busy, self.polls, self.budgets = busy, 0, []

    def _call_once(self, op, args, *, request_id, timeout, stated):
        from subfleet.client import DaemonError
        if op == "capabilities":
            return {"capabilities": [protocol.REVIEW_FAMILY_CAPABILITY]}
        if op == "gate.start":
            return {"gate_id": "gate-1", "job_id": "job-1", "code": None}
        self.polls += 1
        self.budgets.append(timeout)
        if self.polls <= self.busy:
            raise DaemonError(69, "the daemon is serving 512 connections", "try again shortly")
        return {"gate_id": "gate-1", "status": "agreement", "code": 0}


def gate_args(tmp_path):
    import hashlib
    plan = tmp_path / "plan.md"
    plan.write_text("A plan.\n")
    return cli.build_parser().parse_args(["gate", "plan", str(plan), "--peer", "astra", "--main-approve",
                                          "--expect-sha256", hashlib.sha256(plan.read_bytes()).hexdigest()])


@pytest.fixture
def unmanaged(monkeypatch):
    from subfleet.gate import cli as gate_cli
    for key in gate_cli.MANAGED:
        monkeypatch.delenv(key, raising=False)
    return gate_cli


def test_gate_polls_through_a_busy_daemon(unmanaged, tmp_path, capsys):
    """F8: one busy answer to `gate.poll` ended `subfleet gate` with exit 1 while the
    gate carried on in the daemon; it asks again."""
    client = GateClient(busy=3)
    assert unmanaged.run(gate_args(tmp_path), client=client, root=tmp_path, poll_interval=0) == 0
    assert client.polls == 4
    assert "agreement" in capsys.readouterr().out


def test_gate_gives_up_on_a_daemon_busy_past_the_poll_timeout(unmanaged, tmp_path, monkeypatch, capsys):
    """F8, C-16.7: asked again while one poll may take and then for the restart window,
    then exit 1 with the reason."""
    from subfleet import client as client_module
    monkeypatch.setattr(unmanaged, "POLL_TIMEOUT_S", 1.0)
    monkeypatch.setattr(client_module, "RESTART_WINDOW_S", 1.0)
    client = GateClient(busy=10**6)
    assert unmanaged.run(gate_args(tmp_path), client=client, root=tmp_path, poll_interval=0) == 1
    assert 2 <= client.polls <= 24
    assert "serving 512 connections" in capsys.readouterr().err


@pytest.fixture
def poll_clock(monkeypatch):
    """A poll-only clock, for the gate and the client's busy retry: advancing it
    never affects sockets or fixture threads. The busy backoff takes its full
    length (no random shortening), so the sleeps are exact."""
    from types import SimpleNamespace
    from subfleet import client as client_module
    from subfleet.gate import cli as gate_cli

    clock = SimpleNamespace(now=0.0, sleeps=[])

    def sleep(seconds):
        clock.sleeps.append(seconds)
        clock.now += seconds

    monkeypatch.setattr(gate_cli, "time", SimpleNamespace(monotonic=lambda: clock.now, sleep=sleep))
    monkeypatch.setattr(client_module, "_clock", lambda: clock.now)
    monkeypatch.setattr(client_module, "_sleep", sleep)
    monkeypatch.setattr(client_module, "random", SimpleNamespace(random=lambda: 0.0))
    return clock


@pytest.mark.parametrize("command,timeout,busies,expected", [
    ("wait", 60, 3, 0), ("kill", 60, 3, 130),
    ("wait", 1, 10**6, 124), ("kill", 1, 10**6, 124),
])
def test_wait_busy_backoff_and_deadline_without_a_listener(
        root, unmanaged, monkeypatch, poll_clock, capsys, command, timeout, busies, expected):
    """C-16.7/F8: both wait entry points go on asking a daemon still busy after a
    call, backing off, within their original deadline."""
    from types import SimpleNamespace
    from subfleet.client import DaemonError

    calls = []

    def call(op, args, **kwargs):
        calls.append(op)
        if op == "kill":
            return {"status": "cancel requested"}
        assert kwargs["timeout"] <= timeout - poll_clock.now
        if calls.count("wait") <= busies:
            raise DaemonError(69, "busy", "try again shortly")
        return terminal("cancelled" if command == "kill" else "succeeded", rc=0)

    # `kill` goes through `call_settled` (C-16.3); its answer here is never lost.
    monkeypatch.setattr(cli, "_client", lambda *args, **kwargs: SimpleNamespace(
        call=call, call_settled=lambda op, args, **kwargs: call(op, args, **kwargs)))
    monkeypatch.setattr(cli, "time", unmanaged.time)
    argv = [command, JOB, "--timeout", str(timeout)]
    if command == "kill":
        argv.append("--wait")
    assert run_cli(argv) == expected
    assert calls.count("kill") == (1 if command == "kill" else 0)
    if timeout == 1:           # busy to the end: every pause fits in what is left
        assert calls.count("wait") == 5
        assert poll_clock.sleeps == pytest.approx([0.05, 0.1, 0.2, 0.4, 0.25])
    else:
        assert calls.count("wait") == 4 and poll_clock.sleeps == [0.05, 0.1, 0.2]
    assert poll_clock.now <= timeout
    capsys.readouterr()


def test_daemon_busy_status_without_a_listener(root, monkeypatch, capsys):
    """C-16.7/F9: a refusal proves reachability in both text and JSON output."""
    from subfleet.client import DaemonError

    def call(self, op, args, **kwargs):
        assert op == "daemon.status"
        raise DaemonError(69, "the daemon is busy", "try again shortly")

    monkeypatch.setattr(cli.Client, "call", call)
    assert run_cli(["daemon", "status"]) == 0
    captured = capsys.readouterr()
    assert "ping        busy" in captured.out
    assert "try again shortly" in captured.err
    assert run_cli(["daemon", "status", "--json"]) == 0
    status = json.loads(capsys.readouterr().out)
    assert status["ping"] is True and status["busy"] is True


def test_gate_busy_retries_share_one_poll_budget(unmanaged, monkeypatch, poll_clock):
    """C-16.7/F8: the poll is one `Client.call`, whose busy retries use time from this
    poll's budget, not a fresh transport timeout each."""
    monkeypatch.setattr(unmanaged, "POLL_TIMEOUT_S", 2.0)
    client = GateClient(busy=2)
    assert unmanaged._poll(client, "gate-1")["code"] == 0
    assert client.budgets == pytest.approx([2.0, 1.95, 1.85])
    assert poll_clock.sleeps == [0.05, 0.1]


def test_gate_busy_deadline_prevents_an_extra_poll(unmanaged, monkeypatch, poll_clock):
    """C-16.7/F8: a retry starts only in the first half of the poll's budget, so one
    the daemon reads still has half the budget to answer; a pause past that half
    starts no other request, and the busy answer is reported."""
    from subfleet.client import DaemonError

    monkeypatch.setattr(unmanaged, "POLL_TIMEOUT_S", 1.0)
    client = GateClient(busy=10**6)
    with pytest.raises(DaemonError, match="serving 512 connections"):
        unmanaged._poll(client, "gate-1")
    assert client.polls == 4                                      # at 0, .05, .15, .35 s
    assert poll_clock.now == pytest.approx(.35) and poll_clock.now <= .5
    assert poll_clock.sleeps == pytest.approx([0.05, 0.1, 0.2])


def test_daemon_status_reads_a_busy_answer_as_running(daemon, capsys):
    """Review of the descriptor hotfix, F9: a daemon that answers busy is running;
    `daemon status` said "ping unreachable" and exited 69."""
    daemon({"daemon.status": busy})
    assert run_cli(["daemon", "status"]) == 0
    captured = capsys.readouterr()
    assert "ping        busy" in captured.out and "try again shortly" in captured.err
    assert run_cli(["daemon", "status", "--json"]) == 0
    status = json.loads(capsys.readouterr().out)
    assert status["ping"] is True and status["busy"] is True and "512" in status["detail"]


def test_daemon_status_shows_the_connections(daemon, capsys):
    """F9, C-16.6, C-16.7: `daemon.status` reports the connections held against the
    cap, those answered busy, closed idle and dropped, and the descriptors;
    `daemon status` shows them."""
    daemon({"daemon.status": lambda request: {"descriptors": {
        "connections": 3, "max_connections": 512, "refused": 7, "idle_closed": 2, "abandoned": 1,
        "open": 40, "soft_limit": 65536, "hard_limit": None, "live_turns": 1}}})
    assert run_cli(["daemon", "status"]) == 0
    out = capsys.readouterr().out
    assert "connections 3 of 512 held, 7 refused busy, 2 closed idle, 1 dropped for departed clients" in out
    assert "descriptors 40 open of 65536, 1 turns running" in out
    assert run_cli(["daemon", "status", "--json"]) == 0
    status = json.loads(capsys.readouterr().out)
    assert status["busy"] is False and status["descriptors"]["refused"] == 7


def test_c16_3_runs_request_id_finds_the_job_offline_too(root, capsys):
    """C-16.3, C-17.5: `runs --request-id` answers from the store when no daemon is up,
    whatever `--last` would have cut off."""
    import sqlite3
    from test_offline import build_store
    build_store(root)
    with sqlite3.connect(root / "state.sqlite3") as db:
        job_id, request_id = db.execute(
            "SELECT job_id, request_id FROM jobs ORDER BY created_at LIMIT 1").fetchone()
    assert run_cli(["runs", "--request-id", request_id, "--last", "1", "--json"]) == 0
    rows = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert [row["job_id"] for row in rows] == [job_id]
    assert run_cli(["runs", "--request-id", "no-such-request", "--json"]) == 0
    assert capsys.readouterr().out == ""


@pytest.mark.parametrize('model', ['sol61', 'luna'])
def test_d_sh1_cli_accepts_new_policy_models(daemon, capsys, model):
    server = daemon({'submit': submit_ok})
    assert run_cli(['run', '-m', model, '-d', 'run tests']) == 0
    assert server.args('submit')['pinned_model'] == model


@pytest.mark.parametrize('flag,value', [('--needs-shell', True), ('--no-needs-shell', False), (None, None)])
def test_d_sh1_shell_requirement_is_tri_state(daemon, flag, value):
    server = daemon({'submit': submit_ok})
    assert run_cli(['run', '-m', 'astra', '-d', *([flag] if flag else []), 'run tests']) == 0
    assert server.args('submit')['needs_shell'] is value


def test_every_shipped_policy_model_is_pinnable():
    from subfleet.policy import DEFAULT_POLICY_PATH, load_policy
    parser = cli.build_parser()
    for model in load_policy(DEFAULT_POLICY_PATH)['models']:
        assert parser.parse_args(['run', '-m', model, 'task']).m == model
    assert {'sol61', 'luna'} <= set(load_policy(DEFAULT_POLICY_PATH)['models'])


def test_daemon_is_authority_for_custom_policy_model(daemon):
    server = daemon({'submit': submit_ok})
    assert run_cli(['run', '-m', 'custom-policy-model', '-d', 'task']) == 0
    assert server.args('submit')['pinned_model'] == 'custom-policy-model'


def test_batch_accepts_shell_override_and_policy_models(tmp_path):
    path = tmp_path / 'jobs.toml'
    path.write_text('[defaults]\nmodel="luna"\nneeds_shell=true\n[[jobs]]\nprompt_text="review"\nneeds_shell=false\n')
    _, defaults, jobs = cli.load_batch(path)
    assert defaults['m'] == 'luna' and defaults['needs_shell'] is True
    assert jobs[0]['needs_shell'] is False


def test_kill_sends_requesting_session_and_reason(daemon, monkeypatch, capsys):
    """D-KILL1: the client supplies its session and optional explanation."""
    monkeypatch.setattr(cli, "session_id", lambda: "requesting-session")
    server = daemon({"kill": lambda request: {"status": "cancel requested"}})
    assert run_cli(["kill", JOB, "--reason", "operator hold cleanup"]) == 0
    assert server.args("kill")["session_id"] == "requesting-session"
    assert server.args("kill")["reason"] == "operator hold cleanup"
    capsys.readouterr()


# C-17.9: readers must finish even when the producer keeps its descriptor open.
# Closing the writer in finally also frees an intentionally regressed reader.
def bounded_stdin_call(argv, stream, close_writer, monkeypatch):
    monkeypatch.setattr(cli.sys, "stdin", stream)
    monkeypatch.setenv("SUBFLEET_PING_STDIN_WAIT_S", "0.05")
    results, errors = [], []

    def invoke():
        try:
            results.append(run_cli(argv))
        except BaseException as exc:
            errors.append(exc)

    worker = threading.Thread(target=invoke)
    started = time.monotonic()
    try:
        worker.start()
        worker.join(0.75)
        finished = not worker.is_alive()
        elapsed = time.monotonic() - started
    finally:
        close_writer()
        worker.join(5)
        stream.close()
    assert not worker.is_alive(), "stdin reader did not finish even after EOF"
    assert not errors, errors
    assert finished, "stdin read blocked while its writer stayed open"
    assert elapsed < 0.75
    return results[0]


@pytest.mark.parametrize("payload", [b"", b"partial message"])
def test_ping_open_pipe_is_bounded(daemon, monkeypatch, capsys, payload):
    """C-17.9 neither an empty pipe nor one readable byte authorizes read-to-EOF."""
    server = daemon({"ping": lambda request: {"pong": True, "version": "test"}})
    read_fd, write_fd = os.pipe()
    if payload:
        os.write(write_fd, payload)
    stream = os.fdopen(read_fd, "r")
    code = bounded_stdin_call(["ping", "--session", "sess-1"], stream,
                              lambda: os.close(write_fd), monkeypatch)
    assert code == (0 if payload else int(Exit.INVALID_INPUT))
    if payload:
        assert server.args("ping")["text"] == payload.decode()
    else:
        assert server.ops() == []
        assert "within" in capsys.readouterr().err


def test_ping_open_socket_is_bounded(daemon, monkeypatch):
    """C-17.9 a socket writer that stays open has the same bound as a pipe."""
    server = daemon({"ping": lambda request: {"pong": True}})
    reader, writer = socket.socketpair()
    stream = reader.makefile("r")
    writer.sendall(b"socket message")
    try:
        assert bounded_stdin_call(["ping"], stream, writer.close, monkeypatch) == 0
        assert server.args("ping")["text"] == "socket message"
    finally:
        reader.close()
        writer.close()


def test_suggest_open_pipe_is_bounded(daemon, monkeypatch):
    """C-17.9, C-25.7 suggest --brief - shares ping's bounded stdin reader."""
    server = daemon({"suggestion.create": lambda request: {"suggestion": {
        "suggestion_id": "sg-1", "worktree": False, "origin_conversation_id": None, "title": "T"}}})
    read_fd, write_fd = os.pipe()
    os.write(write_fd, b"a complete brief")
    assert bounded_stdin_call(["suggest", "--title", "T", "--tldr", "S", "--brief", "-"],
                              os.fdopen(read_fd, "r"), lambda: os.close(write_fd), monkeypatch) == 0
    assert server.args("suggestion.create")["brief"] == "a complete brief"


def test_ping_regular_file_is_read(daemon, monkeypatch, tmp_path):
    """C-17.9 files still supply the complete UTF-8 message."""
    server = daemon({"ping": lambda request: {"pong": True}})
    path = tmp_path / "message"
    path.write_text("the sweep finished\n")
    with path.open() as stream:
        monkeypatch.setattr(cli.sys, "stdin", stream)
        started = time.monotonic()
        assert run_cli(["ping"]) == 0
        assert time.monotonic() - started < 0.75
    assert server.args("ping")["text"] == "the sweep finished\n"


def test_ping_dev_null_keeps_release_health_check(daemon, monkeypatch):
    """C-17.9 /dev/null reaches EOF immediately and release sends a health check."""
    server = daemon({"ping": lambda request: {"pong": True, "version": "test"}})
    with open(os.devnull) as stream:
        monkeypatch.setattr(cli.sys, "stdin", stream)
        started = time.monotonic()
        assert run_cli(["ping"]) == 0
        assert time.monotonic() - started < 0.75
    assert server.args("ping")["text"] == ""


@pytest.mark.parametrize("missing", [False, True])
def test_ping_terminal_or_missing_stdin_keeps_release_health_check(daemon, monkeypatch, missing):
    """C-15.8, C-17.9 release's terminal/no-stdin health check must never read."""
    class Terminal:
        def isatty(self):
            return True

        def read(self, *args):
            pytest.fail("a terminal must never be read")

    server = daemon({"ping": lambda request: {"pong": True, "version": "test"}})
    monkeypatch.setattr(cli.sys, "stdin", None if missing else Terminal())
    assert run_cli(["ping"]) == 0
    assert server.args("ping")["text"] == ""


def test_ping_pipe_with_eof_and_memory_stream(daemon, monkeypatch):
    """C-17.9 EOF and in-memory streams read the whole message."""
    server = daemon({"ping": lambda request: {"pong": True}})
    read_fd, write_fd = os.pipe()
    os.write(write_fd, b"closed pipe\n")
    os.close(write_fd)
    with os.fdopen(read_fd, "r") as stream:
        monkeypatch.setattr(cli.sys, "stdin", stream)
        assert run_cli(["ping"]) == 0
    assert server.args("ping")["text"] == "closed pipe\n"
    monkeypatch.setattr(cli.sys, "stdin", io.StringIO("memory message"))
    assert run_cli(["ping"]) == 0
    assert server.args("ping")["text"] == "memory message"


def test_ping_closed_python_stdin_is_refused(monkeypatch, capsys):
    """C-17.9 a closed stream's isatty failure is a readable exit-2 refusal."""
    stream = io.StringIO("closed message")
    stream.close()
    monkeypatch.setattr(cli.sys, "stdin", stream)
    monkeypatch.setattr(cli, "_client", lambda args: pytest.fail("unreadable stdin must not send"))
    assert run_cli(["ping"]) == int(Exit.INVALID_INPUT)
    error = capsys.readouterr().err
    assert "ping: cannot read the message" in error
    assert "stdin could not be read" in error and "closed" in error


@pytest.mark.parametrize("value", ["inf", "-inf", "nan", "1e9", "-1", "soon"])
def test_unusable_stdin_wait_falls_back_to_default(monkeypatch, value):
    """C-17.9 a malformed or unbounded wait never reaches select."""
    monkeypatch.setenv("SUBFLEET_PING_STDIN_WAIT_S", value)
    assert cli._ping_stdin_wait_s() == cli.PING_STDIN_WAIT_S


def test_stdin_wait_can_be_overridden(monkeypatch):
    """C-17.9 the environment can accommodate a slow producer."""
    monkeypatch.setenv("SUBFLEET_PING_STDIN_WAIT_S", "7.5")
    assert cli._ping_stdin_wait_s() == 7.5


def test_ping_continuous_input_has_a_total_deadline(daemon, monkeypatch):
    """C-17.9 a trickling writer cannot extend the read forever."""
    server = daemon({"ping": lambda request: {"pong": True}})
    reader, writer = socket.socketpair()
    done = threading.Event()
    writer.settimeout(0.1)
    writer.sendall(b"x")  # Keep the first byte independent of producer scheduling.

    def produce():
        try:
            while not done.wait(0.01):
                writer.sendall(b"x")
        except OSError:
            pass

    producer = threading.Thread(target=produce)

    def finish():
        done.set()
        producer.join(1)
        writer.close()

    try:
        producer.start()
        assert bounded_stdin_call(["ping"], reader.makefile("r"), finish, monkeypatch) == 0
        assert server.args("ping")["text"].startswith("x")
    finally:
        finish()
        reader.close()
    assert not producer.is_alive()


def test_ping_character_device_with_no_eof_is_bounded(daemon, monkeypatch):
    """C-17.9 /dev/zero is readable forever; the finite read budget still applies."""
    daemon({"ping": lambda request: {"pong": True}})
    monkeypatch.setenv("SUBFLEET_PING_STDIN_WAIT_S", "0.05")
    class Device:
        def __init__(self, stream):
            self.stream = stream

        def fileno(self):
            return self.stream.fileno()

        def isatty(self):
            return False

        def read(self, *args):
            pytest.fail("an endless character device must not be read through EOF")

    with open("/dev/zero", "rb") as stream:
        monkeypatch.setattr(cli.sys, "stdin", Device(stream))
        started = time.monotonic()
        assert run_cli(["ping"]) == int(Exit.INVALID_INPUT)
        assert time.monotonic() - started < 0.75


def test_select_failure_never_falls_back_to_an_unbounded_read(monkeypatch):
    """C-17.9 a readiness failure refuses unread instead of hanging."""
    read_fd, write_fd = os.pipe()

    def broken(*args):
        raise OSError("readiness unavailable")

    try:
        with os.fdopen(read_fd, "r") as stream:
            monkeypatch.setattr(cli.select, "select", broken)
            text, reason = cli._stdin_message(stream)
            assert text is None and "readiness unavailable" in reason
    finally:
        os.close(write_fd)


@pytest.mark.parametrize("data,expected", [(b"1234", "1234"), (b"\xff", "\ufffd"), (b"12345", None)])
def test_ping_wrapped_memory_stdin_keeps_byte_bound(monkeypatch, data, expected):
    """C-17.9 finite TextIOWrapper(BytesIO) input keeps the byte cap and replacement decoding."""
    monkeypatch.setattr(cli, "STDIN_MAX_BYTES", 4)
    with io.TextIOWrapper(io.BytesIO(data)) as stream:
        text, reason = cli._stdin_message(stream)
    assert text == expected
    if expected is None:
        assert reason and "exceeds 4" in reason
    else:
        assert reason is None


def test_ping_prints_the_session_the_daemon_parked_for(daemon, capsys):
    """C-15.8, C-17.9 preserve the parked reply and daemon-selected session."""
    daemon({"ping": lambda request: {"pong": True, "session_id": "sess-1", "notice_id": -7}})
    assert run_cli(["ping", "--session", "sess-1", "hi"]) == 0
    captured = capsys.readouterr()
    assert captured.out.strip() == "parked for sess-1"
    assert "the session has no live inbox" in captured.err


def test_ping_still_renders_a_reported_delivery(daemon, capsys):
    """C-15.2 a transport's explicit delivery answer is still rendered."""
    daemon({"ping": lambda request: {"delivered": True, "name": "cli-1"}})
    assert run_cli(["ping", "--session", "sess-1", "hi"]) == 0
    assert capsys.readouterr().out.strip() == "delivered to cli-1"
