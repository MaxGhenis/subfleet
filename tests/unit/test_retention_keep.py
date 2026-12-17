"""C-8.9. Disposable stores and plain trees, with no daemon, socket or Git process."""
from __future__ import annotations

import argparse
import hashlib
import json
import sqlite3
from types import SimpleNamespace

import pytest

from subfleet import cli, daemon, offline, protocol, retention, retention_cli, retention_delete
from subfleet import retention_archive as archive
from subfleet import retention_keeps as keeps
from subfleet import retention_offload as offload
from subfleet import retention_survey as survey
from subfleet.store import RETENTION_KEEP_MIGRATION, SCHEMA_VERSION, Store
from test_store_migration_2 import _schema_before_migration

JOB = "nonexistent-evidence-job"
CALLER = "nonexistent-session"
REASON = "Preserve evidence"
ATTEMPT = JOB + "/a1"


@pytest.fixture
def store(tmp_path):
    with Store(tmp_path / "state.sqlite3") as db:
        yield db


def job(store, *, state="succeeded", recorded=True):
    root = store.path.parent
    tree = root / "worktrees" / JOB
    tree.mkdir(parents=True)
    (tree / "notes").write_bytes(b"untracked")
    directory = root / "jobs" / JOB / "a1"
    directory.mkdir(parents=True)
    (directory / "evidence").write_bytes(b"evidence")
    store.add_job(job_id=JOB, request_id=JOB, kind="dispatch", state=state, payload_digest="fixture",
                  sandbox="workspace-write", workdir=str(root / "nonexistent-source"),
                  prompt_path=str(root / "nonexistent-prompt"), worktree=str(tree) if recorded else None,
                  created_at="2026-01-01T00:00:00Z")
    return tree


def change(store, release=False, reason=REASON, caller=CALLER):
    return keeps.change(store, protocol.RetentionKeepArgs(JOB, reason, caller), release=release)


def run_pass(store, **options):
    return retention.maintenance(store, store.path.parent, max_jobs=0, max_bytes=0, **options)


def retire(store):
    assert run_pass(store)["awaiting_check2"] == [JOB]
    assert run_pass(store)["pruned"] == [JOB]
    assert store.get_job(JOB) is None


def test_keep_survives_pass_and_release_allows_retirement(store, monkeypatch):
    root = store.path.parent
    tree = job(store)
    evidence = root / "jobs" / JOB / "a1" / "evidence"
    with store.transaction("fixture") as tx:
        tx.execute("INSERT INTO lanes(lane_id,provider,account_key,credential_ref,credential_kind,created_at,updated_at)"
                   " VALUES ('nonexistent-lane','codex','nonexistent','nonexistent','env','before','before')")
    store.add_attempt(attempt_id=ATTEMPT, job_id=JOB, seq=1, lane_id="nonexistent-lane",
                      model_requested="nonexistent-model", state="succeeded")
    store.add_artifact(ATTEMPT, "stdout", str(evidence), hashlib.sha256(evidence.read_bytes()).hexdigest(), 8)
    before = archive.job_rows(store, JOB)
    change(store)
    result = run_pass(store)
    assert result["pin_reasons"] == {JOB: "operator-keep"}
    assert result["protected"] == [JOB] and not result["pruned"] and not result["errors"]
    assert archive.job_rows(store, JOB) == before
    assert (tree / "notes").read_bytes() == b"untracked" and evidence.read_bytes() == b"evidence"
    assert not (root / "retention" / JOB).exists() and not (root / "archive" / JOB).exists()
    monkeypatch.setattr(survey, "_budget", lambda _: survey.RETENTION_DEFAULTS)
    for limit in (0, 100):
        report = survey.survey(root, holders=False, budgets={"detached": (limit, 10**6)})
        assert report["kept"]["jobs_by_reason"] == {"operator-keep": 1}
        assert report["kept_detail"][0]["pin"] == "operator-keep" and not report["candidates"]
    change(store, release=True)
    retire(store)
    assert not tree.exists() and not evidence.exists()
    assert archive.check_archive(root, JOB)["ok"]


