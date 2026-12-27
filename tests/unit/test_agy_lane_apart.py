import json
from pathlib import Path

import pytest

from subfleet import policy


@pytest.mark.parametrize("entry", ["neon", ["neon", "astra"]])
def test_explicit_only(tmp_path, entry):
    data = json.loads(Path("subfleet/default_policy.json").read_text())
    data["models"]["neon"] = {"provider": "agy", "id": "gemini-4-neon-high"}
    path = tmp_path / "policy.json"
    path.write_text(json.dumps(data))
    policy.load_policy(path)
    data["chains"]["lookup"][0] = entry
    path.write_text(json.dumps(data))
    with pytest.raises(policy.PolicyError, match="agy.*explicit"):
        policy.load_policy(path)


def test_salt_interrupted(tmp_path, monkeypatch):
    from subfleet.adapters import agy

    def fail(size):
        raise OSError("interrupted")

    monkeypatch.setattr(agy.secrets, "token_bytes", fail)
    with pytest.raises(OSError):
        agy._salt(tmp_path)
    assert not (tmp_path / ".subfleet-agy/salt").exists()
