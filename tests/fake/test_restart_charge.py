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


@pytest.mark.parametrize("source", ["memory", "restart"])
@pytest.mark.parametrize("refusal", ["limited", "auth-dead"])
def test_live_answer_outweighs_replaced_stream(state_daemon, monkeypatch, source, refusal):
    from subfleet.adapters.codex import CodexAdapter
    from tests.fake.test_state_contract import receipt_fixture

    daemon, harness = state_daemon
    job, first, directory = reserve(daemon, harness, max_attempts=1)
    daemon.store.update_job(job, sandbox="workspace-write", full_access=1, workdir_head="nonexistent-head")
    aid = first["attempt_id"]
    monkeypatch.setattr(daemon, "_adapter", lambda _: CodexAdapter())
    (directory / "stdout").write_text('{"type":"item.completed","item":{"type":"command_execution"}}\n')
    daemon._read_answer(first, directory)
    assert aid in daemon._attempt_answers
    assert daemon.store.one("SELECT 1 FROM events WHERE attempt_id=? AND kind='lane.answered'", (aid,))
    if source == "restart":
        daemon.close()
        monkeypatch.setattr(module, "ANSWER_SEED_ROWS", 0)  # outside the bounded pilot cache
        daemon = Daemon(harness.root)
        assert aid not in daemon._attempt_answers
    else:
        with daemon.store.transaction("fixture.memory_only") as tx:
            tx.execute("DELETE FROM events WHERE attempt_id=? AND kind='lane.answered'", (aid,))
    try:
        monkeypatch.setattr(daemon, "_salvage", lambda *_: ([], "nonexistent-head", {}))
        monkeypatch.setattr(daemon, "_adapter", lambda _: CodexAdapter() if refusal == "limited" else LaneRefuses())
        exited = receipt_fixture(daemon, first, directory, rc=4)
        (directory / "start.json").write_text(json.dumps({"lane_id": first["lane_id"]}))
        (directory / "stream.jsonl").write_text('{"type":"turn.failed","error":{"message":"usage limit reached"}}\n')
        daemon._finalize(exited)
        assert daemon.store.get_attempt(aid)["outcome_class"] == refusal
        assert daemon.store.get_job(job)["state"] == "failed"
        assert evidence(daemon, first)["classification"]["model_answered"] is True
        assert not {"not_counted", "lane_fault"} & evidence(daemon, first).keys()
        daemon._admit()
        assert len(daemon.store.list_attempts(job)) == 1
    finally:
        if source == "restart":
            daemon.close()


@pytest.mark.parametrize("broken", ["[]", "null", '"nonexistent"', "{"])
def test_uncertain_ownership_is_retried(state_daemon, broken):
    daemon, harness = state_daemon
    _, first, _ = reserve(daemon, harness)
    aid = first["attempt_id"]
    daemon.store.update_attempt(aid, state="running", evidence_json=broken)
    with pytest.raises((TypeError, ValueError, AttributeError)):
        daemon._v1_owned(aid)
    assert aid not in daemon._native
    daemon.store.update_attempt(aid, evidence_json='{"imported_external":true}')
    assert daemon._v1_owned(aid)
    daemon.store.update_attempt(aid, evidence_json='{"imported_external":false}')
    assert not daemon._v1_owned(aid) and aid in daemon._native


@pytest.mark.parametrize("broken", ["{", "[]"])
def test_malformed_history_settles_and_survives(state_daemon, broken):
    daemon, harness = state_daemon
    job, first, _ = reserve(daemon, harness, max_attempts=2)
    daemon.store.update_attempt(first["attempt_id"], evidence_json=broken)
    if broken == "{":
        daemon._process_attempt(first["attempt_id"])
    else:
        daemon._unlaunched(first, "reserved-no-launch")
    assert daemon.store.get_job(job)["state"] == "queued"
    second = next_attempt(daemon, job)
    daemon.store.update_attempt(second["attempt_id"], capability="none")
    for _ in range(2):
        daemon._process_attempt(second["attempt_id"])
    assert daemon.store.get_job(job)["state"] == "failed"
    assert "attempt a1" in notice(daemon, job)
    assert daemon.store.list_attempts(job)[0]["evidence_json"] == broken
    writer = {**daemon.store.get_job(job), "sandbox": "workspace-write"}
    assert daemon._pin_baseline(writer, daemon.store.list_attempts(job)[:1], writer["workdir"], None, None, []) is None


