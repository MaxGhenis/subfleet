"""Native operator commands over the daemon's existing maintenance components.

Read commands never run a provider. Maintenance is queued on the timer workers,
which retain their lane leases, cadence, action history, and shutdown ownership.
One command is neither: `reset-use-now` (`reset codex <lane> --use-now`,
C-23.16 (g)) runs on the request's thread, reads usage and the credit list from
the provider even as a dry run, and spends at most one credit.
"""
from __future__ import annotations

import argparse
import json
import math
import re
import shlex
import time
from datetime import datetime, timedelta, timezone

from . import protocol, render
from .client import DaemonError, DaemonUnavailable, RequestTimeout, ResponseLost
from .contracts import Exit
from .offline import Offline, OfflineUnavailable
from .status_json import closure_row


def error_report(query, hours: float, *, now=None) -> dict:
    if isinstance(hours, bool) or not isinstance(hours, (int, float)) or not math.isfinite(hours) or hours <= 0:
        raise protocol.ProtocolError('errors: --hours must be a finite positive number', reason='errors-hours')
    now = now or datetime.now(timezone.utc)
    try:
        since = (now - timedelta(hours=hours)).isoformat(timespec='seconds').replace('+00:00', 'Z')
    except OverflowError:
        raise protocol.ProtocolError('errors: --hours is outside the supported date range',
                                     reason='errors-hours-range') from None
    attempts = query("SELECT attempt_id,job_id,lane_id,state,outcome_class,outcome_detail,rc,finished_at "
                     "FROM attempts WHERE COALESCE(finished_at,started_at,reserved_at)>=? "
                     "AND (state IN ('failed','lost','quarantined') OR outcome_class IN ('limited','auth-dead')) "
                     "ORDER BY COALESCE(finished_at,started_at,reserved_at) DESC", (since,))
    # D-STATUS-SRC1 (review r2 of #263, P3-2): with `kind` and `note`, and a hold's
    # stored source withheld, as `daemon.status` shows closure rows.
    closures = [closure_row(row) for row in query(
        "SELECT lane_id,scope,reason,until_at,clock_source,source_event,created_at,released_at "
        "FROM closures WHERE created_at>=? ORDER BY created_at DESC", (since,))]
    probes = []
    for row in query("SELECT lane_id,ts,data_json FROM events WHERE kind='timer.verdict' AND ts>=? "
                     "AND data_json!='{}' ORDER BY event_id DESC", (since,)):
        data = json.loads(row['data_json'])
        status = data.get('probe_status') or data.get('status') or data.get('verdict')
        if status and status not in ('ok', 'admission-observed'):
            probes.append({'lane_id': row['lane_id'], 'observed_at': row['ts'], 'status': status,
                           **{key: data[key] for key in ('error_type', 'retry_after_until') if key in data}})
    return {'since': since, 'hours': hours, 'attempts': attempts, 'closures': closures, 'probes': probes}


def brief(view: dict) -> str:
    """The morning-brief section, using evidence labels instead of quota guesses."""
    lines = ['## AI capacity', '', f"Snapshot: {view.get('now', 'cached store')}" +
             ('; daemon offline, current availability unverified.' if view.get('offline') else '.')]
    readings = view.get('readings', ())
    for provider in ('codex', 'claude'):
        lanes = [row for row in view.get('lanes', ()) if row['provider'] == provider]
        count = sum(bool(row.get('dispatchable')) for row in lanes)
        availability = 'availability unverified' if view.get('offline') else f'{count}/{len(lanes)} lanes dispatchable'
        lines.append(f'- {provider}: {availability}.')
        for lane in lanes:
            evidence = lane.get('readings', [row for row in readings if row['lane_id'] == lane['lane_id']])
            windows = [row for row in evidence if row.get('scope') == 'account' and
                       row.get('window') in ('five_hour', 'seven_day')]
            text = '; '.join(render.reading_text(row) for row in windows) or 'usage unknown'
            conditions = []
            if not lane.get('enabled', True):
                conditions.append('disabled')
            if lane.get('desktop'):
                conditions.append('desktop')
            if lane.get('owner') != 'v2':
                conditions.append('owner ' + str(lane.get('owner', 'unknown')))
            if lane.get('identity_status') in ('mismatch', 'unverified'):
                conditions.append('identity ' + lane['identity_status'])
            closures = lane.get('closures', [row for row in view.get('closures', ()) if row['lane_id'] == lane['lane_id']])
            conditions.extend(render.closure_text(row, home=render.lane_home(lane)) for row in closures)
            lines.append(f"  - {lane['lane_id']}: {text}" + ('; ' + '; '.join(conditions) if conditions else ''))
    return '\n'.join(lines)


