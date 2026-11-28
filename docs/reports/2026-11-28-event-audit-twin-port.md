# Event audit twin port

The job started at 2026-11-28 14:54:00 UTC on detached base `f2fa1a6d67d39adf07d3579a265c579467b6bbca`, with a clean tracked status. This ports #197 onto the head of #316's chain. A standalone `add_event` now leaves one row with its payload. A default audit still records an event UPDATE or DELETE or a write to another table. Explicit `audit_as` names still cover every kept change.

## Changes and rulings

| File | Change |
| --- | --- |
| `subfleet/store.py` | Rulings 1–3. The writer's insert counter and rollback stack are initialized at 402–405. After reading `_columns`, writable opens in both initialization modes install one TEMP `AFTER INSERT ON main.events` trigger at 468–482. The callback at 476–477 holds only the counter. In `transaction` the frame captures the baseline at 590–596, subtracts the rolled-back writes and inserts at 599–603, and inserts the audit at 605–608. A nested commit hands up the child's undone inserts at 614–615. A nested rollback hands up the full rise at 627–630. Cleanup pops the frame at 632–636. `audit_as` marks explicit names at 659, using the existing ID rules. |
| `subfleet/store.py` | Rulings 4–8. Snapshot refusal at 578–582 precedes BEGIN and the frame. Admission copies pending categories at 585, restores at 622–623 and publishes after the outer commit at 637–639. Generation advances on any kept change at 616–617. The trigger is connection-local, so old rows and the persistent schema are preserved. The historical pin notice comment is at 263–266, and the new audit rule is documented at 566–575. |
| `subfleet/capacity.py`, `subfleet/importer.py` | Ruling 8. Desktop identity fallback explains older empty rows at 202–204. The importer explains one row per fact and per-row savepoint overhead at 506–511. |
| `subfleet/daemon.py`, `subfleet/retention_delete.py` | Ruling 8. The session `audit_kind` rationale is at 537–540. Machine sample retention records its audit when its prune deletes rows at 4683–4685. The retention deletion docstring at 2285–2286 explains the single row and its explicit silence at 2288. |
| `tests/unit/test_store_event_audit.py` | Rulings 1–7. Examples at 54–255, transaction models at 264–416, importer differential at 421–449, and both writable reopen modes and old rows at 455–487. |
| `tests/unit/test_store_audit.py` | Rulings 2 and 4. The existing C-3.8 property checks all stacks at depth zero at 293. |
| `tests/unit/test_capacity_desktop.py` | Ruling 7. The fallback test at 162–163 describes historical empty rows. |
| `tests/unit/test_store_contention_queries.py` | Ruling 9. At 132–156 the seeded probe-record differential writes raw, via `add_event`, or via `add_event` plus a historical empty row. It asks the same holders as the base. |
| `tests/unit/test_operator_notices.py` | At 800–812, 1,001 undeliverable pins still exercise the 1,000-row threshold. The unchanged test's failure was measured before this edit. |
| `docs/acceptance-contract.md` | Version 3 log at 9, C-3.2 at 488 and C-3.8 at 494. The prior C-3.2 sentences and the C-3.8 generation sentence are retained. |

The production reader filters, including `subfleet/operations.py:42`, still accept earlier histories. The port uses the existing savepoint and generation rules and leaves admission wake triggers, the snapshot and reader pool, the conversations store, and the store schema in their existing forms. The description at `docs/desktop/maps/v2-store-jobs.md:18` already predated C-3.8 and remains out of date. C-6.13's bound and the invariants index retain their original wording.

## PR hunk mapping

