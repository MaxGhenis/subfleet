"""Bounded, durable gifted-reset actions and reconciliation (C-19, C-23.13, C-23.16)."""
from __future__ import annotations

import json
import math
import os
import re
import threading
import time
import uuid
from dataclasses import asdict, dataclass, is_dataclass, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping

from . import task_holds
from .adapters.codex import CodexAdapter
from .capacity import _iso, _time, build_view, fresh_provider, identity_blocked
from .contracts import HEADROOM_FLOOR, READING_TTL_S

#: C-23.16 (f): automatic redemption is off until an operator turns it on.
#: `headroom_floor_pct` is no longer read: no supply-side sum triggers a spend.
DEFAULTS = {"enabled": False, "min_interval_min": 30.0, "expiry_window_h": 6}
TERMINAL = frozenset({"confirmed", "failed", "unknown"})
#: C-23.16 (d): the consume answers that show no credit was spent, and so are
#: `failed`: the provider explicitly refused it (C-23.16's HTTP table), or nothing was sent (no
#: credential, the marker, or the call never started). Any other answer that
#: is not a confirmed reset, a 2xx of another shape included, is `unknown`:
#: it blocks demand fleet-wide and expiry on its own lane until settled by
#: usage (demand), an account-bound listing (expiry), or an expiry's terminal
#: grace passing without such a listing.
NOT_SPENT = frozenset({"refused", "no-auth", "inhibited", "aborted-before-submission"})
#: C-23.16 (f): a file of this name in the state root refuses every list and
#: consume, automatic or an operator's, for as long as it exists.
INHIBIT_MARKER = "no-reset"
#: C-23.16 (d): a lane reset this recently is room until it is shown limited.
RESET_WINDOW = timedelta(days=7)
EXPIRY_LIST_REFRESH_S = 3600
EXPIRY_LIST_RETRY_S = 300
EXPIRY_VERIFY_RETRY_S = 300
EXPIRY_MARGIN = timedelta(minutes=2)
EXPIRY_SETTLE_DELAY_S = 120
EXPIRY_TERMINAL_GRACE_S = 3600

CAPACITY, LIMITED, CLOSED, UNUSABLE = "capacity", "limited", "closed", "unusable"
#: A lane's best state across a route's models: room beats a limit a credit
#: clears, which beats a limit it does not, which beats no use at all.
_RANK = {UNUSABLE: 0, CLOSED: 1, LIMITED: 2, CAPACITY: 3}
#: Rejections no quota can change: the lane could not take the job anyway.
UNUSABLE_REASONS = frozenset({"excluded", "desktop", "config-dir", "owner-v1", "disabled", "identity-mismatch",
                              "credential-refused"})
#: Closures a reset credit is for (C-23.17 releases them) and closures it is not.
LIMIT_CLOSURES = frozenset({"provider-limit", "credits", "cooldown"})
HOLD_CLOSURES = frozenset({"auth-dead", "operator-hold"})
LATCHED_PROBES = frozenset({"auth-dead", "revoked", "auth-revoked", "expired-token", "no-auth"})


def inhibit_path(root: str | os.PathLike) -> Path:
    """C-23.16 (f): the no-reset marker of the state root `root`."""
    return Path(root) / INHIBIT_MARKER


def reset_credit_op_keys(account_key: str, credit_id: str) -> tuple[str, str]:
    """Canonical identity plus the prefix used by older v1 imports.

    Existing action evidence is immutable; both spellings must fence the same
    credit even after its temporary reopening and minimum interval expire.
    """
    canonical = account_key + ":" + credit_id
    return canonical, "reset-credit:" + canonical


def _json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"),
                      default=lambda item: asdict(item) if is_dataclass(item) else str(item))


def _number(value: Any) -> float | None:
    return (float(value) if isinstance(value, (int, float)) and not isinstance(value, bool)
            and math.isfinite(value) else None)


def gifted_credits(listed: dict) -> list[dict]:
    """C-23.7, C-23.16: concrete available gifts, never purchased capacity."""
    credits = listed.get("credits")
    if listed.get("status") != "ok" or not isinstance(credits, list):
        return []
    return [credit for credit in credits if isinstance(credit, dict)
            and credit.get("reset_type") == "codex_rate_limits"
            and credit.get("status") == "available" and isinstance(credit.get("id"), str)
            and credit["id"] and credit.get("source") not in ("paid", "purchase", "purchased")
            and credit.get("gifted") is not False]


def _credit_expiry_value(credit: Mapping[str, Any]) -> Any:
    return next((credit[key] for key in (
        "expires_at", "expire_at", "expiration", "expiration_time", "expiry",
        "expiry_time", "expires", "valid_until", "expires_on",
    ) if credit.get(key) is not None), None)


def credit_expiry(credit: Mapping[str, Any]) -> datetime | None:
    """C-23.16 (h): the first supplied expiry, normalized to UTC."""
    value = _credit_expiry_value(credit)
    try:
        if isinstance(value, str):
            if value.endswith("z"):
                value = value[:-1] + "+00:00"
            parsed = datetime.fromisoformat(value)
            return parsed.astimezone(timezone.utc) if parsed.tzinfo is not None else None
        number = _number(value)
        if number is not None:
            return datetime.fromtimestamp(number / 1000 if number > 1e12 else number, tz=timezone.utc)
    except (OverflowError, OSError, ValueError):
        pass
    return None


def _expiry_iso(value: datetime) -> str:
    return value.isoformat().replace("+00:00", "Z")


@dataclass(frozen=True)
class ExpiryListing:
    listed_at: datetime
    status: str
    credits: tuple[tuple[str, datetime | None], ...] = ()
    keys: tuple[str, ...] = ()
    last_success_at: datetime | None = None
    unparsed_expiries: int = 0


def fleet_credits_remaining(rows: list[dict], *, spent_lane: str | None = None) -> int | None:
    """C-23.18: a partial fleet count is unknown, even after one confirmed spend."""
    counts, seen = [], set()
    for row in rows:
        if row.get("provider") != "codex" or row.get("duplicate_of") or row.get("canonical") is False or row.get("superseded_by"):
            continue
        key = row.get("account_key") or row["lane_id"]
        if key in seen:
            continue
        seen.add(key)
        probe = row.get("probe") or {}
        count = (row.get("reset_credits") or probe.get("reset_credits") or {}).get("available")
        if not isinstance(count, int) or isinstance(count, bool) or count < 0:
            return None
        counts.append(count)
    return max(0, sum(counts) - (1 if spent_lane is not None else 0)) if seen else None


def _weekly(row: dict) -> dict:
    readings = [asdict(item) if is_dataclass(item) else item for item in row.get("readings", ())]
    values = [item for item in readings if item.get("window") == "seven_day"
              and item.get("scope") == "account" and item.get("label") in ("provider", "stale-provider")]
    return max(values, key=lambda item: item.get("observed_at", ""), default={})


def _usage_observed(probe: dict) -> datetime | None:
    """C-19.1: a stored usage verdict retains its real observation timestamp."""
    timestamp = probe.get("checked_at")
    if timestamp is None:
        readings = [asdict(item) if is_dataclass(item) else item for item in probe.get("readings", ())]
        observed = [item.get("observed_at") for item in readings
                    if isinstance(item, dict) and item.get("label") in ("provider", "stale-provider")
                    and item.get("observed_at")]
        # Completion of a new monitoring pass must not freshen retained readings.
        timestamp = min(observed) if observed else probe.get("probed_at")
    try:
        return _time(timestamp) if timestamp is not None else None
    except (TypeError, ValueError):
        return None


def _order(row: dict) -> tuple:
    """C-23.38: furthest weekly reset first, then fewest in flight, then lowest lane number."""
    try:
        reset = _time(_weekly(row)["resets_at"]).timestamp()
    except (KeyError, TypeError, ValueError):
        reset = float("-inf")
    number = re.search(r"(?:codex-|lane-)(\d+)$", str(row.get("home") or row["lane_id"]))
    return (-reset, max(0, row.get("in_flight", 0)),
            int(number.group(1)) if number else 1_000_000, row["lane_id"])


def _shadowed(row: Mapping[str, Any]) -> bool:
    return bool(row.get("app_shadowed") or row.get("shadowed_by_app"))


def _redeemable(rows: Iterable[dict]) -> list[dict]:
    """The canonical, enabled, v2-owned Codex lanes: where a credit can go, and (d) looks."""
    return [row for row in rows if row.get("provider") == "codex" and row.get("owner") == "v2"
            and row.get("enabled", True) and row.get("canonical") is not False and not row.get("duplicate_of")]


def _moment(value: Any) -> datetime | None:
    """A stored timestamp, or None: a reader must not raise on one."""
    try:
        return _time(value) if value else None
    except (TypeError, ValueError, AttributeError):
        return None


def _fresh_zero_credits(probe: dict, now: datetime) -> bool:
    """Only a recent successful probe can establish that no credit is banked."""
    count = (probe.get("reset_credits") or {}).get("available")
    observed = _moment(probe.get("checked_at") or probe.get("probed_at"))
    return (probe.get("status") in ("ok", "limited") and count == 0 and not isinstance(count, bool)
            and observed is not None and 0 <= (now - observed).total_seconds() <= EXPIRY_LIST_REFRESH_S)


def _event_hold_ends(store, *, now: str | datetime) -> dict[str, datetime | None]:
    """The active hold events' furthest ends since the last release; None is indefinite."""
    ends: dict[str, datetime | None] = {}
    for row in store.query("SELECT lane_id,kind,data_json FROM events WHERE kind IN ('lane.held','lane.released') "
                           "ORDER BY event_id"):
        lane_id = row["lane_id"]
        if not lane_id:
            continue
        if row["kind"] == "lane.released":
            ends.pop(lane_id, None)
            continue
        try:
            data = json.loads(row["data_json"] or "{}")
        except ValueError:
            continue
        # Store.add_event also writes a payload-free audit row. Only an
        # explicit null end, not an absent key, denotes an indefinite hold.
        if not isinstance(data, dict) or "until" not in data:
            continue
        value = data.get("until")
        if value is None:
            ends[lane_id] = None
        elif isinstance(value, str) and (end := _moment(value)) is not None:
            if lane_id not in ends or (ends[lane_id] is not None and end > ends[lane_id]):
                ends[lane_id] = end
    instant = _time(now)
    return {lane_id: end for lane_id, end in ends.items() if end is None or end > instant}


