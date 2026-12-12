"""Run check ``register_readback``: the EEG board's settings read back with
``?`` inside the run start's stop window match what the run needs.

A STOPPED check: the board's run start (``BrainFlowManager.prepare_run_start``)
runs it after the ``//`` pre-query has proved default mode and before ``/4``,
and hands it the window's ``StoppedBoardPort``. ``port.register_readback`` is
The ``?`` readback compared as (global registers on both chips
channel settings while the configuration authority is known); a mismatch or
an unreadable reply has already stopped board use (configuration recovery)
when it returns. The refusal text is
``eeg.cyton_registers.run_start_readback_refusal`` -- the same text the board
uses for its own enforced readback, which it makes only when no check made
one, so ``?`` is sent once per run start either way. Every Run, every purpose;
a failure refuses the Run (reason code ``"register_readback"``). The operator
action is ``run_start_readback_action`` for the Run's purpose (the software
recovery for a channel-setting difference only, the power cycle otherwise).

fix (third) the software recovery is named only when the retry
has a qualified predecessor. The check cannot know that (its port offers only
the readback and the mode query), so it passes ``qualified_predecessor=None``,
which gives the power cycle -- the same text the board's own readback gives,
since after a refusal in the window the retry never has one
(``BrainFlowManager._run_stopped_window_checks``).
"""

from __future__ import annotations

from eeg.cyton_registers import run_start_readback_action, run_start_readback_refusal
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

NAME = "register_readback"
PASSED_MESSAGE = "The EEG board's settings match."


def _evaluate(ctx: RunCheckContext) -> CheckResult:
    port = ctx.stopped_board
    if port is None:
        raise RuntimeError("The register readback runs only inside the board's run-start stop window")
    register_check = dict(port.register_readback())
    # Unknown -> the power cycle (see the module docstring).
    qualified_predecessor = None
    refusal = run_start_readback_refusal(
        register_check, purpose=ctx.purpose, qualified_predecessor=qualified_predecessor
    )
    evidence = {"register_check": register_check}
    if refusal is None:
        return CheckResult(True, PASSED_MESSAGE, None, PASSED_REASON_CODE, evidence)
    action = run_start_readback_action(
        register_check, purpose=ctx.purpose, qualified_predecessor=qualified_predecessor
    )
    return CheckResult(False, refusal, action, NAME, evidence)


CHECK = DeclaredCheck(
    name=NAME,
    purposes=ALL_PURPOSES,
    scope=Scope.ALWAYS,
    needs_stream=StreamNeed.STOPPED,
    on_fail=OnFail.REFUSE_RUN,
    evaluate=_evaluate,
)
