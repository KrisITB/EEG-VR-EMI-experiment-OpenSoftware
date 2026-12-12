# Experiment 1 statistical-method validation

## Decision and status

The investigator-fixed primary method is a one-sided one-sample t test of the
24 independent Run-level active-minus-collision-safe-control differences for
each pathway and component. The SD/Wireless conjunction is
`max(p_SD, p_Wireless)`. Holm adjustment is performed separately in the four
H1, four H2, and four H3 component families. Simulation detection rates were
not used to select or alter this method.

`RUN_LEVEL_PRIMARY_VALIDATION = PASS`

The production roles are:

- `PRIMARY = RUN_LEVEL_PARAMETRIC`
- `ROBUSTNESS = RUN_LEVEL_WILCOXON_HODGES_LEHMANN_H1_H2_H3`
- `LMM = SENSITIVITY_ONLY`
- `RM_ANOVA = H1_SUPPORTING`
- `FRIEDMAN = H1_SUPPORTING`
- `CLUSTER_FDR = SUPPORTING_EXPLORATORY`

## Generator and reproducibility

The independent generator is
`experiment1_analysis_ready_known_truth_generator.v1` in
`eeg/testing/statistical_method_validation.py`. It uses the exact frozen 24
Run allocation sequences and generates epoch responses before calling any
candidate estimator. Baseline parameters are -15 dB, Wireless offset -0.65 dB,
Run SD 0.90 dB, Run×Condition SD 0.32 dB,
Run×Stream×Condition SD 0.22 dB, shared-epoch SD 0.75 dB, stream residual SD
0.45 dB, and time slope 0.025 dB/min. Every scenario override is explicit in
the source.

The root seed is `2026081601`. Child seeds use the first little-endian unsigned
64 bits of SHA-256 over stable identities including scope, scenario,
repetition, component, and heterogeneity. Python's randomized `hash()` is not
used. The representative control geometries are `condition_72_h2` (one),
`condition_80_h3` (two), and `condition_72_h1` (three); the global Holm stage
uses all 12 current components.

Validation source commit:
`fc409bbf35ef7452026e2d3e4565f6cdffd4cff0`. Production migration source
commit: `ba422265cab802755b9ab91f98ba1e4980394def`. Runtime identity: Python
3.13.7, NumPy 2.4.6, SciPy 1.18.0, pandas 3.0.3, and statsmodels 0.14.6.

## Stages and fixed acceptance gates

- Stage 0: deterministic known answers, exact-zero limits, conjunction, Holm
  isolation, missing/nonfinite authority, and frozen time-balance checks.
- Stage 1: 25 repetitions for all scenarios, both heterogeneity cases where
  relevant, and all representative control counts. No catastrophic failure
  occurred.
- Stage 2: 100 repetitions for broad t/Wilcoxon behavior and 25 repetitions
  for each critical LMM diagnostic configuration.
- Stage 3: 300 repetitions for the prespecified primary calibration gates.
- Stage 4: 200 all-12 global-null repetitions for the three Holm families.

The pre-D-78 gates were null or partial-null pathway/joint Type-I ≤0.08;
ordinary CI coverage ≥0.92; S1/S2 absolute bias ≤0.05 dB; 100% near-zero
positive evaluability; strong-drift-null joint Type-I ≤0.08; exact-zero
behavior exact; and Holm FWER ≤0.10 per harmonic family. Every one of those
gates passed on the recorded run.

**Current FWER gate (D-149, eight-test families).** Each of the six families
(H1, H2a.1, H2a.2, H2a.3, H2b.2, H2b.3; eight tests each, four refresh rates on
two regions) passes, in each of the nine cells of the D-149 calibration grid,
when the lower bound of the 95% Clopper-Pearson interval of its null family
rejection rate is <= 0.05 (10,000 campaigns per cell). The results are in the
section "D-149 calibration of the eight-test families: the nine-cell grid" below.

**Superseded: the four-test calibration commands.** `--suite primary` and
`--six-family` of `eeg.testing.statistical_method_validation` ran the D-78
families of four tests on a model with no channel axis. Since D-149 they are
retired as built: each refuses with a pointer to
`eeg.testing.channel_level_calibration` (`FourTestCalibrationSuperseded`); the
code is kept, not deleted. The recorded stage 2 and stage 3 results above
still stand: the per-test function they exercised (`one_recording_test`) is
unchanged, and the whole-head numbers are bit-identical to before D-149.

### Calibration results (300 repetitions)

| Scenario / case | SD bias | Wireless bias | SD CI | Wireless CI | SD reject | Wireless reject | Joint reject | Wilcoxon joint |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| S0 null, realistic | -0.0001 | -0.0011 | .960 | .943 | .057 | .060 | .030 | .023 |
| S0a SD null | -0.0001 | -0.0065 | .933 | .943 | .043 | 1.000 | .043 | .043 |
| S0a Wireless null | +0.0021 | +0.0037 | .957 | .950 | 1.000 | .057 | .057 | .050 |
| S1 +0.5 dB, realistic | -0.0071 | -0.0094 | .950 | .927 | .997 | 1.000 | .997 | .997 |
| S2 +2.0 dB, realistic | -0.0058 | +0.0037 | .930 | .940 | 1.000 | 1.000 | 1.000 | 1.000 |
| S3 -0.75 dB, realistic | +0.0014 | +0.0021 | .940 | .937 | .000 | .000 | .000 | .000 |
| S4 near-zero Run SD, null | -0.0014 | -0.0055 | .973 | .953 | .043 | .047 | .023 | .020 |
| S4 near-zero Run SD, +0.5 | +0.0068 | +0.0163 | .950 | .963 | 1.000 | 1.000 | 1.000 | 1.000 |
| S6 near-zero epoch SD, null | -0.0009 | -0.0033 | .947 | .963 | .030 | .040 | .010 | .010 |
| S6 near-zero epoch SD, +0.5 | +0.0037 | +0.0109 | .947 | .963 | 1.000 | 1.000 | 1.000 | 1.000 |
| S8 strong drift, null | -0.0006 | +0.0047 | .943 | .923 | .060 | .087 | .040 | .030 |
| S8 strong drift, +0.5 | +0.0002 | -0.0038 | .947 | .940 | .997 | .997 | .997 | .990 |
| S10 heavy-tail null | -0.0014 | -0.0041 | .957 | .943 | .030 | .060 | .007 | .010 |
| S0 null, model-aligned | -0.0000 | -0.0017 | .947 | .950 | .053 | .053 | .027 | .027 |
| S1 +0.5, model-aligned | -0.0029 | -0.0031 | .943 | .937 | 1.000 | 1.000 | 1.000 | 1.000 |
| S8 drift null, model-aligned | -0.0009 | -0.0027 | .973 | .957 | .053 | .060 | .027 | .020 |

The frozen odd/even temporal reversals gave exact zero mean
active-minus-control time contrast for pure linear drift. The strong-drift
calibration gate passed without adding a time-adjusted Run-level estimator.

### Broad scenario screen (100 repetitions)

This table is descriptive Stage-2 screening, not the acceptance calculation.
Bias and CI coverage are SD/Wireless; rejection rates are SD/Wireless/joint;
`W` is the joint Wilcoxon rejection rate. All rows were 100% evaluable except
the deliberately incomplete S12 input.

| Scenario | Bias dB | CI coverage | Reject rates | W | Result / failures |
| --- | --- | --- | --- | ---: | --- |
| S0 exact null | -.0044 / +.0064 | .96 / .94 | .05 / .07 / .03 | .02 | calibrated |
| S0a SD null | -.0125 / -.0108 | .90 / .90 | .03 / 1 / .03 | .04 | conjunction protected null |
| S0a Wireless null | -.0021 / -.0007 | .92 / .94 | 1 / .06 / .06 | .05 | conjunction protected null |
| S1 modest positive | +.0044 / -.0099 | .92 / .89 | 1 / 1 / 1 | 1 | detection only |
| S2 strong positive | -.0134 / +.0039 | .91 / .91 | 1 / 1 / 1 | 1 | detection only |
| S3 negative | +.0050 / +.0025 | .96 / .99 | 0 / 0 / 0 | 0 | mean stayed negative |
| S4 near-zero Run, null | +.0140 / +.0068 | .98 / .94 | .05 / .04 / .03 | .03 | evaluable |
| S4 near-zero Run, positive | -.0071 / +.0056 | .98 / .98 | 1 / 1 / 1 | 1 | evaluable |
| S5 realistic Run null | -.0087 / -.0061 | .98 / .97 | .03 / .03 / 0 | 0 | no failures |
| S6 near-zero epoch, null | +.0097 / +.0073 | .95 / .98 | .04 / .04 / .01 | .01 | evaluable |
| S6 near-zero epoch, positive | -.0089 / +.0081 | .95 / .96 | 1 / 1 / 1 | 1 | evaluable |
| S7 realistic epoch null | +.0152 / +.0215 | .91 / .99 | .09 / .04 / .03 | .02 | no failures |
| S8 strong drift null | +.0091 / +.0141 | .93 / .92 | .09 / .10 / .06 | .04 | Stage-3 joint=.04 |
| S8 strong drift positive | +.0098 / -.0001 | .94 / .95 | .99 / .99 / .99 | .99 | detection only |
| S9 correlation .70 null | +.0018 / -.0065 | .94 / .89 | .06 / .07 / .03 | .02 | no failures |
| S10 t4 Run terms null | -.0012 / -.0040 | .95 / .95 | .02 / .05 / .01 | .01 | no failures |
| S11 Run 24 +4 dB | +.1623 / +.1698 | 1 / .98 | 1 / 1 / 1 | 1 | predeclared influence visible |
| S12 one missing input | n/a | n/a | 0 / 0 / 0 | 0 | 0% evaluable; `primary_run_difference_nonfinite` 100/100 |
| S13 exact-zero null | 0 / 0 | 1 / 1 | 0 / 0 / 0 | 0 | exact deterministic state |
| S14 exact-zero +0.5 | 0 / 0 | 1 / 1 | 1 / 1 / 1 | 1 | exact deterministic state |
| S15 exact-zero -0.5 | 0 / 0 | 1 / 1 | 0 / 0 / 0 | 0 | exact deterministic state |

