"""`subfleet retention` (C-17.1, C-8.6, C-8.7, C-8.8, design d635).

The offline verbs work over the state root. `archives` lists what
retention has archived, `restore` puts an archive back (it touches only its
destinations and the archive's lock file), `survey` is a read-only dry run of
retention over the state root, `outcomes` reads a session's retired unread job
outcomes, `offload` moves settled archives' stored files and bundles to another
volume, and `recall` brings them back (`retention_offload`). `delete` asks the
daemon to remove the kept trees of an
operator-approved list of finished jobs (`retention_delete`, decision d2660):
`--dry-run` says what it would do, `--apply` does it, `--status` and `--stop`
read and end it. `retire` asks the daemon to retire named finished jobs ahead
of their pool's budget or to withdraw that request.
"""
from __future__ import annotations

import argparse
import json
import time
from pathlib import Path

from .client import state_root
from .contracts import Exit

#: How often a followed `delete` reads the daemon's record.
DELETE_POLL_S = 2.0
#: C-8.6: the outcomes for which the request is settled.
SETTLED = {"requested", "already-requested", "withdrawn", "not-requested", "retired"}


def add_verbs(sub) -> None:
    parser = sub.add_parser("retention",
                            help="archives of retired jobs: list, restore, survey, outcomes, delete, retire, offload, recall")
    verbs = parser.add_subparsers(dest="retention_command")
    parser.set_defaults(handler=cmd_retention, retention_command=None)
    listing = verbs.add_parser("archives", help="every archive retention has written")
    listing.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    restore = verbs.add_parser("restore", help="put a retired job's trees back")
    restore.add_argument("archive", help="the archive's name (normally the job id)")
    restore.add_argument("--to", type=Path, help="restore into DIR/worktree, DIR/job and DIR/admin instead")
    restore.add_argument("--repository", type=Path,
                         help="a clone of the project to take omitted files and prerequisites from")
    restore.add_argument("--check", action="store_true", help="only verify the archive")
    restore.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    survey = verbs.add_parser("survey", help="read-only dry run: what retention would retire and keep")
    survey.add_argument("--no-sizes", action="store_true", help="skip measuring trees")
    survey.add_argument("--no-holders", action="store_true", help="skip the process listing")
    survey.add_argument("--sample", type=int, metavar="N",
                        help="estimate from N sampled jobs what retirement frees versus archives (read-only)")
    survey.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    offload = verbs.add_parser("offload", help="move settled archives' stored files and bundles to another volume")
    offload.add_argument("--to", type=Path, required=True, metavar="DIR",
                         help="a folder on an encrypted local volume; archives go to DIR/subfleet-archive/<source>/<name>")
    offload.add_argument("--limit", type=int, metavar="N", help="archives per run (largest first)")
    offload.add_argument("--min-bytes", type=int, default=0, metavar="B", help="skip archives smaller than B bytes")
    offload.add_argument("--keep-internal", action="store_true",
                         help="copy and verify only: a backup that deletes nothing")
    offload.add_argument("--dry-run", action="store_true", help="write nothing; list what would move")
    offload.add_argument("--allow-unencrypted", action="store_true", help="accept a volume that is not encrypted")
    offload.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    recall = verbs.add_parser("recall", help="bring an offloaded archive's files back")
    recall.add_argument("archive", nargs="?", help="the archive's name")
    recall.add_argument("--all-on", type=Path, metavar="DIR", help="every archive offloaded to DIR")
    recall.add_argument("--drop-external", action="store_true", help="remove the external copy once it is back")
    recall.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    outcomes = verbs.add_parser("outcomes", help="retired unread job outcomes, even after their notices expired")
    outcomes.add_argument("--session", required=True, help="the session whose archived outcomes to read")
    outcomes.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    delete = verbs.add_parser("delete", help="delete the kept trees of an approved list of finished jobs (C-8.7)")
    delete.add_argument("--request", type=Path, metavar="FILE",
                        help="the request: ruling, jobs, age_exempt, min_age_days, exclude_repositories, min_free_gb")
    action = delete.add_mutually_exclusive_group(required=True)
    action.add_argument("--dry-run", dest="delete_action", action="store_const", const="dry-run",
                        help="gate every job and say what would be deleted and kept; writes nothing")
    action.add_argument("--apply", dest="delete_action", action="store_const", const="apply",
                        help="delete, one job at a time; the daemon keeps going after a restart")
    action.add_argument("--status", dest="delete_action", action="store_const", const="status",
                        help="the request, what each job came to so far, and totals")
    action.add_argument("--stop", dest="delete_action", action="store_const", const="stop",
                        help="end the running request at the next job boundary")
    delete.add_argument("--limit", type=int, metavar="N", help="with --apply: end the run after N deletions")
    delete.add_argument("--detach", action="store_true",
                        help="start it and return at once instead of following it; read it with --status")
    delete.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    retire = verbs.add_parser("retire", help="retire finished jobs ahead of the budget (asks the daemon)")
    retire.add_argument("ids", nargs="+", metavar="JOB")
    retire.add_argument("--withdraw", action="store_true", help="take the request back")
    retire.add_argument("--dry-run", action="store_true", help="show what a request would do without recording it")
    retire.add_argument("--reason", help="recorded with the request")
    retire.add_argument("--json", action="store_true", default=argparse.SUPPRESS)


