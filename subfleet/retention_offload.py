"""`subfleet retention offload | recall`: settled archives on another volume (C-8.8, D-ARCHIVE-OFFLOAD1).

A published retention archive (`<state>/archive/<name>/`, `retention_archive`)
holds a job's stored files under ``files/`` and the bundle of its private
commits. Both are bulky; the manifest, summary and rows are small. Offload
moves the bulky part to another volume and leaves the small part, plus a stub
(``offload.json``), on the internal disk, so the archive's name stays taken
and its records stay here. Recall brings the bulky part back.

Offload, for one archive, under an exclusive lock (``<state>/archive/.lock.<name>``):

1. recheck the batch's manifest, job rows, bundle and clearance under lock. The stub is
   written as ``copying`` (screen result and policy digest, format, target volume UUID and name,
   the path under the volume, the manifest's SHA-256, file count and bytes,
   the bundle's SHA-256 read before any byte is copied, the original modes,
   time, Subfleet version);
2. ``files/`` and the bundle are copied to ``DIR/subfleet-archive/<source>/<name>/``.
   The synced ownership marker binds the directory, source, archive, manifest
   and volume UUID. Before staging, check each bounded buffer against the
   screened size and digest. Write only those bytes under an exclusive
   temporary name, rechecking clearance before each write. Set final modes
   and timestamps, then fsync each payload, including matches
   on resume. Group at most 128 files and 64 MiB together (one larger file
   alone, the bundle separately). On macOS we rely on F_FULLFSYNC on the
   last file flushing the drive's entire write cache, including other files'
   bytes already handed to it by fsync. Only after this flush and a sync of
   any unlink of a damaged owned entry, append and full-sync the group's
   checksummed claims (inode and birth time) in the marker. Only then rename
   the staged entries into place without replacement.
   Full-sync the final directories, then compact the journal through a
   full-synced snapshot, atomic replacement, and another directory sync;
3. the copy is read back: each stored file's SHA-256 against the manifest,
   the bundle's against the stub and its heads against the manifest;
   a mismatch stops the archive with the internal copy untouched. Reads can
   hit cached pages or the drive cache. Durability depends on the fsyncs,
   the group's F_FULLFSYNC and the drive honouring the flush;
4. the stub reads ``verified``; unless ``--keep-internal`` or the job has
   become unsettled since the copy began, it is marked
   ``removing``, and only internal entries whose size and SHA-256 still match
   are removed. If the job revives during removal, offload stops within one
   file. No data is lost because offload has already verified the external
   copy. Once removal finishes, the stub reads ``offloaded``.
5. Offload makes a best-effort attempt to write one line per archive to
   ``<state>/archive/.offload.jsonl``. If the write fails, the result includes
   ``log_error`` and the outcome and exit code stay the same.

Each step is safe to run again after a crash between steps: ``copying``
keeps each owned external entry that matches the recorded SHA-256 and
replaces only owned ones that do not, ``verified`` reads the external copy
back again before it removes anything, and a half-removed internal copy
continues once the external copy verifies again. The original one-object
ledger is also the journal's first line. A rerun sweeps reserved temporaries
and can discard a final record missing its terminator after checking all
published entries; a read-only open refuses such a tail. Each final name
that survived an interruption already has a durable claim. `contents` is the
one resolver that says where
an archive's ``files/`` and bundle are: the internal folder, or the external
folder once removal may have begun (on the mounted volume with the recorded
UUID; its ledger is matched by inode and birth time, not the device number a
remount changes).

Nothing here touches an archive whose job still has ``<state>/retention/<job>/``
(the name minus any ``.N`` suffix), and nothing writes outside
``<state>/archive/<name>/``, the lock and log files in ``<state>/archive/``, and
``DIR/subfleet-archive/<source>/<name>/``, except that offload creates
``DIR/subfleet-archive/`` and its ``<source>/`` when missing, sets both to 0700
and flushes them and ``DIR``. All of it runs offline, without the daemon.
"""
from __future__ import annotations

import ctypes
import errno
import fcntl
import hashlib
import io
import json
import os
import re
import stat
import sys
import time
from collections.abc import Callable, Iterator
from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import __version__, refusals
from . import retention_archive as rarch
from . import retention_fs as rfs
from . import retention_git as rgit
from . import retention_screen as screen
from . import retention_volume as rvol

FORMAT = 1
STUB = "offload.json"
LOG = ".offload.jsonl"
FOLDER = "subfleet-archive"
STATES = ("copying", "verified", "offloaded")
#: The target must have the estimated allocation plus this share free.
HEADROOM = 0.10
STORED_MODE = 0o600
OWNER = ".owner.json"
_OWNER_TEMP = re.compile(r"^\.owner\.[0-9]+\.[0-9]+\.tmp$")
_ENTRY_TEMP = re.compile(r"^\.offload-(file|dir)\.[0-9]+\.[0-9]+\.tmp$")
_CLAIM_BATCH = 128
_GROUP_BYTES = 64 << 20
_RECALL = ".recall."
_STUB_TEMP = re.compile(r"^\.offload\.json\.[0-9]+\.tmp$")
_SUFFIX = re.compile(r"^(.+)\.([0-9]+)$")
_MANIFEST_MISMATCH = "manifest.json is not the one summary.json recorded"
_F_NOCACHE = getattr(fcntl, "F_NOCACHE", 48)

#: Crash injection: tests set a function that raises at a named step.
HOOK: Callable[[str], None] | None = None


def _step(name: str) -> None:
    if HOOK is not None:
        HOOK(name)


class Busy(rarch.RestoreError):
    """Another offload, recall or restore holds the archive."""


class VolumeMissing(rarch.RestoreError):
    """The volume an offloaded archive's files are on is not mounted."""


class Failed(rarch.RestoreError):
    """One archive could not be moved; what is already in place stays."""


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


# --- names, the retention-folder rule, the stub, the lock -------------------------------------

def valid_name(name: str) -> bool:
    return (isinstance(name, str) and bool(name) and "/" not in name and "\0" not in name
            and not name.startswith(".") and name not in (".", ".."))


def job_of(name: str) -> str:
    """The job an archive belongs to: its name minus any ``.N`` suffix (`_archive_name`)."""
    match = _SUFFIX.match(name)
    return match.group(1) if match else name


def retention_folder(root: Path, name: str) -> Path | None:
    """The job's retention folder, if it has one: the archive is not settled.

    The rule of the in-place compression tool (2026-11-06): the name minus any
    ``.N`` suffix; the whole name as well, for a job id that ends in ``.N``."""
    for job in dict.fromkeys((job_of(name), name)):
        folder = root / "retention" / job
        if os.path.lexists(folder):
            return folder
    return None


def stub_path(root: Path, name: str) -> Path:
    return root / "archive" / name / STUB


def _archive_fd(root: Path, name: str | None = None) -> int:
    """Pin the archive directory without following any link below the state root."""
    if name is not None and not valid_name(name):
        raise ValueError(f"invalid archive name {name!r}")
    return _open_below(root.resolve(), "archive" + (f"/{name}" if name is not None else ""))


def _read_at(folder_fd: int, name: str, limit: int) -> bytes:
    fd = os.open(name, rfs.O_FILE, dir_fd=folder_fd)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError(f"{name} is not a regular file")
        chunks, total = [], 0
        while chunk := os.read(fd, rfs.CHUNK):
            total += len(chunk)
            if total > limit:
                raise ValueError(f"{name} is too large")
            chunks.append(chunk)
        return b"".join(chunks)
    finally:
        os.close(fd)


def read_stub(root: Path, name: str) -> dict[str, Any] | None:
    """The archive's offload stub, None without one; ValueError if it is not ours."""
    try:
        folder_fd = _archive_fd(root, name)
        try:
            data = json.loads(_read_at(folder_fd, STUB, 64 << 20))
        finally:
            os.close(folder_fd)
    except FileNotFoundError:
        return None
    if not isinstance(data, dict) or data.get("format") != FORMAT or data.get("state") not in STATES \
            or data.get("archive") != name or not isinstance(data.get("volume"), dict) \
            or not _valid_relative(data.get("path")):
        raise ValueError(f"{STUB} of {name} is not one this version reads")
    return data


def _save(root: Path, name: str, stub: dict[str, Any], **changes: Any) -> None:
    """Replace the stub atomically: temporary file, full sync, rename, sync the folder."""
    stub.update(changes, updated_at=_now())
    folder_fd = _archive_fd(root, name)
    temporary = f".{STUB}.{os.getpid()}.tmp"
    try:
        try:
            os.unlink(temporary, dir_fd=folder_fd)
        except FileNotFoundError:
            pass
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                     0o600, dir_fd=folder_fd)
        try:
            view = memoryview(json.dumps(stub, sort_keys=True, indent=1).encode() + b"\n")
            while view:
                view = view[os.write(fd, view):]
            rfs.fullsync(fd)
        finally:
            os.close(fd)
        os.rename(temporary, STUB, src_dir_fd=folder_fd, dst_dir_fd=folder_fd)
        rfs.fullsync(folder_fd)
    finally:
        os.close(folder_fd)


def external_authoritative(stub: dict[str, Any]) -> bool:
    """Whether the external copy is the one to read: once removal may have
    begun, until a recall has put every file back (``recalled``)."""
    if stub.get("recalled"):
        return False
    return stub["state"] == "offloaded" or (stub["state"] == "verified" and bool(stub.get("removing")))


class ArchiveLock:
    """An exclusive, non-blocking lock on one archive: `<state>/archive/.lock.<name>`.

    The file is removed while it is still held, and a lock taken on a file
    that was removed meanwhile is taken again, so two holders never hold
    different files of one name."""

    def __init__(self, root: Path, name: str):
        if not valid_name(name):
            raise ValueError(f"invalid archive name {name!r}")
        self.path = root / "archive" / f".lock.{name}"
        self.name = name
        self.fd: int | None = None
        self.parent_fd: int | None = None

    def __enter__(self) -> ArchiveLock:
        self.parent_fd = _archive_fd(self.path.parent.parent)
        try:
            return self._acquire()
        except BaseException:
            os.close(self.parent_fd)
            self.parent_fd = None
            raise

    def _acquire(self) -> ArchiveLock:
        for _ in range(16):
            fd = os.open(self.path.name, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC,
                         0o600, dir_fd=self.parent_fd)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                os.close(fd)
                raise Busy(f"archive {self.name} is busy: an offload, recall or restore holds it") from None
            try:
                named = os.stat(self.path.name, dir_fd=self.parent_fd, follow_symlinks=False)
            except FileNotFoundError:
                os.close(fd)
                continue
            held = os.fstat(fd)
            if (named.st_dev, named.st_ino) == (held.st_dev, held.st_ino):
                self.fd = fd
                return self
            os.close(fd)
        raise Busy(f"archive {self.name}: its lock file kept changing")

    def __exit__(self, *exc: Any) -> None:
        assert self.fd is not None
        try:
            os.unlink(self.path.name, dir_fd=self.parent_fd)
        except FileNotFoundError:
            pass
        finally:
            os.close(self.fd)
            self.fd = None
            assert self.parent_fd is not None
            os.close(self.parent_fd)
            self.parent_fd = None


