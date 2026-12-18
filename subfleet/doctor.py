"""`subfleet doctor`: the checks that gate the cutover.

The `subfleet` symlink is repointed from v1 to v2 exactly once, and everything
that can be wrong about that flip is cheap to look at and expensive to discover
afterwards: a stale compat table, hook entries that do not match what
`daemon install --hooks` would write, a symlink that still resolves into
`chief-of-staff/subfleet`, a second `claude` or `codex` earlier on PATH, a state
root that was never created, a `daemon.lock` naming a process that is gone.

Every row is `{check, status, detail, fix}` with `status` one of:

* `pass` — looked, and it is right.
* `fail` — looked, and it is wrong. The exit code is 1 when any row fails.
* `unknown` — could not look (no permission, no file to compare against, a
  binary that would not answer). Never reported as a pass; C-17.3 keeps exit 0
  for "ok", and an unknown is not a failure either, so it does not change the
  exit code but it always carries a fix line saying how to find out.

`fix` is a command or a sentence naming what to do, on every row including the
passing ones, so the table reads the same whether it is being skimmed or acted
on.
"""

from __future__ import annotations

from contextlib import closing
import os
import json
import sys
import shutil
import sqlite3
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .client import (Client, DaemonError, DaemonStopped, DaemonUnavailable,
                     LOCK_NAME, SOCKET_NAME, is_stopped)
from .offline import Offline, OfflineUnavailable, SchemaTooNew
from .policy import DEFAULT_POLICY_PATH, PolicyError, continuation_model, load_policy, model_by_id
from .protocol import ProtocolError
from .state_files import read_state
from .provider_env import ProviderEnvironment
from .launch_env import build_environment
from .home_paths import checked_override

PASS, FAIL, UNKNOWN = "pass", "fail", "unknown"
#: Something to act on that is not subfleet failing: it prints a fix line and,
#: like `unknown`, never decides the exit status.
WARN = "warn"

#: A resolved `subfleet` under this directory is still v1 (plan amendment 8:
#: the shadow period runs both, and the symlink is the visible half of the flip).
V1_MARKER = "chief-of-staff/subfleet"
#: Hidden v1 verbs that appear in v1's own usage line and in no v2 parser, so a
#: `subfleet` that answers with them is v1 whatever its path says. Checking the
#: output as well as the path is what catches an entry point that is v2 on disk
#: but imports v1 (see `check_pythonpath`).
V1_OUTPUT_MARKERS = ("_session-hook", "_record-lane-run", "resume-codex,")
STATE_ROOT_ENTRIES = ("state.sqlite3", "policy.json", "lanes.json",
                      "jobs", "lanes", "worktrees", "daemon.log")


def row(check: str, status: str, detail: str, fix: str) -> dict[str, Any]:
    return {"check": check, "status": status, "detail": detail, "fix": fix}


def _run_full(argv: list[str], timeout: float = 20.0, *,
              env: dict[str, str] | None = None) -> tuple[int | None, str]:
    """(rc, all of stdout+stderr). `rc is None` means it could not be run."""
    try:
        done = subprocess.run(argv, capture_output=True, text=True, timeout=timeout,
                              env=build_environment() if env is None else env)
    except (OSError, subprocess.SubprocessError) as exc:
        return None, f"{exc.__class__.__name__}: {exc}"
    return done.returncode, f"{done.stdout or ''}\n{done.stderr or ''}".strip()


def _run(argv: list[str], timeout: float = 20.0, *,
         env: dict[str, str] | None = None) -> tuple[int | None, str]:
    """(rc, first line) — the shape the one-line detail columns want."""
    code, text = _run_full(argv, timeout, env=build_environment() if env is None else env)
    lines = text.splitlines()
    return code, lines[0] if lines else "(no output)"


def path_matches(binary: str) -> list[str]:
    """Every executable named `binary` on PATH, in PATH order, deduplicated."""
    seen: set[str] = set()
    found: list[str] = []
    for entry in (os.environ.get("PATH") or "").split(os.pathsep):
        if not entry or entry in seen:
            continue
        seen.add(entry)
        candidate = Path(entry) / binary
        if candidate.exists() and os.access(candidate, os.X_OK):
            found.append(str(candidate))
    return found


# --- the individual checks ----------------------------------------------------

def check_compat_table() -> dict[str, Any]:
    """The compat table loads and every rule targets a verb v2 can reach."""
    try:
        from . import compat
        report = compat.self_check()
    except Exception as exc:                            # noqa: BLE001
        return row("compat table loads", FAIL,
                   f"subfleet.compat did not import: {exc.__class__.__name__}: {exc}",
                   "every v1 invocation goes through this table; the cutover is "
                   "blocked until it imports")
    if report.get("unreachable"):
        return row("compat table loads", FAIL,
                   f"{report['rules']} rules, {len(report['unreachable'])} target a "
                   f"verb the v2 parser does not accept: "
                   f"{', '.join(report['unreachable'][:5])}",
                   "fix the rule or add the verb; "
                   "`uv run pytest tests/unit/test_compat.py` names each one")
    return row("compat table loads", PASS,
               f"{report['rules']} rules, {report['verbs']} v1 verbs, "
               f"{report['env']} env names, all reachable",
               "`uv run pytest tests/unit/test_compat.py` replays every case")


