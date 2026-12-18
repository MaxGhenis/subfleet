"""Bounded job retention by archive, with filesystem work outside store transactions (C-8.4).

Detached jobs and conversation turn jobs are pruned against separate budgets
(C-8.4, C-26.12): each pool retires its own oldest unpinned jobs until its own
count and byte limits hold. A turn job is also kept for `turn_keep_days` after
it ends, and while the conversation service still needs it (its message is not
terminal, its conversation is blocked, or a live runner reads its attempt):
the service answers that through `pins`, which is asked again inside each
delete transaction, like every other pin. A job with an unread notice
addressed to a session is kept for `notice_keep_days` after the notice was
written (0: for ever); a job retired with its notice still unread leaves that
session an outcome notice (`retention_notices`).

Retiring a job archives it first (design d635, `retention_archive`): nothing is
deleted that the archive does not hold byte for byte, or that a network remote
does not hold, and the archive is read back before the job's rows go. A pass:

1. finishes what earlier passes committed (verified deletion, resumable);
2. picks the oldest unpinned jobs of each pool over its budget, a bounded batch,
   without sizing the whole tree first (sizes are measured lazily, cached, and
   only a lower bound is needed to know a pool is over);
3. quarantines them, then takes one process listing for the whole pass: it
   checks that nothing holds the jobs just quarantined (check 1) and the jobs
   whose archive ended in an earlier pass (check 2), and each of the latter
   that nothing holds is re-validated, committed and deleted at once;
4. archives each quarantined job within a time slice (a job that needs more is
   parked with its progress and continues next pass; the others go on). A job
   whose archive ends here waits, archived, for the next pass's listing.

A listing serves a job's check only if it started after the event the check
covers (the job's quarantine, the end of its archive), by the stamps the
journal keeps (D-HOLDERS-LSOF1), so a pass takes at most one listing.

A busy, changed or failing job is put back and deferred, so the queue keeps
moving; progress survives an interruption so the driver can retry promptly.
"""

from __future__ import annotations

import json
import logging
import os
import shutil  # noqa: F401  (kept for callers that patch it)
import subprocess
import threading
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from . import retention_archive as rarch
from . import retention_git as rgit
from . import retention_notices as rnotices
from . import retention_marks as marks
from . import retention_qos as rqos
from .contracts import (
    NOTICE_RETENTION_KEEP_DAYS, RETENTION_MAX_BYTES, RETENTION_MAX_JOBS, RETENTION_REMOTE_LESS_HISTORY_BYTES,
    TURN_RETENTION_KEEP_DAYS, TURN_RETENTION_MAX_BYTES, TURN_RETENTION_MAX_JOBS,
)
from . import dependencies, folders, procs, refusals
from .attempt_tmp import cleared_tmpdirs, job_tmpdirs, probe_tmpdir_rows
from .retention_holders import ScanFailed, lsof_holders, reader_name
from .store import Store

#: Where a pass's listing lines go when its caller passes no logger (the daemon
#: passes its own, so they land in `daemon.log`).
LOG = logging.getLogger("subfleet.retention")

_TERMINAL = {"succeeded", "failed", "cancelled", "lost"}

#: Jobs one pass takes into its batch (in flight included).
BATCH = 32
#: Minimum seconds between starts of whole-machine holder listings.
LISTING_FLOOR_S = 60.0
#: Seconds of archiving a job gets per pass before it is parked.
SLICE_S = 120.0
#: A measured size is trusted this long; stale sizes are never a safety input.
SIZE_TTL_S = 6 * 3600.0
#: Seconds a pass spends measuring sizes it lacks, when it needs them.
MEASURE_S = 30.0
#: A resume's fence on its source (`retire:` held by `resume:`) older than this
#: was left by a submit that returned early; the daemon's submit lock means no
#: live submit holds one this long.
FENCE_STALE_S = 600.0
#: A job whose size could not be measured is not measured again for this long,
#: doubling on each failure up to `SIZE_ERROR_MAX_S` (review of a9a6cbf4, N2).
SIZE_ERROR_S = 3600.0
SIZE_ERROR_MAX_S = 24 * 3600.0


class _Interrupted(Exception):
    pass


def _checkpoint(cancel: threading.Event | None, deadline: float | None, *,
                clock: Callable[[], float] | None = None) -> None:
    if cancel is not None and cancel.is_set():
        raise _Interrupted("cancelled")
    if deadline is not None and (clock or time.monotonic)() >= deadline:
        raise _Interrupted("deadline")


def _size(path: Path, *, cancel: threading.Event | None = None, deadline: float | None = None) -> int:
    """Count regular files without following workdir or artifact symlinks."""
    _checkpoint(cancel, deadline)
    size = 0
    if path.is_symlink() or not path.is_dir():
        return path.lstat().st_size if path.exists() or path.is_symlink() else 0

    def unreadable(error: OSError) -> None:
        raise error

    for directory, dirnames, filenames in os.walk(path, followlinks=False, onerror=unreadable):
        _checkpoint(cancel, deadline)
        # os.walk puts links to directories in dirnames even when followlinks
        # is false. Their own bytes count, but their external contents do not.
        links = [name for name in dirnames if (Path(directory) / name).is_symlink()]
        for name in [*filenames, *links]:
            _checkpoint(cancel, deadline)
            try:
                size += (Path(directory) / name).lstat().st_size
            except FileNotFoundError:
                pass
    return size


def _contains(value: Any, job_id: str) -> bool:
    if isinstance(value, str):
        return value == job_id or value.startswith(job_id + "/a")
    if isinstance(value, dict):
        return any(_contains(item, job_id) for item in value.values())
    if isinstance(value, list):
        return any(_contains(item, job_id) for item in value)
    return False


def _ended_before(finished_at: str | None, cutoff: str) -> bool:
    """Whether a job ended before `cutoff` (both UTC ISO); an unknown end has not."""
    if not finished_at:
        return False
    try:
        ended = datetime.fromisoformat(finished_at.replace("Z", "+00:00"))
        if ended.tzinfo is None:
            ended = ended.replace(tzinfo=UTC)
        return ended < datetime.fromisoformat(cutoff)
    except ValueError:
        return False


def _owned_worktree(job: dict[str, Any], state_root: Path) -> Path | None:
    """C-13.4: only daemon-allocated paths strictly below worktrees are owned."""
    if job.get("worktree") and job.get("sandbox") == "workspace-write" and not job.get("in_place") \
            and os.path.islink(job["worktree"]):
        raise ValueError("allocated worktree path is a symlink")
    return rarch.owned_worktree(job, state_root)


def _pool(job: dict[str, Any]) -> str:
    return "turn" if job.get("kind") == "turn" else "detached"


def nested_hosts(jobs: Iterable[dict[str, Any]], state_root: Path) -> dict[str, set[str]]:
    """host job id -> the jobs whose worktree is registered in a repository
    inside the host's allocated worktree (final review of e50716e8, N4).

    Where a job's registration lives is read from its tree's gitfile. A job
    whose tree is gone counts as hosted by the tree its source directory is
    inside, which may pin a host it does not need (a directory of the host's
    own checkout, whose registrations are in the host's repository, outside
    the tree): when in doubt, keep the host. The host is kept while any of
    them has rows (`nested-host`), so a hosted job always retires first, while
    its registration is readable, with its own anchor and bundle.
    """
    jobs = list(jobs)
    owned: dict[str, Path] = {}
    for job in jobs:
        try:
            worktree = _owned_worktree(job, state_root)
        except ValueError:
            continue
        if worktree is not None:
            owned[job["job_id"]] = worktree
    trees = {str(path): job_id for job_id, path in owned.items()}
    hosted: dict[str, set[str]] = {}
    for job in jobs:
        worktree = owned.get(job["job_id"])
        if worktree is None:
            continue
        where = None
        if os.path.lexists(worktree):
            admin = rgit.gitfile_admin(worktree)[0]
            where = admin
        elif job.get("workdir"):
            where = Path(os.path.realpath(job["workdir"]))
        if where is None:
            continue
        host = next((trees[str(p)] for p in where.parents if str(p) in trees), None)
        if host is not None and host != job["job_id"]:
            hosted.setdefault(host, set()).add(job["job_id"])
    return hosted


# A job and its submission commit together. The event index covers arrivals
# since the pass took its snapshot, including jobs that have already ended.
_NEW_SUBMISSIONS = ("SELECT e.job_id FROM events e JOIN jobs j ON j.job_id=e.job_id "
                    "WHERE e.kind='job.submitted' AND e.event_id>?")


