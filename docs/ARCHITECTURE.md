# Experiment 1 architecture

**Scope:** the six parts of the running system, how they communicate, and the Arm -> Run ->
checkpoint -> report flow that ties them together. This is a map for navigating the code, not a
methods document — scientific method lives in the preregistration checkpoint and `docs/STATISTICAL_METHOD_VALIDATION.md` / `docs/PHASE7B_SCIENTIFIC_METHOD.md` (`[STATS]`-owned), unchanged by
this rewrite. Current as of `main-testing` @ `482fdb8c` (2026-09-14), after the round-19/20/21
`eeg/protocol_execution/`, `eeg/app_runtime/` and `eeg/protocols/` package splits (PRs #192, #195,
#196). Every file path below was
checked to exist on this branch before being cited.

## The six communicating parts

1. **Configuration** — `config/study_config.yaml`, loaded and schema-validated by
   `eeg/study_config.py` against `experiment_manifests/schemas/study_config.v1.schema.json`. The
   single source of truth for study parameters, frozen design constants and investigator
   approvals (see below). Nothing else in the system is allowed to hold a second copy of a value
   this file owns.
2. **Backend runtime** — `main.py` composes the FastAPI app from ~15 route modules
   (`eeg/routes_arm.py`, `eeg/routes_pre_run.py`, `eeg/routes_board.py`, `eeg/routes_protocols.py`,
   `eeg/routes_data.py`, `eeg/routes_settings.py`, `eeg/routes_testing.py`, and others) plus
   `eeg/app_runtime/` (`AppState`, `EEGStreamService`; split move-only into a package, PR #195). It reads the configuration, drives the
   gates, and owns Main-collection progression (`eeg/acquisition/main_collection.py`,
   `SINGLE_PROCESS_ENFORCED`).
3. **EEG acquisition** — `eeg/board.py` (BrainFlow wrapper over the OpenBCI Cyton+Daisy, USB
   serial), `eeg/acquisition/`, `eeg/cyton_impedance_transaction.py`, `eeg/impedance_method_authority.py`,
   `eeg/phantom_impedance_policy.py`, `eeg/protocols/` (split move-only into a package, PR #196). Owned by `[EEG]`.
4. **VR control** — `vr/` (Quest 2 over USB/ADB and WebXR), `vr/refresh_state.py`,
   `vr/refresh_adherence.py`. Owned by `[VR]`.
5. **Operator front-end** — `static/` (EEG/VR Flightdeck, Run, Diagnostic and Settings pages;
   `static/settings.html`/`.js`/`.css` is the D-26 settings screen). Owned by `[UI-UX]`.
6. **Data/analysis pipeline** — `eeg/research_provenance.py` (attempts, acceptance) ->
   `eeg/extraction/` -> `eeg/analysis/` -> `eeg/reports/`, writing under `data/experiment1/`,
   `data/derived/experiment1/`, `data/analyses/experiment1/`, `data/reports/experiment1/`. Each
   stage consumes the previous stage's durable on-disk output, never live state (`CLAUDE.md` §1).
   `eeg/reports/` never imports the analysis engine, SciPy, MNE or acquisition code; it does import
   NumPy in several modules (`publication_figures.py`, `svg.py`, `appendix_figures.py`,
   `results_summary.py`), but only to read the saved arrays a prior stage already wrote to disk.

```mermaid
flowchart LR
    CFG["config/study_config.yaml\n(eeg/study_config.py)"]
    BE["Backend runtime\nmain.py + eeg/app_runtime/\n+ route modules"]
    EEG["EEG acquisition\neeg/board.py, eeg/acquisition/"]
    VR["VR control\nvr/"]
    UI["Operator front-end\nstatic/"]
    PIPE["Data/analysis pipeline\nresearch_provenance -> extraction\n-> analysis -> reports"]

    CFG -- "gates + Arm read this file only" --> BE
    UI -- "HTTP/WebSocket" --> BE
    BE -- "serial (USB)" --> EEG
    BE -- "ADB/WebXR (USB)" --> VR
    BE -- "frozen attempts, checksummed raw files" --> PIPE
    BE -- "state, progress" --> UI
    EEG -- "samples, impedance, markers" --> BE
    VR -- "refresh state, screenshots" --> BE
```

## Configuration as the single source of truth (D-26)

Before D-26, study parameters and approvals were scattered across repo-record JSON files, an
in-memory `InvestigatorValidationService`/`MainExperimentAuthority`, and hard-coded constants (full
inventory: `docs/coordination/STUDY_CONFIG_DESIGN_2026-09-12.md` §b). D-26 (the human researcher,
GitHub issue #2, 2026-09-12) replaced that with one schema-validated YAML file. As shipped
(stage 1 through the first slice of stage 3, verified against `config/study_config.yaml` and
`eeg/study_config.py` on this branch):

- (`calibration.boundary` — the Gate-4 record pointer — was removed by D-61: gate 4 is retired and the
  config has no `calibration` section.)
- `operational_qc_thresholds` — 16 named threshold keys (`eeg/operational_qc/thresholds.py`'s
  `REQUIRED_THRESHOLDS`), all `null` until the human researcher authors real values from an
  attended technical-validation session (`CLAUDE.md` §2 rule 2, §5 category 1) — not invented by
  any PR — plus a separate `rehearsal` threshold set, derived from the emulator's own measured
  characteristics, used only when both device sources are emulator.
- `phantom_contact_policy_frozen` and `design` — constants (phantom-contact limits;
  `scientific_design.py`/`run_timing.py`'s Run counts and durations) marked `frozen: true`:
  displayed by the settings screen but refused at both the front-end (no input control rendered)
  and the API layer (write refused server-side regardless of client payload).
- `approvals.*` — `impedance_measurement_method` and `phantom_contact_policy` are `approved: yes`,
  each citing the human researcher's rail decision or the existing merged repo record;
  `operational_qc_thresholds` stays `approved: no` until values exist.

`eeg/study_config.load()` reads and validates the file; `eeg/study_config.fingerprint()` computes
its whole-document `canonical_json_sha256` (the same primitive `eeg/contracts/canonical_json.py`
already used for repo-record digests — not a byte hash, so reformatting/comments never change it).
The settings screen (`static/settings.html`/`.js`, backend `eeg/routes_settings.py`) is the only
edit path for non-frozen fields, and the only approval path — both write through
`eeg.study_config.apply_edits`/`approve`, never a raw file write.

## Fingerprint chain

`config/study_config.yaml` -> `eeg.study_config.load()` + `fingerprint()` (whole-document
`canonical_json_sha256`) -> frozen once, at Arm, into `SessionManifest.config_fingerprint`
(`eeg/arm_sequence.py`, schema `arm_session_manifest.v2`). Resume re-computes the live file's
fingerprint and requires exact-hash equality against the frozen value — not a field diff — the
same shape `eeg/acquisition/continue_readiness.py`'s own evidence-digest check already uses. The
fingerprint is not discarded after Arm: it threads through the dataset manifest into the results
report (`eeg/reports/ordinary.py`, `eeg/reports/results_summary.py`), so a report can be tied back
to the exact configuration state that governed the session that produced it.

## Purpose scoping

Two independent purpose concepts exist; do not conflate them:

- **`eeg.contracts.purpose.AcquisitionPurpose`** — `PIPELINE_TEST` / `TECHNICAL_VALIDATION` /
  `MAIN_EXPERIMENT`. This is the acquisition-attempt-level classification carried through
  `eeg/research_provenance.py` and used for report marking; it decides whether an attempt can ever
  become a Main dataset input.
- **Arm's own `purpose` dial** (`"main"` default, or `"rehearsal"`, D-29, round-13 item 1) — a
  narrower, Arm-local scope selector on `POST /api/arm`'s payload. `purpose="main"` is
  byte-for-byte the original behaviour: Arm's step 8 (protocol readiness) unconditionally enforces
  the Main lock. `purpose="rehearsal"` never touches the Main lock, so the campaign/dry-run harness
  can Arm without claiming Main eligibility. The resolved purpose is stamped into
  `SessionManifest.configuration["purpose"]`, so every Armed manifest records which one Arm
  actually enforced. Arm's `purpose` does not re-scope `AcquisitionPurpose` itself — a
  rehearsal-purposed Arm attempt still opens whatever acquisition-purpose-classified attempt it
  later starts through the normal path.

## Arm -> Run -> checkpoint -> report

```mermaid
stateDiagram-v2
    [*] --> Idle
    Idle --> Arming: POST /api/arm (8 steps; step 6 = signed D-50 refresh settling; gate 4 retired, D-61)
    Arming --> Idle: gate failed / exhausted
    Arming --> Armed: all pass -- session params + config_fingerprint frozen (v2 manifest)
    Armed --> Running: operator starts
    Running --> Checkpoint: run boundary reached
    Checkpoint --> Running: checkpoint passes -- next run begins
    Checkpoint --> Paused: operator pause
    Running --> Stopped: stream-loss / link-loss / post-check fail
    Paused --> Resume: POST /api/arm/resume
    Stopped --> Resume: POST /api/arm/resume
    Resume --> Running: frozen params kept, rig + config_fingerprint re-verified
    Paused --> Restart: POST /api/arm/restart
    Stopped --> Restart: POST /api/arm/restart
    Restart --> Idle: manifest cleared, fresh Arm required
    Checkpoint --> Complete: last checkpoint reached
    Complete --> Pipeline: accepted_attempts.json feeds part 6
    Pipeline --> [*]
```

Arm's readiness gates are largely reused, not reimplemented: gates 1/2/4/6/8 call the same
`eeg.routes_pre_run.build_readiness_checks` builder the pre-run panel and every Continue door
already use, so Arm's notion of "ready" cannot silently drift from theirs. As of this branch, gate 7
(EEG preflight/battery, `eeg/eeg_preflight.py`) is wired to a real check; gates 3 (impedance) and 5
(digest re-verification) remain unwired (`None`) — a known, honestly-reported gap, not a claim this
document should paper over. `eeg/routes_arm.py`'s own module docstring is stale on gate 7's status
(still describes it as unwired) — noted here as a doc-drift finding for `[SOFTWARE]`, not fixed by
this PR since that file is outside `[DOCS]`'s owned paths.

Once a session reaches its last checkpoint, the pipeline in part 6 above takes over from durable,
on-disk state only — no live handoff from the running session.

## What this document does not cover

Route-by-route API detail: `docs/API_CONTRACT.md`. Test tiers: `docs/TEST_TIERS.md`. Scientific
method: the preregistration checkpoint and `[STATS]`-owned docs. Full D-26 design rationale and the
decentralisation-map inventory it replaced: `docs/coordination/STUDY_CONFIG_DESIGN_2026-09-12.md`.
Main-collection controller detail (start/stop/rail-safety/storage gates): `docs/MAIN_COLLECTION_CONTROLLER.md`.
