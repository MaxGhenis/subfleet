"""C-15.10 (D-WAIT-PRUNED1): a job retention retires under a `wait --mine` poll is skipped.

The daemon resolves `--mine` (and `--last`) through `list` when each long poll
starts, then reads every listed row while the poll lasts (C-15.4, C-15.5).
Retention (C-8.4) deletes a retired job's rows, and at hundreds of jobs an hour
it often retires one of a long-lived session's old jobs inside a 60 s poll. The
waiter's read then raised `unknown job` for a job its own resolver had listed:
2026-11-02 11:53Z, the Subfleet hub session's `subfleet wait --mine` exited 2
with `unknown job 20261006-004417-pr127-review-r6`. `test_c15_10_real_retention_*`
replays that against the archive driver's own retirement and fails on the base.

Now a poll that resolved its own ids skips a job whose row is gone and names it
in the answer's `retired`, on a timeout as on an answer. An id the caller named
needs a row or a verified saved outcome. `runs --mine` reads its rows in one statement, so it
lists only what the store holds and has nothing to skip.

Invariants, each executed below for every mix of job fates Hypothesis draws:

* a resolved wait never raises for a retired job;
* its answer names exactly the session's live detached jobs, never a retired
  job, a turn, or another session's job;
* `retired` is exactly the resolved jobs retired during the poll;
* a named wait raises `unknown-job`, exit 2, exactly when it names a missing
  job with no recorded outcome.
"""

from __future__ import annotations

import argparse
import hashlib
import itertools
import json
import sys
import threading
import time
from contextlib import contextmanager

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from subfleet import cli, protocol, refusals, retention, retention_archive, retention_offload, store
from subfleet.client import DaemonError
from subfleet.daemon import _explain_retirement
from subfleet.offline import Offline
from tests.fake.test_state_contract import state_daemon  # noqa: F401  (fixture)
from tests.fake.test_turn_listing import add

# One holder listing a pass (D-HOLDERS-LSOF1): a job retires in the pass after the one that
# lists it, so each `maintenance` call here runs the follow-up passes the daemon's catch-up would.
pytestmark = pytest.mark.retention_catch_up

TERMINAL = ("succeeded", "failed", "cancelled", "lost")
OLD = "20261006-004417-nonexistent-old"
LIVE = "20261102-115300-nonexistent-live"
HUB = "sess-hub"


def retire_rows(daemon, job_id: str) -> None:
    """Delete a job's rows as retention's commit does (`retention_archive`, C-8.4)."""
    attempts = "attempt_id IN (SELECT attempt_id FROM attempts WHERE job_id=?)"
    with daemon.store.transaction("retention.pruned", job_id=job_id) as conn:
        conn.execute(f"DELETE FROM artifacts WHERE {attempts}", (job_id,))
        conn.execute(f"DELETE FROM readings WHERE {attempts}", (job_id,))
        for table in ("notices", "decisions", "attempts", "jobs"):
            conn.execute(f"DELETE FROM {table} WHERE job_id=?", (job_id,))
    daemon._notify()


@contextmanager
def retiring(daemon, job_ids):
    """Retire `job_ids` after a wait has resolved and registered its jobs and
    before its first read: the window a retention commit lands in under a poll."""
    original = daemon.wait_hub.watching

    @contextmanager
    def watching(ids):
        with original(ids) as ready:
            for job_id in job_ids:
                retire_rows(daemon, job_id)
            yield ready

    daemon.wait_hub.watching = watching
    try:
        yield
    finally:
        del daemon.wait_hub.watching


def retire_everything_finished(daemon) -> dict:
    """Run retention's `maintenance` with the budgets at zero. Under this module's
    `retention_catch_up` marker, the call also runs up to three follow-up passes
    while a job awaits its second holder check, as the daemon's catch-up would."""
    return retention.maintenance(daemon.store, daemon.root, max_jobs=0, max_bytes=0,
                                 holders=lambda watches, **_: {})


def in_thread(call):
    """Run `call` on a thread; the dict gets its `answer` or `error`."""
    out: dict = {}

    def run():
        try:
            out["answer"] = call()
        except Exception as exc:  # noqa: BLE001  (the test inspects it)
            out["error"] = exc

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    return thread, out


