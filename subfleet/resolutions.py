"""C-5.7: an operator's quarantine resolution is recorded before it is answered.

`kill --confirm-dead|--force-release` commits a `quarantine.resolution_requested`
event for the quarantined attempt and only then answers "resolution requested";
the daemon performs the request on a worker. A request stays pending until a
`quarantine.resolution_handled` event covers it: `handled_through` is the newest
request the worker read before it acted, so a request asked while a resolution
was running is not covered by it. A stop, a crash, or a worker that raised
between the answer and the resolution therefore leaves the request pending, for
the next pass or the next daemon, and nothing an operator was told was requested
is lost (until 2026-09-27 the request lived only as a queued future, which a
stop cancelled).

These functions read one job's resolution events. The daemon acts on them and
answers `show` from them; the offline reader shows the same (C-17.5), so an
operator can see a request a stopped daemon has not yet performed.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

REQUESTED = "quarantine.resolution_requested"
HANDLED = "quarantine.resolution_handled"
KINDS = (REQUESTED, HANDLED)

CONFIRM_DEAD = "confirm-dead"
FORCE_RELEASE = "force-release"

#: One job's resolution events, oldest first (served by the `events_job` index).
JOB_EVENTS = ("SELECT event_id, ts, kind, attempt_id, data_json FROM events "
              "WHERE job_id=? AND kind IN (?,?) ORDER BY event_id")

#: What `kill` said to an operator whose request found a pending --force-release.
ABSORBED = "a --force-release asked earlier is pending, and this --confirm-dead does not replace it"


@dataclass(frozen=True)
class Request:
    """One recorded request: the event that holds it, when, what, and the note."""

    event_id: int
    at: str | None
    mode: str
    operator_note: str | None

    def to_dict(self) -> dict[str, Any]:
        return {"event_id": self.event_id, "at": self.at, "mode": self.mode,
                "operator_note": self.operator_note}


def _data(row: Mapping[str, Any]) -> dict[str, Any]:
    try:
        data = json.loads(row["data_json"])
    except (TypeError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _request(row: Mapping[str, Any]) -> Request | None:
    data = _data(row)
    if "mode" not in data:
        return None                     # not one this module wrote
    note = data.get("operator_note")
    # Only an explicit force-release overrides a census; anything else is the
    # safe resolution, which releases only on verified empty (C-5.7).
    return Request(int(row["event_id"]), row.get("ts"),
                   FORCE_RELEASE if data["mode"] == FORCE_RELEASE else CONFIRM_DEAD,
                   note if isinstance(note, str) else None)


def _covered_through(row: Mapping[str, Any]) -> int:
    through = _data(row).get("handled_through")
    if isinstance(through, int) and not isinstance(through, bool):
        return through
    return int(row["event_id"])         # malformed: covers what was recorded before it


def pending(rows: Iterable[Mapping[str, Any]]) -> list[Request]:
    """The requests no handled event covers, oldest first.

    `rows` are one attempt's events of `KINDS`, in any order. Pending means
    something only while the attempt is quarantined: a request left behind by an
    attempt released another way has nothing to act on.
    """
    requests: list[Request] = []
    through = 0
    for row in sorted(rows, key=lambda r: int(r["event_id"])):
        if row["kind"] == REQUESTED:
            request = _request(row)
            if request is not None:
                requests.append(request)
        elif row["kind"] == HANDLED:
            through = max(through, _covered_through(row))
    return [request for request in requests if request.event_id > through]


def merge(requests: Sequence[Request]) -> dict[str, Any]:
    """What a batch of pending requests asks for, acted on as one resolution.

    `--force-release`, once asked, is never replaced by a later `--confirm-dead`:
    an override an operator was told had been accepted is not quietly
    downgraded. The note is the newest one given with a request of the mode that
    is acted on; every request and its note is kept in the handled event.
    """
    force = any(request.mode == FORCE_RELEASE for request in requests)
    mode = FORCE_RELEASE if force else CONFIRM_DEAD
    note = next((request.operator_note for request in reversed(requests)
                 if request.mode == mode and request.operator_note is not None), None)
    return {"mode": mode, "force_release": force, "operator_note": note}


def view(attempts: Sequence[Mapping[str, Any]],
         rows: Iterable[Mapping[str, Any]]) -> dict[str, Any] | None:
    """C-5.7: what `show` says about a job's resolution requests, or None.

    Reported for the newest attempt that has any: `pending` (requests not yet
    performed, only while it is still quarantined, with the `mode` they add up
    to) and `last` (what the newest handled event recorded).
    """
    by_attempt: dict[str, list[Mapping[str, Any]]] = {}
    for row in rows:
        by_attempt.setdefault(row["attempt_id"], []).append(row)
    for attempt in sorted(attempts, key=lambda a: a.get("seq") or 0, reverse=True):
        own = by_attempt.get(attempt["attempt_id"])
        if not own:
            continue
        waiting = pending(own) if attempt.get("state") == "quarantined" else []
        handled = [row for row in own if row["kind"] == HANDLED]
        last = None
        if handled:
            newest = max(handled, key=lambda r: int(r["event_id"]))
            data = _data(newest)
            last = {"at": newest.get("ts"), "mode": data.get("mode"), "outcome": data.get("outcome"),
                    "requests": len(data.get("requests") or [])}
        return {"attempt_id": attempt["attempt_id"],
                "pending": [request.to_dict() for request in waiting],
                "mode": merge(waiting)["mode"] if waiting else None,
                "last": last}
    return None
