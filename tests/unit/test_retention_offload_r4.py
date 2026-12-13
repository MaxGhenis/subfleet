"""Ownership journal and publication regressions on synthetic directories."""
from __future__ import annotations

import errno
import hashlib
import json
import os
import shutil
import signal
import time
from dataclasses import dataclass
from pathlib import Path

import pytest

from subfleet import retention_fs as rfs
from subfleet import retention_offload as rof
from subfleet import retention_volume as rvol


NAME = "nonexistent-offload-job"
BUNDLE = "commits.bundle"
HEAD = "1" * 40
REF = "refs/heads/nonexistent-offload-fixture"
PAYLOAD = f"# v2 git bundle\n{HEAD} {REF}\n\nsynthetic bytes\n".encode()


@dataclass
class Archive:
    root: Path
    target: Path
    volume: rvol.Volume
    payloads: dict[str, bytes]

    @property
    def internal(self) -> Path:
        return self.root / "archive" / NAME

    @property
    def external(self) -> Path:
        return self.target / rof.FOLDER / rof._source(self.root) / NAME

    def offload(self, **kwargs) -> dict:
        report = rof.offload(self.root, self.target, **kwargs)
        assert not report["refused"], report
        return (report["results"] or report["skipped"])[0]

    def recall(self) -> dict:
        return rof.recall(self.root, NAME, drop_external=True)["results"][0]


def _volume(path: Path, uuid_suffix: str) -> rvol.Volume:
    return rvol.Volume(uuid=f"00000000-0000-4000-8000-0000000008{uuid_suffix}", name=path.name,
                       mount=path, fstype="apfs", local=True, owners=True, readonly=False,
                       free=10 ** 12, encrypted=True)


@pytest.fixture
def synthetic(tmp_path, monkeypatch):
    """Write manifests and bytes directly. No repositories or volume probes."""
    monkeypatch.setattr(rfs, "fullsync", os.fsync)
    counter = 0

    def make(count: int = 3, *, bundle: bool = True) -> Archive:
        nonlocal counter
        counter += 1
        base = tmp_path.resolve() / str(counter)
        root, mount = base / "state", base / "synthetic-volume"
        target = mount / "backups"
        target.mkdir(parents=True)
        internal, external = _volume(root, "aa"), _volume(mount, "ab")

        def volumes(path: Path | None = None) -> list[rvol.Volume]:
            if path is None:
                return [internal, external]
            resolved = path.resolve()
            found = [volume for volume in (internal, external) if resolved.is_relative_to(volume.mount)]
            assert len(found) == 1, path
            return found

        monkeypatch.setattr(rvol, "volumes", volumes)
        archive = Archive(root, target, external, {})
        files = archive.internal / "files"
        files.mkdir(parents=True, mode=0o700)
        entries = []
        for index in range(count):
            data = f"synthetic bytes {index}\n".encode()
            path = files / "staged-source"
            path.touch(mode=0o600)
            path.write_bytes(data)
            # Use the archive builder's own shape for stored-file names so
            # the byte-count projection includes representative key lengths.
            store = rfs.sig_key(path.stat())
            path.rename(files / store)
            archive.payloads[f"files/{store}"] = data
            entries.append({"store": store, "size": len(data), "sha256": hashlib.sha256(data).hexdigest()})
        manifest = {"job_id": NAME, "trees": {"job": {"entries": entries}}}
        if bundle:
            (archive.internal / BUNDLE).write_bytes(PAYLOAD)
            archive.payloads[BUNDLE] = PAYLOAD
            manifest["git"] = {"bundle": BUNDLE, "bundle_heads": {REF: HEAD}, "bundle_bytes": len(PAYLOAD)}
        raw = json.dumps(manifest).encode()
        (archive.internal / "manifest.json").write_bytes(raw)
        (archive.internal / "summary.json").write_text(json.dumps({
            "manifest_sha256": hashlib.sha256(raw).hexdigest(),
            "archived_bytes": sum(entry["size"] for entry in entries),
            "bundle_bytes": len(PAYLOAD) if bundle else 0,
        }))
        return archive

    return make


def _kill_offload_at(archive: Archive, step: str, occurrence: int = 1) -> None:
    """The kernel drops the archive lock and skips every Python finally block."""
    child = os.fork()
    if child == 0:
        remaining = occurrence

        def kill_at(name: str) -> None:
            nonlocal remaining
            if name == step:
                remaining -= 1
                if remaining == 0:
                    os.kill(os.getpid(), signal.SIGKILL)

        rof.HOOK = kill_at
        try:
            archive.offload()
        finally:
            os._exit(1)
    _, status = os.waitpid(child, 0)
    assert os.waitstatus_to_exitcode(status) == -signal.SIGKILL, (step, occurrence, status)