# --- what an archive holds --------------------------------------------------------------------

@dataclass
class Plan:
    name: str
    base: Path
    job_id: str
    manifest_sha256: str
    #: store name -> (size, sha256), each stored file once.
    stores: dict[str, tuple[int, str]]
    bundle: str | None
    bundle_heads: dict[str, str]
    bundle_bytes: int
    manifest: dict[str, Any]
    summary: dict[str, Any]

    @property
    def files_bytes(self) -> int:
        return sum(size for size, _ in self.stores.values())

    @property
    def total(self) -> int:
        return self.files_bytes + self.bundle_bytes


def _valid_relative(path: Any) -> bool:
    if not isinstance(path, str) or not path or path.startswith("/") or "\0" in path:
        return False
    return all(part not in ("", ".", "..") for part in path.split("/"))


def _read_metadata(root: Path, name: str, filename: str, limit: int) -> dict[str, Any]:
    folder_fd = _archive_fd(root, name)
    try:
        try:
            data = screen.decode(_read_at(folder_fd, filename, limit))
        except screen.Hold:
            raise ValueError(f"invalid {filename}") from None
    finally:
        os.close(folder_fd)
    if not isinstance(data, dict):
        raise ValueError(f"{filename} is not an object")
    return data


def read_summary(root: Path, name: str) -> dict[str, Any]:
    return _read_metadata(root, name, "summary.json", 1 << 20)


def _archive_candidates(root: Path, job_id: str) -> list[str]:
    """Only needed when no prune event identifies the published directory."""
    fd = _archive_fd(root)
    try:
        with os.scandir(fd) as entries:
            return sorted(entry.name for entry in entries
                          if refusals.archive_name(job_id, entry.name) and entry.is_dir(follow_symlinks=False))
    finally:
        os.close(fd)


def retired_job(root: Path, job_id: str, event: dict | None = None) -> dict[str, Any] | None:
    """Use the last prune's basename, even if the state root has since moved."""
    archive = event.get("archive") if event else None
    retired_at = event.get("ts") if event and archive else None
    try:
        if archive:
            if not isinstance(archive, str):
                return None
            name = os.path.basename(archive)
            if not refusals.archive_name(job_id, name):
                return None
        else:
            names = _archive_candidates(root, job_id)
            if not names:
                return None
            if len(names) > 1:
                if all(read_summary(root, n).get("job_id") == job_id for n in names):
                    return {"job_id": job_id, "archives": names}
                return None
            name, = names
        summary = read_summary(root, name)
    except (OSError, ValueError, RecursionError):
        return None
    if summary.get("job_id") != job_id:
        return None
    job = summary
    if "state" not in summary:
        # Older summaries have only the archive time. Keep the restore hint
        # even if the original row is missing or too large for a quick lookup.
        try:
            saved = _read_metadata(root, name, "rows.json", 4 << 20)
            if saved["job_id"] == job_id:
                row, = saved["rows"]["jobs"]
                if row["job_id"] == job_id:
                    job = row
        except (OSError, ValueError, RecursionError, KeyError, TypeError):
            pass
    state, rc = job.get("state"), job.get("rc")
    if not refusals.retirement_outcome(state, rc):
        state = rc = None
    details = {"job_id": job_id, "state": state, "rc": rc}
    if name != job_id:
        details["archive"] = name
    if refusals.retirement_stamp(retired_at):
        details["retired_at"] = retired_at
    else:
        details["archived_at"] = summary.get("created_at")
    return details


def plan(root: Path, name: str, *, for_offload: bool = False) -> Plan:
    """What the archive's manifest says it stores; ValueError if it won't parse."""
    base = root.resolve() / "archive" / name
    summary = read_summary(root, name)
    folder_fd = _archive_fd(root, name)
    try:
        raw = _read_at(folder_fd, "manifest.json", screen.MANIFEST_LIMIT if for_offload else 4 << 30)
    finally:
        os.close(folder_fd)
    digest = hashlib.sha256(raw).hexdigest()
    if summary.get("manifest_sha256") and summary["manifest_sha256"] != digest:
        raise ValueError(_MANIFEST_MISMATCH)
    try:
        manifest = screen.decode(raw) if for_offload else json.loads(raw)
        stores: dict[str, tuple[int, str]] = {}
        for _, entry in rarch.iter_entries(manifest):
            store = entry.get("store")
            if not store:
                continue
            if not valid_name(store) or store.startswith(_RECALL):
                raise ValueError(f"stored file name {store!r}")
            record = (int(entry["size"]), str(entry["sha256"]))
            if stores.setdefault(store, record) != record:
                raise ValueError(f"stored file {store} is recorded twice, differently")
        git = manifest.get("git") or {}
        bundle = git.get("bundle") or None
        if bundle is not None and (not valid_name(bundle) or bundle == STUB):
            raise ValueError(f"bundle name {bundle!r}")
        heads = dict(git.get("bundle_heads") or {}) if bundle else {}
        return Plan(name=name, base=base, job_id=str(manifest.get("job_id") or job_of(name)),
                    manifest_sha256=digest, stores=stores, bundle=bundle, bundle_heads=heads,
                    bundle_bytes=int(git.get("bundle_bytes") or 0) if bundle else 0,
                    manifest=manifest, summary=summary)
    except (KeyError, TypeError, AttributeError) as exc:
        raise ValueError(f"manifest.json: {exc!r}") from exc


# --- reading, copying, checking ---------------------------------------------------------------

def _nocache(fd: int) -> None:
    """Discourage caching. F_NOCACHE neither evicts existing pages nor bypasses the drive cache."""
    try:
        fcntl.fcntl(fd, _F_NOCACHE, 1)
    except OSError:
        pass


def _digest_at(dir_fd: int, name: str, size: int) -> str | None:
    """The SHA-256 of a regular file of `size` bytes at `name`; None otherwise."""
    try:
        fd = os.open(name, rfs.O_FILE, dir_fd=dir_fd)
    except OSError:
        return None
    try:
        _nocache(fd)
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size != size:
            return None
        digest, _ = rfs.read_hashes(fd, size, None)
        return digest
    except (OSError, rfs.TreeError):
        return None
    finally:
        os.close(fd)


def _lstat_at(dir_fd: int, name: str) -> os.stat_result | None:
    try:
        return os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
    except FileNotFoundError:
        return None


def _sync_matching(folder_fd: int, name: str, mode: int) -> None:
    """Give a retained regular file its promised mode and flush its contents."""
    fd = os.open(name, rfs.O_FILE, dir_fd=folder_fd)
    try:
        held = os.fstat(fd)
        if not stat.S_ISREG(held.st_mode):
            raise Failed(f"{name} is not a regular file")
        os.fchmod(fd, mode)
        rfs.fullsync(fd)
        named = _lstat_at(folder_fd, name)
        if named is None or (held.st_dev, held.st_ino) != (named.st_dev, named.st_ino):
            raise Failed(f"{name} changed while it was flushed")
    finally:
        os.close(fd)


def _remove_at(dir_fd: int, name: str) -> None:
    """Remove a wrong entry of our own external folder (a partial copy, a stray link)."""
    st = _lstat_at(dir_fd, name)
    if st is None:
        return
    if stat.S_ISDIR(st.st_mode):
        child = rfs.open_dir(name, dir_fd=dir_fd, expect=st)
        try:
            rfs._remove_children(child)
        finally:
            os.close(child)
        os.rmdir(name, dir_fd=dir_fd)
    else:
        os.unlink(name, dir_fd=dir_fd)


def _identity(st: os.stat_result) -> list[int]:
    """An entry's identity on its volume: inode and birth time. Not `st_dev`:
    macOS gives a disk a new one when its disk number changes at a remount.
    Which volume is the one with the recorded UUID (`_external`)."""
    return [st.st_ino, getattr(st, "st_birthtime_ns", int(getattr(st, "st_birthtime", 0) * 10 ** 9))]


@dataclass
class Owner:
    """The external directory's identity and the inodes this offload created."""

    fd: int
    data: dict[str, Any]
    marker: list[int]
    journal: bool = False
    needs_newline: bool = False
    torn: int | None = None

    def check(self, relative: str, st: os.stat_result) -> None:
        if self.data["entries"].get(relative) != _identity(st):
            raise Failed(f"{relative}: refusing an external entry this offload did not create")

    def _check_marker(self) -> None:
        marker = _lstat_at(self.fd, OWNER)
        if marker is None or _identity(marker) != self.marker:
            raise Failed("the external ownership marker changed")

    def _open_marker(self, flags: int) -> int:
        fd = os.open(OWNER, flags | rfs.O_FILE, dir_fd=self.fd)
        try:
            opened = os.fstat(fd)
            if not stat.S_ISREG(opened.st_mode) or _identity(opened) != self.marker:
                raise Failed("the external ownership marker changed")
        except BaseException:
            os.close(fd)
            raise
        return fd

    def _append(self, claims: list[tuple[str, list[int]]]) -> None:
        payload = json.dumps(claims, separators=(",", ":")).encode()
        line = hashlib.sha256(payload).hexdigest().encode() + b" " + payload + b"\n"
        if self.needs_newline:
            line = b"\n" + line
        fd = self._open_marker(os.O_WRONLY | os.O_APPEND)
        try:
            start = os.fstat(fd).st_size
            _step("ledger-before-append")
            _write_all(fd, line)
            _step("ledger-appended")
            try:
                rfs.fullsync(fd)
            except OSError:
                # No name in this batch has been published. Undo just this
                # append while holding the lock, preserving all earlier claims.
                if os.fstat(fd).st_size == start + len(line):
                    os.ftruncate(fd, start)
                raise
            self._check_marker()
            _step("ledger-synced")
        finally:
            os.close(fd)
        self.data["entries"].update(claims)
        self.journal = True
        self.needs_newline = False

    def compact(self) -> None:
        if self.journal:
            self._check_marker()
            self.marker = _write_owner(self.fd, self.data, previous=self.marker)
            self.journal = False
            _step("ledger-compacted")

    def recover_tail(self) -> None:
        if self.torn is not None:
            fd = self._open_marker(os.O_WRONLY)
            try:
                os.ftruncate(fd, self.torn)
                rfs.fullsync(fd)
            finally:
                os.close(fd)
            self.torn = None

    def preflight(self, planned: Plan) -> None:
        """Refuse unclaimed or replaced entries before using this copy."""
        entries = set(self.data["entries"])
        entries.update(f"files/{store}" for store in planned.stores)
        if planned.bundle:
            entries.add(planned.bundle)
        files = _lstat_at(self.fd, "files")
        files_fd = None
        if files is not None:
            self.check("files", files)
            files_fd = rfs.open_dir("files", dir_fd=self.fd, expect=files)
        try:
            for relative in entries:
                if relative == "files":
                    continue
                if relative.startswith("files/"):
                    parent, leaf = files_fd, relative[len("files/"):]
                else:
                    parent, leaf = self.fd, relative
                if parent is not None:
                    found = _lstat_at(parent, leaf)
                    if found is not None:
                        self.check(relative, found)
        finally:
            if files_fd is not None:
                os.close(files_fd)


