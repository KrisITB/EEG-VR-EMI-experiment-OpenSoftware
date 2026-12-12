"""Run check ``link_readiness``: the EEG node, the EEG data stream and the Quest
are all linked. A dead battery shows here as a lost link (section 9).

A thin wrapper of the ``"link_readiness"`` closure of
``eeg.routes_pre_run.build_readiness_checks`` (the raw link-only fact-check
Continue uses). The texts, the action and the detail are that closure's own,
unchanged; a failure carries reason code ``"link_readiness"``. Every Run,
every purpose, either stream state; a failure refuses the Run.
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

NAME = "link_readiness"
GATE_KEY = "link_readiness"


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
