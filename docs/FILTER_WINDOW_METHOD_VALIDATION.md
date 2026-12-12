# Continuous filtering and full retained-window validation

> **D-79 note (2026-10-29).** The measurements below were taken on the
> pre-D-79 pipelines (standard-clean, no-notch, BrainFlow). The current
> context-requiring forms are `highpass_notch` and
> `highpass_notch_lowpass40` (`eeg/testing/filter_window_validation.py`
> `PIPELINES`); the 0.75-s H1-H3 authority check
> (`tests/test_filter_window_validation.py::test_production_processing_passes_point_75_second_h1_h3_authority`)
> passes for both at 125 and 250 SPS, with targets above 40 Hz excluded for
> the low-pass form (not applicable by D-79). The acquisition context stays
> 1.5 s. The full 1,638-case matrix was not re-run for the low-pass form.

## Decision

`RECOMMEND_CONTINUOUS_FULL_10S`

The candidate is numerically viable with a practical, explicit context contract. At the strictest tested decision threshold (maximum H1-H3 target-power error no greater than 0.01 dB), the controlling Wireless path needs 0.75 s of same-condition filter pre-context and 0.75 s of same-condition filter post-context. Both SciPy pipelines give the same threshold. This is a method recommendation, not a production switch: the current pipeline remains unchanged, and the protocol does not yet guarantee the post-context.

`APPROVED_SETTLING_DURATION = NOT_YET_FROZEN`

The future pre-side contract is therefore `REQUIRES_APPROVED_SETTLING >= 0.75 s` if the investigator selects the 0.01-dB criterion. The existing inter-epoch order has no guaranteed same-condition duration after `CONDITION_END` and before the next refresh request:

`POST_FILTER_GUARD_NOT_CURRENTLY_GUARANTEED`

## Current ownership and processing

Wireless acquisition is owned by `ContinuousRunWriter` in `eeg/protocols.py`. Its integrity writer opens at protocol start, before pre-baseline/preflight work, accepts every 125-SPS 16-channel row while the Run is active, and closes only when the protocol is stopped after postflight. SD recording starts at the same protocol-start boundary and is stopped by the final protocol stop/ingest path. Thus the authoritative Wireless CSV and original 250-SPS SD file are continuous across retained epochs, refresh settling, excluded boundary operations, and preflight/postflight.

Ordinary extraction in `eeg/extraction/ordinary.py` does not persist a continuous span. For each identified `[CONDITION_START, CONDITION_END)` interval it:

1. selects Wireless rows with timestamp `searchsorted(..., side="left")` bounds (`eeg/extraction/live_selection.py`);
2. maps the host boundaries into SD sample coordinates with the primary affine sample-to-time fit and uses ULP-tolerant mathematical ceil for both half-open bounds (`eeg/extraction/sd_selection.py`);
3. appends only that retained slice to per-path part lists; and
4. concatenates the 96 retained slices.

With complete data, `live_values_uv.f64.npy` owns 120,000 rows by 16 channels and `sd_values_uv.f64.npy` owns 240,000 rows by 16 channels. Each epoch's `offsets=[start, stop]` address its location in the retained-only concatenation; `source_persisted_bounds=[start, end]` preserve the corresponding original-source row bounds. Excluded between-epoch samples do not survive in the extraction artifact, although they remain in both authoritative raw recordings.

Run-feature generation in `eeg/analysis/run_features.py` slices those offsets, transposes each epoch to 16 by 1,250/2,500, calls `process_epoch()`, then calls `welch_density()`. The current SciPy path is exactly:

`isolated retained 10 s -> fourth-order 1-Hz Butterworth sosfiltfilt -> optional 50-Hz Q30 filtfilt notch -> crop 1 s per edge -> retained central 8 s`

The 1.000-s crop is an exact frozen sample contract in `eeg/analysis/processing.py` (125/250 samples per side). No quantitative rationale for exactly 1.000 s was found in the active code or focused tests before this validation.

The candidate must never filter the retained-only `epoch1 + ... + epoch96` array. The harness requires consecutive raw source indices and rejects a gap as an artificial concatenation.

