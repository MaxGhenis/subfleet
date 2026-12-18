"""D-DELETE-OFF1. Only synthetic, in-process fixtures enable the old writer."""
from __future__ import annotations

import ast
import json
import shutil
from pathlib import Path
from unittest.mock import Mock

import pytest

from subfleet import cli, daemon, protocol, refusals, retention, retention_archive, store
from subfleet import retention_delete as rd
from subfleet.client import DaemonError
from subfleet.contracts import Exit
from tests.unit.retention_delete_world import OLD, STEP, delete_path, nested_job, request, rows
from tests.unit.retention_world import Clock, ListingWorld, World, snapshot, trust_temporary_directories
from tests.unit.test_retention_delete_daemon import partial
from tests.unit.test_retention_delete_resume import Killed, killer

JOB = "nonexistent-kept"
OTHER = "nonexistent-other"
ORDINARY = "nonexistent-ordinary"
OFF = "--apply is turned off in this release"


@pytest.fixture
def world(tmp_path, monkeypatch):
    monkeypatch.delenv(daemon.RETENTION_DORMANT_ENV, raising=False)
    trust_temporary_directories(monkeypatch)
    w = World(tmp_path)
    try:
        yield w
    finally:
        w.close()


def test_default_refuses_before_parse_and_direct_start_without_writes(world, capsys):
    w = world
    w.job(JOB, created=OLD)
    path = rd.DeletePath(w.store, w.root)
    d = partial(path)
    req = request(JOB)
    before = list(w.store.connection.iterdump()), snapshot(w.root)
    for call in (lambda: d.dispatch("retention.delete", {"action": "apply", "request": {}}),
                 lambda: d.dispatch("retention.delete", {"action": "apply", "request": req.as_json()}),
                 lambda: path.start(req, mode="apply")):
        with pytest.raises(protocol.ProtocolError) as caught:
            call()
        error = caught.value
        assert (error.code, error.reason) == (Exit.REFUSED, "retention-delete-off")
        message, fix = refusals.handler_refusal(error)
        assert message == str(error) == f"retention delete: {OFF}"
        assert fix == error.fix and "--dry-run" in fix
        assert cli._daemon_error(DaemonError(error.code, message, fix)) == Exit.REFUSED
        stderr = capsys.readouterr().err
        assert message in stderr and "--dry-run" in stderr
        assert (list(w.store.connection.iterdump()), snapshot(w.root)) == before
        assert not path.pending()


def test_dry_run_status_and_stop(world):
    path = delete_path(world, deletes=False)
    d = partial(path)

    def op(action, **args):
        return d.dispatch("retention.delete", {"action": action, **args})

    assert op("status") == {"apply": None, "dry_run": None, "journals": [], "deletes": False}
    for stop in (False, True):
        assert op("dry-run", request=request(JOB).as_json())["status"] == "running"
        if stop:
            assert op("stop")["stopped"]
        path.step()
        assert op("status")["dry_run"]["status"] == ("stopped" if stop else "done")
        assert not path.pending()
    assert not path.base.exists()


@pytest.mark.retention_catch_up
@pytest.mark.parametrize("legacy", [False, True])
def test_first_step_stops_once_with_two_unvisited_jobs(world, legacy):
    w = world
    trees = [nested_job(w, job) for job in (JOB, OTHER)]
    before = [snapshot(tree) for tree in trees]
    old = delete_path(w)
    old.start(request(JOB, OTHER), mode="apply")
    if legacy:
        old.apply.pop("deletions_before_run")
        old._save()
    path = delete_path(w, deletes=False)
    assert path.pending()
    path._one = Mock(side_effect=AssertionError("touched an unvisited job"))
    path._save = Mock(wraps=path._save)
    path.step(**STEP)
    saved = json.loads((path.base / rd.RECORD).read_bytes())
    assert (saved["status"], saved["error"]) == ("stopped", OFF)
    assert saved["results"] == {JOB: None, OTHER: None}
    for _ in range(20):
        assert not path.pending()
        path.step(**STEP)
    path._save.assert_called_once()
    assert [snapshot(tree) for tree in trees] == before
    w.job(ORDINARY, created=OLD)
    result = retention.maintenance(w.store, w.root, max_jobs=0, referenced_job_ids=[JOB, OTHER])
    assert result["pruned"] == [ORDINARY] and not result["errors"]


@pytest.mark.parametrize("status", ["done", "stopped"])
def test_finished_record_is_idle_and_untouched(world, status):
    w = world
    nested_job(w, JOB)
    path = delete_path(w)
    path.start(request(JOB), mode="apply")
    path._finish(path.apply, status)
    before = snapshot(w.root), rows(w)
    again = rd.DeletePath(w.store, w.root)
    for _ in range(10):
        assert not again.pending()
        again.step(**STEP)
        assert not again.stop()["stopped"]
    assert (snapshot(w.root), rows(w)) == before


