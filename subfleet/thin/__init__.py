"""Thin native-subagent runner for Subfleet (`sf`).

Reuses the existing multi-account roster (`~/.subfleet/lanes.json`), policy
model aliases (`~/.subfleet/policy.json`), credentials, and quota probes while
matching native subagents in every other regard:

- In-place `--workdir` execution by default (reusing `.venv`, `node_modules`,
  and build caches); opt-in `--worktree` auto-cleans on exit.
- Shared host caches (`UV_CACHE_DIR`, `XDG_CACHE_HOME`, `PIP_CACHE_DIR`, etc.)
  with strict cross-vendor API-key scrubbing.
- Zero lane-home bloat (ephemeral `CODEX_HOME` with `auth.json`-only seeding
  and refresh sync-back, `claude --no-session-persistence`, `agy conversations
  clean`).
- Patch + markdown + compact JSON receipt artifacts (`<100 KB`), zero archive
  snapshots, and zero required daemon.
"""

from __future__ import annotations

from .models import ModelSpec, ThinLane, ThinRunRequest, ThinRunResult

__all__ = [
    "ModelSpec",
    "ThinLane",
    "ThinRunRequest",
    "ThinRunResult",
]