def _target(service, target: str | None, provider='codex'):
    from .scheduler import resolve_lane
    if target is None or target == 'all':
        return None
    if not isinstance(target, str) or not target.strip():
        raise protocol.ProtocolError('name a lane or all', reason='operations-target')
    value = f'{provider}-{target}' if target.isdigit() else target
    row = resolve_lane(service.store.query('SELECT * FROM lanes'), value)
    if row is None or row['provider'] != provider:
        raise protocol.ProtocolError(f'unknown {provider} lane {target!r}', fix='subfleet lanes list',
                                     reason='unknown-provider-lane',
                                     details={'provider': provider, 'lane_id': value})
    return row


def dispatch(service, args: protocol.OperationsArgs) -> dict:
    if not isinstance(args.dry_run, bool):
        raise protocol.ProtocolError('dry_run must be a boolean', reason='operations-dry-run')
    if args.max_left is not None and _percent(args.max_left) is None:
        raise protocol.ProtocolError('max_left must be a percentage from 0 to 100', reason='operations-max-left')
    if args.max_left is not None and args.command != 'reset-use-now':
        raise protocol.ProtocolError('max_left belongs to reset codex --use-now',
                                     reason='operations-max-left-command')
    if args.start_by is not None and (args.command != 'reset-use-now' or isinstance(args.start_by, bool) or not
                                      (isinstance(args.start_by, (int, float)) and 0 <= args.start_by < 1e11)):
        raise protocol.ProtocolError("start_by is reset-use-now's start limit, in epoch seconds",
                                     reason='operations-start-by')
    if args.command == 'errors':
        return error_report(service.store.query, args.hours)
    if args.command == 'canonical-model':
        from .policy import PolicyError, resolve_model
        target = args.target or ''
        match = re.fullmatch(r'([^\[\]]+)(\[[^\[\]]+\])?', target.strip())
        if not match:
            raise protocol.ProtocolError('canonical-model: name a model', reason='canonical-model')
        base, suffix = match.groups()
        try:
            short = resolve_model(service.policy, base.lower(), note=False)
        except PolicyError:
            return {'model': target.strip()}  # Preserve unknown provider IDs, as v1 did.
        return {'model': service.policy['models'][short]['id'] + (suffix or '')}
    if args.command == 'login':
        if args.target in ('app', 'desktop'):
            raise protocol.ProtocolError('desktop login is never a Subfleet lane operation', Exit.REFUSED,
                                         reason='desktop-login')
        lane = _target(service, args.target)
        if lane is None:
            raise protocol.ProtocolError('login codex: name one existing lane', reason='login-lane')
        if lane['desktop']:
            raise protocol.ProtocolError('desktop login is never a Subfleet lane operation', Exit.REFUSED,
                                         reason='desktop-login')
        if lane['owner'] != 'v2':
            raise protocol.ProtocolError('transfer this lane to v2 before re-enrollment', Exit.REFUSED,
                                         reason='login-owner')
        if lane['enabled']:
            raise protocol.ProtocolError('login requires a disabled lane; healthy bindings are not replaced', Exit.REFUSED,
                                         reason='login-enabled')
        if service.store.one("SELECT 1 FROM attempts WHERE lane_id=? AND state IN "
                             "('reserved','starting','running','finalizing','quarantined')", (lane['lane_id'],)) or service.store.one(
                "SELECT 1 FROM leases WHERE lease_key LIKE ?", (f"lane:{lane['lane_id']}:slot:%",)):
            raise protocol.ProtocolError('lane still has live work or an execution lease', Exit.REFUSED,
                                         reason='login-busy')
        home = shlex.quote(lane['home'] or lane['credential_ref'])
        return {'status': 'manual-login-required', 'lane_id': lane['lane_id'],
                'detail': 'Subfleet never performs provider login. In your terminal, authenticate this lane home, '
                          'then explicitly re-enroll its disabled binding.',
                'login_command': f'CODEX_HOME={home} codex login',
                'enroll_command': f'subfleet lanes enroll {home}'}
    if args.command == 'cards':
        # C-9.10: what the last read saw; `refresh` queues a read now. Neither
        # path can redeem a card or claim a credit.
        view = service.timers.cards_view()
        if args.target == 'refresh':
            return {**service.timers.request('claude_cards'), 'cards': view}
        if args.target is not None:
            raise protocol.ProtocolError("cards: the only target is 'refresh'", reason='cards-target')
        return {'status': 'ok', 'cards': view}
    if args.command not in ('brief', 'watch', 'keepalive', 'reset', 'reset-use-now'):
        # A daemon from before C-23.16 (g) answers `reset-use-now` here, having done nothing.
        raise protocol.ProtocolError('unknown operator command', reason='operations-command')
    # Display and preview never refresh credentials or call a provider.
    view = service._capacity_view(service._cached_desktop_identity())
    if args.command == 'brief':
        return {'text': brief(view), 'generated_at': view.get('now'), 'offline': False}
    if args.command == 'reset-use-now':
        # C-23.16 (g): one deliberate spend on the named lane's account, now, on
        # this request's thread; a dry run reads usage and credits, writes nothing.
        lane = _target(service, args.target)
        if lane is None:
            raise protocol.ProtocolError('reset codex --use-now: name one lane, not all', reason='use-now-target')
        row = next((row for row in view.get('lanes') or () if row.get('lane_id') == lane['lane_id']), None)
        return service.timers.use_now(lane['lane_id'], row=row, dry_run=args.dry_run, max_left_pct=args.max_left,
                                      start_by=args.start_by)
    if args.command == 'reset':
        lane = _target(service, args.target)
        lane_id = lane['lane_id'] if lane else None
        if args.dry_run:
            # C-23.16: a preview judges the same waiting demand the spend would,
            # for the timer and for a named lane alike, and writes nothing.
            return service.timers.actions.evaluate(view, now=service.timers.now(),
                                                   target_lane_id=lane_id, dry_run=True,
                                                   demand=lambda: service.timers.current_demand(record=False))
        return service.timers.request('reset_credits', target=lane_id)
    if args.dry_run:
        if args.command == 'watch':
            from .alerts import evaluate_conditions
            view['claude_cards'] = service.timers.cards_view()      # C-9.10: the next cycle raises these too
            return {'status': 'preview', 'dry_run': True, 'cached': True,
                    'conditions': evaluate_conditions(view, now=service.timers.now()),
                    'detail': 'Cached conditions only; no probes, alerts, or reset actions were run.'}
        candidates = []
        for lane in service.store.list_lanes():
            if lane.provider != 'claude':
                continue
            recent = service.timers.latest_request(lane.lane_id)
            open_now = recent and (service.timers.now() - recent).total_seconds() < 18000
            busy = service.store.one("SELECT holder FROM leases WHERE lease_key LIKE ?", (f'lane:{lane.lane_id}:slot:%',))
            state = ('skipped-unavailable' if lane.owner != 'v2' or not lane.enabled or lane.desktop else
                     'skipped-busy' if busy else 'skipped-open' if open_now else 'would-check')
            candidates.append({'lane_id': lane.lane_id, 'status': state})
        return {'status': 'preview', 'dry_run': True, 'results': candidates,
                'detail': 'Execution rechecks lane ownership, closures, and the last provider request.'}
    return service.timers.request('probe' if args.command == 'watch' else 'keepalive')