def _state(archive: Archive) -> str:
    stub = rof.read_stub(archive.root, NAME)
    assert stub is not None
    return stub["state"]


def _matches(path: Path, data: bytes) -> bool:
    return path.is_file() and path.read_bytes() == data


def _verify_payloads(archive: Archive, path: Path) -> None:
    for relative, data in archive.payloads.items():
        assert (path / relative).read_bytes() == data, relative


def _finish(archive: Archive, step: str) -> None:
    assert _state(archive) == "offloaded", step
    _verify_payloads(archive, archive.external)
    assert all(not (archive.internal / relative).exists() for relative in archive.payloads), step
    assert {p.name for p in archive.external.iterdir()} == {"files", BUNDLE, rof.OWNER}, step
    assert {p.name for p in (archive.external / "files").iterdir()} == {
        Path(relative).name for relative in archive.payloads if relative.startswith("files/")
    }, step
    assert (archive.external / rof.OWNER).read_bytes().count(b"\n") == 1, step
    assert not list((archive.root / "archive").glob(".lock.*")), step
    assert rof.contents(archive.root, NAME) == archive.external


@pytest.mark.parametrize("phase", ["fresh", "verified-resume", "repair"])
def test_sigkill_at_every_offload_step(synthetic, monkeypatch, phase):
    def prepared() -> Archive:
        archive = synthetic()
        if phase != "fresh":
            assert archive.offload(keep_internal=True)["outcome"] == "verified"
        if phase == "repair":
            relative, data = next(iter(archive.payloads.items()))
            (archive.external / relative).write_bytes(b"!" * len(data))
        return archive

    reference = prepared()
    steps: list[str] = []
    with monkeypatch.context() as patch:
        patch.setattr(rof, "HOOK", steps.append)
        assert reference.offload()["outcome"] == "offloaded"
    _finish(reference, "reference")
    required = {
        "fresh": {"ledger-first", "stage-entry", "ledger-before-append", "ledger-appended",
                  "ledger-synced", "publish-entry", "ledger-compact", "ledger-compacted", "removed"},
        "verified-resume": {"reverified", "removing"},
        "repair": {"repairing", "repaired", "publish-entry"},
    }
    assert required[phase] <= set(steps)
    occurrences: dict[str, int] = {}
    for step in steps:
        occurrence = occurrences[step] = occurrences.get(step, 0) + 1
        archive = prepared()
        _kill_offload_at(archive, step, occurrence)
        for relative, data in archive.payloads.items():
            assert any(_matches(folder / relative, data) for folder in (archive.internal, archive.external)), (
                step, occurrence, relative)
        result = archive.offload()
        if step == "offloaded":
            assert "already offloaded" in result["reason"]
        else:
            assert result["outcome"] == "offloaded", (step, occurrence, result)
        _finish(archive, f"{step} #{occurrence}")
    print(f"SIGKILL cases ({phase}): {len(steps)}")


def test_legacy_ledger_can_be_read_resumed_and_dropped(synthetic):
    archive = synthetic()
    _kill_offload_at(archive, "stub-copying")
    (archive.external / "files").mkdir(parents=True)
    relative = next(iter(archive.payloads))
    owned = archive.external / relative
    shutil.copy2(archive.internal / relative, owned)
    original_inode = owned.stat().st_ino
    stub = rof.read_stub(archive.root, NAME)
    # The previous code's exact one-object format without a journal.
    legacy = {"format": 1, "source": rof._source(archive.root), "archive": NAME,
              "manifest_sha256": stub["manifest_sha256"], "volume": archive.volume.uuid.upper(),
              "directory": rof._identity(archive.external.stat()),
              "entries": {"files": rof._identity((archive.external / "files").stat()),
                          relative: rof._identity(owned.stat())}}
    (archive.external / rof.OWNER).write_bytes(json.dumps(legacy, sort_keys=True).encode() + b"\n")
    folder = rfs.open_dir(archive.external)
    try:
        assert rof._ownership(folder, stub, rof.plan(archive.root, NAME), create=False).data == legacy
    finally:
        os.close(folder)
    assert archive.offload()["outcome"] == "offloaded"
    assert owned.stat().st_ino == original_inode
    assert archive.recall()["external"] == "dropped"
    assert not archive.external.exists()
    _verify_payloads(archive, archive.internal)