def until_watched(daemon, count: int = 1) -> None:
    give_up = time.monotonic() + 10
    while daemon.wait_hub.watched < count:
        assert time.monotonic() < give_up, "the wait never registered with the hub"
        time.sleep(0.01)


@pytest.fixture
def hub_session(state_daemon):  # noqa: F811
    """The hub's shape: an old finished job and a live one, both dispatched by one session."""
    daemon, _ = state_daemon
    add(daemon, OLD, created_at="2026-10-06T00:44:17Z", session=HUB)
    add(daemon, LIVE, state="running", created_at="2026-11-02T11:53:00Z", session=HUB,
        workdir="/nonexistent-wait-repository")
    return daemon


# --- the incident, against retention's own retirement --------------------------

def test_c15_10_real_retention_under_a_mine_poll_times_out_naming_the_retired_job(hub_session):
    """C-15.10, C-15.4 the incident: a running job keeps the poll open, retention retires the
    session's old job, and the poll's last read raised `unknown job` (exit 2). It now times
    out as any poll whose jobs are still running does, and says which job it skipped."""
    daemon = hub_session
    thread, out = in_thread(lambda: daemon.dispatch("wait", {"mine": HUB, "deadline_s": 2}))
    until_watched(daemon)
    assert retire_everything_finished(daemon)["pruned"] == [OLD]
    assert daemon.store.get_job(OLD) is None
    thread.join(15)
    assert not thread.is_alive()
    assert "error" not in out, out
    assert out["answer"] == {"timeout": True, "retired": [OLD]}


def test_c15_10_real_retention_then_the_live_job_ends_answers_it_alone(hub_session):
    """C-15.10, C-15.5 the hub wakes the waiter when its last live job ends; the answer is
    that job, and the job retention retired meanwhile is named in `retired`, not read."""
    daemon = hub_session
    thread, out = in_thread(lambda: daemon.dispatch("wait", {"mine": HUB, "deadline_s": 30}))
    until_watched(daemon)
    assert retire_everything_finished(daemon)["pruned"] == [OLD]
    daemon.store.update_job(LIVE, state="succeeded", rc=0, finished_at="2026-11-02T11:59:00Z")
    daemon._notify()
    thread.join(15)
    assert not thread.is_alive()
    assert "error" not in out, out
    answer = out["answer"]
    assert [job["job_id"] for job in answer["jobs"]] == [LIVE]
    assert answer["jobs"][0]["state"] == "succeeded"
    assert answer["timeout"] is False and answer["retired"] == [OLD]


def test_c15_10_real_retention_under_a_named_wait_answers_both_jobs(hub_session):
    """A job pruned while its neighbour runs still contributes its outcome."""
    daemon = hub_session
    thread, out = in_thread(lambda: daemon.dispatch("wait", {"job_ids": [OLD, LIVE], "deadline_s": 30}))
    until_watched(daemon)
    assert retire_everything_finished(daemon)["pruned"] == [OLD]
    assert thread.is_alive()
    daemon.store.update_job(LIVE, state="failed", rc=3, finished_at="2026-11-02T11:59:00Z")
    daemon._notify()
    thread.join(15)
    assert not thread.is_alive()
    assert "error" not in out, out
    answer = out["answer"]
    assert answer["timeout"] is False and "retired" not in answer
    old, live = answer["jobs"]
    assert old == {"job_id": OLD, "state": "succeeded", "rc": 0, "retired": True}
    assert (live["job_id"], live["state"], live["rc"]) == (LIVE, "failed", 3)
    assert "retired" not in live


def test_c15_10_runs_mine_lists_only_what_the_store_holds_after_retention(hub_session):
    """C-15.10, C-17.1, C-17.5 `runs --mine` reads its rows in one statement, online and
    offline, so a retired job is simply not listed: nothing to skip, nothing to fail."""
    daemon = hub_session
    assert [row["job_id"] for row in daemon.dispatch("list", {"mine": HUB})["jobs"]] == [LIVE, OLD]
    assert retire_everything_finished(daemon)["pruned"] == [OLD]
    assert [row["job_id"] for row in daemon.dispatch("list", {"mine": HUB})["jobs"]] == [LIVE]
    offline = Offline(daemon.root)
    assert [row["job_id"] for row in offline.list_jobs(session=HUB, last=0)] == [LIVE]


