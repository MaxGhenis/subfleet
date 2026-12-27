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


@pytest.mark.parametrize("field", ["binary", "version", "sha256", "all"])
def test_other_provider(tmp_path, field):
    data = json.loads(Path("subfleet/default_policy.json").read_text())
    path = tmp_path / "policy.json"
    pins = dict(binary="/agy", version="1.7.2", sha256="a" * 64)
    data["providers"]["agy"] = pins
    path.write_text(json.dumps(data))
    valid = policy.load_policy(path)
    from subfleet.adapters.registry import get_adapter
    assert get_adapter("agy", policy=valid, state_dir=tmp_path).version == pins["version"]
    data["providers"].setdefault("claude", {}).update(pins if field == "all" else {field: pins[field]})
    path.write_text(json.dumps(data))
    with pytest.raises(policy.PolicyError, match="agy only"):
        policy.load_policy(path)


@pytest.mark.parametrize("field", ["st_ino", "st_size", "st_ctime_ns"])
def test_fingerprint_part(monkeypatch, field):
    from types import SimpleNamespace
    from subfleet.adapters import agy

    info = SimpleNamespace(st_dev=1, st_ino=2, st_size=3, st_ctime_ns=4)

    class Program:
        def lstat(self):
            return info

    program = Program()
    monkeypatch.setattr(agy, "_digest", lambda path: object())
    before = agy._fingerprint(program)
    assert agy._fingerprint(program) is before
    setattr(info, field, 99)
    assert agy._fingerprint(program) is not before


def test_no_policy_without_pin():
    from subfleet.daemon import Daemon
    from subfleet.adapters.base import AdapterError

    class Unconfigured:
        @property
        def policy(self):
            pytest.fail("read policy before validating an unpinned turn")

    from types import SimpleNamespace
    args = SimpleNamespace(pinned_provider=None, pinned_model=None, pinned_lane=None, kind="turn")
    with pytest.raises(AdapterError, match="conversation"):
        Daemon.submit(Unconfigured(), args)


def test_salt_race(tmp_path, monkeypatch):
    from subfleet.adapters import agy

    link = agy.os.link
    winner = b"a" * 32

    def race(source, target):
        assert Path(source).parent == target.parent and len(Path(source).read_bytes()) == 32
        with target.open("xb") as out:
            agy.os.fchmod(out.fileno(), 0o600)
            out.write(winner)
        link(source, target)

    monkeypatch.setattr(agy.os, "link", race)
    assert agy._salt(tmp_path) == winner


def test_salt_after_link(tmp_path):
    from subfleet.adapters.agy import _salt
    value = _salt(tmp_path)
    path = tmp_path / ".subfleet-agy/salt"
    leftover = path.with_name("tmpabc_1234")
    leftover.hardlink_to(path)
    assert _salt(tmp_path) == value and not leftover.exists()
