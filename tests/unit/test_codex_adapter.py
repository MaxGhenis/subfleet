"""Codex adapter contracts exercised without a daemon or a provider process."""

from __future__ import annotations

import json
import os
import tempfile
import uuid
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from hypothesis import assume, given, settings, strategies as st

from subfleet.adapters import codex as codex_module
from subfleet.adapters.base import AdapterError
from subfleet.adapters.codex import CodexAdapter
from subfleet.contracts import (
    Attestation, ClockSource, Credential, ExitInfo, JobSpec, Lane, LaneOwner,
    Launch, Outcome, OutcomeClass, Sandbox,
)


FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "codex"
REQUIRED_CASES = (
    "success", "limit-with-clock", "limit-no-clock", "credits-rejection",
    "auth-401", "refresh-token-revoked", "cli-too-old", "content-filter", "content-cyber-flag",
    "stream-disconnect", "model-at-capacity", "model-at-capacity-sol", "spawn-fail", "model-scoped-limit",
    "cut-off-item-completed", "cut-off-item-started", "cut-off-error", "api-spend-limit",
)
NOW = datetime(2026, 9, 5, 12, 0, tzinfo=UTC)
THREAD = "01991c18-2680-7000-8000-000000000001"
MODEL = "gpt-6-astra"
GUARD_OVERRIDE = 'hooks={PreToolUse=[{matcher="Bash",hooks=[{type="command",command="/guard/hook"}]}]}'


def _job(workdir: Path, prompt: Path, sandbox: Sandbox = Sandbox.READ_ONLY) -> JobSpec:
    return JobSpec(
        request_id="codex-adapter-test", kind="dispatch", workdir=str(workdir),
        prompt_path=str(prompt), task=None, tier=None, pinned_model=MODEL,
        pinned_lane="codex-4", sandbox=sandbox, out_path=None, name="adapter-test",
    )


def _lane(home: Path) -> Lane:
    return Lane("codex-4", "codex", "codex:account-4", Credential("codex", str(home), "home"),
                str(home), LaneOwner.V2, False)


def _launch(attempt_dir: Path, home: Path | None = None) -> Launch:
    return Launch(
        argv=("codex", "exec", "--json", "-m", MODEL),
        env_add={"CODEX_HOME": str(home or attempt_dir / "home")},
        env_remove=("CODEX_API_KEY", "OPENAI_API_KEY"), cwd=str(attempt_dir),
        stdin_path=None, stdout_path=str(attempt_dir / "stdout"),
        stderr_path=str(attempt_dir / "stderr"), raw_stream_path=str(attempt_dir / "stream.jsonl"),
        native_session_id=None, lane_id="codex-4",
    )


def _exit(rc: int = 1, signal: int | None = None, spawn_error: str | None = None) -> ExitInfo:
    return ExitInfo(rc, signal, 0.1, 1234, spawn_error)


def _events(attempt_dir: Path, *events: dict, stderr: str = "") -> Launch:
    (attempt_dir / "stream.jsonl").write_text("".join(json.dumps(event) + "\n" for event in events))
    (attempt_dir / "stderr").write_text(stderr)
    return _launch(attempt_dir)


def test_required_fixture_corpus_exists():
    """C-12.7 Every required replay has all four files and provenance metadata."""
    for case in REQUIRED_CASES:
        directory = FIXTURES / case
        for name in ("stdout", "stderr", "rc", "expected.json"):
            assert (directory / name).is_file(), f"{case}/{name} is missing"
        expected = json.loads((directory / "expected.json").read_text())
        assert isinstance(expected["synthetic"], bool)
        assert expected["provenance"]


@pytest.mark.parametrize("case", REQUIRED_CASES)
def test_classifies_fixture_corpus(case):
    """C-9.2 C-9.4 C-9.6 C-12.7 Fixture evidence determines class, scope, clock and session."""
    directory = FIXTURES / case
    expected = json.loads((directory / "expected.json").read_text())
    launch = replace(_launch(directory), raw_stream_path=str(directory / "stdout"))
    rc = int((directory / "rc").read_text())
    outcome = CodexAdapter(now=lambda: NOW).classify(directory, launch, _exit(rc))
    assert outcome.cls.value == expected["class"]
    # C-9.5, D-CAP1: only the provider refusing the model for capacity is marked so.
    assert outcome.evidence.get("model_capacity", False) is expected.get("model_capacity", False)
    assert outcome.native_session_id == expected["native_session_id"]
    assert (outcome.closure is not None) == expected["closure"]
    assert outcome.evidence["rc"] == rc
    assert outcome.evidence["signal"] is None
    assert (outcome.closure.scope if outcome.closure else None) == expected["scope"]
    assert (outcome.closure.clock_source.value if outcome.closure else None) == expected["clock_source"]
    if outcome.closure:
        assert outcome.closure.lane_id == "codex-4"
        assert outcome.closure.source_event
        assert outcome.closure.until_at == expected.get("until_at", "2026-09-05T13:00:00Z")


@pytest.mark.parametrize("sandbox", list(Sandbox))
@pytest.mark.parametrize("effort", [None, "high"])
def test_build_launch_preserves_contract_and_captures_sent_prompt(tmp_path, sandbox, effort):
    """C-5.1 C-6.7 C-10.5 C-12.3 C-14.3 Launch records flags, credentials and exact sent bytes."""
    home, workdir, attempt = tmp_path / "home", tmp_path / "work", tmp_path / "attempt"
    prompt = tmp_path / "prompt.md"
    prompt.write_bytes(b"Caller prompt.\r\n")
    credential_env = {"CODEX_HOME": str(home), "SUBFLEET_ATTEMPT": "job/a1", "SUBFLEET_JOB": "job"}
    launch = CodexAdapter(codex_bin="/test/bin/codex").build_launch(
        _job(workdir, prompt, sandbox), "job/a1", attempt, _lane(home), credential_env,
        MODEL, effort, prompt, GUARD_OVERRIDE,
    )
    outside_repo = ("--skip-git-repo-check",) if sandbox == Sandbox.READ_ONLY else ()
    assert launch.notes['capability'] == ('writable' if sandbox == Sandbox.WORKSPACE_WRITE else 'commands')
    assert launch.argv[:5 + len(outside_repo)] == ("/test/bin/codex", "exec", "--json", *outside_repo, "-m", MODEL)
    assert launch.argv[launch.argv.index("--sandbox") + 1] == sandbox.value
    overrides = [launch.argv[index + 1] for index, value in enumerate(launch.argv) if value == "-c"]
    assert GUARD_OVERRIDE in overrides
    assert (f"model_reasoning_effort={effort}" in overrides) == (effort is not None)
    if effort is None:
        assert not any(value.startswith("model_reasoning_effort=") for value in overrides)
    assert launch.argv[launch.argv.index("--output-last-message") + 1] == str(attempt / "last.md")
    assert launch.cwd == str(workdir)
    assert launch.stdin_path == str(attempt / "prompt.sent.md")
    assert Path(launch.stdin_path).read_bytes() == prompt.read_bytes() == b"Caller prompt.\r\n"
    assert launch.stdout_path == str(attempt / "stdout")
    assert launch.stderr_path == str(attempt / "stderr")
    assert launch.raw_stream_path == str(attempt / "stream.jsonl")
    assert launch.env_add == credential_env
    assert launch.env_add is not credential_env
    assert launch.env_remove == ("CODEX_API_KEY", "OPENAI_API_KEY")
    assert launch.native_session_id is None
    assert launch.lane_id == "codex-4"
    assert set(tmp_path.iterdir()) == {prompt, attempt}
    assert list(attempt.iterdir()) == [Path(launch.stdin_path)]


def test_read_only_launch_can_omit_guard(tmp_path):
    """C-12.3 A read-only launch without a guard does not invent a hooks override."""
    (tmp_path / "prompt").write_bytes(b"Caller prompt.\n")
    launch = CodexAdapter().build_launch(
        _job(tmp_path, tmp_path / "prompt"), "job/a1", tmp_path, _lane(tmp_path / "home"),
        {"CODEX_HOME": str(tmp_path / "home")}, MODEL, None, tmp_path / "prompt", None,
    )
    assert not any(value.startswith("hooks=") for value in launch.argv)


def test_only_a_read_only_launch_runs_outside_a_repository(tmp_path):
    """A read-only job may read a folder that is not a repository: `codex exec`
    gets --skip-git-repo-check (it otherwise exits at once, "Not inside a trusted
    directory"; 12 jobs on 2026-09-24). A writable launch never does."""
    (tmp_path / "prompt").write_bytes(b"Caller prompt.\n")
    read_only = CodexAdapter().build_launch(
        _job(tmp_path, tmp_path / "prompt"), "job/a1", tmp_path, _lane(tmp_path / "home"),
        {"CODEX_HOME": str(tmp_path / "home")}, MODEL, None, tmp_path / "prompt", None,
    )
    assert read_only.argv.count("--skip-git-repo-check") == 1
    assert read_only.argv[read_only.argv.index("--sandbox") + 1] == "read-only"
    writable = CodexAdapter().build_launch(
        _job(tmp_path, tmp_path / "prompt", Sandbox.WORKSPACE_WRITE), "job/a2", tmp_path, _lane(tmp_path / "home"),
        {"CODEX_HOME": str(tmp_path / "home")}, MODEL, None, tmp_path / "prompt", "hooks={}",
    )
    assert "--skip-git-repo-check" not in writable.argv


@pytest.mark.parametrize("sandbox,network,isolated,expected", [
    (Sandbox.WORKSPACE_WRITE, True, False, True),
    (Sandbox.WORKSPACE_WRITE, False, False, False),
    (Sandbox.READ_ONLY, True, False, False),
])
def test_d260_only_a_writable_job_the_policy_allows_reaches_the_network(tmp_path, sandbox, network, isolated,
                                                                         expected):
    """d260: `sandbox_workspace_write.network_access=true` on writable launches
    when the policy says so (live 2026-09-25: HTTP 200 with it, "Could not
    resolve host" without); never on a read-only one."""
    import dataclasses
    (tmp_path / "prompt").write_bytes(b"Caller prompt.\n")
    job = dataclasses.replace(_job(tmp_path, tmp_path / "prompt", sandbox), network=network, isolated_review=isolated)
    launch = CodexAdapter().build_launch(job, "job/a1", tmp_path, _lane(tmp_path / "home"),
                                         {"CODEX_HOME": str(tmp_path / "home")}, MODEL, None, tmp_path / "prompt",
                                         "hooks={}")
    overrides = [launch.argv[i + 1] for i, value in enumerate(launch.argv) if value == "-c"]
    assert ("sandbox_workspace_write.network_access=true" in overrides) is expected
    # C-23.6: with the network open, write_stdin (unseen by the guard) is closed.
    assert ("features.unified_exec=false" in overrides) is expected