| PR commit and hunk | Landing |
| --- | --- |
| `d6b26596b` capacity identity docstring | `subfleet/capacity.py:202`, historical companion rows. |
| `d6b26596b` daemon `audit_kind` comment | `subfleet/daemon.py:537`, default audit condition and separate kind. |
| `d6b26596b` importer writer docstring | `subfleet/importer.py:506`, raw writer and `add_event` now each produce one row per fact. |
| `d6b26596b` transaction docstring | `subfleet/store.py:566`, incorporates C-3.8's kept changes and explicit names. |
| `d6b26596b` transaction audit and generation decision | `subfleet/store.py:402` and `:468` onward for statement tracking and `:590` onward for transaction accounting. Triage showed the PR's high-water mark would mistake an UPDATE of `event_id` for an insert. The port uses the TEMP trigger and hands up undone inserts alongside C-3.8's rolled-back writes. Generation follows kept changes. |
| `d6b26596b` capacity test comment | `tests/unit/test_capacity_desktop.py:162`, historical fixture. |
| `d6b26596b` new event audit module | `tests/unit/test_store_event_audit.py`, with exact rollback accounting, explicit rename and silence, moved IDs, snapshot and admission checks. |
| `db001ab8d` write choices | Seeded choice at `tests/unit/test_store_contention_queries.py:147`. |
| `db001ab8d` differential loop | Three write paths at `tests/unit/test_store_contention_queries.py:148`. |
| `db001ab8d` no-holder example | Left on the original PR. The port keeps the successor's asked holders. |

## Red and green

The red run selected all 31 event-audit cases, the modified C-3.8 property, 40 probe-record seeds and the desktop identity test. It passed 56 and failed 17. All 17 failures repeated serially. The green run passed those 73 cases. The additional unchanged operator-notice case failed on `521 > 1000` in both runs. It counted 520 orphan rows and one deliverable row. At the base, each orphan's `add_event` left two rows by the reproduced behavior. The prescribed red selection excluded the unchanged operator test.

| Test in `test_store_event_audit.py` | Base | Port |
| --- | --- | --- |
| `test_an_event_insert_is_one_row` | Extra empty `probe.state` | Pass |
| `test_a_transaction_that_only_records_an_event_adds_no_audit` (all three shapes) | Extra default audits (2 for wrapped `add_event`, 1 for raw and 4 for nested) | Pass |
| `test_a_transaction_that_changes_a_row_and_records_an_event_still_audits` | Extra empty `timer.reservation` beside the expected lease and outer audit | Pass |
| `test_a_change_to_events_rows_that_is_not_an_insert_is_audited` | DELETE passed. UPDATE, insert then delete, and no-op UPDATE each retained an extra `old` twin from setup. The mutation audit was present. | Pass |
| `test_a_rewrite_of_the_newest_event_is_not_mistaken_for_an_insert` | Pass | Pass |
| `test_moving_an_event_above_the_newest_id_is_audited` (both variants) | Pass, with and without a real insert | Pass |
| `test_audit_as_controls_an_event_only_transaction` (renamed, same name, silent) | Pass | Pass |
| `test_a_nested_explicit_audit_does_not_trigger_the_outer_default` | Extra outer audit | Pass |
| `test_add_event_inside_a_snapshot_leaves_the_audit_stacks_empty` | Only the new stack attribute was absent. Snapshot refusal, row count and generation checked first. | Pass |
| `test_event_inserts_do_not_publish_admission_categories` (both variants) | Pass | Pass |
| `test_rolled_back_event_inserts_are_handed_up` (four variants) | Pass for both depths, with and without a kept lease | Pass |
| `test_nothing_changed_writes_nothing_and_a_rollback_keeps_nothing` | Pass | Pass |
| `test_an_event_only_commit_still_moves_the_generation` | Pass | Pass |
| `test_n_add_event_calls_add_exactly_n_rows` | One call yielded two rows | Pass |
| `test_every_transaction_audits_exactly_its_changes_other_than_event_inserts` and `test_a_rolled_back_child_never_hides_a_kept_change` | Each model shrank to one event with a twin | Pass |
| `test_the_importers_raw_event_and_add_event_agree` | One fact via `add_event` yielded two rows versus one raw | Pass |
| `test_a_store_holding_the_old_twins_still_reads_and_writes` (both initialization modes) | Historical rows opened correctly. A fresh payload still wrote a twin. | Pass |

Outside that module, the modified C-3.8 property failed only on the absent stack attribute and passed after the port. All 40 probe-record seeds and the desktop identity fallback passed before and after.

## Mutation checks

Each hand-written patch ran both audit modules. Each failure listed by pytest was repeated serially on its mutant. The production implementation was restored between mutants and before the store set.

