"""C-4.1, C-6.9–C-6.12: the admission properties' counterexamples, each reduced to one scenario.

`test_admission_stateful.py` searches for violations of four properties of the
admission pass (P1 totality, P2 non-interference, P3 bounded progress, P4 recheck
cost). Regression tests pin the scenarios the search and its reviewers found.

C-6.9's hold-back and slot-keeping exist only in a pool with a count cap (C-6.4's
default is none), so the scenarios about them set one.

Found with the stateful search and the adversarial review of 2026-09-24
(`~/reviews/formal-verification-2026-09-24/verify-s7-subfleet.md`, M1).
"""

import errno
import json
from pathlib import Path
import tempfile

import pytest
from hypothesis import HealthCheck, example, given, settings, strategies as st

from subfleet import scheduler
from subfleet.contracts import (ClockSource, Closure, ClosureReason, Credential, Lane, LaneOwner,
                                Outcome, OutcomeClass, Reading, ReadingLabel)
from subfleet.daemon import Unroutable, after, utcnow
from subfleet.procs import Containment
from subfleet import protocol
from tests.fake.test_routing_end_to_end import routing_state  # noqa: F401  (fixture)

REASON = "Operator authorizes this job on this lane; the reserve is unmeasured and quota unverified."


def lane(lane_id, provider="claude"):
    return Lane(lane_id, provider, f"{provider}:{lane_id}@example.invalid",
                Credential(provider, f"/fake/{lane_id}", "home"), f"/fake/{lane_id}", LaneOwner.V2, False)


def measured(service, lane_id, utilization=.2):
    service.store.add_reading(Reading(lane_id, "account", "seven_day", utilization, after(86400),
                                      ReadingLabel.PROVIDER, "fixture", utcnow()))


def closed(service, lane_id, scope="account", seconds=6 * 3600):
    service.store.add_closure(Closure(lane_id, scope, after(seconds), ClosureReason.PROVIDER_LIMIT,
                                      ClockSource.REPORTED, "fixture"))


def submit(service, harness, **changes):
    return service.dispatch("submit", harness.submit_args(**changes))["job_id"]


def waiting(service, job_id, seconds=30):
    service.store.update_job(job_id, state="waiting", wait_reason="capacity", next_check_at=after(seconds))


def due(service, job_id):
    service.store.update_job(job_id, next_check_at=utcnow())


def placed_on(service, job_id):
    attempts = [row for row in service.store.list_attempts(job_id) if row["state"] == "reserved"]
    return attempts[-1]["lane_id"] if attempts else None


def end(service, job_id):
    """The job's attempt ends and it leaves the queue (only its leases and rows matter here)."""
    attempt = service.store.list_attempts(job_id)[-1]["attempt_id"]
    with service.store.transaction("fixture.attempt_ended") as tx:
        tx.execute("UPDATE attempts SET state='failed' WHERE attempt_id=?", (attempt,))
        tx.execute("UPDATE jobs SET state='failed' WHERE job_id=?", (job_id,))
        tx.execute("DELETE FROM leases WHERE holder IN (?,?)", (attempt, job_id))


def rows(service, job_id):
    return [row for row in service.store.list_decisions(job_id) if row["attempt_id"] is None]


@pytest.fixture
def fleet(routing_state):  # noqa: F811
    """codex-1 and claude-a, both measured, in a pool with a count cap far above what runs here."""
    service, harness = routing_state
    service.policy["caps"]["max_active_attempts"] = 10
    service.store.put_lane(lane("claude-a"))
    for lane_id in ("codex-1", "claude-a"):
        measured(service, lane_id)
    return service, harness


# --- fixed here -------------------------------------------------------------------------------

@pytest.mark.parametrize("case", ["pinned-task-waits", "pinned-task-arrives", "same-model"])
def test_c6_9_a_lane_pinned_task_competes_only_on_the_model_it_walks(fleet, case):
    """C-6.9, C-11.2 (P2): "a task job's [models] are its chain from its tier upward, exactly the chain
    routing walks", and a lane-pinned job "evaluates one model ... the first model of its task's chain
    from its tier". `demand_models` gave a review job pinned to claude-a its whole chain, {opus, astra},
    so it held back, and was held back by, Astra work it can never share a model with."""
    service, harness = fleet
    pinned = dict(pinned_model=None, task="review", tier="standard", pinned_lane="claude-a")   # walks opus
    other = dict(pinned_model="opus" if case == "same-model" else "astra")
    older = submit(service, harness, **(other if case == "pinned-task-arrives" else pinned))
    newer = submit(service, harness, **(pinned if case == "pinned-task-arrives" else other))
    lane_pinned = newer if case == "pinned-task-arrives" else older
    assert scheduler.demand_models(service.policy, service.store.get_job(lane_pinned)) == frozenset({"opus"})
    waiting(service, older)
    service._admit()
    if case == "same-model":
        # An Opus job still competes with it: the pin narrows the models, not the rule.
        assert service._holds[newer] == {"reason": "behind-older-job", "behind": older, "tier": "standard"}
    else:
        assert placed_on(service, newer) == ("claude-a" if case == "pinned-task-arrives" else "codex-1")


def test_c6_10_a_repeated_verdict_is_not_recorded_again_as_the_fleet_fills_and_empties(fleet):
    """C-6.10 (P4): "a recheck that reaches the verdict it reached last time adds no decision row", and
    the verdict is `scheduler.verdict_signature`. The wait was keyed on the signature plus whether the
    fleet was at its limit, so a job no lane admits got a new row, and its clock went back to 1 s, each
    time other work filled or emptied the fleet: 48 to 480 rows an hour per waiting job."""
    service, harness = fleet
    service.store.update_lane("claude-a", enabled=0)        # no Claude lane: an Opus job has no candidate
    service.policy["caps"]["max_active_attempts"] = 2
    stuck = submit(service, harness, pinned_model="opus")
    fillers = [submit(service, harness, pinned_model="terra", tier="hard") for _ in range(2)]
    service._admit()                                        # stuck looks at an empty fleet; the fillers start
    assert all(placed_on(service, job) for job in fillers)
    for _ in range(3):
        due(service, stuck)
        service._admit()                                    # at the fleet's limit
        end(service, fillers.pop())
        fillers.append(submit(service, harness, pinned_model="terra", tier="hard"))
        due(service, stuck)
        service._admit()                                    # below it (the new filler starts after the look)
    assert len(rows(service, stuck)) == 1
    assert service._capacity_waits[stuck]["rechecks"] == 6


def provider_capped(routing_state, limit):  # noqa: F811
    """codex-1 to codex-3, measured, under a Codex count (C-6.4a) and no fleet cap."""
    service, harness = routing_state
    service.policy["caps"]["max_active_attempts"] = None
    service.policy["providers"]["codex"]["max_active_attempts"] = limit
    for lane_id in ("codex-2", "codex-3"):
        service.store.put_lane(lane(lane_id, "codex"))
    for lane_id in ("codex-1", "codex-2", "codex-3"):
        measured(service, lane_id)
    return service, harness


