from contextlib import contextmanager
from dataclasses import replace
import hashlib
import json
from pathlib import Path
import sys
import time
from types import SimpleNamespace

import pytest

from subfleet import daemon, protocol
from subfleet.adapters import registry
from subfleet.contracts import Credential
from subfleet.store import not_counted
from tests.fake.test_state_contract import state_daemon, receipt_fixture
from tests.fake.test_agy_end_to_end import native, BIN, submit, USAGE
from tests.fake_adapter import FakeAdapter


def hang(service):
    home = Path.home()
    (home / "hang").touch()
    service.agy.request()
    deadline = time.monotonic() + 4
    while not (home / "pid").exists():
        assert time.monotonic() < deadline
        time.sleep(.01)
    return service.agy.child


def test_changed_binary(native):
    service, _ = native
    key = submit(native)
    service._admit()
    attempt, = service.store.list_attempts(key)
    changed = Path.home() / "changed"
    changed.write_bytes(BIN.read_bytes() + b"\n")
    service.policy["agy"]["binary"] = str(changed)
    daemon.Daemon._launch(service, attempt)
    assert service.store.get_job(key)["state"] == "waiting"
    assert not_counted(service.store.get_attempt(attempt["attempt_id"])) == "reserved-no-launch"
    assert service.agy.pending.result(5) == "unknown"
    service._admit()
    assert len(service.store.list_attempts(key)) == 1


def test_reader_error(native, monkeypatch, caplog):
    service, _ = native

    def error(*args):
        raise RuntimeError("private details")

    monkeypatch.setattr(service, "_adapter", error)
    with pytest.raises(RuntimeError):
        service.agy.request().result(5)
    assert "RuntimeError" in caplog.text and "private details" not in caplog.text
    assert service.agy.request().result(5) is None


def test_post_job_read_does_not_block(native):
    service, harness = native
    key, second = submit(native, "quota-test"), submit(native)
    service._admit()
    attempt, = service.store.list_attempts(key)
    daemon.Daemon._launch(service, attempt)
    child = service._children[attempt["attempt_id"]]
    assert child.wait(timeout=5) == 0
    directory = harness.root / "jobs" / key / "a1"
    receipt = dict(rc=0, signal=None, wall_s=.1, child_pid=child.pid, finished_at=daemon.utcnow())
    (directory / "exit.json").write_text(json.dumps(receipt))
    service._begin_finalizing(attempt, receipt)
    marker = Path.home() / "hang"
    marker.touch()
    try:
        start = time.monotonic()
        service._finalize(service.store.get_attempt(attempt["attempt_id"]))
        assert time.monotonic() - start < 2
        assert service.store.list_closures("agy-1")[0]["source_event"] == "agy-notice"
        assert service.timers.metadata["agy-1"]["agy_unknown_since"]
        service._admit()
        assert not service.store.list_attempts(second)
    finally:
        marker.unlink()
    assert service.agy.pending.result(5) == "ok"