Review then found that a registered bound SQLite function could retain an unclosed store. A local `sqlite3.connect(":memory:")` probe confirmed the cycle. The callback now closes over the Store's mutable counter alone. A separate temporary-store probe confirmed that an event still produced one row and the Store could be collected. The audit and rollback decisions exercised by the mutants are the same.

| Mutant | Tests that caught it |
| --- | --- |
| 1. PR mark and count above the old maximum ID | `test_moving_an_event_above_the_newest_id_is_audited` in both variants. |
| 2. Explicit names follow the default rule | `test_audit_as_controls_an_event_only_transaction` for both names, `test_a_nested_explicit_audit_does_not_trigger_the_outer_default`, and both event transaction models. |
| 3. Drop rolled-back insert hand-up on commit and rollback | Both kept-lease variants of `test_rolled_back_event_inserts_are_handed_up`, the event rollback model, and the C-3.8 transaction model. |
| 4. Count UPDATEs in the insert trigger counter | Both moved-ID variants and the UPDATE and no-op UPDATE cases of `test_a_change_to_events_rows_that_is_not_an_insert_is_audited`. |
| 5. Move generation only on an audit write | `test_an_event_only_commit_still_moves_the_generation`, `test_c3_8_audit_as_none_still_moves_the_generation`, and all three transaction models. |
| 6. Push the frame before snapshot refusal | `test_add_event_inside_a_snapshot_leaves_the_audit_stacks_empty`. |

## Limits and caller review

- `INSERT OR REPLACE` counts as an insert. SQLite's implicit replacement deletion is outside this audit decision. There is no base caller of that shape.
- If a multi-row `INSERT ... SELECT` or `VALUES` statement inserts rows and then aborts, its callbacks already ran. SQLite adds none of the aborted statement's rows to `total_changes`. Catching that error inside the same transaction can leave the insert count ahead and suppress a default audit for a kept change. The base search `git grep -n -F 'INTO events' -- subfleet` found 25 literal hits. All 21 outside `subfleet/conversations/` use one `VALUES` tuple per statement (15 daemon, three store, one each importer, retention deletion, and retention notices). The dynamic `Store._insert` also issues one tuple per call.
- Raw writes from another thread outside the store lock still fall outside the transaction serialization guarantee.
- Insert-only wrappers lose their default kinds. The session verb writers use `audit_kind` and `_session_events` reads the payload kinds directly. Other base examples are the disk latch and floor events, the initial relay stop intent, the nonterminal salvage baseline, and worktree give-back. The relay's later UPDATE still records its audit.
- The 21 cited filter/comment sites and the other cited event count/guard sites were read before the batches. Their filters remain appropriate for synthetic old histories and existing stores.

## Store and contract sets

- The final store set passed 595 cases, including the revised operator fixture. The two importer skips at `tests/unit/test_importer.py:1693` and `:2642` require macOS boot identity via permitted process inspection.
- `tests/fake/test_event_name_properties.py::TestAdmissionPasses::runTest` failed in both the store set and serial rerun during daemon construction. `procs.boot_id()` raised `InspectionError: macOS boot identity is unavailable` before the property could check its event counts. The case still needs a run where the host supplies boot identity.
- The contract set passed 451 cases, including the invariants index and test module names.

## Event-reader batch

`06-readers-01` selected lines 1–20 of the 153-file list after store and contract exclusions, from `tests/fake/test_admission_disk.py` through `tests/fake/test_enrollment_guardian.py`. It passed 549, skipped 36 and deselected three cases under the required marker expression. No test failed because it expected an audit from an insert-only wrapper, and no other test source changes were needed for the cases that ran.

The 36 skips all required permitted C-5.3 process identity inspection. The following lists each reported source site, with the count in parentheses where it exceeds one.

| Module under `tests/fake/` | Skip sites |
| --- | --- |
| `test_census_cwd_outcome.py` | 98 |
| `test_census_escapers_daemon.py` | 157 (2), 186, 235, 336 (2), 362 (2), 377 |
| `test_census_self_exit_daemon.py` | 41 (2), 98 |
| `test_daemon_contract.py` | 18, 36, 63, 86, 101 (2), 125, 142, 187, 204, 241, 255, 265, 279, 298, 317, 330, 342, 354 (4) |
| `test_enrollment_guardian.py` | 10 |

