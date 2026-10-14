"""A send's notice stays with its person bubble on release/217 (C-29.17).

The reference folds local rows, journal entries, focus and receipts independently
of the Swift probe. P1/P2 pin placement and status; P4 pins waiting behind an
unreceipted stuck send; P7 pins restart restoration; P8 pins composer, sidebar
and retrying-create notices. There is no queue tray on this release line.
"""

from __future__ import annotations

from collections import Counter
from pathlib import Path
import tempfile

from hypothesis import HealthCheck, given, settings, strategies as st

from tests.frontend.conftest import needs_swift, run_probe, write_json

pytestmark = needs_swift

CID, OTHER = "cv-send-a", "cv-send-b"
CREATE, DRAFT = "req-new", "draft:req-new"
SETTINGS = {"model": "opus[1m]", "effort": None, "fast": False,
            "permission": "ask", "auto_continue": True}
OPEN = {"queued", "sending", "failed"}
STATES = ("queued", "sending", "failed", "acknowledged", "withdrawn")
RECEIPT_STATES = ("queued", "waiting", "starting", "running", "approval-needed", "complete",
                  "failed", "interrupted", "cancelled", "delivery-unknown")
WAITING_STATUS = "Waiting: a message above has not been sent"
LABELS = {"send-now": "Send now", "try-again": "Try again", "withdraw": "Withdraw"}


def conversation(cid: str, held: bool = False) -> dict:
    out = {"conversation_id": cid, "provider": "claude", "title": cid,
           "workspace": "/tmp/" + cid, "workspace_kind": "in-place", "allow_main": False,
           "settings": SETTINGS, "origin": "app", "created_at": "2026-09-27T12:00:00Z",
           "updated_at": "2026-10-14T12:00:00Z", "pending_approvals": 0, "active": False}
    if held:
        out["blocked_by"] = "unfinished-turn"
    return out


def failure(reason: str = "operational", count: int | None = 2) -> dict:
    answers = {
        "operational": (1, None, "operation failed; inspect daemon status", "inspect daemon status", True),
        "busy": (69, "busy", "busy: the daemon is at its connection cap", "send again in a moment", True),
        "no-answer": (None, None, "message.submit had no answer within 15 s", None, True),
        "copy-blocked": (1, "copy-blocked", "copy-blocked: a directory sits at the stored image's name",
                         "move that directory out of the way, then send again", False),
        "bad-settings": (2, "bad-settings", "bad-settings: settings.effort must be a string or null", None, False),
        "transport": (None, None, "the socket write failed", None, False),
    }
    code, slug, message, fix, retryable = answers[reason]
    out = {"message": message, "retryable": retryable}
    for key, value in (("code", code), ("reason", slug), ("fix", fix), ("consecutive", count)):
        if value is not None:
            out[key] = value
    return out


def entry(key: str, order: int, *, cid: str = CID, state: str = "queued", failed: dict | None = None,
          text: str | None = None, attachments: tuple[str, ...] = (), kind: str = "message.submit",
          settings_value: dict | None = None) -> dict:
    out = {"key": key, "kind": kind, "order": order, "conversation": cid, "state": state,
           "attempts": 0 if failed is None else failed.get("consecutive", 1),
           "waitingForPredecessor": False, "createdAt": "2026-10-14T12:00:00Z"}
    if failed is not None:
        out["failure"] = failed
    if kind == "message.submit":
        out["message"] = {"text": text if text is not None else "journaled " + key,
                          "attachments": list(attachments), "settings": settings_value or SETTINGS}
    else:
        out["create"] = {"request_id": key, "provider": "claude", "workspace": "/tmp/new-conversation",
                         "workspace_kind": "in-place", "allow_main": False, "settings": SETTINGS}
    return out


def receipt(mid: str, seq: int, state: str, *, cid: str = CID, text: str | None = None) -> dict:
    out = {"message_id": mid, "conversation_id": cid, "seq": seq, "origin": "person", "state": state}
    if text is not None:
        out["text"] = text
    return out


def local(mid: str, *, cid: str = CID, text: str | None = None,
          attachments: tuple[str, ...] = (), settings_value: dict | None = None) -> dict:
    return {"local": {"conversation_id": cid, "message_id": mid,
                      "text": text if text is not None else "local " + mid,
                      "attachments": list(attachments), "settings": settings_value or SETTINGS}}