def check_hook_entries(settings: Path | None = None) -> dict[str, Any]:
    """`~/.claude/settings.json` holds each entry `daemon install --hooks` writes,
    once and as written, at any position among other tools' entries (C-23.25)."""
    from . import hooks
    report = hooks.installed(settings)
    path = report.get("path")
    if not report.get("ok"):
        return row("hook entries in ~/.claude/settings.json", UNKNOWN,
                   f"{path}: {report.get('error')}",
                   f"fix or remove {path}, then `subfleet daemon install --hooks`")
    v1 = report.get("v1_entries") or {}
    v1_note = (f"; v1 bin/subfleet-hook still installed for "
               f"{', '.join(sorted(v1))} (left in place on purpose)" if v1 else "")
    if report.get("matches"):
        return row("hook entries in ~/.claude/settings.json", PASS,
                   f"{path}: all native v2 hook entries are present{v1_note}",
                   "`subfleet daemon install --hooks --dry-run` prints the diff")
    drift = report.get("drift") or {}
    events = ", ".join(f"{event} ({drift[event]})" if event in drift else event
                       for event in report["missing_events"])
    return row("hook entries in ~/.claude/settings.json", FAIL,
               f"{path}: {events} would change{v1_note}",
               "`subfleet daemon install --hooks --dry-run`, then "
               "`subfleet daemon install --hooks`")


def check_symlink() -> dict[str, Any]:
    """Which `subfleet` a session actually runs, and which version it reports."""
    found = shutil.which("subfleet")
    if found is None:
        return row("subfleet on PATH", FAIL, "no `subfleet` on PATH",
                   "put the v2 entry point on PATH before repointing anything")
    real = os.path.realpath(found)
    link = f"{found} -> {real}" if real != found else found
    code, text = _run_full([found, "-V"])
    first = (text.splitlines() or ["(no output)"])[0]
    if V1_MARKER in real:
        return row("subfleet symlink target", FAIL,
                   f"{link} — still v1 ({first})",
                   "repoint the symlink at the v2 entry point when the cutover "
                   "gates in docs/release-gates.md are green")
    if code != 0 and any(marker in text for marker in V1_OUTPUT_MARKERS):
        # v2 answers `-V`; v1 has no such flag and prints its own verb table.
        # The path says v2 and the behaviour says v1, so something on the import
        # path is v1 — `check_pythonpath` names the usual culprit.
        return row("subfleet symlink target", FAIL,
                   f"{link} — the path is not v1 but `{found} -V` answered with "
                   f"v1's verb table, so this entry point imports v1",
                   "check PYTHONPATH and `python -c \"import subfleet; "
                   "print(subfleet.__file__)\"` for which package actually wins")
    if code != 0:
        return row("subfleet symlink target", UNKNOWN,
                   f"{link} — `{found} -V` exited {code}: {first}",
                   f"run `{found} -V` by hand to see why it did not answer")
    return row("subfleet symlink target", PASS, f"{link} — {first}",
               "`subfleet doctor` after any change to this symlink")


def check_pythonpath() -> dict[str, Any]:
    """A `PYTHONPATH` entry holding a `subfleet` package outranks the install.

    Found by running this table for real on 2026-09-05: `PYTHONPATH` was set to
    the v1 checkout, so `.venv/bin/subfleet` — a v2 console script, in a v2
    virtualenv — imported v1's `subfleet` package and printed v1's verb table.
    `PYTHONPATH` precedes both site-packages and any `.pth` an editable install
    adds, so this survives every reinstall and is invisible from the symlink,
    which is why it gets a row of its own.
    """
    entries = [item for item in (os.environ.get("PYTHONPATH") or "").split(os.pathsep)
               if item]
    if _ignores_environment():
        return row("PYTHONPATH does not shadow subfleet", PASS,
                   "this interpreter runs with -E and ignores PYTHON* variables"
                   + (f" ({len(entries)} PYTHONPATH entr{'y' if len(entries) == 1 else 'ies'} present, unread)" if entries else ""),
                   "bin/sf2 and the launchd plist start every entry point this way")
    if not entries:
        return row("PYTHONPATH does not shadow subfleet", PASS, "PYTHONPATH is unset",
                   "keep it that way; the runtime is standard library only")
    entries = [checked_override("PYTHONPATH", item) for item in entries]
    shadows = [item for item in entries
               if (Path(item).expanduser() / "subfleet" / "__init__.py").exists()]
    if not shadows:
        return row("PYTHONPATH does not shadow subfleet", PASS,
                   f"{len(entries)} entr{'y' if len(entries) == 1 else 'ies'}, "
                   f"none holding a `subfleet` package",
                   "`echo $PYTHONPATH` if that ever changes")
    return row("PYTHONPATH does not shadow subfleet", FAIL,
               f"{', '.join(shadows)} hold{'s' if len(shadows) == 1 else ''} a "
               f"`subfleet` package and PYTHONPATH outranks the install, so every "
               f"`subfleet` entry point imports that one",
               "start subfleet through bin/sf2 (python -E) or unset PYTHONPATH; "
               "`python -c \"import subfleet; print(subfleet.__file__)\"` confirms")


def _ignores_environment() -> bool:
    """True when the interpreter was started with -E (or -I): PYTHON* variables are unread."""
    return bool(sys.flags.ignore_environment)


def check_path_shadows(binary: str) -> dict[str, Any]:
    """Report the effective executable without treating provider installs as faults.

    A provider can intentionally have a routing wrapper, a standalone CLI, and
    an app-bundled CLI. Their names alone cannot establish whether PATH order is
    correct. Multiple Subfleet front doors still fail the cutover check.
    """
    matches = path_matches(binary)
    if not matches:
        status = FAIL if binary == "subfleet" else UNKNOWN
        return row(f"PATH shadows for {binary}", status, f"no {binary} on PATH",
                   f"install {binary} or drop it from the fleet's expectations")
    if len(matches) == 1:
        return row(f"PATH shadows for {binary}", PASS, matches[0],
                   f"`which -a {binary}` if that ever changes")
    if binary in ("claude", "codex"):
        return row(f"PATH shadows for {binary}", UNKNOWN,
                   f"{len(matches)} on PATH; effective: {matches[0]}; "
                   f"alternatives: {' , '.join(matches[1:])}; intended ordering is unverified",
                   f"verify the effective {binary} is intended; reorder PATH only if it is not; "
                   f"multiple installed CLIs can be intentional (`which -a {binary}`)")
    return row(f"PATH shadows for {binary}", FAIL,
               f"{len(matches)} on PATH, first wins: {' , '.join(matches)}",
               f"remove the shadowing copies or reorder PATH; `which -a {binary}`")


