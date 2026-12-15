"""Native resume uses durable provider identity, without launching any processes."""

import json
import uuid
from dataclasses import replace
from types import SimpleNamespace

import pytest

from subfleet import daemon as module, protocol
from subfleet.adapters.base import AdapterError
from subfleet.adapters.claude import ClaudeAdapter
from subfleet.adapters.registry import register
from subfleet.contracts import (ClockSource, Closure, ClosureReason, Credential, Outcome, OutcomeClass,
                                Reading, ReadingLabel, Sandbox)
from subfleet.daemon import Daemon, after, native_session_lease_key, utcnow
from subfleet.procs import Containment
from subfleet.policy import load_policy
from subfleet.retention import maintenance
from tests.fake.test_state_contract import receipt_fixture, reserve, state_daemon
from tests.fake.test_workspace_contract import repository
from tests.fake_adapter import FakeAdapter


def finished_source(daemon, harness, *, writable=False, cancelled=False, **overrides):
    if writable:
        repository(daemon, harness)
    job_id, attempt, adir = reserve(daemon, harness,
        sandbox="workspace-write" if writable else "read-only", **overrides)
    daemon.store.update_attempt(attempt["attempt_id"], native_session_id="native-source-session")
    if cancelled:
        daemon.kill(protocol.KillArgs(job_id))
    daemon._finalize(receipt_fixture(daemon, attempt, adir))
    return job_id, daemon.store.get_attempt(attempt["attempt_id"])


@pytest.mark.parametrize("effort", [None, "medium"])
@pytest.mark.parametrize("provider,model", [("codex", "astra"), ("claude", "haiku")])
def test_c12_resume_invokes_native_launch_on_original_lane(state_daemon, monkeypatch, provider, model, effort):
    """C-12.3, C-12.4 resumes call the adapter's native continuation with the frozen source session,
    and with the effort the attempt's model entry names, as a fresh launch gets it (D-EFFORT-ENV1)."""
    daemon, harness = state_daemon
    if effort is None:
        monkeypatch.delitem(daemon.policy["models"][model], "effort", raising=False)
    else:
        monkeypatch.setitem(daemon.policy["models"][model], "effort", effort)
    if provider == "claude":
        lane = daemon.store.get_lane("codex-1")
        daemon.store.put_lane(replace(lane, lane_id="claude-1", provider="claude",
            account_key="claude:fixture", credential=Credential("claude", lane.home, "home")))
        daemon.desktop_prober = lambda: None
        register("claude", FakeAdapter)
    source_id, source_attempt = finished_source(daemon, harness, pinned_model=model,
                                               pinned_lane=f"{provider}-1")
    daemon.store.update_job(source_id, exclusions=json.dumps(["unrelated-excluded-lane"]))
    resumed_id = daemon.submit(protocol.SubmitArgs(**harness.submit_args(kind="resume",
        parent_job_id=source_id, pinned_lane="wrong-caller-lane", pinned_model="wrong-caller-model")))["job_id"]
    resumed = daemon.store.get_job(resumed_id)
    assert resumed["pinned_lane"] == source_attempt["lane_id"]
    assert json.loads(resumed["exclusions"]) == ["unrelated-excluded-lane"]
    assert daemon.policy["models"][resumed["pinned_model"]]["id"] == source_attempt["model_requested"]
    manifest = json.loads((daemon.root / "jobs" / resumed_id / "manifest.json").read_text())
    assert manifest["resume"]["native_session_id"] == "native-source-session"
    # The launch uses the submitted identity, not a later reread of the source.
    daemon.store.update_attempt(source_attempt["attempt_id"], native_session_id="later-unrelated-session")
    daemon._admit()
    attempt = daemon.store.list_attempts(resumed_id)[0]
    calls = []

    class ObserveResume(FakeAdapter):
        def resume_launch(self, spec, aid, adir, lane, env, native, prompt, guard, model_id=None, effort=None):
            calls.append((lane.lane_id, native, model_id, spec.workdir, effort))
            raise AdapterError("stopped after observing native launch")

        def build_launch(self, *args):
            raise AssertionError("a resume must not start a fresh provider session")

    monkeypatch.setattr(module, "get_adapter", lambda _: ObserveResume())
    Daemon._launch(daemon, attempt)
    assert calls == [(source_attempt["lane_id"], "native-source-session",
                      source_attempt["model_requested"], resumed["workdir"], effort)]
    assert daemon._children == {}


@pytest.mark.parametrize("effort", [None, "high"])
@pytest.mark.parametrize("source_route", ["pin", "task"])
def test_resume_keeps_source_effort_when_policy_aliases_share_a_model_id(
        state_daemon, monkeypatch, effort, source_route):
    """C-12.4, C-6.2: preserve the source alias and pre-upgrade accepted retries."""
    daemon, harness = state_daemon
    daemon.policy["models"]["opus"]["effort"] = "low"
    alternate = {**daemon.policy["models"]["opus"]}
    alternate.pop("effort")
    if effort is not None:
        alternate["effort"] = effort
    daemon.policy["models"]["opus_alternate"] = alternate
    daemon.policy["chains"]["lookup"] = ["opus_alternate"] * len(daemon.policy["tiers"])
    policy_path = daemon.root / "policy.json"
    policy_path.write_text(json.dumps(daemon.policy))
    daemon.policy = load_policy(policy_path)
    lane = daemon.store.get_lane("codex-1")
    daemon.store.put_lane(replace(lane, lane_id="claude-1", provider="claude",
        account_key="claude:fixture", credential=Credential("claude", lane.home, "home")))
    daemon.desktop_prober = lambda: None
    register("claude", FakeAdapter)
    source_id, source_attempt = finished_source(daemon, harness, task="lookup",
        pinned_lane="claude-1", pinned_model="opus_alternate" if source_route == "pin" else None)
    assert json.loads(source_attempt["evidence_json"])["model_short"] == "opus_alternate"
    adapter = ClaudeAdapter()
    source_job = daemon.store.get_job(source_id)
    source_dir = daemon.root / "jobs" / source_id / "a1"
    fresh = adapter.build_launch(daemon._spec(source_job), source_attempt["attempt_id"],
        source_dir, daemon.store.get_lane("claude-1"), {}, alternate["id"], effort,
        source_dir / "stdout", None)
    # Simulate the digest an older daemon accepted: it resolved the provider
    # model ID to the first alias, even when the source selected the alternate.
    payload_digest = module.ids.payload_digest
    legacy_digests = []

    def capture_legacy_digest(prompt, **payload):
        legacy_digests.append(payload_digest(prompt, **{**payload, "pinned_model": "opus"}))
        return payload_digest(prompt, **payload)

    resume_args = protocol.SubmitArgs(**harness.submit_args(kind="resume", parent_job_id=source_id))
    with monkeypatch.context() as capture:
        capture.setattr(module.ids, "payload_digest", capture_legacy_digest)
        resumed_id = daemon.submit(resume_args)["job_id"]
    assert len(legacy_digests) == 1
    daemon.store.update_job(resumed_id, payload_digest=legacy_digests[0])
    retried = daemon.submit(resume_args)
    assert retried["job_id"] == resumed_id and retried["created"] is False
    daemon._admit()
    attempt = daemon.store.list_attempts(resumed_id)[0]
    launches = []

    class ObserveResume(FakeAdapter):
        def resume_launch(self, *args, **kwargs):
            launches.append(adapter.resume_launch(*args, **kwargs))
            raise AdapterError("stopped after constructing native launch")

    monkeypatch.setattr(module, "get_adapter", lambda _: ObserveResume())
    Daemon._launch(daemon, attempt)
    assert len(launches) == 1
    resumed = launches[0]
    for launch in (fresh, resumed):
        argv = launch.argv
        if effort is None:
            assert "--effort" not in argv
        else:
            assert argv[argv.index("--effort") + 1] == effort
        assert argv.count("--settings") == 1
        settings = json.loads(argv[argv.index("--settings") + 1])
        assert settings["env"].get("CLAUDE_CODE_EFFORT_LEVEL") == effort
    assert daemon.store.get_job(resumed_id)["pinned_model"] == "opus_alternate"
    assert_resume_pins_source_model_id(daemon, resumed_id)
    assert resumed.native_session_id == "native-source-session"
    assert daemon._children == {}


# Review r3/r4 of #310 (D-EFFORT-ENV1): keep a recorded alias that still names an entry
# at the source model ID. Otherwise, select a current entry by its ID.

