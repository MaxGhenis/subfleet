"""C-5.1. Real admission and launch decisions on fake lanes. No provider starts here: the
`service` tests stop at the guardian's arguments, and the `launch_state` ones record Popen.
tests/fake/test_provider_qos_booked.py runs a granted job through a real guardian."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import json
import sqlite3
from threading import Barrier, Event

import pytest

from subfleet import cli, daemon, scheduler
from subfleet.contracts import AttemptState
from subfleet.offline import Offline
from tests.fake.test_admission_latency import fleet_daemon, measure
from tests.fake.test_admission_priority import BUSY, QUIET
from tests.fake.test_admission_ramp import fake_clock, finish, save_policy, snapshot, stamp
from tests.fake.test_daemon_launch import launch_state  # noqa: F401 (fixture)
from tests.fake.test_launch_provider_qos import asks_inherit, guardian_commands, launch_again, launch_first, submit
from tests.machine_guard_reference import LEGACY_GUARD

CHOSEN = "nonexistent-build-caller"
OTHER = "nonexistent-other-caller"


@pytest.fixture
def synthetic(monkeypatch):
    monkeypatch.setattr(daemon.procs, "guardian_disclaim_allowed", lambda: False)
    monkeypatch.setattr(daemon.Daemon, "_registry_read", lambda self: (0, {"found": {"rows": []}, "in_use": False}))
    monkeypatch.setattr(daemon.Daemon, "_workspace", lambda self, job: (job["workdir"], None, None, []))
    real_launch = daemon.Daemon._launch
    monkeypatch.setattr(daemon.Daemon, "_launch", lambda *args: pytest.fail("no guardian may start"))
    return real_launch


def job(service, name, *, caller=CHOSEN, requested="default", **fields):
    return service.store.add_job(
        job_id=name, request_id=name, payload_digest=name, kind="dispatch", caller_session=caller,
        provider_qos=requested, workdir=str(service.root / "work"), prompt_path=str(service.root / "unused"),
        sandbox="read-only", pinned_model="astra", **fields)


@pytest.fixture
def service(synthetic, tmp_path, monkeypatch):
    with fleet_daemon(tmp_path / "state") as (service, _, _):
        # Tests that advance utcnow must unwind on the same patch stack.
        fake_clock(monkeypatch)
        for lane in service.store.list_lanes():
            measure(service, lane.lane_id)
        service.policy["admission"]["normal_qos"] = {"callers": [CHOSEN], "max_running": 1}
        yield service


def launch(service, name):
    """Stop at the guardian argument boundary. No provider command is built."""
    attempt = service.store.list_attempts(name)[-1]
    qos, _ = service._launch_qos(service.store.get_job(name), attempt)
    return daemon.guardian_qos_args(qos)


INHERIT = ["--provider-qos", "inherit"]


@pytest.mark.parametrize("callers,caller,requested,kind,granted", [
    ([CHOSEN], f" {CHOSEN.upper()} ", "default", "dispatch", True),
    ([CHOSEN], OTHER, "default", "dispatch", False),
    ([], CHOSEN, "default", "dispatch", False),
    ("*", OTHER, "default", "dispatch", True),
    ("*", None, "default", "dispatch", True),
    ("*", CHOSEN, "default", "turn", False),
    ("*", CHOSEN, "utility", "dispatch", False),
    ("*", CHOSEN, None, "dispatch", False),
])
def test_launch_paths(service, callers, caller, requested, kind, granted):
    service.policy["admission"]["normal_qos"]["callers"] = callers
    name = job(service, "nonexistent-path", caller=caller, requested=requested)
    service._admit()
    if kind == "turn":
        service.store.update_job(name, kind=kind)
    assert launch(service, name) == (INHERIT if granted else [])
    assert service._normal_qos_in_use() == int(granted)
    text = service.dispatch("why", {"job_id": name})["text"]
    if requested != "default":
        assert "qos" not in text            # it asked for nothing, so there is nothing to explain
    else:
        assert ("daemon granted inherit" if granted else "daemon would decline inherit" if kind == "turn"
                else "daemon declined inherit") in text


def test_finished_ancestor_shares_the_cap_even_after_becoming_priority(service):
    root = job(service, "nonexistent-root", state="succeeded")
    parent = job(service, "nonexistent-parent", caller=OTHER, state="succeeded", parent_job_id=root)
    child = job(service, "nonexistent-child", caller=OTHER, parent_job_id=parent)
    service._admit()
    assert launch(service, child) == INHERIT
    why = service.dispatch("why", {"job_id": child})
    assert why["job"]["class"] == "background"
    assert "eligible under admission.normal_qos; daemon granted inherit" in why["text"]
    service.policy["admission"]["priority_callers"] = [CHOSEN]
    priority = job(service, "nonexistent-priority", caller=OTHER, parent_job_id=parent)
    service._admit()
    assert launch(service, priority) == []
    assert "class priority" in service.dispatch("why", {"job_id": priority})["text"]
    assert service._normal_qos_in_use() == 1
    service.store.update_attempt(service.store.list_attempts(child)[0]["attempt_id"], state="lost")
    assert service._normal_qos_in_use() == 0


def test_priority_only_grant_is_reused_after_the_first_launch_ends(service):
    service.policy["admission"].update(priority_callers=[CHOSEN], normal_qos={"callers": [], "max_running": 1})
    first, second = (job(service, f"nonexistent-priority-{n}") for n in (1, 2))
    service._admit()
    assert service._normal_qos_in_use() == 0
    assert launch(service, first) == INHERIT
    attempt = service.store.list_attempts(first)[0]
    assert json.loads(attempt["evidence_json"])["launch_qos"]["rule"] == "admission.normal_qos"
    assert service._normal_qos_in_use() == 1
    assert launch(service, second) == []
    assert service.store.get_job(second)["state"] == "running"
    finish(service, attempt, stamp(1))
    assert service._normal_qos_in_use() == 0
    third = job(service, "nonexistent-priority-3")
    service._admit()
    assert launch(service, third) == INHERIT
    assert service._normal_qos_in_use() == 1


@pytest.mark.parametrize("callers", [[OTHER], "*"])
@pytest.mark.parametrize("reverse", [False, True], ids=["in-order", "faster-second-worker"])
def test_priority_gets_the_shared_grant_in_admission_order(service, callers, reverse):
    service.policy["admission"].update(priority_callers=[CHOSEN], normal_qos={"callers": callers, "max_running": 1})
    ordinary = job(service, "nonexistent-earlier-submission", caller=OTHER)
    priority = job(service, "nonexistent-later-priority")
    service._admit()
    admitted = service.store.query("SELECT job_id FROM attempts ORDER BY rowid")
    assert [row["job_id"] for row in admitted] == [priority, ordinary]
    if reverse:
        assert launch(service, ordinary) == []
        assert service._normal_qos_in_use() == 0  # Only the earlier worker can take its grant.
        why = service.dispatch("why", {"job_id": ordinary})
        assert "0 of 1 in use, 1 ahead in admission order" in why["text"]
    assert launch(service, priority) == INHERIT
    if not reverse:
        assert launch(service, ordinary) == []
    assert service._normal_qos_in_use() == 1
    assert all(service.store.get_job(name)["state"] == "running" for name in (ordinary, priority))
    finish(service, service.store.list_attempts(priority)[0], stamp(1))
    next_job = job(service, "nonexistent-next-ordinary", caller=OTHER)
    service._admit()
    assert launch(service, next_job) == INHERIT
    assert service._normal_qos_in_use() == 1


@pytest.mark.parametrize("reverse", [False, True], ids=["in-order", "faster-second-worker"])
def test_a_bumped_job_takes_the_shared_grant_as_priority(service, reverse):
    """C-6.25: a live bump makes its own job priority, so it is admitted first, counts against
    the same limit, and a faster worker leaves room for it although its caller is unlisted."""
    service.policy["admission"].update(bump_callers=[CHOSEN], normal_qos={"callers": [OTHER], "max_running": 1})
    ordinary = job(service, "nonexistent-earlier-submission", caller=OTHER)
    bumped = job(service, "nonexistent-later-bumped", caller="nonexistent-unlisted-caller")
    service.dispatch("bump", {"job_id": bumped, "caller_session": CHOSEN, "clear": False, "reason": None})
    preview = service.dispatch("why", {"job_id": bumped})["job"]["qos"]
    assert "class priority (bumped); eligible under admission.normal_qos; daemon would grant inherit" in preview["reason"]
    service._admit()
    assert [row["job_id"] for row in service.store.query("SELECT job_id FROM attempts ORDER BY rowid")] == [
        bumped, ordinary]
    if reverse:
        assert launch(service, ordinary) == []
        assert "0 of 1 in use, 1 ahead in admission order" in service.dispatch("why", {"job_id": ordinary})["text"]
    assert launch(service, bumped) == INHERIT
    [attempt] = service.store.list_attempts(bumped)
    assert json.loads(attempt["evidence_json"])["launch_qos"] == {
        "rule": "admission.normal_qos", "provider_qos": "inherit", "class": "priority", "bumped": True}
    if not reverse:
        assert launch(service, ordinary) == []
    service.dispatch("bump", {"job_id": bumped, "caller_session": CHOSEN, "clear": True, "reason": None})
    assert service._normal_qos_in_use() == 1            # the grant is the attempt's, not the bump's
    assert "(bumped); eligible under admission.normal_qos; daemon granted inherit" in service.dispatch("why", {"job_id": bumped})["text"]


def test_a_bump_cleared_before_the_launch_leaves_no_grant(service):
    service.policy["admission"].update(bump_callers=[CHOSEN], normal_qos={"callers": [], "max_running": 1})
    name = job(service, "nonexistent-bumped")
    service.dispatch("bump", {"job_id": name, "caller_session": CHOSEN, "clear": False, "reason": None})
    service._admit()
    service.dispatch("bump", {"job_id": name, "caller_session": CHOSEN, "clear": True, "reason": None})
    assert launch(service, name) == []
    assert service._normal_qos_in_use() == 0


def test_queued_why_leaves_room_for_the_same_preparing_launch_as_the_worker(service):
    service.policy["admission"].update(priority_callers=[CHOSEN], normal_qos={"callers": [OTHER], "max_running": 1})
    first = job(service, "nonexistent-preparing")
    service._admit()
    second = job(service, "nonexistent-queued", caller=OTHER)
    preview = service.dispatch("why", {"job_id": second})["job"]["qos"]
    service._admit()
    assert launch(service, second) == []
    actual = service.dispatch("why", {"job_id": second})["job"]["qos"]
    assert "0 of 1 in use, 1 ahead in admission order" in actual["reason"]
    assert preview == {**actual, "reason": actual["reason"].replace("declined", "would decline")}
    assert launch(service, first) == INHERIT


def test_queued_why_does_not_lose_a_reservation_claimed_between_reads(service, monkeypatch):
    first = job(service, "nonexistent-preparing")
    service._admit()
    [attempt] = service.store.list_attempts(first)
    second = job(service, "nonexistent-waiting")
    count = service._normal_qos_in_use

    def claim_after_count(inherited):
        used = count(inherited)
        if not service.store._holds_writer():
            assert worker.submit(launch, service, first).result(timeout=120) == INHERIT
            service._pending_launches.discard(attempt["attempt_id"])
        return used

    with ThreadPoolExecutor(max_workers=1) as worker:
        monkeypatch.setattr(service, "_normal_qos_in_use", claim_after_count)
        preview = service.dispatch("why", {"job_id": second})["job"]["qos"]
    assert preview["provider_qos"] == "utility"
    assert "0 of 1 in use, 1 ahead in admission order" in preview["reason"]


def test_priority_cap_explained_in_why_and_show_even_after_release(service):
    settings = service.policy["admission"]
    settings.update(priority_callers=[CHOSEN], normal_qos={"callers": [], "max_running": 1})
    first = job(service, "nonexistent-held")
    service._admit()
    assert launch(service, first) == INHERIT
    second = job(service, "nonexistent-clamped")
    reason = ("qos default requested; class priority; no normal-priority grant free (1 of 1 in use); "
              "daemon declined inherit")
    preview = reason.replace("declined", "would decline")
    assert preview in service.dispatch("why", {"job_id": second})["text"].splitlines()
    service._admit()
    assert launch(service, second) == []
    finish(service, service.store.list_attempts(first)[0], stamp(1))
    settings["priority_callers"] = []
    why = service.dispatch("why", {"job_id": second})
    assert reason in why["text"].splitlines()
    assert why["job"]["qos"] == {"requested": "default", "provider_qos": "utility", "reason": reason,
                                 "started": None}
    shown = service.dispatch("show", {"job_id": second})
    assert shown["attempts"][0]["qos"]["reason"] == reason
    assert Offline(service.root).show_job(second)["attempts"][0]["qos"] == shown["attempts"][0]["qos"]


@pytest.mark.parametrize("offline", [False, True], ids=["daemon", "offline"])
@pytest.mark.parametrize("value", [
    "[" * 2000 + "]" * 2000,
    '{"rule":"nonexistent-rule","provider_qos":"inherit"}',
    '{"rule":"utility","provider_qos":"inherit"}',
    '{"rule":"admission.normal_qos","provider_qos":"utility","in_use":true,"max_running":1}',
    '{"rule":"admission.normal_qos","provider_qos":"unknown"}',
    "{",
], ids=["too-deep", "unknown-rule", "wrong-rule", "bad-count", "bad-qos", "truncated"])
def test_invalid_launch_qos_keeps_raw_evidence_without_a_grant(service, offline, value):
    name = job(service, "nonexistent-bad-evidence")
    service._admit()
    attempt = service.store.list_attempts(name)[0]
    raw = '{"launch_qos":' + value + '}'
    service.store.update_attempt(attempt["attempt_id"], state="running", evidence_json=raw)
    shown = Offline(service.root).show_job(name) if offline else service.dispatch("show", {"job_id": name})
    [row] = shown["attempts"]
    assert row["evidence_json"] == raw
    assert "qos" not in row
    if not offline:
        assert service._normal_qos_in_use() == 0
        assert "recorded no decision" in service.dispatch("why", {"job_id": name})["text"]


def test_both_readers_keep_raw_evidence_if_the_decoder_hits_its_recursion_limit(service, monkeypatch):
    name = job(service, "nonexistent-recursion")
    service._admit()
    attempt = service.store.list_attempts(name)[0]
    raw = '{"launch_qos":' + "[" * 2000 + "]" * 2000 + "}"
    service.store.update_attempt(attempt["attempt_id"], state="running", evidence_json=raw)
    loads = json.loads

    def limited(value, *args, **kwargs):
        if value == raw:
            raise RecursionError
        return loads(value, *args, **kwargs)

    # Python versions differ in the depth accepted by the JSON decoder.
    monkeypatch.setattr(json, "loads", limited)
    for shown in (service.dispatch("show", {"job_id": name}), Offline(service.root).show_job(name)):
        [row] = shown["attempts"]
        assert row["evidence_json"] == raw and "qos" not in row
    assert "recorded no decision" in service.dispatch("why", {"job_id": name})["text"]


def test_priority_retry_keeps_one_grant_through_finalizing(service):
    service.policy["admission"].update(priority_callers=[CHOSEN], normal_qos={"callers": [], "max_running": 1})
    name = job(service, "nonexistent-retry")
    service._admit()
    assert launch(service, name) == INHERIT
    first = service.store.list_attempts(name)[0]
    service.store.update_attempt(first["attempt_id"], state="running")
    service._begin_finalizing(first, {"rc": 1, "finished_at": stamp(1)})
    assert service._normal_qos_in_use() == 1
    other = job(service, "nonexistent-contender")
    service._admit()
    assert launch(service, other) == []
    finish(service, first, stamp(2), retry=True)
    assert service._normal_qos_in_use() == 0
    service._admit()
    assert len(service.store.list_attempts(name)) == 2
    assert launch(service, name) == INHERIT
    assert service._normal_qos_in_use() == 1


def test_null_policy_leaves_priority_unclamped_without_a_grant(service):
    service.policy["admission"].update(priority_callers=[CHOSEN], normal_qos=None)
    name = job(service, "nonexistent-uncapped")
    service._admit()
    assert launch(service, name) == INHERIT
    assert service._normal_qos_in_use() == 0
    assert "launch_qos" not in json.loads(service.store.list_attempts(name)[0]["evidence_json"])
    reason = "qos default requested; class priority (admission.priority_callers); daemon would grant inherit"
    assert service.dispatch("why", {"job_id": name})["job"]["qos"]["reason"] == reason


def test_three_grants_and_a_full_limit_do_not_delay_any_start(service):
    service.policy["admission"]["normal_qos"]["max_running"] = 3
    names = [job(service, f"nonexistent-batch-{n}") for n in range(4)]
    assert "eligible under admission.normal_qos; daemon would grant inherit" in service.dispatch("why", {"job_id": names[0]})["text"]
    assert service._normal_qos_in_use() == 0
    service._admit()
    assert [launch(service, name) for name in names] == [INHERIT, INHERIT, INHERIT, []]
    assert "no normal-priority grant free (3 of 3 in use)" in service.dispatch("why", {"job_id": names[-1]})["text"]
    assert "3 of 3 normal-priority starts are in use" in cli.format_status(service.dispatch("daemon.status", {}))
    assert all(service.store.get_job(name)["state"] == "running" for name in names)


def test_workers_share_last_grant_and_why_keeps_the_actual_rule(service, monkeypatch):
    names = [job(service, f"nonexistent-racer-{n}") for n in range(2)]
    service._admit()
    barrier = Barrier(2)
    count = service._normal_qos_in_use

    def locked_count(inherited):
        assert service.store._holds_writer()
        return count(inherited)

    def race(name):
        barrier.wait(timeout=30)
        return launch(service, name)

    with monkeypatch.context() as patch, ThreadPoolExecutor(max_workers=2) as workers:
        patch.setattr(service, "_normal_qos_in_use", locked_count)
        results = list(workers.map(race, names))
    assert results == [INHERIT, []]
    winner, other = names
    assert "eligible under admission.normal_qos; daemon granted inherit" in service.dispatch("why", {"job_id": winner})["text"]
    full = "1 of 1 normal-priority starts are in use"
    status = service.dispatch("daemon.status", {})
    assert status["normal_qos"] == {"in_use": 1, "max_running": 1}
    assert full in status["status"] and full in cli.format_status(status)
    service.store.update_attempt(service.store.list_attempts(winner)[0]["attempt_id"], state="succeeded")
    why = service.dispatch("why", {"job_id": other})
    assert "no normal-priority grant free" in why["text"] and "daemon declined inherit" in why["text"]
    assert service._normal_qos_in_use() == 0


@pytest.mark.parametrize("rule", ["admission.normal_qos", "admission.priority_callers"])
def test_restart_counts_running_grants_without_reclassifying_them(service, rule):
    name = job(service, "nonexistent-running")
    service._admit()
    assert launch(service, name) == INHERIT
    attempt = service.store.list_attempts(name)[0]
    evidence = json.loads(attempt["evidence_json"])
    assert evidence["model_short"] == "astra"
    assert evidence["launch_qos"] == {"provider_qos": "inherit", "rule": "admission.normal_qos"}
    # Before the shared cap a priority launch recorded its own rule.
    evidence["launch_qos"]["rule"] = rule
    service.store.update_attempt(attempt["attempt_id"], state="running", evidence_json=json.dumps(evidence))
    service.policy["admission"]["normal_qos"]["callers"] = [OTHER]
    save_policy(service)
    service.close()
    restarted = daemon.Daemon(service.root)
    try:
        other = job(restarted, "nonexistent-after-restart", caller=OTHER)
        restarted._admit()
        assert launch(restarted, other) == []
        assert restarted.dispatch("daemon.status", {})["normal_qos"]["in_use"] == 1
        restarted._begin_finalizing(attempt, {"rc": 0, "finished_at": stamp(5)})
        assert restarted._normal_qos_in_use() == 1      # held while its writers are contained
        restarted.store.update_attempt(attempt["attempt_id"], state="succeeded")
        assert restarted._normal_qos_in_use() == 0
    finally:
        restarted.close()


@pytest.mark.parametrize("started", ["inherit", "utility", None])
def test_enabling_cap_counts_only_observed_inheritance(service, started):
    service.policy["admission"].update(priority_callers=[CHOSEN], normal_qos=None)
    old = job(service, "nonexistent-before-cap")
    service._admit()
    assert launch(service, old) == INHERIT
    attempt = service.store.list_attempts(old)[0]
    service.store.update_attempt(attempt["attempt_id"], state="running")
    if started:
        folder = daemon.attempt_dir(service.root, old, attempt["seq"])
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "start.json").write_text(json.dumps({"provider_qos": started}))
    service.policy["admission"]["normal_qos"] = {"callers": [OTHER], "max_running": 1}
    save_policy(service)
    service.close()
    restarted = daemon.Daemon(service.root)
    try:
        other = job(restarted, "nonexistent-after-cap", caller=OTHER)
        restarted._admit()
        assert launch(restarted, other) == ([] if started == "inherit" else INHERIT)
        assert restarted._normal_qos_in_use() == 1
    finally:
        restarted.close()


@pytest.mark.parametrize("state", [s.value for s in AttemptState if s.terminal and s != AttemptState.QUARANTINED])
def test_terminal_attempt_releases_grant(service, state):
    first = job(service, "nonexistent-first")
    second = job(service, "nonexistent-second")
    service._admit()
    assert launch(service, first) == INHERIT
    service.store.update_attempt(service.store.list_attempts(first)[0]["attempt_id"], state=state)
    assert launch(service, second) == INHERIT


def test_a_quarantined_attempt_keeps_its_grant_until_it_is_settled(service):
    """What survived a kill may still run at the priority it was given."""
    first, second, third = (job(service, f"nonexistent-{n}") for n in ("stuck", "second", "third"))
    service._admit()
    assert launch(service, first) == INHERIT
    attempt = service.store.list_attempts(first)[0]
    service.store.update_attempt(attempt["attempt_id"], state="running")
    survivor = daemon.procs.Containment(group_pids=frozenset({987654321}))
    assert not survivor.containment_empty
    service._quarantine(service.store.get_attempt(attempt["attempt_id"]), survivor, "synthetic")
    assert service.store.get_attempt(attempt["attempt_id"])["state"] == "quarantined"
    assert service._normal_qos_in_use() == 1 and launch(service, second) == []
    service.store.update_attempt(attempt["attempt_id"], state="lost")
    assert launch(service, third) == INHERIT


def test_a_finalizing_attempt_keeps_its_grant(service):
    """Its writers are being contained and may be quarantined, so no second grant goes out."""
    first, second = (job(service, f"nonexistent-{n}") for n in ("finalizing", "second"))
    service._admit()
    assert launch(service, first) == INHERIT
    attempt = service.store.list_attempts(first)[0]
    service.store.update_attempt(attempt["attempt_id"], state="running")
    service._begin_finalizing(service.store.get_attempt(attempt["attempt_id"]), {"rc": 0})
    assert service.store.get_attempt(attempt["attempt_id"])["state"] == "finalizing"
    assert service._normal_qos_in_use() == 1 and launch(service, second) == []


def test_why_names_a_job_that_never_launched_or_is_not_decided_yet(service):
    queued = job(service, "nonexistent-never")
    service.store.update_job(queued, state="cancelled")
    assert "it never launched" in service.dispatch("why", {"job_id": queued})["text"]
    reserved = job(service, "nonexistent-reserved")
    service.policy["admission"]["normal_qos"] = None
    service._admit()
    service.policy["admission"]["normal_qos"] = {"callers": "*", "max_running": 1}
    service.store.update_job(reserved, state="running")
    assert service.store.list_attempts(reserved)[0]["state"] == "reserved"
    assert "its launch is not decided yet" in service.dispatch("why", {"job_id": reserved})["text"]


def test_wildcard_pending_launches_need_no_ancestor_reads(service, monkeypatch):
    service.policy["admission"].update(priority_callers=[], normal_qos={"callers": "*", "max_running": 1})
    parent = job(service, "nonexistent-finished-parent", state="succeeded")
    first = job(service, "nonexistent-earlier-child", parent_job_id=parent)
    second = job(service, "nonexistent-faster")
    service._admit()
    monkeypatch.setattr(service, "_caller_jobs", lambda jobs: pytest.fail("wildcard walked caller ancestry"))
    assert launch(service, second) == []
    assert launch(service, first) == INHERIT


def test_the_count_uses_the_partial_indexes(service):
    """It runs at launches inside a writer transaction, over a store that keeps every attempt."""
    plan = " ".join(row["detail"] for row in service.store.query(
        "EXPLAIN QUERY PLAN " + daemon.NORMAL_QOS_ACTIVE))
    assert "attempts_live" in plan and "attempts_quarantined" in plan and "SCAN attempts" not in plan, plan
    for aid in ("nonexistent-later-attempt", None):
        earlier = " ".join(row["detail"] for row in service.store.query(
            "EXPLAIN QUERY PLAN " + daemon.NORMAL_QOS_AHEAD, (aid,)))
        assert "attempts_live" in earlier, earlier


def test_why_claims_no_grant_for_a_launch_that_recorded_none(service):
    """It launched before the setting was there. Today's policy would grant it one."""
    service.policy["admission"]["normal_qos"] = None
    old = job(service, "nonexistent-before")
    service._admit()
    assert launch(service, old) == []
    service.policy["admission"]["normal_qos"] = {"callers": "*", "max_running": 1}
    attempt = service.store.list_attempts(old)[0]["attempt_id"]
    for state in ("running", "succeeded"):
        service.store.update_job(old, state=state)
        service.store.update_attempt(attempt, state=state)
        why = service.dispatch("why", {"job_id": old})
        assert "latest attempt recorded no decision" in why["text"] and "granted" not in why["text"]
        assert why["job"]["qos"]["provider_qos"] is None
    start = daemon.attempt_dir(service.root, old, 1)
    start.mkdir(parents=True, exist_ok=True)
    (start / "start.json").write_text(json.dumps({"provider_qos": "utility"}))
    why = service.dispatch("why", {"job_id": old})
    assert why["job"]["qos"]["provider_qos"] is None
    assert "a1 provider QoS utility (start.json)" in why["text"]