@pytest.mark.parametrize("kind", ["turn", "detached"])
def test_stop_before_commit(state_daemon, monkeypatch, kind):
    daemon, harness = state_daemon
    jobs = [due(daemon, harness, kind, i) for i in range(2)]
    before = [snapshot(daemon, job) for job in jobs]
    transaction = daemon.store.transaction

    @contextmanager
    def precommit(name, *args, **kwargs):
        with transaction(name, *args, **kwargs) as tx:
            yield tx
            if name == module.ADMISSION_EVENT:
                assert tx.execute("SELECT 1 FROM attempts WHERE job_id=?", (jobs[0],)).fetchone()
                daemon.stopping.set()

    monkeypatch.setattr(daemon.store, "transaction", precommit)
    daemon._admit_kind(kind)
    assert daemon.stopping.is_set()
    assert [snapshot(daemon, job) for job in jobs] == before
    assert not daemon._pending_launches and not daemon._busy
    daemon.close()
    restarted = Daemon(harness.root)
    try:
        restarted._admit_kind(kind)
        assert restarted.store.get_job(jobs[0])["state"] == "running"
    finally:
        restarted.close()


def test_provider_exclusion_grace_and_remedy(state_daemon, monkeypatch):
    daemon, harness = state_daemon
    job, first, _ = reserve(daemon, harness, max_attempts=1)
    finish(daemon, first, limit(first), rc=4)
    daemon._admit()
    row = daemon.store.get_job(job)
    assert row["state"] == "waiting" and row["next_check_at"] > module.utcnow()
    monkeypatch.setattr(module, "utcnow", lambda: row["next_check_at"])
    daemon._admit()
    assert daemon.store.get_job(job)["rc"] == 3
    message = notice(daemon, job)
    assert "provider limit" in message and "(-x)" not in message
    assert "another lane" in message and "reset" in message


def test_unused_reservations_keep_transient_pin_and_verdict(state_daemon):
    daemon, harness = state_daemon
    job, first, _ = reserve(daemon, harness, max_attempts=2)
    finish(daemon, first, Transient)
    daemon.store.update_job(job, next_check_at=None)
    for _ in range(2):
        unused = next_attempt(daemon, job)
        daemon._process_attempt(unused["attempt_id"])
    add_lane(daemon, harness, "nonexistent-alternative", measured=True)
    retry = next_attempt(daemon, job)
    assert (retry["lane_id"], retry["model_requested"]) == (first["lane_id"], first["model_requested"])
    assert daemon._retry_verdicts[job] == (first["attempt_id"], True)


def test_offline_and_status_account_for_all_allowances(state_daemon):
    from subfleet import status_json
    from subfleet.offline import Offline

    daemon, harness = state_daemon
    job = daemon.dispatch("submit", harness.submit_args(max_attempts=3))["job_id"]
    for _ in range(3):
        unused = next_attempt(daemon, job)
        daemon._process_attempt(unused["attempt_id"])
    limited = next_attempt(daemon, job)
    finish(daemon, limited, limit(limited), rc=4)
    for lane in ("nonexistent-second", "nonexistent-third", "nonexistent-fourth"):
        add_lane(daemon, harness, lane)
    finish(daemon, next_attempt(daemon, job), LaneRefuses)
    for _ in range(3):
        finish(daemon, next_attempt(daemon, job), Transient)
        if daemon.store.get_job(job)["state"] == "waiting":
            daemon.store.update_job(job, next_check_at=None)
    online = daemon.dispatch("show", {"job_id": job})
    assert len(online["attempts"]) == 8 and len(online["attempt_accounting"]) == 5
    assert Offline(harness.root).show_job(job)["attempt_accounting"] == online["attempt_accounting"]
    row, = status_json._jobs(daemon.timers.snapshot())["recent"]
    assert (row["attempts"], row["charged_attempts"]) == (8, 3)


def test_fourth_unused_reservation_rejects_stale_marker(state_daemon):
    daemon, harness = state_daemon
    job = due(daemon, harness, "detached")
    for _ in range(3):
        daemon._process_attempt(next_attempt(daemon, job)["attempt_id"])
    fourth = next_attempt(daemon, job)
    incoming = {**evidence(daemon, fourth), "not_counted": "reserved-no-launch"}
    daemon.store.update_attempt(fourth["attempt_id"], evidence_json=json.dumps(incoming))
    daemon._process_attempt(fourth["attempt_id"])
    assert daemon.store.get_job(job)["state"] == "failed"
    assert "not_counted" not in evidence(daemon, fourth)
    assert len(daemon.dispatch("show", {"job_id": job})["attempt_accounting"]) == 3


