"""Run check ``device_liveness``: the board configuration is known (and, on
hardware, the stream is flowing), the Quest is live, and a real headset has
been prepared by Connect (marker).

A thin wrapper of the ``"device_liveness"`` closure of
``eeg.routes_pre_run.build_readiness_checks`` (Pre-run gate 2). The texts, the
action and the detail are that closure's own, unchanged; a failure carries
reason code ``"device_liveness"``. Every Run, every purpose, either stream
state; a failure refuses the Run.
"""

from __future__ import annotations

from eeg.routes_pre_run import build_readiness_checks
from eeg.run_checks.contract import (
    ALL_PURPOSES,
    CheckResult,
    DeclaredCheck,
    OnFail,
    RunCheckContext,
    Scope,
    StreamNeed,
)

NAME = "device_liveness"
GATE_KEY = "device_liveness"


def _evaluate(ctx: RunCheckContext) -> CheckResult:
    gate = build_readiness_checks(ctx.state, ctx.board)[GATE_KEY]
    return CheckResult.from_gate_mapping(gate(), reason_code=NAME)


CHECK = DeclaredCheck(
    name=NAME,
    purposes=ALL_PURPOSES,
    scope=Scope.ALWAYS,
    needs_stream=StreamNeed.EITHER,
    on_fail=OnFail.REFUSE_RUN,
    evaluate=_evaluate,
)
