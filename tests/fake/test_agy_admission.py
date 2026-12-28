import pytest

from subfleet import protocol, refusals
from subfleet.adapters.base import AdapterError
from subfleet.contracts import LaneInfo, Reading, ReadingLabel
from subfleet.daemon import utcnow
from tests.fake.test_state_contract import state_daemon
from tests.task_hold_support import attempts, finish


@pytest.fixture
def enrolled(state_daemon, monkeypatch):
    service, harness = state_daemon
    service.policy["models"]["neon"] = {"provider": "agy", "id": "gemini-4-neon-high"}
    service.policy["agy"] = {"binary": "/agy", "version": "1.6.4", "sha256": "0" * 64}
    (harness.workdir / "inside.txt").write_text("read me")

    class Native:
        def enroll(self, credential):
            assert credential.ref == "agy-native-login"
            reading = Reading("pending", "account", "five_hour", .1, None, ReadingLabel.PROVIDER, "probe", utcnow())
            from dataclasses import replace
            return LaneInfo("agy:fixture", None, None, (reading, replace(reading, window="seven_day")))

        def probe_status(self, lane, env):
            return {"status": "ok", "readings": (Reading(lane.lane_id, "account", "five_hour", .1,
                                                         None, ReadingLabel.PROVIDER, "probe", utcnow()),)}

    monkeypatch.setattr(service, "_adapter", lambda provider: Native())
    lane = service._enroll_lane(protocol.LanesArgs(action="enroll", credential="agy"))["enrolled"]
    assert lane["lane_id"] == "agy-1" and lane["home"] is None
    return service, harness


@pytest.mark.parametrize("pin", [{"pinned_model": "neon"}, {"pinned_lane": "agy-1", "pinned_model": None},
                                 {"pinned_model": "gemini-4-neon-high"}])
@pytest.mark.parametrize("changes", [
    {"network": True}, {"sandbox": "workspace-write"}, {"sandbox": "danger-full-access"}, {"in_place": True},
    {"task": "review"}, {"isolated_review": True}, {"kind": "gate-review"}, {"kind": "resume"},
    {"kind": "revive"}, {"mcp_servers": ["test"]}, {"needs_shell": True},
])
def test_submit_refuses(enrolled, pin, changes):
    service, harness = enrolled
    with pytest.raises(AdapterError) as caught:
        service.dispatch("submit", harness.submit_args(**pin, **changes))
    assert "read-only" in refusals.handler_refusal(caught.value)[0]
    assert service.store.query("SELECT * FROM jobs") == []


def test_two_waiters(enrolled):
    service, harness = enrolled
    jobs = [service.dispatch("submit", harness.submit_args(pinned_model="neon"))["job_id"] for _ in range(2)]
    service._admit()
    assert [a["job_id"] for a in attempts(service)] == jobs[:1]
    assert attempts(service)[0]["lane_id"] == "agy-1"
    finish(service, attempts(service)[0])
    service._admit()
    assert [a["job_id"] for a in attempts(service)] == jobs


def test_network_request_cannot_fall_back_to_agy(enrolled):
    service, harness = enrolled
    service.policy["chains"]["lookup"][2] = ["neon", "astra"]
    args = harness.submit_args(task="lookup", pinned_model=None, network=True)
    job = service.dispatch("submit", args)["job_id"]
    service._admit()
    assert attempts(service, job)[0]["lane_id"] == "codex-1"


def test_default_policy_does_not_choose_native_lane(enrolled):
    service, harness = enrolled
    from subfleet.policy import DEFAULT_POLICY_PATH, load_policy
    from subfleet.scheduler import evaluate

    decision = evaluate(load_policy(DEFAULT_POLICY_PATH), {"lanes": service.store.lane_rows()},
                        {"task": "lookup", "sandbox": "read-only"})
    assert decision.chosen_lane != "agy-1"
    assert "neon" not in decision.chain


@pytest.mark.parametrize("changes", [{"isolated_review": True}, {"mcp_servers": ["test"]},
                                     {"needs_shell": True}, {"kind": "turn"}])
def test_native_pin_is_refused_before_other_validation(enrolled, changes):
    service, harness = enrolled
    args = protocol.SubmitArgs(**harness.submit_args(pinned_model="neon", **changes))
    with pytest.raises(AdapterError) as caught:
        service.submit(args)
    assert caught.value.reason == "agy-read-only"


def test_enrollment_discards_display_fields(state_daemon, monkeypatch):
    service, harness = state_daemon
    service.policy["agy"] = dict(binary="/agy", version="1.6.4", sha256="0" * 64)
    class Native:
        def enroll(self, credential):
            return LaneInfo("agy:fixture", None, "private", (), identity="private", label="private")

    monkeypatch.setattr(service, "_adapter", lambda provider: Native())
    result = service._enroll_lane(protocol.LanesArgs(action="enroll", credential="agy"))
    assert "private" not in str(result["enrolled"])