S11's reported bias is the planned influence contamination relative to the
baseline +0.5 dB truth, not unexplained estimator bias. Stage 2 also confirmed
the same qualitative behavior for one-, two-, and three-control geometries.

### Holm calibration and family isolation

Across 200 global-null repetitions, FWER was .005 separately for H1, H2, and
H3. The descriptive probability of any rejection across the three families
was .015; a combined 12-test family was not evaluated. Regression tests change
all H3 p-values while holding H1 fixed, and similarly isolate H2/H1; the held
family's adjusted p-values are numerically unchanged.

`HARMONIC_FAMILY_ISOLATION = PASS`

## Exact-zero and limiting behavior

S13 produced estimate 0, SE 0, CI `[0,0]`, p=1, and
`exact_zero_variance_null`. S14 produced +0.5, SE 0, CI `[0.5,0.5]`, p=0, and
`exact_zero_variance_positive`. S15 produced -0.5, SE 0, CI `[-0.5,-0.5]`,
p=1, and `exact_zero_variance_negative`.

For `0.5 + scale × (-11.5,…,11.5)`, scales `1e-3`, `1e-5`, `1e-7`, and
`1e-9` remained ordinary positive-variance tests. Their CI widths decreased
from 0.0059717 to 5.9717e-9 and their upper-tail p-values approached zero. The
explicit degenerate rule is therefore consistent with the continuous limit.

`NO_VARIANCE_FLOOR = TRUE`

`NO_EPSILON = TRUE`

## LMM diagnostics

The production LMM mathematics and strict acceptance rules were not relaxed.
The following are 25-repetition diagnostics of the existing nested LMM; bias,
coverage, and rejection are SD/Wireless. `Eval` is its production evaluability
rate. This sensitivity can fail without changing a valid primary result.

| Scenario | Heterogeneity | Eval | Runtime s | Bias dB | CI coverage | Reject |
| --- | --- | ---: | ---: | --- | --- | --- |
| S0 null | model-aligned | 1.00 | .706 | -.0035 / -.0013 | 1.00 / .92 | .04 / .08 |
| S0 null | realistic | 1.00 | .735 | -.0147 / -.0076 | .52 / .60 | .24 / .20 |
| S1 +0.5 | model-aligned | 1.00 | .728 | +.0092 / +.0095 | .96 / 1.00 | 1 / 1 |
| S1 +0.5 | realistic | 1.00 | .733 | -.0092 / -.0094 | .48 / .72 | 1 / 1 |
| S4 near-zero Run +0.5 | realistic | .96 | .892 | -.0255 / -.0323 | .60 / .52 | .96 / .96 |
| S6 near-zero epoch +0.5 | realistic | 1.00 | .863 | -.0193 / +.0117 | .36 / .48 | 1 / 1 |
| S8 drift null | realistic | 1.00 | .738 | -.0122 / -.0015 | .52 / .60 | .24 / .24 |
| S8 drift +0.5 | realistic | 1.00 | .748 | +.0172 / -.0017 | .68 / .76 | 1 / 1 |

The realistic null miscalibration confirms the audit concern: the current LMM
lacks Run-specific active-control heterogeneity and is not suitable as primary.
The test-only active-control random-slope challenger improved realistic-null CI
coverage to .84/.92 with mean runtime .709 s, but showed frequent boundary or
strict-warning failures when the true random slope was zero (model-aligned null
boundary warning rate .76; strict-warning evaluability .16). No challenger was
promoted and production LMM acceptance was unchanged.

Representative per-path runtimes on this environment were 0.000167 s for the
Run-level t test and 0.288 s for exact Wilcoxon/Hodges–Lehmann. One current
nested LMM and one random-slope challenger took about .735 s and .709 s,
respectively, in the realistic null diagnostic. The old architecture also
performed 24 LMM influence refits per H1 component; the new influence owner is
24 inexpensive 23-Run t recalculations for each of all 12 components.

### D-94 re-validation of the per-recording model (BFGS)

Added 2026-11-03. The table above is for the old two-recording nested model and was
never repeated for the per-recording model (D-78/D-83, one Run variance). D-94 changes
the optimiser of the exploratory per-recording model from L-BFGS to BFGS (one attempt,
same fixed start, same pass checks; maxiter 1000 and gtol 1e-7 are the only settings
set explicitly and recorded; the rest are the statsmodels 0.14.6 defaults, notably
norm = infinity, which defines what gtol measures (the largest absolute gradient
component), and epsilon, which is unused because an analytic score is supplied) and requires this re-validation
before the freeze. The model stays exploratory: it decides nothing.

What was run: the production `fit_recording_condition_lmm` and `design_contrast`
(`eeg/analysis/lmm_v2.py`) with no swapped optimiser, driven by
`docs/coordination/hardware_session_16/lmm_optimiser/d94_revalidation.py`, which reuses
the data generators of `lmm_optimiser_evidence.py`. Raw per-fit tables and summaries are
`d94_*_per_fit.json` and `d94_*_summary.json` beside the script. Contrast: 72 Hz
against the equal-weight mean of 80, 90 and 120 Hz; coverage is the share of nominal
95% intervals (estimate +/- 1.96 SE) holding the true contrast; "reject" is a one-sided
test at 0.05. With 100 independent fits per row the Monte Carlo error on a rate near
0.05 or 0.95 is about 0.02. The project-generator rows are 50 datasets x 2 correlated
recordings, so their effective sample is smaller and the error is up to 0.03.

| Data | Fits | Evaluable | Run variance: median (truth) | Run variance bias dB^2 | Contrast bias dB | CI coverage | Reject (null / +effect) |
| --- | ---: | ---: | --- | ---: | ---: | ---: | --- |
| Real tables, 12 components x 2 recordings | 24 | **24** | 4.77 | n/a | n/a | n/a | n/a |
| Project generator, null (50 datasets x 2 recordings) | 100 | **100** | 0.855 (0.81) | -0.013 | -0.002 | .93 | .05 |
| Project generator, +0.5 dB (same) | 100 | **100** | 0.787 (0.81) | +0.003 | +0.002 | .97 | 1.00 |
| Real-scale design, null (100 datasets, SD) | 100 | **100** | 4.60 (4.77) | -0.147 | +0.025 | .96 | .05 |
| Real-scale design, +0.78 dB (same) | 100 | **100** | 4.55 (4.77) | -0.164 | -0.028 | .94 | .83 |

Findings, as measured:

- All 424 production fits (24 real, 400 simulated) were evaluable, each in at most 0.11 s.
  Under L-BFGS the same real tables gave 1 of 24, and the real-scale simulation 0 of 50
  (null) and 1 of 50 (+0.78 dB) (`LMM_OPTIMISER_EVIDENCE.md`).
- Run variance bias (mean estimate minus truth, with Monte Carlo SE; the SE treats the
  fits as independent, so it is understated by up to a factor of 1.4 on the generator
  rows): generator null -0.013 (SE 0.023), generator effect +0.003 (0.025), real-scale
  null -0.147 (0.139), real-scale effect -0.164 (0.125) dB^2. The two real-scale rows pooled
  are -0.155 +/- 0.093 dB^2, about 1.7 SE from zero: not distinguishable from zero. No
  bias is demonstrated. Contrast bias (SE): +0.002 (0.004) / -0.002 (0.004) on the
  generator rows and +0.025 (0.027) / -0.028 (0.029) dB on the real-scale rows, all within
  one SE of zero. The contrast does not depend on the variance estimate in this balanced
  design (each Run holds each condition equally often).
- Coverage .93-.97 and null rejection .05 are consistent with nominal behaviour.
- The real-scale power to detect +0.78 dB is .83 for this exploratory model; that is a
  property of the 2,304-row, 24-Run design with residual variance about 36 dB^2, not of
  the optimiser.

`converged` in the saved record describes the optimiser only (its own flag and the
absence of convergence warnings); acceptance is decided by the named pass checks.

Not covered: the model was not run on Main data (none exist), on the heterogeneous
(Run-specific slope) scenarios of the table above (the per-recording model has no
random slope, so those scenarios do not apply to it), or on data with a true Run
variance near zero. A boundary estimate is a named failure; a small positive estimate
is accepted as before.

