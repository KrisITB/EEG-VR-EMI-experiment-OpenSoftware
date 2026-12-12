"""Run check ``headset_response``: the latest headset response check for the
current headset (audit row 5 "B", operator: information
only; each Run's own wake and verified immersive entry is the headset gate).

ADVISORY: a failure is recorded and shown, never stops the Run. Wraps
``eeg.routes_arm.headset_response_note`` and Arm's advisory text
(``eeg.routes_arm._headset_response_advisory``), unchanged. Same scope as
Arm: Main, technical validation, or a real VR source (reason code
``"headset_response"``).
"""

from __future__ import annotations

import eeg.routes_arm as routes_arm
from eeg.run_checks.contract import (
    ALL_PURPOSES,
    PASSED_REASON_CODE,
    CheckResult,
    DeclaredCheck,
    OnFail,
    RunCheckContext,
    Scope,
    StreamNeed,
)

NAME = "headset_response"
PASSED_MESSAGE = "The latest headset response check shows the immersive entry verified."


def _evaluate(ctx: RunCheckContext) -> CheckResult:
    purpose = routes_arm.gate_purpose(ctx.purpose)
    _eeg_mode, vr_mode = routes_arm._device_modes(ctx.state)
    note = routes_arm.headset_response_note(ctx.state, purpose, vr_mode)
    if note is None:
        return CheckResult(True, PASSED_MESSAGE, None, PASSED_REASON_CODE, {})
    advisory = routes_arm._headset_response_advisory(note)
    return CheckResult(False, advisory["message"], None, NAME, advisory)


CHECK = DeclaredCheck(
    name=NAME,
    purposes=ALL_PURPOSES,
    scope=Scope.ALWAYS,
    needs_stream=StreamNeed.EITHER,
    on_fail=OnFail.ADVISORY,
    evaluate=_evaluate,
)
