# PR #128 review fixes

All P1, P2 and correctness P3 findings in the REQUEST CHANGES review of `b6c5e9af7aa1f2e06d1617805b4963f366a86e7f` are addressed. Implementation: `35731b671ab331b9d8f4226cd3c21e7c07934525`; strengthened native badge checks and replay tooling: `ffa061abdd1a0f0de92f367c87cb59659eea330c`. The PR base is `b11f766b7709353de8d8d12db0ba965f710738ea` (`fix/app-cutover`). This report supersedes the earlier [snapshot review](../2026-10-03-visual-pass/REVIEW.md).

Approval and question cards keep the plain-English headline and show the exact masked request's command and every field beneath it. Only raw JSON is collapsed under Details. Settled outcomes remain beside the message, including failure reasons, Stop, withdrawal and completion before Stop took effect. Serving facts and Fast warnings remain visible on ordinary, live, failed and notice turns.

## Finding-by-finding response

Paths below are relative to the repository. Test names refer to [test_visual_review_fixes.py](../../../tests/frontend/test_visual_review_fixes.py), except the two snapshot regressions in [test_visual_snapshots.py](../../../tests/frontend/test_visual_snapshots.py). Baseline runs compile the new probes against the **unchanged production sources** at `b6c5e9af`; source verification (`source-baselines.json`) checks all 37 reviewed-head and all 30 PR-base source files against their git objects. Tests use synthetic requests; no recorded command executes.

