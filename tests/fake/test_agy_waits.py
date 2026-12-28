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
    # Drive the next pass only from the worker's wake, as the daemon loop does.
    original_wake = service._wake_admission
    def wake():
        original_wake()
        assert service._admission_ready()
        service._admit()

    monkeypatch.setattr(service, "_wake_admission", wake)
    first = submit(native)
    second = service.dispatch("submit", harness.submit_args())["job_id"]
    try:
        service._admit()
        assert entered.wait(1) and not attempts(service, first)
        assert service.store.get_job(first)["state"] == "waiting"
        assert attempts(service, second)
        assert service.timers._io_slots._value == 4
        before = service._admission_wake_seq
    finally:
        release.set()
    service.agy.pending.result(5)
    assert service._admission_wake_seq > before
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
        service.agy.request()
        timers.probe_cycle()
        assert entered.wait(1)
        assert not service.store.one("SELECT 1 FROM leases WHERE lease_key LIKE 'lane:agy-1:%'")
        assert not service.store.one("SELECT 1 FROM leases WHERE lease_key='lane:codex-1:slot:0'")
        end = timers.now() + timedelta(seconds=100)
        monkeypatch.setattr(timers, "now", lambda: end)
    finally:
        release.set()
    service.agy.pending.result(5)
    lane = service.store.get_lane("agy-1")
    end += timedelta(seconds=59)
    service.agy.request()
    service.agy.pending.result(5)
    assert len(calls) == 1
    end += timedelta(seconds=1)
    service.agy.request()
    service.agy.pending.result(5)
    assert len(calls) == 2


def test_closed_before_gate(native):
    from subfleet.daemon import Daemon
    from subfleet.store import not_counted
    from tests.fake.test_agy_end_to_end import complete

    service, _ = native
    from subfleet.contracts import Closure, ClosureReason, ClockSource
    second = submit(native)
    service._admit()
    reserved, = attempts(service, second)
    service.store.add_closure(Closure("agy-1", "account", "2098-01-01T00:00:00Z",
                                      ClosureReason.OPERATOR_HOLD, ClockSource.REPORTED, "fixture"))
    Daemon._launch(service, reserved)
    assert service.store.get_job(second)["state"] == "waiting"
    assert not_counted(attempts(service, second)[0]) == "reserved-no-launch"
    assert not service.store.one("SELECT 1 FROM leases WHERE lease_key LIKE 'lane:agy-1:%'")


def test_settings_removed(native, monkeypatch):
    from tests.fake.test_agy_end_to_end import complete

    service, _ = native
    finalize = service._finalize

    def remove(attempt):
        del service.policy["agy"]
        service._launches.clear()
        finalize(attempt)

    monkeypatch.setattr(service, "_finalize", remove)
    assert complete(native, submit(native))[0] == "succeeded"
    assert not service.store.one("SELECT 1 FROM leases WHERE lease_key LIKE 'lane:agy-1:%'")


def test_switch_under_hold(native):
    from tests.fake.test_agy_end_to_end import complete

    service, _ = native
    old = service.store.get_lane("agy-1").account_key
    assert complete(native, submit(native, "notice-test switch-during"))[0] == "failed"
    assert service.store.get_lane("agy-1").account_key != old
    assert service.store.list_closures("agy-1")[0]["reason"] == "operator-hold"


def test_long_preview(native):
    from pathlib import Path
    import pytest
    from subfleet.adapters.base import AdapterError
    from subfleet.daemon import attempt_dir

    service, harness = native
    args = harness.submit_args(name="x" * 40, pinned_model="neon")
    path = attempt_dir(service.root, "0" * 32, 1) / "reading-00000000" / "inside.txt"
    Path(args["prompt_path"]).write_bytes(b"x" * (45000 - len(str(path).encode()) - 145))
    with pytest.raises(AdapterError, match="brief"):
        service.dispatch("submit", args)


def test_many_waiters_share_unknown(native, monkeypatch):
    service, _ = native
    timers = service.timers
    calls = []
    age_readings(service)
    monkeypatch.setattr(AgyAdapter, "probe_status", lambda *a: calls.append(1) or {"status": "unknown"})
    keys = [submit(native) for _ in range(5)]
    service._admit()
    service.agy.pending.result(5)
    service._admit()
    service.agy.pending.result(5)
    assert calls == [1]
    assert all(not attempts(service, key) for key in keys)


def test_stale_unknown_cannot_delay_new_account(native):
    service, _ = native
    timers = service.timers
    lane = service.store.get_lane("agy-1")
    service.agy.persist(lane, dict(account_key="new", status="ok"))
    service.agy.persist(lane, dict(status="unknown", reason="agy-signed-out"))
    assert not service.agy.retry
    assert timers.metadata["agy-1"]["verdict"] == "ok"


def test_resolved_preview(native, monkeypatch):
    from subfleet.adapters import agy
    service, harness = native
    alias = harness.root.parent / "alias"
    alias.symlink_to(service.root)
    monkeypatch.setattr(service, "root", alias)
    original = agy._copy

    def preview(source, folder, *args, **kwargs):
        assert folder == folder.resolve()
        return original(source, folder, *args, **kwargs)

    monkeypatch.setattr(agy, "_copy", preview)
    submit(native)


def test_no_warning_when_unavailable(native):
    from subfleet.alerts import evaluate_conditions
    snapshot = native[0].timers.snapshot()
    lane = next(row for row in snapshot["lanes"] if row["provider"] == "agy")
    lane["agy_unknown_since"] = "2001-01-01T00:00:00Z"

    def warned():
        return any(row["key"].startswith("agy-usage:") for row in evaluate_conditions(snapshot))

    assert warned()
    lane["enabled"] = False
    assert not warned()
    lane.update(enabled=True, closures=[dict(reason="operator-hold", until_at="2099-01-01T00:00:00Z")])
    assert not warned()
