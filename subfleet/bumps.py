"""C-6.25. A lease owns the lifetime of a bump, its grant event owns the explanation."""
from __future__ import annotations

import json
from datetime import datetime, timedelta
from typing import TYPE_CHECKING

from .adapters.base import AdapterError
from .policy import admission_settings

if TYPE_CHECKING:
    from .protocol import BumpArgs
    from .store import Store


# Drive the lookup from the indexed prefix, including when the job table is large.
_ROWS = """
    SELECT l.holder AS job_id, l.acquired_at AS bumped_at, l.expires_at, j.state
    FROM leases l LEFT JOIN jobs j ON j.job_id=l.holder
    WHERE l.lease_key GLOB 'bump:*'
"""
# As for job.submitted, +kind keeps each lookup on the events_job index.
_DETAILS = f"""
    SELECT b.*, (SELECT data_json FROM events WHERE job_id=b.job_id AND +kind='job.bumped'
                 ORDER BY event_id DESC LIMIT 1) AS grant_json
    FROM ({_ROWS}) b ORDER BY bumped_at, job_id
"""


def _ending(row, now: str) -> str | None:
    if row["expires_at"] <= now:
        return "expired"
    if row["state"] not in ("queued", "waiting", "running"):
        return "terminal"
    return None


def live_times(rows, now: str) -> dict[str, str]:
    return {row["job_id"]: row["bumped_at"] for row in rows if not _ending(row, now)}


def listing(query, now: str) -> list[dict]:
    """Live grants for status and why. A read never sweeps expired rows."""
    result = []
    for row in query(_DETAILS):
        if not _ending(row, now):
            grant = json.loads(row["grant_json"] or "{}")
            result.append(dict(job_id=row["job_id"], bumped_at=row["bumped_at"], expires_at=row["expires_at"],
                               caller_session=grant.get("caller_session"), reason=grant.get("reason")))
    return result


def _remove(tx, job_id: str, now: str, cause: str, caller: str | None = None, *,
            granted: str | None = None) -> None:
    # Admission reads outside the writer. A grant that replaced a stale row
    # between that read and this delete must survive, with no spurious event.
    deleted = tx.execute("DELETE FROM leases WHERE lease_key=? AND (? IS NULL OR acquired_at=?)",
                         ("bump:" + job_id, granted, granted))
    if not deleted.rowcount:
        return
    tx.execute("INSERT INTO events(ts,kind,job_id,data_json) VALUES (?,'job.bump_cleared',?,?)",
               (now, job_id, json.dumps({"cause": cause, "caller_session": caller})))


def times(store: Store, now: str, *, sweep: bool) -> dict[str, str]:
    """One indexed read per detached pass. Only admission sweeps ended rows."""
    rows = store.query(_ROWS)
    active = live_times(rows, now)
    if sweep and len(active) != len(rows):
        with store.transaction(None) as tx:
            for row in rows:
                if cause := _ending(row, now):
                    _remove(tx, row["job_id"], now, cause, granted=row["bumped_at"])
    return active


def change(store: Store, policy: dict, args: BumpArgs, clock) -> dict:
    caller = args.caller_session.strip() if isinstance(args.caller_session, str) else ""
    allowed = admission_settings(policy)["bump_callers"] or ()
    if not caller or caller.lower() not in {item.strip().lower() for item in allowed}:
        raise AdapterError("bump: this caller is not allowed by admission.bump_callers", reason="bump-not-allowed")
    if (not isinstance(args.job_id, str) or not isinstance(args.clear, bool)
            or args.reason is not None and (not isinstance(args.reason, str) or len(args.reason) > 500)):
        raise AdapterError("bump requires a job id, boolean clear and optional reason up to 500 characters",
                           code=2, reason="invalid-args")
    job_id = args.job_id
    # BEGIN IMMEDIATE serializes eligibility, cap, grant and event. An unchanged
    # request writes nothing, including no extra audit record.
    with store.transaction(None, job_id=job_id) as tx:
        now = clock()
        job = tx.execute("SELECT kind,state FROM jobs WHERE job_id=?", (job_id,)).fetchone()
        if not job:
            raise AdapterError("bump: no such job", reason="bump-unknown-job")
        live = {row["job_id"]: row for row in listing(tx.execute, now)}
        if args.clear:
            if job_id in live:
                _remove(tx, job_id, now, "clear", caller)
            return {"job_id": job_id, "cleared": job_id in live}
        if job_id in live:
            return live[job_id]
        if job["state"] not in ("queued", "waiting") or job["kind"] == "turn":
            raise AdapterError("bump: only a queued or waiting detached job can be bumped", reason="bump-not-waiting")
        if len(live) >= 2:
            raise AdapterError("bump: two jobs already have live priority bumps", reason="bump-cap")
        key = "bump:" + job_id
        _remove(tx, job_id, now, "expired")
        expires = (datetime.fromisoformat(now) + timedelta(hours=2)).isoformat().replace("+00:00", "Z")
        grant = dict(job_id=job_id, caller_session=caller, reason=args.reason, bumped_at=now, expires_at=expires)
        tx.execute("INSERT INTO leases(lease_key,holder,acquired_at,expires_at) VALUES(?,?,?,?)",
                   (key, job_id, now, expires))
        store.audit_as("job.bumped", grant)
        return grant
