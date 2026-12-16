"""C-4.5, C-5.8a. Real admission and settlement with synthetic rows and no guardian."""

from contextlib import contextmanager
import json
import os
import threading

import pytest

from subfleet import daemon as module
from subfleet.contracts import ClockSource, Closure, ClosureReason, Outcome, OutcomeClass
from subfleet.daemon import Daemon, after
from tests.fake.test_admission_latency import submit_turn
from tests.fake.test_lane_fault import LaneRefuses, Transient, add_lane, finish, notice
from tests.fake.test_state_contract import reserve, state_daemon  # noqa: F401
from tests.fake_adapter import FakeAdapter


@pytest.fixture(autouse=True)
def non_repository(monkeypatch):
    """These synthetic folders have no Git checkout, including under a developer's build tree."""
    for name in ("git_head", "git_toplevel", "git_common_dir"):
        monkeypatch.setattr(module, name, lambda *_args, **_options: None)


def due(daemon, harness, kind, index=0):
    if kind == "turn":
        return submit_turn(daemon, harness, index)
    return daemon.dispatch("submit", harness.submit_args(max_attempts=1))["job_id"]


def snapshot(daemon, job):
    return json.dumps([daemon.store.query(f"SELECT * FROM {table} WHERE job_id=? ORDER BY rowid", (job,))
                       for table in ("jobs", "attempts", "decisions", "events")]).encode()


@pytest.mark.parametrize("kind", ["detached", "turn"])
@pytest.mark.parametrize("stop", ["between-jobs", "after-route", "before-transaction", "writer-lock", "in-check",
                                  "during-reservation"])
def test_stop_pass(state_daemon, monkeypatch, kind, stop):
    daemon, harness = state_daemon
    jobs = [due(daemon, harness, kind, i) for i in range(5)]
    if stop in ("after-route", "during-reservation"):
        daemon.store.update_job(jobs[0], state="waiting", wait_reason="capacity", next_check_at=after(-60))
    before = {job: snapshot(daemon, job) for job in jobs}
    routes, reservations, transactions, checks = [], [], [], []
    prepare, transaction = daemon._prepare_route, daemon.store.transaction
    stands, desktop = daemon._route_stands, daemon._record_desktop_use
    audit = daemon.store.audit_as

    def boundary(name, job_id, attempt_id=None):
        if name == "reserved":
            reservations.append(job_id)
            if stop == "between-jobs" and len(reservations) == 2:
                daemon.stopping.set()

    def route(job, *args):
        routes.append(job["job_id"])
        result = prepare(job, *args)
        if stop == "after-route":
            daemon.stopping.set()
        return result

    def record():
        desktop()
        if routes and stop == "before-transaction":
            daemon.stopping.set()

    @contextmanager
    def acquire(name, *args, **kwargs):
        with transaction(name, *args, **kwargs) as tx:
            if name == module.ADMISSION_EVENT:
                transactions.append(kwargs["job_id"])
                if stop == "writer-lock":
                    daemon.stopping.set()
            yield tx

    def check(*args):
        checks.append(stop)
        result = stands(*args)
        if stop == "in-check":
            daemon.stopping.set()
        return result

    def writing(name, *args, **kwargs):
        audit(name, *args, **kwargs)
        if name == module.RESERVATION_EVENT and stop == "during-reservation":
            daemon.stopping.set()

    monkeypatch.setattr(daemon.store, "audit_as", writing)
    monkeypatch.setattr(daemon, "_boundary", boundary)
    monkeypatch.setattr(daemon, "_prepare_route", route)
    monkeypatch.setattr(daemon, "_record_desktop_use", record)
    monkeypatch.setattr(daemon.store, "transaction", acquire)
    monkeypatch.setattr(daemon, "_route_stands", check)
    daemon._admit_kind(kind)
    count = 2 if stop == "between-jobs" else 0
    assert daemon.stopping.is_set()
    assert routes == jobs[:count or 1]
    assert transactions == jobs[:1 if stop in ("writer-lock", "in-check", "during-reservation") else count]
    assert len(checks) == (1 if stop in ("in-check", "during-reservation") else count)
    assert reservations == jobs[:count]
    for job in jobs[count:]:
        assert snapshot(daemon, job) == before[job]
        assert job not in daemon._holds