def test_a_claim_without_a_guardian_ends_at_a_restart(service):
    """Only a starting or running grant is carried over; an unlaunched one is ended and freed."""
    name = job(service, "nonexistent-claimed")
    service._admit()
    assert launch(service, name) == INHERIT
    service.close()
    restarted = daemon.Daemon(service.root)
    try:
        attempt = restarted.store.list_attempts(name)[0]
        assert attempt["state"] == "reserved" and restarted._normal_qos_in_use() == 1
        restarted._process_attempt(attempt["attempt_id"])
        assert restarted.store.get_attempt(attempt["attempt_id"])["outcome_detail"] == "reserved-no-launch"
        assert restarted._normal_qos_in_use() == 0
    finally:
        restarted.close()


def test_abandoned_start_frees_grant_and_retry_rechecks_callers(service):
    name = job(service, "nonexistent-abandoned")
    service._admit()
    assert launch(service, name) == INHERIT
    attempt = service.store.list_attempts(name)[0]
    service.store.update_attempt(attempt["attempt_id"], state="starting")
    service._unlaunched(attempt, "starting-no-receipt", census=daemon.procs.Containment())
    assert service._normal_qos_in_use() == 0
    service.policy["admission"]["normal_qos"]["callers"] = [OTHER]
    assert "would decline inherit" in service.dispatch("why", {"job_id": name})["text"]
    service._admit()
    assert len(service.store.list_attempts(name)) == 2
    assert launch(service, name) == []


