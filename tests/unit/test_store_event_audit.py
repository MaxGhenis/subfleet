"""C-3.2: an events row a transaction inserts is that transaction's event.

The default audit covers changes other than event inserts. A name given through
`audit_as` covers every kept change (C-3.8). In older stores every `add_event`
left an empty row of the same kind after its payload. Those rows stay and
readers still pass over them.
"""

from __future__ import annotations

import json
import tempfile
from pathlib import Path

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from subfleet.alerts import load_latches
from subfleet.capacity import DESKTOP_IDENTITY_EVENT, last_desktop_identity
from subfleet.daemon import PROBE_RECORD
from subfleet.importer import _Writer
from subfleet.store import SnapshotWriteError, Store, _json, utc_now

PROPERTY = settings(max_examples=150, deadline=None,
                    suppress_health_check=[HealthCheck.too_slow])


@pytest.fixture
def store(tmp_path):
    with Store(tmp_path / "state.sqlite3") as opened:
        yield opened


def events_after(store, mark):
    return store.query("SELECT event_id,kind,lane_id,data_json FROM events WHERE event_id>? "
                       "ORDER BY event_id", (mark,))


def newest(store):
    return store.one("SELECT COALESCE(MAX(event_id),0) AS n FROM events")["n"]


def raw_event(conn, kind, data):
    """C-3.2 event insertion as used by the sessions verbs and the importer."""
    conn.execute("INSERT INTO events(ts,kind,data_json) VALUES (?,?,?)", (utc_now(), kind, _json(data)))


def lease(conn, key):
    """C-3.2 lease write that needs an audit event of its own."""
    conn.execute("INSERT INTO leases VALUES (?,?,?,?)", (key, "holder", utc_now(), None))


def test_an_event_insert_is_one_row(store):
    """C-3.2: the reproduction from 2026-09-27; `add_event` used to leave a `{}` twin after its payload."""
    mark = newest(store)
    event_id = store.add_event("probe.state", data={"holder": "x"})
    assert events_after(store, mark) == [
        {"event_id": event_id, "kind": "probe.state", "lane_id": None, "data_json": '{"holder":"x"}'}]


@pytest.mark.parametrize("shape", ["add_event", "raw", "nested"])
def test_a_transaction_that_only_records_an_event_adds_no_audit(store, shape):
    """C-3.2: `timers._keepalive_lane` wraps `add_event('timer.keepalive')` in a
    `timer.keepalive` transaction, and the sessions verbs insert their record raw
    inside an `audit_kind` transaction; each left empty rows beside the record."""
    mark = newest(store)
    with store.transaction("timer.keepalive", lane_id="lane-1") as conn:
        if shape == "add_event":
            store.add_event("timer.keepalive", lane_id="lane-1", data={"status": "ok"})
        elif shape == "raw":
            raw_event(conn, "timer.keepalive", {"status": "ok"})
        else:
            with store.transaction("inner"):
                with store.transaction("innermost"):
                    store.add_event("timer.keepalive", lane_id="lane-1", data={"status": "ok"})
    rows = events_after(store, mark)
    assert [(row["kind"], json.loads(row["data_json"])) for row in rows] == [
        ("timer.keepalive", {"status": "ok"})]


def test_a_transaction_that_changes_a_row_and_records_an_event_still_audits(store):
    """C-3.2: `timers._reserve_lane`'s shape: a lease and a `timer.reservation`
    record in one `timer.reserved` transaction. The lease's own transaction and the
    outer one each audit; the record is one row with no twin."""
    mark = newest(store)
    with store.transaction("timer.reserved", lane_id="lane-1"):
        assert store.acquire_lease("lane:lane-1:slot:0", "probe:timer:1")
        store.add_event("timer.reservation", lane_id="lane-1", data={"holder": "probe:timer:1"})
    rows = [(row["kind"], row["lane_id"], json.loads(row["data_json"])) for row in events_after(store, mark)]
    assert rows == [
        ("lease.acquired", None, {"holder": "probe:timer:1", "lease_key": "lane:lane-1:slot:0"}),
        ("timer.reservation", "lane-1", {"holder": "probe:timer:1"}),
        ("timer.reserved", "lane-1", {}),
    ]


