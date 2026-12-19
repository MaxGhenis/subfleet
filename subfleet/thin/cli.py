"""Clean, native-subagent-like CLI for thin Subfleet (`sf`).

Commands:
- `sf run`    — execute a prompt in-place (default) or in an auto-cleaned `--worktree`
- `sf lanes`  — inspect multi-account Claude, Codex, and Antigravity lanes
- `sf status` — show active & recent thin runs, host gates, lane availability, and cache footprint
- `sf pause`  — pause new thin runs centrally across sessions
- `sf resume` — resume thin runs after `sf pause`
- `sf wait`   — wait for a `--detach`ed thin run receipt without any daemon
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Sequence

from ..policy import PolicyError
from .artifacts import _atomic_write_text, list_saved_runs, reserve_run_dir, write_run_artifacts
from .env import codex_lane_home_path, is_codex_login_leased
from .gates import (
    check_launch_gates,
    clear_thin_pause,
    gate_status,
    list_active_runs,
    pid_alive,
    register_active_run,
    set_thin_pause,
)
from .models import (
    ThinRunRequest,
    ThinRunResult,
    load_effective_policy,
    resolve_default_sandbox,
    resolve_model_spec,
)
from .router import (
    DEFAULT_PROBE_CACHE_TTL_S,
    ThinStateStore,
    _active_thin_cooldown,
    _cached_headroom_for_model,
    codex_lane_daemon_block_reason,
    load_lanes,
    probe_lane_live,
    read_offline_quota,
    resolve_artifacts_dir,
    resolve_subfleet_home,
    resolve_thin_cache_dir,
)
from .runner import execute_thin_run, plan_thin_run


def _read_prompt(args: argparse.Namespace) -> str:
    if args.prompt_file:
        return Path(args.prompt_file).expanduser().read_text(encoding="utf-8")
    if args.prompt is not None:
        return str(args.prompt)
    if not sys.stdin.isatty():
        return sys.stdin.read()
    raise ValueError("provide a prompt argument, -p FILE, or pipe prompt via stdin")


def _dir_size_bytes(path: Path) -> int:
    if not path.exists():
        return 0
    total = 0
    for root, _, files in os.walk(path):
        for name in files:
            try:
                total += (Path(root) / name).stat().st_size
            except OSError:
                pass
    return total


def _cmd_run(args: argparse.Namespace) -> int:
    sf_home = resolve_subfleet_home(args.subfleet_home)
    cache_dir = resolve_thin_cache_dir(args.cache_dir)
    policy = load_effective_policy(sf_home)

    model = resolve_model_spec(
        policy,
        model=args.model,
        task=args.task,
        tier=args.tier,
        caller_family=args.caller_family,
        effort=args.effort,
    )
    sandbox = resolve_default_sandbox(sandbox=args.sandbox, write=args.write, task=args.task)
    workdir = Path(args.workdir).expanduser().resolve()

    artifacts_dir = resolve_artifacts_dir(args.artifacts_dir)

    if args.dry_run:
        prompt = _read_prompt(args) if (args.prompt_file or args.prompt is not None or not sys.stdin.isatty()) else "<prompt>"
        request = ThinRunRequest(
            prompt=prompt,
            workdir=workdir,
            model=model,
            sandbox=sandbox,
            worktree=bool(args.worktree),
            keep_worktree=bool(args.keep_worktree),
            out_path=Path(args.out).expanduser() if args.out else None,
            lane_pin=args.lane or args.account,
            exclusions=tuple(args.exclude or ()),
            allow_desktop=bool(args.allow_desktop),
            timeout_s=int(args.timeout),
            max_failovers=int(args.max_failovers),
            run_id=args.run_id,
            artifacts_dir=artifacts_dir,
            extra_dirs=tuple(Path(d).expanduser().resolve() for d in (args.add_dir or ())),
        )
        plan = plan_thin_run(request, subfleet_home=sf_home, cache_dir=cache_dir)
        print(json.dumps(plan, indent=2, sort_keys=True))
        return 0

    if args.detach:
        return _spawn_detached(
            args,
            cache_dir=cache_dir,
            policy=policy,
            model=model,
            sandbox=sandbox,
            artifacts_dir=artifacts_dir,
        )

    prompt = _read_prompt(args)
    if getattr(args, "cleanup_prompt", False) and args.prompt_file:
        try:
            Path(args.prompt_file).unlink(missing_ok=True)
        except OSError:
            pass
    if not prompt.strip():
        raise ValueError("prompt must not be empty")

    # Check host WRITE_STOP / sf pause BEFORE reserving any synchronous run_dir
    # so gated foreground invocations perform zero disk writes even with --run-id.
    is_detached_child = bool(getattr(args, "cleanup_prompt", False))
    if not is_detached_child:
        gate_kind, gate_msg = check_launch_gates(cache_dir, policy=policy)
        if gate_kind is not None:
            if args.json:
                print(json.dumps({"status": gate_kind, "exit_code": 3, "error": gate_msg}, sort_keys=True))
            else:
                print(f"sf error: {gate_msg}", file=sys.stderr)
            return 3

    # Reject explicit synchronous --run-id collisions (detached child already reserved its run_dir).
    runs_dir = artifacts_dir if artifacts_dir is not None else (cache_dir / "runs")
    if args.run_id and not is_detached_child:
        reserve_run_dir(runs_dir, args.run_id)

    request = ThinRunRequest(
        prompt=prompt,
        workdir=workdir,
        model=model,
        sandbox=sandbox,
        worktree=bool(args.worktree),
        keep_worktree=bool(args.keep_worktree),
        out_path=Path(args.out).expanduser() if args.out else None,
        lane_pin=args.lane or args.account,
        exclusions=tuple(args.exclude or ()),
        allow_desktop=bool(args.allow_desktop),
        timeout_s=int(args.timeout),
        max_failovers=int(args.max_failovers),
        run_id=args.run_id,
        artifacts_dir=artifacts_dir,
        extra_dirs=tuple(Path(d).expanduser().resolve() for d in (args.add_dir or ())),
    )

    # Detached child without --out must preserve full deliverables >32 KB in deliverable.md.
    preserve_full = bool(is_detached_child and request.out_path is None)

    try:
        result = execute_thin_run(
            request,
            subfleet_home=sf_home,
            cache_dir=cache_dir,
            policy=policy,
            preserve_full_result=preserve_full,
            detached=is_detached_child,
        )
    except Exception as exc:
        if args.run_id:
            existing_receipt = runs_dir / args.run_id / "receipt.json"
            if not existing_receipt.is_file():
                err_result = ThinRunResult(
                    run_id=args.run_id,
                    status="failed",
                    exit_code=2,
                    provider=model.provider,
                    model_alias=model.alias,
                    model_id=model.model_id,
                    effort=model.effort,
                    lane_id=None,
                    account_key=None,
                    workdir=str(workdir),
                    sandbox=sandbox,
                    worktree_used=False,
                    worktree_cleaned=False,
                    head_before=None,
                    head_after=None,
                    duration_s=0.0,
                    error=str(exc),
                )
                # Never re-pass a potentially failing user --out path into the fallback receipt writer.
                write_run_artifacts(runs_dir, err_result, out_path=None)
        raise

    if args.json:
        print(json.dumps(result.receipt_dict(), sort_keys=True))
    else:
        wt_note = f" worktree_path={result.worktree_path}" if result.worktree_path else ""
        meta = (
            f"[sf run={result.run_id} provider={result.provider} model={result.model_id} "
            f"lane={result.lane_id or 'none'} status={result.status} "
            f"duration={result.duration_s:.1f}s worktree={result.worktree_used}{wt_note}]"
        )
        print(meta, file=sys.stderr)
        if result.auth_sync_error:
            print(f"sf warning: auth sync failed: {result.auth_sync_error}", file=sys.stderr)
        if result.error and result.status != "ok":
            print(f"sf error: {result.error}", file=sys.stderr)
        if result.result_text:
            print(result.result_text)

    return result.exit_code


def _spawn_detached(
    args: argparse.Namespace,
    *,
    cache_dir: Path,
    policy: dict[str, Any] | None = None,
    model: Any = None,
    sandbox: str = "read-only",
    artifacts_dir: Path | None = None,
) -> int:
    gate_kind, gate_msg = check_launch_gates(cache_dir, policy=policy)
    if gate_kind is not None:
        if args.json:
            print(json.dumps({"status": gate_kind, "exit_code": 3, "error": gate_msg}, sort_keys=True))
        else:
            print(f"sf error: {gate_msg}", file=sys.stderr)
        return 3

    workdir = Path(args.workdir).expanduser().resolve()
    if not workdir.is_dir():
        raise FileNotFoundError(f"workdir does not exist: {workdir}")

    prompt = _read_prompt(args)
    if not prompt.strip():
        raise ValueError("prompt must not be empty")

    runs_dir = artifacts_dir if artifacts_dir is not None else (cache_dir / "runs")
    run_id, run_dir = reserve_run_dir(runs_dir, args.run_id)
    prompt_file = run_dir / ".prompt.tmp"
    _atomic_write_text(prompt_file, prompt, mode=0o600)

    child_argv: list[str] = [
        sys.executable,
        "-m",
        "subfleet.thin",
    ]
    if args.subfleet_home:
        child_argv += ["--subfleet-home", args.subfleet_home]
    if args.cache_dir:
        child_argv += ["--cache-dir", args.cache_dir]
    child_argv += [
        "run",
        "--run-id",
        run_id,
        "--cleanup-prompt",
        "-p",
        str(prompt_file),
        "-C",
        str(Path(args.workdir).expanduser().resolve()),
        "--timeout",
        str(args.timeout),
        "--max-failovers",
        str(args.max_failovers),
    ]
    if args.model:
        child_argv += ["-m", args.model]
    if args.task:
        child_argv += ["--task", args.task]
    if args.tier:
        child_argv += ["--tier", args.tier]
    if args.caller_family:
        child_argv += ["--caller-family", args.caller_family]
    if args.effort:
        child_argv += ["--effort", args.effort]
    if args.sandbox:
        child_argv += ["-s", args.sandbox]
    if args.write:
        child_argv.append("--write")
    if args.worktree:
        child_argv.append("--worktree")
    if args.keep_worktree:
        child_argv.append("--keep-worktree")
    if args.out:
        child_argv += ["-o", args.out]
    if args.lane:
        child_argv += ["--lane", args.lane]
    if args.account:
        child_argv += ["-a", args.account]
    for ex in args.exclude or ():
        child_argv += ["-x", ex]
    if args.allow_desktop:
        child_argv.append("--allow-desktop")
    if args.artifacts_dir:
        child_argv += ["--artifacts-dir", args.artifacts_dir]
    for d in args.add_dir or ():
        child_argv += ["--add-dir", d]

    log_path = run_dir / "detached.stderr"
    try:
        with log_path.open("wb") as err_fh:
            proc = subprocess.Popen(
                child_argv,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=err_fh,
                start_new_session=True,
            )
    except BaseException as exc:
        try:
            prompt_file.unlink(missing_ok=True)
        except OSError:
            pass
        _atomic_write_text(
            run_dir / "receipt.json",
            json.dumps(
                {
                    "run_id": run_id,
                    "status": "failed",
                    "exit_code": 2,
                    "error": f"failed to spawn detached child: {exc}",
                },
                indent=2,
                sort_keys=True,
            )
            + "\n",
        )
        raise

    started_wall = time.time()
    _atomic_write_text(
        run_dir / "detached.json",
        json.dumps({"run_id": run_id, "pid": proc.pid, "started_at": started_wall}, sort_keys=True) + "\n",
    )
    if model is not None:
        try:
            register_active_run(
                cache_dir,
                run_id=run_id,
                provider=model.provider,
                model_alias=model.alias,
                model_id=model.model_id,
                sandbox=sandbox,
                workdir=str(workdir),
                lane_id=None,
                detached=True,
                pid=proc.pid,
                started_at=started_wall,
                receipt_path=run_dir / "receipt.json",
                policy=policy,
            )
        except OSError:
            pass

    payload = {
        "run_id": run_id,
        "status": "running",
        "pid": proc.pid,
        "receipt_path": str(run_dir / "receipt.json"),
    }
    if args.json:
        print(json.dumps(payload, sort_keys=True))
    else:
        print(f"{run_id} (pid={proc.pid}; wait with: sf wait {run_id})")
    return 0


def _cmd_lanes(args: argparse.Namespace) -> int:
    sf_home = resolve_subfleet_home(args.subfleet_home)
    cache_dir = resolve_thin_cache_dir(args.cache_dir)
    policy = load_effective_policy(sf_home)
    state_store = ThinStateStore(cache_dir)
    lanes = load_lanes(sf_home)
    if args.provider:
        lanes = [ln for ln in lanes if ln.provider == args.provider]

    if args.probe:
        gate_kind, gate_msg = check_launch_gates(cache_dir, policy=policy)
        if gate_kind is not None:
            if args.json:
                print(json.dumps({"status": gate_kind, "exit_code": 3, "error": gate_msg}, sort_keys=True))
            else:
                print(f"sf error: {gate_msg}", file=sys.stderr)
            return 3
        for ln in lanes:
            if ln.enabled:
                probe_lane_live(ln, state_store=state_store, subfleet_home=sf_home)

    state = state_store.load()
    cooldowns = state.get("cooldowns") or {}
    readings = state.get("readings") or {}
    offline_hr, offline_cl = read_offline_quota(sf_home)
    now = time.time()

    daemon_cache: dict[Path, tuple[bool, str | None]] = {}
    active_lanes_cache: dict[Path, tuple[set[str], str | None]] = {}
    rows: list[dict[str, Any]] = []
    for ln in lanes:
        cooled_until, cd_reason = _active_thin_cooldown(
            cooldowns, ln.lane_id, model_id=None, now_ts=now
        )
        if ln.lane_id in offline_cl and (cooled_until is None or offline_cl[ln.lane_id][0] > cooled_until):
            cooled_until, cd_reason = offline_cl[ln.lane_id]

        daemon_block = codex_lane_daemon_block_reason(
            ln,
            sf_home,
            _daemon_cache=daemon_cache,
            _active_lanes_cache=active_lanes_cache,
        )
        lane_home = codex_lane_home_path(ln)
        leased = bool(lane_home is not None and is_codex_login_leased(lane_home))

        hr = _cached_headroom_for_model(
            readings.get(ln.lane_id),
            model_id=None,
            now_ts=now,
            ttl_s=DEFAULT_PROBE_CACHE_TTL_S,
        )
        if hr is None and ln.lane_id in offline_hr:
            hr = offline_hr[ln.lane_id]

        rows.append(
            {
                "lane_id": ln.lane_id,
                "provider": ln.provider,
                "account_key": ln.account_key,
                "enabled": ln.enabled,
                "desktop": ln.desktop,
                "headroom": hr,
                "cooldown": cd_reason,
                "cooldown_remaining_s": int(cooled_until - now) if cooled_until else 0,
                "daemon_owned": daemon_block is not None,
                "daemon_block_reason": daemon_block,
                "login_leased": leased,
            }
        )

    if args.json:
        print(json.dumps({"lanes": rows}, sort_keys=True))
    else:
        print(f"{'LANE':<14} {'PROVIDER':<8} {'STATE':<14} {'HEADROOM':<10} {'ACCOUNT'}")
        for r in rows:
            if not r["enabled"]:
                st = "disabled"
            elif r["daemon_owned"]:
                st = "daemon-owned"
            elif r["login_leased"]:
                st = "leased"
            elif r["cooldown"]:
                st = f"cool:{r['cooldown']}"
            elif r["desktop"]:
                st = "desktop"
            else:
                st = "ready"
            hr_str = f"{int(round(r['headroom'] * 100))}%" if r["headroom"] is not None else "-"
            print(f"{r['lane_id']:<14} {r['provider']:<8} {st:<14} {hr_str:<10} {r['account_key']}")
    return 0


def _cmd_status(args: argparse.Namespace) -> int:
    sf_home = resolve_subfleet_home(args.subfleet_home)
    cache_dir = resolve_thin_cache_dir(args.cache_dir)
    policy = load_effective_policy(sf_home)
    runs_dir = cache_dir / "runs"
    lanes = load_lanes(sf_home)
    runs = list_saved_runs(runs_dir, limit=args.last)
    active = list_active_runs(cache_dir, prune_stale=True, policy=policy)
    gates = gate_status(cache_dir, policy=policy)
    cache_bytes = _dir_size_bytes(cache_dir)

    by_provider: dict[str, int] = {}
    for ln in lanes:
        if ln.enabled:
            by_provider[ln.provider] = by_provider.get(ln.provider, 0) + 1

    payload = {
        "cache_dir": str(cache_dir),
        "cache_bytes": cache_bytes,
        "enabled_lanes": by_provider,
        "gates": gates,
        "active_runs": active,
        "recent_runs": runs,
    }
    if args.json:
        print(json.dumps(payload, sort_keys=True))
    else:
        kb = cache_bytes / 1024.0
        lanes_summary = ", ".join(f"{k}={v}" for k, v in sorted(by_provider.items()))
        gate_flags: list[str] = []
        if gates["write_stop_active"]:
            gate_flags.append("WRITE_STOP")
        if gates["paused"]:
            gate_flags.append("PAUSED")
        gate_note = f" · gates={'+'.join(gate_flags)}" if gate_flags else ""
        print(f"sf thin status · lanes({lanes_summary}) · active={len(active)}{gate_note} · cache={kb:.1f} KB ({cache_dir})")
        for ar in active:
            print(
                f"  ACTIVE {ar.get('run_id', '?'):<24} pid={ar.get('pid', '?'):<7} "
                f"{ar.get('provider', '?')}:{ar.get('model_alias', '?'):<14} "
                f"{ar.get('lane_id') or '-':<12} {ar.get('elapsed_s', 0)}s"
            )
        if not runs and not active:
            print("  no saved thin runs yet")
        for r in runs:
            print(
                f"  {r.get('run_id', '?'):<24} {r.get('status', '?'):<8} "
                f"{r.get('provider', '?')}:{r.get('model_alias', '?'):<14} "
                f"{r.get('lane_id') or '-':<12} {r.get('duration_s', 0)}s"
            )
    return 0


def _cmd_pause(args: argparse.Namespace) -> int:
    sf_home = resolve_subfleet_home(args.subfleet_home)
    cache_dir = resolve_thin_cache_dir(args.cache_dir)
    policy = load_effective_policy(sf_home)
    marker = set_thin_pause(cache_dir, reason=args.reason, policy=policy)
    active = list_active_runs(cache_dir, prune_stale=True, policy=policy)
    payload = {
        "paused": True,
        "pause_path": str(marker),
        "reason": (args.reason or "").strip() or None,
        "active_runs": active,
    }
    if args.json:
        print(json.dumps(payload, sort_keys=True))
    else:
        reason_note = f" ({payload['reason']})" if payload["reason"] else ""
        print(f"sf paused new thin runs at {marker}{reason_note} (active_runs={len(active)})")
    return 0


def _cmd_resume(args: argparse.Namespace) -> int:
    sf_home = resolve_subfleet_home(args.subfleet_home)
    cache_dir = resolve_thin_cache_dir(args.cache_dir)
    policy = load_effective_policy(sf_home)
    removed = clear_thin_pause(cache_dir, policy=policy)
    payload = {"paused": False, "was_paused": removed}
    if args.json:
        print(json.dumps(payload, sort_keys=True))
    else:
        print("sf resumed thin runs" if removed else "sf thin runs were not paused")
    return 0


def _pid_alive(pid: int) -> bool:
    return pid_alive(pid)


def _detached_pid(run_dir: Path) -> int | None:
    meta_path = run_dir / "detached.json"
    if not meta_path.is_file():
        return None
    try:
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        pid = meta.get("pid") if isinstance(meta, dict) else None
        return int(pid) if isinstance(pid, int) and not isinstance(pid, bool) else None
    except (OSError, ValueError):
        return None


def _cmd_wait(args: argparse.Namespace) -> int:
    cache_dir = resolve_thin_cache_dir(args.cache_dir)
    artifacts_dir = resolve_artifacts_dir(args.artifacts_dir)
    runs_dir = artifacts_dir if artifacts_dir is not None else (cache_dir / "runs")
    run_dir = runs_dir / args.run_id
    receipt_path = run_dir / "receipt.json"
    deadline = time.monotonic() + float(args.timeout)

    while not receipt_path.is_file():
        pid = _detached_pid(run_dir)
        if pid is not None and not _pid_alive(pid):
            # Re-check receipt once in case the child exited right after replacing receipt.json.
            if receipt_path.is_file():
                break
            stderr_path = run_dir / "detached.stderr"
            stderr_tail = ""
            if stderr_path.is_file():
                try:
                    stderr_tail = stderr_path.read_text(encoding="utf-8", errors="replace").strip()[-2000:]
                except OSError:
                    pass
            msg = {
                "run_id": args.run_id,
                "status": "failed",
                "exit_code": 1,
                "error": stderr_tail or f"detached process {pid} exited without writing receipt.json",
            }
            if args.json:
                print(json.dumps(msg, sort_keys=True))
            else:
                print(f"sf wait: {msg['error']}", file=sys.stderr)
            return 1
        if time.monotonic() >= deadline:
            msg = {"run_id": args.run_id, "status": "timeout", "error": f"receipt not ready after {args.timeout}s"}
            if args.json:
                print(json.dumps(msg, sort_keys=True))
            else:
                print(f"sf wait: timed out waiting for {args.run_id}", file=sys.stderr)
            return 124
        time.sleep(0.2)

    data = json.loads(receipt_path.read_text(encoding="utf-8"))
    if args.json:
        print(json.dumps(data, sort_keys=True))
    else:
        print(
            f"[sf run={data.get('run_id')} status={data.get('status')} "
            f"lane={data.get('lane_id')} duration={data.get('duration_s')}s]",
            file=sys.stderr,
        )
        res_path = data.get("deliverable_path") or data.get("result_path")
        if res_path and Path(res_path).is_file():
            text = Path(res_path).read_text(encoding="utf-8").strip()
            if text:
                print(text)
    return int(data.get("exit_code", 0))


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="sf",
        description="Thin native-subagent Subfleet: multi-model + multi-account routing with zero bloat.",
    )
    parser.add_argument("--subfleet-home", default=None, help="Override ~/.subfleet roster/policy directory")
    parser.add_argument("--cache-dir", default=None, help="Override ~/.cache/subfleet-thin state/receipts directory")
    sub = parser.add_subparsers(dest="command", required=True)

    # sf run
    p_run = sub.add_parser("run", help="Run a prompt in-place (default) or in an opt-in auto-cleaned --worktree")
    p_run.add_argument("prompt", nargs="?", default=None, help="Prompt text (or pass -p FILE / stdin)")
    p_run.add_argument("-p", "--prompt-file", dest="prompt_file", default=None, help="Read prompt from file")
    p_run.add_argument("-m", "--model", dest="model", default=None, help="Model alias or ID (astra, opus, neon, helium, ...)")
    p_run.add_argument("--task", default=None, help="Task class when omitting -m (review, build, research, ...)")
    p_run.add_argument("--tier", default=None, help="Tier when omitting -m (trivial, easy, standard, hard)")
    p_run.add_argument("--caller-family", choices=("claude", "codex"), default=None, help="Caller family for cross-family review routing")
    p_run.add_argument("--effort", default=None, help="Reasoning effort override (low, medium, high, xhigh, ultra)")
    p_run.add_argument("-C", "--workdir", dest="workdir", default=".", help="Working directory (executed in-place by default)")
    p_run.add_argument("-s", "--sandbox", dest="sandbox", choices=("read-only", "workspace-write", "danger-full-access"), default=None)
    p_run.add_argument("--write", action="store_true", help="Shorthand for -s workspace-write")
    p_run.add_argument("--worktree", action="store_true", help="Opt-in isolated git worktree (auto-removed on exit after patch capture)")
    p_run.add_argument("--keep-worktree", action="store_true", help="Keep the opt-in --worktree on exit instead of auto-cleaning")
    p_run.add_argument("-o", "--out", dest="out", default=None, help="Copy final markdown deliverable to this path")
    p_run.add_argument("-a", "--account", dest="account", default=None, help="Pin lane by account email/key")
    p_run.add_argument("--lane", dest="lane", default=None, help="Pin exact lane_id (e.g. codex-2, claude-4)")
    p_run.add_argument("-x", "--exclude", action="append", default=[], help="Exclude lane/account (repeatable)")
    p_run.add_argument("--allow-desktop", action="store_true", help="Allow routing to desktop-marked lanes")
    p_run.add_argument("--add-dir", action="append", default=[], help="Additional directory to grant access to (repeatable)")
    p_run.add_argument("--timeout", type=int, default=1800, help="Per-attempt timeout in seconds (default: 1800)")
    p_run.add_argument("--max-failovers", type=int, default=3, help="Max automatic lane failovers on quota/auth errors")
    p_run.add_argument("-d", "--detach", action="store_true", help="Run detached in background; wait with `sf wait <run_id>`")
    p_run.add_argument("--dry-run", action="store_true", help="Print resolved model, lane, and command without executing")
    p_run.add_argument("--json", action="store_true", help="Emit receipt JSON to stdout")
    p_run.add_argument("--run-id", default=None, help=argparse.SUPPRESS)
    p_run.add_argument("--cleanup-prompt", action="store_true", help=argparse.SUPPRESS)
    p_run.add_argument("--artifacts-dir", default=None, help="Override directory for <100 KB run receipts")
    p_run.set_defaults(func=_cmd_run)

    # sf lanes
    p_lanes = sub.add_parser("lanes", help="List configured multi-account lanes and headroom/cooldown state")
    p_lanes.add_argument("--provider", choices=("codex", "claude", "agy"), default=None)
    p_lanes.add_argument("--probe", action="store_true", help="Refresh live stateless usage probes before printing")
    p_lanes.add_argument("--json", action="store_true")
    p_lanes.set_defaults(func=_cmd_lanes)

    # sf status
    p_status = sub.add_parser("status", help="Show recent thin runs, enabled lanes, and tiny cache footprint")
    p_status.add_argument("--last", type=int, default=15, help="Number of recent runs to show")
    p_status.add_argument("--json", action="store_true")
    p_status.set_defaults(func=_cmd_status)

    # sf pause
    p_pause = sub.add_parser("pause", help="Centrally pause new thin runs across all sessions")
    p_pause.add_argument("--reason", default=None, help="Optional reason recorded in the pause marker")
    p_pause.add_argument("--json", action="store_true")
    p_pause.set_defaults(func=_cmd_pause)

    # sf resume
    p_resume = sub.add_parser("resume", help="Resume thin runs after `sf pause`")
    p_resume.add_argument("--json", action="store_true")
    p_resume.set_defaults(func=_cmd_resume)

    # sf wait
    p_wait = sub.add_parser("wait", help="Wait for a detached thin run receipt")
    p_wait.add_argument("run_id", help="Run ID printed by `sf run -d`")
    p_wait.add_argument("--timeout", type=int, default=1800, help="Wait timeout in seconds")
    p_wait.add_argument("--artifacts-dir", default=None)
    p_wait.add_argument("--json", action="store_true")
    p_wait.set_defaults(func=_cmd_wait)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except (ValueError, KeyError, FileNotFoundError, FileExistsError, RuntimeError, PolicyError) as exc:
        if getattr(args, "json", False):
            print(json.dumps({"status": "error", "error": str(exc)}, sort_keys=True))
        else:
            print(f"sf error: {exc}", file=sys.stderr)
        return 2
