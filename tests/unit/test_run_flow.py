"""Synthetic runs --json records. No state root, daemon or provider."""

import json
from unittest import TestCase

from tools.run_flow import summarize

END = "2026-01-02T00:00:00Z"
BEGIN = "2026-01-01T00:00:00Z"


def row(number, **changes):
    job = dict(job_id=f"nonexistent-{number}", kind="dispatch", task="build", state="queued",
               created_at=BEGIN, started_at=None, finished_at=None, accepted_attempt_id=None)
    return json.dumps({**job, **changes})


class RunFlowTests(TestCase):
    def test_pending_is_separate_from_first_reservations_and_retries(self):
        """C-4.1, C-6.3 first reservation is a job clock, independent of retries."""
        rows = [row(1, created_at="2025-12-31T23:59:00Z"),
                row(2, started_at="2026-01-01T00:01:00Z", state="waiting"),
                row(3, started_at="2026-01-01T00:00:10Z", state="running"),
                row(4, started_at="2026-01-01T00:00:12Z", state="running")]
        group = summarize(rows, END)["groups"]["other"]
        self.assertEqual(group["retained"], 4)
        self.assertEqual(group["first_reserved_24h"], 3)
        self.assertEqual(group["wait_p50_s"], 12)
        self.assertEqual(group["wait_p95_s"], 60)
        self.assertEqual(group["awaiting_first_reservation"], 1)
        self.assertEqual(group["oldest_unreserved_s"], 86460)
        self.assertEqual(group["queued_or_waiting_after_reservation"], 1)

    def test_each_clock_has_its_own_window(self):
        """C-1.7, C-4.3 equivalent offsets and adjacent days never count an event twice."""
        job = row(1, started_at=BEGIN, state="succeeded", finished_at="2026-01-01T19:00:00-05:00",
                  accepted_attempt_id="nonexistent-1/a1")
        group = summarize([job], END)["groups"]["other"]
        self.assertEqual(group["submitted_24h"], 0)
        self.assertEqual(group["first_reserved_24h"], 0)
        self.assertIsNone(group["wait_p95_s"])
        self.assertEqual(group["accepted_24h"], 1)
        self.assertEqual(summarize([job], "2026-01-03T00:00:00Z")["groups"]["other"]["finished_24h"], {})

    def test_turns_gate_peers_and_reviews_have_distinct_outcomes(self):
        """C-12.11, C-26.12 a successful job need not carry a usable review."""
        accepted = dict(started_at=BEGIN, state="succeeded", task="review", finished_at=END)
        rows = [row(1, **accepted, accepted_attempt_id="nonexistent-1/a1",
                    review={"valid": True, "consistent": True, "verdict": "request_changes"}),
                row(2, **accepted, accepted_attempt_id="nonexistent-2/a1",
                    review={"valid": True, "consistent": False}),
                row(3, **accepted, accepted_attempt_id="nonexistent-3/a1"),
                row(4, task=None, kind="gate-review", state="cancelled", finished_at=END),
                row(5, task=None, kind="turn", created_at=END)]
        report = summarize(rows, END)
        self.assertNotIn("nonexistent", json.dumps(report))
        groups = report["groups"]
        self.assertEqual(groups["review"]["accepted_24h"], 3)
        self.assertEqual(groups["review"]["accepted_format_consistent_reviews_24h"], 1)
        self.assertEqual(groups["turn"]["submitted_24h"], 1)
        self.assertEqual(groups["gate-review"]["finished_24h"], {"cancelled": 1})
        self.assertEqual(groups["gate-review"]["awaiting_first_reservation"], 0)
        self.assertEqual(groups["other"]["retained"], 0)

    def test_invalid_snapshot_is_rejected_without_echoing_input(self):
        """C-17.4 refuse torn, repeated and inconsistent rows without printing job fields."""
        for bad in ("private text", row(1), row(2, state="lost"), row(2, started_at="2025-12-01T00:00:00Z"),
                    row(2, created_at="2026-01-03T00:00:00Z"), row(2, created_at="2026-01-01")):
            with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, "^invalid or duplicate job at line 2$"):
                summarize([row(1), bad], END)
        with self.assertRaises(ValueError):
            summarize([], "2026-01-02")
