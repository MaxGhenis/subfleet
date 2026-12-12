"""C-24.4, C-26.5, C-26.8, C-27.1 to C-27.4, design D-11: the Codex turn driver.

Every frame the driver writes is checked against the schema codex-cli 0.153.3
generates for its stable app-server surface (tests/fixtures/codex/app-server-0.153.3).
"""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import Mock

import pytest

from subfleet.conversations.codex_turn import (
    ID_HOOKS, ID_INIT, ID_MODELS, ID_THREAD, ID_TURN, CodexTurn, argv, check_hooks,
)
from subfleet.conversations.turn import Image, TurnSpec
from subfleet.guard.preflight import HOOK_KEY
from subfleet.launch_env import codex_shell_args
from tests.schema_check import errors

SCHEMAS = Path(__file__).resolve().parents[1] / "fixtures" / "codex" / "app-server-0.153.3"
CLIENT_REQUEST = json.loads((SCHEMAS / "ClientRequest.json").read_text())
CLIENT_NOTIFICATION = json.loads((SCHEMAS / "ClientNotification.json").read_text())
RESPONSES = {
    "item/commandExecution/requestApproval": "CommandExecutionRequestApprovalResponse.json",
    "item/fileChange/requestApproval": "FileChangeRequestApprovalResponse.json",
    "item/permissions/requestApproval": "PermissionsRequestApprovalResponse.json",
    "item/tool/requestUserInput": "ToolRequestUserInputResponse.json",
    "mcpServer/elicitation/request": "McpServerElicitationRequestResponse.json",
}
MID = "5b8e5c3a-0000-4000-8000-000000000001"
CWD = "/Users/max/repo"
HASH = "sha256:" + "a" * 64
SPEND = {
    "apiKeySpendLimitExceeded": "Your API key has reached its spend limit.",
    "projectSpendLimitExceeded": "Your API project has reached its spend limit.",
    "organizationSpendLimitExceeded": "Your API organization has reached its spend limit.",
}
ERROR_PATHS = ("completed", "error-then-idle", "turn-start", "turn-start-data")


def spec(**kw):
    base = dict(provider="codex", message_id=MID, text="add a test", model_id="gpt-6-astra", permission="ask",
                native_session_id=None, effort="high", cwd=CWD, guard_hash=HASH)
    base.update(kw)
    return TurnSpec(**base)


def check_frames(step, methods_by_request=None):
    for frame in step.frames:
        if frame.op != "write":
            continue
        body = json.loads(frame.line)
        if "method" in body and "id" in body:
            problems = errors(body, CLIENT_REQUEST, CLIENT_REQUEST)
        elif "method" in body:
            problems = errors(body, CLIENT_NOTIFICATION, CLIENT_NOTIFICATION)
        else:
            method = (methods_by_request or {}).get(str(body["id"]))
            if "error" in body:
                problems = [] if isinstance(body["error"].get("code"), int) else ["error without code"]
            else:
                schema = json.loads((SCHEMAS / RESPONSES[method]).read_text())
                problems = errors(body["result"], schema, schema)
        assert not problems, (frame.tag, problems)


def hooks_ok(cwd=CWD, **guard):
    entry = {"key": HOOK_KEY, "enabled": True, "trustStatus": "trusted", "currentHash": HASH, **guard}
    return {"data": [{"cwd": cwd, "hooks": [entry], "warnings": [], "errors": []}]}


MODELS = {"data": [{"id": "gpt-6-astra", "model": "gpt-6-astra", "supportedReasoningEfforts": [
    {"reasoningEffort": "high", "description": ""}, {"reasoningEffort": "ultra", "description": ""}],
    "serviceTiers": [{"id": "priority", "name": "Fast", "description": ""}]}]}


def resp(rid, result=None, error=None):
    return json.dumps({"id": rid, **({"error": error} if error else {"result": result})})


def note(method, **params):
    return json.dumps({"method": method, "params": params})


def to_thread(turn):
    """Drive a fresh turn through initialize and both checks; return the thread step."""
    check_frames(turn.start())
    step = turn.feed(resp(ID_INIT, {"userAgent": "x"}), 0)
    assert [f.tag for f in step.frames] == ["initialized", "hooks", "models"]
    check_frames(step)
    assert turn.feed(resp(ID_HOOKS, hooks_ok()), 1).frames == []
    step = turn.feed(resp(ID_MODELS, MODELS), 2)
    check_frames(step)
    return step


def to_running(turn, thread_id="thr-1"):
    step = to_thread(turn)
    assert json.loads(step.frames[0].line)["method"] == "thread/start"
    step = turn.feed(resp(ID_THREAD, {"thread": {"id": thread_id, "status": {"type": "idle"}}, "model": "gpt-6-astra",
                                      "reasoningEffort": "high", "approvalPolicy": "on-request", "sandbox": {}}), 3)
    check_frames(step)
    body = json.loads(step.frames[0].line)
    assert body["method"] == "turn/start" and body["params"]["clientUserMessageId"] == MID
    ack = turn.feed(resp(ID_TURN, {"turn": {"id": "turn-1", "status": "inProgress", "items": []}}), 4)
    assert turn.accepted and ack.events[0].kind == "accepted"
    return body


def complete_failed_turn(turn, error, *, prior_error=None):
    to_running(turn)
    if prior_error is not None:
        turn.feed(note("error", threadId="thr-1", turnId="turn-1", **prior_error), 39)
    return turn.feed(note("turn/completed", threadId="thr-1", turn={
        "id": "turn-1", "status": "failed", "items": [], "error": error}), 40)


