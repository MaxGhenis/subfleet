"""The daemon's conversation service (C-24 to C-30; design §4, §5, §11).

It owns `conversations.sqlite3`, answers the conversation ops, dispatches each
conversation's next message as a turn job through the daemon's own submit
path, runs one `TurnRunner` per live turn attempt, and settles each message
from its turn's outcome. `daemon.py` calls it through a handful of seams:
`owns`/`respond` for ops, `tick` from the control loop, `launch` and
`TurnAdapter` for turn attempts, `stop` when a turn must be stopped.
"""

from __future__ import annotations

import concurrent.futures
import contextlib
import dataclasses
import functools
import hashlib
import json
import os
import shutil
import signal
import sqlite3
import stat
import subprocess
import threading
import time
import uuid
import zlib
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Callable

from ..launch_env import build_environment, helper_policy
from .. import descriptors, protocol, refusals
from ..home_paths import checked_override, codex_app_home, production_state_root, protected_provider_homes
from ..adapters.base import AdapterError
from ..adapters.claude import resolve_scoped_model_ids
from ..contracts import Exit
from ..ids import holds_credential
from ..policy import (CONVERSATION_DEFAULT_EFFORT, CONVERSATION_DEFAULTS, PolicyError,
                      continuation_model, default_model, fresh_models, resolve_model)
from ..relay import FRAME_MAX as RELAY_FRAME_MAX
from ..retention_git import discard_registration
from ..salvage import SalvageError
from ..state_files import open_state, read_state
from ..store import public_job
from . import attachments as attachment_store
from . import claude_turn, codex_turn, reconcile
from . import diff as turn_diff
from ..sessions import handoff as session_handoff
from ..sessions import registry, transcripts
from . import codex_brief, suggestions, waits
from .. import dependencies, folders, resource_leases
from .classify import TurnAdapter, read_turn
from .launch import TURN_MANIFEST_KEY, claude_launch, codex_launch, lane_email, spec_from_manifest
from .peers import APP_EXECUTABLES, AuditToken, allowed_executable_paths, judge
from .reconcile import MAX_READMITS, READMIT  # noqa: F401  (re-exported for callers)
from .runner import Clocks, TurnRunner
from .store import (
    LEGACY_OWNER, MISSED_STEER, PROVIDERS, ConversationError, ConversationStore, _decode_message, _instant, canonical_native,
    canonical_uuid, steerable_text, steered_into, validate_settings, widens,
    utcnow,
)
from .turn import (
    APPROVAL_NEEDED, CANCELLED, COMPLETE, DELIVERY_UNKNOWN, FAILED, INTERRUPTED, QUEUED, RUNNING,
    STARTING, STEERING, STEERED, TERMINAL_STATES, WAITING,
)


def _suggestion_errors(handler):
    """Keep direct suggestion refusals inside the public template vocabulary too.
    What the template leaves out, the refusing op's own words, goes to daemon.log
    only, scrubbed (C-26.10, C-25.7)."""
    op = handler.__name__.removeprefix("op_").replace("_", ".", 1)     # `op_suggestion_start`: suggestion.start

    @functools.wraps(handler)
    def checked(self, args, peer):
        try:
            return handler(self, args, peer)
        except ConversationError as exc:
            if not _template_only(exc):
                refusals.log_detail(self.log, op, exc)
            reason = suggestions.error_reason(exc) or "suggestion-failed"
            raise suggestions.SuggestionError(reason, suggestions.scrub_error(exc), code=suggestions.error_code(exc),
                                              fix=suggestions.error_fix(exc),
                                              details=suggestions.error_details(exc)) from None
    return checked


def _template_only(exc: ConversationError) -> bool:
    """Whether a suggestion refusal's words and repair are the template the wire shows,
    so daemon.log would learn nothing from them."""
    reason = suggestions.error_reason(exc)
    try:
        return (reason is not None and str(exc) == suggestions.error_message(reason, suggestions.error_details(exc))
                and exc.fix in (None, suggestions.error_fix(exc)))
    except Exception:                       # noqa: BLE001 - words that cannot be compared are logged
        return False

# `jobs.kind.v1`: `list` honours `kind` and `include_turns` and leaves turn jobs out by
# default; `status.json` rows carry `kind` (C-18.2, C-26.12, C-29.6).
#: C-25.1, C-25.2: the version of the conversation ops' argument and result shapes
#: (design §5). It is not the conversation store's schema (`store.SCHEMA_VERSION`,
#: C-26.14), and an added op is a capability, not a new version.
CONVERSATION_SCHEMA = 1
CAPABILITIES = ("conversations.v1", "events.v1", "approvals.v1", "attachments.v1", "catalog.v1", "watch.v1",
                protocol.JOBS_KIND_CAPABILITY, "diff.v1", "steer.v1", "runs.v1", "conversation.status.v1",
                "handoff.v1", "workspace.check.v1", "workspace.check.model.v1", "wake.v1",
                protocol.PUSH_CAPABILITY, suggestions.CAPABILITY,
                protocol.TASKS_IF_NOTE_PREFIX_CAPABILITY, protocol.TASKS_IF_NOTE_PREFIX_V2_CAPABILITY,
                protocol.TASKS_SANDBOX_CAPABILITY, protocol.TASKS_SANDBOX_V2_CAPABILITY,
                protocol.REVIEW_SUBJECT_CAPABILITY, protocol.REVIEW_FAMILY_CAPABILITY)
# `relay_frame_bytes` is the relay's own cap (review IR-27), one definition in `relay.py`.
LIMITS = {"message_bytes": 1_048_576, "attachment_bytes": 20 * 1024 * 1024, "attachments_per_message": 8,
          "events_page_bytes": 262_144, "events_wait_s": 50, "relay_frame_bytes": RELAY_FRAME_MAX,
          "diff_bytes": turn_diff.DIFF_BYTES, "diff_files": turn_diff.DIFF_FILES, **suggestions.LIMITS}
OPS = frozenset(protocol.CONVERSATION_OPS)
POLL_OPS = frozenset({"conversation.events", "conversation.watch"})
# C-25.3: file copies, transcript reads and git (the diffs, and the worktree a
# worktree conversation's create cuts) run here, never on a request thread.
# A suggestion's create and start check its folder as `conversation.create` does, and a
# start cuts a worktree conversation's worktree (C-25.7).
FILE_OPS = frozenset({"attachment.add", "conversation.history", "turn.diff", "conversation.diff",
                      "conversation.create", "conversation.handoff", "workspace.check",
                      "suggestion.create", "suggestion.start"})
PERSON_ONLY = frozenset({"approval.get", "approval.respond", "message.resolve", "conversation.unblock",
                         "message.steer", "suggestion.start", "suggestion.dismiss"})
MAX_WAIT_S = 50.0
RECEIPT_TEXT_CHARS = 20_000

# How a message settles, and when it may be carried again, is `reconcile.py`'s.
CONTINUATION_TEXT = ("Continue from where you left off; the previous turn stopped at a usage limit "
                     "on another account.")
CODEX_WRITABLE_FLAG = "codex-writable-verified.json"
# A turn submit refused before any provider saw the message waits and is tried
# again after 2, 4, 8, ... seconds, at most every 5 minutes (C-26.1).
DEFER_BASE_S = 2.0
#: How often a turn held by another Claude process looks again (C-26.3, D-17).
EXTERNAL_WRITER_RECHECK_S = 5.0
#: A Codex thread's other writer is seen only by starting a provider: every 30 s.
CODEX_WRITER_RECHECK_S = 30.0
DEFER_MAX_S = 300.0
#: C-24.4 (I3): a held turn's reason is looked at again this often while its hold
#: stands, so a lease's new holder or a renamed conversation reaches the message.
NOTE_REFRESH_S = 30.0
#: A note whose message was not yet bound to its job is tried again this soon.
NOTE_UNBOUND_RETRY_S = 1.0
# The handover locks (`ConversationService._handover`, C-24.7).
HANDOVER_STRIPES = 64
# A catalog run caps its own reading at 20 s (C-30.1); one still alive at three
# times that is wedged outside the cap (a directory walk, `ps`) and is stopped.
CATALOG_KILL_AFTER_S = 60.0
# A timed-out run gets time to unwind an atomic publish before a later tick kills it.
CATALOG_TERM_GRACE_S = 10.0
# How long close() waits for a catalog run to end after SIGKILL.
CATALOG_STOP_WAIT_S = 2.0
CATALOG_HANDOFF_WAIT_S = 1.0
# How long close() waits, in all, for the turn runners to finish the iteration they are
# in. The conversation store refuses what a runner still going after it writes (C-25.3).
RUNNER_STOP_WAIT_S = 5.0
# Attempt states that have ended; `quarantined` has not (its processes may live).
ATTEMPT_ENDED = ("succeeded", "failed", "interrupted", "lost", "cancelled")
# The dispatcher's claim on a queued message while it creates the message's turn job
# (C-24.7, IR-2, IR-28): a claimed message is `waiting` with this reason and no job yet.
CLAIMED = "dispatching"
# A handoff moves the person's pending messages, withdraws Subfleet's failover
# continuations (they would resume the source's work beside the handoff), and leaves an
# unblock note in the source, where it still guards the source's next turn (IR-28).
HANDOFF_MOVES = ("person",)
HANDOFF_KEEPS = ("unblock-note",)
# The source's `blocked_by` from just before a handoff cancels a waiting message's
# job until its commit: `handoff:<request id>` (C-30.3, D-18).
HANDOFF_FENCE = "handoff:"
# C-25.7: a start a person claimed that has not finished (a crash, git failing) is
# finished by the daemon once its claim is this old, then after 2, 4, ... s, at most
# every 5 minutes, on the file pool.
SUGGESTION_RESUME_AFTER_S = 30.0
SUGGESTION_STRIPES = 16