@pytest.mark.parametrize("absent", [True, False])
def test_old_or_null_policy_has_no_count_or_status_line(service, absent, monkeypatch):
    settings = service.policy["admission"]
    if absent:
        del settings["normal_qos"]
    else:
        settings["normal_qos"] = None
    monkeypatch.setattr(service, "_normal_qos_in_use", lambda: pytest.fail("no grant ledger read"))
    name = job(service, "nonexistent-old")
    service._admit()
    assert launch(service, name) == []
    status = service.dispatch("daemon.status", {})
    assert "normal_qos" not in status
    assert "normal-priority" not in status["status"] + cli.format_status(status)


def test_every_admission_decision_is_unchanged(synthetic, tmp_path):
    def run(enabled):
        with fleet_daemon(tmp_path / str(enabled)) as (service, _, patch):
            clock = fake_clock(patch)
            for lane in service.store.list_lanes():
                measure(service, lane.lane_id)
            service.policy["caps"]["max_active_attempts"] = 2
            settings = service.policy["admission"]
            settings.update(priority_callers=[OTHER], machine_guard=LEGACY_GUARD)
            if enabled:
                settings["normal_qos"] = {"callers": [CHOSEN], "max_running": 1}
            else:
                del settings["normal_qos"]
            live = scheduler.Liveness(sessions=frozenset({"nonexistent-live"}))
            patch.setattr(service, "_liveness", lambda jobs: live)
            jobs = [job(service, "nonexistent-build", tier="hard"),
                    job(service, "nonexistent-peer", tier="trivial"),
                    job(service, "nonexistent-live", caller="nonexistent-live"),
                    job(service, "nonexistent-first", caller=OTHER, tier="hard")]
            passes = []
            for reading in (BUSY, QUIET, QUIET):
                patch.setattr(service, "_machine_reading", lambda: dict(reading))
                service._admit()
                leases = json.dumps(service.store.list_leases(), sort_keys=True).replace(str(service.root), "<state>")
                classes = [scheduler.priority_class(service.store.get_job(name), live, policy=service.policy)
                           for name in jobs]
                passes.append((snapshot(service, jobs), leases, classes))
                if reading is BUSY:
                    assert service._holds[jobs[0]]["reason"] == "machine-busy"
                else:
                    assert service.store.list_leases()
                if len(passes) == 2:
                    assert len(service.store.list_attempts()) == 2
                    for attempt in service.store.list_attempts():
                        finish(service, attempt, stamp(clock[0]), retry=attempt["job_id"] == jobs[2])
                clock[0] += 60
            assert len(service.store.list_attempts(jobs[2])) == 2
            return passes

    assert run(True) == run(False)


