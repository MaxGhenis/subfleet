"""C-23.56. Every store and Logpile response here belongs to this test."""

import builtins
import io
import json
import os
import sqlite3
import subprocess
from contextlib import closing
from datetime import datetime
from pathlib import Path

import pytest

from subfleet import cli, compat
from subfleet.sessions import cli as sessions_cli

BASE = 1_700_000_000_000


class Stores:
    def __init__(self, home, monkeypatch, capsys):
        self.home = home
        self.claude = home / "Application Support" / "session fixture"
        self.codex = home / "codex #fixture?"
        self.codex.mkdir()
        self.db = self.codex / "state_12.sqlite"
        self.binary = home / "fixture tools" / "mock logpile"
        self.capsys = capsys
        self.results = []
        self.calls = []
        monkeypatch.setenv("HOME", str(home))
        monkeypatch.setenv("SUBFLEET_SESSION_STORE", str(self.claude))
        monkeypatch.setenv("SUBFLEET_CODEX_APP_HOME", str(self.codex))
        monkeypatch.setenv("SUBFLEET_LOGPILE", str(self.binary))
        monkeypatch.setattr(cli, "_client", lambda *_: pytest.fail("contacted daemon"))
        monkeypatch.setattr(subprocess, "run", self.logpile)

    def logpile(self, args, **kwargs):
        assert args[0] == str(self.binary)
        self.calls.append((args, kwargs))
        return subprocess.CompletedProcess(args, 0, json.dumps({"results": self.results}))

    def session(self, key, title, account="mock-account", org="mock-org", **extra):
        path = self.claude / account / org / f"local_{key}.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        record = dict(sessionId=key, cliSessionId=f"cli-{key}", title=title, model="mock-claude",
                      lastActivityAt=BASE, createdAt=BASE - 100, sessionSettings={})
        path.write_text(json.dumps({**record, **extra}))
        return path

    def thread(self, key, title, **extra):
        with closing(sqlite3.connect(self.db)) as db:
            db.execute("""CREATE TABLE IF NOT EXISTS threads (
                       id TEXT PRIMARY KEY, title, name, cwd, model, archived, source,
                       updated_at, updated_at_ms, recency_at_ms, first_user_message)""")
            row = dict(id=key, title=title, name=None, cwd=None, model="mock-codex",
                       archived=0, source="vscode", updated_at=BASE // 1000 + 1,
                       updated_at_ms=None, recency_at_ms=None, first_user_message=None)
            row.update(extra)
            db.execute("INSERT INTO threads VALUES (?,?,?,?,?,?,?,?,?,?,?)", tuple(row.values()))
            db.commit()

    def run(self, *args):
        assert compat.dispatch(["sessions", "find", *args], env={}) == 0
        return self.capsys.readouterr()

    def rows(self, *args):
        out, err = self.run(*args, "--json")
        return [json.loads(line) for line in out.splitlines()], err


@pytest.fixture
def stores(tmp_path, monkeypatch, capsys):
    return Stores(tmp_path, monkeypatch, capsys)


def ids(rows):
    return [row["id"] for row in rows]


def test_blue_rose_both_directions_fields_and_human_rows(stores):
    cwd = str(stores.home / "Blue" / "Roses")
    stores.session("flower", "Blue Rose", cwd=cwd)
    stores.thread("thread-flower", "Blue Rose", cwd=cwd)
    rows, err = stores.rows("bLUE", "Rose")
    assert not err
    assert ids(rows) == ["thread-flower", "local_flower"]
    codex, claude = rows
    assert claude["cli_session_id"] == "cli-flower"
    for row, other in ((claude, codex), (codex, claude)):
        assert row["title"] == "Blue Rose"
        assert row["matched_tiers"] == ["title", "folder"]
        assert row["excerpt"] is None
        assert row["cwd"] == "~/Blue/Roses"
        assert row["model"] == "mock-" + row["tool"]
        assert not row["archived"]
        assert ids(row["paired"]) == [other["id"]]
        assert row["paired"][0]["tool"] == other["tool"]
        assert "paired" not in row["paired"][0]
        local = datetime.fromtimestamp(row["last_activity_ms"] / 1000).astimezone()
        assert row["last_activity"] == local.isoformat()
        assert row["age_s"] > 0
    out, err = stores.run("blue", "--tool", "claude", "--limit", "1")
    first, pair = out.splitlines()
    for text in ("claude", "Blue Rose", "local_flower", "cli-flower", "mock-claude", "active",
                 datetime.fromtimestamp(BASE / 1000).strftime("%Y-%m-%d %H:%M"),
                 "ago", "~/Blue/Roses", "title,folder"):
        assert text in first
    assert len(first) <= 160
    assert pair.startswith("  ") and "thread-flower" in pair and "codex" in pair


