"""Ownership journal and publication regressions on synthetic directories."""
from __future__ import annotations

import argparse
import builtins
import errno
import fcntl
import hashlib
import io
import json
import os
import shutil
import signal
import stat
import time
import weakref
import zlib
from dataclasses import dataclass, replace
from pathlib import Path

import pytest

from subfleet import retention_archive as rarch
from subfleet import retention_cli
from subfleet import retention_fs as rfs
from subfleet import retention_offload as rof
from subfleet import retention_volume as rvol
from subfleet.contracts import Exit


NAME = "nonexistent-offload-job"
BUNDLE = "commits.bundle"
# A minimal valid self-contained tree bundle, made without any Git writes.
HEAD = hashlib.sha1(b"tree 0\0").hexdigest()
PACK = b"PACK\0\0\0\2\0\0\0\1\x20" + zlib.compress(b"")
REF = "refs/heads/nonexistent-offload-fixture"
PAYLOAD = f"# v2 git bundle\n{HEAD} {REF}\n\n".encode() + PACK + hashlib.sha1(PACK).digest()


@dataclass
class Archive:
    root: Path
    target: Path
    volume: rvol.Volume
    payloads: dict[str, bytes]
    name: str = NAME

    @property
    def internal(self) -> Path:
        return self.root / "archive" / self.name

    @property
    def external(self) -> Path:
        return self.target / rof.FOLDER / rof._source(self.root) / self.name

    @property
    def cleared(self) -> Path:
        return self.root / "cleared.json"

    def rows(self, **fields) -> dict:
        return {"schema": rarch.SCHEMA, "job_id": self.name, "rows": {"jobs": [{"job_id": self.name, **fields}]}}

    def only(self, *others: Archive) -> str:
        path = self.root.parent / "only@names"
        data = "".join(a.name + "\n" for a in (self, *others)).encode()
        path.write_bytes(data)
        return f"{path}@{hashlib.sha256(data).hexdigest()}"

    def report(self, *others: Archive, **kwargs) -> dict:
        return rof.offload(self.root, self.target, only=self.only(*others), cleared=self.cleared, **kwargs)

    def offload(self, **kwargs) -> dict:
        report = self.report(**kwargs)
        assert not report["refused"], report
        return (report["results"] or report["skipped"])[0]

    def recall(self) -> dict:
        return rof.recall(self.root, self.name, drop_external=True)["results"][0]


def _volume(path: Path, uuid_suffix: str) -> rvol.Volume:
    return rvol.Volume(uuid=f"00000000-0000-4000-8000-0000000008{uuid_suffix}", name=path.name,
                       mount=path, fstype="apfs", local=True, owners=True, readonly=False,
                       free=10 ** 12, block_size=8192, encrypted=True)


@pytest.fixture
def synthetic(tmp_path, monkeypatch):
    """Write synthetic archives and empty Git directories directly. No volume probes."""
    # Exercise the real fullsync path, including the strict target probe,
    # without asking the host drive to flush its entire cache.
    command = getattr(fcntl, "F_FULLFSYNC", 51)
    monkeypatch.setattr(fcntl, "F_FULLFSYNC", command, raising=False)
    original, sync = fcntl.fcntl, os.fsync

    def synthetic_fcntl(fd, op, *args):
        if op == command:
            sync(fd)
            return 0
        return original(fd, op, *args)

    monkeypatch.setattr(fcntl, "fcntl", synthetic_fcntl)
    counter = 0

    def make(count: int = 3, *, bundle: bool = True, beside: Archive | None = None,
             payload: bytes | None = None) -> Archive:
        nonlocal counter
        counter += 1
        if beside is None:
            base = tmp_path.resolve() / str(counter)
            root, mount = base / "state", base / "synthetic-volume"
            target = mount / "backups"
            target.mkdir(parents=True)
        else:
            root, mount, target = beside.root, beside.volume.mount, beside.target
        internal, external = _volume(root, "aa"), _volume(mount, "ab")

        def volumes(path: Path | None = None) -> list[rvol.Volume]:
            if path is None:
                return [internal, external]
            resolved = path.resolve()
            found = [volume for volume in (internal, external) if resolved.is_relative_to(volume.mount)]
            assert len(found) == 1, path
            return found

        monkeypatch.setattr(rvol, "volumes", volumes)
        archive = Archive(root, target, external, {}, NAME if beside is None else f"{NAME}-{counter}")
        files = archive.internal / "files"
        files.mkdir(parents=True, mode=0o700)
        entries = []
        for index in range(count):
            data = f"synthetic bytes {index}\n".encode() if payload is None else payload
            path = files / "staged-source"
            path.touch(mode=0o600)
            path.write_bytes(data)
            # Use the archive builder's own shape for stored-file names so
            # the byte-count projection includes representative key lengths.
            store = rfs.sig_key(path.stat())
            path.rename(files / store)
            archive.payloads[f"files/{store}"] = data
            entries.append({"p": f"nonexistent-file-{index}", "store": store, "size": len(data),
                            "sha256": hashlib.sha256(data).hexdigest()})
        common = root / "nonexistent-repository.git"
        if beside is None:
            (common / "objects").mkdir(parents=True)
            (common / "refs").mkdir()
            (common / "HEAD").write_text(f"ref: {REF}\n")
            archive.cleared.write_text(json.dumps({"repositories": [str(common)]}))
        (archive.internal / "rows.json").write_text(json.dumps(archive.rows()))
        manifest = {"schema": rarch.SCHEMA, "job_id": archive.name, "trees": {"job": {"entries": entries}},
                    "git": {"common": str(common)}}
        if bundle:
            (archive.internal / BUNDLE).write_bytes(PAYLOAD)
            archive.payloads[BUNDLE] = PAYLOAD
            manifest["git"].update(bundle=BUNDLE, bundle_heads={REF: HEAD}, bundle_bytes=len(PAYLOAD))
        raw = json.dumps(manifest).encode()
        (archive.internal / "manifest.json").write_bytes(raw)
        (archive.internal / "summary.json").write_text(json.dumps({
            "manifest_sha256": hashlib.sha256(raw).hexdigest(),
            "stored_files": count,
            "archived_bytes": sum(entry["size"] for entry in entries),
            "bundle_bytes": len(PAYLOAD) if bundle else 0,
        }))
        return archive

    return make


