"""Real daemon admission and finalization, with a local process in place of the macOS guardian."""
import hashlib
import json
from pathlib import Path
import subprocess
import sys

import pytest

from subfleet import alerts, protocol
from subfleet.adapters.agy import AgyAdapter
from subfleet.adapters.base import AdapterError
from subfleet.daemon import Daemon, utcnow
from tests.fake.test_state_contract import state_daemon
from tests.task_hold_support import attempts

BIN = Path(__file__).resolve().parents[1] / "bin/agy"
SECRET = "private-reading-question"
# The recorded reset times lie in the week of the recording; these stay in the future.
USAGE = (BIN.parents[1] / "fixtures/agy/usage.json").read_text().replace("2026-", "2098-").replace("2027-", "2099-")


@pytest.fixture
def native(state_daemon, monkeypatch):
    service, harness = state_daemon
    home = harness.root / "native"
    home.mkdir()
    (home / "usage.json").write_text(USAGE)
    monkeypatch.setenv("HOME", str(home))
    service.policy["models"]["neon"] = {"provider": "agy", "id": "gemini-4-neon-low"}
    service.policy["providers"]["agy"] = dict(binary=str(BIN), version="1.6.4",
                                               sha256=hashlib.sha256(BIN.read_bytes()).hexdigest())
    (harness.workdir / "inside.txt").write_text("canary-inside\n")
    original = AgyAdapter._run

    def run(self, *args):
        self.run = lambda argv, **kw: subprocess.run([sys.executable, "-I", *argv], **kw)
        return original(self, *args)

    def spawn(command, env, fd, root):
        argv = command[command.index("--") + 1:]
        assert SECRET not in repr(command)
        folder = Path(command[command.index("--cwd") + 1])
        wait = "import os,sys; assert os.read(int(sys.argv[1]),1)==b'1'; os.execv(sys.executable,sys.argv[2:])"
        with (folder.parent / "stdout").open("wb") as out, (folder.parent / "stderr").open("wb") as err:
            return subprocess.Popen([sys.executable, "-c", wait, str(fd), sys.executable, "-I", *argv],
                                    cwd=folder, env=env, pass_fds=(fd,), stdout=out, stderr=err), None

    monkeypatch.setattr(AgyAdapter, "_run", run)
    monkeypatch.setattr(service, "_spawn_guardian", spawn)
    service._enroll_lane(protocol.LanesArgs(action="enroll", credential="agy"))
    yield service, harness
    public = repr(service.store.query("SELECT * FROM events")) + repr(service.timers.snapshot())
    for path in harness.root.rglob("*"):
        if path.name.endswith(".log") or path.name in ("stderr", "launch.json", "status.json", "finalization.json"):
            public += path.read_text()
    assert SECRET not in public
    for name in ("example", "other"):
        assert name + chr(64) + "invalid.test" not in public


def submit(native, scenario="ok"):
    service, harness = native
    return service.dispatch("submit", harness.submit_args(SECRET + scenario, pinned_model="neon"))["job_id"]


def complete(native, key):
    service, harness = native
    service._admit()
    attempt, = attempts(service, key)
    Daemon._launch(service, attempt)
    child = service._children[attempt["attempt_id"]]
    directory = harness.root / "jobs" / key / "a1"
    assert child.wait(timeout=10) == 0, (directory / "stderr").read_text()
    receipt = dict(rc=0, signal=None, wall_s=.1, child_pid=child.pid, finished_at=utcnow())
    (directory / "exit.json").write_text(json.dumps(receipt))
    service._begin_finalizing(attempt, receipt)
    service._finalize(service.store.get_attempt(attempt["attempt_id"]))
    assert len(attempts(service, key)) == 1
    return service.store.get_job(key)["state"], (directory / "deliverable.md").read_bytes()