def recording_verdicts(service, job_id):
    verdicts, pick = [], service._pick

    def recording(row, **kwargs):
        decision = pick(row, **kwargs)
        if row["job_id"] == job_id:
            verdicts.append(scheduler.verdict_signature(decision))
        return decision
    service._pick = recording
    return verdicts


def test_c6_10_a_provider_count_filling_and_emptying_records_the_verdict_once(routing_state):  # noqa: F811
    """C-6.10 with C-6.4a (P4): the verdict is `scheduler.verdict_signature` alone with provider caps
    on too. #194 keyed the wait on the verdict and whether the pool or the job's provider was at its
    limit, so a job its pinned lane's closure holds recorded its unchanged verdict again, and went back
    to a 1 s clock, each time other work filled or emptied the provider's count (chain merge of
    2026-10-13, `docs/reports/2026-10-13-chain-199.md`)."""
    service, harness = provider_capped(routing_state, 2)
    closed(service, "codex-1")
    stuck = submit(service, harness, pinned_model="terra", pinned_lane="codex-1")
    verdicts = recording_verdicts(service, stuck)
    fillers = [submit(service, harness, pinned_model="terra", tier="hard") for _ in range(2)]
    service._admit()                                        # stuck looks at no Codex work; the fillers start
    assert all(placed_on(service, job) for job in fillers)
    counts = []
    for _ in range(3):
        counts.append(scheduler.provider_live(service._capacity_view())["codex"])
        due(service, stuck)
        service._admit()                                    # at the provider's count
        end(service, fillers.pop())
        fillers.append(submit(service, harness, pinned_model="terra", tier="hard"))
        counts.append(scheduler.provider_live(service._capacity_view())["codex"])
        due(service, stuck)
        service._admit()                                    # below it (the new filler starts after the look)
    assert counts == [2, 1] * 3
    assert service._holds[stuck]["reason"].startswith("closed:")
    assert len(verdicts) == 7 and len(set(verdicts)) == 1
    assert len(rows(service, stuck)) == 1
    assert service._capacity_waits[stuck]["rechecks"] == 6


def test_c6_10_a_new_provider_peer_ahead_refreshes_the_hold_and_adds_no_row(routing_state):  # noqa: F811
    """C-6.10 with C-6.4a and C-6.11: which older job of its provider a job waits behind is in its hold,
    and every look replaces the hold, so `why` names the peer it waits behind now. It is not in the
    verdict: #194's `:behind:<job>` suffix recorded the verdict again when the peer ahead changed."""
    service, harness = provider_capped(routing_state, 2)
    closed(service, "codex-1")
    closed(service, "codex-3")
    first = submit(service, harness, pinned_model="terra", pinned_lane="codex-1")
    second = submit(service, harness, pinned_model="terra", pinned_lane="codex-3")
    job = submit(service, harness, pinned_model="terra")    # codex-2 would take it
    verdicts = recording_verdicts(service, job)
    service._admit()
    hold = {"reason": "behind-older-job", "behind": first, "tier": "standard", "provider": "codex",
            "live": 0, "max_active_attempts": 2, "key": "providers.codex.max_active_attempts"}
    assert {key: service._holds[job].get(key) for key in hold} == hold
    service.dispatch("kill", {"job_id": first})
    for job_id in (second, job):
        due(service, job_id)
    service._admit()
    assert {key: service._holds[job].get(key) for key in hold} == {**hold, "behind": second}
    assert service._capacity_waits[job]["hold"]["behind"] == second
    why = service.dispatch("why", {"job_id": job})
    assert why["job"]["hold"]["behind"] == second and f"held behind {second}" in why["text"]
    assert len(verdicts) == 2 and len(set(verdicts)) == 1
    assert len(rows(service, job)) == 1
    assert service._capacity_waits[job]["rechecks"] == 1


def test_c4_1_a_probe_that_quarantines_leaves_its_job_uncertain_and_holding_nobody(routing_state):  # noqa: F811
    """C-4.1 "Only `capacity` holds back the jobs behind it in its tier"; C-6.11 "A wait that is a
    person's or a retry's to end (`approval`, `uncertain`, `workspace`) is reported as that". On the
    pass whose probe could not be contained, the job, already `uncertain`, was still registered as a
    waiter and reported `probe-pending`, so a later job that could run elsewhere waited a pass."""
    service, harness = routing_state
    service.store.put_lane(lane("codex-2", "codex"))
    measured(service, "codex-2")                            # codex-1 is unmeasured: hard work there probes
    service.term_grace_s = 0
    service._probe_census = lambda record: Containment(unverifiable=True)

    def quarantined(job, lane_row, model, holder):          # what `_execute_probe` returns when it cannot contain
        assert not service._contain_probe(service._probe_record(holder))
        return Outcome(OutcomeClass.UNKNOWN, "probe containment is quarantined", evidence={"probe_quarantined": True})
    service._execute_probe = quarantined
    probing = submit(service, harness, pinned_model=None, task="review", tier="hard", exclusions=["codex-2"])
    later = submit(service, harness, pinned_model="astra", tier="hard")
    service._admit()
    assert service.store.get_job(probing)["wait_reason"] == "uncertain"
    assert service._holds[probing] == {"reason": "uncertain"}
    assert placed_on(service, later) == "codex-2"
    assert service._admission["reasons"].get("probe-pending") is None


@pytest.mark.parametrize("exclusions", [[1], [None], [True], "codex-1"])
def test_c6_12_submit_refuses_exclusions_that_are_not_lane_names(routing_state, exclusions):  # noqa: F811
    """C-6.12: admission merges a job's exclusions with lane ids. Submit sorted them only after its
    validation, so a one-element list of anything was stored and a longer mixed one raised there."""
    service, harness = routing_state
    with pytest.raises(protocol.ProtocolError) as refused:
        service.dispatch("submit", harness.submit_args(exclusions=exclusions))
    assert refused.value.code == 2 and service.store.list_jobs() == []