@pytest.mark.parametrize("marker", ["limited", "lane_fault"])
def test_finalization_rejects_stale_marker(state_daemon, marker):
    daemon, harness = state_daemon
    job, first, _ = reserve(daemon, harness, max_attempts=1, pinned_lane="codex-1")
    stale = {"not_counted": marker} if marker == "limited" else {marker: {"seq": 1}}
    daemon.store.update_attempt(first["attempt_id"], evidence_json=json.dumps({**evidence(daemon, first), **stale}))
    finish(daemon, first, limit(first) if marker == "limited" else LaneRefuses)
    assert daemon.store.get_job(job)["state"] == "failed"
    assert not daemon.dispatch("show", {"job_id": job})["attempt_accounting"]


@pytest.mark.parametrize("boundary", ["entry", "routed", "probe-lock", "probe-lease", "probe-commit", "probe-start"])
def test_stop_on_probe_path(state_daemon, monkeypatch, boundary):
    daemon, harness = state_daemon
    job = daemon.store.get_job(due(daemon, harness, "detached"))
    daemon._probe_line = []
    route, choice = daemon._route, daemon._probe_choice
    transaction, lease = daemon.store.transaction, daemon.store.acquire_lease
    calls = []

    def evaluate(*args, **kwargs):
        calls.append("route")
        result = route(*args, **kwargs)
        if boundary == "routed":
            daemon.stopping.set()
        return result

    def select(*args, **kwargs):
        calls.append("choice")
        return choice(*args, **kwargs)

    @contextmanager
    def reserve_probe(name, *args, **kwargs):
        with transaction(name, *args, **kwargs) as tx:
            if name == "probe.reserved" and boundary == "probe-lock":
                daemon.stopping.set()
            yield tx
            if name == "probe.reserved" and boundary == "probe-commit":
                daemon.stopping.set()
        if name == "probe.reserved" and boundary == "probe-start":
            daemon.stopping.set()

    def desktop():
        calls.append("desktop")
        if boundary == "probe-lease":
            daemon.stopping.set()
        return False

    def take(*args):
        calls.append("lease")
        return lease(*args)

    monkeypatch.setattr(daemon, "_route", evaluate)
    monkeypatch.setattr(daemon, "_probe_choice", select)
    monkeypatch.setattr(daemon, "_needs_probe", lambda *_: True)
    monkeypatch.setattr(daemon, "_desktop_answer", desktop)
    monkeypatch.setattr(daemon.store, "transaction", reserve_probe)
    monkeypatch.setattr(daemon.store, "acquire_lease", take)
    monkeypatch.setattr(daemon, "_execute_probe", lambda *_: pytest.fail("launched a stopped probe"))
    if boundary == "entry":
        daemon.stopping.set()
    assert daemon._prepare_route(job, job, ())[0] is None
    assert daemon.stopping.is_set()
    steps = ["route", "choice", "desktop", "lease"]
    assert calls == steps[:min(4, ["entry", "routed", "probe-lock", "probe-lease", "probe-commit",
                                   "probe-start"].index(boundary))]
    assert not daemon.store.query("SELECT 1 FROM leases WHERE holder LIKE 'probe:%'")
    if boundary != "probe-start":
        assert not daemon.store.query("SELECT 1 FROM events WHERE kind='probe.reserved'")


def test_stop_during_repeat_preserves_original_holds(state_daemon, monkeypatch):
    daemon, harness = state_daemon
    job = due(daemon, harness, "detached")
    passes = []

    def revisit(holds, tally, *, kind):
        passes.append(kind)
        if len(passes) == 1:
            tally["revisit"] = True
        else:
            holds[job] = {"reason": "capacity"}
            daemon.stopping.set()

    monkeypatch.setattr(daemon, "_admit_pass", revisit)
    daemon._admit_kind("detached")
    assert passes == ["detached", "detached"]
    assert job not in daemon._holds


def test_stopped_pass_does_no_preparation(state_daemon, monkeypatch):
    daemon, _ = state_daemon
    monkeypatch.setattr(daemon, "_reap_push_workspaces", lambda *_: pytest.fail("started a pass"))
    daemon.stopping.set()
    daemon._admit_pass({}, {})


