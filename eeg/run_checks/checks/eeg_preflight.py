"""Run check ``eeg_preflight`` at each Run's start: samples are
arriving, and no stream loss is latched.

(the operator) "The simple choice is to keep the last two
questions and drop the other three. - yes that sounds like the best choice we
have here". Of Arm step 7's five parts this check keeps two, at every Run
(``eeg.eeg_preflight.evaluate_eeg_preflight_per_run``) ``sample_delivery`` (a
sample arrived within ``stream_loss_threshold_s``, 2.0 s) and
``stream_loss_monitor`` (watchdog not suspended, board physically streaming, no
loss latched). It drops the intent half of ``board_streaming``,
``contact_qualification`` and ``marker_aux_path``, which the Run's own start
covers. Arm step 7 (``eeg.routes_arm.eeg_preflight_gate``, in the Arm attempt a
campaign Start or a Resume runs) still runs all five.

Read-only: no board command. Needs the live stream. Every purpose; a failure
refuses the Run (reason code ``"eeg_preflight"``). Old -> successor: the
``EEG_PREFLIGHT_EVERY_RUN`` registry toggle is removed; the scope is simply
``Scope.ALWAYS``.
"""

from __future__ import annotations

from eeg.eeg_preflight import evaluate_eeg_preflight_per_run
from eeg.run_checks.contract import (
    ALL_PURPOSES,
    CheckResult,
    DeclaredCheck,
    OnFail,
    RunCheckContext,
    Scope,
    StreamNeed,
)

NAME = "eeg_preflight"


def _evaluate(ctx: RunCheckContext) -> CheckResult:
    if ctx.board_state is None:
        raise RuntimeError("The EEG preflight check needs the read-only board-manager view")
    return CheckResult.from_gate_mapping(evaluate_eeg_preflight_per_run(ctx.board_state), reason_code=NAME)


CHECK = DeclaredCheck(
    name=NAME,
    purposes=ALL_PURPOSES,
    scope=Scope.ALWAYS,
    needs_stream=StreamNeed.RUNNING,
    on_fail=OnFail.REFUSE_RUN,
    evaluate=_evaluate,
)
