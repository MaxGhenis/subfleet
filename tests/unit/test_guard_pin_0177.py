"""D-CODEX-0177's install kit (tools/guard_pin_0177.py), on temporary folders only.

The kit derives the installed TRUST's 0.177.1 pin from the live TRUST that D-CODEX-0169's kit installed
(0224cb3f...) and refuses unless it equals the TRUST of the checkout it runs from, but for hook_sha256.
These tests rebuild this pin's TRUST (a3e3cbd2...) from the repository's: at this head that changes
nothing, and after a later guard change (the guard sync, #303, for one) it removes that change's dated
sentences and puts this pin's hook hash back. They hand the result to the kit through its repo_trust
parameter: that default is bound when the kit loads, so patching kit.REPO_TRUST would not redirect it.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
import hashlib
import importlib.util
import inspect
import json
from pathlib import Path
import re
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location("guard_pin_0177", ROOT / "tools/guard_pin_0177.py")
kit = importlib.util.module_from_spec(spec)
spec.loader.exec_module(kit)
spec_0169 = importlib.util.spec_from_file_location("guard_pin_0169", ROOT / "tools/guard_pin_0169.py")
kit_0169 = importlib.util.module_from_spec(spec_0169)
spec_0169.loader.exec_module(kit_0169)

PIN_HOOK_SHA256 = "af5e723943b1f7462c19a4cbc5007e70b3c228c050c30f470f204d2f81c1398f"
PIN_TRUST_SHA256 = "a3e3cbd26c347cad386ae214a46c6eef7373a3b41680e097814e75417780e964"
GUARD_SYNC_START = " 2026-11-11, guard sync ("
D0169_START = " 2026-11-17, D-CODEX-0169:"
#: The start of a dated provenance sentence; a date inside one ("Max, 2026-12-11:") takes a colon.
DATED = re.compile(r" \d{4}-\d{2}-\d{2}, ")
WHEN = datetime(2026, 12, 12, 3, 0, 0, tzinfo=UTC)


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def pin_text(repo_trust: Path = kit.REPO_TRUST) -> str:
    """This pin's TRUST, rebuilt from the repository's: the guard sync's sentences before D-CODEX-0169's
    sentence removed (when there are any), every dated sentence between D-CODEX-0169's and D-CODEX-0177's
    and after D-CODEX-0177's removed, and the hook hash put back to this pin's."""
    text = repo_trust.read_text(encoding="utf-8")
    assert text.count(D0169_START) == 1 and text.count(kit.SENTENCE_START) == 1 and text.endswith(kit.TAIL)
    d0169 = text.index(D0169_START)
    if GUARD_SYNC_START in text:
        start = text.index(GUARD_SYNC_START)
        assert text.count(GUARD_SYNC_START) == 1 and start < d0169
        text, d0169 = text[:start] + text[d0169:], start
    d0177 = text.index(kit.SENTENCE_START)
    assert d0169 < d0177
    between = DATED.search(text, d0169 + 1, d0177)
    if between:
        text, d0177 = text[:between.start()] + text[d0177:], between.start()
    later = DATED.search(text, d0177 + 1)
    end = later.start() if later else len(text) - len(kit.TAIL)
    text = text[:end] + kit.TAIL
    hook = json.loads(text)["hook_sha256"]
    assert text.count(hook) == 1
    return text.replace(hook, PIN_HOOK_SHA256)


def test_the_repositorys_trust_rebuilds_this_pin_byte_for_byte():
    text = pin_text()
    assert sha(text.encode("utf-8")) == PIN_TRUST_SHA256
    trust = json.loads(text)
    assert trust["codex_version"] == "codex-cli 0.177.1" and trust["hook_sha256"] == PIN_HOOK_SHA256
    assert trust["provenance"].endswith(text[text.index(kit.SENTENCE_START):-len(kit.TAIL)])


def test_the_rebuild_removes_a_later_guard_changes_sentences_and_hook(tmp_path):
    """The guard sync's shape (#303): sentences before D-CODEX-0169's, one between it and D-CODEX-0177's,
    one after, and another hook hash. The rebuild gives this pin's TRUST back."""
    text = pin_text()
    d0169, d0177 = text.index(D0169_START), text.index(kit.SENTENCE_START)
    synced = (text[:d0169] + GUARD_SYNC_START + "a). 2026-11-14, guard sync r2 (b, 2026-11-11, c)."
              + text[d0169:d0177] + " 2026-11-28, guard sync fix r4 (d)." + text[d0177:-len(kit.TAIL)]
              + " 2026-12-20, a later change (e)." + kit.TAIL).replace(PIN_HOOK_SHA256, "4" * 64)
    (tmp_path / "TRUST").write_text(synced, encoding="utf-8")
    assert sha(pin_text(tmp_path / "TRUST").encode("utf-8")) == PIN_TRUST_SHA256


