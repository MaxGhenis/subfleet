"""Synthetic runs --json records. No state root, daemon or provider."""

import io
import json
import sys
from unittest import TestCase
from unittest.mock import patch

from tools.run_flow import main, summarize

END = "2026-01-02T00:00:00Z"
BEGIN = "2026-01-01T00:00:00Z"


def row(number, **changes):
    job = dict(job_id=f"nonexistent-{number}", kind="dispatch", task="build", state="queued",
               created_at=BEGIN, started_at=None, finished_at=None, accepted_attempt_id=None)
    return json.dumps({**job, **changes})


class RunFlowTests(TestCase):
    def cli(self, *args, data=b""):
        stdin = io.TextIOWrapper(io.BytesIO(data), encoding="utf-8")
        stdout, stderr = io.StringIO(), io.StringIO()
        with stdin, patch.multiple(sys, argv=["run_flow.py", *args], stdin=stdin, stdout=stdout, stderr=stderr):
            try:
                main()
            except SystemExit as exc:
                code = exc.code
            else:
                code = 0
        return code, stdout.getvalue(), stderr.getvalue()

    def test_help_includes_the_full_export_and_capture_time(self):
        code, out, err = self.cli("--help")
        self.assertEqual((code, err), (0, ""))
        self.assertIn("subfleet runs --json --last 0 --include-turns > snapshot.jsonl", out)
        self.assertIn("date -u", out)
        self.assertIn("--as-of", out)

    def test_cli_accepts_a_full_export_row_and_ignores_unrelated_fields(self):
        """C-17.5, C-26.12 synthetic public dispatch row from an unfiltered listing."""
        job = row(
            1, request_id="nonexistent-request", payload_digest="0" * 64, batch={"label": "nonexistent-batch"},
            wait_reason=None, next_check_at=None, tier="standard", pinned_model=None, pinned_lane=None,
            unmeasured_reserve_reason=None, workdir="/nonexistent", workdir_head=None, worktree=None,
            push_branch=None, push_remote=None, push_default_branch=None, push_sha=None, push_error=None,
            prompt_path="/nonexistent/prompt", out_path=None, needs_shell=False, provider_qos="utility",
            sandbox="read-only", exclusions="[]", allow_desktop=0, in_place=0, independent=0,
            isolated_review=0, review_root=None, round_lease=None, mcp_servers="[]", parent_job_id=None,
            caller_session=None, caller_family=None, allow_same_family=False, caller_pid=None,
            review_subject=None, review_round=None, name=None, policy_hash=None, max_attempts=3,
            max_wall_s=21600, max_tokens_observed=None, rc=None, export_error=None, cancel_requested_at=None,
            started_at="2026-01-01T00:00:10Z", state="running", review=None,
        )
        code, out, err = self.cli("--as-of", END, data=(job + "\n").encode())
        self.assertEqual((code, err), (0, ""))
        self.assertNotIn("nonexistent", out)
        report = json.loads(out)
        self.assertEqual(report["as_of"], "2026-01-02T00:00:00+00:00")
        group = report["groups"]["other"]
        self.assertEqual(group["first_reserved_24h"], 1)
        self.assertEqual(group["wait_p50_s"], 10)

    def test_queued_retry_counts_the_first_reservation_once_and_no_finish(self):
        job = row(1, started_at="2026-01-01T00:00:10Z", attempt_id="nonexistent-1/a2",
                  attempt_seq=2, attempt_state="failed", attempt_rc=1)
        group = summarize([job], END)["groups"]["other"]
        self.assertEqual(group["first_reserved_24h"], 1)
        self.assertEqual(group["queued_or_waiting_after_reservation"], 1)
        self.assertEqual(group["awaiting_first_reservation"], 0)
        self.assertEqual(group["finished_24h"], {})

    def test_cli_errors_name_the_problem_without_echoing_input(self):
        future = "2026-01-02T00:00:01Z"
        for when, bad, message in (
            ("nonexistent-time", b"", "invalid --as-of"),
            ("2026-01-02T00:00:00", b"", "invalid --as-of"),
            (END, b"nonexistent-\xff", "invalid snapshot encoding"),
            (END, b"nonexistent-json", "invalid or duplicate job at line 2"),
            (END, row(2, created_at=future).encode(), "row later than --as-of at line 2"),
            (END, row(2, started_at=future, state="running").encode(), "row later than --as-of at line 2"),
            (END, row(2, finished_at=future, state="lost").encode(), "row later than --as-of at line 2"),
        ):
            with self.subTest(when=when, bad=bad):
                code, out, err = self.cli("--as-of", when, data=(row(1) + "\n").encode() + bad)
                self.assertEqual((code, out), (2, ""))
                self.assertIn(message, err)
                self.assertNotIn("nonexistent", err)

    def test_p95_is_the_nineteenth_of_twenty_waits(self):
        rows = [row(n, state="running", started_at=f"2026-01-01T00:00:{n:02}Z") for n in range(20, 0, -1)]
        group = summarize(rows, END)["groups"]["other"]
        self.assertEqual((group["wait_p50_s"], group["wait_p95_s"]), (10, 19))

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

    def test_turns_gate_reviews_and_review_tasks_have_distinct_outcomes(self):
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

    def test_terminal_states_acceptance_and_review_task_are_independent(self):
        finished = dict(started_at=BEGIN, finished_at=END)
        rows = [row(1, **finished, state="failed"), row(2, **finished, state="lost"),
                row(3, **finished, state="succeeded"),
                row(4, **finished, state="succeeded", kind="review", task=None,
                    accepted_attempt_id="nonexistent-4/a1", review={"valid": True, "consistent": True}),
                row(5, **finished, state="succeeded", task="review",
                    accepted_attempt_id="nonexistent-5/a1", review=None)]
        groups = summarize(rows, END)["groups"]
        self.assertEqual(groups["other"]["finished_24h"], {"failed": 1, "lost": 1, "succeeded": 2})
        self.assertEqual(groups["other"]["accepted_24h"], 1)
        self.assertEqual(groups["review"]["accepted_24h"], 1)
        for name in ("review", "other"):
            self.assertEqual(groups[name]["accepted_format_consistent_reviews_24h"], 0)

    def test_invalid_snapshot_is_rejected_without_echoing_input(self):
        """C-17.4 refuse torn, repeated and inconsistent rows without printing job fields."""
        for bad in ("private text", "\n", "[]", "1", row(1), row(2, job_id=None), row(2, kind=3),
                    row(2, state="lost"), row(2, state="running"), row(2, finished_at=END),
                    row(2, started_at="2025-12-01T00:00:00Z"), row(2, created_at="2026-01-01")):
            with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, "^invalid or duplicate job at line 2$"):
                summarize([row(1), bad], END)
        with self.assertRaises(ValueError):
            summarize([], "2026-01-02")