def store_holds(store, *, now: str | datetime,
                event_ends: Mapping[str, datetime | None] | None = None) -> dict[str, str]:
    """C-23.16 (e): lane id -> the operator or auth hold in force on it at `now`, read from the store.

    An open `operator-hold` or `auth-dead` closure of any scope, and an
    operator hold's own `lane.held` and `lane.released` events.
    `Store.put_closure` now keeps a hold's row apart from any limit (C-9.6,
    D-HOLD1), but in a store written before that, a hold that ended before an
    open provider limit on the account scope left no `operator-hold` row,
    though it is in force (as `Timers._card_lanes` reads it). Releasing such a
    hold changes no row and so writes no `lane.released` event; the hold then
    lasts until its own end, which errs toward spending nothing.
    """
    stamp = _iso(_time(now))
    found = {row["lane_id"]: row["reason"] for row in store.query(
        "SELECT lane_id,reason FROM closures WHERE reason IN ('auth-dead','operator-hold') "
        "AND released_at IS NULL AND (until_at IS NULL OR until_at>?) ORDER BY closure_id", (stamp,))}
    event_ends = event_ends if event_ends is not None else _event_hold_ends(store, now=now)
    for lane_id in event_ends:
        found.setdefault(lane_id, "operator-hold")
    return found


def _probe_latched(row: Mapping[str, Any]) -> bool:
    return (row.get("probe_status") in LATCHED_PROBES
            or (row.get("probe") or {}).get("status") in LATCHED_PROBES
            or row.get("revoked_epoch") is not None)


def lane_hold(row: Mapping[str, Any], *, now: str | datetime, held: Mapping[str, str] | None = None) -> str | None:
    """C-23.16 (e): the lane's hold, or None.

    A disabled lane or one another owner holds; an `operator-hold` or
    `auth-dead` hold in force (2026-09-30: a credit was redeemed on a lane under
    an operator hold), from the row's own active closures of any scope or from
    `held` (`store_holds`); a latched credential; a credential that holds
    another account. The row is a lane as a view has it: its `closures` are
    the ones active at `now`.
    """
    if not row.get("enabled", True):
        return "disabled"
    if row.get("owner", "v2") != "v2":
        return "owner"
    if held and row.get("lane_id") in held:
        return held[row["lane_id"]]
    instant = _time(now)
    for item in row.get("closures") or ():
        closure = asdict(item) if is_dataclass(item) else dict(item)
        reason = str(getattr(closure.get("reason"), "value", closure.get("reason")) or "")
        until = _moment(closure.get("until_at"))
        if reason in HOLD_CLOSURES and not closure.get("released_at") and (until is None or until > instant):
            return reason
    if _probe_latched(row):
        return "latched"
    if identity_blocked(row):
        return "identity-mismatch"
    return None


def route_lane_state(rejection: Mapping[str, Any], closures: Iterable[Mapping[str, Any]] = ()) -> str:
    """C-23.16 (b): what a lane a job's route rejected is to that job.

    `unusable`: no quota would let it take the job (excluded, the desktop login,
    a config directory a turn cannot use, another owner, disabled, a credential
    that holds another account or is latched, the reserve holding it for
    another model, an auth-dead or operator hold). `limited`: out of quota in a
    way a confirmed reset clears (C-23.17 releases account-wide `provider-limit`
    and `credits` closures and `cooldown` closures of any scope): an
    account-wide limit closure, an imported cooldown, or a fresh measured
    reading below the floor. `closed`: out of quota in a way a reset leaves
    standing, a `provider-limit` or `credits` closure scoped to the job's
    model; no room, but no candidate either. Anything else is `capacity`: a
    lane that is only busy (no free slot, a probe or a pilot holding it, the
    fleet or a parent at its cap) or not measured yet is where the job will run
    once there is room, so it waits. `closures` are the lane's active closures
    in the job's scopes, as the scheduler recorded them beside the rejection.
    """
    reasons = [str(reason) for reason in (rejection.get("reasons") or [rejection.get("reason")]) if reason]
    if any(reason in UNUSABLE_REASONS for reason in reasons) or rejection.get("slot_block") == "credential-latched":
        return UNUSABLE
    if any(reason.startswith("reserve:") and not reason.endswith(":unmeasured") for reason in reasons):
        return UNUSABLE
    closures = list(closures)
    kinds = {str(getattr(row.get("reason"), "value", row.get("reason")) or "") for row in closures}
    if kinds & HOLD_CLOSURES:
        return UNUSABLE
    if any(row.get("scope") != "account" and str(getattr(row.get("reason"), "value", row.get("reason")))
           in ("provider-limit", "credits") for row in closures):
        return CLOSED
    if "below-floor" in reasons or kinds & LIMIT_CLOSURES:
        return LIMITED
    if any(reason.startswith("closed:") for reason in reasons):
        return CLOSED           # a closure this decision carried no row for: no room, no candidate
    return CAPACITY


def demand_verdict(decision: Any) -> dict[str, Any]:
    """C-23.16 (a), (b): does this job's own admission decision make it Codex demand?

    `placeable`: the decision chose a lane. `lane-has-capacity`: some lane of
    its route, of either provider, is capacity by `route_lane_state`, so the
    job waits for it. `capped`: the fleet or the job's parent is at its cap
    (the decision's `capacity_blocks`), so no lane could take the job now
    whatever its quota, and a reset would buy it no slot; it is named in
    `capacity_blocks`. `codex-demand`: every lane it could use is limited,
    closed or unusable, and at least one is a Codex lane `limited` in a way a
    credit clears (the lanes a credit could reopen for it). `no-codex-demand`:
    nothing a credit can fix.
    A lane is judged by its best state across the models of the route: a
    lane closed for Astra but with a slot coming for Terra is capacity to a
    job whose chain holds both.
    """
    value = asdict(decision) if is_dataclass(decision) else dict(decision)
    chosen = value.get("chosen_lane")
    if chosen:
        return {"verdict": "placeable", "capacity_lanes": [chosen], "limited_lanes": []}
    states: dict[str, tuple[str | None, str]] = {}
    for evaluation in value.get("evaluations") or ():
        closures = [row for row in evaluation.get("closures") or ()]
        for rejection in evaluation.get("rejections") or ():
            lane_id = rejection.get("lane_id")
            state = route_lane_state(rejection, [row for row in closures if row.get("lane_id") == lane_id])
            prior = states.get(lane_id)
            if prior is None or _RANK[state] > _RANK[prior[1]]:
                states[lane_id] = (evaluation.get("provider"), state)
    capacity = sorted(lane for lane, (_, state) in states.items() if state == CAPACITY)
    limited = sorted(lane for lane, (provider, state) in states.items()
                     if provider == "codex" and state == LIMITED)
    blocks = sorted({str(block) for evaluation in value.get("evaluations") or ()
                     for block in evaluation.get("capacity_blocks") or ()})
    verdict = ("lane-has-capacity" if capacity else "capped" if blocks
               else "codex-demand" if limited else "no-codex-demand")
    return {"verdict": verdict, "capacity_lanes": capacity, "limited_lanes": limited,
            **({"capacity_blocks": blocks} if blocks else {})}


def lane_condition(row: Mapping[str, Any], *, now: str | datetime, override: bool = False,
                   floor: float = HEADROOM_FLOOR, reading_ttl_s: int = READING_TTL_S,
                   held: Mapping[str, str] | None = None) -> str:
    """C-23.16 (d): a lane's own state, whatever job asks: capacity, limited or unusable.

    Limited only by an account-wide limit closure or, outside a confirmed
    reset's override (C-23.17), a fresh measured account reading below the
    floor. A lane closed for one model still has room for another, a busy lane
    has room once its slot frees, and a lane with no fresh reading has not been
    shown limited, so all three are capacity.
    """
    if (not row.get("enabled", True) or row.get("owner", "v2") != "v2" or row.get("desktop")
            or lane_hold(row, now=now, held=held) is not None):
        return UNUSABLE
    instant = _time(now)
    closures = [item for item in (asdict(c) if is_dataclass(c) else c for c in row.get("closures") or ())
                if item.get("scope") == "account" and not item.get("released_at")
                and _time(item["until_at"]) > instant]
    kinds = {str(getattr(item.get("reason"), "value", item.get("reason")) or "") for item in closures}
    if kinds & LIMIT_CLOSURES:
        return LIMITED
    readings = [asdict(r) if is_dataclass(r) else r for r in row.get("readings") or ()]
    if not override and any(item.get("scope") == "account"
                            and fresh_provider(item, now=instant, reading_ttl_s=reading_ttl_s)
                            and item["utilization"] >= 1 - floor for item in readings):
        return LIMITED
    return CAPACITY


def _bounded(fn: Callable[[], dict], cancel: threading.Event | None,
             deadline: float, guard: threading.Lock | None = None) -> dict:
    """C-16.4: providers ignoring their timeout cannot hold a timer worker.

    `aborted-before-submission`: `fn` never ran, so nothing was sent: the
    deadline or the cancel came first, or a request still running on the lane
    holds its slot (C-23.16 (d): such a consume spent nothing).
    """
    if time.monotonic() >= deadline or (cancel is not None and cancel.is_set()):
        return {"status": "aborted-before-submission", "error_type": "CancelledError"}
    if guard is not None and not guard.acquire(blocking=False):
        return {"status": "aborted-before-submission", "error_type": "PreviousRequestRunning"}
    done = threading.Event()
    result: list[dict] = []
    def run():
        try:
            result.append(fn())
        except Exception as exc:
            result.append({"status": "timeout" if isinstance(exc, TimeoutError) else "network-error",
                           "error_type": type(exc).__name__})
        finally:
            if guard is not None:
                guard.release()
            done.set()
    threading.Thread(target=run, name="reset-credit-http", daemon=True).start()
    while not done.wait(min(.05, max(0, deadline - time.monotonic()))):
        if time.monotonic() >= deadline or (cancel is not None and cancel.is_set()):
            return {"status": "timeout", "error_type": "CancelledError" if cancel and cancel.is_set() else "TimeoutError"}
    return result[0]