@pytest.mark.parametrize("scenario", ["ok", "deny-action", "omit-read", "notice-test", "quota-test", "switch-during"])
def test_answer(native, scenario):
    service, _ = native
    old = service.store.get_lane("agy-1").account_key
    result = complete(native, submit(native, scenario))
    if scenario in ("ok", "switch-during", "quota-test"):  # a limit notice closes the lane, but a proven answer stays
        assert result == ("succeeded", b"canary-inside\n")
        assert (old != service.store.get_lane("agy-1").account_key) == (scenario == "switch-during")
    else:
        assert result == ("failed", b"")
    if scenario in ("notice-test", "quota-test"):
        row, = service.store.list_closures("agy-1")
        if scenario == "notice-test":
            assert row["reason"] == "operator-hold"
            assert any(item["key"].startswith("agy-restriction") for item in
                       alerts.evaluate_conditions(service.timers.snapshot()))
        else:
            assert row["reason"] == "provider-limit"
        next_job = submit(native)
        service._admit()
        assert not attempts(service, next_job)


def test_switch_and_queue(native):
    service, _ = native
    a, b = submit(native), submit(native)
    service._admit()
    assert [r["job_id"] for r in attempts(service)] == [a]
    assert complete(native, a)[0] == "succeeded"
    (Path.home() / "switch").touch()
    assert complete(native, b)[0] == "succeeded"
    assert service.store.one("SELECT * FROM events WHERE kind='agy.account-changed'")


def test_usage_probe(native):
    service, _ = native
    lane = service.store.get_lane("agy-1")
    usage = Path.home() / "usage.json"
    usage.write_text("{}")
    assert service._execute_probe({}, lane, {}, "unused").cls.value == "unknown"
    usage.write_text((BIN.parents[1] / "fixtures/agy/usage-five-hours-full.json").read_text()
                     .replace("2026-", "2098-").replace("2027-", "2099-"))
    assert service._execute_probe({}, lane, {}, "unused").cls.value == "limited"
    assert service.store.list_closures("agy-1")[0]["until_at"].startswith("2098-")
    key = submit(native)
    service._admit()
    assert not attempts(service, key)
    usage.write_text(USAGE)
    service._execute_probe({}, lane, {}, "unused")
    assert complete(native, key)[0] == "succeeded"


def test_missing_policy(native):
    service, harness = native
    del service.policy["providers"]["agy"]
    with pytest.raises(AdapterError, match="binary.*version.*sha256"):
        submit(native)
    del service.policy["models"]["neon"]
    service.dispatch("submit", harness.submit_args())
    service._admit()
    assert attempts(service)[0]["lane_id"] == "codex-1"


@pytest.mark.parametrize("bad", ["hidden", "line", "count", "size", "prompt", "link"])
def test_early(native, bad):
    service, harness = native
    work = harness.workdir
    args = harness.submit_args(pinned_model="neon")
    if bad == "prompt":
        Path(args["prompt_path"]).write_bytes(b"a\n" * 801)
    elif bad == "hidden":
        (work / ".secret").touch()
    elif bad == "count":
        for i in range(200):
            (work / str(i)).touch()
    elif bad == "link":
        (work / "link").symlink_to(work / "inside.txt")
    else:
        (work / "bad").write_bytes(b"x" * (40001 if bad == "line" else 4000001))
    with pytest.raises(AdapterError):
        service.dispatch("submit", args)
    assert not service.store.list_jobs()


def test_unknown_waits(native):
    service, _ = native
    age_readings(service)
    (Path.home() / "usage.json").write_text("{}")
    key = submit(native)
    service._admit()
    service.timers.wait_agy()
    assert not attempts(service, key)
    assert service.store.get_job(key)["state"] == "waiting"


def test_missing_pins_status(native):
    service, _ = native
    del service.policy["providers"]["agy"]
    lane, = [row for row in service.timers.snapshot()["lanes"] if row["provider"] == "agy"]
    assert not lane["dispatchable"] and lane["verdict"] == "agy-settings"


def test_two_slots(native):
    service, _ = native
    service.policy["providers"]["agy"]["max_active_attempts"] = 2
    keys = [submit(native) for _ in range(3)]
    service._admit()
    assert [row["job_id"] for row in attempts(service)] == keys[:2]