@pytest.mark.parametrize("change", ["delete", "update", "insert-then-delete", "noop-update"])
def test_a_change_to_events_rows_that_is_not_an_insert_is_audited(store, change):
    """C-3.2: only rows the transaction added to `events` stand for it. Deleting or
    rewriting an event, or adding one and deleting it again, is a change of state."""
    store.add_event("old", data={"n": 1})
    with store.transaction("events.changed", data={"change": change}) as conn:
        if change == "delete":
            conn.execute("DELETE FROM events WHERE kind='old'")
        elif change == "update":
            conn.execute("UPDATE events SET data_json='{\"n\":2}' WHERE kind='old'")
        elif change == "insert-then-delete":
            raw_event(conn, "fleeting", {"n": 3})
            conn.execute("DELETE FROM events WHERE kind='fleeting'")
        else:
            conn.execute("UPDATE events SET kind=kind WHERE kind='old'")
    # The audit of a deletion can reuse the newest event's freed id.
    rows = store.query("SELECT kind,data_json FROM events WHERE kind IN ('old','fleeting','events.changed') "
                       "ORDER BY event_id")
    old = [] if change == "delete" else [("old", {"n": 2 if change == "update" else 1})]
    assert [(row["kind"], json.loads(row["data_json"])) for row in rows] == [
        *old, ("events.changed", {"change": change})]


def test_a_rewrite_of_the_newest_event_is_not_mistaken_for_an_insert(store):
    """C-3.2 records the deletion even when SQLite assigns the freed id to a new event."""
    store.add_event("top", data={"n": 1})
    top = newest(store)
    with store.transaction("events.replaced") as conn:
        conn.execute("DELETE FROM events WHERE event_id=?", (top,))
        raw_event(conn, "top", {"n": 2})
    rows = [(row["kind"], json.loads(row["data_json"])) for row in events_after(store, top - 1)]
    assert rows == [("top", {"n": 2}), ("events.replaced", {})]


@pytest.mark.parametrize("add_payload", [False, True])
def test_moving_an_event_above_the_newest_id_is_audited(store, add_payload):
    """C-3.2 records an UPDATE of the primary key both alone and beside a real insert."""
    with store.transaction("seed") as conn:
        raw_event(conn, "old", {"n": 1})
        raw_event(conn, "top", {"n": 2})
    old_id = store.one("SELECT event_id FROM events WHERE kind='old'")["event_id"]
    with store.transaction("events.moved") as conn:
        if add_payload:
            store.add_event("new", data={"n": 3})
        moved_id = newest(store) + 1
        conn.execute("UPDATE events SET event_id=? WHERE event_id=?", (moved_id, old_id))
    assert store.one("SELECT kind FROM events WHERE event_id=?", (moved_id,))["kind"] == "old"
    assert [row["kind"] for row in events_after(store, moved_id)] == ["events.moved"]


@pytest.mark.parametrize("name", ["x.named", "x.default", None])
def test_audit_as_controls_an_event_only_transaction(store, name):
    """C-3.8 honors an explicit name, including the opened name, or explicit silence."""
    mark = newest(store)
    with store.transaction("x.default") as conn:
        raw_event(conn, "payload", {"n": 1})
        store.audit_as(name, {"reason": "explicit"}, lane_id="lane-1")
    expected = [("payload", None, {"n": 1})]
    if name is not None:
        expected.append((name, "lane-1", {"reason": "explicit"}))
    assert [(row["kind"], row["lane_id"], json.loads(row["data_json"]))
            for row in events_after(store, mark)] == expected


def test_a_nested_explicit_audit_does_not_trigger_the_outer_default(store):
    """C-3.2 and C-3.8 count the inner payload and explicit audit as inserts for the parent."""
    mark = newest(store)
    with store.transaction("outer"):
        with store.transaction("inner") as conn:
            raw_event(conn, "payload", {"n": 1})
            store.audit_as("x.named", {"reason": "explicit"})
    assert [(row["kind"], json.loads(row["data_json"])) for row in events_after(store, mark)] == [
        ("payload", {"n": 1}), ("x.named", {"reason": "explicit"})]


