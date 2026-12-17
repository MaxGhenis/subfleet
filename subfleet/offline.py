"""Read-only view of the store for when the daemon is down (C-17.5).

`runs`, `runs show`, `status`, and `kill` keep working without a daemon. Reads
go through a `mode=ro` URI so this process can never write the store (C-3.4);
offline `kill` is the one side effect, and it signals only a recorded process
group whose identity it has verified (C-5.3, C-5.4). Anything it cannot verify
it refuses with the reason rather than signalling a pid that may have been
recycled.
"""

from __future__ import annotations

import contextlib
import json
import os
import signal
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .alerts import LATCH_QUERY, active_alerts, load_latches
from .client import same_process
from .contracts import READING_TTL_S, Exit, JobState
from . import activity as job_activity
from . import bumps, retention_keeps, task_holds
from .policy import PolicyError, admission_settings, load_policy
from .protocol import CALLER_ATTRIBUTION_KEYS
from .quota_projection import weekly_projections
from .review_record import stored_review_result
from .status_json import closure_row, shown_decision
from .store import SCHEMA_VERSION as KNOWN_SCHEMA_VERSION
from .store import WEEKLY_HISTORY_SQL, cancel_info, job_flags, notice_rows, public_job, shell_flags, weekly_history_params

STORE_NAME = "state.sqlite3"
RECEIPTS = ("start", "exit")            # C-5.2 receipts beside the store (C-17.5)
LIVE_JOB_STATES = ("queued", "running", "waiting")
LIVE_ATTEMPT_STATES = ("reserved", "starting", "running", "finalizing")


class SchemaTooNew(Exception):
    """The store was written by a newer subfleet than this one (C-3.5)."""

    code = Exit.OPERATIONAL

    def __init__(self, found: int, known: int = KNOWN_SCHEMA_VERSION):
        super().__init__(f"the store is at schema version {found}; this CLI knows "
                         f"version {known}")
        self.found, self.known = found, known
        self.fix = "upgrade subfleet, or let the daemon that wrote it act"


class OfflineUnavailable(Exception):
    """No readable store, so offline mode has nothing to answer from."""

    code = Exit.DAEMON_UNAVAILABLE

    def __init__(self, message: str, fix: str = "subfleet daemon start"):
        super().__init__(message)
        self.fix = fix