@pytest.mark.parametrize("foreign", [False, True], ids=["resume", "keep-unowned-file"])
def test_torn_journal_tail_is_detected_and_never_trusted(synthetic, foreign):
    archive = synthetic()
    # The first batch claims files/. The next claims payloads before their rename.
    _kill_offload_at(archive, "ledger-appended", 2)
    marker = archive.external / rof.OWNER
    raw = marker.read_bytes()
    assert raw.endswith(b"\n")
    intact, tail = raw[:-1].rsplit(b"\n", 1)
    expected_paths = {name for name in archive.payloads if name.startswith("files/")}
    assert all(not (archive.external / name).exists() for name in expected_paths)
    if foreign:
        relative = sorted(expected_paths)[0]
        victim = archive.external / relative
        victim.write_bytes(archive.payloads[relative])
        inode = victim.stat().st_ino
        payload = json.dumps([[relative, rof._identity(victim.stat())]], separators=(",", ":")).encode()
        tail = hashlib.sha256(payload).hexdigest().encode() + b" " + payload
    # Checksum and JSON are complete, but the record's final newline is missing.
    marker.write_bytes(intact + b"\n" + tail)
    folder = rfs.open_dir(archive.external)
    try:
        with pytest.raises(rof.Failed, match=r"(?i)(torn|incomplete)"):
            rof._ownership(folder, rof.read_stub(archive.root, NAME), rof.plan(archive.root, NAME), create=False)
    finally:
        os.close(folder)
    if foreign:
        result = archive.offload()
        assert result["outcome"] == "failed", result
        assert marker.read_bytes() == intact + b"\n" + tail
        assert victim.stat().st_ino == inode and victim.read_bytes() == archive.payloads[relative]
        _verify_payloads(archive, archive.internal)
        assert archive.recall()["external"].startswith("kept")
        assert victim.stat().st_ino == inode and victim.read_bytes() == archive.payloads[relative]
    else:
        assert archive.offload()["outcome"] == "offloaded"
        _finish(archive, "torn journal")


def test_drop_recall_sweeps_an_interrupted_copy_after_discarding_a_torn_tail(synthetic):
    archive = synthetic()
    _kill_offload_at(archive, "ledger-appended", 2)
    marker = archive.external / rof.OWNER
    marker.write_bytes(marker.read_bytes()[:-1])
    assert list(archive.external.glob(".offload-file.*.tmp"))
    result = archive.recall()
    assert result["outcome"] == "recalled" and result["external"] == "dropped", result
    _verify_payloads(archive, archive.internal)
    assert not archive.external.exists()


def test_complete_journal_record_with_a_damaged_checksum_is_refused(synthetic):
    archive = synthetic()
    assert archive.offload()["outcome"] == "offloaded"
    with (archive.external / rof.OWNER).open("ab") as stream:
        stream.write(b"0" * 64 + b" []\n")
    with pytest.raises(rof.Failed, match=r"(?i)(checksum|damaged)"):
        rof.contents(archive.root, NAME)
    assert archive.recall()["outcome"] == "failed"
    _verify_payloads(archive, archive.external)


@pytest.mark.parametrize("directory", [False, True], ids=["matching-file", "empty-directory"])
def test_publish_does_not_replace_a_foreign_entry(synthetic, monkeypatch, directory):
    archive = synthetic()
    relative, data = next(iter(archive.payloads.items()))
    victim = archive.external / ("files" if directory else relative)
    occurrences = 0
    inode = None

    def create_foreign(step: str) -> None:
        nonlocal occurrences, inode
        if step == "ledger-synced":
            occurrences += 1
            if occurrences == (1 if directory else 2):
                assert not victim.exists()
                if directory:
                    victim.mkdir()
                else:
                    victim.write_bytes(data)
                inode = victim.stat().st_ino

    def foreign_is_intact() -> None:
        assert inode is not None and victim.stat().st_ino == inode
        if directory:
            assert not list(victim.iterdir())
        else:
            assert victim.read_bytes() == data

    with monkeypatch.context() as patch:
        patch.setattr(rof, "HOOK", create_foreign)
        assert archive.offload()["outcome"] == "failed"
    foreign_is_intact()
    assert archive.offload()["outcome"] == "failed"
    assert archive.recall()["external"].startswith("kept")
    foreign_is_intact()
    _verify_payloads(archive, archive.internal)


def test_append_error_leaves_unpublished_payloads_resumable(synthetic, monkeypatch):
    archive = synthetic()
    occurrences = 0

    def fail_second_append(step):
        nonlocal occurrences
        if step == "ledger-before-append":
            occurrences += 1
            if occurrences == 2:
                raise OSError(errno.EIO, "synthetic journal write failure")

    with monkeypatch.context() as patch:
        patch.setattr(rof, "HOOK", fail_second_append)
        result = archive.offload()
    assert result["outcome"] == "failed" and "synthetic journal write failure" in result["error"]
    assert all(not (archive.external / relative).exists() for relative in archive.payloads)
    _verify_payloads(archive, archive.internal)
    assert archive.offload()["outcome"] == "offloaded"
    _finish(archive, "append error")


