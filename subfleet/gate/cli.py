"""Permanent v1 gate command syntax and its distinct exit codes (C-17.1)."""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Sequence

from ..client import Client, DaemonError, DaemonUnavailable, state_root
from ..contracts import Exit
from ..protocol import ProtocolError
from .errors import GateError

EXIT_CODES = {0: "agreement/completion", 1: "operational error", 2: "invalid input",
              3: "changes requested", 4: "blocked/invalid review",
              5: "failed, unverified, or queued merge action",
              int(Exit.DAEMON_UNAVAILABLE): "daemon lacks family routing"}
MANAGED = ("CLAUDE_CODE_MANAGED_SETTINGS_PATH", "CLAUDE_CODE_REMOTE_SETTINGS_PATH",
           "CLAUDE_CODE_MOCK_REMOTE_SETTINGS")


def configure(parser: argparse.ArgumentParser) -> None:
    parser.set_defaults(handler=run, gate_command=None)
    commands = parser.add_subparsers(dest="gate_command")
    for kind in ("pr", "plan", "continue"):
        child = commands.add_parser(kind)
        child.set_defaults(handler=run)
        child.add_argument("gate_id" if kind == "continue" else "target")
        child.add_argument("--main-approve", action="store_true")
        child.add_argument("--peer-account")
        child.add_argument("--exclude-account", action="append", default=[])
        child.add_argument("--max-rounds", type=int, default=None,
                           help="round limit within policy cap (0 uses the policy cap)")
        child.add_argument("--json", action="store_true")
        child.add_argument("--dry-run", action="store_true")
        if kind != "continue":
            child.add_argument("--peer", required=True, choices=("fable", "sol62", "astra", "sol"))
            child.add_argument("--main-model", help="main model for explicit family validation")
            child.add_argument("--brief")
            child.add_argument("-C", dest="workdir", default=None)
            child.add_argument("--on-agreement", choices=("proceed", "merge") if kind == "pr" else ("proceed",), default="proceed")
            if kind == "pr":
                child.add_argument("--merge-method", choices=("merge", "squash"), default="merge")
            else:
                child.set_defaults(merge_method=None)
        else:
            child.add_argument("--response")
        if kind in ("pr", "continue"):
            child.add_argument("--expect-head")
            child.add_argument("--expect-base")
        if kind in ("plan", "continue"):
            child.add_argument("--expect-sha256")


def _emit(result: dict, as_json: bool) -> None:
    if as_json:
        from ..cli import emit, refusal
        if result.get("code"):
            # Older daemons return ordinary results even for a failed operation.
            message = result.get("message") or result.get("status") or "gate failed"
            result = {**result, **refusal(result["code"], message, result.get("fix"))}
        emit(result)
    else:
        print(f"subfleet gate: {result.get('gate_id', '')} · {result['status']}"
              + (f" — {result['message']}" if result.get("message") else ""))


#: How long one `gate.poll` may take, busy answers included: `Client.call` asks
#: again after each (C-16.7), so this is how long a daemon that answers only
#: "busy" is asked.
POLL_TIMEOUT_S = 180


def _poll(client, gate_id: str) -> dict:
    """One `gate.poll`. A daemon at its connection cap answers "busy" before it
    reads the request, and `Client.call` asks again until `POLL_TIMEOUT_S` is
    spent (C-16.7; review of the descriptor hotfix, F8: one busy answer ended
    the loop with exit 1 while the gate carried on in the daemon)."""
    return client.call("gate.poll", {"gate_id": gate_id}, timeout=POLL_TIMEOUT_S)


def run(args, *, client=None, runner=subprocess.run, root: Path | None = None,
        poll_interval: float = .25) -> int:
    from ..policy import DEFAULT_POLICY_PATH, PolicyError, load_policy
    from .service import preview, resolve_peer
    root = Path(root) if root is not None else state_root()
    try:
        if args.gate_command not in {"plan", "pr", "continue"}:
            raise GateError("choose gate pr, plan, or continue")
        peer = getattr(args, "peer", None)
        if args.dry_run or peer == "sol":
            try:
                policy = load_policy(root / "policy.json")
            except PolicyError as exc:
                if isinstance(exc.__cause__, FileNotFoundError):
                    policy = load_policy(DEFAULT_POLICY_PATH)
                elif args.dry_run:
                    raise
                else:
                    policy = None
                    reason = " ".join(str(exc).removeprefix(f"{exc.path}: ").splitlines())
                    print("subfleet gate: sol is retired from dispatch; the daemon resolves it "
                          f"(local policy.json: {reason})", file=sys.stderr)
            if peer == "sol" and policy is not None:
                resolved = resolve_peer(policy, peer)
                print(f"subfleet gate: sol is retired from dispatch; using {resolved}", file=sys.stderr)
            if args.dry_run:
                result = preview(args, root, runner=runner, policy=policy)
                print(json.dumps(result, sort_keys=True, indent=None if args.json else 2))
                return 0
        for key in MANAGED:
            if key in os.environ:
                raise GateError(f"isolated review refused: inherited {key}; review the managed policy before retrying", 4)
        # Validate input requiring no artifact/store before attempting transport.
        if args.gate_command != "continue" and not args.main_approve:
            raise GateError("--main-approve is required; approval cannot be inferred from invocation")
        client = client or Client(root)
        payload = {k: v for k, v in vars(args).items() if k not in {"handler", "command", "version"}}
        if args.gate_command != "continue":
            from ..cli import _require_review_capabilities, caller_family
            payload["caller_family"] = caller_family()
            payload["workdir"] = str(Path(args.workdir or Path.cwd()).expanduser().resolve())
            _require_review_capabilities(client, family=True)
        # Files named by the caller are read by the daemon from absolute paths.
        for key in ("brief", "response"):
            if payload.get(key):
                payload[key] = str(Path(payload[key]).expanduser().resolve())
        op = "gate.continue" if args.gate_command == "continue" else "gate.start"
        result = client.call(op, payload, timeout=180)
        if result.get("job_id") and result.get("code") is None:
            print(f"subfleet gate: {result['gate_id']} peer job {result['job_id']}", file=sys.stderr)
        while result.get("code") is None:
            time.sleep(poll_interval)
            result = _poll(client, result["gate_id"])
        _emit(result, args.json)
        return int(result["code"])
    except (GateError, PolicyError, DaemonUnavailable, DaemonError, ProtocolError, OSError, ValueError) as exc:
        from ..cli import emit, refusal
        code = (int(exc.code) if isinstance(exc, (GateError, PolicyError))
                or isinstance(exc, ProtocolError) and exc.code == Exit.DAEMON_UNAVAILABLE else 1)
        fix = getattr(exc, "fix", None)
        if getattr(args, "json", False):
            emit(refusal(code, str(exc), fix))
        print(f"subfleet gate: {exc}", file=sys.stderr)
        if fix:
            print(f"  fix: {fix}", file=sys.stderr)
        return code
    except KeyboardInterrupt:
        print("subfleet gate: interrupted; the peer job remains in the daemon store", file=sys.stderr)
        return 1


def main(argv: Sequence[str] | None = None) -> int:
    from ..cli import ArgumentParser, invoke
    parser = ArgumentParser(prog="subfleet-gate")
    configure(parser)
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return int(exc.code or 0)
    return invoke(args, run)


if __name__ == "__main__":
    raise SystemExit(main())