def test_c23_6_the_unified_exec_switch_reaches_exec_launches(tmp_path, monkeypatch):
    (tmp_path / "prompt").write_bytes(b"Caller prompt.\n")
    def overrides():
        launch = CodexAdapter().build_launch(_job(tmp_path, tmp_path / "prompt"), "job/a1", tmp_path,
                                             _lane(tmp_path / "home"), {"CODEX_HOME": str(tmp_path / "home")},
                                             MODEL, None, tmp_path / "prompt", None)
        return [launch.argv[i + 1] for i, value in enumerate(launch.argv) if value == "-c"]
    monkeypatch.delenv("SUBFLEET_CODEX_UNIFIED_EXEC", raising=False)
    assert "features.unified_exec=false" not in overrides()
    monkeypatch.setenv("SUBFLEET_CODEX_UNIFIED_EXEC", "off")
    assert "features.unified_exec=false" in overrides()


def test_workspace_write_requires_guard_override(tmp_path):
    """C-14.3 An executable workspace-write launch requires the guard override."""
    with pytest.raises(AdapterError) as exc:
        CodexAdapter().build_launch(
            _job(tmp_path, tmp_path / "prompt", Sandbox.WORKSPACE_WRITE), "job/a1", tmp_path,
            _lane(tmp_path / "home"), {"CODEX_HOME": str(tmp_path / "home")},
            MODEL, None, tmp_path / "prompt", None,
        )
    assert exc.value.code == 7
    assert exc.value.fix


@pytest.mark.parametrize("sandbox", list(Sandbox))
def test_resume_launch_keeps_home_sandbox_and_guard(tmp_path, sandbox):
    """C-12.3 C-14.3 Native resume preserves the lane home, sandbox and guard override."""
    home = tmp_path / "lane-home"
    prompt = tmp_path / "continuation.md"
    prompt.write_bytes(b"Continue the work.\n")
    launch = CodexAdapter().resume_launch(
        _job(tmp_path, prompt, sandbox), "job/a2", tmp_path / "a2", _lane(home),
        {"CODEX_HOME": str(home)}, THREAD, prompt, GUARD_OVERRIDE,
    )
    assert launch is not None
    assert launch.argv[:2] == ("codex", "exec")
    assert launch.argv[launch.argv.index("resume") + 1] == THREAD
    assert launch.env_add["CODEX_HOME"] == str(home)
    assert launch.argv[launch.argv.index("--sandbox") + 1] == sandbox.value
    assert GUARD_OVERRIDE in launch.argv
    assert "--json" in launch.argv
    assert launch.stdin_path == str(tmp_path / "a2" / "prompt.sent.md")
    assert Path(launch.stdin_path).read_bytes() == prompt.read_bytes()
    assert launch.cwd == str(tmp_path)
    assert launch.native_session_id == THREAD
    assert launch.env_remove == ("CODEX_API_KEY", "OPENAI_API_KEY")
    assert launch.lane_id == "codex-4"


def test_resume_keeps_native_model_instead_of_forwarding_policy_alias(tmp_path):
    """C-1.6 C-12.3 Native resume preserves the thread model instead of sending an unresolved policy pin."""
    home = tmp_path / "lane-home"
    prompt = tmp_path / "continuation.md"
    prompt.write_bytes(b"Continue the work.\n")
    job = replace(_job(tmp_path, prompt), pinned_model="astra")
    launch = CodexAdapter().resume_launch(
        job, "job/a2", tmp_path / "a2", _lane(home), {"CODEX_HOME": str(home)},
        THREAD, prompt, GUARD_OVERRIDE,
    )
    assert "-m" not in launch.argv
    assert "astra" not in launch.argv
    assert launch.argv[-3:] == ("resume", THREAD, "-")


@pytest.mark.parametrize("sandbox", list(Sandbox))
@pytest.mark.parametrize("network", [False, True])
def test_resume_launch_names_its_sandbox_once_before_the_resume_subcommand(tmp_path, sandbox, network):
    """C-12.3 Codex 0.172.0 restores the saved sandbox unless the launch selects one explicitly (89feadf3cc).

    The explicit `--sandbox` before `resume` gives Subfleet control of the resume sandbox.
    """
    home = tmp_path / "lane-home"
    prompt = tmp_path / "continuation.md"
    prompt.write_bytes(b"Continue the work.\n")
    job = replace(_job(tmp_path, prompt, sandbox), network=network)
    launch = CodexAdapter().resume_launch(
        job, "job/a2", tmp_path / "a2", _lane(home), {"CODEX_HOME": str(home)},
        THREAD, prompt, GUARD_OVERRIDE,
    )
    assert launch is not None
    argv = launch.argv
    assert argv.count("--sandbox") == 1
    assert argv[argv.index("--sandbox") + 1] == sandbox.value
    assert argv.count("resume") == 1
    assert argv[-3:] == ("resume", THREAD, "-")
    assert not {"-C", "--cd", "--remote", "--remote-auth-token-env"}.intersection(argv)
    if sandbox == Sandbox.WORKSPACE_WRITE and network:
        assert "sandbox_workspace_write.network_access=true" in argv


APPROVAL_NEVER = 'approval_policy="never"'


def assert_approvals_off(argv):
    """`-c approval_policy="never"` once among the options (before any `resume`), and no
    other `-c`/`--config` or flag that sets the approval policy or its reviewer."""
    argv = list(argv)
    stop = argv.index("resume") if "resume" in argv else len(argv)
    configs = [(at, argv[at + 1]) for at, arg in enumerate(argv[:-1]) if arg in ("-c", "--config")]
    ours = [at for at, value in configs if value == APPROVAL_NEVER]
    assert len(ours) == 1, f"{APPROVAL_NEVER} appears {len(ours)} times"
    assert ours[0] < stop
    others = [value for _, value in configs if value != APPROVAL_NEVER
              and value.split("=", 1)[0].strip() in {"approval_policy", "approvals_reviewer"}]
    assert not others
    assert not any(arg.startswith(("--config=", "--ask-for-approval", "--dangerously")) for arg in argv)


@pytest.mark.parametrize("resume", [False, True], ids=["fresh", "resume"])
@pytest.mark.parametrize("sandbox,full_access", [
    (Sandbox.READ_ONLY, False), (Sandbox.WORKSPACE_WRITE, False), (Sandbox.WORKSPACE_WRITE, True),
], ids=["read-only", "workspace-write", "full-access"])
@pytest.mark.parametrize("network", [False, True])
def test_every_exec_launch_turns_approvals_off_before_resume(tmp_path, resume, sandbox, full_access, network):
    """C-12.3 D-CODEX-0177 codex-cli 0.174.0 (#63515) stopped forcing `never` on exec, and
    0.175.0 (#65236) routes an eligible OpenAI session's approvals to the automatic
    reviewer, which can approve a sandbox escape. Every launch, fresh or resumed, sets
    `never` itself."""
    home = tmp_path / "lane-home"
    prompt = tmp_path / "prompt.md"
    prompt.write_bytes(b"Caller prompt.\n")
    job = replace(_job(tmp_path, prompt, sandbox), network=network, full_access=full_access)
    adapter, credential = CodexAdapter(), {"CODEX_HOME": str(home)}
    if resume:
        launch = adapter.resume_launch(job, "job/a2", tmp_path / "a2", _lane(home), credential, THREAD, prompt,
                                       GUARD_OVERRIDE)
        assert launch.argv[-3:] == ("resume", THREAD, "-")
    else:
        launch = adapter.build_launch(job, "job/a1", tmp_path / "a1", _lane(home), credential, MODEL, "high",
                                      prompt, GUARD_OVERRIDE)
    assert launch.argv[launch.argv.index("--sandbox") + 1] == ("danger-full-access" if full_access
                                                                else sandbox.value)
    assert_approvals_off(launch.argv)


def test_an_isolated_review_turns_approvals_off_too(tmp_path, monkeypatch):
    """C-12.3 C-23.2 D-CODEX-0177 The isolated review's own configuration keeps the key.
    An isolated review never resumes (`isolation-resume-codex`)."""
    monkeypatch.setattr(os, "environ", {"PATH": "/usr/bin:/bin"})
    folder, home = tmp_path / "review", tmp_path / "lane-home"
    folder.mkdir()
    home.mkdir()
    prompt = tmp_path / "prompt.md"
    prompt.write_bytes(b"Review this.\n")
    job = replace(_job(folder, prompt), task="review", isolated_review=True, review_root=str(folder))
    adapter, credential = CodexAdapter(), {"CODEX_HOME": str(home)}
    adapter.isolation_inspector = lambda *args, **kwargs: (
        {"requirements": None}, {"layers": [{"name": {"type": "user"}, "config": {}}]}, [])
    launch = adapter.build_launch(job, "job/a1", tmp_path / "a1", _lane(home), credential, MODEL, None, prompt, None)
    assert "--ignore-user-config" in launch.argv
    assert_approvals_off(launch.argv)


def test_authentication_precedes_admission_and_quota(tmp_path):
    """C-9.2 C-9.3 A revoked refresh token beats concurrent admission and quota errors."""
    launch = _events(tmp_path, {"type": "turn.failed", "error": {"message": "You've hit your usage limit."}},
                     {"type": "error", "message": "Your refresh token was revoked."},
                     stderr="content filter blocked the response\n")
    outcome = CodexAdapter().classify(tmp_path, launch, _exit())
    assert outcome.cls == OutcomeClass.AUTH_DEAD
    assert outcome.closure is None


