# The Claude cards sensor sends an honest agent (D-CARDS-UA1, C-9.10)

2026-11-29. Base: release/217 at 355384a30. No one has yet read what the server answers to the new agent: the build
had no access to any login's token, and the installed daemon makes the first live read. The expected answer, a
`surface` refusal, rests on inference.

## Why

Until this change the sensor (`subfleet/claude_cards.py`) sent Claude Code's own User-Agent,
`claude-cli/<installed version> (external, cli)`, with each login's OAuth token, on its three GETs:
`/api/oauth/profile`, `/api/oauth/usage?cedar_ember=1&skip_spend=1` and `/v1/code/promo/cloud_credit`. It did so
because of one comparison on one account on 2026-10-05 (`docs/reports/2026-10-05-claude-reset-cards.md`, "compared
across two User-Agents"). The server listed the reset card to Claude Code's agent and answered `claude-code/2.1.286`
with `cedar_ember: {eligible: false, ineligible_reason: "surface", grants: []}`.

That presented Subfleet as Claude Code to get an answer the server gives only to Claude Code. Sending another
product's identity for that purpose is the problem, whatever the read returns. Subfleet's Codex adapter already
names itself (`subfleet/2 (codex_cli_rs compatible)`, `subfleet/adapters/codex.py`).

## What changed

- **Agent.** One constant, `claude_cards.USER_AGENT = f"subfleet/{__version__} (claude-cards sensor)"`, today
  `subfleet/2.0.0a0 (claude-cards sensor)`, goes on every sensor GET. It names Subfleet's sensor and claims no other
  product.
- **Removed.** These served only the borrowed agent: `cli_version` (which ran `claude --version`),
  `FALLBACK_CLI_VERSION`, `_CLI_VERSION`, the `Sensor`'s `version` argument and its memoised agent, the timer's
  `version=` wiring, `test_cli_version_parsed_and_fallback`, and the `claude-version` helper rows of
  `tests/unit/test_launch_env_helpers.py` and `tests/unit/test_launch_env_mutations.py`. This change leaves alone
  the heal (C-23.47), which still runs the real CLI, and the dated reports that name `claude_cards.cli_version`
  (`2026-10-14-launch-env-allowlist.md`, `2026-10-28-pr278-review-r1.md`).
- **Not readable, not ineligible.** The sensor takes `surface` (which followed the User-Agent in the 2026-10-05
  comparison) and `cli_version` (by inference from its name) as the bundle's two reasons about the caller
  (`claude_cards.CALLER_REASONS`). A block the server refuses for one says nothing about the account:
  - with no earlier listing, `subfleet cards` shows "reset cards not readable outside Claude Code (server:
    surface)" in place of "no reset card (ineligible: surface)";
  - beside cards kept from an earlier listing (`cards_unlisted`), it shows "cards as listed <t>; not readable
    outside Claude Code since <t> (server: surface)", and "cards as listed <t>: none; ..." when that listing held
    no card, never "no reset card". The second time is `cards_unlisted.since`, a new additive field: the first
    read of the current run of reads giving the same answer (for a snapshot written before this change, the
    first read after install that gives the same answer takes the older row's `at`);
  - `status`'s compact tally counts such a login as "cards not readable", not "nothing held";
  - other reasons, such as `tier`, keep "ineligible: <reason>".
- **No claimed use the sensor could not see.** A card with a reset left whose end has passed, later than the read
  that last listed it, is shown as "reset card (<id>) ended <date>, use unknown (not read since <t>)", never "ended
  unused". That holds in full and compact output, whatever kept the card: a read that listed none, failed reads, or
  a snapshot not read since. The compact tally says "card ended (use unknown)". A listing read at or after the
  card's end that still shows it unused keeps "ended unused", since that is the server's own word.
- **No guessed losses.** `lost_since` records no `expired` loss for a card that a listing no longer shows when its
  end fell while the reads since its last listing listed none (`cards_unlisted` set on the previous row), because
  its use is unknown. It still records a card that a listing shows past its end with a reset left. A lapse seen
  after such reads records no card whose end has passed, and records a card still live as `lapse` with
  `use_unknown`, `listed_at` and `cards_readable`. Its alert says "<login> held <card> unused as last listed <t>;
  if it was not used since, it was lost with its plan", and why the use is unknown; its line says "reset card lost
  with the plan if not used since its last listing".
- **status.json.** Each `claude.cards.accounts[]` row gains `cards_readable`. The sensor sets it false when the
  server refused the stored block, or the read beside kept cards, for a reason about the caller, and true otherwise.
  The menu can then tell "not readable" from "no card".
- **Alerts.** The expiry and lapse-risk alerts of a card kept beside a refusal about the caller say "the sensor
  cannot read reset cards outside Claude Code (server: <reason>; read at <t>), so whether it has been used since is
  unknown: check Settings, Usage". The warning's `unlisted` is then "server: <reason>" and it carries
  `cards_readable: false`. Other reasons keep the existing "listed none (...), so check Settings, Usage" body.
  Every card alert now names the place one way, "Settings, Usage".

## What each answer now shows

The table assumes the profile read succeeds. The row marked "expected" rests on inference from the 2026-10-05
comparison, and no one has seen it with the new agent.

| Usage read answers | No earlier listing | Earlier listing kept | `cards_readable` |
|---|---|---|---|
| 200, grants listed (eligible) | the cards | the cards; `cards_unlisted` cleared | true |
| 200, `eligible: false`, `surface` or `cli_version` (expected for the new agent) | "reset cards not readable outside Claude Code (server: <reason>)" | kept cards plus "not readable outside Claude Code since <t>" ("cards as listed <t>: none; ..." when the kept listing held no card) | false |
| 200, `eligible: false`, another reason (`tier`, ...) | "no reset card (ineligible: <reason>)" | kept cards plus "the read at <t> listed none (ineligible: <reason>)" | true |
| 200, no `cedar_ember` block | no card text | kept cards plus "listed none (no cards block)" | true |
| 403 | `no-scope` | `no-scope`, kept cards as last read | true |
| 500, timeout or transport error | `unavailable` | `unavailable`, kept cards as last read | true |

Every row's status for a 200 is `ok`. Card loss records follow the rules above.

## Unverified

- **The server's answer to the new agent.** The expected `surface` refusal rests on inference from one comparison
  on one account on 2026-10-05, which used another agent. If the server answers with grants, the sensor lists them as
  before. If it answers with another reason, the sensor shows that reason as it does today.
- **Whether `cli_version` is about the caller.** Only its name in Claude Code 2.1.286's bundle and the 2026-10-05
  report's note that a changed gate would read as `surface` or `cli_version` suggest it.
- **A refusal that gives no reason.** An `eligible: false` block with no `ineligible_reason` still reads "no reset
  card (ineligible: unknown)" with `cards_readable` true. If the server answers the new agent that way, the line
  would make the claim this change avoids; no one has observed that answer.

## Tests

The tests use injected openers and make no network request, and none reads a credential. New tests are in
`tests/unit/test_claude_cards.py`:

- the table above: its six answers, with `surface`, `cli_version` and `tier` as separate refusals and 500 and a
  transport error as separate failures (eight answers in all), each with no earlier listing, after a listing that
  held a card, and after one that held none;
- each checks the exact agent on every GET, the status, full and compact text, and `status.json`'s
  `cards_readable`;
- the use-unknown display after a read that listed none (`surface`, missing block, `tier`), after failed reads and
  in a stale view, against "ended unused" after a listing read past the end;
- the compact tally, the no-guessed-losses rule both ways (a listing that comes back, and a lapse before and after
  the card's end), and the alert bodies for caller and account reasons, a loss with its use unknown included.

`tests/unit/test_claude_cards_wiring.py` checks that the daemon-built sensor sends the agent, has no version hook
and runs no subprocess. Existing tests that fed `surface` as a sample reason now assert the new wording. The loss
differential and the contract oracle now encode the no-guessed-losses rule, and the line invariant covers kept
blocks.

On the working tree committed as fd82d0d48, the first set (`test_claude_cards.py`, `test_claude_cards_wiring.py`,
`test_launch_env_helpers.py`, `test_launch_env_mutations.py`) passed 224 of 224. At fd82d0d48 every test module
that names `card_lines`, `status_json`, `card_condition`, `lost_since`, `claude_cards` or `Sensor`, together with
the contract readers, ran as 24 modules and passed 2,029 of 2,029. After the review fixes, at d7f1cbddf, the
first set passed 234 of 234 and the same 24 modules passed 2,039 of 2,039.

The #383 review fixes in `f3ad825bf` give caller refusals and unknown card use precedence over historical grant
labels in compact `status`. A failed read stays on the login's row when its cards are unreadable or a card's use
is unknown. The usage response's observation time determines card expiry and dates the listing. The sensor
discards grants from caller-refused blocks in both fresh responses and older snapshots, and shows earlier eligible
listings as of their listing time. A refusal carrying grants remains inferred. The observed `surface` refusal carried
an empty grant list. Follow-up tests cover expiry exactly at the observation time and confirm that a later read
records no loss from a discarded grant in an older snapshot. The final four-module run had 209 passes,
0 failures and 35 skips under the build limits. One launch-environment test used a synthetic kernel file limit.

## Follow-ups (not in this change)

- Can the genuine `claude` binary report reset cards headlessly? A documented path would restore the listing
  honestly.
- The Claude adapter's own profile and usage reads send no User-Agent of their own (`subfleet/adapters/claude.py`,
  profile and usage requests), so by inference they go out with urllib's default.
- Nothing reads `claude_cards.MAX_BODY_BYTES`.
- `lost_since` still records `expired` for a card absent from a listing after a stretch of only failed reads, and
  for one that ended during such a stretch before a lapse, while the display calls the same card "use unknown" until
  then. Both are guesses of the kind the no-guessed-losses rule removes after reads that listed none; this change
  covers only that case.
- The sensor still describes a kept card that has not ended, beside a refusal about the caller, in the present
  tense: its alert says the login "holds" it and its line says "usable now", from the last listing. The alert's
  caveat follows, but the subject and line could speak as of the listing.
