"""Validated routing policy and compatibility helpers (C-11.1, C-6.4)."""

from __future__ import annotations

import hashlib
import json
import logging
import math
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import asdict, is_dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .launch_env import IGNORED, ROSTER, STORE, refused_phrase, refused_reference, valid_name
from .contracts import (
    CLAUDE_CARDS_DEFAULTS, DEFAULT_CAPS, HEADROOM_FLOOR, PROVIDERS, READING_TTL_S, RETENTION_MAX_BYTES, RETENTION_MAX_JOBS, SCRUB_MAX_CHARS,
    TURN_RETENTION_KEEP_DAYS, TURN_RETENTION_MAX_BYTES, TURN_RETENTION_MAX_JOBS,
    RETENTION_REMOTE_LESS_HISTORY_BYTES, NOTICE_RETENTION_KEEP_DAYS,
    Closure, Decision, Exit, Lane, Reading,
)

DEFAULT_POLICY_PATH = Path(__file__).with_name("default_policy.json")
CODEX_CA_BUNDLE = "/etc/ssl/cert.pem"


def codex_ca_bundle(policy: Mapping[str, Any]) -> str | None:
    """C-10.8: an omitted setting uses the system PEM bundle; null opts out."""
    return policy.get("providers", {}).get("codex", {}).get("ca_bundle", CODEX_CA_BUNDLE)

# C-8.5: host credential use is opt-in both in policy and on each job.
PUSH_DEFAULTS = {"enabled": False, "allowed_remotes": [], "protected": [],
                 "max_bundle_mb": 256, "max_commits": 100}


def push_settings(policy: Mapping[str, Any]) -> dict[str, Any]:
    return {**PUSH_DEFAULTS, **policy.get("push", {})}


def resolve_sandbox(policy: Mapping[str, Any], source: str, *, task: str | None,
                    in_place: bool = False, git: bool = False,
                    isolated: bool = False, gate: bool = False) -> str:
    """C-11.1: worktree-write is conditional policy authority, never a downgrade."""
    if source != "policy":
        return source
    if isolated or gate:
        return "read-only"
    permissions = policy.get("permissions") or {}
    chosen = permissions.get(task or "") or permissions.get("*") or "read-only"
    if chosen == "worktree-write":
        return "workspace-write" if git and not in_place else "read-only"
    return chosen if chosen in ("workspace-write", "read-only") else "read-only"


def full_access_permitted(policy: Mapping[str, Any], task: str | None) -> bool:
    """C-11.1, C-12.12: task eligibility for a separate full-access request.

    `*` includes taskless jobs. An omitted or empty list authorizes no task.
    """
    tasks = (policy.get("full_access") or {}).get("tasks") or ()
    return "*" in tasks or (task is not None and task in tasks)


def job_needs_shell(policy: Mapping[str, Any], job: Mapping[str, Any]) -> bool:
    """C-11.1–2: an explicit job choice overrides the task's requirements."""
    value = job.get("needs_shell")
    return bool(value) if value is not None else "shell" in policy.get("requires", {}).get(job.get("task"), ())


def flatten_chain(chain: Sequence[str | list[str]], tier_index: int = 0) -> list[str]:
    """C-11.2: candidates from this tier upward, in first-preference order.

    Slice tiers before flattening: a model repeated below the job's tier must
    not suppress its occurrence in an eligible tier. Each model is tried once.
    """
    return list(dict.fromkeys(name for entry in chain[tier_index:]
                             for name in (entry if isinstance(entry, list) else [entry])))


def fresh_models(policy: Mapping[str, Any], provider: str | None = None) -> list[str]:
    """C-11.11: policy order for new work. Native resumes can still resolve every entry."""
    return [name for name, entry in policy["models"].items()
            if not entry.get("resume_only") and (provider is None or entry["provider"] == provider)]


def default_model(policy: Mapping[str, Any], provider: str) -> str | None:
    """The short name models.list recommends for this provider, also used in pin repairs."""
    models = policy["models"]
    retired = policy.get("retired") or {}
    offered = [name for name in fresh_models(policy, provider)
               if name not in retired and models[name]["id"] not in retired]
    if not offered:
        return None
    tiers = policy.get("tiers") or []
    if provider == "claude" and "opus" in offered:
        return "opus"
    if provider == "codex" and "hard" in tiers:
        hard = tiers.index("hard")
        for chain in (policy.get("chains") or {}).values():
            for name in flatten_chain(chain[hard:hard + 1]):
                if name in offered:
                    return name
    return next((name for name in offered if not models[name].get("scope")), offered[0])


#: C-6.23: each caller family's first reviewer, from the other family, at every
#: tier (Max, d2937 item 3: "a Claude caller gets Sol first"). Older operator
#: policies need no new key; `load_policy` checks these as it checks the key.
REVIEW_FAMILY_DEFAULTS = {"claude": "sol62", "codex": "opus"}
OTHER_FAMILY = {"claude": "codex", "codex": "claude"}


def _usable_review_default(models: Mapping[str, Any], family: str, name: Any) -> str | None:
    """Why `name` cannot be `family`'s default reviewer, or None when it can."""
    if not isinstance(name, str) or name not in models:
        return f"unknown model {name!r}; expected a models key"
    if models[name].get("resume_only"):
        return f"model {name!r} is resume-only"
    if models[name].get("provider") != OTHER_FAMILY[family]:
        return "reviewer must be from the other model family"
    return None


def review_family_defaults(policy: Mapping[str, Any]) -> dict[str, str | None]:
    """C-6.23: each caller family's default reviewer, None when the policy has none.

    An explicit `review_family_defaults` entry was checked at load; a code
    default the policy cannot serve (no such model, or a same-family one) is
    dropped, as `load_policy` warns, so routing never pins an unknown model.
    """
    explicit = policy.get("review_family_defaults", {})
    explicit = explicit if isinstance(explicit, Mapping) else {}
    chosen: dict[str, str | None] = {}
    for family, code_default in REVIEW_FAMILY_DEFAULTS.items():
        name = explicit.get(family, code_default)
        chosen[family] = None if _usable_review_default(policy["models"], family, name) else name
    return chosen


def review_family_warnings(policy: Mapping[str, Any]) -> list[str]:
    """C-6.23: the families for which this policy can name no other-family reviewer.

    A family whose default is unusable still has its review chain's other-family
    models; only a tier with neither leaves that family's reviews waiting.
    """
    warnings: list[str] = []
    defaults = review_family_defaults(policy)
    explicit = policy.get("review_family_defaults", {})
    chain = policy.get("chains", {}).get("review")
    for family, name in defaults.items():
        if name is not None:
            continue
        other = OTHER_FAMILY[family]
        code_default = REVIEW_FAMILY_DEFAULTS[family]
        why = (f"review_family_defaults.{family}: code default {code_default!r} is unusable "
               f"({_usable_review_default(policy['models'], family, code_default)})")
        if isinstance(explicit, Mapping) and family in explicit:
            why = f"review_family_defaults.{family}: {explicit[family]!r} is unusable"
        if not isinstance(chain, list):
            warnings.append(f"{why}; {family}-caller reviews have no {other} reviewer and wait")
            continue
        tiers = list(policy.get("tiers", ()))
        bare = [tiers[index] if index < len(tiers) else str(index) for index in range(len(chain))
                if not any(policy["models"][model]["provider"] == other
                           for model in flatten_chain(chain, index))]
        if bare:
            warnings.append(f"{why}, and chains.review has no {other} model from tier "
                            f"{bare[0]!r} upward; {family}-caller reviews at {', '.join(map(repr, bare))} "
                            f"have no {other} reviewer and wait")
    return warnings


def routing_chain(policy: Mapping[str, Any], task: str, tier_index: int = 0, *,
                  caller_family: str | None = None, allow_same_family: bool = False) -> list[str]:
    """C-6.23: an independent review walks only models of the other family.

    The family's default reviewer comes first at every tier, then the review
    chain's other models of that family in chain order from the job's tier
    upward. With no default and no such model the chain is empty and the
    review waits for a reviewer the policy names. Ordinary tasks and
    unattributed reviews keep exactly their old chain. Explicit permission
    appends today's chain after the independent choices.
    """
    chain = flatten_chain(policy["chains"][task], tier_index)
    if task == "review":
        chain = [name for name in chain if policy["models"][name]["provider"] in OTHER_FAMILY]
    if task != "review" or caller_family not in REVIEW_FAMILY_DEFAULTS:
        return chain
    default = review_family_defaults(policy)[caller_family]
    independent = [*([default] if default else ()),
                   *(name for name in chain if policy["models"][name]["provider"] != caller_family)]
    return list(dict.fromkeys([*independent, *(chain if allow_same_family else ())]))


