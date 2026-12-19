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
    PatchCapture,
    WorkspaceSession,
    capture_git_patch_bytes,
    git_head,
    git_status_porcelain,
    new_run_id,
    publish_run_receipt,
    reset_worktree,
    stage_run_files,
    write_run_artifacts,
)
from .env import (
    AuthSyncError,
    CodexLoginLeaseBusyError,
    CodexLoginLeaseError,
    ThinCodexHome,
    build_thin_env,
    codex_lane_home_path,
    resolve_lane_credential,
)
from .gates import (
    check_launch_gates,
    gate_status,
    register_active_run,
    unregister_active_run,
)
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
    codex_lane_daemon_block_reason,
    default_subfleet_home,
    default_thin_cache_dir,
    load_lanes,
    rank_lanes,
    rank_lanes_detailed,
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
    r"\brate_limit_error\b|too many requests|\bhttp[/ ]?(?:1\.[01]|2(?:\.0)?)\s+429\b|\bstatus[:= ]+429\b|"
    r"(?:insufficient|not enough|out of|exhausted|no remaining)[ _-]credits|"
    r"credits?.{0,35}(?:exhausted|depleted|insufficient|too low)",
    re.I,
)

# Restrict to verified provider/subscription auth rejections (never generic tool/MCP 401s).
_AUTH_RE = re.compile(
    r"incorrect api key provided|\binvalid_api_key\b|\bauthentication_error\b|"
    r"\boauth_org_not_allowed\b|organization has disabled|"
    r"refresh[ _-]token.{0,60}revoked|"
    r"(?:organi[sz]ation|organization_id).{0,60}(?:blocked|disabled|deactivated)|"
    r"oauth.{0,40}(?:expired|invalid|revoked)",
    re.I,
)

_MODEL_CAPACITY_RE = re.compile(
    r"selected model is at capacity|model is currently overloaded|model is at capacity",
    re.I,
)


class _LaneSetupError(RuntimeError):
    """Per-lane credential or home setup failure (eligible for cooldown & failover)."""


class _CodexDaemonOwnedError(RuntimeError):
    """Codex lane is owned/opened by an active subfleetd daemon (fail-closed refusal)."""


class _WorktreeResetError(RuntimeError):
    """Failed to reset the ephemeral worktree cleanly before launching a failover retry."""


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
        "--json",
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


_AGY_RO_CAPABILITY_CACHE: dict[str, bool] = {}


