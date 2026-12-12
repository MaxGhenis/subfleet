# Desktop workspace: design

Revision 3, 2026-09-24 (revision 2 earlier that day). Binding clauses are
C-24 to C-30 in `docs/acceptance-contract.md`; this document is the
specification those clauses cite. Transition plan: `~/subfleet-desktop-transition-20260924.md`.
Code maps of the base revision (`3f155e5`) are in `docs/desktop/maps/`;
citations of the form `file.py:N` refer to that revision.

Continuation amendment, 2026-10-04: C-24.10–12 add durable unattended wakes,
clear blocks superseded outside Subfleet, and show native turns after binding.

Revision 2 folds in an adversarial review of revision 1 by five independent
lenses (durability, v2 integration, security, provider protocol, product),
recorded in `docs/desktop/reviews/2026-09-24-contract-review.md` with each
finding's disposition. Probes cited as "verified" were run this session
against the installed Claude Code 2.1.280 and codex-cli 0.153.3 without model
calls (scratch homes with no credentials, or `shouldQuery:false` messages).

Revision 3 follows the review of the first implementation
(`feat/dw-turnctl`): D-13 orders SIGINT before closing stdin, as C-24.7,
review IR-3 and the runner do, and D-14 states the case of a native session
with no record on disk.

## 1. Outcome

Max starts, follows up on, approves or denies, stops, inspects, and reopens
real Claude and Codex coding conversations in the installed Subfleet app,
across all enrolled subscription accounts, without switching to the Claude or
Codex apps. The daemon stays the only execution authority. The app is built
new (Max, 2026-09-24: "feel free to build it as if from scratch"); the legacy
cockpit is a record of requirements and edge cases
(`maps/legacy-swift.md`), not a code base.

What Max asked of the app (archived Codex task `01a04752…`, 2026-08-28 to
2026-09-01), each a row in `docs/desktop/ledger.json`:

- replace the Claude and Codex apps; no more signing in and out of accounts;
  a conversation moves to an account with capacity;
- existing Claude and Codex sessions appear under their display names, and
  clicking one opens it and lets him continue it;
- a normal macOS app (traffic lights, Dock, menus, not an overlay); the menu
  bar bolt stays a quota popover with an obvious way to open the app;
- Return sends; screenshots and images paste into the composer; the composer
  stays editable while a turn runs; sending is as quick as the native apps;
- the app shows what the agent is thinking and doing, live;
- Markdown renders;
- Fast is its own setting, independent of model and reasoning effort;
- per-account usage: percent used, reset times, weekly reset, and the Fable,
  overall and five-hour windows.

## 2. Decisions

### Execution

**D-1. A turn is a job, with turn rules.** Every conversation turn is one v2
job of kind `turn` with exactly one attempt, one guardian, and one provider
process that lives for that turn. It is admitted by the same `evaluate` in the
same reserving transaction as every job (C-6.3), so closures, the Fable
reserve, identity, desktop and slot caps all apply, and C-23.54 holds. The
provider runs in its bidirectional mode (Claude stream-json, Codex
app-server) so the daemon can stream output, answer approvals and interrupt.
Turn jobs differ from detached jobs in exactly these ways, each a clause in
C-26:

- only the daemon's dispatcher creates them, through an internal submit; the
  socket `submit` op refuses `kind:"turn"` and request ids beginning `turn:`
  (review F-12);
- `max_attempts` 1, no parent, no caller-session notice (the conversation is
  the delivery channel; review F-10);
- no salvage ref: the receipt records the workspace's HEAD before and after,
  and tree objects of the working tree at start and end for the diff (D-25),
  creating no ref (review F-14);
- no deliverable export; the outcome is the driver's (D-9), classified by a
  turn classifier over structured provider evidence only (review F-01, F-02);
- their own retention budget and pinning rule (§9).

Verified: `codex app-server` answers `initialize` 0.26 s after spawn and
exits rc 0 0.02 s after stdin EOF; Claude with `--input-format stream-json`
answers an SDK `initialize` control request with `account`, `models` and
`fast_mode_state` and exits rc 0 on stdin EOF.

*Rejected for this release: warm workers.* A process that outlives its turn
holds a lane slot while idle, resolves its credential once, escapes per-turn
admission, and cannot give per-turn receipts (`maps/v2-store-jobs.md` §7).
Stage 3 measures per-turn start latency and the release states it.

**D-2. The guardian relays numbered frames.** For a turn attempt the guardian
owns the child's stdin as a pipe and listens on `<state>/run/<16 hex>.sock`,
accepting only the process `daemon.lock` names (pid, boot id, start time via
`LOCAL_PEERPID`, re-read per connection). Frames carry a sequence number, a
tag and the SHA-256 of their line. The guardian logs an intent (fsync), writes
the pipe, then logs `written` or `failed`. A resent number is a duplicate only
when its hash matches and it was written; different content is a conflict; a
failed or unfinished write is never reported as applied and ends relaying.
The guardian never parses provider messages. Implemented and tested
(`subfleet/relay.py`; reviews SEC-6, F5).

**D-3. Drivers are pure and replayable.** A driver per provider turns
(stdout lines with byte offsets, operator commands) into (events, frames,
approvals, at most one outcome) and does no I/O. The runner tails
`<attempt>/stdout`. After a daemon restart the runner rebuilds the driver by
replaying stdout from the start and consults `stdin.jsonl`: a frame whose tag
is logged as written is not sent again. Each attempt keeps a watermark
`(stdout offset, stdin seq)` updated in the transaction that stores the events
it covers; replay stores nothing at or below it (review F6). Events are keyed
`(attempt, source, position, ordinal)` with no NULL part: `source` is
`stdout` (position = byte offset) or `command` (position = the command's tag).

**D-4. Conversations have their own store.** Conversation state lives in
`<state>/conversations.sqlite3` (WAL, `synchronous=FULL`, 0600), written only
by the daemon through its own connection and lock. `state.sqlite3` keeps
schema 5: every retained release still opens it, so daemon rollback stays
possible (review F-11), and streamed events never contend for the main
store's single lock or add `events` audit rows to it (review F-09). The main
store is the source of truth for jobs and attempts; a message's binding to its
turn job is repaired on start-up by looking up request ids `turn:<message
id>:<n>` (review F-07). Long-term history is the native transcript
(Claude `~/.claude/projects/<slug>/<id>.jsonl`, Codex
`<home>/sessions/**/rollout-*-<id>.jsonl`), which records every turn Subfleet
runs; nothing Subfleet does rewrites one.

### Routing and failover

**D-5. Claude conversations move between accounts; Codex conversations stay
home.** A Claude transcript can be resumed under any Claude lane that
launches with the default config directory, which is every lane whose
credential kind is `keychain-token` or `env` (all 17 today, `lanes.json`); a
`home`-kind Claude lane sets `CLAUDE_CONFIG_DIR` and is not a candidate for
turns (review F-13). Admission routes each Claude turn by model across those
lanes, preferring the lane that served the conversation's previous turn while
it stays eligible for the model (not closed, above the headroom floor,
identity verified), so turns keep the account and its prompt cache; a move
happens on a closure, a limit, the floor, or a person's "move", and each move
is a `served` event with its reason (review U-F10). A Codex thread lives in
one `CODEX_HOME`, so a Codex conversation is pinned to the lane holding its
thread; while its lane is limited the app shows the reset time and offers a
labelled handoff (D-18). Stage 3 tests relocating a thread between lane homes
(copy the rollout, `thread/resume`, attest); only a clean result adds a
`relocate` action (review U-F11).

**D-6. Failover is a labelled continuation, never a re-send.** Both providers
take the message into the native transcript before the model answers (Claude
records it before the API request, binary offset 193639230; Codex returns the
turn id before any model call and persists the user message with its
`client_id`, both verified), so a limit is never "before acceptance" in a way
that allows re-sending (reviews P1, P2, F-03). When a Claude turn ends
`failed (limited)`:

- the lane's closure is recorded at finalization (C-9.6) before anything else
  happens;
- if the conversation's `auto_continue` setting is on (default on, because
  Max asked for it), the daemon queues one *continuation*: a new message with
  a new id, `origin:"failover"`, `continues:<original id>`, and the fixed text
  "Continue from where you left off; the previous turn stopped at a usage
  limit.", excluded from the limited lane;
- at most two continuations per original message; the app shows each as
  "continued on <account> after a usage limit".

A Codex conversation whose lane is limited waits for that lane (admission
`capacity` wait on the closure); moving it is a labelled handoff (D-18).

**D-7. Attended turns are ordered first and hold nothing back.** Turn jobs
sort ahead of detached jobs within their tier. A turn that cannot be placed
never enters `waiters` for detached jobs, so it neither holds them
`behind-older-job` nor causes `slot-kept`; turns hold back only other
competing turns (review F-04), and only while the policy sets a turn cap
(C-26.9, 2026-09-27); a turn waiting for a lease holds none back and
keeps the last turn slot instead (C-6.9, 2026-10-06). Turns never
trigger an admission probe: a lane
whose verdict would require one (C-11.4 unmeasured writable, C-11.7
`requires_probe`) is not a candidate for a turn, reason `probe-required`
(review F-03). Turns have their own capacity, counted apart from detached
jobs (C-26.9, superseding review F-05's shared slots): by default no cap at
all, or `conversations.max_active_turns` across the fleet and
`conversations.turn_slots_per_lane` per lane when the policy sets them.
Approvals wait without a time limit by default: `conversations.approval_wait_s`
is null. The former one-hour bound protected turn capacity that is now uncapped
by default (2026-09-28). Policy may still set a positive finite number of seconds;
an unanswered tool approval then stops its turn (D-12) with reason
`approval-timeout`, withdrawing its approvals. Questions (AskUserQuestion)
always wait without a limit, even when policy limits tool approvals.

### Safety

**D-8. Only a person approves, resolves, or widens.** Person-only operations
are `approval.respond`, `approval.get` (full input), `message.resolve`,
`conversation.settings` that widens the permission policy or sets
`allow_main`, and `conversation.unblock`. The daemon reads the caller's pid
with `LOCAL_PEERPID` (verified available from Python on this macOS) and
refuses (exit 7) when the caller or any ancestor is a live guardian's
descendant or carries `SUBFLEET_ATTEMPT`/`SUBFLEET_ROOT`, and accepts only
when the caller is the installed Subfleet app's executable (or, on a
development state root, the development build, D-21). Approval nonces appear
only in person-only results. This is a boundary against agents Subfleet
launched and headless agents. A controlling terminal is not a person
(D-PB1, 2026-10-11): an agent's process can drop its markers, keep a
pseudo-terminal and outlive its parent, and once launchd adopts it nothing
above it is Subfleet's; an SSH login looks the same. So these operations are
the app's alone, and every other op stays open to any process of the same
user, as with `daemon.sock` today (review SEC-1).

**D-9. Permission policy.** Per conversation, part of every message's
settings and digest. Mapping from an existing Claude session's last recorded
mode, applied once when the conversation row is created: `bypassPermissions`
→ `bypass`; `acceptEdits` → `accept-edits`; `default`, `manual` → `ask`;
`plan`, `dontAsk` → `read-only`; `auto`, anything else, or none → `ask`
(review SEC-7). A new conversation starts at `ask`. Widening is person-only
with `confirm_widen: true`.

| Setting | Claude flags | Codex thread (`thread/start`, `thread/resume`) | Codex `turn/start` |
|---|---|---|---|
| `ask` | `--permission-mode default --permission-prompt-tool stdio` | `sandbox:"read-only"`, `approvalPolicy:"on-request"`, `approvalsReviewer:"user"` | `sandboxPolicy:{type:"workspaceWrite", networkAccess:false}`, `approvalPolicy:"on-request"` |
| `accept-edits` | `--permission-mode acceptEdits --permission-prompt-tool stdio` | same | same |
| `bypass` | `--permission-mode bypassPermissions --permission-prompt-tool stdio` | `sandbox:"read-only"`, `approvalPolicy:"never"` | `sandboxPolicy` workspaceWrite, `approvalPolicy:"never"` |
| `read-only` | the v2 read-only flag set (`claude.py:1211-1225`) | `sandbox:"read-only"`, `approvalPolicy:"never"` | `sandboxPolicy:{type:"readOnly", networkAccess:false}` |