def test_add_event_inside_a_snapshot_leaves_the_audit_stacks_empty(tmp_path):
    """C-3.2, C-3.7 refuse same-thread writes before opening a transaction or pushing a frame."""
    with Store(tmp_path / "state.sqlite3", readers=1) as store:
        mark, generation = newest(store), store.generation
        with store.snapshot():
            with pytest.raises(SnapshotWriteError):
                store.add_event("refused", data={"n": 1})
        assert events_after(store, mark) == []
        assert store.generation == generation
        assert (store._audits, store._undone, store._undone_event_inserts, store._depth) == ([], [], [], 0)


@pytest.mark.parametrize("roll_back_child", [False, True])
def test_event_inserts_do_not_publish_admission_categories(store, roll_back_child):
    """C-3.2 event accounting leaves committed admission wakes tied to queue changes."""
    notices = []
    store.watch_admission(notices.append)
    store.add_event("quiet", data={"n": 1})
    assert notices == []

    with store.transaction("outer"):
        store.add_job(job_id="job", request_id="job", payload_digest="digest", kind="dispatch",
                      workdir="/work", prompt_path="/prompt", sandbox="read-only")
        store.add_event("kept", data={"n": 2})
        if roll_back_child:
            with pytest.raises(RuntimeError, match="rollback"):
                with store.transaction("child") as conn:
                    raw_event(conn, "rolled.back", {"n": 3})
                    raise RuntimeError("rollback")
        assert notices == []
    assert notices == ["jobs"]


@pytest.mark.parametrize("through_committed_child", [False, True])
@pytest.mark.parametrize("keep_lease", [False, True])
def test_rolled_back_event_inserts_are_handed_up(store, through_committed_child, keep_lease):
    """C-3.2 and C-3.8 discount a child's rolled-back insert through each ancestor."""
    mark, generation = newest(store), store.generation

    def rolled_back_insert():
        with pytest.raises(RuntimeError, match="rollback"):
            with store.transaction("child") as conn:
                raw_event(conn, "rolled.back", {"n": 1})
                raise RuntimeError("rollback")

    with store.transaction("outer") as conn:
        if through_committed_child:
            with store.transaction("middle"):
                rolled_back_insert()
        else:
            rolled_back_insert()
        if keep_lease:
            lease(conn, "kept")

    assert [row["kind"] for row in events_after(store, mark)] == (["outer"] if keep_lease else [])
    assert store.generation == generation + keep_lease


def test_nothing_changed_writes_nothing_and_a_rollback_keeps_nothing(store):
    """C-3.2: no change, no event; a transaction that raises leaves no row and no generation."""
    store.add_event("seed")
    mark, generation = newest(store), store.generation
    with store.transaction("idle") as conn:
        conn.execute("UPDATE leases SET holder='x' WHERE lease_key='absent'")
    with pytest.raises(RuntimeError):
        with store.transaction("doomed"):
            store.add_event("doomed", data={"n": 1})
            raise RuntimeError("boom")
    assert events_after(store, mark) == []
    assert store.generation == generation


def test_an_event_only_commit_still_moves_the_generation(store):
    """C-3.8 and C-5.11 bump generation once for each event-only outer commit."""
    generation = store.generation
    store.add_event("desktop.identity", data={"identity": "a"})
    assert store.generation == generation + 1
    with store.transaction("outer"):
        store.add_event("desktop.identity", data={"identity": "b"})
        store.add_event("desktop.identity", data={"identity": "c"})
    assert store.generation == generation + 2


# --- properties ---------------------------------------------------------------

KINDS = st.sampled_from(["probe.state", "timer.reservation", "timer.keepalive", "gate.state"])
DATA = st.dictionaries(st.sampled_from(["holder", "status", "n"]), st.integers(0, 9), max_size=2)


@PROPERTY
@given(st.lists(st.tuples(KINDS, DATA, st.integers(0, 3)), max_size=12))
def test_n_add_event_calls_add_exactly_n_rows(tmp_path_factory, calls):
    """C-3.2: whatever transactions enclose them, N `add_event` calls add N rows, each its own payload."""
    with (
        tempfile.TemporaryDirectory(dir=tmp_path_factory.getbasetemp()) as root,
        Store(Path(root) / "state.sqlite3") as store,
    ):
        mark = newest(store)

        def record(kind, data, depth):
            if depth:
                with store.transaction(kind):
                    record(kind, data, depth - 1)
            else:
                store.add_event(kind, data=data)

        for kind, data, depth in calls:
            record(kind, data, depth)
        rows = events_after(store, mark)
        assert len(rows) == len(calls)
        assert [(row["kind"], json.loads(row["data_json"])) for row in rows] == [
            (kind, data) for kind, data, _depth in calls]