| Finding | Fix, file:line | Test and result on `b6c5e9af` | Mutation check |
| --- | --- | --- | --- |
| **P1.1 — grant scope, including Codex command** | `app/Sources/ApprovalPresentation.swift:18` reads `params.command` before Claude/flat forms and keeps the masked request authoritative. `:36` flattens every request field, including unknown future fields, empty values, and literal keys containing dots/brackets; only the command already displayed is omitted. `app/Sources/UIApprovals.swift:29`, `:276`, `:320` show those fields on both card and sheet. Question actions wait for detail loading (`:39`). Raw JSON alone stays under Details; Add a note is visible. | `loaded_approval_retains_exact_masked_command`: **1 failed, 2 passed** (Codex failed; Claude/legacy already worked). `every_loaded_grant_field_is_visible_on_card_and_sheet`: **7 failed**, one for each fixture family, checking both surfaces. Covers command/cwd, file and blocked paths, roots, filesystem/network permissions, execpolicy/network amendments, masked input, future scope, and questions. | `command` removes nested lookup; `grants` removes both visible grant views. Results recorded below. |
| **P1.2 — settled outcomes** | `app/Sources/WorkPresentation.swift:139` retains all terminal acknowledgments. `app/Sources/UIWindow.swift:599` displays their words/reasons. `app/Sources/WorkPresentation.swift:66`, `:120` label settled work Failed, Stopped or Withdrawn, using “after” for duration. | `settled_turn_keeps_its_outcome`: **6 failed**, including model-mismatch, continued-elsewhere, stopped, withdrawn, completed-before-stop and completed. `real_settled_turn_shows_outcome_without_an_error_event`: **5 failed** in actual views. `failed_work_group_never_uses_the_success_label`: **1 failed**. | `outcomes` removes terminal acknowledgment; `work-outcome` removes the group outcome. Results recorded below. |
| **P2.3 — Codex progress** | `app/Sources/WorkPresentation.swift:36` names command rows by executable and first argument (`git status`, `python -m`); `:48` keeps the web query; `:72` groups Codex commands as commands. Running rows use the same label. | First three `tool_labels_keep_provider_and_input_detail` cases: **3 failed**. `codex_commands_are_grouped_as_commands`: **1 failed**. | `tool-labels` restores the reviewed head's label/group logic, retaining terminal acknowledgments. Results recorded below. |
| **P2.4 — serving facts and visible Fast warning** | `app/Sources/UIWindow.swift:617`, `:994` shows account, model, effort, Fast state and warning text beside every known serving receipt. `:543` also handles failover/unblock receipt notices. Warnings wrap below the facts rather than living only in a tooltip. | `every_turn_has_visible_serving_facts_and_fast_warning`: **7 failed**, covering complete, live, failed, stopped, withdrawn, failover and unblock-note turns. Checks actual raster text for account/model/effort and “Fast was asked for … standard speed”. | `serving` removes the visible served view. Results recorded below. |
| **P2.5 — sidebar keyboard and hand badge** | `app/Sources/UIWindow.swift:18`, `:57` restores native split-view hiding and **⌃⌘S**. `:200` restores `List(selection:)`; **⌥⌘S** focuses it (`:230`). The row has a selection tag and no enclosing row button; the hand badge remains its own borderless button (`:251`). | `sidebar_uses_native_keyboard_selection_and_separate_badge`: **1 failed**. The probe uses the full sidebar, dispatches the focus shortcut and Down key, resolves the badge's native pointer hit target, invokes its native action, and checks that it has no enclosing native button. | `sidebar` restores the old button-based sidebar/filter; `badge-control` removes only the hand control while retaining native list selection. Results recorded below. |
| **P3 — snapshot reproduction** | `tests/frontend/SnapshotProbe.swift:252` uses a fixed 2880×1800 bitmap independently of the natural display scale. `:70` advertises `workspace.check.v1`; the folder check must settle before capture. | `snapshot_pixel_size_is_independent_of_display_scale` and `refused_folder_fixture_settles_and_renders`: **2 failed**. The test instruments only AppKit's natural capture factory to exercise **1× and 2×** on any monitor; the refused case uses 1× to isolate its capability defect. | `snapshot-scale` restores natural capture; `snapshot-capability` removes the capability. Results recorded below. |
| **P3 — disabled Send appearance** | `app/Sources/Theme.swift:117` dims disabled quiet controls and suppresses their hover fill. | `disabled_quiet_send_looks_disabled`: **1 failed**; enabled and disabled rasters were identical. | `disabled` restores opacity 1. Results recorded below. |
| **P3 — amber text contrast** | `app/Sources/Theme.swift:22`, `:73` supplies adaptive amber text. Native contrast on the composer surface is **5.75:1 light / 8.63:1 dark**. `tests/frontend/VisualProbe.swift:7` also checks amber across all five surfaces in both modes, bringing the contrast matrix to 40 ratios. | `permission_amber_has_text_contrast_in_both_modes`: **1 failed**. | `amber` restores system orange. Results recorded below. |
| **P3 — active provider filter** | `app/Sources/UIWindow.swift:189` uses a Picker with selection checkmarks; the menu label displays All providers, Claude or Codex. | `active_provider_filter_is_visible`: **1 failed** with Codex active. | Covered by `sidebar`, which also restores the icon-only filter. Results recorded below. |
| **P3 — detail lost or mislabelled in tools** | `app/Sources/WorkPresentation.swift:14` recognises trailing description metadata outside heredocs. `:39` preserves both edited files; `:44`–`:48` keeps Grep/Glob details and uses Fetch for WebFetch. | Remaining six `tool_labels_keep_provider_and_input_detail` cases: **6 failed** (Grep, Glob, WebFetch, two-file Codex edit, heredoc body and real trailing description). | Covered by `tool-labels`. Results recorded below. |

The reviewed-head regressions select **45 tests: 43 fail and 2 pass**, with zero compilation/setup errors. The fixed code also adds a successful all-scenes rendering test, making **46 additional frontend cases** in total. The original five presentation tests now include amber contrast and terminal acknowledgments without adding duplicate cases to the suite count.

## Validation and mutation results

