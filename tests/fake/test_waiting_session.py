"""C-6.28. A script can name a waiting session without becoming its caller."""

import json
import sqlite3
from types import SimpleNamespace

import pytest
from hypothesis import example, given, settings, strategies as st

from subfleet import cli, ids, protocol, scheduler, store
from subfleet.adapters.base import AdapterError
from subfleet.daemon import after
from tests.fake.test_admission_latency import submit
from tests.fake.test_admission_priority import BUSY, LIVE_SESSION, live_session, reservation_order
from tests.fake.test_idle_capacity_events import clock  # noqa: F401
from tests.fake.test_state_contract import state_daemon  # noqa: F401
from tests.machine_guard_reference import LEGACY_GUARD
from tests.unit.test_store_migration_2 import _schema_before_migration

OTHER = "00000000-0000-4000-8000-00000000eeee"


@pytest.fixture
def fleet(state_daemon, tmp_path, monkeypatch):
    daemon, harness = state_daemon
    live_session(tmp_path, monkeypatch, pid=987654)
    monkeypatch.setattr("subfleet.daemon.git_head", lambda *args, **kwargs: None)
    monkeypatch.setattr("subfleet.daemon.git_toplevel", lambda *args, **kwargs: None)
    for name in ("CLAUDECODE", "CLAUDE_PID", "CLAUDE_CODE_SESSION_ID", "CODEX_THREAD_ID",
                 "CODEX_SESSION_ID", "SUBFLEET_SESSION_ID", "SUBFLEET_CALLER_FAMILY"):
        monkeypatch.delenv(name, raising=False)
    return daemon, harness


def test_c6_28_live_waiter_wins_one_place_ahead_of_older_background(fleet):
    daemon, harness = fleet
    daemon.policy["caps"]["max_active_attempts"] = 1
    older = submit(daemon, harness, caller_session=None)
    daemon.store.update_job(older, created_at=after(-60))
    job = submit(daemon, harness, caller_session=None, waiting_session=LIVE_SESSION)
    daemon._admit()
    assert reservation_order(daemon) == [job]


def test_c6_13_next_pass_uses_background_limit_after_waiter_exits_and_keeps_original_age(
        fleet, monkeypatch, clock):
    daemon, harness = fleet
    daemon.policy["admission"].update(machine_guard=LEGACY_GUARD, background_age_s=60)
    monkeypatch.setattr("subfleet.machine.read", lambda: dict(BUSY, load1=400))
    job = submit(daemon, harness, caller_session=None, waiting_session=LIVE_SESSION)
    threshold = after(60)
    daemon._admit()
    assert daemon._holds[job]["class"] == "session"
    assert daemon._holds[job]["load_threshold"] == 10
    clock(90)
    monkeypatch.setattr(daemon, "_session_rows", lambda: {"rows": []})
    monkeypatch.setattr("subfleet.machine.read", lambda: dict(BUSY))
    daemon._admit()
    assert daemon._holds[job]["class"] == "background"
    assert daemon._holds[job]["load_threshold"] == 6
    assert reservation_order(daemon) == []
    assert daemon.dispatch("why", {"job_id": job})["job"]["aged_at"] == threshold


@pytest.mark.parametrize("caller,expected", [(None, None), (LIVE_SESSION, "unidentified-writer")])
@pytest.mark.parametrize("waiting", [None, LIVE_SESSION], ids=["control", "named"])
def test_c6_5_only_caller_identity_decides_second_writer_from_same_checkout(
        fleet, monkeypatch, caller, expected, waiting):
    daemon, harness = fleet
    if caller:
        monkeypatch.setenv("SUBFLEET_SESSION_ID", caller)
    # Two detached writers from one checkout. Only record submissions, never create worktrees.
    monkeypatch.setattr("subfleet.daemon.git_head", lambda *args, **kwargs: "a" * 40)
    monkeypatch.setattr("subfleet.daemon.git_common_dir", lambda *args, **kwargs: None)
    monkeypatch.setattr("subfleet.daemon._git_prefix", lambda *args: None)
    options = dict(sandbox="workspace-write", caller_session=cli.session_id(), waiting_session=waiting)
    first = submit(daemon, harness, **options)
    assert daemon.store.get_job(first)["caller_session"] == caller
    if expected is None:
        assert submit(daemon, harness, **options) != first
    else:
        with pytest.raises(AdapterError) as error:
            submit(daemon, harness, **options)
        assert error.value.reason == expected
    first_row = daemon.store.get_job(first)
    assert first_row.get("waiting_session") == waiting
    # If both writers target the very same worktree, the target check wins first.
    daemon.store.update_job(first, worktree=str(harness.workdir))
    with pytest.raises(AdapterError) as error:
        daemon._writable_precheck({**first_row, "job_id": "fixture-other"}, None, str(harness.workdir))
    assert error.value.reason == "worktree-writer"