#: `sessions.handoff_caps` (C-23.36): a character cap per brief section, carried
#: forward from v1 `handoff.py`'s module constants so a ported brief is the same
#: size it always was. `recent_records` is a count of main-chain entries, not
#: characters; it bounds the scan, and the character caps bound the result.
HANDOFF_CAPS: dict[str, int] = {
    "recent_records": 40,
    "recent": 48_000,
    "tool_result": 5_000,
    "tool_results_total": 16_000,
    "tool_input": 4_000,
    "tool_inputs_total": 12_000,
    "original_task": 24_000,
    "progress": 32_000,
    "repository": 16_000,
}
#: The caps of the sections a brief carries (the tool caps bound what `recent`
#: selects), and room for its header: fixed text, three paths and a session id.
#: The assembled brief is scrubbed whole once more (C-23.14), so together they
#: must fit the scrubber's bound, or its final pass would exceed it (C-23.36).
HANDOFF_BRIEF_SECTIONS = ("original_task", "recent", "progress", "repository")
HANDOFF_HEADER_CHARS = 16 * 1024
HANDOFF_BRIEF_MAX_CHARS = SCRUB_MAX_CHARS - HANDOFF_HEADER_CHARS

#: `sessions.*` (C-6.4): the sessions kit's caps, all of them policy data rather
#: than constants, because a restart storm or a slow host is a tuning problem.
#: `auto_revive_desktop_owned` is plan decision 7 and defaults to OFF: a lease in
#: subfleet's store binds only launches subfleet makes, so it cannot make a
#: headless revive exclusive against a desktop restart that lands between the
#: census and the launch (the 2026-09-04 twin). Handoff is the default recovery.
SESSION_DEFAULTS: dict[str, Any] = {
    "nudge_max_age_h": 8,            # C-23.33's age cap on the interruption
    "nudge_cooldown_min": 1.5,       # C-23.33's per-session cooldown (v1: 90 s)
    "nudge_delay_s": 8,              # the inbox binds a moment after SessionStart
    "nudge_sample_s": 3,             # C-23.34's liveness sample before delivery
    "nudge_max_sessions": 8,         # C-15.9: bound each automatic notice pass
    "notice_wake_enabled": True,
    "notice_wake_quiet_s": 300,      # C-15.9: give the prompt hooks first chance
    "sweep_quiet_s": 120,            # C-23.34: a hand-started sweep waits longer
    "muster_max_age_h": 2,           # the roll-call window
    "muster_quiet_s": 120,
    "revive_min_age_s": 120,         # below this the app may still restart it
    "revive_max_batch": 8,
    "auto_revive_desktop_owned": False,
    "mirror_interval_s": 60,         # C-23.28, plan decision 8
    "mirror_hot_interval_s": 2,      # C-23.28: spread before the app's next load
    "mirror_stall_min": 10,
    "mirror_hang_min": 30,           # C-23.28's in-flight tolerance
    "mirror_ultracode_default": False,
}

#: `conversations.*` (C-24 to C-30): the desktop workspace's timings.
#: The turn clocks, in seconds, are read by `TurnRunner` (`subfleet/conversations/runner.py`).
#: A stop escalates as C-24.7, review IR-3 and design D-13 (revision 3) order
#: it: the provider's own interrupt at once, then SIGINT through the guardian's
#: relay, then closing stdin, then C-5.6 containment, each that many seconds
#: after the stop was requested. `after_result_s` is how long a process may outlive its terminal
#: event before the same escalation stops it (D-15: the 120 s background ceiling
#: every Claude turn launches with, plus 15 s). `approval_wait_s` is D-7's optional
#: bound on an unanswered tool approval; null means no limit. The two turn caps
#: (C-26.9) are `null` by default, meaning no cap: a person's turn waits only for
#: a lane that can take it, never for a count Subfleet imposes (Max, 2026-09-27,
#: after a turn waited 12 minutes
#: behind two other conversations' turns while one turn per lane was the rule).
CONVERSATION_DEFAULTS: dict[str, float | None] = {
    "approval_wait_s": None,         # C-26.9: no approval timeout unless policy sets one
    "catalog_interval_s": 60,        # C-30.1, design D-23: a catalog run this often; 0: on request only
    "compact_after_s": 300,          # C-25.4: a settled turn keeps its deltas this long
    "compact_per_tick": 20,          # C-25.4: attempts compacted per conversation tick
    "max_active_turns": None,        # C-26.9: turns running at once, apart from detached jobs; null: no cap
    "turn_slots_per_lane": None,     # C-26.9: turns on one lane at once, apart from detached jobs; null: no cap
    "stop_sigint_after_s": 10,       # C-24.7: a stop not honoured by then gets SIGINT
    "stop_close_after_s": 20,        # C-24.7: then stdin is closed
    "stop_contain_after_s": 30,      # C-24.7: then the attempt is contained
    "after_result_s": 135,           # C-26.5: background output allowed after `result`
}

#: C-26.9: the `conversations` keys that cap turns, each a positive whole number or null (no cap).
TURN_CAPS = frozenset({"max_active_turns", "turn_slots_per_lane"})


def turn_cap(conversations: Mapping[str, Any] | None, key: str) -> int | None:
    """C-26.9: one turn cap from policy `conversations`, or None when there is none.

    A section without the key has the default, which is no cap, so a missing
    key and a null mean the same thing to every reader.
    """
    if key not in TURN_CAPS:
        raise KeyError(key)
    value = (conversations or {}).get(key, CONVERSATION_DEFAULTS[key])
    return None if value is None else int(value)


#: `conversations.default_effort` (C-26.8): the effort a turn runs at when its
#: message names none, per provider. It applies only where the catalog a turn last
#: reported for the model offers it; a provider set to null keeps its own default,
#: and `default_effort: null` turns the default off for every provider.
CONVERSATION_DEFAULT_EFFORT: dict[str, str | None] = {"claude": "ultracode", "codex": None}

#: C-6.4: the `caps` keys that count attempts running at once, which admission
#: reads (`scheduler.pool_capped`), and the two that count what a caller may
#: submit (C-6.5). Each is a positive whole number or null, which is no cap and
#: the default (Max, 2026-09-27 and 2026-09-28: "remove *all* caps").
CONCURRENCY_CAPS = frozenset({"max_active_attempts", "max_in_flight_per_lane",
                              "max_in_flight_unmeasured", "max_active_attempts_per_parent"})
SUBMIT_CAPS = frozenset({"max_writable_per_session", "max_child_jobs"})
COUNT_CAPS = CONCURRENCY_CAPS | SUBMIT_CAPS


def cap(caps: Mapping[str, Any] | None, key: str) -> int | None:
    """C-6.4: one count cap from policy `caps`, or None when there is none.

    A missing key has the default, which is no cap, so a missing key and a null
    mean the same thing to every reader.
    """
    if key not in COUNT_CAPS:
        raise KeyError(key)
    value = (caps or {}).get(key, DEFAULT_CAPS[key])
    return None if value is None else int(value)


def provider_cap(policy: Mapping[str, Any], provider: str) -> int | None:
    """C-6.4: optional count shared by detached attempts and turns; absent is off.

    Do not inject this default into loaded policies: C-11.1 preserves their
    bytes and hashes, and existing policies need no new section.
    """
    if provider == "agy":
        return (policy.get("providers") or {}).get(provider, {}).get("max_active_attempts") or 1
    return (policy.get("providers") or {}).get(provider, {}).get("max_active_attempts")


def provider_caps_on(policy: Mapping[str, Any]) -> bool:
    """C-6.4a: whether any provider names a `max_active_attempts` cap.

    Not whether the policy has a `providers` section: every loaded policy has
    one, because C-10.8's `providers.codex.ca_bundle` is filled in at load.
    """
    return (any(provider_cap(policy, provider) is not None for provider in (policy.get("providers") or {}))
            or any(model.get("provider") == "agy" for model in policy.get("models", {}).values()))