def _fail_turn(kind, message, path):
    turn = CodexTurn(spec())
    error = {"message": message, "codexErrorInfo": kind}
    if path == "completed":
        return complete_failed_turn(turn, error).outcome, []
    if path.startswith("turn-start"):
        to_thread(turn)
        turn.feed(resp(ID_THREAD, {"thread": {"id": "thr-1", "status": {"type": "idle"}},
                                   "model": "gpt-6-astra"}), 3)
        # JSONRPCError.json permits arbitrary error.data. This payload is synthetic.
        if path == "turn-start-data":
            error = {"message": message, "data": {"codexErrorInfo": kind}}
        return turn.feed(resp(ID_TURN, error={"code": -32000, **error}), 4).outcome, []
    to_running(turn)
    step = turn.feed(note("error", threadId="thr-1", turnId="turn-1", willRetry=False, error=error), 10)
    turn.feed(note("thread/status/changed", threadId="thr-1", status={"type": "idle"}), 11)
    return turn.settle_idle().outcome, step.events


def test_argv_requires_the_verified_override():
    """D-11 a turn server never starts without the verified hooks override."""
    assert argv("/bin/codex", "hooks={x}") == ["/bin/codex", "app-server", "--listen", "stdio://", "-c", "hooks={x}",
                                                *codex_shell_args()]
    with pytest.raises(ValueError):
        argv("/bin/codex", "")


def test_a_new_conversation_starts_a_thread_and_a_turn_with_the_settings():
    """C-26.8 model, effort, Fast tier, sandbox and approval policy go on the thread and the turn."""
    turn = CodexTurn(spec(fast=True, images=(Image("c" * 64, "image/png", "/state/attachments/c.png"),)))
    body = to_running(turn)
    params = body["params"]
    assert params["model"] == "gpt-6-astra" and params["effort"] == "high" and params["serviceTier"] == "priority"
    assert params["approvalPolicy"] == "on-request" and params["approvalsReviewer"] == "user"
    assert params["sandboxPolicy"] == {"type": "workspaceWrite", "networkAccess": False}
    assert params["input"] == [{"type": "text", "text": "add a test"},
                               {"type": "localImage", "path": "/state/attachments/c.png"}]


@pytest.mark.parametrize("permission,network,expected", [
    ("bypass", True, {"type": "workspaceWrite", "networkAccess": True}),
    ("ask", True, {"type": "workspaceWrite", "networkAccess": False}),          # asks the person instead
    ("accept-edits", True, {"type": "workspaceWrite", "networkAccess": False}),
    ("bypass", False, {"type": "workspaceWrite", "networkAccess": False}),
    ("read-only", True, {"type": "readOnly", "networkAccess": False}),
])
def test_d260_a_writable_turn_reaches_the_network_when_its_manifest_says_so(permission, network, expected):
    """d260: a bypass turn's shell reaches the network; ask and accept-edits keep
    asking the person for it, as a Claude turn's Bash does; read-only never."""
    turn = CodexTurn(spec(permission=permission, network=network))
    assert to_running(turn)["params"]["sandboxPolicy"] == expected


def test_resume_checks_the_thread_it_got_back():
    """C-26.3 a resumed thread must be the one asked for and not already running a turn."""
    turn = CodexTurn(spec(native_session_id="thr-9"))
    step = to_thread(turn)
    assert json.loads(step.frames[0].line)["params"]["threadId"] == "thr-9"
    busy = turn.feed(resp(ID_THREAD, {"thread": {"id": "thr-9", "status": {"type": "active", "activeFlags": []}},
                                      "model": "gpt-6-astra"}), 3)
    assert busy.outcome.reason == "external-writer" and not busy.outcome.accepted


@pytest.mark.parametrize("hooks, reason", [
    ({"data": []}, "exactly one workdir"),
    (hooks_ok(cwd="/elsewhere"), "different workdir"),
    (hooks_ok(enabled=False), "disabled"),
    (hooks_ok(trustStatus="untrusted"), "untrusted"),
    (hooks_ok(currentHash="sha256:" + "b" * 64), "another hash"),
])
def test_the_guard_must_be_proven_on_this_server_before_anything_is_sent(hooks, reason):
    """D-11 the turn server's own hooks/list must show the never-rules guard, as the preflight requires."""
    assert reason in check_hooks(hooks, CWD, HASH)
    turn = CodexTurn(spec())
    turn.start()
    turn.feed(resp(ID_INIT, {}), 0)
    step = turn.feed(resp(ID_HOOKS, hooks), 1)
    assert step.outcome.reason == "guard-refused"
    assert all(f.tag not in ("thread", "user-message") for f in step.frames)


@pytest.mark.parametrize("kw, words", [
    ({"model_id": "gpt-9"}, "not in this account"),
    ({"effort": "max"}, "not max"),
    ({"fast": True, "model_id": "gpt-5.2"}, "no Fast tier"),
])
def test_settings_the_catalog_does_not_offer_are_refused(kw, words):
    """C-26.8 a requested model, effort or Fast tier the account's catalog does not list never silently applies."""
    catalog = {"data": [*MODELS["data"], {"id": "gpt-5.2", "model": "gpt-5.2", "supportedReasoningEfforts": [
        {"reasoningEffort": "high", "description": ""}], "serviceTiers": []}]}
    turn = CodexTurn(spec(**kw))
    turn.start()
    turn.feed(resp(ID_INIT, {}), 0)
    turn.feed(resp(ID_HOOKS, hooks_ok()), 1)
    step = turn.feed(resp(ID_MODELS, catalog), 2)
    assert step.outcome.reason == "settings-unsupported" and words in step.outcome.detail


