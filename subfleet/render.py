"""Human-readable, side-effect-free status, decisions and notice headers (C-9.1, C-11.5, C-15.1)."""

from __future__ import annotations

import json
import math
from collections.abc import Iterable, Mapping
from dataclasses import asdict, is_dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import task_holds
from .capacity import ACTIVE_ATTEMPT_STATES, build_view
from .contracts import READING_TTL_S, attempt_dir, hold_note_of, hold_source
from .launch_env import refused_reference
from .quota_projection import instant, weekly_projections
from .store import attempt_evidence, not_counted

PROVIDER_LIMITS = ("provider-limit", "credits", "cooldown")


def projection_text(projection: Mapping[str, Any]) -> str:
    reset = instant(projection["resets_at"]).strftime("%a %H:%MZ")
    basis = "; rate unknown" if projection["basis"] == "rate unknown" else ""
    return (f"~{projection['projected_unused'] * 100:.0f}% unused at reset {reset} "
            f"(projection{basis})")


def projection_totals(lanes: Any) -> list[str]:
    """Sum account windows once per lane; model scopes do not add lane-weeks."""
    providers: dict[str, list[Mapping[str, Any]]] = {}
    for lane in lanes:
        projection = lane.get("weekly_projections", {}).get("account")
        if projection is not None:
            providers.setdefault(lane["provider"], []).append(projection)
    lines = []
    for provider, projections in sorted(providers.items()):
        total = math.fsum(row["projected_unused"] for row in projections)
        through = max(instant(row["resets_at"]) for row in projections).strftime("%a %H:%MZ")
        unknown = sum(row["basis"] == "rate unknown" for row in projections)
        suffix = f" ({unknown} rate unknown)" if unknown else ""
        lines.append(f"{provider}: ~{total:.1f} of {len(projections)} lane-weeks projected unused by {through}{suffix}")
    return lines


def _row(value: Any) -> dict[str, Any]:
    return asdict(value) if is_dataclass(value) else dict(value)


def _label(value: Any) -> str:
    return str(getattr(value, "value", value))


def evidence_rows(value: Any, *fields: str) -> list[Mapping[str, Any]]:
    """Only display rows with the text fields their reader needs."""
    if not isinstance(value, (list, tuple)):
        return []
    return [row for row in value if isinstance(row, Mapping)
            and all(isinstance(row.get(key), str) and row[key] for key in fields)]


def _provider_usage(row: Mapping[str, Any]) -> bool:
    used = row.get("utilization")
    return (row.get("label") in ("provider", "stale-provider")
            and isinstance(used, (int, float)) and not isinstance(used, bool)
            and math.isfinite(used) and used >= 0)


def future_reset(value: Any, now: str | datetime | None) -> str | None:
    """Keep a provider clock only while it is ahead of the view being explained."""
    if not isinstance(value, str) or not value:
        return None
    try:
        reset = instant(value)
        return value if now is None or reset > instant(now) else None
    except (AttributeError, TypeError, ValueError, OverflowError):
        return None


def reading_text(value: Any, *, now: str | datetime | None = None) -> str:
    """C-9.1: provider numbers are percentages; all other evidence is words."""
    reading = _row(value)
    label = _label(reading.get("label", "unknown"))
    utilization = reading.get("utilization")
    numeric = _provider_usage(reading)
    result = f"{reading.get('scope', 'account')}/{reading.get('window', 'unknown')} "
    result += f"{utilization * 100:g}% used" if numeric else label
    details = [label] if numeric else []
    if reading.get("source"):
        details.append(f"source={reading['source']}")
    if isinstance(reading.get("age_s"), (int, float)):
        details.append(f"age={reading['age_s']:g}s")
    elif reading.get("observed_at"):
        details.append(f"observed={reading['observed_at']}")
    if numeric and future_reset(reading.get("resets_at"), now):
        details.append(f"reset={reading['resets_at']}")
    if label == "stale-provider":
        details.append("stale")
    return result + (" [" + "; ".join(details) + "]" if details else "")


def lane_home(lane: Mapping[str, Any]) -> str:
    """The same public lane name in alerts, status, notices and acknowledgements."""
    return str(lane.get("home") or lane.get("credential_ref") or lane.get("lane_id") or "the lane")


def _held_text(closure: Mapping[str, Any], *, home: str | None = None) -> str:
    """C-9.6: the operator's end is a safety bound, with the validated stored note."""
    note = hold_note_of(closure.get("source_event"))
    text = "held (operator-hold)"
    if closure.get("until_at"):
        text += f" until at most {closure['until_at']}"
    return (f"{home}: " if home else "") + text + (f" - {note}" if note else "")


