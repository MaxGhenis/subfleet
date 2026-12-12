"""C-26.7, C-26.8, C-9.4. A Codex turn's class and closure from its recorded outcome."""

import dataclasses
import json
from datetime import UTC, datetime, timedelta
from io import StringIO
from pathlib import Path

import pytest

from subfleet.contracts import ClockSource, ClosureReason, ExitInfo, Launch, OutcomeClass
from subfleet.conversations import classify, reconcile
from subfleet.conversations.classify import TurnAdapter
from subfleet.conversations.codex_turn import CodexTurn
from tests.unit.test_codex_turn import SPEND, complete_failed_turn, spec


NOW = datetime(2026, 9, 5, 12, 0, tzinfo=UTC)


@pytest.fixture
def classify_recorded_turn(monkeypatch):
    monkeypatch.setattr(classify, "_now", lambda: NOW)
    path = Path("/nonexistent-subfleet-recorded-turn")
    launch = Launch(
        argv=("codex", "app-server", "--listen", "stdio://"),
        env_add={}, env_remove=(), cwd=str(path), stdin_path=None,
        stdout_path=str(path / "stdout"), stderr_path=str(path / "stderr"),
        raw_stream_path=str(path / "stream.jsonl"), native_session_id=None, lane_id="codex-4",
        notes={"lane_id": "codex-4", "attempt_id": "job-1/a1"},
    )
    exit_info = ExitInfo(0, None, 0.1, 1234, None)

    def classify_turn(kind, message, stdout="", *, legacy=False, prior_error=None, recorded_state=None):
        turn = CodexTurn(spec())
        complete_failed_turn(turn, {"message": message, "codexErrorInfo": kind}, prior_error=prior_error)
        record = {**dataclasses.asdict(turn.outcome), "native_session_id": "thr-1", "turn_id": "turn-1"}
        if legacy:
            record.pop("limited")
            record.pop("limit_kind", None)
        if recorded_state is not None:
            record["state"] = recorded_state
        files = {"turn.json": json.dumps(record), "stdout": stdout}
        monkeypatch.setattr(classify, "open_state", lambda file: StringIO(files[file.name]))
        return TurnAdapter("codex").classify(path, launch, exit_info), record

    return classify_turn


@pytest.mark.parametrize("state, expected", [("complete", OutcomeClass.OK), ("interrupted", OutcomeClass.UNKNOWN)])
def test_persisted_codex_terminal_state_takes_precedence_over_quota(classify_recorded_turn, state, expected):
    kind = "projectSpendLimitExceeded"
    outcome, record = classify_recorded_turn(kind, SPEND[kind], recorded_state=state)
    assert record["limited"]
    assert outcome.cls is expected
    assert outcome.closure is None


@pytest.mark.parametrize("prior_spend", [False, True])
@pytest.mark.parametrize("kind", ["someFutureKind", "limited", "bioPolicy", "unlisted_projectSpendLimitExceeded_v2"])
def test_an_explicit_nonquota_kind_leaves_the_account_open(classify_recorded_turn, kind, prior_spend):
    prior_kind = "projectSpendLimitExceeded"
    earlier = {"willRetry": False, "error": {"message": SPEND[prior_kind], "codexErrorInfo": prior_kind}}
    outcome, record = classify_recorded_turn(kind, "A synthetic provider failure.",
                                             prior_error=earlier if prior_spend else None)

    assert record["reason"] == kind
    assert record["detail"] == "A synthetic provider failure."
    assert record["limited"] is False
    assert "limit_kind" not in record
    assert outcome.cls is OutcomeClass.UNKNOWN
    assert outcome.detail == f"turn failed: {kind}"
    assert outcome.closure is None

    settlement = reconcile.settle(record, provider="codex", turn_seq=1,
                                  gather=lambda: pytest.fail("a provider-ended turn settles from its record"))
    assert (settlement.state, settlement.reason, settlement.continue_elsewhere) == ("failed", kind, False)


@pytest.mark.parametrize("legacy", [False, True], ids=["current", "legacy"])
@pytest.mark.parametrize(("clock_source", "hours"), ((ClockSource.GUESSED, 1), (ClockSource.REPORTED, 2)))
def test_a_spend_limited_codex_turn_is_limited_with_an_account_closure(classify_recorded_turn,
                                                                    clock_source, hours, legacy):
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
    outcome, record = classify_recorded_turn(kind, SPEND[kind], stdout, legacy=legacy)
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


def _rate_window(used, hours, minutes=300, **overrides):
    return {"usedPercent": used, "resetsAt": int((NOW + timedelta(hours=hours)).timestamp()),
            "windowDurationMins": minutes, **overrides}


def _rate_snapshot(snapshot):
    return json.dumps({"method": "account/rateLimits/updated", "params": {"rateLimits": snapshot}}) + "\n"