def test_this_kit_starts_from_the_pair_d_codex_0169_installs():
    assert kit.LIVE_HOOK_SHA256 == kit_0169.LIVE_HOOK_SHA256
    assert kit.LIVE_TRUST_SHA256 == kit_0169.INSTALLED_TRUST_SHA256
    assert kit.OLD_VERSION_LINE == kit_0169.NEW_VERSION_LINE and kit.BACKUP != kit_0169.BACKUP


@pytest.fixture(scope="module")
def pin(tmp_path_factory) -> Path:
    """This pin's TRUST as a file, for the kit's repo_trust parameter."""
    text = pin_text()
    assert sha(text.encode()) == PIN_TRUST_SHA256
    path = tmp_path_factory.mktemp("pin") / "TRUST"
    path.write_text(text, encoding="utf-8")
    return path


def installed_text(pin: Path) -> str:
    """The installed TRUST, rebuilt from this pin's: the D-CODEX-0177 edits undone, the installed hook's hash."""
    repo, sentence = kit.repo_trust_and_sentence(pin)
    text = repo.replace(sentence, "").replace(kit.NEW_VERSION_LINE, kit.OLD_VERSION_LINE)
    return text.replace(PIN_HOOK_SHA256, kit.LIVE_HOOK_SHA256)


def verified(*_args, **_kwargs):
    return SimpleNamespace(ok=True, kind="verified", version="codex-cli 0.177.1", message="")


def refused(*_args, **_kwargs):
    return SimpleNamespace(ok=False, kind="version", version="codex-cli 0.169.1", message="pin differs")


def staged(live: Path, stage: Path, run=verified) -> int:
    return kit.stage(live, stage, codex="codex", lane_homes=["lane-a", "lane-b"], preflight_function=run,
                     repo_trust=live.parent / "pin-TRUST")


def swapped(live: Path, stage: Path) -> int:
    return kit.swap(live, stage, repo_trust=live.parent / "pin-TRUST")


def test_the_rebuilt_installed_trust_is_the_installed_one_and_derives_to_the_repository_pin(pin):
    text = installed_text(pin)
    assert sha(text.encode()) == kit.LIVE_TRUST_SHA256
    derived = kit.derive(text, *kit.repo_trust_and_sentence(pin))
    trust = json.loads(derived)
    assert trust["codex_version"] == "codex-cli 0.177.1" and trust["hook_sha256"] == kit.LIVE_HOOK_SHA256
    assert derived.replace(kit.LIVE_HOOK_SHA256, PIN_HOOK_SHA256) == pin.read_text(encoding="utf-8")
    assert sha(derived.encode()) == kit.INSTALLED_TRUST_SHA256
    assert sha(kit.derived_bytes(text.encode(), pin)) == kit.INSTALLED_TRUST_SHA256


@pytest.mark.parametrize("edit", [
    lambda t: t.replace(kit.OLD_VERSION_LINE, kit.NEW_VERSION_LINE),             # already moved
    lambda t: t.replace("installed only after", "installed after"),             # other provenance
    lambda t: t.replace('"override"', '"override "'),                           # other field
])
def test_derive_refuses_any_other_installed_trust(edit, pin):
    with pytest.raises(kit.Refusal):
        kit.derive(edit(installed_text(pin)), *kit.repo_trust_and_sentence(pin))


def test_derive_refuses_a_repository_trust_without_one_hook_hash_and_bytes_that_are_not_utf8(pin):
    repo, sentence = kit.repo_trust_and_sentence(pin)
    with pytest.raises(kit.Refusal):
        kit.derive(installed_text(pin), repo.replace('"hook_sha256"', '"hook"'), sentence)
    with pytest.raises(kit.Refusal):
        kit.derived_bytes(b"\xff" + installed_text(pin).encode(), pin)


@pytest.fixture
def live(tmp_path, monkeypatch, pin):
    hook = b"#!/bin/sh\nexit 0\n"
    monkeypatch.setattr(kit, "LIVE_HOOK_SHA256", sha(hook))
    text = installed_text(pin)                  # carries the patched hook hash
    monkeypatch.setattr(kit, "LIVE_TRUST_SHA256", sha(text.encode()))
    monkeypatch.setattr(kit, "INSTALLED_TRUST_SHA256", sha(kit.derived_bytes(text.encode(), pin)))
    (tmp_path / "pin-TRUST").write_bytes(pin.read_bytes())   # staged() and swapped() read it here
    directory = tmp_path / "guard"
    directory.mkdir(mode=0o700)
    (directory / "never-rules-hook.sh").write_bytes(hook)
    (directory / "TRUST").write_text(text)
    return directory


