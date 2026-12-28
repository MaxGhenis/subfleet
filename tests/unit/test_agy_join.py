from dataclasses import replace
import json
from pathlib import Path
import threading
from types import SimpleNamespace

import pytest

from subfleet import policy, timers
from subfleet.adapters import agy
from subfleet.contracts import OutcomeClass
from tests.unit.test_agy_adapter import case, replay, EXIT, usage, FIX


def test_measure():
    assert agy._measure(b"a\rb\nc\rd") == (7, 2, (4, 3))


def test_hash(tmp_path, monkeypatch):
    seen = []
    monkeypatch.setattr(agy, "_digest", lambda path: seen.append(path))
    program = tmp_path / "example"
    program.write_bytes(b"one")
    agy._fingerprint(program)
    agy._fingerprint(program)
    assert seen == [program]
    program.write_bytes(b"longer")
    agy._fingerprint(program)
    assert len(seen) == 2


def test_policy(tmp_path):
    data = json.loads(Path("subfleet/default_policy.json").read_text())
    path = tmp_path / "policy.json"
    assert policy.provider_cap(data, "agy") is None
    for n in (1, 2, 3, 4):
        data["agy"] = {"max_active_attempts": n}
        path.write_text(json.dumps(data))
        with pytest.raises(policy.PolicyError, match="one job"):
            policy.load_policy(path)
    pins = dict(binary="/agy", version="1.6.4", sha256="0" * 64)
    data["agy"] = pins
    path.write_text(json.dumps(data))
    assert policy.load_policy(path)["agy"] == pins
    data["models"]["neon"] = {"provider": "agy", "id": "gemini-4-neon-high"}
    assert not policy.provider_caps_on(data)
    for provider, settings in [("agy", {"max_active_attempts": 5}), ("agy", {"binary": "/agy"}), ("claude", pins)]:
        data["providers"][provider] = settings
        path.write_text(json.dumps(data))
        with pytest.raises(policy.PolicyError):
            policy.load_policy(path)


def test_agent(case):
    adapter, _, build, attempt, *_ = case
    launch = build()
    agent = (Path(launch.cwd) / agy.AGENT).read_text()
    for field in ("inheritCustomizations: false", "inheritMcp: false", "hooks:\n  - ../hooks.json", "tools:\n  - read_file"):
        assert field in agent
    replay(launch)
    stream = Path(launch.stdout_path)
    stream.write_text(stream.read_text().replace("subfleet-reader", "other"))
    assert adapter.classify(attempt, launch, EXIT).cls == OutcomeClass.UNKNOWN


def test_threshold(case):
    raw = (FIX / "usage.json").read_text()
    assert usage(case, raw.replace("0.75", "0.03"))["status"] == "ok"
    assert usage(case, raw.replace("0.5", "0.029"))["status"] == "limited"


def test_diagnostics(case):
    adapter, _, build, attempt, *_ = case
    launch = build()
    replay(launch)
    stream = Path(launch.stdout_path)
    stream.write_text(stream.read_text().replace("canary-inside", "forbidden quota"))
    for message in ("SUBFLEET-GATE: permission denied", 'agy: no output produced — a tool required the "read_file" permission that headless mode cannot prompt for, '
                    "so it was auto-denied: permission denied"):
        Path(launch.stderr_path).write_text(message)
        assert adapter.classify(attempt, launch, EXIT).cls == OutcomeClass.OK
    for kind, words in [("hold", ["suspended", "account disabled", "disabled user", "access disabled",
                                  "restricted", "violation", "Terms of Service",
                                  "unusual", "abuse", "forbidden", "permission denied", "403"]),
                        ("quota", ["quota", "exhausted", "rate limit", "too many requests", "429"])]:
        for message in words:
            Path(launch.stderr_path).write_text(message)
            outcome = adapter.classify(attempt, launch, EXIT)
            assert outcome.cls == OutcomeClass.OK and outcome.evidence["agy_notice"] == kind
            assert adapter.deliverable(attempt, launch, outcome) == b"forbidden quota\n"
            failed = adapter.classify(attempt, launch, replace(EXIT, rc=1))
            assert failed.cls == OutcomeClass.UNKNOWN and failed.evidence["agy_notice"] == kind