#: A synthetic successor ID for `haiku`, so its old ID is left to another alias or to none.
NEXT_HAIKU_ID = "claude-haiku-9-9-synthetic"


def assert_resume_pins_source_model_id(daemon, job_id):
    """The round's invariant: an accepted resume pins a policy entry whose `id` is its
    source attempt's provider model ID, the identity its launch checks."""
    pinned = daemon.store.get_job(job_id)["pinned_model"]
    manifest = json.loads((daemon.root / "jobs" / job_id / "manifest.json").read_text())
    assert daemon.policy["models"][pinned]["id"] == manifest["resume"]["model_id"]


def launch_resume(daemon, monkeypatch, job_id):
    """Admit a resume and run `_launch` to the adapter's native continuation. What that
    call received, or [] when `_launch` refused before it (a `spawn_error`)."""
    daemon._admit()
    attempt = daemon.store.list_attempts(job_id)[0]
    calls = []

    class ObserveResume(FakeAdapter):
        def resume_launch(self, spec, aid, adir, lane, env, native, prompt, guard, model_id=None, effort=None):
            calls.append((lane.lane_id, native, model_id, effort))
            raise AdapterError("stopped after observing native launch")

        def build_launch(self, *args):
            raise AssertionError("a resume must not start a fresh provider session")

    with monkeypatch.context() as patch:
        patch.setattr(module, "get_adapter", lambda _: ObserveResume())
        Daemon._launch(daemon, attempt)
    assert daemon._children == {}
    return calls


def claude_lane(daemon, *, turn=False):
    lane = daemon.store.get_lane("codex-1")
    # C-26.2 excludes private config directories from conversation turns.
    credential = (Credential("claude", "NONEXISTENT_TURN_TOKEN", "env") if turn
                  else Credential("claude", lane.home, "home"))
    daemon.store.put_lane(replace(lane, lane_id="claude-1", provider="claude",
        account_key="claude:fixture", credential=credential, home=None if turn else lane.home))
    daemon.desktop_prober = lambda: None
    register("claude", FakeAdapter)


def reload_policy(daemon):
    """The daemon's policy as edited in memory, written and read back as the daemon reads it."""
    policy_path = daemon.root / "policy.json"
    policy_path.write_text(json.dumps(daemon.policy))
    daemon.policy = load_policy(policy_path)


@pytest.mark.parametrize("pin", ["nonexistent-legacy", "nonexistent-model-id", "nonexistent-unknown"])
def test_resume_only_is_refused_for_fresh_pins_and_omitted_from_choices(state_daemon, pin):
    daemon, harness = state_daemon
    daemon.policy["models"]["nonexistent-legacy"] = {
        "provider": "codex", "id": "nonexistent-model-id", "resume_only": True}
    daemon.policy["models"]["nonexistent-normal"] = {"provider": "codex", "id": "nonexistent-current-id"}
    daemon.policy["chains"]["lookup"][-1] = "nonexistent-normal"
    reload_policy(daemon)
    with pytest.raises(AdapterError) as raised:
        daemon.dispatch("submit", harness.submit_args(pinned_model=pin))
    error = raised.value
    assert error.code == 7 and daemon.store.list_jobs() == []
    # C-17.2: a prospective why answers for a fresh job, so it refuses the pin the same way.
    with pytest.raises(AdapterError) as why:
        daemon.dispatch("why", {"task": "build", "tier": "hard", "pinned_model": pin})
    assert (why.value.reason, protocol.refusal_text(why.value)) == (error.reason, protocol.refusal_text(error))
    if pin == "nonexistent-unknown":
        assert error.reason == "unknown-pinned-model"
        assert "nonexistent-normal" in str(error) and "nonexistent-legacy" not in str(error)
    else:
        reply = protocol.refuse("nonexistent-request", error).error
        assert "resume-only" in reply.message
        assert "nonexistent-normal" in reply.fix == error.fix


@pytest.mark.parametrize("rollover", [False, True], ids=["recorded-alias", "source-id"])
def test_resume_only_source_survives_a_transient_retry(state_daemon, monkeypatch, rollover):
    """C-11.11: only the source attempt can authorize the legacy pin, including on retry."""
    daemon, harness = state_daemon
    old_id = "nonexistent-legacy-id"
    daemon.policy["models"]["nonexistent-source"] = {"provider": "codex", "id": old_id}
    source, attempt = finished_source(daemon, harness, pinned_model="nonexistent-source")
    assert attempt["model_requested"] == old_id
    models = daemon.policy["models"]
    name = "nonexistent-source"
    if rollover:
        models[name]["id"] = "nonexistent-new-id"
        # A retired spelling can shadow the old id. Resuming and retrying
        # must stick to the id recorded on the attempt.
        daemon.policy["retired"][old_id] = name
        name = "nonexistent-legacy"
    models[name] = {"provider": "codex", "id": old_id, "effort": "high", "resume_only": True}
    reload_policy(daemon)
    assert module._resume_pin(daemon.policy, "nonexistent-source", old_id) == name
    resumed, first, adir = reserve(daemon, harness, kind="resume", parent_job_id=source)
    assert daemon.store.get_job(resumed)["pinned_model"] == name
    assert first["model_requested"] == old_id

    monkeypatch.setattr(FakeAdapter, "classify", lambda *_: Outcome(OutcomeClass.TRANSIENT, "fixture"))
    daemon._finalize(receipt_fixture(daemon, first, adir, rc=1))
    daemon.store.update_job(resumed, next_check_at=None)
    daemon._admit()
    _, retry = daemon.store.list_attempts(resumed)
    assert (retry["lane_id"], retry["model_requested"]) == (first["lane_id"], old_id)
    assert json.loads(retry["evidence_json"])["model_short"] == name
    with pytest.raises(AdapterError, match="resume-only"):
        daemon.dispatch("submit", harness.submit_args(pinned_model=name))


def assert_two_attempts(daemon, monkeypatch, job_id, expected, model_id):
    daemon._admit()
    first, = daemon.store.list_attempts(job_id)
    daemon._pending_launches.discard(first["attempt_id"])
    adir = daemon.root / "jobs" / job_id / "a1"
    adir.mkdir()
    monkeypatch.setattr(FakeAdapter, "classify", lambda *_: Outcome(OutcomeClass.TRANSIENT, "fixture"))
    daemon._finalize(receipt_fixture(daemon, first, adir, rc=1))
    daemon.store.update_job(job_id, next_check_at=None)
    daemon._admit()
    first, retry = daemon.store.list_attempts(job_id)
    for attempt in (first, retry):
        assert attempt["model_requested"] == model_id
        assert json.loads(attempt["evidence_json"])["model_short"] == expected


@pytest.mark.parametrize("entry", ["ordinary", "resume-only", "added-after-restart", "missing"])
def test_queued_resume_rebinds_by_id_on_restart_and_retry(state_daemon, monkeypatch, entry):
    daemon, harness = state_daemon
    old_id = "nonexistent-previous-id"
    name = "nonexistent-source"
    legacy = {"id": old_id, "provider": "codex"}
    daemon.policy["models"][name] = legacy
    reload_policy(daemon)
    source, _ = finished_source(daemon, harness, pinned_model=name)
    queued = resume_job(daemon, harness, source)
    daemon.close()

    policy = daemon.policy
    policy["models"][name] = {"id": "nonexistent-next-id", "provider": "codex"}
    policy["retired"][old_id] = name
    if entry in ("ordinary", "resume-only"):
        policy["models"]["nonexistent-legacy"] = {**legacy, "resume_only": entry == "resume-only"}
    (harness.root / "policy.json").write_text(json.dumps(policy))
    restarted = Daemon(harness.root)
    monkeypatch.setattr(restarted, "_launch", daemon._launch)
    try:
        assert restarted.store.get_job(queued)["pinned_model"] == name
        if entry == "missing":
            restarted._admit()
            assert restarted.store.list_attempts(queued) == []
            assert restarted.store.get_job(queued)["rc"] == 7
            notice = restarted.store.one("SELECT text FROM notices WHERE job_id=?", (queued,))["text"]
            assert old_id in notice and "resume_only" in notice
            return
        if entry == "added-after-restart":
            restarted.policy["models"]["nonexistent-legacy"] = {**legacy, "resume_only": True}
            reload_policy(restarted)
        assert_two_attempts(restarted, monkeypatch, queued, "nonexistent-legacy", old_id)
    finally:
        restarted.close()