def cmd_retention(args: argparse.Namespace) -> int:
    from . import retention_archive as rarch
    from .cli import emit, fail, out
    command = args.retention_command
    as_json = getattr(args, "json", False)
    if command == "delete":
        return _delete(args, as_json)
    if command == "retire":
        return _retire(args, as_json)
    root = state_root()
    if command == "outcomes":
        from .retention_notices import OutcomesLookupError, archived_outcomes
        import sqlite3
        try:
            result = archived_outcomes(root, args.session)
        except (OutcomesLookupError, OSError, ValueError, sqlite3.Error) as exc:
            return fail(Exit.OPERATIONAL, f"retention outcomes: {exc}")
        if as_json:
            emit(result)
        else:
            for outcome in result["outcomes"]:
                out(outcome["text"])
            if not result["outcomes"] and not result["errors"]:
                out(f"No retired unread job outcomes for session {args.session}.")
            for error in result["errors"]:
                out(f"{error['job_id']}: outcome unavailable: {error['error']}")
        return int(Exit.OPERATIONAL if result["errors"] else Exit.OK)
    if command in (None, "archives"):
        archives = rarch.list_archives(root)
        if as_json:
            emit({"archives": archives})
            return int(Exit.OK)
        total = sum(a.get("archived_bytes", 0) for a in archives if "error" not in a)
        freed = sum(rarch.accounting(a)["freed_bytes"] for a in archives if "error" not in a)
        added = sum(a.get("added_bytes", 0) for a in archives if "error" not in a)
        for a in archives:
            if "error" in a:
                out(f"{a['archive']}  {a['error']}")
                continue
            offload = a.get("offload")
            where = f"  {offload.get('describe') or offload.get('error')}" if offload else ""
            out(f"{a['archive']}  {a.get('created_at', '?')}  archived {a.get('archived_bytes', 0):,} B  "
                f"omitted {a.get('omitted_bytes', 0):,} B  regenerable {a.get('regenerable_bytes', 0):,} B  "
                f"added {a.get('added_bytes', 0):,} B  {a.get('worktree') or a.get('job_dir') or ''}{where}")
        out(f"{len(archives)} archives: {total:,} bytes kept in them; {freed:,} bytes deleted without a copy "
            f"(tracked files a remote holds, regenerable output); {added:,} bytes the archives added "
            "(bundles, manifests, rows, byte copies)")
        return int(Exit.OK)
    if command == "restore":
        try:
            if args.check:
                result = rarch.check_archive(root, args.archive)
                result.pop("manifest", None)
            else:
                result = rarch.restore(root, args.archive, to=args.to, repository=args.repository)
        except (rarch.RestoreError, OSError, ValueError) as exc:
            return fail(Exit.OPERATIONAL, f"retention restore: {exc}")
        if as_json:
            emit(result)
        else:
            out(json.dumps(result, indent=2, default=str))
        return int(Exit.OK) if result.get("ok", True) else int(Exit.OPERATIONAL)
    if command == "survey" and getattr(args, "sample", None):
        from .retention_survey import sample
        result = sample(root, args.sample)
        if as_json:
            emit(result)
        else:
            out(json.dumps({k: v for k, v in result.items() if k != "jobs"}, indent=2, default=str))
        return int(Exit.OK)
    if command == "survey":
        from .retention_survey import survey
        result = survey(root, sizes=not args.no_sizes, holders=not args.no_holders)
        if as_json:
            emit(result)
        else:
            brief = {k: v for k, v in result.items() if k not in ("candidates", "kept_detail")}
            out(json.dumps(brief, indent=2, default=str))
        return int(Exit.OK)
    if command == "offload":
        return _offload(root, args, as_json)
    if command == "recall":
        return _recall(root, args, as_json)
    return fail(Exit.INVALID_INPUT, f"retention: unknown verb {command}")