def _unlink_quietly(folder_fd: int, name: str) -> None:
    try:
        os.unlink(name, dir_fd=folder_fd)
    except FileNotFoundError:
        pass


def _write_all(fd: int, data: bytes, *, policy: screen.Policy | None = None) -> None:
    pending = memoryview(data)
    while True:
        if policy is not None:
            policy.confirm()
        if not pending:
            return
        written = os.write(fd, pending)
        if written == 0:
            raise OSError(errno.EIO, "writing the offload file made no progress")
        if written == len(pending):
            return
        pending = pending[written:]


def _owner_temp(kind: str) -> str:
    return f".{kind}.{os.getpid()}.{time.time_ns()}.tmp"


def _write_owner(folder_fd: int, data: dict[str, Any], *, previous: list[int] | None = None) -> list[int]:
    """Publish a synced snapshot through an exclusive link or atomic replace."""
    temporary = _owner_temp("owner")
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                 0o600, dir_fd=folder_fd)
    identity = None
    try:
        try:
            identity = _identity(os.fstat(fd))
            _step("ledger-temp")
            _write_all(fd, json.dumps(data, separators=(",", ":")).encode() + b"\n")
            os.fchmod(fd, 0o600)
            rfs.fullsync(fd)
        finally:
            os.close(fd)
        _step("ledger-first" if previous is None else "ledger-compact")
        staged = _lstat_at(folder_fd, temporary)
        if staged is None or _identity(staged) != identity:
            raise Failed("the staged ownership marker changed")
        if previous is not None:
            marker = _lstat_at(folder_fd, OWNER)
            if marker is None or _identity(marker) != previous:
                raise Failed("the external ownership marker changed")
            os.replace(temporary, OWNER, src_dir_fd=folder_fd, dst_dir_fd=folder_fd)
            _step("ledger-replaced")
        else:
            os.link(temporary, OWNER, src_dir_fd=folder_fd, dst_dir_fd=folder_fd, follow_symlinks=False)
            _step("ledger-linked")
            os.unlink(temporary, dir_fd=folder_fd)
    except Exception:
        staged = _lstat_at(folder_fd, temporary)
        if identity is not None and staged is not None and _identity(staged) == identity:
            _unlink_quietly(folder_fd, temporary)
        raise
    rfs.fullsync(folder_fd)
    return identity


def _sweep_owner_temps(folder_fd: int, *, entries: bool = False) -> None:
    """Sweep reserved ledger and staging names while holding the archive lock."""
    swept = False
    for name in os.listdir(folder_fd):
        staged = _ENTRY_TEMP.fullmatch(name) if entries else None
        if not staged and not _OWNER_TEMP.fullmatch(name):
            continue
        found = _lstat_at(folder_fd, name)
        if found is None:
            continue
        if staged and staged[1] == "dir":
            if not stat.S_ISDIR(found.st_mode):
                continue
            try:
                os.rmdir(name, dir_fd=folder_fd)
            except OSError as exc:
                if exc.errno in (errno.ENOTEMPTY, errno.EEXIST, errno.ENOENT):
                    continue
                raise
        elif stat.S_ISREG(found.st_mode):
            _unlink_quietly(folder_fd, name)
        else:
            continue
        swept = True
    if swept:
        rfs.fullsync(folder_fd)


def _valid_claim(relative: Any, identity: Any) -> bool:
    return (_valid_relative(relative) and relative.count("/") <= 1
            and ("/" not in relative or relative.startswith("files/"))
            and isinstance(identity, list) and len(identity) == 2
            and all(type(value) is int for value in identity))


def _read_owner(fd: int, folder_fd: int, expected: dict[str, Any], archive: str) -> Owner:
    """Read the original snapshot followed by complete, checksummed batches."""
    def damaged(detail: str) -> Failed:
        return Failed(f"the external ownership marker {OWNER} of {archive} is damaged "
                      f"({detail}); left as it is")

    opened = os.fstat(fd)
    if not stat.S_ISREG(opened.st_mode) or opened.st_size > 128 << 20:
        raise damaged("not a regular metadata file of a supported size")
    with os.fdopen(fd, "rb", closefd=False) as stream:
        first = stream.readline()
        try:
            data = json.loads(first)
        except (ValueError, RecursionError):
            raise damaged("invalid snapshot") from None
        if not isinstance(data, dict) or any(data.get(key) != value for key, value in expected.items()) \
                or not isinstance(data.get("entries"), dict):
            raise Failed("the external folder belongs to another archive or source")
        entries = data["entries"]
        if not all(_valid_claim(relative, identity) for relative, identity in entries.items()):
            raise damaged("malformed ownership ledger")
        owner = Owner(folder_fd, data, _identity(opened), needs_newline=not first.endswith(b"\n"))
        offset = len(first)
        for line in stream:
            if not line.endswith(b"\n"):
                owner.torn = offset
                break
            checksum, _, payload = line[:-1].partition(b" ")
            if hashlib.sha256(payload).hexdigest().encode() != checksum:
                raise damaged(f"invalid journal checksum at byte {offset}")
            try:
                claims = json.loads(payload)
            except (ValueError, RecursionError):
                raise damaged("invalid journal batch") from None
            if not isinstance(claims, list) or not 1 <= len(claims) <= _CLAIM_BATCH or not all(
                isinstance(claim, list) and len(claim) == 2 and _valid_claim(*claim) for claim in claims
            ):
                raise damaged(f"malformed journal batch at byte {offset}")
            entries.update(claims)
            owner.journal = True
            offset += len(line)
        return owner


def _ownership(folder_fd: int, stub: dict[str, Any], planned: Plan, *,
               create: bool, drop: bool = False) -> Owner:
    parts = stub["path"].split("/")
    source = parts[-2] if len(parts) >= 3 else ""
    if re.fullmatch(r"[0-9a-f]{64}", source) is None:
        raise Failed("the external path has no source identity; refusing an unowned target")
    expected = {"format": FORMAT, "source": source, "archive": stub["archive"],
                "manifest_sha256": stub["manifest_sha256"],
                "volume": str(stub["volume"].get("uuid") or "").upper(),
                "directory": _identity(os.fstat(folder_fd))}
    st = _lstat_at(folder_fd, OWNER)
    if st is None:
        # Only ledger temporaries (a crash in the first ledger write): unclaimed.
        if not create or any(not _OWNER_TEMP.fullmatch(n) for n in os.listdir(folder_fd)):
            raise Failed("the external folder is not owned by this archive; left as it is")
        _sweep_owner_temps(folder_fd)
        if os.listdir(folder_fd):
            raise Failed("the external folder is not owned by this archive; left as it is")
        data = {**expected, "entries": {}}
        owner = Owner(folder_fd, data, _write_owner(folder_fd, data))
    else:
        fd = os.open(OWNER, rfs.O_FILE, dir_fd=folder_fd)
        try:
            owner = _read_owner(fd, folder_fd, expected, stub["archive"])
            owner._check_marker()
            if _identity(st) != owner.marker:
                raise Failed("the external ownership marker changed")
            if owner.torn is not None and not (create or drop):
                raise Failed(f"the external ownership marker {OWNER} has a torn final journal record")
            owner.preflight(planned)
            if create:
                os.fchmod(fd, 0o600)
                rfs.fullsync(fd)
        finally:
            os.close(fd)
        if create:
            owner.recover_tail()
            _sweep_owner_temps(folder_fd, entries=True)
    if create:
        os.fchmod(folder_fd, 0o700)
        rfs.fullsync(folder_fd)
    return owner


def _sync_payload(fd: int, last: bool) -> None:
    """Hand this file to the drive and request a cache flush on the group's last file.

    The claims that follow rest on that flush, so on macOS one the drive refuses fails
    the archive: a target folder that took the probe proves nothing about its files."""
    os.fsync(fd)
    if last:
        (rfs.flush_drive if sys.platform == "darwin" else rfs.fullsync)(fd)
        _step("group-flushed")


def _copy_into(src_dir_fd: int, name: str, dst_dir_fd: int, dst_name: str, mode: int,
               *, staged: tuple[int, str, screen.Policy] | None = None, last: bool = True) -> list[int]:
    """Copy one regular file into a new path (created exclusively), with its
    mtime and `mode`. Return its final inode and birth time."""
    src = os.open(name, rfs.O_FILE, dir_fd=src_dir_fd)
    try:
        st = os.fstat(src)
        if not stat.S_ISREG(st.st_mode):
            raise Failed(f"{name} is not a regular file")
        if staged:
            size, sha256, policy = staged
            if not 0 <= size <= screen._FILE_LIMIT or st.st_size != size:
                raise Failed(f"{name}: the internal size changed before copying")
            data = os.pread(src, size + 1, 0)
            if len(data) != size or hashlib.sha256(data).hexdigest() != sha256:
                raise Failed(f"{name}: the internal copy does not match the SHA-256 recorded for it; "
                             "not copied, and nothing that matches was replaced")
        dst = os.open(dst_name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600,
                      dir_fd=dst_dir_fd)
        try:
            if staged:
                _step("stage-entry")
            _nocache(dst)
            if staged:
                _write_all(dst, data, policy=policy)
            else:
                # Recall writes internally and can stream older, larger files.
                offset = 0
                while chunk := os.pread(src, rfs.CHUNK, offset):
                    _write_all(dst, chunk)
                    offset += len(chunk)
            os.fchmod(dst, mode)
            # Darwin can lower birth time when mtime is set earlier.
            os.utime(dst, ns=(st.st_atime_ns, st.st_mtime_ns))
            if staged:
                _sync_payload(dst, last)
            else:
                rfs.fullsync(dst)  # Recall promotes each file independently.
            return _identity(os.fstat(dst))
        finally:
            os.close(dst)
    finally:
        os.close(src)


