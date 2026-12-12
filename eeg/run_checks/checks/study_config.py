"""Run check ``study_config``: ``config/study_config.yaml`` validates (its
fingerprint can be computed).

Wraps ``eeg.routes_arm.study_config_refusal`` (Arm's pre-sequence refusal,
text unchanged). The evidence is the fingerprint. Every Run, every purpose; a
failure refuses the Run (reason code ``"study_config"``).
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

NAME = "study_config"


def _evaluate(ctx: RunCheckContext) -> CheckResult:
    fingerprint, body = routes_arm.study_config_refusal()
    if body is not None:
        return CheckResult(False, body["error"], None, NAME, dict(body))
    return CheckResult(
        True, "The study configuration validates.", None, PASSED_REASON_CODE,
        {"config_fingerprint": fingerprint},
    )


CHECK = DeclaredCheck(
    name=NAME,
    purposes=ALL_PURPOSES,
    scope=Scope.ALWAYS,
    needs_stream=StreamNeed.EITHER,
    on_fail=OnFail.REFUSE_RUN,
    evaluate=_evaluate,
)