def _checkout_present(job: dict[str, Any], root: Path) -> bool:
    """Look only before selection. A checkout moved by either retention path
    still needs its objects, including while waiting for the second listing."""
    job_id = job["job_id"]
    if job["in_place"] or job["sandbox"] != "workspace-write":
        paths = [job["workdir"]]
    else:
        paths = [job["worktree"] or root / "worktrees" / job_id,
                 root / "retention" / job_id / "worktree", marks.journal_dir(root, job_id) / "tree"]
    for path in paths:
        try:
            os.lstat(path)
            return True
        except (FileNotFoundError, NotADirectoryError):
            continue
        except OSError:
            return True  # Absence was not proved.
    return False


class GitBorrowers:
    """Lenders wait for borrowers, as nested hosts wait for registrations.

    Snapshot checkout presence outside the writer. Inside it, recheck the
    borrowers' rows and conservatively include new submissions until the next
    pass can check their folders. Do not re-read all submissions per candidate.
    """

    def __init__(self, store: Store, jobs: list[dict], root: Path, since: int):
        self.root = root
        self.since = since
        by_id = {job["job_id"]: job for job in jobs}
        paths = dependencies.recorded_git(store.query, by_id, str(root))
        present = {job_id: places for job_id, places in paths.items()
                   if _checkout_present(by_id[job_id], root)}
        users = dependencies.users(present)
        self.hosts = {job["job_id"]: found for job in jobs
                      if (found := dependencies.git_borrowers(job, root, users))} if users else {}
        self.cycles = {}
        for host, guests in self.hosts.items():
            mutual = [guest for guest in guests if host in self.hosts.get(guest, ())]
            if mutual:
                self.cycles[host] = sorted(mutual)

    def current(self, store: Store, job: dict) -> set[str]:
        known = self.hosts.get(job["job_id"])
        guests = {row["job_id"] for row in store.query(
            "SELECT job_id FROM jobs WHERE job_id IN (SELECT value FROM json_each(?))",
            (json.dumps(sorted(known)),))} if known else set()
        new = [row["job_id"] for row in store.query(_NEW_SUBMISSIONS, (self.since,))]
        if new:
            paths = dependencies.recorded_git(store.query, new, str(self.root))
            guests.update(dependencies.git_borrowers(job, self.root, dependencies.users(paths)))
        return guests


# --- pins -------------------------------------------------------------------------

_PIN_QUERIES = (
    ("live-attempt", "SELECT DISTINCT job_id FROM attempts WHERE state IN ('reserved','starting','running','finalizing')"),
    ("quarantined", "SELECT DISTINCT job_id FROM attempts WHERE state='quarantined'"),
    # C-8.4, IR-17: an unread notice pins its job only when some session can
    # still read it; a notice with no session is never delivered, so it would
    # pin its job for ever. And only for `notice_keep_s` after it was written
    # (`_pin_reasons` reads its `created_at`): a session that never runs again
    # never reads it either (D-NOTICE-KEEP1).
    ("unread-notice", f"SELECT job_id, created_at FROM notices WHERE {rnotices.UNREAD_TO_A_SESSION}"),
    ("parent", "SELECT DISTINCT parent_job_id AS job_id FROM jobs WHERE parent_job_id IS NOT NULL"),
    ("job-lease", "SELECT j.job_id FROM jobs j JOIN leases l ON l.holder=j.job_id"),
    ("attempt-lease", "SELECT a.job_id FROM attempts a JOIN leases l ON l.holder=a.attempt_id"),
    ("worktree-lease", "SELECT j.job_id FROM jobs j JOIN leases l ON l.lease_key='worktree:' || j.worktree "
                       "WHERE l.holder != 'retention:' || j.job_id"),
    ("retire-lease", "SELECT substr(lease_key, 8) AS job_id FROM leases WHERE lease_key LIKE 'retire:%' "
                     "AND holder != 'retention:' || substr(lease_key, 8)"),
)


def _pin_reasons(store: Store, explicit: set[str], landed_salvage: set[int] | None, *,
                 pins: Callable[[], Iterable[str]] | None = None, turn_keep_s: float = 0,
                 notice_keep_s: float = 0, only: str | None = None, hosted: dict[str, set[str]] | None = None,
                 root: Path | None = None, legacy: dict[str, list[str]] | None = None,
                 borrowed: GitBorrowers | None = None, now: datetime | None = None) -> dict[str, str]:
    """job id -> why retention must keep it. Reads only database evidence (and
    the conversation service's, and `hosted`, which `nested_hosts` read from the
    trees before the pass, `borrowed`, and `legacy`, read at the same point),
    so it is as safe inside the delete transaction. With the state `root`, a
    tree allocated before its row recorded it counts for `worktree-in-use` like
    a recorded one.

    The clock is read once (`now`, UTC; default: the time of the call): a turn
    job ended less than `turn_keep_s` before it is kept (C-26.12), and an unread
    notice addressed to a session keeps its job until `notice_keep_s` after it
    was written, compared as times, not strings (`retention_notices.fresh`;
    `notice_keep_s` 0: for ever, the rule before D-NOTICE-KEEP1).

    `landed_salvage` is the set of salvage artifact ids whose commit is (or, at
    selection, will be) in the job's verified archive bundle: C-8.4 pins a job
    whose salvage refs are referenced nowhere else. None means "a salvage
    artifact lands when its job has an allocated worktree", the tentative rule
    used before a job is archived; the commit transaction passes the verified set.
    """
    reasons: dict[str, str] = {}

    def add(job_id: str | None, reason: str) -> None:
        if job_id and (only is None or job_id == only):
            reasons.setdefault(job_id, reason)

    if borrowed is not None and only is None:
        for host, guests in borrowed.cycles.items():
            add(host, "git-borrow-cycle: " + ", ".join(guests))
    for job_id in explicit:
        add(job_id, "explicit")
    if pins is not None:
        for job_id in pins():
            add(job_id, "conversation")
    now = datetime.now(UTC) if now is None else now
    kept_since = (now - timedelta(seconds=turn_keep_s)).isoformat(timespec="milliseconds")
    notices_from = rnotices.cutoff(now, notice_keep_s)
    where, params = (" WHERE job_id=?", (only,)) if only else ("", ())
    jobs = store.query(f"SELECT job_id,kind,state,finished_at,worktree,sandbox,in_place FROM jobs{where}", params)
    for row in jobs:
        if row["state"] not in _TERMINAL:
            add(row["job_id"], "active")
        elif row["kind"] == "gate-review":
            add(row["job_id"], "gate-review")
        elif row["kind"] == "turn" and turn_keep_s > 0 and not _ended_before(row["finished_at"], kept_since):
            add(row["job_id"], "turn-keep-days")   # C-26.12: kept for days after it ends
    # C-12.10: a held TMPDIR keeps the census authority its cleanup needs. Also
    # runs in archive transactions, so it reads durable receipts, never the
    # filesystem: one released (`removed_at`, absent included) or whose census
    # was verified empty (`cleared_at`) pins nothing.
    for row in store.query(
            "SELECT job_id FROM attempts WHERE json_valid(evidence_json) "
            "AND json_type(evidence_json,'$.tmpdir')='object' "
            "AND json_extract(evidence_json,'$.tmpdir.removed_at') IS NULL "
            "AND json_extract(evidence_json,'$.tmpdir.cleared_at') IS NULL"
            + (" AND job_id=?" if only else ""), params):
        add(row["job_id"], "attempt-tmpdir")
    for row in probe_tmpdir_rows(store, job_id=only, pinning=True):
        add(row["job_id"], "probe-tmpdir")
    for reason, sql in _PIN_QUERIES:
        for row in store.query(sql):
            if reason == "unread-notice" and not rnotices.fresh(row["created_at"], notices_from):
                continue        # C-8.4: unread for `notice_keep_s`, it keeps its job no longer
            add(row["job_id"], reason)
    # An unfinished or quarantined job that needs a place in this job's allocated tree: its
    # folder or workdir is the tree or inside it (a job an agent submitted from
    # its worktree, still queued: design review, Opus 9), or its review root, its
    # `-o` path or the git storage its checkout uses is (C-8.4,
    # `dependencies.live`), or an export to a path there is pending. The tree
    # must still be there when it runs. The tree is the one `jobs.worktree`
    # records or, while that is NULL, the one `_workspace` allocated
    # (`rarch.owned_worktree`); paths compare folded, so a spelling in another
    # case is the same path.
    places = dependencies.live(store.query, legacy)
    needs = dependencies.users(places)
    incomplete = "; ".join(f"{job}: {error['file']} ({error.get('reason', 'unreadable')})"
                           for job, errors in places.incomplete.items() for error in errors)
    for row in jobs:
        if row["sandbox"] != "workspace-write" or row["in_place"]:
            continue
        if incomplete:
            add(row["job_id"], "dependency-incomplete: " + incomplete)
        tree = row["worktree"] or (str(Path(root) / "worktrees" / row["job_id"]) if root is not None else None)
        if tree and needs.get(dependencies.key(tree), set()) - {row["job_id"]}:
            add(row["job_id"], "worktree-in-use")
    owned = {row["job_id"] for row in jobs if row["worktree"] and row["sandbox"] == "workspace-write"
             and not row["in_place"]}
    # I5 (C-8.4, C-13.4): turns and readers have per-turn rows rather than
    # `worktree:` leases. A row on a job's own worktree, or on a folder inside
    # it (a conversation in a repository nested there keys its row on that
    # repository), keeps the job; an in-place job's folder is never removed, so
    # a row there keeps nothing (review of 599af189, P3-1 and P3-2). Compare
    # recorded spellings only: this function also runs inside the archive
    # commit transaction, where filesystem work is forbidden.
    in_use = folders.turn_folders(store.query)
    for row in jobs:
        if row["job_id"] in owned and any(folders.within(folder, row["worktree"]) for folder in in_use):
            add(row["job_id"], "turn-folder")
    # The same for a `worktree:` lease, which `worktree-lease` above matches on
    # the worktree itself only: a detached in-place writer in a repository
    # nested in a job's own worktree holds `worktree:<that repository>`, and a
    # quarantined attempt leaves its job `lost` with the lease kept (daemon
    # `_quarantine`), so only the lease says the folder is in use (review of
    # 31048e67, F3). Recorded spellings, as above; retention's own fence for
    # the job keeps nothing.
    exclusive = folders.exclusive_folders(store.query)
    for row in jobs:
        if row["job_id"] in owned and any(holder != f"retention:{row['job_id']}" and folders.within(
                folder, row["worktree"]) for folder, holder in exclusive):
            add(row["job_id"], "worktree-lease")
    if root is not None:
        # Retirement moves jobs/<id> too. Keep it for live or queued turns,
        # including a cwd whose Git hold names a different folder. Read only
        # recorded paths here: this also runs in the archive commit transaction.
        turn_workdirs = {row["workdir"] for row in store.query(
            "SELECT workdir FROM jobs WHERE kind='turn' AND state IN "
            "('queued','running','waiting')")}
        for row in jobs:
            job_folder = str(Path(root) / "jobs" / row["job_id"])
            if any(folders.within(folder, job_folder) for folder in in_use | turn_workdirs):
                add(row["job_id"], "turn-folder")
            if needs.get(dependencies.key(job_folder), set()) - {row["job_id"]}:
                add(row["job_id"], "job-directory-in-use")
    if borrowed is not None:
        hosts = ({job["job_id"]: borrowed.current(store, job) for job in jobs} if only else borrowed.hosts)
        for host, guests in hosts.items():
            if guests:
                add(host, "git-borrow: " + ", ".join(sorted(guests)[:3]))
    # A job registered in a repository inside another job's tree keeps that
    # tree while it has rows: it retires first, with its own anchor (N4).
    for host in ([only] if only else sorted(hosted or ())):
        guests = sorted((hosted or {}).get(host) or ())
        live = [row["job_id"] for row in store.query(
            f"SELECT job_id FROM jobs WHERE job_id IN ({','.join('?' * len(guests))}) ORDER BY job_id LIMIT 3",
            tuple(guests))] if guests else []
        if live:
            add(host, "nested-host: " + ", ".join(live))      # names the jobs it waits for
    for row in store.query("SELECT r.artifact_id,a.job_id FROM artifacts r JOIN attempts a USING(attempt_id) "
                           "WHERE r.role='salvage'" + (" AND a.job_id=?" if only else ""), params):
        landed = row["job_id"] in owned if landed_salvage is None else row["artifact_id"] in landed_salvage
        if not landed:
            add(row["job_id"], "salvage")
    actions = store.query("SELECT subject,request_json,result_json FROM actions WHERE kind LIKE '%gate%' OR kind LIKE '%merge%'")
    ids = [row["job_id"] for row in jobs] if only is None else [only]
    for action in actions:
        evidence = [action["subject"]]
        for key in ("request_json", "result_json"):
            try:
                evidence.append(json.loads(action[key] or "null"))
            except (TypeError, ValueError):
                # Unknown evidence remains a pin for all jobs until reconciled.
                for job_id in ids:
                    add(job_id, "gate-evidence")
        for job_id in ids:
            if _contains(evidence, job_id):
                add(job_id, "gate-evidence")
    return reasons