def test_streaming_items_and_completion():
    """C-25.5, C-26.5: deltas, reasoning summaries (never raw reasoning), commands and the end."""
    turn = CodexTurn(spec())
    to_running(turn)
    events = []
    for i, line in enumerate([
        note("item/agentMessage/delta", threadId="thr-1", turnId="turn-1", itemId="m1", delta="Working on it\n"),
        note("item/reasoning/textDelta", threadId="thr-1", turnId="turn-1", itemId="r1", delta="RAW CHAIN"),
        note("item/reasoning/summaryTextDelta", threadId="thr-1", turnId="turn-1", itemId="r1", summaryIndex=0,
             delta="Plan: run tests\n"),
        note("item/started", threadId="thr-1", turnId="turn-1", startedAtMs=1,
             item={"type": "commandExecution", "id": "c1", "command": "pytest -q", "status": "inProgress"}),
        note("item/completed", threadId="thr-1", turnId="turn-1", completedAtMs=2,
             item={"type": "commandExecution", "id": "c1", "command": "pytest -q", "aggregatedOutput": "1 failed",
                   "exitCode": 1, "status": "completed"}),
        note("item/completed", threadId="thr-1", turnId="turn-1", completedAtMs=3,
             item={"type": "agentMessage", "id": "m1", "text": "Working on it\nDone."}),
        note("turn/completed", threadId="thr-1", turn={"id": "turn-1", "status": "completed", "items": []}),
    ]):
        step = turn.feed(line, 10 + i)
        events += step.events
    kinds = [e.kind for e in events]
    assert kinds == ["text.delta", "thinking.delta", "status", "tool.started", "tool.completed", "text", "turn.completed"]
    assert "RAW CHAIN" not in json.dumps([e.data for e in events])
    assert events[4].data["is_error"] is True and events[4].data["preview"] == "1 failed"
    assert turn.outcome.state == "complete" and step.frames[-1].tag == "close"


def test_item_starts_announce_where_the_model_is_once_per_change():
    """Design §12: a reasoning item that streams no summary still shows as
    thinking; an agent message as writing; a tool item as `tool`. A repeat is
    not announced, and nothing is after the turn ended."""
    turn = CodexTurn(spec())
    to_running(turn)

    def started(offset, item):
        return turn.feed(note("item/started", threadId="thr-1", turnId="turn-1", startedAtMs=offset, item=item),
                         offset)

    def phases(step):
        return [e.data["phase"] for e in step.events if e.kind == "status"]
    assert phases(started(10, {"type": "reasoning", "id": "r1", "summary": [], "content": []})) == ["thinking"]
    assert phases(started(11, {"type": "reasoning", "id": "r2", "summary": [], "content": []})) == []
    tool = started(12, {"type": "commandExecution", "id": "c1", "command": "ls", "status": "inProgress"})
    assert [e.kind for e in tool.events] == ["status", "tool.started"] and phases(tool) == ["tool"]
    assert phases(started(13, {"type": "reasoning", "id": "r3", "summary": [], "content": []})) == ["thinking"]
    assert phases(started(14, {"type": "agentMessage", "id": "m1", "text": ""})) == ["writing"]
    assert started(15, {"type": "userMessage", "id": "u1", "content": []}).events == []
    turn.feed(note("turn/completed", threadId="thr-1", turn={"id": "turn-1", "status": "completed", "items": []}), 16)
    assert phases(started(17, {"type": "reasoning", "id": "r4", "summary": [], "content": []})) == []


def test_codex_compaction_and_other_work_items_have_phases_and_replays_match():
    """A context compaction is `compacting`, then `requesting` once it completes;
    an item type the driver does not show (a sub-agent, a sleep) is still work
    (`tool`). Phases never depend on a stop, and a tool.started keeps its
    ordinal whether or not a phase came first on its line (C-26.6)."""
    items = [("item/started", {"type": "contextCompaction", "id": "k1"}),
             ("item/completed", {"type": "contextCompaction", "id": "k1"}),
             ("item/started", {"type": "collabAgentToolCall", "id": "x1"}),
             ("item/started", {"type": "reasoning", "id": "r1", "summary": [], "content": []}),
             ("item/started", {"type": "commandExecution", "id": "c1", "command": "ls", "status": "inProgress"}),
             ("item/started", {"type": "agentMessage", "id": "m1", "text": ""})]

    def run(stop_after):
        turn = CodexTurn(spec())
        to_running(turn)
        out = []
        for i, (method, item) in enumerate(items):
            step = turn.feed(note(method, threadId="thr-1", turnId="turn-1", startedAtMs=i, item=item), 10 + i)
            out += [(e.source, e.kind, e.data) for e in step.events]
            if stop_after == i:
                turn.interrupt()
        return out
    stopped, replayed = run(stop_after=2), run(stop_after=None)
    assert stopped == replayed
    assert [data["phase"] for src, kind, data in stopped if kind == "status"] == [
        "compacting", "requesting", "tool", "thinking", "tool", "writing"]
    assert [(src, kind) for src, kind, data in stopped if src.startswith("14:")] == [
        ("14:phase", "status"), ("14:1", "tool.started")]


def test_notifications_for_another_thread_are_ignored():
    """C-26.3 a shared server's other threads never reach this conversation."""
    turn = CodexTurn(spec())
    to_running(turn)
    assert turn.feed(note("turn/completed", threadId="other", turn={"id": "x", "status": "failed", "items": []}), 9).events == []


@pytest.mark.parametrize("method, params, decision, expected", [
    ("item/commandExecution/requestApproval", {"command": "rm -rf build", "reason": "cleanup"}, "allow", {"decision": "accept"}),
    ("item/commandExecution/requestApproval", {"command": "curl x"}, "allow-session", {"decision": "acceptForSession"}),
    ("item/fileChange/requestApproval", {"reason": "edit"}, "deny", {"decision": "decline"}),
    ("item/fileChange/requestApproval", {}, "cancel-turn", {"decision": "cancel"}),
    ("item/permissions/requestApproval", {"cwd": CWD, "permissions": {"network": {"enabled": True}}}, "allow-turn",
     {"permissions": {"network": {"enabled": True}}, "scope": "turn"}),
    ("item/permissions/requestApproval", {"cwd": CWD, "permissions": {"network": {"enabled": True}}}, "deny",
     {"permissions": {}}),
])
def test_approvals_round_trip_with_scoped_schema_valid_replies(method, params, decision, expected):
    """C-27.1, C-27.2: a server approval request waits for a person; the reply is exactly
    what the person chose, valid against the pinned schema, and never an amendment."""
    turn = CodexTurn(spec())
    to_running(turn)
    request = json.dumps({"id": 42, "method": method, "params": {"threadId": "thr-1", "turnId": "turn-1",
                                                                  "itemId": "i", "startedAtMs": 1, **params}})
    step = turn.feed(request, 20)
    assert step.approvals and step.approvals[0].provider_request_id == "42"
    assert turn.feed(request, 20).approvals == []
    reply = turn.respond("42", decision)
    body = json.loads(reply.frames[0].line)
    assert body == {"id": 42, "result": expected}
    check_frames(reply, {"42": method})
    assert turn.respond("42", decision).frames == []


