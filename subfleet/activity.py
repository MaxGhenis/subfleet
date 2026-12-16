"""C-6.27: per-read provider activity and advisory stall qualifiers."""

from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import BinaryIO

from . import procs
from .contracts import attempt_dir
from .conversations import peers
from .quota_projection import instant
from .state_files import open_no_links

TAIL_BYTES = 64 * 1024
LIVE_STATES = ("starting", "running", "finalizing")

# Restrict fleet reads to the partial attempts_live index. Never fetch the
# ledger's evidence blobs or widen the capacity snapshot used by admission.
_ATTEMPTS = (
    "SELECT a.attempt_id,a.job_id,a.seq,a.state,a.guardian_pid,a.child_pid,a.pgid,"
    "a.started_at,a.finished_at,a.native_session_id,a.transcript_path,l.provider,l.home AS lane_home "
    "FROM attempts a LEFT JOIN lanes l USING(lane_id) ")
LIVE = (_ATTEMPTS + "WHERE a.state IN ('reserved','starting','running','finalizing') "
        "AND a.state<>'reserved'")
FOR_JOB = _ATTEMPTS + "WHERE a.job_id=? ORDER BY a.seq"
SHOW = ("SELECT a.*,l.provider,l.home AS lane_home FROM attempts a LEFT JOIN lanes l USING(lane_id) "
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


def _tail(stream: BinaryIO, size: int) -> bytes:
    start = max(0, size - TAIL_BYTES)
    stream.seek(start)
    tail = stream.read(size - start)
    return tail.partition(b"\n")[2] if start else tail  # discard a potentially split record


def _codex(directory: Path) -> datetime:
    # Exec and app-server write stdout. An explicit stream takes precedence,
    # just as in adapters.base.stream_path. Only absence permits fallback.
    try:
        stream = open_no_links(directory / "stream.jsonl")
    except FileNotFoundError:
        stream = open_no_links(directory / "stdout")
    with stream:
        info = os.fstat(stream.fileno())
        tail = _tail(stream, info.st_size)
    failures = 0
    for line in reversed(tail.splitlines()):
        if not line.startswith(b"{"):
            continue
        try:
            event = json.loads(line)
        except (ValueError, RecursionError):
            failures += 1
            if failures == 64:
                break
            continue
        if isinstance(event, dict):
            stamp = _event_time(event)
            if stamp is not None:
                return stamp
            break  # the newest event is untimed, even if an older one was timed
    return datetime.fromtimestamp(info.st_mtime, timezone.utc)


def _claude(directory: Path, attempt: dict) -> datetime | None:
    # Only the store can identify the lane home and native session. The
    # launch record supplies a candidate path, never its own trust boundary.
    home = attempt.get("lane_home")
    session = attempt.get("native_session_id")
    if not home or not Path(home).is_absolute() or not session:
        return None
    path = attempt.get("transcript_path")
    if not path:
        with open_no_links(directory / "launch.json") as launch:
            if os.fstat(launch.fileno()).st_size > TAIL_BYTES:
                return None
            record = json.loads(launch.read(TAIL_BYTES))
        notes = record.get("notes") if isinstance(record, dict) else None
        if not isinstance(notes, dict):
            return None
        path = notes.get("transcript_path")
    if not isinstance(path, str):
        return None
    candidate = Path(path)
    if (not candidate.is_relative_to(Path(home) / "projects") or ".." in candidate.parts
            or candidate.suffix != ".jsonl" or candidate.stem != session):
        return None
    with open_no_links(candidate) as transcript:
        tail = _tail(transcript, os.fstat(transcript.fileno()).st_size)
    for line in reversed(tail.split(b"\n")):
        if not line.lstrip().startswith(b"{"):
            continue
        try:
            record = json.loads(line)
            if isinstance(record, dict) and isinstance(record.get("timestamp"), str):
                return instant(record["timestamp"])
        except (ValueError, OverflowError, RecursionError):
            continue  # a partial record or unreadable timestamp
    return None


def _last_activity(root: Path, attempt: dict) -> tuple[datetime | None, str]:
    directory = attempt_dir(root, attempt["job_id"], attempt["seq"])
    try:
        # A guardian may have exited before the store caught up. Check only
        # for the receipt's presence, without reading its contents.
        try:
            with open_no_links(directory / "exit.json"):
                return None, "ended"
        except FileNotFoundError:
            pass
        if attempt["provider"] == "codex":
            stamp, source = _codex(directory), "codex-stream"
        elif attempt["provider"] == "claude":
            stamp, source = _claude(directory, attempt), "claude-transcript"
        else:
            return None, "none"
        if stamp is not None:
            if attempt.get("started_at"):
                stamp = max(stamp, instant(attempt["started_at"]))
            return stamp, source
    except (OSError, ValueError, OverflowError, RecursionError):
        pass  # a missing, pruned or unreadable file says nothing about progress
    return None, "none"


def _persistent_helper(provider: procs.KernelProcess, child: procs.KernelProcess) -> bool:
    # Codex's code-mode host starts beside the provider and stays for the
    # turn. An early shell can stay just as long. Compare only this pair.
    if child.ppid != provider.pid:
        return False
    if not provider.proc_start or not child.proc_start:
        return False
    fmt = "%a %b %d %H:%M:%S %Y"  # Darwin.process renders both in UTC
    try:
        delay = datetime.strptime(child.proc_start, fmt) - datetime.strptime(provider.proc_start, fmt)
    except ValueError:
        return False
    if not 0 <= delay.total_seconds() <= 60:
        return False

    def directory(pid: int) -> str | None:
        path = peers.executable_path(pid)
        if not path or not os.path.isabs(path) or "\ufffd" in path:  # lossy decoding
            return None
        return os.path.dirname(os.path.realpath(path, strict=True))

    folder = directory(provider.pid)
    return folder is not None and directory(child.pid) == folder


def _alone(table: procs.OperatorProcesses, attempt: dict) -> bool:
    try:
        if attempt["child_pid"]:
            provider = table.live_record(attempt["child_pid"])
        else:
            # The guardian normally records child_pid only in exit.json.
            candidates = [record for pid in table.children.get(attempt["guardian_pid"], ())
                          if (record := table.live_record(pid)) is not None]
            if len(candidates) != 1:
                return False
            provider = candidates[0]
        if provider is None:
            return False
        descendants = table.live_descendants(provider.pid)
        first = next(descendants, None)
        return first is None or (next(descendants, None) is None and _persistent_helper(provider, first))
    except (procs.InspectionError, OSError, OverflowError):
        # A denied read says nothing about other attempts in the snapshot.
        return False


def observations(root: Path, attempts: list[dict], threshold: int | None, *,
                 now: datetime | None = None) -> dict[str, dict]:
    """Share one lazy process listing and parent index across quiet attempts."""
    now = now or datetime.now(timezone.utc)
    result, quiet = {}, []
    for attempt in attempts:
        if attempt.get("finished_at") or "exit" in attempt.get("receipts", {}):
            stamp, source = None, "ended"
        elif attempt["state"] not in LIVE_STATES:
            stamp, source = None, "none" if attempt["state"] == "reserved" else "ended"
        else:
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
            table = procs.operator_processes()
        except (procs.InspectionError, OSError, OverflowError):
            return result
        for row in quiet:
            result[row["attempt_id"]]["stalled"] = _alone(table, row)
    return result


def annotate_jobs(root: Path, jobs: list[dict], live: list[dict], threshold: int | None) -> None:
    """Enrich only the returned job copies, skipping attempts outside this page."""
    by_job = {job["job_id"]: job for job in jobs if job["state"] == "running"}
    selected = []
    for row in live:
        job = by_job.get(row["job_id"])
        if job and job.get("attempt_id", row["attempt_id"]) == row["attempt_id"]:
            selected.append({**row, "receipts": job.get("receipts", {})})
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
        del row["lane_home"]
        row.update(readings[row["attempt_id"]])