def detail(failed: dict) -> str:
    prefix = failed.get("reason", "") + ": "
    return failed["message"][len(prefix):] if failed.get("reason") and failed["message"].startswith(prefix) \
        else failed["message"]


def needs_person(failed: dict) -> bool:
    return failed.get("code") == 1 and failed["message"].startswith("copy-blocked: ")


def notice(key: str, kind: str, status: str, actions: list[str], failed: dict | None = None,
           then: str | None = None) -> dict:
    return {"key": key, "kind": kind, "status": status, "actions": actions,
            "labels": [LABELS[action] for action in actions], "detail": detail(failed) if failed else None,
            "reason": failed.get("reason") if failed else None, "fix": failed.get("fix") if failed else None,
            "then": then, "failures": failed.get("consecutive", 1) if failed else 0}


def own_notice(item: dict) -> dict | None:
    failed = item.get("failure")
    if item["state"] not in OPEN or failed is None:
        return None
    withdraw = ["withdraw"] if item["kind"] == "message.submit" else []
    if item["state"] == "failed":
        if needs_person(failed):
            return notice(item["key"], "needs-person", "Not sent: this needs you first", ["try-again"] + withdraw,
                          failed, "When that is done, choose Try again.")
        words = "Not sent: the app cannot send it" if failed.get("code") is None else "Not sent: the daemon refused it"
        return notice(item["key"], "refused", words, ["try-again"] + withdraw, failed)
    count = failed.get("consecutive", 1)
    if count < 2:
        return None
    return notice(item["key"], "retrying", f"Not sent yet: {count} tries failed; the app keeps trying",
                  (["send-now"] if item["state"] == "queued" else []) + withdraw, failed)


def all_notices(entries: dict[str, dict]) -> dict[str, dict]:
    out, blocked = {}, set()
    for item in sorted(entries.values(), key=lambda item: item["order"]):
        own = own_notice(item)
        if own:
            out[item["key"]] = own
            if item["kind"] == "message.submit":
                blocked.add(item["conversation"])
        elif item["kind"] == "message.submit" and item["conversation"] in blocked:
            out[item["key"]] = notice(item["key"], "waiting", WAITING_STATUS, ["withdraw"])
    return out


class Reference:
    """The rules for notice placement and restoration, without Swift projections."""

    def __init__(self):
        self.conversations: dict[str, dict] = {}
        self.timelines: dict[str, dict[str, dict]] = {}
        self.entries: dict[str, dict] = {}
        self.notices: dict[str, dict] = {}
        self.focused = None

    def turn(self, cid: str, mid: str) -> dict:
        turns = self.timelines.setdefault(cid, {})
        if mid not in turns:
            turns[mid] = {"state": "sending", "seq": None, "origin": None, "person_text": None,
                          "attachments": [], "settings": None, "items": 0}
        return turns[mid]

    def restore(self, cid: str):
        if cid.startswith("draft:"):
            return
        turns = self.timelines[cid]
        for item in sorted(self.entries.values(), key=lambda item: item["order"]):
            if item["kind"] != "message.submit" or item["conversation"] != cid or item["key"] in turns:
                continue
            message = item.get("message", {})
            self.turn(cid, item["key"]).update(person_text=message.get("text", ""),
                                               attachments=message.get("attachments", []), origin="person",
                                               settings=message.get("settings"))

    def fold(self, step: dict):
        for item in step.get("upsert", []):
            self.conversations[item["conversation_id"]] = item
        for item in step.get("receipts", []):
            turn = self.turn(item["conversation_id"], item["message_id"])
            turn.update(state=item["state"], seq=item["seq"], origin=item["origin"])
            if turn["person_text"] is None and "text" in item:
                turn["person_text"] = item["text"]
        if "local" in step:
            item = step["local"]
            turn = self.turn(item["conversation_id"], item["message_id"])
            turn.update(person_text=item["text"], attachments=item["attachments"],
                        origin=turn["origin"] or "person", settings=turn["settings"] or item["settings"])
        if "sends" in step:
            self.entries = {item["key"]: item for item in step["sends"] if item["state"] in OPEN}
            self.notices = all_notices(self.entries)
            for cid in list(self.timelines):
                self.restore(cid)
        if "withdraw_local" in step:
            self.timelines[step.get("withdraw_conversation", CID)][step["withdraw_local"]]["state"] = "cancelled"
        if "focus" in step:
            self.focused = step["focus"]
            if self.focused is not None:
                self.timelines.setdefault(self.focused, {})
                self.restore(self.focused)

    def unreceipted(self, cid: str, key: str) -> bool:
        return self.timelines.get(cid, {}).get(key, {}).get("state", "sending") == "sending"

    def stuck(self, cid: str, before: int | None = None) -> dict | None:
        for item in sorted(self.entries.values(), key=lambda item: item["order"]):
            own = self.notices.get(item["key"])
            if item["kind"] == "message.submit" and item["conversation"] == cid and own \
                    and own["kind"] != "waiting" and self.unreceipted(cid, item["key"]) \
                    and (before is None or item["order"] < before):
                return own
        return None

    def shown(self, cid: str, key: str) -> dict | None:
        own = self.notices.get(key)
        if own is None or not self.unreceipted(cid, key):
            return None
        if own["kind"] == "waiting" and self.stuck(cid, self.entries[key]["order"]) is None:
            return None
        return own

    def problem(self, cid: str) -> str | None:
        kinds = {own["kind"] for item in self.entries.values()
                 if item["kind"] == "message.submit" and item["conversation"] == cid
                 and (own := self.shown(cid, item["key"])) is not None}
        return next((kind for kind in ("needs-person", "refused", "retrying") if kind in kinds), None)


