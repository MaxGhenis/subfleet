"""Multi-account lane discovery, quota ranking, and cooldown routing for thin Subfleet.

Reuses `~/.subfleet/lanes.json` (20 Claude + 6 Codex accounts) plus a virtual
`agy` lane for Gemini/Antigravity models. Quota readings come from:
1. Optional fresh readings from `~/.subfleet/state.sqlite3` via `Offline` (if present).
2. Thin local cache (`~/.cache/subfleet-thin/state.json`, <20 KB) storing recent
   probes and transient cooldowns from 429/quota/auth failures.
3. Optional on-demand stateless probes via `CodexAdapter.probe_status` / `ClaudeAdapter.probe_status`.
"""

from __future__ import annotations

import contextlib
import errno
import fcntl
import json
import math
import os
import shutil
import socket
import stat
import tempfile
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator, Mapping, Sequence

from ..capacity import credential_latched, fresh_provider
from ..client import LOCK_NAME, SOCKET_NAME, Client, state_root as _guarded_state_root
from ..contracts import READING_TTL_S, Credential, Lane, LaneOwner
from ..home_paths import PersonalPathRefused, checked_override, under_pytest
from .env import (
    CodexLoginLeaseBusyError,
    CodexLoginLeaseError,
    ThinCodexHome,
    codex_lane_home_path,
    is_codex_login_leased,
    resolve_lane_credential,
)
from .models import ModelSpec, ThinLane

DEFAULT_QUOTA_COOLDOWN_S = 1800  # 30 minutes after a 429 / usage-limit hit
DEFAULT_AUTH_COOLDOWN_S = 3600   # 60 minutes after an auth failure
DEFAULT_PROBE_CACHE_TTL_S = READING_TTL_S  # 120 seconds, matching subfleet/contracts.py


def _guard_personal_thin_cache(candidate: str | Path, *, source: str) -> Path:
    if under_pytest():
        checked_override(source, str(candidate))
        import pwd

        account_home = Path(os.path.realpath(pwd.getpwuid(os.getuid()).pw_dir))
        personal_cache = Path(os.path.realpath(str(account_home / ".cache" / "subfleet-thin")))
        cand_real = Path(os.path.realpath(os.path.abspath(os.path.expanduser(str(candidate)))))
        if (
            cand_real == personal_cache
            or personal_cache in cand_real.parents
            or cand_real in personal_cache.parents
        ):
            raise PersonalPathRefused(
                f"refusing personal thin cache path {cand_real} from {source} under pytest"
            )
    return Path(candidate).expanduser()


def resolve_artifacts_dir(override: str | Path | None) -> Path | None:
    if override is None:
        return None
    return _guard_personal_thin_cache(override, source="--artifacts-dir")


def default_subfleet_home() -> Path:
    return _guarded_state_root()


def resolve_subfleet_home(override: str | Path | None) -> Path:
    if override is None:
        return default_subfleet_home()
    if under_pytest():
        checked_override("--subfleet-home", str(override))
    return Path(override).expanduser()


def default_thin_cache_dir() -> Path:
    raw = os.environ.get("SF_CACHE_DIR")
    if raw:
        return _guard_personal_thin_cache(Path(raw), source="SF_CACHE_DIR")
    if under_pytest():
        raise PersonalPathRefused(
            "refusing personal thin cache directory (~/.cache/subfleet-thin) under pytest; "
            "pass --cache-dir or set SF_CACHE_DIR"
        )
    xdg = os.environ.get("XDG_CACHE_HOME")
    base = Path(xdg).expanduser() if xdg else Path.home() / ".cache"
    return base / "subfleet-thin"


def resolve_thin_cache_dir(override: str | Path | None) -> Path:
    if override is None:
        return default_thin_cache_dir()
    return _guard_personal_thin_cache(Path(override), source="--cache-dir")


def _now_epoch() -> float:
    return time.time()


def _parse_iso_epoch(stamp: str | None) -> float | None:
    if not stamp or not isinstance(stamp, str):
        return None
    try:
        dt = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except ValueError:
        return None


def _atomic_write_json(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(payload, indent=2, sort_keys=True) + "\n"
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    tmp_path = Path(tmp_name)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, path)
    except BaseException:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


@dataclass(frozen=True)
class RankedLane:
    """A candidate lane enriched with headroom and cooldown status."""

    lane: ThinLane
    headroom: float | None  # 0.0..1.0 remaining capacity (None = unmeasured)
    cooled_until: float | None = None
    cooldown_reason: str | None = None
    source: str = "roster"

    @property
    def available(self) -> bool:
        return self.cooled_until is None or self.cooled_until <= _now_epoch()