_libc = ctypes.CDLL(None, use_errno=True)
if sys.platform == "darwin":
    _rename_exclusive, _rename_flag = getattr(_libc, "renameatx_np", None), 0x4  # RENAME_EXCL
else:
    _rename_exclusive, _rename_flag = getattr(_libc, "renameat2", None), 0x1  # RENAME_NOREPLACE
if _rename_exclusive is not None:
    _rename_exclusive.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]


@dataclass(frozen=True)
class Staged:
    name: str
    relative: str
    temporary: str
    identity: list[int]
    replaces: bool = False


def _publish(owner: Owner, dest_fd: int, batch: list[Staged], *, copied: str | None = None) -> None:
    if not batch:
        return
    if _rename_exclusive is None:
        raise Failed("the platform does not support exclusive rename for offload")
    for entry in batch:
        previous = _lstat_at(dest_fd, entry.name) if entry.replaces else None
        if previous is not None:
            owner.check(entry.relative, previous)
            os.unlink(entry.name, dir_fd=dest_fd)
    if any(entry.relative in owner.data["entries"] for entry in batch):
        # Make even an earlier unlink durable before changing the old claim.
        rfs.fullsync(dest_fd)
    owner._append([(entry.relative, entry.identity) for entry in batch])
    for entry in batch:
        staged = _lstat_at(owner.fd, entry.temporary)
        if staged is None or _identity(staged) != entry.identity:
            raise Failed(f"{entry.relative}: staged entry changed before publication")
        if _rename_exclusive(owner.fd, os.fsencode(entry.temporary), dest_fd, os.fsencode(entry.name),
                             _rename_flag) != 0:
            error = ctypes.get_errno()
            if error == errno.EEXIST:
                raise Failed(f"{entry.relative}: refusing an external entry this offload did not create")
            raise OSError(error, os.strerror(error), entry.relative)
        _step("publish-entry")
        if copied:
            _step(copied)


def _place(src_dir_fd: int | None, name: str, dst_dir_fd: int, size: int, sha256: str,
           *, owner: Owner, relative: str, last: bool, policy: screen.Policy) -> Staged | None:
    """Keep a verified owned entry, or stage its replacement in the archive folder."""
    st = _lstat_at(dst_dir_fd, name)
    if st is not None:
        owner.check(relative, st)
        if stat.S_ISREG(st.st_mode) and st.st_size == size and _digest_at(dst_dir_fd, name, size) == sha256:
            fd = os.open(name, rfs.O_FILE, dir_fd=dst_dir_fd)
            try:
                owner.check(relative, os.fstat(fd))
                os.fchmod(fd, STORED_MODE)
                _sync_payload(fd, last)
            finally:
                os.close(fd)
            return None
    if src_dir_fd is None or _lstat_at(src_dir_fd, name) is None:
        raise Failed(f"{name}: the external copy does not hold it and no internal copy is left to copy")
    temporary = _owner_temp("offload-file")
    identity = _copy_into(src_dir_fd, name, owner.fd, temporary, STORED_MODE, staged=(size, sha256, policy), last=last)
    return Staged(name, relative, temporary, identity, replaces=st is not None)


def _heads_ok(folder_fd: int, name: str, expected: dict[str, str]) -> bool:
    """Read the bundle header through the same confined, nofollow directory."""
    try:
        fd = os.open(name, rfs.O_FILE, dir_fd=folder_fd)
        with os.fdopen(fd, "rb") as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                return False
            if stream.readline(64) not in (b"# v2 git bundle\n", b"# v3 git bundle\n"):
                return False
            heads: dict[str, str] = {}
            budget = 1 << 20
            while budget > 0:
                line = stream.readline(min(budget, 65536))
                budget -= len(line)
                if line == b"\n":
                    return all(heads.get(ref) == oid for ref, oid in expected.items())
                if not line or not line.endswith(b"\n"):
                    return False
                if line.startswith((b"-", b"@")):
                    continue
                oid, separator, ref = line.rstrip(b"\n").partition(b" ")
                if not separator:
                    return False
                heads[ref.decode("utf-8", "surrogateescape")] = oid.decode("ascii")
    except (OSError, UnicodeError):
        return False
    return False


def _open_below(top: Path, rel: str, *, create: bool = False, private: bool = False) -> int:
    """Open `top/rel` one component at a time, never following a link.

    With `create` or `private`, `rel` is a stub's path, `DIR/subfleet-archive/
    <source>/<name>` below the mount, and the program's own folders are its
    last three components, found by position: a user's folder above them is
    only opened, whatever its name. `create` makes each of the three that is
    missing (0700) and flushes its parent on every pass, made now or before,
    so a resume flushes what a crash left unflushed; `private` sets
    `subfleet-archive` and `<source>` to 0700 (`<name>` is `_ownership`'s)."""
    if not _valid_relative(rel):
        raise Failed(f"bad path {rel!r} under {top}")
    parts = rel.split("/")
    own = len(parts)
    if create or private:
        own = len(parts) - 3
        if own < 0 or parts[own] != FOLDER:
            raise Failed(f"bad path {rel!r} under {top}: not {FOLDER}/<source>/<name>")
    fd = rfs.open_dir(top)
    try:
        for index, part in enumerate(parts):
            if create and index >= own:
                try:
                    os.mkdir(part, 0o700, dir_fd=fd)
                except FileExistsError:
                    pass
                rfs.fullsync(fd)
            child = rfs.open_dir(part, dir_fd=fd)
            os.close(fd)
            fd = child
            if private and own <= index < len(parts) - 1:
                os.fchmod(fd, 0o700)
                rfs.fullsync(fd)
    except BaseException:
        os.close(fd)
        raise
    return fd


def _external(stub: dict[str, Any]) -> tuple[rvol.Volume, Path]:
    """The mounted volume an offloaded archive's files are on, and their folder."""
    volume = stub["volume"]
    found = rvol.mounted_with(str(volume.get("uuid") or ""))
    if found is None:
        raise VolumeMissing(f"archive {stub['archive']} is offloaded to volume {volume.get('name')!r} "
                            f"({volume.get('uuid')}), which is not mounted; mount it and run again")
    return found, found.mount / stub["path"]


def contents(root: Path, name: str) -> Path:
    """The folder holding the archive's ``files/`` and bundle (the one resolver).

    The internal archive, unless its stub says removal may have begun: then
    the external folder on the mounted volume with the recorded UUID, or
    `VolumeMissing` naming the volume and its UUID."""
    os.close(_archive_fd(root, name))
    stub = read_stub(root, name)
    if stub is None or not external_authoritative(stub):
        return root.resolve() / "archive" / name
    found, folder = _external(stub)
    folder_fd = _open_below(found.mount, stub["path"])
    try:
        _ownership(folder_fd, stub, plan(root, name), create=False)
    finally:
        os.close(folder_fd)
    return folder


def _verify(folder: Path, folder_fd: int, plan_: Plan, bundle_sha256: str | None) -> list[str]:
    """Read a copy back: every stored file against the manifest, the bundle
    against `bundle_sha256` and its heads against the manifest."""
    problems: list[str] = []
    try:
        files_fd = rfs.open_dir("files", dir_fd=folder_fd)
    except OSError as exc:
        if plan_.stores:
            return [f"files/: {exc}"]
        files_fd = None
    try:
        for store, (size, sha) in sorted(plan_.stores.items()):
            if _digest_at(files_fd, store, size) != sha:
                problems.append(f"files/{store}")
    finally:
        if files_fd is not None:
            os.close(files_fd)
    if plan_.bundle:
        if bundle_sha256 is None or _digest_at(folder_fd, plan_.bundle, plan_.bundle_bytes) != bundle_sha256:
            problems.append(plan_.bundle)
        elif not _heads_ok(folder_fd, plan_.bundle, plan_.bundle_heads):
            problems.append(f"{plan_.bundle} (heads)")
        elif _digest_at(folder_fd, plan_.bundle, plan_.bundle_bytes) != bundle_sha256:
            problems.append(f"{plan_.bundle} (changed during verification)")
    return problems


def _log(root: Path, record: dict[str, Any]) -> None:
    parent = _archive_fd(root)
    try:
        fd = os.open(LOG, os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW | os.O_CLOEXEC,
                     0o600, dir_fd=parent)
        try:
            data = memoryview(json.dumps({"at": _now(), **record}, sort_keys=True).encode() + b"\n")
            while data:
                data = data[os.write(fd, data):]
            rfs.fullsync(fd)
        finally:
            os.close(fd)
    finally:
        os.close(parent)


def _clean_stub_temps(base: Path) -> None:
    """A stub write a crash cut short leaves its temporary file; remove it."""
    try:
        folder_fd = _archive_fd(base.parent.parent, base.name)
    except FileNotFoundError:
        return
    try:
        for name in os.listdir(folder_fd):
            if _STUB_TEMP.match(name):
                try:
                    os.unlink(name, dir_fd=folder_fd)
                except FileNotFoundError:
                    pass
    finally:
        os.close(folder_fd)


def _modes(base: Path, plan_: Plan) -> dict[str, Any]:
    """The modes recall puts back: the files folder, stored files that are not
    0600, and the bundle."""
    out: dict[str, Any] = {"files": None, "stored": {}, "bundle": None}
    parent = _archive_fd(base.parent.parent, base.name)
    try:
        st = _lstat_at(parent, "files")
        if st is not None:
            fd = rfs.open_dir("files", dir_fd=parent)
            try:
                out["files"] = stat.S_IMODE(os.fstat(fd).st_mode)
                for store in plan_.stores:
                    found = _lstat_at(fd, store)
                    if found is not None and stat.S_IMODE(found.st_mode) != STORED_MODE:
                        out["stored"][store] = stat.S_IMODE(found.st_mode)
            finally:
                os.close(fd)
        if plan_.bundle:
            st = _lstat_at(parent, plan_.bundle)
            if st is not None:
                if not stat.S_ISREG(st.st_mode):
                    raise Failed(f"{plan_.bundle} is not a regular file")
                out["bundle"] = stat.S_IMODE(st.st_mode)
    finally:
        os.close(parent)
    return out


# --- the target -------------------------------------------------------------------------------