def test_survey_reports_keep_and_sampler_excludes_it_until_release(store, monkeypatch):
    root = store.path.parent
    monkeypatch.setattr(survey, "_budget", lambda _: survey.RETENTION_DEFAULTS)
    job(store)
    change(store)
    report = survey.survey(root, holders=False, budgets={"detached": (0, 0)})
    assert [(row["job_id"], row["kept"]) for row in report["kept_detail"]] == [(JOB, "operator-keep")]
    sampled = survey.sample(root, n=1)
    assert sampled["candidates_with_worktree"] == sampled["sampled"] == 0
    assert sampled["jobs"] == []
    change(store, release=True)
    assert [row["job_id"] for row in survey.sample(root, n=1)["jobs"]] == [JOB]


def test_select_transaction_rereads_keep(store, monkeypatch):
    tree = job(store)

    def during_selection(folder):
        change(store)
        return set()

    monkeypatch.setattr(retention.procs, "worktree_cwd_pids", during_selection)
    result = run_pass(store)
    assert result["protected"] == [JOB] and not result["awaiting_check2"]
    assert tree.exists() and not (store.path.parent / "retention" / JOB).exists()


@pytest.mark.parametrize("at_commit", [False, True], ids=["recovery", "commit"])
def test_keep_after_selection_returns_quarantined_trees(store, at_commit):
    tree = job(store)
    assert run_pass(store)["awaiting_check2"] == [JOB]
    assert not tree.exists()

    def second_listing(watches, **kwargs):
        assert at_commit and JOB in watches
        # Recovery and the pass-wide pin census have both finished.
        change(store)
        return {}

    if not at_commit:
        change(store)
    result = run_pass(store, holders=second_listing)
    assert result["deferred"][JOB] == "pinned: operator-keep"
    assert not result["pruned"] and not result["errors"]
    assert store.get_job(JOB) and (tree / "notes").read_bytes() == b"untracked"
    assert (store.path.parent / "jobs" / JOB / "a1" / "evidence").read_bytes() == b"evidence"
    assert not (store.path.parent / "archive" / JOB).exists()
    change(store, release=True)
    retire(store)


def test_keep_before_finish_and_history_after_retirement(store):
    job(store, state="queued")
    kept = change(store, reason="é" * 500)
    assert kept["kept_by"] == CALLER and kept["released_at"] is None
    assert run_pass(store)["pin_reasons"][JOB] == "active"
    store.update_job(JOB, state="succeeded")
    assert run_pass(store)["pin_reasons"][JOB] == "operator-keep"
    with pytest.raises(protocol.ProtocolError, match="already kept") as duplicate:
        change(store)
    assert "already kept" in protocol.refusal_text(duplicate.value)[0]
    released = change(store, release=True, reason="Review complete", caller=None)
    assert released == {**kept, "release_reason": "Review complete", "released_by": "operator",
                        "released_at": released["released_at"]}
    assert released["released_at"]
    with pytest.raises(protocol.ProtocolError, match="no active keep") as inactive:
        change(store, release=True)
    assert "no active keep" in protocol.refusal_text(inactive.value)[0]
    events = [(e["kind"], json.loads(e["data_json"])) for e in store.list_events(JOB)
              if e["kind"] in ("retention.kept", "retention.released")]
    assert events == [
        ("retention.kept", {"job_id": JOB, "reason": kept["reason"], "kept_by": CALLER}),
        ("retention.released", {"job_id": JOB, "reason": "Review complete", "released_by": "operator"}),
    ]
    retire(store)
    again = change(store, caller=None)
    assert again["kept_by"] == "operator"
    assert keeps.listing(store, all_keeps=False) == [again]
    assert released in keeps.listing(store, all_keeps=True)
    last = change(store, release=True)
    assert not keeps.listing(store, all_keeps=False)
    history = keeps.listing(store, all_keeps=True)
    assert len(history) == 2 and released in history and last in history


@pytest.mark.parametrize("dry", [True, False])
def test_delete_refuses_before_taking_leases(store, dry):
    tree = job(store)
    change(store)
    path = retention_delete.DeletePath(store, store.path.parent)
    request = retention_delete.parse_request(dict(jobs=[JOB], ruling="fixture", min_age_days=0, min_free_gb=0))
    result = path._one(request, JOB, dry=dry, run=1)
    assert (result["disposition"], result["gate"], result["reason"]) == ("kept", "pins", "operator-keep")
    assert tree.exists() and not path.journals and not store.query("SELECT * FROM leases")
    assert path._pinned(JOB, str(tree), {}) == "operator-keep"


