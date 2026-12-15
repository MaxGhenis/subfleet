"""C-25.7: a handler refusal reads its own closed template, by reason, with checked values.

Review r5 of #181 (P1): the generic argument template had taken over every handler
refusal, and with it the job a reused request id names (C-16.3), the `-s read-only`
fix (C-11.1), the isolation variable or layer (C-23.3) and `unknown job <id>`.

Invariants, for every reason, details, exception message and repair text:
- the text is one of the reason's forms, the most specific whose values all pass
  their checks, plus the by-policy suffix exactly when the details carry it;
- a known reason never reads the operation fallback, and an unknown one always does;
- the exception's own message and repair text never reach it;
- every refusal the daemon's code builds names a known reason, and where its own
  message is a constant, the template says the same thing (the two cannot drift).
"""
from __future__ import annotations

import ast
import json
import logging
import re
from pathlib import Path

import pytest
from hypothesis import HealthCheck, example, given, settings, strategies as st

from subfleet import daemon as daemon_module, protocol, refusals
from subfleet.cli import PROG, Exit, note
from subfleet.client import DaemonError
from subfleet.adapters.base import AdapterError
from subfleet.lanes_transfer import TransferError
from tests.unit.test_protocol_secrecy import wire_reply

SOURCE = Path(refusals.__file__).resolve().parent
REFUSAL_TYPES = ("ProtocolError", "AdapterError", "TransferError")
CLIENT_SIDE = ("client.py",)                # the CLI's own errors never cross the wire from the daemon
SENTINEL = "SECRET7-left"
VALID = {
    "review_subject": ("review-key", "https://github.com/maxghenis/subfleet-v2/pull/307"),
    "job_id": ("20261013-014534-astra", "20260925-000000-none", "20261013-014534-gate-review-2"),
    "lane_id": ("codex-1", "claude-12", "codex-999999999"),
    "task": ("build", "review", "authored-prose"),
    "pin": ("mock-orbit", " mock-orbit ", ""),
    "model": ("opus", "sol61", "gpt-6.1-sol"),
    "count": (0, 2, 999),
    "limit": (1, 20),
}


def forms(reason: str) -> tuple[tuple[str, str | None], ...]:
    return (refusals.HANDLER_MESSAGES[reason], *refusals.LESS_SPECIFIC.get(reason, ()))


def names(form: tuple[str, str | None]) -> tuple[str, ...]:
    return (*refusals.fields(form[0]), *refusals.fields(form[1]))


def constructions():
    """Every refusal the daemon's code builds: (where, call)."""
    for path in sorted(SOURCE.rglob("*.py")):
        if path.name in CLIENT_SIDE:
            continue
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, ast.Call) and ast.unparse(node.func).split(".")[-1] in REFUSAL_TYPES:
                yield f"{path.relative_to(SOURCE.parent)}:{node.lineno}", node


def keyword(call: ast.Call, name: str, position: int | None = None) -> ast.expr | None:
    found = {k.arg: k.value for k in call.keywords}
    if name in found:
        return found[name]
    return call.args[position] if position is not None and len(call.args) > position else None


# --- the vocabulary -------------------------------------------------------------

def test_handler_reasons_are_apart_from_request_reasons():
    assert set(refusals.HANDLER_MESSAGES).isdisjoint(protocol.REFUSAL_MESSAGES)
    assert set(refusals.LESS_SPECIFIC) <= set(refusals.HANDLER_MESSAGES)


@pytest.mark.parametrize("reason", sorted(refusals.HANDLER_MESSAGES))
def test_every_reason_ends_in_a_form_that_names_no_value(reason):
    """So a known reason never reads the operation fallback, whatever its details."""
    assert names(forms(reason)[-1]) == ()
    for form in forms(reason):
        assert set(names(form)) <= refusals.value_names(), form
        for text in form:
            assert text is None or ("\n" not in text and 0 < len(text) <= 300), text