def test_a_refused_api_key_is_dead_authentication_not_a_transient_failure(tmp_path):
    """C-9.2: the lane's credential refused outright (the event codex-3 emitted on
    every attempt, 2026-09-25) is AUTH_DEAD, so the lane leaves routing instead of
    each job spending its attempts on it; a bare 401 is still transient."""
    message = ("unexpected status 401 Unauthorized: Incorrect API key provided: sk-svcac****fvMA. "
               "You can find your API key at https://platform.openai.com/account/api-keys.")
    launch = _events(tmp_path, {"type": "error", "message": f"Reconnecting... 5/5 ({message})"},
                     {"type": "turn.failed", "error": {"message": message}})
    assert CodexAdapter().classify(tmp_path, launch, _exit(rc=1)).cls == OutcomeClass.AUTH_DEAD


def test_content_filter_admission_precedes_quota(tmp_path):
    """C-9.2 C-4.5 Admission content filtering takes precedence over quota-looking evidence."""
    launch = _events(tmp_path, {"type": "turn.failed", "error": {"message": "You've hit your usage limit."}},
                     stderr="Request blocked by content filter.\n")
    outcome = CodexAdapter().classify(tmp_path, launch, _exit())
    assert outcome.cls == OutcomeClass.CONTENT_FILTER
    assert outcome.closure is None


@pytest.mark.parametrize("message", [
    "Server returned HTTP 503 Service Unavailable", "HTTP 500 Internal Server Error",
    "stream disconnected before completion", "The model is at capacity. Try again later.",
    "DNS resolution failed for chatgpt.com", "TLS certificate verification failed",
    "unexpected status 401 Unauthorized from responses endpoint",
])
def test_transient_failures_do_not_close_lane(tmp_path, message):
    """C-9.3 C-9.5 Network/capacity errors and a non-usage 401 are transient without a closure."""
    launch = _events(tmp_path, {"type": "error", "message": message})
    outcome = CodexAdapter().classify(tmp_path, launch, _exit())
    assert outcome.cls == OutcomeClass.TRANSIENT
    assert outcome.closure is None


@pytest.mark.parametrize("message", [
    "content filter blocked this request", "trusted access is required",
    "I can't help with that request", "I can’t assist with that request",
    "This content was flagged for possible cybersecurity risk. If this seems wrong, try rephrasing your request.",
    "apply for Daybreak access via https://platform.openai.com/settings/organization/status-and-access",
])
def test_content_filter_variants_are_not_transient(tmp_path, message):
    """C-9.2 C-4.5 v1 content-filter refusals are classified for reconciliation, not retry."""
    launch = _events(tmp_path, stderr=message)
    outcome = CodexAdapter().classify(tmp_path, launch, _exit())
    assert outcome.cls == OutcomeClass.CONTENT_FILTER
    assert outcome.closure is None


CYBER_FLAGS = (
    "This content was flagged for possible cybersecurity risk.",
    "If you're doing authorized security work, apply for Daybreak access before retrying.",
    "This request was flagged for possible cyber risk",
)
SURROUNDING = st.text(alphabet=st.characters(categories=("Ll", "Lu", "Nd", "Zs", "Po")), max_size=60)
CASES = st.sampled_from((str, str.lower, str.upper))


@pytest.mark.parametrize("line", [
    "Error loading config /Users/someone/daybreak access/config.toml: permission denied",
    "warning: cache entry flagged for possible disk risk; rebuilding",
    "note: request flagged for possible latency risk, retrying transport",
])
def test_cli_diagnostics_naming_those_words_are_not_refusals(tmp_path, line):
    """C-9.2: the new refusal phrases need their refusal context; a diagnostic that only shares
    words with them is not a content-filter refusal (review of #160, P2)."""
    outcome = CodexAdapter().classify(tmp_path, _events(tmp_path, stderr=line + "\n"), _exit())
    assert outcome.cls != OutcomeClass.CONTENT_FILTER


def test_a_content_filter_refusal_asks_for_a_reworded_prompt(tmp_path):
    """C-4.5 invariant 39: the outcome detail, which the caller's notice carries, says to reword."""
    launch = _events(tmp_path, {"type": "turn.failed", "error": {"message": CYBER_FLAGS[0]}})
    outcome = CodexAdapter().classify(tmp_path, launch, _exit())
    assert outcome.cls == OutcomeClass.CONTENT_FILTER
    assert "reword" in outcome.detail and "not retried" in outcome.detail


@settings(deadline=None)  # each example writes and reads files; the deadline measured load, not the property
@given(flag=st.sampled_from(CYBER_FLAGS), case=CASES, before=SURROUNDING, after=SURROUNDING,
       as_event=st.booleans())
def test_cyber_flag_anywhere_in_a_failed_turn_is_content_filter(flag, case, before, after, as_event):
    """C-9.2 C-4.5 invariant: the provider's cyber flag, in any case and any surrounding text, in a
    turn.failed or on stderr, is `content-filter` with no closure. Authentication and an old CLI
    still come first (C-9.2 precedence), so messages matching those are set aside."""
    message = before + case(flag) + after
    failed = {"type": "turn.failed", "error": {"message": message}}
    # The classifier reads a failure event as its JSON text and stderr line by line; set aside
    # exactly what it would read as authentication or an old CLI, which C-9.2 ranks first.
    signal = json.dumps(failed, ensure_ascii=False) if as_event else message
    assume(not codex_module.AUTH_RE.search(signal) and not codex_module.OLD_CLI_RE.search(signal))
    with tempfile.TemporaryDirectory() as directory:
        attempt = Path(directory)
        if as_event:
            launch = _events(attempt, {"type": "thread.started", "thread_id": THREAD}, failed)
        else:
            launch = _events(attempt, stderr=message + "\n")
        outcome = CodexAdapter().classify(attempt, launch, _exit(1))
    assert outcome.cls == OutcomeClass.CONTENT_FILTER
    assert outcome.closure is None


@settings(deadline=None)
@given(flag=st.sampled_from(CYBER_FLAGS), case=CASES, before=SURROUNDING, after=SURROUNDING)
def test_cyber_flag_in_a_completed_answer_is_not_a_refusal(flag, case, before, after):
    """C-9.2 C-12.6 invariant: the model quoting the flag in its own answer on a completed turn
    is a successful deliverable, never a refusal."""
    text = "Report: " + before + case(flag) + after
    with tempfile.TemporaryDirectory() as directory:
        attempt = Path(directory)
        launch = _events(attempt, {"type": "thread.started", "thread_id": THREAD},
                         {"type": "item.completed", "item": {"type": "agent_message", "text": text}},
                         {"type": "turn.completed", "usage": {"input_tokens": 10, "output_tokens": 15}})
        outcome = CodexAdapter().classify(attempt, launch, _exit(0))
    assert outcome.cls == OutcomeClass.OK


# --- the provider refusing the model for capacity (C-9.5, D-CAP1) ------------------------------
#: Codex's wording on gpt-6.1-sol, 84 attempts from 2026-10-01 to 2026-10-13, each as an `error`
#: event and then the `turn.failed` that ended the turn (tests/fixtures/codex/model-at-capacity-sol).
CAPACITY = "Selected model is at capacity. Please try a different model."
RECONNECT_503 = ("Reconnecting... 2/5 (unexpected status 503 Service Unavailable: An error occurred while "
                 "processing your request. You can retry your request, or contact us through our help center "
                 "at help.openai.com if the error persists.)")


@pytest.mark.parametrize("where", ["turn.failed", "error", "stderr", "incident"])
@pytest.mark.parametrize("rc", [0, 1])
def test_c9_5_a_model_at_capacity_refusal_is_transient_and_marked(tmp_path, where, rc):
    """C-9.5, D-CAP1: the refusal, from a `turn.failed`, an `error` event or stderr, or in the
    incident's order (a recovered 503 reconnect, then the refusal), is `transient` with no closure
    and records `model_capacity`; the refusal, not the earlier reconnect, answers admission."""
    failed = {"type": "turn.failed", "error": {"message": CAPACITY}}
    error = {"type": "error", "message": CAPACITY}
    events = {"turn.failed": (failed,), "error": (error,), "stderr": (),
              "incident": ({"type": "error", "message": RECONNECT_503}, error, failed)}[where]
    launch = _events(tmp_path, {"type": "thread.started", "thread_id": THREAD}, {"type": "turn.started"},
                     {"type": "item.completed", "item": {"type": "agent_message", "text": "Working on it."}},
                     *events, stderr="Reading prompt from stdin...\n" + (f"ERROR: {CAPACITY}\n" if where == "stderr" else ""))
    outcome = CodexAdapter(now=lambda: NOW).classify(tmp_path, launch, _exit(rc))
    assert outcome.cls == OutcomeClass.TRANSIENT
    assert outcome.closure is None
    assert outcome.evidence["model_capacity"] is True
    assert outcome.evidence["model_answered"] is True
    assert outcome.native_session_id == THREAD
    admission = outcome.evidence["admission"]
    assert CAPACITY in (admission if isinstance(admission, str) else json.dumps(admission))
    assert "capacity" in outcome.detail and "different model" in outcome.detail


@pytest.mark.parametrize("complete", [False, True])
@pytest.mark.parametrize("rc", [0, 1])
def test_c9_2_terminal_capacity_refusal_wins_over_completion(tmp_path, complete, rc):
    """C-9.2, C-9.5: completion cannot undo the capacity turn.failed."""
    launch = _events(tmp_path,
                     {"type": "item.completed", "item": {"type": "agent_message", "text": "Interim output."}},
                     *([{"type": "turn.completed"}] if complete else []),
                     {"type": "turn.failed", "error": {"message": CAPACITY}})
    (tmp_path / "last.md").write_text("Leftover output.")
    outcome = CodexAdapter().classify(tmp_path, launch, _exit(rc))
    assert outcome.cls == OutcomeClass.TRANSIENT
    assert outcome.closure is None
    assert outcome.evidence["model_capacity"] is True
    assert outcome.evidence["turn_completed"] is complete
    assert outcome.evidence["last_event_type"] == "turn.failed"


def test_c9_5_the_incident_attempt_replays_to_a_marked_capacity_refusal():
    """D-CAP1: 20261013-024327-pr198-review-r6/a1 recorded its recovered 503 reconnect as admission
    evidence; replayed, the attempt is the capacity refusal that ended it."""
    directory = FIXTURES / "model-at-capacity-sol"
    launch = replace(_launch(directory), raw_stream_path=str(directory / "stdout"))
    outcome = CodexAdapter(now=lambda: NOW).classify(directory, launch, _exit(1))
    assert (outcome.cls, outcome.closure, outcome.evidence["model_capacity"]) == (OutcomeClass.TRANSIENT, None, True)
    assert outcome.evidence["admission"] == {"type": "error", "message": CAPACITY}


