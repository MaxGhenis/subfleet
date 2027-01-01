"""Shared vocabulary for subfleet v2.

Every enum and dataclass here mirrors a clause in docs/acceptance-contract.md
(cited as C-x.y). Modules import from here instead of redefining strings so
the store, the daemon, the adapters, and the CLI cannot drift apart.
"""

from __future__ import annotations

import enum
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

# --- Identifiers (C-1) -------------------------------------------------------

PROVIDERS = ("codex", "claude")
JOB_ID_SLUG_MAX = 40
REQUEST_ID_MAX = 128
HEADLESS_MARKER = "<!-- subfleet:headless -->"  # C-6.7
#: C-13.1: where git finds a repository, its objects and its index when the
#: environment names them, before `-C` and before discovery. Inherited by the
#: daemon (a `subfleet daemon start` run from a git hook passes its caller's
#: environment through), every salvage call went to that repository instead: a
#: salvage wrote its ref there and reported success (adversarial review of the
#: round-3 branch). Salvage's git drops them (`salvage._git_env`, which keeps a
#: temporary index a caller names), and so does the daemon's environment
#: (`launch_env.ALLOWED_NAMES`).
GIT_LOCATION_ENV = ("GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_OBJECT_DIRECTORY",
                    "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_NAMESPACE", "GIT_QUARANTINE_PATH")
#: C-13.1: how git reads every pathspec when the environment says so. Salvage
#: leaves out a nested repository with no commit by a `:(top,exclude,literal)`
#: pathspec, which `GIT_LITERAL_PATHSPECS=1` reads as a file of that name: the
#: exclusion was lost and the snapshot failed on the repository as before, so
#: the incident's case had no ref again (review of ceacf18b, P3-3). Dropped
#: where `GIT_LOCATION_ENV` is.
GIT_PATHSPEC_ENV = ("GIT_LITERAL_PATHSPECS", "GIT_GLOB_PATHSPECS", "GIT_NOGLOB_PATHSPECS",
                    "GIT_ICASE_PATHSPECS")

# C-23.14: the most characters the credential scrubber matches in one call. A
# longer text is matched as a head and a tail excerpt within the same bound; a
# handoff brief is scrubbed whole, so its section caps must fit it (C-23.36).
SCRUB_MAX_CHARS = 256 * 1024


class JobState(str, enum.Enum):  # C-4.1
    QUEUED = "queued"
    RUNNING = "running"
    WAITING = "waiting"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"
    LOST = "lost"

    @property
    def terminal(self) -> bool:
        return self in {JobState.SUCCEEDED, JobState.FAILED, JobState.CANCELLED, JobState.LOST}


class WaitReason(str, enum.Enum):  # C-4.1
    CAPACITY = "capacity"
    DEPENDENCY = "dependency"
    APPROVAL = "approval"
    UNCERTAIN = "uncertain"
    WORKSPACE = "workspace"  # C-6.8


class AttemptState(str, enum.Enum):  # C-4.2
    RESERVED = "reserved"
    STARTING = "starting"
    RUNNING = "running"
    FINALIZING = "finalizing"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    INTERRUPTED = "interrupted"
    LOST = "lost"
    CANCELLED = "cancelled"
    QUARANTINED = "quarantined"

    @property
    def terminal(self) -> bool:
        return self in {
            AttemptState.SUCCEEDED, AttemptState.FAILED, AttemptState.INTERRUPTED,
            AttemptState.LOST, AttemptState.CANCELLED, AttemptState.QUARANTINED,
        }


class OutcomeClass(str, enum.Enum):  # C-9.2
    OK = "ok"
    LIMITED = "limited"
    AUTH_DEAD = "auth-dead"
    CLI_TOO_OLD = "cli-too-old"
    CONTENT_FILTER = "content-filter"
    TRANSIENT = "transient"
    UNKNOWN = "unknown"


#: C-9.2, C-15.1: what the notice, `wait` and `runs show` tell the caller of a job the
#: provider's safeguard stopped. Until 2026-12-22 the Codex text said to reword the prompt
#: and resubmit, and sessions did. A stop is not a clearance and has no route around it.
CONTENT_FILTER_RULE = (
    "Stopped by the provider's content filter. Nothing was cleared. Don't read its partial report, "
    "reword it, rerun it or send it to another model. Post the job id to Fleet ops."
)


