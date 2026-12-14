"""C-5.7, C-5.10: a stateful property over real in-process daemons sharing one store.

Hypothesis interleaves operator requests (`--confirm-dead`, `--force-release`,
with notes), control-loop passes, census outcomes (empty, live, unverifiable, or
a `ps` that fails), a crash between a resolution and its handled event, and
daemon stops, including a stop that cancels a resolution queued behind a busy
worker. After every step the daemon's store and memory are checked against a
model of what the operator was told:

- nothing answered "resolution requested" is lost: every request is pending or
  covered by exactly one handled event;
- a pending request on a quarantined attempt is always offered (after a restart
  too), and only a job with a pending request is offered;
- the attempt is released only by a force-release request or a verified-empty
  census, at most once, and its leases go exactly when it is released;
- `show` and the offline reader report the same pending requests.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import tempfile
import threading
import time
import uuid

from hypothesis import HealthCheck, event, settings, strategies as st
from hypothesis.stateful import RuleBasedStateMachine, initialize, invariant, rule
import pytest

from subfleet import daemon as daemon_module, protocol, resolutions
from subfleet.adapters.registry import register
from subfleet.daemon import Daemon
from subfleet.offline import Offline
from subfleet.procs import Containment
from tests.fake.conftest import Harness
from tests.fake.test_state_contract import reserve
from tests.fake_adapter import FakeAdapter

CENSUS = {"empty": Containment(), "live": Containment(marker_pids=frozenset({42099})),
          "unverifiable": Containment(unverifiable=True, errors=("ps failed",))}
RELEASES = ("quarantine.confirmed_dead", "quarantine.force_release")


class ResolutionMachine(RuleBasedStateMachine):
    def __init__(self):
        super().__init__()
        self.patch = pytest.MonkeyPatch()
        self.patch.setattr(daemon_module.procs, "boot_id", lambda: "unit-test-boot")
        self.patch.setattr(daemon_module.procs, "proc_start", lambda pid: "unit-test-start")
        self.patch.setattr(daemon_module.procs, "same_process", lambda *args: False)
        self.patch.setattr(daemon_module.procs, "containment", lambda *args, **kwargs: Containment())
        register("codex", FakeAdapter)
        machine = self
        self.census, self.raises, self.crash_next, self.censuses = "live", False, False, 0
        self.during = None                                  # a request an operator makes mid-census

        def contain(daemon, attempt):
            machine.censuses += 1
            if machine.during is not None:
                during, machine.during = machine.during, None
                during()
            if machine.raises:
                raise OSError("ps failed")
            return CENSUS[machine.census]
        original = Daemon._record_handled

        def record_handled(daemon, *args, **kwargs):
            if machine.crash_next:
                machine.crash_next = False
                raise RuntimeError("the process died between the resolution and its handled event")
            return original(daemon, *args, **kwargs)

        def refuse_launch(*args):
            raise AssertionError("state-only fixtures must never launch a guardian")
        self.patch.setattr(Daemon, "_contain", contain)
        self.patch.setattr(Daemon, "_record_handled", record_handled)
        self.patch.setattr(Daemon, "_launch", refuse_launch)
        self.tmp = tempfile.TemporaryDirectory(prefix="sf-resolve-")
        root = Path(self.tmp.name) / "state"
        root.mkdir()
        self.harness = Harness(root)
        self.daemon = Daemon(root)
        self.job_id, attempt, _ = reserve(self.daemon, self.harness,
                                          out_path=str(root / f"export-{uuid.uuid4().hex}.md"))
        self.daemon._quarantine(attempt, CENSUS["live"], "escaped fixture")
        self.attempt_id = attempt["attempt_id"]
        # What a request handler read before a pass released the attempt (C-5.7).
        self.stale = self.daemon.store.get_attempt(self.attempt_id)
        # The model: requests not covered by a handled event, oldest first, as
        # (mode, note); whether the job is in the daemon's offer set; and how
        # (if at all) the attempt was released.
        self.pending: list[tuple[str, str | None]] = []
        self.offered = False
        self.released: str | None = None

    def teardown(self):
        try:
            self.daemon.close()
            self.harness.check_notices()
        finally:
            self.patch.undo()
            self.tmp.cleanup()

    # --- rules ------------------------------------------------------------------------------

    @initialize(census=st.sampled_from(sorted(CENSUS)))
    def start_with(self, census):
        self.census = census

    @rule(force=st.booleans(), note=st.one_of(st.none(), st.sampled_from(["checked", "override", ""])))
    def request(self, force, note):
        before = len(self.requests())
        answer = self.daemon.dispatch("kill", {"job_id": self.job_id, "confirm_dead": not force,
                                               "force_release": force, "operator_note": note})
        self.answered(answer, force, note, before)

    @rule(force=st.booleans())
    def request_after_a_stale_read(self, force):
        """The handler read the attempt as quarantined, and a pass may have released it since:
        the request transaction reads it again (C-5.7)."""
        before = len(self.requests())
        answer = self.daemon._request_resolution(
            self.daemon.store.get_job(self.job_id), self.stale,
            protocol.KillArgs(self.job_id, confirm_dead=not force, force_release=force, operator_note="stale"))
        self.answered(answer, force, "stale", before)

    def answered(self, answer, force, note, before):
        if self.released:
            assert answer == {"job_id": self.job_id, "status": "already finished"}
            assert len(self.requests()) == before           # nothing recorded
            return
        self.pending.append((resolutions.FORCE_RELEASE if force else resolutions.CONFIRM_DEAD, note))
        self.offered = True
        assert answer["status"] == "resolution requested"
        assert answer["pending"] == len(self.pending)
        forced = any(mode == resolutions.FORCE_RELEASE for mode, _ in self.pending)
        assert answer["mode"] == (resolutions.FORCE_RELEASE if forced else resolutions.CONFIRM_DEAD)
        assert ("detail" in answer) == (forced and not force)

    @rule(census=st.sampled_from(sorted(CENSUS)))
    def set_census(self, census):
        self.census = census

    @rule(raises=st.booleans())
    def set_raises(self, raises):
        self.raises = raises

    @rule()
    def crash_before_the_next_handled_event(self):
        self.crash_next = True

    @rule(during=st.one_of(st.none(), st.booleans()))
    def control_pass(self, during):
        """One control-loop pass. `during`: an operator asks again while its census runs
        (True a --force-release, False a --confirm-dead); the pass must not cover it."""
        offered = self.daemon._pending_resolutions()
        assert offered == ([self.job_id] if self.offered else [])
        if not offered:
            return
        self.offered = False
        snapshot = list(self.pending)                        # what the pass reads
        censuses, crash = self.censuses, self.crash_next
        if during is not None:
            self.during = lambda: self.request(during, "asked mid-census")
        try:
            self.daemon._resolve_requested(self.job_id)
            raised = False
        except (OSError, RuntimeError):
            raised = True
        self.during = None                                   # a pass that took no census asked nothing
        asked = self.pending[len(snapshot):]
        if asked:
            event("pass: a request landed mid-census")
        if self.released:
            # Requests left behind by a release whose handled event was lost.
            event("pass: requests left by a release, recorded as already released")
            assert self.censuses == censuses                # an attempt no longer quarantined
            if crash:
                assert raised
                self.offered = True
            else:
                self.pending = asked
            return
        if self.raises:
            event("pass: the census raised; the request stays pending")
            assert raised
            self.offered = True                             # still pending, offered again
            return
        forced = any(mode == resolutions.FORCE_RELEASE for mode, _ in snapshot)
        if forced or self.census == "empty":
            self.released = "quarantine.force_release" if forced else "quarantine.confirmed_dead"
            event(f"pass: released ({self.released})")
        else:
            event("pass: still quarantined")
        if crash:
            event("pass: crashed before its handled event")
            assert raised
            self.offered = True                             # this daemon tries the handled event again
        else:
            assert not raised
            self.pending = asked                            # only what was asked mid-census is left
            self.offered = bool(asked)

    @rule(queued=st.booleans())
    def restart(self, queued):
        """A stop, then a new daemon on the same store. `queued`: the stop cancels a
        resolution queued behind a busy worker, the incident this clause fixes."""
        censuses = self.censuses
        if queued and self.offered:
            event("restart: cancelled a queued resolution")
            gate = threading.Event()
            self.daemon.workers = ThreadPoolExecutor(max_workers=1, thread_name_prefix="test-io")
            self.daemon.workers.submit(gate.wait, 30)
            self.daemon._schedule("resolve:" + self.job_id, self.daemon._resolve_requested,
                                  self.job_id, paced=True)
            closer = threading.Thread(target=self.daemon.close)
            closer.start()
            deadline = time.monotonic() + 10
            while "resolve:" + self.job_id in self.daemon._busy and time.monotonic() < deadline:
                time.sleep(.005)
            gate.set()
            closer.join(10)
            assert not closer.is_alive()
        else:
            self.daemon.close()
        assert self.censuses == censuses                    # a stop performs nothing
        # A key the stop cancelled neither ran nor failed (C-5.10).
        assert "CancelledError" not in (self.harness.root / "daemon.log").read_text()
        self.daemon = Daemon(self.harness.root)
        # The new daemon offers what is pending on a quarantined attempt, from the store.
        self.offered = bool(self.pending) and not self.released

    # --- invariants -------------------------------------------------------------------------

    def requests(self) -> list[dict]:
        return self.daemon.store.query(resolutions.JOB_EVENTS, (self.job_id, *resolutions.KINDS))

    @invariant()
    def nothing_answered_is_lost(self):
        rows = self.requests()
        assert [(r.mode, r.operator_note) for r in resolutions.pending(rows)] == self.pending
        covered: list[int] = []
        for row in rows:
            if row["kind"] == resolutions.HANDLED:
                covered += [r["event_id"] for r in json.loads(row["data_json"])["requests"]]
        assert len(covered) == len(set(covered))            # each handled at most once
        asked = {row["event_id"] for row in rows if row["kind"] == resolutions.REQUESTED}
        assert set(covered) | {r.event_id for r in resolutions.pending(rows)} == asked

    @invariant()
    def offered_exactly_when_pending(self):
        with self.daemon._resolution_lock:
            offer = set(self.daemon._resolutions)
        if self.daemon._resolutions_loaded:
            assert offer == ({self.job_id} if self.offered else set())
        if self.pending and not self.released:
            # Liveness: the next pass (after a restart, its load) will perform it.
            assert self.daemon._pending_resolutions() == [self.job_id]

    @invariant()
    def released_only_by_force_or_empty_census_and_once(self):
        state = self.daemon.store.get_attempt(self.attempt_id)["state"]
        kinds = [row["kind"] for row in self.daemon.store.query(
            "SELECT kind FROM events WHERE job_id=? AND kind IN (?,?)", (self.job_id, *RELEASES))]
        leases = self.daemon.store.query("SELECT * FROM leases WHERE holder IN (?,?)",
                                         (self.job_id, self.attempt_id))
        if self.released:
            assert state == "lost" and kinds == [self.released] and leases == []
        else:
            assert state == "quarantined" and kinds == [] and leases

    @invariant()
    def show_and_the_offline_reader_agree(self):
        shown = self.daemon.dispatch("show", {"job_id": self.job_id})["resolution"]
        offline = Offline(self.harness.root).show_job(self.job_id)["resolution"]
        assert shown == offline
        if shown is not None:
            expected = [] if self.released else self.pending
            assert [(r["mode"], r["operator_note"]) for r in shown["pending"]] == expected


TestResolutionMachine = ResolutionMachine.TestCase
TestResolutionMachine.settings = settings(
    max_examples=120, stateful_step_count=25, deadline=None,
    suppress_health_check=[HealthCheck.too_slow, HealthCheck.filter_too_much])
