"""C-23.16, C-6.23: the other-family rule for reviews never adds a reason to spend a reset credit.

A Claude session's review goes only to Codex. With every Codex lane used up and a Claude lane open, no lane of its route
would take it, so it read as demand that only a credit could meet, where the whole review chain would have found the
Claude lane. The rule that keeps the review from that lane must not spend a credit instead: the review waits.

The daemon, the reset timer and the Codex adapter are real. The Codex endpoints are `FakeWham`.
"""

from __future__ import annotations

import itertools

import pytest

from subfleet.contracts import ClockSource, Closure, ClosureReason, Reading, ReadingLabel
from subfleet.daemon import after, utcnow
from tests.fake.test_reset_credit_incident import (  # noqa: F401
    fleet, lanes_of, limit, open_lane, patched, state_of, submit)
from tests.fake.test_routing_end_to_end import claude_lane
from tests.fake.test_writable_fanout import make_repo

ADVICE = "submit it again with --allow-same-family to allow claude models too"


def claude(service, state: str) -> None:
    """One Claude lane: open, at its limit, or held by an operator."""
    service.store.put_lane(claude_lane("claude-1"))
    used = 1. if state == "full" else .2
    service.store.add_reading(Reading("claude-1", "account", "seven_day", used, after(3 * 86400), ReadingLabel.PROVIDER,
                                      "fixture", utcnow()))
    if state != "open":
        reason = ClosureReason.PROVIDER_LIMIT if state == "full" else ClosureReason.OPERATOR_HOLD
        service.store.put_closure(Closure("claude-1", "account", after(3 * 86400), reason, ClockSource.REPORTED, "fixture"))


def review(service, name="review-1", **changes):
    return submit(service, name, **{"task": "review", "tier": "hard", "pinned_model": None, "caller_family": "claude",
                                    **changes})


@pytest.fixture
def full(fleet, monkeypatch):  # noqa: F811
    """Six Codex lanes at their limits, a credit banked on each, and no launch beyond the reservation."""
    service, http = fleet
    monkeypatch.setattr(service, "_launch", lambda *args: None)
    for number in range(1, 7):
        limit(service, number)
    return service, http


def verdicts(service) -> dict[str, str]:
    return {row["job_id"]: row["verdict"] for row in service._reset_demand()}


@pytest.mark.parametrize("writable", [False, True])
def test_a_claude_review_waits_and_spends_nothing_while_a_claude_lane_is_open(full, writable):
    service, http = full
    claude(service, "open")
    job = review(service, **({"sandbox": "workspace-write", "workdir": str(make_repo(service.root / "repo"))}
                             if writable else {}))
    for _ in range(3):
        service._admit()
        service.timers.reset_credits_cycle()
    assert http.consumed() == [] and not service.store.query("SELECT * FROM actions")
    assert verdicts(service) == {job: "placeable"}
    assert state_of(service, job) == ("waiting", "capacity") and lanes_of(service, job) == []
    said = service.dispatch("why", {"job_id": job})["text"]
    assert "waiting for other-family reviewer: missing codex capacity" in said and ADVICE in said


@pytest.mark.parametrize("state", ["full", "held"])
def test_a_credit_is_still_spent_when_no_claude_lane_could_take_it_either(full, state):
    service, http = full
    claude(service, state)
    job = review(service)
    service._admit()
    assert verdicts(service) == {job: "codex-demand"}
    result = service.timers.reset_credits_cycle()
    assert (result["status"], result["job_id"], http.consumed()) == ("confirmed", job, ["fake-6"])


def test_the_waiting_review_starts_by_itself_when_a_codex_lane_opens(full):
    service, http = full
    claude(service, "open")
    job = review(service)
    service._admit()
    assert state_of(service, job) == ("waiting", "capacity")
    open_lane(service, 3, measured=True)
    service._admit()                        # the next pass; nothing touched the job
    assert lanes_of(service, job) == ["codex-3"] and http.consumed() == []


def test_consent_sends_the_review_to_the_open_claude_lane(full):
    service, http = full
    claude(service, "open")
    job = review(service, allow_same_family=True)
    service._admit()
    assert lanes_of(service, job) == ["claude-1"] and http.consumed() == []


@pytest.mark.parametrize("state,family,tier", itertools.product(
    ["open", "full", "held"], ["claude", "codex"], ["trivial", "standard", "hard"]))
def test_a_review_is_demand_only_if_the_whole_chain_would_be(full, state, family, tier):
    """The same review with no known caller walks the whole chain, as every review did before the rule."""
    service, _ = full
    claude(service, state)
    job = review(service, tier=tier, caller_family=family)
    service._admit()
    if (state, family) == ("open", "codex"):
        assert lanes_of(service, job) == ["claude-1"] and not verdicts(service)
        return
    ruled = verdicts(service)[job]
    service.store.update_job(job, caller_family=None)
    whole = verdicts(service)[job]
    assert ruled != "codex-demand" or whole == "codex-demand", (ruled, whole)
    if family == "claude":
        assert ruled == whole


def test_a_pinned_review_is_not_told_to_drop_the_rule(full):
    service, _ = full
    job = review(service, pinned_model="astra")
    service._admit()
    said = service.dispatch("why", {"job_id": job})["text"]
    assert "missing codex capacity" in said and "--allow-same-family" not in said