def _watch_paths(patch, *forbidden):
    """Catch absolute paths and bare components opened relative to a directory fd."""
    forbidden = set(forbidden)
    seen = []

    def spy(owner, attribute):
        original = getattr(owner, attribute)

        def record(*args, **kwargs):
            path = args[0] if args else kwargs.get("path", kwargs.get("file"))
            if isinstance(path, (str, bytes, os.PathLike)):
                if not forbidden.isdisjoint(Path(os.fsdecode(path)).parts):
                    seen.append((attribute, path))
            return original(*args, **kwargs)

        patch.setattr(owner, attribute, record)

    for attr in ("open", "stat", "lstat", "listdir", "scandir"):
        spy(os, attr)
    spy(builtins, "open")
    spy(io, "open")
    spy(os.path, "isdir")
    spy(os.path, "islink")
    return seen


def _run_cli(a, patch, *flags):
    from subfleet import cli
    patch.setenv("SUBFLEET_HOME", str(a.root))
    return cli.main(["retention", "offload", "--to", str(a.target), "--cleared", str(a.cleared), *flags])


@pytest.mark.parametrize("dry", [False, True])
@pytest.mark.parametrize("as_json", [False, True])
@pytest.mark.parametrize("empty", [False, True])
def test_only_never_touches_unlisted(synthetic, monkeypatch, capsys, dry, as_json, empty):
    a = synthetic(1, bundle=False)
    hidden = synthetic(1, bundle=False, beside=a)
    lock = hidden.internal.parent / f".lock.{hidden.name}"
    lock.touch()
    path = a.root / "names@approved"
    data = b"# synthetic\r\n\n"
    if not empty:
        (a.internal.parent / "alias").symlink_to(hidden.internal, target_is_directory=True)
        data += f"{a.name}\r\n{a.name}\nalias\nmissing-one\nmissing-two\n".encode()
    path.write_bytes(data)
    digest = hashlib.sha256(data).hexdigest()
    flags = ["--only", f"{path}@{digest.upper()}", "--show-holds"]
    if dry:
        flags.append("--dry-run")
    if as_json:
        flags.append("--json")

    def guard(function):
        def check(*args, **kwargs):
            assert hidden.name not in args
            return function(*args, **kwargs)
        return check

    with monkeypatch.context() as patch:
        seen = _watch_paths(patch, hidden.name, lock.name)
        patch.setattr(rof, "valid_name", guard(rof.valid_name))
        patch.setattr(rof.screen._Matcher, "search", guard(rof.screen._Matcher.search))
        code = _run_cli(a, patch, *flags)
    output = capsys.readouterr()
    assert not seen and lock.exists()
    assert code == Exit.OK and hidden.name not in output.out + output.err
    count, unlisted, missing = (0, 2, 0) if empty else (4, 1, 2)
    if as_json:
        report = json.loads(output.out)
        assert report["only"] == {"sha256": digest, "names": count}
        assert (report["not_listed"], report["listed_missing"]) == (unlisted, missing)
        assert not report["skipped"] and not any(r["count"] for r in report["screen"].values())
        assert [row["archive"] for row in report["batch"]] == ([] if empty else [a.name])
    else:
        assert f"only {count} names, not_listed {unlisted}, listed_missing {missing}" in output.out
    assert a.external.exists() == (not dry and not empty)
    log = a.internal.parent / rof.LOG
    assert not log.exists() or hidden.name not in log.read_text()


@pytest.mark.parametrize("dry", [False, True])
@pytest.mark.parametrize(("case", "reason"), [
    ("absent", "--only is required"), ("wrong", "SHA256 mismatch"), ("short", "64-hex"),
    ("nonhex", "64-hex"), ("link", "cannot open"), ("relative", "absolute"),
    ("large", "16 MiB"), ("fifo", "regular file"), ("missing", "cannot open"),
    ("bad", "invalid archive name"), ("encoding", "invalid UTF-8"), ("changed", "size changed"),
])
def test_only_refuses_before_access(synthetic, monkeypatch, capsys, dry, case, reason):
    a = synthetic(1, bundle=False)
    path = a.root / "allow"
    data = f"# comment\n\n{a.name}\n".encode()
    if case == "bad":
        data += b"never-echo/invalid\n"
    if case == "encoding":
        data += b"never-echo\xff\n"
    if case == "large":
        data = b"#" + b"x" * (16 << 20)
    digest = hashlib.sha256(data).hexdigest()
    if case == "fifo":
        os.mkfifo(path)
    elif case not in ("missing", "absent"):
        path.write_bytes(data)
    if case == "changed":
        initial, fstat = path.stat(), os.fstat

        def truncate(fd):
            info = fstat(fd)
            if os.path.samestat(info, initial):
                os.truncate(path, 0)
            return info

        monkeypatch.setattr(os, "fstat", truncate)
    if case == "link":
        link = a.root / "link"
        link.symlink_to(path)
        path = link
    if case == "relative":
        monkeypatch.chdir(a.root)
        path = Path(path.name)
    digest = {"wrong": "0" * 64, "short": digest[:-1], "nonhex": "g" * 64}.get(case, digest)
    flags = [] if case == "absent" else ["--only", f"{path}@{digest}"]
    if dry:
        flags.append("--dry-run")
    with monkeypatch.context() as patch:
        seen = _watch_paths(patch, "archive", a.name, f".lock.{a.name}")
        patch.setattr(rof, "target", lambda *a, **kw: pytest.fail("checked target"))
        code = _run_cli(a, patch, "--json", *flags)
    output = capsys.readouterr()
    assert not seen and code == Exit.INVALID_INPUT
    assert "never-echo" not in output.out + output.err
    refusal = json.loads(output.out)
    assert refusal["only"] is None and reason in refusal["message"]
    if case == "absent":
        assert refusal["message"] == "retention offload: --only is required"
    else:
        line = 4 if case in ("bad", "encoding") else 1
        assert f"line {line}" in refusal["message"]


