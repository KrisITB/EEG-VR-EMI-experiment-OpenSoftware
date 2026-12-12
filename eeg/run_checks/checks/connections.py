"""Run check ``connections``: the EEG board and the Quest headset are both
connected on a real or emulated source.

A thin wrapper of the ``"connections"`` closure of
``eeg.routes_pre_run.build_readiness_checks`` (Pre-run gate 1). The texts, the
action and the detail are that closure's own, unchanged; a failure carries
reason code ``"connections"``. Every Run, every purpose, either stream state;
a failure refuses the Run.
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

NAME = "connections"
GATE_KEY = "connections"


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
