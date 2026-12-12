"""The one ordered list of active run checks.

To drop a check, remove it from the import and from ``ACTIVE_CHECKS`` and
update ``tests/test_run_checks_registry.py``. To swap two, swap them here and
in that test. Order matters only within a stream group: the controller always
runs the RUNNING/EITHER checks on the live stream before any STOPPED check,
so moving a STOPPED check up the list changes nothing.

This file is under ``eeg/``, so any edit here changes the runtime fingerprint
 and a protocol signature made before it reads as not current.

Phase 1 of the redesign: the four readiness-gate wrappers. Phase 2: the
STOPPED ``register_readback`` check, run inside the board's run-start stop
window. Phase 4: every other Arm step and pre-sequence refusal (protocol
signature, study configuration, software runtime, headset preparation, the
contact record, digest re-verification, refresh settling, EEG preflight,
protocol readiness) and Arm's two information-only items (headset response
check, firmware identity, both ADVISORY), each wrapping the same function Arm
calls (``eeg/routes_arm.py``). The phase-1 group stays first; the cheap
record checks come before the board and headset reads. Until a call site
uses the controller, the inline gates remain the ones that decide (and the
board's run start makes its own enforced ``?`` readback when no check made
one, so dropping ``register_readback`` here never removes the readback itself).
"""

from __future__ import annotations

from eeg.run_checks.checks import (
    connections,
    device_liveness,
    digest_reverify,
    eeg_preflight,
    firmware_identity,
    headset_prepared,
    headset_response,
    impedance,
    link_readiness,
    policy_approvals,
    protocol_readiness,
    protocol_signature,
    refresh_settling,
    register_readback,
    software_runtime,
    study_config,
)
from eeg.run_checks.contract import RunCheck

ACTIVE_CHECKS: tuple[RunCheck, ...] = (
    connections.CHECK,
    device_liveness.CHECK,
    policy_approvals.CHECK,
    link_readiness.CHECK,
    protocol_signature.CHECK,
    study_config.CHECK,
    software_runtime.CHECK,
    headset_prepared.CHECK,
    impedance.CHECK,
    digest_reverify.CHECK,
    refresh_settling.CHECK,
    eeg_preflight.CHECK,  # two parts, every Run (the toggle is removed)
    protocol_readiness.CHECK,
    headset_response.CHECK,
    firmware_identity.CHECK,
    register_readback.CHECK,
)