@pytest.mark.parametrize("at_entry", [False, True], ids=["resume", "before-first-unlink"])
def test_delete_rechecks_keep_before_removing_entries(store, monkeypatch, at_entry):
    tree = job(store)
    stat = tree.stat()
    state = dict(job_id=JOB, state=retention_delete.DESTRUCTIVE, tombstone=str(tree),
                 identity=[stat.st_dev, stat.st_ino])

    def on_step(job_id, point):
        assert at_entry and (job_id, point) == (JOB, "removing-entry")
        change(store)

    def before_unlink(path, check, *, identity):
        assert at_entry and path == tree
        check()
        pytest.fail("allowed the first unlink after a keep")

    path = retention_delete.DeletePath(store, store.path.parent, on_step=on_step)
    monkeypatch.setattr(path, "_check_remaining_tree", lambda *args, **kw: None)
    monkeypatch.setattr(retention_delete, "remove_tree", before_unlink)
    if not at_entry:
        change(store)
    with pytest.raises(retention_delete._Gate, match="pins: operator-keep"):
        path._finish_deletion(state)
    assert store.one(keeps.SHOW, (JOB,))
    assert (tree / "notes").read_bytes() == b"untracked"


@pytest.mark.parametrize("during_proof", [False, True], ids=["before-sweep", "during-proof"])
def test_unused_tree_is_protected_even_without_recorded_worktree(store, monkeypatch, during_proof):
    tree = job(store, recorded=False)
    service = daemon.Daemon.__new__(daemon.Daemon)
    service.store, service.root = store, store.path.parent
    service.policy = {"caps": {"workspace_git_timeout_s": 1}}

    def proof(*args):
        assert during_proof
        change(store)
        return tree, None

    service._worktree_proof = proof
    monkeypatch.setattr(daemon.worktree_add, "drop_registration",
                        lambda *a, **kw: pytest.fail("attempted to discard a kept tree"))
    if not during_proof:
        change(store)
    assert not service._give_back_unrun(JOB)
    assert store.one(keeps.SHOW, (JOB,))
    assert (tree / "notes").read_bytes() == b"untracked"


@pytest.fixture
def target(store, monkeypatch):
    folder = store.path.parent / "nonexistent-volume"
    folder.mkdir()
    volume = offload.rvol.Volume("nonexistent-uuid", "test", folder, "apfs", True, True, False, 10**9, True)
    destination = offload.Target(folder, volume, "", hashlib.sha256(b"nonexistent-source").hexdigest())
    monkeypatch.setattr(offload, "target", lambda *a, **kw: (destination, []))
    return destination


def test_archived_keep_skips_offload_and_allows_restore(store, target, monkeypatch):
    root = store.path.parent
    job(store)
    retire(store)
    name = JOB + ".2"
    (root / "archive" / JOB).rename(root / "archive" / name)
    before = offload.offload(root, target.directory, dry_run=True)
    assert [row["archive"] for row in before["batch"]] == [name]
    row = change(store)
    assert archive.list_archives(root)[0]["retention_keep"]["created_at"] == row["created_at"]
    with monkeypatch.context() as patch:
        patch.setattr(offload, "plan", lambda *_: pytest.fail("planned a kept archive"))
        for dry in (True, False):
            report = offload.offload(root, target.directory, dry_run=dry)
            assert report["skipped"] == [{"archive": name, "reason": "operator-keep"}]
            assert not report["batch"] and not report["results"]
    assert not list(target.directory.iterdir())
    assert not (root / "archive" / name / offload.STUB).exists()
    archive.restore(root, name, to=root / "restored")
    assert (root / "restored" / "worktree" / "notes").read_bytes() == b"untracked"
    change(store, release=True)
    assert offload.offload(root, target.directory, dry_run=True)["batch"] == before["batch"]
    moved = offload.offload(root, target.directory)
    assert [(r["archive"], r["outcome"]) for r in moved["results"]] == [(name, "offloaded")]
    assert offload.read_stub(root, name)["state"] == "offloaded"