def test_due_workspace_wait_clears_on_placement(state_daemon):
    daemon, harness = state_daemon
    job = due(daemon, harness, "detached")
    daemon.store.update_job(job, state="waiting", wait_reason="workspace", next_check_at=after(-60))
    daemon._admit()
    row = daemon.store.get_job(job)
    assert (row["state"], row["wait_reason"], row["next_check_at"]) == ("running", None, None)
    events = daemon.store.query("SELECT kind FROM events WHERE job_id=? AND kind='job.workspace_ready'", (job,))
    assert len(events) == 1


def test_a_workspace_wait_that_ended_before_the_stop_stays_ended(state_daemon, monkeypatch):
    """The folder is ready whether or not the daemon stops, so the job is queued with nothing reserved."""
    daemon, harness = state_daemon
    job = due(daemon, harness, "detached")
    daemon.store.update_job(job, state="waiting", wait_reason="workspace", next_check_at=after(-60))
    prepare = daemon._prepare_route

    def route(*args):
        result = prepare(*args)
        daemon.stopping.set()
        return result
    monkeypatch.setattr(daemon, "_prepare_route", route)
    daemon._admit()
    row = daemon.store.get_job(job)
    assert (row["state"], row["wait_reason"], row["next_check_at"]) == ("queued", None, None)
    assert not daemon.store.list_attempts(job) and not daemon.store.query("SELECT 1 FROM decisions WHERE job_id=?", (job,))


def test_close_does_no_more_admission_work(state_daemon, monkeypatch):
    """Pause the worker at a route until close sets stopping. Count work, never seconds."""
    daemon, harness = state_daemon
    jobs = [due(daemon, harness, "detached") for _ in range(5)]
    steps, drains = [], []
    routed = threading.Event()
    prepare, stands = daemon._prepare_route, daemon._route_stands

    def pause(job, *args):
        decision = prepare(job, *args)
        steps.append(job["job_id"])
        routed.set()
        assert daemon.stopping.wait(30)
        return decision

    def recheck(*args):
        steps.append("reservation check")
        return stands(*args)

    pools = (daemon.requests, daemon.lookups, daemon.waiters, daemon.workers, daemon.pushes)
    for pool in pools:
        def drain(*args, shutdown=pool.shutdown, **kwargs):
            drains.append(kwargs)
            return shutdown(*args, **kwargs)
        monkeypatch.setattr(pool, "shutdown", drain)
    monkeypatch.setattr(daemon, "_prepare_route", pause)
    monkeypatch.setattr(daemon, "_route_stands", recheck)
    future = daemon.workers.submit(daemon._admit)
    assert routed.wait(30)
    daemon.close()
    future.result()
    assert steps == jobs[:1]
    assert drains == [{"wait": True, "cancel_futures": True}] * 5
    assert not daemon._pending_launches
    assert [harness.job(job)["state"] for job in jobs] == ["queued"] * 5


def next_attempt(daemon, job):
    daemon._admit()
    attempt = daemon.store.list_attempts(job)[-1]
    assert attempt["state"] == "reserved"
    daemon._pending_launches.remove(attempt["attempt_id"])
    return attempt


def evidence(daemon, attempt):
    return json.loads(daemon.store.get_attempt(attempt["attempt_id"])["evidence_json"])


def accounting(daemon, job, seq, phrase):
    show = daemon.dispatch("show", {"job_id": job, "activity": True})
    why = daemon.dispatch("why", {"job_id": job, "activity": True})
    matches = [line for line in show["attempt_accounting"] if line.startswith(f"attempt a{seq} ")]
    assert len(matches) == 1
    line = matches[0]
    assert phrase in line and "not counted against max_attempts" in line
    assert line in why["queue"] and line in why["text"]
    return line