def test_c6_12_a_stored_exclusion_that_is_not_a_lane_name_is_its_jobs_problem(routing_state):  # noqa: F811
    """C-6.12 (P1): "A job whose route cannot be evaluated is that job's problem and never the pass's."
    A row holding `[1]` (an older submit stored one) raised TypeError from the retry-exclusion merge
    inside the reserving transaction, which isolated only route evaluation, so every pass ended there.
    It now waits on `route` like any other error that is not the job's own, backing off 5 s, 10 s, 20 s:
    the merge is checked where the route is prepared, so a failure is never counted from a reset."""
    service, harness = routing_state
    service.store.put_lane(lane("codex-2", "codex"))
    for lane_id in ("codex-1", "codex-2"):
        measured(service, lane_id)
    stuck = submit(service, harness, pinned_model="astra")
    service.store.update_job(stuck, exclusions="[1]")
    service.store.add_attempt(attempt_id=f"{stuck}/a1", job_id=stuck, seq=1, lane_id="codex-1",
                              model_requested=service.policy["models"]["astra"]["id"], state="failed",
                              outcome_class="limited")        # its retry excludes codex-1
    later = submit(service, harness, pinned_model="terra", tier="hard")
    deferrals = []
    for _ in range(3):
        service._admit()                                    # raised TypeError before the fix
        hold = service._holds[stuck]
        assert hold["reason"] == "route" and hold["error_type"] == "TypeError"
        deferrals.append(hold["deferrals"])
        due(service, stuck)
    assert deferrals == [1, 2, 3]
    assert placed_on(service, later)
    with pytest.raises(Unroutable):
        service._merged_exclusions(service.store.get_job(stuck), ("codex-1",))


# C-6.9, C-6.12: a job held behind an older one while its capacity clock runs (strict xfails until
# 2026-10-12). Each scenario: an older job waits on its clock and holds a middle one (they share Astra);
# a younger job competes with the middle one and not with the older one.

def transient_on(service, job_id, lane_id="claude-a", model="opus"):
    """The job's last attempt ended `transient` on that pair: its retry is pinned there (C-4.5)."""
    service.store.add_attempt(attempt_id=f"{job_id}/a1", job_id=job_id, seq=1, lane_id=lane_id,
                              model_requested=service.policy["models"][model]["id"], state="failed",
                              outcome_class="transient")


def test_c6_9_a_waiting_job_held_behind_an_older_one_still_holds_its_own_competitors(fleet):
    """C-6.9 (P2): "A job that cannot be placed on this pass (it is `waiting` on `capacity` with a
    `next_check_at` still ahead, ...) holds back the later jobs of its tier that compete with it". X's
    own looks find no lane and set its clock; then a cap is set, a Claude lane opens, and X, its clock
    still ahead, is held behind W (they share Astra). Y competes with X (Opus) but not with W. Without W,
    Y is held behind X; with W, Y is placed past X, because `_admit_pass` checks `behind` before it
    registers a clocked capacity wait as a waiter."""
    service, harness = fleet
    service.policy["caps"]["max_active_attempts"] = None    # no job holds another back while X looks
    closed(service, "codex-1")
    closed(service, "claude-a")
    older = submit(service, harness, pinned_model="astra")
    middle = submit(service, harness, pinned_model=None, task="review", tier="standard")   # opus, astra
    service._admit()
    for _ in range(3):                                      # X's verdict repeats, so its clock backs off (C-6.10)
        due(service, middle)
        service._admit()
    looked = service.store.get_job(middle)
    assert (looked["state"], looked["wait_reason"]) == ("waiting", "capacity") and len(rows(service, middle)) == 1
    assert service._holds[middle]["reason"] == "closed:account" and looked["next_check_at"] > after(5)
    service.policy["caps"]["max_active_attempts"] = 10     # the operator sets a cap
    with service.store.transaction("fixture.claude_a_opens") as tx:
        tx.execute("UPDATE closures SET released_at=? WHERE lane_id='claude-a'", (utcnow(),))
    younger = submit(service, harness, pinned_model="opus")
    service._admit()
    assert service.store.get_job(middle)["next_check_at"] == looked["next_check_at"]   # X was not looked at
    assert service._holds[middle] == {"reason": "behind-older-job", "behind": older, "tier": "standard"}
    assert service._holds.get(younger) == {"reason": "behind-older-job", "behind": middle, "tier": "standard"}


def test_c6_9_a_job_held_behind_an_older_one_holds_nobody_once_its_clock_is_due(fleet):
    """C-6.9, the bound on the hold above: a job held behind an older one gets no look, so nothing starts
    it a new clock, and once its clock is due it holds nobody. The younger job is placed on the first
    pass after that, beside the middle job, which is still held: a hold through a job held behind
    another lasts no longer than the clock its own last look set."""
    service, harness = fleet
    closed(service, "codex-1")
    older = submit(service, harness, pinned_model="astra")
    waiting(service, older, 600)
    middle = submit(service, harness, pinned_model=None, task="review", tier="standard")   # opus, astra
    waiting(service, middle, 20)
    younger = submit(service, harness, pinned_model="opus")
    service._admit()
    assert service._holds[younger]["behind"] == middle
    due(service, middle)
    for _ in range(2):
        service._admit()
        assert service._holds[middle] == {"reason": "behind-older-job", "behind": older, "tier": "standard"}
        assert service.store.get_job(middle)["next_check_at"] <= utcnow()   # never looked at: no new clock
    assert placed_on(service, younger) == "claude-a"


def test_c6_9_a_lease_waiter_held_behind_an_older_one_holds_nobody(fleet):
    """C-6.9: "A job waiting for a lease holds back none, capped or not ... on this pass or on its clock
    since". The middle job's look found its output path held by another job; on its clock, held behind
    the older one, it still waits for that lease and for no slot, so the younger job is placed."""
    service, harness = fleet
    closed(service, "codex-1")
    older = submit(service, harness, pinned_model="astra")
    service.store.update_job(older, state="waiting", wait_reason="approval")     # holds nobody yet
    out = str(harness.root / "report.md")
    middle = submit(service, harness, pinned_model=None, task="review", tier="standard", out_path=out)
    assert service.store.acquire_lease(f"out:{out}", "another-job")
    service._admit()
    assert service._holds[middle]["reason"] == "lease-held"
    waiting(service, older, 600)
    service.store.update_job(middle, next_check_at=after(60))                    # its lease clock runs
    younger = submit(service, harness, pinned_model="opus")
    service._admit()
    assert service._holds[middle] == {"reason": "behind-older-job", "behind": older, "tier": "standard"}
    assert placed_on(service, younger) == "claude-a"


def test_c6_9_a_job_no_lane_can_admit_held_behind_an_older_one_holds_nobody_and_says_so(fleet):
    """C-11.8: "A job no lane can admit ... holds back none", asked "as it is put among the waiters";
    C-6.11: its hold carries `for_good`, and `why` says it holds no other job back. The middle job
    excludes every lane it could use."""
    service, harness = fleet
    closed(service, "codex-1")
    older = submit(service, harness, pinned_model="astra")
    waiting(service, older, 600)
    middle = submit(service, harness, pinned_model=None, task="review", tier="standard",
                    exclusions=["claude-a", "codex-1"])
    waiting(service, middle, 20)
    younger = submit(service, harness, pinned_model="opus")
    service._admit()
    assert service._holds[middle] == {"reason": "behind-older-job", "behind": older, "tier": "standard",
                                      "for_good": ["excluded"]}
    assert placed_on(service, younger) == "claude-a"
    assert "it holds no other job back (C-11.8)" in service.dispatch("why", {"job_id": middle})["text"]


