# subfleet v2

One supervised daemon that dispatches delegated agent work across several Claude and Codex subscription accounts, keeps every run as a durable row it owns, and tells the truth about capacity.

This tree is the from-scratch rebuild. Retained public commands use native v2
implementations; obsolete private v1 worker callbacks refuse explicitly. Historical
v1 records remain available without delegating commands to the old installation.

- Plan of record: `docs/plan.md` (plan B revision 4 as amended by the grafts from plan A and the round-2 reviews).
- Binding contract for implementation: `docs/acceptance-contract.md`. Every module is built against it; every acceptance test names the clause it proves.
  Edit the affected clause in place and cite its number in the tests. Give the
  reason in the commit, and in a note under `docs/decisions/` when a later reader
  will need it. Add nothing to the list under "Changes in version 3": it is closed,
  because every open branch used to edit its first line. When two branches change
  the same clause, settle them together and keep one definition.
- Inputs: `docs/plan-a.md`, `docs/plan-b-rev4.md`, `docs/comparison.md`, `docs/reports/`.

Native exact-revision agreement gates: [usage and integration notes](docs/gates.md).

Review jobs (`subfleet run --task review`) always request `VERDICT: APPROVE` or
`VERDICT: REQUEST_CHANGES` first, followed by findings headed `P0:` through `P3:`
(or `FINDINGS: none`). P0 and P1 block; P2 blocks in round 1; P3 never blocks.
The accepted attempt's parsed verdict, level counts, validity and consistency are
reported as `review` by `runs --json` and `runs show <id> --json`; readable
`runs show` prints the verdict and round validity. Invalid formatting does not
fail the job: callers decide whether to count a round. The format applies with
every provider and sandbox, including `--no-preamble`, and to a review's resume.
Gate rounds answer in the gate's sentinel JSON instead and get neither the
format nor the parse ([acceptance contract](docs/acceptance-contract.md), C-12.11).

Python 3.12+, standard library only. `uv sync --group dev && uv run pytest`.

The implementation includes durable submission and cancellation, guardian receipts
and recovery, both provider adapters, policy-based routing, immutable artifacts,
notices, timers, session continuity, and exact-revision agreement gates. The
[release record](docs/release-gates.md) distinguishes verified checks from the
original 100-job canary and seven-day shadow policy. On 2026-09-19 the operator
explicitly requested a direct cutover with rollback and preservation of running
jobs; this overrides the staged rollout, without claiming those observations passed.

To build and verify locally:

```sh
uv sync --locked --group dev
PATH=/usr/sbin:/sbin:$PATH uv run pytest -q
bin/sf2 --help
```

The default suite uses temporary stores and fake providers. Real-provider tests
require explicit opt-in. GitHub Actions runs the suite on macOS: with Python 3.14 on a
pull request, and with Python 3.12 on each push to `main` or a release line. Process
containment is tested on the same operating system as deployment.
`bin/sf2` uses this checkout's environment and ignores inherited Python paths from
v1. Keep it separate from the installed `subfleet` command during validation.