def test_only_at_size_limit_preserves_exact_names(tmp_path):
    data = b" padded \n#".ljust(16 << 20, b"x")
    path = tmp_path / "list"
    path.write_bytes(data)
    digest = hashlib.sha256(data).hexdigest()
    assert rof._allowlist(f"{path}@{digest}") == ({" padded "}, digest)


@pytest.mark.parametrize("show", [False, True])
@pytest.mark.parametrize("as_json", [False, True])
def test_only_hold_visibility(synthetic, monkeypatch, capsys, caplog, show, as_json):
    caplog.set_level("DEBUG")
    a = synthetic(1, bundle=False)
    early, late = [synthetic(1, bundle=False, beside=a) for _ in range(2)]
    (early.internal / "summary.json").write_bytes(b"{")
    (late.internal / "rows.json").write_text(json.dumps(late.rows(prompt="FRS")))
    flags = ["--only", a.only(early, late)]
    if show:
        flags.append("--show-holds")
    if as_json:
        flags.append("--json")
    assert _run_cli(a, monkeypatch, *flags) == Exit.OK
    output = capsys.readouterr()
    log = (a.internal.parent / rof.LOG).read_text()
    assert json.loads(log)["archive"] == a.name
    for held in (early, late):
        assert (held.name in output.out) == show
        assert held.name not in output.err + log + caplog.text
    if as_json:
        report = json.loads(output.out)
        assert report["screen"]["unreadable"]["count"] == report["screen"]["records"]["count"] == 1
        assert report["screen_omitted"] == 0
        assert [row["archive"] for row in report["skipped"]] == ([early.name, late.name] if show else [])
        assert report["results"][0]["archive"] == a.name
    else:
        assert "screen unreadable (1)" in output.out and "screen records (1)" in output.out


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
        "fresh": {"ledger-first", "stage-entry", "group-flushed", "ledger-before-append", "ledger-appended",
                  "ledger-synced", "publish-entry", "ledger-compact", "ledger-compacted", "removed"},
        "verified-resume": {"group-flushed", "reverified", "removing"},
        "repair": {"repairing", "group-flushed", "repaired", "publish-entry"},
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
    assert 3.5 < large[0] / small[0] < 4.05, (small, large)
    print(f"ledger projection for 66640 files: {projected_bytes:.0f} bytes, "
          f"{(66640 + rof._CLAIM_BATCH - 1) // rof._CLAIM_BATCH + 3} file syncs, {projected_cpu:.4f} writer CPU s")


def test_thousand_files_bound_drive_flushes_on_copy_and_resume(synthetic, monkeypatch):
    archive = synthetic(1000, bundle=False)
    handed = set()
    flushes = 0

    def fullsync(fd):
        nonlocal flushes
        flushes += 1

    monkeypatch.setattr(os, "fsync", lambda fd: handed.add(os.fstat(fd).st_ino))
    monkeypatch.setattr(rfs, "fullsync", fullsync)
    monkeypatch.setattr(rfs, "flush_drive", fullsync)
    target_probe = 1 if rof.sys.platform == "darwin" else 0
    for phase in ("copy only", "resume", "fresh offload"):
        if phase == "fresh offload":
            archive = synthetic(1000, bundle=False)
        flushes = 0
        handed.clear()
        keep = phase == "copy only"
        expected = "verified" if keep else "offloaded"
        assert archive.offload(keep_internal=keep)["outcome"] == expected
        # Eight groups, at most one data flush and one claim flush each,
        # plus at most 25 flushes for directories, snapshots, stubs and log.
        assert flushes <= 2 * 8 + 25 + target_probe
        assert handed == {p.stat().st_ino for p in (archive.external / "files").iterdir()}
        assert len(handed) == 1000
        print(f"1000 files ({phase}): {flushes} full syncs")


def test_payload_flush_precedes_claims_and_exclusive_renames(synthetic, monkeypatch):
    archive = synthetic(5, bundle=False)
    # Each fixture file has the same size. Two fit exactly, three do not.
    monkeypatch.setattr(rof, "_GROUP_BYTES", 2 * len(next(iter(archive.payloads.values()))))
    marker = archive.external / rof.OWNER
    events = []
    handed = []
    original_rename = rof._rename_exclusive
    original_write = rof._write_all

    def hand_over(fd):
        st = os.fstat(fd)
        assert st.st_size == len(next(iter(archive.payloads.values())))
        handed.append(st.st_ino)
        events.append("fsync")

    def flush(fd):
        if handed:
            inode = os.fstat(fd).st_ino
            if inode == handed[-1]:
                events.append("flush")
            elif inode == marker.stat().st_ino:
                events.append("claims flushed")

    def write(fd, data, **kwargs):
        if handed and os.fstat(fd).st_ino == marker.stat().st_ino:
            events.append("claims")
        original_write(fd, data, **kwargs)

    def rename(src, temporary, dst, final, flags):
        if final != b"files":
            events.append("rename")
        return original_rename(src, temporary, dst, final, flags)

    monkeypatch.setattr(os, "fsync", hand_over)
    monkeypatch.setattr(rfs, "fullsync", flush)
    monkeypatch.setattr(rfs, "flush_drive", flush)    # The group flush, strict on macOS.
    monkeypatch.setattr(rof, "_write_all", write)
    monkeypatch.setattr(rof, "_rename_exclusive", rename)
    assert archive.offload()["outcome"] == "offloaded"
    assert handed == [(archive.external / name).stat().st_ino for name in sorted(archive.payloads)]
    assert events == (["fsync", "fsync", "flush", "claims", "claims flushed", "rename", "rename"] * 2
                      + ["fsync", "flush", "claims", "claims flushed", "rename"])