# D-WALL1, D-WALL-RETRY1: settled outside faults give back their provider time.
# State and killed_by must also permit exclusion; a live or stopped attempt counts.
WALL_EXEMPT_OUTCOME_CLASSES = (
    OutcomeClass.LIMITED.value, OutcomeClass.TRANSIENT.value, OutcomeClass.AUTH_DEAD.value,
)


class ReadingLabel(str, enum.Enum):  # C-9.1
    PROVIDER = "provider"
    STALE_PROVIDER = "stale-provider"
    ADMISSION_OBSERVED = "admission-observed"
    LOCAL_BACKOFF = "local-backoff"
    UNKNOWN = "unknown"


class ClosureReason(str, enum.Enum):  # C-9.6
    PROVIDER_LIMIT = "provider-limit"
    CREDITS = "credits"
    AUTH_DEAD = "auth-dead"
    OPERATOR_HOLD = "operator-hold"
    COOLDOWN = "cooldown"


class ClockSource(str, enum.Enum):  # C-9.4
    REPORTED = "reported"
    GUESSED = "guessed"


class Attestation(str, enum.Enum):  # C-12.5
    ATTESTED = "attested"
    MISMATCH = "mismatch"
    UNATTESTED = "unattested"


class NoticeState(str, enum.Enum):  # C-15.3
    PENDING = "pending"
    OFFERED = "offered"
    ACKNOWLEDGED = "acknowledged"
    SURFACED = "surfaced"


class ActionState(str, enum.Enum):  # C-19.1
    PENDING = "pending"
    EXECUTING = "executing"
    CONFIRMED = "confirmed"
    FAILED = "failed"
    UNKNOWN = "unknown"


class Sandbox(str, enum.Enum):
    READ_ONLY = "read-only"
    WORKSPACE_WRITE = "workspace-write"


#: C-12.12, D-FULL-ACCESS1: a submit's `sandbox` asking for full access. It is a
#: request spelling only: the job is stored as `workspace-write` with
#: `full_access` set, so every writable path (its worktree, salvage, holds,
#: retention) treats it as any writer. Never a `Sandbox` member, so an older
#: daemon that does not know it refuses the submit instead of running the job
#: with less access than it asked for.
FULL_ACCESS = "danger-full-access"


class Capability(str, enum.Enum):
    NONE = "none"
    COMMANDS = "commands"
    WRITABLE = "writable"


def launch_capability(provider: str, sandbox: str | Sandbox) -> Capability:
    """C-12.3–4: writes include temporary files; commands alone cannot run pytest."""
    if sandbox == Sandbox.WORKSPACE_WRITE:
        return Capability.WRITABLE
    return Capability.COMMANDS if provider == "codex" else Capability.NONE


def launch_has_shell(provider: str, sandbox: str | Sandbox) -> bool:
    return launch_capability(provider, sandbox) != Capability.NONE


class LaneOwner(str, enum.Enum):  # C-10.4
    V1 = "v1"
    V2 = "v2"


class IdentityStatus(str, enum.Enum):  # C-10.6
    """What the profile endpoint said about the credential a lane holds.

    `VERIFIED` and `MISMATCH` need a recorded identity to compare against;
    `ENROLLED` is a setup token whose scope the profile endpoint refuses (403),
    so the operator's label is the only claim the lane has; `UNVERIFIED` is any
    profile the endpoint could not answer. A lane with no recorded identity and
    no label makes no claim at all and has no status.
    """
    VERIFIED = "verified"
    ENROLLED = "enrolled"
    MISMATCH = "mismatch"
    UNVERIFIED = "unverified"


#: C-10.6's own wording, used wherever the finding is recorded as evidence beside
#: a reading, an outcome, or a probe result. `lanes.identity_status` keeps the
#: short name above; evidence keeps this one, so a reader of `runs show --json`
#: sees the words the clause uses.
IDENTITY_EVIDENCE: dict[IdentityStatus, str] = {
    IdentityStatus.VERIFIED: "verified",
    IdentityStatus.ENROLLED: "identity-enrolled",
    IdentityStatus.MISMATCH: "identity-mismatch",
    IdentityStatus.UNVERIFIED: "identity-unverified",
}

