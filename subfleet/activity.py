"""C-6.25: per-read provider activity and advisory stall qualifiers."""

from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path

from . import procs
from .contracts import attempt_dir
from .quota_projection import instant
from .state_files import open_no_links

TAIL_BYTES = 64 * 1024

# Restrict fleet reads to the partial attempts_live index. Never fetch the
# ledger's evidence blobs or widen the capacity snapshot used by admission.
_ATTEMPTS = (
    "SELECT a.attempt_id,a.job_id,a.seq,a.state,a.guardian_pid,a.child_pid,a.pgid,"
    "a.transcript_path,l.provider FROM attempts a LEFT JOIN lanes l USING(lane_id) ")
RUNNING = (_ATTEMPTS + "WHERE a.state IN ('reserved','starting','running','finalizing') "
           "AND a.state='running'")
FOR_JOB = _ATTEMPTS + "WHERE a.job_id=? ORDER BY a.seq"
SHOW = ("SELECT a.*,l.provider FROM attempts a LEFT JOIN lanes l USING(lane_id) "
        "WHERE a.job_id=? ORDER BY a.seq")


def _event_time(event: dict) -> datetime | None:
    # App-server notifications may put their timestamp in params. Never
    # search arbitrary payloads (tool output, model text or quota resets).
    for record in (event, event.get("params")):
        if not isinstance(record, dict):
            continue
        for key in ("timestamp", "ts", "created_at", "createdAt"):
            value = record.get(key)
            try:
                if isinstance(value, str):
                    return instant(value)
                if type(value) in (int, float):
                    seconds = value / 1000 if value >= 10**12 else value
                    return datetime.fromtimestamp(seconds, timezone.utc)
            except (ValueError, OverflowError, OSError):
                continue
    return None


def _codex(directory: Path) -> datetime:
    # Exec and app-server write stdout. An explicit stream takes precedence,
    # just as in adapters.base.stream_path. Only absence permits fallback.
    try:
        stream = open_no_links(directory / "stream.jsonl")
    except FileNotFoundError:
        stream = open_no_links(directory / "stdout")
    with stream:
        info = os.fstat(stream.fileno())
        start = max(0, info.st_size - TAIL_BYTES)
        stream.seek(start)
        tail = stream.read(info.st_size - start)
    if start:
        tail = tail.partition(b"\n")[2]  # discard a potentially split event
    for line in reversed(tail.splitlines()):
        try:
            event = json.loads(line)
        except (ValueError, RecursionError):
            continue
        if isinstance(event, dict):
            stamp = _event_time(event)
            if stamp is not None:
                return stamp
            break  # the newest event is untimed, even if an older one was timed
    return datetime.fromtimestamp(info.st_mtime, timezone.utc)


def _claude(directory: Path, attempt: dict) -> datetime | None:
    # The store learns the transcript path at finalization. During a run
    # the launch record is the one file we read. The transcript needs stat only.
    path = attempt.get("transcript_path")
    offset = 0
    if not path:
        with open_no_links(directory / "launch.json") as launch:
            if os.fstat(launch.fileno()).st_size > TAIL_BYTES:
                return None
            record = json.loads(launch.read(TAIL_BYTES))
        notes = record.get("notes") if isinstance(record, dict) else None
        if not isinstance(notes, dict):
            return None
        path = notes.get("transcript_path")
        offset = notes.get("transcript_offset", 0)
    if not isinstance(path, str) or not Path(path).is_absolute():
        return None
    with open_no_links(Path(path)) as transcript:
        info = os.fstat(transcript.fileno())
    if isinstance(offset, int) and offset > 0 and info.st_size == offset:
        return None  # a resumed conversation has not written anything yet
    return datetime.fromtimestamp(info.st_mtime, timezone.utc)


def _last_activity(root: Path, attempt: dict) -> tuple[datetime | None, str]:
    directory = attempt_dir(root, attempt["job_id"], attempt["seq"])
    try:
        if attempt["provider"] == "codex":
            return _codex(directory), "codex-stream"
        if attempt["provider"] == "claude":
            stamp = _claude(directory, attempt)
            if stamp is not None:
                return stamp, "claude-transcript"
    except (OSError, ValueError, OverflowError, RecursionError):
        pass  # a missing, pruned or unreadable file says nothing about progress
    return None, "none"


def _alone(table: procs.ProcessTable, attempt: dict) -> bool:
    members = table.group(attempt["pgid"])
    guardian = attempt["guardian_pid"]
    provider = attempt["child_pid"]
    if provider:
        return not (members - {guardian, provider})
    if not guardian:
        return not (members - {attempt["pgid"]})
    # The guardian is the group leader. Only exit.json records child_pid,
    # so while running identify the provider as the guardian's direct child.
    others = members - {guardian}
    return not others or (len(others) == 1 and table.rows[next(iter(others))][0] == guardian)


def observations(root: Path, attempts: list[dict], threshold: int | None, *,
                 now: datetime | None = None) -> dict[str, dict]:
    """One independent observation per attempt, with one lazy group lookup."""
    now = now or datetime.now(timezone.utc)
    result, quiet = {}, []
    for attempt in attempts:
        stamp, source = _last_activity(root, attempt)
        result[attempt["attempt_id"]] = {
            "last_activity_at": stamp.isoformat().replace("+00:00", "Z") if stamp else None,
            "last_activity_source": source, "stalled": False,
        }
        if (threshold is not None and attempt["state"] == "running" and stamp is not None
                and (now - stamp).total_seconds() > threshold and (attempt["pgid"] or 0) > 1):
            quiet.append(attempt)
    if quiet:
        try:
            table = procs.operator_processes(groups={row["pgid"] for row in quiet})
        except procs.InspectionError:
            return result
        for row in quiet:
            result[row["attempt_id"]]["stalled"] = _alone(table, row)
    return result


def annotate_jobs(root: Path, jobs: list[dict], running: list[dict], threshold: int | None) -> None:
    """Enrich only the returned job copies, skipping attempts outside this page."""
    by_job = {job["job_id"]: job for job in jobs if job["state"] == "running"}
    selected = [row for row in running if row["job_id"] in by_job
                and by_job[row["job_id"]].get("attempt_id", row["attempt_id"]) == row["attempt_id"]]
    readings = observations(root, selected, threshold)
    for job in jobs:
        job["stalled"] = False
    for row in selected:
        by_job[row["job_id"]].update(readings[row["attempt_id"]])


def describe_attempts(root: Path, attempts: list[dict], threshold: int | None) -> list[dict]:
    """Small public records for why, without paths, pids or provider content."""
    readings = observations(root, attempts, threshold)
    return [{"attempt_id": row["attempt_id"], "seq": row["seq"], "state": row["state"],
             **readings[row["attempt_id"]]} for row in attempts]


def annotate_show(root: Path, attempts: list[dict], threshold: int | None) -> None:
    readings = observations(root, attempts, threshold)
    for row in attempts:
        del row["provider"]  # joined for this read only
        row.update(readings[row["attempt_id"]])
