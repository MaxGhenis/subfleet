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
    assert policy.provider_cap(data, "agy") == 1
    for n in (1, 2, 3, 4):
        data["providers"]["agy"] = {"max_active_attempts": n}
        path.write_text(json.dumps(data))
        assert policy.provider_cap(policy.load_policy(path), "agy") == n
    pins = dict(binary="/agy", version="1.6.4", sha256="0" * 64)
    data["providers"]["agy"] = pins
    path.write_text(json.dumps(data))
    assert policy.load_policy(path)["providers"]["agy"] == pins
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


@pytest.mark.parametrize("provider,answers", [("agy", True), ("codex", False)])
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


@pytest.mark.parametrize("message", ["request 81403 finished", "14290", "disabled", "auto-update disabled by environment", "update failed 403"])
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