@pytest.mark.parametrize("held", [False, True], ids=["empty", "one-held"])
def test_preparing_priority_launch_keeps_its_place(launch_state, monkeypatch, held):  # noqa: F811
    service, harness, calls = launch_state
    measure(service, "codex-1")
    service.policy["admission"].update(priority_callers=[CHOSEN],
                                       normal_qos={"callers": [OTHER], "max_running": 2 if held else 1})
    if held:
        _, command = launch_first(service, calls, submit(service, harness, caller_session=OTHER, provider_qos="default"))
        assert asks_inherit(command)
    priority = submit(service, harness, caller_session=CHOSEN, provider_qos="default")
    faster = submit(service, harness, caller_session=OTHER, provider_qos="default")
    service._admit()
    first, second = (service.store.list_attempts(name)[0] for name in (priority, faster))
    ready, resume = Event(), Event()
    choose = service._launch_qos

    def pause(job, attempt):
        if job["job_id"] == priority:
            ready.set()
            assert resume.wait(120)
        return choose(job, attempt)

    monkeypatch.setattr(service, "_launch_qos", pause)
    calls.clear()
    with ThreadPoolExecutor(max_workers=1) as worker:
        preparing = worker.submit(service._launch, first)
        try:
            assert ready.wait(120)
            service._launch(second)
            [command] = guardian_commands(calls)
            assert not asks_inherit(command)
            assert service._pending_launches == {first["attempt_id"]}
            decision = json.loads(service.store.get_attempt(second["attempt_id"])["evidence_json"])["launch_qos"]
            assert (decision["in_use"], decision["ahead"]) == (int(held), 1)
        finally:
            resume.set()
        preparing.result()
    assert asks_inherit(guardian_commands(calls)[1])
    assert not service._pending_launches


