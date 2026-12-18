"""C-23.56. Every store and Logpile response here belongs to this test."""

import builtins
import io
import json
import os
import sqlite3
import struct
import subprocess
from contextlib import closing
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from subfleet import cli, compat
from subfleet.home_paths import PersonalPathRefused
from subfleet.launch_env import credential_vendors
from subfleet.sessions import cli as sessions_cli
from subfleet.sessions import find, find_sqlite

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
        self.results = {}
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
        limit = int(args[args.index("--limit") + 1])
        hits = self.results.get(args[-1].casefold(), [])
        return subprocess.CompletedProcess(args, 0, json.dumps({"results": hits[:limit]}))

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
        out, err = self.run("--json", *args)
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


def test_exclude_prefixes_skip_files_rows_text_and_pairs(stores, monkeypatch):
    stores.session("keep", "Fixture")
    stores.thread("keep-thread", "Fixture")
    for account in ("first", "second"):
        stores.session("omit-one", "Fixture", account)
        stores.session("omit-two", "Fixture", account)
        stores.session("hidden", "Fixture", account)
    stores.session("other", "Fixture", cliSessionId="alternate-cli-id")
    stores.thread("bad-thread", "Fixture")
    stores.thread("bad-text", "Unrelated")
    with closing(sqlite3.connect(stores.db)) as writer:
        # Fetching the excluded row's title would fail decoding and lose keep-thread.
        writer.execute("UPDATE threads SET title=CAST(x'ff' AS TEXT) WHERE id='bad-thread'")
        writer.commit()
    stores.results["fixture"] = [
        {"session_id": key, "excerpt": "private"} for key in
        ("cli-omit-one", "cli-hidden", "alternate-cli-id", "bad-thread", "bad-text")
    ]
    stores.results["fixture"].append({"session_id": "cli-keep", "excerpt": "visible"})
    original = os.open

    def guard(path, *args, **kwargs):
        if Path(path).name in {"local_omit-one.json", "local_omit-two.json", "local_hidden.json"}:
            pytest.fail(f"opened excluded record {path}")
        return original(path, *args, **kwargs)

    match = find._match

    def check_hits(session, words, hits):
        assert set(hits) == {"cli-keep"}
        return match(session, words, hits)

    monkeypatch.setattr(os, "open", guard)
    monkeypatch.setattr(find, "_match", check_hits)
    rows, err = stores.rows("Fixture", "--exclude", "omit-", "--exclude", "local_hid",
                           "--exclude", "alternate-cli", "--exclude", "bad-")
    assert not err
    assert ids(rows) == ["keep-thread", "local_keep"]
    assert [ids(row["paired"]) for row in rows] == [["local_keep"], ["keep-thread"]]
    assert rows[0]["matched_tiers"] == ["title"] and rows[0]["excerpt"] is None
    assert rows[1]["matched_tiers"] == ["title", "text"] and rows[1]["excerpt"] == "visible"


def test_count_only_shows_direct_ids_without_session_details(stores):
    folder = str(stores.home / "private-folder")
    stores.session("first", "Private title", cwd=folder)
    stores.thread("paired-only", "Private title", cwd=folder)
    stores.thread("direct", "Private title", cwd=folder)
    stores.results["needle"] = [{"session_id": key, "excerpt": "private excerpt"}
                                for key in ("cli-first", "direct")]
    out, err = stores.run("needle", "--count-only")
    assert not err
    assert out.splitlines() == ["claude 1 local_first", "codex 1 direct"]
    rows, err = stores.rows("needle", "--count-only", "--limit", "1")
    assert not err
    assert rows == [{"tool": "claude", "count": 0, "ids": []},
                    {"tool": "codex", "count": 1, "ids": ["direct"]}]
    assert stores.run("needle", "--count-only", "--exclude", "dir", "--tool", "codex").out == (
        "claude 0\ncodex 0\n")


