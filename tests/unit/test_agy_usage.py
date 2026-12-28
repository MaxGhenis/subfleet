import json
import subprocess
import sys
import threading
import time
from pathlib import Path

from subfleet.contracts import Credential, Lane, LaneOwner, Reading, ReadingLabel
from subfleet.daemon import Daemon
from subfleet.store import Store
from subfleet.timers import Timers


def test_usage_and_reset(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    lane = Lane("agy-1", "agy", "agy:fixture", Credential("agy", "agy-native-login", "home"),
                None, LaneOwner.V2, False)
    short = "2098-05-01T05:00:00Z"
    week = "2098-05-08T00:00:00Z"
    calls = []

    class Sensor:
        def probe_status(self, selected, env):
            assert selected == lane and env == {}
            buckets = [{"id": name, "remaining_fraction": fraction, "reset_time": reset}
                       for name, fraction, reset in (("gemini-5h", self.remaining, short),
                                                      ("gemini-weekly", .7, week), ("other", 0, week))]
            payload = {"command": {"data": {"groups": [{"buckets": buckets}]}}}
            program = "import sys; assert sys.argv[1:]==['usage','--json']; print(sys.stdin.read())"
            raw = subprocess.check_output([sys.executable, "-c", program, "usage", "--json"],
                                          text=True, input=json.dumps(payload), env={"HOME": str(tmp_path)})
            windows = {"gemini-5h": "five_hour", "gemini-weekly": "seven_day"}
            readings = tuple(Reading(selected.lane_id, "account", windows[b["id"]], 1 - b["remaining_fraction"],
                                 b["reset_time"], ReadingLabel.PROVIDER, "probe", "2098-05-01T00:00:00Z")
                         for b in json.loads(raw)["command"]["data"]["groups"][0]["buckets"] if b["id"] in windows)

            return dict(status="ok", readings=readings)

    sensor = Sensor()
    policy = json.loads(Path("subfleet/default_policy.json").read_text())
    with Store(tmp_path / "state.sqlite3") as store:
        store.put_lane(lane)
        timer = Timers(store, tmp_path, policy, adapter_factory=lambda name: calls.append(name) or sensor,
                       turn=lambda *a, **kw: calls.append("turn"))
        try:
            from types import SimpleNamespace
            from subfleet.agy_reader import Reader
            import logging
            policy["agy"] = dict(binary="/agy")
            reader = Reader(SimpleNamespace(timers=timer, store=store, policy=policy, log=logging.getLogger(),
                            _wake_admission=lambda: None, _adapter=lambda name: calls.append(name) or sensor))
            sensor.remaining = 0
            timer.probe_cycle()
            reader.request().result(5)
            assert store.list_closures("agy-1")[0]["until_at"] == short
            sensor.remaining = .5
            timer.probe_cycle()
            reader.request().result(5)
            assert store.one("SELECT 1 FROM closures WHERE released_at IS NULL") is None
            assert calls == ["agy", "agy"]
            outcome = Daemon._timer_turn(None, lane, "heal", "holder", cancel=threading.Event(),
                                         deadline=time.monotonic() + 10)
            assert "timer turns" in outcome.detail
        finally:
            reader.close()
            timer.stop()


def test_unknown_provider():
    import pytest
    from types import SimpleNamespace

    with pytest.raises(ValueError, match="unknown usage provider"):
        Timers._probe_lane(None, SimpleNamespace(provider="unknown"))


def test_no_heal_or_keepalive():
    from types import SimpleNamespace

    lane = SimpleNamespace(provider="agy")
    timer = SimpleNamespace(turn=lambda *a, **kw: None, cancel=threading.Event())
    assert Daemon._timer_turn(None, lane, "keepalive", "holder", cancel=timer.cancel,
                              deadline=time.monotonic() + 1).detail