def check_state_root(root: Path) -> dict[str, Any]:
    if not root.exists():
        return row("state root layout", UNKNOWN,
                   f"{root} does not exist yet",
                   "`subfleet daemon start` creates it (C-2.2)")
    present = [name for name in STATE_ROOT_ENTRIES if (root / name).exists()]
    missing = [name for name in STATE_ROOT_ENTRIES if name not in present]
    if "state.sqlite3" not in present:
        return row("state root layout", UNKNOWN,
                   f"{root}: no store yet ({', '.join(present) or 'empty'})",
                   "`subfleet daemon start` creates the store on first run")
    return row("state root layout", PASS,
               f"{root}: {', '.join(present)}"
               + (f" (not yet: {', '.join(missing)})" if missing else ""),
               "C-2.2 lists everything that belongs here")


def _quoted(stopped: DaemonStopped) -> str:
    """A client fix in this file's convention: the command it names, in backticks.

    The client writes its fixes for `fail()`, which prints them bare
    (subfleet/cli.py); every row here backticks the command it tells the
    operator to run. `DaemonStopped.command` is that command, and it is a
    substring of the fix by construction (C-5.13).
    """
    return stopped.fix.replace(stopped.command, f"`{stopped.command}`")



def check_daemon_lock(root: Path) -> dict[str, Any]:
    """Does `daemon.lock` name a process that is actually alive (C-5.8, C-5.13)?

    Alive is not enough: a holder that is stopped answers nothing, and this row
    passing while the fleet was frozen is what let `doctor` exit 0 through the
    2026-09-20 incident.
    """
    client = Client(root)
    info = client.lock_info()
    socket_present = client.socket_path.exists()
    if info is None:
        if socket_present:
            return row("daemon.lock names a live process", FAIL,
                       f"{root / SOCKET_NAME} exists with no {LOCK_NAME}",
                       "`subfleet daemon start` (it rewrites both)")
        return row("daemon.lock names a live process", PASS,
                   "no lock and no socket: no daemon is running",
                   "`subfleet daemon start` when you want one")
    pid, alive, reason, state = client.holder_report()
    if alive is False:
        return row("daemon.lock names a live process", FAIL,
                   f"pid {info.get('pid')} is gone: {reason}"
                   + (f" — a socket is present but the lock is stale, so "
                      f"{root / SOCKET_NAME} belongs to nobody"
                      if socket_present else ""),
                   "`subfleet daemon start` — a CLI may start one over a dead "
                   "holder, never over a live one (plan amendment 3)")
    if alive and is_stopped(state):
        stopped = DaemonStopped(pid, state, client.socket_path)
        return row("daemon.lock names a live process", FAIL, str(stopped),
                   _quoted(stopped))
    if alive is None:
        return row("daemon.lock names a live process", UNKNOWN,
                   f"pid {info.get('pid')}: {reason}",
                   f"`ps -p {info.get('pid')} -o state=,lstart=` to decide by hand")
    return row("daemon.lock names a live process", PASS,
               f"pid {info.get('pid')}: {reason}"
               + ("" if socket_present else f" (but no {SOCKET_NAME})"),
               "`subfleet daemon status`")


def check_queued_pins(root: Path) -> dict[str, Any]:
    """C-11.2, C-6.12: every unfinished job pinned to a lane names it by lane id.

    Before 2026-09-22 submit resolved a name against the store's lane rows,
    where a Codex lane has no email, and kept the name. Admission resolved it
    against the capacity view, where five such names matched a Claude lane and
    a Codex lane at once: every pass, paced by C-5.10, aborted on them, and
    nothing was placed for 198 minutes. A daemon start rewrites each pin that
    names one lane (`job.pin_canonicalized`); what is left here names several
    lanes or none, so the job's owner has to choose.
    """
    check = "unfinished jobs pin lanes by id"
    try:
        with Offline(root).reading() as conn:
            rows = conn.execute(
                "SELECT job_id,state,pinned_lane FROM jobs WHERE state IN ('queued','waiting','running') "
                "AND pinned_lane IS NOT NULL AND pinned_lane NOT IN (SELECT lane_id FROM lanes) "
                "ORDER BY created_at,rowid").fetchall()
    except (OfflineUnavailable, SchemaTooNew, OSError, sqlite3.Error) as exc:
        return row(check, UNKNOWN, f"no readable store: {exc}",
                   "`subfleet daemon start` once, so a store exists, then run doctor again")
    if not rows:
        return row(check, PASS, "no unfinished job pins a lane by any other name",
                   "nothing to do while this passes")
    named = "; ".join(f"{item['job_id']} ({item['state']}) pinned {item['pinned_lane']!r}" for item in rows[:10])
    more = f"; and {len(rows) - 10} more" if len(rows) > 10 else ""
    return row(check, FAIL, f"{len(rows)} unfinished jobs pin a name, not a lane id: {named}{more}",
               "`subfleet daemon stop` then `subfleet daemon start`: a start rewrites each pin that "
               "names one lane; for one that names several or none, `subfleet kill <job>` and "
               "resubmit with `-a <lane id>` (`subfleet lanes list` shows the ids)")