class ThinStateStore:
    """Tiny JSON state file (<20 KB) for thin cooldowns and probe cache (flock-serialized)."""

    def __init__(self, cache_dir: Path | None = None) -> None:
        self.cache_dir = Path(cache_dir) if cache_dir is not None else default_thin_cache_dir()
        self.state_path = self.cache_dir / "state.json"
        self.lock_path = self.cache_dir / "state.lock"

    @contextlib.contextmanager
    def _locked(self) -> Iterator[None]:
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(self.lock_path, flags, 0o600)
        try:
            os.fchmod(fd, 0o600)
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                os.close(fd)

    def load(self) -> dict[str, Any]:
        try:
            data = json.loads(self.state_path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
        except (OSError, ValueError):
            pass
        return {"cooldowns": {}, "readings": {}, "last_used": {}}

    def save(self, data: Mapping[str, Any]) -> None:
        _atomic_write_json(self.state_path, data)

    def record_cooldown(
        self,
        lane_id: str,
        reason: str,
        duration_s: int,
        *,
        scope: str = "account",
        now: float | None = None,
    ) -> None:
        with self._locked():
            ts = _now_epoch() if now is None else now
            state = self.load()
            cooldowns = dict(state.get("cooldowns") or {})
            key = lane_id if scope == "account" else f"{lane_id}@{scope}"
            cooldowns[key] = {
                "lane_id": lane_id,
                "scope": scope,
                "until": ts + max(1, duration_s),
                "reason": reason,
                "recorded_at": ts,
            }
            state["cooldowns"] = cooldowns
            self.save(state)

    def clear_cooldown(self, lane_id: str, *, scope: str | None = None) -> None:
        with self._locked():
            state = self.load()
            cooldowns = dict(state.get("cooldowns") or {})
            changed = False
            if scope is None:
                for k in list(cooldowns):
                    if k == lane_id or k.startswith(f"{lane_id}@"):
                        del cooldowns[k]
                        changed = True
            else:
                key = lane_id if scope == "account" else f"{lane_id}@{scope}"
                if key in cooldowns:
                    del cooldowns[key]
                    changed = True
            if changed:
                state["cooldowns"] = cooldowns
                self.save(state)

    def record_used(self, lane_id: str, *, now: float | None = None) -> None:
        with self._locked():
            ts = _now_epoch() if now is None else now
            state = self.load()
            last_used = dict(state.get("last_used") or {})
            last_used[lane_id] = ts
            state["last_used"] = last_used
            self.save(state)

    def record_headroom(
        self,
        lane_id: str,
        headroom: float | None,
        *,
        status: str = "ok",
        scopes: Mapping[str, Mapping[str, Any]] | None = None,
        windows: Sequence[Mapping[str, Any]] | None = None,
        now: float | None = None,
    ) -> None:
        with self._locked():
            ts = _now_epoch() if now is None else now
            state = self.load()
            readings = dict(state.get("readings") or {})
            entry: dict[str, Any] = {
                "headroom": headroom,
                "status": status,
                "observed_at": ts,
            }
            if scopes is not None:
                entry["scopes"] = {k: dict(v) for k, v in scopes.items()}
            if windows is not None:
                entry["windows"] = [dict(w) for w in windows]
            readings[lane_id] = entry
            state["readings"] = readings
            self.save(state)


def load_lanes(subfleet_home: Path | None = None, *, include_agy: bool = True) -> list[ThinLane]:
    """Load v2 lanes from `~/.subfleet/lanes.json` (list or `{"lanes": [...]}`) and append virtual `agy` lane."""
    home = default_subfleet_home() if subfleet_home is None else Path(subfleet_home)
    lanes: list[ThinLane] = []
    roster_path = home / "lanes.json"
    if roster_path.is_file():
        try:
            raw = json.loads(roster_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            raw = []
        rows = raw.get("lanes", []) if isinstance(raw, Mapping) else raw
        if isinstance(rows, list):
            for row in rows:
                if not isinstance(row, Mapping):
                    continue
                owner = str(row.get("owner") or "v2").strip().lower()
                if owner != "v2":
                    continue
                lane_id = str(row.get("lane_id") or "").strip()
                provider = str(row.get("provider") or "").strip()
                if not lane_id or not provider:
                    continue
                nested_cred = row.get("credential") if isinstance(row.get("credential"), Mapping) else {}
                cred_kind = str(
                    row.get("credential_kind")
                    or nested_cred.get("kind")
                    or ("home" if provider == "codex" else "keychain-token")
                )
                cred_ref = str(
                    row.get("credential_ref")
                    or nested_cred.get("ref")
                    or row.get("home")
                    or ""
                )
                lanes.append(
                    ThinLane(
                        lane_id=lane_id,
                        provider=provider,
                        account_key=str(row.get("account_key") or f"{provider}:{lane_id}"),
                        credential_ref=cred_ref,
                        credential_kind=cred_kind,
                        home=str(row["home"]) if row.get("home") else None,
                        enabled=bool(row.get("enabled", True)),
                        desktop=bool(row.get("desktop", False)),
                        label=str(row["label"]) if row.get("label") else None,
                        identity=str(row["identity"]) if row.get("identity") else None,
                    )
                )

    if include_agy:
        lanes.append(
            ThinLane(
                lane_id="agy-default",
                provider="agy",
                account_key="agy:default",
                credential_ref="agy-cli",
                credential_kind="cli",
                home=None,
                enabled=True,
                desktop=False,
                label="antigravity-cli",
            )
        )
    return lanes


def _read_offline_rows(
    subfleet_home: Path,
) -> tuple[
    list[Mapping[str, Any]],
    list[Mapping[str, Any]],
    list[Mapping[str, Any]],
    dict[str, Mapping[str, Any]],
]:
    """Read `(lanes, readings, closures, verdicts_by_lane)` read-only from `state.sqlite3`."""
    from ..offline import Offline

    reader = Offline(subfleet_home)
    raw_store_path = reader.store_path
    store_path = Path(raw_store_path() if callable(raw_store_path) else raw_store_path)
    try:
        st = os.stat(store_path)
    except OSError as exc:
        if exc.errno in (errno.ENOENT, errno.ENOTDIR):
            return [], [], [], {}
        raise
    if not stat.S_ISREG(st.st_mode):
        raise OSError(f"offline store path is not a regular file: {store_path}")

    # Fast direct read-only SQLite query when using the real Offline class (skips full job-ledger/card scans).
    if hasattr(reader, "reading") and callable(reader.reading):
        with reader.reading() as conn:
            tables = {
                row["name"]
                for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()
            }
            lane_rows: list[Mapping[str, Any]] = (
                [dict(row) for row in conn.execute("SELECT * FROM lanes")] if "lanes" in tables else []
            )
            reading_rows: list[Mapping[str, Any]] = (
                [
                    dict(row)
                    for row in conn.execute(
                        """SELECT r.* FROM readings r
                            WHERE r.reading_id = (SELECT x.reading_id FROM readings x
                                                   WHERE x.lane_id = r.lane_id
                                                     AND x.scope = r.scope
                                                     AND x.window = r.window
                                                   ORDER BY x.observed_at DESC,
                                                            x.reading_id DESC
                                                   LIMIT 1)"""
                    )
                ]
                if "readings" in tables
                else []
            )
            closure_rows: list[Mapping[str, Any]] = (
                [dict(row) for row in conn.execute("SELECT * FROM closures WHERE released_at IS NULL")]
                if "closures" in tables
                else []
            )
            verdicts: dict[str, Mapping[str, Any]] = {}
            if "events" in tables:
                for row in conn.execute(
                    """SELECT e.lane_id, e.data_json FROM events e
                        JOIN (SELECT lane_id, MAX(event_id) AS max_id FROM events
                               WHERE kind = 'timer.verdict' AND lane_id IS NOT NULL
                               GROUP BY lane_id) m
                          ON e.event_id = m.max_id"""
                ):
                    lid = row["lane_id"]
                    try:
                        parsed = json.loads(row["data_json"])
                        if lid and isinstance(parsed, Mapping):
                            verdicts[lid] = parsed
                    except (TypeError, ValueError):
                        continue
        return lane_rows, reading_rows, closure_rows, verdicts

    # Compatibility fallback for simplified Offline test doubles exposing `.status()`.
    status = reader.status()
    return (
        list(status.get("lanes") or ()),
        list(status.get("readings") or ()),
        list(status.get("closures") or ()),
        {},
    )


def _is_operator_hold_closure(row: Mapping[str, Any]) -> bool:
    kind = str(row.get("kind") or "").strip().lower()
    reason = str(row.get("reason") or "").strip().lower()
    return kind == "operator-hold" or reason == "operator-hold"


def read_offline_quota_detailed(
    subfleet_home: Path,
    *,
    model_id: str | None = None,
    now: float | None = None,
    reading_ttl_s: int = READING_TTL_S,
) -> tuple[dict[str, float], dict[str, tuple[float, str]], dict[str, str]]:
    """Read `(headroom, closures, mandatory_blocks)` from optional `state.sqlite3`.

    `mandatory_blocks` tracks lanes that MUST NOT be selected even under explicit
    `--lane`/`-a` pins (`enabled == 0`, `operator-hold` closures by either `kind`
    or `reason`, `identity-mismatch`, `credential_latched()`, and `auth-dead`).
    Fails closed (`mandatory_blocks["*"]`) whenever `state.sqlite3` exists (or
    cannot be stated) and fails to read, so mandatory holds never vanish on DB errors.
    """
    ts = _now_epoch() if now is None else now
    now_dt = datetime.fromtimestamp(ts, tz=timezone.utc)
    try:
        lane_rows, reading_rows, closure_rows, verdicts = _read_offline_rows(subfleet_home)
    except Exception as exc:
        return {}, {}, {"*": f"offline-db-unreadable: {exc}"}

    # Compute worst-window remaining headroom (1.0 - max(utilization)) per lane from fresh provider readings.
    max_util: dict[str, float] = {}
    for row in reading_rows:
        if not isinstance(row, Mapping):
            continue
        lane_id = row.get("lane_id")
        if not lane_id:
            continue
        scope = str(row.get("scope") or "account")
        if model_id is not None and scope not in ("account", model_id):
            continue
        if "observed_at" not in row:
            continue
        normalized = dict(row)
        normalized.setdefault("label", "provider")
        try:
            if not fresh_provider(normalized, now=now_dt, reading_ttl_s=reading_ttl_s):
                continue
        except Exception:
            continue
        u = max(0.0, min(1.0, float(normalized["utilization"])))
        if lane_id not in max_util or u > max_util[lane_id]:
            max_util[lane_id] = u

    headroom = {lane_id: round(1.0 - util, 4) for lane_id, util in max_util.items()}

    closures: dict[str, tuple[float, str]] = {}
    mandatory_blocks: dict[str, str] = {}
    indefinite_until = ts + 86400 * 365
    for row in closure_rows:
        if not isinstance(row, Mapping):
            continue
        if row.get("released_at") is not None:
            continue
        lane_id = row.get("lane_id")
        if not lane_id:
            continue
        scope = str(row.get("scope") or "account")
        if model_id is not None and scope not in ("account", model_id):
            continue
        raw_until = row.get("until_at")
        until = indefinite_until if raw_until is None else _parse_iso_epoch(raw_until)
        if until is not None and until > ts:
            is_hold = _is_operator_hold_closure(row)
            reason = "operator-hold" if is_hold else str(row.get("reason") or row.get("kind") or "closed")
            if is_hold:
                mandatory_blocks[lane_id] = "operator-hold"
            prev = closures.get(lane_id)
            prev_mandatory = lane_id in mandatory_blocks and prev is not None and prev[1] == "operator-hold"
            if prev is None or (is_hold and not prev_mandatory) or (is_hold == prev_mandatory and until > prev[0]):
                closures[lane_id] = (until, reason)

    for row in lane_rows:
        if not isinstance(row, Mapping):
            continue
        lane_id = row.get("lane_id")
        if not lane_id:
            continue
        merged = dict(row)
        if lane_id in verdicts:
            merged.update(verdicts[lane_id])
        if merged.get("enabled") == 0:
            mandatory_blocks[lane_id] = "disabled"
            closures[lane_id] = (indefinite_until, "disabled")
            continue
        if str(merged.get("identity_status") or "").strip().lower() == "mismatch":
            mandatory_blocks[lane_id] = "identity-mismatch"
            closures[lane_id] = (indefinite_until, "identity-mismatch")
            continue
        if credential_latched(merged):
            status_tag = str(merged.get("probe_status") or "credential-latched").strip().lower() or "credential-latched"
            mandatory_blocks[lane_id] = "credential-latched"
            closures[lane_id] = (indefinite_until, status_tag)
            continue
        probe_status = str(merged.get("probe_status") or "").strip().lower()
        if probe_status == "auth-dead":
            mandatory_blocks[lane_id] = "auth-dead"
            closures[lane_id] = (indefinite_until, "auth-dead")

    return headroom, closures, mandatory_blocks


def read_offline_quota(
    subfleet_home: Path,
    *,
    model_id: str | None = None,
    now: float | None = None,
    reading_ttl_s: int = READING_TTL_S,
) -> tuple[dict[str, float], dict[str, tuple[float, str]]]:
    """Best-effort read of fresh headroom and active closures/blocks from the local store."""
    headroom, closures, _ = read_offline_quota_detailed(
        subfleet_home, model_id=model_id, now=now, reading_ttl_s=reading_ttl_s
    )
    return headroom, closures


def _cached_headroom_for_model(
    cached: Mapping[str, Any] | None,
    *,
    model_id: str | None,
    now_ts: float,
    ttl_s: int = DEFAULT_PROBE_CACHE_TTL_S,
) -> float | None:
    """Read fresh, non-reset headroom for `model_id` from a thin probe cache entry."""
    if not isinstance(cached, Mapping):
        return None
    obs = cached.get("observed_at")
    if not isinstance(obs, (int, float)) or isinstance(obs, bool):
        return None
    age = now_ts - float(obs)
    if age < 0 or age > ttl_s:
        return None

    windows = cached.get("windows")
    if isinstance(windows, list) and windows:
        vals: list[float] = []
        for win in windows:
            if not isinstance(win, Mapping):
                continue
            scope = str(win.get("scope") or "account")
            if model_id is not None and scope not in ("account", model_id):
                continue
            resets_at = win.get("resets_at")
            if isinstance(resets_at, str) and resets_at:
                reset_ts = _parse_iso_epoch(resets_at)
                if reset_ts is not None and reset_ts <= now_ts:
                    continue
            hr = win.get("headroom")
            if isinstance(hr, (int, float)) and not isinstance(hr, bool) and math.isfinite(float(hr)):
                vals.append(max(0.0, min(1.0, float(hr))))
        if vals:
            return round(min(vals), 4)
        return None

    scopes = cached.get("scopes")
    if isinstance(scopes, Mapping) and scopes:
        vals = []
        for scope, info in scopes.items():
            if model_id is not None and scope not in ("account", model_id):
                continue
            if not isinstance(info, Mapping):
                continue
            resets_at = info.get("resets_at")
            if isinstance(resets_at, str) and resets_at:
                reset_ts = _parse_iso_epoch(resets_at)
                if reset_ts is not None and reset_ts <= now_ts:
                    continue
            hr = info.get("headroom")
            if isinstance(hr, (int, float)) and not isinstance(hr, bool) and math.isfinite(float(hr)):
                vals.append(max(0.0, min(1.0, float(hr))))
        if vals:
            return round(min(vals), 4)
        return None

    val = cached.get("headroom")
    if isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(float(val)):
        return max(0.0, min(1.0, float(val)))
    return None


def _active_thin_cooldown(
    cooldowns: Mapping[str, Any],
    lane_id: str,
    *,
    model_id: str | None,
    now_ts: float,
) -> tuple[float | None, str | None]:
    """Return `(until, reason)` for the strongest active thin cooldown matching `model_id`."""
    best_until: float | None = None
    best_reason: str | None = None
    candidate_keys = [lane_id]
    if model_id:
        candidate_keys.append(f"{lane_id}@{model_id}")
    for key in candidate_keys:
        cd = cooldowns.get(key)
        if not isinstance(cd, Mapping):
            continue
        scope = str(cd.get("scope") or "account")
        if model_id is not None and scope not in ("account", model_id):
            continue
        until = cd.get("until")
        if isinstance(until, (int, float)) and not isinstance(until, bool) and until > now_ts:
            if best_until is None or float(until) > best_until:
                best_until = float(until)
                best_reason = str(cd.get("reason") or "cooldown")
    return best_until, best_reason


def _lstat_exists_or_fail_closed(path: Path) -> tuple[bool, str | None]:
    """Return `(exists, fail_closed_error)` using `os.lstat` so EPERM/EACCES never fail open."""
    try:
        os.lstat(path)
        return True, None
    except OSError as exc:
        if exc.errno in (errno.ENOENT, errno.ENOTDIR):
            return False, None
        return False, f"cannot stat {path} ({exc})"


def is_subfleetd_active(subfleet_home: Path) -> tuple[bool, str | None]:
    """Fail-closed check for whether `subfleetd` is running (or non-provably-dead) at `subfleet_home`.

    Checks `daemon.lock` first (avoiding spurious connections to a running daemon)
    and falls back to probing `daemon.sock` if no live lock is present. Any
    non-absent `stat()` error (`EPERM`/`EACCES`), unverifiable `daemon.lock`,
    or non-refused `daemon.sock` error fails closed and treats `subfleetd` as active.
    """
    root = Path(subfleet_home).expanduser()
    lock = root / LOCK_NAME
    lock_exists, lock_stat_err = _lstat_exists_or_fail_closed(lock)
    if lock_stat_err is not None:
        return True, f"daemon.lock check failed closed: {lock_stat_err}"
    if lock_exists:
        try:
            pid, alive, reason, state = Client(root, timeout=1.0).holder_report()
        except Exception as exc:
            return True, f"daemon.lock present at {lock} and liveness check failed ({exc})"
        if alive is True:
            state_note = f" (state={state})" if state else ""
            return True, f"subfleetd pid {pid}{state_note} holds {lock}"
        if alive is None:
            return True, f"daemon.lock present at {lock} with unverifiable holder ({reason})"
        # alive is False -> provably dead stale lock; still check daemon.sock below.

    sock = root / SOCKET_NAME
    sock_exists, sock_stat_err = _lstat_exists_or_fail_closed(sock)
    if sock_stat_err is not None:
        return True, f"daemon.sock check failed closed: {sock_stat_err}"
    if sock_exists:
        conn = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            conn.settimeout(0.2)
            conn.connect(str(sock))
            return True, f"subfleetd socket accepting connections at {sock}"
        except (TimeoutError, BlockingIOError):
            return True, f"subfleetd socket busy/stopped at {sock}"
        except OSError as exc:
            # Only ENOENT, ECONNREFUSED, and ENOTSOCK prove no daemon is listening.
            # All other errors (EPERM/EACCES under Seatbelt, AF_UNIX path too long,
            # EMFILE/ENOBUFS, etc.) fail closed.
            if exc.errno not in (errno.ENOENT, errno.ECONNREFUSED, errno.ENOTSOCK):
                return True, f"subfleetd socket at {sock} could not be probed ({exc})"
        finally:
            try:
                conn.close()
            except OSError:
                pass
    return False, None


def _inspect_active_daemon_lanes(subfleet_home: Path) -> tuple[set[str], str | None]:
    """Read `(active_lane_ids, error_reason)` from `state.sqlite3`, failing closed on stat/DB errors."""
    from ..offline import LIVE_ATTEMPT_STATES, Offline

    try:
        reader = Offline(Path(subfleet_home).expanduser())
        raw_store_path = reader.store_path
        store_path = Path(raw_store_path() if callable(raw_store_path) else raw_store_path)
    except Exception as exc:
        return set(), f"offline store path resolution failed for {subfleet_home} ({exc})"

    try:
        st = os.stat(store_path)
    except OSError as exc:
        if exc.errno in (errno.ENOENT, errno.ENOTDIR):
            return set(), None
        return set(), f"state.sqlite3 cannot be stated at {store_path} ({exc})"
    if not stat.S_ISREG(st.st_mode):
        return set(), f"state.sqlite3 at {store_path} is not a regular file"

    active: set[str] = set()
    if hasattr(reader, "reading") and callable(reader.reading):
        try:
            with reader.reading() as conn:
                tables = {
                    row["name"]
                    for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()
                }
                if "attempts" in tables:
                    placeholders = ",".join("?" for _ in LIVE_ATTEMPT_STATES)
                    for row in conn.execute(
                        f"SELECT DISTINCT lane_id FROM attempts WHERE state IN ({placeholders}) AND lane_id IS NOT NULL",
                        LIVE_ATTEMPT_STATES,
                    ):
                        lid = row["lane_id"]
                        if isinstance(lid, str) and lid:
                            active.add(lid)
                if "leases" in tables:
                    for row in conn.execute("SELECT lease_key FROM leases WHERE lease_key LIKE 'lane:%'"):
                        key = row["lease_key"]
                        if isinstance(key, str):
                            parts = key.split(":")
                            if len(parts) >= 2 and parts[1]:
                                active.add(parts[1])
            return active, None
        except Exception as exc:
            return set(), f"state.sqlite3 unreadable or locked at {store_path} ({exc})"
    # Compatibility fallback for simplified Offline test doubles exposing `.status()`.
    if hasattr(reader, "status") and callable(reader.status):
        try:
            status = reader.status()
            for row in status.get("running") or ():
                if isinstance(row, Mapping):
                    lid = row.get("lane_id") or row.get("lane")
                    if isinstance(lid, str) and lid:
                        active.add(lid)
            for row in status.get("leases") or ():
                if isinstance(row, Mapping):
                    key = row.get("lease_key")
                    if isinstance(key, str) and key.startswith("lane:"):
                        parts = key.split(":")
                        if len(parts) >= 2 and parts[1]:
                            active.add(parts[1])
            return active, None
        except Exception as exc:
            return set(), f"offline store status unreadable at {store_path} ({exc})"
    return set(), f"offline store reader at {store_path} lacks read capability"


def read_active_daemon_lanes(subfleet_home: Path) -> set[str]:
    """Read lane_ids with active daemon attempts or `lane:*` slot leases in `state.sqlite3`."""
    active, _ = _inspect_active_daemon_lanes(subfleet_home)
    return active


def _candidate_daemon_roots_for_codex_lane(lane: ThinLane, subfleet_home: Path | None) -> list[Path]:
    """Return distinct candidate subfleet roots that could own `lane`.

    Inspects both the unresolved absolute path and the symlink-resolved path of
    the Codex lane home so both symlink directions (`<ext> -> <sf>/lanes/<id>`
    and `<sf>/lanes/<id> -> <ext>`) are checked.
    """
    roots: list[Path] = []

    def _add_root(candidate: Path) -> None:
        try:
            norm = candidate.expanduser().resolve()
        except OSError:
            norm = Path(os.path.abspath(str(candidate.expanduser())))
        if norm not in roots:
            roots.append(norm)

    if subfleet_home is not None:
        _add_root(Path(subfleet_home))
    lane_home = codex_lane_home_path(lane)
    if lane_home is not None:
        unresolved = Path(os.path.abspath(str(lane_home)))
        candidates = [unresolved]
        try:
            resolved = lane_home.resolve()
            if resolved != unresolved:
                candidates.append(resolved)
        except OSError:
            pass
        for path in candidates:
            if path.parent.name == "lanes":
                _add_root(path.parent.parent)
    return roots


def codex_lane_daemon_block_reason(
    lane: ThinLane,
    subfleet_home: Path | None,
    *,
    _daemon_cache: dict[Path, tuple[bool, str | None]] | None = None,
    _active_lanes_cache: dict[Path, tuple[set[str], str | None]] | None = None,
) -> str | None:
    """Return a refusal reason if `subfleetd` owns/has open this Codex lane, else None.

    Codex 0.177.3 OAuth refresh tokens are single-use. Sharing a Codex lane's
    `auth.json` with a live `subfleetd` daemon (which can launch jobs, probes,
    or refreshes directly inside `<lane_home>`) can burn the refresh token and
    invalidate the lane login. Therefore `sf` refuses any Codex lane owned by
    an active `subfleetd` (or carrying an active daemon attempt/slot lease or
    unreadable/locked `state.sqlite3`) fail-closed — even when explicitly pinned
    with `--lane`.
    """
    if lane.provider != "codex":
        return None
    for root in _candidate_daemon_roots_for_codex_lane(lane, subfleet_home):
        if _daemon_cache is not None and root in _daemon_cache:
            active, why = _daemon_cache[root]
        else:
            active, why = is_subfleetd_active(root)
            if _daemon_cache is not None:
                _daemon_cache[root] = (active, why)
        if active:
            return (
                f"refusing Codex lane {lane.lane_id}: {why}; "
                "subfleetd owns this lane's single-use refresh token "
                "(stop subfleetd or use `subfleet run`)"
            )
        if _active_lanes_cache is not None and root in _active_lanes_cache:
            active_lanes, db_error = _active_lanes_cache[root]
        else:
            active_lanes, db_error = _inspect_active_daemon_lanes(root)
            if _active_lanes_cache is not None:
                _active_lanes_cache[root] = (active_lanes, db_error)
        if db_error is not None:
            return (
                f"refusing Codex lane {lane.lane_id}: {db_error}; "
                "failing closed to protect single-use refresh token"
            )
        if lane.lane_id in active_lanes:
            return (
                f"refusing Codex lane {lane.lane_id}: active subfleetd attempt or slot lease "
                f"recorded in {root / 'state.sqlite3'}"
            )
    return None


def rank_lanes_detailed(
    lanes: Sequence[ThinLane],
    model: ModelSpec,
    *,
    state_store: ThinStateStore | None = None,
    subfleet_home: Path | None = None,
    lane_pin: str | None = None,
    exclusions: Sequence[str] = (),
    allow_desktop: bool = False,
    now: float | None = None,
) -> tuple[list[RankedLane], dict[str, str]]:
    """Rank eligible lanes and return `(ranked_lanes, daemon_refusals_by_lane_id)`.

    Enforces mandatory restrictions (`enabled`, `desktop` unless `allow_desktop`,
    SQLite `disabled`/`operator-hold`/`credential-latched`/`identity-mismatch`,
    and fail-closed refusal of Codex lanes owned/opened by `subfleetd`) even
    when `lane_pin` is set. Only temporary local cooldowns can be overridden by
    an explicit `lane_pin`.
    """
    ts = _now_epoch() if now is None else now
    state = state_store.load() if state_store is not None else {}
    cooldowns: Mapping[str, Any] = state.get("cooldowns") or {}
    cached_readings: Mapping[str, Any] = state.get("readings") or {}
    last_used: Mapping[str, Any] = state.get("last_used") or {}

    offline_headroom: dict[str, float] = {}
    offline_closures: dict[str, tuple[float, str]] = {}
    offline_mandatory: dict[str, str] = {}
    if subfleet_home is not None and model.provider in ("codex", "claude"):
        offline_headroom, offline_closures, offline_mandatory = read_offline_quota_detailed(
            subfleet_home, model_id=model.model_id, now=ts
        )

    daemon_cache: dict[Path, tuple[bool, str | None]] = {}
    active_lanes_cache: dict[Path, tuple[set[str], str | None]] = {}
    daemon_refusals: dict[str, str] = {}
    candidates: list[tuple[tuple[Any, ...], RankedLane]] = []
    for lane in lanes:
        if lane.provider != model.provider:
            continue
        if not lane.enabled:
            continue
        if lane.desktop and not allow_desktop:
            continue
        if lane_pin is not None and not lane.matches_pin(lane_pin):
            continue
        if any(lane.matches_pin(ex) for ex in exclusions):
            continue

        # Enforce mandatory offline restrictions (disabled, operator-hold, credential-latched,
        # identity-mismatch, auth-dead, or fail-closed offline-db-unreadable "*") regardless of lane_pin.
        if "*" in offline_mandatory:
            daemon_refusals[lane.lane_id] = (
                f"refusing lane {lane.lane_id}: {offline_mandatory['*']}; "
                "failing closed because mandatory offline holds cannot be verified"
            )
            continue
        if lane.lane_id in offline_mandatory:
            continue

        # Fail-closed refusal of Codex lanes owned/opened by an active subfleetd daemon
        # (never overridable by explicit --lane/-a pin).
        daemon_block = codex_lane_daemon_block_reason(
            lane,
            subfleet_home,
            _daemon_cache=daemon_cache,
            _active_lanes_cache=active_lanes_cache,
        )
        if daemon_block is not None:
            daemon_refusals[lane.lane_id] = daemon_block
            continue

        off_cd = offline_closures.get(lane.lane_id)

        # Merge temporary cooldowns from thin state + non-mandatory offline closures (e.g. provider-limit).
        cooled_until, cooldown_reason = _active_thin_cooldown(
            cooldowns, lane.lane_id, model_id=model.model_id, now_ts=ts
        )
        if off_cd is not None and off_cd[0] > ts and (cooled_until is None or off_cd[0] > cooled_until):
            cooled_until, cooldown_reason = off_cd

        # Merge headroom from fresh scope-aware thin probe cache, falling back to fresh offline readings.
        headroom: float | None = None
        source = "roster"
        cached = cached_readings.get(lane.lane_id)
        cached_hr = _cached_headroom_for_model(cached, model_id=model.model_id, now_ts=ts)
        if cached_hr is not None:
            headroom = cached_hr
            source = "probe-cache"
        if headroom is None and lane.lane_id in offline_headroom:
            headroom = offline_headroom[lane.lane_id]
            source = "offline-db"

        # Skip temporarily cooled lanes unless the caller explicitly pinned this exact lane.
        if cooled_until is not None and cooled_until > ts and lane_pin is None:
            continue

        ranked = RankedLane(
            lane=lane,
            headroom=headroom,
            cooled_until=cooled_until,
            cooldown_reason=cooldown_reason,
            source=source,
        )

        # Sort key:
        # 1. Non-desktop first (even when allow_desktop=True)
        # 2. Unleased Codex lanes before currently-leased Codex lanes
        # 3. Measured headroom above 0.05 before unmeasured before near-empty
        # 4. Higher headroom first
        # 5. Least recently used first (spreads load evenly across accounts)
        # 6. Stable lane_id tie-breaker
        codex_leased = 0
        lane_home = codex_lane_home_path(lane)
        if lane_home is not None and is_codex_login_leased(lane_home):
            codex_leased = 1

        if headroom is not None and headroom >= 0.05:
            bucket = 0
            hr_sort = -headroom
        elif headroom is None:
            bucket = 1
            hr_sort = 0.0
        else:
            bucket = 2
            hr_sort = -headroom

        used_ts = float(last_used.get(lane.lane_id) or 0.0)
        key = (1 if lane.desktop else 0, codex_leased, bucket, hr_sort, used_ts, lane.lane_id)
        candidates.append((key, ranked))

    candidates.sort(key=lambda pair: pair[0])
    return [item for _, item in candidates], daemon_refusals


def rank_lanes(
    lanes: Sequence[ThinLane],
    model: ModelSpec,
    *,
    state_store: ThinStateStore | None = None,
    subfleet_home: Path | None = None,
    lane_pin: str | None = None,
    exclusions: Sequence[str] = (),
    allow_desktop: bool = False,
    now: float | None = None,
) -> list[RankedLane]:
    """Rank eligible lanes for `model.provider` from highest headroom to lowest."""
    ranked, _ = rank_lanes_detailed(
        lanes,
        model,
        state_store=state_store,
        subfleet_home=subfleet_home,
        lane_pin=lane_pin,
        exclusions=exclusions,
        allow_desktop=allow_desktop,
        now=now,
    )
    return ranked


def probe_lane_live(
    lane: ThinLane,
    *,
    state_store: ThinStateStore | None = None,
    subfleet_home: Path | None = None,
    credential_runner: Any = None,
) -> dict[str, Any]:
    """Run a fast stateless usage probe for one lane via the existing v2 adapters.

    For Codex lanes, enforces the same single-use refresh-token protections as
    execution: refuses daemon-owned lanes fail-closed and runs the probe while
    holding the exclusive `.sf-codex-login.lock` lease inside an isolated
    `ThinCodexHome` so live probes can never race concurrent refreshes.
    """
    if lane.provider == "agy":
        found = shutil.which(os.environ.get("SF_AGY_BIN") or "agy") or str(Path.home() / ".local" / "bin" / "agy")
        ok = Path(found).is_file() and os.access(found, os.X_OK)
        return {"lane_id": lane.lane_id, "provider": "agy", "status": "ok" if ok else "missing-cli", "headroom": None}

    readings = ()
    status = "ok"
    limit_reached = False
    if lane.provider == "codex":
        daemon_block = codex_lane_daemon_block_reason(lane, subfleet_home)
        if daemon_block is not None:
            return {
                "lane_id": lane.lane_id,
                "provider": "codex",
                "status": "daemon-owned",
                "error": daemon_block,
                "headroom": None,
            }
        lane_home = codex_lane_home_path(lane)
        if lane_home is None:
            return {
                "lane_id": lane.lane_id,
                "provider": "codex",
                "status": "no-auth",
                "error": f"Codex lane {lane.lane_id} has no home configured",
                "headroom": None,
            }
        from ..adapters.codex import CodexAdapter

        try:
            with ThinCodexHome(lane_home, lease_wait_s=0.05) as ephemeral_home:
                # Re-verify fail-closed daemon ownership after acquiring the login lease.
                daemon_block_after = codex_lane_daemon_block_reason(lane, subfleet_home)
                if daemon_block_after is not None:
                    return {
                        "lane_id": lane.lane_id,
                        "provider": "codex",
                        "status": "daemon-owned",
                        "error": daemon_block_after,
                        "headroom": None,
                    }
                contract_lane = Lane(
                    lane_id=lane.lane_id,
                    provider="codex",
                    account_key=lane.account_key,
                    credential=Credential(provider="codex", kind="home", ref=str(ephemeral_home)),
                    home=str(ephemeral_home),
                    owner=LaneOwner.V2,
                    desktop=lane.desktop,
                    enabled=lane.enabled,
                    label=lane.label or lane.email,
                    identity=lane.identity,
                )
                result = CodexAdapter().probe_status(contract_lane, {"CODEX_HOME": str(ephemeral_home)})
                status = str(result.get("status") or "unknown")
                readings = result.get("readings") or ()
                limit_reached = bool(result.get("limit_reached"))
        except CodexLoginLeaseBusyError as exc:
            return {
                "lane_id": lane.lane_id,
                "provider": "codex",
                "status": "busy",
                "error": str(exc),
                "headroom": None,
            }
        except CodexLoginLeaseError as exc:
            return {
                "lane_id": lane.lane_id,
                "provider": "codex",
                "status": "lease-error",
                "error": str(exc),
                "headroom": None,
            }
        except FileNotFoundError as exc:
            return {
                "lane_id": lane.lane_id,
                "provider": "codex",
                "status": "no-auth",
                "error": str(exc),
                "headroom": None,
            }
    elif lane.provider == "claude":
        cred_ref = (
            (lane.home or lane.credential_ref)
            if lane.credential_kind == "home"
            else (lane.credential_ref or lane.home or "")
        )
        contract_lane = Lane(
            lane_id=lane.lane_id,
            provider=lane.provider,
            account_key=lane.account_key,
            credential=Credential(
                provider=lane.provider,
                kind=lane.credential_kind,
                ref=cred_ref,
            ),
            home=lane.home,
            owner=LaneOwner.V2,
            desktop=lane.desktop,
            enabled=lane.enabled,
            label=lane.label or lane.email,
            identity=lane.identity,
        )
        try:
            cred_env = resolve_lane_credential(lane, runner=credential_runner)
        except Exception as exc:
            return {"lane_id": lane.lane_id, "provider": lane.provider, "status": f"cred-error: {exc}", "headroom": None}

        from ..adapters.claude import ClaudeAdapter

        result = ClaudeAdapter().probe_status(contract_lane, cred_env)
        status = str(result.get("status") or "unknown")
        readings = result.get("readings") or ()
        limit_reached = bool(result.get("limit_reached"))

    if limit_reached and status == "ok":
        status = "limited"

    now_ts = _now_epoch()
    windows_payload: list[dict[str, Any]] = []
    by_scope_util: dict[str, tuple[float, str | None]] = {}
    limited_scopes: set[str] = set()
    for r in readings:
        util = getattr(r, "utilization", None)
        if util is None or isinstance(util, bool) or not math.isfinite(float(util)):
            continue
        resets_at = getattr(r, "resets_at", None)
        resets_str = resets_at if isinstance(resets_at, str) and resets_at else None
        if resets_str:
            reset_ts = _parse_iso_epoch(resets_str)
            if reset_ts is not None and reset_ts <= now_ts:
                continue
        scope = str(getattr(r, "scope", None) or "account")
        window_name = str(getattr(r, "window", None) or "default")
        u = max(0.0, min(1.0, float(util)))
        windows_payload.append(
            {
                "scope": scope,
                "window": window_name,
                "headroom": round(1.0 - u, 4),
                "resets_at": resets_str,
            }
        )
        if u >= 1.0:
            limited_scopes.add(scope)
        prev = by_scope_util.get(scope)
        if prev is None or u > prev[0]:
            by_scope_util[scope] = (u, resets_str)

    scopes_payload: dict[str, dict[str, Any]] = {
        scope: {"headroom": round(1.0 - util, 4), "resets_at": resets_at}
        for scope, (util, resets_at) in by_scope_util.items()
    }
    account_hr = scopes_payload.get("account", {}).get("headroom")
    headroom = (
        account_hr
        if account_hr is not None
        else (min(v["headroom"] for v in scopes_payload.values()) if scopes_payload else None)
    )
    if state_store is not None:
        state_store.record_headroom(
            lane.lane_id,
            headroom,
            status=status,
            scopes=scopes_payload or None,
            windows=windows_payload or None,
            now=now_ts,
        )
        if status in ("revoked", "auth-dead", "no-auth"):
            state_store.record_cooldown(lane.lane_id, status, DEFAULT_AUTH_COOLDOWN_S, scope="account", now=now_ts)
        elif status in ("limited", "rate-limited"):
            # If only specific model scopes are exhausted while account headroom remains, cool only those scopes.
            model_only_limited = {s for s in limited_scopes if s != "account"}
            if model_only_limited and "account" not in limited_scopes and (account_hr is None or account_hr > 0.0):
                for sc in sorted(model_only_limited):
                    state_store.record_cooldown(lane.lane_id, status, DEFAULT_QUOTA_COOLDOWN_S, scope=sc, now=now_ts)
            else:
                state_store.record_cooldown(lane.lane_id, status, DEFAULT_QUOTA_COOLDOWN_S, scope="account", now=now_ts)
    return {
        "lane_id": lane.lane_id,
        "provider": lane.provider,
        "status": status,
        "headroom": headroom,
        "scopes": scopes_payload,
        "windows": windows_payload,
    }