def lane_slot_cap(caps: Mapping[str, Any] | None, measured: bool) -> int | None:
    """C-6.4: how many detached attempts one lane may hold, or None for no cap.

    A lane with a fresh `provider` reading is capped by `max_in_flight_per_lane`;
    one without by `max_in_flight_unmeasured`, else by `max_in_flight_per_lane`,
    whichever are set. There is no fixed 1 underneath: until 2026-09-27 an
    unmeasured lane was held to one attempt whatever the policy said.
    """
    per_lane = cap(caps, "max_in_flight_per_lane")
    if measured:
        return per_lane
    limits = [value for value in (per_lane, cap(caps, "max_in_flight_unmeasured")) if value is not None]
    return min(limits) if limits else None


#: `admission.*` (C-6.9, C-6.13, C-6.17, C-6.18, C-10.3, C-11.3): how admission orders and places
#: work once no count caps it (2026-09-27).
#: `lane_spread` is the width of a load band: candidates are ranked by
#: `in_flight // lane_spread` first, so lanes fill evenly in steps of that many
#: attempts instead of one lane taking every job; null ranks by C-11.3 alone.
#: `weekly_reserve` and `five_hour_reserve` are fractions remaining below which
#: a candidate sorts later, never admission floors or reasons to wait.
#: `desktop_recent_s` is how recently a Claude Code session on the desktop login
#: must have been active for that login to count as in use (C-10.3).
#: `stall_notice_s` is the quiet interval for the read-only stall notice
#: (C-6.27). Null disables the notice. Admission never acts on it.
#: `priority_callers` names Claude Code caller session ids whose detached work,
#: including descendants, goes first in FIFO order (C-6.16); null is no override.
#: `bump_callers` names sessions allowed to bump or clear one job (C-6.25).
#: Null allows nobody. The id comes from the caller's environment, so this
#: policy guard provides no security boundary.
#: `normal_qos` only lifts the provider clamp for selected requests at launch (C-5.1).
#: `machine_guard` holds detached jobs of a class at the door while the machine is
#: saturated (C-6.13). It never holds `attended` turns or priority callers,
#: and it is off (null) by default: Max, 2026-09-28, "remove *all* caps" and
#: "nothing should be queued".
#: `MACHINE_GUARD_PROPOSAL` is the setting proposed for when he turns it on.
#: `pin_grace_s` is how long a queued job pinned to a lane that can never admit
#: it waits for that to change before it fails with rc 3 (C-11.8); null never
#: fails it, and the notice still goes. `pin_hold_far_s` is how far out a
#: closure must end to count as a hold rather than a wait (C-11.8): seven days
#: is the longest usage window Subfleet reads (`seven_day`).
#: `background_age_s` is how long a background job waits before it joins
#: session work in its tier for ordering alone (C-6.26). Null leaves it last.
#: `prove_idle_s` is how long a lane may go without showing a model's answer
#: before it is proven again by one detached attempt, its pilot, while every
#: other detached attempt waits for that answer (C-6.14); null never holds a
#: lane. Fifteen probe intervals: a lane in use proves itself with every
#: attempt it starts and never waits, and a lane idle that long costs one
#: serialized start, where an unproven lane took 37 jobs in 40 s on
#: 2026-09-30 and failed every one. `prove_wait_s` is how long a pilot that has
#: not answered keeps its lane to itself; after it the lane takes one more
#: attempt, the next pilot (C-6.14); null waits for the pilot however long. Five
#: minutes: the incident's refusals took 78 to 181 s to arrive under its load.
#: `probe_deadline_s` bounds an admission probe's model turn from its reservation
#: (C-11.4). Default 180 s: on 2026-10-26, 86 of 174 gpt-6.1-sol probes and
#: 28 of 134 claude-opus-5-5 probes ran to the old 60 s deadline; Sol successes
#: were clipped there (p90 60 s; 23 of 87 took at least 50 s). Timers and
#: enrollment use their own timeouts and do not read this key. It is a whole
#: number of seconds from 1 to 900, never a float: `deadline_at` is compared as
#: a string with `utcnow()`'s whole seconds, and 0.5 s (`...00.500000Z`) sorted
#: before `...00Z`, so its probe stopped at its reservation (review of #269).
#: `probe_reading_age_s` lets an unpinned Codex job skip a usage probe on
#: older provider evidence (C-11.4). Null keeps the usual measured-lane
#: rule based on `caps.reading_ttl_s`. Only the probe can use the longer age.
MACHINE_GUARD_PROPOSAL: dict[str, dict[str, Any]] = {
    "background": {"cpu_idle_min": .15, "memory_pressure": "warn"},
    "session": {"cpu_idle_min": .05, "memory_pressure": "critical"},
}
#: C-6.17: disk admission is opt-in. GB is decimal (1e9 bytes). A detached
#: placement needs room for its reserve above the floor; a low refusal latches
#: until effective free reaches floor + margin. Budgets expire at attempt end
#: or TTL. An omitted path measures the state root's volume.
DISK_DEFAULTS: dict[str, Any] = {
    "enabled": False,
    "floor_gb": 40,
    "resume_margin_gb": 5,
    "placement_reserve_gb": 1.5,
    "read_only_reserve_gb": 0.1,
    "max_stated_gb": 0,          # stated peaks are refused until a policy sets a cap
    "reserve_ttl_s": 600,
    "path": None,
    "lower_path": None,
    "raise_path": None,
    "min_floor_gb": 20,
    "max_lower_h": 16,
}
#: C-6.18: count committed detached starts in a sliding window, including
#: retries and priority placements. The hub opts in through its live policy.
#: The loader requires `per_minute * window_s` to be a multiple of 60, so each
#: window allows a whole number of starts.
RAMP_DEFAULTS: dict[str, Any] = {
    "enabled": False,
    "per_minute": 12,
    "window_s": 60,
}
ADMISSION_DEFAULTS: dict[str, Any] = {
    "lane_spread": 2,
    "weekly_reserve": 0.02,
    "five_hour_reserve": 0.10,
    "desktop_recent_s": 1800,
    "stall_notice_s": 1800,
    "machine_guard": None,
    "disk": DISK_DEFAULTS,
    "ramp": RAMP_DEFAULTS,
    "priority_callers": None,
    "bump_callers": None,
    "normal_qos": None,
    "pin_grace_s": 1800,
    "pin_hold_far_s": 7 * 86400,
    "background_age_s": None,
    "prove_idle_s": 900,
    "prove_wait_s": 300,
    "probe_deadline_s": 180,
    "probe_reading_age_s": None,
}


#: C-6.17: bounds on disk sizes in policy, so whole-byte arithmetic stays exact.
DISK_MAX_GB = 1_000_000          # a petabyte
DISK_MIN_RESERVE_GB = 0.001      # a megabyte


def valid_disk_gb(value: Any, maximum: float = DISK_MAX_GB) -> bool:
    """Stated peaks can be smaller than the minimum for policy defaults."""
    return type(value) in (int, float) and 0 < value <= maximum


def disk_settings(policy: Mapping[str, Any]) -> dict[str, Any]:
    """C-6.17: omitted disk settings leave admission off, including raw policies."""
    return {**DISK_DEFAULTS, **((policy.get("admission") or {}).get("disk") or {})}


def ramp_settings(policy: Mapping[str, Any]) -> dict[str, Any]:
    """C-6.18: omitted ramp settings leave admission off, including raw policies."""
    return {**RAMP_DEFAULTS, **((policy.get("admission") or {}).get("ramp") or {})}


#: C-6.13: the job classes a machine guard may hold, and the memory pressure
#: levels it may name, as `kern.memorystatus_vm_pressure_level` reports them.
GUARDED_CLASSES = ("session", "background")
MEMORY_PRESSURE_LEVELS = {"normal": 1, "warn": 2, "critical": 4}


def admission_settings(policy: Mapping[str, Any]) -> dict[str, Any]:
    """The policy's `admission` section with its defaults, as the loader leaves it."""
    return {**ADMISSION_DEFAULTS, **(policy.get("admission") or {}),
            "disk": disk_settings(policy), "ramp": ramp_settings(policy)}


