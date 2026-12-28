"""One serial, cancellable reader for the native Antigravity login."""
from concurrent.futures import Future
from datetime import datetime, timedelta
from queue import Empty, Queue
import subprocess
import threading

from .capacity import fresh_provider
from .contracts import ClockSource, Closure, ClosureReason


def waiting(lane, readings, now):
    if isinstance(now, str):
        now = datetime.fromisoformat(now)
    since = lane.get("agy_unknown_since")
    if since and now - datetime.fromisoformat(since) >= timedelta(minutes=30):
        return {"agy-signed-out": "agy is signed out", "agy-slow": "agy is too slow",
                "agy-command": "agy was not found", "agy-version": "agy version or fingerprint changed",
                "agy-settings": "agy settings missing"}.get(lane.get("verdict"), "agy usage unavailable")
    fresh = {r["window"]: r for r in readings if r["scope"] == "account"
             and fresh_provider(r, now=now, reading_ttl_s=900)
             and now - datetime.fromisoformat(r["observed_at"]) < timedelta(minutes=15)}
    if since or lane.get("agy_busy") or not {"five_hour", "seven_day"} <= fresh.keys():
        return "waiting for fresh agy usage"
    if any(fresh[k]["utilization"] > .97 for k in ("five_hour", "seven_day")):
        return "agy subscription below three percent"


