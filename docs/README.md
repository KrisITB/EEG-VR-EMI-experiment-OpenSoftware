# `docs/` index

**This page lists every currently-kept document under `docs/`, grouped by the owning role in
`CLAUDE.md` §7.** A document not listed here is archive by definition — it has moved to
`docs/archive/` (history, excluded from the knowledge-graph index and from repo-wide greps per
`CLAUDE.md` §2 rule 10; agents never grep or read it). Coordination/project-state documents
(non-`docs/`) live under `coordination/knowledge/` — see `coordination/knowledge/INDEX.md`, the
front door for that tree, and `coordination/knowledge/CURRENT_STATE.md` for the current checkpoint;
this page does not duplicate that index.

Current as of `main-testing` @ `482fdb8c` (2026-09-14), after the round-19/20/21 module-split pass
(PRs #192, #195, #196) and round-17 item 1's archive pass (PR #178). Entries marked **(verified
against code, 2026-09-14)** were actually cross-checked against
the current codebase for this pass, not merely skimmed — see `docs/ARCHITECTURE.md`'s own
"file path below was checked to exist" note for the same standard applied there. An unmarked entry's
currency was not re-checked this pass; its own content/date line is the best evidence available.

## `[SOFTWARE]` — backend, runtime, reliability

- `ARCHITECTURE.md` — **(verified against code, 2026-09-14)** the six-part system map; rewritten this
  pass.
- `TECHNICAL_SPECIFICATION.md` — implementation-level acquisition/extraction/analysis/report spec.
- `API_CONTRACT.md` — backend endpoints used by the operator front-end and WebXR.
- `ROUTING_SYSTEM.md` — route-module composition.
- `RESEARCH_PROVENANCE.md` — attempt/acceptance directory model, checksums, retry/acceptance
  transaction.
- `MAIN_COLLECTION_CONTROLLER.md` — **(verified against code, 2026-09-14)** Main-collection
  controller: API surface confirmed against `eeg/routes_protocols.py`; see this rewrite's report for
  the duplicate-file decision (§e).