When installing over an older release, start the new daemon once to upgrade
the store. Only then stop it and close other store connections for optional
offline compaction. See the [store upgrade procedure](docs/migration.md#store-upgrade-v2-to-v2).

The tracked `bin/codex` PATH shim uses the installed native entrypoint at
`~/.local/share/subfleet/current/venv/bin/subfleet`. After installing and verifying
that release, replace the old shim from the reviewed checkout:

```sh
cp -P ~/bin/codex ~/bin/codex.before-v2.$(date +%Y%m%dT%H%M%S)
install -m 755 bin/codex ~/bin/codex.v2
mv -f ~/bin/codex.v2 ~/bin/codex
```

Interactive Codex passes through. For `exec`, `e`, and `review`, a missing
`CODEX_HOME` requires a successful native `pick codex`; explicit `-m`/`--model`
flags scope the recommendation. A failed pick never starts Codex. Picking is
advisory and reserves no slot; use `subfleet run` for supervised work. Every
noninteractive home passes the subscription-only API-key check, including when
the retired `SUBFLEET_ALLOW_API_LANE` override is set. Noninteractive launches also
remove inherited `CODEX_API_KEY` and `OPENAI_API_KEY`, matching daemon launches.
`SUBFLEET_NO_AUTOPICK` requires an explicit home. Raw `exec resume` and `exec fork` also require their
original `CODEX_HOME`; managed continuations use `subfleet resume JOB_ID`.

Claude and Codex spend weekly capacity by earliest binding reset band within the
existing desktop, turn affinity, load band, Claude stranded and measured keys.
The binding weekly window is the applicable account or model window with least
headroom; its reset travels with it. Missing resets follow known ones, and a
window that has reset since observation makes ranking unmeasured until reread.
Both providers can report a five-hour window. These `policy.json` preferences
do not exclude lanes or queue work:

| Admission key | Default | Preference |
| --- | ---: | --- |
| `weekly_reserve` | `0.02` | Prefer lanes with at least 2% weekly headroom. |
| `five_hour_reserve` | `0.10` | Then prefer lanes with at least 10% five-hour headroom. |
| `lane_spread` | `2` | Rank by `in_flight // 2` before usage; `null` removes bands. |
| `stall_notice_s` | `1800` | Flag a running attempt after this many quiet seconds if the provider has no live work among its descendants. Set a positive whole number of seconds. `null` disables the notice. |

The two reserves are finite fractions in [0, 1]. After them, rank by earliest
weekly reset rounded to the nearest six hours UTC, greater weekly headroom,
earlier exact reset, fewer in-flight attempts, then lane id. The bands change
at 03:00, 09:00, 15:00 and 21:00 UTC, even for resets seconds apart.
`pick --all` and `why` show reserve class, weekly reset/headroom, five-hour
headroom and reading age; JSON includes scoped model details. Probe cycles read
idle and busy lanes through no-turn sensors; busy reads hold no slot lease.
The [replay and validation report](docs/reports/2026-10-03-rank-earliest-reset.md)
explains the defaults and the simulation's limits.

`runs`, `why` and `status` show the age of the last provider activity and
mark quiet attempts `stalled` under `admission.stall_notice_s`. The notice
has no effect on the job or admission. In `runs show --json` and `why --json`,
each attempt has `last_activity_at`, `last_activity_source` and `stalled`.
Codex activity comes from its event stream and Claude activity from a
matching session transcript under the lane home's `projects/` directory.
Activity cannot predate the attempt's start. Finished attempts and attempts
with an exit receipt report a null time and source `ended`. A missing or
untrusted source gives a null time and `none`. Neither case triggers a
notice. For both providers, the check follows parent links across process
groups. It treats the provider's sole live child as a persistent helper
if it started within 60 seconds of the provider and has no live children.
An incomplete parent listing suppresses all notices for that read. An
unreadable provider or descendant suppresses only that attempt's notice.

An operator closes a lane with `subfleet lanes hold <lane> --until <iso> --note
<why>` (the note is optional: one line of at most 160 printable characters, and
never a credential, which is refused rather than masked).
`status`, `status.json`, the menu and the alerts call such a lane `held`, with
its note, and keep `limited` for a provider's limit: a hold raises no per-lane
alert, and the "no dispatchable lanes" alert counts held, provider-limited and
other lanes apart ([D-STATUS-SRC1](docs/reports/2026-10-24-status-hold-source.md)).

The native macOS menu bar app reads the daemon's `status.json` from
`$SUBFLEET_HOME` (default `~/.subfleet`). Build it with the macOS Swift developer
tools; this creates a local bundle and never installs or launches it:

```sh
app/build.sh                         # build/Subfleet.app
app/build.sh /path/to/build-output   # custom local output directory
uv run pytest -q tests/frontend      # Foundation-only model checks; no GUI
```

The frontend tests decode real daemon JSON for both providers, including stale
or missing readings, offline status, ownership, and identity mismatches. CI also
compiles the full app. Installation and launch remain separate cutover steps.

Before every Codex launch except an isolated review (`-I`, which runs Codex
with `--ephemeral --ignore-user-config` and its own inspection, C-23.3) the
daemon runs the never-rules guard preflight (`subfleet/guard/preflight.py`,
contract C-14.2): it checks the operator's `<state root>/guard/never-rules-hook.sh`
bytes and the pinned Codex version against `<state root>/guard/TRUST`, then asks a scratch-home `codex app-server` for
`hooks/list` and refuses the launch with exit code 7 unless the guard is listed,
enabled and trusted. The portable package contains no default security policy:
missing, malformed, or mismatched overlay files refuse launches with code 7.
Stage your reviewed overlay before installing the core-only release; the private
repository's [overlay migration instructions](docs/private-guard-overlay.md)
preserve existing installations and in-flight hook paths. Fake-provider tests
stage an explicitly synthetic guard only inside their temporary state roots.
Two v1 settings apply:

- `CODEX_GUARD_PREFLIGHT_TIMEOUT` — seconds allowed for each of the two Codex
  calls, `codex --version` and the `hooks/list` answer (default 60; worst case
  is therefore twice the value plus a two-second reap). Set it in the daemon's
  launchd environment; the daemon process is what runs the probe. A probe that
  does not answer in time is reported as a *timeout* (trust unverified), an
  app-server that dies or cannot be driven as a *probe* failure with its stderr,
  and a missing binary, home or workdir as an *environment* problem — never as
  guard-file drift.
- `SUBFLEET_CODEX_GUARD_CACHE` — where verified verdicts are kept (default
  `<state root>/guard-cache`; a relative value resolves under the state root,
  never the daemon's working directory, C-2.1). A verdict is reused only while
  the Codex version, the lane home, the override string, the reviewed overlay pins and the seeded
  `config.toml` and `hooks.json` are unchanged, and never past 30 days
  (C-23.5); a refusal is never cached, and a marker stamped in the future is
  discarded. Delete the directory to force re-verification.

Every preflight writes `guard-preflight.json` into the attempt directory (kind,
cached, elapsed seconds, time to the app-server's first byte, probe pid and exit
status, deadline, the request and response lines and the app-server's stderr
tail) and one `guard preflight …` line to `daemon.log`. `subfleet doctor`
reports the effective deadline and cached-verdict count; `subfleet doctor
--live` runs the preflight for every enabled Codex lane with the `codex` on the
shell's PATH, and a pass there writes the marker the daemon will reuse, because
the key does not include the executable's path.

With an explicitly configured v2 daemon and v2-owned lane, the ordinary flow is:

```sh
bin/sf2 run --task research --tier standard -C /path/to/work -p prompt.md --json
bin/sf2 why JOB_ID
bin/sf2 wait JOB_ID
bin/sf2 runs show JOB_ID --out
bin/sf2 resume JOB_ID 'Continue with these additional instructions.'
```

Review and caller flags:

| Command | Behavior |
| --- | --- |
| `subfleet run --caller-family claude -C DIR -p PROMPT --task research --tier standard` | Record the requesting family; overrides `SUBFLEET_CALLER_FAMILY` and detection. |
| `subfleet run --task review --subject PR_URL --tier standard -C DIR -p PROMPT` | Normalize a GitHub PR URL and assign its next review round, up to four. |
| `subfleet run --task review --subject KEY --round 2 --tier standard -C DIR -p PROMPT` | Keep the caller-chosen round, including a re-run of an earlier round. |
| `subfleet resume JOB_ID --caller-family codex` | Continue the source review's subject and round; the optional family flag overrides detection. |
| `subfleet why --task review --tier hard --caller-family codex` | Explain the other-family reviewer chain; caller detection matches `run`. |
| `subfleet run --task review --tier hard --caller-family codex -m astra --allow-same-family -C DIR -p PROMPT` | Explicitly authorize a same-family review and record the exception, and the session that gave it, on the job; refused inside a Subfleet job. |

`--subject` and `--round` require `--task review`; `--round` also requires a
subject. A fifth round requires a person. A review with no subject keeps its
ordinary behavior. `runs --json` and `runs show --json` include `caller_family`,
`review_subject`, `review_round` and boolean `allow_same_family`; readable `runs` appends review labels after
workdir, preserving its existing columns. Submissions carrying these fields or
a caller family require a daemon advertising `review.subject.v1`; otherwise the
CLI asks you to restart the daemon on the newer version.
`runs --mine` and `wait --mine` recognize Codex's `CODEX_THREAD_ID` (then
`CODEX_SESSION_ID`). With only one family's markers, session precedence is
`CLAUDE_CODE_SESSION_ID`, `SUBFLEET_SESSION_ID`, then the Codex ids. With both
families' markers, the nearest Claude or Codex ancestor selects the native
family and session; an unresolved review requires `--caller-family`.

Reviews with a known caller family try only the other family's models: that
family's default reviewer first at every tier (`sol62` for a Claude caller,
`opus` for a Codex caller), then the review chain's other models of that family
from the chosen tier upward. The shipped chain gives Codex callers `haiku` and
`sonnet` as alternatives at the lower tiers.
An unattributed hard review tries `sol62` and then `opus`. The optional
`review_family_defaults` policy key overrides either family's first reviewer.
Policy load drops a code default the policy cannot serve and logs a warning
only when a tier has no other-family reviewer left. A review at that tier
waits and names the family it needs. A review also waits when that family has
no capacity. An explicit same-family model pin, or a
pin to a lane of the caller's family without `-m`, is refused
(`review-same-family`) unless `-m` and `--allow-same-family` are both passed;
the flag also permits the original chain as fallback after independent choices.
The flag is refused inside a Subfleet job (`SUBFLEET_JOB`, `SUBFLEET_ATTEMPT`,
`SUBFLEET_TURN_JOB`, or a parent job). `runs show` names the session that gave
consent. A desktop session can consent. `why` also accepts the flag. The Codex
writer exemption uses the native Codex session kind and a declared caller
family that agrees or is absent. Unattributed reviews and other tasks use
their configured policy chains. Gates use recorded caller identity when
available, requiring a peer from the other family even without `--main-model`.

