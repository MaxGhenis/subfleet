"""Host emergency gate (`WRITE_STOP`), central thin pause/resume, and live-run visibility.

Implements the two lightweight host coordination controls required for thin Subfleet:
1. Honour the host `WRITE_STOP` stop marker and central `sf pause` / `sf resume` gate
   before launching any new thin run (foreground or detached) or live lane probe.
2. Maintain a tiny per-run active marker under `<control_dir>/active/<run_id>.json`
   (auto-cleaned on exit and stale-PID / completed-receipt reaped on read) so Fleet ops
   and CoS see all running `sf` invocations via `sf status --json` even when individual
   sessions override `XDG_CACHE_HOME` or `--cache-dir`.
"""

from __future__ import annotations

import errno
import json
import os
import time
from collections.abc import Mapping
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ..home_paths import under_pytest
from .artifacts import _atomic_write_text

ACTIVE_RUNS_DIRNAME = "active"
PAUSE_MARKER_NAME = "PAUSED"
WRITE_STOP_ENV = "SF_WRITE_STOP_PATH"
CONTROL_DIR_ENV = "SF_CONTROL_DIR"


def pid_alive(pid: int) -> bool:
    """Return True if `pid` currently exists (or is owned by another user)."""
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def _lstat_exists_or_fail_closed(path: Path) -> tuple[bool, str | None]:
    """Return `(exists, fail_closed_error)` using `os.lstat` so EPERM/EACCES never fail open."""
    try:
        os.lstat(path)
        return True, None
    except OSError as exc:
        if exc.errno in (errno.ENOENT, errno.ENOTDIR):
            return False, None
        return False, f"cannot stat {path} ({exc})"


def resolve_control_dir(
    cache_dir: Path,
    *,
    policy: Mapping[str, Any] | None = None,
    override: Path | str | None = None,
) -> Path:
    """Resolve the fixed host-level control directory for `PAUSED` and `active/`.

    In production, defaults to `~/.cache/subfleet-thin` (independent of per-session
    `XDG_CACHE_HOME` or `--cache-dir`) unless overridden via `SF_CONTROL_DIR` or
    `policy["thin"]["control_dir"]`. Under pytest, stays hermetic inside `cache_dir`
    unless explicitly overridden.
    """
    if override is not None:
        return Path(override).expanduser()
    env_raw = os.environ.get(CONTROL_DIR_ENV, "").strip()
    if env_raw:
        return Path(env_raw).expanduser()
    if isinstance(policy, Mapping):
        thin_cfg = policy.get("thin")
        if isinstance(thin_cfg, Mapping):
            configured = thin_cfg.get("control_dir")
            if isinstance(configured, str) and configured.strip():
                return Path(configured).expanduser()
    if under_pytest():
        return Path(cache_dir)
    return Path.home() / ".cache" / "subfleet-thin"


def resolve_write_stop_path(
    cache_dir: Path,
    *,
    policy: Mapping[str, Any] | None = None,
    override: Path | str | None = None,
) -> Path:
    """Resolve the host `WRITE_STOP` path (hermetic under pytest unless explicitly overridden)."""
    if override is not None:
        return Path(override).expanduser()
    env_raw = os.environ.get(WRITE_STOP_ENV, "").strip()
    if env_raw:
        return Path(env_raw).expanduser()
    if isinstance(policy, Mapping):
        thin_cfg = policy.get("thin")
        if isinstance(thin_cfg, Mapping):
            configured = thin_cfg.get("write_stop_path")
            if isinstance(configured, str) and configured.strip():
                return Path(configured).expanduser()
    if under_pytest():
        return Path(cache_dir) / "WRITE_STOP"
    return Path.home() / "reviews" / "fleet-ops" / "WRITE_STOP"


def pause_marker_path(
    cache_dir: Path,
    *,
    policy: Mapping[str, Any] | None = None,
    control_dir: Path | str | None = None,
) -> Path:
    return resolve_control_dir(cache_dir, policy=policy, override=control_dir) / PAUSE_MARKER_NAME