@pytest.mark.parametrize("message", [
    RECONNECT_503, "Server returned HTTP 503 Service Unavailable", "HTTP 500 Internal Server Error",
    "stream disconnected before completion: websocket closed by server",
    "Reconnecting... 3/5 (workspace routing discovery timed out)",
    "Our servers are at capacity right now; retry shortly", "capacity exceeded on the upstream gateway",
    "DNS resolution failed for chatgpt.com", "unexpected status 401 Unauthorized from responses endpoint",
])
@pytest.mark.parametrize("as_event", [True, False])
def test_c9_5_other_transient_failures_stay_unmarked(tmp_path, message, as_event):
    """C-9.5: every other transient text, a server's capacity included, stays `transient` with no
    closure and no `model_capacity`: only the model's own refusal steers a job (D-CAP1)."""
    launch = (_events(tmp_path, {"type": "error", "message": message}, {"type": "turn.failed", "error": {"message": message}})
              if as_event else _events(tmp_path, stderr=message + "\n"))
    outcome = CodexAdapter().classify(tmp_path, launch, _exit(1))
    assert outcome.cls == OutcomeClass.TRANSIENT
    assert outcome.closure is None
    assert "model_capacity" not in outcome.evidence


@pytest.mark.parametrize("line", [
    # A reconnect Codex printed during the incident's turns; as a last word it reads `unknown`.
    "Reconnecting... 1/5 (We’re currently experiencing high demand, which may cause temporary errors.)",
    # Codex's tool router echoing a file of the job's own (seen on stderr, 2026-10-12).
    "ERROR codex_core::tools::router: error=apply_patch verification failed: Failed to find expected "
    "lines in scripts/joint-capacity-use.ts",
    "capacity planning: the model reads at 40% of capacity",
])
def test_c9_5_text_that_is_not_the_models_refusal_never_marks_it(tmp_path, line):
    """C-9.5: whatever class these get, none is the model refusing the job for capacity."""
    outcome = CodexAdapter().classify(tmp_path, _events(tmp_path, stderr=line + "\n"), _exit(1))
    assert "model_capacity" not in outcome.evidence
    assert outcome.closure is None


@pytest.mark.parametrize("payload", [CAPACITY, "ERROR: " + CAPACITY])
@pytest.mark.parametrize("multiline", [False, True])
def test_c9_5_quoted_tool_stderr_never_marks_capacity(tmp_path, payload, multiline):
    prefix = "ERROR codex_core::tools::router: error=apply_patch verification failed: Failed to find expected lines:"
    stderr = prefix + ("\n" if multiline else " ") + payload + "\n"
    launch = _events(tmp_path, {"type": "turn.failed", "error": {"message": "stream disconnected before completion"}},
                     stderr=stderr)
    outcome = CodexAdapter().classify(tmp_path, launch, _exit(1))
    assert outcome.cls == OutcomeClass.TRANSIENT
    assert "model_capacity" not in outcome.evidence


@pytest.mark.parametrize("where", ["error", "turn.failed"])
@pytest.mark.parametrize("payload", ["metadata", "tool_output"])
def test_c9_5_failure_event_payload_outside_its_message_never_marks_capacity(tmp_path, where, payload):
    event = {"type": where, payload: CAPACITY}
    if where == "error":
        event["message"] = "stream disconnected before completion"
    else:
        event["error"] = {"message": "stream disconnected before completion"}
    outcome = CodexAdapter().classify(tmp_path, _events(tmp_path, event), _exit(1))
    assert outcome.cls == OutcomeClass.TRANSIENT
    assert "model_capacity" not in outcome.evidence


@pytest.mark.parametrize("stderr", ["", "ERROR: " + CAPACITY])
def test_c9_5_capacity_in_tool_output_never_marks_capacity(tmp_path, stderr):
    launch = _events(tmp_path,
                     {"type": "item.completed", "item": {"type": "command_execution", "aggregated_output": CAPACITY}},
                     {"type": "turn.failed", "error": {"message": "stream disconnected before completion"}},
                     stderr="" if not stderr else "ERROR codex_core::tools::router: tool failed\n" + stderr)
    outcome = CodexAdapter().classify(tmp_path, launch, _exit(1))
    assert outcome.cls == OutcomeClass.TRANSIENT
    assert "model_capacity" not in outcome.evidence


@pytest.mark.parametrize("message,expected", [
    ("You've hit your usage limit.", OutcomeClass.LIMITED),
    ("Incorrect API key provided: sk-proj-****", OutcomeClass.AUTH_DEAD),
    ("This content was flagged for possible cybersecurity risk.", OutcomeClass.CONTENT_FILTER),
])
def test_c9_2_a_capacity_refusal_beside_a_stronger_verdict_keeps_that_verdict(tmp_path, message, expected):
    """C-9.2 precedence: authentication, content and quota still answer first; the capacity
    refusal beside them marks nothing."""
    launch = _events(tmp_path, {"type": "error", "message": CAPACITY}, {"type": "turn.failed", "error": {"message": message}})
    outcome = CodexAdapter(now=lambda: NOW).classify(tmp_path, launch, _exit(1))
    assert outcome.cls == expected
    assert "model_capacity" not in outcome.evidence


@pytest.mark.parametrize("as_event", [True, False])
def test_c9_2_a_recovered_capacity_error_before_a_completed_answer_is_success(tmp_path, as_event):
    """C-9.2: a capacity error Codex recovered from, before a completed turn and a deliverable, is `ok`."""
    launch = _events(tmp_path, *([{"type": "error", "message": CAPACITY}] if as_event else []),
                     {"type": "item.completed", "item": {"type": "agent_message", "text": "Done after retrying."}},
                     {"type": "turn.completed", "usage": {"input_tokens": 10, "output_tokens": 15}},
                     stderr="" if as_event else CAPACITY)
    outcome = CodexAdapter().classify(tmp_path, launch, _exit(0))
    assert outcome.cls == OutcomeClass.OK
    assert "model_capacity" not in outcome.evidence


CAPACITY_SPELLINGS = (CAPACITY, "The model is at capacity. Please try again later.", "model at capacity",
                      "Selected model is currently at capacity", "error code: model_at_capacity")


@settings(max_examples=40, derandomize=True, database=None, deadline=None)
@given(refusal=st.sampled_from(CAPACITY_SPELLINGS), case=CASES, after=SURROUNDING,
       where=st.sampled_from(("turn.failed", "error", "stderr")))
def test_c9_5_the_refusal_anywhere_the_cli_reports_it_is_marked(refusal, case, after, where):
    """The message starts with the provider's refusal; following details may vary."""
    message = case(refusal) + " " + after
    event = ({"type": where, "message": message} if where == "error"
             else {"type": "turn.failed", "error": {"message": message}})
    assume(not any(regex.search(message) for regex in (codex_module.AUTH_RE, codex_module.OLD_CLI_RE,
                                                       codex_module.CONTENT_RE, codex_module.LIMIT_RE)))
    with tempfile.TemporaryDirectory() as directory:
        attempt = Path(directory)
        launch = (_events(attempt, stderr="ERROR: " + message + "\n") if where == "stderr"
                  else _events(attempt, {"type": "thread.started", "thread_id": THREAD}, event))
        outcome = CodexAdapter(now=lambda: NOW).classify(attempt, launch, _exit(1))
    assert outcome.cls == OutcomeClass.TRANSIENT
    assert outcome.closure is None
    assert outcome.evidence["model_capacity"] is True


@settings(deadline=None)
@given(refusal=st.sampled_from(CAPACITY_SPELLINGS), case=CASES, before=SURROUNDING, after=SURROUNDING,
       rc=st.sampled_from((0, 1)))
def test_c9_2_the_models_own_words_never_mark_capacity(refusal, case, before, after, rc):
    """C-9.2 invariant: the model quoting the refusal in its own messages marks nothing, whether the
    turn completed (`ok`) or a stream disconnect ended it (`transient`, unmarked)."""
    text = " ".join(("Report:", before, case(refusal), after))
    ending =({"type": "turn.completed", "usage": {"input_tokens": 10, "output_tokens": 15}} if rc == 0 else
              {"type": "turn.failed", "error": {"message": "stream disconnected before completion"}})
    with tempfile.TemporaryDirectory() as directory:
        attempt = Path(directory)
        launch = _events(attempt, {"type": "thread.started", "thread_id": THREAD},
                         {"type": "item.completed", "item": {"type": "agent_message", "text": text}}, ending)
        outcome = CodexAdapter().classify(attempt, launch, _exit(rc))
    assert outcome.cls == (OutcomeClass.OK if rc == 0 else OutcomeClass.TRANSIENT)
    assert "model_capacity" not in outcome.evidence


def test_model_scoped_limit_keeps_reported_reset(tmp_path):
    """C-9.4 C-9.6 A structured model rejection closes that model until the exact provider clock."""
    reset = datetime(2026, 9, 6, 15, 0, tzinfo=UTC)
    launch = _events(tmp_path, {"type": "thread.started", "thread_id": THREAD},
                     {"type": "turn.failed", "error": {"message": "You've hit your usage limit.",
                      "scope": MODEL, "resets_at": int(reset.timestamp())}})
    outcome = CodexAdapter(now=lambda: NOW).classify(tmp_path, launch, _exit())
    assert outcome.cls == OutcomeClass.LIMITED
    assert outcome.native_session_id == THREAD
    assert outcome.closure is not None
    assert outcome.closure.scope == MODEL
    assert outcome.closure.clock_source == ClockSource.REPORTED
    assert outcome.closure.until_at == "2026-09-06T15:00:00Z"
    assert outcome.closure.source_event


def test_unreported_limit_clock_is_one_hour_and_marked_guessed(tmp_path):
    """C-9.4 A clockless limit closes the account for precisely one guessed hour."""
    launch = _events(tmp_path, stderr="Usage limit reached.\n")
    outcome = CodexAdapter(now=lambda: NOW).classify(tmp_path, launch, _exit())
    assert outcome.cls == OutcomeClass.LIMITED
    assert outcome.closure is not None
    assert outcome.closure.scope == "account"
    assert outcome.closure.clock_source == ClockSource.GUESSED
    until = datetime.fromisoformat(outcome.closure.until_at.replace("Z", "+00:00"))
    assert until == NOW + timedelta(hours=1)