# --- a job the caller names after retirement ----------------------------------

ARCHIVED = "20000101-000000-nonexistent-retired-example"
BUILT = "2000-01-02T00:00:00Z"
PRUNED = "2000-01-05T00:00:00Z"
PRUNED_AGAIN = "2000-01-05T00:00:01Z"


def one_pass(daemon, monkeypatch, when):
    monkeypatch.setattr(retention_archive, "_now", lambda: when)
    monkeypatch.setattr(store, "utc_now", lambda: when)
    return retention.maintenance.real(daemon.store, daemon.root, max_jobs=0, max_bytes=0,
                                      holders=lambda watches, **_: {})


@pytest.fixture
def built(state_daemon, monkeypatch):  # noqa: F811
    daemon, _ = state_daemon
    add(daemon, ARCHIVED, state="failed", rc=23, created_at="2000-01-01T00:00:00Z", session="example")
    assert [job["job_id"] for job in daemon.dispatch("list", {"mine": "example"})["jobs"]] == [ARCHIVED]
    assert one_pass(daemon, monkeypatch, BUILT)["awaiting_check2"] == [ARCHIVED]
    return daemon


@pytest.fixture
def archived(built, monkeypatch):
    assert one_pass(built, monkeypatch, PRUNED)["pruned"] == [ARCHIVED]
    return built


def test_c8_4_summary_is_ready_for_an_older_daemon_before_commit(built):
    folder = built.root / "retention" / ARCHIVED / "archive"
    summary = json.loads((folder / "summary.json").read_bytes())
    assert summary["job_id"] == ARCHIVED and summary["created_at"] == BUILT
    assert summary["manifest_sha256"] == hashlib.sha256((folder / "manifest.json").read_bytes()).hexdigest()
    assert {"retired_at", "state", "rc"}.isdisjoint(summary)


def test_c8_4_recovery_defers_only_the_archive_missing_required_metadata(state_daemon, monkeypatch):  # noqa: F811
    daemon, _ = state_daemon
    other = "20000101-000001-nonexistent-no-git"
    for job_id in (ARCHIVED, other):
        add(daemon, job_id, created_at="2000-01-01T00:00:00Z")
    assert set(one_pass(daemon, monkeypatch, BUILT)["awaiting_check2"]) == {ARCHIVED, other}
    for job_id, missing in ((ARCHIVED, "created_at"), (other, "git")):
        path = daemon.root / "retention" / job_id / "archive" / "manifest.json"
        manifest = json.loads(path.read_bytes())
        del manifest[missing]
        path.write_text(json.dumps(manifest))
        journal = retention_archive.journal_path(daemon.root, job_id)
        metadata = json.loads(journal.read_bytes())
        metadata["manifest_sha256"] = hashlib.sha256(path.read_bytes()).hexdigest()
        journal.write_text(json.dumps(metadata))
    result = one_pass(daemon, monkeypatch, PRUNED)
    assert result["pruned"] == [other] and ARCHIVED in result["deferred"]
    assert daemon.store.get_job(ARCHIVED) and not (daemon.root / "archive" / ARCHIVED).exists()
    assert retention_offload.read_summary(daemon.root, other)["anchor"] is None


def refusal(daemon, op="show", job_id=ARCHIVED):
    args = {"job_ids": [job_id], "deadline_s": 0} if op == "wait" else {"job_id": job_id}
    with pytest.raises(protocol.ProtocolError) as caught:
        daemon.dispatch(op, args)
    return json.loads(protocol.encode(protocol.refuse("example", caught.value)))["error"]