def _read_marker_detail(path: Path, *, limit: int = 160) -> str | None:
    try:
        raw = path.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return None
    if not raw:
        return None
    try:
        parsed = json.loads(raw)
        if isinstance(parsed, Mapping):
            reason = parsed.get("reason")
            if isinstance(reason, str) and reason.strip():
                return reason.strip()[:limit]
            return None
    except ValueError:
        pass
    first_line = raw.splitlines()[0].strip()
    return first_line[:limit] if first_line else None


def check_launch_gates(
    cache_dir: Path,
    *,
    policy: Mapping[str, Any] | None = None,
    write_stop_path: Path | str | None = None,
    control_dir: Path | str | None = None,
) -> tuple[str | None, str | None]:
    """Check `WRITE_STOP` and `sf pause` gates fail-closed. Returns `(gate_status, error_message)` or `(None, None)`."""
    ws_path = resolve_write_stop_path(cache_dir, policy=policy, override=write_stop_path)
    ws_exists, ws_err = _lstat_exists_or_fail_closed(ws_path)
    if ws_err is not None:
        return "write_stop", f"refusing launch: WRITE_STOP gate check failed closed ({ws_err})"
    if ws_exists:
        detail = _read_marker_detail(ws_path)
        suffix = f" ({detail})" if detail else ""
        return "write_stop", f"refusing launch: host WRITE_STOP is active at {ws_path}{suffix}"

    p_path = pause_marker_path(cache_dir, policy=policy, control_dir=control_dir)
    p_exists, p_err = _lstat_exists_or_fail_closed(p_path)
    if p_err is not None:
        return "paused", f"refusing launch: pause gate check failed closed ({p_err})"
    if p_exists:
        detail = _read_marker_detail(p_path)
        suffix = f": {detail}" if detail else ""
        return "paused", f"refusing launch: thin runs are paused via {p_path}{suffix}"

    return None, None