@pytest.mark.parametrize("legacy_first", [True, False])
@pytest.mark.parametrize("continuation", [True, False])
def test_shared_id_pins_and_retries_prefer_the_ordinary_entry(
        state_daemon, monkeypatch, legacy_first, continuation):
    daemon, harness = state_daemon
    model_id = "nonexistent-shared-id"
    ordinary = {"id": model_id, "provider": "codex", "effort": "high"}
    legacy = {**ordinary, "resume_only": True, "effort": "low"}
    names = [("nonexistent-legacy", legacy), ("nonexistent-current", ordinary)]
    if continuation:
        daemon.policy["models"]["nonexistent-legacy"] = ordinary
        source, _ = finished_source(daemon, harness, pinned_model="nonexistent-legacy")
        del daemon.policy["models"]["nonexistent-legacy"]
    daemon.policy["models"].update(names if legacy_first else reversed(names))
    reload_policy(daemon)
    job_id = (resume_job(daemon, harness, source) if continuation else
              daemon.dispatch("submit", harness.submit_args(pinned_model=model_id))["job_id"])
    assert daemon.store.get_job(job_id)["pinned_model"] == "nonexistent-current"
    assert_two_attempts(daemon, monkeypatch, job_id, "nonexistent-current", model_id)


def test_fresh_retry_drops_a_resume_only_pair_and_routes_through_chain(state_daemon, monkeypatch):
    """C-4.5, C-11.11: the daemon's retry pin may expire while the job waits."""
    daemon, harness = state_daemon
    job_id, first, adir = reserve(daemon, harness, pinned_model=None, task="sweep", tier="standard")
    monkeypatch.setattr(FakeAdapter, "classify", lambda *_: Outcome(OutcomeClass.TRANSIENT, "fixture"))
    daemon._finalize(receipt_fixture(daemon, first, adir, rc=1))
    models = daemon.policy["models"]
    models["nonexistent-previous"] = {**models["terra"], "resume_only": True}
    models["terra"]["id"] = "nonexistent-next-id"
    reload_policy(daemon)
    job = daemon.store.get_job(job_id)
    assert first["model_requested"] == models["nonexistent-previous"]["id"]
    assert daemon._retry_pin(job)[2] is None
    daemon.store.update_job(job_id, next_check_at=None)
    daemon._admit()
    _, retry = daemon.store.list_attempts(job_id)
    assert retry["model_requested"] == "nonexistent-next-id"


@pytest.mark.parametrize("reason", ["approval", "uncertain"])
def test_person_hold_precedes_resume_identity_check(state_daemon, reason):
    """C-5.7: a probe may still be running, even if the model has disappeared."""
    daemon, harness = state_daemon
    source, _ = finished_source(daemon, harness)
    job_id = resume_job(daemon, harness, source)
    daemon.store.update_job(job_id, state="waiting", wait_reason=reason)
    (daemon.root / "jobs" / job_id / "manifest.json").unlink()
    daemon._admit()
    assert daemon.store.get_job(job_id)["state"] == "waiting"
    assert daemon._holds[job_id]["reason"] == reason
    assert not daemon.store.list_attempts(job_id)


def test_a_workspace_deferral_outlives_its_model_without_stopping_the_pass(state_daemon, monkeypatch):
    """C-6.8, C-11.11: until its retry a deferred resume keeps its wait and other jobs start,
    even when no policy entry holds its model any longer. The retry then refuses it."""
    daemon, harness = state_daemon
    name, old_id = "nonexistent-source", "nonexistent-previous-id"
    daemon.policy["models"][name] = {"provider": "codex", "id": old_id}
    reload_policy(daemon)
    source, _ = finished_source(daemon, harness, pinned_model=name)
    resumed, first, adir = reserve(daemon, harness, kind="resume", parent_job_id=source)
    monkeypatch.setattr(FakeAdapter, "classify", lambda *_: Outcome(OutcomeClass.TRANSIENT, "fixture"))
    daemon._finalize(receipt_fixture(daemon, first, adir, rc=1))
    with daemon.store.transaction("job.workspace_deferred", job_id=resumed) as tx:
        tx.execute("UPDATE jobs SET state='waiting',wait_reason='workspace',next_check_at=? WHERE job_id=?",
                   (after(20), resumed))
    daemon.policy["models"][name]["id"] = "nonexistent-next-id"
    reload_policy(daemon)
    other = daemon.dispatch("submit", harness.submit_args())["job_id"]
    daemon._admit()
    assert daemon.store.get_job(resumed)["state"] == "waiting"
    assert daemon._holds[resumed]["reason"] == "workspace"
    assert [attempt["state"] for attempt in daemon.store.list_attempts(other)] == ["reserved"]

    daemon.store.update_job(resumed, next_check_at=None)
    daemon._admit()
    job = daemon.store.get_job(resumed)
    assert (job["rc"], len(daemon.store.list_attempts(resumed))) == (7, 1)
    notice = daemon.store.one("SELECT text FROM notices WHERE job_id=?", (resumed,))["text"]
    assert old_id in notice


def queue_codex_turn(daemon, harness, value):
    service = daemon.conversations
    conversation, _ = service.store.create_conversation(
        provider="codex", workspace=str(harness.workdir), workspace_kind="in-place", origin="new",
        settings={"model": value, "permission": "read-only"})
    cid, mid = conversation["conversation_id"], str(uuid.uuid4())
    service.handle("message.submit", {"conversation_id": cid, "message_id": mid, "text": "fixture"}, None)
    service._dispatch()
    return cid, service.store.message(mid)["job_id"]


def test_queued_turn_demand_and_why_use_the_manifest_id(state_daemon):
    """C-23.16: clearing the account limit would leave this turn's model closed."""
    daemon, harness = state_daemon
    old = "nonexistent-previous-id"
    models = daemon.policy["models"]
    models["nonexistent-current"] = {"provider": "codex", "id": old}
    _, job_id = queue_codex_turn(daemon, harness, old)
    models["nonexistent-current"]["id"] = "nonexistent-next-id"
    models["nonexistent-legacy"] = {"provider": "codex", "id": old, "resume_only": True}
    reload_policy(daemon)
    for scope in ("account", old):
        daemon.store.put_closure(Closure("codex-1", scope, after(3600), ClosureReason.PROVIDER_LIMIT,
                                         ClockSource.REPORTED, "fixture"))
    why = daemon._why_job(daemon.store.get_job(job_id))
    assert why["decision_source"] == "evaluated-now"
    daemon._admit()
    demand, = daemon._reset_demand()
    assert (demand["verdict"], why["decision"]["evaluations"][0]["model_id"]) == ("no-codex-demand", old)
    assert daemon.store.get_job(job_id)["pinned_model"] == "nonexistent-current"


def test_queued_turn_short_key_cannot_authorize_resume_only(state_daemon):
    daemon, harness = state_daemon
    key = "nonexistent-current"
    daemon.policy["models"][key] = {"provider": "codex", "id": "nonexistent-old-id"}
    _, job_id = queue_codex_turn(daemon, harness, key)
    daemon.policy["models"][key].update(id="nonexistent-legacy-id", resume_only=True)
    reload_policy(daemon)
    with pytest.raises(AdapterError) as refused:
        daemon._admission_model(daemon.store.get_job(job_id))
    assert refused.value.reason == "resume-only-model"
    daemon._admit()
    assert not daemon.store.list_attempts(job_id)
    assert daemon.store.get_job(job_id)["rc"] == 7


def test_queued_turn_missing_model_waits_then_recovers(state_daemon):
    daemon, harness = state_daemon
    key, old = "nonexistent-current", "nonexistent-previous-id"
    daemon.policy["models"][key] = {"provider": "codex", "id": old}
    _, job_id = queue_codex_turn(daemon, harness, old)
    del daemon.policy["models"][key]
    reload_policy(daemon)
    daemon._admit()
    job = daemon.store.get_job(job_id)
    assert (job["state"], job["wait_reason"]) == ("waiting", "route")
    assert job["next_check_at"] and not daemon.store.list_attempts(job_id)
    daemon._admit()
    assert daemon.store.get_job(job_id)["next_check_at"] == job["next_check_at"]
    daemon.policy["models"][key] = {"provider": "codex", "id": old}
    reload_policy(daemon)
    daemon.store.update_job(job_id, next_check_at=None)
    daemon._admit()
    attempt, = daemon.store.list_attempts(job_id)
    assert attempt["model_requested"] == old


