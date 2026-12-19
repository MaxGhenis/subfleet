"""Native-parity environment construction and zero-bloat ephemeral Codex homes.

Key design guarantees:
1. Shared host caches and virtualenvs (`UV_CACHE_DIR`, `XDG_CACHE_HOME`,
   `PIP_CACHE_DIR`, `NPM_CONFIG_CACHE`, `CARGO_HOME`, `RUSTUP_HOME`,
   `VIRTUAL_ENV`, `UV_PROJECT_ENVIRONMENT`, `GOMODCACHE`, `HF_HOME`) are
   inherited/preserved so thin subagents reuse everything native subagents do.
2. Foreign/ambient API keys and OAuth tokens are always scrubbed before
   injecting ONLY the chosen lane's subscription credential.
3. `ThinCodexHome` isolates Codex's `CODEX_HOME` into a per-run temp directory
   seeded with only `auth.json` (mode 0600) and a copied `config.toml`, while
   holding an exclusive per-lane login lease (`.sf-codex-login.lock`) across the
   entire read -> execute -> atomic refresh write-back lifecycle to serialize
   concurrent `sf` runs against each other. Separately, `router.py` refuses any
   Codex lane owned/opened by `subfleetd` fail-closed (since `subfleetd` does
   not take `.sf-codex-login.lock`).
"""

from __future__ import annotations

import errno
import fcntl
import json
import os
import re
import shutil
import stat
import tempfile
import time
from collections.abc import Mapping
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ..contracts import Credential
from ..credentials import resolve_credential
from ..home_paths import PYTEST_MARKER, under_pytest
from ..launch_env import SESSION_PROBE_NAMES, session_name
from .models import ThinLane

CODEX_LOGIN_LEASE_NAME = ".sf-codex-login.lock"
_FRAC_SECONDS_RE = re.compile(r"(\.\d{6})\d+")


class AuthSyncError(RuntimeError):
    """Raised when syncing a refreshed Codex auth.json back to persistent storage fails."""


class CodexLoginLeaseBusyError(RuntimeError):
    """Raised when another active sf run already holds this Codex lane's login lease."""


class CodexLoginLeaseError(RuntimeError):
    """Raised when the local Codex login lease file cannot be opened or locked (not a credential fault)."""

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
    # Thin host gate overrides (preserved so nested sf calls honor WRITE_STOP and central pause)
    "SF_WRITE_STOP_PATH",
    "SF_CONTROL_DIR",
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
    """Build a child environment reusing host caches while scrubbing foreign credentials.

    Preserves active pytest session-isolation markers (`subfleet.launch_env`) so
    child processes launched inside tests remain subject to live-store guards.
    """
    source = os.environ if base_env is None else base_env
    env: dict[str, str] = {}
    for key in SHARED_ENV_NAMES:
        if key in source:
            env[key] = source[key]

    # Preserve test-session isolation markers when launched inside a live pytest session.
    probe = {k: source[k] for k in SESSION_PROBE_NAMES if k in source}
    if PYTEST_MARKER in probe and under_pytest(probe):
        for key, value in source.items():
            if session_name(key):
                env[key] = value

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
    ref = (
        (lane.home or lane.credential_ref)
        if lane.credential_kind == "home"
        else (lane.credential_ref or lane.home or "")
    )
    cred = Credential(
        provider=lane.provider,
        kind=lane.credential_kind,
        ref=ref,
    )
    return resolve_credential(cred, runner=runner)


def _read_regular_bytes(path: Path, *, limit: int = 1 << 20) -> bytes | None:
    """Read a regular file without following symlinks or blocking on FIFOs."""
    flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags)
    except OSError:
        return None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return None
        with os.fdopen(fd, "rb") as fh:
            fd = -1
            data = fh.read(limit + 1)
        if len(data) > limit:
            return None
        return data
    except OSError:
        return None
    finally:
        if fd >= 0:
            os.close(fd)


def _parse_auth_bytes(raw: bytes | None) -> dict[str, Any] | None:
    if not raw:
        return None
    try:
        data = json.loads(raw.decode("utf-8"))
        return data if isinstance(data, dict) else None
    except (UnicodeDecodeError, ValueError):
        return None