def check_continuation_models(root: Path) -> dict[str, Any]:
    """C-11.11: compare recorded identities to this root's policy without migrating either store."""
    check = "continuation models"
    path = root / "policy.json"
    try:
        policy = load_policy(path if path.exists() else DEFAULT_POLICY_PATH)
    except (PolicyError, OSError) as exc:
        return row(check, FAIL, str(exc), "correct policy.json, then rerun doctor")

    missing = set()
    unreadable = []

    try:
        if (root / "state.sqlite3").is_file():
            with Offline(root).reading() as conn:
                jobs = conn.execute("SELECT job_id FROM jobs WHERE kind='resume' AND state IN ('queued','waiting')").fetchall()
            for job in jobs:
                job_id = job["job_id"]
                try:
                    manifest = json.loads(read_state(root / "jobs" / job_id / "manifest.json", limit=16 * 1024 * 1024))
                    model_id = manifest["resume"]["model_id"]
                except (OSError, ValueError, KeyError, TypeError):
                    unreadable.append(job_id)
                    continue
                if not isinstance(model_id, str) or not model_id:
                    unreadable.append(job_id)
                elif model_by_id(policy, model_id) is None:
                    missing.add(f"resume {job_id} ({model_id!r})")
        conversations = root / "conversations.sqlite3"
        if conversations.is_file():
            with closing(sqlite3.connect(conversations.resolve().as_uri() + "?mode=ro", uri=True)) as conn:
                for cid, provider, model in conn.execute(
                        "SELECT conversation_id,provider,json_extract(settings_json,'$.model') FROM conversations"):
                    if not isinstance(model, str) or not model:
                        unreadable.append(cid)
                        continue
                    try:
                        continuation_model(policy, model, provider=provider)
                    except PolicyError:
                        missing.add(f"conversation {cid} ({model!r})")
    except (OfflineUnavailable, SchemaTooNew, OSError, sqlite3.Error) as exc:
        unreadable.append(type(exc).__name__)
    if missing:
        return row(check, WARN, "no route for recorded model in " + ", ".join(sorted(missing)),
                   "add a resume_only entry with the recorded ID and provider in policy.json, "
                   "or route a retired conversation model with a retired alias")
    if unreadable:
        return row(check, UNKNOWN, "could not read model for " + ", ".join(unreadable),
                   "check the stores and resume manifests, then rerun doctor")
    return row(check, PASS, "no unroutable recorded models found", "nothing to do while this passes")


def check_provider(binary: str, *, root: Path | None = None) -> dict[str, Any]:
    found = shutil.which(binary)
    if found is None:
        return row(f"{binary} --version", FAIL, f"{binary} is not on PATH",
                   f"install {binary}; no lane of that provider can launch without it")
    policy_path = root / "policy.json" if root is not None else DEFAULT_POLICY_PATH
    try:
        policy = load_policy(policy_path if policy_path.exists() else DEFAULT_POLICY_PATH)
    except PolicyError as exc:
        return row(f"{binary} --version", FAIL, str(exc), "correct policy.json, then rerun doctor")
    code, text = _run([found, "--version"], env=ProviderEnvironment(policy).build(binary))
    if code is None:
        return row(f"{binary} --version", UNKNOWN, f"{found}: {text}",
                   f"run `{found} --version` by hand")
    if code != 0:
        return row(f"{binary} --version", FAIL, f"{found} exited {code}: {text}",
                   f"reinstall or re-authenticate {binary}")
    return row(f"{binary} --version", PASS, f"{found}: {text}",
               "C-12 pins the minimum version each adapter needs")


def check_socket_path(root: Path) -> dict[str, Any]:
    """`sun_path` is capped near 104 bytes; a long `SUBFLEET_HOME` is unfixable
    later, so it is worth one line here."""
    from .cli import AF_UNIX_PATH_MAX
    path = Client(root).socket_path
    encoded = len(str(path).encode())
    if encoded <= AF_UNIX_PATH_MAX:
        return row("socket path fits AF_UNIX", PASS, f"{encoded} bytes",
                   "keep SUBFLEET_HOME short")
    return row("socket path fits AF_UNIX", FAIL,
               f"{path} is {encoded} bytes; the kernel caps a unix socket path "
               f"near {AF_UNIX_PATH_MAX}, so no daemon can ever listen there — "
               f"set SUBFLEET_HOME to a shorter path",
               "set SUBFLEET_HOME to a shorter path, then `subfleet daemon start`")


def check_never_rules(settings: Path | None = None) -> dict[str, Any]:
    """C-14.3: the never-rules PreToolUse guard is installed for this user.

    v2 never writes this entry — it belongs to the guard, not to subfleet — so
    the honest report when the file cannot be read is `unknown`, not a failure.
    """
    from .home_paths import home_path
    path = (settings if settings is not None else Path(home_path(
        "SUBFLEET_CLAUDE_SETTINGS", lambda: "~/.claude/settings.json", test_only=True)).expanduser())
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        return row("never-rules hook in ~/.claude/settings.json", UNKNOWN,
                   f"{path}: {exc.__class__.__name__} — cannot tell (C-14.3)",
                   f"read {path} by hand, or reinstall the guard hook")
    if any(marker in text for marker in
           ("never-rules", "never_rules", "subfleet-guard")):
        return row("never-rules hook in ~/.claude/settings.json", PASS,
                   f"{path}: present", "`subfleet doctor` after editing that file")
    return row("never-rules hook in ~/.claude/settings.json", FAIL,
               f"no never-rules hook in {path} (C-14.3)",
               "install the guard's PreToolUse hook; subfleet does not write it")