class ConversationService:
    def __init__(self, daemon):
        self.daemon = daemon
        self.root: Path = daemon.root
        self._allowed_app_paths = allowed_executable_paths(self._app_executables())
        self.store = ConversationStore(self.root)
        from .wakes import WakeEngine
        self.wakes = WakeEngine(self)
        # C-25.4, C-16.7: a long poll holds its thread for up to MAX_WAIT_S, so there
        # is one for every connection the daemon may hold, as for `wait`: a poll
        # queued behind others could outlast the app's deadline (wait_s + 15 s).
        self.polls = concurrent.futures.ThreadPoolExecutor(descriptors.CONNECTIONS_CEILING,
                                                           thread_name_prefix="subfleet-poll")
        self.files = concurrent.futures.ThreadPoolExecutor(2, thread_name_prefix="subfleet-files")
        self.history_reads = concurrent.futures.ThreadPoolExecutor(2, thread_name_prefix="subfleet-history")
        self._moot_next: dict[str, tuple[str, float]] = {}
        self.runners: dict[str, TurnRunner] = {}
        self._lock = threading.RLock()
        self._replaying_final_wakes = False
        # Merges into `conversations/models.json` (`_on_catalog`), one at a time. Not
        # the service lock: a merge waits for the store's write guard, which another
        # file write can hold across two fsyncs, and every poll, dispatch claim and
        # adoption waited with it (review of 585ea41..4d3d3ea).
        self._models = threading.Lock()
        self._handing_off: set[str] = set()          # source conversations mid-handoff (IR-28)
        self._poll_slots: dict[tuple, threading.Event] = {}
        # A person's cancels and stops of one message are taken one at a time (C-24.7),
        # striped by message id as the handover locks are, so a relay slow to take
        # one message's frame holds up the stops of few others.
        self._stops = tuple(threading.Lock() for _ in range(HANDOVER_STRIPES))
        # C-24.7: a person's stop is recorded, and a runner hands its message frame
        # to the relay, under the message's lock, so whichever comes first is seen
        # by the other: a stop recorded first means the message is never written.
        # Striped by message id, so a relay slow to answer holds up few others.
        # A steer takes its host's and its own stripe. They may be the same.
        self._handovers = tuple(threading.RLock() for _ in range(HANDOVER_STRIPES))
        self.log = daemon.log
        self.clock = time.monotonic
        # message id -> (refusals in a row, monotonic time of the next try)
        self._deferred: dict[str, tuple[int, float]] = {}
        self._catalog_lock = threading.RLock()
        self._catalog_revoke_lock = threading.Lock()
        self._catalog_starting = False
        self._catalog_terminating = False
        self._catalog_handoff = threading.Event()
        self._catalog_handoff.set()
        self._catalog_stop_abandoned = False
        self._catalog_close_started: float | None = None
        self._catalog_proc: subprocess.Popen | None = None
        self._catalog_started = 0.0            # monotonic time of the run this service last started
        self._catalog_terminated_at: float | None = None  # when this run first got SIGTERM
        self._catalog_killed = False
        self._catalog_last: float | None = None   # the last start or request; None: the first tick starts one
        self._catalog_fence: tuple[int, int | None] | None = None   # (read, optional write): catalog.Owner
        self._replayed: set[str] = set()       # ended attempts `_replay_unsettled` has replayed
        # C-24.4 (I3): turn job id -> (the hold it was last noted for, when); a note is
        # written only when the hold changes or NOTE_REFRESH_S has passed.
        self._noted: dict[str, tuple[str, float]] = {}    # job id -> (hold signature, look again after)
        self._note_seq = 0                                  # the newest turn pass whose notes were written
        self._note_lock = threading.Lock()
        self.suggestions = suggestions.Suggestions(self.store)
        # C-25.7: one start of a suggestion at a time (a person's, or the daemon's
        # finishing of one cut short), striped by id; and the starts the daemon has
        # submitted to the file pool, with when it may try each again.
        self._suggestion_stripes = tuple(threading.Lock() for _ in range(SUGGESTION_STRIPES))
        self._resuming: dict[str, tuple[int, float]] = {}
        self._closed = False

    def close(self) -> None:
        self._stop_catalog()                    # from here `_closed`: no runner is adopted after
        with self._lock:
            runners = list(self.runners.values())
        for runner in runners:
            runner.stop()
        deadline = time.monotonic() + RUNNER_STOP_WAIT_S
        self.polls.shutdown(wait=False, cancel_futures=True)
        # File ops write into the state root: an attachment's copy, a worktree. One
        # still running when close() returned finished after its owner had removed
        # the root, and made it again (review of #47). The ones running finish here,
        # while the root and the store are still there; queued ones never run, and
        # the pool takes none after. Each is bounded (a capped file read, git under
        # its caps), as the ops the daemon's own pools wait for are.
        self.files.shutdown(wait=True, cancel_futures=True)
        self.history_reads.shutdown(wait=True, cancel_futures=True)
        self.wakes.close()
        # A turn runner writes into the state root too: the store, an approval's request,
        # `conversations/models.json`, `turn.json`. One still in its iteration when close()
        # returned made the removed root again. Each finishes that iteration here, within
        # a bound; the store refuses what one still going writes after it closes (`writing`).
        late = [runner.attempt_id for runner in runners if not runner.join(deadline - time.monotonic())]
        if late:
            self.log.warning("turn runners still going %g s after close(); the conversation store refuses "
                             "what they write now: %s", RUNNER_STOP_WAIT_S, ", ".join(late))
        for runner in runners:
            # A runner that reached its outcome and was stopped before its report.
            driver = getattr(runner, "driver", None)
            if getattr(driver, "outcome", None) is not None and getattr(runner, "outcome_reported", True) is False:
                self.log.warning("turn %s stopped with its outcome unreported: message %s settles when a later "
                                 "daemon replays the attempt", runner.attempt_id, runner.message_id)
        self.store.close()

    # --- the socket seam -------------------------------------------------------

    @staticmethod
    def owns(op: str) -> bool:
        return op in OPS

    def pool_for(self, op: str):
        if op in POLL_OPS:
            return self.polls
        if op in ("conversation.open", "conversation.history"):
            return self.history_reads
        if op in FILE_OPS:
            return self.files
        return self.daemon.requests

    def live_runners(self) -> int:
        """Turn runners still going: each holds its relay connection and reads its
        stdout, descriptors the daemon keeps back from client connections (C-16.7)."""
        return sum(1 for runner in list(self.runners.values()) if not runner.finished.is_set())

    def respond(self, conn, write_lock, req: protocol.Request, peer: AuditToken | None) -> None:
        ended = getattr(self.daemon, "_ended_here", None)

        def gone() -> bool:
            return descriptors.client_gone(conn)
        gone.ended_here = (lambda: ended(conn)) if ended is not None else (lambda: False)
        if descriptors.read_only(req.op, req.args) and gone():
            # C-16.7: the client hung up while this waited for a thread: a read
            # has no one to answer. A write still runs (C-5.2). A stopping daemon
            # shut the socket down itself, and so did one that ended the stream
            # after a broken reply: neither is a client leaving.
            if not self.daemon.stopping.is_set() and not gone.ended_here():
                self.daemon._count_connection("abandoned", req.op)
            return
        try:
            response = protocol.ok(req.id, self.handle(req.op, req.args, peer, client_gone=gone))
        except ConversationError as exc:
            if req.op in suggestions.SUGGESTION_OPS:
                response = protocol.fail(req.id, suggestions.error_code(exc), suggestions.scrub_error(exc),
                                         suggestions.error_fix(exc))
            elif "workspace_status" in suggestions.error_details(exc):
                # C-26.10: a checked folder status (an unreadable protected-path
                # spelling) answers with the template `workspace.check` gives; its
                # own words name the path and the OS error, for daemon.log only.
                response = protocol.fail(req.id, exc.code, suggestions.scrub_error(exc), suggestions.error_fix(exc))
                refusals.log_detail(self.log, req.op, exc)
            else:
                response = protocol.fail(req.id, exc.code, suggestions.scrubbed_line(f"{exc.reason}: {exc}"),
                                         suggestions.scrubbed_line(exc.fix) if exc.fix is not None else None)
        except (protocol.ProtocolError, AdapterError) as exc:
            if req.op in suggestions.SUGGESTION_OPS:
                response = protocol.fail(req.id, suggestions.error_code(exc), suggestions.scrub_error(exc),
                                         suggestions.error_fix(exc))
            else:
                response = protocol.refuse(req.id, exc)
            refusals.log_detail(self.log, req.op, exc)
        except (ValueError, TypeError, KeyError) as exc:
            message = (suggestions.scrub_error(exc, prefix="invalid arguments: ")
                       if req.op in suggestions.SUGGESTION_OPS else
                       protocol.REFUSAL_MESSAGES["invalid-args"])
            response = protocol.fail(req.id, 2, message)
        except Exception as exc:
            self.log.error("%s", suggestions.scrub_error(exc))
            response = protocol.fail(req.id, 1, "operation failed; inspect daemon status")
        descriptors.send_reply(conn, write_lock, response, end_stream=getattr(self.daemon, "_end_stream", None))

    def handle(self, op: str, args: dict, peer: AuditToken | None, *,
               client_gone: Callable[[], bool] | None = None) -> dict:
        """One conversation op. `client_gone`, from the socket, ends a long poll
        whose client has left (C-16.7)."""
        if not isinstance(args, dict):
            raise ConversationError("bad-args", "args must be an object")
        handler = getattr(self, "op_" + op.replace(".", "_"))
        if op in POLL_OPS:
            return handler(args, peer, client_gone=client_gone)
        return handler(args, peer)

    def _app_executables(self) -> tuple[str, ...]:
        """C-25.6, D-21: the installed app. A development daemon (any state root but
        ~/.subfleet) also accepts the development build named when it started."""
        dev = checked_override("SUBFLEET_DEV_APP_EXECUTABLE", os.environ.get("SUBFLEET_DEV_APP_EXECUTABLE"))
        if dev and self.root.resolve() != production_state_root():
            return (*APP_EXECUTABLES, dev)
        return APP_EXECUTABLES

    def _person(self, peer: AuditToken | None, what: str):
        """C-25.6: refuse agents Subfleet launched; accept only the app (D-PB1: a
        terminal is not enough)."""
        verdict = judge(peer, root=str(self.root), allowed_paths=self._allowed_app_paths)
        if not verdict.person:
            raise ConversationError("person-only", f"{what} is a person's decision: {verdict.reason}", code=7,
                                    fix="answer it in the Subfleet app")
        return verdict

    # --- ops: discovery --------------------------------------------------------

    def op_capabilities(self, args, peer) -> dict:
        from .. import __version__
        return {"protocol": protocol.PROTOCOL_VERSION, "daemon_version": __version__,
                "conversation_schema": CONVERSATION_SCHEMA, "capabilities": list(CAPABILITIES), "limits": LIMITS,
                "codex_writable": self._codex_writable(), "steer_providers": ["claude", "codex"]}

    def op_conversation_runs(self, args, peer) -> dict:
        """The detached jobs a conversation's turns dispatched (design §12): what
        its sub-agents are, where each runs and on which model. A Claude turn's
        tools carry its session id, which `subfleet run` records as the caller."""
        conversation = self.store.conversation(args["conversation_id"])
        sid = conversation.get("native_session_id")
        limit = max(1, min(int(args.get("limit") or 50), 200))
        if not sid:
            return {"runs": []}
        latest = "(SELECT {col} FROM attempts a WHERE a.job_id=j.job_id ORDER BY a.seq DESC LIMIT 1)"
        rows = self.daemon.store.query(
            "SELECT j.job_id, j.name, j.kind, j.state, j.task, j.tier, j.sandbox, j.full_access, "
            "j.wait_reason, j.created_at, j.started_at, j.finished_at, j.out_path, j.workdir, "
            f"{latest.format(col='lane_id')} AS lane_id, {latest.format(col='model_served')} AS model_served, "
            f"{latest.format(col='model_requested')} AS model_requested, "
            f"{latest.format(col='state')} AS attempt_state, "
            "(SELECT COUNT(*) FROM attempts a WHERE a.job_id=j.job_id) AS attempts "
            # A turn is the conversation itself and a revive continues its session:
            # neither is a sub-agent it dispatched.
            "FROM jobs j WHERE j.caller_session=? AND j.kind NOT IN ('turn','revive') "
            "ORDER BY j.created_at DESC, j.rowid DESC LIMIT ?",
            (sid, limit))
        return {"runs": [public_job(row) for row in rows]}

    def op_models_list(self, args, peer) -> dict:
        """The models this fleet routes, each with the value a conversation stores
        and what the providers' own catalogs last said about it (design D-19)."""
        provider = args.get("provider")
        policy = self.daemon.policy
        observed = self._catalog_cache()
        retired = policy.get("retired") or {}
        models = []
        for short in fresh_models(policy, provider or None):
            entry = policy["models"][short]
            seen = observed.get(entry["provider"], {}).get(entry["id"], {})
            # `default` is whatever one account's settings pick; a conversation names a model.
            values = [v for v in seen.get("values") or [] if v != "default"]
            models.append({"short": short, "id": entry["id"], "provider": entry["provider"],
                           "retired": short in retired or entry["id"] in retired,
                           "value": values[0] if values else entry["id"], "values": values or [entry["id"]],
                           "efforts": (claude_turn.offered_efforts([str(x) for x in seen["efforts"]])
                                       if entry["provider"] == "claude" and isinstance(seen.get("efforts"), list)
                                       else seen.get("efforts")),
                           "default_effort": entry.get("effort"),
                           "conversation_default_effort": self._default_effort(entry["provider"], entry["id"]),
                           "fast": {"supported": seen.get("fast"),
                                    "billing": "usage credits" if entry["provider"] == "claude" else "plan limits"},
                           "image_input": seen.get("image_input"), "observed_at": seen.get("observed_at")})
        defaults = {}
        for name in ("claude", "codex"):
            if not provider or provider == name:
                default = default_model(policy, name)
                if default:
                    defaults[name] = policy["models"][default]["id"]
        return {"models": models, "default_models": defaults,
                "source": "policy, and each provider's catalog as a turn last reported it"}

    def _default_effort(self, provider: str, model_id: str) -> str | None:
        """C-26.8: the effort a turn of `model_id` runs at when its message names
        none: the policy's `conversations.default_effort` for the provider (ultracode
        for Claude), where the catalog a turn last reported for the model offers it;
        None otherwise, which leaves the provider's own default."""
        section = self.daemon.policy.get("conversations") or {}
        if "default_effort" in section and section["default_effort"] is None:
            return None                     # `default_effort: null`: no default for any provider
        configured = {**CONVERSATION_DEFAULT_EFFORT, **(section.get("default_effort") or {})}
        effort = configured.get(provider)
        if not effort:
            return None
        levels = (self._catalog_cache().get(provider) or {}).get(model_id, {}).get("efforts") or []
        offered = claude_turn.offered_efforts([str(x) for x in levels]) if provider == "claude" else list(levels)
        return effort if effort in offered else None

    def _catalog_cache(self) -> dict:
        try:
            with open_state(self.root / "conversations" / "models.json") as stream:
                return json.load(stream)
        except (OSError, ValueError):
            return {}

    def _on_catalog(self, provider: str, lane_id: str | None, catalog: list) -> None:
        """Merge one turn's provider catalog into `conversations/models.json`."""
        from ..guardian import atomic_publish
        with self._models:
            data = self._catalog_cache()
            models: dict[str, dict] = {}
            for entry in catalog:
                model = models.setdefault(entry["model"], {"values": [], "efforts": entry.get("efforts"),
                                                           "fast": entry.get("fast"),
                                                           "image_input": entry.get("image_input")})
                if entry["value"] not in model["values"]:
                    model["values"].append(entry["value"])
                if entry.get("context_1m") is False and entry["value"] != "default":
                    # A value without the 1M context goes first: it is the model as named.
                    model["values"].remove(entry["value"])
                    model["values"].insert(0, entry["value"])
            now = utcnow()
            section = data.setdefault(provider, {})
            for model_id, model in models.items():
                lanes = {**(section.get(model_id) or {}).get("lanes", {}), **({lane_id: now} if lane_id else {})}
                section[model_id] = {**model, "observed_at": now, "lanes": lanes}
            with self.store.writing():          # open, and never making the state root (C-25.3)
                path = self.store.subdirectory("conversations") / "models.json"
                atomic_publish(path, (json.dumps(data, sort_keys=True, indent=1) + "\n").encode())

    # --- ops: conversations ----------------------------------------------------

    def config(self) -> dict:
        """The policy's `conversations` section over its defaults (C-26.9, C-30.1, C-25.4)."""
        return {**CONVERSATION_DEFAULTS, **(self.daemon.policy.get("conversations") or {})}

    def op_conversation_list(self, args, peer) -> dict:
        from .catalog import activity_times
        activity = activity_times(self.root)
        rows = self.store.list_conversations(provider=args.get("provider"), limit=None)
        for row in rows:
            row["last_activity"] = self._last_activity(row, activity)
        rows.sort(key=lambda c: c["last_activity"], reverse=True)
        limit = max(1, min(int(args.get("limit") or 200), 1000))
        conversations = [self._view(c) for c in rows[:limit]]
        out = {"conversations": conversations}
        if args.get("include_catalog", True):
            from .catalog import read_catalog, refresh_running
            bound = {(c["provider"], c["native_session_id"]) for c in conversations if c["native_session_id"]}
            # D-23: the catalog is read as it is; a missing or old one is reported,
            # and the control loop's next run replaces it. Nothing here scans.
            catalog = read_catalog(self.root, query=args.get("query"), exclude=bound,
                                   limit=int(args.get("limit") or 200), before=args.get("before"),
                                   include_archived=bool(args.get("include_archived")),
                                   stale_after_s=self._catalog_stale_after_s())
            catalog["refreshing"] = bool(refresh_running(self.root))
            live = set(catalog.pop("live_elsewhere", ()))
            for view in conversations:
                view["live_elsewhere"] = (view["provider"] == "claude"
                                          and canonical_native(view["native_session_id"]) in live)
            out["catalog"] = catalog
        return out

    def _view(self, conversation: dict) -> dict:
        last = self.store.one("SELECT message_id,state,state_reason,updated_at FROM messages WHERE conversation_id=? "
                              "ORDER BY seq DESC LIMIT 1", (conversation["conversation_id"],))
        pending = self.store.one("SELECT COUNT(*) n FROM approvals WHERE conversation_id=? AND state='pending'",
                                 (conversation["conversation_id"],))["n"]
        return {**{k: conversation.get(k) for k in ("conversation_id", "provider", "native_session_id", "title", "title_source",
                                                    "workspace", "workspace_kind", "worktree", "allow_main", "lane_id",
                                                    "settings", "origin", "handoff_from", "legacy_hold", "created_at",
                                                    "updated_at")},
                "last_activity": conversation.get("last_activity") or conversation.get("updated_at"),
                # C-30.4: the legacy import's hold is its own column, so no outcome
                # lifts it, but to a client it is a block like any other (the app
                # shows a conversation with `blocked_by` as needing a decision).
                "blocked_by": conversation.get("blocked_by") or (LEGACY_OWNER if conversation.get("legacy_hold") else None),
                "last_message": last, "pending_approvals": pending,
                "active": bool(last and last["state"] not in TERMINAL_STATES and last["state"] != QUEUED)}

    @staticmethod
    def _last_activity(conversation: dict, activity: dict) -> str:
        """The row or its native transcript at the last catalog run; never a scan."""
        updated = datetime.fromisoformat(conversation["updated_at"].replace("Z", "+00:00"))
        native = conversation.get("native_session_id")
        mtime = activity.get((conversation["provider"], canonical_native(native))) if native else None
        if mtime is not None:
            updated = max(updated, datetime.fromtimestamp(mtime, UTC))
        return updated.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")

    def _view_live(self, conversation: dict) -> dict:
        """`_view` plus `live_elsewhere`, from the last catalog run (D-23: no scan)."""
        view = self._view(conversation)
        view["live_elsewhere"] = False
        if view["provider"] == "claude" and view["native_session_id"]:
            from .catalog import read_catalog
            live = read_catalog(self.root, limit=1, stale_after_s=self._catalog_stale_after_s())["live_elsewhere"]
            view["live_elsewhere"] = canonical_native(view["native_session_id"]) in live
        return view

    def op_conversation_status(self, args, peer) -> dict:
        """Focused refresh: state and message identities, with no transcript read.

        Include every identity, even if it settled before the client saw its
        queued change. Bodies are fetched only for unknown/changed identities.
        """
        conversation = self.store.conversation(args["conversation_id"])
        ids = self.store.query("SELECT message_id FROM messages WHERE conversation_id=? ORDER BY seq",
                               (conversation["conversation_id"],))
        return {"conversation": self._view_live(conversation), "message_ids": [m["message_id"] for m in ids]}

    def op_conversation_open(self, args, peer) -> dict:
        if args.get("conversation_id"):
            conversation = self.store.conversation(args["conversation_id"])
        else:
            native = args.get("native") or {}
            conversation = self._open_native(native)
        cid = conversation["conversation_id"]
        cursor = self.store.one("SELECT COALESCE(MAX(seq),0) s FROM events WHERE conversation_id=?", (cid,))["s"]
        return {"conversation": self._view_live(conversation), "messages": [self._receipt(m, text=True) for m in self.store.messages(cid)],
                "events_cursor": cursor, "pending_approvals": [self._approval_view(a) for a in
                                                               self.store.approvals(conversation_id=cid)],
                "history": self.op_conversation_history({"conversation_id": cid}, peer)}

    def _open_native(self, native: dict) -> dict:
        from .catalog import native_session
        provider, session_id = native.get("provider"), native.get("session_id")
        if provider not in ("claude", "codex") or not isinstance(session_id, str) or not session_id:
            raise ConversationError("bad-native", "native needs a provider and a session_id")
        session_id = canonical_native(session_id)          # one spelling per session (review L1)
        existing = self.store.by_native(provider, session_id)
        if existing:
            return existing
        found = native_session(provider, session_id, home=native.get("home"), root=self.root,
                               lanes=self.daemon.store.lane_rows())
        if found is None:
            raise ConversationError("unknown-session", f"no {provider} session {session_id} was found")
        if not found.get("continuable"):
            raise ConversationError("not-continuable", found.get("continue_blocker") or "this session cannot continue here",
                                    code=7, fix="use a handoff")
        settings = {"model": found["model_value"], "effort": None, "fast": False,
                    "permission": found["permission"], "auto_continue": True}
        # C-26.13: serialize the binding with reservation. Catalog/filesystem
        # work is already finished; only SQL runs while the main lock is held.
        with self._native_open_guard(provider, session_id):
            conversation, _ = self.store.create_conversation(
                provider=provider, workspace=found["cwd"], workspace_kind="in-place", settings=settings, origin="native",
                native_session_id=session_id, title=found.get("title"), lane_id=found.get("lane_id"))
        return conversation

    @contextlib.contextmanager
    def _native_open_guard(self, provider: str, session_id: str):
        """Use the job store's read interface, under its writer guard when available."""
        jobs = self.daemon.store
        transaction = getattr(jobs, "transaction", None)
        # The daemon's Store routes query/one to its writing connection while
        # this transaction is held (C-3.7). Read-only store adapters have no
        # reservation writer to serialize with, but still check ownership.
        guard = transaction("conversation.native_checked") if transaction else contextlib.nullcontext()
        with guard:
            self._check_native_open(jobs, provider, session_id)
            yield

    @staticmethod
    def _check_native_open(jobs, provider: str, session_id: str) -> None:
        for _, holder in resource_leases.native_holds(jobs.query, resource_leases.native_key(provider, session_id)):
            live = jobs.one("SELECT job_id FROM jobs WHERE job_id=? AND "
                              "(state NOT IN ('succeeded','failed','cancelled','lost') OR EXISTS "
                              "(SELECT 1 FROM attempts WHERE attempts.job_id=jobs.job_id AND "
                              "state IN ('reserved','starting','running','finalizing','quarantined'))) "
                              "UNION SELECT j.job_id FROM jobs j JOIN attempts a USING(job_id) "
                              "WHERE a.attempt_id=? AND (j.state NOT IN ('succeeded','failed','cancelled','lost') "
                              "OR a.state IN ('reserved','starting','running','finalizing','quarantined'))",
                            (holder, holder))
            if live:
                raise ConversationError("native-held", f"native session is held by live job {live['job_id']}",
                                        code=7, fix="wait for that job to finish")

    @staticmethod
    def _check_request_id(request_id: Any) -> str:
        """A create's or handoff's request id: 1 to 128 characters, never in the
        namespace a suggestion's Start once named its conversation by (C-25.7)."""
        if not isinstance(request_id, str) or not 1 <= len(request_id) <= 128:
            raise ConversationError("bad-request-id", "request_id must be 1 to 128 characters")
        if request_id.startswith(suggestions.RESERVED_REQUEST_PREFIX):
            raise ConversationError("reserved-request-id", f"request ids beginning "
                                    f"{suggestions.RESERVED_REQUEST_PREFIX!r} are reserved for suggested conversations",
                                    fix="use a new UUID")
        return request_id

    @staticmethod
    def _create_settings(provider: str, settings: Any) -> dict:
        if provider not in PROVIDERS:
            raise ConversationError("bad-provider", "provider is claude or codex")
        return validate_settings(provider, settings)

    def op_conversation_create(self, args, peer) -> dict:
        provider = args.get("provider") or "claude"
        request_id = self._check_request_id(args.get("request_id"))
        settings = self._create_settings(provider, args.get("settings"))
        allow_main = bool(args.get("allow_main"))
        if allow_main or settings["permission"] in ("accept-edits", "bypass"):
            self._person(peer, "starting a conversation on main or above Ask")
            if settings["permission"] in ("accept-edits", "bypass") and args.get("confirm_widen") is not True:
                raise ConversationError("confirm-widen", "a policy above Ask needs confirm_widen: true")
        self._check_codex_policy(provider, settings)
        kind = args.get("workspace_kind") or "in-place"
        if not args.get("workspace"):
            if kind != "in-place":
                raise ConversationError("bad-workspace", "No folder sessions cannot use a worktree")
            # A draft with No folder must never inherit the daemon's repository.
            # The request id selects a private, stable scratch folder on retries.
            key = hashlib.sha256(request_id.encode()).hexdigest()
            with self.store.writing():
                workspace = str(self.store.subdirectory(Path("conversations/workspaces") / key))
        else:
            workspace = folders.canonical(str(args["workspace"]))
        workspace = self._validate_workspace(provider, workspace, settings, kind=kind, allow_main=allow_main)
        existing = self.store.one("SELECT conversation_id FROM conversations WHERE request_id=?", (request_id,))
        if existing is None:
            settings["model"] = self._new_model(provider, settings["model"])
        if kind == "worktree" and existing is None and self._git_toplevel(workspace) is None:
            raise ConversationError("not-a-repository", "a worktree conversation needs a git repository")
        conversation, created = self.store.create_conversation(
            provider=provider, workspace=workspace, workspace_kind=kind, settings=settings, origin="new",
            title=args.get("title"), allow_main=allow_main, request_id=request_id)
        if conversation["workspace_kind"] == "worktree" and not conversation.get("worktree"):
            # A new conversation, or a repeat of a create whose cut failed or was
            # cut short by a crash: the same request id finishes the same worktree.
            conversation = self._cut_worktree(conversation)
        return {"conversation": self._view(conversation), "created": created}

    def op_workspace_check(self, args, peer) -> dict:
        """Preview a fresh create. Older clients send only the folder and permission."""
        workspace = args.get("workspace")
        try:
            provider = args.get("provider") or "claude"
            settings = self._create_settings(provider, {"model": args.get("model", "workspace-check"),
                                                        "permission": args.get("permission", "ask")})
            self._check_codex_policy(provider, settings)
            kind = args.get("workspace_kind") or "in-place"
            planned = not workspace
            if planned:
                if kind != "in-place":
                    raise ConversationError("bad-workspace", "No folder sessions cannot use a worktree")
                # Preview the private scratch location without making a folder.
                workspace = str(self.root / "conversations/workspaces/workspace-check")
            workspace = self._validate_workspace(provider, str(workspace), settings,
                                                 kind=kind, allow_main=bool(args.get("allow_main")), planned=planned)
            if "model" in args:
                self._new_model(provider, settings["model"])
            return {"ok": True, "reason": None, "fix": None, "workspace": workspace}
        except (ConversationError, AdapterError) as exc:
            if isinstance(exc, AdapterError):
                reason, fix = protocol.refusal_text(exc)
            elif exc.reason == "protected-workspace":
                # Only the checked folder label may appear in a preview (C-26.10).
                reason, fix = suggestions.scrub_error(exc), suggestions.error_fix(exc)
            else:
                reason = suggestions.scrubbed_line(f"{exc.reason}: {exc}")
                fix = suggestions.scrubbed_line(exc.fix) if exc.fix is not None else None
            result = {"ok": False, "reason": reason, "fix": fix, "workspace": workspace}
            if exc.reason in ("unknown-model", "resume-only-model"):
                result["model_refused"] = True  # the folder passed, keep it selected
            return result

    def _validate_workspace(self, provider: str, workspace: str | None, settings: dict, *,
                            kind: str, allow_main: bool, planned: bool = False) -> str:
        """C-26.10 and C-13.2: check and create take precisely this path."""
        if not isinstance(workspace, str) or not workspace:
            raise ConversationError("bad-workspace", "workspace must be an existing directory",
                                    fix="choose a folder or use a new scratch folder")
        workspace = folders.canonical(workspace)
        if not planned and not os.path.isdir(workspace):
            raise ConversationError("bad-workspace", "workspace must be an existing directory",
                                    fix="choose a folder or use a new scratch folder")
        if kind not in ("in-place", "worktree"):
            raise ConversationError("bad-workspace", "workspace_kind is in-place or worktree")
        self._check_workspace(provider, workspace, settings)
        if kind == "worktree" and self._git_toplevel(workspace) is None:
            raise ConversationError("not-a-repository", "a worktree conversation needs a git repository",
                                    fix=suggestions.ERROR_FIXES["not-a-repository"])
        if kind == "in-place" and settings["permission"] != "read-only" and not allow_main:
            from ..salvage import validate_writable_workdir
            try:
                existing = Path(workspace)
                while planned and not existing.exists() and existing != existing.parent:
                    existing = existing.parent
                validate_writable_workdir(str(existing), timeout_s=self._git_timeout_s())
            except AdapterError as exc:
                raise ConversationError("protected-branch", suggestions.ERROR_MESSAGES["protected-branch"],
                                        code=suggestions.error_code(exc), fix="choose another branch") from exc
            except SalvageError as exc:
                raise ConversationError("git-unavailable", suggestions.ERROR_MESSAGES["git-unavailable"], code=1,
                                        fix="try again") from exc
        return workspace

    def _git_toplevel(self, directory: str) -> str | None:
        from ..salvage import git_toplevel
        try:
            return git_toplevel(directory, timeout_s=self._git_timeout_s())
        except SalvageError as exc:
            raise ConversationError("git-unavailable", suggestions.ERROR_MESSAGES["git-unavailable"], code=1,
                                    fix="try again") from exc

    def _git_timeout_s(self, key: str = "workspace_git_timeout_s") -> float:
        return float((self.daemon.policy.get("caps") or {}).get(key) or 60)

    def _cut_worktree(self, conversation: dict) -> dict:
        """D-16, D-25: a new worktree on its own branch, cut from the checkout the
        person picked, recorded on the conversation (path, branch, source, base).
        Idempotent: a worktree an interrupted earlier call already added on this
        conversation's branch is adopted; a directory that is not one is rebuilt."""
        cid = conversation["conversation_id"]
        source = conversation["workspace"]
        top = self._git_toplevel(source)
        if top is None:
            raise ConversationError("not-a-repository", "a worktree conversation needs a git repository")
        parent = self.store.subdirectory("worktrees")
        target = parent / f"conversation-{cid}"
        branch = f"subfleet/{cid}"
        timeout = self._git_timeout_s()

        def git(*argv: str, cwd: str | Path = top, cap: float = timeout) -> subprocess.CompletedProcess:
            try:
                return subprocess.run(["git", "-C", str(cwd), *argv], capture_output=True, text=True,
                                      errors="backslashreplace", timeout=cap, env=build_environment())
            except (OSError, subprocess.SubprocessError) as exc:
                raise ConversationError("worktree-failed", suggestions.ERROR_MESSAGES["worktree-failed"], code=1,
                                        fix="repeat conversation.create with the same request_id") from exc

        adopted = False
        if target.exists():
            head = git("symbolic-ref", "--quiet", "--short", "HEAD", cwd=target) if (target / ".git").is_file() else None
            if head is not None and head.returncode == 0 and head.stdout.strip() == branch:
                adopted = True
            else:
                # Not a worktree on this branch (an add cut short). No turn ever ran
                # in it: a conversation dispatches only once its worktree is recorded.
                # Only its own registration goes: a repository-wide `git worktree
                # prune` would drop every other one whose tree is missing (d635).
                shutil.rmtree(target, ignore_errors=True)
                discard_registration(top, target, timeout=timeout)
        if not adopted:
            has_branch = git("rev-parse", "--verify", "--quiet", f"refs/heads/{branch}").returncode == 0
            argv = ["worktree", "add", str(target), branch] if has_branch else ["worktree", "add", "-b", branch, str(target)]
            made = git(*argv, cap=self._git_timeout_s("worktree_add_timeout_s"))
            if made.returncode:
                # Details belong only in the local daemon.log, scrubbed whole.
                self.log.warning("%s", suggestions.scrubbed_line("git worktree add diagnostic: " + made.stderr))
                raise ConversationError("worktree-failed", "git worktree add failed",
                                        code=1, fix="repeat conversation.create with the same request_id")
            os.chmod(target, 0o700)
        base = git("rev-parse", "--verify", "HEAD", cwd=target)
        # A conversation started in a subdirectory works in the same subdirectory.
        relative = os.path.relpath(source, top)
        inside = target / relative if relative != "." and not relative.startswith("..") else target
        workspace = inside if inside.is_dir() else target
        record = {"path": str(target), "branch": branch, "source": source, "repository": top,
                  "base": base.stdout.strip() if base.returncode == 0 else None, "created_at": utcnow()}
        return self.store.update_conversation(cid, workspace=str(workspace), worktree=record)

    def op_conversation_settings(self, args, peer) -> dict:
        conversation = self.store.conversation(args["conversation_id"])
        after = validate_settings(conversation["provider"], {**conversation["settings"], **(args.get("settings") or {})})
        if after["model"].removesuffix("[1m]") != conversation["settings"]["model"].removesuffix("[1m]"):
            after["model"] = self._new_model(conversation["provider"], after["model"])
        fields: dict[str, Any] = {"settings": after}
        if widens(conversation["settings"], after):
            self._person(peer, "widening a conversation's permissions")
            if args.get("confirm_widen") is not True:
                raise ConversationError("confirm-widen", "a wider policy needs confirm_widen: true")
        if "allow_main" in args and bool(args["allow_main"]) != conversation["allow_main"]:
            if args["allow_main"]:
                self._person(peer, "working on main")
            fields["allow_main"] = bool(args["allow_main"])
        self._check_codex_policy(conversation["provider"], after)
        self._check_workspace(conversation["provider"], conversation["workspace"], after)
        return {"conversation": self._view_live(self.store.update_conversation(conversation["conversation_id"], **fields))}

    def op_conversation_rename(self, args, peer) -> dict:
        return {"conversation": self._view_live(self.store.rename_conversation(
            args["conversation_id"], args.get("title")))}

    def op_conversation_unblock(self, args, peer) -> dict:
        verdict = self._person(peer, "unblocking an unfinished turn")
        conversation = self.store.conversation(args["conversation_id"])
        if args.get("confirm") is not True or args.get("choice") not in ("continue", "leave"):
            raise ConversationError("confirm", "unblock needs choice continue|leave and confirm: true")
        if conversation["blocked_by"] not in ("unfinished-turn", "delivery-unknown"):
            if conversation.get("legacy_hold"):
                # C-30.4: the import's own hold; only a pass that finds the session settled lifts it.
                raise ConversationError(LEGACY_OWNER, f"the legacy cockpit may be using this session: "
                                        f"{conversation['legacy_hold']}", code=7,
                                        fix="settle it in the cockpit, then run python -m subfleet.importer "
                                            "--legacy-cockpit")
            raise ConversationError("not-blocked", "the conversation is not blocked by an unfinished turn")
        if conversation["blocked_by"] == "delivery-unknown":
            raise ConversationError("resolve-first", "resolve the delivery-unknown message first",
                                    fix="message.resolve")
        self._record_note(conversation, args["choice"], verdict)
        return {"conversation": self._view_live(self.store.update_conversation(conversation["conversation_id"],
                                                                               blocked_by=None))}

    def _record_note(self, conversation: dict, choice: str, verdict) -> None:
        """D-13: 'leave' sends a one-line note first so the next turn does not resume
        the stopped work; 'continue' lets Claude continue it."""
        if choice != "leave":
            return
        last = self.store.one("SELECT message_id FROM messages WHERE conversation_id=? AND origin='person' "
                              "ORDER BY seq DESC LIMIT 1", (conversation["conversation_id"],))
        text = ("[Subfleet] The previous turn was stopped by the person and must not be resumed. "
                "Wait for the next message.")
        self.store.submit_message(conversation_id=conversation["conversation_id"], message_id=str(uuid.uuid4()),
                                  after_message_id=last["message_id"] if last else None, text=text, attachments=[],
                                  settings=conversation["settings"], origin="unblock-note")

    def op_conversation_history(self, args, peer) -> dict:
        from .history import page
        conversation = self.store.conversation(args["conversation_id"])
        messages = self.store.query("SELECT message_id,turn_ref FROM messages WHERE conversation_id=?", (conversation["conversation_id"],))
        attempt = self.daemon.store.one(
            "SELECT a.transcript_path FROM attempts a JOIN jobs j USING(job_id) "
            "WHERE j.kind='turn' AND j.name=? AND a.native_session_id=? AND a.transcript_path IS NOT NULL "
            "ORDER BY a.reserved_at DESC LIMIT 1", (f"turn-{conversation['conversation_id']}", conversation["native_session_id"]))
        return page(conversation, root=self.root, before=args.get("before"), limit=int(args.get("limit") or 50),
                    lanes=self.daemon.store.lane_rows(), resolved_only=True,
                    known_path=attempt["transcript_path"] if attempt else None,
                    owned={m["message_id"] for m in messages}, owned_turns={m["turn_ref"] for m in messages if m["turn_ref"]})

    # --- ops: events -----------------------------------------------------------

    def _slot(self, peer: AuditToken | None, kind: str) -> threading.Event:
        """C-29.9: one poll of each kind per client; a new one supersedes the old."""
        key = (peer, kind)
        with self._lock:
            old = self._poll_slots.get(key)
            if old is not None:
                old.set()
            flag = threading.Event()
            self._poll_slots[key] = flag
        return flag

    def _poll_over(self, op: str, superseded: threading.Event,
                   client_gone: Callable[[], bool] | None) -> bool:
        """Whether a long poll should answer now whatever the store holds: a newer
        poll of its kind superseded it (C-29.9), the daemon is stopping, or its
        client has closed its socket (C-16.7), which is counted, since no one
        reads that answer. The store's wait asks at least every 0.5 s."""
        stopping = getattr(self.daemon, "stopping", None)      # a test's daemon may have none
        if superseded.is_set() or (stopping is not None and stopping.is_set()):
            return True
        if client_gone is not None and client_gone():
            if not getattr(client_gone, "ended_here", lambda: False)():
                self.daemon._count_connection("abandoned", op)
            return True
        return False

    def op_conversation_events(self, args, peer, *, client_gone: Callable[[], bool] | None = None) -> dict:
        cid = args["conversation_id"]
        self.store.conversation(cid)
        after = int(args.get("after") or 0)
        wait_s = max(0.0, min(float(args.get("wait_s") or 0), MAX_WAIT_S))
        superseded = self._slot(peer, "events")
        page = self.store.events_after(cid, after, limit=int(args.get("limit") or 500))
        if not page["events"] and not page["reset"] and wait_s:
            def ready():
                return self._poll_over("conversation.events", superseded, client_gone) or bool(self.store.one(
                    "SELECT 1 FROM events WHERE conversation_id=? AND seq>?", (cid, after)))
            self.store.wait(ready, wait_s)
            if superseded.is_set():
                return {"events": [], "next": after, "reset": False, "superseded": True}
            page = self.store.events_after(cid, after, limit=int(args.get("limit") or 500))
        return page

    def op_conversation_watch(self, args, peer, *, client_gone: Callable[[], bool] | None = None) -> dict:
        after = int(args.get("after") or 0)
        wait_s = max(0.0, min(float(args.get("wait_s") or 0), MAX_WAIT_S))
        superseded = self._slot(peer, "watch")
        result = self.store.changes_after(after)
        if not result["changes"] and wait_s:
            self.store.wait(lambda: self._poll_over("conversation.watch", superseded, client_gone)
                            or bool(self.store.one("SELECT 1 FROM changes WHERE seq>?", (after,))), wait_s)
            if superseded.is_set():
                return {"changes": [], "next": after, "superseded": True}
            result = self.store.changes_after(after)
        return result

    # --- ops: messages ---------------------------------------------------------

    def op_message_submit(self, args, peer) -> dict:
        conversation = self.store.conversation(args["conversation_id"])
        if conversation.get("archived_at"):
            raise ConversationError("archived", "the conversation is archived")
        if conversation["workspace_kind"] == "worktree" and not conversation.get("worktree"):
            raise ConversationError("worktree-missing", "the conversation's worktree was not created",
                                    fix="repeat conversation.create with the same request_id")
        message_id = canonical_uuid(args["message_id"])
        existing = self.store.find_message(message_id)
        if existing and existing["state"] == CANCELLED and existing["state_reason"] == "withdrawn-before-receipt":
            return self._receipt(existing, created=False)
        # C-24.2: retries compare the accepted settings, even when the
        # conversation default or the route for an explicit pin has moved.
        settings = validate_settings(conversation["provider"], args.get("settings") or
                                     (existing or conversation)["settings"])
        routed_model = None
        if existing is None:
            if settings["model"].removesuffix("[1m]") != conversation["settings"]["model"].removesuffix("[1m]"):
                routed_model = self._new_model(conversation["provider"], settings["model"])
            if widens(conversation["settings"], settings):
                raise ConversationError("settings-mismatch", "a message cannot widen the conversation's permissions",
                                        fix="change it with conversation.settings and confirm_widen: true")
            self._check_codex_policy(conversation["provider"], settings)
        attachments = list(args.get("attachments") or [])
        if conversation["provider"] == "claude":
            size = len(str(args.get("text") or "").encode()) + sum(
                (self.store.attachment(a) or {}).get("bytes", 0) * 4 // 3 + 64 for a in attachments)
            if size > LIMITS["relay_frame_bytes"] - 65_536:
                raise ConversationError("message-too-large", "text and images together are too large for one message")
        message, created = self.store.submit_message(
            conversation_id=conversation["conversation_id"], message_id=message_id,
            after_message_id=args.get("after_message_id"), text=str(args.get("text") or ""),
            attachments=attachments, settings=settings, routed_model=routed_model)
        if created:
            self._yield_wakes(conversation["conversation_id"])
            self.daemon._notify()
        return self._receipt(message, created=created)

    def _yield_wakes(self, cid: str) -> None:
        """A queued wake yields to newly accepted person input, even at capacity.
        The ordinary guarded cancellation refuses once an attempt has started.
        """
        for m in self.store.query("SELECT * FROM messages WHERE conversation_id=? AND origin='wake' "
                                  "AND state IN ('queued','waiting')", (cid,)):
            job = self._turn_job(m)
            if job and not self._cancel_job_without_attempt(job["job_id"]):
                continue
            self.store.set_state(m["message_id"], QUEUED, reason="person-message-priority", expect=(QUEUED, WAITING),
                                 turn_seq=m["turn_seq"] + 1, job_id=None)

    def op_conversation_wake(self, args, peer) -> dict:
        from .wakes import normalize
        session = args.get("session_id")
        conversation = self.bound_session(session) if isinstance(session, str) else None
        if conversation is None and args.get("calling_job"):
            job = self.daemon.store.one("SELECT name FROM jobs WHERE job_id=? AND kind='turn'", (args["calling_job"],))
            if job and job["name"].startswith("turn-"):
                conversation = self.store.conversation(job["name"][5:])
        if conversation is None:
            raise ConversationError("no-conversation", "wake needs a calling session bound to a conversation")
        request_id = canonical_uuid(args["request_id"])
        with self._lock:
            accepted = self.store.one("SELECT created_at FROM wake_requests WHERE conversation_id=? AND request_id=?",
                                      (conversation["conversation_id"], request_id))
            validation_time = datetime.fromisoformat(accepted["created_at"].replace("Z", "+00:00")).timestamp() if accepted else self.wakes.now()
            spec = normalize(runs=args.get("runs"), prs=args.get("prs"), at=args.get("at"), note=args.get("note", ""),
                             now=validation_time)
            # Older completion intents must register before this newer re-arm.
            self._replay_final_wakes()
            return self.wakes.register(conversation["conversation_id"], request_id, spec)

    # --- ops: suggested conversations (C-25.7) ---------------------------------

    def _suggestion_caller(self, args: dict) -> tuple[dict | None, str | None, str | None, str | None]:
        """Who is suggesting: (the origin conversation, the turn's message, the caller's
        session, the calling job). Inside a turn (C-26.13's markers; the CLI sends
        `SUBFLEET_TURN_JOB`) the origin is that turn's conversation and message; else a
        session bound to a conversation (C-26.3) is that conversation's; else there is
        no origin, and the caller's session, if it has one, is recorded."""
        job_id = args.get("calling_job")
        job_id = job_id if isinstance(job_id, str) and 0 < len(job_id) <= 200 else None
        session = args.get("session_id")
        session = canonical_native(session.strip()) if isinstance(session, str) and 0 < len(session.strip()) <= 200 else None
        origin = message = None
        if job_id:
            job = self.daemon.store.one("SELECT name, request_id FROM jobs WHERE job_id=? AND kind='turn'", (job_id,))
            name = str(job["name"] or "") if job else ""
            if name.startswith("turn-"):
                origin = self.store.one("SELECT conversation_id, provider FROM conversations WHERE conversation_id=?",
                                        (name[len("turn-"):],))
                parts = str(job["request_id"] or "").split(":")
                if origin and len(parts) == 3 and parts[0] == "turn" and self.store.one(
                        "SELECT 1 FROM messages WHERE message_id=? AND conversation_id=?",
                        (parts[1], origin["conversation_id"])):
                    message = parts[1]
        if origin is None and session:
            origin = self.bound_session(session)
        return origin, message, session, job_id

    @staticmethod
    def _suggestion_id(args: dict) -> str:
        sid = args.get("suggestion_id")
        if not isinstance(sid, str) or not sid or len(sid) > 64:
            raise ConversationError("bad-suggestion-id", "suggestion_id must name a suggestion")
        return sid

    @contextlib.contextmanager
    def _suggestion_lock(self, suggestion_id: str):
        """One start of a suggestion at a time: a person's, a second click's, or the
        daemon's finishing of one cut short (`_resume_suggestions`)."""
        stripe = self._suggestion_stripes[zlib.crc32(suggestion_id.encode()) % len(self._suggestion_stripes)]
        with stripe:
            yield

    def _start_permission(self, provider: str) -> str:
        """What a start runs at unless the person names another: Ask, or read-only for
        Codex while Codex conversations are (C-26.11)."""
        return "read-only" if provider == "codex" and not self._codex_writable() else "ask"

    def _new_model(self, provider: str, value: str) -> str:
        """C-11.11: a new conversation or a change of model is fresh work."""
        policy = self.daemon.policy
        short = policy_model(policy, provider, value)
        refusals.check_fresh_model(policy, short)
        if value.removesuffix("[1m]") in policy.get("retired", {}):
            return self._listed_model(provider, short)
        return self._stored_model(provider, short, value)

    def _stored_model(self, provider: str, short: str, value: str) -> str:
        """Keep a spelling only if the next turn will resolve it to the selected ID."""
        policy = self.daemon.policy
        model_id = policy["models"][short]["id"]
        try:
            stored = continuation_model(policy, value, provider=provider)
        except PolicyError:
            return model_id
        return value if policy["models"][stored]["id"] == model_id else model_id

    def _suggestion_model(self, provider: str, value: Any) -> str | None:
        """A model hint checked as a turn's model is (C-26.1, C-26.8): one this fleet
        routes for the provider and has not retired. A catalog value or model id is
        kept as given; a policy short name becomes the value `models.list` names."""
        if value is None or value == "":
            return None
        if not isinstance(value, str) or len(value) > 80:
            raise ConversationError("bad-model", "model must name a model in at most 80 characters")
        if value.removesuffix("[1m]") in self.daemon.policy.get("retired", {}):
            raise ConversationError("unknown-model", "model must name an active model this fleet routes",
                                    fix="pick a model from models.list")
        short = policy_model(self.daemon.policy, provider, value)
        listed = self._listed_model(provider, short)
        return listed if value == short else value

    def _listed_model(self, provider: str, short: str) -> str:
        entry = next((m for m in self.op_models_list({"provider": provider}, None)["models"] if m["short"] == short),
                     None)
        if entry is None or entry["retired"]:
            raise ConversationError("unknown-model", "model must name an active model this fleet routes",
                                    fix="pick a model from models.list")
        return self._stored_model(provider, short, entry["value"])

    def _default_model(self, provider: str) -> str:
        listed = self.op_models_list({"provider": provider}, None)
        model_id = listed["default_models"].get(provider)
        entry = next((m for m in listed["models"] if m["id"] == model_id), None)
        if entry is None:
            raise ConversationError("no-model", f"this fleet routes no {provider} model", code=7)
        return entry["value"]

    def _suggestion_workspace(self, provider: str, workspace: Any,
                              worktree: bool) -> tuple[str | None, str, str | None]:
        """Where a suggestion would start, decided now and kept: (the folder, the kind
        of start, the repository a worktree start cuts from). The folder is checked as
        `conversation.create` checks one (C-26.10) for the start it would make
        (`_start_permission`); a worktree when one is asked for and the folder is a
        git checkout, else in place. No folder is a new scratch folder, made when it
        starts. A path the C-25.5 scrubber would change is refused: a card shows it."""
        if workspace is None or workspace == "":
            return None, suggestions.IN_PLACE, None
        if not isinstance(workspace, str) or not os.path.isdir(folders.canonical(workspace)):
            raise ConversationError("bad-workspace", "workspace must be an existing directory",
                                    fix="name a folder, or leave it out for a new scratch folder")
        folder = folders.canonical(workspace)
        if suggestions.holds_secret(folder):
            raise suggestions.SuggestionError("bad-workspace", "the folder's path holds a value shaped like a secret",
                                              details={"workspace_status": "secret-shaped"})
        repository = self._git_toplevel(folder) if worktree else None
        kind = suggestions.WORKTREE if repository is not None else suggestions.IN_PLACE
        settings = validate_settings(provider, {"model": "suggestion", "permission": self._start_permission(provider)})
        return self._validate_workspace(provider, folder, settings, kind=kind, allow_main=False), kind, repository

    @_suggestion_errors
    def op_suggestion_create(self, args, peer) -> dict:
        """An agent proposes a conversation (C-25.7). Any caller may: what it makes is a
        card for a person; nothing starts until a person's `suggestion.start`."""
        try:
            request_id = canonical_uuid(args.get("request_id"))
        except ConversationError:
            raise ConversationError("bad-request-id", "request_id must be a canonical lowercase UUID") from None
        origin, message, session, job = self._suggestion_caller(args)
        if session is not None and suggestions.holds_secret(session):
            raise ConversationError("bad-session-id", "session_id holds a value shaped like a secret, which a "
                                    "suggestion never shows (C-25.5)")
        if job is not None and (suggestions.holds_secret(job) or holds_credential(job)):
            raise ConversationError("bad-calling-job", "calling_job holds a value shaped like a secret, which a "
                                    "suggestion never keeps (C-25.5)")
        provider = args.get("provider") or (origin["provider"] if origin else "claude")
        if provider not in PROVIDERS:
            raise ConversationError("bad-provider", "provider is claude or codex")
        words, scrubbed = suggestions.normalize(args.get("title"), args.get("tldr"), args.get("brief"))
        hint = args.get("model")
        # C-25.7: compare an accepted request before looking up today's route.
        existing = self.store.one("SELECT 1 FROM suggestions WHERE request_id=?", (request_id,))
        model = None if existing else self._suggestion_model(provider, hint)
        worktree = args.get("worktree", False)
        if not isinstance(worktree, bool):
            raise ConversationError("bad-worktree", "worktree must be true or false")
        workspace, kind, repository = self._suggestion_workspace(provider, args.get("workspace"), worktree)
        row, created = self.suggestions.add(
            request_id=request_id, words=words, origin=origin["conversation_id"] if origin else None,
            origin_message=message, creator_session=session, creator_job=job, workspace=workspace,
            worktree=worktree, provider=provider, model=hint or None, routed_model=model,
            workspace_kind=kind, repository=repository,
            per_origin=suggestions.PER_ORIGIN_OPEN, open_max=suggestions.OPEN_MAX)
        return {"suggestion": suggestions.view(row, full_brief=True), "created": created, "scrubbed": scrubbed}

    @_suggestion_errors
    def op_suggestion_list(self, args, peer) -> dict:
        """Open suggestions newest first, then the most recently closed (C-25.7); with
        `suggestion_ids`, those, each with its whole brief. `watch_seq` is the watch
        feed's sequence the rows were read at (C-29.14): a client that has a
        suggestion from a later feed row keeps that, and drops nothing it has."""
        ids = args.get("suggestion_ids")
        cid = args.get("conversation_id") or None
        if ids is not None:
            if not isinstance(ids, list) or len(ids) > 50 or not all(isinstance(i, str) for i in ids):
                raise ConversationError("bad-args", "suggestion_ids is a list of at most 50 ids")
            rows, seq = self.suggestions.named(ids)
            views = [suggestions.view(row, full_brief=True) for row in rows]
            _, total, _ = self.suggestions.listing(conversation_id=cid, limit=0, closed_limit=0)
        else:
            limit = max(0, min(int(args.get("limit") if args.get("limit") is not None else suggestions.OPEN_MAX),
                               suggestions.OPEN_MAX))
            closed = args.get("closed_limit")
            closed = max(0, min(int(closed if closed is not None else suggestions.CLOSED_LISTED), 200))
            rows, total, seq = self.suggestions.listing(conversation_id=cid, limit=limit, closed_limit=closed)
            views = [suggestions.view(row) for row in rows]
        return {"suggestions": views, "open": total, "limits": suggestions.LIMITS, "watch_seq": seq}

    @_suggestion_errors
    def op_suggestion_start(self, args, peer) -> dict:
        """A person starts a suggestion (C-25.6, C-25.7): a conversation made as
        `conversation.create` makes one, where the suggestion said it would start
        (`workspace_kind`), with the brief as its first message. Idempotent: the same
        suggestion has one conversation and one message."""
        verdict = self._person(peer, "starting a suggested conversation")
        sid = self._suggestion_id(args)
        with self._suggestion_lock(sid):
            row = self.suggestions.get(sid)
            if row["state"] == suggestions.OPEN:
                conversation = self._start_fields(row, args)
                row, _ = self.suggestions.claim(sid, by=verdict.reason, conversation=conversation)
            elif row["state"] not in (suggestions.STARTING, suggestions.STARTED):
                raise suggestions.SuggestionError("not-open", "the suggestion cannot start", code=7,
                                                  details={"state": row["state"]})
            return self._finish_start(row)

    def _start_fields(self, row: dict, args: dict) -> dict:
        """The conversation a start makes, checked as `conversation.create` checks one,
        where the suggestion's card says: its kept `workspace_kind`, never re-decided.
        A worktree start whose folder is no longer a git checkout is refused, not run
        in place."""
        provider = row["provider"]
        settings = validate_settings(provider, {
            "model": row["model"] or self._default_model(provider), "effort": None, "fast": False,
            "permission": args.get("permission") or self._start_permission(provider), "auto_continue": True})
        settings["model"] = self._new_model(provider, settings["model"])
        if settings["permission"] in ("accept-edits", "bypass") and args.get("confirm_widen") is not True:
            raise ConversationError("confirm-widen", "a policy above Ask needs confirm_widen: true")
        self._check_codex_policy(provider, settings)
        if row["workspace"] is None:
            # No folder: a private scratch folder, the same one on every retry, in a
            # namespace no `conversation.create` names its scratch folders in.
            with self.store.writing():
                workspace = str(self.store.subdirectory(Path("conversations/workspaces")
                                                        / suggestions.scratch_name(row["suggestion_id"])))
            kind = suggestions.IN_PLACE
        else:
            workspace = row["workspace"]
            if not os.path.isdir(workspace):
                raise suggestions.SuggestionError("bad-workspace", "the suggestion's folder is gone",
                                                  details={"workspace_status": "gone"})
            kind = row["workspace_kind"]
            if kind is None:                    # a row an earlier build made decided nothing
                kind = (suggestions.WORKTREE if row["worktree"] and self._git_toplevel(workspace) is not None
                        else suggestions.IN_PLACE)
            elif kind == suggestions.WORKTREE and self._git_toplevel(workspace) is None:
                raise suggestions.SuggestionError("not-a-repository", "the suggestion's folder is no longer a "
                                                  "git checkout, and it was to start in a worktree of its own", code=7,
                                                  details={"workspace_status": "no-longer-repository"})
        workspace = self._validate_workspace(provider, workspace, settings, kind=kind, allow_main=False)
        return {"provider": provider, "workspace": workspace, "workspace_kind": kind, "settings": settings,
                "origin": "new", "title": row["title"]}

    def _finish_start(self, row: dict) -> dict:
        """A claimed start, finished: the worktree a worktree conversation needs, then
        the brief as its first message, under the id the claim chose, accepted with
        `message.submit`'s rules (C-24.2, C-24.3) in the transaction that records
        `started`. Until then the conversation takes no other message
        (`suggestions.admit_message`). Each step is idempotent, so a retry, or the
        daemon after a restart, finishes the same start. What a failure says is
        recorded (and logged, `_resume_start`; returned, `op_suggestion_start`) only
        from the fixed vocabulary in `suggestions.scrub_error`."""
        sid = row["suggestion_id"]
        if row["state"] == suggestions.STARTED:
            return self._start_result(row, created=False)
        conversation = self.store.conversation(row["started_conversation_id"])
        mid = row["start_message_id"] or self.suggestions.message_id(sid)
        try:
            if conversation["workspace_kind"] == "worktree" and not conversation.get("worktree"):
                conversation = self._cut_worktree(conversation)
            _, created = self.store.submit_message(
                conversation_id=conversation["conversation_id"], message_id=mid, after_message_id=None,
                text=row["brief"], attachments=[], settings=row["start_settings"] or conversation["settings"],
                on_accept=lambda tx: self.suggestions.finish_in(tx, sid, mid), starts_suggestion=sid)
        except Exception as exc:
            if not self._closed:
                with contextlib.suppress(Exception):
                    self.suggestions.note_error(sid, exc)
            raise
        if not created:
            self.suggestions.finish(sid, mid)       # accepted by a start cut short after it
        self.daemon._notify()
        return self._start_result(self.suggestions.get(sid), created=created)

    def _start_result(self, row: dict, *, created: bool) -> dict:
        conversation = self.store.conversation(row["started_conversation_id"])
        message = self.store.find_message(row["started_message_id"]) if row["started_message_id"] else None
        return {"suggestion": suggestions.view(row, full_brief=True), "conversation": self._view(conversation),
                "message": self._receipt(message, text=True) if message else None, "created": created}

    @_suggestion_errors
    def op_suggestion_dismiss(self, args, peer) -> dict:
        """A person dismisses a suggestion (C-25.6, C-25.7), only while it is open."""
        verdict = self._person(peer, "dismissing a suggestion")
        row, changed = self.suggestions.close(self._suggestion_id(args), suggestions.DISMISSED, by=verdict.reason)
        return {"suggestion": suggestions.view(row, full_brief=True), "changed": changed}

    @_suggestion_errors
    def op_suggestion_withdraw(self, args, peer) -> dict:
        """Whoever suggested it withdraws it while it is open (C-25.7): a turn of the
        conversation it came from, or the session that made it."""
        sid = self._suggestion_id(args)
        origin, _, session, _ = self._suggestion_caller(args)
        row = self.suggestions.get(sid)
        mine = (row["origin_conversation_id"] is not None and origin is not None
                and origin["conversation_id"] == row["origin_conversation_id"]) or (
                row["creator_session"] is not None and session == row["creator_session"])
        if not mine:
            raise ConversationError("not-creator", "only the conversation or session that suggested it may withdraw it",
                                    code=7, fix="dismiss it in the Subfleet app")
        row, changed = self.suggestions.close(sid, suggestions.WITHDRAWN, by="creator")
        return {"suggestion": suggestions.view(row, full_brief=True), "changed": changed}

    def _resume_suggestions(self) -> None:
        """C-25.7: finish starts a person claimed that did not finish (the daemon stopped
        mid-start, git failed), each on the file pool, never on the control loop."""
        if self._closed:
            return
        rows = self.suggestions.resumable(older_than=_iso_ago(SUGGESTION_RESUME_AFTER_S))
        live = {row["suggestion_id"] for row in rows}
        now = self.clock()
        with self._lock:
            self._resuming = {sid: value for sid, value in self._resuming.items() if sid in live}
        for row in rows:
            sid = row["suggestion_id"]
            with self._lock:
                tries, after = self._resuming.get(sid, (0, 0.0))
                if after is None or now < after:
                    continue                    # running now (None), or backing off
                self._resuming[sid] = (tries + 1, None)
            try:
                self.files.submit(self._resume_start, sid, tries + 1, now)
            except RuntimeError:                # close() shut the pool meanwhile
                return

    def _resume_start(self, sid: str, tries: int, began: float) -> None:
        # D-ENV1: a file-pool thread inherits no helper scope, so the worktree's git
        # must establish the daemon's policy here, as `_run_worker` does for the rest,
        # and its withheld names (D-ENV2, review r2 of #248, P3-2).
        with helper_policy(getattr(self.daemon, "policy", {}),
                           withheld=getattr(self.daemon, "_helper_withheld", None)):
            self._resume_start_scoped(sid, tries, began)

    def _resume_start_scoped(self, sid: str, tries: int, began: float) -> None:
        try:
            with self._suggestion_lock(sid):
                row = self.suggestions.get(sid)
                if row["state"] == suggestions.STARTING:
                    self._finish_start(row)
                    self.log.info("finished the start of suggestion %s a person claimed earlier", sid)
        except Exception as exc:
            if not self._closed:
                attempt = f" (try {tries})" if type(tries) is int and 0 < tries < 65536 else ""
                self.log.warning("%s", suggestions.scrubbed_line(
                    "finishing the start of a suggestion failed" + attempt + ": " + suggestions.scrub_error(exc)))
        finally:
            with self._lock:
                # The n-th try failing waits 2, 4, 8, ... s, at most DEFER_MAX_S (C-25.7).
                self._resuming[sid] = (tries, began + min(DEFER_MAX_S, DEFER_BASE_S * 2 ** (tries - 1)))

    def op_message_status(self, args, peer) -> dict:
        """Each message's receipt; `unknown` only for an id the store has no message
        by. A store that refuses (closed while the op ran) fails the op: an
        `unknown` there told the app the daemon never had a message it holds."""
        out = []
        for mid in list(args.get("message_ids") or [])[:200]:
            try:
                message = self.store.find_message(canonical_uuid(mid))
            except ConversationError as exc:
                if exc.reason != "bad-message-id":
                    raise
                message = None
            out.append({"message_id": mid, "state": "unknown"} if message is None
                       else self._receipt(message, text=True))
        return {"messages": out}

    def op_message_cancel(self, args, peer) -> dict:
        """IR-2, IR-7: withdraw only before the provider could have seen it."""
        with self._stop_lock(canonical_uuid(args["message_id"])):
            return self._cancel(args, peer)

    def op_message_steer(self, args, peer) -> dict:
        """Claim a queued message durably, then let the runner deliver it (C-24.9).

        `into`, when given, is the host the person steered into (the turn the app
        showed running): a steer that arrives after that turn ended (a retry, a
        resend after the app restarted) is refused rather than joining another."""
        self._person(peer, "steering a running turn")
        mid = canonical_uuid(args["message_id"])
        if args["message_id"] != mid:
            raise ConversationError("bad-message-id", "message_id must be a canonical lowercase UUID")
        into = args.get("into")
        if into is not None and (not isinstance(into, str) or canonical_uuid(into) != into):
            raise ConversationError("bad-message-id", "into must be a canonical lowercase UUID")
        with self._stop_lock(mid), self._handover(mid), self._lock:
            message = self.store.message(mid)
            if message["state"] in (STEERING, STEERED):
                return self._receipt(message)
            if message["state"] != QUEUED or message["origin"] != "person":
                raise ConversationError("not-queued", "only a person's queued message can steer", code=7)
            try:
                steerable = steerable_text(self.store.message_text(message))
            except OSError:
                steerable = False       # a text that cannot be read cannot be delivered either
            if not steerable:
                # C-24.9, DESIGN.md section 9: a `/` command or `!` shell input waits
                # for the turn to end, as in Claude Code; the app never offers it.
                raise ConversationError("not-steerable", "a slash command or shell input waits for the turn to end",
                                        code=7)
            host = self.store.one("SELECT message_id FROM messages WHERE conversation_id=? "
                                  "AND state IN ('running','approval-needed') ORDER BY seq DESC LIMIT 1",
                                  (message["conversation_id"],))
            if into is not None and (host is None or host["message_id"] != into):
                raise ConversationError("no-live-turn", "the turn it was steered into has ended", code=7)
            if host is None:
                raise ConversationError("no-live-turn", "the conversation has no live turn", code=7)
            runner = self._runner_for_message(host["message_id"])
            if runner is None:
                # The turn is live, but no runner has it yet (the daemon is taking it back
                # after a restart) or any more (it is settling): it cannot take a steer at
                # this moment, which a client may ask again about (C-29.7), rather than
                # hear that the turn it steered into has ended.
                raise ConversationError("not-steerable", "the running turn has no runner to take a steer now",
                                        code=7)
            if not runner.steerable:
                raise ConversationError("not-steerable", "the provider cannot take a steer now", code=7)
            self.store.claim_steer(mid, host["message_id"])
            runner.steer(mid)
            return self._receipt(self.store.message(mid))

    @staticmethod
    def _client_cancel(args, peer, reason: str) -> dict:
        return {"by": "client", "session_id": args.get("session_id"),
                "pid": peer.pid if peer else None, "reason": reason}

    def _cancel(self, args, peer) -> dict:
        client = self._client_cancel(args, peer, "message-cancelled")
        message_id = canonical_uuid(args["message_id"])
        message = self.store.find_message(message_id)
        if message is None:                     # never received (a store that refuses fails the op)
            return self._tombstone(message_id, args.get("conversation_id"))
        if message["state"] == STEERING:
            with self._handover(message_id):
                runner = self._runner_for_message(message["steered_into"])
                # An absent runner may be about to replay a durable relay intent.
                if runner is None or runner.steer_written(message_id):
                    raise ConversationError("too-late", "the provider may already have this steer",
                                            fix="stop its host with turn.interrupt")
                if self.store.withdraw(message_id, expect=(STEERING,), stop_at=utcnow(), requester=client):
                    return self._receipt(self.store.message(message_id))
                message = self.store.message(message_id)
        if message["state"] in (QUEUED, WAITING) and not message["job_id"] and not self._turn_job(message):
            # No job carries it (queued, or waiting to be submitted again): the
            # conversation store decides, in one transaction that also records the
            # person's stop. A job the dispatcher submits meanwhile finds the
            # message cancelled and is cancelled in turn (_dispatch_one); a runner
            # admission launched for it first reads that stop and never writes the
            # message (IR-2). A withdrawal that loses to the job's binding (the
            # daemon adopting it) records nothing: the refused cancel leaves no stop
            # that a runner starting meanwhile could act on (review of 3c1a34e,
            # finding 3).
            if self._withdraw(message_id, expect=(QUEUED, WAITING), unbound=True, requester=client):
                self._cancel_late_job(message_id, client=client)
                return self._receipt(self.store.message(message_id))
            message = self.store.message(message_id)
        if message["state"] in (QUEUED, WAITING):
            job = self._turn_job(message)
            if job and self._cancel_job_without_attempt(job["job_id"], client=client):
                self._withdraw(message_id, expect=(QUEUED, WAITING, STARTING), requester=client)
                return self._receipt(self.store.message(message_id))
            if job is None and self.store.message(message_id)["state"] == WAITING:
                # Claimed by the dispatcher, whose job for it is being created (C-24.7).
                raise ConversationError("dispatching", "the message is being handed to its turn job",
                                        fix="send the cancel again in a moment")
        # Refused, with no stop recorded: a stop would outlive the refusal (a runner
        # or a later restart would read it and stop a turn the person was told runs on).
        raise ConversationError("too-late", "the provider may already have this message", fix="use turn.interrupt")

    def _stop_lock(self, message_id: str) -> threading.Lock:
        """The lock a person's cancel or stop of `message_id` is taken under (C-24.7),
        before its handover lock (`_handover`)."""
        return self._stops[hash(message_id) % len(self._stops)]

    def _handover(self, message_id: str) -> threading.Lock:
        """The lock a stop of `message_id` is recorded under, and its runner hands
        the message frame over under (`TurnRunner._handover_verdict`, C-24.7)."""
        return self._handovers[hash(message_id) % len(self._handovers)]

    def _withdraw(self, message_id: str, *, expect: tuple[str, ...], unbound: bool = False,
                  requester: dict | None = None) -> bool:
        """Withdraw a message with the person's stop, in one conversation-store
        transaction (`ConversationStore.withdraw`), under its handover lock."""
        with self._handover(message_id):
            return self.store.withdraw(message_id, expect=expect, stop_at=utcnow(), unbound=unbound,
                                       requester=requester)

    def _cancel_late_job(self, message_id: str, *, client: dict | None = None) -> None:
        """Cancel a turn job the dispatcher made for a message just withdrawn, while it has no attempt."""
        job = self._turn_job(self.store.message(message_id))
        if job:
            self._cancel_job_without_attempt(job["job_id"], client=client)

    def _tombstone(self, message_id: str, conversation_id: str | None) -> dict:
        if not conversation_id:
            raise ConversationError("unknown-message", "cancel of an unknown message needs its conversation_id")
        conversation = self.store.conversation(conversation_id)
        last = self.store.one("SELECT message_id FROM messages WHERE conversation_id=? AND origin='person' "
                              "ORDER BY seq DESC LIMIT 1", (conversation_id,))
        # Born cancelled, in one transaction: the dispatcher never sees it queued.
        message, _ = self.store.submit_message(conversation_id=conversation_id, message_id=message_id,
                                               after_message_id=last["message_id"] if last else None,
                                               text="(withdrawn before it was received)", attachments=[],
                                               settings=conversation["settings"], origin="tombstone",
                                               state=CANCELLED, state_reason="withdrawn-before-receipt")
        return self._receipt(message)

    def _cancel_job_without_attempt(self, job_id: str, *, by: dict | None = None,
                                    client: dict | None = None) -> bool:
        """The job store decides: cancelled only while no attempt row exists (IR-2).

        `by` is written on the cancel's own audit event, in the same transaction,
        so a handoff that never committed can find the jobs it cancelled and put
        their messages back (C-30.3, D-18)."""
        daemon = self.daemon
        marker = dict(by or {})
        reason = marker.pop("by", "message-cancelled")
        data = client if client is not None else {**marker, "by": "daemon", "reason": reason,
                                                  "running_s": daemon._running_s(job_id)}
        return daemon._request_cancel(job_id, data, without_attempt=True)

    def op_turn_interrupt(self, args, peer) -> dict:
        mid = canonical_uuid(args["message_id"])
        message = self.store.message(mid)
        if message["state"] == STEERING:
            args = {**args, "message_id": message["steered_into"]}
        with self._stop_lock(canonical_uuid(args["message_id"])):
            result = self._interrupt(args, peer)
        return self._receipt(self.store.message(mid)) if mid != args["message_id"] else result

    def _interrupt(self, args, peer) -> dict:
        message_id = canonical_uuid(args["message_id"])
        message = self.store.message(message_id)
        if message["state"] not in (STARTING, RUNNING, APPROVAL_NEEDED, WAITING):
            raise ConversationError("not-running", f"the message is {message['state']}")
        with self._handover(message_id):
            # The title's gate first (titles.py): no title write begins after the stop
            # is recorded, and ending it never waits on one. A runner found only after
            # this look hands the message over after the stop (the handover lock orders
            # them), or replays one an earlier runner wrote: neither asks for a title.
            runner = self._runner_for_message(message_id)
            if runner is not None:
                runner.end_title("stopped")
            # Recorded before the runner is looked up (a runner started meanwhile
            # reads it), and under the handover lock: a runner about to write the
            # message sees it first, or has already handed the message over (C-24.7).
            self.store.request_stop(message_id, stop_at=utcnow(), requester=self._client_cancel(
                args, peer, "message-cancelled" if message["state"] == WAITING else "stopped"))
        runner = self._runner_for_message(message_id)
        if runner is not None:
            # Save the socket requester before escalation can synchronously reach
            # containment, or a replacement runner can recover the durable stop.
            self.daemon._request_cancel(runner.attempt_id.rsplit("/", 1)[0],
                                        self._client_cancel(args, peer, "stopped"),
                                        attempt_id=runner.attempt_id)
            runner.interrupt("stopped")
        elif message["state"] == WAITING:
            job = self._turn_job(message)
            if job and self._cancel_job_without_attempt(
                    job["job_id"], client=self._client_cancel(args, peer, "message-cancelled")):
                self.store.set_state(message_id, CANCELLED, reason="withdrawn", expect=(WAITING,))
            elif job:
                # A reservation can precede runner adoption. Its recovered
                # containment must keep the socket requester as the first cause.
                self.daemon._request_cancel(job["job_id"], self._client_cancel(args, peer, "stopped"))
            elif job is None:
                # Waiting to be submitted again (a re-admission or a deferral): no
                # provider has it. The dispatcher also withdraws a stopped message.
                self.store.set_state(message_id, CANCELLED, reason="withdrawn", expect=(WAITING,), unbound=True)
        else:
            job = self._turn_job(message)
            if job:
                self.daemon._request_cancel(job["job_id"], self._client_cancel(args, peer, "stopped"))
        return self._receipt(self.store.message(message_id))

    def op_message_resolve(self, args, peer) -> dict:
        verdict = self._person(peer, "resolving an ambiguous delivery")
        with self._lock:
            return self._resolve_message(args, verdict)

    def _resolve_message(self, args, verdict) -> dict:
        message_id = canonical_uuid(args["message_id"])
        if args.get("confirm") is not True or args.get("resolution") not in ("delivered", "not-delivered"):
            raise ConversationError("confirm", "resolve needs resolution delivered|not-delivered and confirm: true")
        message = self.store.message(message_id)
        if message["state"] != DELIVERY_UNKNOWN:
            raise ConversationError("not-ambiguous", f"the message is {message['state']}")
        conversation = self.store.conversation(message["conversation_id"])
        needs_unblock = bool((message.get("resolution") or {}).get("requires_unblock")) or (
            args["resolution"] == "delivered" and conversation["provider"] == "claude")
        if needs_unblock:
            # Preserve the Claude host's unfinished work across any order of
            # resolving several unknown deliveries. Write this before resolving
            # the current row, so a crash cannot lose the remaining block.
            for row in self.store.query("SELECT message_id FROM messages WHERE conversation_id=? "
                                        "AND state='delivery-unknown'", (message["conversation_id"],)):
                sibling = self.store.message(row["message_id"])
                self.store.update_message(row["message_id"],
                                          resolution={**(sibling.get("resolution") or {}), "requires_unblock": True})
        record = {"resolution": args["resolution"], "by": {"pid": verdict.pid, "as": verdict.reason},
                  "at": utcnow()}
        person_stopped = bool(message.get("stop_requested_at"))
        state = INTERRUPTED if person_stopped else FAILED
        reason = "stopped" if person_stopped else f"resolved-{args['resolution']}"
        if not self.store.set_state(message_id, state, reason=reason,
                                    expect=(DELIVERY_UNKNOWN,), resolution=record):
            raise ConversationError("not-ambiguous", "the message was resolved meanwhile")
        conversation = self.store.conversation(message["conversation_id"])
        if (conversation["blocked_by"] == "delivery-unknown" and not self.store.one(
                "SELECT 1 FROM messages WHERE conversation_id=? AND state='delivery-unknown'",
                (message["conversation_id"],))):
            fields: dict[str, Any] = {"blocked_by": None}
            if needs_unblock:
                # C-24.8: the person says Claude has the message and its turn ended
                # with no `result`, so the next resume could continue it: the person
                # chooses next (`conversation.unblock`), unless a recorded personal
                # stop already made that choice (C-24.7). The session it named exists.
                if not person_stopped:
                    fields["blocked_by"] = "unfinished-turn"
                owner = self.store.find_message(message["steered_into"]) if message.get("steered_into") else message
                owner = owner or message
                attempt = self.daemon.store.one("SELECT job_id, seq FROM attempts WHERE job_id=? ORDER BY seq DESC "
                                                "LIMIT 1", (owner.get("job_id"),)) if owner.get("job_id") else None
                turn = (read_turn(self.root / "jobs" / attempt["job_id"] / f"a{attempt['seq']}") if attempt else None) or {}
                if turn.get("native_session_id") and not conversation["native_session_id"]:
                    fields["native_session_id"] = turn["native_session_id"]
            self.store.update_conversation(conversation["conversation_id"], **fields)
        return self._receipt(self.store.message(message_id))

    def _receipt(self, message: dict, *, created: bool | None = None, text: bool = False) -> dict:
        out = {k: message.get(k) for k in ("message_id", "conversation_id", "seq", "origin", "continues", "state",
                                           "state_reason", "settings", "served", "turn_ref", "job_id", "created_at", "updated_at")}
        out["steered_into"] = steered_into(message.get("state_reason"))
        out["stop_requested"] = bool(message.get("stop_requested_at"))
        if created is not None:
            out["created"] = created
        if text:
            # C-25.2: a client that did not send the message (another window, a
            # restarted app, the CLI) still shows what the person wrote.
            try:
                body = self.store.message_text(message)
            except OSError:
                body = None
            if body is not None:
                out["text"] = body[:RECEIPT_TEXT_CHARS]
                out["text_truncated"] = len(body) > RECEIPT_TEXT_CHARS
        return out

    # --- ops: approvals --------------------------------------------------------

    def _approval_view(self, approval: dict) -> dict:
        # `request_id` is the provider's, as its `approval.requested` event carries it,
        # so a client joins the two exactly (C-27.5; docs/desktop/app-needs.md 5).
        # `provider_request_id` is the same id under the store's own name, which the
        # app's inline approval card has read since it shipped (C-27.2).
        view = {k: approval[k] for k in ("approval_id", "message_id", "conversation_id", "provider_request_id",
                                         "kind", "display",
                                         "options", "created_at", "state")}
        view["request_id"] = approval["provider_request_id"]
        return view

    def op_approval_list(self, args, peer) -> dict:
        return {"approvals": [self._approval_view(a) for a in self.store.approvals(
            conversation_id=args.get("conversation_id"))]}

    def op_approval_get(self, args, peer) -> dict:
        self._person(peer, "reading an approval")
        from .redact import mask_approval
        approval = self.store.approval(args["approval_id"])
        request = json.loads(read_state(approval["request_path"], limit=RELAY_FRAME_MAX,
                                        digest=approval["request_sha256"], private=True))
        masked, spans = mask_approval(request) if not args.get("reveal") else (request, [])
        return {"approval": self._approval_view(approval), "request": masked, "masked": spans,
                "request_sha256": approval["request_sha256"], "nonce": approval["nonce"]}

    def op_approval_respond(self, args, peer) -> dict:
        verdict = self._person(peer, "answering an approval")
        approval = self.store.approval(args["approval_id"])
        if approval["state"] != "pending":
            if approval["decision"] and approval["decision"].get("decision") == args.get("decision"):
                return {"approval": self._approval_view(approval), "duplicate": True}
            raise ConversationError("not-pending", f"the approval is {approval['state']}")
        if args.get("nonce") != approval["nonce"] or args.get("request_sha256") != approval["request_sha256"]:
            raise ConversationError("stale-approval", "the approval shown is not the one pending")
        decision = args.get("decision")
        if decision not in approval["options"]:
            raise ConversationError("bad-decision", "decision is not offered here")
        answers = args.get("answers")
        if decision == "answer" and not (isinstance(answers, dict) and answers):
            # Refused here, not by the driver after the answer is recorded (and its
            # `approval.resolved` written, C-27.3): the card would read answered while
            # the provider still waited on it (C-27.2).
            raise ConversationError("bad-answer", "an answer needs the chosen answers")
        runner = self.runners.get(approval["attempt_id"])
        if runner is None or runner.driver.outcome is not None:
            raise ConversationError("turn-ended", "the turn that asked has ended")
        record = {"decision": decision, "message": args.get("message"), "answers": args.get("answers"),
                  "by": {"pid": verdict.pid, "as": verdict.reason}, "at": utcnow()}
        if not self.store.answer_approval(approval["approval_id"], record):
            raise ConversationError("not-pending", "the approval was answered or withdrawn meanwhile")
        runner.respond(approval["provider_request_id"], decision, args.get("message"), args.get("answers"))
        return {"approval": self._approval_view(self.store.approval(approval["approval_id"]))}

    # --- ops: changes (C-26.14, design D-25) ------------------------------------

    def op_turn_diff(self, args, peer) -> dict:
        """What one turn changed: its start snapshot to its end snapshot, or to the
        working tree now while the turn has no end yet (`to.live`)."""
        message = self.store.message(canonical_uuid(args.get("message_id")))
        path = turn_diff.pathspec(args.get("path"))
        head = {"message_id": message["message_id"], "conversation_id": message["conversation_id"]}
        row = self.store.turn_trees(message["message_id"])
        if row is None:
            return {**head, **_unavailable("no-turn", "the message has not started a turn")}
        # C-26.14, I4: the other conversations whose turns wrote in this folder while
        # this one ran; its diff may hold their edits, and says so.
        head["shared"] = self._shared_view(self.store.trees_by_attempt(row["shared"]))
        if not row["writable"]:
            return {**head, **_unavailable("read-only-turn", "a read-only turn does not write")}
        if not row["start_tree"]:
            return {**head, **_unavailable("no-snapshot", "the workspace was not a git checkout with a commit "
                                                          "when the turn started")}
        if row["error"]:
            return {**head, **_unavailable("snapshot-failed", row["error"])}
        if row["ended_at"] and not row["end_tree"]:
            return {**head, **_unavailable("snapshot-failed", "the turn ended without an end snapshot")}
        start = {"tree": row["start_tree"], "head": row["head_before"], "message_id": message["message_id"],
                 "at": row["started_at"]}
        if row["end_tree"]:
            end = {"tree": row["end_tree"], "head": row["head_after"], "live": False, "at": row["ended_at"]}
            return {**head, **self._compare(row["workspace"], start, end, path)}
        return {**head, **self._compare(row["workspace"], start, None, path)}

    def op_conversation_diff(self, args, peer) -> dict:
        """What the conversation changed: its first writable turn's start snapshot
        to the working tree now."""
        conversation = self.store.conversation(args.get("conversation_id"))
        path = turn_diff.pathspec(args.get("path"))
        head = {"conversation_id": conversation["conversation_id"]}
        row = self.store.first_trees(conversation["conversation_id"])
        if row is None:
            return {**head, **_unavailable("no-snapshot", "no writable turn of this conversation has started "
                                                          "in a git checkout with a commit")}
        start = {"tree": row["start_tree"], "head": row["head_before"], "message_id": row["message_id"],
                 "at": row["started_at"]}
        # C-26.14: other conversations' turns in the same folder since this one began.
        head["shared"] = self._shared_view(self.store.overlapping(
            row["target"] or row["workspace"], row["window_start"] or row["started_at"],
            besides_conversation=conversation["conversation_id"]))
        return {**head, **self._compare(conversation["workspace"], start, None, path)}

    def _compare(self, workspace: str, start: dict, end: dict | None, path: str | None) -> dict:
        """Diff two snapshots; with no `end`, snapshot the working tree now (C-6.8's
        temporary index: no ref, the real index and the files untouched). A live `to`
        lists the nested repositories with no commit that snapshot left out, which
        the diff therefore does not show (`skipped`, C-13.1, C-26.14)."""
        cap = self._git_timeout_s()
        try:
            if end is None:
                skipped: list[str] = []
                now = turn_diff.snapshot(workspace, timeout_s=cap, left_out=skipped)
                if now is None:
                    turn_diff.checkout(workspace, timeout_s=cap)     # raises `workspace-gone`
                    return _unavailable("no-snapshot", "the workspace's checkout has no commit to snapshot")
                end = {"tree": now[1], "head": now[0], "live": True, "at": utcnow(), "skipped": skipped}
            result = turn_diff.build(workspace, start["tree"], end["tree"], path=path, timeout_s=cap)
        except turn_diff.Unavailable as exc:
            return _unavailable(exc.reason, str(exc))
        except SalvageError as exc:
            raise ConversationError("diff-failed", "the workspace diff could not be read", code=1,
                                    fix="try again" if exc.transient else "check the workspace's repository")
        return {"available": True, "path": path, "from": start, "to": end, **result}

    def record_trees(self, turn: dict, attempt: dict, receipt: dict) -> None:
        """The daemon's finalization seam: a turn attempt's end (C-26.10, C-26.14)."""
        evidence = _evidence(attempt)
        self.store.record_trees(
            attempt_id=attempt["attempt_id"], message_id=turn["message_id"], conversation_id=turn["conversation_id"],
            workspace=receipt.get("workspace") or turn["cwd"], writable=bool(receipt.get("writable")),
            started_at=attempt.get("reserved_at") or utcnow(), head_before=receipt.get("head_before"),
            start_tree=receipt.get("start_tree"), head_after=receipt.get("head_after"),
            end_tree=receipt.get("end_tree"), error=receipt.get("error"), ended=True,
            target=evidence.get("folder"), window_start=evidence.get("baseline_at"))

    def _record_start(self, turn: dict, attempt: dict) -> None:
        """A turn attempt's start, as admission recorded it (C-6.8's snapshot is the
        attempt's `baseline_tree` for a writable job; a read-only one keeps HEAD's tree,
        which is not a snapshot of the working tree and is not recorded here)."""
        writable = attempt.get("job_sandbox") == "workspace-write"
        evidence = _evidence(attempt)
        self.store.record_trees(
            attempt_id=attempt["attempt_id"], message_id=turn["message_id"], conversation_id=turn["conversation_id"],
            workspace=turn["cwd"], writable=writable, started_at=attempt.get("reserved_at") or utcnow(),
            head_before=evidence.get("baseline_commit"),
            start_tree=attempt.get("baseline_tree") if writable else None,
            target=evidence.get("folder"), window_start=evidence.get("baseline_at"))

    def _close_ended_windows(self) -> None:
        """C-26.14, I4: a turn whose attempt has ended has an end (review P3-5 of 5e9f2fbd).

        Finalization and a quarantine's release record a turn's end. An attempt can
        end by another path (one never launched, `daemon._unlaunched`, after its
        runner recorded the start), and a row from an earlier build may have lost
        its end. Its window stayed open for good, so every later writable turn of
        another conversation in its folder read as sharing it with a turn "still
        running". Each tick closes such a window at the attempt's `finished_at`
        and drops the marks it no longer meets (`store.end_unrecorded`); the first
        tick after the daemon starts does it for the rows it finds. A quarantined
        attempt has not ended: its writers may still be live, and its folder is
        still held, so its window stays open until its release records the end.
        One whose job retention has since removed is closed now, which keeps every
        mark its open window made, as its end is not known."""
        open_ids = self.store.open_windows()
        attempts: dict[str, dict] = {}
        for first in range(0, len(open_ids), 500):
            chunk = open_ids[first:first + 500]
            attempts.update((row["attempt_id"], row) for row in self.daemon.store.query(
                f"SELECT attempt_id, state, finished_at FROM attempts WHERE attempt_id IN ({','.join('?' * len(chunk))})",
                tuple(chunk)))
        for aid in open_ids:
            attempt = attempts.get(aid)
            if attempt is None:
                self.store.end_unrecorded(aid, ended_at=utcnow(), error="the turn's end was never recorded, and "
                                          "its job is no longer in the job store; no end snapshot")
            elif attempt["state"] in ATTEMPT_ENDED:
                self.store.end_unrecorded(aid, ended_at=attempt["finished_at"] or utcnow(),
                                          error=f"the turn's attempt ended ({attempt['state']}) with no end "
                                                "recorded; no end snapshot")

    def _shared_view(self, rows: list[dict]) -> list[dict]:
        """C-26.14: the turns another conversation ran in the folder, one entry per
        conversation, oldest first: its title now, its messages, and when it wrote
        (`to` null while one of its turns is still running)."""
        by_conversation: dict[str, dict] = {}
        for row in rows:
            entry = by_conversation.setdefault(row["conversation_id"], {
                "conversation_id": row["conversation_id"], "title": None, "message_ids": [],
                "from": None, "to": None, "running": False})
            if row["message_id"] not in entry["message_ids"]:
                entry["message_ids"].append(row["message_id"])
            began = row["window_start"] or row["started_at"]
            if entry["from"] is None or _later(entry["from"], began):
                entry["from"] = began
            if row["ended_at"] is None:
                entry["running"] = True
            elif entry["to"] is None or _later(row["ended_at"], entry["to"]):
                entry["to"] = row["ended_at"]
        for entry in by_conversation.values():
            conversation = self.store.one("SELECT title FROM conversations WHERE conversation_id=?",
                                          (entry["conversation_id"],))
            entry["title"] = conversation["title"] if conversation else None
            if entry.pop("running"):
                entry["to"] = None
        return sorted(by_conversation.values(), key=lambda entry: entry["from"] or "")

    # --- ops: handoff (C-30.3, design D-18, review IR-28) ----------------------

    def op_conversation_handoff(self, args, peer) -> dict:
        """A labelled handoff: a new conversation whose first message is a scrubbed,
        bounded brief of the source's native history, recording where it came from
        (C-30.3, D-18). It is a new native session, never the source's. The source's
        pending messages move behind the brief in their order, each withdrawn from
        the source under the guard `message.cancel` uses (IR-28); a source with a
        live turn is refused. Idempotent by `request_id`: the same request returns
        the same conversation, a different request under that id is exit 2."""
        request_id = self._check_request_id(args.get("request_id"))
        source_arg, target = args.get("from"), args.get("to")
        if not isinstance(source_arg, dict) or not isinstance(target, dict):
            raise ConversationError("bad-args", "a handoff needs `from` and `to` objects")
        provider = target.get("provider")
        if provider not in PROVIDERS:
            raise ConversationError("bad-provider", "to.provider must be claude or codex")
        settings = validate_settings(provider, target.get("settings"))
        title = target.get("title")
        if title is not None and (not isinstance(title, str) or len(title) > 200):
            raise ConversationError("bad-title", "to.title must be a string of at most 200 characters")
        allow_main = bool(target.get("allow_main"))
        digest = hashlib.sha256(json.dumps(
            {"from": source_arg, "provider": provider, "settings": settings, "workspace": target.get("workspace"),
             "title": title, "allow_main": allow_main}, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        existing = self.store.by_request(request_id)
        if existing:
            return self._handoff_result(existing, digest=digest, created=False)
        settings["model"] = self._new_model(provider, settings["model"])
        if allow_main or settings["permission"] in ("accept-edits", "bypass"):
            # IR-21: a conversation above Ask, or on main, is a person's to start.
            self._person(peer, "handing off to a conversation on main or above Ask")
            if settings["permission"] in ("accept-edits", "bypass") and args.get("confirm_widen") is not True:
                raise ConversationError("confirm-widen", "a policy above Ask needs confirm_widen: true")
        self._check_codex_policy(provider, settings)
        conversation, source_provider, session_id, home = self._handoff_origin(source_arg)
        cid = conversation["conversation_id"] if conversation else None
        if cid:
            with self._lock:
                if cid in self._handing_off:
                    raise ConversationError("handoff-running", "another handoff of this conversation is running",
                                            fix="send the same request again when it ends")
                self._handing_off.add(cid)          # the dispatcher leaves its messages alone meanwhile
        fence = None
        try:
            if conversation is not None:
                # A handoff of this source that a failure or a restart cut short
                # left its fence: put back what it withdrew before anything else.
                conversation = self._lift_stale_fence(conversation)
                # Older handoffs could die after their audited cancel but before
                # leaving a fence. A retry still owns those pending messages.
                self._lift_fence(cid, f"{HANDOFF_FENCE}{request_id}")
            marker = _handoff_marker(request_id)
            # A live turn is the reason to refuse whatever else is true of the source.
            plan = self._handoff_plan(conversation) if conversation else []
            if not session_id:
                raise ConversationError("no-history", "the source conversation has no native session yet",
                                        fix="cancel its messages and start a new conversation instead")
            source = self._handoff_history(conversation, source_provider, session_id, home)
            workspace = self._handoff_workspace(target.get("workspace"), source["cwd"])
            self._check_workspace(provider, workspace, settings)
            brief = self._handoff_brief(source, workspace)
            ids = {"brief": _handoff_id(request_id, "brief")}
            moves = [{"message_id": _handoff_id(request_id, step["message"]["message_id"]),
                      "text": self.store.message_text(step["message"]),
                      "attachments": step["message"]["attachments"], "from": step["message"]["message_id"]}
                     for step in plan if step["message"]["origin"] in HANDOFF_MOVES]
            record = {"provider": source["provider"], "native_session_id": source["native_session_id"],
                      "transcript": str(source["transcript"]),
                      "brief_sha256": hashlib.sha256(brief.text.encode("utf-8")).hexdigest(),
                      "conversation_id": cid, "lane_id": source["lane_id"], "brief_message_id": ids["brief"],
                      "moved": [{"from": m["from"], "to": m["message_id"]} for m in moves],
                      "withdrawn": [step["message"]["message_id"] for step in plan],
                      "redactions": brief.redactions, "request_digest": digest, "at": utcnow()}
            # Everything that can fail before the commit is done by now: the texts
            # are read and published and the attachments checked (D-18).
            prepared = self.store.prepare_handoff(
                request_id=request_id, provider=provider, workspace=workspace, settings=settings,
                title=title or (conversation or {}).get("title"), allow_main=allow_main, handoff_from=record,
                brief={"message_id": ids["brief"], "text": brief.text}, moves=moves)
            if prepared.get("existing"):
                created_conversation, created = prepared["existing"], False
            else:
                try:
                    jobs = [step["job_id"] for step in plan if step["job_id"]]
                    if jobs:
                        # The job store's cancel below cannot be undone by the
                        # conversation store's commit, so the source is fenced
                        # durably first: the dispatcher skips a blocked
                        # conversation, and so nothing behind the waiting message
                        # can run there before it (C-30.3, IR-28).
                        fence = f"{HANDOFF_FENCE}{request_id}"
                        if not self.store.fence(cid, fence):
                            fence = None
                            raise ConversationError("source-changed", "the source was blocked during the handoff",
                                                    fix="send the same handoff request again")
                    # IR-2's guard for a message whose turn job exists: its job is
                    # cancelled only while it has no attempt. C-24.5 allows at most
                    # one such message.
                    for job_id in jobs:
                        if not self._cancel_job_without_attempt(job_id, by=marker):
                            raise self._not_withdrawn(job_id)
                    created_conversation, created = self.store.commit_handoff(
                        prepared, withdrawals=[{"message_id": step["message"]["message_id"], "expect": step["expect"],
                                                "unbound": step.get("unbound", False), "not_reason": step.get("not_reason")}
                                               for step in plan],
                        fence=(cid, fence) if fence else None)
                except BaseException:
                    self.store.discard_handoff(prepared)
                    raise
        finally:
            if cid:
                # Even discarding prepared files or returning an existing request
                # can fail. Recovery must run before releasing the source.
                try:
                    if fence:
                        self._lift_fence_quietly(cid, fence)
                finally:
                    with self._lock:
                        self._handing_off.discard(cid)
        if created:
            self.daemon._notify()
        return self._handoff_result(created_conversation, digest=digest, created=created)

    def _handoff_result(self, conversation: dict, *, digest: str, created: bool) -> dict:
        record = conversation.get("handoff_from") or {}
        if conversation.get("origin") != "handoff" or record.get("request_digest") != digest:
            raise ConversationError("request-id-conflict", "request_id already names a different conversation",
                                    fix="use a new request_id for a new handoff")
        return {"conversation": self._view(conversation), "created": created,
                "brief": self._receipt(self.store.message(record["brief_message_id"])),
                "moved": [self._receipt(self.store.message(m["to"])) for m in record.get("moved", [])],
                "withdrawn": record.get("withdrawn", []), "handoff_from": record}

    def _not_withdrawn(self, job_id: str) -> ConversationError:
        """Why the job store's guard refused a handoff's cancel (IR-2)."""
        job = self.daemon.store.get_job(job_id) or {}
        if job.get("state") in ("succeeded", "failed", "cancelled", "lost"):
            return ConversationError("source-changed", "the source's waiting message was settled during the handoff",
                                     fix="send the same handoff request again")
        return ConversationError("live-turn", "the source's waiting message started its turn",
                                 fix="stop it with turn.interrupt, or wait for it to end")

    @staticmethod
    def _handoff_workspace(requested: Any, source_cwd: str | None) -> str:
        """D-18: the source's workspace unless the request names another, spelled one way
        (`folders.canonical`, as `conversation.create` spells it)."""
        workspace = folders.canonical(str(requested or source_cwd or ""))
        if not os.path.isdir(workspace):
            raise ConversationError("bad-workspace", "the handoff's workspace must be an existing directory",
                                    fix="pass to.workspace")
        return workspace

    def _lift_fence(self, cid: str, fence: str) -> list[str]:
        """Undo a handoff of `cid` that never committed (C-30.3, D-18): each source
        message whose turn job that handoff cancelled (its audit event carries the
        handoff's marker) is queued again in its place, and the fence is lifted,
        in one conversation-store transaction. The caller holds `_handing_off`."""
        marker = _handoff_marker(fence[len(HANDOFF_FENCE):])
        restores = []
        for message in self.store.query(
                "SELECT * FROM messages WHERE conversation_id=? AND state IN (?,?,?) ORDER BY seq",
                (cid, QUEUED, WAITING, CANCELLED)):
            if str(message["state_reason"] or "").startswith("handed-off:"):
                continue
            # A crash may precede the dispatcher's job binding. Request ids, not
            # the optional binding, identify the job that carried this turn.
            job = self._turn_job(message)
            if job and self._cancelled_by(job["job_id"], marker):
                restores.append({"message_id": message["message_id"], "job_id": job["job_id"],
                                 "turn_seq": message["turn_seq"]})
        if not restores and self.store.conversation(cid)["blocked_by"] != fence:
            return []
        restored = self.store.restore_after_handoff(cid, fence, restores)
        if restored:
            self.log.warning("handoff %s did not complete; put back %d message(s) in %s",
                             fence[len(HANDOFF_FENCE):], len(restored), cid)
            self.daemon._notify()
        return restored

    def _lift_fence_quietly(self, cid: str, fence: str) -> None:
        """On a handoff's failure path: a lift that fails is left to the tick."""
        try:
            self._lift_fence(cid, fence)
        except Exception as exc:
            self.log.error("lifting handoff fence %s of %s failed: %s", fence, cid, refusals.scrubbed_words(exc))

    def _lift_stale_fence(self, conversation: dict) -> dict:
        """A fence nobody holds is one a failed or interrupted handoff left: lift
        it. The caller holds `_handing_off` for this conversation."""
        blocked = conversation.get("blocked_by") or ""
        if not blocked.startswith(HANDOFF_FENCE):
            return conversation
        self._lift_fence(conversation["conversation_id"], blocked)
        return self.store.conversation(conversation["conversation_id"])

    def _lift_stale_fences(self) -> None:
        """Tick: after a restart, or when a failure path could not, lift the fences
        of handoffs that are not running, so their sources are never left blocked."""
        rows = self.store.query("SELECT conversation_id, blocked_by FROM conversations WHERE blocked_by LIKE ?",
                                (f"{HANDOFF_FENCE}%",))
        for row in rows:
            cid = row["conversation_id"]
            with self._lock:
                if cid in self._handing_off:
                    continue                        # its handoff is running; it lifts its own fence
                self._handing_off.add(cid)
            try:
                self._lift_fence(cid, row["blocked_by"])
            finally:
                with self._lock:
                    self._handing_off.discard(cid)

    def _handoff_origin(self, source: dict) -> tuple[dict | None, str, str | None, str | None]:
        """(conversation, provider, native id, Codex home) the handoff comes from. A
        native session some conversation already holds hands off as that
        conversation, so its pending messages and its live turn count."""
        if source.get("conversation_id"):
            conversation = self.store.conversation(str(source["conversation_id"]))
            return conversation, conversation["provider"], conversation["native_session_id"], None
        native = source.get("native")
        if not isinstance(native, dict):
            raise ConversationError("bad-args", "from needs a conversation_id or a native session")
        provider, session_id = native.get("provider"), native.get("session_id")
        if provider not in PROVIDERS or not isinstance(session_id, str) or not session_id:
            raise ConversationError("bad-native", "from.native needs a provider and a session_id")
        try:
            session_id = (session_handoff.canonical_session_id(session_id) if provider == "claude"
                          else codex_brief.canonical_thread_id(session_id))
        except session_handoff.HandoffError:
            raise ConversationError("bad-native", "native session_id is invalid") from None
        return self.store.by_native(provider, session_id), provider, session_id, native.get("home")

    def _handoff_history(self, conversation: dict | None, provider: str, session_id: str,
                         home: str | None) -> dict:
        """The native transcript the brief is read from (bounded file pool, C-25.3)."""
        try:
            if provider == "claude":
                return self._claude_source(conversation, session_id)
            return self._codex_source(conversation, session_id, home)
        except session_handoff.HandoffError as exc:
            raise ConversationError("handoff-source", "the native handoff history could not be read",
                                    code=exc.code, fix="check the source session and try again") from None

    def _claude_source(self, conversation: dict | None, session_id: str) -> dict:
        path = transcripts.transcript_path(session_id)
        if path is None:
            raise ConversationError("unknown-session", f"no transcript for Claude session {session_id}")
        if conversation is None and registry.is_lane_run(session_id, lane_ids=self.daemon._lane_session_ids(),
                                                         transcript=path):
            # C-23.31: a headless lane run is one brief and one answer, not a conversation.
            raise ConversationError("lane-run", f"{session_id} is a headless lane run (claude -p), not a session",
                                    code=7, fix="`subfleet runs show <job>` for what that lane produced")
        cwd = (conversation["workspace"] if conversation else
               session_handoff.latest_metadata(path, max_bytes=session_handoff.FULL_SCAN_BYTES)[1])
        return {"conversation": conversation, "provider": "claude", "native_session_id": session_id,
                "transcript": path, "source_cwd": cwd, "cwd": cwd, "lane_id": None}

    def _codex_source(self, conversation: dict | None, thread_id: str, home: str | None) -> dict:
        lanes = [r for r in self.daemon.store.lane_rows() if r.get("provider") == "codex" and r.get("home")]
        homes: list[tuple[Path, str | None]]
        if conversation and conversation["lane_id"]:
            homes = [(Path(r["home"]), r["lane_id"]) for r in lanes if r["lane_id"] == conversation["lane_id"]]
        else:
            allowed = [(Path(r["home"]).expanduser().resolve(), r["lane_id"]) for r in lanes]
            allowed.append((codex_app_home().resolve(), None))
            if home:
                wanted = Path(str(home)).expanduser().resolve()
                homes = [pair for pair in allowed if pair[0] == wanted]
                if not homes:
                    raise ConversationError("bad-native", "from.native.home must be an enrolled Codex lane home "
                                            "or ~/.codex")
            else:
                homes = allowed
        path = lane_id = None
        for base, lane in homes:
            path = codex_brief.find_rollout(thread_id, [base])
            if path is not None:
                lane_id = lane
                break
        if path is None:
            raise ConversationError("unknown-session", f"no rollout for Codex thread {thread_id}")
        if conversation is None and codex_brief.headless_run(path):
            raise ConversationError("lane-run", f"{thread_id} is a Codex exec or subagent run, not a conversation",
                                    code=7, fix="`subfleet runs show <job>` for what that run produced")
        cwd = conversation["workspace"] if conversation else codex_brief.session_meta(path).get("cwd")
        return {"conversation": conversation, "provider": "codex", "native_session_id": thread_id,
                "transcript": path, "source_cwd": cwd, "cwd": cwd,
                "lane_id": (conversation or {}).get("lane_id") or lane_id}

    def _handoff_plan(self, conversation: dict) -> list[dict]:
        """IR-28: what leaves the source, or a refusal while the source has a live turn.

        A message still `queued` with no job leaves under the conversation store's
        own guard (it must still be `queued` when the handoff commits; the
        dispatcher claims a message before it creates its job). A `waiting`
        message whose job has no attempt leaves under the job store's guard, as
        `message.cancel` withdraws it. Anything a provider may already have is a
        live turn. A handoff that never committed has been undone before this
        runs (`_lift_stale_fence`), so every cancelled job here was a person's.
        """
        cid = conversation["conversation_id"]
        plan: list[dict] = []
        withdrawable: set[str] = set()
        rows = self.store.query("SELECT * FROM messages WHERE conversation_id=? AND state NOT IN (?,?,?) ORDER BY seq",
                                (cid, COMPLETE, FAILED, INTERRUPTED))
        for message in map(_decode_message, rows):
            state = message["state"]
            if message["origin"] in HANDOFF_KEEPS and state == QUEUED and self._turn_job(message) is None:
                continue
            if state in (CANCELLED, STEERED):
                continue
            if state not in (QUEUED, WAITING):
                raise ConversationError("live-turn", f"the source has a live turn (a message is {state})",
                                        fix="stop it with turn.interrupt or wait for it to end; a delivery-unknown "
                                            "message needs message.resolve first")
            job = self._turn_job(message)
            if job is None:
                if state == WAITING and message.get("state_reason") == CLAIMED:
                    raise ConversationError("live-turn", "the source's next message is being dispatched",
                                            fix="send the same request again in a moment")
                # Queued, or waiting with no job (readmitted, deferred, held for another
                # writer): it leaves under the conversation store's guard, still in this
                # state, unbound and unclaimed when the handoff commits (a deferred
                # readmission no longer blocks every handoff; review of 6290a51).
                plan.append({"message": message, "expect": (state,), "job_id": None,
                             "unbound": True, "not_reason": CLAIMED})
                continue
            if self.daemon.store.one("SELECT 1 FROM attempts WHERE job_id=?", (job["job_id"],)):
                raise ConversationError("live-turn", "the source's waiting message has started its turn",
                                        fix="stop it with turn.interrupt, or wait for it to end")
            if job["state"] == "cancelled":
                continue                            # already withdrawn by message.cancel; not pending
            withdrawable.add(job["job_id"])
            # The tick may settle the message `cancelled` once its job is; that is still ours to move.
            plan.append({"message": message, "expect": (QUEUED, WAITING, CANCELLED), "job_id": job["job_id"]})
        for job in self.daemon.store.query(
                "SELECT job_id FROM jobs WHERE kind='turn' AND name=? AND state NOT IN "
                "('succeeded','failed','cancelled','lost')", (f"turn-{cid}",)):
            if job["job_id"] not in withdrawable:
                raise ConversationError("live-turn", "a turn of the source is still running",
                                        fix="wait for it to end, or stop it with turn.interrupt")
        if self.daemon.store.one("SELECT 1 FROM leases WHERE lease_key=?", (f"conversation:{cid}",)) or \
                self.daemon.store.one("SELECT 1 FROM attempts a JOIN jobs j USING(job_id) WHERE j.kind='turn' "
                                      "AND j.name=? AND a.state='quarantined'", (f"turn-{cid}",)):
            raise ConversationError("live-turn", "a turn of the source still holds the conversation",
                                    fix="wait for it to finish, or resolve its quarantine")
        return plan

    def _handoff_brief(self, source: dict, workspace: str):
        """C-23.14, C-23.36: the scrubbed, bounded brief. No git: the handler never
        waits on git (C-25.3), so the repository section says it was not collected."""
        caps = dict(self.daemon.policy.get("sessions", {}).get("handoff_caps") or {})
        build = session_handoff.build_brief if source["provider"] == "claude" else codex_brief.build_brief
        try:
            return build(source["native_session_id"], Path(source["transcript"]), Path(workspace),
                         source["source_cwd"], caps, repository=False)
        except session_handoff.HandoffError as exc:
            raise ConversationError("handoff-source", "the native handoff brief could not be built",
                                    code=exc.code, fix="check the source session and try again") from None

    def _cancelled_by(self, job_id: str, marker: dict) -> bool:
        """Did the cancel recorded for this job carry `marker` (a handoff's own)?"""
        return bool(self.daemon.store.one(
            "SELECT 1 FROM events e JOIN jobs j USING(job_id) "
            "WHERE e.kind='job.cancel_requested' AND j.job_id=? AND j.state='cancelled' "
            "AND NOT EXISTS (SELECT 1 FROM attempts a WHERE a.job_id=j.job_id) "
            "AND (json_extract(data_json,'$.by')=? OR (json_extract(data_json,'$.by')='daemon' "
            "AND json_extract(data_json,'$.reason')=?)) AND json_extract(data_json,'$.request_id')=?",
            (job_id, marker["by"], marker["by"], marker["request_id"])))

    # --- ops: attachments, catalog ---------------------------------------------

    def op_attachment_add(self, args, peer) -> dict:
        return attachment_store.add(self.store, args.get("path"), args.get("sha256"))

    def op_catalog_refresh(self, args, peer) -> dict:
        """D-23: start a run now; the handler never waits for it (C-25.3)."""
        from .catalog import read_catalog
        requested = self._start_catalog()
        generated = read_catalog(self.root, limit=1)["generated_at"]
        return {"requested": requested["requested"], "running": requested["running"], "generated_at": generated}

    # --- policy checks ---------------------------------------------------------

    def _codex_writable(self) -> bool:
        return (self.root / "conversations" / CODEX_WRITABLE_FLAG).is_file()

    def _check_codex_policy(self, provider: str, settings: dict) -> None:
        """C-26.11, IR-32: writable Codex turns wait for the live never-rules test."""
        if provider == "codex" and settings["permission"] != "read-only" and not self._codex_writable():
            raise ConversationError("codex-read-only", "Codex conversations are read-only until the never-rules "
                                    "hook is shown firing in a live app-server turn", code=7)

    def _check_workspace(self, provider: str, workspace: str, settings: dict) -> None:
        """C-26.10: a writable turn may not own the state root or a provider home."""
        writable = settings["permission"] in ("accept-edits", "bypass") or (provider == "codex" and settings["permission"] != "read-only")
        if not writable:
            return
        # D-ST1: provider homes come from protected_provider_homes() (isolated under pytest);
        # C-29.14: each carries the public label suggestions.PROTECTED_FOLDERS allows.
        codex_home = codex_app_home()
        protected = [(self.root, "state root")]
        protected += [(home, ".codex" if home == codex_home or home.name == ".codex" else ".claude")
                      for home in protected_provider_homes()]
        protected += [(Path(row["home"]), "lane home") for row in self.daemon.store.lane_rows() if row.get("home")]
        # Both sides spelled one way (`folders.spelling`): on a case-insensitive volume
        # `~/.CLAUDE` is `~/.claude`, and a comparison of the spellings as typed missed
        # it (review of 5e9f2fbd, P3-4). A side whose spelling cannot be established is
        # refused, never compared as typed (review of b0033e5d, P2).
        real = Path(_spelled_or_refused(workspace, workspace))
        for path, name in protected:
            p = Path(_spelled_or_refused(path, workspace))
            if real == p or real in p.parents:
                error = ConversationError("protected-workspace", f"{workspace} contains {p}", code=7,
                                          fix="choose a narrower directory, or Ask or read-only")
                error.suggestion_details = {"protected_folder": name}
                raise error

    # --- the control loop ------------------------------------------------------

    def tick(self) -> None:
        """Called on the control loop's worker pool, never on a request thread. Each
        step is independent: one that fails is logged and the others still run."""
        # A handoff's fence is lifted before anything is dispatched (C-30.3, D-18).
        for step in (self._lift_stale_fences, self._catalog_tick, self._moot_blocks, self._replay_final_wakes,
                     self.wakes.control_tick, self._resume_suggestions, self._dispatch, self._adopt_runners,
                     self._replay_unsettled, self._settle_unstarted, self._close_ended_windows, self._reap_runners,
                     self._compact):
            if self._closed:
                return                          # a tick close() overtook: its store is gone
            try:
                step()
            except Exception as exc:
                # A control-loop error's fixed diagnostic (C-25.7): the step's name, the
                # error's class and an OS error's errno. `suggestions.scrub_error` dropped
                # the step, as a prefix it does not know, and with it which step it was.
                if self._closed:
                    # close() overtook the step (its store now refuses): no failure of the step's own.
                    self.log.info("conversation tick step %s stopped: the service closed (%s)", step.__name__,
                                  refusals.fixed_error(exc))
                    return
                self.log.error("conversation tick step %s failed: %s", step.__name__, refusals.fixed_error(exc))

    # --- the catalog timer (C-30.1, design D-23) --------------------------------

    def _moot_blocks(self) -> None:
        from .catalog import external_writers, transcript_record
        blocked = self.store.query("SELECT * FROM conversations WHERE blocked_by IN "
                                   "('unfinished-turn','delivery-unknown','quarantined-turn') AND native_session_id IS NOT NULL")
        active = {c["conversation_id"] for c in blocked}
        self._moot_next = {cid: value for cid, value in self._moot_next.items() if cid in active}
        for c in blocked:
            if c["provider"] != "claude" or not c["blocked_at"]:
                continue
            previous = self._moot_next.get(c["conversation_id"])
            if previous and previous[0] == c["blocked_at"] and self.clock() < previous[1]:
                continue
            self._moot_next[c["conversation_id"]] = (c["blocked_at"], self.clock() + EXTERNAL_WRITER_RECHECK_S)
            record = transcript_record(self.root, c["provider"], c["native_session_id"])
            if not record or record.get("mtime", 0) <= datetime.fromisoformat(c["blocked_at"].replace("Z", "+00:00")).timestamp():
                continue
            # Reuse admission's fresh C-26.3 check, never a stale catalog live flag.
            if external_writers(c["native_session_id"]):
                continue
            if self.daemon.store.one("SELECT 1 FROM leases WHERE lease_key IN (?,?)",
                                     (f"conversation:{c['conversation_id']}", f"native:claude:{c['native_session_id']}")):
                continue
            if self.daemon.store.one("SELECT 1 FROM jobs WHERE kind='turn' AND name=? AND state NOT IN "
                                     "('succeeded','failed','cancelled','lost')", (f"turn-{c['conversation_id']}",)):
                continue
            self.store.clear_moot_block(c["conversation_id"], expected_block=c["blocked_by"],
                                       expected_at=c["blocked_at"], mtime=record["mtime"])

    def _catalog_tick(self) -> None:
        """Start a catalog run every `catalog_interval_s`. Never waits for one: the
        run is a separate process this tick only starts, reaps, or stops when it
        outlives `CATALOG_KILL_AFTER_S`."""
        self._reap_catalog()
        interval = float(self.config()["catalog_interval_s"])
        if interval <= 0:
            return                              # policy: on request only
        last = self._catalog_last
        if self._catalog_proc is None and (last is None or self.clock() - last >= interval):
            self._start_catalog()

    def _catalog_stale_after_s(self) -> float:
        """Three missed runs; with the timer off, three of the default interval."""
        interval = float(self.config()["catalog_interval_s"]) or float(CONVERSATION_DEFAULTS["catalog_interval_s"])
        return 3 * interval

    def _start_catalog(self) -> dict:
        """Reserve one start, spawn unlocked, and hand ownership back even on close."""
        from ..procs import pipe_above_stdio
        from .catalog import refresh_running, spawn_refresh
        self._reap_catalog()
        with self._catalog_lock:
            if self._closed:
                # A tick or request close() overtook: nothing would stop or reap a run
                # started now, and its root may be on its way out (_stop_catalog).
                return {"requested": False, "running": False}
            if self._catalog_starting or self._catalog_proc is not None:
                return {"requested": False, "running": True}
            self._catalog_starting = True
            self._catalog_handoff.clear()
            self._catalog_last = self.clock()
            needs_fence = self._catalog_fence is None
        process = None
        try:
            try:
                fence = pipe_above_stdio() if needs_fence else None
                with self._catalog_lock:
                    if fence is not None:
                        self._catalog_fence = fence
                    # Close may have arrived before the new fence existed. Publish
                    # it for cleanup, but start nothing after observing that claim.
                    if self._closed:
                        return {"requested": False, "running": False}
                    fence_fd = self._catalog_fence[0]
                process = spawn_refresh(self.root, fence_fd=fence_fd)
            except OSError as exc:
                self.log.warning("catalog run not started: %s", refusals.scrubbed_words(exc))
                return {"requested": False, "running": bool(refresh_running(self.root))}
            if process is None:                 # another run holds the lock
                return {"requested": False, "running": bool(refresh_running(self.root))}
            return {"requested": True, "running": True}
        finally:
            started = self.clock()
            with self._catalog_lock:
                self._catalog_starting = False
                if process is not None:
                    self._catalog_proc, self._catalog_started, self._catalog_killed = process, started, False
                    self._catalog_terminated_at = None
                closing = self._closed
                if closing:
                    resources = self._take_catalog_close()
                else:
                    self._catalog_handoff.set()
            if closing:
                try:
                    self._finish_catalog_close(*resources)
                finally:
                    with self._catalog_lock:
                        self._catalog_terminating = False
                        if self.clock() - self._catalog_close_started > CATALOG_HANDOFF_WAIT_S:
                            self._catalog_stop_abandoned = True
                        self._catalog_handoff.set()
                        abandoned = self._catalog_stop_abandoned
                    if abandoned:
                        self._stop_catalog(handoff_owner=True)

    def _reap_catalog(self) -> None:
        from .catalog import DECLINED
        with self._catalog_lock:
            if self._catalog_starting or self._catalog_terminating:
                return
            process = self._catalog_proc
            if process is None:
                return
            if process.poll() is not None:
                self._catalog_proc = None
                if process.returncode and self._catalog_terminated_at is None:
                    # A run this service still tracks declined while the service is open.
                    why = DECLINED.get(process.returncode)
                    if why:
                        self.log.warning("catalog run %s stopped publishing (exit %s): %s", process.pid,
                                         process.returncode, why)
                    else:
                        self.log.warning("catalog run exited %s", process.returncode)
                return
            if self._catalog_killed:
                return
            now = self.clock()
            if self._catalog_terminated_at is None:
                if now - self._catalog_started < CATALOG_KILL_AFTER_S:
                    return
                self._catalog_terminated_at = now
                sig = signal.SIGTERM
                self.log.warning("catalog run %s outlived %g s; sending SIGTERM", process.pid,
                                 CATALOG_KILL_AFTER_S)
            elif now - self._catalog_terminated_at < CATALOG_TERM_GRACE_S:
                return
            else:
                self._catalog_killed = True
                sig = signal.SIGKILL
                self.log.warning("catalog run %s outlived %g s after SIGTERM; sending SIGKILL", process.pid,
                                 CATALOG_TERM_GRACE_S)
            # Still unreaped, so its pid (and the group it leads, start_new_session)
            # cannot have been reused: the signal reaches only this run. A later
            # tick reaps it; nothing here waits for it.
            try:
                os.killpg(process.pid, sig)
            except (ProcessLookupError, PermissionError):
                pass
            if sig == signal.SIGTERM:
                self._catalog_terminated_at = self.clock()

    def begin_close(self) -> None:
        """Claim a stop without waiting for a spawn or a child (C-30.1).

        The daemon calls this before its other waits, overlapping the catalog's
        grace with its drain. Revoke an in-flight start's writer now, retaining
        its read descriptor until spawn can no longer inherit that number. The
        starter then closes the read end and signals on behalf of this claim.
        Keep the run tracked until its stop owner waits/reaps it; repeated calls
        never repeat TERM or restart either deadline.
        """
        # A concurrent claim must not return while another caller still holds
        # the detached writer. Serialize only the state claim and writer close,
        # never spawn, read-end cleanup, logging, signals or child waits.
        with self._catalog_revoke_lock:
            now = self.clock()
            writer = None
            with self._catalog_lock:
                self._closed = True
                if self._catalog_close_started is None:
                    self._catalog_close_started = now
                starting = self._catalog_starting
                if starting:
                    if self._catalog_fence is not None:
                        reader, writer = self._catalog_fence
                        self._catalog_fence = (reader, None)
                elif self._catalog_terminating:
                    return
                else:
                    resources = self._take_catalog_close()
                    self._catalog_handoff.clear()
                    fence, process = resources
                    if fence is not None:
                        writer = fence[1]
                        resources = ((fence[0], None), process)
            if writer is not None:
                os.close(writer)
            if starting:
                return
        try:
            self._finish_catalog_close(*resources)
        finally:
            with self._catalog_lock:
                self._catalog_terminating = False
                self._catalog_handoff.set()

    def _take_catalog_close(self) -> tuple[tuple[int, int | None] | None, subprocess.Popen | None]:
        """Detach resources under the short catalog lock; do no I/O here."""
        fence, self._catalog_fence = self._catalog_fence, None
        process = self._catalog_proc
        if self._catalog_killed or self._catalog_terminated_at is not None:
            process = None
        self._catalog_terminating = True
        return fence, process

    def _finish_catalog_close(self, fence, process) -> None:
        """Close and signal outside the catalog lock, then start the full grace."""
        if fence is not None:
            if fence[1] is not None:
                os.close(fence[1])
            os.close(fence[0])
        if process is not None and process.poll() is None:
            self.log.warning("catalog run %s stopping with its service; sending SIGTERM", process.pid)
            try:
                os.killpg(process.pid, signal.SIGTERM)
            except (ProcessLookupError, PermissionError):
                pass
            self._catalog_terminated_at = self.clock()
        elif process is not None:
            self._catalog_proc = None

    def _stop_catalog(self, *, handoff_owner: bool = False) -> None:
        """Wait to the handoff deadline, then the remaining grace and 2 s after KILL.

        A run that outlived its daemon recreated a state root its owner had just
        removed, or wrote while `rmtree` emptied it (2026-09-25). The writer closes
        before signalling; the read fd stays held until spawn cannot inherit it.
        A handoff later than CATALOG_HANDOFF_WAIT_S belongs to the starter: it
        must reap without adding a fresh TERM grace to the daemon's drain.
        """
        self.begin_close()
        remaining_handoff = max(0.0, self._catalog_close_started + CATALOG_HANDOFF_WAIT_S - self.clock())
        if not self._catalog_handoff.wait(timeout=remaining_handoff):
            with self._catalog_lock:
                if not self._catalog_handoff.is_set():
                    self._catalog_stop_abandoned = True
                    return
        with self._catalog_lock:
            if self._catalog_stop_abandoned and not handoff_owner:
                return
            process, self._catalog_proc = self._catalog_proc, None
        if process is None or process.poll() is not None:
            return
        if not self._catalog_killed:
            remaining = max(0.0, CATALOG_TERM_GRACE_S - (self.clock() - self._catalog_terminated_at))
            try:
                process.wait(timeout=remaining)
                return
            except subprocess.TimeoutExpired:
                pass
            self._catalog_killed = True
            self.log.warning("catalog run %s outlived %g s after SIGTERM; sending SIGKILL", process.pid,
                             CATALOG_TERM_GRACE_S)
            # Unreaped until a wait returns, so the group it leads is still its own.
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
        try:
            process.wait(timeout=CATALOG_STOP_WAIT_S)
            return
        except subprocess.TimeoutExpired:
            pass
        self.log.warning("catalog run %s did not end within %g s of SIGKILL", process.pid, CATALOG_STOP_WAIT_S)

    # --- compaction (C-25.4, review IR-6) ---------------------------------------

    def _compact(self) -> None:
        """Remove the delta rows of attempts that have ended, whose message settled
        at least `compact_after_s` ago, and that no live runner still reads."""
        config = self.config()
        cutoff = _iso_ago(float(config["compact_after_s"]))
        live = {aid for aid, runner in list(self.runners.items()) if not runner.finished.is_set()}
        for row in self.store.compactable(settled_before=cutoff, limit=int(config["compact_per_tick"])):
            if row["attempt_id"] in live:
                continue
            attempt = self.daemon.store.one("SELECT state FROM attempts WHERE attempt_id=?", (row["attempt_id"],))
            # An attempt row retention already removed belonged to a job that had ended.
            if attempt is not None and attempt["state"] not in ATTEMPT_ENDED:
                continue
            self.store.compact(row["attempt_id"])

    # --- runners and retention (C-26.12, review IR-17) --------------------------

    def _reap_runners(self) -> None:
        """Forget runners that have finished once the job store has ended their
        attempt; until then `_adopt_runners` must keep seeing them."""
        for aid, runner in list(self.runners.items()):
            if not runner.finished.is_set():
                continue
            attempt = self.daemon.store.one("SELECT state FROM attempts WHERE attempt_id=?", (aid,))
            if attempt is None or attempt["state"] not in ("starting", "running", "finalizing"):
                self.runners.pop(aid, None)

    def retention_pins(self) -> set[str]:
        """Turn jobs retention must keep (C-26.12): every turn job of a message that
        is not terminal, of a blocked conversation, and of a live runner. Read-only
        and cheap; retention asks again inside each delete transaction."""
        jobs = self.daemon.store
        pinned = {aid.rsplit("/", 1)[0] for aid, runner in list(self.runners.items()) if not runner.finished.is_set()}
        terminal = ",".join("?" * len(TERMINAL_STATES))
        for row in self.store.query(f"SELECT message_id, job_id FROM messages WHERE state NOT IN ({terminal})",
                                    TERMINAL_STATES):
            if row["job_id"]:
                pinned.add(row["job_id"])
            # Every turn job the message ever had (`turn:<id>:<n>`), by the unique index.
            prefix = f"turn:{row['message_id']}:"
            pinned.update(r["job_id"] for r in jobs.query(
                "SELECT job_id FROM jobs WHERE request_id>=? AND request_id<?", (prefix, prefix[:-1] + ";")))
        # A steer has no job of its own. Its host's relay evidence remains needed
        # even if a prior settlement was cut short after settling the host.
        for row in self.store.query("SELECT state_reason FROM messages WHERE state='steering'"):
            host = self.store.find_message(steered_into(row["state_reason"]))
            if host:
                job = self._turn_job(host)
                if job:
                    pinned.add(job["job_id"])
        for row in self.store.query("SELECT conversation_id FROM conversations WHERE blocked_by IS NOT NULL"):
            pinned.update(r["job_id"] for r in jobs.query("SELECT job_id FROM jobs WHERE kind='turn' AND name=?",
                                                          (f"turn-{row['conversation_id']}",)))
        # An open conversation still uses its workspace between turns.
        # messages retains its last bound job id and events retains that
        # submission's Git paths even after the turn's own archive commits.
        turns = self.store.query(
            "SELECT (SELECT job_id FROM messages m WHERE m.conversation_id=c.conversation_id "
            "AND m.job_id IS NOT NULL ORDER BY m.seq DESC LIMIT 1) AS job_id "
            "FROM conversations c WHERE c.archived_at IS NULL")
        paths = dependencies.recorded_git(jobs.query, (r["job_id"] for r in turns if r["job_id"]), str(self.root))
        # Each daemon allocation has its job id as the first component
        # below jobs/ or worktrees/ (C-1.1 ids are already folded). Reuse
        # those names directly, without a scan of jobs inside the writer.
        parents = {dependencies.key(str(self.root / name)) for name in ("jobs", "worktrees")}
        for place in dependencies.users(paths):
            parent, job_id = os.path.split(place)
            if parent in parents:
                pinned.add(job_id)
        return pinned

    # --- dispatch (design §4) ---------------------------------------------------

    def admission_hold(self, job: dict) -> dict | None:
        """Why admission must not place this turn job now (C-24.5, C-30.4), or None.

        A turn job is created only for a conversation that is not blocked, but it
        can be blocked after: the legacy import holds a conversation while the
        daemon is stopped, with its turn job already queued. The job then waits
        here, placing nothing, until both blocks are clear.
        """
        path = self.root / "jobs" / job["job_id"] / "manifest.json"
        try:
            manifest, error = json.loads(read_state(path, limit=16 * 1024 * 1024)), None
        except (OSError, ValueError) as exc:          # missing, unreadable, not JSON
            manifest, error = None, type(exc).__name__
        turn = manifest.get(TURN_MANIFEST_KEY) if isinstance(manifest, dict) else None
        if not (isinstance(turn, dict) and isinstance(turn.get("conversation_id"), str)
                and isinstance(turn.get("message_id"), str) and turn.get("provider") in ("claude", "codex")):
            # C-6.12: a turn job whose manifest does not name its conversation,
            # message and provider is this job's problem, held here, never the
            # pass's: admission reads those fields again to reserve it.
            return {"reason": "conversation-blocked", "conversation_id": None,
                    "error_type": error or "manifest", "error": "its turn manifest cannot be read"}
        conversation_id = turn["conversation_id"]
        message = self.store.one("SELECT state,turn_seq FROM messages WHERE message_id=?", (turn["message_id"],))
        if message and message["state"] in TERMINAL_STATES:
            # IR-2: its message was withdrawn (or settled) after the job was
            # made; the job is cancelled while it has no attempt, never run.
            self._cancel_job_without_attempt(job["job_id"], client=self.store.stop_requester(
                turn["message_id"], message["turn_seq"]))
            return {"reason": "message-settled", "conversation_id": conversation_id, "state": message["state"]}
        hold = self.store.turn_hold(conversation_id)
        if hold:
            return {"reason": "conversation-blocked", "conversation_id": conversation_id, **hold}
        # The turn may already have been queued at upgrade. Carry the value
        # on this pass's job so admission can rebind it without another read.
        settings = turn.get("settings")
        if isinstance(settings, dict) and isinstance(settings.get("model"), str):
            job["turn_model"] = (turn["provider"], settings["model"])
        return None

    # --- why a message waits (C-24.4, C-29.11; I3) --------------------------------

    def note_holds(self, holds: dict[str, dict], *, placed=(), seq: int | None = None) -> None:
        """After each turn pass: every waiting message whose turn job admission left
        unplaced says why in its `state_reason` (`waits.hold_reason`), and one whose
        job it placed says it is starting. Written only when the reason changes, and
        looked at again at most once a hold per NOTE_REFRESH_S while it stands (a
        lease's holder, a title, may change under the same hold).

        `seq` numbers the turn passes (`Daemon._admit_kind`). Two workers run turn
        passes and each notes after releasing the pass lock, so an older pass's
        notes can arrive after a newer one's: they are dropped, never written over
        the newer (review of 63698f1e: a turn placed by the newer pass read "lease"
        again). One job's failure leaves the others' notes written; the first is
        raised after them."""
        with self._note_lock:
            if seq is not None:
                if seq <= self._note_seq:
                    return
                self._note_seq = seq
            now = self.clock()
            live = set(holds) | set(placed)
            self._noted = {job_id: value for job_id, value in self._noted.items() if job_id in live}
            failure: Exception | None = None
            notes = [(job_id, "placed", lambda: waits.PLACED) for job_id in placed]
            notes += [(job_id, json.dumps({key: value for key, value in hold.items() if key != "next_check_at"},
                                          sort_keys=True, default=str),
                       lambda hold=hold: waits.hold_reason(
                           hold, describe=lambda key: self._describe_lease(key, hold.get("folder"), hold.get("needs")),
                           who=self._who))
                      for job_id, hold in holds.items()]
            for job_id, signature, reason_of in notes:
                try:
                    self._note(job_id, signature, reason_of, now)
                except Exception as exc:                 # noqa: BLE001
                    failure = failure or exc
            if failure is not None:
                raise failure

    def _note(self, job_id: str, signature: str, reason_of, now: float) -> None:
        """Under `_note_lock`. A note is remembered for NOTE_REFRESH_S once it reached its
        message; one whose message is not bound to the job yet (the dispatcher binds it
        just after submit returns) is tried again after NOTE_UNBOUND_RETRY_S."""
        last = self._noted.get(job_id)
        if last and last[0] == signature and now < last[1]:
            return
        job = self.daemon.store.one("SELECT request_id, kind FROM jobs WHERE job_id=?", (job_id,))
        request = str((job or {}).get("request_id") or "")
        if not job or job["kind"] != "turn" or not request.startswith("turn:"):
            self._noted[job_id] = (signature, now + NOTE_REFRESH_S)
            return
        reason = reason_of()
        bound = bool(reason) and self.store.note_wait(request.split(":")[1], job_id, reason[:500])
        self._noted[job_id] = (signature, now + (NOTE_REFRESH_S if bound or not reason else NOTE_UNBOUND_RETRY_S))

    def _who(self, job_id: str) -> str:
        """A job as a person knows it: a turn by its conversation's title."""
        job = self.daemon.store.one("SELECT job_id, kind, name FROM jobs WHERE job_id=?", (job_id,))
        if job is None:
            return f"job {job_id}"
        if job["kind"] == "turn" and str(job["name"] or "").startswith("turn-"):
            return self._conversation_words(job["name"][len("turn-"):])
        kind = {"dispatch": "detached job", "gate-review": "gate review"}.get(job["kind"], f"{job['kind']} job")
        return f"{kind} {job_id}"

    def _conversation_words(self, conversation_id: str) -> str:
        row = self.store.one("SELECT title FROM conversations WHERE conversation_id=?", (conversation_id,))
        title = (row or {}).get("title")
        return f"conversation \u201c{title}\u201d" if title else f"conversation {conversation_id}"

    def _describe_lease(self, key: str, folder: str | None = None, needs: str | None = None) -> str:
        """Who holds one lease a turn waits for, and what that means for it. `folder`
        is the turn's (its hold names it): a fence on a tree above it is retention
        retiring the tree that folder is nested in (C-8.4). With `needs`, the hold
        names another place the turn needs instead (the git storage its folder's
        checkout uses, `dependencies`), and the fence is on the tree that is in."""
        row = self.daemon.store.one("SELECT holder FROM leases WHERE lease_key=?", (key,))
        holder = str(row["holder"]) if row else None
        owner = holder.split(":", 1)[1] if holder and holder.startswith(("retention:", "gate-round:")) else holder
        job_id = owner.split("/", 1)[0] if owner else None
        parsed = folders.parse(key)
        if parsed:
            return f"{self._who(parsed[2])} is writing in this folder"
        if holder is None:
            return "what it waited for was just released; it starts at the next look"
        if key.startswith(folders.EXCLUSIVE):
            if holder.startswith(folders.RETENTION):
                tree = key[len(folders.EXCLUSIVE):]
                kind = "job directory" if tree == str(self.daemon.root / "jobs" / str(job_id)) else "worktree"
                if needs == "git-storage":
                    return f"retention is removing a finished job's {kind} that holds this folder's git storage ({tree})"
                if folder and folders.fold(tree) != folders.fold(folder):
                    return f"retention is removing a finished job's {kind} that this folder is in ({tree})"
                return f"retention is removing a finished job's {kind} in this folder ({tree})"
            job = self.daemon.store.one("SELECT kind FROM jobs WHERE job_id=?", (job_id,))
            if job and job["kind"] == "turn":
                # A turn a daemon before 2026-09-29 admitted still holds the folder alone.
                return f"{self._who(job_id)} is writing in this folder"
            return f"{self._who(job_id)} is writing in this folder, and a detached writer works alone"
        if key.startswith("conversation:"):
            return f"this conversation's previous turn ({job_id}) has not finished"
        if key.startswith(("native:", "native-session:")):
            return f"its session is in use by {self._who(job_id)}"
        return f"{key} is held by {self._who(job_id)}"

    def bound_session(self, session_id: str | None) -> dict | None:
        """C-26.3: the conversation a native session is bound to, of either provider."""
        if not session_id:
            return None
        return self.store.by_native("claude", session_id) or self.store.by_native("codex", session_id)

    def bound_sessions(self) -> list[str]:
        """Every native session a conversation is bound to (C-26.3, design D-17)."""
        return sorted({canonical_native(row["native_session_id"]) for row in self.store.query(
            "SELECT native_session_id FROM conversations WHERE native_session_id IS NOT NULL")})

    def _turn_job(self, message: dict) -> dict | None:
        """The main store decides which job carries a message (IR-1)."""
        row = self.daemon.store.one("SELECT * FROM jobs WHERE request_id=? AND kind='turn'",
                                    (f"turn:{message['message_id']}:{message['turn_seq']}",))
        return dict(row) if row else None

    def _dispatch(self) -> None:
        candidates = self.store.next_dispatchable() + self._resubmittable()
        seen = {m["message_id"] for m in candidates}
        with self._lock:
            self._deferred = {mid: value for mid, value in self._deferred.items() if mid in seen}
        now = self.clock()
        for message in candidates:
            deferred = self._deferred.get(message["message_id"])
            if deferred and now < deferred[1]:
                continue                        # backing off (C-26.1)
            try:
                self._dispatch_one(message)
            except Exception as exc:            # one message never holds up the others
                if self._closed:
                    raise                       # close() overtook: the tick logs the step as stopped
                self.log.error("dispatch of %s failed: %s", message["message_id"], refusals.scrubbed_words(exc))

    def _dispatch_one(self, message: dict) -> None:
        mid = message["message_id"]
        cid = message["conversation_id"]
        conversation = self.store.conversation(cid)
        if conversation.get("legacy_hold"):
            # C-30.4: the legacy import holds it; nothing is submitted, bound or
            # rewritten until a pass lifts the hold (a person may still withdraw
            # the message: message.cancel, turn.interrupt).
            return
        job = self._turn_job(message)
        if job is None and message.get("stop_requested_at"):
            # Stopped by a person while waiting to be submitted again: nothing was sent.
            self.store.set_state(mid, CANCELLED, reason="withdrawn", expect=(QUEUED, WAITING), unbound=True)
            return
        if job is None and conversation["workspace_kind"] == "worktree" and not conversation.get("worktree"):
            # Never run a worktree conversation in the checkout it was cut from.
            self._defer(message, "the conversation's worktree was not created; repeat conversation.create")
            return
        if job is None and not self._previous_released(conversation, message):
            return
        if job is None and conversation["provider"] == "claude" and conversation.get("native_session_id"):
            from . import catalog
            holders = catalog.external_writers(conversation["native_session_id"])
            if holders:
                self._hold_for_writer(message, holders)
                return
        # C-24.7, IR-2, IR-28: the handoff's ownership is shared only through the
        # durable claim, never through the file work in submit: either the handoff
        # owns the source first, or its plan sees the claim and refuses.
        with self._lock:
            if cid in self._handing_off:
                return
            conversation = self.store.conversation(cid)
            if conversation["blocked_by"] or conversation.get("legacy_hold") or conversation["archived_at"]:
                return                          # readmissions obey the durable fence and the legacy hold too
            message = self.store.message(mid)
            if message["state"] == QUEUED:
                # A rollback since the scan may have restored an earlier message or
                # given this one a new turn sequence.
                eligible = self.store.next_dispatchable(cid)
                if not eligible or eligible[0]["message_id"] != mid:
                    return
            elif not (message["state"] == WAITING and message["job_id"] is None):
                return
            prior_state, prior_reason = message["state"], message.get("state_reason")
            job = self._turn_job(message)
            claimed = False
            if job is None:
                # Claimed in the conversation store before its job exists: a
                # withdrawal and this claim are one store's transactions. A claim a
                # crash interrupted is resumed as it stands.
                recovered = prior_reason == CLAIMED
                if not recovered and not self.store.set_state(mid, WAITING, reason=CLAIMED, expect=(prior_state,),
                                                              unbound=True, expect_turn_seq=message["turn_seq"]):
                    return
                claimed = True
        if job is None:
            try:
                job = self._submit_turn(conversation, message)
            except Exception as exc:
                permanent, why = _refusal(exc)
                # What `why` leaves out, for daemon.log only, scrubbed whole (C-25.7).
                words = (refusals.detail_line(f"submit of {mid}", exc, subject="turn")
                         if isinstance(exc, (protocol.ProtocolError, AdapterError))
                         else None if isinstance(exc, ConversationError) else refusals.scrubbed_words(exc))
                if permanent:
                    # The daemon refused the turn outright: it never reached a provider.
                    if words:
                        self.log.info("%s", words)
                    with self._lock:
                        self._deferred.pop(mid, None)
                    self.store.set_state(mid, FAILED, reason=f"not-delivered: {why}"[:200], expect=(QUEUED, WAITING),
                                         expect_turn_seq=message["turn_seq"])
                else:
                    if claimed and self._turn_job(message) is None:
                        # The claim is released, so the message can still be withdrawn
                        # or handed off while it waits; a claim recovered after a crash
                        # goes back to `queued` (review of 6290a51, finding 2).
                        back = QUEUED if prior_state == QUEUED or prior_reason == CLAIMED else WAITING
                        self.store.set_state(mid, back, reason=(prior_reason or f"deferred: {why}"[:200])
                                             if back == WAITING else self._missed_mark(mid, prior_reason),
                                             expect=(WAITING,), unbound=True, expect_turn_seq=message["turn_seq"])
                    self._defer(self.store.message(mid), why, words=words)
                    if not isinstance(exc, (protocol.ProtocolError, AdapterError, ConversationError, OSError,
                                            sqlite3.Error)):
                        self.log.error("turn submit for %s failed: %s", mid, words)
                return
        with self._lock:
            self._deferred.pop(mid, None)
        reason = prior_reason
        if reason and not reason.startswith("readmit:"):
            reason = None                       # a claim or a deferral is over once the job exists
        # I3: until admission looks at the job and says what holds it (`note_holds`).
        reason = reason or waits.SUBMITTED
        if self.store.set_state(mid, WAITING, reason=reason, expect=(QUEUED, WAITING), job_id=job["job_id"],
                                expect_turn_seq=message["turn_seq"]):
            return
        # The message moved while its job was being submitted: a person withdrew it
        # (message.cancel), or a handoff rolled back and gave it a new turn sequence.
        # Its job must not run (IR-2): cancelled outright while it has no attempt,
        # else flagged, which `_launch` re-reads before starting.
        now = self.store.message(mid)
        requester = self.store.stop_requester(mid, message["turn_seq"])
        if (now["state"] == CANCELLED or now["turn_seq"] != message["turn_seq"]) \
                and not self._cancel_job_without_attempt(job["job_id"], client=requester):
            self.daemon._request_cancel(job["job_id"], requester or {
                "by": "daemon", "reason": "message-withdrawn", "running_s": self.daemon._running_s(job["job_id"])})

    def _provider_tries(self, message: dict, *, besides: str | None = None) -> int:
        """How many of this message's turn jobs, other than `besides`, used up a
        re-admission (C-24.6): each that reached a provider (has an attempt), less
        those whose attempt ended as a wait for the session's other writer
        (`reconcile.ownership_wait`, read from its `turn.json`), which use up none
        (design D-17; review of 3c1a34e, finding 4). This, not `turn_seq`, counts
        them: a handoff that rolled back cancelled its job before any attempt and
        so adds nothing, though it moved the message to a new turn sequence (review
        of 6290a51, finding 3). An attempt with no readable outcome counts."""
        prefix = f"turn:{message['message_id']}:"
        reached: dict[str, bool] = {}
        for row in self.daemon.store.query(
                "SELECT DISTINCT j.job_id, a.seq FROM jobs j JOIN attempts a ON a.job_id=j.job_id "
                "WHERE j.request_id>=? AND j.request_id<?", (prefix, prefix[:-1] + ";")):
            if row["job_id"] == besides:
                continue
            waited = reconcile.ownership_wait(read_turn(self.root / "jobs" / row["job_id"] / f"a{row['seq']}"))
            reached[row["job_id"]] = reached.get(row["job_id"], False) or not waited
        return sum(reached.values())

    def _hold_for_writer(self, message: dict, holders: list[int]) -> None:
        """C-26.3, D-17: a Claude process outside Subfleet holds the session, so a
        turn now would be a second writer on one transcript. The message waits,
        says so, and is looked at again every EXTERNAL_WRITER_RECHECK_S. It is a
        wait, not a refusal: it adds nothing to a deferral's backoff."""
        mid = message["message_id"]
        with self._lock:
            count = self._deferred.get(mid, (0, 0.0))[0]
            self._deferred[mid] = (count, self.clock() + EXTERNAL_WRITER_RECHECK_S)
        reason = "external-writer: pid " + ", ".join(str(pid) for pid in holders)
        if message["state"] != WAITING or message.get("state_reason") != reason:
            self.store.set_state(mid, WAITING, reason=reason, expect=(QUEUED, WAITING), unbound=True)

    def _missed_mark(self, mid: str, prior_reason: str | None) -> str | None:
        """The reason a released claim puts back: a missed steer's `steer-missed:`
        mark, which the queue orders by (C-24.5), else none. A claim a crash left
        (`dispatching`) no longer holds the reason it replaced; the message's last
        change back to `queued` does."""
        if prior_reason == CLAIMED:
            row = self.store.one("SELECT state_reason FROM changes WHERE message_id=? AND state=? "
                                 "ORDER BY seq DESC LIMIT 1", (mid, QUEUED))
            prior_reason = row["state_reason"] if row else None
        return prior_reason if (prior_reason or "").startswith(MISSED_STEER) else None

    def _defer(self, message: dict, why: str, *, words: str | None = None) -> None:
        """A submit refused before any provider saw the message: it keeps waiting,
        says why, and is not submitted again until its backoff passes. `words`, the
        refusal's own scrubbed words (`_dispatch_one`), are logged in place of `why`."""
        mid = message["message_id"]
        with self._lock:
            count = self._deferred.get(mid, (0, 0.0))[0] + 1
            delay = min(DEFER_MAX_S, DEFER_BASE_S * 2 ** (count - 1))
            self._deferred[mid] = (count, self.clock() + delay)
        reason = f"deferred: {why}"
        if message["state"] == QUEUED and (message.get("state_reason") or "").startswith(MISSED_STEER):
            # A steer that missed its turn runs next (C-24.5): the queue orders by
            # this mark, so a deferral of its own turn keeps it.
            reason = f"{MISSED_STEER} {reason}"
        reason = reason[:200]
        if message.get("state_reason") != reason:
            self.store.set_state(mid, message["state"], reason=reason, expect=(message["state"],))
        if count & (count - 1) == 0:            # 1, 2, 4, 8, ...: the log stays bounded
            self.log.warning("turn submit for %s deferred (%d in a row, next try in %g s): %s",
                             mid, count, delay, words or why)

    def _resubmittable(self) -> list[dict]:
        """Waiting messages with no job bound: re-admitted after a failure that
        provably never delivered them (IR-1, IR-23), deferred on their way back, or
        claimed when a crash cut the dispatcher short. `_dispatch_one` binds a job
        that exists for the message's turn sequence, and submits one that does not
        (design §4's repair)."""
        rows = self.store.query("SELECT * FROM messages WHERE state='waiting' AND job_id IS NULL")
        return [_decode_message(row) for row in rows]

    def _previous_released(self, conversation: dict, message: dict) -> bool:
        """C-24.5: the previous turn job is terminal and holds no lease."""
        rows = self.daemon.store.query(
            "SELECT job_id, state FROM jobs WHERE kind='turn' AND name=? AND job_id<>COALESCE(?, '') "
            "ORDER BY created_at DESC LIMIT 3", (f"turn-{conversation['conversation_id']}", message.get("job_id")))
        for row in rows:
            if row["state"] not in ("succeeded", "failed", "cancelled", "lost"):
                return False
            if self.daemon.store.one("SELECT 1 FROM leases WHERE holder=?", (row["job_id"],)):
                return False
        quarantined = self.daemon.store.one(
            "SELECT 1 FROM attempts a JOIN jobs j USING(job_id) WHERE j.kind='turn' AND j.name=? AND a.state='quarantined'",
            (f"turn-{conversation['conversation_id']}",))
        if quarantined:
            if conversation["blocked_by"] != "quarantined-turn":
                self.store.update_conversation(conversation["conversation_id"], blocked_by="quarantined-turn")
            return False
        return True

    def turn_model(self, provider: str, value: str) -> str:
        """C-11.11: only a stored provider ID can authorize a resume-only turn."""
        policy = self.daemon.policy
        short = policy_model(policy, provider, value, continuation=True)
        if policy["models"][short]["id"] != value.removesuffix("[1m]"):
            refusals.check_fresh_model(policy, short)
        return short

    def _submit_turn(self, conversation: dict, message: dict) -> dict:
        daemon = self.daemon
        provider = conversation["provider"]
        settings = message["settings"]
        if message.get("routed_model"):
            settings = {**settings, "model": message["routed_model"]}
        # Recheck persisted/native conversations and paths that changed since creation.
        self._check_workspace(provider, conversation["workspace"], settings)
        value = settings["model"]
        short = self.turn_model(provider, value)
        base = value.removesuffix("[1m]")
        if daemon.policy["models"][short]["id"] != base and base in daemon.policy.get("retired", {}):
            routed = self._listed_model(provider, short)
            self.store.move_retired_model(conversation["conversation_id"], message["message_id"], value, routed)
            settings = {**settings, "model": routed}
        effort_default = None
        if not settings.get("effort"):
            effort_default = self._default_effort(provider, daemon.policy["models"][short]["id"])
            if effort_default:
                settings = {**settings, "effort": effort_default}
        images = []
        for sha in message["attachments"]:
            path, media = attachment_store.check(self.store, sha)
            images.append({"sha256": sha, "media_type": media, "path": path})
        native = conversation["native_session_id"]
        new_session = None
        if provider == "claude" and not native:
            # Minted once per message, so a re-admitted turn resumes the same new session.
            new_session = str(uuid.uuid5(uuid.NAMESPACE_URL, f"subfleet:{message['message_id']}"))
        affinity = None
        if provider == "claude":
            prev = self.store.one("SELECT served_json FROM messages WHERE conversation_id=? AND served_json IS NOT NULL "
                                  "ORDER BY seq DESC LIMIT 1", (conversation["conversation_id"],))
            affinity = (json.loads(prev["served_json"]) or {}).get("lane_id") if prev else None
        turn = {"conversation_id": conversation["conversation_id"], "message_id": message["message_id"],
                "provider": provider, "text": self.store.message_text(message), "settings": settings,
                "native_session_id": native, "new_session_id": new_session, "images": images,
                "cwd": conversation["workspace"], "allow_main": conversation["allow_main"],
                "affinity_lane": affinity, "digest": message["digest"], "effort_default": effort_default,
                "network": bool((self.daemon.policy.get("network") or {}).get("codex_workspace_write", False))}
        exclusions = []
        if message.get("continues"):
            original = self.store.message(message["continues"])
            if original.get("served") and original["served"].get("lane_id"):
                exclusions.append(original["served"]["lane_id"])
        args = protocol.SubmitArgs(
            request_id=f"turn:{message['message_id']}:{message['turn_seq']}", kind="turn",
            workdir=conversation["workspace"], prompt_path=message["text_path"],
            sandbox="read-only" if settings["permission"] == "read-only" else "workspace-write",
            pinned_model=short, pinned_lane=conversation["lane_id"] if provider == "codex" else None,
            name=f"turn-{conversation['conversation_id']}", exclusions=exclusions, in_place=True,
            independent=True, no_preamble=True, max_attempts=1, allow_tmp=True)
        result = daemon.submit(args, turn=turn)
        return dict(daemon.store.one("SELECT * FROM jobs WHERE job_id=?", (result["job_id"],)))

    def _adopt_runners(self) -> None:
        rows = self.daemon.store.query(
            "SELECT a.*, j.kind, j.sandbox AS job_sandbox FROM attempts a JOIN jobs j USING(job_id) WHERE j.kind='turn' "
            "AND a.state IN ('starting','running','finalizing')")
        for attempt in rows:
            if attempt["attempt_id"] in self.runners:
                continue
            if not self._adopt(attempt):
                return                      # close() overtook

    def _replay_final_wakes(self) -> None:
        """Apply recorded re-arms in message order before evaluating wakes."""
        with self._lock:
            # A nested evaluation during registration must keep the intent fence,
            # rather than recursively replaying the same unfinished final batch.
            if self._replaying_final_wakes:
                return
            self._replaying_final_wakes = True
            try:
                self.wakes.replay_final()
            finally:
                self._replaying_final_wakes = False

    def _replay_unsettled(self) -> None:
        """Settle a live message whose turn attempt has ended with no runner left to
        settle it (C-25.3, C-26.6). Only a runner settles a delivered message, at its
        report, and `_adopt_runners` adopts only attempts not yet ended: a runner that
        close() (or a crash) stopped before its report, followed by a next daemon that
        finalized the attempt before its first tick, left the message running for
        good, and its conversation with it (review of 585ea41..4d3d3ea). Each such
        attempt is replayed once by a runner that takes its provider as gone; one
        never started is `_settle_unstarted`'s."""
        # Completion and this intent commit together. A completed message needs
        # no runner replay, but its final-text requests may still need registering.
        self._replay_final_wakes()
        live = (WAITING, STARTING, RUNNING, APPROVAL_NEEDED)
        rows = self.store.query(f"SELECT message_id, job_id FROM messages WHERE state IN ({','.join('?' * len(live))}) "
                                "AND job_id IS NOT NULL", live)
        seen = {row["message_id"] for row in rows}
        for binding in self.store.query("SELECT DISTINCT state_reason FROM messages WHERE state='steering'"):
            host = self.store.find_message(steered_into(binding["state_reason"]))
            if host and host.get("job_id") and host["message_id"] not in seen:
                rows.append(host)
                seen.add(host["message_id"])
        for message in rows:
            if self._runner_for_message(message["message_id"]) is not None:
                continue
            attempt = self.daemon.store.one(
                "SELECT a.*, j.kind, j.sandbox AS job_sandbox FROM attempts a JOIN jobs j USING(job_id) "
                "WHERE a.job_id=? AND j.kind='turn' ORDER BY a.seq DESC LIMIT 1", (message["job_id"],))
            if attempt is None or attempt["state"] not in ATTEMPT_ENDED:
                continue
            aid = attempt["attempt_id"]
            adir = self.root / "jobs" / attempt["job_id"] / f"a{attempt['seq']}"
            if aid in self.runners or aid in self._replayed or not (adir / "stdin.jsonl").exists():
                continue
            self._replayed.add(aid)         # once per service: a replay that fails is not retried each tick
            self.log.info("turn %s ended with its message %s unsettled: replaying it", aid, message["message_id"])
            try:
                adopted = self._adopt(attempt, ended=True)
            except BaseException:
                self._replayed.discard(aid)     # its runner never started (a thread limit): the next pass tries again
                raise
            if not adopted:
                return                      # close() overtook

    def _adopt(self, attempt: dict, *, ended: bool = False) -> bool:
        """Build, register and start the runner for a turn attempt; False when
        close() overtook. `ended`: a replay of an attempt the job store has ended."""
        aid = attempt["attempt_id"]
        adir = self.root / "jobs" / attempt["job_id"] / f"a{attempt['seq']}"
        start = _read_json(adir / "start.json")
        if not start or not start.get("control_socket"):
            return True
        manifest = _read_json(self.root / "jobs" / attempt["job_id"] / "manifest.json") or {}
        turn = manifest.get(TURN_MANIFEST_KEY)
        launch = _read_json(adir / "launch.json") or {}
        if not turn:
            return True
        notes = launch.get("notes") or {}
        lane = self.daemon.store.get_lane(attempt["lane_id"])
        if notes.get("routed_model"):
            turn["settings"]["model"] = notes["routed_model"]
        spec = spec_from_manifest(turn, lane_email=lane_email(lane) if lane else None,
                                  guard_hash=notes.get("guard_hash"), model_ref=notes.get("model_id"))
        held = self._writer_check(turn, adir)
        if held:
            spec = dataclasses.replace(spec, held_by=tuple(held))
        # Read before the runner is registered: a runner registered and never
        # started would never be adopted again (C-30.4, D-17). A replay reads it
        # too: the hold decides how its turn settles (readmitted, not failed).
        legacy = (self.store.turn_hold(turn["conversation_id"]) or {}).get("legacy_hold")
        runner = TurnRunner(store=self.store, attempt=dict(attempt), spec=spec,
                            conversation_id=turn["conversation_id"], attempt_dir=adir,
                            control_socket=start["control_socket"], on_outcome=self._on_outcome,
                            on_contain=self._on_contain, log=self.log,
                            clocks=Clocks.from_policy(self.daemon.policy),   # C-24.7, C-26.5, C-26.9
                            on_catalog=self._on_catalog, handover=self._handover(turn["message_id"]),
                            ended=ended, handover_for=self._handover,
                            on_stop_delivery=lambda frame, seq: self.daemon._start_stop_delivery(attempt, frame, seq))
        if legacy:
            # C-30.4, D-17: a pass run while the daemon was down found the
            # legacy cockpit may be using this session again. A turn that
            # kept running across the restart is stopped, not left beside
            # it: before its message is ever written if the relay log shows
            # it was not handed over, else through D-13.
            self.log.warning("turn %s stopped: its conversation is held %s (%s)", aid, LEGACY_OWNER, legacy)
            runner.withhold(LEGACY_OWNER)
        with self._lock:
            if self._closed:
                return False                # nothing would stop a runner started now
            self.runners[aid] = runner
            try:
                self.store.set_state(turn["message_id"], STARTING, expect=(WAITING,), job_id=attempt["job_id"])
            finally:
                try:
                    runner.start()
                except BaseException:
                    # Its thread never started (a thread limit): a runner left
                    # registered would never be adopted again, or finished.
                    self.runners.pop(aid, None)
                    raise
        if ended:
            return True                     # its start snapshot was its first runner's to record
        try:
            self._record_start(turn, dict(attempt))   # C-26.14: the turn's diff has a base
        except Exception as exc:                      # finalization records it again; a turn never waits on it
            self.log.warning("turn %s start snapshot not recorded: %s", aid, refusals.scrubbed_words(exc))
        return True

    def _writer_check(self, turn: dict, adir: Path) -> list[int]:
        """C-26.3 at launch: dispatch looked before the job waited for admission,
        and a Claude process may have taken the session since. Decided once per
        attempt, before anything is written, and kept, so a replay after a
        restart makes the same choice."""
        path = adir / "held_by.json"
        recorded = _read_json(path)
        if isinstance(recorded, dict):
            return [int(pid) for pid in recorded.get("pids") or []]
        if turn.get("provider") != "claude" or not turn.get("native_session_id") or (adir / "stdin.jsonl").exists():
            return []
        from . import catalog
        pids = catalog.external_writers(turn["native_session_id"])
        from ..guardian import atomic_publish          # a new file of its own, never a FIFO's open()
        atomic_publish(path, (json.dumps({"pids": pids, "at": utcnow()}) + "\n").encode())
        return pids

    def _settle_unstarted(self) -> None:
        """A waiting message whose job ended with no provider start was never delivered."""
        for message in self.store.query("SELECT * FROM messages WHERE state IN ('waiting','starting') AND job_id IS NOT NULL"):
            job = self.daemon.store.one("SELECT * FROM jobs WHERE job_id=?", (message["job_id"],))
            if not job or job["state"] not in ("succeeded", "failed", "cancelled", "lost"):
                continue
            attempts = self.daemon.store.query("SELECT attempt_id, state, outcome_detail FROM attempts WHERE job_id=?",
                                               (job["job_id"],))
            if any(a["attempt_id"] in self.runners for a in attempts):
                continue
            started = any((self.root / "jobs" / job["job_id"] / f"a{i + 1}" / "stdin.jsonl").exists()
                          for i in range(len(attempts)))
            if started:
                continue            # the runner's outcome settles it
            reason = "cancelled" if job["state"] == "cancelled" else "not-delivered"
            state = CANCELLED if job["state"] == "cancelled" else FAILED
            detail = attempts[-1]["outcome_detail"] if attempts else job.get("rc")
            self.store.set_state(message["message_id"], state, reason=f"{reason}: {detail}"[:200],
                                 expect=(WAITING, STARTING), expect_turn_seq=message["turn_seq"])
        for row in self.store.query("SELECT message_id,state_reason FROM messages WHERE state='steering'"):
            host = self.store.find_message(steered_into(row["state_reason"]))
            if not host or self._runner_for_message(host["message_id"]) is not None:
                continue
            job = self._turn_job(host)
            if job and job["state"] not in ("succeeded", "failed", "cancelled", "lost"):
                continue
            attempts = self.daemon.store.query("SELECT seq FROM attempts WHERE job_id=?", (job["job_id"],)) if job else []
            if any((self.root / "jobs" / job["job_id"] / f"a{a['seq']}" / "stdin.jsonl").exists() for a in attempts):
                continue  # Written or ambiguous frames must be replayed by the runner.
            self.store.set_state(row["message_id"], QUEUED, reason="steer-missed: host-never-started",
                                 expect=(STEERING,))

    # --- outcomes --------------------------------------------------------------

    def _runner_for_message(self, message_id: str) -> TurnRunner | None:
        # A copy: the control loop adds and forgets runners meanwhile, and iterating
        # the live dict raised "dictionary changed size during iteration" after a
        # person's stop was recorded, so the runner was never interrupted.
        return next((r for r in list(self.runners.values())
                     if r.message_id == message_id and not r.finished.is_set()), None)

    def _on_contain(self, attempt_id: str) -> None:
        """D-13 step 4: escalation reached containment; the daemon's kill path runs.

        Refused (`store-closed`) once the conversation store has closed, as every
        other write of a runner still going then is: `Daemon.close()` closes the
        main store after it, and the write had reached a closed handle there
        (`ProgrammingError`, logged as a runner failure). A later daemon's runner
        escalates again from the stop it reads."""
        self.store.check_open()
        runner = self.runners.get(attempt_id)
        if runner is not None:
            runner.contained = True
        daemon = self.daemon
        job_id = attempt_id.rsplit("/", 1)[0]
        reason = (runner.stop_reason if runner else None) or "interrupt"
        with daemon.store.transaction("attempt.containment_requested", job_id=job_id, attempt_id=attempt_id) as tx:
            daemon._request_cancel(job_id, {"by": "daemon", "reason": reason, "running_s": daemon._running_s(job_id)},
                                   attempt_id=attempt_id)
            tx.execute("UPDATE attempts SET killed_by=COALESCE(killed_by,?) WHERE attempt_id=?",
                       (reason, attempt_id))
        daemon._notify()

    def stop(self, attempt: dict, job: dict, reason: str) -> bool:
        """Called by the daemon where it would kill a turn attempt (wall limit, a
        kill request). True while the D-13 escalation owns the stop."""
        runner = self.runners.get(attempt["attempt_id"])
        if runner is None or runner.contained or runner.finished.is_set():
            return False
        # Also bind an already registered runner before the wall queues its stop.
        # Ordinary adoption installs this before the runner thread starts, so
        # client stops and C-26.6 replay take exactly the same audited path.
        runner.on_stop_delivery = lambda frame, seq: self.daemon._start_stop_delivery(attempt, frame, seq)
        if runner.stop_at is None:
            runner.interrupt(reason)
        return True

    def _on_outcome(self, runner: TurnRunner) -> None:
        # Gather without either lock: provider transcript scans may take time, and
        # the striped stop lock also belongs to unrelated Stops and steers. Then
        # reread the person's stop while serialized with its recording and decide
        # using only the cached evidence (C-24.7, C-24.8, steer review finding 14).
        # The service lock covers the host's steer snapshot through settlement, so
        # no claim lands between them (C-24.9). Lock order stays stop then _lock;
        # the runner never takes message handover locks here.
        turn, provider, used, gathered = self._settlement(runner)

        def evidence() -> reconcile.Evidence:
            # The same immutable turn asks for evidence on both decisions, or on
            # neither; a provider's terminal result needs no transcript scan.
            assert gathered.evidence is not None
            return gathered.evidence

        with self._stop_lock(runner.message_id), self._lock:
            message = self.store.message(runner.message_id)
            settlement = reconcile.settle(
                turn, provider=provider, turn_seq=used, gather=evidence,
                person_stopped=bool(message.get("stop_requested_at")))
            self._settle_outcome(runner, turn, settlement)

    def _settlement(self, runner: TurnRunner) -> tuple[dict, str, int, reconcile.Settlement]:
        """Gather a turn's settlement evidence without locking out Stops or steers.
        The pure decision is made again with the fresh personal stop under the
        locks, reusing this evidence (D-12, D-14, C-24.6, C-24.8, C-26.7)."""
        turn = read_turn(runner.adir) or {}
        message = self.store.message(runner.message_id)
        provider = self.store.conversation(runner.conversation_id)["provider"]
        # The readmissions used up so far: this message's other turn jobs a provider
        # reached, less its waits for another writer (reviews of 6290a51, finding 3,
        # and of 3c1a34e, finding 4).
        used = self._provider_tries(message, besides=runner.attempt_id.rsplit("/", 1)[0])
        settlement = reconcile.settle(
            turn, provider=provider, turn_seq=used,
            gather=lambda: reconcile.gather(provider, runner.message_id, runner.adir, turn))
        return turn, provider, used, settlement

    def _settle_outcome(self, runner: TurnRunner, turn: dict, settlement: reconcile.Settlement) -> None:
        """Apply a settlement: the host's steers first, then the host (C-24.6, C-24.9)."""
        message = self.store.message(runner.message_id)
        conversation = self.store.conversation(runner.conversation_id)
        provider = conversation["provider"]
        served = {**(message.get("served") or {}), **(turn.get("served") or {}),
                  "lane_id": runner.attempt.get("lane_id"), "model": turn.get("served_model")}
        steer_unknown = self._settle_steers(runner, turn, served, host_block=settlement.block)
        native = turn.get("native_session_id")
        # C-24.1: a Codex thread id comes only from the server's answer. A Claude
        # session id is minted here, so it is kept only once the provider holds
        # the session; until then the next turn starts it with `--session-id`
        # rather than resuming a session the provider may never have created.
        if native and not conversation["native_session_id"] and (provider == "codex" or settlement.session_known):
            self.store.update_conversation(conversation["conversation_id"], native_session_id=native,
                                           **({"lane_id": runner.attempt.get("lane_id")}
                                              if provider == "codex" else {}))
        live = (STARTING, RUNNING, APPROVAL_NEEDED, WAITING)
        self.store.withdraw_approvals(attempt_id=runner.attempt_id)
        if settlement.delivery is not None:
            # Why the message settled as it did, for the person (D-24).
            self.store.append_events(
                conversation_id=runner.conversation_id, message_id=runner.message_id, attempt_id=runner.attempt_id,
                events=[("command", "cmd:reconcile", 0, "status",
                         {"phase": "reconciled", "delivery": settlement.delivery,
                          "evidence": settlement.evidence.as_dict() if settlement.evidence else None})],
                stdout_offset=runner.offset, stdin_seq=runner.next_seq - 1)
        if settlement.continue_elsewhere and message["state"] in live:
            # C-26.7: the continuation is written first, so no reader sees the
            # limited message failed without it; it cannot dispatch while the
            # original is live.
            self._continue_elsewhere(conversation, message, model=runner.spec.model_id)
        block = "delivery-unknown" if steer_unknown else settlement.block
        if block and self.store.conversation(conversation["conversation_id"])["blocked_by"] != block:
            # Before the message settles, so a settlement cut short (close() refusing
            # what a late runner writes) leaves it live, for a replay to settle whole,
            # never settled with its conversation unblocked (C-24.8). A settlement run
            # again writes nothing new: no second change row for the watch feed.
            self.store.update_conversation(conversation["conversation_id"], blocked_by=block)
        if settlement.readmit:
            self.store.set_state(message["message_id"], WAITING, reason=settlement.reason, expect=live,
                                 turn_seq=message["turn_seq"] + 1, job_id=None)
            if settlement.reason == "readmit:external-writer" and provider == "codex":
                # Only a provider start can see a Codex thread's active turn: space them.
                with self._lock:
                    self._deferred[message["message_id"]] = (0, self.clock() + CODEX_WRITER_RECHECK_S)
        else:
            fields: dict[str, Any] = {"served": served}
            if settlement.state == COMPLETE:
                fields["turn_ref"] = turn.get("turn_id") or message.get("turn_ref")
                if turn.get("final_text"):
                    fields["final_wake"] = (turn["final_text"], self.wakes.now())
            self.store.set_state(message["message_id"], settlement.state, reason=settlement.reason, expect=live,
                                 **fields)
        if settlement.state == COMPLETE and turn.get("final_text"):
            # Drain in message order: a pending older final cannot later replace
            # the requests from this turn. The service lock serializes re-arms.
            self._replay_final_wakes()
        self.daemon._notify()

    def _settle_steers(self, runner: TurnRunner, turn: dict, served: dict, *, host_block: str | None = None) -> bool:
        """Settle every binding before its host. Positive delivery wins over drops.

        A relay intent with no receipt is reported as written/unknown by the
        runner: it can never be safely requeued from absence of provider evidence.
        """
        unknown = False
        facts = turn.get("steers") or {}
        for message in self.store.steers(runner.message_id):
            mid = message["message_id"]
            fact = facts.get(mid)
            if not fact:
                # A missing/damaged outcome never outweighs a durable relay
                # intent. Rebuilt runners normally record this in turn.json.
                written = getattr(runner, "steer_written", lambda _: False)(mid)
                fact = {"frame": "written" if written else "unsent", "fate": "unknown",
                        "detail": "missing steer outcome" if written else "not handed over"}
            fate, frame = fact.get("fate"), fact.get("frame")
            why = str(fact.get("detail") or fate or "host ended")[:180]
            if fate in ("consumed", "delivered", "unanswered"):
                prefix = "steered-unanswered" if fate == "unanswered" else "steered"
                self.store.set_state(mid, STEERED, reason=f"{prefix}:{runner.message_id}", expect=(STEERING,),
                                     served={**served, "steered_into": runner.message_id},
                                     turn_ref=turn.get("turn_id"))
            elif frame in ("unsent", "refused") or fate in ("cancelled", "refused"):
                changed = self.store.set_state(mid, QUEUED, reason=f"steer-missed: {why}", expect=(STEERING,))
                if changed:
                    self.store.append_events(
                        conversation_id=runner.conversation_id, message_id=runner.message_id,
                        attempt_id=runner.attempt_id,
                        events=[("command", f"cmd:steer-settle:{mid}", 0, "steer.missed",
                                 {"message_id": mid, "why": why})],
                        stdout_offset=runner.offset, stdin_seq=runner.next_seq - 1)
            else:
                # Block first: interruption here leaves a live binding for replay.
                self.store.update_conversation(runner.conversation_id, blocked_by="delivery-unknown")
                self.store.set_state(mid, DELIVERY_UNKNOWN, reason=f"steer:{runner.message_id}",
                                     expect=(STEERING,), resolution={"requires_unblock": host_block == "unfinished-turn"})
                unknown = True
        if host_block == "unfinished-turn":
            for row in self.store.query("SELECT message_id FROM messages WHERE conversation_id=? "
                                        "AND state='delivery-unknown'", (runner.conversation_id,)):
                message = self.store.message(row["message_id"])
                self.store.update_message(row["message_id"],
                                          resolution={**(message.get("resolution") or {}), "requires_unblock": True})
        return unknown or bool(self.store.one(
            "SELECT 1 FROM messages WHERE conversation_id=? AND state='delivery-unknown'",
            (runner.conversation_id,)))

    def _continue_elsewhere(self, conversation: dict, message: dict, *, model: str | None = None) -> None:
        """D-6, C-26.7: a Claude conversation continues on another account with a
        labelled continuation; the original is never sent again."""
        if conversation["provider"] != "claude" or not conversation["settings"].get("auto_continue", True):
            return
        chain, current = 0, message
        while current.get("continues"):
            chain += 1
            current = self.store.message(current["continues"])
        if chain >= 2 or self.store.one("SELECT 1 FROM messages WHERE continues=?", (message["message_id"],)):
            return                              # at most two, and one per limited message
        last = self.store.one("SELECT message_id FROM messages WHERE conversation_id=? AND origin='person' "
                              "ORDER BY seq DESC LIMIT 1", (conversation["conversation_id"],))
        self.store.submit_message(conversation_id=conversation["conversation_id"], message_id=str(uuid.uuid4()),
                                  after_message_id=last["message_id"] if last else None, text=CONTINUATION_TEXT,
                                  attachments=[], settings={**message["settings"],
                                                            "model": model or message["settings"]["model"]},
                                  origin="failover",
                                  continues=message["message_id"])

    # --- the daemon's launch and finalize seams --------------------------------

    def launch(self, job: dict, attempt: dict, lane, credential_env: dict, adir: Path, model_id: str,
               guard_result=None):
        manifest = _read_json(self.root / "jobs" / job["job_id"] / "manifest.json") or {}
        turn = manifest.get(TURN_MANIFEST_KEY)
        if not turn:
            raise AdapterError("turn job has no turn manifest", fix="the dispatcher creates turn jobs",
                               reason="turn-manifest")
        if lane.provider == "codex" and (guard_result is None or not guard_result.override):
            raise AdapterError("a Codex turn needs the verified never-rules guard", code=7, reason="turn-guard")
        # Either provider's turn may have been queued before retirement.
        # Keep the manifest immutable and migrate only the old default.
        value = turn["settings"]["model"]
        base = value.removesuffix("[1m]")
        if base != model_id and base in self.daemon.policy.get("retired", {}):
            routed = self._new_model(lane.provider, value)
            self.store.move_retired_model(turn["conversation_id"], turn["message_id"], value, routed)
            turn["settings"]["model"] = routed
        if lane.provider == "claude":
            launch = claude_launch(turn, attempt_id=attempt["attempt_id"], attempt_dir=adir, lane=lane,
                                   credential_env=credential_env, model_id=model_id)
            if value != turn["settings"]["model"]:
                launch.notes["routed_model"] = turn["settings"]["model"]
            return launch
        launch = codex_launch(turn, attempt_id=attempt["attempt_id"], attempt_dir=adir, lane=lane,
                              credential_env=credential_env, model_id=model_id,
                              executable=guard_result.executable or "codex", override=guard_result.override,
                              unified_exec_off=codex_turn.unified_exec_off(turn["settings"]["permission"],
                                                                           bool(turn.get("network"))))
        launch.notes["guard_hash"] = guard_result.hooks_hash
        return launch

    def release_socket(self, attempt_id: str) -> None:
        """A guardian stopped by containment never removes its relay socket;
        finalization does (the guardian's own exit path already has)."""
        from ..relay import socket_path
        path = socket_path(self.root, attempt_id)
        try:
            if stat.S_ISSOCK(os.lstat(path).st_mode):
                os.unlink(path)
        except OSError:
            pass

    def adapter(self, provider: str) -> TurnAdapter:
        adapter = TurnAdapter(provider)
        if provider == "claude":
            adapter.inner.scoped_models = resolve_scoped_model_ids(self.daemon.policy)
        return adapter


def policy_model(policy: dict, provider: str, value: str, *, continuation: bool = False) -> str:
    """A conversation's model value to the policy model admission routes (D-19)."""
    try:
        if continuation:
            return continuation_model(policy, value, provider=provider)
        return resolve_model(policy, value.removesuffix("[1m]"), provider=provider, note=False)
    except PolicyError:
        raise ConversationError("unknown-model", "model must name a known alias or model id this fleet routes",
                                fix="pick a model from models.list") from None


def _refusal(exc: BaseException) -> tuple[bool, str]:
    """A turn submit that raised before any job existed: (permanent, why).

    Permanent is the daemon's own refusal of this message as it is (invalid
    input, exit 2, or a policy refusal, exit 7: a checkout on main without
    `allow_main`, a missing attachment, a model the fleet does not route).
    Everything else (an operational failure, exit 1, such as git timing out while
    inspecting the workspace; a store or file error; a defect) may pass on a later
    try, so the message waits.

    `why` becomes the message's `state_reason`, which `message.status`,
    `conversation.open` and `conversation.watch` show, so it is fixed text
    (C-25.7): a conversation refusal's reason, a request or handler refusal's
    public message (`protocol.refusal_text`), or an exception's class with an OS
    error's errno (`refusals.fixed_error`). Never the exception's own words, which
    keep an argument check's filename (76d3e2c1c; review r6 of #181, P1): the
    caller logs those, scrubbed.
    """
    if isinstance(exc, ConversationError):
        return exc.code != int(Exit.OPERATIONAL), exc.reason
    if isinstance(exc, (AdapterError, protocol.ProtocolError)):
        message, fix = protocol.refusal_text(exc)
        if exc.reason == "resume-only-model" and fix:
            message = f"{message}. {fix}"
        return int(exc.code) != int(Exit.OPERATIONAL), message
    return False, refusals.fixed_error(exc)


def _spelled_or_refused(path: str | Path, workspace: str) -> str:
    """C-26.10: `path`'s one spelling, for comparing `workspace` with a protected
    path; when it cannot be established (a directory above it that cannot be
    searched), the writable workspace is refused, as one that may contain it."""
    spelled, doubt = folders.spelling(path)
    if doubt is None:
        return spelled
    what = (f"what {workspace} contains" if os.fspath(path) == workspace
            else f"whether {workspace} contains {path}")
    error = ConversationError("protected-workspace", f"cannot tell {what}: its spelling on the volume cannot be read "
                              f"({doubt})", code=7,
                              fix="make every directory above it searchable, or choose Ask or read-only")
    error.suggestion_details = {"workspace_status": "unreadable-spelling"}
    raise error


def _iso_ago(seconds: float) -> str:
    """UTC ISO time `seconds` ago, in the conversation store's format."""
    stamp = datetime.now(UTC) - timedelta(seconds=seconds)
    return stamp.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _handoff_marker(request_id: str) -> dict:
    """What a handoff writes on the audit event of each job cancel it makes (D-18)."""
    return {"by": "conversation.handoff", "request_id": request_id}


def _handoff_id(request_id: str, part: str) -> str:
    """A message id a handoff mints, the same on every retry of one request (C-24.2)."""
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"subfleet:handoff:{request_id}:{part}"))


def _evidence(attempt: dict) -> dict:
    """An attempt's evidence as admission wrote it; nothing when it cannot be read."""
    try:
        value = json.loads(attempt.get("evidence_json") or "{}")
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _later(a: str, b: str) -> bool:
    """Whether instant `a` is after `b`, whichever store's stamp either is in."""
    return _instant(a) > _instant(b)


def _read_json(path: Path) -> dict | None:
    try:
        with open_state(path) as stream:
            return json.load(stream)
    except (OSError, ValueError):
        return None


def _unavailable(reason: str, detail: str) -> dict:
    """A diff with nothing to compare: the same shape, empty, and why (C-26.14)."""
    return {"available": False, "reason": reason, "detail": detail, "files": [], "files_truncated": False,
            "stats": {"files": 0, "additions": 0, "deletions": 0, "complete": True}, "diff": "",
            "truncated": False, "scrubbed": 0}
