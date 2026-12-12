# Experiment 1 Scientific Report Methods

The current report service consumes one explicitly named, completed ordinary
Experiment 1 analysis. It verifies the saved analysis, dataset, Run-feature
references, result states, and listed artifacts, then creates a new report
publication. It never filters data, calculates PSD or target power, fits a
model, runs a test, applies multiplicity, changes Run inclusion, or substitutes
a supporting result for a primary result.

## Scientific-report CMS

The report has three deliberately bounded presentation layers:

1. `eeg/reports/scientific_report.py` owns the fixed study title, scientific
   narrative, section order, figure policy, and deterministic primary-result
   sentence templates.
2. `eeg/reports/results_summary.py` projects exact values and states from the
   saved analysis into those fixed slots. `report_summary.v4.json` retains the
   machine source sets, artifact identities, sizes, and hashes.
3. `eeg/reports/appendix.py` projects detailed saved QC, Run diagnostics,
   robustness, and technical evidence. The result-blind preregistration
   attachment under `preregistration_attachment/` is saved data; its former
   generator (`eeg/reports/preregistration_template.py`) had no caller and was
   deleted (audit C18, D-28).

HTML, Markdown, TeX, and optional PDF use the same eleven-section body:

1. Study Overview
2. Experimental Design and Acquisition
3. Sampling-Path / Folding Model and H1-H3 Coordinates
4. Signal Processing and Statistical Methods
5. Dataset and QC Summary
6. Primary H1-H3 Results
7. Supporting and Robustness Analyses
8. Spectral and Spatial Evidence
9. Exploratory and Acquisition-Context Analyses
10. Interpretation and Limitations
11. Reproducibility and Provenance

`MAIN_EXPERIMENT` and `PIPELINE_TEST` use this same structure. A pipeline-test
report adds one prominent title-page warning, one compact repeated PDF/print
header, and an HTML warning banner. It does not repeat the warning before every
section. Technical-validation and historical pilot purposes are not accepted
by the current scientific-report service.

## Primary-result semantics

All 12 preregistered H1-H3 components remain visible. Their reader-facing
states are determined only from the saved Run-level pathway conjunction and
the separate four-component H1, H2, or H3 Holm family:

- `Reject H0`
- `Fail to reject H0`, followed by a fixed statement that non-rejection does
  not establish absence or practical equivalence
- `Not evaluable`, when the saved Run-level pathway pair or family is not evaluable

> **D-149 note.** The confirmatory structure is now six families of eight tests
> (four refresh rates on two regions, the whole head and Fp1/Fp2), Holm over the
> eight; the four-component families above describe the earlier design. Every
> calibration figure the report quotes (all nine across-family rates of the
> nine-cell grid, the highest per-family false-positive rate and the lowest power)
> is read from `eeg/reports/calibration_figures.py`, filled from
> `docs/calibration/option_c_channel_level_calibration_grid.v2.json` (the grid at
> the final declared display rates; `...grid.v1.json` is the nominal-rate history and
> is not quoted); the noise levels of that simulation are assumed, not estimated
> from data. No figure from the four-test calibration is printed.
>
> **Run-order sensitivity.** The run-order rule is unchanged. The report states, after the
> run-order calibration sentence and in each family table's note, how the per-family
> false-positive rate changes when successive Runs are correlated or drift (synthetic data,
> assumed noise levels). The figures are read from `eeg/reports/dependence_figures.py`,
> filled from `docs/calibration/run_dependence_simulation.v2.json` with
> `tools/final_rates/dependence_literals.py`; until then the report says "pending". Whether
> the report says serial correlation makes the test liberal, and that linear drift does not,
> is decided from those figures with a tolerance of two Monte Carlo standard errors.

H1-H3 Wilcoxon/Hodges–Lehmann robustness, sensitivity-only nested LMM,
H1 repeated-measures ANOVA and Friedman,
leave-one-Run-out, cluster-permutation, and pointwise-FDR summaries are clearly
subordinate to the primary family. Cluster-FWE and pointwise FDR remain
separate concepts. Machine status codes and exact warning payloads remain in
the JSON artifacts; human outputs use ordinary language and an em dash for
optional missing values.

## Tables and trace separation

The key and detailed primary tables each use one row per component, with SD and
Wireless Run-level mean differences and 95% t confidence intervals on the
same row. The supporting tables use conventional `F(df1, df2)` ANOVA
notation, suppress the Wilcoxon zero-count column when every count is zero, and show an em dash when
the Stream main effect has no predefined ANOVA Holm family.