def check_guard_preflight(root: Path) -> dict[str, Any]:
    """C-14.2, C-23.5: the Codex guard preflight's deadline and cached verdicts.

    Offline, this reports the effective ``CODEX_GUARD_PREFLIGHT_TIMEOUT`` and how
    many verified markers are current; a deadline that cannot be parsed fails
    here rather than at the next launch.
    """
    from .guard import preflight as guard
    check = "codex guard preflight settings"
    try:
        deadline = guard.resolve_timeout()
    except ValueError:
        return row(check, FAIL, f"{guard.TIMEOUT_ENV} is invalid", guard._CONFIG_FIX)
    source = "env" if os.environ.get(guard.TIMEOUT_ENV, "").strip() else "default"
    try:
        directory = guard.cache_dir(root)
    except ValueError as exc:
        return row(check, FAIL, str(exc), guard._CACHE_CONFIG_FIX)
    try:
        hook, pin, _ = guard.load_guard(root)
    except ValueError as exc:
        return row(check, FAIL, str(exc), guard._FIX)
    markers = 0
    try:
        markers = sum(1 for path in directory.glob("guard-ok-*.json")
                      if guard.read_cached_verdict(directory, path.name[len("guard-ok-"):-len(".json")]))
    except OSError:
        pass
    return row(check, PASS,
               f"hooks/list deadline {deadline:g}s ({source}); {markers} current verified marker(s) "
               f"in {directory}; local overlay valid: hook {hook}; TRUST {pin} "
               "(runtime trust requires preflight)",
               f"set {guard.TIMEOUT_ENV} for the daemon to change the deadline; delete "
               f"{directory} to force re-verification")


def check_guard_preflight_live(root: Path) -> list[dict[str, Any]]:
    """C-14.2 (``--live``): run the trust preflight for every enabled Codex lane home."""
    from .guard import preflight as guard
    from .offline import Offline, OfflineUnavailable, SchemaTooNew
    from .provider_env import ProviderEnvironment
    try:
        lanes = Offline(root).lanes()
    except (OfflineUnavailable, SchemaTooNew, OSError, ValueError):
        return [row("codex guard preflight (live)", UNKNOWN,
                    "no readable store yet (the daemon has not run here)",
                    "start the daemon, then rerun subfleet doctor --live")]
    try:
        policy_path = root / "policy.json"
        # As a new daemon does: before policy.json exists, use shipped defaults.
        policy = load_policy(policy_path if policy_path.exists() else DEFAULT_POLICY_PATH)
    except PolicyError as exc:
        return [row("codex guard preflight (live)", FAIL, str(exc), "correct policy.json, then rerun doctor --live")]
    environment = ProviderEnvironment(policy)
    rows = []
    for lane in lanes:
        if lane.get("provider") != "codex" or not lane.get("enabled", 1):
            continue
        home = lane.get("home") or lane.get("credential_ref")
        check = f"codex guard preflight {lane.get('lane_id')}"
        if not home:
            rows.append(row(check, UNKNOWN, "lane has no home directory", "enroll the lane with a home"))
            continue
        # The same `codex` the adapter resolves on PATH; a pass here writes the
        # marker the daemon reuses (same key: version, home, override, seed files).
        result = guard.preflight("codex", home=home, workdir=root, state_root=root,
                                 env=environment.build("codex"), env_pass=environment.pass_names)
        deadline = f"{result.timeout_s:g}s" if result.timeout_s is not None else "unset"
        detail = (f"{result.kind or 'refused'} in {result.elapsed_s}s (deadline {deadline}"
                  f"{', cached' if result.cached else ''}"
                  f"{', probe pid ' + str(result.probe_pid) if result.probe_pid else ''}): {result.message}")
        rows.append(row(check, PASS if result.ok else FAIL, detail, result.fix or "rerun subfleet doctor --live"))
    if not rows:
        rows.append(row("codex guard preflight (live)", PASS, "no enabled Codex lane homes to verify",
                        "enroll a Codex lane to verify its guard"))
    return rows


def check_toolchain(binary: str = "uv") -> dict[str, Any]:
    """A dev-time dependency, not a runtime one: absent is `unknown`, not `fail`.

    Nothing the daemon or the adapters do needs `uv` (the runtime is standard
    library only); the tests and `uv sync` do, so it is worth one row.
    """
    found = shutil.which(binary)
    if found is None:
        return row(f"{binary} --version", UNKNOWN, f"{binary} is not on PATH",
                   f"only the test and build paths need {binary}; the runtime "
                   f"is standard library only")
    code, text = _run([found, "--version"])
    if code == 0:
        return row(f"{binary} --version", PASS, f"{found}: {text}",
                   "`uv sync --group dev` before running the suite")
    return row(f"{binary} --version", UNKNOWN, f"{found} exited {code}: {text}",
               f"run `{found} --version` by hand")


def check_module(name: str) -> dict[str, Any]:
    """A module the verbs degrade without. Missing is `unknown`: the verb that
    needs it says so itself, and a partial checkout is not a broken install."""
    try:
        __import__(f"subfleet.{name}")
    except ImportError as exc:
        return row(f"subfleet.{name}", UNKNOWN, f"not importable: {exc}",
                   f"the verbs that need subfleet.{name} degrade rather than fail")
    return row(f"subfleet.{name}", PASS, "importable",
               "nothing to do while this passes")


def check_daemon_environment(root: Path) -> dict[str, Any]:
    """C-17.8: ask the daemon for extra names, never inspect process values."""
    check = "daemon environment allowlist"
    try:
        status = Client(root, timeout=5).call("daemon.status")
    except (DaemonUnavailable, DaemonError, ProtocolError, OSError):
        return row(check, UNKNOWN, "daemon environment names unavailable",
                   "start the daemon and run `subfleet doctor` again")
    report = status.get("environment") if isinstance(status, dict) else None
    if not isinstance(report, dict) or not isinstance(report.get("extra_names"), list):
        return row(check, UNKNOWN, "daemon does not report environment names (predates C-17.8)",
                   "restart it on this release when no jobs are running")
    names = report["extra_names"]
    from .launch_env import valid_name
    if any(not isinstance(name, str) for name in names):
        return row(check, UNKNOWN, "daemon returned malformed environment names",
                   "restart it on this release when no jobs are running")
    if names:
        display = [name if valid_name(name) else json.dumps(name) for name in sorted(set(names))]
        return row(check, WARN, "outside the default allowlist: " + ", ".join(display),
                   "review policy env.pass; restart through `subfleet daemon start` or launchd")
    return row(check, PASS, "all daemon names are allowlisted", "nothing to do while this passes")