def test_cancel_before_launch_clears_pending(launch_state):  # noqa: F811
    service, harness, calls = launch_state
    service.policy["admission"]["normal_qos"] = {"callers": "*", "max_running": 1}
    name = submit(service, harness, caller_session=CHOSEN, provider_qos="default")
    service._admit()
    [attempt] = service.store.list_attempts(name)
    assert attempt["attempt_id"] in service._pending_launches
    service.store.update_job(name, cancel_requested_at=stamp(1))
    service._launch(attempt)
    assert service.store.get_job(name)["state"] == "cancelled"
    assert not service._pending_launches and not guardian_commands(calls)


def test_the_launch_itself_records_the_grant_and_keeps_it(launch_state):  # noqa: F811
    """`_launch` from end to end: the guardian's own arguments, and the claim still in the
    attempt's evidence after the writes that follow it."""
    daemon_, harness, calls = launch_state
    daemon_.policy["admission"]["normal_qos"] = {"callers": [CHOSEN], "max_running": 1}
    first, command = launch_first(daemon_, calls, submit(
        daemon_, harness, caller_session=CHOSEN, provider_qos="default"))
    assert asks_inherit(command), command
    row = daemon_.store.get_attempt(first["attempt_id"])
    evidence = json.loads(row["evidence_json"])
    assert row["state"] == "starting"
    assert evidence["launch_qos"] == {"provider_qos": "inherit", "rule": "admission.normal_qos"}
    assert evidence["model_short"] and evidence["tmpdir"]      # what was there before the claim
    assert daemon_._normal_qos_in_use() == 1
    # Its retry starts after it ended, so the one grant is free again.
    second, command = launch_again(daemon_, calls, first)
    assert asks_inherit(command) and daemon_._normal_qos_in_use() == 1
    # And off the list, the next attempt is clamped like any other.
    daemon_.policy["admission"]["normal_qos"]["callers"] = [OTHER]
    _third, command = launch_again(daemon_, calls, second)
    assert "--provider-qos" not in command and daemon_._normal_qos_in_use() == 0


def test_a_launch_that_starts_no_guardian_gives_the_grant_back(launch_state, monkeypatch):  # noqa: F811
    daemon_, harness, calls = launch_state
    daemon_.policy["admission"]["normal_qos"] = {"callers": "*", "max_running": 1}
    job_id = submit(daemon_, harness, caller_session=CHOSEN, provider_qos="default")
    daemon_._admit()
    attempt = daemon_.store.list_attempts(job_id)[-1]
    seen = []

    def refuse(*args):
        seen.append(daemon_._normal_qos_in_use())
        raise OSError(35, "no more processes")

    monkeypatch.setattr(daemon_, "_spawn_guardian", refuse)
    daemon_._launch(attempt)
    assert seen == [1] and daemon_._normal_qos_in_use() == 0
    [shown] = daemon_.dispatch("show", {"job_id": job_id})["attempts"]
    assert "daemon granted inherit" in shown["qos"]["reason"] and shown["qos"]["started"] is None
    assert AttemptState(daemon_.store.get_attempt(attempt["attempt_id"])["state"]).terminal


def test_an_attempt_that_ended_before_its_claim_starts_nothing(launch_state):  # noqa: F811
    """A cancel can end the attempt between the launch's first look and the claim."""
    daemon_, harness, calls = launch_state
    daemon_.policy["admission"]["normal_qos"] = {"callers": "*", "max_running": 1}
    job_id = submit(daemon_, harness, caller_session=CHOSEN, provider_qos="default")
    daemon_._admit()
    attempt = daemon_.store.list_attempts(job_id)[-1]
    daemon_.store.update_attempt(attempt["attempt_id"], state="cancelled")
    calls.clear()
    assert attempt["attempt_id"] in daemon_._pending_launches
    with pytest.raises(RuntimeError, match="no longer reserved"):
        daemon_._launch(attempt)
    assert not daemon_._pending_launches
    assert not [c for c, _ in calls if list(c)[1:3] == ["-m", "subfleet.guardian"]]
    assert daemon_._normal_qos_in_use() == 0


def survivor(service, *, state="starting"):
    """An uncapped launch whose gate opened before the new daemon took over."""
    settings = service.policy["admission"]
    settings.update(priority_callers=[CHOSEN], normal_qos=None)
    old = job(service, "nonexistent-uncapped")
    service._admit()
    assert launch(service, old) == INHERIT
    [attempt] = service.store.list_attempts(old)
    service.store.update_attempt(attempt["attempt_id"], state=state)
    service._pending_launches.clear()
    settings.update(priority_callers=[], normal_qos={"callers": "*", "max_running": 1})
    directory = daemon.attempt_dir(service.root, old, attempt["seq"])
    directory.mkdir(parents=True, exist_ok=True)
    return directory / "start.json"


@pytest.mark.parametrize("placeholder", [None, "{}", "[]", "null", '{"provider_qos":"unknown"}'])
def test_restart_holds_undecided_start(service, placeholder):
    receipt = survivor(service)
    if placeholder is not None:
        receipt.write_text(placeholder)
    save_policy(service)
    service.close()
    restarted = daemon.Daemon(service.root)
    try:
        other = job(restarted, "nonexistent-contender")
        restarted._admit()
        assert launch(restarted, other) == [], "undecided start lost its slot"
        receipt.write_text('{"provider_qos":"inherit"}')
        assert restarted._normal_qos_in_use() == 1
        receipt.write_text('{"provider_qos":"utility"}')
        assert restarted._normal_qos_in_use() == 0
    finally:
        restarted.close()


def test_starting_retry_without_receipt_holds_grant(service):
    name = job(service, "nonexistent-retry", state="running")
    service.store.add_attempt(attempt_id=name + "/a2", job_id=name, seq=2, lane_id="codex-1",
                              model_requested="astra", state="starting")
    assert service._normal_qos_in_use() == 1


@pytest.mark.parametrize("loss", ["nonregular", "missing", "empty"])
def test_established_survivor_keeps_grant(service, loss):
    receipt = survivor(service, state="running")
    receipt.write_text('{"provider_qos":"inherit"}')
    assert service._normal_qos_in_use() == 1
    receipt.unlink()
    if loss == "nonregular":
        receipt.mkdir()
    elif loss == "empty":
        receipt.write_text("{}")
    other = job(service, "nonexistent-contender")
    service._admit()
    assert launch(service, other) == [], "lost receipt freed an established grant"
    [attempt] = service.store.list_attempts("nonexistent-uncapped")
    assert scheduler.recorded_launch_qos(attempt["evidence_json"]) is None
    service.store.update_attempt(attempt["attempt_id"], state="lost")
    assert service._normal_qos_in_use() == 0