def gate_status(
    cache_dir: Path,
    *,
    policy: Mapping[str, Any] | None = None,
    write_stop_path: Path | str | None = None,
    control_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Return structured fail-closed status of host `WRITE_STOP` and `sf pause` gates."""
    ws_path = resolve_write_stop_path(cache_dir, policy=policy, override=write_stop_path)
    ws_exists, ws_err = _lstat_exists_or_fail_closed(ws_path)
    ws_active = ws_exists or (ws_err is not None)
    p_path = pause_marker_path(cache_dir, policy=policy, control_dir=control_dir)
    p_exists, p_err = _lstat_exists_or_fail_closed(p_path)
    paused = p_exists or (p_err is not None)
    return {
        "write_stop_active": ws_active,
        "write_stop_path": str(ws_path),
        "write_stop_detail": ws_err if ws_err is not None else (_read_marker_detail(ws_path) if ws_exists else None),
        "paused": paused,
        "pause_path": str(p_path),
        "pause_reason": p_err if p_err is not None else (_read_marker_detail(p_path) if p_exists else None),
        "control_dir": str(resolve_control_dir(cache_dir, policy=policy, override=control_dir)),
    }


def set_thin_pause(
    cache_dir: Path,
    *,
    reason: str | None = None,
    policy: Mapping[str, Any] | None = None,
    control_dir: Path | str | None = None,
) -> Path:
    """Create the central `sf` pause marker atomically."""
    p_path = pause_marker_path(cache_dir, policy=policy, control_dir=control_dir)
    payload = {
        "paused_at": datetime.now(timezone.utc).isoformat(),
        "pid": os.getpid(),
        "reason": (reason or "").strip() or None,
    }
    _atomic_write_text(p_path, json.dumps(payload, indent=2, sort_keys=True) + "\n", mode=0o600)
    return p_path


def clear_thin_pause(
    cache_dir: Path,
    *,
    policy: Mapping[str, Any] | None = None,
    control_dir: Path | str | None = None,
) -> bool:
    """Remove the central `sf` pause marker. Returns True if a marker was removed."""
    p_path = pause_marker_path(cache_dir, policy=policy, control_dir=control_dir)
    try:
        p_path.unlink()
        return True
    except FileNotFoundError:
        return False


def register_active_run(
    cache_dir: Path,
    *,
    run_id: str,
    provider: str,
    model_alias: str,
    model_id: str,
    sandbox: str,
    workdir: str,
    lane_id: str | None = None,
    detached: bool = False,
    pid: int | None = None,
    started_at: float | None = None,
    receipt_path: Path | str | None = None,
    policy: Mapping[str, Any] | None = None,
    control_dir: Path | str | None = None,
) -> Path:
    """Atomically record a live `sf` run under `<control_dir>/active/<run_id>.json` (no secrets)."""
    ctrl = resolve_control_dir(cache_dir, policy=policy, override=control_dir)
    active_dir = ctrl / ACTIVE_RUNS_DIRNAME
    marker = active_dir / f"{run_id}.json"
    now = time.time() if started_at is None else float(started_at)
    raw_receipt = receipt_path if receipt_path is not None else (Path(cache_dir) / "runs" / run_id / "receipt.json")
    norm_receipt = os.path.abspath(os.path.expanduser(str(raw_receipt)))
    payload = {
        "run_id": run_id,
        "pid": os.getpid() if pid is None else int(pid),
        "provider": provider,
        "model_alias": model_alias,
        "model_id": model_id,
        "lane_id": lane_id,
        "sandbox": sandbox,
        "workdir": workdir,
        "detached": bool(detached),
        "started_at": round(now, 3),
        "receipt_path": norm_receipt,
    }
    _atomic_write_text(marker, json.dumps(payload, sort_keys=True) + "\n", mode=0o600)
    return marker


def unregister_active_run(
    cache_dir: Path,
    run_id: str,
    *,
    policy: Mapping[str, Any] | None = None,
    control_dir: Path | str | None = None,
) -> None:
    """Best-effort removal of a finished run's active marker."""
    ctrl = resolve_control_dir(cache_dir, policy=policy, override=control_dir)
    marker = ctrl / ACTIVE_RUNS_DIRNAME / f"{run_id}.json"
    try:
        marker.unlink(missing_ok=True)
    except OSError:
        pass


def list_active_runs(
    cache_dir: Path,
    *,
    prune_stale: bool = True,
    policy: Mapping[str, Any] | None = None,
    control_dir: Path | str | None = None,
) -> list[dict[str, Any]]:
    """Return currently active `sf` runs, reaping markers whose PIDs have exited or receipts published."""
    ctrl = resolve_control_dir(cache_dir, policy=policy, override=control_dir)
    active_dir = ctrl / ACTIVE_RUNS_DIRNAME
    try:
        if not active_dir.is_dir():
            return []
        entries = list(active_dir.iterdir())
    except OSError:
        return []
    now = time.time()
    live: list[dict[str, Any]] = []
    for path in entries:
        if not path.name.endswith(".json") or path.name.startswith("."):
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(data, Mapping):
            continue
        raw_pid = data.get("pid")
        pid = int(raw_pid) if isinstance(raw_pid, int) and not isinstance(raw_pid, bool) else -1
        run_id = str(data.get("run_id") or "")
        recorded_receipt = data.get("receipt_path")
        receipt_file = (
            Path(recorded_receipt)
            if isinstance(recorded_receipt, str) and recorded_receipt
            else (Path(cache_dir) / "runs" / run_id / "receipt.json")
        )
        try:
            receipt_done = bool(run_id) and receipt_file.is_file()
        except OSError:
            receipt_done = False
        if receipt_done or not pid_alive(pid):
            if prune_stale:
                try:
                    path.unlink(missing_ok=True)
                except OSError:
                    pass
            continue
        rec = dict(data)
        started = rec.get("started_at")
        if isinstance(started, (int, float)) and not isinstance(started, bool):
            rec["elapsed_s"] = round(max(0.0, now - float(started)), 1)
        live.append(rec)
    live.sort(key=lambda r: float(r.get("started_at") or 0.0))
    return live