def run_layout(core_probe, steps: list[dict]) -> list[dict]:
    with tempfile.TemporaryDirectory(prefix="sf-send-placement-") as scratch:
        path = write_json(Path(scratch) / "input.json", {"conversation_id": CID,
                          "conversations": [CID, OTHER, DRAFT], "steps": steps})
        return run_probe(core_probe, "send-layout", path)["snapshots"]


def view(snapshot: dict, cid: str = CID) -> dict:
    return snapshot["conversations"][cid]


def bubbles(snapshot: dict, cid: str = CID) -> list[dict]:
    timeline = view(snapshot, cid)["timeline"]
    return [] if timeline is None else [item for item in timeline["items"] if item["type"] == "person"]


def bubble(snapshot: dict, key: str, cid: str = CID) -> dict:
    return next(item for item in bubbles(snapshot, cid) if item["message_id"] == key)


def assert_reference(steps: list[dict], snapshots: list[dict]):
    reference = Reference()
    for index, (step, snapshot) in enumerate(zip(steps, snapshots, strict=True)):
        old_entries = reference.entries
        reference.fold(step)
        assert snapshot["focused"] == reference.focused, index
        assert snapshot["sends"] == sorted(reference.entries), index
        assert snapshot["send_notices"] == reference.notices, index
        creates = [reference.notices[item["key"]] for item in sorted(reference.entries.values(), key=lambda e: e["order"])
                   if item["kind"] == "conversation.create" and item["key"] in reference.notices
                   and reference.notices[item["key"]]["kind"] == "retrying"]
        assert snapshot["create_notices"] == creates, index
        if "sends" in step:
            assert snapshot["did"]["differs"] == (reference.entries != old_entries), index
            assert snapshot["did"]["differs_after"] is False, index
        if "sends" in step or "focus" in step:
            assert snapshot["did"]["idempotent"] is True, index
        for cid in (CID, OTHER, DRAFT):
            actual = view(snapshot, cid)
            assert actual["stuck"] == reference.stuck(cid), (index, cid)
            assert actual["send_problem"] == reference.problem(cid), (index, cid)
            assert actual["sidebar"] == (reference.problem(cid) if cid in reference.conversations else None), (index, cid)
            keys = {item["key"] for item in reference.entries.values()
                    if item["kind"] == "message.submit" and item["conversation"] == cid}
            keys.update(reference.timelines.get(cid, {}))
            assert actual["notices"] == {key: reference.shown(cid, key) for key in keys}, (index, cid)
            assert actual["stuck_before"] == {item["key"]: reference.stuck(cid, item["order"])
                                                for item in reference.entries.values() if item["conversation"] == cid}, (index, cid)
            turns = reference.timelines.get(cid)
            if turns is None:
                assert actual["timeline"] is None, (index, cid)
                continue
            timeline = actual["timeline"]
            assert set(timeline["turns"]) == set(turns), (index, cid)
            for key, expected in turns.items():
                for field, value in expected.items():
                    assert timeline["turns"][key][field] == value, (index, cid, key, field)
            # All person messages appear exactly once, including behind a live
            # turn or a hold. Every shown notice belongs to its own bubble (P1).
            rows = bubbles(snapshot, cid)
            assert Counter(row["message_id"] for row in rows) == Counter(turns.keys()), (index, cid)
            assert [row["message_id"] for row in rows] == timeline["display_order"], (index, cid)
            for row in rows:
                key = row["message_id"]
                expected = reference.shown(cid, key)
                assert row["notice"] == expected, (index, cid, key)
                assert row["notice_under_bubble"] == (expected is not None and expected["kind"] != "waiting"), (index, cid, key)
                if expected:
                    assert row["status_text"] == expected["status"], (index, cid, key)  # P2
                    if expected["kind"] == "waiting":
                        earlier = reference.stuck(cid, reference.entries[key]["order"])
                        assert earlier is not None  # P4
                        ids = [item["message_id"] for item in rows]
                        assert ids.index(earlier["key"]) < ids.index(key), (index, cid, key)
                elif turns[key]["state"] == "sending":
                    assert row["status_text"] == "Sending", (index, cid, key)
            ordered = [item["key"] for item in sorted(reference.entries.values(), key=lambda item: item["order"])
                       if item["kind"] == "message.submit" and item["conversation"] == cid
                       and item["key"] in turns and reference.unreceipted(cid, item["key"])]
            assert [row["message_id"] for row in rows if row["message_id"] in ordered] == ordered, (index, cid)