def _offload(root: Path, args: argparse.Namespace, as_json: bool) -> int:
    from . import retention_offload as rof
    from .cli import emit, fail, out
    if args.limit is not None and args.limit < 1:
        return fail(Exit.INVALID_INPUT, "retention offload: --limit must be at least 1")
    try:
        report = rof.offload(root, args.to, limit=args.limit, min_bytes=args.min_bytes,
                             keep_internal=args.keep_internal, dry_run=args.dry_run,
                             allow_unencrypted=args.allow_unencrypted)
    except OSError as exc:
        return fail(Exit.OPERATIONAL, f"retention offload: {exc}")
    failed = any(r.get("outcome") == "failed" for r in report["results"])
    code = Exit.REFUSED if report["refused"] else Exit.OPERATIONAL if failed else Exit.OK
    if as_json:
        emit(report)
        return int(code)
    t = report["target"]
    if "uuid" in t:
        encrypted = {True: "encrypted", False: "not encrypted", None: "encryption unknown"}[t.get("encrypted")]
        out(f"target {t['dir']} on volume {t['name']} ({t['uuid']}), {t['fstype']}, {encrypted}, "
            f"{t['free']:,} B free")
    for reason in report["refused"]:
        out(f"refused: {reason}")
    for skip in report["skipped"]:
        out(f"skip {skip['archive']}: {skip['reason']}")
    verb = "would offload" if report["dry_run"] else "batch"
    for item in report["batch"]:
        resume = f" (resuming: {item['resume']})" if item.get("resume") else ""
        out(f"{verb} {item['archive']}: {item['files']} files, {item['bytes']:,} B{resume}")
    for r in report["results"]:
        detail = r.get("error") or r.get("reason") or ""
        out(f"{r['archive']}: {r['outcome']}{': ' + detail if detail else ''}")
    if report["not_examined"]:
        out(f"{report['not_examined']} more archives not examined (--limit)")
    out(f"{len(report['batch'])} archives, {report['batch_bytes']:,} B"
        + (" (dry run: nothing written)" if report["dry_run"] else ""))
    return int(code)


def _recall(root: Path, args: argparse.Namespace, as_json: bool) -> int:
    from . import retention_offload as rof
    from .cli import emit, fail, out
    if (args.archive is None) == (args.all_on is None):
        return fail(Exit.INVALID_INPUT, "retention recall: name one archive, or --all-on DIR")
    try:
        report = rof.recall(root, args.archive, all_on=args.all_on, drop_external=args.drop_external)
    except (rof.Failed, OSError, ValueError) as exc:
        return fail(Exit.OPERATIONAL, f"retention recall: {exc}")
    failed = any(r.get("outcome") == "failed" for r in report["results"])
    if as_json:
        emit(report)
    else:
        for skip in report["skipped"]:
            out(f"skip {skip['archive']}: {skip['reason']}")
        for r in report["results"]:
            detail = r.get("error") or r.get("reason") or r.get("external") or ""
            out(f"{r['archive']}: {r['outcome']}{': ' + detail if detail else ''}")
    return int(Exit.OPERATIONAL if failed else Exit.OK)


def _delete(args: argparse.Namespace, as_json: bool) -> int:
    """`retention delete` (C-8.7): check the request here, as the daemon will,
    send it, and by default follow it: one JSON line per job as it finishes,
    then one summary line."""
    from . import protocol
    from .cli import RESTART_DAEMON, _client, _daemon_down, _daemon_error, _protocol_failure, emit, fail, note, out
    from .client import DaemonError, DaemonUnavailable
    from .retention_delete import RequestError, read_request
    action = args.delete_action
    payload: dict = {"action": action}
    if action in ("dry-run", "apply"):
        if args.request is None:
            return fail(Exit.INVALID_INPUT, f"retention delete: --{action} needs --request FILE")
        if args.limit is not None and action != "apply":
            return fail(Exit.INVALID_INPUT, "retention delete: --limit goes with --apply")
        if args.limit is not None and args.limit < 1:
            return fail(Exit.INVALID_INPUT, "retention delete: --limit must be a positive integer")
        try:
            request = read_request(args.request)
        except RequestError as exc:
            return fail(Exit.INVALID_INPUT, f"retention delete: {exc}")
        payload.update(request=request.as_json(), limit=args.limit)
    elif args.request is not None or args.limit is not None or args.detach:
        return fail(Exit.INVALID_INPUT, f"retention delete: --{action} takes no --request, --limit or --detach")
    client = _client(args)
    try:
        result = client.call("retention.delete", payload)
        if action in ("status", "stop") or args.detach:
            if as_json:
                emit(result)
            else:
                out(json.dumps(result, indent=2, sort_keys=True))
            return int(Exit.OK)
        key = "dry_run" if action == "dry-run" else "apply"
        run = result.get("run")
        shown: set[str] = set()
        while True:
            record = client.call("retention.delete", {"action": "status"}).get(key) or {}
            for line in record.get("results") or ():
                if line.get("run") == run and line.get("job_id") not in shown:
                    shown.add(line.get("job_id"))
                    out(json.dumps(line, sort_keys=True))
            if record.get("status") not in ("running", "stopping"):
                break
            time.sleep(DELETE_POLL_S)
        out(json.dumps({"summary": record.get("totals"), "mode": record.get("mode"), "run": record.get("run"),
                        "status": record.get("status"), "error": record.get("error")}, sort_keys=True))
        return int(Exit.OK) if record.get("status") in ("done", "done-limit", "stopped") else int(Exit.OPERATIONAL)
    except KeyboardInterrupt:
        note("retention delete: the request keeps running in the daemon; read it with --status, end it with --stop")
        return int(Exit.CANCELLED)
    except DaemonUnavailable as exc:
        return _daemon_down(exc)
    except DaemonError as exc:
        if protocol.UNKNOWN_OP in str(exc):
            return fail(Exit.DAEMON_UNAVAILABLE, "the daemon has no retention delete path; it is older than this CLI",
                        RESTART_DAEMON)
        return _daemon_error(exc)
    except protocol.ProtocolError as exc:
        return _protocol_failure(exc)


