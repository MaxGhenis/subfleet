"""subfleet CLI: a thin client over the daemon socket, with an offline reader.

  subfleet [status]              lanes, readings, closures, running jobs
  subfleet run ...               submit a job; detached by default in a Claude session
  subfleet runs [--mine ...]     the job ledger, newest first; conversation turns only with
                                 --kind turn or --include-turns (alias: jobs)
  subfleet runs show <id>        one job's metadata and artifacts (alias: show)
  subfleet runs reap             reconcile jobs whose runner is gone
  subfleet wait <id>...          long-poll until terminal; rc = the job's rc
  subfleet bump [--clear] <id>   grant or clear a two-hour priority bump
  subfleet kill <id>             cancel a job (offline: signal the recorded pgid)
  subfleet resume <id> [PROMPT]  continue a job on its own lane (alias: resume-codex)
  subfleet lanes [list|probe|enroll|hold|release|transfer]
  subfleet tasks [list]         list task and sandbox holds
  subfleet tasks hold <task>|--sandbox workspace-write --until ISO --note TEXT
  subfleet tasks release <task>|--sandbox workspace-write
  subfleet why <id> | --task T --tier X
  subfleet daemon [start|stop|status|logs|install]
  subfleet doctor [--live]      pass/fail/unknown checks, each with a fix line
  subfleet hook <event>         a Claude Code hook entry point (JSON on stdin)
  subfleet ping [--session ID] TEXT                              (alias: notify)
  subfleet suggest --title T --tldr S --brief-file F [--worktree]  propose a conversation the owner starts
  subfleet notices [--session ID] [--all] [--ack|--withdraw]   inboxes and where each stands

The verb spellings are v1's and are permanent (plan amendment 1). Stdout carries
the contract, stderr the prose, and `--json` emits JSON objects only (C-17.4).
Exit codes are the one table in C-17.3.
"""

from __future__ import annotations

import argparse
import functools
import hashlib
import io
import json
import math
import os
import plistlib
import re
import select
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import traceback
import uuid
from contextvars import ContextVar
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator, Sequence

from . import capacity, descriptors, ids, protocol, refusals, render, task_holds
from .client import (
    LOG_NAME,
    SOCKET_NAME,
    Client,
    DEFAULT_TIMEOUT_S,
    DaemonError,
    DaemonStopped,
    DaemonUnavailable,
    OutcomeUnknown,
    RequestTimeout,
    ResponseLost,
    RestartWindow,
    busy_pause,
    daemon_identity,
    is_stopped,
    refused_while_busy,
    same_process,
    state_root,
)
from .contracts import (FULL_ACCESS, GIT_LOCATION_ENV, GIT_PATHSPEC_ENV, HOLD_NOTE_MAX, JOB_KINDS,
                        REQUEST_ID_MAX, STOP_BACKSTOP_S, STOP_GRACE_S, JobState, Sandbox, WAIT_POLL_MAX_S, Exit,
                        hold_note, hold_note_of)
from .offline import (KNOWN_SCHEMA_VERSION, Offline, OfflineUnavailable,
                      SchemaTooNew, age_adjusted_label)
from .protocol import ProtocolError
from .refusals import refusal
from .credentials import refused_rows, startup_lanes
from .launch_env import build_environment, refused_reference
from .policy import LANE_REFERENCE_FIX, PolicyError, check_lane_credentials, load_policy, startup_notes, valid_disk_gb
from .status_json import lane_verdict, timestamp
from .store import notice_fingerprint
from .home_paths import home_path

PROG = "subfleet"
START_DAEMON = "subfleet daemon start"
RESTART_DAEMON = "subfleet daemon stop && subfleet daemon start"   # a daemon older than this CLI
EXIT_CODES = {int(code) for code in Exit}
TERMINAL_STATES = {state.value for state in JobState if state.terminal}
LIVE_STATES = {state.value for state in JobState if not state.terminal}

# Deprecated but accepted through milestone 8 with a stderr note (C-17.2).
RETIRED_MODELS = {"sol": "astra"}
LEGACY_TASK_CLASSES = {"review": "review", "build": "build", "sweep": "sweep"}
LEGACY_MODEL_CLASSES = {"fable": "fable"}

MODEL_CHOICES = ("fable", "opus", "sonnet", "haiku", "astra", "terra", "luna", "sol61", "sol62", "sol")
TASK_CHOICES = ("lookup", "research", "sweep", "review", "build",
                "authored-prose", "strategy", "adjudication")
TIER_CHOICES = ("trivial", "easy", "standard", "hard")
#: C-12.12: `run -s` (and a batch entry's `sandbox`) also takes `danger-full-access`,
#: a writable job without Codex's sandbox where the policy allows it for the task.
SANDBOX_CHOICES = (*(item.value for item in Sandbox), FULL_ACCESS)
LANE_ACTIONS = ("list", "probe", "enroll", "hold", "release", "transfer")
TASK_ACTIONS = ("list", "hold", "release")

AF_UNIX_PATH_MAX = 103          # sun_path is 104 bytes including the NUL
DAEMON_STATUS_PING_TIMEOUT_S = 5.0
# C-17.9: one total read budget, including a pipe's first byte and every
# subsequent byte. The finite size bound also covers endless character devices.
PING_STDIN_WAIT_S = 2.0
PROMPT_STDIN_WAIT_S = 30.0      # a prompt asked for with `-` may come from a slow command
PING_STDIN_WAIT_MAX_S = 86400.0
PING_STDIN_WAIT_ENV = "SUBFLEET_PING_STDIN_WAIT_S"
STDIN_MAX_BYTES = 8 * 1024 * 1024
WAIT_TRANSPORT_SLACK_S = 15    # time to receive the reply after the server poll
WAIT_BACKOFF_MAX_S = 5.0        # cap on the pause after an immediate long poll
WAIT_LOOK_S = 2.0               # cap on the look at a timed-out wait's jobs, past its `--timeout`
PLIST_LABEL = "com.subfleet.daemon"
PLIST_PATH = "~/Library/LaunchAgents/com.subfleet.daemon.plist"


# --- output ------------------------------------------------------------------

def out(text: str = "") -> None:
    """The contract goes to stdout (C-17.4)."""
    print(text)


def note(text: str) -> None:
    """Human prose goes to stderr (C-17.4)."""
    print(text, file=sys.stderr)


def emit(obj: Any) -> None:
    """One JSON object on one line, no prose (C-17.4)."""
    print(json.dumps(obj, sort_keys=True, default=str))


# A single invocation can reach fail() through local checks, the daemon or
# an offline reader. Keep its output mode local even when main is called again.
# None means text. A JSON invocation can add context for a later refusal
# after it has already acknowledged a successful submission.
_json_errors: ContextVar[dict[str, Any] | None] = ContextVar("json_errors", default=None)


def json_requested(argv: Sequence[str]) -> bool:
    """For refusals before parsing finishes. Tokens after -- are positional."""
    for token in argv:
        if token == "--":
            break
        if token == "--json":
            return True
    return False


def fail(code: Exit | int, message: str, fix: str | None = None, *, also: str | None = None, **fields: Any) -> int:
    context = _json_errors.get()
    if context is not None:
        emit({**context, **fields, **refusal(code, message, fix)})
    return _report_error(code, message, fix, also)


def _report_error(code: Exit | int, message: str, fix: str | None, also: str | None = None) -> int:
    note(f"{PROG}: {message}")
    if also:
        note(f"  {also}")
    if fix:
        note(f"  fix: {fix}")
    return int(code)


# --- environment -------------------------------------------------------------

def _caller_markers(env: dict[str, str]) -> tuple[bool, bool]:
    return ("CLAUDECODE" in env or "CLAUDE_CODE_SESSION_ID" in env,
            "CODEX_THREAD_ID" in env or "CODEX_SESSION_ID" in env)


def _ancestor_caller_family() -> str | None:
    """Identify the nearest model executable when nested callers inherit both markers."""
    pid, seen = os.getppid(), set()
    for _ in range(64):
        if pid <= 1 or pid in seen:
            return None
        seen.add(pid)
        try:
            result = subprocess.run(["ps", "-o", "ppid=,comm=", "-p", str(pid)],
                                    capture_output=True, text=True, timeout=0.5, check=False)
            if result.returncode:
                return None
            parent, executable = result.stdout.strip().split(maxsplit=1)
            pid = int(parent)
        except (OSError, ValueError, subprocess.TimeoutExpired):
            return None
        name = Path(executable.strip()).name.lower()
        if name in ("claude", "codex"):
            return name
    return None


#: C-6.5: the family whose harness exports each session-id variable. A
#: `SUBFLEET_SESSION_ID` is of no known kind.
SESSION_ID_KINDS = {"CLAUDE_CODE_SESSION_ID": "claude", "CODEX_THREAD_ID": "codex", "CODEX_SESSION_ID": "codex"}


def session_source(env: dict[str, str] | None = None, *,
                   family: str | None = None) -> tuple[str | None, str | None]:
    """The caller's session id and its kind: the family whose harness marker supplied it.

    The kind never follows `--caller-family` or `SUBFLEET_CALLER_FAMILY` (C-6.5):
    a Claude session that declares codex still carries a Claude session id.
    With both families' markers, an id chosen by a declared family has a kind
    only when the process ancestry names that same family.
    """
    env = os.environ if env is None else env
    if all(_caller_markers(env)):
        family = family or caller_family(env=env)
        names = (("CLAUDE_CODE_SESSION_ID", "SUBFLEET_SESSION_ID") if family == "claude" else
                 ("SUBFLEET_SESSION_ID", "CODEX_THREAD_ID", "CODEX_SESSION_ID") if family == "codex" else
                 ("SUBFLEET_SESSION_ID",))
        name = next((name for name in names if env.get(name, "").strip()), None)
        if name is None:
            return None, None
        kind = SESSION_ID_KINDS.get(name)
        return env[name].strip(), (kind if kind and _ancestor_caller_family() == kind else None)
    for name in ("CLAUDE_CODE_SESSION_ID", "SUBFLEET_SESSION_ID", "CODEX_THREAD_ID", "CODEX_SESSION_ID"):
        if (env.get(name) or "").strip():
            return env[name].strip(), SESSION_ID_KINDS.get(name)
    return None, None


def session_id(env: dict[str, str] | None = None, *, family: str | None = None) -> str | None:
    return session_source(env, family=family)[0]


def session_kind(env: dict[str, str] | None = None, *, family: str | None = None) -> str | None:
    """C-6.5: `claude` or `codex` for the harness that supplied the session id."""
    return session_source(env, family=family)[1]


#: C-6.23: a process launched by a Subfleet job (or a conversation turn) carries
#: these; same-family consent is refused from it.
JOB_ENV_MARKERS = ("SUBFLEET_JOB", "SUBFLEET_ATTEMPT", "SUBFLEET_TURN_JOB")


def inside_subfleet_job(env: dict[str, str] | None = None) -> str | None:
    """The job marker in this environment, or None outside a Subfleet job."""
    env = os.environ if env is None else env
    return next((name for name in JOB_ENV_MARKERS if (env.get(name) or "").strip()), None)


def caller_family(explicit: str | None = None,
                  env: dict[str, str] | None = None) -> str | None:
    """The submitting model's family, with caller overrides before detection.

    Codex CLI 0.159.0 injects CODEX_THREAD_ID and CODEX_SESSION_ID into every
    command after its shell environment policy (unified_exec/process_manager.rs).
    Homes and package-manager markers identify an installation, not a caller.
    """
    env = os.environ if env is None else env
    value = explicit if explicit is not None else env.get("SUBFLEET_CALLER_FAMILY")
    if value is not None:
        if value not in ("claude", "codex"):
            source = "--caller-family" if explicit is not None else "SUBFLEET_CALLER_FAMILY"
            raise ValueError(f"{source}: invalid caller family {value!r}; choose claude or codex")
        return value
    claude, codex = _caller_markers(env)
    if claude and codex:
        return _ancestor_caller_family()
    if claude:
        return "claude"
    if codex:
        return "codex"
    return None


def _review_caller_family(task: str | None, explicit: str | None = None) -> str | None:
    family = caller_family(explicit)
    if task == "review" and family is None and all(_caller_markers(os.environ)):
        raise ProtocolError("review: cannot identify the caller family from the process ancestry",
                            Exit.REFUSED, "pass --caller-family claude or --caller-family codex",
                            reason="refused-args")
    return family


def cmd_wake(args: argparse.Namespace) -> int:
    session = session_id()
    if not session and not os.environ.get("SUBFLEET_TURN_JOB"):
        return fail(Exit.INVALID_INPUT, "wake needs the calling conversation's session id")
    try:
        result = Client(_root(args)).call("conversation.wake", {
            "session_id": session, "request_id": args.request_id or str(uuid.uuid4()),
            "calling_job": os.environ.get("SUBFLEET_TURN_JOB"),
            "runs": args.runs, "prs": args.pr, "at": args.at, "note": args.note})
    except DaemonUnavailable as exc:
        return _daemon_down(exc)
    except DaemonError as exc:
        return _daemon_error(exc)
    except ProtocolError as exc:
        return _protocol_failure(exc)
    emit(result) if args.json else out("Wake recorded: " + result["request_id"])
    return 0


def _uuid_arg(value: str) -> str:
    try:
        return str(uuid.UUID(value))
    except ValueError:
        raise argparse.ArgumentTypeError("request_id must be a UUID") from None


#: The `suggestion.create` op on the file pool runs the same folder and git checks
#: `conversation.create` runs, each under its own cap; a start also cuts a worktree.
SUGGEST_TIMEOUT_S = 150.0



def _suggest_cli_errors(handler):
    @functools.wraps(handler)
    def checked(args):
        try:
            return handler(args)
        except Exception as exc:
            # Includes unexpected client/result/path/caller failures, before
            # main's general OSError renderer or Python's traceback can print it.
            from .conversations.suggestions import error_code, error_fix, scrub_error
            return fail(error_code(exc), scrub_error(exc), error_fix(exc))
    return checked


@_suggest_cli_errors
def cmd_suggest(args: argparse.Namespace) -> int:
    """`subfleet suggest` (C-25.7): propose a separate conversation the owner starts in
    the Subfleet app with one click; or withdraw one this conversation or session
    made, list them, and, from a terminal, start or dismiss one."""
    from .conversations.suggestions import error_code, error_fix, scrub_error
    caller = {"session_id": session_id(), "calling_job": os.environ.get("SUBFLEET_TURN_JOB") or None}
    if args.withdraw:
        op, payload = "suggestion.withdraw", {"suggestion_id": args.withdraw, **caller}
    elif args.start:
        op, payload = "suggestion.start", {"suggestion_id": args.start, "permission": args.permission,
                                           "confirm_widen": True if args.permission in ("accept-edits", "bypass")
                                           else None}
    elif args.dismiss:
        op, payload = "suggestion.dismiss", {"suggestion_id": args.dismiss}
    elif args.list:
        op, payload = "suggestion.list", {}
    else:
        missing = [flag for flag, value in (("--title", args.title), ("--tldr", args.tldr),
                                            ("--brief-file or --brief -", args.brief_file or args.brief)) if not value]
        if missing:
            return fail(Exit.INVALID_INPUT, "suggest needs " + ", ".join(missing),
                        "subfleet suggest --title T --tldr S --brief-file BRIEF.md [--worktree]")
        if args.brief and args.brief != "-":
            return fail(Exit.INVALID_INPUT, "--brief takes only '-' (read the brief from stdin); "
                        "use --brief-file for a file")
        try:
            if args.brief_file:
                with open(args.brief_file, encoding="utf-8") as stream:
                    brief = stream.read()
            else:
                brief, reason = _stdin_message()
                if brief is None:
                    raise ValueError(reason)
        except (OSError, ValueError) as exc:
            return fail(Exit.INVALID_INPUT, scrub_error(exc, prefix="cannot read the brief: "))
        try:
            workspace = None if args.no_workspace else str(Path(args.workspace or os.getcwd()).resolve())
        except OSError as exc:
            return fail(Exit.OPERATIONAL, scrub_error(exc, prefix="cannot resolve the workspace: "))
        op, payload = "suggestion.create", {
            "request_id": args.request_id or str(uuid.uuid4()), "title": args.title, "tldr": args.tldr,
            "brief": brief, "workspace": workspace, "worktree": bool(args.worktree), "provider": args.provider,
            "model": args.model, **caller}
    try:
        result = Client(_root(args)).call(op, payload, timeout=SUGGEST_TIMEOUT_S)
    except DaemonError as exc:
        if exc.suggestion_reason == "unknown-op":
            return fail(Exit.DAEMON_UNAVAILABLE, "the daemon is older than this CLI and has no suggestions",
                        RESTART_DAEMON)
        return fail(error_code(exc), scrub_error(exc), error_fix(exc))
    except DaemonUnavailable as exc:
        if isinstance(exc, DaemonStopped):
            return _daemon_down(exc)
        return fail(Exit.DAEMON_UNAVAILABLE, "the daemon is unavailable", RESTART_DAEMON)
    except ProtocolError as exc:
        return fail(error_code(exc), scrub_error(exc), error_fix(exc))
    if args.json:
        emit(result)
        return 0
    if op == "suggestion.list":
        for row in result["suggestions"]:
            out(f"{row['suggestion_id']}\t{row['state']}\t{row['title']}")
        note(f"{result['open']} open")
        return 0
    row = result["suggestion"]
    out(row["suggestion_id"])
    if op == "suggestion.create":
        if result.get("scrubbed"):
            note(f"note: {result['scrubbed']} secret-shaped value(s) were masked in what you wrote")
        if row["worktree"] and row.get("workspace_kind") == "in-place":
            note("note: the folder is not a git checkout, so it starts in place there, not in a worktree")
        where = ("in this conversation and " if row["origin_conversation_id"] else "") + "under Suggested"
        note(f"Suggested {row['title']!r}: the owner sees it in the Subfleet app {where}, and starts or "
             f"dismisses it. Withdraw it if it goes stale: subfleet suggest --withdraw {row['suggestion_id']}")
    elif op == "suggestion.start":
        note(f"Started conversation {row['started_conversation_id']}")
    else:
        note(f"Suggestion {row['suggestion_id']} is {row['state']}")
    return 0


def in_claude_session(env: dict[str, str] | None = None) -> bool:
    """True inside a Claude Code session's tool shell, exactly as v1 decides.

    The harness exports `CLAUDECODE=1` and `CLAUDE_CODE_SESSION_ID` to every
    Bash tool process, and both are inherited by anything it spawns; that is
    the process tree that dies on an account switch (v1 `notify.in_claude_session`).
    """
    env = os.environ if env is None else env
    return bool((env.get("CLAUDECODE") or "").strip()) or bool(
        (env.get("CLAUDE_CODE_SESSION_ID") or "").strip())


def caller_pid(env: dict[str, str] | None = None, *, family: str | None = None) -> int | None:
    """Claude's established process marker; Codex's thread ids are not pids.

    No Codex PID marker is established here. A fresh command's parent shell
    also cannot identify the persistent caller process, so a submission that
    carries a Codex thread id skips the daemon's session-instance comparison
    while keeping worktree holds.
    """
    env = os.environ if env is None else env
    # C-6.5: a Claude session id keeps its process marker whatever family is
    # declared, so the daemon's writer-instance check can still identify it.
    if session_kind(env, family=family) != "claude" and (
            family == "codex" or all(_caller_markers(env)) and (family or caller_family(env=env)) != "claude"):
        return None
    try:
        value = int((env.get("CLAUDE_PID") or "").strip())
    except ValueError:
        return None
    return value if value > 0 else None


def launch_mode(args: argparse.Namespace,
                env: dict[str, str] | None = None) -> tuple[str, str]:
    """('detached' | 'sync', why), following v1's precedence (C-17.6).

    Inside a Claude Code session the tool shell's process tree dies on an
    account switch or the desktop app's idle SIGTERM, so `run` returns as soon
    as the daemon has the job and the caller re-joins with `subfleet wait`.
    Outside a session (a terminal, a launchd lane) `run` blocks as v1 did.
    """
    env = os.environ if env is None else env
    if getattr(args, "dry_run", False) or getattr(args, "why", False):
        return "sync", "dry-run"
    if getattr(args, "detach", False):
        return "detached", "-d"
    override = (env.get("SUBFLEET_RUN_DETACH") or "").strip().lower()
    if override in {"0", "false", "no", "off"}:
        return "sync", "SUBFLEET_RUN_DETACH=0"
    if override in {"1", "true", "yes", "on"}:
        return "detached", "SUBFLEET_RUN_DETACH=1"
    if in_claude_session(env):
        if getattr(args, "attach", False):
            return "detached", "inside a Claude session; --attach waits inline"
        return "detached", "inside a Claude session — the job must outlive it"
    return "sync", "outside a Claude session"


# --- exit-code mapping (C-17.3) ----------------------------------------------

# An outcome class that names exactly one code in C-17.3. `limited` is left
# out: it is exit 3 or exit 4 depending on whether the lane was pinned, and the
# daemon is the one that knows.
CLASS_EXITS = {"auth-dead": int(Exit.AUTH_DEAD),
               "cli-too-old": int(Exit.CLI_TOO_OLD)}


def exit_for_job(job: dict[str, Any], *, quiet: bool = False) -> int:
    """The job's rc mapped onto the one exit-code table (C-17.3)."""
    state = job.get("state")
    if state == JobState.CANCELLED.value:
        return int(Exit.CANCELLED)
    if state == JobState.LOST.value:
        return int(Exit.JOB_LOST)
    if state == JobState.SUCCEEDED.value:
        return int(Exit.OK)
    rc = job.get("rc")
    outcome = CLASS_EXITS.get(job_row(job).get("outcome_class"))
    if isinstance(rc, bool) or not isinstance(rc, int) or rc == 0:
        return outcome or int(Exit.OPERATIONAL)
    if rc in EXIT_CODES:
        return rc
    if outcome:
        return outcome
    if not quiet:
        note(f"{PROG}: {job.get('job_id') or job.get('id')} "
             f"failed with provider rc {rc}")
    return int(Exit.OPERATIONAL)


# --- row normalising ---------------------------------------------------------

def _first(row: dict[str, Any], *keys: str) -> Any:
    for key in keys:
        value = row.get(key)
        if value not in (None, ""):
            return value
    return None


def as_number(value: Any) -> float | None:
    """A number, or None; never an exception inside a formatter."""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    try:
        return float(str(value))
    except (TypeError, ValueError):
        return None


def rows_of(value: Any) -> list[dict[str, Any]]:
    """Only the dict rows of whatever the daemon sent.

    The daemon is built by another lane; a result whose shape drifts should
    render as much as it can rather than raise inside a formatter.
    """
    if isinstance(value, dict):
        value = [value]
    if not isinstance(value, list):
        return []
    return [item for item in value if isinstance(item, dict)]


def job_row(row: dict[str, Any]) -> dict[str, Any]:
    """One ledger row, however the daemon or the store spelled its keys."""
    attempt = row.get("attempt") if isinstance(row.get("attempt"), dict) else {}
    merged = {**attempt, **row}
    return {
        "id": _first(merged, "job_id", "id"),
        "state": merged.get("state"),
        "family": _first(merged, "family", "provider"),
        "model": _first(merged, "model", "model_served", "model_requested"),
        "lane": _first(merged, "lane", "lane_id"),
        "rc": merged.get("rc"),
        "out_bytes": _first(merged, "out_bytes", "bytes") or 0,
        "duration_s": merged.get("duration_s"),
        "notice": _first(merged, "notice", "notify", "notice_state"),
        "caller_session": merged.get("caller_session"),
        "caller_family": merged.get("caller_family"),
        "allow_same_family": bool(merged.get("allow_same_family", False)),
        "review_subject": merged.get("review_subject"),
        "review_round": merged.get("review_round"),
        "task": merged.get("task"),
        "workdir": merged.get("workdir"),
        "outcome_class": merged.get("outcome_class"),
        "receipts": merged.get("receipts") or {},
        "last_activity_at": merged.get("last_activity_at"),
        "stalled": merged.get("stalled", False),
        "attestation": merged.get("attestation"),
        "name": merged.get("name"),
    }


def format_runs(rows: Sequence[dict[str, Any]], *, now: datetime | None = None) -> str:
    """v1's `runs` table, one row per job.

    The rc column keeps v1's contract: pollers read a bare state word for a job
    that has not finished and an integer for one that has.
    """
    normalised = [job_row(row) for row in rows_of(rows)]
    if not normalised:
        return "no recorded jobs"
    id_width = max(24, *(len(str(row["id"] or "-")) for row in normalised))
    lines = [
        f"{'id':<{id_width}} {'family':<7} {'model':<16} {'lane':<12} "
        f"{'rc':>9} {'bytes':>9} {'seconds':>8} {'notice':<10} {'caller':<10} "
        "workdir"
    ]
    for row in normalised:
        state = row["state"]
        if state in LIVE_STATES and "exit" in (row["receipts"] or {}):
            # C-17.5: the guardian's receipt says it finished; the row has not
            # caught up because no daemon has finalized it yet.
            rc = "EXITED"
        elif state in LIVE_STATES:
            rc = str(state).upper()
        elif isinstance(row["rc"], int) and not isinstance(row["rc"], bool):
            rc = str(row["rc"])
        else:
            rc = str(state or "-").upper()
        seconds = as_number(row["duration_s"])
        duration = "-" if seconds is None else f"{seconds:.1f}"
        caller = row["caller_session"] or ""
        review_label = (f"  {row['name'] or '-'} [round {row['review_round']}]"
                        if row["task"] == "review" and row["review_round"] is not None else "")
        lines.append(
            f"{str(row['id'] or '-'):<{id_width}} "
            f"{str(row['family'] or '-'):<7.7} "
            f"{str(row['model'] or '-'):<16.16} "
            f"{str(row['lane'] or '-'):<12.12} "
            f"{rc:>9.9} {int(as_number(row['out_bytes']) or 0):>9} {duration:>8} "
            f"{str(row['notice'] or '-'):<10.10} {(caller[:8] or '-'):<10.10} "
            f"{row['workdir'] or '-'}{review_label}{render.activity_text(row, now=now)}"
        )
    return "\n".join(lines)


def _percent(value: Any) -> str:
    number = as_number(value)
    if number is None:
        return "?"
    return f"{number * 100:.0f}%" if number <= 1.0 else f"{number:.0f}%"


def format_alerts(alerts: Any) -> list[str]:
    """C-18.4: the alerts in force, most severe first, each with what to run."""
    rows = rows_of(alerts)
    if not rows:
        return []
    lines = [f"alerts: {len(rows)} in force"]
    for row in rows:
        since = f"  (since {row['since']})" if row.get("since") else ""
        lines.append(f"  {str(row.get('severity') or 'alert'):<8} {row.get('subject') or row.get('key')}{since}")
        if row.get("body"):
            lines.append(f"  {'':<8} {row['body']}")
    lines.append("")
    return lines