@pytest.mark.parametrize("state", ["running", "starting", "finalizing", "quarantined"])
def test_nonregular_receipt_counts_as_read_failure(service, state):
    receipt = survivor(service, state=state)
    receipt.mkdir()
    assert service._normal_qos_in_use() == 1, "nonregular receipt read as absence"


def test_old_running_receipt_is_not_a_grant(service):
    receipt = survivor(service, state="running")
    receipt.write_text('{"guardian_pid":987654321}')
    assert service._normal_qos_in_use() == 0


@pytest.mark.parametrize("raw", [
    None, "{}", '{"launch_qos":null}', '{"launch_qos":{"rule":"bogus","provider_qos":"inherit"}}', '{"launch_qos":',
    '{"launch_qos":{"rule":"admission.normal_qos","provider_qos":"utility","in_use":1,"max_running":true}}',
])
def test_undecided_evidence_uses_inherited_receipt(service, raw):
    receipt = survivor(service, state="running")
    receipt.write_text('{"provider_qos":"inherit"}')
    [attempt] = service.store.list_attempts("nonexistent-uncapped")
    service.store.update_attempt(attempt["attempt_id"], evidence_json=raw)
    assert scheduler.recorded_launch_qos(raw) is None
    other = job(service, "nonexistent-contender")
    service._admit()
    assert (service._normal_qos_in_use(), launch(service, other)) == (1, []), "invalid evidence hid receipt"


def test_valid_decline_ignores_override_for_accounting(service):
    receipt = survivor(service, state="running")
    receipt.write_text('{"provider_qos":"inherit"}')
    [attempt] = service.store.list_attempts("nonexistent-uncapped")
    decline = dict(rule="admission.normal_qos", provider_qos="utility", in_use=1, max_running=1)
    service.store.update_attempt(attempt["attempt_id"], evidence_json=json.dumps({"launch_qos": decline}))
    other = job(service, "nonexistent-contender")
    service._admit()
    assert (service._normal_qos_in_use(), launch(service, other)) == (0, INHERIT)


def test_receipt_error_holds_grant(service, monkeypatch):
    receipt = survivor(service, state="running")
    receipt.write_text('{"provider_qos":"inherit"}')
    other = job(service, "nonexistent-contender")
    service._admit()
    read = daemon.read_regular

    def unreadable(path):
        if path == receipt:
            raise OSError("synthetic read error")
        return read(path)

    with monkeypatch.context() as patch:
        patch.setattr(daemon, "read_regular", unreadable)
        assert launch(service, other) == [], "receipt error freed a grant"
    assert service._normal_qos_in_use() == 1
    receipt.write_text('{"provider_qos":"utility"}')
    assert service._normal_qos_in_use() == 0


@pytest.mark.parametrize("stage", ["survivors", "transaction"])
def test_transient_qos_retries_before_launch(launch_state, monkeypatch, stage):  # noqa: F811
    service, harness, calls = launch_state
    service.policy["admission"]["normal_qos"] = {"callers": "*", "max_running": 1}
    name = submit(service, harness, caller_session=CHOSEN, provider_qos="default", max_attempts=1)
    service._admit()
    [attempt] = service.store.list_attempts(name)
    aid = attempt["attempt_id"]
    transaction = service.store.transaction

    @contextmanager
    def rollback(kind="state.changed", **kwargs):
        with transaction(kind, **kwargs) as tx:
            yield tx
            if kind == "attempt.qos":
                raise sqlite3.OperationalError("synthetic busy")

    query = service.store.query

    def busy(sql, *args, **kwargs):
        if daemon.NORMAL_QOS_ACTIVE in sql:
            raise sqlite3.OperationalError("synthetic busy")
        return query(sql, *args, **kwargs)

    with monkeypatch.context() as patch:
        if stage == "transaction":
            patch.setattr(service.store, "transaction", rollback)
        else:
            patch.setattr(service.store, "query", busy)
        with pytest.raises(sqlite3.OperationalError, match="synthetic busy"):
            service._process_attempt(aid)
    assert not guardian_commands(calls)
    assert service._normal_qos_in_use() == 0
    service._process_attempt(aid)
    row = service.store.get_attempt(aid)
    assert row["outcome_detail"] != "reserved-no-launch", "transient QoS error spent the only attempt"
    assert service.store.get_job(name)["state"] == "running" and row["state"] == "starting"
    [command] = guardian_commands(calls)
    assert asks_inherit(command) and service._normal_qos_in_use() == 1
    assert aid not in service._pending_launches


def test_transient_lookup_preserves_reservation(service, synthetic, monkeypatch):
    name = job(service, "nonexistent-lookup", max_attempts=1)
    service._admit()
    [attempt] = service.store.list_attempts(name)
    aid = attempt["attempt_id"]

    def busy(job_id):
        raise sqlite3.OperationalError("synthetic busy")

    with monkeypatch.context() as patch:
        patch.setattr(service, "_launch", synthetic.__get__(service))
        patch.setattr(service, "_job", busy)
        with pytest.raises(sqlite3.OperationalError):
            service._process_attempt(aid)
        assert aid in service._pending_launches, "transient lookup dropped the reservation"
    retried = []
    monkeypatch.setattr(service, "_launch", lambda row: retried.append(row["attempt_id"]))
    service._process_attempt(aid)
    assert retried == [aid]


def test_bump_cleared_during_receipt_scan(service, monkeypatch):
    service.policy["admission"].update(bump_callers=[CHOSEN], normal_qos={"callers": [], "max_running": 1})
    name = job(service, "nonexistent-cleared")
    args = {"job_id": name, "caller_session": CHOSEN, "reason": None}
    service.dispatch("bump", {**args, "clear": False})
    service._admit()
    scan = service._inherited_starts

    def clear():
        result = scan()
        service.dispatch("bump", {**args, "clear": True})
        return result

    monkeypatch.setattr(service, "_inherited_starts", clear)
    assert launch(service, name) == [], "claim used a cleared bump"
    [attempt] = service.store.list_attempts(name)
    assert "bumped" not in json.loads(attempt["evidence_json"])["launch_qos"]


def test_loss_waiting_for_cwd_keeps_grant(service):
    first = job(service, "nonexistent-holder")
    second = job(service, "nonexistent-contender")
    service._admit()
    assert launch(service, first) == INHERIT
    [attempt] = service.store.list_attempts(first)
    aid = attempt["attempt_id"]
    # _lost has dated the loss but a working-directory holder delays settlement.
    service.store.update_attempt(aid, state="running", finished_at=stamp(2), killed_by="cancel")
    assert launch(service, second) == [], "finished_at released an active grant"
    for state, expected in (("finalizing", 1), ("quarantined", 1), ("lost", 0)):
        service.store.update_attempt(aid, state=state)
        assert service._normal_qos_in_use() == expected


def test_why_during_own_claim(service, monkeypatch):
    name = job(service, "nonexistent-changing")
    lookup = service._job

    def admit():
        service._admit()
        assert launch(service, name) == INHERIT
        directory = daemon.attempt_dir(service.root, name, 1)
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "start.json").write_text('{"provider_qos":"inherit"}')

    def race(job_id):
        row = lookup(job_id)
        monkeypatch.setattr(service, "_job", lookup)
        worker.submit(admit).result(timeout=30)
        return row

    with ThreadPoolExecutor(max_workers=1) as worker:
        monkeypatch.setattr(service, "_job", race)
        why = service.dispatch("why", {"job_id": name})["job"]
    assert why["qos"]["provider_qos"] == "inherit", "why counted its own grant"
    assert bool(why["qos"]["started"]) == (why["state"] == "running")