def test_stage_swap_and_rollback(live, tmp_path):
    before = (live / "TRUST").read_bytes()
    stage = tmp_path / "stage"
    assert staged(live, stage) == 0
    assert (live / "TRUST").read_bytes() == before and not (live / kit.BACKUP).exists()
    new = (stage / "guard/TRUST").read_bytes()
    assert json.loads(new)["codex_version"] == "codex-cli 0.177.1"
    record = json.loads((stage / kit.PREFLIGHT).read_text())
    assert record["trust_sha256"] == sha(new) and record["lanes"] == ["lane-a", "lane-b"]
    assert swapped(live, stage) == 0
    assert (live / "TRUST").read_bytes() == new and (live / kit.BACKUP).read_bytes() == before
    assert oct((live / "TRUST").stat().st_mode & 0o777) == "0o600"
    with pytest.raises(kit.Refusal):            # the live pair moved: a second swap refuses
        swapped(live, stage)
    assert kit.rollback(live, now=WHEN) == 0
    assert (live / "TRUST").read_bytes() == before and not (live / kit.BACKUP).exists()
    assert (live / f"{kit.BACKUP}.rolled-back-20261212T030000Z").read_bytes() == before
    assert staged(live, tmp_path / "stage-2") == 0 and swapped(live, tmp_path / "stage-2") == 0   # a retry runs


def test_stage_refuses_an_existing_folder_a_folder_inside_live_and_a_moved_live_pair(live, tmp_path, pin):
    (tmp_path / "stage").mkdir()
    with pytest.raises(kit.Refusal):
        staged(live, tmp_path / "stage")
    with pytest.raises(kit.Refusal):
        staged(live, live / "stage")
    assert not (live / "stage").exists()
    with pytest.raises(kit.Refusal):
        kit.stage(live, tmp_path / "no-lanes", codex="codex", lane_homes=[], preflight_function=verified,
                  repo_trust=pin)
    (live / "TRUST").write_text((live / "TRUST").read_text() + " ")
    with pytest.raises(kit.Refusal):
        staged(live, tmp_path / "other")
    assert not (tmp_path / "other").exists() and not (tmp_path / "no-lanes").exists()


def test_stage_refuses_a_moved_hook(live, tmp_path):
    (live / "never-rules-hook.sh").write_bytes(b"#!/bin/sh\nexit 1\n")
    with pytest.raises(kit.Refusal):
        staged(live, tmp_path / "stage")
    assert not (tmp_path / "stage").exists()


def test_stage_imports_the_preflight_before_it_writes(live, tmp_path, monkeypatch, pin):
    def missing():
        raise ModuleNotFoundError("No module named 'subfleet'")
    monkeypatch.setattr(kit, "_preflight_function", missing)
    with pytest.raises(ModuleNotFoundError):
        kit.stage(live, tmp_path / "stage", codex="codex", lane_homes=["lane-a"], repo_trust=pin)
    assert not (tmp_path / "stage").exists()


def test_a_lane_that_does_not_verify_leaves_no_preflight_record_and_swap_refuses(live, tmp_path):
    calls = []

    def one_refuses(codex, *, home, **_kwargs):
        calls.append(home)
        return refused() if home == "lane-b" else verified()
    stage = tmp_path / "stage"
    assert staged(live, stage, one_refuses) == 1 and calls == ["lane-a", "lane-b"]
    assert not (stage / kit.PREFLIGHT).exists()
    with pytest.raises(kit.Refusal):
        swapped(live, stage)
    assert not (live / kit.BACKUP).exists()


def test_swap_refuses_a_stage_without_a_preflight(live, tmp_path, pin):
    stage = tmp_path / "stage"
    assert kit.stage(live, stage, codex=None, lane_homes=[], repo_trust=pin) == 0
    with pytest.raises(kit.Refusal):
        swapped(live, stage)
    assert not (live / kit.BACKUP).exists()