#: `retention.*` (C-8.4, C-26.12): detached jobs and conversation turn jobs are
#: pruned against separate budgets, so a busy conversation never evicts the
#: evidence of detached work, and the reverse. `notice_keep_days` is how long an
#: unread notice addressed to a session keeps its job (0: for ever).
RETENTION_DEFAULTS: dict[str, float] = {
    "jobs": RETENTION_MAX_JOBS,
    "bytes": RETENTION_MAX_BYTES,
    "turn_jobs": TURN_RETENTION_MAX_JOBS,
    "turn_bytes": TURN_RETENTION_MAX_BYTES,
    "turn_keep_days": TURN_RETENTION_KEEP_DAYS,
    "notice_keep_days": NOTICE_RETENTION_KEEP_DAYS,
    "remote_less_history_bytes": RETENTION_REMOTE_LESS_HISTORY_BYTES,
}




def policy_hash(path: str | Path) -> str:
    """C-11.1: hash the policy file's exact bytes."""
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


class PolicyError(ValueError):
    """Invalid routing data or model input, reported as exit 2 (C-11.1)."""

    code = Exit.INVALID_INPUT

    def __init__(self, path: str | Path, key: str, message: str):
        self.path, self.key = str(path), key
        super().__init__(f"{self.path}: {key}: {message}")