def test_mirror_activity_beats_mtime_fallback_and_parse_once_per_version(stores, monkeypatch):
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
    assert sorted(decoded) == ["copy first", "copy last", "copy stale", "copy winner"]
    assert len(opened) == 2  # one read per distinct save


def test_only_top_level_activity_orders_divergent_saves(stores):
    older = stores.session("same", "Fixture stale")
    older.write_text(json.dumps({"sessionSettings": {"lastActivityAt": BASE + 500},
                                 "title": "Fixture stale", "lastActivityAt": BASE}))
    newer = stores.session("same", "Fixture winner", "other", lastActivityAt=BASE + 1)
    os.utime(older, (20, 20))
    os.utime(newer, (10, 10))
    assert [row["title"] for row in stores.rows("Fixture")[0]] == ["Fixture winner"]


def test_bad_first_mirror_tries_sibling_with_identical_metadata(stores, monkeypatch):
    bad = stores.session("same", "Fixture winner", "a")
    good = stores.session("same", "Fixture winner", "b")
    bad.write_bytes(b"!" + good.read_bytes()[1:])
    for copy in (bad, good):
        os.utime(copy, (20, 20))
    stores.session("same", "Fixture stale", "c", lastActivityAt=BASE - 1)
    inventory = find._versions

    def bad_first(root, note, exclude):
        versions = inventory(root, note, exclude)
        for copies in versions[good.name].values():
            copies.sort(key=lambda folder: folder[0].name)
        return versions

    monkeypatch.setattr(find, "_versions", bad_first)
    rows, err = stores.rows("Fixture")
    assert [row["title"] for row in rows] == ["Fixture winner"]
    assert "skipped 1 unreadable or malformed Claude" in err


@pytest.mark.parametrize("root", ["missing", "symlink", "unreadable"])
def test_unavailable_claude_store_reported_once(stores, monkeypatch, root):
    stores.thread("keep", "Fixture")
    if root == "symlink":
        stores.session("outside", "Fixture")
        target = stores.claude.rename(stores.home / "outside")
        stores.claude.symlink_to(target, target_is_directory=True)
    elif root == "unreadable":
        stores.claude.mkdir(parents=True)
        scan = os.scandir

        def denied(path):
            if isinstance(path, int):
                raise PermissionError
            return scan(path)

        monkeypatch.setattr(os, "scandir", denied)
    rows, err = stores.rows("Fixture")
    assert ids(rows) == ["keep"]
    assert err == "subfleet sessions find: Claude session store missing\n"


@pytest.mark.parametrize("change", ["account", "org", "symlink", "vanished", "record-link", "oversize"])
def test_replacement_or_growth_after_inventory(stores, monkeypatch, change):
    record = stores.session("changing", "Fixture original")
    stores.thread("keep", "Fixture")
    inventory = find._versions

    def replace(root, note, exclude):
        versions = inventory(root, note, exclude)
        org = record.parent
        if change == "account":
            # Preserve even the org inode. The parent itself must be checked.
            moved = org.parent.rename(stores.home / "moved")
            org.parent.mkdir()
            (moved / org.name).rename(org)
        elif change == "oversize":
            record.write_bytes(record.read_bytes() + b" " * find.RECORD_LIMIT)
        elif change == "record-link":
            record.symlink_to(record.rename(stores.home / "outside.json"))
        else:
            moved = org.rename(stores.home / "moved")
            if change == "org":
                stores.session("changing", "Fixture replacement")
            elif change == "symlink":
                org.symlink_to(moved, target_is_directory=True)
        return versions

    monkeypatch.setattr(find, "_versions", replace)
    rows, err = stores.rows("Fixture")
    assert ids(rows) == ["keep"]
    assert "skipped 1 unreadable" in err and "store missing" not in err


