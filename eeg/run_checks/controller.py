"""The run-check controller: selects the checks that apply and runs them.

The live pass (:meth:`RunStartController.run_live_checks`) runs the RUNNING
and EITHER checks, on the live stream, in registry order, and stops at the
first check that fails with REFUSE_RUN or PAUSE. A failed ADVISORY check is
recorded and the run of the list continues. STOPPED checks are not run by the
live pass: :meth:`RunStartController.stopped_window_checks` hands them to the
board's single run-start stop window
(``BrainFlowManager.prepare_run_start(..., stopped_checks=...)``), which runs
them after the ``//`` pre-query and before ``/4``. The controller itself never
stops or starts the stream and has no way to.

Fail closed (run-check redesign B phase 2) an exception raised
inside a check never escapes the controller and never lets it continue. It is
caught, its traceback goes to the log, and it becomes that check's failed
result -- "Check '<name>' could not run: <error>. The run was not started." --
with reason code :data:`CHECK_COULD_NOT_RUN_REASON_CODE`. The pass stops there
whatever the check's own on-fail rule (an ADVISORY check that cannot run
still stops it), for every purpose. This is deliberately stricter than the
inline gates, where such an exception propagated to the caller.

Phase 5: the one production call site is ``eeg.run_start_checks`` (each
technical-validation or Main Run start, ``start_protocol_use_case``). The
board's run start still enforces its own ``?`` readback (no controller passes
``register_readback`` in yet), so ``register_readback`` stays not run here.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, replace
from typing import Any

from eeg.run_checks.contract import (
    CHECK_COULD_NOT_RUN_REASON_CODE,
    CheckResult,
    OnFail,
    QueryOnlyBoard,
    ReadOnlyBoardManager,
    RunCheck,
    RunCheckContext,
    Scope,
    StoppedBoardPort,
    StoppedCheckVerdict,
    StreamNeed,
    could_not_run_message,
)

logger = logging.getLogger(__name__)

_LIVE_STREAM_NEEDS = frozenset({StreamNeed.RUNNING, StreamNeed.EITHER})

def run_check_fail_closed(check: RunCheck, ctx: RunCheckContext) -> "CheckOutcome":
    """Run one check; an exception becomes a failed, run-refusing outcome.

    The traceback is logged; the outcome's ``on_fail`` is REFUSE_RUN whatever
    the check declared, so the caller never proceeds past it."""

    try:
        result = check.run(ctx)
    except Exception as exc:  # noqa: BLE001 -- fail closed, by design
        logger.exception("Run check %r could not run; the run is not started", check.name)
        return CheckOutcome(
            name=check.name,
            on_fail=OnFail.REFUSE_RUN,
            result=CheckResult(
                passed=False,
                message=could_not_run_message(check.name, exc),
                operator_action=None,
                reason_code=CHECK_COULD_NOT_RUN_REASON_CODE,
                evidence={"error": f"{type(exc).__name__}: {exc}", "declared_on_fail": check.on_fail.value},
            ),
            raised=True,
        )
    return CheckOutcome(name=check.name, on_fail=check.on_fail, result=result)


@dataclass(frozen=True)
class CheckOutcome:
    name: str
    on_fail: OnFail
    result: CheckResult
    raised: bool = False  # the check raised; ``result`` is the fail-closed refusal


@dataclass(frozen=True)
class WindowCheck:
    """A STOPPED check bound to its context, as the board's stop window runs it.

    Called once with the window's :class:`StoppedBoardPort`; runs the check
    fail closed and answers a :class:`StoppedCheckVerdict`. It never raises.
    """

    check: RunCheck
    ctx: RunCheckContext

    @property
    def name(self) -> str:
        return self.check.name

    def __call__(self, port: StoppedBoardPort) -> StoppedCheckVerdict:
        outcome = run_check_fail_closed(self.check, replace(self.ctx, stopped_board=port))
        result = outcome.result
        return StoppedCheckVerdict(
            name=outcome.name,
            passed=result.passed,
            refuses=(not result.passed) and outcome.on_fail is not OnFail.ADVISORY,
            message=result.message,
            reason_code=result.reason_code,
            board_state_unknown=outcome.raised,
            evidence=dict(result.evidence or {}),
        )


@dataclass(frozen=True)
class LiveChecksRecord:
    """What the live-stream pass did.

    ``outcomes`` lists every check that ran, in order. ``stopped_by`` is the
    REFUSE_RUN or PAUSE outcome that ended the pass, or ``None``.
    ``advisories`` are the failed ADVISORY outcomes. ``not_run`` names the
    selected checks that did not run: those after ``stopped_by``, and the
    STOPPED checks, which this pass never runs.
    """

    outcomes: tuple[CheckOutcome, ...]
    stopped_by: CheckOutcome | None
    advisories: tuple[CheckOutcome, ...]
    not_run: tuple[str, ...]

    @property
    def passed(self) -> bool:
        return self.stopped_by is None


def validate_registry(checks: Sequence[RunCheck]) -> None:
    """Refuse a registry with a duplicate name or an invalid declaration."""

    seen: set[str] = set()
    for check in checks:
        name = getattr(check, "name", None)
        if not isinstance(name, str) or not name:
            raise ValueError(f"Run check {check!r} has no name")
        if name in seen:
            raise ValueError(f"Run check {name!r} is registered twice")
        seen.add(name)
        if not isinstance(check.scope, Scope) or not isinstance(check.needs_stream, StreamNeed):
            raise ValueError(f"Run check {name!r} has an invalid scope or stream need")
        if not isinstance(check.on_fail, OnFail):
            raise ValueError(f"Run check {name!r} has an invalid on-fail rule")
        if not check.purposes:
            raise ValueError(f"Run check {name!r} applies to no purpose")


class RunStartController:
    def __init__(self, registry: Iterable[RunCheck] | None = None) -> None:
        if registry is None:
            from eeg.run_checks.registry import ACTIVE_CHECKS

            registry = ACTIVE_CHECKS
        self._registry: tuple[RunCheck, ...] = tuple(registry)
        validate_registry(self._registry)

    @property
    def registry(self) -> tuple[RunCheck, ...]:
        return self._registry

    def select(self, purpose: str, occasion: Scope) -> tuple[RunCheck, ...]:
        """The checks that apply to this purpose on this occasion, in registry order."""

        purpose_key = str(purpose).strip().upper()
        return tuple(
            check
            for check in self._registry
            if purpose_key in check.purposes and occasion in check.scope
        )

    def build_context(
        self,
        *,
        state: Any,
        bfm: Any,
        purpose: str,
        occasion: Scope,
        run_index: int,
        is_resume: bool = False,
        campaign_id: str | None = None,
        enforce_prerun_signature: bool = True,
    ) -> RunCheckContext:
        """The context a live-stream check gets: the board as queries, plus
        the read-only board-manager view (phase 4) for the gate wrappers that
        need it."""

        return RunCheckContext(
            purpose=str(purpose).strip().upper(),
            occasion=occasion,
            run_index=int(run_index),
            is_resume=bool(is_resume),
            campaign_id=campaign_id,
            state=state,
            board=QueryOnlyBoard(bfm),
            stopped_board=None,
            board_state=ReadOnlyBoardManager(bfm),
            enforce_prerun_signature=bool(enforce_prerun_signature),
        )

    def stopped_window_checks(self, ctx: RunCheckContext) -> tuple[WindowCheck, ...]:
        """The selected STOPPED checks, in registry order, for
        ``prepare_run_start(..., stopped_checks=...)``. Each gets ``ctx`` with
        the window's port as ``stopped_board``."""

        return tuple(
            WindowCheck(check=check, ctx=ctx)
            for check in self.select(ctx.purpose, ctx.occasion)
            if check.needs_stream is StreamNeed.STOPPED
        )

    def run_live_checks(self, ctx: RunCheckContext, *, skip: Iterable[str] = ()) -> LiveChecksRecord:
        """``skip``: names the caller has already decided itself for this Run
        (phase 5: the Run-start door's inline Continue readiness and
        signature); they are listed in ``not_run`` and never run twice."""

        skipped = frozenset(skip)
        selected = self.select(ctx.purpose, ctx.occasion)
        outcomes: list[CheckOutcome] = []
        advisories: list[CheckOutcome] = []
        stopped_by: CheckOutcome | None = None
        not_run: list[str] = []
        for check in selected:
            if check.needs_stream not in _LIVE_STREAM_NEEDS or check.name in skipped:
                not_run.append(check.name)
                continue
            if stopped_by is not None:
                not_run.append(check.name)
                continue
            outcome = run_check_fail_closed(check, ctx)
            outcomes.append(outcome)
            if outcome.result.passed:
                continue
            if outcome.on_fail is OnFail.ADVISORY:
                advisories.append(outcome)
            else:
                stopped_by = outcome
        return LiveChecksRecord(
            outcomes=tuple(outcomes),
            stopped_by=stopped_by,
            advisories=tuple(advisories),
            not_run=tuple(not_run),
        )
