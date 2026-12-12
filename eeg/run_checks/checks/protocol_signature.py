"""Run check ``protocol_signature``:, Pre-run is complete for the Run's
purpose (a current, valid protocol signature; Main: scope).

Wraps ``eeg.routes_arm.protocol_signature_refusal`` (Arm's pre-sequence
refusal, texts unchanged; the 409 body is the evidence). Not enforced for the
in-process synthetic harness (``enforce_prerun_signature=False``), exactly as
Arm. Every Run, every purpose; a failure refuses the Run (reason code: the
refusal's own, else ``"protocol_signature"``).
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

NAME = "protocol_signature"
DOOR = "pre-run checks"
NOT_ENFORCED_MESSAGE = "The protocol signature is not checked for the in-process synthetic harness."


def _evaluate(ctx: RunCheckContext) -> CheckResult:
    if not ctx.enforce_prerun_signature:
        return CheckResult(True, NOT_ENFORCED_MESSAGE, None, PASSED_REASON_CODE, {"enforced": False})
    body = routes_arm.protocol_signature_refusal(ctx.state, routes_arm.gate_purpose(ctx.purpose), DOOR)
    if body is None:
        return CheckResult(True, "The protocol signature is current.", None, PASSED_REASON_CODE, {})
    return CheckResult(False, body["error"], None, body.get("reason_code") or NAME, dict(body))


CHECK = DeclaredCheck(
    name=NAME,
    purposes=ALL_PURPOSES,
    scope=Scope.ALWAYS,
    needs_stream=StreamNeed.EITHER,
    on_fail=OnFail.REFUSE_RUN,
    evaluate=_evaluate,
)
