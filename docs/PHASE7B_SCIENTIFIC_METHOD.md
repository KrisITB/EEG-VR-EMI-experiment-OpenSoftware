# Phase 7B scientific method

> Migration status: the active methodology is
> [`preregistration_experiment1_checkpoint_v0_9.md`](../preregistration_experiment1_checkpoint_v0_9.md).
> The narrow diagnostic policy below is deprecated and nonselectable for new
> main-experiment analyses. Technical-validation features are permanently
> blocked, and main-experiment features require `analysis_unlocked`.

Checkpoint 3 implements the active v0.9 scientific calculations in
`eeg.analysis.scientific_service` under
`experiment1_exploratory_analysis.v1`. That service consumes only the explicit
complete 24-Run dataset and ordinary
`experiment1_continuous_run_features_manifest.v2` authorities. Current Run
features use `experiment1_continuous_full_10s_processing.v4`: one contiguous
Wireless span and one separately aligned contiguous SD span are filtered once
per formal pipeline, then exact 10-second epoch pointers are sliced. There is
no analytical crop. Welch uses four periodic-Hann 4-second segments beginning
at 0, 2, 4, and 6 seconds with 0.25-Hz spacing.

> **D-79 (human researcher, 2026-10-29; issue #2 comment 6498804727).** The
> formal inventory is now the three data forms of
> `experiment1_continuous_full_10s_processing.v5`: `raw` (decides),
> `highpass_notch` (1 Hz high-pass + 50 Hz notch, supporting) and
> `highpass_notch_lowpass40` (+ 40 Hz low-pass, supporting; targets above
> 40 Hz not applicable). The no-notch and BrainFlow variants and their code
> were deleted. The confirmatory structure is D-78's six families (see
> `docs/STATISTICAL_METHOD_VALIDATION.md`, "v4"). The paragraph below is the
> pre-D-79 record.

The formal pipeline inventory was `raw_descriptive`,
`scipy_standard_clean`, `scipy_no_notch`, and
`brainflow_standard_clean`. `scipy_low_pass_trap` is retired from current
scientific processing. It was a deliberately destructive 60-Hz developer
demonstration, not a primary or sensitivity estimate used to establish the
Experiment 1 conclusion. Its 250-SPS diagnostic compared the intentionally
suppressed 120-Hz coordinate with near-zero residual power, making the dB
difference ill-conditioned. The resulting 5.50-second diagnostic threshold is
therefore not acquisition authority.

Acquisition retains a 1.25-second same-refresh, pure-WHITE post-epoch filter
isolation guard, including after the final epoch (`FILTER_ISOLATION_CONTEXT_S`,
`eeg/contracts/timing.py`; 0.75->1.25 s, measured 2026-09-12, round 9 item 4 —
see `docs/methods/FILTER_CONTEXT_DERIVATION_2026-09-13.md`). Refresh-settling
technical validation separately uses
`ceil_to_0.5(worst_combined_settling + 1.25 seconds)` under method v3; no
settling duration is automatically approved.

The unchanged statistical calculations are:

* four H1 and eligible H2/H3 four-condition LMMs and Holm families (D-149: the
  mixed model stays on the whole head with Holm sets of four; the confirmatory
  families now hold eight tests, four refresh rates on two regions);
* 2×4 repeated-measures ANOVA, exact Pratt signed-rank/Hodges–Lehmann, and
  Friedman sensitivities;
* H1 leave-one-Run-out refits; and
* three MNE-verified cluster maps plus three matching pointwise GG/BH-FDR
  maps.

The current policy has no selectable TOST/W-TOST method, no result-dependent
fallback or model selection, and no method voting. Checkpoint 4 now projects
these saved results through a separate render-only policy and source map;
it does not add calculations.

The current authority does not yet save render-ready processing-comparison
summaries. Historical synthetic reports and the superseded design note remain
unchanged; report-method and preregistration-method updates are deferred until
after the statistical-method review.