The Wilcoxon/HL table uses one row per component: separate pathway
estimates/CIs/p-values, then the joint max-p and one joint family-Holm value.
The LMM table exposes saved pathway estimates/SEs and exact persisted acceptance
diagnostics. The appendix has four fixed sections: Acquisition and QC;
Run-Level Diagnostics; Sensitivity/Robustness Details; and Sensor/Frequency and
Technical Visual Evidence. Shapiro-Wilk, histogram bins, Q-Q coordinates, and
descriptive statistics are produced by the versioned analysis-owned artifact,
never calculated by the report.

Human HTML, Markdown, TeX, and PDF contain numbered tables and figures but no
JSON pointers, source-set pointers, schema IDs, serialized dictionaries, or
per-table `Trace:` lines. Exact artifact identities, hashes, and per-result
source trace remain in `report_manifest.json` and `report_summary.v4.json`.

Decision references (D-75) are IDs only, never dated, for example "(D-78)".
Every report bundle carries `decision_index.html` and `decision_index.md`: each
decision the bundle cites, with its ID and recorded text and no dates, behind a
clickable table of contents. In HTML and Markdown prose, tables and notes each
ID links to its index entry; headings, captions, equation labels and TeX keep
the plain ID. The texts come from one file, `eeg/reports/decision_registry.yaml`,
and are the decision as recorded on the PM rail (issue #2), word for word
(only formatting is flattened); its `source` field (rail comment id, dates) is
never rendered. A cited ID missing from the registry, or a cited decision whose
text is not recorded, stops report generation; the index never prints a
placeholder sentence. The index is required for every report the generator
writes; only a report whose manifest marks it as generated before D-75
(`software.software_version` is the earlier value) may lack one, whether or not
its text cites decision IDs. The manifest field decides, never the file's absence.

Unfilled values (D-75 (c)). Every unfilled value in the report says why it is
empty and where it will come from, using one of four labels:
`[FROM PRE-RUN RECORD: which record; empty in a synthetic campaign]`,
`[SET AT FREEZE: what]`, `[DECISION PENDING: what is to be decided]` and
`[DETAIL MISSING: what; source: where it should come from]`. They keep the
bold red styling. An unlabelled or empty-field placeholder (for example the old
"[NOT YET FROZEN]" and "[DETAIL TO BE CONFIRMED]") fails report generation in
HTML, Markdown and TeX (`eeg/reports/placeholders.py`). The saved
result-blind preregistration attachment (`preregistration_attachment/`) is a
separate artefact and still carries the old two markers; it is not relabelled
here. A D-74 radio-link recovery is an operational fact, not a
result: it appears as one plain line per affected Run in `technical_summary.md`
and nowhere in the results report. A Main Run continued after a reconnect or a
server restart (T-355, read from the Run's `sd_card.reconnect_continuation`
evidence) is likewise one plain line per such Run in `technical_summary.md`,
with the identity items compared and, after a restart, that the release of the
previous connection was inferred, not proved; a Run without that evidence gets
no line.

## Figures

The primary effect chart is a horizontal dot-and-interval plot with one labelled
row per H1-H3 component, distinct SD and Wireless markers, ordinary 95% t
confidence intervals, and a zero reference.
The two pathway coordinate maps use a linear frequency axis from zero to the
pathway Nyquist and one filled target circle per component. A separate compact
matrix identifies the active condition and the saved final collision-safe
control conditions. Controls are conditions measured at the same frozen target
window; the report never depicts another harmonic coordinate as a control
measurement frequency. Coordinates and controls come from the saved component
registry.

Epoch-frequency heatmap scaling is presentation-only and frozen as follows for
each stream independently:

1. collect all finite saved cells;
2. compute the 2nd and 98th percentiles (`q02`, `q98`);
3. expand symmetrically to at least a 6-dB span;
4. add 5% span padding to both ends;
5. round the lower bound down and upper bound up to whole dB;
6. clip only the display and show an explicit colour bar.

The exact quantiles and display bounds are recorded in
`report_summary.v4.json`. Independent stream scales improve within-stream
visibility and must not be used for absolute SD-versus-Wireless magnitude
comparison.

When saved mains-frequency context exists, one figure contains five aligned
panels: all conditions, then 72, 80, 90, and 120 Hz. All panels share the saved
y-domain, retain every saved measured point, and include the nominal 50-Hz
reference. Absence of the entire saved source is reported once in prose.

Analysis-owned Welch, all-component spatial topography, all-component Run
distribution, condition-specific Run-by-frequency, Cyton-Daisy phase, Morlet,
and stitched figures are rendered from saved figure data without report-layer
scientific recomputation. Ordinal-position heatmaps are labelled as spectral
drift over mixed, counterbalanced conditions; native 0.25-Hz positional
heatmaps remain deferred by layering when unavailable at the saved boundary.

The primary test is a directional one-sample t test of 24 Run differences,
`t = D̄ / (s_D/√24)`. The joint pathway p value is
`max(p_SD, p_Wireless)`, so both pathways must support the claim. Exact
zero-variance cases use the frozen exact-equality rule. The 96 epochs within a
Run are repeated observations, not independent replicates. Continuous
filtering precedes extraction; the full 10 seconds are analysed, and Welch uses
segments starting at 0, 2, 4, and 6 seconds. The formal pipelines are raw,
SciPy standard, SciPy without notch, and BrainFlow; the retired low-pass comparison is
educational only.

## PDF and safety

TeX remains a portable source projection with A4 paper, a real table of
contents, page numbers, and the compact report ID in its footer.

The official PDF route for the main report, appendix, and result-blind template
is canonical self-contained HTML to Playwright Chromium A4 PDF. TeX remains a
complete source projection, not the official PDF route. The adapter prints A4
portrait pages with deliberate margins, page numbers, the report ID, repeated
table headers where supported, and print-safe page breaks. It does not rasterize
whole pages and performs no scientific calculation. The manifest records Node,
Playwright, Chromium, pypdf, page count, A4 dimensions, text-bearing pages,
blank-page count, layout diagnostics, bytes, and SHA-256. If the browser export
layer is unavailable, HTML/Markdown/TeX/SVG publication remains complete and
the manifest records the PDF warning.

`PIPELINE_TEST` may render with the explicit non-scientific warning and visible
unresolved authority slots. `FINAL_EMPIRICAL_REPORT` fails closed unless final
methodology, settling, impedance/contact, hardware, software/source/dependency,
and deferred-SD methodology slots are all frozen and bound. Statistical result
direction never satisfies these authority gates.

HTML is self-contained, script-free, and protected by a restrictive CSP. SVG
contains no scripts, event handlers, `foreignObject`, or external references.
Generated outputs are path-contained and manifest-authorized.

## Report structure after Stage B (2026-10-29)

The main report has eight sections (Summary, Background in plain words, The experiment, Reading
guide, How the analysis works, Results, Robustness, What this means for EEG + VR experiments).
The companion appendix document holds Appendix A (full methods for specialists), B (decision
index), C (glossary) and D (data accounting and provenance). The specification is
`docs/reports/REPORT_REVIEW_PLAN_2026-10-29.md`.

The Results section is read from saved analysis artifacts only (a later stage never forces an
earlier one): the six confirmatory families (`outputs/multiplicity/confirmatory_families.v4.json`),
the largest compatible interference (`outputs/reporting_support/d82_compatible_interference.v1.json`),
the supporting difference of differences (`outputs/supporting/difference_of_differences.v1.json`) and
slice-level dependence (`outputs/reporting_support/slice_dependence.v1.json`). The reader-facing view
is `eeg/reports/d78_view.py`; the fixed prose is `eeg/reports/report_text.py`. The superseded
"SD card decides" view and its fixtures were deleted. Three diagrams (aliasing, live-stream
construction, analysis flow) are fixed teaching figures with no data (`eeg/reports/explanatory_figures.py`).

## Record facts and per-Run integrity fields (audit-fix lane 4, 2026-11-24)

- **Per-Run integrity and synchronization fields** (appendix table "Per-Run integrity and
  synchronization fields"; the SD/Wireless path rows of the data accounting). For a Main Run
  they are read, at analysis preparation, from the Run's saved operational QC record
  (`qc.json`, named by the extraction manifest's `source.qc_ref`): the Wireless, SD, Refresh and
  Markers verdicts are the record's own checks, and the anchor count, anchor span, effective SD
  rate, absolute clock drift and residual statistics are the values its synchronization
  thresholds were judged on (`eeg/analysis/scientific_inputs.py`, `_run_qc_reporting_fields`).
  A Main record the extraction names but that cannot be read refuses the analysis
  (`scientific_run_qc_record_unreadable`); a value the record does not hold reads
  `not_recorded_in_run_operational_qc_record`; a pipeline-test Run has no Main operational QC
  record and says so. These fields are reporting only: they enter no estimate
  (`tests/test_c4_run_integrity_fields.py` compares every statistical input with and without them).
- **Setup record facts** (`eeg/reports/record_facts.py`). The phantom contact-quality criterion
  is stated from the approved phantom contact policy record (in a Main report only when its digest
  is the one bound from the freeze); the refresh-settling duration lists each Run's approved value
  from the saved `APPROVED_SETTLING_DURATION` slot in a Main report, and a pipeline-test report
  says it binds none. The cap is stated from the human researcher's own record (PM pm145,
  `report_text.CAP_FACT`); the Y-splitter cable (it has no model; the leads are the cap's own) is stated from his
  record too (PM pm148, `report_text.Y_SPLITTER_FACT`).