def test_reclaiming_a_missing_owned_name_flushes_its_parent_first(synthetic, monkeypatch):
    archive = synthetic()
    assert archive.offload(keep_internal=True)["outcome"] == "verified"
    relative = next(iter(archive.payloads))
    missing = archive.external / relative
    missing.unlink()
    parent_inode = missing.parent.stat().st_ino
    order = []
    fullsync = rfs.fullsync

    def sync(fd):
        if os.fstat(fd).st_ino == parent_inode:
            order.append("parent-sync")
        fullsync(fd)

    def step(name):
        if name in ("ledger-before-append", "publish-entry"):
            order.append(name)

    monkeypatch.setattr(rfs, "fullsync", sync)
    monkeypatch.setattr(rof, "HOOK", step)
    assert archive.offload()["outcome"] == "offloaded"
    assert order[:3] == ["parent-sync", "ledger-before-append", "publish-entry"]
    _finish(archive, "reclaimed path")


@pytest.mark.parametrize("bundle", [False, True], ids=["stored-file", "bundle"])
def test_external_same_size_corruption_stops_every_internal_removal(synthetic, monkeypatch, bundle):
    archive = synthetic()
    relative = BUNDLE if bundle else next(iter(archive.payloads))

    def damage_copy(step):
        if step == "copied":
            victim = archive.external / relative
            data = victim.read_bytes()
            victim.write_bytes(data[:-1] + bytes([data[-1] ^ 1]))

    with monkeypatch.context() as patch:
        patch.setattr(rof, "HOOK", damage_copy)
        result = archive.offload()
    assert result["outcome"] == "failed" and "did not read back" in result["error"]
    assert relative in result["error"]
    assert _state(archive) == "copying"
    _verify_payloads(archive, archive.internal)
    assert archive.offload()["outcome"] == "offloaded"
    _finish(archive, "read-back failure")


def test_ledger_write_bytes_grow_linearly(synthetic, monkeypatch):
    def measure(count: int) -> tuple[int, int, float]:
        archive = synthetic(count, bundle=False)
        opened = set()
        byte_count = fullsyncs = 0
        cpu_elapsed = 0.0
        original_open, original_close, original_write = os.open, os.close, os.write
        fullsync = rfs.fullsync

        def track_open(name, flags, *args, **kwargs):
            fd = original_open(name, flags, *args, **kwargs)
            name = Path(os.fsdecode(name)).name
            if flags & (os.O_WRONLY | os.O_RDWR) and (name == rof.OWNER or rof._OWNER_TEMP.fullmatch(name)):
                opened.add(fd)
            return fd

        def track_close(fd):
            opened.discard(fd)
            return original_close(fd)

        def track_write(fd, data):
            nonlocal byte_count
            written = original_write(fd, data)
            if fd in opened:
                byte_count += written
            return written

        def track_sync(fd):
            nonlocal fullsyncs
            if fd in opened:
                fullsyncs += 1
            fullsync(fd)

        def timed(function):
            def execute(*args, **kwargs):
                nonlocal cpu_elapsed
                start = time.process_time()
                try:
                    return function(*args, **kwargs)
                finally:
                    cpu_elapsed += time.process_time() - start
            return execute

        with monkeypatch.context() as patch:
            patch.setattr(os, "open", track_open)
            patch.setattr(os, "close", track_close)
            patch.setattr(os, "write", track_write)
            patch.setattr(rfs, "fullsync", track_sync)
            patch.setattr(rof.Owner, "_append", timed(rof.Owner._append))
            patch.setattr(rof, "_write_owner", timed(rof._write_owner))
            result = archive.offload(keep_internal=True)
        assert result["outcome"] == "verified", result
        return byte_count, fullsyncs, cpu_elapsed

    small = measure(1000)
    large = measure(4000)
    print(f"ledger measurements (bytes, file syncs, writer CPU s): 1000={small} 4000={large}")
    projected_bytes = large[0] + (66640 - 4000) * (large[0] - small[0]) / 3000
    projected_cpu = large[2] + (66640 - 4000) * (large[2] - small[2]) / 3000
    assert small[1] == 11 and large[1] == 35, (small, large)
    assert 3.5 < large[0] / small[0] < 4.05, (small, large)
    print(f"ledger projection for 66640 files: {projected_bytes:.0f} bytes, "
          f"{(66640 + rof._CLAIM_BATCH - 1) // rof._CLAIM_BATCH + 3} file syncs, {projected_cpu:.4f} writer CPU s")
