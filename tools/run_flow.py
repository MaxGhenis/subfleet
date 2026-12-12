"""Measure retained jobs in one existing runs --json export, one object per line.

    python tools/run_flow.py --as-of 2026-01-02T00:00:00Z < snapshot.jsonl

Give the snapshot time with an offset. Each 24 h count uses its own event
time in (as_of - 24 h, as_of]. Jobs started_at is first reservation, even
when a provider never launched. Waits use nearest-rank percentiles for first
reservations in the window. Pending ages include older jobs still waiting.

A listing can be filtered, truncated (default 20), omit turns (include them
with --include-turns), or lose retired jobs even with --last 0. Use a single
unfiltered export. Counts describe only its rows. An accepted job need not
be a delivered turn, approved review, published change or completed project.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Iterable

TERMINAL = ("succeeded", "failed", "cancelled", "lost")
ACTIVE = ("running", "queued", "waiting")


def instant(value: str) -> datetime:
    stamp = datetime.fromisoformat(value)
    if stamp.tzinfo is None:
        raise ValueError("timestamp needs an offset")
    return stamp.astimezone(timezone.utc)


@dataclass
class Group:
    retained: int = 0
    submitted: int = 0
    accepted: int = 0
    valid_reviews: int = 0
    finished: Counter = field(default_factory=Counter)
    waits: list[float] = field(default_factory=list)
    pending: list[float] = field(default_factory=list)
    waiting_again: int = 0

    def record(self, row: dict, since: datetime, end: datetime) -> None:
        state = row["state"]
        created = instant(row["created_at"])
        start = instant(row["started_at"]) if row["started_at"] is not None else None
        finish = instant(row["finished_at"]) if row["finished_at"] is not None else None
        if state not in TERMINAL + ACTIVE or (state in TERMINAL) != (finish is not None):
            raise ValueError("inconsistent state")
        if state == "running" and not start:
            raise ValueError("missing reservation")
        if not created <= (start or created) <= (finish or end) <= end:
            raise ValueError("inconsistent clocks")

        self.retained += 1
        self.submitted += created > since
        if start and start > since:
            self.waits.append((start - created).total_seconds())
        if not finish:
            if not start:
                self.pending.append((end - created).total_seconds())
            elif state in ("queued", "waiting"):
                self.waiting_again += 1
        elif finish > since:
            self.finished[state] += 1
            if state == "succeeded" and row["accepted_attempt_id"]:
                self.accepted += 1
                review = row.get("review")
                if row["task"] == "review" and isinstance(review, dict):
                    self.valid_reviews += review.get("valid") is True and review.get("consistent") is True

    def report(self) -> dict:
        waits = sorted(self.waits)
        n = len(waits)
        return {
            "retained": self.retained,
            "submitted_24h": self.submitted,
            "first_reserved_24h": n,
            "wait_p50_s": waits[(n - 1) // 2] if n else None,
            "wait_p95_s": waits[(95 * n - 1) // 100] if n else None,
            "awaiting_first_reservation": len(self.pending),
            "oldest_unreserved_s": max(self.pending, default=None),
            "queued_or_waiting_after_reservation": self.waiting_again,
            "finished_24h": dict(self.finished),
            "accepted_24h": self.accepted,
            "accepted_format_consistent_reviews_24h": self.valid_reviews,
        }


def summarize(lines: Iterable[str], as_of: str) -> dict:
    end = instant(as_of)
    since = end - timedelta(days=1)
    groups = {key: Group() for key in ("turn", "gate-review", "review", "other")}
    seen = set()
    for number, line in enumerate(lines, 1):
        try:
            row = json.loads(line)
            job_id, kind, task = row["job_id"], row["kind"], row["task"]
            if not isinstance(job_id, str) or not job_id or job_id in seen:
                raise ValueError("missing or duplicate job")
            if not isinstance(kind, str) or not kind or (task is not None and not isinstance(task, str)):
                raise ValueError("invalid job type")
            seen.add(job_id)
            group = kind if kind in ("turn", "gate-review") else "review" if task == "review" else "other"
            groups[group].record(row, since, end)
        except (ValueError, TypeError, KeyError, OverflowError, RecursionError):
            raise ValueError(f"invalid or duplicate job at line {number}") from None
    return {"coverage": "input rows only, subject to filtering and retirement",
            "since_exclusive": since.isoformat(), "as_of": end.isoformat(),
            "groups": {name: group.report() for name, group in groups.items()}}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--as-of", required=True)
    args = parser.parse_args()
    try:
        report = summarize(sys.stdin, args.as_of)
    except (ValueError, OverflowError) as exc:
        message = str(exc)
        parser.error(message if message.startswith("invalid or duplicate job at line ") else "invalid snapshot time or encoding")
    print(json.dumps(report, sort_keys=True))


if __name__ == "__main__":
    main()
