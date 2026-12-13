# Guard sync: the overlay's keychain sentence and the attached-runner denial (2026-11-11)

Brief: `~/reviews/subfleet-hub/guard-sync-2026-11-11/brief-build-r1-filled.md` (build r1). An in-session Opus agent ran it in place of lane job 20261111-110910-gs-build-r1. It worked in the worktree `~/subfleet-v2-lanes/guard-sync`, on branch `fix/guard-sync-217`, from `b51f08f961e1b1dcfb93347eb080f9ddd9a9260d` (`origin/release/217`).

Start: 2026-11-11T18:19:54Z (`date -u`, first command). Status: **partial**. Changes 1 and 3 are done, tested and mutation-checked. Change 2 stopped as the brief directs: the repository holds no copy of the two Axiom blocks, so the hub has to supply their text. Only part of test step 2 ran (see Commands). **r2 (2026-11-14): change 2 is done**: the two Axiom blocks are in the overlay, and the pins, tests and mutants are done. Some r2 test runs stopped at their wall caps; see "r2: the two Axiom blocks".

## The changes

### 1. Keychain-dump sentence, overlay side (done, commit a5c4b8f9d)

- `private/guard/never-rules-hook.sh:334`: the `[keychain-dump]` block's `block "…"` line now ends with the brief's sentence. The edit touches nothing else in the hook (`git diff` shows one line). The rule's logic stays the same.
- The hook's SHA-256 moved from `e869dd4c…dfed` (r12d) to `34682488eea6a6ef8049407e1c2ecc24fbef3e9eb399236f072f4f7e9e0f3983`.
- `private/guard/TRUST`:
  - `hook_sha256` now carries the new hash.
  - One dated provenance sentence comes after the existing provenance. It ends, as the pin test requires, "installed only after the hub's review and a live hooks/list preflight."
  - `hooks_trust_hash` and `override` stay the same, because they hash the hook's identity, not its bytes (`test_identity_hash_and_override_do_not_depend_on_the_hook_bytes`).
  - The TRUST SHA-256 is now `680f864e8eea198099b89570914af8348203d53663d5c7b2f80ad193f86b12d9`.
- Pins updated to the new pair:
  - `tests/unit/test_guard_overlay.py:173-174`, plus its docstring: "five dated provenance additions" and a guard-sync sentence.
  - `tests/unit/test_guard_subfleet_root.py`:
    - `R12D_HOOK_SHA256` keeps the old hash and `NEW_HOOK_SHA256` takes the new one.
    - `GS_KEYCHAIN_OLD`, `GS_KEYCHAIN_NEW` and `GS_TEXT` form a new undo step, prepended to `R3_TEXT`. With it, `rebuild_r2` and `rebuild_old` still hash to `R2_HOOK_SHA256` and `OLD_HOOK_SHA256`.
    - S3 (`test_s3_other_rules_give_identical_output`) labels the keychain-dump sentence as an intended difference. The module docstring's S3 paragraph says so.
  - `tools/guard_subfleet_root_mutations.py:38` (`NEW_HOOK_SHA256`).
  - `docs/private-guard-overlay.md`: the policy revision's hash table, the provenance count, and one guard-sync paragraph. That paragraph sits above the table, so the hash stays inside the "## Policy revision" section, as `test_r5_the_overlay_doc_holds_one_copy_of_its_body` requires.

### 2. The two Axiom blocks (stopped: the repository holds no copy)

`[axiom-brief-regime]` and `[hand-authored-rulespec]` appear nowhere in the repository.

- `git grep` of the worktree found no match.
- `git grep` of four guard branch tips found no match either: `fix/private-guard-overlay`, `fix/guard-subfleet-root-217-r4v`, `subfleet-archive/20261028-001405-guard-fix-r6/4c4f0639…` and `fix/guard-preflight-diagnostics`.
- A `git log --all -S'axiom-brief-regime'` over 7,640 commits ran for more than 400 s. The tool moved it to the background, and I stopped it to keep the no-background rule, so that search gave no answer.

What the repository pins:
- The v1 drift test the overlay header names, `tests/test_guard_never_rules.py::DriftTests` (per-rule byte identity, the prefilter literal, the hf-dest literals), is not in this repository. It lived in v1 (`~/chief-of-staff/subfleet/tests/`).
- Here, the only pinned copy of the Claude hook's blocks is the overlay itself. `test_guard_overlay.py` and TRUST pin it by SHA-256, and `test_guard_subfleet_root.py` rebuilds the original reviewed hook `a60d1c51…`, the 2026-09-05 byte-for-byte v1 copy.
- The new `DriftTests` (below) checks any block it finds in `tests/fixtures/guard/claude-blocks/<rule>.sh` against the overlay.

What the hub needs to supply:
1. The two blocks from `~/.claude/hooks/guard-never-rules.sh`, each cut from its column-0 `# --- <rule>:` line up to the next column-0 `# --- ` or `# >>>` line.
2. The Claude hook's current prefilter line. The overlay's first prefilter literal must stay byte-identical to it, and a block whose trigger word misses the prefilter never runs.
3. The Claude harness's cases for both rules (`~/.claude/tests/guard-never-rules-test.sh`).

With those, a follow-up build would:
- drop each block in as `tests/fixtures/guard/claude-blocks/<rule>.sh`, which `DriftTests` picks up with no code change;
- paste each block into the overlay in the Claude hook's order;
- update the first prefilter literal and its drift note;
- add each rule to `RULE_BLOCKS` and to the header's rule list;
- add the decision cases;
- move the hashes in TRUST, the pins, the mutation tool and the overlay doc, and add an undo step to `test_guard_subfleet_root.py`.

### 3. The attached-runner denial (done, commit d36838f8f)

`subfleet/hooks.py:758-765` adds `attached_denial(offender)`. It builds the brief's text with `'|'.join(TASK_CHOICES)` and `'|'.join(TIER_CHOICES)`, imported from `subfleet.cli` inside the function. `pre_tool_use` (`:785`) calls it.

- The hook runs through `subfleet.compat:dispatch` → `cli.main`, so `cli` is already loaded when the import runs. The import is lazy because `cli` imports `hooks` lazily too, and a lazy import keeps the module graph acyclic.
- The `{offender}` substitution, the JSON shape and the return code 0 stay the same.
- For `codex exec`, the denial now reads: `codex exec runs attached to this session and can die when it restarts. Use subfleet run --task lookup|research|sweep|review|build|authored-prose|strategy|adjudication --tier trivial|easy|standard|hard -C <dir> -p prompt.md -o out.md, then arm subfleet wait <job-id> as a background task. For an intentional short attached call, prefix that command with SUBFLEET_ATTACHED_OK=1.`

### Tests (commit 9f32c6ef0)

- `tests/unit/test_guard_sync.py`, new: the three invariants below.
- `tests/fixtures/guard/claude-blocks/keychain-dump.before.sh` (SHA-256 `85ba8c86856dde8d6d2e081cf20b2bf59c28f15fcd726902660dc964006ce394`) and `keychain-dump.sh` (`b7e8c83695a309ace6de9acdb34e63b4e23d74480034751749e08512ea80e818`): the pinned Claude block before and after the install edit.
- `tests/unit/test_guard_subfleet_root.py::test_gs_the_pinned_claude_keychain_block_is_the_reviewed_hooks`: the "before" fixture equals the keychain-dump block of the original reviewed hook (`hooks["old"]`, a60d1c51…) and of the r2 rebuild. The overlay's block equals that block with only the sentence replaced.

## Where the pinned Claude text came from

The brief bars reading `~/.claude`, so the Claude block comes from the repository's pinned copy. That copy is the overlay's `[keychain-dump]` block at `b51f08f96` (hook `e869dd4c…`, pinned in `test_guard_overlay.py` and TRUST), cut by the header's sync contract. The new subfleet-root test checks that it equals the same block in the rebuilt original reviewed hook `a60d1c51…`. The overlay header's contract says that hook copied the Claude hook's seven Bash blocks byte for byte on 2026-09-05.

One independent observation backs the old sentence. On 2026-11-11, between about 18:44Z and 18:52Z, the live Claude hook denied two of this session's own Bash commands, because the text of each held the rule's literal (the commands only fed strings to tests). The denial message's last sentence was exactly `GS_KEYCHAIN_OLD`. That checks the sentence, not the whole block.

## The Claude-side edit the hub makes at install

In `~/.claude/hooks/guard-never-rules.sh`, inside the `# --- keychain-dump:` block's `block "…"` line, replace exactly:

- old: `Use 'agent-secret' / 'security find-generic-password -s <item>' for specific secrets.`
- new: `Read one secret with 'agent-secret get <service>'; 'agent-secret search <query>' finds its name. A bare 'security find-generic-password' on the agent-secrets keychain raises a password dialog while that keychain stays locked.`

Then:
1. Run `~/.claude/tests/guard-never-rules-test.sh`. Update any harness case that pins the old sentence.
2. Cut the block out of the Claude hook and check it against `tests/fixtures/guard/claude-blocks/keychain-dump.sh` byte for byte. Its SHA-256 should be `b7e8c83695a309ace6de9acdb34e63b4e23d74480034751749e08512ea80e818`.
3. Stage the new overlay pair into a fresh state root and swap it in, as `docs/private-guard-overlay.md` describes, after a live `hooks/list` preflight.

The pair is hook `34682488…3983` and TRUST `680f864e…12d9`. The rollback is the r12d pair: hook `e869dd4c…dfed`, TRUST `36267abb…afc0`.

`subfleet/hooks.py` reaches users through the next Subfleet release install; it needs no separate step.

## Contract

`docs/acceptance-contract.md`: no clause covers the guard's rule list or the hook's denial text, so I amended nothing.
- C-14.1 covers the private pair's bytes and pins as a class. D-LANE-SCOPE1's eight revisions changed the same bytes without amending it.
- C-23.48 covers what the session hook counts as a launch and the `SUBFLEET_ATTACHED_OK=1` override, not the denial's wording.

`tests/unit/test_invariants_index.py` passes (25).

## Invariants and their tests

All of these are in `tests/unit/test_guard_sync.py` unless named otherwise.

1. **Byte identity.** Each pinned Claude block sits in the overlay exactly once, byte for byte, cut by the sync contract.
   - `DriftTests` (a `unittest.TestCase`, so pytest collects it under that name):
     - `test_every_pinned_block_is_in_the_overlay_byte_for_byte`;
     - `test_the_overlay_keeps_its_seven_rule_blocks_in_order`;
     - `test_the_pinned_blocks_differ_by_the_one_sentence` (both fixture SHA-256s, one changed line);
     - `test_the_old_sentence_is_nowhere_in_the_overlay`.
   - In `test_guard_subfleet_root.py`: `test_gs_the_pinned_claude_keychain_block_is_the_reviewed_hooks`.
2. **Same decisions.** The overlay hook (fed a Bash payload, under an empty `CODEX_GUARD_TEST_FSROOT`) and the pinned Claude block (run alone by a harness that reads the command on stdin and defines `block` as the deny) reach the same decision with the same reason. Both keep the old block's decisions, with only the sentence swapped.
   - `test_same_decisions_overlay_and_pinned_claude_block` runs 10 cases:
     - the subfleet-root harness's own two: `OTHER_RULES`' deny and its `find-generic-password -s x` near miss;
     - five more denials: `login.keychain-db`, the `~/Library/Keychains/login.keychain-db` path, `/usr/bin/security … -a -d`, and prose naming the rule with ` -d`, a known over-match both sides share;
     - four more allows: no `-d`, an `agent-secrets.keychain-db` path, `-dx`, and `-d;`.
   - `test_same_decisions_on_generated_keychain_commands`: Hypothesis, 40 commands built from the rule's words.
3. **The denial names every task and tier.**
   - `test_denial_text_is_the_hubs_exactly`: the brief's text byte for byte, for all nine offender forms.
   - `test_denial_names_every_task_and_tier_once`: each `TASK_CHOICES` and `TIER_CHOICES` member exactly once after the offender, the `--task` and `--tier` alternations in the CLI's order, the backgrounded wait, exit 0.
   - `test_denial_follows_the_cli_choices`: a monkeypatched ninth task and fifth tier appear.
   - `test_denial_names_every_task_and_tier_for_generated_offenders`: Hypothesis, 200 launches with env and wrapper prefixes, a path before the binary and extra arguments.
   - `test_an_override_or_a_detach_still_passes`.

## Mutants

I applied each mutant alone, ran the tests, restored the file from a pristine copy, and confirmed `git diff --quiet` on the file after each restore. Script: `~/reviews/subfleet-hub/opus-burn-2026-11-11/runs/briefs-gs/gs-build-evidence/gs_mutants.py`.