# Top-level steps are transactions and standalone add_event calls. Transaction
# bodies can also contain raw events, lease writes, renames, and silences. A
# failure runs its children and rolls back, with the parent catching the error.
EVENT = st.tuples(st.just("event"), st.sampled_from(["add_event", "raw"]), KINDS, DATA)
WRITE = st.just(("write",))
RENAME = st.tuples(st.just("rename"), KINDS, DATA)
SILENCE = st.just(("silence",))
LEAVES = st.one_of(EVENT, WRITE, RENAME, SILENCE)


def transactions(children):
    return st.tuples(st.just("tx"), KINDS, st.one_of(st.none(), DATA), st.lists(children, max_size=4))


def failures(children):
    return st.tuples(st.just("fail"), st.lists(children, max_size=3))


TREE = st.recursive(LEAVES, transactions, max_leaves=12)
TREE_WITH_FAILURES = st.recursive(LEAVES, lambda children: st.one_of(transactions(children), failures(children)),
                                  max_leaves=12)
STANDALONE = st.tuples(st.just("event"), st.just("add_event"), KINDS, DATA)
TOP = st.one_of(STANDALONE, transactions(TREE))
TOP_WITH_FAILURES = st.one_of(STANDALONE, transactions(TREE_WITH_FAILURES))


class Rollback(Exception):
    pass


class Runner:
    """C-3.2, C-3.8 run a generated transaction program on a real store."""

    def __init__(self, store):
        self.store = store
        self.leases = 0

    def run(self, step, conn=None):
        tag = step[0]
        if tag == "event":
            _tag, how, kind, data = step
            if how == "add_event":
                self.store.add_event(kind, data=data)
            else:
                raw_event(conn, kind, data)
        elif tag == "write":
            self.leases += 1
            lease(conn, f"lease:{self.leases}")
        elif tag == "rename":
            self.store.audit_as(step[1], step[2])
        elif tag == "silence":
            self.store.audit_as(None)
        elif tag == "tx":
            _tag, kind, data, children = step
            with self.store.transaction(kind, data=data) as inner:
                for child in children:
                    self.run(child, inner)
        else:
            assert tag == "fail"
            with pytest.raises(Rollback):
                with self.store.transaction("doomed") as inner:
                    for child in step[1]:
                        self.run(child, inner)
                    raise Rollback


def kept_rows(step):
    """C-3.2 and C-3.8 model the kept event rows (in order) and lease writes."""
    tag = step[0]
    if tag == "event":
        return [(step[2], step[3])], False
    if tag == "write":
        return [], True
    if tag == "fail":
        return [], False

    assert tag == "tx"
    _tag, kind, data, children = step
    rows = []
    wrote_lease = explicitly_named = False
    for child in children:
        if child[0] == "rename":
            _, kind, data = child
            explicitly_named = True
        elif child[0] == "silence":
            kind = None
        else:
            child_rows, child_wrote_lease = kept_rows(child)
            rows.extend(child_rows)
            wrote_lease |= child_wrote_lease
    if kind is not None and (wrote_lease or (explicitly_named and rows)):
        rows.append((kind, data or {}))
    return rows, wrote_lease


def check_program(tmp_path_factory, program):
    """C-3.2 and C-3.8 compare the full event history and generation to the model."""
    with (
        tempfile.TemporaryDirectory(dir=tmp_path_factory.getbasetemp()) as root,
        Store(Path(root) / "state.sqlite3") as store,
    ):
        mark, generation = newest(store), store.generation
        runner = Runner(store)
        expected = []
        changed = 0
        for step in program:
            runner.run(step)
            rows, wrote_lease = kept_rows(step)
            expected.extend(rows)
            changed += bool(rows or wrote_lease)
        assert [(row["kind"], json.loads(row["data_json"])) for row in events_after(store, mark)] == expected
        assert store.generation - generation == changed


@PROPERTY
@given(st.lists(TOP, max_size=6))
def test_every_transaction_audits_exactly_its_changes_other_than_event_inserts(tmp_path_factory, program):
    """C-3.2 and C-3.8 model default, renamed and silent audits over transaction trees."""
    check_program(tmp_path_factory, program)