def _under(mount: Path, directory: Path) -> str:
    """`directory`'s path below its volume's mount point ("" for the mount itself)."""
    try:
        rel = directory.relative_to(mount)
        return "" if str(rel) == "." else str(rel)
    except ValueError:
        pass
    # A firmlinked path (/Users on the Data volume) is also below the mount.
    alternative = mount / str(directory).lstrip("/")
    if os.path.isdir(alternative) and os.path.samefile(alternative, directory):
        return str(directory).lstrip("/")
    raise ValueError(f"{directory} is not below its volume's mount point {mount}")


@dataclass
class Target:
    directory: Path            # DIR, resolved
    volume: rvol.Volume
    under: str                 # DIR's path below the volume's mount point
    source: str                # one filesystem identity for the source archive root

    def path_of(self, name: str) -> str:
        return "/".join(p for p in (self.under, FOLDER, self.source, name) if p)

    def describe(self) -> dict[str, Any]:
        return {"dir": str(self.directory), "under": self.under, **self.volume.describe()}


def _source(root: Path) -> str:
    """One name for the source archive root: its canonical path, inode and
    birth time (`_identity`; a remount's new `st_dev` keeps the name)."""
    archive = Path(os.path.realpath(root / "archive"))
    try:
        st = os.stat(archive, follow_symlinks=False)
        filesystem = "\0".join(str(value) for value in _identity(st)).encode()
    except FileNotFoundError:
        filesystem = b"absent"
    identity = os.fsencode(archive) + b"\0" + filesystem
    return hashlib.sha256(identity).hexdigest()


def target(root: Path, to: Path, *, allow_unencrypted: bool) -> tuple[Target | None, list[str]]:
    """The target and why it is refused (empty: it is not)."""
    directory = Path(os.path.realpath(to if to.is_absolute() else Path.cwd() / to))
    if not directory.is_dir():
        return None, [f"{to} is not an existing folder"]
    try:
        volume = rvol.volume_of(directory)
    except (OSError, ValueError) as exc:
        return None, [f"{to}: its volume could not be read ({exc})"]
    why = rvol.refusals(volume, allow_unencrypted=allow_unencrypted)
    try:
        here = rvol.volume_of(Path(os.path.realpath(root / "archive")))
        if volume.uuid and here.uuid and here.uuid.upper() == volume.uuid.upper():
            why.append(f"{to} is on the state root's own volume {volume.name!r}; offloading there frees nothing")
    except (OSError, ValueError) as exc:
        why.append(f"the state root's volume could not be read ({exc})")
    if volume.block_size <= 0:
        return None, [*why, f"{to}: its volume reported an invalid block size"]
    try:
        under = _under(volume.mount, directory)
    except ValueError as exc:
        return Target(directory, volume, "", _source(root)), [*why, str(exc)]
    if sys.platform == "darwin" and not why:
        # The grouped writes require a drive flush. Probe even on a dry run,
        # before creating a lock, stub or target entry, without fsync fallback.
        try:
            fd = rfs.open_dir(directory)
            try:
                rfs.flush_drive(fd)
            finally:
                os.close(fd)
        except OSError as exc:
            why.append(f"{to}: grouped offload requires F_FULLFSYNC on the target folder ({exc})")
    return Target(directory, volume, under, _source(root)), why


# --- offload ----------------------------------------------------------------------------------

class InvalidOnly(ValueError):
    def __init__(self, reason: str, line: int = 1):
        super().__init__(f"--only line {line}: {reason}")


def _allowlist(spec: str) -> tuple[set[str], str]:
    """Hash and parse the same bounded snapshot. Never echo a rejected line."""
    path, sep, expected = spec.rpartition("@")
    if not sep or not re.fullmatch("[0-9a-fA-F]{64}", expected):
        raise InvalidOnly("expected FILE@SHA256 with a 64-hex digest")
    if not os.path.isabs(path) or "\0" in path:
        raise InvalidOnly("expected an absolute file path")
    try:
        with open(path, "rb", opener=lambda p, flags: os.open(p, rfs.O_FILE)) as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode):
                raise InvalidOnly("expected a regular file")
            if info.st_size > 16 << 20:
                raise InvalidOnly("file exceeds 16 MiB")
            raw = stream.read(info.st_size + 1)
            if len(raw) != info.st_size:
                raise InvalidOnly("file size changed while reading")
    except OSError as exc:
        raise InvalidOnly(f"cannot open or read file ({exc.strerror})") from None
    digest = hashlib.sha256(raw).hexdigest()
    if digest != expected.lower():
        raise InvalidOnly("SHA256 mismatch")

    names = set()
    for number, line in enumerate(io.BytesIO(raw), 1):
        try:
            name = line.removesuffix(b"\n").removesuffix(b"\r").decode("utf-8")
        except UnicodeDecodeError:
            raise InvalidOnly("invalid UTF-8", number) from None
        if not name.strip() or name.startswith("#"):
            continue
        if not valid_name(name):
            raise InvalidOnly("invalid archive name", number)
        names.add(name)
    return names, digest


def _offload_skip(root: Path, name: str, where: Target | None, keep_internal: bool) -> tuple[str | None, dict | None]:
    """Why offload leaves this archive alone now (None: it goes), and its stub."""
    folder = retention_folder(root, name)
    if folder is not None:
        return f"its job has a retention folder ({folder}): not settled", None
    try:
        stub = read_stub(root, name)
    except (OSError, ValueError, RecursionError):
        return f"{STUB} unreadable", None
    if stub is None:
        return None, None
    volume = stub["volume"]
    if not isinstance(volume.get("uuid"), str) or not isinstance(volume.get("name"), str):
        return f"{STUB} unreadable", None
    there = f"{volume.get('name')!r} ({volume.get('uuid')})"
    if stub.get("recalled"):
        return f"a recall from {there} is unfinished; run `subfleet retention recall {name}`", stub
    if stub["state"] == "offloaded":
        return f"already offloaded to {there}", stub
    same = where is not None and (volume.get("uuid") or "").upper() == (where.volume.uuid or "").upper() \
        and stub["path"] == where.path_of(name)
    if not same:
        return f"an offload to {there} at {stub['path']} is {stub['state']}; run it with that target", stub
    if keep_internal and stub["state"] == "verified":
        if stub.get("removing"):
            return "its internal copy is being removed; run without --keep-internal to finish", stub
        return f"already copied to {there} and verified (kept internal)", stub
    return None, stub


def sweep_stale_locks(root: Path, *, only: set[str] | None = None) -> None:
    """Remove lock files a killed run left (the kernel released their locks)."""
    base = root / "archive"
    try:
        names = [n for n in os.listdir(base) if n.startswith(".lock.")]
    except FileNotFoundError:
        return
    for name in names:
        archive = name[len(".lock."):]
        if only is not None and archive not in only:
            continue
        if not valid_name(archive):
            continue
        try:
            with ArchiveLock(root, archive):
                pass
        except (Busy, OSError):
            continue