#: The same map read the other way, for whoever reads an adapter's evidence and
#: has to put a status back on the lane row.
IDENTITY_STATUS_BY_EVIDENCE: dict[str, IdentityStatus] = {
    value: key for key, value in IDENTITY_EVIDENCE.items()
}


# --- Exit codes (C-17.3) -----------------------------------------------------

class Exit(enum.IntEnum):
    OK = 0
    OPERATIONAL = 1
    INVALID_INPUT = 2
    NO_LANE = 3
    HARD_LIMIT_PINNED = 4
    AUTH_DEAD = 5
    CLI_TOO_OLD = 6
    REFUSED = 7
    DAEMON_UNAVAILABLE = 69
    QUEUED = 75
    WAIT_TIMEOUT = 124
    JOB_LOST = 125
    CANCELLED = 130


# --- Defaults (C-6.4, C-9, C-11.3, C-18.1) -----------------------------------

DEFAULT_CAPS: dict[str, int | float | None] = {
    "gate_max_rounds": 4,
    # C-6.4: every count cap is null by default, which is no cap: a job waits
    # only for a lane that can take it, and is refused only for what it is, never
    # for a count Subfleet imposes (Max, 2026-09-27: "we should uncap everything
    # and instead use prioritization"; 2026-09-28: "remove *all* caps"). A
    # positive whole number in `policy.json` still sets one. `policy.cap` is
    # their one reader.
    "max_active_attempts": None,
    "max_in_flight_per_lane": None,
    "max_in_flight_unmeasured": None,
    "max_active_attempts_per_parent": None,
    "max_wall_s": 21600,
    "max_attempts": 3,
    "max_child_jobs": None,             # C-6.4: children one parent may create in all
    # C-6.8: one git call's cap while admission prepares a workspace, the cap on
    # `git worktree add`, and how many consecutive transient preparation
    # failures a job waits out before it fails.
    "workspace_git_timeout_s": 60,
    "in_place_untracked_notice_gb": 1.0,  # advisory only; zero disables the scan
    "worktree_add_timeout_s": 180,
    "workspace_retry_max": 8,
    # C-6.5: live writable jobs one session may hold at once (null: no count;
    # the refusals of a second writer in one checkout and of a second live
    # instance of one session are not counts and stay).
    "max_writable_per_session": None,
}
# C-6.8: a transient preparation failure waits 5 s, then doubles to this ceiling.
WORKSPACE_RETRY_BASE_S = 5
WORKSPACE_RETRY_CEILING_S = 300
#: C-6.10: a capacity wait is rechecked this long after, doubling for each
#: consecutive recheck that reaches the same verdict, to the ceiling.
CAPACITY_RECHECK_BASE_S = 1
CAPACITY_RECHECK_CEILING_S = 30
CAPACITY_RECHECK_EVENT_CEILING_S = 600
#: C-6.10: one job's admission probes are reserved at least this far apart. The
#: clock runs from the reservation, so a probe that ran this long (its deadline
#: stopped it) leaves its vehicle due at once, and one that failed in a second
#: does not become a probe a second.
PROBE_RETRY_S = 60
#: C-11.8: how long a pinned lane must go on refusing its job for a standing
#: reason before the caller is told it never will: a state that lasts one pass
#: (a re-enrolment between its two commits, a registry read that failed once)
#: tells nobody anything false.
PIN_NOTICE_AFTER_S = 60
READING_TTL_S = 120
GUESSED_CLOSURE_S = 3600
TRANSIENT_RETRY_DELAY_S = 60
#: C-9.5, D-CAP1: how long after a provider refused a job's model for capacity that job's route
#: excludes the model while the steer is live. A guess, as no provider reports a clock: of the
#: gpt-6.1-sol attempts of 2026-10-01 to 2026-10-13 started within 5 minutes of the fleet's last
#: refusal, 11.5% were refused too, 8.8% at 5 to 15 minutes, 5.7% at 15 to 30 and 3 to 4% for
#: the rest of an episode, against 0.2% four hours on (docs/reports/2026-10-13-model-capacity-steer.md).
MODEL_CAPACITY_STEER_S = 900
START_GRACE_S = 10
#: D-QUAR-START1 (a), C-4.2: start grace's bound. At its expiry a guardian that is alive,
#: running (not stopped) and verified by its recorded identity, and is the census's only
#: member, is given more time, re-checked at the census's pacing (C-5.12), until this
#: long after the deadline began (the launch). Python start-up, the launch gate and the
#: identity reads all come before `start.json`; under load 60 to 100 on 2026-10-26 one
#: guardian took about 31 s (`20261026-104634-ce1-review-r3/a1`).
START_GRACE_MAX_S = 6 * START_GRACE_S
TERM_GRACE_S = 15
# C-5.6, C-5.9: how long a census may keep finding pids the kernel is still
# tearing down (after SIGKILL, or after the guardian's exit receipt) before the
# attempt is quarantined. Both windows end early on the first verified-empty
# census; neither widens what counts as contained.
KILL_SETTLE_S = 3
EXIT_SETTLE_S = 3
# C-5.12: how often a healthy running attempt's processes are inspected, and the
# oldest process table that inspection may share. The receipt, a cancel and the
# wall clock are still read every tick; a death verdict is never taken from a
# shared table.
INSPECT_INTERVAL_S = 1.0
# C-5.12, D-WALL1: unchanged live membership needs a durable observation only
# once per minute. Identity changes still carry their newest observation.
LIVENESS_WRITE_S = 60
# C-5.11: how often a probe's guardian re-records the group members it owns
# (C-5.4); it runs inside the probe monitor's paced liveness check, which uses
# `INSPECT_INTERVAL_S`, so at most that often too. A running attempt records its
# members from the shared table instead (C-5.12).
OWNED_CENSUS_INTERVAL_S = 0.5
# C-15.5: the wait hub re-reads the store when a transaction has committed since
# its last look, and at least this often regardless.
WAIT_RECHECK_S = 1.0
# C-5.8a: a stopping daemon that has not ended this long after its stop was armed
# dumps its threads' stacks and ends. Longer than probe containment during a stop
# (SIGTERM, up to TERM_GRACE_S of census polling, then SIGKILL and one census),
# so that finishes first.
STOP_GRACE_S = 30
# C-5.8a: split this diagnostic budget equally between the Python snapshot
# and the C fallback; the kernel alarm cuts either off at the end of it.
STOP_DUMP_MARGIN_S = 3.0
# C-5.8a: how much longer launchd (the plist's ExitTimeOut) and `subfleet daemon
# stop` wait before SIGKILL: time for the dump, and the backstop for a stop that
# could not arm because a thread held the GIL through the signal.
STOP_BACKSTOP_S = 10
HEADROOM_FLOOR = 0.15
#: C-9.10: the reset-card and promotional-credit sensor. It reads every login under
#: `logins_dir` (relative to the state root) every `interval_min`, spends at most
#: one minimal turn per `heal_interval_min` renewing an expired login that backs a
#: lane with no operator hold (`heal`), and warns `warn_days` before anything is lost.
CLAUDE_CARDS_DEFAULTS: dict[str, Any] = {"enabled": True, "interval_min": 360, "heal": True,
                                         "heal_interval_min": 60, "warn_days": 5,
                                         "logins_dir": "logins"}