def test_c6_9_a_pinned_retry_held_behind_an_older_one_holds_back_with_its_pair(fleet):
    """C-6.12: "While it is pinned, its C-6.9 demand is that one model on that one lane". The retry, on
    the 60 s clock its transient attempt left, is held behind an older Opus job, and registers with its
    pair's demand, Opus on claude-a: the Astra job its own chain would also compete with is placed. A
    hold through it cannot be seen here: a demand of one model on one lane competes only with jobs that
    also compete with the older job it is held behind, which is older still and is named instead (so
    the Opus job below waits behind the older job)."""
    service, harness = fleet
    older = submit(service, harness, pinned_model="opus")
    waiting(service, older, 600)
    closed(service, "claude-a", scope=service.policy["models"]["opus"]["id"], seconds=600)   # older waits
    retry = submit(service, harness, pinned_model=None, task="review", tier="standard")     # opus, astra
    transient_on(service, retry)
    waiting(service, retry, 60)
    astra = submit(service, harness, pinned_model="astra")
    opus = submit(service, harness, pinned_model="opus", pinned_lane="claude-a")
    service._admit()
    assert service._holds[retry] == {"reason": "behind-older-job", "behind": older, "tier": "standard"}
    assert placed_on(service, astra) == "codex-1"
    assert service._holds[opus] == {"reason": "behind-older-job", "behind": older, "tier": "standard"}


def reenrolled_retry(service, harness):
    """A review retry whose first attempt was `limited` on codex-1, since re-enrolled as codex-2 (C-4.5:
    the successor is excluded by `_retry_pin` alone, `extra_exclusions`), whose second was `transient`
    on claude-a, now closed for ten days (a standing refusal, C-11.8), and which excludes claude-b
    itself: no lane can admit it, though its stored exclusions name neither codex-2 nor claude-a's
    closure (review of #201 r1, finding 1)."""
    from dataclasses import replace
    service.store.put_lane(lane("claude-b"))
    measured(service, "claude-b")
    retry = submit(service, harness, pinned_model=None, task="review", tier="standard", exclusions=["claude-b"])
    transient_on(service, retry, "codex-1", "astra")
    with service.store.transaction("fixture.limited") as tx:
        tx.execute("UPDATE attempts SET outcome_class='limited' WHERE job_id=?", (retry,))
    service.store.update_job(retry, exclusions=service._merged_exclusions(service.store.get_job(retry), ("codex-1",)))
    service.store.add_attempt(attempt_id=f"{retry}/a2", job_id=retry, seq=2, lane_id="claude-a",
                              model_requested=service.policy["models"]["opus"]["id"], state="failed",
                              outcome_class="transient")
    original = service.store.get_lane("codex-1")
    service.store.update_lane("codex-1", enabled=0)
    service.store.put_lane(replace(original, lane_id="codex-2", enabled=True))
    measured(service, "codex-2")
    closed(service, "codex-2", seconds=600)
    closed(service, "claude-a", seconds=10 * 86400)
    job = service.store.get_job(retry)
    _, extra, pair = service._retry_pin(job)
    assert pair and "codex-2" in extra
    view = service._pin_view(service._desktop_identity())
    assert scheduler.unadmittable(service.policy, view, job) is None                      # as stored
    assert scheduler.unadmittable(service.policy, view, {**job, "exclusions": service._merged_exclusions(job, extra)})
    return retry


def test_c11_8_a_retry_no_lane_can_admit_once_its_attempts_exclusions_count_holds_nobody(fleet):
    """C-11.8: "A job no lane can admit ... holds back none", with the lanes its attempts excluded counted
    as its route counts them (C-4.5). Held behind an older Astra job, on the pass whose look lets its pin
    go and on one while its clock runs, the retry holds back neither younger Opus job pinned to claude-b."""
    service, harness = fleet
    older = submit(service, harness, pinned_model="astra", pinned_lane="codex-1")
    waiting(service, older, 600)
    retry = reenrolled_retry(service, harness)
    first = submit(service, harness, pinned_model="opus", pinned_lane="claude-b")
    service._admit()                                        # its look lets the pin go: behind the older job
    assert service._holds[retry]["behind"] == older and service._holds[retry]["for_good"]
    assert placed_on(service, first) == "claude-b"
    service.store.update_job(retry, next_check_at=after(60))
    second = submit(service, harness, pinned_model="opus", pinned_lane="claude-b")
    service._admit()                                        # on its clock, held at the top
    assert service._holds[retry]["behind"] == older and service._holds[retry]["for_good"]
    assert placed_on(service, second) == "claude-b"


def test_c11_8_a_retry_no_lane_can_admit_on_its_clock_with_nobody_ahead_holds_nobody(fleet):
    """The same on C-6.10's clocked wait, which asked C-11.8 of the job as stored before review of #201
    r1: the look that let the pin go found the retry behind the older job, so no reserving transaction
    stored its merged exclusions; the older job then leaves, and on the retry's clock nobody is ahead."""
    service, harness = fleet
    older = submit(service, harness, pinned_model="astra", pinned_lane="codex-1")
    waiting(service, older, 600)
    retry = reenrolled_retry(service, harness)
    service._admit()                                        # the let-go look: behind the older job
    assert service._holds[retry]["behind"] == older
    assert "codex-2" not in json.loads(service.store.get_job(retry)["exclusions"])      # never stored
    service.dispatch("kill", {"job_id": older})
    service.store.update_job(retry, next_check_at=after(60))
    younger = submit(service, harness, pinned_model="opus", pinned_lane="claude-b")
    service._admit()                                        # on its clock, nobody ahead
    assert service._holds[retry].get("for_good") and placed_on(service, younger) == "claude-b"


def test_c6_12_a_let_go_retry_whose_exclusions_cannot_be_merged_waits_on_its_route_and_holds_nobody(fleet):
    """C-6.12: "a stored exclusion that is not a name ... waits on `route`", and a route wait holds nobody
    (C-6.9). The retry's stored exclusions hold a 1 (a row older than C-6.1's check), so merging the
    lanes its attempts excluded raises. Its look lets the pin go behind an older Astra job; it is not
    held there as a waiter but settled on its route (review of #201 r2), and the younger Opus jobs run."""
    service, harness = fleet
    older = submit(service, harness, pinned_model="astra", pinned_lane="codex-1")
    waiting(service, older, 600)
    retry = reenrolled_retry(service, harness)
    service.store.update_job(retry, exclusions=json.dumps(["codex-1", "codex-2", "claude-b", 1]))
    first = submit(service, harness, pinned_model="opus", pinned_lane="claude-b")
    service._admit()
    assert service._holds[retry]["reason"] == "route" and service._holds[retry]["error_type"] == "TypeError"
    assert placed_on(service, first) == "claude-b"
    second = submit(service, harness, pinned_model="opus", pinned_lane="claude-b")
    service._admit()                                        # on its route clock: held at the top
    assert service._holds[retry]["reason"] == "route" and placed_on(service, second) == "claude-b"