@pytest.mark.parametrize("boundary", ["unprepared", "workspace", "route-error", "lease", "deferred", "moved"])
def test_stop_at_admission_boundaries(state_daemon, monkeypatch, boundary):
    daemon, harness = state_daemon
    job = due(daemon, harness, "detached")
    if boundary in ("unprepared", "deferred"):
        daemon.store.update_job(job, sandbox="workspace-write", in_place=0)
    if boundary == "unprepared":
        daemon.store.update_lane("codex-1", enabled=0)
    before = snapshot(daemon, job)
    route, prepare = daemon._route, daemon._prepare_route
    workspace, slot = daemon._workspace, daemon._slot_lease
    transaction, audit = daemon.store.transaction, daemon.store.audit_as
    monkeypatch.setattr(daemon, "_needs_probe", lambda *_: False)

    def evaluate(*args, **kwargs):
        assert not daemon.stopping.is_set(), "route retried"
        result = route(*args, **kwargs)
        if boundary == "unprepared":
            daemon.stopping.set()
        return result

    def tree(*args):
        assert not daemon.stopping.is_set(), "workspace prepared"
        assert boundary not in ("unprepared", "deferred")
        result = workspace(*args)
        if boundary == "workspace":
            daemon.stopping.set()
        return result

    def preparing(*args):
        assert not daemon.stopping.is_set(), "route prepared"
        if boundary == "route-error":
            daemon.stopping.set()
            raise module.Unroutable(ValueError("nonexistent route"))
        return prepare(*args)

    def lease(*args):
        result = slot(*args)
        if boundary == "lease":
            daemon.stopping.set()
        return result

    def record(name, *args, **kwargs):
        assert name != module.RESERVATION_EVENT, "inserted a reservation"
        return audit(name, *args, **kwargs)

    @contextmanager
    def rollback(name, *args, **kwargs):
        try:
            with transaction(name, *args, **kwargs) as tx:
                yield tx
        except (module._WorkspaceNeeded, module._RouteMoved):
            daemon.stopping.set()
            raise

    if boundary == "moved":
        monkeypatch.setattr(daemon, "_route_stands", lambda *_: ("moved", 0, None))
    monkeypatch.setattr(daemon, "_route", evaluate)
    monkeypatch.setattr(daemon, "_workspace", tree)
    monkeypatch.setattr(daemon, "_prepare_route", preparing)
    monkeypatch.setattr(daemon, "_slot_lease", lease)
    monkeypatch.setattr(daemon, "_unroutable", lambda *_: pytest.fail("recorded a route error"))
    monkeypatch.setattr(daemon.store, "audit_as", record)
    monkeypatch.setattr(daemon.store, "transaction", rollback)
    daemon._admit_kind("detached")
    assert daemon.stopping.is_set()
    assert snapshot(daemon, job) == before


def test_stopped_route_error_does_not_defer(state_daemon):
    daemon, harness = state_daemon
    job = due(daemon, harness, "detached")
    before = snapshot(daemon, job)
    daemon.stopping.set()
    daemon._unroutable(daemon.store.get_job(job), module.Unroutable(ValueError("nonexistent route")), {})
    assert snapshot(daemon, job) == before
    assert job not in daemon._route_deferrals


@pytest.mark.parametrize("key,value", [
    ("responsible_root", {}), ("model_short", None), ("model_short", ""), ("model_short", 1),
    ("publish_denied", 0), ("has_shell", 0), ("finished_at", "nonexistent"), ("rc", 0), ("signal", 0),
    ("killed_by", "nonexistent"), ("native_session_id", "nonexistent"), ("model_served", "nonexistent"),
    ("outcome_class", "unknown"),
])
def test_each_launch_trace_charges(state_daemon, key, value):
    daemon, harness = state_daemon
    job, first, _ = reserve(daemon, harness, max_attempts=1)
    change = ({"evidence_json": json.dumps({**evidence(daemon, first), key: value})}
              if key in ("responsible_root", "model_short") else {key: value})
    daemon.store.update_attempt(first["attempt_id"], **change)
    daemon._unlaunched(first, "reserved-no-launch")
    assert daemon.store.get_job(job)["state"] == "failed"
    assert "not_counted" not in evidence(daemon, first)


@pytest.mark.parametrize("stop", [True, False])
def test_admission_probe_gate_serializes_shutdown(state_daemon, monkeypatch, stop):
    daemon, harness = state_daemon
    job = due(daemon, harness, "detached")
    get_job = daemon.store.get_job

    def current(job_id):
        row = get_job(job_id)
        if stop:
            daemon.stopping.set()
        return row

    monkeypatch.setattr(daemon.store, "get_job", current)
    reader, writer = os.pipe()
    write = os.write

    def gated(fd, data):
        if fd == writer:
            assert daemon.stopping.commit_lock._is_owned()
        return write(fd, data)

    monkeypatch.setattr(os, "write", gated)
    try:
        daemon._probe_gate({"job_id": job, "lane_id": "nonexistent-lane"}, writer)
        assert os.read(reader, 1) == (b"0" if stop else b"1")
    finally:
        os.close(reader)
        os.close(writer)