def test_ranking_all_words_then_recency_per_tier_and_stable_limit(stores):
    stores.session("full", "Blue Rose", cwd=str(stores.home / "rose"), lastActivityAt=BASE - 20)
    stores.session("partial", "blue", lastActivityAt=BASE + 90)
    stores.thread("both", "Rose Blue", updated_at_ms=BASE - 50, recency_at_ms=BASE - 10)
    stores.thread("folder-all", "other", cwd=str(stores.home / "Blue" / "Roses"), updated_at_ms=BASE)
    stores.thread("folder-some", "other", cwd=str(stores.home / "roses"))
    stores.thread("text-all", "other", updated_at_ms=BASE + 5000)
    stores.thread("text-some", "other", updated_at_ms=BASE + 6000)
    stores.thread("text-split", "other", updated_at_ms=BASE + 4000)
    stores.results = {
        "blue": [{"session_id": "cli-full", "excerpt": "BLUE"},
                 {"session_id": "text-split", "excerpt": "clipped"},
                 {"session_id": "text-all", "excerpt": "rose then blue"}],
        "rose": [{"session_id": "text-some", "excerpt": "blue rose"},
                 {"session_id": "text-some", "excerpt": "duplicate"},
                 {"session_id": "text-split", "excerpt": "elsewhere"},
                 {"session_id": "text-all", "excerpt": "rose then blue"}],
    }
    rows, _ = stores.rows("blue", "rose")
    assert ids(rows) == ["both", "local_full", "local_partial", "folder-all",
                         "folder-some", "text-all", "text-split", "text-some"]
    assert rows[1]["matched_tiers"] == ["title", "folder", "text"]
    assert rows[1]["excerpt"] == "BLUE"
    assert ids(stores.rows("blue", "rose", "--limit", "2")[0]) == ids(rows[:2])


def test_text_only_join_command_and_excerpts(stores, monkeypatch):
    for name in ("CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_API_KEY", "OPENAI_API_KEY", "CODEX_API_KEY"):
        monkeypatch.setenv(name, "fixture-only")
    stores.session("a", "Different")
    stores.session("b", "Nothing")
    stores.thread("thread-a", "Another")
    hits = [{"session_id": key, "excerpt": text} for key, text in [
        ("cli-a", "Iris & orchid"), ("thread-a", "an iris & orchid"),
        ("thread-a", "partial"), ("local_b", "wrong id"), ("absent", "wrong store")]]
    stores.results = dict.fromkeys(("iris", "&", "orchid"), hits)
    rows, err = stores.rows("iris", "&", "IRIS", "orchid", "--limit", "7")
    assert not err
    assert ids(rows) == ["thread-a", "local_a"]
    assert all(r["matched_tiers"] == ["text"] and r["paired"] == [] for r in rows)
    assert [r["excerpt"] for r in rows] == ["an iris & orchid", "Iris & orchid"]
    assert len(stores.calls) == 3
    for (args, options), word in zip(stores.calls, ("iris", "&", "orchid")):
        assert args == [str(stores.binary), "search", "--backend", "local", "--json",
                        "--limit", "200", "--", word]
        assert not options.get("shell") and 0 < options["timeout"] <= 20 and options["check"]
        assert options["env"]["PYTHONDONTWRITEBYTECODE"] == "1"
        assert not any(credential_vendors(name) for name in options["env"])


def test_text_limit_applies_after_join_filter_dedup_and_rank(stores):
    stores.thread("other-tool", "Different")
    stores.session("past", "Different", isArchived=True)
    stores.session("early", "Different")
    stores.session("late", "Different", lastActivityAt=BASE + 1)
    stores.results["iris"] = [{"session_id": key, "excerpt": "iris"} for key in
                              ("other-tool", "absent", "cli-past", "cli-early", "cli-early", "cli-late")]
    rows, err = stores.rows("iris", "--tool", "claude", "--no-archived", "--limit", "1")
    assert not err and ids(rows) == ["local_late"]
    assert stores.calls[0][0][-3] == "200"
    rows, _ = stores.rows("iris", "--tool", "claude", "--no-archived", "--limit", "30")
    assert ids(rows) == ["local_late", "local_early"]
    assert stores.calls[1][0][-3] == "300"