The measured basetemps totaled 469,000 KiB before deletion. Counting allocation and removal alone gives 960.5 MB of churn. That total excludes already-removed pytest fixtures, SQLite overwrites and other transients. I ended reader runs at the approximate 1 GB budget and left the 133 files listed below for the hub. The boot-identity failure and skips also remain for a host with the required inspection.

## Commands

The first command was `date -u +%FT%TZ && git rev-parse HEAD && git status --porcelain --untracked-files=no`. The source reads included `git show d6b26596b`, `git show db001ab8d`, `git show pr/197:tests/unit/test_store_event_audit.py`, the required literal insert search, and `sed`, `rg`, and `git diff` for the listed call sites and clauses. The lane interpreter imported `subfleet`, pytest, Hypothesis, pytest-timeout and xdist. `subfleet.__file__` resolved to this worktree. The pytest version was 9.1.1 and xdist was 3.8.0.

```zsh
export R="$PWD/build/sf-audit-port1"
mkdir -p "$R/runtime"
export TMPDIR="$R/runtime" HYPOTHESIS_STORAGE_DIRECTORY="$R/hypothesis"
export UV_PROJECT_ENVIRONMENT=/Users/maxghenis/subfleet-v2-lanes/port-197/.venv
export PYTHONPATH="$PWD" PYTHONDONTWRITEBYTECODE=1 UV_NO_SYNC=1 UV_OFFLINE=1
uv --no-cache run --no-sync python -c 'import subfleet, pytest, hypothesis, pytest_timeout, xdist; print(subfleet.__file__); print(pytest.__version__, hypothesis.__version__, xdist.__version__)'
git grep -n -F 'INTO events' -- subfleet
git grep -l -F -e 'FROM events' -e 'list_events(' -e 'data_json' -- 'tests/unit/test_*.py' 'tests/fake/test_*.py'
top -l 1 -stats pid,mem,command
ps -ax -o pid=,ppid=,rss=,command=
```

The test driver used this invocation, with `-n 4` for `01-red`, `-n 2` for subsequent parallel runs and no `-n` for serial reruns or reader batches. The options array adds `-o tmp_path_retention_policy=failed` from `04-store-final` onward. The scratch plugin disables the session-start purge of retained state, then restores the original function. It also records per-process RSS peaks, marker deselections and reader harness directory creation.

```zsh
uv --no-cache run --no-sync python -m pytest -p no:cacheprovider \
  -p build.sf-audit-port1.keep_other_runs "${options[@]}" --timeout=540 \
  --basetemp "$TMPDIR/pytest-$label" -q --tb=short -ra \
  -m 'not real_lsof and not real_cwd' "${targets[@]}"
```

The labels and selectors were as follows.

- `01-red` used `tests/unit/test_store_event_audit.py`, `tests/unit/test_store_audit.py::test_c3_8_a_transaction_records_an_event_exactly_when_it_or_a_committed_descendant_kept_a_row`, `tests/unit/test_store_contention_queries.py::test_the_probe_record_is_the_newest_for_its_holder` and `tests/unit/test_capacity_desktop.py::test_the_newest_recorded_desktop_identity_wins`.
- `02-green` used the red selectors plus `tests/unit/test_operator_notices.py::test_c11_8_pins_with_no_one_to_tell_never_hide_a_deliverable_pin_notice`.
- `03-mutant-1` through `03-mutant-6` each used `tests/unit/test_store_event_audit.py tests/unit/test_store_audit.py` between `git apply "$R/mutant-$n.patch"` and `git apply --reverse "$R/mutant-$n.patch"`. The patches were generated from explicit edits in `uv --no-cache run --no-sync python "$R/make_mutants.py"`.
- Serial labels reran the node IDs extracted with `awk '/^FAILED / {print $2}' "$R/$label.log"`. The broader runs also allowed error nodes. Reader batch reruns use unique `report.nodeid` values from pytest's failure reports.
- Both store runs used the 14 modules below, in order. The contract run used the following four modules.