Command to reproduce (from the worktree root, `PYTHONPATH=.`):
`d94_revalidation.py real`, `d94_revalidation.py gen --reps 50`,
`d94_revalidation.py realscale --reps 100`.

## Production structure and integration

Every component uses N=24 and saves separate SD and Wireless mean effects,
ordinary CIs, and p-values. The joint rule and four-member family are fixed:

| Component | Equal-weight controls | Joint | Primary family / size |
| --- | --- | --- | --- |
| condition_72_h1 | 80, 90, 120 | max(SD, Wireless) | H1 / 4 |
| condition_80_h1 | 72, 90, 120 | max(SD, Wireless) | H1 / 4 |
| condition_90_h1 | 120 | max(SD, Wireless) | H1 / 4 |
| condition_120_h1 | 72, 80, 90 | max(SD, Wireless) | H1 / 4 |
| condition_72_h2 | 80 | max(SD, Wireless) | H2 / 4 |
| condition_80_h2 | 120 | max(SD, Wireless) | H2 / 4 |
| condition_90_h2 | 72, 120 | max(SD, Wireless) | H2 / 4 |
| condition_120_h2 | 72, 90 | max(SD, Wireless) | H2 / 4 |
| condition_72_h3 | 120 | max(SD, Wireless) | H3 / 4 |
| condition_80_h3 | 72, 90 | max(SD, Wireless) | H3 / 4 |
| condition_90_h3 | 80 | max(SD, Wireless) | H3 / 4 |
| condition_120_h3 | 72, 80 | max(SD, Wireless) | H3 / 4 |

The real ordinary writer was exercised from deterministic 24-Run analysis-ready
cells through differences, t tests, conjunctions, three Holm families, all-12
Wilcoxon/HL, unchanged LMM sensitivity, H1 omnibus support, run-level influence,
and saved artifacts. Spatial maps and report generation were deliberately not
run. The strong fixture produced 12/12 `reject_h0`; a deterministic exact global
null produced 0/12 even when the LMM test double supplied strong p-values. A
forced failed LMM produced byte/equality-identical primary structures to a
successful LMM case.

## Identity migration

| Layer | Previous current ID | New current ID |
| --- | --- | --- |
| Statistical policy | `experiment1_exploratory_analysis.v1` | `experiment1_run_level_primary_analysis.v2` (superseded by `.v3`, D-42, 2026-09-20 — see below) |
| Primary component result | LMM `experiment1_all_condition_mixedlm.v1` plus joint v1 | `experiment1_run_level_primary_component.v1` |
| Analysis manifest | `experiment1_analysis_manifest.v1` | `experiment1_run_level_analysis_manifest.v2` |
| Result-state policy | inline/no separate ID | `experiment1_run_level_result_states.v2` |
| Influence policy | `experiment1_leave_one_run_out_lmm.v1` | `experiment1_leave_one_run_out_run_level.v2` |
| Robustness scope | H1 only/no scope ID | `experiment1_wilcoxon_hl_h1_h3_robustness.v2` |
| Report compatibility | old schema rejected | current Run-level schema accepted by report v2 |

The underlying exact Wilcoxon and Hodges–Lehmann algorithm IDs are unchanged.
(S10 later corrected the Hodges–Lehmann interval to the classical exact Walsh order-statistic
interval, schema `experiment1_wilcoxon_hodges_lehmann.v2`; the null distribution is the same exact
signed-rank DP and the p-value algorithm is unchanged.)
No legacy primary dispatcher, fallback, translation, or compatibility shim was
added. Old saved analyses remain historical.

## v3 (D-42/D-44, 2026-09-20, round-29 part 2 item 1(a)/(c))

`experiment1_run_level_primary_analysis.v2` is superseded by
`experiment1_run_level_primary_analysis.v3`
(`eeg.analysis.scientific_policy.scientific_analysis_policy_v3`). v2 is kept
in the codebase, unchanged, as the historical record
(`scientific_analysis_policy_v2`); nothing is deleted.

- **D-42 (superseded by D-78; code deleted).** D-42 made the SD-card recording alone
  decide each component and retired the both-recordings conjunction. D-78 replaced
  both: the six confirmatory families (`eeg.analysis.confirmatory_families`) test each
  recording on its own. The legacy production functions (the two-recording conjunction,
  the SD-card-decides rule and the per-harmonic four-component family) were **deleted**
  in Stage B (D-28), together with the report view and the sealed fixtures that fed
  from them; the report reads the six families from
  `outputs/multiplicity/confirmatory_families.v4.json`. The T-067 robustness checks
  (Wilcoxon, LMM sensitivity, leave-one-Run-out, Friedman) still take the SD-card
  recording as their input through `sd_rail_robustness_result`; that is a robustness
  convention, not a decision, and is unchanged. The frozen v3 policy text is
  byte-identical and still names the old rule as history.
  The validation harness keeps one private, validation-only statistic,
  `_both_recordings_conjunction` ("the larger of the two recordings' p-values"), so the
  recorded joint Type-I gates remain comparable; no production code uses it.
- **D-53 (superseded by D-81).** The run-order check gated by the SD card alone was replaced
  by each test's own recording check (D-78) with the positive-only switch (D-81).
- **D-44 (sensitivity table) with the D-54 noise floor (FR-03 closure).**
  `eeg.analysis.noise_floor.build_noise_floor_sensitivity` computes, per rail
  and per component (all 12: harmonics 1-3 across the four conditions), the
  modelled gain (dB, from the same `ads1299_sinc3_gain` /
  `adjacent_average_gain` functions the collision-safe control registry
  already uses, via `eeg.analysis.sensitivity_table`) and the minimum
  detectable amplitude `A_min = sqrt(P_floor,band) / |G(f)|`. Per D-54
  (human researcher, 2026-09-30, option A) the observed noise floor is
  computed after collection from the collected data: median PSD over the
  1-4 Hz neighbourhood of the rail's alias target (excluding +/-1 Hz), over
  all retained epochs of all accepted Runs with all conditions pooled,
  using the primary analysis' own Welch settings (the saved
  `scipy_standard_clean` Run-condition PSD cells, each the mean of its
  retained epochs: 24, or 23 on SD when D-96 left a not-evaluable SD epoch
  out (D-96: B); pooled with each cell weighted by its retained-epoch count,
  so every retained epoch weighs the same). Recorded interpretation
  choices (printed with the table): per-channel median over bins then mean
  over the 16 channels; neighbourhood bounds inclusive at exactly 1 Hz and
  4 Hz; `P_floor,band` = median density x the 1 Hz target-band width. The
  artifact `outputs/reporting_support/d44_noise_floor_sensitivity.v1.json`
  is written by `_write_ordinary_analysis` with its input identity and three
  digests and listed in the analysis manifest (`d44_noise_floor`); the
  renderer (`eeg.reports.sensitivity_table`) only reads it, re-checks its
  digest, and prints "not evaluable" with the reason for a missing,
  tampered or unevaluable cell -- never a zero or a gains-only figure. This
  replaces both the injected-tone measurement and the earlier 60-second
  single-condition capture design (that 60 s path and its calculators were
  deleted from the tree with this change); a physical positive control is
  listed as future work. The renderer additionally requires the saved
  artifact's digest and dataset id to equal those recorded in the analysis
  manifest (`d44_noise_floor`), and a not-evaluable table blanks the modelled
  gain columns as well, so nothing gains-only is printed. Tests: `tests/test_d54_noise_floor.py` (analytic
  flat/peak/boundary cases, missing/invalid input, identity/digest),
  `tests/test_d54_noise_floor_pipeline.py` (real analysis -> saved artifact
  -> report, tampered-artifact case), `tests/test_sensitivity_table_report_render.py`.

## v4 (D-78/D-79/D-80/D-81/D-82, 2026-10-29)

Recorded decisions D-78, D-79 and D-80 (human researcher, 2026-10-29; issue #2
comment 6498804727; crew copy `docs/reports/REPORT_REVIEW_PLAN_2026-10-29.md`).
`experiment1_run_level_primary_analysis.v3` (D-42) is superseded by
`experiment1_run_level_primary_analysis.v4`
(`eeg.analysis.scientific_policy.scientific_analysis_policy_v4`); v3 and v2
stay in the module byte-identical (v3 digest
`sha256:c3d80112...e84f64`, pinned by `tests/test_d78_confirmatory_families.py`).