def test_hold_survives_switch(native):
    from subfleet.contracts import Closure, ClosureReason, ClockSource
    service, _ = native
    lane = service.store.get_lane("agy-1")
    for reason in (ClosureReason.OPERATOR_HOLD, ClosureReason.PROVIDER_LIMIT):
        service.store.add_closure(Closure("agy-1", "account", "2098-01-01T00:00:00Z",
                                          reason, ClockSource.REPORTED, "fixture"))
    (Path.home() / "switch").touch()
    service._execute_probe({}, lane, {}, "unused")
    active, = service.store.list_closures("agy-1", active_at=utcnow())
    assert active["reason"] == "operator-hold"
    changed = service.store.one("SELECT * FROM events WHERE kind='agy.account-changed'")
    assert json.loads(changed["data_json"]) == {"old": lane.account_key,
                                               "new": service.store.get_lane("agy-1").account_key}
    assert len(service.store.query("SELECT * FROM readings WHERE lane_id='agy-1'")) == 2


def test_notice_stays_until_reset(native):
    service, _ = native
    assert complete(native, submit(native, "quota-test"))[0] == "succeeded"
    lane = service.store.get_lane("agy-1")
    service._execute_probe({}, lane, {}, "unused")
    assert service.store.list_closures("agy-1", active_at=utcnow())


def test_new_account_limit_before_launch(native):
    service, _ = native
    (Path.home() / "switch").touch()
    usage = (BIN.parents[1] / "fixtures/agy/usage.json").read_text()
    (Path.home() / "usage.json").write_text(usage.replace("0.75", "0.02").replace("2026-", "2098-"))
    age_readings(service)
    key = submit(native)
    service._admit()
    service.timers.wait_agy()
    assert not attempts(service, key)
    assert service.store.list_closures("agy-1", active_at=utcnow())[0]["until_at"].startswith("2098-")


def age_readings(service):
    with service.store.transaction("test.age") as tx:
        tx.execute("UPDATE readings SET observed_at='2026-01-01T00:00:00.000000Z' WHERE lane_id='agy-1'")


def test_usage_is_read_again_only_when_stale(native, monkeypatch):
    service, _ = native
    seen, original = [], AgyAdapter.probe_status
    monkeypatch.setattr(AgyAdapter, "probe_status", lambda self, *a: seen.append(1) or original(self, *a))
    first = submit(native)
    service._admit()
    assert len(attempts(service, first)) == 1 and not seen  # enrolling took one a moment ago
    assert complete(native, first)[0] == "succeeded"
    assert len(seen) == 1
    seen.clear()
    age_readings(service)
    service.policy["providers"]["agy"]["max_active_attempts"] = 2
    second = submit(native)
    service._admit()
    service.timers.wait_agy()
    service._admit()
    assert len(attempts(service, second)) == 1 and len(seen) == 1


@pytest.mark.parametrize("scenario", ["ok", "deny-action", "kill-test"])
def test_private_log(native, scenario):
    service, harness = native
    key = submit(native, scenario)
    if scenario == "kill-test":
        service._admit()
        attempt, = attempts(service, key)
        Daemon._launch(service, attempt)
        assert service._children[attempt["attempt_id"]].wait(timeout=10) == -9
    else:
        assert complete(native, key)[0] == ("succeeded" if scenario == "ok" else "failed")
    needle = b"example" + bytes([64]) + b"invalid.test"
    assert not [p.name for p in harness.root.rglob("*") if p.is_file() and needle in p.read_bytes()]


@pytest.mark.parametrize("reason", ["agy-signed-out", "agy-slow", "agy-version", "agy-command"])
def test_unready(native, monkeypatch, reason):
    from datetime import timedelta
    from subfleet.status_json import build_status

    service, _ = native
    lane = service.store.get_lane("agy-1")
    timers = service.timers
    now = timers.now()
    monkeypatch.setattr(timers, "now", lambda: now)

    def fail(*args):
        raise AdapterError("private", reason=reason)

    monkeypatch.setattr(AgyAdapter, "_account", fail)
    probe = service._adapter("agy").probe_status(lane, {})
    timers._persist(lane, probe)
    row, = build_status(timers.snapshot())["agy"]["lanes"]
    assert row["verdict"] == reason and not row["dispatchable"]

    def warnings():
        return [item for item in alerts.evaluate_conditions(timers.snapshot(), now=now)
                if item["key"].startswith("agy-usage:")]

    now += timedelta(seconds=600)
    assert not warnings()
    timers._persist(lane, probe)
    now += timedelta(seconds=1)
    assert reason in warnings()[0]["body"]
    assert "private" not in repr(warnings())


