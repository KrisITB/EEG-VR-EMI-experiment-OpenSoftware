"""Run check ``software_runtime``:, the runtime fingerprint of the
running software is known (git answered at boot), so the version a Run runs
can be recorded.

Wraps ``eeg.routes_arm.software_runtime_refusal`` (the ``software_runtime``
row Arm adds, text unchanged). Every Run, every purpose; a failure refuses
the Run (reason code ``"software_runtime"``).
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

NAME = "software_runtime"


def _evaluate(ctx: RunCheckContext) -> CheckResult:
    refusal = routes_arm.software_runtime_refusal(ctx.state)
    if refusal is not None:
        return CheckResult(False, refusal, None, NAME, {"available": False, "reason": "runtime_fingerprint_unknown"})
    return CheckResult(True, "The software runtime fingerprint is known.", None, PASSED_REASON_CODE, {})


CHECK = DeclaredCheck(
    name=NAME,
    purposes=ALL_PURPOSES,
    scope=Scope.ALWAYS,
    needs_stream=StreamNeed.EITHER,
    on_fail=OnFail.REFUSE_RUN,
    evaluate=_evaluate,
)
