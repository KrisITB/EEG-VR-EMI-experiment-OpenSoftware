"""``ProtocolConductor`` -- runs backend-authoritative protocol blocks and
marker timing against a live (or emulated) VR/EEG runtime.

Split out of the former single-file ``eeg/protocol_execution.py`` (move-only).
This is the single largest resulting file: the class was
not split across files (a class body is not divided across submodules any
more than a function's is -- see the split PR's own non-negotiable rules),
so every method the conductor owns, including its abort/recovery paths
(``stop``, ``_announce_abort``, ``mark_postflight_complete``,
``_close_physical_sd_for_run``), stays intact in this one file.

Five module-level constants this file reads (``MASTER_BASELINE_DURATION_S``,
``MASTER_IMMERSIVE_SETTLE_S``, ``MASTER_IMMERSIVE_PROBE_SETTLE_S`` and
``MASTER_IMMERSIVE_FINAL_SETTLE_S``) are read through the live
``eeg.protocol_execution`` package object (``_pe.<NAME>``) rather than as
plain imported names, at the exact call sites that read them -- see
``scheduler.py``'s module docstring for why: it preserves
``tests/test_aliasing_protocols.py``'s (and the original module's own
top-of-file comment's) expectation that monkeypatching
``eeg.protocol_execution.<NAME>`` is observed by every consumer.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import random
import time
from datetime import datetime, timezone
from typing import Awaitable, Callable, Optional

import eeg.protocol_execution as _pe

from eeg.aliasing_sequence import ALIASING_HYPOTHESIS
from eeg.acquisition.continue_readiness import verify_evidence_digest
from eeg.acquisition.semantic_markers import SemanticMarkerTransmitter
from eeg.acquisition.compact_boundary import (
    SETTLING_TOLERANCE_S,
    BoundaryStep,
    CompactEvidenceBoundary,
    NONFORMAL_COMPACT_BOUNDARY_POLICY,
    SettlingIncompleteError,
    main_refresh_adherence_boundary_policy,
)
from eeg.contracts.acquisition import HostConditionEvent
from eeg.contracts.timing import (
    FILTER_ISOLATION_CONTEXT_S,
    FILTER_ISOLATION_GUARD_SCHEMA,
)
from eeg.protocols import sequence_payload_hash
from eeg.operational_qc.stream_link_guard import StreamLostError
from eeg.operator_guidance import failed_electrodes_from_impedance
from eeg.pair_state_machine import PairState, PairStateMachineError
from eeg.run_screenshots import detect_immersive_confirmed, save_run_screenshot
from eeg.technical_validation.refresh_settling import METHOD_ID as REFRESH_SETTLING_METHOD_ID
from vr.quest_control import (
    DEVTOOLS_FIXED_ORIGIN_PORT,
    immersive_entry_confirmed,
    immersive_entry_opened_page,
)

from eeg.protocol_execution.shared import (
    BASELINE_POST_END,
    BASELINE_POST_START,
    BASELINE_PRE_END,
    BASELINE_PRE_START,
    MASTER_HARDWARE_SETTLE_S,
    MASTER_IMMERSIVE_MAX_ATTEMPTS,
    MASTER_SEQUENCE_SCHEMA,
    SCREENSHOT_EXPECTED_BRIGHTNESS_PERCENT,
    SCREENSHOT_STIMULUS_RANDOM_FRACTION,
    TIMING_QC_SCHEMA,
    ProtocolBlock,
    ProtocolExecutionError,
    ProtocolExecutionPlan,
    ProtocolExecutionRuntime,
    TimedProtocolInterval,
    _round_optional,
    _strip_content,
    logger,
)
from eeg.protocol_execution.markers import (
    TimingQcLevels,
    build_timing_qc_summary,
    timing_qc_level,
    validate_filter_isolation_guard,
)
from eeg.protocol_execution.scheduler import (
    _estimated_operational_duration,
    _planned_timed_sequence_duration_s,
    _timed_sequence_intervals,
    build_execution_plan,
)
from eeg.protocol_execution import boundary_contact, post_scan_not_valid
from eeg.protocol_execution.orphan_run_watchdog import ORPHAN_RUN_OVERRUN_MARGIN_S, OrphanRunWatchdog

# The page's own scene state the refresh verification requires
# (``vr/refresh_verification.py``, the ``scene_visual_state`` precondition).
REFRESH_VERIFICATION_REQUIRED_VISUAL_STATE = "WHITE"

#: G6: the acknowledgement id of an epoch's evidence-panel hide carries this mark
#: (see :func:`evidence_overlay_hidden_ack_id`), on the same visual-ACK router as the
#: condition ACKs.
EVIDENCE_OVERLAY_HIDDEN_ACK_MARK = "#evidence_overlay_hidden"


def evidence_overlay_hidden_ack_id(condition_id: str, refresh_revision) -> str:
    """The hide acknowledgement id: condition id, the mark, and the refresh revision
    (vr review V4), so an acknowledgement of another epoch's hide cannot match."""

    return f"{condition_id}{EVIDENCE_OVERLAY_HIDDEN_ACK_MARK}#r{refresh_revision}"


#: Post-restoration settling (rig abort) after the policy wait the
#: boundary clock is read again and any shortfall is waited out, at most this
#: many extra waits, each at least ``SETTLING_TOPUP_MIN_SLEEP_S`` long. On the
#: live server (uvloop) ``asyncio.sleep`` rounds to the nearest millisecond and
#: the loop clock reads whole milliseconds, so a minimum such as 1.625035 s can
#: measure 1.625 s; one 1 ms top-up closes it. The minimum and its tolerance
#: are unchanged; a boundary still short after these waits fails as before.
SETTLING_TOPUP_MAX_SLEEPS = 5
SETTLING_TOPUP_MIN_SLEEP_S = 0.001

#: A failing protocol_status broadcast is logged at most once per this interval
#: (the first time with its traceback); later failures in it are counted.
STATUS_FAILURE_LOG_INTERVAL_S = 60.0


# Moved to eeg.protocol_execution.post_scan_not_valid; the names are kept here.
POST_SCAN_NOT_VALID_VERDICT = post_scan_not_valid.POST_SCAN_NOT_VALID_VERDICT
_post_scan_not_valid_reason = post_scan_not_valid.post_scan_not_valid_reason


def quest_refresh_not_verified_message(refresh: dict, condition_id: str, *, rate_hz=None) -> str:
    """eeg-review N3: the operator's stop message when a boundary refresh is not verified.

    Plain words: what happened and the next step on the page that shows it; the status and
    reason codes stay on the refresh record, not in the message. It opens with
    ``Quest refresh <word> for <epoch>`` so the retry classifier
    (``eeg.campaign_auto_retry._QUEST_REFRESH_RE``) reads it as a refresh-not-verified stop.
    The exception (eeg-review E1) is the Run escalation carried into this verification: it
    carries the audit path's stop words, so the classifier reads the same adherence stop,
    and its own next step.
    """

    status = str(refresh.get("verification_status") or "")
    reasons = set(refresh.get("invalidation_reasons") or [])
    rate = refresh.get("requested_target_rate_hz", rate_hz)
    try:
        rate_text = f"{float(rate):g} Hz"
    except (TypeError, ValueError):
        rate_text = "display-rate"
    if "retained_escalation_abort_requested" in reasons:
        return (
            f"Run stopped before {condition_id} was recorded: earlier epochs of this Run were not "
            "verified at their requested display rate (two in a row, or three in all), because the "
            "display was off that rate or the headset's evidence was incomplete "
            "(retained-adherence escalation requested run abort). Check that the headset's page "
            "stays open and connected so it can send complete display-rate evidence, then start "
            "the Run again from this page."
        )
    if status == "timed_out":
        what = (
            f"the headset did not confirm the requested {rate_text} display rate in time, "
            "so the Run stopped before this epoch was recorded"
        )
    elif status in {"invalid", "mismatch"} or any(str(reason).endswith("_mismatch") for reason in reasons):
        what = (
            f"the headset's display mode or frame timing did not match the requested {rate_text}, "
            "so the Run stopped before this epoch was recorded"
        )
    else:
        what = (
            f"the headset did not send enough evidence to confirm the requested {rate_text} display "
            "rate, so the Run stopped before this epoch was recorded"
        )
    return (
        f"Quest refresh unconfirmed for {condition_id}: {what}. Check that the headset is awake "
        "with its page open, then start the Run again from this page."
    )


def _boundary_state_unreadable_message(exc) -> str:
    """The pre-phase refusal on an unreadable boundary state, led by its reason code (follow-up audit)."""

    detail = f" ({exc})" if exc is not None else ""
    return (
        f"{post_scan_not_valid.BOUNDARY_STATE_UNREADABLE}: "
        f"{post_scan_not_valid.BOUNDARY_STATE_UNREADABLE_TEXT}{detail}"
    )


