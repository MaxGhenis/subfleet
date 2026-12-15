"""Read-only, fail-closed screening of the bytes selected for archive offload.

Only fixed rule identifiers cross the reporting boundary. No extraction, Git
checkout, live job lookup or execution of archived commands is involved.
"""
from __future__ import annotations

import hashlib
import io
import json
import os
import re
import select
import stat
import struct
import subprocess
import tarfile
import time
import zipfile
import zlib
from collections.abc import Callable
from dataclasses import dataclass
from fnmatch import fnmatchcase
from pathlib import Path
from typing import TYPE_CHECKING, Any

from . import retention_archive as rarch
from . import retention_fs as rfs
from .adapters.base import FROZEN_STREAM_NAME, RAW_STREAM_NAME, STDOUT_NAME

if TYPE_CHECKING:
    from .retention_offload import Plan


REASONS = {
    "policy": "a valid --cleared FILE is required",
    "changed": "the cleared list changed after planning",
    "repository": "missing or uncleared repository",
    "name": "excluded archive or manifest name",
    "history": "excluded Git name or message",
    "git": "Git history could not be fully checked",
    "records": "excluded job record",
    "container": "excluded container member",
    "opaque": "container could not be fully checked",
    "unreadable": "archive could not be fully checked",
    "integrity": "payload missing or inconsistent with its recorded size or checksum",
    "checksum": "offload.json records no checksum for the bundle",
    "limit": "screening limit reached",
}
MANIFEST_LIMIT = 32 << 20
_FILE_LIMIT = 64 << 20
_RECORD_LIMIT = 4 << 20
_SECONDS = 30
_NAMES = (
    "frs", "spi", "lcfs", "lcf", "was", "etb", "hbai", "ukds", "ukda", "uk data",
    "efs", "fes", "ukhls", "bhps", "usoc", "ashe", "lfs", "slc", "eu silc", "silc", "facs", "dwp", "hmrc", "ons",
    "family resources survey", "survey of personal incomes", "living costs and food",
    "wealth and assets survey", "effects of taxes and benefits", "households below average income",
    "family expenditure survey", "expenditure and food survey", "understanding society",
    "household longitudinal study", "british household panel survey", "labour force survey",
    "annual survey of hours and earnings", "uk data service", "secure lab",
)
#: Three of the names are everyday words in a prompt, a transcript or a commit message: "was",
#: "ons" (add-ons) and "lfs" (Git LFS). There, and only there, each must look like the survey:
#: in capitals, or as part of a path or file name ("/was/", "was_2018", "ons.csv"), and LFS
#: not as Git's. A path, file, ref or folder name still matches in any case.
_PROSE = {
    "was": r"(?-i:WAS)|(?<=[_/])was|was(?=[\d_/]|[-.]\d|\.[a-z])",
    "ons": r"(?-i:ONS)|(?<=[_/])ons|ons(?=[\d_/]|[-.]\d|\.[a-z])",
    "lfs": r"(?<!git)(?<!git[\W_])(?<!=)lfs",
}
_PARTS = re.compile(r"[^\W_]+")
_RECORD = re.compile(r"(?:^|[^a-z0-9])(?:prompt|launch|command|cmd|argv|cwd|workdir|working.directory)s?(?![a-z0-9])", re.I)


class Hold(Exception):
    def __init__(self, rule: str):
        self.rule = rule
        super().__init__(REASONS[rule])


def _require(ok: object, rule: str = "unreadable") -> None:
    if not ok:
        raise Hold(rule)


def decode(raw: bytes) -> Any:
    """Do not let a repeated key erase evidence, including in the policy."""
    def unique(pairs):
        result = dict(pairs)
        _require(len(result) == len(pairs))
        return result

    def invalid(_):
        raise Hold("unreadable")

    # A small byte string can otherwise allocate millions of empty objects.
    _require(sum(raw.count(c) for c in (b",", b"{", b"[")) <= 2_000_000, "limit")
    return json.loads(raw.decode("utf-8"), object_pairs_hook=unique, parse_constant=invalid)