def test_c29_17_a_lone_failing_send_shows_why_under_its_bubble(core_probe):
    first = entry("s1", 1, text="Look at this", attachments=("sha-image",))
    once = {**first, "failure": failure(count=1)}
    twice = {**first, "failure": failure()}
    stopped = {**first, "state": "failed", "failure": failure("copy-blocked", 3)}
    steps = [{"upsert": [conversation(CID)]}, {"focus": CID}, {"sends": [first]},
             {"sends": [once]}, {"sends": [twice]}, {"sends": [stopped]}]
    snapshots = run_layout(core_probe, steps)
    assert_reference(steps, snapshots)
    assert bubble(snapshots[3], "s1")["status_text"] == "Sending"
    assert bubble(snapshots[4], "s1")["notice"]["kind"] == "retrying"
    shown = bubble(snapshots[5], "s1")["notice"]
    assert shown["kind"] == "needs-person" and shown["fix"] == stopped["failure"]["fix"]
    assert shown["detail"] == "a directory sits at the stored image's name"
    assert shown["labels"] == ["Try again", "Withdraw"]


def test_c29_17_a_stuck_message_and_the_one_behind_it_are_person_bubbles(core_probe):
    stuck = entry("s1", 1, state="failed", failed=failure("bad-settings", 1))
    behind = entry("s2", 2)
    steps = [{"upsert": [conversation(CID, held=True)]},
             {"receipts": [receipt("live", 1, "running", text="earlier")]}, {"focus": CID},
             {"sends": [stuck, behind]}]
    snapshots = run_layout(core_probe, steps)
    assert_reference(steps, snapshots)
    snapshot = snapshots[-1]
    assert [row["message_id"] for row in bubbles(snapshot)] == ["live", "s1", "s2"]
    assert bubble(snapshot, "s1")["notice_under_bubble"] is True
    waiting = bubble(snapshot, "s2")
    assert waiting["status_text"] == WAITING_STATUS and waiting["notice_under_bubble"] is False
    assert waiting["notice"]["labels"] == ["Withdraw"]


def test_c29_17_restart_restores_text_attachments_settings_in_outbox_order(core_probe):
    stuck = entry("s1", 1, state="failed", failed=failure("copy-blocked", 1),
                  text="the chart, please", attachments=("sha-a", "sha-b"))
    behind = entry("s2", 2, text="and the table")
    steps = [{"upsert": [conversation(CID)]}, {"sends": [behind, stuck]},
             {"receipts": [receipt("earlier", 1, "complete", text="a receipted turn")]},
             {"focus": CID}, {"focus": CID}, {"sends": [behind, stuck]}]
    snapshots = run_layout(core_probe, steps)
    assert_reference(steps, snapshots)
    assert view(snapshots[1])["timeline"] is None
    assert view(snapshots[2])["timeline"]["order"] == ["earlier"]
    focused = view(snapshots[3])["timeline"]
    assert focused["order"] == ["earlier", "s1", "s2"]
    assert focused["turns"]["s1"]["person_text"] == "the chart, please"
    assert focused["turns"]["s1"]["attachments"] == ["sha-a", "sha-b"]
    assert focused["turns"]["s1"]["settings"] == SETTINGS
    assert view(snapshots[4])["timeline"] == focused == view(snapshots[5])["timeline"]