def test_literal_leading_dash_word(stores):
    stores.session("flag", "Different")
    stores.thread("other", "Different")
    stores.results["--help"] = [{"session_id": "cli-flag", "excerpt": "literal --help"}]
    rows, err = stores.rows("--", "--help")
    assert not err and ids(rows) == ["local_flag"]
    assert stores.calls[0][0][-2:] == ["--", "--help"]


def test_logpile_word_cap_and_shared_deadline(stores, monkeypatch):
    stores.session("keep", "ninth")
    stores.thread("other", "Different")
    words = "one two three four five six seven eight ninth".split()
    clock = iter(range(9))
    monkeypatch.setattr(find, "time", SimpleNamespace(monotonic=clock.__next__, time=lambda: 0))
    rows, err = stores.rows(*words)
    assert not err and ids(rows) == ["local_keep"]
    assert [args[-1] for args, _ in stores.calls] == words[:8]
    assert [options["timeout"] for _, options in stores.calls] == list(range(19, 11, -1))

    stores.calls.clear()
    stores.results["one"] = [{"session_id": "other", "excerpt": "one"}]
    clock = iter([0, 0, 20])
    monkeypatch.setattr(find.time, "monotonic", clock.__next__)
    rows, err = stores.rows(*words)
    assert ids(rows) == ["local_keep"] and "Logpile timed out" in err
    assert len(stores.calls) == 1


@pytest.mark.parametrize("error", [RuntimeError, KeyError, PersonalPathRefused])
def test_logpile_path_expansion_and_guard(stores, monkeypatch, error):
    stores.session("keep", "Fixture")
    stores.thread("folder", "Other", cwd=str(stores.home / "Fixture"))
    home_path = find.home_path

    def resolve(variable, *args, **kwargs):
        if variable == "SUBFLEET_LOGPILE":
            raise error("fixture expansion error")
        return home_path(variable, *args, **kwargs)

    monkeypatch.setattr(find, "home_path", resolve)
    if error is PersonalPathRefused:
        with pytest.raises(PersonalPathRefused):
            find._logpile(["Fixture"], 1, pytest.fail)
    else:
        rows, err = stores.rows("Fixture")
        assert ids(rows) == ["local_keep", "folder"]
        assert err == "subfleet sessions find: Logpile missing, text tier skipped\n"
    assert not stores.calls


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
    assert err == "subfleet sessions find: Codex database locked or unreadable\n"


def test_all_notes_use_printable_filter_and_omit_decode_errors(stores, monkeypatch):
    # Invalid UTF-8 makes SQLite's text decoder report the offending title.
    stores.thread("bad-text", "Fixture")
    with closing(sqlite3.connect(stores.db)) as writer:
        writer.execute("UPDATE threads SET title=CAST(? AS TEXT)", (b"private\x1b[2J\xff",))
        writer.commit()
    filtered = []
    line = find._line

    def record_filter(text):
        filtered.append(text)
        return line(text)

    monkeypatch.setattr(find, "_line", record_filter)
    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: SimpleNamespace(stdout=b'{"private\x1b'))
    rows, err = stores.rows("Fixture")
    assert not rows
    assert err.splitlines() == filtered == [
        "subfleet sessions find: Claude session store missing",
        "subfleet sessions find: Codex database locked or unreadable",
        "subfleet sessions find: Logpile failed, text tier skipped",
    ]


def test_standalone_entry_help_and_usage(stores):
    stores.session("only", "Unique")
    assert sessions_cli.main(["find", "Unique", "--json"]) == 0
    assert json.loads(stores.capsys.readouterr().out)["id"] == "local_only"
    help_text = " ".join(stores.run("--help").out.split())
    assert "30 minutes old" in help_text and "per word" in help_text
    assert "--exclude ID" in help_text and "--count-only" in help_text
    assert sessions_cli.main(["find", "Unique", "--exclude", ""]) != 0
    assert sessions_cli.main(["find", "Unique", "--limit", "0"]) != 0
    assert sessions_cli.main(["find", "Unique", "--archived", "--no-archived"]) != 0