def test_title_alone_normalized_pair_and_nonmatching_resolved_folder(stores):
    project = stores.home / "Application Support" / "project"
    project.mkdir(parents=True)
    alias = stores.home / "alias"
    alias.symlink_to(project, target_is_directory=True)
    stores.session("project", "Commenda planning", originCwd=str(project))
    stores.thread("via-title", "other", name="   COMMENDA   Planning  ")
    stores.thread("via-folder", "Unrelated", cwd=str(alias))
    stores.thread("nested", "Unrelated", cwd=str(project / "nested"))
    stores.thread("decoy", "Unrelated", first_user_message="Commenda")
    rows, _ = stores.rows("commenda")
    assert set(ids(rows)) == {"local_project", "via-title"}
    assert "COMMENDA Planning" in stores.run("commenda", "--tool", "codex").out.splitlines()[0]
    for row in rows:
        assert row["matched_tiers"] == ["title"]
    rows, _ = stores.rows("COMMENDA", "--tool", "claude", "--limit", "1")
    assert ids(rows) == ["local_project"]
    assert set(ids(rows[0]["paired"])) == {"via-folder", "via-title"}
    assert ids(stores.rows("AppLicaTion Sup", "--tool", "claude")[0]) == ["local_project"]
    assert stores.rows("plicati")[0] == []


def test_archives_and_source_filters_apply_to_results_and_pairs(stores):
    stores.session("past", "Flag", isArchived=True)
    stores.session("now", "Flag")
    stores.thread("old", "Flag", archived=1)
    stores.thread("app", "Flag")
    stores.thread("run", "Flag", source="exec")
    stores.thread("child", "Flag", source='{"subagent":{"fixture":true}}')
    rows, _ = stores.rows("Flag")
    assert {r["id"]: r["archived"] for r in rows} == {
        "local_past": True, "local_now": False, "old": True, "app": False}
    assert "archived" in stores.run("Flag", "--archived").out
    assert set(ids(stores.rows("Flag", "--archived")[0])) == {"local_past", "old"}
    rows, _ = stores.rows("flag", "--no-archived")
    assert ids(rows) == ["app", "local_now"]
    assert ids(rows[0]["paired"]) == ["local_now"]
    assert ids(rows[1]["paired"]) == ["app"]
    assert set(ids(stores.rows("flag", "--tool", "codex", "--all")[0])) == {"app", "old", "run", "child"}


def test_mirror_activity_beats_mtime_fallback_and_parse_once(stores, monkeypatch):
    older = stores.session("repeat", "copy stale", lastActivityAt=BASE)
    winner = stores.session("repeat", "copy winner", "another", lastActivityAt=BASE + 1)
    os.utime(winner, (10, 10))
    os.utime(older, (20, 20))
    for index in range(8):
        copied = stores.session("repeat", "copy stale", "another", f"org-{index}", lastActivityAt=BASE)
        os.utime(copied, (20, 20))
    opened = []
    os_open = os.open

    def count_copies(path, *args, **kwargs):
        if Path(path).name == "local_repeat.json":
            opened.append(path)
        return os_open(path, *args, **kwargs)

    monkeypatch.setattr(os, "open", count_copies)
    early = stores.session("fallback", "copy first", lastActivityAt=None)
    late = stores.session("fallback", "copy last", "another", lastActivityAt=None)
    os.utime(early, (10, 10))
    os.utime(late, (20, 20))
    decoded = []
    loads = json.loads

    def count_records(raw, *args, **kwargs):
        data = loads(raw, *args, **kwargs)
        if isinstance(data, dict) and "sessionId" in data:
            decoded.append(data["title"])
        return data

    monkeypatch.setattr(json, "loads", count_records)
    rows, _ = stores.rows("copy")
    assert [r["title"] for r in rows] == ["copy winner", "copy last"]
    assert sorted(decoded) == ["copy last", "copy winner"]
    assert len(opened) == 2  # one probe for each distinct save, including the winning record