def test_disabled_policy_previews_current_rule(service):
    name = job(service, "nonexistent-former-grant")
    service._admit()
    assert launch(service, name) == INHERIT
    directory = daemon.attempt_dir(service.root, name, 1)
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "start.json").write_text('{"provider_qos":"inherit"}')
    service.policy["admission"]["normal_qos"] = None
    qos = service.dispatch("why", {"job_id": name})["job"]["qos"]
    assert qos["provider_qos"] == "utility", "why reused a disabled policy's grant"
    assert qos["started"] == {"seq": 1, "provider_qos": "inherit"}


def test_reports_distinguish_decision_from_receipt(service):
    first = job(service, "nonexistent-winner")
    service._admit()
    assert launch(service, first) == INHERIT
    other = job(service, "nonexistent-override")
    preview = service.dispatch("why", {"job_id": other})["job"]["qos"]
    assert "would decline inherit" in preview["reason"], "preview asserts a provider outcome"
    service._admit()
    assert launch(service, other) == []
    directory = daemon.attempt_dir(service.root, other, 1)
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "start.json").write_text('{"provider_qos":"inherit"}')
    for activity in (False, True):
        for shown in (service.dispatch("show", {"job_id": other, "activity": activity}),
                      Offline(service.root).show_job(other, activity=activity)):
            [attempt] = shown["attempts"]
            assert "daemon declined inherit" in attempt["qos"]["reason"]
            assert attempt["qos"]["provider_qos"] == "utility"
            assert attempt["qos"]["started"] == {"seq": 1, "provider_qos": "inherit"}
    why = service.dispatch("why", {"job_id": other})
    assert "daemon declined inherit" in why["text"] and "provider QoS inherit (start.json)" in why["text"]


def test_surviving_retry_receipts_count_each_attempt(service):
    for state in ("running", "finalizing"):
        name = job(service, "nonexistent-retry-" + state, state="running")
        service.store.add_attempt(attempt_id=name + "/a2", job_id=name, seq=2, lane_id="codex-1",
                                  model_requested="astra", state=state, evidence_json=None)
        directory = daemon.attempt_dir(service.root, name, 2)
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "start.json").write_text('{"provider_qos":"inherit"}')
    assert service._normal_qos_in_use() == 2


def test_pending_order_filters_and_counts_all_eligible_jobs(service):
    parent = job(service, "nonexistent-ancestor", state="succeeded")
    pending = set()
    for kind in ("child", "peer", "plain", "cancelled", "abandoned"):
        name = job(service, "nonexistent-" + kind, caller=OTHER, state="running",
                   requested="utility" if kind == "plain" else "default",
                   parent_job_id=parent if kind == "child" else None,
                   cancel_requested_at=stamp(0) if kind == "cancelled" else None)
        aid = service.store.add_attempt(attempt_id=name + "/a1", job_id=name, seq=1,
                                        lane_id="codex-1", model_requested="astra")
        if kind != "abandoned":
            pending.add(aid)
    assert service._normal_qos_ahead(None, pending) == 1  # only the child matches through its parent
    service.policy["admission"]["normal_qos"]["callers"] = "*"
    assert service._normal_qos_ahead(None, pending) == 2


def test_bump_expires_at_its_deadline(service, monkeypatch):
    service.policy["admission"]["bump_callers"] = [CHOSEN]
    name = job(service, "nonexistent-deadline")
    grant = service.dispatch("bump", {"job_id": name, "caller_session": CHOSEN, "clear": False, "reason": None})
    assert service._bumped_now([name]) == {name}
    monkeypatch.setattr(daemon, "utcnow", lambda: grant["expires_at"])
    assert not service._bumped_now([name])


def test_claim_refreshes_launch_evidence(service):
    name = job(service, "nonexistent-evidence")
    service._admit()
    [attempt] = service.store.list_attempts(name)
    service._launch_qos(service.store.get_job(name), attempt)
    assert attempt["evidence_json"] == service.store.get_attempt(attempt["attempt_id"])["evidence_json"]


def test_boolean_grant_limit_is_invalid_evidence():
    raw = '{"launch_qos":{"rule":"admission.normal_qos","provider_qos":"utility","in_use":1,"max_running":true}}'
    assert scheduler.recorded_launch_qos(raw) is None


@pytest.mark.parametrize("requested,kind", [("utility", "dispatch"), (None, "dispatch"), ("default", "turn")])
def test_own_start_without_grant_leaves_slot_free(launch_state, requested, kind):  # noqa: F811
    service, harness, calls = launch_state
    service.policy["admission"]["normal_qos"] = {"callers": "*", "max_running": 1}
    measure(service, "codex-1")
    first = submit(service, harness, caller_session=CHOSEN, provider_qos=requested)
    other = submit(service, harness, caller_session=CHOSEN, provider_qos="default")
    service._admit()
    # Submission canonicalizes an omitted request. Exercise a legacy SQL NULL too.
    service.store.update_job(first, kind=kind, provider_qos=requested)
    [attempt] = service.store.list_attempts(first)
    service._launch(attempt)
    assert service.store.get_attempt(attempt["attempt_id"])["state"] == "starting"
    assert not (daemon.attempt_dir(service.root, first, 1) / "start.json").exists()
    assert (service._normal_qos_in_use(), launch(service, other)) == (0, INHERIT), "own start took the slot"


@pytest.mark.parametrize("preview", [False, True])
@pytest.mark.parametrize("first,second", [(7199, 7199), (7199, 7200), (7200, 7200)])
def test_shared_bump_deadline_uses_one_clock(service, monkeypatch, preview, first, second):
    service.policy["admission"].update(bump_callers=[CHOSEN], normal_qos={"callers": [], "max_running": 1})
    for name in ("nonexistent-a", "nonexistent-b"):
        job(service, name)
        grant = service.dispatch("bump", {"job_id": name, "caller_session": CHOSEN, "clear": False, "reason": None})
        assert grant["expires_at"] == stamp(7200)
        if name == "nonexistent-a" or not preview:
            service._admit()
    row = service.store.get_job(name)
    attempt = None if preview else service.store.list_attempts(name)[0]
    ticks = iter((first, second))
    monkeypatch.setattr(daemon, "utcnow", lambda: stamp(next(ticks, second)))
    qos, reason = service._launch_qos(row, attempt)
    assert qos == "utility", "shared bump expiry let the later job jump ahead"
    assert ("1 ahead" if first < 7200 else "caller is not in") in reason


@pytest.mark.parametrize("gap", [False, True], ids=["before-first-read", "before-pending-add"])
def test_preview_sees_concurrent_reservation(service, monkeypatch, gap):
    service.policy["caps"]["max_active_attempts"] = 2
    holder = job(service, "nonexistent-holder")
    service._admit()
    assert launch(service, holder) == INHERIT
    [attempt] = service.store.list_attempts(holder)
    service._pending_launches.clear()
    earlier = job(service, "nonexistent-earlier")
    waiting = job(service, "nonexistent-waiting")

    def preview():
        return service.dispatch("why", {"job_id": waiting})["job"]["qos"]

    if gap:
        # Reservation committed but _boundary has not returned to the publisher.
        answers = []

        def boundary(stage, name, aid):
            if stage == "reserved" and name == earlier:
                finish(service, attempt, stamp(1))
                answers.append(preview())

        monkeypatch.setattr(service, "crash_hook", boundary)
        service._admit()
        [answer] = answers
    else:
        lookup = service._job

        def advance():
            service._admit()
            assert service.store.list_attempts(earlier)[0]["attempt_id"] in service._pending_launches
            finish(service, attempt, stamp(1))

        def race(name):
            # BEGIN is deferred. Reserve C and release A before B's first SELECT.
            monkeypatch.setattr(service, "_job", lookup)
            worker.submit(advance).result(timeout=60)
            return lookup(name)

        with ThreadPoolExecutor(max_workers=1) as worker:
            monkeypatch.setattr(service, "_job", race)
            answer = preview()
    assert answer["provider_qos"] == "utility", "preview missed the earlier reservation"
    assert "0 of 1 in use, 1 ahead" in answer["reason"]