@pytest.mark.parametrize("kind", ["resume", "revive"])
@pytest.mark.parametrize("damage", ["io", "missing", "malformed", "array", "directory"])
@pytest.mark.parametrize("demand", [False, True])
def test_unreadable_manifest_does_not_stop_other_jobs(state_daemon, monkeypatch, kind, demand, damage):
    """C-6.12, C-23.16: EIO is local to this continuation in both scans."""
    daemon, harness = state_daemon
    if kind == "resume":
        source, _ = finished_source(daemon, harness)
        bad = resume_job(daemon, harness, source)
    else:
        bad = daemon.dispatch("submit", harness.submit_args(kind=kind, caller_session="nonexistent-session"))["job_id"]
    good = daemon.dispatch("submit", harness.submit_args())["job_id"]
    manifest = daemon.root / "jobs" / bad / "manifest.json"
    read = daemon._read_json

    def unreadable(path):
        if path == manifest:
            raise OSError(5, "synthetic I/O error")
        return read(path)

    if damage == "io":
        monkeypatch.setattr(daemon, "_read_json", unreadable)
    elif damage in ("missing", "directory"):
        manifest.unlink()
        if damage == "directory":
            manifest.mkdir()
    else:
        manifest.write_text("[" if damage == "malformed" else "[]")
    if demand:
        for job_id in (bad, good):
            daemon.store.update_job(job_id, state="waiting", wait_reason="capacity")
            daemon._holds[job_id] = {"reason": "no-slot"}
            daemon._capacity_waits[job_id] = {"lane_wait": True, "label": "no-slot"}
        assert [row["job_id"] for row in daemon._reset_demand()] == [good]
        assert daemon.store.get_job(bad)["state"] == "waiting"  # read-only scan
    else:
        daemon._admit()
        assert daemon.store.get_job(bad)["state"] == "failed"
        notice = daemon.store.one("SELECT text FROM notices WHERE job_id=?", (bad,))["text"]
        assert "manifest" in notice and "could not be read" in notice
        assert daemon.store.list_attempts(good)


def test_replay_precedes_resume_only_refusal_but_admission_checks_again(state_daemon):
    daemon, harness = state_daemon
    name = "nonexistent-legacy"
    daemon.policy["models"][name] = {"provider": "codex", "id": "nonexistent-id"}
    reload_policy(daemon)
    args = harness.submit_args(pinned_model=name)
    job_id = daemon.dispatch("submit", args)["job_id"]
    daemon.policy["models"][name]["resume_only"] = True
    reload_policy(daemon)
    daemon.policy_digest = daemon.policy["_policy_hash"]
    replay = daemon.dispatch("submit", args)
    assert replay["job_id"] == job_id and not replay["created"]
    with pytest.raises(protocol.ProtocolError) as conflict:
        daemon.dispatch("submit", {**args, "tier": "hard"})
    assert conflict.value.reason == "different-payload"
    daemon._admit()
    assert daemon.store.get_job(job_id)["rc"] == 7 and not daemon.store.list_attempts(job_id)


@pytest.mark.parametrize("kind", ["handoff", "gate-review", "revive", "batch"])
def test_fresh_routes_refuse_a_resume_only_pin(state_daemon, monkeypatch, kind):
    from subfleet.sessions import revive

    daemon, harness = state_daemon
    daemon.policy["models"]["nonexistent-legacy"] = {
        "id": "nonexistent-id", "provider": "codex", "resume_only": True}
    extra = {}
    if kind == "gate-review":
        extra.update(isolated_review=True, review_root=str(harness.workdir), round_lease="gate:nonexistent:round:1")
    elif kind == "revive":
        monkeypatch.setattr(revive, "store_metadata", lambda _: {"model": "nonexistent-other-id"})
        extra.update(caller_session="nonexistent-session")
    elif kind == "batch":
        kind = "dispatch"
        extra["batch"] = {"id": "nonexistent-batch", "label": "nonexistent-item", "index": 1, "size": 1}
    with pytest.raises(AdapterError) as error:
        daemon.dispatch("submit", harness.submit_args(kind=kind, pinned_model="nonexistent-id", **extra))
    assert error.value.reason == "resume-only-model" and not daemon.store.list_jobs()


@pytest.mark.parametrize("pin", ["nonexistent-legacy", "nonexistent-old-id"])
def test_revive_runs_on_verified_session_model_even_when_retired(state_daemon, monkeypatch, pin):
    from subfleet.sessions import revive

    daemon, harness = state_daemon
    old_id = "nonexistent-old-id"
    name = "nonexistent-legacy"
    daemon.policy["models"][name] = {"provider": "codex", "id": old_id, "resume_only": True}
    daemon.policy["retired"][old_id] = "astra"
    reload_policy(daemon)
    measured_lane(daemon)
    monkeypatch.setattr(revive, "store_metadata", lambda _: {"model": old_id})
    monkeypatch.setattr(daemon, "_prepare_route", lambda *_: ({("codex-1", name)}, daemon._desktop_identity()))
    job_id = daemon.dispatch("submit", harness.submit_args(kind="revive", caller_session="nonexistent-session",
                                                          pinned_model=pin))["job_id"]
    assert launch_resume(daemon, monkeypatch, job_id) == [("codex-1", "nonexistent-session", old_id, None)]


@pytest.mark.parametrize("recorded", ["nonexistent-old-id[1m]", "nonexistent-legacy", "nonexistent-retired"])
def test_revive_resolves_recorded_spelling_and_retries_by_id(state_daemon, monkeypatch, recorded):
    """C-23.39: a catalog value, short name or retired-only ID selects a durable ID."""
    from subfleet.sessions import revive

    daemon, harness = state_daemon
    models = daemon.policy["models"]
    models["nonexistent-legacy"] = {"provider": "codex", "id": "nonexistent-old-id", "resume_only": True}
    daemon.policy["retired"].update({"nonexistent-old-id": "astra", "nonexistent-retired": "astra"})
    reload_policy(daemon)
    expected = "astra" if recorded == "nonexistent-retired" else "nonexistent-legacy"
    monkeypatch.setattr(revive, "recorded_model", lambda _: recorded)
    monkeypatch.setattr(daemon, "_prepare_route", lambda *_: ({("codex-1", expected)}, daemon._desktop_identity()))
    measured_lane(daemon)
    result = daemon.dispatch("submit", harness.submit_args(kind="revive", caller_session="nonexistent-session",
                                                          pinned_model=recorded, max_attempts=2))
    job_id = result["job_id"]
    assert daemon.store.get_job(job_id)["pinned_model"] == expected
    if recorded == "nonexistent-retired":
        assert result["revive_model"] == expected and "retired" in result["revive_reason"]
    assert_two_attempts(daemon, monkeypatch, job_id, expected, models[expected]["id"])


def test_queued_revive_follows_retirement_after_submit(state_daemon, monkeypatch):
    """C-23.39: a queued revive can outlive the entry holding its recorded ID."""
    from subfleet.sessions import revive

    daemon, harness = state_daemon
    old = "nonexistent-previous-id"
    daemon.policy["models"]["nonexistent-previous"] = {"provider": "codex", "id": old}
    monkeypatch.setattr(revive, "recorded_model", lambda _: old)
    job_id = daemon.dispatch("submit", harness.submit_args(kind="revive", caller_session="nonexistent-session",
                                                          pinned_model=old))["job_id"]
    del daemon.policy["models"]["nonexistent-previous"]
    daemon.policy["retired"][old] = "astra"
    reload_policy(daemon)
    measured_lane(daemon)
    monkeypatch.setattr(daemon, "_prepare_route", lambda *_: ({("codex-1", "astra")}, daemon._desktop_identity()))
    current = daemon.policy["models"]["astra"]
    assert launch_resume(daemon, monkeypatch, job_id) == [
        ("codex-1", "nonexistent-session", current["id"], current.get("effort"))]