def _pins(store: Store, explicit: set[str], landed_salvage: set[int], *,
          pins: Callable[[], Iterable[str]] | None = None, turn_keep_s: float = 0,
          notice_keep_s: float = 0) -> set[str]:
    """The pinned job ids (the set form of `_pin_reasons`, for callers of the old API)."""
    return set(_pin_reasons(store, explicit, landed_salvage, pins=pins, turn_keep_s=turn_keep_s,
                            notice_keep_s=notice_keep_s))


# --- state kept across passes ---------------------------------------------------

#: What a pass reports about the disk, apart from the pools' live-tree bytes
#: (d635 accounting): deleted without a copy (`freed_bytes`: omitted tracked
#: files and regenerable output; `freed_disk_bytes`: their blocks no clone
#: shares) versus moved into the archive (`archived_bytes`), and the space the
#: archives added (`added_bytes`: bundles, manifests, rows and byte copies;
#: final review of e50716e8, N1). The net on disk is `freed_disk_bytes -
#: added_bytes`.
FREED_KEYS = ("freed_bytes", "freed_disk_bytes", "archived_bytes", "added_bytes")


@dataclass
class RetentionState:
    """What a daemon remembers between passes: deferrals, sizes and listing times.

    Losing it (a restart) is harmless: a deferred job is tried again, a size is
    measured again. In-flight retirements live in their journals, not here.
    """
    deferred: dict[str, tuple[float, str]] = field(default_factory=dict)
    sizes: dict[str, tuple[int, float]] = field(default_factory=dict)
    #: job id -> (retry at, backoff seconds, error): a size that could not be
    #: measured. Such a job is decided (its size is unknown), not waiting to be
    #: measured, so it never keeps a pass reporting more work.
    unmeasurable: dict[str, tuple[float, float, str]] = field(default_factory=dict)
    #: Jobs whose deferral this state already knows (it deferred them, or took
    #: the deferral an idle journal kept across a restart, N8).
    recalled: set[str] = field(default_factory=set)
    #: job id -> the clock time of its last archive slice. In-flight jobs are
    #: sliced least recently sliced first, so one that parks pass after pass
    #: does not keep the others waiting behind it (review of a9a6cbf4, N3).
    sliced: dict[str, float] = field(default_factory=dict)
    #: Orphan leases recovered before an interruption or a full batch. Keep
    #: their priority until selection, even though the leases were released.
    leftovers: set[str] = field(default_factory=set)
    #: The latest holder-check stamp given (`rarch.Context.stamp`): every later
    #: one is later still, even after the journal that recorded it is gone.
    stamp_floor: int = 0
    #: Monotonic time, separate from the journal stamps that order checks.
    listing_started: float = float("-inf")
    listing_s: float = 0.0

    @property
    def listing_due(self) -> float:
        return self.listing_started + max(LISTING_FLOOR_S, self.listing_s)

    def defer(self, job_id: str, seconds: float, reason: str, now: float) -> None:
        self.deferred[job_id] = (now + seconds, reason)
        self.recalled.add(job_id)

    def deferral(self, job_id: str, now: float) -> str | None:
        found = self.deferred.get(job_id)
        if found is None:
            return None
        if now >= found[0]:
            del self.deferred[job_id]
            return None
        return found[1]


# --- the pass --------------------------------------------------------------------