class Actions:
    """C-23.13: compare the durable holder before accepting one terminal result."""

    def __init__(self, store):
        self.store = store

    def claim(self, action_id: str, holder: str, *, now: str) -> bool:
        with self.store.transaction("action.executing", data={"action_id": action_id, "holder": holder}) as conn:
            action = self.store.get_action(action_id)
            if not action or action["state"] != "pending":
                return False
            request = json.loads(action["request_json"] or "{}")
            request["holder"] = holder
            conn.execute("UPDATE actions SET state='executing',request_json=?,updated_at=? WHERE action_id=? AND state='pending'",
                         (_json(request), now, action_id))
            return True

    def publish(self, action_id: str, holder: str, state: str, result: dict, *, now: str) -> bool:
        if state not in TERMINAL:
            raise ValueError("action result must be terminal")
        with self.store.transaction("action.result", data={"action_id": action_id, "state": state}) as conn:
            action = self.store.get_action(action_id)
            request = json.loads(action["request_json"] or "{}") if action else {}
            if not action or action["state"] != "executing" or request.get("holder") != holder:
                self.store.add_event("action.result-discarded", data={"action_id": action_id,
                                     "holder": holder, "offered_state": state})
                return False
            conn.execute("UPDATE actions SET state=?,result_json=?,updated_at=? WHERE action_id=?",
                         (state, _json(result), now, action_id))
            return True


