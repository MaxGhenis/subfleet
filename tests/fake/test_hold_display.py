"""Hold explanations through the in-process daemon, without launching work."""

import json
from types import SimpleNamespace

import pytest

from subfleet import cli
from subfleet.contracts import ClockSource, Closure, ClosureReason
from subfleet.daemon import after
from subfleet.offline import Offline
from tests.fake.test_state_contract import state_daemon


@pytest.fixture
def fleet(state_daemon, monkeypatch):
    service, harness = state_daemon
    monkeypatch.setattr(service, "_desktop_identity", lambda: None)
    monkeypatch.setattr(service, "_workspace", lambda job: (job["workdir"], None, None, []))
    [lane] = service.store.list_lanes()
    return service, harness, lane.lane_id


def test_why_uses_the_latest_look_when_only_the_closure_cause_changes(fleet):
    service, harness, lane = fleet
    store = service.store
    job = store.add_job(job_id="nonexistent-job", request_id="nonexistent-request", payload_digest="synthetic",
                        kind="dispatch", pinned_model="astra", workdir=str(harness.workdir),
                        prompt_path=str(harness.root / "absent"), sandbox="read-only")
    end = after(3600)
    store.add_closure(Closure(lane, "account", end, ClosureReason.PROVIDER_LIMIT, ClockSource.GUESSED, "synthetic"))
    service._admit()
    assert "account reached its limit" in service.dispatch("why", {"job_id": job})["text"]
    [stored] = store.query("SELECT decision_json FROM decisions")

    with store.transaction() as tx:
        tx.execute("UPDATE closures SET reason='operator-hold'")
    store.update_job(job, next_check_at=None)
    service._admit()
    why = service.dispatch("why", {"job_id": job})
    assert store.query("SELECT decision_json FROM decisions") == [stored]
    assert why["job"]["recheck"]["rechecks"] == 1
    assert why["decision_source"] == "last-look"
    assert why["job"]["hold"]["reason"] == why["job"]["recheck"]["label"] == "closed:account"
    assert "held (operator-hold)" in why["job"]["hold"]["reason_text"]
    assert "held (operator-hold)" in why["job"]["recheck"]["label_text"]
    assert "held (operator-hold)" in why["text"]
    assert "account reached its limit" not in json.dumps(why)
    assert "provider-limit" not in json.dumps(why)


def test_daemon_status_distinguishes_a_hold_from_the_last_probe(fleet):
    service, _, lane = fleet
    service.timers._set_verdict(lane, {"verdict": "limited"})
    service.store.add_closure(Closure(lane, "account", after(3600), ClosureReason.OPERATOR_HOLD,
                                      ClockSource.REPORTED, "operator"))
    [shown] = service.dispatch("daemon.status", {})["lanes"]
    assert shown["verdict"] == "held"
    assert shown["probe_verdict"] == shown["probe"]["verdict"] == "limited"
    assert service.timers.metadata[lane]["verdict"] == "limited"
    assert service._capacity_view()["lanes"][0]["verdict"] == "limited"


def test_dry_run_explains_the_hold_without_naming_a_reset(fleet):
    service, harness, lane = fleet
    end = after(3600)
    service.store.add_closure(Closure(lane, "account", end, ClosureReason.OPERATOR_HOLD,
                                      ClockSource.REPORTED, "operator: pacing"))
    result = service.dispatch("submit", harness.submit_args(dry_run=True))
    assert result["dry_run"] and not service.store.list_jobs()
    assert "earliest reset" not in result["decision"]["reason"]
    [rejection] = result["decision"]["evaluations"][0]["rejections"]
    assert f"closed:account:{end}" in rejection["reasons"]
    assert "held (operator-hold)" in rejection["reason_text"] and "pacing" in rejection["reason_text"]


@pytest.mark.parametrize("offline", [False, True])
def test_damaged_decision_does_not_hide_accepted_artifacts(fleet, monkeypatch, capsys, offline):
    service, harness, lane = fleet
    store = service.store
    job = store.add_job(job_id="nonexistent-job", request_id="nonexistent-request", payload_digest="synthetic",
                        kind="dispatch", workdir=str(harness.workdir), prompt_path=str(harness.root / "absent"),
                        sandbox="read-only", state="succeeded")
    attempt = store.add_attempt(attempt_id=f"{job}/a1", job_id=job, seq=1, lane_id=lane,
                                model_requested="nonexistent-model", state="succeeded")
    store.update_job(job, accepted_attempt_id=attempt)
    result = harness.root / "nonexistent-result.md"
    result.write_text("synthetic accepted result")
    store.add_artifact(attempt, "deliverable", str(result), "synthetic", result.stat().st_size)
    store.add_decision(job, {"policy_hash": "synthetic", "reason": 1, "evaluations": []})
    reader = Offline(harness.root)
    def show(op, args):
        assert op == "show"
        return reader.show_job(args["job_id"]) if offline else service.dispatch(op, args)
    monkeypatch.setattr(cli, "_client", lambda _: SimpleNamespace(call=show))
    monkeypatch.setattr(cli, "session_id", lambda: None)
    args = SimpleNamespace(id=job, json=False, out=True, err=False)
    assert cli.cmd_runs_show(args) == 0
    assert capsys.readouterr().out.strip() == result.read_text()
    args.out = False
    assert cli.cmd_runs_show(args) == 0
    metadata, separator, text = capsys.readouterr().out.partition("\n--- out.md ---")
    assert separator and text.strip() == result.read_text()
    public = json.loads(metadata)
    assert public["decision"] is None and public["artifacts"][0]["path"] == str(result)


def test_idle_log_explains_aggregate_closures_without_guessing_a_cause(fleet, caplog):
    service, _, _ = fleet
    holds = {"nonexistent-job": {"reason": "closed:account"}}
    service._note_admission({"placed": 0}, holds)
    service._admission["idle_since"] -= 120
    service._note_admission({"placed": 0}, holds)
    assert service._admission["reasons"] == {"closed:account": 1}
    assert "lane unavailable x1" in caplog.text and "closed:account" not in caplog.text


def test_pin_logs_use_closure_cause_on_wait_and_failure(fleet, caplog):
    service, harness, lane = fleet
    job = service.store.add_job(job_id="nonexistent-job", request_id="nonexistent-request",
                                payload_digest="synthetic", kind="dispatch", pinned_lane=lane,
                                workdir=str(harness.workdir), prompt_path=str(harness.root / "absent"),
                                sandbox="read-only")
    end = after(3600)
    code = f"closed:account:{end}"
    stuck = {"lane_id": lane, "reasons": [code], "closures": [
        {"scope": "account", "reason": "operator-hold", "until_at": end, "source_event": "operator: pacing"}]}
    service._stuck_pin(service.store.get_job(job), stuck, {})
    service._pin_episodes[job]["fail_at"] = after(-1)
    service._stuck_pin(service.store.get_job(job), stuck, {})
    notices = [row.message for row in caplog.records if "admit it" in row.message]
    assert len(notices) == 2
    assert all("operator-hold" in text and "pacing" in text and code not in text for text in notices)
    assert stuck["reasons"] == [code]
