"""Bounded daemon maintenance: a single post-heal monitoring verdict (C-18.1).

Network calls and guardian turns happen in a fixed worker pool. Transactions
only reserve lanes or publish facts. Timer requests never create jobs (C-8.4).
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import asdict, replace
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import threading
import time
from uuid import uuid4

from .provider_env import ProviderEnvironment
from .launch_env import helper_policy
from . import capacity, claude_cards
from .policy import cap as policy_cap, lane_slot_cap
from .adapters.registry import get_adapter
from .contracts import ClockSource, Closure, ClosureReason, Outcome, OutcomeClass, Reading, ReadingLabel
from .credentials import resolve_credential, withheld_references
from .sessions.transcripts import read_regular
from .store import Store
from .refusals import refusal

#: `Timers._claim`'s answer for a lane with work on it: an attempt in flight or a
#: lane lease (C-18.3).
BUSY = 'busy'

# Probe cycles include a reset pass. The scheduler serializes all three
# entry points that can list or redeem Codex reset credits.
_RESET_CYCLES = {'probe', 'reset_credits', 'reset_credit_listing'}


def instant(value=None):
    if isinstance(value, str):
        value = datetime.fromisoformat(value.replace('Z', '+00:00'))
    return value or datetime.now(timezone.utc)


def iso(value):
    return instant(value).astimezone(timezone.utc).isoformat(timespec='seconds').replace('+00:00', 'Z')


class Timers:
    def __init__(self, store, root, policy, *, turn=None, adapter_factory=get_adapter,
                 deliver=None, now=None, cards_sensor=None, demand=None, references=None):
        from .actions import ResetCredits, inhibit_path
        from .alerts import Alerts
        self.store, self.root, self.policy = store, Path(root), policy
        self.turn, self.adapter_factory = turn, adapter_factory
        if adapter_factory is get_adapter:
            self.adapter_factory = lambda name: get_adapter(name, policy=self.policy, state_dir=self.root)
        # D-ENV1: the names this kit's own launches withhold. The daemon supplies
        # its own (`Daemon._withheld_references`), which add the hooks of the
        # lanes.json rows startup ignored (review r1 of #248, P3-1); without it,
        # the stored lanes' (`credentials.withheld_references`).
        self.references = references
        # C-23.16 (a): the daemon's admission view of the jobs waiting on capacity
        # (`Daemon._reset_demand`). The timer and `reset codex <lane>` use this
        # view for demand-driven spends.
        self.demand = demand
        # C-10.3: whether Claude Code is using the desktop login now, a callable the
        # daemon supplies (`Daemon._desktop_in_use`); None judges the desktop lane
        # in use, as a view without the signal does.
        self.desktop_in_use = None
        # C-18.1: a probe holder's newest record (the daemon's), for the state
        # status.json shows beside a lane that probe holds; None reads none.
        self.probe_record = None
        self.now = now or (lambda: datetime.now(timezone.utc))
        self.cancel = threading.Event()
        self._lock = threading.RLock()
        self._cycles = ThreadPoolExecutor(max_workers=2, thread_name_prefix='subfleet-timer')
        # The mirror gets its own worker. It is a file-copy pass over the whole
        # desktop session store and an 8.5-minute one was observed on 2026-08-18
        # during app churn; sharing the two-slot cycle pool would let it hold a
        # probe or a keepalive behind it for minutes (C-23.28).
        # Both mirror timers stay serial. While the full timer owns this
        # worker, Mirror checkpoints service due flag-only hot passes under
        # its flock; another worker would just lose that lock and skip.
        self._mirror = ThreadPoolExecutor(max_workers=1, thread_name_prefix='subfleet-mirror')
        self._session_mirror = None
        self._lanes = ThreadPoolExecutor(max_workers=min(4, policy.get('caps', {}).get('keepalive_workers', 4)),
                                         thread_name_prefix='subfleet-timer-lane')
        # C-9.10: the card sensor reads every login in turn and may spend a heal
        # turn on some; minutes in the worst case, so it never takes a cycle
        # worker a probe or a keepalive is waiting for.
        self._cards = ThreadPoolExecutor(max_workers=1, thread_name_prefix='subfleet-cards')
        self._cards_sensor = cards_sensor
        self._running = set()
        self.active_holders = set()
        self._probe_holders = {}
        self._agy = ThreadPoolExecutor(max_workers=4, thread_name_prefix='subfleet-agy')
        self._agy_reads = {}
        self.wake_admission = None
        self._due = {}
        self._io_busy = set()
        self._io_slots = threading.BoundedSemaphore(4)
        # C-9.9: the usage endpoint penalises bursts; Claude usage reads are spaced.
        self._usage_lock = threading.Lock()
        self._usage_next = 0.0
        self.started = False
        self.actions = ResetCredits(store, policy, adapter_factory=lambda lane: self.adapter_factory(lane.provider),
                                    inhibit=inhibit_path(self.root))
        self.alerts = Alerts(store, policy, deliver or (lambda notice: False))
        settings = policy.get('timers', {})
        self.intervals = {'probe': settings.get('probe_interval_s', 60),
                          'keepalive': settings.get('keepalive_interval_s', 18300)}
        listing_interval = settings.get('reset_credit_listing_interval_s', 600)
        if listing_interval:
            self.intervals['reset_credit_listing'] = listing_interval
        # C-23.28 and plan decision 8: the desktop sidebar mirror is a 60 s
        # file-copy timer. Its interval lives under `sessions`, not `timers`,
        # because it is the sessions kit's cadence; `mirror_interval_s: 0`
        # switches it off without removing the verb.
        mirror_interval = policy.get('sessions', {}).get('mirror_interval_s', 60)
        if mirror_interval:
            self.intervals['mirror'] = mirror_interval
            # The app lists a session folder only when it loads it, so a new
            # session must reach every folder before the next account switch:
            # the hot pass spreads new sessions within seconds. It shares the
            # mirror's worker and lock, and is off whenever the mirror is.
            hot_interval = policy.get('sessions', {}).get('mirror_hot_interval_s', 2)
            if hot_interval:
                self.intervals['mirror_hot'] = hot_interval
        cards = claude_cards.settings(policy)
        if cards['enabled']:
            self.intervals['claude_cards'] = float(cards['interval_min']) * 60
        self._status = {name: {'last_run': None, 'next_due': None, 'last_error_type': None}
                        for name in ('probe', 'keepalive', 'reset_credits', 'alerts',
                                     'reset_credit_listing', 'retention', 'mirror', 'mirror_hot', 'claude_cards')}
        self.metadata = self._latest('timer.verdict')
        # Failure pacing is sensor state, not a credential/admission verdict.
        # Busy failures are withheld from metadata but still need a durable
        # cooldown so requested cycles and restarts cannot hammer a missing sensor.
        self._usage_backoff = self._latest('timer.usage-backoff')
        # Each lane's verdict is replaced whole, under this lock, so that putting
        # one back after a failed publication can check it is still the one in
        # place and replace it as one step (C-18.3). Only dictionary work is done
        # under it; the store's lock, when both are held, is taken first.
        self._verdicts = threading.RLock()
        self.balances = self._latest('reset-credit.balance')
        self._cycle_error = None
        for row in store.query("SELECT data_json FROM events WHERE kind='timer.run' ORDER BY event_id"):
            data = json.loads(row['data_json'])
            if data.get('timer') in self._status and data.get('last_run'):
                self._status[data['timer']].update({k: data.get(k) for k in ('last_run', 'next_due', 'last_error_type')})

    def _latest(self, kind):
        result = {}
        for row in self.store.query('SELECT lane_id,data_json FROM events WHERE kind=? ORDER BY event_id', (kind,)):
            data = json.loads(row['data_json'])
            if row['lane_id'] and data:
                result[row['lane_id']] = data
        return result

    def start(self):
        with self._lock:
            if self.started:
                return
            self.started = True
            for name, interval in self.intervals.items():
                # C-9.10: the first card read comes a minute after start, not a
                # whole interval later; a restart must not hide a card for hours.
                if name == 'claude_cards':
                    interval = min(interval, 60)
                elif name == 'reset_credit_listing':
                    # C-23.16 (h): due at the first probe tick, not ten
                    # minutes after startup. The reset-cycle guard runs it
                    # beside neither that probe nor a reset.
                    interval = min(interval, self.intervals['probe'])
                self._status[name]['next_due'] = iso(self.now() + timedelta(seconds=interval))
                self._due[name] = time.monotonic() + interval
            self._status['retention']['next_due'] = iso(self.now() + timedelta(hours=1))

    def status(self):
        with self._lock:
            return {name: dict(value) for name, value in self._status.items()}

    def mark(self, name, *, error=None, next_due=None, persist=True):
        with self._lock:
            self._status[name].update(last_run=iso(self.now()), last_error_type=error)
            if next_due is not None:
                self._status[name]['next_due'] = next_due
            data = {'timer': name, **self._status[name]}
        # C-3.7: written after `_lock` is let go. The control loop takes that
        # lock every tick (`tick`), so a store write waiting for the store lock
        # while holding it kept the loop from scheduling anything.
        if persist:
            self.store.add_event('timer.run', data=data)

    def _cycle_running(self, name):
        return (name in self._running or name in _RESET_CYCLES
                and not self._running.isdisjoint(_RESET_CYCLES))

    def tick(self):
        with self._lock:
            if not self.started or self.cancel.is_set():
                return
            for name, interval in self.intervals.items():
                if self._cycle_running(name) or self._due[name] > time.monotonic():
                    continue
                self._running.add(name)
                self._due[name] = time.monotonic() + interval
                # Timestamp precision is seconds in the store; monotonic deadlines
                # below still bound fractional test intervals and per-lane work.
                self._status[name]['next_due'] = iso(self.now() + timedelta(seconds=interval))
                pool = (self._mirror if name in ('mirror', 'mirror_hot')
                        else self._cards if name == 'claude_cards' else self._cycles)
                pool.submit(self._run_worker, self._run, name)

    def request(self, name, *, target=None):
        """Queue operator maintenance on the same workers and overlap guard."""
        if name not in ('probe', 'keepalive', 'reset_credits', 'claude_cards'):
            raise ValueError('unknown maintenance timer')
        if name == 'claude_cards' and 'claude_cards' not in self.intervals:
            return {'status': 'disabled', 'timer': name,
                    'detail': 'claude_cards.enabled is false in the policy; nothing was read.'}
        with self._lock:
            if self.cancel.is_set():
                return {'status': 'stopping', 'timer': name,
                        **refusal(1, 'Daemon is stopping; no maintenance was queued.',
                                  'Retry this command after the daemon restarts.')}
            if not self.started:
                detail = 'Daemon recovery has not finished; no maintenance was queued.'
                fix = 'Retry this command after startup recovery finishes; inspect subfleet daemon logs if it persists.'
                return {'status': 'recovering', 'timer': name, 'detail': detail, **refusal(1, detail, fix)}
            if self._cycle_running(name):
                return {'status': 'already-running', 'timer': name}
            self._running.add(name)
        # C-3.7: the store write happens outside `_lock` (see `mark`). The name
        # is already running, so no tick starts it meanwhile; a failed write
        # gives it back rather than leaving it "already-running" for good.
        try:
            self.store.add_event('timer.requested', data={'timer': name, 'target': target})
        except BaseException:
            with self._lock:
                self._running.discard(name)
            raise
        callback = (lambda: self.reset_credits_cycle(target=target)) if name == 'reset_credits' else None
        (self._cards if name == 'claude_cards' else self._cycles).submit(self._run_worker, self._run, name, callback)
        return {'status': 'scheduled', 'timer': name, 'target': target}

    def _run_worker(self, function, *args):
        with helper_policy(self.policy, withheld=self._withheld):
            return function(*args)

    def _run(self, name, callback=None):
        error = None
        result = None
        try:
            result = (callback or getattr(self, name + '_cycle'))()
            if name == 'probe':
                error = self._cycle_error
        except Exception as exc:
            error = type(exc).__name__
            if name != 'reset_credit_listing':
                self.store.add_event('timer.error', data={'timer': name, 'error_type': error})
        finally:
            if name == 'probe':
                # The automatic cadence starts at cycle completion. Every
                # subsequent cycle reads each usable lane; operator requests
                # may start another cycle before the automatic deadline.
                with self._lock:
                    interval = self.intervals[name]
                    self._due[name] = time.monotonic() + interval
                    next_due = iso(self.now() + timedelta(seconds=interval))
                    self._status[name]['next_due'] = next_due
                    # These passes run inside probe_cycle, so their displayed
                    # deadlines must follow its completion-based schedule too.
                    # Preserve last_run/error if the cycle failed before them.
                    companions = []
                    for companion in ('reset_credits', 'alerts'):
                        self._status[companion]['next_due'] = next_due
                        companions.append({'timer': companion, **self._status[companion]})
                for data in companions:             # outside `_lock` (C-3.7, see `mark`)
                    self.store.add_event('timer.run', data=data)
            # Credit listing state lives in memory. For the hot mirror, only
            # record a pass that changed something or failed.
            self.mark(name, error=error,
                      persist=name != 'reset_credit_listing' and
                      (name != 'mirror_hot' or error is not None or bool(result)))
            with self._lock:
                self._running.discard(name)

    def mirror_cycle(self):
        """One desktop sidebar pass (C-23.28). Never calls a provider.

        The pass records itself in its own sidecar as it starts and again as it
        ends, so `doctor` judges the mirror from that file rather than from this
        timer's `last_run` — a pass that hangs must read as in flight for thirty
        minutes, not as a timer that merely has not reported yet.
        """
        from .sessions.mirror import options_from
        self._mirror_engine().run_once(options_from(self.policy))

    def mirror_hot_cycle(self):
        """One hot sidebar pass (C-23.28): spread sessions and sync changed flags.

        Returns whether it changed anything, which is what decides whether this
        run is worth a `timer.run` event.
        """
        from .sessions.mirror import options_from
        result = self._mirror_engine().run_hot(options_from(self.policy))
        return result.changed or result.state not in ('ok',)

    def _mirror_engine(self):
        from .sessions.mirror import Mirror
        if self._session_mirror is None:
            self._session_mirror = Mirror(self.root, self.policy, now=self.now, cancel=self.cancel)
        return self._session_mirror

    def current_demand(self, *, record=True, errors=None):
        """C-23.16 (a): the waiting jobs, as admission judges them, or None if unknown.

        A reader that raises is no demand. Its type is appended to `errors`
        if given. A preview passes `record=False` to skip the event (C-19.1).
        """
        if self.demand is None:
            return None
        try:
            return list(self.demand())
        except Exception as exc:
            if errors is not None:
                errors.append(type(exc).__name__)
            if record:
                self.store.add_event('timer.error', data={'timer': 'reset_credits', 'stage': 'demand',
                                                          'error_type': type(exc).__name__})
            return None

    def evaluate_resets(self, snapshot, *, target=None, expiry_only=False):
        """C-23.16: one reset-credit evaluation, demand read only if it is needed.

        The timer and an operator's `reset codex <lane>` (`target`) use the
        same waiting demand after the expiry check. The operator names the one
        lane a credit may go on. A failed demand read yields `demand-error`
        with its `error_type`. The error travels with this call, so a preview
        on another thread cannot relabel it. The daemon's clock goes with it:
        the lanes are judged again at the spend (C-23.16 (c), (d), (h)).

        An offline probe cycle runs only expiry verification; usage on held
        lanes was not read, so it says nothing about their entitlement endpoint.
        """
        errors = []
        result = self.actions.evaluate(snapshot, now=self.now(), cancel=self.cancel,
                                       deadline=time.monotonic() + 60, target_lane_id=target,
                                       demand=lambda: self.current_demand(errors=errors), clock=self.now,
                                       expiry_only=expiry_only)
        if errors and result.get('status') in ('no-demand', 'demand-changed'):
            result = {**result, 'status': 'demand-error', 'error_type': errors[-1]}
        return result

    def reset_credit_listing_cycle(self):
        """C-23.16 (h): refresh the cached credit listings without waiting demand."""
        if 'reset_credit_listing' not in self.intervals or self.cancel.is_set():
            return
        settings = self.actions.describe()
        if not settings['automatic'] or settings['inhibited_by']:
            return
        deadline = time.monotonic() + 60
        if self.actions.list_expiries(self.snapshot(), now=self.now(), deadline_mono=deadline,
                                      cancel=self.cancel, clock=self.now) and not self.cancel.is_set():
            self.publish_status(self.snapshot())

    def reset_credits_cycle(self, *, target=None):
        snapshot = self.snapshot()
        result = self.evaluate_resets(snapshot, target=target)
        if result.get('status') == 'confirmed':
            lane_id = result['lane_id']
            row = next(row for row in snapshot['lanes'] if row['lane_id'] == lane_id)
            count = row.get('reset_credits_remaining')
            balance = {'action_id': result['action_id'],
                       'remaining': max(0, count - 1) if isinstance(count, int) else None}
            self.store.add_event('reset-credit.balance', lane_id=lane_id, data=balance)
            self.balances[lane_id] = balance
        self.store.add_event('timer.reset-credit', data=result)
        self.publish_status(self.snapshot())
        return result

    def publish_status(self, snapshot):
        """C-18.1, C-18.2, C-29.6: the one way `status.json` is written.

        Runs on a timer worker, never the control loop or a request thread. It
        adds what the snapshot lacks: batch labels for the displayed jobs, the
        conversation summary (read through its own read-only connection,
        `conversations.store.status_summary`), and the policy's short name for
        each Claude model id, which labels model-scoped windows. Last, and for
        the menu alone, it lays the probe leases admission honours
        (`fence_probes`): the reset-credit policy and the alerts judge the
        snapshot as it was built, so the slot an admission probe or a keepalive
        holds for its seconds neither triggers a credit nor raises an alert.

        The conversation reader never stops the file being written: it answers
        a store it cannot read with `available: false`, and anything it raises
        instead is published the same way, under the exception's name (C-29.6:
        unknown, never zeros), so lanes and jobs still reach the menu.
        """
        from .conversations.store import status_summary
        from .status_json import attach_batches, write_status
        attach_batches(self.store, snapshot)
        try:
            snapshot['conversations'] = status_summary(self.root)
        except Exception as exc:   # noqa: BLE001 - the file must still be written
            snapshot['conversations'] = {'available': False, 'error': type(exc).__name__}
        snapshot['model_names'] = {entry['id']: short for short, entry in self.policy.get('models', {}).items()
                                   if isinstance(entry, dict) and entry.get('id')}
        self.fence_probes(snapshot)
        snapshot['alerts'] = self.alerts.active()          # C-18.4: every publication
        if 'claude_cards' not in snapshot:
            snapshot['claude_cards'] = self.cards_view()   # C-9.10: every publication
        snapshot['credit_expiry_status'] = self.actions.expiry_status()
        return write_status(self.root, snapshot, now=self.now())

    def probe_rows(self):
        """C-3.7, C-18.1: the probe leases and each holder's newest record, as
        `snapshot` reads them inside the store snapshot its rows come from, and
        as `Daemon._capacity_rows` reads them for admission."""
        leases = self.store.query(capacity.PROBE_LEASES)
        return {'leases': leases, 'records': {row['holder']: self.probe_record(row['holder'])
                                              if self.probe_record is not None else None for row in leases}}

    def fence_probes(self, view):
        """C-18.1: lay the probe leases admission honours over a view `enrich_view` judged.

        A lane whose slot a probe holds (a quarantined probe's for hours, C-5.7a)
        otherwise reads as dispatchable in status.json while admission refuses
        it. The leases are those `snapshot` read with the view's rows, in one
        committed state as admission reads them (C-3.7; a view without them
        reads them now), and are laid as `Daemon._capacity_view` lays them
        before `enrich_view`. They can only add a lane to `unavailable_lanes`
        and probes to `reserved_probes`, and `enrich_view` finds a lane
        dispatchable only while it is outside the one and the fleet is below its
        cap, if it has one, with the other, so clearing the verdict of each lane
        they reach is `enrich_view` judging again.
        """
        rows = view.pop('probe_rows', None) or self.probe_rows()
        capacity.mark_probe_leases(view, rows['leases'], rows['records'].get)
        full = self.fleet_full(view)
        for row in view['lanes']:
            if full or row['lane_id'] in view['unavailable_lanes']:
                row['dispatchable'] = False
        return view

    def fleet_full(self, view):
        """C-6.4: every active attempt and every probe's reservation counts toward
        `max_active_attempts`, when the policy sets one."""
        fleet_cap = policy_cap(self.policy.get('caps', {}), 'max_active_attempts')
        return (fleet_cap is not None and
                sum(view.get('in_flight', {}).values()) + view.get('reserved_probes', 0) >= fleet_cap)

    # --- Claude limit-reset cards and promotional credits (C-9.10) -----------

    def cards_view(self):
        """The card snapshot as status, `status.json` and alerts read it. A
        file that cannot be read is an empty view, never a failed publication;
        a sensor switched off shows nothing, so no alert outlives its reads."""
        if not claude_cards.settings(self.policy)['enabled']:
            return {'read_at': None, 'accounts': [], 'warnings': [], 'disabled': True}
        try:
            return claude_cards.load_view(self.root, self.policy, self.now())
        except Exception as exc:                        # noqa: BLE001 - see docstring
            return {'read_at': None, 'accounts': [], 'warnings': [], 'error_type': type(exc).__name__}

    def _card_lanes(self):
        """C-9.10: the Claude lanes, each marked `held` when an operator hold is in force.

        A hold is read from the closures and from its own `lane.held` and
        `lane.released` events. `Store.put_closure` now keeps a hold's row apart
        from any limit (C-9.6, D-HOLD1), but in a store written before that, a
        hold that ended before an open provider limit on the account scope left
        no `operator-hold` row, though it is in force. Releasing such a hold
        changes no row and so writes no `lane.released` event; the hold then
        lasts until its own end, which errs toward spending nothing.
        """
        now = iso(self.now())
        held = {row['lane_id'] for row in self.store.query(
            "SELECT DISTINCT lane_id FROM closures WHERE reason='operator-hold' AND released_at IS NULL AND until_at>?",
            (now,))}
        until = {}
        for row in self.store.query("SELECT lane_id,kind,data_json FROM events WHERE kind IN ('lane.held','lane.released') "
                                    "ORDER BY event_id"):
            if row['kind'] == 'lane.released':
                until.pop(row['lane_id'], None)
                continue
            try:
                value = json.loads(row['data_json'] or '{}').get('until')
            except ValueError:
                continue
            if isinstance(value, str) and value > until.get(row['lane_id'], ''):
                until[row['lane_id']] = value
        held |= {lane_id for lane_id, value in until.items() if value > now}
        return [{'lane_id': row['lane_id'], 'identity': row['identity'], 'label': row['label'],
                 'account_key': row['account_key'], 'enabled': bool(row['enabled']),
                 'held': row['lane_id'] in held}
                for row in self.store.query("SELECT lane_id,identity,label,account_key,enabled FROM lanes "
                                            "WHERE provider='claude' ORDER BY created_at,rowid")]

    def _withheld(self) -> frozenset[str]:
        """D-ENV2: what the timers' launches and helper subprocesses withhold, read at
        each: the daemon's set (`Daemon._withheld_references`), else the stored lanes'."""
        return frozenset(self.references() if self.references else withheld_references(self.store.list_lanes()))

    def _provider_environment(self) -> ProviderEnvironment:
        """The daemon's launch selection: no lane's credential reference (D-ENV1)."""
        return ProviderEnvironment(self.policy, references=self._withheld)

    def _card_sensor(self):
        if self._cards_sensor is None:
            from .adapters.claude import ENROLL_MODEL, ENROLL_PROMPT, home_login
            claude_bin = getattr(self.adapter_factory('claude'), 'claude_bin', 'claude')
            # C-23.47: the CLI renews its own login when it runs; one minimal
            # turn under the login's folder is the heal, and the sensor only
            # reads the store the CLI wrote.
            self._cards_sensor = claude_cards.Sensor(
                login_reader=home_login,
                heal=lambda home: claude_cards.heal_turn(home, claude_bin=claude_bin, model=ENROLL_MODEL,
                                                         prompt=ENROLL_PROMPT, cancel=self.cancel,
                                                         environment=self._provider_environment()),
                now=self.now)
        return self._cards_sensor

    def claude_cards_cycle(self):
        """C-9.10: read every login's cards, credits and plan; publish the snapshot.

        Its requests are GETs, never a claim: no code path here or in
        `claude_cards` can redeem a card or claim a credit. It is not free of
        cost: it may spend one heal turn (C-23.47) on each expired login that
        backs a lane, unless an operator hold covers one of its lanes, at most
        once per `claude_cards.heal_interval_min` per login. Usage reads are
        paced with the probe's (C-9.9).
        """
        if self.cancel.is_set():
            return None
        config = claude_cards.settings(self.policy)
        path = self.root / claude_cards.SNAPSHOT_FILE
        previous = claude_cards.read_snapshot(path)
        snapshot = claude_cards.refresh(
            self._card_sensor(),
            logins=claude_cards.discover_logins(claude_cards.logins_folder(self.root, self.policy)),
            lanes=self._card_lanes, previous=previous, heal=bool(config['heal']),
            heal_after_s=float(config['heal_interval_min']) * 60, pace=self._pace_usage,
            stop=self.cancel.is_set, checkpoint=lambda partial: claude_cards.write_snapshot(path, partial))
        claude_cards.write_snapshot(path, snapshot)
        summary = {'read_at': snapshot['read_at'],
                   'accounts': {row['login']: {'status': row.get('status'), 'lanes': row.get('lanes', []),
                                               'unused': sum(grant['resets_left'] for grant in
                                                             claude_cards.unused_cards(row, self.now()))}
                                for row in snapshot['accounts']},
                   'heals': sorted(row['login'] for row in snapshot['accounts'] if row.get('healed'))}
        self.store.add_event('timer.claude-cards', data=summary)
        return summary

    def stop(self):
        with self._lock:
            self.cancel.set()
        self._cycles.shutdown(wait=True, cancel_futures=True)
        self._agy.shutdown(wait=True, cancel_futures=True)
        self._lanes.shutdown(wait=True, cancel_futures=True)
        self._mirror.shutdown(wait=True, cancel_futures=True)
        self._cards.shutdown(wait=True, cancel_futures=True)

    def record_auth_dead(self, lane_id):
        meta = {'verdict': 'auth-dead', 'probe_status': 'auth-dead'}
        self.store.add_event('timer.verdict', lane_id=lane_id, data=meta)
        self._set_verdict(lane_id, meta)

    def _set_verdict(self, lane_id, verdict):
        """Replace a lane's verdict whole; None removes it."""
        with self._verdicts:
            if verdict is None:
                self.metadata.pop(lane_id, None)
            else:
                self.metadata[lane_id] = verdict

    def _epoch(self, lane):
        try:
            # Only a regular file, never waiting in open(): Timers.stop() waits for this worker.
            raw = json.loads(read_regular(Path(lane.home or lane.credential.ref).expanduser() / 'auth.json'))
        except (OSError, ValueError, TypeError, RecursionError):
            return lane.credential.epoch
        # A file that is not an object (`[]`, `null`) has no refresh either. Its `.get`
        # raised AttributeError, which failed every cycle and left this lane unread.
        return raw.get('last_refresh', lane.credential.epoch) if isinstance(raw, dict) else lane.credential.epoch

    def _identities(self):
        # Binding order, not lane-number lexicography, defines canonical identity.
        rows = self.store.query('SELECT * FROM lanes ORDER BY created_at,rowid')
        seen = {}
        for row in rows:
            if row['enabled'] and self.store.one("SELECT 1 FROM closures WHERE lane_id=? AND reason='auth-dead' AND released_at IS NULL", (row['lane_id'],)):
                self.store.update_lane(row['lane_id'], enabled=0)
                row['enabled'] = False
                data = {'verdict': 'auth-dead', 'probe_status': 'auth-dead'}
                self.store.add_event('timer.verdict', lane_id=row['lane_id'], data=data)
                self._set_verdict(row['lane_id'], data)
            if not row['enabled']:
                continue
            first = seen.setdefault(row['account_key'], row)
            if first['lane_id'] != row['lane_id']:
                with self.store.transaction('lane.noncanonical', lane_id=row['lane_id']):
                    self.store.update_lane(row['lane_id'], enabled=0)
                    data = {'identity_status': 'non-canonical', 'duplicate_of': first['home'] or first['lane_id'],
                            'verdict': 'duplicate', 'home': row['home']}
                    self.store.add_event('timer.verdict', lane_id=row['lane_id'], data=data)
                self._set_verdict(row['lane_id'], data)
        # Desktop Codex identity is observed read-only; it is never a lane.
        try:
            from .adapters.codex import _identity, _read_auth
            from .home_paths import codex_app_home
            identity = _identity(_read_auth(codex_app_home()))
            self._app_account = 'codex:' + str(identity.get('account_id') or identity.get('email') or '')
        except (OSError, ValueError):
            self._app_account = None

    def _never_read(self, lane_id):
        """C-18.1: a lane no timer reads, busy or idle: disabled, not v2's, the desktop's, held or `auth-dead`."""
        current = self.store.get_lane(lane_id)
        if not current or not current.enabled or current.owner != 'v2' or current.desktop:
            return True
        return bool(self.store.one("SELECT 1 FROM closures WHERE lane_id=? AND reason IN ('auth-dead','operator-hold') AND released_at IS NULL AND until_at>?", (lane_id, iso(self.now()))))

    def _claim(self, lane, purpose):
        """C-18.1, C-18.3: `slot:0` for an idle lane, `BUSY` for one at work, None for one never read.

        One transaction judges the lane, so idle and busy are decided against one
        state. Whether the lane is read at all is asked before its occupancy.
        """
        holder = 'probe:timer:' + str(uuid4())
        with self.store.transaction('timer.reserved', lane_id=lane.lane_id):
            if self._never_read(lane.lane_id):
                return None
            if (self.store.one("SELECT 1 FROM attempts WHERE lane_id=? AND state IN ('reserved','starting','running','finalizing')", (lane.lane_id,))
                    or self.store.one('SELECT 1 FROM leases WHERE lease_key LIKE ?', (f'lane:{lane.lane_id}:%',))):
                return BUSY
            self.store.acquire_lease(f'lane:{lane.lane_id}:slot:0', holder)
            self.store.add_event('timer.reservation', lane_id=lane.lane_id,
                                 data={'holder': holder, 'purpose': purpose})
        with self._lock:
            self.active_holders.add(holder)
        return holder

    def _reserve(self, lane, purpose):
        """A timer turn's hold (a keepalive): `slot:0` on an idle lane, else None."""
        claim = self._claim(lane, purpose)
        return None if claim is BUSY else claim

    def _release(self, holder, *, quarantined=False):
        if not quarantined:
            self.store.release_leases(holder)
        with self._lock:
            self.active_holders.discard(holder)

    def _turn(self, lane, purpose, holder, timeout):
        if lane.provider == 'agy' or not self.turn:
            return Outcome(OutcomeClass.UNKNOWN, 'guardian turn unavailable')
        return self.turn(lane, purpose, holder, cancel=self.cancel, deadline=time.monotonic() + timeout)

    def _read_probe(self, adapter, lane, env):
        # urllib has socket deadlines. An injected/misbehaving opener is fenced
        # too: four outstanding reads maximum, one per home, no late DB writes.
        key = lane.lane_id
        with self._lock:
            if key in self._io_busy or (lane.provider != 'agy' and not self._io_slots.acquire(blocking=False)):
                raise TimeoutError("probe reader still occupied")
            self._io_busy.add(key)
        done, values = threading.Event(), []
        def read():
            try:
                if hasattr(adapter, 'probe_status'):
                    values.append(adapter.probe_status(lane, env))
                else:
                    readings = adapter.probe(lane, env)
                    values.append({'status': 'ok' if readings else 'unknown', 'readings': readings})
            except BaseException as exc:
                values.append(exc)
            finally:
                with self._lock:
                    self._io_busy.discard(key)
                if lane.provider != 'agy':
                    self._io_slots.release()
                done.set()
        threading.Thread(target=self._run_worker, args=(read,), daemon=True, name='subfleet-usage-read').start()
        # agy's usage comes from a program that starts anew for each question, not from one web request.
        deadline = time.monotonic() + min(65 if lane.provider == 'agy' else 15,
                                          self.policy.get('caps', {}).get('probe_timeout_s', 60))
        while not done.wait(.02):
            if self.cancel.is_set() or time.monotonic() >= deadline:
                raise TimeoutError("usage deadline")
        if isinstance(values[0], BaseException):
            raise values[0]
        return values[0]

    def request_agy(self, lane):
        with self._lock:
            prior = self._agy_reads.get(lane.lane_id)
            if self.cancel.is_set() or (prior and not prior.done()) or self._usage_wait(lane):
                return
            self._agy_reads[lane.lane_id] = self._agy.submit(self._run_worker, self._read_agy, lane)

    def wait_agy(self):
        with self._lock:
            pending = list(self._agy_reads.values())
        for future in pending:
            future.result(timeout=5)

    def _read_agy(self, lane):
        if self.cancel.is_set() or lane.lane_id in self._io_busy:
            return
        holder = self._reserve(lane, 'probe')
        if not holder:
            return
        try:
            lane = self.store.get_lane(lane.lane_id)
            try:
                probe = self._read_probe(self.adapter_factory('agy'), lane, {})
            except TimeoutError:
                probe = {'status': 'unknown', 'readings': (), 'reason': 'agy-slow'}
            except Exception:
                probe = {'status': 'unknown', 'readings': ()}
            if not self.cancel.is_set():
                self._persist(lane, probe)
        finally:
            self._release(holder)
        if self.wake_admission and not self.cancel.is_set():
            self.wake_admission()

    def _probe_lane(self, lane):
        if lane.provider not in ('codex', 'claude', 'agy'):
            raise ValueError("unknown usage provider")
        if self.cancel.is_set() or lane.lane_id in self._io_busy:
            return None
        previous = self.metadata.get(lane.lane_id, {})
        epoch = self._epoch(lane) if lane.provider == 'codex' else lane.credential.epoch
        if previous.get('revoked_epoch') == epoch:
            return None
        # C-18.1: a cycle reads every usable lane, even when an operator requests
        # another cycle immediately. The cycle's completion-based cadence owns
        # scheduling; an attempt's reading or the preceding probe never skips it.
        until = previous.get('retry_after_until')
        if until and self.now() < instant(until):
            return None     # C-9.9: the usage endpoint asked us to wait
        if self._usage_wait(lane):
            return None
        holder = self._claim(lane, 'probe')
        if holder is BUSY:
            if lane.provider == 'agy':
                return None  # Finalization refreshes the login after the answer is judged.
            # C-18.3: both providers have usage sensors that spend no turn. Read
            # beside the attempts, without holding a lease or healing a token.
            # Defer all busy reads until the idle homes have healed, published
            # and released their slots. Busy pacing/network calls must not
            # extend any idle lane's unavailability (C-18.3).
            return lane, None, BUSY
        if not holder:
            return None
        quarantined = False
        try:
            if lane.provider == 'agy':
                adapter = self.adapter_factory('agy')
                probe = self._read_probe(adapter, lane, resolve_credential(lane.credential))
            elif lane.provider == 'codex':
                adapter = self.adapter_factory('codex')
                if hasattr(adapter, 'timeout'):
                    adapter.timeout = min(15, self.policy.get('caps', {}).get('probe_timeout_s', 60))
                env = resolve_credential(lane.credential)
                probe = self._read_probe(adapter, lane, env)
                if probe.get('status') == 'expired-token':
                    heals = self._latest('timer.heal')
                    prior = heals.get(lane.lane_id, {})
                    if prior.get('epoch') != epoch and (not prior.get('at') or (self.now() - instant(prior['at'])).total_seconds() >= 1200):
                        # Commit the single allowance before launching the CLI.
                        self.store.add_event('timer.heal', lane_id=lane.lane_id, data={'epoch': epoch, 'at': iso(self.now())})
                        outcome = self._turn(lane, 'heal', holder, 60)
                        quarantined = outcome.evidence.get('probe_quarantined', False)
                        if 'revoked' in outcome.detail.lower():
                            probe = {'status': 'revoked', 'readings': (), 'revoked_epoch': epoch}
                        elif not quarantined:
                            probe = self._read_probe(adapter, lane, env)
                if probe.get('status') in ('revoked', 'auth-revoked'):
                    probe['revoked_epoch'] = epoch
                if probe.get('status') == 'expired-token' and \
                        self._latest('timer.heal').get(lane.lane_id, {}).get('epoch') == epoch:
                    # C-11.8: the one heal this credential epoch allows has run and left
                    # the token expired; only a new login (a new epoch) ends it now.
                    probe['heal_spent'] = True
            else:
                # C-9.9: the periodic Claude probe is the usage endpoint, never a
                # model turn (a turn on a Fable-bearing account spends the shared
                # week). The pre-launch probe (C-11.4) and keepalive still spend one.
                adapter = self.adapter_factory('claude')
                env = resolve_credential(lane.credential)
                self._pace_usage()
                probe = self._read_probe(adapter, lane, env)
                if probe.get('status') == 'expired-token' and lane.credential.kind == 'home':
                    # C-23.47 for Claude homes: the CLI refreshes its own keychain
                    # login when it runs, so one minimal turn under this home heals
                    # it; at most one such turn per 20 minutes per credential epoch.
                    heals = self._latest('timer.heal')
                    prior = heals.get(lane.lane_id, {})
                    if prior.get('epoch') != epoch or (not prior.get('at') or (self.now() - instant(prior['at'])).total_seconds() >= 1200):
                        self.store.add_event('timer.heal', lane_id=lane.lane_id, data={'epoch': epoch, 'at': iso(self.now())})
                        outcome = self._turn(lane, 'heal', holder, 60)
                        quarantined = outcome.evidence.get('probe_quarantined', False)
                        if not quarantined:
                            self._pace_usage()
                            probe = self._read_probe(adapter, lane, env)
                if probe.get('retry_after_s'):
                    probe['retry_after_until'] = iso(self.now() + timedelta(seconds=int(probe['retry_after_s'])))
            return self._probe_result(lane, probe, None)
        except (TimeoutError, OSError) as exc:
            return self._probe_result(lane, {'status': 'network-error', 'readings': (), 'error_type': type(exc).__name__}, None)
        except Exception as exc:
            return self._probe_result(lane, {'status': 'unknown', 'readings': (), 'error_type': type(exc).__name__}, None)
        finally:
            self._probe_holders[lane.lane_id] = (holder, quarantined)

    def _usage_wait(self, lane):
        until = self._usage_backoff.get(lane.lane_id, {}).get('next_read_at')
        return bool(until and self.now() < instant(until))

    def _probe_result(self, lane, probe, opened):
        if lane.provider == 'claude' and (probe.get('status') not in ('ok', 'limited') or not probe.get('readings')):
            # Reuse the existing completion-based probe cadence. Retry-After
            # may lengthen it; no invented provider reading or auth latch.
            delay = max(self.intervals['probe'], int(probe.get('retry_after_s') or 0))
            # Policy intervals may be fractional. Whole-second truncation
            # would let a requested repeat beat both cadence and Retry-After.
            until = (self.now() + timedelta(seconds=delay)).astimezone(timezone.utc)
            data = {'next_read_at': until.isoformat().replace('+00:00', 'Z'),
                    'status': probe.get('status', 'unknown')}
            self.store.add_event('timer.usage-backoff', lane_id=lane.lane_id, data=data)
            self._usage_backoff[lane.lane_id] = data
        return lane, {**probe, 'probed_at': iso(self.now())}, opened

    def _busy_read(self, lane):
        """C-18.3: a busy Claude or Codex lane's usage read beside its attempts.

        The usage GET alone. It takes no lease and writes no reservation, so it
        never holds a slot a job could take, and it runs no heal turn: the lane's
        attempts renew its token. It goes through the per-lane read fence an idle
        read does (`_read_probe`). The newest event as it starts travels with the
        result, so that publishing it never releases a limit reported after it
        (`_mark`, `_publishable`). Whatever the mark's query, the adapter or the
        request raises is a read that failed, never a cycle that failed.
        """
        if self.cancel.is_set() or self._never_read(lane.lane_id) or self._usage_wait(lane):
            return None
        opened = 0
        try:
            opened = self._mark()
            adapter = self.adapter_factory(lane.provider)
            if hasattr(adapter, 'timeout'):
                adapter.timeout = min(15, self.policy.get('caps', {}).get('probe_timeout_s', 60))
            if lane.provider == 'claude':
                self._pace_usage()
            probe = {**self._read_probe(adapter, lane, resolve_credential(lane.credential))}
            if lane.provider == 'claude' and probe.get('retry_after_s'):
                probe['retry_after_until'] = iso(self.now() + timedelta(seconds=int(probe['retry_after_s'])))
        except (TimeoutError, OSError) as exc:
            probe = {'status': 'network-error', 'readings': (), 'error_type': type(exc).__name__}
        except Exception as exc:
            probe = {'status': 'unknown', 'readings': (), 'error_type': type(exc).__name__}
        return self._probe_result(lane, probe, opened)

    def _mark(self):
        """The newest event as a busy read starts: a mark no later limit report slips past.

        `put_closure` keeps one open closure per lane, scope and kind (a hold
        or a limit). It extends that row in place, and a limit reported again
        that ends no later changes nothing in it. Every report leaves a `closure.recorded` event all the
        same (`Store.put_closure`), whoever made it: an attempt, a conversation
        turn, an admission probe, an operator's hold. Retention prunes jobs and
        their attempts, never events, so it cannot take the trace away.
        """
        return (self.store.one('SELECT MAX(event_id) AS mark FROM events') or {}).get('mark') or 0

    def _publishable(self, lane, probe, opened):
        """C-18.3: what a busy read may publish, judged as it is published.

        None publishes nothing. A Claude 429 publishes its Retry-After cooldown
        only; existing provider readings keep their original observation times.
        A credential verdict (`auth-dead`, `revoked`,
        `expired-token`, `no-auth`) or a failed read is never published from a
        busy lane: its attempts are renewing its token as it is read, and they
        report a dead credential themselves (C-23.44). A credential naming
        another account is published as an idle read publishes it (no provider
        readings, the lane disabled). Nothing is published for a lane that
        `_claim` would no longer read: disabled, transferred, made the desktop's
        or held since the read. (A lane's binding never changes; `Store.put_lane`.)

        False publishes the readings and the verdict but releases no closure and
        settles no reset credit: a limit was reported on the lane after the read
        began (a closure recorded, extended, or reported again), and an older
        answer must not undo a newer limit. The next cycle reads again. True
        publishes everything an idle read would.
        """
        account = probe.get('account_key')
        mismatch = bool(account) and account != lane.account_key
        cooldown = (lane.provider == 'claude' and probe.get('status') == 'rate-limited'
                    and bool(probe.get('retry_after_until')))
        if not mismatch and probe.get('status') not in ('ok', 'limited') and not cooldown:
            return None
        if self._never_read(lane.lane_id):
            return None
        return not self.store.one("SELECT 1 FROM events WHERE kind='closure.recorded' AND event_id>? AND lane_id=? LIMIT 1",
                                  (opened, lane.lane_id))

    def _pace_usage(self):
        """C-9.9: one usage read at a time, `reserve.usage_spacing_s` apart."""
        spacing = float((self.policy.get('reserve') or {}).get('usage_spacing_s', 3))
        with self._usage_lock:
            now = time.monotonic()
            wait = max(0.0, self._usage_next - now)
            self._usage_next = max(now, self._usage_next) + spacing
        if wait > 0:
            self.cancel.wait(wait)

    def _publish_busy(self, lane, probe, opened):
        """C-18.3: judge a busy read and publish it in one transaction; what `_publishable` judged.

        None was not published, False was published with nothing released (a
        newer limit fenced it), True was published whole.

        No slot keeps the lane's attempts away, so the store's write lock does:
        nothing can report a limit, disable the lane or hold it between the
        judgement and the commit. A publication that raises rolls back whole,
        the settlement with it, and the verdict the lane had is put back while
        the lock is still held. When it is the commit that fails, the lock is
        already gone, and the verdict is put back only if nothing has replaced
        this publication's since.
        """
        before = wrote = missing = object()
        try:
            with self.store.transaction('timer.busy-read', lane_id=lane.lane_id):
                before = self.metadata.get(lane.lane_id)       # under the lock an attempt's verdict needs
                try:
                    releases = self._publishable(lane, probe, opened)
                    if releases is not None:
                        self._persist(lane, probe, releases=releases)
                except BaseException:
                    self._set_verdict(lane.lane_id, before)
                    raise
                wrote = self.metadata.get(lane.lane_id)
        except BaseException:
            # The commit itself failed, after the store lock was let go. Put the
            # old verdict back only if this publication's is still the one in
            # place, checked and replaced as one step: an attempt's verdict
            # recorded since stays.
            with self._verdicts:
                if wrote is not missing and wrote is not before and self.metadata.get(lane.lane_id) is wrote:
                    self._set_verdict(lane.lane_id, before)
            raise
        return releases

    def _persist(self, lane, probe, *, releases=True):
        """Publish one read: readings, closures, settlement, then the verdict.

        `releases=False` (a busy read that a newer closure contradicts, C-18.3)
        keeps every closure and reset credit as it stands.
        """
        at = iso(self.now())
        status = probe.get('status', 'unknown')
        outcome = probe.get('outcome')
        readings = tuple(Reading(**r) if isinstance(r, dict) else r for r in probe.get('readings', ()))
        if lane.provider == 'agy':
            reason = probe.get('reason')
            if status not in ('ok', 'limited'):
                data = {'next_read_at': (self.now() + timedelta(seconds=60)).isoformat(),
                        'status': status}
                self.store.add_event('timer.usage-backoff', lane_id=lane.lane_id, data=data)
                self._usage_backoff[lane.lane_id] = data
            probe = {k: probe[k] for k in ('status', 'limit_reached', 'readings', 'account_key') if k in probe}
            numeric = [r for r in readings if r.label == ReadingLabel.PROVIDER and r.utilization is not None]
            if numeric and status in ('limited', 'ok'):
                probe['limit_reached'] = any(r.utilization > .97 for r in numeric)
                status = probe['status'] = 'limited' if probe['limit_reached'] else 'ok'
        meta = {k: v for k, v in probe.items() if k not in ('readings', 'outcome', 'account_key', 'detail')}
        actual_account = probe.get('account_key')
        if lane.provider != 'agy' and actual_account and actual_account != lane.account_key:
            readings = ()
            meta['identity_status'] = 'mismatch'
            meta['observed_account_key'] = actual_account
            # C-11.2: the email the probe read is the other account's; the lane
            # must not answer to it as a pin name.
            if 'email' in meta:
                meta['observed_email'] = meta.pop('email')
            status = 'identity-mismatch'
            meta['reset_credits'] = {'available': None, 'applicable': None}
        previous = self.metadata.get(lane.lane_id, {})
        if 'email' not in meta and previous.get('email') and status != 'identity-mismatch':
            # C-11.2: a probe that could not read the account (a network error)
            # does not unname it; the pin roster and the view keep the email the
            # last answering probe reported for this credential.
            meta['email'] = previous['email']
        meta['probe_status'] = status
        meta['verdict'] = {'ok': 'ok', 'auth-dead': 'auth-dead', 'revoked': 'auth-revoked',
                           'expired-token': 'auth-suspect'}.get(status, status)
        if lane.provider == 'agy' and status == 'unknown':
            safe = ('agy-signed-out', 'agy-slow', 'agy-version', 'agy-command', 'agy-settings',
                    'agy-accounts', 'agy-hooks', 'agy-salt', 'agy-salt-file')
            meta['verdict'] = reason if reason in safe else 'agy-usage'
            meta['agy_unknown_since'] = previous.get('agy_unknown_since') or self.now().isoformat()
        if status != 'identity-mismatch' and releases:
            self.actions.settle_by_usage(lane.lane_id, probe, now=self.now())
        with self.store.transaction('timer.probe', lane_id=lane.lane_id) as tx:
            if lane.provider == 'agy' and actual_account:
                current = self.store.get_lane(lane.lane_id)
                if current.account_key != lane.account_key:
                    return
                if actual_account != current.account_key:
                    with self.store.transaction('agy.account-changed', lane_id=lane.lane_id,
                                                data={'old': current.account_key, 'new': actual_account}):
                        tx.execute("UPDATE lanes SET account_key=?,updated_at=? WHERE lane_id=?",
                                   (actual_account, at, lane.lane_id))
                    tx.execute("DELETE FROM readings WHERE lane_id=?", (lane.lane_id,))
                    tx.execute("UPDATE closures SET released_at=? WHERE lane_id=? "
                               "AND reason='provider-limit' AND released_at IS NULL", (at, lane.lane_id))

            if status in ('auth-dead', 'identity-mismatch'):
                self.store.update_lane(lane.lane_id, enabled=0)
            for reading in readings:
                self.store.add_reading(replace(reading, attempt_id=None))
            if not readings:
                self.store.add_reading(Reading(lane.lane_id, 'account', 'admission', None, None,
                                              ReadingLabel.UNKNOWN, 'probe', at))
            override = self.actions.confirmed_override(lane.lane_id, now=self.now())
            if status != 'identity-mismatch' and outcome and outcome.closure and not override:
                self.store.add_closure(outcome.closure)
            if status != 'identity-mismatch' and (probe.get('limit_reached') is True or status == 'limited') and not override:
                limiting = readings if lane.provider != 'agy' else [r for r in numeric if r.utilization > .97]
                reset = max((r.resets_at for r in limiting if r.resets_at), default=None)
                self.store.add_closure(Closure(lane.lane_id, 'account', reset or iso(self.now() + timedelta(hours=1)),
                    ClosureReason.PROVIDER_LIMIT, ClockSource.REPORTED if reset else ClockSource.GUESSED,
                    'agy-usage' if lane.provider == 'agy' else 'wham'))
            elif status == 'ok' and probe.get('limit_reached') is False and releases:
                # Release only after real server evidence of a reset, not absence of numbers.
                if any(r.label == ReadingLabel.PROVIDER and r.utilization is not None and r.utilization < 1 for r in readings):
                    with self.store.transaction('closure.reset') as tx:
                        tx.execute("UPDATE closures SET released_at=? WHERE lane_id=? AND scope='account' "
                                   "AND reason='provider-limit' AND released_at IS NULL "
                                   "AND (source_event IS NOT 'agy-notice' OR until_at<=?)", (at, lane.lane_id, at))
            self.store.add_event('timer.verdict', lane_id=lane.lane_id, data=meta)
        self._set_verdict(lane.lane_id, meta)

    def snapshot(self):
        at = self.now()
        # One committed state for the whole view. C-3.7: a read snapshot, not a
        # write transaction, and only for the reads: the view (every lane,
        # reading, closure, attempt and job) is built after it, holding nothing.
        with self.store.snapshot():
            rows = capacity.store_rows(self.store, now=at)
            extra = self.view_rows(rows['lanes'])
            # C-18.1: read with the rows; laid only for status.json, after the
            # reset-credit policy and the alerts judged the view (`publish_status`).
            probes = self.probe_rows()
        # C-10.3: the published capacity (status.json) judges the desktop lane as
        # admission does (review of PR #72's plan: without the signal it read the
        # lane excluded while admission placed work there).
        in_use = self.desktop_in_use() if self.desktop_in_use is not None else None
        view = capacity.build_view(**rows, now=at, reading_ttl_s=self.policy.get('caps', {}).get('reading_ttl_s', 120),
                                   desktop_in_use=in_use)
        view = self.enrich_view(view, extra)
        view['probe_rows'] = probes
        return view

    def view_rows(self, lanes=()):
        """What `enrich_view` reads from the store, to be read inside the snapshot
        the view's own rows come from (C-3.7). `lanes` are that snapshot's lane
        rows: the override context's lane lookups are answered from them, so the
        build reads nothing."""
        overrides = self.actions.override_context()      # read once for every lane (C-3.7)
        overrides['lanes'].update({row['lane_id']: Store.lane_from_row(row) for row in lanes})
        return {'enabled': self.store.query('SELECT * FROM lanes WHERE enabled=1 ORDER BY created_at,rowid'),
                'overrides': overrides}

    def merge_lane(self, row):
        """What the last probe found of a lane (`metadata`), laid over its row, as a view has it.

        C-6.3's check inside a reservation merges the lane rows it reads the same
        way. `metadata` is replaced whole per lane, never changed in place, so
        another thread reads one probe's finding or the next's."""
        row.update(self.metadata.get(row['lane_id'], {}))
        return row

    def enrich_view(self, view, rows=None):
        rows = rows or self.view_rows()
        # Re-enrolment creates a new lane id. The previous binding stays in the
        # ledger but no longer supplies the home's active credential condition.
        bindings = {}
        for lane in rows['enabled']:
            bindings[(lane['provider'], lane['home'] or lane['credential_ref'])] = lane['lane_id']
        overrides = rows['overrides']
        full = self.fleet_full(view)
        for row in view['lanes']:
            self.merge_lane(row)
            bound = bindings.get((row['provider'], row['home'] or row['credential_ref']))
            if not row['enabled'] and bound and bound != row['lane_id']:
                row['superseded_by'] = bound
            row['app_shadowed'] = row.get('app_shadowed', False) or row['account_key'] == getattr(self, '_app_account', None)
            row['probe'] = dict(self.metadata.get(row['lane_id'], {}), status=row.get('probe_status', 'unknown'))
            row['probe']['readings'] = row['readings']
            if capacity.credential_latched(row):
                view.setdefault('unavailable_lanes', {})[row['lane_id']] = 'credential-latched'
            row['reset_credits_remaining'] = (row.get('reset_credits') or {}).get('available')
            # The view's own clock, as `Daemon._pick` asks it: one view decides an
            # override once, so its readings are not relabelled here on one side of
            # the override's end and kept there on the other (C-6.3).
            override = self.actions.confirmed_override(row['lane_id'], now=view.get('now') or self.now(),
                                                       context=overrides)
            if override:
                balance = self.balances.get(row['lane_id'], {})
                if balance.get('action_id') == override['action_id']:
                    current, remaining = row['reset_credits_remaining'], balance.get('remaining')
                    row['reset_credits_remaining'] = min(current, remaining) if isinstance(current, int) and isinstance(remaining, int) else None
                row['reset_override'] = override
                row['verdict'] = 'admission-observed'
                for reading in row['readings']:
                    if reading['label'] == 'provider':
                        reading['label'] = 'stale-provider'
            measured = [r for r in row['readings'] if capacity.fresh_provider(r, now=self.now(),
                        reading_ttl_s=self.policy.get('caps', {}).get('reading_ttl_s', 120))]
            headroom_ok = override or not any(r['utilization'] >= 1 - self.policy.get('headroom_floor', .15) for r in measured if r['scope'] == 'account')
            caps = self.policy.get('caps', {})
            # C-6.4: no count caps unless the policy sets them; C-10.3: the desktop
            # login's lane is dispatchable while Claude Code is not using it.
            slot_cap = lane_slot_cap(caps, bool(measured) and not override)
            row['dispatchable'] = bool(headroom_ok and row['enabled'] and row['owner'] == 'v2' and not capacity.desktop_excluded(row) and
                                       not row['closures'] and row.get('revoked_epoch') is None and row.get('probe_status') not in ('auth-dead', 'revoked', 'expired-token', 'no-auth') and
                                       row['lane_id'] not in view.get('unavailable_lanes', {}) and
                                       (slot_cap is None or row['in_flight'] < slot_cap) and
                                       not full)
            if row['provider'] == 'agy':
                pins = self.policy.get('providers', {}).get('agy', {})
                if not all(pins.get(k) for k in ('binary', 'version', 'sha256')):
                    row.update(dispatchable=False, verdict='agy-settings')
                elif row.get('agy_unknown_since'):
                    row['dispatchable'] = False
                elif any(r['utilization'] > .97 for r in measured):
                    row.update(dispatchable=False, verdict='limited')
        return view

    def probe_cycle(self):
        if self.cancel.is_set():
            return
        # C-3.10: one bounded free-page step per existing probe cycle (normally
        # 60 s), before provider work. NONE stores return without issuing SQL.
        self.store.incremental_vacuum(cancel=self.cancel)
        self._cycle_error = None
        self._identities()
        # An immediately requested next cycle may inherit spacing from its
        # predecessor's last busy Claude read. Pay that wait before taking
        # ANY idle lease, including Codex's; it cannot extend an idle hold.
        with self._usage_lock:
            wait = max(0.0, self._usage_next - time.monotonic())
        if wait > 0:
            self.cancel.wait(wait)
        if self.cancel.is_set():
            return
        futures = []
        for lane in self.store.list_lanes():
            if lane.enabled and lane.owner == 'v2':
                if lane.provider == 'agy':
                    self.request_agy(lane)
                else:
                    futures.append(self._lanes.submit(self._run_worker, self._probe_lane, lane))
        # Every holder this cycle took is released, whatever raised: one lane's
        # failure must not leave another lane's `slot:0` held until a restart
        # (review of PR #72). All homes heal before any cycle reading or verdict
        # is published. A busy lane's read is judged as it is published (C-18.3);
        # what it may not publish, and what a newer limit fenced, is named on the
        # cycle's event.
        results, failure, deferred, fenced, busy = [], None, {}, [], []
        try:
            for future in as_completed(futures):
                try:
                    if (value := future.result()):
                        if value[2] is BUSY:
                            busy.append(value[0])
                        else:
                            results.append(value)
                except Exception as exc:           # re-raised once every holder is released
                    failure = failure or exc
            if self.cancel.is_set():
                return
            for lane, probe, opened in results:
                if opened is None:
                    self._persist(lane, probe)
                elif (published := self._publish_busy(lane, probe, opened)) is None:
                    deferred[lane.lane_id] = probe.get('status', 'unknown')
                elif not published:
                    fenced.append(lane.lane_id)
        finally:
            for holder, quarantined in self._probe_holders.values():
                self._release(holder, quarantined=quarantined)
            self._probe_holders.clear()
        if failure is not None:
            raise failure
        # The same four-worker/read fences apply, but no idle probe lease is
        # held across busy reads, their Claude pacing, or their publication.
        futures = [self._lanes.submit(self._run_worker, self._busy_read, lane) for lane in busy]
        busy_results = [value for future in as_completed(futures) if (value := future.result())]
        results.extend(busy_results)
        for lane, probe, opened in busy_results:
            if (published := self._publish_busy(lane, probe, opened)) is None:
                deferred[lane.lane_id] = probe.get('status', 'unknown')
            elif not published:
                fenced.append(lane.lane_id)
        if self.cancel.is_set():
            return
        # Every read counts here, published or not: a busy lane's network error
        # is as much evidence of being offline as an idle one's.
        self._cycle_error = next((p['error_type'] for _, p, _ in results if p.get('error_type')), None)
        codex = [p for lane, p, _ in results if lane.provider == 'codex']
        offline = bool(codex) and all(p.get('status') == 'network-error' for p in codex)
        snapshot = self.snapshot()
        # Offline still refuses every demand-driven spend, but not an enabled
        # expiry check: the unprobed held lanes may have healthy listings.
        if not offline or self.actions.describe()['automatic']:
            result = self.evaluate_resets(snapshot, expiry_only=offline)
            self.mark('reset_credits', error=result.get('error_type'), next_due=self.status()['probe']['next_due'])
            if result.get('status') == 'confirmed':
                row = next(row for row in snapshot['lanes'] if row['lane_id'] == result['lane_id'])
                count = row.get('reset_credits_remaining')
                balance = {'action_id': result['action_id'], 'remaining': max(0, count - 1) if isinstance(count, int) else None}
                self.store.add_event('reset-credit.balance', lane_id=row['lane_id'], data=balance)
                self.balances[row['lane_id']] = balance
            snapshot = self.snapshot()
            snapshot['reset_policy'] = result
        snapshot['offline'] = offline
        snapshot['claude_cards'] = self.cards_view()       # C-9.10: alerts and status.json read it
        self.alerts.evaluate(snapshot, now=self.now(), offline=offline)
        self.mark('alerts', next_due=self.status()['probe']['next_due'])
        self.publish_status(snapshot)
        self.store.add_event('timer.cycle', data={'offline': offline, 'at': iso(self.now()),
                             'lanes': [lane.lane_id for lane, _, _ in results],
                             'busy': [lane.lane_id for lane, _, opened in results if opened is not None],
                             'deferred': deferred, 'fenced': fenced})
        return snapshot

    def latest_request(self, lane_id):
        timestamps = []
        for row in self.store.list_attempts():
            if row['lane_id'] != lane_id or (row.get('rc') == 5 and not row.get('native_session_id')):
                continue
            value = row.get('started_at')
            if value:
                timestamps.append(instant(value))
        for row in self.store.list_readings(lane_id):
            if row['source'] == 'keepalive' or row['label'] == 'admission-observed':
                timestamps.append(instant(row['observed_at']))
        for row in self.store.query("SELECT data_json FROM events WHERE kind='timer.request' AND lane_id=?", (lane_id,)):
            data = json.loads(row['data_json'])
            if data.get('requested_at') and not (data.get('rc') == 5 and not data.get('native_session_id')):
                timestamps.append(instant(data['requested_at']))
        return max((value for value in timestamps if value <= self.now()), default=None)

    def _keepalive_lane(self, lane):
        if self.cancel.is_set():
            return
        recent = self.latest_request(lane.lane_id)
        if recent and (self.now() - recent).total_seconds() < 18000:
            self.store.add_event('timer.keepalive', lane_id=lane.lane_id, data={'status': 'skipped-open'})
            return 'skipped-open'
        holder = self._reserve(lane, 'keepalive')
        if not holder:
            return 'skipped-busy'
        quarantined = False
        try:
            timeout = min(60, self.policy.get('caps', {}).get('keepalive_timeout_s', 60))
            outcome = self._turn(lane, 'keepalive', holder, timeout)
            quarantined = outcome.evidence.get('probe_quarantined', False)
            sent = outcome.evidence.get('requested_at')
            state = 'timed-out' if outcome.evidence.get('timed_out') else outcome.cls.value
            with self.store.transaction('timer.keepalive', lane_id=lane.lane_id):
                if outcome.cls == OutcomeClass.AUTH_DEAD:
                    self.store.update_lane(lane.lane_id, enabled=0)
                    self.record_auth_dead(lane.lane_id)
                if sent and (outcome.cls == OutcomeClass.OK or outcome.native_session_id):
                    self.store.add_reading(Reading(lane.lane_id, self.policy['models']['haiku']['id'], 'admission',
                        None, None, ReadingLabel.ADMISSION_OBSERVED, 'keepalive', sent))
                self.store.add_event('timer.keepalive', lane_id=lane.lane_id,
                                     data={'status': state, 'requested_at': sent})
            return state
        except TimeoutError:
            self.store.add_event('timer.keepalive', lane_id=lane.lane_id, data={'status': 'timed-out'})
            return 'timed-out'
        finally:
            self._release(holder, quarantined=quarantined)

    def keepalive_cycle(self):
        futures = [self._lanes.submit(self._run_worker, self._keepalive_lane, lane) for lane in self.store.list_lanes()
                   if lane.provider == 'claude' and lane.enabled and lane.owner == 'v2' and not lane.desktop]
        return [future.result() for future in as_completed(futures)]