@pytest.mark.parametrize("enabled", [False, True])
@pytest.mark.parametrize("initial", [False, True], ids=["grant-during-why", "clear-during-why"])
def test_why_uses_one_live_bump(service, monkeypatch, enabled, initial):
    normal = {"callers": [], "max_running": 1} if enabled else None
    service.policy["admission"].update(bump_callers=[CHOSEN], normal_qos=normal)
    name = job(service, "nonexistent-changing-bump")
    args = dict(job_id=name, caller_session=CHOSEN, reason=None, clear=False)
    if initial:
        service.dispatch("bump", args)
    explain = service._why_qos

    def change(*a, **kw):
        qos = explain(*a, **kw)
        worker.submit(service.dispatch, "bump", {**args, "clear": initial}).result(timeout=60)
        return qos

    with ThreadPoolExecutor(max_workers=1) as worker:
        monkeypatch.setattr(service, "_why_qos", change)
        row = service.dispatch("why", {"job_id": name})["job"]
    assert bool(row["bump"]) == (row["qos"]["provider_qos"] == "inherit"), "why contradicted its bump"
    assert (row["class"] == "priority") == initial == ("(bumped)" in row["qos"]["reason"])


def test_undecided_reserved_snapshot_skips_later_receipt(service, monkeypatch):
    name = job(service, "nonexistent-reserved")
    service._admit()
    explain = service._why_qos

    def publish(job, last, **kwargs):
        assert last["state"] == "reserved"
        directory = daemon.attempt_dir(service.root, name, last["seq"])
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "start.json").write_text('{"provider_qos":"inherit"}')
        return explain(job, last, **kwargs)

    monkeypatch.setattr(service, "_why_qos", publish)
    qos = service.dispatch("why", {"job_id": name})["job"]["qos"]
    assert "not decided yet" in qos["reason"]
    assert qos["started"] is None, "undecided reservation read a future receipt"


def retry_receipts(service):
    name = job(service, "nonexistent-retry-receipts", state="running")
    for seq, qos in enumerate(("utility", "inherit"), 1):
        service.store.add_attempt(attempt_id=f"{name}/a{seq}", job_id=name, seq=seq, lane_id="codex-1",
                                  model_requested="astra", state="failed" if seq == 1 else "running")
        folder = daemon.attempt_dir(service.root, name, seq)
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "start.json").write_text(json.dumps({"provider_qos": qos}))
    return name


@pytest.mark.parametrize("offline", [False, True])
@pytest.mark.parametrize("activity", [False, True])
def test_show_keeps_receipt_only_attempts(service, offline, activity):
    name = retry_receipts(service)
    shown = (Offline(service.root).show_job(name, activity=activity) if offline
             else service.dispatch("show", {"job_id": name, "activity": activity}))
    assert len(shown["attempts"]) == 2
    for seq, row in enumerate(shown["attempts"], 1):
        assert "qos" in row, "show dropped a receipt-only observation"
        assert row["qos"]["provider_qos"] is None and "rule" not in row["qos"]
        assert "recorded no decision" in row["qos"]["reason"]
        assert row["qos"]["started"] == {"seq": seq, "provider_qos": "utility" if seq == 1 else "inherit"}


def test_uncapped_launch_reason_is_historical(service):
    service.policy["admission"].update(priority_callers=[CHOSEN], normal_qos=None)
    name = job(service, "nonexistent-uncapped-launch")
    service._admit()
    [attempt] = service.store.list_attempts(name)
    _, reason = service._launch_qos(service.store.get_job(name), attempt)
    assert "daemon granted inherit" in reason


def test_child_does_not_inherit_parent_bump(service):
    service.policy["admission"].update(bump_callers=[CHOSEN], normal_qos={"callers": [], "max_running": 1})
    parent = job(service, "nonexistent-bumped-parent")
    service.dispatch("bump", {"job_id": parent, "caller_session": CHOSEN, "clear": False, "reason": None})
    child = job(service, "nonexistent-unlisted-child", parent_job_id=parent)
    service._admit()
    assert launch(service, child) == []
    [attempt] = service.store.list_attempts(child)
    assert json.loads(attempt["evidence_json"])["launch_qos"]["rule"] == "unlisted"


def test_why_uses_latest_receipt_and_previews_waiting_retry(service):
    name = retry_receipts(service)
    [_, second] = service.store.list_attempts(name)
    grant = {"rule": "admission.normal_qos", "provider_qos": "inherit"}
    service.store.update_attempt(second["attempt_id"], evidence_json=json.dumps({"launch_qos": grant}))
    actual = service.dispatch("why", {"job_id": name})["job"]["qos"]
    assert actual["started"] == {"seq": 2, "provider_qos": "inherit"}
    assert "daemon granted inherit" in actual["reason"]
    service.store.update_attempt(second["attempt_id"], state="failed")
    service.store.update_job(name, state="waiting")
    service.policy["admission"]["normal_qos"]["callers"] = []
    preview = service.dispatch("why", {"job_id": name})["job"]["qos"]
    assert "would decline inherit" in preview["reason"]
    assert preview["started"] == actual["started"]


@pytest.mark.parametrize("failure", ["unreadable", "unknown"])
def test_report_ignores_unusable_qos(service, monkeypatch, failure):
    name = job(service, "nonexistent-unreadable")
    service._admit()
    assert launch(service, name) == INHERIT
    read = service._read_json

    def receipt(path):
        if path.name != "start.json":
            return read(path)
        if failure == "unreadable":
            raise OSError("synthetic receipt read")
        return {"provider_qos": "unknown"}

    monkeypatch.setattr(service, "_read_json", receipt)
    assert service.dispatch("why", {"job_id": name})["job"]["qos"]["started"] is None
    [attempt] = service.dispatch("show", {"job_id": name})["attempts"]
    assert attempt["qos"]["started"] is None


@pytest.mark.parametrize("reader", ["why", "show", "worker"])
def test_first_observation_protects_survivor(service, reader):
    name = "nonexistent-uncapped"
    receipt = survivor(service, state="running")
    receipt.write_text('{"provider_qos":"inherit"}')
    [attempt] = service.store.list_attempts(name)
    if reader == "worker":
        aid = attempt["attempt_id"]
        service._inspect_next[aid] = float("inf")
        service._process_attempt(aid)
    else:
        shown = service.dispatch(reader, {"job_id": name})
        row = shown["job"] if reader == "why" else shown["attempts"][0]
        assert row["qos"]["started"]["provider_qos"] == "inherit"
    receipt.unlink()
    assert service._normal_qos_in_use() == 1, "earlier observation lost before accounting"


def test_rollback_of_reservation_does_not_leave_a_pending_launch(service, monkeypatch):
    name = job(service, "nonexistent-rolled-back")
    transaction = service.store.transaction

    published = []

    def rollback(*args, commit_guard=None, **kwargs):
        @contextmanager
        def failing(aid):
            with commit_guard(aid):
                if service._pending_launches:
                    published.append((aid, service._pending_version))
                    raise sqlite3.OperationalError("synthetic commit error")
                yield

        return transaction(*args, commit_guard=commit_guard and failing, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(service.store, "transaction", rollback)
        with pytest.raises(sqlite3.OperationalError, match="synthetic commit error"):
            service._admit()
    [(aid, version)] = published
    assert aid and service._pending_version > version, "a preview could keep the withdrawn launch"
    assert not service._pending_launches and not service._busy and not service.store.list_attempts(name)
    service._admit()
    [attempt] = service.store.list_attempts(name)
    assert attempt["attempt_id"] in service._pending_launches and attempt["attempt_id"] not in service._busy
