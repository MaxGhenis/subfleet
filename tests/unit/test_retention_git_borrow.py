"""D-GIT-BORROW1. Real local alternates, archive and restore in a synthetic World."""
from __future__ import annotations

import json
import logging
from types import SimpleNamespace

import pytest

from subfleet import dependencies, retention, retention_archive as rarch, retention_survey
from subfleet.conversations.service import ConversationService
from subfleet.conversations.store import ConversationStore
from tests.unit.retention_world import World, git, snapshot, trust_temporary_directories

pytestmark = pytest.mark.retention_catch_up
OWNER = "nonexistent-lender"
GUEST = "nonexistent-borrower"
LEAF = "nonexistent-leaf"
EARLY, LATE = "2026-01-01T00:00:00Z", "2026-01-02T00:00:00Z"


@pytest.fixture
def world(tmp_path, monkeypatch):
    trust_temporary_directories(monkeypatch)
    w = World(tmp_path)
    try:
        yield w
    finally:
        w.close()


def run(w, **kwargs):
    result = retention.maintenance(w.store, w.root, max_jobs=0, max_bytes=0, turn_max_jobs=0,
                                   turn_keep_s=0, holders=lambda watches, **_: {}, **kwargs)
    assert not result["errors"], result
    return result


def library(tree):
    lib = tree / "lib"
    git(tree, "init", "--quiet", "-b", "main", str(lib))
    (lib / "code.py").write_text("x = 1\n" * 300)
    git(lib, "add", ".")
    git(lib, "commit", "--quiet", "-m", "lib base")
    return lib


def lender(w, created=EARLY):
    owner = w.job(OWNER, created=created)
    w.attempt(OWNER)
    return owner, library(owner)


def borrow(w, lib, job=GUEST, *, quarantine=False, turn=False, created=LATE):
    src = w.base / "home" / job
    git(w.base, "clone", "--quiet", "--shared", str(lib), str(src))
    (src / "own.py").write_text("own = 1\n")
    git(src, "add", ".")
    git(src, "commit", "--quiet", "-m", "own")
    head = git(src, "rev-parse", "HEAD")
    tree = src if turn else w.root / "worktrees" / job
    if not turn:
        git(src, "worktree", "add", "--quiet", "--detach", str(tree), head)
    w.store.add_job(job_id=job, request_id="req-" + job, payload_digest="d", kind="turn" if turn else "dispatch",
                    workdir=str(src), workdir_head=head, worktree=None if turn else str(tree), in_place=int(turn),
                    prompt_path="/nonexistent-prompt", sandbox="workspace-write", created_at=created,
                    state="lost" if quarantine else "succeeded")
    directory = w.root / "jobs" / job
    directory.mkdir()
    (directory / "stdout").write_bytes(b"out")
    depends = dependencies.record(str(src))
    assert str(lib / ".git" / "objects") in depends["git"]
    w.store.add_event("job.submitted", job_id=job, data={"depends": depends})
    w.attempt(job, "quarantined" if quarantine else "succeeded")
    (tree / "code.py").write_text("the borrower's unsaved edit\n")
    (tree / "new.py").write_text("new file\n")
    works(tree)
    return tree


def works(tree):
    # Both history and a blob which exists only in the lender.
    assert git(tree, "log", "-p", "--all")
    assert git(tree, "show", "HEAD:code.py").splitlines() == ["x = 1"] * 300


def retired(w, job):
    assert w.store.get_job(job) is None
    assert (w.root / "archive" / job / "manifest.json").is_file()
    assert not (w.root / "worktrees" / job).exists()


@pytest.mark.parametrize("turn", [False, True])
def test_unfinished_control_keeps_checkout(world, turn):
    w = world
    owner, lib = lender(w)
    tree = borrow(w, lib, turn=turn)
    before = snapshot(tree)
    for state, attempt in (("queued", "reserved"), ("running", "running")):
        w.store.update_job(GUEST, state=state)
        w.store.update_attempt(GUEST + "/a1", state=attempt)
        result = run(w)
        assert result["pin_reasons"][OWNER] == "worktree-in-use"
        assert not result["pruned"] and owner.exists() and snapshot(tree) == before
        works(tree)