## Known-answer design

The developer-only owner is `eeg/testing/filter_window_validation.py`; focused tests are in `tests/test_filter_window_validation.py`. It imports the current private `_process_scipy()` core, so filter order, coefficients, operation order, pad type, and pad lengths are the production definitions. `process_epoch()` and the active `welch_density()` were not changed.

For each case, a long stationary target signal with 30 s of same-condition context on both sides is filtered and its central retained 10 s is the gold output. Candidate signals place controlled transitions around the same interval and retain 16 deterministic, finite, non-identical channels. Channel powers are averaged linearly before conversion to dB through the current `whole_head_db()` policy.

All 12 frozen H1-H3 physical components are evaluated from `build_component_registry()`. The measurements below were taken with the registry at the nominal rates (72, 80, 90, 120 Hz), where folded coordinates are shared: at 125 SPS the 12 components occupy 10 unique coordinates; 35 Hz is shared by `condition_80_h2`/`condition_90_h1`, and 10 Hz by `condition_80_h3`/`condition_120_h2`. At 250 SPS the corresponding shared coordinates are 90 and 10 Hz, and the registry range extends through 120 Hz. At the final declared display rates (`experiment_manifests/experiment1_declared_display_rates.v1.json`) the registry has 12 unique coordinates on each path and none is shared: `condition_80_h3` and `condition_120_h2` stay 0.005 Hz apart (inside each other's target window) on both paths, so the harness builds two near-coincident tones there, and the registry still excludes each one's rate as a control for the other in both recordings; the SD-card range extends through the declared 120-Hz rate. The 0.75-s H1-H3 authority check in the D-79 note passes at the declared rates (`tests/test_filter_window_validation.py`). Additional 1-, 5-, and 50-Hz tones stress the high-pass vicinity and notch; 50 Hz is not promoted to an H1-H3 decision target because the primary pipeline intentionally nulls it.

Profiles were:

- A: stationary multi-tone, identical before/target/after;
- B: four registry-based transitions, one for each target refresh condition;
- C: deliberately non-physiological amplitude/phase discontinuity stress;
- D: deliberately non-physiological low-frequency/DC-step stress (approximately 9–11 mV offset steps plus a 4-mV, 0.23-Hz term).

Profiles C/D are numerical stress bounds, not claims about physical refresh EMI. The nominal guard grid was 0, 0.05, 0.10, 0.20, 0.25, 0.50, 0.75, 1.00, 1.50, 2.00, 3.00, 5.00, and 8.00 s; durations are rounded to the nearest integer sample separately at 125 and 250 SPS. Pre and post sweeps hold the other side at 12 s. A symmetric sweep is a cross-check. Threshold selection requires the threshold to remain satisfied at every longer tested guard, avoiding selection of an isolated oscillatory dip.

The primary metric is absolute error in whole-head H1-H3 target-window power in dB, using the current geometric ±0.5-Hz integration policy. Waveform RMS and maximum absolute errors are diagnostics.

Deterministic result digest: `dc0ec6a85eb757550d4892a326e23d8c9b37f22675994e458358b37659f53924`.

## Guard results

| Path/pipeline | Pre ≤0.10 dB | Pre ≤0.05 dB | Pre ≤0.01 dB | Post ≤0.10 dB | Post ≤0.05 dB | Post ≤0.01 dB | Worst profile/component |
|---|---:|---:|---:|---:|---:|---:|---|
| 125 SPS primary | 0.20 s | 0.25 s | 0.75 s | 0.20 s | 0.25 s | 0.75 s | D, `condition_120_h1`, 120-Hz physical -> 5-Hz Wireless |
| 125 SPS no-notch | 0.20 s | 0.25 s | 0.75 s | 0.20 s | 0.25 s | 0.75 s | D, `condition_120_h1`, 120-Hz physical -> 5-Hz Wireless |
| 250 SPS primary | 0 s | 0 s | 0 s | 0 s | 0 s | 0 s | D, `condition_80_h3`, 240-Hz physical -> 10-Hz SD |
| 250 SPS no-notch | 0 s | 0 s | 0 s | 0 s | 0 s | 0 s | D, `condition_80_h3`, 240-Hz physical -> 10-Hz SD |

The symmetric cross-check needs 0.25/0.50/0.75 s at 125 SPS for the 0.10/0.05/0.01-dB thresholds. At 250 SPS it needs 0/0/0.05 s. The independently swept values above are the required decision table; a single future bilateral guard should use the controlling 125-SPS values.

At zero one-sided context, the maximum pre/post errors were 0.63924/0.62889 dB for 125-SPS primary and 0.63921/0.62887 dB for no-notch. Corresponding median component errors were 5.37e-10/1.21e-9 dB (primary) and 4.18e-12/1.87e-11 dB (no-notch): the maximum is deliberately not averaged away and is concentrated in Profile D at the 5-Hz target. At 250 SPS, maxima were 0.007798/0.007608 dB primary and 0.007800/0.007610 dB no-notch; medians were below 5e-12 dB.

Zero post-context creates a maximum 0.62889-dB target error and plainly measurable waveform contamination in Profile D. With 8 s post-context the maximum target error is 2.90e-11 dB. Across the complete matrix, the largest waveform RMS and absolute errors were 558.92 and 5,424.00 microvolts, respectively, at the deliberately extreme stress transition. Profile A's maximum target error was 3.53e-12 dB.

### Outer recording edges

| Path/pipeline | Start ≤0.10 dB | Start ≤0.05 dB | Start ≤0.01 dB | End ≤0.10 dB | End ≤0.05 dB | End ≤0.01 dB | Zero-context max start/end |
|---|---:|---:|---:|---:|---:|---:|---|
| 125 SPS primary | 0 s | 0 s | 0 s | 0 s | 0 s | 0 s | 1.56e-5 / 5.41e-6 dB |
| 125 SPS no-notch | 0 s | 0 s | 0 s | 0 s | 0 s | 0 s | 1.56e-5 / 4.92e-6 dB |
| 250 SPS primary | 0 s | 0 s | 0 s | 0 s | 0 s | 0 s | 3.57e-7 / 9.32e-8 dB |
| 250 SPS no-notch | 0 s | 0 s | 0 s | 0 s | 0 s | 0 s | 3.57e-7 / 9.32e-8 dB |

These finite-file tests begin/end with the stationary target waveform and isolate SciPy file-edge padding, rather than introducing a physical transition. The current acquisition ordering is therefore guaranteed sufficient for these tested outer-edge thresholds: recording starts before preflight and ends after postflight, providing substantially more than the measured zero-second minimum. This does not replace the separate same-condition pre/post transition guard.

## Welch and current-method comparison

| Method | 125-SPS samples | 250-SPS samples | Segment starts | Segment count | Frequency spacing |
|---|---:|---:|---|---:|---:|
| Current central 8 s | 1,000 | 2,000 | 0, 2, 4 s | 3 | 0.25 Hz |
| Candidate full 10 s | 1,250 | 2,500 | 0, 2, 4, 6 s | 4 | 0.25 Hz |

The candidate uses the same one-sided density, periodic 4-s Hann, 50% overlap, constant detrend, arithmetic mean, and no-zero-padding choices. The unchanged 0.25-Hz grid means the current ±0.5-Hz target-integration geometry remains valid without modification.

For education, the current isolated-filter/crop method was compared with a matching long-filtered central-8-s gold, not with the candidate's different 10-s estimate. Its maximum target errors were 1.59e-6 dB (125 SPS, either pipeline) and 2.13e-8 dB (250 SPS, either pipeline). This confirms that the existing crop protects its own 8-s interval, but does not establish that discarding exactly 1 s per side is necessary. Direct equality with the candidate is neither expected nor required because the candidate adds one Welch segment and analyzes a different interval.

The candidate recovers 2 s per epoch. Across 2,304 epochs this is 4,608 s (76.8 minutes), a 25% increase from the currently analyzed 8-s interval. Welch segments increase from 6,912 to 9,216, or 33.3%. This is additional retained spectral information and potentially improved per-epoch precision, not a claim of increased statistical power.

## Operational implications

Current guaranteed inter-epoch order is:

`CONDITION_END -> timing-QC finalization -> excluded stabilization starts -> previous-epoch refresh audit -> next refresh request/verification -> WHITE/visual evidence -> pure WHITE restore -> approved refresh settling -> semantic readiness -> next CONDITION_START`

The ordering is guaranteed, but no minimum duration is attached to the work between `CONDITION_END` and the next physical request. Ordinary software execution time is not a filter guard.

| Boundary | Status | Finding |
|---|---|---|
| Pre-side | `REQUIRES_SETTLING_VALUE_CHECK` | Existing architecture can provide the context, but the future approved settling value must be at least the investigator-selected numerical minimum (0.75 s for ≤0.01 dB). |
| Post-side | `REQUIRES_NEW_GUARD` | No current same-refresh minimum precedes the next request. Add an excluded semantic hold (0.75 s for ≤0.01 dB). |
| First epoch | `REQUIRES_SETTLING_VALUE_CHECK` | Separate `initial_condition_preparation` supplies the same kind of pre-context once its approved value is checked; outer raw context is `GUARANTEED` for the tested threshold. |
| Last epoch | `REQUIRES_NEW_GUARD` | A final refresh audit and postflight recording exist, but no minimum same-WHITE duration is guaranteed before the later BLACK/sleep transition; outer raw context itself is `GUARANTEED`. |

Required future boundary order:

`CONDITION_END -> remain at same refresh / pure WHITE -> filter-isolation guard -> next refresh request -> verification -> WHITE restore -> refresh settling -> readiness -> next CONDITION_START`

The guard remains excluded from scientific data. The refresh-settling interval remains a distinct pre-epoch hardware/procedural interval and must not be described as the post-filter guard.

## Extraction architecture options

| Option | Identity/mapping and evidence | Storage/complexity | Main risk |
|---|---|---|---|
| A. Continuous extracted span | Clear derived-source identity; epoch records point into genuinely continuous Wireless arrays and separately affine-mapped SD arrays; excluded context is directly inspectable | Moderate, one simple extension of ordinary extraction | Must preserve exact source bounds and never imply Wireless/SD share sample indices |
| B. Direct raw filtering | Strongest proximity to raw authority; no continuous extracted duplicate | Repeats CSV/SD parsing, integrity, affine mapping, and source handling in feature generation | More implementation coupling and harder reproducible inspection |
| C. Per-epoch guarded extraction | Explicit local evidence and bounded storage | Overlapping duplication and more offset/edge contracts | Easy to omit/round a guard or accidentally filter an artificial concatenation |

Preferred future design: **Option A with minimal persistence**. Persist one genuinely continuous raw-aligned array per path across the scientific sequence plus excluded context, with epoch records pointing into each path's own coordinate system. Regenerate filtered forms when Run features are built and persist digests/policies as processing evidence. This is the smallest design that makes contiguity and excluded context directly auditable without coupling every analysis run to original file parsers.

### Float64 storage estimate

The exact arithmetic below assumes a 1,152-s design-sized signal per Run: 960 retained seconds plus 96 × 2 s of first/inter-epoch context. The 2-s value is a benchmark/storage assumption from the design default, **not** a frozen Main settling approval. Actual continuous raw recordings also include preflight, final audit, and postflight and will be longer. Each additional second costs 16,000 bytes for Wireless, 32,000 bytes for SD, or 48,000 bytes for one combined two-path representation.

| Representation | Per Run bytes | Per Run GiB | 24 Runs bytes | 24 Runs GiB |
|---|---:|---:|---:|---:|
| Continuous Wireless float64 | 18,432,000 | 0.01717 | 442,368,000 | 0.41199 |
| Continuous SD float64 | 36,864,000 | 0.03433 | 884,736,000 | 0.82397 |
| One combined derived pipeline | 55,296,000 | 0.05150 | 1,327,104,000 | 1.23596 |
| Two combined derived pipelines | 110,592,000 | 0.10300 | 2,654,208,000 | 2.47192 |

Minimal continuous extracted raw-aligned arrays total 55,296,000 bytes per assumed Run. Raw-aligned plus persisted primary totals 110,592,000 bytes. Raw-aligned plus primary and no-notch totals 165,888,000 bytes (0.15450 GiB) per Run, or 3,981,312,000 bytes (3.70789 GiB) across 24 Runs.

### Filtering-only runtime

Three repeats were timed on deterministic 16-channel arrays. The continuous case processes 1,152 s, 20% more samples than the 960-s retained-only current case.

| Method | SPS | Pipeline | Samples/channel | Median wall time | Relative ratio |
|---|---:|---|---:|---:|---:|
| 96 isolated 10-s epochs | 125 | primary | 120,000 | 0.12960 s | 1.000 |
| one continuous Run | 125 | primary | 144,000 | 0.08512 s | 0.657 |
| 96 isolated 10-s epochs | 125 | no-notch | 120,000 | 0.09449 s | 1.000 |
| one continuous Run | 125 | no-notch | 144,000 | 0.04401 s | 0.466 |
| 96 isolated 10-s epochs | 250 | primary | 240,000 | 0.17072 s | 1.000 |
| one continuous Run | 250 | primary | 288,000 | 0.15934 s | 0.933 |
| 96 isolated 10-s epochs | 250 | no-notch | 240,000 | 0.11437 s | 1.000 |
| one continuous Run | 250 | no-notch | 288,000 | 0.08541 s | 0.747 |

Continuous filtering was faster in this focused benchmark despite processing more samples, principally because it avoids 96 short-call boundaries. Input-array footprints were 15.36/18.43 MB at 125 SPS and 30.72/36.86 MB at 250 SPS for epoch-total/continuous; SciPy's transient internal allocations were not presented as a measured peak-memory result.

## Smallest future implementation plan

1. Extend ordinary extraction with per-path continuous scientific-sequence-plus-context arrays, exact raw bounds, Wireless timestamps, SD affine mapping evidence, and epoch pointers. Do not filter the existing retained-slice concatenation.
2. Add an excluded post-epoch same-refresh/pure-WHITE hold. If the investigator selects ≤0.01 dB, make its guaranteed minimum 0.75 s and require the approved refresh-settling authority to be at least 0.75 s.
3. In Run-feature processing, filter each genuinely continuous path once for high-pass-only and high-pass-plus-notch, then select complete 10-s epoch windows.
4. Add a new full-10-s processing/sample contract and exact four-segment Welch evidence while retaining the old active contract until the method switch is explicitly approved.
5. Persist continuous input/output digests, source bounds, guard durations, filter identity, and epoch-to-array coordinates in processing evidence.
6. Update focused processing, extraction, Run-feature, boundary-order, synthetic-fixture, and known-answer tests. BrainFlow, primary SciPy, and no-notch SciPy are the current context-requiring production paths; the formal low-pass trap is retired.
7. Only after investigator approval, update the preregistration and report narrative in separate tasks and rerun the required synthetic evidence campaign.

## Investigator decision and current status

The continuous architecture above is now current: one gap-free span per path,
one filter call per path/pipeline, exact 10-second pointers, no crop, and four
Welch segments. Every epoch has a validated same-refresh pure-WHITE 0.75-second
post guard. The retired low-pass diagnostic intentionally suppressed the
250-SPS 120-Hz target with a 60-Hz low-pass; comparing tiny residual powers in
dB produced an ill-conditioned 5.50-second threshold. That target is not a
retained primary or sensitivity estimate, so 5.50 seconds is not Main
acquisition timing.

## Deferred work and protections

`CURRENT_PRODUCTION_PROCESSING_CHANGED = YES`

`STATISTICAL_METHOD_REVIEW = NEXT_TASK`

`PREREGISTRATION_UPDATE = DEFERRED`

`REPORT_REDESIGN_UPDATE = DEFERRED`

`HARDWARE = NOT_RUN`

`FULL_SYNTHETIC_CAMPAIGN = NOT_RUN`

No active extraction, processing, statistics, preregistration, report bundle, hardware workflow, or synthetic campaign was modified or run by this validation.

`RECOMMEND_CONTINUOUS_FULL_10S`