@pytest.mark.parametrize("scope", ["key", "project", "organization"])
@pytest.mark.parametrize("where", ["error", "turn.failed", "stderr", "stderr-429"])
def test_api_spend_limit_is_limited_with_an_account_closure(tmp_path, scope, where):
    """C-9.2 C-9.4 The three Codex 0.172.0 spend-limit messages close the account for one guessed hour."""
    message = f"Your API {scope} has reached its spend limit."
    if where == "turn.failed":
        launch = _events(tmp_path, {"type": "turn.failed", "error": {"message": message}})
    elif where == "stderr":
        launch = _events(tmp_path, stderr=message + "\n")
    else:
        stderr = "ERROR: unexpected status 429 Too Many Requests\n" if where == "stderr-429" else ""
        launch = _events(tmp_path, {"type": "thread.started", "thread_id": THREAD}, {"type": "turn.started"},
                         {"type": "error", "message": message}, stderr=stderr)
    outcome = CodexAdapter(now=lambda: NOW).classify(tmp_path, launch, _exit())
    assert outcome.cls == OutcomeClass.LIMITED
    assert outcome.closure is not None
    assert outcome.closure.scope == "account"
    assert outcome.closure.clock_source == ClockSource.GUESSED
    until = datetime.fromisoformat(outcome.closure.until_at.replace("Z", "+00:00"))
    assert until == NOW + timedelta(hours=1)
    assert outcome.closure.reason.value == "provider-limit"
    assert outcome.closure.lane_id == "codex-4"
    if where == "stderr-429":
        assert outcome.cls is not OutcomeClass.TRANSIENT


@pytest.mark.parametrize("message", [
    "Error code: api_key_spend_limit_exceeded",
    "Error code: project_spend_limit_exceeded",
    "Error code: organization_spend_limit_exceeded",
    "codexErrorInfo: organizationSpendLimitExceeded",
])
def test_spend_limit_codes_are_limited(tmp_path, message):
    """C-9.2 C-9.4 Spend-limit codes and kinds in stderr are provider-limit evidence."""
    launch = _events(tmp_path, stderr=message + "\n")
    outcome = CodexAdapter(now=lambda: NOW).classify(tmp_path, launch, _exit(1))
    assert outcome.cls == OutcomeClass.LIMITED
    assert outcome.closure is not None
    assert outcome.closure.reason.value == "provider-limit"


def test_spend_limit_code_diagnostic_keeps_its_own_reported_reset(tmp_path):
    message = "Error code: project_spend_limit_exceeded. Try again at 2026-09-05T17:00:00Z"
    launch = _events(tmp_path, stderr=f"{message}\n")
    outcome = CodexAdapter(now=lambda: NOW).classify(tmp_path, launch, _exit())
    assert outcome.cls == OutcomeClass.LIMITED
    assert outcome.closure.clock_source == ClockSource.REPORTED
    assert outcome.closure.until_at == "2026-09-05T17:00:00Z"


@pytest.mark.parametrize("quoted", [
    "ERROR: Your API project has reached its spend limit.",
    "Error code: project_spend_limit_exceeded",
])
def test_quoted_spend_refusal_in_multiline_tool_diagnostic_keeps_disconnect(tmp_path, quoted):
    stderr = f"ERROR codex_core::tools::router: tool verification failed\n{quoted}\n"
    launch = _events(tmp_path, {"type": "turn.failed", "error": {
        "message": "stream disconnected before completion"}}, stderr=stderr)
    outcome = CodexAdapter(now=lambda: NOW).classify(tmp_path, launch, _exit())
    assert outcome.cls == OutcomeClass.TRANSIENT
    assert outcome.closure is None
    assert outcome.evidence["quota"] is None


def test_quoted_spend_refusal_in_failure_metadata_keeps_disconnect(tmp_path):
    launch = _events(tmp_path, {"type": "turn.failed", "error": {
        "message": "stream disconnected before completion", "metadata": {
            "message": "Your API project has reached its spend limit.",
            "code": "project_spend_limit_exceeded",
        }}})
    outcome = CodexAdapter(now=lambda: NOW).classify(tmp_path, launch, _exit())
    assert outcome.cls == OutcomeClass.TRANSIENT
    assert outcome.closure is None
    assert outcome.evidence["quota"] is None


@pytest.mark.parametrize("message", [
    "Your API project has not reached its spend limit.",
    "The text 'Your API project has reached its spend limit.' was quoted in a diagnostic.",
    "Your API project has reached its spend limit. This is an example from the tool manual.",
    "projectSpendLimitExceeded",
    "Error code: project_spend_limit_exceeded_v2",
    "codexErrorInfo: unlisted_projectSpendLimitExceeded_v2",
])
@pytest.mark.parametrize("where", ["event", "stderr"])
def test_spend_mentions_and_unknown_codes_do_not_close_lane(tmp_path, message, where):
    launch = (_events(tmp_path, {"type": "turn.failed", "error": {"message": message}})
              if where == "event" else _events(tmp_path, stderr=f"{message}\n"))
    outcome = CodexAdapter(now=lambda: NOW).classify(tmp_path, launch, _exit())
    assert outcome.cls == OutcomeClass.UNKNOWN
    assert outcome.closure is None


@pytest.mark.parametrize("fields,expected", [
    ({"code": "api_key_spend_limit_exceeded"}, OutcomeClass.LIMITED),
    ({"codexErrorInfo": "projectSpendLimitExceeded"}, OutcomeClass.LIMITED),
    ({"codexErrorInfo": {"organizationSpendLimitExceeded": {}}}, OutcomeClass.LIMITED),
    ({"code": "project_spend_limit_exceeded_v2"}, OutcomeClass.UNKNOWN),
    ({"codexErrorInfo": "unlisted_projectSpendLimitExceeded_v2"}, OutcomeClass.UNKNOWN),
])
def test_spend_refusal_requires_an_exact_structured_code(tmp_path, fields, expected):
    launch = _events(tmp_path, {"type": "turn.failed", "error": {
        "message": "Request failed.", **fields}})
    outcome = CodexAdapter(now=lambda: NOW).classify(tmp_path, launch, _exit())
    assert outcome.cls == expected
    assert (outcome.closure is not None) is (expected == OutcomeClass.LIMITED)


@pytest.fixture
def classify_synthetic_failure(monkeypatch):
    path = Path("/nonexistent-subfleet-quota-attempt")
    adapter = CodexAdapter(now=lambda: NOW)
    monkeypatch.setattr(codex_module, "_stream_path", lambda *_: path)
    monkeypatch.setattr(adapter, "deliverable", lambda *_: b"Synthetic answer")

    def classify(*events, stderr="", rc=1):
        monkeypatch.setattr(codex_module, "_events", lambda *_, **_kw: iter(events))
        monkeypatch.setattr(adapter, "read_text", lambda _: stderr)
        return adapter.classify(path, _launch(path), _exit(rc))

    return classify


@pytest.mark.parametrize("quoted", [
    "Quota exceeded.",
    "ERROR: Insufficient credits.",
    "ERROR codex_core::review_nonexistent: Your API project has reached its spend limit.",
    "ERROR codex_core::client: Quota exceeded.",
])
def test_unframed_headers_and_quota_text_inside_tool_stderr_are_payload(classify_synthetic_failure, quoted):
    stderr = f"ERROR codex_core::tools::router: captured tool output\n{quoted}\n"
    outcome = classify_synthetic_failure(stderr=stderr)
    assert outcome.closure is None
    assert outcome.evidence["quota"] is None


@pytest.mark.parametrize("message", [
    '"Quota exceeded."',
    "Tool runner captured: Quota exceeded.",
    "The account has not reached its usage limit.",
    "The model still has credits available.",
    "The tool reported that credits are exhausted.",
])
@pytest.mark.parametrize("where", ["event", "stderr"])
def test_ambiguous_quota_and_credit_wording_does_not_close(classify_synthetic_failure, message, where):
    outcome = (classify_synthetic_failure({"type": "error", "message": message}) if where == "event"
               else classify_synthetic_failure(stderr=message))
    assert outcome.cls == OutcomeClass.UNKNOWN
    assert outcome.closure is None


@pytest.mark.parametrize("metadata", [
    {"metadata": {"error": {"message": "Quota exceeded.", "code": "insufficient_credits"}}},
    {"error": {"message": "Quota exceeded.", "code": "insufficient_credits"}},
])
def test_nonterminal_error_uses_only_its_own_provider_fields(classify_synthetic_failure, metadata):
    outcome = classify_synthetic_failure({"type": "error", "message": "Connection reset.", **metadata})
    assert outcome.cls == OutcomeClass.TRANSIENT
    assert outcome.closure is None


def test_legacy_quota_keeps_its_reason_scope_and_guessed_clock_beside_metadata(classify_synthetic_failure):
    outcome = classify_synthetic_failure({"type": "turn.failed", "error": {
        "message": "Usage limit reached.",
        "metadata": {"message": "Insufficient credits.", "scope": "nonexistent-metadata-model",
                     "resets_at": "2026-09-05T18:00:00Z"},
    }})
    assert outcome.cls == OutcomeClass.LIMITED
    assert (outcome.closure.reason.value, outcome.closure.scope, outcome.closure.clock_source,
            outcome.closure.until_at) == ("provider-limit", "account", ClockSource.GUESSED, "2026-09-05T13:00:00Z")


def test_provider_spend_refusal_after_multiline_tool_diagnostic_is_evidence(classify_synthetic_failure):
    stderr = (
        "ERROR codex_core::tools::router: tool verification failed\n"
        "ERROR: Your API organization has reached its spend limit.\n"
        "ERROR codex_core::review_nonexistent: Quota exceeded.\n"
        "2026-09-05T12:00:00Z ERROR codex_core::client: Your API project has reached its spend limit.\n"
    )
    outcome = classify_synthetic_failure(stderr=stderr)
    assert outcome.cls == OutcomeClass.LIMITED
    assert outcome.closure.source_event == stderr.splitlines()[-1]


