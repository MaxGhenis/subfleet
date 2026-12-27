from types import SimpleNamespace

import pytest

from subfleet import alerts, doctor, refusals, status_json
from subfleet.adapters import registry
from subfleet.adapters.base import AdapterError
from subfleet.contracts import PROVIDERS, Capability, Credential, launch_capability
from subfleet.credentials import resolve_credential
from subfleet.launch_env import foreign_credentials


def test_native_login_and_lazy_adapter(monkeypatch):
    assert "agy" in PROVIDERS
    assert resolve_credential(Credential("agy", "agy-native-login", "home")) == {}
    for kind, ref in (("env", "OTHER"), ("keychain-token", "other"), ("home", "other")):
        with pytest.raises(AdapterError):
            resolve_credential(Credential("agy", ref, kind))
    assert launch_capability("agy", "read-only") == Capability.NONE
    assert launch_capability("agy", "workspace-write") == Capability.NONE
    calls = []
    def load(name):
        calls.append(name)
        return SimpleNamespace(AgyAdapter=lambda *args, **kw: "stand-in")
    monkeypatch.setattr(registry.importlib, "import_module", load)
    pins = dict(binary="/agy", version="1.6.4", sha256="0" * 64)
    assert registry.get_adapter("agy", policy={"providers": {"agy": pins}}, state_dir="/state") == "stand-in"
    assert calls == ["subfleet.adapters.agy"]


@pytest.mark.parametrize("provider", ["codex", "claude", "agy"])
def test_vendor_keys(provider):
    keys = ("GOOGLE_API_KEY", "GEMINI_API_KEY", "OTHER_ANTIGRAVITY_TOKEN")
    assert foreign_credentials(provider, keys) == keys


def test_visibility():
    snapshot = {"lanes": [dict(lane_id="agy-1", provider="agy", verdict="auth-dead")]}
    assert status_json.build_status(snapshot)["agy"]["lanes"][0]["lane_id"] == "agy-1"
    conditions = {row["key"]: row["body"] for row in alerts.evaluate_conditions(snapshot)}
    assert "agy-lanes-empty" in conditions
    assert any(k.startswith("agy-lane-auth") and "agy login" in v for k, v in conditions.items())
    assert refusals.checked("lane_id", "agy-1")
    assert refusals.checked("provider", "agy")


def test_version_only(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(doctor.shutil, "which", lambda name: str(tmp_path / name))
    calls = []
    def version(argv, **kwargs):
        calls.append(argv)
        return 0, "1.6.4"
    monkeypatch.setattr(doctor, "_run", version)
    assert "1.6.4" in str(doctor.check_provider("agy", root=tmp_path))
    assert calls == [[str(tmp_path / "agy"), "--version"]]


def test_doctor_discovers_installed_binary(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(doctor.shutil, "which", lambda name: str(tmp_path / name) if name == "agy" else None)
    monkeypatch.setattr(doctor, "_run_full", lambda *a, **kw: (0, "1.6.4"))
    checks = {item["check"] for item in doctor.checks(tmp_path)}
    assert {"PATH shadows for agy", "agy --version"} <= checks


def test_brief_and_login():
    from subfleet.operations import brief

    lane = {"lane_id": "agy-1", "provider": "agy", "owner": "v2"}
    assert "agy-1" in brief({"lanes": [lane]})
    assert alerts._login(lane) == "agy login; subfleet lanes enroll agy"


def test_refusal_fields():
    assert refusals.checked("lane_id", "agy-1")
    assert refusals.checked("provider", "agy")


def test_registry_constructor(monkeypatch):
    from types import SimpleNamespace

    monkeypatch.setattr(registry.importlib, "import_module", lambda name: SimpleNamespace(AgyAdapter=dict))
    with pytest.raises(AdapterError, match="providers.agy.binary.*version.*sha256"):
        registry.get_adapter("agy")