def test_c6_12_a_job_on_its_clock_whose_exclusions_cannot_be_merged_holds_nobody_behind_an_older_one(fleet):
    """The same for a job held behind an older one on its capacity clock: a `limited` attempt excluded
    claude-b, and its stored exclusions hold a 1, so its route cannot be evaluated; it registers as no
    waiter (review of #201 r2), and the younger Opus job that competes with it alone runs."""
    service, harness = fleet
    service.store.put_lane(lane("claude-b"))
    measured(service, "claude-b")
    closed(service, "codex-1")
    older = submit(service, harness, pinned_model="astra")
    waiting(service, older, 600)
    middle = submit(service, harness, pinned_model=None, task="review", tier="standard")   # opus, astra
    transient_on(service, middle, "claude-b")
    with service.store.transaction("fixture.limited") as tx:
        tx.execute("UPDATE attempts SET outcome_class='limited' WHERE job_id=?", (middle,))
    service.store.update_job(middle, exclusions=json.dumps(["claude-x", 1]))
    waiting(service, middle, 20)
    younger = submit(service, harness, pinned_model="opus", pinned_lane="claude-a")
    service._admit()
    assert service._holds[middle] == {"reason": "behind-older-job", "behind": older, "tier": "standard"}
    assert placed_on(service, younger) == "claude-a"


def test_c6_11_a_lease_waiter_held_behind_an_older_one_that_no_lane_can_admit_says_so(fleet):
    """C-6.11: a job held behind an older one while its clock runs carries `for_good` when every lane
    refuses it for a standing reason, a lease waiter too (review of #201 r1, finding 3). Its look found
    its output path held while claude-a could take it; claude-a is disabled before the next pass."""
    service, harness = fleet
    closed(service, "codex-1")
    older = submit(service, harness, pinned_model="astra")
    service.store.update_job(older, state="waiting", wait_reason="approval")     # holds nobody yet
    out = str(harness.root / "report.md")
    middle = submit(service, harness, pinned_model=None, task="review", tier="standard", out_path=out,
                    exclusions=["codex-1"])
    assert service.store.acquire_lease(f"out:{out}", "another-job")
    service._admit()
    assert service._holds[middle]["reason"] == "lease-held"
    waiting(service, older, 600)
    service.store.update_job(middle, next_check_at=after(60))
    service.store.update_lane("claude-a", enabled=0)
    service._admit()
    hold = service._holds[middle]
    assert hold["reason"] == "behind-older-job" and hold["behind"] == older
    assert set(hold["for_good"]) == {"disabled", "excluded"}


def test_c6_12_a_retry_that_let_its_pin_go_is_not_passed_by_a_younger_competitor(fleet):
    """C-6.12: "once a look has let the pin go, the job's demand is its own on that pass and while its
    clock runs, so it neither passes an older job it competes with nor is passed by a younger one". On
    the pass whose look let the pin go and on one while its clock runs."""
    service, harness = fleet
    service.store.put_lane(lane("claude-b"))
    measured(service, "claude-b")
    closed(service, "codex-1")
    closed(service, "claude-a")                             # the retry's pair cannot run: its pin is let go
    older = submit(service, harness, pinned_model="astra")
    waiting(service, older, 600)
    retry = submit(service, harness, pinned_model=None, task="review", tier="standard")     # opus, astra
    transient_on(service, retry)
    younger = submit(service, harness, pinned_model="opus")
    service._admit()
    assert service._retry_verdicts[retry][1] is False and service._holds[retry]["behind"] == older
    assert service._holds.get(younger) == {"reason": "behind-older-job", "behind": retry, "tier": "standard"}
    service.store.update_job(retry, next_check_at=after(60))
    service._admit()                                        # on its clock: held at the top, own demand
    assert service._holds[retry] == {"reason": "behind-older-job", "behind": older, "tier": "standard"}
    assert service._holds.get(younger) == {"reason": "behind-older-job", "behind": retry, "tier": "standard"}
    assert not placed_on(service, younger)


def test_c6_12_a_retry_that_let_its_pin_go_holds_back_with_its_own_demand_not_its_pair(fleet):
    """C-6.12: once the pin is let go "the job's demand is its own". The retry's pair is Opus on claude-a;
    as submitted it walks Opus and Astra on any lane. A younger Astra job pinned to codex-2 competes with
    it as submitted, not with its pair, nor with the older Astra job pinned to codex-1 that holds it."""
    service, harness = fleet
    for lane_id, provider in (("codex-2", "codex"), ("claude-b", "claude")):
        service.store.put_lane(lane(lane_id, provider))
        measured(service, lane_id)
    closed(service, "codex-1")
    closed(service, "claude-a")
    older = submit(service, harness, pinned_model="astra", pinned_lane="codex-1")
    waiting(service, older, 600)
    retry = submit(service, harness, pinned_model=None, task="review", tier="standard")     # opus, astra
    transient_on(service, retry)
    younger = submit(service, harness, pinned_model="astra", pinned_lane="codex-2")
    for look in ("lets the pin go", "on its clock"):
        service._admit()
        assert service._holds[retry]["behind"] == older, look
        assert service._holds.get(younger) == {"reason": "behind-older-job", "behind": retry, "tier": "standard"}, look
        service.store.update_job(retry, next_check_at=after(60))


def test_c6_12_a_let_go_retry_s_hold_ends_when_the_job_ahead_of_it_leaves(fleet):
    """The bound on the let-go retry's hold. Each due look that lets its pin go again and finds it behind
    the older job sets it a new clock (C-6.12), so it holds the younger job for as long as the older one
    waits and its pair stays refused. Once the older job leaves, the retry's next due look places it, and
    the younger job is placed on that pass too."""
    service, harness = fleet
    service.store.put_lane(lane("claude-b"))
    measured(service, "claude-b")
    closed(service, "codex-1")
    closed(service, "claude-a")
    older = submit(service, harness, pinned_model="astra")
    waiting(service, older, 600)
    retry = submit(service, harness, pinned_model=None, task="review", tier="standard")     # opus, astra
    transient_on(service, retry)
    younger = submit(service, harness, pinned_model="opus")
    for _ in range(3):                                      # each due look lets the pin go again
        service._admit()
        assert service._holds[retry]["behind"] == older and service._holds[younger]["behind"] == retry
        due(service, retry)
    service.dispatch("kill", {"job_id": older})
    service._admit()
    assert placed_on(service, retry) == "claude-b" and placed_on(service, younger) == "claude-b"


# --- fixed after: one verdict, one row, whatever kind of wait came between (C-6.10) ----------------

