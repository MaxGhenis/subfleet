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

ADVICE = ("only --allow-same-family, given from outside a Subfleet job, allows claude models too; "
          "cancel a review that is already waiting before submitting it again")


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


@pytest.mark.parametrize("state,family,tier,consent", itertools.product(
    ["open", "full", "held"], ["claude", "codex"], ["trivial", "easy", "standard", "hard"], [False, True]))
def test_a_review_is_demand_only_if_the_plain_chain_would_be(full, state, family, tier, consent):
    """The same review with no known caller walks the plain chain, as every review did before the rule."""
    service, _ = full
    claude(service, state)
    job = review(service, tier=tier, caller_family=family, allow_same_family=consent)
    service._admit()
    if lanes_of(service, job):
        assert state == "open" and (family == "codex" or consent) and not verdicts(service)
        return
    ruled = service._reset_demand()
    service.store.update_job(job, caller_family=None)
    plain = service._reset_demand()
    if family == "claude" or consent:
        assert ruled == plain
    else:                                       # only a Claude lane may take it, so a Codex credit is no help
        assert ruled[0]["verdict"] == "no-codex-demand" and ruled[0]["limited_lanes"] == []


@pytest.mark.parametrize("changes", [{}, {"pinned_lane": "codex-2"}])
def test_consent_does_not_bring_a_credit_to_a_chain_without_codex(full, changes):
    """The rule puts the family's default reviewer first even where the policy's own chain names only Claude."""
    service, http = full
    service.policy["chains"]["review"] = ["opus"] * len(service.policy["tiers"])
    claude(service, "held")
    job = review(service, allow_same_family=True, **changes)
    service._admit()
    result = service.timers.reset_credits_cycle()
    assert http.consumed() == [] and result.get("status") != "confirmed"
    assert verdicts(service).get(job) != "codex-demand"


def test_both_answers_come_from_one_view(full, monkeypatch):
    """Two views could each see another lane shut, and agree on demand that neither shows."""
    service, _ = full
    claude(service, "full")
    job = review(service)
    service._admit()
    read, seen = service._capacity_rows, []
    monkeypatch.setattr(service, "_capacity_rows", lambda *args, **kwargs: seen.append(1) or read(*args, **kwargs))
    assert verdicts(service) == {job: "codex-demand"} and len(seen) == 1


def test_a_pinned_review_is_not_told_about_consent(full):
    """The flag would add no model to it."""
    service, _ = full
    job = review(service, pinned_model="astra")
    service._admit()
    said = service.dispatch("why", {"job_id": job})["text"]
    assert "missing codex capacity" in said and "--allow-same-family" not in said


def test_the_advice_holds_for_a_child_job_and_for_a_preview(full):
    """A preview has no job to cancel, and a child job can't give consent itself, so the one sentence says neither."""
    service, _ = full
    claude(service, "held")
    child = review(service, parent_job_id=submit(service, "parent-1"))
    service._admit()
    assert ADVICE in service.dispatch("why", {"job_id": child})["text"]
    assert ADVICE in service.dispatch("why", {"task": "review", "tier": "hard", "caller_family": "claude"})["text"]
