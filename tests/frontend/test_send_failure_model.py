"""C-29.17 through the real UIModel, with isolated storage and daemon answers."""
import json

from tests.frontend.conftest import needs_swift, write_json
from tests.frontend.test_app_cutover_start import input_for, show, world

pytestmark = needs_swift


def journal_message(tmp_path, world, *, failure=None):
    entry = {
        "key": "unsent", "kind": "message.submit", "order": 1, "conversation": "cv",
        "message": {"text": "Keep these words", "attachments": [], "settings": world.settings()},
        "state": "failed" if failure else "queued", "attempts": 1 if failure else 0,
        "waitingForPredecessor": False, "createdAt": "2026-10-14T12:00:00Z",
    }
    if failure:
        entry["failure"] = {**failure, "reason": "copy-blocked", "retryable": False, "consecutive": 1}
    path = tmp_path / "app/support/outbox.json"
    write_json(path, {"version": 1, "nextOrder": 2, "entries": [entry],
                      "chains": {"cv": {}}})
    return path


def test_c29_17_pump_applies_retrying_sends_before_its_early_return(cutover_model_probe, tmp_path, world):
    error = {"code": 1, "message": "operation failed; inspect daemon status"}
    data = input_for(tmp_path, world, focus="cv", send_error=error, steps=[
        {"action": "pump", "id": "unsent", "failures": 1},
        {"action": "send-action", "choice": "send-now", "id": "unsent", "failures": 2},
    ])
    journal_message(tmp_path, world)
    initial, once, twice = show(cutover_model_probe, tmp_path, data)["snapshots"]
    assert initial["turns"] == [{"key": "unsent", "state": "sending"}]
    assert once["notices"] == [] and once["sends"][0]["failures"] == 1
    assert twice["notices"] == [{
        "key": "unsent", "kind": "retrying",
        "status": "Not sent yet: 2 tries failed; the app keeps trying",
    }]


def test_c29_17_try_again_uses_the_same_message_and_keeps_its_count(cutover_model_probe, tmp_path, world):
    error = {"code": 1, "message": "copy-blocked: cannot store the image", "fix": "Move the directory aside."}
    data = input_for(tmp_path, world, focus="cv", send_error=error, steps=[
        {"action": "send-action", "choice": "try-again", "id": "unsent", "failures": 2},
    ])
    path = journal_message(tmp_path, world, failure=error)
    initial, again = show(cutover_model_probe, tmp_path, data)["snapshots"]
    assert initial["notices"][0]["kind"] == again["notices"][0]["kind"] == "needs-person"
    assert again["sends"] == [{"key": "unsent", "state": "failed", "failures": 2}]
    assert again["footer"] == "A message was not sent; its conversation says why."
    entries = json.loads(path.read_text())["entries"]
    assert len(entries) == 1 and entries[0]["message"]["text"] == "Keep these words"
    assert entries[0]["failure"]["fix"] == error["fix"]


def test_c29_17_withdraw_without_a_receipt_settles_the_local_bubble(cutover_model_probe, tmp_path, world):
    data = input_for(tmp_path, world, focus="cv", steps=[
        {"action": "send-action", "choice": "withdraw", "id": "unsent"},
    ])
    path = journal_message(tmp_path, world)
    out = show(cutover_model_probe, tmp_path, data)
    withdrawn = out["snapshots"][-1]
    assert withdrawn["sends"] == withdrawn["notices"] == []
    assert withdrawn["turns"] == [{"key": "unsent", "state": "cancelled"}]
    assert out["calls"] == []
    entry = json.loads(path.read_text())["entries"][0]
    assert entry["state"] == "withdrawn" and "receipt" not in entry


def test_c29_17_withdraw_folds_a_receipt_for_a_message_that_already_finished(cutover_model_probe, tmp_path, world):
    error = {"code": 1, "message": "copy-blocked: cannot store the image"}
    data = input_for(tmp_path, world, focus="cv", message_status={"messages": [
        {"message_id": "unsent", "conversation_id": "cv", "state": "complete"},
    ]}, steps=[{"action": "send-action", "choice": "withdraw", "id": "unsent"}])
    journal_message(tmp_path, world, failure=error)
    out = show(cutover_model_probe, tmp_path, data)
    finished = out["snapshots"][-1]
    assert finished["sends"] == finished["notices"] == []
    assert finished["turns"] == [{"key": "unsent", "state": "complete"}]
    assert [call["op"] for call in out["calls"]] == ["message.status"]