WAIT_POLL_MAX_S = 60
PROBE_INTERVAL_S = 300
KEEPALIVE_INTERVAL_S = 18300
KEEPALIVE_WORKERS = 4
KEEPALIVE_TIMEOUT_S = 60
ALERT_REALERT_HOURS = 6
RETENTION_MAX_JOBS = 500
RETENTION_MAX_BYTES = 2 * 1024 ** 3
# C-26.12, design §9: conversation turn jobs have a budget of their own, and each
# is kept at least this many days after it ends.
TURN_RETENTION_MAX_JOBS = 2000
TURN_RETENTION_MAX_BYTES = 4 * 1024 ** 3
TURN_RETENTION_KEEP_DAYS = 14
# C-8.4 (D-NOTICE-KEEP1): an unread notice addressed to a session keeps its job
# this many days after the notice was written, and no longer; 0 keeps it for
# ever. A session that never runs again never reads its notice, and on
# 2026-11-05 such notices alone kept 88 trees (25.47 GB) on disk.
NOTICE_RETENTION_KEEP_DAYS = 7
# d635, final review of e50716e8 (N1): a job whose baseline no network remote
# holds bundles the shared history no remote holds as well as its own; above
# this many bytes (git's measure on disk) the job is kept instead. 0 keeps
# every such job with any such history.
RETENTION_REMOTE_LESS_HISTORY_BYTES = 64 * 1024 ** 2

