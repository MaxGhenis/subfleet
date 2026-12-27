import json
from pathlib import Path

import pytest

from subfleet import policy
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
    for message in ("SUBFLEET-GATE: permission denied", "Nobody could be asked for permission"):
        Path(launch.stderr_path).write_text(message)
        assert adapter.classify(attempt, launch, EXIT).cls == OutcomeClass.OK
    for kind, words in [("hold", ["suspended", "disabled", "restricted", "violation", "Terms of Service",
                                  "unusual", "abuse", "forbidden", "permission denied", "403"]),
                        ("quota", ["quota", "exhausted", "rate limit", "too many requests", "429"])]:
        for message in words:
            Path(launch.stderr_path).write_text(message)
            outcome = adapter.classify(attempt, launch, EXIT)
            assert outcome.cls == OutcomeClass.UNKNOWN and outcome.evidence["agy_notice"] == kind