def test_c6_10_a_wait_of_another_kind_does_not_record_the_same_verdict_again(routing_state):  # noqa: F811
    """C-6.10 (P4): "a recheck that reaches the verdict it reached last time adds no decision row". A
    terra job whose output path another job holds waits `lease-held` while the fleet has room and
    `slot-kept` while it does not: an older job waiting for its own output path keeps the last slot
    (C-6.9, which also says it holds no job back). The job is pinned to codex-1, so every look chooses
    the same lane and reaches the same verdict at every evaluation. Each change of kind restarts the
    count and emits a C-3.8 wait event. The first slot-kept look records the only decision row."""
    service, harness = routing_state
    service.policy["caps"]["max_active_attempts"] = 3
    service.store.put_lane(lane("codex-2", "codex"))
    for lane_id in ("codex-1", "codex-2"):
        measured(service, lane_id)
    kept_out, out = str(harness.root / "kept.md"), str(harness.root / "report.md")
    keeper = submit(service, harness, pinned_model="terra", out_path=kept_out)
    job = submit(service, harness, pinned_model="terra", pinned_lane="codex-1", out_path=out)
    verdicts = recording_verdicts(service, job)
    assert service.store.acquire_lease(f"out:{kept_out}", "another-job")
    assert service.store.acquire_lease(f"out:{out}", "another-job")
    fillers = [submit(service, harness, pinned_model="terra", tier="hard") for _ in range(2)]
    service._admit()                                        # both lease-held; the two fillers start: 2 live
    assert service._holds[job]["reason"] == "lease-held" and rows(service, job) == []
    assert service._capacity_waits[job]["rechecks"] == 0
    for _ in range(3):
        due(service, keeper), due(service, job)
        service._admit()                                    # 2 live: the cap less the slot kept for `keeper`
        assert service._holds[job]["reason"] == "slot-kept" and service._holds[job]["kept_for"] == keeper
        assert service._capacity_waits[job]["rechecks"] == 0
        end(service, fillers.pop())
        fillers.append(submit(service, harness, pinned_model="terra", tier="hard"))
        due(service, keeper), due(service, job)
        service._admit()                                    # 1 live at its look; the new filler starts after
        assert service._holds[job]["reason"] == "lease-held"
        assert service._capacity_waits[job]["rechecks"] == 0
    assert len(verdicts) >= 7 and len(set(verdicts)) == 1  # one verdict at every look, on codex-1
    signatures = {scheduler.verdict_signature(json.loads(row["decision_json"])) for row in rows(service, job)}
    assert signatures == set(verdicts)
    reasons = [json.loads(row["data_json"])["reason"] for row in service.store.list_events(job)
               if row["kind"] == "job.capacity_waiting"]
    assert reasons == ["lease-held", "slot-kept"] * 3 + ["lease-held"]
    assert len(rows(service, job)) == 1


def test_c6_10_neither_a_probes_turn_nor_its_answer_records_a_verdict_again(routing_state, monkeypatch):  # noqa: F811
    """C-6.10, C-6.9, C-11.4: a job that must probe is held for the slot an older lease
    waiter keeps, for its probe's slot, and by an inconclusive probe of the same lane. Each kind
    keeps its own count. The probe's answer adds a row when it reaches a different verdict."""
    service, harness = routing_state
    service.policy["caps"]["max_active_attempts"] = 3
    measured(service, "codex-1")
    kept_out = str(harness.root / "kept.md")
    keeper = submit(service, harness, pinned_model="terra", out_path=kept_out)
    assert service.store.acquire_lease(f"out:{kept_out}", "another-job")
    fillers = [submit(service, harness, pinned_model="terra", tier="hard") for _ in range(2)]
    service._admit()                                        # `keeper` waits on its path; 2 live
    assert [placed_on(service, filler) for filler in fillers] == ["codex-1", "codex-1"]
    probing = submit(service, harness, pinned_model="terra")
    real = scheduler.probe_required
    monkeypatch.setattr(scheduler, "probe_required",
                        lambda decision, job: bool(decision.chosen_lane) if job["job_id"] == probing
                        else real(decision, job))
    answers = []
    service._execute_probe = lambda job, lane_row, model, holder: Outcome(
        answers.pop(0), "fixture", {"rc": 0, "signal": None})

    def look(answer=None, held=None):
        if answer is not None:
            answers.append(answer)
        if held is not None:
            assert service.store.acquire_lease("lane:codex-1:slot:0", held)
        due(service, keeper)
        due(service, probing)
        service._admit()
        if held is not None:
            service.store.release_leases(held)
        return service._holds[probing], service._capacity_waits[probing]

    hold, wait = look(OutcomeClass.OK)
    assert hold["reason"] == "slot-kept" and hold["kept_for"] == keeper
    first = rows(service, probing)
    assert len(first) == 1
    verdict = scheduler.verdict_signature(json.loads(first[0]["decision_json"]))
    hold, wait = look(held="another-job/a1")
    assert (hold["reason"], wait["signature"]) == ("probe-pending", "probe-pending") and "behind" not in hold
    hold, wait = look(OutcomeClass.OK)
    assert hold["reason"] == "slot-kept" and (wait["signature"], wait["rechecks"]) == (verdict, 0)
    hold, wait = look(OutcomeClass.UNKNOWN)
    assert (hold["reason"], wait["signature"]) == ("probe-pending", "probe-wait:" + verdict)
    _, wait = look(OutcomeClass.UNKNOWN)
    assert wait["rechecks"] == 1
    hold, wait = look(OutcomeClass.OK)
    assert hold["reason"] == "slot-kept" and (wait["signature"], wait["rechecks"]) == (verdict, 0)
    assert rows(service, probing) == first

    service.store.put_lane(lane("codex-2", "codex"))
    measured(service, "codex-2")
    closed(service, "codex-1")
    hold, wait = look(OutcomeClass.UNKNOWN)
    assert (hold["reason"], hold["lane"]) == ("probe-pending", "codex-2")
    recorded = rows(service, probing)
    assert len(recorded) == 2
    new_verdict = scheduler.verdict_signature(json.loads(recorded[-1]["decision_json"]))
    assert new_verdict != verdict and wait["signature"] == "probe-wait:" + new_verdict


@pytest.mark.parametrize("detour", ["workspace", "route", "task-hold"])
def test_c6_10_a_verdict_recorded_before_a_detour_is_not_recorded_again_after_it(fleet, detour, monkeypatch):
    """C-6.10, C-6.8, C-6.12, C-11.10: the workspace, route and task-hold detours drop
    the wait record. The first look after the detour reaches the same verdict and adds no row."""
    from tests.task_hold_support import hold, release

    service, harness = fleet
    service.store.update_lane("claude-a", enabled=0)
    stuck = submit(service, harness, pinned_model="opus", task="review")
    service._admit()
    first = rows(service, stuck)
    assert len(first) == 1
    reason = service._holds[stuck]["reason"]
    due(service, stuck)
    with monkeypatch.context() as patch:
        if detour == "workspace":
            def fail_workspace(job):
                raise OSError(errno.EAGAIN, "injected: workspace temporarily unavailable")

            patch.setattr(service, "_workspace", fail_workspace)
        elif detour == "route":
            def fail_route(job, **options):
                raise ValueError("injected: bad reset clock")

            patch.setattr(service, "_pick", fail_route)
        else:
            hold(service, "review", after(600), note="fixture task hold")
            assert stuck in service._capacity_waits
        service._admit()
        wait_reason = "task-held" if detour == "task-hold" else detour
        assert service.store.get_job(stuck)["wait_reason"] == wait_reason
        assert stuck not in service._capacity_waits
    if detour == "task-hold":
        release(service, "review")
    due(service, stuck)
    service._admit()
    assert service.store.get_job(stuck)["wait_reason"] == "capacity" and service._holds[stuck]["reason"] == reason
    assert len(rows(service, stuck)) == 1