def test_every_refusal_the_daemon_builds_names_a_known_reason():
    """A new refusal without a reason would read `operation: request was refused`."""
    missing, unknown = [], []
    for where, call in constructions():
        if where.startswith("subfleet/protocol.py"):
            continue                            # `request_error`: the request vocabulary itself
        value = keyword(call, "reason")
        if value is None:
            missing.append(where)
        elif isinstance(value, ast.Attribute) and value.attr == "reason":
            continue                            # the reason of the refusal it wraps, passed on
        else:
            found = [node.value for node in ast.walk(value)
                     if isinstance(node, ast.Constant) and isinstance(node.value, str)]
            # A handler's argument check may name a request reason (its words then stay off the wire).
            unknown += [(where, reason) for reason in found or [ast.unparse(value)]
                        if reason not in refusals.HANDLER_MESSAGES and reason not in protocol.REFUSAL_MESSAGES]
    assert missing == [] and unknown == []


def test_constant_refusal_text_and_its_template_say_the_same_thing():
    """Differential: where a raise site's message or fix is a constant, the wire says it."""
    checked, differ_at = 0, []
    for where, call in constructions():
        reason = keyword(call, "reason")
        if not (isinstance(reason, ast.Constant) and reason.value in refusals.HANDLER_MESSAGES):
            continue
        details = keyword(call, "details")
        try:
            details = ast.literal_eval(details) if details is not None else None
        except ValueError:
            continue                            # a computed value: the property tests cover it
        message, fix = refusals.render(reason.value, details)
        for raised, shown in ((keyword(call, "message", 0), message), (keyword(call, "fix", 2), fix)):
            if isinstance(raised, ast.Constant) and isinstance(raised.value, str):
                checked += 1
                if raised.value != shown:
                    differ_at.append((where, raised.value, shown))
    assert checked > 100 and differ_at == [], differ_at


# --- rendering, as properties ----------------------------------------------------

def _values(name):
    valid = VALID.get(name) or refusals._choices().get(name, ())
    return st.one_of(st.sampled_from(valid), st.none(), st.booleans(), st.integers(-3, 10 ** 10),
                     st.text(max_size=40), st.text(max_size=20).map(lambda tail: SENTINEL + tail),
                     st.sampled_from(valid).map(lambda value: f"{value}\n{SENTINEL}" if isinstance(value, str) else -1))


details_strategy = st.fixed_dictionaries({}, optional={
    **{name: _values(name) for name in sorted(refusals.value_names())},
    refusals.BY_POLICY: st.sampled_from((True, False, 1, "yes", None)),
    "resume_pin": st.sampled_from((True, False, 1, "yes", None)),
    "full_access_resume": st.sampled_from((True, False, 1, "yes", None)),
    "other": st.text(max_size=10),
})
reasons = st.one_of(st.sampled_from(sorted(refusals.HANDLER_MESSAGES)), st.text(max_size=30),
                    st.sampled_from(sorted(protocol.REFUSAL_MESSAGES)), st.none(), st.integers())


def expected(reason, details) -> tuple[str, str | None]:
    """The rule, stated apart from the module: the first form whose values all check."""
    if not isinstance(reason, str) or reason not in refusals.HANDLER_MESSAGES:
        return refusals.FALLBACK
    for form in forms(reason):
        if all(refusals.checked(name, details.get(name)) for name in names(form)):
            values = {name: details[name] for name in names(form)}
            message = form[0].format(**values)
            fix = form[1].format(**values) if form[1] is not None else None
            break
    if reason == "guard-preflight" and refusals.checked("guard_kind", details.get("guard_kind")):
        kind = details["guard_kind"]
        if kind == "trust":
            message += "; verify hook SHA-256, TRUST and the pinned Codex version"
        fix = {
            "trust": "rerun subfleet doctor",
            "environment": "restore the required directories and binaries, then rerun subfleet doctor",
            "config": "correct the guard preflight configuration, then rerun subfleet doctor",
            "version": "install the supported Codex version, then rerun subfleet doctor",
        }[kind]
    if reason == "unknown-pinned-model" and details.get("resume_pin") is True:
        fix = RESUME_MODEL_FIX
    if reason == "full-access-policy" and details.get("full_access_resume") is True:
        fix = ('add the task to full_access.tasks in policy.json ("*" allows every job), '
               'or submit the work as a new dispatch with -s workspace-write')
    if details.get(refusals.BY_POLICY) is True:
        task = details.get("task") if refusals.checked("task", details.get("task")) else "these"
        message, fix = f"{message} ({task} jobs write by policy)", (fix + "; or " if fix else "") + "pass -s read-only"
    return message, fix


@given(reason=reasons, details=details_strategy, prose=st.text(max_size=40),
       kind=st.sampled_from((protocol.ProtocolError, AdapterError, TransferError)))