def snapshot(folder):
    return {p: (p.stat().st_mtime_ns, p.stat().st_size) for p in folder.rglob("*")}


@pytest.mark.parametrize("mode", ["rollback", "checkpointed", "live-wal"])
def test_no_writable_opens_new_files_or_changed_mtimes(stores, monkeypatch, mode):
    """Check native SQLite's connection too. Its opens bypass Python's open()."""
    record = stores.session("readonly", "Fixture")
    stores.thread("checkpoint", "Fixture")
    with closing(sqlite3.connect(stores.db)) as writer:
        if mode == "rollback":
            assert writer.execute("PRAGMA journal_mode=DELETE").fetchone()[0] == "delete"
        else:
            assert writer.execute("PRAGMA journal_mode=WAL").fetchone()[0] == "wal"
        if mode == "live-wal":
            writer.execute("INSERT INTO threads(id,title,source) VALUES ('in-wal','Fixture','vscode')")
            writer.commit()
        else:
            writer.close()

        before = snapshot(stores.home)
        seen, sql = [], []
        connect = sqlite3.connect

        def read_connection(database, **kwargs):
            assert database == ":memory:"
            db = connect(database, **kwargs)
            db.set_trace_callback(sql.append)
            return db

        def watch(opener, descriptor=False):
            def checked(path, mode="r", *args, **kwargs):
                relative = kwargs.get("dir_fd") is not None
                if relative or (not isinstance(path, int) and Path(path).is_relative_to(stores.home)):
                    seen.append(Path(path))
                    if descriptor:
                        assert mode & os.O_NOFOLLOW
                        if Path(path) in (stores.claude, Path("mock-account"), Path("mock-org")):
                            assert mode & os.O_DIRECTORY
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
        if mode == "live-wal":
            expected.add("in-wal")
        assert set(ids(rows)) == expected
        assert snapshot(stores.home) == before
        assert seen.count(stores.claude) == 1
        required = {stores.claude, Path("mock-account"), Path("mock-org"), Path(record.name), stores.db}
        assert required <= set(seen) <= required | {Path(str(stores.db) + "-wal")}
        assert "PRAGMA query_only=ON" in sql
        assert any("FROM threads" in statement for statement in sql)
        assert not any("first_user_message" in statement for statement in sql)


@pytest.mark.parametrize("sidecar", ["hot-journal", "empty-journal", "empty-main"])
def test_rollback_journal_and_empty_main_leave_side_files_intact(stores, monkeypatch, sidecar):
    stores.session("keep", "Fixture")
    stores.thread("checkpoint", "Fixture")
    if sidecar == "empty-main":
        stores.db.write_bytes(b"")
        Path(str(stores.db) + "-wal").write_bytes(b"fixture WAL to preserve")
    else:
        Path(str(stores.db) + "-journal").write_bytes(b"pending" if sidecar == "hot-journal" else b"")
    connect = sqlite3.connect

    def only_memory(database, **kwargs):
        assert database == ":memory:"
        return connect(database, **kwargs)

    monkeypatch.setattr(sqlite3, "connect", only_memory)
    before = snapshot(stores.codex)
    rows, err = stores.rows("Fixture")
    assert snapshot(stores.codex) == before
    if sidecar == "empty-journal":
        assert not err and ids(rows) == ["checkpoint", "local_keep"]
    else:
        assert ids(rows) == ["local_keep"] and len(err.splitlines()) == 1
        if sidecar == "hot-journal":
            assert "Codex database busy" in err