@pytest.mark.parametrize("op", ["show", "why"])
def test_c17_1_retired_job_keeps_the_old_message_and_shows_the_restore_fix(archived, op, capsys):
    """C-15.10, C-16.2: old clients project just code, message and fix."""
    summary = retention_offload.read_summary(archived.root, ARCHIVED)
    assert (summary["state"], summary["rc"]) == ("failed", 23)
    assert summary["created_at"] == BUILT and summary["retired_at"] == PRUNED
    # A new archive needs no saved row to answer the lookup.
    (archived.root / "archive" / ARCHIVED / "rows.json").unlink()
    assert archived.dispatch("list", {"mine": "example"})["jobs"] == []
    assert Offline(archived.root).list_jobs(session="example") == []
    error = refusal(archived, op)
    old = DaemonError(**{key: error[key] for key in ("code", "message", "fix")})
    assert str(old) == f"unknown job {ARCHIVED}" and cli._unknown_job(old) == ARCHIVED
    assert old.fix == f"subfleet retention restore {ARCHIVED} --to <folder>"
    assert error["details"] == {"job_id": ARCHIVED, "retired_at": PRUNED, "state": "failed", "rc": 23}
    current = DaemonError(**error)
    assert cli._unknown_job(current) == ARCHIVED
    assert cli._daemon_error(current) == 2
    out, err = capsys.readouterr()
    assert not out and err.splitlines() == [
        f"subfleet: unknown job {ARCHIVED}",
        f"  This job was retired by retention at {PRUNED} (failed, rc=23). Its work is archived.",
        f"  fix: {old.fix}"]


def test_c15_10_named_wait_reads_summary_outside_store_and_waits_for_live_job(archived, monkeypatch):
    (archived.root / "archive" / ARCHIVED / "rows.json").unlink()
    add(archived, LIVE, state="running", created_at=PRUNED, session=HUB)
    entered, release = threading.Event(), threading.Event()
    read = retention_offload.retired_job
    held = []

    def slow_read(*args):
        store = archived.store
        held.append(store._holds_writer() or bool(getattr(store._local, "snapshot", None)))
        entered.set()
        assert release.wait(10)
        return read(*args)

    monkeypatch.setattr(retention_offload, "retired_job", slow_read)
    thread, out = in_thread(lambda: archived.dispatch("wait", {"job_ids": [LIVE, ARCHIVED], "deadline_s": 30}))
    try:
        assert entered.wait(5)
        other, listing = in_thread(lambda: archived.dispatch("list", {"mine": HUB}))
        other.join(5)
        assert not other.is_alive() and listing["answer"]["jobs"][0]["job_id"] == LIVE
        assert held == [False]
    finally:
        release.set()
    archived.store.update_job(LIVE, state="succeeded", rc=0, finished_at=PRUNED_AGAIN)
    archived._notify()
    thread.join(15)
    assert not thread.is_alive() and "error" not in out, out
    live, old = out["answer"]["jobs"]
    assert live["job_id"] == LIVE and live["state"] == "succeeded"
    assert old == {"job_id": ARCHIVED, "state": "failed", "rc": 23, "retired": True}


@pytest.mark.parametrize("bad", ["no-event", "other-event", "missing", "unreadable", "wrong-id", "running", "error"])
def test_c15_10_no_recorded_outcome_refuses_before_waiting(archived, bad, monkeypatch):
    add(archived, LIVE, state="running", created_at=PRUNED)
    path = archived.root / "archive" / ARCHIVED / "summary.json"
    if bad == "no-event":
        forget_prunes(archived)
    elif bad == "other-event":
        with archived.store.transaction() as conn:
            conn.execute("UPDATE events SET job_id=? WHERE kind='retention.pruned'", (LIVE,))
    elif bad == "missing":
        path.unlink()
    elif bad == "unreadable":
        path.write_text("{")
    elif bad == "error":
        def unavailable(*args):
            raise OSError("archive unavailable")
        monkeypatch.setattr(retention_offload, "retired_job", unavailable)
    else:
        change = {"job_id": LIVE} if bad == "wrong-id" else {"state": "running"}
        path.write_text(json.dumps({**json.loads(path.read_bytes()), **change}))
    with pytest.raises(protocol.ProtocolError) as error:
        archived.dispatch("wait", {"job_ids": [LIVE, ARCHIVED], "deadline_s": 10},
                          client_gone=lambda: pytest.fail("waited before validating all ids"))
    assert error.value.reason == "unknown-job" and int(error.value.code) == 2
    assert str(error.value) == f"unknown job {ARCHIVED}"