def test_unsupported_server_requests_are_refused_and_never_answered_with_credentials():
    """C-27.4 credential refreshes and unknown requests get -32601; user input gets an empty answer."""
    turn = CodexTurn(spec())
    to_running(turn)
    refresh = turn.feed(json.dumps({"id": 7, "method": "account/chatgptAuthTokens/refresh", "params": {}}), 30)
    body = json.loads(refresh.frames[0].line)
    assert body["error"]["code"] == -32601 and "result" not in body
    ask = turn.feed(json.dumps({"id": 8, "method": "item/tool/requestUserInput", "params": {"threadId": "thr-1"}}), 31)
    check_frames(ask, {"8": "item/tool/requestUserInput"})


def test_a_limit_ends_the_turn_as_limited():
    """C-26.7 a usage-limit failure is `limited`."""
    turn = CodexTurn(spec())
    to_running(turn)
    step = turn.feed(note("turn/completed", threadId="thr-1", turn={
        "id": "turn-1", "status": "failed", "items": [],
        "error": {"message": "You've hit your usage limit", "codexErrorInfo": "usageLimitExceeded"}}), 40)
    assert step.outcome.state == "failed" and step.outcome.reason == "limited" and step.outcome.limited


def test_turn_start_refused_for_a_limit_was_never_accepted():
    """C-26.7 a turn/start error leaves the message unaccepted."""
    turn = CodexTurn(spec())
    to_thread(turn)
    turn.feed(resp(ID_THREAD, {"thread": {"id": "thr-1", "status": {"type": "idle"}}, "model": "gpt-6-astra"}), 3)
    step = turn.feed(resp(ID_TURN, error={"code": -32000, "message": "limit", "codexErrorInfo": "usageLimitExceeded"}), 4)
    assert step.outcome.reason == "limited" and not step.outcome.accepted


def test_interrupt_waits_for_the_turn_id_then_uses_turn_interrupt():
    """C-24.7 a stop requested before the turn id is known is sent as soon as it is."""
    turn = CodexTurn(spec())
    to_thread(turn)
    turn.feed(resp(ID_THREAD, {"thread": {"id": "thr-1", "status": {"type": "idle"}}, "model": "gpt-6-astra"}), 3)
    early = turn.interrupt()
    assert early.frames == []
    step = turn.feed(resp(ID_TURN, {"turn": {"id": "turn-1", "status": "inProgress", "items": []}}), 4)
    assert step.frames[-1].stops is True
    body = json.loads(step.frames[-1].line)
    assert body["method"] == "turn/interrupt" and body["params"] == {"threadId": "thr-1", "turnId": "turn-1"}
    check_frames(step)
    end = turn.feed(note("turn/completed", threadId="thr-1", turn={"id": "turn-1", "status": "interrupted", "items": []}), 5)
    assert end.outcome.state == "interrupted"


@pytest.mark.parametrize("method, decisions", [
    ("item/commandExecution/requestApproval", ("allow", "allow-session", "deny", "cancel-turn")),
    ("item/fileChange/requestApproval", ("allow", "allow-session", "deny", "cancel-turn")),
    ("item/permissions/requestApproval", ("allow-turn", "deny")),
])
def test_codex_approval_stop_flag_matches_wire_cancel(method, decisions):
    for decision in decisions:
        turn = CodexTurn(spec())
        turn.pending["42"] = (method, {"permissions": {"network": {"enabled": True}}})
        [frame] = turn.respond("42", decision).frames
        payload = json.loads(frame.line)["result"]
        assert frame.stops is (payload.get("decision") == "cancel")


@pytest.mark.parametrize("method, stops", [
    ("applyPatchApproval", True), ("execCommandApproval", True),
    ("mcpServer/elicitation/request", False), ("item/tool/requestUserInput", False),
    ("account/chatgptAuthTokens/refresh", False), ("unknown/request", False),
])
def test_codex_unsupported_reply_stop_flag_matches_wire_abort(method, stops):
    turn = CodexTurn(spec())
    to_running(turn)
    [frame] = turn.feed(json.dumps({"id": 42, "method": method, "params": {}}), 30).frames
    payload = json.loads(frame.line)
    assert frame.stops is stops
    assert frame.stops is (payload.get("result", {}).get("decision") == "abort")


def test_model_mismatch_on_the_thread_stops_before_the_turn():
    """C-26.8 the thread reports the model it will serve; a different one ends the turn unsent."""
    turn = CodexTurn(spec())
    to_thread(turn)
    step = turn.feed(resp(ID_THREAD, {"thread": {"id": "thr-1", "status": {"type": "idle"}}, "model": "gpt-5.6-luna"}), 3)
    assert step.outcome.reason == "model-mismatch" and all(f.tag != "user-message" for f in step.frames)


@pytest.mark.parametrize("bad", [
    {"id": 5, "method": "turn/start", "params": {"threadId": "t", "input": [], "sandboxPolicy": {"type": "bogus"}}},
    {"id": 5, "method": "turn/start", "params": {"input": []}},
    {"id": 5, "method": "turn/unknownMethod", "params": {}},
    {"id": 4, "method": "thread/start", "params": {"sandbox": "everything"}},
])
def test_the_schema_check_is_not_vacuous(bad):
    """C-26.8 the pinned schema rejects malformed frames, so the checks above can fail."""
    assert errors(bad, CLIENT_REQUEST, CLIENT_REQUEST)


