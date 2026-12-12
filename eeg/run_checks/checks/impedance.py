"""Run check ``impedance``: Arm step 3, the latest contact record.

Information only since (operator, TV and Main) it fails
only when there is no EEG connection at all; every record-derived failure
passes with an informational message (the strict verdict is kept in the
evidence). Each Run's own pre-flight contact scan
(``eeg.protocol_execution.conductor._run_automatic_impedance``) is the contact
gate. Wraps ``eeg.routes_arm.impedance_gate`` (texts unchanged) with the
read-only board-manager view. Every Run, every purpose; a failure refuses
the Run (reason code ``"impedance"``).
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

NAME = "impedance"


def _evaluate(ctx: RunCheckContext) -> CheckResult:
    if ctx.board_state is None:
        raise RuntimeError("The impedance check needs the read-only board-manager view")
    return CheckResult.from_gate_mapping(routes_arm.impedance_gate(ctx.state, ctx.board_state), reason_code=NAME)


CHECK = DeclaredCheck(
    name=NAME,
    purposes=ALL_PURPOSES,
    scope=Scope.ALWAYS,
    needs_stream=StreamNeed.EITHER,
    on_fail=OnFail.REFUSE_RUN,
    evaluate=_evaluate,
)