def maintenance(store: Store, state_root: str | Path, *, max_jobs: int = RETENTION_MAX_JOBS,
                max_bytes: int = RETENTION_MAX_BYTES, turn_max_jobs: int = TURN_RETENTION_MAX_JOBS,
                turn_max_bytes: int = TURN_RETENTION_MAX_BYTES,
                turn_keep_s: float = TURN_RETENTION_KEEP_DAYS * 86400,
                notice_keep_s: float = NOTICE_RETENTION_KEEP_DAYS * 86400,
                pins: Callable[[], Iterable[str]] | None = None, referenced_job_ids: Iterable[str] = (),
                salvage_referenced_elsewhere: Callable[[dict[str, Any]], bool] | None = None,
                cancel: threading.Event | None = None, deadline: float | None = None,
                state: RetentionState | None = None,
                holders: Callable[..., dict[str, list[str]]] | None = None,
                clock: Callable[[], float] | None = None, batch: int = BATCH,
                slice_s: float = SLICE_S, measure_s: float | None = None,
                remote_less_history_bytes: int | None = RETENTION_REMOTE_LESS_HISTORY_BYTES,
                log: logging.Logger | None = None, stamp: Callable[[], int] | None = None) -> dict[str, Any]:
    """Retire the oldest unpinned terminal jobs of each pool over its budget.

    Detached jobs are held to `max_jobs`/`max_bytes` (C-8.4) and turn jobs to
    `turn_max_jobs`/`turn_max_bytes` (C-26.12); a pool over its budget never
    prunes the other. An unread notice addressed to a session keeps its job
    for `notice_keep_s` after it was written (0: for ever); retiring a job with
    such a notice still unread writes its session the outcome
    (`retention_notices`). `deadline` bounds when new work may start (a started
    job finishes its slice); `cancel` stops at the next checkpoint and leaves
    every retirement in its journal for the next pass. `holders` lists the
    processes holding a batch's trees (default: `lsof`). `pins` is asked again
    inside every delete transaction. `salvage_referenced_elsewhere` is kept for
    callers of the old API: an artifact it vouches for does not pin its ref;
    every file, including paths salvage skipped, still needs archive verification. A job
    whose baseline no network remote holds, and whose bundle would carry more
    than `remote_less_history_bytes` of history, is kept (`remote-less-history`;
    None: no limit). Every holder listing writes one line to `log` (default
    `LOG`), and the result counts them (`listings`) and their seconds
    (`listing_s`). A pass takes at most one listing; `stamp` is the wall clock
    (integer nanoseconds) the holder check's ordering stamps read. A job left
    archived for the next pass's listing is in `awaiting_check2` and keeps the
    pass reporting more work and progress, so the daemon comes back in seconds.
    """
    budgets = {"detached": (max_jobs, max_bytes), "turn": (turn_max_jobs, turn_max_bytes)}
    if any(limit < 0 for pair in budgets.values() for limit in pair) or turn_keep_s < 0 \
            or not notice_keep_s >= 0:
        raise ValueError("retention limits must be nonnegative")
    state = state if state is not None else RetentionState()
    clock = clock or time.monotonic
    progress: dict[str, Any] = {"pruned": [], "errors": [], "bytes_before": None, "bytes_after": None,
                                "deferred": {}, "in_flight": [], "reclaimed": [], "conflicts": [],
                                "progressed": False, "holder_scan_failed": False, "tmpdir_left": [],
                                "listings": 0, "listing_s": 0.0, "listing": None, "awaiting_check2": [],
                                **dict.fromkeys(FREED_KEYS, 0)}
    try:
        _checkpoint(cancel, deadline, clock=clock)
    except _Interrupted as exc:
        jobs = store.list_jobs()
        return {**progress, "protected": sorted(job["job_id"] for job in jobs), "jobs_after": len(jobs),
                "interrupted": str(exc), "more": True}
    run = _Pass(store, Path(state_root).resolve(), budgets=budgets, turn_keep_s=turn_keep_s,
                notice_keep_s=notice_keep_s, pins=pins,
                explicit=set(referenced_job_ids), salvage_referenced_elsewhere=salvage_referenced_elsewhere,
                cancel=cancel, deadline=deadline, state=state, holders=holders or lsof_holders, clock=clock,
                batch=batch, slice_s=slice_s, measure_s=measure_s, progress=progress,
                remote_less_history_bytes=remote_less_history_bytes, log=log or LOG, stamp=stamp)
    try:
        return run.run()
    except (_Interrupted, rarch.Interrupted, rgit.Cancelled) as exc:
        jobs = store.list_jobs()
        return {**progress, "protected": sorted(job["job_id"] for job in jobs), "bytes_after": None,
                "jobs_after": len(jobs), "interrupted": "cancelled" if "cancel" in str(exc) else str(exc),
                "more": True, "progressed": run.acted > 0}
    finally:
        state.stamp_floor = max(state.stamp_floor, run.ctx.stamp_floor)