def test_c15_10_a_current_row_takes_precedence_over_a_prune(archived, monkeypatch):
    add(archived, ARCHIVED, state="succeeded", created_at=PRUNED_AGAIN)
    monkeypatch.setattr(retention_offload, "retired_job", lambda *a: pytest.fail("read an older archive"))
    job, = archived.dispatch("wait", {"job_ids": [ARCHIVED]})["jobs"]
    assert job["state"] == "succeeded" and job["rc"] == 0 and "retired" not in job


@pytest.mark.parametrize("as_json", [True, False])
def test_c17_7_batch_reports_a_retired_parent(archived, as_json, capsys):
    # Exercise the daemon's parent check and the batch reply path without submitting a job.
    batch = "nonexistent-batch"
    args = argparse.Namespace(batch=archived.root / "nonexistent.toml", request_id=batch,
                              json=as_json, detach=True, attach=False)
    child = protocol.SubmitArgs(request_id=f"{batch}-1", kind="dispatch", workdir=str(archived.root),
                                prompt_path="nonexistent.md", sandbox="read-only", name="nonexistent-child",
                                parent_job_id=ARCHIVED, batch={"id": batch, "label": batch, "index": 1, "size": 1})
    check_parent = _explain_retirement(type(archived)._validate_conflicts)
    with pytest.raises(protocol.ProtocolError) as caught:
        check_parent(archived, cli._asdict(child))
    error = json.loads(protocol.encode(protocol.refuse("nonexistent", caught.value)))["error"]
    assert cli._report_batch(args, [(child.name, child)], iter([DaemonError(**error)]),
                             root=archived.root, label=batch, batch_id=batch) == 2
    out, err = capsys.readouterr()
    fix = f"subfleet retention restore {ARCHIVED} --to <folder>"
    if as_json:
        assert not err and json.loads(out) == {
            "batch": batch, "label": batch, "index": 1, "name": child.name, "workdir": child.workdir,
            "request_id": child.request_id, "job_id": None, "outcome": "refused",
            "error": f"unknown job {ARCHIVED}", "rc": 2,
            "ok": False, "code": 2, "message": f"unknown job {ARCHIVED}",
            "fix": fix, "details": {"job_id": ARCHIVED, "retired_at": PRUNED, "state": "failed", "rc": 23}}
    else:
        assert not out and err.splitlines() == [
            f"subfleet run --batch: {batch} · 0 of 1 submitted · batch {batch}",
            f"  [1] nonexistent-child NOT submitted (rc 2): unknown job {ARCHIVED} · "
            f"This job was retired by retention at {PRUNED} (failed, rc=23). Its work is archived. · fix: {fix}"]


@pytest.fixture
def reused(archived, monkeypatch):
    # The store can stamp the event a second after the summary was written.
    monkeypatch.setattr(store, "utc_now", lambda: PRUNED_AGAIN)
    add(archived, ARCHIVED, state="succeeded", created_at="2000-01-05T00:00:00Z")
    assert retire_everything_finished(archived)["pruned"] == [ARCHIVED]
    return archived


def test_c17_1_latest_prune_selects_the_archive_and_restore_name(reused):
    name = f"{ARCHIVED}.2"
    assert retention_offload.read_summary(reused.root, name)["retired_at"] == PRUNED
    error = refusal(reused)
    assert error["details"] == {"job_id": ARCHIVED, "archive": name, "retired_at": PRUNED_AGAIN,
                                "state": "succeeded", "rc": 0}
    assert DaemonError(**error).fix == f"subfleet retention restore {name} --to <folder>"
    answer = reused.dispatch("wait", {"job_ids": [ARCHIVED]})
    assert answer["jobs"] == [{"job_id": ARCHIVED, "state": "succeeded", "rc": 0, "retired": True}]
    # A mismatched summary must never send the caller to the earlier job.
    path = reused.root / "archive" / name / "summary.json"
    path.write_text(json.dumps({**json.loads(path.read_bytes()), "job_id": "nonexistent-other"}))
    assert refusal(reused) == {"code": 2, "message": f"unknown job {ARCHIVED}", "fix": None}
    assert refusal(reused, "wait") == refusal(reused)


def forget_prunes(daemon):
    with daemon.store.transaction() as conn:
        conn.execute("DELETE FROM events WHERE kind='retention.pruned' AND job_id=?", (ARCHIVED,))