def test_c6_16_priority_waiter_grants_neither_priority_nor_launch_qos_nor_inheritance(fleet):
    daemon, harness = fleet
    daemon.policy["admission"]["priority_callers"] = [LIVE_SESSION]
    parent = submit(daemon, harness, waiting_session=LIVE_SESSION, caller_session=None, provider_qos="default")
    assert daemon.dispatch("why", {"job_id": parent})["job"]["class"] == "session"
    assert daemon._launch_qos(daemon.store.get_job(parent))[0] == "utility"
    daemon.store.update_job(parent, state="succeeded")
    child = submit(daemon, harness, parent_job_id=parent, caller_session=None, provider_qos="default")
    assert daemon.dispatch("why", {"job_id": child})["job"]["class"] == "background"
    assert daemon._launch_qos(daemon.store.get_job(child))[0] == "utility"


def test_c6_2_only_a_named_waiter_changes_the_pre_migration_digest():
    old = "fa5ae71e3be40aae35c0fff91115d4dc9201986607ce681effe1495d4f90c3dc"
    assert ids.payload_digest(b"fixture", workdir="/") == old
    assert ids.payload_digest(b"fixture", workdir="/", waiting_session=None) == old
    assert ids.payload_digest(b"fixture", workdir="/", waiting_session=LIVE_SESSION) != old


@pytest.mark.parametrize("bad", ["", "no-session", 123, LIVE_SESSION.replace("-", ""), " " + LIVE_SESSION])
def test_c6_28_invalid_waiter_is_refused_by_flag_before_creation(fleet, bad):
    daemon, harness = fleet
    with pytest.raises(protocol.ProtocolError, match="--for-session") as error:
        submit(daemon, harness, waiting_session=bad)
    assert error.value.reason == "invalid-args"
    refusal = protocol.refuse("fixture", error.value).error
    assert refusal.reason == "invalid-args" and "--for-session" in refusal.message
    assert not daemon.store.list_jobs()


@pytest.mark.parametrize("kind", ["resume", "revive", "gate-review"])
def test_c6_28_only_a_fresh_dispatch_accepts_a_waiter(fleet, kind):
    with pytest.raises(protocol.ProtocolError, match="--for-session") as error:
        submit(*fleet, kind=kind, waiting_session=OTHER)
    assert error.value.reason == "invalid-args"


def test_c6_2_normalize_before_storage_and_replay_even_if_waiter_is_absent(fleet):
    daemon, harness = fleet
    args = harness.submit_args(waiting_session=OTHER.upper())
    job = daemon.dispatch("submit", args)["job_id"]
    assert daemon.dispatch("show", {"job_id": job})["job"]["waiting_session"] == OTHER
    replay = daemon.dispatch("submit", {**args, "waiting_session": OTHER})
    assert not replay["created"] and replay["job_id"] == job
    with pytest.raises(protocol.ProtocolError) as error:
        daemon.dispatch("submit", {**args, "waiting_session": LIVE_SESSION})
    assert error.value.reason == "different-payload"


def test_c6_28_run_only_names_a_waiter_by_explicit_flag(fleet, monkeypatch):
    _, harness = fleet
    monkeypatch.setenv("SUBFLEET_SESSION_ID", OTHER)
    monkeypatch.setenv("SUBFLEET_HOME", str(harness.root))
    prompt = harness.submit_args()["prompt_path"]
    for flags, expected in [(["--for-session", LIVE_SESSION], LIVE_SESSION), ([], None)]:
        args = cli.build_parser().parse_args(["run", "-m", "astra", "-C", str(harness.workdir),
                                              "--allow-tmp", "-p", prompt, *flags])
        request, error = cli._prepare_submit(args)
        assert error is None and request.caller_session == OTHER
        assert request.waiting_session == expected


def test_c17_7_batch_waiter_is_a_string_default_or_entry_override(tmp_path):
    path = tmp_path / "fixture.json"
    path.write_text(json.dumps({"defaults": {"for_session": OTHER}, "jobs": [{"for_session": LIVE_SESSION}]}))
    _, defaults, jobs = cli.load_batch(path)
    assert defaults["for_session"] == OTHER and jobs[0]["for_session"] == LIVE_SESSION


def test_c17_7_batch_rejects_a_numeric_waiter(tmp_path):
    path = tmp_path / "fixture.json"
    path.write_text('[{"for_session": 123}]')
    with pytest.raises(cli.BatchError, match="for_session must be a non-empty string"):
        cli.load_batch(path)


