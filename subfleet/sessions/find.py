"""Daemon-free search of desktop sessions and local Logpile results (C-23.56)."""

from __future__ import annotations

import json
import os
import re
import sqlite3
import stat
import subprocess
import time
from collections import defaultdict
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from functools import cache
from pathlib import Path
from typing import Any

from ..home_paths import PersonalPathRefused, codex_app_home, home_path
from ..launch_env import build_environment
from ..state_files import read_state
from . import mirror
from .find_sqlite import DatabaseBusy, DatabaseTooLarge, SnapshotChanged, read_only

Note = Callable[[str], None]
RECORD_LIMIT = 1024 * 1024
LOGPILE_TIMEOUT = 20
LOGPILE_WORDS = 8
_DIRECTORY_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW


@dataclass(frozen=True)
class Session:
    tool: str
    id: str
    title: str
    cwd: str
    model: str
    activity_ms: int
    archived: bool
    cli_session_id: str = ""
    name: str = ""

    @property
    def titles(self) -> set[str]:
        return {" ".join(t.casefold().split()) for t in (self.title, self.name) if t.strip()}

    @property
    def logpile_id(self) -> str:
        return self.cli_session_id if self.tool == "claude" else self.id


def _text(value: Any) -> str:
    return value if isinstance(value, str) else ""


def _timestamp(value: Any) -> int:
    # Keep malformed values out of the local time conversion.
    return int(value) if type(value) in (int, float) and 0 < value < 253402214400000 else 0


def _note(note: Note, message: str) -> None:
    note(_line(f"subfleet sessions find: {message}"))


@dataclass(frozen=True)
class _Directory:
    name: str
    device: int
    inode: int

    @contextmanager
    def open(self, parent: int) -> Iterator[int]:
        fd = os.open(self.name, _DIRECTORY_FLAGS, dir_fd=parent)
        try:
            info = os.fstat(fd)
            if (info.st_dev, info.st_ino) != (self.device, self.inode):
                raise OSError("directory replaced")
            yield fd
        finally:
            os.close(fd)


_Folder = tuple[_Directory, _Directory]


def _versions(root: int, note: Note, exclude: tuple[str, ...]) -> dict[str, dict[tuple[int, int], list[_Folder]]]:
    """Keep one pair of directory identities per folder across the mirror."""
    groups = defaultdict(dict)
    skipped = 0

    def entries(parent: int) -> Iterator[os.DirEntry]:
        nonlocal skipped
        try:
            with os.scandir(parent) as listing:
                yield from listing
        except OSError:
            if parent == root:
                raise
            skipped += 1

    def directories(parent: int) -> Iterator[tuple[_Directory, int]]:
        nonlocal skipped
        for entry in entries(parent):
            try:
                info = entry.stat(follow_symlinks=False)
                if stat.S_ISDIR(info.st_mode):
                    folder = _Directory(entry.name, info.st_dev, info.st_ino)
                    with folder.open(parent) as fd:
                        yield folder, fd
            except OSError:
                skipped += 1

    for account, account_fd in directories(root):
        for org, org_fd in directories(account_fd):
            folder = (account, org)
            for entry in entries(org_fd):
                if not (entry.name.startswith("local_") and entry.name.endswith(".json")):
                    continue
                if exclude:
                    local_id = entry.name[:-5]
                    if local_id.startswith(exclude) or local_id.removeprefix("local_").startswith(exclude):
                        continue
                try:
                    info = entry.stat(follow_symlinks=False)
                except OSError:
                    skipped += 1
                    continue
                if not stat.S_ISREG(info.st_mode) or info.st_size > RECORD_LIMIT:
                    skipped += 1
                    continue
                # mirror._copy_entry preserves both stamps and size.
                key = info.st_mtime_ns, info.st_size
                groups[entry.name].setdefault(key, []).append(folder)
    if skipped:
        _note(note, f"skipped {skipped} unreadable or oversized Claude entries")
    return groups