@pytest.mark.parametrize("unreadable", [None, OSError("synthetic I/O error")])
def test_revive_reports_unreadable_model_and_actual_route(state_daemon, monkeypatch, unreadable):
    """C-23.39: report the daemon's route even on a repeated request."""
    from subfleet.sessions import revive

    daemon, harness = state_daemon
    def read(_):
        if unreadable:
            raise unreadable
        return None

    monkeypatch.setattr(revive, "recorded_model", read)
    daemon.policy["retired"]["nonexistent-old-id"] = "astra"
    args = harness.submit_args(kind="revive", caller_session="nonexistent-session",
                               pinned_model="nonexistent-old-id[1m]")
    for created in (True, False):
        result = daemon.dispatch("submit", args)
        assert result["created"] == created
        assert daemon.store.get_job(result["job_id"])["pinned_model"] == result["revive_model"] == "astra"
        assert "could not be read" in result["revive_reason"] and "astra" in result["revive_reason"]


@pytest.mark.parametrize("suffix", ["", "[1m]"])
@pytest.mark.parametrize("case", ["held", "ordinary", "alias-only", "new", "queued-held", "queued-retired"])
def test_turn_launch_matches_accounted_model(state_daemon, suffix, case):
    """C-11.11, C-26.8: reserve the same ID that Claude receives, even across retirement."""
    daemon, harness = state_daemon
    claude_lane(daemon, turn=True)
    measured_lane(daemon, "claude-1")
    service = daemon.conversations
    old, current = "nonexistent-old-id", "nonexistent-current-id"
    models = daemon.policy["models"]
    queued = case.startswith("queued-")
    models["nonexistent-current"] = {"provider": "claude", "id": old if queued else current}
    if not queued and case != "alias-only":
        models["nonexistent-old"] = {"provider": "claude", "id": old, "resume_only": case != "ordinary"}
    daemon.policy["retired"][old] = "nonexistent-current"
    reload_policy(daemon)
    service._on_catalog("claude", "claude-1", [{"value": current + "[1m]", "model": current}])
    settings = {"model": old + suffix, "permission": "read-only"}
    args = dict(provider="claude", workspace=str(harness.workdir), settings=settings)
    if case == "new":
        result = service.handle("conversation.create", dict(args, request_id="nonexistent-create"), None)
        conversation = result["conversation"]
        assert conversation["settings"]["model"] == current + "[1m]"
    else:
        conversation, _ = service.store.create_conversation(**args, workspace_kind="in-place", origin="new")
    cid = conversation["conversation_id"]
    mid = str(uuid.uuid4())
    service.handle("message.submit", {"conversation_id": cid, "message_id": mid, "text": "fixture"}, None)
    service._dispatch()
    job = daemon.store.get_job(service.store.message(mid)["job_id"])
    if queued:
        daemon.policy["models"]["nonexistent-current"]["id"] = current
        if case == "queued-held":
            daemon.policy["models"]["nonexistent-old"] = {"provider": "claude", "id": old, "resume_only": True}
        reload_policy(daemon)
    daemon._admit()
    assert daemon.store.get_job(job["job_id"])["state"] == "running", daemon._holds
    attempt, = daemon.store.list_attempts(job["job_id"])
    short = "nonexistent-current" if case in ("alias-only", "new", "queued-retired") else "nonexistent-old"
    assert json.loads(attempt["evidence_json"])["model_short"] == short
    if not queued:
        assert job["pinned_model"] == short
    lane = daemon.store.get_lane(attempt["lane_id"])
    launch = service.launch(job, attempt, lane, {}, harness.root / "nonexistent-attempt", attempt["model_requested"])
    requested = launch.argv[launch.argv.index("--model") + 1]
    assert requested.removesuffix("[1m]") == attempt["model_requested"] == daemon.policy["models"][short]["id"]
    assert service.store.conversation(cid)["settings"]["model"] == requested
    if case == "queued-retired":
        assert launch.notes["routed_model"] == current + "[1m]"
    events = service.store.query("SELECT data_json FROM events WHERE kind='conversation.model_changed'")
    assert [json.loads(row["data_json"]) for row in events] == (
        [{"from": old + suffix, "to": requested, "reason": "retired"}]
        if case in ("alias-only", "queued-retired") else [])


def test_prequeued_codex_turn_migrates_retired_model_once(state_daemon):
    daemon, harness = state_daemon
    old, current = "nonexistent-old-id", "nonexistent-current-id"
    key = "nonexistent-current"
    daemon.policy["models"][key] = {"provider": "codex", "id": old}
    cid, job_id = queue_codex_turn(daemon, harness, old)
    daemon.policy["models"][key]["id"] = current
    daemon.policy["retired"][old] = key
    reload_policy(daemon)
    daemon._admit()
    attempt, = daemon.store.list_attempts(job_id)
    service = daemon.conversations
    guard = SimpleNamespace(override="hooks={nonexistent}", executable="nonexistent-codex", hooks_hash="unused")
    launch = service.launch(daemon.store.get_job(job_id), attempt, daemon.store.get_lane(attempt["lane_id"]),
                            {}, harness.root / "nonexistent-attempt", attempt["model_requested"], guard)
    assert launch.notes["model_id"] == current
    assert service.store.conversation(cid)["settings"]["model"] == current
    event, = service.store.query("SELECT data_json FROM events WHERE kind='conversation.model_changed'")
    assert json.loads(event["data_json"]) == {"from": old, "to": current, "reason": "retired"}


def test_revive_reports_explicit_retired_substitution(state_daemon, monkeypatch):
    from subfleet.sessions import revive

    daemon, harness = state_daemon
    old, key = "nonexistent-old-id", "nonexistent-current"
    daemon.policy["models"][key] = {"provider": "codex", "id": "nonexistent-current-id"}
    daemon.policy["retired"][old] = key
    monkeypatch.setattr(revive, "recorded_model", lambda _: daemon.policy["models"]["astra"]["id"])
    pin = old + "[1m]"
    args = harness.submit_args(kind="revive", caller_session="nonexistent-session", pinned_model=pin)
    for created in (True, False):
        result = daemon.dispatch("submit", args)
        assert result["created"] == created
        assert daemon.store.get_job(result["job_id"])["pinned_model"] == result["revive_model"] == key
        assert pin in result["revive_reason"] and key in result["revive_reason"]


def test_unpinned_revive_checks_daemon_evidence_before_task_fallback(state_daemon, monkeypatch):
    from subfleet.sessions import revive

    daemon, harness = state_daemon
    old, key = "nonexistent-old-id", "nonexistent-legacy"
    daemon.policy["models"][key] = {"provider": "codex", "id": old, "resume_only": True}
    daemon.policy["retired"][old] = "astra"
    monkeypatch.setattr(revive, "recorded_model", lambda _: old + "[1m]")
    args = harness.submit_args(kind="revive", caller_session="nonexistent-session", pinned_model=None,
                               task="build", tier="standard")
    result = daemon.dispatch("submit", args)
    job = daemon.store.get_job(result["job_id"])
    assert job["pinned_model"] == key
    assert result["revive_model"] == key and "recorded" in result["revive_reason"]
    assert daemon._admission_model(job)["continuation_id"] == old
    monkeypatch.setattr(revive, "recorded_model", lambda _: None)
    replay = daemon.dispatch("submit", args)
    assert not replay["created"] and replay["revive_model"] == key


@pytest.mark.parametrize("kind", ["resume", "conversation"])
def test_doctor_checks_recorded_ids_against_root_policy(state_daemon, kind):
    """C-11.11: only an unrouted ID warns, and the fix works with any policy key."""
    from subfleet import doctor

    daemon, harness = state_daemon
    policy = daemon.policy
    old = "nonexistent-previous-id"
    if kind == "resume":
        policy["models"]["nonexistent-source"] = {"provider": "codex", "id": old}
        source, _ = finished_source(daemon, harness, pinned_model="nonexistent-source")
        identifier = resume_job(daemon, harness, source)
        del policy["models"]["nonexistent-source"]
    else:
        item, _ = daemon.conversations.store.create_conversation(
            provider="codex", workspace=str(harness.workdir), workspace_kind="in-place", origin="new",
            settings={"model": old + "[1m]", "permission": "read-only"})
        identifier = item["conversation_id"]
    reload_policy(daemon)
    result = doctor.check_continuation_models(daemon.root)
    assert result["status"] == doctor.WARN and doctor.exit_code([result]) == 0
    assert old in result["detail"] and identifier in result["detail"]
    assert "resume_only" in result["fix"] and "policy.json" in result["fix"]
    daemon.policy["retired"][old] = "astra"
    reload_policy(daemon)
    result = doctor.check_continuation_models(daemon.root)
    assert result["status"] == (doctor.WARN if kind == "resume" else doctor.PASS)
    if kind == "resume":
        assert identifier in result["detail"] and old in result["detail"]
    del daemon.policy["retired"][old]
    daemon.policy["models"]["nonexistent-held"] = {"id": old, "provider": "codex", "resume_only": True}
    reload_policy(daemon)
    assert doctor.check_continuation_models(daemon.root)["status"] == doctor.PASS


