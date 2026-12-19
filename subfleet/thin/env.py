"""Native-parity environment construction and zero-bloat ephemeral Codex homes.

Key design guarantees:
1. Shared host caches and virtualenvs (`UV_CACHE_DIR`, `XDG_CACHE_HOME`,
   `PIP_CACHE_DIR`, `NPM_CONFIG_CACHE`, `CARGO_HOME`, `RUSTUP_HOME`,
   `VIRTUAL_ENV`, `UV_PROJECT_ENVIRONMENT`, `GOMODCACHE`, `HF_HOME`) are
   inherited/preserved so thin subagents reuse everything native subagents do.
2. Foreign/ambient API keys and OAuth tokens are always scrubbed before
   injecting ONLY the chosen lane's subscription credential.
3. `ThinCodexHome` isolates Codex's `CODEX_HOME` into a per-run temp directory
   seeded with only `auth.json` (mode 0600) and a read-only `config.toml` link.
   All SQLite history/state (`thread_history_1.sqlite`, `state_5.sqlite`,
   `sessions/`, `shell_snapshots/`) lands in temp and is deleted on exit; only
   a genuinely refreshed `auth.json` is atomically synced back under `auth.lock`.
"""

from __future__ import annotations

import fcntl
import json
import os
import tempfile
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from ..contracts import Credential
from ..credentials import resolve_credential
from .models import ThinLane

#: Environment variables preserved for native-subagent parity (shared caches, toolchains, locale).
SHARED_ENV_NAMES: frozenset[str] = frozenset({
    # Core user / OS environment
    "HOME",
    "USER",
    "LOGNAME",
    "SHELL",
    "PATH",
    "TERM",
    "TMPDIR",
    "TZ",
    "SSH_AUTH_SOCK",
    "SSL_CERT_FILE",
    "SSL_CERT_DIR",
    "REQUESTS_CA_BUNDLE",
    "CURL_CA_BUNDLE",
    "NODE_EXTRA_CA_CERTS",
    # Locale
    "LANG",
    "LC_ALL",
    "LC_CTYPE",
    "LC_COLLATE",
    "LC_MESSAGES",
    "LC_MONETARY",
    "LC_NUMERIC",
    "LC_TIME",
    "__CF_USER_TEXT_ENCODING",
    # Proxy / networking
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "NO_PROXY",
    "http_proxy",
    "https_proxy",
    "all_proxy",
    "no_proxy",
    # Threading / BLAS
    "OMP_NUM_THREADS",
    "OPENBLAS_NUM_THREADS",
    "MKL_NUM_THREADS",
    "NUMEXPR_NUM_THREADS",
    "VECLIB_MAXIMUM_THREADS",
    "PYTEST_XDIST_AUTO_NUM_WORKERS",
    # Shared package / language / virtualenv caches (native subagent reuse!)
    "XDG_CACHE_HOME",
    "XDG_CONFIG_HOME",
    "XDG_DATA_HOME",
    "UV_CACHE_DIR",
    "UV_PYTHON_INSTALL_DIR",
    "UV_PROJECT_ENVIRONMENT",
    "VIRTUAL_ENV",
    "CONDA_PREFIX",
    "PIP_CACHE_DIR",
    "NPM_CONFIG_CACHE",
    "YARN_CACHE_FOLDER",
    "PNPM_HOME",
    "CARGO_HOME",
    "RUSTUP_HOME",
    "GOPATH",
    "GOMODCACHE",
    "GOCACHE",
    "HF_HOME",
    "TORCH_HOME",
    "PLAYWRIGHT_BROWSERS_PATH",
    # Git / developer tooling
    "GIT_AUTHOR_NAME",
    "GIT_AUTHOR_EMAIL",
    "GIT_COMMITTER_NAME",
    "GIT_COMMITTER_EMAIL",
    "EDITOR",
    "VISUAL",
    "PAGER",
})

#: Credential variables always stripped from ambient environment before lane injection.
SCRUBBED_CREDENTIALS: frozenset[str] = frozenset({
    "OPENAI_API_KEY",
    "OPENAI_ADMIN_KEY",
    "OPENAI_ORG_ID",
    "CODEX_API_KEY",
    "CODEX_HOME",
    "ANTHROPIC_API_KEY",
    "ANTHROPIC_AUTH_TOKEN",
    "CLAUDE_CODE_OAUTH_TOKEN",
    "CLAUDE_CONFIG_DIR",
    "GEMINI_API_KEY",
    "GOOGLE_API_KEY",
})


def build_thin_env(
    provider: str,
    credential_env: Mapping[str, str] | None = None,
    *,
    base_env: Mapping[str, str] | None = None,
    ca_bundle: str | None = None,
) -> dict[str, str]:
    """Build a child environment reusing host caches while scrubbing foreign credentials."""
    source = os.environ if base_env is None else base_env
    env: dict[str, str] = {}
    for key in SHARED_ENV_NAMES:
        if key in source:
            env[key] = source[key]

    # Ensure shared cache roots exist explicitly even when unset in launchd/minimal shells.
    home = env.get("HOME") or str(Path.home())
    env.setdefault("XDG_CACHE_HOME", str(Path(home) / ".cache"))
    env.setdefault("UV_CACHE_DIR", str(Path(env["XDG_CACHE_HOME"]) / "uv"))

    # Guarantee no ambient API keys survive before applying the chosen lane's subscription credential.
    for secret_key in SCRUBBED_CREDENTIALS:
        env.pop(secret_key, None)

    if provider == "codex" and ca_bundle and not any(
        k in env for k in ("SSL_CERT_FILE", "REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE")
    ):
        env["SSL_CERT_FILE"] = ca_bundle

    if credential_env:
        for key, value in credential_env.items():
            # Prevent cross-vendor credential injection even if passed by a buggy caller.
            if provider == "codex" and key.startswith(("ANTHROPIC_", "CLAUDE_", "GEMINI_", "GOOGLE_")):
                continue
            if provider == "claude" and key.startswith(("OPENAI_", "CODEX_", "GEMINI_", "GOOGLE_")):
                continue
            if provider == "agy" and key.startswith(("OPENAI_", "CODEX_", "ANTHROPIC_", "CLAUDE_")):
                continue
            env[key] = value

    return env