- **D-78 families** (`eeg/analysis/confirmatory_families.py`). H1 (SD card,
  unfolded 1st harmonic), H2a.1/.2/.3 (live stream, folded harmonics 1-3),
  H2b.2/.3 (SD card, folded harmonics 2-3); four tests each; Holm within each
  family; each family keeps its own 5% rate; H2 is tested whatever H1's
  result. Each test is the within-recording contrast (active minus the
  equal-weight mean of the collision-safe other rates in the same
  recording), one number per Run, one-sided one-sample t over 24 Runs, or
  over the 12 reversal-pair means when that recording's own D-36 check trips
  (D-53's card-only basis is superseded). Saved as
  `outputs/multiplicity/confirmatory_families.v4.json` (all three data forms;
  raw decides) and mirrored in the manifest's
  `multiplicity.confirmatory_families`.
- **Controls screened on the tested recording only**
  (`eeg.analysis.components.build_path_screened_control_registry`, registry
  `experiment1_h1_h3_path_screened_controls.v2`, data-free). The v1 union
  registry is unchanged because every Run-feature publication embeds it.
  Per-recording screening adds controls on the SD card for five components
  (`condition_90_h1`, `condition_72_h2`, `condition_80_h2`, `condition_72_h3`,
  `condition_90_h3`; for example `condition_90_h1` on the SD card: 72 and
  120 Hz, live stream: 120 Hz only); the live-stream sets equal the v1 union
  sets. D-82(a) confirms this screening. Every one of the 24 tests has at
  least one safe control (`test_every_one_of_the_24_tests_has_a_safe_control_under_d82a`),
  so there is no special path for a test without one: the Stage A
  "dropped from its family's Holm set" handling was removed (PM addendum,
  issue #2 comment 6502840963; D-78 (d) is moot). A data failure in any test
  still makes its family not evaluable (D-82(b)).
- **Supporting difference of differences** beside H2a
  (`compute_difference_of_differences`; `outputs/supporting/difference_of_differences.v1.json`):
  live rise minus card rise at the live fold position, the card rise read
  from the card's saved Run-mean spectrum with the same +/-0.5 Hz geometric
  window and linear-then-dB rule. Used only where the card is screened clean
  at that position (the active rate has no audited harmonic within 1 Hz of
  it on the card, and at least one other rate is collision-free there).
  Never confirmatory; no multiplicity adjustment; no decision.
- **D-79 forms** (`experiment1_continuous_full_10s_processing.v5`): `raw`
  decides; `highpass_notch` and `highpass_notch_lowpass40` support (the
  low-pass is Butterworth order 4, SOS, forward-backward, padlen 15, applied
  after the notch); targets above 40 Hz are "not applicable" for the low-pass
  form. The no-notch and BrainFlow variants, `_process_brainflow`, the
  BrainFlow native identity and the SciPy-BrainFlow comparison are deleted.
  The D-54 noise floor and the maps now read the deciding (raw) form.
- **D-80** (`eeg/analysis/slice_dependence.py`;
  `outputs/reporting_support/slice_dependence.v1.json`): per component and
  recording, pooled within-Run lag-1 autocorrelation of slices (after Run x
  condition centring), ICC(1) between Runs, and the effective number of
  independent slices (AR(1) per Run, then the clustering design effect).
  Descriptive only.

### Superseded by D-149: six-family calibration of the four-test families

**Superseded (D-149).** This subsection and its tables, down to the next
section, describe the D-78 families of four tests on a model with no channel
axis. They are kept for the record only. The command below now refuses (see
"Superseded: the four-test calibration commands" above); the current
calibration is the D-149 nine-cell grid below.


`eeg.testing.statistical_method_validation.six_family_calibration` runs every
simulated 24-Run campaign through the production decision code
(`compute_confirmatory_families`, raw form: path-screened controls, each
recording's own run-order check and 12-pair fallback, one-sided t, Holm per
family). Variance model: the existing `BASELINE` generator parameters,
heterogeneous, Gaussian, drawn at the Run-cell level; components independent.
It was reproduced with
`python -m eeg.testing.statistical_method_validation --six-family --repetitions 10000 --power-repetitions 2000`
(deterministic seeds); since D-149 that command refuses.

### D-81 run-order trip rule (amends D-36)

D-81 (human researcher, 2026-10-29; issue #2 comment 6502432098): a recording's
tests switch from the 24 Runs to the 12 reversal-pair means only when that
recording's run-order check shows a **positive** detrended lag-1 correlation
above the threshold (r1 > +0.3) or a significant trend (p < 0.05). A negative
correlation no longer trips the switch; both statistics are still computed and
reported, and an unevaluable check still counts as tripped (D-36 (b)). Code:
`eeg.analysis.run_order_dependence.path_dependence_check` (`lag1_direction="positive"`
by default; `"absolute"` reproduces the pre-D-81 |r1| rule for method comparison
only). Policy id `experiment1_run_order_dependence_check.v3_d81`
(policy schema v4, check schema v3); the frozen v2/v3 scientific policies are
unchanged. Tests: `tests/test_d81_positive_lag1_fallback.py`.

**D-82 (c): the largest interference compatible with the data (descriptive).**
`eeg.analysis.compatible_interference.build_compatible_interference` copies,
for each of the 24 deciding-form (`raw`) tests, the upper limit of the test's own
saved two-sided 95% t interval (dB of power, on minus the safe controls, same
recording) and the D-54 minimum detectable amplitude of the same component and
recording (uV), into the durable output
`outputs/reporting_support/d82_compatible_interference.v1.json` (schema
`experiment1_d82c_compatible_interference.v1`, one row per test, a digest, and the
manifest block `d82c_compatible_interference`). The report only reads it. It
re-derives no statistic, issues no decision, and a bound never supports a claim
that a refresh rate is safe. Tests: `tests/test_d82_compatible_interference.py`,
`tests/test_d54_noise_floor_pipeline.py`.

**Null (10,000 campaigns, D-81 rule): per-family familywise false-positive rate**

| Family | Rate | 95% Clopper-Pearson CI | Gate (CP lower <= 0.05) | Share of tests on the 12-pair basis |
| --- | --- | --- | --- | --- |
| H1 | 0.0475 | 0.0434-0.0519 | pass | 7.3-8.1% |
| H2a.1 | 0.0524 | 0.0481-0.0569 | pass | 7.1-7.6% |
| H2a.2 | 0.0485 | 0.0444-0.0529 | pass | 6.9-7.6% |
| H2a.3 | 0.0452 | 0.0412-0.0495 | pass | 7.4-7.8% |
| H2b.2 | 0.0489 | 0.0448-0.0533 | pass | 7.3-8.0% |
| H2b.3 | 0.0454 | 0.0414-0.0497 | pass | 7.4-7.6% |

Calibration status `pass` (all six gates). Across all six families the chance of
at least one false positive was 0.233 (each family keeps its own 5% rate; the
report must say the across-family rate is higher). No family was not evaluable.

**Independent check of the fallback (20,000 iid N(0, 1) 24-Run vectors).**
Production `one_recording_test` and a separate numpy/scipy re-implementation of
the D-81 rule and the one-sided t agreed on every vector (0 mismatches).
One-sided false-positive rate (95% CP): overall 0.0502 (0.0472-0.0533); 24-Run
basis kept (92.4% of vectors) 0.0518 (0.0487-0.0551); tripped on a positive
lag-1 (2.7%) 0.0207 (0.0104-0.0367); tripped on the trend (5.1%) 0.0336
(0.0234-0.0467). Vectors with r1 < -0.3 now stay on the 24 Runs (14.3%) at
0.0494 (0.0418-0.0580), where the pre-D-81 rule moved them to the pairs at 0.0718.

**Superseded (pre-D-81, |r1| rule), kept for the record:** per-family rates
0.0531-0.0604 with four of six 95% intervals above 5% (H1 0.0549, H2a.1 0.0604,
H2a.2 0.0556, H2a.3 0.0531, H2b.2 0.0574, H2b.3 0.0542; 21-22% of tests on the
pairs); the cause was the negative-lag-1 trip (one-sided 0.0718 on those
vectors), which D-81 removed.

**Power per family at the modelled amplitudes** (2,000 campaigns each, D-81 rule).
Effect on the tested recording = 10 log10(1 + (k |G|)^2), |G| the D-44/D-54
chain gain of that recording, k the electrode-referred amplitude as a multiple
of the amplitude whose unity-gain power equals the band noise floor (the D-44
+3 dB criterion); equal band floors assumed at every target (optimistic for
low-frequency targets, where the real floor is higher).

| Family | k = 0.5 | k = 1 | k = 10 |
| --- | --- | --- | --- |
| H1 | 0.998 | 1.000 | 1.000 |
| H2a.1 | 0.345 | 1.000 | 1.000 |
| H2a.2 | 0.054 | 0.045 | 1.000 |
| H2a.3 | 0.044 | 0.051 | 0.054 |
| H2b.2 | 0.059 | 0.122 | 1.000 |
| H2b.3 | 0.040 | 0.043 | 0.067 |

**H2a.1 at 120 Hz (folded to 5 Hz on the live stream):** chain gain about
-35 dB, so the modelled effect is 0.001 dB at k = 1 (test power 0.03, i.e. the
false-positive rate) and 0.14 dB at k = 10 (power 0.38); for comparison the
SD-card 120 Hz H1 test has power 0.95 at k = 1. H2a.3 and H2b.3 (third
harmonics, -40 to -83 dB of modelled gain) stay at the false-positive rate even
at k = 10.

## D-149 calibration of the eight-test families: the nine-cell grid

**Calibration of record.** `docs/calibration/option_c_channel_level_calibration_grid.v2.json`
(schema `experiment1_option_c_channel_level_calibration_grid.v1`, status `pass`): the grid at the **final
declared display rates** (decision F), bound to the declared-rate record `experiment1_declared_display_rates.F`
(status `final`, `sha256:78fb834c...`). Every cell names that record.
`docs/calibration/option_c_channel_level_calibration_grid.v1.json` is the same grid at the **nominal**
refresh rates, kept as history; the report does not quote it.
Generator `eeg.testing.channel_level_calibration` (generator id
`experiment1_option_c_channel_level_generator.v1`): 16 channels, both regions
(whole head = equal-weight linear mean of the 16 channel powers; Fp1/Fp2 = that
of CH01 and CH02) from the same simulated data; every campaign goes through the
production decision code (`compute_confirmatory_families`, raw form: path-screened
controls, the run-order check and 12-pair switch per recording, component and
region, the one-sided t, Holm over the eight tests of each family). Choices:
`whole_head_solved_to_baseline` variance scaling, `epoch_linear` (per-epoch
linear averaging), `all_terms` correlated, effect regions `all_channels` and
`fp_pair_only`.

**Grid (fixed before the run).** Equal between-channel correlations of 0, 0.5
and 0.9 (pm242 ruling 1) x the Run x Condition noise SD at 0.5, 1 and 2 times its
assumed value of 0.32 dB (0.16, 0.32, 0.64 dB; no other term scaled). 10,000 null
campaigns and 2,000 power campaigns per cell, at k = 0.5, 1 and 10. **The noise
levels are assumed, not estimated from data.** The run-order switch's error rates
were therefore simulated before Main, under assumed noise levels; no simulation
is run after collection.

**Option 1b scale.** Per cell the per-channel scale is solved (bisection on
log(m), fixed probe seeds) so that the linear whole-head aggregate's within-Run
condition contrasts have the cell's target variance. The target leaves out the
common time-slope term (`time_slope_db_per_minute`, a fixed drift, not a random
term); the measured probes still contain it. The `rule` text stored in each
result and in the record is left as recorded. The solve does not depend on the
display rates: its stored block is identical in v1 and v2 in all nine cells.

**Commands (v2).** `timeout 5400 tools/final_rates/run_calibration.sh` runs one command per cell, then the merge:
`python -m eeg.testing.channel_level_calibration run-correlation --correlation R --run-condition-sd-multiplier M --variance-scaling whole_head_solved_to_baseline --simulation-level epoch_linear --correlated-terms all_terms --effect-regions all_channels fp_pair_only --workers N --output <cell>.json`
and
`python -m eeg.testing.channel_level_calibration merge <nine cells> --output docs/calibration/option_c_channel_level_calibration_grid.v2.json`.
The cells were run from `6fa4be01` and the record committed in `2549aa04`.
Each result names the declared display-rate record it was computed at
(`declared_display_rates`: record id, status, digest). `merge` refuses a result
without it and results computed at different records, and writes it on every
merged cell and on the merged file.

**History (v1, nominal rates).** Cells at 1x were run from `279b5f46` and the other
six from `d65513a9` (the `279b5f46` files have no multiplier field and were accepted as the
1x cells). The nine results were merged at `2421364c`. The merge was later repeated on the
same nine stored files, with no re-run, to carry the per-test rejection rates into each
power block (`tests`, stats-review F2); with those blocks removed the v1 file is
byte-identical to the `2421364c` merge (sha256 `b33766c2...`, checked by
`tests/test_d149_calibration_figures_match_record.py`). Those nine results predate the
`declared_display_rates` field, so the current `merge` refuses them; the v1 file is unchanged.

**Null: chance of at least one false positive across the six families, per cell (v2)**

| Noise SD (x 0.32 dB) | Correlation | Across-family rate | 95% CP interval | Highest family rate (family) | All six gates |
| --- | --- | --- | --- | --- | --- |
| 0.5 (0.16 dB) | 0 | 0.2218 | 0.2137-0.2301 | 0.0438 (H2b.2) | pass |
| 0.5 (0.16 dB) | 0.5 | 0.1945 | 0.1868-0.2024 | 0.0383 (H2a.1) | pass |
| 0.5 (0.16 dB) | 0.9 | 0.1569 | 0.1498-0.1642 | 0.0301 (H2a.3) | pass |
| 1 (0.32 dB) | 0 | 0.2214 | 0.2133-0.2297 | 0.0455 (H2a.2) | pass |
| 1 (0.32 dB) | 0.5 | 0.1933 | 0.1856-0.2012 | 0.0410 (H2b.3) | pass |
| 1 (0.32 dB) | 0.9 | 0.1535 | 0.1465-0.1607 | 0.0301 (H1) | pass |
| 2 (0.64 dB) | 0 | 0.2006 | 0.1928-0.2086 | 0.0478 (H2a.3) | pass |
| 2 (0.64 dB) | 0.5 | 0.1722 | 0.1648-0.1797 | 0.0405 (H2a.3) | pass |
| 2 (0.64 dB) | 0.9 | 0.1377 | 0.1310-0.1446 | 0.0321 (H2a.1) | pass |

The highest across-family rate is 0.2218 (noise 0.5x, correlation 0; it rounds to
0.222); the lowest is 0.1377. The report states all nine. The highest per-family rate
over the nine cells is 0.0478 (H2a.3, noise 2x, correlation 0; 95% interval
0.0437-0.0522). Every per-family gate passed in every cell. Each family keeps its
own 5% rate; the across-family rate is higher.

Since calibration C (section "Calibration C" below) the report's false-positive figures are those of
the four confirmatory families; the six-family false-positive figures of this section are quoted only
for an output saved before D-178. The power figures the report quotes are still the ones below.

**Lowest power over the nine cells, interference on all electrodes** (2,000 campaigns per cell, v2)

| Family | k = 0.5 | k = 1 | k = 10 |
| --- | --- | --- | --- |
| H1 | 0.7050 | 1.0000 | 1.0000 |
| H2a.1 | 0.1190 | 0.9205 | 1.0000 |
| H2a.2 | 0.0235 | 0.0255 | 0.8785 |
| H2a.3 | 0.0280 | 0.0230 | 0.0285 |
| H2b.2 | 0.0400 | 0.0675 | 1.0000 |
| H2b.3 | 0.0235 | 0.0330 | 0.0420 |

**Lowest power over the nine cells, interference on Fp1 and Fp2 only** (2,000 campaigns per cell, v2)

| Family | k = 0.5 | k = 1 | k = 10 |
| --- | --- | --- | --- |
| H1 | 0.1555 | 0.9700 | 1.0000 |
| H2a.1 | 0.0595 | 0.2285 | 1.0000 |
| H2a.2 | 0.0290 | 0.0295 | 0.2170 |
| H2a.3 | 0.0270 | 0.0275 | 0.0265 |
| H2b.2 | 0.0335 | 0.0505 | 1.0000 |
| H2b.3 | 0.0230 | 0.0300 | 0.0320 |

**120 Hz 1st harmonic on the live stream** (declared target 5.527 Hz), interference on all electrodes, v2:

| Test, lowest over the nine cells | k = 1 | k = 10 |
| --- | --- | --- |
| whole-head | 0.0050 | 0.1710 |
| Fp1/Fp2 | 0.0075 | 0.0710 |

H2a.3 and H2b.3 (third harmonics) stay at about the false-positive rate even at
k = 10 in every cell (at most 0.0485 and 0.0690). At k = 1, H2a.2 and H2b.2 are
also near it in the least favourable cell (0.0255 and 0.0675). The report quotes
these lowest values (`eeg/reports/calibration_figures.py`, checked against the record
by `tests/test_d149_calibration_figures_match_record.py`).

**For comparison, v1 (nominal rates, history, not quoted).** Across-family rate 0.1378 to
0.2220; highest per-family rate 0.0489 (H2a.3). Lowest power, all electrodes,
k = 1: H1 1.0000, H2a.1 0.9290, H2a.2 0.0265, H2a.3 0.0275, H2b.2 0.0590, H2b.3 0.0300;
k = 10: H1 1.0000, H2a.1 1.0000, H2a.2 0.8390, H2a.3 0.0280, H2b.2 1.0000, H2b.3 0.0405.
The same two families (H2a.3, H2b.3) were at chance at k = 10
(at most 0.0500 and 0.0690); 120 Hz live test at k = 10: whole head
0.1235, Fp1/Fp2 0.0600.

## Deferred work

`PREREGISTRATION_METHOD_UPDATE = DEFERRED`

`REPORT_METHOD_UPDATE = DEFERRED`

`HUMAN_REPORT_READABILITY_REVIEW = PENDING`

`FULL_24_RUN_REVALIDATION = DEFERRED`

`HARDWARE = NOT_RUN`

`APPROVED_SETTLING_DURATION = NOT_YET_FROZEN`

## v5 (wording correction, 2026-10-30)

`experiment1_run_level_primary_analysis.v4` is superseded by
`experiment1_run_level_primary_analysis.v5`
(`eeg.analysis.scientific_policy.scientific_analysis_policy_v5`). **No number
changes**: the estimators, the 10,000-permutation schedule and every
confirmatory family table are untouched; only two descriptions are corrected to
what the code does. The frozen v0.10 policy (v2) keeps the historical ids.

- **Hodges-Lehmann interval** (`experiment1_hodges_lehmann_classical_exact.v2`,
  was `..._exact_inversion.v1`): the classical exact interval, the order
  statistics `[W_(c+1), W_(M-c)]` of the sorted Walsh averages (M = n(n+1)/2),
  with c the largest integer such that P(T+ <= c) <= alpha/2 under the exact
  untied signed-rank null (`wilcoxon_hodges_lehmann`). It is not computed by
  inverting the test.
- **Leave-one-out** (`experiment1_leave_one_unit_out_per_recording.v3`, was
  `experiment1_leave_one_run_out_run_level.v2`): per recording, on that
  recording's own primary basis. On the 24-Run basis, 24 omissions of one Run
  (23 retained). When the primary test is on the 12 reversal-pair means, 12
  omissions of one pair (11 pair means retained).

Pinned by `tests/test_policy_v5_hl_and_influence_wording.py`.

## v6 (policy id bump, 2026-10-31)

PR #481 (commit f523d4e9) changed the ANOVA and Friedman policy ids inside the v5 policy, so v5's digest moved
while its id stayed. The current policy is now
`experiment1_run_level_primary_analysis.v6`
(`scientific_analysis_policy_v6`): v5 plus those two ids and nothing else. No number,
estimator, threshold or schedule changes. `scientific_analysis_policy_v5()` is kept as the
historical record and reproduces the original v5 digest
(`sha256:d2fbf0d02a1ac2acf70f2edb43eb1fc577062af41ef580d07bc316bc3c224b08`). Pins and records
that name v5 stay as they are.

A record written between f523d4e9 and this change carries the v5 id with the interim digest
`sha256:62f9c0fea6db362550b0b45e4ff5f8ba881a4d72701c522c546a520529548aff`: read it as
"v5 id, v6 content (f523d4e9 only)". The `inputs_for_..._analysis.v5` label in
`experiment_manifests/experiment1_run_feature_dependencies.v3.json` is intentionally unchanged
(it is hashed into the dependency-lock digest).

## D-83 clarification and D-84 (2026-10-30)

**D-83 clarification (human researcher, 2026-10-30; issue #2 comment 6533998425, option "A").**
ANOVA and Friedman switch to the 12 reversal-pair means wherever the main test for that
component on that recording switched (the D-81 run-order switch). The slice-level mixed model
fits individual 10-second slices rather than per-Run averages, so the pair-means rule does not
apply to it. No test, threshold or estimator changes: only the unit the two supporting checks
use. Because their rows now differ in content, the policy ids were bumped: ANOVA
`experiment1_rm_anova_refresh_one_way.v2` (was `.v1`) and Friedman
`experiment1_friedman_four_condition.v2` (was `.v1`). The frozen v0.10 pins
(`experiment1_rm_anova_2x4.v1`, `experiment1_friedman_four_condition.v1`) stay as the
historical ids. The ANOVA CSV's `degrees_of_freedom_1` / `degrees_of_freedom_2` columns are now
filled from the saved `[df_effect, df_error]` pair, or from the Greenhouse-Geisser-corrected pair when the listed p is the Greenhouse-Geisser p (previously empty).

**D-84 (pipeline-test mode for technical-validation campaigns).** A technical-validation
campaign may be analysed and reported in pipeline-test mode. This changes no statistical method:
it is a gate (`eeg/analysis/technical_validation_pipeline.py`), read-only, that works as follows.

- **One campaign.** Only attempts carrying the assessed `campaign_id` are considered (manifest
  `operational_metadata.campaign_id`, or `purpose_snapshot.campaign_id`). Earlier rehearsal or
  other campaigns in the same tree never fill a slot; attempts with no campaign id are not
  considered, and the refusal says so. With no campaign id given, the campaign of the most
  recently started attempt is used, and its id is recorded in the mode record and the report.
- **Completed Runs, newest attempt per slot.** A slot counts the newest (highest attempt number)
  attempt whose Run completed (post-stop stage reached: `awaiting_sd` or later, including
  `qc_failed`); earlier attempts of the same slot are repeats it supersedes, so abort-then-repeat,
  Restart re-collection and pair recovery all work. `aborted`, `reserved`, `recording` and
  rejected attempts never count. The counted attempt must also have its SD file attached
  (`sd_attached` or later with an `sd` raw file, as the extraction requires); otherwise the slot
  is reported missing with "SD file not attached". An unreadable attempt manifest makes its slot
  ambiguous and the campaign is refused. This is a non-scientific inclusion rule for a report that
  is never cited; it is not a QC rule.
- **Complete or nothing.** The campaign needs 24 counted Runs in 12 exact reversal pairs. A
  partial campaign is refused, naming the missing slots (and why) and broken pairs, and nothing is
  written.
- **Placement.** A campaign with no recorded experimenter confirmation of the D-84 headset placement
  (the fixed statement: at least 2 m from the phantom, not facing it; not a measured distance) is a
  refusal (`require_d84_confirmation`).
- Main's locations are never read or written; the record states the report is never cited as a
  result and never joins Main.

ANOVA CSV: the `degrees_of_freedom_1/2` columns hold the Greenhouse-Geisser-corrected pair when
the listed p is the Greenhouse-Geisser p, so `f.sf(F, df1, df2)` equals the listed p.
Real recordings are not synthetic, so power and verdict statements from such a report carry no
scientific weight.

## D-133 map Greenhouse-Geisser epsilon (2026-11-12)

**Decision (human researcher, 2026-11-12; issue #588 PM comment 6828952622, his words "R-03 - B").**
Of the two options offered, "(a) Keep it as MNE does it ... stated limitation" and "(b) Switch to
the textbook Greenhouse–Geisser ... documented deviation from the MNE check", he chose (b).
Record: `docs/coordination/D133_MAP_GREENHOUSE_GEISSER_RESIDUAL_COVARIANCE_2026-11-12.md`.

- **Finding (Astra R-03).** `repeated_measures_f_map` built epsilon from Run-centred values without
  removing each condition's across-Run mean (uncentred second moments), so a fixed condition offset
  changed epsilon. MNE 1.12.1 `f_mway_rm(correction=True)` uses the same expression, so agreement
  with MNE did not validate the textbook estimator.
- **Estimator now.** The covariance of the double-centred residual (Run and condition means removed;
  the P12 within-Run centring is kept), `/ 23`, then `tr(V)^2 / (3 tr(V V))` clipped to [1/3, 1].
  This equals `scientific_stats.greenhouse_geisser_epsilon` (`H S H`, `np.cov`).
- **Oracles.** F and uncorrected p: MNE `f_mway_rm`, unchanged. Epsilon and corrected p: an
  independent reference (`_reference_greenhouse_geisser_epsilon`: orthonormal Helmert contrast
  scores, then their sample covariance), replacing the MNE corrected-p oracle. Tolerances unchanged
  (rtol 2e-11, atol 2e-12); a mismatch raises `greenhouse_geisser_reference_mismatch`.
- **Unchanged.** Observed F, cluster threshold, cluster mass and cluster p (the permutation path,
  `_permuted_f_batch`, uses F only), the schedule and seed, BH-FDR, the cluster policy id.
- **Policy id bumped to v2** (PM ruling, issue #588, 2026-11-12 17:25Z): `POINTWISE_POLICY_ID` is
  `experiment1_pointwise_gg_bh_maps.v2`; the frozen v2-v5 builders keep
  `POINTWISE_POLICY_ID_V1_HISTORICAL` (`.v1`) and their digests reproduce. v6 is changed in place
  (pre-freeze, as D-94 / PR #480): `maps.pointwise_policy_id` v2 plus
  `pointwise_greenhouse_geisser_estimator` and `pointwise_corrected_p_reference`. v6 digest
  `sha256:1efed557...a134` -> `sha256:ea2a0317d9284725c1ea315ba1d054d2100e7c4c8a78be49feca0c3cf52f951f`;
  ordinary policy digest `sha256:eaad9d12...2222` -> `sha256:c35d6b260f87f2e003b7e4340783f30d05adb207585c47a0d6c7e8f276cdfacb`.
- **Preregistration.** No v0.12 sentence is contradicted: `:1553` names MNE for the observed
  statistic only (unchanged). The deviation is from MNE 1.12.1's implementation, not from the
  preregistered method.
- **Tests.** `tests/test_astra_r03_map_gg.py` (3 RED before, 5/5 GREEN after) and
  `tests/test_p23_d133_map_gg_residual_covariance.py` (tier 1; 7 RED before, 7/7 GREEN after):
  offset invariance (seeds 19, 157), single-point map epsilon equals the scalar epsilon, the full
  16 x 5 map equals the reference, the reference check rejects a 1e-9 relative error, and the P12
  large-Run-gain cells still agree with the scalar epsilon.

## D-96: B SD Run spectrum (2026-11-13)

**Decision.** His reply "D-96: B" (issue #588 comment 6854296348); the PM's reading in the same comment:
"The not-evaluable SD epoch is left out of the SD Run spectrum (and what uses it) too." What follows is
the crew's description of the build. `eeg/analysis/run_features.py` (`aggregate_run_spectra`) averages
the linear Welch PSDs of the condition's evaluable SD epochs only: 24, or 23 when one is lost within the
D-96 floor (at most 1 of 24, `eeg/extraction/sd_epoch_floor.py`). An SD condition over the floor, or one
missing an epoch for any other reason, gets no Run spectrum (NaN, mask 0), as before. The live spectrum
always averages its 24 epochs. The feature manifest records the left-out epochs per condition
(`sd_run_spectrum_exclusion`); verification accepts a 23-epoch SD cell only when that record says so;
`prepare_scientific_inputs` compares the record condition by condition with the D-96 list the SD cell
uses and refuses a difference (`scientific_sd_run_spectrum_exclusion_mismatch`), and flags features that
carry no record (`sd_run_spectrum_exclusion_record`). The feature config id is now
`experiment1_continuous_full_10s_features_v3`, so v2 features are rebuilt from the stored extraction,
never reused.

Consumers of the SD Run spectrum: the two preregistered broad sensor-frequency maps (the SD
four-condition map and the Stream x Condition map, cluster permutation and pointwise FDR,
`eeg/analysis/scientific_service.py:588-620`), the Welch overlay, the Run-condition frequency heatmaps,
the 50 Hz mains map, the supporting difference-of-differences card input, the D-54 noise floor and the
MATLAB/HDF5 export. None assumes 24 epochs per cell. The D-54 noise floor pools the cells weighted by
their retained-epoch counts (`run_psd_used_epoch_count`), so every retained epoch weighs the same, as
D-54 says ("over all retained epochs"), and it reports the retained-epoch count per rail. The default
HDF5 export carries `run_psd_epoch_count` and the exclusion record. The D-100 drop recompute uses the
cells only, not the spectrum, so it needs no change. On the 24 technical-validation Runs no SD epoch is
not evaluable, so no number changes.

B as worded did not reach three outputs that do not use the SD Run spectrum: the per-epoch frequency
heatmap, the Morlet figure and the legacy 20/35 Hz `run_cells.v1.jsonl` SD cells. That question is now
decided: the human researcher, via the PM, "fix it if it can be done in parallel with other fixes" (the
legacy file) and "as above" (heatmap and Morlet), issue #588 comments 6858319691 and 6858445414. All
three now leave the not-evaluable SD epoch out (PR #649; the follow-on subsections below). The heatmap's
"at least 12 of 24 Runs" is the PM's display rule, used because the code had no minimum-Run threshold.
Record:
`docs/coordination/D96B_SD_SPECTRUM_2026-11-13.md`. Tests:
`tests/test_d96b_sd_spectrum_leaves_out_not_evaluable.py`.

### D-96: B follow-on: legacy Run cells and per-epoch heatmap (2026-11-13)

**Decision.** The human researcher, via the PM (issue #588 comment 6858445414): "fix it if it can be
done in parallel with other fixes" (the legacy cells) and "as above" (the heatmap). This supersedes the
"Not changed" entries above for these two outputs (the Morlet figure is a separate lane).

- **Legacy 20/35 Hz Run cells** (`run_cells.v1.jsonl`, research export only;
  `eeg/analysis/run_features.py`, `build_legacy_run_cells`). An SD cell averages the condition's
  evaluable SD epochs, exactly as `aggregate_run_spectra`: complete with 24, or 23 within the D-96 floor;
  over the floor (`unavailable_d96_sd_epoch_floor_not_met`) or short for any other reason, no value. The
  live cells are unchanged. Records are `direct_run_cell.v2` and carry `excluded_sequence_indices` and
  `excluded_epoch_count`; the manifest's `run_cells` block names the D-96 record they follow
  (`sd_run_spectrum_exclusion`), and verification (`verify_legacy_run_cells`) refuses a cell that
  disagrees with it. The feature config id stays `..._features_v3`: a saved publication without the
  `run_cells` block is rebuilt rather than reused. The research export carries the epoch count:
  `run_condition_cells_long.csv` gains `excluded_epoch_count` (next to `included_epoch_count`), and
  `run_level_wide.csv` gains one `n_<stream>_<pipeline>_c<condition>_f<target>_epochs` column per value.
- **Per-epoch frequency heatmap** (`eeg/analysis/scientific_inputs.py`). Each Run's D-96 not-evaluable
  SD epoch is left out of its slot; a slot averages the Runs that have it (for example the mean over 23
  Runs) and is drawn when at least 12 of the 24 Runs have it (`HEATMAP_MINIMUM_CONTRIBUTING_RUNS`,
  `eeg/analysis/scientific_policy.py`; no existing minimum-Run threshold was found in the analysis code,
  so the PM's 12 of 24). The saved contributing-Run count is drawn on the SD chart (`n=23` above the slot,
  and a list under the axis; `eeg/reports/svg.py`) and the SD caption says so. The rule is in policy v6
  in place (heatmap policy id `.v2`): v6 digest `sha256:ea2a0317...` ->
  `sha256:8f5bcec681f6eb82175565e9f0c9c71a12081d70d116805876045948cae4a6b3`, ordinary
  `sha256:c35d6b26...` -> `sha256:a3458081e186ca46a47673570b2817eba58d7da49659958899ec1081c099d1c5`;
  v2-v5 keep their content and digests. The Q-08 methodology re-pin to v1.0 (PR #650) then moves both in
  place (v6 cites the pinned v1.0): v6 `sha256:8f5bcec6...` ->
  `sha256:df62af6513e433c5da0437711101a8d66527df6a0d3f1890dc1d3b92bfdcb27f` (current), ordinary
  `sha256:a3458081...` -> `sha256:692d77cb59d4577aa077b57aa8304d9c7e7060d038197e885afe1d7b3994eeb5` (current). In the D-100 drop sensitivity the slot also skips the repaired
  SD epochs that mode drops.

On the 24 technical-validation Runs no SD epoch is not evaluable, so no number changes. Tests:
`tests/test_perepoch_a_legacy_cells_and_heatmap.py`.

### Morlet figure (D-96: B follow-on, 2026-11-13)

Decision (via the PM, issue #588 comment 6858445414), the human researcher: "fix it if it can be done
in parallel with other fixes" and "as above" (heatmap and Morlet). The SD Morlet time-frequency figure
now leaves out the SD epoch D-96 calls not evaluable, as the SD Run spectrum does. The list is the D-96
count itself (`sd_epoch_floor`, read from each epoch's `sd.sd_evaluability`, same `sequence_index`
coordinates as `aggregate_run_spectra` and the SD cell); an epoch without it fails closed
(`scientific_sd_d96_evidence_missing`). In `eeg/analysis/visualizations.py` (`morlet_power`):

- Averaged panel: per Run, the mean over the condition's evaluable SD epochs (24, or 23 within the
  D-96 floor), then the equal-weight mean over the 24 Runs (unchanged order).
- Per-occurrence strip: each occurrence slot is the mean over the Runs that have that SD epoch (23
  when one Run lost it); a slot no Run has stays blank.
- The live panels are unchanged (always 24 epochs, 24 Runs).
- The counts behind every panel are saved in `morlet_power.v1.json`: `averaged_epoch_count` (per
  condition), `averaged_run_count`, `occurrence_run_count` (4 x 24), and the list of left-out epochs
  (`sd_not_evaluable_left_out`). The report (`eeg/reports/publication_figures.py`) shows a count only
  where it is short ("80 Hz condition (575 of 576 epochs)"; "occ. 5: 23 Runs"), so a full figure looks
  as before; a descriptor saved before the counts existed draws as before.
- Visualization policy id `..._full_10s.v4` -> `.v5`; the Morlet policy records `sd_epoch_rule`.

Descriptive only: no test, threshold or estimator reads the Morlet figure. On the 24
technical-validation Runs no SD epoch is not evaluable, so the figure is the same. Tests:
`tests/test_perepoch_b_morlet_leaves_out_not_evaluable.py`.

## M1 report finality: the binding wording is a stage contract (PR #745, 2026-11-24)

A Main report is a FINAL_EMPIRICAL_REPORT only when its six report-authority slots are
bound. The slots are bound once, when the Main dataset is created
(`eeg/extraction/report_authority.py`), and saved with it; the analysis copies them. At
report time the finality gate (`eeg/reports/finality.py`) runs the same binder again over
the records on file (the freeze record, the accepted Run manifests) and requires the
result to equal the saved slots word for word. **The binding wording is therefore a stage
contract between dataset creation and reporting.** Changing that wording after Main data
exist makes every saved Main dataset non-final: it means rebuilding the dataset and
re-running the analysis, not only regenerating the report. No result is recomputed by
the gate; it only compares. The gate also requires, from the records on file, that the
study phase is collection complete or analysis unlocked, that the study-state
transition journal holds the PREREGISTRATION_FROZEN event carrying the dataset's
freeze-record digest, and that the dataset's entries are exactly the study's Runs
(`run_001` to `run_024`), each once and each the accepted attempt in
`experiment1/main/accepted_attempts.json` (second stats-review of #745, F1-F3). Tests:
`tests/test_report_authority_binder.py`.

## v8: D-178 third harmonics exploratory; D-179 equivalence tests and both forms (2026-12-05)

Recorded by the human researcher (category 1), relayed as PM pm397 on issue #588. Policy
`experiment1_run_level_primary_analysis.v8` supersedes v7; v7 is frozen at
`sha256:c54d8df5...`, v8 is `sha256:b6d21013...`, ordinary `sha256:48589027...` (re-pinned by the fix-forward, S-F1: v8 first pinned at `sha256:7c783d4e...`, ordinary `sha256:9cd8473d...`).

- **D-178.** H2a.3 and H2b.3 leave the confirmatory set. Four confirmatory families remain (H1,
  H2a.1, H2a.2, H2b.2), eight tests each, 32 in all, Holm within each family as before. The two
  third-harmonic families are still computed and reported, labelled exploratory: decision
  `exploratory_no_decision`, unadjusted one-sided p, a descriptive Holm flag kept for reference
  only, in no confirmatory Holm family. Reason recorded in the saved output and the report: the
  converter's sinc filter weakens the third harmonics by 40 to 83 dB, and 72 Hz is not a clean
  control for the 120 Hz third harmonic (5 x 72 = 358.43 Hz vs 3 x 120 = 358.42 Hz).
- **D-179 equivalence.** Beside each of the 32 confirmatory tests, two one-sided t tests (TOST) on
  the same run-level contrast and unit (24 Runs or 12 pair means): bounds -3 and +3 dB, each at
  alpha 0.05, with the 90% CI. `eeg/analysis/scientific_stats.py::tost_equivalence` reuses
  `run_level_one_sample_t`. Labels: "effect detected" (Holm-significant), "equivalent within 3 dB"
  (TOST significant), "inconclusive". No multiplicity correction. A test both Holm-significant and
  TOST-equivalent is labelled "effect detected" (equivalence never alters a confirmatory verdict)
  and listed in `effect_detected_and_equivalent`. With identical effects exactly on a
  bound (zero variance) the 90% interval lies on the closed bound but the p rule reports not
  equivalent; this is the only case where the two statements differ.
- **D-179 both forms.** Every test (exploratory included) saves both forms (`both_forms`: 24-Run
  and 12-pair-mean), the run-order check's outcome and which form it designates; only the
  designated form decides. An odd Run count leaves the pair form not evaluable, so a test whose
  run-order check trips at an odd count is not evaluable (and so is its family, D-82(b)), while its
  Run form is still saved and printed beside it, deciding nothing.
- **Proof.** `tests/test_pcount_decision_floor_and_report.py` takes exactly the D-178/D-179
  additions out of the saved confirmatory output and reproduces the pre-change digests byte for
  byte at 8, 10 and 24 Runs: no confirmatory number moved.
- **Calibration (C) not re-run.** `channel_level_calibration.evaluate_campaign` still counts six
  families and has no TOST or forced-basis counting; it must be extended before the four-family,
  TOST and both-forms calibration can be produced.
- **Fix-forward (stats-review and methodology-review, CHANGES_REQUIRED).** v8 now also names the four
  confirmatory families as `multiplicity.primary_families` and `primary_run_level.decision_source_rule =
  d178_four_confirmatory_families_raw_form`; the robustness families still cover all six D-78 families,
  robustness only (`robustness_families_scope`); v4-v7 are byte-unchanged. The D-100 sensitivity
  relabel maps the decision-derived equivalence labels to `sensitivity_no_decision` and drops
  `effect_detected_and_equivalent`. Every table prints an exploratory row's one-sided p, not adjusted
  (or a dash where the column is a Holm p, as in the summary's `key_results`), with the family marked
  "(exploratory)"; the saved descriptive Holm flags stay unprinted. Which p the preregistration states
  for the exploratory rows is the human researcher's choice. A report built from an output saved before
  D-178 (no `confirmatory_family_ids`) is worded for six confirmatory families
  (`eeg/reports/report_text.py::six_family_wording`, the same precedent as the pre-D-149 four-test
  wording). At that date the calibration and run-dependence maxima quoted in the report were over the six
  simulated families (upper bounds for the four confirmatory ones, and the report said so); superseded by
  calibration C below.
- **PM rulings pm403.** Exploratory p values are printed unadjusted, labelled so, with no Holm
  column in the exploratory tables and no false-positive clause; only the designated form of a test
  gets a label; a test both significant after Holm and within 3 dB keeps "effect detected" with the
  note "(also within ±3 dB)" beside it wherever the label is printed (pending the human researcher's
  answer); the methodology authority manifest stays at v7 (ledger T-514).

## Calibration C: the four confirmatory families, both unit bases, the equivalence tests (2026-12-05)

PM pm397 item C and pm403. Built in `tools/calibration_c/` (outside the runtime tree: the runtime
fingerprint does not move); the record, once run, is `docs/calibration/four_family_calibration_c.v1.json`
(schema `experiment1_four_family_calibration_c.v1`). The six-family records
(`option_c_channel_level_calibration_grid.v2.json`, `run_dependence_simulation.v2.json`) and their tools are
unchanged.

- **Same campaigns.** The nine noise-grid cells use the D-149 generator, its option-1b multipliers (read from
  the grid record) and its seed function, so each campaign is the same campaign as in the grid record; the 15
  dependence cells (AR(1) lag-1 0.3, 0.5; drift across Runs 0.5 and 1 run-SD; drift within Runs 0.15 dB/min; at
  correlations 0, 0.5, 0.9, noise 1x) use `tools/run_dependence/simulate.py` (spec v2) and its seed namespace.
  The assumed noise SDs are kept. Counts: 10,000 null and 2,000 power campaigns per placement and amplitude
  (the records' own counts). At full counts the merge refuses unless every designated four-family hit count
  equals the six-family record's count (the paired check).
- **Counted.** Only H1, H2a.1, H2a.2, H2b.2 (D-178). Three bases per family: `designated` (the production
  decision, each test's own run-order check), `forced_24_runs` and `forced_12_pair_means` (the production Holm
  over the eight saved `both_forms` p values of that basis). Per family and study-wide (any of the four)
  false-positive rate and power, each with a 95% Clopper-Pearson interval and `mc_se`; the run-order switch
  rate; the designated labels; the mean null contrast per test.
- **Equivalence at zero effect is not a false-positive rate.** At a true contrast of 0 dB the equivalence
  null (|mean| >= 3 dB) is false, so "equivalent within 3 dB" there is a correct conclusion: the record names
  that figure `rate_at_zero_effect` (the equivalence tests' power at 0 dB). The false-equivalence rate (the
  TOST's type-I error) is the rate at a true contrast of exactly +3 or -3 dB: the extra part
  `tost_boundary` (the 9 noise-grid cells and the 6 AR(1) dependence cells, 2,000 campaigns per sign),
  marked `extra: true`; the planted effect moves every test's Run contrast by exactly 3 dB, through the
  AR(1) mixing too (tested). Each cell and sign reports the mean over the 32 tests with a campaign-level
  95% interval beside the maximum per-test rate, which is marked as a maximum over many estimates.
- **Preregistration figures.** `preregistration_figures.<basis>` holds the study-wide rate (highest of the
  nine grid cells, and all nine) and the highest per-family rate for no dependence (1x cells), lag-1 0.3,
  lag-1 0.5, drift across Runs (both sizes), drift within Runs. `conclusions` decides "serial correlation makes
  the test liberal" and "drift did not raise the rate" with the report's own functions
  (`eeg.reports.dependence_figures.serial_exceptions`, `drift_exceptions`) on the four-family
  `DependenceFigures` fields, which the record also carries (`dependence_figures_four_families`).
- **Evidence and provenance.** Both six-family records are pinned by sha256 in the spec. The merge records
  the merging script's sha (it must equal the parts'), uses the campaign counts the parts actually hold,
  and writes every raw part as one deterministic gzip,
  `docs/calibration/four_family_calibration_c.v1.parts.json.gz` (sha256 in the record), committed with it.
- **Run.** `WORKERS=10 timeout 1800 tools/calibration_c/run_c.sh`, repeated until it exits 0: 63 parts, each
  one bounded, resumable command; no part starts after 1,200 s of an invocation (exit 10 = re-run; exit
  codes and the orphan check after 124 are in the script header). A full-run scratch refuses a reduced
  part; a part re-made after the merge triggers a re-merge. Tests:
  `tests/test_calibration_c_four_families.py` (stats-review of PR #808, S-1 to S-10).
- **What the report quotes.** `eeg/reports/calibration_figures.py` (`FOUR_FAMILY_CALIBRATION`) and
  `eeg/reports/dependence_figures.py` (`DEPENDENCE`) hold the `designated`-basis figures of this record,
  printed by `tools/final_rates/calibration_literals.py --four-family-record` and
  `tools/final_rates/dependence_literals.py`. Across the four families, highest over cells: 0.1560 (95%
  interval 0.1489-0.1633; noise 0.5x, correlation 0); the lowest of the nine cells is 0.0948. Highest
  single-family rate over the nine cells: 0.0469 (H2a.2, noise 2x, correlation 0; 0.0428-0.0512); every
  per-family gate passes. No report sentence quotes a false-equivalence rate. Power figures are
  unchanged (grid record; same campaigns). An output saved before D-178 is still worded with the
  six-family figures (`SIX_FAMILY_DEPENDENCE`, `DECLARED_RATE_CALIBRATION`). Pins:
  `tests/test_calibration_c_report_figures.py`.
