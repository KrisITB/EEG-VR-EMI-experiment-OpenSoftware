# Experiment 1 independent research-data use matrix

## Governing outcome

`interoperability_goal = provide transparent data and metadata for independent analysis`

`cross_engine_replication_goal = optional and not required for software readiness`

The retained exports provide software-neutral observations, large arrays, source evidence, metadata, and row-level provenance. An independent researcher does not need to invoke the application scientific engine or use the supplied SPSS/MATLAB helpers. The analysis-ready package is sufficient for independent models based on exported observations; the full-reproduction package adds exact raw and synchronized evidence for alternative preprocessing and signal-processing choices.

## Independent-use matrix

| Research use | Required file/table | Required columns/datasets | Source authority | Software-neutral format | Available | Limitations |
|---|---|---|---|---|---|---|
| Run identity and inventory | `analysis_ready/run_inventory.csv` | `run_id`, `run_slot`, allocation and feature/seal IDs, provenance | Sealed Run-feature publications | CSV | Yes | Synthetic retained campaign; not empirical evidence |
| Sequence and condition order | `run_sequence.csv`, `epoch_index.csv` | Run/sequence keys, condition, permutation, reversal pair/role, status | Sealed timing and extraction evidence | CSV | Yes | Use declared factor order 72, 80, 90, 120 Hz |
| Wireless raw samples | `raw/acquisition_core/*/continuous_eeg.csv` | timestamps/sample rows/channels as preserved | Acquisition-core manifest, seal, inventory | CSV | Full profile | Exact preserved source bytes; privacy review required for future human data |
| Original/preserved SD evidence | `raw/run_bundle/*/recording_integrity/sd_row_index.v1.csv` and bundle artifacts | SD rows, integrity, synchronized bundle evidence | Run-bundle manifest, seal, inventory | CSV/JSON/source artifacts | Full profile | Release of future empirical raw data is investigator-controlled |
| Marker and event evidence | `raw/acquisition_core/*/lsl_markers.csv`, `wireless_marker_observations.v1.jsonl`, `raw/run_bundle/*/condition_events.v2.jsonl` | marker/event identity, order and timing | Acquisition-core and Run-bundle seals | CSV/JSONL | Full profile | Exact source schema remains authoritative |
| Synchronization | `synchronization_summary.csv`; raw `alignment_summary.v1.json`; extraction arrays | fit status, slope/intercept/residuals, timestamps/source maps | Sealed Run extraction | CSV/JSON/NumPy | Yes; raw details in full | Design D remains the governing source method |
| Impedance and rail/QC evidence | `impedance_summary.csv`; raw impedance baselines and phase/integrity summaries | Run/channel impedance, availability and QC records | Acquisition-core/Run-bundle authorities | CSV/JSON | Yes; detailed evidence in full | Rail values remain in exact source QC records rather than invented columns |
| Retained epochs and channel samples | raw Run-extraction arrays; HDF5 `/runs/*/arrays/*` | values, timestamps, source maps, shapes/dtypes/dimensions/units | Run-extraction and Run-feature seals | NumPy exact copies/HDF5 | Yes | HDF5 is optional for table-only work and canonical for packaged large arrays |
| Channel labels and map | `documentation/channel_map.csv`; HDF5 `/metadata/channel_labels`; `hdf5_datasets.csv` | channel index/label and array axis metadata | Export policy plus sealed feature dimensions | CSV/HDF5 | Yes | Labels are CH1–CH16 because no more specific montage labels are asserted |
| Sample rates, units, timing coordinates | source manifests; `hdf5_datasets.csv`; synchronization/epoch tables | sample counts/rates, units, dataset axes, timing fit | Sealed source manifests and arrays | CSV/JSON/HDF5 | Yes | Source manifests govern fields not normalized into analysis-ready CSV |
| QC and missingness | `epoch_qc.csv`, `missingness_long.csv`, `missing_data_codes.csv` | status, issue codes, available flag, missingness code | Extraction and Run-feature publications | CSV | Yes | Blank numeric values must be interpreted with explicit status/code columns |
| Epoch target powers | `epoch_target_power_long.csv` | Run/epoch/condition/stream/pipeline/target/power/status/provenance | Sealed Run-feature arrays | CSV | Yes, nonempty | Export is projection only; no recalculation occurs |
| Run-level condition cells | `run_condition_cells_long.csv` | Run, condition, stream, pipeline, target, dB/linear power, counts, status | Sealed Run-feature `run_cells` | CSV | Yes, nonempty | Supports alternative condition/Stream/repeated-measures models |
| Active-minus-control effects | `run_component_effects_long.csv` | Run, component, Stream, effect identity/value/status | Sealed saved Run-difference arrays | CSV | Yes, nonempty | Researchers may define additional contrasts from lower-level observations |
| Model observations | `lmm_observations_long.csv` | component, Run/epoch, condition, Stream, power, time, missingness | Sealed analysis observation JSONL | CSV | Yes, nonempty | Independent model definition is permitted and expected |
| Wide modeling form | `run_level_wide.csv` | Run identity plus deterministic condition/Stream/pipeline/target columns, each value with its epoch count (`n_..._epochs`: 24, or 23 for an SD cell that left out its D-96 not-evaluable epoch) | Exact pivot of sealed Run cells | CSV | Yes, nonempty | Long form remains preferable for many mixed models |
| Component and frequency identities | `component_registry.csv`, `component_control_table.csv`, `coordinate_mapping.csv` | component, harmonic, condition, physical/recorded path frequencies and controls | Sealed analysis policy/registry | CSV | Yes | No absent component/control values are reconstructed |
| Channel-frequency and whole-head analysis | HDF5 Run PSD and whole-head datasets; frequency/channel labels | stream, pipeline, condition, channel, frequency, epoch and target axes | Sealed Run-feature arrays | HDF5 | Yes | Researchers choose their own spatial/frequency methods |
| Spatial/frequency maps | HDF5 `/maps`; cluster and pointwise-FDR CSV tables | map IDs, channel/frequency points, memberships and saved adjusted values | Sealed analysis maps | HDF5/CSV | Yes | Cluster and pointwise-FDR families remain distinct |
| Provenance tracing | `provenance_map.csv`, `source_authority.v1.json`, inventories/seals | publication/seal/artifact digest plus field, pointer or array range | Exact sealed source graph | CSV/JSON | Yes | Every exported projected value resolves through a provenance key |
| Own models and multiplicity | observation, Run-cell, Run-effect, wide, planned-contrast and provenance tables | declared keys and model variables | Sealed observations and saved Run-level values | CSV | Yes | Optional saved coefficients/Holm rows were unavailable; underlying inputs are sufficient |
| SPSS use | canonical CSV, data dictionary, optional `spss/*.sps` | long/wide tables and declared coding | Same sealed tabular sources | CSV/optional syntax | Yes | Native execution not tested and not required |
| MATLAB use | canonical CSV and `matlab/experiment1_data.h5`; optional `.m` | documented datasets, labels, shapes, dtypes, dimensions and units | Same sealed tables/arrays | CSV/HDF5/optional scripts | Yes | Native execution not tested and not required |
| R/Python/Stata/Julia/general tools | canonical CSV; HDF5 where arrays are needed | all documented table columns/datasets | Same source authority | Standard CSV/HDF5 | Yes | Tool-specific modeling choices belong to the researcher |

