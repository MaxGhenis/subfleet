"""Multi-account lane discovery, quota ranking, and cooldown routing for thin Subfleet.

Reuses `~/.subfleet/lanes.json` (20 Claude + 6 Codex accounts) plus a virtual
`agy` lane for Gemini/Antigravity models. Quota readings come from:
1. Optional fresh readings from `~/.subfleet/subfleet.db` via `Offline` (if present).
2. Thin local cache (`~/.cache/subfleet-thin/state.json`, <20 KB) storing recent
   probes and transient cooldowns from 429/quota/auth failures.
3. Optional on-demand stateless probes via `CodexAdapter.probe_status` / `ClaudeAdapter.probe`.
"""

from __future__ import annotations

import json
import os
import shutil
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Sequence

from ..contracts import Credential, Lane, LaneOwner
from .env import resolve_lane_credential
from .models import ModelSpec, ThinLane

DEFAULT_QUOTA_COOLDOWN_S = 1800  # 30 minutes after a 429 / usage-limit hit
DEFAULT_AUTH_COOLDOWN_S = 3600   # 60 minutes after an auth failure
DEFAULT_PROBE_CACHE_TTL_S = 300  # 5 minutes


def default_subfleet_home() -> Path:
    raw = os.environ.get("SUBFLEET_HOME")
    if raw:
        return Path(raw).expanduser()
    return Path.home() / ".subfleet"


def default_thin_cache_dir() -> Path:
    raw = os.environ.get("SF_CACHE_DIR")
    if raw:
        return Path(raw).expanduser()
    xdg = os.environ.get("XDG_CACHE_HOME")
    base = Path(xdg).expanduser() if xdg else Path.home() / ".cache"
    return base / "subfleet-thin"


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
    tmp = path.parent / f".{path.name}.{os.getpid()}.tmp"
    text = json.dumps(payload, indent=2, sort_keys=True) + "\n"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, text.encode("utf-8"))
        os.fsync(fd)
    finally:
        os.close(fd)
    os.replace(tmp, path)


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
    """Tiny JSON state file (<20 KB) for thin cooldowns and probe cache."""

    def __init__(self, cache_dir: Path | None = None) -> None:
        self.cache_dir = Path(cache_dir) if cache_dir is not None else default_thin_cache_dir()
        self.state_path = self.cache_dir / "state.json"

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

    def record_cooldown(self, lane_id: str, reason: str, duration_s: int, *, now: float | None = None) -> None:
        ts = _now_epoch() if now is None else now
        state = self.load()
        cooldowns = dict(state.get("cooldowns") or {})
        cooldowns[lane_id] = {
            "until": ts + max(1, duration_s),
            "reason": reason,
            "recorded_at": ts,
        }
        state["cooldowns"] = cooldowns
        self.save(state)

    def clear_cooldown(self, lane_id: str) -> None:
        state = self.load()
        cooldowns = dict(state.get("cooldowns") or {})
        if lane_id in cooldowns:
            del cooldowns[lane_id]
            state["cooldowns"] = cooldowns
            self.save(state)

    def record_used(self, lane_id: str, *, now: float | None = None) -> None:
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
        now: float | None = None,
    ) -> None:
        ts = _now_epoch() if now is None else now
        state = self.load()
        readings = dict(state.get("readings") or {})
        readings[lane_id] = {
            "headroom": headroom,
            "status": status,
            "observed_at": ts,
        }
        state["readings"] = readings
        self.save(state)