@pytest.mark.parametrize("failure", ["no-deserialize", "memory", "deserialize-memory"])
def test_snapshot_unavailable_does_not_fall_back_to_file(stores, monkeypatch, failure):
    stores.session("keep", "Fixture")
    stores.thread("unavailable", "Fixture")
    if failure == "no-deserialize":
        def unsupported(database, **kwargs):
            assert database == ":memory:"
            return SimpleNamespace(close=lambda: None)

        monkeypatch.setattr(sqlite3, "connect", unsupported)
    else:
        def allocation_error(*args):
            raise MemoryError

        if failure == "memory":
            monkeypatch.setattr(find_sqlite, "_snapshot", allocation_error)
        else:
            def exhausted(database, **kwargs):
                assert database == ":memory:"
                return SimpleNamespace(deserialize=allocation_error, close=lambda: None)

            monkeypatch.setattr(sqlite3, "connect", exhausted)
    rows, err = stores.rows("Fixture")
    assert ids(rows) == ["local_keep"]
    reason = "SQLite deserialize unsupported" if failure == "no-deserialize" else "insufficient memory"
    assert err == f"subfleet sessions find: Codex database unavailable, {reason}\n"


def write_wal(stores, *, pending=False):
    """Copy real frames from a separate SQLite writer before it checkpoints."""
    source = stores.home / "writer.sqlite"
    log = Path(str(source) + "-wal")
    wal = Path(str(stores.db) + "-wal")
    with closing(sqlite3.connect(source)) as writer:
        writer.execute("PRAGMA page_size=1024")
        writer.execute("CREATE TABLE threads (id, title)")
        writer.execute("CREATE TABLE spill (data)")
        writer.execute("INSERT INTO threads VALUES ('synthetic', 'Fixture checkpoint')")
        writer.commit()
        assert writer.execute("PRAGMA journal_mode=WAL").fetchone()[0] == "wal"
        writer.execute("PRAGMA wal_autocheckpoint=0")
        writer.execute("PRAGMA cache_size=2")
        writer.execute("UPDATE threads SET title='Fixture committed'")
        writer.commit()
        boundary = log.stat().st_size
        stores.db.write_bytes(source.read_bytes())
        writer.execute("UPDATE threads SET title='Fixture later'")
        if pending:
            # Evict the dirty threads page while the transaction is still
            # open. Prove it reached disk and has no commit marker.
            writer.execute("INSERT INTO spill VALUES (zeroblob(65536))")
        else:
            writer.commit()
        raw = log.read_bytes()
        size, = struct.unpack_from(">I", raw, 8)
        assert b"Fixture committed" in raw[32:boundary]
        assert b"Fixture later" in raw[boundary:]
        commits = [struct.unpack_from(">I", raw, offset + 4)[0]
                   for offset in range(boundary, len(raw), 24 + size)]
        assert bool(any(commits)) == (not pending)
        wal.write_bytes(raw)
    return wal, boundary


@pytest.mark.parametrize("damage", ["none", "header-checksum", "frame-checksum", "old-salt", "uncommitted"])
def test_wal_replays_only_valid_committed_frames(stores, damage):
    stores.session("keep", "Fixture")
    wal, boundary = write_wal(stores, pending=damage == "uncommitted")
    offsets = {"header-checksum": 24, "frame-checksum": boundary + 16, "old-salt": boundary + 8}
    if damage in offsets:
        raw = bytearray(wal.read_bytes())
        raw[offsets[damage]] ^= 1
        wal.write_bytes(raw)
    before = snapshot(stores.codex)
    rows, err = stores.rows("Fixture")
    assert snapshot(stores.codex) == before
    if damage == "header-checksum":
        assert ids(rows) == ["local_keep"] and "unreadable" in err
    else:
        assert not err and ids(rows) == ["local_keep", "synthetic"]
        assert rows[1]["title"] == ("Fixture later" if damage == "none" else "Fixture committed")


def test_snapshot_limit_below_sqlite_single_allocation_ceiling():
    assert find_sqlite.MAX_BYTES == 2_000_000_000
    assert find_sqlite.MAX_BYTES < 2_147_483_391  # SQLite's default SQLITE_MAX_ALLOCATION_SIZE