def test_matching_files_count_toward_the_group_even_during_repair(synthetic, monkeypatch):
    archive = synthetic(5, bundle=False)
    assert archive.offload(keep_internal=True)["outcome"] == "verified"
    names = sorted(archive.payloads)
    (archive.external / names[0]).unlink()
    monkeypatch.setattr(rof, "_GROUP_BYTES", 2 * len(archive.payloads[names[0]]))
    events = []
    monkeypatch.setattr(os, "fsync", lambda fd: events.append("fsync"))
    monkeypatch.setattr(rof, "HOOK", lambda step: events.append(step) if step in (
        "group-flushed", "ledger-before-append", "publish-entry") else None)
    assert archive.offload()["outcome"] == "offloaded"
    assert events == ["fsync", "fsync", "group-flushed", "ledger-before-append", "publish-entry",
                      "fsync", "fsync", "group-flushed", "fsync", "group-flushed"]
    _verify_payloads(archive, archive.external)


def test_oversized_file_alone_does_not_pull_in_its_neighbors(synthetic, monkeypatch):
    archive = synthetic(5, bundle=False)
    found = rof.plan(archive.root, NAME)
    names = sorted(found.stores)
    for name, size in zip(names, [0, 5, 0, 3, 1], strict=True):
        found.stores[name] = (size, found.stores[name][1])
    monkeypatch.setattr(rof, "_GROUP_BYTES", 4)
    assert list(rof._file_groups(found)) == [names[:1], names[1:2], names[2:]]


@pytest.mark.parametrize(("step", "occurrence", "claimed"), [
    ("group-flushed", 1, False), ("ledger-synced", 2, True),
])
def test_kill_before_and_after_payload_claims(synthetic, step, occurrence, claimed):
    archive = synthetic()
    _kill_offload_at(archive, step, occurrence)
    _verify_payloads(archive, archive.internal)
    assert not list((archive.external / "files").iterdir())
    assert len(list(archive.external.glob(".offload-file.*.tmp"))) == 3
    marker = (archive.external / rof.OWNER).read_bytes()
    for name in archive.payloads:
        if name.startswith("files/"):
            assert (name.encode() in marker) == claimed
    assert archive.offload()["outcome"] == "offloaded"
    _finish(archive, step)


def test_losing_every_write_after_each_drives_last_flush(synthetic, monkeypatch):
    """Model independent drive caches. Power loss discards the live trees and
    leaves only the last full-sync image of each drive, including its names."""
    archive = synthetic()
    monkeypatch.setattr(rof, "_GROUP_BYTES", len(next(iter(archive.payloads.values()))))
    internal, external = archive.internal, archive.external

    def image(root):
        return {p: p.read_bytes() for p in root.rglob("*") if p.is_file()}

    durable = {internal: image(archive.root), external: {}}
    verified = False
    seen = set()
    verify = rof._verify

    def read_back(folder, *args):
        nonlocal verified
        problems = verify(folder, *args)
        if folder == external and not problems:
            verified = True
        return problems

    def power_loss(step):
        seen.add(step)
        intact = all(durable[internal].get(internal / name) == data for name, data in archive.payloads.items())
        complete = all(durable[external].get(external / name) == data for name, data in archive.payloads.items())
        assert intact or (verified and complete), step
        if step in ("remove-file", "remove-bundle", "offloaded"):
            # Even if the internal deletion itself survives immediately.
            assert verified and complete
            assert json.loads(durable[external][external / rof.OWNER])["entries"].keys() >= archive.payloads.keys()
        if step == "ledger-appended":
            assert durable[external][external / rof.OWNER] != (external / rof.OWNER).read_bytes()

    def fullsync(fd):
        power_loss("before flush")
        inode = os.fstat(fd).st_ino
        for root, base in [(archive.root, internal), (archive.volume.mount, external)]:
            if any(p.stat().st_ino == inode for p in root.rglob("*")):
                durable[base] = image(root)
                break
        else:
            pytest.fail("flush outside the synthetic drives")
        power_loss("after flush")

    monkeypatch.setattr(os, "fsync", lambda fd: power_loss("fsync"))
    monkeypatch.setattr(rfs, "fullsync", fullsync)
    monkeypatch.setattr(rof, "_verify", read_back)
    monkeypatch.setattr(rof, "HOOK", power_loss)
    assert archive.offload()["outcome"] == "offloaded"
    assert {"fsync", "ledger-appended", "publish-entry", "remove-file", "remove-bundle", "offloaded"} <= seen


@pytest.mark.parametrize("error", [None, errno.ENOTSUP, errno.ENOTTY, errno.EINVAL, errno.EIO, errno.ENOSPC])
def test_fullsync_falls_back_only_when_unsupported(tmp_path, monkeypatch, error):
    calls = []

    def flush(fd, op):
        assert op == fcntl.F_FULLFSYNC
        raise OSError(error, "synthetic flush failure")

    with (tmp_path / "nonexistent-archive").open("wb") as stream:
        if error is None:
            monkeypatch.delattr(fcntl, "F_FULLFSYNC", raising=False)
        else:
            monkeypatch.setattr(fcntl, "F_FULLFSYNC", 51, raising=False)
        monkeypatch.setattr(fcntl, "fcntl", flush)
        monkeypatch.setattr(os, "fsync", calls.append)
        if error in (errno.EIO, errno.ENOSPC):
            with pytest.raises(OSError) as caught:
                rfs.fullsync(stream.fileno())
            assert caught.value.errno == error and not calls
        else:
            rfs.fullsync(stream.fileno())
            assert calls == [stream.fileno()]