def test_a_turn_that_used_a_tool_ends_when_the_thread_goes_idle():
    """C-26.5: live 0.153.3 sends no `turn/completed` after a tool ran; `idle` after
    the turn started ends it, but only once asked to settle (the runner's grace)."""
    turn = CodexTurn(spec())
    to_running(turn)
    turn.feed(note("thread/status/changed", threadId="thr-1", status={"type": "active", "activeFlags": []}), 10)
    turn.feed(note("item/completed", threadId="thr-1", turnId="turn-1", completedAtMs=3,
                   item={"type": "agentMessage", "id": "m1", "text": "Done."}), 11)
    idle = turn.feed(note("thread/status/changed", threadId="thr-1", status={"type": "idle"}), 12)
    assert idle.outcome is None and turn.idle_pending
    step = turn.settle_idle()
    assert turn.outcome.state == "complete" and step.frames[-1].tag == "close"
    assert step.events[-1].kind == "turn.completed" and step.events[-1].data["ended_by"] == "thread-idle"
    assert turn.settle_idle().events == []          # once only


def test_idle_before_the_turn_started_is_not_an_end_and_turn_completed_wins():
    turn = CodexTurn(spec())
    to_thread(turn)
    turn.feed(note("thread/status/changed", threadId=None, status={"type": "idle"}), 3)
    assert not turn.idle_pending
    turn2 = CodexTurn(spec())
    to_running(turn2)
    turn2.feed(note("thread/status/changed", threadId="thr-1", status={"type": "idle"}), 10)
    done = turn2.feed(note("turn/completed", threadId="thr-1", turn={"id": "turn-1", "status": "completed", "items": []}), 11)
    assert done.outcome.state == "complete" and turn2.settle_idle().events == []


def test_idle_after_a_final_error_or_a_stop_settles_to_that():
    limited = CodexTurn(spec())
    to_running(limited)
    limited.feed(note("error", threadId="thr-1", turnId="turn-1", willRetry=False,
                      error={"message": "limit", "codexErrorInfo": "usageLimitExceeded"}), 10)
    limited.feed(note("thread/status/changed", threadId="thr-1", status={"type": "idle"}), 11)
    assert limited.settle_idle().outcome.reason == "limited"
    stopped = CodexTurn(spec())
    to_running(stopped)
    stopped.interrupt()
    stopped.feed(note("thread/status/changed", threadId="thr-1", status={"type": "idle"}), 11)
    assert stopped.settle_idle().outcome.state == "interrupted"


@pytest.mark.parametrize("path", ERROR_PATHS)
@pytest.mark.parametrize("kind", [*SPEND, "usageLimitExceeded", "rateLimitExceeded"])
def test_supported_limit_kinds_end_the_turn_as_limited(kind, path):
    message = SPEND.get(kind, "A synthetic usage limit.")
    outcome, _ = _fail_turn(kind, message, path)
    assert outcome.state == "failed"
    assert outcome.reason == "limited"
    assert outcome.limited
    assert outcome.limit_kind == kind
    if path == "completed":
        assert outcome.ended_by == "provider"
        assert outcome.detail == message
    if path.startswith("turn-start"):
        assert not outcome.accepted


@pytest.mark.parametrize("will_retry", [False, True], ids=["nonretrying", "retrying"])
def test_only_nonretrying_spend_errors_supply_the_limit_kind(will_retry):
    turn = CodexTurn(spec())
    kind = "organizationSpendLimitExceeded"
    step = complete_failed_turn(turn, {"message": "The turn failed"},
                                prior_error={"willRetry": will_retry, "error": {
                                    "message": SPEND[kind], "codexErrorInfo": kind,
                                }})

    assert step.outcome.reason == ("failed" if will_retry else "limited")
    assert step.outcome.limited is not will_retry
    assert getattr(step.outcome, "limit_kind", None) == (None if will_retry else kind)


def test_nested_lifecycle_ids_cannot_finalize_or_accept_another_turn(monkeypatch):
    turn = CodexTurn(spec())
    to_running(turn)
    accept = Mock(wraps=turn._accept)
    monkeypatch.setattr(turn, "_accept", accept)
    other = {"id": "nonexistent-other-turn", "status": "failed",
             "error": {"message": SPEND["projectSpendLimitExceeded"], "codexErrorInfo": "projectSpendLimitExceeded"}}
    for method in ("turn/started", "turn/completed"):
        step = turn.feed(note(method, threadId="thr-1", turn=other), 20)
        assert not step.events and not step.frames and step.outcome is None
    accept.assert_not_called()
    assert turn.turn_id == "turn-1" and not turn.limited

    current = {"id": "turn-1", "status": "completed"}
    assert turn.feed(note("turn/completed", threadId="thr-1", turn=current), 21).outcome.state == "complete"
    turn.feed(note("turn/completed", threadId="thr-1", turn=other), 22)
    assert not turn.terminal_after_end
    turn.feed(note("turn/completed", threadId="thr-1", turn=current), 23)
    assert turn.terminal_after_end


@pytest.mark.parametrize("end", ["idle", "completion-without-kind"])
@pytest.mark.parametrize("latest", ["projectSpendLimitExceeded", "someFutureKind"])
def test_latest_nonretrying_error_is_used_without_a_terminal_kind(end, latest):
    turn = CodexTurn(spec())
    to_running(turn)
    prior = "someFutureKind" if latest in SPEND else "projectSpendLimitExceeded"
    for offset, kind in enumerate((prior, latest), 10):
        turn.feed(note("error", threadId="thr-1", turnId="turn-1", willRetry=False,
                       error={"message": kind, "codexErrorInfo": kind}), offset)
    turn.feed(note("error", threadId="thr-1", turnId="nonexistent-other-turn", willRetry=False,
                   error={"message": "Another turn", "codexErrorInfo": "rateLimitExceeded"}), 12)
    if end == "idle":
        turn.feed(note("thread/status/changed", threadId="thr-1", status={"type": "idle"}), 13)
        outcome = turn.settle_idle().outcome
    else:
        outcome = turn.feed(note("turn/completed", threadId="thr-1", turn={"id": "turn-1", "status": "failed"}), 13).outcome
    assert outcome.state == "failed"
    assert outcome.reason == ("limited" if latest in SPEND else latest)
    assert outcome.detail == latest
    assert outcome.limited is (latest in SPEND)
    assert getattr(outcome, "limit_kind", None) == (latest if latest in SPEND else None)