def format_status(data: dict[str, Any]) -> str:
    """Alerts in force, lanes with their newest readings, live closures, and running jobs."""
    lines: list[str] = format_alerts(data.get("alerts"))
    if "restricted_runs_24h" in data:
        lines.append(render.restricted_runs_text(data["restricted_runs_24h"]))
    lines.extend(render.provider_cap_text(row) for row in rows_of(data.get("provider_caps")))
    lanes = [dict(lane) for lane in rows_of(data.get("lanes"))]
    readings = [dict(row) for row in rows_of(data.get("readings"))]
    at = render.instant(data["now"]) if data.get("now") else datetime.now(timezone.utc)
    closures = rows_of(data.get("closures"))
    # D-STATUS-SRC1: the closures in force, by lane. With no daemon the store's
    # unreleased rows include ones that have ended.
    in_force: dict[str, list[dict[str, Any]]] = {}
    for closure in closures:
        if _closure_in_force(closure, at):
            in_force.setdefault(str(closure.get("lane_id")), []).append(closure)
    # `daemon.status` carries nonterminal jobs and live/quarantined attempts'
    # jobs; older daemons carry the whole ledger, so filter it here too. A turn job
    # is its conversation's (C-26.12): it is counted on its own line, never as
    # a running job.
    live = [row for row in rows_of(data.get("running") or data.get("jobs"))
            if row.get("state") not in TERMINAL_STATES]
    running = [row for row in live if row.get("kind") != "turn"]
    turns = [row for row in (rows_of(data.get("turns")) if "turns" in data else live)
             if row.get("kind") == "turn" and row.get("state") not in TERMINAL_STATES]
    by_lane: dict[str, list[dict[str, Any]]] = {}
    for reading in readings:
        by_lane.setdefault(str(reading.get("lane_id")), []).append(reading)
        reading["label"] = age_adjusted_label(reading.get("label"),
                                              reading.get("observed_at"), now=at)

    if not lanes:
        lines.append("no lanes enrolled — subfleet lanes enroll <credential>")
    else:
        lines.append(f"{'lane':<12} {'provider':<8} {'account':<28} {'owner':<6} "
                     f"{'flight':>6}  windows")
        for lane in lanes:
            marks = []
            lane["weekly_projections"] = render.weekly_projections(
                {**lane, "readings": by_lane.get(str(lane.get("lane_id")), [])}, now=at,
                samples=data.get("weekly_samples"))
            for reading in sorted(by_lane.get(str(lane.get("lane_id")), []),
                                  key=lambda r: str(r.get("window"))):
                label = reading.get("label")
                stale = " stale" if label == "stale-provider" else ""
                if label in {"provider", "stale-provider"}:
                    mark = f"{reading.get('window')} {_percent(reading.get('utilization'))}{stale}"
                    projection = lane["weekly_projections"].get(reading.get("scope", "account"))
                    if reading.get("window") == "seven_day" and projection is not None:
                        mark += " · " + render.projection_text(projection)
                    marks.append(mark)
                else:
                    marks.append(f"{reading.get('window')} {label}")
            flags = []
            if lane.get("desktop"):
                flags.append("desktop")
            if not lane.get("enabled", 1):
                flags.append("disabled")
            # C-10.6: no percentage for this lane, and the reason beside it.
            if lane.get("identity_status") in ("mismatch", "unverified"):
                flags.append(f"identity-{lane['identity_status']}")
            # D-ENV1: held, since every launch inherits its variable (a name, never a value).
            if lane.get("credential_kind") == "env" and refused_reference(lane.get("credential_ref")):
                flags.append(f"credential-refused={lane['credential_ref']}")
            # D-STATUS-SRC1: an operator's hold reads `held`, a provider's limit `limited`.
            verdict = lane_verdict({**lane, "closures": in_force.get(str(lane.get("lane_id")), [])})
            if verdict in ("held", "limited"):
                flags.append(verdict)
            lines.append(
                f"{str(lane.get('lane_id') or '-'):<12.12} "
                f"{str(lane.get('provider') or '-'):<8.8} "
                f"{str(lane.get('account_key') or '-'):<28.28} "
                f"{str(lane.get('owner') or '-'):<6.6} "
                f"{int(as_number(lane.get('in_flight')) or 0):>6}  "
                f"{' · '.join(marks) or 'no reading'}"
                + (f"  [{', '.join(flags)}]" if flags else "")
            )
    lines.extend(render.projection_totals(lanes))
    cards = data.get("claude_cards")
    if isinstance(cards, dict):
        # C-9.10: what each Claude account holds that can be lost.
        lines.append("")
        lines.extend(render.card_lines(cards, compact=True))
    if closures:
        lines.append("")
        lines.append("closures")
        for closure in closures:
            lane = next((row for row in lanes if row.get("lane_id") == closure.get("lane_id")), closure)
            lines.append("  " + render.closure_line(closure, home=render.lane_home(lane), readings=readings, now=at))
    holds = rows_of(data.get("task_holds"))
    if holds:
        # C-11.10: the operator's holds, each with the jobs it keeps waiting.
        lines.append("")
        lines.append("task holds")
        for hold in holds:
            # The hold's own count, over every job (C-17.4); a daemon older than the count
            # lists every nonterminal job, so counting its rows is the whole count too.
            waiting = hold.get("waiting")
            if not isinstance(waiting, int) or isinstance(waiting, bool):
                target = {task_holds.index_key(hold): hold}
                waiting = sum(1 for row in (*running, *turns) if row.get("wait_reason") == "task-held"
                              and task_holds.hold_for(row, target))
            lines.append("  " + render.task_hold_line({**hold, "waiting": waiting}))
    lines.append("")
    callers = rows_of(data.get("priority_callers"))
    lines.extend(render.bump_line(row) for row in rows_of(data.get("bumps")))
    if isinstance(data.get("disk"), dict):
        lines.append(render.disk_line(data["disk"]))
    if isinstance(data.get("ramp"), dict):
        lines.append(render.ramp_line(data["ramp"]))
    if isinstance(data.get("normal_qos"), dict):
        lines.append(render.normal_qos_line(data["normal_qos"]))
    if callers:
        lines.append("priority callers: " + ", ".join(
            f"{row['name']} ({row['session_id']})" if row.get("name") else str(row.get("session_id"))
            for row in callers))
    admission = data.get("admission")
    if isinstance(admission, dict) and admission.get("idle_for_s") is not None:
        # C-6.11: jobs are pending and admission has placed none of them.
        reasons = admission.get("reasons_text", admission.get("reasons"))
        reasons = reasons if isinstance(reasons, dict) else {}
        named = ", ".join(f"{render.admission_reason(reason)} x{count}" for reason, count in
                          sorted(reasons.items(), key=lambda item: (-int(as_number(item[1]) or 0), item[0])))
        open_lanes = admission.get("open_lanes")
        lines.append(f"admission: {admission.get('pending')} pending, none placed for "
                     f"{int(as_number(admission.get('idle_for_s')) or 0)} s; "
                     f"{len(open_lanes) if isinstance(open_lanes, list) else '?'} lanes open"
                     + (f"; {named}" if named else "") + " — subfleet why <job>")
    lines.append(f"running jobs: {len(running)}")
    if running:
        lines.append(format_runs(running, now=at))
    if turns:
        lines.append(f"conversation turns: {len(turns)} live — {PROG} runs --kind turn")
        lines.extend(f"  {row.get('job_id')}{label}"
                     for row in turns if (label := render.activity_text(row, now=at)))
    return "\n".join(lines)


def _closure_in_force(closure: dict[str, Any], at: datetime) -> bool:
    """Not released, and its end still ahead of `at` (an end that cannot be read is not)."""
    try:
        return not closure.get("released_at") and render.instant(closure["until_at"]) > at
    except (AttributeError, KeyError, TypeError, ValueError):
        return False


# --- daemon / offline plumbing ------------------------------------------------

def _root(args: argparse.Namespace) -> Path:
    return state_root()


def _client(args: argparse.Namespace, *, timeout: float | None = None) -> Client:
    root = _root(args)
    return Client(root) if timeout is None else Client(root, timeout=timeout)


def _offline(args: argparse.Namespace) -> Offline:
    return Offline(_root(args))


def _note_schema(store: Offline) -> None:
    """C-3.5: say so when the store was written by a newer subfleet."""
    if store.newer_schema:
        note(f"{PROG}: the store is at schema version {store.newer_schema}; this "
             f"CLI knows version {KNOWN_SCHEMA_VERSION} — some columns may be "
             f"missing from what is shown")


def _daemon_down(exc: Exception, because: Exception | None = None) -> int:
    """Exit 69, with the fix of whatever actually made the daemon unavailable.

    `because` is the daemon-side exception when `exc` is the offline reader's:
    "no daemon and no store" is still fixed at the daemon, and for a stopped
    one that is not `subfleet daemon start` (C-5.13).
    """
    fix = because.fix if isinstance(because, DaemonStopped) else None
    return fail(Exit.DAEMON_UNAVAILABLE, str(exc),
                fix or getattr(exc, "fix", START_DAEMON))


def _protocol_failure(exc: ProtocolError) -> int:
    """A malformed or unanswered response, with whatever fix it carries.

    `ProtocolError` has always had a `fix` slot; a daemon that holds the lock
    and answers nothing is the case that needed it (C-5.13).
    """
    return fail(exc.code, str(exc), getattr(exc, "fix", None))


def _note_offline_reason(exc: Exception) -> None:
    """Say why the offline read is happening when the daemon is there (C-5.13).

    An absent daemon is what offline mode is for and needs no prose; a daemon
    that holds the lock and is stopped is a condition the caller has to clear,
    so the diagnosis and its fix ride along with the offline banner.
    """
    if isinstance(exc, DaemonStopped):
        note(f"{PROG}: {exc}")
        note(f"  fix: {exc.fix}")


def _retirement_note(details: dict[str, Any]) -> str:
    if "archives" in details:
        return f"Several archives exist for this job ID: {', '.join(details['archives'])}."
    outcome = details["state"] or ""
    if details["rc"] is not None:
        outcome += f", rc={details['rc']}"
    suffix = f" ({outcome})" if outcome else ""
    if "archived_at" in details:
        return f"This job was retired by retention{suffix}. Its work was archived at {details['archived_at']}."
    return f"This job was retired by retention at {details['retired_at']}{suffix}. Its work is archived."


def _daemon_error(exc: DaemonError) -> int:
    if exc.code == Exit.INVALID_INPUT and f"'{protocol.POLICY_SANDBOX}' is not a valid Sandbox" in str(exc):
        # A daemon older than this CLI (d261): it reads no `policy` sandbox.
        return fail(Exit.DAEMON_UNAVAILABLE, "the daemon predates task-chosen sandboxes; it is older than this CLI",
                    RESTART_DAEMON)
    if exc.reason == "unknown-job" and exc.details:
        return fail(exc.code, str(exc), exc.fix, also=_retirement_note(exc.details), details=exc.details)
    return fail(exc.code, str(exc), exc.fix)


def _asdict(args_obj: Any) -> dict[str, Any]:
    from dataclasses import asdict as _dc_asdict
    return _dc_asdict(args_obj)


# --- status (C-17.1) ----------------------------------------------------------

def cmd_status(args: argparse.Namespace) -> int:
    """Lanes, readings, closures, and running jobs; from the store when down."""
    try:
        client = _client(args)
        data = client.call("daemon.status", {"activity": True})
        if "lanes" not in data:
            data = dict(data)
            data["lanes"] = (client.call("lanes", _asdict(protocol.LanesArgs()))
                             .get("lanes", []))
        if "readings" not in data:
            data["readings"] = client.call(
                "readings", _asdict(protocol.ReadingsArgs())).get("readings", [])
        if "running" not in data and "jobs" not in data:
            data["running"] = client.call(
                "list", _asdict(protocol.ListArgs(running=True, last=50)) | {"activity": True}
            ).get("jobs", [])
    except DaemonUnavailable as down:
        _note_offline_reason(down)
        store = _offline(args)
        try:
            data = store.status(activity=True)
        except OfflineUnavailable as exc:
            return _daemon_down(exc, down)
        _note_schema(store)
    except DaemonError as exc:
        return _daemon_error(exc)
    except ProtocolError as exc:
        return _protocol_failure(exc)
    if args.json:
        emit(data)
        return int(Exit.OK)
    if data.get("offline"):
        note(f"{PROG} status: offline — read from the store; "
             f"readings are as of the last daemon write")
    out(format_status(data))
    return int(Exit.OK)


# --- native lane picker (plan amendment 1) -----------------------------------

def cmd_pick(args: argparse.Namespace) -> int:
    """Permanent v1 path/email output; routing evidence and authority are v2's."""
    try:
        data = _client(args).call("pick", {"family": args.family, "model": args.model,
            "exclusions": args.exclude, "min_headroom": args.min_headroom})
    except DaemonUnavailable as exc:
        return _daemon_down(exc)
    except DaemonError as exc:
        return _daemon_error(exc)
    except ProtocolError as exc:
        return _protocol_failure(exc)
    if args.json:
        emit({**data, "ranked": data["ranked"] if args.all else data["ranked"][:1]})
    elif data.get("best"):
        out(data["best"])
        note(f"{PROG} pick: advisory only; no lane slot is reserved")
        for lane in data["ranked"] if args.all else data["ranked"][:1]:
            note(f"  {lane['lane_id']}: {_format_ranking_usage(lane)}")
        if args.all:
            key = "home" if args.family == "codex" else "email"
            for lane in data["ranked"][1:]:
                note(f"  next: {lane[key]}")
    else:
        # Older daemons supplied a scheduling deadline with no usage source.
        reset, source = data.get("earliest_reset"), data.get("earliest_reset_clock_source")
        clock = f"earliest reset {reset} ({source} clock)" if reset and source else "no reset is known"
        note(f"{PROG} pick: no dispatchable {args.family} lane ({clock})")
        note("  use --model MODEL for exact scope, or subfleet run for supervised admission")
    if not args.json:
        for lane in data.get("excluded", ()):
            if lane.get("closures"):
                note(f"  {lane['lane_id']}: {lane['reason_text']}")
    if not args.json and (args.no_handicap or args.handicap != 10):
        note(f"{PROG} pick: legacy handicap flags do not override desktop protection")
    # V1's picker has its own permanent boolean shell contract (unlike run).
    return 0 if data.get("best") else 1


def cmd_api_lane_check(args: argparse.Namespace) -> int:
    """Private PATH-shim contract: silent success; known API-key homes return 7."""
    from .adapters.codex import api_key_login
    if not api_key_login(args.home):
        return int(Exit.OK)
    message = f"{Path(args.home).expanduser()} is an OpenAI API-key login; v2 lanes use subscriptions only"
    if os.environ.get("SUBFLEET_ALLOW_API_LANE") == "1":
        message += "; the legacy SUBFLEET_ALLOW_API_LANE override is not supported"
    return fail(Exit.REFUSED, message, "log this lane into a ChatGPT subscription account")


# --- run (C-17.2, C-17.6) -----------------------------------------------------

def _apply_deprecations(args: argparse.Namespace) -> None:
    """Accept v1 spellings with a stderr note (C-17.2)."""
    legacy = getattr(args, "t", None)
    if legacy:
        note(f"{PROG} run: -t {legacy} is deprecated; use --task/--tier "
             f"(accepted through milestone 8)")
        if legacy in LEGACY_MODEL_CLASSES and args.m is None:
            args.m = LEGACY_MODEL_CLASSES[legacy]
        elif legacy in LEGACY_TASK_CLASSES and not args.task:
            args.task = LEGACY_TASK_CLASSES[legacy]
            args.tier = args.tier or "standard"
    if getattr(args, "overflow", False):
        note(f"{PROG} run: --overflow is deprecated and ignored; the daemon "
             f"walks the chain upward on its own")
    args.m = _normalize_pin(args.m, "run")


def _normalize_pin(pin: str | None, verb: str) -> str | None:
    """Apply only the CLI's legacy aliases. The daemon checks even an empty pin."""
    if pin in RETIRED_MODELS:
        replacement = RETIRED_MODELS[pin]
        note(f"{PROG} {verb}: -m {pin} is retired; using {replacement}")
        return replacement
    return pin


INBOX_KEEP_S = 7 * 24 * 3600


def stage_prompt(text: str, request_id: str, root: Path) -> Path:
    """Write inline prompt text where the daemon can read it.

    `submit` carries a path, not bytes (C-16.2), so prompt text typed on the
    command line is staged inside the state root (C-2.1) and the daemon copies
    it to the job's own `prompt.md` (C-2.3). Stale stagings are pruned here
    because nothing else owns this directory.
    """
    inbox = root / "inbox"
    inbox.mkdir(parents=True, exist_ok=True)
    os.chmod(inbox, 0o700)
    cutoff = time.time() - INBOX_KEEP_S
    for stale in inbox.glob("*.md"):
        try:
            if stale.stat().st_mtime < cutoff:
                stale.unlink()
        except OSError:
            pass
    # A caller may submit the same request id concurrently (C-6.2), including
    # with a different payload. Each submission needs its own immutable input
    # until the daemon has read it and compared the digest. Reusing a filename
    # here can silently replace the first submission's prompt before that read.
    # The digest is only a private filename prefix, never the caller's path.
    digest = hashlib.sha256(request_id.encode("utf-8")).hexdigest()[:32]
    handle, filename = tempfile.mkstemp(prefix=f"{digest}-", suffix=".md", dir=inbox)
    path = Path(filename)
    with os.fdopen(handle, "w", encoding="utf-8") as stream:
        stream.write(text if text.endswith("\n") else text + "\n")
        stream.flush()
        os.fsync(stream.fileno())
    return path


def _inline_prompt(text: str, verb: str) -> tuple[str | None, int | None]:
    """C-17.2: inline prompt text, where `-` stands for standard input.

    Ten reviews once ran with a lone dash as their whole prompt, because `-`
    was taken as the text and the file on stdin was never read.
    """
    if text == "-":
        message, reason = _stdin_message(wait_s=PROMPT_STDIN_WAIT_S, whole=True)
        if message is None:
            return None, fail(Exit.INVALID_INPUT, f"{verb}: cannot read the prompt: {reason}",
                              "pass the prompt as a UTF-8 file with -p PROMPTFILE" if verb == "run" else None)
        text = message
    if not text.strip():
        return None, fail(Exit.INVALID_INPUT, f"{verb}: the prompt is empty",
                          "pass the prompt as a file with -p PROMPTFILE" if verb == "run" else None)
    return text, None


def _prompt_path(args: argparse.Namespace, request_id: str,
                 root: Path) -> tuple[str | None, int | None]:
    """The prompt file to send, staging inline text when there is no `-p`."""
    if args.p:
        path = Path(args.p).expanduser()
        try:
            with open(path, "rb") as stream:
                # A pipe's bytes are gone once read, so only a regular file is looked into.
                blank = os.path.samefile(path, os.devnull) or (
                    stat.S_ISREG(os.fstat(stream.fileno()).st_mode)
                    and not any(line.decode("utf-8", "replace").strip() for line in stream))
        except OSError as exc:
            return None, fail(Exit.INVALID_INPUT, f"run: cannot read prompt file: {exc}")
        if blank:
            return None, fail(Exit.INVALID_INPUT, f"run: the prompt file is empty: {path}",
                              "pass a file that holds the prompt with -p PROMPTFILE")
        return str(path.resolve()), None
    if args.prompt is None:
        return None, fail(Exit.INVALID_INPUT,
                          "run: one of -p PROMPTFILE or PROMPT_TEXT is required")
    text, error = _inline_prompt(args.prompt, "run")
    if error is not None:
        return None, error
    try:
        return str(stage_prompt(text, request_id, root)), None
    except OSError as exc:
        return None, fail(Exit.OPERATIONAL, f"run: cannot stage the prompt: {exc}")


def _validate_run(args: argparse.Namespace) -> tuple[str | None, int | None]:
    """Client-side admission checks that never need a daemon (C-6.1, C-6.5)."""
    peak = getattr(args, "disk_gb", None)
    if peak is not None and not valid_disk_gb(peak):
        return None, fail(Exit.INVALID_INPUT, "run: --disk-gb must be a positive finite number within the disk limit")
    review_fields = getattr(args, "subject", None) is not None or getattr(args, "round", None) is not None
    if review_fields and args.task != "review":
        return None, fail(Exit.INVALID_INPUT, "run: --subject and --round require --task review")
    if getattr(args, "round", None) is not None and getattr(args, "subject", None) is None:
        return None, fail(Exit.INVALID_INPUT, "run: --round requires --subject")
    if getattr(args, "round", None) is not None and args.round < 1:
        return None, fail(Exit.INVALID_INPUT, "run: --round must be at least 1")
    if args.task and not args.tier:
        return None, fail(Exit.INVALID_INPUT, "run: --tier is required with --task")
    if args.tier and not args.task:
        return None, fail(Exit.INVALID_INPUT, "run: --tier requires --task")
    if not (args.task or args.m is not None or args.a or args.H):
        return None, fail(Exit.INVALID_INPUT,
                          "run: name the work or pin the lane",
                          "--task <task> --tier <tier>, or -m <model>, or -a/-H")
    if getattr(args, "isolated_review", False):
        from .gate.cli import MANAGED
        # C-12.12: the daemon checks explicit full-access requests against
        # policy before applying the isolation restriction.
        if args.s not in ("read-only", FULL_ACCESS) or not args.review_root:
            return None, fail(Exit.REFUSED, "run -I requires -s read-only and -D REVIEW_ROOT (C-23.2)")
        for key in MANAGED:
            if key in os.environ:
                return None, fail(Exit.REFUSED, f"isolated review inherits {key} (C-23.3)", "review the managed policy before retrying")
    mcp = getattr(args, "mcp", None) or []
    if mcp:
        from .adapters.claude_mcp import validate_names
        try:
            validate_names(mcp)
        except ValueError as exc:
            return None, fail(Exit.INVALID_INPUT, f"run --mcp: {exc}")
        if args.s == "read-only" or getattr(args, "isolated_review", False):
            return None, fail(Exit.REFUSED, "run --mcp: a read-only job starts no MCP servers (C-12.9)",
                              "pass -s workspace-write for a job that needs them, or drop --mcp")
        if args.H:
            return None, fail(Exit.REFUSED, "run --mcp: only a Claude launch starts MCP servers, and -H pins "
                                            "a Codex lane (C-12.9)", "pin a Claude lane with -a, or drop --mcp")
    from .folders import one_line                     # D-REVIEW-CWD1: a path in a message stays on one line
    try:
        resolved = Path(args.C).expanduser().resolve()
    except (OSError, RuntimeError, ValueError) as exc:     # RuntimeError: `~name` with no such account; a loop, on Python 3.12
        return None, fail(Exit.INVALID_INPUT, f"run: -C {one_line(args.C)}: {exc}")
    if not resolved.is_dir():
        return None, fail(Exit.INVALID_INPUT, f"run: -C {resolved} is not a directory")
    if getattr(args, "isolated_review", False):
        # D-REVIEW-CWD1: the daemon refuses these too, naming no folder; here, before
        # connecting, each broad place is named, on one line. -D resolves as
        # `_prepare_submit` sends it; whether it exists is the daemon's check.
        from .adapters.isolation import broad_places
        try:
            root = Path(args.review_root).expanduser().resolve()
        except (OSError, RuntimeError, ValueError) as exc:
            return None, fail(Exit.INVALID_INPUT, f"run: -D {one_line(args.review_root)}: {exc}")
        found = broad_places(root, resolved)
        if found:
            places = {"isolated-review-root": f"-D {one_line(root)}", "isolated-review-cwd": f"-C {one_line(resolved)}"}
            return None, fail(Exit.REFUSED, "run -I: " + "; ".join(f"{exc} ({places[exc.reason]})" for exc in found)
                              + " (D-REVIEW-CWD1)",
                              "; ".join(exc.fix + (" (-C defaults to the current folder)"
                                                   if exc.reason == "isolated-review-cwd" else "") for exc in found))
    parts = resolved.parts
    if not args.allow_tmp and (parts[:2] == ("/", "tmp") or parts[:3] == ("/", "private", "tmp")):
        return None, fail(Exit.REFUSED,
                          f"run: a workdir under /tmp is refused: {resolved} (C-2.4)",
                          "pass --allow-tmp, or use a directory under $HOME")
    if args.o:
        parent = Path(args.o).expanduser().absolute().parent
        if not parent.is_dir():
            return None, fail(Exit.INVALID_INPUT,
                              f"run: -o directory does not exist: {parent}")
    return str(resolved), None


def _hint_paths(root: Path, job_id: str, out_path: str | None,
                result: dict[str, Any]) -> tuple[str, str]:
    """Where the deliverable and the lane log will be (C-2.3)."""
    job_dir = root / "jobs" / job_id
    deliverable = (result.get("out_path") or out_path
                   or str(job_dir / "a1" / "deliverable.md"))
    log = result.get("log_path") or str(job_dir / "a1" / "lane.log")
    return str(deliverable), str(log)


def _prepare_submit(args: argparse.Namespace,
                    batch: dict[str, Any] | None = None) -> tuple[protocol.SubmitArgs | None, int | None]:
    """Everything `run` checks and builds before it talks to the daemon."""
    # Check before legacy task flags can supply a model: this authorization
    # requires the operator to name both the lane and the model explicitly.
    reserve_reason = args.unmeasured_reserve_reason
    if reserve_reason is not None:
        if args.m is None or not (args.a or args.H):
            return None, fail(Exit.INVALID_INPUT,
                              "run: --allow-unmeasured-reserve requires explicit -m and -a/-H")
        if not reserve_reason.strip() or len(reserve_reason) > 2000:
            return None, fail(Exit.INVALID_INPUT,
                              "run: --allow-unmeasured-reserve requires a nonblank reason of at most 2000 characters")
    _apply_deprecations(args)
    try:
        family = _review_caller_family(args.task, getattr(args, "caller_family", None))
    except ValueError as exc:
        return None, fail(Exit.INVALID_INPUT, f"run: {exc}")
    except ProtocolError as exc:
        return None, _protocol_failure(exc)
    marker = inside_subfleet_job() if getattr(args, "allow_same_family", False) else None
    if marker or getattr(args, "allow_same_family", False) and getattr(args, "parent", None):
        # Check the marker or explicit parent before any submission goes out (C-6.23).
        message, fix = refusals.HANDLER_MESSAGES["same-family-consent"]
        return None, fail(Exit.REFUSED, f"same-family-consent: {message} ({marker or '--parent'} is set)", fix)
    workdir, error = _validate_run(args)
    if error is not None:
        return None, error
    request_id = args.request_id or str(uuid.uuid4())
    root = _root(args)
    prompt_path, error = _prompt_path(args, request_id, root)
    if error is not None:
        return None, error
    # No -s: the daemon applies the policy's permissions for the task (d261),
    # so a build job writes and a review reads without the caller remembering.
    sandbox = args.s or protocol.POLICY_SANDBOX
    return protocol.SubmitArgs(
        request_id=request_id,
        kind="dispatch",
        workdir=workdir,
        prompt_path=prompt_path,
        sandbox=sandbox,
        needs_shell=getattr(args, "needs_shell", None),
        provider_qos=getattr(args, "qos", None),
        waiting_session=getattr(args, "for_session", None),
        disk_gb=getattr(args, "disk_gb", None),
        task=args.task,
        tier=args.tier,
        pinned_model=args.m,
        pinned_lane=args.a or args.H,
        pinned_provider="claude" if args.a else "codex" if args.H else None,
        unmeasured_reserve_reason=reserve_reason,
        out_path=str(Path(args.o).expanduser().absolute()) if args.o else None,
        push_branch=getattr(args, "push_branch", None),
        name=args.name,
        exclusions=list(args.exclude or []),
        allow_desktop=bool(args.allow_desktop),
        allow_tmp=bool(args.allow_tmp),
        in_place=bool(args.in_place),
        independent=bool(args.independent),
        parent_job_id=args.parent or os.environ.get("SUBFLEET_TURN_JOB"),
        caller_session=session_id(family=family),
        caller_session_kind=session_kind(family=family),
        caller_family=family,
        allow_same_family=bool(getattr(args, "allow_same_family", False)),
        review_subject=getattr(args, "subject", None),
        review_round=getattr(args, "round", None),
        caller_pid=caller_pid(family=family),
        no_preamble=bool(args.no_preamble),
        dry_run=bool(args.dry_run or args.why),
        isolated_review=bool(getattr(args, "isolated_review", False)),
        review_root=str(Path(args.review_root).expanduser().resolve()) if getattr(args, "review_root", None) else None,
        mcp_servers=list(getattr(args, "mcp", None) or []),
        batch=batch,
    ), None


def _asking_again(verb: str, what: str) -> Callable[[ResponseLost], None]:
    """C-16.3: say on stderr why an idempotent request is about to be sent again."""
    def report(exc: ResponseLost) -> None:
        note(f"{PROG} {verb}: no answer from the daemon ({exc}); {what}")
    return report


def _resubmitting(verb: str, request_id: str) -> Callable[[ResponseLost], None]:
    return _asking_again(verb, f"sending the same submission again under request id "
                               f"{request_id}, which never creates a second job (C-6.2)")