def trace(root, cap, blocked):
    root.mkdir()
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("HOME", str(root))
        patch.setattr(registry, "_factories", {})
        with contextmanager(state_daemon.__wrapped__)(root, patch) as (service, harness):
            lane = service.store.get_lane("codex-1")
            service.store.put_lane(replace(lane, lane_id="claude-1", provider="claude", account_key="claude:fake",
                                           credential=Credential("claude", lane.credential.ref, "home")))
            registry.register("claude", FakeAdapter)
            if cap == "provider":
                service.policy["providers"]["codex"]["max_active_attempts"] = 1
            elif cap:
                service.policy["caps"][cap] = 1
            if blocked:
                (root / "usage.json").write_text(USAGE)
                service.policy["agy"] = dict(binary=str(BIN), version="1.6.4",
                                             sha256=hashlib.sha256(BIN.read_bytes()).hexdigest())
                run = service.agy.run
                patch.setattr(service.agy, "run", lambda argv, **kw: run([sys.executable, "-I", *argv], **kw))
                service._enroll_lane(protocol.LanesArgs(action="enroll", credential="agy"))
                child = hang(service)
                assert not service.store.one("SELECT 1 FROM leases WHERE lease_key LIKE 'lane:agy-%'")
            else:
                if hasattr(service, "agy"):
                    service.agy.start()
                    assert service.agy.thread is None
            calls = []
            for name in ("submit", "_admit", "_launch_attempt", "_begin_finalizing", "_finalize", "close"):
                method = getattr(service, name)

                def record(*a, method=method, name=name, **kw):
                    calls.append(name)
                    return method(*a, **kw)

                patch.setattr(service, name, record)
            patch.setattr(service, "_spawn_guardian", lambda *a: (SimpleNamespace(pid=98765432, poll=lambda: None), None))
            jobs = [service.dispatch("submit", harness.submit_args(pinned_model=model))["job_id"]
                    for model in ("astra", "haiku", "astra")]
            rows = []
            while len(rows) < len(jobs):
                if rows:
                    with service.store.transaction("test.recheck") as tx:
                        tx.execute("UPDATE jobs SET next_check_at=NULL WHERE state='waiting'")
                service._admit()
                batch = [a for a in service.store.list_attempts() if a["state"] == "reserved"]
                assert batch
                for attempt in batch:
                    key = attempt["job_id"]
                    service._pending_launches.discard(attempt["attempt_id"])
                    daemon.Daemon._launch(service, attempt)
                    assert service.store.get_attempt(attempt["attempt_id"])["state"] == "starting"
                    directory = service.root / "jobs" / key / "a1"
                    (directory / "stream.jsonl").write_text('{"type":"turn.completed"}\n')
                    service._finalize(receipt_fixture(service, attempt, directory))
                    rows.append((jobs.index(key), attempt["lane_id"], service.store.get_job(key)["state"]))
            assert rows == [(0, "codex-1", "succeeded"), (1, "claude-1", "succeeded"), (2, "codex-1", "succeeded")]
            service.timers.probe_cycle()
            events = [(jobs.index(e["job_id"]), e["kind"]) for e in service.store.list_events() if e["job_id"] in jobs]
            start = time.monotonic()
            service.close()
            if blocked:
                assert time.monotonic() - start < 1
                assert child.returncode is not None and not service.agy.thread.is_alive()
            return rows, events, calls


@pytest.mark.parametrize("cap", [None, "max_active_attempts", "max_in_flight_per_lane", "provider"])
def test_isolation(tmp_path, cap):
    baseline = trace(tmp_path / "ordinary", cap, False)
    assert trace(tmp_path / "hanging", cap, True) == baseline
    # Recorded by running trace(..., False) against 177a92d. Only stable job
    # ordinals, lane IDs, states, event kinds and call names enter the hash.
    expected = {
        None: "a0d4921d94dc2786a808ec9ae76e7b9088695b4b4c5284841a93a7f40ba45c3c",
        "max_active_attempts": "2a61f65f3cfbfa0392baf9929f4bf4fb6b130fe85af534cbf4ff978138a182f7",
        "max_in_flight_per_lane": "a747d52e674a84af972f15f2883ee3e7fccc6c45021efc5beecf90e3d99dfdbc",
        "provider": "a747d52e674a84af972f15f2883ee3e7fccc6c45021efc5beecf90e3d99dfdbc",
    }
    assert hashlib.sha256(repr(baseline).encode()).hexdigest() == expected[cap]


def test_three_percent_and_fifteen_minutes(native):
    from datetime import datetime, timedelta, timezone
    service, _ = native
    observed = datetime.now(timezone.utc) - timedelta(minutes=14)
    with service.store.transaction("test.boundary") as tx:
        tx.execute("UPDATE readings SET utilization=.97, observed_at=? WHERE lane_id='agy-1'", (observed.isoformat(),))
    job = submit(native)
    service._admit()
    assert len(service.store.list_attempts(job)) == 1


def test_reader_schedule(native, monkeypatch):
    from datetime import timedelta
    service, _ = native
    reader = service.agy
    now = service.timers.now()
    monkeypatch.setattr(service.timers, "now", lambda: now)
    assert reader.request().result(5) == "ok"
    assert reader.due == now + timedelta(minutes=10)
    service.store.update_lane("agy-1", enabled=0)
    monkeypatch.setattr(service, "_adapter", lambda *a: pytest.fail("read disabled lane"))
    assert reader.request().result(5) is None


def test_missing_usage_display(native):
    from subfleet import render
    service, _ = native
    lane = service.store.get_lane("agy-1")
    service.agy.persist(lane, dict(status="unknown", reason="agy-signed-out"))
    key = submit(native)
    assert "waiting for fresh agy usage" in render.status(service.timers.snapshot())
    assert "waiting for fresh agy usage" in str(service._pick(service.store.get_job(key)))