def held_lane_fix(lane: dict[str, Any]) -> str:
    """D-ENV2 (review r5, P3-2): the lanes.json edit that repairs a held lane.

    C-1.3's one exception binds a variable in place only from a row for the same
    lane id, provider and account; the variable is a placeholder for the
    operator's own, never a value.
    """
    edit = {"lane_id": lane.get("lane_id"), "provider": lane.get("provider"),
            "account_key": lane.get("account_key"), "credential_kind": "env",
            "credential_ref": "<VARIABLE>"}
    return (f"in lanes.json, give lane {lane.get('lane_id')} the row {json.dumps(edit)} (edit its row if it "
            "has one, keeping the other fields), where <VARIABLE> is a daemon variable no launch inherits "
            "that holds the lane's OAuth token; then restart the daemon when no jobs are running")


def check_daemon_lane_credentials(root: Path) -> dict[str, Any]:
    """C-17.8: the env-kind lanes' variables the daemon holds, on their own row.

    They belong in the daemon, which hands each only to its own lane, so they
    are listed, not warned about; names only, never values. A held lane, whose
    variable some launch inherits (C-10.5), warns, naming the lane, its variable
    and the lanes.json edit that repairs it (review r5, P3-2). That warning names
    the store's lane ids and accounts, which came from lanes.json, so it is
    scrubbed as `daemon start` scrubs its note on the same lane (C-25.7; review
    r1 of #248, P3-2).
    """
    check = "daemon lane credential variables"
    try:
        status = Client(root, timeout=5).call("daemon.status")
    except (DaemonUnavailable, DaemonError, ProtocolError, OSError):
        return row(check, UNKNOWN, "daemon environment names unavailable",
                   "start the daemon and run `subfleet doctor` again")
    report = status.get("environment") if isinstance(status, dict) else None
    names = report.get("lane_credentials") if isinstance(report, dict) else None
    if not isinstance(names, list):
        return row(check, UNKNOWN, "daemon does not list lane credential variables (predates C-17.8's row)",
                   "restart it on this release when no jobs are running")
    from .launch_env import refused_reference, valid_name
    if any(not isinstance(name, str) for name in names):
        return row(check, UNKNOWN, "daemon returned malformed environment names",
                   "restart it on this release when no jobs are running")
    lanes = status.get("lanes")
    # The scheduler's own rule for `credential-refused` (C-11.8), on the daemon's rows.
    held = [lane for lane in (lanes if isinstance(lanes, list) else ()) if isinstance(lane, dict)
            and lane.get("credential_kind") == "env" and refused_reference(lane.get("credential_ref"))]
    display = [name if valid_name(name) else json.dumps(name) for name in sorted(set(names))]
    listed = ("held by the daemon alone, each for its own lane: " + ", ".join(display) if display
              else "the daemon holds no env-kind lane variable")
    if held:
        from .daemon_log import scrubbed
        many = len(held) > 1
        # Each lane's words are scrubbed apart, so no lane's is cut for the others' length.
        lanes_text = ", ".join(scrubbed(f"{lane.get('lane_id')} (credential-refused={lane['credential_ref']})")
                               for lane in held)
        others = ("the other lanes' variables, " + listed if display
                  else "the daemon holds no other lane's variable")
        return row(check, WARN, f"lane{'s' * many} {lanes_text} {'are' if many else 'is'} held (C-10.5), so "
                   f"nothing launches on {'them' if many else 'it'}; {others}",
                   "; ".join(scrubbed(held_lane_fix(lane)) for lane in held))
    if not names:
        return row(check, PASS, listed, "nothing to do")
    return row(check, PASS, listed, "nothing to do; no launch inherits them")


def check_live(root: Path) -> dict[str, Any]:
    """`--live`: one `ping` against the daemon (C-16.2).

    Without text: a ping with text parks a notice (C-15.8), and a liveness
    question has nothing to tell anyone. Until 2026-10-03 every `doctor --live`
    parked a "doctor" notice for the literal session `operator`, which nothing
    reads."""
    try:
        result = Client(root, timeout=5).call("ping", {})
    except DaemonStopped as exc:
        return row("ping the daemon", FAIL, str(exc), _quoted(exc))
    except DaemonUnavailable as exc:
        return row("ping the daemon", FAIL, str(exc), "`subfleet daemon start`")
    except (DaemonError, ProtocolError, OSError) as exc:
        return row("ping the daemon", FAIL, f"{exc.__class__.__name__}: {exc}",
                   getattr(exc, "fix", None) or "`subfleet daemon logs -n 40`")
    if not result.get("pong"):
        return row("ping the daemon", FAIL, f"unexpected reply: {result}",
                   "`subfleet daemon logs -n 40`")
    return row("ping the daemon", PASS,
               f"pong from subfleet {result.get('version')}",
               "`subfleet daemon status` for the rest")


#: C-16.6: below this the daemon runs short of descriptors under ordinary load.
OPEN_FILES_MINIMUM = 1024
#: C-16.6, C-16.7: `--live` fails when this share of the soft limit is open.
OPEN_FILES_ALARM = .8
RESTART_CAUTION = ("it unloads and reloads the launchd job, which can restart the daemon: "
                   "check `subfleet runs --running` first")