class Reader:
    def __init__(self, daemon):
        self.daemon = daemon
        self.store = daemon.store
        self.meta = daemon.timers.metadata
        self.queue = Queue()
        self.lock = threading.Lock()
        self.pending = self.thread = self.child = None
        self.closed = False
        self.retry = self.due = None

    def start(self):
        self.request()

    def refresh_if_stale(self):
        for lane in self.store.list_lanes():
            if lane.provider == "agy" and lane.enabled:
                meta = self.meta.get(lane.lane_id, {})
                rows = self.store.list_readings(lane.lane_id)
                if not meta.get("agy_busy") and waiting(meta, reversed(rows), self.daemon.timers.now()):
                    self.request()

    def request(self, enrollment=None):
        future = Future()
        with self.lock:
            if (self.closed or not self.daemon.policy.get("agy") or
                    (not enrollment and not self.thread and not any(
                        lane.provider == "agy" for lane in self.store.list_lanes()))):
                future.set_result(None)
                return future
            if not enrollment and self.pending and not self.pending.done() and not self.pending.running():
                return self.pending
            self.pending = future
            self.queue.put((future, enrollment))
            if not self.thread:
                self.thread = threading.Thread(target=self._loop, name="subfleet-agy", daemon=True)
                self.thread.start()
        return future

    def run(self, argv, *, timeout, capture_output, **kwargs):
        with self.lock:
            if self.closed:
                raise OSError
            self.child = child = subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE, **kwargs)
        try:
            out, err = child.communicate(timeout=timeout)
            return subprocess.CompletedProcess(argv, child.returncode, out, err)
        finally:
            if child.poll() is None:
                child.kill()
                child.wait()
            self.child = None

    def close(self):
        with self.lock:
            self.closed = True
            while True:
                try:
                    pending = self.queue.get_nowait()
                except Empty:
                    break
                if pending:
                    pending[0].cancel()
            self.queue.put(None)
            child = self.child
            if child:
                child.kill()
        if self.thread:
            self.thread.join(.8)

    def _loop(self):
        while not self.closed:
            now = self.daemon.timers.now
            try:
                item = self.queue.get(timeout=max(1, (self.due - now()).total_seconds()) if self.due else 60)
                if item is None:
                    return
                future, enrollment = item
            except Empty:
                future, enrollment = Future(), None
            try:
                if not future.set_running_or_notify_cancel():
                    continue
                if enrollment:
                    adapter, credential = enrollment
                    adapter.run = self.run
                    value = adapter.enroll(credential)
                    self.due = now() + timedelta(minutes=10)
                else:
                    value = self._read()
                future.set_result(value)
            except Exception as exc:
                self.daemon.log.warning("agy reader: %s", type(exc).__name__)
                self.retry = self.due = self.daemon.timers.now() + timedelta(seconds=60)
                future.set_exception(exc)

    def _read(self):
        now = self.daemon.timers.now
        if self.retry and now() < self.retry:
            return
        self.due = now() + timedelta(minutes=10)
        if not self.daemon.policy.get("agy"):
            return
        lane = next((item for item in self.store.list_lanes()
                     if item.provider == "agy" and item.enabled and item.owner == "v2"), None)
        if not lane:
            return
        key = lane.lane_id
        with self.store.transaction("agy.check", lane_id=key) as tx:
            if tx.execute("SELECT 1 FROM attempts WHERE lane_id=? AND state IN "
                          "('reserved','starting','running','finalizing')", (key,)).fetchone():
                return
            if tx.execute("SELECT 1 FROM leases WHERE lease_key LIKE ?", (f"lane:{key}:%",)).fetchone():
                return
            self.meta[key] = dict(self.meta.get(key, {}), agy_busy=True)
        try:
            try:
                adapter = self.daemon._adapter("agy")
                adapter.run = self.run
                probe = adapter.probe_status(lane, {})
            except Exception:
                if not self.closed:
                    self.persist(lane, {"status": "unknown"})
                raise
            if not self.closed:
                self.persist(lane, probe)
                self.daemon._wake_admission()
            return probe["status"]
        finally:
            if self.meta[key].get("agy_busy"):
                self.meta[key] = {k: v for k, v in self.meta[key].items() if k != "agy_busy"}

    def invalidate(self, key, reason="agy-usage"):
        since = self.meta.get(key, {}).get("agy_unknown_since") or self.daemon.timers.now().isoformat()
        meta = dict(verdict=reason, agy_unknown_since=since)
        self.store.add_event("timer.verdict", lane_id=key, data=meta)
        self.meta[key] = meta

    def persist(self, lane, probe):
        key, account = lane.lane_id, probe.get("account_key")
        readings = probe.get("readings", ())
        now = self.daemon.timers.now()
        at = now.isoformat()
        with self.store.transaction("agy.read", lane_id=key) as tx:
            if self.store.get_lane(key).account_key != lane.account_key:
                return
            if account and account != lane.account_key:
                with self.store.transaction("agy.account-changed", lane_id=key,
                                            data={"old": lane.account_key, "new": account}):
                    tx.execute("UPDATE lanes SET account_key=?,updated_at=? WHERE lane_id=?", (account, at, key))
                tx.execute("DELETE FROM readings WHERE lane_id=?", (key,))
                tx.execute("UPDATE closures SET released_at=? WHERE lane_id=? AND reason='provider-limit' "
                           "AND released_at IS NULL", (at, key))
            if probe["status"] == "unknown":
                self.retry = self.due = now + timedelta(seconds=60)
                reason = probe.get("reason")
                safe = ("agy-signed-out", "agy-slow", "agy-version", "agy-command", "agy-settings",
                        "agy-accounts", "agy-hooks", "agy-salt", "agy-salt-file")
                self.invalidate(key, reason if reason in safe else "agy-usage")
                return
            for reading in readings:
                self.store.add_reading(reading)
            limits = [r.resets_at for r in readings if r.utilization > .97 and r.resets_at]
            if limits:
                self.store.add_closure(Closure(key, "account", max(limits, key=datetime.fromisoformat),
                    ClosureReason.PROVIDER_LIMIT, ClockSource.REPORTED, "agy-usage"))
            else:
                tx.execute("UPDATE closures SET released_at=? WHERE lane_id=? AND source_event='agy-usage' "
                           "AND released_at IS NULL", (at, key))
            meta = dict(verdict="limited" if limits else "ok")
            self.store.add_event("timer.verdict", lane_id=key, data=meta)
            self.meta[key] = meta
            self.retry = None
            self.due = now + timedelta(minutes=10)