@pytest.mark.parametrize("status, expected", [("completed", "complete"), ("interrupted", "interrupted")])
def test_success_or_interrupt_clears_earlier_nonretrying_quota(status, expected):
    turn = CodexTurn(spec())
    to_running(turn)
    kind = "organizationSpendLimitExceeded"
    turn.feed(note("error", threadId="thr-1", turnId="turn-1", willRetry=False,
                   error={"message": SPEND[kind], "codexErrorInfo": kind}), 10)
    outcome = turn.feed(note("turn/completed", threadId="thr-1", turn={
        "id": "turn-1", "status": status, "error": {"message": SPEND[kind], "codexErrorInfo": kind},
    }), 11).outcome
    assert outcome.state == expected
    assert not outcome.limited and getattr(outcome, "limit_kind", None) is None
    assert not turn.limited and turn.limit_kind is None


@pytest.mark.parametrize("path", ERROR_PATHS)
@pytest.mark.parametrize("kind", ("bioPolicy", "cyberPolicy"))
def test_policy_refusal_kinds_end_failed_and_never_limited(kind, path):
    """C-26.7 Policy refusals leave the account open."""
    outcome, events = _fail_turn(kind, "The provider refused this content.", path)
    assert outcome.state == "failed"
    assert not outcome.limited
    assert outcome.reason == ("turn-start-failed" if path.startswith("turn-start") else kind)
    if path == "error-then-idle":
        assert [event.kind for event in events] == ["error"]
        assert events[0].data["kind"] == kind
        assert events[0].data["will_retry"] is False


@pytest.mark.parametrize(("kind", "reason"), (
    pytest.param("someFutureKind", "someFutureKind", id="string"),
    pytest.param({"someFutureKind": {"httpStatusCode": 400}}, "someFutureKind", id="object"),
    pytest.param("someFutureLimitExceeded", "someFutureLimitExceeded", id="unlisted-limit"),
    pytest.param("unlisted_projectSpendLimitExceeded_v2", "unlisted_projectSpendLimitExceeded_v2", id="embedded-limit"),
    pytest.param("limited", "limited", id="literal-limited"),
))
def test_unknown_error_kinds_pass_through_as_the_reason(kind, reason):
    """C-26.7, ruling 2. Only the listed error kinds classify as limits."""
    outcome, _ = _fail_turn(kind, "A future provider error.", "completed")
    assert outcome.reason == reason
    assert not outcome.limited


@pytest.mark.parametrize("extra", (
    pytest.param({}, id="absent"),
    pytest.param({"moderation": {"moderated": True, "display": {"action": "block", "blockType": "cyber"}}},
                 id="flat"),
    pytest.param({"moderation": {"moderated": True, "display": {
        "mode": "block", "version": 1, "reason": {"kind": "cyber", "trustedAccess": False}}}}, id="block"),
    pytest.param({"moderation": {"moderated": True, "display": {
        "mode": "hide", "version": 1, "replacement": {"kind": "wellbeingPromptHelpline"}}}}, id="hide"),
    pytest.param({"moderation": {"moderated": False, "display": {
        "mode": "show", "version": 1, "trustedContacts": "check"}}}, id="show"),
    pytest.param({"moderation": {"moderated": True, "display": None}}, id="unreadable"),
    pytest.param({"moderation": {"moderated": True, "display": {"mode": "show", "version": 2}}}, id="future-version"),
))
def test_agent_message_text_ignores_moderation_display(extra):
    """C-26.8, ruling 4. A decision to honour hide or block must change this test on purpose."""
    def completed_events(fields):
        turn = CodexTurn(spec())
        to_running(turn)
        step = turn.feed(note("item/completed", threadId="thr-1", turnId="turn-1",
                              item={"type": "agentMessage", "id": "m1", "text": "Done.", **fields}), 20)
        assert turn.answered
        return [(event.kind, event.data) for event in step.events]

    events = completed_events(extra)
    assert events == [("text", {"block": "m1", "text": "Done."})]
    assert events == completed_events({})


def test_a_blocking_hook_is_shown_as_activity():
    """C-26.11: the never-rules guard blocking a command reaches the person (observed live)."""
    turn = CodexTurn(spec())
    to_running(turn)
    step = turn.feed(note("hook/completed", threadId="thr-1", turnId="turn-1", run={
        "id": "pre-tool-use:0", "eventName": "preToolUse", "status": "blocked", "statusMessage": "never-rules guard",
        "entries": [{"kind": "feedback", "text": "[local-main] Branch from origin/main"}]}), 10)
    assert step.events[0].kind == "hook" and step.events[0].data["status"] == "blocked"
    assert "local-main" in step.events[0].data["feedback"]
    quiet = turn.feed(note("hook/completed", threadId="thr-1", run={"status": "completed", "entries": []}), 11)
    assert quiet.events == []


def test_each_outcome_says_what_ended_the_turn():
    """C-24.6: `turn/completed` and an error answer to `turn/start` are the provider's; a
    refusal on the thread is the driver's; the end of stdout is `eof`. A `turn/completed`
    after the driver ended the turn is noted."""
    done = CodexTurn(spec())
    to_running(done)
    end = done.feed(note("turn/completed", threadId="thr-1", turn={"id": "turn-1", "status": "completed",
                                                                  "items": []}), 40)
    assert end.outcome.ended_by == "provider"
    refused = CodexTurn(spec())
    to_thread(refused)
    refused.feed(resp(ID_THREAD, {"thread": {"id": "thr-1", "status": {"type": "idle"}}, "model": "gpt-6-astra"}), 3)
    assert refused.feed(resp(ID_TURN, error={"code": -32000, "message": "no"}), 4).outcome.ended_by == "provider"
    busy = CodexTurn(spec(native_session_id="thr-9"))
    to_thread(busy)
    step = busy.feed(resp(ID_THREAD, {"thread": {"id": "thr-9", "status": {"type": "active"}}, "model": "gpt-6-astra"}), 3)
    assert step.outcome.ended_by == "driver"
    busy.feed(note("turn/completed", threadId="thr-9", turn={"id": "t", "status": "completed", "items": []}), 4)
    assert busy.terminal_after_end
    cut = CodexTurn(spec())
    to_running(cut)
    assert cut.eof(50).outcome.ended_by == "eof"


