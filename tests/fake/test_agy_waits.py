import threading
from datetime import timedelta

from tests.fake.test_agy_end_to_end import (
    AgyAdapter, age_readings, attempts, native, state_daemon, submit,
)


def test_blocked_usage(native, monkeypatch):
    service, harness = native
    age_readings(service)
    entered, release = threading.Event(), threading.Event()
    original = AgyAdapter.probe_status

    def blocked(self, *args):
        entered.set()
        assert release.wait(4)
        return original(self, *args)

    monkeypatch.setattr(AgyAdapter, "probe_status", blocked)
    first = submit(native)
    second = service.dispatch("submit", harness.submit_args())["job_id"]
    try:
        service._admit()
        assert entered.wait(1) and not attempts(service, first)
        assert "usage" in service.store.get_job(first)["wait_reason"]
        assert attempts(service, second)
        assert service.timers._io_slots._value == 4
        before = service._admission_wake_seq
    finally:
        release.set()
    service.timers.wait_agy()
    assert service._admission_wake_seq > before
    service._admit()
    assert attempts(service, first)


def test_cycle_independent(native, monkeypatch):
    service, _ = native
    timers = service.timers
    entered, release = threading.Event(), threading.Event()
    calls = []

    def slow(*args):
        entered.set()
        calls.append(timers.now())
        release.wait(3)
        return {"status": "unknown"}

    monkeypatch.setattr(AgyAdapter, "probe_status", slow)
    try:
        timers.probe_cycle()
        assert entered.wait(1)
        assert service.store.one("SELECT 1 FROM leases WHERE lease_key='lane:agy-1:slot:0'")
        assert not service.store.one("SELECT 1 FROM leases WHERE lease_key='lane:codex-1:slot:0'")
        end = timers.now() + timedelta(seconds=100)
        monkeypatch.setattr(timers, "now", lambda: end)
    finally:
        release.set()
    timers.wait_agy()
    lane = service.store.get_lane("agy-1")
    end += timedelta(seconds=59)
    timers.request_agy(lane)
    timers.wait_agy()
    assert len(calls) == 1
    end += timedelta(seconds=1)
    timers.request_agy(lane)
    timers.wait_agy()
    assert len(calls) == 2
