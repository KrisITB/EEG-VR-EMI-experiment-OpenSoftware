"""Run check ``headset_prepared``:, the headset preparation done at
Connect (kept awake, boundary service paused) still verifies. It verifies,
never applies.

Wraps ``eeg.routes_arm.headset_prepared_refusal`` (Arm's pre-sequence
refusal, text unchanged; the 409 body is the evidence). Same scope as Arm:
Main, technical validation, or a real VR source, with a headset present; not
for the in-process synthetic harness. Every Run; a failure refuses the Run
(reason code ``"headset_not_prepared"``).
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

NAME = "headset_prepared"
OUT_OF_SCOPE_MESSAGE = "The headset preparation is not checked for this purpose and VR source."
PASSED_MESSAGE = "The headset preparation verifies."


def _evaluate(ctx: RunCheckContext) -> CheckResult:
    purpose = routes_arm.gate_purpose(ctx.purpose)
    _eeg_mode, vr_mode = routes_arm._device_modes(ctx.state)
    enforce = ctx.enforce_prerun_signature
    if not routes_arm.headset_in_scope(ctx.state, purpose, vr_mode, enforce=enforce):
        return CheckResult(True, OUT_OF_SCOPE_MESSAGE, None, PASSED_REASON_CODE, {"in_scope": False})
    body = routes_arm.headset_prepared_refusal(ctx.state, purpose, vr_mode, enforce=enforce)
    if body is None:
        return CheckResult(True, PASSED_MESSAGE, None, PASSED_REASON_CODE, {"in_scope": True})
    return CheckResult(False, body["error"], None, body["reason_code"], dict(body))


CHECK = DeclaredCheck(
    name=NAME,
    purposes=ALL_PURPOSES,
    scope=Scope.ALWAYS,
    needs_stream=StreamNeed.EITHER,
    on_fail=OnFail.REFUSE_RUN,
    evaluate=_evaluate,
)