class ResetCredits:
    """C-23.16: spend at most one gift per pass, for demand or approaching expiry."""

    def __init__(self, store, policy: dict, adapter_factory: Callable | None = None, *,
                 inhibit: str | os.PathLike | None = None):
        self.store, self.policy = store, policy
        self.adapter_factory = adapter_factory or (lambda lane: CodexAdapter())
        self.actions = Actions(store)
        self.inhibit = Path(inhibit) if inhibit is not None else None
        self._lock = threading.Lock()
        self._http_slots: dict[str, threading.Lock] = {}
        self.expiry_listings: dict[str, ExpiryListing] = {}
        self._expiry_skips: dict[str, str] = {}
        self._expiry_diagnostics: dict[str, str] = {}
        self._last_logged_expiry_skips: dict[str, tuple[str, str | None]] = {}
        # Known skipped expiries outlive the safety margin. Keep their credit
        # IDs in memory only, so spend evidence can clear, rather than miss,
        # even a skip left pending when a second expiry became the soonest.
        self._expiry_skip_deadlines: dict[tuple[str, str], set[str]] = {}
        # Failed verification defers just this lane, not the whole fleet.
        self._expiry_retry_after: dict[str, datetime] = {}
        self._expiry_verify_skips: dict[str, str] = {}

    def expiry_status(self) -> dict[str, dict]:
        """The status.json fields, with provider entry values limited to expiry timestamps."""
        result = {
            lane_id: {
                "reset_credit_expiries": [_expiry_iso(expiry) for expiry in sorted(
                    expiry for _, expiry in entry.credits if expiry is not None)],
                "reset_credit_listing": {"listed_at": _iso(entry.listed_at),
                                         "status": entry.status, "keys": list(entry.keys),
                                         "unparsed_expiries": entry.unparsed_expiries},
            }
            for lane_id, entry in self.expiry_listings.copy().items()
        }
        settings = self._settings()
        if settings["enabled"] and settings["expiry_window_h"] and not self.inhibited():
            skips = {**self._expiry_diagnostics.copy(), **self._expiry_skips.copy()}
            for lane_id, reason in skips.items():
                result.setdefault(lane_id, {})["reset_credit_expiry_skip"] = reason
        return result

    def _record_expiry_skips(self, in_window_expiries: dict[str, tuple[datetime, str]], now: datetime,
                             *, keep_deadlines: bool = True) -> None:
        """Persist changed skips, including unknown expiries and missed deadlines."""
        previous = self._last_logged_expiry_skips
        skips = {}
        for lane_id, reason in self._expiry_skips.items():
            if lane_id in in_window_expiries:
                expiry, credit_id = in_window_expiries[lane_id]
                expires_at = _expiry_iso(expiry)
                skips[lane_id] = (reason, expires_at)
                if expiry > now and reason != "spent-still-listed":
                    ids = self._expiry_skip_deadlines.setdefault((lane_id, expires_at), set())
                    ids.add(credit_id)
                    listing = self.expiry_listings.get(lane_id)
                    if listing is not None:
                        ids.update(cid for cid, end in listing.credits if end == expiry)
                elif previous.get(lane_id) != (reason, expires_at):
                    # A verified spent gift, or an already-expired action
                    # first observed after restart, has no future deadline
                    # to miss, but its skip can still clear.
                    self._expiry_skip_deadlines.setdefault((lane_id, expires_at), set())
            elif reason in ("identity-mismatch", "latched", "not-listed", "unparsed-expiry"):
                skips[lane_id] = (reason, None)
        changes = [(lane_id, *pair) for lane_id, pair in skips.items() if previous.get(lane_id) != pair]
        changes.extend((lane_id, "cleared", None) for lane_id, (_, expires_at) in previous.items()
                       if expires_at is None and lane_id not in skips)
        for (lane_id, expires_at), ids in list(self._expiry_skip_deadlines.items()):
            expiry = _time(expires_at)
            current = lane_id in skips and skips[lane_id][1] == expires_at
            if ids and expiry <= now:
                changes.append((lane_id, "missed", expires_at))
            elif current:
                continue
            elif ids and keep_deadlines and expiry <= now + EXPIRY_MARGIN:
                # No longer eligible to spend, but not yet expired: don't
                # describe leaving the safety margin as successful clearance.
                continue
            elif not current and (lane_id not in skips or not ids):
                changes.append((lane_id, "cleared", expires_at))
            del self._expiry_skip_deadlines[lane_id, expires_at]
        if changes:
            stamp = _iso(now)
            # Insert just the payload event, without an additional transaction audit row.
            with self.store.transaction(None) as conn:
                for lane_id, reason, expires_at in changes:
                    conn.execute("INSERT INTO events(ts,kind,lane_id,data_json) VALUES (?,?,?,?)",
                                 (stamp, "reset-credit.expiry-skip", lane_id,
                                  _json({"lane_id": lane_id, "reason": reason, "expires_at": expires_at})))
        self._last_logged_expiry_skips = skips

    def _forget_expiry_credit(self, lane_id: str, credit_id: str) -> None:
        """Remove one confirmed credit, not the lane's other listing evidence."""
        for (skip_lane, _), ids in self._expiry_skip_deadlines.items():
            if skip_lane == lane_id:
                ids.discard(credit_id)
        entry = self.expiry_listings.get(lane_id)
        if entry is not None:
            self.expiry_listings[lane_id] = replace(
                entry, credits=tuple(pair for pair in entry.credits if pair[0] != credit_id))

    def _settle_terminal_expiry_actions(self, now: datetime) -> None:
        """Retire unobservable expiry actions after their expiry and grace.

        This closes only the unsettled-action gate. The durable action and
        op-key fence stay unchanged, with no evidence of a spend or release.
        """
        stamp = _iso(now)
        with self.store.transaction("action.reconciliation"):
            reconciled = self._reconciled()
            for action in self._history():
                action_id, state = action["action_id"], action["state"]
                if state not in ("pending", "executing", "unknown") or action_id in reconciled:
                    continue
                try:
                    request = json.loads(action.get("request_json") or "{}")
                except ValueError:
                    continue
                if not isinstance(request, dict) or request.get("trigger_reason") != "expiry":
                    continue
                expiry = _moment(request.get("expires_at"))
                if expiry is None or (now - expiry).total_seconds() < EXPIRY_TERMINAL_GRACE_S:
                    continue
                self.store.add_event("action.reconciled", lane_id=request.get("lane_id"), data={
                    "action_id": action_id, "effective_state": "settled", "outcome": "expired-unobserved",
                    "observed_at": stamp, "original_state": state, "reconciled_at": stamp,
                })

    def _newer_closure_recorded(self, lane_id: str, action: dict) -> bool:
        """Keep every closure when its lane has newer evidence than the claim.

        The first event naming the action anchors even same-second reports.
        Publication and orphan recovery cannot move that watermark forward.
        Older actions without claim evidence use their creation timestamp.
        """
        claim = self.store.one(
            "SELECT event_id,kind FROM events WHERE kind!='reset-credit.listing-inconclusive' AND "
            "CASE WHEN json_valid(data_json) THEN json_extract(data_json,'$.action_id') END=? "
            "ORDER BY event_id LIMIT 1",
            (action["action_id"],))
        if claim is not None and claim["kind"] not in ("action.result", "action.result-discarded",
                                                       "action.holder-lost", "reset-credit.result",
                                                       "reset-credit.confirmed", "action.reconciled"):
            return bool(self.store.one("SELECT 1 FROM events WHERE kind='closure.recorded' AND lane_id=? "
                                       "AND event_id>? LIMIT 1", (lane_id, claim["event_id"])))
        return bool(self.store.one("SELECT 1 FROM events WHERE kind='closure.recorded' AND lane_id=? "
                                   "AND ts>? LIMIT 1", (lane_id, action["created_at"])))

    def _settle_expiry_listing(self, lane_id: str, answer: dict, now: datetime) -> None:
        """C-23.16 (h): successful account-bound listing reconciles delayed expiry actions.

        An unambiguous listing can settle an action if its credit ID is absent
        or appears only as an available gift. Any other shape for that ID
        leaves the action unsettled. Absence before expiry is evidence of a spend.
        Absence before expiry releases only in the absence of newer closure
        evidence.
        Keep the action's original state, result and op key in every case.
        Check the provider's listing against confirmed spends too.
        """
        if answer.get("status") != "ok":
            return
        available = {credit["id"] for credit in gifted_credits(answer)}
        observations = answer.get("credit_observations")
        observed_gifts = {credit_id for credit_id, shape in observations or () if shape == "available-gift"}
        other_entries = {credit_id for credit_id, shape in observations or () if shape != "available-gift"}
        diagnostic = None
        forget = set()
        stamp = _iso(now)
        settled = False
        with self.store.transaction(None) as conn:
            outcomes = self._reconciliation_outcomes()
            lanes = {}
            for action in self._history():
                try:
                    request = json.loads(action.get("request_json") or "{}")
                except ValueError:
                    continue
                if (not isinstance(request, dict) or request.get("trigger_reason") != "expiry"
                        or not self._belongs_to_lane(action, lane_id, lanes)):
                    continue
                credit_id = request.get("credit_id")
                expiry = _moment(request.get("expires_at"))
                updated = _moment(action["updated_at"])
                if not isinstance(credit_id, str) or expiry is None or updated is None or updated > now:
                    continue
                action_id, state = action["action_id"], action["state"]
                outcome = outcomes.get(action_id)
                eligible = (observations is not None and state in ("pending", "executing", "unknown")
                            and action_id not in outcomes and (now - updated).total_seconds() >= EXPIRY_SETTLE_DELAY_S)
                if eligible and credit_id in other_entries:
                    # An inconclusive observation leaves the action eligible for later reconciliation.
                    recorded = conn.execute(
                        "SELECT 1 FROM events WHERE kind='reset-credit.listing-inconclusive' AND "
                        "CASE WHEN json_valid(data_json) THEN json_extract(data_json,'$.action_id') END=? LIMIT 1",
                        (action_id,)).fetchone()
                    if recorded is None:
                        conn.execute("INSERT INTO events(ts,kind,lane_id,data_json) VALUES (?,?,?,?)",
                                     (stamp, "reset-credit.listing-inconclusive", lane_id, _json({
                                         "action_id": action_id, "outcome": "listing-inconclusive",
                                         "reason": "attempted-entry-other",
                                     })))
                elif eligible and not answer.get("ambiguous_entries"):
                    outcome = ("listing-still-available" if credit_id in observed_gifts
                               else "listing-absent" if expiry > now else "listing-absent-expired")
                    # Find the claim before adding a new event that names the action.
                    release = outcome == "listing-absent" and not self._newer_closure_recorded(lane_id, action)
                    self.store.add_event("action.reconciled", lane_id=lane_id, data={
                        "action_id": action_id, "effective_state": "settled", "outcome": outcome,
                        "observed_at": stamp, "original_state": state, "reconciled_at": stamp,
                    })
                    if release:
                        self._release(lane_id, stamp, action_id=action_id)
                    settled = True
                if state == "confirmed" or outcome == "listing-absent":
                    forget.add(credit_id)
                    if credit_id in available:
                        diagnostic = "spent-still-listed"
                elif credit_id in available and (state == "failed" or outcome in
                                                  ("listing-still-available", "listing-absent-expired",
                                                   "expired-unobserved")):
                    diagnostic = diagnostic or "fenced-not-spent"
            if settled:
                self.store.audit_as("action.reconciliation", lane_id=lane_id)
        for credit_id in forget:
            self._forget_expiry_credit(lane_id, credit_id)
        if diagnostic is not None:
            self._expiry_diagnostics[lane_id] = diagnostic
            self._expiry_skips[lane_id] = diagnostic
        else:
            self._expiry_diagnostics.pop(lane_id, None)
            if (self._expiry_skips.get(lane_id) in ("spent-still-listed", "fenced-not-spent")
                    or settled and self._expiry_skips.get(lane_id) == "unsettled-on-lane"):
                self._expiry_skips.pop(lane_id, None)

    def list_expiries(self, snapshot: dict, *, now: datetime, deadline_mono: float,
                      cancel: threading.Event, clock: Callable[[], datetime] | None = None) -> bool:
        """C-23.16 (h): refresh bound Codex lanes, oldest attempt first.

        Unknown counts qualify. A fresh successful zero-count usage probe with no
        cached credit excludes a lane unless it has its own unsettled expiry
        action. Latched probes always exclude a lane. Refresh hourly after a
        success, or after five minutes for failures or unsettled expiry actions.
        """
        if self.inhibited() or not self._settings()["enabled"] or not self._lock.acquire(blocking=False):
            return False
        try:
            last = {lane_id: entry.listed_at for lane_id, entry in self.expiry_listings.items()}
            never = datetime.min.replace(tzinfo=timezone.utc)
            rows = sorted(_redeemable(snapshot.get("lanes", ())),
                          key=lambda row: last.get(row["lane_id"], never))
            expiry_actions = self.store.query(
                "SELECT action_id,state,subject,op_key,request_json FROM actions "
                "WHERE kind='reset-credit' AND state IN ('pending','executing','unknown') "
                "AND CASE WHEN json_valid(request_json) THEN json_extract(request_json,'$.trigger_reason') "
                "END = 'expiry'")
            reconciled = self._reconciled() if expiry_actions else set()
            changed = False
            for row in rows:
                if cancel.is_set() or time.monotonic() >= deadline_mono or self.inhibited():
                    break
                lane_id = row["lane_id"]
                probe = row.get("probe") or {}
                listing = self.expiry_listings.get(lane_id)
                unsettled = self._unsettled_on_lane(lane_id, expiry_actions, reconciled)
                interval = EXPIRY_LIST_REFRESH_S
                if unsettled or (listing and listing.status != "ok"):
                    interval = EXPIRY_LIST_RETRY_S
                if (listing and now <= listing.listed_at + timedelta(seconds=interval)) or _probe_latched(row):
                    continue
                if _fresh_zero_credits(probe, now) and not (listing and listing.credits) and not unsettled:
                    continue
                lane = self.store.get_lane(lane_id)
                if lane is None or not lane.enabled or lane.owner != "v2":
                    continue
                answer = self._list(self.adapter_factory(lane), lane, cancel, deadline_mono, expiry=True)
                listed_at = max(now, clock()) if clock is not None else now
                self._remember_listing(lane_id, answer, listed_at)
                changed = True
            return changed
        finally:
            self._lock.release()

    def _remember_listing(self, lane_id: str, answer: dict, now: datetime) -> None:
        status = answer.get("status", "unknown")
        if status != "ok":
            prior = self.expiry_listings.get(lane_id, ExpiryListing(now, status))
            self.expiry_listings[lane_id] = replace(prior, listed_at=now, status=status)
            if status == "identity-mismatch":
                self._expiry_skips[lane_id] = status
            elif prior.last_success_at is None:
                self._expiry_skips[lane_id] = "not-listed"
            return
        credits = answer.get("credits")
        entries = [entry for entry in credits if isinstance(entry, dict)] if isinstance(credits, list) else []
        keys = {key for entry in entries for key in entry}
        keys.update(answer.get("keys", ()))
        unparsed = sum(_credit_expiry_value(entry) is not None and credit_expiry(entry) is None for entry in entries)
        self.expiry_listings[lane_id] = ExpiryListing(
            now, status, tuple((credit["id"], credit_expiry(credit)) for credit in gifted_credits(answer)),
            tuple(sorted(keys)), last_success_at=now, unparsed_expiries=unparsed,
        )
        if self._expiry_skips.get(lane_id) in ("identity-mismatch", "not-listed"):
            self._expiry_skips.pop(lane_id, None)
        self._settle_expiry_listing(lane_id, answer, now)

    def _list(self, adapter, lane, cancel: threading.Event | None, deadline: float, *, expiry: bool = False) -> dict:
        timeout = max(.001, min(15., deadline - time.monotonic()))
        guard = self._http_slots.setdefault(lane.lane_id, threading.Lock())

        def list_credits() -> dict:
            if self.inhibited():
                return {"status": "inhibited"}
            if expiry:
                key = getattr(adapter, "reset_credit_account_key", lambda _: None)(lane)
                if key is None or key != lane.account_key:
                    return {"status": "identity-mismatch"}
                return adapter.list_reset_credits(lane, {}, timeout=timeout, require_identity=True)
            return adapter.list_reset_credits(lane, {}, timeout=timeout)

        return _bounded(list_credits, cancel, min(deadline, time.monotonic() + timeout), guard)

    def describe(self) -> dict:
        """C-23.16 (f): what an operator needs to know before trusting the timer."""
        return {"automatic": self._settings()["enabled"], "inhibited_by": self.inhibited()}

    def inhibited(self) -> str | None:
        """C-23.16 (f): the no-reset marker's path while it exists, else None.

        `lexists`, as v1's hold did: a dangling symlink still refuses.
        """
        if self.inhibit is not None and os.path.lexists(self.inhibit):
            return str(self.inhibit)
        return None

    def recover(self, *, now: str | datetime | None = None) -> dict:
        """C-19.1, C-23.13: orphan execution is unknown; no holder result is forged.

        Call only after daemon singleton/recovery, before starting timer workers.
        Pending intents have not called the provider and can be claimed and failed.
        An executing orphan changes classification without writing result JSON.
        """
        stamp = _iso(_time(now or datetime.now(timezone.utc)))
        recovered = []
        for action in self._history():
            if action["state"] == "pending":
                holder = "recovery:" + str(uuid.uuid4())
                if self.actions.claim(action["action_id"], holder, now=stamp):
                    self.actions.publish(action["action_id"], holder, "failed",
                                         {"status": "aborted-before-submission"}, now=stamp)
                    recovered.append(action["action_id"])
            elif action["state"] == "executing":
                with self.store.transaction("action.holder-lost", data={"action_id": action["action_id"],
                                             "effective_state": "unknown"}) as conn:
                    conn.execute("UPDATE actions SET state='unknown' WHERE action_id=? AND state='executing'",
                                 (action["action_id"],))
                recovered.append(action["action_id"])
        return {"recovered": recovered}

    def _settings(self) -> dict:
        values = self.policy.get("reset_credits") or {}
        result = dict(DEFAULTS)
        if isinstance(values.get("enabled"), bool):
            result["enabled"] = values["enabled"]
        value = _number(values.get("min_interval_min"))
        if value is not None and value >= 0:
            result["min_interval_min"] = value
        window = _number(values.get("expiry_window_h"))
        if window is not None and 0 <= window <= 24:
            result["expiry_window_h"] = window
        return result

    def _history(self) -> list[dict]:
        return self.store.query("SELECT * FROM actions WHERE kind='reset-credit' ORDER BY created_at,action_id")

    def _fresh_usage(self, probe: dict, now: datetime) -> bool:
        observed = _usage_observed(probe)
        ttl = self.policy.get("caps", {}).get("reading_ttl_s", 120)
        return observed is not None and 0 <= (now - observed).total_seconds() <= ttl

    def _reconciliation_outcomes(self) -> dict[str, str | None]:
        return {entry.get("action_id"): entry.get("outcome")
                for row in self.store.query("SELECT data_json FROM events WHERE kind='action.reconciled'")
                for entry in (json.loads(row["data_json"]),)}

    def _reconciled(self) -> set[str]:
        return set(self._reconciliation_outcomes())

    def _belongs_to_lane(self, action: dict, lane_id: str, lanes: dict | None = None) -> bool:
        """C-1.4, C-19.1: imported home/account subjects retain account authority.

        `lanes` memoizes the lane rows across one pass over many lanes (C-3.7)."""
        if lanes is None:
            lane = self.store.get_lane(lane_id)
        else:
            if lane_id not in lanes:
                lanes[lane_id] = self.store.get_lane(lane_id)
            lane = lanes[lane_id]
        if lane is None:
            return action["subject"] == lane_id
        request = json.loads(action.get("request_json") or "{}")
        account = request.get("account_key")
        if account is not None and account != lane.account_key:
            return False
        if request.get("lane_id") == lane_id or account == lane.account_key:
            return True
        if action["subject"] in (lane_id, lane.account_key):
            return True
        # A home can be rebound to another account; its operation key must
        # still identify this account before an imported action can reopen it.
        return (action["subject"] == lane.home and
                action["op_key"].startswith(lane.account_key + ":"))

    def _floor(self) -> float:
        floor = _number(self.policy.get("headroom_floor"))
        return floor if floor is not None and 0 <= floor <= 1 else HEADROOM_FLOOR

    def _ttl(self) -> int:
        return (self.policy.get("caps") or {}).get("reading_ttl_s", READING_TTL_S)

    def _gate(self, history: list[dict], reconciled: set[str], instant: datetime, settings: dict) -> str | None:
        """C-23.16 (d): the fleet-wide demand gate from the store's action rows.

        Read from the `actions` table every time, never from memory, so a
        restart grants nothing: the last spend (a `confirmed` consume, or one a
        usage read reconciled) is as far back after a restart as before it.
        """
        if any(row["state"] in ("pending", "executing", "unknown") and row["action_id"] not in reconciled
               for row in history):
            return "unsettled-action"
        outcomes = self._reconciliation_outcomes() if reconciled else {}
        last = max((moment for row in history
                    if (row["state"] == "confirmed" or row["action_id"] in reconciled)
                    and outcomes.get(row["action_id"]) not in ("expired-unobserved", "listing-absent-expired",
                                                               "listing-still-available")
                    and (moment := _moment(row["updated_at"])) is not None), default=None)
        if last is not None and (instant - last).total_seconds() < settings["min_interval_min"] * 60:
            return "interval-blocked"
        return None

    def _unsettled_on_lane(self, lane_id: str, history: list[dict], reconciled: set[str]) -> bool:
        """C-23.16 (h): an unresolved action only blocks expiry on its own lane."""
        return any(row["state"] in ("pending", "executing", "unknown")
                   and row["action_id"] not in reconciled
                   and self._belongs_to_lane(row, lane_id)
                   for row in history)

    def _unsettled_expiry_credit(self, lane_id: str, history: list[dict],
                                 reconciled: set[str]) -> tuple[datetime, str] | None:
        """The unresolved expiry's durable deadline, even with a cold cache."""
        credits = []
        for action in history:
            if action["state"] not in ("pending", "executing", "unknown") or action["action_id"] in reconciled:
                continue
            try:
                request = json.loads(action.get("request_json") or "{}")
            except ValueError:
                continue
            if (isinstance(request, dict) and request.get("trigger_reason") == "expiry"
                    and (expiry := _moment(request.get("expires_at"))) is not None
                    and isinstance(credit_id := request.get("credit_id"), str)
                    and self._belongs_to_lane(action, lane_id)):
                credits.append((expiry, credit_id))
        return min(credits, default=None)

    def _recent_resets(self, instant: datetime) -> list[dict]:
        """C-23.16 (d): resets that landed inside the last seven days.

        A confirmed consume, an unknown one whose lane later read open
        (C-19.1's reconciliation), or an expiry reconciliation that found its
        credit absent before expiry. Other listing outcomes do not show a reset.
        """
        outcomes = self._reconciliation_outcomes()
        return [action for action in self._history()
                if (action["state"] == "confirmed"
                    or outcomes.get(action["action_id"]) == "listing-absent"
                    or action["state"] == "unknown" and action["action_id"] in outcomes
                    and outcomes[action["action_id"]] not in ("listing-absent-expired", "listing-still-available",
                                                               "expired-unobserved"))
                and (moment := _moment(action["updated_at"])) is not None and moment > instant - RESET_WINDOW]

    def reset_lanes_open(self, rows: Iterable[dict], *, now: str | datetime,
                         held: Mapping[str, str] | None = None) -> list[str]:
        """C-23.16 (d): lanes reset in the last seven days that still have room.

        While one exists, waiting work goes to that lane and demand-driven
        redemption waits. Busy, unmeasured and freshly reset all read as room
        (`lane_condition`). C-23.16 (h) still allows an expiring credit.
        """
        instant = _time(now)
        recent = self._recent_resets(instant)
        if not recent:
            return []
        held = store_holds(self.store, now=instant) if held is None else held
        opened, lanes = [], {}
        context = self.override_context()
        for row in rows:
            if not any(self._belongs_to_lane(action, row["lane_id"], lanes) for action in recent):
                continue
            override = self.confirmed_override(row["lane_id"], now=instant, context=context) is not None
            if lane_condition(row, now=instant, override=override, floor=self._floor(),
                              reading_ttl_s=self._ttl(), held=held) == CAPACITY:
                opened.append(row["lane_id"])
        return sorted(opened)

    def _weekly_has_room(self, row: dict, instant: datetime) -> bool:
        """C-23.16 (c): a fresh measured weekly window with headroom: only a shorter window is full.

        `limit_reached` does not say which window it is; a lane whose own fresh
        weekly reading is under the floor reopens when its five-hour window
        does, and a weekly credit spent there buys a few hours at most.
        """
        readings = [asdict(item) if is_dataclass(item) else item for item in row.get("readings") or ()]
        return any(item.get("scope") == "account" and item.get("window") == "seven_day"
                   and fresh_provider(item, now=instant, reading_ttl_s=self._ttl())
                   and item["utilization"] < 1 - self._floor() for item in readings)

    def _eligible(self, rows: list[dict], instant: datetime, held: Mapping[str, str]) -> list[dict]:
        """C-23.16 (c), (e): no hold on the lane, and its account reports `limit_reached` in a fresh read."""
        context = self.override_context()
        return sorted([row for row in rows if lane_hold(row, now=instant, held=held) is None
                       and (row.get("probe") or {}).get("limit_reached") is True
                       and (row.get("probe") or {}).get("status") in ("ok", "limited")
                       and self._fresh_usage(row.get("probe") or {}, instant)
                       and (row.get("probe") or {}).get("account_key", row["account_key"]) == row["account_key"]
                       and self.confirmed_override(row["lane_id"], now=instant, context=context) is None],
                      key=_order)

    @staticmethod
    def _inside_expiry_window(expiry: datetime | None, now: datetime, window: timedelta) -> bool:
        return expiry is not None and now + EXPIRY_MARGIN < expiry <= now + window

    def _expiry_hold(self, row: dict, now: datetime) -> tuple[str | None, str | None]:
        """Return the hold and the reason it blocks an expiry spend, if any.

        Only an active account-scope operator row fences admission for every
        model. Its end must cover any still-active event-only hold.
        """
        lane_id = row["lane_id"]
        live = self.store.one("SELECT * FROM lanes WHERE lane_id=?", (lane_id,))
        if live is None or live["account_key"] != row["account_key"]:
            return None, "identity-mismatch"
        closures = self.store.query(
            "SELECT * FROM closures WHERE lane_id=? AND released_at IS NULL "
            "AND (until_at IS NULL OR until_at>?) ORDER BY closure_id", (lane_id, _iso(now)))
        bound = {**row, **live, "closures": closures}
        event_ends = _event_hold_ends(self.store, now=now)
        hold = lane_hold(bound, now=now, held=store_holds(self.store, now=now, event_ends=event_ends))
        if hold and hold != "operator-hold":
            return hold, hold
        if hold == "operator-hold":
            operators = [closure for closure in closures if closure["reason"] == "operator-hold"]
            accounts = [closure for closure in operators if closure["scope"] == "account"]
            if not accounts:
                return hold, "model-scope-hold" if operators else "legacy-hold"
            if lane_id in event_ends:
                event_end = event_ends[lane_id]
                if event_end is None or not any(
                    closure["until_at"] is None
                    or ((end := _moment(closure["until_at"])) is not None and end >= event_end)
                    for closure in accounts
                ):
                    return hold, "legacy-hold"
            # lane_hold reports the operator hold first. A coincident auth or
            # identity fence still blocks this spend.
            if any(closure["reason"] == "auth-dead" for closure in closures):
                return hold, "auth-dead"
            if _probe_latched(bound):
                return hold, "latched"
        if identity_blocked(row) or identity_blocked(bound):
            return hold, "identity-mismatch"
        return hold, None

    def _evaluate_expiry(self, rows: list[dict], result: dict, settings: dict, instant: datetime,
                         current: Callable[[], datetime], cancel: threading.Event | None,
                         deadline: float, target_lane_id: str | None, dry_run: bool,
                         in_window_expiries: dict[str, tuple[datetime, str]]) -> dict | None:
        window = timedelta(hours=settings["expiry_window_h"])
        candidates, skips = [], {}
        history, reconciled = self._history(), self._reconciled()
        for row in rows:
            lane_id = row["lane_id"]
            if row.get("provider") != "codex" or (target_lane_id is not None and lane_id != target_lane_id):
                continue
            listing = self.expiry_listings.get(lane_id)
            in_window = [(expiry, credit_id) for credit_id, expiry in listing.credits
                         if self._inside_expiry_window(expiry, instant, window)] if listing is not None else []
            if unsettled := self._unsettled_expiry_credit(lane_id, history, reconciled):
                skips[lane_id] = "unsettled-on-lane"
                in_window_expiries[lane_id] = unsettled
                continue
            if in_window:
                in_window_expiries[lane_id] = min(in_window)
            elif listing is not None and listing.unparsed_expiries:
                skips[lane_id] = "unparsed-expiry"
                continue
            if instant < self._expiry_retry_after.get(lane_id, instant):
                skips[lane_id] = self._expiry_verify_skips[lane_id]
                continue
            if listing is None or listing.last_success_at is None:
                if listing is not None and listing.status == "identity-mismatch":
                    skips[lane_id] = "identity-mismatch"
                elif _probe_latched(row) and _redeemable([row]):
                    skips[lane_id] = "latched"
                elif _redeemable([row]):
                    probe = row.get("probe") or {}
                    if not _fresh_zero_credits(probe, instant):
                        skips[lane_id] = "not-listed"
                continue
            if not in_window:
                if listing.status == "identity-mismatch":
                    skips[lane_id] = "identity-mismatch"
                continue
            if self._unsettled_on_lane(lane_id, history, reconciled):
                skips[lane_id] = "unsettled-on-lane"
                continue
            gifts, attempted = [], []
            for expiry, credit_id in in_window:
                # Op keys fence across all action kinds, not only the reset
                # history used for the lane's unsettled-action gate.
                prior = self.store.query("SELECT kind,state FROM actions WHERE op_key IN (?,?)",
                                         reset_credit_op_keys(row["account_key"], credit_id))
                if prior:
                    attempted.extend(prior)
                else:
                    gifts.append((expiry, credit_id))
            if not gifts:
                # A demand confirmation may also have spent a cached gift.
                # Never describe its later reappearance as a NOT_SPENT.
                confirmed = any(action["kind"] == "reset-credit" and action["state"] == "confirmed"
                                for action in attempted)
                skips[lane_id] = self._expiry_diagnostics.get(
                    lane_id, "spent-still-listed" if confirmed else "fenced-not-spent")
                continue
            hold, skip = self._expiry_hold(row, instant)
            if skip:
                skips[lane_id] = skip
            elif _redeemable([row]):
                expiry, credit_id = min(gifts)
                candidates.append((expiry, lane_id, credit_id, row, hold))
                if listing.last_success_at < expiry - window:
                    skips[lane_id] = "not-listed"
        if not dry_run:
            if target_lane_id is None:
                self._expiry_skips = skips
            else:
                self._expiry_skips.pop(target_lane_id, None)
                self._expiry_skips.update(skips)
        if skips:
            result["expiry_skips"] = [{"lane_id": lane_id, "reason": reason}
                                      for lane_id, reason in sorted(skips.items())]
        if not candidates:
            return None

        expiry, lane_id, credit_id, row, hold = min(candidates, key=lambda item: item[:3])
        result.update(trigger_reason="expiry", lane_id=lane_id)
        if (cancel is not None and cancel.is_set()) or time.monotonic() >= deadline:
            return {**result, "status": "cancelled"}
        if dry_run:
            return {**result, "status": "would-spend-expiring", "expires_at": _expiry_iso(expiry)}
        lane = self.store.get_lane(lane_id)
        if lane is None or lane.account_key != row["account_key"] or not lane.enabled or lane.owner != "v2":
            return {**result, "status": "lane-changed"}
        adapter = self.adapter_factory(lane)
        answer = self._list(adapter, lane, cancel, deadline, expiry=True)
        checked_at = current()
        self._remember_listing(lane_id, answer, checked_at)
        if (marker := self.inhibited()) is not None:
            return {**result, "status": "inhibited", "inhibited_by": marker}
        if (cancel is not None and cancel.is_set()) or time.monotonic() >= deadline:
            return {**result, "status": "cancelled"}
        status = answer.get("status", "unknown")
        refreshed = self.expiry_listings[lane_id]
        fresh_expiry = min(((expiry, credit_id) for credit_id, expiry in refreshed.credits
                            if self._inside_expiry_window(expiry, checked_at, window)), default=None)
        if status == "ok" and fresh_expiry is not None:
            in_window_expiries[lane_id] = fresh_expiry
        found = False
        for credit in gifted_credits(answer):
            expiry = credit_expiry(credit)
            if credit["id"] == credit_id:
                found = True
                if self._inside_expiry_window(expiry, checked_at, window):
                    break
        else:
            if status == "ok":
                status = "outside-window" if found else "missing"
            skip = "identity-mismatch" if status == "identity-mismatch" else "verify-failed:" + status
            self._expiry_retry_after[lane_id] = checked_at + timedelta(seconds=EXPIRY_VERIFY_RETRY_S)
            self._expiry_verify_skips[lane_id] = skip
            if answer.get("status") == "ok" and fresh_expiry is None and refreshed.unparsed_expiries:
                skip = "unparsed-expiry"
            self._expiry_skips[lane_id] = skip
            return {**result, "status": "identity-mismatch" if status == "identity-mismatch" else "expiry-credit-unverified",
                    **({"error_type": answer["error_type"]} if answer.get("error_type") else {})}

        self._expiry_retry_after.pop(lane_id, None)
        self._expiry_verify_skips.pop(lane_id, None)
        request = {"trigger_reason": "expiry", "expires_at": _expiry_iso(expiry), "job_id": None,
                   "usage_before": {"limit_reached": (row.get("probe") or {}).get("limit_reached"),
                                    "weekly_reset_at": _weekly(row).get("resets_at")},
                   **({"operator": True} if target_lane_id is not None else {}),
                   **({"hold": hold} if hold else {})}
        return self._spend(rows, lane, adapter, credit, request, result, settings, instant,
                           current, cancel, deadline, expiry=expiry, expiry_row=row)

    def evaluate(self, snapshot: dict, *, now: str | datetime | None = None,
                 cancel: threading.Event | None = None, deadline: float | None = None,
                 target_lane_id: str | None = None, dry_run: bool = False,
                 demand: list[dict] | Callable[[], list[dict] | None] | None = None,
                 clock: Callable[[], datetime] | None = None, expiry_only: bool = False) -> dict:
        """C-18.1, C-23.16, C-23.38, C-23.46: at most one credit, on one lane, per pass.

        Demand-driven spends require a job waiting on capacity
        (`Daemon._reset_demand`) whose route has no room and a limited lane
        that a credit can reopen. They keep the minimum interval, the
        reset-lanes-open rule (d), the hold rule (e), the fresh
        `limit_reached` read, and C-23.46's shadow ordering. The automatic
        demand path also refuses a lane whose fresh weekly reading has room.
        A confirmed spend for a job makes that job due at once.

        C-23.16 (h) can redeem a freshly verified expiring gift without demand
        or a limit read, through the interval and reset-lanes-open gates and
        on an operator-held lane whose account-scoped closure still fences
        admission. An outlasting legacy hold, model-only hold and other holds
        still block. Expiry verifies the home account before each listing and
        consume, defers failed verification per lane, and gates unsettled
        actions on that lane rather than fleet-wide. All spends keep the
        switch, marker and never-attempted fences. `target_lane_id` limits
        either spend to the named lane; `expiry_only` skips demand when offline.

        Listing takes seconds per lane, so what the pass opened with is judged
        again just before the spend and once more in the transaction that
        writes the action, on the lanes as the store then has them and the
        time `clock` then reads: (d), and the chosen lane's own eligibility and
        holds (`lane-changed`). The minimum interval is measured from the pass's
        `now`, the stricter end, back to the time the last spend was published,
        which is `clock`'s reading once its consume returned (the action is
        written and claimed at the readings of then too), so it runs between
        consumes, not pass starts. Without a `clock` (a test, a preview) time
        stands at `now`; the daemon always passes its own.
        """
        instant = _time(now or snapshot.get("now") or datetime.now(timezone.utc))
        settings = self._settings()
        started = time.monotonic()
        deadline = deadline if deadline is not None else started + 60

        def current() -> datetime:
            """C-23.16 (d): the time now, never before the pass's own `now`."""
            return max(instant, _time(clock())) if clock is not None else instant
        if not self._lock.acquire(blocking=False):
            return {"status": "evaluation-running"}
        try:
            if not dry_run:
                self._settle_terminal_expiry_actions(instant)
            all_rows = [dict(row) for row in snapshot.get("lanes", ())]
            rows = _redeemable(all_rows)
            manual = target_lane_id is not None
            automatic = not manual and not dry_run
            trigger = "operator" if manual else "waiting-demand"
            result = {"status": "disabled", "trigger_reason": trigger,
                      "fleet_credits_remaining": fleet_credits_remaining(all_rows),
                      **({"dry_run": True, "credit_verified": False} if dry_run else {}),
                      **({"target_lane_id": target_lane_id} if manual else {})}
            hold = self.inhibited()
            if automatic and (hold or not settings["enabled"] or not settings["expiry_window_h"]):
                self._expiry_skips.clear()
                self._record_expiry_skips({}, instant, keep_deadlines=False)
            if hold:
                return {**result, "status": "inhibited", "inhibited_by": hold}
            if not settings["enabled"]:
                # Off is off, for the timer and an operator's lane alike, as before.
                return result
            gate = self._gate(self._history(), self._reconciled(), instant, settings)
            if settings["expiry_window_h"]:
                in_window_expiries: dict[str, tuple[datetime, str]] = {}
                expiry_result = self._evaluate_expiry(all_rows, result, settings, instant, current,
                                                      cancel, deadline, target_lane_id, dry_run, in_window_expiries)
                if automatic:
                    self._record_expiry_skips(in_window_expiries, instant)
                if expiry_result is not None:
                    return expiry_result
            if gate:
                return {**result, "status": gate}
            if expiry_only:
                return {**result, "status": "no-expiring-credit"}
            holds = store_holds(self.store, now=instant)
            opened = self.reset_lanes_open(rows, now=instant, held=holds)
            if opened:
                return {**result, "status": "reset-lane-open", "reset_lanes": opened}
            eligible = self._eligible(rows, instant, holds)
            if manual:
                target = next((row for row in all_rows if row.get("lane_id") == target_lane_id), None)
                held = lane_hold(target, now=instant, held=holds) if target is not None else None
                if held:
                    return {**result, "status": "lane-held", "lane_id": target_lane_id, "hold": held}
                eligible = [row for row in eligible if row["lane_id"] == target_lane_id]
            else:
                # C-23.16 (c): the timer spends no weekly credit where only a shorter
                # window is full; an operator naming the lane may.
                eligible = [row for row in eligible if not self._weekly_has_room(row, instant)]
            if not eligible:
                # No lane a credit could go on: the queue need not be read.
                return {**result, "status": "no-eligible-lane", "candidate_lanes": []}
            reader = demand if callable(demand) else None
            if reader is not None:
                demand = reader()
            if demand is None:
                return {**result, "status": "no-demand",
                        "detail": "No admission view of waiting jobs; nothing is spent without one."}
            waiting = [dict(item) for item in demand]
            result["waiting"] = [{key: item.get(key) for key in
                                  ("job_id", "verdict", "capacity_lanes", "limited_lanes")}
                                 for item in waiting]
            by_lane = {row["lane_id"]: row for row in eligible}
            plan = [(item, sorted([by_lane[lane] for lane in item.get("limited_lanes") or ()
                                   if lane in by_lane], key=_order))
                    for item in waiting if item.get("verdict") == "codex-demand"]
            if not plan:
                return {**result, "status": "no-demand"}
            if not any(candidates for _, candidates in plan):
                return {**result, "status": "no-eligible-lane", "candidate_lanes": []}
            if dry_run:
                job, candidates = next((job, candidates) for job, candidates in plan if candidates)
                return {**result, "status": "would-evaluate",
                        "candidate_lanes": [row["lane_id"] for row in candidates], "job_id": job.get("job_id"),
                        "detail": "Cached eligibility only; execution must list a concrete gifted credit."}
            listed: dict[str, tuple[Any, list[dict]]] = {}
            selected, missed = None, None
            for job, candidates in plan:
                if not candidates:
                    continue
                choice, status = self._select(candidates, rows, listed, cancel, deadline, result, instant)
                if status == "cancelled":
                    return {**result, "status": "cancelled"}
                if choice is not None:
                    selected = (job, *choice)
                    break
                missed = missed or status
            if selected is None:
                return {**result, "status": missed or "no-concrete-credit"}
            job, row, lane, adapter, credit = selected
            if (cancel is not None and cancel.is_set()) or time.monotonic() >= deadline:
                return {**result, "status": "cancelled"}
            job_id = job.get("job_id")
            # C-23.16 (c)-(e): while entitlements were listed a limit closure can
            # have expired, a hold landed, or a reading or release landed. Judge
            # the lanes again as they stand now; the job's own route is judged after.
            refused = self._refused(all_rows, current(), lane.lane_id, manual=manual)
            if refused:
                return {**result, **refused, "job_id": job_id}
            if reader is not None:
                # Listing can take seconds per lane. Judge the job again just
                # before spending: a lane on its route may have opened meanwhile.
                again = next((item for item in reader() or () if item.get("job_id") == job_id), None)
                if (again is None or again.get("verdict") != "codex-demand"
                        or lane.lane_id not in (again.get("limited_lanes") or ())):
                    return {**result, "status": "demand-changed", "job_id": job_id,
                            **({"verdict": again.get("verdict")} if again else {})}
            request = {"trigger_reason": trigger,
                       "usage_before": {"limit_reached": True, "weekly_reset_at": _weekly(row).get("resets_at")},
                       "job_id": job_id, "demand": {key: job.get(key) for key in
                                                    ("verdict", "capacity_lanes", "limited_lanes")}}
            return self._spend(all_rows, lane, adapter, credit, request, result, settings, instant,
                               current, cancel, deadline, manual=manual)
        finally:
            self._lock.release()

    def _spend(self, rows: list[dict], lane, adapter, credit: dict, request: dict, result: dict,
               settings: dict, instant: datetime, current: Callable[[], datetime],
               cancel: threading.Event | None, deadline: float, *, manual: bool = False,
               expiry: datetime | None = None, expiry_row: dict | None = None) -> dict:
        """Claim, consume and publish one concrete gift for either trigger."""
        action_id, holder = str(uuid.uuid4()), str(uuid.uuid4())
        job_id = request["job_id"]
        request.update(credit_id=credit["id"], redeem_request_id=str(uuid.uuid4()),
                       account_key=lane.account_key, lane_id=lane.lane_id)
        with self.store.transaction("action.pending", lane_id=lane.lane_id,
                                    data={"action_id": action_id}) as conn:
            bound = self.store.get_lane(lane.lane_id)
            if (bound is None or bound.owner != 'v2' or not bound.enabled
                    or bound.account_key != lane.account_key
                    or bound.credential != lane.credential):
                return {**result, 'status': 'lane-changed', "lane_id": lane.lane_id}
            hold = self.inhibited()
            if hold:
                return {**result, "status": "inhibited", "inhibited_by": hold}
            # A second ResetCredits component cannot cross the durable gate.
            history, reconciled = self._history(), self._reconciled()
            if expiry_row is None:
                if gate := self._gate(history, reconciled, instant, settings):
                    return {**result, "status": gate}
            elif self._unsettled_on_lane(lane.lane_id, history, reconciled):
                self._expiry_skips[lane.lane_id] = "unsettled-on-lane"
                return {**result, "status": "unsettled-action"}
            moment = current()
            if expiry_row is not None:
                hold, skip = self._expiry_hold(expiry_row, moment)
                if skip:
                    self._expiry_skips[lane.lane_id] = skip
                    return {**result, "status": "lane-changed", "hold": skip}
                if hold:
                    request["hold"] = hold
                else:
                    request.pop("hold", None)
                if not self._inside_expiry_window(expiry, moment, timedelta(hours=settings["expiry_window_h"])):
                    self._expiry_retry_after[lane.lane_id] = moment + timedelta(seconds=EXPIRY_VERIFY_RETRY_S)
                    self._expiry_verify_skips[lane.lane_id] = self._expiry_skips[lane.lane_id] = "verify-failed:outside-window"
                    return {**result, "status": "expiry-credit-unverified"}
                # Held lanes have no fresh usage identity. Refuse *before*
                # inserting the action (and permanently fencing this gift).
                key = getattr(adapter, "reset_credit_account_key", lambda _: None)(lane)
                if key is None or key != lane.account_key:
                    self._expiry_retry_after[lane.lane_id] = moment + timedelta(seconds=EXPIRY_VERIFY_RETRY_S)
                    self._expiry_verify_skips[lane.lane_id] = self._expiry_skips[lane.lane_id] = "identity-mismatch"
                    return {**result, "status": "identity-mismatch"}
            else:
                # C-23.16 (c)-(e): judge the lane once more where the action is written.
                refused = self._refused(rows, moment, lane.lane_id, manual=manual)
                if refused:
                    return {**result, **refused, "job_id": job_id}
                waiting_row = conn.execute("SELECT state,wait_reason,cancel_requested_at FROM jobs WHERE job_id=?",
                                           (job_id,)).fetchone()
                if waiting_row is None or waiting_row[0] != "waiting" or waiting_row[1] != "capacity" or waiting_row[2]:
                    return {**result, "status": "demand-gone", "job_id": job_id}
                # C-11.10: a hold committed since demand was read keeps the job.
                held = task_holds.job_held(conn, job_id, moment)
                if held is not None:
                    return {**result, "status": "demand-gone", "job_id": job_id,
                            **({"sandbox_held": held["sandbox"]} if "sandbox" in held else
                               {"task_held": held["task"]})}
            if conn.execute("SELECT 1 FROM actions WHERE op_key IN (?,?)",
                            reset_credit_op_keys(lane.account_key, credit["id"])).fetchone():
                if expiry_row is not None:
                    self._expiry_skips[lane.lane_id] = "fenced-not-spent"
                return {**result, "status": "already-attempted"}
            self.store.add_action(action_id=action_id, kind="reset-credit", op_key=lane.account_key + ":" + credit["id"],
                                  subject=lane.lane_id, request_json=_json(request), created_at=_iso(moment),
                                  updated_at=_iso(moment))
        if not self.actions.claim(action_id, holder, now=_iso(current())):
            return {**result, "status": "claim-lost"}
        timeout = max(.001, min(15., deadline - time.monotonic()))

        def consume() -> dict:
            # The consume boundary itself refuses while the marker exists (C-23.16 (f)).
            hold = self.inhibited()
            if hold:
                return {"status": "inhibited", "inhibited_by": hold}
            if expiry_row is not None:
                # Refuse a home change in the small gap after the action write
                # too: the adapter checks the actual auth used for the request.
                return adapter.consume_reset_credit(lane, credit, request["redeem_request_id"], {},
                                                    timeout=timeout, require_identity=True)
            return adapter.consume_reset_credit(lane, credit, request["redeem_request_id"], {}, timeout=timeout)

        consumed = _bounded(consume, cancel, min(deadline, time.monotonic() + timeout),
                            self._http_slots[lane.lane_id])
        # C-23.16 (d): the interval runs from this publication, read once the
        # consume has returned, so the next spend is `min_interval_min` after
        # this consume (to the store's whole second), however long the
        # listing before it took; not from the pass's start.
        settled_at = _iso(current())
        if consumed.get("error_type"):
            result["error_type"] = consumed["error_type"]
        windows = consumed.get("windows_reset")
        confirmed = consumed.get("status") == "ok" and consumed.get("code") == "reset" and (
            isinstance(windows, int) and not isinstance(windows, bool) and windows > 0)
        # C-23.16 (d): `failed` only where no credit was spent (NOT_SPENT);
        # any other answer, a 2xx of another shape included, is `unknown`.
        not_spent = consumed.get("status") in NOT_SPENT or (
            expiry_row is not None and consumed.get("status") == "identity-mismatch")
        state = "confirmed" if confirmed else "failed" if not_spent else "unknown"
        with self.store.transaction("reset-credit.result", lane_id=lane.lane_id, data={"action_id": action_id}) as conn:
            if not self.actions.publish(action_id, holder, state, consumed, now=settled_at):
                return {**result, "status": "result-discarded", "action_id": action_id}
            if confirmed:
                self._release(lane.lane_id, settled_at, action_id=action_id)
                override = {"action_id": action_id, "confirmed_at": settled_at,
                            "weekly_reset_at": _iso(_time(settled_at) + timedelta(days=7)),
                            "clock_source": "guessed"}
                self.store.add_event("reset-credit.confirmed", lane_id=lane.lane_id, data=override)
                result.update(override=override, fleet_credits_remaining=fleet_credits_remaining(rows, spent_lane=lane.lane_id))
                # C-23.16 (c): the reset is for this job; it is looked at again at once.
                if job_id is not None:
                    self._job_due(conn, action_id, job_id, lane.lane_id, settled_at)
        if confirmed:
            self._forget_expiry_credit(lane.lane_id, credit["id"])
        if expiry_row is not None:
            if confirmed:
                self._expiry_skips.pop(lane.lane_id, None)
            elif state == "failed":
                self._expiry_diagnostics[lane.lane_id] = "fenced-not-spent"
                self._expiry_skips[lane.lane_id] = (
                    "identity-mismatch" if consumed.get("status") == "identity-mismatch" else "fenced-not-spent")
            else:
                self._expiry_skips[lane.lane_id] = "unsettled-on-lane"
        return {**result, "status": state, "action_id": action_id, "lane_id": lane.lane_id, "job_id": job_id}

    def _job_due(self, conn, action_id: str, job_id: str, lane_id: str, stamp: str, *,
                 original_state: str | None = None) -> None:
        """C-23.16 (c): the job a reset was spent for is due now, if it still waits on capacity.

        Only a capacity wait is brought forward: a workspace wait's clock counts
        its retries (C-6.10)."""
        changed = conn.execute("UPDATE jobs SET next_check_at=? WHERE job_id=? AND state='waiting' "
                               "AND wait_reason='capacity' AND cancel_requested_at IS NULL", (stamp, job_id)).rowcount
        if changed:
            self.store.add_event("reset-credit.job-due", lane_id=lane_id, job_id=job_id,
                                 data={"action_id": action_id, "job_id": job_id, "lane_id": lane_id,
                                       **({"original_state": original_state} if original_state else {})})

    def _lanes_now(self, rows: list[dict], instant: datetime) -> list[dict]:
        """C-23.16 (c)-(e): the redeemable lanes as the store has them at `instant`.

        Each Codex lane's row, readings and closures are read again, so a limit
        closure that expired, a hold or a reading that landed, or a lane an
        operator released or disabled is seen. What only the pass's snapshot
        carries (the probe's verdict, the app login's shadow) is kept from `rows`.
        """
        known = {row["lane_id"]: row for row in rows}
        lanes = [lane for lane in self.store.lane_rows() if lane["provider"] == "codex"]
        view = build_view(lanes, [reading for lane in lanes for reading in self.store.list_readings(lane["lane_id"])],
                          [closure for lane in lanes for closure in self.store.list_closures(lane["lane_id"])],
                          now=instant, reading_ttl_s=self._ttl())
        merged = []
        for row in view["lanes"]:
            prior = known.get(row["lane_id"], {})
            merged.append({**prior, **row, "in_flight": prior.get("in_flight", row.get("in_flight", 0))})
        return _redeemable(merged)

    def _refused(self, rows: list[dict], instant: datetime, lane_id: str, *, manual: bool) -> dict | None:
        """C-23.16 (c)-(e): what, as the lanes stand at `instant`, now forbids a spend on `lane_id`.

        Demand spends keep (d) and the lane's own eligibility: no hold, a
        fresh `limit_reached` read of its account, and no override standing.
        The automatic demand path also refuses fresh weekly headroom.
        """
        rows = self._lanes_now(rows, instant)
        holds = store_holds(self.store, now=instant)
        opened = self.reset_lanes_open(rows, now=instant, held=holds)
        if opened:
            return {"status": "reset-lane-open", "reset_lanes": opened}
        row = next((row for row in rows if row["lane_id"] == lane_id), None)
        if (row is None or not self._eligible([row], instant, holds)
                or (not manual and self._weekly_has_room(row, instant))):
            return {"status": "lane-changed", "lane_id": lane_id,
                    **({"hold": held} if row is not None and (held := lane_hold(row, now=instant, held=holds)) else {})}
        return None

    def _select(self, candidates: list[dict], rows: list[dict], listed: dict,
                cancel: threading.Event | None, deadline: float, result: dict, instant: datetime):
        """C-23.38, C-23.46: the first concrete gift on one job's ordered candidate lanes.

        Returns ((row, lane, adapter, credit), "selected") or (None, status).
        Unshadowed candidates come first, furthest weekly reset first. A
        lane's concrete gifts are ordered by expiry, unknown/no expiry last. A
        shadowed candidate is tried only after every unshadowed lane a credit
        may go on, candidate or not, has been listed without a gift: a gift on
        any such lane excludes it. Demand-driven redemption skips held lanes
        (C-23.16 (e)); holds are read again before each listing so one that
        lands during the pass counts too. `listed`
        caches each lane's entitlements for the pass, so no lane is asked twice
        however many waiting jobs name it. The marker refuses listing too
        (C-23.16 (f)).
        """
        holds = store_holds(self.store, now=instant)
        candidates = sorted(candidates, key=_shadowed)
        candidate_ids = {row["lane_id"] for row in candidates}
        if any(_shadowed(row) for row in candidates):
            blockers = sorted([row for row in rows if not _shadowed(row) and row["lane_id"] not in candidate_ids
                               and lane_hold(row, now=instant, held=holds) is None], key=_order)
            candidates = ([row for row in candidates if not _shadowed(row)] + blockers
                          + [row for row in candidates if _shadowed(row)])
        unshadowed_has_gifts = False
        for row in candidates:
            if _shadowed(row) and unshadowed_has_gifts:
                return None, "shadow-excluded"
            if (cancel is not None and cancel.is_set()) or time.monotonic() >= deadline:
                return None, "cancelled"
            if self.inhibited():
                return None, "inhibited"
            lane = self.store.get_lane(row["lane_id"])
            if lane is None or lane.owner != 'v2' or not lane.enabled:
                continue
            if lane.lane_id not in listed:
                if lane_hold(row, now=instant, held=store_holds(self.store, now=instant)) is not None:
                    continue
                adapter = self.adapter_factory(lane)
                answer = self._list(adapter, lane, cancel, deadline)
                if answer.get("error_type"):
                    result["error_type"] = answer["error_type"]
                listed[lane.lane_id] = (adapter, gifted_credits(answer))
            adapter, gifts = listed[lane.lane_id]
            unshadowed_has_gifts = unshadowed_has_gifts or (not _shadowed(row) and bool(gifts))
            if row["lane_id"] not in candidate_ids and gifts:
                return None, "shadow-excluded"
            concrete = [credit for credit in gifts if not self.store.one(
                "SELECT action_id FROM actions WHERE op_key IN (?,?)",
                reset_credit_op_keys(lane.account_key, credit["id"]))]
            if concrete:
                concrete.sort(key=lambda credit: credit_expiry(credit) or datetime.max.replace(tzinfo=timezone.utc))
                return (row, lane, adapter, concrete[0]), "selected"
        return None, "no-concrete-credit"

    def _release(self, lane_id: str, now: str, *, action_id: str) -> None:
        with self.store.transaction("reset-credit.closures-released", lane_id=lane_id,
                                    data={"action_id": action_id}) as conn:
            conn.execute("UPDATE closures SET released_at=? WHERE lane_id=? AND released_at IS NULL "
                         "AND (reason IN ('local-backoff','cooldown') OR (scope='account' AND reason IN ('provider-limit','credits')))",
                         (now, lane_id))

    def settle_by_usage(self, lane_id: str, probe: dict, *, now: str | datetime | None = None) -> dict | None:
        """C-19.1, C-23.13: append read reconciliation; preserve the original result.

        C-23.16 (c): an `unknown` consume spent for a waiting job is a spend
        once its lane reads open; in the same transaction the job, if it still
        waits on capacity, is made due at once, exactly as a confirmation would.
        C-23.16 (h): a lane can already be open before an expiry spend, so only
        a listing can establish what happened to an unknown expiry action.
        Its lifetime and grace passing retires it without claiming a spend.
        An open usage read settles a confirmed expiry action and retires its
        C-23.17 override.
        """
        instant = _time(now or datetime.now(timezone.utc))
        stamp = _iso(instant)
        if probe.get("status") != "ok" or probe.get("limit_reached") is not False or probe.get("allowed") is False:
            return None
        lane = self.store.get_lane(lane_id)
        if lane is not None and probe.get("account_key") is not None and probe["account_key"] != lane.account_key:
            return None
        if not self._fresh_usage(probe, instant):
            return None
        observed = _usage_observed(probe)
        reconciled, result = self._reconciled(), None
        for action in self._history():
            if not self._belongs_to_lane(action, lane_id) or action["action_id"] in reconciled or action["state"] not in ("unknown", "confirmed"):
                continue
            try:
                request = json.loads(action.get("request_json") or "{}")
            except ValueError:
                request = {}
            if action["state"] == "unknown" and request.get("trigger_reason") == "expiry":
                continue
            if observed < _time(action["updated_at"]):
                continue
            result = {"action_id": action["action_id"], "effective_state": "settled",
                      "outcome": "usage-open", "observed_at": _iso(observed),
                      "original_state": action["state"], "reconciled_at": stamp}
            with self.store.transaction("action.reconciliation", lane_id=lane_id) as conn:
                self.store.add_event("action.reconciled", lane_id=lane_id, data=result)
                self._release(lane_id, stamp, action_id=action["action_id"])
                if action["state"] == "unknown":
                    try:
                        job_id = json.loads(action.get("request_json") or "{}").get("job_id")
                    except ValueError:
                        job_id = None
                    if isinstance(job_id, str) and not self.store.one(
                            "SELECT 1 FROM attempts WHERE job_id=? AND reserved_at>=?", (job_id, action["updated_at"])):
                        self._job_due(conn, action["action_id"], job_id, lane_id, stamp, original_state="unknown")
        return result

    def override_context(self) -> dict:
        """What `confirmed_override` reads, read once for a pass over every lane.

        A view asks about each of its ~20 lanes, and each question read the
        whole reset-credit history, every reconciliation event and a lane row
        per action: hundreds of statements per view, several views per
        admission pass (C-3.7, 2026-09-25)."""
        return {"reconciled": self._reconciled(), "history": self._history(), "lanes": {}}

    def confirmed_override(self, lane_id: str, *, now: str | datetime | None = None,
                           context: dict | None = None) -> dict | None:
        """C-23.17: reopen during usage propagation without inventing percentages."""
        instant = _time(now or datetime.now(timezone.utc))
        context = context or self.override_context()
        reconciled, lanes = context["reconciled"], context["lanes"]
        for action in reversed(context["history"]):
            if not self._belongs_to_lane(action, lane_id, lanes) or action["state"] != "confirmed" or action["action_id"] in reconciled:
                continue
            confirmed = _time(action["updated_at"])
            if confirmed + timedelta(days=7) <= instant:
                return None
            return {"action_id": action["action_id"], "confirmed_at": _iso(confirmed),
                    "weekly_reset_at": _iso(confirmed + timedelta(days=7)), "clock_source": "guessed"}
        return None