@pytest.mark.parametrize("fallback", [False, True])
@pytest.mark.parametrize("interruptions", [1, 2])
def test_fullsync_retries_eintr_once(tmp_path, monkeypatch, fallback, interruptions):
    calls = []

    def interrupt(fd, *args):
        calls.append(fd)
        if len(calls) <= interruptions:
            raise OSError(errno.EINTR, "interrupted")

    if fallback:
        monkeypatch.delattr(fcntl, "F_FULLFSYNC", raising=False)
        monkeypatch.setattr(os, "fsync", interrupt)
    else:
        monkeypatch.setattr(fcntl, "F_FULLFSYNC", 51, raising=False)
        monkeypatch.setattr(fcntl, "fcntl", interrupt)
    with (tmp_path / "nonexistent-archive").open("wb") as stream:
        if interruptions == 1:
            rfs.fullsync(stream.fileno())
        else:
            with pytest.raises(InterruptedError):
                rfs.fullsync(stream.fileno())
        assert calls == [stream.fileno()] * 2


@pytest.mark.parametrize("error", [None, errno.ENOTSUP, errno.ENOTTY, errno.EINVAL, errno.EIO])
def test_macos_requires_target_folder_flush_even_on_dry_run(synthetic, monkeypatch, error):
    archive = synthetic()
    monkeypatch.setattr(rof.sys, "platform", "darwin")
    attempts = []

    def refuse(fd, op):
        assert op == fcntl.F_FULLFSYNC
        assert os.path.samestat(os.fstat(fd), archive.target.stat())
        attempts.append(op)
        raise OSError(error, "synthetic target failure")

    if error is None:
        monkeypatch.delattr(fcntl, "F_FULLFSYNC")
    monkeypatch.setattr(fcntl, "fcntl", refuse)
    monkeypatch.setattr(rof, "sweep_stale_locks", lambda *a, **kw: pytest.fail("lock sweep before refusal"))
    for dry in (True, False):
        report = archive.report(dry_run=dry)
        assert not report["results"]
        assert any("F_FULLFSYNC" in reason and str(archive.target) in reason for reason in report["refused"])
        assert not list(archive.target.iterdir())
        assert not (archive.internal / rof.STUB).exists()
        _verify_payloads(archive, archive.internal)
    assert len(attempts) == (0 if error is None else 2)


@pytest.mark.parametrize(("point", "step", "relative"), [
    ("group", "stage-entry", None),
    ("ledger", "ledger-appended", rof.OWNER),
    ("files", "copy-file", "files"),
    ("archive", "copy-bundle", "."),
    ("compaction", "ledger-temp", None),
    ("replacement", "ledger-replaced", "."),
])
def test_failed_full_flush_preserves_internal_files_and_resumes(synthetic, monkeypatch, point, step, relative):
    archive = synthetic()
    steps = []
    original = fcntl.fcntl

    def fail(fd, op, *args):
        if op == fcntl.F_FULLFSYNC and steps and steps[-1] == step:
            held = os.fstat(fd)
            if point == "group":
                match = stat.S_ISREG(held.st_mode)  # Skip the staged directory.
            elif point == "compaction":
                match = "copy-bundle" in steps  # Skip the initial snapshot.
            else:
                match = os.path.samestat(held, (archive.external / relative).stat())
                if point == "ledger":
                    match = match and "group-flushed" in steps  # Skip the directory claim.
            if match:
                steps.append("injected")  # Let the failure log flush normally.
                raise OSError(errno.EIO, f"synthetic {point} failure")
        return original(fd, op, *args)

    with monkeypatch.context() as patch:
        patch.setattr(fcntl, "fcntl", fail)
        patch.setattr(rof, "HOOK", steps.append)
        result = archive.offload()
    assert result["outcome"] == "failed" and f"synthetic {point} failure" in result["error"]
    assert _state(archive) == "copying" and "removing" not in steps
    if point in ("group", "ledger"):
        marker = (archive.external / rof.OWNER).read_bytes()
        assert b'"files"' in marker and b"files/" not in marker
        assert not list((archive.external / "files").iterdir())
    _verify_payloads(archive, archive.internal)
    assert archive.offload()["outcome"] == "offloaded"
    _finish(archive, point)


@pytest.mark.parametrize("error", [errno.EINVAL, errno.ENOTSUP, errno.ENOTTY])
def test_a_refused_group_flush_fails_the_archive_instead_of_falling_back(synthetic, monkeypatch, error):
    """The target folder took the probe, yet the drive refuses the flush of a file."""
    archive = synthetic()
    steps = []
    original = fcntl.fcntl

    def refuse(fd, op, *args):
        if op == fcntl.F_FULLFSYNC and steps and steps[-1] == "stage-entry" and stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError(error, "synthetic refused group flush")
        return original(fd, op, *args)

    with monkeypatch.context() as patch:
        patch.setattr(rof.sys, "platform", "darwin")
        patch.setattr(fcntl, "fcntl", refuse)
        patch.setattr(rof, "HOOK", steps.append)
        result = archive.offload()
    assert result["outcome"] == "failed" and "synthetic refused group flush" in result["error"]
    assert "group-flushed" not in steps and "removing" not in steps and _state(archive) == "copying"
    assert not list((archive.external / "files").iterdir())
    _verify_payloads(archive, archive.internal)
    assert archive.offload()["outcome"] == "offloaded"


