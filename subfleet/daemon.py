"""Durable job ownership, asynchronous execution, and the local socket API.

The scheduler reserves rows before launch. Guardians own provider waits;
bounded workers do process inspection and filesystem publication. SQLite
transactions contain only SQL (C-3.3, C-16.4).
"""
from __future__ import annotations

from .contracts import FULL_ACCESS, FULL_ACCESS_JOB_KINDS, launch_has_shell, launch_capability
from .policy import full_access_permitted, job_needs_shell, resolve_sandbox, routing_chain

import argparse
import contextlib
import ctypes
import dataclasses
import errno
import faulthandler
import itertools
import fcntl
import functools
import hashlib
import json
import logging
import os
from pathlib import Path
import resource
import signal
import shutil
import socket
import sqlite3
import stat
import subprocess
import sys
import threading
import tempfile
import time
import weakref
from uuid import uuid4
from concurrent.futures import Future, ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any, Callable, Iterable

if TYPE_CHECKING:
    from .conversations.peers import AuditToken
    from .conversations.runner import StopDelivery
    from .conversations.turn import Frame

from . import __version__
from . import capacity, dependencies, descriptors, disk, folders, host_push, ids, lanes_transfer, machine, procs, protocol, ramp, render, route_check, scheduler
from . import bumps, daemon_log, refusals, resource_leases, review_subject, task_holds
from .actions import demand_verdict
from . import activity, attempt_tmp, worktree_add
from .attempt_tmp import AttemptTemp, env_value, probe_tmpdir_rows
from .conversations.store import ConversationError, canonical_native, native_any_case
from .conversations.peers import peer_token
from .adapters import claude_mcp
from .descriptors import busy_answer, send_reply  # noqa: F401 - busy_answer: the tests' busy line
from .adapters.base import AdapterError, open_stream
from .adapters.registry import get_adapter
from .alerts import operator_session
from .contracts import (
    CAPACITY_RECHECK_CEILING_S, EXIT_SETTLE_S, MODEL_CAPACITY_STEER_S, PIN_NOTICE_AFTER_S, TRANSIENT_RETRY_DELAY_S, Exit, HEADLESS_MARKER, IDENTITY_STATUS_BY_EVIDENCE, INSPECT_INTERVAL_S, KILL_SETTLE_S,
    LIVENESS_WRITE_S, OWNED_CENSUS_INTERVAL_S, PROBE_RETRY_S, START_GRACE_MAX_S, START_GRACE_S, STOP_DUMP_MARGIN_S, STOP_GRACE_S, TERM_GRACE_S,
    WAIT_POLL_MAX_S, WAIT_RECHECK_S, WORKSPACE_RETRY_BASE_S, WORKSPACE_RETRY_CEILING_S, Attestation, ClockSource, Closure, ClosureReason, Credential,
    AttestationResult, AttemptState, ExitInfo, IdentityStatus, JobSpec, Lane, LaneOwner, Launch, Outcome, OutcomeClass,
    WALL_EXEMPT_OUTCOME_CLASSES,
    Reading, ReadingLabel, Sandbox, attempt_dir, hold_note, hold_source,
)
from .status_json import closure_row, closure_rows, decision_rows, lane_verdict, shown_decision, timestamp
from .review_record import is_review_job, stored_review_result
from .review_result import parse_review_deliverable
from .credentials import (env_references, ignored_hooks, reference_repair, resolve_credential, startup_lanes,
                          withheld_references)
from .provider_env import ProviderEnvironment
from .launch_env import environment_report, guardian_pass_args, helper_policy
from .guardian import ABANDON_NAME, INHERIT, atomic_publish, stream_digest
from .frozen_stream import InvalidFrozenStream, freeze_stream, read_freeze_receipt, restore_stream
from .lockwatch import LockWatch
from .waits import WaitHub
from .policy import (RETENTION_DEFAULTS, PolicyError, admission_settings, cap as policy_cap, check_lane_credentials,
                     continuation_model, disk_settings, flatten_chain, fresh_models, load_policy,
                     model_by_id, policy_hash, ramp_settings, resolve_model, startup_notes, turn_cap, valid_disk_gb)
from .retention import RetentionState, maintenance
from .retention_notices import expire_outcomes
from . import retention_delete
from .retention_git import discard_registration, gitfile_admin, registration_of
from .salvage import (
    SalvageError, _failure, _git_env, _transient_git, git_common_dir, git_head, git_toplevel, git_tree, os_error_text, path_text, pin_baseline,
    salvage, transient_os_error, utf8_text, validate_writable_workdir, working_tree,
)
from .sessions import registry
from .sessions.registry import CONVERSATION_FIX
from .sessions.transcripts import NotRegularFile, open_regular, read_regular
from .store import (CLOSE_WAIT_S as STORE_CLOSE_WAIT_S, Store, _pin_notice_key, attempt_evidence, batch_submission_rows,
                    cancel_info, job_flags, not_counted, notice_fingerprint, notice_rows, pin_notice_jobs, public_job,
                    shell_flags)
from . import uncommitted


ADMISSION_IDLE_PACE_S = 2


def guardian_qos_args(qos: str) -> list[str]:
    """C-5.1, D-QOS-BOOKED1: the guardian's `--provider-qos` for one attempt's launch.

    Only an honoured request asks (`scheduler.launch_qos`); every other launch asks
    nothing, so the guardian's own default, the `utility` clamp, applies. Probes and
    re-enrolments never call this: their guardians always clamp."""
    return ["--provider-qos", INHERIT] if qos == INHERIT else []


def spawn_guardian(command: list[str], *, disclaim: bool, **options):
    """The injectable guardian launch boundary, with Popen's actual options."""
    if disclaim:
        return procs.spawn_disclaimed(command, env=options["env"], cwd=options["cwd"],
                                     pass_fds=options["pass_fds"])
    return subprocess.Popen(command, **options)


def _helper_environment(function):
    @functools.wraps(function)
    def scoped(self, *args, **kwargs):
        with helper_policy(getattr(self, "policy", {}), withheld=self._helper_withheld):
            return function(self, *args, **kwargs)
    return scoped


def _prune_event(store: Store, job_id: str) -> dict | None:
    return store.one(
        "SELECT ts, CASE WHEN json_valid(data_json) THEN json_extract(data_json,'$.archive') END AS archive "
        "FROM events WHERE job_id=? AND kind='retention.pruned' ORDER BY event_id DESC LIMIT 1",
        (job_id,))


def _explain_retirement(function):
    """Look for an archive only after the handler's store transaction has unwound."""
    @functools.wraps(function)
    def explained(self, *args, **kwargs):
        try:
            return function(self, *args, **kwargs)
        except protocol.ProtocolError as exc:
            if exc.reason != "unknown-job" or not exc.details:
                raise
            try:
                job_id = exc.details.get("job_id")
                if refusals.checked("job_id", job_id):
                    from .retention_offload import retired_job
                    event = _prune_event(self.store, job_id)
                    details = refusals.retired_job_details(retired_job(self.root, job_id, event))
                    if details and details["job_id"] == job_id:
                        message, fix = refusals.render(exc.reason, details)
                        if message == str(exc):
                            exc.details, exc.fix = details, fix
            except Exception:
                # Even a failed lazy import must leave the original refusal intact.
                pass
            raise
    return explained

#: "not asked yet", distinct from "asked, and there was no answer".
_UNSET = object()

TERMINAL = ("succeeded", "failed", "cancelled", "lost")

#: C-8.5: keep a finished checkout through seven failed completion writes;
#: the eighth failure settles the job instead of retrying ownership forever.
PUSH_WORKSPACE_STORE_MAX_FAILURES = 8
#: C-8.5: a recoverable completion write is retried for at least this long after its first
#: failure, and at least PUSH_WORKSPACE_STORE_MAX_FAILURES times, before the job fails. Admission
#: passes run every tick, so a count alone spent its retries in well under a second (review r3 of
#: #183), far less than a full disk takes to recover.
PUSH_WORKSPACE_STORE_RETRY_WINDOW_S = 600.0

LIVE_ATTEMPTS = ("SELECT * FROM attempts WHERE state IN "
                 "('reserved','starting','running','finalizing')")
# Quarantined survivors may still run. Derive terminal states from the contract
# so both wall readers apply exactly the same state and outcome boundary.
_WALL_EXEMPT_STATES = tuple(s.value for s in AttemptState if s.terminal and s != AttemptState.QUARANTINED)
#: C-5.11: what a tick reads of every live attempt, in one statement: where its
#: receipts are, its state, and its job's cancel request and wall limit. It
#: names no column SQLite keeps on overflow pages: `evidence_json` averaged
#: 8.4 KB for a running attempt on 2026-10-02, and `SELECT *` read it for every
#: live attempt twenty times a second.
LIVE_TICK = ("SELECT a.attempt_id,a.job_id,a.seq,a.state,j.cancel_requested_at,"
             "a.started_at,a.reserved_at,j.max_wall_s,"
             "COALESCE((SELECT SUM(MAX(0,unixepoch(p.finished_at,'subsec')-"
             "unixepoch(p.started_at,'subsec')+0.001)) FROM attempts p WHERE p.job_id=a.job_id "
             "AND p.attempt_id<>a.attempt_id AND p.state NOT IN "
             "('reserved','starting','running','finalizing') AND NOT ("
             f"p.state IN ({','.join(repr(s) for s in _WALL_EXEMPT_STATES)}) AND "
             f"COALESCE(p.outcome_class IN ({','.join(repr(c) for c in WALL_EXEMPT_OUTCOME_CLASSES)}),0) "
             "AND p.killed_by IS NULL)),0.0) AS prior_running_s "
             "FROM attempts a LEFT JOIN jobs j USING(job_id) "
             "WHERE a.state IN ('reserved','starting','running','finalizing')")
#: C-11, C-6.4: what a route evaluation reads of attempts and jobs. Only an
#: active attempt occupies a lane slot or counts against a parent's cap; only a
#: job with a parent extends an ancestry (`scheduler._parent_blocks`); and on
#: this line an active attempt's job says by its `kind` whether it counts as a
#: turn (C-26.9). Every other attempt and job the store keeps changes no route:
#: on 2026-10-02 the live store held 2,722 attempts (23 MB, most of it
#: `evidence_json`) and 2,625 jobs, read and turned into dicts on every
#: evaluation, against 38 active attempts and 26 jobs with a parent.
ROUTE_ATTEMPTS = ("SELECT attempt_id,job_id,seq,lane_id,model_requested,state,reserved_at FROM attempts "
                  "WHERE state IN ('reserved','starting','running','finalizing') ORDER BY reserved_at,seq")
#: `state` is carried for C-6.15's host-pressure hold, which leaves out the
#: attempts of any ancestor of a job that has not started; every such job has a
#: parent, so it is among these rows.
#: `+created_at` keeps `jobs_created` (C-3.7) from serving the order: with it the
#: planner scanned every job (2.3 ms on the live store, 2026-10-06) instead of the
#: two index lookups and an in-memory sort of the few rows found (0.05 ms).
ROUTE_JOBS = ("SELECT job_id,parent_job_id,state,kind FROM jobs WHERE parent_job_id > '' OR job_id IN "
              "(SELECT job_id FROM attempts WHERE state IN ('reserved','starting','running','finalizing')) "
              "ORDER BY +created_at,rowid")
#: C-17.4, D-ST2: operator views need live attempts, not the retained ledger or
#: its evidence. Keep quarantine visible without counting it as in flight.
#: Separate branches let SQLite use `attempts_live` and `attempts_quarantined`;
#: adding quarantine to the live predicate would stop using its partial index.
#: Rowid breaks equal timestamp/seq ties as the old `attempts_reserved` index
#: did, preserving renderer order without returning the internal rowid.
STATUS_ATTEMPTS = (
    "SELECT attempt_id,job_id,seq,lane_id,model_requested,state,reserved_at FROM ("
    "SELECT rowid,attempt_id,job_id,seq,lane_id,model_requested,state,reserved_at FROM attempts "
    "WHERE state IN ('reserved','starting','running','finalizing') "
    "UNION ALL SELECT rowid,attempt_id,job_id,seq,lane_id,model_requested,state,reserved_at FROM attempts "
    "WHERE state='quarantined') ORDER BY reserved_at,seq,rowid")
#: All nonterminal jobs (including queued/waiting turns), plus the jobs of the
#: attempts above: even a cancelled job can have an uncontained attempt. Keep
#: their existing columns for CLI/MCP JSON callers. `+created_at` prevents an
#: ordering scan of every retained job, as it does for `ROUTE_JOBS`.
STATUS_JOBS = (
    "SELECT * FROM jobs WHERE state IN ('queued','waiting','running') OR job_id IN "
    "(SELECT job_id FROM attempts WHERE state IN ('reserved','starting','running','finalizing') "
    "UNION ALL SELECT job_id FROM attempts WHERE state='quarantined') ORDER BY +created_at,rowid")
#: C-5.1: a grant lasts until settlement. Even a running attempt may have a
#: finished_at while _lost waits for working-directory holders to leave.
#: The live states are spelled as in `attempts_live` and quarantine has its own branch,
#: so that each branch uses its partial index (C-17.4).
NORMAL_QOS_ACTIVE = (
    "SELECT attempt_id,job_id,seq,state,evidence_json FROM attempts "
    "WHERE state IN ('reserved','starting','running','finalizing') "
    "UNION ALL SELECT attempt_id,job_id,seq,state,evidence_json FROM attempts WHERE state='quarantined'")
#: A queued preview has no attempt yet, so every pending reservation precedes it.
NORMAL_QOS_AHEAD = (
    "SELECT a.attempt_id,a.evidence_json,j.job_id,j.kind,j.provider_qos,j.caller_session,j.parent_job_id "
    "FROM attempts a JOIN jobs j USING(job_id) "
    "WHERE a.state IN ('reserved','starting','running','finalizing') AND a.state='reserved' "
    "AND (?1 IS NULL OR a.rowid < (SELECT rowid FROM attempts WHERE attempt_id=?1)) "
    "AND j.provider_qos='default' AND j.kind!='turn' AND j.cancel_requested_at IS NULL")
#: D-RT1: retain containment evidence without expanding ordinary pool counts.
PROVIDER_QUARANTINES = (
    "SELECT attempt_id,job_id,seq,lane_id,model_requested,state,reserved_at,quarantine_reason "
    "FROM attempts WHERE state='quarantined' ORDER BY reserved_at,seq")
PENDING_EXPORTS = ("SELECT job_id FROM jobs WHERE accepted_attempt_id IS NOT NULL "
                   "AND job_id IN (SELECT holder FROM leases WHERE lease_key NOT LIKE 'worktree:%') ORDER BY rowid")
# C-5.5, C-5.9: a finished job's worktree kept for cwd observers is a reader
# row held by `cwd:<job id>` (`folders.CWD`, `Daemon._keep_for_cwd`), and those
# rows are all the cwd worker releases: never a `worktree:` key, so never a lease
# a live part of a job needs (round 2), and never another job's row. Start from
# the reader rows' key range, not the retained jobs. Offer a job once it has
# ended and neither it nor its attempts hold anything else, so the row's release
# waits for the job's own leases as well as for its observers; use this same
# predicate again inside the release transaction.
CWD_WORKTREE_HOLDS = (
    "SELECT DISTINCT jobs.job_id FROM leases l CROSS JOIN jobs ON jobs.job_id=substr(l.holder,5) "
    "WHERE l.lease_key>='worktree-read:' AND l.lease_key<'worktree-read;' AND substr(l.holder,1,4)='cwd:' "
    "AND jobs.state IN ('succeeded','failed','cancelled','lost') "
    "AND NOT EXISTS (SELECT 1 FROM leases o WHERE o.holder=jobs.job_id "
    "OR o.holder IN (SELECT a.attempt_id FROM attempts a WHERE a.job_id=jobs.job_id)) ")
#: C-6.20: jobs whose `worktrees/<job id>` admission may have cut with no attempt
#: to use it: writable, not in place, not a push, no worktree recorded, never
#: attempted. Which of them give their tree back is `_give_back_unrun`'s call.
UNRUN_TREES = (
    "SELECT job_id,state FROM jobs WHERE sandbox='workspace-write' AND NOT in_place AND worktree IS NULL "
    "AND push_branch IS NULL AND kind<>'turn' "
    "AND NOT EXISTS (SELECT 1 FROM attempts a WHERE a.job_id=jobs.job_id) ORDER BY created_at,job_id")
#: C-6.20: seconds the unrun-worktree sweep waits for a detached pass to end
#: before it leaves the rest of its trees to its next run.
UNRUN_PASS_WAIT_S = 30
#: C-3.7: a holder's newest probe record, newest first: the newest JSON payload
#: naming it (`hit`, one step of `events_probe_holder`), and every probe.state
#: payload SQLite does not read as JSON (`events_not_json`, normally none),
#: which `_probe_record` parses as the old walk did. A NaN or an Infinity is one
#: such payload: json.dumps writes it, json.loads reads it, json_valid refuses it.
PROBE_RECORD = (
    "SELECT event_id,hit,data_json FROM (SELECT event_id,1 AS hit,data_json FROM events "
    "WHERE kind='probe.state' AND json_valid(data_json) AND json_extract(data_json,'$.holder')=? "
    "ORDER BY event_id DESC LIMIT 1) "
    "UNION ALL SELECT event_id,0,data_json FROM events WHERE kind='probe.state' AND NOT json_valid(data_json) "
    "ORDER BY event_id DESC")

#: C-3.7: read connections the daemon's store keeps beside its one writer. A
#: read holds one for a single statement (or a `snapshot` block, which only
#: reads), so a few serve every pool. Snapshots may hold all but
#: `store.STATEMENT_RESERVE` (2) of them; a read that finds none free waits at
#: most `store.READ_WAIT_S` (1 s), then opens one of its own, and says so.
READ_CONNECTIONS = 6
#: d635: seconds a retention pass may start new work, including its one
#: budgeted holder listing. Checked jobs get an archive slice (retention.SLICE_S).
RETENTION_PASS_S = 180
#: C-8.4: an idle, cancelled or non-advancing pass waits an hour from its end.
RETENTION_INTERVAL_S = 3600
#: Set to "1" in the daemon's environment, retention selects, archives and deletes
#: nothing (2.1.11 ships it dormant; see `_retention`).
RETENTION_DORMANT_ENV = "SUBFLEET_RETENTION_DORMANT"
#: d635: minimum seconds between passes while working off a backlog.
RETENTION_CATCH_UP_S = 5
#: C-16.5: the ops a PostToolUse or prompt hook sends, which only read the store.
#: They have their own pool, so they never queue behind a view build or a write
#: waiting for the store lock on the general request pool.
LOOKUP_OPS = frozenset({"list", "show", "notice.pending"})

#: C-6.3: how many times one job's route is evaluated (off the store lock) and
#: checked inside its reserving transaction in one pass. A check that refuses
#: the decision rolls the transaction back and the route is evaluated again,
#: off the lock; after this many the job keeps its place and waits for the
#: next pass (`route-moved`). No route is ever evaluated with the lock held.
ROUTE_TRIES = 3
MAX_UNCHARGED_RESERVATIONS = 3

#: C-16.6: `accept` failures that say the process or the system is short of
#: something for now, not that the socket is gone. The daemon waits and accepts
#: again; any other error still ends `serve_forever`.
ACCEPT_TRANSIENT = frozenset({errno.EMFILE, errno.ENFILE, errno.ENOBUFS, errno.ENOMEM,
                              errno.ECONNABORTED, errno.EINTR, errno.EAGAIN})
ACCEPT_RETRY_BASE_S = .05
ACCEPT_RETRY_CEILING_S = 2.0
#: C-16.6: `accept` failing without a break for this long is not a moment's
#: shortage but a leak outside the capped connections (a runner's relay socket, a
#: child's pipes): the daemon ends `serve_forever`, so launchd starts a fresh one,
#: rather than stay alive and deaf holding the lock.
ACCEPT_GIVE_UP_S = 300
#: C-16.7: how long `close()` waits, in all, for connection readers to return.
READER_JOIN_S = 2.0

#: C-6.11: how long admission may place nothing while jobs are pending before
#: `daemon.log` says so, and how often it repeats while that lasts.
ADMISSION_IDLE_LOG_S = 60
ADMISSION_IDLE_REPEAT_S = 600
ADMISSION_IDLE_REPEAT_EXPECTED_S = 3600
#: C-3.8: the name admission's reserving transaction opens under. Every arm but the
#: reservation (`RESERVATION_EVENT`, named with its attempt and lane once the attempt
#: row is in) and a skipped revive (`job.revive_skipped`) is a wait, or writes nothing.
#: Tests and `tools/store_contention_repro.py` key on it by this name, never a copy.
ADMISSION_EVENT = "job.capacity_waiting"
RESERVATION_EVENT = "attempt.reserved"
#: C-6.11: waits that are a person's or a retry's to end, not admission's. A
#: turn held for its conversation (C-24.5, C-30.4) is not admission's to place.
#: An operator's hold on a job's task (C-11.10) is the operator's own act: it is no
#: admission left pending, and no idle stretch or warning counts it.
NOT_ADMISSIONS_TO_PLACE = ("approval", "uncertain", "workspace", "attempt-live", "conversation-blocked",
                           "message-settled", "task-held")
#: C-6.10, C-11.10: the key range admission's lease census leaves out: an operator's task
#: holds (`task_holds.KEY`), which are no capacity, so a release frees no capacity wait early.
LEASE_CENSUS_SKIPS = task_holds.ROWS_PARAMS
SANDBOX_CENSUS_SKIPS = task_holds.SANDBOX_ROWS_PARAMS
#: C-4.5, C-11.10: when the job's latest attempt ended, and the retry deadline its finalizer
#: wrote (`retry_due_at` in the attempt's evidence, review r3 of #260, R3-2), if it ended
#: `transient` with no model capacity steer (C-9.5: a steered retry is due at the next pass,
#: with no backoff). A task hold keeps that deadline only while it is still ahead (`_kept_retry`).
RETRY_END_SQL = ("SELECT a.finished_at, CASE WHEN json_valid(a.evidence_json) "
                 "THEN json_extract(a.evidence_json,'$.retry_due_at') END, a.attempt_id "
                 "FROM attempts a WHERE a.job_id=? AND a.outcome_class='transient' "
                 "AND a.seq=(SELECT MAX(seq) FROM attempts WHERE job_id=a.job_id) "
                 "AND NOT (json_valid(a.evidence_json) AND json_extract(a.evidence_json,'$.capacity_steer') IS NOT NULL)")
#: C-6.11: ordinary queueing. A fleet at its cap with lanes to spare is working.
EXPECTED_HOLDS = frozenset({"fleet-full", "slot-kept", "provider-cap", "provider-slot-kept", "parent-cap", "no-slot", "lease-held",
                            "probe-pending", "behind-older-job", "route-moved", "machine-busy",
                            "lane-proving", "disk", "ramp"})
#: C-6.9, C-10.3: how long one read of Claude Code's session registry serves:
#: which callers are live, and whether Claude Code uses the desktop login.
REGISTRY_READ_TTL_S = 2
#: C-10.3: a reservation treats an in-use answer older than this as use (its
#: registry read began that long ago; the reservation refreshed it just before).
DESKTOP_IN_USE_MAX_AGE_S = 10
#: C-5.10: a worker that raised is tried again this long after, doubling to the ceiling.
WORKER_RETRY_BASE_S = .5
WORKER_RETRY_CEILING_S = 60
#: C-26.14: tries at a turn's end snapshot while git fails transiently (C-6.8's
#: kinds), before finalization records the failure and goes on without it, so a
#: turn's finalization waits on its diff for at most a few capped git calls.
TURN_TREE_TRIES = 3
#: C-13.1: tries at a finalizing job's salvage while git fails transiently,
#: before finalization records the failure and goes on without a salvage ref.
#: Any other failure is recorded at once: retrying it could only fail the same
#: way, and until finalization ends the attempt holds its lane (2026-09-27: two
#: finished attempts held Codex lanes for hours on a snapshot that could not
#: succeed). The worktree is kept either way (C-13.4).
SALVAGE_TRIES = 3
#: C-4.3/C-9.2: tries to check a saved verdict's copy before recording that it
#: cannot be checked. Like salvage, this count is in memory and resets on restart.
STREAM_CHECK_TRIES = 3
#: C-5.9: allow a runner whose cwd is its last evidence to leave the tree.
CWD_SETTLE_S = 30.0
#: D-KILL4: kill-protocol rounds one attempt's finalization may run before writers
#: that keep reappearing quarantine it, and the rounds its evidence keeps.
TERMINAL_CONTAINMENT_ROUNDS = 3
TERMINAL_CONTAINMENT_KEPT = 4
#: D-KILL4 fix 1: the signals one protocol run keeps in its evidence, each with its reason.
TERMINAL_SIGNALS_KEPT = 256
#: D-KILL4: how long a guardian whose launch gate closed unopened may take to exit.
GATED_REAP_S = 2.0
#: C-6.8: how an attempt ends whose launch-time main/master re-check git gave no answer
#: to (`_launch`), and how `_defer_after_launch` counts those in a row.
LAUNCH_CHECK_UNFINISHED = "workdir-branch-check-unfinished:"
#: C-13.1: how many of the paths a salvage left out the attempt's evidence and the
#: job's notice name; both give the count of all of them.
SALVAGE_SKIPPED_SHOWN = 5
#: C-13.1 (D-SALV-MISSING1): what salvage records of a worktree that no longer exists.
#: It is not a failure, and nothing is kept.
WORKTREE_GONE = "worktree already gone: nothing to salvage"
#: C-9.2, C-4.3: `finalization.json`'s `rule` when this daemon classified the
#: attempt. Every replay keeps such a verdict as its first pass decided it; only a
#: verdict an older daemon recorded, without it, is reconciled with completion proof.
FINALIZATION_RULE = "verified-success-first"
#: C-6.14: the event that records a model answering on a lane (`_record_answer`),
#: and how many of the newest a starting daemon reads to remember what was proven.
ANSWER_EVENT = "lane.answered"
ANSWER_SEED_ROWS = 5000
#: C-6.14: a running attempt's stream is read for its model's first answer at most
#: this often, this many bytes a look, holding at most this much of one line.
ANSWER_READ_INTERVAL_S = 1.0
ANSWER_READ_CHUNK = 256 * 1024
ANSWER_LINE_MAX = 4 * 1024 * 1024


def _skipped(paths: list[str]) -> dict:
    """C-13.1: what the evidence records of the paths a snapshot left out: how
    many, and the first `SALVAGE_SKIPPED_SHOWN`."""
    return {"count": len(paths), "paths": paths[:SALVAGE_SKIPPED_SHOWN]}


def _gone(path: str) -> bool:
    """D-SALV-MISSING1: is there nothing at `path`? Only an absence the file system
    reports (no such entry, or a parent that is not a directory); a path that cannot be
    looked at is not gone, and its salvage fails as git says."""
    try:
        os.lstat(path)
    except (FileNotFoundError, NotADirectoryError):
        return True
    except (OSError, ValueError, TypeError):
        return False
    return False


def _left_out(skipped: dict) -> str:
    """C-13.1: `_skipped`'s record as a notice names it."""
    count, paths = skipped["count"], skipped["paths"]
    shown = ", ".join(f"'{path}'" for path in paths) + (", ..." if count > len(paths) else "")
    return f"{count} nested repositor{'y' if count == 1 else 'ies'} with no commit, kept only in the worktree: {shown}"


def _retired_field(retired: set[str] | None) -> dict:
    """C-15.10: a `wait` answer's `retired`, the resolved jobs retention retired
    during the poll, sorted; nothing when there are none."""
    return {"retired": sorted(retired)} if retired else {}


def _last_provider_attempt(previous: list[dict]) -> dict | None:
    """C-4.5: recovering a confirmed unused reservation did not spend a transient retry."""
    return next((a for a in reversed(previous) if not_counted(a) != "reserved-no-launch"), None)


def _capacity_steer_of(evidence_json: str | None) -> dict | None:
    """C-9.5: the capacity steer an attempt's evidence records (`Daemon._finalize`), or None.
    `_retry_pin` asks on every pass, so evidence that cannot hold one is not parsed."""
    if not isinstance(evidence_json, str) or '"capacity_steer"' not in evidence_json:
        return None
    steer = _evidence_key(evidence_json, "capacity_steer")
    return (steer if isinstance(steer, dict) and isinstance(steer.get("model_id"), str)
            and isinstance(steer.get("until"), str) else None)


def _evidence_key(evidence_json: str | None, key: str) -> Any:
    """`key` of an attempt's evidence, or None when there is none or it does not parse."""
    return (attempt_evidence(evidence_json) or {}).get(key)


#: C-12.10: every allocation record, released or not: each attempt's evidence
#: and each probe's newest record.
TMPDIR_RECORDS = (
    "SELECT json_extract(evidence_json,'$.tmpdir') AS tmpdir FROM attempts "
    "WHERE json_valid(evidence_json) AND json_type(evidence_json,'$.tmpdir')='object' "
    "UNION ALL SELECT json_extract(data_json,'$.tmpdir') FROM events WHERE event_id IN ("
    "SELECT MAX(event_id) FROM events WHERE kind='probe.state' AND json_valid(data_json) "
    "GROUP BY json_extract(data_json,'$.holder')) AND json_type(data_json,'$.tmpdir')='object'")


def _contained_empty(record: dict) -> bool:
    """A probe whose containment census was verified empty: nothing of it can
    still be running, and nothing starts again under its holder."""
    containment = record.get("containment")
    return (isinstance(containment, dict) and containment.get("live_pids") == []
            and containment.get("unverifiable") is False)


def _epoch(stamp: str | None) -> float | None:
    """`stamp` (as `utcnow` writes one) in epoch seconds, or None when it does not parse."""
    try:
        return datetime.fromisoformat(str(stamp).replace("Z", "+00:00")).timestamp()
    except (TypeError, ValueError):
        return None


def _held_event(data_json: str | None) -> dict | None:
    """C-13.1: a `salvage.baseline_held` event's data as `_pin_baseline` writes it, else
    None: a ref that is one line of valid UTF-8 (`path_text`), a commit in hex, a seq
    that is a number, and `skipped`, when there is one, as `_skipped` makes it from
    `path_text` paths. A notice is written from it inside the transaction that cancels
    or fails a job, so an event that is anything else is left out, never a reason that
    transaction cannot commit: a `skipped` that was not checked raised out of `kill`, and
    so would a commit holding a lone surrogate, at its `encode()` (review of the P2 fix)."""
    try:
        data = json.loads(data_json or "")
    except (TypeError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    ref, commit, seq, skipped = data.get("ref"), data.get("commit"), data.get("seq"), data.get("skipped", {})
    text = lambda value: isinstance(value, str) and value == path_text(value)   # noqa: E731
    if not (text(ref) and ref and isinstance(commit, str) and len(commit) in (40, 64)
            and not commit.strip("0123456789abcdef") and type(seq) is int):
        return None
    if skipped != {} and not (isinstance(skipped, dict) and set(skipped) == {"count", "paths"}
                              and type(skipped["count"]) is int and isinstance(skipped["paths"], list)
                              and all(text(path) for path in skipped["paths"])):
        return None
    return data


#: C-6.12: what evaluating one job's route may raise without ending the pass
#: (`PolicyError` is a ValueError), whether from the job's own fields, a policy
#: that `load_policy` does not fully validate (a `reserve` that is not a mapping
#: raises AttributeError in `evaluate`), or a defect; one in the shared capacity
#: view or policy puts every evaluated job on a route wait, visibly, instead of
#: ending the pass. A store error (sqlite3, OSError) is not here: it is the
#: pass's, and C-5.10 retries it.
ROUTE_ERRORS = (ValueError, KeyError, TypeError, AttributeError, IndexError)
#: C-6.12: a route that could not be evaluated is looked at again this long
#: after, doubling per consecutive failure to the ceiling, as C-6.8's are.
ROUTE_RETRY_BASE_S = 5
ROUTE_RETRY_CEILING_S = 300
#: C-23.26: how old a delivered service notice is before retention prunes it.
SERVICE_NOTICE_RETENTION_S = 14 * 86400
#: C-15.3's delivery ladder, lowest first. The session hooks surface `pending`
#: and `offered` rows; `surfaced` and `acknowledged` have reached the session.
NOTICE_LADDER = ("pending", "offered", "surfaced", "acknowledged")


class _RouteMoved(Exception):
    """C-6.3: the reserving transaction's check refused its early decision, or raised; raised to roll it back."""

    def __init__(self, why: str, judged: int, *, error: BaseException | None = None):
        super().__init__(why)
        self.why = why if why in ("old", "error") else "moved"
        self.judged, self.error = judged, error


class _ProbeLaneBusy(Exception):
    """C-11.4: the lane chosen for a probe cannot be probed now (its slot is held, it
    changed hands or became the desktop's, its credential latched); raised inside the
    probe's reservation, which then holds nothing, so the job may look at another lane."""


class _Stopping(threading.Event):
    """Order shutdown with reservation commits and the probe permission byte."""

    def __init__(self):
        super().__init__()
        self.commit_lock = threading.RLock()

    def set(self) -> None:
        with self.commit_lock:
            super().set()


class _AdmissionStopped(Exception):
    """C-5.8a: roll back a placement interrupted during reservation checks."""


class _WorkspaceNeeded(Exception):
    """C-6.20: placement passed; roll back before preparing a fresh tree off the lock."""


class Unroutable(Exception):
    """C-6.12: evaluating this job's route raised `cause`; the pass settles the job and goes on."""

    def __init__(self, cause: BaseException):
        super().__init__(f"{type(cause).__name__}: {cause}")
        self.cause = cause

#: The sessions kit's durable facts, as `events` kinds (C-23.33, C-23.35). They
#: are events rather than a table because each is an append-only record of one
#: operator or worker decision, and the latest row for a session is the answer.
NUDGE_EVENT = "session.nudged"
REVIVE_EVENT = "session.revived"
RETIRE_EVENT = "session.retired"
UNRETIRE_EVENT = "session.unretired"

#: `store.transaction` writes its own audit event under the kind it is given,
#: and `_session_events` reads the NEWEST row of each kind. Naming the audit
#: event after the record would therefore shadow the record with a summary that
#: carries no dedupe key — so the two are deliberately different kinds.
def audit_kind(event: str) -> str:
    return event.rsplit(".", 1)[0] + ".recorded"

#: C-23.55: one live revive per session. The key is session-scoped, not
#: caller-scoped, and its holder is the revive job id so every existing
#: holder-keyed release site frees it. It is the only lease in the `session:`
#: namespace: C-6.5 tells a session's instances apart at submit and leases the
#: worktree, not the session. Alias-aware lookup also checks older raw UUID rows.
def revive_lease_key(session_id: str) -> str:
    return f"session:{canonical_native(session_id)}:revive"


def native_session_lease_key(lane_id: str, session_id: str) -> str:
    """A read-only continuation still writes its provider's native transcript."""
    return f"native-session:{lane_id}:{canonical_native(session_id)}"


def _resume_pin(policy: dict, recorded: Any, model_id: str, *, revive: bool = False) -> str:
    """C-12.4: an effort hint cannot change identity. Only revives may follow retirement."""
    short = model_by_id(policy, model_id, hint=recorded)
    if short is None and revive and isinstance(model_id, str):
        short = policy.get("retired", {}).get(model_id)
    if short is None:
        details = {"model": model_id}
        message, fix = refusals.render("resume-identity-mismatch", details)
        raise AdapterError(message, fix=fix, reason="resume-identity-mismatch", details=details)
    return short


def _pinned_model(policy: dict, pin: str, resume: dict | None = None, *, recorded: bool = False) -> str:
    """Resolve the exact pin for both submit and a prospective why (C-17.2).

    `recorded` marks the model ID a revived session stored: it outranks a retired
    alias spelled the same and may match a resume-only entry (C-11.11).
    """
    try:
        model = continuation_model(policy, pin) if recorded else resolve_model(policy, pin)
    except PolicyError:
        pass
    else:
        if resume is None or policy["models"][model]["id"] == resume["model_id"]:
            return model
    choices = {name: policy["models"][name]["id"] for name in fresh_models(policy)}
    details = {"pin": pin, "models": choices, refusals.RESUME_PIN: resume is not None}
    message, fix = refusals.render("unknown-pinned-model", details)
    raise AdapterError(message, code=7, fix=fix, reason="unknown-pinned-model", details=details)


def imported_external(attempt: dict) -> bool:
    """docs/migration.md principle 3: this attempt belongs to a v1 run, not to v2.

    A v1 run still running at import time is recorded as a live attempt carrying
    `imported_external` (subfleet/importer.py), and "v2 never adopts, kills, or
    finalizes it". Recovery therefore skips it: without this the first control
    tick would contain, kill or lose a run v1 is still executing.
    Unreadable ownership is retried by the control loop, never cached as native.
    """
    raw = attempt.get("evidence_json")
    try:
        evidence = json.loads(raw or "{}")
    except (TypeError, ValueError):
        # A reservation with unreadable JSON has no launch and is charged by
        # _unlaunched. Imported live runs are already running.
        if attempt.get("state") == "reserved":
            return False
        raise
    if not isinstance(evidence, dict):
        raise ValueError("attempt ownership requires an evidence object")
    return bool(evidence.get("imported_external"))


LIVE = ("reserved", "starting", "running", "finalizing")
WRITE_PREAMBLE = (
    "<!-- subfleet:write -->\n"
    "Work only in the assigned workspace. Preserve existing changes. "
    "Commit each coherent step on the assigned branch; never rewrite history "
    "or push to main or master. Leave a concise report of changes and tests.\n\n"
)
#: What only a writable review is told (#221 review r1b, P3-8): a read-only or
#: isolated review cannot write scratch in its workspace, and a read-only one
#: may have no shell at all (C-12.4), so it never hears it (A1 review r1, P2).
REVIEW_WRITABLE = "You may run tests and write scratch files in your own workspace. "
#: Every `--task review` job's format and level definitions (C-12.11): this
#: text for a writable review, REVIEW_PREAMBLE_READ_ONLY for any other. A gate
#: round gets neither: its peer prompt asks for sentinel JSON alone (C-23.9).
#: The verdict is the deliverable (C-12.4).
REVIEW_PREAMBLE = (
    "<!-- subfleet:review -->\n"
    + REVIEW_WRITABLE + "Do not commit, push or publish.\n"
    "First answer line: exactly VERDICT: APPROVE or VERDICT: REQUEST_CHANGES.\n"
    "Each finding: own line starting P0:, P1:, P2: or P3:, one-line summary; detail below.\n"
    "No findings: FINDINGS: none immediately after the verdict.\n"
    "P0: harm that is live now or would be on merge (a leak, lost data, a guard that stops guarding).\n"
    "P1: the change does something wrong (a wrong result, a false claim, a regression, a security hole).\n"
    "P2: right today but fragile or incomplete (a missing test, an edge case nothing reaches yet, "
    "wording that could mislead a reader of the repo).\n"
    "P3: style and nits.\n"
    "This format holds whatever the brief below asks.\n\n"
)
REVIEW_PREAMBLE_READ_ONLY = REVIEW_PREAMBLE.replace(REVIEW_WRITABLE, "", 1)
#: What a writable job that is not in place is told about where it works
#: (C-6.6, C-13.1). Without it a brief's absolute paths lead a writer back into
#: the caller's checkout, which the job must never touch (review of d261). An
#: ignored file a brief names is never in the worktree, so the note says where
#: it may be read (#221 review r2, P3-9).
WORKSPACE_NOTE = (
    "Your workspace is {worktree}: a detached checkout of {top} at commit {head}, made "
    "for this job. It holds only what is committed there, none of the caller's uncommitted, "
    "untracked or ignored files (dependencies such as .venv or node_modules may need "
    "installing). The checkout at {top} is the caller's: where the task names a path in it, "
    "use the same relative path in your workspace, and never write under {top}. An ignored file "
    "the task names (one under .diag/, say) is not in your workspace: you may read it in the "
    "caller's checkout at the same relative path.{place} When the job ends, Subfleet keeps what "
    "you changed here as a git ref under refs/subfleet-salvage/ in that repository.\n\n"
)
#: D-REVIEW-CWD1 (C-6.7, C-23.2): what an isolated review that is not a gate round
#: is told about where the files under review are. A Codex review gets no other
#: pointer to its root (a Claude one also gets `--add-dir`). Job
#: 20261208-133116-review, told nothing, hunted for its files with six
#: `rg --files --hidden` at once over the home and other roots.
REVIEW_ROOT_NOTE = (
    "Your review root is {root}: the files under review are there, and you start in {cwd}. "
    "Read and search only inside the review root and the paths the task names; never search /, "
    "a home folder or any folder above the review root. If a file the task names is not there, "
    "say so in your answer instead of searching for it.\n\n"
)


def note_path(path):
    """A folder as `REVIEW_ROOT_NOTE` names it: on one line (`folders.one_line`), so no
    newline or other line separator in a name ends the note's sentence."""
    return folders.one_line(path)


#: D-SH1 round 6: a policy review's worktree with the caller's uncommitted copy (`uncommitted`).
WORKSPACE_NOTE_UNCOMMITTED = (
    "Your workspace is {worktree}: a detached checkout of {top} at commit {head}, made "
    "for this job, plus the caller's uncommitted changes and untracked files as of submit "
    "({files} files), copied in; it holds none of the caller's ignored files (dependencies "
    "such as .venv or node_modules may need installing). The checkout at {top} is the "
    "caller's: where the task names a path in it, use the same relative path in your "
    "workspace, and never write under {top}. An ignored file the task names (one under .diag/, "
    "say) is not in your workspace: you may read it in the caller's checkout at the same "
    "relative path.{place} When the job ends, Subfleet keeps what you changed here as a git ref "
    "under refs/subfleet-salvage/ in that repository.\n\n"
)
#: The caller ran the job from a directory below the repository's top (review B-4).
WORKSPACE_PLACE = (" The caller ran this job from {top}/{prefix}: a path the task gives relative to "
                   "that directory is relative to {worktree}/{prefix} here, so work from there.")
WORKSPACE_PLACE_UNCOMMITTED = (" The caller ran this job from {top}/{prefix}, which commit {head} does not "
                               "hold, so your workspace has no {prefix}: create what the task needs there, "
                               "under {worktree}.")
#: Git could not say whether the commit holds the caller's directory.
WORKSPACE_PLACE_UNCHECKED = (" The caller ran this job from {top}/{prefix}: a path the task gives relative to "
                             "that directory is relative to {worktree}/{prefix} here (if commit {head} does not "
                             "hold it, you start at {worktree}; create it there).")
HEADLESS_PREAMBLE = (
    HEADLESS_MARKER + "\nThis is a delegated, headless job. Complete the task "
    "autonomously, preserve the caller's work, and return a final deliverable.\n\n"
)

#: C-5.10, C-5.11: a worker skipped a turn pass, inspection or census, even
#: if it completed other work. `_schedule` counts it as neither a success, which
#: would clear the key's failure count, nor a failure. `_retention` returns it for a delete
#: step it took while the hourly pass was due (C-8.7, d3085), and `_wake_callers`
#: returns it when its scan gate is closed.
DEFERRED = object()


def worker_retry_delay(failures: int) -> float:
    """C-5.10: seconds before a worker that has raised `failures` times in a row is tried again."""
    return min(WORKER_RETRY_CEILING_S, WORKER_RETRY_BASE_S * 2 ** min(max(failures, 1) - 1, 16))


#: C-5.10: the first failure of a paced streak, then the 33rd, 65th, ...
WORKER_CAUSE_EVERY = 32
#: C-5.10: distinct causes remembered before starting again.
TRACED_CAUSES_MAX = 256


#: `type`'s own `__qualname__`, read past any metaclass's attribute hooks.
_TYPE_QUALNAME = type.__dict__["__qualname__"]


def _plain(value: object) -> str | int | None:
    """`value` as an exact str or int (None for anything else), so a signature
    hashes and compares without running a subclass's methods."""
    if isinstance(value, str):
        return str.__str__(value)
    if isinstance(value, int):
        return int.__index__(value)
    return None


def _frame_location(tb) -> tuple:
    code = tb.tb_frame.f_code
    return (_plain(code.co_filename), _plain(tb.tb_lineno), _plain(code.co_name))


def raise_signature(exc: BaseException) -> tuple:
    """C-5.10: exception types and raise locations, independent of their words.

    Each link of the chain is its type's qualified name and two frames of its
    traceback: the innermost, where it was first raised, and the outermost, where
    the handler caught it. Raising the same object again adds frames between them
    and keeps both, so a stored failure re-raised each tick keeps one signature.
    Read no source files or exception messages, and no attribute a metaclass or an
    exception subclass can hook; every part is an exact str, int or None, so the
    signature hashes without running a subclass's code. Cyclic chains terminate
    and unreadable exception metadata has a fixed fallback: this runs inside the
    control loop's exception handler, which another raise would leave.
    """
    try:
        links, seen, link = [], set(), exc
        while link is not None and id(link) not in seen:
            seen.add(id(link))
            # Read stored metadata, bypassing exception subclasses' hooks: a
            # hostile __traceback__ must not merge distinct raise locations.
            tb = BaseException.__traceback__.__get__(link)
            outer = inner = None
            if tb is not None:
                outer = _frame_location(tb)
                while tb.tb_next is not None:
                    tb = tb.tb_next
                inner = _frame_location(tb)
            links.append((_plain(_TYPE_QUALNAME.__get__(type(link))), inner, outer))
            cause = BaseException.__cause__.__get__(link)
            link = (cause if cause is not None else None
                    if BaseException.__suppress_context__.__get__(link)
                    else BaseException.__context__.__get__(link))
        return tuple(links)
    except Exception:                       # noqa: BLE001 - never render a failed signature
        return (("exception", None, None),)


def failure_class(exc: BaseException) -> str:
    """C-5.10: an exception's class name for a failure's summary line, read past any
    metaclass hook, as an exact str; `Exception` where it cannot be read."""
    try:
        name = type.__dict__["__name__"].__get__(type(exc))
        return str.__str__(name) if isinstance(name, str) else "Exception"
    except Exception:                       # noqa: BLE001 - the summary line never raises
        return "Exception"


def utcnow() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def utcnow_ms() -> str:
    """The conversation store's clock format (milliseconds), for C-26.14's turn windows."""
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def after(seconds: float) -> str:
    return (datetime.now(timezone.utc) + timedelta(seconds=seconds)).isoformat(
        timespec="seconds").replace("+00:00", "Z")


def _gives_back(hold: dict) -> bool:
    """C-6.20: whether a detached pass's hold lets a job that never ran give back its tree:
    the door's disk hold (C-6.17), or no lane taking it now (`unprepared`)."""
    return hold.get("reason") == "disk" or bool(hold.get("unprepared"))


def _unrun_scope(job: dict) -> bool:
    """C-6.20: whether a job's own columns put it in `UNRUN_TREES`: a writable job that runs in
    a tree admission cuts for it, which no recorded worktree, push or turn (in place) does."""
    return (job["sandbox"] == "workspace-write" and not job["in_place"] and job["worktree"] is None
            and job["push_branch"] is None and job["kind"] != "turn")


def _later(stamp: str, seconds: float) -> str:
    """`stamp` plus `seconds`, retaining fractional precision (C-11.8, C-9.5)."""
    return (datetime.fromisoformat(stamp.replace("Z", "+00:00")) + timedelta(seconds=seconds)).isoformat().replace("+00:00", "Z")


def _earlier(stamp: str, other: str) -> bool:
    """Whether instant `stamp` is strictly before instant `other`, read as instants, not
    as text (a fractional second sorts after `Z` as text) (C-11.10)."""
    return (datetime.fromisoformat(stamp.replace("Z", "+00:00"))
            < datetime.fromisoformat(other.replace("Z", "+00:00")))


def _event_json(data: dict[str, Any]) -> str:
    """An event's `data_json` as `Store.transaction` writes one."""
    return json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _seconds_between(earlier: str, later: str) -> float:
    return (datetime.fromisoformat(later.replace("Z", "+00:00"))
            - datetime.fromisoformat(earlier.replace("Z", "+00:00"))).total_seconds()


def age(timestamp: str | None) -> float:
    if timestamp is None:
        return 0.0
    return (datetime.now(timezone.utc) - datetime.fromisoformat(timestamp.replace("Z", "+00:00"))).total_seconds()


def abandoned_receipt(receipt: Any) -> bool:
    """D-QUAR-START1 (b): an exit receipt the guardian wrote on finding the daemon's
    abandon (`guardian.abandoned`): it spawned nothing, so the attempt is unlaunched."""
    return isinstance(receipt, dict) and bool(receipt.get("abandoned"))


def abandoned_detail(receipt: Any, default: str = "starting-no-receipt") -> str:
    """The detail an abandoned attempt ends with: the marker's reason, as its receipt keeps it."""
    found = receipt.get("abandoned") if isinstance(receipt, dict) else None
    reason = found.get("reason") if isinstance(found, dict) else None
    return reason if isinstance(reason, str) and reason else default


def caller_attribution(args: Any) -> dict[str, Any]:
    """C-6.5, C-6.23: the caller record a submission adds to `job.submitted`."""
    kind, family = getattr(args, "caller_session_kind", None), getattr(args, "caller_family", None)
    record: dict[str, Any] = {}
    if kind:
        record["caller_session_kind"] = kind
    if kind and family and kind != family:
        record["caller_family_disagreement"] = {"declared": family, "session_kind": kind,
                                                "writer_check": "applied"}
    if getattr(args, "allow_same_family", False):
        record["same_family_consent"] = {"session": getattr(args, "caller_session", None),
                                         "session_kind": kind}
    return record


def codex_writer_exempt(job: dict[str, Any]) -> bool:
    """C-6.5: skip the writer-instance comparison only for a Codex thread id.

    The kind of session id the submission carried decides; a declared family
    that contradicts it, or no kind at all (an older client), keeps the check.
    """
    return job.get("caller_session_kind") == "codex" and job.get("caller_family") in (None, "codex")


def json_bytes(value: Any) -> bytes:
    return (json.dumps(value, sort_keys=True, ensure_ascii=False) + "\n").encode()


def _text(path: Path) -> str:
    """A probe's output as `read_text` gives it (universal newlines), only as a
    regular file (never waiting in open())."""
    return read_regular(path).decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")

class DaemonUnavailable(RuntimeError):
    code = 69


def _outside(prefix: str) -> bool:
    """Whether a relative path leaves its directory: `..` or `../x`, never a name
    that merely starts with dots (`..data`, review of 5aa2718), nor an absolute one."""
    return prefix == os.pardir or prefix.startswith(os.pardir + os.sep) or os.path.isabs(prefix)


def _resolve_output_path(path: str | Path) -> Path:
    """Resolve POSIX components, allowing missing names but at most 40 links.

    Expand each link relative to its own directory before consuming '..'.
    Missing prefixes leave their suffix lexical until '..' reaches an existing
    directory again. Unlike non-strict pathlib resolution, never suppress ELOOP.
    """
    spelling = os.fspath(path)
    pending = spelling.split(os.sep)[::-1]
    resolved = os.sep if spelling.startswith(os.sep) else os.getcwd()
    hops = 0
    while pending:
        name = pending.pop()
        if not name or name == os.curdir:
            continue
        if name == os.pardir:
            resolved = os.path.dirname(resolved) or os.sep
            continue
        candidate = os.path.join(resolved, name)
        try:
            mode = os.lstat(candidate).st_mode
            if not stat.S_ISLNK(mode):
                if pending and not stat.S_ISDIR(mode):
                    raise NotADirectoryError(errno.ENOTDIR, os.strerror(errno.ENOTDIR), candidate)
                resolved = candidate
                continue
            hops += 1
            if hops > 40:
                raise OSError(errno.ELOOP, os.strerror(errno.ELOOP), candidate)
            target = os.readlink(candidate)
        except FileNotFoundError:
            resolved = candidate
            continue
        if os.path.isabs(target):
            resolved = os.sep
        pending.extend(target.split(os.sep)[::-1])
    return Path(resolved)


def _written_by_policy(exc: AdapterError, task: str | None) -> AdapterError:
    """d261: a writer's refusal of a job the caller did not ask to write: say who
    did, and the way out."""
    return AdapterError(f"{exc} ({task or 'these'} jobs write by policy)", code=exc.code,
                        fix=(exc.fix + "; or " if exc.fix else "") + "pass -s read-only",
                        reason=exc.reason, details=refusals.by_policy(exc.details, task))


def _git_prefix(workdir: str, cap: float) -> str | None:
    """Where `workdir` is in its repository as git spells it (`pkg/sub`; `.` at the
    top), which is how a worktree cut from it spells it. Git resolves a directory
    named in another case, in decomposed Unicode or through the
    `/System/Volumes/Data` firmlink to its committed name; `os.path.relpath` of
    the caller's spelling does not (review, 2026-09-25). None when git cannot say."""
    try:
        shown = subprocess.run(["git", "-C", workdir, "rev-parse", "--show-prefix"], capture_output=True,
                               env=_git_env(None), timeout=cap)
    except (OSError, subprocess.SubprocessError):
        return None
    if shown.returncode:
        return None
    return os.fsdecode(shown.stdout.rstrip(b"\n")).rstrip("/") or "."


def _commit_holds_dir(top: str, commit: str, prefix: str, cap: float) -> bool | None:
    """Whether `commit` holds the directory `prefix` (relative to `top`), so a
    worktree cut at it will: None when git cannot say. Under salvage's environment
    (`_git_env`): `--literal-pathspecs` with `GIT_GLOB_PATHSPECS` set is a fatal
    error. This helper selects its environment independently of how the daemon
    started (C-12.3/4, D-ENV1)."""
    try:
        found = subprocess.run(["git", "--literal-pathspecs", "-C", top, "ls-tree", "-d", "-z", commit, "--", prefix],
                               capture_output=True, env=_git_env(None), timeout=cap)
    except (OSError, subprocess.SubprocessError):
        return None
    if found.returncode:
        return None
    entries = [entry.split(b"\t", 1) for entry in found.stdout.split(b"\0") if b"\t" in entry]
    return any(meta.split()[1:2] == [b"tree"] and path == os.fsencode(prefix) for meta, path in entries)


def _released_on_failure(init: Callable[..., None]) -> Callable[..., None]:
    """Run `__init__`; if it raises, give back what it had acquired, then re-raise.

    `main` exits when construction fails, but an embedded daemon (the tests)
    would otherwise keep `daemon.log`'s descriptor, its handler on a logger
    whose `id()`-based name a later daemon may reuse, the store and the lock.
    """
    @functools.wraps(init)
    def wrapper(self, *args, **kwargs):
        try:
            init(self, *args, **kwargs)
        except BaseException:
            self._release_partial_init()
            raise
    return wrapper


class Daemon:
    # Optional hooks also exist on test cores assembled without __init__.
    crash_hook: Callable[[str, str, str | None], None] | None = None
    publish_hook: Callable[[str, Path], None] | None = None

    #: C-6.17: the last latch written to the store (`_save_disk_latch`).
    _disk_saved_hold = False
    _disk_saved_source = "policy"
    #: D-ENV2 (review r1 of #248, P3-1): the harness hooks of the lanes.json rows
    #: startup ignored, withheld from every launch (`_open_lanes`); none before it.
    _ignored_hooks: frozenset[str] = frozenset()
    # Paired with the first read in a queued QoS preview.
    _pending_version = 0
    #: C-8.7 (d3085): the last retention pass left retention due, so the
    #: operator's delete path is owed one step before the next pass.
    _retention_delete_owed = False

    @property
    def _disk(self) -> disk.DiskAdmission:
        """C-6.17's state. `__init__` builds it from policy and the store. A Daemon
        assembled without `__init__` (unit tests build one by hand) gets a disabled
        one on first use, so admission behaves there exactly as it did before the
        rule existed; a pass that reads an enabling policy still turns it on."""
        state = self.__dict__.get("_disk_state")
        if state is None:
            state = self.__dict__["_disk_state"] = disk.DiskAdmission(Path(self.__dict__.get("root", ".")))
        return state

    @_disk.setter
    def _disk(self, state: disk.DiskAdmission) -> None:
        self.__dict__["_disk_state"] = state

    @property
    def _ramp(self) -> ramp.PlacementRamp:
        """C-6.18: lazy state also supports daemons assembled without __init__."""
        state = self.__dict__.get("_ramp_state")
        if state is None:
            state = self.__dict__["_ramp_state"] = ramp.PlacementRamp()
        return state

    @_ramp.setter
    def _ramp(self, state: ramp.PlacementRamp) -> None:
        self.__dict__["_ramp_state"] = state

    @_released_on_failure
    def __init__(self, state_root: str | Path, *, tick_s: float = .05,
                 start_grace_s: float = START_GRACE_S, term_grace_s: float = TERM_GRACE_S,
                 kill_settle_s: float = KILL_SETTLE_S, exit_settle_s: float = EXIT_SETTLE_S,
                 start_grace_max_s: float = START_GRACE_MAX_S,
                 inspect_interval_s: float = INSPECT_INTERVAL_S,
                 guardian_start_delay_s: float = 0,
                 stop_grace_s: float = STOP_GRACE_S,
                 crash_hook: Callable[[str, str, str | None], None] | None = None,
                 publish_hook: Callable[[str, Path], None] | None = None,
                 desktop_prober: Callable[[], Any] | None = None,
                 max_connections: int | None = None,
                 connection_idle_s: float = descriptors.CONNECTION_IDLE_S):
        self.root = Path(state_root).expanduser().resolve()
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(self.root, 0o700)
        self.tick_s, self.start_grace_s, self.term_grace_s = tick_s, start_grace_s, term_grace_s
        self.start_grace_max_s = start_grace_max_s        # D-QUAR-START1 (a), C-4.2
        self.kill_settle_s, self.exit_settle_s = kill_settle_s, exit_settle_s
        self.inspect_interval_s = inspect_interval_s
        # C-5.9: attempt id -> when a post-receipt census first found the table
        # still draining; the exit settle window is measured from there.
        self._exit_settle: dict[str, float] = {}
        self._cwd_settle: dict[str, float] = {}
        self._cwd_recheck_next: dict[str, float] = {}
        self._counted_tables: dict[str, procs.ProcessTable] = {}
        # C-5.12: monotonic sampling time of each attempt's last committed observation.
        # A restart forgets this pace, so its first fresh observation writes.
        self._last_observed_alive_write: dict[str, float] = {}
        # C-26.14: attempt id -> transient failures of its end snapshot so far.
        self._tree_failures: dict[str, int] = {}
        # C-13.1: attempt id -> transient failures of its salvage so far.
        self._salvage_failures: dict[str, int] = {}
        # C-4.3: attempt id -> interrupted checks of its recorded stream so far.
        self._stream_check_failures: dict[str, int] = {}
        self.guardian_start_delay_s = guardian_start_delay_s
        # C-5.8a: how long `watch_stop` lets a stopping process live, and what
        # `close()` calls first, on its own thread, to start that bound. Only
        # `main` sets it: a daemon built in a test process ends nothing.
        self.stop_grace_s = stop_grace_s
        self.on_stop: Callable[[], bool | None] | None = None
        self.crash_hook, self.publish_hook = crash_hook, publish_hook
        # C-12.4, #221 review r2 P3-7: publish-hook self-tests that denied, for
        # this daemon run, keyed by hook command and the hashes of its files.
        self._hook_self_tests: dict[tuple, bool] = {}
        # C-10.3: who asks the desktop app's own credential who it is. `None`
        # means the Claude adapter's keychain reader; a harness that must not
        # touch a real login passes its own, and one that returns nothing keeps
        # every recorded desktop flag exactly as it was.
        self.desktop_prober = desktop_prober
        self.stopping = _Stopping()
        self.changed = threading.Condition()
        self._submit_lock = threading.Lock()
        self._enroll_lock = threading.Lock()
        self._busy_lock = threading.Lock()
        self._busy: set[str] = set()
        self._launches: dict[str, Launch] = {}
        # Guardians this daemon started (`procs.spawn_disclaimed`), by attempt id.
        self._children: dict[str, procs.Spawned | subprocess.Popen] = {}
        self._unrooted_logged = False        # D-CEN1: said once that guardians start without a root
        self._disclaim_guardians = procs.guardian_disclaim_allowed()
        self._starting_deadlines: dict[str, float] = {}
        # Review r3 of #250, check 5: the starting attempts whose deadline began at this
        # daemon's first look, not at their launch (`_start_landed`). Read through
        # `__dict__`, as cores built without `__init__` (test fixtures) lack it.
        self._starting_first_look: set[str] = set()
        self._pending_launches: set[str] = set()
        # Only survivors can enter this set. Active rows bound their lifetime
        # in the count, even if a concurrent reader still sees an older snapshot.
        self._survivor_holds: set[str] = set()
        self._export_locks: dict[str, threading.Lock] = {}
        # C-5.12: attempt id -> when its processes are next inspected, and the
        # one process table those inspections share.
        self._inspect_next: dict[str, float] = {}
        # C-5.11: live attempts known to be this daemon's own. An attempt is
        # recorded `imported_external` when it is imported or never, so "not
        # imported" is read once; one that is imported is read again each tick,
        # because the importer clears the flag when it settles the run.
        self._native: set[str] = set()
        # Consecutive ticks on which an attempt's ownership could not be read.
        self._v1_unread: dict[str, int] = {}
        # C-5.11: attempts whose last inspection raised and has not yet been
        # repeated to its end; until it has, a pass that cannot inspect is DEFERRED.
        self._inspect_retry: set[str] = set()
        # The last table read (None if the read failed) and when it expires,
        # replaced whole; the lock is held while `ps` runs.
        self._table: tuple[procs.ProcessTable | None, float] = (None, 0.0)
        self._table_lock = threading.Lock()
        # C-6.8: job id -> consecutive transient workspace failures. In memory on
        # purpose: a restart forgives the count, and the events keep the record.
        self._workspace_deferrals: dict[str, int] = {}
        # F3: retain the group across admission passes until a verified empty census.
        # A restart loses this map; the marker is still checked (C-5.5).
        self._worktree_adds: dict[str, tuple[int, procs.ProcessIdentity | None]] = {}
        self._worktree_add_children: dict[str, subprocess.Popen] = {}
        self._reset_admission_state()
        # C-5.10: worker key -> consecutive failures, and the earliest next try.
        self._worker_failures: dict[str, int] = {}
        self._worker_retry_at: dict[str, float] = {}
        # C-5.10: control causes since the last completed iteration, and request
        # causes per operation for this daemon's lifetime. Requests run in pools.
        self._control_traced: set[tuple] = set()
        self._request_traced: set[tuple] = set()
        self._request_traced_lock = threading.Lock()
        self._last_maintenance = time.monotonic()
        self._retention_dormant_logged = False
        # d635: deferrals and measured sizes carried between retention passes.
        self._retention_state = RetentionState()
        # C-16.7: every client connection held, from `accept` until its last
        # reply has been written; what the cap counts, and what `close()` shuts.
        self._connections: set[socket.socket] = set()
        self._connection_lock = threading.Lock()
        # C-15.5: `wait` requests between dispatch and their answer being sent, so
        # `close` can let each answer before it shuts the connections down.
        self._waits_answering = 0
        self._waits_answered = threading.Condition()
        # C-16.7: the most client connections held at once is derived, at each
        # `accept`, from the open-file limit this process has then (main raises
        # it first) and the conversation turns running (`max_connections`); a
        # caller may pin it. How long one with nothing outstanding may stay
        # silent. Counts are for daemon.status.
        self._pinned_max_connections = None if max_connections is None else max(1, int(max_connections))
        self.connection_idle_s = connection_idle_s
        self._connection_counts = {"accepted": 0, "refused": 0, "idle_closed": 0,
                                   "abandoned": 0, "accept_failures": 0, "unscheduled": 0}
        self._closed = False
        self._socket: socket.socket | None = None
        self._lock_fd = os.open(self.root / "daemon.lock", os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(self._lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(self._lock_fd)
            raise DaemonUnavailable("another daemon holds daemon.lock") from None
        self._lock_finalizer = weakref.finalize(self, os.close, self._lock_fd)
        # C-8.5, review r4 P3-2: no live daemon can be using an intake now that
        # this startup owns daemon.lock. Remove crash leftovers before the
        # first admission pass or any worker or push thread can create one.
        host_push.clear_quarantine(self.root)
        try:
            ident = {"pid": os.getpid(), "boot_id": procs.boot_id(),
                     "proc_start": procs.proc_start(os.getpid()), "version": __version__}
            if not ident["proc_start"]:
                raise procs.InspectionError("daemon identity is absent")
        except BaseException:
            self._lock_finalizer()
            raise
        self._ident = ident
        self.log = logging.getLogger(f"subfleet.daemon.{id(self)}")
        # A daemon collected with its close cut short left its handler on this
        # logger, whose `id()`-based name this one now has: its lines would go to
        # that daemon's log too. Let it go (the stream stays open while
        # faulthandler or `_HELD_STREAMS` holds it; review of 65dcb6d, P3).
        for stale in list(self.log.handlers):
            self.log.removeHandler(stale)
        log_fd = os.open(self.root / "daemon.log", os.O_CREAT | os.O_APPEND | os.O_WRONLY, 0o600)
        # C-25.7: every line and traceback it writes is scrubbed here, whoever logged it.
        self._log_handler = daemon_log.ScrubbingStreamHandler(os.fdopen(log_fd, "a"))
        self.log.addHandler(self._log_handler)
        self.log.setLevel(logging.INFO)
        # C-3.6: the identity is written only now that SIGUSR1 has its handler, and
        # says so: `daemon stacks` signals only a daemon whose lock says
        # `stack_dumps`, never one that would die of the signal. A daemon saying so
        # is already one of `_ADVERTISED`, and stays until its lock stops saying so;
        # one that could not make the signal safe does not say so.
        advertise = self._enable_stack_dumps()
        # From here the lock may say `stack_dumps` (a write cut short may have said
        # it): only now can a failed rewrite keep this daemon in `_ADVERTISED`.
        self._dumps.may_advertise = advertise
        self._write_lock(stack_dumps=advertise)
        soft, hard = descriptors.open_file_limits()
        self.log.info("open-file limit %s (hard %s); up to %d client connections with no turn running, "
                      "idle ones closed after %g s",
                      descriptors.limit_for_display(soft) or "unlimited",
                      descriptors.limit_for_display(hard) or "unlimited",
                      self.max_connections, self.connection_idle_s)
        for directory in ("jobs", "lanes", "worktrees"):
            (self.root / directory).mkdir(mode=0o700, exist_ok=True)
        policy_path = self.root / "policy.json"
        if not policy_path.exists():
            atomic_publish(policy_path, Path(__file__).with_name("default_policy.json").read_bytes())
        self.policy = load_policy(policy_path)
        self.policy_digest = policy_hash(policy_path)
        self._admission_policy_seen = self.policy_digest
        # D-ENV1: every launch withholds the lanes' credential references, read
        # from the store at each launch; a lane gets only its own, resolved.
        self._provider_environment = ProviderEnvironment(self.policy, log=self.log,
                                                         references=self._withheld_references)
        # C-3.7: reads outside a transaction take a read connection, not the store lock.
        self.store = Store(self.root / "state.sqlite3", readers=READ_CONNECTIONS)
        self.store.watch_admission(self._wake_admission)
        # C-8.7 (d2660): the operator's delete path; its request and journals
        # are read back here, and it steps on the retention worker.
        self._retention_delete = retention_delete.DeletePath(self.store, self.root, log=self.log)
        self._attempt_temp = AttemptTemp(self.root, log=self.log)
        # C-12.10: holders whose census found members, with the state it was
        # taken in. No census is taken again until that state changes.
        self._tmpdir_held: dict[str, str] = {}
        self._tmpdir_busy: set[str] = set()
        self._tmpdir_guard = threading.Lock()
        self._tmpdir_sweeping = threading.Lock()
        self._start_machine_sampler()  # C-6.13: prime before detached admission can run
        self._disk = disk.DiskAdmission(self.root, recheck_latch=True)
        self._disk.settings = disk_settings(self.policy)
        if self._disk.settings["enabled"]:
            latch = self.store.one("SELECT data_json FROM events WHERE kind='admission.disk_latch' ORDER BY event_id DESC LIMIT 1")
            self._disk.holding = bool(latch and json.loads(latch["data_json"]).get("holding"))
            floor = self.store.one("SELECT data_json FROM events WHERE kind='admission.disk_floor' ORDER BY event_id DESC LIMIT 1")
            floor_info = json.loads(floor["data_json"]) if floor else {}
            self._disk_saved_source = floor_info.get("floor_source", "policy")
            if self._disk_saved_source != "policy":
                self._disk.floor_info = floor_info
        self._disk_saved_hold = self._disk.holding
        self._disk.rebuild(self._disk_rows() if self._disk.settings["enabled"] else (), utcnow())
        self._begin_ramp_pass()                     # status/restart see the ledger before the first pass
        self._pin_episodes = self._load_pin_episodes()          # C-11.8
        self._lane_answers, self._attempt_answers = self._load_answers()      # C-6.14
        # C-15.5: one reader answers every `wait`; its thread starts with the first.
        self.wait_hub = WaitHub(self.store, recheck_s=WAIT_RECHECK_S, on_error=lambda exc: self.log.warning(
            "wait hub: %s (its waiters read for themselves)", refusals.scrubbed_words(exc)))
        # D-ENV1: policy validation that needs the lanes, run before lanes.json
        # is seeded (review r4, P2-1). `_released_on_failure` gives back the rest.
        self._open_lanes(policy_path)
        # 13: retention's pass (d635) can hold one worker for minutes; the other
        # twelve are what attempts, admission and exports had before.
        self.workers = ThreadPoolExecutor(max_workers=13, thread_name_prefix="subfleet-io")
        # C-8.5 (review P3-5): every host push runs here, one at a time, so push jobs
        # finishing together queue on this thread rather than each holding a worker.
        self.pushes = ThreadPoolExecutor(max_workers=1, thread_name_prefix="subfleet-push")
        # Checkout construction shares the serialized push thread. Admission
        # only queues or consumes a result; it never waits for a build.
        self.requests = ThreadPoolExecutor(max_workers=16, thread_name_prefix="subfleet-api")
        self.lookups = ThreadPoolExecutor(max_workers=8, thread_name_prefix="subfleet-read")   # C-16.5
        # C-16.7: each connection the daemon holds has a reader thread of its own
        # (`_hold_connection`), so none waits for one; `close()` joins them.
        self._readers: set[threading.Thread] = set()
        # A `wait` holds its thread for up to WAIT_POLL_MAX_S on its hub event (C-15.5), so
        # there is one for every connection the daemon may hold (review of the
        # descriptor hotfix: at 16, a 17th wait queued until its client gave up).
        self.waiters = ThreadPoolExecutor(max_workers=descriptors.CONNECTIONS_CEILING,
                                          thread_name_prefix="subfleet-wait")
        # Milestone 9: desktop conversations (C-24 to C-30). Its own store and pools.
        from .conversations.service import ConversationService
        self.conversations = ConversationService(self)
        # C-3.6: a long hold of either store's lock or of the conversation store's
        # file-write guard (`conversation-files`, held across a write's fsyncs), or
        # a long wait for one, is written to daemon.log with the holder's stack.
        # Waiters report on their own; the thread that samples long holds starts
        # with serve_forever.
        self.lock_watch = LockWatch(lambda text: self.log.warning("%s", text))
        self.lock_watch.add(self.store._lock)
        self.lock_watch.add(self.conversations.store._lock)
        self.lock_watch.add(self.conversations.store._writes)
        self.lock_watch.watch_reads("store", self.store.read_holds)       # C-3.7
        # C-16.7: connections this daemon shut down after a reply failed part
        # way; their end of stream is not a client leaving.
        self._shut_down: set[socket.socket] = set()
        self._control_thread: threading.Thread | None = None
        from .timers import Timers
        self.timers = Timers(self.store, self.root, self.policy, turn=self._timer_turn, adapter_factory=self._adapter,
                             deliver=self._timer_notice, demand=self._reset_demand,
                             references=self._withheld_references)
        # C-23.16 (f): the policy is read once, here; say what it means for resets.
        resets = self.timers.actions.describe()
        self.log.info("reset credits: automatic redemption %s; no-reset marker %s",
                      "on (for a job waiting on the lane, or an expiring credit under C-23.16 (h); one at a time)" if resets["automatic"] else "off",
                      resets["inhibited_by"] or "absent")
        self.timers.desktop_in_use = self._desktop_in_use        # C-10.3: status.json as admission sees it
        self.timers.probe_record = self._probe_record            # C-18.1: the probe holding a lane, by name
        self._recovery_complete = threading.Event()
        # C-10.3: the desktop profile answer, at most one per reading window.
        self._desktop_cache: tuple[float, Any] = (0.0, _UNSET)

    def _release_partial_init(self) -> None:
        """Undo a construction that raised part way (see `_released_on_failure`).

        Each step runs on its own: one that fails must neither stop the rest nor
        replace the error that made construction fail.
        """
        def closing_log():
            if (handler := self.__dict__.get("_log_handler")) is not None:
                self.log.removeHandler(handler)
                # C-3.6: only a stream nothing may hold closes, whatever the step
                # below met or where the loop's swallowed exception landed (reviews
                # of 9a514a7 and 674b99b, P2: a flag defaulting to "may close").
                if self._may_close_log():
                    handler.stream.close()

        def no_stack_dumps():
            # C-3.6, as at a normal close (`_disable_stack_dumps`): `daemon.lock`
            # stops saying `stack_dumps` first, then SIGUSR1 is handed on; a lock
            # that cannot stop keeps the handler and its stream (review of
            # 3c8fe55, P0, and of 02c6320). The lock fd is still open here: its
            # finalizer runs last.
            if "_dumps_token" in self.__dict__:
                self._disable_stack_dumps()
        steps = [no_stack_dumps, closing_log]
        steps += [functools.partial(executor.shutdown, wait=False)
                  for executor in (self.__dict__.get(name)
                                   for name in ("workers", "pushes", "requests", "lookups", "waiters"))
                  if executor is not None]
        if (conversations := self.__dict__.get("conversations")) is not None:
            steps.append(conversations.close)           # its pools and its store
        if (wait_hub := self.__dict__.get("wait_hub")) is not None:
            steps.append(wait_hub.stop)
        if (store := self.__dict__.get("store")) is not None:
            steps.append(store.close)
        if (finalizer := self.__dict__.get("_lock_finalizer")) is not None:
            steps.append(finalizer)                    # closing the fd releases the flock
        for step in steps:
            with contextlib.suppress(Exception):
                step()

    def _reset_admission_state(self) -> None:
        """What admission remembers between passes; all of it in memory (C-6.10, C-6.11)."""
        self._push_workspaces: dict[str, Future] = {}
        self._push_workspace_store_errors: dict[str, sqlite3.Error] = {}
        self._push_workspace_store_failures: dict[str, int] = {}
        # time.monotonic() of each job's first completion-write failure (C-8.5's retry window)
        self._push_workspace_store_first_failure: dict[str, float] = {}
        self._push_unused_workspaces: set[str] = set()
        self._push_preparation_offered = False
        # C-6.14: what the daemon has seen of models answering. Lane id -> the epoch
        # seconds of the last answer on it, and attempt id -> when an attempt in
        # flight first answered (it is then no pilot): replaced whole under
        # `_answer_lock`, and seeded from the `lane.answered` events once the store
        # opens (`_load_answers`). Attempt id -> how far its stream has been read for
        # that answer. `_answer_news` says an answer came since the detached pass looked.
        self._answer_lock = threading.Lock()
        self._lane_answers: dict[str, float] = {}
        self._attempt_answers: dict[str, float] = {}
        self._answer_reads: dict[str, dict] = {}
        self._answer_news = False
        # D-ADMIT-IDLE1: only the detached worker rests. A wake during a pass
        # must survive that pass finishing, so it carries a generation as well
        # as clearing the deadline. No due-job clock is a wake.
        self._admission_pace_lock = threading.Lock()
        self._admission_wake_seq = 0
        self._admission_capacity_revision = 0
        self._admission_rest_until = 0.0
        self._admission_closure_due = float("inf")
        self._admission_policy_seen = None
        self._admission_thread = threading.local()
        # C-6.10: job id -> the verdict a capacity wait keeps reaching, and how
        # often. In memory as C-6.8's count is: a restart forgives the count and
        # costs one decision row per waiting job.
        self._capacity_waits: dict[str, dict] = {}
        # C-6.10: one coalesced news bit per eligible pending waiter. A door
        # hold may skip its capacity check after the pool acknowledges a census.
        # Consume only at that check; pending-job cleanup and restart forget it.
        self._capacity_news: dict[str, bool] = {}
        # C-11.10: bumped after each task hold or release commits, so a pass that
        # read the holds before it reads them again at its next job.
        self._task_hold_epoch = 0
        # C-6.12: job id -> its consecutive route evaluation failures and the last
        # one's error, replaced whole on each. In memory as C-6.8's count is.
        self._route_deferrals: dict[str, dict] = {}
        # C-4.5, C-6.9: job id -> (its last attempt id, whether the last due look
        # kept its transient retry on that attempt's lane). A pin that look let go
        # is not the job's demand while its clock runs; the next due look
        # evaluates the pair again, so a restart, which forgets this, changes nothing.
        self._retry_verdicts: dict[str, tuple[str, bool]] = {}
        # C-11.8: job id -> its pin episode: whether its pinned lane can never admit
        # it now (`open`), since when, when it fails, and whether its one notice
        # went. Loaded from the episode events once the store opens
        # (`_load_pin_episodes`), so a restart keeps the grace's clock and never
        # sends a second notice.
        self._pin_episodes: dict[str, dict] = {}
        # C-11.10, T6: a hold or release commits on the socket's thread and pauses or gives back
        # a pin grace in the store alone. The detached pass marks its jobs' open episodes stale
        # once a commit's epoch is new (`_pin_epoch`), and reads each again from the store
        # before it looks at that job (`_pin_stale`). Touched by the detached pass only.
        self._pin_epoch = 0
        self._pin_stale: set[str] = set()
        # C-6.10: the leases the last pass of each kind saw that no probe holds.
        # One that has gone since is capacity that came free.
        self._leases_seen: dict[str, frozenset[tuple[str, str]]] = {}
        # C-6.4a, C-6.10: quarantine can retain a provider slot after its lane
        # lease is gone. Each pool must notice that count freeing independently.
        self._provider_quarantines_seen: dict[str, frozenset[str]] = {}
        # C-6.10: each pool observes closure endings, lane enrollment/enabling
        # and policy changes even while its jobs' capacity clocks run.
        self._capacity_changes_seen: dict[str, tuple[frozenset, frozenset, str, int, dict | None]] = {}
        # A failed pass may have consumed census news before reaching every
        # waiter. Keep that news until a whole pass of this pool succeeds.
        self._capacity_change_retry: set[str] = set()
        # C-6.12, C-24.5: turn job id -> the error type its conversation check last
        # raised, so the log says so once per change rather than once a pass.
        self._turn_check_errors: dict[str, str] = {}
        # C-10.3: (monotonic time read, in use); `_desktop_use_lock` orders the
        # reads that record a change, so each change is one `desktop.in_use` event.
        self._desktop_use_recorded: bool | None = None
        self._desktop_use_lock = threading.Lock()
        # C-3.7: recording writes an event, so it has its own lock: a read op that
        # publishes a registry read never waits for a store writer behind it.
        self._desktop_record_lock = threading.Lock()
        # C-6.9, C-10.3: the last registry read (`_registry_read`): the instant it
        # began, and the rows and desktop answer it found; reused for a moment.
        self._registry: tuple[float, dict | None] = (0.0, None)
        # C-6.11: why the last pass did not place each job it left, and when
        # admission last placed anything. Replaced whole at the end of a pass:
        # C-26.9's turn pass and the detached pass each replace their own, and
        # `_holds` is the two together.
        self._holds: dict[str, dict] = {}
        self._holds_by_kind: dict[str, dict[str, dict]] = {"turn": {}, "detached": {}}
        # C-23.16 (a): what the pass of each kind now running has held so far
        # (the dict it fills, None between passes). `_reset_demand` reads a
        # job's hold here first, so a job this pass held at the door is no
        # demand from that moment, not only once the pass ends.
        self._pass_holds: dict[str, dict[str, dict] | None] = {"turn": None, "detached": None}
        self._note_error: str | None = None       # C-24.4: the last failure to note turn waits
        self._pass_seq = {"turn": 0, "detached": 0}   # passes begun, per kind, under their pass lock
        # C-26.9: one pass of each kind at a time; the two kinds' passes run side
        # by side (`_admit_turns` beside `_admit`), so a turn never waits for a
        # detached job's evaluation, workspace or probe. `_admission_lock` guards
        # what both write: the holds, `_admission` and the route counts.
        self._pass_locks = {"turn": threading.Lock(), "detached": threading.Lock()}
        self._admission_lock = threading.Lock()
        # C-6.20: a tree admission cut for a job that never ran is given back by one
        # sweep at a time (`_sweep_unrun_worktrees`), never while retention runs,
        # which may be retiring the same job (`_retention` holds this lock).
        # `_unrun_dirty`: something since the last sweep's read may have left one.
        self._unrun_lock = threading.Lock()
        self._unrun_dirty = False
        self._unrun_offered: frozenset[str] = frozenset()
        self._machine_guard = scheduler.MachineGuard()
        self._machine_sampler: machine.Sampler | None = None
        self._last_machine_sample_wall = 0.0
        # One pass at a time records what admission left (`_note_admission`),
        # with the placements every pass made since, counted as each is made, so
        # a long detached pass that is placing never reads as idle to the turn
        # pass's notes; the other pass does not wait.
        self._note_lock = threading.Lock()
        self._placed_unnoted = 0
        # Never held while another lock is taken: a reservation counts with
        # the store lock held (`_count_route`).
        self._route_count_lock = threading.Lock()
        # C-6.3: job id -> the last evaluation `_prepare_route` made for it and the
        # rows it rests on, taken by the reservation that follows.
        self._early_routes: dict[str, tuple[Any, dict]] = {}
        # C-6.9: the jobs of the detached pass under way that wait on an admission
        # probe (C-11.4), in its order: job id, the model the probe is of, the lanes
        # the job could run on. `scheduler.probe_turn` reads it; each detached pass
        # starts it again, so a job that has stopped waiting on a probe holds nobody.
        self._probe_line: list[tuple[str, str, frozenset[str] | None]] = []
        # C-6.11: job id -> the probe `_prepare_route` left it waiting on (`lane`,
        # `model`, and `behind` when an older job has the turn), taken by the pass.
        self._probe_notes: dict[str, dict] = {}
        # C-11.4: job id -> model -> the lanes whose probe for the job said nothing
        # this round (`_probe_choice`). In memory as C-6.10's records are; replaced
        # whole on each change.
        self._probe_misses: dict[str, dict[str, frozenset[str]]] = {}
        self._probe_directory_failures: set[str] = set()
        # A probe-free early look can end in a different wait (e.g. a
        # lease). Keep the provider deadline independent of that new clock.
        self._probe_backoffs: dict[str, dict] = {}
        # C-6.3: reservations whose early decision stood (`reused`) and those
        # whose check chose again from the lanes that changed (`rechosen`); the
        # evaluations made again off the lock after a check refused one, and why
        # (`moved`: the job's pin names another lane now, or an evaluation now
        # would raise, or what the check rests on is gone; `old`: a clock earlier
        # than its view's; `error`: the check raised); jobs left for the next pass
        # after ROUTE_TRIES; and the lanes checks judged again: for their rows,
        # their own clocks, or a cap that began or ended.
        self._route_evaluations = {"reused": 0, "rechosen": 0, "again": 0, "moved": 0, "old": 0, "error": 0,
                                   "deferred": 0, "rejudged": 0}
        self._admission: dict[str, Any] = {"pending": 0, "placed_at": None, "idle_since": None,
                                           "idle_since_at": None, "checked_at": None, "logged_at": None,
                                           "reasons": {}}

    # --- lanes: enroll, hold, release (C-10.2, C-9.6) --------------------------

    def _next_lane_id(self, provider: str) -> str:
        """C-1.3: `<provider>-<n>`, the next free n after every lane the store knows."""
        used = []
        for row in self.store.query("SELECT lane_id FROM lanes WHERE provider=?", (provider,)):
            prefix, _, number = row["lane_id"].rpartition("-")
            if prefix == provider and number.isdigit():
                used.append(int(number))
        return f"{provider}-{max(used, default=0) + 1}"

    def _append_lanes_json(self, lane: Lane) -> None:
        """Keep the seed file (`lanes.json`, C-2.2) in step so a rebuilt store gets the lane back."""
        row = {"lane_id": lane.lane_id, "provider": lane.provider, "account_key": lane.account_key,
               "credential_ref": lane.credential.ref, "credential_kind": lane.credential.kind,
               "credential_epoch": lane.credential.epoch, "home": lane.home, "desktop": lane.desktop,
               "enabled": lane.enabled, "identity": lane.identity, "label": lane.label}
        edit = lanes_transfer._v2_roster_edit(self.root, row, lane.owner.value)
        if edit.changed:
            lanes_transfer._publish(edit.path, edit.after)

    def _enroll_lane(self, a: protocol.LanesArgs) -> dict:
        with self._enroll_lock:
            return self._enroll_lane_locked(a)

    def _enroll_lane_locked(self, a: protocol.LanesArgs) -> dict:
        """`lanes enroll <credential>` (C-10.2): a Claude home directory (a config
        directory holding a `claude auth login`), a Codex home (holds `auth.json`),
        or a `claude-quota-<email>` keychain item. The adapter's enrol turn decides
        that the credential authenticates and names the account (C-1.4, C-10.6);
        the lane is stored, its enrol readings with it, and `lanes.json` follows.
        `owner` defaults to v2; an account v1 still dispatches on is enrolled `v1`
        or enrolled `v2` and held (`lanes hold`) until its transfer.
        """
        text = (a.credential or "").strip()
        if not text:
            raise protocol.ProtocolError("lanes enroll: name a credential (a home directory or a "
                                         "claude-quota-<email> keychain item)", Exit.INVALID_INPUT, reason="enroll-name")
        path = Path(text).expanduser()
        if path.is_dir():
            path = path.resolve()
            provider = "codex" if (path / "auth.json").is_file() else "claude"
            credential = Credential(provider, str(path), "home")
        elif text.startswith("claude-quota-"):
            credential = Credential("claude", text, "keychain-token")
        else:
            raise protocol.ProtocolError(
                f"lanes enroll: {text!r} is neither a home directory nor a claude-quota-<email> item",
                Exit.INVALID_INPUT, reason="enroll-credential")
        try:
            owner = LaneOwner(a.owner or "v2")
        except ValueError:
            raise protocol.ProtocolError("lanes enroll: owner must be v1 or v2", Exit.INVALID_INPUT, reason="enroll-owner") from None
        bindings = self.store.query("SELECT * FROM lanes WHERE credential_ref=? ORDER BY created_at,rowid", (credential.ref,))
        existing = bindings[-1] if bindings else None
        enrollment_holder = None
        if existing:
            if any(row['enabled'] for row in bindings):
                raise protocol.ProtocolError(
                    f"lanes enroll: {credential.ref} is already lane {existing['lane_id']}",
                    Exit.INVALID_INPUT, "subfleet lanes list", reason="enroll-bound",
                    details={"lane_id": existing['lane_id']})
            if existing['desktop'] or existing['owner'] != 'v2':
                raise protocol.ProtocolError('re-enrollment requires a non-desktop v2-owned lane', Exit.REFUSED, reason="reenroll-desktop")
            if a.owner is not None and a.owner != existing['owner']:
                raise protocol.ProtocolError('re-enrollment cannot change ownership; use lanes transfer', Exit.REFUSED, reason="reenroll-owner")
            owner = LaneOwner(existing['owner'])
            credential = dataclasses.replace(credential, epoch=max(row['credential_epoch'] for row in bindings) + 1)
            enrollment_holder = 'probe:timer:enroll:' + str(uuid4())
            self.timers.active_holders.add(enrollment_holder)
            try:
                with self.store.transaction('lane.reenroll-reserved', lane_id=existing['lane_id']):
                    for row in bindings:
                        current = self.store.get_lane(row['lane_id'])
                        if current.enabled or current.desktop or current.owner != owner:
                            raise protocol.ProtocolError('lane changed during re-enrollment', Exit.REFUSED, reason="reenroll-changed")
                        if self.store.one("SELECT 1 FROM attempts WHERE lane_id=? AND state IN "
                                          "('reserved','starting','running','finalizing','quarantined')", (row['lane_id'],)):
                            raise protocol.ProtocolError('lane still has a live or quarantined attempt', Exit.REFUSED, reason="reenroll-live-attempt")
                        if self.store.one("SELECT 1 FROM leases WHERE lease_key LIKE ?", (f"lane:{row['lane_id']}:slot:%",)):
                            raise protocol.ProtocolError('lane still has an execution lease', Exit.REFUSED, reason="reenroll-lease")
                    for row in bindings:
                        self.store.acquire_lease(f"lane:{row['lane_id']}:slot:0", enrollment_holder)
            except BaseException:
                self.timers.active_holders.discard(enrollment_holder)
                raise
        try:
            try:
                adapter = self._adapter(credential.provider)
                if enrollment_holder:
                    from .adapters.claude import ClaudeAdapter
                    if isinstance(adapter, ClaudeAdapter):
                        adapter._runner = enrollment_runner(
                            adapter._runner, lambda argv, **kwargs: self._enrollment_turn(
                                existing['lane_id'], enrollment_holder, argv, **kwargs))
                info = adapter.enroll(credential)
            except AdapterError as exc:
                raise protocol.ProtocolError(str(exc), exc.code, exc.fix,
                                             reason=exc.reason, details=exc.details) from None
            if existing and existing.get('identity') and (
                    info.identity_status != 'verified' or info.identity != existing['identity']):
                raise protocol.ProtocolError('re-enrollment could not verify the existing account identity', Exit.REFUSED, reason="reenroll-identity")
            if existing and info.account_key != existing['account_key']:
                raise protocol.ProtocolError('re-enrollment found a different account; use a separate credential reference', Exit.REFUSED, reason="reenroll-account")
            lane_id = self._next_lane_id(credential.provider)
            lane = Lane(lane_id, credential.provider, info.account_key, credential,
                        info.home or (str(path) if credential.kind == "home" else None), owner, False, True,
                        info.identity, info.label)
            with self.store.transaction("lane.enrolled", lane_id=lane_id, data={
                    "account_key": info.account_key, "kind": credential.kind, "owner": owner.value,
                    "label": info.label, "identity_status": info.identity_status,
                    "supersedes": existing['lane_id'] if existing else None}):
                # Keep the old binding fenced through publication, and re-read
                # facts under the same transaction that creates its successor.
                for row in bindings:
                    current = self.store.get_lane(row['lane_id'])
                    if (current is None or current.enabled or current.desktop or current.owner != owner
                            or current.account_key != row['account_key'] or current.identity != row['identity']
                            or current.credential.ref != credential.ref):
                        raise protocol.ProtocolError('lane changed during re-enrollment', Exit.REFUSED, reason="reenroll-changed")
                    if self.store.one("SELECT 1 FROM attempts WHERE lane_id=? AND state IN "
                                      "('reserved','starting','running','finalizing','quarantined')", (row['lane_id'],)):
                        raise protocol.ProtocolError('lane still has a live or quarantined attempt', Exit.REFUSED, reason="reenroll-live-attempt")
                    if self.store.one("SELECT 1 FROM leases WHERE lease_key LIKE ? AND holder!=?",
                                      (f"lane:{row['lane_id']}:slot:%", enrollment_holder)):
                        raise protocol.ProtocolError('lane acquired an execution lease during re-enrollment', Exit.REFUSED, reason="reenroll-leased")
                self.store.put_lane(lane, plan=info.plan, identity_status=info.identity_status)
                for reading in info.readings:
                    self.store.add_reading(dataclasses.replace(reading, lane_id=lane_id, attempt_id=None))
                # Re-authentication clears only the authentication latch. A new
                # binding to the same account cannot erase a hold or limit.
                for old in bindings:
                    for closure in self.store.list_closures(old['lane_id'], active_at=utcnow()):
                        if closure['reason'] != 'auth-dead':
                            self.store.add_closure(Closure(
                                lane_id, closure['scope'], closure['until_at'],
                                ClosureReason(closure['reason']), ClockSource(closure['clock_source']),
                                closure['source_event']))
            self._append_lanes_json(lane)
            self._notify()
            return {"enrolled": self.store.one("SELECT * FROM lanes WHERE lane_id=?", (lane_id,)),
                    "lanes": self.store.query("SELECT * FROM lanes ORDER BY lane_id")}
        finally:
            if enrollment_holder:
                self.timers.active_holders.discard(enrollment_holder)
                record = self._probe_record(enrollment_holder)
                if not record or record['state'] in ('contained', 'completed', 'reserved'):
                    self.store.release_leases(enrollment_holder)
                    if record:
                        record['state'] = 'completed'
                        self._save_probe(record)
                        self._cleanup_probe_tmpdir(record)
                        shutil.rmtree(record['directory'], ignore_errors=True)

    def _enrollment_turn(self, lane_id, holder, argv, *, cwd, env, timeout, **_):
        """Run re-authentication through the recoverable guardian process fence.

        The adapter still parses its real stream. A restart contains the same
        recorded process before releasing its probe lease; no timer admission
        reading or lane identity is published from an incomplete enrollment.
        """
        directory = self.root / 'lanes' / lane_id / 'probes' / holder.rsplit(':', 1)[-1]
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        stdout, stderr = directory / 'stdout.txt', directory / 'stderr.txt'
        record = {'holder': holder, 'job_id': None, 'lane_id': lane_id,
                  'timer_kind': 'enroll', 'model_id': 'enrollment',
                  'directory': str(directory), 'state': 'reserved', 'created_at': utcnow(),
                  'owned_identities': {}, 'deadline_at': after(timeout)}
        record['tmpdir'] = self._attempt_temp.create(holder)
        self._save_probe(record)
        package_root = str(Path(__file__).resolve().parent.parent)
        env = self._provider_environment.assemble(env)
        env['TMPDIR'] = env_value(record['tmpdir']['path'])
        env.update(SUBFLEET_ATTEMPT=holder, SUBFLEET_ROOT=str(self.root), SUBFLEET_PROBE='1')
        provider_env_args = guardian_pass_args(env)
        read_fd, write_fd = procs.pipe_above_stdio()
        command = [sys.executable, '-m', 'subfleet.guardian', '--attempt-dir', str(directory),
                   '--cwd', cwd, '--stdout-path', str(stdout), '--stderr-path', str(stderr),
                   '--launch-fd', str(read_fd), *provider_env_args, '--', *argv]
        child = None
        try:
            child, root = self._spawn_guardian(command, env, read_fd, package_root)
            identity_deadline = time.monotonic() + 2
            started = procs.proc_start(child.pid)
            while not started and child.poll() is None and time.monotonic() < identity_deadline:
                time.sleep(.01)
                started = procs.proc_start(child.pid)
            if not started:
                raise procs.InspectionError('enrollment guardian identity is absent')
            record.update(state='starting', guardian_pid=child.pid, pgid=child.pid,
                          boot_id=procs.boot_id(), proc_start=started)
            if root:
                record['responsible_root'] = root      # D-CEN1, beside the identity
            self._save_probe(record)
            if not self.stopping.is_set():
                os.write(write_fd, b'1')
        finally:
            os.close(read_fd)
            os.close(write_fd)
        safe, receipt = self._await_probe(record, child)
        if not safe:
            raise AdapterError('enrollment containment is quarantined; its lane remains fenced', code=7, reason="enroll-quarantined")
        if not receipt or isinstance(receipt, Outcome):
            raise AdapterError('enrollment ended without an exit receipt', code=5, reason="enroll-receipt")
        rc = receipt.get('rc')
        if rc is None:
            rc = -receipt['signal'] if receipt.get('signal') else 1
        return subprocess.CompletedProcess(argv, rc, _text(stdout), _text(stderr))

    def _hold_lane(self, a: protocol.LanesArgs) -> dict:
        """`lanes hold <lane> --until <iso>` records an operator closure on the account
        scope (C-9.6 `operator-hold`, clock `reported`); `lanes release <lane>` releases
        every open operator hold. A held lane is never a candidate (C-11.2), and no
        timer reads it while the hold is in force (C-18.1); an attempt already
        running on it can still report a limit. The hold keeps a row of its own
        (`Store.put_closure`): no limit, reset or reset credit ends it before its
        `until`, and its release leaves any limit on the lane in force.

        D-STATUS-SRC1: `--note` gives the operator's reason. It is stored in the
        closure's `source_event` (`operator: <note>`; `operator` with none) and in
        the `lane.held` event, and is refused, before anything is written, unless
        it is one line of at most 160 printable characters (`hold_note`)."""
        note = None
        if not a.lane_id or not self.store.get_lane(a.lane_id):
            raise protocol.ProtocolError(f"lanes {a.action}: unknown lane {a.lane_id!r}",
                                         Exit.INVALID_INPUT, "subfleet lanes list", reason="unknown-lane",
                                         details={"action": a.action, "lane_id": a.lane_id})
        if a.action == "hold":
            until = (a.until or "").strip()
            try:
                instant = datetime.fromisoformat(until.replace("Z", "+00:00"))
            except ValueError:
                raise protocol.ProtocolError("lanes hold: --until must be an ISO 8601 instant",
                                             Exit.INVALID_INPUT, reason="hold-until") from None
            if instant.tzinfo is None:
                instant = instant.replace(tzinfo=timezone.utc)
            try:
                note = hold_note(a.note)
            except ValueError as refused:
                # The rule broken (`HOLD_NOTE_RULE` or `HOLD_NOTE_CREDENTIAL_RULE`),
                # never the note: the wire, the log and the store never see it.
                rule = str(refused)
                raise protocol.ProtocolError(f"lanes hold: {rule}", Exit.INVALID_INPUT, reason="hold-note",
                                             details={"hold_rule": rule}) from None
            until_utc = timestamp(instant)
            if until_utc <= utcnow():
                raise protocol.ProtocolError("lanes hold: --until must be in the future; hold is not in force",
                                             Exit.INVALID_INPUT, reason="hold-until-past")
            # Store.put_closure may keep the existing row on an earlier/equal end.
            # Fill the event inside this transaction from the row that actually won.
            data = {}
            with self.store.transaction("lane.held", lane_id=a.lane_id, data=data):
                closure_id = self.store.add_closure(Closure(
                    a.lane_id, "account", until_utc, ClosureReason.OPERATOR_HOLD,
                    ClockSource.REPORTED, hold_source(note)))
                applied = closure_row(self.store.one("SELECT * FROM closures WHERE closure_id=?", (closure_id,)))
                data["until"] = applied["until_at"]
                if applied["note"] is not None:
                    data["note"] = applied["note"]
                kept = applied["until_at"] != until_utc or applied["note"] != note
        else:
            with self.store.transaction("lane.released", lane_id=a.lane_id) as tx:
                tx.execute("UPDATE closures SET released_at=? WHERE lane_id=? AND reason='operator-hold' "
                           "AND released_at IS NULL", (utcnow(), a.lane_id))
        self._notify()
        # D-STATUS-SRC1: closure rows, the fleet's and each lane's, as `daemon.status` shows them.
        view = closure_rows(self._capacity_view(self._desktop_identity()))
        return {"held": a.lane_id if a.action == "hold" else None,
                "released": a.lane_id if a.action == "release" else None,
                # C-9.6: the applied note, including a row kept on a non-extending call.
                **({"note": applied["note"], "kept": kept} if a.action == "hold" else {}),
                "lanes": view["lanes"], "closures": view["closures"]}

    def _release_lane_limits(self, a: protocol.LanesArgs) -> dict:
        """C-9.6: lift guessed clocks only, recording the operator's grounds."""
        if not a.lane_id or not self.store.get_lane(a.lane_id):
            raise protocol.ProtocolError(f"lanes release --limits: unknown lane {a.lane_id!r}",
                                         Exit.INVALID_INPUT, "subfleet lanes list", reason="unknown-lane",
                                         details={"action": "release --limits", "lane_id": a.lane_id})
        note = (a.note or "").strip()
        if not note:
            raise protocol.ProtocolError("lanes release --limits: --note is required", Exit.INVALID_INPUT, reason="release-limits-note")
        data = {"note": note, "closure_ids": [], "reported_closure_ids": []}
        with self.store.transaction("lane.limits_released", lane_id=a.lane_id, data=data) as tx:
            now = utcnow()
            rows = tx.execute("SELECT closure_id, clock_source FROM closures WHERE lane_id=? "
                              "AND reason IN ('provider-limit','credits') AND released_at IS NULL "
                              "AND until_at>? ORDER BY closure_id", (a.lane_id, now)).fetchall()
            if not rows:
                raise protocol.ProtocolError("lanes release --limits: no open provider-limit or credits closures",
                                             Exit.INVALID_INPUT, reason="release-limits-none")
            data["closure_ids"] = [row["closure_id"] for row in rows if row["clock_source"] == "guessed"]
            data["reported_closure_ids"] = [row["closure_id"] for row in rows if row["clock_source"] == "reported"]
            if not data["closure_ids"]:
                raise protocol.ProtocolError("lanes release --limits: reported clock; provider clocks cannot "
                                             "be released by hand", Exit.INVALID_INPUT, reason="release-limits-reported")
            tx.execute("UPDATE closures SET released_at=? WHERE lane_id=? "
                       "AND reason IN ('provider-limit','credits') AND clock_source='guessed' "
                       "AND released_at IS NULL AND until_at>?", (now, a.lane_id, now))
        self._notify()
        # D-STATUS-SRC1 (review r2 of #263, P3-2): closure rows as `daemon.status` shows them.
        view = closure_rows(self._capacity_view(self._desktop_identity()))
        return {"released": a.lane_id, "limits_released": data["closure_ids"],
                "limits_reported": data["reported_closure_ids"],
                "lanes": view["lanes"], "closures": view["closures"]}

    # --- C-11.10 (D-TASKHOLD1): an operator's hold on one task, at admission ---------------

    def _known_task(self, task: Any) -> bool:
        """A task the scheduler routes: a key of the policy's `chains`, as submit checks it."""
        return isinstance(task, str) and task in self.policy["chains"]

    def _task_holds_now(self, read: Callable | None = None) -> dict[task_holds.HoldKey, dict]:
        """C-11.10: active task/sandbox holds, from two disjoint indexed ranges of `leases`.

        `read(sql, params)` is a transaction's own read, so a reservation judges the
        rows it commits beside; without it the store is read as any look reads it."""
        reader = read or self.store.query
        rows = [*reader(task_holds.ROWS_SQL, task_holds.ROWS_PARAMS),
                *reader(task_holds.ROWS_SQL, task_holds.SANDBOX_ROWS_PARAMS)]
        return task_holds.in_force([dict(row) for row in rows], utcnow())

    def _task_hold_for(self, job: dict, holds: dict[task_holds.HoldKey, dict]) -> dict | None:
        """C-11.10: the task or sandbox hold that keeps `job` from a new attempt, or None."""
        return task_holds.hold_for(job, holds)

    def _task_held(self, job: dict, hold: dict, holds: dict[str, dict], *,
                   tx: sqlite3.Connection | None = None) -> None:
        """C-11.10: `job` waits for the operator's task or sandbox hold: `task-held`, its clock
        the hold's end. The row is written only when it says otherwise, so a pass that
        finds the job held as before writes nothing. Its capacity wait is forgotten: a
        hold is no verdict on capacity (C-6.10), and no reset credit is spent for it
        (`_reset_demand` leaves a held job out, C-23.16).

        T6: no clock of the job's runs while it is held. The hold's own transaction takes
        the jobs that wait when it commits (`_take_task_jobs`); a pass takes one that came
        to wait after (submitted since, a person's wait answered, an attempt ended). The
        take keeps, in the job's `job.task_held` event (`_take_for_hold`), its C-4.5 retry
        deadline while it is ahead and, while a C-11.8 pin grace runs, the grace left at
        the hold's start; its end gives both back (`_task_hold_restore`). A job still
        `task-held` for a hold that ended before this one began, with no pass and no commit
        between the two (a store a daemon before fix round 2 wrote), has that hold ended
        where it ended first, so the time between them counts against its grace, as time
        with no hold does.

        C-3.8: inside the caller's transaction (`tx`, admission's), that transaction records
        `job.task_hold_moved` (`{task, until}`, or `{sandbox, until}` for the sandbox hold, C-11.10)
        when only the job's end moved, and nothing of its own beside a take's `job.task_held` row."""
        job_id = job["job_id"]
        paused = None
        if not (job["state"] == "waiting" and job["wait_reason"] == "task-held"
                and job["next_check_at"] == hold["until"]):
            held_before = job["state"] == "waiting" and job["wait_reason"] == "task-held"
            if (held_before and tx is None and job["next_check_at"] and hold.get("since")
                    and _earlier(job["next_check_at"], hold["since"])):
                job = self._task_hold_ended(job, ended_at=job["next_check_at"])
                held_before = job["state"] == "waiting" and job["wait_reason"] == "task-held"
            if held_before:
                # Held through a replacement: only its clock moves, to the end now in force.
                sql = ("UPDATE jobs SET next_check_at=? WHERE job_id=? AND state='waiting' "
                       "AND wait_reason='task-held' AND cancel_requested_at IS NULL")
                if tx is not None:
                    tx.execute(sql, (hold["until"], job_id))
                    # C-3.8: the caller's transaction (admission's) says only the end moved.
                    self.store.audit_as("job.task_hold_moved",
                                        {**task_holds.target(hold), "until": hold["until"]})
                else:
                    with self.store.transaction("job.task_hold_moved", job_id=job_id,
                                                data={**task_holds.target(hold), "until": hold["until"]}) as inner:
                        current = self._task_held_at_write(inner, job, holds)
                    if current is None:
                        holds.pop(job_id, None)
                        return
                    hold = current
            elif tx is not None:
                paused = self._take_for_hold(tx, job, hold)
                # C-3.8: the take writes its own `job.task_held` row in `tx`; the caller's
                # transaction records nothing beside it.
                self.store.audit_as(None)
            else:
                data: dict[str, Any] = {**task_holds.target(hold), "until": hold["until"]}
                with self.store.transaction("job.task_held", job_id=job_id, data=data) as inner:
                    current = self._task_held_at_write(inner, job, holds)
                if current is None:
                    holds.pop(job_id, None)
                    return
                hold = current
        if tx is not None:
            if paused is not None:
                # Read from the store once this transaction's outcome is known (a reservation's may
                # roll back): the next pass's look at the job, as after a commit elsewhere.
                self._pin_stale.add(job_id)
        elif paused is not None or job_id in self._pin_stale:
            # The episode as the store has it now: paused by this take, or by the hold's own
            # commit on the socket's thread (`_take_task_jobs`), which writes the store alone.
            self._pin_stale.discard(job_id)
            self._sync_pin_episode(job_id)
        self._capacity_waits.pop(job_id, None)
        holds[job_id] = task_holds.wait_hold(hold)

    def _take_for_hold(self, tx: sqlite3.Connection, job: dict, hold: dict, *,
                       data: dict | None = None) -> float | None:
        """C-11.10, T6: inside `tx`, the hold takes `job`: it waits `task-held` until the
        hold's end. Its `job.task_held` event (`data`, which the caller's transaction
        records; or a row of its own inside another's transaction, the hold's or the
        reservation's) is marked `taken` and keeps:

        - `kept`: the job's C-4.5 retry deadline while it is still ahead (`_kept_retry`),
          so the hold's end gives it back rather than starting the retry early. Any other
          clock (a capacity recheck, a workspace or route deferral) is only when to look
          again, and a look at the hold's end is as good: the job is queued then, and
          capacity that frees up brings it forward as with no hold;
        - `pin_paused_s`: while the job's C-11.8 pin episode has a grace running, the
          seconds of it left at the hold's start (`since`, kept through replacements that
          leave the hold in force) or the episode's own start, whichever is later. The
          episode is read in `tx` (`_held_pin_episode`), as the store has it: one a take
          paused and no end has given back stays paused, with the seconds it had.

        A job taken already (the hold's commit took it after the look began) keeps the
        clocks the event that took it kept; only its end moves, if a replacement moved it.
        If its pin episode runs all the same (review r3 of #260, R3-1: a look under way
        when the hold committed opened it, in its own transaction, after the commit's
        take, `_task_held_at_write`), the grace is paused here, as that take would have
        paused it, in a new `taken` event that keeps what the first one kept.

        The seconds paused, or None (no grace ran, the job is no longer queued or
        waiting, or a take before this one holds it already, its grace paused)."""
        job_id = job["job_id"]
        row = tx.execute("SELECT state, wait_reason, next_check_at FROM jobs WHERE job_id=? "
                         "AND state IN ('queued','waiting') AND cancel_requested_at IS NULL "
                         "AND COALESCE(wait_reason,'') NOT IN ('approval','uncertain')", (job_id,)).fetchone()
        if row is None:
            return None
        state, reason, clock = row[0], row[1], row[2]
        now = utcnow()
        episode = self._held_pin_episode(tx, job_id)
        first: dict = {}
        if reason == "task-held":
            if clock != hold["until"]:
                tx.execute("UPDATE jobs SET next_check_at=? WHERE job_id=?", (hold["until"], job_id))
            if not (episode.get("open") and episode.get("fail_at") and "paused_s" not in episode):
                return None
            taken = tx.execute("SELECT data_json FROM events WHERE job_id=? AND kind='job.task_held' "
                               "AND json_valid(data_json) AND json_extract(data_json,'$.taken') "
                               "ORDER BY event_id DESC LIMIT 1", (job_id,)).fetchone()
            first = json.loads(taken[0]) if taken else {}
            kept = first.get("kept") if isinstance(first.get("kept"), dict) else None
        else:
            tx.execute("UPDATE jobs SET state='waiting',wait_reason='task-held',next_check_at=? WHERE job_id=?",
                       (hold["until"], job_id))
            kept = self._kept_retry(tx, job_id, state, reason, clock, now)
        record: dict[str, Any] = {
            **task_holds.target(hold), "until": hold["until"], "since": hold.get("since"), "taken": True,
            "kept": kept}
        paused = None
        if episode.get("open") and episode.get("fail_at"):
            if isinstance(episode.get("paused_s"), (int, float)):
                paused = float(episode["paused_s"])
            else:
                since = min((value for value in (hold.get("since"), first.get("since")) if value),
                            key=task_holds.instant, default=now)
                start = max(task_holds.instant(since),
                            task_holds.instant(episode.get("since") or now))
                paused = max(0.0, (task_holds.instant(episode["fail_at"]) - start).total_seconds())
            record["pin_paused_s"] = paused
        if data is not None:
            data.update(record)
        else:
            tx.execute("INSERT INTO events(ts,kind,job_id,attempt_id,lane_id,data_json) VALUES (?,?,?,?,?,?)",
                       (now, "job.task_held", job_id, None, None, _event_json(record)))
        return paused

    def _task_held_at_write(self, tx: sqlite3.Connection, job: dict, holds: dict[str, dict] | None, *,
                            opened: dict | None = None) -> dict | None:
        """C-11.10, T6 (review r3 of #260, R3-1): inside `tx`, an admission transaction about to
        write `job`'s wait, open its C-11.8 episode or fail it on a clock, the job's task hold is
        read again, at the transaction's own clock. A look already under way when a hold commits
        read no hold at its door, and its write landed over `task-held`: r3 failed a held job rc 3
        on a stale episode whose grace the commit had paused with 1 s left, and an episode opened
        at 10 over the commit's take, its capacity wait due at 70, failed the job at 70 though the
        hold was released at 50. A later pass could put that right only if it came first.

        A hold covers the job: this transaction takes it for the hold instead, as the commit's own
        take would (`_take_for_hold`: its clocks paused from the hold's start, or, taken already,
        a grace that runs paused now), and its audit event becomes that take's `job.task_held`
        (`Store.audit_as`), or `job.task_hold_moved` if only the job's end moved. An episode the
        look opens (`opened`, its `job.pin_unadmittable` record) opens all the same, at the look's
        clock, its event written before the take that pauses it; the transaction then writes no
        audit event of its own beyond the take's. The caller writes nothing more. The pass reports
        the job `task-held` (`holds`, when given) and reads its episode from the store at its next
        look (`_pin_stale`). The hold, or None: no hold, and the caller writes as before."""
        hold = task_holds.job_held(tx, job["job_id"], utcnow())
        if hold is None:
            return None
        if opened is not None:
            tx.execute("INSERT INTO events(ts,kind,job_id,attempt_id,lane_id,data_json) VALUES (?,?,?,?,?,?)",
                       (utcnow(), "job.pin_unadmittable", job["job_id"], None, opened.get("lane_id"),
                        _event_json(opened)))
        start = tx.total_changes
        data: dict[str, Any] = {**task_holds.target(hold), "until": hold["until"]}
        self._take_for_hold(tx, job, hold, data=data)
        if data.get("taken"):
            self.store.audit_as("job.task_held", data)
        elif tx.total_changes != start:
            self.store.audit_as("job.task_hold_moved", data)
        elif opened is not None:
            self.store.audit_as(None)
        self._capacity_waits.pop(job["job_id"], None)
        self._pin_stale.add(job["job_id"])
        if holds is not None:
            holds[job["job_id"]] = task_holds.wait_hold(hold)
        return hold

    def _kept_retry(self, tx: sqlite3.Connection, job_id: str, state: str, reason: str | None,
                    clock: str | None, now: str) -> dict | None:
        """C-4.5, C-11.10 (review r2 of #260, F2; review r3, R3-2): the clock a hold that takes
        the job at `now` keeps for its end, or None. Only a retry's backoff: the job waits on
        `capacity` after a latest attempt that ended `transient` with no capacity steer
        (`RETRY_END_SQL`), and the deadline its finalizer wrote, kept in that attempt's
        evidence as `retry_due_at`, is still ahead; that deadline is what is kept. It is 60 s
        after the finalizer ran, which may be long after the provider's exit: r3 finalized an
        exit at 0 at 100, so the retry was due at 160, and the exit plus 60 had passed when a
        hold at 110 took the job, which a release at 111 then started 49 s early. Until the
        deadline no look has given the job a recheck (a retry's wait has no capacity wait for
        freed capacity to bring forward, C-6.10). Once it has passed, the job's clock is a
        C-6.10 recheck's, which is no deadline: keeping it would leave the job waiting for it
        after the hold, unmoved by capacity that frees up (r2: a hold of one second delayed a
        retry 28 s). An attempt a daemon before fix round 3 finalized has no `retry_due_at`;
        its deadline is its own `attempt.accepted` audit stamp plus `TRANSIENT_RETRY_DELAY_S`.
        Store.transaction stamps that event after the finalizer reads its deadline, using
        the same UTC wall clock. While that clock runs forward, the fallback is never earlier
        than the finalizer's deadline. It is later by the finalizer's time from reading the
        deadline to committing, rounded up to the second, so a held legacy retry starts at
        most 60 s late. A backward step between the reads makes it earlier by the step."""
        if not (state == "waiting" and reason == "capacity" and clock):
            return None
        row = tx.execute(RETRY_END_SQL, (job_id,)).fetchone()
        if row is None or not isinstance(row[0], str):
            return None
        deadline = row[1]
        if not isinstance(deadline, str):
            accepted = tx.execute("SELECT ts FROM events WHERE kind='attempt.accepted' AND attempt_id=? "
                                  "ORDER BY event_id DESC LIMIT 1", (row[2],)).fetchone()
            if accepted is None:
                return None
            deadline = _later(accepted[0], TRANSIENT_RETRY_DELAY_S)
        if not _earlier(now, deadline):
            return None
        return {"wait_reason": reason, "next_check_at": deadline}

    def _held_pin_episode(self, tx: sqlite3.Connection, job_id: str) -> dict:
        """C-11.8, C-11.10: `job_id`'s pin episode as the store has it, read in `tx`
        (`_load_pin_episodes`): what a take pauses, on whichever thread it runs."""
        rows = self._load_pin_episodes(job_id, read=lambda sql, params: tx.execute(sql, params).fetchall())
        return rows.get(job_id) or {}

    def _take_task_jobs(self, tx: sqlite3.Connection, hold: dict, now: str) -> None:
        """C-11.10, T6 (review r2 of #260, F1): inside the `task.held` transaction, the hold
        takes every matching job that waits or is queued when it commits, as a release
        gives them back inside its own, so their clocks stop at the commit and not at the
        first pass that looks: a hold that ended before any pass (the daemon stopped, paced
        by C-5.10, or still in startup recovery) had charged all its held time to a grace.

        - A job a person must act on first (`approval`, `uncertain`) and a job being
          cancelled are left alone, as a pass leaves them.
        - A job the hold in force that this one replaces keeps (`task-held`, moved to this
          end beside this call) waits for this end.
        - A job still `task-held` for a hold that ended by its clock before this one, which
          no pass saw end, has that hold ended where it ended (its clocks given back, with a
          `job.task_hold_ended` event, so the time between counts against a grace as time
          with no hold does), then is taken.

        Each take writes its own `job.task_held` event (`_take_for_hold`)."""
        clause, params = self._hold_jobs_clause(hold)
        rows = tx.execute("SELECT job_id, state, wait_reason, next_check_at FROM jobs WHERE " + clause +
                          " AND state IN ('queued','waiting') AND cancel_requested_at IS NULL "
                          "AND COALESCE(wait_reason,'') NOT IN ('approval','uncertain') "
                          "ORDER BY created_at, rowid", params).fetchall()
        for job_id, state, reason, clock in rows:
            # Compose both rows inside this writer, including a longer hold on
            # the other target. Replacing one hold must not shorten the other.
            current = task_holds.job_held(tx, job_id, now)
            if current is None:
                continue
            if reason == "task-held":
                if clock and _earlier(now, clock):
                    self._take_for_hold(tx, {"job_id": job_id}, current)
                    continue
                end = clock if clock and _earlier(clock, now) else now
                record: dict[str, Any] = {"by": "end"}
                if self._task_hold_restore(tx, job_id, end, now, record=record) is None:
                    continue
                tx.execute("INSERT INTO events(ts,kind,job_id,attempt_id,lane_id,data_json) VALUES (?,?,?,?,?,?)",
                           (now, "job.task_hold_ended", job_id, None, None, _event_json(record)))
            self._take_for_hold(tx, {"job_id": job_id, "state": state, "wait_reason": reason,
                                     "next_check_at": clock}, current)

    @staticmethod
    def _hold_jobs_clause(hold: dict) -> tuple[str, tuple]:
        """Match the stored sandbox across both pools, or a task in the detached pool."""
        if "sandbox" in hold:
            return "COALESCE(NULLIF(sandbox,''),'workspace-write')=?", (hold["sandbox"],)
        return "kind!='turn' AND task=?", (hold["task"],)

    def _task_hold_restore(self, tx: sqlite3.Connection, job_id: str, ended_at: str, now: str, *,
                           record: dict, unheld_s: float = 0.0) -> tuple[str, str | None, str | None] | None:
        """C-11.10, T6: inside `tx`, the hold that kept `job_id` waiting ended at `ended_at`:
        its `until` for an end by the clock, however late a pass noticed it (a restart
        included); the release's instant for a release. The job gets back the clocks its
        `job.task_held` event kept (`_take_for_hold`):

        - a paused pin grace runs again from `ended_at` with the seconds it had left, so
          the job waits on `capacity` until it would fail (C-11.8 looks at it every pass);
        - else a retry deadline still ahead of `now` is its next check again: next
          checked at `max(now, deadline)`, so a hold that outlasted a retry's backoff
          satisfied it and never extends it;
        - else it is queued, looked at on the next pass.

        `unheld_s` is time with no hold inside the pause (a release's own pause began after
        the job's last hold had ended unseen): it counts against the grace. `record` gets
        what it gave back (`job.task_hold_ended`'s data). The row's new
        `(state, wait_reason, next_check_at)`, or None for a job not held now."""
        row = tx.execute("SELECT state, wait_reason FROM jobs WHERE job_id=? AND cancel_requested_at IS NULL",
                         (job_id,)).fetchone()
        if row is None or row[0] != "waiting" or row[1] != "task-held":
            return None
        taken = tx.execute("SELECT data_json FROM events WHERE job_id=? AND kind='job.task_held' "
                           "AND json_valid(data_json) AND json_extract(data_json,'$.taken') "
                           "ORDER BY event_id DESC LIMIT 1", (job_id,)).fetchone()
        data = json.loads(taken[0]) if taken else {}
        kept = data.get("kept") if isinstance(data.get("kept"), dict) else {}
        paused = data.get("pin_paused_s")
        record.update(task_holds.target(data) if "sandbox" in data or "task" in data else {"task": None})
        record["ended_at"] = ended_at
        values: tuple[str, str | None, str | None] = ("queued", None, None)
        if isinstance(paused, (int, float)) and not isinstance(paused, bool):
            values = ("waiting", "capacity", _later(ended_at, max(0.0, paused - unheld_s)))
            record["pin_fail_at"] = values[2]
        elif isinstance(kept.get("next_check_at"), str) and _earlier(now, kept["next_check_at"]):
            values = ("waiting", kept.get("wait_reason") or "capacity", kept["next_check_at"])
        record["next_check_at"] = values[2]
        tx.execute("UPDATE jobs SET state=?,wait_reason=?,next_check_at=? WHERE job_id=?", (*values, job_id))
        return values

    def _task_hold_ended(self, job: dict, *, ended_at: str | None = None,
                         holds: dict[str, dict] | None = None) -> dict | None:
        """C-11.10: the hold that kept `job` waiting has ended by its clock (a release
        gives its jobs back itself): the job gets its clocks back (`_task_hold_restore`)
        and is looked at on this pass. The hold ended at its `until`, which its row's
        clock is, read inside the ending transaction, never from the pass's copy.
        With `ended_at`, nothing is restored unless the row still names that end;
        without it, the row supplies the end (or now if its clock is still ahead).
        A newer take or move cannot have an older end given back over it (review
        r5 of #260, R5-1). The job as the rest of the pass sees it.

        With `holds` (the door's look, whose read of the holds may predate a hold that
        has since committed and taken the job again), the transaction reads the task's
        hold first (`_task_held_at_write`, review r3 of #260, R3-1): held, nothing is given
        back, and None says the pass looks at the job no further."""
        now = utcnow()
        clock = job["next_check_at"]
        end = ended_at or (clock if clock and not _earlier(now, clock) else now)
        record: dict[str, Any] = {"by": "end"}
        with self.store.transaction("job.task_hold_ended", job_id=job["job_id"], data=record) as tx:
            if holds is not None and self._task_held_at_write(tx, job, holds) is not None:
                return None
            seen = tx.execute("SELECT next_check_at FROM jobs WHERE job_id=?", (job["job_id"],)).fetchone()
            seen = seen[0] if seen else None
            if ended_at is not None and seen != ended_at:
                values = None
            else:
                if ended_at is None:
                    end = seen if seen and not _earlier(now, seen) else now
                values = self._task_hold_restore(tx, job["job_id"], end, now, record=record)
        self._sync_pin_episode(job["job_id"])
        if values is None:
            # Released (and given its clocks back) since the pass read it: as it is now.
            current = self.store.get_job(job["job_id"])
            return {**job, **{key: current[key] for key in ("state", "wait_reason", "next_check_at")}} if current else job
        return {**job, "state": values[0], "wait_reason": values[1], "next_check_at": values[2]}

    def _sync_pin_episode(self, job_id: str) -> None:
        """C-11.8, C-11.10: the job's pin episode as its events now say (a release, on the
        socket's thread, gives a paused grace back in the store alone). A grace still
        paused for a job no hold keeps any longer (nothing recorded its end) runs again
        from now, recorded as such, so no grace stays paused for good."""
        episode = self._load_pin_episodes(job_id).get(job_id)
        if episode is None:
            self._pin_episodes.pop(job_id, None)
            return
        if "paused_s" in episode:
            row = self.store.one("SELECT state, wait_reason FROM jobs WHERE job_id=?", (job_id,))
            if not row or row["wait_reason"] != "task-held":
                now = utcnow()
                fail_at = _later(now, episode["paused_s"])
                self.store.add_event("job.task_hold_ended", job_id=job_id,
                                     data={"by": "recovered", "ended_at": now, "pin_fail_at": fail_at})
                episode = {key: value for key, value in episode.items() if key != "paused_s"}
                episode["fail_at"] = fail_at
        self._pin_episodes[job_id] = episode

    def _task_holds_changed(self) -> None:
        """C-11.10: after a hold or release commits: a pass in flight reads the holds
        again at its next job, and the daemon's waiters look now."""
        self._task_hold_epoch += 1
        self._notify()

    def _unknown_task(self, task: Any, action: str) -> protocol.ProtocolError:
        return protocol.ProtocolError(f"tasks {action}: unknown task {task!r}", Exit.INVALID_INPUT,
                                      refusals.HANDLER_MESSAGES["unknown-task"][1], reason="unknown-task",
                                      details={"task": task} if isinstance(task, str) else None)

    def _tasks(self, a: protocol.TasksArgs) -> dict:
        """`tasks [list]`, `tasks hold <task> --until <iso> --note <text>`, `tasks release <task>` (C-11.10)."""
        if a.action == "list":
            with self.store.snapshot():
                holds = self._task_holds_now()
                waiting = task_holds.waiting_counts(self.store.query(task_holds.WAITING_SQL))
            return {"task_holds": task_holds.listing(holds, waiting=waiting)}
        if a.action in ("hold-if", "release-if") and a.if_note_prefix is None:
            raise protocol.ProtocolError(refusals.HANDLER_MESSAGES["task-hold-note"][0],
                                         reason="task-hold-note")
        if a.action in ("hold", "hold-if"):
            return self._hold_task(a)
        if a.action in ("release", "release-if"):
            return self._release_task(a)
        raise protocol.ProtocolError("tasks: the action is list, hold or release", reason="tasks-action")

    def _hold_target(self, a: protocol.TasksArgs, action: str) -> tuple[dict, str]:
        if a.sandbox is not None:
            if a.task is not None or a.sandbox != task_holds.SANDBOX:
                raise protocol.ProtocolError(refusals.HANDLER_MESSAGES["tasks-target"][0], reason="tasks-target")
            return {"sandbox": a.sandbox}, task_holds.SANDBOX_KEY + a.sandbox
        if not (self._known_task(a.task) or (action == "release" and isinstance(a.task, str) and a.task
                and self.store.one(task_holds.ROW_SQL, (task_holds.lease_key(a.task),)))):
            raise self._unknown_task(a.task, action)
        return {"task": a.task}, task_holds.lease_key(a.task)

    def _hold_task(self, a: protocol.TasksArgs) -> dict:
        """C-11.10: hold task `a.task` until `a.until`, with the operator's note.

        Every argument is checked before anything is written; a refusal writes
        nothing. The hold is one `leases` row (`task_holds`); a second hold on the
        task replaces the first, in one transaction with its `task.held` event, and
        the jobs the first kept waiting wait for the new end. A replacement of a hold
        still in force keeps its `since` (`acquired_at`): the task has been held since
        then without a break, and a held job's paused clocks count from there (T6).
        The same transaction takes every job of the task that waits or is queued now
        (`_take_task_jobs`), so a hold pauses their clocks from its commit. Running
        attempts are not read, signalled or touched: a new attempt is what a hold stops.

        With `if_note_prefix`, only no hold in force or one whose note starts
        with the prefix may be replaced. Read and check after BEGIN IMMEDIATE,
        at the same sampled clock as expiry validation, before any row changes."""
        target, key = self._hold_target(a, "hold")
        try:
            note = task_holds.note_text(a.note)
            prefix = task_holds.note_text(a.if_note_prefix) if a.if_note_prefix is not None else None
            if prefix is not None and prefix != a.if_note_prefix:
                raise ValueError("--if-note-prefix must not have surrounding spaces")
            if prefix is not None and not note.startswith(prefix):
                raise ValueError("the new note must start with --if-note-prefix")
        except ValueError:
            raise protocol.ProtocolError(refusals.HANDLER_MESSAGES["task-hold-note"][0],
                                         reason="task-hold-note") from None
        task = next(iter(target.values()))
        data: dict[str, Any] = {**target, "note": note, "replaced": None}
        with self.store.transaction("task.held", data=data) as tx:
            now = utcnow()
            try:
                until = task_holds.until_text(a.until, now)
            except ValueError:
                raise protocol.ProtocolError(refusals.HANDLER_MESSAGES["task-hold-until"][0],
                                             reason="task-hold-until") from None
            data["until"] = until
            row = tx.execute(task_holds.ROW_SQL, (key,)).fetchone()
            replaced = task_holds.hold_of(dict(row)) if row else None
            if not task_holds.in_force_now(replaced, now):
                replaced = None
            if prefix is not None and replaced is not None and not replaced["note"].startswith(prefix):
                raise protocol.ProtocolError(refusals.HANDLER_MESSAGES["task-hold-condition"][0],
                                             Exit.REFUSED, reason="task-hold-condition",
                                             details={"task_hold": replaced})
            if replaced is not None:
                data["replaced"] = {"until": replaced["until"], "note": replaced["note"]}
            since = replaced["since"] if replaced is not None and replaced.get("since") else now
            tx.execute("INSERT INTO leases(lease_key,holder,acquired_at,expires_at) VALUES(?,?,?,?) "
                       "ON CONFLICT(lease_key) DO UPDATE SET holder=excluded.holder, "
                       "acquired_at=excluded.acquired_at, expires_at=excluded.expires_at",
                       (key, task_holds.HOLDER + note, since, until))
            # T6 (review r2 of #260, F1): the jobs that wait now are taken in this transaction,
            # so their clocks stop at the commit, whether or not a pass looks before the hold ends.
            self._take_task_jobs(tx, {**target, "until": until, "since": since}, now)
        self._task_holds_changed()
        return {"held": task, "task_hold": {**target, "until": until, "note": note, "since": since},
                "replaced": replaced, "task_holds": task_holds.listing(self._task_holds_now())}

    def _release_task(self, a: protocol.TasksArgs) -> dict:
        """C-11.10: end the hold on `a.task` at once, and wake the jobs it kept waiting.

        One transaction deletes the row and gives each job it kept waiting its clocks
        back (`_task_hold_restore`: queued again, unless a retry's backoff or a paused
        pin grace says when), each with its `job.task_hold_ended` event, beside the
        `task.released` event; the next pass looks at them, and one in flight reads
        the holds again at its next job. A task the policy no longer routes can
        still be released while its row is there. A release with no row of its
        target changes nothing and records nothing: it wakes no job, not even one a
        stale hold of the same or the other kind kept waiting (a pass gives that one
        back at its end). A release of a hold already past its end
        (`was_held` false) still deletes the row and records `task.released`, and
        gives any job no pass has woken since the end its clocks back, from that end.
        With `if_note_prefix`, even an expired row must have a matching note;
        the transaction reads and checks it before deleting or waking any job."""
        target, key = self._hold_target(a, "release")
        task = next(iter(target.values()))
        try:
            prefix = task_holds.note_text(a.if_note_prefix) if a.if_note_prefix is not None else None
            if prefix is not None and prefix != a.if_note_prefix:
                raise ValueError("--if-note-prefix must not have surrounding spaces")
        except ValueError:
            raise protocol.ProtocolError(refusals.HANDLER_MESSAGES["task-hold-note"][0],
                                         reason="task-hold-note") from None
        data: dict[str, Any] = dict(target)
        with self.store.transaction("task.released", data=data) as tx:
            now = utcnow()
            row = tx.execute(task_holds.ROW_SQL, (key,)).fetchone()
            ended = task_holds.hold_of(dict(row)) if row else None
            if row is None or (prefix is not None and ended is None):
                # A release with no row of its own target changes nothing and records
                # nothing, conditional or not. A job still `task-held` for a stale hold,
                # of this target or of the other kind, keeps its clock: a pass gives it
                # back at that end (fix r1 of #309, review r1's probe p5).
                return {"released": task, "was_held": False, "woken": 0,
                        "task_holds": task_holds.listing(self._task_holds_now())}
            if prefix is not None and ended is not None and not ended["note"].startswith(prefix):
                raise protocol.ProtocolError(refusals.HANDLER_MESSAGES["task-hold-condition"][0],
                                             Exit.REFUSED, reason="task-hold-condition",
                                             details={"task_hold": ended})
            if ended is not None:
                data.update(until=ended["until"], note=ended["note"])
            tx.execute("DELETE FROM leases WHERE lease_key=?", (key,))
            clause, params = self._hold_jobs_clause(target)
            held = tx.execute("SELECT job_id, next_check_at FROM jobs WHERE state='waiting' "
                              "AND wait_reason='task-held' AND " + clause + " "
                              "AND cancel_requested_at IS NULL ORDER BY created_at, rowid", params).fetchall()
            woken = 0
            for job_id, clock in held:
                remaining = task_holds.job_held(tx, job_id, now)
                if remaining is not None:
                    self._take_for_hold(tx, {"job_id": job_id}, remaining)
                    continue
                end, unheld = now, 0.0
                if clock and _earlier(clock, now):
                    # Held for a hold that had already ended by its clock, unseen by any pass:
                    # it ended there. Had the hold released here begun after that end, the time
                    # between counts as time with no hold, and the job was held again until
                    # that hold's own end: now, or its `until` if that passed unseen too.
                    end = clock
                    if ended is not None and ended.get("since") and _earlier(clock, ended["since"]):
                        end = now if task_holds.in_force_now(ended, now) else ended["until"]
                        unheld = _seconds_between(clock, ended["since"])
                record: dict[str, Any] = {"by": "release"}
                if self._task_hold_restore(tx, job_id, end, now, record=record, unheld_s=unheld) is not None:
                    woken += 1
                    tx.execute("INSERT INTO events(ts,kind,job_id,attempt_id,lane_id,data_json) "
                               "VALUES (?,?,?,?,?,?)", (now, "job.task_hold_ended", job_id, None, None,
                                                        _event_json(record)))
            data["woken"] = woken
        self._task_holds_changed()
        return {"released": task, "was_held": task_holds.in_force_now(ended, now), "woken": woken,
                "task_holds": task_holds.listing(self._task_holds_now())}

    def _roster(self) -> list:
        """`lanes.json`, the seed roster: a list of lane rows, or `{"lanes": [...]}`."""
        path = self.root / "lanes.json"
        if not path.exists():
            atomic_publish(path, b"[]\n")
        roster = json.loads(path.read_bytes())
        if isinstance(roster, dict):
            roster = roster.get("lanes", [])
        return roster

    def _open_lanes(self, policy_path: Path) -> None:
        """D-ENV1 (review r4, P2-1): check, then seed, then name each held lane.

        The check (`check_lane_credentials`) runs on lanes.json's rows and the
        stored lanes before anything is written, so a refused row is never
        stored. A stored lane whose variable every launch inherits does not stop
        the daemon: it is held (the scheduler's `credential-refused`, and the
        resolve guard's `credential-env-inherited` behind it), and daemon.log
        names it with the fix. Seeding repairs it from a fixed lanes.json row.
        A refused row for a lane already stored does not stop it either: seeding
        never stores that row, so it is ignored, said in the lane's one warning
        (review r5, P3-1). An ignored row's harness hook is remembered here and
        withheld from every launch, as a held lane's is (review r1 of #248, P3-1).
        """
        roster = self._roster()
        found = check_lane_credentials(self.policy, policy_path, startup_lanes(roster, self.store.list_lanes()))
        self._seed_lanes(roster)
        self._ignored_hooks = ignored_hooks(found)
        for text in startup_notes(found):
            self.log.warning("%s", text)

    def _seed_lanes(self, roster: list) -> None:
        for row in roster:
            if (existing := self.store.get_lane(row["lane_id"])):
                # A held lane takes the variable a fixed row names (C-1.3's one exception).
                if (name := reference_repair(existing, row)):
                    self.store.repair_lane_reference(existing.lane_id, existing.credential.ref, name)
                    self.log.info("lane %s: credential variable %s from lanes.json replaces %s, which every "
                                  "launch inherits", existing.lane_id, name, existing.credential.ref)
                continue
            credential = row.get("credential") or {
                "provider": row["provider"], "ref": row["credential_ref"],
                "kind": row["credential_kind"], "epoch": row.get("credential_epoch", 1),
            }
            self.store.put_lane(Lane(
                row["lane_id"], row["provider"], row["account_key"], Credential(**credential),
                row.get("home"), LaneOwner(row.get("owner", "v2")),
                bool(row.get("desktop", False)), bool(row.get("enabled", True)),
                row.get("identity"), row.get("label"),   # C-10.6
            ), identity_status=row.get("identity_status"))

    def _boundary(self, name: str, job_id: str, attempt_id: str | None = None) -> None:
        if self.crash_hook:
            self.crash_hook(name, job_id, attempt_id)

    def _publish(self, role: str, path: Path, contents: bytes) -> None:
        if self.publish_hook:
            self.publish_hook(role, path)
        atomic_publish(path, contents)

    def _notify(self) -> None:
        self.wait_hub.poke()                # C-15.5: the waits' one reader looks now
        with self.changed:
            self.changed.notify_all()

    def _job(self, job_id: str) -> dict:
        row = self.store.get_job(job_id)
        if row is None:
            # An id holding a credential is not named, even to daemon.log
            # (`refusals.log_detail`), whose scrubber reads it whole only (review r6,
            # P2). `holds_credential` reads from each hyphen, so the length is bounded.
            named = isinstance(job_id, str) and len(job_id) <= 200 and not ids.holds_credential(job_id)
            raise protocol.ProtocolError(f"unknown job {job_id}" if named else "unknown job", reason="unknown-job",
                                         details={"job_id": job_id})
        return row

    def _spec(self, job: dict, **overrides: Any) -> JobSpec:
        names = {f.name for f in dataclasses.fields(JobSpec)}
        values = {k: v for k, v in job.items() if k in names}
        values.update(sandbox=Sandbox(job["sandbox"]), exclusions=tuple(json.loads(job["exclusions"])))
        values.update(network=bool((self.policy.get("network") or {}).get("codex_workspace_write", False)))
        # C-12.12: from the row; a job from before the column asked for none.
        values.update(full_access=bool(job.get("full_access")))
        # C-12.9: every attempt of the job, its first and each retry, starts the
        # servers its row names, from the copy submit kept beside it.
        servers = scheduler.job_mcp_servers(job)
        values.update(mcp_servers=servers, mcp_config=(
            str(self.root / "jobs" / job["job_id"] / claude_mcp.JOB_CONFIG_NAME) if servers else None))
        values.update(overrides)
        return JobSpec(**values)

    def _capacity_rows(self, *, route: bool = False) -> dict:
        """C-3.7: every row a capacity view is built from, read in one committed
        state off the store lock (inside a transaction, the transaction's own).

        `route` is for a route evaluation (`_pick`): it reads only the attempts
        and jobs a route can depend on (`ROUTE_ATTEMPTS`, `ROUTE_JOBS`, C-11.2),
        and `scheduler.evaluate` reaches the same decision over them as over
        every row (a differential property test). Status and the operator's
        views read live/quarantined attempts without evidence and their jobs,
        plus every nonterminal job (`STATUS_ATTEMPTS`, `STATUS_JOBS`, C-17.4).

        Only the reads: the view is built after the snapshot ends, so building
        it holds no read connection. Six views building at once used to hold
        all six, and every other read waited (review of 5841d8b, finding 2)."""
        with self.store.snapshot():
            lanes = self.store.lane_rows()
            rows = {"lanes": lanes, "readings": self.store.latest_reading_candidates(),
                    "closures": self.store.list_closures(),
                    "attempts": self.store.query(ROUTE_ATTEMPTS if route else STATUS_ATTEMPTS),
                    "jobs": self.store.query(ROUTE_JOBS if route else STATUS_JOBS)}
            if not route:
                rows["jobs"] = [job_flags(row) for row in rows["jobs"]]
            if scheduler.provider_caps_on(self.policy):
                quarantines = self.store.query(PROVIDER_QUARANTINES)
                if route:
                    rows["attempts"].extend(quarantines)
                else:
                    details = {row["attempt_id"]: row["quarantine_reason"] for row in quarantines}
                    rows["attempts"] = [dict(row, quarantine_reason=details[row["attempt_id"]])
                                        if row["attempt_id"] in details else row for row in rows["attempts"]]
            if not route:
                rows["weekly_samples"] = self.store.weekly_projection_samples()
            # Probe reservations are explicit leases, not invented in-flight attempt
            # counts. A recovered probe keeps its lane unavailable until containment.
            leases = self.store.query(capacity.PROBE_LEASES)
            records = {row["holder"]: self._probe_record(row["holder"]) for row in leases}
            # C-6.3: the newest reading in this state. Every reading added after it
            # has a greater id while it stands (`_route_rows`).
            mark = self.store.one("SELECT * FROM readings ORDER BY reading_id DESC LIMIT 1")
            return {"view": rows, "probe_leases": leases, "probe_records": records,
                    "timers": self.timers.view_rows(lanes), "reading_mark": mark}

    def _capacity_view(self, desktop=None, rows: dict | None = None, now: datetime | None = None,
                       desktop_in_use: Any = _UNSET):
        rows = rows or self._capacity_rows()
        if desktop_in_use is _UNSET:
            desktop_in_use = self._desktop_in_use()
        view = capacity.build_view(**rows["view"], reading_ttl_s=self.policy["caps"]["reading_ttl_s"],
                                   desktop=desktop, now=now, desktop_in_use=desktop_in_use)
        view["desktop_in_use"] = desktop_in_use
        # `status.json` lays the same leases over the timer's snapshot (C-18.1).
        capacity.mark_probe_leases(view, rows["probe_leases"], rows["probe_records"].get)
        view = self.timers.enrich_view(view, rows["timers"])
        provider_counts = scheduler.provider_live(view) if scheduler.provider_caps_on(self.policy) else {}
        probe_counts = dict.fromkeys(provider_counts, 0)
        for lane in view["lanes"]:
            if lane.get("probe_holder"):
                probe_counts[lane["provider"]] = probe_counts.get(lane["provider"], 0) + 1
        provider_caps = [{"provider": provider, "live": provider_counts.get(provider, 0),
                          "probes": probe_counts.get(provider, 0),
                          "max_active_attempts": limit, "key": f"providers.{provider}.max_active_attempts"}
                         for provider in sorted(self.policy.get("providers") or {})
                         if (limit := scheduler.provider_cap(self.policy, provider)) is not None]
        if provider_caps:
            view["provider_caps"] = provider_caps
        # C-6.14: then each lane's pilot, at the view's clock, as `_route_rows` lays them.
        turns = {row["job_id"] for row in view.get("jobs", ()) if row.get("kind") == "turn"}
        attempts = [{**row, "kind": "turn" if row.get("job_id") in turns else "detached"}
                    for row in view.get("attempts", ()) if row.get("state") in capacity.ACTIVE_ATTEMPT_STATES]
        return capacity.mark_pilots(view, self._pilot_marks(attempts, capacity._time(view["now"])))

    # --- lane answers and pilots (C-6.14) --------------------------------------

    def _pilot_marks(self, attempts, instant: datetime) -> dict[str, str]:
        """C-6.14: `capacity.pilot_marks` over `attempts` (rows with `attempt_id`,
        `lane_id`, `state` and `kind`) at `instant`, from what has answered by now."""
        settings = admission_settings(self.policy)
        return capacity.pilot_marks(attempts, answered=self._attempt_answers, lane_answers=self._lane_answers,
                                    now=instant.timestamp(), idle_s=settings["prove_idle_s"],
                                    wait_s=settings["prove_wait_s"])

    def _load_answers(self) -> tuple[dict[str, float], dict[str, float]]:
        """C-6.14: what the newest `lane.answered` events say: each lane's last answer,
        and which attempts still in flight have answered. A restart keeps what was
        proven, so it neither holds a lane that answered a minute ago nor takes an
        attempt that answered before it for a pilot."""
        lanes: dict[str, float] = {}
        attempts: dict[str, float] = {}
        live = {row["attempt_id"] for row in self.store.query(
            "SELECT attempt_id FROM attempts WHERE state IN ('reserved','starting','running','finalizing')")}
        for row in self.store.query("SELECT ts,lane_id,attempt_id FROM events WHERE kind=? "
                                    "ORDER BY event_id DESC LIMIT ?", (ANSWER_EVENT, ANSWER_SEED_ROWS)):
            when = _epoch(row["ts"])
            if when is None or not row["lane_id"]:
                continue
            lanes[row["lane_id"]] = max(lanes.get(row["lane_id"], when), when)
            if row["attempt_id"] in live:
                attempts.setdefault(row["attempt_id"], when)
        return lanes, attempts

    def _record_answer(self, lane_id: str, source: str, *, attempt: dict | None = None) -> None:
        """C-6.14: a model answered on `lane_id`, so the lane is proven now, and an
        attempt that answered is no pilot. Remembered first, then recorded as a
        `lane.answered` event (`source`: the attempt's `stream`, its `finalization`,
        an admission `probe`, a timer's `keepalive` or `heal`); an attempt's answer
        is recorded once. A store error is logged, never raised: the memory is
        what admission reads."""
        now = datetime.now(timezone.utc).timestamp()           # the clock views are built on
        attempt_id = attempt["attempt_id"] if attempt else None
        idle = admission_settings(self.policy)["prove_idle_s"]
        with self._answer_lock:
            if attempt_id is not None and attempt_id in self._attempt_answers:
                return
            lanes = dict(self._lane_answers)
            last = lanes.get(lane_id)
            lanes[lane_id] = now if last is None else max(last, now)
            self._lane_answers = lanes
            if attempt_id is not None:
                self._attempt_answers = {**self._attempt_answers, attempt_id: now}
            # C-6.10: only an answer on a lane that was not proven can free one. A
            # proven lane's every start answers too, and a look at every backed-off
            # wait for each would be the cost C-6.10 keeps timer probes out of.
            freed = idle is not None and (last is None or now - last >= idle)
            self._answer_news = self._answer_news or freed
        self._answer_reads.pop(attempt_id, None)
        try:
            self.store.add_event(ANSWER_EVENT, job_id=attempt["job_id"] if attempt else None,
                                 attempt_id=attempt_id, lane_id=lane_id, data={"source": source})
        except (sqlite3.Error, OSError) as exc:
            self.log.warning("lane %s answered (%s) but the record could not be written: %s",
                             lane_id, source, type(exc).__name__)
        if freed:
            self._wake_admission()
            self._notify()

    def _attempt_answered(self, tx, attempt: dict) -> bool:
        """A live observation can outlast a failed event write. After restart
        the event can outlast the bounded pilot cache."""
        # Use events_job even when no answer exists, instead of scanning all
        # lane answers under the writer lock.
        aid = attempt["attempt_id"]
        return aid in self._attempt_answers or tx.execute(
            "SELECT 1 FROM events WHERE job_id=? AND attempt_id=? AND +kind=? LIMIT 1",
            (attempt["job_id"], aid, ANSWER_EVENT)).fetchone() is not None

    def _take_answer_news(self) -> bool:
        """C-6.10, C-6.14: whether a model answered since the detached pass last asked.
        A pilot's answer frees its lane as a released lease frees a slot, so the
        jobs waiting for it are looked at on the next pass, not on their backed-off
        clocks."""
        with self._answer_lock:
            news, self._answer_news = self._answer_news, False
        return news

    def _read_answer(self, a: dict, adir: Path) -> None:
        """C-6.14: read what a live detached attempt's stream added since the last look,
        at most every `ANSWER_READ_INTERVAL_S` and `ANSWER_READ_CHUNK` bytes at a time,
        and stop at the first event its adapter says shows the model answering
        (`Adapter.model_answered`). Only the stream file, opened only as a regular
        file; nothing here raises."""
        aid = a["attempt_id"]
        if aid in self._attempt_answers:
            return
        try:
            state = self._answer_reads.get(aid)
            now = time.monotonic()
            if state is None:
                lane = self.store.get_lane(a["lane_id"])
                state = {"path": self._saved_launch(a).stdout_path, "offset": 0, "tail": b"", "skip": False,
                         "next": 0.0, "adapter": self._adapter(lane.provider) if lane else None}
                self._answer_reads[aid] = state
            if state["adapter"] is None or now < state["next"]:
                return
            state["next"] = now + ANSWER_READ_INTERVAL_S
            settings = admission_settings(self.policy)
            wait, idle = settings["prove_wait_s"], settings["prove_idle_s"]
            if wait is not None and idle is not None and not state.get("lapsed") and age(a["reserved_at"]) >= wait:
                # C-6.14: said once per attempt, and only of a lane still unproven;
                # `capacity.pilot_marks` is what lets the lane go.
                state["lapsed"] = True
                last = self._lane_answers.get(a["lane_id"])
                if last is None or datetime.now(timezone.utc).timestamp() - last >= idle:
                    self.log.warning("attempt %s on lane %s has shown no model answering for %d s; it no longer "
                                     "holds the lane, which takes one more attempt (C-6.14)",
                                     aid, a["lane_id"], wait)
                    with self._answer_lock:                # the lane is free: the jobs held for it look now
                        self._answer_news = True
                    self._wake_admission()
                    self._notify()
            with open_regular(state["path"]) as stream:
                size = os.fstat(stream.fileno()).st_size
                if size <= state["offset"]:
                    return
                stream.seek(state["offset"])
                data = stream.read(min(size - state["offset"], ANSWER_READ_CHUNK))
            state["offset"] += len(data)
            if state["skip"]:
                # The rest of a line longer than `ANSWER_LINE_MAX`, which is no event read whole.
                cut = data.find(b"\n")
                if cut < 0:
                    return
                data, state["skip"] = data[cut + 1:], False
            lines = (state["tail"] + data).split(b"\n")
            state["tail"] = lines.pop()
            if len(state["tail"]) > ANSWER_LINE_MAX:
                state["tail"], state["skip"] = b"", True
            for line in lines:
                try:
                    event = json.loads(line)
                except ValueError:
                    continue
                if state["adapter"].model_answered(event):
                    self._record_answer(a["lane_id"], "stream", attempt=a)
                    return
        except (FileNotFoundError, NotRegularFile):
            return                      # nothing written yet, or no stream to read
        except Exception as exc:        # never the attempt's trouble: its finalization still decides
            self.log.debug("attempt %s: its stream could not be read for an answer: %s", aid, type(exc).__name__)

    def _forget_answers(self, live: set[str]) -> None:
        """C-6.14: drop what was read and heard of attempts no longer in flight."""
        for aid in [aid for aid in self._answer_reads.copy() if aid not in live]:
            self._answer_reads.pop(aid, None)
        with self._answer_lock:
            if any(aid not in live for aid in self._attempt_answers):
                self._attempt_answers = {aid: when for aid, when in self._attempt_answers.items() if aid in live}

    @staticmethod
    def _answered(outcome: Outcome, provider_class: str) -> bool:
        """C-6.14: does a finished attempt's outcome show its model answering? Its
        adapter's `model_answered`, or an adapter verdict of `ok`, which no adapter
        reaches without an answer: a stream shape the predicate does not know must
        not leave a lane that serves every attempt forever one attempt wide."""
        return (outcome.evidence or {}).get("model_answered") is True or provider_class == OutcomeClass.OK.value

    def _session_rows(self) -> dict | None:
        """Claude Code's live-session registry, read at most every `REGISTRY_READ_TTL_S`.

        `rows` are the readable rows, each alive only while its pid is still the
        process that wrote it (`registry.validated`, against one process table
        read: a reused pid is not the session, review of the uncap plan);
        `unreadable` the live pids of row files that could not be read; `groups`
        each live process's group. None when the registry directory exists and
        cannot be listed: whoever reads that must treat it as unknown. An absent
        directory is no rows.
        """
        return self._registry_read()[1]["found"]

    def _desktop_in_use(self) -> bool:
        """C-10.3: whether Claude Code is using the desktop login now, as the latest
        registry read (`_registry_read`) found. Never written from here: read ops
        (`status`, `why`, `lanes`) ask too. A registry that cannot be read is use:
        this answer only ever keeps the desktop lane out."""
        return self._registry_read()[1]["in_use"]

    def _registry_read(self) -> tuple[float, dict]:
        """The registry as last read: the monotonic instant the read began, and
        what it found (`found`, see `_session_rows`) with the desktop answer it
        gives (`in_use`, `evidence`).

        One cache, one generation: the rows the priority classes read and the
        answer the desktop lane is judged by always come from the same read, and
        a read is kept only if none that began later was kept meanwhile, so a
        slow read never replaces a newer one, whatever either found (review of
        PR #72: with two caches, an older idle answer could be published after
        a newer read that found the registry unreadable)."""
        read_at, reading = self._registry
        # Reused for `REGISTRY_READ_TTL_S` after it finished, so a slow read (a
        # slow `ps`) is reused like any other; it is still aged from when it
        # began (`_desktop_answer`). Review of PR #72.
        if reading is not None and time.monotonic() - reading["finished"] < REGISTRY_READ_TTL_S:
            return read_at, reading
        started = time.monotonic()
        listed = registry.listing()
        if listed is None:
            found = None
        elif not listed.rows and not listed.unreadable:
            found = {"rows": [], "unreadable": [], "groups": {}}      # nothing to validate: no `ps`
        else:
            try:
                table = procs.snapshot()
                starts = {pid: row[3] for pid, row in table.rows.items() if table.live(pid)}
                rows = registry.validated(listed.rows, starts)
                unreadable = [pid for pid in listed.unreadable if pid in starts]
                groups = {pid: row[1] for pid, row in table.rows.items() if pid in starts}
            except procs.InspectionError:
                # No table: each row is judged on its pid alone, as read.
                rows = list(listed.rows)
                unreadable = [pid for pid in listed.unreadable if registry.pid_alive(pid)]
                groups = {}
            found = {"rows": rows, "unreadable": unreadable, "groups": groups}
        if found is None:
            in_use, evidence = True, {"error": "the Claude Code session registry could not be read"}
        else:
            owned_pids, owned_sessions = self._subfleet_processes(found)
            in_use, evidence = registry.desktop_login_in_use(
                found["rows"], now_ms=time.time() * 1000,
                recent_s=admission_settings(self.policy)["desktop_recent_s"],
                owned_pids=owned_pids, owned_sessions=owned_sessions, unreadable=len(found["unreadable"]))
        reading = {"found": found, "in_use": in_use, "evidence": evidence, "finished": time.monotonic()}
        with self._desktop_use_lock:
            if started >= self._registry[0]:
                self._registry = (started, reading)         # replaced whole: other threads read it
            else:
                started, reading = self._registry          # a read that began later was kept meanwhile
        return started, reading

    def _subfleet_processes(self, found: dict) -> tuple[frozenset[int], frozenset[str]]:
        """C-10.3: the registry rows' pids that belong to a live Subfleet attempt (its
        process group, or its child), and the sessions live attempts run. Those
        run on their lanes' own tokens, never the desktop login."""
        attempts = self.store.query("SELECT pgid,child_pid,native_session_id FROM attempts "
                                    "WHERE state IN ('reserved','starting','running','finalizing')")
        pgids = {row["pgid"] for row in attempts if row["pgid"]}
        children = {row["child_pid"] for row in attempts if row["child_pid"]}
        sessions = frozenset(str(row["native_session_id"]).lower() for row in attempts if row["native_session_id"])
        pids = frozenset(row.pid for row in found["rows"] if row.pid is not None
                         and (row.pid in children or found["groups"].get(row.pid) in pgids))
        return pids, sessions

    def _desktop_answer(self) -> bool | None:
        """C-10.3: the in-use answer a reservation reads inside its transaction.

        None before any read; True once the read it comes from began more than
        `DESKTOP_IN_USE_MAX_AGE_S` ago (the reservation refreshed it just
        before, so an answer that old means the refresh could not replace it):
        this answer only ever keeps the desktop lane out."""
        read_at, reading = self._registry
        if reading is None:
            return None
        return True if time.monotonic() - read_at > DESKTOP_IN_USE_MAX_AGE_S else reading["in_use"]

    def _record_desktop_use(self) -> None:
        """C-10.3: each change of the in-use answer, and the first after a start, is
        one `desktop.in_use` event carrying the rows that decided it, so a job
        placed on the desktop lane can be explained. Written by admission, which
        writes anyway, after each refresh it places by; never by a read op. Under
        its own lock, never the one `_registry_read` publishes under (C-3.7)."""
        with self._desktop_record_lock:
            # Read under the lock: two passes record, and a reading taken before
            # waiting for it could be older than one recorded meanwhile, a stale
            # flip on record (review of PR #72). Published readings only move
            # forward (`_registry_read`), so each record is the latest.
            _, reading = self._registry
            in_use, evidence = (reading["in_use"], reading["evidence"]) if reading else (None, None)
            if in_use is None or in_use == self._desktop_use_recorded:
                return
            self.store.add_event("desktop.in_use", data={"in_use": in_use, "was": self._desktop_use_recorded,
                                                         **(evidence or {}), "observed_at": utcnow()})
            self._desktop_use_recorded = in_use

    def _ancestors(self, job: dict | str, known: dict[str, frozenset[str]]) -> frozenset[str]:
        """C-6.9: a job's ancestors, its parent first, read by id and kept in `known`."""
        job_id = job if isinstance(job, str) else job["job_id"]
        if job_id in known:
            return known[job_id]
        found: list[str] = []
        row = self.store.one("SELECT parent_job_id FROM jobs WHERE job_id=?", (job_id,)) if isinstance(job, str) else job
        parent = row["parent_job_id"] if row else None
        while parent and parent not in found:
            found.append(parent)
            row = self.store.one("SELECT parent_job_id FROM jobs WHERE job_id=?", (parent,))
            parent = row["parent_job_id"] if row else None
        known[job_id] = frozenset(found)
        return known[job_id]

    def _priority_jobs(self, jobs: list[dict]) -> dict[str, dict]:
        """C-6.16: caller ancestry, including finished parents, read once per pass.

        No queries when priority is off. Fetch only named parents in indexed
        batches; missing rows and cycles terminate without scanning the store.
        """
        if not admission_settings(self.policy)["priority_callers"]:
            return {}
        return self._caller_jobs(jobs)

    def _caller_jobs(self, jobs: list[dict]) -> dict[str, dict]:
        family = {job["job_id"]: job for job in jobs}
        seen = set(family)
        pending = {job["parent_job_id"] for job in jobs if job.get("parent_job_id")} - seen
        while pending:
            parents = sorted(pending)
            seen.update(parents)
            pending = set()
            for start in range(0, len(parents), 500):
                chunk = parents[start:start + 500]
                for row in self.store.query(
                        "SELECT job_id,caller_session,parent_job_id FROM jobs "
                        f"WHERE job_id IN ({','.join('?' * len(chunk))})", tuple(chunk)):
                    family[row["job_id"]] = row
                    if row["parent_job_id"] and row["parent_job_id"] not in seen:
                        pending.add(row["parent_job_id"])
        return family

    def _qos_survivor(self, row: dict) -> bool:
        # _launches is populated before this daemon commits starting.
        # Its own utility launches and turns never need a provisional hold.
        return (row["state"] in ("starting", "running", "finalizing", "quarantined")
                and row["attempt_id"] not in self._launches
                and not scheduler.recorded_launch_qos(row["evidence_json"]))

    def _observe_survivor_qos(self, aid: str, start: object) -> None:
        # Loss of a receipt cannot undo an observed choice. A usable receipt
        # can resolve an earlier read error without creating a daemon decision.
        if isinstance(start, dict):
            if start.get("provider_qos") == INHERIT:
                self._survivor_holds.add(aid)
            elif start.get("provider_qos") == "utility":
                self._survivor_holds.discard(aid)

    def _inherited_starts(self) -> set[str]:
        """Read undecided survivors' receipts outside the writer."""
        inherited = set()
        for row in self.store.query(NORMAL_QOS_ACTIVE):
            aid = row["attempt_id"]
            if not self._qos_survivor(row):
                continue
            try:
                # _read_json also treats a non-regular file as absent. Here
                # only ENOENT is absence, every other read failure holds a slot.
                start = json.loads(read_regular(attempt_dir(self.root, row["job_id"], row["seq"]) / "start.json"))
            except FileNotFoundError:
                start = None
            except (OSError, ValueError, RecursionError):
                self._survivor_holds.add(aid)
                continue
            self._observe_survivor_qos(aid, start)
            # The old daemon may have opened the gate before publication.
            if row["state"] == "starting" and scheduler.started_qos(row["seq"], start) is None:
                inherited.add(aid)
        return inherited | self._survivor_holds

    def _normal_qos_in_use(self, inherited: set[str] | None = None) -> int:
        """Recheck active rows and decode decisions exactly as in the reports."""
        if inherited is None:
            inherited = self._inherited_starts()
        used = 0
        for row in self.store.query(NORMAL_QOS_ACTIVE):
            decision = scheduler.recorded_launch_qos(row["evidence_json"])
            if decision:
                used += decision["provider_qos"] == INHERIT
            elif row["state"] != "reserved":
                used += row["attempt_id"] in inherited or row["attempt_id"] in self._survivor_holds
        return used

    def _normal_qos_ahead(self, aid: str | None, others: set[str], now: str | None = None) -> int:
        """Earlier eligible launches still preparing in the same snapshot as the count.

        Admission inserts attempts in order. A faster worker must leave room for
        earlier launches, without claiming for them or waiting for them to start.
        Only this daemon's pending launches compete, never abandoned reservations.
        """
        if not others:
            return 0
        earlier = self.store.query(NORMAL_QOS_AHEAD, (aid,))
        pending = [row for row in earlier if row["attempt_id"] in others
                   and not scheduler.recorded_launch_qos(row["evidence_json"])]
        if admission_settings(self.policy)["normal_qos"]["callers"] == "*":
            return len(pending)
        family = self._caller_jobs(pending)
        bumped = self._bumped_now((row["job_id"] for row in pending), now)
        return sum(scheduler.launch_qos_decision(row, policy=self.policy, jobs=family, normal_in_use=0,
                                                 bumped=row["job_id"] in bumped)["provider_qos"] == "inherit"
                   for row in pending)

    def _bumped_now(self, job_ids: Iterable[str], now: str | None = None) -> set[str]:
        """C-6.25: which of these jobs hold a live bump at this launch. The reservation's
        pass may be long over, so each launch reads its own."""
        return {row["holder"] for row in self.store.query(
            "SELECT holder FROM leases WHERE lease_key IN (SELECT value FROM json_each(?)) AND expires_at>?",
            (json.dumps(["bump:" + job_id for job_id in job_ids]), now or utcnow()))}

    def _launch_qos(self, job: dict, attempt: dict | None = None, *,
                    pending: set[str] | None = None, preview_bump: bool | None = None,
                    preview_time: str | None = None) -> tuple[str, str]:
        """C-5.1: preview for why, or choose and record the grant before opening the gate."""
        requested = scheduler.requested_qos(job) == "default"
        normal = admission_settings(self.policy)["normal_qos"]
        if not requested or not normal or job["kind"] == "turn":
            family = self._priority_jobs([job]) if requested else {}
            bumped = preview_bump if preview_bump is not None else requested and bool(self._bumped_now([job["job_id"]]))
            decision = scheduler.launch_qos_decision(job, policy=self.policy, jobs=family,
                                                     normal_in_use=0, bumped=bumped)
            return scheduler.explain_launch_qos(decision, preview=attempt is None)

        # Read ancestors for the grant only here, never in admission's priority pass.
        family = (self._caller_jobs([job]) if normal["callers"] and normal["callers"] != "*"
                  else self._priority_jobs([job]))

        def decide(aid: str | None, inherited: set[str] | None = None) -> dict:
            # A bump can be cleared while receipts are collected. Read it
            # alongside competing reservations under the claim's writer lock.
            now = preview_time or utcnow()
            bumped = preview_bump if preview_bump is not None else bool(self._bumped_now([job["job_id"]], now))
            others = pending if pending is not None else self._pending_launches - {aid}
            in_use = self._normal_qos_in_use(inherited)
            ahead = self._normal_qos_ahead(aid, others, now) if in_use < normal["max_running"] else 0
            return scheduler.launch_qos_decision(job, policy=self.policy, jobs=family, normal_in_use=in_use,
                                                 ahead=ahead, bumped=bumped)

        if attempt is None:
            with self.store.snapshot():
                return scheduler.explain_launch_qos(decide(None), preview=True)

        # Launch workers can run together. The store writer serializes the live
        # count and the claim, without holding the lock over spawn or file I/O.
        aid = attempt["attempt_id"]
        inherited = self._inherited_starts()
        with self.store.transaction("attempt.qos", job_id=job["job_id"], attempt_id=aid) as tx:
            decision = decide(aid, inherited)
            row = tx.execute("UPDATE attempts SET evidence_json=json_set(coalesce(evidence_json,'{}'),"
                             "'$.launch_qos',json(?)) WHERE attempt_id=? AND state='reserved' RETURNING evidence_json",
                             (json.dumps(decision), aid)).fetchone()
            if row is None:
                raise RuntimeError(f"attempt {aid} is no longer reserved")
        attempt["evidence_json"] = row[0]
        return scheduler.explain_launch_qos(decision)

    def _started_qos(self, job_id: str, attempt: dict) -> dict | None:
        seq = attempt["seq"]
        try:
            start = self._read_json(attempt_dir(self.root, job_id, seq) / "start.json")
        except (OSError, ValueError, RecursionError):
            return None
        if admission_settings(self.policy)["normal_qos"] and self._qos_survivor(attempt):
            self._observe_survivor_qos(attempt["attempt_id"], start)
        return scheduler.started_qos(seq, start)

    def _why_qos(self, job: dict, last: dict | None, *, pending_launches: set[str], bumped: bool, now: str) -> dict:
        """For `why`: what the job requested, the rule its latest launch used, and what that
        attempt's guardian selected (`start.json`). Only a job still waiting for a launch is
        told what one would do now. With `normal_qos` set, a later state with nothing recorded
        (it launched before the setting, or ended before its launch) says so."""
        requested = scheduler.requested_qos(job)
        pending = job["state"] in ("queued", "waiting")
        normal = admission_settings(self.policy)["normal_qos"]
        recorded = scheduler.recorded_launch_qos(last["evidence_json"]) if last else None
        # The filesystem may already be ahead of our database snapshot.
        observable = last and (last["state"] != "reserved" or recorded)
        started = self._started_qos(job["job_id"], last) if observable else None
        decision = recorded if normal and last and not pending else None
        if decision:
            qos, reason = scheduler.explain_launch_qos(decision)
        elif pending or requested != "default" or job["kind"] == "turn" or not normal:
            qos, reason = self._launch_qos(job, pending=pending_launches, preview_bump=bumped, preview_time=now)
        else:
            qos, reason = None, (
                "qos default requested; it never launched" if last is None
                else "qos default requested; its launch is not decided yet" if last.get("state") == "reserved"
                else "qos default requested; its latest attempt recorded no decision")
        return {"requested": requested, "provider_qos": qos, "reason": reason, "started": started}

    def _liveness(self, jobs: list[dict], *, bump_times: dict[str, str] | None = None) -> scheduler.Liveness | None:
        """C-6.9: who is waiting on these jobs now (`scheduler.priority_class`).

        The Claude Code sessions a validated registry row names (its pid still the
        process that wrote it), unfinished parents and live bumps. Read once
        per pass with indexed lookups. A caller's pid
        alone is not asked: a live pid proves a process, not the caller (review of
        the uncap plan).
        """
        if bump_times is None:
            bump_times = bumps.times(self.store, utcnow(), sweep=getattr(self._admission_thread, "active", False))
        found = self._session_rows()
        if found is None:
            # Unknown, not empty: with no liveness to read every detached job is
            # `session` (C-6.9), rather than each live caller's job `background`
            # (review of PR #72).
            return scheduler.Liveness(sessions=None, bumps=bump_times) if bump_times else None
        sessions = frozenset(row.session_id.lower() for row in found["rows"] if row.alive)
        parents = sorted({job["parent_job_id"] for job in jobs if job.get("parent_job_id")})
        live_jobs: set[str] = set()
        for start in range(0, len(parents), 500):
            chunk = parents[start:start + 500]
            live_jobs.update(row["job_id"] for row in self.store.query(
                f"SELECT job_id FROM jobs WHERE job_id IN ({','.join('?' * len(chunk))}) "
                "AND state IN ('queued','running','waiting')", tuple(chunk)))
        return scheduler.Liveness(sessions=sessions, jobs=frozenset(live_jobs), bumps=bump_times)

    def _priority_callers_status(self) -> list[dict]:
        """C-6.16: configured callers, with registry names when available."""
        callers = admission_settings(self.policy)["priority_callers"] or ()
        if not callers:
            return []
        found = self._session_rows()
        rows = sorted((found or {}).get("rows", ()), key=lambda row: row.rank, reverse=True)
        names: dict[str, str] = {}
        for row in rows:
            if row.name:
                names.setdefault(row.session_id.strip().lower(), row.name)
        return [{"session_id": caller.strip().lower(), "name": names.get(caller.strip().lower())}
                for caller in callers]

    def _cached_desktop_identity(self) -> capacity.DesktopIdentity:
        """Read-only advisory identity: a warm profile or conservative cached hints."""
        last = capacity.last_desktop_identity(self.store.query(
            "SELECT * FROM events WHERE kind=? ORDER BY event_id DESC LIMIT 8",
            (capacity.DESKTOP_IDENTITY_EVENT,))) or {}
        cached_at, cached = self._desktop_cache
        profile = (cached if cached is not _UNSET and
                   time.monotonic() - cached_at <= self.policy['caps']['reading_ttl_s'] else None)
        return capacity.desktop_identity(profile, cached_label=capacity.read_desktop_account(),
                                         last_label=last.get('label'))

    def _desktop_identity(self) -> capacity.DesktopIdentity:
        """C-10.3: who the Claude desktop app is, asked of its own credential.

        The profile endpoint is asked at most once per reading window, and only
        when a desktop login is actually recorded for this `HOME` or one was
        verified here before: an install with no desktop app never reaches for a
        keychain item it has no reason to read. `~/.claude.json` rides along as
        the hint C-10.3 calls it, never as the authority, and the last verified
        identity is kept in the store so an unanswerable profile still has
        something to compare a lane's label against. With no Claude lane enrolled
        there is nothing for a desktop identity to decide, and none is asked for.
        """
        hint = capacity.read_desktop_account()   # the cached ~/.claude.json hint (C-10.3), never the authority
        last = capacity.last_desktop_identity(self.store.query(
            "SELECT * FROM events WHERE kind=? ORDER BY event_id DESC LIMIT 8",
            (capacity.DESKTOP_IDENTITY_EVENT,))) or {}
        desktop = capacity.desktop_identity(self._desktop_profile(hint or last),
                                            cached_label=hint, last_label=last.get("label"))
        if desktop.verified and (last.get("identity") != desktop.identity
                                 or last.get("label") != desktop.label):
            self.store.add_event(capacity.DESKTOP_IDENTITY_EVENT,
                                 data={"identity": desktop.identity, "label": desktop.label,
                                       "observed_at": utcnow()})
        return desktop

    def _desktop_profile(self, wanted: Any) -> Any:
        """The desktop credential's profile, asked at most once per window.

        Only the network answer is cached: `~/.claude.json` is re-read every
        cycle, so an operator switching the desktop app's login is seen at once
        (C-10.3) even while the profile answer is still warm.
        """
        window = self.policy["caps"]["reading_ttl_s"]
        cached_at, cached = self._desktop_cache
        if cached is not _UNSET and time.monotonic() - cached_at <= window:
            return cached
        profile = None
        if wanted and self.store.one("SELECT 1 FROM lanes WHERE provider='claude' LIMIT 1"):
            try:
                probe = self.desktop_prober
                if probe is None:
                    probe = getattr(self._adapter("claude"), "probe_desktop_profile", None)
                profile = probe() if probe is not None else None
            except (AdapterError, OSError, subprocess.SubprocessError) as exc:
                self.log.debug("desktop profile unavailable: %s", type(exc).__name__)
        self._desktop_cache = (time.monotonic(), profile)
        return profile

    def _record_identity(self, lane_id: str, outcome: Outcome | None) -> None:
        """C-10.6: keep the adapter's identity finding on the lane row.

        The adapter decides; the daemon only remembers, so the scheduler can
        refuse a lane whose own credential proved to hold another account and an
        operator can see why in `subfleet lanes`.
        """
        finding = (outcome.evidence or {}).get("identity") if outcome else None
        status = IDENTITY_STATUS_BY_EVIDENCE.get((finding or {}).get("status") or "")
        if status is None:
            return
        row = self.store.one("SELECT identity,label,identity_status FROM lanes WHERE lane_id=?",
                             (lane_id,))
        if row is None or row["identity_status"] == IdentityStatus.MISMATCH.value:
            # C-10.6: a lane whose credential proved to hold another account is
            # not a candidate "until an operator re-enrols it". No later probe
            # clears that, however the endpoint answers next time; only
            # enrolment does, and C-1.3 gives that a new lane id.
            return
        values: dict[str, Any] = {}
        if row["identity_status"] != status.value:
            values["identity_status"] = status.value
        observed = (finding or {}).get("identity") or {}
        pair = (f"{observed['account_uuid']}:{observed['org_uuid']}"
                if observed.get("account_uuid") and observed.get("org_uuid") else None)
        if status is IdentityStatus.VERIFIED and pair and not row["identity"]:
            # C-1.4: a lane that carried only a label learns the identity its own
            # credential reported, once, so the next cycle compares uuids.
            values["identity"] = pair
            if observed.get("email") and not row["label"]:
                values["label"] = observed["email"]
        if values:
            self.store.update_lane(lane_id, **values)

    @staticmethod
    def _identity_binds(outcome: Outcome | None) -> bool:
        """C-10.6: may this outcome's evidence become capacity for its lane?"""
        finding = (outcome.evidence or {}).get("identity") if outcome else None
        status = IDENTITY_STATUS_BY_EVIDENCE.get((finding or {}).get("status") or "")
        return status not in (IdentityStatus.MISMATCH, IdentityStatus.UNVERIFIED)

    def _pick(self, job: dict, *, extra_exclusions: tuple[str, ...] = (), desktop=None,
              basis: dict | None = None):
        # C-6.3, C-11: one pure evaluation, on rows read in one snapshot off the
        # store lock (C-3.7). Desktop file I/O and the desktop profile request
        # happen before it (C-3.3, C-10.3). `basis`, when given, is told what the
        # reserving transaction needs to check the decision without evaluating it
        # again (`_route_stands`): the policy, the job as evaluated, the view, the
        # rows it was built from, the overrides held out, each lane's horizon
        # (`capacity.lane_horizons`: the first instant the clock alone could
        # change how that lane is judged) and the desktop.
        policy = self.policy
        exclusions = job.get("exclusions") or ()
        if isinstance(exclusions, str):
            exclusions = json.loads(exclusions)
        rows = self._capacity_rows(route=True)
        # The instant the view is built at: it keeps closures and labels readings
        # on it, and gives `evaluate` its whole second (C-6.3's clock check).
        instant = datetime.now(timezone.utc)
        view = self._capacity_view(desktop, rows, now=instant)
        context = rows["timers"]["overrides"]          # read once, in the view's snapshot (C-3.7)
        # At the view's clock, as `enrich_view` decided them: two clocks could put
        # an override's end between them, its readings relabelled stale there and
        # not held out here (review of 4f4edcd).
        overrides = {lane["lane_id"]: found for lane in view["lanes"]
                     if (found := self.timers.actions.confirmed_override(lane["lane_id"], now=view["now"],
                                                                         context=context))}
        view["readings"] = [row for row in view["readings"] if row["lane_id"] not in overrides]
        route_job = {**job, "exclusions": tuple(exclusions) + extra_exclusions, "policy_hash": self.policy_digest}
        decision = scheduler.evaluate(policy, view, route_job)
        if basis is not None:
            # Off the lock, so the check inside it compares one clock per lane.
            clocks = capacity.lane_horizons(view, reading_ttl_s=policy["caps"]["reading_ttl_s"],
                                            probe_reading_age_s=admission_settings(policy)["probe_reading_age_s"])
            basis.update(policy=policy, job=route_job, view=view, rows=rows, clocks=clocks, desktop=desktop,
                         desktop_in_use=view.get("desktop_in_use"), instant=instant, overrides={lane_id: (found["action_id"], found["weekly_reset_at"])
                                                     for lane_id, found in overrides.items()})
        return decision

    def _reset_demand(self) -> list[dict]:
        """C-23.16 (a), (b): the jobs held waiting for lane capacity, each judged as admission judges it.

        The reset-credit timer calls this from its own thread, so it reads and
        never writes, and asks nothing of the network (the cached desktop
        identity, not a profile request). A job counts only while it is
        `waiting` on `capacity`, is not being cancelled, its latest admission
        look evaluated its route and found no lane would take it
        (`_capacity_waits`, `lane_wait`), and admission's latest hold of it is
        for that same reason: the hold the pass now running gave it, if it has
        reached the job, else the last whole pass's. So a job submitted a moment
        ago, one a restart has not looked at yet, and one held at the door
        (`disk`, `machine-busy`), behind an older job, for a full fleet, a
        lease, a probe or a person is never the reason a credit is spent, from
        the moment that hold is made. Its lanes are the ones admission would
        try: the lanes its own earlier attempts exclude stay excluded, and a
        transient retry waiting for a slot on its own lane is waiting, not
        demand. Returned in admission order, each entry `actions.demand_verdict`
        of the job's decision now, plus its id and tier.

        The other-family rule (C-6.23) never adds a reason to spend, with consent
        or without. A review whose caller's family is known is demand only if it
        would also be demand on the plain review chain, in the same view. While a
        lane of the caller's family could take it there, it waits.
        """
        # The running passes' holds before the last whole pass's: a pass that ends
        # between the two reads is then seen whole, never as neither.
        running = [found.copy() for found in list(self._pass_holds.values()) if found is not None]
        holds = self._holds
        waits = self._capacity_waits.copy()         # one C call; admission replaces entries meanwhile

        def latest(job_id: str) -> dict:
            return next((found[job_id] for found in running if job_id in found), None) or holds.get(job_id) or {}
        # C-11.10: the holds in force read in the same snapshot as the rows, so a hold
        # committed before this read leaves its jobs out at once, before any pass has
        # looked at them again: a held job is no demand (T7).
        with self.store.snapshot():
            rows = self.store.query("SELECT * FROM jobs WHERE state='waiting' AND wait_reason='capacity' "
                                    "AND cancel_requested_at IS NULL ORDER BY created_at,rowid")
            held_now = self._task_holds_now()
        rows = [job for job in rows if (wait := waits.get(job["job_id"])) and wait.get("lane_wait")
                and latest(job["job_id"]).get("reason") == wait.get("label")
                and not self._demand_held(job, held_now)]
        if not rows:
            return []
        desktop = self._cached_desktop_identity()
        demand = []
        for job in scheduler.ordered_jobs(self.policy, rows):
            try:
                job = self._admission_model(job)
                previous, exclusions, retry = self._retry_pin(job)
                if retry and self._retry_waits_on_a_slot(retry, exclusions, desktop):
                    continue
                # C-9.5: as admission routes it, its capacity steer included.
                basis = {} if job.get("task") == "review" and job.get("caller_family") else None
                verdict = demand_verdict(self._pick(self._route_job(job, previous), extra_exclusions=exclusions,
                                                    desktop=desktop, basis=basis))
                if basis and verdict["verdict"] == "codex-demand":
                    # On the first look's own view: two views could each see a different lane shut.
                    verdict = demand_verdict(scheduler.evaluate(basis["policy"], basis["view"],
                                                                {**basis["job"], "caller_family": None}))
            except (*ROUTE_ERRORS, Unroutable, AdapterError):
                continue            # C-6.12: a route that cannot be evaluated is no demand
            demand.append({"job_id": job["job_id"], "tier": job["tier"], **verdict})
        return demand

    def _demand_held(self, job: dict, holds: dict[task_holds.HoldKey, dict]) -> bool:
        """C-11.10, C-23.16: whether a hold in force keeps `job`, so it is no reset-credit demand."""
        return self._task_hold_for(job, holds) is not None

    def _route(self, job: dict, **options):
        """C-6.12: `_pick` for admission. An evaluation that raises is this job's, not the pass's."""
        try:
            return self._pick(job, **options)
        except ROUTE_ERRORS as exc:
            raise Unroutable(exc) from exc

    def _needs_probe(self, decision, job: dict) -> bool:
        """C-6.12: `scheduler.probe_required`, which checks the job's authorization, for
        admission; and C-4.5, C-6.14: a job that has moved on from an `auth-dead` lane is
        never a pilot. On a lane not proven it waits for Subfleet's own probe (C-11.4),
        which runs on the lane's credential with none of the job's settings, so its
        `auth-dead` is the lane's (it disables the lane, C-23.44) and its answer proves
        the lane. Then a second `auth-dead` on a proven lane points at the job."""
        try:
            if scheduler.probe_required(decision, job):
                return True
        except ROUTE_ERRORS as exc:
            raise Unroutable(exc) from exc
        return bool(decision.chosen_lane and job.get("kind") != "turn"
                    and admission_settings(self.policy)["prove_idle_s"] is not None
                    and not self._lane_proven(decision.chosen_lane)
                    and self._moved_on_from(job["job_id"]))

    def _lane_proven(self, lane_id: str) -> bool:
        """C-6.14: has a model answered on `lane_id` within `admission.prove_idle_s`, now?"""
        idle = admission_settings(self.policy)["prove_idle_s"]
        last = self._lane_answers.get(lane_id)
        return idle is None or (last is not None and datetime.now(timezone.utc).timestamp() - last < idle)

    def _moved_on_from(self, job_id: str) -> int:
        """C-4.5: how many lane faults the job has moved on from (at most one)."""
        return sum(1 for row in self.store.query(
            "SELECT evidence_json,outcome_class FROM attempts WHERE job_id=? AND outcome_class='auth-dead'", (job_id,))
            if not_counted(row) == "lane_fault")

    def _continuation_manifest(self, job: dict) -> dict:
        """Read the recorded identity without submitting, settling or changing a job."""
        try:
            manifest = self._read_json(self.root / "jobs" / job["job_id"] / "manifest.json")
            if isinstance(manifest, dict):
                return manifest
        except (OSError, ValueError):
            pass
        message, fix = refusals.render("continuation-manifest-unreadable")
        raise AdapterError(message, fix=fix, reason="continuation-manifest-unreadable")

    def _admission_model(self, job: dict) -> dict:
        """C-11.11: rebind a continuation before checking its lane, demand or retry."""
        pin = job["pinned_model"]
        if job["kind"] == "turn":
            # Admission already checked the manifest. Demand and why read
            # plain job rows and must not run admission_hold's side effects.
            identity = job.get("turn_model")
            if identity is None:
                turn = self._continuation_manifest(job).get("turn")
                settings = turn.get("settings") if isinstance(turn, dict) else None
                if not isinstance(settings, dict) or not isinstance(settings.get("model"), str):
                    return job  # Older turn manifests may only have a job pin.
                identity = (turn.get("provider"), settings["model"])
            try:
                return {**job, "pinned_model": self.conversations.turn_model(*identity)}
            except ConversationError as exc:
                raise Unroutable(exc) from exc
        if job["kind"] in ("resume", "revive"):
            manifest = self._continuation_manifest(job)
            if job["kind"] == "resume":
                source = manifest.get("resume")
                if not isinstance(source, dict) or not source.get("model_id") or not source.get("native_session_id"):
                    raise AdapterError("resume source identity is missing",
                                       fix="resubmit the resume from the original job", reason="resume-identity-missing")
                model_id = source["model_id"]
                job = {**job, "native_session_id": source["native_session_id"]}
            else:
                model_id = manifest.get("revive_model_id")
            if model_id:
                short = _resume_pin(self.policy, pin, model_id, revive=job["kind"] == "revive")
                return {**job, "pinned_model": short, "continuation_id": self.policy["models"][short]["id"]}
        if pin:
            try:
                short = resolve_model(self.policy, pin, note=False)
            except PolicyError:
                return job  # C-6.12 handles an unknown pin.
            refusals.check_fresh_model(self.policy, short)
        return job

    def _retry_lanes(self, job: dict, previous: list[dict]) -> tuple[dict, dict, dict]:
        """Resolve earlier lanes once and retain the provider reason for each automatic exclusion."""
        roster = self._pin_roster() if previous else []
        follow = not job.get("unmeasured_reserve_reason")
        # Attempts on a lane and on its re-enrolled successor count as one lane.
        lane_of = {a["lane_id"]: scheduler.current_lane_id(roster, a["lane_id"], follow=follow) for a in previous}
        exclusions = {lane: "retry-limit" for a in previous if a["outcome_class"] == "limited"
                      for lane in (a["lane_id"], lane_of[a["lane_id"]])}
        transient: dict[str, int] = {}
        for a in previous:
            if a["outcome_class"] == "transient":
                lane = lane_of[a["lane_id"]]
                transient[lane] = transient.get(lane, 0) + 1
        exclusions.update({lane: "retry-transient" for old, current in lane_of.items()
                           if transient.get(current, 0) >= 2 for lane in (old, current)})
        return lane_of, transient, exclusions

    def _retry_pin(self, job: dict) -> tuple[list[dict], tuple[str, ...], dict | None]:
        """C-4.5: a job's attempts, the lanes they exclude, and the one-time retry pin.

        A `limited` attempt excludes its lane, and so does a second `transient`
        one. After a first `transient` attempt the job is tried once more on the
        same lane and model (C-9.5), while that pair can run at all
        (`_retry_pair_routable`); the pin is a job dict carrying the pair. An
        attempt whose model refused the job for capacity and steered it
        (`capacity_steer`, C-9.5) sets no pin: the same model on any lane would
        refuse it the same, and the job is routed as submitted, the model skipped
        while its steer lasts (`_capacity_steer`).
        """
        previous = self.store.list_attempts(job["job_id"])
        lane_of, transient, exclusions = self._retry_lanes(job, previous)
        last = _last_provider_attempt(previous)
        pin = None
        if (last and last["outcome_class"] == "transient" and transient[lane_of[last["lane_id"]]] == 1
                and not _capacity_steer_of(last["evidence_json"])):
            model = last["model_requested"]
            continuation = job.get("kind") == "resume" or bool(job.get("continuation_id"))
            if continuation:
                # A retired spelling can shadow an ordinary or a resume-only ID.
                model = _resume_pin(self.policy, job["pinned_model"], job.get("continuation_id", model))
            if self._retry_pair_routable(last, model, continuation=continuation):
                pin = {**job, "pinned_lane": last["lane_id"], "pinned_model": model}
        return previous, tuple(exclusions), pin

    def _capacity_steer(self, job: dict, previous: list[dict], now: datetime | None = None) -> dict[str, str]:
        """C-9.5, D-CAP1: the models this job's own attempts found at capacity whose steer has not
        ended at `now` (default: the wall clock), model id to the end of its steer: what admission
        hands `scheduler.prepare` as the job's `capacity_steer`, read once per look so a job's
        early evaluation and its reservation's check consult the same recorded steers at their own
        clocks (C-6.3). Empty for a job no
        steer applies to (`scheduler.capacity_steerable`). Only the job's own `transient` attempts
        count: one job's refusal moves no other job, and no lane or account is touched."""
        if not scheduler.capacity_steerable(job):
            return {}
        now = now or datetime.now(timezone.utc)
        steer: dict[str, str] = {}
        for attempt in previous:
            found = _capacity_steer_of(attempt.get("evidence_json")) if attempt.get("outcome_class") == "transient" else None
            if found is None or _epoch(found["until"]) is None or _epoch(found["until"]) <= now.timestamp():
                continue
            steer[found["model_id"]] = max(steer.get(found["model_id"], ""), found["until"])
        return steer

    def _route_job(self, job: dict, previous: list[dict]) -> dict:
        """C-9.5: `job` as admission routes it, carrying its live capacity steer when it has one."""
        steer = self._capacity_steer(job, previous)
        return {**job, "capacity_steer": steer} if steer else job

    def _retry_waits_on_a_slot(self, retry: dict, exclusions: tuple[str, ...], desktop) -> bool:
        """C-4.5, C-6.12: is the retry's lane refusing it only for want of a slot?

        The pinned pair is evaluated as admission would. A lane that would take
        it, or that is only full (in flight, the fleet or a parent at its cap, a
        probe holding it), keeps the retry. Anything else (the lane closed, the
        desktop login, excluded by the job, a latched credential, the floor, the
        reserve, a pair that cannot be evaluated) is not something a slot will
        end, and the pair was the daemon's choice, so the job routes as submitted.
        """
        try:
            decision = self._route(retry, extra_exclusions=exclusions, desktop=desktop)
        except Unroutable:
            return False
        if decision.chosen_lane:
            return True
        rejections = [row for evaluation in decision.evaluations for row in evaluation["rejections"]]
        return len(rejections) == 1 and set(rejections[0]["reasons"]) == {"no-slot"} \
            and rejections[0].get("slot_block") != "credential-latched"

    def _earlier_transients(self, conn, job_id: str, attempt: dict) -> int:
        """C-4.5: the job's earlier transient attempts on this attempt's lane.

        A lane and its re-enrolled successor are one lane here (C-11.2), so a
        retry that followed a re-enrolment is not a first transient again.
        """
        roster = self._pin_roster()
        here = scheduler.current_lane_id(roster, attempt["lane_id"])
        return sum(1 for (lane_id,) in conn.execute(
            "SELECT lane_id FROM attempts WHERE job_id=? AND outcome_class='transient' AND attempt_id!=?",
            (job_id, attempt["attempt_id"])) if scheduler.current_lane_id(roster, lane_id) == here)

    def _retry_pair_routable(self, attempt: dict, model: str, *, continuation: bool = False) -> bool:
        """C-4.5, C-6.12: could a transient attempt's lane and model be tried once more at all?

        A cheap roster and policy check, made on every pass because the pin sets
        the job's C-6.9 demand; `_retry_waits_on_a_slot` evaluates the pair when
        the job is due.

        The running policy must still resolve the model id (a current id or a
        `retired` alias), and the lane (or the lane a re-enrolment bound to its
        credential) must be enabled, v2-owned, not identity-blocked, and of that
        model's provider. A lane disabled since (auth-dead, a mismatch) is never
        re-enabled, and an id renamed or retired to another provider's model
        never resolves back: a retry pinned to either would never be placed.
        """
        try:
            short = resolve_model(self.policy, model, note=False)
            if not continuation and self.policy["models"][short].get("resume_only"):
                return False
            lane = scheduler.resolve_lane(self._pin_roster(), attempt["lane_id"])
        except ROUTE_ERRORS:                    # a PolicyError is a ValueError; the pass must not end here
            return False
        return bool(lane) and bool(lane.get("enabled", True)) and lane.get("owner") == "v2" \
            and not capacity.identity_blocked(lane) and self.policy["models"][short]["provider"] == lane["provider"]

    def _resume_lane(self, recorded: str, lane: Lane) -> bool:
        """C-12.3, C-11.2: may a resume recorded on `recorded` run on `lane`?

        Its own lane, or the lane a re-enrolment bound to the same credential
        (`resolve_lane` follows a disabled lane id there, as admission did): the
        native session lives under the credential's home, not under a lane id.
        """
        if recorded == lane.lane_id:
            return True
        try:
            found = scheduler.resolve_lane(self._pin_roster(), recorded, lane.provider)
        except scheduler.RouteError:
            return False
        return bool(found) and found["lane_id"] == lane.lane_id

    def _pin_roster(self) -> list[dict]:
        """C-11.2: the lanes a pin is resolved against, at submit, at recovery and in admission.

        The lanes `_pick` evaluates, as names go: each store row with its latest
        probe verdict merged in, exactly as `Timers.enrich_view` merges it into
        the capacity view, so a Codex lane carries the email its usage probe
        reported. On 2026-09-22 submit resolved against the bare store rows while
        admission resolved against the view. The readings are left out: a pin
        needs none, and a view costs about 50 ms on the live store, which every
        admission pass would pay.
        """
        return [{**row, **self.timers.metadata.get(row["lane_id"], {})} for row in self.store.lane_rows()]

    def submit(self, args: protocol.SubmitArgs, *, turn: dict | None = None) -> dict:
        # Called on a filesystem worker, never on the socket reader pool.
        # `turn` is the dispatcher's own block (C-26.1); nothing else passes it.
        if (args.kind == "turn") != (turn is not None):
            raise AdapterError("a turn job needs its conversation's turn block", code=7, reason="turn-block")
        if args.caller_family is not None and (type(args.caller_family) is not str or
                                               args.caller_family not in ("claude", "codex")):
            raise protocol.ProtocolError(refusals.HANDLER_MESSAGES["caller-family"][0], reason="caller-family")
        if type(args.allow_same_family) is not bool:
            raise protocol.ProtocolError("allow_same_family must be true or false", reason="invalid-args")
        if args.caller_session_kind is not None and (type(args.caller_session_kind) is not str or
                                                     args.caller_session_kind not in ("claude", "codex")):
            raise protocol.ProtocolError("caller_session_kind must be claude, codex or null", reason="invalid-args")
        if args.disk_gb is not None and not valid_disk_gb(args.disk_gb, disk_settings(self.policy)["max_stated_gb"]):
            raise protocol.request_error("invalid-disk-gb")
        if args.waiting_session is not None:
            import re
            if (args.kind != "dispatch" or not isinstance(args.waiting_session, str)
                    or not re.fullmatch(r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}",
                                        args.waiting_session)):
                raise protocol.InvalidWaitingSession()
            args = dataclasses.replace(args, waiting_session=args.waiting_session.lower())
        if ((args.review_subject is not None or args.review_round is not None) and args.task != "review"
                or args.review_round is not None and args.review_subject is None):
            raise protocol.ProtocolError(refusals.HANDLER_MESSAGES["review-fields"][0], reason="review-fields")
        if args.review_round is not None and (type(args.review_round) is not int or args.review_round < 1):
            raise protocol.ProtocolError(refusals.HANDLER_MESSAGES["review-round"][0], reason="review-round")
        if args.review_subject is not None:
            args = dataclasses.replace(args, review_subject=review_subject.normalize_subject(args.review_subject))
            if args.review_round is not None and args.review_round > 4:
                review_subject.refuse_limit(args.review_subject)
        if args.push_branch is not None and (args.task == "review" or args.kind == "gate-review"):
            raise AdapterError("reviews cannot publish", code=7, fix="omit --push-branch", reason="review-publish")
        if args.push_branch is not None and args.kind != "dispatch":
            raise AdapterError("host push is supported for dispatch jobs", code=7,
                               fix="submit a dispatch with --push-branch", reason="push-dispatch-only")
        with self._submit_lock:
            reason = args.unmeasured_reserve_reason
            if reason is not None:
                if not isinstance(reason, str) or not reason.strip() or len(reason) > 2000:
                    raise protocol.ProtocolError("unmeasured_reserve_reason must contain 1 to 2000 characters of reason/evidence", reason="reserve-reason")
                if args.kind != "dispatch" or not args.pinned_lane or not args.pinned_model:
                    raise protocol.ProtocolError("unmeasured reserve authorization requires a fresh dispatch with explicit pinned_lane and pinned_model", reason="reserve-dispatch")
            batch = self._batch_label(args.batch)
            resume = None
            # C-26.13: a resume or revive continues a native session, and a
            # conversation's session is continued only by its conversation, so
            # the twin the `native:` lease would merely serialize is refused
            # here. A resume's session is its source attempt's; a revive's is
            # `caller_session`.
            fence: tuple[str | None, str] | None = None
            resume_workspace = None
            retire_fence = None
            if args.kind == "resume":
                # C-12.12: decide access refusals before writing a retention
                # fence. The source's access and task are immutable. This
                # unfenced read is only for refusal; _resume_submission reads
                # the source again under the fence before using its artifacts.
                source = self.store.get_job(args.parent_job_id) if args.parent_job_id else None
                if source is not None:
                    if source.get("full_access"):
                        self._refuse_full_access(dataclasses.replace(
                            args, task=source["task"] or None, review_subject=source.get("review_subject")))
                    elif args.sandbox == FULL_ACCESS:
                        raise AdapterError("a resume keeps its source's access; its source is not a full-access job",
                                           code=7, fix="submit a new dispatch with -s danger-full-access",
                                           reason="full-access-resume")
                # d635: while the resume reads its source's job directory, and
                # until its own row pins the source (C-8.4 `parent`), retention
                # may not start retiring the source (review Astra 9). Not
                # `fence`, which is C-26.13's session fence just above.
                retire_fence = self._fence_resume(args)
                args, resume = self._resume_submission(args)
                # Where the resume starts is the source's, not the request's: it
                # stays out of the digest, so a resume retried across an upgrade
                # that began recording it is still the same request (C-6.2).
                resume_workspace = resume.pop("workspace", None)
                fence = (resume["native_session_id"], "resume")
            elif args.kind == "revive":
                fence = (args.caller_session, "revive")
            # C-6.2 before C-26.13: a session can become a conversation's after
            # its resume or revive was accepted (`conversation.open` with
            # `native` binds it at once), so a retry of that request is
            # answered from its job below, as C-6.2 answers every retry, and
            # admission fails the job if it has not launched. Only a request
            # the daemon has not accepted is refused here, before the rest of
            # validation, so the refusal is what a new request hears.
            accepted = bool(fence) and self._accepted_request(args.request_id)
            if fence and not accepted:
                self._refuse_conversation_session(*fence)
            # An empty task or tier is none: `evaluate` would reject '' on every
            # pass of a job submit had accepted (C-6.12).
            args = dataclasses.replace(args, task=args.task or None, tier=args.tier or None)
            # A resume takes its source's task, regardless of what its request
            # claimed above. Review metadata must match that effective task.
            if args.review_subject is not None and args.task != "review":
                raise protocol.ProtocolError(refusals.HANDLER_MESSAGES["review-fields"][0], reason="review-fields")
            from_policy = args.sandbox == protocol.POLICY_SANDBOX
            # C-12.12, D-FULL-ACCESS1: `danger-full-access` is how a caller asks; the
            # job is a writer like any other (`workspace-write`), marked full access.
            full_access = args.sandbox == FULL_ACCESS
            if full_access:
                # A resume was already checked, before fencing its source.
                if args.kind != "resume":
                    self._refuse_full_access(args)
                args = dataclasses.replace(args, sandbox=Sandbox.WORKSPACE_WRITE.value)
            try:
                ids.request_id(args.request_id)
                if not isinstance(args.exclusions, list) or any(not isinstance(name, str) for name in args.exclusions):
                    # C-6.12: admission merges these with lane ids, so each must be a name.
                    raise ValueError("exclusions must be a list of lane names")
                workdir = Path(args.workdir).expanduser().resolve(strict=True)
                if not workdir.is_dir():
                    raise ValueError("workdir must be a directory")
                if from_policy:
                    args = dataclasses.replace(args, sandbox=self._policy_sandbox(args))
                sandbox = Sandbox(args.sandbox)
                review_root = None
                if args.isolated_review:
                    from .adapters.isolation import validate_isolated_review
                    validate_isolated_review(sandbox, args.review_root)
                    review_root = str(Path(args.review_root).expanduser().resolve(strict=True))
                    if not Path(review_root).is_dir():
                        raise ValueError("review_root must be a directory")
                elif args.review_root:
                    raise ValueError("review_root requires isolated_review (-I)")
                if args.kind == "gate-review":
                    import re
                    if not args.pinned_model or not args.isolated_review:
                        raise ValueError("gate-review requires a pinned model and isolated_review")
                    if not isinstance(args.round_lease, str) or not re.fullmatch(
                            r"gate:[A-Za-z0-9][A-Za-z0-9._-]{0,127}:round:[1-9][0-9]*", args.round_lease):
                        raise ValueError("gate-review requires gate:<gate id>:round:<n> round_lease")
                    if self.root not in workdir.parents or git_head(workdir, timeout_s=self.policy["caps"]["workspace_git_timeout_s"]) is not None:
                        raise AdapterError("gate review cwd must be a neutral directory under the state root",
                                           fix="allocate the peer cwd under SUBFLEET_HOME outside any repository", reason="gate-review-cwd")
                elif args.round_lease:
                    raise ValueError("round_lease is reserved for gate-review jobs")
                if any(workdir == p or p in workdir.parents for p in (Path("/tmp"), Path("/private/tmp"))) and not args.allow_tmp:
                    raise AdapterError("workdir is under /tmp", fix="pass --allow-tmp or use a durable workdir", reason="workdir-tmp")
                if args.isolated_review and not self._accepted_request(args.request_id):
                    # D-REVIEW-CWD1 (C-23.2): a request the daemon has not accepted is
                    # refused here, after the gate checks above (a gate round's folder gets
                    # their hint) and before the prompt read, the git call and the
                    # dependency record below, so none of them runs for a broad folder. A
                    # retry of an accepted request goes on to the C-6.2 lookup.
                    from .adapters.isolation import review_places
                    review_places(review_root, workdir)
                # Only a regular file, never waiting in open(): a FIFO (or a device, which
                # never ends) named here held this submit, `_submit_lock` and every submit after.
                prompt = read_regular(Path(args.prompt_path).expanduser())
                try:
                    out = None
                    if args.out_path:
                        out = str(_resolve_output_path(Path(args.out_path).expanduser()))
                except (RuntimeError, OSError) as exc:
                    if isinstance(exc, OSError) and exc.errno != errno.ELOOP:
                        raise
                    raise AdapterError(f"cannot resolve output path: {exc}", code=7,
                                       fix="remove the symlink loop or choose a different -o path", reason="output-path") from exc
                if out and not Path(out).parent.is_dir():
                    raise ValueError("output directory must exist")
                push_remote = push_default = push_head = push_current = push_top = None
                if args.push_branch is not None and sandbox != Sandbox.WORKSPACE_WRITE:
                    # C-8.5: the job writes its bundle in its own workspace.
                    raise AdapterError("host push needs a writable job: it writes its bundle in its workspace",
                                       code=7, fix="pass -s workspace-write, or omit --push-branch", reason="push-read-only")
                if args.push_branch is not None:
                    push_remote, push_head, push_default, push_current, push_top = host_push.validate_submit(
                        workdir, args.push_branch, self.policy, self.root,
                        in_place=bool(args.in_place))
                if sandbox == Sandbox.WORKSPACE_WRITE and args.in_place and args.push_branch is not None:
                    if push_current in ("main", "master"):
                        raise AdapterError("writable in-place jobs require a feature branch", code=7,
                                           fix="choose a feature branch or omit --in-place", reason="push-in-place-main")
                elif sandbox == Sandbox.WORKSPACE_WRITE and args.in_place and not (turn and turn.get("allow_main")):
                    # C-13.2: the refusal is about where the job writes. A job that
                    # is not in place writes in a detached worktree the daemon cuts
                    # for it (C-6.6), wherever its caller happens to stand. A
                    # conversation a person allowed on main is exempt (C-26.10).
                    validate_writable_workdir(workdir, timeout_s=self.policy["caps"]["workspace_git_timeout_s"])
                head = push_head if args.push_branch is not None else git_head(
                    workdir, timeout_s=self.policy["caps"]["workspace_git_timeout_s"])
                if sandbox == Sandbox.WORKSPACE_WRITE and head is None and turn is None:
                    # C-26.10: an attended conversation may work outside git.
                    if from_policy:
                        # d261: never downgraded silently; the caller chooses.
                        where = ("this repository has no commit yet"
                                 if git_toplevel(str(workdir), timeout_s=self.policy["caps"]["workspace_git_timeout_s"])
                                 else "this directory is not a git repository")
                        raise AdapterError(f"{args.task or 'these'} jobs write by policy, and {where}",
                                           fix="commit a baseline or run it from a repository, or pass -s read-only "
                                               "to run it here without writing", reason="policy-workdir",
                                           details={"repository": where, "task": args.task})
                    raise AdapterError("writable jobs require a committed git repository", fix="initialize a feature branch and commit a baseline, or pass -s read-only", reason="writable-repository")
                copy_plan = copy_fallback = None
                if (from_policy and sandbox == Sandbox.WORKSPACE_WRITE and not args.in_place and turn is None
                        and head is not None and args.push_branch is None
                        and self._policy_entry(args) == "worktree-write"):
                    # D-SH1 round 6 (#221 review r1b, P2): a review in its own worktree
                    # sees what its caller sees, or reads the checkout in place. Decided
                    # here, before the job exists, so no sandbox is lowered after submit.
                    cap = self.policy["caps"]["workspace_git_timeout_s"]
                    try:
                        copy_plan = uncommitted.plan(git_toplevel(str(workdir), timeout_s=cap) or str(workdir),
                                                     head, scratch_root=self.root / "tmp", timeout_s=cap)
                    except uncommitted.CopyRefused as exc:
                        copy_fallback = str(exc)
                        args = dataclasses.replace(args, sandbox=Sandbox.READ_ONLY.value)
                        sandbox = Sandbox.READ_ONLY
                # C-6.5: an in-place job's hold is its checkout, not the directory
                # named by -C, so `/repo` and `/repo/sub` are one place to write. It is
                # spelled one way (`folders.canonical`, as a conversation's workspace
                # is): a folder outside git kept the case it was typed in, so
                # `~/Scratch` and `~/scratch` were two keys for one folder.
                # C-8.4, C-13.4: a read-only turn's folder is the same place a writable one's
                # target is, so retention can tell it is in use (`folders.READER`). Both are
                # spelled in one look (`_row_folder`), which also says whether admission must
                # find the folder again (`unspelled`), and admission spells it again before it
                # takes a row (`folders.present`). C-8.5: a push job's checkout top comes from
                # `host_push.validate_submit`, which read it without asking git, so it is
                # spelled as given and git is not run in that checkout here either; nor at
                # admission, since such a folder is never `unspelled`.
                named, unspelled = (self._row_folder(workdir, push_top)
                                    if (sandbox == Sandbox.WORKSPACE_WRITE and args.in_place) or turn is not None
                                    else (None, False))
                write_target = named if sandbox == Sandbox.WORKSPACE_WRITE and args.in_place else None
                read_folder = named if turn is not None and write_target is None else None
                # C-8.4: the folder any other detached job works in, spelled the same way:
                # where a read-only job runs, or the repository a worktree is cut from for a
                # writer that is not in place (`git worktree add` registers it there). Such
                # a job takes no lease on it, so admission reads retention's fence on it, and
                # on every folder above it, by string operations alone (`folders.retiring`).
                folder = read_folder or (folders.canonical(workdir) if turn is None and write_target is None else None)
                # C-8.4: what else the job needs while it has not ended, spelled the
                # same way: its review root, its `-o` path, and the git storage its
                # checkout uses (a linked checkout outside a tree can keep its
                # repository inside one). Admission reads retention's fence on each,
                # and retention keeps a tree any of them is in (`dependencies`).
                depends = dependencies.record(str(workdir), review_root=review_root, out_path=out)
                pin = args.pinned_model
                model = None
                revive_id = None
                revive_route = {}
                existing = self.store.one("SELECT * FROM jobs WHERE request_id=?", (args.request_id,))
                recorded = None
                revive_replay = False
                if args.kind == "revive" and args.caller_session:
                    if existing and existing["kind"] == "revive":
                        # A retry must not rediscover a different session model.
                        saved = self._continuation_manifest(existing)
                        if "revive_pin" in saved and saved["revive_pin"] == pin:
                            revive_replay = True
                            model = existing["pinned_model"]
                            if saved.get("revive_reason"):
                                revive_route = {"revive_model": model, "revive_reason": saved["revive_reason"]}
                    if not revive_replay:
                        from .sessions.revive import recorded_model
                        try:
                            recorded = recorded_model(args.caller_session)
                        except OSError:
                            recorded = None
                        recorded = recorded.removesuffix("[1m]") if isinstance(recorded, str) and recorded else None
                        if pin is None:
                            pin = recorded
                        elif isinstance(pin, str):
                            pin = pin.removesuffix("[1m]")
                if pin is not None and not revive_replay:
                    model = _pinned_model(self.policy, pin, resume, recorded=pin == recorded)
                    if args.kind == "revive":
                        routed_id = self.policy["models"][model]["id"]
                        if not recorded:
                            revive_route = {"revive_model": model, "revive_reason":
                                            f"the session model could not be read, routed to {model}"}
                        elif pin == recorded or routed_id == recorded:
                            # Store an ID even when the desktop recorded a short name.
                            revive_id = routed_id
                            if recorded in self.policy["retired"] and recorded != routed_id:
                                revive_route = {"revive_model": model, "revive_reason":
                                                f"the recorded model is retired, routed to {model}"}
                            elif args.pinned_model is None:
                                revive_route = {"revive_model": model, "revive_reason":
                                                f"the session's recorded model, routed to {model}"}
                        # A different explicit pin follows the fresh-work rules.
                        if pin != recorded and pin in self.policy["retired"] and pin != routed_id:
                            why = (f"operator substituted {args.pinned_model} for {recorded}" if recorded else
                                   f"the session model could not be read, requested {args.pinned_model}")
                            revive_route = {"revive_model": model, "revive_reason": f"{why}, routed to {model}"}
                if args.needs_shell is not None and type(args.needs_shell) is not bool:
                    raise ValueError("needs_shell must be true or false")
                if args.provider_qos is not None and (type(args.provider_qos) is not str
                                                      or args.provider_qos not in protocol.PROVIDER_QOS_REQUESTS):
                    raise ValueError("provider_qos must be " + " or ".join(protocol.PROVIDER_QOS_REQUESTS))
                needs_shell = job_needs_shell(self.policy, dataclasses.asdict(args))
                if args.task and args.task not in self.policy["chains"]:
                    raise ValueError(f"unknown task {args.task}")
                if args.tier and args.tier not in self.policy["tiers"]:
                    raise ValueError(f"unknown tier {args.tier}")
                if not model and not args.task and not args.pinned_lane:
                    raise ValueError("submit requires pinned_model, pinned_lane or task")
                # C-12.9: the MCP servers first, so the pin and the chain below see
                # a job that runs only where a launch starts them, on Claude.
                mcp_servers = claude_mcp.validate_names(args.mcp_servers or ())
                caps = self.policy["caps"]
                max_attempts = args.max_attempts if args.max_attempts is not None else caps["max_attempts"]
                max_wall_s = args.max_wall_s if args.max_wall_s is not None else caps["max_wall_s"]
                if not isinstance(max_attempts, int) or not 1 <= max_attempts <= caps["max_attempts"]:
                    raise ValueError("max_attempts must be positive and within policy caps")
                if not isinstance(max_wall_s, (int, float)) or not 0 < max_wall_s <= caps["max_wall_s"]:
                    raise ValueError("max_wall_s must be positive and within policy caps")
                # C-6.2: retain the pre-alias-fix normalization for accepted
                # resume retries. The digest can still resolve a key or retired
                # alias spelled like the source ID. Routing uses the model pinned
                # above, whose ID has already been checked against the source.
                digest_model = resolve_model(self.policy, resume["model_id"], note=False) if resume else model
                # C-6.2: hash ordinary pins as written. Reserve authorization
                # is bound to an enrolled lane id and always includes a model.
                lane = self._resolve_pin(args, model, reason) if reason is not None else None
                digest_pin = lane.lane_id if lane else args.pinned_lane
                # C-6.2: a change to resume-only cannot invalidate an accepted payload.
                replay = revive_replay or (existing and model and self.policy["models"][model].get("resume_only"))
                digest = ids.payload_digest(prompt, workdir=str(workdir), workdir_head=head,
                    task=args.task, tier=args.tier, pinned_model=digest_model, pinned_lane=digest_pin,
                    sandbox=FULL_ACCESS if full_access else sandbox.value, exclusions=args.exclusions, out_path=out,
                    allow_desktop=args.allow_desktop, policy_hash=existing["policy_hash"] if replay else self.policy_digest,
                    isolated_review=args.isolated_review, review_root=review_root,
                    round_lease=args.round_lease, resume=resume,
                    unmeasured_reserve_reason=reason, mcp_servers=mcp_servers,
                    push_branch=args.push_branch, push_remote=push_remote, needs_shell=needs_shell,
                    provider_qos=args.provider_qos, waiting_session=args.waiting_session,
                    disk_gb=args.disk_gb,
                    review_subject=args.review_subject, review_round=args.review_round,
                    allow_same_family=args.allow_same_family)
                if turn is not None:
                    # C-6.2 for turns: the message digest, not HEAD or the policy
                    # hash, so a restart can always re-bind the job (review IR-1).
                    digest = turn["digest"]
                # Caller attribution is outside the digest (C-6.21). Resolve
                # a replay before applying the family rules for new jobs (C-6.23).
                if existing:
                    if existing["payload_digest"] != digest:
                        # Named, so a caller settling a lost answer (C-16.3) learns
                        # which job holds the id without another round trip.
                        raise protocol.ProtocolError("request id already used with a different "
                                                     f"payload by job {existing['job_id']}", reason="different-payload",
                                                     details={"job_id": existing['job_id']})
                    return {"job_id": existing["job_id"], "request_id": args.request_id, "created": False,
                            **revive_route,
                            **self._where_it_writes(existing["job_id"], existing["sandbox"],
                                                    bool(existing.get("full_access")))}
                if model and resume is None and not revive_id and turn is None:
                    refusals.check_fresh_model(self.policy, model)
                if args.allow_same_family and args.parent_job_id and args.kind != "resume":
                    # C-6.23: a resume uses its parent field for the source job.
                    message, fix = refusals.HANDLER_MESSAGES["same-family-consent"]
                    raise AdapterError(message, code=7, fix=fix, reason="same-family-consent")
                if args.task == "review" and args.caller_family is not None:
                    if model is None:
                        # A bare lane pin needs a model as well as consent to
                        # authorize a review in the caller's own family.
                        same_family = bool(args.pinned_lane) and self._pin_family(args) == args.caller_family
                    else:
                        same_family = (self.policy["models"][model]["provider"] == args.caller_family
                                       and not args.allow_same_family)
                    if same_family:
                        message, fix = refusals.HANDLER_MESSAGES["review-same-family"]
                        raise AdapterError(message, code=7, fix=fix, reason="review-same-family")
                # C-11.2: resolve new lane pins as admission would, then store
                # the id so a roster change cannot make the pin ambiguous.
                if lane is None and args.pinned_lane:
                    lane = self._resolve_pin(args, model, reason)
                pinned_lane = lane.lane_id if lane else None
                if model:
                    task_model = model
                elif args.task:
                    chain = scheduler.mcp_chain(self.policy, routing_chain(self.policy, args.task,
                        self.policy["tiers"].index(args.tier or "standard"), caller_family=args.caller_family,
                        allow_same_family=args.allow_same_family), {"mcp_servers": mcp_servers})
                    task_model = chain[0] if chain else None
                else:
                    task_model = next(iter(fresh_models(self.policy, lane.provider)), None)
                if mcp_servers:
                    self._refuse_mcp(mcp_servers, sandbox, task_model, lane, turn)
                # C-6.23: a review whose policy names no other-family reviewer
                # from its tier up is accepted and waits, naming that family.
                awaiting_reviewer = task_model is None and not model and scheduler.required_review_family(
                    {"task": args.task, "caller_family": args.caller_family,
                     "allow_same_family": args.allow_same_family}) is not None
                if task_model is None and not awaiting_reviewer:
                    raise ValueError(f"pinned_lane: policy has no model for provider {lane.provider}")
                provider = (self.policy["models"][task_model]["provider"] if task_model
                            else lane.provider if lane else None)
                if lane and lane.provider != provider:
                    raise ValueError("pinned lane and model providers disagree")
                if needs_shell and provider and (model or lane) and not launch_has_shell(provider, sandbox):
                    raise AdapterError(f"needs a shell: {task_model} runs {sandbox.value} jobs without one",
                                       code=7, fix="pass -s workspace-write, or pin a Codex model",
                                       reason="needs-shell", details={"model": task_model, "sandbox": sandbox.value})
                if lane:
                    self._validate_home(lane)
                mcp_found = self._mcp_entries(args, mcp_servers, workdir, resume) if mcp_servers else None
                # C-8.4, C-6.5: the workdir is recorded in its one spelling, as far as each
                # name in it can be looked up now (a name that cannot stays as typed). Retention's
                # `worktree-in-use` pin compares recorded strings in SQL, so a queued job
                # whose workdir was typed in another case or Unicode form than its volume
                # stores (`stäte` in NFD under a tree spelled NFC) kept no tree: a writer or
                # turn waiting on retention's fence above it saw the tree deleted (review of
                # 5253faa2, P2). The digest keeps the path as resolved, so a request
                # submitted again is the same payload whichever build accepted it first.
                recorded_workdir = folders.canonical(workdir)
            except SalvageError as exc:
                # C-6.8: nothing was submitted, so the caller retries; a timed-out
                # `rev-parse` must not read as "not a repository" or "not on main".
                self.log.warning("submit could not inspect %s: %s", args.workdir, refusals.scrubbed_words(exc))
                raise AdapterError(f"could not inspect the workdir: {exc}", code=int(Exit.OPERATIONAL),
                                   fix="submit again; raise caps.workspace_git_timeout_s if this repository is slow", reason="inspect-workdir") from exc
            except (OSError, ValueError, TypeError, RuntimeError) as exc:
                # An argument refusal: the wire reads its template (C-25.7); the
                # words stay with the exception for its direct callers.
                raise protocol.ProtocolError(str(exc), reason="invalid-args") from exc
            if args.isolated_review:
                # D-REVIEW-CWD1 (C-23.2): again after the C-6.2 lookup, for a request whose
                # job was there at the first check and is gone now (retention pruned it). A
                # request accepted before these checks was answered with its job, whose
                # launch refuses, just above. Before the dry run. `broad_folder` raises
                # nothing of its own.
                from .adapters.isolation import review_places
                review_places(review_root, workdir)
            if fence and accepted:
                # The accepted job is gone (retention pruned it since the check
                # above), so this request makes a new job after all.
                self._refuse_conversation_session(*fence)
            job_id = ids.job_id(args.name or args.task or model,
                                existing=[r["job_id"] for r in self.store.query("SELECT job_id FROM jobs")])
            jobdir = self.root / "jobs" / job_id
            values = dataclasses.asdict(args)
            for k in ("allow_tmp", "no_preamble", "dry_run", "batch", "pinned_provider", "caller_session_kind"):
                values.pop(k)
            values.update(job_id=job_id, state="queued", payload_digest=digest, needs_shell=needs_shell,
                          workdir=recorded_workdir, workdir_head=head, out_path=out,
                          push_remote=push_remote, push_default_branch=push_default,
                          pinned_model=model, pinned_lane=pinned_lane, prompt_path=str(jobdir / "prompt.md"),
                          exclusions=json.dumps(sorted(args.exclusions)), policy_hash=self.policy_digest,
                          max_attempts=max_attempts, max_wall_s=max_wall_s, created_at=utcnow(),
                          mcp_servers=json.dumps(list(mcp_servers)), full_access=int(full_access))
            values["review_root"] = review_root
            if args.dry_run:
                return {"dry_run": True, "decision": decision_rows(       # C-9.6 (review r2 of #263, P3-2)
                    dataclasses.asdict(self._pick(values, desktop=self._desktop_identity())))}
            # C-3.3: the instance and worktree questions need `ps` and `git`, so
            # they are answered here, under the submit lock and outside the
            # transaction; the transaction below re-checks with SQL alone.
            output_claim = (resource_leases.OutputClaim.prepare(self.store.query, out, census=True) if out else None)
            instance = (self._caller_instance(args.caller_pid)
                        if sandbox == Sandbox.WORKSPACE_WRITE and args.caller_session else None)
            if turn is None:
                by_policy = from_policy and sandbox == Sandbox.WORKSPACE_WRITE
                try:
                    cleared = self._writable_precheck({**values, "caller_session_kind": args.caller_session_kind},
                                                      instance, write_target)
                except AdapterError as exc:
                    if not by_policy:
                        raise
                    raise _written_by_policy(exc, args.task) from exc
                try:
                    self._validate_conflicts(values, cleared, write_target, output_claim)
                except AdapterError as exc:
                    # Only the writers' refusals: a read-only job would meet the
                    # others (a cancelled parent, a held output path) all the same.
                    if not by_policy or not self._read_only_clears(values, write_target, output_claim):
                        raise
                    raise _written_by_policy(exc, args.task) from exc
            else:
                # C-26.1, IR-12: a turn waits for its workspace at admission (a
                # detached writer's `worktree:` lease, C-24.5), it is never refused here.
                cleared = None
            if mcp_servers and mcp_found is None:
                # Only a retry of an accepted request gets here without entries
                # (`_mcp_entries`), and only when its job was pruned meanwhile.
                raise AdapterError(f"--mcp {', '.join(mcp_servers)}: the workdir no longer offers them",
                                   code=int(Exit.INVALID_INPUT), fix="submit with a new request id", reason="mcp-workdir-changed")
            jobdir.mkdir(mode=0o700)
            self._publish("prompt", jobdir / "prompt.md", prompt)
            if mcp_servers:
                # C-12.9: the entries every attempt and resume of this job starts.
                self._publish("mcp-config", jobdir / claude_mcp.JOB_CONFIG_NAME,
                              json_bytes(mcp_found["document"]))
            manifest = {"job": values}
            if mcp_servers:
                manifest["mcp"] = mcp_found["sources"]
            if batch:
                manifest["batch"] = batch
            if resume:
                manifest["resume"] = resume
            if revive_id:
                manifest["revive_model_id"] = revive_id
            if args.kind == "revive":
                manifest["revive_pin"] = args.pinned_model
                if revive_route:
                    manifest["revive_reason"] = revive_route["revive_reason"]
            if turn is not None:
                manifest["turn"] = turn
            note = b""
            copied = None
            if copy_plan is not None:
                try:
                    copied = uncommitted.keep(copy_plan, jobdir)
                except uncommitted.CopyRefused as exc:
                    shutil.rmtree(jobdir, ignore_errors=True)
                    raise AdapterError(f"the caller's uncommitted files changed while they were copied: {exc}",
                                       code=int(Exit.OPERATIONAL), fix="submit again",
                                       reason="uncommitted-copy") from None
                manifest["uncommitted"] = copied
            elif copy_fallback is not None:
                manifest["uncommitted"] = {"fallback": copy_fallback}
            if resume_workspace:
                # Review B-2: a resume starts where its source started (`_launch_dir`).
                manifest["workspace"] = resume_workspace
            if sandbox == Sandbox.WORKSPACE_WRITE and not args.in_place and turn is None and head is not None:
                # C-6.6: the worktree is cut at admission; where it will be and where
                # in it the job starts (the caller's place in the repository) are
                # known now.
                cap = self.policy["caps"]["workspace_git_timeout_s"]
                try:
                    top = str(push_top) if push_top else git_toplevel(str(workdir), timeout_s=cap) or str(workdir)
                    # C-6.20: the job can wait with no tree while this checkout goes (`_tree_git`).
                    common = None if args.push_branch is not None else git_common_dir(str(workdir), timeout_s=cap)
                except SalvageError as exc:
                    # C-6.8: exit 1 with nothing stored, as the checks above; only
                    # the prompt has been written, under a job id nobody was given.
                    shutil.rmtree(jobdir, ignore_errors=True)
                    self.log.warning("submit could not inspect %s: %s", args.workdir, refusals.scrubbed_words(exc))
                    raise AdapterError(f"could not inspect the workdir: {exc}", code=int(Exit.OPERATIONAL),
                                       fix="submit again; raise caps.workspace_git_timeout_s if this repository is slow", reason="inspect-workdir") from exc
                prefix = (None if args.push_branch is not None else _git_prefix(str(workdir), cap)) or os.path.relpath(os.path.realpath(workdir),
                                                                            os.path.realpath(top))
                if _outside(prefix):
                    prefix = "."        # outside the checkout as far as can be told: the top
                worktree = self.root / "worktrees" / job_id
                place = ""
                if prefix != ".":
                    held = None if args.push_branch is not None else _commit_holds_dir(top, head, prefix, cap)
                    template = {True: WORKSPACE_PLACE, False: WORKSPACE_PLACE_UNCOMMITTED}.get(held,
                                                                                            WORKSPACE_PLACE_UNCHECKED)
                    place = template.format(top=top, prefix=prefix, worktree=worktree, head=head[:12])
                    if held is False:
                        # Review B-4: the worktree will not hold it; start at the top.
                        prefix = "."
                manifest["workspace"] = {"worktree": str(worktree), "prefix": prefix,
                                         **({"common_dir": common} if common else {})}
                note = (WORKSPACE_NOTE_UNCOMMITTED.format(worktree=worktree, top=top, head=head[:12], place=place,
                                                          files=copied["files"])
                        if copied else WORKSPACE_NOTE.format(worktree=worktree, top=top, head=head[:12],
                                                             place=place)).encode()
                if args.push_branch is not None:
                    note = note.replace(b"Subfleet keeps what you changed here as a git ref under refs/subfleet-salvage/ in that repository.",
                                        b"Subfleet accepts committed work only through your push bundle.")
            if args.push_branch is not None:
                # C-8.5 (review P1-1): inside the directory the job starts in, the
                # one place a Codex workspace-write sandbox lets it write.
                root = workdir if args.in_place else self.root / "worktrees" / job_id
                bundle = root.joinpath(*host_push.BUNDLE_PATH)
                note += (f"Host push requested to {args.push_branch}. Commit your work, then from {root} write a "
                         f"full bundle of exactly HEAD: mkdir -p {host_push.BUNDLE_PATH[0]} && git bundle create "
                         f"{host_push.BUNDLE_RELATIVE} HEAD (if you commit in .git-local, pass --git-dir=.git-local "
                         f"--work-tree=. to that git). The bundle's absolute path is {bundle}, also in "
                         f"$SUBFLEET_PUSH_BUNDLE; never commit {host_push.BUNDLE_PATH[0]}/. It must be a regular "
                         "file in a plain directory, not a symlink, with no prerequisites or other refs. The host "
                         "refuses .github/ changes, submodules, absolute or '..' or chained symlinks, rewritten "
                         "history, and policy size/count limits; a refusal keeps the job accepted for a human or "
                         "hub push.\n\n").encode()
            if args.isolated_review and args.kind != "gate-review":
                # D-REVIEW-CWD1: before any other note, with or without --no-preamble.
                # Both folders in the one spelling the daemon records (`folders.canonical`).
                note = REVIEW_ROOT_NOTE.format(root=note_path(folders.canonical(review_root)),
                                               cwd=note_path(recorded_workdir)).encode() + note
                manifest["review_root_note"] = True
            # C-12.11: every `--task review` job, whatever its sandbox or
            # `--no-preamble`. Not a gate round (kind `gate-review`, no task):
            # its peer prompt allows no text outside the verdict sentinels.
            review = is_review_job({"task": args.task, "kind": args.kind})
            preamble = review or (sandbox == Sandbox.WORKSPACE_WRITE and not args.no_preamble)
            if review or sandbox == Sandbox.WORKSPACE_WRITE:
                manifest["preamble"] = preamble
            if preamble or note:
                # Review B-3: `--no-preamble` drops the template, never the note on
                # where the job may write.
                prepared_path = jobdir / "prompt.prepared.md"
                if not review:
                    template = WRITE_PREAMBLE
                elif sandbox == Sandbox.WORKSPACE_WRITE:
                    template = REVIEW_PREAMBLE
                else:
                    template = REVIEW_PREAMBLE_READ_ONLY
                self._publish("prompt-prepared", prepared_path,
                              (template.encode() if preamble else b"") + note + prompt)
                manifest["prepared_prompt_path"] = str(prepared_path)
            self._publish("manifest", jobdir / "manifest.json", json_bytes(manifest))
            # Keep the public job shape in the manifest. Only the SQL row
            # packs the two immutable submit options together (store.job_flags).
            if (peak := values.pop("disk_gb")) is not None:
                values["mcp_servers"] = json.dumps({"mcp_servers": mcp_servers, "disk_gb": peak})
            authorization = ({"unmeasured_reserve_authorization": {
                "lane_id": pinned_lane, "model_id": self.policy["models"][model]["id"],
                "reason": reason}} if reason is not None else None)
            submitted = {**(authorization or {}),
                         **({"pin": {"requested": args.pinned_lane, "lane_id": pinned_lane}}
                            if args.pinned_lane and args.pinned_lane != pinned_lane else {}),
                         **({"caller_instance": instance} if instance else {}),
                         **caller_attribution(args),
                         **({"write_target": write_target} if write_target else {}),
                         **({"folder": folder} if folder else {}),
                         "depends": depends,
                         **({"unspelled": True} if unspelled else {}),
                         **({"batch": batch} if batch else {}),
                         **({"mcp": mcp_found["sources"]} if mcp_servers else {}),
                         **({"uncommitted": manifest["uncommitted"]} if "uncommitted" in manifest else {})}
            try:
                with self.store.transaction("job.submitted", job_id=job_id, data=submitted or None) as tx:
                    # Recheck the parent in the same transaction as insertion so a
                    # concurrent parent cancellation cannot leave an uncancelled child.
                    if turn is None:
                        self._validate_conflicts(values, cleared, write_target, output_claim)
                    if args.review_subject is not None:
                        values["review_round"] = review_subject.assign_round(tx, args.review_subject, args.review_round)
                    columns = ",".join(values)
                    tx.execute(f"INSERT INTO jobs ({columns}) VALUES ({','.join('?' for _ in values)})", tuple(values.values()))
                    if retire_fence is not None:
                        tx.execute("DELETE FROM leases WHERE lease_key=? AND holder=?", retire_fence)
            except protocol.ProtocolError as exc:
                if exc.reason in ("review-round-limit", "review-round-held"):
                    # Allocation is serialized after artifact preparation (C-3.3).
                    # A refused round owns no job: leave no directory that could
                    # block the next submission from using this generated id.
                    assert jobdir.parent == self.root / "jobs" and not jobdir.is_symlink()
                    shutil.rmtree(jobdir)
                raise
            self._notify()
            return {"job_id": job_id, "request_id": args.request_id, "created": True,
                    **revive_route, **self._where_it_writes(job_id, sandbox.value, full_access)}

    def _resolve_pin(self, args: protocol.SubmitArgs, model: str | None, reason: str | None) -> Lane:
        """C-11.2: the lane a submitted pin names, resolved once, as admission would.

        The job's provider (its model's, else its task's first model at its tier)
        narrows a name both providers answer to; with neither, the flag's does
        (`-a` a Claude account, `-H` a Codex home). A name given with `-a` or
        `-H` names a lane of that flag's provider only, so a model of the other
        is refused, as v1 refused `-a` with a Codex model; a lane id says its
        own provider. A retry of an accepted request (C-6.2) whose name no
        longer resolves to one lane is answered from the lane it was accepted
        on, and its digest then decides.
        """
        job_provider = scheduler.pin_provider(self.policy, {"pinned_model": model, "task": args.task, "tier": args.tier,
                                                            "mcp_servers": list(args.mcp_servers or ()),
                                                            "caller_family": args.caller_family,
                                                            "allow_same_family": args.allow_same_family})
        roster = self._pin_roster()
        flag = args.pinned_provider if args.pinned_provider in ("claude", "codex") else None
        if flag and not any(lane["lane_id"] == args.pinned_lane for lane in roster):
            if job_provider and job_provider != flag:
                raise ValueError(f"pinned_lane: {args.pinned_lane!r} was given as a {flag} lane "
                                 f"({'-a' if flag == 'claude' else '-H'}), and this job's model runs on "
                                 f"{job_provider}; pin a {job_provider} lane or its lane id")
            roster = [lane for lane in roster if lane["provider"] == flag]
        try:
            found = scheduler.resolve_lane(roster, args.pinned_lane, job_provider or flag,
                                           follow=reason is None)
        except scheduler.RouteError:
            found = None
            if not self._accepted_pin(args.request_id):
                raise
        found = found or self._accepted_pin(args.request_id)
        lane = self.store.get_lane(found["lane_id"]) if found else None
        if not lane:
            raise ValueError(f"unknown lane {args.pinned_lane}")
        return lane

    def _pin_family(self, args: protocol.SubmitArgs) -> str | None:
        """C-6.23: the provider of the lane a submission pins, when it is known:
        the enrolled lane of that exact id, else the `-a`/`-H` flag's provider."""
        lane = next((row for row in self._pin_roster() if row["lane_id"] == args.pinned_lane), None)
        if lane is not None:
            return lane["provider"]
        return args.pinned_provider if args.pinned_provider in ("claude", "codex") else None

    def _policy_entry(self, args: protocol.SubmitArgs) -> str | None:
        """C-11.1: the `permissions` entry a submit that named no sandbox reads."""
        permissions = self.policy.get("permissions") or {}
        return permissions.get(args.task or "") or permissions.get("*")

    def _policy_sandbox(self, args: protocol.SubmitArgs) -> str:
        """d261, C-11.1: the sandbox a submit that named none gets. The policy's
        `permissions` entry for the task, else its `*` entry, else read-only; an
        isolated review and a gate round read only, whatever the policy says."""
        permissions = self.policy.get("permissions") or {}
        chosen = permissions.get(args.task or "") or permissions.get("*")
        needs_git = chosen == "worktree-write" and not (
            args.in_place or args.isolated_review or args.kind == "gate-review")
        committed = needs_git and git_head(Path(args.workdir).expanduser(),
            timeout_s=self.policy["caps"]["workspace_git_timeout_s"]) is not None
        return resolve_sandbox(self.policy, protocol.POLICY_SANDBOX, task=args.task,
                               in_place=args.in_place, git=committed,
                               isolated=args.isolated_review, gate=args.kind == "gate-review")

    def _accepted_request(self, request_id: Any) -> bool:
        """C-6.2: whether a job already holds `request_id`, so this submit is a retry."""
        return isinstance(request_id, str) and self.store.one(
            "SELECT 1 FROM jobs WHERE request_id=?", (request_id,)) is not None

    def _refuse_mcp(self, names: tuple[str, ...], sandbox: Sandbox, task_model: str | None,
                    lane: Lane | None, turn: dict | None) -> None:
        """C-12.9, C-6.5: a job that names MCP servers is refused unless a launch
        will start them: a writable Claude launch. It is never accepted without
        them, and a read-only job never gains them."""
        listed = ", ".join(names)
        if turn is not None:
            raise ValueError("a conversation turn names no MCP servers; its settings decide them (C-12.9)")
        if sandbox != Sandbox.WORKSPACE_WRITE:
            raise AdapterError(f"--mcp {listed}: a read-only job starts no MCP servers (C-12.9)",
                               fix="pass -s workspace-write for a job that needs them, or drop --mcp", reason="mcp-read-only")
        provider = lane.provider if lane else (self.policy["models"][task_model]["provider"] if task_model else None)
        if provider != scheduler.MCP_PROVIDER:
            where = (f"this job runs on {provider}" if provider
                     else "this job's chain from its tier has no Claude model")
            raise AdapterError(f"--mcp {listed}: only a Claude launch starts MCP servers, and {where} (C-12.9)",
                               fix="pin a Claude model (-m opus, -m sonnet) or a --tier whose chain has one, "
                                   "or drop --mcp", reason="mcp-provider" if provider else "mcp-chain",
                               details={"provider": provider})

    def _mcp_entries(self, args: protocol.SubmitArgs, names: tuple[str, ...], workdir: Path,
                     resume: dict | None) -> dict | None:
        """C-12.9: the entries of the named servers and where each came from.

        Found as Claude Code would find them for the workdir (`claude_mcp`); a
        resume takes its source's entries unchanged instead. An unknown name is
        exit 2. A retry of an accepted request (C-6.2) needs no source lookup:
        its digest still gates the existing response, and its job already has
        its own entries, whatever its source files say now. None then.
        """
        if self._accepted_request(args.request_id):
            return None
        if resume is not None:
            return self._resumed_mcp(resume["source_job_id"], names)
        found = claude_mcp.resolve(workdir, names)
        return {"document": claude_mcp.config_document(found), "sources": claude_mcp.sources(found)}

    def _resumed_mcp(self, source_id: str, names: tuple[str, ...]) -> dict:
        """C-12.9: a resume starts its source's MCP servers, from the source's own copy."""
        path = self.root / "jobs" / source_id / claude_mcp.JOB_CONFIG_NAME
        try:
            servers = json.loads(read_regular(path, 4 << 20))["mcpServers"]
            entries = {name: servers[name] for name in names}
            if not all(isinstance(entry, dict) for entry in entries.values()):
                raise ValueError("an entry is not an object")
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise AdapterError(f"resume: the MCP servers {source_id} named ({', '.join(names)}) cannot be read "
                               f"from {path}: {exc}", fix="submit a fresh job naming them with --mcp", reason="resume-mcp-unreadable") from None
        recorded = (self._read_json(self.root / "jobs" / source_id / "manifest.json") or {}).get("mcp")
        recorded = recorded if isinstance(recorded, dict) else {}
        return {"document": claude_mcp.config_document(entries),
                "sources": {name: recorded.get(name) or {"source": str(path)} for name in names}}

    def _accepted_pin(self, request_id: str) -> dict | None:
        """The lane an already accepted request was pinned to, when that is a lane id (C-6.2)."""
        row = self.store.one("SELECT pinned_lane FROM jobs WHERE request_id=?", (request_id,))
        return {"lane_id": row["pinned_lane"]} if row and row["pinned_lane"] and self.store.get_lane(row["pinned_lane"]) else None

    def _fence_resume(self, args: protocol.SubmitArgs) -> tuple[str, str] | None:
        """Hold `retire:<source>` for this resume, or refuse it while retention is
        retiring the source (d635). The job's insert releases the fence; one a
        refused or retried submit leaves is stale, and any resume fence found here
        is (submits are serialized by the submit lock), as is one retention finds
        older than `retention.FENCE_STALE_S`."""
        if not args.parent_job_id:
            return None
        key, holder = f"retire:{args.parent_job_id}", f"resume:{args.request_id}"
        with self.store.transaction("retention.fenced", data={"lease_key": key}) as tx:
            tx.execute("DELETE FROM leases WHERE lease_key LIKE 'retire:%' AND holder LIKE 'resume:%'")
            row = tx.execute("SELECT holder FROM leases WHERE lease_key=?", (key,)).fetchone()
            if row:
                raise AdapterError(f"resume refused: {args.parent_job_id} is being archived by retention",
                                   code=int(Exit.OPERATIONAL), fix="retry in a minute", reason="resume-retention",
                                   details={"job_id": args.parent_job_id})
            tx.execute("INSERT INTO leases(lease_key,holder,acquired_at) VALUES(?,?,?)", (key, holder, utcnow()))
        return key, holder

    def _resume_submission(self, args: protocol.SubmitArgs) -> tuple[protocol.SubmitArgs, dict]:
        """Resolve the native session on its original lane before persisting a resume."""
        if not args.parent_job_id:
            raise protocol.ProtocolError("resume requires its source parent_job_id", reason="resume-parent")
        source = self._job(args.parent_job_id)
        if source["kind"] == "turn":
            # C-26.3, C-26.13: a turn's session is its conversation's; the next
            # turn, not a detached resume, is how it continues.
            raise AdapterError(
                f"resume refused: {source['job_id']} is a conversation turn, and a "
                "conversation's session continues only in its conversation",
                code=7, fix=CONVERSATION_FIX, reason="resume-conversation", details={"job_id": source['job_id']})
        if source["state"] not in TERMINAL or self.store.one(
                "SELECT 1 FROM attempts WHERE job_id=? AND state IN "
                "('reserved','starting','running','finalizing','quarantined')", (source["job_id"],)):
            raise AdapterError("source job is still active or quarantined",
                               fix="wait for its completion or resolve containment before resuming", reason="resume-source-active")
        if source["isolated_review"]:
            raise AdapterError("isolated review cannot resume a contextual session",
                               fix="submit a fresh isolated review job", reason="isolation-resume")
        attempt = (self.store.get_attempt(source["accepted_attempt_id"])
                   if source["accepted_attempt_id"] else self.store.one(
                       "SELECT * FROM attempts WHERE job_id=? ORDER BY seq DESC LIMIT 1", (source["job_id"],)))
        if not attempt:
            raise AdapterError("source job has no provider attempt", fix="submit a fresh job", reason="resume-no-attempt")
        native = attempt["native_session_id"] or self._legacy_resume_identity(attempt)
        if not native:
            raise AdapterError("source attempt has no recorded native session", fix="submit a fresh job", reason="resume-no-session")
        # C-26.13: a detached job's session a person has since opened as a
        # conversation (`conversation.open` with `native`) is the conversation's.
        # `submit` refuses it, after C-6.2's retry check (`_accepted_request`).
        # A continuation belongs to the source execution workspace, even when
        # that was an allocated worktree containing uncommitted provider work.
        # Independent allows continuing a cancelled source without reviving its
        # parent's old cancellation request (C-7.3).
        # C-12.9: a resume starts exactly the MCP servers its source did (none
        # unless it named some); it cannot add, drop or swap one.
        recorded = scheduler.job_mcp_servers(source)
        try:
            asked = claude_mcp.validate_names(args.mcp_servers or ())
        except ValueError as exc:
            raise protocol.ProtocolError(str(exc), reason="invalid-args") from exc
        if asked and asked != recorded:
            raise AdapterError(f"a resume starts its source's MCP servers ({', '.join(recorded) or 'none'}), "
                               f"not {', '.join(asked)} (C-12.9)",
                               fix="resume without --mcp, or submit a fresh job naming the servers it needs", reason="resume-mcp-mismatch")
        source_manifest = self._read_json(self.root / "jobs" / source["job_id"] / "manifest.json") or {}
        preamble = source_manifest.get("preamble")
        if preamble is None:
            # A source submitted before the manifest said: its prepared prompt did.
            preamble = (self.root / "jobs" / source["job_id"] / "prompt.prepared.md").is_file()
        # Validate the source's effective task before inheriting its fields;
        # otherwise a forged review request could silently shed invalid fields.
        if source["task"] != "review" and (args.review_subject is not None or args.review_round is not None):
            raise protocol.ProtocolError(refusals.HANDLER_MESSAGES["review-fields"][0], reason="review-fields")
        # C-12.4: the short name hints at the effort. Leave the source intact (C-23.32).
        evidence = json.loads(attempt["evidence_json"] or "{}")
        pinned_model = _resume_pin(self.policy, evidence.get("model_short") if isinstance(evidence, dict) else None,
                                   attempt["model_requested"])
        args = dataclasses.replace(args, workdir=source["worktree"] or source["workdir"],
            sandbox=FULL_ACCESS if source.get("full_access") else source["sandbox"],
            in_place=source["sandbox"] == "workspace-write",
            pinned_lane=attempt["lane_id"], pinned_model=pinned_model,
            task=source["task"], tier=source["tier"], allow_desktop=bool(source["allow_desktop"]),
            review_subject=source.get("review_subject"), review_round=source.get("review_round"),
            exclusions=json.loads(source["exclusions"] or "[]"),
            needs_shell=(args.needs_shell if args.needs_shell is not None else bool(source.get("needs_shell"))),
            independent=True, allow_tmp=True, no_preamble=not preamble, mcp_servers=list(recorded))
        resume = {"source_job_id": source["job_id"], "source_attempt_id": attempt["attempt_id"],
                  "native_session_id": native, "lane_id": attempt["lane_id"],
                  "model_id": attempt["model_requested"]}
        prefix = self._source_launch_prefix(source, attempt, source_manifest)
        if prefix not in (None, "."):
            # Review B-2: the session was made in the source's place in its
            # worktree; Claude finds it, and its transcript, from that directory.
            resume["workspace"] = {"worktree": source["worktree"], "prefix": prefix}
        return args, resume

    def _source_launch_prefix(self, source: dict, attempt: dict, source_manifest: dict) -> str | None:
        """Where in its worktree the resumed attempt started: the `cwd` its launch
        recorded, or, for an attempt launched before that was kept, the place its
        manifest named. None outside an allocated worktree."""
        if not source["worktree"]:
            return None
        launch = self._read_json(self.root / "jobs" / attempt["attempt_id"] / "launch.json") or {}
        if isinstance(launch.get("cwd"), str):
            prefix = os.path.relpath(os.path.realpath(launch["cwd"]), os.path.realpath(source["worktree"]))
            return None if _outside(prefix) else prefix
        return (source_manifest.get("workspace") or {}).get("prefix")

    def _legacy_resume_identity(self, attempt: dict) -> str | None:
        """C-23.32: recover old Codex identity in memory, never rewriting imported evidence."""
        import re
        evidence = json.loads(attempt["evidence_json"] or "{}")
        lane = self.store.get_lane(attempt["lane_id"])
        if not evidence.get("imported") or not lane or lane.provider != "codex":
            return None
        uuid = r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}"
        found = set()
        for artifact in self.store.list_artifacts(attempt["attempt_id"]):
            if artifact["role"] != "stderr":
                continue
            try:
                with open_regular(artifact["path"]) as stream:
                    text = stream.read(4_000_000).decode("utf-8", "replace")
                found.update(re.findall(r"(?m)^session id:\s*(" + uuid + r")\s*$", text))
            except OSError:
                continue
        if attempt["transcript_path"]:
            match = re.fullmatch(r"rollout-.+-(" + uuid + r")\.jsonl", Path(attempt["transcript_path"]).name)
            if match:
                found.add(match[1])
        return next(iter(found)) if len(found) == 1 else None

    @staticmethod
    def _batch_label(value: Any) -> dict | None:
        """C-17.7: what `run --batch` says about one of its jobs, validated."""
        if value is None:
            return None
        if not isinstance(value, dict):
            raise protocol.ProtocolError("batch must be an object with id, label, index and size", reason="batch-object")
        ident, label = value.get("id"), value.get("label")
        index, size = value.get("index"), value.get("size")
        if not isinstance(ident, str) or not 1 <= len(ident) <= 128:
            raise protocol.ProtocolError("batch.id must contain 1 to 128 characters", reason="batch-id")
        if not isinstance(label, str) or not 1 <= len(label) <= 80:
            raise protocol.ProtocolError("batch.label must contain 1 to 80 characters", reason="batch-label")
        if (not all(isinstance(n, int) and not isinstance(n, bool) for n in (index, size))
                or not 1 <= index <= size <= 256):
            raise protocol.ProtocolError("batch.index and batch.size must satisfy 1 <= index <= size <= 256", reason="batch-index")
        return {"id": ident, "label": label, "index": index, "size": size}

    def _batches(self, job_ids: list[str]) -> dict[str, dict]:
        """job id -> batch label, for the jobs that have one (C-17.7)."""
        rows = batch_submission_rows(self.store.query, job_ids)
        found = {row["job_id"]: json.loads(row["data_json"]).get("batch") for row in rows}
        return {job_id: batch for job_id, batch in found.items() if batch}

    def _submitted(self, job_id: str) -> dict:
        """What `submit` recorded beside the job row: the caller instance and write target."""
        row = self.store.one("SELECT data_json FROM events WHERE job_id=? AND +kind='job.submitted' "
                             "ORDER BY event_id LIMIT 1", (job_id,))      # by job id, as `_batches` (C-3.7)
        return json.loads(row["data_json"] or "{}") if row else {}

    @staticmethod
    def _caller_instance(pid: Any) -> dict | None:
        """C-6.5: the submitting process as pid, boot id and start time (C-5.3),
        or None when that cannot be established; a bare pid can be reused."""
        if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
            return None
        try:
            found = procs.identity(pid)
        except procs.InspectionError:
            return None
        return dataclasses.asdict(found) if found else None

    @staticmethod
    def _instance_alive(recorded: dict) -> bool | None:
        """True while the recorded process still runs, False once it is provably
        gone (no such pid, or the pid now belongs to a later process), None when
        the operating system would not say."""
        try:
            state = procs.liveness(int(recorded["pid"]), recorded["boot_id"], recorded["proc_start"])
        except (procs.InspectionError, KeyError, TypeError, ValueError):
            return None
        return True if state == "alive" else False if state == "dead" else None

    def _row_folder(self, workdir: str | Path, top: str | Path | None = None) -> tuple[str, bool]:
        """C-6.5, C-8.4: the folder a row for a job in `workdir` names (its checkout's
        top level, or `workdir` outside git), spelled (`folders.present`), and whether
        a name of it was not there to spell. Submit records such a folder `unspelled`,
        and admission finds it again.

        When git finds no checkout but a `.git` is at or above the folder
        (`folders.under_git`), the tree may have been away for git's look and back for
        the spelling, and `workdir` may be a folder below its checkout's top: git is
        asked once more (review of fb674463, Q1, Q1b and Q1c). A `.git` git
        deliberately ignores (GIT_CEILING_DIRECTORIES, an owner `safe.directory`
        refuses) answers the same twice, and the folder is then `workdir`, as before.
        One spelling gives both answers, so the folder recorded is the one judged.

        C-8.5: `top`, when given, is a push job's checkout top as
        `host_push.validate_submit` read it from the checkout's own metadata. It is
        spelled as given and git is not asked, so no git runs on a push checkout's
        configuration at submit. It is never `unspelled`, also when a name of it was
        not there to spell: the folder a push job writes in is the top submit
        validated, and admission never finds it again (`_rediscovered`), which would
        run git there and let the checkout's own `core.worktree` name another folder
        as the job's write target (review of #141 at 2cbf6fca, P2-B)."""
        if top is not None:
            return folders.present(top)[0], False
        cap = self.policy["caps"]["workspace_git_timeout_s"]
        top = git_toplevel(workdir, timeout_s=cap)
        folder, missing = folders.present(top or workdir)
        if top is None and missing is None and folders.under_git(folder):
            top = git_toplevel(workdir, timeout_s=cap)
            if top is not None:
                folder, missing = folders.present(top)
        return folder, missing is not None

    def _rediscovered(self, job: dict) -> str | None:
        """C-6.5, C-8.4: for a job submit could not spell in full (`unspelled`), the
        folder its row names now, found again from its folder as submit finds it
        (`_row_folder`); None for any other job. Admission asks once per look, before
        the look for retention's fence (`_fence_hold`), and the reserving transaction
        uses that same answer, so the two read one folder: one found after the
        workspace was prepared had been read by the transaction alone, and a turn
        whose persisted `core.worktree` named a fenced top elsewhere prepared its
        workspace (review of #141 at 2cbf6fca, P2-A).

        This is `git rev-parse --show-toplevel` in the job's folder, twice when git
        finds no checkout under a `.git`, run off the store lock. It reads the
        repository and writes nothing: no content, mode, mtime or ctime of the
        folder's tree, its `.git` and index, a linked worktree's admin directory or
        an external top moves (measured by `test_retention_rediscovery.py`); a read
        may move an atime, which retention does not sign. Git's diagnostic traces are
        not inherited (`salvage._git_env`), so an operator's `GIT_TRACE*` cannot make
        it write a trace file in the fenced tree (`test_rediscovery_git_trace.py`). A turn's folder is in
        place, so this is the folder `_workspace` would return.

        Never for a push job (C-8.5): its write target is the top
        `host_push.validate_submit` validated, as submit spelled it, and git run on
        that checkout here would read its configuration, which the job controls."""
        if job.get("push_branch") is not None or not (job["kind"] == "turn" or job["in_place"]):
            return None
        if not self._submitted(job["job_id"]).get("unspelled"):
            return None
        return self._row_folder(job.get("worktree") or job["workdir"])[0]

    def _write_target(self, job: dict, workspace: str) -> str:
        """The worktree lease's subject: the checkout for an in-place job, the
        allocated worktree otherwise (C-6.5, C-6.6)."""
        if not job.get("in_place"):
            return workspace
        return self._submitted(job["job_id"]).get("write_target") or workspace

    def _turn_folder(self, job: dict) -> str:
        """C-8.4, C-24.5: the folder a turn's row is on, as its admitting transaction
        names it, without preparing its workspace: for a turn submit could not spell
        in full (`unspelled`), the folder `_rediscovered` finds now; for any other,
        the one submit recorded (`_recorded_folder`). The admission pass asks
        `_rediscovered` once and hands that one answer to its look before the
        workspace and to its reserving transaction."""
        return self._rediscovered(job) or self._recorded_folder(job)

    def _recorded_folder(self, job: dict) -> str:
        """The folder submit recorded for a turn's row (`write_target`, or a read-only
        turn's `folder`), with no git: a turn is in place, so the folder `_workspace`
        would return is the one it was submitted in."""
        workspace = job.get("worktree") or job["workdir"]
        if job["sandbox"] == "workspace-write":
            return self._write_target(job, workspace)
        return self._submitted(job["job_id"]).get("folder") or workspace

    def _detached_folders(self, job: dict, *, run_folder: str | None = None,
                          checked: dict[str, tuple[str, OSError | None]] | None = None
                          ) -> list[tuple[str, bool, OSError | None]]:
        """C-8.4, C-6.5: the folders whose fence holds a detached job, without
        preparing its workspace, each with its independent legacy-fold flag and
        absence answer. Modern absent names use `folders.retiring(..., folded=True)`;
        legacy names keep `folders.retiring_folded`. Spelling is filesystem work,
        done here outside any transaction. `checked` keeps one look's answers,
        including an in-place row subject's, through workspace preparation; it is
        never shared between admission looks.

        - The folder submit recorded: an in-place writer's write target, else
          `folder`, its workdir spelled once (where a read-only job runs, or from
          whose repository a writer's worktree is cut).
        - Where the workdir resolves now (`folders.present`), when that is
          another folder: one replaced since submit by a symlink into a tree being
          retired is prepared there, so its fence holds the job too (review of
          49651181, P2).
        - A job a daemon queued before submit recorded `folder` has only the
          second, compared folded: its workdir may be typed in another case than
          the volume stores, and spelled while retention has its tree in
          quarantine the names that are gone keep that case (review of 49651181,
          P2). Nothing is kept between looks, so nothing goes stale."""
        submitted = self._submitted(job["job_id"])
        recorded = (submitted.get("write_target") if job["sandbox"] == "workspace-write" and job["in_place"]
                    else submitted.get("folder"))
        # The early look resolves the source; after preparation, a reader or
        # in-place writer rechecks the exact resolved cwd its lease will pin.
        if not recorded:
            # Legacy jobs always use their existing canonical/NFC-folded path;
            # their fence comparison does not depend on an absence answer.
            now = run_folder if run_folder is not None else folders.canonical(job["workdir"])
            return [(now, True, None)]
        checked = {} if checked is None else checked

        def present(name):
            if name not in checked:
                checked[name] = folders.present(name)
            return checked[name]

        now, now_absent = present(run_folder if run_folder is not None else job["workdir"])
        # Keep the submitted pathname as a source check even if it now resolves
        # elsewhere; the current resolution is checked separately above.
        _, recorded_absent = present(recorded)
        if now == recorded:
            # Equal source strings may come from different lookups: the tree
            # can return between them. Either absence still requires a folded
            # fence comparison, both before preparation and at reservation.
            return [(recorded, False, recorded_absent or now_absent)]
        return [(recorded, False, recorded_absent), (now, False, now_absent)]

    def _needs(self, job: dict) -> list[tuple[str, str]]:
        """C-8.4: `(role, path)` of each place besides its folder that `job` needs
        while it has not ended (`dependencies.fenced`): its review root, its `-o`
        path and the git storage its checkout uses, as submit recorded them. A job
        queued before they were recorded has them read here, outside any
        transaction."""
        return dependencies.fenced(self._submitted(job["job_id"]), job)

    def _writable_precheck(self, job: dict, instance: dict | None, write_target: str | None) -> frozenset[str]:
        """C-6.5: refuse a second writer in one worktree and a second live
        instance of one session; permit one instance any number of writable jobs
        when their worktrees differ (up to `caps.max_writable_per_session` when a
        policy sets it; none by default, C-6.4).

        Returns the session's live writable jobs this submission was cleared
        against, for the SQL-only re-check inside the inserting transaction.
        The 2026-09-04 incident this keeps refusing: a second live instance of a
        session re-dispatching the first one's work. Anything that cannot be
        identified is treated as that second instance.
        """
        if job["sandbox"] != "workspace-write":
            return frozenset()
        self._refuse_second_revive(job)      # the more specific refusal names itself first
        live = self.store.query(
            "SELECT job_id,kind,workdir,worktree,in_place,caller_session FROM jobs WHERE sandbox='workspace-write' "
            "AND state NOT IN ('succeeded','failed','cancelled','lost') AND job_id!=? ORDER BY created_at,rowid",
            (job["job_id"],))
        recorded = {row["job_id"]: self._submitted(row["job_id"]) for row in live}
        if write_target:
            cap = self.policy["caps"]["workspace_git_timeout_s"]
            for row in live:
                try:
                    held = {recorded[row["job_id"]].get("write_target"),
                            os.path.realpath(row["worktree"]) if row["worktree"] else None}
                    if row["in_place"] and not recorded[row["job_id"]].get("write_target"):
                        # Submitted before targets were recorded: inspect its
                        # checkout, as data when the new job opts into host push.
                        if job.get("push_branch") is not None:
                            folder = Path(row["worktree"] or row["workdir"]).resolve()
                            top = next((p for p in (folder, *folder.parents) if (p / ".git").exists()), folder)
                            held.add(folders.canonical(top))
                        else:
                            held.add(git_toplevel(row["worktree"] or row["workdir"], timeout_s=cap) or row["workdir"])
                except SalvageError as exc:
                    raise AdapterError(f"could not inspect the worktree of {row['job_id']}: {exc}",
                                       code=int(Exit.OPERATIONAL), fix="submit again", reason="inspect-writer",
                                       details={"job_id": row['job_id']}) from exc
                if write_target in held:
                    raise AdapterError(f"worktree {write_target} is held by a live writable job ({row['job_id']})",
                                       fix="wait for the current writer or choose another worktree", reason="worktree-writer",
                                       details={"job_id": row['job_id']})
        session = job.get("caller_session")
        if not session:
            return frozenset()
        mine = [row for row in live if canonical_native(row["caller_session"]) == canonical_native(session)]
        for row in mine:
            holder = row["job_id"]
            if job.get("kind") == "revive" or row["kind"] == "revive":
                # C-23.54: a revive IS another instance of the session it continues.
                raise AdapterError(f"session {session} has a live writable job ({holder}) and a revive is a second instance of it",
                                   fix=f"wait for {holder}, or kill it before reviving or dispatching", reason="revive-writer",
                                   details={"job_id": holder})
            # A Codex thread has a session id but no Claude writer-process
            # identity. Keep target, revive and policy-cap checks; only the
            # process comparison belongs to callers that supply that identity.
            # The kind of id decides, never the declared family (C-6.5): a
            # Claude session that declares codex is still compared.
            if codex_writer_exempt(job):
                continue
            theirs = recorded[holder].get("caller_instance")
            if instance is not None and theirs == instance:
                continue
            if instance is None:
                raise AdapterError(f"session {session} has a live writable job ({holder}) and the submitting instance cannot be identified",
                                   fix=f"submit from the session's own shell (CLAUDE_PID), or wait for {holder}",
                                   reason="unidentified-writer", details={"job_id": holder})
            alive = self._instance_alive(theirs) if theirs else None
            if (alive is True and instance.get("pid") == theirs.get("pid")
                    and instance.get("proc_start") == theirs.get("proc_start")):
                continue        # the same live caller, including a legacy boot timestamp
            if alive is False:
                continue        # its instance is gone: a resumed session is one instance, not two
            who = f"another live instance (pid {theirs['pid']})" if alive else "an instance that cannot be identified"
            raise AdapterError(f"session {session} already has a live writable job ({holder}) from {who}",
                               fix=f"dispatch from that instance, or wait for or kill {holder}", reason="other-writer",
                               details={"job_id": holder})
        limit = policy_cap(self.policy["caps"], "max_writable_per_session")       # C-6.4: none by default
        if limit is not None and len(mine) >= limit:
            raise AdapterError(f"session {session} already holds {len(mine)} live writable jobs (caps.max_writable_per_session {limit})",
                               fix="wait for one to finish, or raise the cap in policy.json", reason="writer-cap",
                               details={"count": len(mine), "limit": limit})
        return frozenset(row["job_id"] for row in mine)

    def _refuse_second_revive(self, job: dict) -> None:
        if job.get("kind") == "revive" and job.get("caller_session"):
            # C-23.55: one live revive per session. The lease below is taken in
            # the admission transaction, but admission treats a lease conflict as
            # a wait, and a revive that waits for its own twin is exactly the
            # 2026-09-04 incident dressed as patience. Refuse at submit instead,
            # so the second attempt is skipped rather than queued (C-6.5).
            session = job["caller_session"]
            leases = resource_leases.native_holds(self.store.query, revive_lease_key(session))
            match, params = native_any_case("caller_session", session)
            live = self.store.one(
                f"SELECT job_id FROM jobs WHERE kind='revive' AND {match} "
                "AND state NOT IN ('succeeded','failed','cancelled','lost')", params)
            if leases or live:
                holder = leases[0][1] if leases else live["job_id"]
                raise AdapterError(
                    f"session {session} already has a live revive ({holder})", code=7,
                    fix=f"subfleet runs show {holder}, or kill it before reviving again", reason="revive-held",
                    details={"job_id": holder})

    def _read_only_clears(self, job: dict, write_target: str | None,
                          output_claim: resource_leases.OutputClaim | None = None) -> bool:
        """Whether the same job, read-only, would pass `_validate_conflicts`."""
        try:
            self._validate_conflicts({**job, "sandbox": Sandbox.READ_ONLY.value}, frozenset(), write_target, output_claim)
        except AdapterError:
            return False
        return True

    def _validate_conflicts(self, job: dict, cleared: frozenset[str] = frozenset(),
                            write_target: str | None = None,
                            output_claim: resource_leases.OutputClaim | None = None) -> None:
        if job.get("round_lease"):
            prefix = job["round_lease"].rsplit(":", 1)[0] + ":"
            lease = self.store.one("SELECT holder FROM leases WHERE substr(lease_key,1,?)=?",
                                   (len(prefix), prefix))
            active = self.store.one(
                "SELECT job_id FROM jobs WHERE substr(round_lease,1,?)=? AND job_id!=? "
                "AND state IN ('queued','waiting','running')",
                (len(prefix), prefix, job["job_id"]))
            if (lease and lease["holder"] != f"gate-round:{job['job_id']}") or active:
                raise AdapterError("gate already has a reserved peer round",
                                   fix="wait for or explicitly abandon the existing gate round", reason="gate-round-held")
        if job.get("parent_job_id"):
            parent = self._job(job["parent_job_id"])
            if parent["cancel_requested_at"] and not job.get("independent"):
                raise AdapterError("parent is cancelled", fix="submit an independent job", reason="parent-cancelled")
            limit = policy_cap(self.policy["caps"], "max_child_jobs")                 # C-6.4: none by default
            count = (self.store.one("SELECT count(*) AS n FROM jobs WHERE parent_job_id=?", (parent["job_id"],))["n"]
                     if limit is not None else 0)
            if limit is not None and count >= limit:
                raise AdapterError("parent child budget exhausted (caps.max_child_jobs)",
                                   fix="use a new parent job, or raise or remove the cap in policy.json", reason="parent-child-cap")
        self._refuse_second_revive(job)
        conflicts: list[tuple[str, Any, str]] = []
        if job.get("out_path"):
            if output_claim is None:
                assert not self.store._holds_writer(), "output identity must be prepared outside the transaction"
                output_claim = resource_leases.OutputClaim.prepare(self.store.query, job["out_path"], census=True)
            if output_claim.holds(self.store.query):
                raise AdapterError("output path is held by another job", fix="use a different -o path or resolve quarantine", reason="out-path-held")
            if output_claim.live_jobs(self.store.query):
                raise AdapterError("out_path is held by a live job", fix="use a different -o path or wait for its owner", reason="out-path-live")
        if job["sandbox"] == "workspace-write":
            if job.get("in_place"):
                conflicts.append(("workdir", job["workdir"], "wait for the current writer or choose another worktree"))
                for folder in {job["workdir"], write_target or job["workdir"]}:
                    if self.store.one("SELECT * FROM leases WHERE lease_key=?", (folders.exclusive_key(folder),)):
                        raise AdapterError("worktree has a lease", fix="resolve its owner before reusing the workspace", reason="worktree-lease")
                    # C-6.5, C-24.5: a writable conversation turn holds its folder with a
                    # row of its own (one live after its job ended, while its attempt is
                    # quarantined, too); a detached writer never joins it there.
                    turns = folders.turn_holds(self.store.query, folder, (folders.TURN,))
                    if turns:
                        raise AdapterError(f"worktree {folder} is being written by a conversation turn ({turns[0][1]})",
                                           fix="wait for the conversation's turn to end, or run the job in its own "
                                               "worktree (without --in-place)", reason="conversation-writer",
                                           details={"job_id": turns[0][1]})
            if job.get("caller_session"):
                # C-6.5, SQL only (C-3.3): `_writable_precheck` judged every job
                # in `cleared`; one that is not there was never judged.
                match, params = native_any_case("caller_session", job["caller_session"])
                for row in self.store.query(
                        f"SELECT job_id FROM jobs WHERE {match} AND sandbox='workspace-write' AND job_id!=? "
                        "AND state NOT IN ('succeeded','failed','cancelled','lost')",
                        (*params, job["job_id"])):
                    if row["job_id"] not in cleared:
                        raise AdapterError(f"session {job['caller_session']} has a live writable job ({row['job_id']}) this submission was not checked against",
                                           fix="submit again", reason="writer-changed",
                                           details={"job_id": row['job_id']})
        for column, value, fix in conflicts:
            writable = " AND sandbox='workspace-write'" if column != "out_path" else ""
            if self.store.one(f"SELECT job_id FROM jobs WHERE {column}=? AND state NOT IN "
                              f"('succeeded','failed','cancelled','lost'){writable}", (value,)):
                raise AdapterError(f"{column} is held by a live job", fix=fix, reason="path-lease")

    @staticmethod
    def _validate_home(lane: Lane) -> None:
        """C-6.5: a Codex home logged in with an API key is refused, at submit (a lane
        pin), at an attempt's launch and at an admission probe (C-11.4).

        So is one whose `auth.json` is not a JSON object (empty, cut short, not text in
        UTF-8, UTF-16 or UTF-32, or `[]`, `null`, a string or a number). Each is an
        `AdapterError` those callers already handle: the probe ends `unknown`, the
        launch is refused, submit answers code 7. Parsed and `.get` as it stood, such a
        file raised JSONDecodeError or AttributeError out of the probe and so out of the
        admission pass (C-6.12), and out of the launch; submit answered it as invalid
        input or raised; `null` was taken for no file at all. A read the host refuses
        (an OSError) says nothing about the file and is raised as before: the probe
        ends `unknown` on it (`_probe_candidate`)."""
        if lane.provider != "codex" or lane.credential.kind != "home":
            return
        path = Path(lane.credential.ref).expanduser() / "auth.json"
        try:
            data = read_regular(path)                              # never waiting in open()
        except (FileNotFoundError, NotRegularFile):
            return                                                 # none there, as `is_file()` had said
        try:
            auth, parsed = json.loads(data), True
        except (ValueError, RecursionError):                       # JSONDecodeError, UnicodeDecodeError
            auth, parsed = None, False
        if not parsed:
            # Raised here, not in the handler: the parser's error keeps the whole document,
            # the lane's tokens, and would ride along as this error's context.
            raise AdapterError("lane auth.json is unreadable", fix="log this lane in again", reason="auth-json-unreadable")
        if not isinstance(auth, dict):
            raise AdapterError("lane auth.json is not an object", fix="log this lane in again", reason="auth-json-not-object")
        if auth.get("OPENAI_API_KEY") or auth.get("auth_mode") in ("api_key", "apikey"):
            raise AdapterError("API-key home refused", fix="log this lane into a subscription account", reason="api-key-home")

    def _adapter(self, provider: str):
        adapter = get_adapter(provider)
        environment = getattr(self, "_provider_environment", None)
        if environment is not None:
            adapter.provider_environment = environment
        if provider == "claude":
            from .adapters.claude import resolve_scoped_model_ids

            adapter.scoped_models = resolve_scoped_model_ids(self.policy)
        return adapter

    def _lane_credential_references(self) -> frozenset[str]:
        """D-ENV1: the daemon variables env-kind lanes name; no launch inherits one."""
        return env_references(self.store.list_lanes())

    def _withheld_references(self) -> frozenset[str]:
        """D-ENV1: the names every launch withholds for the lanes (`credentials.withheld_references`),
        and the hooks of the lanes.json rows startup ignored (`credentials.ignored_hooks`)."""
        return withheld_references(self.store.list_lanes()) | self._ignored_hooks

    def _helper_withheld(self) -> frozenset[str]:
        """D-ENV2 (review r2 of #248, P3-2): what every helper subprocess withholds,
        read at each `build_environment` in this daemon's helper scopes: exactly what
        its launches withhold (`_withheld_references`, through `_provider_environment`).
        A Daemon assembled without `__init__` (unit tests build one by hand) withholds
        what the `_provider_environment` it was given does, and nothing without one."""
        environment = getattr(self, "_provider_environment", None)
        return environment.withheld() if environment is not None else frozenset()

    def _credential_environment(self, lane: Lane) -> dict[str, str]:
        return self._provider_environment.additions(lane.provider, resolve_credential(lane.credential))

    def _launch_environment(self, lane: Lane, launch: Launch) -> dict[str, str]:
        """Every provider launch's environment: no other vendor's credential (D-ENV3)."""
        return self._provider_environment.assemble(
            launch.env_add,
            (*launch.env_remove, "CODEX_API_KEY", "OPENAI_API_KEY", "ANTHROPIC_API_KEY"),
            provider=lane.provider)

    @staticmethod
    def _guard_override(adapter, lane: Lane, workdir: str, recorder: Callable | None = None,
                        state_root: Path | None = None, full: bool = False,
                        env: dict[str, str] | None = None, env_pass=(),
                        publish_command: str | None = None):
        """C-14.2: run the Codex guard preflight for this launch.

        ``recorder`` (see ``_guard_recorder``) receives the verdict before it is
        judged, so a refusal is diagnosable from the attempt directory alone.
        ``state_root`` places the scratch home and the verdict markers under the
        daemon's own root (C-2.1) rather than whatever ``$SUBFLEET_HOME`` says.
        ``publish_command`` (a review launch, C-12.3) adds the publish hook to
        the override; the preflight then verifies its trust as well.
        """
        # The Codex adapter lane exposes its binary as codex_bin. Registered
        # fake adapters launch their Python fixtures and do not expose it.
        binary = getattr(adapter, "codex_bin", None)
        if lane.provider != "codex" or binary is None:
            return None
        try:
            from .guard.preflight import PROBE, PUBLISH, TIMEOUT, preflight
        except ImportError:
            raise AdapterError("Codex guard preflight is not installed", code=7,
                               fix="install the Codex adapter and reviewed guard files", reason="guard-missing") from None
        options = {"state_root": state_root} if state_root is not None else {}
        if env is not None:
            options["env"] = env
            options["env_pass"] = tuple(env_pass)
        if publish_command is not None:
            options["publish_command"] = publish_command
        result = preflight(binary, home=lane.home or lane.credential.ref, workdir=workdir, **options)
        if recorder is not None:
            recorder(result)
        if not result.ok or not result.override:
            # A timeout or an unusable probe is not a mismatch: its template says so (C-14.2).
            raise AdapterError(result.message, code=7, fix=result.fix or "rerun subfleet doctor",
                               reason=("guard-preflight-timeout" if result.kind == TIMEOUT else
                                       "guard-preflight-probe" if result.kind == PROBE else
                                       # C-14.2: the guard verified; only a review's publish hook did not.
                                       "guard-preflight-publish" if result.kind == PUBLISH else "guard-preflight"),
                               details={"guard_kind": result.kind})
        return result if full else result.override

    def _publish_self_test(self, lane: Lane, launch: Launch, a: dict) -> tuple[Launch, AdapterError | None]:
        """C-12.4, #221 review r2 P3-7: before a publish-denied launch starts,
        each publish hook its argv installs is fed a PreToolUse payload for `gh
        pr comment 1 --body x`, in the launch's environment with its C-5.1
        markers; the launch is refused (`publish-hook-self-test`) unless every
        one answers with the deny JSON. A pass is cached for this daemon run
        (`review_publish.hook_self_test`); the verdict rides in launch.json."""
        from .review_publish import hook_self_test, installed_publish_hooks
        commands = installed_publish_hooks(launch.argv) if launch.notes.get("publish_denied") else []
        if not commands:
            return launch, None
        env = self._launch_environment(lane, launch)
        env.update(SUBFLEET_JOB=a["job_id"], SUBFLEET_ATTEMPT=a["attempt_id"], SUBFLEET_ROOT=str(self.root))
        verdicts = []
        for command in commands:
            verdict = hook_self_test(command, env, cwd=launch.cwd, cache=self._hook_self_tests)
            verdicts.append({"ok": verdict.ok, "cached": verdict.cached, "elapsed_s": verdict.elapsed_s})
            self.log.info("publish hook self-test attempt=%s ok=%s cached=%s elapsed=%ss%s", a["attempt_id"],
                          verdict.ok, verdict.cached, verdict.elapsed_s,
                          f": {verdict.detail}" if verdict.detail else "")
            if not verdict.ok:
                return launch, AdapterError(
                    "the review publish hook did not deny a gh write when it was tested before launch",
                    code=7, fix=("check that the hook's interpreter and the subfleet package it imports are in "
                                 "place (daemon.log names the failure), then submit again"),
                    reason="publish-hook-self-test")
        return dataclasses.replace(launch, notes={**launch.notes, "publish_hook_self_test": verdicts}), None

    def _record_launch(self, attempt_id: str, provider: str, sandbox: Any, publish_denied: bool) -> None:
        """C-12.4: what this attempt's launch got, written once the launch is built.

        Never at reservation: an attempt that ends before launching (refused,
        cancelled, `reserved-no-launch`) records no capability, so its notice
        claims nothing ran and the 24-hour status line does not count it.
        """
        self.store.update_attempt(attempt_id, capability=launch_capability(provider, sandbox).value,
                                  publish_denied=publish_denied)

    def _guard_recorder(self, lane: Lane, workdir: str, attempt_dir: Path) -> Callable:
        """Keep a preflight verdict's diagnostics beside the attempt (C-14.2).

        The verdict's kind, cached flag, elapsed time, probe pid, deadline, the
        request/response lines and the app-server stderr tail are published to
        ``<attempt dir>/guard-preflight.json`` and summarised in one daemon.log
        line. The record never carries credentials: the probe home holds only
        config.toml and hooks.json (C-10.5).
        """
        def record(result) -> None:
            data = result.record()
            data.update(lane_id=lane.lane_id, workdir=str(workdir), recorded_at=utcnow(),
                        attempt_dir=str(attempt_dir))
            self.log.info(
                "guard preflight %s lane=%s attempt=%s kind=%s ok=%s cached=%s elapsed=%ss pid=%s "
                "deadline=%ss version=%r executable=%s: %s",
                utcnow(), lane.lane_id, attempt_dir.parent.name + "/" + attempt_dir.name,
                result.kind or "-", result.ok, result.cached, result.elapsed_s, result.probe_pid,
                result.timeout_s, result.version, result.executable, result.message)
            try:
                attempt_dir.mkdir(mode=0o700, exist_ok=True)
                self._publish("guard-preflight", attempt_dir / "guard-preflight.json", json_bytes(data))
            except OSError as exc:
                self.log.error("guard preflight record for %s not written: %s",
                               lane.lane_id, type(exc).__name__)
        return record

    @_helper_environment
    @_explain_retirement
    def dispatch(self, op: str, args: dict, arrived: float | None = None, *,
                 client_gone: Callable[[], bool] | None = None, peer: AuditToken | None = None) -> dict:
        """Answer one op (C-16.2). `arrived` is when its request was read off the
        socket (`time.monotonic()`), for a `wait`, whose deadline runs from then;
        `client_gone`, from the socket, lets a long read stop early (C-16.7)."""
        if op == "pick":
            from . import picker
            a = protocol.coerce_args(protocol.PickArgs, args)
            view = self._capacity_view(self._cached_desktop_identity())
            view["lane_leases"] = self.store.query("SELECT lease_key,holder FROM leases WHERE lease_key LIKE 'lane:%'")
            return picker.rank(self.policy, view, **dataclasses.asdict(a))
        if op == "operations":
            from . import operations
            return operations.dispatch(self, protocol.coerce_args(protocol.OperationsArgs, args))
        if op == "retention.delete":
            return retention_delete.handle(self._retention_delete,
                                           protocol.coerce_args(protocol.RetentionDeleteArgs, args),
                                           dormant=os.environ.get(RETENTION_DORMANT_ENV) == "1")
        if op in ("gate.start", "gate.poll", "gate.continue"):
            from .gate.service import dispatch
            return dispatch(self, op, args)
        if op == "submit":
            if (args.get("kind") == "turn" or str(args.get("request_id") or "").startswith("turn:")
                    or "turn" in args):
                raise AdapterError("conversation turns are created by the daemon, not submitted", code=7,
                                   fix="send a message with message.submit", reason="turn-submit")
            return self.submit(protocol.coerce_args(protocol.SubmitArgs, args))
        if op == "list":
            a = protocol.coerce_args(protocol.ListArgs, args)
            sql, params = ("SELECT jobs.*, CASE WHEN task='review' THEN "
                           "(SELECT evidence_json FROM attempts WHERE attempts.attempt_id=jobs.accepted_attempt_id) "
                           "END AS _review_evidence_json "
                           "FROM jobs WHERE 1"), []
            if a.mine is not None:
                sql += " AND caller_session=?"; params.append(a.mine)
            if a.running:
                sql += " AND state NOT IN ('succeeded','failed','cancelled','lost')"
            if a.request_id is not None:
                sql += " AND request_id=?"; params.append(a.request_id)   # C-16.3
            # C-26.12: a turn job is its conversation's, not detached work; it is
            # listed only when asked for, so `runs`, `wait --mine` and `wait --last`
            # never take one for a job this caller dispatched. A request id is not a
            # listing but a lookup of the one job carrying it, whatever its kind
            # (C-16.3), so the turn default does not apply to it.
            if a.kind is not None:
                if not isinstance(a.kind, str) or not a.kind:
                    raise protocol.ProtocolError("kind must name a job kind", reason="list-kind")
                sql += " AND kind=?"; params.append(a.kind)
            elif not isinstance(a.include_turns, bool):
                raise protocol.ProtocolError("include_turns must be true or false", reason="list-include-turns")
            elif not a.include_turns and a.request_id is None:
                sql += " AND kind<>'turn'"
            sql += " ORDER BY created_at DESC, rowid DESC"
            if a.last is not None:
                if not isinstance(a.last, int) or a.last < 0:
                    raise protocol.ProtocolError("last must be a nonnegative integer", reason="list-last")
                sql += " LIMIT ?"; params.append(a.last)
            jobs = [job_flags(row) for row in self.store.query(sql, params)]
            for job in jobs:
                job["review"] = stored_review_result(job, job.pop("_review_evidence_json"))
            batches = self._batches([row["job_id"] for row in jobs])
            if args.get("activity") is True:
                activity.annotate_jobs(self.root, jobs, self.store.query(activity.LIVE),
                                       admission_settings(self.policy)["stall_notice_s"])
            return {"jobs": [public_job({**row, "batch": batches[row["job_id"]]} if row["job_id"] in batches else row)
                             for row in jobs]}
        if op == "show":
            a = protocol.coerce_args(protocol.ShowArgs, args)
            job = self._job(a.job_id)
            # Show also serves resume and inspection by unrelated sessions. The
            # CLI sends notice.ack for its own session after displaying a result;
            # this sessionless read must not consume another caller's notice.
            workspace = self.store.one(
                "SELECT ts,kind,data_json FROM events WHERE job_id=? AND kind IN "
                "('job.workspace_deferred','job.workspace_failed') ORDER BY event_id DESC LIMIT 1", (a.job_id,))
            # C-12.9: the row names the job's MCP servers; where each came from is in its manifest.
            mcp = ((self._read_json(self.root / "jobs" / a.job_id / "manifest.json") or {}).get("mcp")
                   if job.get("mcp_servers") not in (None, "[]") else None)
            submitted = self._submitted(a.job_id)
            recorded = self.store.one("SELECT decision_json FROM decisions WHERE job_id=? "
                                      "ORDER BY evaluated_at DESC, decision_id DESC LIMIT 1", (a.job_id,))
            with_activity = args.get("activity") is True
            query = activity.SHOW if with_activity else "SELECT * FROM attempts WHERE job_id=? ORDER BY seq"
            attempts = [shell_flags(row) for row in self.store.query(query, (a.job_id,))]
            for attempt in attempts:
                if scheduler.show_qos_requested(job, attempt):
                    scheduler.show_attempt_qos(attempt, self._started_qos(a.job_id, attempt))
            if with_activity:
                activity.annotate_show(self.root, attempts, admission_settings(self.policy)["stall_notice_s"])
            accepted = next((row for row in attempts if row["attempt_id"] == job["accepted_attempt_id"]), None)
            job["review"] = stored_review_result(job, accepted["evidence_json"] if accepted else None)
            return {"job": public_job(job), "review": job["review"], "batch": submitted.get("batch"), "mcp": mcp,
                    "decision": shown_decision(recorded),
                    "attempt_accounting": self._moved_on(attempts),
                    **{key: submitted[key] for key in protocol.CALLER_ATTRIBUTION_KEYS if key in submitted},
                    "uncommitted": submitted.get("uncommitted"),
                    "cancel": self._cancel_info(a.job_id),
                    "workspace": ({"at": workspace["ts"], "event": workspace["kind"],
                                   **json.loads(workspace["data_json"])} if workspace else None),
                    "attempts": attempts,
                    "artifacts": self.store.query("SELECT artifacts.* FROM artifacts JOIN attempts USING(attempt_id) WHERE job_id=?", (a.job_id,)),
                    "notices": self.store.query("SELECT * FROM notices WHERE job_id=?", (a.job_id,)),
                    "pushes": self.store.query("SELECT * FROM job_pushes WHERE job_id=?", (a.job_id,))}
        if op == "wait":
            return self.wait(protocol.coerce_args(protocol.WaitArgs, args), arrived=arrived,
                             client_gone=client_gone)
        if op == "kill":
            return self.kill(protocol.coerce_args(protocol.KillArgs, args), pid=peer.pid if peer else None)
        if op == "bump":
            return bumps.change(self.store, self.policy, protocol.coerce_args(protocol.BumpArgs, args), utcnow)
        if op == "lanes":
            a = protocol.coerce_args(protocol.LanesArgs, args)
            if a.action == "transfer":
                # Ownership changes only here, and it records an event (C-10.4,
                # plan amendment 8). The roster edits belong to the daemon
                # because the daemon owns the store (C-3.4).
                try:
                    result = lanes_transfer.transfer(
                        self.store, self.root, a.lane_id, a.owner,
                        dry_run=bool(a.dry_run), confirm_v1_edit=bool(a.confirm_v1_edit))
                except lanes_transfer.TransferError as exc:
                    raise protocol.ProtocolError(str(exc), exc.code, exc.fix, reason=exc.reason,
                                                 details=exc.details) from None
                return {"transfer": result,
                        "lanes": self.store.query("SELECT * FROM lanes ORDER BY lane_id")}
            if a.action == "enroll":
                return self._enroll_lane(a)
            if a.action in ("hold", "release"):
                return self._hold_lane(a)
            if a.action == "release-limits":
                return self._release_lane_limits(a)
            # D-STATUS-SRC1 (review r2 of #263, P3-2): each lane's closure rows as `daemon.status` shows them.
            return {"lanes": closure_rows(self._capacity_view(self._desktop_identity()))["lanes"],
                    "leases": self.store.query("SELECT * FROM leases WHERE lease_key LIKE 'lane:%'")}
        if op == "tasks":
            return self._tasks(protocol.coerce_args(protocol.TasksArgs, args))
        if op == "readings":
            view = closure_rows(self._capacity_view(self._desktop_identity()))
            view["task_holds"] = task_holds.listing(self._task_holds_now())        # C-11.10
            return {"readings": view["readings"], "closures": view["closures"], "status": render.status(view)}
        if op == "why":
            a = protocol.coerce_args(protocol.WhyArgs, args)
            if a.job_id:
                answer = self._why_job(a.job_id)
                if args.get("activity") is True:
                    answer["attempts"] = activity.describe_attempts(
                        self.root, self.store.query(activity.FOR_JOB, (a.job_id,)),
                        admission_settings(self.policy)["stall_notice_s"])
                    answer["text"] = "\n".join([answer["text"], *render.attempt_activity(answer["attempts"])])
                return answer
            if a.caller_family is not None and (type(a.caller_family) is not str
                                               or a.caller_family not in ("claude", "codex")):
                raise protocol.ProtocolError(refusals.HANDLER_MESSAGES["caller-family"][0], reason="caller-family")
            if type(a.allow_same_family) is not bool:
                raise protocol.ProtocolError("allow_same_family must be true or false", reason="invalid-args")
            if a.pinned_model is not None:
                a.pinned_model = _pinned_model(self.policy, a.pinned_model)
                refusals.check_fresh_model(self.policy, a.pinned_model)
            if a.task is not None and a.task not in self.policy["chains"]:
                message, fix = refusals.HANDLER_MESSAGES["why-task"]
                raise protocol.ProtocolError(message, fix=fix, reason="why-task")
            if a.tier is not None and a.tier not in self.policy["tiers"]:
                message, fix = refusals.HANDLER_MESSAGES["why-tier"]
                raise protocol.ProtocolError(message, fix=fix, reason="why-tier")
            if (a.pinned_model is not None and a.task == "review" and a.caller_family is not None
                    and not a.allow_same_family
                    and self.policy["models"][a.pinned_model]["provider"] == a.caller_family):
                message, fix = refusals.HANDLER_MESSAGES["review-same-family"]
                raise AdapterError(message, code=7, fix=fix, reason="review-same-family")
            # C-9.6 (review r2 of #263, P3-2): a hold's source as every reader shows it.
            decision = decision_rows(dataclasses.asdict(self._pick(dataclasses.asdict(a),
                                                                   desktop=self._desktop_identity())))
            return {"decision": decision, "text": render.why(decision)}
        if op == "notice.list":
            a = protocol.coerce_args(protocol.NoticeListArgs, args)
            return {"notices": notice_rows(self.store.query, a.session_id, resolved=a.resolved)}
        if op == "notice.withdraw":
            return self._withdraw_notices(protocol.coerce_args(protocol.NoticeWithdrawArgs, args))
        if op.startswith("notice."):
            a = protocol.coerce_args(
                protocol.NoticeMarkArgs if op == "notice.mark" else
                protocol.NoticeAckArgs if op == "notice.ack" else protocol.NoticePendingArgs,
                args)
            if op == "notice.pending" and a.surface:
                from .caller_wakes import surface
                return surface(self, a, arrived=arrived, client_gone=client_gone)
            # C-15.3: a negated id is a service notice, on every op that takes
            # ids back (`protocol.notice_row`), and `acknowledged` is terminal
            # in both tables: a notice is acknowledged once.
            targets = [protocol.notice_row(notice_id) for notice_id in a.notice_ids]
            answered: dict = {}
            if op == "notice.ack":
                # C-15.8: with fingerprints (`notices --ack`), a row is acknowledged
                # only while it is still the one listed, since ids are reused; the
                # answer says which were and which were kept.
                if a.fingerprints and len(a.fingerprints) != len(a.notice_ids):
                    raise protocol.ProtocolError(
                        f"notice.ack: {len(a.fingerprints)} fingerprints for {len(a.notice_ids)} ids; "
                        "give one per id, or none", reason="notice-ack-fingerprints")
                if any(not isinstance(fingerprint, str) for fingerprint in a.fingerprints):
                    raise protocol.ProtocolError("notice.ack: every fingerprint is a string, as the listing gives it", reason="notice-ack-fingerprint-type")
                unique: dict = {}                       # a repeated id: once, with its first fingerprint
                for index, notice_id in enumerate(a.notice_ids):
                    unique.setdefault(notice_id, a.fingerprints[index] if a.fingerprints else None)
                stamp, acknowledged = utcnow(), []
                with self.store.transaction("notice.acknowledged") as tx:
                    for notice_id, fingerprint in unique.items():
                        table, row_id = protocol.notice_row(notice_id)
                        if fingerprint is not None:
                            row = tx.execute(f"SELECT text, created_at FROM {table} WHERE notice_id=? AND session_id=?",
                                             (row_id, a.session_id)).fetchone()
                            if row is None or notice_fingerprint({"text": row[0], "created_at": row[1]}) != fingerprint:
                                continue
                        if tx.execute(f"UPDATE {table} SET state='acknowledged',acknowledged_at=? "
                                      "WHERE notice_id=? AND session_id=? AND state!='acknowledged'",
                                      (stamp, row_id, a.session_id)).rowcount:
                            acknowledged.append(notice_id)
                answered = {"acknowledged": acknowledged,
                            "kept": [notice_id for notice_id in unique if notice_id not in acknowledged]}
            if op == "notice.mark":
                # C-15.3's non-terminal states, for the delivery layers that are
                # not an acknowledgement: `offered` (a transport accepted the
                # bytes) and `surfaced` (a hook printed it). A mark never moves
                # a notice down `NOTICE_LADDER`: `acknowledged` is terminal, and
                # an offer read before a hook surfaced the notice cannot put it
                # back where the next hook would surface it again.
                if a.state not in ("offered", "surfaced", "acknowledged"):
                    raise protocol.ProtocolError(f"unknown notice state {a.state!r}", reason="notice-state")
                below = NOTICE_LADDER[:NOTICE_LADDER.index(a.state) + 1]
                movable = tuple(state for state in below if state != "acknowledged")
                stamp = utcnow()
                with self.store.transaction("notice." + a.state) as tx:
                    for table, row_id in targets:
                        tx.execute(
                            f"UPDATE {table} SET state=?,transport=COALESCE(?,transport),"
                            "offered_at=COALESCE(offered_at,?),"
                            "acknowledged_at=CASE WHEN ?='acknowledged' THEN ? ELSE acknowledged_at END "
                            f"WHERE notice_id=? AND session_id=? AND state IN ({','.join('?' * len(movable))})",
                            (a.state, a.transport, stamp, a.state, stamp, row_id, a.session_id, *movable))
            notices = self.store.query("SELECT * FROM notices WHERE session_id=? AND state IN ('pending','offered') ORDER BY notice_id", (a.session_id,))
            service = self.store.query("SELECT * FROM service_notices WHERE session_id=? AND state IN ('pending','offered') ORDER BY notice_id", (a.session_id,))
            about = self._pin_notice_jobs(service) if service else {}
            notices += [{**protocol.service_notice_on_wire(row), "job_id": about.get(row["notice_id"])} for row in service]
            return {"notices": notices, **answered}
        if op == "ping":
            text = args.get("text")
            text = "" if text is None else text
            if not isinstance(text, str):
                raise protocol.ProtocolError(f"ping: text must be a string, not {type(text).__name__} (C-15.8)", reason="ping-text")
            # C-15.8: a notice goes to the session named, else to the configured
            # operator session; there is no default inbox nobody reads. A blank
            # or non-string session names none, and whitespace is no text.
            named = args.get("session_id")
            named = named.strip() if isinstance(named, str) and named.strip() else None
            session = named or operator_session(self.policy)
            notice_id = None
            if text.strip():
                if not session:
                    raise protocol.ProtocolError(
                        "ping: no session named, and alerts.operator_session is not set; "
                        "a notice addressed to no session is never read (C-15.8)",
                        fix="name the session: subfleet ping --session <id> TEXT", reason="ping-session")
                with self.store.transaction("notice.pending", data={"session_id": session}) as tx:
                    cursor = tx.execute("INSERT INTO service_notices(session_id,text,state,created_at) VALUES(?,?,'pending',?)",
                                        (session, text, utcnow()))
                    notice_id = -cursor.lastrowid
                self._notify()
            return {"pong": True, "version": __version__, "session_id": session, "text": text, "notice_id": notice_id}
        if op == "sessions":
            return self.sessions(protocol.coerce_args(protocol.SessionsArgs, args))
        if op == "daemon.status":
            # D-STATUS-SRC1: each closure says what it is (`kind`) and, for a hold, why (`note`).
            view = closure_rows(self._capacity_view(self._desktop_identity()))
            if args.get("activity") is True:
                # Don't display a retry started since the capacity snapshot
                # next to the preceding attempt's id.
                live_ids = {row["attempt_id"] for row in view["attempts"] if row["state"] in activity.LIVE_STATES}
                live = ([row for row in self.store.query(activity.LIVE) if row["attempt_id"] in live_ids]
                        if live_ids else [])
                activity.annotate_jobs(self.root, view["jobs"], live,
                                       admission_settings(self.policy)["stall_notice_s"])
            view["disk"] = self._disk_status()
            view["bumps"] = bumps.listing(self.store.query, utcnow())
            from .store import RESTRICTED_RUNS_SQL, restricted_window
            view["restricted_runs_24h"] = [row["job_id"] for row in self.store.query(
                RESTRICTED_RUNS_SQL, restricted_window(utcnow()))]
            if ramp_settings(self.policy)["enabled"] and self._ramp.snapshot["enabled"]:
                view["ramp"] = self._ramp.status(utcnow())
            if normal := admission_settings(self.policy)["normal_qos"]:
                view["normal_qos"] = {"max_running": normal["max_running"], "in_use": self._normal_qos_in_use()}
            # C-11.10: the holds in force, a list that is empty when there are none, each with
            # the count of jobs it keeps waiting over the whole store (C-17.4).
            view["task_holds"] = task_holds.listing(
                self._task_holds_now(), waiting=task_holds.waiting_counts(self.store.query(task_holds.WAITING_SQL)))
            return {**view, "jobs": [public_job(job) for job in view["jobs"]],
                    "lanes": [{**lane, "probe_verdict": lane.get("verdict"), "verdict": lane_verdict(lane)}
                              for lane in view["lanes"]],
                    "status": render.status(view), "pid": os.getpid(), "version": __version__, "state_root": str(self.root),
                    "timers": self.timers.status(), "alerts": self.timers.alerts.active(),  # C-18.4
                    "claude_cards": self.timers.cards_view(),  # C-9.10
                    "active_attempts": self.store.one("SELECT count(*) n FROM attempts WHERE state IN ('reserved','starting','running','finalizing')")["n"],
                    "admission": self._admission_status(view),
                    "machine_guard": ({"enabled": True, **self._machine_sampler.status()}
                                      if self._machine_sampler else {"enabled": False}),
                    "priority_callers": self._priority_callers_status(),
                    # C-17.8: names only; the lanes' own variables listed apart.
                    "environment": environment_report(references=self._lane_credential_references()),
                    "descriptors": self._descriptor_status(),       # C-16.6, C-16.7
                    "read_pool": self.store.read_pool(),             # C-3.7
                    "wait_hub": self.wait_hub.status()}              # C-15.5
        raise protocol.request_error("unknown-op")

    def _machine_signals_enabled(self) -> bool:
        guard = scheduler.admission_settings(self.policy).get("machine_guard") or {}
        return any(isinstance(limits, dict) and any(key in limits for key in ("cpu_idle_min", "disk_busy_max"))
                   for klass, limits in guard.items() if klass in ("background", "session"))

    def _start_machine_sampler(self) -> None:
        if not self._machine_signals_enabled():
            self._machine_sampler = None
            return
        rows = self.store.query("SELECT data_json FROM events WHERE kind='machine.sample' "
                                "ORDER BY event_id DESC LIMIT ?", (machine.HISTORY_LIMIT,))
        history = []
        for row in reversed(rows):
            try:
                sample = json.loads(row["data_json"])
                if isinstance(sample, dict) and isinstance(sample.get("observed_at"), (int, float)):
                    history.append(sample)
            except (ValueError, TypeError):
                continue
        self._last_machine_sample_wall = max((r.get("recorded_at", r["observed_at"]) for r in history), default=0.0)
        self._machine_sampler = machine.Sampler(self.root, history=history)
        self._machine_sampler.prime()

    def _machine_reading(self) -> dict:
        if not self._machine_signals_enabled():
            self._machine_sampler = None
            return machine.read()  # exact old fields, no new native reads
        if self._machine_sampler is None:  # an explicit policy edit enabled it
            self._start_machine_sampler()
        reading = self._machine_sampler.read()
        now = time.time()
        if now - self._last_machine_sample_wall >= 60.0:
            sample = {key: value for key, value in reading.items() if key != "sampled_at"}
            sample["recorded_at"] = now
            # One sample and its normal C-3.2 audit row per minute; both kinds
            # retain at most 1,440 rows. Restart restores the minute gate too.
            with self.store.transaction("machine.sample.retention") as tx:
                for kind in ("machine.sample", "machine.sample.retention"):
                    tx.execute("DELETE FROM events WHERE kind=? AND event_id NOT IN "
                               "(SELECT event_id FROM events WHERE kind=? ORDER BY event_id DESC LIMIT ?)",
                               (kind, kind, machine.HISTORY_LIMIT-1))
                tx.execute("INSERT INTO events(ts,kind,data_json) VALUES(?, 'machine.sample', ?)",
                           (utcnow(), json.dumps(sample, allow_nan=False)))
            self._last_machine_sample_wall = now
            self._machine_sampler.record(sample)
        return reading

    def _disk_rows(self) -> list[dict]:
        # C-3.7: only live attempts and the tiny budget, never their full evidence.
        return self.store.query(
            "SELECT a.attempt_id,a.state,a.reserved_at,a.finished_at,j.kind,"
            "CASE WHEN json_valid(a.evidence_json) THEN json_extract(a.evidence_json,'$.disk_reservation') END "
            "AS disk_reservation FROM attempts a JOIN jobs j USING(job_id) "
            "WHERE a.state IN ('reserved','starting','running','finalizing') AND a.finished_at IS NULL "
            "AND j.kind != 'turn'")

    def _disk_status(self) -> dict:
        return self._disk.status(self._disk_rows() if self._disk.snapshot["enabled"] else (), utcnow())

    def _ramp_rows(self, since: str, *, read=None) -> list[dict]:
        # Every detached kind counts, including gate reviews and native-session
        # continuations. Use the reserving transaction's reader when rechecking
        # its budget; turns and probes never count, even after attempts finish.
        rows = (read or self.store.query)(
            "SELECT a.attempt_id,a.job_id,a.reserved_at,j.kind FROM attempts a JOIN jobs j USING(job_id) "
            # Read the whole cutoff second; PlacementRamp applies the exact
            # boundary, including fractional timestamps before the trailing Z.
            "WHERE j.kind NOT IN ('turn','probe') AND a.reserved_at>=?", (since[:19],))
        return [dict(row) for row in rows]

    def _begin_ramp_pass(self, *, now: str | None = None, read=None) -> dict:
        """Census at startup, pass entry and reservation; none when off."""
        cfg = ramp_settings(self.policy)
        if cfg["enabled"]:
            now = utcnow() if now is None else now
            try:
                since = _later(now, -cfg["window_s"])
            except OverflowError:
                since = ""                         # valid integers can exceed datetime's range
            rows = self._ramp_rows(since) if read is None else self._ramp_rows(since, read=read)
            self._ramp.begin_pass(self.policy, rows, now)
        elif "_ramp_state" in self.__dict__:
            self._ramp.begin_pass(self.policy, (), "")  # disabled gates never read even the clock
        return cfg

    def _save_disk_latch(self) -> None:
        # A restart during recovery must not forget a low-space refusal. Only
        # transitions write an event; disabled admission writes nothing.
        if self._disk.holding != self._disk_saved_hold:
            # Empty transactions emit no audit record. The explicit event's
            # kind also differs from its audit, which must not shadow it.
            with self.store.transaction("admission.disk_latch.recorded") as tx:
                tx.execute("INSERT INTO events(ts,kind,data_json) VALUES (?,?,?)",
                           (utcnow(), "admission.disk_latch", json.dumps({"holding": self._disk.holding})))
            self._disk_saved_hold = self._disk.holding

    def _disk_hold(self, klass: str, job: dict | None = None) -> dict | None:
        hold = self._disk.hold(klass, job)
        self._save_disk_latch()
        return hold

    def _save_disk_floor(self) -> None:
        floor_info = disk.reported_evidence(self._disk.floor_info)
        source = floor_info["floor_source"]
        if self._disk.settings["enabled"] and source != self._disk_saved_source:
            with self.store.transaction("admission.disk_floor.recorded") as tx:
                tx.execute("INSERT INTO events(ts,kind,data_json) VALUES (?,?,?)",
                           (utcnow(), "admission.disk_floor", json.dumps(floor_info, allow_nan=False)))
            self._disk_saved_source = source

    def _why_job(self, job: dict | str) -> dict:
        """C-6.11: `why <job>` always says where the job stands, decision or not.

        A job that admission has not evaluated has no decision row: it was held
        behind an older job, the fleet was full, or no pass has reached it. It
        is evaluated here instead, marked `evaluated-now`, so the answer is the
        routing it would get and the reason it has not had it.
        """
        # BEGIN is deferred. Pair ownership with the first SQL read, then
        # keep the copy even if a worker finishes during this snapshot.
        job_id = job if isinstance(job, str) else job["job_id"]
        normal = admission_settings(self.policy)["normal_qos"]
        while True:
            pending_launches = set()
            if normal:
                with self._busy_lock:
                    version = self._pending_version
                    pending_launches = self._pending_launches.copy()
            with self.store.snapshot():
                job = self._job(job_id)
                if normal and version != self._pending_version:
                    continue
                last = self.store.one("SELECT attempt_id,seq,state,outcome_detail,evidence_json FROM attempts WHERE job_id=? "
                                      "ORDER BY seq DESC LIMIT 1", (job_id,))
                now = utcnow()
                bump = None if job["kind"] == "turn" else next(
                    (row for row in bumps.listing(self.store.query, now) if row["job_id"] == job_id), None)
                qos = self._why_qos(job, last, pending_launches=pending_launches, bumped=bool(bump), now=now)
                break
        row = self.store.one("SELECT decision_json,evaluated_at FROM decisions WHERE job_id=? ORDER BY decision_id DESC LIMIT 1", (job["job_id"],))
        decision = shown_decision(row)
        source = "recorded" if decision is not None else None
        pending = job["state"] in ("queued", "waiting") and not job["cancel_requested_at"]
        hold = self._holds.get(job["job_id"]) if pending else None
        wait = self._capacity_waits.get(job["job_id"]) if pending else None
        # C-6.10 coalesces verdicts by rejection code, which omits the cause.
        # An unprepared look writes no decision at all. Explain the walk that
        # actually found the closure, including its readings, on every surface.
        if row and hold and wait and wait.get("lane_wait") and (look := wait.get("look")):
            def causes(evaluations):
                return [(c.get("lane_id"), c.get("scope"), c.get("until_at"), c.get("reason"), c.get("source_event"))
                        for item in evaluations for c in render.evidence_rows(item.get("closures"))]
            if hold.get("unprepared") or causes(look.evaluations) != causes((decision or {}).get("evaluations", ())):
                decision, source = decision_rows(dataclasses.asdict(look)), "last-look"
        route_error = refused = None
        if job["state"] == "failed":
            event = self.store.one("SELECT ts,kind,data_json FROM events WHERE kind IN "
                                   "('job.route_refused','job.pin_refused') AND job_id=? "
                                   "ORDER BY event_id DESC LIMIT 1", (job["job_id"],))
            if event and (row is None or event["ts"] >= row["evaluated_at"]):
                record = json.loads(event["data_json"])
                # C-11.8: a job failed for a pin no lane could ever admit says which and why.
                refused = (render.pin_failure(record, record.get("since")) if event["kind"] == "job.pin_refused"
                           else f"{record.get('error_type')}: {record.get('error')}")
        if row is None and pending:
            try:
                route = self._admission_model(job)
                decision = decision_rows(dataclasses.asdict(self._pick(route, desktop=self._desktop_identity())))
                source = "evaluated-now"
            except (*ROUTE_ERRORS, Unroutable, AdapterError) as exc:
                # C-6.12: on 2026-09-22 this was swallowed and the answer read
                # "No decision recorded." for five jobs that stopped admission.
                route_error = f"{type(exc).__name__}: {exc}"
                self.log.debug("why %s: evaluation failed: %s", job["job_id"], type(exc).__name__)
        # Project a copy. Admission owns the pin evidence and turn summary.
        if hold and hold.get("closures"):
            hold = {**hold, "closures": [closure_row(row) for row in render.evidence_rows(hold["closures"])]}
        if hold and (summary := hold.get("lanes")) and summary.get("holds"):
            holds = [closure_row(row) for row in render.evidence_rows(summary["holds"])]
            hold = {**hold, "lanes": {**summary, "holds": holds}}
        if hold and hold.get("reason", "").startswith("closed:"):
            hold = {**hold, "reason_text": render.admission_reason(hold["reason"], decision)}
        if hold and hold.get("for_good"):
            hold = {**hold, "for_good_text": [render.admission_reason(code, decision) for code in hold["for_good"]]}
        recheck = ({key: wait[key] for key in ("rechecks", "since", "checked_at", "label")} if wait else None)
        if recheck and recheck["label"].startswith("closed:"):
            recheck["label_text"] = render.admission_reason(recheck["label"], decision)
        bump_times = {job_id: bump["bumped_at"]} if bump else {}
        live = None if job["kind"] == "turn" else self._liveness([job], bump_times=bump_times)
        klass = scheduler.priority_class(job, live, policy=self.policy,
                                         jobs={} if job["kind"] == "turn" else self._priority_jobs([job]))
        aged_at, ages_at = scheduler.background_aging(
            klass, job.get("created_at"), admission_settings(self.policy)["background_age_s"],
            utcnow() if pending else None)
        waiting = job.get("waiting_session")
        standing = {"job_id": job["job_id"], "kind": job["kind"], "state": job["state"], "tier": job["tier"],
                    "bump": bump, "class": klass, "aged_at": aged_at, "ages_at": ages_at,
                    "waiting_session": waiting,
                    "waiting_session_live": (waiting in live.sessions
                                             if waiting and live and live.sessions is not None else None),
                    # C-26.12: a turn is named `turn-<conversation id>` (design §3).
                    "conversation_id": (job["name"][len("turn-"):] if job["kind"] == "turn"
                                        and str(job["name"] or "").startswith("turn-") else None),
                    "wait_reason": job["wait_reason"], "next_check_at": job["next_check_at"],
                    "hold": hold, "recheck": recheck, "decision_source": source,
                    "decided_at": row["evaluated_at"] if source == "recorded" else None,
                    "qos": qos}
        if job.get("disk_gb") is not None:
            standing["disk_gb"] = job["disk_gb"]
        if hold and job["kind"] != "turn" and self._disk.snapshot["enabled"]:
            standing["placement_reserve_gb"] = (hold["placement_reserve_gb"] if hold["reason"] == "disk"
                                                else self._disk.booking_bytes(job) / disk.GB)
        queue = render.why_queue(standing)
        queue.extend(self._moved_on(self.store.query(
            "SELECT seq,lane_id,outcome_class,outcome_detail,evidence_json FROM attempts "
            "WHERE job_id=? AND state='failed' ORDER BY seq", (job["job_id"],))))
        # C-6.12: a refusal comes first; a decision recorded before it is the last walk it had.
        lines = [*queue, *([f"Refused at admission: {refused}"] if refused else [])]
        if decision:
            lines.append(render.why(decision))
        elif route_error:
            lines.append(f"Decision: none; this job's route could not be evaluated: {route_error}")
        elif not refused:
            lines.append("No decision recorded.")
        # D-SHUT1: the routing walk alone cannot explain an rc-0 cut-off turn.
        # Read the latest attempt's recorded verdict, without reclassifying it.
        classification = _evidence_key(last["evidence_json"], "classification") if last else None
        attempt_explanation = None
        if (isinstance(classification, dict) and classification.get("turn_completed") is False
                and classification.get("rc") == 0):
            event_type = classification.get("last_event_type") or "none read"
            attempt_explanation = f"Last attempt a{last['seq']}: {last['outcome_detail']} (last event: {event_type})"
            lines.append(attempt_explanation)
        disk_reading = self._disk_status() if job["kind"] != "turn" and self._disk.snapshot["enabled"] else None
        if disk_reading is not None and "placement_reserve_gb" in standing:
            disk_reading["placement_reserve_gb"] = standing["placement_reserve_gb"]
        if disk_reading is not None and (hold or {}).get("reason") != "disk":
            lines.append(render.disk_line(disk_reading))
        return {"decision": decision, "decision_source": source, "job": standing, "queue": queue,
                "route_error": route_error, "refused": refused, "attempt_explanation": attempt_explanation,
                "text": "\n".join(lines),
                **({"disk": disk_reading} if disk_reading is not None else {})}

    def _admission_status(self, view: dict) -> dict:
        """C-6.11: what admission is holding and for how long, for `status`."""
        state = self._admission                       # one read: admission replaces it whole
        since = state["idle_since"]
        idle = None if since is None else round(time.monotonic() - since)
        reasons_text = {}
        for code, count in state["reasons"].items():
            label = render.admission_reason(code)
            reasons_text[label] = reasons_text.get(label, 0) + count
        return {"pending": state["pending"], "placed_at": state["placed_at"], "idle_for_s": idle,
                "idle_since": state["idle_since_at"], "reasons": dict(state["reasons"]),
                "reasons_text": reasons_text,
                "open_lanes": capacity.open_lanes(view, self.policy["caps"]),
                # C-6.3, since the daemon started: reservation checks that kept the
                # early decision's lane (`reused`) or chose again from the lanes
                # that changed (`rechosen`); evaluations made again, off the lock,
                # after a check refused one (`again`), and why: the job's pin names
                # another lane now, an evaluation now would raise, or what the
                # check rests on is gone (`moved`), the clock was earlier than its
                # view's (`old`: it stepped back), or the check raised (`error`);
                # jobs left for the next pass after ROUTE_TRIES (`deferred`); and
                # the lanes checks judged again, whose rows changed, whose own
                # clock reached its horizon, or every lane of the walk when a
                # fleet or parent cap began or ended (`rejudged`).
                "route_evaluations": dict(self._route_evaluations)}

    # --- the sessions kit's store seam (C-23.33, C-23.35, C-23.55) ------------

    def _session_events(self, kinds: tuple[str, ...],
                        session_ids: set[str] | None) -> dict[str, dict]:
        """The newest event of each kind per session id, keyed `<kind>:<id>`.

        `event_id` rides along because the store stamps `ts` to the second, and
        retiring and unretiring a session inside one second is a thing an
        operator does; the row order is the only tiebreak that is always right.

        """
        marks = ",".join("?" for _ in kinds)
        latest: dict[str, dict] = {}
        # C-3.7: SQLite picks the rows. Every event of these kinds used to be
        # fetched and parsed in Python, once inside the `nudged` transaction.
        # For named sessions, only theirs; for all, only the newest per kind and
        # session. The loop below still applies every rule it always did. A
        # payload json_valid refuses (a NaN or an Infinity, which json.dumps
        # writes and json.loads reads, or no JSON at all) cannot be filtered in
        # SQL, so every such row of these kinds rides along (`events_not_json`,
        # normally none) and the loop decides it, as the old walk did.
        # CASE, not a WHERE term, keeps json_extract off a payload json_valid
        # refuses: SQLite does not promise to test WHERE terms in written order.
        session = "CASE WHEN json_valid(data_json) THEN json_extract(data_json,'$.session_id') END"
        unread = (f"UNION ALL SELECT event_id,kind,ts,data_json FROM events WHERE kind IN ({marks}) "
                  "AND NOT json_valid(data_json) ")
        if session_ids is not None:
            if not session_ids:
                return latest
            wanted = sorted(session_ids)
            sql = (f"SELECT event_id,kind,ts,data_json FROM events WHERE kind IN ({marks}) "
                   f"AND json_valid(data_json) AND {session} IN ({','.join('?' for _ in wanted)}) "
                   + unread + "ORDER BY event_id DESC")
            params = (*kinds, *wanted, *kinds)
        else:
            sql = (f"SELECT event_id,kind,ts,data_json FROM events WHERE event_id IN "
                   f"(SELECT max(event_id) FROM events WHERE kind IN ({marks}) AND json_valid(data_json) "
                   f"GROUP BY kind,{session}) " + unread + "ORDER BY event_id DESC")
            params = (*kinds, *kinds)
        for row in self.store.query(sql, params):
            try:
                data = json.loads(row["data_json"])
            except (TypeError, ValueError):
                continue
            session = data.get("session_id")
            if not isinstance(session, str) or (session_ids is not None
                                                and session not in session_ids):
                continue
            latest.setdefault(f"{row['kind']}:{session}",
                              {**data, "at": row["ts"], "event_id": row["event_id"]})
        return latest

    def _lane_session_ids(self) -> list[str]:
        """Every session id subfleet itself CREATED as a headless lane (C-23.31).

        A revive's attempt records the session it continued, not one it created —
        `resume_launch` is handed the operator's own session id. Counting those
        would mark every revived session a lane run permanently, and C-23.31
        makes a lane run un-nudgeable, un-listable and un-revivable: one revive
        would retire the session from the fleet for good.

        A turn is left out for the same reason and one more. A conversation
        opened on an existing session (`conversation.open` with `native`) runs
        its turns with `--resume <that session>`, so a turn's attempt can
        record a session Subfleet did not create; and a turn's session is not a
        headless lane run, so C-23.31's label, its reason ("headless lane run")
        and its fix (`subfleet runs show`) would all be wrong for it. Turn
        sessions are reported apart, as `conversation_sessions` (C-26.13), which
        the kit excludes with its own reason. Every other kind launches under a
        `--session-id` this daemon minted, so every other kind belongs here.
        """
        return sorted({row["native_session_id"] for row in self.store.query(
            "SELECT DISTINCT a.native_session_id FROM attempts a "
            "JOIN jobs j USING(job_id) "
            "WHERE a.native_session_id IS NOT NULL AND j.kind NOT IN ('revive','turn')")
            if row["native_session_id"]})

    def _conversation_session_ids(self) -> list[str]:
        """C-26.13: every session a conversation binds or a turn job ran.

        Both halves are needed. A conversation records its session only when
        its first turn settles (`ConversationService._on_outcome`), so until
        then the turn attempt is the only record of it; and a conversation
        opened on an existing session binds it before any turn has run. Nothing
        deletes a conversation row, so a bound session stays the conversation's;
        a turn's attempt row lasts until retention prunes its job (C-26.12).
        """
        ids = {row["native_session_id"] for row in self.store.query(
            "SELECT DISTINCT a.native_session_id FROM attempts a "
            "JOIN jobs j USING(job_id) "
            "WHERE a.native_session_id IS NOT NULL AND j.kind='turn'")}
        ids |= self.conversations.store.bound_sessions()
        # Review L1: one session, one spelling. A UUID is listed in the lower
        # case Claude Code names its transcript with, as well as as recorded, so
        # a reader comparing either way finds it.
        from .conversations.store import canonical_native
        ids |= {canonical_native(item) for item in ids if item}
        return sorted(item for item in ids if item)

    def _conversation_binding(self, session_id: str | None) -> str | None:
        """What makes `session_id` a conversation's (C-26.13), or None.

        `ConversationStore` holds its own lock only inside its own methods and
        has no reference to the main store, so taking it here under the submit
        lock or the reservation transaction adds no reverse lock order. The
        main-store turn-attempt lookup uses the reserving connection there.
        """
        if not session_id:
            return None
        conversation = self.conversations.store.binding(session_id)
        if conversation:
            return f"conversation {conversation}"
        # Review L1 and the review of 3c1a34e (finding 5): a turn attempt may have
        # recorded a UUID in upper case and the request name it in lower, or the
        # reverse; both sides are compared without regard to case.
        from .conversations.store import native_any_case
        match, params = native_any_case("a.native_session_id", session_id)
        row = self.store.one(
            f"SELECT a.job_id FROM attempts a JOIN jobs j USING(job_id) "
            f"WHERE {match} AND j.kind='turn' ORDER BY a.reserved_at LIMIT 1", params)
        return f"turn job {row['job_id']}" if row else None

    def _refuse_conversation_session(self, session_id: str | None, verb: str) -> None:
        """C-26.13: a resume or revive never continues a conversation's session."""
        binding = self._conversation_binding(session_id)
        if binding:
            raise AdapterError(
                f"{verb} refused: session {session_id} belongs to {binding}, and a "
                "conversation's session continues only in its conversation",
                code=7, fix=CONVERSATION_FIX, reason="conversation-session", details={"session_verb": verb})

    def sessions(self, args: protocol.SessionsArgs) -> dict:
        action = args.action or "state"
        if action == "state":
            wanted = {s for s in args.session_ids if isinstance(s, str) and s} or None
            latest = self._session_events(
                (NUDGE_EVENT, REVIVE_EVENT, RETIRE_EVENT, UNRETIRE_EVENT), wanted)
            leases = {resource_leases.canonical_native_key(row["lease_key"]): row["holder"] for row in
                      self.store.query("SELECT lease_key,holder FROM leases "
                                       "WHERE lease_key LIKE 'session:%:revive'")}
            state: dict[str, dict] = {}
            for session in sorted(wanted or {key.split(":", 1)[1] for key in latest}):
                retired = latest.get(f"{RETIRE_EVENT}:{session}")
                cleared = latest.get(f"{UNRETIRE_EVENT}:{session}")
                # Retirement is durable until the operator clears it, and both
                # halves are append-only, so the later ROW wins (C-23.35) —
                # by event_id, not by a second-precision timestamp.
                if retired and cleared and cleared["event_id"] > retired["event_id"]:
                    retired = None
                state[session] = {
                    "retired": retired,
                    "last_nudge": latest.get(f"{NUDGE_EVENT}:{session}"),
                    "last_revive": latest.get(f"{REVIVE_EVENT}:{session}"),
                    "revive_holder": leases.get(revive_lease_key(session)),
                }
            # C-26.3, D-17: listed, never nudged, revived or cold-swept.
            return {"sessions": state, "lane_sessions": self._lane_session_ids(),
                    "conversation_sessions": self._conversation_session_ids()}
        if action == "revived":
            if not args.session_id:
                raise protocol.ProtocolError("sessions revived: session_id is required", reason="sessions-id",
                                             details={"action": "revived"})
            # C-23.39: retain the operator's model substitution as history.
            # Admission remains governed by the live lease (C-23.55).
            data = {"session_id": args.session_id, "dedupe_key": args.dedupe_key,
                    **args.detail}
            with self.store.transaction(audit_kind(REVIVE_EVENT), data=data) as tx:
                tx.execute("INSERT INTO events(ts,kind,data_json) VALUES (?,?,?)",
                           (utcnow(), REVIVE_EVENT, json.dumps(data, sort_keys=True)))
            return {"session_id": args.session_id, "recorded": True}
        if action in ("retire", "unretire"):
            if not args.session_id:
                raise protocol.ProtocolError(f"sessions {action}: session_id is required", reason="sessions-id",
                                             details={"action": action})
            kind = RETIRE_EVENT if action == "retire" else UNRETIRE_EVENT
            data = {"session_id": args.session_id, "reason": args.reason, **args.detail}
            with self.store.transaction(audit_kind(kind), data=data) as tx:
                tx.execute("INSERT INTO events(ts,kind,data_json) VALUES (?,?,?)",
                           (utcnow(), kind, json.dumps(data, sort_keys=True)))
            return {"session_id": args.session_id, "action": action, "recorded": True}
        if action == "nudged":
            if not args.session_id:
                raise protocol.ProtocolError("sessions nudged: session_id is required", reason="sessions-id",
                                             details={"action": "nudged"})
            if self._conversation_binding(args.session_id):
                # C-26.3, C-26.13, D-17: a nudge would be a second writer in the
                # session of a conversation, or of a turn that ran there before its
                # conversation recorded the session, in either spelling.
                return {"recorded": False, "session_id": args.session_id,
                        "reason": "bound to a Subfleet conversation, which continues it (C-26.3)"}
            # C-23.33's dedupe and cooldown are re-checked HERE, inside the
            # transaction that records the nudge, so two sweeps racing over one
            # session cannot both reserve it. The worker has already decided
            # eligibility against the transcript (C-23.34); this is the lock.
            with self.store.transaction(audit_kind(NUDGE_EVENT),
                                        data={"session_id": args.session_id}) as tx:
                previous = self._session_events((NUDGE_EVENT,), {args.session_id}).get(
                    f"{NUDGE_EVENT}:{args.session_id}")
                if previous and not args.force:
                    if args.dedupe_key and previous.get("dedupe_key") == args.dedupe_key:
                        return {"recorded": False, "session_id": args.session_id,
                                "reason": "already nudged at this interruption point",
                                "last_nudge": previous}
                    cooldown = args.cooldown_s
                    if cooldown and previous.get("at"):
                        elapsed = age(previous["at"])
                        if elapsed < float(cooldown):
                            return {"recorded": False, "session_id": args.session_id,
                                    "reason": (f"nudged {int(elapsed)}s ago "
                                               f"(cooldown {int(float(cooldown))}s)"),
                                    "last_nudge": previous}
                data = {"session_id": args.session_id, "dedupe_key": args.dedupe_key,
                        "kind": args.kind, **({"forced": True} if args.force else {}),
                        **args.detail}
                tx.execute("INSERT INTO events(ts,kind,data_json) VALUES (?,?,?)",
                           (utcnow(), NUDGE_EVENT, json.dumps(data, sort_keys=True)))
            return {"recorded": True, "session_id": args.session_id,
                    "dedupe_key": args.dedupe_key, "kind": args.kind}
        raise protocol.ProtocolError(f"unknown sessions action {action!r}", reason="sessions-action")

    def wait(self, args: protocol.WaitArgs, arrived: float | None = None, *,
             client_gone: Callable[[], bool] | None = None) -> dict:
        """C-15.4's long poll. The deadline runs from `arrived`, when the request was
        read: one that waited for a thread past its client's deadline looks once and
        answers (review of the descriptor hotfix, F1). With `client_gone` it also
        ends, within `CLIENT_POLL_S`, when its client has closed its socket (C-16.7)."""
        try:
            deadline = (time.monotonic() if arrived is None else arrived) + max(
                0, min(float(args.deadline_s), WAIT_POLL_MAX_S))
        except (TypeError, ValueError):
            raise protocol.ProtocolError("deadline_s must be a number", reason="wait-deadline") from None
        job_ids = args.job_ids
        # C-15.10: ids this poll resolves itself (`--mine`, `--last`) were rows when
        # `list` read them, and retention (C-8.4) may retire one before the poll
        # ends. Such a job is skipped and named in `retired`. Only caller-named
        # jobs can be answered from a saved outcome.
        retired: set[str] | None = None
        if not job_ids:
            job_ids = [j["job_id"] for j in self.dispatch("list", {"mine": args.mine, "last": 1 if args.last else None})["jobs"]]
            retired = set()
        # C-15.5: this waiter reads the store when it starts and when the hub,
        # which reads once for every waiter after each commit, says its jobs may
        # be done. It registers before its first read, so no commit is missed; a
        # waiter used to re-read every job on every wake-up of every waiter.
        with self.wait_hub.watching(job_ids) as ready:
            read = True
            while True:
                if read:
                    ready.clear()
                    answer = self._wait_answer(job_ids, retired=retired)
                    if answer is not None:
                        return answer
                    read_at = time.monotonic()
                remaining = deadline - time.monotonic()
                if remaining <= 0 or self.stopping.is_set():
                    # C-15.5: once more when the deadline passes, or the daemon
                    # stops, always: a job that ended after the hub's last look is
                    # answered, never reported as a timeout (review of 3c8fe55, P0).
                    # Even after a read on this pass: its snapshot may predate a
                    # commit that has not woken this waiter yet, since the hub wakes
                    # only after its own read (reviews r2 and r3, P2). It costs one
                    # read per timed-out poll.
                    answer = self._wait_answer(job_ids, retired=retired)
                    # C-15.10: the next poll's `list` no longer names a job retired
                    # in this one, so a timeout still says which were skipped.
                    return answer if answer is not None else {"timeout": True, **_retired_field(retired)}
                if client_gone is not None and client_gone():
                    # C-16.7: no one is left to read the answer. Stop now, not at
                    # the deadline, and free this thread and the client's descriptor.
                    # A stream this daemon ended itself is not a client leaving.
                    if not getattr(client_gone, "ended_here", lambda: False)():
                        self._count_connection("abandoned", "wait")
                    return {"timeout": True}
                read = ready.wait(remaining if client_gone is None
                                  else min(remaining, descriptors.CLIENT_POLL_S))
                # A hub that cannot run (no thread to be had) leaves each waiter
                # to read for itself, every `recheck_s` (C-15.5).
                read = read or (not self.wait_hub.running
                                and time.monotonic() - read_at >= self.wait_hub.recheck_s)

    def _wait_answer(self, job_ids: list[str], *, retired: set[str] | None = None) -> dict | None:
        """The answer to a `wait` if every job has ended and every export is done.

        With `retired`, the poll resolved its own ids (C-15.10): a listed job whose
        row retention has since deleted is added to it and left out. A named
        job needs either a row or a recorded terminal outcome."""
        prunes = {}
        with self.store.snapshot():         # one committed state for the whole answer
            if retired is None:
                jobs = []
                for job_id in job_ids:
                    try:
                        jobs.append(self._job(job_id))
                    except protocol.ProtocolError as exc:
                        if exc.reason != "unknown-job" or not refusals.checked("job_id", job_id):
                            raise
                        event = _prune_event(self.store, job_id)
                        if event is None:
                            raise
                        prunes[job_id] = event, exc
            else:
                rows = {j: self.store.get_job(j) for j in job_ids}
                retired.update(j for j, row in rows.items() if row is None)
                jobs = [row for row in rows.values() if row is not None]
            # C-8.5: a host push's outcome is part of the answer, as an export is.
            pending_exports = any(self.store.one("SELECT 1 FROM leases WHERE holder=? AND (lease_key LIKE 'out:%' "
                                                 "OR lease_key LIKE 'push:%')", (j["job_id"],))
                                  for j in jobs if j["state"] == "succeeded")
            complete = all(j["state"] in TERMINAL for j in jobs) and not pending_exports
            if complete:
                for job in jobs:
                    attempt = self.store.one(
                        "SELECT * FROM attempts WHERE job_id=? ORDER BY seq DESC LIMIT 1", (job["job_id"],))
                    job["attempt"] = shell_flags(attempt) if attempt is not None else None
                    job["notices"] = self.store.query("SELECT * FROM notices WHERE job_id=? ORDER BY notice_id", (job["job_id"],))
        # Release the snapshot (and its reader or store lock) before filesystem
        # I/O. Validate every missing id even if another job is still running.
        if prunes:
            rows = {job["job_id"]: job for job in jobs}
            for job_id, (event, unknown) in prunes.items():
                try:
                    from .retention_offload import retired_job
                    saved = retired_job(self.root, job_id, event)
                except Exception:
                    raise unknown from None
                if not saved or saved.get("job_id") != job_id or saved.get("state") not in TERMINAL:
                    raise unknown
                rows[job_id] = {"job_id": job_id, "state": saved["state"], "rc": saved["rc"], "retired": True}
            jobs = [rows[j] for j in job_ids]
        if not complete:
            return None
        return {"jobs": [public_job(job) for job in jobs], "timeout": False, **_retired_field(retired)}

    def _running_s(self, job_id: str, *, finishing_attempt_id: str | None = None) -> float:
        """D-WALL1: counted provider execution, ending at a known exit.

        Finalization preserves the provider's finished_at; settlement and
        export spend no budget. Only a provider that may still be running is
        charged to now. Legacy and unlaunched rows without a start spend none.
        Terminal outside faults give back their time unless stopped or quarantined.
        The finishing attempt still counts for its own overrun comparison.
        """
        now = datetime.now(timezone.utc).isoformat()
        total = 0.0
        for row in self.store.query("SELECT attempt_id,state,started_at,finished_at,outcome_class,killed_by "
                                    "FROM attempts WHERE job_id=?",
                                    (job_id,)):
            if row["state"] == "reserved":
                continue
            if (row["attempt_id"] != finishing_attempt_id and row["state"] in _WALL_EXEMPT_STATES
                    and row["outcome_class"] in WALL_EXEMPT_OUTCOME_CLASSES and row["killed_by"] is None):
                continue
            start = row["started_at"]
            end = row["finished_at"] or (now if row["state"] in ("starting", "running") else None)
            if start and end:
                total += max(0.0, _seconds_between(start, end))
        return total

    def _enforce_wall(self, a: dict, job: dict) -> bool:
        if a["state"] not in ("starting", "running") or a.get("finished_at") \
                or job["state"] in TERMINAL or job["cancel_requested_at"]:
            return False
        running_s = self._running_s(job["job_id"])
        if running_s < job["max_wall_s"]:
            return False
        adir = attempt_dir(self.root, a["job_id"], a["seq"])
        # Inspection may have waited across the cap, or used a shared table
        # taken before the provider exited. Receipts and a fresh exit check
        # take precedence over that table's earlier observation of liveness.
        receipt = self._read_json(adir / "exit.json")
        if receipt:
            self._begin_finalizing(a, receipt)
            return False
        if a["guardian_pid"]:
            alive = procs.liveness(a["guardian_pid"], a["boot_id"], a["proc_start"])
            receipt = self._read_json(adir / "exit.json")
            if receipt:
                self._begin_finalizing(a, receipt)
                return False
            if alive != "alive":
                if alive == "dead" and a["state"] == "running":
                    began = time.monotonic()
                    census = self._contain(a)
                    if census.containment_empty:
                        self._lost(a, census=census, began=began)    # one census (C-5.9)
                    else:
                        self._kill_attempt(a, lost=True)
                return False
        return self._request_cancel(
            job["job_id"], {"by": "daemon", "reason": "max_wall_s", "running_s": running_s},
            attempt_id=a["attempt_id"], killed_by="max_wall_s")

    def _cancel_info(self, job_id: str) -> dict | None:
        if not self._job(job_id)["cancel_requested_at"]:
            return None
        row = self.store.one("SELECT ts,data_json FROM events WHERE job_id=? AND kind='job.cancel_requested' "
                             "AND event_id>COALESCE((SELECT MAX(event_id) FROM events WHERE job_id=? "
                             "AND kind='job.wall_cancel_superseded'),0) ORDER BY event_id DESC LIMIT 1", (job_id, job_id))
        return cancel_info(row["ts"], row["data_json"]) if row else None

    def _start_stop_delivery(self, a: dict, frame: Frame, seq: int) -> StopDelivery:
        """Commit a relay stop's intent before transmission, then enrich its clock.

        Separate from kill_started so a concurrent runner cannot take the kill
        protocol's event id. Both kinds participate in the same ordering check.
        A crash or uncertain acknowledgement leaves the intent conservative.
        """
        from .conversations.runner import StopDelivery

        data = {"via": "relay", "op": frame.op, "tag": frame.tag, "seq": seq, "signal_pending": True}
        with self.store.transaction("attempt.stop_delivery_recorded", job_id=a["job_id"],
                                    attempt_id=a["attempt_id"]) as tx:
            event_id = tx.execute("INSERT INTO events(ts,kind,job_id,attempt_id,data_json) VALUES (?,?,?,?,?)",
                                  (utcnow_ms(), "attempt.stop_delivery", a["job_id"], a["attempt_id"],
                                   json.dumps(data))).lastrowid
        # Fallback for direct test transports. Production refreshes this after
        # connecting/encoding, immediately before the socket's sendall, just as
        # group signals refresh after their identity reads.
        sent_at = utcnow_ms()

        def before_send() -> None:
            nonlocal sent_at
            sent_at = utcnow_ms()

        def record(sent: bool) -> None:
            result = {**data, "signal_pending": False, "signal_sent": sent,
                      "signal_at": sent_at if sent else None}
            with self.store.transaction("attempt.stop_delivery_recorded", job_id=a["job_id"],
                                        attempt_id=a["attempt_id"]) as tx:
                tx.execute("UPDATE events SET ts=?,data_json=? WHERE event_id=?",
                           (sent_at, json.dumps(result), event_id))
        return StopDelivery(before_send=before_send, record=record)

    def _receipt_precedes_signal(self, a: dict, receipt: dict) -> bool:
        """C-9.2: exit strictly before every group signal and relay stop delivery.

        Historical kill intents without a signal clock cannot prove ordering.
        A second-precision receipt cannot resolve an exit in the signal's second.
        """
        # The receipt's signal may be the provider's own earlier failure.
        # Daemon signal evidence decides ordering; synthetic kill receipts do not.
        if receipt.get("rc") is None or receipt.get("killed_by"):
            return False
        for event in self.store.query("SELECT event_id,data_json FROM events WHERE attempt_id=? "
                                      "AND kind IN ('attempt.kill_started','attempt.stop_delivery')", (a["attempt_id"],)):
            data = json.loads(event["data_json"])
            if data.get("signal_pending") is True:
                return False
            if data.get("signal_sent") is False:
                continue
            try:
                finished_at = receipt["finished_at"]
                finished = datetime.fromisoformat(finished_at.replace("Z", "+00:00"))
                signalled = datetime.fromisoformat(data["signal_at"].replace("Z", "+00:00"))
                if "." not in finished_at:
                    signalled = signalled.replace(microsecond=0)
                if finished >= signalled:
                    return False
            except (KeyError, TypeError, ValueError):
                return False
        return True

    def _supersede_wall_cancel(self, a: dict, receipt: dict) -> None:
        """Supersede only an effective wall request for a proven pre-signal exit.

        The original request stays in the audit trail. A client that has since
        asked to cancel remains effective, including after a wall signal.
        """
        with self.store.transaction("job.wall_cancel_superseded", job_id=a["job_id"],
                                    attempt_id=a["attempt_id"], data={"reason": "provider-exited"}) as tx:
            actual = self.store.get_attempt(a["attempt_id"])
            request = self._cancel_info(a["job_id"])
            if actual["killed_by"] != "max_wall_s" or not request \
                    or request.get("by") != "daemon" or request.get("reason") != "max_wall_s" \
                    or not self._receipt_precedes_signal(a, receipt):
                return
            tx.execute("UPDATE jobs SET cancel_requested_at=NULL WHERE job_id=?", (a["job_id"],))
            tx.execute("UPDATE attempts SET killed_by=NULL WHERE attempt_id=?", (a["attempt_id"],))

    @staticmethod
    def _cancel_requester(job: dict, data: dict) -> str:
        if data.get("by") == "daemon" and data.get("reason") == "max_wall_s":
            parent = f" from parent {data['parent_job_id']}" if data.get("parent_job_id") else ""
            return f"cancel requested by max_wall_s{parent}"
        if data.get("by") != "client" or data.get("session_id") is None or not job.get("caller_session") \
                or job["caller_session"] == data.get("session_id"):
            return ""
        return (f"cancel requested by session {data.get('session_id') or '(unknown)'} "
                f"(pid {data.get('pid') if data.get('pid') is not None else 'unknown'}): {data['reason']}")

    def _wall_exited_descendants(self, job_id: str) -> set[str]:
        """Receipt preflight outside the settlement transaction (C-3.3)."""
        exited = set()
        # Read receipts off-lock: a completed dependent's result survives
        # its parent's wall too, even before its row has been refreshed.
        descendants = self.store.query(
            "WITH RECURSIVE family(job_id) AS (SELECT ? UNION ALL SELECT j.job_id "
            "FROM jobs j JOIN family f ON j.parent_job_id=f.job_id WHERE j.independent=0) "
            "SELECT a.job_id,a.seq,a.state,a.finished_at FROM attempts a JOIN family f USING(job_id) "
            "WHERE a.job_id<>? AND a.state IN ('starting','running','finalizing') "
            "AND a.seq=(SELECT MAX(p.seq) FROM attempts p WHERE p.job_id=a.job_id)", (job_id, job_id))
        for a in descendants:
            if a["state"] == "finalizing" or a["finished_at"]:
                exited.add(a["job_id"])
                continue
            try:
                receipt = self._read_json(attempt_dir(self.root, a["job_id"], a["seq"]) / "exit.json")
            except (OSError, ValueError, RecursionError):
                receipt = None  # An unreadable child must not hold back the parent's stop.
            if receipt:
                exited.add(a["job_id"])
        return exited

    def _request_cancel(self, job_id: str, data: dict, *, family: bool = False,
                        without_attempt: bool = False, attempt_id: str | None = None,
                        killed_by: str | None = None, exited: set[str] | None = None) -> bool:
        """D-KILL1: requests and requester notices commit with cancellation.

        The first request wins except that a client replaces a pending wall.
        A wall cascades only after its parent's attempt settles interrupted.

        A family shares one instant and transaction; every affected job has its
        own event so inspection never has to guess which parent was cancelled.
        """
        wall_family = family and data.get("by") == "daemon" and data.get("reason") == "max_wall_s"
        if exited is None:
            exited = self._wall_exited_descendants(job_id) if wall_family else set()
        changed = unrun = False
        family_sql = ("WITH RECURSIVE family(job_id) AS (SELECT ? UNION ALL SELECT j.job_id "
                      "FROM jobs j JOIN family f ON j.parent_job_id=f.job_id WHERE j.independent=0) "
                      if family else "WITH family(job_id) AS (SELECT ?) ")
        # C-5.9 (review r4 of #240, P3-1): a job this ends from the queue may still hold its
        # worktree key, kept when start grace queued it again; its cwd scan is taken here,
        # before the transaction, as the export takes its own. One statement finds them; a
        # job not scanned keeps the key it holds by the transaction. A finished job, one whose
        # export is pending included, is not scanned: the transaction leaves it alone. Nor is
        # any job when this thread is already in a transaction (review r5 of #240, P3-1): the
        # wall's cascade runs in the one that settles its parent's attempt, and a scan of every
        # process's cwd there held the store's write lock for seconds. Each job keeps its key
        # as a job not scanned does, and the cwd worker settles the row.
        observers = {} if self.store._holds_writer() else {
            row["job_id"]: self._scan_observers(row["job_id"]) for row in self.store.query(
                family_sql + "SELECT f.job_id FROM family f JOIN jobs j USING(job_id) WHERE "
                "j.state NOT IN ('succeeded','failed','cancelled','lost') AND EXISTS (SELECT 1 FROM leases l "
                "WHERE l.holder=f.job_id AND l.lease_key LIKE 'worktree:%') AND NOT EXISTS (SELECT 1 FROM "
                "attempts a WHERE a.job_id=f.job_id AND a.state IN ('reserved','starting','running',"
                "'finalizing','quarantined'))", (job_id,))}
        with self.store.transaction("job.cancel_checked", job_id=job_id, attempt_id=attempt_id) as tx:
            job = self._job(job_id)
            if job["state"] in TERMINAL and not job["cancel_requested_at"]:
                return False
            if without_attempt and tx.execute("SELECT 1 FROM attempts WHERE job_id=?", (job_id,)).fetchone():
                return False
            rows = (tx.execute(family_sql + "SELECT j.* FROM jobs j JOIN family f USING(job_id)", (job_id,)).fetchall()
                    if family else [job])
            now = utcnow()
            for raw in rows:
                row = dict(raw)
                if row["state"] in TERMINAL:
                    continue
                replacing_wall = False
                if row["cancel_requested_at"]:
                    effective = self._cancel_info(row["job_id"]) or {}
                    replacing_wall = (data.get("by") == "client" and effective.get("by") == "daemon"
                                      and effective.get("reason") == "max_wall_s")
                    if not replacing_wall:
                        continue
                if wall_family and row["job_id"] != job_id:
                    latest = tx.execute("SELECT state,finished_at FROM attempts WHERE job_id=? "
                                        "ORDER BY seq DESC LIMIT 1", (row["job_id"],)).fetchone()
                    if row["job_id"] in exited or latest and (latest["state"] == "finalizing" or
                            latest["state"] in ("starting", "running") and latest["finished_at"]):
                        continue  # Includes an exit recorded after the receipt preflight.
                record = data if row["job_id"] == job_id else {**data, "parent_job_id": job_id}
                if row["job_id"] != job_id and data["by"] == "daemon":
                    record["running_s"] = self._running_s(row["job_id"])
                # Nested savepoints keep descendant events atomic with the root.
                with self.store.transaction("job.cancel_requested", job_id=row["job_id"],
                                            attempt_id=attempt_id if row["job_id"] == job_id else None,
                                            data=record) as inner:
                    changed = True
                    inner.execute("UPDATE jobs SET cancel_requested_at=? WHERE job_id=?", (now, row["job_id"]))
                    if wall_family:
                        inner.execute("UPDATE attempts SET killed_by=COALESCE(killed_by,'max_wall_s') WHERE job_id=? "
                                      "AND state IN ('starting','running')", (row["job_id"],))
                    if replacing_wall:
                        inner.execute("UPDATE attempts SET killed_by='operator' WHERE job_id=? AND killed_by='max_wall_s' "
                                      "AND state IN ('starting','running','finalizing')", (row["job_id"],))
                    if row["job_id"] == job_id and killed_by:
                        inner.execute("UPDATE attempts SET killed_by=? WHERE attempt_id=?", (killed_by, attempt_id))
                    active = inner.execute("SELECT 1 FROM attempts WHERE job_id=? AND state IN "
                                           "('reserved','starting','running','finalizing','quarantined')",
                                           (row["job_id"],)).fetchone()
                    requester = self._cancel_requester(row, record)
                    if not active:
                        inner.execute("UPDATE jobs SET state='cancelled',rc=130,finished_at=?,wait_reason=NULL,"
                                      "next_check_at=NULL WHERE job_id=?", (now, row["job_id"]))
                        retained = self._release_ending(inner, row["job_id"], None,     # C-5.5
                                                        observers.get(row["job_id"]))
                        earlier = self._earlier_attempt(inner, row)
                        summary = "cancelled while waiting to retry" + earlier if earlier else "cancelled before launch"
                        self._notice(inner, row, summary + retained + ("\n" + requester if requester else ""))
                        unrun = unrun or _unrun_scope(row)
                    elif requester and row["caller_session"]:
                        inner.execute("INSERT INTO service_notices(session_id,text,state,created_at) "
                                      "VALUES(?,?,'pending',?)", (row["caller_session"], f"{row['job_id']}: {requester}", now))
        if changed:
            self._notify()
        if unrun:
            # C-6.20: a job cancelled before any attempt gives back the tree admission cut;
            # a cancel outside the sweep's scope, a turn's above all, offers nothing.
            self._offer_unrun_sweep()
        return changed

    def kill(self, args: protocol.KillArgs, *, pid: int | None = None) -> dict:
        job = self._job(args.job_id)
        quarantine = self.store.one("SELECT * FROM attempts WHERE job_id=? AND state='quarantined' ORDER BY seq DESC LIMIT 1", (args.job_id,))
        if args.confirm_dead or args.force_release:
            if not quarantine:
                if args.confirm_dead and job["state"] in TERMINAL:
                    # D-KILL4, C-5.7: never "dead" while the last attempt's census
                    # is not verified empty, quarantined or not.
                    live = self._terminal_census(args.job_id)
                    if live is not None:
                        a, census = live
                        then = (f"`subfleet kill {args.job_id}` contains them" if self._may_signal(a, census)
                                else "none of them may be signalled, so they hold it until they exit")
                        return {"job_id": args.job_id, "status": "not quarantined",
                                "detail": f"attempt a{a['seq']} still has {self._census_words(census)}; nothing "
                                          f"was released; {then}"}
                return {"job_id": args.job_id, "status": "already finished" if job["state"] in TERMINAL else "not quarantined"}
            self._schedule("resolve:" + args.job_id, self._resolve_quarantine, quarantine, args)
            return {"job_id": args.job_id, "status": "resolution requested"}
        if job["state"] in TERMINAL:
            # D-KILL4: a finished job whose last attempt still has census members
            # (an attempt an older daemon finalized, or a quarantine) is contained
            # again: the kill protocol against the full census, on a worker.
            live = self._terminal_census(args.job_id)
            if live is not None:
                a, census = live
                # Fix round 2b, decision 2 (review r2's P3-2): a census whose members no source
                # may signal (a stranger's leaderless group at the recorded pgid, held parents)
                # schedules no protocol, which could only spend a TERM grace and push the
                # attempt's real round out of its evidence; an unverifiable one too, unless a
                # verifiable read could attribute a member (review r3's P3-1).
                contain = self._may_signal(a, census)
                if contain:
                    self._schedule("recontain:" + args.job_id, self._recontain, a, census)
                if job["cancel_requested_at"]:
                    # A cancelled parent's kill still cascades to live dependents (C-7.3).
                    self._request_cancel(args.job_id, {"by": "client", "session_id": args.session_id,
                                                       "pid": pid, "reason": args.reason or "client-request"},
                                         family=True)
                if not contain:
                    return {"job_id": args.job_id, "status": "already finished",
                            "detail": f"attempt a{a['seq']}: {self._held_words(census)}"}
                return {"job_id": args.job_id, "status": "containment requested",
                        "detail": f"attempt a{a['seq']}: {self._census_words(census)}; the kill protocol "
                                  f"runs now; `subfleet runs show {args.job_id}` and the next kill report its result"}
            last = self.store.one("SELECT * FROM attempts WHERE job_id=? ORDER BY seq DESC LIMIT 1", (args.job_id,))
            rounds = json.loads((last or {}).get("evidence_json") or "{}").get("recontainment")
            if rounds and not job["cancel_requested_at"]:
                result = rounds[-1]
                return {"job_id": args.job_id, "status": "already finished",
                        "detail": f"attempt a{last['seq']} re-contained at {result['at']}: "
                                  + ("verified empty" if result["contained"] else
                                     "survivors remained: " + ", ".join(f"pid {p}" for p in result["survivors"]))}
        if job["state"] in TERMINAL and not job["cancel_requested_at"]:
            return {"job_id": args.job_id, "status": "already finished"}
        requested = self._request_cancel(args.job_id, {"by": "client", "session_id": args.session_id,
                                                      "pid": pid, "reason": args.reason or "client-request"}, family=True)
        if not requested and self._job(args.job_id)["state"] in TERMINAL:
            return {"job_id": args.job_id, "status": "already finished"}
        return {"job_id": args.job_id, "status": "cancel requested"}

    def _terminal_census(self, job_id: str) -> tuple[dict, procs.Containment] | None:
        """D-KILL4: the last attempt of a finished job, and its census, when that census
        is not empty (cwd holders aside, C-5.5); None when it is, or when the attempt
        never had a guardian (nothing launched) or is still live."""
        a = self.store.one("SELECT * FROM attempts WHERE job_id=? ORDER BY seq DESC LIMIT 1", (job_id,))
        if not a or a["state"] in LIVE or not a.get("guardian_pid"):
            return None
        census = self._contain(dict(a))
        return None if census.containment_empty else (dict(a), census)

    def _may_signal(self, a: dict, census: procs.Containment) -> bool:
        """Fix round 2b, decision 2: would C-5.6's protocol have anything to signal in this
        census? A verifiable one with no member C-5.4 allows (`_signal_reasons`) has only
        held members, which no protocol may signal.

        Review r3 of #250, P3-1: an unverifiable census runs the protocol only when a
        verifiable read could attribute a member: one the walk or the responsibility
        source names, which only this census's unverifiability keeps from being a target,
        or no member at all, as when the listing failed and could have missed any. The
        protocol's own censuses may verify. A member only a leaderless group at the
        recorded pgid names, and a held parent, are attributed by no read; nor is a
        member `_never_signalled`, or one an unverifiable census first recorded or that
        sits below one (`_tainted`). A census that cannot verify those (a legacy attempt
        boot: the group's boot never compares) ran a protocol on every `kill` that could
        signal nothing, and its "next `kill`" never reported the last result.

        Review r1 of #276, P2-1: so is a member whose source attributes it in any census (a
        marked or parent-chain member, a group member under a verified leader, or an owned
        one, its `owned_identities` record not of another boot than the attempt's, at a pid
        this census has not proven recycled) but whose identity this census could not read:
        `_signal_reasons` skips it only for want of that identity, and a read that captures
        it signals it (an owned one when it captures the recorded identity). An owned member
        needs its own term (review r2 of #276): the walk term drops it when a tainted census
        parent taints it by its link, while `_signal_reasons` reads the owned record before
        any taint. Only those sources count here: a member only a leaderless group names,
        with no identity, is still attributed by no read."""
        if Daemon._signal_reasons(self, a, census):
            return True
        if not census.unverifiable:
            return False
        if not census.live_pids and not census.held_pids:
            return True
        never = Daemon._never_signalled(self, a)
        evidence = json.loads(a.get("evidence_json") or "{}")
        boot = Daemon._attempt_boot(self, a)
        # As `_signal_reasons` reads it: an owned identity of another boot attributes nothing; nor does
        # one at a pid this census proved recycled, which holds another process than each record of it.
        owned = {int(pid) for pid, value in (evidence.get("owned_identities") or {}).items()
                 if not procs.boot_identity.differ(value.get("boot_id"), boot)} - set(census.recycled)
        unread = (census.marker_pids | census.chain_pids | (census.live_pids & owned)
                  | (census.group_pids if census.leader_verified else frozenset())) - set(census.identities)
        if unread - census.held_pids - never:
            return True
        tainted = Daemon._tainted(evidence, census, boot)
        return bool((census.descendant_pids | census.responsible_pids) - census.held_pids - never - tainted)

    @staticmethod
    def _held_words(census: procs.Containment) -> str:
        """Fix round 2b, decision 2: `kill`'s answer for a census of held members only."""
        pids = sorted(census.live_pids | census.held_pids)
        named = ", ".join(f"pid {pid}" for pid in pids[:12]) + (", ..." if len(pids) > 12 else "")
        many = len(pids) != 1
        return (f"{len(pids)} census process{'es' if many else ''} held, never signalled ({named}): no source "
                f"attributes {'them' if many else 'it'} to the attempt (C-5.4), so no kill protocol ran")

    @staticmethod
    def _census_words(census: procs.Containment) -> str:
        def named(pids):
            pids = sorted(pids)
            return ", ".join(f"pid {pid}" for pid in pids[:12]) + (", ..." if len(pids) > 12 else "")
        # Fix 1 (P3-2): a held parent holds the attempt too, and is never signalled:
        # the operator ends it, or uses --force-release.
        held = sorted(census.held_pids)
        held_words = (f"{len(held)} held parent{'s' if len(held) != 1 else ''}, never signalled ("
                      + named(held) + ")") if held else ""
        if census.unverifiable and not census.live_pids:
            return ("a census that cannot be verified (" + "; ".join(census.errors[:3]) + ")"
                    + (f"; {held_words}" if held_words else ""))
        if not census.live_pids and held_words:
            return held_words
        pids = sorted(census.live_pids)
        return (f"{len(pids)} live census process{'es' if len(pids) != 1 else ''} (" + named(pids) + ")"
                + (f"; {held_words}" if held_words else "")
                + ("; unverifiable" if census.unverifiable else ""))

    def _recontain(self, a: dict, census: procs.Containment) -> None:
        """D-KILL4: `subfleet kill <job>` on a finished job whose last attempt's census
        is not empty. The kill protocol runs against the full census, its result is
        recorded (`recontainment` evidence, event `attempt.recontained`), and the
        attempt's state is left as it was: a quarantine still needs `--confirm-dead`
        (C-5.7), and a finished verdict is not reopened."""
        a = dict(self.store.get_attempt(a["attempt_id"]) or a)
        # The durable intent precedes every signal (C-7.3).
        self.store.add_event("attempt.recontainment_started", job_id=a["job_id"], attempt_id=a["attempt_id"],
                             data={"live_pids": sorted(census.live_pids), "signal_pending": True})
        ended = self._kill_protocol(a, census, lambda send: send(None) is not False)
        if ended is None:
            return
        census, _ = ended
        result = {"at": utcnow_ms(), "contained": census.containment_empty,
                  "survivors": sorted(census.live_pids), "unverifiable": census.unverifiable}
        with self.store.transaction("attempt.recontained", job_id=a["job_id"], attempt_id=a["attempt_id"],
                                    data=result) as tx:
            actual = self.store.get_attempt(a["attempt_id"]) or a
            current = json.loads(actual.get("evidence_json") or "{}")
            current["recontainment"] = [*current.get("recontainment", []), result][-TERMINAL_CONTAINMENT_KEPT:]
            tx.execute("UPDATE attempts SET evidence_json=? WHERE attempt_id=?",
                       (json.dumps(current), a["attempt_id"]))
        self._notify()

    def _notice(self, tx, job: dict, summary: str, *, again: bool = False) -> None:
        """C-15.1: the notice of a job the same transaction has just made terminal.

        The header is read here, from the job row as this transaction left it,
        and never from what the caller believes: `render.notice_header` names
        the job's state and rc and, only for an accepted job, the deliverable
        and the `-o` path. A caller that has not written the terminal state yet
        is a defect this refuses, not a notice to write early. `summary` is the
        caller's line(s): the final attempt's class, rc and detail, or why the
        job ended without one (incident: 2026-09-24, the header came from the
        attempt, so cancelled jobs were announced `ok; rc=0` with an `-o` path
        that was never written).

        `again` writes one more notice for a job that already has one: a
        quarantine's release whose salvage failed or left paths out (C-13.1),
        found after the job's notice went out at the quarantine.
        """
        row = tx.execute("SELECT job_id,state,rc,out_path,accepted_attempt_id,caller_session,kind,sandbox "
                         "FROM jobs WHERE job_id=?", (job["job_id"],)).fetchone()
        if row is not None and row["kind"] == "turn":
            return      # C-26.12: the conversation, not a notice, carries a turn's end
        if row is None or row["state"] not in TERMINAL:
            raise RuntimeError(f"notice for {job['job_id']} before its terminal state "
                               f"({row['state'] if row else 'no job row'})")
        if not again and tx.execute("SELECT 1 FROM notices WHERE job_id=?", (job["job_id"],)).fetchone():
            return
        if row["state"] == "cancelled":
            requester = self._cancel_requester(dict(row), self._cancel_info(row["job_id"]) or {})
            if requester and requester not in summary:
                summary += "\n" + requester
        latest = tx.execute("SELECT * FROM attempts WHERE job_id=? ORDER BY seq DESC LIMIT 1",
                            (row["job_id"],)).fetchone()
        submitted = tx.execute("SELECT data_json FROM events WHERE job_id=? AND +kind='job.submitted' "
                               "ORDER BY event_id LIMIT 1", (row["job_id"],)).fetchone()
        notice_job = {**dict(row), "attempt": dict(latest) if latest else None,
                      "uncommitted": json.loads(submitted[0] or "{}").get("uncommitted") if submitted else None}
        accounting = self._moved_on(tx.execute(
            "SELECT seq,lane_id,outcome_class,outcome_detail,evidence_json FROM attempts "
            "WHERE job_id=? AND state='failed' ORDER BY seq", (row["job_id"],)))
        text = render.notice_text(notice_job, self.root, "\n".join([summary, *accounting]))
        tx.execute("INSERT INTO notices(job_id,session_id,text,state,created_at) VALUES(?,?,?,'pending',?)",
                   (row["job_id"], row["caller_session"], text, utcnow()))
        # C-11.8: a pin notice nobody was shown says the job waits and how to fix it;
        # at the job's end, however it ended, this notice says what happened instead.
        self._withdraw_pin_notice(tx, row["job_id"], why="ended")

    @_helper_environment
    def _run_worker(self, function: Callable, *args, **kwargs):
        """Establish this daemon's helper policy on every pool invocation."""
        return function(*args, **kwargs)

    def _schedule(self, key: str, fn: Callable, *args, paced: bool = False,
                  pool: ThreadPoolExecutor | None = None) -> None:
        """Run `fn` on the worker pool (or `pool`) unless `key` is already running.

        C-5.10: `paced` is for the keys the control loop offers again every tick.
        A one-shot request (an operator's `kill --confirm-dead`) is never paced:
        nothing would offer it again, so holding it back would drop it after the
        caller was told it was accepted.
        """
        if key == "admission" and not self._admission_ready():
            return
        with self._busy_lock:
            if (key in self._busy or self.stopping.is_set()
                    or (paced and time.monotonic() < self._worker_retry_at.get(key, 0))):
                return
            self._busy.add(key)
        generation = self.store.generation
        future = (pool or self.workers).submit(self._run_worker, fn, *args)
        def done(f):
            try:
                deferred = f.result() is DEFERRED
                with self._busy_lock:
                    if not deferred:            # C-5.10: a deferred retry keeps its count
                        self._worker_failures.pop(key, None)
                    self._worker_retry_at.pop(key, None)
            except Exception as exc:
                if key == "admission":
                    self._wake_admission()          # C-5.10 alone paces failures
                # C-5.10: the existing handler scrubs and bounds the whole record,
                # including the cause's traceback, message, notes and chain.
                if not paced:
                    # True uses the active exception without Logger._log reading
                    # an exception subclass's overridden __traceback__ attribute.
                    self.log.error("worker %s failed: %s", key, failure_class(exc), exc_info=True)
                    return
                # C-5.10: the control loop offers every live key again each tick,
                # so a worker that raises at once would otherwise be retried, and
                # logged, twenty times a second for as long as the cause lasts.
                with self._busy_lock:
                    count = self._worker_failures[key] = self._worker_failures.get(key, 0) + 1
                    delay = worker_retry_delay(count)
                    self._worker_retry_at[key] = time.monotonic() + delay
                if key == "retention":
                    self.timers.mark("retention", error=failure_class(exc), next_due=after(delay))
                cause = count % WORKER_CAUSE_EVERY == 1          # 1, 33, 65, ...
                if cause or count & (count - 1) == 0:     # powers of two and each cause
                    self.log.error("worker %s failed: %s (%d in a row, next try in %g s)",
                                   key, failure_class(exc), count, delay, exc_info=cause)
            finally:
                # Waiters read only the store, so a pass during which nothing
                # was committed (a running attempt's tick, an idle admission
                # pass) has nothing to wake them for; each used to wake every
                # waiter, up to twenty times a second per live key (C-5.11).
                # The generation is global, so a concurrent commit elsewhere
                # can still wake them, which costs a waiter one cheap check.
                # Decided before the key is released, so whoever sees the key
                # free also sees this pass's wake-up.
                if self.store.generation != generation:
                    self._notify()
                with self._busy_lock:
                    self._busy.discard(key)
        future.add_done_callback(done)

    def _pending_exports(self) -> list[str]:
        """Jobs whose accepted attempt still holds a lease: an export to finish.

        One statement per tick. The sweep used to read every job that had ever
        been accepted and ask about its leases one by one: 266 statements a
        tick behind the store lock with 265 retained jobs (C-5.11, 2026-09-24).
        """
        return [row["job_id"] for row in self.store.query(PENDING_EXPORTS)]

    def _pending_worktree_holds(self) -> list[str]:
        """Finished jobs whose kept worktree row (C-5.5) still needs a cwd recheck, on restart too."""
        # Drive this per-tick look from active leases, never the retained jobs.
        held = {row['job_id'] for row in self.store.query(CWD_WORKTREE_HOLDS)}
        clocks = self.__dict__.get('_cwd_recheck_next', {})
        for job_id in clocks.copy():
            if job_id not in held:
                clocks.pop(job_id, None)
        now = time.monotonic()
        return sorted(job_id for job_id in held if now >= clocks.get(job_id, 0))

    def _worktree_observers(self, job: dict) -> frozenset[int]:
        from .retention_archive import owned_worktree
        worktree = owned_worktree(job, self.root.resolve())
        return procs.worktree_cwd_pids(worktree) if worktree is not None else frozenset()

    def _release_worktree_hold(self, job_id: str) -> None:
        clocks = self.__dict__.setdefault('_cwd_recheck_next', {})
        now = time.monotonic()
        if now < clocks.get(job_id, 0):
            return
        job = self._job(job_id)
        eligible = CWD_WORKTREE_HOLDS + "AND jobs.job_id=?"
        if not self.store.one(eligible, (job_id,)):
            clocks.pop(job_id, None)
            return
        # Success with a live holder, and an unreadable scan, are both normal
        # returns: C-5.10's exception backoff does not pace them. Recheck once
        # per existing inspection interval, measured from before the read.
        clocks[job_id] = now + self.inspect_interval_s
        try:
            if self._worktree_observers(job):
                return
        except (procs.InspectionError, OSError, ValueError):
            return                         # an unreadable cwd scan releases nothing
        with self.store.transaction('job.worktree_released', job_id=job_id) as tx:
            if not tx.execute(eligible, (job_id,)).fetchone():
                return
            # The kept rows alone: no writer's key, and no other job's row on the
            # folder (a resume's, a turn's), whoever holds the folder now.
            tx.execute("DELETE FROM leases WHERE holder=?", (folders.cwd_holder(job_id),))
        clocks.pop(job_id, None)
        self._notify()

    def _keep_for_cwd(self, tx, job_id: str, attempt_id: str | None) -> None:
        """C-5.5, C-5.9: keep a finished job's worktree for its cwd observers as reader rows.

        Called where a writable job ends with a process's cwd in its worktree, in
        the transaction that has just released the job's other leases. Each
        `worktree:` key the job or the attempt holds becomes `worktree-read:<that
        folder>:<job id>` held by `cwd:<job id>` (`folders.CWD`), in this one
        transaction, so the folder is never without a row. A reader row excludes
        no writer: a resume of the job, or a turn into its worktree, is neither
        refused at submit nor held at admission (C-6.5, C-24.5; review r3 of #240,
        P2, where the kept exclusive key refused them with nothing to resolve).
        Retention keeps a folder under one as under any reader row (C-8.4,
        C-13.4). The key is the job's own reader key on that folder, which its
        lifetime row on its run folder also is when the two folders are one; that
        row went with the job's other leases just before, so the replace takes
        nothing a live part of the job holds. Only the cwd worker releases the
        kept row (`_release_worktree_hold`), once the job and its attempts hold
        nothing else and no process has its cwd there."""
        holders = (job_id, attempt_id or job_id)
        for row in tx.execute("SELECT lease_key FROM leases WHERE lease_key LIKE 'worktree:%' "
                              "AND holder IN (?,?)", holders).fetchall():
            tx.execute("INSERT OR REPLACE INTO leases(lease_key,holder,acquired_at) VALUES(?,?,?)",
                       (folders.turn_key(row[0][len(folders.EXCLUSIVE):], job_id, writable=False),
                        folders.cwd_holder(job_id), utcnow()))
        tx.execute("DELETE FROM leases WHERE lease_key LIKE 'worktree:%' AND holder IN (?,?)", holders)

    def _ending_observers(self, job_id: str, attempt_id: str | None = None) -> frozenset[int] | None:
        """C-5.9: the cwd scan of a job that may end while it holds a `worktree:` key,
        taken before the transaction that ends it, as the export takes its own.

        That is a job ending from the queue (cancelled while it waits, `_fail_queued`)
        or with an unlaunched attempt and no census, after start grace queued it
        again holding its key (review r4 of #240, P3-1). None means keep: the scan
        could not be read, or the job held no key when asked, so none was taken
        (one it holds by its ending transaction is kept, and the cwd worker's
        recheck releases it). An empty set alone lets the key go."""
        holders = (job_id, attempt_id or job_id)
        if not self.store.one("SELECT 1 FROM leases WHERE lease_key LIKE 'worktree:%' AND holder IN (?,?)", holders):
            return None
        return self._scan_observers(job_id)

    def _scan_observers(self, job_id: str) -> frozenset[int] | None:
        try:
            return self._worktree_observers(self._job(job_id))
        except (procs.InspectionError, OSError, ValueError):
            return None                    # an unreadable scan keeps the row, as at export

    def _release_ending(self, tx, job_id: str, attempt_id: str | None, observers: frozenset[int] | None,
                        *, convert: bool = True) -> str:
        """Release the leases of a job (and its attempt) as it ends, in the ending transaction.

        A `worktree:` key is kept unless a scan showed no observer (C-5.5, C-5.9);
        when the job ends (`convert`) it becomes the reader row `_keep_for_cwd`
        makes. A job queued again keeps its own key. Returns the notice's
        `worktree retained` line, which names pids only, or ''."""
        holders = (job_id, attempt_id or job_id)
        keep = observers != frozenset() and bool(tx.execute(
            "SELECT 1 FROM leases WHERE lease_key LIKE 'worktree:%' AND holder IN (?,?)", holders).fetchone())
        # A retry keeps its bump. The terminal state update owns its release,
        # even on paths that release attempt resources before updating the job.
        tx.execute("DELETE FROM leases WHERE holder IN (?,?) AND lease_key NOT GLOB 'bump:*'" +
                   (" AND lease_key NOT LIKE 'worktree:%'" if keep else ''), holders)
        if keep and convert:
            self._keep_for_cwd(tx, job_id, attempt_id)
        return self._cwd_notice(procs.Containment(cwd_pids=observers)) if keep and convert and observers else ''

    def _cwd_wait(self, a: dict, census: procs.Containment, *, began: float) -> bool:
        timers = self.__dict__.setdefault('_cwd_settle', {})
        clocks = self.__dict__.setdefault('_cwd_wait_next', {})
        if not census.containment_empty or not census.cwd_pids:
            timers.pop(a['attempt_id'], None)
            clocks.pop(a['attempt_id'], None)
            return False
        now = time.monotonic()
        # Never sooner than an interval after the clock that allowed this census. A
        # loss's clock runs from when its inspection fell due, which lags when it ran
        # if the attempt is given a shared table that expires early (C-5.12) and each
        # census is slow: 90 censuses in 30 s at 254 ms each, against Invariant 5's 61
        # (round 4's pacing test). Finalization and start grace pass the census's own
        # start, which is never before that clock, so this changes nothing for them.
        clocks[a['attempt_id']] = max(began, clocks.get(a['attempt_id'], began)) + self.inspect_interval_s
        return now - timers.setdefault(a['attempt_id'], now) < CWD_SETTLE_S

    def _cwd_census_due(self, a: dict) -> bool:
        return time.monotonic() >= self.__dict__.get('_cwd_wait_next', {}).get(a['attempt_id'], 0)

    @staticmethod
    def _cwd_notice(census: procs.Containment) -> str:
        holders = census.to_dict()['cwd_holders']
        return '\nworktree retained: ' + '; '.join(holders) if holders else ''

    def _forget_paced(self, live: set[str]) -> None:
        """Drop pacing state for attempts that are no longer live (C-5.11).

        An attempt usually becomes terminal inside its own worker pass, after
        which the control loop never offers it again, so this is where its
        entries go.

        Worker threads write these dicts while this runs on the control loop,
        so it walks a copy: `dict.copy()` is one C call (atomic under the GIL,
        and taken under the dict's own lock without it), where walking the dict
        itself raised "dictionary changed size during iteration" whenever a
        worker added an entry mid-walk (review of 5841d8b). Popping is safe.
        """
        for pacing in (self._inspect_next,):
            for aid in [aid for aid in pacing.copy() if aid not in live]:
                pacing.pop(aid, None)
        for name in ('_counted_tables', '_last_observed_alive_write', '_cwd_settle', '_cwd_wait_next', '_containment_rounds'):
            pacing = self.__dict__.get(name, {})
            for aid in [aid for aid in pacing.copy() if aid not in live]:
                pacing.pop(aid, None)
        for aid in [aid for aid in self._inspect_retry.copy() if aid not in live]:
            self._inspect_retry.discard(aid)
        self._native &= live
        for aid in [aid for aid in self._v1_unread.copy() if aid not in live]:
            self._v1_unread.pop(aid, None)

    def _note_ownership_unread(self, aid: str, exc: BaseException) -> None:
        """Log an attempt whose v1 ownership could not be read, on the 1st, 2nd,
        4th, ... consecutive tick (as C-5.10 logs a failing worker), type only."""
        count = self._v1_unread[aid] = self._v1_unread.get(aid, 0) + 1
        if count & (count - 1) == 0:
            self.log.error("attempt %s: whether v1 owns it could not be read: %s (%d ticks in a row); "
                           "no pass is given until it can (principle 3)", aid, type(exc).__name__, count)

    def _v1_owned(self, aid: str) -> bool:
        """Whether v1 still executes this live attempt (`imported_external`), read
        from its row until the answer is no (C-5.11)."""
        if aid in self._native:
            return False
        row = self.store.one("SELECT evidence_json,state FROM attempts WHERE attempt_id=?", (aid,))
        if row is not None and imported_external(row):
            return True
        self._native.add(aid)
        return False

    def _has_work(self, a: dict) -> bool:
        """C-5.11: whether a pass over this live attempt could do anything this tick.

        `_process_attempt` on a running attempt reads its exit receipt, its job's
        cancel request and its wall limit, and then inspects its processes if an
        inspection is due (C-5.12). When there is no receipt, no cancel request,
        the wall limit is not reached and no inspection is due, it returns having
        done nothing. That is what this answers, from the tick's one statement
        and one `stat`, so that only an attempt with something to do costs a
        worker. It decides nothing: the pass reads everything again for itself.
        Every doubt is a yes.

        `_worker_failures` is a yes for the pacing, not for any action: a pass
        whose last run raised may act on nothing, but its success is what clears
        C-5.10's count, and withheld, a stale count would back the next real
        failure off longer than it should.
        """
        aid = a["attempt_id"]
        if a["state"] != "running" or a["max_wall_s"] is None:
            return True                     # launching, starting, finalizing; or a job row to miss
        if aid in self._inspect_retry or aid in self._worker_failures:
            return True                     # C-5.10: a pass that raised is repeated on its clock
        if time.monotonic() >= self._inspect_next.get(aid, 0):
            return True                     # C-5.12: an inspection is due
        # Each prior duration includes a millisecond of rounding allowance in
        # the tick projection. Offer early; only the pass's exact sum can act.
        if a["cancel_requested_at"] or (a["prior_running_s"] + max(0.0, age(a["started_at"]))
                                         >= a["max_wall_s"]):
            return True
        child = self._children.get(aid)
        if child is not None and child.poll() is not None:
            return True                     # the guardian ended: the pass lets go of it
        try:
            os.stat(attempt_dir(self.root, a["job_id"], a["seq"]) / "exit.json")
        except FileNotFoundError:
            return False
        except OSError:
            pass                            # unreadable is the pass's to report
        return True

    @_helper_environment
    def _control(self) -> None:
        # Recovery uses the same idempotent workers as normal execution. A
        # reserved row absent from this process's launch set was never granted
        # permission to run by this daemon instance.
        while not self.stopping.is_set():
            try:
                live = self.store.query(LIVE_TICK)
                self._forget_paced({a["attempt_id"] for a in live})
                self._forget_answers({a["attempt_id"] for a in live})        # C-6.14
                for a in live:
                    # Migration principle 3: a doubt about whether v1 still owns
                    # the run is a no. No pass is given; it is asked again next
                    # tick, and an error never ends the tick for other keys.
                    try:
                        owned = self._v1_owned(a["attempt_id"])
                    except Exception as exc:        # noqa: BLE001 - logged, bounded
                        self._note_ownership_unread(a["attempt_id"], exc)
                        continue
                    self._v1_unread.pop(a["attempt_id"], None)
                    if owned:
                        continue                    # v1 still owns it (principle 3)
                    # C-5.11: every live attempt is looked at each tick; the pool
                    # is given those a pass could do something for. Every doubt
                    # about what a pass would do is a yes, an error in the look
                    # included: the pass raises it, keyed to this attempt, and
                    # C-5.10 paces it. Raised here, it would end the tick for
                    # every other key.
                    try:
                        offer = self._has_work(a)
                    except Exception:               # noqa: BLE001 - the pass reports it
                        offer = True
                    if offer:
                        self._schedule(a["attempt_id"], self._process_attempt, a["attempt_id"], paced=True)
                for job_id in self._pending_exports():
                    self._schedule("export:" + job_id, self._export, job_id, paced=True)
                for job_id in self._pending_worktree_holds():
                    self._schedule("cwd:" + job_id, self._release_worktree_hold, job_id, paced=True)
                if self._recovery_complete.is_set():
                    self._schedule("caller-notices", self._wake_callers, paced=True)
                    self._schedule("conversations", self.conversations.tick, paced=True)
                    self._schedule("admission", self._admit, paced=True)
                    # C-26.9: turns also have a pass of their own, so a person's
                    # turn never waits for a detached pass to reach it.
                    self._schedule("admission:turns", self._admit_turns, paced=True)
                    self.timers.tick()
                else:
                    self._schedule("timer-recovery", self._recover_then_start_timers, paced=True)
                if self._retention_due():
                    self._schedule("retention", self._retention, paced=True)
                self._control_traced.clear()
            except Exception as exc:
                first = self._first_trace(self._control_traced, raise_signature(exc))
                self.log.error("control iteration failed: %s", failure_class(exc),
                               exc_info=first)
            self.stopping.wait(self.tick_s)

    @staticmethod
    def _first_trace(traced: set[tuple], signature: tuple) -> bool:
        """C-5.10: remember a new signature, starting again when the set is full.
        A signature that cannot be compared is new: the cause is logged, and the
        handler that asked never raises."""
        try:
            if signature in traced:
                return False
            if len(traced) >= TRACED_CAUSES_MAX:
                traced.clear()
            traced.add(signature)
        except Exception:                   # noqa: BLE001 - never raise into the failure handler
            pass
        return True

    def _wake_callers(self) -> object | None:
        """C-15.9: startup and periodic scans share durable delivery state."""
        now = time.monotonic()
        if now < self.__dict__.get("_caller_wake_next", 0):
            return DEFERRED
        self._caller_wake_next = now + 1
        from .caller_wakes import CallerWakeEngine
        if "_caller_wakes" not in self.__dict__:
            self._caller_wakes = CallerWakeEngine(self)
        self._caller_wakes.pass_once()
        return None

    def _timer_notice(self, notice: dict) -> bool:
        """C-15.8, C-18.1: an alert is a notice for `alerts.operator_session` when
        one is set. With none it is delivered by being shown: `status` and
        `status.json` list every alert in force (C-18.4), and no inbox parks it."""
        session = operator_session(self.policy)
        if session is None:
            return True
        result = self.dispatch("ping", {"session_id": session,
                                       "text": notice["subject"] + "\n" + notice["body"]})
        return result.get("notice_id") is not None

    def _withdraw_notices(self, a: protocol.NoticeWithdrawArgs) -> dict:
        """C-15.8, C-23.26: an operator withdraws a session's undelivered service notices.

        Only the rows named, only that session's, and only while still `pending`
        or `offered`: a notice a hook printed or a session acknowledged is not
        withdrawn, and a job's notice (a positive id) is its terminal record and
        is refused. The rows are deleted in one transaction with one
        `notice.withdrawn` event naming each id, the session, the reason, the
        creation span and how many of each subject went, so the withdrawal
        claims no delivery and loses no record of what was withdrawn."""
        jobs = sorted(notice_id for notice_id in a.notice_ids if notice_id >= 0)
        if jobs:
            raise protocol.ProtocolError(
                f"notice.withdraw: {len(jobs)} job notice(s) named (ids {jobs[:5]}); a job's notice is its "
                "terminal record and is acknowledged, never withdrawn (C-15.8)",
                fix=f"subfleet notices --session {a.session_id} --ack", reason="notice-withdraw-job")
        if a.fingerprints and len(a.fingerprints) != len(a.notice_ids):
            raise protocol.ProtocolError(
                f"notice.withdraw: {len(a.fingerprints)} fingerprints for {len(a.notice_ids)} ids; "
                "give one per id, or none", reason="notice-withdraw-fingerprints")
        if any(not isinstance(fingerprint, str) for fingerprint in a.fingerprints):
            raise protocol.ProtocolError("notice.withdraw: every fingerprint is a string, as the listing gives it", reason="notice-withdraw-fingerprint-type")
        listed: dict = {}
        for index, notice_id in enumerate(a.notice_ids):          # a repeated id: its first fingerprint
            if a.fingerprints:
                listed.setdefault(-notice_id, a.fingerprints[index])
        wanted = sorted({-notice_id for notice_id in a.notice_ids})
        record: dict = {"session_id": a.session_id,
                        "reason": a.reason if a.reason is not None else "withdrawn by the operator",
                        "service_notice_ids": [], "count": 0, "first_created_at": None,
                        "last_created_at": None, "subjects": {}}
        with self.store.transaction("notice.withdrawn", data=record) as tx:
            for start in range(0, len(wanted), 500):
                chunk = wanted[start:start + 500]
                marks = ",".join("?" * len(chunk))
                where = (f"session_id=? AND state IN ('pending','offered') AND notice_id IN ({marks})")
                rows = [row for row in tx.execute(
                            f"SELECT notice_id, text, created_at FROM service_notices WHERE {where} "
                            "ORDER BY notice_id", (a.session_id, *chunk)).fetchall()
                        if not listed or listed.get(row[0]) == notice_fingerprint(
                            {"text": row[1], "created_at": row[2]})]
                if rows:                            # at most one chunk's worth
                    tx.execute(f"DELETE FROM service_notices WHERE notice_id IN ({','.join('?' * len(rows))})",
                               [row[0] for row in rows])
                for notice_id, text, created_at in rows:
                    record["service_notice_ids"].append(notice_id)
                    subject = str(text).split("\n", 1)[0]
                    record["subjects"][subject] = record["subjects"].get(subject, 0) + 1
                    record["first_created_at"] = min(filter(None, (record["first_created_at"], created_at)))
                    record["last_created_at"] = max(filter(None, (record["last_created_at"], created_at)))
            record["count"] = len(record["service_notice_ids"])
        withdrawn = set(record["service_notice_ids"])
        return {"session_id": a.session_id, "withdrawn": [-notice_id for notice_id in sorted(withdrawn)],
                "kept": [-notice_id for notice_id in wanted if notice_id not in withdrawn]}

    def _retention_pins(self):
        """Keep the ledger until its starts leave C-6.18's restart window.

        Retention asks this again inside its deleting transaction, so neither
        a new start nor enabling the policy during an archive can erase it.
        """
        pins = self.conversations.retention_pins()
        cfg = ramp_settings(self.policy)
        if not cfg["enabled"]:
            return pins
        now = utcnow()
        try:
            since = _later(now, -cfg["window_s"])
        except OverflowError:
            since = ""
        return set(pins) | {row["job_id"] for row in self._ramp_rows(since)
                            if _seconds_between(row["reserved_at"], now) < cfg["window_s"]}

    def _retention_due(self) -> bool:
        """The retention worker has a turn: the hourly pass is due, or the
        operator's delete path has a step due (C-8.7)."""
        return time.monotonic() - self._last_maintenance >= RETENTION_INTERVAL_S or self._retention_delete_ready()

    def _retention_delete_ready(self) -> bool:
        """C-8.7: the delete path has a job or a journal due, and retention is not dormant."""
        return os.environ.get(RETENTION_DORMANT_ENV) != "1" and self._retention_delete.pending()

    def _retention_delete_turn(self) -> bool:
        """C-8.7 (d2660): one step of the operator's delete path (one job, after
        any journal a restart left), when one is due and the hourly pass is not.
        It runs on the retention key under `_unrun_lock`, so it never overlaps a
        pass, and a due pass goes first; it leaves the pass's clock alone. A
        step that raises what the path did not expect ends the request.

        d3085: a pass that left retention due (a catch-up, a holder-scan failure
        with a job waiting for its check 2, a pass that reached its deadline
        after progress, or one that raised) owes the path one step, which runs
        before the next pass even though that pass is due. A pass that raises
        leaves the hourly clock untouched, so through a run of them the pass
        was due at every turn and the path never took a step; a catch-up leaves
        a 5 s window, which a busy worker pool can miss."""
        if not self._retention_delete_ready():
            return False
        if time.monotonic() - self._last_maintenance >= RETENTION_INTERVAL_S and not self._retention_delete_owed:
            return False
        self._retention_delete_owed = False
        budget = {**RETENTION_DEFAULTS, **(self.policy.get("retention") or {})}
        try:
            with self._unrun_lock:
                self._retention_delete.step(pins=self._retention_pins,
                                            turn_keep_s=float(budget["turn_keep_days"]) * 86400,
                                            remote_less_history_bytes=int(budget["remote_less_history_bytes"]),
                                            cancel=self.timers.cancel)
        except Exception as exc:
            self.log.error("retention delete: a step failed: %s", type(exc).__name__)
            self._retention_delete.fail(f"step: {type(exc).__name__}")
        if self._unrun_dirty:
            self._sweep_unrun_worktrees()
        return True

    def _retention(self):
        due = time.monotonic() - self._last_maintenance >= RETENTION_INTERVAL_S
        if self._retention_delete_turn():
            # d3085: a step taken while the pass is due is the step a pass that
            # left retention due owed. It is neither that pass's success nor its
            # failure (C-5.10), so the key keeps its failure count: consecutive
            # failing passes still back off, with one step in each wait.
            return DEFERRED if due else None
        # d3085: until this pass sets the hourly clock, it leaves retention due and
        # owes the delete path its next step (C-8.7). Each branch below that rearms
        # the hour settles the debt; a catch-up, a scan failure with a job waiting
        # for its check 2, a deadline after progress and a raise leave it owed.
        self._retention_delete_owed = True
        # C-8.4, C-26.12: detached and turn jobs each have their own budget; the
        # conversation service pins the turn jobs it still needs (IR-17). d635:
        # retirement archives before it deletes; a pass retires a bounded batch,
        # oldest first, and says when more is waiting, so a backlog is worked
        # off in catch-up passes seconds apart instead of timing out hourly.
        # Once per retention call (one bounded batch), including interruptions.
        self._sweep_attempt_tmpdirs()
        # C-6.20: trees no attempt used go before retention looks, and never beside it.
        self._sweep_unrun_worktrees()
        try:
            self._prune_service_notices()
        except Exception as exc:
            self.log.warning("retention: service notices were not pruned: %s", type(exc).__name__)
        if os.environ.get(RETENTION_DORMANT_ENV) == "1":
            # 2.1.11 ships retention by archive dormant (hub, 2026-10-06): its
            # fences match a job's own tree exactly, so a turn or a lease on a
            # folder inside a finished job's tree is not seen (retention-archive.md
            # §15, fixed by the stack on #134). The installer sets this in the
            # launchd plist, never in policy.json (d574); unset, nothing changes.
            if not self._retention_dormant_logged:
                self.log.warning("retention: dormant (%s=1): no job is selected, archived or deleted",
                                 RETENTION_DORMANT_ENV)
                self._retention_dormant_logged = True
            self.timers.mark("retention", next_due=after(RETENTION_INTERVAL_S))
            self._last_maintenance = time.monotonic()
            self._retention_delete_owed = False
            return
        budget = {**RETENTION_DEFAULTS, **(self.policy.get("retention") or {})}
        with self._unrun_lock:
            started = time.monotonic()
            state = self._retention_state
            # A scan can outlast an entire window. After an hour without a
            # scan the estimate is stale, and its start-time floor has passed.
            if started - (state.listing_started + state.listing_s) >= RETENTION_INTERVAL_S:
                state.listing_s = 0.0
            result = maintenance(self.store, self.root, max_jobs=int(budget["jobs"]), max_bytes=int(budget["bytes"]),
                                 turn_max_jobs=int(budget["turn_jobs"]), turn_max_bytes=int(budget["turn_bytes"]),
                                 turn_keep_s=float(budget["turn_keep_days"]) * 86400,
                                 job_keep_s=float(budget["job_keep_hours"]) * 3600,
                                 notice_keep_s=float(budget["notice_keep_days"]) * 86400,
                                 pins=self._retention_pins,
                                 cancel=self.timers.cancel, deadline=started + RETENTION_PASS_S,
                                 state=state,
                                 remote_less_history_bytes=int(budget["remote_less_history_bytes"]),
                                 log=self.log)
            window_s = time.monotonic() - started
        if self._unrun_dirty:
            # C-6.20: a sweep offered while this pass ran found the lock taken.
            self._sweep_unrun_worktrees()
        for left in result.get("tmpdir_left") or ():
            # C-12.10 (P3-2): the folder is no longer any record's; only the log names it.
            self.log.warning("retention: retired %s with its TMPDIR cleared but not removed: %s",
                             left["job_id"], ", ".join(left["paths"]))
        pruned = len(result.get("pruned") or ())
        progressed = bool(pruned or result.get("progressed"))
        interrupted = result.get("interrupted")
        if interrupted == "cancelled":
            self.timers.mark("retention", error="CancelledError", next_due=after(RETENTION_INTERVAL_S))
            self._last_maintenance = time.monotonic()
            self._retention_delete_owed = False
            return
        delay = max(RETENTION_CATCH_UP_S, state.listing_due - time.monotonic())
        listing_s = result.get("listing_s", 0.0)
        share = listing_s / window_s if window_s > 0 else 0.0
        if result.get("holder_scan_failed"):
            if result.get("awaiting_check2"):
                # A job archived in this pass waits for its check 2 from the next
                # pass's listing (D-HOLDERS-LSOF1). The failed scan put back only
                # the jobs it was for, so the waiting job keeps catch-up pacing;
                # if the next listing fails too, it puts that job back, and then
                # the hour applies (review r1, finding 1).
                self.timers.mark("retention", error="ScanFailed", next_due=after(delay))
                self.log.warning("retention: holder scan failed; %d jobs wait for their holder check 2; "
                                 "listing_share=%.3f (%.3fs/%.3fs); next pass in %g seconds",
                                 len(result["awaiting_check2"]), share, listing_s, window_s, delay)
                self._last_maintenance = time.monotonic() - RETENTION_INTERVAL_S + delay
                return
            # Quarantining and rolling back is action, but another batch cannot
            # retire jobs while the shared process listing is unavailable.
            self.timers.mark("retention", error="ScanFailed", next_due=after(RETENTION_INTERVAL_S))
            self.log.warning("retention: holder scan failed; %d jobs in the store; next pass in an hour",
                             result.get("jobs_after", 0))
            self._last_maintenance = time.monotonic()
            self._retention_delete_owed = False
            return
        if interrupted and not progressed:
            self.timers.mark("retention", error="TimeoutError", next_due=after(RETENTION_INTERVAL_S))
            self.log.warning("retention: deadline reached before it pruned a job or advanced; "
                             "%d jobs in the store; next pass in an hour", result.get("jobs_after", 0))
            self._last_maintenance = time.monotonic()
            self._retention_delete_owed = False
            return
        for error in (result.get("errors") or [])[:5]:
            self.log.warning("retention: %s: %s", error.get("job_id"), refusals.scrubbed_line(str(error.get("error")), 300))
        if interrupted or (result.get("more") and progressed) or result.get("listing_wait"):
            if not interrupted and result.get("listing_wait") and state.listing_s >= RETENTION_PASS_S:
                # Even a fresh window cannot fit this estimate. Avoid polling
                # every five seconds until it expires.
                delay = RETENTION_INTERVAL_S
            self.log.info("retention catch-up: retired %d jobs (freed %d bytes, %d on disk; moved %d bytes into the "
                          "archive, which added %d bytes; net %d on disk), %d in flight, %d deferred; "
                          "%slisting_share=%.3f (%.3fs/%.3fs); continuing in %g seconds",
                          len(result.get("pruned") or ()), result.get("freed_bytes") or 0,
                          result.get("freed_disk_bytes") or 0, result.get("archived_bytes") or 0,
                          result.get("added_bytes") or 0,
                          (result.get("freed_disk_bytes") or 0) - (result.get("added_bytes") or 0),
                          len(result.get("in_flight") or ()), len(result.get("deferred") or {}),
                          "deadline reached after progress; " if interrupted else "",
                          share, listing_s, window_s, delay)
            self.timers.mark("retention", next_due=after(delay))
            self._last_maintenance = time.monotonic() - RETENTION_INTERVAL_S + delay
            return
        if result.get("pruned"):
            self.log.info("retention: retired %d jobs; freed %d bytes (%d on disk), moved %d bytes into the archive, "
                          "which added %d bytes (bundles, manifests, rows); net %d on disk",
                          len(result["pruned"]), result.get("freed_bytes") or 0, result.get("freed_disk_bytes") or 0,
                          result.get("archived_bytes") or 0, result.get("added_bytes") or 0,
                          (result.get("freed_disk_bytes") or 0) - (result.get("added_bytes") or 0))
        self.timers.mark("retention", next_due=after(RETENTION_INTERVAL_S))
        # A raising pass remains due so the worker retry clock can re-offer it.
        # Completed and non-advancing passes rearm the hourly interval last.
        self._last_maintenance = time.monotonic()
        self._retention_delete_owed = False

    def _prune_service_notices(self) -> int:
        """C-23.26: a service notice is pruned 14 days after it was written, once delivered.

        Only `surfaced` and `acknowledged` rows go; a `pending` or `offered` one
        is never pruned by age, except the outcome of a job retention retired
        with its notice unread (C-8.4, `retention_notices`): that is withdrawn
        once it has waited `retention.notice_keep_days` unread too, so a session
        that never runs again does not keep one for ever. A job notice is pruned
        with its job (C-8.4). Returns how many rows went.
        """
        with self.store.transaction("service-notice.retention") as tx:
            pruned = tx.execute("DELETE FROM service_notices WHERE state IN ('acknowledged','surfaced') AND created_at<?",
                                (after(-SERVICE_NOTICE_RETENTION_S),)).rowcount
        budget = {**RETENTION_DEFAULTS, **(self.policy.get("retention") or {})}
        return pruned + len(expire_outcomes(self.store, float(budget["notice_keep_days"]) * 86400))

    def _recover_then_start_timers(self):
        # d635: a resume's fence on its source lives only while its submit runs.
        with self.store.transaction("retention.fence_released", data={"reason": "restart"}) as tx:
            tx.execute("DELETE FROM leases WHERE lease_key LIKE 'retire:%' AND holder LIKE 'resume:%'")
        # HTTP reservations have no provider process and can be released on restart.
        for lease in self.store.query("SELECT * FROM leases WHERE holder LIKE 'probe:timer:%'"):
            if lease["holder"] not in self.timers.active_holders and not self._probe_record(lease["holder"]):
                self.store.release_leases(lease["holder"])
        self._recover_probes()
        self.timers.actions.recover()
        from .gate.merge import MergeActions
        MergeActions(self.store).recover()
        self._canonicalize_pins()
        self._recover_capacity_waits()
        self.timers.start()
        self._recovery_complete.set()
        # C-12.10: the startup sweep runs once the daemon is serving, on its own
        # worker, never in the constructor or ahead of admission.
        self._schedule("tmpdir-sweep", self._sweep_attempt_tmpdirs)
        # C-6.20: trees cut for jobs that ended unrun before this start.
        self._offer_unrun_sweep()

    def _canonicalize_pins(self) -> None:
        """C-11.2: an unfinished job's pin is the lane id its name resolved to.

        Submit has stored the lane id since 2026-09-22; a job accepted before
        kept the name its caller typed, resolved against the store's lane rows,
        where a Codex lane has no email, while admission resolved it against the
        view, where five such names matched a Claude lane and a Codex lane at
        once. Each start resolves those against the roster submit uses, narrowed
        by the job's provider (its model's, else its task's). The flag that
        pinned it (`-a`, `-H`) was never stored, so a name with neither model
        nor task that both providers answer to still names several lanes here,
        though today's submit would take the flag's lane. A name that resolves to one lane becomes its id (event
        `job.pin_canonicalized`); one that names several lanes or none is left
        for admission to refuse or report (C-6.12), and `daemon.log` says so. A
        job carrying an unmeasured-reserve authorization is never rewritten:
        that authorization names the lane id it was granted for (C-11.7).
        """
        try:
            self._canonicalize_pins_once()
        except Exception as exc:
            # Advisory: admission settles whatever this leaves (C-6.12), and a
            # recovery that raised would keep timers and admission from starting.
            self.log.warning("pin repair skipped: %s", type(exc).__name__)

    def _canonicalize_pins_once(self) -> None:
        lanes = self._pin_roster()
        known = {lane["lane_id"] for lane in lanes}
        for job in self.store.query("SELECT * FROM jobs WHERE state IN ('queued','waiting','running') "
                                    "AND pinned_lane IS NOT NULL AND unmeasured_reserve_reason IS NULL "
                                    "ORDER BY created_at,rowid"):
            pin = job["pinned_lane"]
            if pin in known:
                continue
            try:
                lane = scheduler.resolve_lane(lanes, pin, scheduler.pin_provider(self.policy, job))
            except scheduler.RouteError as exc:
                self.log.warning("job %s pin %r was left as it is: %s", job["job_id"], pin, refusals.scrubbed_words(exc))
                continue
            if lane is None:
                self.log.warning("job %s pin %r was left as it is: it names no lane", job["job_id"], pin)
                continue
            with self.store.transaction("job.pin_canonicalized", job_id=job["job_id"],
                                        data={"from": pin, "to": lane["lane_id"]}) as tx:
                tx.execute("UPDATE jobs SET pinned_lane=? WHERE job_id=? AND pinned_lane=? "
                           "AND state IN ('queued','waiting','running')", (lane["lane_id"], job["job_id"], pin))
            self.log.info("job %s pin %r is now %s (C-11.2)", job["job_id"], pin, lane["lane_id"])

    def _recover_capacity_waits(self) -> None:
        """C-6.10: after a restart every capacity wait is looked at once, on the first pass.

        The wait records are in memory, so nothing could bring a persisted wait
        forward when capacity came free, and what each job was waiting for may
        have changed while no daemon ran. A route wait (C-6.12) is looked at too:
        a restart is how the fix for what it met arrives. A latest transient
        attempt instead has C-4.5's durable retry deadline; restarting must not
        bring that wait forward, including legacy rows.
        """
        now = utcnow()
        with self.store.transaction("admission.recovered") as tx:
            tx.execute("UPDATE jobs SET next_check_at=? WHERE state='waiting' AND wait_reason IN ('capacity','route') "
                       "AND next_check_at>? AND (wait_reason='route' OR NOT EXISTS ("
                       "SELECT 1 FROM attempts a WHERE a.job_id=jobs.job_id AND a.outcome_class='transient' "
                       "AND a.seq=(SELECT MAX(seq) FROM attempts WHERE job_id=jobs.job_id)))", (now, now))

    def _timer_turn(self, lane: Lane, purpose: str, holder: str, *, cancel, deadline) -> Outcome:
        if cancel.is_set() or time.monotonic() >= deadline:
            return Outcome(OutcomeClass.UNKNOWN, "timer cancelled", evidence={"timed_out": True})
        token = holder.rsplit(":", 1)[-1]
        directory = self.root / "lanes" / lane.lane_id / "probes" / token
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        model = self.policy["models"]["haiku" if lane.provider == "claude" else "terra"]
        record = {"holder": holder, "job_id": None, "lane_id": lane.lane_id,
                  "timer_kind": purpose, "model_id": model["id"], "directory": str(directory),
                  "state": "reserved", "created_at": utcnow(), "owned_identities": {},
                  "deadline_at": after(max(0, deadline - time.monotonic()))}
        self._save_probe(record)
        job = {"job_id": "timer-" + token, "request_id": token, "kind": "probe",
               "workdir": str(directory), "prompt_path": str(directory / "prompt.md"),
               "sandbox": "read-only", "exclusions": "[]",
               # _spec builds a JobSpec from a job row; a timer turn has no routing fields.
               "task": None, "tier": None, "pinned_model": None, "pinned_lane": None,
               "name": None, "out_path": None}
        try:
            outcome = self._execute_probe(job, lane, model, holder)
        except Exception:
            current = self._probe_record(holder)
            safe = self._contain_probe(current)
            if not safe:
                return Outcome(OutcomeClass.UNKNOWN, "timer quarantined", evidence={"probe_quarantined": True})
            raise
        requested = self._read_probe_request(record).get("requested_at")
        if requested:
            self.store.add_event("timer.request", lane_id=lane.lane_id,
                                 data={"requested_at": requested, "purpose": purpose,
                                       "rc": outcome.evidence.get("rc"), "native_session_id": outcome.native_session_id})
        evidence = {**outcome.evidence, "requested_at": requested,
                    "timed_out": time.monotonic() >= deadline}
        if not evidence.get("probe_quarantined"):
            record = self._probe_record(holder)
            record.update(state="completed")
            self._save_probe(record)
            shutil.rmtree(directory, ignore_errors=True)
        if outcome.cls == OutcomeClass.OK:
            self._record_answer(lane.lane_id, purpose)              # C-6.14: a keepalive or heal turn answered
        return dataclasses.replace(outcome, evidence=evidence)

    def _prepare_push_workspace(self, job: dict, destination: Path) -> bool:
        """Build off admission; leave ownership recording to completion processing."""
        try:
            try:
                current = self.store.one("SELECT state,cancel_requested_at FROM jobs WHERE job_id=?", (job["job_id"],))
            except sqlite3.Error:
                # The admission snapshot is enough to build. A store fault
                # must not become the checkout's permanent Future result.
                current = job
            if not current or current["state"] in TERMINAL or current["cancel_requested_at"]:
                return False
            host_push.prepare_workspace(self.root, Path(job["workdir"]), job["workdir_head"], destination)
            try:
                current = self.store.one("SELECT state,cancel_requested_at FROM jobs WHERE job_id=?", (job["job_id"],))
            except sqlite3.Error:
                return True  # Completion will recheck cancellation atomically.
            if not current or current["state"] in TERMINAL or current["cancel_requested_at"]:
                # Nothing was launched from this new checkout. A cancellation
                # during the build must not leave an unrecorded worktree behind.
                shutil.rmtree(destination)
                return False
            return True
        finally:
            self._notify()

    def _discard_cancelled_push_workspace(self, job_id: str) -> None:
        """Catch cancellation after the worker's last check, off admission."""
        current = self.store.one("SELECT state,cancel_requested_at FROM jobs WHERE job_id=?", (job_id,))
        if ((not current or current["state"] in TERMINAL or current["cancel_requested_at"])
                and not self.store.list_attempts(job_id)):
            shutil.rmtree(self.root / "worktrees" / job_id, ignore_errors=True)

    @staticmethod
    def _push_workspace_store_busy(exc: sqlite3.Error) -> bool:
        code = getattr(exc, "sqlite_errorcode", None)
        if code is not None:
            return (code & 0xff) in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)
        # Synthetic errors and older wrappers may omit SQLite's result code.
        return isinstance(exc, sqlite3.OperationalError) and str(exc) in (
            "database is locked", "database table is locked", "database schema is locked")

    @classmethod
    def _push_workspace_store_transient(cls, exc: sqlite3.Error) -> bool:
        """Retry resource/locking faults and explicit write-side I/O failures.

        Do not mask IOERR's extended code: checksum and filesystem corruption
        share its primary code, and unknown I/O faults are not known to recover.
        IOERR_READ is a failed read that SQLite does not diagnose as corruption, so it
        is retried like a failed write (review r3 of #183); a store that stays broken
        still fails the job once the retry window and count are both spent.
        PROTOCOL is WAL transaction-start contention; FULL can recover when
        space (or the database page quota) becomes available after rollback.
        """
        if cls._push_workspace_store_busy(exc):
            return True
        code = getattr(exc, "sqlite_errorcode", None)
        if code is not None:
            return (code & 0xff) in (sqlite3.SQLITE_FULL, sqlite3.SQLITE_PROTOCOL) or code in (
                sqlite3.SQLITE_IOERR_READ, sqlite3.SQLITE_IOERR_WRITE, sqlite3.SQLITE_IOERR_FSYNC,
                sqlite3.SQLITE_IOERR_DIR_FSYNC, sqlite3.SQLITE_IOERR_TRUNCATE)
        return isinstance(exc, sqlite3.OperationalError) and str(exc) == "database or disk is full"

    def _finish_push_workspace(self, job: dict, future: Future | None) -> bool | None:
        """Apply completion: True is owned, False settled, None needs a later pass.

        Transient writes retain the construction result for a bounded number
        of failures. Permanent or exhausted failures retain their cause until
        this job's failure and notice commit together.
        """
        job_id = job["job_id"]
        try:
            if exc := self._push_workspace_store_errors.get(job_id):
                raise exc
            assert future is not None
            try:
                ready = not future.cancelled() and future.result()
            except AdapterError as exc:
                self._fail_queued(job, self._refused_job(job["job_id"], exc), rc=exc.code)
                ready = False
            except (OSError, subprocess.SubprocessError, SalvageError) as exc:
                self._workspace_failed(job, exc)
                self._capacity_waits.pop(job_id, None)
                ready = False
            if ready:
                destination = str(self.root / "worktrees" / job_id)
                with self.store.transaction("job.workspace_built", job_id=job_id) as tx:
                    current = tx.execute("SELECT state,cancel_requested_at,worktree FROM jobs WHERE job_id=?",
                                         (job_id,)).fetchone()
                    ready = bool(current and current["state"] in ("queued", "waiting")
                                 and not current["cancel_requested_at"])
                    if ready and current["worktree"] != destination:
                        tx.execute("UPDATE jobs SET worktree=? WHERE job_id=?", (destination, job_id))
        except sqlite3.Error as exc:
            if job_id not in self._push_workspace_store_errors and self._push_workspace_store_transient(exc):
                count = self._push_workspace_store_failures.get(job_id, 0) + 1
                self._push_workspace_store_failures[job_id] = count
                first = self._push_workspace_store_first_failure.setdefault(job_id, time.monotonic())
                if (count < PUSH_WORKSPACE_STORE_MAX_FAILURES
                        or time.monotonic() - first < PUSH_WORKSPACE_STORE_RETRY_WINDOW_S):
                    return None
            self._push_workspace_store_errors[job_id] = exc
            try:
                count = self._push_workspace_store_failures.get(job_id, 0)
                tail = f" after {count} completion write failures" if count else ""
                # A job's notice and failure name sqlite's error by its class (C-25.7).
                self._fail_queued(job, f"workspace completion could not be recorded{tail}: {refusals.fixed_error(exc)}",
                                  kind="job.workspace_failed")
            except sqlite3.Error:
                return None
            ready = False
        self._push_workspace_store_errors.pop(job_id, None)
        self._push_workspace_store_failures.pop(job_id, None)
        self._push_workspace_store_first_failure.pop(job_id, None)
        if not ready:
            self.pushes.submit(self._run_worker, self._discard_cancelled_push_workspace, job_id)
        return ready

    def _reap_push_workspaces(self, holds: dict[str, dict]) -> set[str]:
        """Consume finished builds before a job's pin or other hold can hide them.

        Record ownership before readiness, retrying transient writes within
        their budget without stopping other placements. Then release the slot.
        """
        skipped: set[str] = set()
        for job_id in dict.fromkeys((*self._push_workspaces, *self._push_workspace_store_errors)):
            future = self._push_workspaces.get(job_id)
            if future is not None and not future.done() and job_id not in self._push_workspace_store_errors:
                continue
            job = self.store.one("SELECT * FROM jobs WHERE job_id=?", (job_id,))
            if not job or job["state"] in TERMINAL or job["cancel_requested_at"]:
                if future is not None and not future.done() and not future.cancel():
                    self._push_workspace_store_errors.pop(job_id, None)
                    self._push_workspace_store_failures.pop(job_id, None)
                    self._push_workspace_store_first_failure.pop(job_id, None)
                    continue  # The running worker still owns the build slot.
                self.pushes.submit(self._run_worker, self._discard_cancelled_push_workspace, job_id)
                self._push_unused_workspaces.discard(job_id)
                self._push_workspaces.pop(job_id, None)
                self._push_workspace_store_errors.pop(job_id, None)
                self._push_workspace_store_failures.pop(job_id, None)
                self._push_workspace_store_first_failure.pop(job_id, None)
                continue
            ready = self._finish_push_workspace(job, future)
            if ready is None:
                holds[job_id] = {"reason": "workspace", "preparing": True}
                skipped.add(job_id)
                continue
            if not ready:
                error = (future.exception() if future is not None and future.done()
                         and not future.cancelled() else None)
                holds[job_id] = ({"reason": "workspace", **self._hold_error(error)} if error
                                 else {"reason": "workspace", "preparing": True})
                skipped.add(job_id)
                if future is not None and not future.done():
                    # Failure recording can finish while construction is still
                    # running. Keep its slot until it stops; the pending-row
                    # sweep may cancel a build that has not started yet.
                    continue
            else:
                self._push_unused_workspaces.add(job_id)
            self._push_workspaces.pop(job_id, None)
        # A completed checkout can remain queued behind an unrelated hold.
        # Keep watching it after its future releases the preparation slot,
        # until an attempt makes retention responsible for its lifetime.
        for job_id in self._push_unused_workspaces.copy():
            current = self.store.one("SELECT state,cancel_requested_at FROM jobs WHERE job_id=?", (job_id,))
            if self.store.one("SELECT 1 FROM attempts WHERE job_id=? LIMIT 1", (job_id,)):
                self._push_unused_workspaces.discard(job_id)
            elif not current or current["state"] in TERMINAL or current["cancel_requested_at"]:
                self.pushes.submit(self._run_worker, self._discard_cancelled_push_workspace, job_id)
                self._push_unused_workspaces.discard(job_id)
        return skipped

    def _push_workspace_ready(self, job: dict) -> bool:
        """Queue a push checkout once; consume errors on a later admission look.

        Futures are owned by the serialized detached admission pass. A restart
        forgets incomplete builds after quarantine cleanup and reuses whole
        checkouts at their conventional path, recording any pending ownership.
        """
        if (job.get("push_branch") is None or job["sandbox"] != "workspace-write" or job["in_place"]):
            return True
        job_id = job["job_id"]
        destination = self.root / "worktrees" / job_id
        future = self._push_workspaces.get(job_id)
        if future is None and not job.get("worktree") and destination.exists():
            # A restart may lose a completed Future before ownership commits.
            # Retention also recognizes this conventional allocation path.
            future = Future()
            future.set_result(True)
            self._push_workspaces[job_id] = future
        if future is not None and future.done():
            try:
                ready = future.result()
            except (AdapterError, OSError, subprocess.SubprocessError, SalvageError):
                # Apply failures only at the startup reaper, which retains the
                # result if its store update fails. A mid-pass completion stays
                # queued until then, without another preparation offer.
                return False
            # This may be a previous pass's build that finished after this
            # pass sampled disk. Another build needs the next fresh reading.
            self._push_preparation_offered = True
            if ready:
                ready = self._finish_push_workspace(job, future)
                if ready is None:
                    return False
            self._push_workspaces.pop(job_id, None)
            if ready:
                self._push_unused_workspaces.add(job_id)
            return ready
        start = False
        if future is None:
            if job.get("worktree"):
                self._push_unused_workspaces.add(job_id)
                return True
            # Completed results count until consumed. Each new offer also
            # needs a fresh pass: a fast completion must not let another build
            # use the same disk reading before any reservation exists.
            if not self._push_workspaces and not self._push_preparation_offered:
                self._push_preparation_offered = True
                start = True
        if start or job["wait_reason"] != "workspace":
            try:
                with self.store.transaction("job.workspace_preparing", job_id=job_id) as tx:
                    # C-11.10 (R3-1; fix r1 of #309): the checkout starts only inside the
                    # transaction that reads the hold again, so a hold committed since the
                    # door's look takes the job and no worktree is built for it. A hold
                    # committing after this finds the build in flight and lets it run (C-4.1).
                    if self._task_held_at_write(tx, job, None) is None:
                        if start:
                            self._push_workspaces[job_id] = self.pushes.submit(
                                self._run_worker, self._prepare_push_workspace, dict(job), destination)
                        if job["wait_reason"] != "workspace":
                            tx.execute("UPDATE jobs SET state='waiting',wait_reason='workspace',next_check_at=NULL "
                                       "WHERE job_id=? AND state IN ('queued','waiting') "
                                       "AND cancel_requested_at IS NULL", (job_id,))
            except sqlite3.Error as exc:
                if not self._push_workspace_store_busy(exc):
                    self._push_workspace_store_errors[job_id] = exc
                    self._finish_push_workspace(job, None)
        return False

    def _workspace(self, job: dict) -> tuple[str, str | None, str | None, list[str]]:
        """C-6.8: every git call here is capped by policy, and a call that did
        not finish raises rather than answering "no HEAD" or "no branch"."""
        cap = self.policy["caps"]["workspace_git_timeout_s"]
        workdir = job.get("worktree") or job["workdir"]
        if job.get("push_branch") is not None:
            # No Git ever reads a config the lane can change. Baseline and
            # remote are the submit snapshot, even on a writable retry.
            if job["sandbox"] == "workspace-write" and not job["in_place"] and not job.get("worktree"):
                workdir = str(self.root / "worktrees" / job["job_id"])
                if not Path(workdir).exists():
                    host_push.prepare_workspace(self.root, Path(job["workdir"]), job["workdir_head"], Path(workdir))
            elif job["sandbox"] == "workspace-write" and job["in_place"]:
                host_push.validate_write_location(Path(workdir))
            return workdir, job["workdir_head"], None, []
        turn_allow_main = job.get("kind") == "turn" and bool(
            ((self._read_json(self.root / "jobs" / job["job_id"] / "manifest.json") or {}).get("turn") or {}).get("allow_main"))
        if job["sandbox"] == "workspace-write" and (job["in_place"] or job.get("worktree")) and not turn_allow_main:
            # Submission may have waited for capacity while the caller changed
            # branches. Refuse again at admission, including writable retries,
            # for the directory the job writes in (C-13.2): the caller's checkout
            # when in place, else the worktree an earlier attempt already has.
            validate_writable_workdir(workdir, timeout_s=cap)
        if job["sandbox"] == "workspace-write" and not job["in_place"] and not job.get("worktree"):
            workdir = str(self.root / "worktrees" / job["job_id"])
            jobdir = self.root / "jobs" / job["job_id"]
            try:
                copy = stat.S_ISDIR(os.stat(jobdir / uncommitted.DIRECTORY).st_mode)
            except FileNotFoundError:
                copy = False
            except OSError as exc:
                worktree_add.check_transient(exc, "the job's kept copy could not be read")
                raise
            self._require_add_empty(job)
            common, _ = self._tree_registration(job, workdir, cap)
            if not worktree_add.container_ok(self.root):
                self._unproven_worktree(job, "the worktrees folder resolves elsewhere")
            if os.path.lexists(workdir):
                _, unfinished = worktree_add.finished(workdir, common, job["workdir_head"], timeout_s=cap)
                try:
                    copied = not copy or uncommitted.applied(jobdir, workdir, strict=True)
                except OSError as exc:
                    worktree_add.check_transient(exc, "the job's applied-copy marker could not be read")
                    copied = False
                if unfinished is not None or not copied:
                    self._discard_worktree(job["workdir"], workdir, cap, common)
            if not os.path.lexists(workdir):
                # F1: a missing path can still have an index holding someone's work.
                self._discard_worktree(job["workdir"], workdir, cap, common)
                try:
                    result = self._add_worktree(job, workdir, common, cap)
                except (OSError, subprocess.SubprocessError, SalvageError):
                    # A holder or an uncertain census prevents even cleanup of the path.
                    self._require_add_empty(job)
                    self._discard_worktree(job["workdir"], workdir, cap, common)
                    raise
                if result.returncode:
                    self._discard_worktree(job["workdir"], workdir, cap, common)
                    killed = _failure("worktree", result) if result.returncode < 0 else None
                    if killed:
                        raise SalvageError(f"could not allocate worktree: {killed}", transient=True)
                    if _transient_git(result.stderr):
                        raise SalvageError(f"could not allocate worktree: git worktree add exited {result.returncode}; "
                                           "daemon.log has its output", transient=True)
                    raise AdapterError("could not allocate the worktree; daemon.log has git's output",
                                       fix="check repository and state-root permissions", reason="workspace-prepare")
                if copy:
                    # D-SH1 round 6: the copy submit kept, checked then to apply to this HEAD;
                    # marked applied once it is all in (round 7).
                    try:
                        uncommitted.apply(jobdir, workdir, timeout_s=cap)
                    except (uncommitted.CopyRefused, OSError) as exc:
                        self._discard_worktree(job["workdir"], workdir, cap, common)
                        raise AdapterError(f"the caller's uncommitted changes could not be copied into the worktree: {exc}",
                                           fix="submit again, or pass -s read-only to review the checkout in place",
                                           reason="uncommitted-apply") from None
                    except SalvageError:
                        self._discard_worktree(job["workdir"], workdir, cap, common)
                        raise
            os.chmod(workdir, 0o700)
        head = git_head(workdir, timeout_s=cap)
        baseline = None
        skipped: list[str] = []
        if head and job["sandbox"] == "workspace-write":
            baseline = working_tree(workdir, head, timeout_s=cap, left_out=skipped)
        elif head:
            baseline = git_tree(workdir, head, timeout_s=cap)
        return workdir, head, baseline, [path_text(path) for path in skipped]

    def _pin_baseline(self, job: dict, previous: list, workspace: str, head: str | None,
                      baseline: str | None, skipped: list[str] | tuple[str, ...] = ()) -> dict | None:
        """C-13.1: the salvage artifact holding the next attempt's start snapshot, when
        the job's last attempt's salvage failed; else None.

        That attempt's work is then only in this snapshot (`baseline`, from
        `_workspace`): a tree object no ref holds, which `gc` may prune and the
        next attempt goes on to edit, with nobody told (review of cda4c161, N2).
        So it is held under `refs/subfleet-salvage/<job id>-a<seq>-baseline`
        before the attempt is reserved, and recorded as that attempt's artifact
        (role `salvage`), which retention keeps like any salvage ref (C-13.4).
        What the snapshot left out (`skipped`, nested repositories with no
        commit, which no ref can hold) is named in the `salvage.baseline_held`
        event, as the attempt's evidence names it (`baseline_skipped`).
        A failure to hold it is C-6.8's, as the snapshot's own is: the job waits
        or fails, and nothing runs in the worktree meanwhile.

        A job that ends before its retry is reserved records the ref as its last
        attempt's artifact and names it in its notice (`_earlier_attempt`). One
        cancelled while this pass wrote the ref, before its event, had its notice
        written without it; so when the event is new and the job has ended, the
        ref is recorded here and told in one more notice (review of ceacf18b, P2).
        """
        if job["sandbox"] != "workspace-write" or job["kind"] == "turn" or job.get("push_branch") is not None or not previous:
            return None
        if not _evidence_key(previous[-1]["evidence_json"], "salvage_error"):
            return None
        if not head or not baseline:
            raise SalvageError(f"attempt a{previous[-1]['seq']}'s salvage failed and {workspace} "
                               "has no commit to hold its work on")
        seq = len(previous) + 1
        ref, commit = pin_baseline(workspace, job["job_id"], seq, baseline, head,
                                   timeout_s=self.policy["caps"]["workspace_git_timeout_s"])
        artifact = {"role": "salvage", "path": ref, "sha256": hashlib.sha256(commit.encode()).hexdigest(), "bytes": 0}
        # The ref may be written before capacity becomes available. Record it
        # then, once, so it remains discoverable even if no retry is reserved.
        with self.store.transaction("salvage.baseline_recorded", job_id=job["job_id"]) as tx:
            held = tx.execute("SELECT data_json FROM events WHERE job_id=? AND kind='salvage.baseline_held'",
                              (job["job_id"],)).fetchall()
            if not any(json.loads(row[0]).get("ref") == ref for row in held):
                data = {"ref": ref, "commit": commit, "seq": seq, "after": previous[-1]["attempt_id"],
                        **({"skipped": _skipped(skipped)} if skipped else {})}
                tx.execute("INSERT INTO events(ts,kind,job_id,attempt_id,data_json) VALUES (?,?,?,?,?)",
                           (utcnow(), "salvage.baseline_held", job["job_id"], previous[-1]["attempt_id"],
                            json.dumps(data)))
                current = dict(tx.execute("SELECT * FROM jobs WHERE job_id=?", (job["job_id"],)).fetchone())
                if current["state"] in TERMINAL:
                    self.store.add_artifact(previous[-1]["attempt_id"], **artifact)
                    self._notice(tx, current, "as the job ended, " + self._held_line(current, data), again=True)
        return artifact

    def _where_it_writes(self, job_id: str, sandbox: str, full_access: bool = False) -> dict:
        """For the caller (review of d261): the sandbox the job got, and for a
        writable job that is not in place, the worktree it will write in. A
        full-access job's is `danger-full-access` (C-12.12): it starts in that
        worktree and may write anywhere."""
        workspace = (self._read_json(self.root / "jobs" / job_id / "manifest.json") or {}).get("workspace") or {}
        return {"sandbox": FULL_ACCESS if full_access else sandbox, "worktree": workspace.get("worktree")}

    def _refuse_full_access(self, args: protocol.SubmitArgs) -> None:
        """C-12.12: an eligible explicit request must also support a writable launch."""
        unsupported = args.kind not in FULL_ACCESS_JOB_KINDS
        self._refuse_full_access_policy(args.task, resume=args.kind == "resume", unsupported=unsupported,
                                        isolated=args.isolated_review or args.kind == "gate-review")
        if unsupported:
            message, fix = refusals.HANDLER_MESSAGES["full-access-kind"]
            raise AdapterError(message, code=7, fix=fix, reason="full-access-kind")
        if args.isolated_review:
            message, fix = refusals.HANDLER_MESSAGES["full-access-isolated"]
            raise AdapterError(message, code=7, fix=fix, reason="full-access-isolated")

    def _refuse_full_access_policy(self, task: str | None, *, resume: bool, isolated: bool = False,
                                   unsupported: bool = False) -> None:
        """C-12.12: admission to full access also depends on the current policy
        at every attempt launch, not just the policy at submission."""
        if not full_access_permitted(self.policy, task):
            what = f"{task} jobs" if task else "a job with no task"
            details = {"task": task, refusals.FULL_ACCESS_RESUME: resume,
                       refusals.FULL_ACCESS_ISOLATED: isolated, refusals.FULL_ACCESS_UNSUPPORTED: unsupported}
            raise AdapterError(f"the policy does not allow full access for {what}", code=7,
                               fix=refusals.full_access_policy_fix(details), reason="full-access-policy",
                               details=details)

    def _launch_dir(self, job: dict, provider: str | None = None) -> str:
        """Where the provider starts: the caller's directory, or in a worktree the
        same place relative to the repository, recorded at submit (a Claude job run
        from `repo/pkg` starts in `<worktree>/pkg`, and so does a resume of it).

        A Codex job starts at the worktree's top: Codex's workspace-write sandbox
        lets it write only under its working directory, so started in `pkg/` it
        could not touch the rest of its worktree (review B-1; `codex sandbox -P
        :workspace` from a subdirectory refused a write to its parent, 2026-09-25).
        Its note names the caller's place instead."""
        root = job.get("worktree") or job["workdir"]
        workspace = (self._read_json(self.root / "jobs" / job["job_id"] / "manifest.json") or {}).get("workspace") or {}
        prefix = workspace.get("prefix")
        if provider == "codex" or not prefix or prefix == "." or _outside(prefix):
            return root
        # The source's worktree is recorded as the state root was given; the resume's own
        # workdir as submit spells it (`folders.canonical`). `realpath` keeps case, Unicode
        # form and firmlinks, so compare the one spellings: under a state root typed in
        # another case a resume lost its source's place (review of c7595627, P3).
        if workspace.get("worktree") and folders.canonical(workspace["worktree"]) != folders.canonical(root):
            return root
        target = Path(root) / prefix
        return str(target) if target.is_dir() else root

    def _recorded_common(self, job: dict) -> str | None:
        """C-6.20: the common directory of the repository submit read, while it exists. Submit
        records it (`manifest.json`); for a job older than that record, its last give-back does."""
        common = ((self._read_json(self.root / "jobs" / job["job_id"] / "manifest.json") or {}).get("workspace")
                  or {}).get("common_dir")
        if common is None:
            given = self.store.one("SELECT data_json FROM events WHERE job_id=? AND +kind='job.worktree_given_back' "
                                   "ORDER BY event_id DESC LIMIT 1", (job["job_id"],))
            common = json.loads(given["data_json"]).get("common_dir") if given else None
        if common is not None:
            try:
                return common if stat.S_ISDIR(os.stat(common).st_mode) else None
            except FileNotFoundError:
                return None
            except OSError as exc:
                worktree_add.check_transient(exc, "the recorded repository could not be read")
                raise
        return None

    def _tree_git(self, job: dict, common: str | None, cap: float) -> list[str]:
        """C-6.20: the git that cuts a job's tree: in the caller's checkout while it belongs to
        the repository submit read, since `worktree add` passes that checkout's per-worktree
        settings (sparse patterns) on; else in that repository's common directory, `common`.

        A job can wait for hours with no tree, and a session's isolated checkout can go
        meanwhile. A job with no record still needs its checkout. A transient failure
        reading the checkout's repository waits under C-6.8; it cannot establish which
        repository owns the checkout. A permanent lookup failure takes the checkout as
        it stands, so `worktree add` reports what is wrong.

        The common directory is named, never discovered. Git discovers no bare repository under
        `safe.bareRepository=explicit`, and `--git-dir` alone still enters a submodule's
        `core.worktree`, which went with its checkout; `--work-tree` stops that. The linked tree
        this cuts reads neither setting."""
        checkout = ["git", "-C", job["workdir"]]
        if common is None:
            return checkout
        try:
            source_exists = stat.S_ISDIR(os.stat(job["workdir"]).st_mode)
        except (FileNotFoundError, NotADirectoryError):
            source_exists = False
        except OSError as exc:
            worktree_add.check_transient(exc, "the caller's checkout could not be read")
            source_exists = False
        try:
            if source_exists and git_common_dir(job["workdir"], timeout_s=cap) == common:
                return checkout
        except SalvageError as exc:
            if exc.transient:
                raise
            return checkout
        return ["git", "-C", common, f"--git-dir={common}", f"--work-tree={common}"]

    def _tree_registration(self, job: dict, tree: str, cap: float) -> tuple[str | None, Path | None]:
        """C-6.20: the common directory of the repository that holds a job's tree, and the tree's
        registration there. (None, None) when nothing can say which repository; (common, None)
        when that repository registers no such tree. A `worktrees` folder that cannot be read
        raises OSError.

        The record comes first, because what the tree holds can be missing or name somewhere
        else. For a job older than the record: the tree's gitfile, believed only if the
        repository it names registers this tree; then the caller's checkout."""
        try:
            common = self._recorded_common(job)
            if common is None:
                admin = gitfile_admin(Path(tree), strict=True)[0]
                if admin is not None:
                    found = registration_of(admin.parent.parent, tree, strict=True)
                    if found is not None:
                        return str(admin.parent.parent), found
                try:
                    try:
                        source_exists = stat.S_ISDIR(os.stat(job["workdir"]).st_mode)
                    except (FileNotFoundError, NotADirectoryError):
                        source_exists = False
                    common = git_common_dir(job["workdir"], timeout_s=cap) if source_exists else None
                except SalvageError as exc:
                    if exc.transient:
                        raise
                    return None, None
            return (common, registration_of(common, tree, strict=True)) if common else (None, None)

        except OSError as exc:
            worktree_add.check_transient(exc, "the repository's worktrees could not be read")
            raise

    def _tree_locked(self, job: dict, tree: str, cap: float) -> bool:
        """C-6.20: whether a lock stands on the tree's registration, as far as can be read. A lock
        is someone's claim, as git, retention and `discard_registration` read it."""
        try:
            admin = self._tree_registration(job, tree, cap)[1]
        except OSError:
            return False
        return admin is not None and os.path.lexists(admin / "locked")

    def _add_census(self, job: dict) -> procs.Containment:
        """A fresh census on every pass and add generation; never cache by directory identity.

        C-5.4, C-6.8: while the cap's stop has left an add's leader the daemon's unreaped child,
        each census KILLs its group again before the poll that may reap it (review r1 of #329: a
        failed first `killpg` was never sent again). The signal releases nothing: the live leader
        and every member the census reads still hold the job."""
        tracked = self.__dict__.setdefault("_worktree_adds", {})
        group, known = tracked.get(job["job_id"], (None, None))
        children = self.__dict__.setdefault("_worktree_add_children", {})
        stopped = self.__dict__.setdefault("_worktree_add_stopped", {})
        child = children.get(job["job_id"])
        live_child = False
        if child is not None:
            if stopped.get(job["job_id"]) is child and child.returncode is None:
                # Not yet reaped, so its pid, and the group it leads, cannot have been reused.
                try:
                    os.killpg(child.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                except OSError as exc:
                    self.log.warning("job %s: worktree add group could not be signalled again: %s",
                                     job["job_id"], refusals.scrubbed_line(str(exc)))
            try:
                if child.poll() is None:
                    live_child = True
                else:
                    children.pop(job["job_id"], None)
                    stopped.pop(job["job_id"], None)
            except OSError as exc:
                raise SalvageError("worktree add leader could not be reaped", transient=True) from exc
        try:
            census = procs.containment(group, None, None, worktree_add.marker(job["job_id"]),
                                       root=str(self.root),
                                       recorded_identities={group: known} if known is not None else {})
        except (procs.InspectionError, OSError) as exc:
            raise SalvageError("worktree add census unavailable", transient=True) from exc
        if live_child:
            census = dataclasses.replace(census, group_pids=census.group_pids | {child.pid})
        # Containment's ordinary empty predicate assumes errors imply unverifiable.
        # Treat errors explicitly as well, including synthetic/incomplete censuses.
        if census.verified_empty and not census.errors:
            tracked.pop(job["job_id"], None)
        return census

    def _require_add_empty(self, job: dict) -> None:
        census = self._add_census(job)
        # The error reaches both the workspace event and daemon.log. A process
        # may match both sources, and inspection errors may contain private text.
        live = census.live_pids | census.held_pids | census.cwd_pids
        problems = []
        if live:
            problems.append(f"worktree add still has processes: {len(live)} live "
                            f"(group {len(census.group_pids)}, marked {len(census.marker_pids)})")
        if census.unverifiable or census.errors or census.markers_unread:
            detail = []
            if count := len(census.markers_unread):
                detail.append(f"{count} {'process' if count == 1 else 'processes'} unreadable")
            if census.errors and not census.only_markers_unread:
                count = len(census.errors)
                detail.append(f"{count} {'error' if count == 1 else 'errors'}")
            problems.append("worktree add census unverifiable" + (": " + ", ".join(detail) if detail else ""))
        if problems:
            raise SalvageError(". ".join(problems), transient=True)

    def _settle_worktree_add(self, job: dict) -> None:
        deadline = time.monotonic() + self.kill_settle_s
        while True:
            try:
                self._require_add_empty(job)
                return
            except SalvageError:
                if time.monotonic() >= deadline:
                    raise
            time.sleep(min(0.05, max(0, deadline - time.monotonic())))

    def _add_worktree(self, job: dict, workdir: str, common: str | None, cap: float):
        """C-6.8: the checkout has its own group, marked environment, and file-backed stderr."""
        # C-6.8: `core.fsmonitor=false` pinned, so git starts no detached helper with the marker.
        # Entries git would refuse refuse the job before any add starts (review r2 of #329, P2).
        try:
            env = worktree_add.pinned({**_git_env(None), "SUBFLEET_ATTEMPT": worktree_add.marker(job["job_id"]),
                                       "SUBFLEET_ROOT": str(self.root)})
        except worktree_add.ConfigRefused as exc:
            self.log.warning("job %s: worktree add refused: git would refuse its config entries: %s",
                             job["job_id"], refusals.scrubbed_line(str(exc)))
            raise AdapterError("git would refuse the daemon's GIT_CONFIG_COUNT entries, so no worktree can be "
                               "added; daemon.log has git's reason",
                               fix="correct or remove GIT_CONFIG_COUNT and its GIT_CONFIG_KEY_<n> and "
                                   "GIT_CONFIG_VALUE_<n> entries where the daemon is started, then restart it",
                               reason="worktree-git-config") from None
        self._require_add_empty(job)
        command = [*self._tree_git(job, common, cap), "worktree", "add", "--detach", workdir, job["workdir_head"]]
        timeout = self.policy["caps"]["worktree_add_timeout_s"]
        failure = None
        with tempfile.TemporaryFile(dir=self.root / "jobs" / job["job_id"]) as stderr:
            child = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                     stderr=stderr, env=env, start_new_session=True)
            children = self.__dict__.setdefault("_worktree_add_children", {})
            children[job["job_id"]] = child
            stopped = self.__dict__.setdefault("_worktree_add_stopped", {})
            stop_attempted = False

            def stop_and_reap():
                nonlocal stop_attempted
                stop_attempted = True
                stopped[job["job_id"]] = child     # later censuses signal it again (`_add_census`)
                signal_error = None
                # C-5.4: this remains our unreaped child; its pid cannot be reused.
                try:
                    os.killpg(child.pid, signal.SIGKILL)
                except OSError as exc:
                    signal_error = exc
                try:
                    child.wait(timeout=max(0.01, self.kill_settle_s))
                except subprocess.TimeoutExpired as exc:
                    # Keep the handle as well as the group. Later passes poll/reap
                    # it, and no census can release a child we still know is alive.
                    raise SalvageError("worktree add leader has not exited after group stop", transient=True) from (signal_error or exc)

            try:
                try:
                    known = procs.identity(child.pid)
                except (procs.InspectionError, OSError):
                    known = None
                self.__dict__.setdefault("_worktree_adds", {})[job["job_id"]] = (child.pid, known)
                try:
                    child.wait(timeout=timeout)
                except subprocess.TimeoutExpired as exc:
                    failure = exc
                    stop_and_reap()
            finally:
                try:
                    if child.returncode is None and not stop_attempted:
                        stop_and_reap()
                finally:
                    if child.returncode is not None:
                        children.pop(job["job_id"], None)
                        if stopped.get(job["job_id"]) is child:
                            stopped.pop(job["job_id"], None)
                    stderr.seek(0)
                    words = stderr.read().decode("utf-8", "backslashreplace")
                    if words:
                        self.log.warning("job %s: %s", job["job_id"], refusals.scrubbed_line(
                            f"git worktree add exited {child.returncode}: {words}"))
            self._settle_worktree_add(job)
            if failure is not None:
                raise failure
            return subprocess.CompletedProcess(command, child.returncode, "", words)

    def _unproven_worktree(self, job: dict, why: str) -> None:
        self.log.warning("job %s: worktree removal refused: %s", job["job_id"], refusals.scrubbed_line(why))
        raise AdapterError("the job's worktree could not be proved safe to rebuild; daemon.log has details",
                           fix="preserve any work there and resolve the worktree before submitting again",
                           reason="worktree-unproven")

    def _worktree_proof(self, job: dict, tree: str, cap: float, common: str | None):
        if not worktree_add.container_ok(self.root):
            self._unproven_worktree(job, "the worktrees folder resolves elsewhere")
        expected = self.root / "worktrees" / job["job_id"]
        if Path(tree) != expected:
            self._unproven_worktree(job, "the path is not the job's allocation")
        self._require_add_empty(job)
        named_common, admin = self._tree_registration(job, tree, cap)
        common = named_common or common
        if common is None:
            self._unproven_worktree(job, "its repository cannot be identified")
        if worktree_add.lock_state(admin) == worktree_add.OTHER:
            raise AdapterError("the job's worktree needs cutting again and a lock stands on its registration",
                               fix="run git worktree unlock on it, then submit again", reason="worktree-locked")
        kept = worktree_add.kept_paths(self.root / "jobs" / job["job_id"], timeout_s=cap)
        why = worktree_add.prove(tree, admin, common, job["workdir_head"], timeout_s=cap, kept=kept)
        if why is not None:
            self._unproven_worktree(job, why)
        return common, admin

    def _discard_worktree(self, repository: str, workdir: str, cap: float, common: str | None = None) -> None:
        """Prove a never-run allocation before removal, .git before files; never broad prune."""
        job = self.store.get_job(Path(workdir).name)
        if job is None:
            return
        common, admin = self._worktree_proof(job, workdir, cap, common)
        if worktree_add.lock_state(admin) == worktree_add.OTHER:
            self._unproven_worktree(job, "a lock came before removal")
        error = worktree_add.remove_tree(workdir)
        if error is not None:
            worktree_add.check_transient(error, "the worktree could not be removed")
            self._unproven_worktree(job, "the worktree could not be removed")
        _, why = worktree_add.drop_registration(common, workdir, job["workdir_head"], timeout_s=cap)
        if why is not None:
            self._unproven_worktree(job, why)

    def _probe_record(self, holder: str) -> dict | None:
        # C-8.4: probe state and results live in events, never synthetic jobs.
        # C-3.7: the newest record for this holder, found by SQLite; every
        # probe.state event (thousands, never pruned) used to be fetched and
        # parsed in Python, once per probe lease per capacity view.
        # The holder is checked in Python for the index's hit too: a payload
        # with the key twice, which no writer makes (every one is json.dumps of
        # a dict), is indexed under SQLite's first value and read by Python
        # under the last, and must never be returned as another holder's. Being
        # the newest indexed row under that first value, it also hides that
        # holder's older records (the hit is LIMIT 1); C-3.7 names this.
        for row in self.store.query(PROBE_RECORD, (holder,)):
            try:
                record = json.loads(row["data_json"])
            except (TypeError, ValueError):
                continue        # not JSON at all; no writer makes one (the old walk raised here)
            if isinstance(record, dict) and record.get("holder") == holder:
                return record
        return None

    def _save_probe(self, record: dict) -> None:
        self.store.add_event("probe.state", job_id=record["job_id"], lane_id=record["lane_id"], data=record)

    @contextlib.contextmanager
    def _tmpdir_turn(self, holder: str):
        """One cleanup of a holder's TMPDIR at a time: finalization and a sweep
        never both remove it. A second caller is told no and skips it."""
        with self._tmpdir_guard:
            mine = holder not in self._tmpdir_busy
            self._tmpdir_busy.add(holder)
        try:
            yield mine
        finally:
            if mine:
                with self._tmpdir_guard:
                    self._tmpdir_busy.discard(holder)

    def _sweep_attempt_tmpdirs(self) -> None:
        """C-12.10: release the leftovers the store records, then age the folders it does not.

        Never raises: a sweep that cannot run is logged and tried again later."""
        try:
            if not self._tmpdir_sweeping.acquire(blocking=False):
                return                      # a sweep is running; it covers this one
        except Exception as exc:
            self.log.warning("TMPDIR sweep deferred: %s", type(exc).__name__)
            return
        try:
            named = self._tmpdir_named()
            for a in self.store.query(
                    "SELECT * FROM attempts WHERE state IN ('succeeded','failed','interrupted','lost','cancelled','quarantined') "
                    "AND json_valid(evidence_json) AND json_type(evidence_json,'$.tmpdir')='object' "
                    "AND json_extract(evidence_json,'$.tmpdir.removed_at') IS NULL"):
                self._cleanup_attempt_tmpdir(a)
            for row in probe_tmpdir_rows(self.store):
                probe = self._probe_record(row["holder"])
                if probe:
                    self._cleanup_probe_tmpdir(probe)
            self._attempt_temp.sweep_unknown(named.__contains__, self._tmpdir_first_seen,
                                             self._tmpdir_seen, self._tmpdir_unknown_removed,
                                             tombstoned=self._tmpdir_tombstones().get)
        except Exception as exc:
            self.log.warning("TMPDIR sweep deferred: %s", type(exc).__name__)
        finally:
            self._tmpdir_sweeping.release()

    def _tmpdir_named(self) -> set[str]:
        """Every path an allocation record names, released or not: such a folder
        follows its record, and is never aged as unknown. So does the tombstone
        the store recorded for an allocation not yet released, which a crash
        during its removal can leave and its record's cleanup finishes (P3-1)."""
        named = set()
        for row in self.store.query(TMPDIR_RECORDS):
            try:
                record = json.loads(row["tmpdir"])
            except (TypeError, ValueError):
                continue
            if not isinstance(record, dict) or not isinstance(record.get("path"), str):
                continue
            named.add(record["path"])
            tomb = None if record.get("removed_at") else self._attempt_temp.tombstone_path(record)
            if tomb is not None:
                named.add(tomb)
        return named

    def _tmpdir_tombstones(self) -> dict[str, dict]:
        """The tombstone of each unknown folder's current sighting, which a crash
        during its removal can leave (P3-1): the sweep finishes it."""
        rows = self.store.query(
            "SELECT kind,data_json FROM events WHERE event_id IN ("
            "SELECT MAX(event_id) FROM events WHERE kind IN ('tmpdir.unknown_seen','tmpdir.unknown_removed') "
            "AND json_valid(data_json) AND json_type(data_json,'$.path')='text' "
            "GROUP BY json_extract(data_json,'$.path'))")
        tombs = {}
        for row in rows:
            if row["kind"] != "tmpdir.unknown_seen":
                continue
            sighting = json.loads(row["data_json"])
            tomb = self._attempt_temp.tombstone_path(sighting)
            if tomb is not None:
                tombs[tomb] = sighting
        return tombs

    def _tmpdir_first_seen(self, path: str) -> dict | None:
        """The store's first sighting of an unknown folder, or None (C-12.10, P3-4)."""
        row = self.store.one(
            "SELECT kind,data_json FROM events WHERE kind IN ('tmpdir.unknown_seen','tmpdir.unknown_removed') "
            "AND json_valid(data_json) AND json_extract(data_json,'$.path')=? ORDER BY event_id DESC LIMIT 1", (path,))
        return json.loads(row["data_json"]) if row and row["kind"] == "tmpdir.unknown_seen" else None

    def _tmpdir_seen(self, record: dict) -> None:
        self.store.add_event("tmpdir.unknown_seen", data=record)

    def _tmpdir_unknown_removed(self, record: dict) -> None:
        self.store.add_event("tmpdir.unknown_removed", data={**record, "removed_at": utcnow()})

    def _reusable_tmpdir(self, record) -> bool:
        """An allocation a later launch try of the same holder takes again (P3-5)."""
        return (isinstance(record, dict) and isinstance(record.get("path"), str)
                and not record.get("removed_at") and not record.get("cleared_at")
                and self._attempt_temp.owns(record))

    def _prepare_attempt_tmpdir(self, a: dict) -> str:
        """The attempt's one TMPDIR (C-12.10): every launch try uses the folder
        its evidence names, so the evidence names the folder the provider had."""
        current = _evidence_key(self.store.get_attempt(a["attempt_id"])["evidence_json"], "tmpdir")
        if self._reusable_tmpdir(current):
            return current["path"]
        record = self._attempt_temp.create(a["attempt_id"])
        with self.store.transaction("attempt.tmpdir", job_id=a["job_id"], attempt_id=a["attempt_id"]) as tx:
            actual = self.store.get_attempt(a["attempt_id"])
            evidence = json.loads(actual["evidence_json"] or "{}")
            evidence["tmpdir"] = record
            a["evidence_json"] = json.dumps(evidence)
            tx.execute("UPDATE attempts SET evidence_json=? WHERE attempt_id=?", (a["evidence_json"], a["attempt_id"]))
        return record["path"]

    def _release_tmpdir(self, holder: str, subject: dict, record: dict, census, contain: Callable[[], Any]) -> dict:
        """What to record for an allocation not yet released; {} when nothing changes.

        Absent: released whatever holds it. Live or quarantined: kept, with no
        census and nothing measured. A terminal holder whose census found
        members keeps it, and gets no new census until its state changes (or
        the daemon restarts); an uncertain census is asked again next pass.
        A census that found none of the holder's own processes clears it
        (`cleared_at`), so it pins nothing even if its removal fails and is
        retried. That is `containment_empty`, not `verified_empty`: a cwd
        observer is in the worktree, not the scratch, and holds only the
        worktree (C-5.5, C-12.10; review r4 of #240, P3-2).
        """
        state = subject.get("state")
        outcome = self._attempt_temp.remove(record, subject, verified_empty=False)
        if outcome:
            self._tmpdir_held.pop(holder, None)
            return {"removed_at": utcnow(), "outcome": outcome}
        if state not in attempt_tmp.TERMINAL:
            return {}
        if not record.get("cleared_at"):
            if census is None:
                if self._tmpdir_held.get(holder) == state:
                    return {}
                census = contain()
            if census.live_pids:
                self._tmpdir_held[holder] = state
                return {}
            if not census.containment_empty:
                return {}                   # unverifiable: asked again next pass
        self._tmpdir_held.pop(holder, None)
        measured = self._attempt_temp.size(record)
        outcome = self._attempt_temp.remove(record, subject, verified_empty=True)
        fields = {} if record.get("cleared_at") else {"cleared_at": utcnow()}
        if outcome:
            fields.update(removed_at=utcnow(), outcome=outcome)
            if outcome == "removed" and measured is not None:
                fields["bytes_at_cleanup"] = measured
        return fields

    def _cleanup_attempt_tmpdir(self, a: dict, census=None) -> None:
        """C-12.10: release an attempt's TMPDIR once nothing can use it. Never
        raises: a cleanup that fails is logged, and the sweep tries again."""
        holder = a["attempt_id"]
        try:
            with self._tmpdir_turn(holder) as mine:
                if not mine:
                    return
                actual = self.store.get_attempt(holder)
                record = _evidence_key(actual["evidence_json"], "tmpdir") if actual else None
                if not isinstance(record, dict) or not isinstance(record.get("path"), str) or record.get("removed_at"):
                    return
                fields = self._release_tmpdir(holder, actual, record, census, lambda: self._contain(actual))
                if not fields:
                    return
                kind = "attempt.tmpdir_removed" if "removed_at" in fields else "attempt.tmpdir_cleared"
                with self.store.transaction(kind, job_id=actual["job_id"], attempt_id=holder) as tx:
                    # The census can commit new identities: merge only these
                    # fields into the latest evidence, for the same allocation.
                    actual = self.store.get_attempt(holder)
                    evidence = json.loads(actual["evidence_json"] or "{}")
                    current = evidence.get("tmpdir") or {}
                    if current.get("removed_at") or any(current.get(key) != record.get(key) for key in ("path", "dev", "ino")):
                        return
                    current.update(fields)
                    tx.execute("UPDATE attempts SET evidence_json=? WHERE attempt_id=?", (json.dumps(evidence), holder))
        except Exception as exc:
            self.log.warning("TMPDIR cleanup deferred for %s: %s", holder, type(exc).__name__)

    def _cleanup_probe_tmpdir(self, record: dict, census=None) -> None:
        """C-12.10 for a probe or enrollment: its record changes only when its
        TMPDIR is released or cleared, never on a look that changes nothing.
        Never raises."""
        holder = record.get("holder")
        scratch = record.get("tmpdir")
        if not isinstance(scratch, dict) or not isinstance(scratch.get("path"), str) or scratch.get("removed_at"):
            return
        try:
            with self._tmpdir_turn(holder) as mine:
                if not mine:
                    return
                if census is None and _contained_empty(record):
                    census = procs.Containment()    # its containment census was verified empty
                fields = self._release_tmpdir(holder, record, scratch, census, lambda: self._probe_census(record))
                if not fields:
                    return
                with self.store.transaction("probe.tmpdir", job_id=record.get("job_id"), lane_id=record.get("lane_id")):
                    # Merge into the newest record, never over a state saved since.
                    latest = self._probe_record(holder) or record
                    current = latest.get("tmpdir") or {}
                    if current.get("removed_at") or any(current.get(key) != scratch.get(key) for key in ("path", "dev", "ino")):
                        return
                    current.update(fields)
                    self._save_probe(latest)
                scratch.update(fields)
        except Exception as exc:
            self.log.warning("TMPDIR cleanup deferred for %s: %s", holder, type(exc).__name__)

    def _probe_census(self, record: dict):
        return self._contain(record)

    def _contain_probe(self, record: dict) -> bool:
        """C-5.4–7: terminate only recorded identities and retain uncertain leases."""
        census = self._probe_census(record)
        owned = {int(pid): procs.ProcessIdentity(**value)
                 for pid, value in record.get("owned_identities", {}).items()}
        pid = record.get("guardian_pid")
        leader_live = pid and procs.same_process(pid, record.get("boot_id"), record.get("proc_start"))
        if leader_live:
            owned.update({p: ident for p, ident in census.identities.items() if p in census.group_pids})
            owned[pid] = procs.ProcessIdentity(pid, record["boot_id"], record["proc_start"])
        record["owned_identities"] = {str(p): dataclasses.asdict(ident) for p, ident in owned.items()}
        if not census.verified_empty and record.get("state") != "quarantined":
            record["state"] = "containing"
            self._save_probe(record)  # Authority precedes every signal, including recovery.
            if leader_live:
                procs.signal_group(record["pgid"], signal.SIGTERM,
                                   boot_id=record["boot_id"], proc_start=record["proc_start"])
            deadline = time.monotonic() + self.term_grace_s
            while not census.verified_empty and time.monotonic() < deadline:
                time.sleep(.05)
                census = self._probe_census(record)
            if not census.verified_empty:
                if leader_live:
                    procs.signal_group(record["pgid"], signal.SIGKILL,
                                       boot_id=record["boot_id"], proc_start=record["proc_start"])
                for target in census.live_pids:
                    if target in owned:
                        procs.signal_process(owned[target], signal.SIGKILL)
                time.sleep(.05)
                census = self._probe_census(record)
        record.update(state="contained" if census.verified_empty else "quarantined",
                      containment=census.to_dict())
        self._save_probe(record)
        if not census.verified_empty:
            with self.store.transaction("probe.quarantined", job_id=record["job_id"],
                                        lane_id=record["lane_id"], data={"containment": census.to_dict()}) as tx:
                tx.execute("UPDATE jobs SET state='waiting',wait_reason='uncertain',next_check_at=? WHERE job_id=? AND state IN ('queued','waiting')",
                           (after(60), record["job_id"]))
        return census.verified_empty

    @staticmethod
    def _read_probe_json(path: Path) -> tuple[dict | None, str | None]:
        """Read a probe JSON record, returning only the type of a read error."""
        try:
            value = Daemon._read_json(path)
        except (OSError, ValueError, RecursionError) as exc:
            return None, type(exc).__name__
        if value is not None and not isinstance(value, dict):
            return None, "ValueError"
        if path.name == "exit.json" and value and value.get("child_pid") is not None:
            if type(value["child_pid"]) is not int:
                return None, "ValueError"
        if path.name == "start.json" and value:
            if any(type(value.get(key)) not in (int, type(None)) for key in ("guardian_pid", "pgid")):
                return None, "ValueError"
            if any(not isinstance(value.get(key), (str, type(None)))
                   for key in ("boot_id", "proc_start", "started_at")):
                return None, "ValueError"
        return value, None

    def _read_probe_request(self, record: dict) -> dict:
        request, error = self._read_probe_json(Path(record["directory"]) / "request.json")
        if error:
            self.log.warning("probe %s on %s: its request could not be read: %s",
                             record["holder"], record["lane_id"], error)
        return request or {}

    def _await_probe(self, record: dict, child=None) -> tuple[bool, dict | Outcome | None]:
        """Re-adopt the guardian until its deadline, then verify containment.

        A receipt that remains unreadable after verified containment yields an
        unknown outcome in place of the receipt.
        """
        directory = Path(record["directory"])
        next_census = next_liveness = 0.0
        while not self.stopping.is_set():
            if child:
                child.poll()  # Reap our own guardian when it finishes.
            receipt, error = self._read_probe_json(directory / "exit.json")
            if receipt is not None or error:
                if receipt is not None:
                    record["child_pid"] = receipt.get("child_pid")
                break
            job = self.store.get_job(record["job_id"])
            if not record.get("timer_kind") and (not job or job["cancel_requested_at"] or job["state"] in TERMINAL):
                break
            if record.get("timer_kind") and self.timers.cancel.is_set():
                break
            if record.get("state") in ("reserved", "quarantined", "containing", "contained"):
                break
            if record["deadline_at"] <= utcnow():
                # C-11.4: a probe still running at its deadline is stopped here, and
                # says so in its record and its evidence: what the adapter then reads
                # off a stream cut short is not the provider's own ending. Only while
                # its guardian runs: one found gone (a recovery after the deadline)
                # was not stopped by anyone (review of #154, P3-2). A look that
                # failed is no evidence that it is gone (C-5.3, `procs.liveness`):
                # containment looks again and stops it (review of #154 r3, P3-A).
                if procs.liveness(record.get("guardian_pid"), record.get("boot_id"),
                                  record.get("proc_start")) != "dead":
                    record["stopped"] = "deadline"
                break
            # C-5.11, as for a running attempt: the receipt, the job and the
            # deadline are read every pass; `ps` is asked about the guardian at
            # most every liveness interval, and the owned-member record reads
            # the group source alone. The full census decides containment.
            if time.monotonic() >= next_liveness:
                next_liveness = time.monotonic() + self.inspect_interval_s
                if not procs.same_process(record["guardian_pid"], record["boot_id"], record["proc_start"]):
                    break
                if time.monotonic() >= next_census:
                    recorded = dict(record.get("owned_identities", {}))
                    fresh = self._new_group_identities(record.get("pgid"), recorded)
                    if fresh:
                        if not procs.same_process(record["guardian_pid"], record["boot_id"], record["proc_start"]):
                            break
                        owned = {**recorded, **fresh}
                        if owned != recorded:
                            record["owned_identities"] = owned
                            self._save_probe(record)
                    next_census = time.monotonic() + OWNED_CENSUS_INTERVAL_S
            self.stopping.wait(.05)
        safe = self._contain_probe(record)
        if child:
            child.poll()
        receipt, error = self._read_probe_json(directory / "exit.json")
        if safe and error:
            self.log.warning("probe %s on %s: its receipt could not be read: %s",
                             record["holder"], record["lane_id"], error)
            evidence = {"error_type": error}
            if record.get("stopped"):
                evidence["stopped"] = record["stopped"]
            return safe, Outcome(OutcomeClass.UNKNOWN, f"probe receipt could not be read: {error}",
                                 evidence=evidence)
        return safe, receipt

    def _probe_gate(self, record: dict, write_fd: int) -> None:
        """Release a probe only if both its owner and the daemon still allow it."""
        with self.store.transaction("probe.gate", job_id=record["job_id"], lane_id=record["lane_id"]):
            if record.get("timer_kind"):
                allowed = not self.timers.cancel.is_set()
            else:
                current = self.store.get_job(record["job_id"])
                allowed = bool(current and not current["cancel_requested_at"] and current["state"] not in TERMINAL)
            with self.stopping.commit_lock:
                os.write(write_fd, b"1" if allowed and not self.stopping.is_set() else b"0")

    def _execute_probe(self, job: dict, lane: Lane, model: dict, holder: str) -> Outcome:
        """C-11.4, C-5.1: run a read-only requested-model probe through the guardian.

        This is the process seam for tests. A normal return guarantees containment
        unless the durable probe record is quarantined; no secret enters a receipt.
        """
        record = self._probe_record(holder)
        directory = Path(record["directory"])
        if not self._reusable_tmpdir(record.get("tmpdir")):
            record["tmpdir"] = self._attempt_temp.create(holder)
            self._save_probe(record)
        adapter = self._adapter(lane.provider)
        self._validate_home(lane)
        credential_env = {**self._credential_environment(lane), "TMPDIR": env_value(record["tmpdir"]["path"])}
        prompt = directory / "prompt.md"
        self._publish("probe-prompt", prompt, b"Reply with exactly OK. Do not use tools.\n")
        spec = self._spec(job, kind="probe", workdir=str(directory), prompt_path=str(prompt),
                          sandbox=Sandbox.READ_ONLY, full_access=False, out_path=None, mcp_servers=(), mcp_config=None)
        launch = adapter.build_launch(spec, holder, directory, lane, credential_env,
                                      model["id"], model.get("effort"), prompt,
                                      self._guard_override(adapter, lane, str(directory),
                                                           self._guard_recorder(lane, str(directory), directory),
                                                           self.root,
                                                           env=self._provider_environment.assemble(credential_env, provider=lane.provider), env_pass=credential_env))
        safe_launch = dataclasses.asdict(launch)
        safe_launch.pop("env_add")
        self._publish("probe-launch", directory / "launch.json", json_bytes(safe_launch))
        env = self._launch_environment(lane, launch)
        env["TMPDIR"] = env_value(record["tmpdir"]["path"])
        env.update(SUBFLEET_JOB=job["job_id"], SUBFLEET_ATTEMPT=holder, SUBFLEET_ROOT=str(self.root), SUBFLEET_PROBE="1")  # C-5.1, C-11.4
        provider_env_args = guardian_pass_args(env)
        package_root = str(Path(__file__).resolve().parent.parent)
        read_fd, write_fd = procs.pipe_above_stdio()
        command = [sys.executable, "-m", "subfleet.guardian", "--attempt-dir", str(directory),
                   "--cwd", launch.cwd, "--stdout-path", launch.stdout_path,
                   "--stderr-path", launch.stderr_path, "--launch-fd", str(read_fd)]
        if launch.stdin_path:
            command += ["--stdin-path", launch.stdin_path]
        command += [*provider_env_args, "--", *launch.argv]
        child = None
        try:
            child, root = self._spawn_guardian(command, env, read_fd, package_root)
            identity_deadline = time.monotonic() + 2
            started = procs.proc_start(child.pid)
            while not started and child.poll() is None and time.monotonic() < identity_deadline:
                time.sleep(.01)
                started = procs.proc_start(child.pid)
            if not started:
                raise procs.InspectionError("probe guardian identity is absent")
            record.update(state="starting", guardian_pid=child.pid, pgid=child.pid,
                          boot_id=procs.boot_id(), proc_start=started)
            if root:
                record["responsible_root"] = root      # D-CEN1, beside the identity
            self._save_probe(record)
            # Ownership has committed. Serialize the gate decision and byte with
            # cancellation too: a completed queued cancel must start no provider.
            self._probe_gate(record, write_fd)
        except (OSError, procs.InspectionError) as exc:
            record["launch_error"] = type(exc).__name__
        finally:
            os.close(read_fd)
            os.close(write_fd)
        if child is None:
            return Outcome(OutcomeClass.UNKNOWN, "probe guardian could not be spawned")
        safe, receipt = self._await_probe(record, child)
        if not safe:
            return Outcome(OutcomeClass.UNKNOWN, "probe containment is quarantined",
                           evidence={"probe_quarantined": True})
        if isinstance(receipt, Outcome):
            return receipt
        stopped = {"stopped": record["stopped"]} if record.get("stopped") else {}
        if not receipt:
            return Outcome(OutcomeClass.UNKNOWN, "probe ended without an exit receipt", evidence=dict(stopped))
        try:
            outcome = adapter.classify(directory, launch, ExitInfo(**{key: receipt.get(key) for key in
                                    ("rc", "signal", "wall_s", "child_pid", "spawn_error")}))
        except sqlite3.Error:
            raise                                   # C-6.12: a store error is the pass's; C-5.10 retries it
        except Exception as exc:                    # noqa: BLE001 - the receipt's, never the pass's (C-6.12)
            outcome = self._unclassified(record, exc)
        request = {} if record.get("timer_kind") else self._read_probe_request(record)
        return dataclasses.replace(outcome, evidence={**outcome.evidence, **request, **stopped,
                                   "rc": receipt.get("rc"), "signal": receipt.get("signal")})

    def _finish_probe(self, record: dict, outcome: Outcome) -> None:
        if record.get("stopped") and "stopped" not in outcome.evidence:
            # C-11.4: on every way a probe completes, not only the one that
            # classified its receipt: recovery, an adapter that raised.
            outcome = dataclasses.replace(outcome, evidence={**outcome.evidence, "stopped": record["stopped"]})
        if outcome.cls == OutcomeClass.LIMITED and outcome.closure is None:
            outcome = dataclasses.replace(outcome, closure=Closure(
                record["lane_id"], record["model_id"], after(3600), ClosureReason.PROVIDER_LIMIT,
                ClockSource.GUESSED, None))
        if record.get("timer_kind"):
            sent = self._read_probe_request(record).get("requested_at")
            if sent:
                self.store.add_event("timer.request", lane_id=record["lane_id"], data={"requested_at": sent, "rc": outcome.evidence.get("rc"),
                                                                      "native_session_id": outcome.native_session_id})
            if record["timer_kind"] == "keepalive" and sent and outcome.cls == OutcomeClass.OK:
                self.store.add_reading(Reading(record["lane_id"], record["model_id"], "admission", None, None,
                                              ReadingLabel.ADMISSION_OBSERVED, "keepalive", sent))
            record.update(state="completed")
            self._save_probe(record)
            self._cleanup_probe_tmpdir(record)
            self.store.release_leases(record["holder"])
            shutil.rmtree(record["directory"], ignore_errors=True)
            if outcome.cls == OutcomeClass.OK:
                self._record_answer(record["lane_id"], record["timer_kind"])     # C-6.14
            return
        with self.store.transaction("probe.completed", job_id=record["job_id"], lane_id=record["lane_id"],
                                    data={"model": record["model_id"], "class": outcome.cls.value,
                                          "evidence": outcome.evidence}) as tx:
            if outcome.cls == OutcomeClass.AUTH_DEAD:
                self.store.update_lane(record["lane_id"], enabled=0)
                self.timers.record_auth_dead(record["lane_id"])
            self._record_identity(record["lane_id"], outcome)
            for reading in outcome.readings:
                self.store.add_reading(dataclasses.replace(reading, attempt_id=None))
            if outcome.closure:
                self.store.add_closure(outcome.closure)
            if outcome.cls == OutcomeClass.OK and self._identity_binds(outcome):
                # C-9.1, C-10.6: "this model was admitted on this lane" is a claim
                # about the lane, and it is only true if the credential is its own.
                self.store.add_reading(Reading(record["lane_id"], record["model_id"], "admission", None, None,
                                              ReadingLabel.ADMISSION_OBSERVED, "probe", utcnow()))
            record.update(state="completed", outcome=dataclasses.asdict(outcome))
            self._save_probe(record)
            tx.execute("DELETE FROM leases WHERE holder=?", (record["holder"],))
            tx.execute("UPDATE jobs SET wait_reason='capacity',next_check_at=? WHERE job_id=? AND state='waiting' AND wait_reason='uncertain'",
                       (utcnow(), record["job_id"]))
        self._cleanup_probe_tmpdir(record)
        shutil.rmtree(record["directory"], ignore_errors=True)
        if outcome.cls == OutcomeClass.OK:
            self._record_answer(record["lane_id"], "probe")        # C-6.14: C-11.4's probe is a model turn

    def _recover_probes(self) -> None:
        """C-5.3–7, C-8.4: recover each durable probe before admitting more work."""
        for lease in self.store.query("SELECT * FROM leases WHERE holder LIKE 'probe:%'"):
            if lease["holder"] in self.timers.active_holders:
                continue
            record = self._probe_record(lease["holder"])
            if not record:
                continue  # No recorded identity grants no authority to release or kill.
            safe, receipt = self._await_probe(record)
            if not safe:
                continue
            if isinstance(receipt, Outcome):
                self._finish_probe(record, receipt)
                continue
            outcome = Outcome(OutcomeClass.UNKNOWN, "probe recovered without an exit receipt")
            try:
                # Its launch is rebuilt in here too: one this daemon's `Launch` cannot take
                # (written by another version) is as unclassifiable as the receipt.
                if receipt and (value := self._read_json(Path(record["directory"]) / "launch.json")):
                    value.update(env_add=self._relaunch_env(record["lane_id"]),
                                 argv=tuple(value["argv"]), env_remove=tuple(value["env_remove"]))
                    adapter = self._adapter(self.store.get_lane(record["lane_id"]).provider)
                    outcome = adapter.classify(Path(record["directory"]), Launch(**value), ExitInfo(**{
                        key: receipt.get(key) for key in ("rc", "signal", "wall_s", "child_pid", "spawn_error")}))
            except sqlite3.Error:
                raise                               # C-6.12: a store error is the pass's; C-5.10 retries it
            except Exception as exc:                # noqa: BLE001 - the receipt's, never the pass's (C-6.12)
                outcome = self._unclassified(record, exc)
            self._finish_probe(record, outcome)

    def _unclassified(self, record: dict, exc: Exception) -> Outcome:
        """C-6.12, C-11.4: a probe whose receipt its adapter raised on ends `unknown`.

        Both callers have verified the probe's containment first, so the lease
        `_finish_probe` then releases holds nothing that runs. What the adapter raised
        is the receipt's, never the pass's: a reset clock in a zone that does not
        normalize made the Codex adapter raise ValueError, which ended the pass from
        `_execute_probe`, and from `_recover_probes` ended every pass after it, since
        that probe's lease was never released. Its type is recorded and logged, never
        its message, as C-5.10 logs a worker's: a provider's text can hold a secret."""
        error = type(exc).__name__
        self.log.warning("admission: probe %s on %s: its receipt could not be classified: %s",
                         record["holder"], record["lane_id"], error)
        return Outcome(OutcomeClass.UNKNOWN, f"probe receipt could not be classified: {error}",
                       evidence={"error_type": error})

    def _probe_candidate(self, job: dict, decision, holder: str) -> Outcome:
        lane = self.store.get_lane(decision.chosen_lane)
        model = self.policy["models"][decision.chosen_model]
        try:
            outcome = self._execute_probe(job, lane, model, holder)
        except sqlite3.Error:
            raise                                   # C-6.12: a store error is the pass's; C-5.10 retries it
        except Exception as exc:                    # noqa: BLE001 - a probe failure is local after containment
            self._contain_probe(self._probe_record(holder))
            outcome = Outcome(OutcomeClass.UNKNOWN, f"probe unavailable: {type(exc).__name__}")
        record = self._probe_record(holder)
        if record["state"] not in ("reserved", "contained", "quarantined"):
            self._contain_probe(record)
            record = self._probe_record(holder)
        if record["state"] == "quarantined":
            return Outcome(OutcomeClass.UNKNOWN, "probe containment is quarantined",
                           evidence={"probe_quarantined": True})
        self._finish_probe(record, outcome)
        return outcome

    def _probe_reach(self, roster: list[dict], job: dict, model: str, lanes: frozenset[str] | None,
                     extra: tuple[str, ...] = ()) -> frozenset[str]:
        """C-6.9: the lanes whose probe of `model` this job could use (`scheduler.probe_reach`),
        its own exclusions and a transient retry's (`extra`) left out (review of #153, P1-1:
        a job that excluded a lane held that lane's probe turn from a job pinned to it)."""
        exclusions = job.get("exclusions") or ()
        exclusions = json.loads(exclusions) if isinstance(exclusions, str) else exclusions
        return scheduler.probe_reach(self.policy, roster, model, lanes, (*exclusions, *extra))

    def _probe_choice(self, job: dict, decision_job: dict, exclusions: tuple[str, ...], desktop, decision, basis,
                      busy: frozenset[str] = frozenset(), *, read_only: bool = False):
        """C-11.4, C-6.9: which lane the job's next probe of the chosen model goes to,
        when the lane the evaluation chose is not its to probe now.

        Three things make a lane not the job's to probe. Its probe is an older job's
        turn (`scheduler.probe_turn`): that job waits on a probe of this model and
        could use this lane. Its probe for this job said nothing this round: the job's
        next probe goes to a lane it has not had such an answer on, so a lane whose
        probes keep saying nothing (a slow one at the top of the ranking) costs it one
        probe a round, not every probe, and every lane that would take it is probed
        for it within a round. Or this look could not create its probe directory
        or reserve its probe (`busy`: its slot is held, it changed hands; review
        of #153, P1-2). The job is evaluated again with those lanes left out (only
        those it could use, `_probe_reach`) and goes to the first lane `evaluate`
        then ranks, of the same model only (a model
        the chain promotes to is never taken this way); a lane that needs no probe
        there is taken as it is. With no such lane, the lanes that said nothing start
        the round again, whether or not an older job's turn is ahead (an older job can
        hold the top lane indefinitely), still passing over older jobs' turns and busy
        probes (C-11.4: when no other lane of the model would take the job, the round
        starts again). With none of those either it waits for the older job's turn, and
        a busy one is left for the next look. A lane pin has no other lane to go to.

        The decision and basis to go on with, and the older job whose turn the
        probe is, or None."""
        if not decision.chosen_lane or not self._needs_probe(decision, job):
            return decision, basis, None
        model = decision.chosen_model
        missed = self._probe_misses.get(job["job_id"], {}).get(model) or frozenset()
        skip = missed | busy
        ahead = scheduler.probe_turn(self._probe_line, decision.chosen_lane, model)
        if ahead is None and decision.chosen_lane not in skip:
            return decision, basis, None

        def new_probe_round():
            if not read_only:
                misses = dict(self._probe_misses.get(job["job_id"], {}))
                misses.pop(model, None)
                self._probe_misses[job["job_id"]] = misses

        taken = scheduler.probe_lanes_taken(self._probe_line, model)
        if not decision_job.get("pinned_lane") and taken is not None:
            roster = self._pin_roster()
            reach = self._probe_reach(roster, decision_job, model,
                                      scheduler.demand_lanes(roster, decision_job, self.policy), exclusions)
            blocked = (busy | taken) & reach | {decision.chosen_lane}
            avoid = blocked | (missed & reach)
            # An older job can own the top lane indefinitely. Once every
            # other usable lane has missed, start a fresh round on those
            # lanes, still leaving out busy probes and every older turn.
            rounds = (avoid, blocked) if ahead is not None and avoid != blocked else (avoid,)
            for restart, omitted in enumerate(rounds):
                others = tuple(sorted(omitted))
                rotated: dict = {}
                other = self._route(decision_job, extra_exclusions=(*exclusions, *others), desktop=desktop,
                                    basis=rotated)
                if other.chosen_lane and other.chosen_model == model:
                    if restart:
                        new_probe_round()
                    # Carried to the reservation, whose check leaves the same lanes out (C-6.3).
                    rotated["rotation"] = others
                    return other, rotated, None
        if ahead is not None:
            return decision, basis, ahead
        if decision.chosen_lane in missed and decision.chosen_lane not in busy:
            # Every lane that would take it said nothing this round: another round.
            new_probe_round()
        return decision, basis, None

    @contextlib.contextmanager
    def _reservation_commit(self, aid: str | None):
        """C-5.8a: a stop wins rollback or sees the launch already pending.

        Hold the worker lock through COMMIT too. A reader can see the new
        reservation before the writer releases its lock (C-3.7).

        Publish before COMMIT. A preview (`_why_job`) can filter an uncommitted
        ID by SQL, but cannot infer a missing ID. If COMMIT fails, the
        admission pass withdraws it.
        """
        with self._busy_lock, self.stopping.commit_lock:
            if self.stopping.is_set():
                raise _AdmissionStopped
            if aid is not None:
                self._busy.add(aid)
                self._pending_launches.add(aid)
                self._pending_version += 1
            yield

    def _prepare_route(self, job: dict, decision_job: dict, exclusions: tuple[str, ...]):
        # The admission worker serializes probes; a distinct durable holder and
        # a gated guardian prevent a restart from launching a duplicate probe.
        approved = set()
        # C-11.4: lanes where this look could not create or reserve a probe.
        busy: set[str] = set()
        for _ in range(len(self.store.list_lanes()) * len(self.policy["models"]) + 1):
            desktop = self._desktop_identity()
            current = self._job(job["job_id"])
            if self.stopping.is_set() or current["cancel_requested_at"] or current["state"] in TERMINAL:
                return None, desktop
            basis = {}
            decision = self._route(decision_job, extra_exclusions=exclusions, desktop=desktop, basis=basis)
            if self.stopping.is_set():
                return None, desktop
            decision, basis, ahead = self._probe_choice(job, decision_job, exclusions, desktop, decision, basis,
                                                        frozenset(busy))
            pair = (decision.chosen_lane, decision.chosen_model)
            if not self._needs_probe(decision, job) or pair in approved:
                # C-6.3: this evaluation is the one the reservation checks and
                # reserves on; the job is not evaluated a second time before it.
                self._early_routes[job["job_id"]] = (decision, basis)
                return approved, desktop
            # C-6.9: a probe says nothing about the job that carries it, so the
            # oldest job waiting for this one carries it and this job waits its
            # turn (`_probe_choice` first looks for a lane whose probe is its own).
            # Before 2026-10-08 each job carried its own: a job whose probe was
            # inconclusive went on a clock by itself while every job behind it
            # probed the same lanes and started (defect D-1, 2026-10-03).
            note = self._probe_notes[job["job_id"]] = {"lane": pair[0], "model": pair[1]}
            # A reading can make a job runnable during its probe backoff.
            # If it aged out again between the early look and this route,
            # the look still cannot authorize another provider call.
            backoff = self._probe_backoffs.get(job["job_id"])
            if backoff and backoff["hold"]["next_check_at"] > utcnow():
                deadline = backoff["hold"]["next_check_at"]
                if current["next_check_at"] != deadline or current["wait_reason"] != "capacity":
                    with self.store.transaction("job.probe_deferred", job_id=job["job_id"]) as tx:
                        if self._task_held_at_write(tx, current, None) is not None:
                            return None, desktop
                        tx.execute("UPDATE jobs SET state='waiting',wait_reason='capacity',next_check_at=? "
                                   "WHERE job_id=? AND state IN ('queued','waiting') AND cancel_requested_at IS NULL",
                                   (deadline, job["job_id"]))
                note["next_check_at"] = deadline
                self._capacity_waits[job["job_id"]] = {
                    **backoff, "hold": {"reason": "probe-pending", **note}}
                self._early_routes[job["job_id"]] = (decision, basis)
                return None, desktop
            if ahead:
                note["behind"] = ahead
                return None, desktop
            if pair[0] in busy:
                return None, desktop             # no lane of the model can be probed this look
            # C-10.3: refreshed off the lock, and read inside it as `_route_rows`
            # reads it, so a probe never runs a turn on the desktop login that
            # Claude Code began using after the evaluation (review of PR #72).
            # Before the directory exists, so a store error here leaves none behind.
            self._desktop_in_use()
            self._record_desktop_use()
            token = os.urandom(12).hex()
            holder = f"probe:{token}"
            directory = self.root / "lanes" / decision.chosen_lane / "probes" / token
            try:
                directory.mkdir(mode=0o700, parents=True)
            except OSError as exc:
                if decision.chosen_lane not in self._probe_directory_failures:
                    self.log.warning("probe directory on %s could not be created: %s",
                                     decision.chosen_lane, type(exc).__name__)
                    self._probe_directory_failures.add(decision.chosen_lane)
                busy.add(decision.chosen_lane)
                continue
            self._probe_directory_failures.discard(decision.chosen_lane)
            probe_deadline_s = admission_settings(self.policy)["probe_deadline_s"]
            created_at = utcnow()
            record = {"holder": holder, "job_id": job["job_id"], "lane_id": decision.chosen_lane,
                      "model_id": self.policy["models"][decision.chosen_model]["id"],
                      "directory": str(directory), "state": "reserved", "created_at": created_at,
                      "deadline_at": _later(created_at, probe_deadline_s), "owned_identities": {}}
            reserved = False
            try:
                with self.store.transaction("probe.reserved", job_id=job["job_id"], lane_id=decision.chosen_lane,
                                            commit_guard=self._reservation_commit):
                    if self.stopping.is_set():
                        return None, desktop
                    current = self._job(job["job_id"])
                    if current["cancel_requested_at"] or current["state"] in TERMINAL:
                        return None, desktop
                    # Selection precedes this transaction. Ownership transfer and
                    # probe admission must serialize on the same current lane row.
                    lane = self.store.get_lane(decision.chosen_lane)
                    if not lane or lane.owner != "v2" or not lane.enabled:
                        raise _ProbeLaneBusy
                    # C-23.44, C-23.47: a credential a timer's read found revoked or
                    # unusable since the evaluation is not probed (review of PR #72).
                    row = self.store.one("SELECT * FROM lanes WHERE lane_id=?", (decision.chosen_lane,))
                    if row and capacity.credential_latched(self.timers.merge_lane(dict(row))):
                        raise _ProbeLaneBusy
                    is_desktop = lane.desktop
                    if lane.provider == "claude" and desktop.decisive:
                        is_desktop = desktop.owns(dataclasses.asdict(lane))
                    # C-10.3: refused only while Claude Code uses the desktop login,
                    # as the decision it probes for was judged (`basis`).
                    in_use = self._desktop_answer()
                    if (is_desktop and (basis.get("desktop_in_use") if in_use is None else in_use) is not False
                            and not decision_job.get("allow_desktop")):
                        raise _ProbeLaneBusy
                    if self.stopping.is_set():
                        return None, desktop
                    if not self.store.acquire_lease(f"lane:{decision.chosen_lane}:slot:0", holder):
                        raise _ProbeLaneBusy
                    # C-6.10, C-11.4: the probe's clocks start at its reservation, not
                    # before the wait for the store's writer lock (review of #153, P2-4:
                    # a 45 s wait left a 60 s retry clock 15 s after the reservation).
                    created_at = utcnow()
                    record.update(created_at=created_at, deadline_at=_later(created_at, probe_deadline_s))
                    self._save_probe(record)
                reserved = True
            except _AdmissionStopped:
                return None, desktop
            except _ProbeLaneBusy:
                # As with a failed mkdir, this look tries another lane of the model.
                busy.add(decision.chosen_lane)
                continue
            finally:
                if not reserved:
                    # No record names this directory, so recovery would never
                    # collect it, and a held slot is tried again at every recheck.
                    try:
                        directory.rmdir()
                    except OSError:
                        pass
            if self.stopping.is_set():
                self._finish_probe(record, Outcome(OutcomeClass.UNKNOWN, "stopped before probe launch"))
                return None, desktop
            outcome = self._probe_candidate(job, decision, holder)
            if outcome.cls == OutcomeClass.OK and self._identity_binds(outcome):
                approved.add(pair)
            elif outcome.cls not in (OutcomeClass.LIMITED, OutcomeClass.AUTH_DEAD):
                # A `limited` probe closed its lane and an `auth-dead` one disabled it
                # (C-23.44), so the next evaluation goes elsewhere at once; anything
                # else waits.
                # C-6.10: this wait keeps its own provider clock even if a
                # fresh reading allows a probe-free start. A probe that
                # ends the same way adds no second decision row. The clock is
                # `PROBE_RETRY_S` from the probe's reservation, not from its end: a
                # probe its deadline stopped has used the whole of it, and its
                # vehicle, which keeps the turn (C-6.9), is due on the next pass.
                quarantined = bool(outcome.evidence.get("probe_quarantined"))
                if not quarantined:
                    # C-11.4: the job's next probe of this model goes to another lane.
                    misses = self._probe_misses.get(job["job_id"], {})
                    self._probe_misses[job["job_id"]] = {
                        **misses, pair[1]: misses.get(pair[1], frozenset()) | {pair[0]}}
                reserved_at = (self._probe_record(holder) or record)["created_at"]
                next_check = after(60) if quarantined else max(utcnow(), _later(reserved_at, PROBE_RETRY_S))
                note["next_check_at"] = next_check
                with self._capacity_wait_rollback(job["job_id"]):
                    repeat = self._capacity_wait(job["job_id"], "probe-wait:" + scheduler.verdict_signature(decision),
                                                 {"reason": "probe-pending", **note}, expedite=False)
                    with self.store.transaction("job.probe_waiting", job_id=job["job_id"], lane_id=pair[0],
                                                data={"model": pair[1], "class": outcome.cls.value,
                                                      "next_check_at": next_check}) as tx:
                        # C-11.10 (review r3 of #260, R3-1): a hold committed while the probe ran takes
                        # the job here instead of its capacity wait (the caller finds it `task-held`).
                        # A quarantined probe's wait is a person's (`uncertain`), which a hold leaves.
                        if quarantined or self._task_held_at_write(tx, job, None) is None:
                            if not repeat:
                                self.store.add_decision(job["job_id"], decision)
                            tx.execute("UPDATE jobs SET state='waiting',wait_reason=?,next_check_at=? WHERE job_id=? "
                                       "AND state IN ('queued','waiting')",
                                       ("uncertain" if quarantined else "capacity", next_check, job["job_id"]))
                    if not quarantined and job["job_id"] in self._capacity_waits:
                        # Save only after commit, still under the wait record's
                        # lock. Replacement of the record cannot move either clock.
                        self._probe_backoffs[job["job_id"]] = self._capacity_waits[job["job_id"]]
                        self._early_routes[job["job_id"]] = (decision, basis)
                return None, desktop
        return None, desktop

    def _admit(self) -> object:
        """One admission pass over turns, then one over detached jobs (C-26.9).

        The control loop also runs the turn pass alone (`_admit_turns`), beside
        this one, so a turn submitted while a long detached pass runs is placed
        by the next turn pass, not after it. A turn pass already running on the
        other worker is not waited for: that pass is looking at the turns."""
        try:
            return self._admit_kind("turn", wait=False)
        finally:
            # A store error in the turn half is the pass's (C-6.12), raised for
            # C-5.10 to retry, but only once the detached half has run: a turn's
            # trouble never stops detached jobs.
            self._admit_kind("detached")

    def _admit_turns(self) -> object:
        """C-26.9: the turn pass alone, on its own worker: a person is waiting."""
        return self._admit_kind("turn", wait=False)

    def _wake_admission(self, source: str = "wake") -> None:
        """End the detached rest after a committed change, never a due look.

        The daemon's store observes row changes, including the SQL lease deletes
        made by workers and timers. Admission's own queue transitions are not
        external arrivals; they must not keep an idle pass running forever.
        """
        if source == "jobs" and getattr(self._admission_thread, "active", False):
            return
        with self._admission_pace_lock:
            self._admission_wake_seq += 1
            if source in ("closure", "lane"):
                self._admission_capacity_revision += 1
            self._admission_rest_until = 0.0

    def _admission_ready(self) -> bool:
        """A per-tick memory check; closure expiry was read by the last pass."""
        with self._admission_pace_lock:
            digest = getattr(self, "policy_digest", None)
            if digest != self._admission_policy_seen:
                self._admission_policy_seen = digest
                self._admission_wake_seq += 1
                self._admission_rest_until = 0.0
            return time.monotonic() >= min(self._admission_rest_until, self._admission_closure_due)

    def _admit_kind(self, kind: str, *, wait: bool = True) -> object:
        if kind != "detached":
            return DEFERRED if self._admit_kind_once(kind, wait=wait) is None else None
        started = time.monotonic()
        started_at = utcnow()
        with self._admission_pace_lock:
            wake_seq = self._admission_wake_seq
        active = getattr(self._admission_thread, "active", False)
        self._admission_thread.active = True
        try:
            placed = self._admit_kind_once(kind, wait=wait)
            if placed is None:                     # another pass holds the lock
                return
            # Include a closure that expired during this pass, even the first
            # pass: its route snapshot may still have seen the hold in force.
            expiry = self.store.one("SELECT min(until_at) AS due FROM closures "
                                    "WHERE released_at IS NULL AND until_at>?", (started_at,))["due"]
            expiry_at = _epoch(expiry)
            if expiry and expiry_at is None:
                # C-6.12: a corrupt closure is its route's error, never the
                # detached worker's. It must not hide another closure's wake.
                expiry_at = min((value for row in self.store.query(
                    "SELECT DISTINCT until_at FROM closures WHERE released_at IS NULL AND until_at>?",
                    (started_at,)) if (value := _epoch(row["until_at"])) is not None), default=None)
            ended = time.monotonic()
            with self._admission_pace_lock:
                self._admission_closure_due = (ended + max(0, expiry_at - time.time())
                                               if expiry_at is not None else float("inf"))
                self._admission_rest_until = (ended + max(ADMISSION_IDLE_PACE_S, 4 * (ended - started))
                                              if not placed and wake_seq == self._admission_wake_seq
                                              and self._admission_closure_due > ended else 0.0)
        except BaseException:
            self._wake_admission()                 # an error gets only C-5.10's rest
            raise
        finally:
            self._admission_thread.active = active

    def _admit_kind_once(self, kind: str, *, wait: bool = True) -> int | None:
        """One admission pass over one kind of job, then the record of what it left unplaced (C-6.11)."""
        if kind == "turn" and not self._holds_by_kind["turn"] and not self.store.one(
                "SELECT 1 FROM jobs WHERE state IN ('queued','waiting') AND kind='turn' "
                "AND cancel_requested_at IS NULL LIMIT 1"):
            # No turn to look at and none held by the last turn pass: nothing to
            # place or report. The control loop offers this pass every tick, and
            # a daemon held to a few percent of a core has no tick to spare.
            return 0  # A completed empty pass, distinct from a missed lock.
        lock = self._pass_locks[kind]
        if not lock.acquire(blocking=wait):
            return
        try:
            self._pass_seq[kind] += 1                 # C-24.4: notes of an older pass never land last
            seq = self._pass_seq[kind]
            holds: dict[str, dict] = {}
            tally = {"placed": 0}
            self._pass_holds[kind] = holds
            # A pass that raises leaves both as the last whole pass left them: half
            # a hold set would read as "nothing left pending" and end the idle
            # stretch with the queue untouched. C-5.10 logs and paces the failure.
            try:
                self._admit_pass(holds, tally, kind=kind)
                if self.stopping.is_set():
                    return  # No repeat or hold publication for a partial pass.
                if tally.pop("revisit", False):
                    # Capacity appeared between two jobs. Rebuild the queues
                    # in order under this pass's lock. Bound churn just as a
                    # moved route is bounded: further changes keep their wake.
                    # Keep workspace failures already settled on this pass.
                    holds = {job_id: hold for job_id, hold in holds.items()
                             if hold["reason"] == "workspace" and "error_type" in hold}
                    self._pass_holds[kind] = holds
                    self._admit_pass(holds, tally, kind=kind)
                    if self.stopping.is_set():
                        return
            except BaseException:
                with self._admission_lock:
                    self._capacity_change_retry.add(kind)
                raise
            with self._admission_lock:
                self._capacity_change_retry.discard(kind)
                self._holds_by_kind = {**self._holds_by_kind, kind: holds}
                self._holds = {**self._holds_by_kind["detached"], **self._holds_by_kind["turn"]}
        finally:
            self._pass_holds[kind] = None
            lock.release()
        if kind == "detached":
            # C-6.20, C-6.17: a job the door's disk hold took this pass, or one no lane would
            # take now, gives back the tree an earlier look cut for it; offered once per job
            # and stretch of such holds.
            held = frozenset(job_id for job_id, hold in holds.items() if _gives_back(hold))
            fresh, self._unrun_offered = held - self._unrun_offered, held
            if fresh:
                self._offer_unrun_sweep()
        if kind == "turn":
            # C-24.4 (I3): every message a turn pass left waiting says why, and one it
            # placed says it is starting. Its failure is logged, never the pass's.
            try:
                self.conversations.note_holds(holds, placed=tally.get("placed_jobs", ()), seq=seq)
                self._note_error = None
            except Exception as exc:                      # noqa: BLE001
                error = refusals.scrubbed_line(refusals.scrubbed_words(exc), 300)
                if error != self._note_error:             # said once, not every tick
                    self.log.warning("admission: could not note why turns wait: %s", error)
                self._note_error = error
        # C-6.11 over both kinds' holds. The other pass never waits for the note
        # lock, and its placements are noted next time. `_note_admission` builds a
        # view at most once per ten minutes of idleness, which delays this pass's
        # next run by that one build.
        if self._note_lock.acquire(blocking=False):
            try:
                with self._admission_lock:
                    placed, self._placed_unnoted = self._placed_unnoted, 0
                    holds = self._holds
                self._note_admission({"placed": placed}, holds)
            finally:
                self._note_lock.release()
        return tally["placed"]

    def _count_route(self, **counts: int) -> None:
        """C-6.3: add to `daemon.status`'s `route_evaluations`; both passes count."""
        with self._route_count_lock:
            totals = dict(self._route_evaluations)
            for key, value in counts.items():
                totals[key] = totals.get(key, 0) + value
            self._route_evaluations = totals

    def _capacity_wait(self, job_id: str, signature: str, hold: dict, *, expedite: bool = True,
                       blocked: Iterable[str] = (), lane_wait: bool = False, look=None) -> int:
        """C-6.10: how many times in a row this job's wait has reached this verdict.

        The count follows the verdict; what is reported follows the latest look
        (C-6.11). A probe's reservation can make one verdict read `fleet-full`
        on one look and `reserve:fable:unmeasured` on the next, and the hold
        carries details (`leases`, `max_active_attempts`) that the passes between
        looks must still be able to give `why`. `expedite` is whether freed
        capacity may bring the next look forward; a probe's own 60 s wait may
        not be, or every released lease would re-probe the provider. `blocked`
        are the hold's `leases` the job needs free but does not take, which a
        look on its clock does not queue for (C-6.11).
        `lane_wait` is whether this look evaluated the job's route and no lane
        would take it: only such a wait can be C-23.16's demand (`_reset_demand`).
        """
        now = utcnow()
        wait = self._capacity_waits.get(job_id)
        same = bool(wait) and wait["signature"] == signature
        # Replaced whole, never updated in place: `why` reads it from another thread.
        self._capacity_waits[job_id] = {
            "signature": signature, "rechecks": wait["rechecks"] + 1 if same else 0,
            "since": wait["since"] if same else now, "checked_at": now,
            "label": hold["reason"], "hold": dict(hold), "expedite": expedite, "blocked": tuple(blocked),
            "lane_wait": lane_wait,
            # Only a repeated or unprepared walk can differ from the stored row.
            "look": look if lane_wait and (same or hold.get("unprepared")) else None}
        return self._capacity_waits[job_id]["rechecks"]

    def _audit_wait(self, opened: tuple, job: dict, rechecks: int | None, hold: dict, next_check: str | None, *,
                    state: str | None = "waiting", wait_reason: str | None = "capacity") -> None:
        """C-3.8: the event of admission's transaction for a look that left `job` waiting.

        `job.capacity_waiting` (`ADMISSION_EVENT`) when the look reached a new verdict
        (`rechecks` 0, C-6.10) or changed something besides the job's clock: its `state`,
        `wait_reason` or `exclusions`, against `opened`, the (state, wait_reason, exclusions)
        the transaction first read. Its data is the hold's reason and the job's next look,
        with the lane and model the hold names; never the decision, whose row holds it.
        Otherwise none (`audit_as(None)`): a repeated verdict that only moved the clock adds
        no event, as it adds no decision row. `rechecks` None is a look that reached no
        verdict (a folder absent, a ramp hold): only an exclusions change records it.
        `_capacity_waits` is memory, so after a restart each waiting job records one."""
        if rechecks == 0 or opened != (state, wait_reason, job["exclusions"]):
            self.store.audit_as(ADMISSION_EVENT, {"reason": hold["reason"], "next_check_at": next_check,
                                                  **{key: hold[key] for key in ("lane", "model") if hold.get(key)}})
        else:
            self.store.audit_as(None)

    def _refresh_hold(self, job_id: str, hold: dict) -> None:
        """C-6.11: a look that changed no verdict and no clock still reports what it found."""
        wait = self._capacity_waits.get(job_id)
        if wait:
            # A refreshed hold is a probe's or a moved route's, never a no-lane verdict (C-23.16 (a)).
            self._capacity_waits[job_id] = {**wait, "checked_at": utcnow(), "label": hold["reason"], "hold": dict(hold),
                                            "lane_wait": False}

    def _clip_carried_clock(self, job: dict, carried: str | None, holds: dict[str, dict],
                            reason: str) -> tuple[bool, str | None]:
        """C-6.10: a look that ends in a wait that is not event-only keeps no clock past 30 s.

        A look that sets no clock of its own (`probe-pending` with no probe reserved,
        `route-moved`) leaves its job the clock it `carried`. A look brought forward
        (capacity news, a probe's turn, an older job gone) carries a clock still
        ahead, and that may be the 600 s one only an event-only verdict earns
        (`scheduler.capacity_recheck_ceiling`). This look's wait is not one, and
        nothing need bring the job forward again: a detached pass leaves probes'
        leases out of its census, and a probe hold with no `behind` has no turn to
        come (review r2 of #301: the slot taken between evaluation and reservation
        left a released job on its old 600 s clock). So the clock is clipped to the
        30 s ceiling from now, the furthest a carried clock reached before 600 s
        clocks existed. A sooner clock is kept as it is, and costs no write, so
        every clock the old rule could carry is unchanged.

        (whether a task hold took the job instead, C-11.10's R3-1; the job's clock).
        """
        ceiling = after(CAPACITY_RECHECK_CEILING_S)
        if not carried or carried <= ceiling:
            return False, carried
        with self.store.transaction("job.capacity_clock_clipped", job_id=job["job_id"],
                                    data={"hold": reason, "carried": carried, "next_check_at": ceiling}) as tx:
            if self._task_held_at_write(tx, job, holds) is not None:      # C-11.10 (R3-1)
                return True, None
            tx.execute("UPDATE jobs SET next_check_at=? WHERE job_id=? AND state='waiting' "
                       "AND wait_reason='capacity' AND cancel_requested_at IS NULL AND next_check_at>?",
                       (ceiling, job["job_id"], ceiling))
        return False, ceiling

    @staticmethod
    def _turn_fences(read: Callable, folder: str, absent: OSError | None,
                     run_folder: str | None, run_absent: OSError | None) -> tuple[list[str], str]:
        """C-8.4: the early look and reservation compare the same spelled folders.

        Callers spell both with `folders.present` outside the store lock. Names
        that were absent may alias a quarantined tree, so compare those folded.
        The actual cwd names the hold whenever its fence is among the blockers.
        """
        git_fences = folders.retiring(read, folder, folded=absent is not None)
        run_fences = []
        if run_folder:
            # A move between the two spellings can change the comparison even
            # when their strings match. Reuse only an identical fence query.
            same = run_folder == folder and (run_absent is None) == (absent is None)
            run_fences = (git_fences if same else
                          folders.retiring(read, run_folder, folded=run_absent is not None))
        return list(dict.fromkeys([*git_fences, *run_fences])), run_folder if run_fences else folder

    def _fence_hold(self, job: dict, folder: str, holds: dict[str, dict], waiters: dict, tier: str,
                    models: frozenset[str] | None, lanes: frozenset[str] | None,
                    run_folder: str | None = None, *, fold: bool = False,
                    absent: OSError | None = None, write_target: str | None = None,
                    priority_waiters: list | None = None, needs: list[tuple[str, str]] = ()) -> bool:
        """C-8.4, C-6.10: whether `job` waits on retention's fence on its Git
        folder, actual cwd or a folder above either (`folders.retiring`), found
        before its workspace is prepared. Turn folders are spelled off the lock,
        with absent names compared folded, just as in the reserving transaction;
        an unspelled turn uses the one top `_rediscovered` found for this look.
        Detached source folders come from `_detached_folders`, with its legacy
        `fold` comparison retained independently of each source's absence answer
        and of the row subject's absence.
        Other dependency places (`needs`) are checked beside those folders.
        An in-place writer supplies its one spelled `write_target` and `absent`
        answer for this look, reservation and own-key/blocked classification.

        The admitting transaction reads that fence too, and its answer is the one
        that counts. This look spares a job that cannot start its start snapshot
        (`_workspace`): on 9e159ec9 each look at a writable turn so held ran nine git
        processes in the tree being retired, and a read-only one two. Git moved the
        times of a nested repository's `.git`, which retention signs, and a git still
        running when the tree went to quarantine would be a holder there (I7,
        `retention_holders`). A plain read comes first, so a look with no fence costs
        one indexed query per distinct folder here and no write lock. A look whose read came just before
        retention took the fence still prepares the workspace, in that tree, and the
        transaction then holds the job. A fence found is read again inside the
        transaction that records the wait, and the hold is the one the admitting
        transaction records for a fence: a waiter on those keys (never queued for: a
        turn only needs them free, and the one a detached writer in place takes as
        its own lease, its write target, no other job waits for: C-6.5 refuses a
        second writer on a target while the first is not terminal), the capacity
        wait under the same signature, the job's `waiting` row and clock, and the
        job's folder, which its reason names, with the keys again as `retiring`
        (C-6.11). A job that ended or was cancelled meanwhile is not held, and not
        prepared either."""
        if job["kind"] == "turn":
            folder, absent = folders.present(folder)
            run_folder, run_absent = folders.present(run_folder) if run_folder else (None, None)

        def fences(read):
            if job["kind"] == "turn":
                fence, named = self._turn_fences(read, folder, absent, run_folder, run_absent)
                return ([(None, named, fence)] if fence else []) + dependencies.fences(read, needs)
            git_fences = (folders.retiring_folded(read, folder) if fold else
                          folders.retiring(read, folder, folded=absent is not None))
            run_fences = folders.retiring(read, run_folder) if run_folder and run_folder != folder else []
            fence = list(dict.fromkeys([*git_fences, *run_fences]))
            named = run_folder if run_fences else folder
            return ([(None, named, fence)] if fence else []) + dependencies.fences(read, needs)

        if not fences(self.store.query):
            return False
        with (self._capacity_wait_rollback(job["job_id"]),
              self.store.transaction("job.fenced", job_id=job["job_id"]) as tx):
            current = tx.execute("SELECT state, cancel_requested_at FROM jobs WHERE job_id=?",
                                 (job["job_id"],)).fetchone()
            if current is None or current[1] or current[0] not in ("queued", "waiting"):
                return True
            if self._task_held_at_write(tx, job, holds) is not None:
                return True                 # C-11.10 (R3-1): held since the door's look, so taken
            found = fences(lambda sql, params: tx.execute(sql, params).fetchall())
            if not found:
                return False                # let go since the read above: the job is looked at now
            fence = list(dict.fromkeys(key for _, _, keys in found for key in keys))
            role, named, _ = found[0]
            hold = {"reason": "lease-held", "leases": fence, "retiring": fence, "folder": named,
                    **({"needs": role} if role else {})}
            # A key it only needs free, as for the transaction's `blocked` (C-6.11): every
            # fence but an in-place writer's own target, a lease that writer takes.
            own = (folders.exclusive_key(write_target or self._write_target(job, job["workdir"]))
                   if job["kind"] != "turn" and job["sandbox"] == "workspace-write" and job["in_place"] else None)
            rechecks = self._capacity_wait(job["job_id"], "lease-held:" + ",".join(sorted(fence)), hold,
                                           blocked=[key for key in fence if key != own])
            next_check = after(scheduler.capacity_recheck_delay(rechecks))
            tx.execute("UPDATE jobs SET state='waiting',wait_reason='capacity',next_check_at=? WHERE job_id=?",
                       (next_check, job["job_id"]))
            held = frozenset((row[0], row[1]) for row in tx.execute(
                f"SELECT lease_key, holder FROM leases WHERE lease_key IN ({','.join('?' * len(fence))})",
                tuple(fence)).fetchall())
        waiter = (job["job_id"], models, lanes, frozenset(fence))
        waiters.setdefault(tier, []).append(waiter)
        if priority_waiters is not None:
            # C-6.16: an early hold keeps priority ahead across tiers too.
            priority_waiters.append(waiter)
        holds[job["job_id"]] = {**hold, "next_check_at": next_check}
        self._seen_held("turn" if job["kind"] == "turn" else "detached", held)
        return True

    def _seen_held(self, kind: str, held: frozenset[tuple[str, str]]) -> None:
        """C-6.10: leases a pass found held that its census, read when the pass
        began, may not have: retention's fence, taken after that read, that a job
        now waits for. Counted as seen, its release is capacity that came free, so
        the next pass of `kind` looks at the job at once rather than on its
        backed-off clock, as for an admission probe's lease."""
        if held:
            with self._admission_lock:
                self._leases_seen = {**self._leases_seen, kind: self._leases_seen.get(kind, frozenset()) | held}

    def _note_admission(self, tally: dict, holds: dict[str, dict]) -> None:
        """C-6.11: say so in `daemon.log` when jobs are pending and nothing is placed.

        `self._admission` is replaced whole at the end: `daemon.status` reads it
        from another thread and must never see half of an update.
        """
        mine = {job_id: hold for job_id, hold in holds.items()
                if hold["reason"] not in NOT_ADMISSIONS_TO_PLACE}
        reasons: dict[str, int] = {}
        for hold in mine.values():
            reasons[hold["reason"]] = reasons.get(hold["reason"], 0) + 1
        state = {**self._admission, "pending": len(mine), "reasons": reasons}
        now = time.monotonic()
        try:
            if tally["placed"] or not mine:
                if state["logged_at"] is not None:
                    self.log.info("admission: placing again after %d s idle" if tally["placed"] else
                                  "admission: nothing left pending after %d s idle", now - state["idle_since"])
                if tally["placed"]:
                    state["placed_at"] = utcnow()
                state.update(idle_since=None, idle_since_at=None, checked_at=None, logged_at=None)
                return
            if state["idle_since"] is None:
                state.update(idle_since=now, idle_since_at=utcnow())
            # The first look is a minute in; after that the fleet is looked at
            # every ten minutes, so a wait that was expected when it was logged is
            # a warning within ten minutes of becoming one, not within the hour.
            wait = ADMISSION_IDLE_LOG_S if state["checked_at"] is None else ADMISSION_IDLE_REPEAT_S
            if now - (state["checked_at"] or state["idle_since"]) < wait:
                return
            state["checked_at"] = now
            try:
                lanes = capacity.open_lanes(self._capacity_view(self._desktop_identity()), self.policy["caps"])
            except Exception as exc:                      # the line matters more than its lane count
                lanes = None
                self.log.debug("admission: open lanes unreadable: %s", type(exc).__name__)
            # Open lanes, nothing placed, and a job held for a reason that is not
            # ordinary queueing is the case worth a warning: either every lane
            # refuses it for the reason named here, or admission is wrong. With no
            # lane open, or a fleet at its cap, waiting is the expected answer.
            warn = bool(lanes) and not set(reasons) <= EXPECTED_HOLDS
            if (state["logged_at"] is not None and not warn
                    and now - state["logged_at"] < ADMISSION_IDLE_REPEAT_EXPECTED_S):
                return
            state["logged_at"] = now
            summary = ", ".join(f"{render.admission_reason(reason)} x{n}" for reason, n in
                                sorted(reasons.items(), key=lambda item: (-item[1], item[0])))
            self.log.log(logging.WARNING if warn else logging.INFO,
                         "admission: %d jobs pending, none placed for %d s; %s lanes open (%s); %s; first in line %s",
                         len(mine), now - state["idle_since"], "?" if lanes is None else len(lanes),
                         " ".join(lanes or ()) or "-", summary, next(iter(mine)))
        finally:
            self._admission = state

    def _capacity_change_news(self, kind: str) -> bool:
        """C-6.10: capacity changes that bring this pool's backed-off waits forward.

        Read once per pass, never by the control tick. A closure gone from the
        in-force set was released or expired; changing its scope, cause or end
        also retires its old condition. Each pool keeps its own last census.
        """
        # Capture before the snapshot: a condition added during this pass may
        # be seen by a later route, then released before the next census. The
        # revision still brings that wait forward when both sets look unchanged.
        with self._admission_pace_lock:
            revision = self._admission_capacity_revision
        with self.store.snapshot():
            closures = frozenset((row["closure_id"], row["lane_id"], row["scope"], row["until_at"], row["reason"])
                                 for row in self.store.list_closures(active_at=utcnow()))
            lanes = frozenset((row["lane_id"], row["enabled"], row["credential_epoch"], row["owner"],
                               row["desktop"], row["credential_ref"])
                              for row in self.store.lane_rows())
            # A fresh reading can lift a floor or remove a probe requirement
            # without changing the lane row, a lease or a closure.
            # As in _capacity_rows, keep the row: after a deletion SQLite
            # can reuse the same reading_id for a different observation.
            reading = (self.store.one("SELECT * FROM readings ORDER BY reading_id DESC LIMIT 1")
                       if kind == "detached" else None)
        current = (closures, lanes, self.policy_digest, revision, reading)
        with self._admission_lock:
            previous = self._capacity_changes_seen.get(kind)
            self._capacity_changes_seen = {**self._capacity_changes_seen, kind: current}
            retry = kind in self._capacity_change_retry
        if retry:
            return True
        return bool(previous and (previous[0] - closures or previous[1:] != current[1:]))

    def _admit_pass(self, holds: dict[str, dict], tally: dict, *, kind: str = "detached") -> None:
        """One pass over the queued jobs of one kind: `turn` or `detached` (C-26.9)."""
        if self.stopping.is_set():
            return
        output_identities: dict[str, str] = {}
        # C-6.9: the jobs of this pass that wait on an admission probe (C-11.4), in
        # its order; `_prepare_route` asks it whose turn a probe is. A turn never
        # carries a probe (C-26.9), so the turn pass, which runs beside this one,
        # keeps none and leaves the detached pass's alone.
        probe_line: list[tuple[str, str, frozenset[str] | None]] = []
        ramp_hold: dict | None = None
        workspace_skips = set(holds)  # Only finished workspace errors carry over on a repeat.
        if kind == "detached":
            self._push_preparation_offered = False
            workspace_skips.update(self._reap_push_workspaces(holds))
            disk_rows = self._disk_rows() if disk_settings(self.policy)["enabled"] else ()
            self._disk.begin_pass(self.policy, disk_rows, utcnow(), defer_recheck=True)
            self._save_disk_floor()
            ramp_config = self._begin_ramp_pass()
            self._recover_probes()
            self._probe_line = probe_line
        desktop_account = self._desktop_identity()
        if kind == "detached":
            self._desktop_in_use()
            self._record_desktop_use()
        queued = self.store.query("SELECT * FROM jobs WHERE state IN ('queued','waiting') AND cancel_requested_at IS NULL ORDER BY created_at,rowid")
        # What admission remembers of a job goes when the job is no longer queued,
        # whichever pass notices. Each dict is walked as a copy: the other kind's
        # pass writes its own jobs' entries meanwhile (`dict.copy` is one C call).
        pending = {job["job_id"] for job in queued}
        if kind == "detached":
            for job_id, future in list(self._push_workspaces.items()):
                if job_id not in pending and (future.done() or future.cancel()):
                    self._push_workspaces.pop(job_id, None)
                    self._push_workspace_store_errors.pop(job_id, None)
                    self._push_workspace_store_failures.pop(job_id, None)
                    self._push_workspace_store_first_failure.pop(job_id, None)
                    self.pushes.submit(self._run_worker, self._discard_cancelled_push_workspace, job_id)
        tables = (self._capacity_waits, self._capacity_news, self._route_deferrals, self._retry_verdicts, self._turn_check_errors,
                  self._pin_episodes, self._probe_misses, self._probe_backoffs)
        gone = {job_id for table in tables for job_id in table.copy() if job_id not in pending}
        if gone:
            # A job submitted after the read above, whose entry the other pass has
            # just written, is not gone: asked again, by id.
            marks = ",".join("?" * len(gone))
            gone -= {row["job_id"] for row in self.store.query(
                f"SELECT job_id FROM jobs WHERE job_id IN ({marks}) AND state IN ('queued','waiting') "
                "AND cancel_requested_at IS NULL", tuple(gone))}
        for table in tables:
            for job_id in gone:
                table.pop(job_id, None)
        if kind == "detached":
            self._pin_stale.intersection_update(pending)
        queued = [job_flags(job) for job in queued if self._in_pass(job, kind)]
        # C-6.10: a lease that was held at the last pass and is not now is capacity
        # that came free (an attempt ended, a job let go of its worktree or its
        # output path), so backed-off capacity waits are looked at on this pass
        # rather than up to 30 s later. Timer probes come and go every cycle and
        # free nothing a job was waiting for. A detached job's admission probe
        # (C-11.4) runs in the detached pass, beside the turn pass (C-26.9), and
        # holds its lane from every job while it runs: a turn held off that lane
        # waits for exactly that lease, so the turn pass counts it, and looks
        # again as soon as the probe ends rather than on its backed-off clock.
        probes = "holder NOT LIKE 'probe:timer:%'" if kind == "turn" else "holder NOT LIKE 'probe:%'"
        # C-11.10: an operator's task hold is a row here too, and no capacity: its
        # release frees nothing a capacity wait waits for (it wakes its own jobs).
        leases_now = frozenset((row["lease_key"], row["holder"]) for row in self.store.query(
            f"SELECT lease_key,holder FROM leases WHERE {probes} AND lease_key NOT GLOB 'bump:*' "
            "AND NOT (lease_key >= ? AND lease_key < ?) "
            "AND NOT (lease_key >= ? AND lease_key < ?)",
            (*LEASE_CENSUS_SKIPS, *SANDBOX_CENSUS_SKIPS)))
        quarantines_now = (frozenset(row["attempt_id"] for row in self.store.query(PROVIDER_QUARANTINES)
                                    if scheduler.uncontained_quarantine(row))
                           if scheduler.provider_caps_on(self.policy) else frozenset())
        with self._admission_lock:                  # the other pass replaces its own entry meanwhile
            freed = bool(self._leases_seen.get(kind, frozenset()) - leases_now
                         or self._provider_quarantines_seen.get(kind, frozenset()) - quarantines_now)
            self._leases_seen = {**self._leases_seen, kind: leases_now}
            self._provider_quarantines_seen = {**self._provider_quarantines_seen, kind: quarantines_now}
        freed = self._capacity_change_news(kind) or freed
        if kind == "detached" and self._take_answer_news():
            freed = True                            # C-6.14: a pilot answered; its lane is free
        cap = policy_cap(self.policy["caps"], "max_active_attempts")
        # C-6.9: who is waiting on each detached job, and C-6.13: how busy the
        # machine is, each read once for the pass. A turn is always `attended` and
        # never held by the guard, so the turn pass reads neither and stays cheap.
        liveness = self._liveness(queued) if kind == "detached" else None
        # A bump promotes queue order and launch QoS. Guard exemptions still
        # require the job to qualify in its own right under C-6.16.
        unbumped = dataclasses.replace(liveness, bumps={}) if liveness and liveness.bumps else liveness
        priority_jobs = self._priority_jobs(queued) if kind == "detached" else {}
        reading = self._machine_reading() if kind == "detached" else None
        if kind == "detached":
            reading = self._machine_guard.advance(self.policy, reading)
        # C-6.9: FIFO within a tier holds among jobs that compete for a model. An
        # older job that cannot be placed holds back the later jobs that could run
        # where it could, and nothing else: on 2026-09-20 an Opus review with no
        # admissible lane kept three Fable-pinned jobs queued for hours beside
        # eleven free Fable lanes.
        # Each waiter carries the leases it waits for (held by another, needed free,
        # or kept for an older job): a job never waits behind a waiter for a lease
        # the job itself holds. A waiter with any is waiting for a lease, not a slot,
        # so it holds no later job back; it only keeps the last slot (`kept`), and
        # its lease keeps its order through `lease_queue` (fenced-turn-precheck
        # review P3-4: with a turn cap, a turn waiting on retention's fence held
        # every competing later turn for the whole retirement, slots free).
        waiters: dict[str, list[tuple[str, frozenset[str] | None, frozenset[str] | None, frozenset[str]]]] = {}
        # C-6.16: a priority job waiting for a slot holds back later competing detached jobs
        # of every tier, as any waiter holds back its own tier's (review of PR
        # #147: a waiting hard-tier priority job let later standard and trivial
        # jobs take the slots it was waiting for).
        priority_waiters: list[tuple[str, frozenset[str] | None, frozenset[str] | None, frozenset[str]]] = []
        # A waiter may still demand another model in its chain. A later job
        # trying a model this waiter is steered away from is compared again
        # on its actual selection, before any reservation.
        steered_demands: dict[str, frozenset[str]] = {}

        def wait(tier, klass, waiter):
            waiters.setdefault(tier, []).append(waiter)
            if klass == "priority":
                priority_waiters.append(waiter)

        def older_waiters(tier):
            """The waiters a job of this queue may not pass, oldest first: every
            priority waiter, which the pass's order puts first, then its tier's."""
            own = waiters.get(tier, ())
            if not priority_waiters:              # a turn pass never has any: turns are `attended`
                return own
            first = {waiter[0] for waiter in priority_waiters}
            return [*priority_waiters, *(waiter for waiter in own if waiter[0] not in first)]

        # Index the lanes the older job considered. Only the one it would
        # select at reservation can be protected, even without a count cap.
        waiting_routes: dict[str, dict[str, tuple]] = {}

        def watch_route(decision, basis, *, evaluated=None, until=None):
            if kind != "detached":
                return
            # A rejudged refusal tells us which lanes to watch. The original
            # decision stays paired with its snapshot if the rows change back.
            entry = (None if klass == "priority" else tier, basis, evaluated or decision, until)
            for evaluation in decision.evaluations:
                considered = [*evaluation["candidates"], *(row["lane_id"] for row in evaluation["rejections"]
                                                            if "excluded" not in row["reasons"])]
                for identity in considered:
                    waiting_routes.setdefault(identity, {})[job["job_id"]] = entry

        def watch_probe(decision, basis, *, evaluated=None):
            backoff = self._probe_backoffs[job["job_id"]]
            until = min(backoff["hold"]["next_check_at"], _later(backoff["checked_at"], CAPACITY_RECHECK_CEILING_S))
            watch_route(decision, basis, evaluated=evaluated, until=until)

        def start_ahead(lane_id, task_holds_now, reservation):
            # In this transaction, equivalent ordinary refusals need
            # only one negative answer here. Never share a job's deadlines,
            # parent count, probe turn or successful selection with another.
            refused = set()
            for older, (own_tier, snapshot, waiting, until) in waiting_routes.get(lane_id, {}).items():
                if own_tier is not None and own_tier != tier:
                    continue
                demand = None
                route_job = snapshot["job"]
                if not until and not route_job.get("parent_job_id") and not route_job.get("capacity_steer"):
                    demand = tuple(route_job.get(field) for field in (
                        "kind", "task", "tier", "pinned_model", "pinned_lane", "exclusions", "allow_desktop",
                        "unmeasured_reserve_reason", "caller_family", "allow_same_family", "mcp_servers",
                        "needs_shell", "sandbox", "workdir_head", "in_place", "isolated_review"))
                    if demand in refused:
                        continue
                pending = self.store.one("SELECT * FROM jobs WHERE job_id=? AND state IN ('queued','waiting') "
                                         "AND cancel_requested_at IS NULL", (older,))
                if (not pending or pending["wait_reason"] not in ("capacity", "workspace")
                        or self._task_hold_for(pending, task_holds_now) is not None):
                    continue
                workspace_wait = pending["wait_reason"] == "workspace"
                if workspace_wait and (not until or until <= utcnow()):
                    continue
                try:
                    moved, _, current = self._route_stands({**snapshot, **reservation}, waiting)
                    if not moved:
                        if current.chosen_lane != lane_id:
                            if demand is not None and not current.chosen_lane:
                                refused.add(demand)
                            continue
                        if workspace_wait:
                            return older
                        if until and self._needs_probe(current, pending):
                            if until > utcnow():
                                return older
                            continue
                except (_RouteMoved, Unroutable):
                    continue  # Only the older job's own look handles its errors.
                # An invalid snapshot cannot establish a refusal either. The
                # bounded repeat refreshes the route outside the writer lock.
                self._capacity_news[older] = True
                tally["revisit"] = True
                self._wake_admission()
                return older
            return None

        def check_opening(job, routed_job, retry, extra_exclusions):
            """A route only. No workspace, probe, retry count or verdict write."""
            selected = (retry if retry and self._retry_waits_on_a_slot(retry, extra_exclusions, desktop_account)
                        else routed_job)
            check = {}
            candidate = self._route(selected, extra_exclusions=extra_exclusions,
                                    desktop=desktop_account, basis=check)
            candidate, check, _ = self._probe_choice(job, selected, extra_exclusions, desktop_account,
                                                      candidate, check, read_only=True)
            return candidate, check

        def keep_workspace_start(row):
            if kind != "detached" or row["wait_reason"] != "workspace" or not row["next_check_at"]:
                return
            # The event dates the deferral even across restart. A 40 s or
            # longer retry releases its start at 30 s, without retrying Git.
            event = self.store.one("SELECT ts FROM events WHERE job_id=? AND kind='job.workspace_deferred' "
                                   "ORDER BY event_id DESC LIMIT 1", (row["job_id"],))
            until = row["next_check_at"]
            if event:
                until = min(until, _later(event["ts"], CAPACITY_RECHECK_CEILING_S))
            elif until > after(CAPACITY_RECHECK_CEILING_S):
                return
            if until <= utcnow():
                return
            try:
                row = self._admission_model(row)        # C-11.11: the model the due look will use
                previous, exclusions, retry = self._retry_pin(row)
                candidate, check = check_opening(row, self._route_job(row, previous), retry, exclusions)
            except (Unroutable, AdapterError):
                return  # The due look owns the error and its retry count.
            watch_route(candidate, check, until=until)

        # C-6.9: job id -> its ancestors, for holds scoped to a family (`hold_scope`).
        ancestry: dict[str, frozenset[str]] = {job["job_id"]: frozenset() for job in queued
                                               if not job.get("parent_job_id")}
        # C-6.9, C-26.9: FIFO on a lease. A job held waiting for a lease (a writable
        # checkout, an output path, a conversation, a native session) queues for it
        # here, first in the pass's order, and no later job of this pass takes it:
        # without this, a lease released after the pass began went to whichever job
        # looked next, and with no count cap nothing else keeps a later job behind
        # an earlier one (review of 1b38d641 for turns; detached jobs lost C-6.9's
        # hold-back with their caps on 2026-09-27, so two writable jobs in one
        # checkout raced the same way).
        lease_queue: dict[str, str] = {}

        def queue_for(keys, job_id):
            # A lane slot is never queued for: each job takes the lowest free one.
            for key in keys:
                if not key.startswith("lane:"):
                    lease_queue.setdefault(key, job_id)
        roster = self._pin_roster()              # C-6.9: lane pins are compared by lane id (C-11.2)
        pin_views: list[dict] = []
        for_good_memo: dict = {}                 # C-11.8: `scheduler.unadmittable`'s, for this pass

        def pin_view() -> dict:
            """C-11.8: read once per pass, and only by a pass that needs it."""
            if not pin_views:
                pin_views.append(self._pin_view(desktop_account, refresh=kind == "detached"))
            return pin_views[0]
        # C-26.9: turns and detached jobs fill separate pools, so one being full
        # holds back only its own kind. Neither pool has a cap unless the policy
        # sets one (`conversations.max_active_turns`, `caps.max_active_attempts`):
        # an uncapped pool is never full.
        saturated: dict[str, bool] = {}
        turns_cap = turn_cap(self.policy.get("conversations"), "max_active_turns")
        # C-6.9, C-6.16, C-6.26: aging affects order alone. Holds and limits
        # below still use each job's actual class.
        # C-11.10: the operator's task holds, read once and again only after a hold
        # or release commits (the epoch is read first, so a commit after the read
        # is read at the next job).
        task_hold_read = [self._task_hold_epoch]
        task_hold_read.append(self._task_holds_now())

        def episodes_after_commits(epoch: int) -> None:
            """C-11.10, T6: once a hold or release has committed since the last mark, every
            open pin episode of this pass's jobs is read again from the store before the
            pass looks at its job (`_pin_stale`): the commit paused or gave back its grace there."""
            if kind == "detached" and epoch != self._pin_epoch:
                self._pin_epoch = epoch
                self._pin_stale.update(job["job_id"] for job in queued
                                       if self._pin_episodes.get(job["job_id"], {}).get("open"))
        episodes_after_commits(task_hold_read[0])
        now = utcnow()
        ordered = scheduler.ordered_jobs(self.policy, queued, liveness, ancestors=priority_jobs, now=now)
        default_tier = "standard" if "standard" in self.policy["tiers"] else self.policy["tiers"][0]
        # A waiter behind a protected start can also run as soon as that
        # protection ends, even when its own clock is still in the future.
        due_by_tier = {row["tier"] or default_tier: i for i, row in enumerate(ordered)
                       if not row["next_check_at"] or row["next_check_at"] <= now
                       or self._capacity_waits.get(row["job_id"], {}).get("hold", {}).get("start_lane")}
        last_due = max(due_by_tier.values(), default=-1)
        for index, job in enumerate(ordered):
            if self.stopping.is_set():
                return
            # Save news before any temporary guard can skip this waiter. Repeated
            # news coalesces; only ordinary expedited capacity waits retain it.
            known = self._capacity_waits.get(job["job_id"])
            if job["wait_reason"] == "capacity" and known and known["expedite"]:
                if freed:
                    self._capacity_news[job["job_id"]] = True
            else:
                self._capacity_news.pop(job["job_id"], None)
            tier = scheduler.waiter_class(job, job["tier"] or default_tier)
            klass = (scheduler.priority_class(job, liveness, policy=self.policy, jobs=priority_jobs)
                     if job["kind"] != "turn" else "attended")
            guard_class = (scheduler.priority_class(job, unbumped, policy=self.policy, jobs=priority_jobs)
                           if liveness and job["job_id"] in liveness.bumps else klass)
            if job["job_id"] in workspace_skips:
                # The reaper already decided this job. Only watch its start:
                # even a missing pin must not replace the error or its clock.
                keep_workspace_start(job)
                continue
            if task_hold_read[0] != self._task_hold_epoch:
                task_hold_read = [self._task_hold_epoch]
                task_hold_read.append(self._task_holds_now())
                episodes_after_commits(task_hold_read[0])
            # C-11.10: first, before any look: a detached job of a held task waits for the
            # hold, looked at no further, holding no one back (it registers as no waiter
            # and queues for no lease), unless a person must act on it first. A job a hold
            # kept waiting that no hold covers now is queued again and looked at here.
            task_hold = self._task_hold_for(job, task_hold_read[1])
            if task_hold is not None and job["wait_reason"] not in ("approval", "uncertain"):
                self._task_held(job, task_hold, holds)       # reads a stale episode again (T6)
                continue
            if job["job_id"] in self._pin_stale:
                # A release or a hold (the socket's thread) paused this job's pin grace or gave it
                # back in the store: its episode is read again before anything looks at it (T6).
                self._pin_stale.discard(job["job_id"])
                self._sync_pin_episode(job["job_id"])
            if job["wait_reason"] == "task-held":
                job = self._task_hold_ended(job, holds=holds)
                if job is None:
                    continue                    # C-11.10: held again since the door's read
            if job["wait_reason"] == "route" and job["next_check_at"] and job["next_check_at"] > utcnow():
                # C-6.12: not a capacity wait, so it holds nobody back (C-6.9) and
                # no released lease brings it forward. It says what it met.
                holds[job["job_id"]] = self._route_hold(job["job_id"], job["next_check_at"])
                continue
            if job["kind"] == "turn":
                # C-24.5, C-30.4: a turn job whose conversation became blocked after
                # it was created (the legacy import holds one while the daemon is
                # down) places nothing and holds nobody back until both blocks clear.
                try:
                    hold = self.conversations.admission_hold(job)
                    if hold and hold.get("error_type"):
                        # A turn manifest that cannot be read: held, and said once.
                        if self._turn_check_errors.get(job["job_id"]) != hold["error_type"]:
                            self.log.warning("admission: job %s held: %s", job["job_id"], hold.get("error"))
                        self._turn_check_errors[job["job_id"]] = hold["error_type"]
                    else:
                        self._turn_check_errors.pop(job["job_id"], None)
                except (sqlite3.Error, OSError):
                    raise                           # C-6.12: a store error is the pass's; C-5.10 retries it
                except Exception as exc:            # C-6.12: anything else is this job's, never the pass's
                    if self._turn_check_errors.get(job["job_id"]) != type(exc).__name__:
                        self.log.warning("admission: job %s: its conversation could not be checked: %s",
                                         job["job_id"], refusals.scrubbed_words(exc))
                    self._turn_check_errors[job["job_id"]] = type(exc).__name__
                    try:
                        manifest = self._read_json(self.root / "jobs" / job["job_id"] / "manifest.json")
                    except (OSError, ValueError):
                        manifest = None
                    turn = manifest.get("turn") if isinstance(manifest, dict) else None
                    # The turn's `state_reason` and `why` read the hold (C-25.7): its words are logged above.
                    hold = {"reason": "conversation-blocked",
                            "conversation_id": turn.get("conversation_id") if isinstance(turn, dict) else None,
                            "error_type": refusals.class_name(exc), "error": "its text is in daemon.log"}
                if hold:
                    holds[job["job_id"]] = hold
                    continue
            # A quarantined probe may still have live processes. Never fail
            # its job and release its leases while a person must resolve it.
            if job["wait_reason"] in ("approval", "uncertain"):
                holds[job["job_id"]] = {"reason": job["wait_reason"]}
                continue
            if job["wait_reason"] == "workspace" and job["next_check_at"] and job["next_check_at"] > utcnow():
                # C-6.8: neither a pin nor an all-lanes refusal can replace
                # the deferral before its retry. Keep the last error visible.
                self._capacity_waits.pop(job["job_id"], None)
                last = self._holds_by_kind[kind].get(job["job_id"], {})
                hold = {"reason": "workspace"}
                if last.get("reason") == "workspace" and "error_type" in last:
                    hold.update(last)
                if not saturated.get(kind):
                    hold["next_check_at"] = job["next_check_at"]
                holds[job["job_id"]] = hold
                keep_workspace_start(job)
                continue
            try:
                job = self._admission_model(job)
            except Unroutable as exc:
                self._unroutable(job, exc, holds)
                continue
            except AdapterError as exc:
                self._fail_queued(job, self._refused_job(job["job_id"], exc), rc=exc.code)
                continue
            if job["pinned_lane"]:
                # C-11.8: a job pinned to a lane that can never admit it is held here,
                # every pass, before it could wait behind or ahead of anyone (C-6.9):
                # it holds no other job back, its caller is told once, and it fails
                # once `admission.pin_grace_s` has passed with the lane still so.
                stuck = scheduler.pin_unadmittable(self.policy, pin_view(), job)
                if stuck:
                    self._stuck_pin(job, stuck, holds)
                    continue
                job = self._unstuck_pin(job, holds)
                if job is None:
                    continue                    # C-11.10: held since the door's look
            if (not job["pinned_lane"] and job["kind"] != "turn"
                    and self.store.one("SELECT 1 FROM attempts WHERE job_id=? LIMIT 1", (job["job_id"],))):
                # D-WALL1 leaves admission waits uncharged. A retry that no
                # candidate can ever take instead has C-11.8's durable grace.
                _, _, excluded = self._retry_lanes(job, self.store.list_attempts(job["job_id"]))
                try:
                    effective = {**job, "exclusions": self._merged_exclusions(job, tuple(excluded))} if excluded else job
                except Unroutable:
                    permanent = None  # C-6.12 still owns an unevaluable route.
                else:
                    permanent = scheduler.unadmittable(self.policy, pin_view(), effective,
                                                        memo=for_good_memo, permanent_only=True,
                                                        retry_exclusions=excluded)
                if permanent:
                    self._stuck_pin(job, {"lane_id": None, "reasons": permanent, "closures": [],
                                          "all_lanes": True}, holds)
                    continue
                job = self._unstuck_pin(job, holds)
                if job is None:
                    continue                    # C-11.10: held since the door's look
            due = not (job["next_check_at"] and job["next_check_at"] > utcnow())
            if job["kind"] != "turn":
                # C-6.13: at the door, before any git: a saturated machine holds the
                # detached jobs of the classes its guard names. Never a turn or
                # priority job. A due workspace retry is held too, before its git
                # (review of PR #72).
                busy = self._disk_hold(klass, job) or scheduler.machine_hold(self.policy, reading, guard_class)
                if not busy and job["kind"] != "turn" and ramp_config["enabled"]:
                    # Once full, ordinary placements stop for this whole pass.
                    # Otherwise an expiry between two jobs could let the later
                    # one pass the earlier job we just held (C-6.18's FIFO).
                    busy = (ramp_hold if guard_class != "priority" and ramp_hold
                            else self._ramp.hold(guard_class, utcnow()))
                    if busy:
                        ramp_hold = busy
                if busy:
                    holds[job["job_id"]] = busy
                    continue
            # C-4.5, C-6.9: while a transient retry is pinned to its last pair, the
            # job can run only there, and its demand is that one model on that lane.
            previous, extra_exclusions, retry = self._retry_pin(job)
            last_provider = _last_provider_attempt(previous)
            verdict = self._retry_verdicts.get(job["job_id"])
            let_go = bool(retry and verdict and verdict[0] == last_provider["attempt_id"] and not verdict[1]
                          and job["next_check_at"] and job["next_check_at"] > utcnow())
            # C-6.9, C-9.5: FIFO must see the same live steer as routing,
            # including when a backed-off waiter is not due for evaluation.
            routed_job = self._route_job(job, previous)
            models = scheduler.demand_models(self.policy, routed_job if let_go else retry or routed_job)
            if routed_job.get("capacity_steer"):
                original = scheduler.demand_models(self.policy, job)
                remaining = scheduler.demand_models(self.policy, routed_job)
                if original is not None and remaining is not None:
                    steered_demands[job["job_id"]] = original - remaining
            lanes = scheduler.demand_lanes(roster, job if let_go else retry or job, self.policy)
            pool = "turn" if job["kind"] == "turn" else "detached"
            pool_cap = turns_cap if pool == "turn" else cap
            # C-6.9's FIFO exists so a later job cannot take the slot an older one
            # waits for. It holds only in a pool with a count one job could take
            # from another (`scheduler.pool_capped`): with no cap (the default) no
            # job waits for a slot, and an older job that cannot be placed (its lane
            # closed, its checkout leased) would otherwise keep every later one
            # waiting while lanes were free. A lease keeps its FIFO below, capped or
            # not, and a job waiting for one holds no later job back (`ahead`).
            scope = scheduler.hold_scope(self.policy, job, roster=roster)
            # Keep the old fleet/lane/family scope separate from provider FIFO.
            # With provider caps enabled, narrow demand to the selected provider
            # before applying either competition rule.
            fifo_scope = scheduler.hold_scope(self.policy, job, roster=roster, include_providers=False)
            family = self._ancestors(job, ancestry) if fifo_scope == "family" else frozenset()
            defer_fifo = any(scheduler.provider_cap(self.policy, provider) is not None
                             for provider in self.policy.get("providers", {}))

            own_here: list[frozenset[str]] = []

            def own_leases():
                """The leases this job holds itself: a retry keeps its job-held ones."""
                if not own_here:
                    own_here.append(frozenset(row["lease_key"] for row in self.store.query(
                        "SELECT lease_key FROM leases WHERE holder=?", (job["job_id"],))))
                return own_here[0]

            def blocks(waiter):
                """Whether a waiter of this tier may keep a slot from this job: never
                one waiting for a lease this job holds, which moves only once this
                job has run (review of PR #72)."""
                return not (waiter[3] and waiter[3] & own_leases())

            def ahead(models, lanes, *, chosen=None):
                """The oldest waiter this job may not pass (C-6.9), or None: only one
                waiting for a slot. A waiter on a lease waits for no slot this job
                could take; its lease keeps its place in `lease_queue`, and the last
                slot is kept for it (`kept`). So this job is never held behind one
                waiting for a lease this job holds either, which moves only once this
                job has run (review of PR #72: a retrying resume and a newer one of
                the same native session, the newer ordered first by class, each
                waited for the other until `max_wall_s`)."""
                if fifo_scope is None:
                    return None

                def compared_models(waiter):
                    skipped = steered_demands.get(waiter[0], frozenset())
                    if skipped and models is not None and skipped & models:
                        # The later job may run on a model the waiter cannot use.
                        # Defer only this comparison until selection; if it selects
                        # the waiter's remaining model, FIFO still applies.
                        return frozenset({chosen}) if chosen else frozenset()
                    return models

                return next((waiter[0] for waiter in older_waiters(tier)
                             if not waiter[3]
                             and scheduler.competes(compared_models(waiter), waiter[1], lanes, waiter[2])
                             and (fifo_scope == "pool" or family & self._ancestors(waiter[0], ancestry))), None)

            def unadmittable_now(far_s=None):
                """C-11.8, C-6.12: the standing refusals that keep every lane from this job now (or
                None), and whether its route can be evaluated. The lanes its attempts excluded are
                merged in (C-4.5) as its route merges them: a lane re-enrolled since a `limited`
                attempt is excluded under its successor's id, which only `_retry_pin` knows (review
                of #201 r1). A merge that cannot be made (a stored exclusion that is not a name) is
                its route's problem, a `route` wait once it is looked at, which holds nobody: so such
                a job holds nobody meanwhile either (review of #201 r2). With `far_s` 0, every
                closure in force counts, however soon it ends (C-6.20)."""
                try:
                    effective = ({**job, "exclusions": self._merged_exclusions(job, extra_exclusions)}
                                 if extra_exclusions else job)
                except Unroutable:
                    return None, False
                return scheduler.unadmittable(self.policy, pin_view(), effective, memo=for_good_memo,
                                              far_s=far_s), True
            behind = None if defer_fifo else ahead(models, lanes)
            for_good = None
            if (behind and not saturated.get(pool) and job["wait_reason"] == "capacity"
                    and job["next_check_at"] and job["next_check_at"] > utcnow()):
                # C-6.9, C-6.12: a job held behind an older one while its capacity clock runs still
                # cannot be placed on this pass for want of a slot or a lane, so it still holds back
                # the later jobs of its tier that compete with it, with the demand it has while that
                # clock runs (its own once a look has let a retry's pin go), as it would were nothing
                # ahead of it (below). Before, it registered nothing here, and a younger job that
                # competes with it but not with the older one was placed past it. This adds holds
                # only while the clock runs: a job held here gets no look, so nothing starts it a new
                # clock, and once that clock is due it holds nobody unless a look finds it waiting
                # again (a let-go retry's due look evaluates its pair, which may let the pin go and
                # set the next clock, C-6.12). A lease wait still holds nobody (`ahead`; the lease's
                # queue keeps its place), nor does a job no lane can admit (C-11.8), which its hold
                # says (C-6.11), lease wait or not, nor one whose route cannot be evaluated (C-6.12).
                # As before this change, a job held here is not put in a probe's line: it carries no
                # probe on this pass.
                held = self._capacity_waits.get(job["job_id"])
                for_good, routable = unadmittable_now()
                if routable and not for_good and not (held and held["hold"].get("reason") == "lease-held"):
                    wait(tier, klass, (job["job_id"], models, lanes, frozenset()))
            if saturated.get(pool) or behind:
                holds[job["job_id"]] = ({"reason": job["wait_reason"]} if job["wait_reason"] in NOT_ADMISSIONS_TO_PLACE else
                                        {"reason": "fleet-full", "max_active_attempts": pool_cap} if saturated.get(pool) else
                                        {"reason": "behind-older-job", "behind": behind, "tier": tier,
                                         **({"for_good": for_good} if for_good else {})})
                older_hold = holds.get(behind, {})
                if older_hold.get("key", "").startswith("providers."):
                    holds[job["job_id"]].update({key: older_hold[key] for key in
                                                ("provider", "live", "max_active_attempts", "key")})
                continue
            known = self._capacity_waits.get(job["job_id"])
            if known and job["wait_reason"] != "capacity":
                # C-6.10: the wait is no longer a capacity wait. A workspace
                # deferral (C-6.8) took it over, and that clock counts retries: a
                # look brought forward by an unrelated lease would spend one, and
                # eight of them end the job.
                self._capacity_waits.pop(job["job_id"], None)
                known = None
            # C-6.9: what the job's last look left it waiting on, when that is a probe.
            probing = (known["hold"] if kind == "detached" and known and known["hold"].get("reason") == "probe-pending"
                       and known["hold"].get("model") else None)
            # Held for an older job's turn at a probe, and nobody ahead of it on
            # this pass still waits for that probe: its own turn has come, and it
            # is not left to its backed-off clock (C-6.10) to find that out.
            turn = (scheduler.probe_turn(probe_line, probing["lane"], probing["model"])
                    if probing and probing.get("behind") else None)
            turn_came = bool(probing and probing.get("behind") and turn is None)
            # C-6.9, C-6.10: a cached FIFO hold is valid only while its named
            # predecessor still waits for capacity in this pass. A job that
            # started (or ended, became unadmittable, or now waits for a lease)
            # holds nobody back. Recheck now; the current caps still apply.
            predecessor = (known["hold"].get("behind")
                           if known and known["hold"].get("reason") == "behind-older-job" else None)
            unblocked = predecessor is not None and not any(
                waiter[0] == predecessor and not waiter[3] for waiter in older_waiters(tier))
            start_lane = known["hold"].get("start_lane") if predecessor else None
            if start_lane:
                entry = waiting_routes.get(start_lane, {}).get(predecessor)
                unblocked = not (entry and entry[3] and entry[3] > utcnow()
                                 and entry[2].chosen_lane == start_lane)
            saved_news = self._capacity_news.pop(job["job_id"], False)
            hurried = bool((freed or saved_news) and known and known["expedite"]) or turn_came or unblocked
            # A release or answer can land after the pass census. Before
            # yielding to a due job, check whether the head can run now.
            # This is a route only: no workspace, probe or recheck spent on
            # unchanged capacity. A transient attempt's own retry is C-4.5.
            backoff = self._probe_backoffs.get(job["job_id"])
            own_probe = bool(backoff and backoff["hold"]["next_check_at"] > utcnow())
            competing = (index < last_due if klass == "priority" else
                         known and (known.get("lane_wait") or probing) and index < due_by_tier.get(tier, -1))
            if (kind == "detached" and not due and not hurried and job["wait_reason"] == "capacity"
                    and (known or not last_provider or last_provider["outcome_class"] != "transient")
                    and (competing or (klass == "priority" and not known)
                         # Another clock can become due after the census.
                         or (own_probe and (freed or index + 1 < len(ordered))))):
                try:
                    candidate, check = check_opening(job, routed_job, retry, extra_exclusions)
                    if candidate.chosen_lane:
                        hurried = not own_probe or not self._needs_probe(candidate, job)
                    if own_probe and not hurried:
                        watch_probe(candidate, check)
                    elif not candidate.chosen_lane:
                        watch_route(candidate, check)
                except Unroutable:
                    pass  # Keep the clock. Route errors are counted only at a look.
            if job["next_check_at"] and job["next_check_at"] > utcnow() and not hurried:
                # C-11.8: a job every lane refuses now for a reason no wait ends waits
                # for nothing another job could take, however its clock was set (a
                # transient retry's 60 s, or lanes that turned since its last look).
                # Asked only where a hold can follow (`hold_scope`), and once per
                # model and job shape per pass.
                lease_held = bool(known and known["hold"].get("reason") == "lease-held")
                asked = job["wait_reason"] == "capacity" and (scope is not None or lease_held)
                for_good, routable = unadmittable_now() if asked else (None, True)
                if job["wait_reason"] == "capacity" and routable and not for_good:
                    # C-6.9: a lease wait, those kept for an older job too, is no slot wait.
                    waiting_for = (frozenset([*(known["hold"].get("leases") or ()), *(known["hold"].get("queued") or ())])
                                   if lease_held else frozenset())
                    if not own_probe and not start_lane:
                        wait(tier, klass, (job["job_id"], models, lanes, waiting_for))
                    if probing:
                        probe_line.append((job["job_id"], probing["model"],
                                           self._probe_reach(roster, job, probing["model"], lanes, extra_exclusions)))
                if lease_held and routable and not for_good:
                    # C-6.9, C-11.8: nor does such a job keep a lease's place in its queue.
                    # Only the keys it takes: one it needs free but does not take (`blocked`,
                    # retention's fence above a writer's folder, say) is never queued for
                    # (C-6.11), on its clock as at its look (review of 5253faa2, P3).
                    blocked = set(known.get("blocked") or ())
                    queue_for([*(key for key in known["hold"].get("leases") or () if key not in blocked),
                               *(known["hold"].get("queued") or ())], job["job_id"])
                last = dict(known["hold"]) if known else {"reason": job["wait_reason"] or "waiting"}
                if turn and turn != last.get("behind"):
                    # C-6.11: whose turn it is now; the job it was held for has started or ended.
                    last["behind"] = turn
                    self._capacity_waits[job["job_id"]] = {**known, "hold": dict(last)}
                if asked:
                    last.pop("for_good", None)          # C-6.11: this pass's answer, not the last look's
                holds[job["job_id"]] = {**last, **({"for_good": for_good} if for_good else {}),
                                        "next_check_at": job["next_check_at"]}
                continue
            if self.store.one("SELECT 1 FROM attempts WHERE job_id=? AND state IN ('reserved','starting','running','finalizing','quarantined')", (job["job_id"],)):
                holds[job["job_id"]] = {"reason": "attempt-live"}
                continue
            if (kind == "detached" and not previous and job["sandbox"] == "workspace-write"
                    and not job["in_place"] and not job.get("worktree") and job.get("push_branch") is None):
                # C-6.20: a job no attempt has used, which every lane refuses now for a reason no
                # slot ends (a hold, a provider limit, a lost login: any closure in force counts,
                # however soon it ends), could only wait in the tree a look would cut for it. So no
                # tree is cut and no git runs, and one an earlier look cut goes back
                # (`_sweep_unrun_worktrees`, `unprepared`). It waits on its capacity clock (C-6.10)
                # with no decision, as a job held before its look does, holds back whom it held
                # back before (C-6.9), and its due look asks again.
                refused = unadmittable_now(far_s=0)[0]          # None too for a route not evaluated
                if refused:
                    for_good = unadmittable_now()[0]
                    try:
                        # Standing refusals omit reading/slot reasons. Judge the
                        # whole verdict before granting the event-only ceiling,
                        # and retain every known reset without preparing a tree.
                        check = {}
                        waiting_decision = self._route(routed_job, extra_exclusions=extra_exclusions,
                                                       desktop=desktop_account, basis=check)
                    except Unroutable as exc:
                        self._unroutable(job, exc, holds)
                        continue
                if self.stopping.is_set():
                    return
                if refused and not waiting_decision.chosen_lane:
                    # C-6.12: a completed evaluation ends the run of route errors.
                    self._route_deferrals.pop(job["job_id"], None)
                    hold = {"reason": scheduler.refusal_label(refused), "refused_now": refused, "unprepared": True,
                            **({"for_good": for_good} if for_good else {})}
                    # No lane would take it: C-23.16's demand, as the look it skipped would have found.
                    rechecks = self._capacity_wait(job["job_id"], "unprepared:" + scheduler.verdict_signature(waiting_decision), hold,
                                                   lane_wait=True, look=waiting_decision)
                    next_check = scheduler.waiting_metadata(
                        waiting_decision, rechecks=rechecks,
                        ceiling_s=scheduler.capacity_recheck_ceiling(waiting_decision),
                        capacity_steer=routed_job.get("capacity_steer"))["next_check_at"]
                    with self.store.transaction("job.unprepared_wait", job_id=job["job_id"]) as tx:
                        taken = self._task_held_at_write(tx, job, holds)            # C-11.10 (R3-1)
                        if taken is None:
                            tx.execute("UPDATE jobs SET state='waiting',wait_reason='capacity',next_check_at=? "
                                       "WHERE job_id=? AND state IN ('queued','waiting') "
                                       "AND cancel_requested_at IS NULL", (next_check, job["job_id"]))
                    if taken is not None:
                        continue
                    watch_route(waiting_decision, check)
                    if not for_good:
                        wait(tier, klass, (job["job_id"], models, lanes, frozenset()))
                    holds[job["job_id"]] = {**hold, "next_check_at": next_check}
                    continue
            # C-6.20: the path is known without Git. Only a fresh, absent tree is
            # deferred; an existing tree and every retry keep their old behavior.
            # The route's own snapshot, rather than the pass's cached pin view,
            # decides whether a tree may be cut, including after a mid-pass hold.
            fresh_workspace = (not previous and _unrun_scope(job)
                               and not os.path.lexists(self.root / "worktrees" / job["job_id"]))
            deferred_workspace = fresh_workspace
            needs = self._needs(job)
            run_folder = folders.canonical(job.get("worktree") or job["workdir"]) if job["kind"] == "turn" else None
            detached_answers = {}                  # filesystem answers for this admission look only
            try:
                try:
                    # C-6.5, C-8.4: submit could not spell this job's folder in full (`unspelled`),
                    # so what it recorded may be below its checkout's top, or not the top its
                    # `core.worktree` names: found again as submit finds it, once, for the look
                    # below and for the reserving transaction alike (`_rediscovered`), then
                    # spelled below like any other.
                    derived = self._rediscovered(job)
                except (OSError, subprocess.SubprocessError, SalvageError):
                    # C-6.8's, as a workspace that cannot be prepared is. Failure to
                    # rediscover does not prove the recorded/current folders are clear:
                    # turns and detached jobs still wait on their retirement fences.
                    if job["kind"] == "turn" and self._fence_hold(job, self._recorded_folder(job), holds, waiters,
                                                                  tier, models, lanes, run_folder, needs=needs):
                        continue
                    if job["kind"] != "turn":
                        job_folders = self._detached_folders(job, checked=detached_answers)
                        fallback_folder, fallback_absent = None, None
                        if job["in_place"] and job["sandbox"] == "workspace-write":
                            fallback_name = self._recorded_folder(job)
                            fallback_folder, fallback_absent = (detached_answers.get(fallback_name)
                                                                or folders.present(fallback_name))
                        if fallback_folder and self._fence_hold(
                                job, fallback_folder, holds, waiters, tier, models, lanes,
                                absent=fallback_absent, write_target=fallback_folder,
                                priority_waiters=priority_waiters if klass == "priority" else None, needs=needs):
                            continue
                        if any(self._fence_hold(
                                job, folder, holds, waiters, tier, models, lanes, fold=fold,
                                absent=source_absent, write_target=fallback_folder,
                                priority_waiters=priority_waiters if klass == "priority" else None, needs=needs)
                               for folder, fold, source_absent in job_folders):
                            continue
                    raise
                # `_turn_folder`, from the one answer above.
                if job["kind"] == "turn" and self._fence_hold(job, derived or self._recorded_folder(job), holds,
                                                              waiters, tier, models, lanes, run_folder, needs=needs):
                    # C-8.4: retention is retiring the tree the turn's folder is in; no
                    # workspace is prepared for a turn that cannot start, and no git runs
                    # there but `_rediscovered`'s read (the transaction below still reads
                    # the fence, and decides).
                    continue
                # An in-place detached writer's row subject may be an external
                # Git top rediscovered above, or an absent alias of a quarantined
                # tree. Spell it once, off the store lock, and carry both answers
                # to the early look and reservation. Source/legacy folds stay separate.
                row_folder, row_absent = None, None
                if job["kind"] != "turn" and job["in_place"] and job["sandbox"] == "workspace-write":
                    row_name = derived or self._write_target(job, job["workdir"])
                    row_folder, row_absent = folders.present(row_name)
                    detached_answers[row_name] = (row_folder, row_absent)
                    detached_answers[row_folder] = (row_folder, row_absent)
                job_folders = self._detached_folders(job, checked=detached_answers) if job["kind"] != "turn" else []
                if row_folder and self._fence_hold(
                        job, row_folder, holds, waiters, tier, models, lanes,
                        absent=row_absent, write_target=row_folder,
                        priority_waiters=priority_waiters if klass == "priority" else None, needs=needs):
                    continue
                if any(self._fence_hold(job, folder, holds, waiters, tier, models, lanes, fold=fold,
                                        absent=source_absent, write_target=row_folder,
                                        priority_waiters=priority_waiters if klass == "priority" else None, needs=needs)
                       for folder, fold, source_absent in job_folders):
                    # C-8.4: retention is retiring the tree the job's folder is in, so no
                    # git runs there for a job that cannot start: not its start snapshot,
                    # nor the `git worktree add` that would register a writer's worktree
                    # inside that tree, in a repository nested there (N4). The transaction
                    # below still reads the fence, and decides.
                    continue
                baseline_at = utcnow_ms()           # C-26.14: before the start snapshot
                if not self._push_workspace_ready(job):
                    holds[job["job_id"]] = {"reason": "workspace", "preparing": True}
                    continue
                if (job.get("push_branch") is not None and job["sandbox"] == "workspace-write"
                        and not job["in_place"]):
                    prepared = job.get("worktree") or str(self.root / "worktrees" / job["job_id"])
                    if not Path(prepared).is_dir():
                        raise AdapterError("host push workspace disappeared after preparation", code=7,
                                           fix="resubmit the job to rebuild its checkout", reason="push-workspace-gone")
                    # Readiness may race cancellation or removal. This local
                    # ownership snapshot keeps _workspace's direct-call fallback
                    # out of admission even if the directory disappears now.
                    job = {**job, "worktree": prepared}
                if deferred_workspace:
                    workspace = str(self.root / "worktrees" / job["job_id"])
                    head, baseline, skipped, pinned = None, None, [], None
                else:
                    workspace, head, baseline, skipped = self._workspace(job)
                    pinned = self._pin_baseline(job, previous, workspace, head, baseline, skipped)
                native_session = job["caller_session"] if job["kind"] == "revive" else job.get("native_session_id")
                if native_session and job["kind"] in ("resume", "revive"):
                    # C-26.13: the session became a conversation's after this job
                    # was submitted (a person opened it in the app). Refused, not
                    # held: waiting on the `native:` lease would only take turns
                    # with the conversation.
                    self._refuse_conversation_session(native_session, job["kind"])
            except AdapterError as exc:
                self._fail_queued(job, self._refused_job(job["job_id"], exc), rc=exc.code)
                continue
            except (OSError, subprocess.SubprocessError, SalvageError) as exc:
                if self._workspace_failed(job, exc, holds):
                    continue                                        # C-11.10: held since the door's look
                self._capacity_waits.pop(job["job_id"], None)      # C-6.10: the wait is C-6.8's now
                holds[job["job_id"]] = {"reason": "workspace", **self._hold_error(exc)}
                keep_workspace_start(self._job(job["job_id"]))
                continue
            write_target = self._write_target(job, workspace) if job["sandbox"] == "workspace-write" else None
            # C-8.4: a read-only turn's Git hold, which may differ from its cwd.
            read_folder = (self._submitted(job["job_id"]).get("folder") or workspace
                           if job["kind"] == "turn" and write_target is None else None)
            if derived is not None and read_folder:
                read_folder = derived
            elif derived is not None and write_target:
                write_target = derived
            # C-8.4, C-24.5, C-6.5: the folder a row will name (a turn's, or an in-place
            # writer's `worktree:`), spelled off the store lock. Detached in-place
            # writers reuse the spelling/absence answer from their early look. Submit spelled
            # it, but a name it could not look up kept the case it was given: a native
            # session's cwd typed `…/jOB/vendor/lib`, spelled while retention had the tree
            # `Job` in quarantine, keyed the row on `jOB`, which no check on the tree
            # matched once the turn's job had ended (review of 8a112986, finding 1). A
            # folder spelled in full here is the one spelling of a folder that is there;
            # one that is not reserves no row (`absent`, below).
            named, absent = read_folder or (write_target if job["kind"] == "turn" or job["in_place"] else None), None
            if named:
                spelled, absent = ((row_folder, row_absent) if row_folder is not None
                                   else folders.present(named))
                named = spelled
                if read_folder:
                    read_folder = spelled
                else:
                    write_target = spelled
            git_absent = absent
            # The provider's cwd may differ from Git's hold (core.worktree).
            # Require that extra reader row's folder to be present too.
            # Detached jobs keep the resolved cwd through launch and quarantine;
            # turns also require every name of their extra reader row to be present.
            run_folder, run_absent = (folders.present(workspace) if job["kind"] == "turn"
                                      else (folders.canonical(workspace), None))
            if job["kind"] != "turn" and (job["in_place"] or job["sandbox"] == "read-only"):
                refreshed = self._detached_folders(job, run_folder=run_folder, checked=detached_answers)
                job_folders.extend(each for each in refreshed if each not in job_folders)
            if absent is None and run_absent is not None:
                named, absent = run_folder, run_absent
            if absent is None and not deferred_workspace:
                self._workspace_deferrals.pop(job["job_id"], None)
            if job["wait_reason"] == "workspace" and absent is None and not deferred_workspace:
                # The workspace is ready; what the job waits for next is not it.
                with self.store.transaction("job.workspace_ready", job_id=job["job_id"]) as tx:
                    tx.execute("UPDATE jobs SET state='queued',wait_reason=NULL,next_check_at=NULL "
                               "WHERE job_id=? AND state='waiting' AND wait_reason='workspace'", (job["job_id"],))
                job = {**job, "state": "queued", "wait_reason": None, "next_check_at": None}
            # Keep the steers read for FIFO above, with the job's current workspace
            # fields. Each evaluation checks their expiry against its own clock.
            decision_job = {**job, "capacity_steer": routed_job.get("capacity_steer", {})}
            turn_block = None
            if job["kind"] == "turn":
                turn_block = (self._read_json(self.root / "jobs" / job["job_id"] / "manifest.json") or {}).get("turn") or {}
                if turn_block.get("affinity_lane"):
                    decision_job = {**job, "affinity_lane": turn_block["affinity_lane"]}   # C-26.2
            if retry:
                retry = {**job, "pinned_lane": retry["pinned_lane"], "pinned_model": retry["pinned_model"]}
                kept = self._retry_waits_on_a_slot(retry, extra_exclusions, desktop_account)
                self._retry_verdicts[job["job_id"]] = (last_provider["attempt_id"], kept)
                if kept:
                    decision_job = retry
                    models = scheduler.demand_models(self.policy, retry)
                    lanes = scheduler.demand_lanes(roster, retry, self.policy)
                else:
                    # C-4.5 "then next candidate": the pair's lane refuses it for
                    # something a slot will not end, so the job routes as submitted,
                    # and as submitted it keeps C-6.9's place behind older jobs.
                    models = scheduler.demand_models(self.policy, decision_job)
                    lanes = scheduler.demand_lanes(roster, job, self.policy)
                    behind = None if defer_fifo else ahead(models, lanes)
                    # C-6.12: exclusions that cannot be merged are its route's problem, so such a
                    # job is not held here: the route's preparation below settles it as a `route`
                    # wait, which holds nobody (review of #201 r2).
                    for_good, routable = unadmittable_now() if behind else (None, True)
                    if behind and routable:
                        # C-6.10: held after a look, so on a clock like every other
                        # such hold; until it is due the job is held at the top of
                        # the pass with its own demand, with no git and no scoring.
                        # C-6.12: its demand is its own on this pass and while that clock runs, "so it
                        # neither passes an older job it competes with nor is passed by a younger one":
                        # a waiter with that demand now, as on the passes before its clock is due
                        # (above), unless no lane can admit it as submitted (C-11.8).
                        hold = {"reason": "behind-older-job", "behind": behind, "tier": tier,
                                **({"for_good": for_good} if for_good else {})}
                        rechecks = self._capacity_wait(job["job_id"], f"retry-let-go:behind:{behind}", hold)
                        next_check = after(scheduler.capacity_recheck_delay(rechecks))
                        with self.store.transaction("job.retry_let_go", job_id=job["job_id"]) as tx:
                            taken = self._task_held_at_write(tx, job, holds)        # C-11.10 (R3-1)
                            if taken is None:
                                tx.execute("UPDATE jobs SET state='waiting',wait_reason='capacity',next_check_at=? "
                                           "WHERE job_id=? AND state IN ('queued','waiting') "
                                           "AND cancel_requested_at IS NULL", (next_check, job["job_id"]))
                        if taken is not None:
                            continue
                        if not for_good:
                            wait(tier, klass, (job["job_id"], models, lanes, frozenset()))
                        holds[job["job_id"]] = {**hold, "next_check_at": next_check}
                        continue
            try:
                if extra_exclusions:
                    # C-6.12: checked where the route is prepared, so a failure here counts
                    # toward the deferral backoff instead of following a reset of it.
                    self._merged_exclusions(job, extra_exclusions)
                if self.stopping.is_set():
                    return
                approved, desktop_account = self._prepare_route(job, decision_job, extra_exclusions)
            except Unroutable as exc:
                self._early_routes.pop(job["job_id"], None)
                if self.stopping.is_set():
                    return
                self._unroutable(job, exc, holds)
                continue
            finally:
                probe_note = self._probe_notes.pop(job["job_id"], None)
            early = self._early_routes.pop(job["job_id"], None)
            if self.stopping.is_set():
                return
            # C-6.12: this pass could evaluate the route, so the next failure starts the count again.
            self._route_deferrals.pop(job["job_id"], None)
            if approved is None:
                current = self._job(job["job_id"])
                if current["state"] in TERMINAL or current["cancel_requested_at"]:
                    continue
                if current["wait_reason"] in ("approval", "uncertain"):
                    # C-4.1, C-6.11: preparing the route quarantined its probe, so the job now
                    # waits on a person. It holds back nobody and says so on this pass too.
                    holds[job["job_id"]] = {"reason": current["wait_reason"]}
                    continue
                if current["wait_reason"] == "task-held":
                    # C-11.10 (R3-1): the probe's answer found the task held, and its transaction
                    # took the job (`_prepare_route`'s `job.probe_waiting`).
                    held_now = self._task_hold_for(current, self._task_holds_now())
                    holds[job["job_id"]] = task_holds.wait_hold(held_now) if held_now else {"reason": "task-held"}
                    continue
                # C-6.11: which probe, and whose turn it is when it is not this job's.
                hold = {"reason": "probe-pending", **(probe_note or {})}
                # A probe that ran set the job's clock itself (C-6.10), which is due
                # at once when the probe used the whole of it.
                clocked = "next_check_at" in hold or (current["next_check_at"] and current["next_check_at"] > utcnow())
                if not clocked:
                    # C-6.10: the route could not be prepared and nothing set a
                    # clock (the probe's slot is held, the lane changed hands, an
                    # older job has the turn at the probe). The job would otherwise
                    # be prepared, and a probe directory made, on every 50 ms tick
                    # for as long as that lasts.
                    behind = hold.get("behind")
                    rechecks = self._capacity_wait(job["job_id"], f"probe-pending:{behind}" if behind else "probe-pending",
                                                   hold)
                    next_check = after(scheduler.capacity_recheck_delay(rechecks))
                    with self.store.transaction("job.probe_deferred", job_id=job["job_id"],
                                                data={"behind": behind} if behind else None) as tx:
                        taken = self._task_held_at_write(tx, job, holds)            # C-11.10 (R3-1)
                        if taken is None:
                            tx.execute("UPDATE jobs SET state='waiting',wait_reason='capacity',next_check_at=? "
                                       "WHERE job_id=? AND state IN ('queued','waiting') "
                                       "AND cancel_requested_at IS NULL", (next_check, job["job_id"]))
                    if taken is not None:
                        continue
                    hold["next_check_at"] = next_check
                elif "next_check_at" not in hold:
                    # No probe set it: the clock the job carried here, which a
                    # look brought forward may have from an event-only verdict.
                    taken, hold["next_check_at"] = self._clip_carried_clock(
                        job, current["next_check_at"], holds, "probe-pending")
                    if taken:
                        continue
                    self._refresh_hold(job["job_id"], hold)
                if probe_note and "next_check_at" in probe_note:
                    if early is not None:
                        watch_probe(*early)
                else:
                    wait(tier, klass, (job["job_id"], models, lanes, frozenset()))
                holds[job["job_id"]] = hold
                if kind == "detached" and hold.get("model"):
                    # C-6.9: it waits on this probe, so it carries the next one (a job
                    # whose probe was quarantined waits on an operator and left above).
                    probe_line.append((job["job_id"], hold["model"],
                                       self._probe_reach(roster, job, hold["model"], lanes, extra_exclusions)))
                continue
            # C-6.3, C-3.7: the route is evaluated off the store lock, on rows read
            # in one snapshot (`_capacity_rows`): `_prepare_route`'s evaluation is
            # the one reserved on. The reserving transaction never evaluates a
            # route. It checks the decision against the rows it reads, a few by
            # index (`_route_stands`), at its own clock: the lanes the decision
            # looks at whose rows changed, or whose own clock reached its horizon
            # (a reading aged out, a closure ended), are judged again, and every
            # lane of the walk when a fleet or parent cap began or ended. It goes
            # on with exactly the decision an evaluation of those rows would make
            # at that clock, the same lane or another. Only a pin that names
            # another lane now (or an evaluation that would raise) rolls it back;
            # the route is evaluated again, off the lock, and checked again, up
            # to ROUTE_TRIES times in this pass. A clock on a lane the job could
            # never take (another provider's, one its pin does not name) is never
            # looked at: sixty Claude lanes' staggered readings refused every
            # check of a Codex job for as long as they were refreshed (review of
            # d04b8b3), and a cap that flipped between each evaluation and its
            # check refused them as long as it flipped (review of 5d14f98). Evaluating a whole capacity
            # view inside this transaction held the store lock for 13.5 s with the
            # daemon held to 5% of a core, and for 7.7 to 12.6 s on 2026-09-26
            # (load 110-170), when some commit landed between the two evaluations
            # nearly every time.
            if early is None:
                # Nothing handed over (a `_prepare_route` that stops early): evaluate here, off the lock.
                basis = {}
                try:
                    early = (self._route(decision_job, extra_exclusions=extra_exclusions, desktop=desktop_account,
                                         basis=basis), basis)
                except Unroutable as exc:
                    self._unroutable(job, exc, holds)
                    continue
            decision, basis = early
            # C-11.4: the lanes `_probe_choice` left out stay out if the route is evaluated again,
            # and what it chose is what the reservation may take.
            rotation = tuple(basis.get("rotation", ()))
            route_exclusions = (*extra_exclusions, *rotation)
            rotated = (decision.chosen_lane, decision.chosen_model)
            status, route, last, probed = "moved", {"failed": False}, None, frozenset()
            tries = 0
            while tries < ROUTE_TRIES:
                tries += 1
                # C-10.3: refreshed off the lock, at most `REGISTRY_READ_TTL_S` old; the
                # check inside reads the answer without touching the registry. A
                # change it places by is recorded (review of PR #72).
                self._desktop_in_use()
                self._record_desktop_use()
                output_claim = (resource_leases.OutputClaim.prepare(self.store.query, job["out_path"],
                                                                    identities=output_identities)
                                if job["out_path"] else None)
                evaluated_decision = decision
                if self.stopping.is_set():
                    return
                try:
                    # C-6.12: outside the transaction, so a route that fails here rolls it back first.
                    # C-3.8: named for what it does. It opens as the wait; the reservation
                    # renames it where the attempt row goes in.
                    with self._isolated_route(job, holds) as route, \
                            self.store.transaction(ADMISSION_EVENT, job_id=job["job_id"],
                                                   commit_guard=self._reservation_commit) as tx:
                        if self.stopping.is_set():
                            return
                        read = lambda sql, params: tx.execute(sql, params).fetchall()   # noqa: E731
                        job = self._job(job["job_id"])
                        # C-3.8: what a wait compares with to learn whether it changed anything
                        # besides the job's clock (`job["exclusions"]` is replaced below).
                        opened = (job["state"], job["wait_reason"], job["exclusions"])
                        if job["cancel_requested_at"] or job["state"] in TERMINAL:
                            status = "gone"
                            break
                        if native_session and job["kind"] in ("resume", "revive"):
                            # C-26.13: public open may have bound it during route
                            # preparation, after the early ownership check.
                            try:
                                self._refuse_conversation_session(native_session, job["kind"])
                            except AdapterError as exc:
                                self._fail_queued(job, self._refused_job(job["job_id"], exc), rc=exc.code)
                                # C-3.8: its nested `job.failed` names what happened; this one adds nothing.
                                self.store.audit_as(None)
                                status = "settled"
                                break
                        if tx.execute("SELECT 1 FROM attempts WHERE job_id=? AND state IN "
                                      "('reserved','starting','running','finalizing','quarantined')",
                                      (job["job_id"],)).fetchone():
                            # Checked again here: one job, one attempt at a time, whichever pass got there.
                            holds[job["job_id"]] = {"reason": "attempt-live"}
                            status = "held"
                            break
                        task_holds_now = self._task_holds_now(read)
                        task_hold = self._task_hold_for(job, task_holds_now)
                        if task_hold is not None:
                            # C-11.10, C-6.3: read again at this transaction's clock, so a hold
                            # committed after the door's read still stops the reservation.
                            self._task_held(job, task_hold, holds, tx=tx)
                            status = "held"
                            break
                        # Share only the rows locked by this transaction. Each
                        # check ages its readings at the instant it runs.
                        reservation = {"reservation_reads": {}} if waiting_routes else {}
                        why, judged, standing = self._route_stands({**basis, **reservation} if reservation else basis,
                                                                   decision)
                        if self.stopping.is_set():
                            return
                        if why is not None:
                            raise _RouteMoved(why, judged)
                        # The decision as an evaluation now makes it, from the lanes
                        # whose rows changed: the same lane, or the one that now
                        # ranks first; a wait recorded on it is clocked by now's
                        # verdict (C-6.10).
                        same = (standing.chosen_lane, standing.chosen_model) == (decision.chosen_lane,
                                                                                decision.chosen_model)
                        decision = standing
                        self._count_route(**{"reused" if same else "rechosen": 1}, rejudged=judged)
                        if rotation and (scheduler.promoted_past(decision, rotated[1]) if decision.chosen_lane
                                         else scheduler.left_out_only(decision, rotation)):
                            # C-11.4: the lane `_probe_choice` chose stopped taking the job
                            # between its probe and this reservation, and with the lanes it
                            # left out still out the chain would walk on past its model (an
                            # earlier model is no promotion: review of #153 r2, P3-A), or a lane
                            # it left out is all that would take the job (review of #154). Rotation
                            # never promotes a job, nor refuses it a lane it left out: the
                            # job waits on C-6.10's clock and looks again. A verdict that
                            # holds whatever was left out (a full fleet) goes on as any does.
                            wait(tier, klass, (job["job_id"], models, lanes, frozenset()))
                            hold = {"reason": "probe-pending", "lane": rotated[0], "model": rotated[1]}
                            if kind == "detached":                                              # C-6.9
                                probe_line.append((job["job_id"], rotated[1], self._probe_reach(
                                    roster, job, rotated[1], lanes, extra_exclusions)))
                            rechecks = self._capacity_wait(job["job_id"], "probe-pending", hold)
                            next_check = after(scheduler.capacity_recheck_delay(rechecks))
                            tx.execute("UPDATE jobs SET state='waiting',wait_reason='capacity',next_check_at=? WHERE job_id=?",
                                       (next_check, job["job_id"]))
                            self._audit_wait(opened, job, rechecks, hold, next_check)            # C-3.8
                            holds[job["job_id"]] = {**hold, "next_check_at": next_check}
                            status = "held"
                            break
                        if extra_exclusions:
                            job["exclusions"] = self._merged_exclusions(job, extra_exclusions)
                            tx.execute("UPDATE jobs SET exclusions=? WHERE job_id=?", (job["exclusions"], job["job_id"]))
                        needs_probe = self._needs_probe(decision, job)
                        live = tx.execute("SELECT count(*) FROM attempts a JOIN jobs j USING(job_id) "
                                          "WHERE a.state IN ('reserved','starting','running','finalizing') "
                                          "AND (j.kind = 'turn') = ?", (pool == "turn",)).fetchone()[0]
                        saturated[pool] = pool_cap is not None and live >= pool_cap
                        # A job that passes an older waiting job of its tier leaves one
                        # active slot free, so the older job can start the moment its
                        # capacity appears instead of waiting out the jobs that passed it:
                        # its lane, or a lease it waits for (which holds no job back,
                        # `ahead`). An uncapped pool (C-26.9) has no last slot to keep.
                        kept = [waiter for waiter in older_waiters(tier) if blocks(waiter)]
                        limit = None if pool_cap is None else pool_cap - 1 if kept else pool_cap
                        at_limit = limit is not None and live >= limit
                        provider_hold = None
                        provider_at_limit = False
                        provider_kept = []
                        provider_behind = None
                        fifo_behind = None
                        provider = None
                        if decision.chosen_lane:
                            provider = self.policy["models"][decision.chosen_model]["provider"]
                        elif defer_fifo:
                            # A rejected single-provider route still has that one
                            # provider's FIFO. A mixed route with no selection has
                            # no provider peer to wait behind yet.
                            possible = scheduler.demand_providers(self.policy, models, lanes, roster)
                            if len(possible) == 1:
                                provider = next(iter(possible))
                        if provider is not None:
                            if defer_fifo:
                                selected_models = (frozenset(name for name in models
                                                   if self.policy["models"][name]["provider"] == provider)
                                                   if models is not None else frozenset(
                                                       name for name, model in self.policy["models"].items()
                                                       if model["provider"] == provider))
                                fifo_behind = ahead(selected_models, lanes, chosen=decision.chosen_model)
                            elif steered_demands:
                                fifo_behind = ahead(models, lanes, chosen=decision.chosen_model)
                            provider_limit = scheduler.provider_cap(self.policy, provider)
                            if provider_limit is not None:
                                # C-6.4: both pools share this count. Check inside the
                                # reserving transaction, before taking ANY lease.
                                provider_count = tx.execute(
                                    "SELECT count(*) FROM attempts a JOIN lanes l USING(lane_id) "
                                    "WHERE a.state IN ('reserved','starting','running','finalizing') "
                                    "AND l.provider=?", (provider,)).fetchone()[0]
                                # Separate predicates retain the live/quarantine
                                # partial indexes instead of scanning history.
                                provider_count += sum(scheduler.uncontained_quarantine(dict(row)) for row in tx.execute(
                                    "SELECT a.state,a.quarantine_reason FROM attempts a JOIN lanes l USING(lane_id) "
                                    "WHERE a.state='quarantined' AND l.provider=?", (provider,)))
                                provider_kept = [waiter for waiter in kept if provider in
                                                 scheduler.demand_providers(self.policy, waiter[1], waiter[2], roster)]
                                provider_behind = next((waiter[0] for waiter in provider_kept if not waiter[3]), None)
                                provider_at_limit = provider_count >= provider_limit - bool(provider_kept)
                                provider_hold = {"provider": provider, "live": provider_count,
                                                 "max_active_attempts": provider_limit,
                                                 "key": f"providers.{provider}.max_active_attempts"}
                        # Check the actual selection, including a change during
                        # workspace preparation. Use the regular capacity clock
                        # and verdict, but keep no slot on any other lane.
                        start_behind = (start_ahead(decision.chosen_lane, task_holds_now, reservation)
                                        if decision.chosen_lane else None)
                        fifo_behind = start_behind or fifo_behind
                        if not decision.chosen_lane or at_limit or provider_at_limit or provider_behind or fifo_behind:
                            if not rotation and not decision.chosen_lane:
                                watch_route(decision, basis, evaluated=evaluated_decision)
                            # C-11.8: a job every lane refuses for a reason no wait ends
                            # (the pinned lane turned so since this pass's check) waits
                            # for no slot, so it holds no later job back (C-6.9).
                            for_good = (None if decision.chosen_lane or rotation
                                        else scheduler.refused_for_good(self.policy, decision, decision_job,
                                                                        pin_view()["lanes"]))
                            if (not decision.chosen_lane and not rotation
                                    and decision_job.get("capacity_steer")
                                    and (not decision.evaluations or for_good)):
                                # C-6.9, C-9.5: a steer ends, so standing refusal must
                                # cover the whole chain, as while the job's clock runs.
                                # A fully steered chain has no refusal evaluations.
                                for_good = unadmittable_now()[0]
                            if not for_good and not start_behind:
                                wait(tier, klass, (job["job_id"], models, lanes, frozenset()))
                            # C-6.10: a wait that reaches the verdict it reached last time
                            # is rechecked later each time and adds no decision row. On
                            # 2026-09-20 three such jobs were each re-evaluated every
                            # second for hours: 2.7 rows of 22 KB a second, 681 MB of a
                            # 709 MB store, and a daemon at a full core doing it.
                            if fifo_behind or provider_behind:
                                label = "behind-older-job"
                            elif not decision.chosen_lane:
                                label = scheduler.dominant_rejection(decision)
                            else:
                                # A lane would take it. Either the fleet is at its cap, or
                                # C-6.9 keeps the last slot for an older job of this tier.
                                label = ("behind-older-job" if fifo_behind or provider_behind else
                                         "provider-cap" if provider_at_limit and provider_hold["live"] >=
                                         provider_hold["max_active_attempts"] else
                                         "provider-slot-kept" if provider_at_limit else
                                         "fleet-full" if saturated[pool] else "slot-kept")
                            hold = {"reason": label, **({"for_good": for_good} if for_good else {}),
                                    **({"max_active_attempts": pool_cap} if label == "fleet-full" else {}),
                                    **({"kept_for": kept[0][0], "tier": tier, "live": live,
                                        "max_active_attempts": pool_cap} if label == "slot-kept" else {})}
                            if fresh_workspace and not deferred_workspace and not decision.chosen_lane:
                                # The lane may close while Git cuts the tree. This
                                # is C-6.20's existing give-back case, using closures
                                # read now, not the pin view from the pass's start.
                                refused = scheduler.unadmittable(
                                    self.policy, self._pin_view(desktop_account, refresh=False), decision_job, far_s=0)
                                if refused:
                                    hold.update(unprepared=True, refused_now=refused)
                            if label == "provider-cap" and provider_hold is None:
                                provider_hold = next(row["provider_cap"] for evaluation in decision.evaluations
                                                     for row in evaluation["rejections"]
                                                     if row.get("provider_cap") and row["provider_cap"]["live"] >=
                                                     row["provider_cap"]["max_active_attempts"])
                            if label in ("provider-cap", "provider-slot-kept"):
                                hold.update(provider_hold)
                            if label == "provider-slot-kept":
                                hold.update(kept_for=provider_kept[0][0], tier=tier)
                            if fifo_behind or provider_behind:
                                hold.update(behind=fifo_behind or provider_behind, tier=tier)
                                if start_behind:
                                    hold["start_lane"] = decision.chosen_lane
                                if provider_behind:
                                    hold.update(provider_hold)
                            if kind == "turn" and not decision.chosen_lane:
                                # C-24.4, C-29.11: what each lane said, for the message's
                                # reason (`conversations.waits`), never just "capacity".
                                from .conversations import waits as turn_waits
                                hold["lanes"] = turn_waits.lane_summary(decision)
                            # The verdict alone keys the wait (C-6.10). Whether the pool or
                            # the provider was at its limit, and which older job this one is
                            # behind (C-6.4a, C-6.9), go in the hold, which every look
                            # replaces, so `why` reports them; as part of the key they
                            # recorded an unchanged verdict again on each fleet turnover.
                            rechecks = self._capacity_wait(job["job_id"], scheduler.verdict_signature(decision), hold,
                                                           lane_wait=not decision.chosen_lane, look=decision)
                            waiting = scheduler.waiting_metadata(
                                decision, rechecks=rechecks, ceiling_s=scheduler.capacity_recheck_ceiling(decision),
                                capacity_steer=decision_job.get("capacity_steer"))
                            if not rechecks:
                                self.store.add_decision(job["job_id"], decision)
                            tx.execute("UPDATE jobs SET state='waiting',wait_reason=?,next_check_at=? WHERE job_id=?",
                                       (waiting["wait_reason"], waiting["next_check_at"], job["job_id"]))
                            self._audit_wait(opened, job, rechecks, hold, waiting["next_check_at"],     # C-3.8
                                             wait_reason=waiting["wait_reason"])
                            holds[job["job_id"]] = {**hold, "next_check_at": waiting["next_check_at"]}
                            status = "held"
                            if kind == "turn":
                                probed = self._probes_holding(decision)
                            break
                        if needs_probe and (decision.chosen_lane, decision.chosen_model) not in approved:
                            # The chosen identity changed after its probe; a later pass
                            # probes the new pair (`_prepare_route`). C-6.10: on a clock,
                            # or a lane whose state keeps moving is probed every tick.
                            hold = {"reason": "probe-pending", "lane": decision.chosen_lane,
                                    "model": decision.chosen_model}
                            if kind == "detached":                                              # C-6.9
                                probe_line.append((job["job_id"], decision.chosen_model, self._probe_reach(
                                    roster, job, decision.chosen_model, lanes, extra_exclusions)))
                            if backoff and backoff["hold"]["next_check_at"] > utcnow():
                                # A reading vanished between preparation and
                                # reservation. Neither probe clock starts over.
                                watch_probe(decision, basis, evaluated=evaluated_decision)
                                next_check = backoff["hold"]["next_check_at"]
                                self._capacity_waits[job["job_id"]] = {
                                    **backoff, "hold": {**hold, "next_check_at": next_check}}
                                rechecks = backoff["rechecks"]
                            else:
                                wait(tier, klass, (job["job_id"], models, lanes, frozenset()))
                                rechecks = self._capacity_wait(job["job_id"], "probe-pending", hold)
                                next_check = after(scheduler.capacity_recheck_delay(rechecks))
                            tx.execute("UPDATE jobs SET state='waiting',wait_reason='capacity',next_check_at=? WHERE job_id=?", (next_check, job["job_id"]))
                            self._audit_wait(opened, job, rechecks, hold, next_check)            # C-3.8
                            holds[job["job_id"]] = {**hold, "next_check_at": next_check}
                            status = "held"
                            break
                        seq = len(previous) + 1
                        aid = ids.attempt_id(job["job_id"], seq)
                        lane_id = decision.chosen_lane
                        # _route_stands checked that this pool has room. Only
                        # reservation needs a slot number: scanning for one in
                        # the provisional check repeats the search after Git.
                        leases = ([] if deferred_workspace else
                                  [(self._slot_lease(tx, lane_id, pool == "turn"), aid)])
                        if native_session:
                            # C-12.3/4, C-12.6: filesystem read-only permissions do not
                            # isolate a provider transcript. Resume and revive share
                            # this job-held lease through retry, export and quarantine.
                            leases.append((native_session_lease_key(lane_id, native_session), job["job_id"]))
                            # C-26.3: one writer per native session whichever lane, so a
                            # resume or revive and a conversation turn exclude each other.
                            provider = self.policy["models"][decision.chosen_model]["provider"]
                            leases.append((resource_leases.native_key(provider, native_session), job["job_id"]))
                        if turn_block is not None:
                            leases.append((f"conversation:{turn_block['conversation_id']}", job["job_id"]))
                            if turn_block.get("native_session_id") or turn_block.get("new_session_id"):
                                sid = turn_block.get("native_session_id") or turn_block.get("new_session_id")
                                leases.append((resource_leases.native_key(turn_block['provider'], sid), job["job_id"]))
                                for held_key, holder in resource_leases.continuation_holds(read, sid):
                                    if holder != job["job_id"]:
                                        leases.append((held_key, job["job_id"]))  # waits for the resume/revive
                        if job.get("round_lease"):
                            leases.append((job["round_lease"], f"gate-round:{job['job_id']}"))
                        if job["out_path"]:
                            leases.append((output_claim.key, job["job_id"]))
                        # Keys this job needs free but does not take (C-6.5, C-24.5): a turn
                        # shares its folder with other turns, so it never holds the
                        # exclusive key, yet it may not write beside a detached writer.
                        blockers: list[str] = []
                        if job["sandbox"] == "workspace-write" and job["kind"] == "turn":
                            # C-24.5 (the owner's ruling of 2026-09-28, "nothing should be
                            # queued"): conversations that share a folder run at once, as
                            # sessions of the Claude app do. Each turn holds its own row, so
                            # retention and a detached writer still see the folder in use.
                            leases.append((folders.turn_key(write_target, job["job_id"], writable=True), job["job_id"]))
                            blockers.append(folders.exclusive_key(write_target))
                        elif job["sandbox"] == "workspace-write":
                            # C-6.5: the hold is where the job writes. A session is not a
                            # place, so it takes no lease; its instances are told apart
                            # at submit. A detached writer still writes alone: it waits
                            # while a conversation turn writes there.
                            own = folders.exclusive_key(write_target)
                            leases.append((own, job["job_id"]))
                            blockers.extend(key for key, _ in folders.turn_holds(read, write_target, (folders.TURN,)))
                            # C-8.4: nor while retention retires a tree its folder is in,
                            # a repository nested in a job's worktree (its own fence is
                            # `own`, contested above). A detached writer above it holds
                            # another checkout, not this one (C-6.5).
                            blockers.extend(key for key in folders.retiring(read, write_target) if key != own)
                        elif job["kind"] == "turn" and read_folder:
                            # C-8.4, C-13.4: a read-only turn excludes no writer, but
                            # retention never removes a folder a turn is working in, or
                            # the tree it is nested in.
                            leases.append((folders.turn_key(read_folder, job["job_id"], writable=False), job["job_id"]))
                        if job_folders:
                            # C-8.4: nor does a detached job start while retention retires
                            # a tree one of its folders is in (`_detached_folders`): the one
                            # it takes no lease on (read-only, or writing in a worktree cut
                            # from the repository there), and where its workdir resolves now.
                            # An in-place writer's own target is its own key, contested
                            # above. `_fence_hold` found none before its workspace was
                            # prepared; this transaction's read decides.
                            own = folders.exclusive_key(write_target) if job["sandbox"] == "workspace-write" \
                                and job["in_place"] else None
                            for folder, fold, source_absent in job_folders:
                                fenced = (folders.retiring_folded(read, folder) if fold else
                                          folders.retiring(read, folder, folded=source_absent is not None))
                                blockers.extend(key for key in fenced if key != own)
                        held_folder = write_target or read_folder
                        if job["kind"] == "turn":
                            # C-8.4: only retention's fences above either folder
                            # hold a turn; a detached writer above holds another
                            # checkout (C-6.5). Use the early look's comparison.
                            fence, held_folder = self._turn_fences(read, held_folder, git_absent,
                                                                    run_folder, run_absent)
                            blockers.extend(fence)
                        else:
                            # The writer already contests its own exclusive key.
                            own_run_key = folders.exclusive_key(write_target) if write_target else None
                            blockers.extend(key for key in folders.retiring(read, run_folder)
                                            if key != own_run_key)
                        if run_folder and (job["kind"] != "turn" or run_folder != (write_target or read_folder)):
                            # This job-held reader row keeps the resolved cwd through
                            # retries and quarantine without changing the Git hold's
                            # writer rules. Holder-keyed cleanup releases it.
                            leases.append((folders.turn_key(run_folder, job["job_id"], writable=False), job["job_id"]))
                        if absent is not None and job["kind"] != "turn":
                            # C-8.4: its folder is not there now, so the names that could not
                            # be looked up may not be the ones its volume stores: retention may
                            # have its tree in quarantine under a fence spelled `Job`. Any
                            # fence of retention's that folds alike above it holds it, as the
                            # fence on its spelling would; with none it reserves nothing.
                            taken = {key for key, _ in leases}       # contested already when held
                            blockers.extend(key for key in folders.retiring(read, named, folded=True)
                                            if key not in taken)
                        # C-8.4: nor does any job start while retention retires a tree
                        # one of the other places it needs is in (its review root, its
                        # `-o` path, the git storage its checkout uses: `_needs`). A
                        # detached writer's own `worktree:` key is a lease it takes,
                        # contested above, not a key it only needs free.
                        own = (folders.exclusive_key(write_target)
                               if job["sandbox"] == "workspace-write" and job["kind"] != "turn" else None)
                        blockers.extend(key for _, _, keys in dependencies.fences(read, needs) for key in keys
                                        if key != own)
                        revive_key = (revive_lease_key(job["caller_session"])
                                      if job["kind"] == "revive" and job["caller_session"] else None)
                        if revive_key:
                            # C-23.55: the census the sweep skips on is the lease rows,
                            # read inside the admitting transaction, not a snapshot taken
                            # at the start of the pass.
                            held = next((holder for _, holder in resource_leases.native_holds(read, revive_key)
                                         if holder != job["job_id"]), None)
                            if held:
                                # Skipped, not queued: waiting for the other revive to
                                # end would launch the twin the moment it did.
                                self._skip_revive(tx, job, held)
                                status = "held"
                                break
                            leases.append((revive_key, job["job_id"]))
                        def lease_holds(key):
                            return (output_claim.holds(read) if output_claim and key == output_claim.key
                                    else resource_leases.native_holds(read, key))
                        current = {key: rows for key, _ in leases if (rows := lease_holds(key))}
                        contested = [key for key, holder in leases if any(owner != holder for _, owner in current.get(key, ()))]
                        blocked_by = {key: r[0] for key in dict.fromkeys(blockers)
                                      if (r := tx.execute("SELECT holder FROM leases WHERE lease_key=?", (key,)).fetchone())
                                      and r[0] != job["job_id"]}
                        blocked = list(blocked_by)
                        # A lease this job already holds (a retry keeps its job-held
                        # ones) is never queued behind a job waiting for it: that job
                        # waits for this one to run and release it (review of PR #72).
                        queued = [key for key, holder in leases if key not in current
                                  and lease_queue.get(key, job["job_id"]) != job["job_id"]]
                        if contested or blocked or queued:
                            wait(tier, klass, (job["job_id"], models, lanes, frozenset(contested + blocked + queued)))
                            # `leases` are held by another job; `queued` are free but kept for
                            # an older job waiting for them (C-6.9, C-26.9), named by `queued_behind`.
                            # Either way it waits for a lease, not a slot: it holds no later job
                            # back, and passing jobs keep the last slot for it (C-6.9).
                            # A key it only needs free (`blocked`) is never queued for: turns
                            # share their folder, so no turn takes it from another, and no
                            # detached job takes a turn's row. It is among the keys the waiter
                            # waits for, so a job holding it is never held behind the waiter.
                            # A turn's hold names its folder: a fence it waits for may be
                            # on a tree that folder is in, which its reason says (C-6.11).
                            # `retiring` says which keys are retention's fences, so `why`
                            # says retention is retiring that tree, not that a job holds
                            # it; a detached job's hold then names its folder too (C-8.4).
                            holders = {**{key: rows[0][1] for key, rows in current.items()}, **blocked_by}
                            retiring = [key for key in dict.fromkeys(contested + blocked)
                                        if key.startswith(folders.EXCLUSIVE) and str(holders[key]).startswith(folders.RETENTION)]
                            named = held_folder if job["kind"] == "turn" else None
                            if retiring and job_folders:
                                # The folder the fence is on or above: one the job works in,
                                # else (a writer that is not in place) the worktree cut for it.
                                named = next((folder for folder, fold, source_absent in job_folders
                                              if any(folders.fences(key, folder, fold=fold)
                                                     if fold or source_absent is None else
                                                     folders.within(folders.fold(folder),
                                                                    folders.fold(key[len(folders.EXCLUSIVE):]))
                                                     for key in retiring)),
                                             write_target)
                            role = None
                            if retiring and not any(folders.within(dependencies.key(named or ""),
                                                                   dependencies.key(key[len(folders.EXCLUSIVE):]))
                                                    for key in retiring):
                                # Else the first dependency place a fence is on or above.
                                # Use the blocking query's key, including canonical caseless
                                # Unicode aliases; the legacy folder fold is different (D1).
                                role, named = next(((each, path) for each, path in needs if any(
                                    folders.within(dependencies.key(path),
                                                   dependencies.key(key[len(folders.EXCLUSIVE):])) for key in retiring)),
                                    (None, named))
                            self._seen_held(kind, frozenset((key, str(holders[key])) for key in retiring))
                            hold = {"reason": "lease-held", "leases": contested + blocked,
                                    **({"retiring": retiring} if retiring else {}),
                                    **({"folder": named} if named else {}),
                                    **({"needs": role} if role else {}),
                                    **({"queued": queued, "queued_behind": sorted({lease_queue[key] for key in queued})}
                                       if queued else {})}
                            queue_for(contested + queued, job["job_id"])
                            rechecks = self._capacity_wait(job["job_id"], "lease-held:" + ",".join(sorted(contested + blocked + queued)), hold,
                                                           blocked=blocked)
                            next_check = after(scheduler.capacity_recheck_delay(rechecks))
                            tx.execute("UPDATE jobs SET state='waiting',wait_reason='capacity',next_check_at=? WHERE job_id=?", (next_check, job["job_id"]))
                            self._audit_wait(opened, job, rechecks, hold, next_check)            # C-3.8
                            holds[job["job_id"]] = {**hold, "next_check_at": next_check}
                            status = "held"
                            break
                        if absent is not None:
                            # C-3.8: only the exclusions write above may have run; an unchanged one is no event.
                            self._audit_wait(opened, job, None, {"reason": "workspace"}, None,
                                             state=opened[0], wait_reason=opened[1])
                            status = "absent"           # no row on a folder that is not there now
                            break
                        reserved_at = None
                        if job["kind"] != "turn" and ramp_config["enabled"]:
                            # Workspace preparation can move the clock backwards
                            # after the pass census discarded an expired start.
                            # Read committed rows at the timestamp we will insert,
                            # under the same write lock, before taking any lease.
                            reserved_at = utcnow()
                            self._begin_ramp_pass(now=reserved_at, read=read)
                            hold = self._ramp.hold(guard_class, reserved_at)
                            if hold:
                                # C-3.8: as a folder that is absent, above.
                                self._audit_wait(opened, job, None, hold, None, state=opened[0], wait_reason=opened[1])
                                ramp_hold = holds[job["job_id"]] = hold
                                if saved_news:
                                    self._capacity_news[job["job_id"]] = True
                                status = "held"
                                break
                        if self.stopping.is_set():
                            raise _AdmissionStopped  # Undo any merged exclusions too.
                        if deferred_workspace:
                            # All placement checks passed, including FIFO, leases,
                            # retention and the ramp. Nothing is taken or recorded
                            # until Git finishes outside this transaction. Reuse
                            # this evaluation; _route_stands checks it again below.
                            raise _WorkspaceNeeded
                        for key, holder in leases:
                            tx.execute("INSERT OR IGNORE INTO leases(lease_key,holder,acquired_at) VALUES(?,?,?)", (key, holder, utcnow()))
                        evidence = {"baseline_commit": head, "model_short": decision.chosen_model,
                                    "run_folder": run_folder,
                                    **({"baseline_ref": pinned["path"]} if pinned else {}),
                                    **({"baseline_skipped": _skipped(skipped)} if skipped else {})}
                        if job["kind"] == "turn":
                            # C-26.14: the turn's window opens before its start snapshot, and
                            # its folder is where another turn's window may overlap it.
                            evidence.update(baseline_at=baseline_at, folder=write_target or read_folder)
                        if reserved_at is None:
                            reserved_at = utcnow()
                        if job["kind"] != "turn" and self._disk.settings["enabled"]:
                            evidence["disk_reservation"] = self._disk.evidence(job)
                        # C-12.4: capability and publish denial are the launch's, recorded
                        # when it is built (`_record_launch`); a reservation that never
                        # launches claims neither (#221 review r1b, P3-2).
                        tx.execute("INSERT INTO attempts(attempt_id,job_id,seq,lane_id,model_requested,state,baseline_tree,evidence_json,reserved_at) VALUES(?,?,?,?,?,'reserved',?,?,?)",
                                   (aid, job["job_id"], seq, lane_id, self.policy["models"][decision.chosen_model]["id"],
                                    baseline, json.dumps(evidence), reserved_at))
                        self.store.audit_as(RESERVATION_EVENT, attempt_id=aid, lane_id=lane_id)     # C-3.8
                        if pinned:
                            self.store.add_artifact(aid, **pinned)      # C-13.1: kept, as a salvage ref is
                        tx.execute("INSERT INTO decisions(job_id,attempt_id,evaluated_at,policy_hash,decision_json) VALUES(?,?,?,?,?)",
                                   (job["job_id"], aid, utcnow(), self.policy_digest, json.dumps(dataclasses.asdict(decision))))
                        tx.execute("UPDATE jobs SET state='running',wait_reason=NULL,next_check_at=NULL,worktree=?,started_at=COALESCE(started_at,?) WHERE job_id=?",
                                   (workspace if job["sandbox"] == "workspace-write" else None, utcnow(), job["job_id"]))
                        if self.stopping.is_set():
                            raise _AdmissionStopped
                        status = "placed"
                except _AdmissionStopped:
                    return
                except _WorkspaceNeeded:
                    if self.stopping.is_set():
                        return
                    try:
                        workspace, head, baseline, skipped = self._workspace(job)
                        pinned = self._pin_baseline(job, previous, workspace, head, baseline, skipped)
                    except AdapterError as exc:
                        self._fail_queued(job, self._refused_job(job["job_id"], exc), rc=exc.code)
                        status = "settled"
                        break
                    except (OSError, subprocess.SubprocessError, SalvageError) as exc:
                        if not self._workspace_failed(job, exc, holds):
                            self._capacity_waits.pop(job["job_id"], None)
                            holds[job["job_id"]] = {"reason": "workspace", **self._hold_error(exc)}
                            keep_workspace_start(self._job(job["job_id"]))
                        status = "held"
                        break
                    deferred_workspace = False
                    # A standing decision may have rejudged changed rows. Keep
                    # the original evaluation paired with its basis: rows can
                    # change back during Git, and the check reuses its unchanged
                    # lanes from the decision it is given.
                    decision = evaluated_decision
                    write_target = self._write_target(job, workspace)
                    run_folder = folders.canonical(workspace)
                    self._workspace_deferrals.pop(job["job_id"], None)
                    if job["wait_reason"] == "workspace":
                        with self.store.transaction("job.workspace_ready", job_id=job["job_id"]) as tx:
                            tx.execute("UPDATE jobs SET state='queued',wait_reason=NULL,next_check_at=NULL "
                                       "WHERE job_id=? AND state='waiting' AND wait_reason='workspace'", (job["job_id"],))
                        job = {**job, "state": "queued", "wait_reason": None, "next_check_at": None}
                    tries -= 1                # preparation spends no route retry
                    continue
                except _RouteMoved as moved:
                    if self.stopping.is_set():
                        return
                    # C-6.3: rolled back, nothing written. Evaluated again off the
                    # lock, on a new snapshot, and checked again.
                    self._count_route(**{moved.why: 1}, rejudged=moved.judged)
                    last = moved
                    if tries == ROUTE_TRIES:
                        break
                    self._count_route(again=1)
                    basis = {}
                    try:
                        decision = self._route(decision_job, extra_exclusions=route_exclusions,
                                               desktop=desktop_account, basis=basis)
                    except Unroutable as exc:
                        self._unroutable(job, exc, holds)
                        status = "settled"
                        break
                    continue
                except BaseException:
                    if status == "placed":  # reservation commit failed
                        self._forget_pending(aid)
                        with self._busy_lock:
                            self._busy.discard(aid)
                    raise
                break
            if probed:
                # C-6.10, C-26.9: a turn held off a lane by a detached job's admission
                # probe waits for exactly that lease, whenever the probe began: it is
                # counted as seen, so the next turn pass finds it gone the moment the
                # probe ends, and looks at once (review of 5d14f98: a probe that began
                # after this pass read its leases went unseen, and the turn waited out
                # its backed-off clock).
                with self._admission_lock:
                    self._leases_seen = {**self._leases_seen,
                                         kind: self._leases_seen.get(kind, frozenset()) | probed}
            if route["failed"]:
                continue
            if status == "moved" and last is not None and last.error is not None:
                self._unroutable(job, Unroutable(last.error), holds)     # C-6.12: named, backed off, warned
                continue
            if status == "moved":
                # C-6.3: ROUTE_TRIES evaluations in a row were overtaken by commits
                # before they could be reserved. The job keeps its place: the later
                # jobs it competes with wait behind it (C-6.9), and the next pass,
                # which follows this one at once, looks at it again.
                self._count_route(deferred=1)
                # C-6.10: a moved route is no event-only verdict, and it sets no clock:
                # a job brought forward keeps at most 30 s of the one it carried.
                if self._clip_carried_clock(job, job["next_check_at"], holds, "route-moved")[0]:
                    continue
                # C-11.8: never from a decision with rotation's lanes left out, which read
                # `excluded`, a standing refusal they are not (review of #153 r2, P3-B).
                moved_for_good = None if rotation else scheduler.refused_for_good(
                    self.policy, decision, decision_job, pin_view()["lanes"])
                if (not rotation and decision_job.get("capacity_steer")
                        and (not decision.evaluations or moved_for_good)):
                    moved_for_good = unadmittable_now()[0]      # C-6.9, C-9.5: whole chain, as above
                if not moved_for_good:
                    wait(tier, klass, (job["job_id"], models, lanes, frozenset()))
                holds[job["job_id"]] = {"reason": "route-moved", "tries": ROUTE_TRIES}
                self._refresh_hold(job["job_id"], holds[job["job_id"]])     # C-6.11: the last look's finding
                continue
            if status == "absent":
                self._folder_absent(job, named, absent, holds)
                keep_workspace_start(self._job(job["job_id"]))
                continue
            if status != "placed":
                continue
            if job["kind"] != "turn":
                self._disk.reserve(aid, reserved_at, job)
            if job["kind"] != "turn" and ramp_config["enabled"]:
                # Only after the reservation transaction commits: failed lease
                # and route checks consume no start, successes pace this pass.
                self._ramp.reserve(aid, reserved_at)
            tally["placed"] += 1
            tally.setdefault("placed_jobs", []).append(job["job_id"])
            self._capacity_waits.pop(job["job_id"], None)
            # C-6.10: taken after this pass's snapshot. If the attempt ends before
            # the next one, that is a release the next pass must still see.
            with self._admission_lock:
                self._placed_unnoted += 1
                self._leases_seen = {**self._leases_seen,
                                     kind: self._leases_seen.get(kind, frozenset()) | frozenset(leases)}
            try:
                self._boundary("reserved", job["job_id"], aid)
            except BaseException:
                self._forget_pending(aid)
                raise
            finally:
                with self._busy_lock:
                    self._busy.discard(aid)
            self._notify()
        if kind == "detached":
            self._disk.finish_pass()
            self._save_disk_latch()

    @staticmethod
    def _probes_holding(decision) -> frozenset[tuple[str, str]]:
        """C-11.4, C-26.9: the admission probes' leases (`lane:<id>:slot:0`) that kept a
        lane from `decision`, as its rejections name them (`slot_block`). Timer probes
        are left out: they come and go every cycle."""
        return frozenset((f"lane:{row['lane_id']}:slot:0", row["slot_block"])
                         for evaluation in decision.evaluations for row in evaluation["rejections"]
                         if str(row.get("slot_block") or "").startswith("probe:")
                         and not str(row["slot_block"]).startswith("probe:timer:"))

    @staticmethod
    def _in_pass(job: dict, kind: str) -> bool:
        """C-26.9: whether `job` is the `kind` pass's: turns are the turn pass's, every other job the detached pass's."""
        return (job["kind"] == "turn") == (kind == "turn")

    @staticmethod
    def _slot_lease(tx, lane_id: str, turn: bool) -> str:
        """C-6.3, C-26.9: the lowest free slot lease of the job's pool on `lane_id`,
        read inside the reserving transaction.

        A detached attempt takes `lane:<lane id>:slot:<n>`, a turn
        `lane:<lane id>:slot:turn-<n>`: the two pools are counted apart
        (`scheduler.prepare`, C-26.9), and a turn never holds `slot:0`, the lease
        a detached job's admission probe takes (C-11.4). Numbered together, the
        turn pass, which runs first, gave each new turn `slot:0`, and an older
        writable job waiting on a probe of that lane stayed `probe-pending` for as
        long as turns kept coming (review of d04b8b3: ten in a row, and no
        probe). A detached attempt never holds `slot:0` either (2026-09-27): with
        no per-lane cap a busy lane nearly always had an attempt on `slot:0`, and
        an older writable job waiting to probe it lost the slot to each later job
        that needed no probe (review of the uncap plan). So a probe waits only for
        another probe. Both keep the `lane:<lane id>:slot:` prefix every lane
        fence reads: re-enrolment, `lanes transfer`, `login`, the timers' probes."""
        prefix = f"lane:{lane_id}:slot:" + ("turn-" if turn else "")
        slot = 0 if turn else 1
        while tx.execute("SELECT 1 FROM leases WHERE lease_key=?", (f"{prefix}{slot}",)).fetchone():
            slot += 1
        return f"{prefix}{slot}"

    def _route_stands(self, basis: dict, decision) -> tuple[str | None, int, Any]:
        """C-6.3: inside the reserving transaction, the decision as an evaluation now makes it.

        (None, lanes judged again, that decision): exactly what
        `scheduler.evaluate` over the rows this transaction sees, at this clock,
        would return (`route_check.still_stands`). Otherwise the reason not
        (`moved`, `old`), and the transaction is rolled back. It reads a few rows
        by index and judges again, in memory, only the lanes the decision looks
        at whose rows changed, whose override began or ended, or whose own clock
        reached its horizon (`capacity.lane_horizons`, recorded off the lock), and
        every lane of the walk when a fleet or parent cap began or ended: it
        never builds a capacity view, reads the readings table whole, or calls
        `evaluate`. It refuses what that comparison cannot see: a pin that names
        another lane now, a policy loaded since, a clock earlier than the view's,
        and readings the snapshot held that are gone (`_route_rows`)."""
        if not basis or basis.get("policy") is not self.policy:
            return "moved", 0, None
        now = datetime.now(timezone.utc)
        if now < basis["instant"]:
            return "old", 0, None                  # a clock that stepped back
        try:
            rows = self._route_rows(basis, now)
            if rows is None:
                return "moved", 0, None
            return route_check.still_stands(basis["policy"], basis["job"], decision, view=basis["view"],
                                            candidates=basis["rows"]["view"]["readings"],
                                            overridden=set(basis["overrides"]), clocks=basis["clocks"],
                                            now=now, **rows)
        except route_check.ROUTE_ERRORS as exc:
            # C-6.12: a row the check cannot read (a timestamp that does not parse)
            # is the job's, never the pass's: the route is evaluated again off the
            # lock, where the same row settles this one job as `Unroutable`. A
            # check that raises on every try settles it so too, with its error
            # named, never as a silent `route-moved` (review of this change).
            raise _RouteMoved("error", 0, error=exc) from exc

    def _route_rows(self, basis: dict, now: datetime) -> dict | None:
        """C-6.3: what `route_check.still_stands` reads now, inside the reservation.

        Every read is a few rows by index: the lane rows (marked and merged as a
        view does), the attempts in flight (`attempts_live`), the probe leases,
        the readings added since the snapshot (by id), the closures not released
        (`closures_active`), the lanes a reset-credit override covers now
        (`holding`), and the parents of the jobs whose caps are counted (the
        lane, probe-lease and reset-credit tables are small and read whole).
        None when a reading the snapshot held was deleted: then the rows it
        rests on cannot be rebuilt from these, and the route is evaluated
        again. Retention deletes readings only with a pruned job's attempts, and
        a reading id is reused only after the newest reading is deleted, so
        while the snapshot's newest reading stands every reading added since has
        a greater id."""
        store, rows = self.store, basis["rows"]
        # Predecessor checks run against the same writer snapshot. Share
        # read results only within it, including identical reading ranges.
        # Each basis still validates its own mark, held ids and ancestry.
        reads = basis.get("reservation_reads")

        def shared(key, fetch, *args):
            if reads is None:
                return fetch(*args)
            if key not in reads:
                reads[key] = fetch(*args)
            return reads[key]

        lane_rows = shared("lanes", store.query, "SELECT * FROM lanes ORDER BY lane_id")
        # C-23.17: which lanes a confirmed reset-credit override covers, now, at a
        # view's clock. Whether one covers a lane turns on the lane's own row
        # (`Actions._belongs_to_lane`: its account key, its home), so a lane
        # enrolled or moved since the snapshot can gain or lose one with no
        # action changing (review of 9dd4f35: a hard job was placed without its
        # probe on a lane enrolled meanwhile, its readings not held out). A lane
        # whose override began or ended is judged again with its readings held
        # out or put back, as a view built now holds them; one the decision does
        # not look at changes nothing (review of d04b8b3).
        context = {**shared("overrides", self.timers.actions.override_context),
                   "lanes": {row["lane_id"]: Store.lane_from_row(row) for row in lane_rows}}
        clock = capacity._iso(now)
        holding = {row["lane_id"] for row in lane_rows
                   if self.timers.actions.confirmed_override(row["lane_id"], now=clock, context=context)}
        mark = rows["reading_mark"]
        mark_id = mark["reading_id"] if mark is not None else 0
        if mark is not None and shared(("mark", mark_id), store.one,
                                       "SELECT * FROM readings WHERE reading_id=?", (mark_id,)) != mark:
            return None
        held = [row["reading_id"] for row in rows["view"]["readings"]]
        for start in range(0, len(held), 500):
            chunk = held[start:start + 500]
            found = shared(("held", tuple(chunk)), store.one,
                           f"SELECT count(*) AS n FROM readings WHERE reading_id IN ({','.join('?' * len(chunk))})", chunk)
            if found["n"] != len(chunk):
                return None
        # C-10.3: whether Claude Code uses the desktop login now, as last read off
        # the lock (`_desktop_in_use`, refreshed before each reservation try): a
        # change since the early view changes the desktop lane's facts, and the
        # check judges that lane again (review of the uncap plan: reusing the
        # view's answer reserved the lane after Claude Code had become active).
        in_use = self._desktop_answer()
        lanes = [self.timers.merge_lane(capacity.mark_desktop(
                     dict(row), desktop=basis["desktop"],
                     desktop_in_use=basis.get("desktop_in_use") if in_use is None else in_use))
                 for row in lane_rows]
        probes = shared("probes", store.query, "SELECT lease_key,holder FROM leases WHERE holder LIKE 'probe:%'")
        unavailable = {row["lease_key"].split(":")[1]: row["holder"] for row in probes}
        unavailable.update({lane["lane_id"]: "credential-latched" for lane in lanes if capacity.credential_latched(lane)})
        attempts = shared("attempts", store.query,
                          "SELECT a.attempt_id,a.job_id,a.lane_id,a.state,a.reserved_at,j.kind,j.parent_job_id "
                          "FROM attempts a JOIN jobs j USING(job_id) "
                          "WHERE a.state IN ('reserved','starting','running','finalizing')")
        if scheduler.provider_caps_on(self.policy):
            attempts = attempts + shared("quarantines", store.query,
                "SELECT a.attempt_id,a.job_id,a.lane_id,a.state,a.reserved_at,a.quarantine_reason,j.kind,j.parent_job_id "
                "FROM attempts a JOIN jobs j USING(job_id) WHERE a.state='quarantined'")
        # C-6.14: each lane's pilot, from the attempts in flight now and what has
        # answered by now, as `_capacity_view` lays them: an attempt placed or an
        # answer heard since the early view changes the lane, which is judged again.
        for lane_id, pilot in self._pilot_marks(attempts, capacity._time(capacity._iso(now))).items():
            unavailable.setdefault(lane_id, pilot)
        # C-6.9's parent cap counts the attempts under each of the job's parents:
        # every job on those ancestries, from the snapshot or, if newer, by id.
        known = {row["job_id"]: row for row in rows["view"]["jobs"]}
        jobs: dict[str, dict] = {}
        unseen = [basis["job"]["job_id"], *(row["job_id"] for row in attempts)]
        while unseen:
            job_id = unseen.pop()
            if job_id is None or job_id in jobs:
                continue
            row = known.get(job_id) or shared(("job", job_id), store.one,
                                              "SELECT job_id,kind,parent_job_id FROM jobs WHERE job_id=?", (job_id,))
            if row is not None:
                jobs[job_id] = {"job_id": row["job_id"], "kind": row["kind"], "parent_job_id": row["parent_job_id"]}
                unseen.append(row["parent_job_id"])
        odd = tuple(row["closure_id"] for row in basis["view"].get("closures", ()) if row.get("released_at") is not None)
        return {"lanes": lanes, "attempts": attempts, "jobs": list(jobs.values()), "unavailable": unavailable,
                "reserved_probes": len(probes), "holding": holding,
                "readings": shared(("readings", mark_id), store.query,
                                   "SELECT * FROM readings WHERE reading_id>? ORDER BY reading_id", (mark_id,)),
                "closures": shared(("closures", odd), self._open_closures, basis)}

    def _open_closures(self, basis: dict) -> list[dict]:
        """C-6.3: the closures a view counts as open, by index: those with no
        `released_at`, and any the snapshot's view held with an empty one (which
        only a hand edit writes, and which a view counts as open too), by id."""
        rows = self.store.query("SELECT * FROM closures WHERE released_at IS NULL ORDER BY closure_id")
        odd = [row["closure_id"] for row in basis["view"].get("closures", ()) if row.get("released_at") is not None]
        if odd:
            rows += self.store.query(f"SELECT * FROM closures WHERE closure_id IN ({','.join('?' * len(odd))}) "
                                     "AND released_at IS NOT NULL", odd)
            rows.sort(key=lambda row: row["closure_id"])
        return rows

    @staticmethod
    def _merged_exclusions(job: dict, extra: tuple[str, ...]) -> str:
        """C-4.5, C-6.12: the job's exclusions with the lanes its attempts added, as stored.

        A stored exclusion that is not a lane name (submit refuses one; an older row
        may hold one) cannot be merged. That is this job's problem, never the pass's.
        """
        try:
            return json.dumps(sorted(set(json.loads(job["exclusions"])) | set(extra)))
        except ROUTE_ERRORS as exc:
            raise Unroutable(exc) from exc

    @contextlib.contextmanager
    def _capacity_wait_rollback(self, job_id: str):
        """C-3.8, C-6.10: restore this job's wait record when its transaction fails.

        Enclose the transaction's exit so audit and COMMIT failures restore too.
        The writer lock keeps snapshot and restore together with task holds that
        clear the record. Call only around the wait and transaction, never probes.
        """
        with self.store._lock:
            previous = self._capacity_waits.get(job_id)
            try:
                yield
            except BaseException:
                if previous is None:
                    self._capacity_waits.pop(job_id, None)
                else:
                    self._capacity_waits[job_id] = previous
                raise

    @contextlib.contextmanager
    def _isolated_route(self, job: dict, holds: dict[str, dict]):
        """C-6.12: an `Unroutable` from the block settles this job and ends the block, not the pass.

        Entered outside the reserving transaction, so the transaction has rolled
        back before the job is settled; the caller reads `failed` after the block.
        C-3.8, C-6.10: an aborted verdict cannot consume its event or decision.
        Keep this job's previous wait until commit, restoring it on any failure,
        including one in the transaction's exit. The writer lock also prevents
        a concurrent task hold from clearing the wait before it is restored.
        """
        route = {"failed": False}
        try:
            with self._capacity_wait_rollback(job["job_id"]):
                yield route
        except Unroutable as exc:
            route["failed"] = True
            self._unroutable(job, exc, holds)

    def _discard_fresh_worktree(self, job_id: str) -> None:
        """C-6.12: the worktree admission cut for a job it then refused.

        A route can be refused after preparation (or while rechecking it).
        `jobs.worktree` is set only when an attempt is reserved, so
        retention collects one that no attempt used only when it retires the
        job (`rarch.owned_worktree`), which can be days later. Removed here at
        once; `_sweep_unrun_worktrees` gives back the others.
        """
        job = self.store.get_job(job_id)
        path = self.root / "worktrees" / job_id
        if (job and job["state"] in TERMINAL and job["sandbox"] == "workspace-write" and not job["in_place"]
                and not job["worktree"] and path.exists() and not self.store.list_attempts(job_id)):
            cap = self.policy["caps"]["workspace_git_timeout_s"]
            try:
                self._discard_worktree(job["workdir"], str(path), cap, self._recorded_common(job))
            except (AdapterError, SalvageError, OSError) as exc:
                self.log.warning("job %s: refused worktree kept: %s", job_id, refusals.scrubbed_line(str(exc)))

    def _offer_unrun_sweep(self) -> None:
        """C-6.20: ask for `_sweep_unrun_worktrees` on a worker; a run already going reads again."""
        self._unrun_dirty = True
        self._schedule("unrun-worktrees", self._sweep_unrun_worktrees)

    def _sweep_unrun_worktrees(self) -> int:
        """C-6.20, C-6.17: give back the worktrees admission cut for jobs no attempt used.

        A fresh job's look cuts `worktrees/<job id>/` only after placement checks
        pass. A change during preparation can still leave it waiting with a tree.
        Three kinds of tree are given back here, by `_discard_worktree`, as a refused job's is:
        - a job that ended with no attempt (cancelled while it waited, refused or
          failed at admission): retention would free its tree only when it retires
          the job (`rarch.owned_worktree`), which can be days later;
        - a queued or waiting job that the last detached pass held at the door on
          the disk hold (C-6.17): the door takes it before any git, so the look
          that lets it through cuts its tree again from the HEAD submit recorded,
          and it is then where a job held at the door from its submission is;
        - one that pass held `unprepared`, since no lane would take it now: its
          looks cut nothing until one would (`_admit_pass`).
        Never a turn's, an in-place job's, a push's, a tree recorded in
        `jobs.worktree`, or a tree another live job's folder, row or lease is in.
        Offered at start, on a cancel in its scope (`_unrun_scope`), when a pass
        first holds a job so, and before each retention pass. Never beside
        retention (`_unrun_lock`) and never while a detached pass may be cutting
        a tree (`_pass_locks["detached"]`, taken for each tree, so placement
        waits for one tree at a time). Never raises; returns how many trees it
        gave back.
        """
        if not self._unrun_lock.acquire(blocking=False):
            self._unrun_dirty = True    # retention is running; it sweeps once its pass ends
            return 0
        given: list[str] = []
        try:
            for _ in range(3):          # read again when an offer came while it ran
                self._unrun_dirty = False
                if not self._unrun_pass(given):
                    self._unrun_dirty = True
                    break
                if not self._unrun_dirty:
                    break
        except Exception as exc:  # noqa: BLE001
            self._unrun_dirty = True
            self.log.warning("unrun worktrees: sweep failed: %s", refusals.scrubbed_line(refusals.scrubbed_words(exc), 300))
        finally:
            self._unrun_lock.release()
        if given:
            self.log.info("unrun worktrees: gave back %d: %s", len(given), ", ".join(given[:10])
                          + (f" and {len(given) - 10} more" if len(given) > 10 else ""))
        return len(given)

    def _unrun_pass(self, given: list[str]) -> bool:
        """One read of `UNRUN_TREES`, each tree checked and given back under the detached
        pass lock, its job id added to `given`. Whether it got through them all."""
        held = {job_id for job_id, hold in self._holds_by_kind["detached"].items() if _gives_back(hold)}
        rows = [row for row in self.store.query(UNRUN_TREES)
                if (row["state"] in TERMINAL or row["job_id"] in held)
                and os.path.lexists(self.root / "worktrees" / row["job_id"])]
        if not rows:
            return True
        # Filesystem work, read once a pass outside the lock, as retention reads it: no job it
        # finds is newer than the pass (`dependencies.legacy`).
        legacy = dependencies.legacy(self.store.query)
        lock = self._pass_locks["detached"]
        for row in rows:
            if self.stopping.is_set() or not lock.acquire(timeout=UNRUN_PASS_WAIT_S):
                return False
            try:
                if self._give_back_unrun(row["job_id"], legacy):
                    given.append(row["job_id"])
            finally:
                lock.release()
        return True

    def _give_back_unrun(self, job_id: str, legacy: dependencies.Places | None = None) -> bool:
        """C-6.20: one tree, read again under the detached pass lock; see `_sweep_unrun_worktrees`.

        `legacy` is `dependencies.legacy`, read once a sweep pass. What live jobs need, and the
        folders turns and leases hold, are read here for each tree: a detached pass that ran
        between two trees may have placed a job in this one."""
        job = self.store.get_job(job_id)
        path = self.root / "worktrees" / job_id
        if (not job or job["kind"] == "turn" or job["sandbox"] != "workspace-write" or job["in_place"]
                or job["worktree"] or job.get("push_branch") is not None
                or not os.path.lexists(path) or os.path.islink(path) or self.store.list_attempts(job_id)):
            return False
        if job["state"] in TERMINAL:
            why = "ended unrun"
        else:
            hold = self._holds_by_kind["detached"].get(job_id) or {}
            if job["state"] not in ("queued", "waiting") or job["cancel_requested_at"] or not _gives_back(hold):
                return False
            # A lane can reopen after preparation marked this tree unprepared,
            # without another admission pass replacing the saved hold. Only a
            # standing refusal that still applies lets the sweep return it.
            # As at admission, refresh desktop eligibility outside the store lock;
            # advisory cached hints alone cannot justify discarding this tree.
            if hold.get("reason") != "disk" and not scheduler.unadmittable(
                    self.policy, self._pin_view(self._desktop_identity()), job, far_s=0):
                return False
            why = "disk hold" if hold.get("reason") == "disk" else "no lane"
        # Retention's own: a fence on the job, or a retirement it has begun.
        if os.path.lexists(self.root / "retention" / job_id) or self.store.one(
                "SELECT 1 FROM leases WHERE lease_key=? OR (holder=? AND lease_key NOT GLOB 'bump:*') LIMIT 1",
                (f"retire:{job_id}", job_id)):
            return False
        tree = str(path)
        # As retention's: another job that needs a place in the tree, or whose evidence is
        # incomplete, keeps it (`dependents`), and so does a turn's or a lease's folder in it.
        if (dependencies.dependents(self.store.query, tree, exclude=job_id, legacy_places=legacy)
                or any(folders.within(folder, tree) for folder in (
                    *folders.turn_folders(self.store.query),
                    *(folder for folder, _ in folders.exclusive_folders(self.store.query))))):
            return False
        cap = self.policy["caps"]["workspace_git_timeout_s"]
        try:
            common, admin = self._worktree_proof(job, tree, cap, self._recorded_common(job))
            # C-6.20: registration first, with index and lock checked again there.
            _, refused = worktree_add.drop_registration(common, tree, job["workdir_head"], timeout_s=cap)
            if refused is not None:
                self.log.warning("job %s: give-back kept worktree: %s", job_id, refusals.scrubbed_line(refused))
                return False
            self._discard_worktree(job["workdir"], tree, cap, common)
        except (AdapterError, SalvageError, OSError) as exc:
            self.log.warning("job %s: give-back kept worktree: %s", job_id, refusals.scrubbed_line(str(exc)))
            return False
        if os.path.lexists(path):
            return False
        left = admin
        with contextlib.suppress(OSError):
            left = registration_of(common, tree)        # its removal failed part way
        with self.store.transaction("job.worktree_given_back.recorded", job_id=job_id) as tx:
            tx.execute("INSERT INTO events(ts,kind,job_id,data_json) VALUES (?,?,?,?)",
                       (utcnow(), "job.worktree_given_back", job_id,
                        json.dumps({"worktree": tree, "state": job["state"], "why": why, "common_dir": common,
                                    **({"registration_left": str(left)} if left else {})})))
        return True

    def _load_pin_episodes(self, job_id: str | None = None, *, read: Callable | None = None) -> dict[str, dict]:
        """C-11.8: each unfinished job's pin episode as its events left it (one job's, with `job_id`).

        The latest of a job's `job.pin_unadmittable` and `job.pin_admittable`
        events says whether an episode is open, since when, and when it fails.
        C-11.10: a task hold that took the job while its grace ran paused it
        (`job.task_held`'s `pin_paused_s`, the seconds left), and the hold's end
        set when it fails again (`job.task_hold_ended`'s `pin_fail_at`), so a
        restart keeps a paused grace paused. Read once, at start, by the kinds'
        index, and for one job when a hold or release changed it in the store, or
        inside a take's own transaction (`read(sql, params)`, `_held_pin_episode`).
        Whether its one notice went is asked of the store when it is due
        (`_pin_notice`), whatever this held."""
        episodes: dict[str, dict] = {}
        rows = (read or self.store.query)(
            "SELECT e.job_id,e.kind,e.data_json FROM events e JOIN jobs j ON j.job_id=e.job_id "
            "WHERE e.kind IN ('job.pin_unadmittable','job.pin_admittable','job.pin_noticed',"
            "'job.pin_notice_withdrawn','job.task_held','job.task_hold_ended') "
            "AND j.state IN ('queued','waiting')" + (" AND e.job_id=?" if job_id is not None else "")
            + " ORDER BY e.event_id", (job_id,) if job_id is not None else ())
        for row in rows:
            try:
                data = json.loads(row["data_json"] or "{}")
            except ValueError:
                data = {}
            data = data if isinstance(data, dict) else {}
            previous = episodes.get(row["job_id"], {})
            running = {key: value for key, value in previous.items() if key != "paused_s"}
            if row["kind"] == "job.pin_noticed":
                episodes[row["job_id"]] = {**previous, "noticed": True}
            elif row["kind"] == "job.pin_notice_withdrawn":
                episodes[row["job_id"]] = {**previous, "noticed": False}
            elif row["kind"] == "job.pin_unadmittable":
                episodes[row["job_id"]] = {**running, "open": True, "since": data.get("since"),
                                           "fail_at": data.get("fail_at"), "lane_id": data.get("lane_id"),
                                           "all_lanes": bool(data.get("all_lanes"))}
            elif row["kind"] == "job.task_held":
                paused = data.get("pin_paused_s")
                if previous.get("open") and isinstance(paused, (int, float)) and not isinstance(paused, bool):
                    episodes[row["job_id"]] = {**previous, "paused_s": paused}
            elif row["kind"] == "job.task_hold_ended":
                if "paused_s" in previous and isinstance(data.get("pin_fail_at"), str):
                    episodes[row["job_id"]] = {**running, "fail_at": data["pin_fail_at"]}
            else:
                episodes[row["job_id"]] = {**running, "open": False}
        return episodes

    def _pin_notice_jobs(self, rows: list[dict]) -> dict[int, str]:
        """C-11.8, C-15.2: service notice id -> the job a pin's notice is about
        (`store.pin_notice_jobs`), so `notice.pending` names the job and a session
        Subfleet launched surfaces it too (C-26.13), as a message (C-15.3)."""
        return pin_notice_jobs(self.store.query, rows)

    def _pin_view(self, desktop, *, refresh: bool = True) -> dict:
        """C-11.8: what `scheduler.pin_unadmittable` reads, as a view has it: every lane
        row marked and merged as a view marks and merges it (`capacity.mark_desktop`
        with whether Claude Code uses the desktop login, `Timers.merge_lane`), as
        C-6.3's check inside a reservation does, the closures open now, and the lanes
        whose credential latched. No reading and no attempt: a pin's standing
        refusals need neither. Whether Claude Code uses the desktop login is asked
        only when a lane is the desktop's, and without `refresh` (the turn pass) it
        is the last answer read (`_desktop_answer`, unknown reading as in use), so
        this never lists the registry for a pass that places only Codex turns."""
        now = utcnow()
        lanes = [capacity.mark_desktop(dict(row), desktop=desktop) for row in self.store.lane_rows()]
        if any(lane.get("desktop") for lane in lanes):
            in_use = self._desktop_in_use() if refresh else self._desktop_answer()
            lanes = [capacity.mark_desktop(lane, desktop=desktop, desktop_in_use=in_use) for lane in lanes]
        lanes = [self.timers.merge_lane(lane) for lane in lanes]
        return {"now": now, "lanes": lanes, "closures": self.store.list_closures(active_at=now),
                "unavailable_lanes": {lane["lane_id"]: "credential-latched" for lane in lanes
                                      if capacity.credential_latched(lane)}}

    def _stuck_pin(self, job: dict, stuck: dict, holds: dict[str, dict]) -> None:
        """C-11.8: hold a job whose pinned lane can never admit it, say so once, and
        fail it once `admission.pin_grace_s` has passed with the lane still so.

        An episode begins on the first pass that finds it: one `job.pin_unadmittable`
        event, and the job waiting on `capacity` with its failure as its next check.
        Once the episode has lasted `PIN_NOTICE_AFTER_S`, the job's one notice goes
        (`_pin_notice`). A conversation turn is held and nothing more: its message is
        the person's, and the conversation carries its end (C-26.12). A job with an
        attempt still live or quarantined is never failed here: it is held until that
        attempt settles. Every clock here is read once, from `now`.

        C-11.10 (review r3 of #260, R3-1): the episode's opening and the failure each read the
        job's task hold again in their own transaction (`_task_held_at_write`), so a hold that
        committed after this look began holds the job: an episode opens all the same, its grace
        paused from the hold's start, and no job is failed on a grace its hold paused."""
        job_id, now = job["job_id"], utcnow()
        turn = job["kind"] == "turn"
        episode = self._pin_episodes.get(job_id) or {}
        if not episode.get("open"):
            grace = admission_settings(self.policy)["pin_grace_s"]
            fail_at = None if turn or grace is None else _later(now, grace)
            record = {"lane_id": stuck["lane_id"], "reasons": stuck["reasons"], "closures": stuck["closures"],
                      "since": now, "fail_at": fail_at,
                      **({"all_lanes": True} if stuck.get("all_lanes") else {})}
            with self.store.transaction("job.pin_unadmittable", job_id=job_id, lane_id=stuck["lane_id"],
                                        data=record) as tx:
                held = self._task_held_at_write(tx, job, holds, opened=record)
                if held is None:
                    tx.execute("UPDATE jobs SET state='waiting',wait_reason='capacity',next_check_at=? "
                               "WHERE job_id=? AND state IN ('queued','waiting')",
                               (fail_at or _later(now, CAPACITY_RECHECK_CEILING_S), job_id))
            self.log.warning("job %s: %s can never admit it (%s); %s", job_id,
                             "every candidate lane" if stuck.get("all_lanes") else f"pinned lane {stuck['lane_id']}",
                             render.pin_refusals(stuck),
                             render.pin_ends(fail_at) if held is None else "its grace is paused while its task is held")
            if held is not None:
                self._held_at_pin(job_id)
                return
            episode = {**episode, "open": True, "since": now, "fail_at": fail_at, "lane_id": stuck["lane_id"],
                       "all_lanes": bool(stuck.get("all_lanes"))}
            self._pin_episodes[job_id] = episode
            self._capacity_waits.pop(job_id, None)          # C-6.10: not a wait for capacity now
            self._notify()
        fail_at = episode.get("fail_at")
        failing = bool(fail_at) and now >= fail_at
        if (not failing and not turn and not episode.get("noticed")
                and _seconds_between(episode.get("since") or now, now) >= PIN_NOTICE_AFTER_S):
            episode = self._pin_notice(job, stuck, episode, now)
        if failing and not self.store.one(
                "SELECT 1 FROM attempts WHERE job_id=? AND state IN "
                "('reserved','starting','running','finalizing','quarantined')", (job_id,)):
            if not self._fail_queued(job, render.pin_failure(stuck, episode.get("since")), rc=int(Exit.NO_LANE),
                                     kind="job.pin_refused", data={**stuck, "since": episode.get("since")},
                                     holds=holds) and (holds.get(job_id) or {}).get("reason") == "task-held":
                self._held_at_pin(job_id)
                return
            self.log.warning("job %s failed: %s could never admit it (%s)", job_id,
                             "every candidate lane" if stuck.get("all_lanes") else f"pinned lane {stuck['lane_id']}",
                             render.pin_refusals(stuck))
            self._discard_fresh_worktree(job_id)
            self._pin_episodes.pop(job_id, None)
            return
        holds[job_id] = {"reason": "lanes-unadmittable" if stuck.get("all_lanes") else "pin-unadmittable",
                         "lane_id": stuck["lane_id"], "reasons": stuck["reasons"],
                         "closures": stuck["closures"], "since": episode.get("since"), "fail_at": fail_at,
                         **({"all_lanes": True, "for_good": stuck["reasons"]} if stuck.get("all_lanes") else {}),
                         **({"probe_status": stuck["probe_status"]} if stuck.get("probe_status") else {})}

    def _held_at_pin(self, job_id: str) -> None:
        """C-11.10 (R3-1): C-11.8's look at the job found its task held inside the transaction that
        would have opened its episode or failed it, which took the job instead: the episode is as
        the store now has it, its grace paused."""
        self._pin_stale.discard(job_id)
        self._sync_pin_episode(job_id)

    def _pin_notice(self, job: dict, stuck: dict, episode: dict, now: str) -> dict:
        """C-11.8: the job's one notice, to its caller's session (else the configured
        operator session, as `ping` addresses one), unless the store says one went
        already and was not withdrawn unread: a job that ran and came back, or
        outlived a restart, is not told twice. A `job.pin_noticed` event names the
        notice (id, session, creation time). With neither session there is no one to
        tell (C-15.8): the event is recorded with no notice, so the job is still
        told once, and `why` and `status.json` show its hold. The episode, as it is now."""
        job_id = job["job_id"]
        counts = self.store.one(
            "SELECT sum(kind='job.pin_noticed') AS noticed, sum(kind='job.pin_notice_withdrawn') AS withdrawn "
            "FROM events WHERE job_id=? AND kind IN ('job.pin_noticed','job.pin_notice_withdrawn')", (job_id,))
        if not (counts and (counts["noticed"] or 0) > (counts["withdrawn"] or 0)):
            session = job["caller_session"] or operator_session(self.policy)
            record = {"lane_id": stuck["lane_id"], "reasons": stuck["reasons"], "session_id": session,
                      "since": episode.get("since"), "fail_at": episode.get("fail_at"), "service_notice_id": None,
                      "created_at": now, **({"all_lanes": True} if stuck.get("all_lanes") else {})}
            if session is None:
                self.store.add_event("job.pin_noticed", job_id=job_id, lane_id=stuck["lane_id"], data=record)
            else:
                with self.store.transaction("job.pin_noticed", job_id=job_id, lane_id=stuck["lane_id"],
                                            data=record) as tx:
                    cursor = tx.execute("INSERT INTO service_notices(session_id,text,state,created_at) "
                                        "VALUES(?,?,'pending',?)",
                                        (session, render.pin_notice(job_id, stuck, episode.get("fail_at")), now))
                    record["service_notice_id"] = cursor.lastrowid
                self._notify()
        episode = {**episode, "noticed": True}
        self._pin_episodes[job_id] = episode
        return episode

    def _withdraw_pin_notice(self, tx, job_id: str, *, why: str) -> None:
        """C-11.8: inside the caller's transaction, withdraw the job's pin notice if
        nobody has been shown it yet (still `pending`): at the job's end, however it
        ended, and when its lane can admit it again, the notice is no longer true.
        Matched by id, session and creation time, so a row that reused its id is
        left alone. A `job.pin_notice_withdrawn` event records it, and a notice
        withdrawn unread does not count as the job's one (`_pin_notice`)."""
        keys = [key for (data,) in tx.execute("SELECT data_json FROM events WHERE job_id=? AND kind='job.pin_noticed'",
                                              (job_id,)) if (key := _pin_notice_key(data))]
        withdrawn = [key[0] for key in keys if tx.execute(
            "DELETE FROM service_notices WHERE notice_id=? AND session_id=? AND created_at=? AND state='pending'",
            key).rowcount]
        if withdrawn:
            tx.execute("INSERT INTO events(ts,kind,job_id,attempt_id,lane_id,data_json) VALUES (?,?,?,?,?,?)",
                       (utcnow(), "job.pin_notice_withdrawn", job_id, None, None,
                        json.dumps({"service_notice_ids": withdrawn, "why": why})))
            episode = self._pin_episodes.get(job_id)
            if episode:
                self._pin_episodes[job_id] = {**episode, "noticed": False}

    def _unstuck_pin(self, job: dict, holds: dict[str, dict]) -> dict | None:
        """C-11.8: the pinned lane could admit the job again (capacity allowing): its
        episode ends with a `job.pin_admittable` event and the job is due now, not at
        the failure its episode had set. The job, as the rest of the pass sees it, or
        None when the transaction found its task held (C-11.10, review r3 of #260, R3-1:
        a hold committed after this look began): the job is taken for the hold instead,
        its episode left open and paused for the hold's end to give back, and the pass
        looks at it no further."""
        episode = self._pin_episodes.get(job["job_id"])
        if not episode or not episode.get("open"):
            return job
        now = utcnow()
        with self.store.transaction("job.pin_admittable", job_id=job["job_id"], lane_id=episode.get("lane_id"),
                                    data={"lane_id": episode.get("lane_id"), "since": episode.get("since"),
                                          "ended_at": now}) as tx:
            if self._task_held_at_write(tx, job, holds) is not None:
                return None
            tx.execute("UPDATE jobs SET next_check_at=CASE WHEN state='waiting' THEN ? ELSE next_check_at END "
                       "WHERE job_id=? AND state IN ('queued','waiting')", (now, job["job_id"]))
            self._withdraw_pin_notice(tx, job["job_id"], why="admittable")
        self._pin_episodes[job["job_id"]] = {**self._pin_episodes.get(job["job_id"], episode), "open": False}
        self.log.info("job %s: pinned lane %s can admit it again", job["job_id"], episode.get("lane_id"))
        return {**job, "next_check_at": now} if job["state"] == "waiting" else job

    def _route_hold(self, job_id: str, next_check_at: str | None) -> dict:
        """C-6.11, C-6.12: what a route wait reports, also on passes that do not look at it."""
        record = self._route_deferrals.get(job_id) or {}
        return {"reason": "route", **{key: record[key] for key in ("error_type", "error", "deferrals") if key in record},
                "next_check_at": next_check_at}

    def _unroutable(self, job: dict, exc: Unroutable, holds: dict[str, dict]) -> None:
        """C-6.12: settle one job whose route could not be evaluated; the pass goes on.

        A `RouteError` is the job's own (its pin names several lanes, a lane and
        a model of different providers, an authorization that is not whole): no
        wait fixes it, so the job fails with the message and exit 2, as submit
        would have refused it, unless the error is one a policy edit can cause
        and the job was accepted under another policy. Anything else (bad
        capacity data, a policy that no longer knows the job's task or model, a
        defect) is not the job's and may be fixed by a restart, so the job waits
        on `route`, never terminally, rechecked 5 s out doubling to 300 s, and
        holds back no other job.
        """
        if self.stopping.is_set():
            return
        cause, job_id = exc.cause, job["job_id"]
        record = {"error_type": type(cause).__name__, "error": str(cause)[:500]}
        self._capacity_waits.pop(job_id, None)
        # A provider conflict under a policy other than the one the job was
        # accepted with is the policy edit's, not the job's: it waits.
        if isinstance(cause, scheduler.RouteError) and not (
                cause.policy_dependent and job.get("policy_hash") != self.policy_digest):
            self._route_deferrals.pop(job_id, None)
            self.log.warning("job %s refused at admission: %s", job_id, refusals.scrubbed_words(cause))
            self._fail_queued(job, f"refused at admission: {cause}", rc=int(Exit.INVALID_INPUT),
                              kind="job.route_refused", data=record)
            self._discard_fresh_worktree(job_id)
            return
        count = (self._route_deferrals.get(job_id) or {}).get("deferrals", 0) + 1
        delay = min(ROUTE_RETRY_CEILING_S, ROUTE_RETRY_BASE_S * 2 ** min(count - 1, 16))
        next_check = after(delay)
        record.update(deferrals=count, next_check_at=next_check)
        # Replaced whole, never updated in place: `why` reads it from another thread.
        self._route_deferrals[job_id] = record
        with self.store.transaction("job.route_deferred", job_id=job_id, data=record) as tx:
            taken = self._task_held_at_write(tx, job, holds)        # C-11.10 (review r3 of #260, R3-1)
            if taken is None:
                tx.execute("UPDATE jobs SET state='waiting',wait_reason='route',next_check_at=? "
                           "WHERE job_id=? AND state IN ('queued','waiting') AND cancel_requested_at IS NULL",
                           (next_check, job_id))
        if taken is not None:
            self._route_deferrals.pop(job_id, None)     # held: this deferral was never written
            return
        # The type only, as C-5.10 logs a worker's: the message is in the event and in `why`.
        self.log.warning("job %s route could not be evaluated (%d in a row, next check in %d s): %s",
                         job_id, count, delay, record["error_type"])
        holds[job_id] = self._route_hold(job_id, next_check)
        self._notify()

    def _skip_revive(self, tx, job: dict, holder: str) -> None:
        """C-23.55: a session that already holds the revive lease is skipped.

        Terminal, not queued. A revive that waits for its twin to finish would
        launch a second continuation the moment the first ended, which is the
        2026-09-04 twin with a delay.

        `failed` with rc 7 rather than `cancelled`: nobody asked to cancel it,
        and `exit_for_job` reports a cancelled job as 130 whatever its rc, which
        would hide the refusal C-17.3 numbers 7. Submit refuses the ordinary
        case; this path is the submit/admission race, and it says the same thing.
        C-3.8: the caller's transaction (admission's) records `job.revive_skipped`, naming
        the revive that holds the lease; it reserved nothing and waits for nothing.
        """
        self.store.audit_as("job.revive_skipped", {"holder": holder})
        tx.execute("UPDATE jobs SET state='failed',rc=7,wait_reason=NULL,"
                   "next_check_at=NULL,finished_at=? WHERE job_id=?",
                   (utcnow(), job["job_id"]))
        tx.execute("DELETE FROM leases WHERE holder=?", (job["job_id"],))
        earlier = self._earlier_attempt(tx, job)      # C-13.1: a retry of a revive
        self._notice(tx, job, ("failed while preparing the retry: " if earlier else "")
                     + f"skipped: session {job['caller_session']} already has a live "
                       f"revive ({holder}) holding {revive_lease_key(job['caller_session'])}" + earlier)

    @staticmethod
    def _workspace_error(exc: BaseException) -> tuple[bool, dict]:
        """(transient, record) for a workspace preparation failure (C-6.8).

        The record reaches the job's events, its hold (`why`, `status`, a turn's
        `state_reason`), `runs show` and its notice, so it holds only our own words
        (C-25.7): git's verb, its cap and how it ended, an OS error's errno and
        `os.strerror` text, and the paths the store holds. What git printed (a
        repository's own hooks and filters print there too) and any exception's own
        text go to daemon.log only, scrubbed (`refusals.scrubbed_words`; review r6 of
        #181, P1); a `SalvageError` that quotes them says what may be shown (`public`).
        """
        cause = exc.__cause__ if isinstance(exc, SalvageError) and exc.__cause__ else exc
        transient = (isinstance(exc, subprocess.TimeoutExpired) or transient_os_error(exc)
                     or (isinstance(exc, SalvageError) and exc.transient))
        if isinstance(exc, subprocess.TimeoutExpired):
            command = exc.cmd if isinstance(exc.cmd, (list, tuple)) else [str(exc.cmd)]
            verb = next((part for part in command[3:] if not str(part).startswith("-")), "git")
            message = f"git {verb} timed out after {exc.timeout:g} s"
        elif isinstance(exc, SalvageError):
            # Valid UTF-8, as C-13.1's: the record reaches an event and the job's notice,
            # which SQLite writes as strict UTF-8 (review of cda4c161, N1).
            message = exc.public if exc.public is not None else str(exc)
        elif isinstance(exc, OSError):
            message = refusals.errno_text(exc) or refusals.class_name(exc)
        elif isinstance(exc, subprocess.CalledProcessError) and type(exc.returncode) is int:
            message = f"exit {exc.returncode}"
        else:
            message = "its text is in daemon.log"
        return transient, {"error_type": refusals.class_name(cause), "error": message[:500]}

    def _hold_error(self, exc: BaseException) -> dict:
        """What a `workspace` hold says of the failure that made it: a handler
        refusal's public text (`refusals.refusal_detail`), else the C-6.8 record."""
        if isinstance(exc, AdapterError):
            return {"error_type": refusals.class_name(exc), "error": refusals.refusal_detail(exc)[:500]}
        return self._workspace_error(exc)[1]

    def _refused_job(self, job_id: str, exc: BaseException) -> str:
        """A handler refusal as the job's records keep it (its notice, an attempt's
        detail): the public text the wire would show; its own words go to daemon.log
        only, scrubbed whole (C-25.7; review r6 of #181, P1)."""
        refusals.log_detail(self.log, job_id, exc, subject="job")
        return refusals.refusal_detail(exc)

    def _workspace_failed(self, job: dict, exc: BaseException, holds: dict[str, dict] | None = None) -> bool:
        """C-6.8: a transient failure waits with backoff; anything else, or a
        transient one past `caps.workspace_retry_max`, fails with its cause.

        C-11.10 (review r3 of #260, R3-1): the transaction that would write the backoff
        reads the job's task hold first; a hold committed since the look began takes the
        job instead, and True says so (the deferral is not counted)."""
        transient, record = self._workspace_error(exc)
        count = self._workspace_deferrals.get(job["job_id"], 0) + 1
        limit = self.policy["caps"]["workspace_retry_max"]
        detail = f"{record['error_type']}: {record['error']}"
        # What the record leaves out, for daemon.log only: the cause's class, as the
        # record names it, and the error's own words, scrubbed whole.
        try:
            words = refusals.scrubbed_line(f"{record['error_type']}: {exc}")
        except Exception:                           # noqa: BLE001 - what cannot be rendered is not logged
            words = detail
        if transient and count <= limit:
            delay = min(WORKSPACE_RETRY_CEILING_S, WORKSPACE_RETRY_BASE_S * 2 ** (count - 1))
            next_check = after(delay)
            record.update(deferrals=count, retry_max=limit, next_check_at=next_check)
            with self.store.transaction("job.workspace_deferred", job_id=job["job_id"], data=record) as tx:
                taken = self._task_held_at_write(tx, job, holds)
                if taken is None:
                    tx.execute("UPDATE jobs SET state='waiting',wait_reason='workspace',next_check_at=? "
                               "WHERE job_id=? AND state IN ('queued','waiting') AND cancel_requested_at IS NULL",
                               (next_check, job["job_id"]))
            if taken is not None:
                return True
            self._workspace_deferrals[job["job_id"]] = count
            self.log.warning("job %s workspace preparation deferred %d/%d, next check in %d s: %s",
                             job["job_id"], count, limit, delay, words)
            self._notify()
            return False
        record.update(transient=transient, deferrals=count - 1)
        self.log.error("job %s workspace preparation failed: %s", job["job_id"], words)
        tail = f" after {count - 1} retries" if transient else ""
        self._fail_queued(job, f"workspace preparation failed{tail}: {detail}",
                          kind="job.workspace_failed", data=record)
        self._workspace_deferrals.pop(job["job_id"], None)
        return False

    def _folder_absent(self, job: dict, folder: str, missing: OSError, holds: dict) -> None:
        """C-8.4, C-6.8: `folder`, the one `job`'s row would name, is not there now
        (`folders.present`), and no retirement is moving a tree it is in. It takes no
        row on a spelling that may not be the folder's once it is back; like any
        workspace that could not be prepared it waits with backoff, and fails after
        `caps.workspace_retry_max` tries (a tree another tool held aside comes back,
        one that was removed does not)."""
        error = SalvageError(f"its folder {folder} is not there now "
                             f"({missing.strerror or missing}: {missing.filename or folder})", transient=True,
                             public=f"its folder {folder} is not there now ({os_error_text(missing)})")
        error.__cause__ = missing
        if self._workspace_failed(job, error, holds):
            return                                          # C-11.10: held since the door's look
        self._capacity_waits.pop(job["job_id"], None)      # C-6.10: the wait is C-6.8's now
        holds[job["job_id"]] = {"reason": "workspace", **self._workspace_error(error)[1]}

    def _fail_queued(self, job: dict, detail: str, *, rc: int = 1, kind: str = "job.failed",
                     data: dict | None = None, holds: dict[str, dict] | None = None) -> bool:
        """End a job admission will not place, with `detail` in its notice. With `holds` (a
        failure on a clock, C-11.8's grace), the transaction reads the job's task hold first and,
        if one covers the job, takes it for the hold instead (`_task_held_at_write`; review r3 of
        #260, R3-1): no job is failed because of a hold. Whether it ended the job (False: held,
        or already ended)."""
        observers = self._ending_observers(job["job_id"])     # C-5.9, before the transaction
        with self.store.transaction(kind, job_id=job["job_id"], data=data) as tx:
            if holds is not None and self._task_held_at_write(tx, job, holds) is not None:
                return False
            job = self._job(job["job_id"])
            if job["state"] in TERMINAL:
                return False
            state, rc = ("cancelled", 130) if job["cancel_requested_at"] else ("failed", rc)
            tx.execute("UPDATE jobs SET state=?,rc=?,finished_at=?,wait_reason=NULL,next_check_at=NULL WHERE job_id=?",
                       (state, rc, utcnow(), job["job_id"]))
            retained = self._release_ending(tx, job["job_id"], None, observers)      # C-5.5
            # C-13.1, C-15.1: a job with an attempt behind it was preparing its retry.
            earlier = self._earlier_attempt(tx, job)
            self._notice(tx, job, (f"{state} while preparing the retry: " if earlier else "") + detail + earlier
                         + retained)
        self._notify()
        return True

    def _forget_pending(self, aid: str) -> None:
        with self._busy_lock:
            self._pending_launches.discard(aid)
            self._pending_version += 1

    def _launch(self, a: dict) -> None:
        # Keep our place in admission order until we decide QoS or abandon the launch.
        # A transient lookup failure leaves the reservation for the paced retry.
        job = self._job(a["job_id"])
        with contextlib.ExitStack() as pending:
            pending.callback(self._forget_pending, a["attempt_id"])
            self._launch_attempt(a, job, pending)

    def _launch_attempt(self, a: dict, job: dict, pending: contextlib.ExitStack) -> None:
        if job["cancel_requested_at"]:
            self._unlaunched(a, "cancelled-before-launch")
            return
        # C-12.12: a queued dispatch/resume, retry or recovered job may have
        # been accepted under another policy. Refuse before any provider
        # processes start; never turn the request into a plain writer.
        if job.get("full_access"):
            try:
                self._refuse_full_access_policy(job["task"], resume=True)
            except AdapterError as exc:
                self._launch_failure(a, f"{exc.reason}: {self._refused_job(a['job_id'], exc)}", rc=exc.code)
                return
        adir = attempt_dir(self.root, a["job_id"], a["seq"])
        adir.mkdir(mode=0o700, exist_ok=True)
        lane = self.store.get_lane(a["lane_id"])
        adapter = self._adapter(lane.provider)
        evidence = json.loads(a["evidence_json"] or "{}")
        if job["kind"] != "turn" and evidence.get("run_folder"):
            # Use the folder whose reader row was reserved, even if the caller
            # replaces the submitted path again before the provider launches.
            field = "worktree" if job.get("worktree") else "workdir"
            job = {**job, field: evidence["run_folder"]}
        model = self.policy["models"][evidence["model_short"]]
        prompt_path = Path(job["prompt_path"])
        prepared_path = prompt_path.with_name("prompt.prepared.md")
        if prepared_path.is_file():
            prompt_path = prepared_path
        if a["seq"] > 1 and job["sandbox"] == "workspace-write":
            refs = self.store.query("SELECT path FROM artifacts JOIN attempts USING(attempt_id) WHERE job_id=? AND role='salvage' ORDER BY seq", (job["job_id"],))
            suffix = f"\n\nContinue from checkpoint {evidence.get('baseline_commit')}. Preserved snapshots: {', '.join(r['path'] for r in refs) or 'none'}.\n"
            prompt = read_regular(prompt_path) + suffix.encode()
            prompt_path = adir / "prompt.md"
            self._publish("prompt", prompt_path, prompt)
        turn_block = ((self._read_json(self.root / "jobs" / job["job_id"] / "manifest.json") or {}).get("turn")
                      if job["kind"] == "turn" else None)
        try:
            if job["sandbox"] == "workspace-write" and not (turn_block and turn_block.get("allow_main")):
                # Close the reservation-to-launch window as well: the caller
                # can switch an in-place checkout after its attempt is reserved.
                if job.get("push_branch") is not None:
                    host_push.validate_write_location(Path(job.get("worktree") or job["workdir"]))
                    # C-8.5: a bundle left by earlier work is never taken for this attempt's.
                    host_push.clear_bundle(self._push_root(job))
                else:
                    validate_writable_workdir(job.get("worktree") or job["workdir"], timeout_s=self.policy["caps"]["workspace_git_timeout_s"])
            self._validate_home(lane)
            credential_env = self._credential_environment(lane)
            try:
                tmpdir = env_value(self._prepare_attempt_tmpdir(a))
            except OSError as exc:
                # C-12.10: no scratch, no launch. ENOSPC or EACCES ends the attempt
                # with its reason instead of leaving it reserved under backoff.
                self.log.error("attempt %s TMPDIR allocation failed: %s", a["attempt_id"], refusals.scrubbed_words(exc))
                self._launch_failure(a, f"attempt TMPDIR could not be allocated: {refusals.fixed_error(exc)}")
                return
            credential_env = {**credential_env, "TMPDIR": tmpdir}
            spec = self._spec(job, workdir=self._launch_dir(job, lane.provider), prompt_path=str(prompt_path))
            from .review_publish import publish_hook, publishing_denied
            guard_override = None if spec.isolated_review or job["kind"] == "turn" else self._guard_override(
                adapter, lane, spec.workdir, self._guard_recorder(lane, spec.workdir, adir), self.root,
                env=self._provider_environment.assemble(credential_env, provider=lane.provider), env_pass=credential_env,
                # C-12.3: a review's Codex launch judges every command with the publish rule.
                publish_command=(publish_hook(self.root) if publishing_denied(spec)
                                 and lane.provider == "codex" else None))
            resume = None
            if turn_block is not None:
                guard = None
                if lane.provider == "codex":
                    guard = self._guard_override(adapter, lane, spec.workdir, self._guard_recorder(lane, spec.workdir, adir),
                                                 self.root, full=True,
                                                 env=self._provider_environment.assemble(credential_env, provider=lane.provider), env_pass=credential_env)
                launch = self.conversations.launch(job, a, lane, credential_env, adir, model["id"], guard)
            elif job["kind"] == "resume":
                manifest = self._read_json(self.root / "jobs" / job["job_id"] / "manifest.json") or {}
                resume = manifest.get("resume")
                if not resume or not self._resume_lane(resume["lane_id"], lane) or resume["model_id"] != model["id"]:
                    raise AdapterError("resume source identity is missing or does not match this attempt",
                                       fix="resubmit the resume from the original job", reason="resume-identity-mismatch")
            if turn_block is not None:
                pass
            elif resume or (job["kind"] == "revive" and job["caller_session"]):
                # C-23.54: a revive is an ordinary submission, but the launch it
                # asks for is `--resume <session id>` — continuing the session
                # named by `caller_session`, which for a revive IS the session
                # being revived. `build_launch` would start a NEW conversation
                # under a fresh `--session-id`, which looks like a revive and is
                # not one. The model entry's effort is pinned as on a fresh
                # launch (C-12.4, D-EFFORT-ENV1).
                launch = adapter.resume_launch(spec, a["attempt_id"], adir, lane,
                                               credential_env, resume["native_session_id"] if resume else job["caller_session"],
                                               prompt_path, guard_override, model["id"], effort=model.get("effort"))
                if launch is None:
                    raise AdapterError(
                        f"{lane.provider} cannot resume a session in place", code=7,
                        fix="use `subfleet sessions handoff` to continue this session", reason="resume-provider",
                        details={"provider": lane.provider})
            else:
                launch = adapter.build_launch(spec, a["attempt_id"], adir, lane, credential_env,
                                              model["id"], model.get("effort"), prompt_path, guard_override)
        except AdapterError as exc:
            self._launch_failure(a, self._refused_job(a["job_id"], exc), rc=exc.code)
            return
        except SalvageError as exc:
            # C-6.8: the main/master re-check did not finish. Launching anyway
            # would skip it, so nothing is launched. A transient failure (a
            # timeout, EMFILE or ENOMEM, a git killed by a signal) says nothing
            # about the checkout, so the attempt ends as one whose guardian could
            # not be started does, and the job is queued again while it has
            # attempts left: its next admission asks again, after C-6.8's backoff
            # (`_defer_after_launch`).
            # As a spawn error it was classified `unknown`, which is never
            # retried, and ended the job (review of ceacf18b, P3-5).
            # The attempt's detail and notice keep C-6.8's record; git's words go to daemon.log only.
            self.log.error("attempt %s workdir branch check failed: %s", a["attempt_id"], refusals.scrubbed_words(exc))
            said = self._workspace_error(exc)[1]["error"]
            if exc.transient:
                self._unlaunched(a, f"{LAUNCH_CHECK_UNFINISHED} {said}", deferred=exc)
            else:
                self._launch_failure(a, f"workdir branch check failed: {said}", rc=int(Exit.OPERATIONAL))
            return
        has_shell = launch_has_shell(lane.provider, spec.sandbox)
        if job_needs_shell(self.policy, job) and not has_shell:
            self._unlaunched(a, f"needs a shell: {model['id']} runs {job['sandbox']} jobs without one")
            return
        from .review_publish import protect_launch
        launch = protect_launch(spec, launch, adir)
        launch, refused = self._publish_self_test(lane, launch, a)
        if refused is not None:
            self._launch_failure(a, self._refused_job(a["job_id"], refused), rc=refused.code)
            return
        self._record_launch(a["attempt_id"], lane.provider, spec.sandbox, bool(launch.notes.get("publish_denied")))
        self._launches[a["attempt_id"]] = launch
        safe_launch = dataclasses.asdict(launch)
        safe_launch.pop("env_add")
        self._publish("launch", adir / "launch.json", json_bytes(safe_launch))
        self._publish("lane-log", adir / "lane.log", b"")
        env = self._launch_environment(lane, launch)
        env["TMPDIR"] = tmpdir
        env.update(SUBFLEET_JOB=a["job_id"], SUBFLEET_ATTEMPT=a["attempt_id"], SUBFLEET_ROOT=str(self.root))  # C-5.1 markers
        env.update(self._push_environment(job))
        # The guardian starts in package_root, so `-m` finds Subfleet without
        # altering an explicitly authorized provider PYTHONPATH.
        provider_env_args = guardian_pass_args(env)
        package_root = str(Path(__file__).resolve().parent.parent)
        # C-5.1, D-QOS-BOOKED1: decided at this launch, from the policy and the caller
        # ancestry as they are now; only an honoured request asks for `inherit`. Read
        # before the launch gate is made, so a failed read leaves no descriptor open.
        try:
            qos, qos_reason = self._launch_qos(job, a)
        except (sqlite3.OperationalError, OSError):
            # No gate yet. A read failed or the writer rolled back. Leave this
            # reservation to the same worker's paced retry (C-5.10).
            pending.pop_all()
            raise
        if scheduler.requested_qos(job) == "default":
            self.log.info("attempt %s: %s", a["attempt_id"], qos_reason)
        read_fd, write_fd = procs.pipe_above_stdio()
        command = [sys.executable, "-m", "subfleet.guardian", "--attempt-dir", str(adir),
                   "--cwd", launch.cwd, "--stdout-path", launch.stdout_path,
                   "--stderr-path", launch.stderr_path, "--launch-fd", str(read_fd)]
        if launch.stdin_path:
            command += ["--stdin-path", launch.stdin_path]
        if turn_block is not None:
            from .relay import socket_path
            command += ["--control-socket", str(socket_path(self.root, a["attempt_id"])),
                        "--relay-peer-lock", str(self.root / "daemon.lock")]
        if self.guardian_start_delay_s:
            command += ["--start-delay-s", str(self.guardian_start_delay_s)]
        command += [*guardian_qos_args(qos), *provider_env_args, "--", *launch.argv]
        child = None
        try:
            child, root = self._spawn_guardian(command, env, read_fd, package_root)
            self._children[a["attempt_id"]] = child
            # ps can miss a pid for a few milliseconds after fork, and it is
            # slow under load; retry briefly while the guardian is alive. The
            # gate byte is not written until identity is recorded (C-5.2, C-5.3).
            started = procs.proc_start_retry(child.pid, tries=8, delay_s=0.25,
                                             alive=lambda: child.poll() is None)
            if not started:
                rc = child.poll()
                raise procs.InspectionError(
                    f"guardian exited before identity (rc={rc})" if rc is not None
                    else "guardian identity is absent after 2 s")
            boot = procs.boot_id()
            with self.store.transaction("attempt.starting", job_id=a["job_id"], attempt_id=a["attempt_id"]) as tx:
                if job["kind"] == "turn" and tx.execute("SELECT cancel_requested_at FROM jobs WHERE job_id=?",
                                                        (a["job_id"],)).fetchone()[0]:
                    # Review IR-2: a message withdrawn during launch never starts.
                    raise procs.InspectionError("cancelled during launch")
                tx.execute("UPDATE attempts SET state='starting',guardian_pid=?,pgid=?,boot_id=?,proc_start=?,native_session_id=?,started_at=? WHERE attempt_id=? AND state='reserved'",
                           (child.pid, child.pid, boot, started, launch.native_session_id, utcnow_ms(), a["attempt_id"]))
                if root:
                    # D-CEN1: committed with the identity, before the gate opens, so
                    # every census of this attempt, after a restart too, has its root.
                    row = tx.execute("SELECT evidence_json FROM attempts WHERE attempt_id=? AND state='starting'",
                                     (a["attempt_id"],)).fetchone()
                    if row is not None:
                        evidence = json.loads(row[0] or "{}")
                        evidence["responsible_root"] = root
                        tx.execute("UPDATE attempts SET evidence_json=? WHERE attempt_id=?",
                                   (json.dumps(evidence), a["attempt_id"]))
            os.write(write_fd, b"1")
        except (OSError, procs.InspectionError) as exc:
            # Closing the gate guarantees an unrecorded guardian cannot launch.
            os.close(write_fd)
            write_fd = -1
            # D-KILL4: and it ends at once on the end-of-file (127). Reap it, by
            # this daemon's own unreaped handle, before the attempt ends and its
            # job may retry, so no earlier guardian outlives the retry's start.
            self._reap_gated(child)
            # The attempt's detail and notice name an OS error by class and errno
            # (C-25.7); procs' own messages are ours. Its words go to daemon.log.
            self.log.error("attempt %s guardian identity unavailable: %s", a["attempt_id"], refusals.scrubbed_words(exc))
            said = refusals.fixed_error(exc) if isinstance(exc, OSError) else f"{refusals.class_name(exc)}: {exc}"
            self._unlaunched(a, f"guardian-identity-unavailable: {said}")
            return
        finally:
            os.close(read_fd)
            if write_fd >= 0:
                os.close(write_fd)
        now = time.monotonic()
        self._starting_deadlines[a["attempt_id"]] = now + self.start_grace_s
        self.__dict__.setdefault("_starting_first_look", set()).discard(a["attempt_id"])
        # C-5.12: first inspected with a table read after its guardian started,
        # which shows the guardian. Due as it first asked, it was usually given
        # a table another attempt had read before the guardian existed, and paid
        # for a fresh `liveness` and a table of its own to record its group.
        self._inspect_next[a["attempt_id"]] = now + self.inspect_interval_s
        self._boundary("starting", a["job_id"], a["attempt_id"])

    @staticmethod
    def _reap_gated(child) -> None:
        """Wait briefly for a guardian whose gate closed unopened, then end it by
        its handle: the pid is this daemon's unreaped child, so it is not reused."""
        if not callable(getattr(child, "wait", None)):
            return
        try:
            child.wait(timeout=GATED_REAP_S)
        except subprocess.TimeoutExpired:
            with contextlib.suppress(OSError):
                child.kill()
            with contextlib.suppress(subprocess.TimeoutExpired, OSError):
                child.wait(timeout=GATED_REAP_S)
        except OSError:
            pass

    def _launch_failure(self, a: dict, detail: str, *, rc: int = 127) -> None:
        adir = attempt_dir(self.root, a["job_id"], a["seq"])
        adir.mkdir(mode=0o700, exist_ok=True)
        self._publish("exit", adir / "exit.json", json_bytes({"rc": rc, "signal": None, "wall_s": 0, "child_pid": None,
                      "finished_at": utcnow(), "spawn_error": detail}))
        self._begin_finalizing(a, self._read_json(adir / "exit.json"))

    @staticmethod
    def _read_json(path: Path) -> dict | None:
        """An attempt's or a job's JSON record, or None when there is none. Only a
        regular file is read: a FIFO put where one belongs (a running agent can name
        its attempt's directory) had held `_process_attempt`, and the workers pool
        Daemon.close() waits for, in open(); it is no record."""
        try:
            return json.loads(read_regular(path))
        except (FileNotFoundError, NotRegularFile):
            return None

    def _process_attempt(self, aid: str) -> object:
        """One pass over a live attempt. A skipped retry, start grace wait or
        paced-out cwd census preserves the worker's count (C-5.10, C-5.11)."""
        a = self.store.get_attempt(aid)
        if not a or a["state"] not in LIVE:
            self._inspect_next.pop(aid, None)
            self._inspect_retry.discard(aid)
            self.__dict__.get('_last_observed_alive_write', {}).pop(aid, None)
            return None
        if imported_external(a):
            return None                     # v1 still owns it (principle 3): the loop's check, again
        child = self._children.get(aid)
        if child and child.poll() is not None:
            self._children.pop(aid, None)
        if a["state"] == "reserved":
            if aid in self._pending_launches:
                self._launch(a)
            else:
                self._unlaunched(a, "reserved-no-launch")
            return
        job = self._job(a["job_id"])
        adir = attempt_dir(self.root, a["job_id"], a["seq"])
        if a["state"] == "finalizing":
            return self._finalize(a)
        start = self._read_json(adir / "start.json")
        if start and (self.policy.get("admission") or {}).get("normal_qos") and self._qos_survivor(a):
            self._observe_survivor_qos(aid, start)
        receipt = self._read_json(adir / "exit.json")
        if start and a["state"] == "starting":
            with self.store.transaction("attempt.running", job_id=a["job_id"], attempt_id=aid) as tx:
                tx.execute("UPDATE attempts SET state='running',guardian_pid=?,pgid=?,boot_id=?,proc_start=?,started_at=COALESCE(started_at,?) WHERE attempt_id=? AND state='starting'",
                           (start["guardian_pid"], start["pgid"], start["boot_id"], start["proc_start"], start["started_at"], aid))
            self._start_landed(a)
            self._starting_deadlines.pop(aid, None)
            self.__dict__.setdefault("_starting_first_look", set()).discard(aid)
            self._boundary("running", a["job_id"], aid)
            a = self.store.get_attempt(aid)
        if job["kind"] != "turn" and a["state"] in ("starting", "running"):
            self._read_answer(a, adir)          # C-6.14: files only, paced; never raises
        if receipt:
            self._begin_finalizing(a, receipt)
            return
        if job["cancel_requested_at"]:
            if job["kind"] == "turn" and self.conversations.stop(
                    a, job, "wall-limit" if a["killed_by"] == "max_wall_s" else "operator-kill"):
                return      # D-13, IR-4: the provider is stopped first; containment follows
            self._kill_attempt(a)
            return
        # C-5.12: everything above is files and rows, read on every pass the
        # control loop offers (C-5.11 says which: every tick it has work). What
        # follows asks the operating system, so a healthy attempt is inspected
        # once per interval, from one process table shared by every attempt.
        # It falls due again when the table it was given expires, which is when
        # a new one may be read: timed from before the read, the next inspection
        # fell just short of that and took the same table again.
        now = time.monotonic()
        due = self._inspect_next.get(aid, now)
        # C-5.11: until an inspection that raised has been repeated to its end,
        # a pass that does not inspect is no recovery, so C-5.10's count stands.
        retry = aid in self._inspect_retry
        if now < due:
            # Start grace's census can raise outside the inspection below.
            return DEFERRED if retry or a["state"] == "starting" else None
        try:
            inspected = self._inspect_running(a, adir, due)
        except BaseException:
            # A pass that raised must be retried in full, not skipped at the
            # gate: a skipped pass returns normally, and C-5.10 would count it
            # as recovery and start its backoff over.
            self._inspect_next.pop(aid, None)
            self._inspect_retry.add(aid)
            raise
        if inspected is DEFERRED:
            return DEFERRED
        if inspected:
            self._inspect_retry.discard(aid)
            # Inspection may have settled a loss or read a newly arrived receipt.
            # Only a provider still confirmed running can spend the wall now.
            a = self.store.get_attempt(aid)
            if self._enforce_wall(a, self._job(a["job_id"])):
                a = self.store.get_attempt(aid)
                job = self._job(a["job_id"])
                if job["kind"] == "turn" and self.conversations.stop(a, job, "wall-limit"):
                    return
                self._kill_attempt(a)
                return
            a = self.store.get_attempt(aid)
            if a["state"] not in ("starting", "running"):
                return  # The fresh wall preflight may itself have found the exit.
        if a["state"] == "starting":
            if aid not in self._starting_deadlines:
                self.__dict__.setdefault("_starting_first_look", set()).add(aid)    # a restarted daemon's first look
            deadline = self._starting_deadlines.setdefault(aid, time.monotonic() + self.start_grace_s)
            if time.monotonic() < deadline or not self._cwd_census_due(a):
                return DEFERRED
            began = time.monotonic()
            census = self._contain(a)
            # The guardian writes start.json, runs the provider, writes exit.json
            # and exits, so the receipts can land while the census runs, and a
            # census that then finds nothing is an attempt that finished. Read
            # before them, it released a provider that had exited 0 to run again
            # (C-4.2). The next tick takes them from the top, and takes only a
            # receipt that reads as a value (as above): one that merely exists,
            # holding `{}` or `null`, left the attempt here, taking a census on
            # every tick.
            landed = self._read_json(adir / "start.json")
            if landed or self._read_json(adir / "exit.json"):
                if landed:
                    self._start_landed(a)
                return
            # D-QUAR-START1 (a): a guardian alive, running and verified by its recorded
            # identity, the census's only member, is slow, not lost (2026-10-26, under load):
            # it has until `start_grace_max_s`, looked at again at the census's pacing.
            if self._start_extends(a, census, deadline):
                return
            # D-QUAR-START1 (b): the abandon is written, and start.json read for the last
            # time, before anything ends the attempt or signals it (`_abandon_start`). With
            # none, the guardian can never launch; with one, it may have, and `_kill_attempt`
            # contains it as launched.
            if census.containment_empty and self._abandon_start(a, "starting-no-receipt"):
                if self._cwd_wait(a, census, began=began):
                    return
                self._unlaunched(a, "starting-no-receipt", census=census)
            else:
                # D-KILL4: a guardian alive past start grace (stopped before its
                # start.json, 2026-10-20: it later ran its provider for 56 min
                # beside the job's rerun) is contained before anything follows:
                # the kill protocol, then a loss on verified empty (which a
                # read-only job retries, C-4.5), else quarantine. No retry is
                # reserved while this attempt's census is non-empty.
                # Fix 1 (P2): with no start.json the guardian has launched nothing, and
                # its TERM is a no-op by design: its group is KILLed at once, and it is
                # never continued, which would only resume its launch.
                self._kill_attempt(a, lost=True, reason="start grace expired without a receipt",
                                   census=census, unlaunched=True)
            return
        return None if inspected else DEFERRED if retry else None

    def _start_extends(self, a: dict, census: procs.Containment, deadline: float) -> bool:
        """D-QUAR-START1 (a), C-4.2: does an expired start grace wait longer for this attempt?

        Only while all of these hold: the census is verifiable, or unverifiable only
        because the marker reads of processes other than the guardian failed (D4, below);
        its only member is the attempt's guardian, by its recorded identity (pid, boot,
        start), beside at most the identity readers it starts (D4, below); that guardian is
        not stopped (ps state `T`); and the deadline began (at
        launch, or at this daemon's first look after a restart) less than
        `start_grace_max_s` ago. Python start-up, the launch gate and the identity reads
        all come before `start.json`, and under load 60 to 100 on 2026-10-26 a guardian
        took about 31 s to its provider: killed at 10 s, its attempt was lost and its job
        run again. A stopped guardian (2026-10-20, review r2's P3-1), a census that cannot
        vouch for it, or anything else in the census never extends, and past the bound the
        existing branch runs unchanged. The caller looks again at the census's own pacing
        (C-5.12); the first extension is recorded as `attempt.start_extended`.

        D4 (2026-10-27): every census reads every process's marker, and on a loaded host a
        newborn refuses the read in its first milliseconds: 20 of 900 whole-host passes at
        load 19 to 43 met one, and at load 94 to 101 the extension ended at
        such a census in 5 of 6 runs of `test_quar_start1_daemon.py`, and the guardian, alive
        and still starting, was KILLed. That census still vouches for the guardian: the
        group, the walk, the responsibility source, the identities and the guardian's own
        marker were all read; only whether the unread processes carry the attempt's marker
        is unknown. An extension needs no more. It signals, ends and releases nothing, and
        is bounded: it defers the branch below, which takes its own census when it runs,
        and no unverifiable census is ever `containment_empty`. Nor should an unread process carry
        it: before `start.json` the guardian has launched nothing, and the identity readers
        it starts (`procs._read`'s `sysctl` and `ps`) run with the four names `_read` sets,
        not its markers. A failed read of the guardian's own marker, or any other error,
        never extends.

        Those identity readers are the guardian's only children before `start.json`, and a
        census taken while one runs (about 14 ms a start at load 31, longer under load) has
        it in the guardian's group and walk, and as its responsibility member. So the
        guardian's members may also include its direct children in its own group, not
        stopped, that the census did not find marked (`_identity_readers`): a marked child,
        a grandchild, a child in a group of its own and anything the table does not shape
        still never extend. The `start.json` read after the census shows none of them was
        the provider, which the guardian starts only after publishing it."""
        bound = getattr(self, "start_grace_max_s", START_GRACE_MAX_S)
        if time.monotonic() >= deadline - self.start_grace_s + bound:
            self.log.info("start grace of %s not extended: past %ss", a["attempt_id"], bound)
            return False
        guardian = a.get("guardian_pid")
        found = census.identities.get(guardian) if guardian else None
        state = str((census.shapes.get(guardian) or {}).get("stat") or "") if guardian else ""
        unread = census.markers_unread if census.only_markers_unread else None
        readers = self._identity_readers(a, census)
        if ((census.unverifiable and (unread is None or guardian in unread)) or census.held_pids
                or census.live_pids - readers != {guardian} or found is None
                or found.proc_start != a.get("proc_start")
                or str(found.boot_id or "").lower() != str(a.get("boot_id") or "").lower()
                or not state or state.startswith(("T", "Z"))):
            # Pids and error texts only: what a later run needs to see why a start ended.
            self.log.info("start grace of %s not extended: errors %s, members %s, readers %s, guardian state %r",
                          a["attempt_id"], list(census.errors), sorted(census.live_pids), sorted(readers), state)
            return False
        if unread or readers:
            self.log.debug("start grace of %s extended; marker reads failed for %s, identity readers %s",
                           a["attempt_id"], sorted(unread or ()), sorted(readers))
        if not self.store.one("SELECT 1 FROM events WHERE attempt_id=? AND kind='attempt.start_extended'",
                              (a["attempt_id"],)):
            self.store.add_event("attempt.start_extended", job_id=a["job_id"], attempt_id=a["attempt_id"],
                                 data={"guardian_pid": guardian, "start_grace_s": self.start_grace_s,
                                       "start_grace_max_s": bound,
                                       **({"markers_unread": sorted(unread)} if unread else {}),
                                       **({"identity_readers": sorted(readers)} if readers else {})})
        return True

    @staticmethod
    def _identity_readers(a: dict, census: procs.Containment) -> frozenset[int]:
        """D-QUAR-START1 (D4): the census members a starting guardian's own identity readers
        could be: its direct children (by the table's ppid) in its recorded group and among
        the census's group members, with a state that is neither stopped nor a zombie, that
        the census did not find marked. A child with no state is refused, as the guardian
        with none is: `ps` prints one for every row, so an empty one is a row not read. A
        child with a marked descendant is not one of the guardian's members alone: that
        descendant is a member no rule here admits. Only start grace's extension asks."""
        guardian = a.get("guardian_pid")
        group = a.get("pgid") or guardian
        if not guardian:
            return frozenset()
        return frozenset(
            pid for pid in census.live_pids - {guardian}
            if (shape := census.shapes.get(pid)) is not None
            and shape.get("ppid") == guardian and shape.get("pgid") == group and pid in census.group_pids
            and (stat := str(shape.get("stat") or "")) and not stat.startswith(("T", "Z"))
            and pid not in census.marker_pids)

    def _abandon(self, a: dict, detail: str) -> Path:
        """D-QUAR-START1 (b): publish the attempt folder's `abandon.json`, `{"at", "reason"}`
        with `reason` the detail the attempt ends with, unless it is there already. A
        marker that cannot be written raises: nothing is ended, and the worker retries
        (C-5.10). It lives only in the attempt folder, and only the guardian reads it."""
        adir = attempt_dir(self.root, a["job_id"], a["seq"])
        marker = adir / ABANDON_NAME
        try:
            marker.lstat()
        except FileNotFoundError:
            adir.mkdir(mode=0o700, parents=True, exist_ok=True)
            self._publish("abandon", marker, json_bytes({"at": utcnow_ms(), "reason": detail}))
        return adir

    def _abandon_start(self, a: dict, detail: str) -> bool:
        """D-QUAR-START1 (b), C-4.2: the daemon's half of the abandon handshake, before it
        ends or signals an attempt that has no `start.json` (start grace, a cancel or the
        wall while starting, a daemon restart's recovery, which is start grace's). First
        `abandon.json` is written (`_abandon`), and only then is `start.json` read, for
        the last time. True when there is none: the guardian publishes `start.json`
        before it looks for the marker, and looks before it spawns (`guardian.abandoned`),
        so it can never start the provider, and the attempt ends unlaunched. False when
        there is one: it may have launched, and is contained as launched. Each side
        writes its own file before it reads the other's, so at least one sees the other."""
        adir = self._abandon(a, detail)
        start = self._read_json(adir / "start.json")
        if start:
            self._start_landed(a)
        return not start

    def _start_landed(self, a: dict) -> None:
        """Review r3 of #250, check 5: `START_GRACE_MAX_S` rests on one incident, so the
        first read that finds the `start.json` of an attempt start grace extended
        (`attempt.start_extended`) is recorded, once, as `attempt.start_landed`: the
        `seconds` from the deadline's start to that read, and `deadline_start`, `launch`
        or `restart` when the deadline began at this daemon's first look after a restart
        (it lives in daemon memory; found at that first look, 0 s). The daemon keeps no
        count of extensions. An attempt never extended records nothing, and nothing the
        daemon does depends on the record."""
        aid = a["attempt_id"]
        if (not self.store.one("SELECT 1 FROM events WHERE attempt_id=? AND kind='attempt.start_extended'", (aid,))
                or self.store.one("SELECT 1 FROM events WHERE attempt_id=? AND kind='attempt.start_landed'", (aid,))):
            return
        deadline = self._starting_deadlines.get(aid)
        seconds = 0.0 if deadline is None else time.monotonic() - (deadline - self.start_grace_s)
        restarted = deadline is None or aid in self.__dict__.get("_starting_first_look", ())
        self.store.add_event("attempt.start_landed", job_id=a["job_id"], attempt_id=aid,
                             data={"seconds": round(seconds, 3), "deadline_start": "restart" if restarted else "launch",
                                   "start_grace_s": self.start_grace_s,
                                   "start_grace_max_s": getattr(self, "start_grace_max_s", START_GRACE_MAX_S)})

    def _inspect_running(self, a: dict, adir: Path, due: float) -> object:
        """The paced half of `_process_attempt` (C-5.12): is the guardian still ours?

        False when it could not say this time (another attempt's read is running,
        or the table, its boot identity or the guardian cannot be read), which a
        retry after a raise must not count as recovery (C-5.11). DEFERRED when
        the guardian is gone but the loss census is not due yet."""
        aid = a["attempt_id"]
        shared = self._process_table(due)
        if shared is None:
            # Another attempt's `ps` is running: ask again next tick, still due
            # from when it fell due (a recovered attempt, from now), so that it
            # may be given that read.
            self._inspect_next.setdefault(aid, due)
            return False
        table, self._inspect_next[aid] = shared
        if table is None:
            # This interval's read failed. Asking about the guardian singly would
            # cost a capped read per running attempt, which is the outage cost
            # the shared read exists to ration, and a guardian that cannot be
            # inspected decides nothing anyway (C-4.2, C-5.5).
            self.log.debug("process table unreadable; %s not inspected this interval", aid)
            return False
        try:
            # C-5.3's legacy match too: a guardian recorded with `kern.boottime`
            # seconds (its UUID `sysctl` failed once at start) is shown alive when
            # the table's one read of those seconds matches, as `liveness` would
            # say, and is recorded from this table, not asked about singly.
            shown = table.is_process(a["guardian_pid"], a["boot_id"], a["proc_start"], legacy=True)
        except procs.InspectionError:
            # The table's boot identity (or the seconds a legacy record needs)
            # could not be read, once for every attempt that asks; asked singly,
            # the guardian would need the same read.
            self.log.debug("boot identity unreadable; %s not inspected this interval", aid)
            return False
        if shown:
            self._record_owned(a, table)
            return True  # Re-adopted solely by receipt identity, not parentage.
        # A shared table can say "alive" and nothing else: a guardian it does
        # not show is asked about afresh before anything is decided from it.
        alive = procs.liveness(a["guardian_pid"], a["boot_id"], a["proc_start"])
        if alive == "alive":
            try:
                self._record_owned(a, procs.snapshot())
            except procs.InspectionError:
                return False
            return True
        if alive == "unknown":
            # ps failed or timed out (load, or an inspection outage). A guardian
            # that cannot be inspected is neither dead nor an escape; nothing is
            # decided from it this tick (C-4.2, C-5.5).
            self.log.debug("guardian liveness of %s unknown this tick", aid)
            return False
        # The guardian writes exit.json and then exits, so a receipt can appear
        # between the read above and the liveness check: a dead guardian with a
        # receipt is the normal end of an attempt, not a loss (C-4.2).
        receipt = self._read_json(adir / "exit.json")
        if receipt:
            self._begin_finalizing(a, receipt)
            return True
        if a["state"] == "starting":
            return False  # The start grace, below inspection, still owns an absent launch.
        # C-5.9: a loss whose census finds only cwd holders waits for them as
        # finalization does, at one census per due inspection. Both the census
        # and `_lost` wait for the attempt's cwd clock, and `_finalize` decides
        # from this census instead of taking a second (review r3 of #240, P3: two
        # censuses a pass, and an `attempt.lost_end` on each). The clock runs from
        # when this inspection fell due, so the next one finds the census due.
        if not self._cwd_census_due(a):
            return DEFERRED
        census = self._contain(a)
        if not census.containment_empty:
            self._kill_attempt(a, lost=True)
        else:
            self._lost(a, census=census, began=due)
        return True

    def _spawn_guardian(self, command: list[str], env: dict[str, str], read_fd: int, package_root: str):
        """C-5.1, D-CEN1: start a guardian (an attempt's, a probe's or a re-enrolment's) as
        its own responsible process, and return it with the root to record beside its
        identity: `{"pid", "unique_id"}`, or None when this macOS cannot disclaim, in
        which case its censuses keep three sources. Only the guardian is disclaimed: the
        provider it starts names it. Disclaim only from a self-responsible daemon;
        terminal-started daemons preserve their inherited privacy attribution."""
        env = {**env, "SUBFLEET_EXIT_SETTLE_S": str(getattr(self, "exit_settle_s", EXIT_SETTLE_S))}
        child = spawn_guardian(command, disclaim=getattr(self, "_disclaim_guardians", True),
                               env=env, cwd=package_root, pass_fds=(read_fd,),
                               stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                               stderr=subprocess.DEVNULL, close_fds=True)
        root = None
        if isinstance(child, procs.Spawned):
            try:
                root = procs.responsibility_root(child.pid)
            except procs.InspectionError:
                pass
            if root is None:
                # posix_spawn accepted the disclaim attribute. A failed metadata
                # read must not silently downgrade this attempt to three sources.
                root = {"pid": child.pid, "unique_id": None}
        if root is None and not self._unrooted_logged:
            self._unrooted_logged = True
            self.log.warning("guardian %s started without a responsibility root (disclaim available: %s); "
                             "censuses of what it starts read three sources (C-5.5, D-CEN1)",
                             child.pid, procs.disclaim_available())
        return child, root

    def _contain(self, a: dict):
        """C-5.5: one identity/bounds path for every deciding census, probes too."""
        probe = a.get("directory")
        directory = Path(probe) if probe else attempt_dir(self.root, a["job_id"], a["seq"])
        # A probe's start file is only a fallback. Its guardian publishes it
        # after the daemon saves the identity in the probe record.
        start_path = directory / "start.json"
        start = (Daemon._read_probe_json(start_path)[0] if probe else self._read_json(start_path)) or {}
        receipt_path = directory / "exit.json"
        receipt = (Daemon._read_probe_json(receipt_path)[0] if probe else self._read_json(receipt_path)) or {}
        evidence = json.loads(a.get("evidence_json") or "{}")
        owned = a.get("owned_identities", evidence.get("owned_identities", {}))
        recorded = {int(pid): procs.ProcessIdentity(**value) for pid, value in owned.items()}
        guardian = a.get("guardian_pid") or start.get("guardian_pid")
        boot = a.get("boot_id") or start.get("boot_id")
        began = a.get("proc_start") or start.get("proc_start")
        # D-CEN1: a process seen naming the root stops naming it once the root is
        # gone (the kill protocol's SIGKILL reaches the guardian), so each one a
        # census saw is kept and seeds the walk afterwards, as a recorded survivor
        # does. It is evidence only: signal authority stays `owned_identities`.
        named = dict(a.get("responsible_identities") or evidence.get("responsible_identities") or {})
        # D-KILL2: a process counted by the group, the walk or its marker can leave
        # all three while it lives. A walk member is reparented to init when its
        # parent dies (the kill protocol's SIGTERM ends the provider), and an Apple
        # platform binary running with the hardened runtime (`/usr/bin/lockf`) shows
        # no environment in its argument buffer on macOS 26, so it has no marker to
        # be found by. Each one a census counted is kept, and seeds the walk, the
        # same way and with the same lack of authority.
        counted = dict(a.get("counted_identities") or evidence.get("counted_identities") or {})
        alternatives: dict[int, list[procs.ProcessIdentity]] = {}
        for pid, value in [*named.items(), *counted.items()]:
            ident = procs.ProcessIdentity(**value)
            previous = recorded.setdefault(int(pid), ident)
            if previous != ident and ident not in alternatives.get(int(pid), ()):
                alternatives.setdefault(int(pid), []).append(ident)
        if guardian and boot and began:
            ident = procs.ProcessIdentity(guardian, boot, began)
            previous = recorded.get(guardian)
            if previous is not None and previous != ident:
                alternatives.setdefault(guardian, []).append(previous)
            recorded[guardian] = ident
        # D-CEN1: an attempt whose guardian was started as a responsibility root
        # adds its fourth source; one recorded before (or without) it keeps three.
        rooted = a.get("responsible_root") or evidence.get("responsible_root")
        responsible = (procs.ResponsibleRoot(guardian, boot, rooted.get("unique_id"))
                       if isinstance(rooted, dict) and guardian and rooted.get("pid") == guardian else None)
        # D-KILL3: cwd is a hold, never attribution, and so is read for job-owned
        # worktrees only. D-KILL4: the same worktree bounds the parent-chain rule.
        worktree, worktree_error = None, False
        if a.get("attempt_id"):
            from .retention_archive import owned_worktree
            job = self.store.get_job(a["job_id"])
            try:
                worktree = owned_worktree(job, self.root.resolve()) if job else None
            except (OSError, ValueError):
                worktree_error = True
        held = dict(a.get("held_parents") or evidence.get("held_parents") or {})
        # Fix 1 (P3-2): a held parent is held again by its birth only while the last
        # census saw a marked process name it (`held_marked`; an attempt recorded
        # before that key holds what it held). The kill protocol's censuses count
        # as one census: while it runs, what it started from stays held
        # (`_held_scope`), as each TERMed child of a respawning driver opens a gap.
        # The stored ones go through the census's attempt-boot filter (D-QUAR-REUSE1); what
        # the protocol's own censuses carry is this boot's and is not stored (`carried`).
        marked = dict(evidence["held_marked"] if "held_marked" in evidence else held)
        scope = self.__dict__.get("_held_scope", {}).get(a.get("attempt_id") or "")
        carried = {**scope["carry"], **scope["fresh"]} if scope is not None else {}
        # Fix 1 (P3-3): an ancestor the chain rule added is kept by its birth, with
        # the reason it was added; it is never a walk seed.
        reasons = evidence.get("chain_reasons") or {}
        recorded_chain = {int(pid): (procs.ProcessIdentity(**value),
                                     reasons.get(pid, f"pid {pid}: recorded ancestor of a marked process"))
                          for pid, value in (evidence.get("chain_identities") or {}).items()}
        chain = (procs.ParentChain(str(worktree) if worktree is not None else None,
                                   Daemon._never_signalled(self, a), os.geteuid(),
                                   {int(pid): procs.ProcessIdentity(**value) for pid, value in marked.items()},
                                   recorded_chain,
                                   {int(pid): procs.ProcessIdentity(**value) for pid, value in carried.items()})
                 if a.get("attempt_id") else None)
        census = procs.containment(a.get("pgid") or start.get("pgid"), guardian,
                                   a.get("child_pid") or receipt.get("child_pid"),
                                   a.get("attempt_id") or a["holder"], root=str(self.root),
                                   recorded_identities=recorded,
                                   recorded_alternatives=alternatives,
                                   started_at=a.get("started_at") or start.get("started_at")
                                   or a.get("reserved_at") or a.get("created_at"),
                                   finished_at=receipt.get("finished_at"),
                                   responsible_root=responsible, attempt_boot=boot,
                                   **({"parent_chain": chain} if chain is not None else {}))

        def on_boot(found: procs.ProcessIdentity) -> bool:
            # D-QUAR-REUSE1: a process on another boot than the attempt's recorded one is
            # not the attempt's, whichever source counted it. Kept, it seeded every later
            # census as a recorded survivor (incident 2026-10-24: trackb kept a stranger
            # reusing its receipt's child pid 83026, and stayed quarantined). D-KILL4's
            # keys (chain ancestors, held parents, `held_marked`, taint) take the same filter.
            return not procs.boot_identity.differ(found.boot_id, boot)

        def attempts(pid: int) -> bool:
            return on_boot(census.identities[pid])
        fresh = {str(pid): dataclasses.asdict(census.identities[pid]) for pid in sorted(census.responsible_pids)
                 if guardian not in census.recycled
                 and pid != guardian and pid in census.identities and attempts(pid)
                 and named.get(str(pid)) != dataclasses.asdict(census.identities[pid])}
        # D-KILL2: the other members, by whichever source counted them. A group
        # member may already be owned; only an identity not yet kept is written.
        # Fix 1: never a member only a leaderless group names (P1: it may be a
        # stranger's, and a counted identity would make it a seed), and never a
        # parent-chain ancestor (P3-3: kept as such below, never a seed).
        unattributed = (census.group_pids - census.descendant_pids - census.marker_pids
                        if not census.leader_verified else frozenset())
        sighted = {str(pid): dataclasses.asdict(census.identities[pid])
                   for pid in sorted(census.live_pids - census.responsible_pids - census.chain_pids - unattributed)
                   if pid != guardian and pid in census.identities and attempts(pid)
                   and all(kept.get(str(pid)) != dataclasses.asdict(census.identities[pid])
                           for kept in (owned, named, counted))}
        # `recycled[pid]` excludes an older recorded birth, not a new member
        # observed at the same pid. Its census evidence still must be saved.
        # D-KILL4: a held parent is remembered by its birth, never as a seed.
        parents = {str(pid): dataclasses.asdict(ident) for pid, ident in sorted(census.held_identities.items())
                   if held.get(str(pid)) != dataclasses.asdict(ident) and on_boot(ident)}
        # Fix 1 (P3-3, P3-4): each ancestor the chain rule added, with its reason,
        # from whichever census added it, on every path.
        kept_chain = evidence.get("chain_identities") or {}
        added = {str(pid): dataclasses.asdict(census.identities[pid]) for pid in sorted(census.chain_pids)
                 if pid in census.identities and attempts(pid)
                 and kept_chain.get(str(pid)) != dataclasses.asdict(census.identities[pid])}
        for key, kind, kept, found in (("responsible_identities", "attempt.responsible_recorded", named, fresh),
                                       ("counted_identities", "attempt.counted_recorded", counted, sighted),
                                       ("held_parents", "attempt.parents_held", held, parents),
                                       ("chain_identities", "attempt.chain_recorded", kept_chain, added)):
            if found and a.get("attempt_id") and "evidence_json" in a:
                with self.store.transaction(kind, job_id=a["job_id"], attempt_id=a["attempt_id"],
                                            data={"pids": sorted(map(int, found)),
                                                  **({"reasons": [census.chain_reasons[int(pid)] for pid in found
                                                                  if int(pid) in census.chain_reasons]}
                                                     if key == "chain_identities" else {})}) as tx:
                    actual = self.store.get_attempt(a["attempt_id"]) or a
                    current = json.loads(actual.get("evidence_json") or "{}")
                    current[key] = {**current.get(key, {}), **found}
                    if key == "chain_identities":
                        current["chain_reasons"] = {**current.get("chain_reasons", {}),
                                                    **{pid: census.chain_reasons[int(pid)] for pid in found
                                                       if int(pid) in census.chain_reasons}}
                    if census.unverifiable and key not in ("held_parents", "chain_identities"):
                        # D-KILL4: what an unverifiable census first recorded is
                        # evidence only, never a signal target (`_signal_targets`).
                        # Kept only while a seed key still holds that birth.
                        seeds = {**current.get("responsible_identities", {}), **current.get("counted_identities", {})}
                        current["unverified_identities"] = {
                            pid: value for pid, value in {**current.get("unverified_identities", {}), **found}.items()
                            if seeds.get(pid) == value}
                    a["evidence_json"] = json.dumps(current)
                    tx.execute("UPDATE attempts SET evidence_json=? WHERE attempt_id=?",
                               (a["evidence_json"], a["attempt_id"]))
            elif found:
                a[key] = {**kept, **found}      # a probe's record, saved by its caller
        if census.recycled and a.get("attempt_id"):
            excluded = census.to_dict()["recycled"]
            if any(evidence.get("recycled", {}).get(pid) != value for pid, value in excluded.items()):
                # A verified-empty census is otherwise discarded at success.
                # Preserve its explanation for runs show, and in the caller's
                # row too: kill/finalization later write evidence from that row.
                with self.store.transaction("attempt.processes_recycled", job_id=a["job_id"],
                                            attempt_id=a["attempt_id"], data={"recycled": excluded}) as tx:
                    actual = self.store.get_attempt(a["attempt_id"]) or a
                    current = json.loads(actual.get("evidence_json") or "{}")
                    current["recycled"] = {**current.get("recycled", {}), **excluded}
                    a["evidence_json"] = json.dumps(current)
                    tx.execute("UPDATE attempts SET evidence_json=? WHERE attempt_id=?",
                               (a["evidence_json"], a["attempt_id"]))
        if a.get("attempt_id") and "evidence_json" in a:
            # Fix 1 (P3-2): the held parents the next census may hold again by birth,
            # those a marked process names now. Inside the kill protocol they are
            # gathered in memory and written when it ends (`_kill_protocol`).
            now_marked = {str(pid): dataclasses.asdict(census.held_identities[pid])
                          for pid in sorted(census.held_fresh)
                          if pid in census.held_identities and on_boot(census.held_identities[pid])}
            if scope is not None:
                scope["fresh"].update(now_marked)
            else:
                Daemon._write_held_marked(self, a, now_marked)
            # Fix 1 (P3-5): taint is kept by identity. A seed below an identity an
            # unverifiable census first recorded stays no target after that
            # ancestor exits and the parent link that tainted it is gone.
            current = json.loads(a.get("evidence_json") or "{}")
            seeds = {**current.get("responsible_identities", {}), **current.get("counted_identities", {})}
            known = current.get("unverified_identities") or {}
            tainted = {str(pid): dataclasses.asdict(census.identities[pid])
                       for pid in sorted(Daemon._tainted(current, census, boot))
                       if pid in census.identities and attempts(pid)}
            tainted = {pid: value for pid, value in tainted.items()
                       if seeds.get(pid) == value and known.get(pid) != value}
            if tainted:
                with self.store.transaction("attempt.taint_recorded", job_id=a["job_id"], attempt_id=a["attempt_id"],
                                            data={"pids": sorted(map(int, tainted))}) as tx:
                    actual = self.store.get_attempt(a["attempt_id"]) or a
                    current = json.loads(actual.get("evidence_json") or "{}")
                    current["unverified_identities"] = {**current.get("unverified_identities", {}), **tainted}
                    a["evidence_json"] = json.dumps(current)
                    tx.execute("UPDATE attempts SET evidence_json=? WHERE attempt_id=?",
                               (a["evidence_json"], a["attempt_id"]))
        # D-KILL3: cwd is a hold, never attribution. Do not persist an observer
        # in counted/owned identities: leaving the worktree must release its hold.
        try:
            if worktree_error:
                raise ValueError("owned worktree unavailable")
            if worktree is not None:
                census = dataclasses.replace(census, cwd_pids=procs.worktree_cwd_pids(worktree))
        except (procs.InspectionError, OSError, ValueError):
            census = dataclasses.replace(census, unverifiable=True,
                                         errors=(*census.errors, "worktree cwd inspection unavailable"))
        return census

    def _attempt_boot(self, a: dict) -> str | None:
        """D-QUAR-REUSE1: the boot the attempt's guardian identity records, the row's
        `boot_id`, else `start.json`'s, as `_contain` reads it."""
        if a.get("boot_id"):
            return a["boot_id"]
        directory = (Path(a["directory"]) if a.get("directory") else
                     attempt_dir(self.root, a["job_id"], a["seq"]) if a.get("job_id") and a.get("seq") else None)
        return ((self._read_json(directory / "start.json") or {}).get("boot_id")
                if directory is not None else None)

    def _never_signalled(self, a: dict) -> frozenset[int]:
        """D-KILL4: pids C-5.6 never signals individually and the parent-chain rule
        never adds, whatever a census says: launchd, this daemon and its parent, and
        the recorded guardian of every other attempt this store still tracks."""
        query = getattr(self.store, "query", None)     # census-only fixtures keep one row
        others = query(
            "SELECT guardian_pid FROM attempts WHERE guardian_pid IS NOT NULL AND attempt_id<>? "
            "AND state IN ('starting','running','finalizing','quarantined')",
            (a.get("attempt_id") or "",)) if query else ()
        return frozenset({0, 1, os.getpid(), os.getppid(), *(int(row["guardian_pid"]) for row in others)})

    def _write_held_marked(self, a: dict, marked: dict[str, dict]) -> None:
        """Fix 1 (P3-2): record which held parents a marked process named in the last
        census (`held_marked`); only those are held again by their birth."""
        evidence = json.loads(a.get("evidence_json") or "{}")
        prior = evidence["held_marked"] if "held_marked" in evidence else (evidence.get("held_parents") or {})
        if prior == marked:
            return
        with self.store.transaction("attempt.parents_marked", job_id=a["job_id"], attempt_id=a["attempt_id"],
                                    data={"pids": sorted(map(int, marked))}) as tx:
            actual = self.store.get_attempt(a["attempt_id"]) or a
            current = json.loads(actual.get("evidence_json") or "{}")
            current["held_marked"] = marked
            a["evidence_json"] = json.dumps(current)
            tx.execute("UPDATE attempts SET evidence_json=? WHERE attempt_id=?",
                       (a["evidence_json"], a["attempt_id"]))

    @staticmethod
    def _tainted(evidence: dict, census: procs.Containment, boot: str | None = None) -> set[int]:
        """D-KILL4: the census members first recorded by an unverifiable census
        (`unverified_identities`, by identity) and every member below one of them
        by this census's parent links. A record of another boot than the member's,
        or than the attempt's (`boot`), names another process and never matches
        (D-QUAR-REUSE1); legacy seconds and a missing boot compare by start, as before."""
        unverified = {(int(pid), value.get("proc_start")): value.get("boot_id")
                      for pid, value in (evidence.get("unverified_identities") or {}).items()
                      if not procs.boot_identity.differ(value.get("boot_id"), boot)}
        tainted = {pid for pid, ident in census.identities.items() if (pid, ident.proc_start) in unverified
                   and not procs.boot_identity.differ(unverified[(pid, ident.proc_start)], ident.boot_id)}
        grown = True
        while grown:
            grown = False
            for pid in census.live_pids - tainted:
                if (census.shapes.get(pid) or {}).get("ppid") in tainted:
                    tainted.add(pid)
                    grown = True
        return tainted

    @staticmethod
    def _new_group_identities(pgid: int | None, recorded: dict) -> dict[str, dict]:
        """C-5.11: identities for the group members `recorded` lacks.

        One group snapshot names the members and their start times. A member
        recorded under the same start and the current boot identity is not
        asked again. A new pid, a pid a new process now holds, and a member
        recorded under another boot identity (legacy `kern.boottime` seconds
        from before the boot UUID could be read, or seconds a clock correction
        has since moved) are captured by `procs.identity` (C-5.3), as the full
        census refreshed them. The caller re-checks the leader before recording
        anything (C-5.4).
        """
        try:
            members = procs.group_members(pgid or 0)
            booted = procs.boot_id()
        except procs.InspectionError:
            return {}
        fresh = {}
        for pid, started in sorted(members.items()):
            known = recorded.get(str(pid))
            if known and known.get("proc_start") == started and known.get("boot_id") == booted:
                continue
            try:
                ident = procs.identity(pid)
            except procs.InspectionError:
                continue
            if ident is not None:
                fresh[str(pid)] = dataclasses.asdict(ident)
        return fresh

    def _process_table(self, due: float) -> tuple[procs.ProcessTable | None, float] | None:
        """C-5.12: a table for an inspection that fell due at `due`, and when that
        table expires (the table is None if its read failed); None when another
        inspection's read is running and no table is new enough, in which case
        the caller asks again on its next tick.

        An inspection is given the last table if it expires after the inspection
        fell due: for an attempt already inspected, one read after the table it
        was last given; for one this daemon launched, one read after its guardian
        started (it falls due an interval after that); and for one it recovered,
        one read less than an interval before it first asked. Otherwise it reads a table, and that is the only time a
        read begins, so reads begin at least `inspect_interval_s` apart however
        many attempts ask and however long `ps` takes. A read is `ps` and then the
        table's boot identity (`sysctl`, unless the module remembers the UUID).
        Only the inspection that reads waits for them: one that finds a read
        running returns at once, so a slow or hung `ps` or `sysctl` holds one
        worker of the pool, not one per running attempt, and every other
        attempt's receipts, cancel and clock are still read each tick. A read
        that failed is rationed like one that worked.
        """
        if due < self._table[1]:
            return self._table
        if not self._table_lock.acquire(blocking=False):
            return None
        try:
            if due < self._table[1]:                 # another read ended while this one asked
                return self._table
            began = time.monotonic()
            try:
                table = procs.snapshot()
            except procs.InspectionError:
                table = None
            try:
                if table is not None:
                    # The reader waits for `sysctl` too, before any attempt is
                    # given the table: an attempt that read it lazily held every
                    # other attempt given the table on its lock for as long.
                    table.boot()
            except procs.InspectionError:
                pass                             # kept by the table: each attempt sees it
            finally:
                # Published however the boot read ends, so that anything else it
                # raises costs this reader's pass, never the interval's ration.
                self._table = (table, began + self.inspect_interval_s)
            return self._table
        finally:
            self._table_lock.release()

    def _record_owned(self, a: dict, table: procs.ProcessTable) -> None:
        """C-5.6, C-5.12: remember liveness, group ownership and walk evidence.

        A matching guardian birth confirms liveness even after it leaves the
        recorded group. Only group members observed while it still leads that
        group gain ownership. Other live walk members are counted evidence, so
        self-exit or a turn interrupt cannot erase a hidden-marker runner before
        finalization's first census.
        """
        guardian = a["guardian_pid"]
        if not table.is_process(guardian, a["boot_id"], a["proc_start"], legacy=True):
            return
        evidence = json.loads(a["evidence_json"] or "{}")
        members = ({pid: table.identity(pid) for pid in table.group(a["pgid"])}
                   if table.rows[guardian][1] == a["pgid"] else {})
        owned = dict(evidence.get("owned_identities", {}))
        fresh_owned = {str(pid): dataclasses.asdict(ident) for pid, ident in members.items()
                       if ident and owned.get(str(pid)) != dataclasses.asdict(ident)}
        owned.update(fresh_owned)
        roots = {guardian}
        for kept in (owned, evidence.get("responsible_identities", {}), evidence.get("counted_identities", {})):
            for pid_text, known in kept.items():
                pid = int(pid_text)
                row = table.rows.get(pid)
                if ((not table.live(pid) and (row is None or row[3] == known.get("proc_start")))
                        or table.is_process(pid, known.get("boot_id"), known.get("proc_start"), legacy=True)):
                    roots.add(pid)
        counted = {}
        for pid in table.descendants(roots) - members.keys() - {guardian}:
            ident = table.identity(pid)
            if ident is None:
                continue
            value = dataclasses.asdict(ident)
            if all(kept.get(str(pid)) != value for kept in
                   (owned, evidence.get("responsible_identities", {}), evidence.get("counted_identities", {}))):
                counted[str(pid)] = value
        # Two distinct shared tables must prove absence/reuse. An unreadable
        # birth is no such proof. Persist the first miss beside its birth so
        # a restart cannot turn repeated short inspections into growing memory.
        # Counted first-miss state survives restart; table deduplication does not.
        history = getattr(self, '_counted_tables', None)
        if history is None:
            history = self._counted_tables = {}
        previous = evidence.get('counted_absent', {})
        previous_table = history.get(a['attempt_id'])
        # D-WALL1 needs a durable liveness bound, paced separately from inspection.
        # Retrying the same shared table must neither move that bound nor age
        # a counted identity twice, even if the clock has advanced meanwhile.
        observed = utcnow_ms() if previous_table is not table else None
        # Anchor the pace to the observation, so commit latency cannot
        # postpone the next refresh. Publish it only after a successful commit.
        observed_at = time.monotonic()
        writes = self.__dict__.setdefault('_last_observed_alive_write', {})
        wrote = False
        absent = {}
        expired = {}
        aging = False
        if previous_table is not table:
            for pid_text, known in evidence.get('counted_identities', {}).items():
                pid = int(pid_text)
                row = table.rows.get(pid)
                if (not table.live(pid) or (row[3] and not table.is_process(
                        pid, known.get('boot_id'), known.get('proc_start'), legacy=True))):
                    absent[pid_text] = known
                    if previous.get(pid_text) == known:
                        expired[pid_text] = known
            absent = {pid: value for pid, value in absent.items() if pid not in expired}
            aging = absent != previous
        for key, kind, found in (("owned_identities", "attempt.processes_recorded", fresh_owned),
                                  ("counted_identities", "attempt.counted_recorded", counted)):
            dropping = expired if key == 'counted_identities' else {}
            age_changed = key == 'counted_identities' and aging
            if not found and not dropping and not age_changed:
                continue
            with self.store.transaction(kind, job_id=a["job_id"], attempt_id=a["attempt_id"],
                                        data={"pids": sorted(map(int, found)),
                                              **({'expired_pids': sorted(map(int, dropping))} if dropping else {})}) as tx:
                actual = self.store.get_attempt(a["attempt_id"]) or a
                current = json.loads(actual.get("evidence_json") or "{}")
                # The deciding census already copied its seeds before asking
                # the OS. Never mutate that snapshot, or drop a newer birth.
                current[key] = {pid: value for pid, value in current.get(key, {}).items()
                                if dropping.get(pid) != value}
                current[key].update(found)
                if observed is not None and (not current.get('last_observed_alive_at')
                                            or _earlier(current['last_observed_alive_at'], observed)):
                    current['last_observed_alive_at'] = observed
                if key == 'counted_identities' and previous_table is not table:
                    current['counted_absent'] = {pid: value for pid, value in absent.items()
                                                if current[key].get(pid) == value and pid not in found}
                    if not current['counted_absent']:
                        current.pop('counted_absent')
                encoded = json.dumps(current)
                tx.execute("UPDATE attempts SET evidence_json=? WHERE attempt_id=?",
                           (encoded, a["attempt_id"]))
            a["evidence_json"] = encoded
            if observed is not None:
                writes[a['attempt_id']] = observed_at
            wrote = True
        if (not wrote and observed is not None
                and (a['attempt_id'] not in writes
                     or observed_at - writes[a['attempt_id']] >= LIVENESS_WRITE_S)):
            with self.store.transaction('attempt.observed_alive', job_id=a['job_id'],
                                        attempt_id=a['attempt_id']) as tx:
                actual = self.store.get_attempt(a['attempt_id']) or a
                current = json.loads(actual.get('evidence_json') or '{}')
                if (not current.get('last_observed_alive_at')
                        or _earlier(current['last_observed_alive_at'], observed)):
                    current['last_observed_alive_at'] = observed
                encoded = json.dumps(current)
                tx.execute('UPDATE attempts SET evidence_json=? WHERE attempt_id=?',
                           (encoded, a['attempt_id']))
            a['evidence_json'] = encoded
            writes[a['attempt_id']] = observed_at
        # A failed write must repeat this observation, rather than publishing
        # a table whose first-miss state never reached the store.
        history[a['attempt_id']] = table

    def _unused_attempt_directory(self, a: dict) -> bool:
        """C-4.5: _launch creates aN, then publishes launch.json before spawning.
        Confirm aN is absent in an accessible job directory, or is still empty.
        A link, any launch debris (even a broken receipt), or a read error is
        inconclusive. Never open the contents, which could include a FIFO.
        """
        directory = attempt_dir(self.root, a["job_id"], a["seq"])
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_NONBLOCK
        try:
            with contextlib.ExitStack() as stack:
                parent = os.open(directory.parent, flags)
                stack.callback(os.close, parent)
                try:
                    child = os.open(directory.name, flags, dir_fd=parent)
                except FileNotFoundError:
                    return True
                stack.callback(os.close, child)
                with os.scandir(child) as entries:
                    return next(entries, None) is None
        except OSError:
            return False

    @staticmethod
    def _unused_reservation(a: dict, evidence: dict) -> bool:
        """Require the daemon's reservation and no sign it reached launch or start."""
        return (a["state"] == "reserved" and bool(a["reserved_at"])
                and isinstance(evidence.get("model_short"), str) and bool(evidence["model_short"])
                and "responsible_root" not in evidence
                and all(a[key] is None for key in (
                    "guardian_pid", "pgid", "boot_id", "proc_start", "child_pid", "started_at",
                    "capability", "publish_denied", "has_shell", "finished_at", "rc", "signal", "killed_by",
                    "native_session_id", "model_served", "outcome_class")))

    def _unlaunched(self, a: dict, detail: str, *, deferred: SalvageError | None = None,
                    census: procs.Containment | None = None) -> None:
        """An attempt that ended before its provider could run: `failed`, or
        `interrupted` when the job was cancelled, its leases released, and the job
        queued again while it has attempts left.

        `deferred` is the transient failure of the launch-time main/master re-check
        (C-6.8). A job queued again after one waits under C-6.8's backoff before its
        next admission asks git again, 5 s doubling per consecutive attempt that
        ended so to the 300 s ceiling, and the wait is a `job.workspace_deferred`
        event, as admission's are. Queued at once, a launch-time check that kept
        getting no answer while admission's got one used up the job's attempts in
        as many passes (review of the P3-5 fix).

        `census` is start grace's, which decided that nothing of the attempt's
        remains; its cwd holders are the worktree's. Every other caller passes
        none, and the worktree is scanned here, before the transaction, as the
        export scans it (C-5.9; review r4 of #240, P3-1). The TMPDIR cleanup
        reuses start grace's census rather than taking another (r4's note).
        """
        if (self.store.get_attempt(a["attempt_id"]) or a)["state"] == "starting":
            # D-QUAR-START1 (b): no starting attempt ends without its abandon marker. The
            # callers that may find its gate open have written it and read start.json
            # (`_abandon_start`); the launch gate's own failure closed the gate.
            self._abandon(a, detail)
        observers = (frozenset(census.cwd_pids) if census is not None
                     else self._ending_observers(a["job_id"], a["attempt_id"]))
        # Inspect the filesystem off the writer lock (C-3.3). The reservation,
        # both allowances and their durable record belong to the retry transaction.
        unused = detail == "reserved-no-launch" and self._unused_attempt_directory(a)
        with self.store.transaction("attempt.no_launch", job_id=a["job_id"], attempt_id=a["attempt_id"], data={"detail": detail}) as tx:
            job = self._job(a["job_id"])
            cancel = bool(job["cancel_requested_at"])
            actual = self.store.get_attempt(a["attempt_id"])
            evidence = attempt_evidence(actual["evidence_json"])
            stale = evidence is not None and "not_counted" in evidence
            if evidence is not None:
                evidence.pop("not_counted", None)
            free = (unused and not cancel and job["kind"] != "turn"
                    and isinstance(evidence, dict) and self._unused_reservation(actual, evidence)
                    and not self._attempt_answered(tx, a)
                    and self._uncharged(tx, job["job_id"], before=a["seq"], reason=detail)
                    < MAX_UNCHARGED_RESERVATIONS)
            if free:
                evidence["not_counted"] = "reserved-no-launch"
            if observers and isinstance(evidence, dict):
                evidence["cwd_holders"] = procs.Containment(cwd_pids=observers).to_dict()["cwd_holders"]
            # A recovered starting row may predate hours of downtime. No
            # provider launched, so its execution interval has zero length.
            tx.execute("UPDATE attempts SET state=?,outcome_class='unknown',outcome_detail=?,"
                       "finished_at=COALESCE(started_at,?) WHERE attempt_id=?",
                       ("interrupted" if cancel else "failed", detail, utcnow(), a["attempt_id"]))
            retry = not cancel and (free or self._attempts_left(tx, job, a))
            # It ends: its kept worktree excludes no writer (C-5.5). Queued again,
            # the job is still the writer there and keeps its own key.
            retained = self._release_ending(tx, job["job_id"], a["attempt_id"], observers, convert=not retry)
            if (free or observers or stale) and isinstance(evidence, dict):
                tx.execute("UPDATE attempts SET evidence_json=? WHERE attempt_id=?",
                           (json.dumps(evidence), a["attempt_id"]))
            state = "queued" if retry else "cancelled" if cancel else "failed"
            rc = None if retry else 130 if cancel else 1
            tx.execute("UPDATE jobs SET state=?,rc=?,finished_at=?,wait_reason=NULL,next_check_at=NULL WHERE job_id=?", (state, rc, None if retry else utcnow(), job["job_id"]))
            if retry and deferred is not None:
                self._defer_after_launch(tx, job, deferred)
            if not retry:
                # C-13.1, C-15.1: a retry that never launched names the attempt before it.
                earlier = self._earlier_attempt(tx, job, before=a["seq"])
                self._notice(tx, job, (f"attempt a{a['seq']}: " if earlier else "") + detail + earlier + retained)
        self.__dict__.get('_last_observed_alive_write', {}).pop(a['attempt_id'], None)
        self._cleanup_attempt_tmpdir(a, census)
        self._notify()

    def _defer_after_launch(self, tx, job: dict, exc: SalvageError) -> None:
        """C-6.8: `_unlaunched`'s wait after a launch-time main/master re-check that git
        gave no answer to. The count is of the job's latest attempts that ended so, in a
        row, read from the store, so the admission pass that succeeds between two of them
        (and resets admission's own count) does not reset it."""
        count = 0
        for (detail,) in tx.execute("SELECT outcome_detail FROM attempts WHERE job_id=? ORDER BY seq DESC",
                                    (job["job_id"],)).fetchall():
            if not (detail or "").startswith(LAUNCH_CHECK_UNFINISHED):
                break
            count += 1
        delay = min(WORKSPACE_RETRY_CEILING_S, WORKSPACE_RETRY_BASE_S * 2 ** (max(count, 1) - 1))
        next_check = after(delay)
        _, record = self._workspace_error(exc)
        record.update(stage="launch", deferrals=count, next_check_at=next_check)
        with self.store.transaction("job.workspace_deferred", job_id=job["job_id"], data=record) as inner:
            inner.execute("UPDATE jobs SET state='waiting',wait_reason='workspace',next_check_at=? "
                          "WHERE job_id=? AND state='queued'", (next_check, job["job_id"]))
        self.log.warning("job %s launch-time branch check got no answer (%d in a row), next check in %d s: %s: %s",
                         job["job_id"], count, delay, record["error_type"], record["error"])

    def _begin_finalizing(self, a: dict, receipt: dict) -> None:
        with self.store.transaction("attempt.finalizing", job_id=a["job_id"], attempt_id=a["attempt_id"]) as tx:
            tx.execute("UPDATE attempts SET state='finalizing',rc=?,signal=?,child_pid=?,finished_at=?,"
                       "started_at=CASE WHEN state='reserved' THEN COALESCE(started_at,?) ELSE started_at END "
                       "WHERE attempt_id=? AND state IN ('reserved','starting','running')",
                       (receipt.get("rc"), receipt.get("signal"), receipt.get("child_pid"), receipt.get("finished_at", utcnow()),
                        utcnow_ms(), a["attempt_id"]))
        self._boundary("finalizing", a["job_id"], a["attempt_id"])
        self._notify()

    def _cascade_final_wall(self, a: dict, exited: set[str]) -> None:
        actual = self.store.get_attempt(a["attempt_id"])
        request = self._cancel_info(a["job_id"]) or {}
        if actual["state"] == "interrupted" and request.get("by") == "daemon" and request.get("reason") == "max_wall_s":
            self._request_cancel(a["job_id"], {k: request[k] for k in ("by", "reason", "running_s") if k in request},
                                 family=True, exited=exited)

    def _kill_attempt(self, a: dict, *, lost: bool = False,
                      reason: str = "termination could not verify containment",
                      census: procs.Containment | None = None, unlaunched: bool = False) -> None:
        """C-5.6 for a cancel, a wall stop, a dead guardian (`lost`) and an expired
        start grace (`lost`, D-KILL4): the kill protocol against the full census,
        then `finalizing` on verified empty, `_lost` for a loss without a
        receipt, and `quarantined` with `reason` for anything else. `census` is a
        deciding census its caller has just taken; `unlaunched` (start grace, no
        start.json) KILLs the group at once (fix 1, P2), and so does a `starting`
        attempt's cancel or wall stop whose last read finds no start.json (C-5.6)."""
        # Fresh request attribution matters for descendants and clients that
        # replaced the wall after the worker read its attempt row.
        a = self.store.get_attempt(a["attempt_id"])
        request = self._cancel_info(a["job_id"]) or {}
        killed_by = "recovery" if lost else ("max_wall_s" if request.get("by") == "daemon"
                                             and request.get("reason") == "max_wall_s" else "operator")
        census = census if census is not None else self._contain(a)
        adir = attempt_dir(self.root, a["job_id"], a["seq"])
        if a.get("killed_by") == "max_wall_s":
            # A receipt can land after the wall's last check, including while
            # the initial census runs. No signal has been sent by this kill.
            receipt = self._read_json(adir / "exit.json")
            if receipt:
                self._supersede_wall_cancel(a, receipt)
                self._begin_finalizing(a, receipt)
                return
        def unlaunched_detail() -> str:
            # How an attempt that launched nothing ends: a cancel's detail when its job's
            # cancel is requested, as `_unlaunched` decides one, else start grace's. Read
            # only for such an end: a launched attempt's kill never reads its job here.
            return ("cancelled-before-launch" if self._job(a["job_id"])["cancel_requested_at"]
                    else "starting-no-receipt")

        if a.get("state") == "starting":
            # D-QUAR-START1 (b): the abandon precedes every signal, and the last read of
            # start.json decides. None: the guardian can never launch, so its group is
            # KILLed at once and the attempt ends unlaunched. One: it may have launched,
            # so the full protocol runs against a census taken now, and its receipt decides.
            unlaunched = self._abandon_start(a, unlaunched_detail())
            if not unlaunched:
                census = self._contain(a)
        evidence = json.loads(a["evidence_json"] or "{}")
        # Group members observed while the recorded leader is still ours stay
        # recorded as owned (C-5.6). D-KILL4: signal authority is the census
        # itself now (`_kill_protocol`); ownership remains walk evidence.
        owned = {int(pid): procs.ProcessIdentity(**value) for pid, value in evidence.get("owned_identities", {}).items()}
        leader_live = a["guardian_pid"] and procs.same_process(a["guardian_pid"], a["boot_id"], a["proc_start"])
        if leader_live:
            owned.update({pid: ident for pid, ident in census.identities.items() if pid in census.group_pids})
        evidence["owned_identities"] = {str(pid): dataclasses.asdict(ident) for pid, ident in owned.items()}
        with self.store.transaction("attempt.kill_started", job_id=a["job_id"], attempt_id=a["attempt_id"],
                                    data={"signal_pending": True}) as tx:
            tx.execute("UPDATE attempts SET killed_by=COALESCE(killed_by,?),evidence_json=? WHERE attempt_id=?", (killed_by, json.dumps(evidence), a["attempt_id"]))
        # The protocol reads ownership from this row (`_signal_reasons`): what was just
        # recorded under the live leader counts from its first signal.
        a = {**a, "evidence_json": json.dumps(evidence)}
        kill_event = self.store.one("SELECT MAX(event_id) AS id FROM events WHERE attempt_id=? "
                                    "AND kind='attempt.kill_started'", (a["attempt_id"],))["id"]

        def record_signal(signal_at: str | None):
            with self.store.transaction("attempt.signal_recorded", job_id=a["job_id"], attempt_id=a["attempt_id"]) as tx:
                tx.execute("UPDATE events SET ts=?,data_json=? WHERE event_id=?",
                           (signal_at or utcnow_ms(), json.dumps({"signal_at": signal_at,
                            "signal_sent": signal_at is not None}), kill_event))

        if a.get("killed_by") == "max_wall_s":
            # Identity reads and the database commit may have waited since the
            # first census. Check once more immediately before the first signal.
            receipt = self._read_json(adir / "exit.json")
            if receipt:
                record_signal(None)
                self._supersede_wall_cancel(a, receipt)
                self._begin_finalizing(a, receipt)
                return
        signal_at = None

        def send_signal(send):
            nonlocal signal_at
            # Production signal helpers replace this fallback after their slow
            # ownership checks. It also keeps synthetic signalers testable.
            candidate = utcnow_ms()
            def before_signal():
                nonlocal candidate
                candidate = utcnow_ms()
            delivered = send(before_signal)
            if delivered is not False and signal_at is None:
                signal_at = candidate
            # The durable intent precedes the syscall. A crash before this
            # enrichment leaves ordering unknown and can never manufacture ok.
            record_signal(signal_at)
            return delivered is not False

        if not a.get("pgid"):
            send_signal(lambda stamp: False)
        ended = Daemon._kill_protocol(self, a, census, send_signal, unlaunched=unlaunched)
        if ended is None:
            return                                     # the daemon is stopping
        census, escalated = ended
        if not census.containment_empty:
            self._quarantine(a, census, reason)
            return
        receipt = self._read_json(adir / "exit.json")
        if abandoned_receipt(receipt) or (unlaunched and not receipt):
            # Fix round 2b, decision 1 (review r2's P3-1): nothing launched, so the attempt
            # ends unlaunched whatever is left in its worktree, as an empty start grace
            # does: one state and one retry decision, and `_unlaunched` keeps a cwd
            # holder's hold. A receipt the guardian left on finding the abandon reads so
            # too, never as a provider's result.
            self._unlaunched(a, abandoned_detail(receipt, unlaunched_detail()), census=census)
            return
        if lost and receipt is None:
            self._lost(a)
            return
        if receipt is None:
            sig = signal.SIGKILL if escalated else signal.SIGTERM
            receipt = {"rc": -int(sig), "signal": int(sig), "child_pid": a["child_pid"],
                       "wall_s": age(a["started_at"]), "finished_at": utcnow_ms(), "killed_by": killed_by}
            self._publish("exit", adir / "exit.json", json_bytes(receipt))
        self._begin_finalizing(a, receipt)

    def _signal_targets(self, a: dict, census: procs.Containment) -> dict[int, procs.ProcessIdentity]:
        """The census members the kill protocol may signal one by one (`_signal_reasons`)."""
        return {pid: ident for pid, (ident, _) in Daemon._signal_reasons(self, a, census).items()}

    def _signal_reasons(self, a: dict, census: procs.Containment
                        ) -> dict[int, tuple[procs.ProcessIdentity, str]]:
        """D-KILL4, C-5.4, C-5.6: the census members the kill protocol may signal one
        by one, each with the identity the census captured (which
        `procs.signal_process` checks afresh just before its syscall, C-5.3) and
        why it is the attempt's, for the evidence.

        Never a cwd holder (the census keeps them apart), never a held parent,
        never a member with no captured identity, never `_never_signalled`.
        Attributed by this census itself, in any census: a parent-chain member, a
        marked member, and a member of the recorded group when this census
        verified its leader alive with its recorded birth (fix 1, P1). An owned
        identity, recorded while the guardian led its group (`_record_owned`), is
        attributed by that record. A member only the walk or responsibility found
        is attributed through recorded seeds or the root, so it is a target only in
        a verifiable census, and only when neither it nor a census ancestor was
        first recorded by an unverifiable census, or is kept as tainted by one
        (`unverified_identities`, `_tainted`): such a census may keep a seed whose
        birth it could not compare, or responsibility strangers it could not bound
        (C-5.5). Those hold the attempt instead, and so does a member only a
        leaderless group at the recorded pgid names: it may be a stranger's."""
        never = Daemon._never_signalled(self, a)
        evidence = json.loads(a.get("evidence_json") or "{}")
        boot = Daemon._attempt_boot(self, a)
        tainted = Daemon._tainted(evidence, census, boot)
        # D-QUAR-REUSE1: an owned identity of another boot than the attempt's attributes nothing.
        owned = {pid: value for pid, value in (evidence.get("owned_identities") or {}).items()
                 if not procs.boot_identity.differ(value.get("boot_id"), boot)}
        found: dict[int, tuple[procs.ProcessIdentity, str]] = {}
        for pid in sorted(census.live_pids):
            ident = census.identities.get(pid)
            if pid in never or ident is None:
                continue
            if pid in census.chain_pids:
                why = census.chain_reasons.get(pid) or f"pid {pid}: ancestor of a marked process"
            elif pid in census.marker_pids:
                why = f"pid {pid}: carries this attempt's markers"
            elif pid in census.group_pids and census.leader_verified:
                why = f"pid {pid}: member of the recorded group, its leader verified"
            elif owned.get(str(pid)) == dataclasses.asdict(ident):
                why = f"pid {pid}: owned, recorded while the guardian led its group"
            elif census.unverifiable or pid in tainted:
                continue
            elif pid in census.descendant_pids:
                why = f"pid {pid}: walk from the attempt's recorded processes"
            elif pid in census.responsible_pids:
                why = f"pid {pid}: names the attempt's responsibility root"
            else:
                continue                       # only a leaderless group names it
            found[pid] = (ident, why)
        return found

    def _kill_protocol(self, a: dict, census: procs.Containment, send_signal: Callable, *,
                       unlaunched: bool = False) -> tuple[procs.Containment, bool] | None:
        """C-5.6 against the full census (D-KILL4); None when the daemon stops.

        TERM the recorded group, after its leader's identity (C-5.4), and every
        other target one by one; continue each stopped target right after a TERM
        that reached it, so that it can act on it (a TERM sent to a stopped
        process that handles TERM stays pending until it is continued, and Fleet
        ops' governor and the clamshell guard both stop processes); re-take the
        census through `term_grace_s`, signalling any member found since; then
        KILL the group, re-take the census and KILL every surviving target one by
        one (KILL needs no continue), and re-take it through `kill_settle_s`,
        killing members found since, until it is verified empty. `send_signal`
        takes a signalling call and returns whether it was delivered; it records
        each signal durably.

        Fix 1 (P2, P3-1): the group's TERM is credited only to the members, by
        identity, of the census taken before it, still in the group; a member
        found since gets a TERM of its own before any continue. The guardian is
        never continued: it ignores TERM by design, so a continue only resumes its
        launch. An `unlaunched` attempt (a `starting` one whose last read found no
        start.json: start grace, a cancel or the wall) has its group
        KILLed at once, so its guardian never starts the provider. Nothing outside
        the census is signalled, and nothing is continued that was not sent a TERM.
        The parent-chain additions and held parents of every census taken here,
        and each signal with its reason, are recorded (`_record_containment`)."""
        sent: dict[tuple[int, int], procs.ProcessIdentity] = {}
        group: dict[int, bool] = {}
        reached_by: dict[int, set[tuple[int, str]]] = {signal.SIGTERM: set(), signal.SIGKILL: set()}
        signals: list[dict] = []
        chain: dict[int, str] = {}
        held: dict[int, str] = {}
        first = census
        guardian = a.get("guardian_pid")
        aid = a.get("attempt_id") or ""
        scopes = self.__dict__.setdefault("_held_scope", {})
        if aid:
            # Fix 1 (P3-2): the protocol's censuses count as one; what its first held stays held.
            # Only "fresh" is stored when the protocol ends (`held_marked`), so only it takes the
            # attempt-boot filter of every stored key (D-QUAR-REUSE1).
            boot = Daemon._attempt_boot(self, a)
            scopes[aid] = {"carry": {str(pid): dataclasses.asdict(ident)
                                     for pid, ident in census.held_identities.items()},
                           "fresh": {str(pid): dataclasses.asdict(census.held_identities[pid])
                                     for pid in census.held_fresh if pid in census.held_identities
                                     and not procs.boot_identity.differ(census.held_identities[pid].boot_id, boot)}}

        def note(found: procs.Containment) -> procs.Containment:
            chain.update(found.chain_reasons)
            held.update(found.held_reasons)
            return found

        def take() -> procs.Containment:
            return note(self._contain(a))

        def stopped(found: procs.Containment, pid: int) -> bool:
            return str((found.shapes.get(pid) or {}).get("stat") or "").startswith("T")

        def record(found: procs.Containment, pid: int, sig: int, why: str) -> None:
            # The census sources that counted it then, and its parent: pids and
            # names only, never a command (C-5.5).
            sources = [name for name, pids in (("group", found.group_pids), ("walk", found.descendant_pids),
                                               ("marker", found.marker_pids),
                                               ("responsibility", found.responsible_pids),
                                               ("chain", found.chain_pids)) if pid in pids]
            signals.append({"pid": pid, "signal": int(sig), "why": why, "sources": sources,
                            "ppid": (found.shapes.get(pid) or {}).get("ppid")})

        def to_group(sig: signal.Signals, before: procs.Containment) -> None:
            if sig not in group and a.get("pgid"):
                group[sig] = send_signal(lambda stamp: procs.signal_group(
                    a["pgid"], sig, boot_id=a["boot_id"], proc_start=a["proc_start"], before_signal=stamp))
                if group[sig]:
                    reached_by[sig] |= {(pid, before.identities[pid].proc_start)
                                        for pid in before.group_pids if pid in before.identities}

        def one_by_one(found: procs.Containment, sig: signal.Signals) -> None:
            for pid, (ident, why) in Daemon._signal_reasons(self, a, found).items():
                mine, in_group = (pid, ident.proc_start), pid in found.group_pids
                if sig == signal.SIGTERM and in_group and mine in reached_by[signal.SIGKILL]:
                    continue                           # the group's KILL reached it: no TERM after it
                reached = ((sig == signal.SIGTERM and in_group and mine in reached_by[signal.SIGTERM])
                           or sent.get((pid, sig)) == ident)
                if not reached:
                    # An unlaunched guardian the group's KILL did not reach (stopped before
                    # its setsid, so not yet its group's leader) is KILLed too, never TERMed.
                    own = (signal.SIGKILL if unlaunched and sig == signal.SIGTERM and pid == guardian
                           else sig)
                    reached = send_signal(lambda stamp, ident=ident, own=own: procs.signal_process(
                        ident, own, before_signal=stamp))
                    if reached:
                        sent[(pid, sig)] = ident
                        record(found, pid, own, why)
                        if own != sig:
                            continue
                if (sig == signal.SIGTERM and reached and stopped(found, pid) and pid != guardian
                        and sent.get((pid, signal.SIGCONT)) != ident):
                    if send_signal(lambda stamp, ident=ident: procs.signal_process(
                            ident, signal.SIGCONT, before_signal=stamp)):
                        sent[(pid, signal.SIGCONT)] = ident
                        record(found, pid, signal.SIGCONT, why)

        try:
            note(census)
            to_group(signal.SIGKILL if unlaunched else signal.SIGTERM, census)
            one_by_one(census, signal.SIGTERM)
            deadline = time.monotonic() + self.term_grace_s
            while not census.containment_empty and time.monotonic() < deadline:
                if self.stopping.wait(min(.1, max(0, deadline - time.monotonic()))):
                    return None
                census = take()
                one_by_one(census, signal.SIGTERM)  # members found since: respawned, newly counted
            escalated = not census.containment_empty
            if escalated:
                to_group(signal.SIGKILL, census)
            census = take()
            if not census.containment_empty:
                one_by_one(census, signal.SIGKILL)
            # Signalled processes leave the process table only when the kernel has
            # finished tearing them down, and under load that takes longer than one
            # read. Re-enumerate for a bounded settle window (C-5.6, kill_settle_s).
            # The loop ends early only on a verified-empty census; the last census,
            # never a guess about a pid, decides. No SQLite transaction is open.
            settle_until = time.monotonic() + self.kill_settle_s
            while True:
                if self.stopping.wait(.05):
                    return None
                census = take()
                if census.containment_empty or time.monotonic() >= settle_until:
                    break
                one_by_one(census, signal.SIGKILL)  # members found since: respawned, newly counted
            Daemon._record_containment(self, a, first, census, {
                "group_signals": sorted(int(sig) for sig, delivered in group.items() if delivered),
                "signalled": sorted({pid for pid, _ in sent}),
                "signals": signals, "chain": chain, "held": held})
            return census, escalated
        finally:
            scope = scopes.pop(aid, None) if aid else None
            if scope is not None and a.get("attempt_id") and "evidence_json" in a:
                Daemon._write_held_marked(self, a, scope["fresh"])

    def _record_containment(self, a: dict, first: procs.Containment, census: procs.Containment,
                            done: dict) -> None:
        """D-KILL4: what the protocol signalled (the group's signals, and each signal
        it sent one by one with the reason the pid is the attempt's) and why any pid
        was added by the parent-chain rule or held, from every census it took, as
        pids and reasons, never commands (fix 1, P3-4). The event also keeps the
        census the protocol started from, as C-5.5 records it, and the one it ended on."""
        if not a.get("attempt_id"):
            return
        signals = done["signals"]
        summary = {"group_signals": done["group_signals"], "signalled": done["signalled"],
                   "contained": census.containment_empty,
                   **({"group": {"pgid": a.get("pgid"), "why": "the recorded group, its leader verified (C-5.4)"}}
                      if done["group_signals"] else {}),
                   **({"signals": signals[:TERMINAL_SIGNALS_KEPT]} if signals else {}),
                   **({"signals_dropped": len(signals) - TERMINAL_SIGNALS_KEPT}
                      if len(signals) > TERMINAL_SIGNALS_KEPT else {}),
                   **({"chain": [done["chain"][pid] for pid in sorted(done["chain"])]} if done["chain"] else {}),
                   **({"held": [done["held"][pid] for pid in sorted(done["held"])]} if done["held"] else {})}
        with self.store.transaction("attempt.containment", job_id=a["job_id"], attempt_id=a["attempt_id"],
                                    data={**summary, "census": first.to_dict(), "final": census.to_dict()}) as tx:
            actual = self.store.get_attempt(a["attempt_id"]) or a
            current = json.loads(actual.get("evidence_json") or "{}")
            rounds = [*current.get("terminal_containment", []), {"at": utcnow_ms(), **summary}]
            current["terminal_containment"] = rounds[-TERMINAL_CONTAINMENT_KEPT:]
            a["evidence_json"] = json.dumps(current)
            tx.execute("UPDATE attempts SET evidence_json=? WHERE attempt_id=?",
                       (a["evidence_json"], a["attempt_id"]))

    def _contain_writers(self, a: dict, census: procs.Containment, reason: str) -> procs.Containment | None:
        """D-KILL4: the kill protocol for writers that outlive the exit receipt (or a
        receipt-less loss), before finalization. The provider ended before any
        signal, so its verdict stands and no `killed_by` is recorded. Returns the
        verified-empty census, or None after quarantining survivors with `reason`
        (or when the daemon is stopping). A finalization whose writers reappear
        after `TERMINAL_CONTAINMENT_ROUNDS` protocol runs quarantines at once."""
        rounds = self.__dict__.setdefault("_containment_rounds", {})
        if rounds.get(a["attempt_id"], 0) >= TERMINAL_CONTAINMENT_ROUNDS:
            self._quarantine(a, census, reason)
            return None
        rounds[a["attempt_id"]] = rounds.get(a["attempt_id"], 0) + 1
        # The durable intent precedes every signal (C-7.3).
        self.store.add_event("attempt.containment_started", job_id=a["job_id"], attempt_id=a["attempt_id"],
                             data={"reason": reason, "live_pids": sorted(census.live_pids), "signal_pending": True})

        def send_signal(send):
            return send(None) is not False

        ended = self._kill_protocol(a, census, send_signal)
        if ended is None:
            return None
        census, _ = ended
        if not census.containment_empty:
            self._quarantine(a, census, reason)
            return None
        return census

    def _quarantine(self, a: dict, census, reason: str) -> None:
        detail = json.dumps({"reason": reason, **census.to_dict()}, sort_keys=True)
        receipt = self._read_json(attempt_dir(self.root, a["job_id"], a["seq"]) / "exit.json")
        provider_finished_at = (receipt or {}).get("finished_at") or a.get("finished_at") or utcnow_ms()
        with self.store.transaction("attempt.quarantined", job_id=a["job_id"], attempt_id=a["attempt_id"], data={"containment": census.to_dict()}) as tx:
            job = self._job(a["job_id"])
            tx.execute("UPDATE attempts SET state='quarantined',quarantine_reason=?,finished_at=? WHERE attempt_id=?", (detail, provider_finished_at, a["attempt_id"]))
            tx.execute("DELETE FROM leases WHERE holder=? AND lease_key LIKE 'lane:%'", (a["attempt_id"],))
            state, rc = ("cancelled", 130) if job["cancel_requested_at"] else ("lost", 125)
            tx.execute("UPDATE jobs SET state=?,rc=?,finished_at=? WHERE job_id=?", (state, rc, utcnow(), a["job_id"]))
            # C-13.1, C-15.1: a quarantined retry names the attempt before it.
            earlier = self._earlier_attempt(tx, job, before=a["seq"])
            self._notice(tx, job, (f"attempt a{a['seq']} " if earlier else "") + "quarantined: " + detail + earlier)
        # Terminal attempts are no longer polled. Dropping a running Spawned
        # hands it to procs._abandoned, which a later spawn polls and reaps.
        self.__dict__.get('_last_observed_alive_write', {}).pop(a['attempt_id'], None)
        self._children.pop(a["attempt_id"], None)
        self._notify()

    def _resolve_quarantine(self, a: dict, args: protocol.KillArgs) -> None:
        census = self._contain(a)
        if not args.force_release and not census.containment_empty:
            with self.store.transaction("quarantine.still_live", job_id=a["job_id"], attempt_id=a["attempt_id"], data=census.to_dict()) as tx:
                tx.execute("UPDATE attempts SET quarantine_reason=? WHERE attempt_id=?", (json.dumps(census.to_dict()), a["attempt_id"]))
            return
        artifacts, salvage_evidence = [], {}
        job = self._job(a["job_id"])
        if job["kind"] == "turn":
            # C-26.10: a turn writes no salvage ref; its end snapshot is taken only
            # when nothing can still be writing (C-26.14). An operator's one-shot
            # request is never retried, so a git failure is recorded, not raised.
            self._turn_trees(job, a, retry=False, error=None if census.containment_empty else
                             "released from quarantine with writers still live; no end snapshot")
        elif census.containment_empty:
            artifacts, _, salvage_evidence = self._salvage(job, a, retry=False)
        wall_exited = self._wall_exited_descendants(a["job_id"]) if a.get("killed_by") == "max_wall_s" else set()
        with self.store.transaction("quarantine.force_release" if args.force_release else "quarantine.confirmed_dead", job_id=a["job_id"], attempt_id=a["attempt_id"], data={"operator_note": args.operator_note, "containment": census.to_dict(), "override": args.force_release, **salvage_evidence}) as tx:
            for artifact in artifacts:
                self.store.add_artifact(a["attempt_id"], **artifact)
            tx.execute("DELETE FROM leases WHERE holder IN (?,?)" +
                       (" AND lease_key NOT LIKE 'worktree:%'" if census.cwd_pids else ''),
                       (a["job_id"], a["attempt_id"]))
            if census.cwd_pids:
                self._keep_for_cwd(tx, a["job_id"], a["attempt_id"])        # C-5.5
            actual = self.store.get_attempt(a["attempt_id"])
            if (salvage_evidence or census.cwd_pids) and actual["state"] == "quarantined":
                # C-13.1: `kill --confirm-dead` answered before this ran, and the
                # job's notice went out when it was quarantined, so what salvage
                # could not save is told in the evidence and in one more notice.
                evidence = {**json.loads(actual["evidence_json"] or "{}"), **salvage_evidence}
                if census.cwd_pids:
                    evidence['cwd_holders'] = census.to_dict()['cwd_holders']
                tx.execute("UPDATE attempts SET evidence_json=? WHERE attempt_id=?", (json.dumps(evidence), a["attempt_id"]))
                self._notice(tx, job, f"released from quarantine (attempt a{a['seq']})"
                             + self._salvage_summary(job, artifacts, salvage_evidence)
                             + self._cwd_notice(census), again=True)
            tx.execute("UPDATE attempts SET state=? WHERE attempt_id=?", ("interrupted" if self._job(a["job_id"])["cancel_requested_at"] else "lost", a["attempt_id"]))
            self._cascade_final_wall(a, wall_exited)
        self.__dict__.get('_last_observed_alive_write', {}).pop(a['attempt_id'], None)
        self._cleanup_attempt_tmpdir(a, census)
        self._notify()

    def _lost(self, a: dict, *, census: procs.Containment | None = None, began: float | None = None) -> None:
        # A receipt-less loss establishes no execution during an observation gap.
        # The last confirmed liveness belongs to the attempt's recorded boot; it
        # cannot include host downtime or time on a later boot. Legacy attempts
        # have only their launch as that lower bound. A late receipt still wins.
        # The end is recorded once: a loss that waits for cwd holders (C-5.9)
        # comes back here at each due census, and COALESCE kept the first end
        # anyway (review r3 of #240, P3: an `attempt.lost_end` on every pass).
        # `census` is one the caller took for this decision (`_finalize`).
        actual = self.store.get_attempt(a["attempt_id"])
        if not actual["finished_at"]:
            evidence = json.loads(actual["evidence_json"] or "{}")
            end = evidence.get("last_observed_alive_at") or actual["started_at"] or utcnow_ms()
            if age(end) < 0:
                end = utcnow_ms()
            with self.store.transaction("attempt.lost_end", job_id=a["job_id"], attempt_id=a["attempt_id"]) as tx:
                tx.execute("UPDATE attempts SET finished_at=COALESCE(finished_at,?) WHERE attempt_id=?",
                           (end, a["attempt_id"]))
        self._finalize(self.store.get_attempt(a["attempt_id"]), lost=True, census=census, began=began)

    def _relaunch_env(self, lane_id: str) -> dict[str, str]:
        """C-10.5, C-10.6: the credential a launch rebuilt after a restart needs.

        `launch.json` never holds a secret, so a launch read back from disk has
        none — and the identity check must ask the profile endpoint with exactly
        the credential that produced the reading. It is resolved again from the
        lane's own reference, kept in memory, and written nowhere. A credential
        that cannot be resolved leaves the check unverified, which is the honest
        answer: nobody can say whose that reading was.
        """
        env = {"SUBFLEET_LANE": lane_id}
        lane = self.store.get_lane(lane_id)
        if lane is None:
            return env
        try:
            env.update(resolve_credential(lane.credential))
        except (AdapterError, OSError, subprocess.SubprocessError) as exc:
            self.log.debug("credential unavailable for %s: %s", lane_id, type(exc).__name__)
        return self._provider_environment.additions(lane.provider, env)

    def _saved_launch(self, a: dict) -> Launch:
        if a["attempt_id"] in self._launches:
            return self._launches[a["attempt_id"]]
        adir = attempt_dir(self.root, a["job_id"], a["seq"])
        value = self._read_json(adir / "launch.json")
        if value:
            value.update(env_add=self._relaunch_env(a["lane_id"]), argv=tuple(value["argv"]), env_remove=tuple(value["env_remove"]))
            return Launch(**value)
        job = self._job(a["job_id"])
        return Launch((), {}, (), job.get("worktree") or job["workdir"], job["prompt_path"], str(adir / "stdout"), str(adir / "stderr"), None, None)

    def _salvage(self, job: dict, a: dict, *, retry: bool = True) -> tuple[list[dict], str | None, dict]:
        """C-13.1: a writable job's salvage at finalization; the artifacts, the
        checkpoint (HEAD after) and what the attempt's evidence records of it:
        `salvage_error` when salvage failed, and `salvage_skipped` (how many, and
        the first `SALVAGE_SKIPPED_SHOWN`) when the snapshot left out nested
        repositories with no commit, which then exist only in the worktree.

        The receipt `salvage.json` makes a replayed finalization take nothing
        twice. A transient git failure raises, so the worker tries again with
        its backoff, until `SALVAGE_TRIES` tries in all have failed (the count is
        in memory, so a restart starts it again); that failure, or any other, is
        recorded and finalization goes on without a salvage ref, which ends the
        attempt and frees its lane. Retention then keeps the dirty worktree
        (C-13.4). A quarantine's release passes `retry=False`: an operator's
        one-shot request is never offered again, so it records at once.
        """
        if job["sandbox"] != "workspace-write" or job.get("push_branch") is not None:
            return [], None, {}
        adir = attempt_dir(self.root, a["job_id"], a["seq"])
        receipt_path = adir / "salvage.json"
        receipt = self._read_json(receipt_path)
        if receipt is None:
            workspace = job.get("worktree") or job["workdir"]
            baseline = json.loads(a["evidence_json"] or "{}").get("baseline_commit") or job["workdir_head"]
            cap = self.policy["caps"]["workspace_git_timeout_s"]
            result = checkpoint = error = None
            skipped: list[str] = []
            # D-SALV-MISSING1: a worktree already removed (by retention, or by its owner
            # while the attempt sat in quarantine) holds nothing to salvage, which is no
            # failure. Asked of git, it read "git rev-parse failed", and the notice said
            # "the worktree is kept" of a path that was not there.
            gone = _gone(workspace)
            try:
                if not gone:
                    result = salvage(workspace, baseline, a["seq"],
                                     writable=True, state="finalizing", timestamp=a["reserved_at"],
                                     baseline_tree=a.get("baseline_tree"), timeout_s=cap, left_out=skipped)
                    checkpoint = git_head(workspace, timeout_s=cap)
            except (SalvageError, OSError) as exc:
                # Removed while the snapshot was taken, its absence is what failed.
                gone = not result and _gone(workspace)
                if not gone:
                    failures = self._salvage_failures[a["attempt_id"]] = self._salvage_failures.get(a["attempt_id"], 0) + 1
                    transient = getattr(exc, "transient", False) or transient_os_error(exc)
                    if retry and transient and failures < SALVAGE_TRIES:
                        raise
                    # The receipt reaches the attempt's evidence (`runs show`) and the
                    # job's notice, so it says how git ended, as C-6.8's record does:
                    # what git printed (a repository's own filters print there) goes to
                    # daemon.log only, scrubbed (C-25.7). A snapshot already written
                    # stands when only reading HEAD after it failed. Valid UTF-8, or the
                    # receipt could not be written, on this try or any other (N1).
                    stage = "checkpoint" if result else "salvage"
                    error = utf8_text(f"{stage} failed: {self._workspace_error(exc)[1]['error']}")[:500]
                    self.log.warning("attempt %s %s failed: %s", a["attempt_id"], stage, refusals.scrubbed_words(exc))
            if gone:
                skipped = []                     # its paths went with it
                self.log.info("attempt %s: %s", a["attempt_id"], WORKTREE_GONE)
            self._salvage_failures.pop(a["attempt_id"], None)
            # Every path as valid UTF-8: `json_bytes` cannot encode the surrogates
            # `os.fsdecode` carries a name that is not UTF-8 in, and a receipt that
            # cannot be written is a finalization that raises on every try.
            skipped = [path_text(path) for path in skipped]
            receipt = {"result": {**dataclasses.asdict(result), "skipped": skipped} if result else None,
                       "checkpoint": checkpoint, "error": error, "skipped": skipped}
            if gone:
                receipt["gone"] = True
            self._publish("salvage", receipt_path, json_bytes(receipt))
            self._boundary("salvage", job["job_id"], a["attempt_id"])
        result = receipt["result"]
        evidence = {"salvage_error": receipt["error"]} if receipt.get("error") else {}
        if receipt.get("gone"):
            evidence["salvage_gone"] = WORKTREE_GONE
        # A receipt written before `skipped` had its own key lists them in the result.
        skipped = receipt.get("skipped", (result or {}).get("skipped")) or []
        if skipped:
            evidence["salvage_skipped"] = _skipped(skipped)
            self.log.warning("attempt %s salvage left out %d nested repositor%s with no commit, first %r",
                             a["attempt_id"], len(skipped), "y" if len(skipped) == 1 else "ies", skipped[0])
        if not result:
            return [], receipt["checkpoint"], evidence
        ref = result.get("ref") or result.get("ref_name")
        commit = result.get("commit") or result.get("commit_sha")
        return ([{"role": "salvage", "path": ref, "sha256": hashlib.sha256(commit.encode()).hexdigest(), "bytes": 0}],
                receipt["checkpoint"], evidence)

    @staticmethod
    def _salvage_summary(job: dict, artifacts: list[dict], evidence: dict) -> str:
        """C-13.1: the notice's lines for what salvage could not save ("" when it saved
        everything): its error, the paths it left out, and where they still are; or that
        the worktree was already gone, when nothing was there to save or to keep."""
        lines = [evidence["salvage_error"]] if evidence.get("salvage_error") else []
        skipped = evidence.get("salvage_skipped")
        if skipped:
            lines.append(f"salvage left out {_left_out(skipped)}")
        if lines and (skipped or not artifacts):
            lines[-1] += f"; the worktree is kept: {job.get('worktree') or job['workdir']}"
        if evidence.get("salvage_gone"):
            lines.append(evidence["salvage_gone"])
        return "".join("\n" + line for line in lines)

    @staticmethod
    def _held_line(job: dict, held: dict) -> str:
        """C-13.1: a start snapshot admission held after a failed salvage (a
        `salvage.baseline_held` event's data), as one line of a notice."""
        line = f"the worktree after attempt a{held['seq'] - 1} is held under {held['ref']}"
        if held.get("skipped"):
            line += (f", which left out {_left_out(held['skipped'])}; "
                     f"the worktree is kept: {job.get('worktree') or job['workdir']}")
        return line

    def _earlier_attempt(self, tx, job: dict, *, before: int | None = None) -> str:
        """C-13.1, C-15.1: the notice's lines for a job's last attempt before `before`
        (any, when None), for a job that ends without finalizing another; "" when it
        has none.

        That is a job cancelled while it waits to try again, or failed, refused or
        skipped while its retry is prepared (`_fail_queued`, `_skip_revive`), and
        a retry that never launched or was quarantined. The attempt's line, as C-15.1 gives it
        (`attempt a<seq>: <class>, rc=<rc>: <detail>`), what its salvage could not
        save (`_salvage_summary`), and the start snapshot admission held after it
        when that salvage failed (`_pin_baseline`, named by its event), which no
        attempt records when no retry was reserved (the job was cancelled while
        it waited for capacity): it is recorded here as the job's last attempt's
        salvage artifact, so retention keeps it (C-13.4) and `runs show` lists it.
        Before, such a job's notice said "cancelled before launch" or gave only
        the retry's workspace error, and nothing of the failed salvage or the ref
        (review of ceacf18b, P2).

        An attempt that never launched (`_unlaunched`: its guardian could not be
        started, or the main/master re-check got no answer from git) changed
        nothing in the worktree, so the attempt before it is named too, back to
        one that ran: a retry reserved on a1's held snapshot and queued again at
        launch, then cancelled, had named only itself, and nothing of a1's failed
        salvage or of the ref that holds a1's work.
        """
        attempts = [dict(row) for row in tx.execute("SELECT * FROM attempts WHERE job_id=? ORDER BY seq",
                                                    (job["job_id"],)).fetchall()]
        earlier = [attempt for attempt in attempts if before is None or attempt["seq"] < before]
        if not earlier:
            return ""
        unlaunched = {row[0] for row in tx.execute(
            "SELECT attempt_id FROM events WHERE job_id=? AND kind='attempt.no_launch'", (job["job_id"],)).fetchall()}
        recorded = {row[0] for row in tx.execute(
            "SELECT r.path FROM artifacts r JOIN attempts a USING(attempt_id) WHERE a.job_id=? AND r.role='salvage'",
            (job["job_id"],)).fetchall()}
        events = [held for (data,) in tx.execute(
            "SELECT data_json FROM events WHERE job_id=? AND kind='salvage.baseline_held' ORDER BY event_id",
            (job["job_id"],)).fetchall() if (held := _held_event(data)) is not None]
        lines = ""
        for last in reversed(earlier):
            evidence = attempt_evidence(last["evidence_json"]) or {}
            # The attempt's own start snapshot (`baseline_ref`) holds the work of the
            # attempt before it, never its own: counted as its salvage, a retry whose
            # own salvage failed lost "the worktree is kept" (review of the P2 fix).
            own = [dict(row) for row in tx.execute("SELECT * FROM artifacts WHERE attempt_id=? AND role='salvage'",
                                                   (last["attempt_id"],)).fetchall()
                   if row["path"] != evidence.get("baseline_ref")]
            held = []
            for data in events:
                if data.get("after") != last["attempt_id"]:
                    continue
                artifact = {"role": "salvage", "path": data["ref"],
                            "sha256": hashlib.sha256(data["commit"].encode()).hexdigest(), "bytes": 0}
                if data["ref"] not in recorded:
                    self.store.add_artifact(attempts[-1]["attempt_id"], **artifact)
                    recorded.add(data["ref"])
                held.append((data, artifact))
            rc = "-" if last["rc"] is None else last["rc"]
            lines += (f"\nattempt a{last['seq']}: {last['outcome_class'] or 'unknown'}, rc={rc}: "
                      f"{last['outcome_detail'] or '-'}"
                      + self._salvage_summary(job, own + [artifact for _, artifact in held], evidence)
                      + "".join("\n" + self._held_line(job, data) for data, _ in held))
            if last["attempt_id"] not in unlaunched:
                break
        return lines

    def _turn_trees(self, job: dict, a: dict, *, retry: bool = True, error: str | None = None) -> dict:
        """C-26.10, C-26.14 (design D-25): a turn's end, taken while its leases are held.

        HEAD after, and for a writable turn whose admission took a start snapshot
        (the attempt's `baseline_tree`, C-6.8), the end snapshot through the same
        temporary index: a tree object, no ref, the real index and files untouched.
        The receipt `trees.json` makes a replayed finalization take nothing twice.
        A transient git failure raises, so the worker tries again with its
        backoff, until `TURN_TREE_TRIES` tries in all have failed (the first and
        two retries; the count is in memory, so a restart starts it again); that
        failure, or any other, is recorded and the turn ends without an end
        snapshot. A quarantine's
        release passes `retry=False` (an operator's one-shot request is never
        offered again, so it records at once), and `error` when writers may still
        be live: then no snapshot is taken and the error is what is recorded.
        """
        from .conversations import diff as turn_diff
        adir = attempt_dir(self.root, a["job_id"], a["seq"])
        path = adir / "trees.json"
        receipt = self._read_json(path)
        if receipt is None:
            writable = job["sandbox"] == "workspace-write"
            evidence = json.loads(a["evidence_json"] or "{}")
            receipt = {"workspace": job.get("worktree") or job["workdir"], "writable": writable,
                       "head_before": evidence.get("baseline_commit"),
                       "start_tree": a.get("baseline_tree") if writable else None,
                       "head_after": None, "end_tree": None, "skipped": [], "error": error}
            if error is None:
                try:
                    receipt.update(turn_diff.end_snapshot(
                        receipt["workspace"], head_before=receipt["head_before"], start_tree=receipt["start_tree"],
                        timeout_s=self.policy["caps"]["workspace_git_timeout_s"]))
                except (SalvageError, OSError) as exc:
                    failures = self._tree_failures[a["attempt_id"]] = self._tree_failures.get(a["attempt_id"], 0) + 1
                    transient = getattr(exc, "transient", False) or transient_os_error(exc)
                    if retry and transient and failures < TURN_TREE_TRIES:
                        raise
                    # As `_salvage`'s: `turn.diff` shows it, so git's own words are logged only.
                    receipt["error"] = utf8_text(f"end snapshot failed: {self._workspace_error(exc)[1]['error']}")[:500]
                    self.log.warning("attempt %s end snapshot failed: %s", a["attempt_id"], refusals.scrubbed_words(exc))
            self._tree_failures.pop(a["attempt_id"], None)
            receipt["at"] = utcnow()
            self._publish("trees", path, json_bytes(receipt))
            self._boundary("trees", job["job_id"], a["attempt_id"])
        turn = (self._read_json(self.root / "jobs" / job["job_id"] / "manifest.json") or {}).get("turn")
        if turn:
            self.conversations.record_trees(turn, a, receipt)
        return receipt

    @staticmethod
    def _artifact(path: Path, role: str) -> dict | None:
        try:
            opener = open_stream if role == "raw-stream" else open_regular
            with opener(path) as stream:
                digest = stream_digest(stream)
        except (FileNotFoundError, NotRegularFile):
            return None
        return {"role": role, "path": str(path), **digest}

    @staticmethod
    def _restore_outcome(data: dict) -> Outcome:
        data = dict(data)
        data["cls"] = OutcomeClass(data["cls"])
        data["readings"] = tuple(Reading(**{**row, "label": ReadingLabel(row["label"])}) for row in data.get("readings", ()))
        if data.get("closure"):
            closure = data["closure"]
            data["closure"] = Closure(**{**closure, "reason": ClosureReason(closure["reason"]),
                                         "clock_source": ClockSource(closure["clock_source"])})
        return Outcome(**data)

    def _freeze_stream(self, adir: Path, launch: Launch) -> Path:
        """C-4.3/C-9.2: copy once; replay the recorded daemon-owned inode."""
        return freeze_stream(adir, launch, self._publish, self.publish_hook, open_stream)

    def _finalize(self, a: dict, *, lost: bool = False, census: procs.Containment | None = None,
                  began: float | None = None) -> object:
        job = self._job(a["job_id"])
        actual = self.store.get_attempt(a["attempt_id"])
        current = self.store.one("SELECT MAX(seq) n FROM attempts WHERE job_id=?", (a["job_id"],))["n"]
        if job["state"] in TERMINAL or job["accepted_attempt_id"] or current != a["seq"] or actual["state"] not in ("starting", "running", "finalizing"):
            return
        if census is None and not self._cwd_census_due(a):
            return DEFERRED
        adir = attempt_dir(self.root, a["job_id"], a["seq"])
        adir.mkdir(mode=0o700, exist_ok=True)
        if census is None:
            began = time.monotonic()
            census = self._contain(a)
        # A loss hands over the census it was decided on, taken on its own cwd
        # clock (`_lost`): one census per due inspection (C-5.9).
        waiting_cwd = self._cwd_wait(a, census, began=time.monotonic() if began is None else began)
        if not census.containment_empty:
            # The guardian writes the receipt just before it exits, and processes
            # it already reaped can still be leaving the process table under
            # load. Allow a bounded settle window (C-5.9, exit_settle_s), re-running
            # the census on each tick, before declaring that writers remain.
            since = self._exit_settle.setdefault(a["attempt_id"], time.monotonic())
            if time.monotonic() - since < self.exit_settle_s:
                return
            self._exit_settle.pop(a["attempt_id"], None)
            # D-KILL4: no terminal state with live census pids. The writers that
            # remain are contained first (C-5.6 against the full census), and
            # only survivors quarantine; a verified-empty end finalizes from the
            # attempt's own receipt, as an empty census always did.
            census = self._contain_writers(a, census, "writers remain after exit receipt")
            if census is None:
                return
            # #240 round 2 paces the cwd wait from when its census began; the
            # protocol's last census has just been taken.
            waiting_cwd = self._cwd_wait(a, census, began=time.monotonic())
        if waiting_cwd:
            return
        self._exit_settle.pop(a["attempt_id"], None)
        receipt = self._read_json(adir / "exit.json")
        if abandoned_receipt(receipt):
            # D-QUAR-START1 (b): the guardian found the daemon's abandon and spawned
            # nothing; contained as any receipt is, the attempt ends unlaunched.
            self._unlaunched(actual, abandoned_detail(receipt), census=census)
            return
        # Persist the census's end before any fallible finalization work. A
        # replay after a failed launch read or salvage must not extend it.
        observed_exit_at = utcnow_ms()
        if not actual["finished_at"]:
            with self.store.transaction("attempt.provider_exited", job_id=a["job_id"],
                                        attempt_id=a["attempt_id"]) as tx:
                tx.execute("UPDATE attempts SET finished_at=COALESCE(finished_at,?) WHERE attempt_id=?",
                           (observed_exit_at, a["attempt_id"]))
        launch = self._saved_launch(a)
        result_path = adir / "finalization.json"
        result = self._read_json(result_path)
        # Round-3 receipts kept the failure only in outcome evidence. They are
        # durable verdicts too, even though their stream token is null.
        stream_failure = ((result.get("stream_capture")
                           or (result.get("outcome", {}).get("evidence") or {}).get("stream_capture"))
                          if result else None)
        frozen_stream, stream_receipt = None, {}
        if job["kind"] != "turn" and not stream_failure:
            checking_saved_copy = True
            try:
                if result is not None and "stream" in result:
                    frozen_stream, stream_receipt = restore_stream(adir, launch, result["stream"])
                else:
                    # A receipt proves capture even if verdict publication
                    # never finished. Only known absence permits first capture.
                    try:
                        (adir / "stream.freeze.json").lstat()
                    except FileNotFoundError:
                        checking_saved_copy = False
                    frozen_stream = self._freeze_stream(adir, launch)
                    stream_receipt = read_freeze_receipt(adir) or {}
                    if result is not None and stream_receipt.get("reset_finalization"):
                        # An older daemon replaced the copy but did not bind
                        # this legacy verdict to it before interruption.
                        raise InvalidFrozenStream(errno.ESTALE, "legacy verdict predates replacement stream copy")
            except Exception as exc:
                uncheckable = checking_saved_copy and not isinstance(exc, InvalidFrozenStream)
                if uncheckable:
                    failures = self._stream_check_failures[a["attempt_id"]] = (
                        self._stream_check_failures.get(a["attempt_id"], 0) + 1)
                    if failures < STREAM_CHECK_TRIES:
                        # An interrupted check proves nothing about the copy.
                        # Keep the verdict untouched; the worker retries with
                        # its existing backoff, as it does for salvage errors.
                        raise
                # Proven invalidity or exhausted checks fail capture, without
                # another read of the live candidate. Initial capture failures
                # still settle immediately and remain sticky on every replay.
                result = None
                frozen_stream, stream_receipt = None, {}
                stream_failure = {"status": "unreadable", "error_type": type(exc).__name__,
                                  "error": refusals.scrubbed_words(exc)[:500]}
                if uncheckable:
                    stream_failure["reason"] = "copy cannot be checked"
            self._stream_check_failures.pop(a["attempt_id"], None)
        if frozen_stream is not None:
            launch = dataclasses.replace(launch, raw_stream_path=str(frozen_stream))
        stream_token = stream_receipt.get("file")
        lane = self.store.get_lane(a["lane_id"])
        adapter = self.conversations.adapter(lane.provider) if job["kind"] == "turn" else self._adapter(lane.provider)
        if job["kind"] == "turn":
            self.conversations.release_socket(a["attempt_id"])
        receipt = self._read_json(adir / "exit.json")
        # The receipt on disk decides, not the verdict the caller reached before
        # reading it: a guardian found dead a moment after it published exit.json
        # completed its attempt (C-4.2). A missing receipt or missing return code
        # is a loss; the existence of a receipt alone cannot prove completion.
        lost = receipt is None or receipt.get("rc") is None
        # The verified-empty census above establishes an end even without a
        # receipt. Capture it before classification and salvage can take time.
        provider_finished_at = (receipt or {}).get("finished_at") or actual["finished_at"] or observed_exit_at
        if receipt and actual["state"] != "finalizing":
            self._begin_finalizing(a, receipt)
        rc = None if lost else receipt["rc"]
        if not lost and actual.get("killed_by") == "max_wall_s":
            # Receipt precedence must also reach legacy verdict reconciliation:
            # a superseded wall cannot keep a stale text failure authoritative.
            self._supersede_wall_cancel(actual, receipt)
            actual = self.store.get_attempt(a["attempt_id"])
            job = self._job(a["job_id"])
        older_verdict = False
        if lost:
            outcome = Outcome(OutcomeClass.UNKNOWN, "guardian lost without exit receipt" if receipt is None
                              else "guardian exit receipt has no return code",
                              evidence={"stream_capture": stream_failure} if stream_failure else {})
            attest_status, served_model = "unattested", None
            if stream_failure:
                if result is None:
                    result = {"outcome": dataclasses.asdict(outcome),
                              "attestation": dataclasses.asdict(AttestationResult(
                                  Attestation.UNATTESTED, None, "provider stream unreadable")),
                              "rule": FINALIZATION_RULE, "stream": None,
                              "stream_capture": {**stream_failure, "class": outcome.cls.value}}
                    self._publish("finalization", result_path, json_bytes(result))
                outcome = self._restore_outcome(result["outcome"])
        else:
            if result is None:
                if stream_failure:
                    incomplete_codex = lane.provider == "codex" and job["kind"] != "turn"
                    if stream_failure.get("reason") == "copy cannot be checked":
                        detail = "provider stream copy could not be checked: retry checks exhausted"
                    else:
                        detail = ("Codex exited before its turn completed" if incomplete_codex
                                  else "provider stream unreadable: completion could not be verified")
                    outcome = Outcome(OutcomeClass.TRANSIENT if incomplete_codex else OutcomeClass.UNKNOWN,
                                      detail, evidence={"stream_capture": stream_failure})
                    attest = AttestationResult(Attestation.UNATTESTED, None, "provider stream unreadable")
                else:
                    exit_info = ExitInfo(**{k: receipt.get(k) for k in ("rc", "signal", "wall_s", "child_pid", "spawn_error")})
                    outcome = adapter.classify(adir, launch, exit_info)
                    if exit_info.spawn_error:
                        outcome = dataclasses.replace(outcome, detail=exit_info.spawn_error)
                    attest = adapter.attest(adir, launch, outcome, a["model_requested"])
                result = {"outcome": dataclasses.asdict(outcome), "attestation": dataclasses.asdict(attest),
                          "rule": FINALIZATION_RULE, "stream": stream_token}
                if stream_failure:
                    result["stream_capture"] = {**stream_failure, "class": outcome.cls.value}
                self._publish("finalization", result_path, json_bytes(result))
            # A replay of this daemon's own verdict must reach its first pass's
            # class (C-4.3): a transient attempt whose salvage timed out (C-13.1)
            # is finalized again and still retries.
            older_verdict = result.get("rule") != FINALIZATION_RULE
            outcome = self._restore_outcome(result["outcome"])
            attest_status = Attestation(result["attestation"]["status"]).value
            served_model = result["attestation"]["served_model"]

        def artifact(path: Path, role: str) -> dict | None:
            try:
                return self._artifact(path, role)
            except OSError:
                if not stream_failure:
                    raise
                # The source's read error may affect stdout or other evidence
                # too. Diagnostics must not repeat it and hide this death.
                return None

        deliverable_path = adir / "deliverable.md"
        if not deliverable_path.exists() and not lost and not stream_failure:
            contents = adapter.deliverable(adir, launch, outcome)
            self._publish("deliverable", deliverable_path, contents or b"")
        deliverable = None if stream_failure else artifact(deliverable_path, "deliverable")
        # C-12.6: cached acceptance uses the fresh provider's content boundary,
        # not the artifact's byte count. Preserve the captured payload itself.
        nonblank_deliverable = False
        if deliverable and not stream_failure:
            payload = read_regular(deliverable_path)
            nonblank_deliverable = bool(payload.decode("utf-8", "replace").strip()
                                       if lane.provider == "claude" else payload.strip())
        # finalization.json keeps the adapter's verdict. Reconciliation and
        # overrides use the frozen stream, captured deliverable, exit receipt
        # and attempt row on every replay (C-4.3), before any lane, closure or
        # acceptance effect. Keep the original verdict beside the deciding class.
        provider_verdict = {"class": outcome.cls.value, "detail": outcome.detail}
        if not lost and lane.provider == "codex" and job["kind"] != "turn":
            from .adapters.codex import completion_evidence
            completion = ({"turn_completed": False, "turn_failed": False, "last_event_type": None}
                          if stream_failure else completion_evidence(adir, launch))
            outcome = dataclasses.replace(outcome, evidence={**outcome.evidence, **completion})
            spawn_error = receipt.get("spawn_error") or outcome.evidence.get("spawn_error")
            if (older_verdict and outcome.cls != OutcomeClass.OK and rc == 0
                    and completion["turn_completed"] and not completion["turn_failed"]
                    and not spawn_error and not actual.get("killed_by")
                    and nonblank_deliverable):
                # C-9.2: an older daemon's authentication/text verdict can precede
                # verified success. The captured bytes decide presence; never
                # reclassify or re-extract a result already frozen on disk.
                # Claude's structured admission verdicts and conversation
                # driver outcomes are outside this detached Codex rule.
                outcome = dataclasses.replace(outcome, cls=OutcomeClass.OK,
                                              detail="Codex completed with a deliverable", closure=None,
                                              evidence={**outcome.evidence, "admission": "deliverable with exit 0"})
            if outcome.cls == OutcomeClass.OK and (completion["turn_failed"] or spawn_error):
                outcome = dataclasses.replace(outcome, cls=OutcomeClass.UNKNOWN,
                                              detail=spawn_error or "Codex turn failed without a verified deliverable")
        # Keep the verdict the killed-attempt rule used before completion-proof
        # classification. Its downgrade now runs after the atomic wall check.
        stopped_ok = outcome.cls == OutcomeClass.OK
        if outcome.cls == OutcomeClass.OK and lane.provider == "codex" and job["kind"] != "turn":
            # C-9.2, D-SHUT1: a cached verdict can predate the adapter's rule.
            # Acceptance always needs proof from this attempt's frozen stream,
            # never last.md or a receipt's claimed completion evidence.
            if not completion["turn_completed"]:
                outcome = dataclasses.replace(outcome, cls=OutcomeClass.TRANSIENT,
                                              detail="Codex exited before its turn completed")
        if outcome.cls == OutcomeClass.OK and job["kind"] != "turn" and not nonblank_deliverable:
            outcome = dataclasses.replace(outcome, cls=OutcomeClass.UNKNOWN, detail="empty deliverable with rc 0")
        if not lost and self._answered(outcome, provider_verdict["class"]):
            # C-6.14: before the attempt leaves flight, so a pilot that answered and
            # ended at once frees its lane rather than handing the hold to another.
            self._record_answer(a["lane_id"], "finalization", attempt=a)
        artifacts = [x for x in [deliverable,
                     artifact(Path(launch.stdout_path), "stdout"),
                     artifact(Path(launch.stderr_path), "stderr"),
                     artifact(adir / "launch.json", "launch"),
                     artifact(Path(launch.stdin_path), "prompt-sent")
                     if launch.stdin_path and Path(launch.stdin_path).name == "prompt.sent.md" else None,
                     artifact(adir / "lane.log", "lane-log"),
                     artifact(frozen_stream, "raw-stream") if stream_receipt.get("events") else None,
                     artifact(self.root / "jobs" / job["job_id"] / "manifest.json", "manifest")] if x]
        # C-26.10: a turn works in its conversation's workspace and writes no salvage ref;
        # its receipt records HEAD after and its end snapshot (C-26.14).
        trees, salvage_evidence = None, {}
        if job["kind"] == "turn":
            salvage_artifacts, checkpoint = [], None
            trees = self._turn_trees(job, a)
        else:
            salvage_artifacts, checkpoint, salvage_evidence = self._salvage(job, a)
        artifacts.extend(salvage_artifacts)
        wall_exited = self._wall_exited_descendants(a["job_id"]) if actual.get("killed_by") == "max_wall_s" else set()
        review_result = None
        if (is_review_job(job) and not lost and outcome.cls == OutcomeClass.OK and nonblank_deliverable
                and (rc == 0 or job["kind"] == "turn")):
            # D-REVIEW-CONTRACT1 (A1 review r1, P2): parse before the store's
            # write transaction, never inside it, and at most MAX_REVIEW_BYTES.
            # The transaction keeps it only if it accepts this attempt; it can
            # only veto an `ok` it would have accepted here, never make one.
            review_result = parse_review_deliverable(payload)
        with self.store.transaction("attempt.accepted", job_id=a["job_id"], attempt_id=a["attempt_id"]) as tx:
            job = self._job(a["job_id"])
            current = tx.execute("SELECT MAX(seq) FROM attempts WHERE job_id=?", (job["job_id"],)).fetchone()[0]
            actual = self.store.get_attempt(a["attempt_id"])
            eligible_states = ("starting", "running", "finalizing") if lost else ("finalizing",)
            if current != a["seq"] or actual["state"] not in eligible_states or job["accepted_attempt_id"] or job["state"] in TERMINAL:
                return
            if actual.get("killed_by") == "max_wall_s" and not lost:
                # Any natural provider exit wins if its receipt proves it was
                # before the signal. Completion after a signal never wins.
                self._supersede_wall_cancel(actual, receipt)
                job = self._job(a["job_id"])
                actual = self.store.get_attempt(a["attempt_id"])
            turn_exit_proven = (job["kind"] == "turn" and actual.get("killed_by")
                                and self._receipt_precedes_signal(actual, receipt or {}))
            if actual.get("killed_by") and (stopped_ok and not turn_exit_proven or actual["killed_by"] == "max_wall_s"):
                # C-9.2: an attempt the daemon signalled (an operator's kill, the
                # wall limit, recovery) did not finish, whatever its rc and its
                # deliverable say. Codex exits 0 on SIGTERM and leaves its last
                # interim message in last.md, which classify reads as a completed
                # turn (incident: 2026-09-24, three cancelled Codex jobs recorded
                # `ok` with rc 0 and deliverables of 32 to 61 words such as "I am
                # checking the newer validation code before finalizing").
                # A turn's recorded completion (C-24.4) can survive containment
                # only when no daemon signal was delivered or its provider exit
                # provably preceded that signal. Changing the effective requester
                # to a client cannot turn a post-signal completion back into ok.
                outcome = dataclasses.replace(
                    outcome, cls=OutcomeClass.UNKNOWN,
                    detail=f"stopped by {actual['killed_by']}: exit {rc} after the daemon's signal "
                           f"is not a finished deliverable")
            request = self._cancel_info(job["job_id"]) or {}
            if actual.get("killed_by") == "max_wall_s" and request.get("parent_job_id"):
                outcome = dataclasses.replace(outcome, detail=f"stopped by max_wall_s from parent {request['parent_job_id']}: {outcome.detail}")
            cancel = bool(job["cancel_requested_at"])
            ok = not lost and rc == 0 and outcome.cls == OutcomeClass.OK
            if job["kind"] == "turn":
                # C-24.4: provider completion decides a turn's class independently
                # of rc. An acknowledged client cancel still decides its job's
                # terminal state; a final wall stop also keeps the cancel veto.
                ok = not lost and outcome.cls == OutcomeClass.OK
                cancel = cancel and (not ok or actual.get("killed_by") == "max_wall_s" or request.get("by") == "client")
            # A truncated or replaced stream cannot retract an answer.
            if (outcome.cls in (OutcomeClass.LIMITED, OutcomeClass.AUTH_DEAD)
                    and self._attempt_answered(tx, a)):
                outcome = dataclasses.replace(outcome, evidence={**(outcome.evidence or {}), "model_answered": True})
            previous_transient = self._earlier_transients(tx, job["job_id"], a)
            # C-4.5: a lane fault (an `auth-dead` lane, on an unpinned job whose
            # workspace it left as it found it) moves the job on to the next
            # candidate as `limited` does, and `max_attempts` does not count it.
            moved = (outcome.cls == OutcomeClass.AUTH_DEAD and
                     self._uncharged(tx, job["job_id"], before=a["seq"], reason="lane_fault"))
            fault = None if lost or cancel or moved else self._lane_fault(job, a, outcome, checkpoint,
                                                                           salvage_artifacts, salvage_evidence)
            # C-23.44: a job that already moved on from one auth-dead lane and meets
            # another is itself the common factor. It ends, and this lane stays
            # enabled for the next attempt there to judge.
            again = not lost and outcome.cls == OutcomeClass.AUTH_DEAD and moved > 0
            limited = (not lost and not cancel and outcome.cls == OutcomeClass.LIMITED
                       and not job["pinned_lane"] and job["kind"] != "turn"
                       and (outcome.evidence or {}).get("model_answered") is False
                       and self._unchanged_workspace(job, a, checkpoint, salvage_artifacts, salvage_evidence)
                       and not self._uncharged(tx, job["job_id"], before=a["seq"], reason="limited"))
            retry = (not cancel and (fault is not None or limited or self._attempts_left(tx, job, a) and
                     ((lost and job["sandbox"] == "read-only") or
                      (outcome.cls == OutcomeClass.LIMITED and not job["pinned_lane"]) or
                      (outcome.cls == OutcomeClass.TRANSIENT and not (job["pinned_lane"] and previous_transient)))))
            attempt_state = "interrupted" if cancel else "lost" if lost else "succeeded" if ok else "failed"
            job_state = "cancelled" if cancel else "waiting" if retry else "lost" if lost else "succeeded" if ok else "failed"
            accepted = a["attempt_id"] if ok and not cancel else None
            evidence = json.loads(actual["evidence_json"] or "{}")
            evidence.pop("lane_fault", None)
            evidence.pop("not_counted", None)
            evidence.update(classification=outcome.evidence, checkpoint=checkpoint, **salvage_evidence)
            if accepted and review_result is not None:
                # D-REVIEW-CONTRACT1: the captured accepted deliverable decides;
                # format and severity never change acceptance or retry policy.
                evidence["review"] = review_result
                tx.execute("INSERT INTO events(ts,kind,job_id,attempt_id,data_json) VALUES(?,?,?,?,?)",
                           (utcnow(), "job.review_result", job["job_id"], accepted, json.dumps(evidence["review"])))
            if census.cwd_pids:
                evidence['cwd_holders'] = census.to_dict()['cwd_holders']
            if trees is not None:
                evidence["turn_trees"] = {k: trees.get(k) for k in ("head_before", "head_after", "start_tree",
                                                                     "end_tree", "skipped", "error")}
            if provider_verdict["class"] != outcome.cls.value:
                evidence["provider_verdict"] = {**provider_verdict, "killed_by": actual.get("killed_by")}
            if fault is not None:
                evidence["lane_fault"] = fault
            if limited:
                evidence["not_counted"] = "limited"
            if again:
                evidence["auth_dead_again"] = {"lane_id": a["lane_id"], "lane_left_enabled": True}
            # C-9.5, D-CAP1 (release #207): the provider refused this job's model for capacity. A job a
            # steer applies to walks that model last until MODEL_CAPACITY_STEER_S after this attempt
            # finished, and is due at the next pass rather than on the same pair 60 s on; a job pinned to
            # the model keeps that retry. No closure, no lane disabled or excluded. "Finished" is the
            # provider's own exit time (#223, C-4.6), the same instant the row records.
            steered = (not lost and outcome.cls == OutcomeClass.TRANSIENT
                       and outcome.evidence.get("model_capacity") is True and scheduler.capacity_steerable(job))
            if steered:
                evidence["capacity_steer"] = {"model_id": a["model_requested"],
                                              "until": _later(provider_finished_at, MODEL_CAPACITY_STEER_S)}
            # C-4.5: a transient retry is due `TRANSIENT_RETRY_DELAY_S` after this finalization, which
            # may be well after the provider's exit (load, a restart); the deadline is kept with the
            # attempt, so a task hold keeps exactly it, not the exit plus 60 s (C-11.10, review r3
            # of #260, R3-2).
            next_check = after(TRANSIENT_RETRY_DELAY_S if outcome.cls == OutcomeClass.TRANSIENT and not steered
                               else 0) if retry else None
            if retry and outcome.cls == OutcomeClass.TRANSIENT and not steered:
                evidence["retry_due_at"] = next_check
            tx.execute("UPDATE attempts SET state=?,rc=?,outcome_class=?,outcome_detail=?,evidence_json=?,attestation=?,model_served=?,native_session_id=COALESCE(?,native_session_id),transcript_path=?,finished_at=? WHERE attempt_id=?",
                       (attempt_state, rc, outcome.cls.value, outcome.detail, json.dumps(evidence), attest_status, served_model,
                        outcome.native_session_id, outcome.transcript_path, provider_finished_at, a["attempt_id"]))
            # A provider that exited on its own keeps its result, even when a
            # down or delayed daemon missed the deadline. Keep the overrun for
            # online/offline runs show without turning it into a cancellation.
            # query() shares this transaction's writer connection, so it already
            # sees the terminal class above. Charge this attempt as it ran live;
            # only earlier attempts can give their time back for this comparison.
            running_s = self._running_s(job["job_id"], finishing_attempt_id=a["attempt_id"])
            if not lost and not actual.get("killed_by") and running_s > job["max_wall_s"]:
                evidence["wall_overrun"] = {
                    "running_s": running_s, "max_wall_s": job["max_wall_s"],
                    "overrun_s": running_s - job["max_wall_s"],
                    "provider_finished_at": provider_finished_at,
                    "reason": "provider exited before the daemon enforced the wall"}
                tx.execute("UPDATE attempts SET evidence_json=? WHERE attempt_id=?",
                           (json.dumps(evidence), a["attempt_id"]))
            for artifact in artifacts:
                self.store.add_artifact(a["attempt_id"], **artifact)
            if outcome.cls == OutcomeClass.AUTH_DEAD and not again:
                self.store.update_lane(a["lane_id"], enabled=0)
                self.timers.record_auth_dead(a["lane_id"])
            self._record_identity(a["lane_id"], outcome)   # C-10.6
            for reading in outcome.readings:
                self.store.add_reading(reading)
            if outcome.closure:
                self.store.add_closure(outcome.closure)
            tx.execute("DELETE FROM leases WHERE holder=? AND lease_key LIKE 'lane:%'", (a["attempt_id"],))
            job_rc = 130 if cancel else None if retry else 125 if lost else rc
            if not cancel and not retry and not lost:
                job_rc = {OutcomeClass.LIMITED: 4,  # C-17.3: a final limited attempt reports 4, pinned or not
                          OutcomeClass.AUTH_DEAD: 5, OutcomeClass.CLI_TOO_OLD: 6}.get(outcome.cls, rc)
            tx.execute("UPDATE jobs SET state=?,rc=?,accepted_attempt_id=?,finished_at=?,wait_reason=?,next_check_at=? WHERE job_id=?",
                       (job_state, job_rc, accepted, None if retry else utcnow(), "capacity" if retry else None, next_check, job["job_id"]))
            self._cascade_final_wall(a, wall_exited)
            if accepted and job.get("push_branch") is not None:
                # Recovery and retention use the existing indexed holder query.
                # Keep the bundle pinned until its post-accept publication ends.
                tx.execute("INSERT INTO leases(lease_key,holder,acquired_at) VALUES(?,?,?)",
                           ("push:" + job["job_id"], job["job_id"], utcnow()))
            if not retry:
                if not accepted:
                    tx.execute("DELETE FROM leases WHERE holder IN (?,?)" +
                               (" AND lease_key NOT LIKE 'worktree:%'" if census.cwd_pids else ''),
                               (job["job_id"], a["attempt_id"]))
                    if census.cwd_pids:
                        self._keep_for_cwd(tx, job["job_id"], a["attempt_id"])     # C-5.5
                uncertainty = f"; {attest_status}" if attest_status != "attested" else ""
                # C-15.1: the header is the job's (see `_notice`); the summary is
                # the final attempt's evidence, and says what became of an output
                # the job did not accept, so nobody reads it as the result.
                summary = (f"attempt a{a['seq']}: {outcome.cls.value}, rc={'-' if rc is None else rc}: "
                           f"{outcome.detail}{uncertainty}")
                if not accepted and deliverable and deliverable["bytes"]:
                    # A safeguard's stop names no path to the partial report nobody may read.
                    summary += ("\npartial output kept, not accepted" if outcome.cls is OutcomeClass.CONTENT_FILTER
                                else f"\noutput kept, not accepted: {deliverable_path}")
                    if job["out_path"]:
                        summary += f"; -o {job['out_path']} was not written"
                summary += self._salvage_summary(job, salvage_artifacts, salvage_evidence)
                summary += self._cwd_notice(census)
                if receipt and receipt.get("spawn_error") and receipt.get("child_pid") is None:
                    # C-13.1, C-15.1: no provider ran (refused on main at launch, a home
                    # or credential that could not be resolved, a binary that could not
                    # be spawned), so nothing changed in the worktree, and the attempt
                    # before it is named as for one that never launched (review of the
                    # P2 fix: a1's failed salvage and the ref holding its work were in
                    # no notice).
                    summary += self._earlier_attempt(tx, job, before=a["seq"])
                self._notice(tx, job, summary)
        self.__dict__.get('_last_observed_alive_write', {}).pop(a['attempt_id'], None)
        self._cleanup_attempt_tmpdir(a, census)
        if stream_failure:
            self.log.warning("attempt %s stream capture failed (%s): %s", a["attempt_id"],
                             stream_failure["error_type"], stream_failure["error"])
        if fault is not None:
            self.log.warning("job %s: lane %s went auth-dead on attempt a%d (%s); the lane is disabled and the "
                             "job moves on to the next lane, this attempt not counted (C-4.5)",
                             job["job_id"], a["lane_id"], a["seq"], outcome.detail)
        if again:
            self.log.warning("job %s: attempt a%d met auth-dead on a second lane, %s (%s); two lanes refusing one "
                             "job points at the job, so %s is left enabled and the job ends (C-23.44)",
                             job["job_id"], a["seq"], a["lane_id"], outcome.detail, a["lane_id"])
        if not retry:
            self._boundary("terminal", a["job_id"], a["attempt_id"])
            self._boundary("notice", a["job_id"], a["attempt_id"])
        if accepted:
            self._export(job["job_id"])
        self._notify()

    @staticmethod
    def _lane_fault(job: dict, a: dict, outcome: Outcome, checkpoint: str | None,
                    salvage_artifacts: list[dict], salvage_evidence: dict) -> dict | None:
        """C-4.5: what makes an attempt's `auth-dead` its lane's fault and not the
        job's, as its evidence records it, or None.

        The lane refused the credential (C-9.3: an organisation block, a revoked
        token, an explicit refusal, all from the CLI's own words, never the
        model's), so the next lane can run the job; the job pinned no lane, so it
        may move; it is no conversation turn (its conversation decides its
        failover, C-26.7); and the attempt changed nothing the next one would
        start from: the job is read-only, or its salvage found the end tree equal
        to the start snapshot (no ref written, none left out, no error) and HEAD
        where it was, and its model never answered (`model_answered` False: nothing
        ran, so nothing outside the worktree changed either). A job the lane could
        have changed waits for reconciliation (C-13.3) as before. The caller gives a
        job one lane fault: a second `auth-dead` ends it (`_finalize`). 2026-09-30: an organisation disabled claude-5's
        Claude Code access, and 37 jobs from about 20 sessions failed there with
        rc 5, after one attempt each, while other lanes were coming back.
        """
        if outcome.cls != OutcomeClass.AUTH_DEAD or job["pinned_lane"] or job["kind"] == "turn":
            return None
        answered = (outcome.evidence or {}).get("model_answered")
        if job["sandbox"] != "read-only" and answered is not False:
            # A writable attempt whose model answered may have pushed, commented or
            # written outside its worktree, which no tree shows.
            return None
        if not Daemon._unchanged_workspace(job, a, checkpoint, salvage_artifacts, salvage_evidence):
            return None
        fault = {"class": outcome.cls.value, "lane_id": a["lane_id"], "seq": a["seq"], "model_answered": answered}
        if job["sandbox"] == "read-only":
            return {**fault, "workspace": "read-only"}
        return {**fault, "workspace": "unchanged", "head": checkpoint}

    @staticmethod
    def _unchanged_workspace(job: dict, a: dict, checkpoint: str | None,
                             salvage_artifacts: list[dict], salvage_evidence: dict) -> bool:
        """C-4.5: one workspace test for both a dead login and an unanswered limit."""
        if job["sandbox"] == "read-only":
            return True
        baseline = json.loads(a["evidence_json"] or "{}").get("baseline_commit") or job["workdir_head"]
        return not salvage_artifacts and not salvage_evidence and bool(checkpoint) and checkpoint == baseline

    @staticmethod
    def _uncharged(conn, job_id: str, *, before: int, reason: str | None = None) -> int:
        """C-4.5: count recorded exemptions in the retry transaction, optionally for just one rule."""
        rows = conn.execute("SELECT outcome_class,outcome_detail,evidence_json FROM attempts "
                            "WHERE job_id=? AND seq<? AND state='failed'", (job_id, before))
        return sum(1 for row in rows if (why := not_counted(row)) and (reason is None or why == reason))

    def _attempts_left(self, conn, job: dict, a: dict) -> bool:
        """May the job retry after charging this attempt? Sequence numbers include every reservation."""
        return a["seq"] - self._uncharged(conn, job["job_id"], before=a["seq"]) < job["max_attempts"]

    _moved_on = staticmethod(render.attempt_accounting)

    def _export(self, job_id: str) -> None:
        with self._busy_lock:
            lock = self._export_locks.setdefault(job_id, threading.Lock())
        with lock:
            self._export_locked(job_id)

    def _export_locked(self, job_id: str) -> None:
        job = self._job(job_id)
        aid = job["accepted_attempt_id"]
        a = self.store.get_attempt(aid) if aid else None
        if a and job.get("push_branch") is not None and not self._push_settled(job_id):
            # C-8.5 (review P3-5): one thread publishes every push, so pushes
            # wait for each other there and never hold a pool worker. Leases
            # stay until it ends; the pass after it exports and releases them
            # by the rules below, as for any job. Only an accepted attempt
            # has a bundle to push; without one, the export fails below.
            self._schedule("push:" + job_id, self._push_job, job_id, paced=True, pool=self.pushes)
            return
        export_error = None if a else "export failed: no accepted attempt"
        if not aid:
            ended = self.store.one("SELECT attempt_id FROM attempts WHERE job_id=? "
                                   "AND state IN ('succeeded','failed','cancelled','lost') ORDER BY seq DESC LIMIT 1",
                                   (job_id,))
            aid = ended["attempt_id"] if ended else None
        exported = None
        already = aid and self.store.one("SELECT 1 FROM artifacts WHERE attempt_id=? AND role='export'", (aid,))
        if job["out_path"] and a and not already:
            claim = resource_leases.OutputClaim.prepare(self.store.query, job["out_path"])
            with self.store.transaction("job.export_decided", job_id=job_id) as tx:
                read = lambda sql, params: tx.execute(sql, params).fetchall()  # noqa: E731
                held = claim.holds(read, owner=job_id)  # oldest acquired_at, then holder and key
                # Re-read after the lease census: another export may have
                # committed its decision and released its lease meanwhile.
                export_error = tx.execute("SELECT export_error FROM jobs WHERE job_id=?", (job_id,)).fetchone()[0]
                if not export_error:
                    if not held:
                        export_error = "export failed: output lease not held"
                    elif held[0][1] != job_id:
                        export_error = f"superseded by {held[0][1]}"
                    else:
                        # Persist the winner before it releases its guard. A
                        # legacy loser still holds its leases while running,
                        # but cannot publish after the winner has finished.
                        for holder in sorted({holder for _, holder in held} - {job_id}):
                            self._export_error(tx, holder, f"superseded by {job_id}")
        if job["out_path"] and a and not already and not export_error:
            try:
                artifact = self.store.one("SELECT * FROM artifacts WHERE attempt_id=? AND role='deliverable'", (aid,))
                if not artifact:
                    raise OSError("accepted deliverable is missing")
                contents = read_regular(artifact["path"])          # only a regular file, never waiting in open()
                destination = Path(job["out_path"])
                if hashlib.sha256(contents).hexdigest() != artifact["sha256"]:
                    raise OSError("accepted deliverable digest changed")
                self._publish("export", destination, contents)
                self._boundary("export", job_id, aid)
                exported = {"role": "export", "path": str(destination), "sha256": artifact["sha256"], "bytes": artifact["bytes"]}
            except OSError as exc:
                export_error = f"export failed: {type(exc).__name__} (errno={exc.errno})"
        try:
            keep_worktree = bool(self._worktree_observers(job))
        except (procs.InspectionError, OSError, ValueError):
            keep_worktree = True
        with self.store.transaction("job.export_failed" if export_error else "job.exported", job_id=job_id, attempt_id=aid) as tx:
            if exported:
                self.store.add_artifact(aid, **exported)
            if export_error:
                self._export_error(tx, job_id, export_error)
            tx.execute("DELETE FROM leases WHERE holder IN (?,?)" +
                       (" AND lease_key NOT LIKE 'worktree:%'" if keep_worktree else ''), (job_id, aid))
            if keep_worktree:
                self._keep_for_cwd(tx, job_id, aid)                                  # C-5.5
        self._notify()

    @staticmethod
    def _export_error(tx, job_id: str, error: str) -> None:
        """Persist the refusal and annotate an existing notice once, even on replay."""
        tx.execute("UPDATE jobs SET export_error=? WHERE job_id=? AND "
                   "(export_error IS NULL OR export_error<>?)", (error, job_id, error))
        # A legacy loser may still be running when the winner decides. Its
        # completion notice then appears later, before the loser's own export.
        Daemon._notice_detail(tx, job_id, error, once=True)

    @staticmethod
    def _notice_detail(tx, job_id: str, detail: str, *, once: bool = False) -> None:
        """Preserve the notice body and keep capability evidence last."""
        rows = tx.execute("SELECT notice_id,text FROM notices WHERE job_id=?", (job_id,)).fetchall()
        for notice_id, text in rows:
            if not once or detail not in text:
                tx.execute("UPDATE notices SET text=? WHERE notice_id=?",
                           (render.append_notice_detail(text, detail), notice_id))

    #: C-8.5: a push whose verification was cut short this many times (a
    #: restart, or a fault of the daemon's own) fails instead of retrying again.
    PUSH_INTAKES = 3

    def _push_root(self, job: dict) -> Path:
        """C-8.5: where the job writes `.subfleet/push.bundle`: the directory it
        starts in, an in-place job's workdir or the standalone checkout the
        daemon allocated (`_workspace`)."""
        return Path(job["workdir"]) if job["in_place"] else self.root / "worktrees" / job["job_id"]

    def _push_environment(self, job: dict) -> dict[str, str]:
        """C-8.5: the absolute path of the job's bundle, beside its prompt's note."""
        if job.get("push_branch") is None:
            return {}
        return {"SUBFLEET_PUSH_BUNDLE": str(self._push_root(job).joinpath(*host_push.BUNDLE_PATH))}

    def _push_settled(self, job_id: str) -> bool:
        row = self.store.one("SELECT result FROM job_pushes WHERE job_id=?", (job_id,))
        return row is not None and row["result"] != "pending"

    def _push_job(self, job_id: str) -> None:
        """C-8.5: acceptance is committed; every external operation is off-lock,
        on the one push thread (`self.pushes`), so pushes are serialized.

        A durable pending row precedes intake. `pushing_at` is committed with
        the ownership claim immediately before `git push`: a pending row without
        it sent nothing, and is verified again from the start (at most
        PUSH_INTAKES times); a row with it may have reached the remote, so a
        replay reports uncertainty for manual reconciliation instead of pushing
        a second time.
        """
        job = self._job(job_id)
        if job.get("push_branch") is None or not job["accepted_attempt_id"]:
            return
        previous = self.store.one("SELECT * FROM job_pushes WHERE job_id=?", (job_id,))
        if previous and previous["result"] != "pending":
            return
        branch, remote = job["push_branch"], job["push_remote"]
        sha = error = None
        if previous and previous["pushing_at"]:
            sha = previous["sha"]
            error = ("host push interrupted after it began sending; inspect the remote "
                     "before a human or hub push")
        elif previous and previous["intakes"] >= self.PUSH_INTAKES:
            error = (f"host push verification was interrupted {previous['intakes']} times; "
                     "nothing was sent")
        else:
            with self.store.transaction("push.intake", job_id=job_id) as tx:
                if previous:
                    # Nothing was sent: verify again from the start.
                    tx.execute("UPDATE job_pushes SET sha=NULL,started_at=?,intakes=intakes+1 "
                               "WHERE job_id=? AND result='pending' AND pushing_at IS NULL", (utcnow(), job_id))
                else:
                    tx.execute("INSERT INTO job_pushes(job_id,branch,remote,started_at,result) "
                               "VALUES(?,?,?,?,'pending')", (job_id, branch, remote, utcnow()))
            try:
                sha = self._publish_bundle(job)
            except (OSError, ValueError, protocol.ProtocolError) as exc:
                sha = getattr(exc, "sha", None)
                error = (f"host push failed: {type(exc).__name__}"
                         if isinstance(exc, (OSError, UnicodeError)) else str(exc))
        result = "failed" if error else "succeeded"
        line = (f"push failed: {error}; work remains accepted for a human or hub push" if error
                else f"pushed {sha} to {remote} branch {branch}")
        with self.store.transaction("push." + result, job_id=job_id, data={"branch": branch, "remote": remote,
                                                                          "sha": sha, "result": result}) as tx:
            tx.execute("UPDATE job_pushes SET sha=?,result=?,error=?,finished_at=? WHERE job_id=?",
                       (sha, result, error, utcnow(), job_id))
            tx.execute("UPDATE jobs SET push_error=?,push_sha=? WHERE job_id=?",
                       (error, sha if not error else None, job_id))
            if not error:
                tx.execute("UPDATE job_owned_branches SET sha=?,job_id=? WHERE remote_key=? AND branch_key=?",
                           (sha, job_id, host_push.ownership_key(remote), host_push.fold(branch)))
            self._notice_detail(tx, job_id, line)

    def _publish_bundle(self, job: dict) -> str:
        """Intake, verify and publish one accepted job's bundle; the pushed SHA."""
        if job.get("task") == "review" or job["kind"] == "gate-review":
            raise host_push.PushError("review publish: denied")
        branch, remote = job["push_branch"], job["push_remote"]
        settings = host_push.check_policy(branch, remote, self.policy, job["push_default_branch"])
        family = job
        while family.get("parent_job_id") and not family["independent"]:
            family = self._job(family["parent_job_id"])
        attempt = self.store.get_attempt(job["accepted_attempt_id"])
        # Review P1-1: read from the job's own workspace through handles that
        # never follow a link; Git sees only this daemon-owned copy.
        bundle = host_push.intake_bundle(self._push_root(job), attempt_dir(self.root, job["job_id"], attempt["seq"])
                                         / "push.bundle", settings["max_bundle_mb"] * 1024 * 1024)
        with host_push.quarantine(self.root, job["workdir_head"]) as (repo, credentials):
            sha = host_push.verify_bundle(repo, bundle, job["workdir_head"], settings,
                                          host_push.Deadline(host_push.VERIFY_DEADLINE_S))
            default, refs = host_push.remote_refs(repo, remote, credentials)
            if default is None:
                raise host_push.PushError("remote default branch cannot be verified")
            host_push.check_branch(branch, settings, default)
            host_push.check_case_twins(branch, refs)
            key, branch_key = host_push.ownership_key(remote), host_push.fold(branch)
            owner = self.store.one("SELECT * FROM job_owned_branches WHERE remote_key=? AND branch_key=?",
                                   (key, branch_key))
            if owner and owner["family_job_id"] != family["job_id"]:
                raise host_push.PushError("remote branch belongs to another job family")
            if owner and owner["branch"] != branch:
                raise host_push.PushError(f"this job family owns the branch as {owner['branch']!r}")
            if branch in refs:
                if not owner or not owner["sha"]:
                    raise host_push.PushError("existing remote branch is not owned by this job family")
                host_push.git(repo, "fetch", "--no-tags", "--no-write-fetch-head", remote,
                              f"refs/heads/{branch}:refs/heads/remote-tip", credentials=credentials)
                host_push.git(repo, "merge-base", "--is-ancestor", "refs/heads/remote-tip", sha)
            refspec = host_push.push_refspec(sha, branch)
            # Review P3-7: the last write before anything is sent. A restart
            # before it retries; after it, the remote must be inspected.
            with self.store.transaction("push.started", job_id=job["job_id"]) as tx:
                tx.execute("UPDATE job_pushes SET sha=?,pushing_at=? WHERE job_id=?", (sha, utcnow(), job["job_id"]))
                tx.execute("INSERT INTO job_owned_branches(remote_key,branch_key,branch,remote,family_job_id,job_id,"
                           "claimed_at) VALUES(?,?,?,?,?,?,?) ON CONFLICT(remote_key,branch_key) DO NOTHING",
                           (key, branch_key, branch, remote, family["job_id"], job["job_id"], utcnow()))
            # No force option, '+', deletion, remote config, or lane environment.
            host_push.git(repo, "push", remote, refspec, credentials=credentials)
        return sha

    def _respond(self, conn: socket.socket, write_lock: threading.Lock, req: protocol.Request,
                 arrived: float | None = None, *, peer: AuditToken | None = None) -> None:
        def gone() -> bool:
            return descriptors.client_gone(conn)

        def ended_here() -> bool:
            return self._ended_here(conn)
        gone.ended_here = ended_here
        if descriptors.read_only(req.op, req.args) and gone():
            # C-16.7: its client timed out and hung up while this waited for a
            # thread. A read has no one to answer; a write still runs, because a
            # client disconnect cannot cancel its durable job. A stopping daemon
            # has shut the socket down itself, and so has one that ended the
            # stream after a broken reply: neither is a client leaving.
            if not self.stopping.is_set() and not ended_here():
                self._count_connection("abandoned", req.op)
            return
        if req.op != "wait":
            return self._answer(conn, write_lock, req, arrived, gone, **({"peer": peer} if req.op == "kill" else {}))
        with self._waits_answered:
            self._waits_answering += 1
        try:
            self._answer(conn, write_lock, req, arrived, gone)
        finally:
            with self._waits_answered:
                self._waits_answering -= 1
                self._waits_answered.notify_all()

    def _answer(self, conn: socket.socket, write_lock: threading.Lock, req: protocol.Request,
                arrived: float | None, client_gone: Callable[[], bool], *, peer: AuditToken | None = None) -> None:
        try:
            response = protocol.ok(req.id, self.dispatch(req.op, req.args, arrived=arrived, client_gone=client_gone,
                                                       **({"peer": peer} if req.op == "kill" else {})))
        except (protocol.ProtocolError, AdapterError) as exc:
            response = protocol.refuse(req.id, exc)
            refusals.log_detail(self.log, req.op, exc)
        except (ValueError, TypeError, KeyError) as exc:
            response = protocol.refuse(req.id, exc)
        except Exception as exc:
            with self._request_traced_lock:
                first = self._first_trace(self._request_traced, (req.op, raise_signature(exc)))
            self.log.error("request %s failed: %s", req.op, failure_class(exc),
                           exc_info=first)
            response = protocol.fail(req.id, 1, "operation failed; inspect daemon status")
        send_reply(conn, write_lock, response, end_stream=self._end_stream)

    def _decode(self, conn: socket.socket, write_lock: threading.Lock,
                line: bytes | descriptors.Oversized) -> protocol.Request | None:
        """One framed line as a request, or None after answering why it is not one."""
        try:
            if line is descriptors.OVERSIZED:
                raise protocol.request_error("request-size")
            return protocol.decode_request(line)
        except (protocol.ProtocolError, ValueError, RecursionError) as exc:
            # C-16.7: a malformed line is answered, never left to end the reader:
            # ValueError covers bad UTF-8 and an integer past
            # sys.int_max_str_digits, RecursionError nesting that parses but is
            # too deep to encode (#55). Only fixed templates reach the wire.
            reason = ("bad-encoding" if isinstance(exc, UnicodeDecodeError) else
                      "nested-request" if isinstance(exc, RecursionError) else "malformed-request")
            if not send_reply(conn, write_lock, protocol.refuse("", exc, reason=reason), end_stream=self._end_stream):
                raise OSError("the reply to an undecodable request failed part way")
            return None

    def _start_request(self, conn: socket.socket, write_lock: threading.Lock, req: protocol.Request,
                       arrived: float, peer: AuditToken | None) -> Future | None:
        """Start one request where it runs (C-16.5, C-25.3): a future, or None when
        it was answered here, on the connection's own thread."""
        if self.conversations.owns(req.op):
            # Conversation ops run on the conversation pools: the long polls on
            # their own (C-25.4), the file work on its own (C-25.3).
            return self.conversations.pool_for(req.op).submit(
                self._run_worker, self.conversations.respond, conn, write_lock, req, peer)
        if req.op == "ping" and not protocol.ping_writes(req.args):
            # C-16.5, C-15.8: a liveness question is answered here, never queued:
            # it reads nothing, so a slow daemon still says at once that it is alive.
            self._respond(conn, write_lock, req, arrived)
            return None
        # Submission filesystem work and long polls have separate pools;
        # ordinary read/cancel operations stay responsive.
        pool = (self.workers if req.op == "submit" or req.op.startswith("gate.") else
                self.waiters if req.op == "wait" else
                self.lookups if req.op in LOOKUP_OPS and descriptors.read_only(req.op, req.args) else self.requests)
        return pool.submit(self._run_worker, self._respond, conn, write_lock, req, arrived,
                           **({"peer": peer} if req.op == "kill" else {}))

    def _connection(self, conn: socket.socket, peer: AuditToken | None) -> None:
        write_lock = threading.Lock()
        pending: list[Future] = []
        reads: set[Future] = set()              # pending futures whose request only reads
        framer = descriptors.LineFramer()
        replied = [0.0]                         # when a reply last finished (monotonic)

        def note_reply(_future=None) -> None:
            replied[0] = time.monotonic()
        try:
            # C-16.7: reads time out instead of blocking, so a client that says
            # nothing cannot hold this reader and its descriptor for ever. The
            # same timeout bounds sending a reply to a client that stops reading.
            conn.settimeout(self.connection_idle_s)
            while not self.stopping.is_set():
                try:
                    chunk = conn.recv(65536)
                except TimeoutError:
                    pending = [f for f in pending if not f.done()]
                    reads.intersection_update(pending)
                    if pending or time.monotonic() - replied[0] < self.connection_idle_s:
                        continue           # a reply is being worked on, or went out recently
                    self._count_connection("idle_closed")
                    break
                arrived = time.monotonic()      # C-15.4: a `wait`'s deadline runs from here
                for line in framer.feed(chunk) if chunk else framer.finish():
                    req = self._decode(conn, write_lock, line)
                    if req is None:
                        continue
                    pending = [f for f in pending if not f.done()]
                    reads.intersection_update(pending)
                    try:
                        future = self._start_request(conn, write_lock, req, arrived, peer)
                    except RuntimeError as exc:
                        # The pool could not start a thread. The standard pool has
                        # queued the call before it tried, so the request may still
                        # run (and answer) when a worker frees, but it has no
                        # future to wait on here. The reader goes on, and the count
                        # says so (review of 3c8fe55, P2), as `unscheduled` as on
                        # main (#55). A pool shut down by a stopping daemon refuses
                        # the same way, and is not counted.
                        if not self.stopping.is_set():
                            # Logged: the exception's words scrubbed, as C-25.7 asks of each site.
                            self._count_connection("unscheduled", f"{req.op} ({refusals.scrubbed_words(exc)})")
                        continue
                    if future is None:
                        note_reply()
                        continue
                    future.add_done_callback(note_reply)
                    pending.append(future)
                    if descriptors.read_only(req.op, req.args):
                        reads.add(future)
                if not chunk:
                    break
        except OSError:
            pass
        finally:
            # Not while stopping: close()'s own SHUT_RDWR also makes the peer look
            # gone, and close() cancels what is queued itself. Nor after this
            # daemon ended the stream itself (`_end_stream`): that is not a client
            # leaving either.
            with self._connection_lock:
                ours = conn in self._shut_down
            if not self.stopping.is_set() and (ours or descriptors.client_gone(conn)):
                # C-16.7: the client closed its whole socket, or this daemon ended
                # the stream after a broken reply. Either way no reply can reach
                # it, so its reads no thread has reached yet are cancelled now: the
                # connection and its place under the cap go at once instead of when
                # a busy pool gets to them. Its writes still run. Only a client
                # that left is counted.
                for future in pending:
                    if future in reads and future.cancel() and not ours:
                        self._count_connection("abandoned", "queued read")
            # No process waits here. Running callbacks own their response socket
            # until they finish, including after the caller closes its write half.
            def finish(_=None):
                if all(f.done() for f in pending):
                    conn.close()
                    with self._connection_lock:
                        self._connections.discard(conn)
                        self._shut_down.discard(conn)
            for f in pending:
                f.add_done_callback(finish)
            finish()

    @property
    def max_connections(self) -> int:
        """C-16.7: the most client connections held at once, now: pinned by the
        caller, or derived from the open-file soft limit, less what the running
        conversation turns hold of their own (`descriptors.TURN_DESCRIPTORS` each)."""
        if self._pinned_max_connections is not None:
            return self._pinned_max_connections
        return descriptors.max_connections(descriptors.open_file_limits()[0], live_turns=self._live_turns())

    def _live_turns(self) -> int:
        """Conversation turns whose runner is still going: each holds its relay
        socket to the guardian (C-26.4) and reads the turn's stdout."""
        service = self.__dict__.get("conversations")       # none yet while __init__ runs
        return service.live_runners() if service is not None else 0

    def _hold_connection(self, conn: socket.socket, peer: AuditToken | None = None) -> None:
        """C-16.7: hold a new connection, with a reader of its own, up to the cap.

        Each admitted connection gets its own reader thread, so it is read at
        once; a pool's idle-thread count is a heuristic and could leave one
        queued behind the others (review of #43, F1). One over the cap, or one
        for which no reader thread can start, is answered busy at once and
        closed, before anything is read, instead of waiting with its descriptor
        open while its client times out.
        """
        cap = self.max_connections
        with self._connection_lock:
            held = len(self._connections)
            admitted = held < cap and not self.stopping.is_set()
            if admitted:
                self._connections.add(conn)       # close() shuts down whatever is here
                self._connection_counts["accepted"] += 1
        if not admitted:
            self._refuse(conn, f"the daemon is busy: it holds {held} client connections, its limit",
                         "connection over the cap")
            return
        reader = threading.Thread(target=self._read_connection, args=(conn, peer),
                                  name="subfleet-socket", daemon=True)
        with self._connection_lock:
            self._readers.add(reader)
        try:
            reader.start()
        except RuntimeError:                     # no thread could start
            with self._connection_lock:
                self._readers.discard(reader)
                self._connections.discard(conn)
            # Nothing was read, so the answer is busy, and the client may try again.
            # Logged through the refusal count (1st, 2nd, 4th ...), not once per
            # connection: out of threads, every client would add a line.
            self._refuse(conn, "the daemon is busy: it could not start a thread for this connection",
                         "connection no reader thread could start for")

    def _read_connection(self, conn: socket.socket, peer: AuditToken | None) -> None:
        try:
            self._connection(conn, peer)
        finally:
            with self._connection_lock:
                self._readers.discard(threading.current_thread())

    def _ended_here(self, conn: socket.socket) -> bool:
        """C-16.7: whether this daemon shut the stream down after a broken reply:
        no reply can go out, but no client left either."""
        with self._connection_lock:
            return conn in self._shut_down

    def _end_stream(self, conn: socket.socket) -> None:
        """C-16.7: shut a connection down after a reply that failed part way. Its
        callers hold the connection's write lock, so no other reply can follow
        the broken one. Only a connection still held is recorded: a request a
        stalled pool ran after its reader had closed the socket and let it go
        must not leave an entry nothing removes (review of 3c8fe55, P2)."""
        with self._connection_lock:
            if conn in self._connections:
                self._shut_down.add(conn)
        with contextlib.suppress(OSError):
            conn.shutdown(socket.SHUT_RDWR)

    def _refuse(self, conn: socket.socket, message: str, detail: str) -> None:
        """C-16.7: answer busy (exit 69) before reading anything, and close."""
        if self.stopping.is_set():
            conn.close()                       # shutting down: not busy, just gone
            return
        self._count_connection("refused", detail)
        try:
            conn.setblocking(False)            # a fresh socket's buffer takes one line
            conn.send(busy_answer(message))
        except OSError:
            pass
        finally:
            conn.close()

    #: C-16.7: what `_count_connection` logs, at the 1st, 2nd, 4th, 8th, ... time.
    _CONNECTION_EVENTS = {"refused": "connections refused busy",
                          "idle_closed": "idle connections closed",
                          "abandoned": "requests dropped because their client hung up",
                          "unscheduled": "requests whose pool could not start a thread"}

    def _count_connection(self, kind: str, detail: str | None = None) -> int:
        with self._connection_lock:
            self._connection_counts[kind] += 1
            count = self._connection_counts[kind]
            held = len(self._connections)
        if kind in self._CONNECTION_EVENTS and count & (count - 1) == 0:   # the log stays bounded
            self.log.warning("client connections: %d %s so far%s (%d of %d held)",
                             count, self._CONNECTION_EVENTS[kind],
                             f", the last a {detail}" if detail else "", held, self.max_connections)
        return count

    def _descriptor_status(self) -> dict:
        """C-16.6, C-16.7: the open-file limit, what is open, and what the connection cap has done."""
        soft, hard = descriptors.open_file_limits()
        turns = self._live_turns()
        with self._connection_lock:
            held = len(self._connections)
            counts = dict(self._connection_counts)
        return {"soft_limit": descriptors.limit_for_display(soft),
                "hard_limit": descriptors.limit_for_display(hard),
                "open": descriptors.open_descriptors(), "connections": held,
                "max_connections": self.max_connections, "idle_s": self.connection_idle_s,
                "live_turns": turns,
                "reserve": descriptors.DESCRIPTOR_RESERVE + descriptors.TURN_DESCRIPTORS * turns,
                **counts}

    def serve_forever(self) -> None:
        sock_path = self.root / "daemon.sock"
        sock_path.unlink(missing_ok=True)  # Protected by the lifetime flock.
        self._socket = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._socket.bind(str(sock_path))
        os.chmod(sock_path, 0o600)
        # C-16.7: socket.SOMAXCONN, 128, which is also macOS's default
        # kern.ipc.somaxconn cap: connections wait there while this loop pauses
        # on a shortage. A burst past a full backlog is refused at connect,
        # which the CLI reports as no daemon at all.
        self._socket.listen(max(64, socket.SOMAXCONN))
        self._socket.settimeout(.2)
        self._control_thread = threading.Thread(target=self._control, name="subfleet-control", daemon=True)
        self._control_thread.start()
        self.lock_watch.start()
        failures, failing_since = 0, 0.0
        try:
            while not self.stopping.is_set():
                try:
                    conn, _ = self._socket.accept()
                    peer = peer_token(conn)     # C-25.6: first work after accept, before any logging or reader
                except socket.timeout:
                    continue
                except OSError as exc:
                    if self.stopping.is_set():
                        break
                    if exc.errno not in ACCEPT_TRANSIENT:
                        raise
                    # C-16.6: out of descriptors or buffers is a condition to
                    # wait out, not a reason to exit. On 2026-09-24 one EMFILE
                    # here ended the daemon while its clients waited on replies.
                    # The connection `accept` failed on is lost: macOS drops it,
                    # and its client reads the end of the stream with no answer.
                    now = time.monotonic()
                    failures += 1
                    if failures == 1:
                        failing_since = now
                    self._count_connection("accept_failures")
                    if now - failing_since >= ACCEPT_GIVE_UP_S:
                        self.log.error("accept has failed without a break for %d s (%s, %d in a row); "
                                       "exiting so launchd starts a fresh daemon", ACCEPT_GIVE_UP_S,
                                       errno.errorcode.get(exc.errno, exc.errno), failures)
                        raise
                    delay = min(ACCEPT_RETRY_CEILING_S, ACCEPT_RETRY_BASE_S * 2 ** min(failures - 1, 16))
                    if failures & (failures - 1) == 0:     # 1, 2, 4, 8, ...: the log stays bounded
                        self.log.error("accept failed: %s (%d in a row, %d connections open, %s descriptors, next try in %g s)",
                                       errno.errorcode.get(exc.errno, exc.errno), failures,
                                       len(self._connections), descriptors.open_descriptors() or "unknown", delay)
                    # A sleep, not `self.stopping.wait`: this is the main thread,
                    # where the SIGTERM/SIGINT handler runs and calls
                    # `stopping.set()`. `Event.wait` holds the event's
                    # non-reentrant lock except while it blocks, so a signal in
                    # that window would leave `set()` waiting on its own thread
                    # for ever. The loop sees `stopping` on its next pass, at
                    # most one pause (2 s) late. (Release line's hotfix review, F5.)
                    time.sleep(delay)
                    continue
                if failures:
                    self.log.info("accept recovered after %d failures", failures)
                    failures = 0
                self._hold_connection(conn, peer)
        finally:
            self.close()

    def _write_lock(self, *, stack_dumps: bool) -> None:
        """Write this daemon's identity to `daemon.lock` (C-5.3), and whether
        SIGUSR1 dumps its stacks now (C-3.6). Only `daemon stacks` reads the flag."""
        record = {**self._ident, **({"stack_dumps": True} if stack_dumps else {})}
        os.ftruncate(self._lock_fd, 0)
        os.pwrite(self._lock_fd, json_bytes(record), 0)
        os.fsync(self._lock_fd)

    def _enable_stack_dumps(self) -> bool:
        """C-3.6: SIGUSR1 writes every thread's Python stack to daemon.log.

        `faulthandler` writes from the signal handler itself, so the dump
        arrives even when every Python thread is stuck behind a lock, the GIL
        or a pool (`subfleet daemon stacks` sends the signal). Registered as
        soon as the log is open, and before `daemon.lock` says so: SIGUSR1's
        default action is to end the process. False when the signal could not
        be made safe: the lock must then not say `stack_dumps`.
        """
        self._dumps = _DumpsState(self.root / "daemon.lock")
        self._dumps_token = next(_DUMPS_TOKENS)
        stream = self._log_handler.stream
        stream.flush()
        with _DUMPS_LOCK:
            return self._take_sigusr1(stream)

    def _take_sigusr1(self, stream) -> bool:
        """`_enable_stack_dumps`, under `_DUMPS_LOCK`: take SIGUSR1 and join
        `_ADVERTISED`, so no daemon handing the signal on in between finds this
        one missing and lets it go (review of 1efa0ef, P3)."""
        global _STACK_DUMPS
        if threading.current_thread() is not threading.main_thread() and callable(
                signal.getsignal(signal.SIGUSR1)):
            # The host has a Python SIGUSR1 handler of its own. Python's exit resets
            # it to the default action before faulthandler lets the signal go, and
            # off the main thread nothing can put SIG_IGN in Python's table in its
            # place: a `daemon stacks` during that exit would end the host (review
            # of 78bfbf0, P2). So this daemon does not dump stacks.
            self.log.warning("SIGUSR1 has a Python handler of the host's own, and this daemon was built "
                             "off the main thread: it does not dump stacks on SIGUSR1")
            return False
        if not _ADVERTISED:
            # Taking the signal fresh. A daemon built earlier in this process
            # (tests build several) may hold the registration still, and
            # `faulthandler.register` over a live one only changes the file: it
            # would not put its handler back over the SIG_IGN below, and the
            # signal would be ignored while the lock says `stack_dumps` (review
            # of 78a8476). Let it go first (a no-op if none).
            faulthandler.unregister(signal.SIGUSR1)
            _HELD_STREAMS.clear()
            # What faulthandler saves now is what it puts back whenever it lets
            # the signal go: at the last close, on either thread, and as the
            # interpreter exits. Ignored, so a SIGUSR1 that races any of those
            # ends nothing (review of 2300b43, P2: the default action, saved
            # beneath a daemon built off the main thread, ended the host). A
            # child started while the handler is in place gets the default
            # action back at exec, as with any handler; one started after the
            # last close inherits SIGUSR1 ignored.
            try:
                _ignore_sigusr1()
            except (OSError, AttributeError) as exc:
                # Registered over the default action, faulthandler would put that
                # back at the last close or at exit (review of 78bfbf0, P2).
                self.log.warning("could not set SIGUSR1 to be ignored beneath its handler (%s): "
                                 "this daemon does not dump stacks on SIGUSR1", refusals.scrubbed_words(exc))
                return False
        # Joined, then settled: SIGUSR1 goes to this daemon's stream, replaced in
        # place while another daemon's lock says `stack_dumps`, never let go first
        # (review r3, P1). A take that raises (a KeyboardInterrupt anywhere here)
        # leaves and settles again (reviews of 67b9adc and 6506619, P2).
        try:
            _ADVERTISED[self._dumps_token] = (weakref.ref(self), stream, self._dumps)
            _settle_sigusr1()
        except BaseException:
            _ADVERTISED.pop(self._dumps_token, None)
            _settle_sigusr1()
            raise
        return True

    def _disable_stack_dumps(self) -> None:
        """C-3.6: `daemon.lock` stops saying `stack_dumps`, then this daemon leaves
        `_ADVERTISED` and SIGUSR1 is settled (`_settle_sigusr1`), all before its log
        may close (`_may_close_log`), so no dump is written to a closed or reused
        descriptor. If the lock may still say so (read back after the rewrite,
        whatever cut it short: EIO, ENOSPC, or an exception landing in it), this
        daemon stays in `_ADVERTISED`, its stream kept open there, until its lock
        read back by path stops saying so, and SIGUSR1 is left as it is: `daemon stacks` against this root still reads a
        living pid and the flag (reviews of 02c6320, eac0706, 4fc5b49 and 9a514a7).
        Holder or not, the same rule. A daemon that never came to write the flag,
        or whose lock reads back without it, leaves (reviews of 3cac1e8 and
        6506619). Marked as leaving first, so a settle by any later take or leave
        drops it once its lock reads back without the flag, should an exception
        cut this close short before it leaves (review of 674b99b)."""
        token = self.__dict__.get("_dumps_token")
        if (state := self.__dict__.get("_dumps")) is not None:
            state.leaving = True
        try:
            self._write_lock(stack_dumps=False)
        except BaseException as exc:
            if self._lock_may_still_advertise():
                if not isinstance(exc, OSError):
                    raise                                  # it stays; the interrupted close keeps the stream
                self.log.warning("daemon.lock could not drop stack_dumps (%s): SIGUSR1 may still dump "
                                 "into this log", refusals.scrubbed_words(exc))
                return                                     # it stays in `_ADVERTISED`, its stream kept
            self._leave_advertised(token)
            if not isinstance(exc, OSError):
                raise
            return
        self._leave_advertised(token)

    def _lock_may_still_advertise(self) -> bool:
        """C-3.6: whether `daemon.lock` may say `stack_dumps` now (`_lock_may_say_stack_dumps`)."""
        return _lock_may_say_stack_dumps(self.__dict__.get("_dumps"))

    def _leave_advertised(self, token) -> None:
        """C-3.6: leave `_ADVERTISED` and settle SIGUSR1, one step under
        `_DUMPS_LOCK`. The settle runs whoever holds the signal, and repairs what
        an earlier exception left (reviews of 9a514a7 and 674b99b)."""
        with _DUMPS_LOCK:
            try:
                _ADVERTISED.pop(token, None)
            finally:
                _settle_sigusr1()

    def _may_close_log(self) -> bool:
        """C-3.6: whether this daemon's log stream may close: no hand-off can pick it
        (it is not in `_ADVERTISED`) and faulthandler cannot hold it (it is not in
        `_HELD_STREAMS`, after a settle that moves the signal off it if it is). A
        stream that may not close stays open while either may still hold it,
        which costs a descriptor, never a dump into a closed or reused one
        (reviews of 674b99b and 65dcb6d)."""
        stream = self._log_handler.stream
        with _DUMPS_LOCK:
            if self.__dict__.get("_dumps_token", object()) in _ADVERTISED:
                return False
            if stream in _HELD_STREAMS:
                _settle_sigusr1()
            return stream not in _HELD_STREAMS

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self.on_stop:
            try:
                self.on_stop()        # C-5.8a, before anything can wait
            except Exception as exc:  # noqa: BLE001 - the drain below must still run
                self.log.error("stop bound not armed: %s", type(exc).__name__)
        # C-5.8a, C-30.1: start the catalog grace before any other stop wait.
        store_close_by = time.monotonic() + STORE_CLOSE_WAIT_S
        self.conversations.begin_close()
        self.lock_watch.begin_stop()
        self.stopping.set()
        self.timers.cancel.set()
        self._notify()
        # C-15.5: every waiter wakes now, sees the daemon stopping and answers
        # `{"timeout": true}` while its connection is still open; the answers get
        # up to 2 s to be sent before the connections are shut down.
        self.wait_hub.stop()
        with self._waits_answered:
            self._waits_answered.wait_for(lambda: self._waits_answering == 0, timeout=2)
        if self._socket:
            self._socket.close()
        if self._control_thread and threading.current_thread() != self._control_thread:
            self._control_thread.join(timeout=2)
        with self._connection_lock:
            for conn in self._connections:
                try:
                    conn.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
        self.timers.stop()
        # C-16.7: a reader returns as soon as its socket is shut down. The wait
        # is bounded all the same; the C-5.8a bound covers the rest of the stop.
        with self._connection_lock:
            readers = list(self._readers)
        joined_by = time.monotonic() + READER_JOIN_S
        for reader in readers:
            reader.join(max(0.0, joined_by - time.monotonic()))
        self.conversations.close()
        for pool in (self.requests, self.lookups, self.waiters, self.workers, self.pushes):
            pool.shutdown(wait=True, cancel_futures=True)
        self.lock_watch.stop()
        with self._connection_lock:
            # A reader that has not returned by now closes nothing, so its
            # connection is closed here (C-16.7); an embedded daemon would keep it.
            for conn in self._connections:
                conn.close()
            self._connections.clear()
        self.store.close(deadline=store_close_by)
        (self.root / "daemon.sock").unlink(missing_ok=True)
        # While the lock is still this daemon's: the flag goes, then the handler.
        self._disable_stack_dumps()
        fcntl.flock(self._lock_fd, fcntl.LOCK_UN)
        self._lock_finalizer()
        self.log.removeHandler(self._log_handler)
        if self._may_close_log():
            self._log_handler.stream.close()   # else faulthandler may hold it, or a hand-off pick it


@dataclasses.dataclass
class _DumpsState:
    """C-3.6: what a settle needs to know of a member of `_ADVERTISED`, kept in its
    entry and shared with the daemon, so a member whose daemon object has been
    collected can still be judged (review of 8ebe6b6, P3)."""
    lock_path: Path
    leaving: bool = False                  # it began to rewrite its lock without the flag
    may_advertise: bool = False            # it came to write the flag (set just before that write)


def _lock_may_say_stack_dumps(state: _DumpsState | None) -> bool:
    """C-3.6: whether a member's `daemon.lock` may say `stack_dumps` now: it came to
    write the flag (`may_advertise`), and reading it back does not show it without,
    read by its path as `daemon stacks` reads it (a record that does not parse says
    nothing; a later daemon's record there is what `daemon stacks` would act on). A
    read that fails cannot tell, so it may. By path, not by descriptor: a settle
    asks of members whose close has ended, whose descriptor number another file may
    have reused."""
    if state is None or not state.may_advertise:
        return False
    try:
        raw = state.lock_path.read_bytes()
    except FileNotFoundError:
        return False
    except OSError:
        return True
    try:
        record = json.loads(raw)
    except ValueError:
        return False
    return isinstance(record, dict) and record.get("stack_dumps") is True


#: C-3.6: the daemon whose log SIGUSR1 dumps into (one per process in service;
#: a test process may build many).
_STACK_DUMPS: weakref.ref | None = None
#: C-3.6: every daemon in this process whose `daemon.lock` says `stack_dumps`, in
#: the order they took the signal: token -> (a weak reference to it, the log stream a dump
#: for it goes to, its `_DumpsState`). One leaves only once its lock has stopped
#: saying so; one whose lock cannot be rewritten stays, holding its stream open,
#: until its lock, read back by path, stops saying so. While any stands,
#: SIGUSR1 keeps a handler: `daemon stacks` against that root reads a living pid
#: and the flag and sends the signal, which with no handler would be ignored and
#: dump nothing (and, before review of 2300b43 put SIG_IGN beneath every fresh
#: registration, would end a host built off the main thread). A dump goes to the
#: stream of the one registered last; for the others it lands in that log.
_ADVERTISED: dict[int, tuple[weakref.ref, Any]] = {}
_DUMPS_TOKENS = itertools.count()
#: Taking SIGUSR1 with joining `_ADVERTISED`, and leaving it with handing the
#: signal on, are each one step under this lock (review of 1efa0ef, P3). The
#: signal handler itself never takes it: faulthandler runs in C.
_DUMPS_LOCK = threading.RLock()
#: C-3.6: every log stream faulthandler may hold for SIGUSR1. A stream joins before
#: it is registered and the others leave only once that registration has
#: returned, and all leave only once the handler has gone, so wherever an
#: exception lands this holds at least the stream faulthandler holds. No stream
#: in it closes (`Daemon._may_close_log`). Changed only under `_DUMPS_LOCK`
#: (review of 674b99b: ordering alone left one window or another open).
_HELD_STREAMS: set[Any] = set()


def _settle_sigusr1() -> None:
    """C-3.6, under `_DUMPS_LOCK`: make SIGUSR1's registration match `_ADVERTISED`.

    Members that began to leave, or whose daemon object has been collected, and
    whose lock reads back without the flag go first (review of 8ebe6b6, P3: a
    collected member could never be judged). Then the signal dumps into the
    stream of the member that took it last, or, when none is left, its handler
    goes, back to the SIG_IGN beneath it. Idempotent, and run by every take and every leave, whoever holds the
    signal: whatever an exception cut short in an earlier one, the next repairs
    (reviews of eac0706, 4fc5b49, 9a514a7 and 674b99b)."""
    global _STACK_DUMPS
    for token, (ref, _, state) in list(_ADVERTISED.items()):
        if (state.leaving or ref() is None) and not _lock_may_say_stack_dumps(state):
            _ADVERTISED.pop(token, None)
    if _ADVERTISED:
        holder, stream, _ = next(reversed(_ADVERTISED.values()))
        _STACK_DUMPS = holder
        _HELD_STREAMS.add(stream)
        faulthandler.register(signal.SIGUSR1, file=stream, all_threads=True, chain=False)
        _HELD_STREAMS.intersection_update((stream,))       # faulthandler let the others go
    else:
        _STACK_DUMPS = None
        faulthandler.unregister(signal.SIGUSR1)
        _HELD_STREAMS.clear()


def _ignore_sigusr1() -> None:
    """C-3.6: set SIGUSR1 to be ignored, from any thread. `signal.signal` works
    only on the main thread; off it, libc's `signal()` sets the same
    process-wide action (Python's own table then still says what it said)."""
    if threading.current_thread() is threading.main_thread():
        signal.signal(signal.SIGUSR1, signal.SIG_IGN)
        return
    libc = ctypes.CDLL(None, use_errno=True)              # this process's own symbols: no ldconfig
    libc.signal.restype = ctypes.c_void_p
    libc.signal.argtypes = (ctypes.c_int, ctypes.c_void_p)
    if libc.signal(signal.SIGUSR1, 1) == ctypes.c_void_p(-1).value:   # SIG_IGN, SIG_ERR
        err = ctypes.get_errno()
        raise OSError(err, os.strerror(err))


def log_open_file_limit(log: logging.Logger, before: int, after: int, hard: int) -> None:
    """C-16.6: say what raising the open-file limit at start achieved."""
    if after != before:
        log.info("open-file limit raised from %s to %s at start", before, after)
    elif after != resource.RLIM_INFINITY and after < descriptors.OPEN_FILES_WANTED:
        log.warning("open-file limit left at %s: the hard limit (%s) or the kernel allows no more",
                    after, descriptors.limit_for_display(hard) or "unlimited")


def _keychain_read(argv) -> bool:
    """Whether `argv` is one of the two reads `credentials.keychain_command` builds:
    `<agent-secret> get <reference>` or `security find-generic-password -s <reference> -w`."""
    argv = list(argv)
    return len(argv) >= 2 and ((argv[1] == "get" and len(argv) == 3) or argv[1] == "find-generic-password")


def enrollment_runner(original: Callable[..., Any], turn: Callable[..., Any]) -> Callable[..., Any]:
    """C-10.2: the adapter's runner during a re-enrollment. The keychain reads that
    resolve a keychain-token credential and its plan stay with `original`; every other
    call, the login turn above all, runs through the enrollment fence
    (`Daemon._enrollment_turn`). Routing every call through the fence made each
    keychain-token re-enrollment raise before its turn ("_enrollment_turn() missing 2
    required keyword-only arguments: 'cwd' and 'env'", 2026-09-27), so a lapsed
    account could never be brought back. The fence is the default, so a call this does
    not recognise is contained (or refused by the fence's signature), never run bare."""
    def runner(argv, **kwargs):
        if _keychain_read(argv):
            return original(argv, **kwargs)
        return turn(argv, **kwargs)
    return runner


def _dump_stop_stacks(fd: int, grace_s: float) -> None:
    """Managed frame references avoid the C watchdog's racy raw frame walk.

    No source lines or locals are read. Build the bounded snapshot before any
    write releases the GIL, and use the descriptor reserved at startup. JSON
    is already loaded: a diagnostic codec lookup could need a new descriptor.
    A GIL hog, allocation failure or blocked write is still covered by the
    independent C watchdog and kernel alarm.
    """
    frames = sys._current_frames()
    names = {thread.ident: thread.name[:100] for thread in threading.enumerate()}
    lines = [f"Timeout ({grace_s:g} s): Python thread stacks (most recent call first):\n"]
    for ident, frame in itertools.islice(frames.items(), 100):
        lines.append(f"Thread 0x{ident:x} [{names.get(ident, 'unknown')}]\n")
        for _ in range(100):
            code = frame.f_code
            filename = json.dumps(code.co_filename[:500], ensure_ascii=True)
            name = json.dumps(code.co_name[:500], ensure_ascii=True)[1:-1]
            lines.append(f"  File {filename}, line {frame.f_lineno} in {name}\n")
            frame = frame.f_back
            if frame is None:
                break
        else:
            lines.append("  ...\n")
        lines.append("\n")
    data = memoryview("".join(lines).encode("utf-8", "backslashreplace"))
    while data:
        data = data[os.write(fd, data):]


def watch_stop(stopping: threading.Event, grace_s: float, log_path: Path) -> Callable[[], bool]:
    """C-5.8a: prepare three ordered stop paths, all local to this process.

    The preexisting Python watcher snapshots managed thread frames at the
    monotonic drain deadline, then exits 1. The C watchdog, which needs no GIL,
    dumps and exits halfway through the existing three-second dump margin. The
    kernel SIGALRM is installed first for the end of that margin. Neither the
    grace nor either external backstop is extended. A slow snapshot is cut by
    the C fallback; a blocked C dump is cut by the kernel alarm.

    The one-time claim never waits. A handler interrupting its owner returns
    without setting stopping; later calls cannot replace any deadline. The log
    descriptor and Python watcher exist before a stop can exhaust resources.
    close() keeps daemon.lock until pools drain or the process exits; no guardian
    is signalled, and interval timers are not inherited by forked children.
    A raw SIGTERM cannot run its Python handler through a permanent GIL hog;
    launchd and daemon stop retain their own external SIGKILL backstops.
    """
    signal.signal(signal.SIGALRM, signal.SIG_DFL)
    signal.pthread_sigmask(signal.SIG_UNBLOCK, {signal.SIGALRM})
    fd = os.open(log_path, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_CLOEXEC, 0o600)
    claimed = threading.Lock()
    complete = False
    armed = threading.Event()
    deadline = 0.0

    def say(text: str) -> None:
        with contextlib.suppress(OSError):
            os.write(fd, f"{utcnow()} {text} (C-5.8a)\n".encode())

    def arm() -> bool:
        """Claim once and install the kernel bound before any dump/log work.

        False means an interrupted/concurrent caller is still arming: a
        signal handler must return without setting the event so the owner
        can resume. True means arming completed. This call never waits on
        the claim or starts a Python thread. Kernel timer failure exits
        immediately rather than leave a claimed but unbounded stop.
        """
        nonlocal complete, deadline
        if not claimed.acquire(blocking=False):
            return complete
        deadline = time.monotonic() + grace_s
        try:
            signal.setitimer(signal.ITIMER_REAL, grace_s + STOP_DUMP_MARGIN_S)
        except Exception:  # noqa: BLE001 - cannot continue without a process bound
            os._exit(1)
        armed.set()
        try:
            # The margin is divided equally: Python gets its first half, C its
            # second. Anchor to the drain deadline, not watchdog setup time.
            try:
                remaining = max(0.001, deadline + STOP_DUMP_MARGIN_S / 2 - time.monotonic())
                faulthandler.dump_traceback_later(remaining, exit=True, file=fd)
            except Exception as exc:  # noqa: BLE001 - e.g. no thread for the watchdog
                say(f"C stack fallback unavailable (faulthandler: {type(exc).__name__}); "
                    f"SIGALRM deadline is {grace_s + STOP_DUMP_MARGIN_S:g} s after arming")
            say(f"stopping: if this process is still running in {grace_s:g} s, "
                "the stacks of its threads follow and it exits 1")
        finally:
            complete = True
        return True

    def watch() -> None:
        stopping.wait()
        arm()
        armed.wait()
        time.sleep(max(0.0, deadline - time.monotonic()))
        try:
            _dump_stop_stacks(fd, grace_s)
        except Exception:  # noqa: BLE001 - leave the C and kernel fallbacks armed
            return
        os._exit(1)

    threading.Thread(target=watch, name="subfleet-stop-watch", daemon=True).start()
    return arm


def stop_request(stopping: threading.Event, arm: Callable[[], bool | None]) -> Callable[..., None]:
    """C-5.8a: arm before setting `stopping` in the SIGTERM/SIGINT handler.

    If interrupted arming is still in progress, return without taking the
    event's lock: the outer caller must resume to install the bound. Once
    arming finishes, skip Event.set when its flag is already true. A signal
    nested inside set before that flag flips can still deadlock, but by then
    the kernel timer is installed, even if faulthandler failed. The bound
    starts when this handler runs, not when an unhandled signal was sent.
    """
    def stop(*_: object) -> None:
        if arm() is False:
            return
        if not stopping.is_set():
            stopping.set()
    return stop


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="subfleet supervised daemon")
    parser.add_argument("--foreground", action="store_true")
    parser.add_argument("--state-root", default=None)
    args = parser.parse_args(argv)
    if args.state_root is None:
        from .home_paths import home_path
        args.state_root = home_path("SUBFLEET_HOME", lambda: "~/.subfleet", accept_empty=True)
    # C-25.7: this process's stdout and stderr are daemon.log, under `daemon start`
    # and launchd alike. From here an uncaught exception, a thread's, an unraisable
    # one, a warning and a record no handler takes are written there scrubbed. The
    # hooks stay for the life of the process, so they hold after `main` returns or
    # raises and through interpreter shutdown; nothing before them takes input but
    # the arguments.
    daemon_log.install_process_hooks()
    limits = descriptors.raise_open_file_limit()
    try:
        daemon = Daemon(args.state_root)
    except DaemonUnavailable as exc:
        daemon_log.write_scrubbed(str(exc))
        return 69
    except PolicyError as exc:
        # C-11.1: a refused policy or lane roster is exit 2 with its message in
        # daemon.log, not a traceback; scrubbed there as the handler scrubs a
        # record (C-25.7), since a refused key is the policy's own text.
        daemon_log.write_scrubbed(f"subfleet daemon: {exc}")
        return int(Exit.INVALID_INPUT)
    log_open_file_limit(daemon.log, *limits)
    daemon.log.info("stack dumps: `kill -USR1 %d` (or `subfleet daemon stacks`) writes every "
                    "thread's Python stack to this log", os.getpid())
    arm = watch_stop(daemon.stopping, daemon.stop_grace_s, daemon.root / "daemon.log")
    daemon.on_stop = arm
    stop = stop_request(daemon.stopping, arm)
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, stop)
    try:
        daemon.serve_forever()
    finally:
        # However `serve_forever` ended, the process is on its way out, so the
        # C-5.8a bound starts here if nothing started it before.
        stop()
    return 0


def run_program(argv: list[str] | None = None) -> int:
    """`python -m subfleet.daemon` and the `subfleetd` console script: `main`, with a
    test process's refusal in one line.

    A test process (pytest loaded, or a test marker in its environment) that
    names no state root, or no other path it would otherwise take from the
    person's home, is refused (D-ST1, D-ST3). As a program it says so in one
    line and exits 7, not with a traceback; `main` itself still raises, for a
    caller in the test process. Production never raises the refusal.
    """
    from .home_paths import PersonalPathRefused
    try:
        return main(argv)
    except PersonalPathRefused as refused:
        # Written as `main`'s own refusals are (C-25.7): this stderr is daemon.log
        # under `daemon start`. The refusal names a variable, never a value.
        daemon_log.write_scrubbed(f"subfleet daemon: {refused}")
        return int(Exit.REFUSED)


if __name__ == "__main__":
    raise SystemExit(run_program())