def _parse_refresh_epoch(stamp: Any) -> float | None:
    if not isinstance(stamp, str) or not stamp.strip():
        return None
    normalized = _FRAC_SECONDS_RE.sub(r"\1", stamp.strip().replace("Z", "+00:00"))
    try:
        dt = datetime.fromisoformat(normalized)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except ValueError:
        return None


def _has_tokens(data: Mapping[str, Any]) -> bool:
    tokens = data.get("tokens")
    if isinstance(tokens, Mapping) and tokens.get("access_token"):
        return True
    return bool(data.get("access_token"))


def _refresh_token_value(data: Mapping[str, Any] | None) -> str | None:
    if not isinstance(data, Mapping):
        return None
    tokens = data.get("tokens")
    if isinstance(tokens, Mapping):
        rt = tokens.get("refresh_token")
        if isinstance(rt, str) and rt:
            return rt
    rt = data.get("refresh_token")
    return rt if isinstance(rt, str) and rt else None


def _should_sync_auth(
    source_data: Mapping[str, Any] | None,
    ephemeral_data: Mapping[str, Any] | None,
    *,
    initial_data: Mapping[str, Any] | None = None,
) -> bool:
    """Return True when the live source is valid and ephemeral auth strictly advanced.

    Never recreates a deleted, unreadable, or malformed persistent `auth.json`
    (preserving explicit operator logout). Syncs when `last_refresh` strictly
    advances, OR when the single-use `refresh_token` itself rotated away from
    `initial_data` while `source_data` still matches `initial_data` unchanged
    (ensuring a rotated single-use refresh token is never silently dropped if
    `last_refresh` was missing or unparseable).
    """
    if not ephemeral_data or not _has_tokens(ephemeral_data):
        return False
    if source_data is None or not _has_tokens(source_data):
        return False
    if ephemeral_data == source_data:
        return False

    eph_ts = _parse_refresh_epoch(ephemeral_data.get("last_refresh"))
    if eph_ts is not None:
        src_ts = _parse_refresh_epoch(source_data.get("last_refresh"))
        if src_ts is not None:
            return eph_ts > src_ts
        # Source existed with valid tokens but lacked a timestamp; require initial_data match
        # (if provided) so we only upgrade from the snapshot we seeded from.
        if initial_data is not None:
            return source_data == initial_data
        return True

    # Fallback: if the single-use refresh token itself rotated from initial_data
    # and the live source is still byte-identical to initial_data under our lease,
    # never discard the new single-use refresh token.
    if initial_data is not None and source_data == initial_data:
        init_rt = _refresh_token_value(initial_data)
        eph_rt = _refresh_token_value(ephemeral_data)
        if init_rt and eph_rt and eph_rt != init_rt:
            return True
    return False


def _fsync_dir(directory: Path) -> None:
    try:
        dir_fd = os.open(directory, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(dir_fd)
    except OSError:
        pass
    finally:
        os.close(dir_fd)


def _atomic_write_private_bytes(target: Path, data: bytes, *, prefix: str) -> None:
    """Write `data` atomically to `target` with mode 0600, full flush, fsync, and dir fsync."""
    fd, tmp_name = tempfile.mkstemp(dir=target.parent, prefix=prefix)
    tmp_path = Path(tmp_name)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, target)
        _fsync_dir(target.parent)
    except BaseException:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def codex_lane_home_path(lane: ThinLane) -> Path | None:
    """Resolve a Codex lane's persistent home directory consistently across router, runner, and CLI."""
    if lane.provider != "codex":
        return None
    raw = (lane.home or lane.credential_ref or "").strip()
    return Path(raw).expanduser() if raw else None


def is_codex_login_leased(source_home: Path) -> bool:
    """Return True if another active `sf` process currently holds this Codex lane's login lease.

    Probes with a non-blocking shared lock (`LOCK_SH | LOCK_NB`) so concurrent
    read-only probes (`sf lanes`, `rank_lanes_detailed`) never contend with each
    other while still detecting an active runner's exclusive `LOCK_EX` lease.
    Never creates or modifies files in `source_home`.
    """
    lease_path = Path(source_home).expanduser() / CODEX_LOGIN_LEASE_NAME
    if not os.path.lexists(lease_path):
        return False
    flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(lease_path, flags)
    except OSError:
        return False
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return False
        try:
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except OSError as exc:
            if isinstance(exc, BlockingIOError) or exc.errno in (errno.EAGAIN, errno.EWOULDBLOCK, errno.EACCES):
                return True
            return False
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        except OSError:
            pass
        return False
    finally:
        os.close(fd)


