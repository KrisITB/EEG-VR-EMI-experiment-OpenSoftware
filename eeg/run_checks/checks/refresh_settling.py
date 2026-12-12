"""Run check ``refresh_settling``: Arm step 6, a current signed
refresh-settling line from the headset response check for the Run's purpose.

Wraps ``eeg.routes_arm.refresh_settling_gate`` (the judgement and texts of
``eeg.arm_sequence._run_fixed_settling_step``, unchanged). The evidence is the
settle boundary Arm freezes. Every Run, every purpose; a failure refuses the
Run (reason code ``"refresh_settling"``).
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

NAME = "refresh_settling"


def _evaluate(ctx: RunCheckContext) -> CheckResult:
    gate = routes_arm.refresh_settling_gate(ctx.state, routes_arm.gate_purpose(ctx.purpose))
    return CheckResult.from_gate_mapping(gate, reason_code=NAME)


CHECK = DeclaredCheck(
    name=NAME,
    purposes=ALL_PURPOSES,
    scope=Scope.ALWAYS,
    needs_stream=StreamNeed.EITHER,
    on_fail=OnFail.REFUSE_RUN,
    evaluate=_evaluate,
)