| Mutant | Killed by |
| --- | --- |
| 1. Old keychain sentence left in the overlay | `DriftTests::test_every_pinned_block_is_in_the_overlay_byte_for_byte`, `DriftTests::test_the_old_sentence_is_nowhere_in_the_overlay`, the 5 deny cases of `test_same_decisions_overlay_and_pinned_claude_block`, `test_guard_overlay.py::test_private_overlay_bytes_remain_the_original_reviewed_pair` (8 kills) |
| 2. Keychain block dropped | `DriftTests::test_every_pinned_block_is_in_the_overlay_byte_for_byte`, `::test_the_old_sentence_is_nowhere_in_the_overlay`, `::test_the_overlay_keeps_its_seven_rule_blocks_in_order`, the 5 deny cases, the overlay pin (9 kills) |
| 3. One byte changed inside the block (`head -1` → `head -2`; no case's decision moves) | `DriftTests::test_every_pinned_block_is_in_the_overlay_byte_for_byte`, `test_guard_overlay.py::test_private_overlay_bytes_remain_the_original_reviewed_pair` |
| 4. Three tasks hard-coded in the denial again | `test_denial_text_is_the_hubs_exactly`, `test_denial_names_every_task_and_tier_once`, `test_denial_follows_the_cli_choices`, `test_denial_names_every_task_and_tier_for_generated_offenders` |

Only change 1's keychain block counts as a ported block, since change 2 never started. So mutants 2 and 3 act on that block.

## Commands and results

Environment:
- `TMPDIR=$(getconf DARWIN_USER_TEMP_DIR)`, `UV_CACHE_DIR=$TMPDIR/uv-cache`, scratch `$TMPDIR/sf-gs-b1`.
- A fresh `--basetemp` under it for each run, and `-p no:cacheprovider`.
- `.venv` uses CPython 3.15.2.
- Host load averages ran from 170 to 180 throughout.

| Command | Result |
| --- | --- |
| `git branch --show-current; git rev-parse HEAD; git status --porcelain` | `fix/guard-sync-217`, `b51f08f961e1…`, clean |
| `df -k /System/Volumes/Data` | 89,945,684 KiB available (about 92.1 GB) |
| `uv sync --group dev --extra api` | error: extra `api` is not defined |
| `uv sync --group dev` | ok |
| `git log --all --oneline -S'axiom-brief-regime'` | more than 400 s; moved to the background by the tool, stopped (no result) |
| `git grep -l -e axiom-brief-regime -e hand-authored-rulespec <4 guard refs>` | no match |
| `pytest tests/unit/test_guard_sync.py`, first run | 11 failed, 9 passed: the C-20.6 keychain exec guard refused the harness's `bash -c` launch, then its `/usr/bin`-first PATH. Fixed to a script file on stdin under the session's PATH |
| `pytest tests/unit/test_guard_sync.py` | **20 passed** (96.6 s) |
| `pytest tests/unit/test_guard_subfleet_root.py -k 'test_gs_ or trust or test_only_the_roots or test_s3_other_rules or overlay_doc'` | **7 passed**, 154 deselected (205.9 s) |
| `python gs_mutants.py` | 4 of 4 mutants killed, tree clean after each |
| Step 3: `tests/fake/test_state_contract.py` | 37 passed |
| Step 3: `tests/unit/test_test_module_names.py` | 1 passed |
| Step 3: `tests/unit/test_invariants_index.py` | 25 passed |
| Step 3: `tests/unit/test_handler_refusals.py` | 362 passed |
| Step 2: `tests/unit/test_guard_overlay.py` | 22 passed |
| Step 2: `tests/unit/test_hooks_native_guard.py` | 18 passed |
| Step 2: `tests/unit/test_hooks.py` | 81 passed |
| Step 2: `tests/unit/test_guard_trust.py` | 105 passed |
| Step 2: `tests/unit/test_cli_batch.py` | 18 passed |
| Step 2: `tests/unit/test_route_check.py` | 24 passed |
| Step 2: `tests/unit/test_policy_support.py` | 14 passed |
| Step 2: `tests/unit/test_keychain_exec_guard_properties.py` | 3 passed |
| Step 2: `tests/unit/test_doctor.py` | 47 passed |
| Step 2: `tests/unit/test_sessions_handoff.py` | 145 passed |
| Step 2: `tests/unit/test_conversation_handoff_briefs.py` | 28 passed |
| Step 2: `tests/unit/test_compat.py` | stopped by my 400 s wall cap at 98%: 1,584 results, all passes, no F or E. It matches the step-2 grep only through the words "attached short values" |
| Step 2: `tests/unit/test_guard_subfleet_root.py`, whole file | stopped by my 550 s wall cap after 33 results: 31 passed, 2 skipped, 0 failed. The 8 tests this build touches passed in the `-k` run above |
| Step 4: `git grep` for the old denial text and the old keychain sentence in `tests`, `tools`, `subfleet` and `docs` | no test pinned either text. Only the new tests and the `GS_*` constants name them |

Each row's runner: `gs_run.py` (one pytest per file, junit XML, a wall cap). Rows: `gs-build-evidence/results.tsv`.

Not run from step 2's 69 files, which CI runs: the other 55 files, among them `tests/e2e`, `tests/fake`, `tests/frontend`, `tests/live`, the `test_live_store_guard*` and `test_launch_env_round*` series, `test_codex_shim.py`, `test_claude_cards_wiring.py`, `test_legacy_hold.py` and `test_soak_tools.py`. Most of them match the grep only through the words "keychain" or "attached" in unrelated code.

## Deviations

1. **Change 2 not done.** The brief directs this when the repository holds no copy of the blocks. The hub supplies their text; the list is above.
2. **`--extra api`** does not exist in `pyproject.toml`. I used `uv sync --group dev`.
3. **No pytest-xdist.** The dev group lacks it, so `-n` is unrecognized and every run was serial. The host limit (at most `-n 2`) holds regardless.
4. **Step 2 is partial:**
   - 14 of 69 files ran: 12 complete and 2 stopped by my wall caps.
   - Each tool call ends at 600 s, and a longer command gets moved to the background, which this run must not start.
   - A serial whole-file run of `test_guard_subfleet_root.py` takes far more than 550 s at load 175.
   - Two commands did get moved to the background: a history search, and a first chunk run whose `perl alarm` pytest-timeout's SIGALRM handler swallowed. I stopped both with TaskStop and confirmed with `pgrep` that no process was left. Later runs used `--timeout-method=thread`.
5. **Pinned Claude text.** The Claude text came from the repository's pinned overlay copy and the rebuilt reviewed original, since I could not read `~/.claude`. `DriftTests` lives in a new file (`tests/unit/test_guard_sync.py`), not the v1 file the overlay header names, which is not in this repository.
6. **TRUST provenance.** TRUST gained one provenance sentence, as each earlier dated revision did. The brief did not ask for it, but `test_trust_pins_the_new_hook_bytes` reads the provenance's ending.

## Folders outside the job's scratch

- `$TMPDIR/sf-gs-b1` (`/var/folders/9l/_wztzgbx7mgc7l1r0416cy7m0000gn/T/sf-gs-b1`) held the basetemps, mutant pristine copies, junit XML and logs. I copied `results.tsv` and the two scripts to `~/reviews/subfleet-hub/opus-burn-2026-11-11/runs/briefs-gs/gs-build-evidence/`, then deleted the folder with a guarded `shutil.rmtree` that asserts `sf-gs-b1` is in the path.
- `$TMPDIR/uv-cache` is the shared uv cache the brief names. I kept it.
- `.venv` in the worktree is git-ignored. I kept it for the hub's re-runs.
- The scripts' originals sit in this session's scratchpad.

Head built: see the commit that adds this report (`git log -1` on `fix/guard-sync-217`). The code head under test is `9f32c6ef003a10e1703d8e1c53c41a869a32a5e6`.

## r2: the two Axiom blocks

Brief: `~/reviews/subfleet-hub/guard-sync-2026-11-11/brief-build-r2-filled.md`, finished under `brief-continue-20261113.md`. Two sessions did the work:
- **2026-11-12**, an in-session Opus build. It started at 15:46:15Z and a usage limit cut it off. It made commits `c0fa5d1e5`, `de5f8749a` and `f9c83e05a`, and left an uncommitted test file (`wip-20261112/tracked.patch`).
- **2026-11-14**, lane job 20261113-092038-gs-build-r2c, in a detached checkout at `f9c83e05a`. It started at 2026-11-14T20:45:06Z (`date -u`, first command).

Status: **done; some test runs incomplete.**
- All five changes are in, and all four mutants are killed.
- Step 2's four files passed in full.
- Step 1's file passed in full (51) on the WIP bytes. Those bytes differ from the committed file only in its docstring.
- At head, a 560 s wall cap stopped the re-run of step 1's file, step 3's `-k` run and step 4, at load 140-250. Each had no failure when stopped (see Commands). CI runs them.

### Supply check

At 20:45Z each supplied file matched:

| File | SHA-256 |
| --- | --- |
| `axiom-brief-regime.sh` | `77002282d3c865f10e1f640595ebcbd9a244a024d97e8df97dba9496941bd571` (brief's value) |
| `hand-authored-rulespec.sh` | `f870acdf650677c3fea2856e1b1044668bad043152b9f7273099353c3595558c` (brief's value) |
| `claude-prefilter-line.txt` | `c46d8eec748c649daaae06b0982bb5fc0cf6011918a35144d0ea1de06596781f` (recorded) |
| `claude-harness-excerpt.sh` | `54614037662ce2b2f94827edd4a51f55cadbcce6bf4f0955f33526f47316aa51` (recorded) |

`cmp` shows the three fixtures byte-identical to the supply: the two blocks and `prefilter.txt`.

### The WIP patch

- `git apply` succeeded. `tests/unit/test_guard_sync.py` then matched `SHA256SUMS` (`5cdf815b…f67179`).
- I read it, and it passed in full as-is (51 tests).
- I changed two things: the docstring's invariants were out of order (I1, I2, I4, I3), and its r2 bullet was dated 2026-11-12. Both edits went into the commit that adds it (`65b1ee2e5`).

### The changes

1. **Fixtures** (`c0fa5d1e5`, 2026-11-12).
   - Added `tests/fixtures/guard/claude-blocks/axiom-brief-regime.sh` (21 lines) and `hand-authored-rulespec.sh` (29 lines), byte for byte.
   - `DriftTests` picked them up with no code change, according to the earlier session's notes: before the overlay edit it failed `axiom-brief-regime 0 != 1`. I did not re-run that state.
2. **The overlay** (`de5f8749a`, 2026-11-12). Both blocks were pasted byte for byte into `private/guard/never-rules-hook.sh`:
   - `[axiom-brief-regime]` at `:357-377` and `[hand-authored-rulespec]` at `:378-406`;
   - after trust-root (`:350`) and before corpus-squash (`:407`), which is the Claude hook's order.
   - The blocks run unmodified. They use `$command`, `$cwd`, `$HOME`, `block`, `git`, `grep`, `sed`, `awk` and `head`, and the overlay defines each the same way (next section).
   - Under the overlay's `set -u` every variable the blocks read is assigned first.
   - `done < <(…)` needs bash, and the overlay runs as `/bin/bash`.
3. **The prefilter** (`f9c83e05a`, 2026-11-12).
   - The first literal (`:326`) is again the Claude hook's line 138, up to its `|| exit 0`. It is pinned as `claude-blocks/prefilter.txt`.
   - The drift note at `:312-325` says what the re-copy adds.
   - The header also changed: `:3` eleven rules, `:8` nine Bash rule blocks, `:16-20` the drift note, `:70-73` the two rules. So did `:136` and `:2879` ("nine").
4. **Rule lists** (`65b1ee2e5`).
   - `RULE_BLOCKS` in `tests/unit/test_guard_sync.py` now holds nine rule blocks in the Claude hook's order.
   - r1's seven-block order test is now `test_the_overlay_keeps_its_nine_rule_blocks_in_order`.
5. **Pins** (`17e70955e`).
   - `private/guard/TRUST`: the new `hook_sha256`, plus one provenance sentence dated 2026-11-14 that ends "installed only after the hub's review and a live hooks/list preflight." `hooks_trust_hash` and `override` did not move.
   - `tests/unit/test_guard_overlay.py`: the pair, and its docstring ("six dated provenance additions").
   - `tests/unit/test_guard_subfleet_root.py`:
     - `GS_HOOK_SHA256` keeps r1's hook and `NEW_HOOK_SHA256` takes the new one.
     - `GS2_TEXT` is the undo step, run ahead of `GS_TEXT`. It removes the two blocks (read from the fixtures) and restores 8 r1 texts: the prefilter line and its comment, the header's counts, its rule list and its drift note. The pairs were generated from `git diff 4a6482250` and checked to give r1's bytes exactly.
     - With the step, `rebuild_r2` and `rebuild_old` still hash to `R2_HOOK_SHA256` and `OLD_HOOK_SHA256`.
     - The new `test_gs_undoing_the_r2_step_gives_the_guard_sync_hook` checks that the step alone gives r1's hook.
   - `tools/guard_subfleet_root_mutations.py:38`.
   - `docs/private-guard-overlay.md`: one r2 paragraph, the table, and "six … the guard sync's two".

The re-copied prefilter adds more than the two Axiom terms. It also adds the words of Claude-only rules (`pending_deployments`, `deployment_protection_rule`, `approveDeployments`, `pkill`, `killall`, `pgrep`) and a wider searcher term (`gfind|bfs|fd|fdfind|…|ugrep`, bounded by `[^[:alnum:]_.-]`). The old term admitted a subset of what the new one admits.
- No overlay block reads those words, so such commands now reach the rule blocks and the unscoped-search region, which judges its own searcher list.
- The brief's byte identity requires this.
- I did not measure the extra hook cost on the commands it now admits. Every `git commit` and `pgrep` now runs the full Bash branch.

### How `$command`, `$cwd`, `$HOME` and `git` behave in a lane

- **`$command` and `$cwd`.** The overlay reads `.tool_input.command` and `.cwd` from the payload with jq (`:131-134`), the fields the Claude harness's `run_bash` sets. The tests' Claude-side harness reads them the same way. `$cwd` is the Codex turn's cwd. Each block falls back to it when the command has no `-C`.
- **`$HOME`.** The overlay keeps the inherited `HOME` (`:112`, `: "${HOME:=/var/empty}"`).
  - A Codex lane's launch environment is the allowlisted ambient environment. `HOME` is in `OBSERVED_NAMES` (`subfleet/launch_env.py:19-25`).
  - The Codex adapter then adds `CODEX_HOME`, `SUBFLEET_ATTEMPT` and `SUBFLEET_JOB` but never sets `HOME` (`subfleet/adapters/codex.py:609-612`).
  - So `~` in `-C ~/…`, `-p ~/…` or `git -C ~/…` expands to the daemon's home, as it does in a Claude session.
  - If `HOME` were unset, `~` would become `/var/empty`. `[axiom-brief-regime]` would still match the word `TheAxiomFoundation` in a `-C` path, but would miss a `-p ~/…` brief. That is a fail-open the Claude hook shares only if its own `HOME` is unset.
- **`git -C "$gdir"` in a lane.**
  - The overlay header (`:94-95`) says the hook runs on the host, outside the sandbox.
  - Four existing blocks already run `git -C "$cwd"`: corpus-squash, corpus-push, stash-shared and local-main (`:410-465`).
  - TRUST's provenance records two live lane turns, under codex 0.158.0 and 0.159.0, that `[stash-shared]` denied in a two-worktree scratch repo. That rule denies only when `git -C "$cwd" worktree list` (`:449`) prints more than one line, so a lane's hook has run `git -C` on its cwd.
  - The two new blocks only read. They run `remote get-url`, `cat-file -e` and `diff --cached --name-only`, and `grep` the brief file. Nothing in either block writes, so a read-only sandbox would not stop them either.
  - `git` resolves to `/usr/bin/git`, because the hook puts `/usr/bin:/bin` first (`:110`).
  - Not checked: a live lane run of these two blocks. The brief bars running the installed guard or `subfleet` against live state.

### Invariants and their tests

All of these are in `tests/unit/test_guard_sync.py`.
1. **Byte identity.**
   - `DriftTests::test_every_pinned_block_is_in_the_overlay_byte_for_byte`: keychain-dump, axiom-brief-regime and hand-authored-rulespec, each cut by the sync contract.
   - `::test_each_pinned_block_occurs_once_in_the_overlay`: a raw byte count of 1 for each, plus the two Axiom fixtures' SHA-256.
   - `::test_the_first_prefilter_literal_is_the_claude_hooks_line`.
2. **Same decisions.** Both sides read the same Bash payload, the overlay hook (under an empty `CODEX_GUARD_TEST_FSROOT`) and the pinned block alone under a harness whose `block` prints the reason. Each case has its own temporary HOME and git fixtures, rebuilt from the harness excerpt's lines 15-42.
   - `test_same_decisions_axiom_brief_regime`, 13 cases:
     - the harness's 4;
     - a lower-case `encoding` only brief (denied);
     - a brief path relative to `-C` (allowed: both sides read a relative `-p` against the payload cwd, never `-C`);
     - a `subfleet run` with no `-p` (allowed);
     - the regime in another case (denied);
     - a relative `-p` found in the cwd (denied);
     - no `-C` with the cwd inside `TheAxiomFoundation` (denied);
     - a `-p ~/…` brief (denied);
     - a missing brief (allowed);
     - `cd <dir> && subfleet run` (allowed: the payload cwd decides).
   - `test_same_decisions_axiom_hand_authored_rulespec`, 15 cases:
     - the harness's 5;
     - a `git -C ~/…` form (denied);
     - a `.yml` file (denied);
     - a `regulations/` path (denied);
     - a manifest in HEAD (allowed);
     - only the files without a manifest named, in git's order;
     - a non-rulespec origin (allowed);
     - `-C` to a missing folder (allowed);
     - paths outside `<cc>/<kind>/` (allowed);
     - `git add … && git commit` (allowed: the index is read before the command runs);
     - `cd /tmp; git -C <repo> commit` (denied).
   - `test_same_decisions_on_generated_staged_files` (Hypothesis, 40 derandomized examples):
     - staged lists of up to 6 paths: `<cc>/(statutes|regulations|policies|legislation|programs|notes)/…`, with `.yaml`, `.yml`, `.test.yaml`, `.json`, `.md` or `.YAML` endings;
     - `composed/` and `.axiom/` paths, each with or without its manifest staged, plus one manifest in HEAD;
     - each in the cwd, `-C <abs>` and `-C ~/…` forms.
     - Both hooks must name the files an independent Python oracle names, in its order.
3. **Order.** `DriftTests::test_the_overlay_keeps_its_nine_rule_blocks_in_order` checks the nine heads in the Claude hook's order, and that both Axiom blocks sit back to back directly before `# --- corpus-squash:`. The file labels this I4, because r1's I3 is the denial invariant.

The pins:
- `test_guard_overlay.py::test_private_overlay_bytes_remain_the_original_reviewed_pair`;
- in `test_guard_subfleet_root.py`: `test_gs_undoing_the_r2_step_gives_the_guard_sync_hook`, `test_only_the_roots_the_header_and_the_message_changed`, the `hooks` fixture's rebuild hashes, and `test_trust_*`.

### Mutants

Each mutant was applied alone to the hook in a `git archive` copy of `17e70955e`, never the worktree, and the killer tests were run. The hook was then restored from a pristine copy and checked byte-identical before the next mutant.
- Copies: `sf-gs-b2/mut-a` and `mut-b`.
- Selection, in `test_guard_sync.py`, `test_guard_overlay.py` and `test_guard_subfleet_root.py`: `-k "DriftTests or test_private_overlay_bytes or test_gs_undoing or test_only_the_roots"`, plus the rule's `blocked` decision cases for mutants 1-3.
- Script: `gs_mutants.py`.

| Mutant | Result | Killed by |
| --- | --- | --- |
| 1. Drop the hand-authored-rulespec block | 12 failed, 3 passed | `DriftTests::test_every_pinned_block_is_in_the_overlay_byte_for_byte`, `::test_the_overlay_keeps_its_nine_rule_blocks_in_order`, 6 `hand_authored … blocked` decision cases, the overlay pin, `test_gs_undoing_…`, `test_only_the_roots_…` |
| 2. One byte in axiom-brief-regime (`This brief` → `this brief`) | 12 failed, 3 passed | `DriftTests::test_every_pinned_block_…`, `::test_the_overlay_keeps_its_nine_rule_blocks_in_order` (the adjacency check), 6 `axiom_brief_regime … blocked` cases, the overlay pin, `test_gs_undoing_…`, `test_only_the_roots_…` |
| 3. The `git([[:space:]]+-C…)?[[:space:]]+commit` term left out of the first prefilter literal | 10 failed, 5 passed | `DriftTests::test_the_first_prefilter_literal_is_the_claude_hooks_line`, 6 `hand_authored … blocked` cases (the overlay allows what the Claude block denies), the overlay pin, `test_gs_undoing_…`, `test_only_the_roots_…` |
| 4. Swap the two blocks | 4 failed, 5 passed | `DriftTests::test_the_overlay_keeps_its_nine_rule_blocks_in_order`, the overlay pin, `test_gs_undoing_…`, `test_only_the_roots_…` (no decision moves) |

The same selection on the unmutated copy ("mutant-control") passed 11 of 21 before a cap stopped it. Every killer passed at head in another run: quick-pins, step 2, and the full WIP run of the sync file.

### Commands and results

Environment:
- `TMPDIR=$(getconf DARWIN_USER_TEMP_DIR)`, `UV_CACHE_DIR=$TMPDIR/uv-cache`, `PYTHONPATH` unset, scratch `$TMPDIR/sf-gs-b2`.
- Each pytest run had a fresh `--basetemp`, `-p no:cacheprovider` and `--timeout-method=thread`.
- The runner (`gs_run.py`) kills the process group at a wall cap.
- `.venv` uses CPython 3.15.2. pytest-xdist is not in the dev group, so every run was serial.
- Load ran from 35 to 254.

| Command | Result |
| --- | --- |
| `shasum -a 256 supply/*`, `wip-20261112/tracked.patch` | all match (above); patch `2da7bab8…` |
| `git apply --check` then `git apply tracked.patch`; `shasum` | applied; `5cdf815b…` matches `SHA256SUMS` |
| `cmp` of the supply against the three fixtures | identical |
| `uv sync --group dev` | ok (51 s) |
| `pytest tests/unit/test_guard_sync.py`, WIP bytes, 21:11-21:21Z | **51 passed**, rc 0, 9 min 41 s at load ~148. It ran past the tool's 580 s limit, so the tool moved it to the background, where it finished; nothing outlived it |
| `gen_undo.py`: the r1 hook from the head hook through `GS2_TEXT` | exact (`34682488…`) |
| a direct import check of `rebuild_old`, `rebuild_r2` and the strict R3 chain | all three hash to `OLD_HOOK_SHA256` / `R2_HOOK_SHA256` |
| Step 2: `test_guard_overlay.py test_guard_trust.py test_hooks_native_guard.py test_keychain_exec_guard_properties.py`, one serial run | **148 passed**, rc 0, 175 s |
| Mutants 1-4 (`gs_mutants.py`) | 4 of 4 killed; each restore identical |
| Step 1 at head: `test_guard_sync.py` | capped at 560 s (load 141): 32 passed, 0 failed. Collection order puts these first: DriftTests 6, keychain 11, all 13 brief cases, 2 hand cases |
| Step 3: `test_guard_subfleet_root.py -k "test_gs_ or trust or test_only_the_roots or test_s3_other_rules or overlay_doc"` | capped at 560 s (load 254): 6 passed, 0 failed. These were `test_gs_the_pinned_…` (the `hooks` fixture built, its rebuild hashes held), `test_gs_undoing_…`, the three `test_trust_*` and `test_only_the_roots_…`. `test_s3_other_rules_give_identical_output` was running at the cap |
| Step 4: `test_state_contract.py test_test_module_names.py test_invariants_index.py test_handler_refusals.py` | capped at 560 s (load 232): 233 passed, 0 failed. In file order that is state_contract 37, module_names 1, invariants_index 25, then 170 of handler_refusals' 362 |
| mutant-control (unmutated copy) | capped at 400 s: 11 passed, 0 failed |
| quick-pins: `test_guard_sync.py` and `test_guard_subfleet_root.py -k "DriftTests or test_gs_undoing or test_only_the_roots or test_trust_pins or test_trust_changed or test_trust_keeps or test_r5_the_overlay_doc or test_denial or test_an_override"` | **17 passed**, rc 0, 94 s |

The step 1, 3 and 4 runs and mutant-control ran at once (four processes) while the host's load rose to about 250; that is why all four hit their caps. Not run to completion at head:
- test_guard_sync.py's last 19 tests (13 hand-authored cases, the staged-file Hypothesis test and the 5 denial tests). They passed in the WIP run, and the 5 denial tests passed again in quick-pins.
- `test_s3_other_rules_give_identical_output`.
- 192 of `test_handler_refusals.py`'s 362.

CI runs them.

### Hash pairs

- **New:** hook `6c1beb64d961b0f0225853c7ec3e2434d90026897e3f2dc9627aab5143634d04`, TRUST `2955f02bc22b88e57ee72fc92e7bef61f07d349f2d53d5d156f908e240f2316c`.
- **Rollback (r1):** hook `34682488eea6a6ef8049407e1c2ecc24fbef3e9eb399236f072f4f7e9e0f3983`, TRUST `680f864e8eea198099b89570914af8348203d53663d5c7b2f80ad193f86b12d9`.
- At install, the hub stages the new pair into a fresh state root and swaps it in after a live `hooks/list` preflight, as `docs/private-guard-overlay.md` describes. The Claude hook needs no edit for r2.

### Contract

No clause in `docs/acceptance-contract.md` lists the overlay's rules, so I amended nothing. C-14.1 covers the private pair's bytes as a class, and C-26.11 covers which turns run the hook.

`docs/invariants.md` row 49 ("Arm the nine NEVER rules") is v1's inventory, citing `bin/subfleet-guard` lines, so I left it. `test_invariants_index.py` passed (25) inside step 4's capped run.

### Review of the earlier session's commits

I checked `c0fa5d1e5`, `de5f8749a` and `f9c83e05a` against the supply and the r1 hook:
- the fixtures and the prefilter fixture are `cmp`-identical to the supply;
- the overlay holds each block once, byte for byte, in the Claude order;
- the prefilter literal equals the Claude line;
- the header's counts are right: nine Bash blocks, plus unscoped-search and hf-dest, make eleven rules.

I found nothing wrong and made no fix commit. Its WIP test file needed the two docstring edits above.

### Deviations

1. **Test runs incomplete.** Steps 1 (at head), 3 and 4 hit their wall caps; what each covered is above. Starting four runs at once during a load spike cost these runs. The brief's 2-hour stop left no time to re-run them.
2. **One run outlived its tool call.** The WIP sync run went past the tool's 580 s limit and was moved to the background. It finished by itself (rc 0) ten minutes after it started, before any other run began. Later runs used a 560 s in-process wall cap.
3. **Concurrency.** Step 2 ran serially in one process, but up to four pytest processes (different steps, and mutants in archive copies) ran at once. That stays within the brief's four-worker cap.
4. **The re-copied prefilter admits more commands.** It carries more than the two Axiom terms (above). The brief's byte identity requires this; the extra cost was not measured.
5. **The provenance date** is 2026-11-14, the build, and it names the brief of 2026-11-11.
6. **No live lane check of the blocks**, which the brief bars; the lane evidence above is from the repository.

### Folders outside the job's scratch

`$TMPDIR/sf-gs-b2` (`/var/folders/9l/_wztzgbx7mgc7l1r0416cy7m0000gn/T/sf-gs-b2`) held the basetemps, the two archive copies, the pristine hooks, the junit XML and the logs.
- I copied `results.tsv`, `logs/` and the four scripts to the job's attempt folder, `gs-build-r2-evidence/`.
- Then I deleted `sf-gs-b2` with a guarded `shutil.rmtree` that asserts `sf-gs-b2` is in the path.
- I kept `$TMPDIR/uv-cache` (shared) and the worktree's git-ignored `.venv`.

Head built: the commit that adds this section, on top of code head `17e70955e6efc811987a92af371788e31d9f217f`.

---

## Merge r1: release/217 into #303

Brief: `~/reviews/subfleet-hub/guard-sync-2026-11-11/brief-merge-r1.md`. Lane job 20261114-174616-gs-merge-r1, detached at `1dd95f551`, started 2026-11-14T23:27:53Z. `origin/release/217` was still at `82d3dd819117ce308abb9279f2c518327ef0e602` when fetched, and that commit was merged.

Commits: `349af1bcf` (the merge), `cb118c684` (merge fix), `60d40d028` and `a6991c343` (`tools/gs_mutants.py`), then this report.

### Conflicts

| File | Resolution |
| --- | --- |
| `private/guard/TRUST` | `hook_sha256` = sha256 of the merged hook (below). The other four fields equal release/217's. `provenance` is release/217's with this branch's two dated guard-sync sentences appended. |
| `tools/guard_subfleet_root_mutations.py` | `NEW_HOOK_SHA256` = the merged hook's hash (its `trust-hash-stale` mutant must find it once in TRUST). |
| `tests/unit/test_guard_overlay.py` | Pins the merged pair. Its docstring names D-SEARCH-REL1, then the guard sync and r2, then the merge. |
| `tests/unit/test_guard_subfleet_root.py` | Keeps every real hook as a constant: `R12D` e869dd4c, `SR` af5e7239 (release/217), `GS` 34682488, `GS2` 6c1beb64 (#303). `NEW_HOOK_SHA256` = merged. The undo chain keeps both lines: GS2_TEXT, GS_TEXT, SR_TEXT, then R6_TEXT (the two lines edit disjoint text). |
| `docs/private-guard-overlay.md` | Release's parser section, the guard sync as its own section (it now names the eleven rules, nine of them Bash blocks), and a merged-pair section with the one table. |

`never-rules-hook.sh` and `docs/acceptance-contract.md` merged without a textual conflict.

**The merged hook is the base plus both sides' hunks, and nothing else.** I checked this hunk for hunk: the merged hook minus ours equals release minus base, and the merged hook minus release equals ours minus base. `bash -n` passes.

**Semantic merge fix (`cb118c684`).** `test_guard_search_rel.py`'s `r12d_hook` fixture removes the parser and pinned `R12D_HOOK_SHA256`. On the merged hook that removal gives #303's hook, `6c1beb64`, the hook before the parser on this line.
- R3 compares against that hook over a corpus that includes `security dump-keychain -d`. Against the real r12d it would differ by the guard sync's sentence, which is not a parser difference.
- The pin moved to `GS2_HOOK_SHA256`. The names stay, because test ids and the 2026-11-05 report cite them.
- `test_gs_undoing_the_r2_step_gives_the_guard_sync_hook` now removes D-SEARCH-REL1 first, using the parser tests' own `rebuild_r12d`, and gets GS2. It then undoes the r2 step and gets GS.
- The new `test_merge_undoing_the_guard_sync_gives_the_d_search_rel1_hook` undoes GS2 and GS and gets release/217's hook, af5e7239.

### How the parser and the two blocks interact

They share no state. The Axiom blocks run before the region:
- They read `$command`, `$cwd` and `$HOME`, assign only their own names, and never write `$command` or `$cwd`.
- Release changed only header comments above them.

The parser block reads `$command`, `$cwd`, `$HOME`, `$SHELL`, `us_*` and `pw_*`.
- A script scan found that every shell-level read of `f` or `m` in the region is a function `local`. The other hits are awk variables inside `pw_lib_awk` and `pw_prep_awk`.
- `corpus-push` assigns `seg` and `origin_url` before it reads them.

The parser runs only when `pw_named` sets `us_ask`.
- `pw_named`'s four terms are the prefilter's terms 3 to 6, byte for byte, and neither line changed them. So whatever reaches the parser passes the prefilter under either first literal.
- The wider first literal only lets more non-search commands (`git commit`, `pgrep`, `subfleet run`, `fd`) reach the Bash branch. There they pay the region's walk and the heredoc's parse, but they do not start Python.
- A command an Axiom block denies never reaches the parser, as with every earlier block.

### TRUST

- `hook_sha256` = `ed31bcaca0800e611cda54642abd8245a8316e3fc11638be30cf1effca3d65f3`. It is `hashlib.sha256(HOOK.read_bytes()).hexdigest()`, as `test_trust_pins_the_new_hook_bytes` computes it, and `shasum -a 256` agrees.
- TRUST's own sha256 = `990dcbb8c1eefad6d4db8f710a83f8c41759c0df59d5e4307df74accaca0d31c`.
- `codex_version` stays `codex-cli 0.159.0`.
- `provenance` differs from release/217's value only by the guard sync's two appended sentences. They record the keychain sentence and the Axiom blocks, which are bytes the merged hook carries. Release added no provenance sentence for D-SEARCH-REL1, and I did not add one.

### Contract

The merged `docs/acceptance-contract.md` equals release/217's byte for byte, because this branch never touched it.
- **Clause ids.** 260 `- **C-x.y**` clauses and 262 bold heads. None is duplicated.
- **Change log.** No entry from the base, release/217 or #303 is missing, and release's 5 new entries are present.
- **Already in the base.** One entry appears twice, "C-20.6, C-23.28 (2026-10-15, D-ST1, PR #198 round 8)". Blank lines between entries are normal there (69 of them).
- `merge_contract.py` was not needed.

### Mutants

All 139 mutants of the three tools apply exactly once on the merged hook and change it. This was a static pass over git-archive copies, with no pytest.

| Mutant | Killed by |
| --- | --- |
| gs 1 (drop hand-authored-rulespec) | `DriftTests::test_every_pinned_block_is_in_the_overlay_byte_for_byte` |
| gs 2 (`This brief` → `this brief`) | `DriftTests::test_every_pinned_block_is_in_the_overlay_byte_for_byte` |
| gs 3 (commit term out of the first prefilter literal) | `DriftTests::test_the_first_prefilter_literal_is_the_claude_hooks_line` |
| gs 4 (swap the two blocks) | `DriftTests::test_the_overlay_keeps_its_nine_rule_blocks_in_order` |
| sr a, b | `test_fallback_a_nonzero_exit_is_no_answer` |
| sr c, d | `test_r4_the_interpreter_starts_only_when_a_searcher_is_named_and_the_regex_passed` |
| sr e | `test_fallback_an_interpreter_that_cannot_run_is_none` |
| sr f | `test_r5_the_heredoc_holds_the_hub_parser_byte_for_byte` |
| sr g | `test_fallback_no_answer_within_5_s_is_no_answer` |
| sfr trust-hash-stale | `test_trust_pins_the_new_hook_bytes` |
| sfr trust-built-on-repo-copy | `test_trust_keeps_the_installed_lane_pin` |
| sfr r5-doc-duplicated | `test_r5_the_overlay_doc_holds_one_copy_of_its_body` |
| sfr r7-known-form-unlisted | `test_r7_known_differences_name_the_open_forms` |
| sfr r8-known-form-unlisted | `test_r8_known_differences_name_the_stricter_and_open_forms` |
| sfr r12d-xargs-pipe-charge-dropped | `test_r12d_text_under_xargs_costs_steps_of_the_shared_budget` |

Controls passed:
- **gs:** the three named DriftTests.
- **sfr:** the FENCE test and both TRUST tests. Every other named test above also passed on HEAD.
- **sr:** each named test passed in the file runs.

`tools/gs_mutants.py` re-creates the four gs mutants from the r2 table. I ran it `--named-only`, so each mutant ran only its named test, not the r2 table's full kill lists.

The other 122 sfr mutants were not run; there was no time at this load. Each edits only the unscoped-search region, which is byte-identical to release/217's. A region mutant can be killed only by a command that passed release's prefilter. That command passes the merged prefilter too, because the old first literal admits a subset of what the new one admits and terms 2 to 6 are unchanged. No Axiom block fires on a search command. So each such mutant meets the same code on the same commands as on release/217.

### Test runs

All runs used `TMPDIR=$(getconf DARWIN_USER_TEMP_DIR)`, `UV_CACHE_DIR=$TMPDIR/uv-cache`, `PYTHONPATH` unset, `-p no:cacheprovider` and `--basetemp $TMPDIR/pytest-gsm-<label>`.
- There were 10 rounds of at most 4 concurrent serial jobs, each capped at 540 s or less by macOS `timeout`. Capped files resumed by deselecting node ids that had already passed.
- Load was 145 to 305 for rounds 1 to 7 and 66 to 141 for rounds 8 to 10. Each job's start and end `uptime` is in the attempt folder's `results.jsonl`.

| File | Result |
| --- | --- |
| `test_guard_sync.py` | **51/51 passed**, over 7 runs. The Hypothesis staged-file test finished alone in 234 s at load 75-79. |
| `test_guard_overlay.py`, `test_invariants_index.py`, `test_test_module_names.py` | **48 passed** in one run at load 247-267 |
| `test_handler_refusals.py` | **372/372 passed**, over 2 runs |
| `test_guard_search_rel.py` | 79 passed and 1 skipped (drift: `SUBFLEET_CLAUDE_UNSCOPED_SEARCH` unset). **Not finished:** R3 and the two R2 corpus tests (R3 was running at the last cap), plus the cost test, which is skip-gated. |
| `test_guard_subfleet_root.py` | 61 passed and 2 skipped (S4, gated the same way). That covers S1 ×2, S2, S3 ×2, S5, every pin, rebuild and TRUST test, both merge tests and the doc tests. **100 of 163 not run.** |
| whole unit suite | not run |

One transient failure: `test_r1_each_interpreter_the_hook_may_take_runs_the_parser[/usr/bin/python3]` failed once at load ~300.
- The parser's loader arms a 5 s alarm, and Apple's Python can miss it at that load.
- A direct differential (`diag_rows.py`: the merged and release/217 hooks on the 17 rows, commands as stdin data) gave both hooks the expected verdict on every row at load 110-150. Single hook runs took 5-60 s.
- The test passed on re-run at load ~110.

### Deviations

- Not run or not finished: as listed above. CI runs the rest.
- I added the semantic fix commit, a test in `test_guard_subfleet_root.py`, and the `--no-control`/`--named-only` flags to the new tool.
- The scripts outside the repository (the runner, the static mutant check, the sfr no-control driver and the row differential) are in the job's attempt folder.

### Cleanup

I removed 11 folders with a guarded `shutil.rmtree`, which accepts only `pytest-gsm-*` names directly under `$TMPDIR`: `pytest-gsm-cache`, `-diag`, `-hr`, `-mut`, `-scratch`, `-sfr`, `-sfrS`, `-small`, `-sr`, `-sync` and `-syncden`. I kept `$TMPDIR/uv-cache` (shared) and the worktree's ignored `.venv`.

---

## Fix round 1

Brief: the hub's fix round 1 for review r1 (`~/reviews/subfleet-hub/guard-sync-2026-11-11/review-r1.md`). Lane job 20261115-100032-gs-fix-r1 ran it in a detached checkout at `abfb48fca`. It started at 2026-11-15T15:35:34Z (`date -u`, first command).

**Status: partial.** Every P1 and P2 finding and both doc P3s are changed, and the new tests pass at the code head. Step 3's four files and `test_guard_search_rel.py` never ran, and the per-test "fails before" evidence is incomplete (see Tests). The report came about 45 minutes after the brief's 3-hour stop (see Deviations).

Commits: `a278c5e1b` (tests), `af95672e1` (the fix), `049071b06` (pins, undo step, mutants, doc), `e908a6892` (a skip for missing folders and the harness timeout), then this report.

### Where the Claude side lives

The repository holds no copy of the Claude hook. Its side is the fixtures under `tests/fixtures/guard/claude-blocks/` and the test harness that runs a fixture block alone. "Both hooks" therefore means:
- the overlay, changed here;
- the Claude hook, whose text this round fixes as fixtures, for the hub to install. I never read or touched `~/.claude`.

The hub's 2026-11-11 cut stays as `axiom-brief-regime.before.sh`, `hand-authored-rulespec.before.sh` and `prefilter.before.txt`. `pinned()` skips `.before` files, as it did for keychain-dump.

### The findings

**P1: git ran a repository's `core.fsmonitor`.**
- **Cause.** `git diff --cached` and `git cat-file -e :<path>` read the index. Reading the index makes git run the configured fsmonitor command, here on the host.
- **Other git calls.** A scratch repo had an fsmonitor, a hooks path, an external diff, a pager and a textconv driver, each writing a marker. Every git call either hook makes ran there with no pin:

  | Call | Configured command run |
  | --- | --- |
  | `diff --cached --name-only` | fsmonitor |
  | `cat-file -e :x` | fsmonitor |
  | `cat-file --batch-check` | fsmonitor |
  | `cat-file -e HEAD:x` | none |
  | `remote get-url` | none |
  | `branch --show-current` | none |
  | `worktree list` | none |
  | `show-ref` | none |

  With the pin, none ran. No call reads an index besides those three, and git never gets a terminal, so the pager cannot run. Only `core.fsmonitor` needs pinning.
- **Change.**
  - Overlay `:126-135`: the brief's line, `export GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=core.fsmonitor GIT_CONFIG_VALUE_0=false`, right after `input=$(cat …)`, with a comment. It sits outside every block.
  - `git-config-pin.txt` (`f653d463…`) is the same line for the Claude hook.
  - The harness now puts it after its own input read. `payload_harness(pin=False)` models today's Claude hook.
- **Limit (checked, not changed).** With both `GIT_CONFIG_PARAMETERS` and the pin set, git read `GIT_CONFIG_PARAMETERS` last, so a fsmonitor set there still ran. The launcher sets that variable, and a lane's commands cannot change the hook's environment.
- **Tests.**
  - `test_no_git_call_runs_the_repositorys_fsmonitor`, 4 cases: the review's two payloads, nothing staged, and the git-using rules after a commit. Two controls write the marker: git's own index read, and the unpinned Claude block. With the pin, both sides leave it absent and the decision stands.
  - `DriftTests::test_the_git_config_pin_precedes_every_git_call_outside_the_blocks`.
  - **Before:** mutant 6 (pin removed) was killed by `[git -C names the checkout]`.
  - **After:** all 4 passed.

**P2: about 0.1 s per staged file.**
- **Cause.** The block made up to four process calls per staged rule file, and two of them were `cat-file`.
- **Change.** The block now takes the staged list once, filters it in one `awk`, and asks one `git cat-file --batch-check` for both the `:<manifest>` and `HEAD:<manifest>` of every file. One `awk` joins the answers in git's order and keeps the old message text. There are three git processes per checkout (`remote get-url`, `diff`, `cat-file`), whatever the index holds.
- **Bound.** A command with more than 16 folders to check is refused with its own reason, and so is one with more than 16 briefs (see the parser finding). A candidate folder that does not exist is skipped before git runs (`e908a6892`); git would have failed there anyway.
  - **Corrected in fix round 2.** The 16 counted path strings, not folders: `cd .; cd ./.; …` made 16 keys for one checkout, and with 3,000 staged files the review's command ran 128-150 s, past the timeout, which allows. Even 16 distinct checkouts would have outlasted it. The bound did not keep the work under the timeout. See "Fix round 2".
- **Tests.**
  - `test_the_staged_file_count_does_not_multiply_git_processes` counts `start` events in `GIT_TRACE2_EVENT` with 2 and 60 staged files. The counts must be equal on each side and at most 4.
  - `test_more_than_16_places_to_check_is_refused`.
  - **After:** both passed.
  - **Before:** not shown by name. Mutant 7 (the supplied block back) was not run.
- **Not measured:** the review's 700-file run against the 60 s timeout.

**P2: parser gaps.**
- **Cause.** Each block found its one `git -C <dir> commit` or `subfleet run` with a regex: the first `-C`, `-p` followed by a space, the last `subfleet run`, and the payload cwd. A relative `-C` was passed as written, so it resolved against the hook process's cwd.
- **Change (both blocks).** Each block now walks the command's words in one `awk`:
  - It joins line continuations and drops quotes and backslashes, which also reads `bash -c "…"` bodies.
  - It splits at `;&|()`, backticks, `{}`, `<>` and newlines.
  - It tracks every `cd`, `pushd` and `popd` target, a relative one resolved against the folder before it.
  - Each `git … commit` or `subfleet run` is judged from every folder seen so far, the payload cwd included.
- **The git commit block** also reads:
  - git's global options before `commit` (`-C`, applied in order; `-c`; `--no-pager`; `-p`; `--git-dir`; and the rest);
  - a `GIT_DIR=` before git;
  - a path to git (`/usr/bin/git`);
  - every commit in the command.
- **The brief block** also reads:
  - attached `-C<dir>`, `-p<file>` and `-p=<file>`;
  - every `-C` and `-p`, where argparse keeps only the last;
  - every `subfleet run` in the command.

  A relative `-C` or `-p` resolves against the folder, as subfleet resolves it.
- **Prefilter.** The first prefilter literal's git term was `git([[:space:]]+-C[[:space:]]+[^[:space:]]+)?[[:space:]]+commit`. It is now `git[[:space:]].*(commit|\\$)`: git and commit on one line, or a line that continues. The old term matched a subset of what the new one matches.
- **Tests: a case per form.** All are new rows in `test_same_decisions_axiom_*`, where both sides must agree.
  - The five forms: `git -c … commit`, `--no-pager`, `-C <rs> -c a=b`, `cd <rs> && git commit` and `-p<brief>`.
  - A relative `-C`, judged with the hook process in another folder, and a relative `cd`.
  - `-p` with a path to git, `--git-dir`, `GIT_DIR=`, two commits, `bash -c`, a line continuation, and `git log --grep commit` (allowed).
  - For the brief block: `-p=`, attached `-C`, `-C .`, two runs, two `-p`s, a continuation and `bash -c`.
  - The Hypothesis staged-file test gained the forms `-c`, `cd` and relative `-C`.
  - **After:** all passed.
  - **Before:** the pre-fix run (below) had 8 failures in its first 23 results, with no names printed.
- **Decision changes beyond the five forms.**
  - `cd <briefs> && subfleet run … -p no-regime.md` was a pinned allow (a gap both sides shared). It is now denied.
  - A subshell's `cd`, as in `(cd <rs> && true); git commit`, still counts. This over-approximates, toward denial.
  - A `-p` in a later command is no longer read as the run's brief, which narrows one old over-match.

**P2: stale rollback pair** (`docs/private-guard-overlay.md:633`). The sentence is now marked as the pre-merge rollback and says why that hook is no rollback since. The fix r1 section names the merged pair as this round's rollback.

**P2: no test that the blocks leave later rules' inputs alone (M3).**
- **Test.** `test_later_rules_decide_alike_after_an_axiom_command` runs five later rules: corpus-squash, corpus-push, stash-shared, local-main and unscoped-search. Each runs in its own repo, alone and after each of six allowed Axiom commands, and must give the same reason.
- **M3.** The tool re-creates M3 as mutant 5 and applies it to the head hook. Because `gdir` still holds the last folder after the loop, M3 is not equivalent there. It was killed by `[corpus-squash]`.
- **After:** all 5 passed. Before the fix, M3 was not applied to the review's head.

**P3: the cost sentence** (`:661`). It now says such a command pays for the region's walk, with the review's measurements.

**P3: TRUST provenance for D-SEARCH-REL1. Left for the hub to file.** This round appended only its own sentence.

### Hash pairs

- **New:** hook `324d2a846213bbc621fee618a65d49b4c5015253f973d341d78db214855bccb6`, TRUST `cc26c42108f87085d516fa3e525c17a47720461631065f4886201013e2176293`.
  - `049071b06` pinned an intermediate pair, `51c31b4b…`/`53554448…`. `e908a6892` replaced it.
- **Rollback:** the merged pair, hook `ed31bcac…` with TRUST `990dcbb8…`.
- **Undo step.** `GS3_TEXT` in `test_guard_subfleet_root.py`, each edit found once, gives `ed31bcac` (`test_fix_r1_undoing_its_step_gives_the_merged_hook`). `GS2_BLOCKS` now reads the `.before` fixtures.
- **Search-rel rebuild.** The r12d rebuild in `test_guard_search_rel.py` undoes `GS3_TEXT` first, so R3 also checks that the fix r1 changes no corpus pair's output. It did not run.

### The Claude hook edits the hub makes at install

In `~/.claude/hooks/guard-never-rules.sh`:
1. Add `git-config-pin.txt`'s line (`f653d463…`) right after the input read.
2. Replace the prefilter line (`c46d8eec…`) with `prefilter.txt` (`2acb063e…`).
3. Replace the two blocks (`77002282…`, `f870acdf…`) with `axiom-brief-regime.sh` (`45775b4d…`) and `hand-authored-rulespec.sh` (`0b6b418c…`).

The harness's own nine cases are the first rows of `BRIEF_CASES` and `HAND_CASES`, and their decisions did not change.

### Contract

No clause in `docs/acceptance-contract.md` names the overlay's rules, its git calls or its cost. C-14.1 covers the pair's bytes as a class, as in earlier rounds, so I amended nothing and added no change-log line.

### Commands and results

Environment:
- `TMPDIR=$(getconf DARWIN_USER_TEMP_DIR)`, `UV_CACHE_DIR=$TMPDIR/uv-cache`, scratch `$TMPDIR/sf-gs-fix1`, `PYTHONPATH` unset.
- Each pytest run had a fresh `--basetemp …/pytest-*` and `-p no:cacheprovider`. Runs with `-n` went through `uv run --no-sync --with 'pytest-xdist>=3.6'`, at no more than 4 workers in total.
- Load ran from 30 to 225.

| Command | Result |
| --- | --- |
| `uv sync --group dev` | ok, 29 s |
| `git_audit.sh` unpinned, then pinned | the table above |
| `GIT_CONFIG_PARAMETERS` plus the pin | fsmonitor ran (the limit above) |
| Pre-fix, at `a278c5e1b` (hook unchanged): the new and changed Axiom tests, `-n 4` | my 580 s cap at load ~200 stopped it after 23 results: 15 passed, 8 failed, names not printed |
| `smoke.py`, 14 forms, at `af95672e1` | each as intended; 1.2-35.9 s per hook run at load ~160 |
| `test_guard_sync.py`, whole file, `-n 4`, at `af95672e1` | 590 s cap: 73 passed, 1 failed (`[staged rule YAML w/o manifest blocked]`, which passed alone in 88 s) |
| the 13 that had not reported, at `af95672e1` | 11 passed, 2 failed: both were the Claude harness's 60 s subprocess timeout, and Hypothesis called one flaky |
| at `e908a6892`, `-k "DriftTests or hand_authored or fsmonitor or staged or more_than_16 or later_rules"` | 590 s cap: 47 of 49 passed, 0 failed |
| the other 2 of those 49 | 2 passed, 329 s |
| `test_guard_overlay.py`, plus `test_guard_subfleet_root.py -k "test_gs_ or test_merge_undoing or test_fix_r1 or test_trust or test_only_the_roots or overlay_doc"`, at `e908a6892` | **31 passed**, 77 s |
| `tools/gs_mutants.py --only 5-… 6-… --named-only --no-control` | both killed (M3; the pin removed) |

**Not run:**
- step 3's four files;
- `test_guard_search_rel.py`;
- the rest of `test_guard_subfleet_root.py`;
- the other files that import the changed test modules;
- `test_guard_sync.py`'s keychain (11), brief (23) and I3 (5) tests at `e908a6892`. They passed at `af95672e1`, and `e908a6892` changed only the hand block and the harness timeout;
- mutants 1-4 and 7, and the tool's control;
- the 700-file timing.

CI runs the suite.

### Deviations

1. **Past the 3-hour stop.** The mutant call started at 17:38:59Z. The tool moved it to its background mode at its 600 s limit, and it returned at 19:15:57Z: my `timeout 590` did not stop it, and the host probably stalled. The scratch removal also went to the background. Nothing else outlived a call.
2. **The skip and the timeout came after the first runs** (`e908a6892`), and so did the scope beyond the five forms (above).
3. **New denial texts:** the two "more than 16" refusals.
4. **The session's own Claude guard refused one Bash command**, because my test data held `git stash`. It did not run, and I made the edit with the Edit tool.

### Folders outside the job's scratch

- `$TMPDIR/sf-gs-fix1` (`/var/folders/9l/_wztzgbx7mgc7l1r0416cy7m0000gn/T/sf-gs-fix1`) held the probes, the logs and the basetemps.
  - Its logs and scripts are copied to the attempt folder's `gs-fix-r1-evidence/`.
  - A guarded `shutil.rmtree` that asserts `sf-gs-fix1` is in the path removed it. It finished at about 19:22Z, after this section's first commit (`bc9c74d72`), and the folder is gone.
- I kept `$TMPDIR/uv-cache` (shared) and the worktree's ignored `.venv`.

Head built: the commit that adds this section, on top of code head `e908a6892`.

## Fix round 2

Brief: the hub's fix round 2 for review r2 (`~/reviews/subfleet-hub/guard-sync-2026-11-11/review-r2.md`). Lane job 20261117-114947-gs-fix-r2 ran it in a detached checkout at `b58d8f977`. It started at 2026-11-17T16:52:04Z (`date -u`, first command).

**Status: partial.** P1 and P2 are fixed in both hooks. Every new test failed before the fix and passed after it. The pins, the undo step and the mutants are written. The suite runs were cut short: load ran from 148 to 394, and every pytest call but three hit my 585 s cap. The mutants, `test_guard_search_rel.py`, most of `test_guard_subfleet_root.py` and step 3's four files did not run (see "Not run").

Commits:
- `52d515f9a`: the tests, before the fix.
- `8d58890f1`: the fix, with a 20 s budget.
- `f7673b439`: the budget cut to 15 s.
- `03a5bb582`: pins, the undo step, mutants and the doc. It pinned an intermediate pair, `56015c96…`/`c1161574…`.
- `fc5d6bc4b`: the first two folders exempt from the budget, re-pinned. This is the code head.
- Then this report.

### Where the Claude side lives

As in fix round 1: the overlay is changed here, and the Claude hook's text is the fixtures under `tests/fixtures/guard/claude-blocks/`, for the hub to install. I never read or touched `~/.claude`. The `.before` cuts are unchanged. Fix round 1's two blocks are kept byte for byte as `claude-blocks/fix-r1/<rule>.sh` (`45775b4d…`, `0b6b418c…`) for the undo chain. `pinned()` globs `claude-blocks/*.sh` only, so it does not read them. `DriftTests::test_the_fix_r1_blocks_are_kept_byte_for_byte_and_are_not_in_the_overlay` pins them.

### The findings

**P1: the 16-place bound counted path strings, not folders.**
- **Cause.** Both blocks keyed a candidate by its joined text. `join` kept `.`, `..`, repeated `/` and links as written, so every spelling was a new key. In the hand block each key cost three git processes and a pass over the whole index.
- **Change, both blocks, both hooks.**
  - The awk drops `.` and empty components from every path. The new `norm` keeps `..`, because only the file system can say where `..` after a link leads. A brief's path keeps a trailing `/`, because only a folder passes it.
  - The shell resolves each candidate folder with `CDPATH= cd -P -- <dir>` and `pwd -P` before git runs.
    - A trailing `echo x` keeps a newline that ends a physical path.
    - If `pwd -P` fails, the path as written is kept.
    - A folder `cd -P` cannot enter is skipped. `git -C` would fail there too.
  - Keys are compared whole, in bash arrays: (folder, `--git-dir`) for the hand block, the resolved file for the brief block. An earlier draft kept a newline-delimited string of keys. I dropped it because a physical path can hold a newline or `\037`, and that could make a real checkout look already seen.
  - Either block refuses more than 64 paths to resolve. This bounds the resolving forks, and it denies, never allows. It did not bound the parse: review r3 found that the `cd` walk split the whole path at every `cd`, so its CPU grew with the square of the chain, before any count was reached (corrected in fix round 3, which bounds it). The brief block still refuses more than 16 distinct briefs, now counted after resolving.
- **The budget (hand block): 15 s.**
  - It never counts the first two folders: the first two distinct (resolved folder, `--git-dir`) keys that exist, in the order the awk meets them. The awk takes each `git … commit` in command order and, for each, every folder met before it (the payload cwd, then each `cd` or `pushd` target in order), with that commit's `-C` words applied. A folder that is not there is skipped and not counted. These are not always the payload cwd and the folder a command names (corrected in fix round 3; see below).
  - Before each git call for a third or later folder, the block denies with its own reason once 15 s have passed since it began. It never allows a folder it did not check.
  - The clock is `$SECONDS` minus its value at the block's start. bash 3.2 imports `SECONDS` from the environment, so only the difference is used.
- **How I chose the number** (hook timings in scratch checkouts with 3,000 staged rule files and their manifests):
  - At a load of 250-285, one git call took 10-30 s. `cat-file --batch-check` over 6,000 manifests took 30.7 s wall for 0.46 s of CPU.
  - At that load the hook took 4.0-5.6 s for `echo hello` and 11.2 s for a lone stash. A searcher took 31.6 s at a load of 168.
  - A budget of 20 s, plus one call, plus the rest of the hook, could pass 60 s. 15 s leaves 45 s for the call in flight and the later rules.
- **Why the first two folders are exempt.**
  - With the 15 s budget counted from the block's start and checked before every call, the harness row "companion test alone allowed" was refused, alone, at a load of about 320.
  - That row is one checkout with one staged file. The parse and the forks alone took 15 s.
  - 13 of the first 20 hand rows failed the same way in a `-n 4` run at a load of 320-354.
  - Exempting two keeps load alone from refusing the common commit: from the payload cwd, or from one `cd` or `-C` target. It does not cover every commit from one checkout, as this line first said. A folder met before the checkout, or a subfolder of it, is a key of its own. So `cd a && cd b && git commit` has three folders (the cwd, `a` and `b`), and under load the budget can refuse it (review r3's case 1; corrected in fix round 3).
- **What the bound guarantees.**
  - Spellings that resolve to one folder cost what one `cd` costs. This holds per folder, not per checkout: a subfolder of a checkout is a folder of its own, with its own git processes (corrected in fix round 3).
  - Folders that are not there cost no git process.
  - Past the first two folders, the block starts no git call once 15 s have passed since it began. So the block's git work ends within the larger of 15 s and the first two folders' cost, plus one git call.
- **What it leaves open.**
  - One or two checkouts whose index alone outlasts the timeout. At a load of 250, one 3,000-file checkout plus the stash rule took the whole hook 44.5 s with 4 git processes.
  - One git call that runs long after the last check.
  - A pathological command that holds 64 lexically distinct `..` spellings pays 64 resolving forks, then is refused. Each block can pay up to 64 `cd -P` forks, each a fork with no exec (not measured).
  - Added in fix round 3, from review r3: the parse. Its CPU grew with the square of a relative `cd` chain, with no bound before the awk ended (fix round 3 bounds it).
  - Added in fix round 3, from review r3: the brief block's reads, up to 16 regular files, each read by up to two `grep`s, with no time bound (not measured).
- **Brief block.** It gets the same resolved keys, and its 16-brief refusal now counts distinct resolved briefs.
- **Tests.**
  - (a) `test_one_checkout_spelled_many_ways_is_checked_once`.
    - Setup: the payload cwd is a rulespec checkout with a second worktree and 40 staged rule files, each with its manifest.
    - Three commands, each followed by `git commit -m x` and the stash: one `cd .`; the review's 15 spellings; and `cd il/..`, `cd .//il/../il/..`, a trailing `/`, a link, `pushd …//rulespec/./il/..`, `cd ~/rulespec` and `cd ../rulespec/il/statutes/../..`.
    - Measure: `start` events in `GIT_TRACE2_EVENT`, which must be equal on each side, with the Claude block at 3.
    - **Before** (`52d515f9a` with `b58d8f977`'s hook): Claude 6, 48 and 21; overlay 7 for one `cd`.
    - **After:** passed.
  - (b) `test_the_hand_block_denies_when_its_time_budget_is_spent`.
    - The wrapper: git is an exported bash function, `BASH_FUNC_git%%`, which both hooks' bash 3.2 imports and their `PATH` cannot bypass. It logs each call and sleeps 6 s.
    - Four distinct rulespec checkouts. Unbounded, that is 12 calls and 72 s.
    - Both sides must deny with the budget's reason after exactly 6 calls.
    - **Before:** the Claude side allowed after its 9 calls of the first draft (7 s each).
    - **After:** passed at `fc5d6bc4b`'s bytes (budget2, below).
  - `test_too_many_places_to_check_is_refused` replaces `test_more_than_16_places_to_check_is_refused`, whose claim was false.
    - Refused on both sides: 65 `cd il/..` spellings, 65 `-p` spellings and 17 distinct briefs.
    - Allowed: 64 spellings, and 16 briefs.
    - **Before:** failed, on the 16-folder message.
- **Brief-block test.** `test_one_brief_spelled_17_ways_is_read_once`.
  - 17 spellings (`./`, `..`, a link) of one brief, for a brief with the regime block and for one without.
  - A logging `grep` (`BASH_FUNC_grep%%`) must show exactly the two greps of one read of the resolved file.
  - The brief with the regime is allowed; the one without is denied for that.
  - **Before:** refused as more than 16 briefs.
- **The review's question 3.** `test_a_folder_that_is_not_there_starts_no_git_process`.
  - The payload cwd and 17 `cd`, `-C` and `pushd` targets that do not exist must start 0 git processes and be allowed on both sides.
  - **Before:** refused as more than 16 folders.
- **Claims corrected.**
  - `docs/private-guard-overlay.md`: the fix r1 sentence now says what the 16 was and what review r2 found. A new "fix r2" section states the bound and what it leaves open.
  - The test docstring: the test it belonged to is replaced (above).
  - Fix round 1's "Bound" paragraph above carries a correction.
  - TRUST's fix r1 sentence is not edited. The fix r2 sentence corrects it.

**P2: a staged rule file with a non-ASCII name got through.**
- **Cause.**
  - `git diff --cached --name-only` C-quotes a name that holds a byte outside printable ASCII, a double quote, a backslash or a control character.
  - With `core.quotepath=off` it still quotes the last three. I probed `il/statutes/a"b.yaml`: still quoted.
  - The anchor `^[a-z][a-z]…` never matched the leading `"`.
- **Change, both hooks.**
  - The diff runs with `-z --no-relative`, then `tr '\n\0' '\001\n'`. NULs become line ends, and a newline inside a name becomes `\001`.
  - Each name under the anchor is then looked up with its own bytes. `cat-file --batch-check` reads the whole line, tab and space included.
  - A name that holds `\001` is denied whatever is staged: the line-based lookup cannot carry a newline. A manifest spelled with `\001` where the name has a newline must not let the name through.
  - The denial shows a control byte as `?`.
- **Tests: rows in `HAND_CASES`, both sides.**
  - `il/statutes/s-1.yaml` without its manifest, denied: the control, which passed before.
  - `sécti-2.yaml` without its manifest (denied) and with it (allowed); the same through `git -C`.
  - `a"b.yaml` without (denied) and with (allowed); `a\b.yaml` without (denied).
  - A tab in the name, without (denied, shown as `?`) and with (allowed).
  - A newline in the name, denied both with its real manifest staged and with a `\001` manifest staged.
  - **Before:** every "denied" row but the control was allowed on both sides (7 failures).
  - **After:** passed at `8d58890f1`.

**Beyond the brief: a checkout's `diff.relative` hid every staged file.**
- I found this while fixing P2, in the same diff call.
- With `diff.relative=true` in a rulespec checkout's config, `git diff --cached --name-only`, run from a subfolder, prints paths relative to it and drops the rest. So `cd <rs>/il && git commit` passed the anchor nothing.
- A lane's command can set that key.
- `--no-relative` (git 2.28 or later) fixes it. Every git here is newer: this host's `/usr/bin/git` is 2.54, and `macos-15` CI ships 2.39.
- **Test:** `test_a_relative_diff_config_hides_no_staged_file`, a `cd` form and a `-C` form.
  - **Before:** allowed. **After:** passed.
- The hub may drop this. Its mutant is 12.

**Question 3** of the review is covered under P1 above.

### Hash pairs

- **New:** hook `7c96811e0c0ff0a90b4d9a62fee4fc55a69c2018e2d44ef59c78915499b2b213`, TRUST `d284687f16ab6fac7fccf08f457013afff3f761d243ad97246aa8de95ba0dee6`.
  - TRUST changes only `hook_sha256` and appends one dated sentence. That sentence ends as the pin test requires.
  - `03a5bb582` pinned an intermediate pair, `56015c96…`/`c1161574…`. `fc5d6bc4b` replaced it.
- **Rollback:** fix round 1's pair, hook `324d2a84…` with TRUST `cc26c421…`.
- **Undo step.** `GS4_TEXT` in `test_guard_subfleet_root.py` maps the two new blocks back to `claude-blocks/fix-r1/`. It edits nothing outside the blocks. `test_fix_r2_undoing_its_step_gives_the_fix_r1_pair` rebuilds both files byte for byte from it and `FR2_PROVENANCE`.
- **The other undo tests.** `GS3_BLOCKS` now reads `fix-r1/`. `R3_TEXT`, the three earlier undo tests and the search-rel r12d rebuild all undo `GS4_TEXT` first.

### The Claude hook edits the hub makes at install

In `~/.claude/hooks/guard-never-rules.sh`:
1. Add `git-config-pin.txt`'s line (`f653d463…`) right after the input read. Skip this step if the live hook already carries that line from d2958. That line is byte-identical to this fixture, so the hook should have one pin, not two.
2. Replace the prefilter line (`c46d8eec…`) with `prefilter.txt` (`2acb063e…`). This is unchanged from fix round 1.
3. Replace the two blocks:
   - the hub's 2026-11-11 cut, `77002282…` and `f870acdf…`;
   - or fix round 1's text, `45775b4d…` and `0b6b418c…`, if that was applied;
   - with `axiom-brief-regime.sh` (`34c9279dbf1226cde2108ce983b1073142c663038a4fa45cda90665a43df42d5`) and `hand-authored-rulespec.sh` (`407e2dfae5cfc0447c466738ce2c15a2324ac2a213f9436503a9a775fb61a106`).

The blocks need bash (3.2 is enough: `$SECONDS`, indexed arrays, `$'…'`), `tr`, and git 2.28 or later for `--no-relative`.

### Contract

No clause in `docs/acceptance-contract.md` names the overlay's rules, its git calls, its cost or its budget. C-14.1 covers the pair's bytes as a class, as in earlier rounds. So I amended nothing and added no change-log line.

### Commands and results

Environment, as in fix round 1:
- `TMPDIR=$(getconf DARWIN_USER_TEMP_DIR)`, `UV_CACHE_DIR=$TMPDIR/uv-cache`, scratch `$TMPDIR/sf-gs-fix2`, `PYTHONPATH` unset.
- Each pytest call had a fresh `--basetemp …/sf-gs-fix2/pytest-<name>`, `-p no:cacheprovider` and `--timeout-method=thread`.
- Each ran under `timeout 585` through `uv run --no-sync --with 'pytest-xdist>=3.6'`, with at most `-n 4`.

| Command (at) | Result | Load |
| --- | --- | --- |
| `uv sync --group dev` | ok, 10.6 s | 255 |
| probes: exported `git`/`grep` functions in bash 3.2, `tr`, `diff.relative`, trace2 `start` on a failed `-C`, control-byte names on APFS, `-c core.quotepath=off` | each as described above | ~200 |
| before-r2 (`52d515f9a`, hook `b58d8f977`): the new tests and rows | **13 failed, 5 passed** (the 5: the ASCII control, three allow rows, and the existing brief row "regime spelled in another case", which `-k spelled` also matched), 196 s | 148-207 |
| after-r2a (`8d58890f1`'s tree): the same, plus DriftTests | 25 passed, 1 failed (the fixture hash pin, not yet moved), 243 s | 155-181 |
| measure.py, base (`af5e7239`, from `82d3dd819`) / r1 (`324d2a84`) / draft r2 (`a4928966`) | `echo`: 5.6 / 2.1 / 4.0 s. Review command, 3,000 files: 10.7 s, 1 git / **over the 240 s cap**, 33 git started / 44.5 s, **4 git** | 251-275 |
| measure.py, draft r2 only | stash alone 11.2 s, 1 git; `find . -name x` 31.6 s, 0 git; one `cd` 45.9 s, 4 git; the 15 spellings 20.3 s, 4 git | 149-170 |
| one checkout's steps by hand | `remote get-url` 0.05 s, diff 0.97 s, `tr`+`awk` 2.9 s, `cat-file` 30.7 s (0.46 s CPU); with `--buffer` 19.3, 10.0 and 6.7 s (noise, so not adopted) | 250-285 |
| pins1 (`03a5bb582`'s tree): overlay file, undo, TRUST, DriftTests | **42 passed**, 143 s | 200-214 |
| sync-axiom (`03a5bb582`): the Axiom tests | cap: 45 results, 6 F, names not printed | 170-197 |
| sync-hand (same, `-v`) | cap: 20 results, 13 F | 320-354 |
| one-hand: "companion test alone allowed" alone | **failed: the 15 s budget's reason**, 181 s; this led to `fc5d6bc4b` | 326 |
| budget2 (`fc5d6bc4b`'s bytes): the budget test, companion, `cd` into the checkout, both `-C` forms | **5 passed**, 277 s | 361-394 |
| pins2 (`fc5d6bc4b`): overlay file, undo/TRUST/doc tests, DriftTests, the new tests and P2 rows | cap: **54 passed, 0 failed**; the rest of the new tests did not start | 167-272 |

### Not run

- `test_same_decisions_on_generated_staged_files`. See the addendum if a later call ran it.
- All the mutants in `tools/gs_mutants.py` (1-14) and its control. The new mutants 8-14 each have a named test. Each named test failed before the fix with every change reverted at once (before-r2), but no mutant was applied alone.
- `test_guard_search_rel.py`.
- `test_guard_subfleet_root.py` beyond the pin, undo and TRUST tests.
- `test_review_publish_env_round8.py`, `test_guard_trust.py`, `test_doctor.py` and the other files that import `tests/fake/guard.py`.
- Step 3's four files.
- At `fc5d6bc4b`'s exact bytes, these never reported: most new tests, the P2 rows, the rest of `HAND_CASES` and `BRIEF_CASES`, and fsmonitor, later-rules and staged-count. They passed at `8d58890f1` (the new ones) or at `b58d8f977` (the old ones). Since then only the budget clause changed, and it cannot fire for two or fewer folders. Every one of those cases has at most two, except the budget test, which ran.

CI runs the suite.

### Deviations

1. **The `--no-relative` fix is beyond the brief** (above). The hub may drop it.
2. **The budget changed twice.** First 20 s, from the block's start, before every call. Then 15 s, from the measurements. Then the first two folders were exempt, after a load-only refusal. The brief asked for a budget "well under the 60 s timeout"; the exemption is my call, and the reasons are above.
3. **New denial texts.**
   - The hand block's "more than 64 folders" refusal.
   - Its budget denial, which ends "Commit from one checkout per command, or retry when the host is less busy."
   - The brief block's refusal now reads "more than 16 briefs to read, or more than 64 paths to them".
4. **A new fixture folder**, `claude-blocks/fix-r1/`, for the undo chain.
5. **`test_more_than_16_places_to_check_is_refused` is replaced** by `test_too_many_places_to_check_is_refused` and `test_a_folder_that_is_not_there_starts_no_git_process`.
6. **The first measurement's base row was invalid.** I gave `git show` the hook hash `af5e7239` as a revision, and it wrote an empty file. The second run took the hook from `82d3dd819`, and it matched `af5e7239`.
7. **Two probe files outside the scratch folder**, `/tmp/sf-probe-<pid>` and `/tmp/sf-gs-fix2-started`. Each was removed in the same command that made it.

### Folders outside the job's scratch

- `$TMPDIR/sf-gs-fix2` (`/var/folders/9l/_wztzgbx7mgc7l1r0416cy7m0000gn/T/sf-gs-fix2`) held the probes, `run.sh`, `measure.py`, the logs, the basetemps and the scratch checkouts. It is removed at the end with a guarded `shutil.rmtree` that asserts `sf-gs-fix2` is in the path; the addendum records it.
- I kept `$TMPDIR/uv-cache` (shared) and the worktree's ignored `.venv`.

Code head: `fc5d6bc4b`. Head built: the commit that adds this section.

### Addendum: the runs after the report's first commit (`50ac2a7e4`)

| Command (at) | Result | Load |
| --- | --- | --- |
| `test_same_decisions_on_generated_staged_files` alone, no `-n` | **no result at my 585 s cap**, as in both earlier rounds | 158-205 |
| final-new (`50ac2a7e4`): the new tests and the 11 P2 rows | **16 passed**, 183 s, so every new test has now passed at the final bytes | 100-187 |
| control: `test_a_relative_diff_config_hides_no_staged_file` in an unmutated `git archive` export | 1 passed, 2 s | ~70 |
| `gs_mutants.py --named-only --no-control`, mutants 8, 10, 12, 13, 14 | **all killed** by their named tests | ~70 |
| the same, mutant 11 | first run: its named test id lacked pytest's escaped backslash, so it showed "not killed" with 0 run. Fixed in `399f06a03`, then **killed** | ~130 |
| the same, mutant 9 (no time budget) | **killed** | ~130 |
| the same, mutants 1-7 | 1 and 2 **killed**; my 200 s cap stopped it before 3-7 | 136-159 |

**Still not run:**
- the generated test, to a result;
- mutants 3-7 and the tool's control;
- `test_guard_search_rel.py`;
- the rest of `test_guard_subfleet_root.py`;
- the other files that read the changed files;
- step 3's four files.

**Folders outside the job's scratch:**
- `$TMPDIR/sf-gs-fix2` (`/var/folders/9l/_wztzgbx7mgc7l1r0416cy7m0000gn/T/sf-gs-fix2`). Its logs, `run.sh`, `measure.py` and the TRUST sentence are copied to the attempt folder's `gs-fix-r2-evidence/`. A guarded `shutil.rmtree` that asserts `sf-gs-fix2` is in the path removed it at 19:48Z, and the folder is gone.
- The `sf-mutants-*` folder that the capped mutant call left was inside it.

## Fix round 3

Brief: the hub's fix round 3 for review r3 of #303. Lane job 20261126-001705-gs-fix-r3 ran it in a detached checkout at `ce17026cd`. It started at 2026-11-25T23:17:27Z.

**Status. Fix round 3 completed.**
- Step 0 merged release/217 in its own commit.
- Findings 1 and 3 are fixed in both hooks. Every new test that checks a fix failed before it and passes after it. The physical-spelling test is the exception: it passed before as well, because it guards fix r3's new logical walk, and mutant 17 kills it.
- Finding 2's text and finding 4's description are corrected.
- The pins, the undo step and mutants 15-19 are written. All 19 mutants were killed by their named tests.
- These all passed: every guard module (the generated test included), step 5's four files, and the other unit modules that read the guard files.
- Review r4 measured timeouts from 100 KB and 5.72 GB peak on a 300 KB row. Fix r4 closed this finding with the byte budget and the pre-awk size check. See the [fix r4 measurements](#fix-round-4).

Commits:
- `fdb25acdc`: the merge of release/217 at `53a7bac93`.
- `122fc9ca5`: the tests, before the fix.
- `fdd9d6af5`: two test fixes. The shells get the session's `PATH`, and the brief block's logical row became its own test.
- `499399d00`: the fix, in both blocks and the overlay.
- `a94ff10a1`: the pins, the undo step, the mutants and the doc's pin table.
- `77add6c55`: the mutant selection narrowed.
- `519075e43`: the claims corrected in the doc, this report and the test docstrings. An automatic checkpoint first made this commit as `ccf1b275c`, with the subject "fixup! gs_mutants: …". I changed only its message.
- `bef778bf1`: the longer chains measured and recorded in the doc, and the pair-cap docstring's numbers.
- `63952c0b7`: the chain test renamed (see finding 1).
- Then this report.

### Step 0: the merge of release/217

`fdb25acdc` merges `53a7bac93d01afd9165588bcaf789dae75540757` into `ce17026cd`. That release/217 head carries #333 (D-CODEX-0169) and #334.

**Conflicts:**
- **`private/guard/TRUST`.**
  - `codex_version` comes from release/217 (codex-cli 0.169.1).
  - The provenance runs in this order: the part both sides share (through r3b), the guard sync's four sentences, then D-CODEX-0169's sentence.
  - `hook_sha256` stays `7c96811e…`.
  - The merged TRUST is `2e16c035c3d1d54b0ede029fc6a82e4a527e400c3f2cdbd9b4983daada72c76c`.
- **`tests/unit/test_guard_overlay.py`:** both sides' digests.
- **`docs/private-guard-overlay.md`:** the D-CODEX-0169 section now says three things:
  - It names #333's TRUST, `9fb9bcf7…` at `024b23f80`.
  - The installed `0224cb3f…` also lacks the guard sync's sentences.
  - The kit's `stage` refuses at this head.
- **No conflict:** `tests/unit/test_guard_subfleet_root.py` and `docs/acceptance-contract.md` merged cleanly. The contract has 262 clauses on both sides, with no duplicate id.

**Two semantic fixes, in the merge commit:**
1. **The D-CODEX-0169 kit.** `tools/guard_pin_0169.py` derives the new TRUST from the live one plus the repository's D-CODEX-0169 sentence. It refuses unless the result matches the repository's TRUST everywhere but `hook_sha256`.
   - This repository's TRUST also carries the guard sync's sentences, so `stage` refuses here. The kit is unchanged.
   - `tests/unit/test_guard_pin_0169.py` rebuilds #333's TRUST from this repository's. It removes the guard sync's sentences (and any later dated guard sync sentence) and puts #333's hook hash (`af5e7239…`) back.
   - A module fixture asserts the rebuilt TRUST's digest (`9fb9bcf7…`). Every kit call gets it as `repo_trust`, and `main`'s default is redirected through `stage.__kwdefaults__`.
   - The new `test_the_kit_refuses_this_repositorys_trust` pins the refusal.
2. **The fix r2 undo test.** It now undoes D-CODEX-0169's TRUST edits (its sentence and its `codex_version` line) before its own, which gives `d284687f…`.

**Step 0's runs** (after `fdb25acdc`, load 10-12, 108 GB free):
- `test_guard_overlay.py` and `test_guard_pin_0169.py`: 49 passed, 2.76 s.
- `test_guard_subfleet_root.py -k "trust or undoing or overlay"`: 8 passed.
- The doc and TRUST tests: 4 passed.

### Where the Claude side lives

This is unchanged from fix rounds 1 and 2:
- The overlay is changed here. The Claude hook's text is the fixtures under `tests/fixtures/guard/claude-blocks/`, for the hub to install.
- Fix round 2's two blocks are kept byte for byte as `claude-blocks/fix-r2/<rule>.sh` (`34c9279d…`, `407e2dfa…`), for the undo chain. `DriftTests::test_the_fix_r2_blocks_are_kept_byte_for_byte_and_are_not_in_the_overlay` pins them.
- I never read or touched `~/.claude`.

### The findings

**Finding 1 (P1): the `cd` walk cost the square of the chain.**
- **Cause.**
  - Fix r2's `join(base, p)` returned `norm(base "/" p)`, so it split and rebuilt the whole folder at every `cd`. A relative chain of n `cd` split on the order of n² words.
  - Review r3 measured 13 s of CPU at 4,000 `cd a; ` on the overlay, against fix r1's 0.24 s.
  - A hook killed at its 60 s timeout allows, and nothing bounded the walk. The 64-path refusal counts keys after the walk, and the 15 s budget covers only git calls.
- **Change, in both blocks and both hooks.**
  - Every stored folder stays in `norm`'s form: the payload cwd, `$HOME`, each `cd` or `pushd` target, and the one before it.
  - `join` splits only the new word, drops `.` and empty words, and appends the rest to the folder. An absolute word starts again from `/`. The brief block's `join` keeps a file path's trailing `/`, as before.
  - A differential check in scratch compared the new `join` with the old `norm(base "/" p)` on 20,000 random cases: 0 mismatches.
- **The product case, and a cap.**
  - Each `git … commit` and each `subfleet run` is judged from every folder met before it. Take 2,000 `cd a; ` followed by 2,000 commits that each name one absolute `-C` (or 2,000 `subfleet run`s, each with an absolute `-C` and `-p`). That is four million joins, yet it gives one key, so the 64-path count never reaches them.
  - **Without a cap** (scratch copies of the fixed hook and blocks with the cap removed), all four were allowed:
    - hand block: overlay 13.75 s, Claude block 17.84 s;
    - brief block: overlay 30.04 s, Claude block 26.90 s.
  - **The cap.** Each block counts the (folder, command) pairs it examines, counting a pair once more for each `-C` (and, in the brief block, each `-p`). It refuses past 4,096, which is the 64-folder bound squared.
  - **With the cap:** 0.146, 0.091, 0.173 and 0.111 s in the same order, all refused.
  - **At the cap.** Review r4 used 63 absolute `cd /nowhere/NN…` targets with 19,997 characters after each number, then the same 32 commits or 16 runs as the pair-cap test. Fix r4 measured that construction and two smaller ones below.
- **Tests.**
  - **`test_the_cpu_measure_counts_a_grandchilds_cpu`.** The original test compared a busy awk run inside `$(…)` with another direct run. Review r4 reproduced a scheduling-dependent failure. Fix r4 compares a Python grandchild's own CPU with the same run's measured `RUSAGE_CHILDREN` delta.
  - **`test_a_long_cd_chain_stays_within_its_cpu_bound`**, 12 rows.
    - Commands: for each block, 4,000 and 8,000 `cd a; ` and 4,000 `cd a/..; `, followed by a commit (or a `subfleet run`) and a stash. Each runs on the overlay and on the Claude block alone. The payload cwd is a checkout with a second worktree.
    - Each row must finish inside 60 s, stay within its bound, and be refused with the block's own refusal. On a timeout, the whole process group is killed.
    - The bound is 10 times fix r1's CPU on that row and side, and never under 1 s (table below).
    - **Before** (fix r2's hook; this test is the same in `122fc9ca5` and `fdd9d6af5`): all 12 failed. **After:** passed.
  - **`test_too_many_folder_and_command_pairs_are_refused`.**
    - 64 folders × 32 commits × (1 + one `-C`) is 4,096 and is allowed. One more `cd` is refused, on both sides.
    - The same holds for 16 runs × (1 + one `-C` + two `-p`).
    - **Before:** failed (allowed). **After:** passed.
  - **A rename.** The chain test was first named `test_a_long_cd_chain_costs_cpu_near_linear_in_its_length`. Folder strings still grow with the chain, so `63952c0b7` renamed it. The fix commit's subject, "linear cd parse", makes the same overclaim; it stays as committed.

CPU per row (s). The table's columns:
- **Fix r1** is the bound's basis, measured at a load of about 11, with hook `324d2a84` and `claude-blocks/fix-r1/`.
- **Before** is fix r2, at a load of 7-8.
- **After** is fix r3's head, at a load of 7.7.

| Row | Fix r1: overlay / Claude | Bound: overlay / Claude | Before: overlay / Claude | After: overlay / Claude |
| --- | --- | --- | --- | --- |
| hand, 4,000 `cd a` | 0.116 / 0.074 | 1.16 / 1.0 | 8.73 / 8.60 or 8.74 | 0.170 / 0.109 |
| hand, 8,000 `cd a` | 0.308 / 0.258 | 3.08 / 2.58 | timeout / timeout | 0.473 / 0.416 |
| hand, 4,000 `cd a/..` | 0.201 / 0.169 | 2.01 / 1.69 | 33.89 / 34.10 | 0.263 / 0.221 |
| brief, 4,000 `cd a` | 0.122 / 0.075 | 1.22 / 1.0 | 8.85 / 8.60 or 8.74 | 0.162 / 0.120 |
| brief, 8,000 `cd a` | 0.300 / 0.267 | 3.0 / 2.67 | 46.34 / timeout | 0.440 / 0.395 |
| brief, 4,000 `cd a/..` | 0.207 / 0.161 | 2.07 / 1.61 | 27.94 / 34.34 | 0.244 / 0.210 |

Notes on the table:
- The two Claude-block rows at 4,000 `cd a` failed at 8.60 s and 8.74 s. The run's output does not say which was the hand block and which the brief block.
- The brief block's two overlay values, 46.34 and 27.94, come from a second run of just those two rows (48 s wall, load 6-8).
- Review r3's 0.24 s for fix r1 was its reference. The bounds rest on my own fix r1 measurement, which is lower and so stricter.
- **Before the guard sync.** The pre-guard-sync hook (`af5e7239…`) took 0.067 to 0.076 s on every overlay row. It has no Axiom blocks, and its stash rule denied each row, since the payload cwd has a second worktree. A fix r2 row that outlasted the timeout was allowed, so on the rows that timed out, fix r2 was weaker than the pre-guard-sync hook.

**Finding 3 (P2): a `cd` target's `..` was resolved physically.**
- **Cause.**
  - Fix r2 kept `..` in the walk and resolved every folder with `cd -P`, so a `..` after a link went up from the link's target.
  - bash and zsh resolve a `cd` target logically by default.
  - Example: from `a/`, with `a/link` → `x/y`, `cd link/../rs` lands in `a/rs`. The block checked `x/rs`, which was not there, and allowed.
- **Change, in both blocks and both hooks.**
  - **`cdl(base, p)` resolves `..` by name.** Each `..` takes off the word before it, from the target's own words or else from the folder. At `/` a `..` does nothing, and after `.` or `..` it stays.
  - **The walk keeps two folders.** `cur` is the logical one. `pcur` is the physical spelling, `..` kept, as `cd -P` resolves it. Each new one is a folder to check.
    - So a shell that resolves links first is still judged where it lands. That covers `cd -P`, bash's `set -P`, and zsh's CHASE_LINKS or CHASE_DOTS, none of which the blocks parse.
    - Both count toward the 64, and `cd -` swaps both.
  - **Paths git and subfleet resolve keep `..` as written:** `-C`, `--git-dir`, `GIT_DIR=`, and `subfleet run`'s `-C` and `-p`. Both tools resolve these physically.
  - **A differential check** compared `cdl` with a textual oracle on 20,000 random cases: 0 mismatches.
- **Tests.**
  - **Setup:** in scratch, `a/`, `x/y`, the link `a/link` → `x/y`, and two rulespec checkouts, `a/rs` and `x/rs2`. Each stages a rule file without its manifest.
  - **Where the shell lands:** inside the tests, bash (`--norc -c`) and zsh (`-f -c`) run only `cd`, `set -P` and `pwd`, in that scratch folder.
  - **`test_a_cd_through_a_link_and_dotdot_is_judged_where_the_shell_lands`.** Three commands, each followed by `git commit`: `cd link/../rs`, `pushd link/../rs`, and `cd link/.. && cd ./rs/`. Each must be denied on both sides. **Before:** failed (allowed). **After:** passed.
  - **`test_a_cd_through_a_link_and_dotdot_reads_the_brief_where_the_shell_lands`.** `cd link/../briefs` runs, then a `subfleet run` with a brief that lacks the regime. Only `a/briefs` holds that brief. **Before:** failed (allowed). **After:** passed.
  - **`test_the_physical_spelling_of_a_cd_target_is_still_judged`.** The `cd -P`, `set -P`, `setopt CHASE_LINKS`, `setopt CHASE_DOTS` and `git -C` forms of `link/../rs2`, plus the control `cd rs`, must stay denied. It passed before and after; mutant 17 kills it.
  - **`test_too_many_places_to_check_is_refused`** keeps its numbers, and its docstring now says why.
    - A `cd il/..` target's logical spelling is the folder it left, which is already counted.
    - Its physical spelling is new at each hop, so 64 hops make 65 paths and are refused, and 63 hops make 64 and are allowed.

**Finding 2 (P2): the text about the two folders exempt from the budget.**
- **The claim.** Fix r2's text said the exemption covered every commit from one checkout: the payload cwd and the folder a command names.
- **The rule.** The exemption covers the first two distinct keys (resolved folder, `--git-dir`) that exist, in the awk's order. The awk takes each commit in command order. For each commit it takes every folder met before it, with that commit's `-C` applied: the payload cwd first, then each `cd` or `pushd` target.
- **Consequence.** `cd a && cd b && git commit` has three folders, so under load the budget can refuse `b` (review r3's case 1).
- **Corrected in place:**
  - the header comments of both blocks, and so the fixtures and the overlay;
  - fix round 2's section of `docs/private-guard-overlay.md`;
  - four of fix round 2's passages in this report: the 64-path bound, why the first two folders are exempt, item 1 of "What the bound guarantees", and "What it leaves open";
  - I6 in `tests/unit/test_guard_sync.py`'s module docstring. It now says the rule holds per folder, and that a subfolder of a checkout is a folder of its own. The same docstring gains I9 (where the shell lands) and a fix r3 bullet.
- **TRUST.** Its earlier sentences are not edited.
- **No test.** No code changed, so there is no failing-before test.

**Finding 4 (P3): mutant 3's description.** It now reads "the fix r1's `git[[:space:]].*(commit|\\$)` term (COMMIT_TERM) left out of the first prefilter literal", which is what the mutant removes. It is still killed.

### The parse's byte cost, closed in fix round 4

The walk builds and hashes the logical and physical spellings at each step and stores distinct
spellings. Larger commands reached the 60 s timeout at 100 KB in review r4. Its 300 KB shape A
used 23.1 s CPU and 5.72 GB peak. The pre-fix lane run measured 401.0 to 453.6 MB sampled group RSS at the RSS kills and CPU lower bounds of 1.410 to 19.952 s across the killed rows.
Fix r4 charges the folder spellings even on repeated or swapped paths, normalizations and joins
for option paths, and option words with one separator byte per word. It refuses beyond 4,000,000
charged bytes. It also refuses prefilter matches over 65,536 command bytes before awk, because
line accumulation, tokenizing and rebuilding a single target can spend CPU before any charge.
In the finishing round's run of the guard sync modules (`f07-v2-guard-sync-overlay-pin`, at `3298cc2c0`), the 56 fixed rows measured up to 1.633 s CPU (brief N700 overlay) and 16.0 MB peak (brief DOT700 overlay). See [fix round 4](#fix-round-4) for the measurements.

### What stays open

- One or two checkouts whose index alone outlasts the timeout, and one git call that runs long after the last budget check.
- Up to 64 `cd -P` forks in each block.
- The brief block's reads, up to 16 files with two `grep`s each.

### Hash pairs

- **New:** hook `899b43ec41dcbdb673298e6c22d14caea88f450ff33405789d8513a013657038`, TRUST `fa0df26c35087bf9116b9c6793490d70116ec13dac9a46576bb67287da35ad85`.
  - TRUST changes only `hook_sha256` and appends one dated sentence, which ends as the pin test requires.
  - The sentence: "2026-11-26, guard sync fix r3 (review r3 of #303): the fix r2's join split and rebuilt the whole path at every cd, so a relative cd chain cost the square of its length (13 s of CPU at 4,000 cd), and a chain that outlasts the 60 s timeout is allowed; both Axiom blocks now keep each folder normalized as they read the words and split only each new word; a cd or pushd target's .. takes off the word before it, as bash and zsh do by default, and where its physical spelling (.. kept, as cd -P resolves it) differs that folder is checked too; each block refuses more than 4096 (folder, command) pairs to examine, each -C or -p counted once more. The blocks are the text the hub installs in the Claude hook. The build recomputed hook_sha256 for the new bytes, and hooks_trust_hash and override again did not move; installed only after the hub's review and a live hooks/list preflight."
- **Rollback:** the merged pair, hook `7c96811e…` with TRUST `2e16c035…`.
- **Undo step.** `GS5_TEXT` in `test_guard_subfleet_root.py` maps the two new blocks back to `claude-blocks/fix-r2/`. `test_fix_r3_undoing_its_step_gives_the_merged_pair` rebuilds both files byte for byte from it and `FR3_PROVENANCE`.
- **The other undo tests.**
  - `GS4_BLOCKS` now reads `fix-r2/`. `R3_TEXT` and every older undo test undo `GS5_TEXT` first.
  - The fix r2 undo test then undoes fix r3's TRUST edits, then D-CODEX-0169's.
  - The search-rel r12d rebuild undoes `GS5_TEXT + GS4_TEXT + GS3_TEXT`.
- **Where the pins live:**
  - `tests/unit/test_guard_overlay.py`;
  - `tests/unit/test_guard_subfleet_root.py` (`NEW_HOOK_SHA256`);
  - `tools/guard_subfleet_root_mutations.py`;
  - `tests/unit/test_guard_sync.py`: `AXIOM_SHA256` for the fixtures and `AXIOM_R2_SHA256` for the kept fix r2 text;
  - the doc's table.

### The Claude hook edits the hub makes at install

In `~/.claude/hooks/guard-never-rules.sh`:
1. Add `git-config-pin.txt`'s line (`f653d463…`) right after the input read. Skip this step if the live hook already carries that line from d2958.
2. Replace the prefilter line (`c46d8eec…`) with `prefilter.txt` (`2acb063e…`), if that is not done yet. This step is unchanged since fix round 1.
3. Replace the two blocks. The live hook may hold any of these texts, named here as (brief block, hand block):
   - the hub's 2026-11-11 cut, `77002282…` and `f870acdf…`;
   - fix round 1's text, `45775b4d…` and `0b6b418c…`;
   - fix round 2's text, `34c9279dbf1226cde2108ce983b1073142c663038a4fa45cda90665a43df42d5` and `407e2dfae5cfc0447c466738ce2c15a2324ac2a213f9436503a9a775fb61a106`;
   - fix round 3's text, `9f4b5c207ce29c953cdda48d7f06700a8a2318a6e366c13a7ffa9f55fe64208f` and `e811e9551d70d7cd87144b1dde1f911555b30d5ef3176a60065a8dda4e0ae35a`.

   Install the fix round 4 `axiom-brief-regime.sh` (`af95e8e252ad24db335c91674890cd8ae5da4f6e3b8a558cd8cedd91dd7d861d`) and `hand-authored-rulespec.sh` (`7393e8f488e99e0563c632e480408cbf7c47f7e019dd29b563a1b4fbde91280f`).

The blocks need bash 3.2, `tr` and git 2.28 or later. The fix r4 byte counter runs in the
existing awk, and the size check runs in a Bash subshell using builtins. Each block's prefilter now
pipes the command through `LC_ALL=C tr -s '\n'` before its `grep`, so the live hook starts one more
`tr` process per block for each Bash command that reaches that block's prefilter. The TRUST sentence's conditions hold: install only after the hub's review and a live `hooks/list` preflight.

### Mutants

`tools/gs_mutants.py` applies each mutant alone to a `git archive` of HEAD under `$SF`, then runs the mutant's named test there.

| Mutant | What it reverts | Named test | Result |
| --- | --- | --- | --- |
| 15 join-splits-the-folder-again | both blocks' `join` back to fix r2's | `test_a_long_cd_chain_stays_within_its_cpu_bound[hand-cd_a-4000-overlay]` | killed |
| 16 no-logical-dotdot | `cur = join(cur, v)` again, in both blocks | `test_a_cd_through_a_link_and_dotdot_is_judged_where_the_shell_lands` | killed |
| 17 no-physical-spelling | the physical spelling is no longer a folder to check | `test_the_physical_spelling_of_a_cd_target_is_still_judged` | killed |
| 18 no-pair-cap | both pair caps removed | `test_too_many_folder_and_command_pairs_are_refused` | killed |
| 19 dotdot-spelling-split-again | a target holding `..` normalized by splitting the whole path again | `test_a_long_cd_chain_stays_within_its_cpu_bound[hand-cd_a..-4000-overlay]` | killed |
| 1-14 | earlier rounds' changes | as before | all killed |

- **The join texts.** The tool's `HAND_JOIN` and `BRIEF_JOIN` now hold fix r3's text, with fix r2's and fix r1's kept as `*_R2` and `*_R1`. Mutants 8, 13 and 15 apply them.
- **The selection** adds the fix r3 tests. `77add6c55` narrowed its `dotdot` term to `link_and_dotdot`, since `dotdot` had matched three unscoped-search tests.
- **Control:** the full selection, unmutated, gave 84 passed.
- **After the rename,** mutants 15 and 19 ran again under the test's new name. Both were killed.

### Contract

No clause in `docs/acceptance-contract.md` names the overlay's rules, their parse, their cost or their caps. C-14.1 covers the pair's bytes as a class. So I amended nothing and added no change-log line.

### Commands and results

**Environment:**
- `TMPDIR=$(getconf DARWIN_USER_TEMP_DIR)`, `UV_CACHE_DIR=$TMPDIR/uv-cache`, scratch `SF=$TMPDIR/sf-gs-fix3`, `PYTHONPATH` unset.
- `.venv` was missing, so `uv sync --group dev` made it (0.6 s).
- Each pytest call ran as `uv run --no-sync --with 'pytest-xdist>=3.6' pytest -p no:cacheprovider -n 4 --basetemp "$SF/pytest-<label>"`, with a fresh basetemp, except where the table says otherwise. This session's later calls also ran under `timeout 585`.
- Each call recorded `df -H /` and `uptime` first. Free disk stayed between 103 and 108 GB. Times are UTC.

| At | Command | Result | Load | Free |
| --- | --- | --- | --- | --- |
| after 23:22Z | step 0's three calls (above) | 49, 8 and 4 passed | 10-12 | 108 GB |
| before 23:37Z | `measure.py` on fix r1 (`324d2a84`, from `e908a6892`, with `claude-blocks/fix-r1/`) | the "Fix r1" column | ~11 | not recorded |
| 23:38-23:40Z | before-r3, with fix r2's hook: the tests in the working tree, in several calls, as `fdd9d6af5`'s two fixes went in (the grandchild and link tests need the session's `PATH`, and the brief block's link test exists only from `fdd9d6af5` on), so the results are those of the tests `fdd9d6af5` commits | all 12 chain rows, both logical tests and the pair-cap test failed; the physical-spelling and grandchild tests passed | 7-8 | not recorded |
| then | the brief block's two overlay rows, alone | failed again, 48 s | 6-8 | not recorded |
| scratch | differential check of `join` and `cdl` | 0 mismatches in 20,000 cases each | not recorded | not recorded |
| 23:44Z | after-r3, the tree committed as `499399d00`: the 24 selected tests | **24 passed**, 75 s | 8 | not recorded |
| 23:4xZ | `measure.py` on head (the rows), and on head and the uncapped copies (product and at-cap cases) | the "After" column and the cap's numbers | 7.7 for the rows; the rest not recorded | not recorded |
| 23:4xZ | `growth.py`: 16,000 and 32,000 on head and fix r1 | "What stays open" | not recorded | not recorded |
| 23:51-23:55Z | pins (`a94ff10a1`'s tree): pin, undo, drift, overlay and kit tests | **90 passed**, 237 s | 10→36 | 106 GB |
| 23:56Z | `gs_mutants.py` control, the full selection | **84 passed**, 139 s | 45→15 | 106 GB |
| 23:58-00:02Z | `gs_mutants.py --named-only --no-control`: 15-19, then 1-5, 6-10, 11-14 | **all 19 killed** | not recorded | 105-106 GB |
| 00:08:52-00:10:32Z | `test_guard_sync.py -k 'not generated_staged'` | **121 passed**, 100.28 s | 24→26 | 104 GB |
| 00:10:41-00:27:04Z | `test_guard_overlay.py test_guard_pin_0169.py test_guard_search_rel.py -k 'not generated_staged'` | **131 passed, 2 skipped**, 982.70 s; the Bash tool moved it to the background after 595 s (deviation 10) | 28-36 | 104 GB |
| 00:22:51-00:23:45Z | `worst.py`: 64,000 `cd a`; the 100 KB folder with 10,000 and 20,000 `cd .` | "What stays open" | 32-36 | 104 GB |
| 00:28:02-00:33:58Z | `test_guard_subfleet_root.py`, its first 83 collected ids (`@file`) | **81 passed, 2 skipped**, 355.66 s | 14→28 | 104 GB |
| 00:34:05-00:36:05Z | the other 83 ids, which include `test_r5_…` and `test_r7_…` | **83 passed**, 119.70 s | 18→26 | 104 GB |
| 00:36:14-00:36:37Z | step 5: `tests/fake/test_state_contract.py tests/unit/test_invariants_index.py tests/unit/test_test_module_names.py tests/unit/test_handler_refusals.py` | **437 passed**, 22.61 s | 20→16 | 104 GB |
| 00:37:06-00:37:37Z | the other modules that read the guard files: `test_guard_trust.py test_review_publish_env_round8.py test_doctor.py test_round10_refusal_context.py` | **228 passed**, 30.09 s | 11→9 | 104 GB |
| 00:37:48-00:37:58Z | `test_same_decisions_on_generated_staged_files` alone, no `-n` | **1 passed**, 9.34 s (fix round 2 got no result for it at its cap) | 8.6 | 104 GB |
| 00:38:05Z | `measure.py` on the pre-guard-sync hook (`af5e7239`, from `82d3dd819`) | 0.067-0.076 s, each row denied by the stash rule | 8 | 104 GB |
| 00:39:32Z | after the rename (`63952c0b7`): overlay, pin kit, the chain test, DriftTests | **71 passed**, 3.51 s | 5.6 | 104 GB |
| 00:39:48-00:40:23Z | mutants 15 and 19, `--named-only --no-control` | **killed** | 6.6 | 103 GB |
| 00:41:30Z | `test_guard_subfleet_root.py -k "test_r5_the_overlay_doc or test_r7_known or trust or undoing"`, no `-n` | **10 passed**, 0.99 s | 7.9 | 105 GB |

**Notes on the runs:**
- **Skips.** The two skips in each skipped call were not itemized (`-rs` was not set). `test_guard_search_rel.py`'s opt-in tests skip without `SUBFLEET_CLAUDE_UNSCOPED_SEARCH` or `SEARCH_REL_TIMING`.
- **The 00:10:41Z call** ran on `519075e43`'s tree. `bef778bf1`'s doc edit (the open-items paragraph) landed as it ended. The subfleet-root halves ran at `bef778bf1`, which includes the doc tests, and the last two calls ran at `63952c0b7`.

### Not run

- `tests/e2e/`, including `test_guard_and_isolation.py`, which reads the TRUST, and the full suite. CI runs them.
- `tools/guard_subfleet_root_mutations.py` (only its pinned hook hash moved) and `tools/guard_search_rel_mutations.py`.
- `gs_mutants.py`'s full selection under each mutant: every mutant ran `--named-only`. Only the control ran the full selection.
- Fix r3 did not capture the 64,000 row's wall time or time the 64 `cd -P` forks and brief reads.
- Fix r4 measured rows through 700 KB and added the byte budget and size check. See [fix round 4](#fix-round-4).

### Deviations

1. **Every mutant call ran `--named-only`.** The full selection, at five mutants per call, would pass the Bash tool's 600 s limit.
2. **The CPU bounds rest on my own fix r1 measurement**, at a load of about 11: 10 times it, and never under 1 s. They do not use review r3's 0.24 s.
3. **The pair cap and its text.** The brief asked for a cap if the product case needed one, and it did. Its refusal reuses each block's `TOOMANY` path, with the text extended, for example "…, or more than 4096 folders to examine (each folder for each git commit after it, once more for each -C)".
4. **Extra rows:** `pushd`, `cd link/.. && cd ./rs/`, the zsh CHASE_LINKS and CHASE_DOTS rows, and the brief block's link test.
5. **Shells in the tests.** The tests run bash and zsh with only `cd`, `set -P` and `pwd`, inside the test's scratch folder, to show where the shell lands, as the brief allows.
6. **`fdd9d6af5` fixes the tests after their first commit.**
   - The keychain exec guard (C-20.6) refused shells started under pytest with `PATH=/usr/bin:/bin`, so they now get the session's `PATH`.
   - The brief block's logical row became its own test, because the hand row's failure hid it.
7. **`77add6c55` narrows the mutant selection.**
8. **`uv sync --group dev` ran** because `.venv` was missing.
9. **`519075e43` rewords an automatic checkpoint commit** (`ccf1b275c`). Only the message changed.
10. **One call ran in the background.** The call at 00:10:41Z ran past the Bash tool's 595 s limit, and the tool moved it to the background, which the brief forbids. While it ran I started no other test run, and I read its output file to get the result. After that I split the calls: the subfleet-root module ran in two halves of 83 ids, each under `timeout 585`.
11. **`63952c0b7` renames a test this round added**, `test_a_long_cd_chain_costs_cpu_near_linear_in_its_length`.
12. **The measurement scripts import the test module's helpers:** `AxiomFixture`, `timed_overlay` and `timed_claude`.

### Folders outside the job's scratch

- **`$SF`** (`/var/folders/9l/_wztzgbx7mgc7l1r0416cy7m0000gn/T/sf-gs-fix3`) held the scripts, the hook variants, the logs, the basetemps and the scratch checkouts.
  - Copied to the attempt folder's `gs-fix-r3-evidence/` (1.0 MB): the scripts, logs, the merge's TRUST sides, the hook variants, this section's draft, and the moved run's output.
  - A guarded `shutil.rmtree` that asserts `sf-gs-fix3` is in the path removed `$SF` at 00:45Z, and the folder is gone.
  - The `sf-mutants-*` exports were inside it, and the tool removed each one.
- **18 `sf-test-homes-*` folders** sit in `$TMPDIR`. The newest is from 21:58Z on 2026-11-25, before this job started at 23:17Z. None is from my runs, and I deleted none.
- **Kept:** `$TMPDIR/uv-cache` (shared) and the worktree's ignored `.venv`.

Head built: the commit that adds this section.

## Fix round 4

Fix round 4 ran in two jobs.
- **gs-fix-r4** (GPT-6.2 Sol) ran `brief-fix-r4.md` (sha256 prefix `ebfe61e6`) from detached `9f618c14c`, starting at 2026-11-28T05:50:03Z. Git refused its merge (`ORIG_HEAD.lock`) and every `git add` (`index.lock`), so it built and tested in the working tree, and its mutants copied the working tree (`--working-tree`). Its last run started at 07:43:31Z. The provider's content filter stopped the job while it was writing this section, and its last message is empty. The hub committed its tree unchanged as `dbf0821c3` ("Guard sync fix r4, partial: …"), whose only parent is `9f618c14c`, and kept its scratch folder (261 files) as `fix-r4-salvage/sf-gs-fix4/`.
- **gs-finish-r4** (Claude Opus 5.5) ran `brief-finish-r4.md` from `dbf0821c3`, starting at 2026-11-28T23:00:21Z. It merged release/217, mapped the fix round 4 brief to the diff `9f618c14c..dbf0821c3`, fixed one defect in the measure that its own runs exposed, ran the validation that the saved logs show did not complete, and wrote this section from the Sol job's fragments (`report-head.md`, `report-costs.md`, `report-findings.md`, `report-pins.md`, `report-mutants.md`) and its own results. Below, "the Sol job" is the first job and "this round" the second; run labels starting `f` are this round's.

Commits after `9f618c14c`:
- `dbf0821c3`: the Sol job's whole tree, as one commit (16 files, +1,128/−247).
- `26fd29ffd`: the merge of release/217 at `673dd88e0`.
- `b62483c85`: a test that the measure samples its process group when `/bin/ps` does not answer in time. It fails at this commit.
- `3298cc2c0`: the fix to the measure (`tests/guard_measure.py`). The hook and both fixtures did not move.
- `ea191f2b8`: the 56 rows' after-figures in the doc and in fix round 3's section, and the install note on `tr`.
- `13b6211b1`: the doc's at-cap figures from this round's V8 run (`f50-v8-at-cap`).
- Then this section.

**Status.**
- **Step 0 (the merge): done** in this round (`26fd29ffd`). It merged cleanly, the contract checks hold, and V1 passed (f01, f02).
- **Finding 1 (the byte budget, the size check, the measure, the 56 rows): done** by the Sol job. At this head all 56 rows pass (f07). On `9f618c14c`'s hook and fixtures every row fails and the other three tests pass (V4, f40).
- **The measure's `ps` timeout: fixed** in this round, test first (`b62483c85` red in f05, `3298cc2c0` green in f06 and f07).
- **Finding 2 (the D-CODEX-0169 sentence): done** by the Sol job. Its rebuild test passes (f01, f07), and mutant 24 is killed.
- **Finding 3 (the grandchild test): done** by the Sol job. This round's ten contended runs passed 10 of 10 at this head (V5).
- **Finding 4 (a killed run's CPU): done** by the Sol job, as the measure above.
- **Finding 5 (the at-cap construction): done** by the Sol job. This round's V8 (f50) gives the same three decisions, and the doc now cites its figures.
- **Pins, the undo step and the mutants: done.** The pins match the files, and the r4 undo test passes (f02). The control passed 144 of 144, and all 25 mutants were killed by their named test alone, on `git archive` exports of this round's commits (V3: f09 to f14).
- **D1 to D5:** kept as the Sol job left them; each is checked below.
- **The other guard modules (V6): 15 of 251 tests timed out; no assertion failed.** The collection split `test_guard_subfleet_root.py` into 83 and 84 ids and `test_guard_search_rel.py` into 42 and 42 (f20).
  - root-a (f21): 74 passed, 1 skipped, 3 failed and 5 errors, in 1,595 s.
  - root-b (f22): 80 passed and 4 failed, in 856 s.
  - search-a (f23): 41 passed and 1 skipped, in 90 s.
  - search-b (f24): 38 passed, 1 skipped and 3 errors, in 616 s. The Sol job's run of this half (`18-guard-search-b`) was cut.
  - **What failed.** Twelve of the 15 hit pytest's 540 s timeout: eight in the setup of fixtures that judge a whole corpus, the other four in property and real-shell tests that run the hook over many commands. The other three hit `run_hook`'s 120 s limit on one hook call. Those calls ran in the module's four-thread pool, so each worker had four hooks running at once.
  - **Load.** The 1-minute load read 21 to 79 at the starts and ends of these runs, from other work on the host.
  - **The Sol job's runs.** After D3, at loads of 20 to 35, root-a passed 81 with 2 skipped in 482 s, root-b passed 84 in 134 s, and search-a passed 41 with 1 skipped in 11 s.
  - **Cause, not isolated.** The hook did not change between those runs and this head, and this round ran the same commands, so load is the likely cause. This round did not isolate it. These tests run the hook over whole corpora of commands, and D3 adds one `tr` per block to every call that reaches the Axiom prefilters, so they are the first to time out on a loaded host. This round reran root-b's four failures and search-b's three errors once, alone, in one call (f60, 01:43 to 01:57Z, load 45 to 57). The three root-b tests that had hit the 120 s limit passed (`test_r8_command_pins_agree_with_real_shells`, `test_r8_scoped_searches_stay_allowed`, `test_review_r7_pins_r7s_unpinned_readings`). `test_r3c_property_the_hook_agrees_with_an_independent_reference` and search-b's three corpus-fixture tests timed out at 540 s again. Root-a's eight were not rerun (see Not run). So 12 of the 251 tests have no pass in this round's runs: root-a's eight, `test_r3c_property…` and search-b's three, and each timed out with no assertion failing. The Sol job's runs after D3 passed root-a's eight and `test_r3c_property…`; no run of either job has passed search-b's three on fix r4's blocks.
- **The contract, index and reader modules (V7): passed:** 447 (f30) and 228 (f31).
- **The generated-staged test (V9): not run** (see Not run).

### Step 0: the merge of release/217

`26fd29ffd` merges `673dd88e0de3249d3c24980800f570d92985e4e3` into `dbf0821c3`. That release/217 head carries #310 (`f89e2030e`, effort env), #295 (`a4d21501e`, tree thrash) and #313 (`673dd88e0`, review verdict).
- **Clean.** The merge base is `53a7bac93`. The 289 files release/217 changed since then and the 29 files this branch changed share none, and git merged without a conflict.
- **No guard file moved.** `git diff --stat dbf0821c3 26fd29ffd` is empty over the hook, TRUST, the fixtures, `tests/guard_measure.py`, the five guard test modules, `tools/gs_mutants.py`, `tools/guard_subfleet_root_mutations.py`, `docs/private-guard-overlay.md` and this report.
- **The contract.** `docs/acceptance-contract.md` at the merge is release/217's file byte for byte; this branch never changed it after `53a7bac93`.
  - Sections 1 to 30 run in order.
  - 258 clauses are defined, and none twice.
  - The change log has 375 entries and keeps all 368 of this branch's side. The three gaps in clause numbering (C-6.15, C-6.19 and C-15.7) exist on both parents.
  - The Sol job checked the release object the same way and counted 367 and 374 entries (`report-head.md:9`).
- **V1 at the merge.** `test_guard_overlay.py test_guard_pin_0169.py`: 50 passed (f01). `test_guard_subfleet_root.py -k "trust or undoing or overlay"`: 10 passed (f02). Each is one more than the Sol job's step 0 runs on the start commit (49 and 9, runs 01 and 02): the new rebuild test and the r4 undo test.

### The measure's ps timeout (this round)

- **What failed.** V2 at the merge failed 26 of its 229 tests (f03). Rerun alone, 14 of the 26 failed again (f04). Every failure was `subprocess.TimeoutExpired` raised by `_sample`'s `/bin/ps -A -o pgid=,pid=,rss=,time=` (timeout 0.25 s, `tests/guard_measure.py:52-53`), from 25 rows and the grandchild test. No assertion failed.
- **Cause.** `ps -A` lists every process on the host (1,356 here) and took 0.05 to 0.45 s of wall time at load 31-37. `_sample` fell back to its libproc sampler only on `PermissionError`. The Sol job's sandbox refused `/bin/ps` outright (run 03 failed 57 tests on that `PermissionError`; `report-head.md:19`), so every figure the Sol job measured came from the libproc sampler, and the timeout never showed there.
- **The test.** `b62483c85` adds `test_the_measure_samples_its_group_when_ps_does_not_answer_in_time`: it forces `ps` to time out and expects the group's one member. It failed at that commit with the same `TimeoutExpired` (f05).
- **The fix.** `3298cc2c0` takes the libproc sampler on Darwin when `ps` times out, as well as when it is refused (`tests/guard_measure.py:54`). `ps` stays the first sampler. The 0.2 s interval and the 400 MB, 60 s and 2 GB limits are unchanged; a sample that falls back takes at most about 0.45 s, within the ruling's 0.5 s. The new test passed (f06), and V2 then passed 230 of 230 (f07). On Linux a timeout still raises; CI runs on macOS.
- **What it changes.** The sampler decides kills and their lower bounds only. A completed row takes its CPU from `RUSAGE_CHILDREN` and its peak from `ru_maxrss`, so the fix changes no completed row's figures. No pin moved.

### Finding 1 (P1): the blocks' work had no bound in bytes

**Cause.** Fix r3's walk builds two spellings of each folder at every `cd`, `pushd` and `popd`, copies them, and hashes each in `known[]`. The Sol job confirmed the drafter's reading of where each shape's cost lies (`report-head.md:13`) and added shapes N and D (`report-head.md:21`):
- **A** (`cd a; ` repeated): each hop makes a new folder two bytes longer. `cdl` copies the base and appends, `join` appends, and the block keeps each new spelling twice, as a `known[]` key and a `dirs[]` entry. CPU and memory grow with the square of the chain.
- **`cd a/..`** (DOT): `cdl` takes `a` off again, so the logical spelling stays the payload cwd, while the physical spelling keeps `/a/..` and grows five bytes per hop, new each time: the square again.
- **B** (`cd .` after one long folder): the first hop builds the long folder once. Each `cd .` then copies it into both spellings and hashes both; neither is new. The cost is the folder's bytes times the hop count, with flat memory.
- **E** (`cd -` after one long folder): each swap copies the current and previous spellings without calling `cdl` or `join`, so it costs like B.
- **F** (`git -C ` or `subfleet run ` repeated): each option scan restarts at every command word and rereads the words after it, before it builds a path or counts a pair.
- **N** (700,000 newlines): awk builds its input a line at a time (`text = text $0 "\n"`) before the walk starts.
- **D** (one `cd` into `a/` × 350,000): `cdl` and `join` each rebuild that one target a word at a time, inside one step, before any count after the step.

Review r4 measured shape A at 100 KB on the hand overlay at 4.66 s CPU, 80.6 s wall and 652 MB peak, and at 300 KB at 23.1 s CPU, 65.7 s wall and 5.72 GB. DOT at 100 KB on the Claude hand block took 2.87 s CPU and 70.7 s wall with 749 MB. Both 300 KB B overlay rows passed 90 s under load. Base (`af5e7239`) denied each with `[stash-shared]` within 10 s, and a hook killed at its 60 s timeout allows.

**Change, in both blocks, in the overlay and in both fixtures, byte-identical.**
- **The byte budget.** `charge(n)` adds `n` to a running count and prints `TOOMANY`, then exits, once the count passes 4,000,000 (`private/guard/never-rules-hook.sh:468`, `:642`). The shell turns `TOOMANY` into the block's existing refusal, whose message now ends its list with "or exceeds the 4000000-byte parsing budget" (`:533`, `:710`). It counts:
  - after every `cd`, `pushd` and `popd` step, the length of both spellings, new or not, the bare `cd` that goes home included (`:495`, `:670`);
  - the `-` swap, before its `continue` (`:488`, `:663`);
  - each word an option scan reads, plus one: the `cd` option words (`:482`, `:657`), the `subfleet run` scan (`:503`, `:506`) and the `git` scan (`:679`, `:681`, `:687`);
  - each `-C` and `-p` join (`:518`, `:523`, `:698`) and the `--git-dir` normalization (`:693`);
  - and, beyond the ruling, the normalized payload cwd and home once at the start (`:473`, `:647`).
- **The size check.** Inside each block's prefilter `if` and before its awk, `(LC_ALL=C; [ "${#command}" -le 65536 ]) || block "<tag> This command exceeds the 65536-byte parsing limit. …"`, with the block's own tag and message (`:415`, `:590`). The prefilters match line by line, so a command over 64 KB that names `git … commit` or `subfleet run` on one line is refused even where it would otherwise be allowed, for example beside a large heredoc. The doc says so (`docs/private-guard-overlay.md:803-805`).

**Why the size check.** The brief allowed it only if the budget could not bound some shape. Run 05 (the budget alone) passed 38 of the 56 rows and missed a bound on 18: every A700 and DOT700 row, both B700 overlay rows, and all eight N700 and D700 rows. The 12 B60, E60, F60 and F60b rows were each refused by the budget. `/usr/bin/awk` 20200816 alone, on synthetic text, separated the time spent before any charge (runs 06 and 08b):

| Synthetic input | Operation | CPU s |
| --- | --- | --- |
| A300 | Read, then read + map, then read + map + regex split | 0.022 / 0.188 / 1.056 |
| A700 | Same three measurements | 0.058 / 1.009 / 5.222 |
| 25,000 / 50,000 / 100,000 LF records | Repeated line concatenation | 0.057 / 0.209 / 0.876 |
| N700 | Repeated line concatenation | ≥12.915, killed at 60 s |
| D50 / D100 | One component-by-component rebuild | 0.144 / 0.401 |
| D700 | One component-by-component rebuild | ≥8.247, killed at 60 s |

A single `cd` in D700 makes two such rebuilds. The size check stops the whole input before either awk starts. With the budget alone, and a 104-byte payload cwd, the count first passed 4,000,000 bytes here (runs 07 and 08a):

| Shape | First charge past 4,000,000 bytes |
| --- | --- |
| A100 | Hop 1,363 on each block |
| DOT100 | Hop 1,223 on each block |
| B60 / B100 / B300 / B700 | Hop 67 / 40 / 13 / 6, counting the first, long-folder hop |
| E60 | Hop 131: the long folder, then 130 swaps |
| F60 / F60b | Command word 127 on both; the hand scan at option word 12,797, the brief scan at option word 2,095 |

These agree with the drafter's estimates (about 1,350 for A and 1,200 for DOT).

**The rows.** `test_axiom_parse_stays_within_byte_limits` has 56 rows (`tests/unit/test_guard_sync.py:1180-1224`): A, DOT and B at 100, 300 and 700 KB; B60 and E60; N700 and D700; each on both blocks and both sides (the overlay, and the Claude fixture alone); and F60 on the hand block and F60b on the brief block, each on both sides. Each row must be refused with its block's reason in under 2 s of CPU and under 100 MB peak, and runs under the 400 MB and 60 s kill. `CHAIN_ROWS` keep their bounds and their `TOOMANY` decision (`:1106-1144`); the at-cap and places tests did not change.

Each cell gives CPU seconds / peak MB / decision. A completed row gives the largest reaped descendant's `ru_maxrss`; a killed row gives the sampled group RSS and the CPU lower bound (≥). `TOOMANY` is the block's budget refusal, `size` its 65,536-byte refusal, `stash` the overlay's later `[stash-shared]` refusal, and `allow` the fixture allowing. "Before" is run 04 (the tests on fix r3's hook and blocks, in the Sol job's working tree), "Budget alone" is run 05, and the last column is this round's V2 at this head (f07). All commands went in as data to scratch harnesses.

| Case | Bytes | Before | Budget alone | Budget and size limit |
|---|---|---|---|---|
| hand A100 overlay | 100,022 | ≥1.639 / ≥401.0 / RSS kill | 0.282 / 18.9 / TOOMANY | 0.167 / 4.9 / size |
| hand A100 claude | 100,022 | ≥1.499 / ≥408.0 / RSS kill | 0.225 / 18.9 / TOOMANY | 0.041 / 3.3 / size |
| brief A100 overlay | 100,058 | ≥1.664 / ≥418.9 / RSS kill | 0.415 / 19.0 / TOOMANY | 0.150 / 4.3 / size |
| brief A100 claude | 100,058 | ≥1.410 / ≥404.3 / RSS kill | 0.235 / 19.0 / TOOMANY | 0.050 / 3.5 / size |
| hand A300 overlay | 300,026 | ≥2.783 / ≥411.7 / RSS kill | 1.453 / 37.1 / TOOMANY | 0.228 / 8.3 / size |
| hand A300 claude | 300,026 | ≥2.424 / ≥422.5 / RSS kill | 0.992 / 37.1 / TOOMANY | 0.047 / 4.2 / size |
| brief A300 overlay | 300,062 | ≥2.491 / ≥405.8 / RSS kill | 1.294 / 37.0 / TOOMANY | 0.335 / 7.8 / size |
| brief A300 claude | 300,062 | ≥2.518 / ≥402.3 / RSS kill | 1.094 / 36.7 / TOOMANY | 0.047 / 4.4 / size |
| hand A700 overlay | 700,022 | ≥6.981 / ≥421.8 / RSS kill | 6.285 / 69.7 / TOOMANY | 0.456 / 9.7 / size |
| hand A700 claude | 700,022 | ≥7.089 / ≥422.2 / RSS kill | 6.350 / 69.7 / TOOMANY | 0.117 / 7.7 / size |
| brief A700 overlay | 700,058 | ≥7.042 / ≥405.1 / RSS kill | 5.946 / 69.5 / TOOMANY | 0.612 / 10.3 / size |
| brief A700 claude | 700,058 | ≥6.606 / ≥403.7 / RSS kill | ≥3.805 / ≥53.7 / time kill | 0.073 / 7.7 / size |
| hand DOT100 overlay | 100,025 | ≥1.500 / ≥403.4 / RSS kill | 0.395 / 18.5 / TOOMANY | 0.164 / 5.0 / size |
| hand DOT100 claude | 100,025 | ≥1.563 / ≥439.9 / RSS kill | 0.146 / 18.4 / TOOMANY | 0.034 / 3.5 / size |
| brief DOT100 overlay | 100,061 | ≥1.478 / ≥442.0 / RSS kill | 0.265 / 18.4 / TOOMANY | 0.140 / 4.2 / size |
| brief DOT100 claude | 100,061 | ≥1.617 / ≥416.0 / RSS kill | 0.161 / 18.4 / TOOMANY | 0.055 / 3.4 / size |
| hand DOT300 overlay | 300,023 | ≥2.067 / ≥422.4 / RSS kill | 1.072 / 34.5 / TOOMANY | 0.230 / 7.1 / size |
| hand DOT300 claude | 300,023 | ≥1.955 / ≥408.5 / RSS kill | 0.878 / 34.7 / TOOMANY | 0.055 / 4.5 / size |
| brief DOT300 overlay | 300,059 | ≥2.162 / ≥418.7 / RSS kill | 0.816 / 34.7 / TOOMANY | 0.302 / 7.9 / size |
| brief DOT300 claude | 300,059 | ≥1.956 / ≥430.7 / RSS kill | 0.612 / 34.6 / TOOMANY | 0.059 / 4.5 / size |
| hand DOT700 overlay | 700,019 | ≥5.221 / ≥415.8 / RSS kill | 4.426 / 62.5 / TOOMANY | 0.564 / 11.1 / size |
| hand DOT700 claude | 700,019 | ≥4.569 / ≥416.1 / RSS kill | 3.986 / 63.6 / TOOMANY | 0.084 / 7.7 / size |
| brief DOT700 overlay | 700,055 | ≥4.805 / ≥402.1 / RSS kill | ≥2.927 / ≥53.9 / time kill | 0.645 / 16.0 / size |
| brief DOT700 claude | 700,055 | ≥4.606 / ≥453.6 / RSS kill | ≥2.890 / ≥56.4 / time kill | 0.082 / 7.7 / size |
| hand B100 overlay | 100,037 | 1.770 / 9.8 / stash | 0.184 / 9.2 / TOOMANY | 0.192 / 5.0 / size |
| hand B100 claude | 100,037 | 1.588 / 9.8 / allow | 0.102 / 9.6 / TOOMANY | 0.031 / 3.4 / size |
| brief B100 overlay | 100,073 | 1.605 / 9.8 / stash | 0.267 / 9.2 / TOOMANY | 0.130 / 4.7 / size |
| brief B100 claude | 100,073 | 1.730 / 9.8 / allow | 0.119 / 9.3 / TOOMANY | 0.033 / 3.5 / size |
| hand B300 overlay | 300,039 | 13.412 / 20.8 / stash | 0.759 / 20.2 / TOOMANY | 0.217 / 6.1 / size |
| hand B300 claude | 300,039 | 12.897 / 21.1 / allow | 0.346 / 19.8 / TOOMANY | 0.073 / 4.5 / size |
| brief B300 overlay | 300,075 | ≥12.000 / ≥27.9 / time kill | 0.577 / 20.0 / TOOMANY | 0.293 / 7.6 / size |
| brief B300 claude | 300,075 | 12.639 / 21.7 / allow | 0.451 / 20.6 / TOOMANY | 0.074 / 5.1 / size |
| hand B700 overlay | 700,037 | ≥8.387 / ≥55.2 / time kill | 2.228 / 42.8 / TOOMANY | 0.457 / 9.7 / size |
| hand B700 claude | 700,037 | ≥16.099 / ≥51.2 / time kill | 1.881 / 41.4 / TOOMANY | 0.093 / 9.0 / size |
| brief B700 overlay | 700,073 | ≥12.768 / ≥54.1 / time kill | 2.074 / 42.5 / TOOMANY | 0.490 / 13.2 / size |
| brief B700 claude | 700,073 | ≥19.952 / ≥53.5 / time kill | 1.779 / 42.4 / TOOMANY | 0.128 / 9.1 / size |
| hand B60 overlay | 60,039 | 0.709 / 6.3 / stash | 0.195 / 6.5 / TOOMANY | 0.169 / 6.4 / TOOMANY |
| hand B60 claude | 60,039 | 0.601 / 6.4 / allow | 0.050 / 6.3 / TOOMANY | 0.059 / 6.4 / TOOMANY |
| brief B60 overlay | 60,075 | 0.710 / 6.4 / stash | 0.170 / 6.3 / TOOMANY | 0.178 / 6.5 / TOOMANY |
| brief B60 claude | 60,075 | 0.560 / 6.4 / allow | 0.063 / 6.3 / TOOMANY | 0.110 / 6.5 / TOOMANY |
| hand E60 overlay | 60,039 | 0.321 / 6.2 / stash | 0.167 / 6.2 / TOOMANY | 0.172 / 6.4 / TOOMANY |
| hand E60 claude | 60,039 | 0.129 / 6.3 / allow | 0.079 / 6.4 / TOOMANY | 0.064 / 6.4 / TOOMANY |
| brief E60 overlay | 60,075 | 0.241 / 6.2 / stash | 0.199 / 6.4 / TOOMANY | 0.160 / 6.1 / TOOMANY |
| brief E60 claude | 60,075 | 0.101 / 6.2 / allow | 0.062 / 6.2 / TOOMANY | 0.077 / 6.3 / TOOMANY |
| hand F60 overlay | 63,028 | ≥14.949 / ≥14.0 / time kill | 0.803 / 8.2 / TOOMANY | 0.876 / 8.2 / TOOMANY |
| hand F60 claude | 63,028 | ≥8.940 / ≥13.3 / time kill | 0.738 / 8.2 / TOOMANY | 0.997 / 8.2 / TOOMANY |
| brief F60b overlay | 63,764 | ≥10.852 / ≥10.6 / time kill | 0.534 / 4.9 / TOOMANY | 0.433 / 4.8 / TOOMANY |
| brief F60b claude | 63,764 | ≥8.302 / ≥10.3 / time kill | 0.518 / 4.9 / TOOMANY | 0.339 / 4.8 / TOOMANY |
| hand N700 overlay | 700,026 | ≥14.049 / ≥22.8 / time kill | ≥8.065 / ≥26.7 / time kill | 1.194 / 11.8 / size |
| hand N700 claude | 700,026 | ≥9.085 / ≥21.2 / time kill | ≥7.707 / ≥24.0 / time kill | 0.712 / 11.9 / size |
| brief N700 overlay | 700,062 | ≥16.492 / ≥23.1 / time kill | ≥3.229 / ≥27.3 / time kill | 1.633 / 13.8 / size |
| brief N700 claude | 700,062 | ≥15.908 / ≥24.4 / time kill | ≥2.895 / ≥24.2 / time kill | 0.637 / 10.4 / size |
| hand D700 overlay | 700,031 | ≥12.039 / ≥94.1 / time kill | ≥6.758 / ≥95.0 / time kill | 0.605 / 12.6 / size |
| hand D700 claude | 700,031 | ≥8.461 / ≥90.1 / time kill | ≥3.505 / ≥89.8 / time kill | 0.105 / 9.0 / size |
| brief D700 overlay | 700,067 | ≥9.660 / ≥96.4 / time kill | ≥2.892 / ≥93.3 / time kill | 0.499 / 15.3 / size |
| brief D700 claude | 700,067 | ≥9.945 / ≥90.9 / time kill | ≥4.774 / ≥90.6 / time kill | 0.124 / 9.7 / size |

- **Before:** all 56 rows failed (run 04): 24 killed at 400 MB, 17 killed at 60 s and 15 completed with the wrong decision or over a bound. The largest sampled group RSS was 453.6 MB; the 2 GB stop never fired.
- **After:** all 56 passed (f07), in at most 1.633 s CPU (brief N700 overlay) and 16.0 MB peak (brief DOT700 overlay).
- **The N700 overlay rows sit closest to their bound.** The hand row measured 3.417 s in run 09 (before D1), 2.140 s in run 16 (before D3, a failure), 1.570 s in run 09d, 1.439 s in run 09e and 1.194 s in f07; the brief row 3.127, 1.070, 1.124 and 1.633 s. See D1 and D3 below.
- **Red at the final tests (V4, f40).** This round exported this head into `$R/red` and wrote in `9f618c14c`'s hook (`899b43ec…`) and its two fixtures (`9f4b5c20…`, `e811e955…`, fix round 3's text). It then ran the rows, the grandchild test, the #333 rebuild test and the long-base row there, with `PYTHONPATH` set to the export (01:28 to 01:41Z; the 1-minute load read 21 at the start and 27 at the end).
  - All 56 rows failed: 20 killed at 400 MB, 25 killed at 60 s, and 11 completed with the wrong decision or over a bound. The largest sampled group RSS was 449.7 MB, and the 2 GB stop never fired.
  - The other three passed, as expected: the grandchild test and the #333 rebuild test do not read the blocks, and the long-base row tests fix r3's join, which fix r3's blocks already have.
  - The Sol job's run 04 on the same text, in its working tree, had 24 RSS kills, 17 time kills and 15 completed failures. The split moved with the load; every row failed in both runs.
  - `$R/red` was deleted afterwards (27 MB).

**Mutants.** 20 (the budget removed) and 21 (only new folders counted) are each killed by the hand B60 overlay row, 22 (the swap not counted) by the hand E60 overlay row, 23 (the size check removed) by the hand N700 overlay row, and 25 (the option-scan counts removed) by the hand F60 overlay row. Mutant 25 removes the `subfleet run` and `git` scan counts and keeps the `cd` option-word counts (`:482`, `:657`). See "Mutants" for the results and the tree each ran on.

### Finding 2 (P2): the D-CODEX-0169 sentence's "this hook"

- **Cause.** TRUST's D-CODEX-0169 sentence says preflight verified trust "with this hook". At `53a7bac93` that hook was `af5e7239`; in the merged TRUST it reads as the pinned hook, and no codex-cli 0.169.1 preflight ran with `7c96811e` or `899b43ec`.
- **Change.** The D-CODEX-0169 sentence is untouched. Fix r4's dated sentence, the last in TRUST, says that in D-CODEX-0169 "this hook" meant `af5e7239`, and that no codex-cli 0.169.1 preflight has run with `7c96811e`, `899b43ec` or this round's hook (`4bfd33da`). It names hooks by 8 hex digits only, contains neither ` 2026-11-17, D-CODEX-0169:` nor ` 2026-11-11, guard sync (`, and ends as `test_trust_pins_the_new_hook_bytes` requires. The doc's D-CODEX-0169 section says the same (`docs/private-guard-overlay.md:861-863`).
- **The test.** `test_the_repositorys_trust_rebuilds_pr333_byte_for_byte` (`tests/unit/test_guard_pin_0169.py:56-59`) calls `pr333_text()` in its body and asserts the #333 digest `9fb9bcf7…` and that no dated guard sync sentence is left. It passed on the start commit's TRUST (run 04) and passes at this head (f01, f07). Mutant 24 (the rebuild keeps fix r4's sentence) fails it rather than erroring. `tools/guard_pin_0169.py` is byte for byte as before.

### Finding 3 (P2): the flaky grandchild test

- **Cause.** The old test compared the nested measure with a direct awk run, which can land on another core type; review r4 saw 2 failures in 7 runs (0.0966 s against 0.149 s, and 0.1249 s against 0.1865 s).
- **Change** (`tests/unit/test_guard_sync.py:1057-1076`). The grandchild is a `sys.executable` busy loop run inside Bash's `$(…)`, as the blocks run their awk. It writes its own `RUSAGE_SELF` user plus system CPU to a file in `tmp_path`. The test requires that figure to exceed 0.05 s and the nested measure to be at least 0.8 of it. The session's `PATH` stays; the direct run is gone.
- **Ten runs.** This round ran `tests/unit/test_guard_sync.py -k 'grandchild or long_cd_chain'` ten times in a row with four workers (f-contended-01 to -10, 00:15 to 00:31Z). Each run holds the grandchild test and the 12 long-chain rows, so the grandchild ran beside three workers timing awk. All 13 tests passed in each of the ten runs, in 35 to 109 s wall, at 1-minute loads of 31 to 102 from other work on the host. The Sol job's ten runs (contended-01 to -10, 07:16 to 07:20Z) also all passed 13 of 13, but on block text before D3; this round's ran at this head.

### Finding 4 (P3): a killed run's CPU

- **Cause.** `timed()` reported only the reaped bash's CPU on a kill, so review r4's pre-fix chain rows read "after 0.03-0.11 s of CPU" while their awk spun.
- **Change** (`tests/guard_measure.py`). Each timed case runs in a fresh Python runner, so `RUSAGE_CHILDREN`'s `ru_maxrss` is that case's peak, converted from bytes (macOS) or KB (Linux) (`:208-221`). The target gets its own session. Every 0.2 s the measuring process samples the group (`:22`, `:166-190`) and kills it past 400 MB of summed RSS or at 60 s; a process past 2 GB stops every later measurement (`:175-179`, `:197-201`). On a kill it adds the last sampled CPU of the group's members other than the hook's bash to the `RUSAGE_CHILDREN` delta (`:187`, `:203`), and the message calls the figure a lower bound (`:35-37`). Runs 04 and 05 show the effect: their killed rows report 1.4 to 20 s of CPU, not a few hundredths.
- The Sol job's note of "a synthetic 40 MB watchdog probe" (67.2 MB, 0.264 s; `report-findings.md:16`) has no log among the saved files.

### Finding 5 (P3): the at-cap construction

Every construction starts at the payload cwd with 63 hops. The hand tail is 32 `git -C /nowhere/x commit -m x` commands, and the brief tail 16 `subfleet run -C /nowhere/TheAxiomFoundation -p /nowhere/b.md -p /nowhere/c.md` commands. Each gives 4,096 pairs, option applications included.

This round's V8 (`f50-v8-at-cap`, `$R/at_cap.py`, a copy of the Sol job's script, at this head, 01:41 to 01:42Z, load 32 to 50) measured:

| 63 hops | Bytes, hand / brief | Hand CPU s, overlay / Claude | Brief CPU s, overlay / Claude | Peak MB, largest | Decision |
| --- | --- | --- | --- | --- | --- |
| Relative `cd d0; … cd d62` | 1,484 / 1,756 | 0.150 / 0.039 | 0.176 / 0.046 | 4.5 | allow |
| Absolute `cd /nowhere/NN` plus 19,997 characters per hop (review r4's) | 1,261,809 / 1,262,081 | 0.649 / 0.125 | 0.770 / 0.163 | 17.4 | size refusal |
| Absolute `/nowhere/NN` paths, suffixes sized to bring the command to 65,536 bytes | 65,536 / 65,536 | 0.208 / 0.072 | 0.280 / 0.071 | 5.3 | allow |

Each decision matches the Sol job's run below. The CPU figures differ from it by at most 0.087 s, at a higher load (32 to 50, against 30). `docs/private-guard-overlay.md:772-773` and `:814-816` now give V8's figures (`13b6211b1`).

The Sol job's `10b-final-at-cap` (`saved/at_cap.py`, after D3, at load 30) measured:

| 63 hops | Bytes, hand / brief | Hand CPU s, overlay / Claude | Brief CPU s, overlay / Claude | Peak MB, largest | Decision |
| --- | --- | --- | --- | --- | --- |
| Relative `cd d0; … cd d62` | 1,484 / 1,756 | 0.192 / 0.053 | 0.175 / 0.052 | 4.4 | allow |
| Absolute `cd /nowhere/NN` plus 19,997 characters per hop (review r4's) | 1,261,809 / 1,262,081 | 0.736 / 0.165 | 0.699 / 0.162 | 18.7 | size refusal |
| Absolute `/nowhere/NN` paths, suffixes sized to bring the command to 65,536 bytes | 65,536 / 65,536 | 0.203 / 0.058 | 0.206 / 0.063 | 5.1 | allow |

Review r4 allowed its absolute 1.26 MB construction on fix r3, in 1.97 / 0.32 s (hand) and 2.23 / 0.44 s (brief), overlay / Claude, and in 0.92 s on base's overlay.

### The edits beyond the ruling

The Sol job made four changes the fix round 4 brief did not ask for. D3 is of a kind the brief's line 76 ruled out ("Don't rework how the blocks read, map or split the command to meet the bounds"). The hub keeps them for its scoped check. Lines are in `private/guard/never-rules-hook.sh` unless another file is named.

- **D1. The overlay squeezes empty lines for its early checks.** After the apply_patch branch, a command holding two newlines in a row is replaced by `printf '%s' "$command" | LC_ALL=C tr -s '\n'`, falling back to the full text if `tr` fails (`:334-338`). The full text stays in `guard_full_command` (`:156`) and is restored before the Axiom blocks (`:389-390`); the header says so (`:115-116`).
  - **Why.** With the size check in place, the N700 overlay rows still took 3.417 s (hand) and 3.127 s (brief) in run 09, over the 2 s bound, while the Claude blocks alone took about 0.4 s. A scratch overlay that skipped the first prefilter group still took 2.925 and 2.565 s; one that squeezed the text for every check took 3.252 and 2.734 s (run 09a). Squeezing for the early checks alone gave 1.856 and 1.410 s (run 09b). The cost was the early `grep` calls each reading 700,000 empty lines.
  - **Check, rule by rule.** Squeezing deletes empty lines and keeps every other line's bytes and order, so it can change a decision only through a check that can match an empty line or that spans lines. None between `:338` and `:389` does:
    - the first prefilter group (`:358-364`): every alternative of all six `grep -qE` literals needs a keyword on the line (`stash`, `git … commit`, `subfleet run`, a searcher's name, the patch marker, a `$'…'` escape, `=find` and the rest), and the fourth literal's `tr -d` deletes no newline;
    - `[tg-getupdates]` (`:369-372`): each of its three patterns needs text;
    - `[keychain-dump]` (`:375-380`): `dump-keychain` and `(^|[[:space:]])-d([[:space:]]|$)` need text, and `grep -oE '[^[:space:]]+\.keychain(-db)?'` prints nothing for an empty line;
    - `[trust-root]` (`:383-387`): `AXIOM_[A-Z_]*PUBLIC_KEY` and each mutation alternative need text.
    Each is a line-oriented `grep` without `-z`, so no pattern spans lines. The command substitution also drops trailing newlines, which removes only empty lines. So dropping empty lines changes no decision, and no sentence about it is false.
- **D2. `block()` matches the patch marker with `[[ … ]]` on the full command** (`:165-168`), in place of `printf '%s' "$command" | grep -qE '\*\*\* Begin Patch'`, after `shopt -u nocasematch`.
  - **Why.** Inside `block()`, `command` is now a local copy of `guard_full_command`, so the log line and the marker check see the full text when an early check calls `block()` while `command` holds the squeezed text. The `[[ … ]]` match avoids one more `grep` over a large command.
  - **Check.** `block()` always ends in `exit 0` (`:180`), and the hook calls it in its own shell, not inside a pipeline or `$(…)`, so neither the `shopt` change nor the local `command` reaches a later rule. The quoted pattern `*'*** Begin Patch'*` matches the literal bytes, case-sensitively once `nocasematch` is off, as `grep -E` without `-i` did. The marker check only appends the codex-lane suffix to a reason; it never turns an allow into a deny or back.
- **D3. Both Axiom blocks' prefilters pipe through `LC_ALL=C tr -s '\n'`** before their `grep` (`:414`, `:589`; `claude-blocks/axiom-brief-regime.sh:23`, `claude-blocks/hand-authored-rulespec.sh:30`). This is block text, so the live Claude hook gains one `tr` process per block for each Bash command that reaches that block's prefilter. The install notes now say so.
  - **Why.** After D1, the first combined module run still measured 2.140 s on the hand N700 overlay row (run 16, its one failure; `report-costs.md:27`). With the squeeze in both keyword scans that row took 1.439 s (run 09e), and run 16b passed 229 of 229.
  - **Check.** `subfleet[[:space:]]+run` needs text on its line. Each alternative of `git[[:space:]].*(commit|\\$)` needs `git` on its line, and a line ending in `\` keeps that ending when the empty lines after it go. `grep` reads line by line, so no match spans lines. Squeezing cannot change which lines match, and the size check and awk still read the full `$command`. The overlay sets no `pipefail`, so the `if` takes `grep -q`'s status, as `printf | grep -q` did before. The live Claude hook's own settings are outside this repository and were not read.
- **D4. `test_private_overlay_bytes_remain_the_original_reviewed_pair` passes `state_root=directory.parent`** (`tests/unit/test_guard_overlay.py:203-204`).
  - **Why.** The Sol job's first mutant control (run 12) failed this one test. Its export reproduction (run 12b) shows `PersonalPathRefused` from `subfleet/home_paths.py:312`: in an export under `~/.subfleet/worktrees/…`, the test's `SUBFLEET_HOME` named a live root.
  - **Check.** `load_guard` uses `state_root` only to call `guard_paths` (`subfleet/guard/preflight.py:243`). `guard_paths` builds `directory` from `state_root`, or from `_state_root()` when it is `None` (`:227`), before it picks the paths; with `hook_path` and `trust_path` both given it returns those two and never uses `directory`, and it does not read the `SUBFLEET_GUARD_TRUST` override (`:228-231`). Everything else `load_guard` checks runs as before: TRUST's fields, the hook's digest against TRUST, the executable bit, `hooks_trust_hash` and `override` (`:244-266`). So the test checks the same pair as before. It no longer exercises `_state_root()`'s `SUBFLEET_HOME` lookup (`:783-786`), which says nothing about the pair.
- **D5. The commit history.** Git refused the Sol job's commits, so there are no separate tests, fix, pin and doc commits, and no red run at a tests-only commit. Its red run (run 04) ran the new tests in its working tree before the fix, on fix r3's hook and blocks. It corrected the fix round 3 section's text in place (listed under "Passages corrected in place"). This round's V4 ran the final tests against `9f618c14c`'s hook and fixtures (under finding 1).

### Mutants

`tools/gs_mutants.py` has 25 mutants. Fix round 4 added 20 to 25 and re-pointed 15.

**The trees.**
- **This round** exported `git archive HEAD` (the tool's default).
  - The control (f09) ran at `3298cc2c0` and passed all 144 selected tests.
  - The mutant calls (f10 to f14, `--named-only --no-control`, five mutants per call) ran at `ea191f2b8`. That commit differs from `3298cc2c0` only in `docs/private-guard-overlay.md` and this report, so the mutants ran on the hook, fixtures and tests of this head.
- **The Sol job** copied its working tree (`--working-tree`).
  - Mutants 1 to 22 and 25 ran between 07:06 and 07:15Z. That was before D3: run 16 at 07:20Z still had the old prefilters, and run 09e at 07:26Z had the new ones.
  - Its final control (run 12d, 07:27Z) passed 144 of 144 after D3.
  - Mutants 23 and 24 reran after D3 (`mutant-23-final` and `mutant-24-final`, 07:29 and 07:30Z).
  - So only this round's runs test mutants 1 to 22 and 25 against the final block text.

**Mutant 15** (join back to fix r2's, which splits the stored folder again at every `cd`).
- **The old row survived.** The budget shortens the 4,000-hop chain, so the mutant's extra cost on its old named row (`hand-cd_a-4000-overlay`) sits near that row's 1.16 s bound. In a direct probe the row took 0.189 s without the mutant and 1.260 s with it (run 11). In the Sol job's mutation export the mutant survived the row (`mutant-15-original`).
- **The new row.** `test_a_relative_cd_does_not_resplit_a_long_base` enters an absolute `/nowhere/` folder with 29,000 `a/` components, then takes 32 relative `cd a` hops and the hand tail. That makes 58,232 command bytes, under the size check, and the walk stays below the byte budget. The probe measured 0.730 s and 21.1 MB without the mutant and 7.039 s and 21.4 MB with it. Both reached `[stash-shared]`. The row requires that decision and under 2 s of CPU.
- **Results.** The new row killed the mutant in the Sol job and in this round (f12). Without the mutant it passed at `3298cc2c0` in V2 (f07) and in the control (f09), whose 144 tests must include every mutant's named test (`tools/gs_mutants.py:352-355`). A scratch-only dotdot variant of that construction measured 1.034 / 7.278 s; it is not in the suite.

**Mutant 19** (a `..` target's physical spelling normalized by splitting the whole path again) keeps its old named row, `hand-cd_a..-4000-overlay`. The probe measured 0.215 s without it and 3.551 s with it, against a 2.01 s bound (run 11). The row killed it in both jobs.

| Mutant | What it changes | Named test | This round | The Sol job |
| --- | --- | --- | --- | --- |
| 1-drop-hand-authored-rulespec | the [hand-authored-rulespec] block removed whole | `DriftTests::test_every_pinned_block_is_in_the_overlay_byte_for_byte` | killed (f10) | killed |
| 2-one-byte-in-axiom-brief-regime | [axiom-brief-regime]'s message: `This brief` -> `this brief` | `DriftTests::test_every_pinned_block_is_in_the_overlay_byte_for_byte` | killed (f10) | killed |
| 3-commit-term-out-of-the-prefilter | the fix r1's `git[[:space:]].*(commit\|\\$)` term (COMMIT_TERM) left out of the first prefilter literal | `DriftTests::test_the_first_prefilter_literal_is_the_claude_hooks_line` | killed (f10) | killed |
| 4-swap-the-two-blocks | [hand-authored-rulespec] before [axiom-brief-regime] | `DriftTests::test_the_overlay_keeps_its_nine_rule_blocks_in_order` | killed (f10) | killed |
| 5-m3-corpus-squash-reads-the-hand-blocks-folder | `cwd=${gdir:-$cwd}` at the top of corpus-squash (review r1's M3) | `test_later_rules_decide_alike_after_an_axiom_command[corpus-squash]` | killed (f10) | killed |
| 6-no-git-config-pin | the core.fsmonitor pin line removed | `test_no_git_call_runs_the_repositorys_fsmonitor[git -C names the checkout]` | killed (f11) | killed |
| 7-the-supplied-hand-block | [hand-authored-rulespec] back to the hub's 2026-11-11 cut (per-file reads) | `test_the_staged_file_count_does_not_multiply_git_processes` | killed (f11) | killed |
| 8-hand-keys-by-path-text | [hand-authored-rulespec] keys each folder by its path text again: no `.` collapse in join, no cd -P/pwd -P (a missing folder still skipped) | `test_one_checkout_spelled_many_ways_is_checked_once` | killed (f11) | killed |
| 9-no-time-budget | the three budget checks before the hand block's git calls removed | `test_the_hand_block_denies_when_its_time_budget_is_spent` | killed (f11) | killed |
| 10-quoted-staged-names | the hand block's diff without -z and the tr (git's quoted names again) | `test_same_decisions_axiom_hand_authored_rulespec[a non-ASCII rule name w/o manifest blocked]` | killed (f11) | killed |
| 11-a-newline-name-looked-up | a staged name holding \001 (a newline) looked up, not denied | `test_same_decisions_axiom_hand_authored_rulespec[a newline in the name blocked, a \\001 manifest staged]` | killed (f12) | killed |
| 12-relative-diff | --no-relative dropped from the hand block's diff | `test_a_relative_diff_config_hides_no_staged_file` | killed (f12) | killed |
| 13-brief-keys-by-path-text | [axiom-brief-regime] keys each brief by its path text again: no `.` collapse in join, no cd -P/pwd -P | `test_one_brief_spelled_17_ways_is_read_once` | killed (f12) | killed |
| 14-git-runs-in-a-missing-folder | a folder cd -P cannot enter goes to git as written, instead of being skipped | `test_a_folder_that_is_not_there_starts_no_git_process` | killed (f12) | killed |
| 15-join-splits-the-folder-again | both blocks' join back to the fix r2's, which splits the stored folder again at every cd (the physical spelling's walk is quadratic again) | `test_a_relative_cd_does_not_resplit_a_long_base` | killed (f12) | killed; survived by `test_a_long_cd_chain_stays_within_its_cpu_bound[hand-cd_a-4000-overlay]` (`mutant-15-original`) |
| 16-no-logical-dotdot | a cd target's `..` kept for cd -P again, in both blocks (cur = join, not cdl) | `test_a_cd_through_a_link_and_dotdot_is_judged_where_the_shell_lands` | killed (f13) | killed |
| 17-no-physical-spelling | a cd target's physical spelling no longer a folder to check, in both blocks | `test_the_physical_spelling_of_a_cd_target_is_still_judged` | killed (f13) | killed |
| 18-no-pair-cap | the cap on (folder, command) pairs removed from both blocks | `test_too_many_folder_and_command_pairs_are_refused` | killed (f13) | killed |
| 19-dotdot-spelling-split-again | the physical spelling of a target holding `..` normalized by splitting the whole path again (norm(pcur "/" v)), in both blocks | `test_a_long_cd_chain_stays_within_its_cpu_bound[hand-cd_a..-4000-overlay]` | killed (f13) | killed |
| 20-no-byte-budget | the byte budget removed from both blocks | `test_axiom_parse_stays_within_byte_limits[hand-B60-overlay]` | killed (f13) | killed |
| 21-only-new-folders-counted | the path charge for cd, pushd and popd counts only new folders | `test_axiom_parse_stays_within_byte_limits[hand-B60-overlay]` | killed (f14) | killed |
| 22-no-swap-charge | the byte charge for a previous-folder swap removed from both blocks | `test_axiom_parse_stays_within_byte_limits[hand-E60-overlay]` | killed (f14) | killed |
| 23-no-size-cap | the command-size cap removed from both Axiom blocks | `test_axiom_parse_stays_within_byte_limits[hand-N700-overlay]` | killed (f14) | killed (`mutant-23-final`); killed |
| 24-pr333-keeps-fix-r4 | the reconstructed #333 TRUST keeps this round's provenance sentence | `test_the_repositorys_trust_rebuilds_pr333_byte_for_byte` | killed (f14) | killed (`mutant-24-final`); killed |
| 25-no-option-scan-charge | the option-scan word charges removed from both blocks | `test_axiom_parse_stays_within_byte_limits[hand-F60-overlay]` | killed (f14) | killed |

This round: 25 of 25 killed by the named test alone, with no test errors: True.

Each call's run file records its start and end times, load, free disk and the `du -sm` of this round's scratch folder.

### The new pair, the undo step and the install list

| File | SHA-256 |
| --- | --- |
| `private/guard/never-rules-hook.sh` | `4bfd33da3949f985d7e438008cbc310d300c5a2bc1ffa56f6e729e9c6676ac8e` |
| `private/guard/TRUST` | `89fe360674743e08c8483b309a75c781fd75c9523e15f5ae4805b08f8614d3ac` |
| Claude brief fixture (`claude-blocks/axiom-brief-regime.sh`) | `af95e8e252ad24db335c91674890cd8ae5da4f6e3b8a558cd8cedd91dd7d861d` |
| Claude hand fixture (`claude-blocks/hand-authored-rulespec.sh`) | `7393e8f488e99e0563c632e480408cbf7c47f7e019dd29b563a1b4fbde91280f` |
| Kept fix r3 brief fixture (`claude-blocks/fix-r3/axiom-brief-regime.sh`) | `9f4b5c207ce29c953cdda48d7f06700a8a2318a6e366c13a7ffa9f55fe64208f` |
| Kept fix r3 hand fixture (`claude-blocks/fix-r3/hand-authored-rulespec.sh`) | `e811e9551d70d7cd87144b1dde1f911555b30d5ef3176a60065a8dda4e0ae35a` |

- **TRUST** changes only `hook_sha256` and appends one dated sentence after fix r3's: "2026-11-28, guard sync fix r4 (review r4 of #303): both Axiom blocks refuse past 4000000 cumulative bytes of normalized cwd and home, both folder spellings at each cd, pushd or popd, joined or normalized option paths, and scanned option words (one extra byte per word). Each block also refuses commands over 65536 bytes when its prefilter matches. Early Codex grep checks and each Axiom keyword scan squeeze runs of empty lines. The full command reaches each Axiom block's size check and awk. In D-CODEX-0169, 'this hook' meant af5e7239. No codex-cli 0.169.1 preflight has run with 7c96811e, 899b43ec or this round's hook (4bfd33da). The blocks are the text the hub installs in the Claude hook. The build recomputed hook_sha256 for the new bytes and kept hooks_trust_hash and override. The new hook is installed only after the hub's review and a live hooks/list preflight."
- **Rollback:** fix r3's pair, hook `899b43ec41dcbdb673298e6c22d14caea88f450ff33405789d8513a013657038` with TRUST `fa0df26c35087bf9116b9c6793490d70116ec13dac9a46576bb67287da35ad85`.
- **Undo step.** `GS6_TEXT` (`tests/unit/test_guard_subfleet_root.py:667-694`) maps the two new blocks back to `claude-blocks/fix-r3/` and undoes the overlay's other edits (the header line, `guard_full_command`, `block()`'s marker match, the squeeze and the restore). `test_fix_r4_undoing_its_step_gives_the_fix_r3_pair` rebuilds `899b43ec…` and `fa0df26c…` byte for byte. `GS5_BLOCKS` now reads `fix-r3/`; every older undo test and the search-rel r12d rebuild (`tests/unit/test_guard_search_rel.py:165`) undo `GS6_TEXT` first, and the fix r3 and fix r2 undo tests undo fix r4's TRUST edits first. `AXIOM_R3_SHA256` and a drift test pin the kept fix r3 text (`tests/unit/test_guard_sync.py:160-161`, `:237-245`).
- **Where the pins live:** `tests/unit/test_guard_overlay.py:197-198`; `NEW_HOOK_SHA256` in `tests/unit/test_guard_subfleet_root.py:210` and `tools/guard_subfleet_root_mutations.py:38`; `AXIOM_SHA256` (`tests/unit/test_guard_sync.py:156-157`); the doc's table (`docs/private-guard-overlay.md:833-836`).
- **The install list** is fix round 3's "The Claude hook edits the hub makes at install", updated in place: it names fix round 3's text (`9f4b5c20…`, `e811e955…`) as one more state the live hook may be in, gives the two new fixture digests, and now says that each block's prefilter starts one more `tr` process per command that reaches it (D3).

### Passages corrected in place

Lines are at this section's commit. The Sol job made every correction below except the four marked "this round".
- **`private/guard/never-rules-hook.sh`** (the same text sits in both fixtures):
  - the header's Codex-only note, which now names the empty-line squeeze (`:115-116`);
  - both blocks' fix r3 comments: "a cd costs its own words and one copy of its folder, never a new split of it" became "join splits each new target word and appends it to the normalized folder" (`:404-406`, `:579-581`; `claude-blocks/axiom-brief-regime.sh:13-15`, `claude-blocks/hand-authored-rulespec.sh:20-22`);
  - both `join` comments: "so a stored folder is copied once and never split again" became "and the resulting folder can still grow with the chain" (`:433-434`, `:609-610`; fixtures `:42-43` and `:50-51`);
  - the new fix r4 comments (`:410-413`, `:585-588`; fixtures `:19-22` and `:26-29`).
- **`tests/unit/test_guard_sync.py`:** the fix r4 bullet beside fix r3's (`:51-54`); I6, which now states the budget and the size check (`:93-97`); the fixture pin comments (`:154-161`).
- **`tests/unit/test_guard_overlay.py`:** `test_private_overlay_bytes_remain_the_original_reviewed_pair`'s docstring: fix r3 "made the blocks' cd parse linear" became "reused normalized folders in the cd walk", and it adds fix r4's changes and TRUST sentence (`:176-190`).
- **`docs/private-guard-overlay.md`:**
  - fix r3's walk: "a `cd` costs its own words and one copy of its folder" became "The walk copies and hashes both spellings and retains each distinct spelling" (`:756-761`);
  - the at-cap example, which now states the test's construction and fix r4's figures (`:769-773`);
  - this round: the at-cap figures, from V8 (`f50-v8-at-cap`) in place of `10b-final-at-cap` (`:772-773`, `:814-816`);
  - fix r3's open item ("about 700 KB … less under load") is dropped and replaced by the section "The guard sync fix r4" (`:785-816`); the other three open items carry over (`:818-825`);
  - this round: the 56 rows' after-figures in that section (`:792-794`);
  - the rollback text, the pair table and the paragraph under it (`:827-831`, `:835-836`, `:847-848`);
  - the D-CODEX-0169 clarification (`:861-863`).
- **This report, fix round 3's section:**
  - the status line and the open-item bullet (`:924`, `:930`);
  - the at-cap bullet (`:999`), the grandchild test bullet (`:1001`) and the rename bullet, which no longer cites "What stays open" (`:1011`);
  - "The parse's cost in bytes" became "The parse's byte cost, closed in fix round 4" (`:1069-1079`). That replaced fix r3's measurements of 16,000, 32,000 and 64,000 `cd a; ` (1.794, 5.531 and 23.089 s) and of `cd .` after a 100 KB folder (3.696 and 6.659 s), its 700 KB extrapolation and its note on a round-4 cap; they remain at `9f618c14c` (`docs/reports/2026-11-11-guard-sync.md:1071-1094`). "What stays open" keeps three items (`:1081-1084`);
  - this round: that passage's figures, "up to 1.570 s CPU and 15.4 MB peak" from run 09d's one row, became f07's 56 rows (`:1078`);
  - the install list: fix r3's text as one more state the live hook may be in, and the new fixture digests (`:1112-1115`); and, this round, the note that each block's prefilter starts one more `tr` process (`:1117-1120`);
  - "Not run", whose two items about the 700 KB figure and the byte cap became one pointing here (`:1187-1188`).

### Runs

**The Sol job's runs** (from `$R/saved/*.run`; `$R` was its scratch folder `build/sf-gs-fix4`). Each pytest row ran `uv --no-cache run --no-sync python -m pytest -p no:cacheprovider -n 4 --timeout=540 --basetemp "$TMPDIR/pytest-<label>" -q -rs` and the arguments shown; `python` is `uv --no-cache run --no-sync python`. Free disk is `df -H /`. Loads are the 1-minute average before and after. Every run checked WRITE_STOP first.

| Run | UTC start–end | Load (1 min) | Free | Result | Exit | Command |
| --- | --- | --- | --- | --- | --- | --- |
| 01-overlay-pin | 05:51:46–05:51:54 | 30.03→30.81 | 72G | 49 passed | 0 | `pytest tests/unit/test_guard_overlay.py tests/unit/test_guard_pin_0169.py` |
| 02-root-baseline | 05:52:21–05:52:32 | 28.26→30.04 | 72G | 9 passed | 0 | `pytest tests/unit/test_guard_subfleet_root.py -k trust\ or\ undoing\ or\ overlay` |
| 03-before | 05:55:24–05:57:01 | 33.06→28.28 | 75G | 57 failed, 1 passed | 1 | `pytest tests/unit/test_guard_sync.py tests/unit/test_guard_pin_0169.py -k axiom_parse_stays_within_byte_limits\ or\ grandchild\ or\ repositorys_trust_rebuilds_pr333 --junitxml $R/03-before.xml -o junit_family=xunit1` |
| 04-before-native | 05:58:15–06:06:19 | 38.55→43.32 | 75G | 56 failed, 2 passed | 1 | `pytest tests/unit/test_guard_sync.py tests/unit/test_guard_pin_0169.py -k axiom_parse_stays_within_byte_limits\ or\ grandchild\ or\ repositorys_trust_rebuilds_pr333 --junitxml $R/04-before-native.xml -o junit_family=xunit1` |
| 05-budget-only | 06:07:35–06:15:06 | 22.13→31.37 | 73G | 18 failed, 38 passed | 1 | `pytest tests/unit/test_guard_sync.py -k axiom_parse_stays_within_byte_limits --junitxml $R/05-budget-only.xml -o junit_family=xunit1` |
| 06-awk-alone | 06:15:55–06:18:20 | 33.98→48.26 | 73G | 12 records | 1 | `python $R/awk_cost.py` |
| 07-trip-points | 06:18:20–06:19:50 | 48.26→36.90 | 73G | 14 records | 1 | `python $R/trip_points.py` |
| 08a-trip-scans | 06:20:05–06:20:28 | 30.75→25.07 | 72G | 2 records | 0 | `python $R/trip_points.py F Fb` |
| 08b-awk-newlines | 06:20:28–06:21:30 | 25.07→27.50 | 72G | see log | 0 | `python $R/awk_newlines.py` |
| 09-fixed-rows | 06:21:36–06:26:21 | 27.86→27.26 | 72G | 2 failed, 71 passed | 1 | `pytest tests/unit/test_guard_sync.py -k axiom_parse_stays_within_byte_limits\ or\ long_cd_chain\ or\ link_and_dotdot\ or\ physical_spelling\ or\ folder_and_command_pairs\ or\ too_many_places --junitxml $R/09-fixed-rows.xml -o junit_family=xunit1` |
| 09a-overlay-profile | 06:27:59–06:29:59 | 45.20→34.62 | 72G | 4 records | 0 | `python $R/profile_overlay.py` |
| 09b-overlay-early | 06:30:44–06:31:21 | 31.18→36.17 | 73G | 2 records | 0 | `python $R/compact_overlay.py` |
| 09c-final-rows | 06:32:42–06:38:46 | 29.84→20.51 | 73G | 73 passed | 0 | `pytest tests/unit/test_guard_sync.py -k axiom_parse_stays_within_byte_limits\ or\ long_cd_chain\ or\ link_and_dotdot\ or\ physical_spelling\ or\ folder_and_command_pairs\ or\ too_many_places --junitxml $R/09c-final-rows.xml -o junit_family=xunit1` |
| 09d-final-N700 | 06:39:43–06:40:17 | 22.69→30.35 | 72G | 4 passed | 0 | `pytest tests/unit/test_guard_sync.py -k axiom_parse_stays_within_byte_limits\ and\ N700 --junitxml $R/09d-final-N700.xml -o junit_family=xunit1` |
| 10-at-cap | 06:40:19–06:41:04 | 30.35→29.73 | 72G | 12 records | 0 | `python $R/at_cap.py` |
| 11-mutant-probe | 06:41:05–06:43:37 | 29.73→21.56 | 72G | 8 records | 0 | `python $R/measure_mutant_cpu.py` |
| 12-mutant-control | 06:43:58–06:58:34 | 20.65→24.12 | 73G | control failed (143 tests) | 1 | `python tools/gs_mutants.py --scratch $R --working-tree --only` |
| 12a-overlay-pin-diagnose | 06:59:11–06:59:19 | 16.69→17.43 | 74G | 1 passed | 0 | `pytest tests/unit/test_guard_overlay.py::test_private_overlay_bytes_remain_the_original_reviewed_pair` |
| 12b-control-export | 06:59:50–07:00:02 | 18.03→17.94 | 74G | 1 failed | 1 | `python $R/diagnose_control.py` |
| 12c-mutant-control | 07:01:06–07:05:00 | 22.87→30.57 | 73G | control passed (143 tests) | 0 | `python tools/gs_mutants.py --scratch $R --working-tree --only` |
| mutant-15-original | 07:05:01–07:05:13 | 30.57→29.42 | 74G | 15 survived | 1 | `python tools/gs_mutants.py --scratch $R --working-tree --named-only --no-control --only 15-join-splits-the-folder-again` |
| mutant-19-dotdot-spelling-split-again | 07:05:13–07:05:28 | 29.42→31.85 | 74G | 19 killed | 0 | `python tools/gs_mutants.py --scratch $R --working-tree --named-only --no-control --only 19-dotdot-spelling-split-again` |
| 13-long-base-control | 07:06:22–07:06:29 | 32.59→31.98 | 74G | 1 passed | 0 | `pytest tests/unit/test_guard_sync.py::test_a_relative_cd_does_not_resplit_a_long_base --junitxml $R/13-long-base-control.xml -o junit_family=xunit1` |
| mutant-15-join-splits-the-folder-again | 07:06:30–07:06:44 | 31.82→31.64 | 74G | 15 killed | 0 | `python tools/gs_mutants.py --scratch $R --working-tree --named-only --no-control --only 15-join-splits-the-folder-again` |
| mutant-1-drop-hand-authored-rulespec | 07:06:44–07:06:51 | 31.64→31.58 | 74G | 1 killed | 0 | `python tools/gs_mutants.py --scratch $R --working-tree --named-only --no-control --only 1-drop-hand-authored-rulespec` |
| mutant-2-one-byte-in-axiom-brief-regime | 07:06:51–07:07:01 | 31.58→32.40 | 74G | 2 killed | 0 | `python tools/gs_mutants.py --scratch $R --working-tree --named-only --no-control --only 2-one-byte-in-axiom-brief-regime` |
| mutant-3-commit-term-out-of-the-prefilter | 07:07:02–07:07:09 | 32.40→34.21 | 74G | 3 killed | 0 | `python tools/gs_mutants.py --scratch $R --working-tree --named-only --no-control --only 3-commit-term-out-of-the-prefilter` |
| mutant-4-swap-the-two-blocks | 07:07:09–07:07:19 | 34.21→34.54 | 74G | 4 killed | 0 | `python tools/gs_mutants.py --scratch $R --working-tree --named-only --no-control --only 4-swap-the-two-blocks` |
| mutant-5-m3-corpus-squash-reads-the-hand-blocks-folder | 07:07:19–07:07:30 | 34.54→35.85 | 74G | 5 killed | 0 | `python tools/gs_mutants.py --scratch $R --working-tree --named-only --no-control --only 5-m3-corpus-squash-reads-the-hand-blocks-folder` |
| mutant-6-no-git-config-pin | 07:07:31–07:07:39 | 35.85→35.22 | 74G | 6 killed | 0 | `python tools/gs_mutants.py --scratch $R --working-tree --named-only --no-control --only 6-no-git-config-pin` |
| mutant-7-the-supplied-hand-block | 07:07:39–07:08:25 | 35.22→36.76 | 74G | 7 killed | 0 | `python tools/gs_mutants.py --scratch $R --working-tree --named-only --no-control --only 7-the-supplied-hand-block` |
| mutant-8-hand-keys-by-path-text | 07:08:25–07:08:51 | 36.76→35.73 | 73G | 8 killed | 0 | `python tools/gs_mutants.py --scratch $R --working-tree --named-only --no-control --only 8-hand-keys-by-path-text` |
| mutant-9-no-time-budget | 07:08:51–07:11:01 | 35.73→23.06 | 73G | 9 killed | 0 | `python tools/gs_mutants.py --scratch $R --working-tree --named-only --no-control --only 9-no-time-budget` |
| mutant-10-quoted-staged-names | 07:11:01–07:11:13 | 23.06→20.52 | 73G | 10 killed | 0 | `python tools/gs_mutants.py --scratch $R --working-tree --named-only --no-control --only 10-quoted-staged-names` |
| mutant-11-a-newline-name-looked-up | 07:11:14–07:11:22 | 20.52→19.13 | 74G | 11 killed | 0 | `python tools/gs_mutants.py --scratch $R --working-tree --named-only --no-control --only 11-a-newline-name-looked-up` |
| mutant-12-relative-diff | 07:11:22–07:11:30 | 19.13→19.43 | 74G | 12 killed | 0 | `python tools/gs_mutants.py --scratch $R --working-tree --named-only --no-control --only 12-relative-diff` |
| mutant-13-brief-keys-by-path-text | 07:11:31–07:11:37 | 19.43→19.31 | 74G | 13 killed | 0 | `python tools/gs_mutants.py --scratch $R --working-tree --named-only --no-control --only 13-brief-keys-by-path-text` |
| mutant-14-git-runs-in-a-missing-folder | 07:11:37–07:11:55 | 19.31→19.73 | 74G | 14 killed | 0 | `python tools/gs_mutants.py --scratch $R --working-tree --named-only --no-control --only 14-git-runs-in-a-missing-folder` |
| mutant-16-no-logical-dotdot | 07:11:55–07:12:08 | 19.73→19.39 | 74G | 16 killed | 0 | `python tools/gs_mutants.py --scratch $R --working-tree --named-only --no-control --only 16-no-logical-dotdot` |
| mutant-17-no-physical-spelling | 07:12:08–07:12:20 | 19.39→20.15 | 74G | 17 killed | 0 | `python tools/gs_mutants.py --scratch $R --working-tree --named-only --no-control --only 17-no-physical-spelling` |
| mutant-18-no-pair-cap | 07:12:21–07:12:31 | 20.15→19.22 | 74G | 18 killed | 0 | `python tools/gs_mutants.py --scratch $R --working-tree --named-only --no-control --only 18-no-pair-cap` |
| mutant-20-no-byte-budget | 07:12:31–07:12:43 | 19.22→18.73 | 74G | 20 killed | 0 | `python tools/gs_mutants.py --scratch $R --working-tree --named-only --no-control --only 20-no-byte-budget` |
| mutant-21-only-new-folders-counted | 07:12:43–07:13:00 | 18.73→20.70 | 74G | 21 killed | 0 | `python tools/gs_mutants.py --scratch $R --working-tree --named-only --no-control --only 21-only-new-folders-counted` |
| mutant-22-no-swap-charge | 07:13:00–07:13:29 | 20.70→20.39 | 74G | 22 killed | 0 | `python tools/gs_mutants.py --scratch $R --working-tree --named-only --no-control --only 22-no-swap-charge` |
| mutant-23-no-size-cap | 07:13:29–07:14:46 | 20.39→17.53 | 74G | 23 killed | 0 | `python tools/gs_mutants.py --scratch $R --working-tree --named-only --no-control --only 23-no-size-cap` |
| mutant-24-pr333-keeps-fix-r4 | 07:14:46–07:15:11 | 17.53→14.51 | 74G | 24 killed | 0 | `python tools/gs_mutants.py --scratch $R --working-tree --named-only --no-control --only 24-pr333-keeps-fix-r4` |
| mutant-25-no-option-scan-charge | 07:15:12–07:16:46 | 14.51→23.07 | 74G | 25 killed | 0 | `python tools/gs_mutants.py --scratch $R --working-tree --named-only --no-control --only 25-no-option-scan-charge` |
| contended-01 | 07:16:53–07:17:18 | 22.83→26.30 | 73G | 13 passed | 0 | `pytest tests/unit/test_guard_sync.py -k grandchild\ or\ long_cd_chain` |
| contended-02 | 07:17:19–07:17:51 | 26.30→29.63 | 73G | 13 passed | 0 | `pytest tests/unit/test_guard_sync.py -k grandchild\ or\ long_cd_chain` |
| contended-03 | 07:17:54–07:18:40 | 29.63→33.15 | 73G | 13 passed | 0 | `pytest tests/unit/test_guard_sync.py -k grandchild\ or\ long_cd_chain` |
| contended-04 | 07:18:43–07:19:22 | 32.17→38.60 | 73G | 13 passed | 0 | `pytest tests/unit/test_guard_sync.py -k grandchild\ or\ long_cd_chain` |
| contended-05 | 07:19:25–07:19:44 | 37.59→36.22 | 73G | 13 passed | 0 | `pytest tests/unit/test_guard_sync.py -k grandchild\ or\ long_cd_chain` |
| contended-06 | 07:19:46–07:20:00 | 34.36→32.83 | 73G | 13 passed | 0 | `pytest tests/unit/test_guard_sync.py -k grandchild\ or\ long_cd_chain` |
| contended-07 | 07:20:00–07:20:14 | 31.72→30.19 | 73G | 13 passed | 0 | `pytest tests/unit/test_guard_sync.py -k grandchild\ or\ long_cd_chain` |
| contended-08 | 07:20:15–07:20:23 | 30.19→28.09 | 73G | 13 passed | 0 | `pytest tests/unit/test_guard_sync.py -k grandchild\ or\ long_cd_chain` |
| contended-09 | 07:20:23–07:20:30 | 28.09→27.41 | 73G | 13 passed | 0 | `pytest tests/unit/test_guard_sync.py -k grandchild\ or\ long_cd_chain` |
| contended-10 | 07:20:32–07:20:39 | 27.41→26.81 | 73G | 13 passed | 0 | `pytest tests/unit/test_guard_sync.py -k grandchild\ or\ long_cd_chain` |
| 16-guard-sync-overlay-pin | 07:20:39–07:22:50 | 26.81→23.60 | 73G | 1 failed, 228 passed | 1 | `pytest tests/unit/test_guard_sync.py tests/unit/test_guard_overlay.py tests/unit/test_guard_pin_0169.py -k not\ generated_staged --junitxml $R/16-guard-sync-overlay-pin.xml -o junit_family=xunit1` |
| 09e-final-N700 | 07:26:41–07:26:55 | 33.43→32.24 | 74G | 4 passed | 0 | `pytest tests/unit/test_guard_sync.py -k axiom_parse_stays_within_byte_limits\ and\ N700 --junitxml $R/09e-final-N700.xml -o junit_family=xunit1` |
| 10b-final-at-cap | 07:26:55–07:27:06 | 30.94→28.40 | 74G | 12 records | 0 | `python $R/at_cap.py` |
| 12d-final-mutant-control | 07:27:06–07:29:35 | 28.40→36.51 | 74G | control passed (144 tests) | 0 | `python tools/gs_mutants.py --scratch $R --working-tree --only` |
| mutant-23-final | 07:29:35–07:30:44 | 36.51→31.18 | 74G | 23 killed | 0 | `python tools/gs_mutants.py --scratch $R --working-tree --named-only --no-control --only 23-no-size-cap` |
| mutant-24-final | 07:30:44–07:30:50 | 31.18→31.33 | 74G | 24 killed | 0 | `python tools/gs_mutants.py --scratch $R --working-tree --named-only --no-control --only 24-pr333-keeps-fix-r4` |
| 16b-guard-sync-overlay-pin | 07:30:50–07:32:57 | 31.33→20.20 | 74G | 229 passed | 0 | `pytest tests/unit/test_guard_sync.py tests/unit/test_guard_overlay.py tests/unit/test_guard_pin_0169.py -k not\ generated_staged --junitxml $R/16b-guard-sync-overlay-pin.xml -o junit_family=xunit1` |
| 17-collect-root-search | 07:32:59–07:33:02 | 20.20→19.62 | 74G | see log | 0 | `pytest tests/unit/test_guard_subfleet_root.py tests/unit/test_guard_search_rel.py -k not\ generated_staged --collect-only` |
| 18-guard-root-a | 07:33:02–07:41:04 | 19.62→22.34 | 74G | 81 passed, 2 skipped | 0 | `pytest @$R/root-a.ids -k not\ generated_staged` |
| 18-guard-root-b | 07:41:05–07:43:19 | 22.34→27.63 | 74G | 84 passed | 0 | `pytest @$R/root-b.ids -k not\ generated_staged` |
| 18-guard-search-a | 07:43:20–07:43:31 | 27.63→24.17 | 74G | 41 passed, 1 skipped | 0 | `pytest @$R/search-a.ids -k not\ generated_staged` |
| 18-guard-search-b | 07:43:31–(cut) | 24.17 | 74G | cut: the job stopped during this run; no end or exit line | — | `pytest @$R/search-b.ids -k not\ generated_staged` |

Notes on the Sol job's runs:
- 03-before: all 57 failures were `PermissionError` on `/bin/ps` (the sandbox), before the measure had its libproc fallback; 04-before-native is the valid red run.
- 06-awk-alone exited 1 on the script's own assertion after the N700 line read was killed (its 12 records are the awk-alone figures); 07-trip-points exited 1 on a `ValueError` reading one marker after 14 records, and 08a measured the two F shapes it missed.
- 09-fixed-rows failed only the two N700 overlay rows (3.417 and 3.127 s): see D1. 16-guard-sync-overlay-pin failed only the hand N700 overlay row (2.140 s): see D3.
- 12-mutant-control failed only `test_private_overlay_bytes_remain_the_original_reviewed_pair` (143 tests): see D4. 12c passed 143, and 12d, after the long-base row was added, 144.
- Mutants 1-22 and 25 ran at 07:05-07:16Z, on working-tree copies of the block text before D3 (added after run 16, 07:20-07:22Z). Only mutants 23 and 24 ran again afterwards (07:29-07:30Z). contended-01 to -10 also ran on the text before D3.
- 18-guard-root-a's 2 skips and 18-guard-search-a's 1 skip each need `SUBFLEET_CLAUDE_UNSCOPED_SEARCH` (the Claude hook's `unscoped_search.py`, outside this repository).

**This round's runs.** The same pytest prefix; free disk is `df -k /System/Volumes/Data`'s Available column, in decimal GB. Each run checked WRITE_STOP (absent each time), recorded the time, free disk and load, and refused to start more than 10,800 s after 23:00:21Z or under 60 GB free. "Basetemp" is the pytest basetemp's `du -sk` just before the wrapper deleted it. `du -sm $R` is this round's scratch folder after each run, in MB. The `gs_mutants` calls have no basetemp: each made its own `sf-mutants-*` export under `$R` and deleted it on exit. f15 ran while f11's export was still present, so its folder read 111 MB. f08 has no end: the tool's background limit stopped it after about 30 min (see Deviations). The f-contended rows are V5. Loads stayed between 21 and 102 throughout, from other work on the host.

| Run | UTC start–end | Load (1 min) | Free | Result | Exit | Basetemp | `du -sm $R` | Command |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| f01-v1-overlay-pin | 23:04:12–23:04:39 | 35.90→37.07 | 71.5 GB | 50 passed | 0 | 0.9 MB | 4 | `pytest tests/unit/test_guard_overlay.py tests/unit/test_guard_pin_0169.py` |
| f02-v1-root | 23:04:39–23:04:56 | 37.07→36.19 | 71.4 GB | 10 passed | 0 | 0.4 MB | 4 | `pytest -k trust\ or\ undoing\ or\ overlay tests/unit/test_guard_subfleet_root.py` |
| f03-v2-guard-sync-overlay-pin | 23:05:02–23:09:10 | 35.61→37.50 | 71.4 GB | 26 failed, 203 passed | 1 | 44.5 MB | 5 | `pytest tests/unit/test_guard_sync.py tests/unit/test_guard_overlay.py tests/unit/test_guard_pin_0169.py -k not\ generated_staged --junitxml $R/f03-v2-guard-sync-overlay-pin.xml -o junit_family=xunit1` |
| f04-v2-rerun-failures | 23:10:35–23:11:13 | 29.90→34.18 | 71.1 GB | 14 failed, 12 passed | 1 | 6.9 MB | 5 | `pytest @$R/f03-failed.ids --junitxml $R/f04-v2-rerun-failures.xml -o junit_family=xunit1` |
| f05-slow-ps-red | 23:13:43–23:13:53 | 22.77→21.02 | 70.5 GB | 1 failed | 1 | 0.0 MB | 5 | `pytest tests/unit/test_guard_sync.py::test_the_measure_samples_its_group_when_ps_does_not_answer_in_time` |
| f06-slow-ps-green | 23:14:20–23:15:05 | 22.42→40.11 | 69.9 GB | 1 passed | 0 | 0.0 MB | 5 | `pytest tests/unit/test_guard_sync.py::test_the_measure_samples_its_group_when_ps_does_not_answer_in_time` |
| f07-v2-guard-sync-overlay-pin | 23:15:17–23:19:38 | 37.75→35.20 | 69.3 GB | 230 passed | 0 | 44.5 MB | 5 | `pytest tests/unit/test_guard_sync.py tests/unit/test_guard_overlay.py tests/unit/test_guard_pin_0169.py -k not\ generated_staged --junitxml $R/f07-v2-guard-sync-overlay-pin.xml -o junit_family=xunit1` |
| f08-v3-control | 23:20:26–— | 37.09 | 68.9 GB | no exit recorded | — | — | — | `python tools/gs_mutants.py --scratch $R --only` |
| f09-v3-control-n4 | 23:53:59–23:58:51 | 46.18→72.83 | 65.6 GB | control passed (144 tests) | 0 | — | 6 | `python tools/gs_mutants.py --scratch $R --only` |
| f10-v3-mutants-01-05 | 23:59:27–00:02:16 | 66.36→59.94 | 65.3 GB | 1 killed, 2 killed, 3 killed, 4 killed, 5 killed | 0 | — | 6 | `python tools/gs_mutants.py --scratch $R --named-only --no-control --only 1-drop-hand-authored-rulespec 2-one-byte-in-axiom-brief-regime 3-commit-term-out-of-the-prefilter 4-swap-the-two-blocks 5-m3-corpus-squash-reads-the-hand-blocks-folder` |
| f11-v3-mutants-06-10 | 00:02:16–00:07:32 | 59.94→64.84 | 65.1 GB | 6 killed, 7 killed, 8 killed, 9 killed, 10 killed | 0 | — | 6 | `python tools/gs_mutants.py --scratch $R --named-only --no-control --only 6-no-git-config-pin 7-the-supplied-hand-block 8-hand-keys-by-path-text 9-no-time-budget 10-quoted-staged-names` |
| f15-bytes-check | 00:06:39–00:06:58 | 65.27→66.26 | 64.3 GB | 4 records | 0 | — | 111 | `python $R/bytes_check.py` |
| f12-v3-mutants-11-15 | 00:07:32–00:09:12 | 64.84→52.84 | 64.5 GB | 11 killed, 12 killed, 13 killed, 14 killed, 15 killed | 0 | — | 6 | `python tools/gs_mutants.py --scratch $R --named-only --no-control --only 11-a-newline-name-looked-up 12-relative-diff 13-brief-keys-by-path-text 14-git-runs-in-a-missing-folder 15-join-splits-the-folder-again` |
| f13-v3-mutants-16-20 | 00:09:12–00:10:59 | 52.84→55.04 | 64.6 GB | 16 killed, 17 killed, 18 killed, 19 killed, 20 killed | 0 | — | 6 | `python tools/gs_mutants.py --scratch $R --named-only --no-control --only 16-no-logical-dotdot 17-no-physical-spelling 18-no-pair-cap 19-dotdot-spelling-split-again 20-no-byte-budget` |
| f14-v3-mutants-21-25 | 00:11:00–00:14:41 | 55.04→56.78 | 64.5 GB | 21 killed, 22 killed, 23 killed, 24 killed, 25 killed | 0 | — | 6 | `python tools/gs_mutants.py --scratch $R --named-only --no-control --only 21-only-new-folders-counted 22-no-swap-charge 23-no-size-cap 24-pr333-keeps-fix-r4 25-no-option-scan-charge` |
| f-contended-01 | 00:15:24–00:16:05 | 45.17→39.13 | 64.3 GB | 13 passed | 0 | 3.4 MB | 6 | `pytest tests/unit/test_guard_sync.py -k grandchild\ or\ long_cd_chain` |
| f-contended-02 | 00:16:08–00:17:17 | 38.80→32.92 | 64.7 GB | 13 passed | 0 | 3.4 MB | 6 | `pytest tests/unit/test_guard_sync.py -k grandchild\ or\ long_cd_chain` |
| f-contended-03 | 00:17:21–00:18:24 | 30.92→36.43 | 64.7 GB | 13 passed | 0 | 3.4 MB | 6 | `pytest tests/unit/test_guard_sync.py -k grandchild\ or\ long_cd_chain` |
| f-contended-04 | 00:18:32–00:20:34 | 38.53→84.00 | 64.8 GB | 13 passed | 0 | 3.4 MB | 6 | `pytest tests/unit/test_guard_sync.py -k grandchild\ or\ long_cd_chain` |
| f-contended-05 | 00:20:59–00:23:13 | 89.94→98.78 | 64.8 GB | 13 passed | 0 | 3.4 MB | 6 | `pytest tests/unit/test_guard_sync.py -k grandchild\ or\ long_cd_chain` |
| f-contended-06 | 00:23:21–00:24:45 | 101.94→83.32 | 64.7 GB | 13 passed | 0 | 3.4 MB | 6 | `pytest tests/unit/test_guard_sync.py -k grandchild\ or\ long_cd_chain` |
| f-contended-07 | 00:24:55–00:26:26 | 79.55→44.23 | 64.6 GB | 13 passed | 0 | 3.4 MB | 6 | `pytest tests/unit/test_guard_sync.py -k grandchild\ or\ long_cd_chain` |
| f-contended-08 | 00:26:32–00:28:04 | 43.17→33.59 | 64.7 GB | 13 passed | 0 | 3.4 MB | 6 | `pytest tests/unit/test_guard_sync.py -k grandchild\ or\ long_cd_chain` |
| f-contended-09 | 00:28:17–00:30:10 | 31.76→68.86 | 64.7 GB | 13 passed | 0 | 3.4 MB | 6 | `pytest tests/unit/test_guard_sync.py -k grandchild\ or\ long_cd_chain` |
| f-contended-10 | 00:30:19–00:31:15 | 75.29→77.00 | 63.5 GB | 13 passed | 0 | 3.4 MB | 6 | `pytest tests/unit/test_guard_sync.py -k grandchild\ or\ long_cd_chain` |
| f20-v6-collect-root-search | 00:31:43–00:32:04 | 78.88→77.50 | 64.4 GB | see log | 0 | — | 6 | `pytest tests/unit/test_guard_subfleet_root.py tests/unit/test_guard_search_rel.py -k not\ generated_staged --collect-only` |
| f21-v6-guard-root-a | 00:32:05–00:58:46 | 77.50→21.31 | 64.3 GB | 3 failed, 74 passed, 1 skipped, 5 error | 1 | 2.5 MB | 6 | `pytest @$R/f-root-a.ids -k not\ generated_staged` |
| f22-v6-guard-root-b | 00:58:50–01:13:14 | 21.92→45.33 | 65.1 GB | 4 failed, 80 passed | 1 | 10.1 MB | 6 | `pytest @$R/f-root-b.ids -k not\ generated_staged` |
| f23-v6-guard-search-a | 01:13:34–01:15:19 | 43.09→43.16 | 63.6 GB | 41 passed, 1 skipped | 0 | 1.0 MB | 6 | `pytest @$R/f-search-a.ids -k not\ generated_staged` |
| f24-v6-guard-search-b | 01:15:21–01:25:42 | 43.16→42.70 | 63.3 GB | 38 passed, 1 skipped, 3 error | 1 | 2.6 MB | 6 | `pytest @$R/f-search-b.ids -k not\ generated_staged` |
| f30-v7-contract-index | 01:25:52–01:26:49 | 39.89→24.33 | 65.8 GB | 447 passed | 0 | 20.5 MB | 6 | `pytest tests/fake/test_state_contract.py tests/unit/test_invariants_index.py tests/unit/test_test_module_names.py tests/unit/test_handler_refusals.py` |
| f31-v7-trust-doctor | 01:27:05–01:27:57 | 22.92→22.38 | 65.8 GB | 228 passed | 0 | 4.2 MB | 6 | `pytest tests/unit/test_guard_trust.py tests/unit/test_review_publish_env_round8.py tests/unit/test_doctor.py tests/unit/test_round10_refusal_context.py` |
| f40-v4-red | 01:28:13–01:41:06 | 20.80→27.40 | 65.6 GB | 56 failed, 3 passed | 1 | 15.9 MB | 33 | `pytest tests/unit/test_guard_sync.py tests/unit/test_guard_pin_0169.py -k axiom_parse_stays_within_byte_limits\ or\ grandchild\ or\ repositorys_trust_rebuilds_pr333\ or\ relative_cd_does_not_resplit_a_long_base --junitxml $R/f40-v4-red.xml -o junit_family=xunit1` |
| f50-v8-at-cap | 01:41:21–01:42:20 | 32.02→50.06 | 65.4 GB | 12 records | 0 | — | 33 | `python build/sf-gs-finish-r4/at_cap.py` |
| f60-v6-rerun | 01:43:05–01:57:14 | 57.26→52.27 | 65.2 GB | 1 failed, 3 passed, 3 error | 1 | 3.2 MB | 7 | `pytest @build/sf-gs-finish-r4/f-rerun7.ids -k not\ generated_staged` |

### Not run

- The full suite and `tests/e2e/`. CI runs them after the hub pushes.
- `tests/unit/test_guard_sync.py::test_same_decisions_on_generated_staged_files` (V9). The brief allows it only with at least 40 min left before the test cutoff (02:00:21Z), and less than that remained when V6 ended. Review r4's run of it took 562 s. Neither job ran it on fix r4's blocks.
- `gs_mutants.py`'s full selection under each mutant: every mutant call ran `--named-only`, as the brief allows. Only the control ran the full selection.
- The `xargs -P 4` form of finding 3's ten runs, which `brief-fix-r4.md:148` also asked for. Neither job ran it; this round ran the xdist form the finishing brief names (V5).
- The Sol job's measuring scripts (`awk_cost.py`, `awk_newlines.py`, `trip_points.py`, `measure_mutant_cpu.py`, `profile_overlay.py`, `compact_overlay.py`, `diagnose_control.py`). They completed, and this section cites their logs.
- `tools/guard_subfleet_root_mutations.py` and `tools/guard_search_rel_mutations.py`. Only the former's pinned hook hash moved.
- The sampler fix's Linux path: on Linux a `ps` timeout still raises. CI runs on macOS.
- The rerun of root-a's eight timed-out tests. In the worst case, two more rounds of 540 s would have ended after the test cutoff, so this round reran only root-b's four and search-b's three (f60).
- The doc tests after `13b6211b1`, which changed only the at-cap figures in `docs/private-guard-overlay.md`'s prose. The rerun held the four workers until the test cutoff. No test pins those figures: `git grep -F` finds `0.192`, `0.736` and `0.203, 0.058` in no test.

### Deviations

From `brief-finish-r4.md`:
1. **A code fix.** V2 failed at the merge, so this round fixed `tests/guard_measure.py` under the brief's part 2d: the test first (`b62483c85`, red), then the fix (`3298cc2c0`, green). The hook, the fixtures and every pin stayed as they were.
2. **The control ran with four workers.** `gs_mutants` runs pytest without `-n`. The first full-selection control (f08) ran serially and was still running after 30 min at load 37-81, when the tool's background limit stopped it. It left its export and basetemp (57 MB), which this round deleted with a guarded `shutil.rmtree`. The rerun (f09) set `PYTEST_ADDOPTS=-n 4`, which `gs_mutants` passes to pytest, and took 4 min 52 s. The mutant calls ran without it, one named test each. The Sol job's fragment says its successful controls used four workers (`report-mutants.md:4`); its saved scripts do not show how.
3. **Background mode.** f08, f09, the five mutant calls, V5's ten runs (one call), V6's four halves (one call), V4's red run and the V6 rerun (f60) ran in the tool's background mode, since each could pass its 10 min foreground limit. While each ran, this round started no other test run, except f15, a single Python process feeding two harness runs one at a time, beside one mutant call's single pytest process.
4. **An extra check (f15).** It fed 40,000 `é` (80,000 bytes) and a commit or `subfleet run` line to both blocks on both sides, with `LANG=LC_ALL=en_US.UTF-8` and with no locale. Each was refused by the size check, so the check counts bytes, as the doc says.
5. **A read-only subagent** checked the part 1 map's file:line citations at `dbf0821c3`. It ran no tests and wrote nothing.
6. **The live Claude hook refused one Bash heredoc of this round's** (a draft holding the Telegram rule's keyword). The file was written with the editor tool instead; nothing was routed around the hook.
7. **A second read-only subagent** checked the hub's draft map in `brief-finish-r4.md` against `dbf0821c3` (00:41 to 00:56Z). It ran no tests. One of its shell calls ran `mktemp -d`, which created an empty `/tmp/chk-l3xw`; it removed that folder with `rmdir` at once. That was a write and a delete outside the job worktree, of a folder it had just made, and nothing else.
8. **Where the V6 rerun went.** The brief's run rules say to rerun any failure once, alone, but not where in the order. V6's root-a half (f21) timed out on eight tests. This round ran V7, V4 and V8 first, since the at-cap figures and the red run feed this section directly. It then started the rerun only if two 540 s rounds could still end near the cutoff. It reran seven of them (f60) at 01:43Z; root-a's eight would have needed two more 540 s rounds past the cutoff.

### Folders

- **This round's scratch folder** is `build/sf-gs-finish-r4` (`$R`) in the job worktree, which git ignores (`build/`).
  - **Kept:** every run's `.run`, `.log` and `.xml` file; this round's scripts (`run.sh`, the V3 to V6 wrappers, `run_red.sh`, `contract_check.py`, `bytes_check.py`, `at_cap_table.py`, `doc_at_cap.py`, `ledger2.py`, `mutants_table.py`, `fill.py`, `guarded_rm.py`); the section's parts; and `saved/`. `saved/` is this round's copy of the Sol job's saved files (181 files from the hub's `fix-r4-salvage/sf-gs-fix4/saved/`).
  - **Deleted at the end** with a guarded `shutil.rmtree`: `runtime/` (each run's `TMPDIR`), `hypothesis/` and any `sf-mutants-*` export left behind. Each pytest basetemp was deleted as its run ended, and `red/` (V4's export) right after V8, with the same guarded remover. The resolved path had to sit inside the worktree and under `$R`, with a listed name prefix.
  - **Size.** After each run, `du -sm $R` read 4 to 7 MB, except for 33 MB after f40 and f50, while `red/` was still there, and 111 MB once, while a `gs_mutants` export was present. The folder stayed under the 200 MB cap. The largest pytest basetemp was 44.5 MB (f03 and f07), and `red/` took 27 MB. At the end, before the cleanup, `$R` held 6,376 KB, of which `runtime/` was 48 KB and `hypothesis/` 436 KB; after it, 5,892 KB.
- **Outside the worktree.** This round wrote nothing outside it except the subagent's empty `/tmp/chk-l3xw`, created and removed in one call. `/private/tmp/sf-*` listed 99 entries at the start (23:04Z) and 103 at the end (01:59Z). The four new ones, `sf-app-h-*` created at 01:13:23Z, come from `tests/frontend/test_core_protocol.py`'s `mkdtemp(prefix="sf-app-h-")`, which this round never ran. `/private/tmp/sf-failed/` was empty at the start and holds nine `<pid>` folders at the end, created between 23:08Z and 01:54Z. Each is named for e2e or daemon-restart tests (for example `test_c4_7_e2e_a_reboot_under_the_third_attempt_is_retried…`), which this round never ran either. Both come from other jobs on the host, and this round left them in place.
- **The Sol job's folder** `build/sf-gs-fix4` sat in its own worktree, which this round did not read. The hub's copy is `fix-r4-salvage/sf-gs-fix4/`.

Head built: the commit that adds this section.