def _read(parent: int | None, name: str | Path, limit: int, size: int | None = None) -> bytes:
    fd = os.open(name, rfs.O_FILE, dir_fd=parent)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(fd)
        _require(stat.S_ISREG(info.st_mode) and (size is None or size == info.st_size))
        _require(0 <= info.st_size <= limit, "limit")
        data = stream.read(info.st_size + 1)
        _require(len(data) == info.st_size)
        return data


def _payload(parent: int, name: str, size: int, expected: str | None) -> bytes:
    try:
        data = _read(parent, name, _FILE_LIMIT, size)
    except (Hold, OSError):
        raise Hold("integrity") from None
    _require(expected is None or hashlib.sha256(data).hexdigest() == expected, "integrity")
    return data


def _absolute(value: Any) -> bool:
    return (isinstance(value, str) and value.startswith("/") and "\0" not in value
            and all(p not in ("", ".", "..") for p in value[1:].split("/")))


@dataclass(frozen=True)
class Policy:
    path: Path
    sha256: str
    repositories: frozenset[str]
    names: re.Pattern[str]
    prose: re.Pattern[str]

    def confirm(self) -> None:
        try:
            if hashlib.sha256(_read(None, self.path, 65536)).hexdigest() == self.sha256:
                return
        except Exception:
            pass
        raise Hold("changed")

    def check(self, text: str, rule: str, *, prose: bool = False) -> None:
        if (self.prose if prose else self.names).search(text):
            raise Hold(rule)


def load(path: Path | None) -> Policy:
    try:
        _require(path is not None)
        raw = _read(None, path, 65536)
        obj = decode(raw)
        _require(isinstance(obj, dict) and obj.keys() <= {"repositories", "patterns"})
        repos, extra = obj["repositories"], obj.get("patterns", [])
        _require(isinstance(repos, list) and all(map(_absolute, repos)))
        _require(isinstance(extra, list) and len(extra) <= 128)
        names, prose = [], []
        for index, phrase in enumerate((*_NAMES, *extra)):
            _require(isinstance(phrase, str) and 0 < len(phrase) <= 128)
            parts = _PARTS.findall(phrase)
            _require(parts)
            names.append(r"[\W_]*".join(map(re.escape, parts)))
            # The operator's own patterns match in any case everywhere.
            prose.append(_PROSE.get(phrase, names[-1]) if index < len(_NAMES) else names[-1])

        def whole(expressions: list[str]) -> re.Pattern[str]:
            # Underscores, punctuation, slashes, case changes and a year on the end
            # ("frs2019") must not defeat a whole-part match.
            return re.compile(r"(?<![^\W_])(?:" + "|".join(expressions) + r")\d{0,8}(?![^\W_])", re.I)

        return Policy(path, hashlib.sha256(raw).hexdigest(), frozenset(repos), whole(names), whole(prose))
    except Exception:
        raise Hold("policy") from None


