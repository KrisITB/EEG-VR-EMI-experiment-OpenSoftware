# Software readiness for hardware validation

`software_ready_for_hardware_validation` is an internal readiness result. It
means the exact tested software version has a valid compact release-validation
capsule, the current Git checkpoint and tracked/staged state are unchanged, and
active software authorities still match.

> This is an internal software-validation record. It is not independent
> certification, regulatory approval, hardware validation, or scientific
> validation.

Diagnostics presents that distinction beside the unresolved real-hardware,
technical-approval, phantom-policy, threshold, and Main-collection gates.
Native SPSS or MATLAB execution is not required: the release package supplies
software-neutral CSV/HDF5 data, while those applications remain optional import
and independent-reanalysis aids.

## Internal validation boundary

The active record in `retained/software_release_validation/` selects one compact
capsule by relative path and digest. Readiness verifies the capsule without a
live `.w` workspace, verifies its tested Git commit/tree, requires the current
HEAD to be the checkpoint that last recorded the active validation, requires a
clean tracked/staged tree, and compares all active schema/policy identities.

The capsule preserves test and Tier 4 execution summaries, all Run identities,
milestone-v2, publication/seal identities, incidents, limitations, and
reproduction commands. It excludes bulk channel arrays and host-specific paths.
The historical readiness and release-candidate JSON records remain historical
provenance; they are no longer the active readiness selector and do not require
their former expanded workspaces to remain online.

## Intentionally unresolved gates

- `real_hardware_validation_status = not_started`
- `technical_validation_approval = absent`
- phantom-contact policy status = `approved` (D-06, the human researcher's decision to approve the
  phantom contact impedance policy, 2026-09-05) — this gate is resolved; the rest of this list is not
- operational timing/synchronization thresholds = `not_approved`
- `main_experiment_collection = blocked`
- analysis = `locked`

Real Cyton+Daisy, dongle, SD card, Quest 2, ADB/WebXR, dummy-load, impedance,
rail, packet, row, marker, board-clock, refresh, synchronization,
boundary-duration, preservation, and sealed-reuse evidence remain to be
collected at 1× real time. Technical-validation evidence remains permanently
QC-only and cannot become scientific evidence.

## Records and operator procedure

- Active compact validation record:
  `retained/software_release_validation/active_validation_record.v1.json`
- Compact capsules: `retained/software_release_validation/capsules/`
- Historical legacy records: `retained/software_readiness/`
- Hardware procedure: `docs/HARDWARE_VALIDATION_RUNBOOK.md`
- Capsule definition: `docs/SOFTWARE_RELEASE_VALIDATION.md`
- Storage/release policy: `docs/STORAGE_AND_RELEASE_POLICY.md`

Milestone v2 binds stable campaign, allocation, Run, extraction, feature,
analysis/report seal, exact permutation, expectation, reuse, firewall, and
inventory identities. Elapsed time and host/process/path details do not
participate in its canonical identity. `verify-release-validation --no-write`
and `verify-milestone --no-write` perform read-only checks.

## Guided checks do not change readiness

Settling, dry, and phantom cards consume readiness only as operator context.
Their start gates independently verify real devices and explicit declarations.
A hardware result does not rewrite software validation, approve thresholds,
approve the phantom policy, freeze preregistration, or unlock Main collection.

After an internal validation checkpoint, any tracked change invalidates the
displayed readiness until a new validation record is made. Whether Tier 4 must
be rerun depends on the changed-path identity closure: acquisition/scientific
runtime changes require it; validation/storage governance-only changes may
inherit existing Tier 4 evidence after focused and maintained regression gates.
