# Sends that are not going through: decisions (2026-09-27, revised 2026-10-14)

The 2026-09-27 lane found that the app retried failed sends silently and without end, dropped the daemon's fix, and left the person's message saying "Sending". Its implementation was recovered as fe624609, then adapted to the queue-tray branch as 965dd135. Neither that tray nor its notice view landed on release/217. This revision ports the decisions to release/217 at 75597f81 with f7438472, where every unsent message remains a person bubble in the timeline and failed creates already have recoverable drafts. The mechanisms below were read in `app/Sources` and `subfleet/` on that release line; the named `copy-blocked` answer was read in the unmerged daemon change 5402c681. Contract: C-28.3 and C-29.17.

## 1. The problem

- `Outbox.classify` queues a send again for no whole answer, exit 1, exit 69, or a refused development endpoint. The backoff is 0.5 s doubling to 30 s, without a cap on tries.
- Before f7438472, `OutboxFailure` kept the code, reason, message and `retryable`, and dropped the daemon's `fix`.
- The release-line `TurnStatusLine` read the timeline's status, so a message without a receipt said "Sending" with a spinner while the app kept trying. Nothing under its bubble read the outbox's failure.
- A stopped send prompted "N message(s) could not be sent; see the conversation", without showing which message or why.
- `Outbox.sendable` offers the first open submit or steer of each conversation. A failed submit remains open, so a stuck message holds the later messages of its conversation.
- Local turns were added when this run composed a message. An open send a previous run left behind could lack a timeline turn until a receipt arrived.

The case that showed it was a directory at a stored image's name. `OutboxSender.send` calls `attachment.add` for each staged image before `message.submit`, and an error from either is the send's failure. On release/217, `attachments._copy` renames its temporary copy onto the stored name. A directory there makes the rename raise; `ConversationService.respond` catches that error, logs it, and answers exit 1, "operation failed; inspect daemon status", with no reason or fix. The daemon change 5402c681 instead answers `copy-blocked`, with the fix "remove the directory at the stored copy's name, then add the image again". That change did not merge into this release line.

## 2. Keep retrying transient failures, with no cap

`Outbox.classify` and `DaemonError.needsPerson` decide whether a send can go on:

- No whole answer, exit 1, exit 69, or a refused development endpoint: queued again with a backoff, without a cap.
- Exit 2 `out-of-order`: queued again after the conversation is re-read to restore its predecessor chain.
- Exit 1 with a reason in `DaemonError.personActionReasons`, currently only `copy-blocked`: failed, not retryable, with no next attempt. It waits for the person's action.
- Other daemon answers, or a request over the daemon's 1 MiB request limit: failed.

A retry carries the original key. C-24.2 returns the stored receipt when the message id and digest match. A cap would turn a transient failure into a message the person has to find and send again, holding later messages until then. The notice gives the person a choice while the app keeps trying.

The person-action set is explicit. Adding a reason requires a deliberate change to `Protocol.swift` and its tests. An unfamiliar exit-1 reason keeps retrying. In particular, `copy-blocked` is forward-looking on release/217: the directory case still gets the generic exit-1 answer and shows as retrying from its second failure. After the backoff reaches its ceiling, the app tries every 30 s until the condition clears or the message is withdrawn.

Steers keep their separate C-24.9 retries and refusal notes. Send notices derive from `OutboxEntry`, not `OutboxSteer`, so they do not report the same steer failure again.

## 3. Keep the fix and count in the journal

`OutboxFailure.fix` keeps the daemon's error-body fix. `consecutive` counts failed answers in a row, including `out-of-order`. Both are optional, so an older journal still decodes; `count` is `consecutive ?? 1`.

An acknowledgment or created conversation clears the failure through `Outbox.finish`. Send now, Try again on the unchanged send, and a reload keep its last failure and count until the next answer; another failure increments that count. Editing a failed create through `retryFailedCreate` starts a changed draft and clears its failure, as that release-line path already did. A withdrawal closes the entry and ends its notice even when the journal retains the closed entry's failure.

`detail` strips only an exact leading `<reason>: ` from the stored message. `needsPerson` is derived from code 1 and the reason recovered from the message, so it still holds after a reload.

## 4. Show a notice from the second failure, or at once when stopped

`SendNotice`, `Outbox.notice` and `Outbox.notices` derive the words and actions:

- A failed send shows at once. `needs-person` says "Not sent: this needs you first" and "When that is done, choose Try again." A refusal says "Not sent: the daemon refused it", or "Not sent: the app cannot send it" when it has no daemon code.
- A queued or sending entry shows `retrying` from its second failed answer: "Not sent yet: N tries failed; the app keeps trying". A single transient failure shows no notice because the first retry is due after 0.5 s.
- Every non-waiting notice carries the detail, fix, reason and failure count.
- Try again queues a stopped send unchanged. Send now makes a queued send due at once. Both use `Outbox.sendNow` and retain the original key. Send now is absent while a send is under way.
- A message's notice also offers Withdraw. The existing `UIModel.stop` and `ConversationEngine.stop` path calls `OutboxSender.withdraw`, then cancels or interrupts a message the daemon already has as its state requires. No second withdrawal implementation is added.
- A never-sent entry is withdrawn locally with no receipt. An attempted message the daemon reports unknown gets a `message.cancel` tombstone, so a late copy cannot land. A send still under way reports that it needs another try once answered.
- Each later message without a notice of its own says "Waiting: a message above has not been sent", with Withdraw only. The store shows that waiting status only while an earlier unreceipted message shows its own non-waiting notice.