class _Scan:
    """A shared budget for all files, objects and nested members of one archive."""

    def __init__(self, policy: Policy):
        self.policy = policy
        self.deadline = time.monotonic() + _SECONDS
        self.remaining = 256 << 20
        self.entries = 200_000
        self.members = 10_000

    def tick(self, size: int = 0) -> None:
        self.remaining -= size
        self.entries -= 1
        _require(0 <= size <= _FILE_LIMIT and self.remaining >= 0 and self.entries >= 0
                 and time.monotonic() < self.deadline, "limit")

    def strings(self, obj: Any, rule: str) -> None:
        prose = rule == "records"
        if isinstance(obj, str):
            self.policy.check(obj, rule, prose=prose)
        elif isinstance(obj, dict):
            self.tick()
            for key, value in obj.items():
                self.policy.check(key, rule, prose=prose)
                self.strings(value, rule)
        elif isinstance(obj, list):
            for value in obj:
                self.strings(value, rule)

    def manifest(self, plan: Plan) -> None:
        git = plan.manifest.get("git") or {}
        common = git.get("common")
        _require(isinstance(common, str) and common in self.policy.repositories, "repository")
        _require(plan.manifest.get("schema") == rarch.SCHEMA and plan.manifest.get("job_id") == plan.job_id)
        _require(plan.summary.get("manifest_sha256") == plan.manifest_sha256)
        self.policy.check(plan.name, "name")
        self.strings(plan.summary, "name")
        self.strings(plan.manifest, "name")
        _require(not git.get("bundle_heads") or plan.bundle, "git")
        _require(not git.get("bundle_bytes") or plan.bundle, "git")

    def stored(self, plan: Plan, folder: int, job: dict) -> None:
        job_tree = plan.manifest["trees"].get("job", {})
        original = job_tree.get("original")
        prompt = job.get("prompt_path")
        required = None
        if prompt is not None:
            _require(_absolute(original) and _absolute(prompt) and prompt.startswith(original + "/"))
            required = prompt[len(original) + 1:]
        resolved = False
        for label, tree in plan.manifest["trees"].items():
            for entry in tree["entries"]:
                self.tick()
                path = entry["p"]
                _require(isinstance(path, str) and (not path or all(
                    p not in ("", ".", "..") for p in path.split("/"))))
                store = entry.get("store")
                kind = entry.get("sig", {}).get("t")
                if kind == "l":
                    _require(isinstance(entry.get("link"), str))
                if kind == "f":
                    _require(store or entry.get("regen") or entry.get("blob"))
                leaf = path.rsplit("/", 1)[-1].lower()
                stream = label == "job" and (leaf in (STDOUT_NAME, RAW_STREAM_NAME)
                                             or fnmatchcase(leaf, FROZEN_STREAM_NAME.format("*")))
                record = stream or label == "job" and _RECORD.search(leaf)
                if label == "job" and path == required:
                    _require(not resolved and store and kind in (None, "f"))
                    record = resolved = True
                if stream or record and kind != "d":
                    _require(store and "link" not in entry)
                # The worktree's root gitfile is a pointer to the recorded
                # registration. Any other .git may be a separate repository.
                pointer = label == "worktree" and path.lower() == ".git" and kind == "f"
                if pointer:
                    _require(store, "git")
                else:
                    self.git_path(path, tree.get("original"))
                if not store:
                    continue
                size, expected = plan.stores[store]
                self.tick(size)
                data = _payload(folder, store, size, expected)
                if pointer:
                    target = data.decode().strip()
                    admin = plan.manifest["git"].get("admin")
                    _require(_absolute(admin) and target == f"gitdir: {admin}" and
                             admin.startswith(plan.manifest["git"]["common"] + "/worktrees/"), "git")
                if label == "admin":
                    # A linked worktree registration also stores ref names,
                    # reflogs and staged paths that need not be in its HEAD.
                    _require(path.split("/")[0].lower() not in ("objects", "modules"), "git")
                    if path == "index":
                        self.index(data, plan.manifest["git"].get("object_format") or "sha1")
                    else:
                        # Reflogs and COMMIT_EDITMSG hold messages; the rest are refs and paths.
                        message = path.split("/")[0] == "logs" or leaf.endswith(("_editmsg", "_msg"))
                        self.policy.check(data.decode("utf-8", "surrogateescape"), "history", prose=message)
                elif data.startswith(b"DIRC"):
                    raise Hold("git")
                if record:
                    _require(size <= _RECORD_LIMIT, "limit")
                    self.policy.check(data.decode(), "records", prose=True)
                    if stream:
                        for line in data.splitlines():
                            self.tick()
                            self.strings(decode(line), "records")
                    elif leaf.endswith(".json"):
                        self.strings(decode(data), "records")
                self.container(path, data)
        _require(required is None or resolved)

    def payload(self, plan: Plan, payload: int, job: dict, bundle_sha256: str | None,
                fallback: Callable[[], int] | None = None) -> str | None:
        if plan.stores:
            try:
                folder = rfs.open_dir("files", dir_fd=payload)
            except FileNotFoundError:
                raise Hold("integrity") from None
            try:
                self.stored(plan, folder, job)
            finally:
                os.close(folder)
        else:
            self.stored(plan, payload, job)
        digest = None
        if plan.bundle:
            try:
                self.tick(plan.bundle_bytes)
                try:
                    data = _payload(payload, plan.bundle, plan.bundle_bytes, bundle_sha256)
                except Hold as error:
                    # A copying stub may already have an intact external bundle.
                    if error.rule != "integrity" or not fallback:
                        raise
                    self.tick(plan.bundle_bytes)
                    try:
                        data = _payload(fallback(), plan.bundle, plan.bundle_bytes, bundle_sha256)
                    except Exception:
                        raise error from None
                digest = hashlib.sha256(data).hexdigest()
                _Bundle(self, plan.manifest["git"]).check(data)
            except Hold:
                raise
            except Exception:
                raise Hold("git") from None
        self.tick()
        return digest

    def index(self, data: bytes, fmt: str) -> None:
        """Read ordinary, unsplit Git indexes. Compressed paths stay here."""
        _require(fmt in ("sha1", "sha256"), "git")
        width = hashlib.new(fmt).digest_size
        magic, version, count = struct.unpack(">4sII", data[:12])
        _require(magic == b"DIRC" and version in (2, 3), "git")
        end = len(data) - width
        _require(hashlib.new(fmt, memoryview(data)[:end]).digest() == data[end:], "git")
        pos = 12
        for _ in range(count):
            self.tick()
            mode = struct.unpack_from(">I", data, pos + 24)[0]
            _require(mode != 0o160000, "repository")
            flags = struct.unpack_from(">H", data, pos + 40 + width)[0]
            start = pos + 42 + width + (2 if flags & 0x4000 else 0)
            stop = data.index(b"\0", start, end)
            _require(stop > start and min(stop - start, 4095) == flags & 4095, "git")
            path = data[start:stop].decode("utf-8", "surrogateescape")
            self.policy.check(path, "history")
            self.git_path(path)
            pos += ((stop - pos + 8) // 8) * 8
        while pos < end:
            self.tick()
            extension, size = struct.unpack_from(">4sI", data, pos)
            _require(extension in (b"TREE", b"EOIE", b"IEOT", b"FSMN"), "git")
            pos += 8 + size
        _require(pos == end, "git")

    def git_path(self, path: str, original: str | None = None) -> None:
        path = path.replace("\\", "/")
        parts = path.split("/")
        for i, part in enumerate(parts):
            if part.lower() == ".git" or part.lower().endswith(".git"):
                nested = "/".join([original or "", *parts[:i + 1]])
                _require(original and nested in self.policy.repositories, "repository")
                # Stored object databases can include alternates, reflogs,
                # dangling objects and more packs. We cannot enumerate them.
                raise Hold("git")
        if (path.lower().endswith((".pack", ".bundle", ".idx", ".gitmodules"))
                or re.search(r"(?i)(?:^|/)[\da-f]{2}/[\da-f]{38,62}$", path)
                or re.search(r"(?i)(?:^|/)objects/(?:pack|info)(?:/|$)", path)):
            raise Hold("git")

    def member(self, name: str, size: int) -> None:
        self.members -= 1
        _require(self.members >= 0 and len(name) <= 65536, "limit")
        self.tick(size)
        self.policy.check(name, "container")
        self.git_path(name)

    def container(self, path: str, data: bytes, depth: int = 0) -> None:
        """Recognise containers by signature as well as the recorded name."""
        _require(depth <= 6, "limit")
        name = path.lower()
        if data.startswith((b"PACK", b"# v2 git bundle", b"# v3 git bundle")):
            raise Hold("git")
        if (len(data) >= 2 and data[0] & 15 == 8 and data[0] >> 4 <= 7
                and int.from_bytes(data[:2], "big") % 31 == 0):
            # A loose Git object may have been moved away from objects/xx/.
            raise Hold("git")
        if name.endswith(_OPAQUE_SUFFIXES) or data.startswith(_OPAQUE_MAGIC):
            raise Hold("opaque")
        try:
            # A tar containing a ZIP can also end with a ZIP end marker.
            tar = name.endswith((".tar", ".tar.gz", ".tgz")) or data[257:262] == b"ustar" or _tar_header(data)
            if not tar and (name.endswith(_ZIP_SUFFIXES) or data.startswith(b"PK\x03\x04")
                            or b"PK\x05\x06" in data[-65557:]):
                _require(data.count(b"PK\x01\x02") <= self.members, "limit")
                # ZipFile can silently accept a second, concatenated ZIP or
                # ignore local entries absent from the central directory.
                _require(data.startswith((b"PK\x03\x04", b"PK\x05\x06"))
                         and data.count(b"PK\x05\x06") == 1, "opaque")
                end = data.index(b"PK\x05\x06")
                disk, first, here, count, size, directory, comment = struct.unpack_from("<4H2IH", data, end + 4)
                _require(disk == first == 0 and here == count and directory + size == end
                         and end + 22 + comment == len(data), "opaque")
                with zipfile.ZipFile(io.BytesIO(data)) as archive:
                    _require(data.count(b"PK\x03\x04") == len(archive.infolist()) == count
                             and archive.start_dir == directory, "opaque")
                    # Require contiguous local records. Hold data descriptors
                    # and ZIP64 sizes whose boundaries we cannot prove here.
                    pos = 0
                    for item in sorted(archive.infolist(), key=lambda i: i.header_offset):
                        _require(item.header_offset == pos and not item.flag_bits & 8, "opaque")
                        crc, compressed, raw, name_len, extra = struct.unpack_from("<IIIHH", data, pos + 14)
                        _require((crc, compressed, raw) == (item.CRC, item.compress_size, item.file_size), "opaque")
                        pos += 30 + name_len + extra + compressed
                        self.member(item.orig_filename, item.file_size)
                        _require(item.compress_type in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)
                                 and not item.flag_bits & 1 and item.filename == item.orig_filename
                                 and not stat.S_ISLNK(item.external_attr >> 16), "opaque")
                        with archive.open(item) as stream:
                            payload = stream.read(item.file_size + 1)
                        _require(len(payload) == item.file_size, "opaque")
                        self.container(item.filename, payload, depth + 1)
                    _require(pos == directory, "opaque")
            elif tar:
                if data.startswith(b"\x1f\x8b"):
                    # Gzip headers may also carry names. Refuse optional fields.
                    _require(data[3] == 0, "opaque")
                    inflater = zlib.decompressobj(31)
                    data = inflater.decompress(data, min(_FILE_LIMIT, self.remaining) + 1)
                    self.tick(len(data))
                    _require(inflater.eof and not inflater.unused_data, "opaque")
                with tarfile.open(fileobj=io.BytesIO(data), mode="r:") as archive:
                    for item in archive:
                        self.member(item.name, item.size)
                        self.policy.check(item.linkname, "container")
                        self.strings(item.pax_headers, "container")
                        _require(item.isdir() or item.isreg() and item.sparse is None, "opaque")
                        if item.isreg():
                            with archive.extractfile(item) as stream:
                                payload = stream.read(item.size + 1)
                            _require(len(payload) == item.size, "opaque")
                            self.container(item.name, payload, depth + 1)
                    _require(len(data) >= archive.offset + 1024 and not any(data[archive.offset:]), "opaque")
            elif data.startswith((b"\x1f\x8b", b"PK\x05\x06", b"PK\x07\x08")) or name.endswith((".gz", ".gzip")):
                raise Hold("opaque")
        except Hold:
            raise
        except Exception:
            raise Hold("opaque") from None