def test_c6_10_placing_the_job_starts_its_record_of_verdicts_again(fleet):
    """C-6.10, C-11.5: placement drops the last waiting verdict. The attempt records its own
    decision, and the first look after it records a waiting verdict even if it matches the old one."""
    service, harness = fleet
    # A disabled lane after an attempt would open C-11.8's pin grace. Use a
    # temporary closure with the same deadline on both looks for one verdict.
    closure = Closure("claude-a", "account", after(3600), ClosureReason.PROVIDER_LIMIT,
                      ClockSource.REPORTED, "fixture")
    closure_id = service.store.put_closure(closure)
    stuck = submit(service, harness, pinned_model="opus")
    service._admit()
    before = rows(service, stuck)
    assert len(before) == 1
    assert stuck in service._recorded_verdicts
    with service.store.transaction("fixture.lift_closure") as tx:
        tx.execute("UPDATE closures SET released_at=? WHERE closure_id=?", (utcnow(), closure_id))
    due(service, stuck)
    service._admit()
    assert placed_on(service, stuck) == "claude-a"
    assert stuck not in service._capacity_waits
    assert stuck not in service._recorded_verdicts
    attempt = service.store.list_attempts(stuck)[-1]["attempt_id"]
    assert service.store.list_decisions(stuck)[-1]["attempt_id"] == attempt
    with service.store.transaction("fixture.attempt_ended") as tx:
        tx.execute("UPDATE attempts SET state='failed',outcome_class='unknown' WHERE attempt_id=?", (attempt,))
        tx.execute("UPDATE jobs SET state='queued' WHERE job_id=?", (stuck,))
        tx.execute("DELETE FROM leases WHERE holder IN (?,?)", (attempt, stuck))
    service.store.add_closure(closure)
    service._admit()
    recorded = rows(service, stuck)
    assert len(recorded) == 2
    assert {scheduler.verdict_signature(json.loads(row["decision_json"])) for row in recorded} == {
        scheduler.verdict_signature(json.loads(before[0]["decision_json"]))}


def test_c6_10_a_pass_clears_the_other_kinds_jobs_only_once_they_end(fleet):
    """C-6.10, C-26.9: a turn pass keeps a running detached job's wait memory, which its next
    detached pass can still write on a retry. Either pass drops the memory of a terminal job."""
    service, harness = fleet
    service.store.update_lane("claude-a", enabled=0)
    running, ended = (submit(service, harness, pinned_model="opus") for _ in range(2))
    service._admit()
    assert {running, ended} <= service._capacity_waits.keys()
    service.store.update_job(running, state="running")
    service.store.update_job(ended, state="failed")
    service._admit_pass({}, {"placed": 0}, kind="turn")
    assert running in service._capacity_waits
    assert running in service._recorded_verdicts
    assert ended not in service._capacity_waits
    assert ended not in service._recorded_verdicts
    service._admit_pass({}, {"placed": 0}, kind="detached")
    assert running not in service._capacity_waits
    assert running not in service._recorded_verdicts


BETWEEN_LOOKS = st.lists(st.sampled_from((
    "filler-ends", "filler-starts",
    "lane-closes", "lane-opens",
    "probe-slot-held", "probe-silent",
    "workspace-fails", "route-fails",
)), max_size=2)


# One explicit example and 24 generated ones, each with an initial lease look.
@settings(max_examples=24, deadline=None, database=None, suppress_health_check=[HealthCheck.too_slow])
@example(between=[[], ["route-fails"], [], ["probe-silent"]])
@given(between=st.lists(BETWEEN_LOOKS, min_size=2, max_size=9))
def test_c6_10_rows_follow_the_verdict_whatever_waits_come_between(tmp_path_factory, between):
    """C-6.10, C-11.5: a job with a held output path alternates between capacity, its lease,
    its probe's turn or answer (C-11.4), and workspace or route detours (C-6.8, C-6.12).
    A slot kept by an older lease waiter (C-6.9) or a probe that says nothing can offer one
    verdict. Each such look records a row exactly when the offered verdict changes."""
    from subfleet import daemon as daemon_module
    from subfleet.adapters import registry
    from subfleet.daemon import Daemon
    from tests.claude_code import claude_code_active
    from tests.fake.conftest import Harness
    from tests.fake_adapter import FakeAdapter

    with tempfile.TemporaryDirectory(prefix="c610-", dir=tmp_path_factory.getbasetemp()) as directory:
        base = Path(directory)
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(daemon_module.procs, "boot_id", lambda: "fixture-boot")
            patch.setattr(daemon_module.procs, "proc_start", lambda pid: "fixture-start")
            patch.setattr(daemon_module.capacity, "read_desktop_account", lambda: None)
            patch.setattr(registry, "_factories", {"codex": FakeAdapter, "claude": FakeAdapter})
            claude_code_active(patch, base / "claude")
            root = base / "state"
            root.mkdir()
            harness = Harness(root)
            service = Daemon(root)
            try:
                alternate(service, harness, patch, between)
            finally:
                service.close()


