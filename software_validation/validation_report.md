# Experiment 1 software validation

- Validation ID: `validation_20260809_001`
- Date: 2026-08-09
- Tested commit: `306e6e1b21e46a84d7dfde460ef4713fb292b5c7`
- Result: software validation passed
- Hardware status: `hardware_revalidation_required`
- Main Experiment: `blocked`
- Analysis: `locked_unless_current_study_phase_independently_allows_analysis`

The final software pass replaced active sealed research-writer transports with ordinary explicit provenance, retained historical sealed publications as read-only inputs, added analysis-owned publication visualization data and render-only figures, simplified validation/readiness, and aligned API, frontend, tests, and documentation.

Validation covered 198 focused Python tests; Tier 1 (160 passed); Tier 2 (1,323 passed, 1 skipped); Tier 3 (1,341 passed, 1 skipped); 3 focused export-fixture regressions; 86 frontend unit tests; 8 frontend scaling checks; syntax checks for 32 tracked JavaScript files; 4 focused Chromium scenarios; and the complete isolated Chromium suite (43 passed).

No Tier 4 or real-hardware validation was run. This record does not approve technical validation, the candidate impedance method, or the phantom contact policy. Main remains blocked, and publication figures are descriptive only. Independent GLM review remains pending.