```text
04-store and 04-store-final
tests/unit/test_store_event_audit.py
tests/unit/test_store_audit.py
tests/unit/test_store_contention_queries.py
tests/unit/test_operator_notices.py
tests/unit/test_capacity_desktop.py
tests/unit/test_admission_store_wakes.py
tests/unit/test_daemon_inspection_load.py
tests/unit/test_daemon_inspection_properties.py
tests/unit/test_store_readers.py
tests/unit/test_store_properties.py
tests/unit/test_importer.py
tests/unit/test_timers_keepalive.py
tests/fake/test_idle_capacity_news_sources.py
tests/fake/test_event_name_properties.py

05-contract
tests/fake/test_state_contract.py
tests/unit/test_invariants_index.py
tests/unit/test_test_module_names.py
tests/unit/test_handler_refusals.py
```

Event-reader selectors use the 164-file base search above, with the store and contract modules removed by `LC_ALL=C comm -23 "$R/event-readers.txt" "$R/already-covered.txt"`. The exclusion file was made by piping the two module lists to `LC_ALL=C sort -u`. Each batch selects its one-based line range with `sed -n "${first},${last}p" "$R/remaining-readers.txt"`.

Before every pytest invocation the driver read `date -u +%FT%TZ`, `uptime`, `df -k /System/Volumes/Data`, `vm_stat`, and `test -e "$HOME/reviews/fleet-ops/WRITE_STOP"`. It took a second date and uptime reading at completion, measured the basetemp with `du -sk` and the scratch root with `du -sm`, and used guarded `shutil.rmtree` for any basetemp still present. The final guarded cleanup also uses `shutil.rmtree` for `$R`, then `rmdir build` for its empty parent.

The named staging command was `git add tests/unit/test_store_event_audit.py tests/unit/test_store_audit.py tests/unit/test_store_contention_queries.py tests/unit/test_capacity_desktop.py`. It failed before the chained commit could run. The final checks used `git diff --check`, `git status --porcelain`, `git rev-parse HEAD` and the base-to-HEAD log below.

### Scratch and test runs

P/F/S/X/D means passed, failed, skipped, xfailed and deselected. Available blocks are from `df -k /System/Volumes/Data`. Free pages come from `vm_stat` with a 16 KiB page size. RSS sums individual pytest process peaks, which can occur at different times.