class _Pass:
    def __init__(self, store, root, *, budgets, turn_keep_s, pins, explicit, salvage_referenced_elsewhere,
                 cancel, deadline, state, holders, clock, batch, slice_s, measure_s, progress,
                 remote_less_history_bytes=RETENTION_REMOTE_LESS_HISTORY_BYTES, log=LOG, stamp=None,
                 notice_keep_s=0):
        self.store = store
        self.log = log
        self.root = root
        self.budgets = budgets
        self.turn_keep_s = turn_keep_s
        self.notice_keep_s = notice_keep_s
        self.pins = pins
        self.explicit = explicit
        self.vouched = salvage_referenced_elsewhere
        self.cancel = cancel
        self.deadline = deadline
        self.state = state
        self.holders = holders
        self.clock = clock
        self.batch = max(1, batch)
        self.slice_s = slice_s
        self.measure_s = measure_s
        self.progress = progress
        self.errors: list[dict[str, str]] = progress["errors"]
        self.ctx = rarch.Context(root, store, cancel=cancel, clock=clock, pinned=self._pinned_at_commit,
                                 remote_less_history_bytes=remote_less_history_bytes, deadline=deadline,
                                 stamp_clock=stamp or time.time_ns, stamp_floor=state.stamp_floor,
                                 notice_keep_s=notice_keep_s)
        #: Jobs whose check 2 this pass's listing passed: the only ones that may
        #: take the final check this pass (no job finishes without check 2).
        self.check2: set[str] = set()
        self.sizes: dict[str, int] = {}
        #: Jobs whose size could not be measured: decided, size unknown (N2).
        self.unknown: set[str] = set()
        #: What this pass changed (a size measured, a job started, archived with
        #: new work, deferred, retired or reclaimed). A pass that reports more
        #: work but changed nothing tells the daemon to wait the hour.
        self.acted = 0
        #: pool -> what this pass's reclaims freed and moved into the archive (d635 accounting).
        self.freed_by_pool: dict[str, dict[str, int]] = {}
        #: host job -> jobs registered in a repository inside its tree (`nested_hosts`, N4).
        self.hosted: dict[str, set[str]] = {}
        self.borrowed: GitBorrowers | None = None
        #: job id -> the places a job queued before submit recorded them needs
        #: (`dependencies.legacy`), read once a pass, outside any transaction.
        self.legacy: dict[str, list[str]] = {}
        #: Journal-less retention leases left by selection or old half-removal.
        self.leftovers = state.leftovers

    # pins ------------------------------------------------------------------------

    def _vouched(self) -> set[int]:
        if self.vouched is None:
            return set()
        return {a["artifact_id"] for a in self.store.query("SELECT * FROM artifacts WHERE role='salvage'")
                if self.vouched(a)}

    def _reasons(self, only: str | None = None) -> dict[str, str]:
        vouched = self._vouched()
        reasons = _pin_reasons(self.store, self.explicit, None, pins=self.pins, turn_keep_s=self.turn_keep_s,
                               notice_keep_s=self.notice_keep_s, only=only, hosted=self.hosted, root=self.root,
                               legacy=self.legacy, borrowed=self.borrowed)
        if vouched:
            # The caller vouches for these salvage artifacts; recompute those jobs.
            strict = _pin_reasons(self.store, self.explicit, vouched | self._owned_salvage(), pins=self.pins,
                                  turn_keep_s=self.turn_keep_s, notice_keep_s=self.notice_keep_s, only=only,
                                  hosted=self.hosted, root=self.root, legacy=self.legacy, borrowed=self.borrowed)
            reasons = {k: v for k, v in reasons.items() if k in strict}
        return reasons

    def _owned_salvage(self) -> set[int]:
        return {row["artifact_id"] for row in self.store.query(
            "SELECT r.artifact_id FROM artifacts r JOIN attempts a USING(attempt_id) JOIN jobs j ON j.job_id=a.job_id "
            "WHERE r.role='salvage' AND j.worktree IS NOT NULL AND j.sandbox='workspace-write' AND j.in_place=0")}

    def _pinned_at_commit(self, job_id: str, landed: set[int]) -> str | None:
        reasons = _pin_reasons(self.store, self.explicit, landed | self._vouched(), pins=self.pins,
                               turn_keep_s=self.turn_keep_s, notice_keep_s=self.notice_keep_s, only=job_id,
                               hosted=self.hosted, root=self.root, legacy=self.legacy, borrowed=self.borrowed)
        return reasons.get(job_id)

    # the pass ----------------------------------------------------------------------

    def run(self) -> dict[str, Any]:
        # Recovery can quarantine: discover legacy dependencies before any move.
        # If the census raises, this pass cannot enter recovery with empty evidence.
        self.legacy = self.ctx.legacy = dependencies.legacy(self.store.query)
        in_flight = self._recover()
        since = self.store.one("SELECT coalesce(max(event_id), 0) AS n FROM events")["n"]
        jobs = list(reversed(self.store.list_jobs()))        # oldest first
        self.borrowed = GitBorrowers(self.store, jobs, self.root, since)
        for host, guests in self.borrowed.cycles.items():
            for guest in guests:
                if host < guest:
                    self.log.warning("retention: git-borrow-cycle: keeping %s and %s", host, guest)
        by_id = {job["job_id"]: job for job in jobs}
        self.hosted = nested_hosts(jobs, self.root)
        reasons = self._reasons()
        for job_id in in_flight:
            reasons.pop(job_id, None)
        # C-8.7: a job whose kept tree an operator's ruling deleted is kept for
        # good (no retirement, no archive, no pruning of its rows or folder), and
        # one whose deletion is in flight is the delete path's (`retention_marks`).
        for job_id, why in marks.kept_for_good(self.root, by_id).items():
            reasons[job_id] = why
        protected = set(reasons)
        for error in self.errors:
            protected.add(error["job_id"])
        counts = {name: 0 for name in self.budgets}
        for job in jobs:
            counts[_pool(job)] += 1
        self._measure(jobs, in_flight, counts, protected)
        self.ctx.check()
        totals = {name: 0 for name in self.budgets}
        unmeasured = {name: 0 for name in self.budgets}
        unknown = {name: 0 for name in self.budgets}
        for job in jobs:
            pool = _pool(job)
            if job["job_id"] in self.sizes:
                totals[pool] += self.sizes[job["job_id"]]
            elif job["job_id"] in self.unknown:
                unknown[pool] += 1            # could not be measured: decided, not waiting
            else:
                unmeasured[pool] += 1
        before = sum(totals.values())
        self.progress["bytes_before"] = before
        pools = {name: {"jobs_before": counts[name], "bytes_before": totals[name], "unmeasured": unmeasured[name],
                        "unknown_size": unknown[name],
                        "max_jobs": self.budgets[name][0], "max_bytes": self.budgets[name][1]} for name in self.budgets}
        self.progress["pools"] = pools

        def over(pool: str) -> bool:
            max_jobs, max_bytes = self.budgets[pool]
            return counts[pool] > max_jobs or totals[pool] > max_bytes

        # In-flight jobs are already leaving their pools; then pick more, oldest first.
        for job_id in in_flight:
            job = by_id.get(job_id)
            if job is not None:
                counts[_pool(job)] -= 1
                totals[_pool(job)] -= self.sizes.get(job_id, 0)
        now = self.clock()
        waiting = False
        chosen: list[str] = []
        retirements = {job_id: rarch.Retirement(self.ctx, job_id) for job_id in in_flight}
        # Jobs archived in an earlier pass take check 2 from this pass's listing
        # and finish right after it, so they hold no place in the batch and do
        # not stop the first start past the deadline: each pass commits the
        # last pass's archives and starts the next ones under one listing.
        finishing = {job_id for job_id, retirement in retirements.items() if retirement.state == "archived"}
        for job in sorted(jobs, key=lambda job: job["job_id"] not in self.leftovers):
            job_id = job["job_id"]
            pool = _pool(job)
            if job_id in in_flight or job_id in protected or not over(pool):
                continue
            deferral = self.state.deferral(job_id, now)
            if deferral is not None:
                self.progress["deferred"].setdefault(job_id, deferral)
                continue
            if Path(job_id).name != job_id or job_id in (".", ".."):
                self.errors.append({"job_id": job_id, "error": "invalid job directory name"})
                protected.add(job_id)
                continue
            if len(in_flight) - len(finishing) + len(chosen) >= self.batch:
                waiting = True          # an eligible job waits for the next pass
                break
            chosen.append(job_id)
            counts[pool] -= 1
            totals[pool] -= self.sizes.get(job_id, 0)
        for job_id in chosen:
            self.ctx.check()
            # Slow recovery or pin reads must still permit the first job.
            if self.deadline is not None and self.clock() >= self.deadline and set(retirements) - finishing:
                waiting = True
                break
            retirement = self._start(by_id[job_id], protected)
            if retirement is not None:
                retirements[job_id] = retirement
        # One listing, after the quarantines: check 1 for the jobs quarantined
        # before it, check 2 for those archived before it (D-HOLDERS-LSOF1).
        # Each job check 2 passes takes the final check and commits now, close
        # to the listing; one archived later in this pass waits for the next.
        for job_id in self._holder_listing(retirements):
            # The deadline limits starts; verified archives finish this pass.
            self.ctx.check()
            retirement = retirements.get(job_id)
            if retirement is not None and retirement.state == "archived":
                self._finish(retirement, protected)
        sliced = False
        # Least recently sliced first (never sliced first of all, oldest first
        # among them): the pass's time goes round the in-flight jobs (N3).
        for job_id in sorted(retirements, key=lambda job_id: self.state.sliced.get(job_id, float("-inf"))):
            retirement = retirements[job_id]
            self.ctx.check()
            if retirement.state != "quarantined":
                continue          # finished, put back, or archived and waiting for its check 2
            if not retirement.journal.get("check1"):
                self.progress["in_flight"].append(job_id)       # check 1 waits for a later listing
                continue
            # Give at least one job its slice even if pre-selection work used
            # the entire deadline and grace. Later slices keep the pass bound.
            if sliced and self.deadline is not None and self.clock() >= self.deadline + self.slice_s:
                self.progress["in_flight"].append(job_id)
                continue
            sliced = True
            self.state.sliced[job_id] = self.clock()
            try:
                outcome = retirement.archive(self.clock() + self.slice_s)
            except rarch.Defer as exc:
                self._rollback(retirement, exc.reason, exc.seconds, exc.detail)
                continue
            except (OSError, ValueError, rgit.GitError, subprocess.SubprocessError) as exc:
                self._rollback(retirement, "error", rarch.DEFER_ERROR_S, f"{type(exc).__name__}: {exc}")
                continue
            if outcome == "parked":
                self.progress["in_flight"].append(job_id)
                if retirement.last_work:
                    self.acted += 1       # a slice that only re-walked cached entries changed nothing
            else:
                self.acted += 1           # archived: its check 2 is the next pass's listing
        # An archived job waits for the next pass's listing: the pass reports
        # more work and progress, so the daemon comes back in seconds, not the hour.
        awaiting = [job_id for job_id, retirement in retirements.items() if retirement.state == "archived"]
        self.progress["awaiting_check2"] = awaiting
        self.progress["in_flight"].extend(job_id for job_id in awaiting if job_id not in self.progress["in_flight"])
        after = {name: pools[name]["bytes_before"] for name in pools}
        jobs_after = {name: pools[name]["jobs_before"] for name in pools}
        for job_id in self.progress["pruned"]:
            job = by_id.get(job_id)
            if job is not None:
                after[_pool(job)] -= self.sizes.get(job_id, 0)
                jobs_after[_pool(job)] -= 1
        for name in pools:
            pools[name].update(jobs_after=jobs_after[name], bytes_after=after[name])
            # `bytes_*` count live trees against the budget; what leaving them
            # did to the disk is apart: freed (deleted without a copy) versus
            # moved into the archive (clones, which free nothing until removed).
            pools[name].update(self.freed_by_pool.get(name) or dict.fromkeys(FREED_KEYS, 0))
        # More work is waiting when a job was parked or held back by the batch or
        # the deadline, or when a pool's byte total is still only a lower bound
        # within its budget (its unmeasured jobs may put it over). A job whose
        # size could not be measured is decided, not unmeasured (N2).
        undecided = any(unmeasured[p] and counts[p] <= self.budgets[p][0] and totals[p] <= self.budgets[p][1]
                        for p in self.budgets)
        more = waiting or bool(self.progress["in_flight"]) or undecided
        for job_id in self.progress["deferred"]:
            protected.add(job_id)
        remaining = [job["job_id"] for job in jobs if job["job_id"] not in self.progress["pruned"]]
        result = {**self.progress, "protected": sorted(protected - set(self.progress["pruned"])),
                "bytes_before": before, "bytes_after": sum(after.values()),
                "jobs_after": len(remaining), "pools": pools, "more": more,
                "progressed": self.acted > 0 or bool(awaiting), "pin_reasons": reasons}
        if more and self.deadline is not None and self.clock() >= self.deadline:
            result["interrupted"] = "deadline"
        return result

    # recovery --------------------------------------------------------------------

    def _recover(self) -> list[str]:
        in_flight: list[str] = []
        now = time.time()
        found = rarch.journals(self.root)
        # C-8.7: the delete path holds its job's leases under the same holder,
        # with its own journal (`retention_marks`); they are its to release.
        deleting = marks.journal_ids(self.root)
        # A `retention:` lease with no journal was taken by a selection that
        # died before its journal, or by the old proof-based retention killed
        # mid-removal (design 5.6). Release the orphan lease, but take the job
        # before ordinary candidates, archiving every remaining byte first.
        for row in self.store.query("SELECT lease_key,holder FROM leases WHERE holder LIKE 'retention:%'"):
            job_id = row["holder"][len("retention:"):]
            if job_id not in found and job_id not in deleting:
                self.leftovers.add(job_id)
                with self.store.transaction("retention.lease_released", job_id=job_id,
                                            data={"lease_key": row["lease_key"], "reason": "no journal"}) as conn:
                    conn.execute("DELETE FROM leases WHERE lease_key=? AND holder=?", (row["lease_key"], row["holder"]))
        stale = (datetime.now(UTC) - timedelta(seconds=FENCE_STALE_S)).isoformat(timespec="seconds").replace("+00:00", "Z")
        with self.store.transaction("retention.fence_released", data={"reason": "stale"}) as conn:
            conn.execute("DELETE FROM leases WHERE lease_key LIKE 'retire:%' AND holder LIKE 'resume:%' "
                         "AND acquired_at<?", (stale,))
        for journal in found.values():
            if not isinstance(journal, Exception):
                self.ctx.saw(journal)              # every stamp given from now on is later
        for job_id, journal in found.items():
            self.ctx.check()
            if isinstance(journal, Exception):
                self.errors.append({"job_id": job_id, "error": f"retention journal unreadable: {journal}"})
                continue
            retirement = rarch.Retirement(self.ctx, job_id, journal)
            state = journal["state"]
            try:
                if pending := journal.get("rollback_pending"):
                    report = retirement.rollback(**pending)
                    reason = report.get("kept", pending["reason"])
                    seconds = rarch.DEFER_PINNED_S if report.get("kept") or pending["defer_until"] is None \
                        else max(0, pending["defer_until"] - time.time())
                    self.state.defer(job_id, seconds, reason, self.clock())
                    self.progress["deferred"][job_id] = reason
                    if report.get("kept"):
                        self.progress["in_flight"].append(job_id)
                    else:
                        self.acted += 1
                        self._recheck_history(retirement)
                    continue
                if state == "idle":
                    row = self.store.get_job(job_id)
                    if row is None or now - float(journal.get("idle_since") or 0) > rarch.CACHE_KEEP_S:
                        retirement.drop_cache()
                        continue
                    if job_id not in self.state.recalled:
                        # A restart forgot the deferral; the idle journal kept it (N8).
                        self.state.recalled.add(job_id)
                        if float(journal.get("defer_until") or 0) > now:
                            self.state.defer(job_id, float(journal["defer_until"]) - now,
                                             str(journal.get("reason") or "deferred"), self.clock())
                    self._recheck_history(retirement)
                    continue
                if state == "committing":
                    retirement.save(state="archived" if self.store.get_job(job_id) else "committed")
                    state = retirement.state
                if state in rarch.COMMITTED:
                    self._complete(retirement)
                    continue
                leases = {row["lease_key"] for row in self.store.query(
                    "SELECT lease_key FROM leases WHERE holder=?", (f"retention:{job_id}",))}
                if f"retire:{job_id}" not in leases or self.store.get_job(job_id) is None:
                    self._rollback(retirement, "recovered without its leases", rarch.DEFER_CHANGED_S, "")
                    continue
                if state == "quarantining":
                    retirement._reconcile_moves()
                    retirement.quarantine()          # moves whatever the crash left unmoved
                elif state in ("selected", "locking"):
                    # Nothing has moved: finish the steps before the move.
                    retirement.lock()
                    retirement.quarantine()
                elif state == "locked":
                    retirement.quarantine()
                in_flight.append(job_id)
            except rarch.Defer as exc:
                self._rollback(retirement, exc.reason, exc.seconds, exc.detail)
            except (OSError, ValueError, RuntimeError, rgit.GitError) as exc:
                self.errors.append({"job_id": job_id, "error": f"recovery: {type(exc).__name__}: {exc}"})
        return in_flight

    def _recheck_history(self, retirement: rarch.Retirement) -> None:
        """Wake only a still-deferred history check, before this pass selects jobs."""
        journal = retirement.journal
        if not journal or not journal.get("defer_until") or not journal.get("common"):
            return
        job_id = retirement.job_id
        reason = self.state.deferral(job_id, self.clock())
        if not reason or reason.partition(":")[0] != "remote-less-history":
            return
        current = self.ctx.history_fingerprint(Path(journal["common"]))
        if current is not None and current != journal.get("history_fingerprint"):
            retirement.save(defer_until=None)
            self.state.deferred.pop(job_id, None)
            self.progress["deferred"].pop(job_id, None)

    # sizes -----------------------------------------------------------------------

    def _measure(self, jobs: list[dict[str, Any]], in_flight: list[str], counts: dict[str, int],
                 protected: set[str]) -> None:
        """Sizes, lazily: cached ones are used; others are measured oldest first
        while a pool's byte total could still decide something and time remains.
        A pool already over its job count needs no sizes to act (design 7)."""
        with rqos.throttled_io():
            self._measure_sizes(jobs, in_flight, counts, protected)

    def _measure_sizes(self, jobs: list[dict[str, Any]], in_flight: list[str], counts: dict[str, int],
                       protected: set[str]) -> None:
        now = self.clock()
        budget = self.measure_s
        if budget is None and self.deadline is not None:
            budget = MEASURE_S
        stop = None if budget is None else now + budget
        if self.deadline is not None:
            stop = self.deadline if stop is None else min(stop, self.deadline)
        known = {name: 0 for name in self.budgets}
        todo: list[dict[str, Any]] = []
        for job in jobs:
            job_id = job["job_id"]
            cached = self.state.sizes.get(job_id)
            failed = self.state.unmeasurable.get(job_id)
            if cached is not None and (now - cached[1] < SIZE_TTL_S or job_id in in_flight):
                self.sizes[job_id] = cached[0]
                known[_pool(job)] += cached[0]
            elif failed is not None and now < failed[0] and job_id not in in_flight:
                # Measured and failed, not due again yet: decided, size unknown,
                # kept this pass as when it failed (review of a9a6cbf4, N2).
                self.unknown.add(job_id)
                protected.add(job_id)
            elif job_id not in in_flight:
                todo.append(job)
                if cached is not None:
                    self.sizes[job_id] = cached[0]     # stale until measured again: a scheduling input only
        for job in todo:
            pool = _pool(job)
            max_jobs, max_bytes = self.budgets[pool]
            if stop is not None and (counts[pool] > max_jobs or known[pool] > max_bytes):
                continue          # over already; measuring more decides nothing
            if stop is not None and self.clock() >= stop:
                break
            job_id = job["job_id"]
            if Path(job_id).name != job_id or job_id in (".", ".."):
                continue
            try:
                size = _size(self.root / "jobs" / job_id, cancel=self.cancel)
                worktree = _owned_worktree(job, self.root)
                if worktree is not None:
                    size += _size(worktree, cancel=self.cancel)
                for _, record in job_tmpdirs(self.store, self.root, job_id=job_id):
                    size += _size(Path(record["path"]), cancel=self.cancel)
            except _Interrupted:
                raise rarch.Interrupted("cancelled") from None
            except (OSError, ValueError) as exc:
                previous = self.state.unmeasurable.get(job_id)
                backoff = SIZE_ERROR_S if previous is None else min(SIZE_ERROR_MAX_S, previous[1] * 2)
                self.state.unmeasurable[job_id] = (self.clock() + backoff, backoff, str(exc))
                self.acted += 1
                self.errors.append({"job_id": job_id, "error": str(exc)})
                self.unknown.add(job_id)
                protected.add(job_id)
                continue
            self.state.unmeasurable.pop(job_id, None)
            known[pool] += size - self.sizes.get(job_id, 0)
            self.sizes[job_id] = size
            self.state.sizes[job_id] = (size, self.clock())
            self.acted += 1

    # one job ---------------------------------------------------------------------

    def _start(self, job: dict[str, Any], protected: set[str]) -> rarch.Retirement | None:
        job_id = job["job_id"]
        try:
            worktree = _owned_worktree(job, self.root)
            # Match admission's spelling before taking the store lock (C-6.5).
            folder = folders.canonical(worktree) if worktree is not None else None
        except ValueError as exc:
            self.errors.append({"job_id": job_id, "error": str(exc)})
            protected.add(job_id)
            return None
        # An observer may have no attempt marker or lineage at all. Hold the
        # owned worktree before renaming it; an in-place directory is never ours.
        if worktree is not None:
            try:
                cwd_pids = procs.worktree_cwd_pids(folder)
            except (procs.InspectionError, OSError):
                reason = "worktree cwd inspection unavailable"
                self.progress["holder_scan_failed"] = True
            else:
                reason = "; ".join(f"pid {pid}: cwd in worktree" for pid in sorted(cwd_pids))
                if reason:
                    reason = "busy: " + reason
            if reason:
                protected.add(job_id)
                self.progress["deferred"][job_id] = reason
                self.state.defer(job_id, rarch.DEFER_BUSY_S, reason, self.clock())
                return None
        holder = f"retention:{job_id}"
        keys = [f"retire:{job_id}"] + ([folders.exclusive_key(folder)] if folder is not None else [])
        with self.store.transaction("retention.selected", job_id=job_id) as conn:
            self.ctx.check()
            reason = _pin_reasons(self.store, self.explicit, None, pins=self.pins, turn_keep_s=self.turn_keep_s,
                                  notice_keep_s=self.notice_keep_s, only=job_id, hosted=self.hosted, root=self.root,
                                  legacy=self.legacy, borrowed=self.borrowed).get(job_id)
            # A turn may register after selection. Read its rows, on the tree
            # and on any folder inside it (P3-1), and acquire the fence
            # atomically; daemon reservation checks this same fence before
            # inserting a TURN or READER row, or a detached writer's
            # `worktree:` lease, on the tree or on any folder inside it, and
            # before reserving any other detached job whose folder is there
            # (I5, `folders.retiring`).
            if reason is None and folder is not None and folders.turn_holds(
                    lambda sql, params: conn.execute(sql, params).fetchall(), folder, inside=True):
                reason = "turn-folder"
            # Nor while a job that has not ended needs a place in the tree, named
            # in the fence's spelling (`dependencies`): admission starts no job
            # there once the fence is held, and the commit reads this again.
            if reason is None and folder is not None and dependencies.dependents(
                    lambda sql, params: conn.execute(sql, params).fetchall(), folder, exclude=job_id,
                    legacy_places=self.legacy):
                reason = "worktree-in-use"
            if reason is None:
                for key in keys:
                    current = conn.execute("SELECT holder FROM leases WHERE lease_key=?", (key,)).fetchone()
                    if current and current["holder"] != holder:
                        reason = "resume in progress" if key.startswith("retire:") else "worktree lease"
                        break
            # And a `worktree:` lease on a folder inside the tree (a detached
            # writer in a repository nested there, review of 31048e67, F3).
            if reason is None and folder is not None and any(
                    other != holder for _, other in folders.exclusive_inside(
                        lambda sql, params: conn.execute(sql, params).fetchall(), folder)):
                reason = "worktree lease"
            if reason is None:
                for key in keys:
                    conn.execute("INSERT OR IGNORE INTO leases(lease_key,holder,acquired_at) VALUES(?,?,?)",
                                 (key, holder, _utc()))
        if reason is not None:
            protected.add(job_id)
            if reason == "resume in progress":
                self.acted += 1
                self.state.defer(job_id, 60, reason, self.clock())
                self.progress["deferred"][job_id] = reason
            return None
        self.acted += 1
        retirement = rarch.Retirement(self.ctx, job_id)
        try:
            # The journal's worktree and its commit-time lease check must use
            # the fence's spelling too, even for an older, differently spelled
            # recorded path. The archived database rows keep the original value.
            retirement.begin({**job, "worktree": folder} if folder is not None else job, _pool(job))
            retirement.lock()
            retirement.quarantine()
            self.leftovers.discard(job_id)
        except rarch.Defer as exc:
            self._rollback(retirement, exc.reason, exc.seconds, exc.detail)
            return None
        except (OSError, ValueError, RuntimeError, rgit.GitError, subprocess.SubprocessError) as exc:
            self._rollback(retirement, "error", rarch.DEFER_ERROR_S, f"{type(exc).__name__}: {exc}")
            return None
        return retirement

    def _holder_listing(self, retirements: dict[str, rarch.Retirement]) -> list[str]:
        """The pass's one holder listing (design 8, D-HOLDERS-LSOF1).

        It serves check 1 for every quarantined job not yet checked, and check 2
        (also matching the archived inodes) for every archived job, but only a
        job whose event (its quarantine; the end of its archive) is stamped
        before the listing's own stamp, taken first: a listing serves no check
        on anything that happened after it started. None is taken when no job
        needs a check. A busy job is put back; a failed listing (or cwd scan)
        puts back every job it was to serve. Returns the jobs whose check 2 it
        passed, in batch order: only they may take the final check this pass.
        """
        started = self.ctx.stamp()
        first = {job_id: r for job_id, r in retirements.items() if r.state == "quarantined"
                 and not r.journal.get("check1") and _stamped(r.journal, "quarantined_stamp") < started}
        second = {job_id: r for job_id, r in retirements.items() if r.state == "archived"
                  and _stamped(r.journal, "archived_stamp") < started}
        wanted = {**first, **second}
        if not wanted:
            return []
        #: Jobs whose watch could not be built (check 2 reads the job's manifest
        #: for its archived inodes): each is put back alone, as an error, and
        #: never fails the listing for the rest (review r1, finding 4).
        unreadable: dict[str, str] = {}
        try:
            # Recheck the moved owned tree too, including a resumed retirement.
            # A cwd hold needs no listing and never includes its command strings.
            busy = {}
            for job_id, retirement in wanted.items():
                if retirement.journal.get("worktree"):
                    pids = procs.worktree_cwd_pids(retirement.q_worktree)
                    if pids:
                        busy[job_id] = [f"pid {pid}: cwd in worktree" for pid in sorted(pids)]
            watches = {}
            for job_id, retirement in wanted.items():
                if job_id in busy:
                    continue
                try:
                    watches[job_id] = retirement.watch(inodes=job_id in second)
                except (OSError, ValueError, KeyError, TypeError) as exc:
                    unreadable[job_id] = f"manifest: {type(exc).__name__}: {exc}"
            # Building watches can itself take the rest of the window. Leave
            # every unchecked job in its journal for the next shared listing.
            now = self.clock()
            fits = self.deadline is None or (now < self.deadline and self.deadline - now >= self.state.listing_s)
            if watches and (now < self.state.listing_due or not fits):
                self.progress["listing_wait"] = True
            elif watches:
                checks = {"first" if job_id in first else "second" for job_id in watches}
                self.progress["listing"] = {
                    "stamp": started,
                    "first": {job_id: _stamped(first[job_id].journal, "quarantined_stamp")
                              for job_id in watches if job_id in first},
                    "second": {job_id: _stamped(second[job_id].journal, "archived_stamp")
                               for job_id in watches if job_id in second}}
                busy.update(self._listing(watches, "both" if len(checks) == 2 else checks.pop()))
        except (ScanFailed, procs.InspectionError) as exc:
            if self.cancel is not None and self.cancel.is_set():
                raise rarch.Interrupted("cancelled") from exc
            self._unreadable(unreadable, wanted, retirements)
            self._scan_failed(wanted, retirements, str(exc))
            return []
        except (OSError, ValueError) as exc:
            self._unreadable(unreadable, wanted, retirements)
            self._scan_failed(wanted, retirements, str(exc))
            return []
        self._unreadable(unreadable, wanted, retirements)
        passed = []
        for job_id, retirement in wanted.items():
            if busy.get(job_id):
                self._rollback(retirement, "busy", rarch.DEFER_BUSY_S, "; ".join(busy[job_id][:3]))
                retirements.pop(job_id, None)
            elif self.progress.get("listing_wait"):
                continue
            elif job_id in first:
                retirement.save(check1=True)
            else:
                self.check2.add(job_id)
                passed.append(job_id)
        return passed

    def _unreadable(self, unreadable: dict[str, str], wanted: dict[str, rarch.Retirement],
                    retirements: dict[str, rarch.Retirement]) -> None:
        """Put back each job whose watch could not be built, alone: an error of
        that job (the final check treats an unreadable manifest the same way),
        not a failed listing, so the batch goes on and `holder_scan_failed`
        stays unset (review r1, finding 4)."""
        for job_id, detail in unreadable.items():
            retirement = wanted.pop(job_id)
            self._rollback(retirement, "error", rarch.DEFER_ERROR_S, detail)
            retirements.pop(job_id, None)

    def _scan_failed(self, wanted: dict[str, rarch.Retirement], retirements: dict[str, rarch.Retirement],
                     detail: str) -> None:
        """Fail closed: every job the listing was to serve is busy."""
        self.progress["holder_scan_failed"] = True
        for job_id, retirement in wanted.items():
            self._rollback(retirement, "holder scan failed", rarch.DEFER_SCAN_FAILED_S, detail)
            retirements.pop(job_id, None)

    def _listing(self, watches: dict[str, Any], check: str) -> dict[str, list[str]]:
        """One whole-machine holder listing for `watches`: counted, timed on
        the pass's monotonic clock and logged in exactly one line, ok
        or failed with the reason (D-HOLDERS-LSOF1; nothing logged a successful
        listing before, so nobody could count them)."""
        reader = reader_name(self.holders)
        self.state.listing_started = self.clock()
        outcome, busy = "ok", None
        try:
            busy = self.holders(watches, cancel=self.cancel)
            return busy
        except BaseException as exc:
            # Scrubbed as the daemon's other retention error lines are (review
            # r1, finding 5): `lsof`'s stderr tail, a timeout or an OS error.
            outcome = "failed: " + refusals.scrubbed_line(" ".join(str(exc).split()) or type(exc).__name__, 300)
            raise
        finally:
            # Even a failed scan used the machine and sets the next floor.
            seconds = self.state.listing_s = self.clock() - self.state.listing_started
            self.progress["listings"] += 1
            self.progress["listing_s"] = round(self.progress["listing_s"] + seconds, 3)
            stats = getattr(busy, "stats", None) or {}
            detail = "".join(f" {key}={value}" for key, value in stats.items())
            self.log.log(logging.INFO if outcome == "ok" else logging.WARNING,
                         "retention: holder listing check=%s jobs=%d reader=%s seconds=%.2f %s%s",
                         check, len(watches), reader, seconds, outcome, detail if outcome == "ok" else "")

    def _finish(self, retirement: rarch.Retirement, protected: set[str]) -> None:
        job_id = retirement.job_id
        if job_id not in self.check2:
            # No job reaches its final check without check 2 from a listing that
            # started after its archive ended (D-HOLDERS-LSOF1, invariant 4).
            self.progress["in_flight"].append(job_id)
            return
        try:
            retirement.final_check()
            # C-12.10 (P3-2): a cleared allocation pins nothing, so a job can go
            # while removal of its TMPDIR keeps failing; its record goes with it.
            left = cleared_tmpdirs(self.store, job_id)
            why = retirement.commit(self.sizes.get(job_id, 0))
        except rarch.Defer as exc:
            self._rollback(retirement, exc.reason, exc.seconds, exc.detail)
            return
        except (OSError, ValueError, rgit.GitError) as exc:
            if retirement.state in rarch.COMMITTED:
                self.errors.append({"job_id": job_id, "error": f"after commit: {type(exc).__name__}: {exc}"})
                return
            self._rollback(retirement, "error", rarch.DEFER_ERROR_S, f"{type(exc).__name__}: {exc}")
            return
        if why is not None:
            protected.add(job_id)
            self._rollback(retirement, why, rarch.DEFER_PINNED_S, "")
            return
        self.acted += 1
        self.progress["pruned"].append(job_id)
        if left:
            self.progress["tmpdir_left"].append({"job_id": job_id, "paths": left})
        self.state.sizes.pop(job_id, None)
        self.state.sliced.pop(job_id, None)
        self._complete(retirement)

    def _complete(self, retirement: rarch.Retirement) -> None:
        job_id = retirement.job_id
        pool = (retirement.journal or {}).get("pool")
        try:
            if retirement.state == "committed":
                retirement.publish()
                self.acted += 1       # publishing a committed archive is durable advancement
            report = retirement.reclaim()
        except (OSError, ValueError, rgit.GitError) as exc:
            self._incomplete(retirement, f"{type(exc).__name__}: {exc}")
            return
        if report["deleted"]:
            self.acted += 1       # resumed verified deletion advanced, even if a remnant remains
        if not report["done"]:
            self._incomplete(retirement, "; ".join(e["error"] for e in report["errors"][:3]))
            return
        self.acted += 1
        self.progress["reclaimed"].append(job_id)
        # Truthful accounting (d635 disk relief): what the deletion gave back
        # (tracked files a remote holds and regenerable output, deleted without
        # a copy) apart from what it moved into the archive (clones: deleting
        # the originals frees nothing) and what the archive itself added (its
        # bundle and metadata, N1). `unlinked_bytes` is every file removed.
        moved = rarch.accounting(report.get("totals") or {}, report.get("added_bytes") or 0)
        by_pool = self.freed_by_pool.setdefault(pool or "unknown", dict.fromkeys(FREED_KEYS, 0))
        for key in FREED_KEYS:
            self.progress[key] += moved[key]
            by_pool[key] += moved[key]
        data = {"deleted": report["deleted"], "unlinked_bytes": report["bytes"], **moved,
                "errors": report["errors"][:20]}
        if report["kept"]:
            data["kept"] = report["kept"][:50]
            data["kept_count"] = len(report["kept"])
            data["conflicts"] = str(self.root / "retention-conflicts" / job_id)
            if report.get("late_anchor"):
                data["late_anchor"] = report["late_anchor"]
            self.progress["conflicts"].append({"job_id": job_id, "kept": len(report["kept"])})
            self.store.add_event("retention.conflict", job_id=job_id, data=data)
        self.store.add_event("retention.reclaimed", job_id=job_id, data=data)
        for event in self.ctx.events:
            self.store.add_event(event.pop("kind"), job_id=event.pop("job_id", None), data=event)
        self.ctx.events.clear()

    def _incomplete(self, retirement: rarch.Retirement, error: str) -> None:
        """Deletion could not finish (a permission, a flag): the journal keeps it
        for the next pass; the event is written once per retirement."""
        job_id = retirement.job_id
        self.progress["in_flight"].append(job_id)
        self.errors.append({"job_id": job_id, "error": f"reclaim: {error}"[:500]})
        if retirement.journal is not None and not retirement.journal.get("incomplete_reported"):
            self.store.add_event("retention.reclaim_incomplete", job_id=job_id, data={"error": error[:500]})
            try:
                retirement.save(incomplete_reported=True)
            except OSError:
                pass

    def _rollback(self, retirement: rarch.Retirement, reason: str, seconds: float, detail: str) -> None:
        """Put the job back and defer it. The archive built so far is kept (an
        idle cache), so the next attempt reads only what changed, unless the
        job is in use again; an error defers it longer each time it repeats
        (review of a9a6cbf4, N10: a dropped cache re-archived the whole tree
        after every persistent error)."""
        job_id = retirement.job_id
        self.acted += 1
        self.state.sliced.pop(job_id, None)
        failures = int((retirement.journal or {}).get("failures") or 0)
        if seconds == rarch.DEFER_ERROR_S:
            failures += 1
            seconds = min(rarch.DEFER_ERROR_MAX_S, rarch.DEFER_ERROR_S * 2 ** (failures - 1))
        keep_cache = not reason.startswith(_IN_USE_AGAIN)
        try:
            if retirement.journal is not None:
                report = retirement.rollback(reason + (f": {detail}" if detail else ""), keep_cache=keep_cache,
                                             failures=failures, defer_until=time.time() + seconds)
                if report.get("kept"):
                    self.progress["in_flight"].append(job_id)
            else:
                with self.store.transaction("retention.rolled_back", job_id=job_id, data={"reason": reason}) as conn:
                    conn.execute("DELETE FROM leases WHERE holder=?", (f"retention:{job_id}",))
                try:
                    os.rmdir(retirement.work)             # made by `begin` before it refused
                except OSError:
                    pass
        except (OSError, ValueError, RuntimeError) as exc:
            self.errors.append({"job_id": job_id, "error": f"rollback failed: {type(exc).__name__}: {exc}"})
        self.state.defer(job_id, seconds, reason, self.clock())
        self.progress["deferred"][job_id] = reason + (f": {detail}" if detail else "")


def _stamped(journal: dict[str, Any] | None, key: str) -> int:
    """A journal's stamp (`rarch.STAMPS`); 0 for one written before stamps
    existed, which a listing started in this pass necessarily follows."""
    value = (journal or {}).get(key)
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


#: Rollback reasons after which the job is in use again: its cache is dropped.
_IN_USE_AGAIN = ("pinned", "rows kept changing", "retire lease lost", "worktree lease lost")


def _utc() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")
