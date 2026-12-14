"""Query a bounded in-memory copy of the Codex database.

Even mode=ro can write or remove sidecars. SQLite never gets a store path.
Since we take no SQLite locks, discard captures that race a checkpoint or reset.
"""

from __future__ import annotations

import os
import sqlite3
import struct
from contextlib import ExitStack, closing, contextmanager
from pathlib import Path
from typing import BinaryIO, Iterator, NamedTuple

from .transcripts import open_regular

# CPython's deserialize copies the entire image in one sqlite3_malloc64 call.
# Stay below SQLite's default single-allocation ceiling (2,147,483,391 bytes).
MAX_BYTES = 2_000_000_000


class DatabaseTooLarge(sqlite3.DatabaseError):
    """The main file, WAL or committed image exceeds the snapshot budget."""

    def __init__(self, size: int):
        super().__init__(size, MAX_BYTES)
        self.size = size
        self.limit = MAX_BYTES


def _check_size(size: int) -> None:
    if size > MAX_BYTES:
        raise DatabaseTooLarge(size)


class DatabaseBusy(sqlite3.DatabaseError):
    """A rollback journal may contain pages needed for recovery."""


class SnapshotChanged(sqlite3.DatabaseError):
    """The files changed while we were copying them."""


class _Stamp(NamedTuple):
    device: int
    inode: int
    size: int
    mtime_ns: int


def _stamp(info: os.stat_result) -> _Stamp:
    return _Stamp(info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)


def _stat(path: Path) -> _Stamp | None:
    try:
        return _stamp(path.stat(follow_symlinks=False))
    except FileNotFoundError:
        return None


def _check_journal(path: Path) -> None:
    journal = _stat(path)
    if journal is not None and journal.size:
        raise DatabaseBusy


def _checksum(words: struct.Struct, data: bytes, a: int = 0, b: int = 0) -> tuple[int, int]:
    """SQLite WAL rolling checksum, over pairs of 32-bit words."""
    for x, y in words.iter_unpack(data):
        a = (a + x + b) & 0xffffffff
        b = (b + y + a) & 0xffffffff
    return a, b


def _last_commit(wal: BinaryIO, header: bytes, length: int) -> tuple[int, int, int]:
    """Return page size, committed page count and replay boundary in constant space."""
    if len(header) != 32:
        raise sqlite3.DatabaseError("incomplete WAL header")
    magic, version, size = struct.unpack_from(">III", header)
    if (magic not in (0x377f0682, 0x377f0683) or version != 3007000
            or not 512 <= size <= 65536 or size & (size - 1)):
        raise sqlite3.DatabaseError("invalid WAL header")
    words = struct.Struct(">II" if magic & 1 else "<II")
    checksum = _checksum(words, header[:24])
    if checksum != struct.unpack_from(">II", header, 24):
        raise sqlite3.DatabaseError("invalid WAL header checksum")

    # Files are reused. Stop at the first torn, incomplete or old frame.
    count = end = 0
    while wal.tell() + 24 + size <= length:
        frame = wal.read(24)
        if len(frame) != 24 or frame[8:16] != header[16:24]:
            break
        number, commit = struct.unpack_from(">II", frame)
        page = wal.read(size)
        if not number or len(page) != size:
            break
        checksum = _checksum(words, page, *_checksum(words, frame[:8], *checksum))
        if checksum != struct.unpack_from(">II", frame, 16):
            break
        if commit:
            count, end = commit, wal.tell()
    return size, count, end


def _snapshot(main: BinaryIO, length: int, wal: BinaryIO | None, header: bytes,
              wal_length: int, journal: Path) -> bytearray:
    wal_mode = main.read(20)[18:20] == b"\x02\x02"
    if not wal_mode:
        _check_journal(journal)

    image_size = length
    size = count = end = 0
    if wal_mode and wal is not None and header:
        size, count, end = _last_commit(wal, header, wal_length)
        if count:
            image_size = count * size
    _check_size(image_size)
    if not image_size:
        raise sqlite3.DatabaseError("invalid database image size")

    image = bytearray(image_size)
    main.seek(0)
    if main.readinto(memoryview(image)[:length]) != min(length, image_size):
        raise SnapshotChanged
    if end and wal is not None:
        # Replay only the validated prefix directly into the bounded image.
        # Later frames overwrite earlier ones, with no per-page index to grow.
        wal.seek(32)
        while wal.tell() < end:
            frame = wal.read(24)
            page = wal.read(size)
            if len(frame) != 24 or len(page) != size:
                raise SnapshotChanged
            number, = struct.unpack_from(">I", frame)
            if 1 <= number <= count:
                image[(number - 1) * size:number * size] = page
    if wal_mode:
        # In-memory databases have no WAL. Mark the copy as standalone.
        image[18:20] = b"\x01\x01"
    else:
        _check_journal(journal)
    return image


def _capture(path: Path) -> bytearray:
    wal_path = Path(str(path) + "-wal")
    before, log = _stat(path), _stat(wal_path)
    if before is None:
        raise FileNotFoundError
    _check_size(before.size)
    if log:
        _check_size(log.size)

    with ExitStack() as stack:
        def checked_open(file: Path, expected: _Stamp) -> BinaryIO:
            stream = stack.enter_context(open_regular(file, follow_symlinks=False))
            if _stamp(os.fstat(stream.fileno())) != expected:
                raise SnapshotChanged
            return stream

        try:
            main = checked_open(path, before)
            wal = checked_open(wal_path, log) if log else None
            header = wal.read(32) if wal else b""
            try:
                return _snapshot(main, before.size, wal, header, log.size if log else 0,
                                 Path(str(path) + "-journal"))
            finally:
                # Bypass the buffered reader, even for an initially empty WAL.
                if wal and os.pread(wal.fileno(), 32, 0) != header:
                    raise SnapshotChanged
        finally:
            # Check names too. A replaced file leaves the old descriptor valid.
            if (_stat(path), _stat(wal_path)) != (before, log):
                raise SnapshotChanged


@contextmanager
def read_only(path: Path) -> Iterator[sqlite3.Connection]:
    with closing(sqlite3.connect(":memory:")) as db:
        if not callable(getattr(db, "deserialize", None)):
            raise sqlite3.NotSupportedError("SQLite lacks in-memory snapshot support")
        try:
            image = _capture(path)
        except SnapshotChanged:
            image = _capture(path)
        db.deserialize(image)
        del image
        db.execute("PRAGMA query_only=ON")
        yield db