def test_swap_refuses_a_changed_stage_and_an_existing_backup(live, tmp_path):
    stage = tmp_path / "stage"
    staged(live, stage)
    (stage / "guard/TRUST").write_bytes((stage / "guard/TRUST").read_bytes() + b" ")
    with pytest.raises(kit.Refusal):            # the recorded digest no longer matches
        swapped(live, stage)
    changed = sha((stage / "guard/TRUST").read_bytes())
    (stage / "TRUST.sha256").write_text(changed + "\n")
    record = json.loads((stage / kit.PREFLIGHT).read_text())
    (stage / kit.PREFLIGHT).write_text(json.dumps({**record, "trust_sha256": changed}))
    with pytest.raises(kit.Refusal, match="derivation"):   # digest and record match; the bytes are not the derivation
        swapped(live, stage)
    assert not (live / kit.BACKUP).exists()
    (live / kit.BACKUP).write_text("x")
    other = tmp_path / "other"
    staged(live, other)
    with pytest.raises(kit.Refusal):
        swapped(live, other)
    with pytest.raises(kit.Refusal):            # a backup that is not the pre-move TRUST is never restored
        kit.rollback(live)


def test_swap_refuses_a_moved_hook(live, tmp_path):
    stage = tmp_path / "stage"
    staged(live, stage)
    (live / "never-rules-hook.sh").write_bytes(b"#!/bin/sh\nexit 1\n")
    with pytest.raises(kit.Refusal):
        swapped(live, stage)
    assert not (live / kit.BACKUP).exists()


def test_rollback_after_a_swap_that_stopped_before_its_rename_frees_the_retry(live, tmp_path):
    before = (live / "TRUST").read_bytes()
    (live / kit.BACKUP).write_bytes(before)      # what swap leaves when _replace fails
    assert kit.rollback(live, now=WHEN) == 0
    assert (live / "TRUST").read_bytes() == before and not (live / kit.BACKUP).exists()
    assert staged(live, tmp_path / "stage") == 0 and swapped(live, tmp_path / "stage") == 0


def test_rollback_refuses_once_a_later_guard_change_owns_the_pair(live, tmp_path):
    staged(live, tmp_path / "stage")
    swapped(live, tmp_path / "stage")
    installed = (live / "TRUST").read_bytes()
    later = installed.replace(b"installed only after", b"installed later after")
    (live / "TRUST").write_bytes(later)          # a later TRUST, same hook
    with pytest.raises(kit.Refusal):
        kit.rollback(live)
    assert (live / "TRUST").read_bytes() == later and (live / kit.BACKUP).exists()
    (live / "TRUST").write_bytes(installed)
    (live / "never-rules-hook.sh").write_bytes(b"#!/bin/sh\nexit 1\n")   # a later hook
    with pytest.raises(kit.Refusal):
        kit.rollback(live)
    assert (live / "TRUST").read_bytes() == installed and (live / kit.BACKUP).exists()


def test_rollback_refuses_without_a_backup(live):
    with pytest.raises(kit.Refusal):
        kit.rollback(live)


def test_main_maps_a_refusal_to_2_and_an_os_error_to_3(live, tmp_path, capsys):
    assert kit.main(["rollback", "--live", str(live)]) == 2
    assert "refused:" in capsys.readouterr().err
    assert kit.main(["swap", "--live", str(live), "--stage", str(tmp_path / "missing")]) == 3
    assert "error:" in capsys.readouterr().err


def test_stage_refuses_a_derivation_other_than_the_pinned_one(live, tmp_path, monkeypatch):
    monkeypatch.setattr(kit, "INSTALLED_TRUST_SHA256", "0" * 64)
    with pytest.raises(kit.Refusal, match="pinned"):
        staged(live, tmp_path / "stage")
    assert not (tmp_path / "stage").exists()


def test_swap_refuses_a_stage_whose_digest_is_not_the_pin(live, tmp_path, monkeypatch):
    stage = tmp_path / "stage"
    staged(live, stage)
    monkeypatch.setattr(kit, "INSTALLED_TRUST_SHA256", "0" * 64)
    with pytest.raises(kit.Refusal, match="pinned"):
        swapped(live, stage)
    assert not (live / kit.BACKUP).exists()


def test_rollback_reads_nothing_from_the_checkout(live, tmp_path, monkeypatch):
    before = (live / "TRUST").read_bytes()
    staged(live, tmp_path / "stage")
    swapped(live, tmp_path / "stage")

    def checkout_moved(*_args, **_kwargs):
        raise AssertionError("rollback read the checkout's TRUST")
    monkeypatch.setattr(kit, "repo_trust_and_sentence", checkout_moved)
    monkeypatch.setattr(kit, "REPO_TRUST", tmp_path / "missing")
    assert kit.rollback(live, now=WHEN) == 0
    assert (live / "TRUST").read_bytes() == before