def load_lanes(subfleet_home: Path | None = None, *, include_agy: bool = True) -> list[ThinLane]:
    """Load lanes from `~/.subfleet/lanes.json` and append virtual `agy` lane."""
    home = default_subfleet_home() if subfleet_home is None else Path(subfleet_home)
    lanes: list[ThinLane] = []
    roster_path = home / "lanes.json"
    if roster_path.is_file():
        try:
            raw = json.loads(roster_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            raw = []
        if isinstance(raw, list):
            for row in raw:
                if not isinstance(row, Mapping):
                    continue
                lane_id = str(row.get("lane_id") or "").strip()
                provider = str(row.get("provider") or "").strip()
                if not lane_id or not provider:
                    continue
                lanes.append(
                    ThinLane(
                        lane_id=lane_id,
                        provider=provider,
                        account_key=str(row.get("account_key") or f"{provider}:{lane_id}"),
                        credential_ref=str(row.get("credential_ref") or row.get("home") or ""),
                        credential_kind=str(row.get("credential_kind") or ("home" if provider == "codex" else "keychain-token")),
                        home=str(row["home"]) if row.get("home") else None,
                        enabled=bool(row.get("enabled", True)),
                        desktop=bool(row.get("desktop", False)),
                        label=str(row["label"]) if row.get("label") else None,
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


def read_offline_quota(
    subfleet_home: Path,
    *,
    model_id: str | None = None,
    now: float | None = None,
) -> tuple[dict[str, float], dict[str, tuple[float, str]]]:
    """Best-effort read of fresh headroom and active closures from the local store.

    Respects closure `scope` (`"account"` always applies; a model-scoped closure
    applies only when `model_id` matches or when `model_id` is None).
    Returns `(headroom_by_lane, closures_by_lane)` without ever requiring the daemon.
    """
    ts = _now_epoch() if now is None else now
    try:
        from ..offline import Offline

        reader = Offline(subfleet_home)
        if not reader.store_path().is_file():
            return {}, {}
        status = reader.status()
    except Exception:
        return {}, {}

    # Compute worst-window remaining headroom (1.0 - max(utilization)) per lane from readings.
    max_util: dict[str, float] = {}
    for row in status.get("readings") or ():
        if not isinstance(row, Mapping):
            continue
        lane_id = row.get("lane_id")
        util = row.get("utilization")
        scope = str(row.get("scope") or "account")
        if model_id is not None and scope not in ("account", model_id):
            continue
        if not lane_id or not isinstance(util, (int, float)):
            continue
        obs = _parse_iso_epoch(row.get("observed_at"))
        if obs is not None and (ts - obs) > 3600:
            continue
        u = max(0.0, min(1.0, float(util)))
        if lane_id not in max_util or u > max_util[lane_id]:
            max_util[lane_id] = u

    headroom = {lane_id: round(1.0 - util, 4) for lane_id, util in max_util.items()}

    closures: dict[str, tuple[float, str]] = {}
    for row in status.get("closures") or ():
        if not isinstance(row, Mapping):
            continue
        lane_id = row.get("lane_id")
        scope = str(row.get("scope") or "account")
        if model_id is not None and scope not in ("account", model_id):
            continue
        until = _parse_iso_epoch(row.get("until_at"))
        if lane_id and until is not None and until > ts:
            reason = str(row.get("reason") or row.get("kind") or "closed")
            prev = closures.get(lane_id)
            if prev is None or until > prev[0]:
                closures[lane_id] = (until, reason)

    return headroom, closures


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
    """Rank eligible lanes for `model.provider` from highest headroom to lowest.

    Respects enabled status, desktop protection, explicit pins (`-a`/`--lane`),
    exclusions (`-x`), local cooldowns, and optional offline daemon readings.
    Least-recently-used breaks ties so work spreads naturally across accounts.
    """
    ts = _now_epoch() if now is None else now
    state = state_store.load() if state_store is not None else {}
    cooldowns: Mapping[str, Any] = state.get("cooldowns") or {}
    cached_readings: Mapping[str, Any] = state.get("readings") or {}
    last_used: Mapping[str, Any] = state.get("last_used") or {}

    offline_headroom: dict[str, float] = {}
    offline_closures: dict[str, tuple[float, str]] = {}
    if subfleet_home is not None and model.provider in ("codex", "claude"):
        offline_headroom, offline_closures = read_offline_quota(
            subfleet_home, model_id=model.model_id, now=ts
        )

    candidates: list[tuple[tuple[Any, ...], RankedLane]] = []
    for lane in lanes:
        if lane.provider != model.provider:
            continue
        if not lane.enabled:
            continue
        if lane_pin is not None:
            if not lane.matches_pin(lane_pin):
                continue
        else:
            if lane.desktop and not allow_desktop:
                continue
        if any(lane.matches_pin(ex) for ex in exclusions):
            continue

        # Merge cooldowns from thin state + offline closures.
        cooled_until: float | None = None
        cooldown_reason: str | None = None
        cd = cooldowns.get(lane.lane_id)
        if isinstance(cd, Mapping):
            until = cd.get("until")
            if isinstance(until, (int, float)) and until > ts:
                cooled_until = float(until)
                cooldown_reason = str(cd.get("reason") or "cooldown")
        off_cd = offline_closures.get(lane.lane_id)
        if off_cd is not None and (cooled_until is None or off_cd[0] > cooled_until):
            cooled_until, cooldown_reason = off_cd

        # Merge headroom from fresh thin probe cache, falling back to offline readings.
        headroom: float | None = None
        source = "roster"
        cached = cached_readings.get(lane.lane_id)
        if isinstance(cached, Mapping):
            obs = cached.get("observed_at")
            val = cached.get("headroom")
            if isinstance(obs, (int, float)) and (ts - obs) <= DEFAULT_PROBE_CACHE_TTL_S and isinstance(val, (int, float)):
                headroom = max(0.0, min(1.0, float(val)))
                source = "probe-cache"
        if headroom is None and lane.lane_id in offline_headroom:
            headroom = offline_headroom[lane.lane_id]
            source = "offline-db"

        # Skip cooled lanes unless the caller explicitly pinned this exact lane.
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
        # 2. Measured headroom above 0.05 before unmeasured before near-empty
        # 3. Higher headroom first
        # 4. Least recently used first (spreads load evenly across accounts)
        # 5. Stable lane_id tie-breaker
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
        key = (1 if lane.desktop else 0, bucket, hr_sort, used_ts, lane.lane_id)
        candidates.append((key, ranked))

    candidates.sort(key=lambda pair: pair[0])
    return [item for _, item in candidates]


def probe_lane_live(
    lane: ThinLane,
    *,
    state_store: ThinStateStore | None = None,
    credential_runner: Any = None,
) -> dict[str, Any]:
    """Run a fast stateless usage probe for one lane via the existing v2 adapters."""
    if lane.provider == "agy":
        found = shutil.which(os.environ.get("SF_AGY_BIN") or "agy") or str(Path.home() / ".local" / "bin" / "agy")
        ok = Path(found).is_file() and os.access(found, os.X_OK)
        return {"lane_id": lane.lane_id, "provider": "agy", "status": "ok" if ok else "missing-cli", "headroom": None}

    contract_lane = Lane(
        lane_id=lane.lane_id,
        provider=lane.provider,
        account_key=lane.account_key,
        credential=Credential(
            provider=lane.provider,
            kind=lane.credential_kind,
            ref=lane.home or lane.credential_ref,
        ),
        home=lane.home,
        owner=LaneOwner.V2,
        desktop=lane.desktop,
        enabled=lane.enabled,
        label=lane.label,
    )

    try:
        cred_env = resolve_lane_credential(lane, runner=credential_runner)
    except Exception as exc:
        return {"lane_id": lane.lane_id, "provider": lane.provider, "status": f"cred-error: {exc}", "headroom": None}

    readings = ()
    status = "ok"
    if lane.provider == "codex":
        from ..adapters.codex import CodexAdapter

        result = CodexAdapter().probe_status(contract_lane, cred_env)
        status = str(result.get("status") or "unknown")
        readings = result.get("readings") or ()
    elif lane.provider == "claude":
        from ..adapters.claude import ClaudeAdapter

        readings = ClaudeAdapter().probe(contract_lane, cred_env)
        status = "ok" if readings else "unmeasured"

    utils = [
        max(0.0, min(1.0, float(r.utilization)))
        for r in readings
        if getattr(r, "utilization", None) is not None
    ]
    headroom = round(1.0 - max(utils), 4) if utils else None
    if state_store is not None:
        state_store.record_headroom(lane.lane_id, headroom, status=status)
        if status in ("limited", "revoked", "auth-dead"):
            state_store.record_cooldown(
                lane.lane_id,
                status,
                DEFAULT_AUTH_COOLDOWN_S if status in ("revoked", "auth-dead") else DEFAULT_QUOTA_COOLDOWN_S,
            )
    return {
        "lane_id": lane.lane_id,
        "provider": lane.provider,
        "status": status,
        "headroom": headroom,
    }