def test_database_size_boundary_keeps_readable_threads(stores, monkeypatch):
    stores.session("keep", "Fixture")
    stores.thread("readable", "Fixture")
    size = stores.db.stat().st_size
    for limit in (size + 1, size):
        monkeypatch.setattr(find_sqlite, "MAX_BYTES", limit)
        rows, err = stores.rows("Fixture")
        assert not err and ids(rows) == ["readable", "local_keep"]
    monkeypatch.setattr(find_sqlite, "MAX_BYTES", size - 1)
    rows, err = stores.rows("Fixture")
    assert ids(rows) == ["local_keep"]
    assert err == (f"subfleet sessions find: Codex database too large ({size / 1_000_000} MB; "
                   f"limit {(size - 1) / 1_000_000} MB), Codex threads skipped\n")


@pytest.mark.parametrize("target", ["main", "wal", "image"])
def test_size_limits_precede_read_or_allocation(stores, monkeypatch, target):
    stores.session("keep", "Fixture")
    wal, _ = write_wal(stores)
    # Lower the limit to exercise it without creating a large (even sparse) file.
    monkeypatch.setattr(find_sqlite, "MAX_BYTES", 1_000_000)
    if target == "image":
        def too_many_pages(*args):
            return 1024, 15_625, 32  # 16 decimal MB

        monkeypatch.setattr(find_sqlite, "_last_commit", too_many_pages)
        monkeypatch.setattr(find_sqlite, "bytearray", lambda *_: pytest.fail("allocated image"), raising=False)
    else:
        (stores.db if target == "main" else wal).write_bytes(bytes(2_000_000))
        monkeypatch.setattr(find_sqlite, "open_regular", lambda *a, **kw: pytest.fail("opened oversized source"))
    rows, err = stores.rows("Fixture")
    assert ids(rows) == ["local_keep"]
    size_mb = 16 if target == "image" else 2
    assert err == (f"subfleet sessions find: Codex database too large ({size_mb} MB; limit 1 MB), "
                   "Codex threads skipped\n")


@pytest.mark.parametrize("change", ["main-mtime", "main-inode", "wal-inode", "wal-appears",
                                    "wal-disappears", "wal-growth", "wal-reset", "unstable"])
def test_capture_retries_once_on_file_or_header_change(stores, monkeypatch, change):
    stores.session("keep", "Fixture")
    wal, boundary = write_wal(stores)
    original = wal.read_bytes()
    if change == "wal-appears":
        wal.unlink()
    if change == "wal-growth":
        wal.write_bytes(original[:boundary])
    capture = find_sqlite._snapshot
    attempts = []

    def changing(*args):
        # Count the retry even when it rejects the reset WAL's invalid header.
        attempts.append(True)
        image = capture(*args)
        if len(attempts) == 1 or change == "unstable":
            path = stores.db if change.startswith("main") else wal
            if change == "wal-disappears":
                wal.unlink()
            elif change == "wal-appears":
                wal.write_bytes(original)
            else:
                stamp = path.stat().st_mtime_ns
                if change.endswith("inode"):
                    replacement = path.with_suffix(".replacement")
                    replacement.write_bytes(path.read_bytes())
                    os.utime(replacement, ns=(stamp, stamp))
                    replacement.replace(path)
                elif change == "wal-growth":
                    # Keep identity, mtime and header stable. Only length changes.
                    wal.write_bytes(original)
                    os.utime(wal, ns=(stamp, stamp))
                elif change == "wal-reset":
                    # Reuse the same inode with an empty generation of the
                    # same length. Only the WAL header comparison can see it.
                    wal.write_bytes(bytes(len(original)))
                    os.utime(wal, ns=(stamp, stamp))
                else:
                    os.utime(path, ns=(stamp, stamp + 1_000_000_000))
        return image

    monkeypatch.setattr(find_sqlite, "_snapshot", changing)
    rows, err = stores.rows("Fixture")
    assert len(attempts) == 2
    if change in ("unstable", "wal-reset"):
        assert ids(rows) == ["local_keep"] and len(err.splitlines()) == 1
        assert ("changed during capture" if change == "unstable" else "unreadable") in err
    else:
        assert not err and ids(rows) == ["local_keep", "synthetic"]
        assert rows[1]["title"] == ("Fixture checkpoint" if change == "wal-disappears" else "Fixture later")
