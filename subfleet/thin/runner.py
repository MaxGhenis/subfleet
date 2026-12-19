"""Thin provider command builders, execution engine, and automatic multi-account failover."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
import time
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, Callable

from ..adapters.base import AdapterError
from ..adapters.claude import lane_settings_args
from ..launch_env import codex_shell_args
from ..policy import codex_ca_bundle
from ..sessions.handoff import scrub_secrets
from .artifacts import (
    WorkspaceSession,
    capture_git_patch,
    git_head,
    git_status_porcelain,
    new_run_id,
    reset_worktree,
    write_run_artifacts,
)
from .env import ThinCodexHome, build_thin_env, resolve_lane_credential
from .models import (
    AttemptRecord,
    ModelSpec,
    ThinLane,
    ThinRunRequest,
    ThinRunResult,
    load_effective_policy,
)
from .router import (
    DEFAULT_AUTH_COOLDOWN_S,
    DEFAULT_QUOTA_COOLDOWN_S,
    ThinStateStore,
    default_subfleet_home,
    default_thin_cache_dir,
    load_lanes,
    rank_lanes,
)

EMPTY_MCP_CONFIG = '{"mcpServers":{}}'
CLAUDE_READ_ONLY_TOOLS = "Read,Glob,Grep,WebSearch,WebFetch"

AGY_READ_ONLY_SETTINGS: dict[str, Any] = {
    "toolPermission": "request-review",
    "permissions": {
        "allow": [
            "command(git status)",
            "command(git status *)",
            "command(git diff)",
            "command(git diff *)",
            "command(git log)",
            "command(git log *)",
            "command(git show)",
            "command(git show *)",
            "command(git rev-parse *)",
            "command(git merge-base *)",
            "command(git ls-files)",
            "command(git ls-files *)",
            "command(git branch --list *)",
            "command(git branch --show-current)",
        ]
    },
}

_NON_LIMIT_RE = re.compile(r"\(?not your usage limit\)?", re.I)

_QUOTA_RE = re.compile(
    r"hit your (?:(?:usage|weekly|daily|5-hour|five[- ]hour|session|plan) )?limit|"
    r"reached your (?:(?:usage|weekly|daily|5-hour|five[- ]hour|session|plan) )?limit|"
    r"usage limit reached|usage_limit_reached|quota exceeded|"
    r"\b(?:5-hour|five[- ]hour|weekly|session|subscription|monthly spend) limit\b|"
    r"out of (?:usage credits|extra usage)|"
    r"\brate_limit_error\b|(?<![a-z0-9_])rate[- ]limit(?:ed|s|ing)?(?![a-z0-9_])|"
    r"too many requests|\b429\b|"
    r"(?:insufficient|not enough|out of|exhausted|no remaining)[ _-]credits|"
    r"credits?.{0,35}(?:exhausted|depleted|insufficient|too low)",
    re.I,
)

_AUTH_RE = re.compile(
    r"incorrect api key provided|\binvalid_api_key\b|authentication_error|"
    r"\boauth_org_not_allowed\b|organization has disabled|"
    r"refresh[ _-]token.{0,60}revoked|"
    r"(?:organi[sz]ation|organization_id).{0,60}(?:blocked|disabled|deactivated)|"
    r"\b401\b.{0,80}(?:unauthorized|invalid|expired|auth)|"
    r"oauth.{0,40}(?:expired|invalid|revoked)",
    re.I,
)


class _LaneSetupError(RuntimeError):
    """Per-lane credential or home setup failure (eligible for cooldown & failover)."""


def find_provider_binary(provider: str) -> str:
    env_override = {
        "codex": "SF_CODEX_BIN",
        "claude": "SF_CLAUDE_BIN",
        "agy": "SF_AGY_BIN",
    }.get(provider)
    if env_override and os.environ.get(env_override):
        return os.environ[env_override]
    found = shutil.which(provider)
    if found:
        return found
    if provider == "agy":
        local = Path.home() / ".local" / "bin" / "agy"
        if local.is_file() and os.access(local, os.X_OK):
            return str(local)
    return provider


def build_codex_command(
    *,
    codex_bin: str,
    model: ModelSpec,
    sandbox: str,
    exec_dir: Path,
    last_message_path: Path,
    extra_dirs: Sequence[Path] = (),
    network_access: bool = False,
) -> list[str]:
    cmd: list[str] = [
        codex_bin,
        "exec",
        "--ephemeral",
        "--skip-git-repo-check",
        "-m",
        model.model_id,
    ]
    if model.effort:
        cmd += ["-c", f"model_reasoning_effort={model.effort}"]
    cmd += [
        "-s",
        sandbox,
        "-c",
        'approval_policy="never"',
        "-c",
        'history.persistence="none"',
        *codex_shell_args(),
        "-c",
        "features.memories=false",
    ]
    if sandbox == "workspace-write" and network_access:
        cmd += ["-c", "sandbox_workspace_write.network_access=true"]
    cmd += [
        "-C",
        str(exec_dir),
    ]
    for extra in extra_dirs:
        cmd += ["--add-dir", str(extra)]
    cmd += ["-o", str(last_message_path), "-"]
    return cmd


def build_claude_command(
    *,
    claude_bin: str,
    model: ModelSpec,
    sandbox: str,
    extra_dirs: Sequence[Path] = (),
) -> list[str]:
    cmd: list[str] = [
        claude_bin,
        "-p",
        "--no-session-persistence",
        "--model",
        model.model_id,
    ]
    if model.effort:
        cmd += ["--effort", model.effort]
    cmd += ["--output-format", "json"]

    if sandbox == "read-only":
        cmd += [
            "--permission-mode",
            "plan",
            "--tools",
            CLAUDE_READ_ONLY_TOOLS,
            "--allowedTools",
            CLAUDE_READ_ONLY_TOOLS,
            "--setting-sources",
            "",
            "--safe-mode",
            "--no-chrome",
            "--strict-mcp-config",
            "--mcp-config",
            EMPTY_MCP_CONFIG,
            "--disable-slash-commands",
        ]
    else:
        cmd += [
            "--dangerously-skip-permissions",
            "--no-chrome",
            "--strict-mcp-config",
            "--mcp-config",
            EMPTY_MCP_CONFIG,
        ]
    cmd += lane_settings_args(effort=model.effort)
    for extra in extra_dirs:
        cmd += ["--add-dir", str(extra)]
    return cmd


def build_agy_command(
    *,
    agy_bin: str,
    model: ModelSpec,
    sandbox: str,
    prompt: str,
    timeout_s: int,
    extra_dirs: Sequence[Path] = (),
) -> list[str]:
    cmd: list[str] = [
        agy_bin,
        f"--print={prompt}",
        "--model",
        model.model_id,
        "--output-format",
        "json",
        "--print-timeout",
        f"{max(1, int(timeout_s))}s",
    ]
    if model.effort:
        cmd += ["--effort", model.effort]
    for extra in extra_dirs:
        cmd += ["--add-dir", str(extra)]
    if sandbox == "read-only":
        cmd += ["--settings", json.dumps(AGY_READ_ONLY_SETTINGS, separators=(",", ":"))]
    else:
        cmd += ["--dangerously-skip-permissions"]
    return cmd


def _parse_last_json_object(stdout: str) -> dict[str, Any] | None:
    stripped_all = stdout.strip()
    if stripped_all.startswith("{") and stripped_all.endswith("}"):
        try:
            parsed = json.loads(stripped_all)
            if isinstance(parsed, dict):
                return parsed
        except ValueError:
            pass
    for line in reversed(stdout.splitlines()):
        stripped = line.strip()
        if stripped.startswith("{") and stripped.endswith("}"):
            try:
                parsed = json.loads(stripped)
                if isinstance(parsed, dict):
                    return parsed
            except ValueError:
                continue
    return None


def classify_failure(exit_code: int, stdout: str, stderr: str) -> str:
    """Classify non-zero provider exit into `quota`, `auth`, or `error`."""
    combined = f"{stderr}\n{stdout}"
    if _AUTH_RE.search(combined):
        return "auth"
    scrubbed_non_limit = _NON_LIMIT_RE.sub("", combined)
    if _QUOTA_RE.search(scrubbed_non_limit):
        return "quota"
    return "error" if exit_code != 0 else "ok"


def _classify_claude_envelope(
    exit_code: int,
    envelope: Mapping[str, Any] | None,
    result_text: str,
    stderr: str,
    raw_stdout: str,
) -> str:
    """Classify a failed Claude JSON result using structured fields first, avoiding raw JSON key false positives."""
    if envelope is not None:
        api_status = envelope.get("api_error_status")
        api_error = str(envelope.get("api_error") or "").lower()
        api_error_type = str(envelope.get("api_error_type") or "").lower()
        top_error = str(envelope.get("error") or "").lower()
        errors_list = envelope.get("errors")
        errors_text = " ".join(str(item) for item in errors_list) if isinstance(errors_list, list) else ""
        if (
            api_status == 401
            or api_error_type == "authentication_error"
            or top_error == "oauth_org_not_allowed"
        ):
            return "auth"
        if (
            api_status == 429
            or api_error == "usage_limit_reached"
            or api_error_type == "rate_limit_error"
            or top_error == "rate_limit"
        ):
            return "quota"
        return classify_failure(exit_code, f"{result_text}\n{errors_text}", stderr)
    return classify_failure(exit_code, raw_stdout, stderr)


def _scrub_tail(text: str, limit: int = 4096) -> str:
    scrubbed, _ = scrub_secrets(text)
    stripped = scrubbed.strip()
    if len(stripped) <= limit:
        return stripped
    return "..." + stripped[-limit:]


def _codex_network_access(policy: Mapping[str, Any] | None) -> bool:
    if not isinstance(policy, Mapping):
        return False
    network = policy.get("network")
    if isinstance(network, Mapping):
        return bool(network.get("codex_workspace_write", False))
    return False


def plan_thin_run(
    request: ThinRunRequest,
    *,
    subfleet_home: Path | None = None,
    cache_dir: Path | None = None,
    lanes: Sequence[ThinLane] | None = None,
) -> dict[str, Any]:
    """Build a side-effect-free dry-run plan describing the exact launch."""
    sf_home = default_subfleet_home() if subfleet_home is None else Path(subfleet_home)
    c_dir = default_thin_cache_dir() if cache_dir is None else Path(cache_dir)
    state_store = ThinStateStore(c_dir)
    all_lanes = list(lanes) if lanes is not None else load_lanes(sf_home)
    ranked = rank_lanes(
        all_lanes,
        request.model,
        state_store=state_store,
        subfleet_home=sf_home,
        lane_pin=request.lane_pin,
        exclusions=request.exclusions,
        allow_desktop=request.allow_desktop,
    )
    chosen = ranked[0] if ranked else None
    provider = request.model.provider
    binary = find_provider_binary(provider)
    if provider == "codex":
        eff_policy = load_effective_policy(sf_home)
        argv = build_codex_command(
            codex_bin=binary,
            model=request.model,
            sandbox=request.sandbox,
            exec_dir=request.workdir,
            last_message_path=Path("<temp>/last.md"),
            extra_dirs=request.extra_dirs,
            network_access=_codex_network_access(eff_policy),
        )
    elif provider == "claude":
        argv = build_claude_command(
            claude_bin=binary,
            model=request.model,
            sandbox=request.sandbox,
            extra_dirs=request.extra_dirs,
        )
    else:
        argv = build_agy_command(
            agy_bin=binary,
            model=request.model,
            sandbox=request.sandbox,
            prompt="<prompt>",
            timeout_s=request.timeout_s,
            extra_dirs=request.extra_dirs,
        )

    return {
        "dry_run": True,
        "provider": provider,
        "model_alias": request.model.alias,
        "model_id": request.model.model_id,
        "effort": request.model.effort,
        "sandbox": request.sandbox,
        "workdir": str(request.workdir.expanduser().resolve()),
        "worktree": request.worktree,
        "keep_worktree": request.keep_worktree,
        "lane": chosen.lane.lane_id if chosen else None,
        "account_key": chosen.lane.account_key if chosen else None,
        "headroom": chosen.headroom if chosen else None,
        "candidate_lanes": [r.lane.lane_id for r in ranked[:6]],
        "argv": argv,
    }


def _execute_single_attempt(
    *,
    request: ThinRunRequest,
    lane: ThinLane,
    exec_dir: Path,
    ca_bundle: str | None,
    codex_network_access: bool = False,
    proc_runner: Callable[..., subprocess.CompletedProcess[str]],
    credential_runner: Any = None,
) -> tuple[int, str, str, str, str | None]:
    """Run one attempt on `lane`. Returns `(exit_code, outcome, result_text, error_detail, agy_cid)`."""
    provider = request.model.provider
    binary = find_provider_binary(provider)

    if provider == "codex":
        raw_home = (lane.home or lane.credential_ref or "").strip()
        if not raw_home:
            raise _LaneSetupError(f"Codex lane {lane.lane_id} has no home configured")
        lane_home = Path(raw_home)
        codex_ctx = ThinCodexHome(lane_home)
        try:
            ephemeral_home = codex_ctx.__enter__()
        except (FileNotFoundError, OSError, AdapterError) as exc:
            raise _LaneSetupError(str(exc)) from exc
        try:
            with tempfile.TemporaryDirectory(prefix="sf-out-") as out_tmp:
                last_md = Path(out_tmp) / "last.md"
                cmd = build_codex_command(
                    codex_bin=binary,
                    model=request.model,
                    sandbox=request.sandbox,
                    exec_dir=exec_dir,
                    last_message_path=last_md,
                    extra_dirs=request.extra_dirs,
                    network_access=codex_network_access,
                )
                env = build_thin_env(
                    "codex",
                    {"CODEX_HOME": str(ephemeral_home)},
                    ca_bundle=ca_bundle,
                )
                proc = proc_runner(
                    cmd,
                    input=request.prompt,
                    cwd=str(exec_dir),
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=request.timeout_s,
                    check=False,
                )
                text = ""
                if last_md.is_file():
                    text = last_md.read_text(encoding="utf-8", errors="replace").strip()
                if not text and proc.returncode == 0:
                    text = proc.stdout.strip()
                if proc.returncode == 0:
                    return 0, "ok", text, "", None
                outcome = classify_failure(proc.returncode, proc.stdout, proc.stderr)
                err = _scrub_tail(proc.stderr or proc.stdout or f"codex exited with code {proc.returncode}")
                return proc.returncode, outcome, text, err, None
        finally:
            codex_ctx.__exit__(None, None, None)

    if provider == "claude":
        try:
            cred_env = resolve_lane_credential(lane, runner=credential_runner)
        except Exception as exc:
            raise _LaneSetupError(str(exc)) from exc
        cmd = build_claude_command(
            claude_bin=binary,
            model=request.model,
            sandbox=request.sandbox,
            extra_dirs=request.extra_dirs,
        )
        env = build_thin_env("claude", cred_env)
        proc = proc_runner(
            cmd,
            input=request.prompt,
            cwd=str(exec_dir),
            env=env,
            capture_output=True,
            text=True,
            timeout=request.timeout_s,
            check=False,
        )
        envelope = _parse_last_json_object(proc.stdout)
        is_error = bool((envelope or {}).get("is_error"))
        result_text = ""
        if envelope and isinstance(envelope.get("result"), str):
            result_text = envelope["result"].strip()
        elif proc.returncode == 0 and not is_error:
            result_text = proc.stdout.strip()
        if proc.returncode == 0 and not is_error:
            return 0, "ok", result_text, "", None
        error_source = proc.stderr or result_text or proc.stdout
        outcome = _classify_claude_envelope(proc.returncode or 1, envelope, result_text, proc.stderr, proc.stdout)
        err = _scrub_tail(error_source or f"claude exited with code {proc.returncode}")
        return proc.returncode or 1, outcome, result_text, err, None

    if provider == "agy":
        cmd = build_agy_command(
            agy_bin=binary,
            model=request.model,
            sandbox=request.sandbox,
            prompt=request.prompt,
            timeout_s=request.timeout_s,
            extra_dirs=request.extra_dirs,
        )
        env = build_thin_env("agy", {})
        proc = proc_runner(
            cmd,
            cwd=str(exec_dir),
            env=env,
            capture_output=True,
            text=True,
            timeout=request.timeout_s + 30,
            check=False,
        )
        envelope = _parse_last_json_object(proc.stdout)
        cid = str((envelope or {}).get("conversation_id") or "") or None
        try:
            if envelope is None:
                if proc.returncode == 0:
                    return 0, "ok", proc.stdout.strip(), "", cid
                outcome = classify_failure(proc.returncode, proc.stdout, proc.stderr)
                return proc.returncode, outcome, "", _scrub_tail(proc.stderr or proc.stdout), cid

            status = str(envelope.get("status") or "UNKNOWN")
            text = str(envelope.get("response") or "").strip()
            err_msg = str(envelope.get("error") or "").strip()
            if status == "SUCCESS" and proc.returncode == 0:
                return 0, "ok", text, "", cid
            outcome = classify_failure(proc.returncode or 1, err_msg or proc.stdout, proc.stderr)
            return proc.returncode or 1, outcome, text, _scrub_tail(err_msg or proc.stderr or f"agy status={status}"), cid
        finally:
            if cid:
                try:
                    proc_runner(
                        [binary, "conversations", "clean", "-y", cid],
                        env=env,
                        capture_output=True,
                        text=True,
                        timeout=30,
                        check=False,
                    )
                except Exception:
                    pass

    raise ValueError(f"unsupported provider: {provider!r}")


def execute_thin_run(
    request: ThinRunRequest,
    *,
    subfleet_home: Path | None = None,
    cache_dir: Path | None = None,
    lanes: Sequence[ThinLane] | None = None,
    policy: Mapping[str, Any] | None = None,
    proc_runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
    credential_runner: Any = None,
) -> ThinRunResult:
    """Execute a thin subagent run with automatic multi-account failover and <100 KB artifacts."""
    t0 = time.monotonic()
    run_id = request.run_id or new_run_id()
    sf_home = default_subfleet_home() if subfleet_home is None else Path(subfleet_home)
    c_dir = default_thin_cache_dir() if cache_dir is None else Path(cache_dir)
    runs_dir = request.artifacts_dir if request.artifacts_dir is not None else (c_dir / "runs")
    state_store = ThinStateStore(c_dir)
    eff_policy = dict(policy) if policy is not None else load_effective_policy(sf_home)
    ca_bundle = codex_ca_bundle(eff_policy)
    codex_net = _codex_network_access(eff_policy)

    all_lanes = list(lanes) if lanes is not None else load_lanes(sf_home)
    ranked = rank_lanes(
        all_lanes,
        request.model,
        state_store=state_store,
        subfleet_home=sf_home,
        lane_pin=request.lane_pin,
        exclusions=request.exclusions,
        allow_desktop=request.allow_desktop,
    )

    if not ranked:
        result = ThinRunResult(
            run_id=run_id,
            status="no_lane",
            exit_code=2,
            provider=request.model.provider,
            model_alias=request.model.alias,
            model_id=request.model.model_id,
            effort=request.model.effort,
            lane_id=None,
            account_key=None,
            workdir=str(request.workdir.expanduser().resolve()),
            sandbox=request.sandbox,
            worktree_used=False,
            worktree_cleaned=False,
            head_before=None,
            head_after=None,
            duration_s=time.monotonic() - t0,
            error=f"no eligible {request.model.provider} lane available",
        )
        write_run_artifacts(runs_dir, result, out_path=request.out_path)
        return result

    attempts: list[AttemptRecord] = []
    max_attempts = 1 + max(0, request.max_failovers)
    candidates = ranked[:max_attempts]

    patch_text = ""
    patch_bytes = 0
    patch_truncated = False
    head_before: str | None = None
    head_after: str | None = None
    worktree_used = False
    worktree_cleaned = False
    worktree_path: str | None = None
    final_status = "failed"
    final_exit = 1
    final_text = ""
    final_error: str | None = None
    final_lane: ThinLane | None = None

    ws = WorkspaceSession(
        request.workdir,
        worktree=request.worktree,
        keep_worktree=request.keep_worktree,
    )
    with ws as info:
        head_before = info.head_before
        worktree_used = info.worktree_used
        if info.worktree_used and request.keep_worktree and info.worktree_root is not None:
            worktree_path = str(info.worktree_root)

        in_place_writable = (not info.worktree_used) and (request.sandbox != "read-only") and (info.repo_root is not None)
        initial_status = git_status_porcelain(info.exec_dir) if in_place_writable else None

        for attempt_idx, ranked_lane in enumerate(candidates):
            if attempt_idx > 0 and info.worktree_used and info.worktree_root is not None and head_before is not None:
                # Reset ephemeral worktree so failover attempt starts cleanly from head_before.
                reset_worktree(info.worktree_root, head_before)

            lane = ranked_lane.lane
            final_lane = lane
            a_t0 = time.monotonic()
            state_store.record_used(lane.lane_id)
            try:
                exit_code, outcome, text, err, _ = _execute_single_attempt(
                    request=request,
                    lane=lane,
                    exec_dir=info.exec_dir,
                    ca_bundle=ca_bundle,
                    codex_network_access=codex_net,
                    proc_runner=proc_runner,
                    credential_runner=credential_runner,
                )
            except subprocess.TimeoutExpired:
                dur = time.monotonic() - a_t0
                attempts.append(
                    AttemptRecord(
                        lane_id=lane.lane_id,
                        account_key=lane.account_key,
                        exit_code=124,
                        outcome="timeout",
                        duration_s=dur,
                        error=f"timed out after {request.timeout_s}s",
                    )
                )
                final_status = "timeout"
                final_exit = 124
                final_error = f"timed out after {request.timeout_s}s"
                break
            except _LaneSetupError as exc:
                dur = time.monotonic() - a_t0
                scrubbed_exc = _scrub_tail(str(exc))
                attempts.append(
                    AttemptRecord(
                        lane_id=lane.lane_id,
                        account_key=lane.account_key,
                        exit_code=1,
                        outcome="auth",
                        duration_s=dur,
                        error=scrubbed_exc,
                    )
                )
                state_store.record_cooldown(lane.lane_id, "auth-error", DEFAULT_AUTH_COOLDOWN_S)
                final_status = "failed"
                final_exit = 1
                final_error = scrubbed_exc
                continue
            except OSError as exc:
                # Local binary spawn failure (e.g. missing CLI on PATH): fail immediately without cooling lanes.
                dur = time.monotonic() - a_t0
                scrubbed_exc = _scrub_tail(str(exc))
                attempts.append(
                    AttemptRecord(
                        lane_id=lane.lane_id,
                        account_key=lane.account_key,
                        exit_code=127 if isinstance(exc, FileNotFoundError) else 1,
                        outcome="spawn_error",
                        duration_s=dur,
                        error=scrubbed_exc,
                    )
                )
                final_status = "failed"
                final_exit = 127 if isinstance(exc, FileNotFoundError) else 1
                final_error = scrubbed_exc
                break

            dur = time.monotonic() - a_t0
            attempts.append(
                AttemptRecord(
                    lane_id=lane.lane_id,
                    account_key=lane.account_key,
                    exit_code=exit_code,
                    outcome=outcome,
                    duration_s=dur,
                    error=err or None,
                )
            )
            if outcome == "ok":
                state_store.clear_cooldown(lane.lane_id)
                final_status = "ok"
                final_exit = 0
                final_text = text
                final_error = None
                break

            final_status = "failed"
            final_exit = exit_code or 1
            final_text = text
            final_error = err or f"{request.model.provider} failed ({outcome})"

            if outcome == "quota":
                state_store.record_cooldown(lane.lane_id, "quota", DEFAULT_QUOTA_COOLDOWN_S)
            elif outcome == "auth":
                state_store.record_cooldown(lane.lane_id, "auth", DEFAULT_AUTH_COOLDOWN_S)
            else:
                # Non-retryable task/model error: stop immediately rather than burning another account.
                break

            if in_place_writable:
                # Never blindly replay a writable prompt in-place after partial edits/commits.
                if git_head(info.exec_dir) != head_before or git_status_porcelain(info.exec_dir) != initial_status:
                    break

        # Capture bounded git patch and post-run HEAD BEFORE opt-in worktree cleanup.
        if info.repo_root is not None:
            head_after = git_head(info.exec_dir)
            if request.sandbox != "read-only" or info.worktree_used:
                patch_text, patch_bytes, patch_truncated = capture_git_patch(
                    info.exec_dir,
                    base_ref=head_before,
                    include_untracked=info.worktree_used,
                    preserve_index=request.keep_worktree,
                )

    worktree_cleaned = ws.worktree_cleaned

    result = ThinRunResult(
        run_id=run_id,
        status=final_status,
        exit_code=final_exit,
        provider=request.model.provider,
        model_alias=request.model.alias,
        model_id=request.model.model_id,
        effort=request.model.effort,
        lane_id=final_lane.lane_id if final_lane else None,
        account_key=final_lane.account_key if final_lane else None,
        workdir=str(request.workdir.expanduser().resolve()),
        sandbox=request.sandbox,
        worktree_used=worktree_used,
        worktree_cleaned=worktree_cleaned,
        worktree_path=worktree_path,
        head_before=head_before,
        head_after=head_after,
        duration_s=time.monotonic() - t0,
        result_text=final_text,
        patch_bytes=patch_bytes,
        patch_truncated=patch_truncated,
        error=final_error,
        attempts=attempts,
    )
    write_run_artifacts(runs_dir, result, patch_text=patch_text, out_path=request.out_path)
    return result