@example(reason="unknown-job", details={"job_id": "20261013-014534-astra"}, prose="", kind=protocol.ProtocolError)
@example(reason="policy-workdir", details={"repository": "this directory is not a git repository", "task": "build"},
         prose="", kind=AdapterError)
@example(reason="other-writer", details={"job_id": "20261013-014534-astra", refusals.BY_POLICY: True, "task": None},
         prose="", kind=AdapterError)
@example(reason="unknown-pinned-model", details={"model": "claude-haiku-4-5-20251001", "resume_pin": True},
         prose="", kind=AdapterError)
@example(reason="full-access-policy", details={"task": "build", "full_access_resume": True},
         prose="", kind=AdapterError)
@settings(max_examples=400, deadline=None, suppress_health_check=[HealthCheck.too_slow])
def test_a_refusal_reads_its_most_specific_checked_form_and_never_its_exception(reason, details, prose, kind):
    error = kind(SENTINEL + prose, fix=SENTINEL + prose, reason=reason, details=details)
    shown = refusals.handler_refusal(error)
    assert shown == refusals.handler_refusal(error) == expected(reason, details)
    message, fix = shown
    if reason == "review-round-limit" and refusals.checked("review_subject", details.get("review_subject")):
        # C-6.22 deliberately names the caller's printable subject. That checked
        # detail may contain the sentinel; the exception's prose still cannot.
        subject = details["review_subject"]
        assert message.startswith(f"review: {subject} has had 4 rounds;")
        message = message[len("review: ") + len(subject):]
    if reason == "unknown-pinned-model" and refusals.checked("pin", details.get("pin")):
        message = message.removeprefix(f"unknown pinned model {details['pin']!r}")
    assert SENTINEL not in message and SENTINEL not in (fix or "")
    assert (shown == refusals.FALLBACK) == (not isinstance(reason, str) or reason not in refusals.HANDLER_MESSAGES)


# Each value's shape, stated apart from the module's own patterns.
SHAPES = {
    "review_subject": r"[^\x00-\x1f\x7f]{1,2000}",
    "job_id": r"[0-9]{8}-[0-9]{6}-[a-z0-9-]{1,40}",
    "lane_id": r"(codex|claude)-[1-9][0-9]{0,8}",
    "task": r"[a-z][a-z0-9-]{0,39}",
    "pin": r"(?s).{0,200}",
    "model": r"[a-z][a-z0-9._-]{0,79}",
}


@given(name=st.sampled_from(sorted(refusals.value_names())),
       value=st.one_of(st.text(max_size=50), st.integers(-5, 10 ** 10), st.booleans(), st.none(),
                       st.floats(allow_nan=False), st.lists(st.text(max_size=5), max_size=2),
                       st.sampled_from([v for vs in VALID.values() for v in vs]),
                       st.sampled_from([v for vs in refusals._choices().values() for v in vs])))
@example(name="job_id", value="20261013-014534-ghp-" + "a" * 20)
@example(name="lane_id", value="codex-01")
@example(name="count", value=True)
@settings(max_examples=500, deadline=None)
def test_a_checked_value_has_its_shape_and_no_free_text(name, value):
    if not refusals.checked(name, value):
        return
    if name in ("count", "limit"):
        assert type(value) is int and 0 <= value < 10 ** 9
    elif name in SHAPES:
        assert isinstance(value, str) and re.fullmatch(SHAPES[name], value)
    else:
        assert value in refusals._choices()[name]


@given(details=details_strategy)
@settings(max_examples=200, deadline=None)
def test_the_wire_shows_what_render_says(details):
    """Differential: the daemon's responder and `render` agree on every handler reason."""
    for reason in ("unknown-job", "unknown-lane", "policy-workdir", "isolation-layer", "writer-cap"):
        response = wire_reply(op="submit", error=AdapterError(SENTINEL, fix=SENTINEL, reason=reason,
                                                             details=details))
        assert (response["error"]["message"], response["error"]["fix"]) == refusals.render(reason, details)
        assert SENTINEL not in json.dumps(response)