class ProtocolConductor:
    """Runs backend-authoritative protocol blocks and marker timing."""

    def __init__(
        self,
        protocol_manager,
        board_manager,
        runtime: ProtocolExecutionRuntime,
        gate_manager=None,
        *,
        monotonic_clock: Callable[[], float] | None = None,
        deadline_sleep: Callable[[float], Awaitable[None]] | None = None,
    ) -> None:
        """
        Initializes the ProtocolConductor.

        Parameters
        ----------
        protocol_manager : object
            Manager for overarching protocol state and recording.
        board_manager : object
            Manager for hardware board interaction and markers.
        runtime : ProtocolExecutionRuntime
            The runtime implementation handling specific hardware control.
        gate_manager : object, optional
            Manager for operator gates and readiness checks, by default None.
        """
        self.protocol_manager = protocol_manager
        self.board_manager = board_manager
        self.runtime = runtime
        self.gate_manager = gate_manager
        self._task: Optional[asyncio.Task] = None
        self._plan: Optional[ProtocolExecutionPlan] = None
        self._stop_reason = "operator_stop"
        self._last_stop_result: Optional[dict] = None
        #  (independent review, MAJOR on
        # item-3-phase-4) tracks a `stop` call currently unwinding, so a
        # second concurrent caller awaits it instead of re-cancelling the
        # task or overwriting `_stop_reason` mid-cleanup. See `stop`.
        self._stop_in_flight: Optional[asyncio.Task] = None
        # Run-end race: the conductor task whose Run
        # already ended normally (mark_postflight_complete ran inside it) and
        # is only finishing its `finally` cleanup. stop waits for that
        # cleanup instead of cancelling it -- see `_stop_locked`.
        self._ended_task: Optional[asyncio.Task] = None
        self._status = self._idle_status()
        self._timing_qc_rows: list[dict] = []
        self._timing_qc_anchor_monotonic: Optional[float] = None
        self._timing_qc_schedule_shift_s = 0.0
        self._timing_qc_planned_duration_s: Optional[float] = None
        # the Run's timing QC levels, built from its own design at plan start.
        self._timing_qc_levels: Optional[TimingQcLevels] = None
        self._last_marker_lsl: Optional[float] = None
        # The Run attempts whose one physical SD close was attempted (review)
        # each keyed on (run_id, attempt_key) run_id is the slot id, shared by every
        # attempt of the slot. Reset at every start.
        self._physical_close_attempted_keys: set[tuple] = set()
        self._monotonic_clock = monotonic_clock
        self._deadline_sleep = deadline_sleep
        self._phase6b_prepared_epochs: dict[int, dict] = {}
        self._phase6b_current_revision: Optional[int] = None
        self._semantic_transmitter = SemanticMarkerTransmitter(board_manager)
        # (OBCI_58 defect C) ends a Run its conductor left active, or one
        # still active past its planned span + margin. The margin is 's
        # fixed 1200 s (ORPHAN_RUN_OVERRUN_MARGIN_S). AppState binds its loop
        # provider to the application loop.
        self.orphan_watchdog: Optional[OrphanRunWatchdog] = OrphanRunWatchdog(
            overrun_margin_s=ORPHAN_RUN_OVERRUN_MARGIN_S
        )

    def start(self, plan: ProtocolExecutionPlan) -> None:
        """
        Starts the execution of a given protocol plan asynchronously.

        Parameters
        ----------
        plan : ProtocolExecutionPlan
            The plan to execute.

        Raises
        ------
        RuntimeError
            If a protocol is already running.
        """
        # Ensure we don't start multiple protocols simultaneously
        if self._task is not None and not self._task.done():
            raise RuntimeError("A protocol conductor is already running")
        self._plan = plan
        self._stop_reason = "operator_stop"
        self._last_stop_result = None
        # every start is a new card file; its close is owed afresh.
        self._physical_close_attempted_keys = set()
        self._phase6b_prepared_epochs = {}
        self._phase6b_current_revision = None
        self._status = self._status_patch(
            phase="starting",
            planned_blocks=plan.planned_blocks,
            **_estimated_operational_duration(plan, self.board_manager),
            current_block=None,
            abort_reason=None,
            vr_ack_status="idle",
            adb_stabilization_active=False,
            active_run=None,
            last_completed_run=None,
            # How far the stimulus got: kept on an abort so the campaign can
            # name an aborted Run "aborted after the full stimulus" or "aborted
            # at condition N" (Run 6).
            conditions_completed=0,
            stimulus_complete=False,
            timing_qc=build_timing_qc_summary([], planned_duration_s=_planned_timed_sequence_duration_s(plan)),
        )
        self._task = asyncio.create_task(self._run(plan))
        # the orphan-Run watch starts with the Run (never raises).
        watchdog = getattr(self, "orphan_watchdog", None)
        if watchdog is not None:
            watchdog.watch(self, plan, self._task)

    async def run_to_completion(self, plan: ProtocolExecutionPlan) -> dict:
        """
        Starts the execution of a protocol plan and waits until it completes.

        Parameters
        ----------
        plan : ProtocolExecutionPlan
            The plan to execute.

        Returns
        -------
        dict
            The final status of the conductor.

        Raises
        ------
        RuntimeError
            If a protocol is already running.
        """
        if self._task is not None and not self._task.done():
            raise RuntimeError("A protocol conductor is already running")
        self._plan = plan
        self._last_stop_result = None
        # every start is a new card file; its close is owed afresh.
        self._physical_close_attempted_keys = set()
        self._phase6b_prepared_epochs = {}
        self._phase6b_current_revision = None
        self._status = self._status_patch(
            phase="starting",
            planned_blocks=plan.planned_blocks,
            **_estimated_operational_duration(plan, self.board_manager),
            active_run=None,
            last_completed_run=None,
            timing_qc=build_timing_qc_summary([], planned_duration_s=_planned_timed_sequence_duration_s(plan)),
        )
        await self._run(plan)
        return self.status()

    async def stop(self, reason: str = "operator_stop") -> dict:
        """
        Stops the currently running protocol.

        Parameters
        ----------
        reason: str, optional
            The reason for stopping, by default "operator_stop".

        Returns
        -------
        dict
            The status of the conductor after stopping.

        Notes
        -----
          (independent review, MAJOR on
        item-3-phase-4) safe to call while another `stop` is already
        unwinding. `execute_collection_slot`'s loop-break `stop` call
         races `abort_collection_current`'s own `stop` call through
        exactly this method -- the physical SD close inside the first
        caller's cleanup (`_close_physical_sd_for_run`, ``_run``'s
        ``except asyncio.CancelledError`` handler) awaits for
        ``EEG_SD_CLOSE_DELAY_S`` (>= 2s) at an *unshielded* await point,
        and a second, un-guarded `self._task.cancel` landing during that
        window injects a further `CancelledError` right there, aborting the
        close mid-flight and skipping the success event; both callers then
        see ``protocol_manager.active_run`` still set (the interrupted
        abort never reached `protocol_manager.stop`) and each
        independently retries the physical close, producing two false
        ``physical_sd_close_failed`` events and a doubled abort-reason
        suffix in the manifest. A second caller arriving while a stop is
        already in flight now awaits that in-flight stop's own result
        instead -- it never re-cancels the task or overwrites
        ``_stop_reason`` mid-cleanup.
        """
        in_flight = self._stop_in_flight
        if in_flight is not None and not in_flight.done():
            return await in_flight
        task = asyncio.ensure_future(self._stop_locked(reason))
        self._stop_in_flight = task
        try:
            return await task
        finally:
            if self._stop_in_flight is task:
                self._stop_in_flight = None

    async def _stop_locked(self, reason: str) -> dict:
        """The actual stop body -- see `stop`'s in-flight guard above.

        Never call this directly; always go through `stop()`, which is
        what makes concurrent stop() calls safe.
        """

        self._stop_reason = reason
        # Cancel the task if it is running
        if self._task is not None and not self._task.done():
            if self._task is self._ended_task:
                # The Run already ended normally and the task is only running
                # its end-of-Run cleanup (SD handoff, stop_eeg_stream, screen-
                # timeout restore, gate clear). Cancelling would cut that
                # cleanup short; wait for it instead (asyncio.wait never
                # cancels the task, even if this caller is cancelled).
                await asyncio.wait({self._task})
            else:
                self._task.cancel()
                try:
                    await self._task
                except asyncio.CancelledError:
                    pass
        self._task = None
        self._ended_task = None

        #    (second
        # "abort-invalidation is wired into an unreachable
        # branch") the call below used to sit inside the
        # `active_run is not None` branch, AFTER the `_last_stop_result is
        # not None` early return below. On the real operator-stop path,
        # start sets self._task; this method cancels it; _run's
        # CancelledError handler sets self._last_stop_result BEFORE this
        # method resumes past `await self._task`; so this method always
        # returned at the early-return line and never reached the
        # invalidate call. A stop called BETWEEN Runs (no live task
        # active_run is None -- exactly the case where a pending boundary
        # scan exists) fell through to the "already_stopped" branch further
        # below, also without invalidating. Net effect: an operator abort
        # did not end sharing at all. invalidate is now called here
        # unconditionally, on every real stop invocation -- before either
        # early return -- so a scan taken before this stop is never offered
        # as the next Run's pre-scan without a fresh measurement, on any
        # reachable path (live-task-cancel, no-live-task/already-stopped,
        # or a repeated stop call after one already completed). This
        # method is the abort/emergency-stop path only (routes_protocols.py's
        # stop endpoint, the wireless-rail-safety owner failure, server
        # shutdown) -- never the normal end-of-Run completion path, which
        # does not call this method.
        #
        # (same, MINOR) boundary_contact.invalidate reads
        # the durable state file first and fails CLOSED on a corrupt/
        # unreadable one (BoundaryContactStateError). Fail-
        # closed is right for a read that decides whether a scan may be
        # shared forward; it must not be able to prevent an operator abort
        # from completing. A read failure here is recorded to the manifest
        # (so an operator/ can see the schedule state needs attention)
        # and the abort proceeds -- worst case, a corrupt state file leaves
        # a stale pending scan for a later Run's pre-phase to independently
        # reject on its own read of the same file, not a stop that never
        # runs.
        # any failure here (an OSError on a full disk, not only the
        # state error) is recorded and must not skip the physical close below.
        self._invalidate_boundary_contact_for_abort()

        if self._last_stop_result is not None:
            return {**self._last_stop_result, "conductor": self.status()}

        # Stop the recording on the protocol manager side if there's an active run
        if getattr(self.protocol_manager, "active_run", None) is not None:
            close_reason = reason
            if self._plan is not None and self._physical_close_attempted_for(self._plan):
                # Review: this Run's one close was already attempted (its
                # outcome is recorded); never a second close.
                self._record_event_best_effort(
                    "physical_main_sd_close_skipped",
                    {"reason": "close_already_attempted_for_this_run", "run_id": self._plan.run_id},
                )
            elif self._plan is not None and self._phase7a1_enabled(self._plan):
                try:
                    await self._close_physical_sd_for_run(
                        self._plan,
                        restore_stream=True,
                    )
                except Exception as close_exc:
                    close_reason = f"{reason}; physical_sd_close_failed:{close_exc}"
            self._last_stop_result = self.protocol_manager.stop(
                board_manager=self.board_manager,
                status="aborted",
                abort_reason=close_reason,
            )
            return {**self._last_stop_result, "conductor": self.status()}
        return {"status": "already_stopped", "active_run": None, "conductor": self.status()}

    def is_running(self) -> bool:
        """
        Checks if the protocol is currently executing.

        Returns
        -------
        bool
            True if executing, False otherwise.
        """
        return self._task is not None and not self._task.done()

    async def wait_until_stopped(self) -> dict:
        """Wait for the current backend-owned Run without changing its authority."""

        task = self._task
        if task is not None:
            await asyncio.gather(task, return_exceptions=True)
        return self.status()

    def status(self) -> dict:
        """
        Returns the current status of the protocol conductor.

        Returns
        -------
        dict
            The current conductor status.
        """
        return dict(self._status)

    def _assert_pair_state_collection_eligible(self) -> None:
        """Item 3(b) (.1, "one door, real brake", CON)
        a pair-state guard at interval admission.

        The found Pause is bookkeeping only --
        it changes `PairStateMachine.state` and broadcasts, but nothing in
        this timed-interval loop ever looked at that state, so the
        conductor could reach the next interval after an operator Pause, or
        even after a failed Continue left the pair Stopped. This method is
        called immediately before each interval starts (`_run`'s own timed
        loop, above) and raises if the pair state machine is not in
        `RUN_COLLECTION` -- the only state the timed loop is ever entitled
        to keep advancing. A raise here is caught by `_run`'s own
        `except Exception` handler, which already performs the correct
        abort sequence (marker push, physical-SD close, `protocol_manager.
        stop(status="aborted"...)`) -- no new abort path is invented.

        This also gives (a)'s canonical readiness check real teeth: a
        Continue that passes readiness resumes into `RUN_COLLECTION`
        (`PairStateMachine.precheck_attempt`/`enter_run_collection`) before
        this loop can proceed again, and any state this method does not
        accept (`PAUSED`, `STOPPED`, `PRE_CHECK`, `POST_CHECK`,
        `IMMEDIATE_PAIR_RETRY`, `PAIR_COMPLETE`) halts the loop rather than
        silently continuing -- there is no cached "was ready once" evidence
        this check could be fooled by, since it re-reads live state on
        every interval, not a value captured at Run start.
        """

        pair_state_machine = getattr(self.protocol_manager, "pair_state_machine", None)
        if pair_state_machine is None:
            return
        if pair_state_machine.state is not PairState.RUN_COLLECTION:
            raise RuntimeError(
                "Pair state machine left Run collection (now "
                f"{pair_state_machine.state.value}) -- conductor refuses to "
                "start the next timed interval"
            )

    def mark_postflight_complete(self, stop_result: Optional[dict] = None) -> dict:
        """
        Marks the post-flight phase as complete and clears active state.

        Parameters
        ----------
        stop_result : dict | None, optional
            The result of stopping the active run, by default None.

        Returns
        -------
        dict
            The updated conductor status.
        """
        self._last_stop_result = stop_result
        # The Run's lifetime is the task's lifetime: when this is called from
        # inside the conductor task itself (_run / its `finally` cleanup), the
        # task handle must stay set so is_running/wait_until_stopped keep
        # covering the rest of cleanup. Called from outside the task (the
        # routes_board postflight path), there is no live task to protect.
        try:
            in_own_task = asyncio.current_task() is self._task
        except RuntimeError:
            in_own_task = False
        if in_own_task:
            self._ended_task = self._task
        else:
            self._task = None
        self._status = self._status_patch(
            phase="complete",
            current_block=None,
            active_run=None,
            last_completed_run=self._compact_completed_run(stop_result),
            last_event="post_impedance_complete",
            refresh_stabilization_active=False,
            adb_stabilization_active=False,
            operator_gate={"active": False},
        )
        return self.status()

    @staticmethod
    def _compact_completed_run(stop_result: Optional[dict]) -> Optional[dict]:
        """
        Simplifies the completed run payload.

        Parameters
        ----------
        stop_result : dict | None
            The raw stop result dictionary.

        Returns
        -------
        dict | None
            The simplified stop result payload.
        """
        if not isinstance(stop_result, dict):
            return None
        run_id = stop_result.get("run_id")
        if not run_id:
            return None
        compact = {
            "run_id": run_id,
            "hypothesis_name": stop_result.get("hypothesis_name"),
            "status": stop_result.get("status"),
            "started_at": stop_result.get("started_at"),
            "stopped_at": stop_result.get("stopped_at"),
            "abort_reason": stop_result.get("abort_reason"),
            "run_dir": stop_result.get("run_dir"),
        }
        timing_qc = stop_result.get("timing_qc")
        if isinstance(timing_qc, dict):
            compact["timing_qc"] = timing_qc
        sd_ingest = stop_result.get("sd_ingest")
        if isinstance(sd_ingest, dict):
            compact["sd_ingest"] = {
                key: sd_ingest.get(key)
                for key in ("status", "phase", "provenance", "reason")
                if sd_ingest.get(key) is not None
            }
        return compact

    async def _run(self, plan: ProtocolExecutionPlan) -> None:
        """
        The main execution coroutine that sequences events and commands.

        Parameters
        ----------
        plan : ProtocolExecutionPlan
            The plan being executed.
        """
        stop_marker_pushed = False
        physical_sd_close_attempted = False
        # The end-of-Run RUN_END now precedes the post-Run scan, so an abort
        # after it (a failed scan, a Stop during the scan) must not send a
        # second RUN_END.
        run_end_sent = False
        try:
            self._initialize_timing_qc(plan)
            self._refuse_unmanaged_boundaries(plan)
            # Before any headset command of this attempt: the Run slot's run_id
            # is shared by every attempt, so start a fresh command scope.
            self._begin_vr_command_scope(plan)
            self.protocol_manager.record_execution_plan(plan.to_dict())
            self.protocol_manager.record_manifest_event(
                "master_sequence_started",
                {
                    "schema": MASTER_SEQUENCE_SCHEMA,
                    "baseline_duration_s": _pe.MASTER_BASELINE_DURATION_S,
                    "hardware_settle_s": MASTER_HARDWARE_SETTLE_S,
                },
            )
            if self._phase7a1_enabled(plan):
                await self._transmit_semantic_marker(
                    "run_event",
                    plan.run_id,
                    "RUN_START",
                    **self._semantic_attempt_identity(plan),
                )
            self._push_protocol_marker("PROTOCOL_START", plan, {"status": "started"})

            await self._run_adb_step(
                "disable_screen_timeout_for_experiment",
                self.runtime.disable_screen_timeout_for_experiment,
            )
            # Put the headset to SLEEP for the pre-baseline AND the pre-flight
            # impedance, so the VR display (the EMI source) is fully off during the
            # room-noise capture; then wake it before immersive entry. Sleep/wake
            # is an operationally observed, provisional ADB behavior on the
            # development Quest 2 (no universal hardware claim is made).
            await self._force_vr_sleep_and_settle(plan, phase="pre")
            await self.runtime.send_vr_black(plan.run_id, reason="pre_baseline")
            await self._run_baseline_epoch(plan, phase="pre")
            await self._run_automatic_impedance(plan, phase="pre")
            # Pre-check has passed (the pre-flight
            # impedance call above raises on failure and never reaches this
            # line) -- record the pair state machine's Run-collection edge
            # so the stream-loss watchdog (EEGStreamService, app_runtime.py)
            # has a state to land its outcome. Push-mode:
            # PairStateMachine.enter_run_collection's docstring.
            pair_state_machine = getattr(self.protocol_manager, "pair_state_machine", None)
            if pair_state_machine is not None:
                # The audit found
                # this method reached Run collection off preflight
                # impedance alone, never consuming the canonical Continue
                # evaluator's full-readiness result. eeg.protocol_start_
                # service computes that evidence with the canonical
                # evaluator (evaluate_continue_readiness) and binds it onto
                # the plan for every Experiment-1 collection start (live
                # and synthetic alike -- see that module's
                # _require_full_readiness_before_collection), refusing
                # before the conductor is even started if it fails or (for
                # non-PIPELINE_TEST purposes) an Arm manifest is missing.
                # eeg.testing.synthetic_runtime computes the same evidence,
                # with synthetic-appropriate check callables, for the
                # single-Run and campaign harness (both route through
                # ``_execute_synthetic_acquisition``).
                #
                # The review
                # closed every EXPLICITLY FAILING evidence shape but left
                # one exemption -- evidence never attached at all
                # (``None``) was NOT refused here, so a caller that simply
                # omitted the field reached Run collection unchecked. That
                # exemption is now removed outright: every caller that
                # reaches this line must attach a **current**
                # (freshly computed, never cached across a Pause/Continue --
                # ``build_readiness_checks``/the synthetic check set are
                # always re-evaluated per attempt), **pair-bound**
                # (``pair_binding.run_id`` must equal this plan's own
                # ``run_id`` -- evidence computed for a different run can
                # never be replayed here) and **fingerprint-bound** (an
                # ``evidence_digest`` -- the canonical evaluator's own
                # content-addressed SHA-256 binding of every check plus the
                # pair binding, per
                # ``eeg.acquisition.continue_readiness.evaluate_continue_
                # readiness``'s own docstring -- proving this is that
                # evaluator's real output, not an arbitrary hand-built
                # dict) passing readiness result. There is no longer any
                # value of ``full_readiness_evidence`` -- ``None`` included
                # -- that is exempt from this check.
                #
                # a truthy
                # ``evidence_digest`` string alone proved nothing about the
                # dict's *contents* -- a foreign-run evidence dict with only
                # ``pair_binding.run_id`` relabeled to this plan's run_id
                # (mismatched digest), or a genuinely-failing per-check
                # record with only the top-level ``passed`` flag flipped to
                # ``True``, both reached this line unrefused. The guard now
                # (1) calls ``verify_evidence_digest`` to recompute the
                # digest over every field except ``evidence_digest`` itself
                # and confirm it matches the stored value -- proving this
                # dict really is ``evaluate_continue_readiness``'s own
                # output, not a hand-built or relabeled stand-in -- and
                # (2) requires every individual check in ``checks`` to have
                # actually passed, not merely the aggregate ``passed`` flag
                # (an empty ``checks`` list is not itself refused here --
                # ``evaluate_continue_readiness`` never produces one, since
                # ``overall_passed`` requires ``bool(rows)``; the digest
                # check above is what would catch a hand-built dict that
                # tried to exploit an empty list).
                #
                # (MINOR, same round) ``hypothesis_name`` is also now
                # compared against the plan's own -- both production
                # callers (``eeg.protocol_start_service`` and
                # ``eeg.testing.synthetic_runtime``) already bind it into
                # ``pair_binding``, so this is a small, contained addition.
                #
                # (rail)
                # "current" above used to mean only "not cached across a
                # Pause/Continue"; it did not mean "produced by THIS
                # admission call" -- a readiness result computed by an
                # *earlier* call, with the same pair (``run_id``/
                # ``hypothesis_name``) and the same ``config_fingerprint``,
                # still passed every check above (digest recomputes fine,
                # every per-check ``passed`` is genuinely ``True``, the
                # pair binding genuinely matches this plan) and so was
                # wrongly admitted -- the guard had no way to tell "the
                # same evidence, re-supplied later" apart from "genuinely
                # fresh evidence for this exact call". A clock-based
                # threshold was considered and rejected (previous
                # docstring: "staleness has no threshold this guard may
                # invent on its own, a QC-policy call, CLAUDE.md S5") --
                # replaces it with call-identity binding instead
                # which needs no clock and invents no QC threshold:
                # ``plan.admission_token`` is a value the SAME call that
                # produced ``full_readiness_evidence`` also set on the
                # plan, from the same local variable it folded into
                # ``pair_binding`` before computing the evidence digest
                # (``eeg.protocol_start_service.
                # _require_full_readiness_before_collection``,
                # ``eeg.testing.synthetic_runtime``). The guard requires
                # ``plan.admission_token`` to equal
                # ``pair_binding["admission_token"]`` inside the (already
                # digest-verified) evidence -- so a caller cannot forge a
                # match by hand-setting ``plan.admission_token`` to copy
                # whatever the replayed evidence happens to carry, because
                # the ONLY place ``plan.admission_token`` is legitimately
                # set is inside the same admission call, from the same
                # variable, never from reading the evidence dict back.
                # Each admission call mints a fresh, single-use token
                # (``secrets.token_hex``), so an earlier call's evidence
                # can never carry the current call's token: replay is
                # refused regardless of how genuinely it passed, and
                # regardless of how little time has passed since it was
                # computed. ``config_fingerprint`` remains caller-enforced
                # where a caller's ``pair_binding`` carries it (only the
                # synthetic caller's does; the live path's Arm-manifest
                # freeze binds fingerprint through a different mechanism)
                # -- unaffected by this change.
                readiness_evidence = plan.full_readiness_evidence
                evidence_pair_binding = (
                    readiness_evidence.get("pair_binding")
                    if isinstance(readiness_evidence, dict)
                    else None
                )
                readiness_checks = (
                    readiness_evidence.get("checks")
                    if isinstance(readiness_evidence, dict)
                    else None
                )
                plan_admission_token = plan.admission_token
                evidence_admission_token = (
                    evidence_pair_binding.get("admission_token")
                    if isinstance(evidence_pair_binding, dict)
                    else None
                )
                valid_evidence = (
                    isinstance(readiness_evidence, dict)
                    and readiness_evidence.get("passed") is True
                    and isinstance(readiness_checks, list)
                    and all(
                        isinstance(c, dict) and bool(c.get("passed"))
                        for c in readiness_checks
                    )
                    and isinstance(evidence_pair_binding, dict)
                    and evidence_pair_binding.get("run_id") == plan.run_id
                    and evidence_pair_binding.get("hypothesis_name") == plan.hypothesis_name
                    and verify_evidence_digest(readiness_evidence)
                    and isinstance(plan_admission_token, str)
                    and plan_admission_token != ""
                    and evidence_admission_token == plan_admission_token
                )
                if not valid_evidence:
                    raise RuntimeError(
                        "Full readiness evidence is missing, failing, not "
                        "digest-verified, not bound to this run/hypothesis, "
                        "or not bound to this same admission call's token -- "
                        "conductor refuses to enter Run collection"
                    )
                try:
                    pair_state_machine.enter_run_collection()
                except PairStateMachineError as exc:
                    logger.error(
                        "Pair state machine could not enter Run collection: %s", exc
                    )
            await self._force_vr_wake_and_settle(plan, phase="pre_immersive")

            # Ensure the headset is in immersive VR. If the operator already
            # launched WebXR from the VR flightdeck, the browser is already
            # immersive and this is just a verification probe. If not, the
            # verified DevTools entry opens the page and enters immersive
            # (``launch_and_enter_immersive``). if the headset cannot be
            # confirmed lit and in VR after the bounded retries, this raises
            # and aborts the Run before any condition is recorded.
            launch_url = self._resolve_webxr_launch_url()
            await self._ensure_immersive_and_settle(plan, launch_url=launch_url)
            # Mandatory session-start screengrab into the run records so the
            # operator can confirm the headset was showing the scene before
            # data collection began.
            await self._capture_session_start_screenshot(plan)

            # Step through each interval in the sequence, which includes both stimuli and stabilization
            conditions_completed = 0
            for interval in _timed_sequence_intervals(plan):
                self._assert_pair_state_collection_eligible()
                await self._run_timed_interval(plan, interval)
                if interval.interval_type == "stimulus_epoch":
                    conditions_completed += 1
                    self._status = self._status_patch(conditions_completed=conditions_completed)
            # The last guard has no following stabilization start to carry its
            # held events to disk; write them now, outside the timed sequence.
            self._flush_held_manifest_write()

            # The last retained epoch has no following boundary, so a managed
            # refresh run adds one final excluded post-epoch headset audit.
            if self._refresh_evidence_enabled(plan) and self._phase6b_current_revision is not None:
                final_audit = await self._post_epoch_refresh_audit(
                    self._phase6b_current_revision
                )
                self.protocol_manager.record_manifest_event("quest_refresh_final_post_epoch_audit", final_audit)
                self._phase6b_current_revision = None

            self._status = self._status_patch(
                timing_qc=self._timing_qc_summary(current_interval=None),
            )
            self._push_protocol_marker("STIMULUS_SEQUENCE_COMPLETE", plan, {"status": "stimulus_complete"})
            self._status = self._status_patch(
                phase="stimulus_sequence_complete",
                current_block=None,
                last_event="stimulus_sequence_complete",
                stimulus_complete=True,
            )
            await self._broadcast_status()

            # Post sequence mirrors the pre: SLEEP the headset, then the
            # post-baseline and post-flight impedance both run with the display
            # off, so operational baseline provenance and the impedance CSV's
            # first/last-30s windows are captured on display-off EEG.
            await self.runtime.send_vr_black(plan.run_id, reason="post_baseline")
            await self._force_vr_sleep_and_settle(plan, phase="post")
            await self._run_baseline_epoch(plan, phase="post")

            # End-of-Run order (Run 6) RUN_END frame, then the SD
            # close, THEN the post-Run boundary scan. The scan's register
            # verification may require configuration recovery, which withdraws
            # the physical marker authority; before this order that left the
            # RUN_END frame and the SD close (`j`) unsendable and the card file
            # recording after a complete stimulus. The data are now closed
            # before anything the scan does can withdraw that authority. The
            # SD file therefore ends after RUN_END and no longer contains the
            # post-Run scan; the live (wireless) stream keeps recording through
            # it, because the close always restores the stream here.
            if self._phase7a1_enabled(plan):
                semantic_end = await self._transmit_semantic_marker(
                    "run_event",
                    plan.run_id,
                    "RUN_END",
                    **self._semantic_attempt_identity(plan),
                )
                run_end_sent = True
                observation_boundary = semantic_end["wireless_observation_boundary"]
                await self.runtime.sleep(float(observation_boundary["timeout_s"]))
                flush_emulator = getattr(self.board_manager, "flush_emulator", None)
                if callable(flush_emulator):
                    flush_emulator()
                self.protocol_manager.record_manifest_event(
                    "semantic_run_end_observation_boundary",
                    {
                        "semantic_event_id": semantic_end["semantic_event_id"],
                        "status": "bounded_timeout_completed",
                        "timeout_s": observation_boundary["timeout_s"],
                        "sd_close_pending": True,
                    },
                )
                physical_sd_close_attempted = True
                # The close always puts the stream back (same connection): the
                # post-Run scan below needs it, and with more Runs to follow
                # the next Run starts from the state this one did. On the last
                # Run, _cleanup_master_sequence stops the stream afterwards.
                await self._close_physical_sd_for_run(plan, restore_stream=True)
            await self._run_automatic_impedance(plan, phase="post")
            self._push_protocol_marker("PROTOCOL_STOP", plan, {"status": "complete"})
            stop_marker_pushed = True
            self.protocol_manager.record_manifest_event(
                "master_sequence_complete",
                {"schema": MASTER_SEQUENCE_SCHEMA, "status": "complete"},
            )
            # P7b fix round (eeg) the Run's queued manifest writes are on
            # disk here; one that failed raises now, on this main path, so the
            # Run ends aborted through the handler below with that exception as
            # its reason, as when the write itself raised here before P7b.
            self._raise_background_manifest_write_failure()
            self._last_stop_result = self.protocol_manager.stop(board_manager=self.board_manager, status="ended")
            if self.gate_manager is not None:
                self.gate_manager.clear()
            self.mark_postflight_complete(self._last_stop_result)
            await self.runtime.broadcast_event(
                {
                    "type": "protocol_status",
                    "protocol": self.protocol_manager.status(),
                    "conductor": self.status(),
                    "operator_gate": {"active": False},
                }
            )
        except asyncio.CancelledError:
            # Safely abort if the task is explicitly cancelled by the operator.
            # (OBCI_58 defect B) every step before the physical SD close
            # writes to disk or pushes a marker and may itself fail (a full
            # disk); each is wrapped so that it can never skip the close.
            if not stop_marker_pushed:
                if self._phase7a1_enabled(plan) and not run_end_sent:
                    await self._emit_abort_run_end(plan)
                self._run_abort_step(
                    "protocol_stop_marker",
                    lambda: self._push_protocol_marker(
                        "PROTOCOL_STOP",
                        plan,
                        {"status": "aborted", "abort_reason": self._stop_reason},
                    ),
                )
                stop_marker_pushed = True
            self._status = self._status_patch(
                phase="aborted",
                current_block=None,
                abort_reason=self._stop_reason,
                last_event="cancelled",
                adb_stabilization_active=False,
            )
            if getattr(self.protocol_manager, "active_run", None) is not None:
                if self._phase7a1_enabled(plan) and not physical_sd_close_attempted:
                    physical_sd_close_attempted = True
                    try:
                        await self._close_physical_sd_for_run(plan, restore_stream=True)
                    except Exception as close_exc:
                        # follow-up (should-fix 1) the failed
                        # close is named in the abort reason, the same shape as the other
                        # exits, so the operator's pause says "power cycle" at once. The
                        # reason still starts with the stop's own reason (operator_stopped).
                        self._stop_reason = f"{self._stop_reason}; physical_sd_close_failed:{close_exc}"
                        self._status = self._status_patch(abort_reason=self._stop_reason)
                        self._record_event_best_effort(
                            "physical_main_sd_close_failed_on_abort",
                            {"error_type": type(close_exc).__name__, "message": str(close_exc)},
                        )
                self._last_stop_result = self.protocol_manager.stop(
                    board_manager=self.board_manager,
                    status="aborted",
                    abort_reason=self._stop_reason,
                )
            await self._announce_abort(plan, self._stop_reason, cancelled=True)
            raise
        except Exception as exc:
            # Handle unexpected runtime errors similarly
            reason = str(exc)
            # B3
            # an unexpected exception raised inside this coroutine never
            # goes through ProtocolConductor.stop (nobody called it -- the
            # task ends itself), so stop's own unconditional
            # boundary_contact.invalidate call is never reached on this
            # path. Without this, a Run that self-terminated on an
            # unexpected error could leave its pending scan offered to
            # the next Run's pre-phase as if nothing had gone wrong. This
            # mirrors stop's own fail-open invalidate call: a read failure
            # here is recorded on the manifest and the abort proceeds rather
            # than blocking on a corrupt/unreadable state file.
            # (OBCI_58 defect B) it also proceeds on ANY other failure
            # (its save is a disk write, an OSError on a full disk), and every
            # later step before the physical SD close is wrapped the same way,
            # so a disk write here can never skip the close.
            self._invalidate_boundary_contact_for_abort()
            if not stop_marker_pushed:
                if self._phase7a1_enabled(plan) and not run_end_sent:
                    await self._emit_abort_run_end(plan)
                self._run_abort_step(
                    "protocol_stop_marker",
                    lambda: self._push_protocol_marker(
                        "PROTOCOL_STOP", plan, {"status": "aborted", "abort_reason": reason}
                    ),
                )
                stop_marker_pushed = True
            self._status = self._status_patch(
                phase="aborted",
                current_block=None,
                abort_reason=reason,
                last_event="aborted",
                adb_stabilization_active=False,
            )
            if getattr(self.protocol_manager, "active_run", None) is not None:
                if self._phase7a1_enabled(plan) and not physical_sd_close_attempted:
                    physical_sd_close_attempted = True
                    try:
                        await self._close_physical_sd_for_run(plan, restore_stream=True)
                    except Exception as close_exc:
                        reason = f"{reason}; physical_sd_close_failed:{close_exc}"
                        self._record_event_best_effort(
                            "physical_main_sd_close_failed_on_abort",
                            {"error_type": type(close_exc).__name__, "message": str(close_exc)},
                        )
                self._last_stop_result = self.protocol_manager.stop(
                    board_manager=self.board_manager,
                    status="aborted",
                    abort_reason=reason,
                )
            await self._announce_abort(plan, reason, exc=exc)
        finally:
            # last line of defence. Any exit that reaches here with a
            # physical card still owed its close (an exception escaped a
            # handler above before the close, or the Run had no active_run
            # there) gets exactly one close attempt now, BEFORE the cleanup
            # that would otherwise keep the stream (more_runs_follow) and hand
            # off "awaiting_sd" without ever closing the file. Never a second
            # close: an attempted close (success or failure) is not repeated.
            deferred_cancel: Optional[BaseException] = None
            if (
                self._phase7a1_enabled(plan)
                and not physical_sd_close_attempted
                and not self._physical_close_attempted_for(plan)
                and self._physical_sd_close_owed()
            ):
                physical_sd_close_attempted = True
                if str((self._status or {}).get("phase") or "") != "aborted":
                    self._status = self._status_patch(
                        phase="aborted",
                        current_block=None,
                        abort_reason=self._stop_reason,
                        last_event="aborted",
                        adb_stabilization_active=False,
                    )
                try:
                    await self._close_physical_sd_for_run(plan, restore_stream=True)
                except asyncio.CancelledError as cancel_exc:
                    # Review: the board shields its close and only re-raises
                    # the cancel once the close sequence is over, so this is a
                    # cancellation requested during the close, not a failed
                    # close. It is kept aside until the cleanup below has run.
                    deferred_cancel = cancel_exc
                    self._record_event_best_effort(
                        "physical_main_sd_close_cancellation_requested",
                        {
                            "note": "cancellation requested during the physical SD close; "
                            "the board completes its shielded close before re-raising it",
                            "physical_close": dict(
                                getattr(self.board_manager, "physical_sd_session", {}) or {}
                            ),
                        },
                    )
                except Exception as close_exc:
                    logger.error(
                        "Protocol run %s: physical SD close on exit failed: %s: %s",
                        getattr(plan, "run_id", None),
                        type(close_exc).__name__,
                        close_exc,
                    )
                    self._record_event_best_effort(
                        "physical_main_sd_close_failed_on_exit",
                        {"error_type": type(close_exc).__name__, "message": str(close_exc)},
                    )
            try:
                await self._cleanup_master_sequence(plan)
            finally:
                # the orphan-Run watch stops here once its Run has
                # ended; a Run still active is left to the watch to end.
                watchdog = getattr(self, "orphan_watchdog", None)
                if watchdog is not None:
                    watchdog.conductor_exited(self, plan)
            if deferred_cancel is not None:
                raise deferred_cancel

    async def _close_physical_sd_for_run(
        self,
        plan: ProtocolExecutionPlan,
        *,
        restore_stream: bool,
    ) -> dict:
        """Record the physical close evidence before raw Run inventory freezes."""

        closer = getattr(self.runtime, "close_phase7a1_physical_sd", None)
        if not callable(closer):
            return {"status": "skipped", "reason": "runtime_has_no_physical_close_hook"}
        # Review: remembered per Run, so no later exit (a stop after a
        # failed protocol_manager.stop, say) sends this Run a second close.
        key = self._physical_close_key(plan)
        if key is not None:
            self._physical_close_attempted_keys.add(key)
        try:
            result = await closer(plan, restore_stream=restore_stream)
        except Exception as exc:
            physical_session = dict(
                getattr(self.board_manager, "physical_sd_session", {}) or {}
            )
            # recording the failure must not replace the close error.
            self._record_event_best_effort(
                "physical_main_sd_close",
                {
                    "status": "error",
                    "error_type": type(exc).__name__,
                    "message": str(exc),
                    "physical_close": physical_session,
                },
            )
            raise
        # the close has been sent and confirmed; a failure to RECORD it
        # (a full disk) is logged, never reported as a close failure.
        self._record_event_best_effort("physical_main_sd_close", result)
        return result

    def _record_event_best_effort(self, event_type: str, payload: dict) -> None:
        """Record a manifest event on an abort/close path; never raises.

        A failure to write (OSError on a full disk) is logged at ERROR, so it
        is loud, but it can never skip or mask the physical SD close.
        """

        try:
            # P7b fix round (eeg) written synchronously, so this site's own
            # failure is raised here and logged, as before, and is never kept as
            # a failure of the Run (a queued failure of an EARLIER write is not
            # taken here either: the Run keeps it and ends aborted).
            synchronous = getattr(self.protocol_manager, "synchronous_manifest_writes", None)
            if callable(synchronous):
                with synchronous():
                    self.protocol_manager.record_manifest_event(event_type, payload)
            else:
                self.protocol_manager.record_manifest_event(event_type, payload)
        except Exception as exc:
            logger.error(
                "Could not record manifest event %s: %s: %s",
                event_type,
                type(exc).__name__,
                exc,
            )

    def _raise_background_manifest_write_failure(self) -> None:
        """Raise the Run's failed queued manifest write, if any (P7b fix round, eeg)."""

        check = getattr(self.protocol_manager, "raise_background_manifest_write_failure", None)
        if callable(check):
            check()

    def _run_abort_step(self, step: str, action: Callable[[], object]) -> None:
        """Run one abort-exit step that precedes the physical SD close.

        Its failure is logged at ERROR and recorded best-effort; the abort then
        continues to the close.
        """

        try:
            action()
        except Exception as exc:
            logger.error(
                "Protocol abort step %s failed (%s: %s); continuing to the SD close",
                step,
                type(exc).__name__,
                exc,
            )
            self._record_event_best_effort(
                "abort_step_failed",
                {"step": step, "error_type": type(exc).__name__, "message": str(exc)},
            )

    def _invalidate_boundary_contact_for_abort(self) -> None:
        """invalidation on an abort exit; any failure is recorded, never raised.

        ``BoundaryContactStateError`` (a corrupt/unreadable state file) was the
        only failure caught; its save is a disk write, so an
        ``OSError`` (OBCI_58: ENOSPC) escaped and skipped the physical close.
        """

        try:
            boundary_contact.invalidate(self.protocol_manager.base_dir, reason="abort")
        except Exception as exc:
            if not isinstance(exc, boundary_contact.BoundaryContactStateError):
                logger.error(
                    "Boundary-contact invalidation failed on abort: %s: %s",
                    type(exc).__name__,
                    exc,
                )
            self._record_event_best_effort(
                "boundary_contact_invalidate_failed",
                {"reason": "abort", "error": str(exc), "error_type": type(exc).__name__},
            )

    async def _transmit_semantic_marker(self, method_name: str, /, *args, **kwargs) -> dict:
        """Send one semantic marker frame and record its evidence exactly once.

        A physical frame (about 1.6 s of 20 ms-spaced byte writes) runs on a
        worker thread so the event loop -- stream poll, live views, websockets
        -- keeps running; the whole frame is ONE worker call, so its bytes stay
        in order, and the transmitter holds the board's ``board_command_lock``
        and the stream claim for the whole frame. The emulated marker queue
        does not sleep and keeps running inline, unchanged.

        Cancellation never abandons a frame on the wire. If this await is
        cancelled (an operator Stop) while the frame is in flight, it waits for
        the frame to finish, records the frame's evidence and a
        ``semantic_marker_frame_completed_after_cancel`` event, and only then
        re-raises the cancellation -- so the abort path's RUN_END is sent, and
        its evidence recorded, after this frame, exactly as when the frame ran
        on the loop and the cancellation landed at the next await. A second
        cancellation stops the wait; the worker still finishes, its evidence is
        still recorded when it does, and ``board_command_lock`` still keeps the
        abort RUN_END from starting until the frame's last byte is written.
        After a second cancellation the wire order is still frame, then
        RUN_END, but the manifest may list the frame's evidence after
        RUN_END's; the per-byte host timestamps keep the true order.
        """

        method = getattr(self._semantic_transmitter, method_name)
        off_loop = getattr(self._semantic_transmitter, "uses_blocking_physical_transport", None)
        if not (callable(off_loop) and off_loop()):
            evidence = method(*args, **kwargs)
            self.protocol_manager.record_semantic_marker_evidence(evidence)
            return evidence
        worker = asyncio.ensure_future(asyncio.to_thread(method, *args, **kwargs))
        try:
            evidence = await asyncio.shield(worker)
        except asyncio.CancelledError:
            if worker.done():
                self._record_semantic_frame_finished_after_cancel(worker)
                raise
            # Registered before the wait below, so it runs before this task
            # resumes: the frame's evidence precedes the abort RUN_END's.
            worker.add_done_callback(self._record_semantic_frame_finished_after_cancel)
            try:
                await asyncio.shield(worker)
            except (asyncio.CancelledError, Exception):
                # A further cancel stops the wait; a frame failure is recorded
                # by the done-callback. Either way the original cancel goes on.
                pass
            raise
        self.protocol_manager.record_semantic_marker_evidence(evidence)
        return evidence

    def _record_semantic_frame_finished_after_cancel(self, worker: asyncio.Future) -> None:
        """Done-callback for a frame whose await was cancelled; never raises."""

        if worker.cancelled():
            return
        exc = worker.exception()
        if exc is not None:
            self._record_event_best_effort(
                "semantic_marker_frame_failed_after_cancel",
                {"error_type": type(exc).__name__, "message": str(exc)},
            )
            return
        evidence = worker.result()
        try:
            self.protocol_manager.record_semantic_marker_evidence(evidence)
        except Exception as record_exc:
            self._record_event_best_effort(
                "semantic_marker_evidence_record_failed",
                {"error_type": type(record_exc).__name__, "message": str(record_exc)},
            )
        self._record_event_best_effort(
            "semantic_marker_frame_completed_after_cancel",
            {
                "semantic_event_id": evidence.get("semantic_event_id"),
                "frame_type": evidence.get("frame_type"),
                "note": "the Run was cancelled while this frame was on the wire; "
                "the frame was completed, not cut short",
            },
        )

    async def _emit_abort_run_end(self, plan: ProtocolExecutionPlan) -> None:
        """Best-effort semantic RUN_END on an abort exit (before the SD close).

        A physical RUN_END is about 1.6 s of 20 ms-spaced byte writes (plus any remaining
        in-flight frame, which it waits for on the board's ``board_command_lock``). It used to be
        sent synchronously on the loop, holding the whole server for that time on every abort
        (live log 2026-11-22). It now goes through :meth:`_transmit_semantic_marker`: the frame is
        ONE worker-thread call, shielded, and its evidence is recorded on the loop afterwards.

        The await is a new cancellation point inside the ``CancelledError`` / generic-error
        handlers, so a further cancel landing in it is absorbed here: the frame has already been
        waited for and recorded by ``_transmit_semantic_marker`` before it re-raises, the handler
        is already aborting (the original cancel is re-raised at its end), and absorbing keeps the
        PROTOCOL_STOP marker and the physical SD close from being skipped, as when this step was
        synchronous and could not be interrupted. Never raises otherwise.
        """

        try:
            await self._transmit_semantic_marker(
                "run_event",
                plan.run_id,
                "RUN_END",
                **self._semantic_attempt_identity(plan),
            )
        except asyncio.CancelledError:
            pass
        except Exception as marker_exc:
            self._record_event_best_effort(
                "semantic_run_end_failed",
                {"error_type": type(marker_exc).__name__, "message": str(marker_exc)},
            )

    @staticmethod
    def _physical_close_key(plan) -> Optional[tuple]:
        """(run_id, attempt_key) of a plan; run_id alone is the shared slot id."""

        run_id = getattr(plan, "run_id", None)
        if run_id is None:
            return None
        attempt_key = (getattr(plan, "design", None) or {}).get("attempt_key")
        return (str(run_id), None if attempt_key is None else str(attempt_key))

    def _physical_close_attempted_for(self, plan) -> bool:
        """Whether this Run attempt's one physical SD close was already attempted."""

        key = self._physical_close_key(plan)
        return key is not None and key in self._physical_close_attempted_keys

    def _physical_sd_close_owed(self) -> bool:
        """Whether the board may still hold an open physical card file."""

        # Review: owed only while the file is (possibly) open -- not while
        # it is already closing or closed for restore.
        checker = getattr(self.board_manager, "physical_sd_close_owed", None)
        if callable(checker):
            try:
                return bool(checker())
            except Exception:
                return True
        return getattr(self.protocol_manager, "active_run", None) is not None

    async def _announce_abort(
        self,
        plan: ProtocolExecutionPlan,
        reason: str,
        *,
        cancelled: bool = False,
        exc: Optional[BaseException] = None,
    ) -> None:
        """
        Make a protocol abort loud and visible: log it (terminal + log file) and
        push it to the UI so a failed run never silently masquerades as a running
        one (previously the abort was recorded in the manifest but never broadcast,
        so the experiment page sat on "starting" until the operator hit stop).

        Never raises -- a broadcast/logging failure must not mask the abort.
        """
        run_id = getattr(plan, "run_id", None)
        if cancelled:
            logger.warning("Protocol run %s aborted by operator: %s", run_id, reason)
        else:
            logger.error("Protocol run %s ABORTED: %s", run_id, reason, exc_info=exc)
        for message in (
            {"type": "protocol_run_aborted", "run_id": run_id, "abort_reason": reason},
            {
                "type": "protocol_status",
                "protocol": self.protocol_manager.status(),
                "conductor": self.status(),
                "operator_gate": {"active": False},
            },
        ):
            try:
                await self.runtime.broadcast_event(message)
            except Exception as broadcast_exc:  # pragma: no cover - defensive
                logger.error("Failed to broadcast protocol abort (%s): %s",
                             message.get("type"), broadcast_exc)

    def _resolve_webxr_launch_url(self) -> Optional[str]:
        """Full WebXR URL the headset browser should show for the active run, or
        None, in which case the verified DevTools entry re-confirms the page
        already loaded on the headset (``enter_immersive_verified``).

        (operator) the headset
        ALWAYS opens the app at the fixed origin http://127.0.0.1:8000
        (``vr.quest_control.DEVTOOLS_FIXED_ORIGIN_PORT``) -- the Oculus
        Browser's WebXR permission is per-origin INCLUDING the port, so this
        URL never varies with whatever host port the app actually runs on
        (``EEG_PORT``). ``enter_immersive_verified`` reverse-tunnels that
        fixed headset-side port to the app's real host port and would
        rewrite a differently-hosted URL to this origin anyway, but this
        method builds it correctly from the start so what is logged/shown
        already matches what the headset will actually request. Never
        raises: a resolution failure degrades to that verified re-confirm of
        the loaded page, never an abort here.
        """
        try:
            run = getattr(self.protocol_manager, "active_run", None)
            if run is None:
                return None
            descriptor = self.protocol_manager._webxr_launch_config(run)
            relative = (descriptor or {}).get("launch_url")
            if not relative:
                return None
            return f"http://127.0.0.1:{DEVTOOLS_FIXED_ORIGIN_PORT}/{str(relative).lstrip('/')}"
        except Exception:
            return None

    async def _run_adb_step(self, event_type: str, command) -> dict:
        self._status = self._status_patch(phase=event_type, last_event=event_type)
        await self._broadcast_status()
        result = await command()
        self.protocol_manager.record_manifest_event(event_type, result)
        if result.get("status") != "ok":
            raise ProtocolExecutionError(result.get("message") or f"{event_type} failed")
        return result

    async def _force_vr_sleep_and_settle(self, plan: ProtocolExecutionPlan, *, phase: str) -> None:
        event_type = f"vr_sleep_{phase}"
        await self._run_adb_step(event_type, self.runtime.force_vr_sleep)
        await self._settle_hardware(event_type=f"{event_type}_settle")

    async def _force_vr_wake_and_settle(self, plan: ProtocolExecutionPlan, *, phase: str) -> None:
        event_type = f"vr_wake_{phase}"
        await self._run_adb_step(event_type, self.runtime.force_vr_wake)
        await self._settle_hardware(event_type=f"{event_type}_settle")

    async def _settle_hardware(self, *, event_type: str, duration_s: float = MASTER_HARDWARE_SETTLE_S) -> None:
        self._status = self._status_patch(
            phase=event_type,
            last_event=event_type,
            hardware_settle_s=duration_s,
        )
        await self._broadcast_status()
        started = asyncio.get_running_loop().time()
        await self.runtime.sleep(duration_s)
        actual = asyncio.get_running_loop().time() - started
        self.protocol_manager.record_manifest_event(
            event_type,
            {
                "planned_duration_s": duration_s,
                "actual_duration_s": round(actual, 6),
            },
        )

    async def _run_baseline_epoch(self, plan: ProtocolExecutionPlan, *, phase: str) -> dict:
        normalized_phase = str(phase or "").strip().lower()
        if normalized_phase not in {"pre", "post"}:
            raise ProtocolExecutionError(f"Unsupported baseline phase '{phase}'")

        start_marker = BASELINE_PRE_START if normalized_phase == "pre" else BASELINE_POST_START
        end_marker = BASELINE_PRE_END if normalized_phase == "pre" else BASELINE_POST_END
        # The plan's own design carries the resolved (real or drill-scaled)
        # baseline duration; fall back to the real-timing module constant for
        # plans built without going through build_execution_plan (e.g. tests
        # that construct ProtocolExecutionPlan directly with an empty design).
        baseline_duration_s = float(
            (plan.design or {}).get("master_baseline_duration_s") or _pe.MASTER_BASELINE_DURATION_S
        )
        self._status = self._status_patch(
            phase=f"baseline_{normalized_phase}_running",
            last_event=f"baseline_{normalized_phase}_start",
            current_block=None,
            baseline_phase=normalized_phase,
            baseline_duration_s=baseline_duration_s,
        )
        await self._broadcast_status()

        loop = asyncio.get_running_loop()
        start_lsl = self._push_exact_marker(start_marker)
        start_mono = loop.time()
        await self.runtime.sleep(baseline_duration_s)
        end_mono = loop.time()
        end_lsl = self._push_exact_marker(end_marker)
        actual_duration_s = max(0.0, end_mono - start_mono)
        baseline = self.protocol_manager.record_baseline_epoch(
            normalized_phase,
            start_marker=start_marker,
            end_marker=end_marker,
            start_lsl_timestamp=start_lsl,
            end_lsl_timestamp=end_lsl,
            planned_duration_s=baseline_duration_s,
            actual_duration_s=actual_duration_s,
            headset_state="dimmed",
        )
        self._status = self._status_patch(
            phase=f"baseline_{normalized_phase}_complete",
            last_event=f"baseline_{normalized_phase}_end",
            baseline_phase=normalized_phase,
            baseline_actual_duration_s=round(actual_duration_s, 6),
        )
        await self.runtime.broadcast_event(
            {
                "type": "baseline_complete",
                "phase": normalized_phase,
                "baseline": baseline,
                "protocol": self.protocol_manager.status(),
                "conductor": self.status(),
            }
        )
        return baseline

    async def _run_automatic_impedance(self, plan: ProtocolExecutionPlan, *, phase: str) -> dict:
        normalized_phase = str(phase or "").strip().lower()
        if normalized_phase not in {"pre", "post"}:
            raise ProtocolExecutionError(f"Unsupported impedance phase '{phase}'")

        self._status = self._status_patch(
            phase=f"{normalized_phase}_impedance_running",
            last_event=f"{normalized_phase}_impedance_started",
            current_block=None,
        )
        await self._broadcast_status()

        input_type = str((plan.design or {}).get("input_type") or "synthetic_fixture")
        scientific_purpose = str((plan.design or {}).get("scientific_purpose") or "").upper()
        connection = boundary_contact.connection_identity(plan)

        # (OF-06/J3, round brief) the unified 25-scan
        # boundary schedule is now the primary path for a Run's pre-flight
        # scan -- check for a still-applicable shared scan (the preceding
        # Run's post-scan) FIRST. Only when nothing is pending (Run 1's own
        # first scan, or sharing already ended -- pause/reconnect/gel/
        # failed/abort/retry, boundary_contact.invalidate) does this fall
        # through to the superseded Continue-resume cache below
        # then to a fresh hardware transaction.
        shared_scan = None
        if normalized_phase == "pre":
            try:
                shared_scan = boundary_contact.pending_shared_scan(
                    self.protocol_manager.base_dir, connection=connection
                )
            except boundary_contact.BoundaryContactStateError as exc:
                raise ProtocolExecutionError(_boundary_state_unreadable_message(exc)) from exc

        if normalized_phase == "pre":
            # OF-08/J2: a documented boundary-contact block from a prior
            # Run's failed post-role scan blocks every subsequent Run's
            # epoch retention -- checked BEFORE any measurement or reuse, and
            # independent of whether this Run's own fresh/reused pre-role
            # verdict would otherwise pass (the exact gap OF-08 names: a
            # post-only drift failure must still block even when "the next
            # absolute pre-check passes"). This automatic Run start never
            # clears it. D-158 (replacing OF-08/FR-01's separate passing scan):
            # the operator's one Resume supersedes the pair and clears it
            # (eeg.pair_recovery.resume_clears_contact_block), arming the
            # start-scan gate below; the old engine's measured-recovery route
            # (ProtocolRunManager.resolve_boundary_contact_block) remains.
            #
            # this check is
            # deliberately made BEFORE consume_pending_preflight_record
            # below, which "Always consumes (pops) any record present,
            # matched or not" (ProtocolRunManager.consume_pending_
            # preflight_record docstring) -- a blocked Run must not destroy
            # a valid resume record before raising; the resume
            # record is still there, unconsumed, once the operator resolves
            # the block and Run start is retried.
            try:
                block = boundary_contact.active_block(self.protocol_manager.base_dir)
            except boundary_contact.BoundaryContactStateError as exc:
                raise ProtocolExecutionError(_boundary_state_unreadable_message(exc)) from exc
            if post_scan_not_valid.is_not_valid_block(block):
                # an earlier Run's end-of-Run contact check was not
                # valid (a board fault); the pair is recorded again after the
                # board reset ("Repeat the pair"). No re-gel text: no channel failed.
                raise ProtocolExecutionError(
                    "Boundary contact block after Run "
                    f"{block.get('blocked_after_run_id')}: "
                    f"{post_scan_not_valid.block_text(block)} No epoch of this Run "
                    "may be retained until then."
                )
            if block is not None:
                raise ProtocolExecutionError(
                    "Boundary contact scan blocked after Run "
                    f"{block.get('blocked_after_run_id')}: "
                    f"{boundary_contact.failed_electrodes_text(block)}. No epoch of this Run "
                    f"may be retained until then. {boundary_contact.CONTACT_REMEDY_TEXT}."
                )

        # D-158 one Resume (C2/C3): after the Resume that cleared a contact block
        # the start-scan gate is armed. This Run's start scan is then always a
        # fresh hardware transaction: no shared boundary scan and no cached
        # Continue record is reused, and the outcome (pass, fail or not valid)
        # is recorded against the gate. Only a passing scan disarms it.
        resume_gate = None
        gate_scan_started_at = None
        if normalized_phase == "pre":
            try:
                resume_gate = boundary_contact.resume_gate_pending(self.protocol_manager.base_dir)
            except boundary_contact.BoundaryContactStateError as exc:
                raise ProtocolExecutionError(_boundary_state_unreadable_message(exc)) from exc
            if resume_gate is not None:
                if shared_scan is not None:
                    boundary_contact.invalidate(
                        self.protocol_manager.base_dir, reason="gel_electrode_change"
                    )
                    shared_scan = None
                discard = getattr(self.protocol_manager, "discard_pending_preflight_record", None)
                if callable(discard):
                    discard(reason=boundary_contact.RESUME_START_SCAN_GATE)
                gate_scan_started_at = time.time()

        cached_record = None
        if normalized_phase == "pre" and shared_scan is None and resume_gate is None:
            # SUPERSEDED by the unified schedule above for the campaign/
            # live collection flow (OF-06/J3) this narrower
            # Continue-resume cache is preserved, not deleted, because
            # eeg/routes_pair_state.py's resume check still populates it and
            # other callers may still depend on the record existing here --
            # but it is only consulted once the shared-boundary-scan
            # path above has nothing pending.
            #
            # 1 (18:40 Dublin) "the resume check produces the same
            # signed readiness record a fresh start produces, and start
            # consumes it. No shortcuts around the record rules." A passed
            # Continue resume check (eeg/routes_pair_
            # state.py) caches its raw measured summary via
            # ProtocolRunManager.cache_resume_preflight_record -- if one is
            # waiting here for this exact pair (hypothesis + input_type +
            # scientific_purpose), it is consumed instead of running a
            # second, unretried hardware transaction. The acceptance
            # decision and the persisted/signed record below are otherwise
            # identical either way -- record_impedance_baseline still
            # runs, on the resume-measured summary in place of a fresh one.
            cached_record = self.protocol_manager.consume_pending_preflight_record(
                hypothesis_name=plan.hypothesis_name,
                input_type=input_type,
                scientific_purpose=scientific_purpose,
            )

        if shared_scan is not None:
            summary = shared_scan["summary"]
            pre_role_verdict = self.protocol_manager.evaluate_impedance_acceptance(
                "pre",
                summary,
                input_type=input_type,
                scientific_purpose=scientific_purpose,
            )
            boundary_contact.consume_as_pre_scan(
                self.protocol_manager.base_dir,
                run_id=plan.run_id,
                connection=connection,
                pre_role_verdict=pre_role_verdict,
            )
            notes = (
                "Pre-flight contact reused as the D-47 shared boundary scan "
                f"(post-role recorded by Run {shared_scan['produced_by_run_id']}); "
                "no second hardware transaction (OF-06)."
            )
        elif cached_record is not None:
            summary = cached_record["summary"]
            notes = (
                "Pre-flight impedance consumed from the already-passed D-16 v3 "
                "Continue resume check (human researcher's ruling, GitHub issue "
                "#2, 2026-09-09 18:40 Dublin, D-16 v3 S5.1 item 3) -- no second "
                "hardware transaction and no second, unretried check."
            )
        elif normalized_phase == "pre":
            try:
                summary = await self.runtime.run_preflight_impedance(plan.run_id, plan.hypothesis_name)
            except StreamLostError as exc:
                # Link already dead before the scan: name the phase so the
                # attempts table classifies it; the message carries the
                # battery/radio hint. Diagnosis only; still aborts as before.
                if resume_gate is not None:
                    boundary_contact.record_resume_gate_scan(
                        self.protocol_manager.base_dir, run_id=plan.run_id, passed=False,
                        reason=f"scan could not run: {exc}", scan_started_at=gate_scan_started_at,
                    )
                raise ProtocolExecutionError(f"Pre-flight impedance could not run: {exc}") from exc
            notes = "Automatic pre-flight baseline after headset-sleep room-noise capture."
            if resume_gate is not None:
                notes = (
                    "Fresh pre-flight contact scan: the start-scan gate after the Resume "
                    "that cleared the contact block after Run "
                    f"{resume_gate.get('blocked_after_run_id')}; no shared or "
                    "cached scan was used."
                )
        else:
            try:
                summary = await self.runtime.run_postflight_impedance(plan.run_id, plan.hypothesis_name)
            except StreamLostError as exc:
                raise ProtocolExecutionError(f"Post-flight impedance could not run: {exc}") from exc
            notes = "Automatic post-flight baseline after timed H1 stimulus collection."

        baseline = self.protocol_manager.record_impedance_baseline(
            normalized_phase,
            summary,
            operator_notes=notes,
        )
        # read the canonical acceptance decision
        # record_impedance_baseline (-> evaluate_impedance_acceptance)
        # already made, rather than re-deriving it here -- one acceptance
        # decision, not two that can drift. The one deliberate exception is
        # human_or_other, which this conductor gate has always excluded
        # unconditionally for a fresh start; evaluate_impedance_acceptance
        # only excludes it when scientific_purpose == MAIN_EXPERIMENT
        # a pre-existing divergence this change does not resolve -- Main is
        # unauthorised in any case (CLAUDE.md Sec 2 rule 4), and unifying it
        # would change what a fresh start's decision is for this input type,
        # not just where it is made. Flagged for attention, not
        # fixed here.
        #
        #  second (MINOR) this unconditional
        # override applies to the PRE gate only, below. The POST role (see
        # the "post" branch further down) reads
        # evaluate_boundary_post_role_acceptance instead of this
        # exclusion_reasons value, and that method's own plain-acceptance
        # fallback for a non-phantom input type only excludes
        # human_or_other when scientific_purpose == "MAIN_EXPERIMENT"
        #  so this override no longer reaches the post-role block.
        # This has no live consequence: the pre-phase raise just below
        # already stops any non-bypassed human_or_other Run before a post
        # role is ever judged, and under PIPELINE_TEST the post-role block
        # is bypassed in any case. Named here so the narrowing is not
        # silent, not because it needs fixing.
        if input_type == "human_or_other":
            exclusion_reasons = [
                "Human or other input is unsupported for formal Experiment 1 collection"
            ]
        else:
            exclusion_reasons = list(baseline.get("exclusion_reasons") or [])
        pipeline_bypass = scientific_purpose == "PIPELINE_TEST"
        if exclusion_reasons and pipeline_bypass:
            self.protocol_manager.record_manifest_event(
                "purpose_qc_bypass",
                {
                    "schema_version": "purpose_bypass_record.v1",
                    "scientific_purpose": "PIPELINE_TEST",
                    "gate_id": "rail_and_impedance",
                    "bypassed": True,
                    "reason": "Pipeline-test policy bypasses rail and impedance abort gates only.",
                    "observed_exclusion_reasons": list(exclusion_reasons),
                    "scientific_validity": False,
                    "required_report_marking": "pipeline_test_non_scientific_v1",
                },
            )
        # Diagnosis only: when the scan itself saw the board
        # stop answering, say so next to the channel results. Never read by an
        # acceptance rule; the pass/fail decision above is already made.
        board_stopped_hint = (
            str((summary or {}).get("board_stopped_hint") or "")
            if (summary or {}).get("board_stopped") else ""
        )
        if resume_gate is not None:
            # D-158 C3: the gate scan passes only if the existing pre-run policy
            # passed it AND it is a valid measurement (a scan taken while the
            # board needed configuration recovery is not a pass, P:115). Either
            # failure aborts here, before any condition; the gate stays armed.
            gate_not_valid = _post_scan_not_valid_reason(summary)
            gate_failures = list(exclusion_reasons) + (
                [f"scan not valid: {gate_not_valid}"] if gate_not_valid else []
            )
            boundary_contact.record_resume_gate_scan(
                self.protocol_manager.base_dir,
                run_id=plan.run_id,
                passed=not gate_failures,
                reason="; ".join(gate_failures) or None,
                scan_started_at=gate_scan_started_at,
            )
            if gate_not_valid and not exclusion_reasons:
                raise ProtocolExecutionError(
                    "Pre-flight contact scan was not valid "
                    f"({gate_not_valid}): the start scan after the Resume that "
                    "cleared the contact block did not pass; no condition was run."
                )
        if normalized_phase == "pre" and exclusion_reasons and not pipeline_bypass:
            raise ProtocolExecutionError(
                "Pre-flight impedance failed the declared input-specific policy: "
                + "; ".join(exclusion_reasons)
                + (f"; {board_stopped_hint}" if board_stopped_hint else "")
            )

        boundary_verdict = None
        if normalized_phase == "post":
            # (OF-06/OF-08, J2/J3) this post-scan becomes the shared
            # boundary scan the next Run's pre-phase may reuse -- but ONLY
            # when it passed its own post-role policy. A known post-role
            # failure (OF-08: "known post-contact failure is not the same as
            # pending SD QC" -- this check does not read or wait on SD state
            # at all, so a pending SD import never blocks it) instead ends
            # sharing outright and records a durable block naming the failed
            # channels, the rule, and the required next action; the block is
            # checked, and raised on, at the very top of the NEXT Run's own
            # pre-phase above -- never here, since this Run's already-
            # collected epochs are not retroactively affected (OF-08: "no
            # next retained epoch", not "no this-Run retained epoch").
            #
            #    (BLOCKER) the post
            # role is judged by its OWN rule, not by ``exclusion_reasons``
            # above (the plain per-scan ``evaluate_impedance_acceptance``
            # decision, which has no post/pre drift-ratio term at all).
            # ``evaluate_boundary_post_role_acceptance`` routes a
            # ``watermelon_phantom`` post role through the already-approved
            # ``evaluate_contact_record`` (ratio included); every other
            # input type falls back to the same plain acceptance this used
            # to use unconditionally, unchanged.
            #
            # Run 6: a scan whose board required configuration
            # recovery (register verification failed, e.g. a CONFIG2 readback
            # mismatch) is not a contact measurement -- its channel values were
            # read on a board whose configuration is unknown. It is not judged
            # by the post-role rule at all (no channel failure), it is not
            # shared forward, and it records the pair-repeat block of its own
            # kind (a board fault; see below). No
            # threshold, ratio or acceptance rule is changed; a VALID scan
            # falls through to the unchanged post-role judgement below.
            scan_not_valid_reason = _post_scan_not_valid_reason(summary)
            if scan_not_valid_reason is not None:
                boundary_contact.invalidate(
                    self.protocol_manager.base_dir, reason="scan_not_valid"
                )
                boundary_verdict = POST_SCAN_NOT_VALID_VERDICT
                self.protocol_manager.record_manifest_event(
                    "boundary_contact_scan_not_valid",
                    {
                        "run_id": plan.run_id,
                        "verdict": POST_SCAN_NOT_VALID_VERDICT,
                        "failed_channels": [],
                        "reason": scan_not_valid_reason,
                        "recovery_required": bool((summary or {}).get("recovery_required")),
                        "recovery_reason": (summary or {}).get("recovery_reason"),
                        "register_verification": (summary or {}).get("register_verification"),
                        "shared_forward": False,
                    },
                )
                # The: no
                # re-check. A not-valid end-of-Run contact check is a board fault:
                # the ordinary pair-repeat block, marked with its kind, with the
                # same identity as a valid post-role failure. The operator resets
                # the board and presses "Repeat the pair"; the pair is recorded
                # again from its odd Run.
                post_scan_not_valid.record_not_valid_block(
                    self.protocol_manager.base_dir,
                    run_id=plan.run_id,
                    reason=scan_not_valid_reason,
                    reversal_pair=boundary_contact.reversal_pair_context(plan),
                    attempt_id=self._closing_attempt_id(plan),
                    pair_generation=self._closing_pair_generation(),
                    scientific_purpose=connection.get("scientific_purpose") or None,
                    campaign_id=getattr(self.protocol_manager, "campaign_id", None),
                    record_event=self.protocol_manager.record_manifest_event,
                )
                post_role_verdict = None
            else:
                pre_baseline = self.protocol_manager.get_impedance_baseline("pre")
                post_role_verdict = self.protocol_manager.evaluate_boundary_post_role_acceptance(
                    post_summary=summary,
                    pre_summary=(pre_baseline or {}).get("summary"),
                    input_type=input_type,
                )
            if post_role_verdict is not None:
                # Scan not valid (invalidated and recorded above) is not judged
                # by the post-role rule: no channel-failure block, no pipeline-test
                # bypass record and no record_post_scan (not shared forward).
                # A valid scan: unchanged (moved into post_scan_not_valid).
                post_scan_not_valid.record_post_role_outcome(
                    self.protocol_manager.base_dir,
                    post_role_verdict=post_role_verdict,
                    pipeline_bypass=pipeline_bypass,
                    summary=summary,
                    baseline=baseline,
                    run_id=plan.run_id,
                    connection=connection,
                    reversal_pair=boundary_contact.reversal_pair_context(plan),
                    attempt_id=self._closing_attempt_id(plan),
                    pair_generation=self._closing_pair_generation(),
                    campaign_id=getattr(self.protocol_manager, "campaign_id", None),
                    board_stopped_hint=board_stopped_hint,
                    record_event=self.protocol_manager.record_manifest_event,
                )

        operator_gate = {"active": False}
        if self.gate_manager is not None and self.gate_manager.status().get("active"):
            operator_gate = self.gate_manager.record_impedance_result(summary, phase=normalized_phase)
            self.gate_manager.clear()
            operator_gate = {"active": False}

        self._status = self._status_patch(
            phase=f"{normalized_phase}_impedance_complete",
            last_event=f"{normalized_phase}_impedance_complete",
        )
        await self.runtime.broadcast_event(
            {
                "type": "impedance_complete",
                "phase": normalized_phase,
                "automatic": True,
                "summary": summary,
                "baseline": baseline,
                "boundary_verdict": boundary_verdict,
                "operator_gate": operator_gate,
                "protocol": self.protocol_manager.status(),
                "conductor": self.status(),
            }
        )
        return baseline

    async def _ensure_immersive_and_settle(
        self,
        plan: ProtocolExecutionPlan,
        *,
        launch_url: Optional[str] = None,
    ) -> None:
        """
        Check if the headset is already showing a uniform immersive scene. If
        so, skip the immersive entry (the operator already launched WebXR from
        the VR flightdeck). If not, fall back to the full deterministic entry
        with screengrab-verified retry.
        """
        logger.info("Immersive entry: checking if headset is already immersive...")
        probe = await self._probe_immersive_state(plan, attempt=0)
        # A uniform scene alone is NOT enough to skip entry: the headset may be
        # showing a DIFFERENT session's page (e.g. a sandbox page the operator
        # launched from the flightdeck), which will silently ignore this run's
        # conditions and time out the VR ACK. Only skip when a page is actually
        # listening on this run's session (or the VR emulator will ACK).
        ack_source_ready = await self.runtime.vr_ack_source_ready(plan.run_id)
        if probe.get("confirmed") and ack_source_ready:
            logger.info("Immersive entry: already immersive on this run's session (reason=%s) — skipping entry",
                        probe.get("reason"))
            self.protocol_manager.record_manifest_event("immersive_already_confirmed", {
                "confirmed": True,
                "reason": probe.get("reason"),
                "mean_rgb": probe.get("mean_rgb"),
                "std_rgb": probe.get("std_rgb"),
            })
            await self.runtime.broadcast_event({
                "type": "immersive_entry_result",
                "run_id": plan.run_id,
                "confirmed": True,
                "confirmed_on_attempt": 0,
                "attempts": 0,
                "attempt_results": [{
                    "attempt": 0,
                    "confirmed": True,
                    "reason": probe.get("reason"),
                    "mean_rgb": probe.get("mean_rgb"),
                    "std_rgb": probe.get("std_rgb"),
                }],
            })
            self._status = self._status_patch(
                phase="enter_immersive_confirmed",
                last_event="immersive_already_confirmed",
                immersive_confirmed=True,
                immersive_confirmed_on_attempt=0,
                immersive_attempts=0,
            )
            await self._broadcast_status()
            return

        if probe.get("confirmed") and not ack_source_ready:
            logger.warning(
                "Immersive entry: headset shows a uniform scene but NO VR client is registered "
                "for run %s — the visible page is a different session (e.g. a sandbox page from "
                "the flightdeck) and would never ACK this run. Launching the protocol page.",
                plan.run_id,
            )
        logger.info("Immersive entry: not immersive on this run's session (reason=%s) — proceeding to deterministic entry",
                    probe.get("reason"))
        await self.runtime.broadcast_event({
            "type": "immersive_entry_probe",
            "run_id": plan.run_id,
            "attempt": 0,
            "confirmed": False,
            "reason": probe.get("reason"),
            "mean_rgb": probe.get("mean_rgb"),
            "std_rgb": probe.get("std_rgb"),
        })
        await self._enter_immersive_and_settle(plan, launch_url=launch_url)

    async def _enter_immersive_and_settle(
        self,
        plan: ProtocolExecutionPlan,
        *,
        launch_url: Optional[str] = None,
    ) -> None:
        """
        Immersive-VR entry with verified, bounded retry (an unconfirmed entry aborts the Run).

        Runs the verified DevTools immersive entry up to
        ``MASTER_IMMERSIVE_MAX_ATTEMPTS`` times (through
        ``runtime.enter_immersive_for_experiment``). When ``launch_url`` is
        provided, ``launch_and_enter_immersive`` opens that URL in a fresh
        Oculus Browser on the first attempt and again after any attempt that
        never opened the page (``relaunch_next``), otherwise it re-enters on
        the already-loaded page, and enters immersive through DevTools; when
        ``launch_url`` is None, ``enter_immersive_verified``
        re-confirms the page already loaded on the headset. Either way success
        needs the page itself to report a started WebXR session. After each attempt a
        transient probe screengrab is analysed for uniform content (immersive
        scene) versus non-uniform content (browser UI still visible). The loop
        records uniform content as extra evidence only; it does not decide.

        An entry still unconfirmed after every attempt aborts the Run with
        ``immersive_entry_unconfirmed`` before any condition is recorded (the
        operator is also notified via the ``immersive_entry_result``
        WebSocket broadcast first).
        """
        event_type = "enter_immersive"
        logger.info("Immersive entry: starting (max_attempts=%d, launch_url=%s)",
                     MASTER_IMMERSIVE_MAX_ATTEMPTS,
                     launch_url[:80] if launch_url else "None (verified re-confirm of loaded page)")
        self._status = self._status_patch(
            phase=event_type,
            last_event=event_type,
            immersive_settle_s=_pe.MASTER_IMMERSIVE_SETTLE_S,
            immersive_max_attempts=MASTER_IMMERSIVE_MAX_ATTEMPTS,
        )
        await self._broadcast_status()

        confirmed = False
        confirmed_on_attempt = 0
        attempt_results: list[dict] = []
        # Launch the page on the first attempt, and again on any attempt that
        # follows one which never opened it (display not on, DevTools forward
        # failed, ...). Otherwise a retry would re-tap a stale tab left over
        # from an earlier Run.
        relaunch_next = True

        for attempt in range(1, MASTER_IMMERSIVE_MAX_ATTEMPTS + 1):
            relaunch = relaunch_next
            logger.info("Immersive entry: attempt %d/%d (relaunch=%s)",
                         attempt, MASTER_IMMERSIVE_MAX_ATTEMPTS, relaunch)
            self._status = self._status_patch(
                phase=f"{event_type}_attempt_{attempt}",
                last_event=f"{event_type}_attempt_{attempt}",
                immersive_attempt=attempt,
            )
            await self._broadcast_status()

            try:
                # Launch the URL on the first attempt and after any attempt that
                # never opened it; other retries re-enter on the already-loaded
                # page through DevTools (a reload can drop VR foreground).
                result = await self.runtime.enter_immersive_for_experiment(
                    launch_url=launch_url,
                    relaunch=relaunch,
                    attempt=attempt,
                )
            except Exception as exc:
                logger.error("Immersive entry: attempt %d raised: %s", attempt, exc, exc_info=True)
                result = {"status": "error", "message": str(exc)}
            logger.info("Immersive entry: attempt %d ADB result: status=%s",
                         attempt, result.get("status"))
            relaunch_next = not immersive_entry_opened_page(result)
            self.protocol_manager.record_manifest_event(
                f"{event_type}_attempt_{attempt}",
                _strip_content(result),
            )

            # Broadcast per-attempt progress so the dashboard can show it live.
            await self.runtime.broadcast_event({
                "type": "immersive_entry_attempt",
                "run_id": plan.run_id,
                "attempt": attempt,
                "max_attempts": MASTER_IMMERSIVE_MAX_ATTEMPTS,
                "adb_status": result.get("status"),
                "steps": result.get("steps", []),
            })

            await self._settle_hardware(
                event_type=f"{event_type}_probe_settle_{attempt}",
                duration_s=_pe.MASTER_IMMERSIVE_PROBE_SETTLE_S,
            )

            probe = await self._probe_immersive_state(plan, attempt=attempt)
            #  (MAJOR) the screengrab probe is kept
            # only as EXTRA evidence in the manifest/broadcast -- it can
            # false-confirm on a transient BLACK (loading) frame, which looks
            # perfectly uniform, and it cannot tell a sent tap apart from an
            # actually-started WebXR session. `result["status"]=="ok"` AND
            # `result["stage"]=="verified"` (from `enter_immersive_verified`
            # / `launch_and_enter_immersive`, `vr/quest_control.py`) is the
            # ONLY thing that
            # confirms an attempt now -- that already means the VR PAGE
            # ITSELF reported a started WebXR session with a positive
            # refresh rate, which is strictly stronger evidence than a
            # uniform-color screengrab.
            probe_confirmed = bool(probe.get("confirmed"))
            reason = probe.get("reason")
            adb_confirmed = immersive_entry_confirmed(result)
            confirmed_this_attempt = adb_confirmed
            if not adb_confirmed and reason is None:
                reason = result.get("stage") or result.get("message") or "immersive_entry_not_verified"
            logger.info(
                "Immersive entry: attempt %d ADB-verified=%s (stage=%s) probe(extra evidence only): "
                "confirmed=%s reason=%s mean_rgb=%s std_rgb=%s",
                attempt, adb_confirmed, result.get("stage"), probe_confirmed, probe.get("reason"),
                probe.get("mean_rgb"), probe.get("std_rgb"),
            )
            attempt_results.append({
                "attempt": attempt,
                "tap_status": result.get("status"),
                "stage": result.get("stage"),
                "message": result.get("message"),
                "confirmed": confirmed_this_attempt,
                "reason": reason,
                "probe_confirmed": probe_confirmed,
                "mean_rgb": probe.get("mean_rgb"),
                "std_rgb": probe.get("std_rgb"),
            })

            # Broadcast per-attempt probe result so the dashboard can show it live.
            await self.runtime.broadcast_event({
                "type": "immersive_entry_probe",
                "run_id": plan.run_id,
                "attempt": attempt,
                "confirmed": confirmed_this_attempt,
                "reason": reason,
                "probe_confirmed": probe_confirmed,
                "mean_rgb": probe.get("mean_rgb"),
                "std_rgb": probe.get("std_rgb"),
            })

            if confirmed_this_attempt:
                confirmed = True
                confirmed_on_attempt = attempt
                logger.info("Immersive entry: CONFIRMED on attempt %d", attempt)
                break
            else:
                logger.warning("Immersive entry: attempt %d NOT confirmed (%s) — will retry",
                               attempt, reason)

        summary = {
            "attempts": len(attempt_results),
            "confirmed": confirmed,
            "confirmed_on_attempt": confirmed_on_attempt if confirmed else None,
            "attempt_results": attempt_results,
        }
        self.protocol_manager.record_manifest_event(event_type, summary)
        if confirmed:
            logger.info("Immersive entry: CONFIRMED on attempt %d/%d", confirmed_on_attempt, len(attempt_results))
        else:
            logger.warning("Immersive entry: UNCONFIRMED after %d attempts — aborting the Run before "
                           "any condition is recorded", len(attempt_results))

        # Final render settle after confirmation. An unconfirmed entry fails
        # closed (below), so it does not wait for a scene that is not there.
        if confirmed:
            await self._settle_hardware(
                event_type=f"{event_type}_settle",
                duration_s=_pe.MASTER_IMMERSIVE_FINAL_SETTLE_S,
            )

        self._status = self._status_patch(
            phase=f"{event_type}_{'confirmed' if confirmed else 'unconfirmed'}",
            last_event=f"immersive_{'confirmed' if confirmed else 'unconfirmed'}",
            immersive_confirmed=confirmed,
            immersive_confirmed_on_attempt=confirmed_on_attempt if confirmed else None,
            immersive_attempts=len(attempt_results),
        )
        await self._broadcast_status()

        await self.runtime.broadcast_event({
            "type": "immersive_entry_result",
            "run_id": plan.run_id,
            "confirmed": confirmed,
            "confirmed_on_attempt": confirmed_on_attempt if confirmed else None,
            "attempts": len(attempt_results),
            "attempt_results": attempt_results,
        })

        if not confirmed:
            # a Run does not start without a confirmed headset. Stop
            # before the session-start grab and any condition, with a named
            # reason that says what was checked and what was seen.
            seen = "; ".join(
                f"attempt {r['attempt']}: {r.get('stage') or r.get('reason') or 'unknown'}"
                + (f" ({r['message']})" if r.get("message") else "")
                for r in attempt_results
            ) or "no attempt ran"
            raise ProtocolExecutionError(
                "immersive_entry_unconfirmed: the headset could not be confirmed lit and in VR after "
                f"{len(attempt_results)} attempts. Checked: the physical panel is on, the VR session is "
                "active and reporting a frame rate, and this Run's page reported in. "
                f"Seen: {seen}. The Run was stopped before any condition was recorded; this Run "
                "attempt's pre-baseline and pre-flight contact check are kept with the aborted attempt."
            )

    async def _probe_immersive_state(self, plan: ProtocolExecutionPlan, *, attempt: int) -> dict:
        """
        Capture a transient probe screengrab and check for immersive confirmation.

        The probe PNG is not saved to disk; only the detection result is
        recorded in the manifest. Returns the dict from
        ``detect_immersive_confirmed`` (with ``confirmed``, ``reason``,
        ``mean_rgb``, ``std_rgb``).
        """
        try:
            result = await self.runtime.capture_screenshot()
        except Exception as exc:
            result = {"status": "error", "message": str(exc)}
        stripped = _strip_content(result)
        if result.get("status") != "ok" or not result.get("content"):
            detection: dict = {
                "confirmed": False,
                "reason": "capture_failed",
                "attempt": attempt,
                "screencap": stripped,
            }
        else:
            # The PNG decode runs on a worker thread so the event loop keeps serving the
            # Run (markers, stream, dashboard) while it is busy.
            detection = await asyncio.to_thread(detect_immersive_confirmed, result["content"])
            detection["attempt"] = attempt
            detection["screencap"] = stripped
        self.protocol_manager.record_manifest_event(
            f"immersive_probe_{attempt}",
            detection,
        )
        return detection

    async def _capture_session_start_screenshot(self, plan: ProtocolExecutionPlan) -> None:
        """Capture the mandatory post-immersive session-start screengrab."""
        await self._capture_screenshot(
            plan,
            sequence_index=None,
            label="session_start",
            condition=None,
            visual_state="WHITE",
            refresh_rate_hz=None,
            event_type="session_start_screenshot",
        )

    async def _capture_epoch_screenshot(self, plan: ProtocolExecutionPlan, block, *, refresh_context: Optional[dict] = None) -> Optional[dict]:
        """Capture the upcoming epoch screengrab during an excluded interval."""
        return await self._capture_screenshot(
            plan,
            sequence_index=block.index,
            label=f"epoch_{int(block.index):03d}",
            condition=block.condition,
            visual_state=block.visual_state,
            refresh_rate_hz=block.rate_hz,
            event_type="epoch_screenshot",
            refresh_context=refresh_context,
        )

    async def _capture_screenshot(
        self,
        plan: ProtocolExecutionPlan,
        *,
        sequence_index: Optional[int],
        label: str,
        condition: Optional[str],
        visual_state: Optional[str],
        refresh_rate_hz: Optional[int],
        event_type: str,
        boundary_index: Optional[int] = None,
        scheduled_offset_s: Optional[float] = None,
        random_window_fraction: Optional[float] = None,
        refresh_context: Optional[dict] = None,
    ) -> Optional[dict]:
        """
        Capture, persist, validate, and manifest one headset screengrab.

        Best-effort: a capture/decode failure is recorded as a failed
        validation entry rather than aborting the run.
        """
        active_run = getattr(self.protocol_manager, "active_run", None)
        if active_run is None:
            return
        lsl_timestamp = self._last_marker_lsl_timestamp()
        capture_started_at = datetime.now(timezone.utc).isoformat()
        capture_started_monotonic = self._monotonic_now()
        try:
            result = await self.runtime.capture_screenshot()
        except Exception as exc:
            result = {"status": "error", "message": str(exc)}
        capture_completed_at = datetime.now(timezone.utc).isoformat()
        capture_duration_seconds = max(0.0, self._monotonic_now() - capture_started_monotonic)
        refresh_context = dict(refresh_context or {})
        policy_thresholds = refresh_context.get("policy_thresholds") or {}
        screenshot_mode = "emulator" if bool(result.get("synthetic")) else "real"
        screenshot_allowance = policy_thresholds.get(f"{screenshot_mode}_screenshot_allowance_seconds")
        screenshot_margin = policy_thresholds.get("screenshot_safety_margin_seconds")
        event_payload = {
            **_strip_content(result),
            "sequence_index": sequence_index,
            "boundary_index": boundary_index,
            "label": label,
            "visual_state": visual_state,
            "scheduled_offset_s": round(float(scheduled_offset_s), 6) if scheduled_offset_s is not None else None,
            "random_window_fraction": random_window_fraction,
            "run_id": plan.run_id,
            "condition_id": refresh_context.get("condition_id"),
            "refresh_revision": refresh_context.get("refresh_revision"),
            "requested_target_rate_hz": refresh_context.get("requested_target_rate_hz", refresh_rate_hz),
            "synthetic_active_rate_hz": refresh_context.get("synthetic_active_rate_hz"),
            "observed_nominal_rate_hz": refresh_context.get("observed_nominal_rate_hz"),
            "adb_active_mode_hz": refresh_context.get("adb_active_mode_hz"),
            "verified_active_rate_hz": refresh_context.get("verified_active_rate_hz"),
            "verification_status": refresh_context.get("verification_status"),
            "brightness_evidence": {
                "brightness_percent": refresh_context.get("brightness_percent"),
                "brightness_verified_at_start": refresh_context.get("brightness_verified_at_start"),
                "continuous_brightness_observable": refresh_context.get("continuous_brightness_observable"),
            },
            "capture_started_at": capture_started_at,
            "capture_completed_at": capture_completed_at,
            "capture_duration_seconds": capture_duration_seconds,
            "provisional_capture_allowance_seconds": screenshot_allowance,
            "screenshot_safety_margin_seconds": screenshot_margin,
            "capture_within_provisional_allowance": (
                capture_duration_seconds <= float(screenshot_allowance)
                if screenshot_allowance is not None
                else None
            ),
            "capture_status": "completed" if result.get("status") == "ok" and result.get("content") else "failed",
            "screenshot_required": True,
            "capture_attempted": True,
            "capture_completed": bool(result.get("status") == "ok" and result.get("content")),
            "capture_failed": not bool(result.get("status") == "ok" and result.get("content")),
            "omitted_by_policy": False,
            "synthetic": bool(result.get("synthetic")),
            "provenance": result.get("source") or ("synthetic_quest" if result.get("synthetic") else "quest_adb_screencap"),
        }
        if event_payload["capture_status"] != "completed":
            event_payload["validation"] = {
                "expected_state": str(visual_state or "WHITE"),
                "expected_brightness_percent": refresh_context.get("brightness_percent"),
                "passed": False,
                "reason": "capture_failed",
            }
        self.protocol_manager.record_manifest_event(event_type, {key: value for key, value in event_payload.items() if value is not None})
        if result.get("status") != "ok":
            return event_payload
        png_bytes = result.get("content")
        if not png_bytes:
            return event_payload
        # Decode, check, shrink and write of the full-size image take about half a second:
        # on a worker thread, never on the event loop (a held loop delays markers, the
        # stream reader and every poll). The worker is shielded: a Stop that lands during the
        # save waits for the file to be written and recorded before the cancel goes on, so no
        # image is left without its manifest entry and none is written after the Run closes.
        save_task = asyncio.ensure_future(
            asyncio.to_thread(
                save_run_screenshot,
                active_run.run_dir,
                png_bytes,
                sequence_index=sequence_index,
                label=label,
                condition=condition,
                visual_state=visual_state,
                refresh_rate_hz=refresh_rate_hz,
                lsl_timestamp=lsl_timestamp,
                synthetic=bool(result.get("synthetic")),
                campaign_id=(plan.design or {}).get("campaign_id"),
                expected_brightness_percent=(
                    int(refresh_context.get("brightness_percent"))
                    if refresh_context.get("brightness_percent") is not None
                    else SCREENSHOT_EXPECTED_BRIGHTNESS_PERCENT
                ),
            )
        )
        try:
            entry = await asyncio.shield(save_task)
        except asyncio.CancelledError:
            with contextlib.suppress(Exception):
                finished = await save_task
                finished["boundary_index"] = boundary_index
                finished["scheduled_offset_s"] = (
                    round(float(scheduled_offset_s), 6) if scheduled_offset_s is not None else None
                )
                finished["random_window_fraction"] = random_window_fraction
                finished.update({key: value for key, value in event_payload.items() if key not in {"content"}})
                self.protocol_manager.record_run_screenshot(finished)
            raise
        entry["boundary_index"] = boundary_index
        entry["scheduled_offset_s"] = round(float(scheduled_offset_s), 6) if scheduled_offset_s is not None else None
        entry["random_window_fraction"] = random_window_fraction
        entry.update({key: value for key, value in event_payload.items() if key not in {"content"}})
        entry = self.protocol_manager.record_run_screenshot(entry)
        image_path = None
        if entry.get("path"):
            try:
                run_prefix = active_run.run_dir.resolve(strict=False).relative_to(
                    self.protocol_manager.base_dir.resolve(strict=False)
                )
                image_path = (run_prefix / entry["path"]).as_posix()
            except (OSError, ValueError):
                image_path = None
        # Enqueue only (WSClientManager never waits for a socket); VR excluded.
        await self._send_broadcast(
            {
                "type": "run_screenshot",
                "run_id": plan.run_id,
                "sequence_index": sequence_index,
                "boundary_index": boundary_index,
                "label": label,
                "condition": condition,
                "visual_state": visual_state,
                "refresh_rate_hz": refresh_rate_hz,
                "lsl_timestamp": lsl_timestamp,
                "filename": entry.get("filename"),
                "image_path": image_path,
                "scheduled_offset_s": entry.get("scheduled_offset_s"),
                "random_window_fraction": random_window_fraction,
                "validation": entry.get("validation"),
                "refresh_revision": entry.get("refresh_revision"),
                "verification_status": entry.get("verification_status"),
                "capture_status": entry.get("capture_status"),
            }
        )
        return entry

    def _last_marker_lsl_timestamp(self) -> Optional[float]:
        """Best-effort LSL timestamp for the most recent marker event."""
        return self._last_marker_lsl

    def _random_screenshot_offset_s(self, duration_s: float, fraction: float) -> float:
        window_s = max(0.0, float(duration_s) * max(0.0, min(1.0, float(fraction))))
        if window_s <= 0:
            return 0.0
        return random.uniform(0.0, window_s)

    async def _cleanup_master_sequence(self, plan: ProtocolExecutionPlan) -> None:
        # On an aborted/terminated run, KEEP the EEG stream running -- do NOT stop
        # the board. A VR/protocol failure must never tear down EEG acquisition:
        # the emulator (or hardware) live stream and FFT keep going so work can
        # continue. The run's recording was already finalized by
        # protocol_manager.stop(status="aborted"); only a normal completion stops
        # the board here.
        aborted = str((self._status or {}).get("phase") or "") == "aborted"
        prepared_sd_handoff = None
        if not aborted and self._phase7a1_enabled(plan):
            prepare_handoff = getattr(self.runtime, "prepare_phase7a1_sd_handoff", None)
            if callable(prepare_handoff):
                self._status = self._status_patch(
                    phase="closing_sd",
                    last_event="closing_sd",
                )
                await self._broadcast_status()
                try:
                    prepared_sd_handoff = await prepare_handoff(plan, self._last_stop_result)
                except Exception as exc:
                    prepared_sd_handoff = {
                        "status": "error",
                        "phase": "emulator_sd_close",
                        "reason": f"{type(exc).__name__}: {exc}",
                    }
        if aborted:
            self.protocol_manager.record_manifest_event(
                "cleanup_stop_eeg_stream",
                {"status": "skipped", "reason": "run_aborted_keep_eeg_stream_alive"},
            )
        elif getattr(plan, "more_runs_follow", False):
            self.protocol_manager.record_manifest_event(
                "cleanup_stop_eeg_stream",
                {"status": "skipped", "reason": "campaign_more_runs_follow_keep_eeg_stream"},
            )
        else:
            try:
                stop_stream = await self.runtime.stop_eeg_stream()
            except Exception as exc:
                stop_stream = {"status": "error", "message": str(exc)}
            self.protocol_manager.record_manifest_event("cleanup_stop_eeg_stream", stop_stream)

        if not aborted and self._phase7a1_enabled(plan):
            finalize_handoff = getattr(self.runtime, "finalize_phase7a1_sd_handoff", None)
            if callable(finalize_handoff) and prepared_sd_handoff is not None:
                self._status = self._status_patch(
                    phase="finalizing_sd",
                    last_event="finalizing_sd",
                )
                await self._broadcast_status()
                try:
                    sd_handoff = await finalize_handoff(
                        plan,
                        self._last_stop_result,
                        prepared_sd_handoff,
                    )
                except Exception as exc:
                    sd_handoff = {
                        **dict(prepared_sd_handoff or {}),
                        "status": "error",
                        "phase": "phase7a1_sd_finalization",
                        "reason": f"{type(exc).__name__}: {exc}",
                    }
                if isinstance(self._last_stop_result, dict):
                    self._last_stop_result["sd_ingest"] = sd_handoff
                    self.mark_postflight_complete(self._last_stop_result)
                self.protocol_manager.record_manifest_event(
                    "phase7a1_sd_handoff",
                    sd_handoff,
                )
                await self._broadcast_status()

        try:
            restore = await self.runtime.restore_screen_timeout_default()
        except Exception as exc:
            restore = {"status": "error", "message": str(exc)}
        self.protocol_manager.record_manifest_event("cleanup_restore_screen_timeout_default", restore)
        if self.gate_manager is not None:
            self.gate_manager.clear()

    async def _run_timed_interval(self, plan: ProtocolExecutionPlan, interval: TimedProtocolInterval) -> None:
        """
        Routes the interval execution to the correct handler based on type.

        Parameters
        ----------
        plan : ProtocolExecutionPlan
            The overall execution plan.
        interval : TimedProtocolInterval
            The specific interval to execute.

        Raises
        ------
        ProtocolExecutionError
            If the interval type is unknown or invalid.
        """
        if interval.interval_type == "stimulus_epoch" and interval.block is not None:
            await self._run_timed_stimulus(plan, interval)
            return
        if interval.interval_type == "filter_isolation_guard" and interval.block is not None:
            await self._run_timed_filter_isolation_guard(plan, interval)
            return
        if interval.interval_type == "refresh_stabilization" and interval.block is not None and interval.next_block is not None:
            await self._run_timed_refresh_stabilization(plan, interval)
            return
        raise ProtocolExecutionError(f"Unsupported timed interval '{interval.interval_type}'")

    async def _run_timed_filter_isolation_guard(
        self, plan: ProtocolExecutionPlan, interval: TimedProtocolInterval
    ) -> None:
        """Hold same-refresh pure WHITE after one retained epoch."""

        block = interval.block
        if block is None:
            raise ProtocolExecutionError("Filter-isolation guard has no retained block")
        scheduled_start = self._scheduled_monotonic(interval.offset_start_s)
        scheduled_end = self._scheduled_monotonic(interval.offset_end_s)
        await self._sleep_until(scheduled_start)
        actual_start = self._monotonic_now()
        start_payload = {
            "schema_version": FILTER_ISOLATION_GUARD_SCHEMA,
            "sequence_index": block.index,
            "condition_id": block.condition_id,
            "refresh_hz": int(block.rate_hz),
            "visual_state": "WHITE",
            "required_minimum_s": FILTER_ISOLATION_CONTEXT_S,
            "clock_domain": "host_monotonic",
            "guard_start_host_monotonic_s": actual_start,
            "same_refresh_preserved": True,
            "pure_white_preserved": True,
            "invalidating_transition_count": 0,
        }
        self._push_protocol_marker("FILTER_ISOLATION_GUARD_START", plan, start_payload)
        # Both guard events are held in memory (no whole-manifest rewrite of a
        # several-MB file between GUARD_START and REFRESH_STABILIZATION_START,
        # which is due at the guard end); the stabilization start's own event
        # write, or the flush after the interval loop, puts them on disk.
        self._record_manifest_event_held(
            "filter_isolation_guard_started", start_payload
        )
        self._status = self._status_patch(
            phase="filter_isolation_guard",
            last_event="filter_isolation_guard_start",
            timing_qc=self._timing_qc_summary(
                current_interval=self._current_interval_payload(
                    interval,
                    scheduled_start=scheduled_start,
                    scheduled_end=scheduled_end,
                    actual_start=actual_start,
                    state="running",
                )
            ),
        )
        await self._broadcast_status()  # enqueue only: never waits for a socket

        minimum_end = actual_start + FILTER_ISOLATION_CONTEXT_S
        await self._sleep_until(
            max(float(scheduled_end or minimum_end), minimum_end)
        )
        actual_end = self._monotonic_now()
        evidence = validate_filter_isolation_guard(
            {
                **start_payload,
                "guard_end_host_monotonic_s": actual_end,
                "duration_s": actual_end - actual_start,
            }
        )
        self._push_protocol_marker("FILTER_ISOLATION_GUARD_END", plan, evidence)
        self._record_manifest_event_held(
            "filter_isolation_guard_completed", evidence
        )
        row = self._record_timing_qc_interval(
            interval,
            scheduled_start=float(scheduled_start or actual_start),
            scheduled_end=float(scheduled_end or minimum_end),
            actual_start=actual_start,
            actual_end=actual_end,
        )
        self._status = self._status_patch(
            phase="filter_isolation_guard_complete",
            last_event="filter_isolation_guard_end",
            timing_qc=self._timing_qc_summary(
                current_interval=self._current_interval_payload(
                    interval,
                    scheduled_start=scheduled_start,
                    scheduled_end=scheduled_end,
                    actual_start=actual_start,
                    actual_end=actual_end,
                    state="complete",
                    qc_level=row.get("qc_level"),
                )
            ),
        )
        # Enqueue only: REFRESH_STABILIZATION_START is due at the guard end, and
        # a broadcast that waited for a dead dashboard socket made it 3268 ms
        # late (TV Run 2, boundary 56). WSClientManager never waits for a socket.
        await self._broadcast_status()

    async def _run_timed_stimulus(self, plan: ProtocolExecutionPlan, interval: TimedProtocolInterval) -> None:
        """
        Executes a stimulus epoch interval, taking care of VR acknowledgments and precise timing.

        Parameters
        ----------
        plan : ProtocolExecutionPlan
            The overall execution plan.
        interval : TimedProtocolInterval
            The stimulus epoch interval to execute.

        Raises
        ------
        ProtocolExecutionError
            If the block is missing or VR ACK times out.
        """
        block = interval.block
        if block is None:
            raise ProtocolExecutionError("Stimulus interval has no block")

        scheduled_start = self._scheduled_monotonic(interval.offset_start_s)
        scheduled_end = self._scheduled_monotonic(interval.offset_end_s)

        self._status = self._status_patch(
            phase="preparing_block",
            current_block=block.to_dict(),
            last_event="preparing_block",
            vr_ack_status="not_required" if not block.requires_vr_ack else "pending",
            timing_qc=self._timing_qc_summary(
                current_interval=self._current_interval_payload(
                    interval,
                    scheduled_start=scheduled_start,
                    scheduled_end=scheduled_end,
                    state="preparing",
                )
            ),
        )

        phase6b = self._phase6b_enabled(plan)
        main_refresh = self._main_refresh_adherence_enabled(plan)
        refresh_managed = phase6b or main_refresh
        prepared = (
            self._phase6b_prepared_epochs.pop(block.index, None)
            if refresh_managed else None
        )
        if refresh_managed and prepared is None:
            initial_preparation = self._main_refresh_adherence_enabled(plan)
            preflight_boundary = {
                "boundary_index": None if initial_preparation else 0,
                "initial_preparation_index": 0 if initial_preparation else None,
                "boundary_role": (
                    "initial_condition_preparation"
                    if initial_preparation else "phase6b_pre_first_epoch"
                ),
                "stabilization_policy": (
                    "attempt_frozen_approved_global_duration"
                    if initial_preparation else "phase6b_pre_first_epoch"
                ),
                "from_sequence_index": None,
                "to_sequence_index": block.index,
                "from_condition_id": None,
                "to_condition_id": block.condition_id,
                "from_rate_hz": None,
                "to_rate_hz": block.rate_hz,
                "rate_changed": True,
                "visual_state": "WHITE",
            }
            marker_prefix = (
                "INITIAL_CONDITION_PREPARATION"
                if initial_preparation else "REFRESH_STABILIZATION"
            )
            # The page is BLACK here (protocol pages start BLACK; the
            # pre-baseline blackout keeps it so) and the refresh verification
            # requires the page's own WHITE. WHITE is applied and acknowledged
            # BEFORE the marker that names WHITE, so no marker records WHITE
            # while the screen is still BLACK.
            if block.requires_vr_ack:
                await self._command_vr_white_before_refresh_verification(plan, block)
            self._push_protocol_marker(f"{marker_prefix}_START", plan, preflight_boundary)
            self.protocol_manager.record_manifest_event(
                (
                    "initial_condition_preparation"
                    if initial_preparation else "phase6b_pre_first_excluded_boundary"
                ),
                preflight_boundary,
            )
            try:
                prepared = await self._prepare_refresh_upcoming_epoch(
                    plan, block, previous_block=None
                )
            finally:
                self._push_protocol_marker(
                    f"{marker_prefix}_END", plan, preflight_boundary
                )
        elif not refresh_managed:
            await self._apply_block_refresh_rate(plan, block)

        if block.requires_vr_ack and not refresh_managed:
            ack = await self._command_vr_and_wait_ack(plan, block)
            if ack is None:
                raise ProtocolExecutionError(f"VR ACK timed out for {block.condition_id}")

        # Phase 7A1 keeps every screenshot/ADB operation outside the retained
        # host boundary. Phase 6B already captured this during its verified
        # preparation path; compatibility paths capture here before semantics.
        if not refresh_managed and self._phase7a1_enabled(plan):
            await self._capture_epoch_screenshot(plan, block)

        semantic_event_id = None
        if self._phase7a1_enabled(plan):
            semantic_evidence = await self._transmit_semantic_marker(
                "condition_onset",
                run_id=plan.run_id,
                **self._semantic_attempt_identity(plan),
                sequence_index=block.index,
                rate_hz=int(block.rate_hz),
                permutation_index=int(block.permutation_index),
                position_in_permutation=int(block.position_in_permutation),
            )
            semantic_event_id = semantic_evidence["semantic_event_id"]
            observation_boundary = semantic_evidence["wireless_observation_boundary"]
            await self.runtime.sleep(float(observation_boundary["timeout_s"]))
            self.protocol_manager.record_manifest_event(
                "semantic_marker_observation_boundary",
                {
                    "semantic_event_id": semantic_event_id,
                    "sequence_index": block.index,
                    "status": "bounded_timeout_completed",
                    "timeout_s": observation_boundary["timeout_s"],
                    "host_condition_start_pending": True,
                },
            )
            compact = prepared.get("_compact_boundary") if prepared is not None else None
            if compact is not None:
                compact.complete(BoundaryStep.SEMANTIC_OR_TIMESTAMP_OBSERVED, {
                    "semantic_event_id": semantic_event_id,
                    "observation_status": "bounded_timeout_completed",
                })
                compact.complete(BoundaryStep.BOARD_MARKER_READY, {
                    "semantic_event_id": semantic_event_id,
                    "readiness": "existing_semantic_affine_transport_ready",
                    "board_time_candidate_active": False,
                })

        host_start_event_id = f"{plan.run_id}-host-condition-{block.index:03d}-start"
        refresh_revision = (
            int(prepared["refresh_revision"])
            if refresh_managed and prepared is not None
            else None
        )
        if main_refresh and prepared is not None:
            marker_linkage = {
                "refresh_revision": refresh_revision,
                "condition_id": block.condition_id,
                "sequence_index": block.index,
                "permutation_index": block.permutation_index,
                "position_in_permutation": block.position_in_permutation,
                "requested_target_rate_hz": block.rate_hz,
                "verified_active_rate_hz": prepared.get("verified_active_rate_hz"),
                "verification_completed_at": prepared.get("verification_completed_at"),
                "marker_transmission_status": "pending_immediate_condition_start",
                "host_condition_event_schema": "host_condition_event.v2",
                "host_condition_event_id": host_start_event_id,
                "semantic_event_id": semantic_event_id,
                "semantic_marker_type": "CONDITION_ONSET",
            }
            start_retained = getattr(self.runtime, "start_quest_refresh_retained", None)
            if not callable(start_retained):
                start_retained = self.runtime.start_phase6b_retained
            await start_retained(refresh_revision, marker_linkage)
            self._phase6b_current_revision = refresh_revision

        # Main completes every excluded operation, including activation of
        # retained-adherence monitoring, before CONDITION_START. Phase 6B keeps
        # its historical post-marker monitor activation compatibility path.
        if self._timing_qc_anchor_monotonic is not None:
            if (
                self._phase7a1_enabled(plan)
                and scheduled_start is not None
                and scheduled_end is not None
            ):
                excluded_delay_s = max(
                    0.0,
                    self._monotonic_now() - float(scheduled_start),
                )
                if excluded_delay_s:
                    self._timing_qc_schedule_shift_s += excluded_delay_s
                    scheduled_start += excluded_delay_s
                    scheduled_end += excluded_delay_s
            await self._sleep_until(scheduled_start)

        actual_start = self._monotonic_now()
        
        # If this is the very first interval, establish the anchor monotonic time for the run
        if self._timing_qc_anchor_monotonic is None:
            self._timing_qc_anchor_monotonic = actual_start
            scheduled_start = self._scheduled_monotonic(interval.offset_start_s)
            scheduled_end = self._scheduled_monotonic(interval.offset_end_s)

        # From the onset time to the CONDITION_START send nothing may rewrite the
        # whole run manifest (it grows to several MB per Run): the two events
        # below are recorded in memory here, in this order, and the file is
        # written once, right after the marker leaves. This span has no await.
        with self._manifest_write_deferred():
            compact = prepared.get("_compact_boundary") if prepared is not None else None
            if compact is not None:
                compact.complete(BoundaryStep.RETAINED_CONDITION_STARTED, {
                    "host_condition_event_id": host_start_event_id,
                    "active_operations_after_start": False,
                })
                self.protocol_manager.record_manifest_event(
                    "compact_evidence_completion_boundary",
                    compact.evidence(),
                )
                self.protocol_manager.record_manifest_event(
                    "quest_refresh_upcoming_epoch_ready",
                    {
                        "condition_id": block.condition_id,
                        "sequence_index": block.index,
                        "refresh_revision": refresh_revision,
                        "verification_status": prepared.get("verification_status"),
                        "screenshot_status": prepared.get("_screenshot_status"),
                        "marker_pending": False,
                        "compact_boundary": compact.evidence(),
                    },
                )
            marker_transmission_started_at = datetime.now(timezone.utc).isoformat()
            marker_lsl_timestamp = self._push_protocol_marker(
                "CONDITION_START",
                plan,
                {
                    "sequence_index": block.index,
                    "condition": block.marker_condition_payload(),
                    "semantic_event_id": semantic_event_id,
                    "refresh_revision": refresh_revision,
                    "host_condition_event_id": host_start_event_id,
                    "host_condition_event_schema": "host_condition_event.v2",
                    "epoch_id": f"{plan.run_id}-epoch-{block.index:03d}",
                },
            )
            # The authoritative host condition row (append-only journal, no
            # manifest rewrite) goes right after the marker, before the held
            # manifest write, so neither its append nor observed_at waits for
            # that write; the `files` key it sets lands in the same write.
            if semantic_event_id is not None:
                self.protocol_manager.record_host_condition_event(HostConditionEvent(
                    event_type="CONDITION_START",
                    host_condition_event_id=host_start_event_id,
                    semantic_event_id=semantic_event_id,
                    run_id=plan.run_id,
                    epoch_id=f"{plan.run_id}-epoch-{block.index:03d}",
                    condition_id=block.condition_id,
                    sequence_index=block.index,
                    host_monotonic_time=actual_start,
                    lsl_timestamp=marker_lsl_timestamp,
                    observed_at=datetime.now(timezone.utc).isoformat(),
                ).to_dict())
        if phase6b and prepared is not None:
            marker_linkage = {
                "refresh_revision": refresh_revision,
                "condition_id": block.condition_id,
                "sequence_index": block.index,
                "permutation_index": block.permutation_index,
                "position_in_permutation": block.position_in_permutation,
                "requested_target_rate_hz": block.rate_hz,
                "verified_active_rate_hz": prepared.get("verified_active_rate_hz"),
                "verification_completed_at": prepared.get("verification_completed_at"),
                "marker_transmission_started_at": marker_transmission_started_at,
                "marker_observed_at": marker_lsl_timestamp,
                "host_condition_event_schema": "host_condition_event.v2",
                "host_condition_event_id": host_start_event_id,
                "semantic_event_id": semantic_event_id,
                "semantic_marker_type": "CONDITION_ONSET",
            }
            start_retained = getattr(self.runtime, "start_quest_refresh_retained", None)
            if not callable(start_retained):
                start_retained = self.runtime.start_phase6b_retained
            await start_retained(refresh_revision, marker_linkage)
            self._phase6b_current_revision = refresh_revision
        self._status = self._status_patch(
            phase="condition_running",
            last_event="condition_start",
            vr_ack_status="acknowledged" if block.requires_vr_ack else "not_required",
            timing_qc=self._timing_qc_summary(
                current_interval=self._current_interval_payload(
                    interval,
                    scheduled_start=scheduled_start,
                    scheduled_end=scheduled_end,
                    actual_start=actual_start,
                    state="running",
                )
            ),
        )
        await self._broadcast_status()  # enqueue only: never waits for a socket

        # Historical compatibility Runs retain their established randomized
        # screenshot behavior. New Phase 7A1 evidence never enters this path.
        if not refresh_managed and not self._phase7a1_enabled(plan):
            screenshot_offset_s = self._random_screenshot_offset_s(
                interval.duration_s,
                SCREENSHOT_STIMULUS_RANDOM_FRACTION,
            )
            screenshot_offset_s = min(
                screenshot_offset_s,
                max(0.0, scheduled_end - self._monotonic_now()),
            )
            await self.runtime.sleep(screenshot_offset_s)
            await self._capture_screenshot(
                plan,
                sequence_index=block.index,
                label=f"epoch_{int(block.index):03d}",
                condition=block.condition,
                visual_state=block.visual_state,
                refresh_rate_hz=block.rate_hz,
                event_type="epoch_screenshot",
                scheduled_offset_s=screenshot_offset_s,
                random_window_fraction=SCREENSHOT_STIMULUS_RANDOM_FRACTION,
            )

        # Keep the condition active until the scheduled end time
        await self._sleep_until(scheduled_end)
        actual_end = self._monotonic_now()
        
        host_end_event_id = f"{plan.run_id}-host-condition-{block.index:03d}-end"
        end_lsl_timestamp = self._push_protocol_marker(
            "CONDITION_END",
            plan,
            {
                "sequence_index": block.index,
                "condition": block.marker_condition_payload(),
                "semantic_event_id": semantic_event_id,
                "host_condition_event_id": host_end_event_id,
                "host_condition_event_schema": "host_condition_event.v2",
                "epoch_id": f"{plan.run_id}-epoch-{block.index:03d}",
            },
        )
        if semantic_event_id is not None:
            self.protocol_manager.record_host_condition_event(HostConditionEvent(
                event_type="CONDITION_END",
                host_condition_event_id=host_end_event_id,
                semantic_event_id=semantic_event_id,
                run_id=plan.run_id,
                epoch_id=f"{plan.run_id}-epoch-{block.index:03d}",
                condition_id=block.condition_id,
                sequence_index=block.index,
                host_monotonic_time=actual_end,
                lsl_timestamp=end_lsl_timestamp,
                observed_at=datetime.now(timezone.utc).isoformat(),
            ).to_dict())
        # Verify and record timing fidelity for QC reporting
        row = self._record_timing_qc_interval(
            interval,
            scheduled_start=scheduled_start,
            scheduled_end=scheduled_end,
            actual_start=actual_start,
            actual_end=actual_end,
        )
        self._status = self._status_patch(
            phase="block_complete",
            last_event="condition_end",
            timing_qc=self._timing_qc_summary(
                current_interval=self._current_interval_payload(
                    interval,
                    scheduled_start=scheduled_start,
                    scheduled_end=scheduled_end,
                    actual_start=actual_start,
                    actual_end=actual_end,
                    state="complete",
                    qc_level=row.get("qc_level"),
                )
            ),
        )
        # Do not put an all-client status broadcast between CONDITION_END and
        # the timing-critical REFRESH_STABILIZATION_START.  A stalled dashboard
        # socket can otherwise hold the shared WebSocket send lock until its
        # timeout and delay the following stabilization interval.  The
        # stabilization state is broadcast right after that marker.

    async def _run_timed_refresh_stabilization(self, plan: ProtocolExecutionPlan, interval: TimedProtocolInterval) -> None:
        """
        Executes the excluded WHITE stabilization interval between retained conditions.

        Every aliasing boundary is refresh-managed (Phase 6B or Main/TV refresh
        adherence): WHITE is kept on screen, the previous epoch is audited and
        the next refresh is requested and verified. The former non-managed
        BLACK boundary (blackout, random-offset screengrab, fixed sleep) was
        removed in P10 (inventory cluster 6).

        Parameters
        ----------
        plan : ProtocolExecutionPlan
            The overall execution plan.
        interval : TimedProtocolInterval
            The stabilization interval to execute.

        Raises
        ------
        ProtocolExecutionError
            If boundary blocks are missing, or if the Run is not
            refresh-managed (raised before any marker of the boundary).
        """
        block = interval.block
        next_block = interval.next_block
        if block is None or next_block is None:
            raise ProtocolExecutionError("Refresh stabilization interval has no boundary blocks")
        if not self._refresh_evidence_enabled(plan):
            # Fail closed, before any marker, event or headset command of this
            # boundary: there is no other boundary procedure any more.
            raise ProtocolExecutionError(
                "unmanaged_refresh_boundary_refused: the boundary after epoch "
                f"{block.index} is not refresh-managed (this Run has neither the "
                "non-formal refresh verification nor the Main refresh procedure "
                "switched on), and the old black boundary has been removed; "
                "the Run was stopped and no marker of this boundary was sent"
            )

        duration_s = float(interval.duration_s)
        scheduled_start = self._scheduled_monotonic(interval.offset_start_s)
        scheduled_end = self._scheduled_monotonic(interval.offset_end_s)
        event_payload = {
            "boundary_index": block.index + 1,
            "stabilization_policy": "every_epoch_boundary",
            "from_sequence_index": block.index,
            "to_sequence_index": next_block.index,
            "from_condition_id": block.condition_id,
            "to_condition_id": next_block.condition_id,
            "from_rate_hz": block.rate_hz,
            "to_rate_hz": next_block.rate_hz,
            "rate_changed": int(block.rate_hz) != int(next_block.rate_hz),
            "duration_s": duration_s,
            "visual_state": "WHITE",
        }
        await self._sleep_until(scheduled_start)

        # WHITE is preserved. Previous audit and finalization complete
        # before the upcoming revision is created or requested. The
        # preparation owns the single post-restoration approved wait.
        actual_start = self._monotonic_now()
        self._push_protocol_marker("REFRESH_STABILIZATION_START", plan, event_payload)
        self.protocol_manager.record_manifest_event("inter_epoch_stabilization", event_payload)
        await self._prepare_refresh_upcoming_epoch(
            plan, next_block, previous_block=block
        )
        self._status = self._status_patch(
            phase="inter_epoch_stabilization",
            last_event="inter_epoch_stabilization",
            refresh_stabilization_active=True,
            timing_qc=self._timing_qc_summary(
                current_interval=self._current_interval_payload(
                    interval,
                    scheduled_start=scheduled_start,
                    scheduled_end=scheduled_end,
                    actual_start=actual_start,
                    state="running",
                )
            ),
        )
        await self._broadcast_status()  # enqueue only: never waits for a socket

        # Managed preparation ends after evidence completion and exactly
        # one policy-owned post-restoration wait. Shift later deadlines by
        # any measured difference from the planned boundary duration.
        actual_end = self._monotonic_now()
        self._timing_qc_schedule_shift_s += (
            (actual_end - actual_start) - duration_s
        )
        scheduled_end = actual_end
        self._push_protocol_marker("REFRESH_STABILIZATION_END", plan, event_payload)
        row = self._record_timing_qc_interval(
            interval,
            scheduled_start=scheduled_start,
            scheduled_end=scheduled_end,
            actual_start=actual_start,
            actual_end=actual_end,
        )
        self._status = self._status_patch(
            refresh_stabilization_active=False,
            timing_qc=self._timing_qc_summary(
                current_interval=self._current_interval_payload(
                    interval,
                    scheduled_start=scheduled_start,
                    scheduled_end=scheduled_end,
                    actual_start=actual_start,
                    actual_end=actual_end,
                    state="complete",
                    qc_level=row.get("qc_level"),
                )
            ),
        )
        await self._broadcast_status()  # enqueue only: never waits for a socket

    def _phase6b_enabled(self, plan: ProtocolExecutionPlan) -> bool:
        enabled = bool((plan.design or {}).get("phase6b_nonformal_enabled"))
        if enabled and str((plan.design or {}).get("acquisition_mode") or "").lower() == "formal":
            raise ProtocolExecutionError("Non-formal refresh verification cannot be enabled for formal Experiment 1 acquisition")
        return enabled and plan.hypothesis_name == ALIASING_HYPOTHESIS

    def _main_refresh_adherence_enabled(self, plan: ProtocolExecutionPlan) -> bool:
        design = plan.design or {}
        enabled = bool(design.get("main_refresh_adherence_enabled"))
        if not enabled:
            return False
        if plan.hypothesis_name != ALIASING_HYPOTHESIS:
            raise ProtocolExecutionError("Main refresh adherence is only defined for Experiment 1")
        # A technical-validation Run exercises the same procedure as Main; only the purpose label differs.
        if str(design.get("scientific_purpose") or "").upper() not in {"MAIN_EXPERIMENT", "TECHNICAL_VALIDATION"}:
            raise ProtocolExecutionError("Main refresh adherence requires MAIN_EXPERIMENT or TECHNICAL_VALIDATION purpose")
        if design.get("quest_refresh_policy") != "experiment1_main_refresh_adherence":
            raise ProtocolExecutionError("Main refresh adherence policy identity is absent")
        if not self._phase7a1_enabled(plan):
            raise ProtocolExecutionError("Main refresh adherence requires current semantic readiness")
        approved = design.get("approved_refresh_stabilization_s")
        if approved is None or float(approved) <= 0.0:
            raise ProtocolExecutionError("Attempt-frozen Main refresh-settling approval is absent")
        if float(design.get("refresh_reset_buffer_s") or 0.0) != float(approved):
            raise ProtocolExecutionError("Main refresh-settling plan diverges from frozen approval")
        if design.get("refresh_settling_method_id") != REFRESH_SETTLING_METHOD_ID:
            raise ProtocolExecutionError("Attempt-frozen refresh-settling method is obsolete")
        return True

    def _refresh_evidence_enabled(self, plan: ProtocolExecutionPlan) -> bool:
        return self._phase6b_enabled(plan) or self._main_refresh_adherence_enabled(plan)

    def _refuse_unmanaged_boundaries(self, plan: ProtocolExecutionPlan) -> None:
        """Fail closed at plan start for a boundary that is not refresh-managed.

        Defence in depth (software / EEG / methodology)
        raised before RUN_START, PROTOCOL_START or any headset command, so such
        a Run records no epoch at all. The same check also stays at the boundary
        itself (``_run_timed_refresh_stabilization``).
        """

        if self._refresh_evidence_enabled(plan):
            return
        if any(
            interval.interval_type == "refresh_stabilization"
            for interval in _timed_sequence_intervals(plan)
        ):
            raise ProtocolExecutionError(
                "unmanaged_refresh_boundary_refused: this Run has epoch boundaries that "
                "are not refresh-managed (neither the non-formal refresh verification "
                "nor the Main refresh procedure is switched on), and the old black "
                "boundary has been removed; the Run was stopped before it started; "
                "no condition or boundary marker was sent"
            )

    async def _post_epoch_refresh_audit(self, refresh_revision: int) -> dict:
        audit = getattr(self.runtime, "post_epoch_quest_refresh_audit", None)
        if not callable(audit):
            audit = self.runtime.post_epoch_phase6b_audit
        return await audit(refresh_revision)

    @staticmethod
    def _phase7a1_enabled(plan: ProtocolExecutionPlan) -> bool:
        return bool((plan.design or {}).get("phase7a1_attempt"))

    def _closing_pair_generation(self) -> Optional[int]:
        """Best-effort ``pair_generation`` of the closing attempt (``None`` if unknown)."""

        active_run = getattr(self.protocol_manager, "active_run", None)
        config = getattr(active_run, "config", None) or {}
        attempt = config.get("phase7a1_attempt") or {}
        if not isinstance(attempt, dict):
            return None
        value = attempt.get("pair_generation")
        try:
            return int(value) if value is not None else None
        except (TypeError, ValueError):
            return None

    def _closing_attempt_id(self, plan: ProtocolExecutionPlan) -> Optional[str]:
        """The closing attempt's ``attempt_id`` (e.g. ``attempt_01``), best-effort.

the
        boundary post-scan records the attempt_id, not just the run_id, so
        morning hand-acceptance can find its own post-scan precisely after
        SD ingest -- same derivation
        ``eeg.protocols.run_manager.ProtocolRunManager`` already uses
        (``run.config.get("phase7a1_attempt", {}).get("attempt_id")``, e.g.
        ``ProtocolRunManager.start`` around the mains-frequency-recorder
        wiring). A synthetic/non-attempt-backed Run (no ``phase7a1_attempt``
        on the active run's config) has no attempt identity to record and
        returns ``None`` -- callers must treat that as "unknown", not as a
        mismatch.
        """

        active_run = getattr(self.protocol_manager, "active_run", None)
        config = getattr(active_run, "config", None) or {}
        phase7a1_attempt = config.get("phase7a1_attempt") or {}
        if not isinstance(phase7a1_attempt, dict):
            return None
        attempt_id = phase7a1_attempt.get("attempt_id")
        return str(attempt_id) if attempt_id else None

    @staticmethod
    def _semantic_attempt_identity(plan: ProtocolExecutionPlan) -> dict[str, str]:
        """Return exact ordinary-attempt identity for current semantic emission."""

        attempt = (plan.design or {}).get("attempt_key")
        if attempt is None:
            # Historical/non-ordinary fixtures remain readable and continue to
            # exercise the recorded formal-Run-only derivation explicitly.
            return {}
        canonical = str(attempt).strip()
        if not canonical:
            raise ProtocolExecutionError("Semantic attempt_key must be nonempty")
        # a new Run's marker identity needs the campaign id from the
        # attempt's own record; with none, the Run is refused (never emitted as v2).
        campaign = str((plan.design or {}).get("campaign_id") or "").strip()
        if not campaign:
            raise ProtocolExecutionError(
                "semantic_campaign_id_missing: the attempt's own record carries no "
                "campaign id, so no marker is sent and the Run does not go on"
            )
        return {"attempt_key": canonical, "campaign_id": campaign}

    #: the same 0.5 Hz match tolerance as vr/refresh_state.py.
    PRE_REQUEST_MODE_TOLERANCE_HZ = 0.5

    async def _read_pre_request_active_mode(self) -> dict:
        """one read-only USB active-mode read before the first refresh request.

        Bounded by the existing ADB verification limit. Never raises: a missing facility, a
        failed, late or ambiguous read is recorded as not valid (changed-rate rule)."""

        from eeg.acquisition.compact_boundary import ADB_VERIFICATION_TIMEOUT_S

        reader = getattr(self.runtime, "read_quest_active_mode_pre_request", None)
        if not callable(reader):
            return {"valid": False, "facility_present": False, "reason": "no_pre_request_read_facility",
                    "adb_active_mode_hz": None, "read_started_monotonic_s": None}
        started = self._monotonic_now()
        record: dict = {"facility_present": True, "read_started_monotonic_s": started}
        try:
            raw = await asyncio.wait_for(reader(), timeout=float(ADB_VERIFICATION_TIMEOUT_S))
        except asyncio.TimeoutError:
            raw, record["reason"] = None, "pre_request_read_timed_out"
        except Exception as exc:  # fail closed: a failed read means changed-rate
            raw, record["reason"] = None, f"pre_request_read_error: {exc}"
        record["read_completed_monotonic_s"] = self._monotonic_now()
        record["read_completed_utc"] = datetime.now(timezone.utc).isoformat()
        raw = raw if isinstance(raw, dict) else {}
        hz = raw.get("adb_active_mode_hz")
        valid = raw.get("status") == "ok" and isinstance(hz, (int, float)) \
            and not isinstance(hz, bool) and hz > 0
        record.update({
            "valid": bool(valid),
            "reason": None if valid else record.get("reason", "missing_errored_or_ambiguous_active_mode"),
            "adb_active_mode_hz": float(hz) if valid else None,
            "raw_read": raw,
        })
        return record

    @classmethod
    def _pre_request_read_matches(cls, read: Optional[dict], block: ProtocolBlock) -> bool:
        if not read or not read.get("valid") or block.rate_hz is None:
            return False
        return abs(float(read["adb_active_mode_hz"]) - float(block.rate_hz)) \
            <= cls.PRE_REQUEST_MODE_TOLERANCE_HZ

    async def _prepare_refresh_upcoming_epoch(
        self,
        plan: ProtocolExecutionPlan,
        block: ProtocolBlock,
        *,
        previous_block: Optional[ProtocolBlock],
    ) -> dict:
        """Complete the purpose-aware excluded evidence boundary before semantics."""

        same_rate = bool(
            previous_block is not None
            and previous_block.rate_hz is not None
            and block.rate_hz is not None
            and int(previous_block.rate_hz) == int(block.rate_hz)
        )
        # the boundary keeps every request and deadline of its own kind (an initial
        # preparation is judged as a changed-rate boundary: the request is sent and the
        # changed-rate deadlines apply). Only the EVIDENCE judgement can become same-rate:
        # at the initial preparation, one read-only USB active-mode read before the request;
        # if it already shows the first condition's rate (0.5 Hz), the frameratechange event
        # is not required and the same-rate evidence thresholds apply. A missing, errored,
        # ambiguous or late read keeps the changed-rate rule.
        same_rate_basis = "previous_block_rate" if previous_block is not None else "changed_rate_default"
        evidence_same_rate = False
        pre_request_read: Optional[dict] = None
        if previous_block is None:
            pre_request_read = await self._read_pre_request_active_mode()
            if self._pre_request_read_matches(pre_request_read, block):
                evidence_same_rate = True
                same_rate_basis = "pre_request_adb_active_mode_matches_target"
            else:
                same_rate_basis = (
                    "pre_request_adb_active_mode_differs_from_target"
                    if (pre_request_read or {}).get("valid") else
                    "pre_request_adb_active_mode_unavailable_changed_rate_default"
                )
            self.protocol_manager.record_manifest_event("initial_condition_same_rate_judgement", {
                "run_id": plan.run_id,
                "sequence_index": block.index,
                "evidence_same_rate": evidence_same_rate,
                "same_rate_basis": same_rate_basis,
                "pre_request_adb_active_mode": pre_request_read,
                "note": "the initial-preparation markers name rate_changed=true before this read; "
                        "this event records the same-rate judgement of the evidence",
            })
        main = self._main_refresh_adherence_enabled(plan)
        compact_policy = (
            main_refresh_adherence_boundary_policy(
                float((plan.design or {})["approved_refresh_stabilization_s"])
            )
            if main else NONFORMAL_COMPACT_BOUNDARY_POLICY
        )
        compact = CompactEvidenceBoundary(
            boundary_identity=(
                f"{plan.run_id}:initial-condition-preparation:{block.index:03d}"
                if main and previous_block is None
                else f"{plan.run_id}:boundary:{block.index:03d}"
            ),
            run_id=plan.run_id,
            sequence_index=block.index,
            rate_changed=not same_rate,
            policy=compact_policy,
            monotonic_clock=self._monotonic_now,
            boundary_role=(
                "initial_condition_preparation"
                if previous_block is None else "inter_epoch_refresh_stabilization"
            ),
            clock_source=self._monotonic_clock_source(),
        )

        if self._phase6b_current_revision is not None:
            audit = await self._post_epoch_refresh_audit(
                self._phase6b_current_revision
            )
            self.protocol_manager.record_manifest_event("quest_refresh_post_epoch_audit", audit)
            self._phase6b_current_revision = None
            if audit.get("abort_run_requested"):
                raise ProtocolExecutionError(
                    "Versioned Quest retained-adherence escalation requested run abort"
                )
        compact.complete(BoundaryStep.PREVIOUS_EPOCH_FINALIZED, {
            "previous_sequence_index": previous_block.index if previous_block is not None else None,
            "post_epoch_audit": "complete" if previous_block is not None else "not_applicable_preflight",
        })
        prepare_refresh = getattr(self.runtime, "prepare_quest_refresh", None)
        if not callable(prepare_refresh):
            prepare_refresh = self.runtime.prepare_phase6b_refresh
        # the recorded headset-verification time (quality-limit row 12) is
        # judged from this step to ``adb_mode_verified``. Preparation sends the
        # refresh request and then re-reads the ADB active mode until the new rate
        # shows, so the clock is read here, BEFORE the request and the re-read, and
        # stamped on the step afterwards. (Stamping it after preparation returned
        # recorded about zero at every changed-rate boundary.)
        request_sent_monotonic = self._monotonic_now()
        judgement = (
            {"evidence_same_rate": evidence_same_rate, "same_rate_basis": same_rate_basis}
            if pre_request_read is not None and pre_request_read.get("facility_present") else {}
        )
        refresh = await prepare_refresh(
            plan.run_id,
            block,
            same_rate=same_rate,
            policy_name=(plan.design or {}).get("quest_refresh_policy"),
            **judgement,
        )
        refresh = dict(refresh)
        refresh["same_rate_basis"] = same_rate_basis
        refresh["same_rate_applied"] = bool(same_rate)
        refresh["evidence_same_rate"] = bool(evidence_same_rate)
        if previous_block is None:
            refresh["pre_request_adb_active_mode"] = pre_request_read
        if not same_rate:
            compact.complete(BoundaryStep.REFRESH_REQUEST_COMPLETED, {
                "requested_target_rate_hz": block.rate_hz,
                "command": refresh.get("refresh_command"),
                "monotonic_basis": "stamped_when_the_request_was_sent_before_the_adb_reread",
            }, monotonic_s=request_sent_monotonic)
        if refresh.get("verification_status") != "verified":
            # eeg-review N3: plain words for the operator; the codes stay on the refresh record.
            raise ProtocolExecutionError(quest_refresh_not_verified_message(
                refresh, block.condition_id, rate_hz=block.rate_hz,
            ))
        compact.complete(BoundaryStep.WEBXR_COMPLETION_OBSERVED, {
            "verification_status": refresh.get("verification_status"),
            "verified_active_rate_hz": refresh.get("verified_active_rate_hz"),
        })
        compact.complete(BoundaryStep.ADB_MODE_VERIFIED, {
            "adb_active_mode_hz": refresh.get("adb_active_mode_hz"),
            "requested_target_rate_hz": block.rate_hz,
            # evidence of the ADB re-read that gave the verdict read.
            "adb_active_mode_time_to_match_s": refresh.get("adb_active_mode_time_to_match_s"),
            # refresh command -> first matching read (row 12).
            "adb_verification_time_s": refresh.get("adb_verification_time_s"),
            "adb_active_mode_read_count": refresh.get("adb_active_mode_read_count"),
            # how the same-rate decision was made, and the pre-request read.
            "same_rate_basis": same_rate_basis,
            "same_rate_applied": bool(same_rate),
            "evidence_same_rate": bool(evidence_same_rate),
            "pre_request_adb_active_mode": pre_request_read,
        })

        # The visual ACK is now visual-only. Refresh verification has already
        # completed and no marker has yet been transmitted.
        if block.requires_vr_ack:
            ack = await self._command_vr_and_wait_ack(plan, block)
            if ack is None:
                raise ProtocolExecutionError(f"VR visual ACK timed out for {block.condition_id}")

        overlay = {
            "run_id": plan.run_id,
            "sequence_index": block.index,
            "requested_refresh_rate_hz": block.rate_hz,
            "webxr_outcome": refresh.get("verification_status"),
            "adb_active_mode_hz": refresh.get("adb_active_mode_hz"),
            "board_time_capability_mode": "production_disabled_existing_semantic_affine",
            "synchronization_readiness": "semantic_event_pending",
            "visual_background": "#FFFFFF",
            "excluded_from_scientific_acquisition": True,
        }
        show_overlay = getattr(self.runtime, "show_vr_evidence_overlay", None)
        reached = await show_overlay(plan.run_id, overlay) if callable(show_overlay) else 0
        if callable(show_overlay) and not reached:
            self._fail_boundary_vr_unreached(
                compact, block, refresh, BoundaryStep.EVIDENCE_OVERLAY_DISPLAYED,
                "protocol_evidence_overlay_show",
            )
        compact.complete(BoundaryStep.EVIDENCE_OVERLAY_DISPLAYED, {
            **overlay, "vr_clients_reached": reached,
        })

        screenshot = await self._capture_epoch_screenshot(
            plan, block, refresh_context=refresh
        )
        if screenshot is None:
            screenshot = {
                "capture_status": "omitted_by_unavailable_run",
                "screenshot_required": True,
                "capture_attempted": False,
                "capture_completed": False,
                "capture_failed": False,
                "omitted_by_policy": False,
                "refresh_revision": refresh.get("refresh_revision"),
            }
        attach_screenshot = getattr(self.runtime, "attach_quest_refresh_screenshot", None)
        if not callable(attach_screenshot):
            attach_screenshot = self.runtime.attach_phase6b_screenshot
        await attach_screenshot(int(refresh["refresh_revision"]), screenshot)
        compact.complete(BoundaryStep.SCREENSHOT_CAPTURE_VERIFIED, {
            "capture_status": screenshot.get("capture_status"),
            "capture_completed": screenshot.get("capture_completed"),
            "refresh_revision": refresh.get("refresh_revision"),
        })
        restore_white = getattr(self.runtime, "restore_vr_pure_white", None)
        # G6: the hide is acknowledged by the page once frames with the panel
        # hidden have been rendered; the wait is prepared before the hide is sent
        # so an early acknowledgement cannot be missed.
        hidden_ack_id = evidence_overlay_hidden_ack_id(block.condition_id, refresh.get("refresh_revision"))
        if callable(restore_white):
            await self.runtime.prepare_vr_ack(plan.run_id, hidden_ack_id)
        hide_sent_monotonic_s = self._monotonic_now()
        restored_reached = (
            await restore_white(plan.run_id, ack_condition_id=hidden_ack_id)
            if callable(restore_white) else 0
        )
        if callable(restore_white) and not restored_reached:
            # Fail closed: an overlay that may still be on screen must never
            # run into a retained epoch (re-check).
            self._fail_boundary_vr_unreached(
                compact, block, refresh, BoundaryStep.PURE_WHITE_RESTORED,
                "protocol_evidence_overlay_hide",
            )
        # vr review V1/V2: pure white counts as restored only when the headset has
        # confirmed it (after rendering frames with the panel hidden), so the
        # post-restoration settling below is timed from that confirmation, whether
        # it answered the first hide or a re-sent one.
        overlay_hidden_ack = await self._confirm_evidence_overlay_hidden(
            plan, block, refresh, compact, restore_white, hidden_ack_id,
            hide_sent_monotonic_s=hide_sent_monotonic_s,
        )
        compact.complete(BoundaryStep.PURE_WHITE_RESTORED, {
            "visual_state": "#FFFFFF",
            "vr_clients_reached": restored_reached,
            "evidence_overlay_hidden_ack": overlay_hidden_ack,
            "settling_timed_from": (
                "headset_confirmation_of_the_hide" if overlay_hidden_ack.get("required")
                else "hide_command_sent"
            ),
        })
        try:
            settled_s, topup_sleeps = await self._await_post_restoration_settling(compact)
        except SettlingIncompleteError as exc:
            # The failed boundary still leaves its evidence on file, marked
            # failed, with the readings that judged it (rig abort).
            compact.mark_failed(exc.diagnostics)
            self.protocol_manager.record_manifest_event("quest_refresh_upcoming_epoch_failed", {
                "condition_id": block.condition_id,
                "sequence_index": block.index,
                "refresh_revision": refresh.get("refresh_revision"),
                "failure_step": BoundaryStep.POST_RESTORATION_SETTLED.value,
                "failure": dict(exc.diagnostics),
                "compact_boundary": compact.evidence(),
            })
            raise
        # The overlay show and hide have no applied-ACK. The headset socket is
        # FIFO, so if every command for this Run has been written to the
        # transport, both were handed on (written, NOT confirmed shown on the
        # headset). Otherwise -- still queued or mid-send, or discarded when the
        # headset socket was dropped -- the overlay may still be on screen:
        # fail closed before any marker. Reads
        # bookkeeping only, never awaits; scoped to this attempt. NOTE: this
        # deliberately diverges from the refresh coordinator, which keeps the
        # Run after a page reload: here any headset page of the Run dropped
        # with a command unwritten (even a stale tab) fails the boundary.
        delivery = self._vr_command_delivery(plan.run_id)
        if delivery is not None and delivery["outstanding"] > 0:
            dropped = delivery.get("discarded_at_drop", 0) > 0
            self._fail_boundary_vr_unreached(
                compact, block, refresh, BoundaryStep.POST_RESTORATION_SETTLED,
                "protocol_evidence_overlay_hide",
                reason=(
                    "vr_headset_dropped_with_unwritten_command" if dropped
                    else "vr_command_not_sent_within_settling"
                ),
                extra={
                    **delivery,
                    "written_means": "handed to the headset socket transport, not confirmed shown",
                },
            )
        restored_stamp = next(
            event.monotonic_s for event in compact.events
            if event.step is BoundaryStep.PURE_WHITE_RESTORED
        )
        compact.complete(BoundaryStep.POST_RESTORATION_SETTLED, {
            "minimum_s": compact.policy.post_restoration_minimum_s,
            "observed_s": settled_s,
            "restored_monotonic_s": restored_stamp,
            "settling_topup_sleeps": topup_sleeps,
            "clock_source": compact.clock_source,
            "production_default_changed": False,
            "attempt_frozen_approved_value_applied": main,
            "settling_authority": (
                "attempt_frozen_approved_refresh_stabilization_s"
                if main else "technical_validation_compact_policy"
            ),
        })
        self.protocol_manager.record_manifest_event("quest_refresh_upcoming_epoch_ready", {
            "condition_id": block.condition_id,
            "sequence_index": block.index,
            "refresh_revision": refresh.get("refresh_revision"),
            "verification_status": refresh.get("verification_status"),
            "screenshot_status": screenshot.get("capture_status"),
            "marker_pending": True,
            "compact_boundary": compact.evidence(),
        })
        prepared = {
            **refresh,
            "_compact_boundary": compact,
            "_screenshot_status": screenshot.get("capture_status"),
        }
        self._phase6b_prepared_epochs[block.index] = prepared
        return prepared

    async def _confirm_evidence_overlay_hidden(
        self, plan: ProtocolExecutionPlan, block: ProtocolBlock, refresh: dict,
        compact: CompactEvidenceBoundary, restore_white, ack_id: str,
        *, hide_sent_monotonic_s: float,
    ) -> dict:
        """G6: the headset confirms the evidence panel is hidden before this epoch.

        Waits for the page's acknowledgement of the hide (sent after it has rendered
        frames with the panel hidden); if none comes, the hide is re-sent on the
        visual-ACK path until ``plan.ack_timeout_s``. No acknowledgement, one reporting
        the panel still visible (or no state), or one received from a browser other
        than the refresh's authoritative one fails the boundary closed before any
        marker. Acknowledgements made in-process (emulator, synthetic runtime) carry no
        socket identity and are recorded as such. TV and Main share this path. The
        record goes on the manifest (``vr_evidence_overlay_hidden_before_epoch``) and on
        the boundary's ``pure_white_restored`` step, which Main QC reads.
        """

        if not callable(restore_white):
            # No overlay command on this runtime, so no panel was ever drawn.
            return {"required": False, "reason": "runtime_has_no_evidence_overlay_command"}
        sends = 1
        ack = await self.runtime.wait_for_vr_ack(
            plan.run_id, ack_id, min(0.25, max(0.01, float(plan.ack_timeout_s))),
        )
        if ack is None:
            async def resend_hide(run_id, _block, _plan):
                nonlocal sends
                sends += 1
                return await restore_white(run_id, ack_condition_id=ack_id)

            ack = await self._command_vr_and_wait_ack(
                plan, block, send=resend_hide, ack_condition_id=ack_id,
            )
        received_monotonic_s = self._monotonic_now()
        failure_step = BoundaryStep.PURE_WHITE_RESTORED
        if ack is None:
            self._fail_boundary_vr_unreached(
                compact, block, refresh, failure_step,
                "protocol_evidence_overlay_hide", reason="evidence_overlay_hidden_ack_timeout",
                extra={"ack_condition_id": ack_id, "ack_timeout_s": float(plan.ack_timeout_s), "hide_sends": sends},
                message=(
                    f"The headset did not confirm that the evidence panel was hidden before "
                    f"{block.condition_id}, so that epoch was not recorded. Reload the headset "
                    "page before starting again."
                ),
            )
        expected_browser = refresh.get("browser_session_id")
        socket_identity = "received_from_browser_session_id" in ack
        from_browser = ack.get("received_from_browser_session_id")
        if socket_identity and not expected_browser:
            # eeg-review N1: a socket ACK with no authoritative browser on the refresh cannot
            # be matched to this Run's page; fail closed rather than accept any page.
            self._fail_boundary_vr_unreached(
                compact, block, refresh, failure_step,
                "protocol_evidence_overlay_hide", reason="evidence_overlay_hidden_ack_without_authoritative_browser",
                extra={"ack_condition_id": ack_id, "received_from_browser_session_id": from_browser,
                       "authoritative_browser_session_id": expected_browser},
                message=(
                    f"The confirmation that the evidence panel was hidden before {block.condition_id} "
                    "could not be matched to the headset page running this Run, so that epoch was not "
                    "recorded. Reload the headset page, then start again."
                ),
            )
        if socket_identity and (from_browser is None or from_browser != expected_browser):
            self._fail_boundary_vr_unreached(
                compact, block, refresh, failure_step,
                "protocol_evidence_overlay_hide", reason="evidence_overlay_hidden_ack_from_other_browser",
                extra={"ack_condition_id": ack_id, "received_from_browser_session_id": from_browser,
                       "authoritative_browser_session_id": expected_browser},
                message=(
                    f"The confirmation that the evidence panel was hidden before {block.condition_id} "
                    "came from a different headset page than the one running this Run, so that epoch "
                    "was not recorded. Close other headset pages, reload the headset page, then start again."
                ),
            )
        visible = ack.get("evidence_overlay_visible")
        if visible is not False:
            self._fail_boundary_vr_unreached(
                compact, block, refresh, failure_step,
                "protocol_evidence_overlay_hide",
                reason=(
                    "evidence_overlay_still_visible" if visible is True
                    else "evidence_overlay_hidden_ack_without_state"
                ),
                extra={"ack_condition_id": ack_id, "evidence_overlay_visible": visible},
                message=(
                    f"The headset reported the evidence panel still showing before "
                    f"{block.condition_id}, so that epoch was not recorded. Reload the headset "
                    "page before starting again."
                    if visible is True else
                    f"The headset did not confirm that the evidence panel was hidden before "
                    f"{block.condition_id} (its reply had no panel state), so that epoch was not "
                    "recorded. Reload the headset page before starting again."
                ),
            )
        record = {
            "required": True,
            "condition_id": block.condition_id,
            "sequence_index": block.index,
            "refresh_revision": refresh.get("refresh_revision"),
            "ack_condition_id": ack_id,
            "ack_type": ack.get("type"),
            "ack_semantics": ack.get("ack_semantics"),
            "evidence_overlay_visible": False,
            "ack_origin": "headset_page_socket" if socket_identity else "in_process_emulated_or_synthetic",
            "received_from_browser_session_id": from_browser,
            "hide_sent_monotonic_s": hide_sent_monotonic_s,
            "acknowledged_monotonic_s": received_monotonic_s,
            "hide_to_ack_s": received_monotonic_s - hide_sent_monotonic_s,
            "hide_sends": sends,
            "confirmed_by_resent_hide": sends > 1,
            "page_hidden_applied_ms": ack.get("hidden_applied_page_ms"),
            "page_ack_ms": ack.get("page_monotonic_timestamp"),
            "page_frames_rendered_after_hide": ack.get("frames_rendered_after_hide"),
        }
        self.protocol_manager.record_manifest_event("vr_evidence_overlay_hidden_before_epoch", dict(record))
        return record

    async def _await_post_restoration_settling(
        self, compact: CompactEvidenceBoundary
    ) -> tuple[float, int]:
        """Wait the policy's post-restoration minimum, judged on the boundary clock.

        One wait of the minimum, then -- only if the boundary's own clock still
        reads short of it -- at most ``SETTLING_TOPUP_MAX_SLEEPS`` further waits
        of the remaining time (each at least ``SETTLING_TOPUP_MIN_SLEEP_S``, so a
        millisecond-rounding sleep always makes progress). Returns the observed
        interval and the number of extra waits; raises
        ``SettlingIncompleteError`` (with full diagnostics) if still short.
        """

        boundary_sleep = getattr(self.runtime, "sleep", None)
        if not callable(boundary_sleep):
            boundary_sleep = asyncio.sleep
        await boundary_sleep(compact.policy.post_restoration_minimum_s)
        topup_sleeps = 0
        while topup_sleeps < SETTLING_TOPUP_MAX_SLEEPS:
            remaining = compact.settling_remaining_s()
            if remaining <= SETTLING_TOLERANCE_S:
                break
            await boundary_sleep(max(remaining, SETTLING_TOPUP_MIN_SLEEP_S))
            topup_sleeps += 1
        settled_s = compact.assert_settling_elapsed(settling_topup_sleeps=topup_sleeps)
        return settled_s, topup_sleeps

    async def _prepare_phase6b_upcoming_epoch(
        self,
        plan: ProtocolExecutionPlan,
        block: ProtocolBlock,
        *,
        previous_block: Optional[ProtocolBlock],
    ) -> dict:
        """Compatibility wrapper for technical/nonformal Phase 6B tests."""

        return await self._prepare_refresh_upcoming_epoch(
            plan, block, previous_block=previous_block
        )

    async def _run_block(self, plan: ProtocolExecutionPlan, block: ProtocolBlock) -> None:
        """
        A compatibility wrapper to execute a single block.

        Parameters
        ----------
        plan : ProtocolExecutionPlan
            The overall execution plan.
        block : ProtocolBlock
            The protocol block to execute.
        """
        interval = TimedProtocolInterval(
            interval_type="stimulus_epoch",
            offset_start_s=0.0,
            offset_end_s=float(block.duration_s),
            duration_s=float(block.duration_s),
            block=block,
        )
        self._initialize_timing_qc(plan)
        self._begin_vr_command_scope(plan)
        await self._run_timed_stimulus(plan, interval)

    async def _apply_block_refresh_rate(self, plan: ProtocolExecutionPlan, block: ProtocolBlock) -> None:
        """
        Set the headset display refresh rate for a stimulus block on the hardware
        (setprop debug.oculus.refreshRate). Best-effort: a failure is recorded in
        the manifest but never aborts the run. Records the operator-visible result
        so a run can be audited for whether each condition's rate actually applied.
        """
        rate = getattr(block, "rate_hz", None)
        if not rate:
            return
        try:
            result = await self.runtime.set_vr_refresh_rate(int(rate))
        except Exception as exc:  # pragma: no cover - defensive
            result = {"status": "error", "message": str(exc)}
        self.protocol_manager.record_manifest_event(
            "set_display_refresh_rate",
            {"rate_hz": int(rate), "sequence_index": block.index, "result": _strip_content(result)},
        )

    async def _command_vr_white_before_refresh_verification(
        self, plan: ProtocolExecutionPlan, block: ProtocolBlock
    ) -> dict:
        """Apply WHITE on the page and wait (bounded) for its own acknowledgement.

        The refresh verification requires ``scene_visual_state == "WHITE"`` from
        the page itself. The command is visual-only (the page must not request a
        refresh rate itself; the refresh path owns that). Any failure aborts the
        Run before a verification is requested; nothing is relaxed.
        """

        required = REFRESH_VERIFICATION_REQUIRED_VISUAL_STATE
        named = str(block.visual_state or "").upper()
        if named != required:
            raise ProtocolExecutionError(
                f"vr_white_required_before_refresh_verification: {block.condition_id} "
                f"names visual state {named or 'none'}, the refresh verification requires {required}"
            )
        send_visual = getattr(self.runtime, "send_vr_visual_state", None)
        if not callable(send_visual):
            # Fail closed: the full condition command would let the page or
            # emulator apply the block's rate before the refresh request.
            raise ProtocolExecutionError(
                f"vr_white_only_command_unavailable_before_refresh_verification: the runtime has "
                f"no WHITE-only command for {block.condition_id}; no refresh verification was requested"
            )
        ack = await self._command_vr_and_wait_ack(plan, block, send=send_visual)
        if ack is None:
            raise ProtocolExecutionError(
                f"vr_white_ack_timeout_before_refresh_verification: the headset page did not "
                f"acknowledge {required} for {block.condition_id} within {float(plan.ack_timeout_s)} s; "
                "no refresh verification was requested"
            )
        acknowledged = str(ack.get("visual_state") or "").upper()
        if acknowledged != required:
            raise ProtocolExecutionError(
                f"vr_white_ack_state_mismatch_before_refresh_verification: the headset page "
                f"acknowledged {acknowledged or 'no visual state'} for {block.condition_id}, "
                f"not {required}; no refresh verification was requested"
            )
        self.protocol_manager.record_manifest_event("vr_white_applied_before_refresh_verification", {
            "condition_id": block.condition_id,
            "sequence_index": block.index,
            "visual_state": acknowledged,
            "ack_type": ack.get("type"),
            "ack_semantics": ack.get("ack_semantics"),
        })
        return ack

    async def _command_vr_and_wait_ack(
        self, plan: ProtocolExecutionPlan, block: ProtocolBlock, *, send=None,
        ack_condition_id: Optional[str] = None,
    ) -> Optional[dict]:
        """
        Commands the VR headset to change state and waits for an acknowledgment.

        Parameters
        ----------
        plan : ProtocolExecutionPlan
            The overall execution plan.
        block : ProtocolBlock
            The specific protocol block to trigger on the headset.
        send : callable, optional
            The runtime command to (re)send; defaults to ``send_vr_condition``.
        ack_condition_id : str, optional
            The acknowledgement id to wait for; defaults to the block's condition id
            (G6 waits for the evidence-panel hide under its own id).

        Returns
        -------
        dict | None
            The acknowledgment payload if successful, or None if timed out.
        """
        send = send or self.runtime.send_vr_condition
        ack_id = ack_condition_id or block.condition_id
        await self.runtime.prepare_vr_ack(plan.run_id, ack_id)
        deadline = asyncio.get_running_loop().time() + max(0.1, float(plan.ack_timeout_s))
        self._status = self._status_patch(phase="waiting_vr_ack", vr_ack_status="pending")
        
        # Loop to retry sending the condition in case the headset missed it
        while True:
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                self._status = self._status_patch(vr_ack_status="timeout")
                return None
            await send(plan.run_id, block, plan)
            ack = await self.runtime.wait_for_vr_ack(plan.run_id, ack_id, min(0.25, remaining))
            if ack is not None:
                self._status = self._status_patch(vr_ack_status="acknowledged")
                return ack

    def _record_manifest_event_held(self, event_type: str, payload: dict) -> None:
        """record_manifest_event_held on managers that have it, else the ordinary call.

        Looked up on the class, like ``_manifest_write_deferred``, so test doubles
        and auto-attribute mocks keep their ``record_manifest_event`` behaviour."""

        manager = self.protocol_manager
        if callable(getattr(type(manager), "record_manifest_event_held", None)):
            manager.record_manifest_event_held(event_type, payload)
        else:
            manager.record_manifest_event(event_type, payload)

    def _flush_held_manifest_write(self) -> None:
        manager = self.protocol_manager
        if callable(getattr(type(manager), "flush_held_manifest_write", None)):
            manager.flush_held_manifest_write()

    def _manifest_write_deferred(self):
        """The protocol manager's deferred_manifest_write span, or a no-op.

        Test doubles and older managers without the span keep writing
        immediately, exactly as before. The method is looked up on the class,
        so an auto-attribute mock is never used as a (exception-swallowing)
        context manager."""

        manager = self.protocol_manager
        if callable(getattr(type(manager), "deferred_manifest_write", None)):
            return manager.deferred_manifest_write()
        return contextlib.nullcontext()

    def _push_protocol_marker(self, marker_type: str, plan: ProtocolExecutionPlan, extra_payload: dict) -> float:
        """
        Pushes a complex JSON payload string to the LSL board for synchronization.

        Parameters
        ----------
        marker_type : str
            The type prefix for the marker (e.g., 'PROTOCOL_START').
        plan : ProtocolExecutionPlan
            The active plan, providing context data for the marker.
        extra_payload : dict
            Specific details about the event.
        """
        payload = {
            # Retain the existing rich-marker wire envelope for compatibility;
            # the linked authoritative boundary record is host_condition_event.v2.
            "marker_schema": "h1_compact_v1",
            "hypothesis_name": plan.hypothesis_name,
            "run_id": plan.run_id,
            "session_id": plan.run_id,
            "headset_model": plan.headset_model,
            "vr_backend": plan.vr_backend,
            "prng_seed": plan.prng_seed,
            "prng_algorithm": plan.prng_algorithm,
            "sequence_file": "stimulus_sequence.json",
            "sequence_hash": sequence_payload_hash(
                [block.rate_hz for block in plan.blocks]
                if self._phase7a1_enabled(plan)
                else plan.sequence()
            ),
            **extra_payload,
        }
        marker = f"{marker_type}:{json.dumps(payload, separators=(',', ':'))}"
        ts = self.board_manager.push_marker(marker)
        try:
            self._last_marker_lsl = float(ts)
        except (TypeError, ValueError):
            pass
        try:
            return float(ts)
        except (TypeError, ValueError):
            return 0.0

    def _push_exact_marker(self, marker: str) -> float:
        """
        Pushes an exact marker string to the LSL board.

        Parameters
        ----------
        marker : str
            The marker string to emit without JSON payload decoration.

        Returns
        -------
        float
            The LSL timestamp returned by the board manager, if available.
        """
        ts = self.board_manager.push_marker(str(marker))
        try:
            self._last_marker_lsl = float(ts)
        except (TypeError, ValueError):
            pass
        try:
            return float(ts)
        except (TypeError, ValueError):
            return 0.0

    def _begin_vr_command_scope(self, plan: ProtocolExecutionPlan) -> None:
        """Fresh headset-command bookkeeping for this attempt.

        This conductor runs one attempt at a time and calls this at its start,
        before any headset command, so no attempt is active for the run_id."""
        begin = getattr(type(self.runtime), "begin_vr_command_scope", None)
        if callable(begin):
            self.runtime.begin_vr_command_scope(plan.run_id)

    def _vr_command_delivery(self, run_id: str) -> Optional[dict]:
        """The runtime's headset-command delivery bookkeeping, or None if it has none.

        Looked up on the class so test doubles without it are unaffected."""
        runtime = self.runtime
        delivery = getattr(type(runtime), "vr_command_delivery", None)
        if callable(delivery):
            return dict(runtime.vr_command_delivery(run_id))
        pending = getattr(type(runtime), "vr_command_pending", None)
        if callable(pending):
            return {"outstanding": int(bool(runtime.vr_command_pending(run_id))),
                    "discarded_at_drop": 0}
        return None

    def _fail_boundary_vr_unreached(
        self, compact, block, refresh: dict, step, command: str,
        reason: str = "vr_command_reached_no_client", extra: Optional[dict] = None,
        message: Optional[str] = None,
    ) -> None:
        """A boundary VR command did not reach the headset page: record and abort.

        ``vr_command_reached_no_client``: the live runtime counts headset
        clients the command was queued for (the emulator counts itself), so 0
        means no headset page is registered under this Run (never registered,
        or dropped). ``vr_command_not_sent_within_settling``: when settling
        ends it is still queued or mid-send (not yet written to the transport).
        ``vr_headset_dropped_with_unwritten_command``: the headset socket was
        dropped with it unwritten."""

        diagnostics = {"reason": reason, "command": command, **(extra or {})}
        if reason == "vr_command_reached_no_client":
            diagnostics["vr_clients_reached"] = 0
        compact.mark_failed(diagnostics)
        self.protocol_manager.record_manifest_event("quest_refresh_upcoming_epoch_failed", {
            "condition_id": block.condition_id,
            "sequence_index": block.index,
            "refresh_revision": refresh.get("refresh_revision"),
            "failure_step": step.value,
            "failure": diagnostics,
            "compact_boundary": compact.evidence(),
        })
        raise ProtocolExecutionError(message or (
            f"{command} did not reach the headset page for {block.condition_id} "
            f"({reason}): reload the headset page before starting again"
        ))

    def _status_message(self) -> dict:
        # Top-level snapshot only: nested values are shared, which is fine for a
        # display-only message whose nested parts _status_patch replaces rather
        # than mutates; the runtime serialises it before the call returns.
        return {
            "type": "protocol_status",
            "protocol": self.protocol_manager.status(),
            "conductor": self.status(),
            "operator_gate": self.gate_manager.status() if self.gate_manager is not None else {"active": False},
        }

    async def _broadcast_status(self) -> None:
        """
        Queue a protocol_status message for connected operator clients.

        Never waits for a socket: the live runtime's WSClientManager only
        enqueues (per-client queues and sender tasks), so this is safe between
        timing markers.
        """
        if self.runtime is None:
            return
        try:
            await self._send_broadcast(self._status_message())
        except Exception as exc:
            # Display is secondary: a status message that cannot be built or
            # queued is logged, never raised into the timed sequence. First
            # failure with its traceback; then at most one line per interval.
            now = time.monotonic()
            last = getattr(self, "_status_failure_logged_at", None)
            if last is not None and now - last < STATUS_FAILURE_LOG_INTERVAL_S:
                self._status_failures_suppressed = getattr(
                    self, "_status_failures_suppressed", 0) + 1
                return
            suppressed = getattr(self, "_status_failures_suppressed", 0)
            self._status_failure_logged_at = now
            self._status_failures_suppressed = 0
            logger.error(
                "protocol_status broadcast failed: %s: %s%s", type(exc).__name__, exc,
                f" ({suppressed} similar suppressed)" if suppressed else "",
                exc_info=last is None,
            )

    async def _send_broadcast(self, message: dict) -> None:
        # Operator-only traffic skips VR sockets where the runtime supports it
        # (looked up on the class, so test doubles keep broadcast_event).
        operator = getattr(type(self.runtime), "broadcast_operator_event", None)
        if callable(operator):
            await self.runtime.broadcast_operator_event(message)
        else:
            await self.runtime.broadcast_event(message)

    async def _sleep_until(self, deadline_monotonic: Optional[float]) -> None:
        """
        Precision sleep until a specific monotonic time is reached.

        Parameters
        ----------
        deadline_monotonic : float | None
            The target timestamp to wake up.
        """
        if deadline_monotonic is None:
            return
        while True:
            remaining = float(deadline_monotonic) - self._monotonic_now()
            if remaining <= 0:
                return
            if self._deadline_sleep is None:
                await asyncio.sleep(remaining)
            else:
                await self._deadline_sleep(remaining)

    def _monotonic_now(self) -> float:
        """Return the injected test clock or the running loop's real monotonic clock."""

        if self._monotonic_clock is not None:
            return float(self._monotonic_clock())
        return float(asyncio.get_running_loop().time())

    def _monotonic_clock_source(self) -> str:
        """Name the clock ``_monotonic_now`` reads, for boundary diagnostics.

        On the live server this is ``event_loop:uvloop.Loop.time`` -- a
        whole-millisecond clock -- under ``uvicorn[standard]``.
        """

        if self._monotonic_clock is not None:
            clock = self._monotonic_clock
            name = getattr(clock, "__qualname__", None) or type(clock).__qualname__
            module = getattr(clock, "__module__", None) or type(clock).__module__
            return f"injected:{module}.{name}"
        loop = asyncio.get_running_loop()
        return f"event_loop:{type(loop).__module__}.{type(loop).__qualname__}.time"

    def _initialize_timing_qc(self, plan: ProtocolExecutionPlan) -> None:
        """
        Sets up the timing QC structures for a new plan execution.

        Parameters
        ----------
        plan : ProtocolExecutionPlan
            The new plan.
        """
        self._timing_qc_rows = []
        self._timing_qc_anchor_monotonic = None
        self._timing_qc_schedule_shift_s = 0.0
        self._timing_qc_planned_duration_s = _planned_timed_sequence_duration_s(plan)
        # settling levels come from the Run's own attempt-frozen approved
        # settling duration (plan.design); a Main/TV Run without one fails closed here:
        # the Run aborts before RUN_START or any timed interval (abort markers only).
        self._timing_qc_levels = None
        self._timing_qc_levels = TimingQcLevels.from_design(plan.design)
        self._status = self._status_patch(
            timing_qc=build_timing_qc_summary(
                [],
                planned_duration_s=self._timing_qc_planned_duration_s,
                levels=self._timing_qc_levels,
            ),
        )

    def _scheduled_monotonic(self, offset_s: float) -> Optional[float]:
        """
        Converts a relative offset in seconds to an absolute monotonic timestamp.

        Parameters
        ----------
        offset_s : float
            The offset in seconds.

        Returns
        -------
        float | None
            The computed timestamp, or None if the anchor hasn't been set.
        """
        if self._timing_qc_anchor_monotonic is None:
            return None
        return (
            float(self._timing_qc_anchor_monotonic)
            + float(offset_s)
            + float(self._timing_qc_schedule_shift_s)
        )

    def _timing_qc_summary(self, *, current_interval: Optional[dict] = None) -> dict:
        """
        Returns a fresh timing summary payload.

        Parameters
        ----------
        current_interval : dict | None, optional
            Data about the interval currently running, by default None.

        Returns
        -------
        dict
            The structured summary dictionary.
        """
        return build_timing_qc_summary(
            list(self._timing_qc_rows),
            planned_duration_s=self._timing_qc_planned_duration_s,
            current_interval=current_interval,
            levels=self._timing_qc_levels,
        )

    def _current_interval_payload(
        self,
        interval: TimedProtocolInterval,
        *,
        scheduled_start: Optional[float],
        scheduled_end: Optional[float],
        actual_start: Optional[float] = None,
        actual_end: Optional[float] = None,
        state: str,
        qc_level: Optional[str] = None,
    ) -> dict:
        """
        Generates a payload describing the status of a specific interval.

        Parameters
        ----------
        interval : TimedProtocolInterval
            The interval being described.
        scheduled_start : float | None
            The target start time.
        scheduled_end : float | None
            The target end time.
        actual_start : float | None, optional
            The actual start time, by default None.
        actual_end : float | None, optional
            The actual end time, by default None.
        state : str
            The execution state (e.g., 'running', 'complete').
        qc_level : str | None, optional
            The derived QC level if it's complete, by default None.

        Returns
        -------
        dict
            The payload dictionary.
        """
        block = interval.block
        next_block = interval.next_block
        interval_visual_state = self._timing_interval_visual_state(interval)
        payload = {
            "state": state,
            "interval_type": interval.interval_type,
            "sequence_index": interval.sequence_index,
            "boundary_index": interval.boundary_index,
            "condition_id": block.condition_id if block is not None and interval.interval_type in {"stimulus_epoch", "filter_isolation_guard"} else None,
            "visual_state": interval_visual_state,
            "rate_hz": block.rate_hz if block is not None and interval.interval_type in {"stimulus_epoch", "filter_isolation_guard"} else None,
            "from_rate_hz": block.rate_hz if block is not None and interval.interval_type == "refresh_stabilization" else None,
            "to_rate_hz": next_block.rate_hz if next_block is not None else None,
            "scheduled_start_monotonic": _round_optional(scheduled_start),
            "scheduled_end_monotonic": _round_optional(scheduled_end),
            "actual_start_monotonic": _round_optional(actual_start),
            "actual_end_monotonic": _round_optional(actual_end),
            "start_lateness_ms": _round_optional((actual_start - scheduled_start) * 1000.0) if actual_start is not None and scheduled_start is not None else None,
            "end_lateness_ms": _round_optional((actual_end - scheduled_end) * 1000.0) if actual_end is not None and scheduled_end is not None else None,
            "duration_error_ms": (
                _round_optional(((actual_end - actual_start) - (scheduled_end - scheduled_start)) * 1000.0)
                if actual_start is not None and actual_end is not None and scheduled_start is not None and scheduled_end is not None
                else None
            ),
            "qc_level": qc_level,
        }
        return {key: value for key, value in payload.items() if value is not None}

    def _record_timing_qc_interval(
        self,
        interval: TimedProtocolInterval,
        *,
        scheduled_start: float,
        scheduled_end: float,
        actual_start: float,
        actual_end: float,
    ) -> dict:
        """
        Calculates and stores the QC fidelity details for a completed interval.

        Parameters
        ----------
        interval : TimedProtocolInterval
            The completed interval.
        scheduled_start : float
            Target start time.
        scheduled_end : float
            Target end time.
        actual_start : float
            Realized start time.
        actual_end : float
            Realized end time.

        Returns
        -------
        dict
            The resulting QC record.
        """
        block = interval.block
        next_block = interval.next_block
        scheduled_duration_s = max(0.0, float(scheduled_end) - float(scheduled_start))
        actual_duration_s = max(0.0, float(actual_end) - float(actual_start))
        
        # Cumulative error allows us to track if timing is drifting systematically
        cumulative_ms = (float(actual_end) - float(scheduled_end)) * 1000.0
        duration_error_ms = (actual_duration_s - scheduled_duration_s) * 1000.0
        
        interval_visual_state = self._timing_interval_visual_state(interval)
        row = {
            "schema": TIMING_QC_SCHEMA,
            "interval_type": interval.interval_type,
            "sequence_index": interval.sequence_index,
            "boundary_index": interval.boundary_index,
            "condition_id": block.condition_id if block is not None and interval.interval_type in {"stimulus_epoch", "filter_isolation_guard"} else None,
            "visual_state": interval_visual_state,
            "rate_hz": block.rate_hz if block is not None and interval.interval_type in {"stimulus_epoch", "filter_isolation_guard"} else None,
            "from_rate_hz": block.rate_hz if block is not None and interval.interval_type == "refresh_stabilization" else None,
            "to_rate_hz": next_block.rate_hz if next_block is not None else None,
            "scheduled_start_monotonic": round(float(scheduled_start), 6),
            "scheduled_end_monotonic": round(float(scheduled_end), 6),
            "actual_start_monotonic": round(float(actual_start), 6),
            "actual_end_monotonic": round(float(actual_end), 6),
            "scheduled_duration_s": round(scheduled_duration_s, 6),
            "actual_duration_s": round(actual_duration_s, 6),
            "start_lateness_ms": round((float(actual_start) - float(scheduled_start)) * 1000.0, 3),
            "end_lateness_ms": round((float(actual_end) - float(scheduled_end)) * 1000.0, 3),
            "duration_error_ms": round(duration_error_ms, 3),
            "cumulative_sequence_error_ms": round(cumulative_ms, 3),
        }
        levels = self._timing_qc_levels
        if levels is None:
            # Fail closed: an interval is never rated before the Run's levels are set.
            raise ProtocolExecutionError(
                "timing_qc_levels_absent: timing QC levels were not initialised for this Run"
            )
        warning_ms, critical_ms = levels.thresholds_for(interval.interval_type)
        row["qc_warning_threshold_ms"] = warning_ms
        row["qc_critical_threshold_ms"] = critical_ms
        row["qc_level"] = timing_qc_level(
            row["duration_error_ms"],
            cumulative_sequence_error_ms=row["cumulative_sequence_error_ms"],
            interval_type=interval.interval_type,
            levels=levels,
        )
        self._timing_qc_rows.append(row)
        summary = self._timing_qc_summary(current_interval=None)
        
        # Propagate the QC record back up to the protocol manager
        if hasattr(self.protocol_manager, "record_timing_qc_interval"):
            self.protocol_manager.record_timing_qc_interval(row, summary)
        return row

    def _timing_interval_visual_state(
        self, interval: TimedProtocolInterval
    ) -> str:
        """Project the visual state owned by the interval execution path."""

        if interval.interval_type == "stimulus_epoch" and interval.block is not None:
            return str(interval.block.visual_state)
        if interval.interval_type in {"filter_isolation_guard", "refresh_stabilization"}:
            # Every boundary is the managed WHITE boundary (P10: the non-managed
            # BLACK boundary is removed and refused before it can run).
            return "WHITE"
        # Baselines run with the headset asleep and the page blacked out.
        return "BLACK"

    def _status_patch(self, **patch) -> dict:
        """
        Utility to create a merged status dictionary.

        Parameters
        ----------
        **patch : keyword arguments
            Fields to update in the existing status.

        Returns
        -------
        dict
            The new status dict.
        """
        status = dict(self._status) if self._status else self._idle_status()
        status.update(patch)
        if self._plan is not None:
            status.setdefault("planned_blocks", self._plan.planned_blocks)
        return status

    @staticmethod
    def _idle_status() -> dict:
        """
        Provides a baseline empty status.

        Returns
        -------
        dict
            An idle status representation.
        """
        return {
            "phase": "idle",
            "current_block": None,
            "planned_blocks": 0,
            "last_event": None,
            "abort_reason": None,
            "vr_ack_status": "idle",
            "adb_stabilization_active": False,
            "refresh_stabilization_active": False,
            "timing_qc": build_timing_qc_summary([]),
        }