def test_quarantine_keeps_git_until_the_borrower_retires(world):
    w = world
    owner, lib = lender(w)
    tree = borrow(w, lib, quarantine=True)
    mine = snapshot(tree)
    assert not run(w)["pruned"]
    assert owner.exists() and snapshot(tree) == mine
    works(tree)
    w.store.update_attempt(GUEST + "/a1", state="lost")
    assert run(w)["pruned"] == [GUEST]
    retired(w, GUEST)
    assert run(w)["pruned"] == [OWNER]
    retired(w, OWNER)


@pytest.mark.parametrize("field", ["workdir", "review_root", "out_path"])
def test_quarantine_keeps_other_places(world, field):
    w = world
    owner = w.job(OWNER)
    w.job(GUEST, state="lost")
    w.attempt(GUEST, "quarantined")
    with w.store.transaction("test.place") as tx:
        tx.execute(f"UPDATE jobs SET {field}=? WHERE job_id=?", (str(owner / "needed"), GUEST))
    w.store.add_event("job.submitted", job_id=GUEST, data={"depends": {}})
    result = run(w)
    assert result["pin_reasons"][OWNER] == "worktree-in-use" and owner.exists()
    assert dependencies.dependents(w.store.query, str(owner), exclude=OWNER) == [GUEST]


@pytest.mark.parametrize("older", [OWNER, GUEST])
def test_ended_borrower_retires_first(world, older):
    w = world
    owner, lib = lender(w, EARLY if older == OWNER else LATE)
    tree = borrow(w, lib, created=EARLY if older == GUEST else LATE)
    before = snapshot(tree)
    result = run(w, referenced_job_ids=[GUEST])
    assert result["pin_reasons"][OWNER] == "git-borrow: " + GUEST and owner.exists()
    assert snapshot(tree) == before
    works(tree)
    assert run(w)["pruned"] == [GUEST]
    retired(w, GUEST)
    assert owner.exists()
    assert run(w)["pruned"] == [OWNER]
    retired(w, OWNER)
    rarch.restore(w.root, OWNER)
    rarch.restore(w.root, GUEST)
    assert snapshot(tree) == before
    works(tree)


def test_open_conversation_between_turns_even_after_turn_retirement(world):
    w = world
    owner, lib = lender(w)
    src = borrow(w, lib, turn=True)
    before = snapshot(src)
    conversations = ConversationStore(w.root)
    svc = SimpleNamespace(store=conversations, root=w.root, daemon=SimpleNamespace(store=w.store), runners={})

    def pins():
        return ConversationService.retention_pins(svc)

    try:
        conv, _ = conversations.create_conversation(provider="codex", workspace=str(src),
                                                   workspace_kind="in-place", settings={"model": "nonexistent-model", "permission": "read-only"}, origin="new")
        cid = conv["conversation_id"]
        mid = "00000000-0000-4000-8000-000000000001"
        conversations.submit_message(conversation_id=cid, message_id=mid, after_message_id=None,
                                     text="synthetic", attachments=[], settings={"model": "nonexistent-model", "permission": "read-only"})
        conversations.set_state(mid, "complete", job_id=GUEST, turn_seq=1)
        assert run(w, pins=pins)["pruned"] == [GUEST]
        retired(w, GUEST)
        assert run(w, pins=pins)["pruned"] == []
        assert owner.exists() and snapshot(src) == before
        works(src)
        conversations.update_conversation(cid, archived_at=LATE)
        assert run(w, pins=pins)["pruned"] == [OWNER]
        retired(w, OWNER)
    finally:
        conversations.close()