All **12 final functional mutations were killed by runtime assertions**, with zero setup/compiler errors and no deadline expiry. They ran against isolated copies. There are **39 expected failing assertions and 2 passing controls** across 41 mutation-test invocations; repeated cases are not additional suite coverage. Machine-readable results (`mutations.json`), [exact diffs](https://github.com/MaxGhenis/subfleet/blob/review-data-2026-12-14/docs/reports/2026-10-04-visual-review-fixes/mutations.patch) and per-slice commands and logs (`slices/`).

| Mutation | Result | Foreground seconds |
| --- | --- | --- |
| command | 1 failed, 2 passed, killed | 28.06 |
| grants | 7 failed, killed | 135.76 |
| outcomes | 6 failed, killed | 45.88 |
| work-outcome | 1 failed, killed | 16.67 |
| tool-labels | 10 failed, killed | 8.63 |
| serving | 7 failed, killed | 53.04 |
| sidebar | 2 failed, killed | 98.84 |
| badge-control | 1 failed, killed | 95.54 |
| disabled | 1 failed, killed | 111.50 |
| amber | 1 failed, killed | 90.96 |
| snapshot-scale | 1 failed, killed | 68.63 |
| snapshot-capability | 1 failed, killed | 95.71 |

An additional **exploratory row-button nesting mutation survived** (1 passing test). The native hierarchy/hit/action checks do not detect that SwiftUI nesting in an unshown window; this is a coverage limit, not a claimed kill. The final `badge-control` mutation instead removes the hand action and fails while native focus and arrow selection remain true. The implementation has no enclosing row button. Physical pointer tracking remains a manual visible-window check.

The complete **395-case frontend suite finished: 394 passed, 1 skipped, zero failures/errors**, in **32 foreground slices** totalling 946.37 seconds; the longest slice was 247.90 seconds. All 46 added cases passed. The required **28 protocol tests passed** in a 396.40-second slice. That is **422 passed + 1 skipped across 423 distinct required cases**. Targeted repeats, baseline runs and mutation invocations are excluded from this unique count. The count summary (`test-summary.json`), frontend commands and results (`frontend-suite.json`) and the 32 `frontend-NN.xml` files preserve the case-level evidence.

The single live daemon case skipped because this sandbox cannot read the macOS boot identity needed by `ps/sysctl` process checks. The **same test skips for the same reason at the PR base** (`pr-base-core-live.xml`); no product failure is hidden by this classification. Its live integration path remains unexecuted here. No failing required test remains.

`app/build.sh build/visual-review-fixes-product` **passed in 120.06 seconds** under a 900-second foreground limit. **`codesign --verify --deep --strict` passed**; bundle ID **`org.maxghenis.subfleet`**. There were five Swift warning diagnostics, with their statements unchanged from the PR base, plus the existing wrapper's missing Swift search-path warning (11 warning-tagged log lines including repeated source excerpts), and no errors. The build, signature and source comparison are in `app-build.json`, with the log in `slices/app-build.log`. The app was neither installed nor launched.

Every test/baseline/mutation slice used a **580-second deadline**, below the requested ten minutes. Compiles used the existing foreground frontend wrapper with four jobs and task-local output caches; fresh wrapper syntax, SDK and compiler queries also passed (`compiler-wrapper-check.json`).

## Comparison with the PR base

The expected red regression runs above demonstrate the findings on the reviewed head; they are not failures of the fixed code. Source comparison with `b11f766b` classifies their origins:

- **Approval scope:** the base pending non-question card showed the complete request (`app/Sources/UIApprovals.swift:37`); the PR moved it behind Details and introduced the incomplete command projection. Base questions already omitted additional scope: the fix also closes that earlier correctness gap.
- **Outcomes:** the base always displayed `turn.statusText` (`app/Sources/UIWindow.swift:598`); the PR added the suppression. “Worked” group labels were introduced by the PR.
- **Serving facts:** the base person-turn status line called `ServedChipView` (`app/Sources/UIWindow.swift:602`). Hover-only ordinary/live/failed metadata is a PR regression. Receipt notice metadata was already absent in the base, and is covered by this fix too.
- **Sidebar:** the base used `NavigationSplitView` and `List(selection:)` (`app/Sources/UIWindow.swift:18`, `:173`) with a separate badge. The PR replaced them with button-based scrolling. The explicit list-focus shortcut additionally ensures keyboard reachability.
- **Tool detail:** the base showed the raw tool summary (`app/Sources/UIWindow.swift:1025`). The PR's new label projection lost its command/search/file details and misread heredoc input.
- **Send/amber:** the base used native Send styling and primary permission-picker text (`app/Sources/UIComposer.swift:230`). The PR introduced `QuietButtonStyle` and the amber composer label; its custom style omitted disabled state and its light amber lacked text contrast.
- **Filter:** the base had a visible segmented provider Picker (`app/Sources/UIWindow.swift:78`). The PR replaced it with an icon-only menu.
- **Snapshots:** the renderer was introduced in this PR, so its natural-scale assertion and incomplete fixture are PR defects. The current host's natural 1× capture initially passed; the controlled 2× test reproduces the Retina failure consistently.

One preliminary snapshot compile had **3 setup errors** because the shared filesystem ran out of space (`ld: write() failed, errno=28`). This is an environment failure independent of either source baseline, excluded from successful test/mutation counts. `infrastructure-disk-full.log`, `infrastructure-disk-full.xml` and the owned-artifact cleanup in `disk-cleanup.json` preserve it. The runner now releases its completed temporary raster/object files after each slice. Earlier probe-development errors (unavailable sandbox Vision services, coordinate/OCR assertions, or editing a compiler input during an early compile) were verification-harness issues; none is counted as a product failure or mutation kill.

## Snapshots and interaction evidence

All original **20 captures** were re-rendered, plus **20 additional captures** for Codex command/file-change/permissions, Claude Write, Codex progress, failed, stopped, withdrawn, completed-before-stop and text-only scenes. See the [40-image gallery](GALLERY.md); the SHA-256 and dimension manifest is `snapshots.json`. Every image is 2880×1800 pixels. Actual card/sheet and turn text is preserved in `rendered-text.json`.

All rendering uses isolated fixture storage and unshown backing windows, with activation prohibited. The full-sidebar test verifies the native hit target and action; it does **not** claim a physical mouse-tracking test in a visible window. Native tracking ignores an unshown window. Visible keyboard-focus appearance with Full Keyboard Access enabled remains a manual desktop check; key handling and selection are tested without changing the operator's settings.

## Run evidence

The JUnit, JSON and log files this report names are generated run evidence, absent from the current PR tree; only this prose, the renders and `mutations.patch` are tracked. The original evidence is preserved at the paths named above in historical local commit `5e73e4ea402895f43ca51157fdacce4052917695` ("Record PR 128 review fixes, regression evidence and all rendered scenes"), on `feat/visual-pass-r1fix` in the Subfleet repository. For example, `git show 5e73e4ea:docs/reports/2026-10-04-visual-review-fixes/snapshots.json` reads the manifest without adding run artifacts to the checkout.

## Delivery

Commits use the required `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>` trailer. Shared worktree git metadata is read-only, so commits are on **`refs/heads/fix/pr128-visual-review` in `.git-local`**. The delivery artifact is **`docs/reports/2026-10-04-visual-review-fixes.bundle`**, with prerequisite **`b6c5e9af7aa1f2e06d1617805b4963f366a86e7f`**. Its header names the exact final head, which is also provided in the delivery response.

No live `~/.subfleet`, running daemon, installed app, Application Support, default policy or routing aliases were written. No caller checkout was written and nothing was pushed. The release build remains in this workspace. All foreground commands and recorded test/compiler children completed. The completion audit (`process-completion.json`) reports zero unmatched started processes; every OCR child was awaited by its probe. Nothing is left running.