def test_c17_1_reused_id_without_events_lists_archives_instead_of_guessing(reused, capsys):
    forget_prunes(reused)
    names = [ARCHIVED, f"{ARCHIVED}.2"]
    error = refusal(reused)
    assert error["details"] == {"job_id": ARCHIVED, "archives": names} and error["fix"] is None
    assert cli._daemon_error(DaemonError(**error)) == 2
    assert capsys.readouterr().err.splitlines() == [
        f"subfleet: unknown job {ARCHIVED}", f"  Several archives exist for this job ID: {', '.join(names)}."]


@pytest.mark.parametrize("failure", ["import", "lookup", "render"])
def test_c17_1_failed_lookup_preserves_the_whole_refusal(archived, monkeypatch, failure):
    def fail(*args):
        raise RuntimeError("unavailable")

    with monkeypatch.context() as patch:
        if failure == "import":
            patch.setitem(sys.modules, "subfleet.retention_offload", None)
        elif failure == "lookup":
            patch.setattr(retention_offload, "retired_job", fail)
        else:
            patch.setattr(refusals, "render", fail)
        with pytest.raises(protocol.ProtocolError) as caught:
            archived.dispatch("show", {"job_id": ARCHIVED})
    exc = caught.value
    assert exc.details == {"job_id": ARCHIVED} and exc.fix is None
    assert json.loads(protocol.encode(protocol.refuse("nonexistent", exc)))["error"] == {
        "code": 2, "message": f"unknown job {ARCHIVED}", "fix": None}


@pytest.fixture
def legacy(archived):
    path = archived.root / "archive" / ARCHIVED / "summary.json"
    summary = retention_offload.read_summary(archived.root, ARCHIVED)
    for key in ("retired_at", "state", "rc"):
        summary.pop(key, None)
    path.write_text(json.dumps(summary))
    return archived


def test_c17_1_older_summary_uses_prune_time_or_labels_archive_time(legacy, capsys):
    outcome = {"job_id": ARCHIVED, "state": "failed", "rc": 23}
    assert refusal(legacy)["details"] == {**outcome, "retired_at": PRUNED}
    assert legacy.dispatch("wait", {"job_ids": [ARCHIVED]})["jobs"] == [{**outcome, "retired": True}]
    forget_prunes(legacy)
    # Even the only remaining archive can have a collision suffix.
    folder = legacy.root / "archive" / ARCHIVED
    name = f"{ARCHIVED}.3"
    folder.rename(folder.with_name(name))
    error = refusal(legacy)
    assert refusal(legacy, "wait") == error
    assert error["details"] == {**outcome, "archived_at": BUILT, "archive": name}
    assert error["fix"] == f"subfleet retention restore {name} --to <folder>"
    assert cli._daemon_error(DaemonError(**error)) == 2
    assert capsys.readouterr().err.splitlines()[1] == (
        f"  This job was retired by retention (failed, rc=23). Its work was archived at {BUILT}.")


@pytest.mark.parametrize("outcome", [None, {"rc": 23}, {"state": "running"}, {"state": "failed", "rc": True}])
def test_c17_1_bad_saved_outcome_keeps_the_archive_hint(legacy, outcome):
    path = legacy.root / "archive" / ARCHIVED / "rows.json"
    saved = json.loads(path.read_bytes())
    if outcome is not None:
        saved["rows"]["jobs"] = [{"job_id": ARCHIVED, **outcome}]
    path.write_text(json.dumps(saved) if outcome is not None else "[]")
    error = refusal(legacy)
    assert refusal(legacy, "wait") == error
    assert error["details"] == {"job_id": ARCHIVED, "retired_at": PRUNED, "state": None, "rc": None}
    assert error["fix"] == f"subfleet retention restore {ARCHIVED} --to <folder>"


def test_c16_2_retirement_details_are_checked_on_both_sides(archived):
    error = refusal(archived)
    for change in ({"job_id": "../elsewhere"}, {"state": "free text"}, {"retired_at": "bad time"},
                   {"archive": f"../{ARCHIVED}"}, {"archive": ARCHIVED + ".2\n"}, {"archived_at": BUILT},
                   {"rc": True}, {"extra": "private"}):
        details = {**error["details"], **change}
        assert DaemonError(**{**error, "details": details}).details is None
        refused = protocol.ProtocolError("private", reason="unknown-job", details=details)
        wire = protocol.refuse("example", refused).error
        assert wire.details is wire.fix is None