def test_one_version_check_per_program(case):
    adapter, lane, _, _, _, calls, _ = case
    adapter.probe_status(lane, {})
    adapter.probe_status(lane, {})
    assert calls.count(["--version"]) == 1 and calls.count(["usage", "--json"]) == 2


@pytest.mark.parametrize("provider,answers", [("codex", False)])
def test_a_slow_usage_reading(monkeypatch, provider, answers):
    """Three starts of the program can take 40 s on a busy Mac; a web request gets 15."""
    seen = []

    def clock():
        seen.append(1)
        return 100 if len(seen) == 1 else 140

    monkeypatch.setattr(timers, "time", SimpleNamespace(monotonic=clock))
    reader = SimpleNamespace(
        _lock=threading.Lock(), _io_busy=set(), _io_slots=threading.Semaphore(1), policy={}, cancel=threading.Event(),
        _run_worker=lambda work: work())
    adapter = SimpleNamespace(probe_status=lambda lane, env: threading.Event().wait(.2) or {"status": "ok"})
    lane = SimpleNamespace(lane_id="x", provider=provider)
    if answers:
        assert timers.Timers._read_probe(reader, adapter, lane, {}) == {"status": "ok"}
    else:
        with pytest.raises(TimeoutError, match="usage deadline"):
            timers.Timers._read_probe(reader, adapter, lane, {})


@pytest.mark.parametrize("message", ["request 81403 finished", "14290", "disabled", "auto-update disabled by environment"])
def test_noise(case, message):
    adapter, _, build, attempt, *_ = case
    launch = build()
    replay(launch)
    Path(launch.stderr_path).write_text(message)
    assert "agy_notice" not in adapter.classify(attempt, launch, EXIT).evidence


@pytest.mark.parametrize("error,tail", [("403", "\n{"), ({"cause": ["bad", {"message": "account disabled"}]}, "")])
def test_notice_survives(case, error, tail):
    adapter, _, build, attempt, *_ = case
    launch = build()
    replay(launch)
    path = Path(launch.stdout_path)
    events = [json.loads(line) for line in path.read_text().split("\n") if line]
    events[-1]["result"]["error"] = error
    path.write_text("\n".join(map(json.dumps, events)) + tail)
    outcome = adapter.classify(attempt, launch, EXIT)
    assert outcome.cls == OutcomeClass.UNKNOWN
    assert outcome.evidence["agy_notice"] == "hold"


@pytest.mark.parametrize("marker", ["\u2028", "\u2029", "\x85", "checkpoint"])
def test_answer_notes(case, marker):
    adapter, _, build, attempt, *_ = case
    launch = build()
    replay(launch)
    path = Path(launch.stdout_path)
    events = [json.loads(line) for line in path.read_text().split("\n") if line]
    if marker == "checkpoint":
        step = events[-2]["step_update"]
        events.insert(-2, {"event": "step_update", "step_update": dict(step, step_type="checkpoint")})
        step["step_index"] += 1
    else:
        events[-1]["result"]["response"] = "before" + marker + "after"
    path.write_text("\n".join(json.dumps(event, ensure_ascii=False) for event in events))
    outcome = adapter.classify(attempt, launch, EXIT)
    assert outcome.cls == OutcomeClass.OK
    if marker == "checkpoint":
        assert outcome.evidence["memory_shortened"] == 1
        assert "shortened" in outcome.detail
    else:
        assert adapter.deliverable(attempt, launch, outcome) == ("before" + marker + "after").encode()