def exhausted_readings(closure: Mapping[str, Any], readings: Iterable[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    """The timer may store the latest reset across *all* windows, even healthy ones."""
    if closure.get("reason") != "provider-limit" or not closure.get("lane_id") or not closure.get("scope"):
        return []
    return [row for row in readings if isinstance(row, Mapping)
            and row.get("lane_id") == closure["lane_id"] and row.get("scope") == closure["scope"]
            and isinstance(row.get("window"), str) and row["window"]
            and (not closure.get("window") or row["window"] == closure["window"])
            and _provider_usage(row) and row["utilization"] >= 1]


def earliest_usage_reset(readings: Iterable[Mapping[str, Any]], *,
                         now: str | datetime | None = None) -> tuple[str | None, str | None]:
    """C-9.6: only a provider usage reading can supply a reset, never a closure deadline."""
    clocks = []
    for row in readings:
        if not isinstance(row, Mapping) or not _provider_usage(row) or not row.get("resets_at"):
            continue
        try:
            reset = instant(row["resets_at"])
            if now and reset <= instant(now):
                continue
        except (AttributeError, TypeError, ValueError, OverflowError):
            continue
        # Reading.resets_at is a provider timestamp. The fallback guessed
        # by the timer is stored only on Closure, never on Reading.
        clocks.append((reset, _label(row.get("clock_source") or "reported")))
    if not clocks:
        return None, None
    reset, source = min(clocks)
    return reset.isoformat().replace("+00:00", "Z"), source


def closure_description(closure: Mapping[str, Any], readings: Iterable[Mapping[str, Any]] = (), *,
                        now: str | datetime | None = None) -> str:
    """C-9.6: scope determines where a closure applies, never why it applies."""
    reason = _label(closure.get("reason"))
    if reason == "operator-hold":
        return _held_text(closure)
    if reason not in PROVIDER_LIMITS and reason != "auth-dead":
        return "lane unavailable (reason unknown)"
    scope = closure.get("scope")
    model = f" on {scope}" if scope and scope != "account" else ""
    end = closure.get("until_at") or "unknown"
    clock = f" ({_label(closure['clock_source'])} clock)" if closure.get("clock_source") else ""
    if reason == "provider-limit":
        exhausted = exhausted_readings(closure, readings)
        windows = {row["window"] for row in exhausted}
        window = next(iter(windows)) if len(windows) == 1 else "unknown"
        reset, source = earliest_usage_reset(exhausted, now=now)
        text = f"account reached its limit{model} (provider-limit, window {window})"
        if reset:
            action = "earliest reset" if len(windows) > 1 else "resets"
            text += f", {action} {reset} ({source} clock)"
        else:
            text += ", reset unknown"
        if reset != end or (clock and closure["clock_source"] != source):
            text += f", closure until {end}{clock}"
        return text
    return f"{reason}{model} until {end}{clock}"


def closure_line(value: Any, *, home: str | None = None, readings: Iterable[Mapping[str, Any]] = (),
                 now: str | datetime | None = None) -> str:
    """One named lane in status or a pin refusal."""
    closure = _row(value)
    lane = (home or lane_home(closure)) if closure.get("reason") == "operator-hold" else closure.get("lane_id")
    return f"{lane}: {closure_description(closure, readings, now=now)}"


def closure_text(value: Any, *, home: str | None = None, readings: Iterable[Mapping[str, Any]] = (),
                 now: str | datetime | None = None) -> str:
    """Detailed capacity and decision evidence includes the source event."""
    closure = _row(value)
    if closure.get("reason") == "operator-hold":
        return _held_text(closure, home=home or lane_home(closure))
    result = closure_description(closure, readings, now=now)
    if closure.get("source_event"):
        result += f" (event={closure['source_event']})"
    return result


def attempt_accounting(attempts) -> list[str]:
    """C-4.5, C-15.1: the same accounting for show, why and the finish notice."""
    lines = []
    for row in attempts:
        seq, lane_id, detail = row["seq"], row["lane_id"], row["outcome_detail"]
        data = row["evidence_json"]
        reason = not_counted(row)
        if reason == "reserved-no-launch":
            lines.append(f"attempt a{seq} never launched and was not counted against max_attempts")
        elif reason == "limited":
            lines.append(f"attempt a{seq} on lane {lane_id} was limited before the model answered "
                         "and was not counted against max_attempts")
        elif reason == "lane_fault":
            lines.append(f"attempt a{seq}: lane {lane_id} went auth-dead ({detail or '-'}); it is disabled until "
                         f"`subfleet lanes enroll` rebinds its credential, and the job moved on to the next lane "
                         f"without counting the attempt")
        elif row["outcome_class"] == "auth-dead" and (attempt_evidence(data) or {}).get("auth_dead_again"):
            lines.append(f"attempt a{seq}: lane {lane_id} answered auth-dead too; two lanes refusing one job "
                         f"points at the job, so {lane_id} was left enabled")
    return lines


def attempt_shell_text(job: Mapping[str, Any]) -> str:
    """C-12.4: capability of the recorded attempt, unknown for older records.

    A sentence only for `none` and `commands` (design-r2 section 2): a writable
    review says `publish: denied` alone, and a writable job that may publish (a
    build) says nothing (#221 review r1b, P3-3).
    """
    if isinstance(job.get("job"), Mapping):
        job = {**job, **job["job"]}
    attempts = job.get("attempts") or ()
    attempt = job.get("attempt") or (attempts[-1] if attempts else job)
    capability = attempt.get("capability")
    denied = "; publish: denied" if attempt.get("publish_denied") else ""
    if capability is None or capability == "writable":
        return denied.removeprefix("; ")
    evidence = attempt_evidence(attempt.get("evidence_json")) or {}
    model = evidence.get("model_short") or attempt.get("model_requested") or job.get("model") or "unknown"
    sandbox = job.get("sandbox") or attempt.get("sandbox") or "unknown"
    lane = attempt.get("lane_id") or job.get("lane_id") or "unknown"
    text = f"ran {sandbox} on {lane} ({model})"
    if capability == "none":
        text += " with no shell: it could not run any command"
    else:
        text += ": commands ran, but nothing could be written, temp files included, so pytest could not run"
    return text + denied


def notice_header(job: Mapping[str, Any], state_root: str | Path, *,
                  require_file: bool = False) -> str:
    """C-15.1: the first line of a job's notice, from the job row alone.

    `<job id>: <state>; rc=<rc>; deliverable=<path>; out=<-o path>`. State and
    rc are the job's, as the transaction that made it terminal wrote them: the
    same pair `wait`, `runs` and `runs show` report, never the final attempt's
    outcome class and return code, which the summary line carries. The two
    paths name files only for an accepted job, the one job whose deliverable
    is its result and whose `-o` file the daemon writes (C-4.3, C-8.3); any
    other job prints `-` for both, whatever its attempt left on disk
    (incident: 2026-09-24, three Codex jobs cancelled while running were
    announced `ok; rc=0; deliverable=...; out=...` from the attempt, with an
    interim progress message as the deliverable, while the job was `cancelled`
    with rc 130 and nothing was exported; the hook fallback then announced the
    same jobs `cancelled; rc=130` from the job row).

    The daemon's notice and the PostToolUse hook's fallback line both call
    this, so one terminal state cannot be rendered two ways. `state_root` is
    the resolved state root the daemon writes attempt directories under
    (C-2.3); the deliverable of an accepted job is that attempt's
    `deliverable.md` (C-8.2). `require_file` names that path only when the
    file is there: the hook's fallback may be rendering a job the importer
    brought from v1, whose deliverable stayed in its v1 run directory, and a
    path that does not exist is not one to offer. The daemon's notice never
    needs it: the transaction that accepts an attempt follows its published
    deliverable.
    """
    job_id = str(job.get("job_id"))
    rc = job.get("rc")
    accepted = job.get("accepted_attempt_id") if job.get("state") == "succeeded" else None
    deliverable = out = "-"
    if accepted:
        seq = str(accepted).rpartition("/a")[2]
        if seq.isdigit():
            path = attempt_dir(Path(state_root), job_id, int(seq)) / "deliverable.md"
            if not require_file or path.is_file():
                deliverable = str(path)
        out = job.get("out_path") or "-"
    return (f"{job_id}: {job.get('state')}; rc={'-' if rc is None else rc}; "
            f"deliverable={deliverable}; out={out}")


def uncommitted_text(record: Mapping[str, Any] | None) -> str:
    """D-SH1 round 6: what a policy review's worktree holds of its caller's
    uncommitted work, or why it read the checkout in place instead."""
    if not isinstance(record, Mapping) or not record:
        return ""
    if record.get("fallback"):
        return ("ran read-only in the caller's checkout: its uncommitted changes could not be "
                f"copied into a worktree ({record['fallback']})")
    return (f"the worktree included the caller's uncommitted changes as of submit: {record.get('files')} files "
            f"({record.get('tracked')} tracked, {record.get('untracked')} untracked)")


def notice_text(job: Mapping[str, Any], state_root: str | Path, summary: str, *,
                require_file: bool = False) -> str:
    """C-15.1: preserve every existing line; launch evidence is the final line.

    A policy review's workspace line (`uncommitted_text`) comes just before it.
    """
    text = notice_header(job, state_root, require_file=require_file) + "\n" + summary
    workspace = uncommitted_text(job.get("uncommitted"))
    capability = attempt_shell_text(job)
    return text + (f"\n{workspace}" if workspace else "") + (f"\n{capability}" if capability else "")


def append_notice_detail(text: str, detail: str) -> str:
    """Add a later export/push result before recorded launch evidence, if any."""
    body, separator, last = text.rpartition("\n")
    if separator and (last.startswith(("ran read-only on ", "ran workspace-write on "))
                      or last == "publish: denied"):
        return body + "\n" + detail + "\n" + last
    return text + "\n" + detail


def _table(headers: list[str], rows: list[list[str]]) -> str:
    widths = [max(len(header), *(len(row[index]) for row in rows)) if rows else len(header)
              for index, header in enumerate(headers)]
    def line(row: list[str]) -> str:
        return "  ".join(value.ljust(width) for value, width in zip(row, widths)).rstrip()
    return "\n".join([line(headers), line(["-" * width for width in widths]), *(line(row) for row in rows)])


def restricted_runs_text(ids: list[str]) -> str:
    return f"last 24h: {len(ids)} runs with no shell or no writes; ids: {', '.join(ids) or '-'}"


def activity_text(row: Mapping[str, Any], *, now: datetime | None = None) -> str:
    """Append to the row, preserving the ledger's bare state/rc column."""
    parts = ["stalled"] if row.get("stalled") else []
    if stamp := row.get("last_activity_at"):
        try:
            seconds = max(0, int(((now or datetime.now(timezone.utc)) - instant(stamp)).total_seconds()))
        except (ValueError, OverflowError, TypeError, AttributeError):
            pass
        else:
            for scale, unit in ((86400, "d"), (3600, "h"), (60, "m"), (1, "s")):
                if seconds >= scale or scale == 1:
                    parts.append(f"last activity {seconds // scale}{unit} ago")
                    break
    return " · " + " · ".join(parts) if parts else ""


def attempt_activity(attempts: list[dict]) -> list[str]:
    return [f"Attempt a{row.get('seq')}{label}" for row in attempts if (label := activity_text(row))]


def bump_line(bump: Mapping[str, Any]) -> str:
    """One status line, even for a multiline reason."""
    reason = " ".join((bump.get("reason") or "").splitlines())
    return f"bump {bump['job_id']} until {bump['expires_at']}" + (f" ({reason})" if reason else "")


def status(view: Mapping[str, Any]) -> str:
    """C-9.1, C-11.3: show evidence and attempts in the Codex reset waterfall."""
    # Rebuild only from supplied rows, for the same time, so offline and online
    # callers share latest-evidence selection and display ordering.
    lanes = view.get("lanes", ())
    readings = view.get("readings", [row for lane in lanes for row in evidence_rows(lane.get("readings"))])
    closures = view.get("closures", [row for lane in lanes for row in evidence_rows(lane.get("closures"))])
    readings = [row for row in evidence_rows(readings, "lane_id", "scope", "window", "label", "observed_at")
                if future_reset(row["observed_at"], None)
                and (not row.get("resets_at") or future_reset(row["resets_at"], None))]
    closures = [row for row in evidence_rows(closures, "lane_id", "scope", "reason", "until_at")
                if future_reset(row["until_at"], None)]
    snapshot = build_view(lanes, readings, closures, view.get("attempts", ()), view.get("jobs", ()),
                          now=view.get("now"), reading_ttl_s=view.get("reading_ttl_s", READING_TTL_S),
                          weekly_samples=view.get("weekly_samples"))
    lines = [f"Capacity at {snapshot['now']}",
             "Codex order: weekly reset ascending, then lane id; unmeasured last (display only).",
             "Routing after reserves uses the earliest weekly reset band (nearest 6 hours UTC), "
             "most weekly headroom, earliest exact reset (unknown last), fewest in flight, then lane id."]
    lines.extend(provider_cap_text(row) for row in view.get("provider_caps", ()))
    lines.extend(bump_line(row) for row in view.get("bumps", ()))
    if "restricted_runs_24h" in view:
        lines.append(restricted_runs_text(view["restricted_runs_24h"]))
    if view.get("disk") is not None:
        lines.append(disk_line(view["disk"]))
    if view.get("ramp") is not None:
        lines.append(ramp_line(view["ramp"]))
    if view.get("normal_qos") is not None:
        lines.append(normal_qos_line(view["normal_qos"]))
    if view.get("task_holds"):
        # C-11.10: the operator's holds on tasks; lanes stay open to every other task.
        lines.append("Task holds: " + "; ".join(task_hold_line(hold) for hold in view["task_holds"]))
    rows = []
    for lane in snapshot["lanes"]:
        # C-10.6: an operator looking at a lane with no readings has to be able
        # to see that it was refused rather than merely quiet.
        flags = [name for name, enabled in (
            ("desktop", lane.get("desktop")),
            ("disabled", not lane.get("enabled", True)),
            ("identity-mismatch", lane.get("identity_status") == "mismatch"),
            ("identity-unverified", lane.get("identity_status") == "unverified"),
            # D-ENV1: held, its variable every launch inherits (the variable is a name).
            (f"credential-refused={lane.get('credential_ref')}",
             lane.get("credential_kind") == "env" and refused_reference(lane.get("credential_ref"))),
        ) if enabled]
        if lane["provider"] == "agy" and lane.get("wait_reason"):
            flags.append(lane["wait_reason"])
        if lane.get("probe_state"):
            flags.append(f"probe={_label(lane['probe_state'])}")
        weekly = [row["resets_at"] for row in lane["readings"]
                  if row["window"] == "seven_day" and row["label"] in {"provider", "stale-provider"}
                  and future_reset(row.get("resets_at"), snapshot["now"])]
        rows.append([lane["lane_id"], lane["provider"], lane.get("account_key", "unknown"),
                     _label(lane.get("owner", "unknown")), ", ".join(flags) or "-",
                     str(lane["in_flight"]), min(weekly, default="unknown"),
                     "; ".join(reading_text(row, now=snapshot["now"]) + (
                         " · " + projection_text(lane["weekly_projections"][row["scope"]])
                         if row["window"] == "seven_day" and row["scope"] in lane["weekly_projections"] else "")
                         for row in lane["readings"]) or "unknown",
                     "; ".join(closure_text(row, home=lane_home(lane), readings=lane["readings"], now=snapshot["now"])
                               for row in lane["closures"]) or "none"])
    lines.append(_table(["Lane", "Provider", "Account", "Owner", "Flags", "In-flight",
                         "Weekly reset", "Readings", "Closures"], rows))
    lines.extend(projection_totals(snapshot["lanes"]))
    jobs = {row["job_id"]: row for row in snapshot["jobs"]}
    # C-26.12: turn jobs hold lane slots like any job, so they are shown, but
    # under their own heading: they are conversations' turns, not detached work.
    turn_ids = {job_id for job_id, job in jobs.items() if job.get("kind") == "turn"}
    attempts = [row for row in snapshot["attempts"] if row["state"] in ACTIVE_ATTEMPT_STATES]

    def live_rows(turns: bool) -> list[list[str]]:
        selected = [row for row in attempts if (row.get("job_id") in turn_ids) == turns]
        rows = [[row.get("job_id", "unknown"), row.get("attempt_id", "unknown"), row["lane_id"],
                 row.get("model_requested", "unknown"), _label(row["state"])
                 + activity_text(jobs.get(row.get("job_id"), {}), now=instant(snapshot["now"]))]
                for row in selected]
        represented = {row.get("job_id") for row in selected}
        rows.extend([job_id, "unknown", "unknown", "unknown", "running"]
                    for job_id, job in jobs.items() if job.get("state") == "running"
                    and job_id not in represented and (job_id in turn_ids) == turns)
        return rows

    running_rows = live_rows(False)
    lines.extend(["", "Running jobs", _table(["Job", "Attempt", "Lane", "Model", "State"], running_rows)
                  if running_rows else "none"])
    def next_check(job: Mapping[str, Any]) -> str:
        """C-6.11: a clock already past is due, so the next admission pass looks."""
        at = job.get("next_check_at")
        if not at:
            return "unknown"
        return "next pass" if instant(at) <= instant(snapshot["now"]) else at

    waiting = [[job_id, _label(job.get("wait_reason", "unknown")), next_check(job)]
               for job_id, job in jobs.items() if job.get("state") == "waiting" and job_id not in turn_ids]
    if waiting:
        lines.extend(["", "Waiting jobs", _table(["Job", "Reason", "Next check"], waiting)])
    turn_rows = live_rows(True)
    shown = {row[0] for row in turn_rows}
    turn_rows.extend([job_id, "-", "-", "-", _label(job["state"])
                      + (f" ({_label(job['wait_reason'])})" if job.get("wait_reason") else "")]
                     for job_id, job in jobs.items() if job_id in turn_ids and job_id not in shown
                     and job.get("state") in ("queued", "waiting"))
    if turn_rows:
        lines.extend(["", "Conversation turns", _table(["Job", "Attempt", "Lane", "Model", "State"], turn_rows)])
    return "\n".join(lines)


#: C-6.11: holds tested at the door on every admission pass, before the job's lanes
#: (C-6.13, C-6.17, C-6.18). The job's clock and rechecks are then of its last lane check.
_DOOR_HOLDS = frozenset({"machine-busy", "disk", "ramp"})

#: C-6.11: one line per reason admission can leave a job unplaced.
_HOLD_TEXT = {
    "ramp": "placement ramp: {used} of {limit} starts used in the last {window_s} s; next slot at {next_slot_at}",
    "disk": "disk admission is holding: free {free_gb} GB, reserved {reserved_gb} GB, floor {floor_gb} GB; "
            "resume margin {resume_margin_gb} GB, placement reserve {placement_reserve_gb} GB (C-6.17)",
    "behind-older-job": "held behind {behind}, an older {tier} job that is waiting and could run on the same model (C-6.9)",
    "fleet-full": "the fleet is at max_active_attempts ({max_active_attempts}); nothing later is evaluated until a slot frees",
    "slot-kept": "{live} of {max_active_attempts} attempts are running and the last slot is kept for {kept_for}, an older {tier} job that is waiting (C-6.9)",
    "provider-cap": "{provider}: {live} of {max_active_attempts} running ({key}); waiting for a provider slot",
    "provider-slot-kept": "{provider}: {live} of {max_active_attempts} running ({key}); the last provider slot is kept for {kept_for}, an older {tier} job (C-6.9)",
    "parent-cap": "its parent job already has as many attempts running as max_active_attempts_per_parent allows",
    "lease-held": "a lease this job needs is held by another job: {leases}",
    "lease-held:retiring": "retention is removing a finished job's worktree{where} ({trees}); it waits until "
                           "retention lets go of it (C-8.4){others}",
    "probe-pending": "its lane is being probed before the job may start on it",
    "lane-proving": "every lane that could take it has gone admission.prove_idle_s without a model's answer and "
                    "is being proven by one attempt, its pilot; the job starts once a pilot shows its model "
                    "answering, or goes elsewhere if another lane opens (C-6.14)",
    "attempt-live": "an earlier attempt of this job is still live or quarantined; the next waits for it",
    "approval": "waiting for an operator's approval",
    "uncertain": "a probe was quarantined; an operator must resolve it",
    "workspace": "its workspace could not be prepared; it is retried with backoff (C-6.8)",
    "route": "its route could not be evaluated ({error_type}: {error}); it is rechecked with backoff "
             "and holds no other job back (C-6.12)",
    "conversation-blocked": "its conversation {conversation_id} is blocked ({blocked}); the turn is placed once "
                            "that clears and holds no other job back (C-24.5)",
    "message-settled": "its message was withdrawn after the job was made; the job is cancelled while it has no "
                       "attempt, never run (C-24.7)",
    "route-moved": "its route could not be settled in {tries} reservations in a row (commits changed it, or its "
                   "clock ran out); it keeps its place and the next pass looks again (C-6.3)",
    "machine-busy": "the machine is saturated ({machine}) and the guard holds {class} jobs at the door until it "
                    "is not; admission.machine_guard sets the thresholds (C-6.13)",
    "pin-unadmittable": "its pinned lane {lane_id} can never admit it: {refusals}; it holds no other job back "
                        "and {ends} (C-11.8)",
    "task-held": "the operator holds {task} jobs at admission until {until} ({note}); it starts once the hold "
                 "ends or `{release}`, and holds no other job back (C-11.10)",
}


def task_hold_line(hold: Mapping[str, Any]) -> str:
    """C-11.10: one hold in force, as both status views show it."""
    target = f"sandbox {hold['sandbox']}" if "sandbox" in hold else hold.get("task")
    count = f" ({hold['waiting']} waiting)" if "waiting" in hold else ""
    return f"{target} until {hold.get('until')}{count}: {hold.get('note')}"


def provider_cap_text(row: Mapping[str, Any]) -> str:
    text = f"{row['provider']}: {row['live']} of {row['max_active_attempts']} running ({row['key']})"
    return text + (f"; {row['probes']} exempt probe reservations" if row.get("probes") else "")


def disk_floor_detail(reading: Mapping[str, Any]) -> str:
    parts = [reading.get("floor_source", "policy")]
    if reading.get("floor_why"):
        parts.append(str(reading["floor_why"]))
    for key in ("lower_error", "lower_expired", "lower_refused", "override_error", "override_expired"):
        if key in reading:
            parts.append(f"{key}: {reading[key]}")
    return "; ".join(parts)


def normal_qos_line(reading: Mapping[str, Any]) -> str:
    return f"{reading['in_use']} of {reading['max_running']} normal-priority starts are in use"


def ramp_line(reading: Mapping[str, Any]) -> str:
    """C-6.18: the same one-line placement budget in both status views."""
    return (f"placement ramp: {reading['used']} of {reading['limit']} starts used "
            f"in the last {reading['window_s']} s; next slot at "
            + (reading.get("next_slot_at") or "now"))


def disk_line(reading: Mapping[str, Any]) -> str:
    """C-6.17: one disk line, shared by the capacity and CLI status views."""
    free = reading.get("free_gb")
    free_text = "unknown" if free is None else f"{free:.2f} GB"
    mode = "disabled" if not reading.get("enabled") else "holding" if reading.get("holding") else "open"
    floor = reading["floor_gb"]
    floor_text = floor if isinstance(floor, str) else f"{floor:g}"
    return (f"disk: free {free_text}, reserved {reading['reserved_gb']:.2f} GB, "
            f"floor {floor_text} GB; {mode}"
            + f"; {disk_floor_detail(reading)}"
            + (f" ({reading['error']})" if reading.get("error") else ""))

#: C-11.8: each standing refusal of a pinned lane, in words (`scheduler.STANDING_REFUSALS`).
_PIN_REFUSALS = {
    "unknown": "no lane named {lane} is enrolled",
    "excluded": "the job's own exclusions (-x) name {lane}",
    "retry-limit": "a provider limit excluded {lane} from retries",
    "retry-transient": "two transient failures excluded {lane} from retries",
    "desktop": "{lane} is the Claude desktop app's login, and Claude Code is using it or cannot be told not "
               "to be (C-10.3); only --allow-desktop lets a job run there",
    "config-dir": "{lane} has its own config directory, where the conversation's transcript is not (C-26.2)",
    "owner-v1": "{lane} is owned by Subfleet v1",
    "disabled": "{lane} is disabled",
    "auth-dead": "{lane}'s provider rejected its credential; a new login or re-enrolment is needed",
    "identity-mismatch": "{lane}'s credential proved to hold another account (C-10.6)",
    "credential-refused": "{lane} names {credential_ref}, a variable every launch inherits, so it holds no "
                          "credential of its own (D-ENV1); point it at a daemon variable no launch inherits "
                          "in lanes.json, same lane id, provider and account, and restart the daemon",
    "credential-latched": "{lane}'s last probe found its credential {probe_status}, which only a new login "
                          "or a re-enrolment ends",
    "credential-latched:expired-token": "{lane}'s token expired and the one heal the timers allow a Codex "
                                        "login ran and left it so (C-23.47): only a new login or a "
                                        "re-enrolment ends it",
    "no-lanes": "no lane of the model's provider is enrolled",
}


def admission_reason(reason: str, decision: Mapping[str, Any] | None = None) -> str:
    """C-6.11: match scoped admission codes to a job's evidence when available."""
    if not reason.startswith("closed:"):
        return reason
    _, scope, *end = reason.split(":", 2)
    details = []
    for evaluation in evidence_rows((decision or {}).get("evaluations")):
        for label, rows in _closures_by_label(evaluation.get("closures") or ()).items():
            if label == reason or (not end and label.startswith(reason + ":")):
                details.extend(closure_line(row, readings=evaluation.get("readings") or (),
                                            now=evaluation.get("evaluated_at")) for row in rows)
    if details:
        return "; ".join(dict.fromkeys(details))
    return "lane unavailable" if scope == "account" else f"lane unavailable on {scope}"


def _complete_closure(row: Any) -> bool:
    return (isinstance(row, Mapping) and row.get("reason") in (*PROVIDER_LIMITS, "operator-hold", "auth-dead")
            and all(row.get(key) for key in ("scope", "until_at")))


def _closures_by_label(rows: Iterable[Mapping[str, Any]]) -> dict[str, list[Mapping[str, Any]]]:
    """A scheduler label can match both a hold and a limit on the same lane."""
    groups: dict[str, list[Mapping[str, Any]]] = {}
    for row in rows:
        if not _complete_closure(row):
            continue
        groups.setdefault(f"closed:{row['scope']}:{row['until_at']}", []).append(row)
    return groups


def rejection_reasons(rejection: Mapping[str, Any], evaluation: Mapping[str, Any]) -> list[str]:
    """Expand each rejection once from the evidence in this model's recorded walk."""
    groups = _closures_by_label(row for row in evaluation.get("closures") or ()
                               if isinstance(row, Mapping) and row.get("lane_id")
                               and row["lane_id"] == rejection.get("lane_id"))
    parts = []
    reasons = rejection.get("reasons")
    if not isinstance(reasons, (list, tuple)) or not reasons:
        reasons = [rejection.get("reason")]
    for reason in dict.fromkeys(item for item in reasons if isinstance(item, str)):
        if reason in groups:
            parts.extend(closure_description(row, evaluation.get("readings") or (),
                                             now=evaluation.get("evaluated_at")) for row in groups[reason])
        elif reason.startswith("closed:"):
            scope = reason.split(":", 2)[1]
            model = "" if scope == "account" else f" on {scope}"
            parts.append(f"lane closure{model} (reason unknown)")
        else:
            parts.append(reason)
    return parts or ["unknown"]


def pin_refusals(stuck: Mapping[str, Any]) -> str:
    """C-11.8: why a pinned lane can never admit its job, in words: each standing
    refusal `scheduler.pin_unadmittable` (or `refused_for_good`) named.

    A hold and a limit keep separate rows (C-9.6), so two closures can share a
    scope and an end, and `scheduler.judge_lane` then names that refusal once
    per row. Keep the operator's hold apart from provider reasons sharing its
    clock (D-RAMP-HOLD-LABEL)."""
    lane = stuck.get("lane_id") or "the lane"
    closures = _closures_by_label(stuck.get("closures") or ())
    parts = []
    reasons = list(dict.fromkeys(stuck.get("reasons") or ()))
    # Canonicalize closure order while preserving the other standing refusals.
    closed_reasons = iter(sorted(reason for reason in reasons if reason in closures))
    for original in reasons:
        reason = next(closed_reasons) if original in closures else original
        rows = closures.get(reason)
        if rows:
            rows = sorted(rows, key=lambda row: (str(_label(row.get("reason"))), str(row.get("source_event"))))
            for row in rows:
                # #263 omitted the source on pins. Only an absent key means no note.
                source = {"lane_id": lane, "source_event": hold_source(None), **row}
                parts.append(closure_line(source, home=lane_home(stuck)))
        elif str(reason).startswith("closed:"):
            parts.append(f"{lane}: lane closure (reason unknown)")
        else:
            status = stuck.get("probe_status") or "unusable"
            text = _PIN_REFUSALS.get(f"{reason}:{status}") or _PIN_REFUSALS.get(reason, reason)
            parts.append(text.format(lane=lane, probe_status=status,
                                     credential_ref=stuck.get("credential_ref") or "its credential variable"))
    return "; ".join(parts) or "it refuses the job"


def pin_ends(fail_at: str | None) -> str:
    """C-11.8: what becomes of a job whose pinned lane can never admit it."""
    return (f"it fails with rc 3 at {fail_at} unless the lane can take it by then" if fail_at
            else "it waits until that changes")


def pin_notice(job_id: str, stuck: Mapping[str, Any], fail_at: str | None) -> str:
    """C-11.8: the one notice a job gets when its pinned lane can never admit it.

    Not a C-15.1 notice (the job has not ended): a service notice to the
    session that submitted it, which the session hooks surface (C-15.2)."""
    if stuck.get("all_lanes"):
        remedy = ("make another lane available" if {"retry-limit", "retry-transient"}.intersection(stuck["reasons"])
                  else "restore a usable lane")
        return (f"{job_id}: waiting; every candidate lane refuses its retry: {pin_refusals(stuck)}.\n"
                f"Fix: {remedy} or `subfleet kill {job_id}`. "
                f"Meanwhile {pin_ends(fail_at)}, and it holds no other job back (C-11.8).")
    lane = stuck.get("lane_id") or "its lane"
    return (f"{job_id}: waiting; its pinned lane {lane} can never admit it: {pin_refusals(stuck)}.\n"
            f"Fix: resubmit it unpinned, or pinned to another lane (-a or -H), then `subfleet kill {job_id}`; "
            f"or make {lane} usable again (re-enable or re-enrol it, release its hold, or stop using the desktop "
            f"login in Claude Code, as the reason says). "
            f"Meanwhile {pin_ends(fail_at)}, and it holds no other job back (C-11.8).")


def pin_failure(stuck: Mapping[str, Any], since: str | None) -> str:
    """C-11.8: the summary of the terminal notice of a job failed for its pin (C-15.1)."""
    if stuck.get("all_lanes"):
        remedy = "restore a usable lane and resubmit"
        if "retry-limit" in stuck["reasons"]:
            remedy = "resubmit on another lane or after the provider limit resets"
        elif "retry-transient" in stuck["reasons"]:
            remedy = "resubmit on another lane or after the transient failure clears"
        return ("no lane: every candidate lane refused its retry"
                + (f" from {since} on" if since else "") + f": {pin_refusals(stuck)}; "
                + f"fix: {remedy} (C-11.8)")
    lane = stuck.get("lane_id") or "its lane"
    return (f"no lane: its pinned lane {lane} could never admit it"
            + (f" from {since} on" if since else "") + f": {pin_refusals(stuck)}; "
            "fix: resubmit it unpinned, or pinned to another lane (-a or -H) (C-11.8)")


def _machine(hold: Mapping[str, Any]) -> str:
    """What the machine guard read, for `machine-busy`."""
    parts = [f"load {hold['load_per_cpu']} per CPU, threshold {hold['load_threshold']}"
             if hold.get("load_per_cpu") is not None else "",
             f"memory pressure {hold['memory_pressure']}, threshold {hold['memory_threshold']}"
             if hold.get("memory_pressure") is not None else ""]
    if hold.get("cpu_idle") is not None:
        parts.append(f"CPU idle {hold['cpu_idle']:.1%}, minimum {hold['cpu_idle_min']:.1%}")
    if hold.get("disk_busy") is not None:
        parts.append(f"disk service {hold['disk_busy']:.3f} ms/op, maximum {hold['disk_busy_max']:.3f}")
    for signal, label, direction in (("cpu_idle", "CPU idle", "at least"), ("disk_busy", "disk busy", "at most")):
        if f"{signal}_resume" in hold:
            resume = hold[f"{signal}_resume"]
            target = f"{resume:.1%}" if signal == "cpu_idle" else f"{resume:.3f} ms/op"
            parts.append(f"{label} release needs {direction} {target} "
                         f"for {hold[f'{signal}_release_s']:g} seconds ({hold[f'{signal}_clear_s']:.1f} s clear)")
    return "; ".join(part for part in parts if part) or "busy"


def _blocked(hold: Mapping[str, Any]) -> str:
    """What blocks a turn's conversation, for `conversation-blocked`."""
    parts = [f"blocked_by {hold['blocked_by']}" if hold.get("blocked_by") else "",
             f"held by the legacy import: {hold['legacy_hold']}" if hold.get("legacy_hold") else "",
             f"it could not be checked: {hold.get('error_type')}: {hold.get('error')}" if hold.get("error_type") else ""]
    return "; ".join(part for part in parts if part) or "blocked"


#: C-8.4: what a held job needs in a tree retention is retiring, besides its folder (`dependencies`).
_NEEDS = {"review-root": "review root (-D)", "output": "output path (-o)", "git-storage": "git storage"}


def _retiring(hold: Mapping[str, Any]) -> dict[str, str]:
    """C-8.4: the fields of `lease-held:retiring`. Retention's fence is no job's lease
    but a finished job's worktree being removed, which the held job's folder, or
    another place it needs (`needs`: its review root, `-o` path or git storage), is
    or is in (`retiring`, `folder`); any other key the job waits for is named after it."""
    fences = list(hold.get("retiring") or ())
    trees = ", ".join(str(key).split(":", 1)[1] for key in fences)
    folder = hold.get("folder")
    what = _NEEDS.get(str(hold.get("needs")), "folder")
    others = [key for key in hold.get("leases") or () if key not in fences]
    return {"trees": trees,
            "where": (f", its {what}" if folder and trees == folder else
                      f" that its {what} {folder} is in" if folder else " it works in"),
            "others": "; a lease it needs is also held by another job: " + ", ".join(others) if others else ""}


def launch_qos_lines(qos: Mapping[str, Any]) -> list[str]:
    lines = [qos["reason"]]
    if started := qos.get("started"):
        lines.append(f"a{started['seq']} provider QoS {started['provider_qos']} (start.json)")
    return lines


def why_queue(standing: Mapping[str, Any]) -> list[str]:
    """C-6.11: where a job stands in admission, in lines a person can act on.

    `standing` is the `job` object of the `why` result: the job's state, the
    hold the last admission pass recorded for it, and its recheck history.
    """
    state = standing.get("state")
    reason = f" ({standing['wait_reason']})" if standing.get("wait_reason") else ""
    if standing.get("kind") == "turn":
        # C-26.12: a turn is its conversation's, never detached work.
        conversation = standing.get("conversation_id")
        lines = [f"Conversation turn: {standing.get('job_id')}"
                 + (f" of {conversation}" if conversation else "") + f" is {state}{reason}",
                 "Its outcome goes to the conversation, not to a notice or a deliverable (C-26.12)"]
    else:
        lines = [f"Job: {standing.get('job_id')} is {state}{reason}"]
        if standing.get("disk_gb") is not None:
            lines.append(f"Stated disk peak {standing['disk_gb']} GB")
        if "placement_reserve_gb" in standing and (standing.get("hold") or {}).get("reason") != "disk":
            lines.append(f"Placement would reserve {standing['placement_reserve_gb']} GB of disk")
    if bump := standing.get("bump"):
        lines.append(f"class priority (bumped {bump['bumped_at']} by {bump['caller_session']}, "
                     f"expires {bump['expires_at']})")
    elif standing.get("class") == "priority":
        lines.append("class priority (admission.priority_callers)")
    elif aged_at := standing.get("aged_at"):
        lines.append(f"background job ordered with session work since {aged_at} (admission.background_age_s)")
    elif ages_at := standing.get("ages_at"):
        lines.append(f"background job will be ordered with session work at {ages_at} (admission.background_age_s)")
    if waiting := standing.get("waiting_session"):
        if standing.get("waiting_session_live") is False:
            lines.append(f"session {waiting} is no longer live, so it cannot qualify this job as session work")
        elif standing.get("waiting_session_live") and standing.get("class") == "session":
            lines.append(f"session work: session {waiting} is waiting on this job")
    qos = standing.get("qos") or {}
    if qos.get("requested") == "default" and qos.get("reason"):
        lines.extend(launch_qos_lines(qos))
    hold, recheck = standing.get("hold"), standing.get("recheck")
    if state not in ("queued", "waiting"):
        return lines
    if hold:
        reason = hold.get("reason", "unknown")
        template = _HOLD_TEXT.get(reason)
        if reason == "behind-older-job" and hold.get("key", "").startswith("providers."):
            template = "held behind {behind}, an older {tier} job waiting for the same provider's capacity (C-6.9)"
        if reason == "lease-held" and hold.get("queued") and not hold.get("leases"):
            # C-6.9, C-26.9: FIFO on a lease; nothing holds it, an older job is waiting for it.
            template = "a lease this job needs is kept for an older job that is waiting for it: {queued}"
        if reason == "lease-held" and hold.get("retiring"):
            template = _HOLD_TEXT["lease-held:retiring"]      # C-8.4: retention's fence, named as such
        if reason == "probe-pending" and hold.get("behind"):
            # C-6.9: FIFO on a probe; an older job waits on the same one and carries it first.
            template = ("{lane} must be probed for {model} before the job may start on it, and {behind}, an "
                        "older job waiting on that probe, carries it first (C-6.9)")
        if template:
            fields = {**hold, "leases": ", ".join(hold.get("leases", ())) or "-",
                      **(_retiring(hold) if hold.get("retiring") else {}),
                      "queued": ", ".join(hold.get("queued", ())) or "-",
                      "pids": ", ".join(str(pid) for pid in hold.get("pids", ())) or "?", "blocked": _blocked(hold),
                      "machine": _machine(hold)}
            if reason == "disk" and hold.get("free_gb") is None:
                fields["free_gb"] = "unknown"
            if reason in ("pin-unadmittable", "lanes-unadmittable"):
                fields.update(refusals=pin_refusals(hold), ends=pin_ends(hold.get("fail_at")))
            if reason == "task-held":
                # C-11.10: a command a shell reads as given, the task one argument after `--`.
                fields["release"] = (task_holds.release_command(sandbox=hold["sandbox"]) if "sandbox" in hold else
                                     task_holds.release_command(hold.get("task") or "?"))
                if "sandbox" in hold:
                    fields["task"] = f"sandbox {hold['sandbox']}"
            lines.append("Held: " + template.format_map({**dict.fromkeys(
                ("behind", "tier", "max_active_attempts", "kept_for", "live", "error_type", "error",
                 "conversation_id", "native_session_id", "tries", "class", "lane_id", "lane", "model",
                 "task", "until", "note"), "?"),
                **{k: v for k, v in fields.items() if v is not None}}))
            if reason == "behind-older-job" and hold.get("key", "").startswith("providers."):
                lines.append(provider_cap_text(hold))
            if reason == "disk" and hold.get("error"):
                lines.append("Disk reading failed: " + hold["error"])
            if reason == "disk":
                lines.append("Disk floor: " + disk_floor_detail(hold))
            if reason == "pin-unadmittable":
                lines.append(f"Fix: resubmit it unpinned, or pinned to another lane (-a or -H), then "
                             f"`subfleet kill {standing.get('job_id')}`; or make {hold.get('lane_id') or 'the lane'} "
                             f"usable again" + (f"; unadmittable since {hold['since']}" if hold.get("since") else ""))
            if reason == "lease-held" and hold.get("queued_behind"):
                # C-6.9, C-26.9: FIFO on a lease; a lease an older job waits for is kept for it.
                lines.append("Queued behind: " + ", ".join(hold["queued_behind"])
                             + " (an older job waiting for " + ", ".join(hold.get("queued") or ["the same lease"])
                             + " takes it first)")
        elif reason.startswith("closed:"):
            lines.append(f"Held: no lane admits it ({hold.get('reason_text') or admission_reason(reason)})")
        else:
            lines.append(f"Held: no lane admits it ({reason})")
            if reason == "lanes-unadmittable":
                lines.append(f"Every candidate lane refuses its retry: {pin_refusals(hold)}; "
                             f"{pin_ends(hold.get('fail_at'))}; fix: restore a usable lane")
        if hold.get("for_good"):
            # C-11.8, C-6.9: every lane it could use refuses it for a reason no wait ends.
            reasons = hold.get("for_good_text") or (admission_reason(item) for item in hold["for_good"])
            lines.append("Every lane it could use refuses it for a reason no wait ends ("
                         + ", ".join(dict.fromkeys(reasons)) + "); it holds no other job back (C-11.8)")
    else:
        lines.append("Held: no admission pass has reached this job yet")
    door = bool(hold) and hold.get("reason") in _DOOR_HOLDS
    if recheck:
        lines.append(f"{'Last lane check' if door else 'Rechecks'}: same verdict {recheck['rechecks'] + 1} times "
                     f"since {recheck['since']}, last {recheck['checked_at']}")
    if door:
        lines.append("Next check: every admission pass tests this hold; the job's lanes are checked again once it lifts")
    elif standing.get("next_check_at"):
        lines.append(f"Next check: {standing['next_check_at']}")
    if standing.get("decision_source") == "evaluated-now":
        lines.append("Decision: none recorded; evaluated now for this answer, not by admission")
    elif standing.get("decision_source") == "last-look":
        lines.append("Decision: latest admission look")
    elif standing.get("decided_at"):
        lines.append(f"Decision: recorded {standing['decided_at']}")
    return lines


def decision_summary(decision: Mapping[str, Any]) -> str:
    """The stored reason uses the scheduling clock, which also includes hold bounds."""
    reason = decision.get("reason") or ""
    if not isinstance(reason, str):
        return ""
    summary, separator, _ = reason.rpartition("; earliest reset: ")
    if not separator:
        summary, separator, _ = reason.rpartition("; earliest reset ")  # older records
    if not separator:
        return reason
    evaluations = evidence_rows(decision.get("evaluations"))
    reset, source = earliest_usage_reset(
        (reading for row in evaluations for reading in row.get("readings") or ()),
        now=next((row["evaluated_at"] for row in evaluations if row.get("evaluated_at")), None))
    if reset:
        return f"{summary}{separator}{reset} ({source} clock)"
    if any(isinstance(row, Mapping) and row.get("reason") == "operator-hold"
           for evaluation in evaluations for row in evaluation.get("closures") or ()):
        return summary
    return summary + separator + "unknown"


def why(decision: Any) -> str:
    """C-11.5–6: render the recorded model walk without another evaluation."""
    value = _row(decision)
    if "decision_json" in value:
        value = json.loads(value["decision_json"])
    lines = [f"Policy: {value.get('policy_hash', 'unknown')}",
             "Walk: " + (" -> ".join(value.get("chain", ())) or "none")]
    for evaluation in evidence_rows(value.get("evaluations"), "model"):
        at = evaluation.get("evaluated_at")
        model = evaluation["model"]
        reason = evaluation.get("reason") or ("candidates found" if evaluation.get("candidates") else "no candidate lanes")
        if not isinstance(reason, str):
            continue
        lines.append(reason if reason.startswith(f"{model}:") else f"{model}: {reason}")
        details = evaluation.get("candidate_details", {})
        for candidate in evaluation.get("candidates", ()):
            identity = candidate if isinstance(candidate, str) else candidate["lane_id"]
            info = details.get(identity, {}) if isinstance(details, Mapping) else {}
            state = info.get("status") or ("measured" if info.get("measured") else "eligible but unmeasured")
            line = f"  candidate {identity}: {state}"
            if info.get("in_flight") is not None:
                line += f"; in-flight={info['in_flight']}"
            if future_reset(info.get("seven_day_reset"), at):
                line += f"; weekly reset={info['seven_day_reset']}"
            lines.append(line)
        for rejection in evidence_rows(evaluation.get("rejections", evaluation.get("rejected")), "lane_id"):
            reasons = rejection_reasons(rejection, evaluation)
            lines.append(f"  rejected {rejection['lane_id']}: {', '.join(reasons)}")
        readings = evidence_rows(evaluation.get("readings"), "lane_id", "window")
        for reading in readings:
            lines.append(f"  reading {reading['lane_id']}: {reading_text(reading, now=at)}")
        for reading in evidence_rows(evaluation.get("capacity_readings"), "lane_id", "window"):
            if reading not in readings:
                lines.append(f"  capacity reading {reading['lane_id']}: {reading_text(reading, now=at)}")
        for closure in evidence_rows(evaluation.get("closures")):
            if not _complete_closure(closure) or not closure.get("lane_id"):
                continue
            detail = closure_text(closure, readings=readings, now=at)
            lines.append(f"  closure {closure['lane_id']}: {detail}")
    if value.get("chosen_lane"):
        lines.append(f"Chosen: {value['chosen_model']} on {value['chosen_lane']}")
    else:
        lines.append("Chosen: no lane")
    if value.get("reason"):
        lines.append(f"Reason: {decision_summary(value)}")
    return "\n".join(lines)


render_status = status
render_why = why


# --- Claude limit-reset cards and promotional credits (C-9.10) ----------------

#: What a status other than `ok` tells an operator to do, when there is something.
_CARD_FIX = {
    "login-dead": "sign in again: CLAUDE_CONFIG_DIR={home} claude auth login",
    "no-login": "sign in to read it: CLAUDE_CONFIG_DIR={home} claude auth login",
}


def _money(value: Any) -> str:
    return f"${value:,.2f}" if isinstance(value, (int, float)) and not isinstance(value, bool) else "$?"


def _holds_something(account: Mapping[str, Any], warned: set[str]) -> bool:
    """An unused card, money on a credit, a claimable credit, a forfeit, or a warning."""
    return bool(account.get("unused_cards")
                or any((credit.get("remaining_dollars") or 0) > 0 for credit in account.get("credits") or [])
                or account.get("claimable") or account.get("recently_lost")
                or account.get("login") in warned)


def card_lines(view: Mapping[str, Any] | None, *, compact: bool = False) -> list[str]:
    """C-9.10: one line per login: its cards, credits and plan, or why they are unknown.

    Cards and credits are shown from the last read that saw them, with that
    read's time when the latest one failed or listed no cards; nothing here is
    ever redeemed. A refusal about the caller (`cards_readable` false) reads
    "not readable outside Claude Code", never "no reset card" or "ineligible",
    even beside a kept listing that held no card ("cards as listed <t>: none");
    a card whose end passed after its last listing reads "use unknown", never
    "ended unused"; and a card lost with its plan after reads that listed none
    reads as lost only if it was not used since (D-CARDS-UA1).
    Compact `status` shows logins with something at risk and keeps failed reads
    on the lines for logins with unreadable or unknown-use cards. The tally
    gives that evidence precedence over historical grant labels.
    """
    view = view or {}
    accounts = [row for row in view.get("accounts") or () if isinstance(row, Mapping)]
    if view.get("disabled"):
        return ["claude reset cards: not read (claude_cards.enabled is false in the policy)"]
    if not view.get("read_at"):
        return ["claude reset cards: not read yet (subfleet cards --refresh)"]
    lines = [f"claude reset cards and credits (read {view['read_at']}; never redeemed by subfleet)"]
    if not accounts:
        lines.append("  no Claude Code logins to read under the logins folder (claude_cards.logins_dir)")
    others: list[str] = []
    if compact:
        warned = {str(row.get("login")) for row in view.get("warnings") or ()}
        detailed = []
        tally: dict[str, int] = {}
        for row in accounts:
            status = str(row.get("status") or "unknown")
            grants = (row.get("cards") or {}).get("grants") or []
            unreadable = row.get("cards_readable") is False
            use_unknown = any(grant.get("use_unknown") for grant in grants)
            failed_with_evidence = status != "ok" and (unreadable or use_unknown)
            if _holds_something(row, warned) or failed_with_evidence or (unreadable and use_unknown):
                detailed.append(row)
                continue
            key = (status if status != "ok"
                   else "cards not readable" if unreadable
                   else "card ended (use unknown)" if use_unknown
                   else "card used" if any(grant.get("resets_left", 0) == 0 for grant in grants)
                   else "card ended unused" if grants else "nothing held")
            tally[key] = tally.get(key, 0) + 1
        accounts = detailed
        if tally:
            others.append("  others: " + ", ".join(f"{count} {key}" for key, count in sorted(tally.items()))
                          + " (subfleet cards)")
    for account in accounts:
        lanes = account.get("lanes") or []
        by_name = " by name" if account.get("lanes_by") == "label" else ""
        head = f"  {account.get('login')}" + (f" [{', '.join(lanes)}{by_name}]" if lanes else "")
        status = account.get("status") or "unknown"
        plan = account.get("plan") or {}
        parts: list[str] = []
        if status == "lapsed":
            parts.append(f"lapsed ({plan.get('organization_type')}, subscription {plan.get('subscription_status')})")
        elif status != "ok":
            fix = _CARD_FIX.get(status, "").format(home=account.get("home") or "?")
            parts.append(f"{status}: {account.get('detail') or ''}".rstrip(": ") + (f"; {fix}" if fix else ""))
            if account.get("read_at"):
                parts.append(f"as last read {account['read_at']}")
        cards = account.get("cards") or {}
        grants = cards.get("grants") or []
        if status != "lapsed" and account.get("read_at"):
            unused = [grant for grant in grants if grant.get("resets_left", 0) > 0 and not grant.get("ended")]
            ended = [grant for grant in grants if grant.get("resets_left", 0) > 0 and grant.get("ended")]
            for grant in ended:
                if grant.get("use_unknown"):
                    # Its end passed after the read that last listed it: nothing saw whether it was used.
                    parts.append(f"reset card ({grant['id']}) ended {grant.get('ends_at')}, use unknown "
                                 f"(not read since {account.get('cards_listed_at') or 'an unknown time'})")
                else:
                    parts.append(f"reset card ended unused ({grant['id']}, ended {grant.get('ends_at')})")
            for grant in unused:
                note = ("usable now" if grant.get("usable_now")
                        else "paused" if grant.get("paused") else "not usable now")
                parts.append(f"{grant['resets_left']} unused reset card ({grant['id']}), expires "
                             f"{grant.get('ends_at') or 'unknown'}, {note}"
                             + (", account at its limit" if cards.get("at_limit") else ""))
            unlisted = account.get("cards_unlisted") or {}
            # A kept listing beside a refusal about the caller is that listing's word, not today's.
            unreadable = bool(unlisted) and account.get("cards_readable") is False
            # "No reset card" only when none is listed: a card that ended unused is one.
            if grants:
                if not unused and not ended:
                    parts.append("reset card used")
            elif cards and not cards.get("eligible") and account.get("cards_readable") is False:
                # A refusal about the caller says nothing about the account's cards.
                parts.append(f"reset cards not readable outside Claude Code (server: {cards.get('ineligible_reason')})")
            elif cards and not cards.get("eligible"):
                parts.append(f"no reset card (ineligible: {cards.get('ineligible_reason') or 'unknown'})")
            elif cards and not unreadable:
                parts.append("no reset card")
            if unreadable:
                parts.append(f"cards as listed {unlisted.get('listed_at') or 'before'}{'' if grants else ': none'}; "
                             f"not readable outside Claude Code since {unlisted.get('since') or unlisted.get('at')} "
                             f"(server: {unlisted.get('ineligible_reason')})")
            elif unlisted:
                why = ("no cards block" if unlisted.get("missing")
                       else f"ineligible: {unlisted.get('ineligible_reason') or 'unknown'}")
                parts.append(f"cards as listed {unlisted.get('listed_at') or 'before'}; "
                             f"the read at {unlisted.get('at')} listed none ({why})")
            for credit in account.get("credits") or []:
                parts.append(f"{credit.get('label')} {_money(credit.get('remaining_dollars'))} of "
                             f"{_money(credit.get('limit_dollars'))} left, expires {credit.get('expires_at') or 'unknown'}")
            if account.get("claimable"):
                parts.append("cloud-session credit claimable, not claimed")
        if account.get("plan_ends_at"):
            parts.append(f"plan ends {account['plan_ends_at']} (declared)")
        for item in account.get("recently_lost") or []:
            if item.get("grant") and item.get("use_unknown"):
                # Seen after reads that listed none: nothing saw whether it was used since its last listing.
                parts.append(f"reset card lost with the plan if not used since its last listing ({item['grant']}, "
                             f"listed unused {item.get('listed_at') or 'before'}, seen {item.get('at')})")
            elif item.get("grant"):
                why = "with the plan" if item.get("reason") == "lapse" else "unused at its end"
                parts.append(f"reset card lost {why} ({item['grant']}, seen {item.get('at')})")
            else:
                why = "plan lapsed" if item.get("reason") == "lapse" else "unspent at its end"
                parts.append(f"{item.get('label')}: {why} with {_money(item.get('remaining_dollars'))} left at "
                             f"the last read (seen {item.get('at')})")
        lines.append(head + ": " + ("; ".join(parts) or status))
    lines.extend(others)
    for warning in view.get("warnings") or ():
        items = _warned_items(warning)
        lines.append(f"  ! {warning.get('kind')}: {warning.get('login')} " + (f"{items} " if items else "")
                     + (f"at {warning['at']}" if warning.get("at") else ""))
    return lines


def _warned_items(warning: Mapping[str, Any]) -> str:
    """The card or credit a warning names: `grant` or `credit`, or a loss's `grants` and `credits`."""
    credits = warning.get("credits") or ()
    names = [warning.get("grant"), warning.get("credit"), *(warning.get("grants") or ()),
             *(row.get("key") if isinstance(row, Mapping) else row for row in credits)]
    return ", ".join(str(name) for name in names if name)