Writable detached Claude jobs start with no MCP servers. Opt one job into the
servers it needs by repeating `--mcp NAME`:

```sh
bin/sf2 run -m opus -s workspace-write -C /path/to/work -p prompt.md --mcp GitNexus --mcp docs --json
bin/sf2 runs show JOB_ID --json
```

The daemon resolves the named servers from Claude Code's configuration for the
submitted workdir, refuses unknown names, and keeps exactly those entries with
the job. Retries and resumes keep the same set even if the original settings
change. `runs show` displays the opt-in. Batch manifests use `mcp = ["GitNexus",
"docs"]`. A job that names servers must use Claude and `workspace-write`;
read-only jobs and isolated reviews retain their empty MCP configuration.
Subfleet.app conversation turns keep their existing behavior. See the
[MCP configuration sources and launch audit](docs/reference/claude-mcp.md).

Resume binds to the source attempt's provider session, lane, model, and workspace.
It refuses unavailable native sessions and active or quarantined source jobs.
For new work, routing only promotes along the task's configured chain. Claude
lanes limited on a stronger model are preferred for eligible cheaper work;
`models.<name>.priority` defines strength across separate task chains. Reserved
Fable capacity, account closures, exclusions, and ownership still control eligibility.

To hand several briefs to lanes in one call, list them in a TOML or JSON manifest.
Paths are relative to the manifest; an entry overrides `[defaults]`, which
override the other flags on the command line:

```toml
# handoff.toml
label = "codex handoff"

[defaults]
model = "fable"
sandbox = "workspace-write"
in_place = true

[[jobs]]
prompt = "spm-annual-chronicle.md"
workdir = "~/work/chronicle-task-branch"
out = "out/spm-annual-chronicle.md"

[[jobs]]
prompt = "tariff-p5-commerce.md"
workdir = "~/work/tariff-task-branch"
```

```sh
subfleet run --batch handoff.toml                       # prints one job id per line
subfleet run --batch handoff.toml --request-id h-0920   # repeatable: entry n is h-0920-n
```

Every entry is validated before the first submit. After that a refused entry
does not stop the others. One session may hold several writable jobs at once
when each writes in a different checkout; a second writer in one checkout, and a
second live instance of the same session, are refused.

If the usage endpoint cannot measure reserved capacity, an operator can authorize
one new job on an exact enrolled lane and model, with a recorded reason and
evidence. This does not assert that Fable is exhausted or that quota is available:

```sh
subfleet run --task research --tier standard -m opus -a claude-13 \
  --allow-unmeasured-reserve 'Operator authorizes this Opus job despite unavailable reserve telemetry; quota remains unverified.' \
  -C /path/to/work -p prompt.md --dry-run --json
```

Inspect the dry-run decision, then omit `--dry-run` to submit. The same lane and
model must pass a fresh admission probe before the job can run, including for
standard read-only work. This option bypasses only an **unmeasured** reserve
verdict: known closures, measured reserve restrictions, identity protection,
ownership, exclusions, desktop protection, and concurrency limits still apply.
There is no account rotation or model promotion. The reason (up to 2,000
characters; do not include secrets) is stored with the job and its audit event.
Authorization is not inherited by another job or a resume.

The [migration procedure](docs/migration.md) and
[canary runbook](tools/canary_runbook.sh) cover account transfer and rollback.
They change machine state and must be applied phase by phase after inspecting
the current roster. Read-only validation commands are:

```sh
uv run python tools/canary_check.py --help
uv run python tools/soak_report.py --help
uv run python tools/compare_decisions.py --help
uv run python tools/measure_release_gates.py --jobs 300 --calls 200
```

The measurement command uses a temporary fake-provider fleet. A missing or
incomplete canary/soak record cannot pass, and a failed numeric gate returns a
nonzero exit status. Historical dates in planning documents are provenance;
current evidence belongs in `docs/release-gates.md`.