# Codex window durations in minutes (C-9.7).
WINDOW_KEYS = {300: "five_hour", 10080: "seven_day"}


# --- Data carried between modules -------------------------------------------

@dataclass(frozen=True)
class Credential:
    """A credential reference, never a value (C-10.1, C-10.5)."""
    provider: str
    ref: str                # keychain item, home directory, or environment variable name
    kind: str               # "keychain-token" | "home" | "env"
    epoch: int = 1


@dataclass(frozen=True)
class Lane:
    lane_id: str
    provider: str
    account_key: str        # C-1.4
    credential: Credential
    home: str | None
    owner: LaneOwner
    desktop: bool
    enabled: bool = True
    identity: str | None = None   # C-10.6: "<account_uuid>:<org_uuid>", never a secret
    label: str | None = None      # C-1.4: the email, a display label and never the key


@dataclass(frozen=True)
class Reading:  # C-9.1
    lane_id: str
    scope: str              # "account" or a model id
    window: str             # "five_hour" | "seven_day" | "<minutes>"
    utilization: float | None
    resets_at: str | None   # ISO 8601 UTC
    label: ReadingLabel
    source: str             # "wham" | "oauth-usage" | "rate_limit_event" | "rollout" | "probe"
    observed_at: str
    attempt_id: str | None = None


@dataclass(frozen=True)
class Closure:  # C-9.6
    lane_id: str
    scope: str
    until_at: str
    reason: ClosureReason
    clock_source: ClockSource
    source_event: str | None


#: C-9.6 (D-STATUS-SRC1): an operator hold's `source_event` is `operator`, or
#: `operator: <note>` when `lanes hold --note` gave one. The note rides in the
#: field every closure already has, so the store's schema is unchanged; nothing
#: compares a `source_event` with `operator`.
HOLD_SOURCE = "operator"
HOLD_NOTE_MAX = 160
HOLD_NOTE_RULE = f"--note must be one line of 1 to {HOLD_NOTE_MAX} printable characters"
#: C-9.6 (review r1 of #263): a note the C-23.14 scrubber would change is refused,
#: not masked, as C-1.5 refuses such a request id and C-25.7 such a correlation id.
#: Masking would change what the operator wrote, and the refusal never echoes it.
HOLD_NOTE_CREDENTIAL_RULE = "--note must not carry a credential (the C-23.14 scrubber would change it)"
#: What every reader shows for a stored note no writer here accepts (`hold_note_of`).
HOLD_NOTE_WITHHELD = "[note withheld: it would carry a credential]"


def hold_note(value: Any) -> str | None:
    """`lanes hold --note`'s text as the hold records it; None when no note was given.

    The text is stripped of the whitespace around it and must then be one line
    of printable characters (`str.isprintable`: no newline, tab, control or
    separator character other than the space), from 1 to `HOLD_NOTE_MAX` of
    them, that the C-23.14 scrubber leaves whole, read from its start or from
    just after any `-` or `_` (`ids.holds_credential`), both as written and as
    JSON writes it (review r2 of #263, P3-1: release/217's URL rule finds no
    word boundary before `https` in `ühttps://u:<password>@host` and leaves it
    whole, but masks the password in `\\u00fchttps://…`, the form `status
    --json` and `status.json` carry; since fix r1 of #308 the head's URL rule
    masks both, and the JSON form is still read). Anything else raises ValueError naming
    the rule it breaks, never the text, and the caller writes nothing. The
    length is checked first, so a longer text is never read for a credential."""
    if value is None:
        return None
    note = value.strip() if isinstance(value, str) else ""
    if not note or len(note) > HOLD_NOTE_MAX or not note.isprintable():
        raise ValueError(HOLD_NOTE_RULE)
    from .ids import holds_credential       # ids imports this module
    if holds_credential(note) or holds_credential(json.dumps(note)[1:-1]):
        raise ValueError(HOLD_NOTE_CREDENTIAL_RULE)
    return note