@PROPERTY
@given(st.lists(TOP_WITH_FAILURES, max_size=6))
def test_a_rolled_back_child_never_hides_a_kept_change(tmp_path_factory, program):
    """C-3.2 and C-3.8 discard rolled-back subtrees, including their audit rows.

    A transaction that kept no changes records no audit and leaves generation
    where it started, even if its descendants rolled back writes.
    """
    check_program(tmp_path_factory, program)


@PROPERTY
@given(st.lists(st.tuples(KINDS, DATA, st.sampled_from([None, "lane-1"])), max_size=10), st.booleans())
def test_the_importers_raw_event_and_add_event_agree(tmp_path_factory, facts, enclosed):
    """C-3.2 differential: `importer._Writer.event` inserts its row raw and `Store.add_event`
    through a transaction; both write one row per fact, enclosed in a transaction or not,
    and an enclosing transaction that records only facts adds no audit."""
    def written(write):
        with (
            tempfile.TemporaryDirectory(dir=tmp_path_factory.getbasetemp()) as root,
            Store(Path(root) / "state.sqlite3") as store,
        ):
            mark = newest(store)
            if enclosed:
                with store.transaction("import.facts"):
                    write(store)
            else:
                write(store)
            return [(row["kind"], row["lane_id"], json.loads(row["data_json"]))
                    for row in events_after(store, mark)]

    def through_store(store):
        for kind, data, lane_id in facts:
            store.add_event(kind, lane_id=lane_id, data=data)

    def through_importer(store):
        writer = _Writer(store, dry_run=False)
        for kind, data, lane_id in facts:
            writer.event(kind, data=data, lane_id=lane_id)

    expected = [(kind, lane_id, data) for kind, data, lane_id in facts]
    assert written(through_store) == written(through_importer) == expected


# --- stores written before the change -----------------------------------------

@pytest.mark.parametrize("initialize", [True, False])
def test_a_store_holding_the_old_twins_still_reads_and_writes(tmp_path, initialize):
    """C-3.1, C-3.2: no schema change, so an older store opens as it was. Its empty
    rows stay, and the readers that take a kind's newest row still pass over them."""
    path = tmp_path / "state.sqlite3"
    with Store(path) as store:
        # Each older `add_event` left its payload followed by `{}` of its kind.
        for kind, data in ((DESKTOP_IDENTITY_EVENT, {"identity": "acct:org", "label": "a@example.org"}),
                           ("probe.state", {"holder": "probe:1", "state": "quarantined"}),
                           ("alert-latch", {"key": "lane-down:codex-1", "active": True})):
            with store.transaction("seed") as conn:
                store.audit_as(None)
                raw_event(conn, kind, data)
                raw_event(conn, kind, {})
        schema = store.query("SELECT * FROM schema_version")
        old_events = events_after(store, 0)
    with Store(path, initialize=initialize) as store:
        assert store.query("SELECT * FROM schema_version") == schema
        assert events_after(store, 0) == old_events
        identity = last_desktop_identity(store.query(
            "SELECT * FROM events WHERE kind=? ORDER BY event_id DESC LIMIT 8", (DESKTOP_IDENTITY_EVENT,)))
        assert identity == {"identity": "acct:org", "label": "a@example.org"}
        found = store.query(PROBE_RECORD, ("probe:1",))
        assert [json.loads(row["data_json"])["state"] for row in found if row["hit"]] == ["quarantined"]
        latches = load_latches(store.query("SELECT data_json FROM events WHERE kind='alert-latch' ORDER BY event_id"))
        assert latches == {"lane-down:codex-1": {"key": "lane-down:codex-1", "active": True}}
        mark = newest(store)
        store.add_event(DESKTOP_IDENTITY_EVENT, data={"identity": "acct2:org", "label": "b@example.org"})
        assert len(events_after(store, mark)) == 1
        with Store(path, read_only=True) as reader:
            assert reader.query("SELECT name FROM sqlite_temp_master WHERE type='trigger'") == []
            assert last_desktop_identity(reader.query(
                "SELECT * FROM events WHERE kind=? ORDER BY event_id DESC LIMIT 8",
                (DESKTOP_IDENTITY_EVENT,)))["label"] == "b@example.org"