def test_structured_quota_after_tool_output_still_closes_and_recovered_quota_can_succeed(classify_synthetic_failure):
    stderr = "ERROR codex_core::tools::router: tool output\nQuota exceeded.\n"
    refusal = {"type": "error", "message": "Insufficient credits."}
    outcome = classify_synthetic_failure(refusal, stderr=stderr)
    assert outcome.cls == OutcomeClass.LIMITED
    assert outcome.closure.reason.value == "credits"
    assert outcome.evidence["quota"] == refusal

    outcome = classify_synthetic_failure(refusal, {"type": "turn.completed"}, stderr=stderr, rc=0)
    assert outcome.cls == OutcomeClass.OK
    assert outcome.closure is None


@pytest.mark.parametrize("terminal,clock_source,until_at", [
    ({"message": "Your API project has reached its spend limit.", "model": "incidental-synthetic-model"},
     ClockSource.REPORTED, "2026-09-05T17:00:00Z"),
    ({"message": "Your API project has reached its spend limit.", "scope": "another-synthetic-model"},
     ClockSource.GUESSED, "2026-09-05T13:00:00Z"),
    ({"message": "Your API organization has reached its spend limit."},
     ClockSource.GUESSED, "2026-09-05T13:00:00Z"),
    ({"message": "stream disconnected before completion"}, ClockSource.GUESSED, "2026-09-05T13:00:00Z"),
])
def test_paired_spend_errors_use_a_clock_only_for_the_same_refusal(tmp_path, terminal, clock_source, until_at):
    launch = _events(tmp_path, {"type": "error", "message": "Your API project has reached its spend limit.",
                               "scope": "synthetic-model"},
                     {"type": "turn.failed", "message": "The turn failed.",
                      "error": {**terminal, "resets_at": "2026-09-05T17:00:00Z"}})
    outcome = CodexAdapter(now=lambda: NOW).classify(tmp_path, launch, _exit())
    assert outcome.cls == OutcomeClass.LIMITED
    assert outcome.closure.scope == "synthetic-model"
    assert outcome.closure.clock_source == clock_source
    assert outcome.closure.until_at == until_at
    assert json.loads(outcome.closure.source_event)["type"] == (
        "turn.failed" if clock_source == ClockSource.REPORTED else "error")


def test_spend_refusal_does_not_use_quoted_metadata_clock(tmp_path):
    launch = _events(tmp_path, {"type": "turn.failed", "error": {
        "message": "Your API project has reached its spend limit.",
        "scope": "synthetic-model", "metadata": {"resets_at": "2026-09-05T17:00:00Z"},
    }})
    outcome = CodexAdapter(now=lambda: NOW).classify(tmp_path, launch, _exit())
    assert outcome.cls == OutcomeClass.LIMITED
    assert outcome.closure.scope == "synthetic-model"
    assert outcome.closure.clock_source == ClockSource.GUESSED
    assert outcome.closure.until_at == "2026-09-05T13:00:00Z"


@pytest.mark.parametrize("nest_refusal", [False, True], ids=["outer-refusal", "nested-refusal"])
@pytest.mark.parametrize("paired", [False, True], ids=["one-event", "prior-error"])
def test_spend_quota_does_not_borrow_scope_or_reset_from_transport(classify_synthetic_failure, nest_refusal, paired):
    refusal = {"code": "project_spend_limit_exceeded", "model": "nonexistent-requested-model"}
    transport = {"message": "Connection reset.", "scope": "nonexistent-transport-model",
                 "resets_at": "2026-09-05T18:00:00Z"}
    outer, inner = (transport, refusal) if nest_refusal else (refusal, transport)
    terminal = {"type": "turn.failed", **outer, "error": inner}
    earlier = [{"type": "error", **refusal}] if paired else []

    outcome = classify_synthetic_failure(*earlier, terminal)
    assert outcome.cls == OutcomeClass.LIMITED
    assert (outcome.closure.scope, outcome.closure.clock_source, outcome.closure.until_at) == (
        "account", ClockSource.GUESSED, "2026-09-05T13:00:00Z")


@pytest.mark.parametrize("spend_first", [False, True])
def test_distinct_failure_events_do_not_share_quota_scope_or_clock(classify_synthetic_failure, spend_first):
    spend = {"code": "project_spend_limit_exceeded"}
    transport = {"message": "Connection reset.", "scope": "nonexistent-transport-model",
                 "resets_at": "2026-09-05T18:00:00Z"}
    first, last = (spend, transport) if spend_first else (transport, spend)
    outcome = classify_synthetic_failure({"type": "error", **first}, {"type": "turn.failed", "error": last})
    assert outcome.cls == OutcomeClass.LIMITED
    assert (outcome.closure.scope, outcome.closure.clock_source, outcome.closure.until_at) == (
        "account", ClockSource.GUESSED, "2026-09-05T13:00:00Z")


@pytest.mark.parametrize("code, message, reason", [
    ("project_spend_limit_exceeded", "Your API project has reached its spend limit.", "provider-limit"),
    ("usage_limit_reached", "Usage limit reached.", "provider-limit"),
    ("insufficient_credits", "Insufficient credits.", "credits"),
])
def test_only_a_reset_field_or_exact_reset_clause_on_the_refusal_can_supply_clock(
    classify_synthetic_failure, code, message, reason,
):
    refusal = {"code": code, "scope": "nonexistent-explicit-model"}
    for evidence in (
        {"message": message + " The example resets at 2026-09-05T18:00:00Z."},
        {"message": message + " Try again at 2026-09-05T18:00:00Z according to the example."},
        {"message": message, "extra": "Try again at 2026-09-05T18:00:00Z."},
    ):
        outcome = classify_synthetic_failure({"type": "turn.failed", "error": {**refusal, **evidence}})
        assert (outcome.closure.scope, outcome.closure.reason.value, outcome.closure.clock_source,
                outcome.closure.until_at) == ("nonexistent-explicit-model", reason, ClockSource.GUESSED,
                                              "2026-09-05T13:00:00Z")

    with_clock = {"type": "turn.failed", "error": {**refusal, "message": message + " Try again at 2026-09-05T14:00:00Z."}}
    outcome = classify_synthetic_failure(with_clock)
    assert (outcome.closure.clock_source, outcome.closure.until_at) == (ClockSource.REPORTED, "2026-09-05T14:00:00Z")


def test_quota_exceeded_wording_is_limited(tmp_path):
    """C-9.2 C-9.4 Codex 0.172.0 keeps the quota wording for insufficient quota and exhausted balance."""
    message = "Quota exceeded. Check your plan and billing details."
    launch = _events(tmp_path, {"type": "turn.failed", "error": {"message": message}})
    outcome = CodexAdapter(now=lambda: NOW).classify(tmp_path, launch, _exit())
    assert outcome.cls == OutcomeClass.LIMITED
    assert outcome.closure is not None
    assert outcome.closure.scope == "account"
    assert outcome.closure.clock_source == ClockSource.GUESSED
    assert outcome.closure.reason.value == "provider-limit"


def test_spend_limit_words_in_the_answer_are_not_failure_evidence(tmp_path):
    """C-9.2 A completed answer can discuss spend limits and still succeed."""
    text = "The API project has reached its spend limit (project_spend_limit_exceeded)."
    launch = _events(tmp_path, {"type": "thread.started", "thread_id": THREAD},
                     {"type": "item.completed", "item": {"type": "agent_message", "text": text}},
                     {"type": "turn.completed"})
    outcome = CodexAdapter(now=lambda: NOW).classify(tmp_path, launch, _exit(0))
    assert outcome.cls == OutcomeClass.OK
    assert outcome.closure is None


def test_success_text_is_not_failure_evidence(tmp_path):
    """C-9.2 C-12.6 An agent discussing limit/auth/filter errors is still a successful deliverable."""
    text = "The tests cover refresh token was revoked, usage limit reached, and content filter failures."
    launch = _events(tmp_path, {"type": "thread.started", "thread_id": THREAD},
                     {"type": "item.completed", "item": {"type": "agent_message", "text": text}},
                     {"type": "turn.completed", "usage": {"input_tokens": 10, "output_tokens": 15}})
    outcome = CodexAdapter().classify(tmp_path, launch, _exit(0))
    assert outcome.cls == OutcomeClass.OK
    assert outcome.closure is None
    assert outcome.native_session_id == THREAD


def test_recovered_stream_error_allows_completed_success(tmp_path):
    """C-9.2 C-9.5 A recovered transport error does not override a completed successful admission."""
    launch = _events(tmp_path, {"type": "error", "message": "stream disconnected before completion"},
                     {"type": "item.completed", "item": {"type": "agent_message", "text": "Recovered and done."}},
                     {"type": "turn.completed"})
    outcome = CodexAdapter().classify(tmp_path, launch, _exit(0))
    assert outcome.cls == OutcomeClass.OK
    assert outcome.closure is None


@pytest.mark.parametrize("message,expected", [
    ("You've hit your usage limit.", OutcomeClass.LIMITED),
    ("Unrecognized terminal failure", OutcomeClass.UNKNOWN),
])
def test_terminal_failure_wins_over_zero_rc_and_leftover_deliverable(tmp_path, message, expected):
    """C-9.2 C-12.6 A terminal failure cannot be accepted because rc is zero and an older file exists."""
    launch = _events(tmp_path, {"type": "turn.failed", "error": {"message": message}})
    (tmp_path / "last.md").write_text("Left over from before the failure.")
    outcome = CodexAdapter(now=lambda: NOW).classify(tmp_path, launch, _exit(0))
    assert outcome.cls == expected
    assert outcome.evidence["rc"] == 0


@pytest.mark.parametrize("stream,expected", [
    ("", OutcomeClass.TRANSIENT), ("not json\n", OutcomeClass.TRANSIENT),
    ('{"type":"turn.completed"}\n', OutcomeClass.UNKNOWN),
])
def test_zero_rc_without_deliverable(tmp_path, stream, expected):
    """C-9.2 C-12.6 An unfinished turn retries; a completed empty turn stays unknown,
    and a completion frame cannot manufacture a deliverable."""
    launch = _launch(tmp_path)
    Path(launch.raw_stream_path).write_text(stream)
    (tmp_path / "last.md").write_bytes(b"")
    outcome = CodexAdapter().classify(tmp_path, launch, _exit(0))
    assert outcome.cls == expected
    assert CodexAdapter().deliverable(tmp_path, launch, outcome) is None
    assert outcome.evidence["rc"] == 0