def test_c17_1_missing_or_unrelated_archive_is_an_ordinary_unknown_job(archived):
    path = archived.root / "archive" / ARCHIVED / "summary.json"
    wrong_job = {**retention_offload.read_summary(archived.root, ARCHIVED), "job_id": "other"}
    for invalid in (json.dumps(wrong_job), '{', '[]', None):
        if invalid is None:
            path.unlink()
        else:
            path.write_text(invalid)
        assert refusal(archived) == {"code": 2, "message": f"unknown job {ARCHIVED}", "fix": None}


# --- the resolvers, deterministically ------------------------------------------

def test_c15_10_wait_last_skips_its_job_when_retention_retires_it(state_daemon):  # noqa: F811
    """C-15.10 `--last` resolves through `list` too: its one job, retired under the poll, is
    skipped and named, and there is nothing left to wait for."""
    daemon, _ = state_daemon
    add(daemon, OLD, created_at="2026-10-06T00:44:17Z", session=HUB)
    with retiring(daemon, [OLD]):
        answer = daemon.dispatch("wait", {"last": True, "deadline_s": 0})
    assert answer == {"jobs": [], "timeout": False, "retired": [OLD]}


def test_c15_10_a_job_retired_before_the_poll_is_neither_listed_nor_named(state_daemon):  # noqa: F811
    """C-15.10 a poll names only what it resolved: a job retired before it started is not in
    `list`, so it is neither waited on nor reported, and nothing is left to wait for."""
    daemon, _ = state_daemon
    add(daemon, OLD, created_at="2026-10-06T00:44:17Z", session=HUB)
    retire_rows(daemon, OLD)
    assert daemon.dispatch("wait", {"mine": HUB, "deadline_s": 0}) == {"jobs": [], "timeout": False}


@pytest.mark.parametrize("beside", [{}, {"mine": HUB}, {"last": True}], ids=["alone", "beside-mine", "beside-last"])
@pytest.mark.parametrize("when", ["before", "during"])
def test_c15_10_a_named_job_without_an_archive_is_still_unknown(state_daemon, beside, when):  # noqa: F811
    """C-15.10, C-17.3 a named id is never skipped, whatever resolver rides beside it, and
    whether its row went before the poll or during it."""
    daemon, _ = state_daemon
    add(daemon, OLD, created_at="2026-10-06T00:44:17Z", session=HUB)
    request = {"job_ids": [OLD], "deadline_s": 0, **beside}
    if when == "before":
        retire_rows(daemon, OLD)
        with pytest.raises(protocol.ProtocolError) as error:
            daemon.dispatch("wait", request)
    else:
        with retiring(daemon, [OLD]), pytest.raises(protocol.ProtocolError) as error:
            daemon.dispatch("wait", request)
    assert error.value.reason == "unknown-job" and int(error.value.code) == 2
    assert str(error.value) == f"unknown job {OLD}"


# --- the property ----------------------------------------------------------------

#: What happens to each of the session's detached jobs: it ended, it still runs,
#: retention retired it before the poll, or retention retired it during the poll.
FATES = ("ended", "running", "retired-before", "retired-during")
JOBS = st.lists(st.tuples(st.sampled_from(FATES), st.sampled_from(TERMINAL)), max_size=8)
#: Rows a resolver must never answer with: the session's turn jobs, and another
#: session's jobs, one of them retired during the poll.
NOISE = st.lists(st.sampled_from(("turn-ended", "turn-queued", "other-ended", "other-retired-during")),
                 max_size=4)
EXAMPLE = itertools.count()


