"""(OBCI_58 defect C) end a Run that nothing else will end.

OBCI_58 (campaign 87b4be1f, slot 21 attempt 1) the host-side Run died on a
full disk, the stream-loss hook only recorded stop fields, and the attempt
stayed ``recording`` with an open card file for 3 h 18 min until an operator
pressed Emergency EEG Off (``docs/coordination/obci58_investigation_20261104.md``,
defect C). This watchdog watches one Run per conductor start and ends it
ABORTED, with a loud reason, through ``ProtocolConductor.stop`` -- the same
path Emergency EEG Off takes, which sends the card close first and at most once
per (run_id, attempt_key) -- when either

* ``orphan_run_conductor_ended``: the conductor task that drove the Run has
  ended while that same Run is still active (needs no number); or
* ``orphan_run_overrun``: the Run is still active ``planned_span_s +
  overrun_margin_s`` after its conductor started. The planned span is the
  code's own planned SD-open-to-close span (``eeg/protocols/sd_span.py``,
  planned impedance). The margin is ``ORPHAN_RUN_OVERRUN_MARGIN_S`` (1200 s,
  operator decisi, as amended: "20 minutes"), the one place
  the number lives; the constructor argument stays required with no default
  (the conductor passes the constant), and ``None`` still leaves this one check
  UNARMED (logged at every Run start), which only tests use.

It runs on the conductor task's event loop -- in the server, the application
loop bound at app start (``AppState.bind_event_loop``); a different bound
loop is logged as an error. It starts with the Run (``ProtocolConductor.start``)
and stops in the conductor's ``finally`` once the Run is no longer active. It
never raises into acquisition. What happens on a failure:

* inside a RUNNING watch: logged at ERROR and FAILS CLOSED
  (``orphan_run_watchdog_failed``: the watched Run is ended aborted, with the
  card close, rather than left unwatched);
* while STARTING a watch: logged at ERROR and recorded on the Run's manifest
  (``orphan_run_watchdog_not_started``); the Run is NOT ended (the watch could
  not be set up, so there is nothing that could end it safely);
* computing the planned span (needed only by the overrun check) logged and
  recorded (``orphan_run_overrun_check_unavailable``); conductor-ended
  detection stays armed;
* a stop already in flight (an operator or integrity stop) is joined, never
  reported as an orphan;
* if the conductor now holds a different attempt's plan, the watch does not
  call ``stop`` (it would close that attempt's card) it logs and records
  ``orphan_run_stop_skipped_plan_mismatch``.
"""

from __future__ import annotations

import asyncio
import logging
import math
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Optional

logger = logging.getLogger(__name__)

#:  ("20 minutes", replacing the earlier
#: "300 s") the overrun check ends a Run still active this many seconds past its
#: planned span. Fixed; not read from the study config.
ORPHAN_RUN_OVERRUN_MARGIN_S = 1200.0

ORPHAN_RUN_OVERRUN = "orphan_run_overrun"
ORPHAN_RUN_CONDUCTOR_ENDED = "orphan_run_conductor_ended"
ORPHAN_RUN_WATCHDOG_FAILED = "orphan_run_watchdog_failed"
RUN_ENDED = "run_ended"
ORPHAN_RUN_DETECTED_EVENT = "orphan_run_detected"


def _is_card_file_run(plan) -> bool:
    """Default scope: Runs that open a physical/modelled card file (Phase 7A1 attempts)."""

    return bool((getattr(plan, "design", None) or {}).get("phase7a1_attempt"))


def _planned_card_span_s() -> float:
    from eeg.protocols.sd_span import planned_physical_run_sd_span

    return float(planned_physical_run_sd_span(planned_impedance=True).total_s)