@pytest.mark.parametrize("stop", ["removing", "remove-file"])
def test_a_job_revived_during_the_removal_stops_it(synthetic, monkeypatch, stop):
    archive = synthetic()
    fence, steps = archive.root / "retention" / NAME, []

    def revive(step):
        steps.append(step)
        if step == stop and steps.count(step) == 1:
            fence.mkdir(parents=True)

    with monkeypatch.context() as patch:
        patch.setattr(rof, "HOOK", revive)
        result = archive.offload()
    assert result["outcome"] == "failed" and str(fence) in result["error"]
    gone = [name for name in archive.payloads if not (archive.internal / name).exists()]
    assert len(gone) == steps.count("remove-file") == (stop == "remove-file")
    _verify_payloads(archive, archive.external)
    assert str(fence) in archive.offload()["reason"]
    fence.rmdir()
    assert archive.offload()["outcome"] == "offloaded"


def test_a_failed_log_line_does_not_hide_the_outcome(synthetic, monkeypatch):
    archive = synthetic()
    with monkeypatch.context() as patch:
        patch.setattr(rof, "_log", lambda *_: (_ for _ in ()).throw(OSError(errno.EIO, "synthetic log failure")))
        result = archive.offload()
    assert result["outcome"] == "offloaded" and "synthetic log failure" in result["log_error"]
    assert _state(archive) == "offloaded"


def test_a_failed_last_flush_does_not_hide_why_the_removal_stopped(synthetic, monkeypatch):
    archive = synthetic()
    fence, steps = archive.root / "retention" / NAME, []
    control = fcntl.fcntl

    def revive(step):
        steps.append(step)
        if step == "removing":
            fence.mkdir(parents=True)

    def fail(fd, op, *args):
        if op == fcntl.F_FULLFSYNC and "removing" in steps and os.path.samestat(os.fstat(fd), archive.internal.stat()):
            steps.append("injected")
            raise OSError(errno.EIO, "synthetic flush failure")
        return control(fd, op, *args)

    with monkeypatch.context() as patch:
        patch.setattr(fcntl, "fcntl", fail)
        patch.setattr(rof, "HOOK", revive)
        result = archive.offload()
    assert "injected" in steps and result["outcome"] == "failed" and str(fence) in result["error"]


def test_final_folder_flushes_follow_their_last_rename_before_compaction(synthetic, monkeypatch):
    archive = synthetic()
    events = []
    rename, control = rof._rename_exclusive, fcntl.fcntl

    def publish(src, temporary, dest, name, flags):
        result = rename(src, temporary, dest, name, flags)
        if result == 0:
            events.append(("rename", os.fstat(dest).st_ino))
        return result

    def flush(fd, op, *args):
        result = control(fd, op, *args)
        if op == fcntl.F_FULLFSYNC:
            events.append(("sync", os.fstat(fd).st_ino))
        return result

    monkeypatch.setattr(rof, "_rename_exclusive", publish)
    monkeypatch.setattr(fcntl, "fcntl", flush)
    monkeypatch.setattr(rof, "HOOK", lambda step: events.append((step, None)))
    assert archive.offload()["outcome"] == "offloaded"
    compact = events.index(("ledger-compact", None))
    for directory in (archive.external / "files", archive.external):
        inode = directory.stat().st_ino
        last = max(i for i, event in enumerate(events) if event == ("rename", inode))
        assert ("sync", inode) in events[last + 1:compact], directory


def test_second_run_hashes_every_external_payload_before_removing(synthetic, monkeypatch):
    archive = synthetic()
    assert archive.offload(keep_internal=True)["outcome"] == "verified"
    expected = {(archive.external / name).stat().st_ino: hashlib.sha256(data).hexdigest()
                for name, data in archive.payloads.items()}
    seen = {}
    before_removing = []
    read_hashes = rfs.read_hashes

    def track(fd, *args):
        result = read_hashes(fd, *args)
        inode = os.fstat(fd).st_ino
        if inode in expected:
            seen[inode] = result[0]
        return result

    def check(step):
        if step == "removing":
            before_removing.append(seen.copy())
            _verify_payloads(archive, archive.internal)

    monkeypatch.setattr(rfs, "read_hashes", track)
    monkeypatch.setattr(rof, "HOOK", check)
    assert archive.offload()["outcome"] == "offloaded"
    assert before_removing == [expected]
    _finish(archive, "after --keep-internal")


@pytest.mark.parametrize("whole_name", [False, True])
def test_revived_job_keeps_both_copies_until_settled(synthetic, monkeypatch, whole_name):
    archive = synthetic()
    numbered = NAME + ".2"
    archive.internal.rename(archive.internal.with_name(numbered))
    archive.name = numbered
    fence = archive.root / "retention" / (numbered if whole_name else NAME)

    def revive(step):
        if step == "verified":
            fence.mkdir(parents=True)

    with monkeypatch.context() as patch:
        patch.setattr(rof, "HOOK", revive)
        result = archive.offload()
    assert result["outcome"] == "skipped" and str(fence) in result["reason"]
    stub = rof.read_stub(archive.root, numbered)
    assert stub["state"] == "verified" and not stub["removing"]
    _verify_payloads(archive, archive.internal)
    _verify_payloads(archive, archive.external)
    fence.rmdir()
    assert archive.offload()["outcome"] == "offloaded"
    assert all(not (archive.internal / name).exists() for name in archive.payloads)