def test_restarts_bound_unused_reservations(state_daemon):
    daemon, harness = state_daemon
    job = due(daemon, harness, "detached")
    lines = []
    try:
        for seq in range(1, 5):
            daemon._admit()
            attempt = daemon.store.list_attempts(job)[-1]
            assert attempt["seq"] == seq and attempt["attempt_id"] in daemon._pending_launches
            assert not (harness.root / "jobs" / job / f"a{seq}").exists()
            daemon.close()
            daemon = Daemon(harness.root)
            daemon._process_attempt(attempt["attempt_id"])
            row = daemon.store.get_job(job)
            if seq < 4:
                assert row["state"] == "queued" and row["rc"] is None
                assert evidence(daemon, attempt)["not_counted"] == "reserved-no-launch"
                lines.append(accounting(daemon, job, seq, "never launched"))
            else:
                assert (row["state"], row["rc"]) == ("failed", 1)
                assert "not_counted" not in evidence(daemon, attempt)
                assert all(line in notice(daemon, job) for line in lines)
    finally:
        daemon.close()


def test_recovered_single_attempt_can_succeed(state_daemon):
    daemon, harness = state_daemon
    job, first, _ = reserve(daemon, harness, max_attempts=1)
    daemon._process_attempt(first["attempt_id"])
    retry = next_attempt(daemon, job)
    assert retry["seq"] == 2
    finish(daemon, retry, FakeAdapter, rc=0)
    assert daemon.store.get_job(job)["accepted_attempt_id"] == retry["attempt_id"]
    assert accounting(daemon, job, 1, "never launched") in notice(daemon, job)


@pytest.mark.parametrize("uncertain", ["guardian_pid", "pgid", "boot_id", "proc_start", "child_pid", "started_at",
                                       "launch.json", "start.json", "exit.json", "link", "unreadable", "missing",
                                       "invalid", "capability", "starting", "turn"])
def test_doubtful_reservation_is_charged(state_daemon, monkeypatch, uncertain):
    daemon, harness = state_daemon
    job, attempt, directory = reserve(daemon, harness, max_attempts=1)
    aid = attempt["attempt_id"]
    detail = "reserved-no-launch"
    if uncertain.endswith(".json"):
        (directory / uncertain).write_text("unreadable receipt")
    elif uncertain == "link":
        directory.rmdir()
        directory.symlink_to(directory.parent / "missing-directory")
    elif uncertain == "unreadable":
        real = os.scandir

        def denied(path):
            if isinstance(path, int) and os.fstat(path).st_ino == directory.stat().st_ino:
                raise PermissionError("fixture")
            return real(path)
        monkeypatch.setattr(os, "scandir", denied)
    elif uncertain in ("missing", "invalid"):
        daemon.store.update_attempt(aid, evidence_json=None if uncertain == "missing" else "{")
    elif uncertain == "turn":
        with daemon.store.transaction("fixture.turn") as tx:
            tx.execute("UPDATE jobs SET kind='turn' WHERE job_id=?", (job,))
    elif uncertain == "starting":
        detail = "starting-no-receipt"
    else:
        daemon.store.update_attempt(aid, **{uncertain: "none" if uncertain == "capability" else 987654321})
    daemon._unlaunched(attempt, detail)  # deliberately pass the stale reservation
    assert daemon.store.get_job(job)["state"] == "failed"
    assert "not_counted" not in (daemon.store.get_attempt(aid)["evidence_json"] or "")


def limit(first, answered=False):
    class Refusal(FakeAdapter):
        def classify(self, attempt_dir, launch, exit_info):
            return Outcome(OutcomeClass.LIMITED, "fixture limit", evidence={"model_answered": answered},
                           closure=Closure(first["lane_id"], "account", after(3600), ClosureReason.PROVIDER_LIMIT,
                                           ClockSource.REPORTED, "fixture"))
    return Refusal


def test_limit_once_across_restart(state_daemon):
    daemon, harness = state_daemon
    job, first, _ = reserve(daemon, harness, max_attempts=1)
    finish(daemon, first, limit(first), rc=4)
    assert daemon.store.get_job(job)["state"] == "waiting"
    closure = daemon.store.one("SELECT lane_id FROM closures")
    assert closure and closure["lane_id"] == first["lane_id"]
    assert first["lane_id"] in daemon._retry_pin(daemon.store.get_job(job))[1]
    assert evidence(daemon, first)["not_counted"] == "limited"
    line = accounting(daemon, job, 1, "limited before the model answered")
    daemon.close()
    daemon = Daemon(harness.root)
    try:
        add_lane(daemon, harness, "fixture-away")
        second = next_attempt(daemon, job)
        assert second["lane_id"] == "fixture-away"
        assert first["lane_id"] in json.loads(daemon.store.get_job(job)["exclusions"])
        finish(daemon, second, limit(second), rc=4)
        assert "not_counted" not in evidence(daemon, second)
        row = daemon.store.get_job(job)
        assert (row["state"], row["rc"]) == ("failed", 4)
        assert line in notice(daemon, job)
    finally:
        daemon.close()