def test_revive_non_string_pin_is_a_controlled_refusal(state_daemon):
    daemon, harness = state_daemon
    with pytest.raises(AdapterError) as exc:
        daemon.dispatch("submit", harness.submit_args(kind="revive", caller_session="nonexistent-session",
                                                       pinned_model=42))
    assert (exc.value.code, exc.value.reason) == (7, "unknown-pinned-model")
    assert not daemon.store.list_jobs()


def test_implicit_submit_lane_requires_an_ordinary_model(state_daemon):
    daemon, harness = state_daemon
    daemon.policy["models"] = {
        "nonexistent-legacy": {"provider": "codex", "id": "nonexistent-id", "resume_only": True}}
    args = harness.submit_args(pinned_model=None, pinned_lane="codex-1")
    with pytest.raises(protocol.ProtocolError, match="no model for provider codex"):
        daemon.dispatch("submit", args)
    assert not daemon.store.list_jobs()


@pytest.mark.parametrize("model_short", ["Astra", "astra-v1-only-name", None, "astra", "gpt-6-astra"])
def test_c23_32_imported_resume_runs_at_its_source_model_id_whatever_v1_named_it(
        state_daemon, monkeypatch, model_short):
    """C-12.4, C-23.32 (review r3 of #310, P1): the importer records v1's own name for the
    requested model, which it resolved without case and by scope. A name that is no current
    key, retired alias or ID resumes as before the alias was kept: on the source's lane, at
    its provider model ID. `None`, the alias and the ID are controls. The imported row is
    read, never rewritten."""
    daemon, harness = state_daemon
    source_id, attempt = finished_source(daemon, harness)
    evidence = json.dumps({"imported": True, "imported_external": False, "model_short": model_short,
                           "v1_class": None, "v1_lane": "codex-a",
                           "v1_meta": "/legacy/runs/20260905-111855-astra/meta.json", "salvage_refs": []},
                          sort_keys=True)
    daemon.store.update_attempt(attempt["attempt_id"], evidence_json=evidence)
    source_attempt = daemon.store.get_attempt(attempt["attempt_id"])
    assert source_attempt["model_requested"] == "gpt-6-astra"
    resumed_id = resume_job(daemon, harness, source_id)
    assert daemon.store.get_attempt(attempt["attempt_id"]) == source_attempt
    resumed = daemon.store.get_job(resumed_id)
    assert (resumed["pinned_lane"], resumed["pinned_model"]) == (source_attempt["lane_id"], "astra")
    assert_resume_pins_source_model_id(daemon, resumed_id)
    assert launch_resume(daemon, monkeypatch, resumed_id) == [
        (source_attempt["lane_id"], "native-source-session", "gpt-6-astra",
         daemon.policy["models"]["astra"].get("effort"))]
    assert daemon.store.get_attempt(attempt["attempt_id"]) == source_attempt
    assert source_attempt["evidence_json"] == evidence


def test_imported_resume_pins_source_id_when_a_current_key_shadows_it(state_daemon, monkeypatch):
    """C-12.4, C-23.32: a current key spelled like the source ID can point to a different model."""
    daemon, harness = state_daemon
    source_id, attempt = finished_source(daemon, harness)
    evidence = json.dumps({"imported": True, "imported_external": False,
                           "model_short": "astra-v1-only-name", "v1_class": None, "v1_lane": "codex-a",
                           "v1_meta": "/legacy/runs/20260905-111855-astra/meta.json", "salvage_refs": []},
                          sort_keys=True)
    daemon.store.update_attempt(attempt["attempt_id"], evidence_json=evidence)
    source_attempt = daemon.store.get_attempt(attempt["attempt_id"])
    old_id = source_attempt["model_requested"]
    models = daemon.policy["models"]
    models[old_id] = {**models["astra"], "id": "gpt-6-astra-synthetic", "effort": "low"}
    reload_policy(daemon)

    resumed_id = resume_job(daemon, harness, source_id)
    assert daemon.store.get_attempt(attempt["attempt_id"]) == source_attempt
    launched = launch_resume(daemon, monkeypatch, resumed_id)
    assert (daemon.store.get_job(resumed_id)["pinned_model"], launched) == ("astra", [
        (source_attempt["lane_id"], "native-source-session", old_id,
         daemon.policy["models"]["astra"].get("effort"))])
    assert_resume_pins_source_model_id(daemon, resumed_id)
    assert daemon.store.get_attempt(attempt["attempt_id"]) == source_attempt


@pytest.mark.parametrize("change", ["id-rollover", "alias-removed", "alias-retired", "id-rollover-retired-shadow"])
def test_resume_after_a_policy_change_pins_an_entry_at_its_source_model_id(state_daemon, monkeypatch, change):
    """C-12.4: after an ID rollover or alias removal, the first current entry at the
    source ID supplies the launch effort, even when a retired alias shadows that ID.
    The recorded alias can itself be retired while still resolving to the source ID."""
    daemon, harness = state_daemon
    models = daemon.policy["models"]
    models["opus"]["effort"] = "low"
    models["opus_alternate"] = {**models["opus"], "effort": "high"}
    reload_policy(daemon)
    claude_lane(daemon)
    rollover = change.startswith("id-rollover")
    source_model = "haiku" if rollover else "opus_alternate"
    source_id, source_attempt = finished_source(daemon, harness, pinned_lane="claude-1", pinned_model=source_model)
    old_id = source_attempt["model_requested"]
    assert json.loads(source_attempt["evidence_json"])["model_short"] == source_model
    models = daemon.policy["models"]
    if rollover:
        models["haiku_legacy"] = {**models["haiku"]}
        models["haiku"] = {**models["haiku"], "id": NEXT_HAIKU_ID, "effort": "high"}
        if change == "id-rollover-retired-shadow":
            daemon.policy["retired"][old_id] = "haiku"
            models["haiku_legacy"]["effort"] = "medium"
            models["haiku_alternate"] = {**models["haiku_legacy"], "effort": "low"}
        expected = "haiku_legacy"
    else:
        del models["opus_alternate"]
        if change == "alias-retired":
            daemon.policy.setdefault("retired", {})["opus_alternate"] = "opus"
        expected = "opus"
    reload_policy(daemon)
    resumed_id = resume_job(daemon, harness, source_id)
    # The launch first: before this round an ID rollover was accepted, then refused here.
    launched = launch_resume(daemon, monkeypatch, resumed_id)
    assert (daemon.store.get_job(resumed_id)["pinned_model"], launched) == (expected, [
        ("claude-1", "native-source-session", old_id, daemon.policy["models"][expected].get("effort"))])
    assert_resume_pins_source_model_id(daemon, resumed_id)


@pytest.mark.parametrize("retired_shadow", [False, True], ids=["no-alias", "retired-shadow"])
def test_resume_is_refused_when_no_entry_holds_its_source_model_id(
        state_daemon, retired_shadow):
    """C-12.4, C-25.7: refuse before creation and name the exact repair on the wire."""
    daemon, harness = state_daemon
    claude_lane(daemon)
    source_id, source_attempt = finished_source(daemon, harness, pinned_lane="claude-1", pinned_model="haiku")
    old_id = source_attempt["model_requested"]
    daemon.policy["models"]["haiku"]["id"] = NEXT_HAIKU_ID
    if retired_shadow:
        daemon.policy["retired"][old_id] = "haiku"
    reload_policy(daemon)
    with pytest.raises(AdapterError) as raised:
        resume_job(daemon, harness, source_id)
    refusal = raised.value
    assert type(refusal) is AdapterError
    assert (refusal.reason, refusal.code) == ("resume-identity-mismatch", 7)
    message, fix = protocol.refusal_text(refusal)
    assert old_id in message and "policy.json" not in message
    assert fix == refusal.fix and old_id in fix and "resume_only" in fix
    assert [job["job_id"] for job in daemon.store.list_jobs()] == [source_id]