def _fail_flush_of(monkeypatch, path):
    control = fcntl.fcntl

    def fail(fd, op, *args):
        if op == fcntl.F_FULLFSYNC and path.exists() and os.path.samestat(os.fstat(fd), path.stat()):
            raise OSError(errno.EIO, "synthetic flush failure")
        return control(fd, op, *args)

    monkeypatch.setattr(fcntl, "fcntl", fail)


def test_visible_removing_stub_is_flushed_again_before_retrying_deletion(synthetic, monkeypatch):
    archive = synthetic()
    assert archive.offload(keep_internal=True)["outcome"] == "verified"
    with monkeypatch.context() as patch:
        _fail_flush_of(patch, archive.internal)
        for _ in range(2):
            result = archive.offload()
            assert result["outcome"] == "failed" and "synthetic flush failure" in result["error"]
            assert rof.read_stub(archive.root, NAME)["removing"]
            _verify_payloads(archive, archive.internal)
            _verify_payloads(archive, archive.external)
    assert archive.offload()["outcome"] == "offloaded"
    _finish(archive, "retry after removing stub flush")


@pytest.mark.parametrize("point", ["tail", "sweep", "parent"])
def test_recall_flush_failure_leaves_recalled_stub_for_retry(synthetic, monkeypatch, point):
    archive = synthetic()
    assert archive.offload(keep_internal=True)["outcome"] == "verified"
    if point == "tail":
        path = archive.external / rof.OWNER
        with path.open("ab") as marker:
            marker.write(b"torn")
    elif point == "sweep":
        path = archive.external
        (path / ".offload-file.123.456.tmp").touch()
    else:
        path = archive.external.parent
    with monkeypatch.context() as patch:
        _fail_flush_of(patch, path)
        result = archive.recall()
    assert result["outcome"] == "failed" and "synthetic flush failure" in result["error"]
    assert rof.read_stub(archive.root, NAME)["recalled"]
    _verify_payloads(archive, archive.internal)
    assert archive.recall()["outcome"] == "recalled"
    assert not archive.external.exists() and rof.read_stub(archive.root, NAME) is None


@pytest.mark.parametrize("point", ["registration", "archive", "progress"])
def test_retirement_retries_flushes_even_after_names_are_visible(synthetic, monkeypatch, tmp_path, point):
    root = tmp_path / "nonexistent-state"
    admin = root / "nonexistent-admin"
    work = root / "retention" / NAME
    work.mkdir(parents=True)
    journal = {"state": "committed", "archive": NAME}
    if point == "registration":
        admin.mkdir()
        journal.update(state="selected", admin=str(admin), common=str(root))
        path = admin / "locked"
    else:
        (work / "archive").mkdir()
        (work / "archive" / rarch.PROGRESS).write_bytes(b"synthetic progress")
        path = root / "archive" if point == "archive" else root / "archive" / NAME
    retirement = rarch.Retirement(rarch.Context(root, None), NAME, journal)
    advance = retirement.lock if point == "registration" else retirement.publish
    with monkeypatch.context() as patch:
        _fail_flush_of(patch, path)
        for _ in range(2):
            with pytest.raises(OSError, match="synthetic flush failure"):
                advance()
            assert path.exists() and retirement.state in ("locking", "committed")
    advance()
    assert retirement.state == ("locked" if point == "registration" else "published")


def test_max_files_skips_before_planning_and_limits_the_eligible_archives(synthetic, monkeypatch, capsys):
    large = synthetic(4, bundle=False)
    boundary, smaller, tiny = [synthetic(n, bundle=False, beside=large) for n in (3, 2, 1)]
    minimum = sum(map(len, smaller.payloads.values()))
    total = minimum + sum(map(len, boundary.payloads.values()))
    planned = []
    plan = rof.plan

    def track(root, name, **kwargs):
        planned.append(name)
        return plan(root, name, **kwargs)

    monkeypatch.setattr(rof, "plan", track)
    parser = argparse.ArgumentParser()
    retention_cli.add_verbs(parser.add_subparsers())
    args = parser.parse_args(["retention", "offload", "--to", str(large.target), "--dry-run",
                              "--cleared", str(large.cleared), "--only", large.only(boundary, smaller, tiny),
                              "--min-bytes", str(minimum), "--max-files", "3"])
    assert retention_cli._offload(large.root, args, as_json=True) == 0
    report = json.loads(capsys.readouterr().out)
    assert planned == [boundary.name, smaller.name]
    assert [item["archive"] for item in report["batch"]] == planned
    assert (report["batch_archives"], report["batch_files"], report["batch_bytes"]) == (2, 5, total)
    skips = {item["archive"]: item["reason"] for item in report["skipped"]}
    assert "--max-files 3" in skips[large.name] and "--min-bytes" in skips[tiny.name]
    assert retention_cli._offload(large.root, args, as_json=False) == 0
    assert f"2 archives, 5 files, {total} B" in capsys.readouterr().out
    assert not list(large.target.iterdir())
    assert not list(large.internal.parent.glob("*/offload.json"))
    limited = large.report(boundary, smaller, tiny, min_bytes=minimum, max_files=3, limit=1)
    assert limited["batch"] == report["batch"][:1] and limited["not_examined"] == 2
    assert [r["outcome"] for r in limited["results"]] == ["offloaded"]
    _verify_payloads(boundary, boundary.external)


@pytest.mark.parametrize("count", ["missing", None, False, True, -1, 1.0, "1", [], {}])
def test_max_files_requires_a_valid_summary_count_only_when_requested(synthetic, count):
    archive = synthetic(1)
    path = archive.internal / "summary.json"
    summary = json.loads(path.read_bytes())
    if count == "missing":
        del summary["stored_files"]
    else:
        summary["stored_files"] = count
    path.write_text(json.dumps(summary))
    report = archive.report(dry_run=True, max_files=1)
    assert not report["batch"]
    reason = report["skipped"][0]["reason"]
    assert "stored_files" in reason and "--max-files" in reason
    assert archive.report(dry_run=True)["batch_files"] == 1