def hold_source(note: str | None) -> str:
    """The `source_event` of an operator hold carrying `note` (C-9.6)."""
    return HOLD_SOURCE if note is None else f"{HOLD_SOURCE}: {note}"


def hold_note_of(source_event: Any) -> str | None:
    """The note an operator hold's `source_event` carries, or None (C-9.6).

    Read strictly (review r2 of #263, P3-3): `operator` carries no note, and
    `operator: <note>` carries the note when `hold_note` accepts it as it
    stands. Any other source, which only a writer outside `lanes hold` can
    leave (`operator:<note>`, `Operator: <note>`, a bare `sk-…`, a note with
    a credential or of more than `HOLD_NOTE_MAX` characters), reads as
    `HOLD_NOTE_WITHHELD`, so no reader (status, its JSON, the alerts, a
    session notice) passes it on. A note over `HOLD_NOTE_MAX` is withheld
    unread: `hold_note` refuses it on its length before the scrubber reads it,
    work that grows with the square of the length (2,000 characters take
    seconds). Call it for a hold's row only: any other closure's source
    reads as withheld here."""
    prefix = f"{HOLD_SOURCE}: "
    written = source_event[len(prefix):] if isinstance(source_event, str) and source_event.startswith(prefix) else None
    try:
        note = hold_note(written)
    except ValueError:
        return HOLD_NOTE_WITHHELD
    # Exactly what `lanes hold` writes for that note: a round trip, not a
    # comparison with the word (C-9.6's guard).
    return note if hold_source(note) == source_event else HOLD_NOTE_WITHHELD


def hold_source_shown(source_event: Any) -> Any:
    """A hold's `source_event` as a reader shows it: as stored, unless its note is
    withheld (`hold_note_of`), when it is `operator: ` and the withheld text."""
    note = hold_note_of(source_event)
    return hold_source(note) if note == HOLD_NOTE_WITHHELD else source_event


#: C-17.1, C-26.12: the kinds the job ledger holds (`jobs.kind`), as the code
#: submits them: `dispatch` (`run`), `resume`, `revive` (`sessions revive`),
#: `gate-review` (`gate`), `handoff` (`handoff`), and `turn`, which only the
#: conversation dispatcher creates (C-26.1). `runs --kind` names one of them.
JOB_KINDS = ("dispatch", "resume", "revive", "gate-review", "handoff", "turn")

#: C-12.12: gate rounds require isolation and conversation turns select their
#: own access. The other job kinds can carry a full-access request.
FULL_ACCESS_JOB_KINDS = ("dispatch", "resume", "revive", "handoff")