| Run | UTC start–end | Load start → end | Available KiB | Free pages at start | Peak RSS MiB | P/F/S/X/D | Basetemp KiB | Scratch MiB |
| --- | --- | --- | ---: | ---: | ---: | --- | ---: | ---: |
| `01-red` | 14:56:49–14:57:01 | 8.75 6.90 5.12 → 8.78 7.00 5.18 | 72000000 | 2683236 | — | 56/17/0/0/0 | 26272 | 27 |
| `01-red-serial` | 14:57:18–14:57:20 | 8.84 7.11 5.25 → 9.02 7.18 5.29 | 71600000 | 2492288 | — | 0/17/0/0/0 | 2964 | 4 |
| `02-green` | 14:58:19–14:58:30 | 11.38 8.09 5.74 → 11.68 8.31 5.86 | 71200000 | 2149834 | 336.1 | 73/1/0/0/0 | 27064 | 27 |
| `02-green-serial` | 14:58:39–14:58:44 | 12.42 8.53 5.95 → 13.27 8.77 6.05 | 71200000 | 2240914 | 125.1 | 0/1/0/0/0 | 932 | 2 |
| `03-mutant-1` | 14:59:42–14:59:58 | 14.96 9.98 6.68 → 13.87 9.98 6.74 | 71200000 | 2136190 | 329.0 | 40/2/0/0/0 | 8756 | 10 |
| `03-mutant-1-serial` | 14:59:58–15:00:01 | 13.87 9.98 6.74 → 13.72 10.01 6.77 | 71200000 | 2186009 | 118.4 | 0/2/0/0/0 | 456 | 1 |
| `03-mutant-2` | 15:00:01–15:01:16 | 13.72 10.01 6.77 → 22.84 13.81 8.49 | 71200000 | 2169835 | 452.8 | 37/5/0/0/0 | 8784 | 10 |
| `03-mutant-2-serial` | 15:01:16–15:01:21 | 22.84 13.81 8.49 → 22.69 13.93 8.57 | 71200000 | 2013810 | 122.7 | 0/5/0/0/0 | 684 | 2 |
| `03-mutant-3` | 15:01:21–15:01:46 | 22.69 13.93 8.57 → 21.13 14.33 8.87 | 71200000 | 2067500 | 407.0 | 38/4/0/0/0 | 8756 | 10 |
| `03-mutant-3-serial` | 15:01:47–15:01:49 | 21.13 14.33 8.87 → 21.20 14.46 8.95 | 71200000 | 1971982 | 122.5 | 0/4/0/0/0 | 684 | 2 |
| `03-mutant-4` | 15:01:50–15:02:10 | 21.20 14.46 8.95 → 18.09 14.20 8.98 | 71200000 | 1931332 | 314.0 | 38/4/0/0/0 | 8700 | 10 |
| `03-mutant-4-serial` | 15:02:11–15:02:16 | 18.09 14.20 8.98 → 17.12 14.06 8.97 | 71200000 | 1695696 | 121.7 | 0/4/0/0/0 | 912 | 2 |
| `03-mutant-5` | 15:02:16–15:03:55 | 17.12 14.06 8.97 → 49.05 24.01 13.26 | 71200000 | 1643008 | 383.8 | 37/5/0/0/0 | 8680 | 10 |
| `03-mutant-5-serial` | 15:03:56–15:04:05 | 49.05 24.01 13.26 → 56.90 26.47 14.25 | 71200000 | 1391687 | 122.8 | 0/5/0/0/0 | 684 | 2 |
| `03-mutant-6` | 15:04:06–15:04:44 | 56.90 26.47 14.25 → 50.79 28.42 15.46 | 71200000 | 1291653 | 316.8 | 41/1/0/0/0 | 8692 | 10 |
| `03-mutant-6-serial` | 15:04:44–15:04:47 | 50.79 28.42 15.46 → 47.13 28.03 15.40 | 71200000 | 2388490 | 118.3 | 0/1/0/0/0 | 228 | 1 |
| `04-store` | 15:05:58–15:07:58 | 26.30 25.77 15.55 → 26.51 25.67 16.83 | 71200000 | 2380124 | — | 460 pass marks, interrupted | 212420 | 209 |
| `04-store-final` | 15:09:20–15:15:09 | 33.98 28.35 18.70 → 33.77 27.96 21.03 | 70800000 | 2923821 | 395.1 | 595/1/2/0/0 | 57220 | 57 |
| `04-store-final-serial` | 15:15:10–15:15:15 | 34.83 28.28 21.19 → 33.16 28.04 21.14 | 70400000 | 2996681 | 155.5 | 0/1/0/0/0 | 0 | 1 |
| `05-contract` | 15:15:35–15:16:54 | 26.05 26.76 20.84 → 16.82 23.54 20.10 | 70400000 | 2835142 | 534.2 | 451/0/0/0/0 | 0 | 1 |
| `06-readers-01` | 15:17:16–15:24:10 | 16.75 22.96 19.99 → 13.31 16.40 17.93 | 70400000 | 2205118 | 189.2 | 549/0/36/0/3 | 86112 | 86 |

### Reader files left to run

