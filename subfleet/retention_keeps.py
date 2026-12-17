"""Operator keeps (C-8.9). The store owns the pin, even after a job is archived."""
from __future__ import annotations

import sqlite3
import stat
from contextlib import closing
from pathlib import Path

from . import protocol
from .store import RETENTION_KEEP_MIGRATION, Store, utc_now

PIN = "operator-keep"
ACTIVE = "released_at IS NULL"
SHOW = f"SELECT reason,kept_by,created_at FROM retention_keeps WHERE job_id=? AND {ACTIVE}"
COUNT = f"SELECT count(*) AS n FROM retention_keeps WHERE {ACTIVE}"


def change(store: Store, args: protocol.RetentionKeepArgs, *, release: bool) -> dict:
    """Serialize the job check, state transition and event with retirement's commit."""
    job_id = args.job_id
    actor = (args.caller_session or "").strip() or "operator"
    data = {"job_id": job_id, "reason": args.reason, "released_by" if release else "kept_by": actor}
    with store.transaction("retention.released" if release else "retention.kept", job_id=job_id, data=data) as tx:
        # The pruned event survives, even between removal of the job row and
        # publication of the archive. No filesystem look under the writer lock.
        if not tx.execute("SELECT 1 FROM jobs WHERE job_id=?", (job_id,)).fetchone() and not tx.execute(
                "SELECT 1 FROM events WHERE job_id=? AND +kind='retention.pruned' LIMIT 1", (job_id,)).fetchone():
            raise protocol.ProtocolError("unknown job", reason="unknown-job")
        now = utc_now()
        if release:
            changed = tx.execute(
                "UPDATE retention_keeps SET released_at=?,released_by=?,release_reason=? "
                f"WHERE job_id=? AND {ACTIVE}", (now, actor, args.reason, job_id))
            if not changed.rowcount:
                raise protocol.ProtocolError(f"{job_id} has no active keep", reason="retention-not-kept")
        else:
            if tx.execute(SHOW, (job_id,)).fetchone():
                raise protocol.ProtocolError(f"{job_id} is already kept", reason="retention-already-kept")
            tx.execute("INSERT INTO retention_keep_history SELECT * FROM retention_keeps WHERE job_id=?", (job_id,))
            tx.execute("INSERT OR REPLACE INTO retention_keeps(job_id,reason,kept_by,created_at) VALUES (?,?,?,?)",
                       (job_id, args.reason, actor, now))
        return dict(tx.execute("SELECT * FROM retention_keeps WHERE job_id=?", (job_id,)).fetchone())


def listing(store: Store, *, all_keeps: bool) -> list[dict]:
    if type(all_keeps) is not bool:
        raise protocol.request_error("invalid-args")
    query = "SELECT * FROM retention_keeps"
    query += " UNION ALL SELECT * FROM retention_keep_history" if all_keeps else f" WHERE {ACTIVE}"
    return store.query(query + " ORDER BY created_at DESC, job_id")


def archive_keeps(root: Path) -> dict[str, dict]:
    """Read active keeps once for a listing or plan, and afresh under each archive lock.

    An archive-only directory or a pre-keep store has no keeps. If an existing
    store cannot be read, offload (and any future expiry) must fail closed.
    """
    database = root / "state.sqlite3"
    try:
        mode = database.lstat().st_mode
    except FileNotFoundError:
        return {}
    if not stat.S_ISREG(mode):
        raise OSError("cannot verify retention keeps: state.sqlite3 is not a regular file")
    try:
        with closing(sqlite3.connect(database.absolute().as_uri() + "?mode=ro", uri=True)) as conn:
            conn.row_factory = sqlite3.Row
            version = conn.execute("SELECT max(version) FROM schema_version").fetchone()[0]
            if version and version < RETENTION_KEEP_MIGRATION:
                return {}
            rows = conn.execute(f"SELECT job_id,reason,kept_by,created_at FROM retention_keeps WHERE {ACTIVE}")
            return {row["job_id"]: {key: row[key] for key in ("reason", "kept_by", "created_at")} for row in rows}
    except sqlite3.Error as exc:
        raise OSError(f"cannot verify retention keeps: {exc}") from exc