def test_chain_retires_leaf_first(world):
    w = world
    owner, lib = lender(w)
    middle = borrow(w, lib)
    leaf = borrow(w, library(middle), LEAF)
    works(leaf)
    assert run(w)["pruned"] == [LEAF]
    retired(w, LEAF)
    works(middle)
    assert run(w)["pruned"] == [GUEST]
    retired(w, GUEST)
    assert owner.exists() and run(w)["pruned"] == [OWNER]
    retired(w, OWNER)


def test_cycle_shows_both_in_survey_and_log(world, caplog):
    w = world
    owner, lib = lender(w)
    tree = borrow(w, lib)
    # The reverse edge also borrows an independent nested repository.
    other = library(tree)
    alt = w.repo / ".git" / "objects" / "info" / "alternates"
    alt.write_text(str(other / ".git" / "objects") + "\n")
    w.store.add_event("job.submitted", job_id=OWNER, data={"depends": dependencies.record(str(w.repo))})
    with caplog.at_level(logging.WARNING):
        result = run(w)
    assert not result["pruned"] and owner.exists() and tree.exists()
    works(tree)
    assert any("git-borrow-cycle" in line and OWNER in line and GUEST in line for line in caplog.messages)
    report = retention_survey.survey(w.root, sizes=False, holders=False, sample_throughput=False)
    assert report["git_borrow_cycles"] == {OWNER: "git-borrow-cycle: " + GUEST, GUEST: "git-borrow-cycle: " + OWNER}


def test_borrower_arriving_at_commit_rolls_back_without_filesystem_reads(world, monkeypatch):
    w = world
    owner, lib = lender(w)
    before = snapshot(owner)
    # Capture the submission before the lender moves. Publish its rows only
    # after the lender is selected, archived and ready for its final check.
    src = w.base / "home" / GUEST
    git(w.base, "clone", "--quiet", "--shared", str(lib), str(src))
    depends = dependencies.record(str(src))
    original = rarch.Retirement.commit
    recheck = retention._Pass._pinned_at_commit
    seen = []

    def commit(self, *args):
        w.store.add_job(job_id=GUEST, request_id="req-late", payload_digest="d", kind="dispatch",
                        workdir=str(src), in_place=1, sandbox="workspace-write", prompt_path="/p", state="succeeded")
        w.store.add_event("job.submitted", job_id=GUEST, data={"depends": depends})
        return original(self, *args)

    def check(self, job_id, landed):
        assert w.store.connection.in_transaction
        seen.append(job_id)
        with monkeypatch.context() as patch:
            def forbidden(*args, **kwargs):
                raise AssertionError("filesystem read in commit")
            for name in ("stat", "lstat", "readlink", "scandir", "open"):
                patch.setattr("os." + name, forbidden)
            return recheck(self, job_id, landed)

    monkeypatch.setattr(rarch.Retirement, "commit", commit)
    monkeypatch.setattr(retention._Pass, "_pinned_at_commit", check)
    result = run(w)
    assert seen == [OWNER] and not result["pruned"]
    assert result["deferred"][OWNER] == "pinned: git-borrow: " + GUEST
    assert snapshot(owner) == before
    works(src)


def test_gone_checkout_no_longer_pins(world):
    w = world
    _, lib = lender(w)
    tree = borrow(w, lib)
    tree.rename(w.base / "absent")
    assert run(w, referenced_job_ids=[GUEST])["pruned"] == [OWNER]
    retired(w, OWNER)


def test_external_storage_pins_nothing(world):
    w = world
    w.job(OWNER)
    tree = borrow(w, library(w.base / "home"))
    assert run(w, referenced_job_ids=[GUEST])["pruned"] == [OWNER]
    retired(w, OWNER)
    works(tree)