@pytest.mark.parametrize("when", ["before-submit", "while-queued"])
def test_c12_resume_follows_its_lane_through_a_reenrolment(state_daemon, monkeypatch, when):
    """C-12.3, C-11.2 a re-enrolment binds the same credential, and so the same native sessions, to a new
    lane id; a resume routed there by the pin's re-enrolment rule is launched there, not refused at spawn."""
    daemon, harness = state_daemon
    source_id, source_attempt = finished_source(daemon, harness, pinned_model="astra", pinned_lane="codex-1")

    def reenrol():
        daemon.store.update_lane("codex-1", enabled=0)
        daemon.store.put_lane(replace(daemon.store.get_lane("codex-1"), lane_id="codex-9", enabled=True))
    if when == "before-submit":
        reenrol()
    resumed_id = daemon.submit(protocol.SubmitArgs(**harness.submit_args(kind="resume", parent_job_id=source_id)))["job_id"]
    manifest = json.loads((daemon.root / "jobs" / resumed_id / "manifest.json").read_text())
    assert manifest["resume"]["lane_id"] == "codex-1"                # the request as recorded (its digest) is untouched
    if when == "while-queued":
        reenrol()
    daemon._admit()
    attempt = daemon.store.list_attempts(resumed_id)[0]
    assert attempt["lane_id"] == "codex-9"
    calls = []

    class ObserveResume(FakeAdapter):
        def resume_launch(self, spec, aid, adir, lane, env, native, prompt, guard, model_id=None, effort=None):
            calls.append((lane.lane_id, native))
            raise AdapterError("stopped after observing native launch")

    monkeypatch.setattr(module, "get_adapter", lambda _: ObserveResume())
    Daemon._launch(daemon, attempt)
    assert calls == [("codex-9", "native-source-session")]


def test_c12_a_resume_never_launches_on_an_unrelated_lane(state_daemon, monkeypatch):
    """C-12.3 the re-enrolment rule is the only way a resume leaves its recorded lane."""
    daemon, harness = state_daemon
    source_id, _ = finished_source(daemon, harness, pinned_model="astra", pinned_lane="codex-1")
    resumed_id = daemon.submit(protocol.SubmitArgs(**harness.submit_args(kind="resume", parent_job_id=source_id)))["job_id"]
    daemon.store.put_lane(replace(daemon.store.get_lane("codex-1"), lane_id="codex-7", home="/elsewhere",
                                  credential=Credential("codex", "/elsewhere", "home")))
    daemon._admit()
    assert not daemon._resume_lane("codex-1", daemon.store.get_lane("codex-7"))
    assert daemon._resume_lane("codex-1", daemon.store.get_lane("codex-1"))


def test_c13_resume_reuses_cancelled_source_allocated_worktree(state_daemon):
    """C-7.3, C-13.3 a cancelled job continues in its preserved execution workspace."""
    daemon, harness = state_daemon
    source_id, source_attempt = finished_source(daemon, harness, writable=True, cancelled=True)
    source = daemon.store.get_job(source_id)
    assert source["worktree"] != source["workdir"]
    resumed_id = daemon.submit(protocol.SubmitArgs(**harness.submit_args(kind="resume",
        parent_job_id=source_id)))["job_id"]
    resumed = daemon.store.get_job(resumed_id)
    assert resumed["workdir"] == source["worktree"]
    assert resumed["sandbox"] == "workspace-write" and resumed["in_place"]
    assert resumed["independent"] and resumed["cancel_requested_at"] is None
    daemon._admit()
    assert daemon.store.get_job(resumed_id)["worktree"] == source["worktree"]
    assert daemon.store.list_attempts(resumed_id)[0]["lane_id"] == source_attempt["lane_id"]


@pytest.mark.parametrize("writable,requested_sandbox", [(False, "workspace-write"), (True, "read-only")],
                         ids=["read-only-source", "workspace-write-source"])
def test_c12_resume_keeps_its_sources_sandbox_whatever_the_request_asks(
        state_daemon, monkeypatch, writable, requested_sandbox):
    """C-12.3: a Codex resume launches with the sandbox of its source job."""
    daemon, harness = state_daemon
    source_id, _ = finished_source(daemon, harness, writable=writable, pinned_model="astra", pinned_lane="codex-1")
    source = daemon.store.get_job(source_id)
    resumed_id = daemon.submit(protocol.SubmitArgs(**harness.submit_args(kind="resume",
        parent_job_id=source_id, sandbox=requested_sandbox)))["job_id"]
    assert daemon.store.get_job(resumed_id)["sandbox"] == source["sandbox"]

    daemon._admit()
    attempt = daemon.store.list_attempts(resumed_id)[0]
    sandboxes = []

    class ObserveResume(FakeAdapter):
        def resume_launch(self, spec, aid, adir, lane, env, native, prompt, guard, model_id=None, effort=None):
            sandboxes.append(spec.sandbox)
            raise AdapterError("stopped after observing native launch")

        def build_launch(self, *args):
            raise AssertionError("a resume must not start a fresh provider session")

    monkeypatch.setattr(module, "get_adapter", lambda _: ObserveResume())
    Daemon._launch(daemon, attempt)
    assert sandboxes == [Sandbox(source["sandbox"])]
    assert daemon._children == {}


def test_c13_4_resume_protects_source_worktree_from_retention(state_daemon):
    """C-13.4 continuation pins its source's allocated workspace while queued and after admission."""
    daemon, harness = state_daemon
    source_id, _ = finished_source(daemon, harness, writable=True)
    source = daemon.store.get_job(source_id)
    daemon.store.acknowledge_notices("fake-session", [row["notice_id"] for row in daemon.store.list_notices()])
    resumed_id = daemon.submit(protocol.SubmitArgs(**harness.submit_args(kind="resume",
        parent_job_id=source_id)))["job_id"]
    for state in ("queued", "running"):
        if state == "running":
            daemon._admit()
        assert daemon.store.get_job(resumed_id)["state"] == state
        report = maintenance(daemon.store, daemon.root, max_jobs=0, max_bytes=0)
        assert source_id in report["protected"]
        assert source_id not in report["pruned"]
        assert daemon.store.get_job(source_id)
        assert (daemon.root / "worktrees" / source_id).is_dir()
        assert daemon.store.get_job(resumed_id)["workdir"] == source["worktree"]


@pytest.mark.parametrize("defect", ["active", "no-session", "isolated"])
def test_c12_resume_refuses_source_without_valid_native_context(state_daemon, defect):
    """C-12.3, C-12.4, C-23.2 missing, active and isolated native contexts never become new sessions."""
    daemon, harness = state_daemon
    source_id, attempt = finished_source(daemon, harness)
    if defect == "active":
        # A fabricated row: a finished job is never running again, so its
        # notice (written when it finished) cannot match it (C-15.1 check off).
        harness.notice_check = False
        daemon.store.update_job(source_id, state="running")
    elif defect == "no-session":
        daemon.store.update_attempt(attempt["attempt_id"], native_session_id=None)
    else:
        daemon.store.update_job(source_id, isolated_review=1)
    with pytest.raises(AdapterError) as error:
        daemon.submit(protocol.SubmitArgs(**harness.submit_args(kind="resume", parent_job_id=source_id)))
    assert error.value.code == 7 and error.value.fix
    assert len(daemon.store.list_jobs()) == 1


def test_c6_2_resume_request_digest_binds_source_identity(state_daemon):
    """C-6.2 the same request id cannot resume a different source with an otherwise identical prompt."""
    daemon, harness = state_daemon
    first, _ = finished_source(daemon, harness)
    second, _ = finished_source(daemon, harness)
    args = protocol.SubmitArgs(**harness.submit_args(kind="resume", parent_job_id=first))
    original = daemon.submit(args)
    assert daemon.submit(args)["job_id"] == original["job_id"]
    with pytest.raises(protocol.ProtocolError, match="different payload"):
        daemon.submit(replace(args, parent_job_id=second))


