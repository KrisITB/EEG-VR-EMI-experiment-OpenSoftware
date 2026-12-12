# Regression test tiers

All ordinary Python tiers are bounded by `pytest.ini` to `tests/` and explicitly exclude `.w/`, `retained/`, `data/`, `audit_output/`, and generated browser/output roots. They use the short ignored `.t` root. Retained golden evidence is never discovered automatically. Historical `d24` verification remains an explicit read-only library operation; the current internal release-validation gate is a newly named synthetic Tier 4 campaign followed by milestone creation and compact-capsule verification.

These tiers are developer maintenance information, not laboratory-operator instructions. They are grouped by owning purpose:

| Group | Purpose | Current coverage |
|---|---|---|
| A — fast code ownership | Immediate changed-module feedback | schemas, serializers, pure evaluators, focused logic, frontend units |
| B — software integration | Non-hardware workflow boundaries | one-Run/full synthetic paths, finalization/extraction, QC, reports, export, restart/reuse, errors |
| C — browser/operator workflow | Current human-facing contract | five-section navigation, software/hardware distinction, gating, saved results, readiness, formal Campaign page, plain-language defaults |
| D — exact milestone validation | Production-shaped synthetic checkpoint | 24 frozen Runs, 12 reversal pairs, 2,304 epochs, exact extraction/features, 10,000 permutations, verified saved analysis/report reuse |

Tier 1 maps to A; Tier 2 to A+B; Tier 3 to A+B+C; Tier 4 to D. Frontend and isolated Chromium commands remain separately reported so browser evidence is not hidden inside a Python count.

## ⚠️ Current measured state (2026-09-07) — targets below are NOT currently met

The per-tier targets stated in this document are **stated intent**. They were met on 2026-08-01. They
are not met today, and the gap is large enough that the numbers must not be read as descriptions of
what the tiers currently cost:

| Tier | Stated target | Measured 2026-09-07 | Selected items |
|---|---|---|---|
| Tier 1 | < 30 s | **~130 s** | 244 of 2,354 |
| Tier 2 | 1–2 min (150 s budget) | **~20.4 min** | 2,344 of 2,354 |
| Tier 3 | ~6 min | **~42 min** (pytest ~20.6 min + e2e ~21.3 min) | 2,353 of 2,354 |

Two structural facts explain most of this, and both need fixing rather than re-describing:

- **The `slow` marker is currently applied to zero tests**, so Tier 2's `not slow` clause selects
  nothing out. The `hardware` marker also has zero members. Tier 2's selector deselects only
  **10 of 2,354** items, so **Tier 2 and Tier 3 are effectively the same suite** (they differ by 9
  tests and about 8 seconds).
- Twenty tests — 0.85 % of the suite — account for **78 %** of Tier 2 wall time; a single test
  function accounts for 38.8 %.

The measurements, the per-test breakdown, the history of how the tiers stopped separating, and the
per-test proposal are in
`docs/coordination/TEST_TIER_BUDGET_AND_SLOW_MARKER_PROPOSAL_2026-09-07.md`. Note also that these
budgets are duplicated in code at `eeg/testing/tiers.py` (`warning_budget_s`), which still carries
the original values.

⚠️ **2026-09-08 update.** The human researcher approved the proposal's Option A (GitHub issue #2,
2026-09-07 evening: "PR #68 tier re-marking approved"). Applied:

- **P1** — `test_synthetic_run_crosses_current_ordinary_attempt_to_feature_boundary`
  (`tests/test_synthetic_campaign_ordinary_pipeline.py`) moved out of `tier1` into `slow`. The
  module's other two tests keep `tier1` via explicit per-test marks (the module-level `pytestmark`
  that covered all three is removed — see the proposal's §5.2 warning about that mechanism).
- **P3–P6** — `test_known_answer_generation_is_deterministic_and_exercises_required_matrix`
  (`tests/test_filter_window_validation.py`),
  `test_complete_fixture_runs_real_analysis_and_ordinary_report`
  (`tests/test_synthetic_report_fixture.py`),
  `test_generated_physical_stock_sd_is_end_to_end_through_current_owners`
  (`tests/test_wave2_research_provenance.py`), and
  `test_real_run_level_statistics_persist_under_new_authorities`
  (`tests/test_run_level_analysis_integration.py`) all marked `slow`.
- **P2** — `test_slot_24_acceptance_is_unambiguous_and_never_double_advances`
  (`tests/test_main_run_operational_qc.py`) is **not** marked. Per the proposal, it stays referred to
  `[SOFTWARE]`/`[EEG]` for the `accepted_index()` O(n²) re-verification finding first (§4.1, §6 of the
  proposal document) — marking it `slow` before that is judged would hide the finding.

All six tests continue to run unchanged in Tier 3 (and in the checkpoint gate). No coverage was
reduced; only which tier also runs each test changed.

## Tier 1 — focused

Run changed-module owners. The maintained focused selection is:

```powershell
.\.venv\Scripts\python.exe -m pytest -p no:cacheprovider --basetemp=.t -m tier1
```

The normal target is under 30 seconds. ⚠️ **Measured 130.3 s on 2026-09-07** (244 selected items);
about 94 s of that was one test,
`tests/test_synthetic_campaign_ordinary_pipeline.py::test_synthetic_run_crosses_current_ordinary_attempt_to_feature_boundary`,
which was `tier1` via a module-level `pytestmark`. **2026-09-08: moved to `slow` (proposal P1,
approved).** Tier 1 is run locally (the GitHub workflow `.github/workflows/tier1.yml` is manual-only since 2026-11-08 and gates nothing); a
post-remarking Tier 1 timing is recorded in the same lane's report, not restated here to avoid a
fourth copy of a number that will drift — see the marker census below for how to re-check it.

## Tier 2 — normal pre-commit

```powershell
.\.venv\Scripts\python.exe -m pytest -p no:cacheprovider --basetemp=.t -m "not hardware and not slow and not milestone and not tier3" --slow-report-count=20
```

This includes fast unit/contract coverage and ordinary integration tests. It excludes hardware, milestones, full campaigns, and measured broad checkpoint integrations. The practical target is 1–2 minutes; 150 seconds is a broad warning budget, not a fragile assertion.

**Measurement note (2026-10-14, not a definition change).** The "1–2 minutes" figure above is stale. On this
host Tier 2 runs took about 1340–1360 s (~22 min), 4,249–4,286 tests passed. Treat the observed
~22 min as the working expectation; the selector, markers and coverage are unchanged.

**Tier 2 runs as five separately bounded parts** (three from 2026-10-31, five since 2026-12-10, see below). A single Tier 2 command measured 1558 s of its 1800 s
bound (13 % margin), so Tier 2 is split by a file-level shard option, `--shard K/N` (root `conftest.py`): a test
file goes to shard `crc32(file path) % N + 1`, so a file is never split, no test is marked or re-marked, and
the shards of one `-m` selection partition it exactly. Run all five; each is its own command:

```bash
M='not hardware and not slow and not milestone and not tier3'
timeout 1800 .venv/bin/python -m pytest -p no:cacheprovider --basetemp=.t -m "$M" --shard 1/5 --slow-report-count=20 > logs/tier2_1.log 2>&1
timeout 1800 .venv/bin/python -m pytest -p no:cacheprovider --basetemp=.t -m "$M" --shard 2/5 --slow-report-count=20 > logs/tier2_2.log 2>&1
timeout 1800 .venv/bin/python -m pytest -p no:cacheprovider --basetemp=.t -m "$M" --shard 3/5 --slow-report-count=20 > logs/tier2_3.log 2>&1
timeout 1800 .venv/bin/python -m pytest -p no:cacheprovider --basetemp=.t -m "$M" --shard 4/5 --slow-report-count=20 > logs/tier2_4.log 2>&1
timeout 1800 .venv/bin/python -m pytest -p no:cacheprovider --basetemp=.t -m "$M" --shard 5/5 --slow-report-count=20 > logs/tier2_5.log 2>&1
```