def test_offload_checks_manifest_when_archive_name_does_not_identify_job(store, target):
    root = store.path.parent
    job(store)
    retire(store)
    name = "nonexistent-renamed-archive"
    (root / "archive" / JOB).rename(root / "archive" / name)
    change(store)
    report = offload.offload(root, target.directory, dry_run=True)
    assert report["skipped"] == [{"archive": name, "reason": "operator-keep"}]
    assert not report["batch"]


def test_offload_rereads_keep_under_lock(store, target):
    root = store.path.parent
    job(store)
    retire(store)
    plan = offload.plan(root, JOB)
    change(store)
    result = offload._offload_locked(root, plan, target, False)
    assert result["outcome"] == "skipped" and result["reason"] == "operator-keep"
    assert not list(target.directory.iterdir())


def test_keep_during_copy_prevents_removal(store, target, monkeypatch):
    root = store.path.parent
    job(store)
    retire(store)
    monkeypatch.setattr(offload, "HOOK", lambda step: change(store) if step == "verified" else None)
    result = offload.offload(root, target.directory)["results"][0]
    assert result["outcome"] == "skipped" and result["reason"] == "operator-keep"
    assert offload.read_stub(root, JOB)["state"] == "verified"
    assert archive.check_archive(root, JOB)["ok"]


def test_unreadable_store_cannot_authorize_offload(tmp_path):
    (tmp_path / "state.sqlite3").write_bytes(b"broken database")
    with pytest.raises(OSError, match="cannot verify retention keeps"):
        keeps.archive_keeps(tmp_path)


def test_migration_from_schema_15_and_legacy_readers(tmp_path, monkeypatch):
    assert RETENTION_KEEP_MIGRATION == 16 == SCHEMA_VERSION
    path = tmp_path / "state.sqlite3"
    with sqlite3.connect(path) as conn:
        _schema_before_migration(conn, RETENTION_KEEP_MIGRATION)
        conn.execute("INSERT INTO jobs(job_id,request_id,payload_digest,kind,state,workdir,prompt_path,sandbox,created_at)"
                     " VALUES (?,?,'fixture','dispatch','succeeded','/nonexistent','/nonexistent','read-only','before')",
                     (JOB, JOB))
    monkeypatch.setattr(offline.Offline, "_cards_view", lambda self: {})
    with Store(path, read_only=True) as old:
        assert old.one("SELECT max(version) v FROM schema_version")["v"] == 15
        assert not old.one("SELECT 1 FROM sqlite_master WHERE name='retention_keeps'")
        assert JOB not in retention._pin_reasons(old, set(), None)
        assert "retention_keep" not in offline.Offline(tmp_path).show_job(JOB)
        assert offline.Offline(tmp_path).status()["retention_keeps"] == 0
        assert keeps.archive_keeps(tmp_path) == {}
    with Store(path) as upgraded, Store(tmp_path / "fresh.sqlite3") as fresh:
        assert upgraded.one("SELECT max(version) v FROM schema_version")["v"] == 16
        assert upgraded.get_job(JOB)["created_at"] == "before"
        for table in ("retention_keeps", "retention_keep_history"):
            assert upgraded.query(f"PRAGMA table_info({table})") == fresh.query(f"PRAGMA table_info({table})")
        change(upgraded)
    with Store(path) as reopened:
        assert reopened.one(keeps.COUNT)["n"] == 1
        assert [json.loads(e["data_json"]) for e in reopened.list_events() if e["kind"] == "schema.migrated"] == [
            {"version": 16}]


@pytest.mark.parametrize("release", [False, True])
def test_refuse_unknown_job_without_event(store, release):
    parser = argparse.ArgumentParser()
    retention_cli.add_verbs(parser.add_subparsers())
    verb = "release" if release else "keep"
    parsed = parser.parse_args(["retention", verb, JOB, "--reason", REASON])
    service = daemon.Daemon.__new__(daemon.Daemon)
    service.store = store
    with pytest.raises(protocol.ProtocolError, match="unknown job"):
        service.dispatch("retention." + verb, retention_cli._keep_payload(parsed, CALLER))
    assert store.list_events(JOB) == [] and not keeps.listing(store, all_keeps=True)


