"""C-5.7: properties of the durable quarantine-resolution record (`subfleet/resolutions.py`).

The daemon keeps no list of what it has done: a request is pending exactly when
no handled event's `handled_through` reaches it. These properties check that
watermark against a reference that tracks each request by hand, over every
interleaving of requests, passes that read a snapshot and handle it later, and
requests that land between the read and the write.
"""

from __future__ import annotations

import json

from hypothesis import given, settings, strategies as st

from subfleet import resolutions
from subfleet.resolutions import CONFIRM_DEAD, FORCE_RELEASE, HANDLED, REQUESTED, Request

MODES = st.sampled_from([CONFIRM_DEAD, FORCE_RELEASE])
NOTES = st.one_of(st.none(), st.text(max_size=8))

#: One step of the protocol: an operator's request, a pass that reads what is
#: pending, or that pass writing its handled event (a pass may be outstanding
#: while more requests arrive, as when a census is slow).
STEPS = st.lists(st.one_of(
    st.tuples(st.just("request"), MODES, NOTES),
    st.just(("read",)),
    st.just(("handle",)),
), max_size=40)


def row(event_id, kind, data):
    return {"event_id": event_id, "ts": f"t{event_id}", "kind": kind, "attempt_id": "j/a1",
            "data_json": json.dumps(data)}


def run(steps):
    """Replay steps as the daemon would write them; return the rows and the reference state."""
    rows, next_id = [], 1
    unhandled: dict[int, tuple[str, str | None]] = {}   # reference: tracked one by one
    snapshot: list[int] | None = None                  # what the outstanding pass read
    handled_sets: list[set[int]] = []
    for step in steps:
        if step[0] == "request":
            _, mode, note = step
            rows.append(row(next_id, REQUESTED, {"mode": mode, "operator_note": note}))
            unhandled[next_id] = (mode, note)
            next_id += 1
        elif step[0] == "read":
            # The worker reads what the record says is pending; the reference
            # must agree at the moment of the read.
            snapshot = [r.event_id for r in resolutions.pending(rows)]
            assert snapshot == sorted(unhandled)
            # A second read before a handle is a pass that died after reading:
            # its snapshot is dropped and its requests are still pending.
        elif step[0] == "handle" and snapshot:
            rows.append(row(next_id, HANDLED, {"handled_through": max(snapshot),
                                               "requests": [{"event_id": i} for i in snapshot]}))
            next_id += 1
            for event_id in snapshot:
                unhandled.pop(event_id, None)
            handled_sets.append(set(snapshot))
            snapshot = None
    return rows, unhandled, handled_sets


@settings(max_examples=400)
@given(STEPS)
def test_c5_7_pending_is_exactly_the_requests_no_pass_handled(steps):
    """Pending by watermark equals the hand-tracked set, in order, with modes and notes."""
    rows, unhandled, _ = run(steps)
    assert [(r.event_id, r.mode, r.operator_note) for r in resolutions.pending(rows)] == [
        (event_id, *unhandled[event_id]) for event_id in sorted(unhandled)]


@settings(max_examples=400)
@given(STEPS)
def test_c5_7_every_request_is_handled_at_most_once_and_none_is_lost(steps):
    """Conservation: each request is pending or in exactly one handled batch; batches are disjoint."""
    rows, unhandled, handled_sets = run(steps)
    requested = {r["event_id"] for r in rows if r["kind"] == REQUESTED}
    for i, first in enumerate(handled_sets):
        for second in handled_sets[i + 1:]:
            assert not first & second
    assert set().union(*handled_sets) | set(unhandled) == requested
    assert not set().union(*handled_sets) & set(unhandled)


@settings(max_examples=400)
@given(STEPS, st.randoms(use_true_random=False))
def test_c5_7_pending_does_not_depend_on_row_order(steps, rng):
    """The daemon and the offline reader may read rows in any order; the answer is the same."""
    rows, _, _ = run(steps)
    shuffled = list(rows)
    rng.shuffle(shuffled)
    assert resolutions.pending(shuffled) == resolutions.pending(rows)


REQUESTS = st.lists(st.builds(Request, st.integers(1, 10_000), st.none(), MODES, NOTES), max_size=12)


@given(REQUESTS)
def test_c5_7_a_force_release_is_never_downgraded(requests):
    """Merged mode is force-release iff any request asked it; adding a request never undoes it."""
    merged = resolutions.merge(requests)
    assert merged["force_release"] == any(r.mode == FORCE_RELEASE for r in requests)
    assert merged["mode"] == (FORCE_RELEASE if merged["force_release"] else CONFIRM_DEAD)
    for extra in (Request(10_001, None, CONFIRM_DEAD, "later"), Request(10_002, None, FORCE_RELEASE, None)):
        if merged["force_release"]:
            assert resolutions.merge([*requests, extra])["force_release"]


@given(REQUESTS)
def test_c5_7_the_merged_note_is_the_newest_given_for_what_is_done(requests):
    """The note recorded with the resolution belongs to a request of the mode acted on."""
    merged = resolutions.merge(requests)
    notes = [r.operator_note for r in requests if r.mode == merged["mode"] and r.operator_note is not None]
    assert merged["operator_note"] == (notes[-1] if notes else None)


@given(st.lists(st.one_of(st.text(max_size=12), st.just("{}"), st.just("[1]"),
                          st.just('{"mode": 7}'), st.just('{"handled_through": "x"}'),
                          st.just('{"handled_through": true}')), max_size=8),
       st.lists(st.sampled_from([REQUESTED, HANDLED]), min_size=8, max_size=8))
def test_c5_7_unreadable_rows_never_raise_and_never_force(payloads, kinds):
    """Rows no writer makes are read safely: never a crash, never an override by accident."""
    rows = [{"event_id": i + 1, "ts": None, "kind": kind, "attempt_id": "j/a1", "data_json": payload}
            for i, (payload, kind) in enumerate(zip(payloads, kinds))]
    for request in resolutions.pending(rows):
        assert request.mode == CONFIRM_DEAD


@given(STEPS, st.sampled_from(["quarantined", "lost", "interrupted"]))
def test_c5_7_show_reports_pending_only_while_quarantined(steps, state):
    """`show`'s view: pending requests only for a quarantined attempt; `last` is the newest handled."""
    rows, unhandled, handled_sets = run(steps)
    shown = resolutions.view([{"attempt_id": "j/a1", "seq": 1, "state": state}], rows)
    if not rows:
        assert shown is None
        return
    expected = sorted(unhandled) if state == "quarantined" else []
    assert [r["event_id"] for r in shown["pending"]] == expected
    assert (shown["last"] is None) == (not handled_sets)
    if handled_sets:
        assert shown["last"]["requests"] == len(handled_sets[-1])
