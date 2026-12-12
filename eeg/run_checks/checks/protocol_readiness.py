"""Run check ``protocol_readiness``: Arm step 8, the purpose-scoped readiness
contract (the Main lock for Main; the technical-validation and
rehearsal contracts otherwise).

Wraps ``eeg.routes_arm.protocol_readiness_gate`` (texts unchanged). Every Run,
every purpose; a failure refuses the Run (reason code
``"protocol_readiness"``).
"""

from __future__ import annotations

import eeg.routes_arm as routes_arm
from eeg.run_checks.contract import (
    ALL_PURPOSES,
    CheckResult,
    DeclaredCheck,
    OnFail,
    RunCheckContext,
    Scope,
    StreamNeed,
)

NAME = "protocol_readiness"


def _evaluate(ctx: RunCheckContext) -> CheckResult:
    gate = routes_arm.protocol_readiness_gate(ctx.state, ctx.board, routes_arm.gate_purpose(ctx.purpose))
    return CheckResult.from_gate_mapping(gate, reason_code=NAME)


CHECK = DeclaredCheck(
    name=NAME,
    purposes=ALL_PURPOSES,
    scope=Scope.ALWAYS,
    needs_stream=StreamNeed.EITHER,
    on_fail=OnFail.REFUSE_RUN,
    evaluate=_evaluate,
)
