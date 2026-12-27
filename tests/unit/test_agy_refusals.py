import json
from pathlib import Path

import pytest

from subfleet import policy, scheduler


@pytest.fixture
def configured(tmp_path):
    data = json.loads(Path("subfleet/default_policy.json").read_text())
    data["models"]["neon"] = {"provider": "agy", "id": "gemini-4-neon-high"}
    data["providers"]["agy"] = {"max_active_attempts": 1}
    data["chains"]["lookup"][2] = ["astra", "opus"]
    data["chains"]["review"][2] = ["astra"]
    path = tmp_path / "policy.json"
    with path.open("x") as out:
        json.dump(data, out)
    return policy.load_policy(path)


@pytest.mark.parametrize("changes", [
    {"network": True}, {"sandbox": "workspace-write"}, {"full_access": True}, {"in_place": True},
    {"task": "review"}, {"isolated_review": True}, {"kind": "gate-review"}, {"kind": "resume"},
    {"kind": "revive"}, {"kind": "turn"}, {"mcp_servers": ["test"]}, {"needs_shell": True},
])
def test_unpinned(configured, changes):
    job = {"task": "lookup", "sandbox": "read-only", **changes}
    assert "neon" not in scheduler.prepare(configured, {}, job)["chain"]
    assert "neon" not in scheduler.demand_models(configured, job)


def test_explicit_only(configured):
    assert "neon" not in scheduler.prepare(configured, {}, {"task": "lookup", "sandbox": "read-only"})["chain"]
    assert "neon" in scheduler.prepare(configured, {}, {"task": "lookup", "sandbox": "read-only",
                                                       "pinned_model": "neon"})["chain"]
    assert "neon" not in scheduler.prepare(configured, {}, {"task": "research"})["chain"]
    configured["models"] = {"neon": configured["models"]["neon"]}
    assert "neon" not in scheduler.prepare(configured, {}, {})["chain"]


def test_no_review_default(configured):
    configured["review_family_defaults"] = {"codex": "neon"}
    for family in (None, "codex", "claude"):
        for consent in (True, False):
            assert "neon" not in policy.routing_chain(configured, "review", caller_family=family,
                                                       allow_same_family=consent)
