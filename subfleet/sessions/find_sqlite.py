"""Read a Codex state database without creating or writing SQLite sidecars.

Even mode=ro can open a WAL for writing and update the shared memory index.
immutable=1 avoids those opens but sees only the last checkpoint. For an active
WAL, overlay its committed pages in memory before asking SQLite for the rows.
"""

from __future__ import annotations

import os
import sqlite3
import struct
from contextlib import closing, contextmanager
from pathlib import Path
from typing import BinaryIO, Iterator

from .transcripts import open_regular


def _checksum(words: struct.Struct, data: bytes, a: int = 0, b: int = 0) -> tuple[int, int]:
    """SQLite WAL rolling checksum, over pairs of 32-bit words."""
    for x, y in words.iter_unpack(data):
        a = (a + x + b) & 0xffffffff
        b = (b + y + a) & 0xffffffff
    return a, b


def _snapshot(main: BinaryIO, wal: BinaryIO) -> bytearray | None:
    header = wal.read(32)
    if not header:
        return None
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

    # WAL files are reused. Stop at the first incomplete, torn or old frame,
    # and ignore any complete frames after the last commit (nonzero page count).
    pages: dict[int, int] = {}
    pending: dict[int, int] = {}
    count = 0
    length = os.fstat(wal.fileno()).st_size
    while wal.tell() + 24 + size <= length:
        frame = wal.read(24)
        if len(frame) != 24 or frame[8:16] != header[16:24]:
            break
        number, commit = struct.unpack_from(">II", frame)
        offset = wal.tell()
        page = wal.read(size)
        if not number or len(page) != size:
            break
        checksum = _checksum(words, page, *_checksum(words, frame[:8], *checksum))
        if checksum != struct.unpack_from(">II", frame, 16):
            break
        pending[number] = offset
        if commit:
            count = commit
            pages.update(pending)
            pending.clear()
    if not count:
        return None
    # deserialize takes its own copy. Bound the two allocations, including
    # when a damaged file claims an implausibly large database.
    if count * size > 512 * 1024 * 1024:
        raise sqlite3.DatabaseError("WAL snapshot exceeds 512 MiB")
    image = bytearray(count * size)
    main.seek(0)
    main.readinto(image)
    for number, offset in pages.items():
        if number <= count:
            wal.seek(offset)
            if wal.readinto(memoryview(image)[(number - 1) * size:number * size]) != size:
                raise sqlite3.DatabaseError("WAL truncated during search")
    if os.pread(wal.fileno(), 32, 0) != header:
        raise sqlite3.DatabaseError("WAL reset during search")
    # An in-memory database has no journal files. Mark the snapshot as a
    # standalone database (SQLite header read and write format versions).
    image[18:20] = b"\x01\x01"
    return image


@contextmanager
def read_only(path: Path) -> Iterator[sqlite3.Connection]:
    with open_regular(path, follow_symlinks=False) as main:
        wal_mode = main.read(20)[18:20] == b"\x02\x02"
        uri = path.absolute().as_uri() + "?mode=ro"
        if wal_mode:
            uri += "&immutable=1"
        with closing(sqlite3.connect(uri, uri=True, timeout=0.25)) as db:
            db.execute("PRAGMA query_only=ON")
            if wal_mode:
                try:
                    wal = open_regular(str(path) + "-wal", follow_symlinks=False)
                except FileNotFoundError:
                    pass
                else:
                    with wal:
                        image = _snapshot(main, wal)
                    if image is not None:
                        if not hasattr(db, "deserialize"):
                            raise sqlite3.DatabaseError("SQLite lacks in-memory snapshot support")
                        db.deserialize(image)
                        del image
            yield db