def test_nonzero_rc_cannot_be_success_with_partial_deliverable(tmp_path):
    """C-9.2 C-12.6 A partial artifact does not turn an unclassified nonzero exit into success."""
    (tmp_path / "last.md").write_text("Partial result")
    outcome = CodexAdapter().classify(tmp_path, _launch(tmp_path), _exit(17, 15))
    assert outcome.cls == OutcomeClass.UNKNOWN
    assert outcome.evidence["rc"] == 17
    assert outcome.evidence["signal"] == 15


def test_spawn_failure_keeps_provider_exit_receipt(tmp_path):
    """C-5.2 C-9.2 A spawn failure stays unknown with its raw receipt for diagnosis."""
    outcome = CodexAdapter().classify(tmp_path, _launch(tmp_path), _exit(127, spawn_error="No such file"))
    assert outcome.cls == OutcomeClass.UNKNOWN
    assert outcome.evidence["rc"] == 127
    assert "No such file" in str(outcome.evidence)


def test_deliverable_prefers_exact_last_file_bytes(tmp_path):
    """C-12.6 Last-message capture preserves bytes and takes precedence over stream text."""
    launch = _events(tmp_path, {"type": "item.completed", "item": {"type": "agent_message", "text": "older"}})
    payload = b"# Final report\r\n\nExact bytes: \xff\n"
    (tmp_path / "last.md").write_bytes(payload)
    assert CodexAdapter().deliverable(tmp_path, launch, Outcome(OutcomeClass.OK, "done")) == payload


def test_deliverable_falls_back_to_last_completed_agent_message(tmp_path):
    """C-12.6 Empty last.md falls back to the final completed agent message, ignoring tools."""
    launch = _events(tmp_path,
                     {"type": "item.completed", "item": {"type": "agent_message", "text": "earlier"}},
                     {"type": "item.completed", "item": {"type": "agent_message", "text": "Final π\n"}},
                     {"type": "item.completed", "item": {"type": "command_execution", "aggregated_output": "tool output"}})
    (tmp_path / "last.md").write_bytes(b"")
    assert CodexAdapter().deliverable(tmp_path, launch, Outcome(OutcomeClass.OK, "done")) == "Final π\n".encode()


def test_deliverable_missing_is_none(tmp_path):
    """C-12.6 No final-message file or completed agent item means no deliverable."""
    assert CodexAdapter().deliverable(tmp_path, _launch(tmp_path), Outcome(OutcomeClass.UNKNOWN, "empty")) is None


@pytest.mark.parametrize("served,expected", [(MODEL, Attestation.ATTESTED), ("gpt-5.6-sol", Attestation.MISMATCH)])
def test_attestation_reads_matching_thread_rollout(tmp_path, served, expected):
    """C-12.5 Served model comes from the same home's matching thread rollout, including mismatches."""
    home = tmp_path / "home"
    sessions = home / "sessions" / "2026" / "09" / "05"
    sessions.mkdir(parents=True)
    rollout = sessions / f"rollout-2026-09-05T12-00-00-{THREAD}.jsonl"
    rollout.write_text(json.dumps({"type": "session_meta", "payload": {"id": THREAD}}) + "\n" +
                       json.dumps({"type": "turn_context", "payload": {"model": served}}) + "\n")
    result = CodexAdapter().attest(tmp_path, _launch(tmp_path, home),
                                  Outcome(OutcomeClass.OK, "done", native_session_id=THREAD), MODEL)
    assert result.status == expected
    assert result.served_model == served
    assert str(rollout) in result.evidence


@pytest.mark.parametrize("thread", [None, THREAD])
def test_attestation_missing_matching_rollout_is_unattested(tmp_path, thread):
    """C-12.5 Requested argv model and unrelated rollouts cannot attest the serving model."""
    home = tmp_path / "home"
    sessions = home / "sessions"
    sessions.mkdir(parents=True)
    (sessions / "rollout-other-thread.jsonl").write_text(
        json.dumps({"type": "session_meta", "payload": {"id": "different-thread"}}) + "\n" +
        json.dumps({"type": "turn_context", "payload": {"model": MODEL}}) + "\n")
    result = CodexAdapter().attest(tmp_path, _launch(tmp_path, home),
                                  Outcome(OutcomeClass.OK, "done", native_session_id=thread), MODEL)
    assert result.status == Attestation.UNATTESTED
    assert result.served_model is None


def test_attestation_does_not_trust_thread_id_only_in_filename(tmp_path):
    """C-12.5 A filename collision cannot attest a rollout whose recorded thread identity differs."""
    home = tmp_path / "home"
    sessions = home / "sessions"
    sessions.mkdir(parents=True)
    (sessions / f"rollout-{THREAD}.jsonl").write_text(
        json.dumps({"type": "session_meta", "payload": {"id": "different-thread"}}) + "\n" +
        json.dumps({"type": "turn_context", "payload": {"model": MODEL}}) + "\n")
    result = CodexAdapter().attest(tmp_path, _launch(tmp_path, home),
                                  Outcome(OutcomeClass.OK, "done", native_session_id=THREAD), MODEL)
    assert result.status == Attestation.UNATTESTED


@pytest.mark.parametrize("persisted", [False, True])
def test_attestation_opens_only_candidate_rollouts_in_large_home(tmp_path, monkeypatch, persisted):
    """C-12.5: a fleet-sized history cannot delay a known thread or an ephemeral miss."""
    home = tmp_path / "home"
    sessions = home / "sessions" / "2026" / "09" / "05"
    sessions.mkdir(parents=True)
    for index in range(2500):
        (sessions / f"rollout-2026-09-05T10-00-00-{uuid.UUID(int=index)}.jsonl").touch()
    target = sessions / f"rollout-2026-09-05T12-00-00-{THREAD}.jsonl"
    if persisted:
        target.write_text(json.dumps({"type": "session_meta", "payload": {"id": THREAD}}) + "\n" +
                          json.dumps({"type": "turn_context", "payload": {"model": MODEL}}) + "\n")
    original_events = codex_module._events
    opened = []

    def candidate_events(path):
        opened.append(path)
        assert path == target, "attestation opened an unrelated historical transcript"
        yield from original_events(path)

    monkeypatch.setattr(codex_module, "_events", candidate_events)
    launch = _launch(tmp_path, home)
    if not persisted:
        launch = replace(launch, argv=(*launch.argv, "--ephemeral"))
    result = CodexAdapter().attest(tmp_path, launch,
                                  Outcome(OutcomeClass.OK, "done", native_session_id=THREAD), MODEL)
    assert opened == ([target] if persisted else [])
    assert result.status == (Attestation.ATTESTED if persisted else Attestation.UNATTESTED)


@pytest.mark.parametrize("legacy_duplicate", [False, True])
def test_attestation_duplicate_matching_rollouts_remain_unattested(tmp_path, legacy_duplicate):
    """C-12.5: targeted filenames and legacy names must not conceal duplicate evidence."""
    home = tmp_path / "home"
    sessions = home / "sessions"
    sessions.mkdir(parents=True)
    names = [f"rollout-2026-09-05T12-00-00-{THREAD}.jsonl",
             "rollout.jsonl" if legacy_duplicate else f"rollout-2026-09-05T13-00-00-{THREAD}.jsonl"]
    for name in names:
        (sessions / name).write_text(json.dumps({"type": "session_meta", "payload": {
            "id": THREAD, "model": MODEL}}) + "\n")
    result = CodexAdapter().attest(tmp_path, _launch(tmp_path, home),
                                  Outcome(OutcomeClass.OK, "done", native_session_id=THREAD), MODEL)
    assert result.status == Attestation.UNATTESTED


@pytest.mark.parametrize("canonical_copy", [False, True])
def test_attestation_opaque_legacy_name_keeps_metadata_as_identity(tmp_path, canonical_copy):
    """C-12.5: a renamed legacy transcript's UUID suffix is not a provider filename."""
    home = tmp_path / "home"
    sessions = home / "sessions"
    sessions.mkdir(parents=True)
    contents = json.dumps({"type": "session_meta", "payload": {"id": THREAD, "model": MODEL}}) + "\n"
    (sessions / f"rollout-copy-{uuid.UUID(int=1)}.jsonl").write_text(contents)
    if canonical_copy:
        (sessions / f"rollout-2026-09-05T12-00-00-{THREAD}.jsonl").write_text(contents)
    result = CodexAdapter().attest(tmp_path, _launch(tmp_path, home),
                                  Outcome(OutcomeClass.OK, "done", native_session_id=THREAD), MODEL)
    assert result.status == (Attestation.UNATTESTED if canonical_copy else Attestation.ATTESTED)


def test_attestation_large_opaque_history_is_unattested_without_partial_search(tmp_path, monkeypatch):
    """C-12.5: a bounded legacy fallback must not assert uniqueness from a partial scan."""
    home = tmp_path / "home"
    sessions = home / "sessions"
    sessions.mkdir(parents=True)
    for index in range(40):
        (sessions / f"legacy-{index}.jsonl").write_text(json.dumps({"type": "session_meta", "payload": {
            "id": THREAD if index == 0 else "other", "model": MODEL}}) + "\n")

    def forbidden(path):
        raise AssertionError("an ambiguous oversized candidate set must not be partially searched")

    monkeypatch.setattr(codex_module, "_events", forbidden)
    result = CodexAdapter().attest(tmp_path, _launch(tmp_path, home),
                                  Outcome(OutcomeClass.OK, "done", native_session_id=THREAD), MODEL)
    assert result.status == Attestation.UNATTESTED
    assert "candidate limit" in result.evidence


def test_subscription_upgrade_link_is_not_an_old_cli_error(tmp_path):
    """C-9.2 C-9.4 A usage rejection with a subscription upgrade link still closes quota."""
    launch = _events(tmp_path, {"type": "turn.failed", "error": {"message":
        "You've hit your usage limit. Upgrade to Pro (https://chatgpt.com/codex) "
        "or buy credits; try again at 2026-09-05T18:00:00Z."}})
    outcome = CodexAdapter(now=lambda: NOW).classify(tmp_path, launch, _exit())
    assert outcome.cls == OutcomeClass.LIMITED
    assert outcome.closure.reason.value == "provider-limit"
    assert outcome.closure.until_at == "2026-09-05T18:00:00Z"