_ZIP_SUFFIXES = (".zip", ".jar", ".whl", ".egg", ".apk", ".war", ".xlsx", ".docx", ".pptx", ".npz", ".epub")
_OPAQUE_SUFFIXES = (".7z", ".rar", ".xz", ".bz", ".bz2", ".zst", ".zstd", ".lz", ".lzma", ".lz4", ".z",
                    ".txz", ".tbz", ".tbz2", ".tzst", ".cpio", ".ar", ".a", ".deb", ".rpm", ".iso", ".dmg",
                    ".cab", ".xar", ".pax", ".wim", ".vhd", ".vhdx", ".squashfs")
_OPAQUE_MAGIC = (b"7z\xbc\xaf\x27\x1c", b"Rar!\x1a\x07", b"BZh", b"\xfd7zXZ\0", b"\x28\xb5\x2f\xfd",
                 b"\x04\x22\x4d\x18", b"\x1f\x9d", b"!<arch>\n", b"070701", b"070702", b"070707",
                 b"MSCF", b"xar!", b"\xed\xab\xee\xdb", b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1")


def _tar_header(data: bytes) -> bool:
    # Old tar headers have no magic.
    if len(data) < 512:
        return False
    # A corrupt checksum can itself be nonnumeric. Look for the padded
    # mode, uid, gid, size and mtime fields independently of the checksum.
    plausible = all(data[start:end].strip(b"\0 ").isdigit() and data[end - 1] in (0, 32)
                    for start, end in ((100, 108), (108, 116), (116, 124), (124, 136), (136, 148)))
    if not plausible and not data[148:156].strip(b"\0 ").isdigit():
        return False
    try:
        tarfile.TarInfo.frombuf(data[:512], "utf-8", "surrogateescape")
    except tarfile.HeaderError:
        _require(not plausible, "opaque")
        return False
    return True


# Git's index-pack and unpack-objects both write to disk. Read the pack in
# place instead, including unreferenced objects. Only missing bases and trees
# come from Git, via a read-only local cat-file with bounded binary replies.
_Object = tuple[bytes, bytes]
_TYPES = {1: b"commit", 2: b"tree", 3: b"blob", 4: b"tag"}


def _number(stream: io.BytesIO, *, offset: bool = False) -> int:
    value = 0
    for shift in range(0, 63, 7):
        byte = stream.read(1)[0]
        if offset:
            value = (value << 7) | (byte & 127)
        else:
            value |= (byte & 127) << shift
        if byte < 128:
            return value
        if offset:
            value += 1
    raise Hold("git")


def _delta(scan: _Scan, base: bytes, delta: bytes) -> bytes:
    stream = io.BytesIO(delta)
    _require(_number(stream) == len(base), "git")
    size = _number(stream)
    scan.tick(size)
    result = bytearray()
    while stream.tell() < len(delta):
        scan.tick()
        op = stream.read(1)[0]
        if op & 128:
            start = sum(stream.read(1)[0] << (8 * i) for i in range(4) if op & (1 << i))
            count = sum(stream.read(1)[0] << (8 * i) for i in range(3) if op & (16 << i)) or 65536
            _require(start + count <= len(base) and len(result) + count <= size, "git")
            result.extend(base[start:start + count])
        else:
            _require(op and stream.tell() + op <= len(delta) and len(result) + op <= size, "git")
            result.extend(stream.read(op))
    _require(len(result) == size, "git")
    return bytes(result)


class _Bundle:
    def __init__(self, scan: _Scan, git: dict):
        self.scan = scan
        self.git = git
        self.fmt = git.get("object_format") or "sha1"
        _require(self.fmt in ("sha1", "sha256"), "git")
        self.width = hashlib.new(self.fmt).digest_size
        self.objects: dict[bytes, _Object] = {}
        self.bases: set[bytes] = set()
        self.process: subprocess.Popen | None = None

    def oid(self, text: bytes) -> bytes:
        _require(len(text) == self.width * 2 and re.fullmatch(rb"[0-9a-f]+", text), "git")
        return bytes.fromhex(text.decode("ascii"))

    def digest(self, kind: bytes, data: bytes) -> bytes:
        digest = hashlib.new(self.fmt, kind + b" " + str(len(data)).encode() + b"\0")
        digest.update(data)
        return digest.digest()

    def lookup(self, oid: bytes) -> _Object:
        if oid in self.objects:
            return self.objects[oid]
        # One request at a time, no asynchronous output or unbounded capture.
        proc = self.process
        assert proc is not None and proc.stdin is not None and proc.stdout is not None
        self.scan.tick()
        proc.stdin.write(oid.hex().encode() + b"\n")
        proc.stdin.flush()

        def read(count: int) -> bytes:
            timeout = self.scan.deadline - time.monotonic()
            _require(timeout > 0 and select.select([proc.stdout], [], [], timeout)[0], "limit")
            chunk = os.read(proc.stdout.fileno(), count)
            _require(chunk, "git")
            return chunk

        header = bytearray()
        while not header.endswith(b"\n"):
            _require(len(header) < 100, "git")
            header.extend(read(1))
        found, kind, length = bytes(header).split()
        _require(found == oid.hex().encode() and kind in _TYPES.values(), "git")
        size = int(length)
        self.scan.tick(size)
        body = bytearray()
        while len(body) <= size:
            body.extend(read(min(65536, size + 1 - len(body))))
        _require(body.pop() == 10 and self.digest(kind, body) == oid, "git")
        self.objects[oid] = kind, bytes(body)
        return self.objects[oid]

    def pack(self, data: bytes) -> set[bytes]:
        _require(hashlib.new(self.fmt, memoryview(data)[:-self.width]).digest() == data[-self.width:], "git")
        stream = io.BytesIO(data)
        signature, version, count = struct.unpack(">4sII", stream.read(12))
        _require(signature == b"PACK" and version in (2, 3) and 0 < count <= 100_000, "git")
        offsets: dict[int, bytes] = {}
        carried: set[bytes] = set()
        for _ in range(count):
            start = stream.tell()
            first = stream.read(1)[0]
            code = (first >> 4) & 7
            size = (first & 15) + ((_number(stream) << 4) if first & 128 else 0)
            self.scan.tick(size)
            if code == 6:
                base = offsets[start - _number(stream, offset=True)]
            elif code == 7:
                base = stream.read(self.width)
                _require(len(base) == self.width, "git")
            inflater = zlib.decompressobj()
            body = bytearray()
            while not inflater.eof:
                self.scan.tick()
                block = stream.read(65536)
                _require(block, "git")
                body.extend(inflater.decompress(block, size + 1 - len(body)))
                _require(len(body) <= size, "git")
            stream.seek(-len(inflater.unused_data), os.SEEK_CUR)
            _require(len(body) == size, "git")
            if code in (6, 7):
                kind, original = self.lookup(base)
                content = _delta(self.scan, original, bytes(body))
            else:
                kind, content = _TYPES[code], bytes(body)
            oid = self.digest(kind, content)
            self.objects[oid] = kind, content
            carried.add(oid)
            offsets[start] = oid
        _require(stream.tell() == len(data) - self.width, "git")
        return carried

    def tree(self, data: bytes, prefix: str = "", depth: int = 0) -> None:
        _require(depth <= 100, "limit")
        pos = 0
        while pos < len(data):
            self.scan.tick()
            end = data.index(b"\0", pos)
            mode, name = data[pos:end].split(b" ", 1)
            pos = end + 1 + self.width
            _require(pos <= len(data) and name and b"/" not in name and len(name) <= 4096, "git")
            path = prefix + name.decode("utf-8", "surrogateescape")
            self.scan.policy.check(path, "history")
            self.scan.git_path(path)
            _require(mode != b"160000", "repository")  # gitlink without a proven repository
            kind, body = self.lookup(data[pos - self.width:pos])
            if mode in (b"40000", b"040000"):
                _require(kind == b"tree", "git")
                self.tree(body, path + "/", depth + 1)
            else:
                _require(kind == b"blob" and mode in (b"100644", b"100755", b"120000"), "git")
                if mode == b"120000":
                    self.scan.policy.check(body.decode("utf-8", "surrogateescape"), "history")
                self.scan.container(path, body)

    def inspect(self, carried: set[bytes]) -> None:
        # Walking just the advertised tips misses direct tree refs, annotated
        # tags, old versions, and unrelated objects shipped in the same pack.
        for oid in carried:
            self.scan.tick()
            kind, data = self.objects[oid]
            if kind == b"tree":
                self.tree(data)
            elif kind == b"blob":
                self.scan.container("", data)
            else:
                self.scan.policy.check(data.decode("utf-8"), "history", prose=True)
                headers, sep, _ = data.partition(b"\n\n")
                _require(sep and len(headers) <= 1 << 20 and b"\0" not in data, "git")
                lines = headers.split(b"\n")
                field, text = lines[0].split(b" ", 1)
                target = self.oid(text)
                actual, body = self.lookup(target)
                if kind == b"commit":
                    _require(field == b"tree" and actual == b"tree", "git")
                    for line in lines[1:]:
                        if line.startswith(b"parent "):
                            parent = self.oid(line[7:])
                            _require(parent in carried or parent in self.bases, "git")
                            _require(self.lookup(parent)[0] == b"commit", "git")
                else:
                    _require(field == b"object" and lines[1] == b"type " + actual, "git")
                    _require(target in carried or actual == b"tree", "git")
                if actual == b"tree" and target not in carried:
                    self.tree(body)

    def check(self, data: bytes) -> None:
        header, sep, pack = data.partition(b"\n\n")
        _require(sep and len(header) <= 1 << 20, "git")
        signature, *lines = header.split(b"\n")
        for line in lines:          # a prerequisite line ends with its commit's subject
            self.scan.policy.check(line.decode("utf-8", "surrogateescape"), "history", prose=line.startswith(b"-"))
        _require(signature in (b"# v2 git bundle", b"# v3 git bundle"), "git")
        heads = {}
        for line in lines:
            if line.startswith(b"@"):
                _require(signature == b"# v3 git bundle" and line == b"@object-format=" + self.fmt.encode(), "git")
            elif line.startswith(b"-"):
                self.bases.add(self.oid(line[1:].split(b" ", 1)[0]))
            else:
                text, ref = line.split(b" ", 1)
                name = ref.decode("utf-8", "surrogateescape")
                _require(name and name not in heads, "git")
                heads[name] = self.oid(text)
        _require(heads and all(heads[k].hex() == v for k, v in self.git["bundle_heads"].items()), "git")
        common = self.git["common"]
        _require(stat.S_ISDIR(os.lstat(common).st_mode), "git")
        env = dict(PATH=os.defpath, LC_ALL="C", GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1",
                   GIT_NO_LAZY_FETCH="1", GIT_ALLOW_PROTOCOL="", GIT_NO_REPLACE_OBJECTS="1",
                   GIT_OPTIONAL_LOCKS="0", GIT_TERMINAL_PROMPT="0")
        with subprocess.Popen(["git", "--git-dir=" + common, "cat-file", "--batch"], env=env, cwd=common,
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as proc:
            self.process = proc
            try:
                for base in self.bases:
                    _require(self.lookup(base)[0] == b"commit", "git")
                carried = self.pack(pack)
                _require(all(oid in carried for oid in heads.values()), "git")
                self.inspect(carried)
                proc.stdin.close()
                _require(proc.wait(timeout=max(0, self.scan.deadline - time.monotonic())) == 0, "git")
            finally:
                if proc.poll() is None:
                    proc.kill()


def check(policy: Policy, plan: Plan, archive: int, payload: int,
          bundle_sha256: str | None, fallback: Callable[[], int] | None = None) -> tuple[str | None, str]:
    """Return the digests of the inspected bundle and job rows, or hold."""
    try:
        scan = _Scan(policy)
        scan.manifest(plan)
        raw = _read(archive, "rows.json", _RECORD_LIMIT)
        rows = decode(raw)
        _require(rows["schema"] == rarch.SCHEMA and rows["job_id"] == plan.job_id)
        jobs = rows["rows"]["jobs"]
        _require(isinstance(jobs, list) and len(jobs) == 1 and jobs[0]["job_id"] == plan.job_id)
        scan.strings(rows, "records")
        try:
            digest = scan.payload(plan, payload, jobs[0], bundle_sha256, fallback)
        except Hold as error:
            if payload == archive or error.rule != "integrity":
                raise
            # Removal may have been marked before the first unlink. Repair a
            # damaged external copy only from a complete, independently screened
            # internal copy, within the same budget and without a bundle fallback.
            digest = scan.payload(plan, archive, jobs[0], bundle_sha256)
        return digest, hashlib.sha256(raw).hexdigest()
    except Hold:
        raise
    except Exception:
        raise Hold("unreadable") from None