def check_launchd_limit(plist: Path | None = None) -> dict[str, Any]:
    """C-16.6: does the launchd plist give the daemon room for descriptors?

    The daemon raises its own soft limit at start, so a plist without
    `NumberOfFiles` is not a failure, only a missing second line of defence;
    `--live` reports what the running daemon actually has.
    """
    from . import descriptors
    if plist is None:
        from .cli import launchd_plist_path    # deferred: doctor does not load the CLI at import
        plist = launchd_plist_path()
    check = "launchd open-file limit"
    if not plist.exists():
        return row(check, UNKNOWN, f"no launchd job at {plist}; the daemon raises its own limit at start",
                   "`subfleet daemon install` when launchd should own the daemon")
    value = descriptors.plist_open_files(plist)
    if value is None:
        return row(check, UNKNOWN,
                   f"{plist} sets no SoftResourceLimits.NumberOfFiles, so launchd starts the "
                   f"daemon at its default (`launchctl limit maxfiles`) and the daemon must raise it itself",
                   f"`subfleet daemon install` writes it; {RESTART_CAUTION}")
    if value < OPEN_FILES_MINIMUM:
        return row(check, FAIL, f"{plist} sets NumberOfFiles to {value}",
                   f"`subfleet daemon install` writes {descriptors.launchd_open_files()}; {RESTART_CAUTION}")
    return row(check, PASS, f"{plist} sets NumberOfFiles to {value}", "nothing to do while this passes")


def check_descriptors_live(root: Path) -> dict[str, Any]:
    """`--live`, C-16.6 and C-16.7: the running daemon's limit, open descriptors and connections."""
    check = "daemon descriptors"
    try:
        status = Client(root, timeout=5).call("daemon.status")
    except DaemonStopped as exc:
        return row(check, FAIL, str(exc), _quoted(exc))
    except DaemonUnavailable as exc:
        return row(check, FAIL, str(exc), "`subfleet daemon start`")
    except (DaemonError, ProtocolError, OSError) as exc:
        return row(check, FAIL, f"{exc.__class__.__name__}: {exc}", "`subfleet daemon logs -n 40`")
    budget = status.get("descriptors")
    if not isinstance(budget, dict):
        return row(check, UNKNOWN, "the daemon does not report descriptors (it predates C-16.6)",
                   "restart it on this release when no jobs are running (`subfleet runs --running`)")
    soft, hard, open_now = budget.get("soft_limit"), budget.get("hard_limit"), budget.get("open")
    detail = (f"{'unknown' if open_now is None else open_now} open of soft limit "
              f"{soft if soft is not None else 'unlimited'} (hard {hard if hard is not None else 'unlimited'}); "
              f"{budget.get('connections')} of {budget.get('max_connections')} client connections; "
              f"refused {budget.get('refused', 0)}, idle closed {budget.get('idle_closed', 0)}, "
              f"dropped for departed clients {budget.get('abandoned', 0)}, "
              f"accept failures {budget.get('accept_failures', 0)}")
    if soft is not None and soft < OPEN_FILES_MINIMUM:
        return row(check, FAIL, detail + f"; a soft limit under {OPEN_FILES_MINIMUM} runs out under load",
                   f"`subfleet daemon install` sets NumberOfFiles in the plist; {RESTART_CAUTION}")
    if soft is not None and (open_now is None or open_now >= OPEN_FILES_ALARM * soft):
        return row(check, FAIL, detail + " — close to the limit",
                   "`subfleet daemon logs -n 80` and look for 'client connections' and 'accept failed'")
    return row(check, PASS, detail, "nothing to do while this passes")


def check_mirror(root: Path) -> dict[str, Any]:
    """C-23.28: mirror health is a state file, never a quiet log.

    Judged only from the mirror's per-pass sidecar: a pass the sidecar records
    as in flight is healthy until thirty minutes after its recorded start, and
    only then is the mirror `stalled`, unless the last pass before it did not
    end `ok`: the mirror is then `stalled` from that failure until a pass ends
    `ok`, in flight or not. v1 read the log's mtime instead and
    reported a false "stalled" on 2026-08-19 07:08, because `--quiet` keeps the
    log silent on a no-op pass. An absent sidecar is `unknown`, not a failure:
    a fresh install has simply never run a pass.
    """
    from .sessions import mirror as mirror_module
    try:
        policy = load_policy(root / "policy.json")
    except (PolicyError, OSError):
        try:
            policy = load_policy(DEFAULT_POLICY_PATH)
        except (PolicyError, OSError):
            policy = {}
    health = mirror_module.health(root, policy)
    fix = "`subfleet sessions mirror --once`, then `subfleet daemon logs -n 40`"
    if health["status"] == "absent":
        return row("desktop sidebar mirror", UNKNOWN, health["detail"], fix)
    if health["status"] == "stalled":
        return row("desktop sidebar mirror", FAIL, health["detail"], fix)
    return row("desktop sidebar mirror", PASS, health["detail"],
               "`subfleet sessions mirror --status` for the sidecar")


def check_sidebar_load(root: Path) -> dict[str, Any]:
    """C-23.28: health is not reach. The app lists its session folder only when
    it loads it, so a session the mirror copied in afterwards is missing from
    the running app's sidebar until the next load.

    Read from the mirror's journal of its own copies and the app's log. A copy
    waiting for a relaunch is `warn`; a log that names no load is `unknown`.
    """
    from .sessions import mirror as mirror_module
    try:
        policy = load_policy(root / "policy.json")
    except (PolicyError, OSError):
        policy = {}
    check = "desktop sidebar load"
    try:
        gap = mirror_module.load_gap(root, policy)
    except Exception as exc:                            # noqa: BLE001 - one row, not the table
        return row(check, UNKNOWN, f"{type(exc).__name__}: {exc}",
                   "`subfleet sessions mirror --status`")
    status = gap.get("status")
    if status == "relaunch":
        return row(check, WARN, gap["detail"],
                   "quit and reopen the Claude app (⌘Q + reopen); "
                   "`subfleet sessions mirror --status` lists the sessions")
    if status == "unknown":
        return row(check, UNKNOWN, gap["detail"],
                   "open the Claude app once so its log records a session-folder load")
    return row(check, PASS, gap["detail"], "`subfleet sessions mirror --status`")