- `MAIN_EXPERIMENT_COLLECTION_LOCK.md` — the Main-lock mechanism.
- `STORAGE_AND_RELEASE_POLICY.md`, `SOFTWARE_RELEASE_VALIDATION.md`,
  `SOFTWARE_READINESS_FOR_HARDWARE_VALIDATION.md` — internal software-validation/release gating
  (not scientific or hardware validation — see each doc's own scope note).
- `PYTHON_RUNTIME_REPRODUCIBILITY.md`, `UV_PYTHON_SQLITE_MIGRATION_RUNBOOK.md` — pinned runtime and
  the uv/Python/SQLite migration.
- `OPERATIONAL_NOTIFICATIONS.md` — operational notification mechanism.
- `COMPACT_BOUNDARIES_AND_PIPELINE_STAGES.md` — compact-boundary policy referenced by Gate timeouts.
- `RESEARCH_DATA_EXPORT.md`, `RESEARCH_DATA_INDEPENDENT_USE_MATRIX.md` — export format and
  independent-reuse matrix.
- `EMULATION_AND_DRY_RUN.md` — emulator/dry-run mechanics.
- `research_package_manifest.v1.json` — export manifest schema (data file, not prose).
- `ops/PERMISSIONS_APPLY_PROCEDURE.md` — owned by `[AGENT-SYSTEMS]`, not `[SOFTWARE]`; listed here
  for directory proximity only.

## `[EEG]` — OpenBCI, acquisition, QC, markers

- `CYTON_AUX_CLOCK_MARKER_PROBE.md`, `CYTON_DAISY_TIMING_VALIDATION.md`,
  `CYTON_SD_PRODUCTION_CONTRACT_VALIDATION.md` — board timing/SD validation.
- `CYTON_IMPEDANCE_MEASUREMENT_METHOD.md`, `CYTON_IMPEDANCE_PASSIVE_FIXTURE_VALIDATION.md` —
  impedance measurement method (candidate) and fixture validation.
- `PHANTOM_CONTACT_IMPEDANCE_POLICY.md` — the phantom-contact policy `eeg/phantom_impedance_policy.py`
  enforces.
- `BOARD_TIME_SYNCHRONIZATION.md` — host/board clock synchronization.
- `EEG_EMULATOR_LOGIC.md` — the OpenBCI emulator's synthetic signal model.
- `TECHNICAL_VALIDATION_QC.md` — technical-validation QC workflow.
- `HARDWARE_VALIDATION_RUNBOOK.md` — hardware-validation procedure.

## `[VR]` — Quest 2, refresh/render, USB

- `VR_EMULATOR_LOGIC.md` — Quest emulator logic.
- `PHASE6B_QUEST_REFRESH_VERIFICATION.md` — refresh verification method.
- `REFRESH_CHANGE_SETTLING_ASSESSMENT.md` — frozen refresh-switch settling method (QC-only).

## `[STATS]` — statistical method, analysis

- `STATISTICAL_METHOD_VALIDATION.md`, `PHASE7B_SCIENTIFIC_METHOD.md`,
  `FILTER_WINDOW_METHOD_VALIDATION.md` — named directly in `CLAUDE.md` §7's ownership table.
- `methods/FILTER_CONTEXT_DERIVATION_2026-09-13.md` — filter-context derivation.
- `DEFERRED_PHASE7B_PROCESSING_OUTPUTS.md` — superseded design note, kept for historical context
  (not moved to `docs/archive/` by this pass — out of this task's scope; flagged for a future `[DOCS]`
  pass).

## `[METHODOLOGY]` — protocol, preregistration alignment

- `PREREGISTRATION_ALIGNMENT.md` — active checkpoint requirement-to-code trace.
- `EXPERIMENT1_PREREGISTRATION_REPORTING_ALIGNMENT.md` — reporting alignment against the
  preregistration.
- `EXPERIMENT1_DESIGN_REVISION_V1.md` — design revision note.
- `STUDY_PHASES_AND_DATA_FIREWALL.md` — phase/data-firewall definitions.
- **Never** the firewalled `preregistration_experiment1_revision_log.md` (`CLAUDE.md` §2 rule 1) —
  this index does not link it and never will.

## `[THESIS]` — reporting, readability, thesis alignment

- `REPORT_METHODS.md` — ordered report-generation steps, methods, figure conventions.
- `EXPERIMENT1_REPORT_DEFENSE_GUIDE.md`, `EXPERIMENT1_REPORT_INVESTIGATOR_REVIEW_CHECKLIST.md`,
  `EXPERIMENT1_REPORT_PRESENTATION_FREEZE.md`, `EXPERIMENT1_REPORT_V6_VISUAL_QA.md`,
  `EXPERIMENT1_REPORT_V7_VISUAL_QA.md` — report presentation/QA passes.
- `SYNTHETIC_REPORT_FIXTURE.md` — synthetic report fixture for testing.
- `coordination/REPORT_SPEC.md` — report specification (design doc).

## `[QA]` — test tiers, regression, evidence

- `TEST_TIERS.md` — the four test tiers, commands and bounds (cross-referenced from `CLAUDE.md` §8).
- `DIAGNOSTICS_AND_TESTING.md` — synthetic clocks/workspaces, browser testing surface, hardware/Main
  firewalls.
- `qa/OPERATOR_WALKTHROUGH_2026-09-12.md` — operator walkthrough (reclassified FYI under D-28, PR
  #138).

## `[UI-UX]` — operator interfaces, operator QA

- `DIAGNOSTICS_OPERATOR_GUIDE.md` — task-oriented Diagnostics workflow guide.
- `DIAGNOSTICS_TESTING_PAGE_REFERENCE.md` — Diagnostics/testing page reference.

## `[AGENT-SYSTEMS]` — agent & tooling architecture

- `ops/PERMISSIONS_APPLY_PROCEDURE.md` — how a proposed `settings.overnight.json` gets applied
  (`CLAUDE.md` §2 rule 8).

## `[DOCS]` — documentation, consolidation, links

Cross-role design/coordination notes and round evidence under `docs/coordination/` (content is
authored by whichever role did the work; `[DOCS]` owns the directory's structure and links, not each
document's technical content):

- `STUDY_CONFIG_DESIGN_2026-09-12.md` — the D-26 central-configuration design (cited extensively by
  `ARCHITECTURE.md`, this pass).
- Operator glossary (campaign, Run, permutation, epoch, phases): [`operator/preparing.md`](operator/preparing.md), section 4.
- `ARM_SEQUENCE_DESIGN_2026-09-11.md` — the D-25/Arm-sequence design.
- `D15_BOUNDARY_CALIBRATION_DESIGN_2026-09-06.md` (retired by D-61), `D16_EEG_TRANSPORT_FAILURE_SIGNATURES_2026-09-08.md`,
  `D16_PAIR_RECOVERY_DESIGN.md` — calibration/transport/pair-recovery designs.
- `LIBRARIAN_DESIGN.md` — the librarian (outside-repo data path) design.
- `PHANTOM_ONLY_AUDIT_2026-09-12.md` — grep audit for stray participant/subject/human language.
- `UX_CLARITY_TEST_LIST.md`, `UX_LEAN_AUDIT.md` — UX audit notes.
- `EXPERT_TRIGGERS.md` — which role reviews which PR (`CLAUDE.md` §4).
- `CODE_INVENTORY_2026-09-14.md`, `DOCS_INVENTORY_2026-09-14.md` — round-17 item-2 inventory passes.
- `DRY_RUN_3_2026-09-14.md` — Dry Run 3 evidence (PASS).
- `hardware_session_2/` — Hardware Session 2 capture evidence (consent record, transcripts,
  BrainFlow logs; exempt from the blanket `*.log` ignore, `CLAUDE.md` §2 rule 6). Evidence, not a
  document to re-read for currency.

## Root-level project documents (not under `docs/`)

- `README.md` — project setup/launch index (rewritten this pass).
- `CLAUDE.md` — the rulebook every agent reads first.
- `preregistration_experiment1_checkpoint_v0_10.md` — the active methodology authority (`[METHODOLOGY]`-owned).
- `coordination/knowledge/` — programme state, role workrooms, the knowledge graph. Front door:
  `coordination/knowledge/INDEX.md`. Latest checkpoint: `coordination/knowledge/CURRENT_STATE.md`.

## What is archived, and where

`docs/archive/` and `coordination/archive/` hold every retired document, mirroring its original
relative path (a two-line `ARCHIVED <date> — <reason>` header, then the original content unchanged).
Both trees are history: never grepped or read by an agent (`CLAUDE.md` §2 rule 10), excluded from the
knowledge-graph index (`coordination/knowledge/graph/index-policy.yaml`), and never linked into from a
live document. If you are looking for a document this page doesn't list, it most likely moved there in
round-17 item 1 (PR #178) or a later archive pass — ask `[DOCS]` or the PM rather than reading the
archive directly.