def _percent(value) -> float | None:
    """A finite percentage from 0 to 100, or None: never an error, whatever JSON sent."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        number = float(value)
    except OverflowError:
        return None
    return number if math.isfinite(number) and 0 <= number <= 100 else None


#: C-23.16 (g): `--use-now` outcomes that are not a refusal: 0 for these two,
#: 1 (operational) for the ones below, 7 (refused) for every gate's refusal.
USE_NOW_DONE = frozenset({'confirmed', 'would-spend'})
USE_NOW_OPERATIONAL = frozenset({'unknown', 'failed', 'result-discarded', 'claim-lost', 'cancelled', 'stopping',
                                 'recovering', 'usage-unread', 'list-failed', 'evaluation-running',
                                 'provider-call-running', 'request-expired'})
#: The client's wait for the daemon's answer. The daemon starts the command
#: within `USE_NOW_START_S` of its being sent or not at all, and begins no
#: provider call more than 60 s after that (a usage read, a credit list and a
#: consume, each waited on for at most 15 s).
USE_NOW_TIMEOUT_S = 120.0
USE_NOW_START_S = 30.0
#: What the operator is told when a spend's outcome is not known. No preview
#: settles it, so none is offered.
USE_NOW_LOST = ("Treat the credit as spent, and do not run this again for this account. Max looks, on the "
                "provider's usage page or in the terminal app's /usage, and only Max redeems there; both can show "
                "a reset late.")
#: What an older daemon answers a command it does not know, having done nothing.
UNKNOWN_COMMAND = 'unknown operator command'


def cmd(args) -> int:
    from . import cli
    command = args.operation
    use_now = bool(getattr(args, 'use_now', False))
    max_left = getattr(args, 'max_left', None)
    if use_now and (args.policy or not args.target or args.target == 'all'):
        return cli.fail(Exit.INVALID_INPUT, 'reset codex --use-now: name one lane (not all, not --policy)')
    if max_left is not None and not use_now:
        return cli.fail(Exit.INVALID_INPUT, 'reset codex: --max-left needs --use-now')
    if max_left is not None and not (math.isfinite(max_left) and 0 <= max_left <= 100):
        return cli.fail(Exit.INVALID_INPUT, 'reset codex: --max-left must be a percentage from 0 to 100')
    if command == 'reset' and bool(args.policy) == bool(args.target):
        return cli.fail(Exit.INVALID_INPUT, 'reset codex: provide a lane/all or --policy, not both')
    payload = {'command': 'reset-use-now' if use_now else command, 'dry_run': bool(getattr(args, 'dry_run', False))}
    if hasattr(args, 'hours'):
        payload['hours'] = args.hours
    if hasattr(args, 'target'):
        payload['target'] = args.target
    if max_left is not None:
        payload['max_left'] = max_left
    if use_now:
        payload['start_by'] = time.time() + USE_NOW_START_S
    spends = use_now and not payload['dry_run']

    def unknown(why, fix=None) -> int:
        """C-17.3: a spend whose outcome is not known. The command carries no request id."""
        cli.fail(Exit.OPERATIONAL, f'reset codex --use-now: the outcome is unknown: {why}', fix)
        cli.note(USE_NOW_LOST)
        return int(Exit.OPERATIONAL)
    try:
        client = cli._client(args, timeout=USE_NOW_TIMEOUT_S) if use_now else cli._client(args)
        result = client.call('operations', payload)
    except DaemonUnavailable as exc:
        if command not in ('brief', 'errors', 'cards') or command == 'cards' and payload.get('target'):
            return cli._daemon_down(exc)
        try:
            offline = Offline(cli._root(args))
            if command == 'cards':
                result = {'status': 'ok', 'cards': offline._cards_view(), 'offline': True}
            elif command == 'brief':
                result = {'text': brief(offline.status()), 'offline': True}
            else:
                with offline.reading() as conn:
                    result = error_report(lambda sql, params=(): [dict(r) for r in conn.execute(sql, params)], args.hours)
                result['offline'] = True
        except (OfflineUnavailable, protocol.ProtocolError) as error:
            return cli.fail(getattr(error, 'code', Exit.OPERATIONAL), str(error))
    except (ResponseLost, KeyboardInterrupt) as exc:
        if spends:              # it was sent, or may have been: the daemon may run it, and spend
            return unknown(str(exc) or 'interrupted', getattr(exc, 'fix', None))
        if isinstance(exc, KeyboardInterrupt):
            raise
        return cli.fail(exc.code, str(exc), getattr(exc, 'fix', None))
    except (DaemonError, protocol.ProtocolError) as exc:
        if use_now and isinstance(exc, DaemonError) and str(exc) == UNKNOWN_COMMAND:
            return cli.fail(Exit.OPERATIONAL, 'reset codex --use-now: the running daemon predates --use-now; '
                            'nothing was read or spent', 'Restart the daemon after installing this release.')
        # 1 is the daemon's answer to an exception anywhere in the command, after the
        # consume included. A `RequestTimeout` is 1 too, and was never sent.
        if spends and exc.code == Exit.OPERATIONAL and not isinstance(exc, RequestTimeout):
            return unknown('the daemon met an error; its log says more' if isinstance(exc, DaemonError) else str(exc),
                           exc.fix)
        return cli.fail(exc.code, str(exc), getattr(exc, 'fix', None))
    if getattr(args, 'json', False):
        cli.emit(result)
    elif command == 'cards':
        from . import render
        if result.get('status') not in ('ok', None):
            cli.note(f"cards: read {result['status']}" + (f" ({result['detail']})" if result.get('detail') else '')
                     + ('; run subfleet cards again in a few minutes' if result['status'] == 'scheduled' else ''))
        if result.get('offline'):
            cli.note('cards: offline — the last snapshot the daemon wrote')
        cli.out('\n'.join(render.card_lines(result.get('cards'))))
    elif command == 'brief':
        cli.out(result['text'])
    elif command == 'canonical-model':
        cli.out(result['model'])
    elif command == 'login':
        cli.out(result['detail'])
        cli.out(result['login_command'])
        cli.out(result['enroll_command'])
    elif command == 'errors':
        entries = result['attempts'] + result['closures'] + result['probes']
        for row in entries:
            cli.out(json.dumps(row, sort_keys=True))
        if not entries:
            cli.out(f"No recorded errors in the last {args.hours:g}h.")
    else:
        cli.emit(result)
    if use_now:
        status = result.get('status')
        if status in ('unknown', 'result-discarded'):
            return unknown(f'the daemon answered {status}')
        return int(Exit.OK if status in USE_NOW_DONE else Exit.OPERATIONAL if status in USE_NOW_OPERATIONAL
                   else Exit.REFUSED)
    return int(Exit.OPERATIONAL) if result.get('status') in ('stopping', 'recovering') else int(Exit.OK)


def cmd_uninstall_hooks(args) -> int:
    from . import cli, hooks
    report = hooks.plan(remove=True)
    if not report.get('ok'):
        return cli.fail(Exit.OPERATIONAL, report.get('error', 'cannot read hook settings'))
    cli.out(report['diff'])
    if args.dry_run:
        cli.note('Dry run: no hook settings were written.')
        return int(Exit.OK)
    result = hooks.apply(remove=True)
    if not result.get('ok'):
        return cli.fail(Exit.OPERATIONAL, result.get('error', 'cannot update hook settings'))
    cli.out('Removed Subfleet v2 hook entries.' if result['written'] else 'No Subfleet v2 hook entries installed.')
    return int(Exit.OK)


def add_verbs(sub) -> None:
    for name in ('errors', 'brief', 'watch', 'keepalive'):
        parser = sub.add_parser(name, help=f'native {name} from the v2 daemon')
        parser.set_defaults(handler=cmd, operation=name)
        parser.add_argument('--json', action='store_true')
        if name == 'errors':
            parser.add_argument('--hours', type=float, default=24)
        if name in ('watch', 'keepalive'):
            parser.add_argument('--dry-run', action='store_true')
        if name == 'keepalive':
            parser.add_argument('--family', choices=['claude'], default='claude')
    cards = sub.add_parser(
        'cards', help='Claude limit-reset cards and promotional credits, per account; never redeems or claims',
        description='Claude limit-reset cards and promotional credits, per account, as the last read found them '
                    '(C-9.10). Subfleet never redeems a card or claims a credit. A read is not free, though: '
                    '--refresh, like the daemon\'s timer, may spend one minimal Claude Code turn (a heal) on '
                    'each expired login that backs a lane, unless an operator hold covers one of its lanes, at '
                    'most once per claude_cards.heal_interval_min per login, so the CLI renews that login '
                    '(claude_cards.heal false turns heals off). Without --refresh it shows the last read and '
                    'spends nothing.')
    cards.set_defaults(handler=cmd, operation='cards')
    cards.add_argument('--refresh', dest='target', action='store_const', const='refresh',
                       help='read every login now instead of showing the last read; may spend a heal turn '
                            'on each expired login, as above')
    cards.add_argument('--json', action='store_true')
    reset = sub.add_parser('reset', help='request the daemon’s guarded gifted-credit evaluation')
    families = reset.add_subparsers(dest='reset_family', required=True)
    codex = families.add_parser(
        'codex', description='Without --use-now: queue the daemon\'s guarded evaluation (C-23.16 (a)-(f)), which '
                             'spends only for a waiting job and only while reset_credits.enabled is true. With '
                             '--use-now: spend one gifted credit on the named lane\'s account now (C-23.16 (g)), '
                             'if a fresh usage read shows weekly left at or below the floor (--max-left, else '
                             'reset_credits.headroom_floor_pct, else 15) or its soonest credit expires within 60 '
                             'minutes. The no-reset marker refuses both. Exit 0 spent (or would, with --dry-run), '
                             '7 refused by a gate, 1 an operational failure or an unknown outcome.')
    codex.set_defaults(handler=cmd, operation='reset')
    codex.add_argument('target', nargs='?')
    codex.add_argument('--policy', action='store_true')
    codex.add_argument('--dry-run', action='store_true',
                       help='with --use-now: read usage and list credits, spend and write nothing')
    codex.add_argument('--use-now', action='store_true',
                       help='spend one gifted credit on this lane\'s account now; never runs from the timer')
    codex.add_argument('--max-left', type=float, metavar='PCT',
                       help='with --use-now: the weekly percent left at or below which a credit may go')
    codex.add_argument('--json', action='store_true')
    login = sub.add_parser('login', help='show manual lane authentication and native re-enrollment commands')
    login.set_defaults(handler=cmd, operation='login')
    login.add_argument('family', choices=['codex'])
    login.add_argument('target')
    login.add_argument('--no-watch', action='store_true', help='accepted; v2 never launches a login watcher')
    login.add_argument('--no-open', action='store_true', help='accepted; v2 never opens provider login')
    login.add_argument('--json', action='store_true')
    canonical = sub.add_parser('_canonical-model', help=argparse.SUPPRESS)
    canonical.set_defaults(handler=cmd, operation='canonical-model')
    canonical.add_argument('target')
    uninstall = sub.add_parser('_hooks-uninstall', help=argparse.SUPPRESS)
    uninstall.set_defaults(handler=cmd_uninstall_hooks)
    uninstall.add_argument('--dry-run', action='store_true')