def test_a_failed_backup_write_leaves_no_backup_and_the_retry_runs(live, tmp_path, monkeypatch):
    before = (live / "TRUST").read_bytes()
    stage = tmp_path / "stage"
    staged(live, stage)
    real_fsync = kit.os.fsync

    def full_disk(_fd):
        raise OSError(28, "No space left on device")
    monkeypatch.setattr(kit.os, "fsync", full_disk)
    with pytest.raises(OSError):
        swapped(live, stage)
    assert sorted(p.name for p in live.iterdir()) == ["TRUST", "never-rules-hook.sh"]
    assert (live / "TRUST").read_bytes() == before
    monkeypatch.setattr(kit.os, "fsync", real_fsync)
    assert swapped(live, stage) == 0 and (live / kit.BACKUP).read_bytes() == before


def test_a_preflight_that_raises_leaves_its_lane_unverified(live, tmp_path):
    def b_raises(codex, *, home, **_kwargs):
        if home == "lane-b":
            raise RuntimeError("app-server exited")
        return verified()
    stage = tmp_path / "stage"
    assert staged(live, stage, b_raises) == 1
    assert not (stage / kit.PREFLIGHT).exists()


def test_stage_hands_the_preflight_arguments_its_signature_accepts(live, tmp_path):
    """Binds against the preflight this test run imports (the checkout's); the hub's dry run uses the installed one."""
    preflight = pytest.importorskip("subfleet.guard.preflight").preflight
    calls = []

    def record(codex, **kwargs):
        calls.append((codex, kwargs))
        return verified()
    stage = tmp_path / "stage"
    assert staged(live, stage, record) == 0 and [kwargs["home"] for _codex, kwargs in calls] == ["lane-a", "lane-b"]
    for codex, kwargs in calls:
        inspect.signature(preflight).bind(codex, **kwargs)
        assert kwargs["hook_path"] == live / "never-rules-hook.sh" and kwargs["trust_path"] == stage / "guard/TRUST"
        assert kwargs["use_cache"] is False and kwargs["state_root"] == stage
        assert kwargs["workdir"].parent == stage and kwargs["cache_directory"].parent == stage


def test_main_wires_stage_and_maps_a_missing_runtime_to_3(live, tmp_path, monkeypatch, capsys, pin):
    # main passes no repo_trust, so stage uses its keyword default, bound when the kit loaded
    monkeypatch.setitem(kit.stage.__kwdefaults__, "repo_trust", pin)
    monkeypatch.setattr(kit, "_preflight_function", lambda: verified)
    stage = tmp_path / "stage"
    assert kit.main(["stage", "--live", str(live), "--stage", str(stage), "--codex", "codex",
                     "--lane-home", "lane-a", "--lane-home", "lane-b"]) == 0
    assert json.loads((stage / kit.PREFLIGHT).read_text())["lanes"] == ["lane-a", "lane-b"]

    def missing():
        raise ModuleNotFoundError("No module named 'subfleet'")
    monkeypatch.setattr(kit, "_preflight_function", missing)
    assert kit.main(["stage", "--live", str(live), "--stage", str(tmp_path / "stage-2"),
                     "--codex", "codex", "--lane-home", "lane-a"]) == 3
    assert "installed runtime" in capsys.readouterr().err and not (tmp_path / "stage-2").exists()


def test_inside_matches_the_live_folder_by_identity(live, tmp_path):
    alias = tmp_path / "alias"
    alias.symlink_to(live)
    assert kit._inside(alias / "stage", live) and not kit._inside(tmp_path / "stage", live)
    other_case = live.parent / live.name.upper()
    if other_case.exists():                     # a case-insensitive volume, as APFS is by default
        assert kit._inside(other_case / "stage", live)
        with pytest.raises(kit.Refusal):
            staged(live, other_case / "stage")
        assert not (live / "stage").exists()


def test_rollback_checks_the_aside_name_before_it_writes(live, tmp_path):
    before = (live / "TRUST").read_bytes()
    staged(live, tmp_path / "stage")
    swapped(live, tmp_path / "stage")
    installed = (live / "TRUST").read_bytes()
    (live / f"{kit.BACKUP}.rolled-back-20261212T030000Z").write_bytes(b"an earlier rollback")
    with pytest.raises(kit.Refusal, match="exists"):
        kit.rollback(live, now=WHEN)
    assert (live / "TRUST").read_bytes() == installed and (live / kit.BACKUP).read_bytes() == before
    assert kit.rollback(live, now=WHEN + timedelta(seconds=1)) == 0 and (live / "TRUST").read_bytes() == before