- Every Claude turn outside `read-only` passes
  `--settings '{"disableAllHooks":false,…}'`, which outranks project and
  local settings, so a workspace file cannot switch off the user's
  never-rules hook (review SEC-2).
- `bypass` still routes the prompts no mode auto-approves (AskUserQuestion,
  ask rules) to the person instead of letting `-p` deny them (review P5).
- The Codex thread is always opened read-only and the writable policy rides
  on each turn. Verified: a `thread/start` with `sandbox:"workspace-write"`
  and a `cwd` adds `[projects."<cwd>"] trust_level = "trusted"` to the home's
  `config.toml`; with `sandbox:"read-only"` plus a `workspaceWrite` turn
  policy it adds nothing (review SEC-4). Stage 3 confirms a live turn writes
  under the turn policy.
- A `bypass` Codex turn's `workspaceWrite` policy carries `networkAccess:
  true` when the policy's `network.codex_workspace_write` is true (d260,
  2026-09-24: parity with a writable Claude turn, whose Bash has the network;
  the table above shows the value with the switch off). Under `ask` and
  `accept-edits` it stays false, so a network command reaches the person as an
  approval, as a Claude turn's Bash does. Such a turn's server also starts with
  `-c features.unified_exec=false` (C-23.6: `write_stdin` bypasses the
  never-rules guard). The value is fixed in the turn's manifest at submit, so
  a replay sends what the first launch sent. A read-only turn never has the
  network. This chooses the turn's own
  sandbox; C-27.2 still forbids granting a network amendment a request asks
  for.
- Codex never receives `dangerFullAccess`, `externalSandbox`, granular or
  experimental policies. Codex turns carry C-23.6's `unified_exec` switch
  whenever exec launches do.
- A writable turn (Claude `accept-edits`, any writable Codex turn) is
  refused, exit 7, when its workspace (realpath) equals or contains the state
  root, `~/.claude`, `~/.codex`, an enrolled lane home, or the guard hook's
  directory (review SEC-8). Claude `bypass` can write anywhere whatever the
  workspace, as the Claude app does; its protection is the never-rules hook.
- Until Stage 3 shows the never-rules hook denying a forbidden Bash command
  and an `apply_patch` inside a live app-server turn, Codex conversations run
  `read-only` only (review SEC-3).

**D-10. The Codex guard covers the turn server.** Each Codex turn process is
`<PreflightResult.executable> app-server --listen stdio:// -c <verified
override>` after the C-14.2 preflight passes for this lane and cwd. Before the
thread opens, the driver calls `hooks/list {cwds:[cwd]}` on the same server
and applies the preflight's own checks; any difference ends the turn
`failed (guard-refused)` before the message is sent. Credential requests
(`account/chatgptAuthTokens/refresh`, `attestation/generate`) and unknown
methods get JSON-RPC -32601. The experimental API is never negotiated.
Implemented in `codex_turn.py`, frames validated against the pinned schema.

**D-11. What is shown, and what is kept.** Events and op results carry the
assistant's text, the reasoning the provider's own app displays (Claude
`thinking` text, Codex reasoning summaries), tool names, scrubbed input
summaries (500 characters) and scrubbed result previews (2 KiB); a
credential-reading call shows as hidden. Codex raw reasoning, Claude
`redacted_thinking` and signatures never enter events or op results. At
rest, the attempt's `stdout`, `stdin.jsonl`, `prompt.md` and the message text
hold unscrubbed provider content: 0600 in 0700 directories, retained under §9,
never exported, never in notices, never in a handoff brief unscrubbed
(review SEC-9, P9). Approvals are the exception to display redaction: the
person sees the full input with token-shaped values masked in place, never
truncated or suppressed (review SEC-5; §8).

### States, stops, ambiguity

**D-12. States are the provider's facts.** Local acknowledgement, provider
acknowledgement and turn completion are separate:

| State | Meaning |
|---|---|
| `queued` | Durably accepted; waiting behind the conversation's current turn |
| `waiting` | Its turn job waits for admission (capacity, lease, workspace, route), or the message waits to be dispatched or re-admitted (an external writer, a deferral) |
| `starting` | An attempt is reserved or starting; the provider has not acknowledged the message |
| `running` | Acknowledged: Claude `command_lifecycle {command_uuid:<id>, state:"started"}` when `system/init.capabilities` has `msg_lifecycle_v1`, else the replayed user message with our uuid (both verified in a `shouldQuery:false` probe); Codex `turn/start` response with a turn id |
| `approval-needed` | Running with an unanswered approval |
| `complete` | The provider reported success (Claude `result` subtype `success`; Codex `turn.status:"completed"`), even if a stop was requested (recorded as `stop_too_late`) |
| `failed` | The provider reported failure, or the message provably never reached it |
| `interrupted` | The provider reported the turn stopped, after a person's stop |
| `cancelled` | Withdrawn before its job had an attempt |
| `delivery-unknown` | The provider may have it and no terminal evidence exists |

**D-13. Stopping a Claude turn never leaves it resumable by accident.**
Claude documents that SIGTERM leaves the turn unfinished and that the next
`--resume` continues it (headless docs, "Stop a run with SIGTERM"), so every
stop path escalates, each step ending at the first `result`: (1) control
`interrupt`; (2) SIGINT to the provider child through the relay's `signal`
op, which the guardian applies to its own unreaped child, so the pid cannot
have been reused (review IR-3); (3) close stdin through the relay; (4) only
then C-5.6 containment. SIGINT comes before closing stdin because it ends the
turn with a `result` (live probe, `reviews/2026-09-24-live-probes.md`), while
a closed stdin only ends the process once the turn has finished (D-15). The
steps are taken at policy clocks (C-24.7).
`turn.interrupt` records `stop_requested_at` on the message; the job's
cancel request is set only at step 4 (reviews F1, F4, P4). A stop recorded
before the message frame is handed over ends the turn before it is ever
written: the stop is recorded, and the runner hands the frame to the relay,
under the message's lock, and the runner reads the stored stop again under it
just before the handover (`TurnRunner._handover_verdict`, C-24.7), so the
escalation above starts only for a message the relay already holds. A Codex turn stops
with `turn/interrupt`, then containment.

A Claude attempt that ends without a terminal `result` after its message was
acknowledged (killed at step 4, crashed, quarantined) sets the conversation
`blocked_by:"unfinished-turn"`. The next message waits until the person
chooses: *continue it* (the next turn resumes and Claude continues the
unfinished turn) or *leave it* (the next message is sent with a one-line
system note that the previous turn was stopped and must not be resumed). The
choice is person-only and recorded.

**D-14. No re-send after ambiguity.** A message whose delivery is uncertain is
never sent again automatically. Reconciliation, in order: (1) the attempt's
own stdout (acknowledgement events of D-12 mean delivered); (2) the native
transcript after the attempt's recorded `transcript_offset` (Claude: a user
record with our uuid; Codex: a `UserMessage` item with `client_id` equal to
the message id, verified to be persisted in the rollout); (3) otherwise
`delivery-unknown`, blocking only its conversation until the person resolves
it (`message.resolve`, strict `confirm:true`, recorded). Absence is
`not-delivered` only when the process is verified gone, the transcript was
readable, and the relay log shows the user-message frame was not written. A
native session with no record on disk at all (a new Claude session whose
transcript was never created, a Codex attempt with no thread id) counts as
read without the message. That is safe because the relay proof carries it:
the relay logs each frame's intent with fsync before its pipe write (C-26.4),
so a log read whole and consistent with no user-message record proves the
message never reached the pipe.

**D-15. Background work ends with the turn.** Claude keeps `-p` alive after
input closes while a background subagent, workflow or monitor runs, up to
`CLAUDE_CODE_PRINT_BG_WAIT_CEILING_MS` (default 600 000; verified in the
binary). Turns launch with the ceiling at 120 000 and without the tools that
schedule work for a session that no longer exists (`Monitor`, `CronCreate`,
`ScheduleWakeup`, `RemoteTrigger`). Output after the terminal event is
attached to the same message and never changes its outcome; a process still
alive `ceiling + 15 s` after `result` is stopped by the D-13 escalation
(review P3).

### Workspace, identity, settings

**D-16. Workspace.** A conversation is bound to one directory for its life:
an existing session's recorded cwd (C-30.2: that of the transcript copy it
continues), or for a new conversation a directory the
person picks (default: a new git worktree when the directory is a
repository). Turns run in place. Two conversations on one checkout run at
once: each turn holds a row of its own on the folder
(`worktree-turn:<git toplevel or directory>:<job id>`), never the exclusive
`worktree:` lease, which only a detached writer holds (C-24.5, 2026-09-29;
the owner's ruling "nothing should be queued"). Until then they took turns
on `worktree:<git toplevel or directory>` (a lease wait, never a refusal;
review F-06). A directory outside git is allowed. A checkout
on `main` or `master` needs `allow_main`, person-only, settable at creation or
on an existing conversation with confirmation. C-13.2 still binds every
detached job.

**D-17. One writer per native session.** A turn holds `conversation:<id>` and
`native:<provider>:<native session id>` from reservation through finalization
or quarantine. The next message's turn job is submitted only when the
previous one is terminal and has released them (review F9, F-06). Resume,
revive and handoff reservations also check `native:*` and `conversation:*`
(symmetric; review F-08); `_resume_submission` refuses a `turn` source, and
the daemon refuses a resume or revive of a conversation's session at submit
and fails one at admission if its session became a conversation's since.
Conversation-bound sessions, and every session a turn ran, are not the
sessions kit's: never listed, nudged, revived, cold-swept or handed off
(`sessions state` reports them as `conversation_sessions`), whichever case
either side spells a UUID in (`registry.is_conversation_session`, and
`store.native_any_case` for a binding or a turn attempt's record). A turn's own
`SessionStart` hook wakes nothing, and its `SessionStart` and
`UserPromptSubmit` hooks surface only notices that name a job: the completion
of work the conversation dispatched reaches its next turn, and a `ping` or a
nudge does not (C-26.13). An
external writer (a live pid in `~/.claude/sessions/*.json` naming the session,
its UUID compared in lower case on both sides, that carries no Subfleet markers
and is not a recorded owned identity) makes a turn wait `external-writer`,
shown in the app ("open in the Claude app; close it there to continue here"),
not a refusal. It is a dispatch wait, not an admission one: Claude's is checked
when a message is dispatched (`ConversationService._hold_for_writer`; no job is
made while it lives) and again when its attempt starts, since a job can wait in
admission while the Claude app takes the session, and admission holds nothing
for it: `_writer_check` records the answer in the attempt's
`held_by.json` before anything is written (a replay reads it back), and a held
attempt ends before `initialize` as `external-writer`, which re-admits the
message. That re-admission never counts toward the three a failing provider
gets, then or when a later failure is counted (`reconcile.ownership_wait`
reads each earlier attempt's `turn.json`); a Codex one (seen only by starting a
provider) waits 30 s between tries.
A registry row holds its session only while its pid's start time equals the
row's `procStart` (a reused pid holds nothing), and when `ps` cannot answer; a
row without `procStart` (older Claude Code) holds it while its pid runs a Claude
executable (`catalog._outside_claude`).
A conversation the legacy import holds (`legacy_hold`, C-30.4) gets no
turn: nothing is dispatched, bound or re-admitted, a queued turn job waits at
admission (`conversation-blocked`), and a turn that kept running across the
restart is stopped when the daemon adopts it. If the relay log does not show
its message handed over, the runner is stopped before it replays any output,
so the message is never written (`TurnRunner.withhold`), and it is re-admitted
(`readmit:legacy-owner`, which uses up no re-admission) once the hold lifts,
unless a person had asked to stop it; until then a person may still withdraw
it (`message.cancel`, `turn.interrupt`) as any waiting message with no job
bound (C-24.7). A withdrawal records the person's stop in the transaction
that withdraws the message (`ConversationStore.withdraw`), so a runner
admission started for a job made meanwhile never writes it, and a withdrawal
that loses to the job's binding records none, so the refused cancel stops
nothing. Admission also cancels a turn job whose message has settled
meanwhile (`message-settled`), and holds one whose manifest cannot be read on
its own (`conversation-blocked`), never failing the pass. To a client the hold
is a block: a view's `blocked_by` is `legacy-owner` while only the hold is set.

**D-18. Handoffs are labelled.** Moving a conversation to the other provider,
or out of a Codex home it cannot run in, creates a new conversation whose
first message is a continuity brief (`sessions/handoff.py`, scrubbed,
bounded), recording `handoff_from` (provider, native id, transcript path,
brief SHA-256). The app labels it "handoff from …".

The op is `conversation.handoff` (§5). Its source is a conversation or a
native session (a native session a conversation already holds hands off as
that conversation). The brief is read from the source's own history: a Claude
transcript by `sessions/handoff.py` `build_brief`, a Codex rollout by
`conversations/codex_brief.py`, both under C-23.14's scrub rules and
C-23.36's caps; the handler runs on the bounded file pool and never runs git,
so the brief's repository section says the state was not collected (C-25.3).
The new conversation has origin `handoff`, no native session until its first
turn opens one, the target's provider and settings, and the source's workspace
unless the request names another. Its first message (origin `handoff`) is the
brief; the source's pending messages follow it in their order (review IR-28):
each person message still `queued` with no job, or `waiting` on a job that has
no attempt, is withdrawn from the source (`cancelled`, reason
`handed-off:<new conversation>`) under the guard `message.cancel` uses (§4)
and re-queued in the new conversation with a new id, the target's settings and
the same text and attachments. A failover continuation is withdrawn and not
carried (it would resume the source's work beside the handoff); an unblock
note stays queued in the source, where it still guards the next turn. A source
with a live turn (a message `starting`, `running`, `approval-needed` or
`delivery-unknown`, a waiting message whose job has an attempt, a turn job not
yet terminal, its `conversation:` lease held, or a quarantined attempt) is
refused and nothing changes.

The handoff prepares its files first: texts are read and published and
attachments checked before any cancellation, with no new conversation yet
visible. If a waiting message has a job to cancel, the source is then fenced
with `blocked_by='handoff:<request id>'`; the dispatcher skips it, so messages
behind that waiting message cannot run first. Each job is cancelled in the
job store only while it has no attempt (review IR-2), with the handoff's
request id on the audit event. The new conversation, its messages, every
source withdrawal and the fence lift commit in one conversation-store
transaction. If the source changed, including a claim the plan did not
expect, that transaction fails without moving anything.

On failure, prepared files are discarded. Messages whose jobs this handoff
cancelled return to `queued` in their original positions, with no job bound
and the next `turn_seq` so dispatch creates a new job. Restoring those
messages and lifting the fence is one conversation-store transaction. If
cleanup fails, the control loop retries the lift; its first pass after a
daemon restart also lifts stale fences before dispatch. A handoff still
running in this daemon keeps its fence. A retry restores any messages
cancelled by that request before making its plan, even if the cancellation
predates fencing, so a crash cannot make the retry omit them. The same
request id returns the same handoff; another request under that id is exit 2
`request-id-conflict`. The source keeps its rows and its native session.

**D-19. Model identity.** Claude settings store the `initialize` catalog's
`value` (for example `opus`, `opus[1m]`, `claude-fable-5-1[1m]`); the expected
served id is that entry's `resolvedModel` with any `[1m]` suffix removed;
`system/init.model` is compared after removing `[1m]`; assistant messages
with model `<synthetic>` are excluded from the check and classified as API
errors. Effort is validated against the chosen entry's
`supportedEffortLevels`; an entry without them accepts none (review P6).
Codex settings are validated against `model/list` for the lane's account
(model, `supportedReasoningEfforts`, Fast = `serviceTiers` id `priority`).
A probe of Claude Code 2.1.280 (2026-09-24) listed only `default`,
`opus[1m]`, `claude-fable-5-1[1m]`, `sonnet` and `haiku`; there is no bare
`opus` or `fable` value. So a Claude model may also be a model id (which
`--model` accepts): the driver then uses the first entry that resolves to the
model admission routed the turn to (`model_ref`), and Fast additionally needs
that entry's `supportsFastMode`. A Codex turn always asks for the routed model
id; Codex has no aliases. Each driver reports its catalog once per turn and
the service merges it into `conversations/models.json`, which `models.list`
reads: per model id, the values that name it (`default` excluded), efforts,
Fast and image input, with the lanes that reported them. The lane's claimed
account is its email label, compared with `initialize`'s `account.email`;
lane `identity` is uuids that no turn protocol reports.
Fast is independent of model and effort on both providers, and bills
differently: Codex `serviceTier:"priority"` draws on plan limits; Claude
`fastMode` draws on usage credits (code.claude.com fast-mode docs), so the
composer labels Claude Fast "bills usage credits", asks once per conversation,
and routes a Fast turn only to lanes last seen with Fast available; a served
Fast state that differs from the request is a visible `served` warning
(review U-F9). Verified: the no-auth fallback catalog lists `priority`
("Fast") per model.

The pickers read `models.list`, built from policy `models` joined with a
per-provider catalog persisted by the drivers after each `initialize` or
`model/list` (and lane homes' `models_cache.json`). `message.submit`
validates against it; a value not yet observed is accepted as `unverified`
and the driver checks it before the message is sent (review U-F8).

**D-20. Clarifying questions are approvals.** Claude's AskUserQuestion reaches
the host as `can_use_tool` with `requires_user_interaction`; it becomes an
approval of kind `question`, the app renders the questions and options, and
the answer is `allow` with `updatedInput` equal to the original input plus
`answers` (the only input change Subfleet ever makes; review P5). An answer
may be one of the offered labels or the person's own text.

### Client and catalog

**D-21. The app is a client of an explicit endpoint.** It talks to
`<SUBFLEET_HOME or ~/.subfleet>/daemon.sock` using protocol v1 and the new
ops after a `capabilities` check; never runs `~/.local/bin/subfleet-local`,
reads `~/chief-of-staff/state/subfleet`, starts a broker, or falls back to
v1. A development build uses bundle id `org.maxghenis.subfleet.dev` and
refuses `~/.subfleet`.

**D-22. The outbox keeps order.** The app journals every mutating op with its
idempotency key before sending it, including `conversation.create` (keyed by
a client draft id). Per conversation at most one `message.submit` is
outstanding, sent in journal order, and each carries `after_message_id` (the
client's previous message in that conversation, or null); the daemon refuses
`out-of-order` (exit 2) until the predecessor is committed. A journaled send
that has no receipt can be withdrawn locally only after a `message.status`
lookup shows the daemon never received it (review F10).

**D-23. Catalog runs out of process.** Discovery of existing native sessions
runs as `python -m subfleet.conversations.catalog`, started by the daemon every
60 s and on request, capped at 20 s wall clock per run, writing
`catalog.json` atomically with titles and first prompts passed through the
scrubber. It indexes every session, not a recent slice: a (path, size, mtime)
cache means a run re-reads only what changed, and a first build that needs
several capped runs publishes `complete:false` until done. Exclusions come
before any limit: Claude lane runs (`headless_transcript`, and the daemon's
attempts' native ids); Codex rollouts whose `session_meta` source is `exec` or
a subagent. `conversation.list` pages newest first and `query` matches title,
cwd and first-prompt preview across the whole index (review U-F5). The daemon
never scans the Claude projects tree or Codex session trees on a request or
control thread.

**D-24. One feed, one focused poll, and notifications.** The app long-polls one
global `conversation.watch` (a compact change feed: conversation, message,
state, pending approvals) and `conversation.events` only for the focused
conversation. A row whose `state` is null says something else about its message
changed (an approval asked or answered, or its turn's end snapshot recorded,
D-25) and carries no kind: the app fetches that message again. Both polls run
on a dedicated pool, `subfleet-poll`, with a thread for every connection the
daemon may hold (C-16.7), and at most one of each per client; the `requests`
pool that `message.submit` and the session hooks use is never held by a poll
(review U-F3). A turn that completes, fails, needs approval, or becomes
`delivery-unknown` while its conversation is not on screen posts a local
notification, once the app has its feed baseline; the Dock badge counts pending
approvals. The focused conversation is on screen only while the app is active,
its main window is visible (neither closed nor miniaturized nor wholly covered)
and holds the key window (itself, or a sheet or child window of it), and the
displays are awake in an active login session. Focus alone is not enough: it
stays set while the person works in another app or has closed the window, the
commonest wait (send, switch away, wait for the outcome). The key window
matters because the menu bar panel, while it is key, makes the app active
without raising the main window. `UIModel` reads that flag from AppKit and
CoreGraphics as the app is activated or left and as a window or the session
changes, and reads it all again before it folds each feed page and before a
notification arriving while the app is frontmost is shown; until it knows, a
conversation counts as not on screen. An approval is announced when the feed's
count of a conversation's pending approvals rises over the feed's own last
count, never over the count `conversation.list` or `approval.list` last gave,
which could land first and hide the rise; a conversation the feed has not
reported starts, at the baseline, from the list's count. A notification carries
its conversation and its kind; a tool approval's also carries the one request
it advertises, for its Allow once action (C-29.9). Clicking it, or choosing
Allow once, opens the main window on that conversation, and an approval's
brings the conversation's oldest waiting card into view (C-27.5) while one
still waits. A response that comes before the app has its first conversation
list and feed baseline (the click that launched the app) waits for them, and is
dropped if the person opens something else or starts a conversation meanwhile;
with the daemon's endpoint refused there is nothing to open. A click that
replaces the focused conversation closes an approval request open in it, so an
answer never goes to a conversation the window no longer shows. The model's
notification delegate, the only one, is set before launch ends, as the system
requires for the click that launched the app to reach it. While the app is
frontmost the system shows a notification only if the app asks. The app asks
for every one whose conversation is still not on screen: for another
conversation the window shows at most a sidebar badge (a count of waiting
approvals, a turn no longer running), for the focused one with the main window
closed or miniaturized it shows nothing, and each kind is something the person
acts on.

**D-25. Changes are shown per turn and per conversation.** At the start and
end of each writable turn (any permission but `read-only`) in a workspace that
is a git checkout with a commit, the daemon writes the working tree as a tree
object through a temporary index (the C-6.8 fast snapshot,
`salvage.working_tree`), creating no ref and leaving HEAD, the real index and
the files alone. The start snapshot is the one admission already takes for
every writable job and keeps as the attempt's `baseline_tree`; the end one is
taken at finalization, before the turn's leases are released, so no other
writer's work lands between the turn and it (`daemon._turn_trees`, receipt
`<attempt>/trees.json`, also copied into the attempt's evidence as
`turn_trees` with HEAD before and after). A quarantined turn gets its end
snapshot when it is confirmed dead; a forced release with writers still live
records that it has none. While git fails transiently, the end is tried at
most three times in one daemon run (the first try and two by the finalization
worker, whose count a restart starts again), and once when a quarantine is
released, since nothing offers an operator's request again; then the failure
is recorded and finalization goes on without an end snapshot. The
conversation store keeps both per attempt (`turn_trees`, §3), so a diff
outlives the turn job's retention, and recording the end writes one
`conversation.watch` row for the message with `state` null (D-24).

`turn.diff` compares a message's latest turn attempt's start and end snapshots
(the attempt recorded last, which C-24.5's one turn at a time makes the one
that ran last; `started_at` has whole seconds, and a re-admitted message's two
attempts can share one); before the end snapshot exists it compares the start
with the working tree now and says so (`to.live: true`). `conversation.diff`
compares the start snapshot of the conversation's first writable turn with the
working tree now, so it also shows what the person changed between turns,
which a finished turn's `turn.diff` leaves out. A `to` that is the working
tree now lists the nested repositories with no commit its snapshot left out
(`to.skipped`, C-13.1), which the diff cannot show, and the Changes pane says
so; a stored end's list is in the turn's receipt and evidence. Conversations
share folders (D-16), so neither claims one conversation made what it shows:
each carries `shared`, the other conversations whose turns wrote in the folder
while this turn ran (or since the conversation's first turn), which the Changes
pane names above the diff (C-26.14, 2026-09-29). Both run on the file pool
`conversation.history` uses (C-25.3), read git's plumbing (`diff-tree` with no
external diff driver or textconv filter), and return at most 1,000 files and
512 KiB of unified diff, cut at a line with `truncated: true`; the bound is on
the text returned, measured again after decoding (a byte that is not UTF-8
becomes U+FFFD, three bytes) and scrubbing; the stats count every file (only
when git's file listing itself passes 4 MiB do they count what it listed, with
`complete: false` and `files_truncated: true`). `path` names a file or a
directory. The diff text passes the handoff scrubber (C-25.5), after a pass of
its own: the scrubber redacts a private key only between its BEGIN and END
lines, and a diff can show part of a key without one of them (a hunk whose
context reaches into the key, the 512 KiB cut, or a hunk header, where git
repeats the nearest line above the hunk that starts with a letter). That pass
replaces the key's lines, and runs of lines shaped like a key's body, in
place, so each hunk keeps its line counts. The handoff scrubber then runs on
each line by itself, a hunk's line without its `+`, `-` or space prefix: its
header rule starts at a line's beginning and its token, JWT and base64 rules
look behind a value for a character a value may hold, so a prefix would hide
an `Authorization:` value or a removed token, or be taken into an added line's
base64 run. A result with
nothing to compare has the same shape with `available: false` and a reason:
`no-turn`, `read-only-turn`, `no-snapshot` (not a git checkout with a commit),
`snapshot-failed`, `snapshot-pruned` (the snapshots are unreferenced objects,
which git prunes after `gc.pruneExpire`, two weeks by default), or
`workspace-gone` (git can no longer open the workspace as a checkout: it was
moved or removed, a removed linked worktree for example, although the
repository may still hold the snapshots). Implemented in
`subfleet/conversations/diff.py`.

The app shows a Changes pane with Reveal in Finder and Open in editor, and
never commits, pushes or merges. A worktree conversation offers explicit
"Open PR" and "Remove worktree" (refused while dirty) (review U-F13).

**D-26. Detached work keeps its own place.** Turn jobs carry `kind` in
`status.json` and `list`; the menu panel groups them by conversation ("3
conversations active, 1 needs approval") apart from detached jobs, and the
Runs view defaults to non-turn jobs (`list` and `runs` leave turns out
unless asked; `status.json` shape in §12). The app keeps a Compose view for
detached jobs (task, tier, workspace, optional model pin, Fast, sandbox) with
a preview through `submit {dry_run:true}` (lane, model, rejected lanes and
why), dispatch through `submit`, and `why` for waiting jobs (review U-F14,
U-F15).

**D-27. Per-account windows include model scopes.** `status.json` publishes
per Claude account the five-hour, weekly and every model-scoped weekly window
(including Fable) with percent, reset time and evidence label, from
`provider` and `stale-provider` readings only (C-9.1), plus a Claude
`earliest_reset` (review U-F7). Windows are keyed by scope and window, so a
model-scoped window never replaces the account window (§12, review IR-34).

## 3. Data model

`conversations.sqlite3` (D-4), schema version 2, created on first use. An
older store is carried forward in place, one numbered step at a time in one
transaction, as the main store is (C-3.1); a store newer than the build is
refused. Version 2 added `turn_trees` (D-25). The listing below is the design's
core; `subfleet/conversations/store.py` is the full schema (it also keeps a
`changes` feed for `conversation.watch` and a conversation `request_id`).

```sql
CREATE TABLE conversations (
  conversation_id   TEXT PRIMARY KEY,         -- "cv-" + 26-char ULID
  provider          TEXT NOT NULL CHECK (provider IN ('claude','codex')),
  native_session_id TEXT,
  title             TEXT,
  workspace         TEXT NOT NULL,
  workspace_kind    TEXT NOT NULL CHECK (workspace_kind IN ('in-place','worktree')),
  allow_main        INTEGER NOT NULL DEFAULT 0,
  lane_id           TEXT,                     -- Codex: the home holding the thread
  settings_json     TEXT NOT NULL,            -- {model, effort, fast, permission, auto_continue}
  origin            TEXT NOT NULL CHECK (origin IN ('new','native','handoff','legacy')),
  handoff_from_json TEXT,
  worktree_json     TEXT,                     -- a worktree conversation's {path, branch, source, repository, base}
  blocked_by        TEXT,                     -- unfinished-turn | delivery-unknown | quarantined-turn
  legacy_hold       TEXT,                     -- the legacy import's hold and its reason (C-30.4)
  created_at TEXT NOT NULL, updated_at TEXT NOT NULL, archived_at TEXT,
  UNIQUE (provider, native_session_id)
);
CREATE TABLE messages (
  message_id        TEXT PRIMARY KEY,         -- client UUID, canonical lowercase
  conversation_id   TEXT NOT NULL REFERENCES conversations,
  seq               INTEGER NOT NULL,
  after_message_id  TEXT,
  origin            TEXT NOT NULL,            -- person | failover | unblock-note | tombstone | handoff
  continues         TEXT,                     -- failover: the original message id
  digest            TEXT NOT NULL,
  text_path         TEXT NOT NULL,            -- conversations/<cv>/messages/<id>.md
  attachments_json  TEXT NOT NULL,
  settings_json     TEXT NOT NULL,
  state             TEXT NOT NULL,
  state_reason      TEXT,
  turn_seq          INTEGER NOT NULL DEFAULT 0,  -- n in request id turn:<id>:<n>
  job_id            TEXT,                     -- main-store job; repaired from request ids
  turn_ref          TEXT,                     -- Claude uuid acknowledgement / Codex turn id
  served_json       TEXT,                     -- lane, account label, model, effort, fast state
  stop_requested_at TEXT,
  resolution_json   TEXT,
  created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
  UNIQUE (conversation_id, seq)
);
CREATE TABLE approvals (
  approval_id       TEXT PRIMARY KEY,
  message_id        TEXT NOT NULL REFERENCES messages,
  attempt_id        TEXT NOT NULL,
  provider_request_id TEXT NOT NULL,
  kind              TEXT NOT NULL,            -- tool | question | command | file-change | permissions
  request_path      TEXT NOT NULL,            -- the exact provider request, 0600
  request_sha256    TEXT NOT NULL,
  display_json      TEXT NOT NULL,
  options_json      TEXT NOT NULL,
  nonce             TEXT NOT NULL,
  state             TEXT NOT NULL CHECK (state IN ('pending','answered','withdrawn')),
  decision_json     TEXT, created_at TEXT NOT NULL, answered_at TEXT,
  UNIQUE (attempt_id, provider_request_id)
);
CREATE TABLE attachments (
  sha256 TEXT PRIMARY KEY, media_type TEXT NOT NULL, bytes INTEGER NOT NULL,
  path TEXT NOT NULL, created_at TEXT NOT NULL, last_used_at TEXT NOT NULL
);
CREATE TABLE attempt_marks (
  attempt_id TEXT PRIMARY KEY, stdout_offset INTEGER NOT NULL, stdin_seq INTEGER NOT NULL,
  compacted INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE events (
  seq INTEGER PRIMARY KEY AUTOINCREMENT,
  conversation_id TEXT NOT NULL, message_id TEXT, attempt_id TEXT,
  source TEXT NOT NULL, position TEXT NOT NULL, ordinal INTEGER NOT NULL,
  kind TEXT NOT NULL, data_json TEXT NOT NULL, ts TEXT NOT NULL,
  UNIQUE (attempt_id, source, position, ordinal)
);
CREATE TABLE floors (conversation_id TEXT PRIMARY KEY, compacted_through INTEGER NOT NULL);
CREATE TABLE turn_trees (                     -- schema 2 (D-25), one row per turn attempt
  attempt_id TEXT PRIMARY KEY, message_id TEXT NOT NULL, conversation_id TEXT NOT NULL,
  workspace TEXT NOT NULL, writable INTEGER NOT NULL,
  head_before TEXT, start_tree TEXT,          -- at admission: the attempt's baseline_tree
  head_after TEXT, end_tree TEXT,             -- at finalization, leases still held
  error TEXT, started_at TEXT NOT NULL, ended_at TEXT
);

CREATE TABLE legacy_sessions (              -- the sessions the last legacy pass held (C-30.4)
  session_key TEXT PRIMARY KEY,             -- "<provider>:<native id>", or "*" for every session
  reason TEXT NOT NULL, recorded_at TEXT NOT NULL
);
```

Driver output is persisted in batches: at most one transaction per attempt
per 250 ms or 64 KiB, which also advances `attempt_marks`; the events
long-poll is woken per batch (review F-09). When an attempt is terminal and
its message terminal, its `text.delta`/`thinking.delta` rows are deleted in
one transaction that sets `floors.compacted_through` to the highest sequence
number removed (review F6, IR-6; C-25.4 says when).

A turn job in `state.sqlite3` is an ordinary `jobs` row with `kind='turn'`,
`request_id='turn:<message id>:<n>'`, `in_place=1`, `max_attempts=1`,
`parent_job_id` NULL, `name='turn-<conversation id>'`, and a `manifest.json`
`turn` block naming the conversation and message. Its payload digest is the
message digest (not HEAD or the policy hash).

## 4. Dispatch

The dispatcher runs on the control loop's worker pool. For each conversation
whose lowest-seq live message is `queued`, and whose previous turn job is
terminal with its leases released, it:

1. looks up `jobs.request_id = 'turn:<id>:<turn_seq>'`; if present, binds it;
2. otherwise claims the message (`queued` → `waiting`, reason `dispatching`)
   in one conversation-store transaction, publishes `prompt.md` and
   `manifest.json`, inserts the job row in one main-store transaction, then
   binds `messages.job_id` in one conversation-store transaction. A submit
   refused before any provider saw the message returns a claimed message to
   `queued` and offers it again after 5 s.

A crash between the transactions is repaired on the next pass: a `waiting`
message with no job bound is bound to its job (step 1) or submitted again.
The claim is what makes a withdrawal of a `queued` message safe: the
withdrawal and the claim are transactions on one store, so a withdrawn
message never gets a job, and a claimed one is withdrawn only through its
job's guard below. The dispatcher skips a conversation while a handoff of it
runs.
`turn_seq` increments for a failover continuation, which is a new message,
and when a handoff restores a message whose job it cancelled (D-18), so no
message ever has two live turn jobs.

`message.cancel` withdraws a `queued` message in the conversation store; for
a `waiting` message it sets the job's `cancel_requested_at` in a main-store
transaction guarded by "no attempt row exists", and marks the message
`cancelled` only if that guard held (review F3). A message claimed but not yet
bound to a job is refused with `dispatching` (try again). `_launch` re-reads
the cancel flag inside the `attempt.starting` transaction and releases the
gate only if it is still null. `conversation.handoff` withdraws pending
messages under the same two guards (D-18).

## 5. Wire protocol additions

All new ops are protocol `v: 1`; `PROTOCOL_VERSION` does not change. Errors
use `Exit` codes and `ok:false`. Handlers validate, write at most one
transaction per store, wake the control loop and return; none waits on a
provider, a probe, `ps`, git, or a catalog scan, except the two diff ops
(D-25) and `conversation.create`, which cuts a worktree conversation's worktree
with git (D-16); those three run on the file pool with `conversation.history`
and `attachment.add`, never on the pool the other ops use (C-25.3). Person-only
ops (D-8) are marked †.

| Op | Arguments → result |
|---|---|
| `capabilities` | `{}` → `{protocol:1, daemon_version, conversation_schema:1, capabilities:[…], limits:{…}, codex_writable}`. A daemon without it answers "unknown op"; the client then sends no conversation op. `conversation_schema` versions the ops' shapes, not the store (§3): an added op is a capability (`diff.v1` for the two diff ops, with `limits.diff_bytes` and `limits.diff_files`; `runs.v1` for `conversation.runs`; `conversation.status.v1` for the read-only focused refresh), not a new schema. |
| `conversation.list` | `{provider?, query?, limit?, include_catalog?}` → `{conversations:[Conversation], catalog:{generated_at, complete, items:[CatalogItem], state, age_s, stale_after_s, refreshing}}`; conversations include `last_activity`, the later of `updated_at` and their native transcript mtime from the last catalog run, sorted descending before applying `limit`; no transcript scan. `state` is `absent`, `unreadable`, `stale` or `fresh` (C-30.1) |
| `conversation.status` | `{conversation_id}` → `{conversation, message_ids}` in sequence order, including queued and settled identities. Advertised as `conversation.status.v1`. Read-only: reads state and identities only; no transcript or message bodies. The app fetches unknown and changed receipts with `message.status` before publishing a focused page. |
| `conversation.open` | `{conversation_id}` or `{native:{provider, session_id, home?}}` → `{conversation, messages (latest 50), events_cursor, pending_approvals}`. Opening a native session creates its row once, applying D-9's mapping. |
| `conversation.create` | `{request_id, provider?, workspace?, workspace_kind?, allow_main†, title?, settings}` → `{conversation, created}`; omitted provider means Claude, and an empty/omitted workspace means a private scratch folder stable by request id. Ask, Accept edits and Bypass in an in-place repo on `main`/`master` require `allow_main`; Claude Bypass is writable for protected-folder checks, including handoff (C-26.10). A worktree conversation's `conversation.worktree` is `{path, branch, source, repository, base, created_at}`. |
| `workspace.check` | `{workspace?, provider?, permission?, workspace_kind?, allow_main?}` → `{ok, reason, fix, workspace}`; read-only folder admission using create's C-26.10 and C-13.2 checks, on the file pool. An empty/omitted workspace previews scratch without creating it; omitted provider means Claude. Advertised as `workspace.check.v1`: only a ready daemon known to lack it skips the preview and lets create decide. Until readiness is established, Start is disabled with a reason; folder validation resumes when the daemon is ready. |
| `conversation.settings` | `{conversation_id, settings, confirm_widen?†}` → `{conversation}`; widening is person-only |
| `conversation.rename` | `{conversation_id, title}` → `{conversation}`; a person's title takes precedence over generated titles. |
| `conversation.unblock` † | `{conversation_id, choice:"continue"|"leave", confirm:true}` → `{conversation}` |
| `conversation.history` | `{conversation_id, before?, limit?}` → a page of the native transcript, newest first, scrubbed (D-11); it reads at most 4 MiB of rows below its cursor (or one larger row, up to 68 MiB: the cap plus 64 MiB) and 8 MiB past it for results, and `next_before` is null once the file's first row is reached (C-29.8) |
| `conversation.events` | `{conversation_id, after, limit?, wait_s?}` → `{events, next, reset, floor}`; long-poll ≤ 50 s; page ≤ 256 KiB; `reset:true` exactly when `after` < the floor |
| `message.submit` | `{conversation_id, message_id, after_message_id, text, attachments:[sha256], settings}` → Receipt; same id + digest returns the stored receipt; different digest exit 2 `message-id-conflict`; unknown predecessor exit 2 `out-of-order` |
| `message.status` | `{message_ids}` → `{messages:[Receipt]}` |
| `message.cancel` | `{message_id}` → Receipt (§4) |
| `message.steer` † | `{message_id, into?}` → Receipt, including `steered_into`; advertised as `steer.v1`. A queued message joins the named running host, subject to C-24.9. |
| `turn.interrupt` | `{message_id}` → Receipt (D-13) |
| `message.resolve` † | `{message_id, resolution:"not-delivered"|"delivered", confirm:true}` → Receipt |
| `approval.list` | `{conversation_id?}` → `{approvals:[{approval_id, message_id, kind, display, options, created_at, state, request_id}]}` (no nonce; `request_id` is the provider's, as its `approval.requested` event carries it, C-27.5) |
| `approval.get` † | `{approval_id}` → `{approval, request (masked in place), request_sha256, nonce}` |
| `approval.respond` † | `{approval_id, nonce, request_sha256, decision, answers?, message?}` → `{approval, receipt}` |
| `attachment.add` | `{path, sha256?}` → `{sha256, media_type, bytes}` |
| `catalog.refresh` | `{}` → `{requested, running, generated_at}` |
| `conversation.watch` | `{after, wait_s?}` → `{changes:[{seq, conversation_id, message_id, state, state_reason, pending_approvals}], next}`; `state_reason` says why a message waits, so a hold shows without a second open; `state` is null on a row that reports no state change (an approval asked or answered, or a turn's end snapshot recorded), after which the client fetches that message again (D-24) |
| `conversation.runs` | `{conversation_id, limit?}` → `{runs:[{job_id, name, kind, state, task, tier, sandbox, wait_reason, created_at, started_at, finished_at, out_path, workdir, lane_id, model_served, model_requested, attempt_state, attempts}]}`: the detached jobs whose caller is the conversation's native session (a Claude turn's tools carry it), turn jobs excluded, lane and model from the latest attempt; the app shows the live ones under the header and all of them on click |
| `models.list` | `{provider}` → `{models:[{short, id, value, values, efforts, default_effort, fast:{supported, billing}, image_input, observed_at}], default_models:{provider:model_id}, source}` (D-19); first-use Claude defaults to `claude-opus-5-5`; Codex follows the fleet policy's hard-tier Codex model (shipped policy: `gpt-6-astra`). When no active hard-tier choice exists, the daemon selects the first active unscoped model, or the first active model if all are scoped. The loaded policy's `retired` map excludes models by alias or id; Astra remains active in the shipped policy. Auto uses Claude unless Codex has a ready lane and Claude has none. |
| `turn.diff` | `{message_id, path?}` → `{message_id, conversation_id, available, root, path, from:{tree, head, message_id, at}, to:{tree, head, live, at, skipped?}, files:[{path, status, additions, deletions, binary, from?}], files_truncated, stats:{files, additions, deletions, complete}, diff, truncated, scrubbed, shared:[{conversation_id, title, message_ids, from, to}]}`; `status` is `added`, `deleted`, `modified`, `renamed` (with `from`), `type-changed` or `copied`; counts are null for a binary file; `path` names a file or a directory (every changed file under it) relative to `root`, the checkout's top level, and a path with a `.` or `..` part or a leading `/` is exit 2; with `available:false`, `reason` and `detail` instead of `root`, `path`, `from` and `to`, and empty lists (D-25) |
| `conversation.diff` | `{conversation_id, path?}` → as `turn.diff` without `message_id`; `from` is the conversation's first writable turn's start, `to` the working tree now |
| `conversation.handoff` | `{request_id, from:{conversation_id} or {native:{provider, session_id, home?}}, to:{provider, settings, workspace?, title?, allow_main?†}, confirm_widen?†}` → `{conversation, created, brief: Receipt, moved:[Receipt], withdrawn:[message_id], handoff_from}` (D-18). A target above Ask or on main is person-only, as `conversation.create`. Refusals: `live-turn` and `source-changed` (exit 2, nothing changed; send again), `no-history`, `request-id-conflict` (2), `lane-run` (7). |
| `conversation.wake` | `{request_id, session_id?, calling_job?, runs?, prs?, at?, note?}` → `{request_id, kinds}`; registers the calling conversation's wake triggers, idempotent by request id (Continuation amendment below). Advertised as `wake.v1`. |
| `suggestion.create` | `{request_id, title, tldr, brief, workspace?, worktree?, provider?, model?, session_id?, calling_job?}` → `{suggestion, created, scrubbed}`; proposes a conversation without starting it (C-25.7). Advertised with the other suggestion ops as `suggestions.v1`. |
| `suggestion.list` | `{conversation_id?, suggestion_ids?, limit?, closed_limit?}` → `{suggestions, open, limits, watch_seq}`; read-only, with full briefs for named IDs (C-25.7). |
| `suggestion.start` † | `{suggestion_id, permission?, confirm_widen?}` → `{suggestion, conversation, message, created}`; starts the proposed conversation with its brief (C-25.7). |
| `suggestion.dismiss` † | `{suggestion_id}` → `{suggestion, changed}`; closes an open proposal (C-25.7). |
| `suggestion.withdraw` | `{suggestion_id, session_id?, calling_job?}` → `{suggestion, changed}`; its creator withdraws an open proposal (C-25.7). |

Receipt: `{message_id, conversation_id, seq, origin, state, state_reason,
created, settings, served, stop_requested, updated_at, job_id}`. `job_id` is
null during an unbound dispatch claim and names the durable job once bound.

Event kinds: `status`, `accepted`, `served`, `text.delta`, `text`,
`thinking.delta`, `thinking`, `tool.started`, `tool.completed`, `diff`,
`approval.requested`, `approval.resolved`, `limits`, `error`,
`turn.completed`.

Decisions accepted by `approval.respond`: `allow`, `allow-session`,
`allow-turn`, `deny`, `cancel-turn`, `answer` (with `answers`), each only when
the approval's `options` list it (review P8). Codex `acceptForSession` is
labelled "for the rest of this turn" unless Stage 3 shows it survives
`thread/resume` in a new process (review U-F17).

## 6. Guardian control relay

As D-2. Launch: `python -m subfleet.guardian … --control-socket
<state>/run/<16 hex>.sock --relay-peer-lock <state>/daemon.lock -- <argv>`.
The socket is bound before `start.json` names it (`control_socket`). The
daemon resends a frame after reconnecting with the same number and content;
`conflict` or `failed` moves the turn to reconciliation (D-14).

## 7. Provider turn drivers

`subfleet/conversations/claude_turn.py` and `codex_turn.py` (pure, D-3).

**Claude.** Command (all flags verified in 2.1.280; `--permission-prompt-tool`
and `--thinking-display` hidden but registered and accepted):

```
claude -p --input-format stream-json --output-format stream-json --verbose
       --include-partial-messages --replay-user-messages
       --thinking-display summarized
       --model <catalog value> [--effort <level>]
       (--session-id <new uuid> | --resume <native session id>)
       <permission flags, D-9>
       --disallowedTools Monitor,CronCreate,ScheduleWakeup,RemoteTrigger
       --settings '{"disableAllHooks":false[,"fastMode":true]}'
```

Environment as `ClaudeAdapter.build_launch` (credential only in
`CLAUDE_CODE_OAUTH_TOKEN`) plus `CLAUDE_CODE_PRINT_BG_WAIT_CEILING_MS=120000`.
Frames: `initialize` control request; after its success, the user message
with the message id as `uuid`; `close` after `result`. The `initialize`
response is checked before the message is sent: `account.email` against the
lane's identity (C-10.6), effort against the catalog entry (D-19); its
`fast_mode_state` is recorded. Mapping: `command_lifecycle started` or the
replayed user message → `accepted`; text and thinking deltas (scrubbed a line
at a time); complete blocks, each keyed by its ordinal within its message
because 2.1.280 writes every finished block as its own `assistant` row at
content index 0 while the stream numbers it by API index (so a block is shown
once); `content_block_start` → `status` phase `thinking`, `writing` or
`preparing-tool`, announced on change and never after `result` (thinking the
API omits still shows as thinking); `system` `status` rows → phase
`requesting` (before each API request) or `compacting` (an automatic
compaction, which took 107 s on a 972k-token resume), and `compact_boundary` →
a `compacted` status with its trigger and token counts, which the app shows
as a note; `tool_use` / `tool_result`; `can_use_tool` →
approval (`question` when it is AskUserQuestion); other host requests →
error `control_response` and an `error` event; `rate_limit_event` → `limits`;
model check per D-19; `result` → outcome.

**Codex.** Command: `<verified executable> app-server --listen stdio:// -c
<verified override> [-c features.unified_exec=false]`, `CODEX_HOME=<lane
home>`, API keys removed. Frames: `initialize`; then `initialized`,
`hooks/list {cwds:[cwd]}`, `model/list {}`; then `thread/start` (new) or
`thread/resume {threadId, excludeTurns:true}` with `sandbox:"read-only"`;
then `turn/start {threadId, clientUserMessageId, input:[text, localImage…],
model, effort, serviceTier, approvalPolicy, approvalsReviewer:"user",
sandboxPolicy, cwd}`; `turn/interrupt` on stop; `close` after
`turn/completed`. The thread response's `status.type:"active"` means another
writer (`external-writer`). Every frame validates against the pinned
0.153.3 schema (`tests/fixtures/codex/app-server-0.153.3/`). `item/started`
announces a `status` phase on change: `thinking` for a reasoning item,
`writing` for an agent message, `tool` for any tool item.

**Classification.** A turn attempt is classified from the driver's outcome
and provider-marked evidence (reviews F-01, F-02). Claude uses
`result.errors`, `api_error_status`, synthetic API-error rows,
`rate_limit_event`, stderr, and the absence of `system/init`. The Claude
`result.subtype` can supply the failure reason. A lane closure requires
separate quota evidence. Codex uses `turn.status`, structured JSON-RPC errors and
`account/rateLimits/updated` readings. The exact `codexErrorInfo` kinds
`usageLimitExceeded`, `rateLimitExceeded`, `apiKeySpendLimitExceeded`,
`projectSpendLimitExceeded` and `organizationSpendLimitExceeded` give a limited
outcome with a closure. The runner records the kind alongside the `limited`
flag, including when it recovers from a driver crash. Spend refusals use the
latest valid reached window reset or the guessed hour (C-9.4). Once the active
Codex turn id is known, `turn/started` and `turn/completed` for another
nested `turn.id` are ignored. On failure, the completion's explicit kind
overrides earlier notifications. Failure without a completion kind and idle
settlement use the most recent nonretrying error. Success and interruption
clear provisional Codex quota evidence. An unlisted kind, including
`unauthorized`, `cyberPolicy` or `bioPolicy`, yields an unknown outcome
with its failure reason (C-9.3, C-26.7). A `turn/start` error ends the turn
before acceptance with `limited` for a recognized kind and
`turn-start-failed` for other refusals. Classification and settlement use
the recorded flag when present and the reason on legacy records that lack it.
Claude attests with `ClaudeAdapter.attest` over the attempt's
transcript range. Codex attests by `turn_context.turn_id` in the rollout.
PR #39 (C-9.2, error text only) is a prerequisite for the Claude path.

## 8. Approvals

A provider request becomes one `approvals` row (exact request stored at
`request_path`, 0600), an `approval.requested` event with display fields, and
the message state `approval-needed`, in one transaction. The display
includes every field that changes what is granted: Codex `grantRoot`,
`networkApprovalContext`, requested `permissions`, `kind:"writeStdin"`,
`cwd`, and whether the command runs outside the sandbox; Claude
`blocked_path`, `decision_reason` and the full input. `approval.get` returns
the exact request with token-shaped values masked in place, never truncated.
`approval.respond` must carry the `request_sha256` the person saw.

The conversation card shows the full masked request and offers Allow and Deny
inline. Details remains available for revealing masked values, confirming their
review, and adding a note. A card joins an approval by message and exact provider
request id (`provider_request_id` on approval views), never by tool kind or display
text alone. A notification offers Allow once only for one pending, unmasked tool
request that offers `allow`; the action rechecks its identity and request hash.

AskUserQuestion is an inline card with numbered option buttons (1–9 while its
choices are focused), descriptions and optional previews. `multiSelect` toggles
several choices; Other accepts free text and Skip omits that question. Several
questions step forward and back through preserved drafts and submit once with
one `answers` map keyed by question text; selected labels and Other text join
with comma and space. Skipping every question sends `deny` with a skipped note,
without stopping the turn. Composer messages leave the question pending.

| Provider request | Options | Reply |
|---|---|---|
| Claude `can_use_tool` | allow, deny, cancel-turn | `{"behavior":"allow","updatedInput":<original>}`; deny `{"behavior":"deny","message":…}`; cancel-turn adds `"interrupt":true` |
| Claude `can_use_tool`, AskUserQuestion | answer, deny, cancel-turn | `allow` with `updatedInput` = original + `answers` |
| Claude `can_use_tool`, other `requires_user_interaction` | deny, cancel-turn | |
| Codex command / file-change approval | allow, allow-session, deny, cancel-turn | `accept`, `acceptForSession`, `decline`, `cancel` |
| Codex permissions approval | allow-turn, deny | `{"permissions":<requested>,"scope":"turn"}`, `{"permissions":{}}` |
| Codex user input, MCP elicitation, legacy approvals | none (refused) | `{"answers":{}}`, `{"action":"cancel"}`, `{"decision":"abort"}`, plus an `error` event |

`allow` never adds `updatedPermissions`, execpolicy or network amendments.
Pending approvals survive a daemon restart (re-derived by replay; a
re-announced request is matched by id) and are withdrawn when the turn ends
or a configured `approval_wait_s` stops a turn waiting on a tool approval (D-7).

## 9. Attachments, drafts, retention

- The app keeps drafts per conversation (text, attachments, settings) in
  `~/Library/Application Support/<bundle id>/drafts/`, 0600, written
  atomically after each edit (300 ms debounce), deleted after the receipt of
  the message that consumed it. Pasted images are written there first and
  registered with `attachment.add` on send.
- `attachment.add` opens without following symlinks, requires a regular file
  owned by the daemon's user, at most 20 MiB, PNG/JPEG/GIF/WebP magic,
  copies to `attachments/<sha256>.<ext>` (0600, fsync) through a temporary
  file of its own (a random name, created exclusively and drawn again if
  taken) renamed into place, so adds of the same bytes at once all succeed,
  and re-hashes the copy.
  `message.submit` updates `last_used_at` for each hash in its transaction.
  Retention deletes an attachment row in one transaction that re-checks "no
  non-terminal message references it and last use ≥ 30 days ago", then
  unlinks (review F11). The driver checks size and hash before building
  frames; a missing file fails the message `not-delivered`
  (`attachment-missing`) before any frame is sent. Copies inside attempt
  directories follow job retention.
- Turn jobs have their own retention budget (default 2,000 turn jobs or
  4 GiB). A turn job is pinned while its message is non-terminal or its
  conversation is blocked, and for 14 days after it ends. Pruning copies the
  served facts onto the message row first (they already are, at
  finalization), then removes the job directory and rows; the conversation
  store has no foreign key into the main store.

## 10. Catalog and history

`catalog.json` (D-23):

- Claude: depth-1 `*.jsonl` under `~/.claude/projects`, newest 400 by mtime;
  per file the last `custom-title` from a 256 KiB tail (present in every
  recent transcript inspected: 2,619 records across 25 files), else the first
  real user prompt (160 characters, scrubbed), `cwd` (the workspace the copy
  continues from, `catalog._workspace`, which `conversation.open` uses too, so
  a moved session is shown and judged continuable as it opens, one item per
  session, from its newest copy, the one opened; C-30.2), last
  model and permission mode; lane runs excluded; `live_elsewhere` from the pid
  registry, ignoring Subfleet-owned pids, a UUID compared in lower case.
- Codex: rollouts under every enrolled Codex lane home and under `~/.codex`,
  newest 400 by path date; title from `session_index.jsonl` `thread_name`;
  `continuable` only in lane homes (`~/.codex` threads continue by handoff,
  C-10.3).
- Per-file cache keyed by (path, size, mtime) and, for Claude, the record's
  version (`CLAUDE_RECORD_VERSION`: a record cached before it carried the
  workspace is read again); 20 s cap; `complete:false` when capped.

## 11. Recovery

- Daemon restart: guardians and turn processes keep running (C-5.1); the
  daemon re-adopts attempts as today, repairs message bindings (§4),
  reconnects relays and rebuilds drivers by replay (D-3). Pending approvals
  survive.
- App quit or crash: nothing depends on the app; it reloads drafts and its
  outbox journal and resends unacknowledged ops with their original keys in
  order (D-22).
- A turn process that exits without a terminal event reconciles (D-14) and
  may block its conversation (D-13).
- Daemon rollback: after this release the main store is unchanged (schema 5),
  so any retained release opens it. Before a rollback, drain or cancel every
  queued or live `kind='turn'` job (an older daemon would launch a queued turn
  job in its one-shot mode). `conversations.sqlite3` is ignored by older
  releases and kept.

## 12. Desktop client

Built new in SwiftUI (Max, 2026-09-24). Structure:

- `DaemonClient`: one request per connection over `daemon.sock`, `v:1`,
  unique request ids, 15 s default timeout, `wait_s + 15 s` for
  `conversation.events`; `capabilities` at launch and on reconnect.
- `StatusModel`: the `status.json` decoder the menu panel uses today (kept
  under `SUBFLEET_MODEL_TEST`), extended with `earliest_reset`,
  `reset_credits_remaining` and Claude windows by scope.
- `ConversationStore`: conversations, catalog, per-conversation event loop,
  drafts and outbox journals, approvals.
- Views: sidebar (conversations grouped by recency and workspace, search,
  provider filter, live-elsewhere badges), conversation (Markdown timeline of
  history plus live events, activity strip, approval cards, stop, served
  model/account/Fast chip), composer (Return sends, Shift-Return newline,
  paste and drop images, model/effort/Fast/permission controls, queued
  follow-ups), runs (jobs list, detail, kill), fleet (per-account windows),
  settings.
- Scenes: `Window("Subfleet", id: "main")` and `MenuBarExtra`; `LSUIElement`
  false; an app delegate reopens the window on Dock click; the menu panel
  keeps width 430 and gains an always-present "Open Subfleet" (⌘O).
- A daemon that is down, too old, or reports another schema shows an
  actionable banner; drafts stay editable and the outbox keeps its messages.
- Notifications and badge as D-24; Changes pane as D-25; Compose view for
  detached jobs as D-26; per-account windows including Fable as D-27.
- Status strip per turn with stage timestamps from `status` events
  (admitted, spawned, initialized, resumed, accepted), so time spent waiting
  for capacity, starting the provider, and the model are told apart. While
  the turn is live the strip says where the model is (`Waiting for the
  model`, `Compacting the conversation`, `Thinking`, `Writing`, `Preparing a
  tool call`, or `Running <tool>` while a tool call is open) and
  counts up the seconds since that began: a long think or a slow tool reads
  as work, not as a hang (Max, 2026-09-24: two silent minutes read as broken).
- A waiting message's strip is its `state_reason`, `<kind>: <detail>`, in
  words (C-24.4, 2026-09-29): what admission's last turn pass found (the job
  and conversation holding a lease, closed lanes and their first reset,
  lanes' other reasons), and "Waiting for capacity" only for `capacity:`. A
  message with no reason reads as such, never as capacity: on 2026-09-28
  four messages read "Waiting for capacity" for hours while another
  conversation's turn held their folder.
- A conversation whose Claude session a live process outside Subfleet holds
  (`live_elsewhere` on every conversation view, from the last catalog run if
  it is fresh) shows D-17's words above the composer: open in the Claude app
  or a terminal; close it there to continue here, and a message sent meanwhile
  waits. The wait itself reads the registry at dispatch
  (`catalog.external_writers`: a live pid naming the session whose executable
  is Claude's and whose environment has no Subfleet markers), holds the
  message `waiting` with reason `external-writer: pid <n>`, and looks again
  every 5 s without backoff; a stop withdraws it. `status` phases come from
  provider output alone, each in its line's own `<offset>:phase` source, so a
  replay after a restart stores exactly what the first run stored; after a stop
  the app keeps saying Stopping, and once the provider has answered it says
  Finishing with no clock.
- The live turn's status strip is pinned above the composer, with the
  elapsed time; the strip under each person bubble keeps the words only.
- A pending approval is always within reach (C-27.5). While a card waits the
  pinned strip carries Review, or Review (N) when several do, which opens the
  oldest (by when it was asked); answering it moves Review to the next. The
  strip is shown whenever a card is pending, even when the newest live turn
  has already answered; its Stop shows only when it has something to act on.
  A card is joined to its approval by the provider's request id, which both
  the `approval.requested` event and the daemon's view carry; a card the view
  made first moves, when its event arrives, to where the request came. A card whose
  message has ended, or whose delivery is unknown, is withdrawn: the daemon
  withdraws an attempt's approvals before it settles the message (C-27.3), and
  a turn that ends without `result` writes no event withdrawing its requests.
  Any card the daemon's whole pending set (`conversation.open`,
  `approval.list`) no longer lists is withdrawn too, since an approval never
  returns to pending. The app reads that set again when a Review or an answer
  needs it, and when the watch feed counts fewer pending approvals than the
  cards shown. The conversation scrolls each new card into view once when it appears,
  wherever the person was reading, and the oldest when the conversation is
  opened or the person asks (the strip's Review, or the sidebar's hand badge,
  which opens its conversation). Each opening reads the log again from where
  it stopped, and the view waits until that read reaches the end, since rows
  arriving above a card move it; the request stands until then. It brings the
  card back once when the first page of older history that opening loads adds
  rows above it. On 2026-09-27 a card sat above five queued messages and a failover
  turn, and the strip said "Needs your approval" with only a Stop.
- Display order remains the order turns began (each turn's first event), with
  the final Timeline API's request-id approval joins and reconciliation. The
  queue is projected into a compact tray above the composer (C-29.7). Initial
  placement uses the dispatcher: a live turn, a conversation block, an earlier
  dispatchable message, or a deferral puts a waiting message in the tray. An
  idle first send stays in the timeline across its queued receipt. Placement
  then moves only forward: a tray row stays through claims, retries and cleared
  blocks until a job binds it; a message shown in the timeline stays there
  through requeues, deferrals and holds, with the reason and Withdraw on its
  status line. A missed steer says “Unread until the current turn ends.” only
  while that turn is live. Dispatch order puts repairs first, then missed
  steers, ordinary messages and wakes, with sequence order within each group
  and arrival order for unreceipted sends. A queued failover continuation stays
  a timeline notice and counts as ahead. Before publishing a focused watch or
  event page, the app fetches message.status for identities it has not learned.
  Focused watch refreshes use conversation.status for the conversation state
  and message ids, with no transcript read. Unblock actions refresh these ids
  too, and daemon-created continuations are learned by the same watch path.
  turn.completed updates the message state even without another receipt.
  Withdraw uses the outbox before receipt and message.cancel afterwards, with
  bounded dispatching retries and a status read before stopping only that
  message's own live turn. A second withdrawal is settled already; an unblock
  note cannot be withdrawn. Pre-start withdrawals, including tombstones, leave
  one line. Only an eligible head offers Send now, through the steer engine;
  busy rows hide their actions and show a spinner. The tray expands from three
  rows plus Show N more into a list capped at 200 points of rows, and shrinks
  when fewer rows remain. QueueTray.notice is an optional seam; the
  conversation view currently supplies no per-message notices.
- Conversations get fresh view identity when selected and, on macOS 15+, an
  initial bottom scroll anchor. An explicit app scroll to an approval or search
  row suspends that conversation’s opening pin, including any scheduled pin,
  so later measurement and history cannot undo the reveal (C-27.5, C-29.12).
  While Timeline.startReading's log read settles, changes jump to the end
  without animation unless an explicit approval or search reveal that scrolls
  the timeline has suspended settling and ordinary following (C-27.5, C-29.7,
  C-29.12). Suspension starts before scrolling and preserves the revealed
  position even while the lazy end marker's disappearance is pending. Each
  reveal request names its target row, which the view marks with a
  `RevealTargetMark` (an NSView in the row's background), and the reveal is
  outstanding until that row is presented in the clip. While it is
  outstanding, the end coming into view releases nothing: the reveal's scroll
  can leave the end before the lazy stack has laid out the row, and measuring
  the rows it then lays out can shrink the document under the clip and clamp
  it to the end (CI run 40251214771, a 6,382 pt shrink with no page, history
  or row change). The opening pin reads the mark's presented frame after each
  clip or document change, whenever the mark's place in the document changes,
  and on the turn after the reveal's completion. SwiftUI moves a row by moving
  the host view it makes for the mark, so the mark's own frame can stay put:
  before the main run loop next sleeps (the last `beforeWaiting` observer),
  the mark compares its frame in the document's coordinates (and whether it is
  hidden) with what it last reported, and reports a change; a reused mark that
  takes a new row id reports again. A completion can arrive before its scroll
  is laid out, so that turn first lays out the window. When the row is
  presented the reveal has landed, and the end visible beside it releases
  suspension (a nearby reveal). A reveal whose target row leaves the model
  before it is presented (a reset, a history change, a rebuild), or is not in
  the model when it is requested, is abandoned at once: the view cancels that
  request by id in the pin, clears its pending state and releases suspension
  if the end marker is on screen; otherwise the marker's next appearance does.
  Once no reveal is outstanding the marker appearing again releases it, as
  before. The person's live scroll, wheel or paging keys end an outstanding
  reveal and release suspension if the end is then visible. The person's own
  new send ends any reveal and releases suspension before the move is chosen,
  catch-up included: it glides to the end, or during catch-up the settling
  move jumps there. The send's move can land short while its row is measured,
  so until the measured end settles, the person scrolls or a reveal starts,
  later changes follow as if the end were on screen. A landing check settles
  it: after 300 ms without a clip or document change, pending layout is
  applied, and a measured gap within `column + 1` ends the check; a wider gap
  re-pins the clip, and layout changes restart the wait. The marker’s first
  appearance does not end it. The wait outlasts the 150 ms glide: in round 10's
  stale-glide scene, where the glide's last frame lands on the old end 150 ms
  after the clip rests at the new one, a check on the next turn ended before
  that frame took the clip 1,662–1,676 pt from the end. Following lasts longer
  than the check: from the send until the person scrolls or a reveal starts, document
  frame changes re-pin the clip to the end, as the opening pin does, so growth
  after a quiet landing is followed too (review r8: 600 pt above the clip had
  left the reply 779 pt behind). Person input cancels queued pins immediately. Release does not scroll;
  catch-up resumes on the next changed key. Other changes follow only with the
  end on screen. Remote event-only turns do not count as the person's own
  send.
  Approval positioning on opening also has
  no animation; subsequent newly pending cards retain their explicit reveal.
- A listed session that cannot continue here (a Codex-app thread) opens as a
  page saying why, instead of a failed `conversation.open`.
- ⌘K, and File > Search…, open a quick-switch palette over the window
  (C-29.12; Max, 2026-09-27). It finds every conversation and session by
  title, workspace and provider, and by the text of the conversations the
  app has loaded and each session's first prompt; after a pause in typing it
  asks `conversation.list` with `query` for sessions past the loaded page (no
  daemon op searches transcripts, and none was added; former titles are not
  kept, so a renamed conversation is found by its current title). Fuzzy titles
  rank last, and a last item starts a new conversation. Matching and ranking
  are Foundation-only (`SearchPalette.swift`), tested through the core probe:
  text is folded off the main thread, once (unchanged messages keep their
  folds between openings), and words are found in the folded bytes, since
  `range(of:options:)` over megabytes of timeline takes seconds.
- Conversation text is set in reading sizes at one scale (C-29.13; Max,
  2026-09-27: "text is small"): body 16 pt at actual size, with View >
  Bigger, Smaller and Actual size stepping as Claude Code's zoom does, and the
  conversation column widening with the text. SwiftUI's text styles are fixed
  points on macOS whatever `dynamicTypeSize` says, so views use
  `.readingFont(_:)`, which reads the scale from the environment
  (`TextScale.swift`, `UIReading.swift`). Code blocks have Copy and show more
  lines 400 at a time.

### `status.json` (C-18.2, C-29.6; review IR-18, IR-34)

The daemon writes `<state root>/status.json` after every probe cycle and every
reset-credit pass, both through `Timers.publish_status` (`subfleet/timers.py`),
on a timer worker. The projection is `subfleet/status_json.py`. Keys the menu
already decoded keep their meaning; the additions are marked *new*. A decoder
accepts a snapshot without any *new* key, because an app may be newer than its
daemon (as C-18.2 already requires for `jobs`).

```jsonc
{
  "generated_at": "2026-09-24T18:00:00Z",
  "offline": false,
  "jobs": {"live": [JobRow], "recent": [JobRow],
           "counts": {"queued": 0, "running": 1, "waiting": 0}},
  "conversations": {                                          // new
    "available": true, "error": null,
    "counts": {"active": 3, "needs_approval": 1, "blocked": 0},
    "turns": {"queued": 0, "running": 2, "waiting": 1},
    "items": [{"conversation_id": "cv-…", "provider": "claude", "title": "…",
               "state": "approval-needed", "blocked_by": null,
               "pending_approvals": 1, "updated_at": "…", "turn": JobRow}],
    "truncated": false},
  "codex": {"homes": […], "fleet": {…}},                      // unchanged
  "claude": {
    "accounts": [{"lane_id": "claude-3", "email": "…", "probe": {…}, "live": {…},
                  "windows": [                                // new
                    {"scope": "account", "window": "five_hour", "model": null,
                     "status": "provider", "stale": false, "used_percent": 42.0,
                     "reset_at": "2026-09-24T21:00:00Z", "source": "oauth-usage",
                     "as_of": "2026-09-24T17:59:40Z", "age_s": 20.0},
                    {"scope": "account", "window": "seven_day", …},
                    {"scope": "claude-fable-5-1", "window": "seven_day",
                     "model": "fable", …}], …}],
    "earliest_reset": "2026-09-24T21:00:00Z",                 // new
    "lanes": {"enrolled": 17, "dispatchable_now": 12}}
}
```

`JobRow` is `{job_id, kind (new), name, state, wait_reason, next_check_at,
sandbox, workdir, model, lane_id, attempts, created_at, started_at,
finished_at, rc, batch}` (C-18.2).

- `jobs` is detached work only: `live`, `recent` and `counts` leave out every
  job of kind `turn` (C-26.12), so the menu's job list and its counts never
  show a conversation's turn as a job someone dispatched.
- `conversations` is read by `conversations.store.status_summary` through a
  read-only connection of its own (`mode=ro`, `query_only`), in one read
  transaction, without the conversation store's lock; the control loop and
  request threads never wait for it. `available: false` means the store could
  not be read: `error` is `not-read`, `schema` (a newer store), or the name of
  the SQLite or OS exception the reader met (for example `DatabaseError`,
  `OperationalError`, `PermissionError`), or of anything else it raised, which
  `publish_status` catches so the file is still written; `counts` is null and
  `items` is empty, so the menu shows "unknown", never a zero nobody observed.
  No `conversations.sqlite3` yet (`stat` reports `FileNotFoundError`) is
  `available: true` with zero counts; a root the reader may not search is
  `PermissionError`, not "no file".
- `counts`, over conversations not archived: `active` has a message `queued`
  or in a live state (design D-12), `needs_approval` has a pending approval,
  `blocked` has `blocked_by` set. `turns` counts live turn jobs by state from
  the job store, and is present even when `available` is false.
- `items` lists only conversations that are active, need approval or are
  blocked: those needing approval first, then blocked, then the rest, newest
  `updated_at` first and, between equal `updated_at`, the later-created
  conversation first (ids begin with their creation millisecond; two created
  in the same millisecond fall to the id's random tail), at most 20
  (`truncated` says more exist; the counts cover all of them). `state` is `approval-needed` when an approval is
  pending, else `blocked` when `blocked_by` is set, else the state of its live
  message (`waiting`, `starting`, `running`, `delivery-unknown`), else
  `queued`. `title` is cut to 200 characters. `turn` is the conversation's
  live turn job (matched by the job name `turn-<conversation id>`, §3), or
  null when none is queued, waiting or running.
- `claude.accounts[].windows` has one row per (`scope`, `window`) pair, the
  key readings are stored under (C-9.8, C-9.9): `scope` is `account` or a
  policy model id, so the Fable weekly window (`claude-fable-5-1`,
  `seven_day`) and the account's weekly window are separate rows and neither
  replaces the other. Rows come only from `provider` and `stale-provider`
  readings with a utilization in [0, 1] (C-9.1); `status` is that evidence
  label and `stale` is true for `stale-provider`; `admission-observed`
  evidence (window `admission`) never appears. `used_percent` is 0 to 100,
  `reset_at` ISO 8601 UTC or null, `model` the policy's short name for a model
  scope (null for `account`, or for a model id the policy does not name).
  Order: account `five_hour`, account `seven_day`, other account windows, then
  model scopes by name. `probe` and `live` keep reading scope `account` only.
- `claude.earliest_reset` is the soonest `reset_at` after `generated_at` among
  account-scope windows of accounts that are enrolled, owned by v2, not the
  desktop login (`active`) and not `identity_status: "mismatch"` (C-10.6: such
  a lane stays enabled and keeps its last readings, but admission never uses
  it), or null. Unlike `codex.fleet.earliest_reset`, the minimum of every
  home's five-hour and weekly `reset_at`, it ignores resets already past.

## 13. Legacy continuity

The legacy outbox holds 6 messages, all `finished`, in 3 Claude sessions; the
pending-message journal is `{}`; there are no composer attachments; no broker
runs (private recovery package, 2026-09-24). Import is read-only: each
session whose transcript still exists becomes an `origin:"legacy"`
conversation bound to its native id, with the 6 messages as terminal history
references, idempotent by legacy `message_id`. The importer's earlier mapping
of `outbox.sqlite3` onto notices and its `cockpit` drop row (the manifest as
it stood on 2026-09-24) are corrected to this classification.

Implemented (C-30.4): `subfleet/conversations/legacy.py` classifies each row by
the cockpit's own status set (`finished`, `error`, `cancelled` terminal) and
records the cockpit code it read; `ConversationStore.insert_legacy_history`
writes a history row (text file, digest, next `seq`) that is terminal, has
origin `legacy`, no job and no predecessor, and goes ahead of every other
message; the conversation is created from `catalog.claude_session`, the facts
`conversation.open` uses, so a legacy conversation continues like a native
one. A session is keyed in one spelling (`legacy.session_key`: a UUID in lower
case, a Codex id by its thread id), and the store binds and finds a native id
the same way (`canonical_native`). A session stays with the legacy writer as a
whole, so Subfleet never becomes a second writer in it (D-17), when it has a
non-terminal message or a journal entry (whatever the outbox says of that
entry's id), or when a live cockpit worker is in it (`cockpit_activity`: a live
pid in `native-workers.json`).
Every session is held when the journal, the
outbox or the workers file exists and cannot be read, or while the broker
holds `broker.lock`; the probe is a shared, non-blocking `flock` on a
read-only handle, released at once, and never creates the file. A missing
outbox or journal holds nothing, and the journal, the activity and the fence
are read and run whether or not the outbox can be. `fence_bound_sessions`
runs first, before any history is placed, and holds every conversation bound
to a held session, whatever its origin or provider; the first pass that finds
the session settled lifts the hold. The hold is the conversation's own
`legacy_hold` column: the service's single `blocked_by` never carries it, so no
turn outcome replaces it and neither `conversation.unblock` nor
`message.resolve` lifts it, and the import never reads or writes `blocked_by`.
A store written before the column existed moves a `blocked_by` of
`legacy-owner` into it when it is opened. Each pass also records the sessions
it holds in `legacy_sessions` (`*` when it holds every one), creating the store
if it must, and `create_conversation` binds a conversation to one of them
held, so a session opened after the pass gets no turn either. A live Claude
process outside Subfleet in a session keeps history out of it that pass but
holds no conversation: while it lives, dispatch makes a new turn there wait,
and an attempt that finds it at launch ends unwritten and is re-admitted
(`external-writer`, D-17); a turn already running there is not stopped for it.
A `--v1-state` that holds none of the manifest's entries, or a v2 root's
files, is never read as a cockpit that holds nothing: `--legacy-cockpit`
refuses it and a milestone pass reads nothing from it. `--cockpit-retired`
lifts every hold, forgets every held session and records the retirement in
one transaction (creating the store if it must), so later passes read nothing
from the cockpit and are not refused once the v1 state is gone. A session whose transcript raises
while it is read, or a row whose timestamp is out of range or whose payload
names its images or service tier in a shape the cockpit never writes, is
reported and the pass goes on; every field is checked before anything is
written for the row. A journal entry with no request, or with a message id or
image paths of another shape, makes the journal unreadable, which holds every
session. `python -m subfleet.importer --legacy-cockpit [--dry-run]`
runs the import alone (`docs/migration.md`, "The legacy cockpit, milestone 9").

## 14. Test plan

Every test names its clause (C-20.5). Layers: `unit` (drivers, relay,
redaction, mapping tables, digest, dispatcher decisions), `fake` (the daemon
with fake `claude` and `codex` binaries that speak stream-json and app-server
from scripted scenarios), `process` (guardian relay across a daemon
SIGKILL), `frontend` (Swift model probes over fixture JSON the Python service
produces), `live` (opt-in; one real Claude and one real Codex conversation
with a follow-up, an approval, and attested served models; the Codex
never-rules firing test of D-9; the SIGTERM/SIGINT resume behaviour of D-13;
per-turn latency: local acknowledgement p95; submit to `running` and submit
to first delta, p50 and p95, for a new and a resumed conversation on each
provider, beside the native app on the same account; a miss of more than
1.5 s at p95 reopens warm workers before release (review U-F12)).

## 15. Not in this release

Warm provider workers; mobile or cloud sync; voice; an embedded browser or
IDE; replacement sign-in; continuing `~/.codex` threads in place (handoff
only); approval kinds the provider marks experimental; writable Codex turns
until the D-9 live gate passes; in-place continuation of Codex-app threads
(`~/.codex`) unless the Stage 3 relocation test passes (they continue by
labelled handoff, whose brief now reads Codex rollouts too:
`subfleet/conversations/codex_brief.py`).

## 16. Decisions for Max

- D-6: a Claude conversation that hits a usage limit continues automatically
  on another account with a labelled "continue" turn (at most two), on by
  default per conversation.
- D-7: attended turns go first in their tier but reserve no capacity; a turn
  waiting on an approval holds one slot for up to an hour.
- D-16: attended turns may run outside git, and on `main`/`master` only with a
  per-conversation `allow_main` a person sets.
- D-9: Codex conversations are read-only until the live never-rules test
  passes.
- D-19: Claude Fast bills usage credits on the account that serves the turn;
  the app asks once per conversation.
- Codex-app threads in `~/.codex` continue by labelled handoff unless the
  relocation test passes.

## Continuation amendment (2026-10-04)

**D-28. A conversation can arrange its next turn.** Detached runs submitted
inside a turn carry that turn's job as their parent. The daemon collects their
terminal outcomes and sends one Subfleet message when the conversation is idle.
The message carries every new completion; consumed job ids survive restarts.
It waits for the running turn to end because the steer interface intentionally
accepts only person messages, binds each steer to its host, and requires a
person's peer check. A service wake has its own visible origin and the same
durable message/turn dispatch path. Hooks do not repeat notices it carries.
`subfleet wait` and `run --wait` return receipts without acknowledging notices;
only `notice.ack` and `runs show` acknowledge (C-15.3), so a waiter returning
after a turn ends cannot consume the only wake.

An agent can call:

```sh
subfleet wake --runs JOB1 JOB2 --pr owner/repo#12 --at 2026-10-04T12:00:00Z --note 'Inspect progress'
```

`conversation.wake` resolves the calling session or the calling turn job (a
new session may not be bound yet), and returns a request id. Supply
`--request-id UUID` for retry across CLI invocations. Runs wait for all listed
jobs; PRs wait for any named event; kinds in one request are alternatives.
The final-text compatibility grammar is consecutive trailing lines:

```text
WAKE-ME: runs=JOB1,JOB2 prs=owner/repo#12,owner/repo#13 at=2026-10-04T12:00:00Z note="Inspect the results"
```

Fields are optional and unique, separated by whitespace with shell quoting;
one trigger is required. Empty run/PR placeholders are ignored when another trigger exists. Bullets, bold markup and a standard DONE, WAITING ON MAX or HANDED TO close-out are accepted; fences, quotes and indented code are excluded. Invalid lines produce a visible refusal without discarding valid lines. Each line registers independently and replay uses its
message id, so it does not register twice. Each conversation has at most one
pending wake per kind; replacement consumes the older kind. A trigger kind
lists at most 16 targets and a note has at most 4,000 characters. Times must
have a timezone and be at least five minutes away on first acceptance.
Final-text timers must meet this floor both from now and from turn-job creation
(message creation if no job exists); a replay keeps its original acceptance.

PR state is read by one batched `gh api graphql --input -` invocation across
conversations per cycle, at least 60 seconds apart (persisted even across
restart), with a 20-second timeout. Head checks, PR state and submitted review
ids form a durable baseline. Merge/close, completed check transitions and new
submitted reviews latch readiness even when a conversation cannot wake yet.
Re-arms retain the last fired request's snapshot; an observation that never reached a wake cannot become a new baseline. With no previous snapshot, dated events strictly after registration cover the gap before the first observation; final-text watches use turn-job creation (or message creation) so an event during the turn is still announced. Partial alias errors preserve other watches and refuse the inaccessible watch once, with an explicit message. Refused targets persist per conversation; a re-arm is refused visibly without creating another wake. Transport failures and incomplete check sets prove no event. The bounded PR worker never holds dispatch and is joined on shutdown. A pending all-of run request gathers its targets into one wake; only the runs kind of a request for already-delivered results is satisfied silently, leaving its timer and PR alternatives armed. A registered run whose row has been pruned counts as finished with state `pruned`. A durable activation timestamp and one-time snapshot exclude historical completions on upgrade while retaining new completions within that same stored second. Notice repair uses a durable queue with batches of at most 500, and completed repairs cause no writes; job lookups are indexed and automatic discovery and request evaluation are paced to once per second. Eligibility is read without a write transaction and target reads are batched. An idle evaluation commits nothing and does not wake long-poll readers.

Wakes wait behind blocks, legacy holds, archives, personal input, turns and
leases. The same transaction rechecks these guards when it accepts a wake and
consumes its triggers. Eight consecutive unattended wakes impose a 30-minute
cooldown before each later wake: several build/review rounds can finish before
a self-sustaining loop is slowed. A person message resets the counter. If it
arrives while a wake awaits capacity, the guarded no-attempt cancellation
withdraws that wake's job and keeps the wake message queued behind personal
input. Person predecessors and person FIFO are unchanged.

**D-29. A block protects an execution boundary, not an obsolete timestamp.**
The store keeps `blocked_at` separately from `updated_at`, so sending into a
blocked conversation does not move the boundary. A catalog transcript mtime
strictly after it is the continuation criterion; it is not a count of new turns. Catalog and live-writer checks are paced at five seconds per unchanged block. Clear only after
the fresh C-26.3 live-writer check passes and Subfleet has no live/queued turn
or lease. Record `conversation.unblocked: continued-elsewhere` atomically with
clearing the observed block. Preserve handoff and import holds. Historical
unknown messages become failed as superseded, with no inferred delivery or
automatic resend. Pre-upgrade blocks use the last settled blocked-turn time.

**D-30. Binding does not freeze native history.** The catalog keeps exact paths
and file metadata for bound sessions too, including sessions hidden as known
attempts. `conversation.open` returns one bounded history page on a dedicated read pool;
history reads prefer catalog paths and can use recorded attempt paths or the
exact Claude workspace/session path before catalog discovery. They never scan
native trees. Prompt UUIDs (Claude)
and turn-context ids (Codex) classify ownership. Synthetic user rows such as
interrupts, compaction summaries and task notifications do not divide a turn. Subfleet-owned native rows are
deduplicated against its event stream. Outside rows survive the first-event
boundary, read "Made in another app", and merge in timestamp order. If a group
is larger than the read cap and ownership is unavailable, the older conservative
filter applies until an earlier page identifies it. Reopening refreshes the
tail; changing conversations lands at the bottom without an animated scroll.
