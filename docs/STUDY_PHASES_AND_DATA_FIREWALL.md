# Experiment 1 Study Phases and Data Firewall

The active methodology authority is
[`preregistration_experiment1_checkpoint_v0_10.md`](../preregistration_experiment1_checkpoint_v0_10.md),
byte digest
`sha256:a73ecd53fb7b025f12e8b72ebecc32cc040f0da0942e86ee0b9d9e78980bdd3c`.

New acquisition records use only `PIPELINE_TEST`, `TECHNICAL_VALIDATION`, and
`MAIN_EXPERIMENT`. Historical `TECHNICAL_PILOT` and `FORMAL` values are
unsupported by the current application.

The persisted phases are `development`, `technical_validation`,
`preregistration_frozen`, `collection_active`, `collection_complete`, and
`analysis_unlocked`. Each transition is journalled with its prior/new state,
reason, timestamp, software commit, methodology digest, record references, and
state-policy identity.

The preregistration freeze may be made from `development` or from
`technical_validation`: no technical-validation campaign is required by the
protocol (decision D-147), and `technical_validation` is entered only when a
first technical-validation Run is booked. The freeze is accepted only on a server
started with `./start.sh --allow-freeze` (Windows `-AllowFreeze`); otherwise every
route to `preregistration_frozen` refuses and writes nothing
(`freeze_not_enabled_this_session`). Technical-validation campaigns are an
optional development tool: starting, resuming or restarting one, and building its
analysis dataset, need `./start.sh --tv-mode` (Windows `-TvMode`).

The preregistration freeze requires the full frozen record defined by the state
policy; a short approval flag and methodology checkpoint v0.10 are each
insufficient. The filtering/window and statistical methods are now adopted, so
the historical deferred Phase 7B addendum is not a current blocker. What the
freeze checks includes a current protocol signature that covers Main, the
recording-quality limits record, the impedance and contact approvals, both
devices connected, and the final software, source and dependency identities. The
freeze card lists every reason it would refuse.
Collection completion similarly requires
the exact 24 accepted slots, one digested acceptance record per slot,
odd/even-reversal and frozen-sequence verification, required-seal verification,
the completed experiment extraction, no unresolved current attempt, and an
explicit completion record.

Technical-validation evidence is permanently QC-only. Prohibited review
includes Run-level effects/t results, H1–H3 joint p-values and Holm decisions,
Wilcoxon/Hodges–Lehmann, LMM, ANOVA, Friedman, influence, cluster/FDR, and all
condition-separated spectral or topographic results. Main-experiment
scientific features, analyses, and reports are unavailable until
`analysis_unlocked`. All scientific analysis is blocked while
`collection_active`. Once collection starts, pipeline-test and
technical-validation acquisition are blocked on that production data root.
Tests remain available against isolated roots, whose independent state starts
in `development`.

> **Amended by D-84.** Scientific analysis of technical-validation data stays forbidden. A complete 24-Run technical-validation campaign run with the headset at least 2 m away and not facing the phantom may be put through analysis and report in pipeline-test mode, marked as a pipeline test, never cited, with its data never joining Main. Acquisition purpose TECHNICAL_VALIDATION stays QC-only. (Building that campaign's analysis dataset needs a server started with `--tv-mode`.)

The numeric approved global settling duration is not yet frozen. It must be
selected only from permitted operational technical-validation evidence.
Methodology v0.10 does not authorize production `MAIN_EXPERIMENT` reservation
until the investigator supplies the complete final freeze record.
# Main collection UI and slot firewall

The Campaign page's formal start implicitly means `MAIN_EXPERIMENT`; it has no
raw-purpose or formal-slot selector. The server derives the current slot from
accepted and unresolved main attempts. If the active EEG source is the
emulator, the page may expose a separate, prominently marked mock rehearsal.
That route is server-fixed to `PIPELINE_TEST`, uses the next formal sequence
only as a presentation template, performs no scientific analysis, and has no
formal-slot effect. Pipeline and technical-validation attempts remain outside
the formal ledger, cannot satisfy a reversal pair, and cannot change the
accepted count or current slot.

Hard QC failure preserves evidence and permits a new attempt identity on the same slot. `blocked_pending_thresholds` preserves the slot but is not automatically retryable. A pass only enables explicit investigator acceptance; it does not advance by itself. Acceptance advances once atomically. Slot 24 closes collection while the scientific-analysis lock remains active until the separate explicit unlock transition.

Main readiness independently requires an approved operational timing/synchronization
authority and an approved watermelon-phantom contact authority. The committed
phantom policy is candidate-only, so it can qualify technical-validation evidence
but cannot unlock collection. Phantom-contact failure preserves the entire attempt,
does not remove channels, and retries the same frozen slot with a new identity.

## Software freeze is not a study phase

The software release-candidate freeze is a development-control record outside the six scientific phases. Creating or invalidating it does not transition study state, classify technical-validation evidence as approved, approve the candidate phantom-contact policy or operational thresholds, enable Main collection, or unlock analysis. Its synthetic Tier 4 workspace remains `PIPELINE_TEST`, production-ineligible, and has no formal-slot effect.

The Cyton impedance method lifecycle is another independent authority. Candidate estimator output and bounded raw NPZ are `TECHNICAL_VALIDATION_QC`/operational evidence only and are prohibited scientific inputs. Passive-fixture, pinned-GUI and watermelon workflows do not consume Main slots. Main remains blocked until the impedance method, phantom policy and timing authority are each independently approved, technical validation is approved, preregistration is frozen, the phase is correct and real devices are active. Legacy v1 impedance evidence remains preserved but quarantined and cannot cross any of these gates.