def alternate(service, harness, patch, between):
    service.policy["caps"].update(max_active_attempts=3, workspace_retry_max=100)
    service.store.put_lane(lane("codex-2", "codex"))
    for lane_id in ("codex-1", "codex-2"):
        measured(service, lane_id)
    kept_out, out = str(harness.root / "kept.md"), str(harness.root / "report.md")
    keeper = submit(service, harness, pinned_model="terra", out_path=kept_out)
    job = submit(service, harness, pinned_model="terra", out_path=out)
    for path in (kept_out, out):
        assert service.store.acquire_lease(f"out:{path}", "another-job")
    fillers = [submit(service, harness, pinned_model="terra", tier="hard") for _ in range(2)]
    real_probe_required = scheduler.probe_required
    patch.setattr(scheduler, "probe_required",
                  lambda decision, row: bool(decision.chosen_lane) if row["job_id"] == job
                  else real_probe_required(decision, row))
    answers = []
    service._execute_probe = lambda job_row, lane_row, model, holder: Outcome(
        answers.pop(0) if answers else OutcomeClass.OK, "fixture", {"rc": 0, "signal": None})
    offered, unanswered, looks = [], [], set()
    real_record, real_candidate = service._record_verdict, service._probe_candidate
    real_workspace, real_pick = service._workspace, service._pick

    def record(job_id, decision):
        if job_id == job:
            offered.append(decision)
        return real_record(job_id, decision)

    def candidate(row, decision, holder):
        outcome = real_candidate(row, decision, holder)
        bound_ok = outcome.cls == OutcomeClass.OK and service._identity_binds(outcome)
        if row["job_id"] == job and not bound_ok and outcome.cls not in (OutcomeClass.LIMITED, OutcomeClass.AUTH_DEAD):
            unanswered.append(decision)
        return outcome

    def seen(row):
        looks.add(row["job_id"])
        return real_workspace(row)

    service._record_verdict, service._probe_candidate = record, candidate
    service._workspace = seen
    service._admit()                                        # `keeper` and `job` wait on their paths; 2 live
    assert job in looks and service._holds[job]["reason"] == "lease-held"
    assert not offered and not rows(service, job)
    for changes in between:
        workspace, pick = seen, real_pick
        for change in changes:
            live = [filler for filler in fillers if placed_on(service, filler)]
            if change == "filler-ends" and live:
                end(service, live[0])
                fillers.remove(live[0])
            elif change == "filler-starts":
                fillers.append(submit(service, harness, pinned_model="terra", tier="hard"))
            elif change == "lane-closes":
                closed(service, "codex-2")
            elif change == "lane-opens":
                with service.store.transaction("fixture.lifted") as tx:
                    tx.execute("UPDATE closures SET released_at=? WHERE lane_id='codex-2' AND released_at IS NULL",
                               (utcnow(),))
            elif change == "probe-slot-held":
                for lane_id in ("codex-1", "codex-2"):
                    assert service.store.acquire_lease(f"lane:{lane_id}:slot:0", "another-job/a1")
            elif change == "probe-silent":
                answers.append(OutcomeClass.UNKNOWN)
            elif change == "workspace-fails":
                def workspace(row):
                    if row["job_id"] == job:
                        looks.add(job)
                        raise OSError(errno.EAGAIN, "injected: workspace temporarily unavailable")
                    return seen(row)
            elif change == "route-fails":
                def pick(row, **options):
                    if row["job_id"] == job:
                        raise ValueError("injected: bad reset clock")
                    return real_pick(row, **options)
        service._workspace, service._pick = workspace, pick
        before = rows(service, job)
        offered.clear()
        unanswered.clear()
        looks.clear()
        due(service, keeper)
        due(service, job)
        service._admit()
        service.store.release_leases("another-job/a1")
        answers.clear()
        current = service.store.get_job(job)
        assert current["state"] == "waiting", f"the job left its wait: {current['state']}"
        after_rows, hold = rows(service, job), service._holds[job]
        added = after_rows[len(before):]
        assert len(offered) <= 1, f"one look offered {len(offered)} verdicts"
        assert len(added) <= 1, f"one look added {len(added)} rows"
        # This job never has an attempt, so it cannot take a let-go retry's wait. A FIFO
        # hold before workspace is no look. A behind-older-job hold after a look is capacity.
        held_for_capacity = job in looks and current["wait_reason"] == "capacity" and hold["reason"] not in (
            "probe-pending", "lease-held", "route-moved", "attempt-live")
        if unanswered:
            assert len(offered) == 1, f"its probe said nothing ({hold}) and it offered no verdict"
            assert scheduler.verdict_signature(offered[0]) == scheduler.verdict_signature(unanswered[0])
        elif held_for_capacity:
            assert len(offered) == 1, f"a look held for capacity ({hold}) offered no verdict"
        else:
            assert not offered and not added, (
                f"a look held {hold} offered {len(offered)} verdicts and added {len(added)} rows")
        for decision in offered:
            verdict = scheduler.verdict_signature(decision)
            last = scheduler.verdict_signature(json.loads(before[-1]["decision_json"])) if before else None
            assert bool(added) == (verdict != last), (
                f"C-6.10: a look held {hold} offered a verdict and added {len(added)} rows "
                f"with an unchanged verdict: {verdict == last}")
            assert scheduler.verdict_signature(json.loads(after_rows[-1]["decision_json"])) == verdict


# --- bounded progress regressions (C-6.9) ------------------------------------------------------

def test_c6_9_a_slot_is_not_kept_for_a_job_no_lane_can_admit(routing_state):  # noqa: F811
    """P3 (C-6.9, C-11.8): slot-keeping (`max_active_attempts` minus one for a job that passes an older
    waiter) never leaves a slot unusable for good. On the line this was found on (main, 2026-09-27) an
    Opus job with no Claude lane kept the only slot of a cap of 1 for as long as it waited (never started,
    so `max_wall_s` never ended it), and a Terra job that does not compete with it never ran beside a free
    Codex lane. Here C-11.8 holds: "A job no lane can admit ... holds back none ... no later job is ...
    kept out of a slot for it"."""
    service, harness = routing_state
    measured(service, "codex-1")
    service.policy["caps"]["max_active_attempts"] = 1
    opus = submit(service, harness, pinned_model="opus")
    terra = submit(service, harness, pinned_model="terra")
    service._admit()
    assert service._holds[opus].get("for_good") == ["no-lanes"]
    assert placed_on(service, terra) == "codex-1"


def test_c6_9_a_job_that_must_probe_is_not_held_by_an_attempt_in_flight(routing_state):  # noqa: F811
    """P3 (C-6.9, C-11.4): the head of its class has an admissible lane with a free slot on every pass, so
    it is placed. On the line this was found on (main, 2026-09-27) an attempt took the lowest free slot
    from 0 and a probe always leased `slot:0`, so an authorized Opus job, which must probe first, waited
    `probe-pending` behind the Sonnet attempt on claude-r's slot 0 until it ended (up to `max_wall_s`)
    with slot 1 free. Here "a detached attempt takes the lowest free `lane:<lane id>:slot:<n>` from
    n = 1, so `slot:0` is the admission probe's alone"."""
    service, harness = routing_state
    service.store.put_lane(lane("claude-r"))
    measured(service, "claude-r")
    service._execute_probe = lambda job, lane_row, model, holder: Outcome(OutcomeClass.OK, "admitted",
                                                                          {"rc": 0, "signal": None})
    first = submit(service, harness, pinned_lane="claude-r", pinned_model="sonnet")
    service._admit()
    assert placed_on(service, first) == "claude-r"
    probing = submit(service, harness, pinned_lane="claude-r", pinned_model="opus", unmeasured_reserve_reason=REASON)
    for _ in range(6):
        due(service, probing)
        service._admit()
    assert service._pick(service.store.get_job(probing)).chosen_lane == "claude-r"
    assert placed_on(service, probing) == "claude-r"