def check_sidebar_splits(root: Path) -> dict[str, Any]:
    """C-23.28: a session id that opens one conversation under some logins and
    another under the rest shows as two rows with one title. While both are
    unarchived a person can open the stale one (2026-10-10), so it is a `warn`;
    read from the last full pass's record, and `unknown` before any pass.
    """
    from .sessions import mirror as mirror_module
    check = "desktop sidebar split ids"
    try:
        splits = mirror_module.splits(root)
    except Exception as exc:                            # noqa: BLE001 - one row, not the table
        return row(check, UNKNOWN, f"{type(exc).__name__}: {exc}",
                   "`subfleet sessions mirror --status`")
    if splits.get("checked_at") is None:
        return row(check, UNKNOWN, "no full mirror pass has recorded its inventory",
                   "`subfleet sessions mirror --once`")
    # Only a pass that listed every folder and read every copy replaces the
    # report, so an old one says nothing about the store as it is now.
    checked = mirror_module._instant(str(splits.get("checked_at")))
    age_min = ((datetime.now(timezone.utc) - checked).total_seconds() / 60
               if checked is not None else None)
    if age_min is None or age_min > mirror_module.DEFAULT_HANG_MIN:
        return row(check, UNKNOWN,
                   f"the last whole inventory is from {splits.get('checked_at')}; no pass "
                   "since has listed every folder and read every copy",
                   "`subfleet sessions mirror --status` for what holds the passes; "
                   "`subfleet sessions mirror --once`")
    live, count = int(splits.get("live") or 0), int(splits.get("count") or 0)
    if live:
        titles = []
        for item in splits.get("sessions") or []:
            if item.get("live"):
                titles.append(next((part.get("title") for part in item.get("conversations") or []
                                    if not part.get("archived") and part.get("title")), "")
                              or str(item.get("name")))
        named = ", ".join(titles[:3]) + (f" and {live - 3} more" if live > 3 else "")
        return row(check, WARN,
                   f"{live} session id{'s' if live != 1 else ''} open"
                   f"{'' if live != 1 else 's'} a different conversation under different "
                   f"logins, and both rows show: {named}",
                   "`subfleet sessions mirror --status` names both conversations; archive "
                   "the one you do not want")
    return row(check, PASS,
               f"no session id shows as two rows ({count} split id"
               f"{'s' if count != 1 else ''}, each with at most one side unarchived)",
               "`subfleet sessions mirror --status`")


# --- the table ----------------------------------------------------------------

def _with_fix(row: dict[str, Any]) -> dict[str, Any]:
    """Every doctor row carries a fix line, whatever it reports (C-17.1)."""
    fix = (row.get("fix") or "").strip()
    if not fix:
        detail = str(row.get("detail", ""))
        if row.get("status") == "pass":
            fix = "nothing to do"
        elif "no readable store" in detail or "no store" in detail:
            fix = "start the daemon once (subfleet daemon start) so a store exists, then run doctor again"
        else:
            fix = "read the detail: the identity checks name the lane and the command that releases it"
    return {**row, "fix": fix}


def checks(root: Path, *, live: bool = False,
           settings: Path | None = None) -> list[dict[str, Any]]:
    rows = [
        check_compat_table(),
        check_hook_entries(settings),
        check_never_rules(settings),
        check_symlink(),
        check_pythonpath(),
        *(check_path_shadows(binary) for binary in ("subfleet", "claude", "codex")),
        *(check_provider(binary, root=root) for binary in ("claude", "codex")),
        check_toolchain("uv"),
        check_guard_preflight(root),
        check_state_root(root),
        check_socket_path(root),
        check_daemon_lock(root),
        check_daemon_environment(root),
        check_daemon_lane_credentials(root),
        check_launchd_limit(),
        check_queued_pins(root),
        check_continuation_models(root),
        check_mirror(root),
        check_sidebar_load(root),
        check_sidebar_splits(root),
        *(check_module(name) for name in ("store", "procs", "compat", "hooks",
                                          "sessions.mirror")),
    ]
    if live:
        rows.append(check_live(root))
        rows.append(check_descriptors_live(root))
        rows += check_guard_preflight_live(root)
    table = rows
    # C-10.3, C-10.7: the identity checks are rows of this one table. cli imports
    # doctor at module load, so the import is deferred to the call.
    from . import cli as _identity_source
    table.append(_with_fix(_identity_source._identity_roster_check(root)))
    if live:
        table += [_with_fix(row) for row in _identity_source.live_checks(root)]
    return table
def render(rows: list[dict[str, Any]]) -> str:
    width = max((len(item["check"]) for item in rows), default=0)
    lines = []
    for item in rows:
        lines.append(f"{item['status'].upper():<7} {item['check']:<{width}}  "
                     f"{item['detail']}")
        if item["status"] != PASS:
            lines.append(f"{'':<7} {'':<{width}}  fix: {item['fix']}")
    return "\n".join(lines)


def exit_code(rows: list[dict[str, Any]]) -> int:
    """1 when anything failed; an `unknown` or a `warn` never decides the exit status."""
    from .contracts import Exit
    return int(Exit.OPERATIONAL if any(item["status"] == FAIL for item in rows)
               else Exit.OK)