@pytest.mark.parametrize("snapshot, clock_source, hours", [
    pytest.param({}, ClockSource.GUESSED, 1, id="empty"),
    pytest.param({"primary": _rate_window(25, 6)}, ClockSource.GUESSED, 1, id="partial"),
    pytest.param({"primary": _rate_window(25, 6), "secondary": _rate_window(100, 2, 10080)},
                 ClockSource.REPORTED, 2, id="mixed"),
    pytest.param({"primary": _rate_window(100, 2), "secondary": _rate_window(100, 6, 10080)},
                 ClockSource.REPORTED, 6, id="two-full"),
    pytest.param({"primary": _rate_window(100, 2, minutes=None)}, ClockSource.REPORTED, 2, id="null-duration"),
    pytest.param({"primary": {"usedPercent": 100, "resetsAt": int((NOW + timedelta(hours=2)).timestamp())}},
                 ClockSource.REPORTED, 2, id="absent-duration"),
    pytest.param({"primary": _rate_window(25, 6), "secondary": _rate_window(100, 2, minutes=True)},
                 ClockSource.GUESSED, 1, id="malformed-duration"),
    pytest.param({"primary": _rate_window(101, 6), "secondary": _rate_window(100, 2, 10080)},
                 ClockSource.REPORTED, 2, id="malformed-percent"),
    pytest.param({"primary": _rate_window(100, 6, resetsAt=10**25), "secondary": _rate_window(100, 2, 10080)},
                 ClockSource.REPORTED, 2, id="malformed-reset"),
    pytest.param({"primary": _rate_window(100, -1)}, ClockSource.GUESSED, 1, id="expired-reset"),
    pytest.param([_rate_window(100, 6)], ClockSource.GUESSED, 1, id="malformed-snapshot"),
    pytest.param({"primary": _rate_window(25, 6), "credits": {"hasCredits": False}},
                 ClockSource.GUESSED, 1, id="credits-are-distinct"),
])
def test_spend_refusal_uses_only_a_valid_reached_window(classify_recorded_turn, snapshot, clock_source, hours):
    kind = "projectSpendLimitExceeded"
    outcome, _ = classify_recorded_turn(kind, SPEND[kind], _rate_snapshot(snapshot))

    assert outcome.cls is OutcomeClass.LIMITED
    assert outcome.closure.clock_source is clock_source
    assert outcome.closure.until_at == (NOW + timedelta(hours=hours)).isoformat().replace("+00:00", "Z")
    assert outcome.closure.scope == "account"
    assert outcome.closure.reason is ClosureReason.PROVIDER_LIMIT


@pytest.mark.parametrize("credits, reason", [
    pytest.param({}, ClosureReason.PROVIDER_LIMIT, id="usage"),
    pytest.param({"hasCredits": False}, ClosureReason.CREDITS, id="credits"),
])
@pytest.mark.parametrize("kind", ["usageLimitExceeded", "rateLimitExceeded"])
def test_ordinary_usage_or_credit_limit_keeps_the_partial_window_reset(classify_recorded_turn, credits, reason, kind):
    stdout = _rate_snapshot({"primary": _rate_window(25, 6), "credits": credits})
    outcome, record = classify_recorded_turn(kind, "You've hit your usage limit", stdout)

    assert record["limit_kind"] == kind
    assert outcome.cls is OutcomeClass.LIMITED
    assert outcome.closure.clock_source is ClockSource.REPORTED
    assert outcome.closure.until_at == (NOW + timedelta(hours=6)).isoformat().replace("+00:00", "Z")
    assert outcome.closure.reason is reason


@pytest.mark.parametrize("terminal_kind", [None, "organizationSpendLimitExceeded"], ids=["absent", "spend"])
def test_spend_refusal_uses_the_terminal_kind_when_supplied(classify_recorded_turn, terminal_kind):
    kind = "organizationSpendLimitExceeded"
    stdout = _rate_snapshot({"primary": _rate_window(25, 6, 10080)})
    prior_kind = "someFutureKind" if terminal_kind else kind
    outcome, record = classify_recorded_turn(
        terminal_kind, "The turn failed", stdout,
        prior_error={"willRetry": False, "error": {"message": "Earlier error", "codexErrorInfo": prior_kind}},
    )

    assert record["limit_kind"] == kind
    assert outcome.cls is OutcomeClass.LIMITED
    assert outcome.closure.clock_source is ClockSource.GUESSED
    assert outcome.closure.until_at == (NOW + timedelta(hours=1)).isoformat().replace("+00:00", "Z")
    assert outcome.closure.scope == "account"
    assert outcome.closure.reason is ClosureReason.PROVIDER_LIMIT

    settlement = reconcile.settle(record, provider="codex", turn_seq=1,
                                  gather=lambda: pytest.fail("a provider-ended turn settles from its record"))
    assert settlement.state == "failed"
    assert settlement.reason == "limited"
    assert settlement.continue_elsewhere
