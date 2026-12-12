"""Run check ``policy_approvals``: the operational QC thresholds, the phantom
contact policy and the impedance method are approved on record.

A thin wrapper of the ``"policy"`` closure of
``eeg.routes_pre_run.build_readiness_checks`` (Pre-run gate 3). The texts, the
action and the detail are that closure's own, unchanged; a failure carries
reason code ``"policy_approvals"``. Every Run, every purpose, either stream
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

NAME = "policy_approvals"
GATE_KEY = "policy"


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
