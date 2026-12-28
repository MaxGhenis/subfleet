"""Exercise agy without a real CLI, account, or provider home."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timezone
import hashlib
import hmac
import json
import os
from pathlib import Path
import shlex
import stat
import subprocess
import sys

import pytest

from subfleet.adapters import agy, agy_gate
from subfleet.adapters.agy import AgyAdapter
from subfleet.adapters.base import AdapterError
from subfleet.contracts import (
    Attestation, Credential, ExitInfo, JobSpec, Lane, LaneOwner, OutcomeClass as C,
    ReadingLabel, Sandbox,
)

ROOT = Path(__file__).resolve().parents[1]
BIN = ROOT / "bin/agy"
FIX = ROOT / "fixtures/agy"
MODEL = "gemini-4-neon-low"
EXIT = ExitInfo(0, None, 1, 1)
NOW = datetime(2026, 12, 28, tzinfo=timezone.utc)
CONFIG = ("antigravity-cli/settings.json", "config/hooks.json", "config/mcp_config.json")
DIAGNOSTICS = {C.AUTH_DEAD: ["synthetic signed out"], C.CLI_TOO_OLD: ["synthetic version"],
               C.CONTENT_FILTER: ["synthetic filter"], C.LIMITED: ["synthetic limit"],
               C.TRANSIENT: ["synthetic transient"]}


@pytest.fixture
def case(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("TMPDIR", str(tmp_path))
    monkeypatch.setenv("LEAK", "no")
    monkeypatch.setattr(agy, "_verified", set())
    source = tmp_path / "source"
    source.mkdir()
    (source / "inside.txt").write_bytes(b"canary-inside\n")
    prompt = tmp_path / "prompt"
    prompt.write_text("private question")
    attempt = tmp_path / "attempt's folder"
    attempt.mkdir()
    credential = Credential("agy", str(home), "home")
    lane = Lane("lane", "agy", "", credential, str(home), LaneOwner.V2, False)
    job = JobSpec("id", "dispatch", str(source), str(prompt), None, None, None, None,
                  Sandbox.READ_ONLY, None, None, max_wall_s=1800)
    calls = []
    env = dict(HOME=str(home), USER=os.getenv("USER", ""), PATH="/usr/bin:/bin",
               LANG=os.getenv("LANG", "C"), TMPDIR=str(tmp_path), AGY_CLI_DISABLE_AUTO_UPDATE="true")

    def run(argv, **kwargs):
        assert kwargs["env"] == env and 0 < kwargs["timeout"] <= 60
        calls.append(argv[1:])
        return subprocess.run([sys.executable, "-I", *argv], **kwargs)

    adapter = AgyAdapter(BIN, state_dir=tmp_path, expected_version="1.6.4", expected_sha256=hashlib.sha256(BIN.read_bytes()).hexdigest(),
                         now=lambda: NOW, run=run, diagnostics=DIAGNOSTICS)

    def launch(model=MODEL, effort=None, guard=None, **changes):
        agy._verified.add((adapter.sha256, adapter.version))
        return adapter.build_launch(replace(job, **changes), "a", attempt, lane, {"TOKEN": "no"},
                                    model, effort, prompt, guard)

    return adapter, lane, launch, attempt, source, calls, env


def replay(launch):
    with open(launch.stdout_path, "wb") as out, open(launch.stderr_path, "wb") as err:
        subprocess.run([sys.executable, "-I", *launch.argv], env=launch.env_add, cwd=launch.cwd,
                       stdout=out, stderr=err, check=True)


def test_enroll(case):
    adapter, lane, _, _, _, calls, _ = case
    info = adapter.enroll(lane.credential)
    assert calls == [["--version"], ["login", "--status"], ["usage", "--json"]]  # one check of the version is enough
    salt = adapter.state_dir / ".subfleet-agy/salt"
    data = salt.read_bytes()
    assert len(data) == 32 and stat.S_IMODE(salt.stat().st_mode) == 0o600
    assert stat.S_IMODE(salt.parent.stat().st_mode) == 0o700
    address = "example" + chr(64) + "invalid.test"
    assert info.account_key == hmac.digest(data, address.encode(), "sha256").hex()
    assert address not in repr((info, calls)) and info.label is None
    assert list(Path(lane.home).rglob("*")) == [] and info.home is None
    original = adapter.run

    def upper(argv, **kw):
        result = original(argv, **kw)
        if "login" in argv:
            result.stdout = result.stdout.upper()
        return result

    adapter.run = upper
    assert adapter.enroll(lane.credential) == info and salt.read_bytes() == data
    salt.write_bytes(b"broken")
    with pytest.raises(AdapterError, match="secret mark"):
        adapter.enroll(lane.credential)
    assert salt.read_bytes() == b"broken"


@pytest.mark.parametrize("count", [0, 2])
def test_login_refused(case, count):
    adapter, lane, *_ = case
    address = "private" + chr(64) + "invalid.test"
    adapter.run = lambda argv, **kw: subprocess.CompletedProcess(
        argv, 0, "1.6.4" if "--version" in argv else (address + "\n") * count)
    with pytest.raises(AdapterError, match="signed in|one agy account") as exc:
        adapter.enroll(lane.credential)
    assert address not in str(exc.value)


def test_pins(case):
    adapter, lane, launch, _, _, calls, _ = case
    adapter.version = "1.6.5"
    with pytest.raises(AdapterError, match="1.6.5.*1.6.4"):
        adapter.enroll(lane.credential)
    adapter.sha256 = "0" * 64
    with pytest.raises(AdapterError, match="SHA-256"):
        adapter.enroll(lane.credential)
    assert calls == [["--version"]]


def usage(case, text):
    adapter, lane, *_ = case
    adapter.run = lambda argv, **kw: subprocess.CompletedProcess(
        argv, 0, "1.6.4" if "--version" in argv else ("test" + chr(64) + "invalid.test" if "login" in argv else text))
    return adapter.probe_status(lane, {})


def test_usage(case):
    adapter, lane, *_ = case
    status = adapter.probe_status(lane, {})
    assert status["limit_reached"] is False and status["status"] == "ok"
    readings = adapter.probe(lane, {})
    assert [(r.window, r.utilization, r.resets_at) for r in readings] == [
        ("five_hour", .25, "2026-12-28T05:00:00Z"), ("seven_day", .5, "2027-01-03T00:00:00Z")]
    for r in readings:
        assert (r.label, r.scope, r.lane_id, r.observed_at) == (ReadingLabel.PROVIDER, "account", "lane", NOW.isoformat())
    full = usage(case, (FIX / "usage-five-hours-full.json").read_text())
    assert full["limit_reached"] is True and full["resets_at"] == readings[0].resets_at


@pytest.mark.parametrize("before,after", [
    ("gemini-5h", "missing"), ("gemini-weekly", "gemini-5h"), ("other", "gemini-weekly"),
    ("0.75", "-1"), ("0.75", "1.1"), ("0.75", "true"), ("0.75", "NaN"),
    ("0.75", '0.5,"remaining_fraction":1'), ("00Z", "00"), ("{", "!")])
def test_unknown(case, before, after):
    result = usage(case, (FIX / "usage.json").read_text().replace(before, after))
    assert result["status"] == "unknown" and result["readings"] == () and result["limit_reached"] is None


@pytest.mark.parametrize("change", [
    dict(kind="gate-review"), dict(kind="turn"), dict(kind="resume"), dict(task="review"),
    dict(task="shell"), dict(task="gate"), dict(full_access=True), dict(in_place=True),
    dict(network=True), dict(sandbox=Sandbox.WORKSPACE_WRITE), dict(mcp_servers=("x",)),
    dict(mcp_config="x"), dict(isolated_review=True), dict(review_root="x"), dict(review_subject="x"),
    dict(round_lease="x"), dict(review_round=0), dict(guard="x"), dict(effort="high"), dict(model="other")])
def test_refuse_job(case, change):
    with pytest.raises(AdapterError):
        case[2](**change)


@pytest.mark.parametrize("bad", ["empty", "symlink", "hardlink", "fifo", ".hidden", "bad\nname",
                                 "INSIDE.txt", "brief.md", "count", "size", "line"])
def test_refuse_folder(case, bad):
    _, _, launch, _, source, *_ = case
    path = source / bad
    original = source / "inside.txt"
    if bad == "empty":
        original.unlink()
    elif bad == "symlink":
        path.symlink_to(original)
    elif bad == "hardlink":
        path.hardlink_to(original)
    elif bad == "fifo":
        os.mkfifo(path)
    elif bad == "count":
        for i in range(200):
            (source / str(i)).touch()
    elif bad == "size":
        path.write_bytes(b"x\n" * 2_000_000)
    elif bad == "line":
        path.write_bytes(b"x" * 40_001)
    else:
        path.touch()
        if bad == "INSIDE.txt" and path.samefile(original):
            pytest.skip("this file system can't hold two names that differ only in case")
    with pytest.raises(AdapterError):
        launch()


def test_ranges_and_private_attempts(case):
    _, _, launch, attempt, source, *_ = case
    (source / "nested").mkdir()
    (source / "nested/long").write_bytes(b"a\n" * 801)
    (source / "wide").write_bytes(b"a" * 39999 + b"\nx")
    with ThreadPoolExecutor(2) as pool:
        a, b = list(pool.map(lambda _: launch("gemini-4-carbon-xhigh", "xhigh"), range(2)))
    assert a.cwd != b.cwd and a.notes["gate"] != b.notes["gate"]
    for folder in (Path(a.cwd), Path(b.cwd)):
        assert folder.parent == attempt and stat.S_IMODE(folder.stat().st_mode) == 0o700
        brief = (folder / "BRIEF.md").read_text()
        assert f"{folder}/nested/long read lines 1 to 800, then lines 801 to 801" in brief
        assert f"{folder}/wide read lines 1 to 1, then lines 2 to 2" in brief
        assert "45,000 bytes and 800 lines" in brief
        assert "private question" in brief and "inside.txt" in brief


def test_launch_and_answer(case):
    adapter, lane, build, attempt, _, calls, env = case
    launch = build()
    assert not calls
    assert launch.env_add == env and {"LEAK", "TOKEN"} <= set(launch.env_remove)
    folder = Path(launch.cwd)
    settings = {"useG1Credits": False, "allowNonWorkspaceAccess": False, "permissions": {
        "allow": [f"read_file({folder})"],
        "deny": ["write_file(*)", "command(*)", "read_url(*)", "execute_url(*)", "mcp(*)"]}}
    assert launch.argv == (str(BIN), "-p", f"Read {folder}/BRIEF.md and do what it says. "
                           "Your only tool is read_file: run no command and list no folder.",
                           "--agent", "subfleet-reader", "--model", MODEL, "--mode", "accept-edits", "--sandbox", "--output-format",
                           "stream-json", "--settings", json.dumps(settings), "--log-file",
                           "/dev/null", "--print-timeout", "1800s", "--no-server")
    hooks = json.loads((folder / ".agents/hooks.json").read_text())
    command = shlex.join(["/usr/bin/python3", "-I", str(Path(agy_gate.__file__).resolve()),
                          str(folder), launch.notes["gate"]])
    assert hooks == {"reading-job": {"PreToolUse": [{"matcher": ".*", "hooks": [
        {"type": "command", "command": command, "timeout": 60}]}]}}
    replay(launch)
    ok = adapter.classify(attempt, launch, EXIT)
    assert ok.cls == C.OK and ok.evidence["model_answered"]
    assert adapter.deliverable(attempt, launch, ok) == b"canary-inside\n"
    assert adapter.attest(attempt, launch, ok, MODEL).status == Attestation.UNATTESTED
    assert adapter.resume_launch(None, "", attempt, lane, {}, "", None, None) is None
    assert "private question" not in repr((launch, ok, calls))
    for path in attempt.rglob("*"):
        if path.is_file() and path.name != "BRIEF.md":
            assert b"private question" not in path.read_bytes()
    for failure in (replace(EXIT, rc=1), replace(EXIT, spawn_error="private question")):
        outcome = adapter.classify(attempt, launch, failure)
        assert outcome.cls == C.UNKNOWN and "private question" not in outcome.detail
        assert adapter.deliverable(attempt, launch, outcome) is None


@pytest.mark.parametrize("name", ["inside.txt", "BRIEF.md", ".agents/hooks.json", ".agents/agents/subfleet-reader.md", *CONFIG])
def test_tamper(case, name):
    adapter, lane, build, attempt, *_ = case
    config = Path(lane.home) / ".gemini" / name
    if name in CONFIG:
        config.parent.mkdir(parents=True)
        if name != CONFIG[1]:
            config.write_bytes(b"a")
    launch = build()
    replay(launch)
    path = config if name in CONFIG else Path(launch.cwd) / name
    data = path.read_bytes() if path.exists() else b""
    path.write_bytes(b"b" + data[1:])
    result = adapter.classify(attempt, launch, EXIT)
    assert result.cls == C.UNKNOWN and "changed" in result.detail
    if name == CONFIG[1]:
        with pytest.raises(AdapterError, match="hooks"):
            build()


@pytest.mark.parametrize("record", ["refused", "nobody-asked"])
def test_false_success(case, record):
    adapter, _, build, attempt, *_ = case
    launch = build()
    Path(launch.stdout_path).write_text((FIX / f"{record}.stream.jsonl").read_text().replace("@FOLDER@", launch.cwd)
                                      .replace('"init": {', '"init": {"agent": "subfleet-reader", ', 1))
    Path(launch.notes["gate"]).write_bytes((FIX / f"{record}.gate.jsonl").read_bytes())
    assert adapter.classify(attempt, launch, EXIT).cls == C.UNKNOWN


def test_model_steps(case):
    answered = case[0].model_answered
    assert not answered({"event": "init"})
    for kind, text, expected in [("agent_response", "hello", True), ("agent_response", "", False),
                                 ("user_input", "hello", False), ("tool", "", True)]:
        assert answered({"event": "step_update", "step_update": {
            "step_type": kind, "text": text, "tool_name": "read_file"}}) is expected


def test_error_sources_and_priority(case):
    adapter, _, build, attempt, *_ = case
    launch = build()
    replay(launch)
    stream, stderr = Path(launch.stdout_path), Path(launch.stderr_path)
    stream.write_text(stream.read_text().replace("canary-inside\\n", "synthetic limit"))
    stderr.write_bytes((FIX / "signed-out.stderr.txt").read_bytes())
    assert adapter.classify(attempt, launch, EXIT).cls == C.OK
    assert adapter.classify(attempt, launch, replace(EXIT, spawn_error="failed")).cls == C.UNKNOWN
    stderr.write_text("")
    assert adapter.classify(attempt, launch, replace(EXIT, rc=1)).cls == C.UNKNOWN
    stream.write_bytes((FIX / "limit.stream.jsonl").read_bytes())
    for cls, messages in DIAGNOSTICS.items():
        stderr.write_text(messages[0])
        expected = C.LIMITED if cls == C.TRANSIENT else cls
        assert adapter.classify(attempt, launch, EXIT).cls == expected
    stream.write_text('{"event":"result","result":{"error":"private question"}}')
    assert adapter.classify(attempt, launch, EXIT).cls == C.TRANSIENT
    adapter.diagnostics = {}
    unknown = adapter.classify(attempt, launch, EXIT)
    assert unknown.cls == C.UNKNOWN and "private question" not in unknown.detail


def test_timeout_and_small_positive_balance(case):
    adapter, lane, *_ = case
    result = usage(case, (FIX / "usage.json").read_text().replace("0.75", "1e-18"))
    assert result["limit_reached"] is True

    def timeout(argv, **kwargs):
        raise subprocess.TimeoutExpired(argv, kwargs["timeout"])

    adapter.run = timeout
    assert adapter.probe_status(lane, {})["status"] == "unknown"


def test_recheck_answer_and_gate(case):
    adapter, _, build, attempt, *_ = case
    launch = build()
    replay(launch)
    ok = adapter.classify(attempt, launch, EXIT)
    stream = Path(launch.stdout_path)
    stream.write_text(stream.read_text().replace("canary-inside", "substitute"))
    assert adapter.deliverable(attempt, launch, ok) is None
    Path(launch.notes["gate"]).write_text("")
    result = adapter.classify(attempt, launch, EXIT)
    assert result.cls == C.UNKNOWN and "gate disagreement" in result.detail


def test_no_untrusted_details(case):
    adapter, _, build, attempt, *_ = case
    launch = build()
    replay(launch)
    stream = Path(launch.stdout_path)
    stream.write_text(stream.read_text().replace("SUCCESS", "private question"))
    outcome = adapter.classify(attempt, launch, EXIT)
    assert outcome.cls == C.UNKNOWN and "private question" not in repr(outcome)


def test_brief_bound(case):
    _, _, build, _, source, *_ = case
    (source.parent / "prompt").write_text("large\n" * 801)
    with pytest.raises(AdapterError, match="too long for one read"):
        build()


def test_distinct_homes(case):
    adapter, lane, _, attempt, *_ = case
    other = replace(lane.credential, ref=str(attempt))
    assert adapter.enroll(other).account_key == adapter.enroll(lane.credential).account_key


def test_duplicate_complete_bucket(case):
    text = (FIX / "usage.json").read_text()
    duplicate = '{"id":"gemini-5h","remaining_fraction":1,"reset_time":"2026-12-28T05:00:00Z"}'
    assert usage(case, text.replace('{"id":"other"}', duplicate))["status"] == "unknown"


def test_unsuccessful_login_status(case):
    adapter, lane, *_ = case
    original = adapter.run

    def unsuccessful(argv, **kwargs):
        result = original(argv, **kwargs)
        if "login" in argv:
            result.returncode = 1
        return result

    adapter.run = unsuccessful
    with pytest.raises(AdapterError, match="not signed in"):
        adapter.enroll(lane.credential)


def test_altered_pin_and_user_hooks_before_probe(case):
    adapter, lane, _, _, _, calls, _ = case
    hooks = Path(lane.home) / ".gemini/config/hooks.json"
    hooks.parent.mkdir(parents=True)
    hooks.touch()
    assert adapter.probe_status(lane, {})["status"] == "unknown"
    assert not calls