def _name(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _fraction(value: Any, maximum: float = 1) -> bool:
    return (isinstance(value, (int, float)) and not isinstance(value, bool)
            and 0 <= value <= maximum and math.isfinite(value))


#: D-ENV1: how a lane whose variable every launch inherits is put right. The
#: variable must be one no launch inherits; being off the allowlist is not
#: enough, since a test session's names are off it (review r5, C-1.3).
LANE_REFERENCE_FIX = ("store the lane's OAuth token under a daemon variable no launch inherits, point "
                      "the lane at it in lanes.json (same lane id, provider and account) and restart the daemon")
#: D-ENV2 (review r5, P3-1): how an ignored row beside a healthy stored lane is put right.
IGNORED_ROW_FIX = "make the row match the stored lane, or remove it; the store keeps the lane either way"


def held_lane_message(lane_id: Any, name: str, ignored: Iterable[str] = ()) -> str:
    """D-ENV1 (review r4, P2-1): why a stored lane is held, and the fix. Names only.

    `ignored` are the refused variables its own lanes.json rows name, which
    startup ignores (review r5, P3-1); they are said in the same warning.
    """
    rows = list(dict.fromkeys(ignored))
    also = ("" if not rows else f"; its lanes.json row names {name} too, so the row is ignored" if rows == [name]
            else f"; its lanes.json row names {', '.join(rows)}, which cannot hold one either, so the row is ignored")
    return (f"lane {lane_id} in the store names {name}, {refused_phrase(name)}, so it cannot hold one lane's "
            f"credential; the lane is held and nothing launches on it{also}; fix: {LANE_REFERENCE_FIX}")


def ignored_row_message(lane_id: Any, names: Iterable[str]) -> str:
    """D-ENV2 (review r5, P3-1): a refused lanes.json row for a lane the store
    holds, and not held, is ignored: seeding never stores it. Names only."""
    rows = list(dict.fromkeys(names))
    return (f"lanes.json gives lane {lane_id} {', '.join(rows)}, {refused_phrase(rows[0])}, which cannot hold "
            f"one lane's credential; the store already holds lane {lane_id} with its own credential, so the "
            f"row is ignored; fix: {IGNORED_ROW_FIX}")


def startup_notes(found: Iterable[tuple[Any, str, str]]) -> list[str]:
    """D-ENV2: one warning per lane `check_lane_credentials` returned, in order.

    A held stored lane and its ignored rows are one lane, so one warning
    (review r5, P3-1).
    """
    lanes: dict[Any, dict[str, list[str]]] = {}
    for lane_id, name, source in found:
        lanes.setdefault(lane_id, {}).setdefault(source, []).append(name)
    notes = []
    for lane_id, sources in lanes.items():
        if sources.get(STORE):
            notes.append(held_lane_message(lane_id, sources[STORE][0], sources.get(IGNORED, ())))
        else:
            notes.append(ignored_row_message(lane_id, sources[IGNORED]))
    return notes


def check_lane_credentials(policy: Mapping[str, Any], path: str | Path,
                           lanes: Iterable[tuple[Any, str, str]]) -> list[tuple[Any, str, str]]:
    """D-ENV1: refuse a policy or lanes.json row the lanes make invalid, and say
    which stored lanes are held and which rows are ignored. `daemon start` and
    daemon startup both call it, before lanes.json is seeded, with
    `credentials.startup_lanes`: each env-kind lane's (id, variable, source), the
    source `lanes.json`, `the store` or an ignored lanes.json row.

    `env.pass` is for noncredential names. An env-kind lane's credential variable
    is the daemon's alone and reaches only its own lane, resolved into its
    credential, so a policy naming one is refused, naming the entry, the
    variable and each lane. A variable some launch inherits without policy (the
    default allowlist, a harness hook or a test session's name), or that
    selection reads to find a test session, is no lane's credential: a
    lanes.json row naming one for a new lane is refused before anything is
    stored. A stored lane naming one is held, never fatal (review r4, P2-1): the
    store has no other way out without a running daemon. So is a row naming one
    for a lane the store already holds ignored, never fatal (review r5, P3-1):
    seeding never stores it. Both are returned as (id, variable, source), for
    `startup_notes` to say.
    """
    lanes = list(lanes)
    credentials: dict[str, list[str]] = {}
    for lane_id, name, source in lanes:
        if not refused_reference(name):
            credentials.setdefault(name, []).append(f"{lane_id} ({source})")
    for index, name in enumerate((policy.get("env") or {}).get("pass", ())):
        if name in credentials:
            owners = list(dict.fromkeys(credentials[name]))
            raise PolicyError(path, f"env.pass[{index}]",
                              f"{name} is the credential variable of lane{'s' * (len(owners) > 1)} "
                              f"{', '.join(owners)}, which reaches only its own lane; remove it (the daemon "
                              "holds each lane's credential without it)")
    refused = [(lane_id, name) for lane_id, name, source in lanes
               if source == ROSTER and refused_reference(name)]
    if refused:
        raise PolicyError(Path(path).parent / ROSTER, "credential_ref", "; ".join(
            f"lane {lane_id} names {name}, {refused_phrase(name)}, which cannot hold one lane's credential"
            for lane_id, name in dict.fromkeys(refused)) + f"; {LANE_REFERENCE_FIX}")
    return list(dict.fromkeys((lane_id, name, source) for lane_id, name, source in lanes
                              if source in (STORE, IGNORED) and refused_reference(name)))


def load_policy(path: str | Path) -> dict[str, Any]:
    """C-11.1: validate routing data and retain the hash of the bytes evaluated.

    Extra policy keys are preserved for independent policy consumers. Each
    known field is validated before routing can use it; every error includes
    the file and dotted/indexed key that needs correcting.
    """
    path = Path(path)

    def fail(key: str, message: str) -> None:
        raise PolicyError(path, key, message)

    try:
        raw = path.read_bytes()
        value = json.loads(raw)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as error:
        raise PolicyError(path, "$", f"cannot read policy JSON: {error}") from error
    if not isinstance(value, dict):
        fail("$", "must be an object")
    required = ("tiers", "chains", "fallback", "permissions", "models", "retired",
                "desktop_login", "caps", "reset_credits")
    for key in required:
        if key not in value:
            fail(key, "required key is missing")

    if "env" in value:
        environment = value["env"]
        if not isinstance(environment, dict):
            fail("env", "must be an object")
        if "pass" in environment:
            names = environment["pass"]
            if not isinstance(names, list):
                fail("env.pass", "must be a list of exact variable names")
            for index, name in enumerate(names):
                if not valid_name(name):
                    fail(f"env.pass[{index}]", "must be an exact ASCII variable name; no globs")

    tiers = value["tiers"]
    if not isinstance(tiers, list) or not tiers:
        fail("tiers", "must be a nonempty list of distinct tier names")
    for index, tier in enumerate(tiers):
        if not _name(tier):
            fail(f"tiers[{index}]", "must be a nonempty tier name")
        if tier in tiers[:index]:
            fail(f"tiers[{index}]", f"duplicate tier {tier!r}")

    models = value["models"]
    if not isinstance(models, dict) or not models:
        fail("models", "must be a nonempty map of short names to model definitions")
    for name, model in models.items():
        key = f"models.{name}"
        if not _name(name):
            fail(key, "model short name must be nonempty")
        if not isinstance(model, dict):
            fail(key, "must be a model definition object")
        if model.get("provider") not in PROVIDERS:
            fail(f"{key}.provider", f"must be one of {', '.join(PROVIDERS)}")
        if not _name(model.get("id")):
            fail(f"{key}.id", "must be a nonempty model id")
        if "resume_only" in model and type(model["resume_only"]) is not bool:
            fail(f"{key}.resume_only", "must be a boolean")
        for optional in ("effort", "scope"):
            if optional in model and not _name(model[optional]):
                fail(f"{key}.{optional}", "must be a nonempty string when provided")
        if "priority" in model and (type(model["priority"]) is not int or model["priority"] < 0):
            fail(f"{key}.priority", "must be a nonnegative integer when provided")

    if "review_family_defaults" in value:
        defaults = value["review_family_defaults"]
        if not isinstance(defaults, dict):
            fail("review_family_defaults", "must map caller families to other-family model short names")
        for family, name in defaults.items():
            key = f"review_family_defaults.{family}"
            if family not in REVIEW_FAMILY_DEFAULTS:
                fail(key, "must name a caller family: claude or codex")
            problem = _usable_review_default(models, family, name)
            if problem:
                fail(key, problem)

    chains = value["chains"]
    if not isinstance(chains, dict) or not chains:
        fail("chains", "must map task names to one model per tier")
    for task, chain in chains.items():
        key = f"chains.{task}"
        if not _name(task):
            fail(key, "task name must be nonempty")
        if not isinstance(chain, list) or len(chain) != len(tiers):
            fail(key, "must be a list with one short model name per tier")
        for index, entry in enumerate(chain):
            entry_key = f"{key}[{index}]"
            if isinstance(entry, list) and not entry:
                fail(entry_key, f"unknown model {entry!r}; expected a models key")
            names = entry if isinstance(entry, list) else [entry]
            for offset, model in enumerate(names):
                model_key = f"{entry_key}[{offset}]" if isinstance(entry, list) else entry_key
                if not _name(model) or model not in models:
                    fail(model_key, f"unknown model {model!r}; expected a models key")
                if models[model]["provider"] == "agy":
                    fail(model_key, "agy requires an explicit lane, provider or model pin outside task chains")
                if models[model].get("resume_only"):
                    fail(model_key, f"model {model!r} is resume-only")
                if model in names[:offset]:
                    fail(model_key, f"duplicate model {model!r}")
    if value["fallback"] != "upward-only":
        fail("fallback", 'must be "upward-only"')
    if value["desktop_login"] != "never":
        fail("desktop_login", 'must be "never"')

    permissions = value["permissions"]
    if not isinstance(permissions, dict):
        fail("permissions", "must map task names (or *) to sandboxes")
    for task, sandbox in permissions.items():
        if task != "*" and task not in chains:
            fail(f"permissions.{task}", "unknown task; expected a chains key or *")
        if sandbox not in ("read-only", "workspace-write", "worktree-write"):
            fail(f"permissions.{task}", "must be read-only, workspace-write or worktree-write")
    for task in chains:
        if task not in permissions and "*" not in permissions:
            fail(f"permissions.{task}", "missing sandbox; provide this task or *")

    requires = value.get("requires", {})
    if not isinstance(requires, dict):
        fail("requires", "must map task names to lists of requirements")
    for task, requirements in requires.items():
        key = f"requires.{task}"
        if task not in chains:
            fail(key, "unknown task; expected a chains key")
        if not isinstance(requirements, list):
            fail(key, "must be a list of requirements")
        for index, requirement in enumerate(requirements):
            if requirement != "shell":
                fail(f"{key}[{index}]", f"unknown requirement {requirement!r}; expected shell")
            if requirement in requirements[:index]:
                fail(f"{key}[{index}]", f"duplicate requirement {requirement!r}")

    retired = value["retired"]
    if not isinstance(retired, dict):
        fail("retired", "must map retired aliases to model short names")
    for alias, target in retired.items():
        if not _name(alias):
            fail(f"retired.{alias}", "alias must be a nonempty string")
        if alias in models:
            fail(f"retired.{alias}", "alias must not shadow a current model short name")
        if not _name(target) or target not in models:
            fail(f"retired.{alias}", f"unknown model {target!r}; expected a models key")
        if models[target].get("resume_only"):
            fail(f"retired.{alias}", f"model {target!r} is resume-only")

    if not isinstance(value["caps"], dict):
        fail("caps", "must be a map of positive admission bounds")
    caps = {**DEFAULT_CAPS, "reading_ttl_s": READING_TTL_S,
            "max_tokens_observed": None, **value["caps"]}
    for name, item in caps.items():
        if item is None and (name == "max_tokens_observed" or name in COUNT_CAPS):
            continue            # C-6.4: null is no cap
        if not isinstance(item, int) or isinstance(item, bool) or item < 1:
            fail(f"caps.{name}", "must be a positive integer, or null for no cap" if name in COUNT_CAPS
                 else "must be a positive integer")
    value["caps"] = caps

    providers = value.get("providers", {})
    if not isinstance(providers, dict):
        fail("providers", "must be an object")
    for provider, settings in providers.items():
        key = f"providers.{provider}"
        if provider not in PROVIDERS:
            fail(key, f"must be one of {', '.join(PROVIDERS)}")
        if not isinstance(settings, dict):
            fail(key, "must be an object")
        item = settings.get("max_active_attempts")
        pins = {"binary", "version", "sha256"}
        if pins.intersection(settings):
            if provider != "agy" or not pins.issubset(settings):
                fail(key, "binary, version and sha256 must be specified together for agy only")
            if (not all(isinstance(settings[k], str) for k in pins)
                    or not Path(settings["binary"]).is_absolute()
                    or not re.fullmatch(r"\d+\.\d+\.\d+", settings["version"])
                    or not re.fullmatch(r"[0-9a-fA-F]{64}", settings["sha256"])):
                fail(key, "expected absolute binary path, numeric version and SHA-256")
        if provider == "agy" and "max_active_attempts" in settings and (type(item) is not int or not 1 <= item <= 4):
            fail(f"{key}.max_active_attempts", "agy supports one to four active attempts")
        if item is not None and (type(item) is not int or item < 1):
            fail(f"{key}.max_active_attempts", "must be a positive integer, or null for no cap")

    # `admission` (C-6.9, C-6.13, C-10.3, C-11.3): the load band, the desktop
    # login's recency window, and the machine guard.
    admission = value.get("admission", {})
    if not isinstance(admission, dict):
        fail("admission", "must be an object")
    for key in admission:
        if key not in ADMISSION_DEFAULTS:
            fail(f"admission.{key}", f"is not an admission setting ({', '.join(sorted(ADMISSION_DEFAULTS))})")
    settings = {**ADMISSION_DEFAULTS, **admission}
    disk = settings["disk"]
    if not isinstance(disk, dict):
        fail("admission.disk", "must be an object")
    for key in disk:
        if key not in DISK_DEFAULTS:
            fail(f"admission.disk.{key}", "is not a disk admission setting")
    disk = {**DISK_DEFAULTS, **disk}
    if not isinstance(disk["enabled"], bool):
        fail("admission.disk.enabled", "must be a boolean")
    reserves = ("placement_reserve_gb", "read_only_reserve_gb", "max_stated_gb")
    for key in ("floor_gb", "resume_margin_gb", *reserves, "reserve_ttl_s", "min_floor_gb", "max_lower_h"):
        item = disk[key]
        off = key == "max_stated_gb" and type(item) in (int, float) and item == 0
        positive = not off and (key in reserves or key in ("reserve_ttl_s", "max_lower_h"))
        # Check integer sizes before isfinite's implicit float conversion,
        # which can overflow even though Python integers are finite.
        if isinstance(item, int) and key.endswith("_gb") and item > DISK_MAX_GB:
            fail(f"admission.disk.{key}", f"must be at most {DISK_MAX_GB:g} GB")
        if (not isinstance(item, (int, float)) or isinstance(item, bool)
                or item < 0 or (positive and item == 0) or not math.isfinite(item)):
            fail(f"admission.disk.{key}", "must be a " + ("positive" if positive else "nonnegative")
                 + " finite number")
        # Sizes are compared in whole bytes (C-6.17): a reserve under a megabyte
        # rounds to almost nothing and disables pacing, and a size past a petabyte
        # overflows nothing useful (review of #161, P3s).
        if key.endswith("_gb") and item > DISK_MAX_GB:
            fail(f"admission.disk.{key}", f"must be at most {DISK_MAX_GB:g} GB")
        if key in reserves and not off and item < DISK_MIN_RESERVE_GB:
            fail(f"admission.disk.{key}", f"must be at least {DISK_MIN_RESERVE_GB:g} GB (1 MB), or pacing is off in effect")
    if disk["path"] is not None and not _name(disk["path"]):
        fail("admission.disk.path", "must be a nonempty path string, or null for the state root's volume")
    for key in ("lower_path", "raise_path"):
        if disk[key] is not None and (not _name(disk[key]) or not Path(disk[key]).is_absolute()):
            fail(f"admission.disk.{key}", "must be a nonempty absolute path string, or null")
    settings["disk"] = disk
    ramp = settings["ramp"]
    if not isinstance(ramp, dict):
        fail("admission.ramp", "must be an object")
    for key in ramp:
        if key not in RAMP_DEFAULTS:
            fail(f"admission.ramp.{key}", "is not a placement ramp setting")
    ramp = {**RAMP_DEFAULTS, **ramp}
    if not isinstance(ramp["enabled"], bool):
        fail("admission.ramp.enabled", "must be a boolean")
    for key in ("per_minute", "window_s"):
        item = ramp[key]
        # Positive Python integers are finite, including values too large for
        # isfinite's implicit float conversion; floats and booleans are refused.
        if not isinstance(item, int) or isinstance(item, bool) or item < 1:
            fail(f"admission.ramp.{key}", "must be a positive finite integer")
    if ramp["per_minute"] * ramp["window_s"] % 60:
        # A placement commits while starts < per_minute * window_s / 60, so a
        # fractional allowance admits its ceiling: 1 per minute over a 1-second
        # window would place a job every second, 60 a minute. Refused whether
        # or not the ramp is enabled, so enabling it later cannot do that.
        fail("admission.ramp.window_s",
             f"per_minute * window_s must be a multiple of 60, so that each window allows a whole "
             f"number of starts (per_minute {ramp['per_minute']}, window_s {ramp['window_s']})")
    settings["ramp"] = ramp
    spread = settings["lane_spread"]
    if spread is not None and (not isinstance(spread, int) or isinstance(spread, bool) or spread < 1):
        fail("admission.lane_spread", "must be a positive whole number of attempts, or null for no bands")
    stall = settings["stall_notice_s"]
    if stall is not None and (type(stall) is not int or stall < 1):
        fail("admission.stall_notice_s", "must be a positive whole number of seconds, or null to disable notices")
    for key in ("weekly_reserve", "five_hour_reserve"):
        if not _fraction(settings[key]):
            fail(f"admission.{key}", "must be a finite fraction between 0 and 1")
    recent = settings["desktop_recent_s"]
    if not isinstance(recent, (int, float)) or isinstance(recent, bool) or not math.isfinite(recent) or recent < 0:
        fail("admission.desktop_recent_s", "must be a nonnegative finite number of seconds")

    def caller_ids(callers: Any, key: str, alternative: str) -> list[str]:
        if not isinstance(callers, list) or any(not isinstance(item, str) or not item.strip() for item in callers):
            fail(key, f"must be a list of nonempty caller session ids, or {alternative}")
        return [item.strip().lower() for item in callers]

    for key in ("priority_callers", "bump_callers"):
        if settings[key] is not None:
            settings[key] = caller_ids(settings[key], f"admission.{key}", "null")
    normal = settings["normal_qos"]
    if normal is not None:
        if not isinstance(normal, dict):
            fail("admission.normal_qos", "must be an object or null")
        for key in normal:
            if key not in ("callers", "max_running"):
                fail(f"admission.normal_qos.{key}", "is not a normal QoS setting")
        if normal.get("callers") != "*":
            normal["callers"] = caller_ids(normal.get("callers"), "admission.normal_qos.callers", '"*"')
        limit = normal.get("max_running")
        if type(limit) is not int or limit < 1:
            fail("admission.normal_qos.max_running", "must be a positive whole number")
    guard = settings["machine_guard"]
    if guard is not None:
        if not isinstance(guard, dict):
            fail("admission.machine_guard", "must be an object of per-class thresholds, or null")
        for klass, limits in guard.items():
            where = f"admission.machine_guard.{klass}"
            if klass not in GUARDED_CLASSES:
                fail(where, f"is not a class the guard may hold ({', '.join(GUARDED_CLASSES)}); "
                            "attended turns and priority jobs are never held")
            if limits is None:
                continue
            if not isinstance(limits, dict) or not limits:
                fail(where, "must be an object with cpu_idle_min, disk_busy_max, load_per_cpu, or memory_pressure")
            for key, item in limits.items():
                if key in ("load_per_cpu", "disk_busy_max"):
                    try:
                        valid = isinstance(item, (int, float)) and not isinstance(item, bool) and item > 0 and math.isfinite(item)
                    except OverflowError:
                        valid = False
                    if not valid:
                        fail(f"{where}.{key}", "must be a positive finite number" + (" of ms/op" if key == "disk_busy_max" else ""))
                elif key == "memory_pressure":
                    if item not in ("warn", "critical"):
                        fail(f"{where}.memory_pressure", "must be \"warn\" or \"critical\"")
                elif key == "cpu_idle_min":
                    if not _fraction(item):
                        fail(f"{where}.{key}", "must be a finite fraction between 0 and 1")
                else:
                    fail(f"{where}.{key}", "is not a guard threshold "
                         "(cpu_idle_min, disk_busy_max, load_per_cpu, memory_pressure)")
    grace = settings["pin_grace_s"]
    if grace is not None and (not isinstance(grace, (int, float)) or isinstance(grace, bool)
                              or not math.isfinite(grace) or grace < 0):
        fail("admission.pin_grace_s", "must be a nonnegative finite number of seconds, or null never to fail "
                                      "a job whose pinned lane can never admit it (C-11.8)")
    far = settings["pin_hold_far_s"]
    if not isinstance(far, (int, float)) or isinstance(far, bool) or not math.isfinite(far) or far <= 0:
        fail("admission.pin_hold_far_s", "must be a positive finite number of seconds")
    age = settings["background_age_s"]
    if age is not None and (not isinstance(age, (int, float)) or isinstance(age, bool)
                            or age <= 0 or isinstance(age, float) and not math.isfinite(age)):
        fail("admission.background_age_s", "must be a positive finite number of seconds, "
                                            "or null to leave background jobs last (C-6.26)")
    prove = settings["prove_idle_s"]
    if prove is not None and (not isinstance(prove, (int, float)) or isinstance(prove, bool)
                              or not math.isfinite(prove) or prove <= 0):
        fail("admission.prove_idle_s", "must be a positive finite number of seconds, or null never to hold "
                                       "a lane for its pilot (C-6.14)")
    wait = settings["prove_wait_s"]
    if wait is not None and (not isinstance(wait, (int, float)) or isinstance(wait, bool)
                             or not math.isfinite(wait) or wait <= 0):
        fail("admission.prove_wait_s", "must be a positive finite number of seconds, or null to wait for a "
                                       "pilot's answer however long (C-6.14)")
    deadline = settings["probe_deadline_s"]
    if not isinstance(deadline, int) or isinstance(deadline, bool) or not 1 <= deadline <= 900:
        fail("admission.probe_deadline_s", "must be a whole number of seconds from 1 to 900")
    probe_age = settings["probe_reading_age_s"]
    if probe_age is not None and (type(probe_age) is not int or not caps["reading_ttl_s"] <= probe_age <= 3600):
        fail("admission.probe_reading_age_s", "must be null or a whole number of seconds from "
             f"caps.reading_ttl_s ({caps['reading_ttl_s']}) to 3600")
    value["admission"] = settings

    floor = value.get("headroom_floor", HEADROOM_FLOOR)
    if not _fraction(floor):
        fail("headroom_floor", "must be a finite fraction between 0 and 1")
    value["headroom_floor"] = floor
    reset = value["reset_credits"]
    if not isinstance(reset, dict):
        fail("reset_credits", "must be an object")
    for key in ("enabled", "min_interval_min"):
        if key not in reset:
            fail(f"reset_credits.{key}", "required key is missing")
    if not isinstance(reset["enabled"], bool):
        fail("reset_credits.enabled", "must be a boolean")
    # C-23.16: no fleet headroom sum triggers a spend any more. A policy written
    # before that still names the floor; it is checked and otherwise ignored.
    if "headroom_floor_pct" in reset and not _fraction(reset["headroom_floor_pct"], 100):
        fail("reset_credits.headroom_floor_pct", "must be a finite percentage between 0 and 100")
    interval = reset["min_interval_min"]
    if (not isinstance(interval, (int, float)) or isinstance(interval, bool)
            or not math.isfinite(interval) or interval <= 0):
        fail("reset_credits.min_interval_min", "must be a positive number of minutes")
    if not _fraction(reset.setdefault("expiry_window_h", 6), 24):
        fail("reset_credits.expiry_window_h", "must be a finite number between 0 and 24")

    for section, defaults in (("timers", {"probe_interval_s": 60, "keepalive_interval_s": 18300}),
                              ("alerts", {"realert_hours": 6, "expiring_capacity_daily": True})):
        supplied = value.get(section, {})
        if not isinstance(supplied, dict):
            fail(section, "must be an object")
        settings = {**defaults, **supplied}
        for key, default in defaults.items():
            item = settings[key]
            if isinstance(default, bool):
                if not isinstance(item, bool):
                    fail(f"{section}.{key}", "must be a boolean")
            elif (not isinstance(item, (int, float)) or isinstance(item, bool)
                  or not math.isfinite(item) or item <= 0):
                fail(f"{section}.{key}", "must be a positive finite number")
        value[section] = settings
    listing_interval = value["timers"].setdefault("reset_credit_listing_interval_s", 600)
    if (not isinstance(listing_interval, (int, float)) or isinstance(listing_interval, bool)
            or not 0 <= listing_interval < math.inf):
        fail("timers.reset_credit_listing_interval_s", "must be a non-negative finite number")

    # C-9.10: on as shipped; a policy without the section reads with the defaults.
    supplied = value.get("claude_cards", {})
    if not isinstance(supplied, dict):
        fail("claude_cards", "must be an object")
    cards = {**CLAUDE_CARDS_DEFAULTS, **supplied}
    for key in ("enabled", "heal"):
        if not isinstance(cards[key], bool):
            fail(f"claude_cards.{key}", "must be a boolean")
    for key, least in (("interval_min", 30), ("heal_interval_min", 20), ("warn_days", 0)):
        item = cards[key]
        if (not isinstance(item, (int, float)) or isinstance(item, bool)
                or not math.isfinite(item) or item <= 0 or item < least):
            fail(f"claude_cards.{key}", f"must be a positive finite number, at least {least}" if least
                 else "must be a positive finite number")
    if not isinstance(cards["logins_dir"], str) or not cards["logins_dir"].strip():
        fail("claude_cards.logins_dir", "must be a nonempty path, absolute or relative to the state root")
    value["claude_cards"] = cards

    # `sessions` is validated on its own because zero is meaningful in it: every
    # cap, window and interval there switches OFF at zero — a mirror interval of
    # 0 stops the timer without removing the verb, a cooldown of 0 removes the
    # restart-storm guard, a quiet window of 0 removes the wait. The two mirror
    # health windows are the exception: a zero there would call the mirror
    # stalled the instant a pass ended, which is not "off", it is broken.
    supplied = value.get("sessions", {})
    if not isinstance(supplied, dict):
        fail("sessions", "must be an object")
    settings = {**SESSION_DEFAULTS, **{k: v for k, v in supplied.items()
                                       if k != "handoff_caps"}}
    for key, default in SESSION_DEFAULTS.items():
        item = settings[key]
        if key == "mirror_ultracode_default":
            if not isinstance(item, bool) and item != "off":
                fail(f"sessions.{key}", 'must be true, false, or "off"')
        elif isinstance(default, bool):
            if not isinstance(item, bool):
                fail(f"sessions.{key}", "must be a boolean")
        elif (not isinstance(item, (int, float)) or isinstance(item, bool)
              or not math.isfinite(item) or item < 0):
            fail(f"sessions.{key}", "must be a nonnegative finite number")
        elif key in ("mirror_stall_min", "mirror_hang_min") and item <= 0:
            fail(f"sessions.{key}", "must be a positive finite number of minutes")
        elif key == "nudge_max_sessions" and not isinstance(item, int):
            fail(f"sessions.{key}", "must be a nonnegative whole number of sessions")
    value["sessions"] = settings

    # `sessions.handoff_caps` is the one nested section: every handoff section is
    # bounded by an explicit character cap (C-23.36), and a cap of zero or a
    # non-number would silently produce an unbounded or empty brief.
    supplied_caps = supplied.get("handoff_caps", {})
    if not isinstance(supplied_caps, dict):
        fail("sessions.handoff_caps", "must be an object of per-section character caps")
    caps = {**HANDOFF_CAPS, **supplied_caps}
    for key, item in caps.items():
        if (not isinstance(item, int) or isinstance(item, bool) or item <= 0):
            fail(f"sessions.handoff_caps.{key}", "must be a positive whole number of characters")
    brief = sum(caps[key] for key in HANDOFF_BRIEF_SECTIONS)
    if brief > HANDOFF_BRIEF_MAX_CHARS:
        fail("sessions.handoff_caps",
             f"{' + '.join(HANDOFF_BRIEF_SECTIONS)} is {brief:,} characters; the assembled brief is "
             f"scrubbed whole, so they may total at most {HANDOFF_BRIEF_MAX_CHARS:,}")
    value["sessions"]["handoff_caps"] = caps

    # C-10.8: validate the setting's shape here, availability at launch. An
    # unavailable bundle must leave native trust usable, rather than refuse work.
    providers = value.get("providers", {})
    if not isinstance(providers, dict):
        fail("providers", "must be an object")
    codex = providers.get("codex", {})
    if not isinstance(codex, dict):
        fail("providers.codex", "must be an object")
    bundle = codex.get("ca_bundle", CODEX_CA_BUNDLE)
    if bundle is not None and (not isinstance(bundle, str) or not bundle.strip()
                               or "\0" in bundle or not Path(bundle).is_absolute()):
        fail("providers.codex.ca_bundle", "must be an absolute PEM bundle path or null")
    value["providers"] = {**providers, "codex": {**codex, "ca_bundle": bundle}}

    # `full_access` (C-12.12): task eligibility to request danger-full-access.
    # Omitted or empty means no eligible tasks.
    full_access = value.get("full_access", {})
    if not isinstance(full_access, dict):
        fail("full_access", "must be an object")
    for key in full_access:
        if key != "tasks":
            fail(f"full_access.{key}", "is not a full access setting (tasks)")
    full_access_tasks = full_access.get("tasks", [])
    if not isinstance(full_access_tasks, list):
        fail("full_access.tasks", "must be a list of task names or *")
    for index, task in enumerate(full_access_tasks):
        key = f"full_access.tasks[{index}]"
        if not isinstance(task, str) or (task != "*" and task not in chains):
            fail(key, "unknown task; expected a chains key or *")
        if task in full_access_tasks[:index]:
            fail(key, f"duplicate task {task!r}")

    # `network` (d260): whether a writable Codex job's shell reaches the network.
    network = value.get("network", {})
    if not isinstance(network, dict):
        fail("network", "must be an object")
    for key, item in network.items():
        if key != "codex_workspace_write":
            fail(f"network.{key}", "is not a network setting (codex_workspace_write)")
        if not isinstance(item, bool):
            fail(f"network.{key}", "must be true or false")

    # `conversations` and `retention`: whole counts where the value counts
    # things, and zero only where it means "at once", "never on a timer", "keep
    # nothing extra" or "keep for ever" (C-25.4's compaction delay, C-30.1's
    # catalog timer, C-26.12's days kept after a turn ends, C-8.4's days an
    # unread notice keeps its job). Turn caps and the approval wait may also be
    # null: no cap or timeout (C-26.9).
    # C-26.8: `conversations.default_effort` names an effort, or null, per provider.
    default_effort = (value.get("conversations") or {}).get("default_effort") if isinstance(
        value.get("conversations"), dict) else None
    if default_effort is not None:
        if not isinstance(default_effort, dict):
            fail("conversations.default_effort", "must be an object of provider to effort or null")
        for key, item in default_effort.items():
            if key not in CONVERSATION_DEFAULT_EFFORT:
                fail(f"conversations.default_effort.{key}", "is not a provider (claude, codex)")
            if item is not None and (not isinstance(item, str) or not item or len(item) > 20):
                fail(f"conversations.default_effort.{key}", "must be an effort name or null")
    for section, defaults, may_be_zero, whole in (
            ("conversations", CONVERSATION_DEFAULTS, {"compact_after_s", "catalog_interval_s"},
             {"compact_per_tick", *TURN_CAPS}),
            ("retention", RETENTION_DEFAULTS, {"turn_keep_days", "notice_keep_days", "remote_less_history_bytes"},
             {"jobs", "bytes", "turn_jobs", "turn_bytes", "remote_less_history_bytes"})):
        supplied = value.get(section, {})
        if not isinstance(supplied, dict):
            fail(section, "must be an object")
        settings = {**defaults, **supplied}
        for key in defaults:
            item = settings[key]
            if item is None and section == "conversations" and key in TURN_CAPS | {"approval_wait_s"}:
                continue
            if (not isinstance(item, (int, float)) or isinstance(item, bool) or not math.isfinite(item)
                    or item < 0 or (item == 0 and key not in may_be_zero)):
                fail(f"{section}.{key}", "must be a nonnegative finite number" if key in may_be_zero
                     else "must be a positive finite number")
            if key in whole and item != int(item):
                fail(f"{section}.{key}", "must be a whole number")
        value[section] = settings
    # C-24.7, C-26.5, C-26.9: the stop escalation keeps its order (SIGINT, then
    # closing stdin, then containment), because each step is only worth taking
    # while the previous one had its chance to end the turn.
    clocks = value["conversations"]
    if not clocks["stop_sigint_after_s"] < clocks["stop_close_after_s"] < clocks["stop_contain_after_s"]:
        fail("conversations.stop_close_after_s",
             "the stop escalation must keep its order: "
             "stop_sigint_after_s < stop_close_after_s < stop_contain_after_s")

    supplied = value.get("push", {})
    if not isinstance(supplied, dict):
        fail("push", "must be an object")
    settings = push_settings(value)
    if not isinstance(settings["enabled"], bool):
        fail("push.enabled", "must be a boolean")
    for key in ("allowed_remotes", "protected"):
        if not isinstance(settings[key], list) or not all(_name(item) for item in settings[key]):
            fail(f"push.{key}", "must be a list of nonempty patterns")
    for key in ("max_bundle_mb", "max_commits"):
        item = settings[key]
        if not isinstance(item, int) or isinstance(item, bool) or item <= 0:
            fail(f"push.{key}", "must be a positive whole number")
    value["push"] = settings

    # C-6.23: the code defaults get the explicit key's checks. One the policy
    # cannot serve is dropped, not fatal: an operator's policy without `sol62`
    # still loads, and the families it leaves without a reviewer are named.
    value["_review_family_warnings"] = review_family_warnings(value)
    if value["_review_family_warnings"]:
        try:
            from . import daemon_log
            for warning in value["_review_family_warnings"]:
                daemon_log.write_scrubbed(f"subfleet: policy warning: {warning}", logging.WARNING)
        except Exception:       # a warning never stops a policy from loading
            pass

    # Metadata is replaced even when a caller serializes a previously loaded map.
    value["_policy_hash"] = hashlib.sha256(raw).hexdigest()
    value["_policy_path"] = str(path)
    return value


def model_by_id(policy: Mapping[str, Any], model_id: str, *, hint: str | None = None,
                provider: str | None = None) -> str | None:
    """C-11.11: prefer ordinary entries, then the recorded effort within that group."""
    models = policy["models"]
    matches = (short for short, entry in models.items() if entry["id"] == model_id
               and (provider is None or entry["provider"] == provider))
    return min(matches, key=lambda short: (models[short].get("resume_only", False), short != hint),
               default=None)


def continuation_model(policy: Mapping[str, Any], value: str, *, provider: str | None = None) -> str:
    """C-11.11, C-23.39: stored conversation and session IDs outrank retired aliases."""
    base = value.removesuffix("[1m]")
    return (model_by_id(policy, base, provider=provider)
            or resolve_model(policy, base, provider=provider, note=False))


def resolve_model(policy: Mapping[str, Any], name: str, *, key: str = "pinned_model",
                  note: bool = True, provider: str | None = None) -> str:
    """C-11.1: resolve a short name, then a retired alias, then an ID."""
    models = policy["models"]
    if _name(name):
        if name in models and (provider is None or models[name]["provider"] == provider):
            return name
        retired = policy.get("retired", {})
        if name in retired and (provider is None or models[retired[name]]["provider"] == provider):
            target = retired[name]
            if note:
                # The daemon's stderr is daemon.log: written as its handler writes a
                # record, since both names are the policy's own text (C-25.7).
                from . import daemon_log
                daemon_log.write_scrubbed(f"subfleet: retired model {name!r} resolves to {target!r}",
                                          logging.WARNING)
            return target
        # Keep a sole resume-only match for the specific refusal at submit.
        short = model_by_id(policy, name, provider=provider)
        if short is not None:
            return short
    raise PolicyError(policy.get("_policy_path", "policy.json"), key,
                      f"unknown model {name!r}; expected a models or retired key")


def _row(value: Any) -> dict[str, Any]:
    return asdict(value) if is_dataclass(value) else dict(value)


def _time(value: str | datetime) -> datetime:
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00")) if isinstance(value, str) else value
    return parsed.replace(tzinfo=timezone.utc) if parsed.tzinfo is None else parsed.astimezone(timezone.utc)


def lane_capacity(policy: Mapping[str, Any], lane_id: str,
                  readings: Iterable[Reading | Mapping[str, Any]], *,
                  now: datetime | str | None = None) -> int | None:
    """C-6.4: how many detached attempts the lane may hold now (`lane_slot_cap`), None for no cap."""
    from .capacity import fresh_provider

    instant = _time(now) if now is not None else datetime.now(timezone.utc)
    caps = {**DEFAULT_CAPS, "reading_ttl_s": READING_TTL_S, **policy.get("caps", {})}
    measured = False
    for item in readings:
        row = _row(item)
        if row.get("lane_id") != lane_id or row.get("label") != "provider":
            continue
        try:
            if fresh_provider(row, now=instant, reading_ttl_s=caps["reading_ttl_s"]):
                measured = True
                break
        except (ValueError, TypeError, KeyError):
            continue
    return lane_slot_cap(caps, measured)


def pick(policy: Mapping[str, Any], lanes: Iterable[Lane | Mapping[str, Any]], *,
         pinned_model: str | None = None, pinned_lane: str | None = None,
         task: str | None = None, tier: str | None = None, exclusions: Iterable[str] = (),
         allow_desktop: bool = False, closures: Iterable[Closure | Mapping[str, Any]] = (),
         readings: Iterable[Reading | Mapping[str, Any]] = (), in_flight: Mapping[str, int] | None = None,
         policy_digest: str = "", now: datetime | str | None = None) -> Decision:
    """C-11.2: compatibility entry point for the daemon's single evaluator.

    Callers of the original helper get the same reserve, capacity, ordering,
    and fallback decisions as submissions and `why`.
    """
    from .capacity import build_view
    from .scheduler import evaluate

    snapshot = build_view(lanes, readings, closures, now=now,
                          reading_ttl_s=policy.get("caps", {}).get("reading_ttl_s", READING_TTL_S))
    snapshot["in_flight"] = dict(in_flight or {})
    return evaluate(policy, snapshot, {
        "pinned_model": pinned_model, "pinned_lane": pinned_lane,
        "task": task, "tier": tier, "exclusions": tuple(exclusions),
        "allow_desktop": allow_desktop, "policy_hash": policy_digest or policy.get("_policy_hash", ""),
    })