def test_c29_17_partial_restart_restores_the_stuck_message_above_its_waiter(core_probe):
    """A later optimistic row must not put a restored predecessor below it (P4/P7)."""
    stuck = entry("s1", 1, state="failed", failed=failure("bad-settings", 1))
    behind = entry("s2", 2)
    steps = [{"upsert": [conversation(CID)]}, {"focus": CID}, local("s2"), {"sends": [stuck, behind]}]
    snapshots = run_layout(core_probe, steps)
    assert_reference(steps, snapshots)
    assert [row["message_id"] for row in bubbles(snapshots[-1])] == ["s1", "s2"]


def test_c29_17_restore_never_changes_a_receipted_turn(core_probe):
    """A stale journal cannot replace the text or state already received (P7)."""
    stale = entry("s1", 1, state="failed", failed=failure("copy-blocked", 1),
                  text="a different journal text", attachments=("sha-stale",))
    steps = [{"upsert": [conversation(CID)]}, {"focus": CID},
             {"receipts": [receipt("s1", 1, "complete", text="the daemon's original text")]},
             {"sends": [stale]}, {"focus": CID}, {"sends": [stale]}]
    snapshots = run_layout(core_probe, steps)
    assert_reference(steps, snapshots)
    original = view(snapshots[2])["timeline"]["turns"]["s1"]
    for snapshot in snapshots[3:]:
        assert view(snapshot)["timeline"]["turns"]["s1"] == original
        assert bubble(snapshot, "s1")["text"] == "the daemon's original text"
        assert bubble(snapshot, "s1")["notice"] is None


def test_c29_17_a_receipt_does_not_reorder_restored_local_sends(core_probe):
    """An unrelated receipt retains the restored predecessor above its waiter."""
    stuck = entry("s1", 1, state="failed", failed=failure("bad-settings", 1))
    behind = entry("s2", 2)
    steps = [{"upsert": [conversation(CID)]}, {"focus": CID}, local("s2"),
             {"sends": [stuck, behind]}, {"receipts": [receipt("earlier", 1, "running")]}]
    assert_reference(steps, run_layout(core_probe, steps))


def test_c29_17_a_receipt_clears_the_notice_waiting_composer_and_sidebar(core_probe):
    stuck = entry("s1", 1, failed=failure())
    behind = entry("s2", 2)
    steps = [{"upsert": [conversation(CID)]}, {"focus": CID}, {"sends": [stuck, behind]},
             {"receipts": [receipt("s1", 1, "queued")]}, {"sends": [stuck, behind]}]
    snapshots = run_layout(core_probe, steps)
    assert_reference(steps, snapshots)
    assert view(snapshots[2])["stuck"]["key"] == "s1"
    for snapshot in snapshots[3:]:
        assert all(row["notice"] is None for row in bubbles(snapshot))
        assert view(snapshot)["stuck"] is None
        assert view(snapshot)["send_problem"] is None and view(snapshot)["sidebar"] is None
        assert bubble(snapshot, "s2")["status_text"] == "Sending"


def test_c29_17_a_needs_person_create_is_a_failed_draft_with_its_fix(core_probe):
    retrying = entry(CREATE, 3, cid=DRAFT, kind="conversation.create", failed=failure())
    stopped = {**retrying, "state": "failed", "failure": failure("copy-blocked", 1)}
    message = entry("d1", 4, cid=DRAFT, text="the image, please", attachments=("sha-draft",))
    steps = [{"upsert": [conversation(CID)]}, {"focus": CID}, {"sends": [retrying, message]},
             {"sends": [stopped, message]}, {"focus": DRAFT}, {"sends": [stopped, message]}]
    snapshots = run_layout(core_probe, steps)
    assert_reference(steps, snapshots)
    assert snapshots[2]["create_notices"] == [own_notice(retrying)]
    assert snapshots[2]["failed_drafts"] == []
    for snapshot in snapshots[3:]:
        assert snapshot["create_notices"] == []
        saved = snapshot["failed_drafts"][0]
        assert saved["id"] == CREATE and saved["messages"] == ["d1"]
        assert saved["text"] == "the image, please" and saved["fix"] == stopped["failure"]["fix"]
        assert saved["failure"]["needs_person"] is True
        assert saved["detail"] == "a directory sits at the stored image's name"
        assert bubbles(snapshot, DRAFT) == []