def _parse_ts(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    text = value.replace("Z", "+00:00")
    try:
        stamp = datetime.fromisoformat(text)
    except ValueError:
        return None
    return stamp if stamp.tzinfo else stamp.replace(tzinfo=timezone.utc)


def _duration_s(started: Any, finished: Any) -> float | None:
    begin, end = _parse_ts(started), _parse_ts(finished)
    if begin is None:
        return None
    end = end or datetime.now(timezone.utc)
    return max(0.0, (end - begin).total_seconds())


def age_adjusted_label(label: Any, observed_at: Any, *, now: datetime | None = None) -> Any:
    """C-9.1: a `provider` reading beyond `reading_ttl_s` is `stale-provider`.

    The stored label records what the reading was when the daemon wrote it.
    Offline the same row may be hours old, and a stale one must be marked.
    """
    if label != "provider":
        return label
    observed = _parse_ts(observed_at)
    if observed is None:
        return "stale-provider"
    age = ((now if now is not None else datetime.now(timezone.utc)) - observed).total_seconds()
    return "provider" if age <= READING_TTL_S else "stale-provider"


class Offline:
    """Read-only access to `<state root>/state.sqlite3` (C-3.4, C-17.5)."""

    def __init__(self, root: Path | str):
        self.root = Path(root).expanduser()
        self.newer_schema: int | None = None      # set on the first read (C-3.5)
        self._version_checked = False

    @property
    def store_path(self) -> Path:
        return self.root / STORE_NAME

    @contextlib.contextmanager
    def reading(self):
        """A read-only connection that is always closed, with clean failures."""
        conn = self.connect()
        try:
            # One read transaction per call: the daemon may be writing this WAL
            # store, and a job row must not disagree with its own attempts.
            conn.execute("BEGIN")
            if not self._version_checked:
                self._version_checked = True
                self.schema_version(conn)         # records a newer store (C-3.5)
            yield conn
        except sqlite3.Error as exc:
            raise OfflineUnavailable(
                f"cannot read {self.store_path}: {exc}") from exc
        finally:
            with contextlib.suppress(sqlite3.Error):
                conn.rollback()
            conn.close()

    def connect(self) -> sqlite3.Connection:
        if not self.store_path.exists():
            raise OfflineUnavailable(
                f"no daemon and no store at {self.store_path}")
        absolute = Path(os.path.abspath(self.store_path))
        uri = f"file:{absolute.as_uri().removeprefix('file:')}?mode=ro"
        try:
            conn = sqlite3.connect(uri, uri=True, timeout=5.0)
        except sqlite3.Error as exc:
            raise OfflineUnavailable(f"cannot read {self.store_path}: {exc}") from exc
        conn.row_factory = sqlite3.Row
        conn.isolation_level = None      # explicit BEGIN, see reading()
        return conn

    # --- helpers -------------------------------------------------------------

    @staticmethod
    def _tables(conn: sqlite3.Connection) -> set[str]:
        rows = conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()
        return {row["name"] for row in rows}

    def schema_version(self, conn: sqlite3.Connection) -> int | None:
        if "schema_version" not in self._tables(conn):
            return None
        row = conn.execute("SELECT MAX(version) AS v FROM schema_version").fetchone()
        version = None if row is None else row["v"]
        if isinstance(version, int) and version > KNOWN_SCHEMA_VERSION:
            self.newer_schema = version
        return version



    # --- receipts (C-2.3, C-5.2, C-17.5) ------------------------------------

    def attempt_dir(self, job_id: str, seq: Any) -> Path:
        return self.root / "jobs" / job_id / f"a{seq}"

    def receipts(self, job_id: str, seq: Any) -> dict[str, Any]:
        """`start.json` and `exit.json` for one attempt.

        C-17.5 makes the receipts part of what offline mode reads: the daemon
        may have died between a guardian writing `exit.json` and the row being
        finalized, and only the file says so.
        """
        directory = self.attempt_dir(job_id, seq)
        found: dict[str, Any] = {}
        for name in RECEIPTS:
            try:
                data = json.loads((directory / f"{name}.json").read_text())
            except (OSError, json.JSONDecodeError, ValueError):
                continue
            if isinstance(data, dict):
                found[name] = data
        return found

    # --- runs (C-17.1, C-17.5) ----------------------------------------------

    _JOB_SELECT = """
        SELECT j.*,
               a.attempt_id      AS attempt_id,
               a.seq             AS attempt_seq,
               a.lane_id         AS lane_id,
               a.model_requested AS model_requested,
               a.model_served    AS model_served,
               a.state           AS attempt_state,
               a.rc              AS attempt_rc,
               a.outcome_class   AS outcome_class,
               a.guardian_pid    AS guardian_pid,
               a.child_pid       AS child_pid,
               a.pgid            AS pgid,
               a.boot_id         AS boot_id,
               a.proc_start      AS proc_start,
               a.attestation     AS attestation,
               accepted_review.evidence_json AS _review_evidence_json,
               l.provider        AS provider,
               l.account_key     AS account_key,
               (SELECT SUM(bytes) FROM artifacts
                  WHERE artifacts.attempt_id = a.attempt_id
                    AND artifacts.role = 'deliverable') AS out_bytes
          FROM jobs j
          LEFT JOIN attempts a
                 ON a.attempt_id = (SELECT attempt_id FROM attempts
                                     WHERE attempts.job_id = j.job_id
                                     ORDER BY seq DESC LIMIT 1)
          LEFT JOIN lanes l ON l.lane_id = a.lane_id
          LEFT JOIN attempts accepted_review
                 ON accepted_review.attempt_id = j.accepted_attempt_id
                AND j.task = 'review'
    """

    def _stall_notice_s(self) -> int | None:
        path = self.root / "policy.json"
        try:
            policy = load_policy(path) if path.exists() else {}
        except (PolicyError, OSError, RecursionError):
            return None  # an unreadable policy might have disabled notices
        return admission_settings(policy)["stall_notice_s"]

    def _annotate_jobs(self, jobs: list[dict]) -> None:
        with self.reading() as conn:
            live = [dict(row) for row in conn.execute(job_activity.LIVE)]
        job_activity.annotate_jobs(self.root, jobs, live, self._stall_notice_s() if live else None)

    def list_jobs(self, *, session: str | None = None, running: bool = False,
                  last: int = 20, kind: str | None = None, include_turns: bool = False,
                  request_id: str | None = None, activity: bool = False) -> list[dict[str, Any]]:
        jobs = self._ledger(session=session, running=running, last=last, kind=kind,
                            include_turns=include_turns, request_id=request_id)
        if activity:
            self._annotate_jobs(jobs)
        return jobs

    def _ledger(self, *, session: str | None = None, running: bool = False,
                last: int = 20, kind: str | None = None, include_turns: bool = False,
                request_id: str | None = None) -> list[dict[str, Any]]:
        """The ledger as the daemon's `list` op answers it (C-17.5, C-26.12, C-16.3):
        turn jobs only when `kind` names them or `include_turns` is set; with
        `request_id`, only the job carrying it, whatever its kind."""
        where, params = [], []
        if request_id is not None:                      # C-16.3's lookup
            where.append("j.request_id = ?")
            params.append(request_id)
        if session:
            where.append("j.caller_session = ?")
            params.append(session)
        if kind is not None:
            where.append("j.kind = ?")
            params.append(kind)
        elif not include_turns and request_id is None:
            where.append("COALESCE(j.kind, '') <> 'turn'")
        if running:
            placeholders = ",".join("?" for _ in LIVE_JOB_STATES)
            where.append(f"j.state IN ({placeholders})")
            params.extend(LIVE_JOB_STATES)
        sql = self._JOB_SELECT
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY j.created_at DESC, j.job_id DESC"
        if last and last > 0:
            sql += " LIMIT ?"
            params.append(int(last))
        with self.reading() as conn:
            rows = conn.execute(sql, params).fetchall()
        jobs = [self._job_dict(row) for row in rows]
        for job in jobs:
            if job.get("state") in LIVE_JOB_STATES and job.get("attempt_seq"):
                job["receipts"] = self.receipts(job["job_id"], job["attempt_seq"])
        return jobs

    def show_job(self, job_id: str, *, activity: bool = False) -> dict[str, Any]:
        with self.reading() as conn:
            row = conn.execute(self._JOB_SELECT + " WHERE j.job_id = ?",
                               (job_id,)).fetchone()
            if row is None:
                raise LookupError(f"no job {job_id!r} in {self.store_path}")
            job = self._job_dict(row)
            cancel = conn.execute("SELECT ts,data_json FROM events WHERE job_id=? "
                                  "AND kind='job.cancel_requested' AND event_id>COALESCE((SELECT MAX(event_id) "
                                  "FROM events WHERE job_id=? AND kind='job.wall_cancel_superseded'),0) "
                                  "ORDER BY event_id DESC LIMIT 1", (job_id, job_id)).fetchone()
            job["cancel"] = cancel_info(cancel["ts"], cancel["data_json"]) if cancel and job["cancel_requested_at"] else None
            query = job_activity.SHOW if activity else "SELECT * FROM attempts WHERE job_id=? ORDER BY seq"
            job["attempts"] = [shell_flags(item) for item in conn.execute(query, (job_id,))]
            ids = [attempt["attempt_id"] for attempt in job["attempts"]]
            job["artifacts"] = []
            if ids:
                marks = ",".join("?" for _ in ids)
                job["artifacts"] = [dict(item) for item in conn.execute(
                    f"SELECT * FROM artifacts WHERE attempt_id IN ({marks})"
                    " ORDER BY artifact_id", ids)]
            # C-8.2: the deliverable is the accepted attempt's, not the first
            # attempt's; a job that failed once and then succeeded has both.
            accepted = job.get("accepted_attempt_id") or (
                ids[-1] if ids else None)
            job["artifacts"].sort(
                key=lambda item: item.get("attempt_id") != accepted)
            job["notices"] = [dict(item) for item in conn.execute(
                "SELECT * FROM notices WHERE job_id = ? ORDER BY notice_id", (job_id,))]
            submitted = conn.execute("SELECT data_json FROM events WHERE job_id=? AND +kind='job.submitted' "
                                     "ORDER BY event_id LIMIT 1", (job_id,)).fetchone()
            try:
                submission = json.loads(submitted["data_json"] or "{}") if submitted else {}
            except (json.JSONDecodeError, TypeError):
                submission = {}
            if not isinstance(submission, dict):
                submission = {}
            job["uncommitted"] = submission.get("uncommitted")
            if "retention_keeps" in self._tables(conn):
                keep = conn.execute(retention_keeps.SHOW, (job_id,)).fetchone()
                if keep:
                    job["retention_keep"] = dict(keep)
            job.update({key: submission[key] for key in CALLER_ATTRIBUTION_KEYS if key in submission})
            job["pushes"] = ([dict(item) for item in conn.execute(
                "SELECT * FROM job_pushes WHERE job_id=?", (job_id,))]
                if conn.execute("SELECT 1 FROM sqlite_master WHERE name='job_pushes'").fetchone() else [])
            decisions = conn.execute(
                "SELECT decision_json FROM decisions WHERE job_id = ?"
                " ORDER BY evaluated_at DESC, decision_id DESC LIMIT 1",
                (job_id,)).fetchone()
        job["decision"] = shown_decision(decisions)
        for attempt in job["attempts"]:
            attempt["receipts"] = self.receipts(job_id, attempt.get("seq"))
            if attempt["attempt_id"] == job["attempt_id"]:
                job["receipts"] = attempt["receipts"]
        if activity:
            job_activity.annotate_show(self.root, job["attempts"], self._stall_notice_s())
        # A deliverable the daemon wrote but has not yet recorded as an artifact
        # is still on disk; C-17.5 says offline mode reads the receipts too.
        if job["attempts"]:
            latest = job["attempts"][-1]
            directory = self.attempt_dir(job_id, latest.get("seq"))
            for role, name in (("deliverable", "deliverable.md"),
                               ("stderr", "stderr"), ("stdout", "stdout")):
                candidate = directory / name
                recorded = any(item.get("role") == role
                               for item in job.get("artifacts") or [])
                if not recorded and candidate.exists():
                    job[f"{role}_path"] = str(candidate)
        job["offline"] = True
        return job

    @staticmethod
    def _job_dict(row: sqlite3.Row) -> dict[str, Any]:
        # The daemon's boolean launch fields (C-12.4), for `show` and `list` alike
        # (#221 review r1b, P3-4): offline JSON gave 1 where the daemon gave true.
        # D-QOS-BOOKED1: and a job's requested provider QoS, `utility` from a store before the column.
        job = job_flags({key: row[key] for key in row.keys()})
        job["review"] = stored_review_result(job, job.pop("_review_evidence_json", None))
        job["duration_s"] = _duration_s(job.get("started_at"), job.get("finished_at"))
        job["model"] = job.get("model_served") or job.get("model_requested")
        job["family"] = job.get("provider")
        job["lane"] = job.get("lane_id")
        job["id"] = job.get("job_id")
        try:
            job["exclusions"] = json.loads(job.get("exclusions") or "[]")
        except (json.JSONDecodeError, TypeError):
            job["exclusions"] = []
        return public_job(job)

    # --- status (C-17.1) -----------------------------------------------------

    def lanes(self) -> list[dict[str, Any]]:
        """The lane roster alone (C-17.5), for checks that need no job history."""
        with self.reading() as conn:
            if "lanes" not in self._tables(conn):
                return []
            return [dict(row) for row in conn.execute(
                "SELECT * FROM lanes ORDER BY lane_id")]

    def status(self, *, activity: bool = False) -> dict[str, Any]:
        at = datetime.now(timezone.utc)
        with self.reading() as conn:
            tables = self._tables(conn)
            lanes = [dict(row) for row in conn.execute(
                "SELECT * FROM lanes ORDER BY lane_id")] if "lanes" in tables else []
            readings = [dict(row) for row in conn.execute(
                """SELECT r.* FROM readings r
                    WHERE r.reading_id = (SELECT x.reading_id FROM readings x
                                           WHERE x.lane_id = r.lane_id
                                             AND x.scope = r.scope
                                             AND x.window = r.window
                                           ORDER BY x.observed_at DESC,
                                                    x.reading_id DESC
                                           LIMIT 1)
                    ORDER BY r.lane_id, r.window""")] if "readings" in tables else []
            # D-STATUS-SRC1: with `kind` and `note`, as `daemon.status` shows them.
            closures = [closure_row(dict(row)) for row in conn.execute(
                "SELECT * FROM closures WHERE released_at IS NULL"
                " ORDER BY lane_id, until_at")] if "closures" in tables else []
            weekly_samples = [dict(row) for row in conn.execute(
                WEEKLY_HISTORY_SQL, weekly_history_params(at))] if "readings" in tables else []
            in_flight: dict[str, int] = {}
            if "attempts" in tables:
                marks = ",".join("?" for _ in LIVE_ATTEMPT_STATES)
                for row in conn.execute(
                        f"SELECT lane_id, COUNT(*) AS n FROM attempts"
                        f" WHERE state IN ({marks}) GROUP BY lane_id",
                        LIVE_ATTEMPT_STATES):
                    in_flight[row["lane_id"]] = row["n"]
            restricted = []
            if "attempts" in tables and "capability" in {row["name"] for row in conn.execute("PRAGMA table_info(attempts)")}:
                from .store import RESTRICTED_RUNS_SQL, restricted_window
                restricted = [row["job_id"] for row in conn.execute(RESTRICTED_RUNS_SQL, restricted_window(at))]
            version = self.schema_version(conn)
            keeps = conn.execute(retention_keeps.COUNT).fetchone()["n"] if "retention_keeps" in tables else 0
            # C-18.4: the alerts in force, from their latches, in the words they
            # last fired with (no cycle runs without the daemon).
            latches = (load_latches(conn.execute(LATCH_QUERY).fetchall())
                       if "events" in tables else {})
            # C-11.10: the operator's task holds in force, read as the daemon reads them.
            holds = (task_holds.in_force([dict(row) for row in conn.execute(
                task_holds.ROWS_SQL, task_holds.ROWS_PARAMS)], at) if "leases" in tables else {})
            if "leases" in tables:
                holds.update(task_holds.in_force([dict(row) for row in conn.execute(
                    task_holds.ROWS_SQL, task_holds.SANDBOX_ROWS_PARAMS)], at))
            # Each hold's count of the jobs it keeps waiting, over every row: the job list
            # below shows 50, and a count read from it would stop there (C-17.4).
            held_jobs = (task_holds.waiting_counts(conn.execute(task_holds.WAITING_SQL).fetchall())
                         if holds and "jobs" in tables else {})
            live_bumps = (bumps.listing(conn.execute, at.isoformat(timespec="seconds").replace("+00:00", "Z"))
                          if {"leases", "jobs", "events"} <= tables else [])
        for lane in lanes:
            lane["in_flight"] = in_flight.get(lane.get("lane_id"), 0)
        for reading in readings:
            reading["label"] = age_adjusted_label(reading.get("label"),
                                                  reading.get("observed_at"), now=at)
        for lane in lanes:
            lane["weekly_projections"] = weekly_projections(
                {**lane, "readings": [row for row in readings if row["lane_id"] == lane["lane_id"]]},
                now=at, samples=weekly_samples)
        running = self._ledger(running=True, last=50)
        turns = self._ledger(running=True, last=50, kind="turn")
        if activity:
            self._annotate_jobs(running + turns)
        return {
            "offline": True,
            "now": at.isoformat().replace("+00:00", "Z"),
            "state_root": str(self.root),
            "schema_version": version,
            "restricted_runs_24h": restricted,
            "retention_keeps": keeps,
            "lanes": lanes,
            "readings": readings,
            "weekly_samples": weekly_samples,
            "closures": closures,
            "running": running,
            # C-26.12: conversations' turns, counted apart from detached work.
            "turns": turns,
            "alerts": active_alerts(latches),
            "claude_cards": self._cards_view(),     # C-9.10: the last snapshot the daemon wrote
            "task_holds": task_holds.listing(holds, waiting=held_jobs),
            "bumps": live_bumps,
        }

    def _cards_view(self) -> dict[str, Any]:
        from . import claude_cards
        try:
            policy = load_policy(self.root / "policy.json")
        except (PolicyError, OSError):
            policy = {}
        if not claude_cards.settings(policy)["enabled"]:
            return {"read_at": None, "accounts": [], "warnings": [], "disabled": True}
        try:
            return claude_cards.load_view(self.root, policy, datetime.now(timezone.utc))
        except Exception as exc:                    # noqa: BLE001 - status never fails on this section
            return {"read_at": None, "accounts": [], "warnings": [], "error_type": type(exc).__name__}

    def notices(self, session_id: str | None = None, *, resolved: bool = False) -> list[dict[str, Any]]:
        """C-15.8: `notices` with no daemon; the same rows `notice.list` returns."""
        with self.reading() as conn:
            return notice_rows(lambda sql, params: conn.execute(sql, params).fetchall(),
                               session_id, resolved=resolved)

    # --- kill (C-17.5, C-5.3, C-5.4) ----------------------------------------

    def _cancel_target(self, job_id: str) -> tuple[str, dict | None]:
        """Read only the job state and latest live identity in one snapshot."""
        with self.reading() as conn:
            version = self.schema_version(conn)
            if isinstance(version, int) and version > KNOWN_SCHEMA_VERSION:
                raise SchemaTooNew(version)
            job = conn.execute("SELECT state FROM jobs WHERE job_id=?", (job_id,)).fetchone()
            if job is None:
                raise LookupError(f"no job {job_id!r} in {self.store_path}")
            marks = ",".join("?" for _ in LIVE_ATTEMPT_STATES)
            attempt = conn.execute(
                "SELECT attempt_id,seq,pgid,guardian_pid,boot_id,proc_start FROM attempts "
                f"WHERE job_id=? AND state IN ({marks}) ORDER BY seq DESC LIMIT 1",
                (job_id, *LIVE_ATTEMPT_STATES)).fetchone()
        return job["state"], dict(attempt) if attempt else None

    def kill(self, job_id: str, *, sig: int = signal.SIGTERM) -> dict[str, Any]:
        """Signal the recorded pgid, but only on a verified identity.

        Returns a record of what happened. `signalled` is the only outcome that
        touched a process; everything else is a refusal that names its reason,
        because the store is read-only here and a recycled pid cannot be undone.
        """
        state, attempt = self._cancel_target(job_id)
        if state in {s.value for s in JobState if s.terminal}:
            return {"job_id": job_id, "action": "already-finished", "state": state,
                    "reason": f"job is {state}"}
        if not attempt:
            return {"job_id": job_id, "action": "refused", "state": state,
                    "reason": "no live attempt is recorded for this job"}
        receipt = self.receipts(job_id, attempt.get("seq")).get("exit")
        if receipt is not None:
            return {"job_id": job_id, "action": "already-exited", "state": state,
                    "attempt_id": attempt.get("attempt_id"),
                    "rc": receipt.get("rc"), "signal": receipt.get("signal"),
                    "reason": (f"the attempt already exited with rc "
                               f"{receipt.get('rc')} per its exit.json; there is "
                               f"nothing to signal, the daemon will finalize it")}
        pgid, pid = attempt.get("pgid"), attempt.get("guardian_pid")
        if not pgid or not pid:
            return {"job_id": job_id, "action": "refused", "state": state,
                    "attempt_id": attempt.get("attempt_id"),
                    "reason": "the attempt has no recorded pgid and guardian pid yet"}
        if int(pgid) != int(pid):
            return {"job_id": job_id, "action": "refused", "state": state,
                    "attempt_id": attempt.get("attempt_id"), "pid": pid, "pgid": pgid,
                    "reason": (f"the recorded pgid {pgid} is not led by the recorded "
                               f"guardian pid {pid}; C-5.1 makes the guardian its own "
                               f"group leader, so this row cannot be verified (C-5.4)")}
        identity = same_process(pid, attempt.get("boot_id"), attempt.get("proc_start"))
        if identity is False:
            return {"job_id": job_id, "action": "already-dead", "state": state,
                    "attempt_id": attempt.get("attempt_id"), "pid": pid, "pgid": pgid,
                    "reason": f"guardian pid {pid} is gone; the daemon will finalize it"}
        if identity is None:
            return {"job_id": job_id, "action": "refused", "state": state,
                    "attempt_id": attempt.get("attempt_id"), "pid": pid, "pgid": pgid,
                    "reason": (f"cannot verify that pid {pid} is still the recorded "
                               "guardian (C-5.3); refusing to signal a pid that may "
                               "have been recycled")}
        try:
            os.killpg(int(pgid), sig)
        except (OSError, OverflowError, ValueError) as exc:
            return {"job_id": job_id, "action": "failed", "state": state,
                    "attempt_id": attempt.get("attempt_id"), "pid": pid, "pgid": pgid,
                    "reason": f"killpg({pgid}) failed: {exc}"}
        return {"job_id": job_id, "action": "signalled", "state": state,
                "attempt_id": attempt.get("attempt_id"), "pid": pid, "pgid": pgid,
                "signal": int(sig),
                "reason": ("signalled the recorded process group; the row stays as it "
                           "is until a daemon reconciles it")}