def verify_agy_read_only_capable(
    agy_bin: str,
    *,
    proc_runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
) -> bool:
    """Verify the installed `agy` CLI supports `--mode` and `--settings` for read-only plan mode."""
    cached = _AGY_RO_CAPABILITY_CACHE.get(agy_bin)
    if cached is not None and proc_runner is subprocess.run:
        return cached
    try:
        proc = proc_runner(
            [agy_bin, "--help"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        help_text = f"{proc.stdout}\n{proc.stderr}"
        capable = ("--mode" in help_text) and ("--settings" in help_text)
    except (OSError, subprocess.SubprocessError):
        capable = False
    if proc_runner is subprocess.run:
        _AGY_RO_CAPABILITY_CACHE[agy_bin] = capable
    return capable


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
        # `--mode plan` + `toolPermission: request-review` prevents writes while still
        # allowing read-only git inspection inside linked git worktrees (where `--sandbox`
        # blocks parent `.git` resolution).
        cmd += [
            "--mode",
            "plan",
            "--settings",
            json.dumps(AGY_READ_ONLY_SETTINGS, separators=(",", ":")),
        ]
    else:
        cmd += ["--mode", "auto", "--dangerously-skip-permissions"]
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
    if _MODEL_CAPACITY_RE.search(combined):
        return "error"
    scrubbed_non_limit = _NON_LIMIT_RE.sub("", combined)
    if _QUOTA_RE.search(scrubbed_non_limit):
        return "quota"
    return "error" if exit_code != 0 else "ok"


def _parse_codex_ndjson(stdout: str) -> tuple[bool, bool, list[dict[str, Any]], str]:
    """Parse Codex `--json` NDJSON output.

    Returns `(turn_completed, terminal_failed, failure_events, last_agent_message)`.
    Mirrors `subfleet/adapters/codex.py`'s completion invariant (`turn.completed`
    required, `turn.failed` always terminal, `agent_message` never fed into
    failure/quota regexes).
    """
    turn_completed = False
    terminal_failed = False
    failures: list[dict[str, Any]] = []
    last_message = ""
    for line in stdout.splitlines():
        stripped = line.strip()
        if not stripped.startswith("{"):
            continue
        try:
            event = json.loads(stripped)
        except ValueError:
            continue
        if not isinstance(event, dict):
            continue
        etype = event.get("type")
        if etype == "turn.started":
            turn_completed = False
        elif etype == "turn.completed":
            turn_completed = True
        elif etype == "turn.failed":
            terminal_failed = True
            failures.append(event)
        elif etype == "error":
            failures.append(event)
        elif etype == "item.completed":
            item = event.get("item")
            if (
                isinstance(item, dict)
                and item.get("type") == "agent_message"
                and isinstance(item.get("text"), str)
                and item["text"].strip()
            ):
                last_message = item["text"].strip()
    return turn_completed, terminal_failed, failures, last_message


def _extract_codex_quota_scope(failures: Sequence[Mapping[str, Any]], default_scope: str = "account") -> str:
    """Inspect structured Codex failure events for explicit scope (account vs model).

    Only treats a limit as model-scoped when `scope` explicitly names a model or
    `scope == "model"` paired with `model_id`/`model` (never misclassifying an
    account-wide limit that merely includes requested-model metadata).
    """
    for ev in failures:
        for obj in (ev, ev.get("error") if isinstance(ev.get("error"), Mapping) else {}):
            if not isinstance(obj, Mapping):
                continue
            scope = obj.get("scope")
            if isinstance(scope, str) and scope:
                if scope == "account":
                    return "account"
                if scope != "model":
                    return scope
                for key in ("model_id", "model"):
                    val = obj.get(key)
                    if isinstance(val, str) and val and val not in ("model", "account"):
                        return val
    return default_scope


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
    write_stop_path: Path | str | None = None,
) -> dict[str, Any]:
    """Build a side-effect-free dry-run plan describing the exact launch."""
    sf_home = default_subfleet_home() if subfleet_home is None else Path(subfleet_home)
    c_dir = default_thin_cache_dir() if cache_dir is None else Path(cache_dir)
    state_store = ThinStateStore(c_dir)
    eff_policy = load_effective_policy(sf_home)
    all_lanes = list(lanes) if lanes is not None else load_lanes(sf_home)
    ranked, daemon_refusals = rank_lanes_detailed(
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
    resolved_workdir = request.workdir.expanduser().resolve()
    planned_exec_dir = Path("<temp-worktree>") if request.worktree else resolved_workdir
    if provider == "codex":
        argv = build_codex_command(
            codex_bin=binary,
            model=request.model,
            sandbox=request.sandbox,
            exec_dir=planned_exec_dir,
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
        "workdir": str(resolved_workdir),
        "planned_exec_dir": str(planned_exec_dir),
        "worktree": request.worktree,
        "keep_worktree": request.keep_worktree,
        "lane": chosen.lane.lane_id if chosen else None,
        "account_key": chosen.lane.account_key if chosen else None,
        "headroom": chosen.headroom if chosen else None,
        "candidate_lanes": [r.lane.lane_id for r in ranked[:6]],
        "daemon_refusals": daemon_refusals,
        "gates": gate_status(c_dir, policy=eff_policy, write_stop_path=write_stop_path),
        "argv": argv,
    }


def _execute_single_attempt(
    *,
    request: ThinRunRequest,
    lane: ThinLane,
    exec_dir: Path,
    ca_bundle: str | None,
    codex_network_access: bool = False,
    subfleet_home: Path | None = None,
    on_lane_acquired: Callable[[], None] | None = None,
    proc_runner: Callable[..., subprocess.CompletedProcess[str]],
    credential_runner: Any = None,
) -> tuple[int, str, str, str, str, str | None]:
    """Run one attempt on `lane`. Returns `(exit_code, outcome, result_text, error_detail, cooldown_scope, auth_sync_error)`."""
    provider = request.model.provider
    binary = find_provider_binary(provider)

    if provider == "codex":
        # Re-verify fail-closed daemon ownership immediately before opening auth.json
        # (closes any TOCTOU window if subfleetd started after lane ranking).
        daemon_block = codex_lane_daemon_block_reason(lane, subfleet_home)
        if daemon_block is not None:
            raise _CodexDaemonOwnedError(daemon_block)
        lane_home = codex_lane_home_path(lane)
        if lane_home is None:
            raise _LaneSetupError(f"Codex lane {lane.lane_id} has no home configured")
        # Small grace window prevents transient LOCK_SH read probes (`sf lanes`)
        # from tripping false CodexLoginLeaseBusyError on pinned runs.
        codex_ctx = ThinCodexHome(lane_home, lease_wait_s=0.05)
        try:
            ephemeral_home = codex_ctx.__enter__()
        except (CodexLoginLeaseBusyError, CodexLoginLeaseError):
            raise
        except (FileNotFoundError, OSError, AdapterError) as exc:
            raise _LaneSetupError(str(exc)) from exc
        sync_error: str | None = None
        try:
            # Re-verify fail-closed daemon ownership AFTER acquiring the login lease
            # to narrow any pre-lease TOCTOU window where subfleetd started concurrently.
            daemon_block_after = codex_lane_daemon_block_reason(lane, subfleet_home)
            if daemon_block_after is not None:
                raise _CodexDaemonOwnedError(daemon_block_after)
            if on_lane_acquired is not None:
                on_lane_acquired()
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
                turn_completed, terminal_failed, failures, ndjson_msg = _parse_codex_ndjson(proc.stdout)
                text = ""
                if last_md.is_file():
                    text = last_md.read_text(encoding="utf-8", errors="replace").strip()
                if not text and ndjson_msg:
                    text = ndjson_msg
                # Enforce completion invariant: require turn.completed, no turn.failed, and a deliverable.
                if proc.returncode == 0 and turn_completed and not terminal_failed and bool(text.strip()):
                    res_tuple = (0, "ok", text, "", "account")
                else:
                    failure_text = "\n".join(json.dumps(f, ensure_ascii=False) for f in failures)
                    outcome = classify_failure(proc.returncode or 1, failure_text, proc.stderr)
                    scope = _extract_codex_quota_scope(failures) if outcome == "quota" else "account"
                    if proc.returncode == 0 and not turn_completed and not terminal_failed and outcome == "error":
                        err_src = failure_text or proc.stderr or "Codex exited before its turn completed (missing turn.completed)"
                    elif proc.returncode == 0 and not text.strip() and outcome == "error":
                        err_src = failure_text or proc.stderr or "Codex exited with empty deliverable"
                    else:
                        err_src = failure_text or proc.stderr or f"codex exited with code {proc.returncode}"
                    res_tuple = (proc.returncode or 1, outcome, text, _scrub_tail(err_src), scope)
        finally:
            try:
                codex_ctx.__exit__(None, None, None)
            except AuthSyncError as exc:
                sync_error = _scrub_tail(str(exc), limit=512)
        return res_tuple[0], res_tuple[1], res_tuple[2], res_tuple[3], res_tuple[4], sync_error

    if provider == "claude":
        try:
            cred_env = resolve_lane_credential(lane, runner=credential_runner)
        except Exception as exc:
            raise _LaneSetupError(str(exc)) from exc
        if on_lane_acquired is not None:
            on_lane_acquired()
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
            return 0, "ok", result_text, "", "account", None
        error_source = proc.stderr or result_text or proc.stdout
        outcome = _classify_claude_envelope(proc.returncode or 1, envelope, result_text, proc.stderr, proc.stdout)
        scope = "account"
        if outcome == "quota" and isinstance(envelope, Mapping):
            raw_scope = envelope.get("scope")
            if isinstance(raw_scope, str) and raw_scope and raw_scope != "model":
                scope = raw_scope
            elif raw_scope == "model":
                scope = request.model.model_id
        err = _scrub_tail(error_source or f"claude exited with code {proc.returncode}")
        return proc.returncode or 1, outcome, result_text, err, scope, None

    if provider == "agy":
        if request.sandbox == "read-only" and proc_runner is subprocess.run:
            if not verify_agy_read_only_capable(binary, proc_runner=proc_runner):
                raise RuntimeError(
                    f"installed agy binary ({binary}) does not advertise --mode and --settings; "
                    "refusing read-only execution"
                )
        if on_lane_acquired is not None:
            on_lane_acquired()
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
                    text_out = proc.stdout.strip()
                    if text_out:
                        return 0, "ok", text_out, "", "account", None
                    return 1, "error", "", "agy exited 0 with empty response", "account", None
                outcome = classify_failure(proc.returncode, proc.stdout, proc.stderr)
                scope = request.model.model_id if outcome == "quota" else "account"
                return proc.returncode, outcome, "", _scrub_tail(proc.stderr or proc.stdout), scope, None

            status = str(envelope.get("status") or "UNKNOWN")
            text = str(envelope.get("response") or "").strip()
            err_msg = str(envelope.get("error") or "").strip()
            denied = envelope.get("denied_actions")
            if status == "SUCCESS" and proc.returncode == 0:
                if text:
                    return 0, "ok", text, "", "account", None
                detail = (
                    f"agy returned empty response (denied_actions={denied})"
                    if denied
                    else "agy returned empty response"
                )
                return 1, "error", "", _scrub_tail(detail), "account", None
            outcome = classify_failure(proc.returncode or 1, err_msg or proc.stdout, proc.stderr)
            scope = request.model.model_id if outcome == "quota" else "account"
            return proc.returncode or 1, outcome, text, _scrub_tail(err_msg or proc.stderr or f"agy status={status}"), scope, None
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
    preserve_full_result: bool = False,
    write_stop_path: Path | str | None = None,
    detached: bool = False,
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
    resolved_workdir = str(request.workdir.expanduser().resolve())

    # Enforce host WRITE_STOP and central `sf pause` gates before ranking lanes or creating worktrees.
    gate_kind, gate_msg = check_launch_gates(c_dir, policy=eff_policy, write_stop_path=write_stop_path)
    if gate_kind is not None:
        result = ThinRunResult(
            run_id=run_id,
            status=gate_kind,
            exit_code=3,
            provider=request.model.provider,
            model_alias=request.model.alias,
            model_id=request.model.model_id,
            effort=request.model.effort,
            lane_id=None,
            account_key=None,
            workdir=resolved_workdir,
            sandbox=request.sandbox,
            worktree_used=False,
            worktree_cleaned=False,
            head_before=None,
            head_after=None,
            duration_s=time.monotonic() - t0,
            error=gate_msg,
        )
        # Under WRITE_STOP (emergency low-disk / stop-writes gate), avoid writing
        # foreground artifacts; only detached children write a best-effort receipt
        # so `sf wait` resolves without hanging, tolerating ENOSPC/read-only errors.
        if gate_kind != "write_stop" or detached:
            try:
                write_run_artifacts(runs_dir, result, out_path=None)
            except OSError:
                pass
        return result

    all_lanes = list(lanes) if lanes is not None else load_lanes(sf_home)
    ranked, daemon_refusals = rank_lanes_detailed(
        all_lanes,
        request.model,
        state_store=state_store,
        subfleet_home=sf_home,
        lane_pin=request.lane_pin,
        exclusions=request.exclusions,
        allow_desktop=request.allow_desktop,
    )

    if not ranked:
        refusal_detail: str | None = None
        if daemon_refusals:
            if request.lane_pin and request.lane_pin in daemon_refusals:
                refusal_detail = daemon_refusals[request.lane_pin]
            else:
                first_lane = sorted(daemon_refusals)[0]
                refusal_detail = daemon_refusals[first_lane]
        result = ThinRunResult(
            run_id=run_id,
            status="refused" if refusal_detail is not None else "no_lane",
            exit_code=2,
            provider=request.model.provider,
            model_alias=request.model.alias,
            model_id=request.model.model_id,
            effort=request.model.effort,
            lane_id=None,
            account_key=None,
            workdir=resolved_workdir,
            sandbox=request.sandbox,
            worktree_used=False,
            worktree_cleaned=False,
            head_before=None,
            head_after=None,
            duration_s=time.monotonic() - t0,
            error=refusal_detail or f"no eligible {request.model.provider} lane available",
        )
        write_run_artifacts(runs_dir, result, out_path=None)
        return result

    attempts: list[AttemptRecord] = []
    max_attempts = 1 + max(0, request.max_failovers)
    candidates = ranked
    executed_attempts = 0

    patch_raw: bytes = b""
    patch_bytes = 0
    patch_truncated = False
    patch_scope: str | None = None
    head_before: str | None = None
    head_after: str | None = None
    worktree_used = False
    worktree_cleaned = False
    worktree_path: str | None = None
    worktree_preserved_reason: str | None = None
    last_auth_sync_error: str | None = None
    final_status = "failed"
    final_exit = 1
    final_text = ""
    final_error: str | None = None
    final_lane: ThinLane | None = None
    result: ThinRunResult | None = None

    started_wall = time.time()
    expected_receipt = runs_dir / run_id / "receipt.json"
    try:
        register_active_run(
            c_dir,
            run_id=run_id,
            provider=request.model.provider,
            model_alias=request.model.alias,
            model_id=request.model.model_id,
            sandbox=request.sandbox,
            workdir=resolved_workdir,
            lane_id=None,
            detached=detached,
            started_at=started_wall,
            receipt_path=expected_receipt,
            policy=eff_policy,
        )
    except OSError:
        pass
    try:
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
                worktree_preserved_reason = "keep_worktree"

            in_place_writable = (not info.worktree_used) and (request.sandbox != "read-only")
            initial_status = (
                git_status_porcelain(info.exec_dir)
                if (in_place_writable and info.repo_root is not None and head_before is not None)
                else None
            )
            can_retry_in_place_writable = in_place_writable and (initial_status == "")

            for ranked_lane in candidates:
                if executed_attempts >= max_attempts:
                    break

                lane = ranked_lane.lane
                a_t0 = time.monotonic()

                def _on_lane_acquired(
                    _lane: ThinLane = lane,
                    _prior_attempts: int = executed_attempts,
                ) -> None:
                    if _prior_attempts > 0 and info.worktree_used:
                        if (
                            info.worktree_root is None
                            or head_before is None
                            or not reset_worktree(info.worktree_root, head_before)
                        ):
                            raise _WorktreeResetError(
                                "failed to reset ephemeral worktree before failover retry; aborting"
                            )
                    state_store.record_used(_lane.lane_id)
                    try:
                        register_active_run(
                            c_dir,
                            run_id=run_id,
                            provider=request.model.provider,
                            model_alias=request.model.alias,
                            model_id=request.model.model_id,
                            sandbox=request.sandbox,
                            workdir=resolved_workdir,
                            lane_id=_lane.lane_id,
                            detached=detached,
                            started_at=started_wall,
                            receipt_path=expected_receipt,
                            policy=eff_policy,
                        )
                    except OSError:
                        pass

                try:
                    exit_code, outcome, text, err, cd_scope, auth_sync_err = _execute_single_attempt(
                        request=request,
                        lane=lane,
                        exec_dir=info.exec_dir,
                        ca_bundle=ca_bundle,
                        codex_network_access=codex_net,
                        subfleet_home=sf_home,
                        on_lane_acquired=_on_lane_acquired,
                        proc_runner=proc_runner,
                        credential_runner=credential_runner,
                    )
                except _WorktreeResetError as exc:
                    final_status = "failed"
                    final_exit = 1
                    final_error = str(exc)
                    break
                except _CodexDaemonOwnedError as exc:
                    dur = time.monotonic() - a_t0
                    scrubbed_exc = _scrub_tail(str(exc))
                    attempts.append(
                        AttemptRecord(
                            lane_id=lane.lane_id,
                            account_key=lane.account_key,
                            exit_code=2,
                            outcome="daemon_owned",
                            duration_s=dur,
                            error=scrubbed_exc,
                        )
                    )
                    if executed_attempts == 0:
                        final_lane = lane
                        final_status = "refused"
                        final_exit = 2
                        final_error = scrubbed_exc
                    continue
                except CodexLoginLeaseError as exc:
                    # Local lease file error (e.g. EPERM/EROFS in sandbox): refuse cleanly without cooling lanes.
                    dur = time.monotonic() - a_t0
                    scrubbed_exc = _scrub_tail(str(exc))
                    attempts.append(
                        AttemptRecord(
                            lane_id=lane.lane_id,
                            account_key=lane.account_key,
                            exit_code=2,
                            outcome="lease_error",
                            duration_s=dur,
                            error=scrubbed_exc,
                        )
                    )
                    final_lane = lane
                    final_status = "refused"
                    final_exit = 2
                    final_error = scrubbed_exc
                    break
                except CodexLoginLeaseBusyError as exc:
                    # Another active sf process holds this Codex lane's login lease; try next lane without cooling.
                    dur = time.monotonic() - a_t0
                    scrubbed_exc = _scrub_tail(str(exc))
                    attempts.append(
                        AttemptRecord(
                            lane_id=lane.lane_id,
                            account_key=lane.account_key,
                            exit_code=2,
                            outcome="lane_busy",
                            duration_s=dur,
                            error=scrubbed_exc,
                        )
                    )
                    if executed_attempts == 0:
                        final_lane = lane
                        final_status = "busy"
                        final_exit = 2
                        final_error = scrubbed_exc
                    continue
                except subprocess.TimeoutExpired:
                    executed_attempts += 1
                    final_lane = lane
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
                    executed_attempts += 1
                    final_lane = lane
                    state_store.record_used(lane.lane_id)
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
                    executed_attempts += 1
                    final_lane = lane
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

                executed_attempts += 1
                final_lane = lane

                if auth_sync_err is not None:
                    last_auth_sync_error = auth_sync_err
                    # Cool the lane so subsequent runs do not hit the stale/dead token until recovered.
                    state_store.record_cooldown(
                        lane.lane_id, "auth-sync-failed", DEFAULT_AUTH_COOLDOWN_S, scope="account"
                    )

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
                    if auth_sync_err is None:
                        state_store.clear_cooldown(lane.lane_id, scope=request.model.model_id)
                        state_store.clear_cooldown(lane.lane_id, scope="account")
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
                    state_store.record_cooldown(lane.lane_id, "quota", DEFAULT_QUOTA_COOLDOWN_S, scope=cd_scope)
                elif outcome == "auth":
                    state_store.record_cooldown(lane.lane_id, "auth", DEFAULT_AUTH_COOLDOWN_S, scope="account")
                else:
                    # Non-retryable task/model error: stop immediately rather than burning another account.
                    break

                if in_place_writable:
                    # Never replay writable in-place runs unless we have positive evidence
                    # that the repository started clean AND remains strictly untouched.
                    if not can_retry_in_place_writable:
                        break
                    if git_head(info.exec_dir) != head_before or git_status_porcelain(info.exec_dir) != "":
                        break

            # Capture lossless raw patch bytes BEFORE worktree cleanup; catch git timeouts/OSError
            # so an interrupted capture preserves the worktree instead of destroying edits on exit.
            if info.repo_root is not None:
                try:
                    head_after = git_head(info.exec_dir)
                except (subprocess.SubprocessError, OSError):
                    head_after = None
                if request.sandbox != "read-only" or info.worktree_used:
                    patch_scope = "worktree" if info.worktree_used else "in_place_tracked"
                    try:
                        cap = capture_git_patch_bytes(
                            info.exec_dir,
                            base_ref=head_before,
                            include_untracked=info.worktree_used,
                            preserve_index=(request.keep_worktree or not info.worktree_used),
                        )
                    except (subprocess.SubprocessError, OSError) as exc:
                        cap = PatchCapture(data=b"", total_bytes=0, truncated=False, ok=False, error=str(exc))
                    patch_raw = cap.data
                    patch_bytes = cap.total_bytes
                    patch_truncated = cap.truncated
                    if info.worktree_used and info.worktree_root is not None:
                        if not cap.ok:
                            ws.keep_worktree = True
                            worktree_path = str(info.worktree_root)
                            worktree_preserved_reason = _scrub_tail(
                                f"patch_capture_failed: {cap.error or 'git diff error'}", limit=160
                            )
                        elif cap.truncated:
                            ws.keep_worktree = True
                            worktree_path = str(info.worktree_root)
                            worktree_preserved_reason = "patch_truncated"

            # Stage result.md, deliverable.md/--out, and changes.patch BEFORE tearing down any worktree;
            # if staging fails, preserve the worktree so zero work can be lost.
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
                workdir=resolved_workdir,
                sandbox=request.sandbox,
                worktree_used=worktree_used,
                worktree_cleaned=False,
                worktree_path=worktree_path,
                worktree_preserved_reason=worktree_preserved_reason,
                auth_sync_error=last_auth_sync_error,
                head_before=head_before,
                head_after=head_after,
                duration_s=time.monotonic() - t0,
                result_text=final_text,
                patch_scope=patch_scope,
                patch_bytes=patch_bytes,
                patch_truncated=patch_truncated,
                error=final_error,
                attempts=attempts,
            )
            try:
                _, out_error = stage_run_files(
                    runs_dir,
                    result,
                    patch_bytes=patch_raw,
                    out_path=(request.out_path if result.status == "ok" else None),
                    preserve_full_result=preserve_full_result,
                )
            except BaseException:
                if info.worktree_used and info.worktree_root is not None:
                    ws.keep_worktree = True
                raise

            if out_error is not None:
                result.error = f"{result.error}; {out_error}" if result.error else out_error
                if result.status == "ok":
                    result.status = "failed"
                    result.exit_code = 1
                if info.worktree_used and info.worktree_root is not None:
                    ws.keep_worktree = True
                    result.worktree_path = str(info.worktree_root)
                    if not result.worktree_preserved_reason:
                        result.worktree_preserved_reason = "out_write_failed"

        # Worktree cleanup has now completed (or been intentionally skipped for recovery).
        # Publish the single immutable terminal receipt.json ONCE.
        assert result is not None
        result.worktree_cleaned = ws.worktree_cleaned
        if result.worktree_used and not ws.worktree_cleaned and ws.info is not None and ws.info.worktree_root is not None:
            result.worktree_path = str(ws.info.worktree_root)
            if not result.worktree_preserved_reason:
                result.worktree_preserved_reason = "worktree_cleanup_incomplete"
        publish_run_receipt(runs_dir, result)
        return result
    finally:
        unregister_active_run(c_dir, run_id, policy=eff_policy)