@pytest.mark.parametrize("verb", ["keep", "release"])
def test_cli_and_wire_refuse_bad_reasons(verb):
    parser = argparse.ArgumentParser()
    retention_cli.add_verbs(parser.add_subparsers())
    base = ["retention", verb, JOB, "--json"]
    assert "retention." + verb in protocol.OPS
    with pytest.raises(SystemExit) as missing:
        parser.parse_args(base)
    assert missing.value.code == 2
    for reason in ("", "  ", "x" * 501, "a\nb", "a\tb", "x\x00", "x\x7f", "x\x85"):
        parsed = parser.parse_args([*base, "--reason", reason])
        with pytest.raises(protocol.ProtocolError, match="reason"):
            retention_cli._keep_payload(parsed, CALLER)
        with pytest.raises(protocol.ProtocolError, match="reason") as refused:
            protocol.coerce_args(protocol.RetentionKeepArgs, {"job_id": JOB, "reason": reason})
        assert "500 printable characters" in protocol.refusal_text(refused.value)[0]
    parsed = parser.parse_args([*base, "--reason", REASON])
    assert parsed.json and retention_cli._keep_payload(parsed, CALLER) == dict(
        job_id=JOB, reason=REASON, caller_session=CALLER)
    listed = parser.parse_args(["retention", "keeps", "--all", "--json"])
    assert listed.json and retention_cli._keep_payload(listed, None) == {"all": True}


def test_show_status_and_listing_online_and_offline(store, monkeypatch, capsys):
    job(store)
    service = daemon.Daemon.__new__(daemon.Daemon)
    service.store, service.root, service.policy = store, store.path.parent, {}
    service._capacity_view = lambda _: dict(jobs=[], attempts=[], lanes=[], closures=[], readings=[])
    service._desktop_identity = lambda: None
    service._task_holds_now = lambda: {}
    service._disk_status = lambda: dict(enabled=False, floor_gb=0, reserved_gb=0)
    service._descriptor_status = service._priority_callers_status = lambda: {}
    service._admission_status = lambda _: {}
    service._lane_credential_references = lambda: ()
    service._machine_sampler = None
    service.timers = SimpleNamespace(status=dict, alerts=SimpleNamespace(active=list), cards_view=dict)
    service.wait_hub = SimpleNamespace(status=dict)
    monkeypatch.setattr(daemon, "environment_report", lambda **kw: {})
    monkeypatch.setattr(daemon, "ramp_settings", lambda _: {"enabled": False})
    monkeypatch.setattr(offline.Offline, "_cards_view", lambda self: {})
    reader = offline.Offline(service.root)
    monkeypatch.setattr(cli, "_offline", lambda _: reader)
    monkeypatch.setattr(cli, "session_id", lambda: None)
    args = argparse.Namespace(json=True, id=JOB, out=False, err=False)

    def unavailable(_):
        raise cli.DaemonUnavailable("nonexistent daemon")

    row = change(store)
    for active in (True, False):
        if not active:
            row = change(store, release=True)
        expected = {k: row[k] for k in ("reason", "kept_by", "created_at")} if active else None
        assert service.dispatch("show", {"job_id": JOB}).get("retention_keep") == expected
        assert reader.show_job(JOB).get("retention_keep") == expected
        assert service.dispatch("daemon.status", {})["retention_keeps"] == int(active)
        assert reader.status()["retention_keeps"] == int(active)
        assert service.dispatch("retention.keeps", {})["keeps"] == ([row] if active else [])
        assert service.dispatch("retention.keeps", {"all": True})["keeps"] == [row]
        for client in (lambda _: SimpleNamespace(call=service.dispatch), unavailable):
            monkeypatch.setattr(cli, "_client", client)
            assert cli.cmd_runs_show(args) == 0
            assert json.loads(capsys.readouterr().out).get("retention_keep") == expected
            assert cli.cmd_status(args) == 0
            assert json.loads(capsys.readouterr().out)["retention_keeps"] == int(active)