def test_event_timestamp_is_not_a_reported_reset_clock(tmp_path):
    """C-9.4 An observation timestamp alone cannot supply the provider's reset clock."""
    launch = _events(tmp_path, {"type": "turn.failed", "timestamp": "2026-09-05T11:59:00Z",
        "error": {"message": "You've hit your usage limit."}})
    outcome = CodexAdapter(now=lambda: NOW).classify(tmp_path, launch, _exit())
    assert outcome.closure.clock_source == ClockSource.GUESSED
    assert outcome.closure.until_at == "2026-09-05T13:00:00Z"


def test_reported_reset_clock_uses_explicit_timezone(tmp_path):
    """C-9.4 A provider's local reset clock keeps v1's explicit-zone and rollover semantics."""
    launch = _events(tmp_path, {"type": "turn.failed", "error": {"message":
        "You've hit your usage limit. Try again at 6:00 PM (America/Los_Angeles)."}})
    outcome = CodexAdapter(now=lambda: NOW).classify(tmp_path, launch, _exit())
    assert outcome.closure.clock_source == ClockSource.REPORTED
    assert outcome.closure.until_at == "2026-09-06T01:00:00Z"


def test_explicit_account_scope_beats_requested_model_metadata(tmp_path):
    """C-9.4 C-9.6 Account limits retain their explicit scope even when a requested model is recorded."""
    launch = _events(tmp_path, {"type": "turn.failed", "model": MODEL, "error": {
        "message": "Usage limit reached.", "scope": "account", "model": MODEL}})
    outcome = CodexAdapter(now=lambda: NOW).classify(tmp_path, launch, _exit())
    assert outcome.closure.scope == "account"


def test_credit_rejection_code_without_limit_phrase(tmp_path):
    """C-9.4 C-12.7 A structured insufficient-credits rejection closes the account for credits."""
    launch = _events(tmp_path, {"type": "turn.failed", "error": {
        "code": "insufficient_credits", "message": "Request rejected."}})
    outcome = CodexAdapter(now=lambda: NOW).classify(tmp_path, launch, _exit())
    assert outcome.cls == OutcomeClass.LIMITED
    assert outcome.closure.reason.value == "credits"


def test_access_token_error_outside_usage_endpoint_does_not_prove_auth_death(tmp_path):
    """C-9.3 A response endpoint token error lacks the usage-401 or refresh-revocation evidence."""
    launch = _events(tmp_path, {"type": "turn.failed", "error": {
        "code": "token_revoked", "message": "HTTP 401 from responses endpoint."}})
    outcome = CodexAdapter().classify(tmp_path, launch, _exit())
    assert outcome.cls == OutcomeClass.TRANSIENT
    assert outcome.closure is None


def test_spawn_failure_cannot_attest_historic_rollout(tmp_path):
    """C-5.2 C-12.5 A failed provider spawn cannot attest a model from a preexisting thread."""
    home = tmp_path / "home"
    sessions = home / "sessions"
    sessions.mkdir(parents=True)
    (sessions / "rollout.jsonl").write_text(json.dumps({"type": "session_meta", "payload": {
        "id": THREAD, "model": MODEL}}) + "\n")
    launch = replace(_launch(tmp_path, home), native_session_id=THREAD)
    outcome = CodexAdapter().classify(tmp_path, launch, _exit(127, spawn_error="No executable"))
    assert CodexAdapter().attest(tmp_path, launch, outcome, MODEL).status == Attestation.UNATTESTED


@pytest.mark.parametrize("with_receipts,timestamp", [
    (False, "2026-09-05T11:00:00Z"), (True, "2026-09-05T11:00:00Z"),
    (True, "2026-09-05T12:00:00.500Z"), (True, "2026-09-05T12:01:00.500Z"),
    (True, None),
])
def test_resume_cannot_attest_using_only_old_turns(tmp_path, with_receipts, timestamp):
    """C-12.5 A native continuation needs model evidence belonging to its own recorded attempt."""
    home = tmp_path / "home"
    sessions = home / "sessions"
    sessions.mkdir(parents=True)
    (sessions / "rollout.jsonl").write_text(
        json.dumps({"type": "session_meta", "payload": {"id": THREAD, "model": MODEL}}) + "\n" +
        json.dumps({"type": "turn_context", "timestamp": timestamp,
                    "payload": {"model": MODEL}}) + "\n")
    if with_receipts:
        (tmp_path / "start.json").write_text(json.dumps({"started_at": "2026-09-05T12:00:00Z"}))
        (tmp_path / "exit.json").write_text(json.dumps({"finished_at": "2026-09-05T12:01:00Z"}))
    launch = replace(_launch(tmp_path, home), native_session_id=THREAD)
    outcome = Outcome(OutcomeClass.OK, "done", native_session_id=THREAD)
    assert CodexAdapter().attest(tmp_path, launch, outcome, MODEL).status == Attestation.UNATTESTED


@pytest.mark.parametrize("served,expected", [(MODEL, Attestation.ATTESTED), ("gpt-5.6-sol", Attestation.MISMATCH)])
def test_resume_attestation_uses_only_current_receipt_interval(tmp_path, served, expected):
    """C-12.5 Old and later turns cannot change the model attestation for this resumed attempt."""
    home = tmp_path / "home"
    sessions = home / "sessions"
    sessions.mkdir(parents=True)
    records = [
        {"type": "session_meta", "payload": {"id": THREAD, "model": "gpt-5.6-sol"}},
        {"type": "turn_context", "timestamp": "2026-09-05T11:00:00Z", "payload": {"model": "gpt-5.6-sol"}},
        {"type": "turn_context", "timestamp": "2026-09-05T12:00:30Z", "payload": {"model": served}},
        {"type": "turn_context", "timestamp": "2026-09-05T13:00:00Z", "payload": {"model": "gpt-5.6-sol"}},
    ]
    (sessions / "rollout.jsonl").write_text("".join(json.dumps(event) + "\n" for event in records))
    (tmp_path / "start.json").write_text(json.dumps({"started_at": "2026-09-05T12:00:00Z"}))
    (tmp_path / "exit.json").write_text(json.dumps({"finished_at": "2026-09-05T12:01:00Z"}))
    launch = replace(_launch(tmp_path, home), native_session_id=THREAD)
    result = CodexAdapter().attest(tmp_path, launch, Outcome(OutcomeClass.OK, "done", native_session_id=THREAD), MODEL)
    assert result.status == expected
    assert result.served_model == served


@pytest.mark.parametrize("where", ["error", "turn.failed"])
@pytest.mark.parametrize("prefix", [
    "Tool execution failed with exit code 1. Captured stderr:\n",
    "Captured tool output:\nERROR: ",
])
def test_r3_capacity_quoted_inside_failure_messages_is_not_a_refusal(tmp_path, where, prefix):
    message = prefix + CAPACITY
    event = ({"type": where, "message": message} if where == "error"
             else {"type": where, "error": {"message": message}})
    outcome = CodexAdapter().classify(tmp_path, _events(tmp_path, event), _exit(1))
    assert outcome.cls == OutcomeClass.TRANSIENT
    assert "model_capacity" not in outcome.evidence


def test_r3_independent_provider_record_after_tool_diagnostic_marks_capacity(tmp_path):
    stderr = ("ERROR codex_core::tools::router: tool failed\nERROR: " + CAPACITY + "\n"
              "2026-10-14T00:00:00.000000Z INFO codex_core::stream: reconnecting\n"
              "ERROR: " + CAPACITY + "\n")
    outcome = CodexAdapter().classify(tmp_path, _events(tmp_path, stderr=stderr), _exit(1))
    assert outcome.cls == OutcomeClass.TRANSIENT
    assert outcome.evidence["model_capacity"] is True
    assert outcome.evidence["admission"] == "ERROR: " + CAPACITY


@pytest.mark.parametrize("message,marked", [
    (CAPACITY, True), ("ERROR: " + CAPACITY, True), ("error code: model_at_capacity", True),
    ("Tool execution failed. Captured stderr:\n" + CAPACITY, False),
    ("Provider reported: " + CAPACITY, False), ('"' + CAPACITY + '"', False),
    ("The model was currently at capacity. Retry later.", True),
])
@pytest.mark.parametrize("where", ["error", "turn.failed", "stderr"])
def test_r3_capacity_message_boundary(tmp_path, message, marked, where):
    event = ({"type": where, "message": message} if where == "error"
             else {"type": where, "error": {"message": message}})
    launch = (_events(tmp_path, stderr=message if message.startswith("ERROR:") else "ERROR: " + message) if where == "stderr"
              else _events(tmp_path, event))
    outcome = CodexAdapter().classify(tmp_path, launch, _exit(1))
    assert outcome.evidence.get("model_capacity", False) is marked


@settings(max_examples=60, derandomize=True, database=None, deadline=None)
@given(records=st.lists(st.sampled_from(("event-refusal", "stderr-refusal", "stream-refusal",
                                        "tool-diagnostic", "quoted-event", "provider-info")),
                       min_size=1, max_size=12), payload=st.sampled_from(CAPACITY_SPELLINGS), case=CASES)
def test_r3_capacity_classification_matches_independent_provider_records(records, payload, case):
    """Record chunks include their quoted continuation; every new log record is independent."""
    refusal = case(payload)
    events, stderr = [], []
    for record in records:
        if record == "event-refusal":
            events.append({"type": "error", "message": refusal})
        elif record == "quoted-event":
            events.append({"type": "turn.failed", "error": {
                "message": "Tool execution failed with exit code 1. Captured stderr:\n" + refusal}})
        elif record == "tool-diagnostic":
            stderr.append("2026-10-14T00:00:00Z ERROR codex_core::tools::router: tool failed\n"
                          + refusal + "\nERROR: " + refusal)
        elif record == "provider-info":
            stderr.append("2026-10-14T00:00:01Z INFO codex_core::stream: reconnecting")
        elif record == "stream-refusal":
            stderr.append("2026-10-14T00:00:02Z ERROR codex_core::stream: " + refusal)
        else:
            stderr.append("2026-10-14T00:00:03Z INFO codex_core::stream: failed\nERROR: " + refusal)
    with tempfile.TemporaryDirectory() as directory:
        attempt = Path(directory)
        outcome = CodexAdapter().classify(attempt, _events(attempt, *events, stderr="\n".join(stderr)), _exit(1))
    expected = any(record in ("event-refusal", "stderr-refusal", "stream-refusal") for record in records)
    assert outcome.evidence.get("model_capacity", False) is expected
    assert outcome.closure is None
