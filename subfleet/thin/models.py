"""Model alias resolution, provider selection, and core dataclasses for thin Subfleet."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping

from ..policy import (
    DEFAULT_POLICY_PATH,
    PolicyError,
    load_policy,
    resolve_model as policy_resolve_model,
    routing_chain,
)

SUPPORTED_PROVIDERS = ("codex", "claude", "agy")

#: Built-in Antigravity / Gemini model aliases (matching global model-routing rules).
#: `hydrogen*` redirects to `gemini-helium-*` per the 2026-12-19 deprecation ruling.
AGY_MODEL_ALIASES: dict[str, tuple[str, str | None]] = {
    "neon": ("gemini-4-neon-high", "high"),
    "neon-high": ("gemini-4-neon-high", "high"),
    "neon-xhigh": ("gemini-4-neon-xhigh", "xhigh"),
    "neon-medium": ("gemini-4-neon-medium", "medium"),
    "neon-low": ("gemini-4-neon-low", "low"),
    "helium": ("gemini-helium-high", "high"),
    "helium-high": ("gemini-helium-high", "high"),
    "helium-xhigh": ("gemini-helium-xhigh", "xhigh"),
    "helium-medium": ("gemini-helium-medium", "medium"),
    "helium-low": ("gemini-helium-low", "low"),
    "hydrogen": ("gemini-helium-high", "high"),
    "hydrogen-high": ("gemini-helium-high", "high"),
    "hydrogen-xhigh": ("gemini-helium-xhigh", "xhigh"),
    "hydrogen-medium": ("gemini-helium-medium", "medium"),
    "hydrogen-low": ("gemini-helium-low", "low"),
    "carbon": ("gemini-4-carbon-high", "high"),
    "carbon-high": ("gemini-4-carbon-high", "high"),
    "carbon-medium": ("gemini-4-carbon-medium", "medium"),
    "carbon-low": ("gemini-4-carbon-low", "low"),
    "agy-opus": ("claude-opus-5-5-high", "high"),
    "gemini-pro": ("gemini-4-neon-high", "high"),
    "gemini-flash": ("gemini-helium-high", "high"),
}

#: Direct model-id prefixes recognized without a policy entry.
_DIRECT_PROVIDER_PREFIXES: tuple[tuple[str, str], ...] = (
    ("gpt-", "codex"),
    ("o1-", "codex"),
    ("o3-", "codex"),
    ("o4-", "codex"),
    ("codex-", "codex"),
    ("claude-", "claude"),
    ("gemini-", "agy"),
)


@dataclass(frozen=True)
class ModelSpec:
    """Resolved model target for a thin run."""

    alias: str
    provider: str
    model_id: str
    effort: str | None = None


@dataclass(frozen=True)
class ThinLane:
    """Lightweight representation of one subscription lane."""

    lane_id: str
    provider: str
    account_key: str
    credential_ref: str
    credential_kind: str
    home: str | None = None
    enabled: bool = True
    desktop: bool = False
    label: str | None = None
    identity: str | None = None

    @property
    def email(self) -> str | None:
        for candidate in (self.label, self.account_key.partition(":")[2]):
            if candidate and "@" in candidate and not any(ch.isspace() for ch in candidate):
                return candidate
        return None

    def matches_pin(self, pin: str) -> bool:
        needle = pin.strip()
        if not needle:
            return False
        lowered = needle.casefold()
        candidates = {
            self.lane_id.casefold(),
            self.account_key.casefold(),
        }
        if self.email:
            candidates.add(self.email.casefold())
        if self.label:
            candidates.add(self.label.casefold())
        if self.home:
            try:
                candidates.add(str(Path(self.home).expanduser().resolve()).casefold())
            except OSError:
                candidates.add(self.home.casefold())
            candidates.add(self.home.casefold())
        return lowered in candidates


@dataclass(frozen=True)
class ThinRunRequest:
    """Inputs to a single thin-subagent run."""

    prompt: str
    workdir: Path
    model: ModelSpec
    sandbox: str = "read-only"  # "read-only" | "workspace-write" | "danger-full-access"
    worktree: bool = False
    keep_worktree: bool = False
    out_path: Path | None = None
    lane_pin: str | None = None
    exclusions: tuple[str, ...] = ()
    allow_desktop: bool = False
    timeout_s: int = 1800
    max_failovers: int = 3
    run_id: str | None = None
    artifacts_dir: Path | None = None
    extra_dirs: tuple[Path, ...] = ()


@dataclass
class AttemptRecord:
    """Compact summary of a single provider attempt."""

    lane_id: str
    account_key: str
    exit_code: int
    outcome: str
    duration_s: float
    error: str | None = None


DEFAULT_MAX_RECEIPT_BYTES = 4096
DEFAULT_MAX_ERROR_CHARS = 512
DEFAULT_MAX_ATTEMPT_ERROR_CHARS = 300


def _clip_str(text: str | None, limit: int) -> str | None:
    if text is None or len(text) <= limit:
        return text
    if limit <= 3:
        return text[:limit]
    return text[: limit - 3] + "..."


@dataclass
class ThinRunResult:
    """Structured outcome of a thin run (strictly <=4 KB when serialized as receipt.json)."""

    run_id: str
    status: str  # "ok" | "failed" | "timeout" | "no_lane" | "refused" | "busy" | "write_stop" | "paused"
    exit_code: int
    provider: str
    model_alias: str
    model_id: str
    effort: str | None
    lane_id: str | None
    account_key: str | None
    workdir: str
    sandbox: str
    worktree_used: bool
    worktree_cleaned: bool
    head_before: str | None
    head_after: str | None
    duration_s: float
    worktree_path: str | None = None
    worktree_preserved_reason: str | None = None
    auth_sync_error: str | None = None
    result_text: str = ""
    result_path: str | None = None
    deliverable_path: str | None = None
    patch_path: str | None = None
    patch_scope: str | None = None
    receipt_path: str | None = None
    patch_bytes: int = 0
    patch_truncated: bool = False
    error: str | None = None
    attempts: list[AttemptRecord] = field(default_factory=list)

    def receipt_dict(self, *, max_bytes: int = DEFAULT_MAX_RECEIPT_BYTES) -> dict[str, Any]:
        import json as _json

        def _build(err_lim: int, att_err_lim: int, reason_lim: int, max_attempts: int | None = None) -> dict[str, Any]:
            atts = self.attempts if max_attempts is None else self.attempts[-max_attempts:]
            return {
                "run_id": self.run_id,
                "status": self.status,
                "exit_code": self.exit_code,
                "provider": self.provider,
                "model_alias": self.model_alias,
                "model_id": self.model_id,
                "effort": self.effort,
                "lane_id": self.lane_id,
                "account_key": self.account_key,
                "workdir": self.workdir,
                "sandbox": self.sandbox,
                "worktree_used": self.worktree_used,
                "worktree_cleaned": self.worktree_cleaned,
                "worktree_path": self.worktree_path,
                "worktree_preserved_reason": _clip_str(self.worktree_preserved_reason, reason_lim),
                "auth_sync_error": _clip_str(self.auth_sync_error, reason_lim),
                "head_before": self.head_before,
                "head_after": self.head_after,
                "duration_s": round(self.duration_s, 3),
                "result_bytes": len(self.result_text.encode("utf-8", errors="replace")),
                "result_path": self.result_path,
                "deliverable_path": self.deliverable_path,
                "patch_path": self.patch_path,
                "patch_scope": self.patch_scope,
                "receipt_path": self.receipt_path,
                "patch_bytes": self.patch_bytes,
                "patch_truncated": self.patch_truncated,
                "error": _clip_str(self.error, err_lim),
                "attempts": [
                    {
                        "lane_id": a.lane_id,
                        "account_key": a.account_key,
                        "exit_code": a.exit_code,
                        "outcome": a.outcome,
                        "duration_s": round(a.duration_s, 3),
                        "error": _clip_str(a.error, att_err_lim),
                    }
                    for a in atts
                ],
            }

        for err_lim, att_lim, reason_lim, max_att in (
            (DEFAULT_MAX_ERROR_CHARS, DEFAULT_MAX_ATTEMPT_ERROR_CHARS, 160, None),
            (256, 120, 120, None),
            (128, 60, 80, 4),
            (64, 0, 48, 2),
        ):
            payload = _build(err_lim, att_lim, reason_lim, max_att)
            if len(_json.dumps(payload, indent=2, sort_keys=True).encode("utf-8")) <= max_bytes:
                return payload
        return _build(64, 0, 32, 1)


def load_effective_policy(subfleet_home: Path) -> dict[str, Any]:
    """Load `~/.subfleet/policy.json` if present, otherwise built-in defaults."""
    user_policy = subfleet_home / "policy.json"
    if user_policy.is_file():
        return load_policy(user_policy)
    return load_policy(DEFAULT_POLICY_PATH)


def resolve_model_spec(
    policy: Mapping[str, Any],
    *,
    model: str | None = None,
    task: str | None = None,
    tier: str | None = None,
    caller_family: str | None = None,
    effort: str | None = None,
) -> ModelSpec:
    """Resolve an explicit model alias/id or `(task, tier)` into a `ModelSpec`.

    Checks Antigravity/Gemini aliases first (including `hydrogen -> helium`),
    then `policy["models"]` via `subfleet.policy.resolve_model`, then direct
    provider model-id prefixes (`gpt-*`, `claude-*`, `gemini-*`).
    """
    if model is not None:
        raw = model.strip()
        if not raw:
            raise ValueError("model must be non-empty")
        lowered = raw.lower()

        if lowered in AGY_MODEL_ALIASES:
            model_id, default_effort = AGY_MODEL_ALIASES[lowered]
            return ModelSpec(
                alias=lowered,
                provider="agy",
                model_id=model_id,
                effort=effort if effort is not None else default_effort,
            )

        short: str | None = None
        for candidate in (raw, lowered):
            try:
                short = policy_resolve_model(policy, candidate, note=False)
                break
            except PolicyError:
                continue

        if short is not None:
            entry = policy["models"][short]
            if entry.get("resume_only"):
                raise ValueError(f"model {raw!r} is resume-only and cannot be used for fresh thin runs")
            return ModelSpec(
                alias=short,
                provider=str(entry["provider"]),
                model_id=str(entry["id"]),
                effort=effort if effort is not None else entry.get("effort"),
            )

        for prefix, provider in _DIRECT_PROVIDER_PREFIXES:
            if lowered.startswith(prefix):
                return ModelSpec(
                    alias=raw,
                    provider=provider,
                    model_id=raw,
                    effort=effort,
                )

        raise ValueError(
            f"unknown model {raw!r}; use a policy alias (astra, opus, sonnet, haiku, fable, terra, luna), "
            "an Antigravity alias (neon, neon-xhigh, helium, helium-xhigh, carbon), or a full model id"
        )

    effective_task = task or "research"
    chains = policy.get("chains") or {}
    if effective_task not in chains:
        known_tasks = ", ".join(sorted(chains)) if isinstance(chains, Mapping) else ""
        raise ValueError(f"unknown task {effective_task!r}; expected one of: {known_tasks}")
    tiers = list(policy.get("tiers") or ("trivial", "easy", "standard", "hard"))
    if tier is not None:
        if tier not in tiers:
            raise ValueError(f"unknown tier {tier!r}; expected one of {', '.join(tiers)}")
        tier_index = tiers.index(tier)
    else:
        tier_index = min(2, len(tiers) - 1)  # default to "standard"

    chain = routing_chain(
        policy,
        effective_task,
        tier_index,
        caller_family=caller_family,
    )
    if not chain:
        raise ValueError(f"no routing chain configured for task={effective_task!r} tier={tier!r}")
    chosen = chain[0]
    entry = policy["models"][chosen]
    return ModelSpec(
        alias=chosen,
        provider=str(entry["provider"]),
        model_id=str(entry["id"]),
        effort=effort if effort is not None else entry.get("effort"),
    )


def resolve_default_sandbox(
    *,
    sandbox: str | None = None,
    write: bool = False,
    task: str | None = None,
) -> str:
    """Resolve sandbox mode: explicit `-s` wins, else `--write` or `--task build` -> workspace-write."""
    if sandbox is not None:
        if sandbox not in ("read-only", "workspace-write", "danger-full-access"):
            raise ValueError(f"invalid sandbox {sandbox!r}")
        return sandbox
    if write or task == "build":
        return "workspace-write"
    return "read-only"