def _submitted(result: dict[str, Any], *, minted: bool) -> tuple[bool, str]:
    """(created, note) for a submit answer, however it was learned (C-16.3).

    `created` is this invocation's view. A request id the CLI minted belongs to
    this invocation alone, so a job carrying it is this invocation's own, even
    when only the re-send's `created: false` reports it.
    """
    answered = bool(result.get("created", True))
    if not result.get("requeried"):
        return answered, "" if answered else " (existing job for this request id)"
    if result.get("refused"):
        return True, (" (found by its request id after the re-sent submission was "
                      f"refused: {result['refused']})")
    if result.get("busy"):
        return True, (" (found by its request id; the re-sent submission met a busy "
                      "daemon and was not read)")
    if answered:
        return True, " (created by the re-sent submission; the first went unanswered)"
    if minted:
        return True, " (acknowledged on re-query: the first, unanswered submission created it)"
    return False, " (acknowledged on re-query: an existing job for this request id)"


def _look_command(request_id: str) -> str:
    """C-16.3: the lookup that finds a job by its request id, whoever its caller is.

    Not `runs --mine`: a revive or handoff records the session it continues as
    the caller, not the session that ran the command.
    """
    return f"{PROG} runs --request-id {shlex.quote(request_id)} --json"


def _submit_unknown(verb: str, exc: OutcomeUnknown, request_id: str, *,
                    supplied: bool, rebuilds: bool = False) -> int:
    """C-16.3, C-17.3: a submission whose outcome could not be learned is exit 1.

    Never "not submitted": the daemon may have committed it. Stdout carries no
    job id, because none is known; stderr names the request id and the command
    that settles the question without risking a second job. `rebuilds` is for a
    verb whose payload is rebuilt on every run (a handoff's brief comes from a
    transcript that keeps growing), where the lookup, not a re-run, settles it.
    """
    note(f"{PROG} {verb}: outcome unknown: the daemon may have created the job, and no "
         f"answer says whether it did ({'; then '.join(exc.reasons)})")
    note(f"  request id: {request_id}")
    if rebuilds:
        note(f"  settle it: {_look_command(request_id)}")
        note(f"  a re-run with --request-id {shlex.quote(request_id)} rebuilds the payload, "
             f"so it may be refused as a different payload; that refusal names the job "
             f"(C-6.2) and never creates a second one")
        return int(Exit.OPERATIONAL)
    if supplied:
        note("  settle it: re-run this command; its --request-id never creates a second "
             "job (C-6.2)")
    else:
        note(f"  settle it: re-run this command with --request-id {shlex.quote(request_id)}; one "
             f"request id never creates a second job (C-6.2)")
    note(f"  or look: {_look_command(request_id)}")
    return int(Exit.OPERATIONAL)


def _report_run_submission(args: argparse.Namespace, submit: protocol.SubmitArgs, result: dict[str, Any],
                           job_id: str, root: Path, *, minted: bool) -> bool:
    """Print the accepted submission and return whether the caller will wait inline."""
    request_id = submit.request_id
    mode, reason = launch_mode(args)
    wait_inline = bool(args.attach) or mode == "sync"
    deliverable, log = _hint_paths(root, job_id, submit.out_path, result)
    created, acknowledged = _submitted(result, minted=minted)
    sandbox, worktree = result.get("sandbox"), result.get("worktree")

    if args.json:
        emit({
            "job_id": job_id, "run_id": job_id, "request_id": request_id,
            "created": created, "outcome": "created" if created else "existing",
            "requeried": bool(result.get("requeried")),
            "state": result.get("state"), "model": result.get("model"),
            "lane": result.get("lane") or result.get("lane_id"),
            "detached": mode == "detached", "wait_inline": wait_inline,
            "reason": reason, "out": deliverable, "log": log,
            "sandbox": sandbox, "worktree": worktree,
        })
        return wait_inline

    out(job_id)
    note(f"{PROG} run: dispatched job={job_id} request={request_id}"
         + acknowledged + f" ({mode} — {reason})")
    note(f"  out: {deliverable}")
    note(f"  log: {log}")
    if sandbox:
        scope = {
            FULL_ACCESS: " (Codex can write anywhere the OS user can and access the network and local sockets)",
            Sandbox.WORKSPACE_WRITE.value: " (Codex writes within the workspace and permitted writable roots)",
            Sandbox.READ_ONLY.value: " (the job cannot write)",
        }.get(sandbox, "")
        note(f"  sandbox: {sandbox}{scope}")
    if worktree:
        snapshot = "a copy of this repository's HEAD, without uncommitted files"
        if sandbox == FULL_ACCESS:
            note(f"  starts in {worktree} ({snapshot})")
        else:
            note(f"  writes in {worktree} ({snapshot}); --in-place writes here, -s read-only writes nowhere")
    if wait_inline:
        note(f"  waiting inline; if this session restarts: {PROG} wait {job_id}")
    else:
        note(f"  done → {PROG} wait {job_id}   (blocks; ok under run_in_background)")
    note(f"  status: {PROG} runs --mine · details: {PROG} runs show {job_id}"
         f" · cancel: {PROG} kill {job_id}")
    return wait_inline


def cmd_run(args: argparse.Namespace) -> int:
    if getattr(args, "batch", None):
        return cmd_run_batch(args)
    submit, error = _prepare_submit(args)
    if error is not None:
        return error
    request_id, root = submit.request_id, _root(args)
    minted = not args.request_id
    try:
        client = _client(args)
        _require_review_capability(client, submit)
        if submit.push_branch is not None:
            refused = _push_unsupported(client, "run")
            if refused is not None:
                return refused
        if submit.dry_run:
            # Explains a placement and creates nothing, so there is nothing to settle.
            result = client.call("submit", _asdict(submit), request_id=request_id)
        else:
            result = client.call_settled("submit", _asdict(submit), request_id=request_id,
                                         minted=minted,
                                         on_lost=_resubmitting("run", request_id))
    except OutcomeUnknown as exc:
        if args.json:
            emit({"job_id": None, "request_id": request_id, "outcome": "unknown",
                  "error": str(exc)})
        return _submit_unknown("run", exc, request_id, supplied=not minted)
    except DaemonUnavailable as exc:
        return _daemon_down(exc)
    except DaemonError as exc:
        return _daemon_error(exc)
    except ProtocolError as exc:
        return _protocol_failure(exc)

    return _run_result(args, submit, result, root, minted=minted)


def _run_result(args: argparse.Namespace, submit: protocol.SubmitArgs, result: dict[str, Any],
                root: Path, *, minted: bool) -> int:
    request_id = submit.request_id
    if submit.dry_run:
        decision = result.get("decision", result)
        if args.json:
            emit(result)
        elif args.why:
            out(json.dumps(decision, indent=1, sort_keys=True, default=str))
        else:
            out(_format_decision(decision))
        return int(Exit.OK)

    job_id = result.get("job_id") or result.get("id") or ""
    if not job_id:
        return fail(Exit.OPERATIONAL, "run: the daemon returned no job id")
    wait_inline = _report_run_submission(args, submit, result, job_id, root, minted=minted)

    if not wait_inline:
        if args.json and args.no_wait_queue and result.get("state") == JobState.QUEUED.value:
            return int(Exit.QUEUED)
        return int(Exit.OK)
    if _json_errors.get() is not None:
        _json_errors.set({"stage": "wait", "job_id": job_id, "request_id": request_id})
    return wait_jobs(args, [job_id], timeout=None, quiet=args.json, reached=True)


# --- run --batch (C-17.7) ------------------------------------------------------

#: manifest key -> (the `run` option it stands for, its kind). A manifest says
#: nothing `run` cannot: each entry becomes the argument set of one `run`.
BATCH_KEYS: dict[str, tuple[str, str]] = {
    "task": ("task", "str"), "tier": ("tier", "str"), "model": ("m", "str"),
    "account": ("a", "str"), "codex_home": ("H", "path"), "workdir": ("C", "path"),
    "prompt": ("p", "path"), "prompt_text": ("prompt", "str"), "out": ("o", "path"),
    "name": ("name", "str"), "sandbox": ("s", "str"), "exclude": ("exclude", "list"),
    "allow_desktop": ("allow_desktop", "bool"), "allow_tmp": ("allow_tmp", "bool"),
    "in_place": ("in_place", "bool"), "independent": ("independent", "bool"),
    "parent": ("parent", "str"), "no_preamble": ("no_preamble", "bool"),
    "allow_unmeasured_reserve": ("unmeasured_reserve_reason", "str"),
    "mcp": ("mcp", "list"),
    "push_branch": ("push_branch", "str"),
    "needs_shell": ("needs_shell", "bool"),
    "qos": ("qos", "str"),
    "for_session": ("for_session", "str"),
    "disk_gb": ("disk_gb", "number"),
}
BATCH_CHOICES = {"task": TASK_CHOICES, "tier": TIER_CHOICES,
                 "sandbox": SANDBOX_CHOICES, "qos": protocol.PROVIDER_QOS_REQUESTS}
BATCH_MAX = 256
# Match Daemon.submit's waiting_session check for fresh dispatches (C-6.28).
_BATCH_SESSION = re.compile(r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}")


class BatchError(ValueError):
    """The manifest cannot be read as a list of `run` invocations."""


def _batch_values(where: str, table: Any, base: Path) -> dict[str, Any]:
    if not isinstance(table, dict):
        raise BatchError(f"{where} must be a table of run options")
    values: dict[str, Any] = {}
    for key, value in table.items():
        if key not in BATCH_KEYS:
            raise BatchError(f"{where}: unknown key {key!r}; known keys: {', '.join(sorted(BATCH_KEYS))}")
        attr, kind = BATCH_KEYS[key]
        if kind == "bool":
            if not isinstance(value, bool):
                raise BatchError(f"{where}: {key} must be true or false")
        elif kind == "number":
            if not valid_disk_gb(value):
                raise BatchError(f"{where}: {key} must be a positive finite number within the disk limit")
        elif kind == "list":
            if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
                raise BatchError(f"{where}: {key} must be a list of strings")
        elif not isinstance(value, str) or (not value and key != "model"):
            raise BatchError(f"{where}: {key} must be a non-empty string")
        if key in BATCH_CHOICES and value not in BATCH_CHOICES[key]:
            raise BatchError(f"{where}: {key} must be one of {', '.join(BATCH_CHOICES[key])}")
        if kind == "path":
            # Relative to the manifest, so a folder of briefs can be moved whole.
            try:
                path = Path(value).expanduser()
                value = str(path if path.is_absolute() else (base / path).resolve())
            except (OSError, RuntimeError, ValueError) as exc:
                raise BatchError(f"{where}: {key}: {exc}") from exc
        values[attr] = value
    return values


def load_batch(path: str | Path) -> tuple[str, dict[str, Any], list[dict[str, Any]]]:
    """(label, defaults, entries) from a TOML or JSON manifest, as `run` attributes.

    TOML for `.toml`, JSON otherwise: both are in the standard library, and the
    package takes no dependencies. Shape: an optional `label`, an optional
    `defaults` table, and `jobs`, a list of tables. A bare JSON list is `jobs`.
    """
    try:
        source = Path(path).expanduser()
        raw = source.read_bytes()
    except (OSError, RuntimeError, ValueError) as exc:
        raise BatchError(f"cannot read {path}: {exc}") from exc
    try:
        if source.suffix.lower() == ".toml":
            import tomllib
            document: Any = tomllib.loads(raw.decode("utf-8"))
        else:
            document = json.loads(raw)
    except (ValueError, UnicodeDecodeError) as exc:
        raise BatchError(f"{source.name} is not valid {'TOML' if source.suffix.lower() == '.toml' else 'JSON'}: {exc}") from exc
    if isinstance(document, list):
        document = {"jobs": document}
    if not isinstance(document, dict):
        raise BatchError("the manifest must be a table with a `jobs` list")
    unknown = set(document) - {"label", "defaults", "jobs"}
    if unknown:
        raise BatchError(f"unknown top-level key {sorted(unknown)[0]!r}; expected label, defaults, jobs")
    label = document.get("label", source.stem)
    if not isinstance(label, str) or not 1 <= len(label) <= 80:
        raise BatchError("label must contain 1 to 80 characters")
    jobs = document.get("jobs")
    if not isinstance(jobs, list) or not jobs:
        raise BatchError("`jobs` must be a non-empty list of tables")
    if len(jobs) > BATCH_MAX:
        raise BatchError(f"`jobs` has {len(jobs)} entries; the limit is {BATCH_MAX}")
    base = source.resolve().parent
    defaults = _batch_values("defaults", document.get("defaults", {}), base)
    return label, defaults, [_batch_values(f"jobs[{n}]", job, base) for n, job in enumerate(jobs, 1)]


def _batch_refusal(exc: DaemonError) -> dict[str, Any]:
    row = dict(job_id=None, outcome="refused", rc=int(exc.code), error=str(exc), fix=exc.fix)
    if exc.reason == "unknown-job" and exc.details:
        row["details"] = exc.details
    return row


def _batch_options(args: argparse.Namespace) -> tuple[str, list[dict[str, Any]]]:
    """Check the effective options for every job before staging any prompts."""
    label, defaults, entries = load_batch(args.batch)
    if defaults.get("p") and defaults.get("prompt"):
        raise BatchError("defaults may name prompt or prompt_text, not both")
    merged = []
    for index, entry in enumerate(entries, 1):
        # entry, then the manifest's defaults, then this command line's own flags
        options = {**vars(args), **defaults, **entry}
        job = f"jobs[{index}]"
        if options.get("m") == "":
            where = "defaults" if "m" in defaults and "m" not in entry else job
            message, _ = refusals.render("unknown-pinned-model", {"pin": ""})
            raise BatchError(f"{where}: {message}")
        waiting = options.get("for_session")
        if waiting is not None and not _BATCH_SESSION.fullmatch(waiting):
            where = "defaults" if "for_session" in defaults and "for_session" not in entry else job
            raise BatchError(f"{where}: for_session must be a canonical Claude Code session UUID")
        if (entry.get("p") and entry.get("prompt")) or not (options.get("p") or options.get("prompt")):
            raise BatchError(f"{job} needs exactly one of prompt or prompt_text")
        if not entry.get("p") and options.get("prompt") and options["prompt"].strip() in ("", "-"):
            raise BatchError(f"{job}: prompt_text holds no prompt; stdin is not read for a batch, "
                             "so name a file with prompt")
        if entry.get("prompt"):
            options["p"] = None
        elif entry.get("p"):
            options["prompt"] = None
        merged.append(options)
    return label, merged


def cmd_run_batch(args: argparse.Namespace) -> int:
    """C-17.7: several `run`s from one manifest, in one call, labelled as one batch.

    Every entry is validated before anything is submitted. After that the
    entries are independent: one refusal does not stop the rest, because a
    caller handing off K threads wants the K-1 that can run to run. An entry
    whose answer is still lost after its re-send (C-16.3) does stop them: its
    outcome is unknown, the daemon is not answering, and every entry after it
    is reported "not sent", with the command that settles the whole batch.
    """
    if args.p or args.prompt is not None:
        return fail(Exit.INVALID_INPUT, "run --batch: prompts come from the manifest, not -p or PROMPT_TEXT")
    if args.dry_run or args.why:
        return fail(Exit.INVALID_INPUT, "run --batch: --dry-run and --why explain one job; run them per entry")
    try:
        label, entries = _batch_options(args)
    except BatchError as exc:
        return fail(Exit.INVALID_INPUT, f"run --batch: {exc}")
    batch_id = args.request_id or str(uuid.uuid4())
    if len(f"{batch_id}-{len(entries)}") > REQUEST_ID_MAX:
        return fail(Exit.INVALID_INPUT,
                    f"run --batch: entry request ids are {batch_id}-<n>, and {batch_id}-{len(entries)} "
                    f"would exceed {REQUEST_ID_MAX} characters (C-1.5)",
                    "pass a shorter --request-id")
    prepared: list[tuple[str, protocol.SubmitArgs]] = []
    for index, options in enumerate(entries, 1):
        options["name"] = options.get("name") or (
            Path(options["p"]).stem if options.get("p")
            else f"{re.sub(r'[^A-Za-z0-9._-]+', '-', label).strip('-') or 'batch'}-{index}")
        # Entry n is always <batch id>-<n>, so every batch is repeatable: the
        # manifest submitted again with --request-id <batch id>, after a partial
        # failure or an answer that never came, adds nothing twice (C-6.2,
        # C-16.3). Without --request-id the batch id is fresh, and so are the
        # entry ids; they used to be unrelated UUIDs, which no re-run could name
        # (incident: 2026-09-24, see C-17.7).
        options["request_id"] = f"{batch_id}-{index}"
        options["batch"] = None
        meta = {"id": batch_id, "label": label, "index": index, "size": len(entries)}
        submit, error = _prepare_submit(argparse.Namespace(**options), meta)
        if error is not None:
            note(f"{PROG} run --batch: jobs[{index}] ({options['name']}) is invalid; nothing was submitted")
            return error
        prepared.append((options["name"], submit))

    client, root = _client(args), _root(args)
    try:
        _require_review_capability(client, *(submit for _, submit in prepared))
        if any(submit.push_branch is not None for _, submit in prepared):
            refused = _push_unsupported(client, "run --batch")
            if refused is not None:
                return refused
    except DaemonUnavailable as exc:
        return _daemon_down(exc)
    except DaemonError as exc:
        return _daemon_error(exc)
    except ProtocolError as exc:
        return _protocol_failure(exc)

    def replies():
        # Only advance when the previous answer permits sending another entry.
        for _, submit in prepared:
            index = submit.batch["index"]
            try:
                result = client.call_settled("submit", _asdict(submit), request_id=submit.request_id,
                                             minted=not args.request_id,
                                             on_lost=_resubmitting(f"run --batch: jobs[{index}]",
                                                                   submit.request_id))
            except (DaemonUnavailable, DaemonError, ProtocolError) as exc:
                yield exc
            else:
                yield result

    return _report_batch(args, prepared, replies(), root=root, label=label, batch_id=batch_id)


def _report_batch(args: argparse.Namespace, prepared: list[tuple[str, protocol.SubmitArgs]],
                  replies: Iterator[dict | DaemonError | DaemonUnavailable | ProtocolError], *,
                  root: Path, label: str, batch_id: str) -> int:
    """C-17.7: consume settled replies until one stops the batch, then report every entry."""
    minted = not args.request_id
    # C-17.7: the same manifest under the same batch id sends every entry again,
    # and an entry the daemon already holds comes back as its job (C-6.2).
    rerun = (f"{PROG} run --batch {shlex.quote(str(Path(args.batch).expanduser().resolve()))} "
             f"--request-id {shlex.quote(batch_id)}")
    rows: list[dict[str, Any]] = []
    notes: dict[int, str] = {}           # how each entry's answer was learned (C-16.3)
    worst = int(Exit.OK)
    gone: DaemonUnavailable | None = None
    stopped: tuple[str, int] | None = None   # why nothing more is sent, and its rc
    for name, submit in prepared:
        index = submit.batch["index"]
        row: dict[str, Any] = {"batch": batch_id, "label": label, "index": index, "name": name,
                               "workdir": submit.workdir, "request_id": submit.request_id}
        rows.append(row)
        if stopped:
            row.update(job_id=None, outcome="not-sent", rc=stopped[1], error=stopped[0], fix=rerun)
            continue
        result = next(replies)
        if isinstance(result, OutcomeUnknown):
            # C-16.3: the daemon may hold this entry. A daemon that answered
            # neither the submission nor its re-send is not answering, so the
            # batch sends nothing more; the re-run settles all of it.
            row.update(job_id=None, outcome="unknown", rc=int(Exit.OPERATIONAL), error=str(result),
                       fix=rerun)
            notes[index] = "; then ".join(result.reasons)
            worst = worst or int(Exit.OPERATIONAL)
            stopped = (f"not sent: jobs[{index}] went unanswered twice, so the batch stopped",
                       int(Exit.OPERATIONAL))
            continue
        if isinstance(result, DaemonUnavailable):
            # Refused at connect: this entry and the rest were never sent.
            gone = result
            row.update(job_id=None, outcome="not-sent", rc=int(Exit.DAEMON_UNAVAILABLE),
                       error=f"not sent: {result}", fix=f"{result.fix}, then {rerun}")
            stopped = (f"not sent: the daemon went away before jobs[{index}]",
                       int(Exit.DAEMON_UNAVAILABLE))
            continue
        if isinstance(result, DaemonError):
            row.update(_batch_refusal(result))
            worst = worst or int(result.code)
            continue
        if isinstance(result, ProtocolError):
            # An answer this CLI cannot read as a success or a refusal (another
            # protocol version): whether the entry exists is unknown.
            row.update(job_id=None, outcome="unknown", rc=int(result.code), error=str(result), fix=rerun)
            worst = worst or int(result.code)
            stopped = (f"not sent: jobs[{index}] had an unreadable answer, so the batch stopped",
                       int(result.code))
            continue
        job_id = result.get("job_id") or result.get("id") or ""
        if not job_id:
            row.update(job_id=None, outcome="unknown", rc=int(Exit.OPERATIONAL),
                       error="the daemon answered without a job id", fix=rerun)
            worst = worst or int(Exit.OPERATIONAL)
            stopped = (f"not sent: jobs[{index}] was answered without a job id, so the batch "
                       f"stopped", int(Exit.OPERATIONAL))
            continue
        created, acknowledged = _submitted(result, minted=minted)
        deliverable, log = _hint_paths(root, job_id, submit.out_path, result)
        row.update(job_id=job_id, created=created, outcome="created" if created else "existing",
                   out=deliverable, log=log, rc=int(Exit.OK))
        if result.get("requeried"):
            row["requeried"] = True
        notes[index] = acknowledged

    submitted = [row["job_id"] for row in rows if row["job_id"]]
    for row in rows:
        if args.json:
            if row["outcome"] in ("refused", "not-sent"):
                row.update(refusal(row["rc"], row["error"], row["fix"]))
            emit(row)
        elif row["job_id"]:
            out(row["job_id"])
    if not args.json:
        note(f"{PROG} run --batch: {label} · {len(submitted)} of {len(rows)} submitted · batch {batch_id}")
        for row in rows:
            if row["job_id"]:
                note(f"  [{row['index']}] {row['job_id']}" + notes.get(row["index"], "")
                     + f" · {row['workdir']} · out: {row['out']}")
            elif row["outcome"] == "refused":
                # Only an entry the daemon refused with an error response.
                note(f"  [{row['index']}] {row['name']} NOT submitted (rc {row['rc']}): {row['error']}"
                     + (f" · {_retirement_note(row['details'])}" if row.get("details") else "")
                     + (f" · fix: {row['fix']}" if row.get("fix") else ""))
            elif row["outcome"] == "unknown":
                note(f"  [{row['index']}] {row['name']} outcome unknown (request id "
                     f"{row['request_id']}): the daemon may have created it "
                     f"({notes.get(row['index']) or row['error']}) · look: "
                     f"{_look_command(row['request_id'])}")
            else:
                note(f"  [{row['index']}] {row['name']} {row['error']}")
        if submitted:
            note(f"  done → {PROG} wait {' '.join(submitted)}   (blocks; ok under run_in_background)")
            note(f"  status: {PROG} runs --mine")
    if stopped:
        unsettled = sum(1 for row in rows if row["outcome"] in ("unknown", "not-sent"))
        note(f"{PROG} run --batch: stopped with {unsettled} of {len(rows)} entries unsettled; "
             f"settle them with")
        note(f"  {rerun}   (with this command's other flags; an entry already created is "
             f"not created twice, C-6.2)")
    if gone is not None:
        note(f"{PROG} run --batch: the daemon went away after {len(submitted)} of {len(prepared)} submissions")
        # The per-entry rows above already carry this failure (C-17.7).
        return _report_error(Exit.DAEMON_UNAVAILABLE, str(gone), gone.fix)
    mode, _reason = launch_mode(args)
    if submitted and not stopped and (bool(args.attach) or mode == "sync"):
        waited = wait_jobs(args, submitted, timeout=None, quiet=args.json, reached=True)
        return worst or waited
    return worst


def _format_ranking_usage(detail: dict[str, Any], *, now: str | None = None) -> str:
    """C-11.5: explain the same weekly/reserve evidence pick and why rank."""
    def percent(key):
        value = detail.get(key)
        return "unknown" if value is None else f"{100 * value:.1f}%"
    from .scheduler import ranking_reading_age
    age = ranking_reading_age(detail, now) if now else detail.get("reading_age_s")
    reset = render.future_reset(detail.get("seven_day_reset") or detail.get("weekly_reset_at"), now)
    return (f"reserve={detail.get('reserve_class', 'unknown')} "
            f"usage={'measured' if detail.get('measured') else 'unmeasured'} "
            f"ranking={'measured' if detail.get('ranking_measured', detail.get('measured')) else 'unmeasured'} "
            f"renewal={'pending' if detail.get('reading_renewed') else 'none'} "
            f"admission-headroom={percent('headroom')} "
            f"weekly-scope={detail.get('weekly_scope') or 'unknown'} "
            f"weekly-reset={reset or 'unknown'} "
            f"weekly-headroom={percent('weekly_headroom')} "
            f"five-hour-headroom={percent('five_hour_headroom')} "
            f"reading-age={'unknown' if age is None else f'{age:.1f}s'}")


def _format_decision(decision: dict[str, Any]) -> str:
    if not isinstance(decision, dict):
        return json.dumps(decision, default=str)
    lines = [f"chain: {' → '.join(decision.get('chain') or []) or '-'}"]
    for evaluation in rows_of(decision.get("evaluations")):
        lines.append(f"  {evaluation.get('model')}: "
                     f"{evaluation.get('reason') or evaluation.get('result') or ''}")
        details = evaluation.get("candidate_details") or {}
        for identity in evaluation.get("candidates") or ():
            lines.append(f"    + {identity}: {_format_ranking_usage(details.get(identity) or {}, now=evaluation.get('evaluated_at'))}")
        for rejected in rows_of(evaluation.get("rejections", evaluation.get("rejected"))):
            reasons = render.rejection_reasons(rejected, evaluation)
            lines.append(f"    - {rejected.get('lane_id')}: {', '.join(reasons)}")
    lines.append(f"chosen: {decision.get('chosen_model') or '-'} on "
                 f"{decision.get('chosen_lane') or '-'} — {render.decision_summary(decision) or '-'}")
    if decision.get("policy_hash"):
        lines.append(f"policy: {decision['policy_hash']}")
    return "\n".join(lines)


# --- wait (C-15.4, C-17.3) ----------------------------------------------------