@pytest.mark.retention_catch_up
@pytest.mark.parametrize("state", rd.STATES)
def test_restart_at_every_journal_state(world, state):
    w = world
    tree = nested_job(w, JOB)
    whole = snapshot(tree)
    old = delete_path(w, on_step=killer(JOB, state, 1))
    old.start(request(JOB), mode="apply")
    with pytest.raises(Killed):
        old.step(**STEP)
    clock, log = Clock(), Mock()
    journal = old.base / JOB
    frozen = snapshot(journal), snapshot(w.root / "jobs"), rows(w)
    path = delete_path(w, deletes=False, clock=clock, log=log)
    assert path.pending()
    path.step(**STEP)
    assert path.apply["status"] == "stopped"
    if rd.STATES.index(state) < rd.STATES.index("removing"):
        assert snapshot(tree) == whole
        assert not journal.exists() and not path.pending()
        assert not rows(w)["leases"]
        assert not (w.root / "jobs" / JOB / "kept-commits").exists()
        assert not rd.DeletePath(w.store, w.root).pending()
        return

    assert frozen[2]["leases"]
    for restart in (False, True):
        if restart:
            log.reset_mock()
            path = delete_path(w, deletes=False, clock=clock, log=log)
            path.step()
        for _ in range(20):
            assert not path.pending()
            assert path.step() == {"resumed": []}
        clock.advance(rd.RETRY_S - 1)
        assert not path.pending()
        log.warning.assert_called_once()
        assert path.status()["journals"] == [JOB] and path.status()["deletes"] is False
        clock.advance(1)
        assert path.pending()
        path.step()
        assert log.warning.call_count == 2 and not path.pending()
        assert (snapshot(journal), snapshot(w.root / "jobs"), rows(w)) == frozen
        assert not tree.exists()

    # The waiting journal must not monopolize the worker or lose its leases.
    w.job(ORDINARY, created=OLD)
    result = retention.maintenance(w.store, w.root, max_jobs=0)
    assert result["pruned"] == [ORDINARY] and not result["errors"]
    assert JOB in result["protected"]
    assert snapshot(journal) == frozen[0] and rows(w)["leases"] == frozen[2]["leases"]


@pytest.mark.retention_catch_up
def test_daemon_normal_pass_matches_with_deletes_on_and_off(tmp_path, monkeypatch):
    monkeypatch.delenv(daemon.RETENTION_DORMANT_ENV, raising=False)
    monkeypatch.setattr(store, "utc_now", lambda: OLD)
    monkeypatch.setattr(retention_archive, "_now", lambda: OLD)
    results = []
    real = daemon.maintenance

    def observe(*args, **kwargs):
        result = real(*args, stamp=lambda: 1, clock=Clock(), **kwargs)
        results.append(result)
        return result

    monkeypatch.setattr(daemon, "maintenance", observe)

    def run(deletes):
        w = ListingWorld(tmp_path)
        try:
            w.job(ORDINARY, worktree=False, created=OLD)
            d = partial(rd.DeletePath(w.store, w.root, deletes=deletes), due=True, policy={"retention": {"jobs": 0}})
            d.root, d.store = w.root, w.store
            d._retention_state = retention.RetentionState()
            d._sweep_attempt_tmpdirs = d._prune_service_notices = d.timers.mark = Mock()
            d._retention()
            assert results and results[-1]["pruned"] == [ORDINARY]
            assert not (w.root / "jobs" / ORDINARY).exists()
            archive = w.root / "archive" / ORDINARY
            manifest = json.loads((archive / "manifest.json").read_bytes())
            # A recreated inode changes its times and the store key derived
            # from them. Compare the referenced bytes and all other fields.
            for _, entry in retention_archive.iter_entries(manifest):
                for key in ("ino", "ctime", "mtime"):
                    entry["sig"].pop(key)
                if "store" in entry:
                    entry["store"] = (archive / "files" / entry["store"]).read_bytes()
            return manifest, (archive / "rows.json").read_bytes(), rows(w)
        finally:
            w.close()
            shutil.rmtree(w.root)

    assert run(True) == run(False)
    assert len(results) == 2
    assert results[0] == results[1]


def test_product_never_enables_deletes():
    for file in Path(rd.__file__).parent.rglob("*.py"):
        for node in ast.walk(ast.parse(file.read_bytes())):
            if isinstance(node, ast.Call):
                for kw in node.keywords:
                    if kw.arg == "deletes":
                        assert isinstance(kw.value, ast.Constant) and kw.value.value is False, (file, node.lineno)