```text
tests/fake/test_event_names.py
tests/fake/test_fence_wait_rollback.py
tests/fake/test_gate_end_to_end.py
tests/fake/test_identity_rollback.py
tests/fake/test_idle_admission_self_wake.py
tests/fake/test_idle_capacity_carried_clock.py
tests/fake/test_idle_capacity_events.py
tests/fake/test_idle_capacity_refresh_bound.py
tests/fake/test_kill4_terminal_daemon.py
tests/fake/test_lane_fault.py
tests/fake/test_lane_pilot.py
tests/fake/test_lanes_enroll.py
tests/fake/test_lanes_reenroll.py
tests/fake/test_launch_env_daemon.py
tests/fake/test_lost_acknowledgement.py
tests/fake/test_machine_guard_daemon.py
tests/fake/test_native_maintenance_startup.py
tests/fake/test_notice_header.py
tests/fake/test_probe_cancel.py
tests/fake/test_probe_deadline.py
tests/fake/test_probe_recovery.py
tests/fake/test_probe_turn.py
tests/fake/test_probe_wait_rollback.py
tests/fake/test_quar_start1_daemon.py
tests/fake/test_reserve_authorization.py
tests/fake/test_reset_credit_incident.py
tests/fake/test_retention_dependencies.py
tests/fake/test_retention_dependency_incomplete.py
tests/fake/test_retention_dependency_review_r1.py
tests/fake/test_retention_dependency_review_r5.py
tests/fake/test_retention_dependency_spelling.py
tests/fake/test_retry_for_good_refusals.py
tests/fake/test_review_r223_wall_probes.py
tests/fake/test_review_r269_probe_deadline.py
tests/fake/test_review_r269r3_probe_records.py
tests/fake/test_routing_end_to_end.py
tests/fake/test_salvage_finalization.py
tests/fake/test_sandbox_hold_interleavings.py
tests/fake/test_sandbox_hold_properties.py
tests/fake/test_sandbox_hold_release_rows.py
tests/fake/test_sessions_end_to_end.py
tests/fake/test_task_hold_admission.py
tests/fake/test_task_hold_cas.py
tests/fake/test_task_hold_cas_properties.py
tests/fake/test_task_hold_clocks.py
tests/fake/test_task_hold_properties.py
tests/fake/test_task_hold_reset_demand.py
tests/fake/test_timers_end_to_end.py
tests/fake/test_unadmittable_pin_admission.py
tests/fake/test_unrun_worktrees.py
tests/fake/test_wall_cancel_races.py
tests/fake/test_wall_inspection_order.py
tests/fake/test_wall_running_time.py
tests/fake/test_wall_stop_deliveries.py
tests/fake/test_workspace_transient.py
tests/fake/test_worktree_add_c68.py
tests/fake/test_writable_fanout.py
tests/unit/test_approval_resolution.py
tests/unit/test_batch_submission_queries.py
tests/unit/test_census_round2.py
tests/unit/test_census_round3.py
tests/unit/test_census_round4.py
tests/unit/test_continuation_r2.py
tests/unit/test_conversation_handoff.py
tests/unit/test_conversation_service.py
tests/unit/test_conversation_titles.py
tests/unit/test_conversation_wakes.py
tests/unit/test_daemon_integration.py
tests/unit/test_daemon_settle.py
tests/unit/test_gate_merge.py
tests/unit/test_gate_service.py
tests/unit/test_hold_note.py
tests/unit/test_hold_note_applied.py
tests/unit/test_host_push_sandbox_hold.py
tests/unit/test_host_push_storage_retry_budget.py
tests/unit/test_host_push_store_interleavings.py
tests/unit/test_host_push_validated_top.py
tests/unit/test_kill4_boot_scope.py
tests/unit/test_kill4_terminal_containment.py
tests/unit/test_lanes_transfer.py
tests/unit/test_launch_env_round6.py
tests/unit/test_liveness_write_pacing.py
tests/unit/test_native_operations.py
tests/unit/test_notice_keep.py
tests/unit/test_operator_hold_closures.py
tests/unit/test_pin_notice_identity.py
tests/unit/test_policy_support.py
tests/unit/test_pr192_review_r1.py
tests/unit/test_pr192_review_r2.py
tests/unit/test_protocol_secrecy.py
tests/unit/test_prune_217.py
tests/unit/test_prune_decisions.py
tests/unit/test_quar_start1_census.py
tests/unit/test_quar_start1_landed.py
tests/unit/test_reserve_authorization_plumbing.py
tests/unit/test_reset_credit_demand.py
tests/unit/test_retention_81_notes.py
tests/unit/test_retention_archive.py
tests/unit/test_retention_case_alias.py
tests/unit/test_retention_delete_admin_marker.py
tests/unit/test_retention_delete_apply.py
tests/unit/test_retention_delete_census.py
tests/unit/test_retention_delete_properties.py
tests/unit/test_retention_delete_request_record.py
tests/unit/test_retention_delete_resume.py
tests/unit/test_retention_folded_pin.py
tests/unit/test_retention_outcome_pages.py
tests/unit/test_retention_outcome_permissions.py
tests/unit/test_retention_outcomes.py
tests/unit/test_retention_regenerable.py
tests/unit/test_retention_shared_folders.py
tests/unit/test_retention_sweep_race.py
tests/unit/test_review_pr127_requests.py
tests/unit/test_review_r223_conv_probes.py
tests/unit/test_review_r6_probes.py
tests/unit/test_review_result_storage.py
tests/unit/test_rte_reclaim_acl.py
tests/unit/test_sandbox_hold_contract.py
tests/unit/test_sessions_mirror_load_gap.py
tests/unit/test_soak_tools.py
tests/unit/test_status_hold_source.py
tests/unit/test_store_ids.py
tests/unit/test_store_migration_2.py
tests/unit/test_store_notice_wake_migration.py
tests/unit/test_store_qos_migration.py
tests/unit/test_suggestions.py
tests/unit/test_timers_alerts.py
tests/unit/test_timers_busy_read.py
tests/unit/test_timers_daemon.py
tests/unit/test_timers_probe.py
tests/unit/test_timers_reset_credits.py
tests/unit/test_timers_retention.py
tests/unit/test_turn_runner.py
```