## Optional saved-result tables

`independent_modeling_inputs = sufficient`

`precomputed_holm_table = unavailable_in_sealed_source`

`precomputed_lmm_coefficient_table = unavailable_in_sealed_source`

`impact_on_independent_analysis = none`

The header-only `holm_families.csv` and `lmm_coefficients.csv` are optional precomputed result exports unavailable in the sealed source. They do not indicate missing raw or analysis-ready observations. Researchers may fit their own models and apply their own multiplicity procedures using the supplied observation, Run-condition, Run-component, planned-contrast, wide, epoch-power, and provenance tables. No coefficients or Holm results were reconstructed in this closeout.

## Documentation coverage

The package documents table relationships, primary keys, UTF-8/delimiter/decimal conventions, units, HDF5 shapes and dtypes, dimension order, factor order, channel map, condition and harmonic/component coding, missing-value conventions, provenance links, and the separation of synthetic, technical-validation, and empirical evidence. `documentation/INDEPENDENT_REANALYSIS_GUIDE.md` provides concise tool-specific entry points.

## Source-archive certification diff classification

The exact `9267d74c01b038a49fd0fe814027efd5bc54a26e..d3ebdeeba104bef2e8c9cf80199a06c2446842df` diff was classified as follows:

| Changed file | Classification | Reason |
|---|---|---|
| `.gitignore` | readiness_only | Isolates generated release/validation workspaces |
| `docs/DIAGNOSTICS_AND_TESTING.md` | documentation_only | Test/operator documentation |
| `docs/HARDWARE_VALIDATION_RUNBOOK.md` | readiness_only | Manual hardware procedure only |
| `docs/SOFTWARE_READINESS_FOR_HARDWARE_VALIDATION.md` | readiness_only | Readiness boundary documentation |
| `eeg/readiness.py` | readiness_only | Read-only readiness projection |
| `eeg/research_export/authority.py` | package_generation_affecting | Changes accepted sealed sources and projected inventory |
| `eeg/research_export/contracts.py` | package_generation_affecting | Changes synthetic warning bytes |
| `eeg/research_export/csv_tables.py` | package_generation_affecting | Changes exported control-table values |
| `eeg/research_export/golden.py` | package_verification_only | Retained rehearsal/verification logic; also identity-bound by exporter digest |
| `eeg/research_export/matlab.py` | package_generation_affecting | Changes HDF5 provenance keys |
| `eeg/research_export/privacy.py` | package_generation_affecting | Changes release scan and package privacy record |
| `eeg/research_export/serializers.py` | package_generation_affecting | Changes copied raw evidence and package metadata |
| `eeg/research_export/service.py` | package_generation_affecting | Changes release-status and metadata bytes |
| `eeg/routes_testing.py` | readiness_only | Exposes readiness status through test/diagnostic API |
| `retained/research_export_verifications/d24_research_export_verification.v1.json` | package_verification_only | Compact golden verification record |
| `retained/software_readiness/experiment1_software_readiness_for_hardware_validation.v1.json` | readiness_only | Compact readiness certification |
| `retained/software_readiness/experiment1_software_release_candidate.v1.json` | readiness_only | Current successor software freeze authority |
| `static/index.css` | readiness_only | Readiness-card presentation |
| `static/index.html` | readiness_only | Readiness/export operator presentation |
| `static/modules/features/diagnostics_testing.js` | readiness_only | Readiness-card behavior |
| `tests/e2e/dashboard.spec.js` | test_only | Chromium certification coverage |
| `tests/frontend.test.js` | test_only | Frontend contract coverage |
| `tests/test_research_export_core.py` | test_only | Exporter unit/fixture coverage |
| `tests/test_software_readiness.py` | test_only | Readiness projection coverage |

Because package-generation-affecting files changed and the retained archive's files match the certification tree rather than its declared generation commit, export-only regeneration is required. Acquisition, finalization, extraction, Run features, scientific analysis, report calculations, and permutations are not required and must not run.

Current-source note: the table above is the immutable classification of the
stated historical commit range. The final pre-hardware audit later removed the
unreachable `eeg/research_export/golden.py` implementation and preserved its
compact verification records. The current freeze authority is the unique
verified tip of the digest-linked release-candidate chain under
`retained/software_readiness/`; the historical v1 record remains authority for
its recorded checkpoint only.

## Release boundary

`validation_ready = true` and `public_release_ready = false`. Privacy review, licensing, release metadata, and any raw-human-data release decision remain `investigator_required`. Synthetic packages are suitable for software validation. Public OSF upload is a separate later investigator action and does not occur during this closeout.