def lay_out(daemon, fates, noise):
    """Add one example's rows, each id unique to it, and return them by fate."""
    n = next(EXAMPLE)
    session = f"sess-prop-{n}"
    by_fate: dict[str, list[str]] = {fate: [] for fate in FATES}
    by_fate["noise-retired-during"] = []
    states: dict[str, str] = {}
    for k, (fate, ended) in enumerate(fates):
        job_id = f"20261102-120000-x{n}-j{k}"
        state = "running" if fate == "running" else ended
        add(daemon, job_id, state=state, created_at=f"2026-11-02T12:{k:02d}:00Z", session=session)
        by_fate[fate].append(job_id)
        states[job_id] = state
    for k, shape in enumerate(noise):
        job_id = f"20261102-130000-x{n}-n{k}"
        created_at = f"2026-11-02T13:{k:02d}:00Z"
        if shape.startswith("turn"):
            add(daemon, job_id, kind="turn", state="queued" if shape == "turn-queued" else "succeeded",
                created_at=created_at, session=session)
        else:
            add(daemon, job_id, created_at=created_at, session=f"sess-other-{n}")
            if shape == "other-retired-during":
                by_fate["noise-retired-during"].append(job_id)
    for job_id in by_fate["retired-before"]:
        retire_rows(daemon, job_id)
    return session, by_fate, states


@given(fates=JOBS, noise=NOISE)
@settings(max_examples=150, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture])
def test_c15_10_property_wait_mine_waits_exactly_on_the_live_jobs(state_daemon, fates, noise):  # noqa: F811
    """C-15.10 for any mix of live and retired jobs: `wait --mine` never raises, answers with
    exactly the live ones once they have all ended, and names exactly the jobs retired under
    its poll; a turn or another session's job is never in either."""
    daemon, _ = state_daemon
    session, by_fate, states = lay_out(daemon, fates, noise)
    during = by_fate["retired-during"] + by_fate["noise-retired-during"]
    with retiring(daemon, during):
        answer = daemon.dispatch("wait", {"mine": session, "deadline_s": 0})
    named_retired = {"retired": sorted(by_fate["retired-during"])} if by_fate["retired-during"] else {}
    if by_fate["running"]:
        assert answer == {"timeout": True, **named_retired}
        return
    assert answer["timeout"] is False
    assert {key: value for key, value in answer.items() if key == "retired"} == named_retired
    answered = {job["job_id"]: job["state"] for job in answer["jobs"]}
    assert answered == {job_id: states[job_id] for job_id in by_fate["ended"]}


@given(fates=JOBS.filter(bool), picks=st.lists(st.booleans(), min_size=8, max_size=8),
       recorded=st.lists(st.booleans(), min_size=8, max_size=8))
@settings(max_examples=150, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture])
def test_c15_10_property_named_wait_fails_exactly_for_missing_outcomes(state_daemon, fates, picks, recorded):  # noqa: F811
    """C-15.10, C-17.3 each missing row needs its own recorded outcome."""
    daemon, _ = state_daemon
    session, by_fate, states = lay_out(daemon, fates, [])
    every = [job_id for fate in FATES for job_id in by_fate[fate]]
    named = [job_id for job_id, pick in zip(sorted(every), picks) if pick] or sorted(every)[:1]
    gone = set(by_fate["retired-before"]) | set(by_fate["retired-during"])
    saved = {j for j, keep in zip(sorted(gone), recorded) if keep}
    for job_id in saved:
        folder = daemon.root / "archive" / job_id
        folder.mkdir(parents=True)
        (folder / "summary.json").write_text(json.dumps(
            {"job_id": job_id, "created_at": BUILT, "state": states[job_id], "rc": None}))
    missing = (gone - saved) & set(named)
    with retiring(daemon, by_fate["retired-during"]):
        if missing:
            with pytest.raises(protocol.ProtocolError) as error:
                daemon.dispatch("wait", {"job_ids": named, "mine": session, "deadline_s": 0})
            assert error.value.reason == "unknown-job" and int(error.value.code) == 2
            assert str(error.value).removeprefix("unknown job ") in missing
            return
        answer = daemon.dispatch("wait", {"job_ids": named, "mine": session, "deadline_s": 0})
    assert "retired" not in answer
    if any(states[job_id] == "running" for job_id in named):
        assert answer == {"timeout": True}
    else:
        assert {job["job_id"] for job in answer["jobs"]} == set(named)
        assert {job["job_id"]: job["state"] for job in answer["jobs"]} == {j: states[j] for j in named}
        assert {job["job_id"] for job in answer["jobs"] if job.get("retired")} == saved & set(named)