class ThinCodexHome:
    """Ephemeral per-run `CODEX_HOME` that keeps `~/.subfleet/lanes/codex-N` at ~0 growth.

    Holds an exclusive per-lane login lease (`.sf-codex-login.lock`) across the
    entire read -> execute -> atomic refresh write-back lifecycle so two thin
    runs can never share or burn a single-use Codex refresh token. Copies only
    `auth.json` (mode `0600`) and optionally `config.toml` into a temporary
    directory (never symlinking so the child cannot mutate persistent lane
    config). On exit, atomically syncs back `auth.json` ONLY if Codex refreshed
    the OAuth token, deletes the temporary directory (discarding
    `thread_history_1.sqlite`, `state_5.sqlite`, `sessions/`,
    `shell_snapshots/`, `log/`, etc.), and then releases the login lease.
    """

    def __init__(self, source_home: Path, *, lease_wait_s: float = 0.0) -> None:
        self.source_home = Path(source_home).expanduser().resolve()
        self.lease_wait_s = max(0.0, float(lease_wait_s))
        self._lease_fd: int | None = None
        self._tmpdir: tempfile.TemporaryDirectory[str] | None = None
        self._preserve_tmpdir: bool = False
        self.path: Path | None = None
        self._initial_auth: dict[str, Any] | None = None
        self.auth_synced: bool = False
        self.recovery_auth_path: Path | None = None

    def _acquire_login_lease(self) -> int:
        lease_path = self.source_home / CODEX_LOGIN_LEASE_NAME
        flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
        try:
            fd = os.open(lease_path, flags, 0o600)
        except OSError as exc:
            raise CodexLoginLeaseError(
                f"failed to open Codex login lease at {lease_path}: {exc}"
            ) from exc
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise CodexLoginLeaseError(f"Codex login lease path is not a regular file: {lease_path}")
            os.fchmod(fd, 0o600)
            deadline = (time.monotonic() + self.lease_wait_s) if self.lease_wait_s > 0 else None
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except OSError as exc:
                    is_busy = isinstance(exc, BlockingIOError) or exc.errno in (
                        errno.EAGAIN,
                        errno.EWOULDBLOCK,
                        errno.EACCES,
                    )
                    if not is_busy:
                        raise CodexLoginLeaseError(
                            f"failed to lock Codex login lease at {lease_path}: {exc}"
                        ) from exc
                    if deadline is not None:
                        remaining = deadline - time.monotonic()
                        if remaining > 0:
                            time.sleep(min(0.05, remaining))
                            continue
                    raise CodexLoginLeaseBusyError(
                        f"Codex lane login lease for {self.source_home} is held by another active sf run"
                    ) from None
            try:
                meta = json.dumps(
                    {"pid": os.getpid(), "acquired_at": datetime.now(timezone.utc).isoformat()},
                    sort_keys=True,
                ).encode("utf-8") + b"\n"
                os.ftruncate(fd, 0)
                os.lseek(fd, 0, os.SEEK_SET)
                os.write(fd, meta)
            except OSError:
                pass
            return fd
        except (CodexLoginLeaseBusyError, CodexLoginLeaseError):
            os.close(fd)
            raise
        except OSError as exc:
            os.close(fd)
            raise CodexLoginLeaseError(
                f"failed to initialize Codex login lease at {lease_path}: {exc}"
            ) from exc
        except BaseException:
            os.close(fd)
            raise

    def _release_login_lease(self) -> None:
        fd = self._lease_fd
        if fd is None:
            return
        self._lease_fd = None
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        except OSError:
            pass
        finally:
            os.close(fd)

    def _preserve_refreshed_auth(self, raw: bytes, ephemeral_auth: Path) -> Path:
        """Preserve a rotated single-use refresh token at mode 0600 when normal sync fails."""
        recovery = self.source_home / f".auth.json.recovery.{os.getpid()}.{time.time_ns()}"
        try:
            _atomic_write_private_bytes(recovery, raw, prefix=".auth.recovery.")
            self.recovery_auth_path = recovery
            return recovery
        except OSError:
            # Source lane directory is itself unwritable; preserve only auth.json inside the
            # ephemeral temp dir (mode 0700 / 0600) and discard all other Codex bloat files.
            self._preserve_tmpdir = True
            self.recovery_auth_path = ephemeral_auth
            if self.path is not None:
                try:
                    for child in list(self.path.iterdir()):
                        if child.name == "auth.json":
                            continue
                        if child.is_dir() and not child.is_symlink():
                            shutil.rmtree(child, ignore_errors=True)
                        else:
                            try:
                                child.unlink(missing_ok=True)
                            except OSError:
                                pass
                except OSError:
                    pass
            return ephemeral_auth

    def __enter__(self) -> Path:
        self._lease_fd = self._acquire_login_lease()
        try:
            source_auth = self.source_home / "auth.json"
            data = _read_regular_bytes(source_auth)
            if data is None:
                raise FileNotFoundError(
                    f"Codex lane auth.json not found or not a regular file: {source_auth}"
                )

            self._tmpdir = tempfile.TemporaryDirectory(prefix="sf-codex-home-")
            tmp_path = Path(self._tmpdir.name)
            os.chmod(tmp_path, 0o700)

            dst_auth = tmp_path / "auth.json"
            _atomic_write_private_bytes(dst_auth, data, prefix=".auth.seed.")
            self._initial_auth = _parse_auth_bytes(data)

            # Copy config.toml if present (isolates persistent lane config from child writes).
            source_cfg = self.source_home / "config.toml"
            cfg_bytes = _read_regular_bytes(source_cfg)
            if cfg_bytes is not None:
                try:
                    _atomic_write_private_bytes(tmp_path / "config.toml", cfg_bytes, prefix=".cfg.seed.")
                except OSError:
                    pass

            self.path = tmp_path
            return tmp_path
        except BaseException:
            if self._tmpdir is not None:
                self._tmpdir.cleanup()
                self._tmpdir = None
            self.path = None
            self._release_login_lease()
            raise

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        try:
            if self.path is not None:
                self._maybe_sync_refreshed_auth(self.path / "auth.json")
        finally:
            try:
                if self._tmpdir is not None:
                    if self._preserve_tmpdir:
                        # Detach finalizer so Python GC never deletes the preserved recovery auth.json.
                        finalizer = getattr(self._tmpdir, "_finalizer", None)
                        if finalizer is not None:
                            finalizer.detach()
                    else:
                        self._tmpdir.cleanup()
                    self._tmpdir = None
                self.path = None
            finally:
                self._release_login_lease()

    def _maybe_sync_refreshed_auth(self, ephemeral_auth: Path) -> None:
        # Read once as a regular file (rejects symlinks/FIFOs in child-writable CODEX_HOME).
        raw = _read_regular_bytes(ephemeral_auth)
        ephemeral_data = _parse_auth_bytes(raw)
        if raw is None or not _should_sync_auth(
            self._initial_auth, ephemeral_data, initial_data=self._initial_auth
        ):
            return

        source_auth = self.source_home / "auth.json"
        lock_path = self.source_home / "auth.lock"
        lock_flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
        try:
            lock_fd = os.open(lock_path, lock_flags, 0o600)
        except OSError as exc:
            preserved = self._preserve_refreshed_auth(raw, ephemeral_auth)
            raise AuthSyncError(
                f"failed to open auth.lock for {self.source_home}: {exc} "
                f"(refreshed auth preserved at {preserved})"
            ) from exc
        try:
            os.fchmod(lock_fd, 0o600)
            fcntl.flock(lock_fd, fcntl.LOCK_EX)
            # Re-check against the live source file under lock so concurrent refreshes
            # or an operator logout/delete cannot be overwritten or resurrected.
            current_source = _parse_auth_bytes(_read_regular_bytes(source_auth))
            if not _should_sync_auth(
                current_source, ephemeral_data, initial_data=self._initial_auth
            ):
                return
            _atomic_write_private_bytes(source_auth, raw, prefix=".auth.json.thin.")
            self.auth_synced = True
        except OSError as exc:
            preserved = self._preserve_refreshed_auth(raw, ephemeral_auth)
            raise AuthSyncError(
                f"failed to sync refreshed auth.json to {source_auth}: {exc} "
                f"(refreshed auth preserved at {preserved})"
            ) from exc
        finally:
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_UN)
            finally:
                os.close(lock_fd)