def resolve_lane_credential(lane: ThinLane, *, runner: Any = None) -> dict[str, str]:
    """Resolve a lane's subscription credential without persisting secrets to disk."""
    if lane.provider == "agy":
        return {}
    cred = Credential(
        provider=lane.provider,
        kind=lane.credential_kind,
        ref=lane.home or lane.credential_ref,
    )
    return resolve_credential(cred, runner=runner)


def _read_auth_json(path: Path) -> dict[str, Any] | None:
    try:
        raw = path.read_text(encoding="utf-8")
        data = json.loads(raw)
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def _has_tokens(data: Mapping[str, Any]) -> bool:
    tokens = data.get("tokens")
    if isinstance(tokens, Mapping) and tokens.get("access_token"):
        return True
    return bool(data.get("access_token"))


def _should_sync_auth(source_data: Mapping[str, Any] | None, ephemeral_data: Mapping[str, Any] | None) -> bool:
    """Return True only when the ephemeral auth.json is valid and newer/refreshed."""
    if not ephemeral_data or not _has_tokens(ephemeral_data):
        return False
    if source_data is None:
        return True
    src_refresh = str(source_data.get("last_refresh") or "")
    eph_refresh = str(ephemeral_data.get("last_refresh") or "")
    if eph_refresh and src_refresh:
        return eph_refresh > src_refresh
    if eph_refresh and not src_refresh:
        return True
    return ephemeral_data != source_data


class ThinCodexHome:
    """Ephemeral per-run `CODEX_HOME` that keeps `~/.subfleet/lanes/codex-N` at ~0 growth.

    Copies only `auth.json` (mode `0600`) and optionally symlinks read-only
    `config.toml` into a temporary directory. On exit, atomically syncs back
    `auth.json` ONLY if Codex refreshed the OAuth token, then deletes the
    temporary directory (discarding `thread_history_1.sqlite`, `state_5.sqlite`,
    `sessions/`, `shell_snapshots/`, `log/`, etc.).
    """

    def __init__(self, source_home: Path) -> None:
        self.source_home = Path(source_home).expanduser().resolve()
        self._tmpdir: tempfile.TemporaryDirectory[str] | None = None
        self.path: Path | None = None
        self._initial_auth: dict[str, Any] | None = None
        self.auth_synced: bool = False

    def __enter__(self) -> Path:
        source_auth = self.source_home / "auth.json"
        if not source_auth.is_file():
            raise FileNotFoundError(f"Codex lane auth.json not found: {source_auth}")

        self._tmpdir = tempfile.TemporaryDirectory(prefix="sf-codex-home-")
        tmp_path = Path(self._tmpdir.name)
        os.chmod(tmp_path, 0o700)

        dst_auth = tmp_path / "auth.json"
        data = source_auth.read_bytes()
        fd = os.open(dst_auth, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            os.write(fd, data)
        finally:
            os.close(fd)

        self._initial_auth = _read_auth_json(dst_auth)

        # Symlink config.toml read-only if present (keeps user's codex settings without copying state).
        source_cfg = self.source_home / "config.toml"
        if source_cfg.is_file():
            try:
                os.symlink(source_cfg, tmp_path / "config.toml")
            except OSError:
                pass

        self.path = tmp_path
        return tmp_path

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        try:
            if self.path is not None:
                self._maybe_sync_refreshed_auth(self.path / "auth.json")
        finally:
            if self._tmpdir is not None:
                self._tmpdir.cleanup()
                self._tmpdir = None
            self.path = None

    def _maybe_sync_refreshed_auth(self, ephemeral_auth: Path) -> None:
        if not ephemeral_auth.is_file():
            return
        ephemeral_data = _read_auth_json(ephemeral_auth)
        if not _should_sync_auth(self._initial_auth, ephemeral_data):
            return

        source_auth = self.source_home / "auth.json"
        lock_path = self.source_home / "auth.lock"
        raw = ephemeral_auth.read_bytes()
        lock_fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX)
            # Re-check against the live source file under lock so concurrent refreshes don't regress.
            current_source = _read_auth_json(source_auth)
            if not _should_sync_auth(current_source, ephemeral_data):
                return
            tmp_target = self.source_home / f".auth.json.thin.{os.getpid()}.tmp"
            out_fd = os.open(tmp_target, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            try:
                os.write(out_fd, raw)
                os.fsync(out_fd)
            finally:
                os.close(out_fd)
            os.replace(tmp_target, source_auth)
            self.auth_synced = True
        finally:
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
            os.close(lock_fd)