@pytest.mark.parametrize("other", [False, True])
def test_home_after_restart(native, other):
    service, harness = native
    if other:
        with service.store.transaction("test.home") as tx:
            tx.execute("UPDATE lanes SET home=? WHERE lane_id='agy-1'", (str(harness.workdir),))
    key = submit(native)
    service._admit()
    attempt, = attempts(service, key)
    Daemon._launch(service, attempt)
    assert service._children[attempt["attempt_id"]].wait(timeout=10) == 0
    assert service._saved_launch(attempt).env_add["HOME"] == str(Path.home())
    service._launches.clear()
    assert service._saved_launch(attempt).env_add["HOME"] == str(Path.home())


def test_unknown_switch_and_stale_writer(native):
    from subfleet.contracts import Closure, ClosureReason, ClockSource
    service, _ = native
    lane = service.store.get_lane("agy-1")
    service.store.add_closure(Closure("agy-1", "account", "2098-01-01T00:00:00Z",
                                      ClosureReason.PROVIDER_LIMIT, ClockSource.REPORTED, "agy-notice"))
    service.timers._persist(lane, dict(account_key="new", status="unknown"))
    assert not service.store.list_closures("agy-1", active_at=utcnow())
    service.timers._persist(lane, dict(account_key="stale", status="limited", limit_reached=True))
    assert service.store.get_lane("agy-1").account_key == "new"
    assert not service.store.list_closures("agy-1", active_at=utcnow())


def test_new_account_escapes_notice(native):
    service, _ = native
    assert complete(native, submit(native, "quota-test switch-during"))[0] == "succeeded"
    assert not service.store.list_closures("agy-1", active_at=utcnow())


@pytest.mark.parametrize("reported", [True, False])
def test_notice_time(native, monkeypatch, reported):
    from datetime import datetime
    service, _ = native
    reset = "2097-02-01T12:34:56Z" if reported else None
    monkeypatch.setattr(AgyAdapter, "probe_status", lambda *a: dict(
        status="unknown", readings=(), resets_at=reset))
    before = datetime.fromisoformat(utcnow()).timestamp()
    assert complete(native, submit(native, "quota-test"))[0] == "succeeded"
    closure, = service.store.list_closures("agy-1", active_at=utcnow())
    if reported:
        assert closure["until_at"] == reset and closure["clock_source"] == "reported"
    else:
        until = datetime.fromisoformat(closure["until_at"]).timestamp()
        assert before + 3600 <= until <= datetime.fromisoformat(utcnow()).timestamp() + 3600
        assert closure["clock_source"] == "guessed"


def test_usage_is_no_turn(native, monkeypatch):
    service, harness = native
    key = submit(native)
    lane = service.store.get_lane("agy-1")
    outcome = service._execute_probe({}, lane, {}, "unused")
    monkeypatch.setattr(service, "_record_answer", lambda *a: pytest.fail("usage counted as answer"))
    service._finish_probe(dict(job_id=key, lane_id="agy-1", model_id="neon",
                               holder="unused", directory=str(harness.root / "unused-probe")), outcome)
    assert not service.store.one("SELECT 1 FROM readings WHERE lane_id='agy-1' AND window='admission'")


def test_timer_skips_busy(native, monkeypatch):
    service, _ = native
    key = submit(native)
    service._admit()
    assert attempts(service, key)
    seen = []
    monkeypatch.setattr(AgyAdapter, "probe_status", lambda *a: seen.append(1) or {"status": "unknown"})
    service.timers.probe_cycle()
    service.timers.wait_agy()
    assert not seen


def test_stop_during_read(native, monkeypatch):
    import threading
    import time

    service, _ = native
    entered, release = threading.Event(), threading.Event()

    def hang(*args):
        entered.set()
        release.wait(5)
        return {"status": "unknown"}

    monkeypatch.setattr(AgyAdapter, "probe_status", hang)
    service.timers.request_agy(service.store.get_lane("agy-1"))
    try:
        assert entered.wait(2)
        started = time.monotonic()
        service.timers.stop()
        assert time.monotonic() - started < 1
    finally:
        release.set()
