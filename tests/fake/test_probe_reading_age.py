"""C-11.4 and C-6.3 on synthetic store rows, without a launch or a worktree."""

from datetime import datetime, timedelta, timezone
import json

import pytest

from subfleet import capacity, daemon as daemon_module, scheduler
from subfleet.contracts import Credential, Lane, LaneOwner, Reading, ReadingLabel
from tests.fake.test_routing_end_to_end import routing_state  # noqa: F401


LANE = "codex-nonexistent"
JOB = "nonexistent-job"
NOW = datetime(2026, 12, 15, 12, tzinfo=timezone.utc)


@pytest.fixture
def writer(routing_state, monkeypatch):
    service, harness = routing_state

    class Clock(datetime):
        at = NOW

        @classmethod
        def now(cls, tz=None):
            return cls.at

    monkeypatch.setattr(daemon_module, "datetime", Clock)
    monkeypatch.setattr(service.timers, "now", lambda: Clock.at)
    # No desktop sessions. A populated registry would ask for a process census.
    monkeypatch.setenv("SUBFLEET_CLAUDE_DIR", str(harness.root / "nonexistent-registry"))
    monkeypatch.setattr(service, "_desktop_identity", lambda: capacity.DesktopIdentity("unverified"))
    monkeypatch.setattr(service, "_workspace", lambda job: (job["workdir"], None, None, []))
    monkeypatch.setattr(service, "_execute_probe", lambda *a: pytest.fail("unexpected probe"))
    service.policy["admission"]["probe_reading_age_s"] = 1800
    service.store.update_lane("codex-1", enabled=0)
    home = str(harness.root / "nonexistent-home")
    service.store.put_lane(Lane(LANE, "codex", "codex:nonexistent", Credential("codex", home, "home"),
                                home, LaneOwner.V2, False))
    service.store.add_job(job_id=JOB, request_id=JOB, payload_digest=JOB, kind="dispatch",
                          pinned_model="astra", tier="hard", sandbox="workspace-write",
                          workdir=str(harness.root / "nonexistent-work"),
                          prompt_path=str(harness.root / "nonexistent-prompt"))
    return service, Clock


def observation(age=600, reset_in=3600):
    return Reading(LANE, "account", "seven_day", .2, capacity._iso(NOW + timedelta(seconds=reset_in)),
                   ReadingLabel.PROVIDER, "fixture", capacity._iso(NOW - timedelta(seconds=age)))


def test_writer_starts_without_taking_or_waiting_for_a_probe_turn(writer):
    service, _ = writer
    service.store.add_reading(observation())
    job = service.store.get_job(JOB)
    decision = service._pick(job)
    service._probe_line = [("nonexistent-older", "astra", frozenset({LANE}))]
    assert service._probe_choice(job, job, (), None, decision, {}) == (decision, {}, None)
    service._admit()
    attempt, = service.store.list_attempts(JOB)
    assert (attempt["lane_id"], attempt["state"]) == (LANE, "reserved")
    assert scheduler.probe_turn(service._probe_line, LANE, "astra") is None
    record, = service.store.list_decisions(JOB)
    assert "no usage probe needed" in json.loads(record["decision_json"])["reason"]


@pytest.mark.parametrize("age,reset_in", [(1799, 3600), (600, 2)])
def test_reservation_rechecks_a_probe_reading_that_ages_out_or_resets(writer, monkeypatch, age, reset_in):
    service, clock = writer
    service.store.add_reading(observation(age, reset_in))
    stands = service._route_stands
    changes = []

    def after_wait(basis, decision):
        assert not service._needs_probe(decision, basis["job"])
        clock.at += timedelta(seconds=2)
        moved, judged, current = stands(basis, decision)
        assert moved is None and current.chosen_lane == LANE
        assert "no usage probe" not in current.reason
        changes.append((judged, service._needs_probe(current, basis["job"])))
        return moved, judged, current

    monkeypatch.setattr(service, "_route_stands", after_wait)
    service._admit()
    assert changes == [(1, True)]
    assert service.store.list_attempts(JOB) == []
    assert service._holds[JOB]["reason"] == "probe-pending"


def test_moved_on_job_still_needs_proof_of_the_lane(writer, monkeypatch):
    service, _ = writer
    service.store.add_reading(observation())
    service.policy["admission"]["prove_idle_s"] = 900
    monkeypatch.setattr(service, "_moved_on_from", lambda job_id: 1)
    job = service.store.get_job(JOB)
    decision = service._pick(job)
    assert not scheduler.probe_required(decision, job)
    assert service._needs_probe(decision, job)
