"""Run check ``firmware_identity``: the board's firmware version could be
read. When it could not (``defaulted_unknown``) the Run is allowed and the
warning is recorded (ADVISORY), exactly as Arm's warning.

Wraps ``eeg.routes_arm._arm_warnings`` (text unchanged; reason code
``"firmware_identity_unknown"``). Every Run, every purpose.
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

NAME = "firmware_identity"
PASSED_MESSAGE = "The board's firmware version was read."


def _evaluate(ctx: RunCheckContext) -> CheckResult:
    warnings = routes_arm._arm_warnings(ctx.board)
    if not warnings:
        return CheckResult(True, PASSED_MESSAGE, None, PASSED_REASON_CODE, {})
    # review: any number of warnings (a second one must not raise and so
    # fail closed) the first names the advisory, every one is in the evidence.
    first = warnings[0]
    return CheckResult(False, first["message"], None, first["code"], {"warnings": list(warnings)})


CHECK = DeclaredCheck(
    name=NAME,
    purposes=ALL_PURPOSES,
    scope=Scope.ALWAYS,
    needs_stream=StreamNeed.EITHER,
    on_fail=OnFail.ADVISORY,
    evaluate=_evaluate,
)