@st.composite
def scenarios(draw):
    """A journal before/after focus, missing rows, receipts, holds and every kind/state."""
    steps = [{"upsert": [conversation(CID, draw(st.booleans())), conversation(OTHER, draw(st.booleans()))]}]
    prior = [draw(st.sampled_from(("waiting", "starting", "running", "approval-needed"))),
             *draw(st.lists(st.sampled_from(RECEIPT_STATES), min_size=0, max_size=2))]
    steps.append({"receipts": [receipt(f"r{i}", i + 1, state, text=f"receipted {i}")
                                for i, state in enumerate(prior)]})
    focus_first = draw(st.booleans())
    if focus_first:
        steps.append({"focus": draw(st.sampled_from((CID, OTHER)))})
    entries = []
    for index in range(draw(st.integers(min_value=1, max_value=4))):
        key, cid = f"s{index}", draw(st.sampled_from((CID, OTHER)))
        state = draw(st.sampled_from(STATES))
        failed = None
        if state == "failed":
            failed = failure(draw(st.sampled_from(("copy-blocked", "bad-settings", "transport"))),
                             draw(st.one_of(st.none(), st.integers(1, 5))))
        elif draw(st.booleans()):
            failed = failure(draw(st.sampled_from(("operational", "busy", "no-answer"))),
                             draw(st.one_of(st.none(), st.integers(1, 5))))
        images = tuple(f"sha-{key}-{i}" for i in range(draw(st.integers(0, 2))))
        settings_value = {**SETTINGS, "effort": draw(st.sampled_from((None, "low", "high"))),
                          "fast": draw(st.booleans())}
        item = entry(key, index + 1, cid=cid, state=state, failed=failed, attachments=images,
                     settings_value=settings_value)
        entries.append(item)
        placement = draw(st.sampled_from(("missing", "local", "receipted")))
        if placement == "local":
            steps.append(local(key, cid=cid, attachments=images, settings_value=settings_value))
        elif placement == "receipted":
            steps.append({"receipts": [receipt(key, len(prior) + index + 1,
                                               draw(st.sampled_from(RECEIPT_STATES)), cid=cid, text="already received " + key)]})
    # Creates own draft messages; those must never become restored timeline rows.
    create_state = draw(st.sampled_from(STATES))
    create_failure = failure(draw(st.sampled_from(("copy-blocked", "bad-settings"))), 1) if create_state == "failed" \
        else failure("operational", draw(st.integers(1, 4))) if draw(st.booleans()) else None
    entries.extend([entry(CREATE, 10, cid=DRAFT, state=create_state, failed=create_failure,
                          kind="conversation.create"), entry("d1", 11, cid=DRAFT)])
    steps.append({"sends": draw(st.permutations(entries))})
    steps.append({"focus": CID})
    steps.append({"focus": OTHER})
    steps.append({"focus": DRAFT})
    steps.append({"sends": entries})
    steps.append({"receipts": [receipt("r0", 1, "running", text="receipted 0")]})
    arrivals = draw(st.lists(st.integers(0, len(entries) - 3), unique=True, max_size=4))
    for index in arrivals:
        item = entries[index]
        steps.append({"receipts": [receipt(item["key"], 100 + index,
                                           draw(st.sampled_from(RECEIPT_STATES)), cid=item["conversation"],
                                           text="daemon text must not replace a local row")]})
    steps.extend([{"sends": entries}, {"focus": CID}, {"focus": None}, {"focus": CID}])
    return steps


@settings(max_examples=40, deadline=None, suppress_health_check=[HealthCheck.too_slow])
@given(steps=scenarios())
def test_c29_17_placement_restoration_and_receipts_follow_the_reference(core_probe, steps):
    """P1/P2/P4/P7/P8 after every fold, across restart, holds, live turns and receipts."""
    assert_reference(steps, run_layout(core_probe, steps))