@dataclass(frozen=True)
class JobSpec:
    """What `submit` carries (C-6)."""
    request_id: str
    kind: str  # JOB_KINDS, or "probe" for a capacity probe
    workdir: str
    prompt_path: str
    task: str | None
    tier: str | None
    pinned_model: str | None
    pinned_lane: str | None
    sandbox: Sandbox
    out_path: str | None
    name: str | None
    exclusions: tuple[str, ...] = ()
    allow_desktop: bool = False
    allow_tmp: bool = False
    in_place: bool = False
    independent: bool = False
    parent_job_id: str | None = None
    caller_session: str | None = None
    caller_pid: int | None = None
    no_preamble: bool = False
    max_attempts: int = DEFAULT_CAPS["max_attempts"]
    max_wall_s: int = DEFAULT_CAPS["max_wall_s"]
    max_tokens_observed: int | None = None
    isolated_review: bool = False
    review_root: str | None = None
    round_lease: str | None = None
    unmeasured_reserve_reason: str | None = None
    # d260: the shell may reach the network in a writable job. From the policy
    # (`network.codex_workspace_write`), not the job row; Claude's writable
    # launch has it already, and read-only and isolated launches never do.
    network: bool = False
    # C-12.12: from the job row. An explicit request or inherited resume access
    # passed the task policy. Codex drops its OS sandbox while keeping the guard
    # and any review publication restrictions. Claude uses its ordinary writer launch.
    full_access: bool = False
    # C-12.9, d714: the MCP servers a writable Claude launch starts, none unless
    # the job named them (`run --mcp`), and the daemon's copy of their entries
    # (`jobs/<job>/mcp.json`). Read-only and isolated launches start none.
    mcp_servers: tuple[str, ...] = ()
    mcp_config: str | None = None
    # D-REVIEW-SUBJECT1: requesting family and optional review identity.
    caller_family: str | None = None
    review_subject: str | None = None
    review_round: int | None = None
    allow_same_family: bool = False


@dataclass(frozen=True)
class Launch:  # C-12.2
    argv: tuple[str, ...]
    env_add: dict[str, str]         # explicit additions over an allowlisted parent; may hold the credential
    env_remove: tuple[str, ...]     # mandatory exclusions, applied last: they win over the parent,
                                    # policy names and env_add alike (round 1's memory isolation;
                                    # test_mandatory_removal_also_beats_selected_additions)
    cwd: str
    stdin_path: str | None          # prompt file fed on stdin, or None
    stdout_path: str
    stderr_path: str
    raw_stream_path: str | None
    native_session_id: str | None   # Claude --session-id chosen up front
    lane_id: str | None = None      # C-9.6: bind classifier closures to the launching lane
    notes: dict[str, Any] = field(default_factory=dict)
    """Adapter-chosen, JSON-serialisable facts about this launch that the adapter
    needs back at classification, attestation, and resume time and that no other
    parameter carries: the lane id and attempt id a `Reading` or `Closure` must be
    stamped with, the identity and label the lane claims (C-10.6, so a reading can
    be checked against the credential that produced it), the model requested, and
    for Claude the transcript path expected
    under `~/.claude/projects/` with its byte size at launch (`transcript_offset`),
    which bounds the attempt's own range inside a transcript a resume appends to
    (C-12.5, C-12.6). The daemon persists it beside the attempt and hands it back
    unchanged; it never holds a secret."""


@dataclass(frozen=True)
class ExitInfo:  # from the guardian's exit.json (C-5.2)
    rc: int
    signal: int | None
    wall_s: float
    child_pid: int | None
    spawn_error: str | None = None


@dataclass(frozen=True)
class Outcome:  # C-9.2 .. C-9.5
    cls: OutcomeClass
    detail: str
    evidence: dict[str, Any] = field(default_factory=dict)   # which evidence answered auth/admission/quota
    readings: tuple[Reading, ...] = ()
    closure: Closure | None = None
    native_session_id: str | None = None                    # thread id / session uuid when learned late
    transcript_path: str | None = None
    served_model: str | None = None


@dataclass(frozen=True)
class AttestationResult:
    status: Attestation
    served_model: str | None
    evidence: str


@dataclass(frozen=True)
class LaneInfo:  # returned by enroll (C-10.2)
    account_key: str
    plan: str | None
    home: str | None
    readings: tuple[Reading, ...]
    identity: str | None = None             # C-10.6, from the profile endpoint
    identity_status: str | None = None      # an `IdentityStatus` value
    label: str | None = None                # the email the profile or the operator gave


@dataclass(frozen=True)
class Decision:  # C-11.5
    chain: tuple[str, ...]
    evaluations: tuple[dict[str, Any], ...]  # per model: candidates, rejections with reasons
    chosen_lane: str | None
    chosen_model: str | None
    reason: str
    policy_hash: str


def attempt_dir(state_root: Path, job_id: str, seq: int) -> Path:
    """C-2.3 layout helper shared by daemon, guardian, adapters, and CLI."""
    return state_root / "jobs" / job_id / f"a{seq}"