def test_c23_6_a_turn_whose_shell_reaches_the_network_has_unified_exec_off():
    """d260, review of 14f818c: `write_stdin` runs input the never-rules guard never
    sees, so a turn granted the network always has unified exec off; so does any
    turn when the operator switched it off; otherwise it stays on."""
    from subfleet.conversations import codex_turn
    assert codex_turn.unified_exec_off("bypass", True, environ={}) is True
    assert codex_turn.unified_exec_off("ask", True, environ={}) is False           # no network under ask
    assert codex_turn.unified_exec_off("accept-edits", True, environ={}) is False
    assert codex_turn.unified_exec_off("bypass", False, environ={}) is False
    assert codex_turn.unified_exec_off("ask", False, environ={"SUBFLEET_CODEX_UNIFIED_EXEC": "off"}) is True
    shell = codex_turn.codex_shell_args()
    command = codex_turn.argv("codex", "hooks={x}", unified_exec_off=True)
    assert command[-2 - len(shell):] == ["-c", "features.unified_exec=false", *shell]


def test_c23_6_the_service_launches_network_turns_with_unified_exec_off(tmp_path, monkeypatch):
    """The wiring, not the helper alone: the conversation service's launch of a
    Codex turn passes the switch to the server's command and to the turn spec for
    a bypass turn granted the network, and not for one without it or under ask."""
    import json
    from types import SimpleNamespace
    from subfleet.conversations.launch import TURN_MANIFEST_KEY
    from subfleet.conversations.service import ConversationService
    monkeypatch.delenv("SUBFLEET_CODEX_UNIFIED_EXEC", raising=False)
    lane = SimpleNamespace(provider="codex", lane_id="codex-1", home=str(tmp_path / "home"), credential=None,
                           identity="acct:org", label="me@example.com")
    guard = SimpleNamespace(override="hooks={x}", executable="codex", hooks_hash="h")
    service = SimpleNamespace(root=tmp_path)
    for n, (permission, network, off) in enumerate([("bypass", True, True), ("bypass", False, False),
                                                    ("ask", True, False), ("accept-edits", True, False)]):
        job = {"job_id": f"j{n}"}
        turn = {"provider": "codex", "conversation_id": "cv", "message_id": f"m{n}", "text": "hi", "cwd": str(tmp_path),
                "settings": {"model": "astra", "permission": permission}, "network": network}
        (tmp_path / "jobs" / job["job_id"]).mkdir(parents=True)
        (tmp_path / "jobs" / job["job_id"] / "manifest.json").write_text(json.dumps({TURN_MANIFEST_KEY: turn}))
        launch = ConversationService.launch(service, job, {"attempt_id": f"j{n}/a1"}, lane, {}, tmp_path, "gpt-6-astra",
                                            guard_result=guard)
        assert ("features.unified_exec=false" in launch.argv) is off, (permission, network)


STEER = "5b8e5c3a-0000-4000-8000-000000000002"


def user_steer(turn, offset=10):
    return turn.feed(note("item/completed", threadId="thr-1", turnId="turn-1", item={
        "id": "steered-user", "type": "userMessage", "clientId": STEER,
        "content": [{"type": "text", "text": "new instruction"}]}), offset)


def test_steer_uses_schema_valid_input_and_expected_active_turn():
    turn = CodexTurn(spec())
    to_running(turn)
    step = turn.steer(STEER, "new instruction", (Image("b" * 64, "image/png", "/x.png"),))
    check_frames(step)
    wire = json.loads(step.frames[0].line)
    assert wire == {"id": "steer:" + STEER, "method": "turn/steer", "params": {
        "threadId": "thr-1", "expectedTurnId": "turn-1", "clientUserMessageId": STEER,
        "input": [{"type": "text", "text": "new instruction"}, {"type": "localImage", "path": "/x.png"}]}}
    assert not turn.steer(STEER, "duplicate").frames
    turn.steer_written(STEER)
    turn.feed(resp("steer:" + STEER, {"turnId": "turn-1"}), 5)
    assert turn.steers[STEER]["fate"] == "unknown"  # acceptance is not history evidence
    delivered = user_steer(turn)
    assert delivered.events[0].kind == "steer.delivered"
    assert turn.steers[STEER]["fate"] == "unanswered"
    turn.feed(note("item/completed", threadId="thr-1", item={"id": "answer", "type": "agentMessage", "text": "done"}), 11)
    assert turn.steers[STEER]["fate"] == "delivered"
    user_steer(turn, 12)
    assert turn.steers[STEER]["fate"] == "delivered"  # duplicate item cannot reset answered


def test_steer_waits_for_turn_id_then_flushes_once():
    turn = CodexTurn(spec())
    to_thread(turn)
    turn.feed(resp(ID_THREAD, {"thread": {"id": "thr-1", "status": {"type": "idle"}}, "model": "gpt-6-astra"}), 3)
    assert turn.steerable and not turn.steer(STEER, "held").frames
    flush = turn.feed(resp(ID_TURN, {"turn": {"id": "turn-1"}}), 4)
    assert [f.tag for f in flush.frames] == ["steer:" + STEER]
    check_frames(flush)
    assert not turn.feed(note("turn/started", threadId="thr-1", turn={"id": "turn-1"}), 5).frames