def test_c3_1_schema_14_reads_none_then_adds_only_the_nullable_waiter(tmp_path):
    path = tmp_path / "state.sqlite3"
    with sqlite3.connect(path) as conn:
        _schema_before_migration(conn, 15)
        conn.execute("INSERT INTO jobs(job_id,request_id,payload_digest,kind,state,workdir,prompt_path,sandbox,"
                     "created_at) VALUES ('old','old','digest','dispatch','queued','/work','/prompt','read-only','then')")
    with store.Store(path, read_only=True) as old:
        before = old.one("SELECT * FROM jobs")
        assert "waiting_session" not in before
        assert old.get_job("old")["waiting_session"] is None
        assert old.one("SELECT MAX(version) AS v FROM schema_version")["v"] == 14
    assert store.WAITING_SESSION_MIGRATION == 15
    assert store.MIGRATIONS[15] == ("ALTER TABLE jobs ADD COLUMN waiting_session TEXT",)
    with store.Store(path) as upgraded:
        assert upgraded.one("SELECT * FROM jobs") == {**before, "waiting_session": None}
        assert upgraded.one("SELECT MAX(version) AS v FROM schema_version")["v"] == store.SCHEMA_VERSION


@pytest.mark.parametrize("waiting,klass", [(LIVE_SESSION, "session"), (OTHER, "background"), (None, "background")])
def test_c6_11_why_text_and_json_and_runs_show_explain_the_named_waiter(fleet, monkeypatch, capsys, waiting, klass):
    daemon, harness = fleet
    job = submit(daemon, harness, caller_session=None, waiting_session=waiting)
    monkeypatch.setattr(cli, "_client", lambda args: SimpleNamespace(call=daemon.dispatch))
    assert cli.main(["why", job]) == 0
    text = capsys.readouterr().out
    assert cli.main(["why", job, "--json"]) == 0
    standing = json.loads(capsys.readouterr().out)["job"]
    assert standing["class"] == klass and standing["waiting_session"] == waiting
    assert cli.main(["runs", "show", job, "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["job"]["waiting_session"] == waiting
    if waiting == LIVE_SESSION:
        assert f"session work: session {waiting} is waiting on this job" in text
    elif waiting:
        assert f"session {waiting} is no longer live" in text and "session work" in text
    else:
        assert "is waiting on this job" not in text and "no longer live" not in text


def test_c6_11_why_distinguishes_an_unknown_registry_from_an_absent_waiter(fleet, monkeypatch):
    daemon, harness = fleet
    job = submit(daemon, harness, caller_session=LIVE_SESSION, waiting_session=OTHER)
    why = daemon.dispatch("why", {"job_id": job})
    assert why["job"]["class"] == "session"
    assert f"session {OTHER} is no longer live" in why["text"]
    monkeypatch.setattr(daemon, "_session_rows", lambda: None)
    unknown = daemon.dispatch("why", {"job_id": job})
    assert unknown["job"]["class"] == "session"
    assert "no longer live" not in unknown["text"] and "is waiting on this job" not in unknown["text"]


SESSIONS = st.sampled_from([LIVE_SESSION, OTHER])
CALLERS = st.sampled_from([None, LIVE_SESSION, OTHER.upper()])


@settings(max_examples=250, deadline=None, derandomize=True, database=None)
@example("dispatch", None, None, False, False, False, {LIVE_SESSION}, {LIVE_SESSION}, LIVE_SESSION)
@given(st.sampled_from(["dispatch", "turn", "gate-review"]), CALLERS, CALLERS,
       st.booleans(), st.booleans(), st.booleans(), st.one_of(st.none(), st.sets(SESSIONS)),
       st.sets(SESSIONS), SESSIONS)
def test_c6_28_only_a_live_waiter_can_change_background_to_session(
        kind, caller, ancestor, child, unfinished, bumped, sessions, priority, waiting):
    job = dict(job_id="job", kind=kind, caller_session=caller, parent_job_id="parent" if child else None)
    family = {"parent": {"caller_session": ancestor, "waiting_session": waiting}}
    live = scheduler.Liveness(sessions=None if sessions is None else frozenset(sessions),
                              jobs=frozenset({"parent"} if unfinished else ()),
                              bumps={"job": "now"} if bumped else {})
    policy = {"admission": {"priority_callers": sorted(priority)}}
    # The pre-C-6.28 rule for this generated family of depth zero or one.
    if kind == "turn":
        old = "attended"
    elif bumped or (caller or "").lower() in priority or (child and (ancestor or "").lower() in priority):
        old = "priority"
    elif kind == "gate-review" or sessions is None or (caller or "").lower() in sessions or (child and unfinished):
        old = "session"
    else:
        old = "background"
    assert scheduler.priority_class(job, live, policy=policy, jobs=family) == old
    job["waiting_session"] = waiting
    expected = "session" if old == "background" and waiting in sessions else old
    assert scheduler.priority_class(job, live, policy=policy, jobs=family) == expected