def _retire_line(row: dict) -> str:
    outcome = row["outcome"]
    words = {"requested": "requested", "already-requested": f"already requested at {row.get('requested_at')}",
             "withdrawn": "request withdrawn", "not-requested": "no request stands",
             "not-finished": f"not finished ({row.get('state')}): nothing recorded",
             "retired": f"retired at {row.get('retired_at')}" + (f" (archive {row['archive']})"
                                                                 if row.get("archive") else ""),
             "unknown": "unknown job"}.get(outcome, outcome)
    held = []
    if row.get("retiring"):
        held.append("retiring now: retention has it in flight")
    if row.get("kept"):
        held.append(f"kept while pinned: {row['kept']}")
    if deferred := row.get("deferred"):
        held.append(f"deferred {deferred['for_s']} s more: {deferred['reason']}")
    if row.get("pins_unread"):
        held.append(f"pins not read ({row['pins_unread']}); a pass reads them")
    return "; ".join([f"{row['job_id']}  {words}", *held])


def _retire(args: argparse.Namespace, as_json: bool) -> int:
    """`retention retire` sends the request to the daemon that writes the store."""
    from . import protocol
    from .cli import (RESTART_DAEMON, START_DAEMON, _client, _daemon_error, _protocol_failure,
                      emit, fail, note, out, session_id)
    from .client import DaemonError, DaemonUnavailable, OutcomeUnknown
    ids = list(dict.fromkeys(args.ids))
    if len(ids) > protocol.RETIRE_MAX_JOBS:
        return fail(Exit.INVALID_INPUT, f"retention retire: at most {protocol.RETIRE_MAX_JOBS} jobs a request")
    if args.reason is not None and len(args.reason) > protocol.RETIRE_REASON_MAX:
        return fail(Exit.INVALID_INPUT,
                    f"retention retire: --reason holds at most {protocol.RETIRE_REASON_MAX} characters")
    request = {"job_ids": ids, "withdraw": args.withdraw, "dry_run": args.dry_run,
               "reason": args.reason, "session_id": session_id()}
    try:
        result = _client(args).call_settled("retention.retire", request)
    except DaemonUnavailable as exc:
        return fail(Exit.DAEMON_UNAVAILABLE, f"retention retire: only the daemon records a request ({exc})",
                    getattr(exc, "fix", None) or START_DAEMON)
    except OutcomeUnknown as exc:
        if as_json:
            emit({"jobs": None, "outcome": "unknown", "error": str(exc)})
        return fail(Exit.OPERATIONAL, f"retention retire: no answer says whether the request was recorded "
                                      f"({'; then '.join(exc.reasons)})",
                    "run the same command again, which is safe: it records nothing twice")
    except DaemonError as exc:
        if protocol.UNKNOWN_OP in str(exc):
            return fail(Exit.DAEMON_UNAVAILABLE, "retention retire: this daemon predates retire requests (C-8.6); "
                                                 "it is older than this CLI", RESTART_DAEMON)
        return _daemon_error(exc)
    except protocol.ProtocolError as exc:
        return _protocol_failure(exc)
    rows = result.get("jobs") or []
    if as_json:
        emit(result)
    else:
        for row in rows:
            out(_retire_line(row))
        if result.get("dry_run"):
            note("retention retire: dry run: nothing was recorded")
        elif result.get("recorded") and not result.get("withdraw"):
            note("retention retire: retention considers requested jobs on its next pass. "
                 "Run again with --dry-run to follow them")
        if (result.get("retention") or {}).get("dormant"):
            note("retention retire: retention is dormant (SUBFLEET_RETENTION_DORMANT=1): no pass acts on a "
                 "request until the daemon runs without it")
    return int(Exit.OK) if all(row.get("outcome") in SETTLED for row in rows) else int(Exit.REFUSED)