def test_notifications_are_dropped_for_another_turn_only_once_the_turn_id_is_known():
    """Design §5, invariant 5: a turn with no steers reads its notifications as before
    steer. One carrying a turn id before the turn/start answer names the turn is read;
    once the id is known, another turn's is ignored."""
    turn = CodexTurn(spec())
    to_thread(turn)
    turn.feed(resp(ID_THREAD, {"thread": {"id": "thr-1", "status": {"type": "idle"}}, "model": "gpt-6-astra"}), 3)
    early = turn.feed(note("item/started", threadId="thr-1", turnId="turn-1",
                           item={"id": "early", "type": "agentMessage", "text": ""}), 4)
    assert turn.turn_id is None and [e.kind for e in early.events] == ["status"]
    turn.feed(resp(ID_TURN, {"turn": {"id": "turn-1"}}), 5)
    other = turn.feed(note("item/started", threadId="thr-1", turnId="turn-9",
                           item={"id": "other", "type": "commandExecution", "command": "ls"}), 6)
    assert other.events == [] and other.frames == []
    own = turn.feed(note("item/started", threadId="thr-1", turnId="turn-1",
                         item={"id": "own", "type": "commandExecution", "command": "ls"}), 7)
    assert "tool.started" in [e.kind for e in own.events]


def test_withdrawn_held_steer_is_not_sent_when_turn_id_arrives():
    turn = CodexTurn(spec())
    to_thread(turn)
    turn.feed(resp(ID_THREAD, {"thread": {"id": "thr-1", "status": {"type": "idle"}}, "model": "gpt-6-astra"}), 3)
    turn.steer(STEER, "withdraw")
    turn.drop_steer(STEER, "cancelled")
    assert not turn.feed(resp(ID_TURN, {"turn": {"id": "turn-1"}}), 4).frames
    assert turn.steers[STEER]["frame"] == "unsent"


@pytest.mark.parametrize("state", ["idle", "interrupt", "ended"])
def test_steer_refuses_after_idle_stop_or_completion(state):
    turn = CodexTurn(spec())
    to_running(turn)
    if state == "idle":
        turn.feed(note("thread/status/changed", threadId="thr-1", status={"type": "idle"}), 5)
    elif state == "interrupt":
        turn.interrupt()
    else:
        turn.feed(note("turn/completed", threadId="thr-1", turn={"id": "turn-1", "status": "completed"}), 5)
    assert not turn.steerable
    assert not turn.steer(STEER, "too late").frames
    assert turn.steers[STEER]["fate"] == "refused"


@pytest.mark.parametrize("delivered", [False, True])
def test_late_steer_error_and_history_items_are_read_after_end(delivered):
    turn = CodexTurn(spec())
    to_running(turn)
    turn.steer(STEER, "race")
    turn.steer_written(STEER)
    end = turn.feed(note("turn/completed", threadId="thr-1", turn={"id": "turn-1", "status": "completed"}), 6)
    if delivered:
        user_steer(turn)
    error = turn.feed(resp("steer:" + STEER, error={"code": -32600, "message": "no active turn"}), 20)
    assert end.outcome.steers[STEER]["fate"] == ("unanswered" if delivered else "refused")
    assert not error.frames
    if delivered:
        turn.feed(note("item/agentMessage/delta", threadId="thr-1", itemId="last", delta="reply\n"), 21)
        assert end.outcome.steers[STEER]["fate"] == "delivered"


def test_unrelated_thread_or_turn_cannot_acknowledge_steer():
    turn = CodexTurn(spec())
    to_running(turn)
    turn.steer(STEER, "ours")
    for thread, tid in [("other", "turn-1"), ("thr-1", "other")]:
        turn.feed(note("item/completed", threadId=thread, turnId=tid, item={
            "type": "userMessage", "id": "x", "clientId": STEER}), 10)
    assert turn.steers[STEER]["fate"] == "unknown"


def test_replay_restores_written_steer_without_duplicate_request():
    turn = CodexTurn(spec())
    turn.restore_steer(STEER)
    to_running(turn)
    step = user_steer(turn)
    assert not step.frames and turn.steers[STEER]["frame"] == "written"
    assert turn.steers[STEER]["fate"] == "unanswered"


@pytest.mark.parametrize("itype", ["contextCompaction", "futureUnknownItem"])
def test_compaction_or_unknown_item_does_not_claim_to_answer_steer(itype):
    turn = CodexTurn(spec())
    to_running(turn)
    turn.steer(STEER, "last instruction")
    user_steer(turn)
    for method in ("item/started", "item/completed"):
        turn.feed(note(method, threadId="thr-1", item={"id": "later", "type": itype}), 11)
    assert turn.steers[STEER]["fate"] == "unanswered"


@pytest.mark.parametrize("response_first", [False, True])
def test_proven_interrupt_cancels_accepted_unechoed_steer_but_late_echo_wins(response_first):
    turn = CodexTurn(spec())
    to_running(turn)
    turn.steer(STEER, "pending")
    turn.steer_written(STEER)
    if response_first:
        turn.feed(resp("steer:" + STEER, {"turnId": "turn-1"}), 5)
    turn.interrupt()
    assert turn.steers[STEER]["fate"] == "unknown"
    end = turn.feed(note("turn/completed", threadId="thr-1", turn={"id": "turn-1", "status": "interrupted"}), 6)
    if not response_first:
        turn.feed(resp("steer:" + STEER, {"turnId": "turn-1"}), 7)
    assert end.outcome.steers[STEER]["fate"] == "cancelled"
    user_steer(turn)
    assert end.outcome.steers[STEER]["fate"] == "unanswered"


def test_interrupt_then_eof_leaves_unechoed_accepted_steer_unknown():
    turn = CodexTurn(spec())
    to_running(turn)
    turn.steer(STEER, "pending")
    turn.steer_written(STEER)
    turn.feed(resp("steer:" + STEER, {"turnId": "turn-1"}), 5)
    turn.interrupt()
    assert turn.eof(6).outcome.steers[STEER]["fate"] == "unknown"