(Use a different `--basetemp` per part if they run concurrently.) The unsharded single command above still
selects the same set and remains valid on a fast host. **Equivalence check** (`--collect-only -q`, verified
2026-10-31 at the head of the PM-brief branch, 5f212ead; the counts grow as tests are added): unsharded = 6,053
selected of 6,083 collected; part 1 = 2,448, part 2 = 1,976, part 3 = 1,629; 2,448 + 1,976 + 1,629 = 6,053; the sorted id list of the
three parts concatenated has a zero-line `diff` against the unsharded list and no duplicate id. Part sizes are
by test count, not by time: the two ~225 s tests in `tests/test_main_run_operational_qc.py` (about 450 s of
the old run) fall in part 2, which has the middle count; re-balance from the per-part slow reports if a part
creeps toward its bound. `tests/test_tier2_shard_partition.py` guards the partition property cheaply (files
never split, bad `K/N` refused, collect-only shards of a real selection re-form the whole). Re-run the full
check whenever tests are added in bulk. `--shard` composes with Tier 3 expressions too, but Tier 3 is split by
the `slow` marker (below).

**Five parts since 2026-12-10 (PM brief pm569 item B and PM ruling pm571 item 2, issue #825).** On the 2026-12-10 gate the three-part split no longer fit:
part 2/3 was cut at its `timeout 1800` twice (rc=124) and needed 1,888 s when re-run under a longer evidence bound (Tier 3 part A
shard 2/3 likewise needed 1,893 s); parts 1/3 and 3/3 took 1,719 s and 978 s. A four-way split was tried first and rejected: its
estimated part 2/4 was about 1,650 s (Tier 2) and 1,620 s (part A), above the 80 % mark of about 1,440 s, because it held both
`tests/test_main_run_operational_qc.py` (about 490 s) and `tests/test_b_phase7a_operator_texts.py` (about 250 s). Tier 2 and
Tier 3 part A now use `--shard K/5`; markers, selection, the shard hook and the 1800 s bound are unchanged. **Equivalence check**
(`--collect-only -q`, 2026-12-10, base 70a06090): unsharded = 15,487 selected of 15,569 collected; parts 5,333 + 2,434 + 2,574 +
2,633 + 2,513 = 15,487; the union of the five id sets equals the unsharded set, no id is in two parts and no file is split.
**Estimated** part times (not measured; method: each test keeps the duration of the 2026-12-10 gate's slowest-20 report where it
appears there, and every other test gets the average of the rest of its old 3-part shard): part 1/5 about 1,100 s, 2/5 about
900 s, 3/5 about 1,160 s (it holds `tests/test_main_run_operational_qc.py`), 4/5 about 780 s, 5/5 about 640 s; all are under
the 80 % mark. Part 1/5 holds the most tests (5,333) but mostly fast ones. Time all five at the next gate.

**Execution bound (Tier 2 and Tier 3).** Every command is run as `timeout 1800 <command> > <log> 2>&1`
(1800 s per command, per `CLAUDE.md` §7/§8). The bound is a cut-off, not a budget.

**Do not edit a worktree while a pytest run is in flight in it.** Edits made during a run caused spurious
failures and teardown errors (tests collected from stale versions of files, and a live-state
tracked-fingerprint guard tripping on the changed tree). Finish the edit, then start the run; if you
edited mid-run, discard that run's result and re-run.

⚠️ **Measured 1225.5 s (20 m 25 s) on 2026-09-07**, 2,344 of 2,354 items selected. The exclusions
above are largely notional at present: `slow` and `hardware` have no members, so only the 9 `tier3`
and 1 `milestone` tests are actually deselected. The 1–2 minute target was met on 2026-08-01 at 996
selected tests and is **not reachable by re-marking alone** at the current 2,344 — see the proposal
document referenced above.

Run frontend tests as a separate process when frontend code changes:

```powershell
npm test
```

## Tier 3 — checkpoint

The Python half of Tier 3 no longer fits one 1800 s bound (Tier 2 alone is ~22 min on this host and Tier 3
adds the `tier3` and `slow` members), so it is split by the `slow` marker into part A and part B, and, since
2026-11-06, **part A runs as file-level shards** (three from 2026-11-06, five since 2026-12-10; below), so Tier 3's Python half is **four documented,
separately bounded commands** that together select exactly the original `-m "not hardware and not milestone"` set
(no test is dropped, none is run twice):

```bash
# Tier 3 part A: everything except slow (includes the tier3-marked tests), as five shards since 2026-12-10 (use a different --basetemp per shard if they run concurrently)
A='not hardware and not milestone and not slow'
timeout 1800 .venv/bin/python -m pytest -p no:cacheprovider --basetemp=.t_A1 -m "$A" --shard 1/5 --slow-report-count=20 > logs/tier3_A_1.log 2>&1
timeout 1800 .venv/bin/python -m pytest -p no:cacheprovider --basetemp=.t_A2 -m "$A" --shard 2/5 --slow-report-count=20 > logs/tier3_A_2.log 2>&1
timeout 1800 .venv/bin/python -m pytest -p no:cacheprovider --basetemp=.t_A3 -m "$A" --shard 3/5 --slow-report-count=20 > logs/tier3_A_3.log 2>&1
timeout 1800 .venv/bin/python -m pytest -p no:cacheprovider --basetemp=.t_A4 -m "$A" --shard 4/5 --slow-report-count=20 > logs/tier3_A_4.log 2>&1
timeout 1800 .venv/bin/python -m pytest -p no:cacheprovider --basetemp=.t_A5 -m "$A" --shard 5/5 --slow-report-count=20 > logs/tier3_A_5.log 2>&1
# Tier 3 part B: the slow tests only, as four commands since 2026-11-25 (pm179; see "Part B is four commands"):
# shard 1/3 with the walk file deselected, shards 2/3 and 3/3, and the walk file alone (bound 3600 s).
# Use --deselect, not --ignore: under this repo's shard hook --ignore left the walk file's 4 tests in (18 selected, not 14).
B='slow and not hardware and not milestone'
timeout 1800 .venv/bin/python -m pytest -p no:cacheprovider --basetemp=.t_B1 -m "$B" --shard 1/3 --deselect tests/test_main_analysis_page_path_walk.py --slow-report-count=20 > logs/tier3_B_1.log 2>&1
timeout 1800 .venv/bin/python -m pytest -p no:cacheprovider --basetemp=.t_B2 -m "$B" --shard 2/3 --slow-report-count=20 > logs/tier3_B_2.log 2>&1
timeout 1800 .venv/bin/python -m pytest -p no:cacheprovider --basetemp=.t_B3 -m "$B" --shard 3/3 --slow-report-count=20 > logs/tier3_B_3.log 2>&1
timeout 3600 .venv/bin/python -m pytest -p no:cacheprovider --basetemp=.t_BW tests/test_main_analysis_page_path_walk.py -m "$B" --slow-report-count=20 > logs/tier3_B_walkfile.log 2>&1
npm test
npm run test:e2e
```

(PowerShell form: substitute `.\.venv\Scripts\python.exe` and the same `-m` expressions.) Part A and part B are
each reported selected-vs-passed. **Equivalence check** (run `--collect-only -q` with the same `-m` expressions;
verified 2026-10-18 on `main-testing` 17789eeb): original `not hardware and not milestone` = 4,746 selected of
4,747 collected; part A = 4,736; part B = 10; 4,736 + 10 = 4,746, and the sorted test-id lists have an empty
intersection and a zero-line diff against the original. Re-run this check whenever the `slow` count changes (the
marker count in the "Marker census" section below is the early-warning signal); if A + B ever differs from the
original selection, the split is broken and Tier 3 is not satisfied.

**Why part A is sharded (2026-11-06).** Unsharded part A (7,383 tests) was cut by its `timeout 1800` at about 95 % of the
tests (rc=124) on the release-candidate head (`END tier3_A rc=124`, 03:26:43Z to 03:56:43Z). It now uses the same file-level
`--shard K/3` option as Tier 2 (see "Tier 2 runs as five separately bounded parts"): a file goes to shard
`crc32(file path) % 3 + 1`, so no test is split, marked or re-marked. Measured 2026-11-06 on the release-candidate
head 0cd09f07 (clean host): shard 1 = 2,711 passed, 52 skipped in 762.87 s; shard 2 = 2,518 passed, 44 skipped,
2 xfailed in 946.23 s; shard 3 = 1,982 passed, 74 skipped in 297.89 s; part B = 22 passed in 1,373.16 s. Equivalence
check, `--collect-only -q` on the same head (2026-11-06): original `not hardware and not milestone` = 7,405 selected
of 7,410 collected; part A = 7,383 (shards 2,763 + 2,564 + 2,056 = 7,383); part B = 22; 7,383 + 22 = 7,405; the
sorted test-id lists of the three shards concatenated have a zero-line diff against unsharded part A and no
duplicate id, and part A + part B has a zero-line diff against the original. Re-run this check whenever tests are
added in bulk; re-balance from the per-shard slow reports if a shard creeps toward its bound (part B, at 1,373 s,
is the next closest).

**Part A is sharded in five (2026-12-10, PM brief pm569 item B and PM ruling pm571 item 2, issue #825).** On the 2026-12-10 gate part A shard 2/3 was cut
at its `timeout 1800` (rc=124) and needed 1,893 s under a longer evidence bound (shard 1/3 1,763 s, 3/3 952 s). Part A now
uses `--shard K/5` (commands above, basetemps `.t_A1` to `.t_A5`, logs `logs/tier3_A_1.log` to `logs/tier3_A_5.log`); part B
is unchanged. Equivalence check (`--collect-only -q`, 2026-12-10, base 70a06090): unsharded part A = 15,492 selected of
15,569 collected; shards 5,335 + 2,435 + 2,575 + 2,634 + 2,513 = 15,492; the union equals unsharded part A, no id is in two shards
and no file is split. **Estimated** shard times (same method as for Tier 2 above; not measured): about 1,090 / 880 /
1,240 / 770 / 630 s, all under the 80 % mark (about 1,440 s); the four-way split was rejected because its shard 2/4 was
estimated at about 1,620 s. Time all five at the next gate.

**Part B is sharded in two (2026-11-19).** The `slow` marker now selects 35 tests (22 on 2026-11-06), and the single part B command was cut by its `timeout 1800` (rc=124, 1,800 s) on head 2a347e3e. The tests themselves are sound (the one it was cut at, `test_p7b_manifest_writer_run_stop.py`, passes alone in 92 s); the set had outgrown the bound. Part B now uses the same file-level `--shard K/2` option: shard 1/2 = 14 passed in 1,199.70 s, shard 2/2 = 21 passed in 1,180.97 s (14 + 21 = 35), no marker or test changed. Each shard is about 66 % of its bound; re-split into three if either passes about 1,440 s. Measured on the same head (host otherwise idle, 2026-11-19): Tier 1 7,604 passed, 1 skipped in 975 s; `npm test` 15 s; Tier 2 shards 4,943 / 3,659 / 3,089 passed in 639 / 1,180 / 500 s; Tier 3 part A shards 4,945 / 3,661 / 3,090 passed in 743 / 1,195 / 502 s; e2e chunks 1 / 2 / 3 / 4a / 4b / 5a / 5b / 7 / 6 in 804 / 679 / 1,208 / 1,373 / 1,164 / 1,123 / 1,220 / 822 / 944 s, selected = passed in every chunk (23 / 24 / 42 / 19 / 38 / 33 / 23 / 26 / 33); operator walks 2,500 s and 883 s; Tier 4 campaign 4,300 s (about 8.2 GB workspace), `create-milestone` and `verify-milestone` 10 s each, `status: pass`. Chunk 6 selects **33**, not the 34 written in its row below: by `npx playwright test --list`, `analysis_report` 1 + `arm_control` 8 (the row says 9) + `run_page_display_options` 3 + `run_page_placement_confirmation` 7 + `campaign_pause_after_run` 6 + `idle_polling_gate` 8 = 33.

**Part B is sharded in three (2026-11-25, PM ruling pm177 item 1, issue #588).** On candidate 89d8f9ee Tier 3 part A shard 1 was cut by its `timeout 1800`: `tests/test_main_analysis_page_path_walk.py` (until then unmarked) now holds two-Run Main walks, and the whole file took 1,504.89 s (17 passed, 1 xfailed; per-test spans read from that run's captured log timestamps). The four tests over about 60 s are now marked `slow`: `test_two_run_main_keeps_the_eeg_stream_between_runs` (about 856 s), `test_two_full_walks_in_one_process_pass_in_either_order[recorded_first]` and `[stub6_first]` (about 95 s each), `test_main_readiness_walk_with_the_timing_check_recorded` (about 62 s). The rest of the file stays in part A and Tier 2 (each about 1 to 52 s; the D-WALK-7 logic itself is also pinned by the fast `tests/test_main_run2_protocol_readiness.py`). These four now run in Tier 3 part B only, not in Tier 2. Part B uses `--shard K/3` (commands above). Equivalence check, `--collect-only -q` on 1e0302dc + this change (2026-11-25): original `not hardware and not milestone` = 13,125 selected of 13,140 collected, before and after; part A 13,089 → 13,085 (shards 5,350 / 4,317 / 3,422 → 5,346 / 4,317 / 3,422); part B 36 → 40 (three shards 18 / 13 / 9 = 40); A + B = 13,125 with a zero-line diff against the original and no test in both; Tier 2 13,084 → 13,080, losing exactly the four marked tests and gaining none. Part B shard 1/3 with the walk file was then cut at 1800 s; see the next paragraph for the four-command split and the measured times (T-438).

**Part B is four commands (2026-11-25, PM ruling pm179, issue #588; measured, T-438).** On the final candidate (`cdd6c327`/`53391bb4`) part B shard 1/3 with the walk file was cut at its 1800 s bound with 13 of its 18 tests done (the gate worktree's `logs/gate2/tier3_B_1.log`). Part B is now the four commands above: shard 1/3 with `tests/test_main_analysis_page_path_walk.py` deselected, shards 2/3 and 3/3 unchanged, and the walk file alone under `timeout 3600`. A first attempt with `--ignore` in place of `--deselect` did not remove the walk file (this repo's shard hook still selected its 4 tests: 18 selected, against 14 with `--deselect`) (as reported by the NCO; that attempt, `logs/gate2/tier3_B_1_without_walk.log`, was cut at 1800 s, rc=124). The four commands select 14 + 13 + 9 + 4 = 40, the whole part B. **Measured on that gate** (times from each log's pytest or runner summary line): Tier 1 8,465 passed, 1 skipped in 1,310.40 s (1800 s bound); Tier 3 part A shard 1/3 5,338 passed, 13 skipped, 2 xfailed in 1,411.62 s; shard 2/3 4,299 passed, 16 skipped, 2 xfailed in 1,308.73 s; shard 3/3 3,417 passed, 5 skipped in 660.00 s; part B shard 1/3 (walk file deselected) 14 passed in 1,332.59 s (74 % of its bound; re-run, `logs/gate3/tier3_B_1_without_walk.log`); shard 2/3 13 passed in 809.43 s; shard 3/3 9 passed in 463.79 s; walk file alone 4 passed in 1,104.99 s (31 % of its 3600 s bound); `npm test` passed in 18 s; e2e chunks in the table below; operator walks 3,322.81 s (1 passed, 5400 s bound) and 1,703.53 s (3 passed, 3600 s bound).

`npm run test:e2e` (186 isolated browser tests in the eight chunks (seven chunks on 2026-10-31, eight since 2026-11-06), was 173 on 2026-10-25; plus the 5 UI-change-only screenshot tests that Tier 3 no longer runs and the 6 "Not in any tier" tests; one server and workspace each, about 25-30 s per test on this
host; a single command was cut at 1800 s at test 61 of 179 on 2026-10-18, twice, idle host included) is run as
**eight documented chunks** (the full `--list` count was 179 on 2026-10-18, 234 on 2026-10-25 and is 247 on 2026-10-31, see below), each `timeout 1800 npm run test:e2e -- <args> > logs/e2e_chunk<N>.log 2>&1`. The runner
forwards spec paths, `--grep` and `--grep-invert`; chunks 1 and 2 split `dashboard.spec.js` by describe group, and
chunk 2 is the exact `--grep-invert` complement of chunk 1, so no test is dropped or run twice. Both chunks also leave
out the tests tagged `@not-in-tier` (the "Not in any tier" list below), which are skipped or `fixme`'d by design and
would otherwise make the strict runner fail the chunk.
**The runner's exit code is trustworthy (T-129).** `run_with_server.js` exits 0 only when every selected test ran and
passed cleanly: it exits non-zero for a failed or timed-out test, a test skipped or `fixme`'d at run time, a flaky pass,
a missing Playwright result, a run that attempted fewer tests than were selected, and an empty selection. A forced
non-zero exit prints an `Exit forced non-zero:` line. The check is `tests/test_e2e_runner_exit_code.py` (Tier 2). With
`E=tests/e2e` and `G1='Dashboard Navigation|Phase 6A Device Selectors|FFT frequency view|Focused spectrogram analysis|EEG emulator live display'` and `G2="$G1|@not-in-tier"`:

| Chunk | Arguments | Tests | Measured (latest first; 2026-11-25 gate on `cdd6c327`/`53391bb4`, then older) |
|---|---|---|---|
| 1 | `$E/dashboard.spec.js --grep "$G1" --grep-invert "@not-in-tier"` | 23 (was 25; 2 moved to "Not in any tier", 2026-10-25) | 803 s, 23/23 (2026-11-25 gate); was 826 s (with the 2) |
| 2 | `$E/dashboard.spec.js --grep-invert "$G2"` | 19 (2026-11-25 gate; was 24, and 28 before 4 moved to "Not in any tier", 2026-10-25) | 545 s, 19/19 (2026-11-25 gate); was 776 s (with the 4) |
| 3 | `offline_pages`, `phantom_impedance`, `pre_run_connect_both_devices`, `pre_run_d50_folded`, `pre_run_morning_after` (`.spec.js`) | 41 (2026-12-10 gate; 35 on the 2026-11-25 gate; was 42) | 1,040 s, 35/35 (2026-11-25 gate); was 1193 s |
| 4a | `pre_run_pair_recovery` | 14 (2026-12-10 gate; was 19) | 1,390 s, 19/19 (2026-11-25 gate, 77 % of the bound); was 1385 s (2026-11-06; was 1670 s as 28 tests with 4b's three specs, 1726 s on 2026-11-06 before the split) |
| 4b | `pre_run_purpose`, `pre_run_readiness_checklist`, `pre_run_rehearsal_panels`, `pre_run_step3_status`, `impedance_method_buttons`, `campaign_controls_d70` | 39 (`npx playwright test --list`, 2026-11-28; two new `pre_run_step3_status` tests, step 3b Choose SD file and the 10-minute recording block; was 37 on the 2026-11-25 gate; was 21 + 17 = 38, `campaign_controls_d70` placed 2026-11-16: 17 tests, 505 s alone) | 1,200 s, 39/39 (2026-11-28 gate); 1,159 s, 37/37 (2026-11-25 gate); was 674 s for the first five (2026-11-16, 21/21) + 505 s = about 1,180 s expected; not yet timed together |
| 5a | `protocol_page`, `protocol_signing_overlay`, `quest_headset_connect`, `run_page_shared_state`, `sandbox_webxr_controls`, `p9_campaign_panel` (placed 2026-11-19) (`research_export` removed 2026-11-16: see "Not in any tier") | 20 + 13 = 33 (`p9_campaign_panel`: 13 tests, placed 2026-11-19; was 23, minus the 3 skipped `research_export` tests) | 1,144 s, 33/33 (2026-11-25 gate); was 805 s for the first five (2026-11-06) + `p9_campaign_panel` unmeasured (estimate about 300-400 s) |
| 5b | `seals_overview`, `sequence_inspector`, `spectrogram_authoritative`, `vr_link_loss`, `diagnostic_sidebar_link`, `j9_pre_run_walk`, `j9_walk_unmocked`, `no_redraw_polled_panels`, `protocol_sd_row` | 22 (2026-11-25 gate; was 14 + 8 + 1 = 23, `no_redraw_polled_panels` and `protocol_sd_row` placed 2026-11-16) | 1,217 s, 22/22 (2026-11-25 gate); was 837 s for the first seven (2026-11-16, 14/14) + 373 s + 37 s = about 1,250 s expected; not yet timed together |
| 7 | `arm_page_feedback`, `operator_visible_text`, `radio_link_notice`, `side_panel_device_connect`, `p13_data_management_no_autoscan` (placed 2026-11-19), `pm224_tv_mode_off` (placed 2026-11-28), `pm228_button_state_colours` (placed 2026-11-28) | 34 (2026-12-10 gate; was 7 + 9 + 3 + 6 + 1 + 3 + 2 = 31; new chunk, 2026-11-16; `p13_data_management_no_autoscan`: 1 test, placed 2026-11-19; `pm224_tv_mode_off`: 3 tests, placed 2026-11-28, pm224) | 947 s, 31/31 (2026-11-28 gate, 53 % of the bound). Earlier on 2026-11-28: `pm224_tv_mode_off` alone 3/3 selected = passed in 99 s (`node tests/e2e/run_with_server.js tests/e2e/pm224_tv_mode_off.spec.js`, wall clock); chunk 7 not yet timed with it (expected about 860 s + 99 s, well under about 1,440 s). 2026-11-25 gate: the first run stopped after 7 of 8 attempted tests passed (260 s; 26 selected) on the D-84 operator-text defect, fixed by ac4349ba; re-run: 26 (re-run, see log; result to be added by the NCO); was 199 s + 361 s + 92 s + 178 s = about 830 s (each spec alone, 2026-11-16) + `p13_data_management_no_autoscan` **UNMEASURED** (estimate about 25-30 s) = about 860 s expected; not yet timed together |
| 6 | `analysis_report`, `arm_control`, `run_page_display_options`, `run_page_placement_confirmation`, `campaign_pause_after_run`, `idle_polling_gate` (placed 2026-11-19) | 38 (2026-12-10 gate; 33 on the 2026-11-25 gate; was written 26 + 8 = 34, see the 2026-11-19 note above; `idle_polling_gate`: 8 tests, placed 2026-11-19) (26 = `--list`, 2026-10-31: 1 + 9 + 3 + 7 + 6; was 13 on 2026-10-25 before `run_page_placement_confirmation` joined; the 6 `campaign_pause_after_run` tests added here) | 971 s, 33/33 (2026-11-25 gate); was 771 s for 26 tests (2026-11-06, release-candidate head 0cd09f07) and 273 s for 9 tests (2026-10-18) |
| 8 | `analysis_tv_campaign`, `freeze_card`, `unlock_card` (placed 2026-11-28; until then in no chunk and no list), `finish_campaign` (placed 2026-12-06, pm443/pm444 "Finish the campaign" panel, #836) | 7 (2026-12-10 gate; was written 1 + 2 + 2 + 1 = 6; first three: `npx playwright test --list`, 2026-11-28; `finish_campaign`: 1 test, **counted from the file, not yet timed**) | 153 s, 5/5 (2026-11-28 gate) for the first three; `finish_campaign` **UNMEASURED** (one stand-in-backed browser test, estimate about 30-60 s), so chunk 8 is expected at about 200-215 s, far under about 1,440 s; time it at the next gate. The spec is written but was NOT RUN on 2026-12-06. The chunk list is therefore ten chunks (1, 2, 3, 4a, 4b, 5a, 5b, 6, 7, 8), 270 tests on the 2026-12-10 gate (260 written before it); the "eight/nine chunks" wording above is older than chunks 7 and 8 |

**Measured 2026-12-10** (the 2026-12-10 gate, logs in the primary checkout's `logs/gate_20261210/s-gate/`; wall clock per command from its `gate_summary.txt`). e2e, selected = passed: chunk 1 23/23 in 778 s; 2 19/19 in 530 s; 3 41/41 in 1,166 s; 4a 14/14 in 748 s; 4b 39/39 in 1,203 s; 5a 33/33 in 1,081 s; 5b 22/22 in 1,163 s; 6 38/38 in 1,123 s (re-run after the front-end fix, `s-fe`); 7 34/34 in 1,119 s; 8 7/7 in 205 s (209 s on the `s-fe` re-run): 23 + 19 + 41 + 14 + 39 + 33 + 22 + 38 + 34 + 7 = **270** in the ten chunks. Tier 2 parts 1/3 1,719 s, 2/3 cut at 1,800 s twice and 1,888 s under a longer bound, 3/3 978 s; Tier 3 part A shards 1/3 1,763 s, 2/3 cut at 1,800 s and 1,893 s under a longer bound, 3/3 952 s; hence the five-way split above.

**Measured 2026-11-28** (gate on the verify tree `28b974db`, which is `453ad96e` plus a configuration-only commit; times are the gate script's wall clock per command; each run once unless stated). e2e, selected = passed in every chunk: chunk 1 23/23 in 796 s; 2 19/19 in 536 s; 3 35/35 in 1,018 s; 4a 19/19 in 1,377 s (77 % of the bound); 4b 39/39 in 1,200 s; 5a 33/33 in 1,116 s; 5b 22/22 in 1,188 s; 6 33/33 in 958 s; 7 31/31 in 947 s; 8 5/5 in 153 s (ten chunks, 259 tests); `pm224_shipped_default` 1/1 in 43 s; UI screenshots 5/5 in 146 s. `npm test` 943/943 in 22 s. Tier 1 8,472 passed, 1 skipped in 1,376 s (76 % of its bound). Tier 3 part A with the documented command: shard 1/3 5,465 passed, 13 skipped, 2 xfailed in 1,541 s (86 % of its bound); 2/3 4,410 passed, 16 skipped, 2 xfailed in 1,440 s; 3/3 3,469 passed, 5 skipped in 780 s. Part B: shard 1/3 (walk file deselected) 16 passed in 1,352 s; 2/3 13 in 797 s; 3/3 9 in 452 s; walk file 4 in 1,102 s. Operator walks: command 1 1 passed in 3,318 s (5400 s bound); command 2 3 passed in 1,699 s (3600 s bound); command 3 1 passed in 63 s. Tier 1, part B and the walks ran with `-o tmp_path_retention_policy=failed` (disk space); part A's recorded results above do not (its first pass with that option failed one test, T-502). `data_library_layout.spec.js` (not part of Tier 3): all 4 passed their assertions with `--keep-going`, runner result 3/4 (T-501).

**Measured 2026-11-06** (release-candidate head 0cd09f07, seven chunks as then split, all green, selected = passed per
chunk, from the runner's own `Isolated browser result` line): chunk 1 23/23 in 805 s; chunk 2 24/24 in 700 s; chunk 3
42/42 in 1,219 s; chunk 4a (28 tests) in 1,726 s, 96 % of its 1800 s bound; chunk 4b 7/7 in 197 s; chunk 5 (36 tests) in
1,568 s, 87 %; chunk 6 26/26 in 771 s.

**No e2e chunk may take more than about 80 % of its 1800 s bound (about 1,440 s)** (PM ruling, 2026-11-06). Old 4a and old 5
were over it, so they were split the same day without changing any spec, test or marker: old 4a became **4a**
(`pre_run_pair_recovery`, the 19 slow pair-recovery tests, about 70 s each) and the other three of its specs joined
**4b**; old 5 became **5a** and **5b** (its spec list cut after `sandbox_webxr_controls`, order kept). The split used
per-test durations from the 2026-11-06 logs. Each changed chunk was then run once on its own with
`node tests/e2e/run_with_server.js <specs> > logs/e2e_chunk<N>.log 2>&1` under `timeout 1800` (the command
`npm run test:e2e` runs), on the shared host with another job running (load average about 2): **4a 19/19 in 1,385 s (77 %)**,
4b 16/16 in 547 s, 5a 23/23 in 805 s, 5b 13/13 in 769 s. These are single observed runs, not guarantees; 4a is now the
thinnest margin in Tier 3 e2e and the one to watch (pair recovery cannot be split by file, only by moving tests). The
chunk list is now **eight chunks** (1, 2, 3, 4a, 4b, 5a, 5b, 6), each spec file in exactly one chunk.

Counts by `npx playwright test --list --project=chromium` on 2026-10-31 (worktree `placement-confirm-20261031`):
23 + 24 + 42 + 19 + 16 + 23 + 13 + 26 = **186** in the eight chunks (same 186 as the earlier 23 + 24 + 42 + 28 + 7 + 36 + 26 split; `campaign_pause_after_run`, 6 tests, is in chunk 6). The full `--list` is **245** (247 until P6 deleted two of the "Not in any tier" tests, 2026-11-10):
186 + 4 "Not in any tier" + 5 UI-change-only screenshots + 51 tests in seven specs that were in no chunk until 2026-11-16.
**Placed 2026-11-19** (PM ruling; `[DOCS]` edit, nothing run): `tests/e2e/idle_polling_gate.spec.js` (8 tests) and `tests/e2e/p9_campaign_panel.spec.js` (13 tests: 11 written out plus 2 from a two-case loop) were in no chunk (found by `git grep` of this page for each spec name, 0 hits each). `p9_campaign_panel` joins chunk 5a (805 s + about 300-400 s) and `idle_polling_gate` joins chunk 6 (771 s + about 200-250 s); chunks 1 and 2 cannot take other specs (see the warning below), 4a and 3 are near full, and 4b/5b/7 carry expected sums of about 830-1,250 s. **Both spec times are UNMEASURED** (estimates from the test counts at about 25-30 s per test, not from any run); chunk 5a and chunk 6 are therefore **UNMEASURED** and must be timed at the next gate, and moved if either passes about 1,440 s. The e2e total in the chunks becomes 186 + 21 = 207 plus the earlier placements. Ledger T-375. Two more specs found in no chunk and in no list are now placed (PM ruling, 2026-11-19, same ledger row): `p13_data_management_no_autoscan.spec.js` (1 test) joins **chunk 7**, the chunk with the most headroom (about 830 s expected, against about 1,000 s for chunk 6 and about 1,150-1,250 s for 4b, 5a and 5b), with an **UNMEASURED** estimate of about 25-30 s, so chunk 7 is about 860 s expected and nowhere near about 1,440 s; `data_library_layout.spec.js` (4 tests) goes on the UI-change-only list below, not into a chunk. The count of tests in the chunks therefore rises by 1 (chunk 7: 25 to 26).

**Placed 2026-11-16** (PM, issue #588: they are exactly the specs #664 touched): `campaign_controls_d70` (17 tests, not 16) joined chunk 4b; `no_redraw_polled_panels` (8) and `protocol_sd_row` (1) joined chunk 5b; `arm_page_feedback` (7), `operator_visible_text` (9), `radio_link_notice` (3) and `side_panel_device_connect` (6) form the new **chunk 7**. All seven passed 51/51 on 9bf40811 with the runner (`run_with_server.js`), each spec on its own, in 199 / 505 / 373 / 361 / 37 / 92 / 178 s. The chunks they joined are not yet timed together; the sums above are expected values, to be replaced by the next full Tier 3. Chunks are now nine (1, 2, 3, 4a, 4b, 5a, 5b, 6, 7); CLAUDE.md §8 still says eight and needs its own edit by `[AGENT-SYSTEMS]`. ⚠️ Chunks 1 and 2 must not take other specs: they pass `--grep`, which would filter them. Ledger T-137. Report **selected vs passed per
chunk**; a chunk cut at the bound reports the last passed test from its log. A spec added later must be added to a
chunk (re-run the `--list` count). Chunk 4a is the slowest (1,385 s on 2026-11-06); keep every chunk under about 80 % of its bound.

**The shipped default, both start options off (2026-11-28, pm224 review F4).** `pm224_shipped_default.spec.js` (1 test)
runs the real pages against a real isolated server started with neither option and with no page stand-ins. It is part of
Tier 3 as its own command, because every chunk runs with both options on (it fails by design there):
`EEG_TV_MODE=0 EEG_ALLOW_FREEZE=0 timeout 1800 npm run test:e2e -- tests/e2e/pm224_shipped_default.spec.js > logs/e2e_shipped_default.log 2>&1`.

**UI-change-only list (not part of Tier 3).** `tests/e2e/pre_run_step3_screenshots.spec.js` (5 tests) renders
Pre-run step 3 for visual capture. It is run, on its own, only by a PR that changes the Pre-run step 3 UI
(`static/` pre-run files) or its styling, and it is not required at the checkpoint, before a rig session or
at the freeze: `pre_run_step3_status.spec.js` (chunk 4b) keeps the functional step 3 coverage in Tier 3. Command:
`timeout 1800 npm run test:e2e -- tests/e2e/pre_run_step3_screenshots.spec.js > logs/e2e_ui_screens.log 2>&1`.
`tests/e2e/data_library_layout.spec.js` (4 tests; listed 2026-11-19) is also on this list: it rewrites tracked PNGs under `docs/coordination/ui_preview_20261114/` every time it runs, so a Tier 3 run would leave the working tree dirty. It is run, on its own, only by a PR that changes the Data library layout or its styling. Command: `timeout 1800 npm run test:e2e -- tests/e2e/data_library_layout.spec.js > logs/e2e_data_library_layout.log 2>&1`, then restore the PNGs with `git checkout -- docs/coordination/ui_preview_20261114` unless the PR means to update them. ⚠️ As written this command cannot exit 0 when it rewrites an image: the runner refuses a test that changes a tracked file and stops there (2026-11-28; T-501). Until that is fixed, add `--keep-going` and read each test's own result.
Add other screenshot-only specs here, never to a chunk. Moving a spec between this list and the chunks is a
tier change and needs QA review.

**Not in any tier (skipped or `fixme`'d by design; 2026-10-25; P6, 2026-11-10, deleted two).** These four `dashboard.spec.js` tests carry the
Playwright tag `@not-in-tier` and are left out of chunks 1 and 2 by `--grep-invert`. They are not run at Tier 3,
before a rig session or at the freeze. Each has a ledger row; a test leaves this list only by being rewritten or
deleted (D-28), never by weakening the runner.

**Also not in any tier while the Research data export card is hidden (human researcher, 2026-11-14):** the three tests in `tests/e2e/research_export.spec.js` are `test.skip`ped in the file (beta feature, future work; the card is kept inert in a `<template>`; `data_library_layout.spec.js` asserts it is hidden). The runner's T-129 rule makes any run-time skip exit non-zero and stops the chunk, so the spec was taken out of chunk 5a on 2026-11-16 (found on the Tier 3 e2e of 9bf40811: chunk 5a stopped at that spec, 12 of 13 attempted). Chunk 5a is now 20 tests and ran 20/20 on 9bf40811. The spec returns to chunk 5a when the card returns to the page and the `test.skip` calls are removed.

| Test (`tests/e2e/dashboard.spec.js`) | Why it is not in a tier | How to run it on purpose | Ledger |
|---|---|---|---|
| `T-025 hardware-inert startup` | Env-gated: a 31 s passive-startup check, skipped unless `EEG_E2E_T025_HARDWARE_HERMETICITY=1` | `EEG_E2E_T025_HARDWARE_HERMETICITY=1 timeout 1800 npm run test:e2e -- tests/e2e/dashboard.spec.js --grep "T-025 hardware-inert startup" > logs/e2e_t025.log 2>&1` | T-131 |
| `maintains bounded Flightdeck owners for five minutes` | Env-gated: a five-minute soak, skipped unless `EEG_E2E_LONG_STABILITY=1` | `EEG_E2E_LONG_STABILITY=1 timeout 1800 npm run test:e2e -- tests/e2e/dashboard.spec.js --grep "bounded Flightdeck owners for five minutes" > logs/e2e_long_stability.log 2>&1` | T-132 |
| `investigator validation integration keeps stale software as a warning while hardware remains runnable` | `fixme`: drove the refresh-settling controls (retired by D-43, hidden by J8a #270, deleted with Workflow 5 in P6); P6 retargeted it at the timing card, not yet run | Not yet run since the retarget; `--grep "@not-in-tier"` lists it | T-133 |
| `phantom manual-import disclosure shows the v2 scan schema id` | `fixme`: the manual-import disclosure is hidden since J8a (#270); needs a decision on where the schema id is shown, or deletion | Cannot pass as written; `--grep "@not-in-tier"` lists it | T-135 |

List them with `npx playwright test --list --project=chromium tests/e2e/dashboard.spec.js --grep "@not-in-tier"` (4; the settling-approval test, T-134, and the guided settling start test, T-136, were deleted with Workflow 5 in P6).
Chunks 1 + 2 + this list = 23 + 24 + 4 = 51 = the whole of `dashboard.spec.js`, with no test in two places
(checked 2026-10-25 by diffing the three `--list` outputs against the full spec list).

**Parallelism trial (2026-10-18).** `pytest-xdist` is not installed in the pinned `.venv` and the lock files
are frozen, so pytest stays serial. For e2e, Playwright's `--workers` has no effect through `npm run test:e2e`:
the runner (`tests/e2e/run_with_server.js`) starts a fresh server and workspace per test and invokes Playwright
once per test, so every invocation has exactly one test. The runner therefore got an opt-in `--jobs=N`
(default 1, capped at 3) that overlaps N whole isolated tests (own port, server, workspace, storage each).
Chunk 6 (9 tests): serial 282 s, `--jobs=2` 227 s and 229 s (both green), `--jobs=3` 218 s but one case failed to
start its server within the runner's 30 s readiness window and aborted the run. Chunk 4b (7 tests):
serial 199 s, `--jobs=2` 172 s. `--jobs` is **not** used in the chunk commands: only the two smallest chunks
could be timed inside a foreground command, the required two full green e2e sets were not run, and 3 jobs
showed a start-up flake. The cost is mostly per-test server start and fixture seeding (about 25 s each), not
the browser steps (6-19 s each).

## Test policy: what runs when

**Do not add `-o tmp_path_retention_policy=failed` to any tier command or gate script.** A passing test's
temporary folder is removed and its name reused by the next parameter case, so tests that keep state per
folder inside one process then fail (T-502; again on 2026-11-29, `tests/test_sd_scan_exclusion.py`).
Free disk space before the run instead.

- **Every PR** runs Tier 1 and Tier 2 (and `npm test` if front-end code changed) plus the tests that cover
  what it touches (the owning module's tests; the matching e2e specs for a UI change, including the
  UI-change-only list above when the Pre-run step 3 UI changed).
- **The full Tier 3** (part A as five shards, part B, `npm test`, the ten e2e chunks) runs **once per batch of merged
  work, before a rig session, and at the freeze** - not on every PR.
- Tier 4 is unchanged: never implied by any of the above.
- This is a scheduling rule only. No marker, threshold or test is changed by it, and a PR that touches
  safety or scientific code still needs the full coverage its reviewer asks for.

## Pre-session operator-walk gate (separate from Tier 3; owned by `[QA]`)

Added 2026-10-19 after the first real-rig Run start was refused ("Select and confirm an acquisition purpose before
starting Experiment 1.") although Arm had passed: no emulator suite walked the operator's real sequence. This is a
**standing release gate**: it must pass before **any** rig/hardware session is released, in addition to the Tier 3
rule above.

The gate is **one command per test file**, three since 2026-11-28 (see "Command 3" below; two from T-145, 2026-10-30: the single `-m operator_walk` command had measured
1751 s against the 1800 s bound, a 3% margin; the walk spends its time in real, unshortenable Run timing, so the gate
is split rather than weakened). **All of them must pass** before a session is released; each has its own timeout (command 1
`timeout 5400` since 2026-11-23, command 2 `timeout 3600` since 2026-11-23; see the 2026-11-13 note and the 2026-11-23 note below), its own `--basetemp` and its own captured log. Measured 2026-11-18 on the Phase 7 step (b) head (Start and Resume only, real pre-run checks at every Start and Run): command 1 took 2,495 s and 2,500 s in two runs (69 % of its 3600 s bound; the pre-run checks themselves took 0.4 s in total over the walk's three Start/Run calls, so the time is the walk's real Run timing, not a check); command 2 took 883 s:

```
timeout 5400 .venv/bin/python -m pytest -p no:cacheprovider --basetemp=.t_ow1 -m operator_walk tests/test_operator_walk_gate.py > logs/operator_walk_1.log 2>&1
timeout 3600 .venv/bin/python -m pytest -p no:cacheprovider --basetemp=.t_ow2 -m operator_walk tests/test_operator_walk_d70.py  > logs/operator_walk_2.log 2>&1
timeout 1800 .venv/bin/python -m pytest -p no:cacheprovider --basetemp=.t_ow3 -m operator_walk tests/test_tv_mode_off_main_walk.py > logs/operator_walk_3.log 2>&1
```

**Command 3 (2026-11-28, the human researcher's ruling, issue #588 pm224 item 4 (d): "a NO-FLAG Preparation -> Sign ->
Freeze -> Main walk in the gate").** The gate is now **three commands**; all three must pass. Command 3 is the one test
in `tests/test_tv_mode_off_main_walk.py` (see the bullet below). Measured 2026-11-28 on the pm224 batch head
(`b1a24e19` plus the local impedance-pin commit), exactly the command above: **1 passed in 64.04 s, rc=0** (about 4 % of
its 1800 s bound; logs/operator_walk_3.log in the walk-lane worktree); an earlier passing run of the same test took 63.54 s.
`--collect-only -q -m operator_walk` on the same head: **5 selected of 13,349 collected** (was 4):
`test_operator_walk_hardware_system_test`, the three `test_walk_d70_*` and
`test_no_flag_walk_preparation_sign_freeze_from_development_main`; the three commands together select exactly these 5.
The test is deselected from Tier 2 and Tier 3 like the other walks (`-m "not hardware and not milestone"` on the file:
0 selected, 1 deselected), so no Tier 2 or Tier 3 count changes. `CLAUDE.md` §8 and the D-84 short check there name all
three commands (v0.32).

**Command 2 gained walk (d) on 2026-12-04** (PM pm352): `test_walk_d70_stop_run_route_releases_board_then_connect_confirm_resume`
presses the route behind the operator's Stop button (`POST /api/campaign/stop-run`; walks (a)-(c) press
`/api/campaign/abort`): Stop during a recording releases the EEG board at once (D-163 / pm343) -> Connect both devices ->
placement confirmation -> Resume -> the Run is recorded again as a second attempt. It takes command 2 to four
`test_walk_d70_*` tests and the gate to **6** `operator_walk` tests (the counts in the paragraph above are the
2026-11-28 ones). Measured run alone: 1 passed in 41.71 s; command 2 as a whole has not been re-timed with it.

Before 2026-11-28 the two commands selected exactly the four tests the single `-m operator_walk` command selected. A new
`operator_walk`-marked test in any other file must be added to one of these commands (or get its own).

- **What it covers** (`tests/test_operator_walk_gate.py`, one isolated throwaway-workspace server, emulators only,
  the same HTTP routes the pages call): Connect both devices, quality-limits press, headset response check, sign
  (any typed name), start 1 Run (the Start runs the pre-run checks) and let it finish, start a 2-Run campaign and let
  it finish, Disconnect; at the
  end both campaigns complete, the Run records carry the acquisition purpose mapped from the frozen pre-run purpose
  (`hardware_system_test` -> `TECHNICAL_VALIDATION`), and Disconnect restores the headset. It never presses
  `POST /api/acquisition/purpose/select`, which no page does. **Start and Resume only (B phase 7b, PM ruling):** the
  walk's client (`tests/prerun_walk_driver.py` `StartOnlyClient`) fails the walk on `POST /api/arm/restart`,
  `POST /api/arm/resume` or a `POST /api/arm` with no campaign paused, as the page has no Arm step
  (`tests/test_operator_walk_start_only.py`, a plain Tier 2 test, pins it).
- **D-70 extension** (`tests/test_operator_walk_d70.py`, T-107; same seam, same no-real-ADB guard, one server per walk):
  (a) Stop during a Run -> campaign paused, the interrupted Run kept as superseded -> Resume (the page's Resume:
  `POST /api/arm` while paused, every pre-run check) -> the campaign completes at "Run 1 of 1"; (b) a paused campaign
  -> End campaign -> state `ended` -> a new Start begins a fresh campaign; (c) a stale pre-D-70 paused campaign (no
  `frozen_identity`) -> Resume refused with the plain "end it" message -> End campaign works.
- **Marker `operator_walk`** (registered in `pytest.ini`). `conftest.py` deselects it unless the `-m` expression names
  `operator_walk`, so it is **not** part of Tier 2, Tier 3 part A or part B, or a bare `pytest`; those counts are
  unchanged by it. It is also not Tier 4.
- **Expected duration:** about 10 s to the first failure on the 2026-10-19 base (measured); a fully green walk runs two campaigns at real Run
  timing (no accelerated clock is allowed on the hardware-source path), so expect minutes, not seconds; the 5400 s bound applies to gate command 1 (3600 s since 2026-11-13, see below; 5400 s since 2026-11-23: with the walk starting 2-Run campaigns it measured 3,343 s on 2026-11-23, 93 % of 3600 s) and the 3600 s bound to gate command 2 (since 2026-11-23: its three tests, starting 2-Run campaigns, measured 1,710 s on 2026-11-23, 95 % of the former 1800 s bound). Measured green 2026-10-22: the original walk alone 1268 s, the D-70 extension about 480 s, the whole `-m operator_walk` set 1751 s, which is close to the 1800 s bound; split the command by file if it grows. **Measured green 2026-11-06** (head 599dddc2, after the STUB-15 harness fix): gate command 1 (`tests/test_operator_walk_gate.py`) **1,501.80 s, 83 % of its 1800 s bound**; gate command 2 (`tests/test_operator_walk_d70.py`, 3 tests) 552.99 s. **Measured 2026-11-13 (R-05b, after PR #632):** the walk's block dwell had to be raised from 0.5 s to 4.0 s (`WALK_BLOCK_DWELL_S` in `tests/prerun_walk_rig.py`; the real page needs 256 frames before it sends an in-window callback chunk), so gate command 1 now measures **2,504 s** (call 2,500.8 s; run alone, passed, rc=0; log `logs/walk1_diag_3600.log` in the R-05b worktree), above the old 1800 s bound (previous measurement 1,501.80 s). Command 1 therefore runs under **`timeout 3600`** instead of `timeout 1800`; command 2 keeps `timeout 1800` (previous 552.99 s; no clean full pass at the 4 s dwell is recorded yet: the post-fix run showed 3 passed and 1 session-guard teardown error, so it is to be re-measured in the final gate). No tier marker or coverage changed. Command 1 is one test whose time is real, unshortenable Run timing, so it cannot be split by file; a loaded host could cut it at the bound, in which case the report names the last step passed from `logs/operator_walk_1.log` and the gate is re-run on a quiet host, never waived.
- **No-flag walk** (`tests/test_tv_mode_off_main_walk.py`, command 3, pm224): the shipped defaults, TV mode off
  (`--tv-mode` not given) for the whole walk and `--allow-freeze` off except the one freeze press (both through the
  test-only `override_for_tests`; the test-wide default in `conftest.py` is both ON). From an empty workspace in phase
  `development` that never books a technical-validation Run, through the pages' routes: Preparation (purpose
  `hardware_system_test`, shown as "Preparation (rig check)"; Connect both devices; the limits press, contact check and
  recording in one press; the REAL 25 s Cyton-Daisy timing recording and its SD re-check; the headset response check),
  a Main-scoped Sign, a TV campaign Start refused 409 `tv_mode_required` with nothing booked, the freeze press refused
  409 `freeze_not_enabled_this_session` writing nothing (the preview says `freeze_allowed: false` and lists only that
  refusal), then the freeze straight from `development`, then Main Start of a planned 2-Run Main to "Run 1 of 2"
  `acquiring`, Stop this Run now, End. `tv_mode` is asserted `false` on the shared-state, campaign-status, freeze-preview,
  Main-readiness and server-mode bodies, and the TV Start is the only press refused for TV mode. Stood in: the rig
  (`tests/prerun_walk_rig.py`), the operator walk's emulated headset, and `WALK_MAIN_STUBS` of the Main page-route walk
  (STUB-6 timing verdict after the real recording, STUB-20 raw Wireless interval, STUB-9c, 17, 18, 19, SEAM-1..4), plus
  STUB-24 (the 8-Run Main minimum lowered to 2 in-process). Signer: the driver's `SIGNER` ("Testing 123"). Full Runs are
  not collected (a Main Run takes about 13.5 min on the rig).
- Not covered: the `rehearsal` purpose (the campaign route accepts only `hardware_system_test` and `main`), the real
  electrode scan, ADB and the 30 s recording (named stubs in `tests/prerun_walk_rig.py`).

Tier 3 contains the complete non-hardware Python suite except explicit milestone work and compact structurally complete virtual integration (part A + part B above). Frontend/scaling and isolated Chromium are run as separately named release gates. The "six minutes" figure that used to stand here is stale (see the measured note below); the 1800 s bound per command is the number to rely on, and budgets remain observational.

⚠️ **Measured ~42 minutes on 2026-09-07**: pytest 1233.7 s (20 m 34 s, 2,353 of 2,354 items) plus
`npm run test:e2e` 1276 s (21 m 16 s, 63 browser cases), with `npm test` a few seconds. The e2e half
is roughly equal to the pytest half. Tier 3's pytest portion is only ~8 s longer than Tier 2's,
because the two selections differ by 9 tests.

⚠️ **Linux-host note (session 5 housekeeping, 2026-09-19; default changed 2026-11-07): `start.sh` and
`start.ps1` now start uvicorn WITHOUT `--reload` unless `EEG_RELOAD=1` (or `true`/`yes`/`on`) is set;
`EEG_RELOAD=0` is still accepted and means the same as unset.** With reload on (dev mode only), any file
write under the repo tree that isn't in `reload_excludes` — including the app's own log writes under
`logs/` — can trigger uvicorn to restart the server mid-session, dropping in-memory state and any open
connection. `start.sh`'s `reload_excludes` (and `start.ps1`'s equivalent list) now also exclude
`logs/*`, `logs/**` and `*.log`, so ordinary log writes no longer cause a reload; a lane that starts the
app under Tier 3 e2e work, a hardware drill, or any other run where a mid-session restart would be
disruptive must not set `EEG_RELOAD=1` (and may pass `start.ps1 -NoReload` on Windows) rather than
relying on the exclude list alone, since the exclude list can only cover paths this document and
`start.sh`/`start.ps1` already know about.

## Tier 4 — milestone only

Tier 4 owns the explicit full 24-Run campaign, the exact production 10,000-permutation schedule, and production-shaped complete-chain restart/reuse rehearsal. It is never implied by `pytest`, Tier 2, or Tier 3. Launching a milestone campaign requires an explicit workspace identity and separate operator authority.

⚠️ **Corrected 2026-09-07.** This paragraph previously described
`test_complete_pipeline_test_workflow_and_restart_reuse` — a production-shaped single-Run full-chain
test marked `slow` + `milestone`, approximately 98 seconds — as the current milestone test. **That
test was deleted on 2026-08-15** in `17e1a5e9` ("refactor: retire sealed legacy pipeline") along with
`tests/test_pipeline_workflow.py`. It was the only test in the repository carrying `slow`.

The sole `milestone`-marked test today is
`tests/test_testing_failures_and_tiers.py::test_exact_production_10000_permutation_schedule_milestone`,
which pins the exact production permutation schedule. The full-chain, restart and reuse behaviour the
deleted test covered remains covered by compact service-level tests in Tier 3 (verified 2026-09-07
across `test_testing_campaign.py`, `test_main_operational_qc_finalization.py`,
`test_refresh_settling_collector.py` and others) — **no coverage was lost when that file was
deleted.** However, a comparable ~94-second single-Run synthetic full-chain test now runs in **Tier
1** rather than at milestone; see the proposal document referenced above.

The exact release-candidate commands require a new identity and explicit marking:

```powershell
.\.venv\Scripts\python.exe -m eeg.testing campaign --clock virtual --release-candidate --confirm-full-campaign --workspace-id <new-release-candidate-identity>
.\.venv\Scripts\python.exe -m eeg.testing --workspace-root local_review/synthetic-harness/<new-release-candidate-identity> create-milestone <new-release-candidate-identity>
.\.venv\Scripts\python.exe -m eeg.testing --workspace-root local_review/synthetic-harness/<new-release-candidate-identity> verify-milestone <new-release-candidate-identity> --no-write
```

**Since P10 (2026-11-10, inventory cluster 6) every synthetic Run takes the refresh-managed path.**
The synthetic runtime (`eeg/testing/synthetic_runtime.py`) runs each Run on the same managed WHITE
boundary structure on the non-formal policy (0.5 s post-restoration settling, synthetic evidence:
the emulator policy `synthetic_test_strict`, the real `QuestRefreshCoordinator`, a synthetic Quest
with no headset); not the Main refresh-adherence procedure or its approved settling. The old
non-managed BLACK boundary no longer exists. So a Tier 4 campaign now writes
96 refresh-verification results per Run under `quest_refresh/`, every boundary is WHITE, and the
boundary lengths are the measured managed ones (about the non-formal post-restoration settling,
0.5 s, plus verification on the virtual clock) rather than the old fixed transition time; the
campaign's duration and disk use differ from the pre-P10 figures and must be re-measured on the
first post-P10 Tier 4 run.

The milestone validator requires the release-candidate label, synthetic/non-production firewalls, all 24 frozen slots, all 12 two-Run reversal pairs, exact extraction and Run features, verified saved analysis/report outputs, the exact 10,000-permutation schedule, expectation pass, verified protected-result reuse, and zero formal-slot effect. Reduced permutations cannot satisfy Tier 4.

`resume <workspace-id>` of a release-candidate campaign (like `create-milestone` and `verify-milestone`, shown above) also needs `--workspace-root local_review/synthetic-harness/<id>`: without it the command falls back to the live `.w` (`eeg/testing/__main__.py`, `_resolve_workspace_root`). The harness lowercases the identity when it builds the throwaway path (`eeg/testing/synthetic_harness.py`, `throwaway_workspace_root`), so use the lowercased id in the path. There is no separate `report` subcommand; the report is produced by the campaign itself, and `build-release-validation` takes `--workspace` (see below).

After operator review, build and verify the compact internal validation record:

```powershell
.\.venv\Scripts\python.exe -m eeg.testing build-release-validation --workspace <workspace-path> --authority <small-authority-json> --output <capsule-directory>
.\.venv\Scripts\python.exe -m eeg.testing verify-release-validation --capsule <capsule-directory> --no-write
```

Full Tier 4 regeneration is storage intensive. Capsule verification is portable,
read-only, and does not require the expanded workspace. This process is an
internal software-quality check, not an external certification.

## Obsolete-test replacement

Tests that own retired Diagnostic DOM, capitalization, compatibility endpoints, or duplicate renderers are replaced by current contract tests. No safety/scientific test is removed solely for runtime: obsolete selectors are rewritten against the current owner. Each browser case uses a unique server, port, workspace/registry root and clean storage state, and teardown verifies exact-root deletion plus no new tracked artifact.

## Marker census — a standing check, not a one-time report

The 2026-09-07 proposal (`docs/coordination/TEST_TIER_BUDGET_AND_SLOW_MARKER_PROPOSAL_2026-09-07.md`)
found that tiers had drifted invisibly: a full-chain test moved from `tier1` to Tier 4 and back into
`tier1` purely as a side effect of one file being deleted and another created (§3 of that document),
never as a marker edit a diff review would catch. Reading diffs cannot catch this; a marker count can,
and it takes about two seconds. Run this at every checkpoint review and whenever a test file is added,
deleted, or replaced:

```bash
for m in tier1 slow tier3 milestone hardware performance; do
  .venv/bin/python -m pytest -p no:cacheprovider --basetemp=.tqa -q --collect-only -m "$m" 2>/dev/null | tail -1
done
rm -rf .tqa
```

Measured immediately after the 2026-09-08 re-marking (proposal P1, P3–P6 applied; P2 referred to
`[SOFTWARE]`, see above): `tier1` 373, `slow` 5, `tier3` 9, `milestone` 1, `hardware` 0,
`performance` 1, out of 2,484 collected — the suite grew by 130 items since 2026-09-07 from other
lanes' unrelated work; the re-marking itself moved `tier1` by exactly −1 (374 → 373, confirmed by
diffing the count against the pre-remarking tree) and `slow` by exactly +5 (0 → 5). **The invariant to
check at the next review is the delta, not the absolute count**, since the suite keeps growing: `slow`
must not fall back toward 0, and `tier1` should track changed-module-sized tests rather than jump by
tens of seconds' worth of full-chain work. If `slow` reads 0 again, the re-marking was reverted or a
replaced file silently dropped it. If `tier1` jumps sharply, check whether it arrived by an explicit
marker edit or by a file being deleted and replaced (the blind spot this check exists for). `hardware`
must stay 0 while all hardware access remains `[LOCAL]`-only and everything else is emulated; the day
a real test needs a device, it must be marked `hardware` before it is marked anything else.

## Private development snapshot gate

The private development snapshot gate asks whether current source is safe to
share privately and whether the supported development workflow basically
functions. It is not the final software-validation, hardware-validation,
scientific-readiness, or preregistration-freeze gate.

The gate consists of repository hygiene and secret checks; `git diff --check`;
Python import/compile checks; focused tests for changed code, authority,
file-management, current reporting, and the deterministic synthetic report
fixture; `npm test` plus JavaScript syntax checks; and the focused isolated
Chromium ordinary-analysis/report workflow. Broader Python and Chromium suites
are run when practical. Their timing budgets are observational: a timeout with
no assertion failure is recorded as runtime information, while every actual
failure is classified and reconciled.

Development report checks use a fresh temporary output and remove it after
inspection. Large immutable evidence packages are not required by this gate;
they belong to the later explicitly authorized software/hardware validation and
preregistration freeze.

## Timing reports

Use the audit profiler only with an explicit destination:

```powershell
.\.venv\Scripts\python.exe scripts\profile_test_runtime.py --output <explicit.json> -- -p no:cacheprovider --basetemp=.t -m "not hardware and not milestone"
```

Budgets are observational. A shared machine exceeding a budget does not by itself fail tests. No persistent verification cache, scientific-result cache, or production-policy shortcut is used.
