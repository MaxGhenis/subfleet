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
from dataclasses import dataclass
from datetime import datetime
from functools import cache
from pathlib import Path
from typing import Any

from ..home_paths import codex_app_home, home_path
from ..launch_env import build_environment
from ..state_files import read_state
from . import mirror, transcripts
from .find_sqlite import read_only

Note = Callable[[str], None]
RECORD_LIMIT = 1024 * 1024
LOGPILE_TIMEOUT = 20
_ACTIVITY = re.compile(rb'"lastActivityAt"\s*:\s*([0-9]{1,15})(?=[,}\s.])')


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


def _text(value: Any) -> str:
    return value if isinstance(value, str) else ""


def _timestamp(value: Any) -> int:
    # Keep malformed values out of the local time conversion.
    return int(value) if type(value) in (int, float) and 0 < value < 253402214400000 else 0


def _versions(base: Path, note: Note) -> dict[str, dict[tuple[int, int], list[Path]]]:
    """Keep directory references, not a Path per copy across the whole mirror."""
    groups = defaultdict(dict)
    skipped = 0

    def entries(folder: Path) -> Iterator[os.DirEntry]:
        nonlocal skipped
        try:
            with os.scandir(folder) as listing:
                yield from listing
        except FileNotFoundError:
            pass
        except OSError:
            skipped += 1

    def directories(folder: Path) -> Iterator[Path]:
        nonlocal skipped
        for entry in entries(folder):
            try:
                if entry.is_dir(follow_symlinks=False):
                    yield Path(entry.path)
            except OSError:
                skipped += 1

    for account in directories(base):
        for org in directories(account):
            for entry in entries(org):
                if not (entry.name.startswith("local_") and entry.name.endswith(".json")):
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
                groups[entry.name].setdefault(key, []).append(org)
    if skipped:
        note(f"subfleet sessions find: skipped {skipped} unreadable or oversized Claude entries")
    return groups


def _probe(path: Path) -> tuple[int, bytes | None]:
    """Compare divergent saves, keeping a small record if we already read it."""
    with transcripts.open_regular(path, follow_symlinks=False) as stream:
        prefix = stream.read(4096)
        stamp = _ACTIVITY.search(prefix)
        if not stamp and len(prefix) == 4096:
            stamp = _ACTIVITY.search(prefix + stream.read(RECORD_LIMIT - len(prefix)))
    return (int(stamp[1]) if stamp else 0, prefix if len(prefix) < 4096 else None)


def _claude(note: Note) -> Iterator[Session]:
    skipped = 0
    for name, versions in _versions(mirror.store_dir(), note).items():
        ranked = []
        for (mtime, _size), folders in versions.items():
            # Most sessions have just one version. Only compare the embedded
            # timestamp if the mirror and app disagree on file metadata.
            for folder in folders:
                path = folder / name
                try:
                    if len(versions) > 1:
                        activity, raw = _probe(path)
                    else:
                        activity, raw = 0, read_state(path, limit=RECORD_LIMIT)
                except OSError:
                    skipped += 1
                    continue
                ranked.append((activity, mtime, path, raw))
                break
        for _, mtime, path, raw in sorted(ranked, key=lambda item: item[:2], reverse=True):
            try:
                data = json.loads(raw if raw is not None else read_state(path, limit=RECORD_LIMIT))
                if not isinstance(data, dict) or not data:
                    raise ValueError("expected session object")
            except (OSError, ValueError, RecursionError):
                skipped += 1
                continue
            yield Session(
                "claude", name[:-5], _text(data.get("title")),
                _text(data.get("cwd")) or _text(data.get("originCwd")),
                _text(data.get("model")),
                _timestamp(data.get("lastActivityAt")) or _timestamp(data.get("createdAt"))
                or _timestamp(mtime // 1_000_000),
                bool(data.get("isArchived")), cli_session_id=_text(data.get("cliSessionId")))
            break
    if skipped:
        note(f"subfleet sessions find: skipped {skipped} unreadable or malformed Claude records")


_THREAD_FIELDS = ("id", "title", "name", "cwd", "model", "archived", "source",
                  "recency_at_ms", "updated_at_ms", "updated_at", "created_at_ms", "created_at")


def _codex(include_all: bool, note: Note) -> list[Session]:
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
            for values in db.execute("SELECT " + ", ".join(selected) + " FROM threads"):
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
    except FileNotFoundError:
        note("subfleet sessions find: Codex database missing")
    except (OSError, sqlite3.Error, ValueError) as exc:
        detail = " ".join(str(exc).split())
        note(f"subfleet sessions find: Codex database locked or unreadable ({detail})")
        return []
    return result


def _logpile(words: list[str], limit: int, note: Note) -> dict[str, list[str]]:
    binary = home_path("SUBFLEET_LOGPILE", lambda: Path.home() / "logpile/.venv/bin/logpile",
                       expand_override=True)
    command = [str(binary), "search", "--backend", "local", "--json", "--limit", str(limit),
               " ".join(words)]
    try:
        done = subprocess.run(command, capture_output=True, timeout=LOGPILE_TIMEOUT, check=True,
                              env=build_environment({"PYTHONDONTWRITEBYTECODE": "1"}))
        data = json.loads(done.stdout)
        if not isinstance(data, dict) or not isinstance(data.get("results"), list):
            raise ValueError("missing results")
        hits = defaultdict(list)
        for item in data["results"]:
            if isinstance(item, dict) and (key := _text(item.get("session_id"))):
                hits[key].append(_text(item.get("excerpt")))
        return hits
    except subprocess.TimeoutExpired:
        reason = "timed out"
    except FileNotFoundError:
        reason = "missing"
    except (OSError, subprocess.CalledProcessError, ValueError, RecursionError):
        reason = "failed"
    note(f"subfleet sessions find: Logpile {reason}, text tier skipped")
    return {}


def _match(session: Session, words: set[str], hits: dict[str, list[str]]) -> tuple[dict[str, bool], str | None]:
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
    key = session.cli_session_id if session.tool == "claude" else session.id
    excerpt = None
    if key in hits:
        # Logpile may clip a word out of a snippet. Its session id still
        # establishes a hit. Prefer a snippet showing the entire query.
        covered = set()
        most = -1
        for text in hits[key]:
            folded = text.casefold()
            present = {word for word in words if word in folded}
            covered.update(present)
            if len(present) > most:
                excerpt = text
                most = len(present)
        tiers["text"] = len(words) == 1 or covered == words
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
           include_all: bool, limit: int, note: Note) -> list[dict[str, Any]]:
    sessions = [*_claude(note), *_codex(include_all, note)]
    hits = _logpile(words, limit, note)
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

    now, home = int(time.time()), str(Path.home())

    @cache
    def summary(session: Session) -> dict[str, Any]:
        return _summary(session, home, now)

    rows = []
    for _, session, tiers, excerpt in sorted(ranked, key=lambda match: match[0])[:limit]:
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
