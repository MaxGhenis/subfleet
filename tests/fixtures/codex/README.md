# Codex fixture provenance

The corpus implements C-12.7. Discovery on 2026-09-05 used
`ls -t ~/chief-of-staff/state/subfleet/runs | head -150`, followed by individual
`meta.json` reads and individual reads of each selected run's `err.log`,
`raw.jsonl` (when present), and equivalent recorded output. No recursive state
search or provider command ran.

These v1 manifests use `family: "codex"`; none has the brief's `provider` key.
Twenty-nine selected runs identified Codex through `family`. All completed
selected runs had rc 0, and none had a `raw.jsonl`. Error phrases found in some
successful runs were quotations from reviewed source and documentation. Those
quotations were not treated as observed provider failures.

| Case | Provenance |
| --- | --- |
| `success` | Real redacted output from `20260905-111854-fix-06-lane-g-r2`; JSONL envelope normalization described below. |
| `limit-with-clock` | Synthetic experiment-0 style `turn.failed` usage rejection with an explicit UTC reset. |
| `limit-no-clock` | Synthetic usage rejection without a reset. |
| `model-scoped-limit` | Synthetic explicit model rejection with reset. |
| `credits-rejection` | Synthetic insufficient-credit rejection. |
| `api-spend-limit` | Synthetic API project spend-limit rejection using codex-cli 0.172.0 wording (openai/codex cc7a62e19c). No lane has reported one. |
| `auth-401` | Synthetic HTTP 401 from the wham usage endpoint; account email retained. |
| `refresh-token-revoked` | Synthetic explicit refresh-token revocation. |
| `cli-too-old` | Synthetic CLI rejecting the required `--json` flag. |
| `content-filter` | Synthetic nonretryable content-filter rejection. |
| `content-cyber-flag` | Real output from `20261009-092734-pr158-review-sol` (gpt-6.1-sol, 2026-10-09): the provider flagged the turn for cybersecurity risk after an opening agent message and some tool calls. Tool transcript removed. |
| `stream-disconnect` | Synthetic interrupted provider stream. |
| `model-at-capacity` | Synthetic temporary model-capacity rejection. |
| `model-at-capacity-sol` | Real output from `20261013-024327-pr198-review-r6` a1 (gpt-6.1-sol, codex-1, 2026-10-13): a recovered `Reconnecting... 2/5` 503, then "Selected model is at capacity. Please try a different model." as an `error` event and the `turn.failed` that ended the turn after 26 minutes (D-CAP1). Tool transcript and later agent messages removed. |
| `spawn-fail` | Synthetic rc 127 spawn failure. |
| `cut-off-item-completed` | Synthetic D-SHUT1 host-reboot shape: rc 0, interim completed agent item, no `turn.completed` or `last.md`. |
| `cut-off-item-started` | Synthetic D-SHUT1 cut-off shape: rc 0, interim started agent item, no `turn.completed` or `last.md`. |
| `cut-off-error` | Synthetic D-SHUT1 transport shape: rc 0, interim agent message followed by an UnknownIssuer CA error, no `turn.completed` or `last.md`. |

The real success source has `meta.json`, human-formatted `err.log`, `out.md`,
and the rollout named in `expected.json`. Its actual thread id and final
assistant text are represented in `thread.started` and `item.completed`
envelopes because v1 did not request JSON output. The envelopes are normalized;
their identity and deliverable data are recorded provider output. The fixture
keeps the provider header from stderr and the redacted `out.md` as `last.md`.
The prompt and tool transcript are omitted. Absolute personal paths are
redacted, along with any token, cookie, or authorization value.
The resume audit independently checked the original manifest's rc and thread
id and reproduced `last.md` from the original `out.md` by redacting its personal
absolute path; all three matched the restored fixture.

Each `expected.json` records classification, scope, clock source, closure
presence, native session id, a `synthetic` flag, and detailed provenance.
Reported clocks additionally have `until_at`; guessed clocks deliberately do
not pin the test runner's current time. `closure_reason` records the expected
reason for limited outcomes.

`tests/bin/codex` replays fixture stdout and stderr exactly, consumes stdin,
honors `--output-last-message`/`-o`, and supports `SUBFLEET_FAKE_DELAY_S`.
`SUBFLEET_FAKE_DIAGNOSTICS_PATH` optionally captures argv, cwd, stdin, and the
credential/attempt environment fields for the process isolation tests. The
`nested-setsid` scenario starts a grandchild in a new session, records its pid
in those diagnostics, and keeps both the fake and grandchild alive for 30 s
so the process lane can test containment (C-12.8).

The D-SHUT1 cut-off fixtures use only the incident evidence supplied on
2026-10-12; no live job store was read. The fake writes a stream-derived
`last.md` only when the fixture contains `turn.completed`, so replaying the
cut-off fixtures preserves their absent last-message file. Every successful
detached replay already emits `turn.completed` from `success/stdout`.

The `sigterm-exit-0` scenario has no fixture directory: it reproduces what
Codex did when the daemon stopped it on 2026-09-24. It prints `thread.started`,
waits, and on SIGTERM writes an interim progress message to the
`--output-last-message` path and exits 0; unsignalled it exits 1 after 30 s
with no message. `tests/e2e/test_notice_job_state.py` uses it to prove that an
attempt the daemon signalled is never `ok` (C-9.2) and that the notice names
the job's `cancelled` state (C-15.1).

The process tests verify exact replay, delay, final-message output, provenance,
redaction, API-key removal, and that the detached grandchild survives termination
of the fake provider. The test always kills that grandchild during cleanup.
The fake accepts the sandbox argument but does not implement a filesystem
sandbox: these tests cover the environment and launch wiring of C-14.4;
filesystem write enforcement still needs a separate integration measurement.