@dataclass(frozen=True, slots=True)
class _BatchItem:
    """Only the totals and the identity to recheck under the archive lock."""

    name: str
    files: int
    total: int
    allocated: int
    manifest_sha256: str
    bundle_sha256: str | None
    rows_sha256: str
    by_exception: bool

    @classmethod
    def from_plan(cls, found: Plan, block: int, bundle_sha256: str | None, rows_sha256: str,
                  by_exception: bool) -> _BatchItem:
        def allocation(size: int) -> int:
            # At least one data block, plus one block for the file record.
            return (max(1, (size + block - 1) // block) + 1) * block

        allocated = sum(allocation(size) for size, _ in found.stores.values())
        if found.bundle:
            allocated += allocation(found.bundle_bytes)
        return cls(found.name, len(found.stores), found.total, allocated, found.manifest_sha256,
                   bundle_sha256, rows_sha256, by_exception)


def _count_hold(report: dict, rule: str, show_holds: bool) -> bool:
    """Count once and share the per-rule display limit across both screens."""
    entry = report["screen"][rule]
    entry["count"] += 1
    if not show_holds:
        return False
    if entry["count"] > 100:
        report["screen_omitted"] += 1
        return False
    return True


def _held(report: dict, name: str, rule: str, reason: str | None = None, *, show_holds: bool = False) -> None:
    if _count_hold(report, rule, show_holds):
        report["skipped"].append({"archive": name, "rule": rule, "reason": reason or report["screen"][rule]["reason"]})


def _offload_candidates(root: Path, where: Target, keep_internal: bool, policy: screen.Policy,
                        report: dict, only: set[str], show_holds: bool) -> list[tuple[int, str, str | None, int | None]]:
    """Sort by summary size without retaining stubs and their per-file modes."""
    base = root / "archive"
    try:
        entries = os.listdir(base)
    except FileNotFoundError:
        entries = []
    names = []
    for name in entries:
        if name not in only:
            if not name.startswith("."):  # Exclude locks, the log and other private entries.
                report["not_listed"] += 1
            continue
        names.append(name)
    report["listed_missing"] = len(only) - len(names)
    sized: list[tuple[int, str, str | None, int | None]] = []
    for name in sorted(names):
        if not valid_name(name):
            continue
        try:
            if not stat.S_ISDIR(os.lstat(base / name).st_mode):
                continue
        except OSError:
            continue
        if policy.names.search(name):
            _held(report, "[withheld]", "name", show_holds=show_holds)
            continue
        try:
            reason, stub = _offload_skip(root, name, where, keep_internal)
        except Exception:
            _held(report, name, "unreadable", show_holds=show_holds)
            continue
        if reason is None:
            try:
                summary = read_summary(root, name)
                size = int(summary.get("archived_bytes") or 0) + int(summary.get("bundle_bytes") or 0)
                count = summary.get("stored_files")
                if type(count) is not int or count < 0:
                    count = None
            except (OSError, ValueError, TypeError, OverflowError, RecursionError):
                reason = "summary.json unreadable"
        if reason is not None:
            if reason.startswith(("summary.json unreadable", "offload.json unreadable")):
                _held(report, name, "unreadable", reason, show_holds=show_holds)
            elif policy.names.search(reason):
                _held(report, name, "name", show_holds=show_holds)
            else:
                report["skipped"].append({"archive": name, "reason": reason})
            continue
        sized.append((size, name, stub["state"] if stub else None, count))
    sized.sort(key=lambda item: (-item[0], item[1]))
    return sized


def _screen(root: Path, found: Plan, where: Target, stub: dict | None,
            policy: screen.Policy) -> tuple[str | None, str, bool]:
    """Pin the internal records and whichever copy is authoritative for the payload."""
    with ExitStack() as stack:
        archive = _archive_fd(root, found.name)
        stack.callback(os.close, archive)

        def external() -> int:
            folder = _open_below(where.volume.mount, where.path_of(found.name))
            stack.callback(os.close, folder)
            _ownership(folder, stub, found, create=False)
            return folder

        if stub and (stub["path"] != where.path_of(found.name)
                     or stub.get("manifest_sha256") != found.manifest_sha256):
            raise screen.Hold("unreadable")
        if stub and found.bundle and not stub.get("bundle_sha256"):
            raise screen.Hold("checksum")
        payload = external() if stub and external_authoritative(stub) else archive
        return screen.check(policy, found, archive, payload, stub and stub.get("bundle_sha256"),
                            external if stub and stub["state"] == "copying" else None)


def _select(root: Path, name: str, where: Target, policy: screen.Policy) -> _BatchItem | None:
    """Drop this archive's parsed manifest before opening another."""
    found = plan(root, name, for_offload=True)
    if not found.stores and not found.bundle:
        return None
    cleared = _screen(root, found, where, read_stub(root, name), policy)
    return _BatchItem.from_plan(found, where.volume.block_size, *cleared)


def offload(root: Path, to: Path, *, only: str, show_holds: bool = False, cleared: Path | None = None,
            limit: int | None = None, min_bytes: int = 0, max_files: int | None = None,
            keep_internal: bool = False, dry_run: bool = False, allow_unencrypted: bool = False) -> dict[str, Any]:
    """Move settled archives' stored files and bundles to `to`, largest first."""
    names, digest = _allowlist(only)
    report: dict[str, Any] = {"dry_run": dry_run, "keep_internal": keep_internal, "target": None, "refused": [],
                              "batch": [], "batch_archives": 0, "batch_files": 0, "batch_bytes": 0,
                              "only": {"sha256": digest, "names": len(names)}, "not_listed": 0, "listed_missing": 0,
                              "skipped": [], "results": [], "not_examined": 0}
    report["screen_omitted"] = 0
    report["cleared_by_exception"] = 0
    report["screen"] = {rule: {"reason": reason, "count": 0} for rule, reason in screen.REASONS.items()}
    try:
        policy = screen.load(cleared)
    except screen.Hold as hold:
        report["refused"] = [str(hold)]
        report["screen"][hold.rule]["count"] += 1
        return report
    report["cleared_sha256"] = policy.sha256

    def clearance_current() -> bool:
        try:
            policy.confirm()
            return True
        except screen.Hold as hold:
            report["refused"] = [str(hold)]
            report["screen"][hold.rule]["count"] = 1
            return False

    where, refused = target(root, to, allow_unencrypted=allow_unencrypted)
    report["target"] = where.describe() if where is not None else {"dir": str(to)}
    report["refused"] = refused
    if not clearance_current() or where is None:
        return report
    batch: list[_BatchItem] = []
    candidates = _offload_candidates(root, where, keep_internal, policy, report, names, show_holds)
    for size, name, resume, count in candidates:
        if limit is not None and len(batch) >= limit:
            report["not_examined"] += 1
            continue
        if size < min_bytes:
            report["skipped"].append({"archive": name, "reason": f"{size} bytes, under --min-bytes {min_bytes}"})
            continue
        if max_files is not None and (count is None or count > max_files):
            reason = (f"summary.json has missing or invalid stored_files for --max-files {max_files}"
                      if count is None else f"{count} files, over --max-files {max_files}")
            report["skipped"].append({"archive": name, "reason": reason})
            continue
        if not clearance_current():
            return report
        try:
            item = _select(root, name, where, policy)
        except screen.Hold as hold:
            if resume and not dry_run and hold.rule in ("integrity", "checksum"):
                # Damage to a previously selected copy remains a failure,
                # even when caught earlier by screening on a retry.
                visible = _count_hold(report, hold.rule, show_holds)
                report["results"].append({"archive": name if visible else "[withheld]", "outcome": "failed",
                                          "rule": hold.rule, "error": str(hold)})
            else:
                _held(report, name, hold.rule, show_holds=show_holds)
            continue
        except Exception as exc:
            # Parser errors can contain the excluded path or record itself.
            reason = "manifest.json unreadable"
            if str(exc) == _MANIFEST_MISMATCH:
                reason += f": {_MANIFEST_MISMATCH}"
            _held(report, name, "unreadable", reason, show_holds=show_holds)
            continue
        if item is None:
            report["skipped"].append({"archive": name, "reason": "no stored files and no bundle: nothing to move"})
            continue
        batch.append(item)
        report["batch"].append({"archive": name, "files": item.files, "bytes": item.total, "resume": resume})
        report["batch_files"] += item.files
        report["batch_bytes"] += item.total
        report["cleared_by_exception"] += item.by_exception
    report["batch_archives"] = len(batch)
    allocated = sum(item.allocated for item in batch)
    need = allocated + int(allocated * HEADROOM)
    if batch and where.volume.free < need:
        refused.append(f"volume {where.volume.name!r} has {where.volume.free} bytes free; the batch needs "
                       f"{allocated} bytes for data blocks and file records plus 10% ({need})")
    if not clearance_current() or refused or dry_run:
        return report
    # A crash after the final stub write leaves a lock but no work to select.
    sweep_stale_locks(root, only=names)
    for item, displayed in zip(batch, report["batch"], strict=True):
        if not clearance_current():
            return report
        result = _offload_locked(root, item, where, keep_internal, max_files, policy)
        if "rule" in result:
            # A recheck can hold an archive that was named during planning.
            if not _count_hold(report, result["rule"], show_holds):
                displayed["archive"] = result["archive"] = "[withheld]"
                if show_holds and result["outcome"] == "skipped":
                    continue
            if result["rule"] == "changed":
                report["refused"] = [report["screen"][result["rule"]]["reason"]]
                report["results"].append(result)
                return report
        report["results"].append(result)
    clearance_current()
    return report


def _offload_locked(root: Path, item: _BatchItem, where: Target, keep_internal: bool,
                    max_files: int | None, policy: screen.Policy) -> dict[str, Any]:
    name = item.name
    result: dict[str, Any] = {"archive": name, "files": item.files, "bytes": item.total}

    def detail(exc: Exception) -> str:
        message = str(exc)
        return screen.REASONS["unreadable"] if policy.names.search(message) else message

    try:
        with ArchiveLock(root, name):
            try:
                # Planning precedes the lock; the archive may have changed meanwhile.
                try:
                    found = plan(root, name, for_offload=True)
                except Exception:
                    # Losing a selected archive under lock is a failed recheck.
                    # Keep the path and any parser details out of the report.
                    return {**result, "outcome": "failed", "rule": "unreadable",
                            "error": screen.REASONS["unreadable"]}
                if found.manifest_sha256 != item.manifest_sha256:
                    raise Failed("manifest.json changed after planning")
                if max_files is not None and len(found.stores) > max_files:
                    return {**result, "outcome": "skipped",
                            "reason": f"{len(found.stores)} files in manifest, over --max-files {max_files}"}
                reason, stub = _offload_skip(root, name, where, keep_internal)
                if reason is not None:
                    if reason == f"{STUB} unreadable":
                        raise screen.Hold("unreadable")
                    policy.check(reason, "name")
                    return {**result, "outcome": "skipped", "reason": reason}
                try:
                    policy.confirm()
                    digest, rows_digest, _ = _screen(root, found, where, stub, policy)
                    policy.confirm()
                except screen.Hold:
                    raise
                except Exception:
                    raise screen.Hold("unreadable") from None
                if digest != item.bundle_sha256 or rows_digest != item.rows_sha256:
                    raise Failed("bundle or rows.json changed after planning")
                result.update(_offload_one(root, found, where, keep_internal, stub, digest, policy))
            except screen.Hold as hold:
                if hold.rule in ("unreadable", "integrity", "checksum", "git", "opaque", "limit"):
                    return {**result, "outcome": "failed", "rule": hold.rule,
                            "error": screen.REASONS["unreadable"]}
                return {**result, "outcome": "skipped", "rule": hold.rule, "reason": str(hold)}
            except (Failed, OSError, ValueError, rgit.GitError, rfs.TreeError) as exc:
                result.update(outcome="failed", error=detail(exc))
            try:
                _log(root, {"op": "offload", **result, "volume": where.volume.uuid, "path": where.path_of(name)})
            except (OSError, ValueError, rfs.TreeError) as exc:
                result["log_error"] = detail(exc)   # The stub holds the outcome; the log line does not change it.
    except Busy as exc:
        return {**result, "outcome": "skipped", "reason": detail(exc)}
    except (OSError, ValueError, rfs.TreeError) as exc:
        return {**result, "outcome": "failed", "error": detail(exc)}
    return result


def _offload_one(root: Path, found: Plan, where: Target, keep_internal: bool,
                 stub: dict[str, Any] | None, digest: str | None, policy: screen.Policy) -> dict[str, Any]:
    name, base = found.name, found.base
    _clean_stub_temps(base)
    proof = {"result": "cleared", "cleared_sha256": policy.sha256, "manifest_sha256": found.manifest_sha256}
    if stub is None:
        # Bind all later verification to the bytes screened under this lock.
        stub = {"format": FORMAT, "archive": name, "job_id": found.job_id, "state": "copying",
                "volume": {"uuid": where.volume.uuid, "name": where.volume.name, "fstype": where.volume.fstype,
                           "encrypted": where.volume.encrypted},
                "path": where.path_of(name), "manifest_sha256": found.manifest_sha256,
                "files": len(found.stores), "bytes": found.files_bytes, "bundle": found.bundle,
                "bundle_bytes": found.bundle_bytes, "bundle_sha256": digest, "screen": proof,
                "modes": _modes(base, found), "keep_internal": keep_internal, "removing": False,
                "started_at": _now(), "subfleet_version": __version__}
        _save(root, name, stub)
        _step("stub-copying")
    elif stub.get("manifest_sha256") != found.manifest_sha256:
        raise Failed(f"{STUB} names another manifest than the archive holds")
    elif stub.get("screen") != proof:
        _save(root, name, stub, screen=proof)
    if found.bundle and not stub.get("bundle_sha256"):
        raise Failed(f"{found.bundle}: {STUB} records no checksum; nothing copied or removed")
    policy.confirm()
    folder = where.volume.mount / stub["path"]
    if stub["state"] == "copying":
        folder_fd = _open_below(where.volume.mount, stub["path"], create=True, private=True)
        try:
            owner = _ownership(folder_fd, stub, found, create=True)
            _copy_all(base, folder_fd, found, stub.get("bundle_sha256"), owner=owner, policy=policy)
            _step("copied")
            problems = _verify(folder, folder_fd, found, stub.get("bundle_sha256"))
        finally:
            os.close(folder_fd)
        if problems:
            raise Failed("the copy did not read back: " + ", ".join(problems[:5])
                         + (f" and {len(problems) - 5} more" if len(problems) > 5 else ""))
        _save(root, name, stub, state="verified", verified_at=_now(), keep_internal=keep_internal)
        _step("verified")
    else:
        # `verified`: read the external copy back again before anything
        # internal goes. A copy that no longer reads back is repaired from
        # the internal files still whole, and read back once more.
        folder_fd = _open_below(where.volume.mount, stub["path"], private=True)
        try:
            owner = _ownership(folder_fd, stub, found, create=True)
            problems = _verify(folder, folder_fd, found, stub.get("bundle_sha256"))
            if problems:
                internal_fd = _archive_fd(root, name)
                try:
                    internal_problems = _verify(base, internal_fd, found, stub.get("bundle_sha256"))
                finally:
                    os.close(internal_fd)
                if internal_problems:
                    raise Failed("the external copy no longer reads back and no internal copy is left "
                                 "that verifies completely: " + ", ".join(internal_problems[:5]))
                # Persist the verified internal authority before changing the selected copy.
                _save(root, name, stub, state="copying", removing=False)
                _step("repairing")
                _copy_all(base, folder_fd, found, stub.get("bundle_sha256"), owner=owner, policy=policy)
                problems = _verify(folder, folder_fd, found, stub.get("bundle_sha256"))
                if problems:
                    raise Failed("the external copy no longer reads back: " + ", ".join(problems[:5]))
                _save(root, name, stub, state="verified", removing=False, verified_at=_now())
                _step("repaired")
            else:
                # Matching resumed entries need the same modes and durability as new copies.
                _copy_all(base, folder_fd, found, stub.get("bundle_sha256"), owner=owner, policy=policy)
                problems = _verify(folder, folder_fd, found, stub.get("bundle_sha256"))
                if problems:
                    raise Failed("the external copy changed: " + ", ".join(problems[:5]))
                _step("reverified")
        finally:
            os.close(folder_fd)
    policy.confirm()
    if keep_internal:
        return {"outcome": "verified", "left_internal": []}
    reason, current = _offload_skip(root, name, where, keep_internal)
    if reason is not None:
        if reason == f"{STUB} unreadable":
            raise screen.Hold("unreadable")
        policy.check(reason, "name")
        return {"outcome": "skipped", "reason": reason}
    if current != stub:
        raise Failed(f"{STUB} changed during offload")
    # A previous rename of the stub may be visible despite a failed folder
    # flush. Persist the selection again before resuming a partial removal.
    resuming = stub.get("removing")
    _save(root, name, stub, removing=True, keep_internal=False)
    if not resuming:
        _step("removing")
    left = _remove_internal(base, found, stub, where.volume.mount, policy)
    _step("removed")
    _save(root, name, stub, state="offloaded", offloaded_at=_now(), left_internal=left)
    _step("offloaded")
    return {"outcome": "offloaded", "left_internal": left}


def _file_groups(found: Plan) -> Iterator[list[str]]:
    """Limit work since the last flush, including already-matching files."""
    group: list[str] = []
    total = 0
    for store in sorted(found.stores):
        size, _ = found.stores[store]
        if group and (len(group) == _CLAIM_BATCH or total + size > _GROUP_BYTES):
            yield group
            group = []
            total = 0
        group.append(store)
        total += size
    if group:
        yield group


def _copy_all(base: Path, folder_fd: int, found: Plan, bundle_sha: str | None, *,
              owner: Owner, policy: screen.Policy) -> None:
    """Make the external folder hold the stored files and the bundle, copying
    what it lacks from the internal archive: stored files against the
    manifest's SHA-256, the bundle against the one the stub recorded."""
    owner.preflight(found)
    if _lstat_at(folder_fd, "files") is None:
        temporary = _owner_temp("offload-dir")
        os.mkdir(temporary, 0o700, dir_fd=folder_fd)
        _step("stage-entry")
        staged = rfs.open_dir(temporary, dir_fd=folder_fd)
        try:
            os.fchmod(staged, 0o700)
            rfs.fullsync(staged)
            entry = Staged("files", "files", temporary, _identity(os.fstat(staged)))
        finally:
            os.close(staged)
        _publish(owner, folder_fd, [entry])
    files_fd = rfs.open_dir("files", dir_fd=folder_fd)
    try:
        owner.check("files", os.fstat(files_fd))
        os.fchmod(files_fd, 0o700)
        if found.stores:
            archive_fd = _archive_fd(base.parent.parent, base.name)
            try:
                try:
                    source: int | None = rfs.open_dir("files", dir_fd=archive_fd)
                except FileNotFoundError:
                    source = None          # a resumed removal took the last of them
            finally:
                os.close(archive_fd)
            try:
                for group in _file_groups(found):
                    batch: list[Staged] = []
                    for store in group:
                        size, sha = found.stores[store]
                        entry = _place(source, store, files_fd, size, sha, owner=owner, policy=policy,
                                       relative=f"files/{store}", last=store == group[-1])
                        if entry is None:
                            _step("copy-file")
                        else:
                            batch.append(entry)
                    _publish(owner, files_fd, batch, copied="copy-file")
            finally:
                if source is not None:
                    os.close(source)
        rfs.fullsync(files_fd)
    finally:
        os.close(files_fd)
    if found.bundle:
        if bundle_sha is None:
            raise Failed(f"{found.bundle}: {STUB} records no checksum; nothing copied")
        source = _archive_fd(base.parent.parent, base.name)
        try:
            entry = _place(source, found.bundle, folder_fd, found.bundle_bytes, bundle_sha,
                           owner=owner, relative=found.bundle, last=True, policy=policy)
            if entry is None:
                _step("copy-bundle")
            else:
                _publish(owner, folder_fd, [entry], copied="copy-bundle")
        finally:
            os.close(source)
    rfs.fullsync(folder_fd)
    owner.compact()


def _remove_internal(base: Path, found: Plan, stub: dict[str, Any], mount: Path, policy: screen.Policy) -> list[str]:
    """Remove the internal stored files and bundle that still match; the
    names left (changed since, or not the archive's)."""
    left: list[str] = []
    folder_fd = _open_below(mount, stub["path"])
    root, base_fd, external_files, finished = base.parent.parent, None, None, False

    def settled() -> None:
        policy.confirm()
        folder = retention_folder(root, base.name)
        if folder is not None:
            raise Failed(f"its job has a retention folder again ({folder}); the rest of its internal copy stays")

    try:
        base_fd = _archive_fd(root, base.name)
        owner = _ownership(folder_fd, stub, found, create=False)
        problems = _verify(mount / stub["path"], folder_fd, found, stub.get("bundle_sha256"))
        if problems:
            raise Failed("the external copy changed before internal removal: " + ", ".join(problems[:5]))
        external_files = rfs.open_dir("files", dir_fd=folder_fd)
        try:
            files_fd = rfs.open_dir("files", dir_fd=base_fd)
        except FileNotFoundError:
            files_fd = None
        if files_fd is not None:
            try:
                for store, (size, sha) in sorted(found.stores.items()):
                    st = _lstat_at(files_fd, store)
                    if st is None:
                        continue
                    there = _lstat_at(external_files, store)
                    if there is None or not stat.S_ISREG(there.st_mode) \
                            or _digest_at(external_files, store, size) != sha:
                        raise Failed(f"the external copy of {store} went while the internal one was removed")
                    owner.check(f"files/{store}", there)
                    if stat.S_ISREG(st.st_mode) and st.st_size == size and _digest_at(files_fd, store, size) == sha:
                        settled()
                        os.unlink(store, dir_fd=files_fd)
                        _step("remove-file")
                    else:
                        left.append(f"files/{store}")
                rfs.fullsync(files_fd)
                remaining = os.listdir(files_fd)
            finally:
                os.close(files_fd)
            if remaining:
                left.extend(f"files/{n}" if n in found.stores else "[withheld]" for n in remaining)
            else:
                os.rmdir("files", dir_fd=base_fd)
        os.close(external_files)
        external_files = None
        if found.bundle:
            internal = os.dup(base_fd)
            try:
                st = _lstat_at(internal, found.bundle)
                if st is not None:
                    there = _lstat_at(folder_fd, found.bundle)
                    if there is None or not stat.S_ISREG(there.st_mode) \
                            or _digest_at(folder_fd, found.bundle, found.bundle_bytes) != stub.get("bundle_sha256"):
                        raise Failed(f"the external {found.bundle} went while the internal one was removed")
                    owner.check(found.bundle, there)
                    if _digest_at(internal, found.bundle, found.bundle_bytes) == stub.get("bundle_sha256"):
                        settled()
                        os.unlink(found.bundle, dir_fd=internal)
                        _step("remove-bundle")
                    else:
                        left.append(found.bundle)
            finally:
                os.close(internal)
        finished = True
    finally:
        if external_files is not None:
            os.close(external_files)
        os.close(folder_fd)
        if base_fd is not None:
            try:
                rfs.fullsync(base_fd)
            except OSError:
                if finished:
                    raise       # Otherwise what stopped the removal is the error to report.
            finally:
                os.close(base_fd)
    return sorted(set(left))


# --- recall -----------------------------------------------------------------------------------

def recall(root: Path, name: str | None = None, *, all_on: Path | None = None,
           drop_external: bool = False) -> dict[str, Any]:
    """Bring offloaded archives' files back: `name`, or every one offloaded to `all_on`."""
    report: dict[str, Any] = {"results": [], "skipped": []}
    if all_on is not None:
        directory = Path(os.path.realpath(all_on if all_on.is_absolute() else Path.cwd() / all_on))
        if not directory.is_dir():
            raise Failed(f"{all_on} is not an existing folder")
        volume = rvol.volume_of(directory)
        where = Target(directory, volume, _under(volume.mount, directory), _source(root))
        names = []
        try:
            listed = sorted(n for n in os.listdir(root / "archive") if valid_name(n))
        except FileNotFoundError:
            listed = []
        for candidate in listed:
            try:
                stub = read_stub(root, candidate)
            except (OSError, ValueError) as exc:
                report["skipped"].append({"archive": candidate, "reason": f"{STUB} unreadable: {exc}"})
                continue
            if stub is not None and (stub["volume"].get("uuid") or "").upper() == (volume.uuid or "").upper() \
                    and stub["path"] == where.path_of(candidate):
                names.append(candidate)
    else:
        if name is None or not valid_name(name):
            raise Failed(f"invalid archive name {name!r}")
        names = [name]
    sweep_stale_locks(root)
    for each in names:
        report["results"].append(_recall_locked(root, each, drop_external))
    return report


def _recall_locked(root: Path, name: str, drop_external: bool) -> dict[str, Any]:
    result: dict[str, Any] = {"archive": name}
    try:
        with ArchiveLock(root, name):
            unsettled = retention_folder(root, name)
            if unsettled is not None:
                return {**result, "outcome": "skipped",
                        "reason": f"its job has a retention folder ({unsettled}): not settled"}
            try:
                stub = read_stub(root, name)
            except (OSError, ValueError) as exc:
                return {**result, "outcome": "failed", "error": f"{STUB} unreadable: {exc}"}
            if stub is None:
                return {**result, "outcome": "skipped", "reason": "not offloaded"}
            try:
                result.update(_recall_one(root, name, stub, drop_external))
                result["outcome"] = "recalled"
            except (Failed, OSError, ValueError, rgit.GitError, rfs.TreeError, VolumeMissing) as exc:
                result.update(outcome="failed", error=str(exc))
            _log(root, {"op": "recall", **result, "volume": stub["volume"].get("uuid"), "path": stub["path"]})
    except Busy as exc:
        return {**result, "outcome": "skipped", "reason": str(exc)}
    except (OSError, ValueError, rfs.TreeError) as exc:
        return {**result, "outcome": "failed", "error": str(exc)}
    return result


def _recall_copy(parent: int, name: str, size: int, sha: str, mode: int,
                 source: Callable[[], int], heads: dict[str, str] | None = None) -> None:
    """Promote a verified interrupted copy, or copy from a verified source.

    A temporary file can be the only intact copy after an interruption. Keep
    it until either it verifies or another copy has been verified elsewhere.
    """
    def matches(fd: int, leaf: str) -> bool:
        if _digest_at(fd, leaf, size) != sha:
            return False
        return heads is None or (_heads_ok(fd, leaf, heads) and _digest_at(fd, leaf, size) == sha)

    temporary = _RECALL + name
    if not matches(parent, temporary):
        src = source()
        try:
            if not matches(src, name):
                raise Failed(f"{name} did not read back from the external copy; temporary copy kept")
            _remove_at(parent, temporary)
            _copy_into(src, name, parent, temporary, mode)
        finally:
            os.close(src)
        if not matches(parent, temporary):
            raise Failed(f"{name} did not read back from the external copy; temporary copy kept")
    _sync_matching(parent, temporary, mode)
    os.rename(temporary, name, src_dir_fd=parent, dst_dir_fd=parent)
    rfs.fullsync(parent)


def _recall_one(root: Path, name: str, stub: dict[str, Any], drop_external: bool) -> dict[str, Any]:
    found = plan(root, name)
    if stub.get("manifest_sha256") != found.manifest_sha256:
        raise Failed(f"{STUB} names another manifest than the archive holds")
    base = found.base
    _clean_stub_temps(base)
    modes = stub.get("modes") or {}
    stored_modes = modes.get("stored") or {}
    out: dict[str, Any] = {"files": len(found.stores), "bytes": found.total, "copied_back": 0}
    external: dict[str, Any] = {}

    def folder(*, dropping: bool = False) -> tuple[Path, Owner]:
        if "fd" not in external:
            volume, path = _external(stub)
            fd = _open_below(volume.mount, stub["path"])
            try:
                owner = _ownership(fd, stub, found, create=False, drop=dropping)
            except BaseException:
                os.close(fd)
                raise
            external.update(path=path, fd=fd, owner=owner)
        return external["path"], external["owner"]

    base_fd = _archive_fd(root, name)
    try:
        if external_authoritative(stub) and _verify(base, base_fd, found, stub.get("bundle_sha256")):
            # A planned internal entry is missing or does not verify (this
            # check only reads): the external copy's volume and ledger answer
            # before anything internal changes. A complete internal copy
            # needs nothing external, whatever the stub's state.
            folder()
        if found.stores or modes.get("files") is not None:
            try:
                os.mkdir("files", 0o700, dir_fd=base_fd)
            except FileExistsError:
                pass
            files_fd = rfs.open_dir("files", dir_fd=base_fd)
            try:
                for store, (size, sha) in sorted(found.stores.items()):
                    st = _lstat_at(files_fd, store)
                    if st is not None:
                        if stat.S_ISREG(st.st_mode) and st.st_size == size \
                                and _digest_at(files_fd, store, size) == sha:
                            _sync_matching(files_fd, store, stored_modes.get(store, STORED_MODE))
                            continue
                        raise Failed(f"files/{store} is there and is not the archived file; left as it is")
                    _recall_copy(files_fd, store, size, sha, stored_modes.get(store, STORED_MODE),
                                 lambda: rfs.open_dir("files", dir_fd=folder()[1].fd))
                    out["copied_back"] += 1
                    _step("recall-file")
                if modes.get("files") is not None:
                    os.fchmod(files_fd, modes["files"])
                rfs.fullsync(files_fd)
            finally:
                os.close(files_fd)
        if found.bundle:
            internal = os.dup(base_fd)
            try:
                st = _lstat_at(internal, found.bundle)
                expected = stub.get("bundle_sha256")
                if expected is None:
                    raise Failed(f"{found.bundle}: {STUB} records no checksum; external copy kept")
                if st is not None:
                    if _digest_at(internal, found.bundle, found.bundle_bytes) != expected \
                            or not _heads_ok(internal, found.bundle, found.bundle_heads):
                        raise Failed(f"{found.bundle} is there and is not the archived bundle; left as it is")
                    _sync_matching(internal, found.bundle,
                                   modes["bundle"] if modes.get("bundle") is not None else 0o644)
                else:
                    _recall_copy(internal, found.bundle, found.bundle_bytes, expected,
                                 modes["bundle"] if modes.get("bundle") is not None else 0o644,
                                 lambda: os.dup(folder()[1].fd), found.bundle_heads)
                    out["copied_back"] += 1
                    _step("recall-bundle")
            finally:
                os.close(internal)
        problems = _verify(base, base_fd, found, stub.get("bundle_sha256"))
        if problems:
            raise Failed("the recalled copy did not read back: " + ", ".join(problems[:5]))
        rfs.fullsync(base_fd)
        if not stub.get("recalled"):
            # Every file is back and read back: the internal copy is the one
            # to read again, before the external one may go.
            _save(root, name, stub, recalled=True, recalled_at=_now())
        _step("recalled")
        out["external"] = _drop_external(found, stub, lambda: folder(dropping=True)) if drop_external else "kept"
        os.unlink(STUB, dir_fd=base_fd)
        rfs.fullsync(base_fd)
        _step("stub-dropped")
    finally:
        os.close(base_fd)
        if "fd" in external:
            os.close(external["fd"])
    return out


def _drop_external(found: Plan, stub: dict[str, Any], folder: Callable[[], tuple[Path, Owner]]) -> str:
    """Remove the external copy's own entries (the internal copy is verified by now)."""
    if stub["path"].split("/")[-2] != _source(found.base.parent.parent):
        return "kept: the external copy belongs to another source"
    files_fd = None
    try:
        path, owner = folder()
        folder_fd = owner.fd
        owner.preflight(found)
    except (VolumeMissing, OSError, Failed) as exc:
        return f"kept: {exc}"
    # Read-only refusals can keep an inaccessible external copy. Once we
    # modify it, flush failures must leave the recalled stub for a retry.
    owner.recover_tail()
    _sweep_owner_temps(folder_fd, entries=True)
    try:
        try:
            files_fd = rfs.open_dir("files", dir_fd=folder_fd)
        except FileNotFoundError:
            pass
        if files_fd is not None:
            owner.check("files", os.fstat(files_fd))
    except (OSError, Failed) as exc:
        if files_fd is not None:
            os.close(files_fd)
        return f"kept: {exc}"
    if files_fd is not None:
        try:
            for store in sorted(found.stores):
                try:
                    st = _lstat_at(files_fd, store)
                    if st is None:
                        continue
                    owner.check(f"files/{store}", st)
                    os.unlink(store, dir_fd=files_fd)
                    _step("drop-file")
                except FileNotFoundError:
                    pass
            rfs.fullsync(files_fd)
        finally:
            os.close(files_fd)
        try:
            named = _lstat_at(folder_fd, "files")
            if named is not None:
                owner.check("files", named)
                os.rmdir("files", dir_fd=folder_fd)
        except (OSError, Failed):
            return f"kept {path}/files: it holds files that are not the archive's"
    if found.bundle:
        try:
            st = _lstat_at(folder_fd, found.bundle)
            if st is not None:
                owner.check(found.bundle, st)
                os.unlink(found.bundle, dir_fd=folder_fd)
        except FileNotFoundError:
            pass
    rfs.fullsync(folder_fd)
    if set(os.listdir(folder_fd)) - {OWNER}:
        return f"kept {path}: it holds entries that are not the archive's"
    marker = _lstat_at(folder_fd, OWNER)
    if marker is None or _identity(marker) != owner.marker:
        return f"kept {path}: its ownership marker changed"
    os.unlink(OWNER, dir_fd=folder_fd)
    rfs.fullsync(folder_fd)
    volume, _ = _external(stub)
    parent_fd = _open_below(volume.mount, str(Path(stub["path"]).parent))
    try:
        named = _lstat_at(parent_fd, path.name)
        if named is None or _identity(named) != owner.data["directory"]:
            return f"kept {path}: its directory changed"
        try:
            os.rmdir(path.name, dir_fd=parent_fd)
        except OSError as exc:
            if exc.errno in (errno.ENOTEMPTY, errno.EEXIST):
                return f"kept {path}: it holds entries that are not the archive's"
            raise
        rfs.fullsync(parent_fd)
    finally:
        os.close(parent_fd)
    return "dropped"


def describe(stub: dict[str, Any]) -> str:
    """How `subfleet retention archives` shows an archive's offload."""
    volume = stub["volume"]
    where = f"{volume.get('name')} ({volume.get('uuid')})"
    if stub.get("recalled"):
        return f"recall from {where} unfinished; files back internal"
    if stub["state"] == "offloaded":
        return f"offloaded to {where}"
    if external_authoritative(stub):
        return f"offloaded to {where}; internal removal unfinished"
    if stub.get("keep_internal") and stub["state"] == "verified":
        return f"copied to {where}; kept internal"
    return f"offload to {where} {stub['state']}"