@pytest.mark.parametrize("reason", sorted(refusals.HANDLER_MESSAGES))
def test_every_reason_reaches_the_wire_with_its_code(reason):
    details = {name: (VALID.get(name) or refusals._choices()[name])[0]
               for name in names(refusals.HANDLER_MESSAGES[reason])}
    response = wire_reply(op="submit", error=AdapterError(SENTINEL, code=7, fix=SENTINEL, reason=reason,
                                                         details=details))
    assert response["error"]["code"] == 7
    assert (response["error"]["message"], response["error"]["fix"]) == expected(reason, details)


# --- the seams that build refusals ----------------------------------------------

def model_policy():
    return {"chains": {"build": ["mock-orbit"], "review": ["mock-orbit"]}, "tiers": ["hard"],
            "models": {"mock-orbit": {"id": "nonexistent-v1", "provider": "codex"},
                       "mock-cloud": {"id": "nonexistent-v2", "provider": "claude"},
                       "mock-old": {"id": "nonexistent-v0", "resume_only": True}}}


# Frozen from release/217 1a3c05d3a, subfleet/cli.py. In particular there is no code check.
def _release_217_daemon_error(exc: DaemonError) -> int:
    if f"'{protocol.POLICY_SANDBOX}' is not a valid Sandbox" in str(exc):
        # A daemon older than this CLI (d261): it reads no `policy` sandbox.
        note(f"{PROG}: the daemon predates task-chosen sandboxes; it is older than this CLI")
        note(f"  fix: restart the daemon ({PROG} daemon restart), or pass -s read-only or -s workspace-write")
        return int(Exit.DAEMON_UNAVAILABLE)
    note(f"{PROG}: {exc}")
    if exc.fix:
        note(f"  fix: {exc.fix}")
    return int(exc.code)


@pytest.mark.parametrize("pin", [" mock-orbit", "mock-orbit  ", "\tmock-orbit\n", "mock-absent", "",
                                 "'policy' is not a valid Sandbox", "unknown op"])
def test_unknown_pin_and_why_give_the_same_checked_legacy_error(pin, capsys):
    """C-17.2. A v1 client reads just the original error fields, without any policy."""
    daemon = object.__new__(daemon_module.Daemon)
    daemon.policy = model_policy()
    with pytest.raises(AdapterError) as direct:
        daemon_module._pinned_model(daemon.policy, pin)
    with pytest.raises(AdapterError) as why:
        daemon.dispatch("why", {"task": "build", "tier": "hard", "pinned_model": pin})
    assert why.value.reason == direct.value.reason == "unknown-pinned-model"
    message = (f"unknown pinned model {pin!r}; policy models: "
               "mock-orbit (nonexistent-v1), mock-cloud (nonexistent-v2)")
    message = message.replace("valid Sandbox", r"valid \x53andbox").replace("unknown op", r"unknown \x6fp")
    fix = ("did you mean 'mock-orbit'?" if pin.strip() == "mock-orbit"
           else "pin a model from the live policy")
    for error in (direct.value, why.value):
        reply = json.loads(protocol.encode(protocol.refuse("nonexistent-request", error)))
        assert reply["ok"] is False
        assert reply["error"] == {"code": 7, "message": message, "fix": fix}
        assert _release_217_daemon_error(DaemonError(**reply["error"])) == 7
        captured = capsys.readouterr()
        assert captured.out == "" and captured.err == f"subfleet: {message}\n  fix: {fix}\n"


@pytest.mark.parametrize("marker", ["'policy' is not a valid Sandbox", "unknown op"])
def test_legacy_client_cannot_mistake_a_policy_name_or_id_for_a_protocol_error(marker, capsys):
    error = AdapterError("private", code=7, reason="unknown-pinned-model",
                         details={"pin": "mock-absent", "models": {marker: "mock-id", "mock-name": marker}})
    reply = json.loads(protocol.encode(protocol.refuse("nonexistent-request", error)))
    assert _release_217_daemon_error(DaemonError(**reply["error"])) == 7
    shown = capsys.readouterr().err
    assert marker not in shown and "mock-id" in shown and "mock-name" in shown


def test_checked_model_names_and_ids_keep_their_policy_spelling_and_suggestion():
    message, fix = refusals.render("unknown-pinned-model", {
        "pin": " _orbit", "models": {"_orbit": "nonexistent[1m]", "mock name": "mock\nid",
                                     " ": "not-shown", "bad-id": None}})
    assert message == ("unknown pinned model ' _orbit'; policy models: "
                       "_orbit (nonexistent[1m]), 'mock name' ('mock\\nid')")
    assert fix == "did you mean '_orbit'?"