def test_permissions_and_brief(case):
    import os
    import stat

    _, _, build, *_ = case
    old = os.umask(0)
    try:
        folder = Path(build().cwd)
    finally:
        os.umask(old)
    assert stat.S_IMODE(folder.stat().st_mode) == 0o700
    agent = (folder / agy.AGENT).read_text().split("\n")
    assert "mainAgent: true" in agent
    assert "subagent: false" in agent
    assert "One read gives at most 45,000 bytes and 800 lines, and then the program stops without a word." in (
        folder / "BRIEF.md").read_text()


def test_size_limits(case):
    _, _, build, _, source, *_ = case
    block = (b"x" * 39999 + b"\n") * 50
    (source / "one").write_bytes(block)
    (source / "two").write_bytes(block)
    with pytest.raises(agy.AdapterError, match="4 MB"):
        build()


def test_one_line_brief(case):
    _, _, _, attempt, source, *_ = case
    with pytest.raises(agy.AdapterError, match="brief"):
        agy._copy(source, attempt, ("é" * 22500).encode(), validate_only=True)


def test_shared_deadline(case, monkeypatch):
    adapter, lane, *_ = case
    seen = []
    original = adapter._command

    def command(home, deadline, *args):
        seen.append(deadline)
        return original(home, deadline, *args)

    monkeypatch.setattr(adapter, "_command", command)
    adapter.enroll(lane.credential)
    assert len(seen) == 2 and seen[0] == seen[1]
    seen.clear()
    assert adapter.probe_status(lane, {})["status"] == "ok"
    assert len(seen) == 2 and seen[0] == seen[1]


def test_gate_diagnostics(case):
    import subprocess
    import sys

    adapter, _, build, attempt, *_ = case
    launch = build()
    replay(launch)
    result = subprocess.run([sys.executable, "-I", agy.agy_gate.__file__, launch.cwd, str(attempt / "gate")],
                            input="{}", text=True, capture_output=True, check=True)
    reason = json.loads(result.stdout)["reason"]
    assert reason.startswith("SUBFLEET-GATE:")
    for line in (reason, "a permission that headless mode cannot prompt for"):
        Path(launch.stderr_path).write_text(line + " permission denied\n429")
        assert adapter.classify(attempt, launch, EXIT).evidence["agy_notice"] == "quota"


def test_gate_unicode_and_line_count(case):
    adapter, _, build, attempt, source, *_ = case
    (source / "inside.txt").write_bytes(b"before\rafter\n")
    launch = build()
    replay(launch)
    path = Path(launch.notes["gate"])
    path.write_text(path.read_text().replace("inside the folder", "inside\u2028the folder"))
    assert adapter.classify(attempt, launch, EXIT).cls == OutcomeClass.OK


@pytest.mark.parametrize("error,notice", [(403, "hold"), (429, "quota"), ("PERMISSION_DENIED", "hold"),
    ("RESOURCE_EXHAUSTED", "quota"), ("update: suspended account", "hold"), ("update failed 403", "hold")])
@pytest.mark.parametrize("breakage", ["encoding", "gate", "file"])
def test_damaged_notice(case, error, notice, breakage):
    adapter, _, build, attempt, *_ = case
    launch = build()
    replay(launch)
    path = Path(launch.stdout_path)
    events = [json.loads(line) for line in path.read_text().splitlines()]
    events[-1]["result"]["error"] = {"code": error}
    path.write_bytes("\n".join(map(json.dumps, events)).encode() + (b"\n\xff" if breakage == "encoding" else b""))
    if breakage == "file":
        (Path(launch.cwd) / "inside.txt").unlink()
    if breakage == "gate":
        Path(launch.notes["gate"]).write_text("{")
    outcome = adapter.classify(attempt, launch, EXIT)
    assert outcome.cls == OutcomeClass.UNKNOWN and outcome.evidence["agy_notice"] == notice


def test_top_level_error(case):
    adapter, _, build, attempt, *_ = case
    launch = build()
    replay(launch)
    with Path(launch.stdout_path).open("ab") as stream:
        stream.write(b'{"error":{"code":429}}\n')
    assert adapter.classify(attempt, launch, EXIT).evidence["agy_notice"] == "quota"