def test_unneeded_lender_restores_every_byte_and_object(world):
    w = world
    owner, lib = lender(w)
    (lib / "staged.py").write_text("staged only\n")
    git(lib, "add", "staged.py")
    (lib / "staged.py").write_text("then edited\n")
    (lib / "notes.txt").write_text("untracked\n")
    (lib / "loose").write_text("nothing names this\n")
    loose = git(lib, "hash-object", "-w", "loose")
    (lib / "loose").unlink()

    def objects():
        return set(git(lib, "cat-file", "--batch-all-objects", "--batch-check").splitlines())

    before, held = snapshot(owner), objects()
    assert any(line.startswith(loose + " ") for line in held)
    assert run(w)["pruned"] == [OWNER]
    retired(w, OWNER)
    rarch.restore(w.root, OWNER)
    assert snapshot(owner) == before and objects() == held


def large_store(store):
    """Keep the 50k/60k query-plan fixture in memory, including its indexes."""
    import sqlite3
    db = sqlite3.connect(":memory:", isolation_level=None)
    store.connection.backup(db)
    store.connection.close()
    store.connection = db
    db.row_factory = sqlite3.Row
    db.executescript("""
        PRAGMA temp_store=MEMORY;
        PRAGMA foreign_keys=ON;
        BEGIN;
        INSERT INTO lanes(lane_id,provider,account_key,credential_ref,credential_kind,created_at,updated_at)
            VALUES('nonexistent-lane','codex','nonexistent','/nonexistent','home','now','now');
        WITH RECURSIVE ns(n) AS (VALUES (1) UNION ALL SELECT n+1 FROM ns WHERE n<50000)
        INSERT INTO jobs(job_id,request_id,payload_digest,kind,state,workdir,prompt_path,sandbox,created_at)
            SELECT 'nonexistent-'||n,'r-'||n,'d','dispatch',
                   CASE WHEN n<=10 THEN 'waiting' WHEN n<=20 THEN 'lost' ELSE 'succeeded' END,
                   '/nonexistent/project','/nonexistent/p','workspace-write','2026-01-01' FROM ns;
        INSERT INTO events(ts,kind,job_id,data_json)
            SELECT 'now','job.submitted',job_id,
                '{"depends":{"git":["/nonexistent/project/.git","/nonexistent/project/.git/objects"]}}' FROM jobs;
        WITH RECURSIVE ns(n) AS (VALUES (0) UNION ALL SELECT n+1 FROM ns WHERE n<59999)
        INSERT INTO attempts(attempt_id,job_id,seq,lane_id,model_requested,state,reserved_at)
            SELECT 'a-'||n,'nonexistent-'||(1+n%50000),1+n/50000,'nonexistent-lane','nonexistent',
                   CASE WHEN n BETWEEN 10 AND 19 THEN 'quarantined' ELSE 'succeeded' END,'now' FROM ns;
        COMMIT;
    """)


def test_pin_plans_at_50000_jobs_and_60000_attempts(tmp_path):
    from subfleet.store import Store
    store = Store(tmp_path / "state.sqlite3")
    try:
        large_store(store)
        assert store.one("SELECT count(*) AS n FROM jobs")["n"] == 50000
        assert store.one("SELECT count(*) AS n FROM attempts")["n"] == 60000
        for name, sql, params, indexes in (
            ("live", dependencies._LIVE, (), ("events_job", "attempts_quarantined")),
            ("legacy", dependencies._DISCOVERING, (), ("events_job", "attempts_quarantined", "SEARCH leases")),
            ("exports", dependencies._EXPORTING, (), ("events_job", "SEARCH leases")),
            ("storage", dependencies._GIT_SUBMISSIONS, (json.dumps([GUEST]),), ("events_job",)),
            ("arrivals", retention._NEW_SUBMISSIONS, (49990,), ("events_kind", "SEARCH j")),
        ):
            plan = " | ".join(row["detail"] for row in store.query("EXPLAIN QUERY PLAN " + sql, params))
            print(name, plan)
            assert all(index in plan for index in indexes), plan
            assert "SCAN e" not in plan and "SCAN attempts" not in plan, plan
    finally:
        store.close()