def test_ranking_all_words_then_recency_per_tier_and_stable_limit(stores):
    stores.session("full", "Blue Rose", cwd=str(stores.home / "rose"), lastActivityAt=BASE - 20)
    stores.session("partial", "blue", lastActivityAt=BASE + 90)
    stores.thread("both", "Rose Blue", updated_at_ms=BASE - 50, recency_at_ms=BASE - 10)
    stores.thread("folder-all", "other", cwd=str(stores.home / "Blue" / "Roses"), updated_at_ms=BASE)
    stores.thread("folder-some", "other", cwd=str(stores.home / "roses"))
    stores.thread("text-all", "other", updated_at_ms=BASE + 5000)
    stores.thread("text-some", "other", updated_at_ms=BASE + 6000)
    stores.thread("text-split", "other", updated_at_ms=BASE + 4000)
    stores.results = [{"session_id": "cli-full", "excerpt": "BLUE"},
                      {"session_id": "text-some", "excerpt": "rose"},
                      {"session_id": "text-split", "excerpt": "rose"},
                      {"session_id": "text-split", "excerpt": "blue"},
                      {"session_id": "text-all", "excerpt": "blue .. rOSE"}]
    rows, _ = stores.rows("blue", "rose")
    assert ids(rows) == ["both", "local_full", "local_partial", "folder-all",
                         "folder-some", "text-all", "text-split", "text-some"]
    assert rows[1]["matched_tiers"] == ["title", "folder", "text"]
    assert rows[1]["excerpt"] == "BLUE"
    assert ids(stores.rows("blue", "rose", "--limit", "2")[0]) == ids(rows[:2])


def test_text_only_join_command_and_excerpts(stores):
    stores.session("a", "Different")
    stores.session("b", "Nothing")
    stores.thread("thread-a", "Another")
    stores.results = [{"session_id": key, "excerpt": text} for key, text in [
        ("cli-a", "Iris & orchid"), ("thread-a", "an iris & orchid"),
        ("thread-a", "partial"), ("local_b", "wrong id"), ("absent", "wrong store")]]
    rows, err = stores.rows("iris", "&", "orchid", "--limit", "7")
    assert not err
    assert ids(rows) == ["thread-a", "local_a"]
    assert all(r["matched_tiers"] == ["text"] and r["paired"] == [] for r in rows)
    assert [r["excerpt"] for r in rows] == ["an iris & orchid", "Iris & orchid"]
    (args, options), = stores.calls
    assert args == [str(stores.binary), "search", "--backend", "local", "--json",
                    "--limit", "7", "iris & orchid"]
    assert not options.get("shell") and options["timeout"] == 20 and options["check"]


@pytest.mark.parametrize("error,reason", [(FileNotFoundError(), "missing"),
                                          (subprocess.TimeoutExpired("fixture", 20), "timed out"),
                                          (subprocess.CalledProcessError(1, "fixture"), "failed")])
def test_logpile_outages_keep_other_tiers(stores, monkeypatch, error, reason):
    stores.session("keep", "Commenda")
    stores.thread("folder", "Different", cwd=str(stores.home / "Commenda"))

    def unavailable(*args, **kwargs):
        raise error

    monkeypatch.setattr(subprocess, "run", unavailable)
    rows, err = stores.rows("Commenda")
    assert ids(rows) == ["local_keep", "folder"]
    assert len(err.splitlines()) == 1 and "text tier skipped" in err and reason in err


def test_missing_database_and_bad_records_leave_readable_sessions(stores):
    stores.session("ok", "Commenda")
    stores.session("bad", "Commenda").write_bytes(b'{"broken":')
    stores.session("huge", "Commenda", enabledMcpTools=["x" * (1024 * 1024)])
    rows, err = stores.rows("Commenda")
    assert ids(rows) == ["local_ok"]
    assert "skipped 1 unreadable or malformed Claude" in err
    assert "skipped 1 unreadable or oversized Claude" in err
    assert err.count("Codex database missing") == 1
    assert not list(stores.codex.iterdir())