The withdrawal harness also exposed a lost-answer message that had already completed in the daemon. `OutboxSender.withdraw` acknowledged its status receipt, but `ConversationEngine.stop` discarded it when that terminal state had nothing to stop, leaving the local bubble saying "Sending". The existing withdrawal path now returns the status receipt when no further stop returns one, so `UIModel.stop` applies it to the timeline. It sends no cancel or interrupt for an already settled message.

The outbox does no work while `UIModel.pump` sees the daemon as unavailable. No failure count grows during that interval; the availability banner explains it (C-29.2).

## 5. Show it where the message is

Release/217 has no queue tray. Every unsent message of the focused conversation is a person bubble at the timeline's end in `displayOrder`, including messages behind a live turn, a hold, or a stuck send.

- The stuck message's status line uses the notice's words instead of "Sending". It is orange while retrying and red once stopped, with no spinner once stopped.
- `SendNoticeView` under that bubble shows the detail, "To fix: …" when given, the then-line, and the actions as link buttons with accessibility labels. Its tooltip includes the reason. The status line does not duplicate its Withdraw.
- A waiting message uses the waiting words in its own status line, with Withdraw and no `SendNoticeView`.
- While `stuckSend(in:)` finds a message, a note above the composer says: "A message here has not been sent. What you send now waits behind it until it is sent or withdrawn." It is orange while retrying and red once stopped.
- The sidebar carries `exclamationmark.bubble` with help text for the worst message notice: needs-person, then refused, then retrying. Waiting never counts. It is orange for retrying and red once stopped.
- A timeline receipt (`messageState != nil`) removes that message's notice from its bubble, status line, composer note and sidebar. A waiting status also disappears when no earlier unreceipted stuck message remains.

`restoreUnsent(in:)`, called from `apply(sends:)` for existing timelines and from `focus`, creates missing local turns for open `message.submit` entries in outbox order. It carries their text, attachment ids and settings. It preserves existing turn content and is idempotent. The placement property exposed a partial restore in which a later local message already existed and the missing stuck message was appended below it. An unrelated receipt then exposed that changing only the displayed order let the timeline sort those locals back into their old arrival order. `Timeline.orderLocalMessages` now assigns the unreceipted local messages' existing arrival slots in outbox order and sorts the timeline, so their order survives later receipts without changing a receipted turn. Draft-keyed messages are excluded: their conversation draft owns them.

The app refreshes open sends at startup, after send and create actions, after notice actions, and on each pump. Pump applies them before its early return, so a send that only keeps retrying still updates the notice.

## 6. Keep stopped creates in their recoverable draft

The original lane used a banner for every failed create. Release/217 already derives `FailedConversationDraft` from a failed, non-retryable create and its open draft-keyed messages. That includes a create stopped by a person-action reason after f7438472.

The stopped create stays on that existing surface. `FailedConversationDraftView` shows the daemon's detail and "To fix: …" when given, alongside the retained message and the existing Change folder and retry, Copy message, and Discard controls. It gets no second create notice. The pump keeps `refusedDraftNotice` pointing at the saved draft.

Only a create still retrying has a main-window banner, from its second failure. It names the workspace and shows the detail, fix and Send now while queued. It offers no Withdraw: an attempted create may already exist, and `Outbox.planWithdraw` refuses to withdraw it. A stopped message's pump words point to its conversation: "A message was not sent; its conversation says why.", with counts when several stopped.

## 7. Alternatives considered

- Cap retries. A transient condition would then require the person's action and hold every later message. Keep the retry rule and give the person the notice and actions.
- Show a notice from the first transient failure. That would flash during a one-off failure the first retry clears. Stopped sends still show at once.
- Stop on every exit 1. The release-line catch-all, busy recovery and `copy-mismatch` need no such blanket stop. Stop only for named person-action reasons.
- Use only a global alert. It would still leave the person finding which message failed and what held the later messages. Place the detail and actions under the message, with the composer and sidebar marking the conversation.
- Add the unmerged queue tray. Release/217 already keeps these bubbles in the timeline, so the notice belongs there. Porting the tray would change the composer and display order beyond this send-failure fix.

## Tests

- `tests/frontend/test_core_send_failures.py` pins O1–O9 through the answers probe and a Python reference model: classification, count, detail, needs-person, fix, next attempt, sendable entries, notices and waiting after generated steps; unchanged retries and reloads, no cap, old journals, Send now states, and withdrawal through the daemon harness. `test_c29_17_withdraw_keeps_a_receipt_for_a_send_that_already_finished` pins the completed-message receipt returned by the existing Stop path, with only `message.status` sent.
- `tests/frontend/test_core_send_failure_placement.py` pins P1, P2, P4, P7 and P8 over generated conversations: one timeline bubble per notice, status replacement, waiting only behind a shown notice, restoration, stuck messages, sidebar problems, retrying creates, receipt clearing, and a stopped create's saved draft and fix.
- `tests/frontend/test_menu_view.py` compiles the app's views with `SUBFLEET_VIEW_TEST`; the core probes do not compile those views.
- `tests/frontend/test_conversation_view.py` hosts the real notice link buttons, clicks Send now, Try again and Withdraw, and checks their accessibility labels. It also checks that a failed create's fix adds a visible line to the recoverable draft view.