def _jobs_from_wait(result: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Normalise whatever shape the daemon used for the terminal-state map."""
    payload = result.get("jobs", result.get("states"))
    jobs: dict[str, dict[str, Any]] = {}
    if isinstance(payload, dict):
        for key, value in payload.items():
            if isinstance(value, dict):
                jobs[str(key)] = {"job_id": str(key), **value}
            elif isinstance(value, str):
                jobs[str(key)] = {"job_id": str(key), "state": value}
    elif isinstance(payload, list):
        for value in payload:
            if isinstance(value, dict):
                key = value.get("job_id") or value.get("id")
                if key:
                    jobs[str(key)] = value
    elif result.get("job_id"):
        jobs[str(result["job_id"])] = result
    return jobs


#: C-15.10: how many skipped job ids `wait`'s one line names before "and N more".
RETIRED_SHOWN = 5


def _retired_from_wait(result: dict[str, Any]) -> list[str]:
    """C-15.10: the resolved jobs a `wait` answer says retention retired during its poll."""
    named = result.get("retired")
    return [job_id for job_id in named if isinstance(job_id, str) and job_id] if isinstance(named, list) else []


def _unknown_job(exc: BaseException) -> str | None:
    """C-15.10: the job id an `unknown job <id>` refusal names (exit 2), else None.

    The daemon names the id only when it is a job id's shape (`refusals`); a bare
    `unknown job` names none, and nothing here guesses which job it meant."""
    if not isinstance(exc, DaemonError) or exc.code != int(Exit.INVALID_INPUT):
        return None
    match = re.fullmatch(r"unknown job (\S+)", str(exc))
    return match.group(1) if match else None


def _retired_note(retired: set[str]) -> str:
    """C-15.10: the one line `wait` prints for the resolved jobs it skipped."""
    shown = sorted(retired)
    count = len(shown)
    names = ", ".join(shown[:RETIRED_SHOWN]) + (
        f" and {count - RETIRED_SHOWN} more" if count > RETIRED_SHOWN else "")
    return (f"{PROG} wait: skipped {count} retired job{'' if count == 1 else 's'}, which retention "
            f"removed from the store while this wait ran: {names}")


def _note_retired_before_error(retired: set[str], retired_in_answers: set[str], exc: Exception) -> None:
    """C-15.10: report skipped jobs before the wait's error. Omit a job skipped only
    on an older daemon's refusal when the ending error refuses it again. Keep any
    job an answer named in `retired`."""
    refused = _unknown_job(exc)
    skipped = retired - {refused} if refused is not None and refused not in retired_in_answers else retired
    if skipped:
        note(_retired_note(skipped))


def _wait_summary(job: dict[str, Any]) -> str:
    row = job_row(job)
    state = str(row["state"] or "unknown").upper()
    rc = row["rc"]
    label = state if state != "FAILED" or not isinstance(rc, int) else f"FAILED rc={rc}"
    if job.get("retired") is True:
        label += " · retired"
    seconds = as_number(row["duration_s"])
    duration = "-" if seconds is None else f"{seconds:.0f}s"
    # C-15.1, C-8.3: only an accepted job has a result to point at. Any other
    # job's `-o` path was never written, and its attempt's deliverable is kept
    # evidence, not output (incident: 2026-09-24, cancelled jobs were pointed
    # at an `-o` file nothing had exported).
    target = ((job.get("out_path") or _artifact_path(job, "deliverable")
               or job.get("deliverable_path") or "-")
              if row["state"] == JobState.SUCCEEDED.value else "-")
    attempt = job.get("attempt") or {}
    detail = job.get("outcome_detail") or attempt.get("outcome_detail")
    capability = render.attempt_shell_text(job)
    return (f"{PROG} wait: {row['id']} {label} · {row['model'] or '-'} · "
            f"lane={row['lane'] or '-'} · {duration} · out={target}"
            + (f" · {detail}" if state == "FAILED" and detail else "")
            + (f" · {capability}" if capability else ""))


def _wait_answered(window: RestartWindow, client: Client,
                   identity: tuple[Any, Any] | None) -> tuple[Any, Any] | None:
    current = daemon_identity(client)
    if window.answered():
        restarted = identity is not None and current is not None and current != identity
        note(f"{PROG} wait: daemon {'restarted' if restarted else 'answered again'}; still waiting")
    return current


def _wait_unknown(pending: set[str], mine: str | None, last: bool) -> None:
    """C-17.3: the waiter lost contact. It learned no terminal outcome."""
    if len(pending) == 1 and not (mine or last):
        check = f"{PROG} runs show {shlex.quote(next(iter(pending)))}"
    else:
        check = f"{PROG} runs" + (" --mine" if mine else " --last 1" if last else "")
    note(f"{PROG} wait: the job's state is unknown. Check with {check}")


def _look_at_pending(client: Client, pending: set[str], ends: float) -> tuple[dict[str, dict[str, Any]], set[str]]:
    """C-15.4: which jobs of a timed-out `wait` have ended, and which it can't tell.

    The daemon's timeout answer says that a job hasn't ended, not which one. So ask
    what is running, then ask a `wait` that returns at once about the others."""
    others = set(pending)
    try:
        options = {"running": True}
        remaining = ends - time.monotonic()
        if remaining <= 0:
            return {}, others
        try:
            capabilities = _daemon_capabilities(client, timeout=remaining / 2, retry_busy=False)
        except (DaemonUnavailable, DaemonError, ProtocolError, OSError):
            capabilities = frozenset()
        if protocol.JOBS_KIND_CAPABILITY in capabilities:
            options["include_turns"] = True
        running = rows_of(client.call("list", options, timeout=max(0.0, ends - time.monotonic()),
                                      retry_busy=False).get("jobs"))
        others -= {row.get("job_id") for row in running}
        if not others:
            return {}, set()
        answer = client.call("wait", _asdict(protocol.WaitArgs(job_ids=sorted(others), deadline_s=0)),
                             timeout=max(0.0, ends - time.monotonic()), retry_busy=False)
    except (DaemonUnavailable, DaemonError, ProtocolError, OSError):
        return {}, others
    ended = {job_id: job for job_id, job in _jobs_from_wait(answer).items()
             if job_id in others and job.get("state") in TERMINAL_STATES}
    return ended, others - set(ended)


def wait_jobs(args: argparse.Namespace, ids: Sequence[str], *,
              timeout: float | None, mine: str | None = None,
              last: bool = False, quiet: bool = False, reached: bool = False) -> int:
    """Loop the daemon's long poll until terminal or `--timeout` (C-15.4).

    An answered submit or kill counts as reaching a daemon before poll one.
    Only the read is repeated, even when its first reply was lost.
    """
    started = time.monotonic()
    requested = {str(job_id) for job_id in ids}
    pending = set(requested)
    finished: dict[str, dict[str, Any]] = {}
    timed_out = False
    # Only a resolver (`--mine`, `--last`) may widen the set; otherwise a daemon
    # that mentions another job must not change what this call blocks on or
    # what it exits with (C-17.3).
    adopting = bool(mine) or bool(last) or not requested
    retired: set[str] = set()       # C-15.10: resolved jobs retention retired meanwhile
    retired_in_answers: set[str] = set()
    idle_polls = 0
    busy: DaemonError | None = None
    busy_by: tuple[Any, Any] | None = None    # the lock's holder when that poll went out
    streak = 0
    window = RestartWindow()
    lost: DaemonUnavailable | ResponseLost | None = None
    answered_at = started
    answered = False                          # a poll told us something of the jobs
    deadline_at = None if timeout is None else started + timeout
    as_json = quiet or bool(getattr(args, "json", False))
    refused = False                           # the daemon answered, and said no

    def poll_limit() -> float | None:
        if window.since is None:
            return deadline_at
        restart_at = window.since + window.seconds
        return restart_at if deadline_at is None else min(deadline_at, restart_at)

    def pause_for(seconds: float) -> None:
        limit = poll_limit()
        if limit is not None:
            seconds = min(seconds, max(0.0, limit - time.monotonic()))
        time.sleep(seconds)

    def report_finished() -> int:
        worst = int(Exit.OK)
        for job_id, job in sorted(finished.items()):
            if as_json:
                emit(job)
            else:
                note(_wait_summary(job))
            worst = max(worst, exit_for_job(job, quiet=as_json))
        return worst

    def end_early() -> None:
        """C-15.4: report the jobs that did end. If the daemon was lost and not a
        refusal, the rest are in a state this wait doesn't know."""
        report_finished()
        if refused and finished:
            _offer_waited(client, finished.values())     # C-15.3: the daemon is up to mark them
        if reached and not refused:
            _wait_unknown(pending, mine, last)

    try:
        client = _client(args, timeout=WAIT_POLL_MAX_S + WAIT_TRANSPORT_SLACK_S)
        identity = daemon_identity(client)
        while True:
            limit = poll_limit()
            now = time.monotonic()
            remaining = None if limit is None else limit - now
            if remaining is not None and remaining <= 0:
                if limit != deadline_at:
                    assert lost is not None
                    note(f"{PROG} wait: the daemon has not answered for "
                         f"{now - answered_at:.0f}s, and the {window.seconds:g}s "
                         f"restart window from its first failed poll has passed")
                    note(f"{PROG} wait: the jobs may still be running")
                    if isinstance(lost, ResponseLost):
                        raise DaemonUnavailable(str(lost), lost.fix) from lost
                    raise lost
                timed_out = True
                break
            # The first poll may ask for no hold at all: `--timeout 1` would otherwise
            # leave before any answer, and know nothing of the job.
            deadline = WAIT_POLL_MAX_S if remaining is None else max(
                int(answered), min(WAIT_POLL_MAX_S, int(remaining)))
            poll = protocol.WaitArgs(job_ids=sorted(pending), mine=mine,
                                     last=last, deadline_s=deadline)
            before = time.monotonic()
            # `--timeout` is a wall-clock bound: a wedged daemon must still end
            # in exit 124, not in a socket error (C-15.4, C-17.3).
            budget = deadline + WAIT_TRANSPORT_SLACK_S
            if limit is not None:
                budget = min(budget, limit - before)
                if budget <= 0:
                    continue
            asked = daemon_identity(client)
            try:
                # C-16.7: busy is an empty poll here, and this loop asks again, so
                # the next poll has its whole deadline. A retry inside `call` would
                # ask the daemon to hold a 60 s poll with less than that left of the
                # transport budget, and a lost answer would end even an unbounded
                # `wait` (review of 3c8fe55, P1; #55 on main).
                result = client.call("wait", _asdict(poll), timeout=budget, retry_busy=False)
            except (DaemonError, DaemonUnavailable, ProtocolError) as exc:
                # Diagnosis can use the last probe slot. A poll cut by our
                # own --timeout is never the start of a daemon outage. A refusal or
                # a busy answer counts even just after the restart window.
                now = time.monotonic()
                if (limit is not None and now >= limit and limit != deadline_at
                        and not isinstance(exc, DaemonError)):
                    if isinstance(exc, (DaemonUnavailable, ResponseLost)):
                        lost = exc
                    continue
                if deadline_at is not None and now >= deadline_at:
                    timed_out = True
                    if isinstance(exc, DaemonError):
                        window.answered()       # too late for the wait, but no outage now
                    break
                if isinstance(exc, DaemonError):
                    # C-15.10: older daemons report a retired resolver job as
                    # unknown. This too is an answer, even when we skip it.
                    gone = _unknown_job(exc) if adopting else None
                    skip = gone is not None and gone not in requested and gone not in retired
                    if not (skip or exc.busy):
                        refused = True      # a refusal ends the wait, so no "still waiting"
                        raise
                    reached, answered_at = True, now
                    identity = _wait_answered(window, client, identity)
                    if skip:
                        retired.add(gone)
                        pending.discard(gone)
                        busy, streak = None, 0
                        continue
                    # The lock may have a new holder by now, who never said busy.
                    busy, busy_by = exc, asked
                elif isinstance(exc, (DaemonUnavailable, ResponseLost)):
                    if isinstance(exc, DaemonStopped) or (isinstance(exc, DaemonUnavailable) and not reached):
                        raise
                    # C-16.7: only the same busy daemon can have a full
                    # backlog. A bounded wait can tolerate an uncertain lock.
                    backlog = False
                    if (busy is not None and isinstance(exc, DaemonUnavailable)
                            and (busy_by is not None or deadline_at is not None)
                            and daemon_identity(client) == busy_by):
                        verdict = refused_while_busy(client, exc, deadline_at=deadline_at)
                        backlog = verdict is True or (verdict is None and deadline_at is not None)
                        now = time.monotonic()
                        if deadline_at is not None and now >= deadline_at:
                            timed_out = True
                            break
                    if not backlog:
                        reached, busy, lost = True, None, exc
                        window.lost(now)
                        if not requested:
                            # A reconnect must resolve --mine/--last afresh.
                            pending.clear()
                # A poll that was never sent (C-16.3) says nothing of the daemon: ask again.
                elif not (reached and isinstance(exc, RequestTimeout)):
                    raise
                streak += 1
                pause_for(busy_pause(streak))
                continue
            now = time.monotonic()
            if deadline_at is not None and now > deadline_at:
                timed_out = True
                window.answered()
                # Too late to act on, but an answer that says nothing has ended still says so.
                answered = answered or bool(result.get("timeout"))
                break
            busy, streak, reached, answered, answered_at = None, 0, True, True, now
            identity = _wait_answered(window, client, identity)
            if adopting:
                reported = {job_id for job_id in _retired_from_wait(result) if job_id not in requested}
                retired_in_answers.update(reported)
                retired.update(reported)
                pending -= retired
            jobs = {job_id: job for job_id, job in _jobs_from_wait(result).items()
                    if adopting or job_id in requested}
            progress = False
            for job_id, job in jobs.items():
                if job.get("state") in TERMINAL_STATES:
                    if job_id not in finished:
                        progress = True
                    finished[job_id] = job
                    pending.discard(job_id)
                elif job_id not in pending:
                    pending.add(job_id)
                    progress = True
            if not pending and (jobs or finished and not result.get("timeout")):
                break
            if not pending and not finished and not result.get("timeout"):
                if retired:
                    note(_retired_note(retired))
                note(f"{PROG} wait: nothing to wait for")
                return int(Exit.OK)
            idle_polls = 0 if progress else idle_polls + 1
            if time.monotonic() - before < 0.2:
                # A daemon whose long poll returns at once must not be polled
                # five times a second; back off instead (C-15.4, C-16.4).
                pause = min(WAIT_BACKOFF_MAX_S, 0.2 * (2 ** min(idle_polls, 5)))
                pause_for(pause)
    except (DaemonUnavailable, DaemonError, ProtocolError, OSError) as exc:
        _note_retired_before_error(retired, retired_in_answers, exc)
        # The client lets some transport errors out raw (e.g. creating the socket
        # in _call_once), so an OSError is reported here as `main` would report it.
        # The last line is then still the one about the jobs.
        code = (_daemon_down(exc) if isinstance(exc, DaemonUnavailable)
                else _daemon_error(exc) if isinstance(exc, DaemonError)
                else _protocol_failure(exc) if isinstance(exc, ProtocolError)
                else fail(Exit.OPERATIONAL, str(exc)))
        end_early()
        return code

    elapsed = time.monotonic() - started
    ends = deadline_at + WAIT_LOOK_S if timed_out and deadline_at is not None else None
    outage = timed_out and window.since is not None     # the deadline passed during an outage
    silent = outage or timed_out and not answered       # so the jobs' state isn't known
    if timed_out and busy is not None:
        note(f"{PROG} wait: the daemon was still busy ({busy}); the jobs are unaffected")
    if outage:
        note(f"{PROG} wait: the daemon has not answered for "
             f"{time.monotonic() - answered_at:.0f}s ({lost})")
    unsure: set[str] = set()        # C-15.4: jobs the look below learned nothing about
    if timed_out and not silent and not adopting and len(pending) > 1:
        assert ends is not None
        ended, unsure = _look_at_pending(client, pending, ends)
        finished.update(ended)
        pending -= set(ended)
        timed_out = bool(pending)
    worst = report_finished()
    if finished:
        _offer_waited(client, finished.values(), ends=ends)
    for job_id in sorted(pending):
        unknown = silent or job_id in unsure
        if as_json:
            emit({"job_id": job_id, "state": "unknown" if unknown else "running", "timeout": True,
                  "waited_s": round(elapsed, 1)})
        else:
            note(f"{PROG} wait: {job_id} " + ("not known to have ended" if unknown else "still running")
                 + f" after {elapsed:.0f}s (timeout)")
        worst = int(Exit.WAIT_TIMEOUT)      # a job is left, whatever the others came to
    if timed_out and not pending:
        # --mine and --last never seed `pending`, so a deadline that expires
        # before the daemon names a job is still a timeout, not success.
        if as_json:
            emit({"state": "unknown" if silent else "running", "timeout": True,
                  "waited_s": round(elapsed, 1)})
        else:
            note(f"{PROG} wait: nothing reached a terminal state in "
                 f"{elapsed:.0f}s (timeout)")
        worst = max(worst, int(Exit.WAIT_TIMEOUT))
    if retired:
        note(_retired_note(retired))
    if silent or unsure:
        _wait_unknown(unsure or pending, mine, last)
    return worst


def cmd_wait(args: argparse.Namespace) -> int:
    ids = list(args.ids)
    mine = None
    if args.mine:
        mine = session_id()
        if mine is None:
            return fail(Exit.INVALID_INPUT,
                        "wait: --mine needs CLAUDE_CODE_SESSION_ID, CODEX_THREAD_ID, "
                        "CODEX_SESSION_ID or SUBFLEET_SESSION_ID")
    if not ids and not args.mine and not args.last:
        return fail(Exit.INVALID_INPUT, "wait: name a job id, or use --mine or --last")
    if ids and not getattr(args, "json", False):
        note(f"{PROG} wait: waiting for {len(ids)} job(s): {' '.join(ids)}")
    return wait_jobs(args, ids, timeout=args.timeout, mine=mine, last=bool(args.last))


# --- runs (C-17.1, C-17.5) ----------------------------------------------------

def _daemon_capabilities(client: Client, **kwargs: Any) -> frozenset[str]:
    """C-25.1: the capability names this daemon advertises.

    A daemon older than the `capabilities` op answers "unknown op" (the check
    `protocol.decode_request` makes before any handler runs), so it advertises
    nothing. Any other failure is the daemon's to report and propagates.
    """
    try:
        result = client.call("capabilities", {}, **kwargs)
    except DaemonError as exc:
        if protocol.UNKNOWN_OP in str(exc):
            return frozenset()
        raise
    names = result.get("capabilities")
    if not isinstance(names, list):
        return frozenset()
    return frozenset(name for name in names if isinstance(name, str))


def _push_unsupported(client: Client, verb: str) -> int | None:
    """C-8.5 (review P3-10): a daemon that does not advertise `push.v1` drops
    `push_branch` (C-16.2) and would accept the job without ever pushing, so
    `--push-branch` is refused before anything is sent. Exit 69 with the
    restart, as `runs --kind` answers a daemon older than the CLI."""
    if protocol.PUSH_CAPABILITY in _daemon_capabilities(client):
        return None
    return fail(Exit.DAEMON_UNAVAILABLE,
                f"{verb} --push-branch: this daemon does not advertise `{protocol.PUSH_CAPABILITY}`, so it "
                f"would drop the branch and never push; it is older than this CLI", RESTART_DAEMON)


def _require_review_capabilities(client: Client, *, subject: bool = False, family: bool = False,
                                 known: frozenset[str] | None = None) -> None:
    """C-25.1: check that the daemon supports the review semantics the request uses."""
    if not (subject or family):
        return
    capabilities = _daemon_capabilities(client) if known is None else known
    missing_subject = subject and protocol.REVIEW_SUBJECT_CAPABILITY not in capabilities
    if family and protocol.REVIEW_FAMILY_CAPABILITY not in capabilities:
        missing = f"`{protocol.REVIEW_FAMILY_CAPABILITY}`"
        if missing_subject:
            missing += f" or `{protocol.REVIEW_SUBJECT_CAPABILITY}`"
        raise ProtocolError(
            f"this daemon does not advertise {missing}. "
            "Restart it to use family-aware review routing and caller session identity",
            Exit.DAEMON_UNAVAILABLE, RESTART_DAEMON, reason="refused-args")
    if missing_subject:
        raise ProtocolError(
            f"this daemon does not advertise `{protocol.REVIEW_SUBJECT_CAPABILITY}`; "
            "it is older than this CLI and would discard the review subject, round or caller family",
            Exit.DAEMON_UNAVAILABLE, RESTART_DAEMON, reason="refused-args")


def _require_review_capability(client: Client, *submits: protocol.SubmitArgs,
                                known: frozenset[str] | None = None) -> None:
    subject = any(submit.review_subject is not None or submit.review_round is not None
                  or submit.caller_family is not None for submit in submits)
    family = any(submit.allow_same_family or submit.caller_session_kind is not None
                 or (submit.caller_family is not None and (submit.task == "review" or submit.kind == "resume"))
                 for submit in submits)
    _require_review_capabilities(client, subject=subject, family=family, known=known)


def _listed(row: dict[str, Any], *, kind: str | None, include_turns: bool) -> bool:
    """C-26.12 on the client: does this `list` row answer the request?

    `list` rows carry the job's `kind` (the daemon selects every jobs column;
    the offline reader selects `j.*`). A row whose kind is known and contradicts
    the request is dropped, so the promise holds whatever the daemon's version;
    a row without a kind is the daemon's word and is kept.
    """
    row_kind = row.get("kind")
    if not isinstance(row_kind, str):
        return True
    if kind is not None:
        return row_kind == kind
    return include_turns or row_kind != "turn"


def cmd_runs(args: argparse.Namespace) -> int:
    if args.runs_command == "show":
        return cmd_runs_show(args)
    if args.runs_command == "reap":
        return cmd_runs_reap(args)
    if args.last < 0:
        return fail(Exit.INVALID_INPUT, "runs: --last must be non-negative")
    kind = getattr(args, "kind", None)
    include_turns = bool(getattr(args, "include_turns", False))
    if kind is not None and not kind.strip():
        return fail(Exit.INVALID_INPUT, "runs: --kind must name a job kind")
    mine = None
    if args.mine:
        mine = session_id()
        if mine is None:
            return fail(Exit.INVALID_INPUT,
                        "runs: --mine needs CLAUDE_CODE_SESSION_ID, CODEX_THREAD_ID, "
                        "CODEX_SESSION_ID or SUBFLEET_SESSION_ID")
    offline = False
    honoured = True
    try:
        client = _client(args)
        # C-25.1: `kind` and `include_turns` go only to a daemon that says it
        # honours them. An older daemon drops unknown fields (C-16.2) and lists
        # every kind, which `--kind` cannot survive: refuse it rather than print
        # every job as the kind asked for. `--include-turns` needs no field there
        # (such a daemon lists every kind anyway), and the default view drops
        # turn rows below. Exit 69 with the restart, as `lanes transfer` and
        # `sessions` answer a daemon older than the CLI.
        honoured = protocol.JOBS_KIND_CAPABILITY in _daemon_capabilities(client)
        if kind is not None and not honoured:
            return fail(Exit.DAEMON_UNAVAILABLE,
                        f"runs --kind: this daemon does not advertise "
                        f"`{protocol.JOBS_KIND_CAPABILITY}`, so it would ignore the filter "
                        f"and list every kind (C-25.1, C-26.12); it is older than this CLI",
                        RESTART_DAEMON)
        wanted = getattr(args, "request_id", None)       # C-16.3's lookup
        request = _asdict(protocol.ListArgs(
            mine=mine, running=bool(args.running), last=None if wanted else args.last or None,
            kind=kind, include_turns=include_turns, request_id=wanted))
        if not honoured:
            del request["kind"], request["include_turns"]
        result = client.call("list", request | {"activity": True})
        rows = rows_of(result.get("jobs") or result.get("rows"))
        if wanted:
            # A daemon older than the filter lists every job (C-16.2, C-16.3).
            rows = [row for row in rows if row.get("request_id") == wanted]
    except DaemonUnavailable as down:
        _note_offline_reason(down)
        offline = True
        store = _offline(args)
        try:
            rows = store.list_jobs(session=mine, running=bool(args.running),
                                   last=0 if getattr(args, "request_id", None) else args.last,
                                   kind=kind, include_turns=include_turns,
                                   request_id=getattr(args, "request_id", None), activity=True)
        except OfflineUnavailable as exc:
            return _daemon_down(exc, down)
        _note_schema(store)
    except DaemonError as exc:
        return _daemon_error(exc)
    except ProtocolError as exc:
        return _protocol_failure(exc)
    kept = [row for row in rows if _listed(row, kind=kind, include_turns=include_turns)]
    if len(kept) < len(rows) and not honoured and args.last:
        # The daemon applied --last before the turn rows were dropped here.
        note(f"{PROG} runs: this daemon predates `{protocol.JOBS_KIND_CAPABILITY}`; "
             f"{len(rows) - len(kept)} conversation turn job(s) were left out here, "
             f"so fewer than --last {args.last} rows may show (fix: {RESTART_DAEMON})")
    rows = kept
    if args.json:
        for row in rows:
            # A daemon from before the review contract has no stored result.
            # Never infer one from an artifact during a read.
            row.setdefault("review", None)
            emit(row)
        return int(Exit.OK)
    if offline:
        note(f"{PROG} runs: offline — read from the store; "
             f"live jobs are as of the last daemon write")
    out(format_runs(rows))
    return int(Exit.OK)


def _artifact_path(job: dict[str, Any], role: str) -> str | None:
    """The accepted attempt's artifact for `role` (C-8.2, C-4.3).

    A job that failed once and then succeeded has two rows for the same role;
    only the accepted attempt's is the result.
    """
    if isinstance(job.get("job"), dict):
        job = {**job, **job["job"]}
    artifacts = rows_of(job.get("artifacts"))
    accepted = job.get("accepted_attempt_id")
    for wanted in ((accepted,) if accepted else ()) + (None,):
        for artifact in artifacts:
            if artifact.get("role") != role:
                continue
            if wanted is None or artifact.get("attempt_id") == wanted:
                return artifact.get("path")
    return job.get(f"{role}_path")


def _shown_deliverable(job: dict[str, Any]) -> str | None:
    """What `runs show` prints as the deliverable (C-8.2, C-8.3, C-12.6, C-15.1).

    Only the accepted attempt's recorded artifact can be the result. An
    attempt's interim text remains in metadata as evidence. With no accepted
    attempt, `--out` prints nothing and returns Exit.OPERATIONAL (1).
    An accepted job with no deliverable recorded for any attempt (a v1 import
    whose run kept only its export) shows its `-o` export, C-8.3's copy of the
    accepted deliverable, unless that export failed. A deliverable recorded
    only for another attempt is never the result, and then neither is `-o`.
    """
    merged = {**job, **job["job"]} if isinstance(job.get("job"), dict) else job
    accepted = merged.get("accepted_attempt_id")
    if not accepted:
        return None
    recorded = [artifact for artifact in rows_of(job.get("artifacts")) if artifact.get("role") == "deliverable"]
    if recorded:
        return next((artifact.get("path") for artifact in recorded if artifact.get("attempt_id") == accepted), None)
    return None if merged.get("export_error") else merged.get("out_path")


def _cat(label: str, path: str | None, *, header: bool) -> int:
    """Copy one artifact to stdout; a missing one is an operational error."""
    if not path:
        note(f"{PROG} runs show: no {label} recorded")
        return int(Exit.OPERATIONAL)
    try:
        text = Path(path).read_text(errors="replace")
    except OSError as exc:
        note(f"{PROG} runs show: cannot read {label} at {path}: {exc}")
        return int(Exit.OPERATIONAL)
    if header:
        note(f"--- {label}: {path} ---")
    sys.stdout.write(text)
    if text and not text.endswith("\n"):
        out()
    return int(Exit.OK)


def _format_job(job: dict[str, Any]) -> str:
    row = job_row(job)
    lines = [
        f"job      {row['id']}",
        f"state    {row['state']}"
        + (f" · rc {row['rc']}" if isinstance(row['rc'], int) else "")
        + (f" · {row['outcome_class']}" if row.get("outcome_class") else ""),
        f"model    {row['model'] or '-'} on lane {row['lane'] or '-'}"
        + (f" ({row['attestation']})" if row.get("attestation") else ""),
        f"workdir  {row['workdir'] or '-'}",
    ]
    for key, label in (("request_id", "request"), ("task", "task"), ("tier", "tier"),
                       ("sandbox", "sandbox"), ("out_path", "-o"),
                       ("created_at", "created"), ("finished_at", "finished"),
                       ("export_error", "export error"),
                       ("push_branch", "push branch"), ("push_sha", "pushed"),
                       ("push_error", "push error"),
                       ("unmeasured_reserve_reason", "unmeasured reserve"),
                       ("cancel_requested_at", "cancel requested")):
        value = job.get(key)
        if value not in (None, ""):
            lines.append(f"{label:<8} {value}")
    copy = render.uncommitted_text(job.get("uncommitted") or (job.get("job") or {}).get("uncommitted"))
    if copy:
        lines.append(f"{'worktree':<8} {copy}")
    attempts = rows_of(job.get("attempts"))
    if attempts:
        lines.append("attempts")
        for attempt in attempts:
            receipts = attempt.get("receipts") or {}
            receipt = ""
            if "exit" in receipts:
                receipt = (f" · exit.json rc={receipts['exit'].get('rc')}"
                           f" wall={receipts['exit'].get('wall_s')}")
            elif "start" in receipts:
                receipt = f" · start.json pgid={receipts['start'].get('pgid')}"
            lines.append(
                f"  a{attempt.get('seq')} {attempt.get('state')} "
                f"lane={attempt.get('lane_id')} model={attempt.get('model_requested')}"
                + receipt
                + f" capability={attempt.get('capability') or 'unknown'}"
                + (f" rc={attempt.get('rc')}" if attempt.get("rc") is not None else "")
                + (f" class={attempt.get('outcome_class')}"
                   if attempt.get("outcome_class") else "")
                + (f" quarantine={attempt.get('quarantine_reason')}"
                   if attempt.get("quarantine_reason") else ""))
            capability = render.attempt_shell_text({**job, "attempt": attempt})
            if capability:
                lines.append("    " + capability)
    artifacts = rows_of(job.get("artifacts"))
    if artifacts:
        lines.append("artifacts")
        for artifact in artifacts:
            lines.append(f"  {str(artifact.get('role') or '-'):<12} "
                         f"{artifact.get('path')} ({artifact.get('bytes')} bytes)")
    for push in rows_of(job.get("pushes")):
        lines.append(f"push     [{push.get('result')}] {push.get('remote')} "
                     f"{push.get('branch')} {push.get('sha') or '-'} at {push.get('finished_at') or push.get('started_at')}")
    for notice in rows_of(job.get("notices")):
        lines.append(f"notice   [{notice.get('state')}] {notice.get('text')}")
    return "\n".join(lines)


def _offer_waited(client: Client, jobs: Iterable[dict[str, Any]], *, ends: float | None = None) -> None:
    """C-15.3, C-15.9: after `wait` (or an attached `run`) has printed terminal
    results, mark its session's own pending notices for them `offered`, with
    transport `wait`, so no completion wake repeats a result the caller has
    just read (review r1 of #307, finding 1).

    `offered`, not acknowledged: C-15.3 keeps `wait` from acknowledging, so a
    waiter that outlives its turn cannot consume C-24.10's only wake, which
    still treats an offered notice as unread. Inside a process Subfleet launched
    (a conversation turn or a lane, C-26.13) nothing is marked: C-15.9 never
    wakes such a session, and C-24.10 later surfaces only `pending` notices.
    Best effort, like `_ack_notices`.
    """
    from .hooks import launched_by_subfleet
    session = session_id()
    if not session or launched_by_subfleet(os.environ):
        return
    ids = sorted({notice.get("notice_id") for job in jobs for notice in rows_of(job.get("notices"))
                  if notice.get("session_id") == session and notice.get("state") == "pending"
                  and isinstance(notice.get("notice_id"), int)
                  and not isinstance(notice.get("notice_id"), bool)})
    if not ids:
        return
    timeout = DEFAULT_TIMEOUT_S if ends is None else ends - time.monotonic()
    if timeout <= 0:
        return
    try:
        client.call("notice.mark", _asdict(protocol.NoticeMarkArgs(
            session_id=session, notice_ids=ids, state="offered", transport="wait")),
            timeout=timeout)
    except (DaemonUnavailable, DaemonError, ProtocolError, OSError):
        pass


def _review_line(job: dict[str, Any]) -> str | None:
    """One readable line beside the metadata, without changing artifact output."""
    review = job.get("review")
    if not isinstance(review, dict):
        return None
    verdict = str(review.get("verdict") or "unknown").upper()
    levels = review.get("levels") or {}
    counts = ", ".join(f"{level} {levels[level]}" for level in ("P0", "P1", "P2", "P3")
                       if levels.get(level))
    text = f"review: {verdict} ({counts or 'no findings'}); round "
    text += "valid" if review.get("valid") else "invalid"
    if not review.get("valid") and review.get("reason"):
        text += f" ({review['reason']})"
    if review.get("consistent") is False:
        text += "; verdict inconsistent with levels"
    return text


def _ack_notices(client: Client, job: dict[str, Any]) -> None:
    """C-15.3 acknowledge notices when their session runs `runs show <job>`.

    Best effort: the job was already shown, so a failed acknowledgement must not
    change what the caller sees or the exit code.
    """
    session = session_id()
    if not session:
        return
    ids = [notice.get("notice_id") for notice in rows_of(job.get("notices"))
           if notice.get("session_id") == session
           and notice.get("state") != "acknowledged"
           and isinstance(notice.get("notice_id"), int)]
    if not ids:
        return
    try:
        client.call("notice.ack", _asdict(protocol.NoticeArgs(
            session_id=session, notice_ids=sorted(ids))))
    except (DaemonUnavailable, DaemonError, ProtocolError):
        pass


def cmd_runs_show(args: argparse.Namespace) -> int:
    if args.json and (args.out or args.err):
        return fail(Exit.INVALID_INPUT,
                    "runs show: --json is the metadata object; it cannot also "
                    "stream an artifact",
                    "run them separately: `runs show <id> --json` and "
                    "`runs show <id> --out`")
    try:
        client = _client(args)
        job = client.call("show", _asdict(protocol.ShowArgs(job_id=args.id)) | {"activity": True})
        _ack_notices(client, job)
    except DaemonUnavailable as down:
        _note_offline_reason(down)
        store = _offline(args)
        try:
            job = store.show_job(args.id, activity=True)
        except OfflineUnavailable as exc:
            return _daemon_down(exc, down)
        except LookupError as exc:
            return fail(Exit.INVALID_INPUT, f"runs show: {exc}")
        _note_schema(store)
    except DaemonError as exc:
        return _daemon_error(exc)
    except ProtocolError as exc:
        return _protocol_failure(exc)
    if not job:
        return fail(Exit.INVALID_INPUT, f"runs show: no job {args.id!r}")
    job.setdefault("review", (job.get("job") or {}).get("review"))
    if args.json:
        emit(job)
        return int(Exit.OK)
    if args.out or args.err:
        both = args.out and args.err
        worst = int(Exit.OK)
        if args.out:
            worst = max(worst, _cat(
                "deliverable",
                _shown_deliverable(job),
                header=both))
        if args.err:
            worst = max(worst, _cat("stderr", _artifact_path(job, "stderr"),
                                    header=both))
        return worst
    # C-17.1: the bare form keeps v1's shape, which agents parse today: the
    # metadata object, then `--- out.md ---` and the accepted deliverable, or
    # nothing after it when no result was accepted (C-12.6). Unaccepted
    # artifacts are evidence paths on stderr, never result text on stdout.
    # `--out`, `--err` alone, and `--json` are v2's single-artifact forms.
    # Only the bare display expands scheduler labels. --json keeps the codes.
    decision = job.get("decision") or {}
    if decision.get("reason"):
        decision["reason"] = render.decision_summary(decision)
    for evaluation in rows_of(decision.get("evaluations")):
        for key in ("rejections", "rejected"):
            for rejected in rows_of(evaluation.get(key)):
                labels = rejected.get("reasons") or [rejected.get("reason")]
                if any(str(label).startswith("closed:") for label in labels):
                    reasons = render.rejection_reasons(rejected, evaluation)
                    rejected.update(reason=reasons[0], reasons=reasons)
    emit(job)
    attempts = rows_of(job.get("attempts"))
    for line in render.attempt_activity(attempts):
        note(line)
    for attempt in attempts:
        if qos := attempt.get("qos"):
            for line in render.launch_qos_lines(qos):
                note(line)
    review_line = _review_line(job)
    if review_line:
        note(review_line)
    out("\n--- out.md ---")
    path = _shown_deliverable(job)
    if path:
        return _cat("deliverable", path, header=False)
    note("No accepted result; attempt artifacts are unaccepted evidence.")
    for artifact in rows_of(job.get("artifacts")):
        if artifact.get("role") == "deliverable":
            note(f"Unaccepted evidence ({artifact.get('attempt_id') or 'attempt unknown'}): {artifact.get('path')}")
    merged = {**job, **job["job"]} if isinstance(job.get("job"), dict) else job
    return int(Exit.OPERATIONAL if merged.get("state") in ("failed", "cancelled", "lost") else Exit.OK)


def _same_process():
    """Preserve unknown liveness for reap; boolean identity checks gate signals."""
    import importlib
    try:
        procs = importlib.import_module(".procs", __package__)
    except ImportError:
        return same_process, "subfleet.client"
    liveness = getattr(procs, "liveness", None)
    if liveness is not None:
        def check(pid, boot, start):
            return {"alive": True, "dead": False}.get(liveness(pid, boot, start))
        return check, "subfleet.procs"
    # Older or injected checkers retain the original boolean/None interface.
    checker = getattr(procs, "same_process", None)
    if checker is None:
        return same_process, "subfleet.client"
    return checker, "subfleet.procs"


def cmd_runs_reap(args: argparse.Namespace) -> int:
    """Report jobs whose recorded runner is provably gone (C-4.2, C-5.3).

    The store is the daemon's to write (C-3.4), so `reap` names the orphans and
    the command that finalizes them rather than editing rows behind the daemon.
    """
    checker, source = _same_process()
    daemon_up = True
    down: Exception | None = None
    try:
        _client(args).call("daemon.status", {})
    except (DaemonUnavailable, ProtocolError) as exc:
        daemon_up, down = False, exc
        _note_offline_reason(exc)
    except DaemonError:
        pass                              # it answered, so it is there
    try:
        # A turn's runner can be orphaned like any job's (C-4.2), so reap sees turns too.
        rows = _offline(args).list_jobs(running=True, last=500, include_turns=True)
    except OfflineUnavailable as exc:
        if daemon_up:
            return fail(Exit.OPERATIONAL,
                        f"runs reap: the daemon is running but its store is not "
                        f"readable from here: {exc}")
        return _daemon_down(exc, down)
    orphans: list[dict[str, Any]] = []
    for row in rows:
        pid = row.get("guardian_pid")
        alive = checker(pid, row.get("boot_id"), row.get("proc_start")) if pid else None
        if alive is False:
            orphans.append({"job_id": row.get("job_id"), "state": row.get("state"),
                            "attempt_id": row.get("attempt_id"), "pid": pid,
                            "verdict": "runner is gone"})
        elif pid is None:
            orphans.append({"job_id": row.get("job_id"), "state": row.get("state"),
                            "attempt_id": row.get("attempt_id"), "pid": None,
                            "verdict": "no runner recorded yet"})
    if args.json:
        for orphan in orphans:
            emit(orphan)
        return int(Exit.OK)
    note(f"{PROG} runs reap: identity checked with {source}; "
         f"{len(rows)} live job(s), {len(orphans)} orphan(s)")
    for orphan in orphans:
        out(f"{orphan['job_id']} {orphan['state']} {orphan['verdict']}"
            + (f" (pid {orphan['pid']})" if orphan["pid"] else ""))
    if orphans:
        note(f"  the daemon owns finalization: "
             + ("it reconciles these on its next pass" if daemon_up
                else f"continue it: {down.fix}" if isinstance(down, DaemonStopped)
                else f"start it with `{START_DAEMON}`"))
    return int(Exit.OK)


def cmd_bump(args: argparse.Namespace) -> int:
    if args.reason is not None and len(args.reason) > 500:
        return fail(Exit.INVALID_INPUT, "bump: --reason must be at most 500 characters")
    request = protocol.BumpArgs(job_id=args.id, clear=args.clear, reason=args.reason,
                                caller_session=session_id())
    try:
        result = _client(args).call("bump", _asdict(request))
    except DaemonUnavailable as exc:
        return _daemon_down(exc)
    except DaemonError as exc:
        return _daemon_error(exc)
    except ProtocolError as exc:
        return _protocol_failure(exc)
    if args.json:
        emit(result)
    elif args.clear:
        out(f"{args.id}: " + ("bump cleared" if result["cleared"] else "no live bump"))
    else:
        out(render.bump_line(result))
    return int(Exit.OK)


# --- kill (C-7.1, C-17.5) -----------------------------------------------------

def _finished_as(client: Client, job_id: str) -> dict[str, Any]:
    """What `show` says the job became, or nothing when it cannot say (C-7.2, C-16.3)."""
    try:
        shown = client.call("show", _asdict(protocol.ShowArgs(job_id=job_id)))
    except (DaemonUnavailable, DaemonError, ProtocolError):
        return {}
    job = shown.get("job") if isinstance(shown.get("job"), dict) else shown
    return {key: job.get(key) for key in ("state", "rc", "cancel_requested_at")
            if job.get(key) is not None}


def cmd_kill(args: argparse.Namespace) -> int:
    if args.confirm_dead and args.force_release:
        return fail(Exit.INVALID_INPUT,
                    "kill: --confirm-dead and --force-release are exclusive")
    worst = int(Exit.OK)
    killed: list[str] = []
    for job_id in args.ids:
        try:
            client = _client(args)
            # C-16.3: a kill whose answer is lost may have committed (C-7.1), so
            # it is sent once more: `cancel_requested_at` keeps its first value
            # however often a kill is sent, a finished job answers "already
            # finished", and a resolution already done answers "not quarantined".
            result = client.call_settled("kill", _asdict(protocol.KillArgs(
                job_id=job_id, confirm_dead=bool(args.confirm_dead),
                force_release=bool(args.force_release),
                operator_note=args.note, session_id=session_id(), reason=args.reason)), on_lost=_asking_again(
                    "kill", f"sending the kill of {job_id} again, which is safe to repeat "
                            f"(C-7.1)"))
            if result.get("requeried") and result.get("status") in ("already finished",
                                                                    "not quarantined"):
                # The first, unanswered kill may be what finished it (or
                # resolved its quarantine): say what the job became.
                result = {**result, **_finished_as(client, job_id)}
            killed.append(job_id)
            if args.json:
                emit({"job_id": job_id, **result})
            else:
                status = result.get("status") or result.get("action") or "cancel requested"
                if result.get("state"):
                    status += (f" ({result['state']}"
                               + (f", rc {result['rc']}" if result.get("rc") is not None else "") + ")")
                out(f"{job_id} {status}")
                if result.get("requeried"):
                    note("  acknowledged on re-query: the first kill went unanswered and may "
                         "be the one that took effect")
                if result.get("detail"):
                    note(f"  {result['detail']}")
        except OutcomeUnknown as exc:
            # Not refused and not failed: the cancel may be recorded. Not
            # waited on either, because nothing says a cancel was requested.
            worst = max(worst, int(Exit.OPERATIONAL))
            if args.json:
                emit({"job_id": job_id, "outcome": "unknown", "error": str(exc)})
            resolution = ("--confirm-dead" if args.confirm_dead else
                          "--force-release" if args.force_release else None)
            if resolution:
                # A quarantine resolution, not a cancel: plain `kill` would only
                # answer "already finished" and resolve nothing (C-5.7).
                again = f"{PROG} kill {shlex.quote(job_id)} {resolution}" + (
                    f" --note {shlex.quote(args.note)}" if args.note else "")
                note(f"{PROG} kill: {job_id}: outcome unknown: the {resolution} resolution may "
                     f"have been requested, and no answer says whether it was "
                     f"({'; then '.join(exc.reasons)})")
                note(f"  {PROG} runs show {shlex.quote(job_id)} shows whether the attempt is "
                     f"still quarantined; running {again} again is safe (C-16.3)")
            else:
                note(f"{PROG} kill: {job_id}: outcome unknown: the cancel may have been recorded, "
                     f"and no answer says whether it was ({'; then '.join(exc.reasons)})")
                note(f"  {PROG} runs show {shlex.quote(job_id)} shows cancel_requested_at; running "
                     f"{PROG} kill {shlex.quote(job_id)} again is safe (C-7.1)")
        except DaemonUnavailable as down:
            if args.confirm_dead or args.force_release:
                # Both resolutions release leases and record an event, and only
                # the daemon writes rows (C-3.4, C-5.7).
                worst = max(worst, fail(
                    Exit.DAEMON_UNAVAILABLE,
                    f"kill: --{'confirm-dead' if args.confirm_dead else 'force-release'}"
                    f" releases leases and records an event, which only the daemon"
                    f" does ({down})", getattr(down, "fix", START_DAEMON)))
                continue
            _note_offline_reason(down)
            try:
                result = _offline(args).kill(job_id)
            except OfflineUnavailable as exc:
                worst = max(worst, _daemon_down(exc, down))
                continue
            except SchemaTooNew as exc:
                worst = max(worst, fail(exc.code, f"kill: {exc}", exc.fix))
                continue
            except LookupError as exc:
                worst = max(worst, fail(Exit.INVALID_INPUT, f"kill: {exc}"))
                continue
            if args.json:
                if result["action"] == "refused":
                    result.update(refusal(Exit.OPERATIONAL, result["reason"], result.get("fix")))
                emit(result)
            else:
                out(f"{job_id} {result['action']}")
                note(f"  offline: {result['reason']}")
            if result["action"] in {"refused", "failed"}:
                worst = max(worst, int(Exit.OPERATIONAL))
        except DaemonError as exc:
            worst = max(worst, _daemon_error(exc))
        except ProtocolError as exc:
            worst = max(worst, _protocol_failure(exc))
    if args.wait and killed:
        return max(worst, wait_jobs(args, killed, timeout=args.timeout, reached=True))
    return worst


# --- resume (C-17.1) ----------------------------------------------------------

RESUME_PROMPT = ("Reinspect the workspace and continue the work from where the "
                 "previous attempt stopped.")


def _source_lane(source: dict[str, Any]) -> str | None:
    """The lane that owns the source job's provider-side thread (C-12.1).

    A resume is only a resume on the lane that holds the thread or session, and
    the lane id may reach the CLI on the job row, on the accepted attempt, or on
    the last attempt, depending on what the daemon put in `show`.
    """
    accepted = source.get("accepted_attempt_id")
    attempts = rows_of(source.get("attempts"))
    for attempt in attempts:
        if accepted and attempt.get("attempt_id") == accepted and attempt.get("lane_id"):
            return attempt["lane_id"]
    direct = _first(source, "pinned_lane", "lane_id", "lane")
    if direct:
        return str(direct)
    for attempt in reversed(attempts):
        if attempt.get("lane_id"):
            return attempt["lane_id"]
    return None


def cmd_resume(args: argparse.Namespace) -> int:
    """Continue a job on the lane that owns its provider-side thread."""
    try:
        family = caller_family(getattr(args, "caller_family", None))
    except ValueError as exc:
        return fail(Exit.INVALID_INPUT, f"resume: {exc}")
    caller_session, caller_session_kind = session_source(family=family)
    family_aware = family is not None or caller_session_kind is not None
    try:
        client = _client(args)
        _require_review_capabilities(client, subject=family_aware, family=family_aware)
        source = client.call("show", _asdict(protocol.ShowArgs(job_id=args.id)))
    except DaemonUnavailable as exc:
        return _daemon_down(exc)
    except DaemonError as exc:
        return _daemon_error(exc)
    except ProtocolError as exc:
        return _protocol_failure(exc)
    if not source:
        return fail(Exit.INVALID_INPUT, f"resume: no job {args.id!r}")
    # The socket's show response separates the job row from its attempts.
    # Keep the legacy flat shape for older daemons, but never substitute the
    # CLI's cwd when the real job/worktree was inside the envelope.
    if isinstance(source.get("job"), dict):
        source = {**source, **source["job"]}
    if source.get("task") == "review" and family is None and all(_caller_markers(os.environ)):
        return fail(Exit.REFUSED, "resume: cannot identify the review caller family from the process ancestry",
                    "pass --caller-family claude or --caller-family codex")
    exclusions = source.get("exclusions", source.get("exclusions_json", []))
    if isinstance(exclusions, str):
        try:
            exclusions = json.loads(exclusions)
        except (TypeError, ValueError):
            return fail(Exit.OPERATIONAL, "resume: source exclusions are malformed")
    if not isinstance(exclusions, list) or any(not isinstance(item, str) for item in exclusions):
        return fail(Exit.OPERATIONAL, "resume: source exclusions are malformed")
    request_id = args.request_id or str(uuid.uuid4())
    root = _root(args)
    text, error = _inline_prompt(RESUME_PROMPT if args.prompt is None else args.prompt, "resume")
    if error is not None:
        return error
    try:
        prompt_path = stage_prompt(text, request_id, root)
    except OSError as exc:
        return fail(Exit.OPERATIONAL, f"resume: cannot stage the prompt: {exc}")
    submit = protocol.SubmitArgs(
        request_id=request_id,
        kind="resume",
        workdir=source.get("worktree") or source.get("workdir") or os.getcwd(),
        prompt_path=str(prompt_path),
        sandbox=source.get("sandbox") or Sandbox.READ_ONLY.value,
        task=source.get("task"),
        tier=source.get("tier"),
        pinned_model=source.get("pinned_model"),
        exclusions=exclusions,
        pinned_lane=_source_lane(source),
        out_path=str(Path(args.output).expanduser().absolute()) if args.output
                 else source.get("out_path"),
        name=source.get("name"),
        parent_job_id=args.id,
        independent=True,  # a continuation may follow an explicitly cancelled job
        caller_session=caller_session,
        caller_session_kind=caller_session_kind,
        caller_family=family,
        caller_pid=caller_pid(family=family),
        review_subject=source.get("review_subject"),
        review_round=source.get("review_round"),
    )
    minted = not args.request_id
    try:
        if not family_aware:
            _require_review_capability(client, submit)
        result = client.call_settled("submit", _asdict(submit), request_id=request_id,
                                     minted=minted, on_lost=_resubmitting("resume", request_id))
    except OutcomeUnknown as exc:
        if args.json:
            emit({"job_id": None, "request_id": request_id, "resumed_from": args.id,
                  "outcome": "unknown", "error": str(exc)})
        return _submit_unknown("resume", exc, request_id, supplied=not minted)
    except DaemonUnavailable as exc:
        return _daemon_down(exc)
    except DaemonError as exc:
        if exc.reason == "review-same-family":
            return fail(exc.code, str(exc), refusals.RESUME_SAME_FAMILY_FIX)
        return _daemon_error(exc)
    except ProtocolError as exc:
        return _protocol_failure(exc)
    job_id = result.get("job_id") or ""
    if not job_id:
        return fail(Exit.OPERATIONAL, "resume: the daemon returned no job id")
    created, acknowledged = _submitted(result, minted=minted)
    if args.json:
        emit({"job_id": job_id, "run_id": job_id, "request_id": request_id,
              "resumed_from": args.id, "created": created,
              "outcome": "created" if created else "existing",
              "requeried": bool(result.get("requeried"))})
    else:
        out(job_id)
        note(f"{PROG} resume: {job_id} continues {args.id} on lane "
             f"{submit.pinned_lane or '-'}" + acknowledged)
    return int(Exit.OK)


# --- lanes, why, ping ---------------------------------------------------------

def _format_lanes(result: dict[str, Any]) -> str:
    if result.get("lanes") is None:
        return json.dumps(result, indent=1, sort_keys=True, default=str)
    lanes = rows_of(result.get("lanes"))
    if not lanes:
        return "no lanes enrolled — subfleet lanes enroll <credential>"
    lines = [f"{'lane':<12} {'provider':<8} {'account':<30} {'owner':<6} "
             f"{'desktop':<8} {'enabled':<8} {'identity':<12} plan"]
    for lane in lanes:
        lines.append(
            f"{str(lane.get('lane_id') or '-'):<12.12} "
            f"{str(lane.get('provider') or '-'):<8.8} "
            f"{str(lane.get('account_key') or '-'):<30.30} "
            f"{str(lane.get('owner') or '-'):<6.6} "
            f"{('yes' if lane.get('desktop') else 'no'):<8} "
            f"{('yes' if lane.get('enabled', True) else 'no'):<8} "
            f"{str(lane.get('identity_status') or '-'):<12.12} "     # C-10.6
            f"{lane.get('plan') or '-'}")
        for closure in lane.get("closures", result.get("closures", ())):
            if (closure.get("reason") == "operator-hold"
                    and closure.get("lane_id", lane.get("lane_id")) == lane.get("lane_id")):
                lines.append("  " + render.closure_text(closure, home=render.lane_home(lane)))
    return "\n".join(lines)


def _format_transfer(result: dict[str, Any]) -> str:
    """Plan amendment 8: one transfer, both rosters, and what is left to do."""
    lines = [f"{result.get('lane_id')}: {result.get('from')} -> {result.get('to')}"
             + ("  (dry run, nothing written)" if result.get("dry_run") else "")]
    if not result.get("changed"):
        lines.append("already owned by " + str(result.get("to")))
    for edit in result.get("edits") or []:
        mark = "edited" if edit.get("changed") else "unchanged"
        if result.get("dry_run") and edit.get("changed"):
            mark = "would edit"
        lines.append(f"  {mark}: {edit.get('path')}"
                     + (f"  (backup {edit.get('backup')})" if edit.get("backup") else ""))
    if result.get("diff"):
        lines.append(result["diff"].rstrip("\n"))
    for item in result.get("follow_up") or []:
        lines.append(f"  next: {item}")
    if result.get("blocker"):
        lines.append(f"  blocked: {result['blocker']}")
    return "\n".join(lines)


def cmd_lanes(args: argparse.Namespace) -> int:
    action = args.lanes_command or "list"
    if action == "transfer" and args.to not in ("v1", "v2"):
        return fail(Exit.INVALID_INPUT, "lanes transfer: --to must be v1 or v2")
    if action == "hold" and not args.until:
        return fail(Exit.INVALID_INPUT, "lanes hold: --until is required")
    limits = bool(getattr(args, "limits", False))
    note = getattr(args, "note", None)
    if action == "hold":
        # C-9.6 (D-STATUS-SRC1): refused here, before the daemon is asked; the
        # daemon applies the same rule to every hold it writes.
        try:
            note = hold_note(note)
        except ValueError as refused:           # the rule broken, never the note (review r1 of #263)
            return fail(Exit.INVALID_INPUT, f"lanes hold: {refused}")
    elif limits and not (note or "").strip():
        return fail(Exit.INVALID_INPUT, "lanes release --limits: --note is required")
    elif note is not None and not limits:
        return fail(Exit.INVALID_INPUT, "lanes release: --note requires --limits")
    lanes_args = protocol.LanesArgs(
        # Older daemons ignore unknown fields. A distinct action prevents them
        # from releasing operator holds when asked to release guessed limits.
        action="release-limits" if limits else action,
        lane_id=getattr(args, "lane", None),
        credential=getattr(args, "credential", None),
        until=getattr(args, "until", None),
        owner=getattr(args, "to", None),
        dry_run=bool(getattr(args, "dry_run", False)),
        confirm_v1_edit=bool(getattr(args, "confirm_v1_edit", False)),
        note=note,
    )
    try:
        result = _client(args).call("lanes", _asdict(lanes_args))
    except DaemonUnavailable as exc:
        return _daemon_down(exc)
    except DaemonError as exc:
        return _daemon_error(exc)
    except ProtocolError as exc:
        return _protocol_failure(exc)
    return _lanes_result(args, result, note=note)


def _lanes_result(args: argparse.Namespace, result: dict[str, Any], *, note: str | None = None) -> int:
    action = args.lanes_command or "list"
    limits = bool(getattr(args, "limits", False))
    if action == "enroll" and not result.get("enrolled"):
        return fail(Exit.DAEMON_UNAVAILABLE, "the daemon did not enroll the lane; it is older than this CLI",
                    RESTART_DAEMON)
    if action == "release" and not result.get("released"):
        return fail(Exit.DAEMON_UNAVAILABLE, "the daemon did not release the lane; it is older than this CLI",
                    RESTART_DAEMON)
    if action == "transfer" and not isinstance(result.get("transfer"), dict):
        # C-16.2 ignores unknown request fields, so a daemon older than this verb
        # answers the `lanes` op with the roster and no transfer at all. Printing
        # that as a completed no-op would record a canary transfer that never ran.
        return fail(Exit.DAEMON_UNAVAILABLE,
                    "the daemon did not perform the transfer; it is older than this CLI",
                    RESTART_DAEMON)
    if limits and not isinstance(result.get("limits_released"), list):
        return fail(Exit.DAEMON_UNAVAILABLE,
                    "the daemon did not release guessed limits; it is older than this CLI",
                    RESTART_DAEMON)
    if action == "hold" and note is not None and result.get("held") and "note" not in result:
        # A daemon before D-STATUS-SRC1 holds the lane and drops the note.
        return fail(Exit.DAEMON_UNAVAILABLE, "the daemon recorded the hold without its note; "
                    "it is older than this CLI", RESTART_DAEMON)
    if action == "hold":
        if not result.get("held"):
            return fail(Exit.DAEMON_UNAVAILABLE, "the daemon did not hold the lane; it is older than this CLI",
                        RESTART_DAEMON)
        closure = next((row for row in result.get("closures", ())
                        if row.get("lane_id") == args.lane and row.get("scope") == "account"
                        and row.get("reason") == "operator-hold"), None)
        if closure is None:
            return fail(Exit.NO_LANE, "the hold is not in force; the daemon returned no active stored hold")
        if "kept" not in result:
            # #263 returns the stored row but has no kept flag and echoes the
            # requested note at the top level. The row remains the authority.
            stored_note = hold_note_of(closure.get("source_event"))
            result["kept"] = (render.instant(closure["until_at"]) != render.instant(timestamp(args.until.strip()))
                              or stored_note != note)
            result["note"] = stored_note
    if args.json:
        emit(result)
        return int(Exit.OK)
    if action == "transfer":
        out(_format_transfer(result["transfer"]))
        return int(Exit.OK)
    if action == "enroll":
        row = result["enrolled"]
        out(f"{row.get('lane_id')}  {row.get('provider')}  {row.get('account_key')}  owner={row.get('owner')}"
            f"  label={row.get('label') or '-'}  home={row.get('home') or '-'}")
        return int(Exit.OK)
    if action in ("hold", "release"):
        if action == "hold":
            lane = next((row for row in result.get("lanes", ()) if row.get("lane_id") == args.lane), closure)
            out(render.closure_text(closure, home=render.lane_home(lane)))
            if result.get("kept"):
                out("the stored until and note were kept; this call's until and note were not applied")
        else:
            out(f"{action}: {result.get('released')}")
        if limits:
            out(f"guessed limits released: {len(result['limits_released'])}")
            if result.get("limits_reported"):
                out(f"reported clocks kept: {len(result['limits_reported'])}; cannot release by hand")
        return int(Exit.OK)
    out(_format_lanes(result))
    return int(Exit.OK)


def cmd_tasks(args: argparse.Namespace) -> int:
    """C-11.10: list, hold or release one task or the workspace-write sandbox.

    The daemon decides (the task names are its policy's); a note or an end this
    CLI can already tell is wrong is refused here, before anything is sent."""
    action = args.tasks_command or "list"
    until, note_text = getattr(args, "until", None), getattr(args, "note", None)
    prefix = getattr(args, "if_note_prefix", None)
    if prefix is not None:
        try:
            if task_holds.note_text(prefix) != prefix:
                raise ValueError("prefix has surrounding spaces")
        except ValueError:
            return fail(Exit.INVALID_INPUT, "task-hold-note: --if-note-prefix must be one line of printable "
                        f"characters, at most {task_holds.NOTE_MAX}, with no credential or surrounding spaces")
    if action == "hold":
        if not (until or "").strip():
            return fail(Exit.INVALID_INPUT, "tasks hold: --until is required")
        try:
            task_holds.instant(until.strip())
        except (ValueError, OverflowError):
            return fail(Exit.INVALID_INPUT, "tasks hold: --until must be an ISO 8601 instant")
        if not isinstance(note_text, str) or not note_text.strip(" "):
            return fail(Exit.INVALID_INPUT, "tasks hold: --note is required")
        try:
            task_holds.note_text(note_text)     # the daemon's own rule: controls anywhere, then spaces
        except ValueError:
            return fail(Exit.INVALID_INPUT, "tasks hold: --note must be one line of printable characters, "
                                            f"at most {task_holds.NOTE_MAX}, with no credential")
        if prefix is not None and not task_holds.note_text(note_text).startswith(prefix):
            return fail(Exit.INVALID_INPUT, "task-hold-note: tasks hold --note must start with --if-note-prefix")
    request = protocol.TasksArgs(action=action, task=getattr(args, "task", None), until=until, note=note_text)
    payload = _asdict(request)
    # An unconditional call keeps the old wire shape, even as TasksArgs grows.
    payload.pop("if_note_prefix", None)
    payload.pop("sandbox", None)
    if getattr(args, "sandbox", None) is not None:
        payload["sandbox"] = args.sandbox
    if prefix is not None:
        # Old daemons refuse these actions before opening a transaction, so a
        # restart or retry can never turn a conditional call into a plain write.
        payload["action"] = f"{action}-if"
        payload["if_note_prefix"] = prefix
    try:
        client = _client(args)
        if "sandbox" in payload:
            # A v1 daemon accepts this target but lets writable turns and taskless
            # jobs through. Require coverage of all writers before sending either action.
            capability = protocol.TASKS_SANDBOX_V2_CAPABILITY
            if capability not in _daemon_capabilities(client):
                return fail(Exit.CLI_TOO_OLD,
                            f"task-hold-capability: tasks {action} --sandbox needs daemon capability "
                            f"`{capability}`; this daemon cannot hold all writable jobs and turns",
                            RESTART_DAEMON, refused="task-hold-capability", capability=capability)
        try:
            result = client.call("tasks", payload)
        except DaemonError as exc:
            if prefix is not None and exc.code == Exit.INVALID_INPUT:
                capability = protocol.TASKS_IF_NOTE_PREFIX_V2_CAPABILITY
                if capability not in _daemon_capabilities(client):
                    return fail(Exit.CLI_TOO_OLD,
                                "task-hold-capability: tasks --if-note-prefix needs daemon capability "
                                f"`{capability}`; this daemon refused the conditional action",
                                RESTART_DAEMON, refused="task-hold-capability", capability=capability)
            raise
    except DaemonUnavailable as exc:
        return _daemon_down(exc)
    except DaemonError as exc:
        if exc.reason == "task-hold-condition":
            return fail(exc.code, f"task-hold-condition: {exc}", exc.fix, refused=exc.reason,
                        task_hold=exc.details["task_hold"] if exc.details else None)
        if protocol.UNKNOWN_OP in str(exc):
            return fail(Exit.DAEMON_UNAVAILABLE, "the daemon does not hold tasks; it is older than this CLI",
                        RESTART_DAEMON)
        return _daemon_error(exc)
    except ProtocolError as exc:
        return _protocol_failure(exc)
    if args.json:
        emit(result)
        return int(Exit.OK)
    if action == "hold":
        hold = result.get("task_hold") if isinstance(result.get("task_hold"), dict) else {}
        target = f"sandbox {hold['sandbox']}" if hold.get("sandbox") else hold.get("task")
        out(f"held: {target} until {hold.get('until')} ({hold.get('note')})")
        replaced = result.get("replaced")
        if isinstance(replaced, dict):
            out(f"replaced: the hold until {replaced.get('until')} ({replaced.get('note')})")
    elif action == "release":
        out(f"released: {result.get('released')}"
            + ("" if result.get("was_held") else " (no hold was in force)")
            + f"; {int(as_number(result.get('woken')) or 0)} waiting jobs queued again")
    else:
        holds = rows_of(result.get("task_holds"))
        out("\n".join(render.task_hold_line(hold) for hold in holds) if holds else "no task holds")
    return int(Exit.OK)


def cmd_why(args: argparse.Namespace) -> int:
    if not args.id and not args.task:
        return fail(Exit.INVALID_INPUT, "why: name a job id, or --task T --tier X")
    if args.task and not args.tier:
        return fail(Exit.INVALID_INPUT, "why: --tier is required with --task")
    try:
        family = _review_caller_family(args.task, getattr(args, "caller_family", None)) if not args.id else None
    except ValueError as exc:
        return fail(Exit.INVALID_INPUT, f"why: {exc}")
    except ProtocolError as exc:
        return _protocol_failure(exc)
    why = protocol.WhyArgs(job_id=args.id, task=args.task, tier=args.tier,
                           pinned_model=_normalize_pin(args.m, "why"), exclusions=list(args.exclude or []),
                           allow_desktop=bool(args.allow_desktop), caller_family=family,
                           allow_same_family=bool(getattr(args, "allow_same_family", False)))
    try:
        client = _client(args)
        _require_review_capabilities(
            client, family=not args.id and (why.allow_same_family or (args.task == "review" and family is not None)))
        result = client.call("why", _asdict(why) | {"activity": True})
    except DaemonUnavailable as exc:
        return _daemon_down(exc)
    except DaemonError as exc:
        return _daemon_error(exc)
    except ProtocolError as exc:
        return _protocol_failure(exc)
    if args.json:
        emit(result)
        return int(Exit.OK)
    # C-6.11: a job with no decision is still answered. A daemon that predates
    # `queue` sends `decision: null` with a `text`; neither prints as "null".
    lines = [str(line) for line in result.get("queue") or () if isinstance(line, str)]
    decision = (result["decision"] if "decision" in result else
                result if {"chain", "evaluations", "chosen_lane"} & set(result) else None)
    # C-6.12: a refusal at admission, or an evaluation that raised, is the answer.
    if result.get("refused"):
        lines.append(f"Refused at admission: {result['refused']}")
    if isinstance(decision, dict):
        lines.append(_format_decision(decision))
    elif not lines:
        lines.append(str(result.get("text") or "No decision recorded."))
    elif result.get("route_error"):
        lines.append(f"Decision: none; this job's route could not be evaluated: {result['route_error']}")
    elif not result.get("refused"):
        lines.append("No decision recorded.")
    # D-SHUT1: routing fields alone omit why the last attempt was rejected.
    if result.get("attempt_explanation"):
        lines.append(result["attempt_explanation"])
    lines.extend(render.attempt_activity(rows_of(result.get("attempts"))))
    out("\n".join(lines))
    return int(Exit.OK)


def _ping_stdin_wait_s(env: dict[str, str] | None = None) -> float:
    """C-17.9: a finite, selectable deadline, with the original #35 override."""
    env = os.environ if env is None else env
    try:
        value = float((env.get(PING_STDIN_WAIT_ENV) or "").strip())
    except ValueError:
        return PING_STDIN_WAIT_S
    if not math.isfinite(value) or not 0 <= value <= PING_STDIN_WAIT_MAX_S:
        return PING_STDIN_WAIT_S
    return value


def _stdin_bytes(stream: Any, wait_s: float, *, whole: bool = False) -> bytes | str:
    """Read stdin through EOF or a pipe's deadline, never waiting for its writer.

    A total deadline also bounds continuous writers. Files are read directly;
    other accepted descriptors must be readable before each read. A readiness
    error propagates instead of authorizing an unbounded fallback read. With
    `whole`, a pipe that has not reached EOF by the deadline is an error too:
    half a prompt must not pass for the prompt.
    """
    try:
        fd = stream.fileno()
    except (AttributeError, OSError, ValueError):
        if isinstance(stream, io.TextIOWrapper) and isinstance(stream.buffer, io.BytesIO):
            stream = stream.buffer
        if not isinstance(stream, (io.StringIO, io.BytesIO)):
            raise ValueError("stdin has no readable file descriptor") from None
        data = stream.read(STDIN_MAX_BYTES + 1)
        if len(data) > STDIN_MAX_BYTES:
            raise ValueError(f"stdin exceeds {STDIN_MAX_BYTES} bytes/characters")
        return data
    mode = os.fstat(fd).st_mode
    regular = stat.S_ISREG(mode)
    pipe = stat.S_ISFIFO(mode) or stat.S_ISSOCK(mode)
    if not (regular or pipe or stat.S_ISCHR(mode)):
        raise ValueError("stdin is neither a pipe, socket, regular file nor character device")
    deadline = time.monotonic() + wait_s
    chunks: list[bytes] = []
    size = 0
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0 and chunks:
            if pipe and not whole:
                break
            raise ValueError(f"stdin did not reach EOF within {wait_s:g}s")
        if not regular and not select.select([fd], [], [], max(0.0, remaining))[0]:
            if chunks and not whole:
                break
            if chunks:
                raise ValueError(f"stdin did not reach EOF within {wait_s:g}s")
            raise TimeoutError(f"stdin is an open pipe or device with no data within {wait_s:g}s")
        chunk = os.read(fd, min(65536, STDIN_MAX_BYTES + 1 - size))
        if not chunk:
            break
        chunks.append(chunk)
        size += len(chunk)
        if size > STDIN_MAX_BYTES:
            raise ValueError(f"stdin exceeds {STDIN_MAX_BYTES} bytes")
    return b"".join(chunks)


def _stdin_message(stream: Any = None, wait_s: float | None = None, *,
                   health_check: bool = False, whole: bool = False) -> tuple[str | None, str | None]:
    """C-17.9: a finite stdin message, or the reason it could not be read.

    Empty EOF remains an empty message: release's ping uses it as a health
    check. Ping also allows a missing stream or terminal as an empty health
    check; the isatty observation still goes through the same error handling.
    `whole` is for a prompt: read to EOF and decoded strictly, or not at all.
    """
    stream = sys.stdin if stream is None else stream
    if stream is None:
        return ("", None) if health_check else (None, "stdin is closed")
    try:
        if stream.isatty():
            return ("", None) if health_check else (None, "stdin is a terminal")
        data = _stdin_bytes(stream, _ping_stdin_wait_s() if wait_s is None else wait_s, whole=whole)
        if whole and isinstance(data, bytes):
            return data.decode("utf-8"), None
    except (AttributeError, OSError, ValueError, OverflowError) as exc:
        return None, f"stdin could not be read: {exc}"
    return (data.decode("utf-8", "replace") if isinstance(data, bytes) else data), None


def cmd_ping(args: argparse.Namespace) -> int:
    """C-15.8: the session named, else this Claude session, else none: the daemon
    then addresses `alerts.operator_session`, or refuses text addressed to no one.
    With no text it is a liveness question, answered `pong`."""
    target = args.session or session_id()
    if args.text:
        text = " ".join(args.text)
    else:
        text, reason = _stdin_message(health_check=True)
        if text is None:
            return fail(Exit.INVALID_INPUT, f"ping: cannot read the message: {reason}",
                        "subfleet ping [--session ID] TEXT; subfleet daemon status checks daemon health")
    if not text.strip():
        text = ""
    try:
        result = _client(args).call(
            "ping", _asdict(protocol.PingArgs(text=text, session_id=target)))
    except DaemonUnavailable as exc:
        return _daemon_down(exc)
    except DaemonError as exc:
        return _daemon_error(exc)
    except ProtocolError as exc:
        return _protocol_failure(exc)
    if args.json:
        emit(result)
        return int(Exit.OK)
    if not text:
        out(f"pong from subfleet {result.get('version')}")
        return int(Exit.OK)
    # The daemon names the session it chose (C-15.8: the operator's, when none was named).
    recipient = result.get("name") or result.get("session_id") or target
    if result.get("delivered"):
        out(f"delivered to {recipient}")
        return int(Exit.OK)
    out(f"parked for {recipient}")
    note(f"  {result.get('reason') or 'the session has no live inbox'}")
    return int(Exit.OK)


# --- notices (C-15.8; v1's spelling, C-17.1) ----------------------------------

UNRESOLVED_NOTICE_STATES = ("pending", "offered")


def format_notices(rows: list[dict[str, Any]], *, resolved: bool) -> str:
    """Each session's notices under one heading; one line per notice, its first line."""
    if not rows:
        return f"{PROG} notices: " + ("none recorded" if resolved else "nothing unresolved")
    lines: list[str] = []
    groups: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        groups.setdefault(str(row.get("session_id") or ""), []).append(row)
    for session, group in groups.items():
        service = sum(1 for row in group if int(row.get("notice_id") or 0) < 0)
        lines.append(f"{session or '(no session)'}: {len(group)} notice(s), "
                     f"{len(group) - service} job, {service} service")
        for row in group:
            subject = str(row.get("text") or "").split("\n", 1)[0]
            lines.append(f"  {row.get('notice_id'):>8} {str(row.get('state') or '-'):<12} "
                         f"{str(row.get('created_at') or '-'):<20} {subject}")
    return "\n".join(lines)


def cmd_notices(args: argparse.Namespace) -> int:
    """C-15.8: every inbox and where each notice stands; acknowledge or withdraw one.

    Listing is read-only and marks nothing, so a session whose inbox is listed
    is still shown its notices by its own hooks. `--ack` and `--withdraw` act on
    exactly the unresolved notices the listing returned for one session.
    """
    action = "ack" if args.ack else "withdraw" if args.withdraw else None
    if action and not args.session:
        return fail(Exit.INVALID_INPUT, f"notices: --{action} acts on one inbox and needs --session ID",
                    f"see every inbox first: {PROG} notices")
    if args.reason is not None and action != "withdraw":
        return fail(Exit.INVALID_INPUT, "notices: --reason is the withdrawal's reason; it needs --withdraw")
    listing = protocol.NoticeListArgs(session_id=args.session, resolved=bool(args.all) and not action)
    try:
        client = _client(args)
        rows = rows_of(client.call("notice.list", _asdict(listing)).get("notices"))
    except DaemonUnavailable as exc:
        if action:
            return _daemon_down(exc)
        _note_offline_reason(exc)
        try:
            rows = _offline(args).notices(listing.session_id, resolved=listing.resolved)
        except OfflineUnavailable as missing:
            return _daemon_down(missing, exc)
        note(f"{PROG} notices: offline — read from the store")
    except DaemonError as exc:
        return _daemon_error(exc)
    except ProtocolError as exc:
        return _protocol_failure(exc)
    if not action:
        if args.json:
            emit({"notices": rows})
        else:
            out(format_notices(rows, resolved=listing.resolved))
        return int(Exit.OK)

    open_rows = [row for row in rows if row.get("state") in UNRESOLVED_NOTICE_STATES
                 and isinstance(row.get("notice_id"), int)]
    try:
        if action == "ack":
            ids = [row["notice_id"] for row in open_rows]
            answer = (client.call("notice.ack", _asdict(protocol.NoticeAckArgs(
                session_id=args.session, notice_ids=ids,
                fingerprints=[notice_fingerprint(row) for row in open_rows]))) if ids else {})
            # A daemon that predates C-15.8 answers without the two lists.
            result = {"session_id": args.session,
                      "acknowledged": answer.get("acknowledged", ids) if ids else [],
                      "kept": answer.get("kept", []) if ids else []}
        else:
            service = [row for row in open_rows if row["notice_id"] < 0]
            ids = [row["notice_id"] for row in service]
            jobs = [row["notice_id"] for row in open_rows if row["notice_id"] >= 0]
            result = (client.call("notice.withdraw", _asdict(protocol.NoticeWithdrawArgs(
                session_id=args.session, notice_ids=ids, reason=args.reason,
                fingerprints=[notice_fingerprint(row) for row in service]))) if ids
                else {"session_id": args.session, "withdrawn": [], "kept": []})
            result["job_notices_left"] = jobs
    except DaemonUnavailable as exc:
        return _daemon_down(exc)
    except DaemonError as exc:
        return _daemon_error(exc)
    except ProtocolError as exc:
        return _protocol_failure(exc)
    if args.json:
        emit(result)
        return int(Exit.OK)
    if action == "ack":
        out(f"acknowledged {len(result['acknowledged'])} notice(s) for {args.session}")
        if result["kept"]:
            note(f"  {len(result['kept'])} no longer the notice listed, or acknowledged already, and kept")
        return int(Exit.OK)
    out(f"withdrew {len(result.get('withdrawn') or [])} service notice(s) for {args.session}")
    if result.get("kept"):
        note(f"  {len(result['kept'])} no longer unresolved when the withdrawal ran, and kept")
    if result["job_notices_left"]:
        note(f"  {len(result['job_notices_left'])} job notice(s) left: a job's notice is acknowledged, "
             f"never withdrawn — {PROG} notices --session {args.session} --ack")
    return int(Exit.OK)


# --- daemon control (C-5.8) ---------------------------------------------------

def _daemond_argv(root: Path) -> list[str]:
    """How to start `subfleetd`, honouring an explicit override for tests."""
    from .home_paths import checked_override
    override = checked_override("SUBFLEET_DAEMON_BIN", (os.environ.get("SUBFLEET_DAEMON_BIN") or "").strip())
    if override:
        return [override, "--state-root", str(root)]
    # `-E -P`: the daemon must import this package whatever PYTHON* variables the
    # installing shell inherited (v1's wrapper exports PYTHONPATH=<v1 checkout>
    # to everything it launches; decisions memo 2026-09-05 §3). A console script
    # found on PATH or beside the interpreter is run through the interpreter for
    # the same reason instead of being exec'd on its own shebang.
    isolated = [sys.executable, "-E", "-P"]
    found = shutil.which("subfleetd")
    if found:
        return [*isolated, found, "--state-root", str(root)]
    sibling = Path(sys.executable).parent / "subfleetd"
    if sibling.exists():
        return [*isolated, str(sibling), "--state-root", str(root)]
    return [*isolated, "-m", "subfleet.daemon", "--state-root", str(root)]


# Historical exclusions retained for compatibility consumers. Daemon startup
# selects from launch_env's allowlist, policy names and the lanes' credential
# references; this tuple no longer defines the environment boundary (C-12.3/4, D-ENV1).
STRIPPED_ENV = ("ANTHROPIC_API_KEY", "CODEX_API_KEY", "OPENAI_API_KEY",
                "CLAUDE_CODE_OAUTH_TOKEN", "CLAUDECODE", "CLAUDE_CODE_SESSION_ID",
                "CLAUDE_CODE_ENTRYPOINT", "CLAUDE_PID", "SUBFLEET_RUN_DETACH",
                *GIT_LOCATION_ENV, "GIT_INDEX_FILE", *GIT_PATHSPEC_ENV)


def _startup_lanes(root: Path) -> list:
    """D-ENV1: env-kind lanes from the seed roster and the store, as the daemon
    will hold them once it has seeded `lanes.json` (`credentials.startup_lanes`).

    The store may hold lanes the file no longer lists; either may be absent.
    """
    try:
        roster = json.loads((root / "lanes.json").read_bytes())
    except (OSError, ValueError):
        roster = []
    if isinstance(roster, dict):
        roster = roster.get("lanes", [])
    rows = [row for row in roster if isinstance(row, dict)] if isinstance(roster, list) else []
    return startup_lanes(rows, _lane_rows(root) or [])


def daemon_env(root: Path, *, notes: list[str] | None = None) -> dict[str, str]:
    """The started daemon's environment, after the checks daemon startup runs too.

    A refused policy or lanes.json row raises `PolicyError`. A stored lane the
    check refuses is held, not fatal (review r4, P2-1), and a refused row for a
    lane already stored is ignored (review r5, P3-1): each such lane's one
    warning is added to `notes`.
    """
    policy_path = root / "policy.json"
    policy = load_policy(policy_path) if policy_path.exists() else {}
    lanes = _startup_lanes(root)
    found = check_lane_credentials(policy, policy_path, lanes)
    if notes is not None:
        notes.extend(startup_notes(found))
    # The daemon holds each env-kind lane credential so it can resolve it; every
    # launch withholds them, and each lane receives only its own (D-ENV1). A held
    # lane's variable is no credential, so it is not passed by name.
    references = {name for _, name, _ in lanes if not refused_reference(name)}
    return build_environment({"SUBFLEET_HOME": str(root)},
                             pass_names=(*policy.get("env", {}).get("pass", ()), *sorted(references)))


def lanes_json_refusals(root: Path) -> list[tuple[Any, str]]:
    """D-ENV2 (review r5 of #222): the install check's rows, from `lanes.json` alone.

    Each env-kind row whose variable some launch inherits or the session probe
    reads (`credentials.refused_rows`), as (lane id, variable). Nothing else is
    read: not the store, the policy, the daemon's socket or any variable's
    value, so it can run against a live install before an upgrade. A missing
    file lists nothing; anything at its name that is not a regular file of
    JSON raises `OSError` or `ValueError`.
    """
    from .sessions.transcripts import read_regular
    try:
        data = read_regular(root / "lanes.json")
    except FileNotFoundError:
        return []
    roster = json.loads(data)
    if isinstance(roster, dict):
        roster = roster.get("lanes", [])
    if not isinstance(roster, list):
        raise ValueError("lanes.json holds no list of lane rows")
    return refused_rows(roster)


def _daemon_start_check(args: argparse.Namespace, root: Path) -> int:
    """`daemon start --check` (D-ENV2): list each env-kind lanes.json row whose
    variable some launch inherits, by lane and variable only, and start nothing.

    Exit 2 when it lists any, as startup would for such a row naming a new lane;
    for a lane the store already holds, startup ignores the row instead. The
    check cannot tell which, since it never reads the store.

    A row's lane id and variable are lanes.json's own text, so each is printed
    as `daemon start` prints its refusal of the same row, scrubbed (C-25.7;
    review r1 of #248, P3-2), in text and in `--json` alike.
    """
    from . import daemon_log
    path = root / "lanes.json"
    try:
        found = lanes_json_refusals(root)
    except (OSError, ValueError) as exc:
        return fail(Exit.INVALID_INPUT, f"daemon start --check: cannot read {path} ({exc.__class__.__name__})",
                    "repair lanes.json, or remove it")
    rows = [(daemon_log.scrubbed(str(lane_id)), daemon_log.scrubbed(name)) for lane_id, name in found]
    if getattr(args, "json", False):
        result = {"lanes_json": str(path), "refused": [{"lane_id": lane_id, "variable": name}
                                                       for lane_id, name in rows]}
        if rows:
            result.update(refusal(Exit.INVALID_INPUT, "daemon start --check: refused lane variables",
                                  LANE_REFERENCE_FIX))
        emit(result)
    else:
        for lane_id, name in rows:
            out(f"{lane_id} {name}")
    if not found:
        note(f"{PROG} daemon start --check: no env-kind row of {path} names a variable some launch inherits")
        return int(Exit.OK)
    note(f"{PROG} daemon start --check: {len(found)} env-kind row{'s' * (len(found) > 1)} of {path} "
         f"name{'s' * (len(found) == 1)} a variable some launch inherits or the session probe reads, which "
         "cannot hold one lane's credential. At startup such a row stops the daemon (exit 2) when the store "
         "has no lane by its id; when it has one, the row is ignored, and that lane is held if its own "
         "variable is refused too")
    note(f"  fix: {LANE_REFERENCE_FIX}")
    return int(Exit.INVALID_INPUT)


def _log_tail(path: Path, lines: int = 20) -> str:
    """daemon.log's last `lines` lines, for a person's terminal (C-25.7): the file's
    text scrubbed as the daemon's handler scrubs a record, cut to its bound first,
    whoever wrote it, its lines kept (`daemon_log.scrubbed_tail`), each behind a
    margin added after the scrub."""
    from . import daemon_log
    try:
        text = path.read_text(errors="replace")
    except OSError:
        return f"(no {path})"
    tail = daemon_log.scrubbed_tail(text, lines)
    return "\n".join(f"  | {line}" for line in tail) or f"(empty {path})"


def _daemon_alive(client: Client, *, timeout: float = 3.0) -> bool:
    try:
        client.call("daemon.status", {}, timeout=timeout)
    except DaemonStopped:
        raise
    except (DaemonUnavailable, ProtocolError):
        return False
    except DaemonError:
        return True                      # it answered, so it is there
    return True


def _daemon_success(args: argparse.Namespace, **fields: Any) -> int:
    if getattr(args, "json", False):
        emit({"ok": True, **fields})
    return int(Exit.OK)


def _daemon_start_failure(root: Path, message: str) -> int:
    code = fail(Exit.DAEMON_UNAVAILABLE, message, f"{PROG} daemon logs")
    note(_log_tail(root / LOG_NAME))
    return code


def cmd_daemon_start(args: argparse.Namespace) -> int:
    root = _root(args)
    if getattr(args, "check", False):
        return _daemon_start_check(args, root)      # D-ENV2: reads lanes.json and nothing else
    client = Client(root)
    stopped = client.stopped_holder()
    if stopped is not None:
        return _daemon_down(stopped)
    if _daemon_alive(client):
        info = client.lock_info() or {}
        note(f"{PROG} daemon: already running"
             + (f" (pid {info.get('pid')})" if info.get("pid") else ""))
        return _daemon_success(args, pid=info.get("pid"), already_running=True)
    try:
        root.mkdir(parents=True, exist_ok=True)
        os.chmod(root, 0o700)
    except OSError as exc:
        return fail(Exit.OPERATIONAL, f"daemon start: cannot create {root}: {exc}")
    held: list[str] = []
    # C-25.7: a refusal names the policy's or the roster's own text, so it is
    # printed as the daemon's handler would write it, scrubbed.
    from . import daemon_log
    try:
        env = daemon_env(root, notes=held)
    except PolicyError as exc:
        return fail(Exit.INVALID_INPUT, daemon_log.scrubbed(str(exc)))
    for text in held:
        note(daemon_log.scrubbed(f"{PROG} daemon start: {text}"))
    argv = _daemond_argv(root)
    log_path = root / LOG_NAME
    try:
        log = open(log_path, "ab")
    except OSError as exc:
        return fail(Exit.OPERATIONAL, f"daemon start: cannot open {log_path}: {exc}")
    try:
        with open(os.devnull, "rb") as devnull:
            child = subprocess.Popen(argv, stdin=devnull, stdout=log, stderr=log,
                                     start_new_session=True, cwd=str(root),
                                     env=env)
    except OSError as exc:
        log.close()
        return fail(Exit.OPERATIONAL,
                    f"daemon start: cannot launch {' '.join(argv)}: {exc}")
    log.close()
    deadline = time.monotonic() + 10.0
    while time.monotonic() < deadline:
        if _daemon_alive(Client(root), timeout=min(3.0, max(0.0, deadline - time.monotonic()))):
            info = Client(root).lock_info() or {}
            pid = info.get("pid") or child.pid
            if not getattr(args, "json", False):
                out(str(pid))
            note(f"{PROG} daemon: started (pid {pid}), socket {root / SOCKET_NAME}")
            return _daemon_success(args, pid=pid, already_running=False)
        if child.poll() not in (None, 0):
            break                        # a real failure; a double fork exits 0
        time.sleep(0.05)
    message = f"daemon start: {root / SOCKET_NAME} did not appear within 10s"
    if child.poll() not in (None, 0):
        message += f"; {' '.join(argv)} exited {child.returncode}"
    return _daemon_start_failure(root, message)


def cmd_daemon_stop(args: argparse.Namespace) -> int:
    import signal as _signal
    root = _root(args)
    client = Client(root)
    info = client.lock_info()
    if info is None:
        note(f"{PROG} daemon: not running (no {client.lock_path})")
        return _daemon_success(args, stopped=True)
    pid = info.get("pid")
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return fail(Exit.OPERATIONAL,
                    f"daemon stop: {client.lock_path} records no usable pid")
    # One snapshot: re-reading the lock could verify a NEW daemon's identity and
    # then signal the pid from the old read (C-5.4).
    alive = same_process(pid, info.get("boot_id"), info.get("proc_start"))
    if alive is False:
        note(f"{PROG} daemon: not running (stale lock for pid {pid})")
        return _daemon_success(args, stopped=True)
    if alive is None:
        return fail(Exit.OPERATIONAL,
                    f"daemon stop: cannot verify that pid {pid} is the recorded "
                    f"daemon (C-5.3); refusing to signal it")
    try:
        os.kill(pid, _signal.SIGTERM)
    except OSError as exc:
        return fail(Exit.OPERATIONAL, f"daemon stop: SIGTERM to {pid} failed: {exc}")
    note(f"{PROG} daemon: SIGTERM sent to pid {pid}")
    # Wait on the identity we signalled, not on daemon.lock: a daemon that
    # cleans up removes the lock, and a missing lock is not evidence of an exit.
    # C-5.8a: a daemon whose stop cannot drain ends itself STOP_GRACE_S after it
    # handles the signal, so wait past that before deciding it never will.
    if _wait_for_exit(pid, info, DAEMON_STOP_WAIT_S):
        note(f"{PROG} daemon: stopped")
        return _daemon_success(args, stopped=True)
    # Still the process we signalled, so its own bound did not end it: it never
    # armed (a thread held the GIL through the signal), it could not run, or the
    # daemon predates C-5.8a. End it as launchd's ExitTimeOut would, after
    # checking the identity again (C-5.4).
    alive = same_process(pid, info.get("boot_id"), info.get("proc_start"))
    if alive is False:
        note(f"{PROG} daemon: stopped")
        return _daemon_success(args, stopped=True)
    if alive is None:
        return fail(Exit.OPERATIONAL,
                    f"daemon stop: pid {pid} is still running {DAEMON_STOP_WAIT_S:g}s after "
                    f"SIGTERM and its identity can no longer be verified (C-5.3); not killing it")
    try:
        os.kill(pid, _signal.SIGKILL)
    except OSError as exc:
        return fail(Exit.OPERATIONAL, f"daemon stop: SIGKILL to {pid} failed: {exc}")
    note(f"{PROG} daemon: pid {pid} was still running {DAEMON_STOP_WAIT_S:g}s after SIGTERM; "
         f"its own stop bound (C-5.8a) did not end it, so sent SIGKILL")
    return _daemon_stop_result(args, pid, _wait_for_exit(pid, info, DAEMON_KILL_WAIT_S))


def _daemon_stop_result(args: argparse.Namespace, pid: int, stopped: bool) -> int:
    if not stopped:
        return fail(Exit.OPERATIONAL, f"daemon: pid {pid} has not exited even after SIGKILL")
    note(f"{PROG} daemon: stopped")
    return _daemon_success(args, stopped=True)


#: C-5.8a: how long `daemon stop` waits for a daemon to end itself, and then for
#: the SIGKILL it sends when it has not.
DAEMON_STOP_WAIT_S = STOP_GRACE_S + STOP_BACKSTOP_S
DAEMON_KILL_WAIT_S = 5.0


def _wait_for_exit(pid: int, info: dict, seconds: float) -> bool:
    """True once the recorded identity is gone (C-5.3), False after `seconds`."""
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if same_process(pid, info.get("boot_id"), info.get("proc_start")) is False:
            return True
        time.sleep(0.1)
    return False


def cmd_daemon_stacks(args: argparse.Namespace) -> int:
    """`daemon stacks`: every daemon thread's Python stack, from daemon.log (C-3.6).

    Sends SIGUSR1, which the daemon's `faulthandler` answers from its signal
    handler, so this works when the daemon answers nothing on its socket. Only
    to a daemon whose `daemon.lock` says `stack_dumps`: SIGUSR1's default action
    ends a process, and a daemon built before the flag, or one not yet (or no
    longer) holding its handler, has no other defence against it.
    """
    import signal as _signal
    root = _root(args)
    client = Client(root)
    info = client.lock_info()
    if info is None:
        return fail(Exit.DAEMON_UNAVAILABLE, f"daemon stacks: not running (no {client.lock_path})")
    try:
        pid = int(info.get("pid"))
    except (TypeError, ValueError):
        return fail(Exit.OPERATIONAL, f"daemon stacks: {client.lock_path} records no usable pid")
    # As `daemon stop`: signal only the identity the lock records (C-5.3, C-5.4).
    alive = same_process(pid, info.get("boot_id"), info.get("proc_start"))
    if alive is not True:
        return fail(Exit.DAEMON_UNAVAILABLE if alive is False else Exit.OPERATIONAL,
                    f"daemon stacks: pid {pid} is "
                    + ("not running" if alive is False else "not verifiably the recorded daemon")
                    + "; refusing to signal it")
    if info.get("stack_dumps") is not True:
        version = info.get("version") or "unknown"
        return fail(Exit.DAEMON_UNAVAILABLE,
                    f"daemon stacks: the daemon at pid {pid} (version {version}) does not say it "
                    f"dumps its stacks on SIGUSR1 ({client.lock_path} has no \"stack_dumps\": true): "
                    "it predates `daemon stacks`, or is starting or stopping, and SIGUSR1 would "
                    "end it; refusing to signal it",
                    fix=f"restart the daemon on this version, or sample it natively: sample {pid} 5")
    path = root / LOG_NAME
    try:
        start = path.stat().st_size
    except OSError:
        start = 0
    # The lock again, just before the signal: a daemon that began to stop since
    # has dropped the flag (it does so before it lets the handler go).
    if client.lock_info() != info:
        return fail(Exit.OPERATIONAL, f"daemon stacks: {client.lock_path} changed while it was "
                                      f"being checked; refusing to signal pid {pid}",
                    fix="run it again")
    try:
        os.kill(pid, _signal.SIGUSR1)
    except OSError as exc:
        return fail(Exit.OPERATIONAL, f"daemon stacks: SIGUSR1 to {pid} failed: {exc}")
    # The handler writes at once; wait until the log stops growing.
    size, quiet_since, deadline = start, time.monotonic(), time.monotonic() + args.wait
    while time.monotonic() < deadline:
        time.sleep(0.05)
        try:
            now_size = path.stat().st_size
        except OSError:
            continue
        if now_size != size:
            size, quiet_since = now_size, time.monotonic()
        elif size > start and time.monotonic() - quiet_since >= 0.3:
            break
    if size <= start:
        return fail(Exit.OPERATIONAL, f"daemon stacks: nothing was written to {path} "
                                      f"within {args.wait:g} s of SIGUSR1 to {pid}")
    with open(path, "rb") as stream:
        stream.seek(start)
        out(stream.read(size - start).decode(errors="replace").rstrip("\n"))
    return int(Exit.OK)


def cmd_daemon_status(args: argparse.Namespace) -> int:
    root = _root(args)
    client = Client(root)
    info = client.lock_info()
    started = time.monotonic()
    deadline_at = started + DAEMON_STATUS_PING_TIMEOUT_S
    pid, alive, _reason, state = client.holder_report(deadline_at=deadline_at)
    stopped = DaemonStopped(pid, state, client.socket_path) if alive and is_stopped(state) else None
    reachable, busy, detail, budget = False, False, "", None
    try:
        if stopped is not None:
            raise stopped
        budget = client.call("daemon.status", {}, timeout=max(0.0, deadline_at - time.monotonic())).get("descriptors")
        reachable = True
    except DaemonError as exc:
        # It answered, so it is running: busy at its connection cap (C-16.7), or
        # refusing this op; not unreachable (review of the descriptor hotfix, F9).
        reachable, busy, detail = True, exc.busy, str(exc) + (f" ({exc.fix})" if exc.fix else "")
    except DaemonStopped as exc:
        stopped = exc
        pid, alive, state = exc.pid, True, exc.state
        detail = str(exc)
    except (DaemonUnavailable, ProtocolError) as exc:
        detail = str(exc)
    elapsed_ms = (time.monotonic() - started) * 1000
    payload = {"state_root": str(root), "socket": str(client.socket_path),
               "socket_present": client.socket_path.exists(), "lock": info,
               "lock_holder_alive": alive, "holder_state": state,
               "holder_stopped": stopped is not None,
               "diagnosis": str(stopped) if stopped is not None else None,
               "fix": stopped.fix if stopped is not None else None,
               "ping": reachable, "busy": busy,
               "ping_ms": round(elapsed_ms, 1), "detail": detail or None,
               "descriptors": budget}
    if args.json:
        if not reachable:
            payload.update(refusal(Exit.DAEMON_UNAVAILABLE, detail or "daemon unavailable", payload["fix"]))
        emit(payload)
        return int(Exit.OK) if reachable else int(Exit.DAEMON_UNAVAILABLE)
    out(f"state root  {root}")
    out(f"socket      {client.socket_path}"
        f"  ({'present' if client.socket_path.exists() else 'absent'})")
    if info is None:
        out(f"lock        absent ({client.lock_path})")
    else:
        out(f"lock        {json.dumps(info, sort_keys=True)}")
        out(f"holder      {'stopped' if stopped is not None else 'alive' if alive else ('dead' if alive is False else 'unverifiable')}")
    answer = ("busy" if busy else "refused") if detail and reachable else "ok" if reachable else "unreachable"
    out(f"ping        {answer} ({elapsed_ms:.1f} ms)")
    if isinstance(budget, dict):
        # C-16.6, C-16.7: `null` limits are unlimited.
        soft = budget.get("soft_limit")
        out(f"connections {budget.get('connections')} of {budget.get('max_connections')} held, "
            f"{budget.get('refused', 0)} refused busy, {budget.get('idle_closed', 0)} closed idle, "
            f"{budget.get('abandoned', 0)} dropped for departed clients")
        out(f"descriptors {budget.get('open')} open of {'unlimited' if soft is None else soft}, "
            f"{budget.get('live_turns', 0)} turns running")
    if detail:
        note(f"  {detail}")
    if stopped is not None:
        note(f"  fix: {stopped.fix}")
    return int(Exit.OK) if reachable else int(Exit.DAEMON_UNAVAILABLE)


def cmd_daemon_logs(args: argparse.Namespace) -> int:
    """daemon.log's last lines, then with `--follow` what is written after them, each
    scrubbed as `daemon start`'s tail is (C-25.7): the file is never rewritten, so it
    may hold what a daemon before D-LOG1 wrote raw. There is no raw form; the file is
    there to read."""
    from . import daemon_log
    path = _root(args) / LOG_NAME
    if not path.exists():
        return fail(Exit.OPERATIONAL, f"daemon logs: no {path}")
    if args.lines < 0:
        return fail(Exit.INVALID_INPUT, "daemon logs: --lines must be non-negative")
    try:
        stream = open(path, "r", errors="replace")
    except OSError as exc:
        return fail(Exit.OPERATIONAL, f"daemon logs: {exc}")
    with stream:
        try:
            text = stream.read()
        except OSError as exc:
            return fail(Exit.OPERATIONAL, f"daemon logs: {exc}")
        if not args.follow:
            for line in daemon_log.scrubbed_tail(text, args.lines):
                out(line)
            return int(Exit.OK)
        # Following starts with the lines `daemon logs -n N` prints (review r5 of #233, P3-2);
        # the follower reads their end that is not settled yet again with what comes next.
        for line in daemon_log.scrubbed_tail(text, args.lines):
            out(line)
        follower = daemon_log.LogFollower(text)
        try:
            while True:
                more = stream.read()
                if more:
                    for line in follower.feed(more):
                        out(line)
                else:
                    time.sleep(0.25)
        except KeyboardInterrupt:
            for line in follower.flush():
                out(line)
            return int(Exit.OK)


def _plist(root: Path) -> bytes:
    argv = _daemond_argv(root)
    return plistlib.dumps({
        "Label": PLIST_LABEL,
        "ProgramArguments": argv,
        "EnvironmentVariables": {"SUBFLEET_HOME": str(root),
                                 "PATH": os.environ.get("PATH", "/usr/bin:/bin")},
        "RunAtLoad": True,
        "KeepAlive": True,
        "WorkingDirectory": str(root),
        "StandardOutPath": str(root / LOG_NAME),
        "StandardErrorPath": str(root / LOG_NAME),
        # C-5.1: the daemon answers the operator (the CLI, hooks, the desktop app) and
        # decides for every attempt, so it runs at the default QoS. `Standard` clamps it
        # and everything it starts to `utility` (priority 20), which starved its reads
        # and store lock under load (2026-09-27); `Adaptive` leaves Background only on
        # XPC activity, which a Unix-socket daemon never has (priority 4). The guardian
        # starts each provider under a `utility` clamp itself, so agent work stays below
        # the operator's apps.
        "ProcessType": "Interactive",
        # C-16.6: launchd would start the daemon at 256 descriptors; every client
        # connection and every pipe to a child holds one. The daemon raises its
        # own limit too, and this covers a start where it cannot.
        "SoftResourceLimits": {"NumberOfFiles": descriptors.launchd_open_files()},
        # C-5.8a: with none set, `launchctl print` reports an exit timeout of
        # 5 s, which SIGKILLs a stop before the daemon's bound can dump.
        "ExitTimeOut": int(STOP_GRACE_S + STOP_BACKSTOP_S),
    }, sort_keys=True)


def cmd_daemon_install_hooks(args: argparse.Namespace) -> int:
    """`daemon install --hooks`: the four Claude Code hook entries (C-15.2).

    The diff is printed first, always — with `--dry-run` instead of writing and
    without it before writing. `~/.claude/settings.json` is a file the user
    edits by hand and that v1's own hooks live in, so no version of this command
    changes it silently, and v1's entries are reported but never rewritten.
    """
    from . import hooks
    outcome = _daemon_hooks_preview(args, hooks.plan())
    if outcome is not None:
        return outcome
    written = hooks.apply()
    if not written.get("written"):
        return fail(Exit.OPERATIONAL,
                    f"daemon install --hooks: {written.get('error', 'nothing written')}")
    if not getattr(args, "json", False):
        out(written["path"])
    note(f"{PROG} daemon install --hooks: wrote {written['path']}"
         + (f" (backup {written['backup']})" if written.get("backup") else ""))
    return _daemon_success(args, path=written["path"], changed=True)


def _daemon_hooks_preview(args: argparse.Namespace, report: dict) -> int | None:
    """Show the plan before any write. Only a pending install needs another result."""
    if not report.get("ok"):
        return fail(Exit.OPERATIONAL,
                    f"daemon install --hooks: {report['path']}: {report['error']}",
                    f"fix or move {report['path']} and try again")
    v1 = report.get("v1_entries") or {}
    if v1:
        note(f"{PROG} daemon install --hooks: v1 bin/subfleet-hook entries for "
             f"{', '.join(sorted(v1))} are left in place (v1 still owns the "
             f"PreToolUse front-door guard)")
    if not report["changed_events"]:
        note(f"{PROG} daemon install --hooks: {report['path']} already matches; "
             f"nothing to write")
        return _daemon_success(args, path=report["path"], changed=False)
    (sys.stderr if getattr(args, "json", False) else sys.stdout).write(report["diff"])
    if args.dry_run:
        drift = report.get("drift") or {}
        # The same `Event (reason)` list `doctor` prints (C-23.25).
        events = ", ".join(f"{event} ({drift[event]})" if event in drift else event
                           for event in report["changed_events"])
        note(f"{PROG} daemon install --hooks --dry-run: would write "
             f"{report['path']}: {events}")
        return _daemon_success(args, path=report["path"], dry_run=True, diff=report["diff"])
    return None


def launchd_plist_path() -> Path:
    return Path(home_path("SUBFLEET_LAUNCHD_PLIST", lambda: PLIST_PATH,
                          test_only=True)).expanduser()


def cmd_daemon_install(args: argparse.Namespace) -> int:
    if getattr(args, "hooks", False):
        return cmd_daemon_install_hooks(args)
    root = _root(args)
    already_running = _daemon_alive(Client(root))
    plist = _plist(root)
    target = launchd_plist_path()
    if args.dry_run:
        if not getattr(args, "json", False):
            sys.stdout.write(plist.decode())
        note(f"{PROG} daemon install --dry-run: would write {target} and load it")
        return _daemon_success(args, path=str(target), dry_run=True, plist=plist.decode())
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(plist)
    except OSError as exc:
        return fail(Exit.OPERATIONAL, f"daemon install: cannot write {target}: {exc}")
    if not getattr(args, "json", False):
        out(str(target))
    try:
        subprocess.run(["launchctl", "unload", str(target)],
                       capture_output=True, text=True, check=False, env=build_environment())
        loaded = subprocess.run(["launchctl", "load", "-w", str(target)],
                                capture_output=True, text=True, check=False, env=build_environment())
    except OSError as exc:
        return fail(Exit.OPERATIONAL, f"daemon install: cannot run launchctl: {exc}")
    return _daemon_install_result(args, root, target, loaded, already_running=already_running)


def _daemon_install_result(args: argparse.Namespace, root: Path, target: Path,
                           loaded: subprocess.CompletedProcess, *, already_running: bool) -> int:
    if loaded.returncode != 0:
        return fail(Exit.OPERATIONAL,
                    f"daemon install: launchctl load failed: "
                    f"{(loaded.stderr or loaded.stdout).strip()}")
    note(f"{PROG} daemon install: loaded {PLIST_LABEL} (KeepAlive, RunAtLoad)")
    if already_running:
        note(f"  a daemon was already running; launchd owns the next one — "
             f"`{PROG} daemon stop` when you want it to take over")
        return _daemon_success(args, path=str(target))
    deadline = time.monotonic() + 10.0
    while time.monotonic() < deadline:
        if _daemon_alive(Client(root), timeout=min(3.0, max(0.0, deadline - time.monotonic()))):
            note(f"  socket {root / SOCKET_NAME} is up")
            return _daemon_success(args, path=str(target))
        time.sleep(0.05)
    return _daemon_start_failure(root, f"daemon install: {PLIST_LABEL} is loaded but "
                                 f"{root / SOCKET_NAME} did not appear within 10s")


def cmd_daemon(args: argparse.Namespace) -> int:
    try:
        return {
            "start": cmd_daemon_start, "stop": cmd_daemon_stop,
            "status": cmd_daemon_status, "logs": cmd_daemon_logs,
            "stacks": cmd_daemon_stacks, "install": cmd_daemon_install,
        }[args.daemon_command or "status"](args)
    except DaemonStopped as exc:
        return _daemon_down(exc)


# --- hook (C-15.2) ------------------------------------------------------------

def cmd_hook(args: argparse.Namespace) -> int:
    """`subfleet hook <event>`: one Claude Code hook invocation, JSON on stdin.

    The exit codes here are the harness's, not C-17.3's: this verb is not called
    by a person, it is called by Claude Code, which reads 0 and 2 as "nothing to
    say" and "show this to Claude" (`docs/reference/claude-hooks.md` section 3).
    `subfleet/hooks.py` documents which event gets which and why.
    """
    from . import hooks
    return hooks.run(args.event, root=_root(args))


# --- doctor (C-17.1) ----------------------------------------------------------

def doctor_checks(root: Path, *,
                  live: bool = False,
                  claude_settings: Path | None = None) -> list[dict[str, Any]]:
    """The one check table, owned by `subfleet/doctor.py`.

    Each row is `{check, status, detail, fix}` with `status` one of `pass`,
    `fail`, `unknown` — `unknown` meaning the check could not look, which is
    never reported as a pass and never decides the exit code.
    """
    from . import doctor
    return doctor.checks(root, live=live, settings=claude_settings)


def _lane_rows(root: Path) -> list[dict[str, Any]] | None:
    """Lane rows without a daemon, or None when the store cannot be read."""
    try:
        return Offline(root).lanes()
    except (OfflineUnavailable, SchemaTooNew, OSError, ValueError):
        return None


def _identity_roster_check(root: Path) -> dict[str, Any]:
    """C-10.7, C-23.45: at most one enabled lane may hold an account.

    Identity, not email, is what joins two credentials to one account: a desktop
    credential and an enrolled inference token are distinct lanes even when their
    labels match, and two lanes that share an identity are double-counting one
    account's quota.
    """
    check = "one identity per enabled lane"
    lanes = _lane_rows(root)
    if lanes is None:
        return {"check": check, "status": "pass",
                "detail": "no readable store yet (the daemon has not run here)"}
    shared: dict[str, list[str]] = {}
    for lane in lanes:
        identity = lane.get("identity")
        if identity and lane.get("enabled", 1):
            shared.setdefault(str(identity), []).append(str(lane.get("lane_id")))
    clashes = {identity: ids for identity, ids in shared.items() if len(ids) > 1}
    mismatched = [str(lane.get("lane_id")) for lane in lanes
                  if lane.get("identity_status") == "mismatch"]
    if clashes:
        detail = "; ".join(f"{identity} is held by {', '.join(sorted(ids))}"
                           for identity, ids in sorted(clashes.items()))
        return {"check": check, "status": "fail",
                "detail": f"{detail} — disable all but one: "
                          f"{PROG} lanes transfer <lane> --to v1 (C-10.7)"}
    bound = sum(1 for lane in lanes if lane.get("identity"))
    unbound = [str(lane.get("lane_id")) for lane in lanes
               if lane.get("provider") == "claude" and not lane.get("identity")
               and not lane.get("label")]
    detail = f"{bound} bound, {len(lanes)} lanes"
    if mismatched:
        return {"check": check, "status": "unknown",
                "detail": f"{detail}; not a candidate until re-enrolled: "
                          f"{', '.join(sorted(mismatched))} — "
                          f"{PROG} lanes enroll <credential> (C-10.6)"}
    if unbound:
        return {"check": check, "status": "unknown",
                "detail": f"{detail}; no identity recorded, so no reading of "
                          f"theirs is capacity: {', '.join(sorted(unbound))} — "
                          f"{PROG} lanes enroll <credential> (C-10.6)"}
    return {"check": check, "status": "pass", "detail": detail}


# --- doctor --live: the checks that need the credential and the network -------

def live_checks(root: Path, *, claude_json: Path | None = None,
                profile: Callable[[], Any] | None = None) -> list[dict[str, Any]]:
    """C-10.3: does the cached desktop login agree with the credential itself?

    `~/.claude.json` says who the desktop app believes it is signed in as; the
    profile endpoint, asked with the desktop app's own keychain item, says who
    that credential actually belongs to. On 2026-09-05 those two disagreed and
    v1 believed the file, attributing one account's usage to another. This check
    exists to make that disagreement visible in words before it is believed.
    """
    checks: list[dict[str, Any]] = []
    cached = capacity.cached_desktop_identity(claude_json)
    cached_pair = (f"{cached.get('account_uuid')}:{cached.get('org_uuid')}"
                   if cached.get("account_uuid") and cached.get("org_uuid") else None)
    if profile is None:
        from .adapters.claude import ClaudeAdapter
        profile = ClaudeAdapter().probe_desktop_profile
    try:
        answer = profile()
    except Exception as exc:                     # noqa: BLE001 — a doctor never raises
        answer = None
        detail = f"the desktop credential could not be read ({type(exc).__name__})"
    else:
        detail = None
    observed = getattr(answer, "identity", None)
    observed_email = getattr(answer, "email", None)
    status_name = getattr(answer, "status", None)
    check = "cached ~/.claude.json agrees with the desktop credential"
    if detail is not None:
        row = {"status": "unknown", "detail": f"{detail} — unverified; "
                                           f"{PROG} doctor --live again once it is readable"}
    elif observed is None:
        row = {"status": "unknown",
               "detail": f"the profile endpoint did not answer ({status_name}); the "
                         f"cached login {cached.get('email') or 'unknown'} is "
                         f"unverified — lanes fall back to matching that label "
                         f"(C-10.3); retry when it answers"}
    elif not cached:
        row = {"status": "unknown",
               "detail": f"no cached oauthAccount to compare; the desktop "
                         f"credential belongs to {observed_email} ({observed})"}
    elif cached_pair == observed:
        row = {"status": "pass",
               "detail": f"both say {observed_email or cached.get('email')} ({observed})"}
    else:
        row = {"status": "fail",
               "detail": f"they disagree: ~/.claude.json says "
                         f"{cached.get('email')} ({cached_pair or 'no uuids'}) but the "
                         f"credential itself belongs to {observed_email} ({observed}) "
                         f"— trust the credential, and re-enrol any lane recorded "
                         f"under the cached identity: {PROG} lanes enroll "
                         f"claude-quota-{observed_email or '<email>'} (C-10.3, C-10.6)"}
    checks.append({"check": check, **row})
    return checks


def cmd_doctor(args: argparse.Namespace) -> int:
    from . import doctor
    checks = doctor_checks(_root(args), live=args.live)
    if args.json:
        for check in checks:
            emit(check)
    else:
        out(doctor.render(checks))
    return doctor.exit_code(checks)


# --- parser (C-17.1, C-17.2) --------------------------------------------------

def cmd_sessions(args: argparse.Namespace) -> int:
    """`subfleet sessions <verb>` (C-17.1); the kit's own module holds the verbs."""
    from .sessions import cli as sessions_cli
    return sessions_cli.dispatch(args)


def cmd_handoff(args: argparse.Namespace) -> int:
    """`subfleet handoff <session> --to <model>` (C-17.1, C-23.14, C-23.54)."""
    from .sessions import cli as sessions_cli
    return sessions_cli.cmd_handoff(args)


def _add_json(parser: argparse.ArgumentParser, *, nested: bool = False) -> None:
    """`--json`; nested parsers suppress their default so the parent's survives."""
    kwargs: dict[str, Any] = {"action": "store_true",
                              "help": "machine-readable: JSON objects only (C-17.4)"}
    if nested:
        kwargs["default"] = argparse.SUPPRESS
    parser.add_argument("--json", **kwargs)


class ArgumentParser(argparse.ArgumentParser):
    """Report parse failures in the requested format, keeping suggestion errors fixed."""
    def parse_args(self, args=None, namespace=None):
        values = list(sys.argv[1:] if args is None else args)
        self._suggestion_context = self.prog == PROG and "suggest" in values
        try:
            return super().parse_args(values, namespace)
        except SystemExit as exc:
            if exc.code and json_requested(values):
                # Keep rejected tokens out of the diagnostic, especially for suggest.
                prog = f"{PROG} suggest" if self._suggestion_context else self.prog
                emit(refusal(exc.code, f"{prog}: invalid arguments", f"see {prog} --help"))
            raise

    def error(self, message):
        if getattr(self, "_suggestion_context", False) or self.prog.endswith(" suggest"):
            self.exit(int(Exit.INVALID_INPUT), "subfleet suggest: invalid arguments; see subfleet suggest --help\n")
        super().error(message)


def _finite_timeout(value: str) -> float:
    timeout = float(value)
    if not math.isfinite(timeout):
        raise argparse.ArgumentTypeError("--timeout must be finite")
    return timeout


def build_parser() -> argparse.ArgumentParser:
    parser = ArgumentParser(
        prog=PROG, description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("-V", "--version", action="store_true",
                        help="print the subfleet version")
    parser.set_defaults(handler=cmd_status, json=False)
    sub = parser.add_subparsers(dest="command")

    from .gate.cli import configure as configure_gate
    configure_gate(sub.add_parser("gate", help="main/peer agreement for an exact revision"))

    p_status = sub.add_parser("status", help="lanes, readings, closures, running jobs",
        description="Show current capacity. Online --json includes only reserved, starting, running, "
                    "finalizing and quarantined attempts (without evidence_json), nonterminal jobs "
                    "and those attempts' jobs. Attempt fields: attempt_id, job_id, seq, lane_id, "
                    "model_requested, state, reserved_at. Use runs / runs show --json for history "
                    "and full attempt evidence.")
    _add_json(p_status)
    p_status.set_defaults(handler=cmd_status)

    p_pick = sub.add_parser("pick", help="recommend a v2 Codex home or Claude email")
    p_pick.add_argument("family", nargs="?", choices=("codex", "claude"), default="codex")
    p_pick.add_argument("--model", help="exact policy model; omission requires all family models to qualify")
    p_pick.add_argument("--all", action="store_true")
    p_pick.add_argument("--cached", action="store_true", help="accepted; picks always use recorded v2 readings")
    p_pick.add_argument("--min-headroom", type=float)
    p_pick.add_argument("--exclude", action="append", default=[])
    p_pick.add_argument("--handicap", type=float, default=10,
                        help="legacy ranking flag; v2 desktop protection remains mandatory")
    p_pick.add_argument("--no-handicap", action="store_true")
    _add_json(p_pick)
    p_pick.set_defaults(handler=cmd_pick)

    p_api_lane = sub.add_parser("_api-lane-check", help=argparse.SUPPRESS)
    p_api_lane.add_argument("home")
    p_api_lane.set_defaults(handler=cmd_api_lane_check)

    p_run = sub.add_parser("run", help="submit a job to the daemon")
    task = p_run.add_mutually_exclusive_group()
    task.add_argument("--task", choices=TASK_CHOICES, help="what kind of work this is")
    task.add_argument("-t", dest="t", choices=("fable", "review", "build", "sweep"),
                      help=argparse.SUPPRESS)          # deprecated (C-17.2)
    p_run.add_argument("--tier", choices=TIER_CHOICES,
                       help="minimum capability for --task")
    p_run.add_argument("--caller-family", choices=("claude", "codex"),
                       help="submitting model family (overrides SUBFLEET_CALLER_FAMILY and detection)")
    p_run.add_argument("--allow-same-family", action="store_true",
                       help="authorize a same-family model pin (-m) or fallback for reviews; "
                            "refused inside a Subfleet job")
    p_run.add_argument("--subject", metavar="TEXT",
                       help="review subject: a GitHub PR URL or caller key (requires --task review)")
    p_run.add_argument("--round", type=int, metavar="N",
                       help="review round, 1 to 4 (default: next accepted round for --subject)")
    p_run.add_argument("-m", dest="m", metavar="MODEL",
                       help="pin a live policy model (" + ", ".join(MODEL_CHOICES) + "); never falls back (sol is retired → astra)")
    pins = p_run.add_mutually_exclusive_group()
    pins.add_argument("-a", dest="a", metavar="EMAIL", help="pin a Claude lane account")
    pins.add_argument("-H", dest="H", metavar="CODEX_HOME", help="pin a Codex lane home")
    p_run.add_argument("--allow-unmeasured-reserve", dest="unmeasured_reserve_reason",
                       metavar="REASON",
                       help="authorize this job to request a same-model probe when reserve is unmeasured; "
                            "requires explicit -m and -a/-H plus operator reason/evidence "
                            "(1–2000 characters); does not override known limits")
    p_run.add_argument("-C", dest="C", default=os.getcwd(), metavar="DIR",
                       help="workdir, where the job starts (default: the current directory); an "
                            "isolated review (-I) may not start in /, the account's home or a folder "
                            "that holds it")
    p_run.add_argument("-I", "--independent-review", dest="isolated_review", action="store_true",
                       help="isolated review: inherits no context; needs -s read-only and -D")
    p_run.add_argument("-D", "--review-root", dest="review_root", metavar="DIR",
                       help="the folder an isolated review (-I) reviews; not /, the account's home "
                            "or a folder that holds it")
    p_run.add_argument("-o", dest="o", metavar="OUT", help="export the deliverable here")
    p_run.add_argument("--push-branch", metavar="BRANCH",
                       help="after acceptance, have the host push push.bundle to this branch (requires push policy)")
    p_run.add_argument("-n", "--name", dest="name", metavar="NAME",
                       help="short label for the job id")
    p_run.add_argument("-s", dest="s", choices=SANDBOX_CHOICES,
                       help="sandbox (default: policy permissions for --task; reviews write in their own git worktree); "
                            "danger-full-access lets Codex use the OS user's filesystem and network access for tasks "
                            "named by full_access.tasks, with the guard and review publication controls still required")
    shell = p_run.add_mutually_exclusive_group()
    shell.add_argument("--needs-shell", dest="needs_shell", action="store_true", default=None,
                       help="commands only, no writes; for tests use -s workspace-write (default: policy requires for --task)")
    shell.add_argument("--no-needs-shell", dest="needs_shell", action="store_false",
                       help="allow launches without command execution")
    p_run.add_argument("--qos", choices=protocol.PROVIDER_QOS_REQUESTS,
                       help="the provider's QoS (normally utility, C-5.1). Request default to start "
                            "unclamped when this job's caller, or an ancestor's, is in "
                            "admission.priority_callers (C-6.16) or the job has a live bump (C-6.25). When "
                            "admission.normal_qos is set, priority and other eligible callers share its "
                            "limit. See `why` for the decision")
    p_run.add_argument("--disk-gb", type=float, metavar="N",
                       help="For writers, state peak disk growth in decimal GB (batch field disk_gb). "
                            "Read-only jobs default to a small booking (0.1 GB). "
                            "Refused unless the policy sets a cap, admission.disk.max_stated_gb; N must be positive"
                            " and within it.")
    p_run.add_argument("--for-session", metavar="ID",
                       help="count this job as session work while the named Claude Code session "
                            "(UUID) is live, without changing caller identity (C-6.28)")
    p_run.add_argument("-x", "--exclude", action="append", default=[], metavar="EMAIL",
                       help="never pick this account (repeatable)")
    p_run.add_argument("--allow-desktop", action="store_true",
                       help="allow the desktop app's own login as a lane (C-10.3)")
    p_run.add_argument("--allow-tmp", action="store_true",
                       help="allow a workdir under /tmp (C-2.4)")
    p_run.add_argument("--in-place", action="store_true",
                       help="write in the caller's directory instead of a worktree")
    p_run.add_argument("--independent", action="store_true",
                       help="a parent's cancel does not cancel this child (C-7.3)")
    p_run.add_argument("--parent", metavar="JOB", help="parent job id")
    p_run.add_argument("--request-id", metavar="ID", type=ids.request_id_arg,
                       help="idempotency key (default: a UUID4, printed back)")
    p_run.add_argument("--wait", "--attach", dest="attach", action="store_true",
                       help="block until the job is terminal and return its rc")
    p_run.add_argument("-d", "--detach", dest="detach", action="store_true",
                       help="return at once (the default inside a Claude session)")
    p_run.add_argument("--no-wait-queue", action="store_true",
                       help="with --json, exit 75 when the job is still queued")
    p_run.add_argument("--no-preamble", action="store_true",
                       help="do not prepend the workspace-write template (C-6.7)")
    p_run.add_argument("--mcp", action="append", default=[], metavar="NAME",
                       help="start this MCP server in a writable Claude job (repeatable); such a job "
                            "starts none otherwise, and a read-only job never does (C-12.9)")
    p_run.add_argument("--dry-run", action="store_true",
                       help="evaluate routing and print the decision; dispatch nothing")
    p_run.add_argument("--why", action="store_true",
                       help="print the full routing decision; dispatch nothing (C-11.5)")
    p_run.add_argument("--overflow", action="store_true", help=argparse.SUPPRESS)
    _add_json(p_run)
    p_run.add_argument("--batch", metavar="FILE",
                       help="submit every job in a TOML or JSON manifest as one labelled batch; "
                            "other flags here are defaults for its entries (C-17.7)")
    source = p_run.add_mutually_exclusive_group()
    source.add_argument("-p", dest="p", metavar="PROMPTFILE")
    source.add_argument("prompt", nargs="?")
    p_run.set_defaults(handler=cmd_run)

    p_runs = sub.add_parser("runs", help="the job ledger, newest first")
    p_runs.add_argument("--last", type=int, default=20, help="how many (default 20)")
    p_runs.add_argument("--mine", action="store_true",
                        help="only this session's jobs (CLAUDE_CODE_SESSION_ID)")
    p_runs.add_argument("--running", action="store_true", help="only unfinished jobs")
    # C-17.1, C-26.12: conversations' turn jobs are left out unless asked for.
    kinds = p_runs.add_mutually_exclusive_group()
    kinds.add_argument("--kind", metavar="KIND",
                       help=f"only jobs of this kind ({', '.join(JOB_KINDS)})")
    kinds.add_argument("--include-turns", action="store_true",
                       help="also list conversations' turn jobs")
    p_runs.add_argument("--request-id", dest="request_id", default=None,
                        help="only the job carrying this request id, whoever submitted it (C-16.3)")
    _add_json(p_runs)
    p_runs.set_defaults(handler=cmd_runs, runs_command=None)
    runs_sub = p_runs.add_subparsers(dest="runs_command")
    p_show = runs_sub.add_parser("show", help="one job's metadata and artifacts")
    p_show.add_argument("id")
    p_show.add_argument("--out", action="store_true", help="print the deliverable")
    p_show.add_argument("--err", action="store_true", help="print the saved stderr")
    _add_json(p_show, nested=True)
    p_reap = runs_sub.add_parser("reap", help="reconcile jobs whose runner is gone")
    _add_json(p_reap, nested=True)

    p_wait = sub.add_parser("wait", help="long-poll until jobs are terminal")
    p_wake = sub.add_parser("wake", help="wake this conversation on runs, PR changes, or a time")
    p_wake.add_argument("--runs", nargs="+")
    p_wake.add_argument("--pr", nargs="+", action="extend")
    p_wake.add_argument("--at")
    p_wake.add_argument("--note", default="")
    p_wake.add_argument("--request-id")
    _add_json(p_wake, nested=True)
    p_wake.set_defaults(handler=cmd_wake)
    p_suggest = sub.add_parser(
        "suggest", help="propose a separate conversation the owner starts in the Subfleet app with one click",
        description="Propose an out-of-scope follow-up worth a session of its own. The owner sees a card in "
                    "the Subfleet app (in this conversation, and under Suggested) and starts it with one click; "
                    "the brief becomes the new conversation's first message, so make it self-contained. "
                    "Nothing starts until the owner does (C-25.7).")
    p_suggest.add_argument("--title", help="what the new conversation is, at most 60 characters")
    p_suggest.add_argument("--tldr", help="one line on why it is worth doing, at most 300 characters")
    brief = p_suggest.add_mutually_exclusive_group()
    brief.add_argument("--brief-file", metavar="FILE", help="the brief, a self-contained first message (32 KiB)")
    brief.add_argument("--brief", metavar="-", help="'-': read the brief from stdin")
    where = p_suggest.add_mutually_exclusive_group()
    where.add_argument("--workspace", metavar="DIR", help="the folder it starts in (default: the current directory)")
    where.add_argument("--no-workspace", action="store_true", help="start it in a new scratch folder")
    p_suggest.add_argument("--worktree", action="store_true",
                           help="start it in a worktree of its own when the folder is a git checkout")
    p_suggest.add_argument("--provider", choices=("claude", "codex"),
                           help="who answers (default: this conversation's provider, else claude)")
    p_suggest.add_argument("--model", help="a model this fleet routes (default: the provider's default)")
    p_suggest.add_argument("--request-id", type=_uuid_arg, help="idempotency key, a UUID (default: a new UUID4)")
    act = p_suggest.add_mutually_exclusive_group()
    act.add_argument("--withdraw", metavar="ID", help="withdraw a suggestion this conversation or session made")
    act.add_argument("--list", action="store_true", help="list open and recently closed suggestions")
    act.add_argument("--start", metavar="ID", help="start one (a person's, from a terminal)")
    act.add_argument("--dismiss", metavar="ID", help="dismiss one (a person's, from a terminal)")
    p_suggest.add_argument("--permission", choices=("read-only", "ask", "accept-edits", "bypass"),
                           help="with --start: the new conversation's permission (default Ask)")
    _add_json(p_suggest, nested=True)
    p_suggest.set_defaults(handler=cmd_suggest)
    p_wait.add_argument("ids", nargs="*")
    p_wait.add_argument("--mine", action="store_true", help="this session's jobs")
    p_wait.add_argument("--last", action="store_true", help="the most recent job")
    p_wait.add_argument("--timeout", type=_finite_timeout, default=None,
                        help="seconds before giving up (exit 124)")
    _add_json(p_wait)
    p_wait.set_defaults(handler=cmd_wait)

    p_bump = sub.add_parser("bump", help="give a waiting job priority for up to two hours")
    p_bump.add_argument("id", metavar="JOB")
    change = p_bump.add_mutually_exclusive_group()
    change.add_argument("--clear", action="store_true", help="end the job's priority bump")
    change.add_argument("--reason", metavar="TEXT", help="reason shown in status, at most 500 characters")
    _add_json(p_bump)
    p_bump.set_defaults(handler=cmd_bump)

    p_kill = sub.add_parser("kill", help="cancel a job and contain its process tree")
    p_kill.add_argument("ids", nargs="+")
    p_kill.add_argument("--wait", action="store_true", help="block until terminal")
    p_kill.add_argument("--timeout", type=_finite_timeout, default=None)
    resolution = p_kill.add_mutually_exclusive_group()
    resolution.add_argument("--confirm-dead", action="store_true",
                            help="re-run containment and release on verified empty (C-5.7)")
    resolution.add_argument("--force-release", action="store_true",
                            help="record an operator override and release (C-5.7)")
    p_kill.add_argument("--note", help="operator note recorded with the resolution")
    p_kill.add_argument("--reason", help="reason recorded with the cancel request")
    _add_json(p_kill)
    p_kill.set_defaults(handler=cmd_kill)

    p_resume = sub.add_parser("resume", help="continue a job on the lane that owns it")
    p_resume.add_argument("id")
    p_resume.add_argument("prompt", nargs="?")
    p_resume.add_argument("-o", "--output", help="also write the final response here")
    p_resume.add_argument("--request-id", metavar="ID", type=ids.request_id_arg)
    p_resume.add_argument("--caller-family", choices=("claude", "codex"),
                          help="submitting model family (overrides caller detection)")
    _add_json(p_resume)
    p_resume.set_defaults(handler=cmd_resume)

    p_lanes = sub.add_parser("lanes", help="the lane roster and its health")
    _add_json(p_lanes)
    p_lanes.set_defaults(handler=cmd_lanes, lanes_command=None)
    lanes_sub = p_lanes.add_subparsers(dest="lanes_command")
    l_list = lanes_sub.add_parser("list")
    _add_json(l_list, nested=True)
    l_probe = lanes_sub.add_parser("probe")
    l_probe.add_argument("lane", nargs="?")
    _add_json(l_probe, nested=True)
    l_enroll = lanes_sub.add_parser("enroll")
    l_enroll.add_argument("credential")
    _add_json(l_enroll, nested=True)
    l_hold = lanes_sub.add_parser("hold")
    l_hold.add_argument("lane")
    l_hold.add_argument("--until", required=True, help="ISO 8601 UTC instant")
    l_hold.add_argument("--note", help=f"why the lane is held, shown by status and the alerts: one line of "
                        f"at most {HOLD_NOTE_MAX} printable characters")
    _add_json(l_hold, nested=True)
    l_release = lanes_sub.add_parser("release", help="release operator holds or guessed limits",
                                     description="Release operator holds, or use --limits --note TEXT to "
                                     "release guessed provider-limit and credits closures. "
                                     "Provider-reported clocks cannot be released by hand.")
    l_release.add_argument("lane")
    l_release.add_argument("--limits", action="store_true",
                           help="release open guessed provider-limit and credits closures")
    l_release.add_argument("--note", help="required operator reason for --limits, recorded in an event")
    _add_json(l_release, nested=True)
    l_transfer = lanes_sub.add_parser("transfer")
    l_transfer.add_argument("lane")
    l_transfer.add_argument("--to", required=True, choices=("v1", "v2"))
    l_transfer.add_argument("--i-understand-v1-edit", dest="confirm_v1_edit",
                            action="store_true",
                            help="allow the one write this repo makes to a v1 file")
    l_transfer.add_argument("--dry-run", action="store_true",
                            help="print the roster diff and write nothing")
    _add_json(l_transfer, nested=True)

    hold_scope = ("A task hold covers only detached jobs with that task. "
                  "--sandbox workspace-write covers writable turns and jobs with or without a task, "
                  "including full-access jobs. Read-only work stays eligible under a sandbox hold. "
                  "Running attempts are never touched. ")
    p_tasks = sub.add_parser("tasks", help="hold one task or sandbox at admission; lanes stay open",
                             description="C-11.10: --if-note-prefix P on hold/release checks ownership inside "
                             f"the write transaction. {hold_scope}"
                             "Prefixes must have no surrounding spaces. "
                             "Exit 7: task-hold-condition; exit 6: daemon missing tasks.if_note_prefix.v2, "
                             "or tasks.sandbox.v2 for --sandbox. "
                             "With --json each refusal is one JSON object on stdout; prose stays on stderr.")
    _add_json(p_tasks)
    p_tasks.set_defaults(handler=cmd_tasks, tasks_command=None)
    tasks_sub = p_tasks.add_subparsers(dest="tasks_command")
    t_list = tasks_sub.add_parser("list", help="the holds in force")
    _add_json(t_list, nested=True)
    t_hold = tasks_sub.add_parser("hold", help="hold a task or sandbox until an instant; a second hold replaces it",
                                 description=f"Hold a task or sandbox at admission. {hold_scope}"
                                 "With --if-note-prefix P, write only if no hold is in force "
                                 "or its note starts with P; --note must also start with P. "
                                 "Exit 7: task-hold-condition; exit 6: daemon missing tasks.if_note_prefix.v2, "
                                 "or tasks.sandbox.v2 for --sandbox. "
                                 "--json refusals are one object on stdout, with prose on stderr.")
    hold_target = t_hold.add_mutually_exclusive_group(required=True)
    hold_target.add_argument("task", nargs="?", help=f"a task the policy routes ({', '.join(TASK_CHOICES)})")
    hold_target.add_argument("--sandbox", choices=("workspace-write",),
                             help="hold all turns and jobs with this stored sandbox, including legacy empty values")
    t_hold.add_argument("--until", help="ISO 8601 instant; no zone is UTC")
    t_hold.add_argument("--note", help=f"required: why, one line of at most {task_holds.NOTE_MAX} characters")
    t_hold.add_argument("--if-note-prefix", metavar="P", help="case-sensitive note prefix; no surrounding spaces; "
                        "one printable line, at most 160 characters, with no credential")
    _add_json(t_hold, nested=True)
    t_release = tasks_sub.add_parser("release", help="end a task or sandbox hold at once",
                                    description=f"Release a task or sandbox hold. {hold_scope}"
                                    "With --if-note-prefix P, delete only if "
                                    "the stored note starts with P, even for an expired hold; no row succeeds. "
                                    "Exit 7: task-hold-condition; exit 6: daemon missing tasks.if_note_prefix.v2, "
                                    "or tasks.sandbox.v2 for --sandbox. "
                                    "--json refusals are one object on stdout, with prose on stderr.")
    release_target = t_release.add_mutually_exclusive_group(required=True)
    release_target.add_argument("task", nargs="?")
    release_target.add_argument("--sandbox", choices=("workspace-write",))
    t_release.add_argument("--if-note-prefix", metavar="P", help="case-sensitive note prefix; no surrounding spaces; "
                           "one printable line, at most 160 characters, with no credential")
    _add_json(t_release, nested=True)

    p_why = sub.add_parser("why", help="the routing decision for a job or a shape")
    p_why.add_argument("id", nargs="?")
    p_why.add_argument("--task", choices=TASK_CHOICES)
    p_why.add_argument("--tier", choices=TIER_CHOICES)
    p_why.add_argument("--caller-family", choices=("claude", "codex"),
                       help="review caller family (default: detect as run does)")
    p_why.add_argument("--allow-same-family", action="store_true",
                       help="show the review chain with authorized same-family fallback")
    p_why.add_argument("-m", dest="m", metavar="MODEL")
    p_why.add_argument("-x", "--exclude", action="append", default=[], metavar="EMAIL")
    p_why.add_argument("--allow-desktop", action="store_true")
    _add_json(p_why)
    p_why.set_defaults(handler=cmd_why)

    p_daemon = sub.add_parser("daemon", help="supervisor control")
    p_daemon.set_defaults(handler=cmd_daemon, daemon_command=None)
    _add_json(p_daemon)
    daemon_sub = p_daemon.add_subparsers(dest="daemon_command")
    d_start = daemon_sub.add_parser("start")
    d_start.add_argument("--check", action="store_true",
                         help="list each env-kind lanes.json row whose variable some launch inherits, "
                              "reading lanes.json alone, and start nothing")
    _add_json(d_start, nested=True)
    _add_json(daemon_sub.add_parser("stop"), nested=True)
    d_status = daemon_sub.add_parser("status")
    _add_json(d_status, nested=True)
    d_logs = daemon_sub.add_parser("logs")
    d_logs.add_argument("-n", "--lines", type=int, default=40)
    d_logs.add_argument("-f", "--follow", action="store_true")
    d_stacks = daemon_sub.add_parser(
        "stacks", help="write every daemon thread's Python stack to daemon.log and print it")
    d_stacks.add_argument("--wait", type=float, default=5.0,
                          help="seconds to wait for the dump (default 5)")
    d_install = daemon_sub.add_parser("install")
    _add_json(d_install, nested=True)
    d_install.add_argument("--dry-run", action="store_true",
                           help="print instead of writing (the plist, or with "
                                "--hooks the settings diff)")
    d_install.add_argument("--hooks", action="store_true",
                           help="install the four Claude Code hook entries into "
                                "~/.claude/settings.json instead of the plist "
                                "(prints the diff first, always)")

    p_hook = sub.add_parser("hook", help=argparse.SUPPRESS)
    p_hook.add_argument("event", help="SessionStart | UserPromptSubmit | PostToolUse")
    p_hook.set_defaults(handler=cmd_hook)

    p_doctor = sub.add_parser("doctor", help="offline checks of the local install")
    p_doctor.add_argument("--live", action="store_true",
                          help="also ping the daemon (C-16.2)")
    _add_json(p_doctor)
    p_doctor.set_defaults(handler=cmd_doctor)

    p_ping = sub.add_parser("ping", help="push a message into a session inbox")
    p_ping.add_argument("--session", metavar="ID")
    p_ping.add_argument("text", nargs="*", help="the message (quoting optional)")
    _add_json(p_ping)
    p_ping.set_defaults(handler=cmd_ping)

    # C-15.8: v1's `notices` spelling and flags (C-17.1), with v2's two actions.
    p_notices = sub.add_parser(
        "notices", help="notices and where each stands (unresolved by default)")
    p_notices.add_argument("--session", metavar="ID", help="one session id (default: every session)")
    p_notices.add_argument("--all", action="store_true",
                           help="include surfaced and acknowledged notices retention still keeps")
    acting = p_notices.add_mutually_exclusive_group()
    acting.add_argument("--ack", action="store_true",
                        help="acknowledge every unresolved notice listed for --session")
    acting.add_argument("--withdraw", action="store_true",
                        help="delete --session's unresolved service notices, recording what went")
    p_notices.add_argument("--reason", metavar="TEXT", help="why, recorded with --withdraw")
    _add_json(p_notices)
    p_notices.set_defaults(handler=cmd_notices)

    # The sessions kit (C-17.1: `sessions` and `handoff` are permanent verbs and
    # dispatch to the `subfleet-sessions` entry point). The sub-verbs are
    # registered by that module so the two surfaces cannot drift.
    from .sessions import cli as sessions_cli
    p_sessions = sub.add_parser(
        "sessions", help="live sessions: list, continue, revive, mirror, handoff")
    # A bare `subfleet sessions` is `sessions list`, so the parent carries that
    # verb's flags — v1's `subfleet sessions --all` is a spelling C-17.1 keeps.
    p_sessions.add_argument("--all", action="store_true",
                            help="include lane runs and dead rows")
    _add_json(p_sessions)
    p_sessions.set_defaults(handler=cmd_sessions, sessions_command=None)
    sessions_cli.add_verbs(p_sessions.add_subparsers(dest="sessions_command"))

    p_handoff = sub.add_parser(
        "handoff", help="continue a Claude session through a freshly dispatched agent")
    sessions_cli.add_handoff_flags(p_handoff)
    _add_json(p_handoff)
    p_handoff.set_defaults(handler=cmd_handoff)
    from . import operations
    operations.add_verbs(sub)
    from . import retention_cli
    retention_cli.add_verbs(sub)
    return parser


ALIASES = {"jobs": ["runs"], "show": ["runs", "show"], "capacity": ["status"],
           "notify": ["ping"], "resume-codex": ["resume"]}
PASSTHROUGH = {"-h", "--help", "-V", "--version"}


def rewrite_aliases(argv: Sequence[str]) -> list[str]:
    """v1 spellings reach the v2 verb (C-17.1); a bare `subfleet` is `status`."""
    argv = list(argv)
    if not argv:
        return ["status"]
    first = argv[0]
    if first in PASSTHROUGH:
        return argv
    if first in ALIASES:
        return [*ALIASES[first], *argv[1:]]
    if first.startswith("-"):
        return ["status", *argv]
    return argv


def invoke(args: argparse.Namespace, handler: Callable[[argparse.Namespace], int]) -> int:
    """Use the parsed output mode for all refusals of this command (C-17.4)."""
    token = _json_errors.set({} if getattr(args, "json", False) else None)
    try:
        return int(handler(args))
    except Exception as exc:
        if _json_errors.get() is None:
            if isinstance(exc, BrokenPipeError):
                raise
            if isinstance(exc, OSError):
                return fail(Exit.OPERATIONAL, str(exc))
            raise
        # Last resort only. Expected errors belong to the handler, with their
        # specific exit and repair. Keep the traceback off the JSON stream.
        traceback.print_exc(file=sys.stderr)
        return fail(Exit.OPERATIONAL, f"{type(exc).__name__}: {exc}")
    finally:
        _json_errors.reset(token)


def main(argv: Sequence[str] | None = None) -> int:
    argv = list(sys.argv[1:]) if argv is None else list(argv)
    # Internal v1 workers must also refuse when this module is invoked directly.
    from .compat import RETIRED
    if argv and argv[0] in RETIRED:
        why, fix = RETIRED[argv[0]]
        return fail(Exit.REFUSED, f"{argv[0]}: {why}", fix)
    parser = build_parser()
    try:
        args = parser.parse_args(rewrite_aliases(argv))
    except SystemExit as exc:
        # argparse exits 2 on a usage error and 0 on --help; main() returns codes.
        return int(exc.code or 0)
    if getattr(args, "version", False):
        from . import __version__
        out(f"{PROG} {__version__}")
        return int(Exit.OK)
    try:
        return invoke(args, args.handler)
    except KeyboardInterrupt:
        note(f"{PROG}: interrupted")
        return int(Exit.CANCELLED)
    except BrokenPipeError:
        try:
            devnull = os.open(os.devnull, os.O_WRONLY)
            os.dup2(devnull, sys.stdout.fileno())
        except OSError:
            pass
        return int(Exit.OK)


if __name__ == "__main__":                              # pragma: no cover
    # Hand off to the same module that the verb implementations import.
    from .compat import dispatch
    raise SystemExit(dispatch())