def test_credential_shaped_pin_and_either_side_of_a_choice_stay_private():
    secret = "ghp_" + "a" * 36
    error = AdapterError("private", code=7, reason="unknown-pinned-model",
                         details={"pin": " " + secret, "models": {secret: "mock-id", "mock-name": secret}})
    assert wire_reply(op="why", error=error)["error"] == {
        "message": "unknown pinned model", "code": 7, "fix": "pin a model from the live policy"}


@pytest.mark.parametrize("fields, reason, code", [
    ({"task": "missing-task"}, "why-task", 2),
    ({"tier": "missing-tier"}, "why-tier", 2),
    ({"task": "review", "caller_family": "codex", "pinned_model": "mock-orbit",
      "tier": "missing-tier"}, "why-tier", 2),
    ({"task": "review", "caller_family": "codex", "pinned_model": "mock-orbit"},
     "review-same-family", 7),
])
def test_why_refuses_invalid_routes_before_capacity_lookup(fields, reason, code):
    daemon = object.__new__(daemon_module.Daemon)
    daemon.policy = model_policy()
    with pytest.raises((AdapterError, protocol.ProtocolError)) as refused:
        daemon.dispatch("why", {"task": "build", "tier": "hard", **fields})
    error = protocol.refuse("nonexistent-request", refused.value).error
    assert refused.value.reason == reason
    assert error.code == code and error.fix
    assert error.message == refusals.HANDLER_MESSAGES[reason][0]


def test_pin_choices_are_checked_and_resume_repair_is_preserved():
    policy = model_policy()
    with pytest.raises(AdapterError) as error:
        daemon_module._pinned_model(policy, " mock-old")
    message, fix = protocol.refusal_text(error.value)
    assert message == ("unknown pinned model ' mock-old'; policy models: "
                       "mock-orbit (nonexistent-v1), mock-cloud (nonexistent-v2)")
    assert fix == "pin a model from the live policy"
    with pytest.raises(AdapterError) as resume:
        daemon_module._pinned_model(policy, "mock-cloud", {"model_id": "nonexistent-v0"})
    assert protocol.refusal_text(resume.value)[1] == refusals.RESUME_PIN_FIX
    assert daemon_module._pinned_model(policy, "nonexistent-v1") == "mock-orbit"
    assert refusals.render("unknown-pinned-model", {"pin": "x" * 201, "models": None}) == (
        "unknown pinned model", "pin a model from the live policy")


def test_an_argument_refusal_keeps_its_words_for_direct_callers_only():
    """A submit argument check keeps its words on the exception (tests and callers that
    dispatch directly read them), and the wire reads the argument template."""
    error = protocol.ProtocolError(f"pinned_lane: {SENTINEL!r} was given as a claude lane", reason="invalid-args")
    assert "was given as a claude lane" in str(error)
    response = wire_reply(op="submit", error=error)
    assert response["error"]["message"] == protocol.REFUSAL_MESSAGES["invalid-args"]
    assert SENTINEL not in json.dumps(response)


@pytest.mark.parametrize("model", ("absent", "", False, 0, SENTINEL, "ghp_" + "a" * 36))
def test_unknown_model_refusal_names_only_a_checked_model(model):
    error = AdapterError(SENTINEL, code=7, fix=SENTINEL,
                         reason="unknown-pinned-model", details={"model": model})
    response = wire_reply(op="submit", error=error)
    named = " 'absent'" if model == "absent" else ""
    assert response["error"] == {
        "code": 7, "message": f"unknown pinned model{named}",
        "fix": "pin a model from the live policy",
    }


#: C-12.4, C-25.7 (review r3 of #310, P3): a resume runs on its source attempt's model,
#: which its caller cannot change, so a resume refused for that model asks for a fresh job.
RESUME_MODEL_FIX = "submit a fresh job: a resume always runs on its source's model"