@pytest.mark.parametrize("case", ["answered", "unknown", "pinned", "changed", "moved", "unverified", "clean", "turn"])
def test_limit_conditions(state_daemon, monkeypatch, case):
    daemon, harness = state_daemon
    pin = {"pinned_lane": "codex-1"} if case == "pinned" else {}
    job, first, _ = reserve(daemon, harness, max_attempts=3 if pin else 1, **pin)
    if case in ("changed", "moved", "unverified", "clean"):
        daemon.store.update_job(job, sandbox="workspace-write", workdir_head="fixture-head")
        artifact = {"role": "salvage", "path": "refs/fixture/missing", "sha256": "0" * 64, "bytes": 0}
        monkeypatch.setattr(daemon, "_salvage", lambda *_: (
            [artifact] if case == "changed" else [], "new-head" if case == "moved" else "fixture-head",
            {"salvage_error": "fixture"} if case == "unverified" else {}))
    elif case == "turn":
        with daemon.store.transaction("fixture.turn") as tx:
            tx.execute("UPDATE jobs SET kind='turn' WHERE job_id=?", (job,))
        monkeypatch.setattr(daemon, "_turn_trees", lambda *_: None)
        monkeypatch.setattr(daemon.conversations, "adapter", lambda _: limit(first)())
    answered = {"answered": True, "unknown": None}.get(case, False)
    finish(daemon, first, limit(first, answered), rc=4)
    row = daemon.store.get_job(job)
    assert daemon.store.get_attempt(first["attempt_id"])["outcome_class"] == "limited"
    assert ("not_counted" in evidence(daemon, first)) == (case == "clean")
    assert (row["state"], row["rc"]) == (("waiting", None) if case == "clean" else ("failed", 4))


@pytest.mark.parametrize("last", ["dead", "transient"])
def test_independent_allowances(state_daemon, last, monkeypatch):
    daemon, harness = state_daemon
    counted = set()
    original = daemon._uncharged

    def count(conn, job_id, *, before, reason=None):
        assert conn is daemon.store.connection and conn.in_transaction
        counted.add(reason)
        return original(conn, job_id, before=before, reason=reason)
    monkeypatch.setattr(daemon, "_uncharged", count)
    job, first, _ = reserve(daemon, harness, max_attempts=2)
    for lane in ("fixture-away", "fixture-other"):
        add_lane(daemon, harness, lane)
    daemon._process_attempt(first["attempt_id"])
    second = next_attempt(daemon, job)
    finish(daemon, second, limit(second), rc=4)
    assert daemon._moved_on_from(job) == 0
    third = next_attempt(daemon, job)
    finish(daemon, third, LaneRefuses)
    assert daemon._moved_on_from(job) == 1
    assert evidence(daemon, third)["lane_fault"]["seq"] == 3
    assert not daemon.store.get_lane(third["lane_id"]).enabled
    fourth = next_attempt(daemon, job)
    if last == "dead":
        finish(daemon, fourth, LaneRefuses)
        assert evidence(daemon, fourth)["auth_dead_again"]["lane_left_enabled"]
        assert daemon.store.get_lane(fourth["lane_id"]).enabled
        assert daemon.store.get_job(job)["rc"] == 5
    else:
        finish(daemon, fourth, Transient)
        assert daemon.store.get_job(job)["state"] == "waiting"
        daemon.store.update_job(job, next_check_at=None)
        fifth = next_attempt(daemon, job)
        finish(daemon, fifth, Transient)
        assert daemon.store.get_job(job)["state"] == "failed"
    assert {None, "reserved-no-launch", "limited", "lane_fault"} <= counted
    assert "attempt a3: lane" in notice(daemon, job)
