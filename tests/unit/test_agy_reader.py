from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from subfleet.agy_reader import Reader, waiting
from subfleet.capacity import latest_readings


@pytest.mark.parametrize("settings,lanes", [(False, ["agy"]), (True, ["codex", "claude"])])
def test_no_thread(settings, lanes):
    daemon = SimpleNamespace(timers=SimpleNamespace(metadata={}, now=lambda: datetime.now(timezone.utc)), policy={"agy": settings},
                             store=SimpleNamespace(list_lanes=lambda: [SimpleNamespace(provider=p) for p in lanes]))
    reader = Reader(daemon)
    try:
        reader.start()
        assert reader.thread is None
    finally:
        reader.close()


@pytest.mark.parametrize("age,usage,count,available", [
    (899, .97, 2, True), (900, .5, 2, False), (1, .971, 2, False), (2, .4, 1, False)])
def test_windows(age, usage, count, available):
    now = datetime.now(timezone.utc)
    rows = [dict(window=w, lane_id="agy-1", scope="account", utilization=usage, label="provider",
                 observed_at=(now - timedelta(seconds=age)).isoformat())
            for w in ("five_hour", "seven_day")[:count]]
    rows = latest_readings(rows, now=now, reading_ttl_s=120)
    assert (waiting({}, rows, now) is None) == available


@pytest.mark.parametrize("reason,words", [("signed-out", "signed out"), ("slow", "too slow"),
    ("version", "version"), ("command", "not found"), ("settings", "settings missing")])
def test_reason(reason, words):
    now = datetime.now(timezone.utc)
    lane = dict(agy_unknown_since=now.isoformat(), verdict="agy-" + reason)
    assert "waiting" in waiting(lane, [], now + timedelta(seconds=1799))
    assert words in waiting(lane, [], now + timedelta(minutes=30))