@dataclass
class _Watch:
    key: tuple
    run: Any
    conductor_task: asyncio.Task
    planned_span_s: Optional[float]
    margin_s: Optional[float]
    started_monotonic: Optional[float] = None
    deadline_monotonic: Optional[float] = None
    outcome: Optional[str] = None
    detail: Optional[str] = None
    acting: bool = False
    task: Optional[asyncio.Task] = field(default=None, repr=False)

    def to_dict(self) -> dict:
        return {
            "run_id": self.key[0] if self.key else None,
            "attempt_key": self.key[1] if self.key else None,
            "outcome": self.outcome,
            "detail": self.detail,
            "planned_span_s": self.planned_span_s,
            "margin_s": self.margin_s,
            "started_monotonic": self.started_monotonic,
            "deadline_monotonic": self.deadline_monotonic,
        }


class OrphanRunWatchdog:
    """Per-Run orphan detector owned by one ``ProtocolConductor``."""

    def __init__(
        self,
        *,
        overrun_margin_s: Optional[float],
        planned_span_s: Optional[float] = None,
        clock: Optional[Callable[[], float]] = None,
        sleep: Optional[Callable[[float], Awaitable[None]]] = None,
        loop_provider: Optional[Callable[[], Optional[asyncio.AbstractEventLoop]]] = None,
        applies_to: Optional[Callable[[Any], bool]] = None,
    ) -> None:
        if overrun_margin_s is not None:
            margin = float(overrun_margin_s)
            if not math.isfinite(margin) or margin < 0:
                raise ValueError("overrun_margin_s must be a finite, non-negative number of seconds")
            overrun_margin_s = margin
        self.overrun_margin_s = overrun_margin_s
        self._planned_span_s = None if planned_span_s is None else float(planned_span_s)
        self._clock = clock
        self._sleep = sleep if sleep is not None else asyncio.sleep
        self.loop_provider = loop_provider
        self.applies_to = applies_to if applies_to is not None else _is_card_file_run
        self._watches: dict[tuple, _Watch] = {}

    # ------------------------------------------------------------ introspection

    @property
    def planned_span_s(self) -> float:
        if self._planned_span_s is None:
            self._planned_span_s = _planned_card_span_s()
        return self._planned_span_s

    def outcomes(self) -> dict[tuple, dict]:
        return {key: watch.to_dict() for key, watch in self._watches.items()}

    def watch_tasks(self) -> list[asyncio.Task]:
        return [watch.task for watch in self._watches.values() if watch.task is not None]

    # ------------------------------------------------------------ lifecycle

    def watch(self, conductor, plan, conductor_task: asyncio.Task) -> None:
        """Start watching the Run ``conductor`` has just started. Never raises."""

        try:
            if not self.applies_to(plan):
                return
            run = getattr(conductor.protocol_manager, "active_run", None)
            key = conductor._physical_close_key(plan)
            if run is None or key is None:
                logger.warning(
                    "Orphan-Run watchdog: no active Run for %s at conductor start; nothing to watch",
                    key,
                )
                return
            previous = self._watches.get(key)
            if previous is not None and previous.task is not None and not previous.task.done():
                if not previous.acting:
                    previous.outcome = previous.outcome or "superseded"
                    previous.task.cancel()
            margin = self.overrun_margin_s
            planned: Optional[float] = None
            if margin is not None:
                # only the overrun check needs the span; its failure must
                # never switch off conductor-ended detection.
                try:
                    planned = self.planned_span_s
                except Exception as span_exc:
                    logger.error(
                        "Orphan-Run watchdog for %s: planned span unavailable (%s: %s); the "
                        "overrun check is off for this Run, conductor-ended detection stays armed",
                        key,
                        type(span_exc).__name__,
                        span_exc,
                    )
                    conductor._record_event_best_effort(
                        "orphan_run_overrun_check_unavailable",
                        {"run_id": key[0], "attempt_key": key[1], "error_type": type(span_exc).__name__,
                         "message": str(span_exc)},
                    )
                    margin = None
            watch = _Watch(
                key=key,
                run=run,
                conductor_task=conductor_task,
                planned_span_s=planned,
                margin_s=margin,
            )
            self._watches[key] = watch
            loop = conductor_task.get_loop()
            bound = self.loop_provider() if callable(self.loop_provider) else None
            if bound is not None and bound is not loop:
                logger.error(
                    "Orphan-Run watchdog: the conductor runs on a loop other than the bound "
                    "application loop; watching on the conductor's loop"
                )
            watch.task = loop.create_task(self._watch(conductor, watch), name=f"orphan-run-watch:{key}")
        except Exception as exc:
            # not fail-closed (see the module docstring); logged and recorded.
            logger.error(
                "%s: the orphan-Run watchdog could not start for %s (%s: %s); the Run continues "
                "without it",
                ORPHAN_RUN_WATCHDOG_FAILED,
                getattr(plan, "run_id", None),
                type(exc).__name__,
                exc,
            )
            try:
                conductor._record_event_best_effort(
                    "orphan_run_watchdog_not_started",
                    {
                        "run_id": getattr(plan, "run_id", None),
                        "error_type": type(exc).__name__,
                        "message": str(exc),
                    },
                )
            except Exception:
                logger.error("Orphan-Run watchdog: could not record the start failure", exc_info=True)

    def conductor_exited(self, conductor, plan) -> None:
        """From the conductor's ``finally``: stop the watch once its Run has ended. Never raises."""

        try:
            key = conductor._physical_close_key(plan)
            watch = self._watches.get(key) if key is not None else None
            if watch is None or watch.task is None or watch.task.done() or watch.acting:
                return
            if self._run_active(conductor, watch):
                # The conductor is leaving with its Run still active: the watch
                # sees its task end and ends the Run (orphan_run_conductor_ended).
                return
            watch.outcome = watch.outcome or RUN_ENDED
            watch.task.cancel()
        except Exception as exc:
            logger.error(
                "Orphan-Run watchdog: exit hook failed (%s: %s); the watch keeps running",
                type(exc).__name__,
                exc,
            )

    # ------------------------------------------------------------ the watch

    def _now(self) -> float:
        if self._clock is not None:
            return float(self._clock())
        return float(asyncio.get_running_loop().time())

    @staticmethod
    def _run_active(conductor, watch: _Watch) -> bool:
        return getattr(conductor.protocol_manager, "active_run", None) is watch.run

    async def _watch(self, conductor, watch: _Watch) -> None:
        try:
            watch.started_monotonic = self._now()
            if watch.margin_s is None:
                logger.warning(
                    "Orphan-Run watchdog for %s: the overrun check is not armed (no margin was "
                    "supplied); conductor-ended detection is armed",
                    watch.key,
                )
            else:
                watch.deadline_monotonic = (
                    watch.started_monotonic + watch.planned_span_s + watch.margin_s
                )
            while True:
                if not self._run_active(conductor, watch):
                    watch.outcome = watch.outcome or RUN_ENDED
                    return
                if watch.conductor_task.done():
                    await self._end_orphan(
                        conductor,
                        watch,
                        ORPHAN_RUN_CONDUCTOR_ENDED,
                        "the conductor task ended while its Run was still active",
                    )
                    return
                sleeper: Optional[asyncio.Future] = None
                waiters: set = {watch.conductor_task}
                if watch.deadline_monotonic is not None:
                    now = self._now()
                    remaining = watch.deadline_monotonic - now
                    if remaining <= 0:
                        await self._end_orphan(
                            conductor,
                            watch,
                            ORPHAN_RUN_OVERRUN,
                            f"still active {now - watch.started_monotonic:.1f} s after its conductor "
                            f"started; planned span {watch.planned_span_s:.2f} s + margin "
                            f"{watch.margin_s:.2f} s",
                        )
                        return
                    sleeper = asyncio.ensure_future(self._sleep(remaining))
                    waiters.add(sleeper)
                try:
                    await asyncio.wait(waiters, return_when=asyncio.FIRST_COMPLETED)
                finally:
                    if sleeper is not None and not sleeper.done():
                        sleeper.cancel()
                if sleeper is not None and sleeper.done() and not sleeper.cancelled():
                    sleeper.result()  # surface a failing injected sleep (fails closed below)
        except asyncio.CancelledError:
            watch.outcome = watch.outcome or "watch_stopped"
            raise
        except Exception as exc:
            logger.error(
                "%s for %s: %s: %s -- ending the Run (fail closed)",
                ORPHAN_RUN_WATCHDOG_FAILED,
                watch.key,
                type(exc).__name__,
                exc,
            )
            if watch.acting:
                return
            try:
                if self._run_active(conductor, watch):
                    await self._end_orphan(
                        conductor, watch, ORPHAN_RUN_WATCHDOG_FAILED, f"{type(exc).__name__}: {exc}"
                    )
                else:
                    watch.outcome = watch.outcome or RUN_ENDED
            except Exception as final_exc:  # never raise out of the watch task
                logger.error(
                    "Orphan-Run watchdog: fail-closed stop for %s also failed: %s: %s",
                    watch.key,
                    type(final_exc).__name__,
                    final_exc,
                )

    async def _end_orphan(self, conductor, watch: _Watch, code: str, detail: str) -> None:
        watch.acting = True
        in_flight = getattr(conductor, "_stop_in_flight", None)
        if in_flight is not None and not in_flight.done():
            # a stop is already ending this Run (it may have landed before
            # the conductor task's first step); join it, report nothing.
            try:
                await asyncio.shield(in_flight)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.error(
                    "Orphan-Run watchdog for %s: the stop already in flight failed: %s: %s",
                    watch.key,
                    type(exc).__name__,
                    exc,
                )
            if not self._run_active(conductor, watch):
                watch.outcome = RUN_ENDED
                return
        watch.outcome = code
        watch.detail = detail
        reason = f"{code}: {detail}"
        logger.error(
            "Orphan Run %s (attempt %s): %s -- ending it aborted; the card close is sent first",
            watch.key[0],
            watch.key[1],
            reason,
        )
        conductor._record_event_best_effort(
            ORPHAN_RUN_DETECTED_EVENT,
            {"reason_code": code, "ticket": "T-209", **watch.to_dict()},
        )
        current_key = conductor._physical_close_key(getattr(conductor, "_plan", None))
        if current_key != watch.key:
            # stop closes the card of conductor._plan; that is another
            # attempt now, so stopping here would act on the wrong Run.
            watch.outcome = "plan_mismatch"
            logger.error(
                "Orphan Run %s: not stopped -- the conductor now holds attempt %s",
                watch.key,
                current_key,
            )
            conductor._record_event_best_effort(
                "orphan_run_stop_skipped_plan_mismatch",
                {"reason_code": code, "watched": list(watch.key),
                 "conductor_plan": list(current_key) if current_key else None},
            )
            return
        try:
            # Shielded: the conductor's own exit hook must never cancel the stop
            # this watch has started.
            await asyncio.shield(conductor.stop(reason))
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.error(
                "Orphan Run %s: the conductor stop failed: %s: %s",
                watch.key,
                type(exc).__name__,
                exc,
            )
            conductor._record_event_best_effort(
                "orphan_run_stop_failed",
                {"reason_code": code, "error_type": type(exc).__name__, "message": str(exc)},
            )


__all__ = [
    "ORPHAN_RUN_CONDUCTOR_ENDED",
    "ORPHAN_RUN_DETECTED_EVENT",
    "ORPHAN_RUN_OVERRUN",
    "ORPHAN_RUN_OVERRUN_MARGIN_S",
    "ORPHAN_RUN_WATCHDOG_FAILED",
    "OrphanRunWatchdog",
    "RUN_ENDED",
]
