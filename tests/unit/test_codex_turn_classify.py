"""C-26.7, C-26.8, C-9.4. A Codex turn's class and closure from its recorded outcome."""

import dataclasses
import json
from datetime import UTC, datetime, timedelta

import pytest

from subfleet.contracts import ClockSource, ExitInfo, Launch, OutcomeClass
from subfleet.conversations import classify, reconcile
from subfleet.conversations.classify import TurnAdapter
from subfleet.conversations.codex_turn import CodexTurn
from tests.unit.test_codex_turn import SPEND, complete_failed_turn, spec


NOW = datetime(2026, 9, 5, 12, 0, tzinfo=UTC)


@pytest.fixture
def classify_recorded_turn(tmp_path, monkeypatch):
    monkeypatch.setattr(classify, "_now", lambda: NOW)
    launch = Launch(
        argv=("codex", "app-server", "--listen", "stdio://"),
        env_add={}, env_remove=(), cwd=str(tmp_path), stdin_path=None,
        stdout_path=str(tmp_path / "stdout"), stderr_path=str(tmp_path / "stderr"),
        raw_stream_path=str(tmp_path / "stream.jsonl"), native_session_id=None, lane_id="codex-4",
        notes={"lane_id": "codex-4", "attempt_id": "job-1/a1"},
    )
    exit_info = ExitInfo(0, None, 0.1, 1234, None)

    def classify_turn(kind, message, stdout=""):
        turn = CodexTurn(spec())
        complete_failed_turn(turn, {"message": message, "codexErrorInfo": kind})
        record = {**dataclasses.asdict(turn.outcome), "native_session_id": "thr-1", "turn_id": "turn-1"}
        (tmp_path / "turn.json").write_text(json.dumps(record))
        (tmp_path / "stdout").write_text(stdout)
        return TurnAdapter("codex").classify(tmp_path, launch, exit_info), record

    return classify_turn


@pytest.mark.parametrize(("clock_source", "hours"), ((ClockSource.GUESSED, 1), (ClockSource.REPORTED, 2)))
def test_a_spend_limited_codex_turn_is_limited_with_an_account_closure(classify_recorded_turn, clock_source, hours):
    """C-26.7, C-26.8, C-9.4. Recorded spend limits close the account at the reported or guessed time."""
    reset = NOW + timedelta(hours=hours)
    stdout = ""
    if clock_source is ClockSource.REPORTED:
        stdout = json.dumps({
            "method": "account/rateLimits/updated",
            "params": {"rateLimits": {"primary": {
                "usedPercent": 100, "windowDurationMins": 300, "resetsAt": int(reset.timestamp()),
            }}},
        }) + "\n"
    kind = "projectSpendLimitExceeded"
    outcome, record = classify_recorded_turn(kind, SPEND[kind], stdout)
    assert outcome.cls is OutcomeClass.LIMITED
    assert outcome.closure.scope == "account"
    assert outcome.closure.lane_id == "codex-4"
    assert outcome.closure.reason.value == "provider-limit"
    assert outcome.closure.clock_source is clock_source
    assert outcome.closure.until_at == reset.isoformat().replace("+00:00", "Z")

    settlement = reconcile.settle(record, provider="codex", turn_seq=1,
                                  gather=lambda: pytest.fail("a provider-ended turn settles from its record"))
    assert settlement.state == "failed"
    assert settlement.reason == "limited"
    assert settlement.continue_elsewhere


def test_a_policy_refused_codex_turn_is_unknown_without_a_closure(classify_recorded_turn):
    """C-26.7, C-26.8. A recorded policy refusal leaves the account open and the message settled."""
    outcome, record = classify_recorded_turn("bioPolicy", "The provider refused this content.")
    assert outcome.cls is OutcomeClass.UNKNOWN
    assert outcome.closure is None
    assert outcome.detail == "turn failed: bioPolicy"

    settlement = reconcile.settle(record, provider="codex", turn_seq=1,
                                  gather=lambda: pytest.fail("a provider-ended turn settles from its record"))
    assert settlement.reason == "bioPolicy"
    assert not settlement.continue_elsewhere