def test_zero_max_files_includes_a_bundle_without_stored_files(synthetic):
    archive = synthetic(0)
    report = archive.report(dry_run=True, max_files=0)
    assert (report["batch_archives"], report["batch_files"], report["batch_bytes"]) == (1, 0, len(PAYLOAD))


def test_max_files_rechecks_an_understated_summary_under_lock(synthetic, monkeypatch):
    archive = synthetic(3)
    path = archive.internal / "summary.json"
    summary = json.loads(path.read_bytes())
    path.write_text(json.dumps({**summary, "stored_files": 1}))
    planned = []
    plan = rof.plan

    def track(root, name, **kwargs):
        planned.append((archive.internal.parent / f".lock.{name}").exists())
        return plan(root, name, **kwargs)

    monkeypatch.setattr(rof, "plan", track)
    result = archive.offload(max_files=2)
    assert planned == [False, True]
    assert result["outcome"] == "skipped"
    assert "3 files" in result["reason"] and "--max-files 2" in result["reason"]
    assert not archive.external.exists() and not (archive.internal / rof.STUB).exists()
    _verify_payloads(archive, archive.internal)


def test_volume_uses_the_same_allocation_unit_as_its_free_space(tmp_path, monkeypatch):
    fs = rvol._Statfs()
    fs.f_mntonname = os.fsencode(tmp_path)
    fs.f_flags = rvol.MNT_LOCAL
    fs.f_fstypename = b"apfs"
    fs.f_bavail, fs.f_bsize, fs.f_iosize = 11, 16384, 65536
    monkeypatch.setattr(rvol, "_uuid_and_name", lambda mount: ("nonexistent-uuid", "nonexistent-drive"))
    volume = rvol._volume(fs, encryption=False)
    assert (volume.block_size, volume.free) == (16384, 11 * 16384)


def test_space_check_uses_only_selected_manifests_plus_headroom(synthetic, monkeypatch):
    archive = synthetic(1)
    other = synthetic(2, beside=archive)
    size = sum(map(len, archive.payloads.values()))
    allocated = 4 * archive.volume.block_size  # One file and the bundle, each with its record.
    need = allocated + allocated // 10
    volume_of = rvol.volume_of

    for free in (need - 1, need):
        def volume(path):
            return replace(archive.volume, free=free) if path == archive.target else volume_of(path)

        monkeypatch.setattr(rvol, "volume_of", volume)
        report = archive.report(other, dry_run=True, max_files=1)
        assert report["batch_bytes"] == size
        assert bool(report["refused"]) == (free < need)


@pytest.mark.parametrize(("size", "count", "blocks"), [(1, 257, 2), (0, 1, 2), (8192, 1, 2), (8193, 1, 3)])
def test_space_counts_each_target_allocation_and_record(synthetic, monkeypatch, size, count, blocks):
    archive = synthetic(count, bundle=False, payload=b"x" * size)
    allocated = count * blocks * 8192
    need = allocated + allocated // 10
    volume_of = rvol.volume_of

    def volume(path):
        return replace(archive.volume, free=free) if path == archive.target else volume_of(path)

    monkeypatch.setattr(rvol, "volume_of", volume)
    free = need - 1
    report = archive.report()
    assert report["batch_bytes"] == size * count
    assert any(str(need) in reason and "plus 10%" in reason for reason in report["refused"])
    assert not report["results"] and not list(archive.target.iterdir())
    assert not (archive.internal / rof.STUB).exists()
    free = need
    assert not archive.report(dry_run=True)["refused"]


def test_negative_max_files_is_invalid(synthetic, capsys):
    archive = synthetic()
    args = argparse.Namespace(to=archive.target, only=archive.only(), dry_run=True, limit=None, max_files=-1)
    assert retention_cli._offload(archive.root, args, as_json=False) == 2
    assert "--max-files" in capsys.readouterr().err


def test_unlimited_batch_keeps_one_live_plan(synthetic, monkeypatch):
    archive = synthetic(1, bundle=False)
    others = [synthetic(1, bundle=False, beside=archive) for _ in range(39)]
    plan = rof.plan
    live = weakref.WeakValueDictionary()
    calls = peak = 0

    def track(root, name, **kwargs):
        nonlocal calls, peak
        calls += 1
        found = plan(root, name, **kwargs)
        live[calls] = found
        peak = max(peak, len(live))
        return found

    monkeypatch.setattr(rof, "plan", track)
    monkeypatch.setattr(rfs, "fullsync", lambda fd: None)
    report = archive.report(*others)
    assert report["batch_archives"] == len(report["results"]) == 40
    assert all(r["outcome"] == "offloaded" for r in report["results"])
    assert calls == 80 and peak == 1


def test_replanning_refuses_a_new_manifest_even_with_updated_summary(synthetic, monkeypatch):
    archive = synthetic()
    plan = rof.plan

    def change_after_first_plan(root, name, **kwargs):
        original = plan(root, name, **kwargs)
        manifest = archive.internal / "manifest.json"
        raw = manifest.read_bytes() + b"\n"
        manifest.write_bytes(raw)
        path = archive.internal / "summary.json"
        summary = json.loads(path.read_bytes())
        path.write_text(json.dumps({**summary, "manifest_sha256": hashlib.sha256(raw).hexdigest()}))
        monkeypatch.setattr(rof, "plan", plan)
        return original

    monkeypatch.setattr(rof, "plan", change_after_first_plan)
    result = archive.offload()
    assert result["outcome"] == "failed" and "manifest.json changed after planning" in result["error"]
    assert not archive.external.exists() and not (archive.internal / rof.STUB).exists()
    _verify_payloads(archive, archive.internal)