def test_highest_numeric_database_optional_columns_and_unreadable(stores):
    stores.session("ok", "Fixture")
    (stores.codex / "state_9.sqlite").write_bytes(b"unused")
    with closing(sqlite3.connect(stores.db)) as db:
        db.execute("CREATE TABLE threads (id, name, created_at)")
        db.execute("INSERT INTO threads VALUES ('thin', 'Fixture', ?)", (BASE // 1000 + 5,))
        db.commit()
    rows, err = stores.rows("Fixture")
    assert ids(rows) == ["thin", "local_ok"] and not err
    assert rows[0]["title"] == "Fixture" and rows[0]["last_activity_ms"] == BASE + 5000
    (stores.codex / "state_13.sqlite").write_bytes(b"invalid database")
    rows, err = stores.rows("Fixture")
    assert ids(rows) == ["local_ok"]
    assert len(err.splitlines()) == 1 and "unreadable" in err


def test_locked_database_is_one_diagnostic_and_no_loss_of_claude(stores, monkeypatch):
    stores.session("keep", "Commenda")
    stores.thread("busy", "Commenda")

    def locked(*args, **kwargs):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(sqlite3, "connect", locked)
    rows, err = stores.rows("Commenda")
    assert ids(rows) == ["local_keep"]
    assert len(err.splitlines()) == 1 and "locked" in err


def test_standalone_entry_help_and_usage(stores):
    stores.session("only", "Unique")
    assert sessions_cli.main(["find", "Unique", "--json"]) == 0
    assert json.loads(stores.capsys.readouterr().out)["id"] == "local_only"
    assert "30 minutes old" in " ".join(stores.run("--help").out.split())
    assert sessions_cli.main(["find", "Unique", "--limit", "0"]) != 0
    assert sessions_cli.main(["find", "Unique", "--archived", "--no-archived"]) != 0


@pytest.mark.parametrize("active", [False, True], ids=["checkpointed", "live-wal"])
def test_no_writable_opens_new_files_or_changed_mtimes(stores, monkeypatch, active):
    """Check native SQLite's connection too. Its opens bypass Python's open()."""
    record = stores.session("readonly", "Fixture")
    stores.thread("checkpoint", "Fixture")
    with closing(sqlite3.connect(stores.db)) as writer:
        assert writer.execute("PRAGMA journal_mode=WAL").fetchone()[0] == "wal"
        if active:
            writer.execute("INSERT INTO threads(id,title,source) VALUES ('in-wal','Fixture','vscode')")
            writer.commit()
            writer.execute("INSERT INTO threads(id,title,source) VALUES ('uncommitted','Fixture','vscode')")
        else:
            writer.close()

        def snapshot():
            return {p: (p.stat().st_mtime_ns, p.stat().st_size) for p in stores.home.rglob("*")}

        before = snapshot()
        seen, sql = [], []
        connect = sqlite3.connect

        def read_connection(database, **kwargs):
            assert kwargs["uri"] and database == stores.db.as_uri() + "?mode=ro&immutable=1"
            db = connect(database, **kwargs)
            db.set_trace_callback(sql.append)
            return db

        def watch(opener, descriptor=False):
            def checked(path, mode="r", *args, **kwargs):
                if not isinstance(path, int) and Path(path).is_relative_to(stores.home):
                    seen.append(Path(path))
                    if descriptor:
                        assert not mode & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND)
                    else:
                        assert not set(mode).intersection("wax+")
                return opener(path, mode, *args, **kwargs)
            return checked

        with monkeypatch.context() as patch:
            patch.setattr(os, "open", watch(os.open, descriptor=True))
            patch.setattr(io, "open", watch(io.open))
            patch.setattr(builtins, "open", watch(builtins.open))
            patch.setattr(sqlite3, "connect", read_connection)
            rows, err = stores.rows("Fixture")
        assert not err
        expected = {"local_readonly", "checkpoint"}
        if active:
            expected.add("in-wal")
        assert set(ids(rows)) == expected
        assert snapshot() == before
        assert record in seen and stores.db in seen
        assert set(seen) <= {record, stores.db, Path(str(stores.db) + "-wal")}
        assert sql[0] == "PRAGMA query_only=ON"
        assert any("FROM threads" in statement for statement in sql)
        assert not any("first_user_message" in statement for statement in sql)