def test_answer_event_prevents_unused_reservation_credit(state_daemon):
    daemon, harness = state_daemon
    job, first, _ = reserve(daemon, harness, max_attempts=1)
    daemon.store.add_event(module.ANSWER_EVENT, job_id=job, attempt_id=first["attempt_id"], lane_id=first["lane_id"])
    daemon._process_attempt(first["attempt_id"])
    assert daemon.store.get_job(job)["state"] == "failed"


def test_automatic_and_submitted_exclusions_remain_distinct(state_daemon, monkeypatch):
    daemon, harness = state_daemon
    add_lane(daemon, harness, "nonexistent-submitted")
    job, first, _ = reserve(daemon, harness, exclusions=["nonexistent-submitted"], max_attempts=3)
    finish(daemon, first, Transient)
    daemon.store.update_job(job, next_check_at=None)
    finish(daemon, next_attempt(daemon, job), Transient)
    daemon._admit()
    row = daemon.store.get_job(job)
    opened = daemon.store.one("SELECT data_json FROM events WHERE job_id=? AND kind='job.pin_unadmittable'", (job,))
    stuck = json.loads(opened["data_json"])
    assert set(stuck["reasons"]) == {"excluded", "retry-transient"}
    assert "another lane" in module.render.pin_notice(job, stuck, row["next_check_at"])
    monkeypatch.setattr(module, "utcnow", lambda: row["next_check_at"])
    daemon._admit()
    words = notice(daemon, job)
    assert "(-x)" in words and "transient failures" in words and "another lane" in words
    assert "provider limit" not in words


def test_commit_and_handoff_hold_shutdown_lock(state_daemon, monkeypatch):
    daemon, harness = state_daemon
    job = due(daemon, harness, "detached")
    seen, version = [], daemon._pending_version

    class Pending(set):
        def add(self, aid):
            seen.append(("handoff", lock_held() and daemon._busy_lock.locked()))
            super().add(aid)

    def lock_held():
        return daemon.stopping.commit_lock._is_owned()

    def trace(sql):
        if sql.startswith("INSERT INTO attempts"):
            seen.append(("reserve", False))
        if sql == "COMMIT" and seen and seen[-1][0] == "handoff":
            # `why` compares versions without the worker lock, so a reader that
            # sees the committed attempt must already see a new version.
            seen.append(("commit", lock_held() and daemon._pending_version > version))

    def event_set(event):
        if event is daemon.stopping:
            seen.append(("stop", lock_held()))
        real_set(event)

    real_set = threading.Event.set
    monkeypatch.setattr(threading.Event, "set", event_set)
    monkeypatch.setattr(daemon, "_pending_launches", Pending())
    daemon.store.connection.set_trace_callback(trace)
    try:
        daemon._admit()
        daemon.stopping.set()
    finally:
        daemon.store.connection.set_trace_callback(None)
    assert daemon.store.get_job(job)["state"] == "running"
    assert seen == [("reserve", False), ("handoff", True), ("commit", True), ("stop", True)]


def test_released_verdict_and_retry_clock_follow_provider_attempt(state_daemon, monkeypatch):
    daemon, harness = state_daemon
    daemon.policy["admission"]["priority_callers"] = ["fake-session"]
    job, first, _ = reserve(daemon, harness, max_attempts=2)
    finish(daemon, first, Transient)
    daemon.store.update_job(job, next_check_at=None)
    unused = next_attempt(daemon, job)
    daemon._process_attempt(unused["attempt_id"])
    daemon.store.update_job(job, state="waiting", wait_reason="capacity", next_check_at=after(60))
    daemon._retry_verdicts[job] = (first["attempt_id"], False)
    demand = module.scheduler.demand_lanes
    pins = []

    def check(roster, candidate, policy):
        if candidate["job_id"] == job:
            pins.append(candidate["pinned_lane"])
        return demand(roster, candidate, policy)

    monkeypatch.setattr(module.scheduler, "demand_lanes", check)
    monkeypatch.setattr(daemon, "_route", lambda *a, **kw: pytest.fail("routed before the transient deadline"))
    daemon._admit()
    assert pins and pins[0] is None
    assert daemon.store.get_job(job)["state"] == "waiting"