@pytest.mark.parametrize("marker", (True, False, 1, "yes", None))
@pytest.mark.parametrize("model", ("claude-haiku-4-5-20251001", SENTINEL))
def test_a_resume_refused_for_its_source_model_asks_for_a_fresh_job(model, marker):
    error = AdapterError(SENTINEL, code=7, fix=SENTINEL, reason="unknown-pinned-model",
                         details={"model": model, "resume_pin": marker})
    response = wire_reply(op="submit", error=error)
    assert response["error"] == {
        "code": 7, "message": "unknown pinned model" + (f" {model!r}" if model != SENTINEL else ""),
        "fix": RESUME_MODEL_FIX if marker is True else "pin a model from the live policy",
    }


@pytest.mark.parametrize("details", (
    {"model": "opus", "sandbox": "read-only"},
    {"model": SENTINEL, "sandbox": "read-only"},
    {"model": "opus", "sandbox": SENTINEL},
    {"model": "ghp_" + "a" * 36, "sandbox": "read-only"},
    {},
))
def test_shell_refusal_names_values_only_when_both_are_checked(details):
    error = AdapterError(SENTINEL, code=7, fix=SENTINEL,
                         reason="needs-shell", details=details)
    response = wire_reply(op="submit", error=error)
    message = ("needs a shell: opus runs read-only jobs without one"
               if details == {"model": "opus", "sandbox": "read-only"}
               else "needs a shell: the pinned launch runs without one")
    assert response["error"] == {
        "code": 7, "message": message,
        "fix": "pass -s workspace-write, or pin a Codex model",
    }


def test_a_refusal_by_policy_keeps_its_reason_and_names_the_way_out():
    """C-11.1, d261: a writer refusal of a job the caller did not ask to write."""
    inner = AdapterError("session s has a live writable job (20261013-014534-astra) from x",
                         fix="dispatch from that instance, or wait for or kill 20261013-014534-astra",
                         reason="other-writer", details={"job_id": "20261013-014534-astra"})
    wrapped = daemon_module._written_by_policy(inner, "build")
    assert str(wrapped).endswith("(build jobs write by policy)")
    response = wire_reply(op="submit", error=wrapped)
    assert response["error"]["message"] == ("session already has a live writable job (20261013-014534-astra) "
                                            "from another instance (build jobs write by policy)")
    assert response["error"]["fix"].endswith("; or pass -s read-only")


@pytest.mark.parametrize("lane", ("codex-99", "nonsense", SENTINEL))
def test_a_transfer_refusal_names_a_checked_lane_only(lane, tmp_path):
    from subfleet import lanes_transfer

    class Store:
        @staticmethod
        def one(sql, params):
            return None
    with pytest.raises(TransferError) as caught:
        lanes_transfer.transfer(Store(), tmp_path, lane, "v2")
    # The daemon's `lanes` op passes the reason and details on (the CLI test runs that path).
    named = f" {lane}" if lane == "codex-99" else ""
    assert refusals.handler_refusal(caught.value) == (f"lanes transfer: unknown lane{named}", "subfleet lanes list")


def test_a_refusal_s_own_words_go_to_the_daemon_log_scrubbed():
    """C-25.7 details go only to daemon.log, through the whole-text scrubber."""
    lines = []

    class Capture(logging.Handler):
        def emit(self, record):
            lines.append(record.getMessage())
    log = logging.getLogger("handler-refusals-log")
    log.setLevel(logging.INFO)
    log.addHandler(Capture())
    token = "ghp_" + "A" * 36
    refusals.log_detail(log, "submit", AdapterError(f"host push refused: remote token {token}",
                                                    fix="omit --push-branch", reason="push-refused"))
    refusals.log_detail(log, "submit", protocol.request_error("invalid-args"))

    class Unrenderable(AdapterError):
        def __str__(self):
            raise RuntimeError("no words")
    refusals.log_detail(log, "submit", Unrenderable("x", reason="push-refused"))
    assert len(lines) == 1 and "host push refused: remote token" in lines[0]
    assert token not in lines[0] and "fix: omit --push-branch" in lines[0]


def test_the_guard_preflight_templates_keep_the_preflights_own_fixes():
    """Differential (C-14.2): a timeout or an unusable probe is unverified, not mismatched;
    its template's fix is `guard.preflight`'s, word for word, and never asks for a restore."""
    from subfleet.guard import preflight as guard
    for reason, fix in (("guard-preflight-timeout", guard._TIMEOUT_FIX), ("guard-preflight-probe", guard._PROBE_FIX)):
        message, shown = refusals.render(reason)
        assert shown == fix and "unverified, not mismatched" in message and "Restore" not in message + shown