### Cleanup

- Created `build/`, `build/sf-audit-port1/` and its `runtime/` and `hypothesis/` subtrees inside the worktree. The run table names every `runtime/pytest-<run>` root and gives its pre-cleanup size. Pytest removed some successful fixture trees itself. The driver removed all remaining basetemps with the parent, basename and scratch-path guards.
- The final scratch tree measured 1,072 KiB at inventory. It contained the runners, mutation patches, logs and manifests, 604 KiB of Hypothesis data (`constants/`, `examples/`, `unicode_data/`), and runtime leftovers from the interrupted run. Those leftovers were `sf-test-homes-2p554kx_`, `sf-test-homes-5rvnshmr` and `sf-test-homes-sqg5kjke` at 8 KiB each, `.tmp0B6vg7` at 12 KiB and `.tmp1OkJhW` at 0 KiB. The isolated lifetime probe's `sqlite-owner-probe-*` directory was removed on exit. By 15:27:20 UTC, guarded cleanup had removed the scratch tree and its empty `build/` parent, and the final check confirmed both paths were absent.
- Folders outside the worktree. Compared `ls -d /private/tmp/sf-*(N) /private/tmp/sf-failed/*(N)` before red and after the reader batch. There were no persistent paths attributable to this job. The added prefixes were from frontend suites outside the selection. The new `/private/tmp/sf-failed/39523` (156 KiB) held `test_the_app_core_drives_a_development_daemon`, also outside the selection and outside the job's recorded pytest PIDs. That root and the other frontend roots were left in place. The reader harness recorded no outside directory creations.

### Deviations and open work

- The named test staging command was refused. Git could not create `/Users/maxghenis/subfleet-v2/.git/worktrees/20261128-095352-audit-port-r1/index.lock` (`Operation not permitted`). The detached HEAD is still the base and all 12 deliverable files are in the worktree for salvage. `git log --format='%H %s' f2fa1a6d67d39adf07d3579a265c579467b6bbca..HEAD` was empty.
- The sandbox denied both the requested `top` sample during red and the accompanying `ps` lookup. Later runs used two workers, with `resource.getrusage` peak measurements. The 534.2 MiB sum for the contract run led to serial reader runs.
- The first store wrapper hit a read-only zsh variable before invoking pytest. After fixing the wrapper, the first store execution was interrupted at 460 pass marks to curb retained fixture growth. The measured scratch size reached 209 MiB, exceeding the 200 MiB limit. The subsequent store, contract and reader runs used failed-only pytest temp retention. Their highest sampled scratch size was 86 MiB.
- The test driver used offline, no-sync uv settings and a scratch pytest plugin to protect other runs' retained state. Two editing and syntax-check helpers used system `python3` for local text and AST work. Pytest and project imports used the lane's read-only venv.
- The reader batch stopped at the churn budget before the two-hour cutoff. The unrun list above and the macOS process-identity cases remain for the hub. E2E and process suites were left to CI.
- `git diff --check` passed. AST comparison with docstrings removed verified comment/docstring-only changes in `capacity.py`, `daemon.py`, `importer.py` and `retention_delete.py`.