def _claude_records(root: int, note: Note, exclude: tuple[str, ...]) -> Iterator[Session]:
    skipped = 0
    for name, versions in _versions(root, note, exclude).items():
        best = None
        for (mtime, _size), folders in versions.items():
            # Parse one valid record per distinct save. A malformed mirror
            # cannot vouch for its siblings, even when the stamps agree.
            for account, org in folders:
                try:
                    with account.open(root) as account_fd, org.open(account_fd) as org_fd:
                        raw = read_state(name, dir_fd=org_fd, limit=RECORD_LIMIT)
                    data = json.loads(raw)
                    if not isinstance(data, dict) or not data:
                        raise ValueError("expected session object")
                except (OSError, ValueError, RecursionError):
                    skipped += 1
                    continue
                activity = _timestamp(data.get("lastActivityAt")) or _timestamp(mtime // 1_000_000)
                if best is None or (activity, mtime) > best[:2]:
                    best = activity, mtime, data
                break
        if best is not None:
            activity, _, data = best
            # Only the local ID is in the filename. The CLI ID can differ,
            # and a stale mirror may not have one yet.
            cli_id = _text(data.get("cliSessionId"))
            if cli_id.startswith(exclude):
                continue
            yield Session(
                "claude", name[:-5], _text(data.get("title")),
                _text(data.get("cwd")) or _text(data.get("originCwd")),
                _text(data.get("model")), activity, bool(data.get("isArchived")),
                cli_session_id=cli_id)
    if skipped:
        _note(note, f"skipped {skipped} unreadable or malformed Claude records")


def _claude(note: Note, exclude: tuple[str, ...]) -> Iterator[Session]:
    try:
        root = os.open(mirror.store_dir(), _DIRECTORY_FLAGS)
        try:
            yield from _claude_records(root, note, exclude)
        finally:
            os.close(root)
    except PersonalPathRefused:
        raise
    except (OSError, RuntimeError, KeyError, ValueError):
        _note(note, "Claude session store missing")


_THREAD_FIELDS = ("id", "title", "name", "cwd", "model", "archived", "source",
                  "recency_at_ms", "updated_at_ms", "updated_at", "created_at_ms", "created_at")


def _mb(size: int) -> str:
    # Preserve one-byte differences at the limit without trailing zeroes.
    return f"{size / 1_000_000:.6f}".rstrip("0").rstrip(".")


def _codex(include_all: bool, note: Note, exclude: tuple[str, ...]) -> list[Session]:
    result = []
    try:
        home = Path(home_path("SUBFLEET_CODEX_APP_HOME", codex_app_home, expand_override=True))
        with os.scandir(home) as listing:
            choices = [(int(m[1]), entry.name) for entry in listing
                       if (m := re.fullmatch(r"state_([0-9]+)\.sqlite", entry.name))
                       and entry.is_file(follow_symlinks=False)]
        if not choices:
            raise FileNotFoundError
        with read_only(home / max(choices)[1]) as db:
            columns = {row[1] for row in db.execute("PRAGMA table_info(threads)")}
            if "id" not in columns:
                raise sqlite3.DatabaseError("missing threads.id")
            selected = [key for key in _THREAD_FIELDS if key in columns]
            sql = "SELECT " + ", ".join(selected) + " FROM threads"
            if exclude:
                # Filter on ID in SQLite, before decoding any other fields.
                db.create_function("excluded", 1, lambda key: _text(key).startswith(exclude))
                sql += " WHERE NOT excluded(id)"
            for values in db.execute(sql):
                row = dict(zip(selected, values))
                source = _text(row.get("source"))
                if "source" in columns and source != "vscode":
                    if not include_all or not (source == "exec" or source.startswith('{"subagent"')):
                        continue
                if not _text(row["id"]):
                    continue
                activity = (_timestamp(row.get("recency_at_ms")) or _timestamp(row.get("updated_at_ms"))
                            or _timestamp(row.get("updated_at")) * 1000 or _timestamp(row.get("created_at_ms"))
                            or _timestamp(row.get("created_at")) * 1000)
                title, name = _text(row.get("title")), _text(row.get("name"))
                result.append(Session("codex", row["id"], title or name, _text(row.get("cwd")),
                                      _text(row.get("model")), _timestamp(activity),
                                      bool(row.get("archived")), name=name))
    except PersonalPathRefused:
        raise
    except FileNotFoundError:
        _note(note, "Codex database missing")
    except DatabaseBusy:
        _note(note, "Codex database busy")
    except DatabaseTooLarge as exc:
        _note(note, f"Codex database too large ({_mb(exc.size)} MB; limit {_mb(exc.limit)} MB), "
                    "Codex threads skipped")
    except SnapshotChanged:
        _note(note, "Codex database changed during capture")
    except sqlite3.NotSupportedError:
        _note(note, "Codex database unavailable, SQLite deserialize unsupported")
    except MemoryError:
        _note(note, "Codex database unavailable, insufficient memory")
    except (OSError, sqlite3.Error, ValueError, RuntimeError, KeyError):
        _note(note, "Codex database locked or unreadable")
    else:
        return result
    return []


# Session id -> case-folded query word -> one excerpt from that word's hits.
_Hits = dict[str, dict[str, str]]


def _logpile(words: list[str], limit: int, note: Note, eligible: set[str] | None = None) -> _Hits:
    try:
        binary = home_path("SUBFLEET_LOGPILE", lambda: Path.home() / "logpile/.venv/bin/logpile",
                           expand_override=True)
    except PersonalPathRefused:
        raise
    except (RuntimeError, KeyError, OSError, ValueError):
        _note(note, "Logpile missing, text tier skipped")
        return {}

    # Logpile searches a phrase. Query each word separately so a clipped
    # excerpt never determines whether a session matched that word.
    queries = {}
    for word in words:
        queries.setdefault(word.casefold(), word)
        if len(queries) == LOGPILE_WORDS:
            break
    command = [str(binary), "search", "--backend", "local", "--json",
               "--limit", str(max(200, 10 * limit)), "--"]
    env = build_environment({"PYTHONDONTWRITEBYTECODE": "1"})
    deadline = time.monotonic() + LOGPILE_TIMEOUT
    hits: _Hits = defaultdict(dict)
    try:
        for folded, word in queries.items():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise subprocess.TimeoutExpired(command, LOGPILE_TIMEOUT)
            done = subprocess.run([*command, word], capture_output=True, timeout=remaining,
                                  check=True, env=env)
            data = json.loads(done.stdout)
            if not isinstance(data, dict) or not isinstance(data.get("results"), list):
                raise ValueError("missing results")
            for item in data["results"]:
                if isinstance(item, dict) and (key := _text(item.get("session_id"))):
                    if eligible is None or key in eligible:
                        hits[key].setdefault(folded, _text(item.get("excerpt")))
        return hits
    except subprocess.TimeoutExpired:
        reason = "timed out"
    except FileNotFoundError:
        reason = "missing"
    except (OSError, subprocess.CalledProcessError, ValueError, RecursionError):
        reason = "failed"
    _note(note, f"Logpile {reason}, text tier skipped")
    return {}


def _match(session: Session, words: set[str], hits: _Hits) -> tuple[dict[str, bool], str | None]:
    """In best-first order, which tiers matched, and did each cover all words?"""
    tiers = {}
    titles = session.titles
    parts = session.cwd.casefold().split(os.sep)
    title = {word for word in words if any(word in text for text in titles)}
    folder = {word for word in words if any(part.startswith(word) for part in parts)}
    if title:
        tiers["title"] = title == words
    if folder:
        tiers["folder"] = folder == words
    key = session.logpile_id
    excerpt = None
    if key in hits:
        tiers["text"] = len(hits[key]) == min(len(words), LOGPILE_WORDS)
        excerpt = next(iter(hits[key].values()))
    return tiers, excerpt


def _summary(session: Session, home: str, now: int) -> dict[str, Any]:
    cwd = session.cwd
    if cwd == home or cwd.startswith(home + os.sep):
        cwd = "~" + cwd[len(home):]
    stamp = session.activity_ms
    local = datetime.fromtimestamp(stamp / 1000).astimezone() if stamp else None
    row = {"tool": session.tool, "id": session.id, "title": session.title,
           "cwd": cwd, "model": session.model, "archived": session.archived,
           "last_activity_ms": stamp or None, "last_activity": local.isoformat() if local else None,
           "age_s": max(0, now - stamp // 1000) if stamp else None}
    if session.tool == "claude":
        row["cli_session_id"] = session.cli_session_id
    elif session.name:
        row["name"] = session.name
    return row


def search(words: list[str], *, tool: str | None, archived: bool | None,
           include_all: bool, limit: int, note: Note, exclude: tuple[str, ...] = (),
           count_only: bool = False) -> list[dict[str, Any]]:
    sessions = [*_claude(note, exclude), *_codex(include_all, note, exclude)]
    eligible = {session.logpile_id for session in sessions} if exclude else None
    hits = _logpile(words, limit, note, eligible)
    query = {word.casefold() for word in words}
    ranked = []
    by_title = defaultdict(list)
    by_folder = defaultdict(list)

    @cache
    def resolved(cwd: str) -> str:
        try:
            return str(Path(cwd).expanduser().resolve())
        except (OSError, RuntimeError, ValueError):
            return ""

    for session in sessions:
        if archived is not None and session.archived != archived:
            continue
        if not count_only:
            for title in session.titles:
                by_title[session.tool, title].append(session)
            if session.cwd and (folder := resolved(session.cwd)):
                by_folder[session.tool, folder].append(session)
        # The opposite tool and non-matching sessions still participate in pairs.
        if tool and session.tool != tool:
            continue
        tiers, excerpt = _match(session, query, hits)
        if tiers:
            best = next(iter(tiers))
            rank = (("title", "folder", "text").index(best), not tiers[best],
                    -session.activity_ms, session.tool, session.id)
            ranked.append((rank, session, list(tiers), excerpt))

    direct = sorted(ranked, key=lambda match: match[0])[:limit]
    if count_only:
        by_tool = {"claude": [], "codex": []}
        for _, session, _, _ in direct:
            by_tool[session.tool].append(session.id)
        return [{"tool": key, "count": len(ids), "ids": ids} for key, ids in by_tool.items()]

    now, home = int(time.time()), str(Path.home())

    @cache
    def summary(session: Session) -> dict[str, Any]:
        return _summary(session, home, now)

    rows = []
    for _, session, tiers, excerpt in direct:
        other = "codex" if session.tool == "claude" else "claude"
        pairs = {pair for title in session.titles for pair in by_title.get((other, title), ())}
        if session.cwd:
            pairs.update(by_folder.get((other, resolved(session.cwd)), ()))
        paired = sorted(pairs, key=lambda pair: (-pair.activity_ms, pair.id))
        rows.append({**summary(session), "matched_tiers": tiers, "excerpt": excerpt,
                     "paired": [summary(pair) for pair in paired]})
    return rows


def _ago(seconds: int) -> str:
    for unit, scale in (("d", 86400), ("h", 3600), ("m", 60), ("s", 1)):
        if seconds >= scale:
            return f"{seconds // scale}{unit} ago"
    return "now"


def _line(value: str) -> str:
    return " ".join("".join(c if c.isprintable() else " " for c in value).split())


def render_counts(row: dict[str, Any]) -> str:
    return _line(" ".join([row["tool"], str(row["count"]), *row["ids"]]))


def render(row: dict[str, Any]) -> str:
    title = _line(row["title"]) or "(untitled)"
    if row.get("name") and row["name"] != row["title"]:
        title = f"{_line(row['name'])} ({title})"
    cwd = _line(row["cwd"]) or "-"
    ids = row["id"]
    if row["tool"] == "claude":
        ids += " " + (row["cli_session_id"] or "-")
    state = "archived" if row["archived"] else "active"
    when = "undated"
    if row["last_activity"]:
        when = row["last_activity"][:16].replace("T", " ") + " " + _ago(row["age_s"])
    tiers = f" [{','.join(row['matched_tiers'])}]" if "matched_tiers" in row else ""
    details = f"{_line(ids)} {_line(row['model']) or '-'} {when} {state}{tiers}"
    # Preserve identifiers. Share the remaining space between title and folder.
    room = 160 - len(details) - len(row["tool"]) - 3
    width = max(14, room - max(12, min(len(cwd), room // 2)))
    if len(title) > width:
        title = title[:width - 1] + "…"
    width = max(12, room - len(title))
    if len(cwd) > width:
        cwd = cwd[:2] + "…" + cwd[-(width - 3):]
    return f"{row['tool']} {title} {details} {cwd}"