@pytest.mark.parametrize("identity_source", ["stderr", "rollout", "conflict"])
def test_c23_32_legacy_resume_resolves_identity_without_rewriting_source(state_daemon, identity_source):
    """C-23.32 imported legacy Codex identity is recovered in memory and conflicting evidence is refused."""
    daemon, harness = state_daemon
    source_id, attempt = finished_source(daemon, harness)
    native = "01a07281-5833-72f1-b299-1537f2ae87d0"
    fields = {"native_session_id": None, "evidence_json": json.dumps({"imported": True})}
    stderr = daemon.root / "jobs" / source_id / "a1" / "stderr"
    if identity_source in ("stderr", "conflict"):
        stderr.write_text(f"session id: {native}\n")
    if identity_source in ("rollout", "conflict"):
        rollout_id = native if identity_source == "rollout" else "00000000-0000-4000-8000-000000000001"
        fields["transcript_path"] = f"/legacy/rollout-2026-09-05T11-18-55-{rollout_id}.jsonl"
    daemon.store.update_attempt(attempt["attempt_id"], **fields)
    original_attempt = daemon.store.get_attempt(attempt["attempt_id"])
    original_stderr = stderr.read_bytes()
    args = protocol.SubmitArgs(**harness.submit_args(kind="resume", parent_job_id=source_id))
    if identity_source == "conflict":
        with pytest.raises(AdapterError, match="no recorded native session"):
            daemon.submit(args)
    else:
        result = daemon.submit(args)
        manifest = json.loads((daemon.root / "jobs" / result["job_id"] / "manifest.json").read_text())
        assert manifest["resume"]["native_session_id"] == native
    assert daemon.store.get_attempt(attempt["attempt_id"]) == original_attempt
    assert stderr.read_bytes() == original_stderr


def measured_lane(daemon, lane_id="codex-1"):
    # Two lane slots must be available: otherwise the ordinary capacity limit
    # could mask a missing lock on the shared provider transcript.
    daemon.store.add_reading(Reading(lane_id, "account", "seven_day", .1,
                                    after(3600), ReadingLabel.PROVIDER, "fixture", utcnow()))


def resume_job(daemon, harness, source_id):
    return daemon.submit(protocol.SubmitArgs(**harness.submit_args(kind="resume",
        parent_job_id=source_id)))["job_id"]


def finish_reserved(daemon, job_id):
    attempt = daemon.store.list_attempts(job_id)[0]
    daemon._pending_launches.discard(attempt["attempt_id"])
    adir = daemon.root / "jobs" / job_id / "a1"
    adir.mkdir()
    daemon._finalize(receipt_fixture(daemon, attempt, adir))


def test_c12_readonly_resumes_serialize_one_native_transcript(state_daemon):
    """C-6.3, C-12.3, C-12.6 read-only resumes cannot overlap writes to the same native transcript."""
    daemon, harness = state_daemon
    measured_lane(daemon)
    source_id, source_attempt = finished_source(daemon, harness)
    first = resume_job(daemon, harness, source_id)
    second = resume_job(daemon, harness, source_id)
    daemon._admit()
    assert daemon.store.get_job(first)["state"] == "running"
    assert daemon.store.get_job(second)["state"] == "waiting"
    assert daemon.store.list_attempts(second) == []
    key = native_session_lease_key(source_attempt["lane_id"], "native-source-session")
    assert daemon.store.one("SELECT holder FROM leases WHERE lease_key=?", (key,))["holder"] == first
    finish_reserved(daemon, first)
    assert daemon.store.one("SELECT holder FROM leases WHERE lease_key=?", (key,)) is None
    daemon.store.update_job(second, next_check_at=None)
    daemon._admit()
    assert daemon.store.get_job(second)["state"] == "running"
    assert daemon.store.one("SELECT holder FROM leases WHERE lease_key=?", (key,))["holder"] == second


def test_c12_readonly_resumes_allow_distinct_native_sessions(state_daemon):
    """C-6.3, C-12.3 native-session leases preserve lane concurrency for distinct sessions."""
    daemon, harness = state_daemon
    measured_lane(daemon)
    first_source, _ = finished_source(daemon, harness)
    second_source, second_attempt = finished_source(daemon, harness)
    daemon.store.update_attempt(second_attempt["attempt_id"], native_session_id="different-native-session")
    jobs = [resume_job(daemon, harness, source) for source in (first_source, second_source)]
    daemon._admit()
    assert [daemon.store.get_job(job)["state"] for job in jobs] == ["running", "running"]
    assert len(daemon.store.query("SELECT * FROM leases WHERE lease_key LIKE 'native-session:%'")) == 2


def test_c5_7_quarantine_retains_native_session_lease(state_daemon):
    """C-5.7, C-12.6 uncontained native writers keep the transcript lease until quarantine resolution."""
    daemon, harness = state_daemon
    measured_lane(daemon)
    source_id, source_attempt = finished_source(daemon, harness)
    first = resume_job(daemon, harness, source_id)
    second = resume_job(daemon, harness, source_id)
    daemon._admit()
    attempt = daemon.store.list_attempts(first)[0]
    daemon._quarantine(attempt, Containment(marker_pids=frozenset({42099})), "fixture survivor")
    key = native_session_lease_key(source_attempt["lane_id"], "native-source-session")
    assert daemon.store.one("SELECT holder FROM leases WHERE lease_key=?", (key,))["holder"] == first
    daemon.store.update_job(second, next_check_at=None)
    daemon._admit()
    assert daemon.store.get_job(second)["state"] == "waiting"
    assert daemon.store.list_attempts(second) == []
    daemon._resolve_quarantine(attempt, protocol.KillArgs(first, confirm_dead=True))
    daemon.store.update_job(second, next_check_at=None)
    daemon._admit()
    assert daemon.store.get_job(second)["state"] == "running"


@pytest.mark.parametrize("first_kind", ["resume", "revive"])
@pytest.mark.parametrize("provider,model", [("codex", "astra"), ("claude", "haiku")])
def test_c12_resume_and_revive_share_native_session_lease(state_daemon, monkeypatch, first_kind, provider, model):
    """C-12.3/4, C-23.54 native revival and ordinary resume cannot continue one session concurrently."""
    daemon, harness = state_daemon
    lane_id = f"{provider}-1"
    if provider == "claude":
        lane = daemon.store.get_lane("codex-1")
        daemon.store.put_lane(replace(lane, lane_id=lane_id, provider="claude",
            account_key="claude:fixture", credential=Credential("claude", lane.home, "home")))
        daemon.desktop_prober = lambda: None
        register("claude", FakeAdapter)
    measured_lane(daemon, lane_id)
    source_id, _ = finished_source(daemon, harness, pinned_model=model, pinned_lane=lane_id)
    # Model successful same-pass probe preparation without spawning a guardian;
    # admission still evaluates the real scheduler and acquires real SQL leases.
    monkeypatch.setattr(daemon, "_prepare_route", lambda *_: ({(lane_id, model)}, daemon._desktop_identity()))
    jobs = []
    for kind in (first_kind, "revive" if first_kind == "resume" else "resume"):
        if kind == "resume":
            jobs.append(resume_job(daemon, harness, source_id))
        else:
            jobs.append(daemon.submit(protocol.SubmitArgs(**harness.submit_args(kind="revive",
                caller_session="native-source-session", pinned_model=model, pinned_lane=lane_id)))["job_id"])
    daemon._admit()
    assert daemon.store.get_job(jobs[0])["state"] == "running"
    assert daemon.store.get_job(jobs[1])["state"] == "waiting"
    assert daemon.store.list_attempts(jobs[1]) == []


def test_d635_resume_fence_is_released_with_the_job_insert(state_daemon):
    """d635 (review of a9a6cbf4): the resume's `retire:` fence on its source is
    released in the transaction that inserts the resume's job, so the source is
    then pinned only as a parent (C-8.4), not by a fence left behind."""
    daemon, harness = state_daemon
    source_id, _ = finished_source(daemon, harness)
    resumed_id = daemon.submit(protocol.SubmitArgs(**harness.submit_args(kind="resume",
        parent_job_id=source_id)))["job_id"]
    assert daemon.store.get_job(resumed_id)["parent_job_id"] == source_id
    assert not daemon.store.query("SELECT * FROM leases WHERE lease_key LIKE 'retire:%'")


def test_d635_resume_is_refused_while_retention_retires_the_source(state_daemon):
    """Astra design finding 9: a resume never reads a source retention is moving."""
    daemon, harness = state_daemon
    source_id, _ = finished_source(daemon, harness)
    assert daemon.store.acquire_lease(f"retire:{source_id}", f"retention:{source_id}")
    with pytest.raises(AdapterError, match="being archived by retention"):
        daemon.submit(protocol.SubmitArgs(**harness.submit_args(kind="resume", parent_job_id=source_id)))
    assert not daemon.store.query("SELECT * FROM jobs WHERE parent_job_id=?", (source_id,))
