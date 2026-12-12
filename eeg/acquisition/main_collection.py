"""Durable, server-owned orchestration for Experiment 1 Main collection."""

from __future__ import annotations

import asyncio
import functools
import json
import logging
import os
import re
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Awaitable, Callable, Optional, Protocol

from eeg import campaign_auto_retry as car
from eeg import headset_health_log
from eeg.acquisition.attempts import AttemptRegistry
from eeg.acquisition.io import atomic_write_json
from eeg.operational_notifications import NotificationEvent
from eeg.rail_detection import RAIL_DETECTION_POLICY_ID, RAILED_UV_THRESHOLD
from eeg.run_count import main_slot_pool_count, validate_main_planned_run_count


CONTROLLER_SCHEMA = "experiment1_main_collection_controller.v1"
CONTROLLER_POLICY_ID = "experiment1.main_collection.fail_closed.v1"
EVENT_SCHEMA = "experiment1_main_collection_event.v1"
MAIN_COLLECTION_PROCESS_MODEL = "SINGLE_PROCESS_ENFORCED"
ACTIVE_STATES = frozenset(
    {
        "starting",
        "preflight_impedance",
        "acquiring",
        "postflight_impedance",
        "awaiting_sd",
        "running_operational_qc",
        "accepting",
        "advancing",
        "stop_requested",
    }
)
#: controller states that mean a Run is in progress (the executor's phases
#: between a slot's start and its outcome), plus a pending Stop. The between-Runs
#: states ``starting`` and ``advancing`` are deliberately absent: the headset health
#: reading is taken there, by the loop task, before the next Run is started.
RUN_IN_PROGRESS_STATES = frozenset(
    {
        "preflight_impedance",
        "acquiring",
        "postflight_impedance",
        "awaiting_sd",
        "running_operational_qc",
        "accepting",
        "stop_requested",
    }
)
#: a headset health reading refused because an automatic recovery (which may
#: reconnect the board) is still running; recorded as a ``refused`` line, no ADB traffic.
HEADSET_HEALTH_REFUSED_RECOVERY_ACTIVE = "recovery_active"
#: how long the between-Runs reading waits for a finishing recovery task.
HEADSET_HEALTH_RECOVERY_WAIT_S = 30.0
#: "Stop this Run now" and "Pause after this pair"
#: replace "Pause after this Run" (shared codes, ``eeg.campaign_auto_retry``). Operator actions,
#: never failures. A saved pause may still carry the legacy pause-after-Run code.
OPERATOR_STOPPED_RUN_REASON_CODE = car.OPERATOR_STOPPED_RUN_REASON_CODE
#: pm339 Q8/Q9: Stop while an automatic retry was waiting (the same text as technical
#: validation, ``eeg.campaign.OPERATOR_STOP_WHILE_WAITING_TEXT``).
OPERATOR_STOP_WHILE_WAITING_TEXT = car.OPERATOR_STOP_WHILE_WAITING_TEXT
OPERATOR_STOPPED_ABORT_REASON = car.OPERATOR_STOPPED_ABORT_REASON
PAUSE_AFTER_PAIR_REASON_CODE = car.PAUSE_AFTER_PAIR_REASON_CODE
_OPERATOR_PAUSE_REASON_CODES = frozenset({PAUSE_AFTER_PAIR_REASON_CODE, car.LEGACY_PAUSE_AFTER_RUN_REASON_CODE})
#: The attempt statuses at which a Main Run is safely acquired (a Stop landing then ended nothing).
_SAFELY_ACQUIRED = AttemptRegistry.MAIN_SAFELY_ACQUIRED_STATUSES


class MainStopRunRefused(RuntimeError):
    """"Stop this Run now" was refused because no Main Run is running; nothing was stopped."""

    reason_code = "stop_run_not_running"
PAIR_RESTART_FAILED_REASON_CODE = "pair_restart_failed"
PAIR_RESTART_ANALYSIS_STARTED_REASON_CODE = "pair_restart_refused_analysis_started"
PAIR_RESTART_RECORD_INCOMPLETE_REASON_CODE = "pair_restart_record_incomplete"


class _PairRestartBlocked(Exception):
    """The pair interruption rule could not be applied: the collection stays paused (fail closed)."""

    def __init__(self, reason_code: str, reason: str, next_action: str) -> None:
        super().__init__(reason)
        self.reason_code, self.reason, self.next_action = reason_code, reason, next_action

    @classmethod
    def failed(cls) -> "_PairRestartBlocked":
        return cls(
            PAIR_RESTART_FAILED_REASON_CODE,
            "The pair could not be restarted, so the collection stays paused. Resume again, or press Stop.",
            "continue_full_auto",
        )

    @classmethod
    def record_incomplete(cls) -> "_PairRestartBlocked":
        return cls(
            PAIR_RESTART_RECORD_INCOMPLETE_REASON_CODE,
            "The pair was restarted but its record is incomplete, so the collection stays paused. Resume again: "
            "the record is completed first.",
            "continue_full_auto",
        )

    @classmethod
    def analysis_started(cls) -> "_PairRestartBlocked":
        return cls(
            PAIR_RESTART_ANALYSIS_STARTED_REASON_CODE,
            "The statistical analysis has already started, so this pair can no longer be recorded again and "
            "its second Run is not recorded on its own. The collection stays paused.",
            "resolve_analysis_started_then_continue",
        )


PAUSED_STATES = frozenset(
    {"paused_by_operator", "paused_by_gate", "restart_recovery_required", "failed_internal"}
)
#: End on a paused Main collection (operator) the collection is
#: FINISHED. Terminal: no Resume, Re-arm, Continue or Start continues it. Accepted Runs
#: are kept and nothing is deleted; the study phase is not changed.
ENDED_STATE = "collection_ended"
#: D-157 (Option 1, pm302): the complete states a TEST-MODE collection may also be ended from
#: (all planned Runs acquired, cards still to come, or the collection complete). A real Main
#: collection that is complete is never ended or restarted (preregistration line 111).
COMPLETE_STATES = frozenset({"acquisition_complete_deferred_reconciliation", "collection_complete"})
MAIN_COLLECTION_ENDED_REASON_CODE = "main_collection_ended"
COLLECTION_END_SCHEMA = "experiment1_main_collection_end.v1"


class MainCollectionEndRefused(RuntimeError):
    """End was refused (a Run is in progress, or nothing is paused); nothing changed."""

    def __init__(self, reason_code: str, reason: str) -> None:
        super().__init__(reason)
        self.reason_code = reason_code


class MainCollectionEndedError(RuntimeError):
    """The Main collection was ended: it is finished and is never continued or restarted."""

    reason_code = MAIN_COLLECTION_ENDED_REASON_CODE


def main_collection_ended_text(accepted_count: int, planned_count: int | None = None) -> str:
    """``planned_count``: the Main planned Run count (PM pm162; 24 when not given). With
    fewer accepted Runs than planned the collection stays unanalysable (Q7), and says so."""

    planned = main_slot_pool_count() if planned_count is None else int(planned_count)
    accepted = int(accepted_count)
    text = (
        f"Main collection ended: finished with {accepted} of {planned} Runs accepted. "
        "An ended collection cannot be resumed, continued or started again. "
        "The accepted Runs are kept."
    )
    if accepted < planned:
        text += (
            f" Planned {planned} Runs, collected {accepted}; "
            f"the analysis needs all {planned} planned Runs."
        )
    return text


def _planned_or_none(value) -> int | None:
    try:
        return validate_main_planned_run_count(value)
    except ValueError:
        return None


_MAX_EVENTS = 2048
#: Review: automatic-retry outcomes that leave the pause for a person (notified).
_GAVE_UP_OUTCOMES = frozenset({
    "exhausted", "not_retried", "needs_human", "stopped_contact_qc_failure",
    # the two retry stops also leave the pause for a person.
    car.SAME_FAILURE_TWICE, car.RETRY_TIME_LIMIT_REACHED,
})
logger = logging.getLogger("eeg.acquisition.main_collection")

#: Main pause codes never retried automatically, on top of the shared
#: ``NEVER_RETRIED_PAUSE_CODES``: a live-rail trip/presence (needs re-gel), any latched
#: terminal stop, an internal failure, a restart-recovery state and the pair-repeat rule.
MAIN_NEVER_RETRIED_PAUSE_CODES = car.NEVER_RETRIED_PAUSE_CODES | frozenset({
    "live_wireless_rail_detected",
    "live_wireless_rail_present",
    "live_wireless_rail_state_unavailable",
    "terminal_stop_requested",
    "unexpected_internal_exception",
    "server_restart_during_active_collection",
    "own_boundary_scan_failed_repeat_pair",
})
#: (operator) Main may continue across a reconnect. The exclusion
#: of a stream loss (and of a reconnect after a failed board recovery) from Main scheduling
#: is gone: the recovery reconnects and runs the between-sittings contact check
#: exactly as for technical validation -- INFORMATION ONLY since was amended (human
#: researcher: "it should be only information not blocking anything. pre-run
#: test will validate contacts") recorded ``blocking: False``, it never stops the resume.
#: A Run's own contact failure naming channels is still never retried
#: (``car.is_contact_qc_failure`` below, and the recovery's failed-Arm contact verdict).
#: The pause code of a Run the system (not the operator) aborted, carrying the
#: attempt's own abort reason (so its cause can be classified and retried).
SYSTEM_ABORT_REASON_CODE = "run_aborted"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


_SD_CLOSE_FILE_CLOSED_UNCONFIRMED = frozenset(
    {"closed_reply_lost", "closed_no_open_file_after_recovery"}
)


def validate_inter_run_default_mode_fence(evidence: dict | None) -> dict:
    """Validate the frozen stopped-boundary evidence chain without I/O."""

    result = {
        "schema_version": "experiment1_cyton_inter_run_fence.v1",
        "passed": False,
        "reason_code": "inter_run_fence_evidence_absent",
    }
    if not isinstance(evidence, dict):
        return result
    result["evidence"] = json.loads(json.dumps(evidence))
    predicates = (
        ("previous_j_confirmed", "prior_cyton_sd_close_not_confirmed"),
        ("previous_default_restore_ack_exact", "prior_cyton_default_restore_not_exact"),
        ("next_stream_stop_confirmed", "next_cyton_stream_stop_not_confirmed"),
        ("next_host_buffer_drain_confirmed", "next_cyton_host_drain_not_confirmed"),
        ("marker_set_acknowledgement_exact", "next_cyton_marker_set_not_exact"),
        ("sd_open_acknowledgement_exact", "next_cyton_sd_open_not_exact"),
        ("stream_restart_confirmed", "next_cyton_stream_restart_not_confirmed"),
    )
    for field, reason in predicates:
        if (
            field == "previous_j_confirmed"
            and evidence.get("previous_j_outcome") in _SD_CLOSE_FILE_CLOSED_UNCONFIRMED
        ):
            # the file is closed but its `j` reply was never seen; the
            # predecessor check already required a recovered second `j`.
            continue
        if evidence.get(field) is not True:
            result["reason_code"] = reason
            return result
    if evidence.get("pre_marker_mode_query") != "default":
        result["reason_code"] = "next_cyton_pre_marker_mode_not_default"
        return result
    if evidence.get("post_marker_mode_query") != "marker":
        result["reason_code"] = "next_cyton_marker_mode_not_verified"
        return result
    filenames = evidence.get("sd_open_filenames")
    if (
        not isinstance(filenames, list)
        or len(filenames) != 1
        or re.fullmatch(r"OBCI_[0-9A-F]{2}\.TXT", str(filenames[0])) is None
    ):
        result["reason_code"] = "next_cyton_sd_filename_acknowledgement_invalid"
        return result
    result.update(passed=True, reason_code="inter_run_default_mode_fence_passed")
    return result


class MainCollectionGateError(RuntimeError):
    """One backend-owned pre-reservation gate did not pass."""

    def __init__(self, reason_code: str, reason: str, next_action: str) -> None:
        self.reason_code = str(reason_code)
        self.reason = str(reason)
        self.next_action = str(next_action)
        super().__init__(self.reason)


def enforce_main_collection_single_process(environ: dict | None = None) -> dict:
    """Fail fast when a supported deployment requests multiple workers."""

    values = os.environ if environ is None else environ
    configured = []
    for name in ("EEG_BACKEND_WORKERS", "WEB_CONCURRENCY", "UVICORN_WORKERS"):
        raw = values.get(name)
        if raw is None or not str(raw).strip():
            continue
        try:
            count = int(str(raw).strip())
        except ValueError as exc:
            raise RuntimeError(f"{name} must be the integer 1 for Main collection") from exc
        configured.append((name, count))
    invalid = [(name, count) for name, count in configured if count != 1]
    if invalid:
        settings = ", ".join(f"{name}={count}" for name, count in invalid)
        raise RuntimeError(
            "Experiment 1 Main collection requires exactly one backend worker; "
            f"unsupported deployment setting: {settings}"
        )
    return {
        "process_model": MAIN_COLLECTION_PROCESS_MODEL,
        "required_backend_workers": 1,
        "configured_worker_settings": dict(configured),
    }


class MainCollectionExecutor(Protocol):
    async def authority_status(self) -> dict: ...

    async def execute_slot(
        self,
        slot: int,
        stop_requested: asyncio.Event,
        phase_changed: Callable[[str, dict | None], Awaitable[None]],
    ) -> dict: ...

    async def abort_current(self, reason: str) -> dict: ...

    async def reconcile_restart(self, state: dict, invocation_reason: str) -> dict: ...

    def invalidate_boundary(self, reason: str) -> None:
        """End boundary-contact scan sharing (``boundary_contact.invalidate``).

        B3
        mirrors ``eeg.campaign.CampaignExecutor.invalidate_boundary`` -- the
        hardware-system-test orchestrator already calls this on every pause,
        reconnect and restart ("every pause ends sharing"); the Main path
        never did, so a Main Run could silently run on a contact scan taken
        before an unrelated disruption. Optional in practice: a caller that
        never wires this (older tests, or a caller with no boundary-contact
        base_dir to offer) keeps working unchanged -- see
        ``CallbackMainCollectionExecutor.invalidate_boundary``.
        """
        ...

    async def release_held_stream(self) -> dict | None:
        """Release a stream a completed Run left running for the next Run (PM pm165).

        Optional: the controller calls it only when the executor offers it, on every
        exit of the collection loop and at End; None when nothing was held.
        """
        ...


class CallbackMainCollectionExecutor:
    """Composition adapter used to orchestrate existing application authorities."""

    def __init__(
        self,
        *,
        authority_status,
        execute_slot,
        abort_current,
        reconcile_restart,
        invalidate_boundary=None,
        restart_interrupted_pair=None,
        boundary_block=None,
        release_held_stream=None,
        hold_stream_for_pause=None,
        stream_hold_status=None,
        eeg_off_after_stream_loss=None,
    ):
        self._eeg_off_after_stream_loss = eeg_off_after_stream_loss
        self._release_held_stream = release_held_stream
        self._hold_stream_for_pause = hold_stream_for_pause
        self._stream_hold_status = stream_hold_status
        self._restart_interrupted_pair = restart_interrupted_pair
        self._boundary_block = boundary_block
        self._authority_status = authority_status
        self._execute_slot = execute_slot
        self._abort_current = abort_current
        self._reconcile_restart = reconcile_restart
        self._invalidate_boundary = invalidate_boundary

    async def authority_status(self) -> dict:
        return await self._authority_status()

    async def execute_slot(self, slot, stop_requested, phase_changed) -> dict:
        return await self._execute_slot(slot, stop_requested, phase_changed)

    async def abort_current(self, reason: str) -> dict:
        return await self._abort_current(reason)

    async def reconcile_restart(self, state: dict, invocation_reason: str) -> dict:
        return await self._reconcile_restart(state, invocation_reason)

    async def release_held_stream(self, reason: str | None = None) -> dict | None:
        """Release the stream a completed Main Run left running for the next Run
        (PM pm165, "Keep stream like TV"; the model is
        ``eeg.routes_campaign.LiveCampaignExecutor.release_between_runs``). None
        when nothing was held or no releaser is wired (older callers)."""

        if self._release_held_stream is None:
            return None
        return await car.call_releaser(self._release_held_stream, reason)

    async def eeg_off_after_stream_loss(self) -> None:
        """pm343: EEG Off after the automatic retry gave up on a stream loss (plan A1's
        one release, ``eeg.app_runtime.state.release_eeg_after_stream_loss``). Nothing
        when not wired."""

        if self._eeg_off_after_stream_loss is not None:
            await self._eeg_off_after_stream_loss()

    def hold_stream_for_pause(self, *, sleep=None, clock=None):
        """D-163: keep the held stream through the pause and arm the 2 h release.
        None (and the earlier release-at-once rule) when not wired."""

        if self._hold_stream_for_pause is None:
            return None
        return self._hold_stream_for_pause(sleep=sleep, clock=clock)

    def stream_hold_status(self) -> dict | None:
        if self._stream_hold_status is None:
            return None
        return self._stream_hold_status()

    def restart_interrupted_pair(self, interruption: dict) -> list:
        """The pair interruption rule (optional seam): supersede the pair interrupted after its first Run."""

        if self._restart_interrupted_pair is None:
            return []
        return self._restart_interrupted_pair(interruption) or []

    def boundary_block(self):
        """The active boundary-contact block, or None (completion gate)."""

        if self._boundary_block is None:
            return None
        return self._boundary_block()

    def invalidate_boundary(self, reason: str) -> None:
        # B3: optional so a caller with no boundary-contact base_dir to
        # offer (e.g. an older/synthetic executor in an existing test) is
        # unaffected -- see MainCollectionExecutor.invalidate_boundary.
        if self._invalidate_boundary is not None:
            self._invalidate_boundary(reason)


class MainCollectionController:
    """Own one durable collection loop; clients only issue manual commands."""

    def __init__(
        self, data_root: str | Path, executor: MainCollectionExecutor, *, notifier=None,
        on_end=None, on_failure=None, auto_retry=None, runtime_fingerprint=None,
        headset_health=None, run_active=None,
    ) -> None:
        # the runtime fingerprint the collection started on, stamped at Start
        # so a Re-arm after a code change refuses a Main resume (the carry-over is
        # technical validation only). A zero-argument callable, or None (nothing stamped:
        # the Re-arm then fails closed).
        self._runtime_fingerprint_source = runtime_fingerprint
        # automatic in-app retry (``eeg.campaign_auto_retry.AutoRetryPolicy``, or a
        # zero-argument factory returning one or None, resolved on first use). None = no
        # automatic retry: every pause waits for a person.
        self._auto_retry_source = auto_retry
        self._auto_retry_policy = None
        self._auto_retry_resolved = False
        self._retry_task: asyncio.Task | None = None
        self._retry_phase: str | None = None  # None | "waiting" | "recovering"
        self._retry_cancel_reason: str | None = None
        self._retry_candidate: dict | None = None
        self._pause_seq = 0
        self._ledger_root = Path(data_root)
        # hooks only (headset restore, reasons campaign_end / failure); they
        # change nothing about acquisition, QC or Main authorisation. Results are
        # kept in the controller state under ``headset_restore``.
        self._on_end = on_end
        self._on_failure = on_failure
        self.root = Path(data_root) / "experiment1" / "main" / "collection_controller"
        self.state_path = self.root / "controller_state.v1.json"
        self.events_path = self.root / "controller_events.v1.jsonl"
        # End on a paused Main collection: one line per End, opened for append only.
        self.end_log_path = self.root / "collection_end_log.v1.jsonl"
        # part C: the headset battery/temperature reading for Main, a
        # BLOCKING callable ``(phase) -> dict`` (production: part A's capture through
        # ``eeg.headset_health_log.default_capture``, 5 s per ADB call). Taken at
        # collection start, between Runs (before the next Run starts) and at collection
        # end; on a worker thread; never while a Run is active (``run_active``, production:
        # ``protocol_manager.active_run``; fail closed) and never during an automatic
        # recovery. Appended to ``headset_health.jsonl`` next to the controller state and
        # events. Information only: it never changes the controller state, never pauses,
        # is never an attempt and never touches the retry streak or limits. None = off.
        self._headset_health = headset_health_log.HeadsetHealthLog(self.root, headset_health)
        self._run_active = run_active
        self._headset_health_start_pending = False
        self._headset_health_taken_for: tuple | None = None
        self._headset_health_end_taken_for: str | None = None
        self.executor = executor
        self.notifier = notifier
        self._lock = asyncio.Lock()
        self._task: asyncio.Task | None = None
        self._abort_task: asyncio.Task | None = None
        self._stop_requested = asyncio.Event()
        # the last failed state save (e.g. ENOSPC); the state stays in memory
        # status reports it and the save is retried on the next status/continue.
        self._persist_error: str | None = None
        self._pending_loop_death_event: dict | None = None
        self._state = self._load()
        if self._state["state"] in ACTIVE_STATES:
            stop_context = self._state.get("terminal_stop_context") or {}
            self._state.update(
                state="restart_recovery_required",
                unattended_continuation_armed=False,
                pause_reason_code=(
                    stop_context.get("reason_code")
                    or "server_restart_during_active_collection"
                ),
                human_pause_reason=(
                    stop_context.get("human_reason")
                    or "The server restarted during an active collection phase. "
                    "The current attempt must be reconciled, then an explicit retry must be requested."
                ),
                next_action="reconcile_then_continue_full_auto",
                pause_after_pair_requested=False,
                pause_after_pair_requested_at=None,
            )
            self._persist()
            self._event(
                "restart_recovery_required",
                reason_code=self._state.get("pause_reason_code"),
            )
            # B3: a server restart during active collection ends
            # sharing, mirroring eeg.campaign.CampaignOrchestrator._load's
            # "reconnect" invalidation on the exact same event (a process
            # restart found active/interrupted state on load).
            self._invalidate_boundary("reconnect")

    @property
    def command_lock(self) -> asyncio.Lock:
        """The lock Start, Continue and the automatic retry's resume take. Another operator action that
        changes which slot is next (the SD re-record button) holds it while it decides and commits
        so it can never interleave with a resume."""

        return self._lock

    def _invalidate_boundary(self, reason: str) -> None:
        """End boundary-contact scan sharing; fail closed but never
        silently (the error is kept in the durable state), and never let a
        boundary-invalidation failure block the pause/restart-recovery
        transition itself -- mirrors
        ``eeg.campaign.CampaignOrchestrator._invalidate``."""

        try:
            self.executor.invalidate_boundary(reason)
        except Exception as exc:  # noqa: BLE001
            self._state["boundary_invalidate_error"] = f"{type(exc).__name__}: {exc}"

    def _completion_refusal(self) -> tuple[str, str, str] | None:
        """Why the collection may not complete now, as ``(reason_code, reason, next_action)``, or None.

        Called only when all planned Runs are accepted, immediately before
        ``collection_complete`` (the loop's completion step and a Continue that
        only waited for an unreadable store). Stricter than the per-Run
        acceptance gates on purpose -- the collection-end hook never runs over
        any of these:

        * a boundary-contact block is active (executor seam
          ``boundary_block``, production ``boundary_contact.active_block``)
          -> ``boundary_contact_blocked``, with the text of its kind (a contact
          failure, or a not-valid end-of-Run contact check: reset the board,
          then "Repeat the pair");
        * the store cannot be read -> ``boundary_state_unreadable`` (fail
          closed by name, never "nothing is blocked").

        An executor without the seam has no such store (that check passes).
        """

        from eeg.protocol_execution import boundary_contact, post_scan_not_valid

        probe = getattr(self.executor, "boundary_block", None)
        if not callable(probe):
            return None
        try:
            found = probe()
        except Exception as exc:  # noqa: BLE001 -- fail closed by name, never silently
            self._state["boundary_block_read_error"] = f"{type(exc).__name__}: {exc}"
            return (
                post_scan_not_valid.BOUNDARY_STATE_UNREADABLE,
                post_scan_not_valid.BOUNDARY_STATE_UNREADABLE_TEXT,
                "restore_boundary_contact_state",
            )
        if found is None:
            return None
        if post_scan_not_valid.is_not_valid_block(found):
            return (
                "boundary_contact_blocked",
                post_scan_not_valid.block_text(found) + " The collection is not complete until then.",
                "resolve_boundary_contact_scan_then_resume",
            )
        return (
            "boundary_contact_blocked",
            "The last boundary contact scan failed: "
            f"{boundary_contact.failed_electrodes_text(found)}. The collection is not complete: "
            "both Runs of the pair must be repeated, and the new last Run's own after-run scan "
            f"must pass. {boundary_contact.CONTACT_REMEDY_TEXT}.",
            "resolve_boundary_contact_scan_then_resume",
        )

    def _started_runtime_fingerprint(self) -> str | None:
        source = self._runtime_fingerprint_source
        if source is None:
            return None
        try:
            value = source()
        except Exception:  # noqa: BLE001 -- unknown runtime: the Re-arm fails closed
            return None
        return str(value) if value else None

    def _initial(self) -> dict:
        timestamp = _now()
        return {
            "schema_version": CONTROLLER_SCHEMA,
            "policy_id": CONTROLLER_POLICY_ID,
            "controller_session_id": None,
            "runtime_fingerprint": None,
            "mode": None,
            "state": "idle",
            "created_at": timestamp,
            "updated_at": timestamp,
            "manually_started_by": None,
            "current_formal_slot": None,
            "acquisition_cursor_slot": None,
            "acceptance_cursor_slot": None,
            "current_run_id": None,
            "current_attempt_id": None,
            "accepted_count": 0,
            "provisional_acquired_count": 0,
            "acquired_pending_sd_count": 0,
            "pending_qc_count": 0,
            "pair_recollection_count": 0,
            "current_phase": "idle",
            "last_successful_phase": None,
            "pause_reason_code": None,
            "human_pause_reason": None,
            "next_action": "start_full_auto_or_run_one_slot",
            "unattended_continuation_armed": False,
            "controller_generation": 0,
            "ownership_token": None,
            "event_provenance_ref": "controller_events.v1.jsonl",
            "epoch_progress": {"completed": 0, "total": 96},
            "preflight_status": "not_run",
            "postflight_status": "not_run",
            "sd_status": "not_run",
            "storage_check": None,
            "terminal_stop_context": None,
            "pause_after_pair_requested": False,
            "pause_after_pair_requested_at": None,
            "live_rail_safety": self._empty_live_rail_safety(),
            # automatic retry: consecutive retries since the last accepted/acquired
            # slot, the one now waiting (if any), and every retry of this collection.
            "auto_retry_streak": 0,
            # Pair interruption rule: while a restarted pair's first Run is re-recorded the retry streak is
            # kept until the interrupted second Run itself is acquired (its slot), so a fault that keeps
            # hitting the second Run cannot reset the retry budget. ``pair_restarts`` lists each restart.
            "auto_retry_streak_floor_slot": None,
            # the previous Run failure (for "same twice in a row") and the retry time per Run.
            "auto_retry_last_failure": None,
            "auto_retry_run_started_at": {},
            "pair_restarts": [],
            "auto_retry_pending": None,
            "auto_retries": [],
        }

    @staticmethod
    def _empty_live_rail_safety() -> dict:
        return {
            "schema_version": "experiment1_main_live_rail_safety.v1",
            "policy_id": RAIL_DETECTION_POLICY_ID,
            "status": "unavailable",
            "tripped": False,
            "reason_code": None,
            "channels": [],
            "rail_channel_mask": 0,
            "threshold_uv": RAILED_UV_THRESHOLD,
            "observed_at": None,
            "source_sample_identity": None,
            "run_id": None,
            "attempt_id": None,
            "formal_slot": None,
            "acquisition_purpose": None,
        }

    def _load(self) -> dict:
        if not self.state_path.exists():
            return self._initial()
        try:
            value = json.loads(self.state_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise RuntimeError("Main collection controller state is unreadable") from exc
        if value.get("schema_version") != CONTROLLER_SCHEMA:
            raise RuntimeError("Unsupported Main collection controller state schema")
        value.setdefault("acquisition_cursor_slot", value.get("current_formal_slot"))
        value.setdefault("acceptance_cursor_slot", value.get("current_formal_slot"))
        value.setdefault("provisional_acquired_count", 0)
        value.setdefault("acquired_pending_sd_count", 0)
        value.setdefault("pending_qc_count", 0)
        value.setdefault("pair_recollection_count", 0)
        value.setdefault("terminal_stop_context", None)
        value.setdefault("pause_after_pair_requested", False)
        value.setdefault("pause_after_pair_requested_at", None)
        # the "Pause after this Run" request keys are not carried over.
        value.pop("pause_after_run_requested", None)
        value.pop("pause_after_run_requested_at", None)
        value.setdefault("live_rail_safety", self._empty_live_rail_safety())
        value.setdefault("auto_retry_streak", 0)
        value.setdefault("auto_retry_streak_floor_slot", None)
        value.setdefault("auto_retry_last_failure", None)
        value.setdefault("auto_retry_run_started_at", {})
        value.setdefault("pair_restarts", [])
        value.setdefault("auto_retry_pending", None)
        value.setdefault("auto_retries", [])
        if value.get("auto_retry_pending"):
            # a retry never survives a backend restart (a new sitting) the
            # collection waits for a person; the cancelled retry is kept in the ledger.
            stale = dict(value["auto_retry_pending"])
            value["auto_retry_pending"] = None
            if stale.get("original_reason") is not None:
                value["human_pause_reason"] = stale["original_reason"]
            record = {**stale, "outcome": "cancelled", "reason": "backend_restarted",
                      "steps": [], "finished_at": _now()}
            value["auto_retries"].append(record)
            logger.warning("Main collection: automatic retry %s cancelled: the backend restarted",
                           stale.get("retry_number"))
            try:
                car.append_ledger(self._ledger_root, {**record, "purpose": "main"})
            except Exception as exc:  # noqa: BLE001 -- never blocks loading the controller
                value["auto_retry_ledger_error"] = f"{type(exc).__name__}: {exc}"
            self.root.mkdir(parents=True, exist_ok=True)
            atomic_write_json(self.state_path, value)
        return value

    def _persist(self) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        self._state["updated_at"] = _now()
        atomic_write_json(self.state_path, self._state)
        if self._persist_error is not None:
            logger.warning("Main controller state saved again after the earlier failure (%s)", self._persist_error)
            self._persist_error = None

    def _try_persist(self) -> bool:
        """best-effort save; a failure is kept in memory, logged at ERROR and retried."""

        try:
            self._persist()
        except Exception as exc:  # noqa: BLE001
            self._persist_error = f"{type(exc).__name__}: {exc}"
            logger.error(
                "Main controller state could not be saved (%s); kept in memory, the save is "
                "retried on the next status or continue", self._persist_error,
            )
            return False
        return True

    def _retry_failed_persist(self) -> None:
        if self._persist_error is not None and not self._try_persist():
            return
        if self._pending_loop_death_event is not None:
            details, self._pending_loop_death_event = self._pending_loop_death_event, None
            try:
                self._event("collection_paused", **details)
            except Exception as exc:  # noqa: BLE001
                self._pending_loop_death_event = details
                logger.error("Main controller event could not be written (%s: %s)", type(exc).__name__, exc)

    def loop_running(self) -> bool:
        """True only while the Main progression loop task is alive."""

        return self._task is not None and not self._task.done()

    def _record_loop_death(self, exc: BaseException) -> None:
        """the Main loop task died from an unexpected exception (for example ENOSPC
        while saving its own internal-failure pause). A NAMED ``failed_internal`` pause
        with the exception text, kept in memory and saved best effort; never retried.
        Acceptance, slot and pair state are not touched."""

        text = f"{type(exc).__name__}: {exc}"
        logger.error("Main collection loop stopped on an unexpected error: %s", text, exc_info=exc)
        previous = self._state.get("pause_reason_code")
        reason = (
            f"The Main collection stopped unexpectedly: its control loop failed with {text}. "
            "Nothing is running the collection."
        )
        if previous:
            reason += f" It was recording the pause: {previous}."
        reason += (
            " Fix the cause (for example free disk space), then continue. It is never retried automatically."
        )
        self._pause_seq += 1
        self._retry_candidate = None
        self._invalidate_boundary("pause")
        self._state.update(
            state="failed_internal",
            current_phase="failed_internal",
            pause_reason_code=car.LOOP_DIED_REASON_CODE,
            human_pause_reason=reason,
            # the same mode-dependent next action.
            next_action=(
                "continue_full_auto"
                if self._state.get("mode") == "full_auto"
                else "run_one_slot_to_retry_same_slot"
            ),
            unattended_continuation_armed=False,
            pause_after_pair_requested=False,
            pause_after_pair_requested_at=None,
        )
        details = {"reason_code": car.LOOP_DIED_REASON_CODE, "reason": reason}
        if not self._try_persist():
            self._pending_loop_death_event = details
            return
        try:
            self._event("collection_paused", **details)
        except Exception as exc2:  # noqa: BLE001
            self._pending_loop_death_event = details
            logger.error("Main controller event could not be written (%s: %s)", type(exc2).__name__, exc2)

    def _event(self, event: str, **details) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        rows: list[str] = []
        if self.events_path.exists():
            rows = self.events_path.read_text(encoding="utf-8").splitlines()
        safe_details = {
            key: value for key, value in details.items()
            if key not in {"schema_version", "event", "recorded_at"}
        }
        row = {
            "schema_version": EVENT_SCHEMA,
            "recorded_at": _now(),
            "event": event,
            "controller_session_id": self._state.get("controller_session_id"),
            "controller_generation": self._state.get("controller_generation"),
            "current_formal_slot": self._state.get("current_formal_slot"),
            **safe_details,
        }
        rows = (rows + [json.dumps(row, sort_keys=True, separators=(",", ":"))])[-_MAX_EVENTS:]
        temporary = self.events_path.with_suffix(f".tmp-{os.getpid()}-{uuid.uuid4().hex}")
        temporary.write_text("\n".join(rows) + "\n", encoding="utf-8")
        os.replace(temporary, self.events_path)
        self._notify_persisted_event(event, safe_details)

    def _planned_count(self, authority: dict | None = None) -> int:
        """The Main planned Run count (PM pm162): the authority's ``planned_run_count``, else the
        last one synced into the controller state, else the slot pool (24)."""

        for source in ((authority or {}).get("planned_run_count"), self._state.get("planned_run_count")):
            planned = _planned_or_none(source)
            if planned is not None:
                return planned
        return main_slot_pool_count()

    def more_runs_follow(self, slot: int) -> bool:
        """Whether the Run in ``slot`` is to leave the board streaming for a next Run
        (PM pm165, "Keep stream like TV"; the technical-validation rule is
        ``eeg.routes_campaign.more_runs_follow``).

        True only while ``slot`` is below the planned Run count (the controller's own
        ``_planned_count``, the count its completion rule uses), so the LAST planned
        Run never holds. A pair restart only ever moves the cursor back to an earlier
        slot, so a slot below the planned count is always followed by a next Run.
        Never at a pair end in single-Run mode (the controller stops after the pair)
        or when a Pause after this pair is requested, and never while a (legacy)
        Pause after this Run is requested (eeg-review F7: the loop pauses after this
        Run). Whatever this says, every exit of the collection loop releases a held
        stream (``_release_held_stream``)."""

        slot = int(slot)
        # D-163 (pm339 Q8): every pause keeps the board streaming, so a pair end in
        # single-Run mode, a requested Pause after this pair and a (legacy) Pause after
        # this Run hold the stream too (the pause then owns it, with its 2 h release).
        # Only the LAST planned Run, which ends the collection, does not hold.
        return slot < self._planned_count()

    async def _release_held_stream(self, reason: str | None = None) -> None:
        """Release a stream a completed Run left running (PM pm165).

        Called on every exit of the collection loop (complete, all planned Runs
        acquired, any pause, an operator stop, an internal failure, a cancel) and when
        a paused collection is ended, so the final state equals a plain Run's end
        (stream stopped, board released). A release that fails is recorded in the
        durable state (``stream_release_error``), never swallowed -- the board may
        still be streaming -- as the technical-validation campaign does
        (``eeg.campaign.CampaignOrchestrator._loop``)."""

        releaser = getattr(self.executor, "release_held_stream", None)
        if not callable(releaser):
            return
        try:
            released = await asyncio.shield(car.call_releaser(releaser, reason))
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 -- recorded, never swallowed
            logger.error("Main collection: the held EEG stream could not be released: %s", exc)
            self._state["stream_release_error"] = f"{type(exc).__name__}: {exc}"
            self._record_stream_hold()
            self._try_persist()
            return
        if released is None:
            return
        # eeg-review F2: the board's stop RETURNS its failure ({"status": "error"});
        # recorded with its text, never as a release; the hold is kept.
        error = car.record_release_outcome(self._state, released, reason=reason, at=_now())
        self._record_stream_hold()
        self._try_persist()
        if error is not None:
            logger.error("Main collection: the held EEG stream could not be released: %s", error)
            return
        status = released.get("status") if isinstance(released, dict) else released
        try:
            self._event("held_stream_released", status=str(status))
        except Exception as exc:  # noqa: BLE001 -- eeg-review F5: never breaks an exit path
            logger.error("Main controller event could not be written (%s: %s)", type(exc).__name__, exc)

    def _record_stream_hold(self) -> None:
        hold = car.executor_stream_hold_status(self.executor)
        if hold is not None:
            self._state["stream_hold"] = hold

    def _hold_releases_at_once(self) -> bool:
        if self._state.get("state") not in PAUSED_STATES:
            return True  # complete, idle, ended: the collection no longer owns a stream
        # pm339 Q8: an explicit operator Stop releases at once.
        return self._state.get("pause_reason_code") in {OPERATOR_STOPPED_RUN_REASON_CODE, "operator_abort"}

    async def _settle_held_stream(self) -> None:
        """D-163 at the loop's exit: a pause keeps the board streaming and arms the
        2 h release from the start of the pause episode; anything else releases."""

        if self._hold_releases_at_once():
            reason = car.OPERATOR_STOP_RELEASE_REASON if self._state.get("state") in PAUSED_STATES \
                else f"collection_{self._state.get('state') or 'ended'}"
            await self._release_held_stream(reason)
            return
        try:
            held = car.hold_executor_stream_for_pause(self.executor, self._policy())
        except Exception:  # noqa: BLE001 -- the pause stands; fall back to a release
            logger.exception("Main collection: the held stream could not be kept for the pause")
            await self._release_held_stream("hold_failed")
            return
        if held:
            self._record_stream_hold()
            self._try_persist()
            return
        # An executor without a pause hold keeps the earlier rule: release at once.
        await self._release_held_stream("pause")

    def _notify_persisted_event(self, event: str, details: dict) -> None:
        """Offer a bounded observation only after the durable event append."""
        if self.notifier is None:
            return
        planned = self._planned_count()
        slot = self._state.get("current_formal_slot")
        accepted = int(self._state.get("accepted_count") or 0)
        notification = None
        if event == "phase_changed" and details.get("phase") == "awaiting_sd":
            progress = self._state.get("epoch_progress") or {}
            completed = int(progress.get("completed") or 0)
            total = int(progress.get("total") or 96)
            if completed >= total:
                notification = NotificationEvent(
                    "main_collection", "run_acquisition_complete", "info",
                    f"Run {slot or '--'}/{planned} acquisition complete - {completed}/{total} epochs - PROVISIONAL, SD QC pending",
                    {"formal_slot": slot, "run_id": self._state.get("current_run_id"), "acceptance": "provisional_awaiting_sd"},
                )
        elif event == "slot_accepted":
            notification = NotificationEvent(
                "main_collection", "formal_slot_accepted", "info",
                f"Run {slot or '--'}/{planned} formally accepted after required local evidence and QC",
                {"formal_slot": slot, "accepted_count": accepted, "attempt_id": details.get("attempt_id")},
            )
        elif event == "collection_complete":
            notification = NotificationEvent(
                "main_collection", "formal_collection_complete", "info",
                f"Formal Experiment 1 acceptance complete - {planned}/{planned} Runs accepted; "
                "this is distinct from physical acquisition completion",
                {"accepted_count": planned, "completion_kind": "formal_acceptance"},
            )
        elif event == "collection_paused":
            severity = "error" if self._state.get("state") == "failed_internal" else "warning"
            notification = NotificationEvent(
                "main_collection", "collection_paused", severity,
                f"Main collection paused: {details.get('reason_code') or 'unspecified_gate'}",
                {"formal_slot": slot, "reason_code": details.get("reason_code"), "next_action": self._state.get("next_action")},
            )
        elif event == "live_rail_safety_tripped":
            notification = NotificationEvent(
                "main_collection", "live_rail_abort", "error",
                "Main live Wireless rail gate tripped; the current attempt is being safely aborted and cannot be used",
                {"formal_slot": slot, "reason_code": "live_wireless_rail_detected"},
            )
        elif event == "operator_abort_requested":
            notification = NotificationEvent(
                "main_collection", "operator_abort_requested", "warning",
                "Operator requested a safe stop of the current Main attempt",
                {"formal_slot": slot, "reason_code": "operator_abort"},
            )
        elif event == "operator_stop_run_requested":
            notification = NotificationEvent(
                "main_collection", "operator_stop_run_requested", "warning",
                "Operator pressed Stop this Run now: the current Main attempt is being safely stopped",
                {"formal_slot": slot, "reason_code": OPERATOR_STOPPED_RUN_REASON_CODE},
            )
        elif event == "auto_retry_finished" and details.get("outcome") in _GAVE_UP_OUTCOMES:
            # Review: an automatic retry that gives up (or needs a person) is announced.
            notification = NotificationEvent(
                "main_collection", "auto_retry_needs_person", "warning",
                f"Main automatic recovery stopped ({details.get('outcome')}): "
                f"{details.get('reason') or 'it needs a person'}. The collection is paused and needs you.",
                {"formal_slot": slot, "cause": details.get("cause"), "outcome": details.get("outcome")},
            )
        elif event == "restart_recovery_required":
            notification = NotificationEvent(
                "main_collection", "restart_recovery_required", "warning",
                "Main controller recovered an interrupted active state; explicit reconciliation and operator continuation are required",
                {"formal_slot": slot, "reason_code": details.get("reason_code")},
            )
        if notification is not None:
            try:
                self.notifier.notify(notification)
            except Exception:
                # Notification infrastructure is never a Main control dependency.
                pass

    def read_fields(self, *keys: str) -> dict:
        """The named stored ``status()`` fields without copying the whole state (pm403).
        Like ``status()`` it first retries a failed save. Computed fields are not offered."""

        self._retry_failed_persist()
        return car.copy_state_fields(self._state, keys)

    def status(self, *, live_rail_state: dict | None = None) -> dict:
        self._retry_failed_persist()
        state = json.loads(json.dumps(self._state))
        if self._persist_error is not None:
            state["persist_error"] = self._persist_error
        hold = car.executor_stream_hold_status(self.executor)  # D-163: due time / release failed
        if hold is not None:
            state["stream_hold"] = hold
        if isinstance(live_rail_state, dict):
            safety = state.setdefault("live_rail_safety", self._empty_live_rail_safety())
            safety["status"] = str(live_rail_state.get("status") or "unavailable")
            safety["current_channels"] = list(live_rail_state.get("channels") or [])
            safety["current_rail_channel_mask"] = int(
                live_rail_state.get("rail_channel_mask") or 0
            )
            safety["current_observed_at"] = live_rail_state.get("observed_at")
            safety["current_source_sample_identity"] = live_rail_state.get(
                "source_sample_identity"
            )
            safety["unavailable_reason"] = live_rail_state.get("unavailable_reason")
            if not safety.get("tripped"):
                safety["channels"] = list(live_rail_state.get("channels") or [])
                safety["rail_channel_mask"] = int(
                    live_rail_state.get("rail_channel_mask") or 0
                )
                safety["observed_at"] = live_rail_state.get("observed_at")
                safety["source_sample_identity"] = live_rail_state.get(
                    "source_sample_identity"
                )
        # the slot after which a pending "Pause after this pair" pauses (the pair's second Run).
        slot = state.get("current_formal_slot")
        planned = self._planned_count()
        state["pause_after_pair_after_run"] = (
            (int(slot) if int(slot) % 2 == 0 else min(int(slot) + 1, planned))
            if state.get("pause_after_pair_requested") and slot else None
        )
        # PM pm162: the planned Run count and the accepted count, for the pages and the reports.
        state["planned_run_count"] = planned
        state["accepted_run_count"] = int(state.get("accepted_count") or 0)
        return state

    async def wait(self) -> dict:
        """Wait for the owned progression task without making a client authoritative."""

        while True:
            pending = [t for t in (self._task, self._retry_task) if t is not None and not t.done()]
            if not pending:
                break
            await asyncio.gather(*pending, return_exceptions=True)
        return self.status()

    async def start(
        self, *, mode: str, operator_identity: str, before_launch: Callable[[], object] | None = None
    ) -> dict:
        """``before_launch`` (review C1): called once, under the lock, only when this Start will
        launch a fresh progression -- after every refusal of its own (already running, paused,
        ended, gate, pair rule) -- and before anything is persisted. An exception from it
        propagates and nothing is started. The Campaign route saves the operator's Main planned
        count choice there, so a refused Start leaves the saved choice unchanged."""

        if mode not in {"full_auto", "single_run"}:
            raise ValueError("mode must be full_auto or single_run")
        if not str(operator_identity).strip():
            raise ValueError("operator_identity is required")
        async with self._lock:
            if self._task is not None and not self._task.done():
                if self._state.get("mode") == mode:
                    return self.status()
                raise RuntimeError("A Main collection controller already owns progression")
            self._refuse_if_ended()
            if self._state["state"] in PAUSED_STATES:
                if mode == "single_run" and self._state.get("mode") == "single_run":
                    self._operator_or_retry_resume()
                    return await self._resume_paused_locked(
                        mode="single_run", operator_identity=operator_identity
                    )
                raise RuntimeError("Paused Full Auto requires the dedicated Continue operation")
            # B3: a fresh Start (first-ever, or after collection_complete)
            # never trusts a leftover pending scan from an unrelated
            # earlier session (for example a manual pipeline-test/technical-
            # validation Run left a pending post-scan on the same base_dir
            # outside MainCollectionController entirely) -- a days-old
            # pending scan from the prior night is exactly the scenario the
            # review named. Fires regardless of whether the gate
            # below then admits or blocks this Start, mirroring
            # eeg.campaign.CampaignOrchestrator._load's "reconnect"
            # invalidation.
            self._invalidate_boundary("reconnect")
            authority = await self.executor.authority_status()
            self._sync_authority_evidence(authority)
            try:
                self._require_ready(authority)
            except MainCollectionGateError as exc:
                self._state.update(
                    mode=mode,
                    manually_started_by=str(operator_identity).strip(),
                    current_formal_slot=authority.get("current_slot"),
                    accepted_count=int(authority.get("accepted_runs") or 0),
                )
                self._pause(
                    "paused_by_gate",
                    exc.reason_code,
                    exc.reason,
                    next_action=exc.next_action,
                )
                return self.status()
            # Pair interruption rule at a start from idle (for example a state left by older code with a pair
            # half recorded): the same check and fail-closed as a resume. It cannot loop: after a restart the
            # cursor is on the pair's first Run.
            self._state.update(mode=mode, manually_started_by=str(operator_identity).strip())
            authority = await self._apply_pair_rule(
                authority,
                {"state": self._state.get("state"), "reason_code": "start_with_a_half_recorded_pair",
                 "reason": "A pair was found half recorded when the collection was started."},
                mode=mode, from_retry=False,
            )
            if authority is None:
                return self.status()
            if before_launch is not None:
                before_launch()
                # what the hook saved (the planned count before the first booking) is read again
                authority = await self.executor.authority_status()
                self._sync_authority_evidence(authority)
            timestamp = _now()
            self._stop_requested = asyncio.Event()
            self._abort_task = None
            self._state.update(
                controller_session_id=f"main-collection-{uuid.uuid4().hex}",
                runtime_fingerprint=self._started_runtime_fingerprint(),
                mode=mode,
                state="starting",
                created_at=timestamp,
                manually_started_by=str(operator_identity).strip(),
                current_formal_slot=authority.get("current_slot"),
                acquisition_cursor_slot=authority.get(
                    "acquisition_cursor_slot", authority.get("current_slot")
                ),
                acceptance_cursor_slot=authority.get(
                    "acceptance_cursor_slot", authority.get("current_slot")
                ),
                accepted_count=int(authority.get("accepted_runs") or 0),
                provisional_acquired_count=int(
                    authority.get("provisional_acquired_count") or 0
                ),
                acquired_pending_sd_count=int(
                    authority.get("acquired_pending_sd_count")
                    or authority.get("pending_sd_count")
                    or 0
                ),
                pending_qc_count=int(authority.get("pending_qc_count") or 0),
                pair_recollection_count=int(authority.get("pair_recollection_count") or 0),
                current_phase="starting",
                pause_reason_code=None,
                human_pause_reason=None,
                pause_block_kind=None,
                pause_block_repeat_from_run=None,
                next_action="server_owned_collection_progression",
                unattended_continuation_armed=mode == "full_auto",
                controller_generation=int(self._state.get("controller_generation") or 0) + 1,
                ownership_token=uuid.uuid4().hex,
                epoch_progress={"completed": 0, "total": 96},
                preflight_status="not_run",
                postflight_status="not_run",
                sd_status="not_run",
                terminal_stop_context=None,
                pause_after_pair_requested=False,
                pause_after_pair_requested_at=None,
                live_rail_safety=self._untripped_live_rail_safety(authority),
            )
            self._persist()
            self._event("manual_start", mode=mode, operator_identity=str(operator_identity).strip())
            # the collection-start headset reading is taken by the loop task (off
            # this request), before the first Run; never on a Continue/resume.
            self._headset_health_start_pending = True
            self._launch_loop()
            return self.status()

    async def continue_full_auto(self, *, operator_identity: str) -> dict:
        if not str(operator_identity).strip():
            raise ValueError("operator_identity is required")
        async with self._lock:
            if self._task is not None and not self._task.done():
                if car.IN_AUTO_RETRY.get():
                    raise RuntimeError("The collection is already running; the automatic retry did not resume it.")
                return self.status()
            self._refuse_if_ended()
            if self._state["state"] not in PAUSED_STATES:
                raise RuntimeError("Continue Full Auto is available only after a fail-closed pause")
            if self._state.get("mode") == "single_run":
                raise RuntimeError("A paused single-pair run must be retried with Run one pair")
            self._operator_or_retry_resume()
            self._retry_failed_persist()
            return await self._resume_paused_locked(
                mode="full_auto", operator_identity=operator_identity
            )

    async def _resume_paused_locked(self, *, mode: str, operator_identity: str) -> dict:
        invocation_reason = {
            "restart_recovery_required": "server_restart_recovery",
            "paused_by_operator": "operator_abort_retry",
            "paused_by_gate": "gate_pause_retry",
            "failed_internal": "internal_failure_retry",
        }[self._state["state"]]
        if (
            self._state["state"] == "paused_by_operator"
            and self._state.get("pause_reason_code") in _OPERATOR_PAUSE_REASON_CODES
        ):
            # A deliberate pause between pairs, not an abort being retried.
            invocation_reason = str(self._state.get("pause_reason_code"))
        from_retry = car.IN_AUTO_RETRY.get()
        # What interrupted the collection (read before any re-pause below replaces it).
        interruption = {
            "state": self._state.get("state"),
            "reason_code": self._state.get("pause_reason_code"),
            "reason": self._state.get("human_pause_reason"),
        }
        reconciled = await self.executor.reconcile_restart(self.status(), invocation_reason)
        if not reconciled.get("ready", False):
            self._pause(
                "paused_by_gate",
                str(reconciled.get("reason_code") or "reconciliation_failed"),
                str(reconciled.get("reason") or "Controller reconciliation did not pass."),
                next_action=str(
                    reconciled.get("next_action") or "resolve_reconciliation_then_continue"
                ),
                block_kind=reconciled.get("block_kind"),
                repeat_from_run=reconciled.get("repeat_from_run"),
            )
            self._refuse_retry_repause(from_retry)
            return self.status()
        authority = await self.executor.authority_status()
        self._sync_authority_evidence(authority)
        from eeg.protocol_execution import post_scan_not_valid

        # All planned Runs are accepted and the collection only waited at its
        # completion gate (an unreadable store; "end_of_run_contact_not_valid"
        # is the pause code older code left while a re-check waited). Still
        # refused -> paused again by that name (``_completion_refusal``: an
        # active block, or the store still unreadable); otherwise the loop
        # completes the collection. No Run is left to start, so the start gates
        # and pair rule do not apply.
        finishing_after_gate = (
            interruption.get("reason_code") in (
                "end_of_run_contact_not_valid", post_scan_not_valid.BOUNDARY_STATE_UNREADABLE,
            )
            and int(authority.get("accepted_runs") or 0) == self._planned_count(authority)
            and authority.get("current_slot") is None
        )
        if finishing_after_gate and (refused := self._completion_refusal()) is not None:
            # Unreadable, or  an active block: paused by that name.
            self._pause("paused_by_gate", refused[0], refused[1], next_action=refused[2])
            self._refuse_retry_repause(from_retry)
            return self.status()
        if not finishing_after_gate:
            try:
                self._require_ready(authority)
            except MainCollectionGateError as exc:
                self._pause(
                    "paused_by_gate",
                    exc.reason_code,
                    exc.reason,
                    next_action=exc.next_action,
                )
                self._refuse_retry_repause(from_retry)
                return self.status()
        if from_retry and self._retry_cancel_reason:
            raise RuntimeError(
                f"The automatic retry was cancelled ({self._retry_cancel_reason}); "
                "the collection stays paused for the operator."
            )
        # Pair interruption rule: every resume follows an interruption (a pause of any kind, a Stop, a backend
        # restart). If the pair's first Run has ended and its second has not, the whole pair is recorded again.
        # Fail closed: if that cannot be done, the collection stays paused and the second Run is never recorded
        # alone.
        if not finishing_after_gate:
            authority = await self._apply_pair_rule(authority, interruption, mode=mode, from_retry=from_retry)
            if authority is None:
                return self.status()
        # B3: defense-in-depth -- the pause/restart-recovery that led here
        # already invalidated sharing (_pause/__init__ above), but a
        # Resume/Continue re-entering RECORDING is itself exactly the kind
        # of event names ("retry") and boundary_contact.invalidate is
        # idempotent (a no-op if nothing is pending), so calling it again
        # here costs nothing and does not depend on the earlier call having
        # actually reached this same base_dir.
        self._invalidate_boundary("retry")
        # if "starting" cannot be saved, nothing is launched and the pause is kept.
        before = json.loads(json.dumps(self._state))
        before_stop = self._stop_requested
        self._stop_requested = asyncio.Event()
        self._abort_task = None
        self._state.update(
            mode=mode,
            state="starting",
            current_phase="starting",
            manually_started_by=str(operator_identity).strip(),
            current_formal_slot=authority.get("current_slot"),
            acquisition_cursor_slot=authority.get(
                "acquisition_cursor_slot", authority.get("current_slot")
            ),
            acceptance_cursor_slot=authority.get(
                "acceptance_cursor_slot", authority.get("current_slot")
            ),
            accepted_count=int(authority.get("accepted_runs") or 0),
            provisional_acquired_count=int(
                authority.get("provisional_acquired_count") or 0
            ),
            acquired_pending_sd_count=int(
                authority.get("acquired_pending_sd_count")
                or authority.get("pending_sd_count")
                or 0
            ),
            pending_qc_count=int(authority.get("pending_qc_count") or 0),
            pair_recollection_count=int(authority.get("pair_recollection_count") or 0),
            pause_reason_code=None,
            human_pause_reason=None,
            pause_block_kind=None,
            pause_block_repeat_from_run=None,
            next_action="server_owned_collection_progression",
            unattended_continuation_armed=mode == "full_auto",
            controller_generation=int(self._state.get("controller_generation") or 0) + 1,
            ownership_token=uuid.uuid4().hex,
            terminal_stop_context=None,
            pause_after_pair_requested=False,
            pause_after_pair_requested_at=None,
            live_rail_safety=self._untripped_live_rail_safety(authority),
            epoch_progress={"completed": 0, "total": 96},
            preflight_status="not_run",
            postflight_status="not_run",
            sd_status="not_run",
            auto_retry_pending=None,
            auto_retry_streak=(
                int(self._state.get("auto_retry_streak") or 0) if from_retry else 0
            ),
            auto_retry_streak_floor_slot=(
                self._state.get("auto_retry_streak_floor_slot") if from_retry else None
            ),
            # a person's resume starts the "same twice" and 30-minute rules afresh.
            auto_retry_last_failure=(
                self._state.get("auto_retry_last_failure") if from_retry else None
            ),
            auto_retry_run_started_at=(
                dict(self._state.get("auto_retry_run_started_at") or {}) if from_retry else {}
            ),
            resumed_by="campaign_auto_retry" if from_retry else "operator",
        )
        try:
            self._persist()
            self._event(
                "manual_continue" if mode == "full_auto" else "manual_single_run_retry",
                operator_identity=str(operator_identity).strip(),
                resumed_by="campaign_auto_retry" if from_retry else "operator",
            )
        except Exception as exc:  # noqa: BLE001
            self._state = before
            self._stop_requested = before_stop
            self._persist_error = f"{type(exc).__name__}: {exc}"
            self._try_persist()  # best effort: put the paused state back on disk
            logger.error("Main continue refused: the controller state could not be saved (%s)", self._persist_error)
            raise RuntimeError(
                f"The Main controller state could not be saved ({type(exc).__name__}: {exc}); the "
                "collection stays paused and nothing was started. Free disk space, then continue."
            ) from exc
        self._launch_loop()
        return self.status()

    def ended_refusal(self) -> str | None:
        """The plain reason an ended collection refuses Resume / Re-arm / Continue / Start, else None."""

        if self._state.get("state") != ENDED_STATE:
            return None
        record = self._state.get("collection_ended") or {}
        return main_collection_ended_text(
            record.get("accepted_count", self._state.get("accepted_count") or 0),
            _planned_or_none(record.get("planned_run_count")) or self._planned_count(),
        )

    def _refuse_if_ended(self) -> None:
        if (text := self.ended_refusal()) is not None:
            raise MainCollectionEndedError(text)

    @property
    def data_root(self) -> Path:
        """The data folder this controller's records live under (``<data_root>/experiment1/main``)."""

        return self._ledger_root

    def _end_allowed_states(self, allow_complete: bool) -> frozenset:
        return PAUSED_STATES | COMPLETE_STATES if allow_complete else PAUSED_STATES

    async def end_collection(
        self, *, operator_identity: str, reason: str = "operator_end", busy=None,
        allow_complete: bool = False, end_attestation: dict | None = None, precondition=None,
    ) -> dict:
        """End a PAUSED Main collection as finished (operator).

        Changes only this controller's state (``state`` -> ``collection_ended`` and a
        ``collection_ended`` record) and appends to its event log and to
        ``collection_end_log.v1.jsonl``. Accepted Runs, attempts, provenance, the
        attempt registry and the study phase are not touched, and nothing is deleted.
        Refused while a Run is in progress (``main_end_run_in_progress``) and when
        nothing is paused (``main_end_not_paused``). Idempotent once ended.
        ``busy`` (E4) an optional zero-argument callable (the route passes the Arm's
        ``arm_in_progress``); re-checked inside the lock, with no ``await`` between it
        and the state change, so an Arm that started after the route's own check
        still refuses the End.
        ``allow_complete`` (D-157, test mode only; the route decides): a complete collection
        (:data:`COMPLETE_STATES`) may also be ended. ``end_attestation`` (D-156): extra fields
        recorded in the End record (who ended it and how that was attested); it never
        overwrites a core field. ``precondition`` (D-156): an optional zero-argument callable
        returning ``None`` or ``(reason_code, text)``; checked like ``busy``, inside the lock
        with no ``await`` before the state change, and a returned refusal ends nothing."""

        who = str(operator_identity or "").strip()
        if not who:
            raise ValueError("operator_identity is required")
        if self._state.get("state") == ENDED_STATE:
            return self.status()
        allowed = self._end_allowed_states(allow_complete)
        self._refuse_end_if_run_in_progress()
        if self._state.get("state") not in allowed:
            raise MainCollectionEndRefused(
                "main_end_not_paused",
                f"There is no paused Main collection to end (it is {self._state.get('state')}).",
            )
        # An End never lets a waiting automatic retry resume the collection.
        await self.cancel_auto_retry("operator_end")
        async with self._lock:
            if self._state.get("state") == ENDED_STATE:
                return self.status()
            self._refuse_end_if_run_in_progress()
            if self._state.get("state") not in allowed:
                raise MainCollectionEndRefused(
                    "main_end_not_paused",
                    f"There is no paused Main collection to end (it is {self._state.get('state')}).",
                )
            accepted = int(self._state.get("accepted_count") or 0)
            try:
                authority = await self.executor.authority_status()
                accepted = int(authority.get("accepted_runs") or 0)
            except Exception:  # noqa: BLE001 -- the last synced count is kept
                pass
            if callable(busy) and busy():
                raise MainCollectionEndRefused(
                    "main_end_run_in_progress",
                    "The pre-run checks are in progress, so the collection cannot be ended. Wait for them to "
                    "finish; once the collection is paused, End it.",
                )
            refused = precondition() if callable(precondition) else None
            if refused is not None:
                raise MainCollectionEndRefused(*refused)
            record = {
                **{str(k): v for k, v in (end_attestation or {}).items()},
                "schema_version": COLLECTION_END_SCHEMA,
                "ended_at": _now(),
                "ended_by": who,
                "reason": str(reason or "operator_end"),
                "accepted_count": accepted,
                "planned_run_count": self._planned_count(),
                "from_state": self._state.get("state"),
                "from_pause_reason_code": self._state.get("pause_reason_code"),
                "controller_session_id": self._state.get("controller_session_id"),
            }
            before = json.loads(json.dumps(self._state))
            self._state.update(
                state=ENDED_STATE,
                current_phase=ENDED_STATE,
                accepted_count=accepted,
                pause_reason_code=None,
                human_pause_reason=None,
                pause_block_kind=None,
                pause_block_repeat_from_run=None,
                next_action="none_collection_ended",
                unattended_continuation_armed=False,
                pause_after_pair_requested=False,
                pause_after_pair_requested_at=None,
                auto_retry_pending=None,
                collection_ended=record,
            )
            try:
                self._persist()
            except Exception:
                self._state = before
                raise
            # E1/S4: the collection IS ended once the state is saved. A failure to append
            # the End log or the event row (disk full, I/O error) is recorded and
            # reported, never turned into a refusal, and the headset restore below
            # still runs.
            try:
                self.root.mkdir(parents=True, exist_ok=True)
                with self.end_log_path.open("a", encoding="utf-8") as handle:
                    handle.write(json.dumps({"recorded_at": record["ended_at"], **record},
                                            sort_keys=True, separators=(",", ":")) + "\n")
                    handle.flush()
                    os.fsync(handle.fileno())
                self._event("collection_ended", operator_identity=who, accepted_count=accepted,
                            reason=record["reason"], from_state=record["from_state"])
            except Exception as exc:  # noqa: BLE001 -- reported, never a refusal
                logger.error("Main collection ended, but its End log could not be written: %s", exc)
                self._state["collection_end_log_error"] = {
                    "path": str(self.end_log_path),
                    "error": f"{type(exc).__name__}: {exc}",
                    "recorded_at": _now(),
                }
                self._try_persist()
        try:
            # PM pm165: an ended collection leaves no stream held (normally already
            # released when the loop paused; a no-op then). eeg-review F5: a release
            # failure never skips the end reading and the headset restore (E1/S4).
            try:
                await self._release_held_stream()
            except Exception as exc:  # noqa: BLE001 -- logged; the End stands
                logger.error("Main collection ended, but the held EEG stream release failed: %s", exc)
            # collection-end reading, then the headset restore (as at completion).
            await self._record_headset_health_end()
        finally:
            await self._headset_hook(self._on_end)
        return self.status()

    def _refuse_end_if_run_in_progress(self) -> None:
        state = self._state.get("state")
        if self.loop_running() or state in ACTIVE_STATES or self._run_is_active():
            raise MainCollectionEndRefused(
                "main_end_run_in_progress",
                "A Main Run is in progress, so the collection cannot be ended. Press Stop first; "
                "once the collection has paused, End it.",
            )

    async def abort_current(self, *, operator_identity: str, reason: str = "operator_abort") -> dict:
        # an operator Stop never lets an automatic retry continue.
        await self.cancel_auto_retry("operator_abort")
        abort_task = None
        async with self._lock:
            if self._state["state"] in {"paused_by_operator", "idle", "collection_complete"}:
                return self.status()
            if self._task is None or self._task.done():
                return self.status()
            if self._state.get("terminal_stop_context") is None:
                context = {
                    "schema_version": "experiment1_main_terminal_stop.v1",
                    "requester": "operator",
                    "reason_code": "operator_abort",
                    "human_reason": str(reason or "operator_abort"),
                    "desired_pause_state": "paused_by_operator",
                    "requested_at": _now(),
                    "evidence": {"operator_identity": str(operator_identity)},
                }
                abort_task = self._latch_terminal_stop_locked(
                    context,
                    event="operator_abort_requested",
                    event_details={
                        "operator_identity": operator_identity,
                        "reason": reason,
                    },
                )
            else:
                abort_task = self._abort_task
                self._event(
                    "terminal_stop_request_ignored_first_cause_won",
                    ignored_requester="operator",
                    winning_reason_code=(
                        self._state.get("terminal_stop_context") or {}
                    ).get("reason_code"),
                )
        if abort_task is not None:
            await asyncio.gather(abort_task, return_exceptions=True)
        if self._task is not None:
            await asyncio.gather(self._task, return_exceptions=True)
        return self.status()

    async def stop_run_now(
        self, *, operator_identity: str, on_accepted: Optional[Callable[[], None]] = None,
    ) -> dict:
        """"Stop this Run now", Main.

        The EXISTING operator stop path (:meth:`abort_current`: a latched terminal stop, then
        ``executor.abort_current`` -> the conductor stop and the Main attempt ending ABORTED, kept on
        disk) with its own pause code ``operator_stopped_run``, plain text and the abort reason
        ``operator_stopped``. ABORTED is a retryable Main status, so the slot is free for a new
        attempt. The pair is queued again by the pair rule at the Resume (``_apply_pair_rule``)
        a stopped first Run is recorded again alone; a stopped second Run records the whole pair
        again. Never retried automatically (any retry is cancelled; the memory is cleared).
        Refused (:class:`MainStopRunRefused`, nothing stopped) unless a Main Run is running.
        ``on_accepted`` is called once the Stop is accepted, before the (long) stop itself."""

        def running() -> bool:
            return (self._task is not None and not self._task.done()
                    and self._state["state"] in ACTIVE_STATES)

        if not running() and self._retry_active() and self._state["state"] in PAUSED_STATES:
            # pm339 Q8 / design guardian 3 Dec item 1: Stop while waiting for an
            # automatic retry cancels the retry, releases the held board at once and
            # leaves the collection paused (never ended).
            car.reset_stop_rule_state(self._state)
            await self.cancel_auto_retry(OPERATOR_STOPPED_RUN_REASON_CODE)
            await self._release_held_stream(car.OPERATOR_STOP_RELEASE_REASON)
            self._state["human_pause_reason"] = OPERATOR_STOP_WHILE_WAITING_TEXT
            self._try_persist()
            self._event("operator_stop_while_waiting_for_retry", operator_identity=str(operator_identity))
            return self.status()
        if not running():
            raise MainStopRunRefused(
                "Stop this Run now is only possible while a Main Run is running "
                f"(the collection is {self._state['state']}). Nothing was stopped."
            )
        await self.cancel_auto_retry(OPERATOR_STOPPED_RUN_REASON_CODE)
        abort_task = None
        async with self._lock:
            if not running():
                raise MainStopRunRefused("The Main Run ended before the stop arrived. Nothing was stopped.")
            if self._state.get("terminal_stop_context") is None:
                slot = self._state.get("current_formal_slot")
                car.reset_stop_rule_state(self._state)
                context = {
                    "schema_version": "experiment1_main_terminal_stop.v1",
                    "requester": "operator",
                    "reason_code": OPERATOR_STOPPED_RUN_REASON_CODE,
                    "abort_reason": OPERATOR_STOPPED_ABORT_REASON,
                    # Shown only while the stop is in progress: which Run (if any) was ended is known
                    # only when the loop pauses (_pause_operator_stop), so nothing is claimed here.
                    "human_reason": "Stop this Run now was pressed; the collection is stopping safely.",
                    "desired_pause_state": "paused_by_operator",
                    "requested_at": _now(),
                    "evidence": {"operator_identity": str(operator_identity)},
                }
                abort_task = self._latch_terminal_stop_locked(
                    context,
                    event="operator_stop_run_requested",
                    event_details={"operator_identity": operator_identity, "formal_slot": slot},
                )
            else:
                abort_task = self._abort_task
                self._event(
                    "terminal_stop_request_ignored_first_cause_won",
                    ignored_requester="operator",
                    winning_reason_code=(self._state.get("terminal_stop_context") or {}).get("reason_code"),
                )
            if on_accepted is not None:
                on_accepted()
        if abort_task is not None:
            await asyncio.gather(abort_task, return_exceptions=True)
        if self._task is not None:
            await asyncio.gather(self._task, return_exceptions=True)
        return self.status()

    def _is_operator_stop_run(self) -> bool:
        return (self._state.get("terminal_stop_context") or {}).get("reason_code") == OPERATOR_STOPPED_RUN_REASON_CODE

    @staticmethod
    def _operator_stop_text(slot: int, *, outcome: str, raw: str | None = None) -> str:
        """the plain pause text after "Stop this Run now" (review).

        ``outcome``: ``"aborted"`` -- Run ``slot`` was in flight and was ended; ``"completed"`` -- Run
        ``slot`` completed as the stop arrived; ``"between"`` -- no Run was in flight and ``slot`` is
        the Run that did not start. What is recorded again follows the pair rule as the Resume applies
        it (``_apply_pair_rule``) only when the cursor is on a pair's second (even) Run, that is a
        pair's first Run has ended and its second has not, is the pair recorded again."""

        slot = int(slot)
        if outcome == "aborted":
            text = (f"Run {slot} was stopped with Stop this Run now. It was ended at once and is kept on disk "
                    "as an aborted attempt; nothing was deleted.")
            if slot % 2 == 0:
                text += (f" It was the second Run of its pair, so Runs {slot - 1} and {slot} are both recorded "
                         "again, starting with the first.")
            else:
                text += f" It is the first Run of its pair, so Run {slot} is recorded again."
        else:
            if outcome == "completed":
                text = (f"Stop this Run now arrived as Run {slot} was ending: Run {slot} completed and is kept, "
                        "so nothing was aborted.")
                upcoming = slot + 1
            else:
                text = f"Stop this Run now was pressed between Runs, before Run {slot} started, so nothing was aborted."
                upcoming = slot
            if upcoming % 2 == 0:
                first = upcoming - 1
                text += (f" Run {first}, the first Run of its pair, had ended and Run {upcoming} had not, so Runs "
                         f"{first} and {upcoming} are both recorded again when you resume; the earlier Run {first} "
                         "is kept as a set-aside attempt.")
            else:
                text += " Nothing is recorded again."
        if car.needs_power_cycle(raw):
            # follow-up (should-fix 1) the stop's SD close failed
            # (``raw`` is the stopped attempt's abort reason); the same power-cycle sentence as
            # technical validation, before the reconnect-then-Resume sentence.
            text += " " + car.POWER_CYCLE_TEXT
        return f"{text} {car.OPERATOR_STOP_RESUME_TEXT}"

    def _pause_operator_stop(self, slot, *, outcome: str, raw: str | None = None) -> None:
        next_action = (
            "continue_full_auto" if self._state.get("mode") == "full_auto" else "run_one_slot_to_retry_same_slot"
        )
        if not slot:
            slot = self._state.get("acquisition_cursor_slot") or self._state.get("current_formal_slot") or 1
        self._pause(
            "paused_by_operator",
            OPERATOR_STOPPED_RUN_REASON_CODE,
            self._operator_stop_text(int(slot), outcome=outcome, raw=raw),
            next_action=next_action,
        )

    async def request_pause_after_pair(self) -> dict:
        """"Pause after this pair": the pair in flight finishes normally and the controller
        pauses before the next pair's first (odd) slot starts -- pressed during a pair's first Run,
        after the next Run; during its second Run, after this Run. Nothing is aborted. Idempotent
        while pending; refused unless Full Auto is actively running.
        pressed while an automatic retry is pending, it withdraws the retry and the
        pause stays the operator's."""

        if self._retry_active():
            await self.cancel_auto_retry(PAUSE_AFTER_PAIR_REASON_CODE)
            # Review: the pause stays the operator's only while the collection is
            # still paused; a press after the retry's resume started falls through and
            # is recorded as an ordinary pause-after-pair request.
            if self._state["state"] in PAUSED_STATES:
                return self.status()
        async with self._lock:
            if (
                self._task is None
                or self._task.done()
                or self._state["state"] not in ACTIVE_STATES
                or self._state.get("mode") != "full_auto"
            ):
                raise RuntimeError(
                    "Pause after this pair is only possible while Full Auto collection is running."
                )
            if not self._state.get("pause_after_pair_requested"):
                self._state.update(pause_after_pair_requested=True, pause_after_pair_requested_at=_now())
                self._persist()
                self._event("pause_after_pair_requested")
            return self.status()

    async def cancel_pause_after_pair(self) -> dict:
        async with self._lock:
            if self._state.get("pause_after_pair_requested"):
                self._state.update(pause_after_pair_requested=False, pause_after_pair_requested_at=None)
                self._persist()
                self._event("pause_after_pair_cancelled")
            return self.status()

    async def trip_live_rail(self, evidence: dict) -> dict:
        """Latch one raw-Wireless Main rail trip and request supported safe abort."""

        if (
            str(evidence.get("acquisition_purpose") or "").upper() != "MAIN_EXPERIMENT"
            or str(evidence.get("signal_state") or "") != "NORMAL_EEG"
            or str(evidence.get("reason_code") or "") != "live_wireless_rail_detected"
        ):
            return self.status()
        async with self._lock:
            if self._task is None or self._task.done() or self._state["state"] not in ACTIVE_STATES:
                return self.status()
            event_slot = evidence.get("formal_slot")
            current_slot = self._state.get("current_formal_slot")
            if event_slot is not None and current_slot is not None and int(event_slot) != int(current_slot):
                return self.status()
            if self._state.get("terminal_stop_context") is not None:
                return self.status()
            channels = [str(value) for value in evidence.get("channels") or []]
            channel_text = ", ".join(channels) or "an unknown channel"
            human_reason = (
                f"Live Wireless amplifier rail detected on {channel_text}. "
                "The current Run was aborted and cannot be used. Reapply gel/check contact, "
                "wait for a clean live signal, then retry the same frozen slot from epoch 1."
            )
            durable_evidence = {
                key: evidence.get(key)
                for key in (
                    "schema_version",
                    "policy_id",
                    "run_id",
                    "attempt_id",
                    "formal_slot",
                    "acquisition_purpose",
                    "observed_at",
                    "source_sample_identity",
                    "rail_channel_mask",
                    "channels",
                    "threshold_uv",
                    "source",
                    "signal_state",
                )
            }
            context = {
                "schema_version": "experiment1_main_terminal_stop.v1",
                "requester": "live_gate",
                "reason_code": "live_wireless_rail_detected",
                "human_reason": human_reason,
                "desired_pause_state": "paused_by_gate",
                "requested_at": _now(),
                "evidence": durable_evidence,
            }
            self._state.update(
                current_run_id=evidence.get("run_id") or self._state.get("current_run_id"),
                current_attempt_id=(
                    evidence.get("attempt_id") or self._state.get("current_attempt_id")
                ),
                live_rail_safety={
                    "schema_version": "experiment1_main_live_rail_safety.v1",
                    "policy_id": str(
                        evidence.get("policy_id") or RAIL_DETECTION_POLICY_ID
                    ),
                    "status": "railed",
                    "tripped": True,
                    "reason_code": "live_wireless_rail_detected",
                    "channels": channels,
                    "rail_channel_mask": int(evidence.get("rail_channel_mask") or 0),
                    "threshold_uv": float(
                        evidence.get("threshold_uv") or RAILED_UV_THRESHOLD
                    ),
                    "observed_at": evidence.get("observed_at"),
                    "source_sample_identity": evidence.get("source_sample_identity"),
                    "run_id": evidence.get("run_id"),
                    "attempt_id": evidence.get("attempt_id"),
                    "formal_slot": evidence.get("formal_slot"),
                    "acquisition_purpose": "MAIN_EXPERIMENT",
                },
            )
            self._latch_terminal_stop_locked(
                context,
                event="live_rail_safety_tripped",
                event_details=durable_evidence,
            )
            return self.status()

    def _latch_terminal_stop_locked(
        self,
        context: dict,
        *,
        event: str,
        event_details: dict,
    ) -> asyncio.Task:
        self._stop_requested.set()
        self._state.update(
            state="stop_requested",
            current_phase="stop_requested",
            unattended_continuation_armed=False,
            pause_reason_code=context["reason_code"],
            human_pause_reason=context["human_reason"],
            next_action="wait_for_safe_abort",
            terminal_stop_context=json.loads(json.dumps(context)),
        )
        self._persist()
        self._event(event, **event_details)
        self._abort_task = asyncio.create_task(
            # an operator Stop this Run now names its own abort reason.
            self.executor.abort_current(str(context.get("abort_reason") or context["reason_code"])),
            name="experiment1-main-safe-abort",
        )
        return self._abort_task

    async def _phase_changed(self, phase: str, details: dict | None = None) -> None:
        details = details or {}
        async with self._lock:
            if self._state.get("terminal_stop_context") is None:
                self._state.update(current_phase=phase, state=phase)
            for key in (
                "current_run_id", "current_attempt_id", "epoch_progress",
                "preflight_status", "postflight_status", "sd_status",
            ):
                if key in details:
                    self._state[key] = details[key]
            self._persist()
            self._event("phase_changed", phase=phase)

    def _launch_loop(self) -> None:
        self._task = asyncio.create_task(self._run_loop(), name="experiment1-main-collection")
        self._task.add_done_callback(self._loop_task_done)

    def _loop_task_done(self, task: "asyncio.Task") -> None:
        """Backstop: an exception that still escapes the Main loop task is retrieved and named."""

        if task.cancelled():
            return
        exc = task.exception()
        if exc is not None and self._state.get("pause_reason_code") != car.LOOP_DIED_REASON_CODE:
            self._record_loop_death(exc)

    async def _run_loop(self) -> None:
        try:
            await self._run_loop_body()
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 -- a dead loop is a named pause, never silent
            self._record_loop_death(exc)
            await self._headset_hook(self._on_failure)

    async def _run_loop_body(self) -> None:
        try:
            # a fresh Start's collection-start headset reading (never on a resume).
            self._headset_health_taken_for = None
            if self._headset_health_start_pending:
                self._headset_health_start_pending = False
                if self._headset_health.enabled:
                    await self._record_headset_health(headset_health_log.PHASE_CAMPAIGN_START)
                    # Review: a Stop or Pause-after-Run during the reading.
                    if self._honour_stop_or_pause_after_reading():
                        return
            while True:
                authority = await self.executor.authority_status()
                self._sync_authority_evidence(authority)
                planned = self._planned_count(authority)
                if int(authority.get("accepted_runs") or 0) == planned and authority.get("current_slot") is None:
                    # never complete over an active block (a
                    # contact failure or a not-valid end-of-Run check after
                    # the last planned Run), as technical validation does before "complete".
                    # The collection-end hook never runs over it.
                    if (refused := self._completion_refusal()) is not None:
                        self._pause("paused_by_gate", refused[0], refused[1], next_action=refused[2])
                        return
                    self._state.update(
                        state="collection_complete", current_phase="collection_complete",
                        accepted_count=planned, current_formal_slot=None,
                        unattended_continuation_armed=False, next_action="collection_complete",
                        pause_after_pair_requested=False, pause_after_pair_requested_at=None,
                    )
                    self._persist()
                    self._event("collection_complete")
                    try:
                        # the collection-end headset reading, before the
                        # restore; a cancel during the reading still runs the restore.
                        await self._record_headset_health_end()
                    finally:
                        await self._headset_hook(self._on_end)
                    return
                if (
                    authority.get("current_slot") is None
                    and int(authority.get("provisional_acquired_count") or 0) == planned
                ):
                    self._state.update(
                        state="acquisition_complete_deferred_reconciliation",
                        current_phase="acquisition_complete_deferred_reconciliation",
                        current_formal_slot=None,
                        acquisition_cursor_slot=None,
                        accepted_count=int(authority.get("accepted_runs") or 0),
                        provisional_acquired_count=planned,
                        acquired_pending_sd_count=int(
                            authority.get("acquired_pending_sd_count")
                            or authority.get("pending_sd_count")
                            or 0
                        ),
                        pending_qc_count=int(authority.get("pending_qc_count") or 0),
                        unattended_continuation_armed=False,
                        next_action="reconcile_deferred_sd_qc_and_formal_acceptance",
                        pause_after_pair_requested=False,
                        pause_after_pair_requested_at=None,
                    )
                    self._persist()
                    self._event("provisional_acquisition_complete")
                    # all planned Runs are acquired (SD/QC reconciliation is deferred and
                    # records nothing) the collection-end headset reading. Once
                    # collection session, so a later collection_complete adds no second line.
                    await self._record_headset_health_end()
                    return
                if self._pause_after_pair_due(authority.get("current_slot")) and not self._stop_requested.is_set():
                    # pair boundary: the previous pair is done (its own boundary scans
                    # ran inside its slots); the next pair's first slot has not started.
                    self._pause_after_pair(authority.get("current_slot"))
                    return
                try:
                    self._require_ready(authority)
                except MainCollectionGateError as exc:
                    self._pause(
                        "paused_by_gate",
                        exc.reason_code,
                        exc.reason,
                        next_action=exc.next_action,
                        retry=True,
                    )
                    return
                slot = int(authority["current_slot"])
                # the between-Runs headset reading, before this slot's Run starts
                # (no Run is active here; the previous slot's own boundary scan ran inside
                # it). Once per slot per loop generation; then the boundary checks above
                # run again, so a Pause-after-Run or a gate change during the reading is
                # honoured before the Run starts. Nothing in the state changes for it.
                health_key = (
                    self._state.get("controller_session_id"),
                    self._state.get("controller_generation"),
                    slot,
                )
                if self._headset_health.enabled and self._headset_health_taken_for != health_key:
                    self._headset_health_taken_for = health_key
                    await self._record_headset_health(headset_health_log.PHASE_BETWEEN_RUNS, run_slot=slot)
                    # Review: a Stop, a terminal stop or a Pause-after-Run
                    # pressed during the reading pauses here; no slot is executed.
                    if self._honour_stop_or_pause_after_reading(slot):
                        return
                    continue
                if self._stop_requested.is_set() and self._is_operator_stop_run():
                    # Stop this Run now latched between Runs: the next Run is never started.
                    self._pause_operator_stop(slot, outcome="between")
                    return
                self._state.update(current_formal_slot=slot, accepted_count=int(authority.get("accepted_runs") or 0))
                self._persist()
                outcome = await self.executor.execute_slot(slot, self._stop_requested, self._phase_changed)
                if (
                    outcome.get("status") == "aborted"
                    and not self._stop_requested.is_set()
                    and self._state.get("terminal_stop_context") is None
                    and str(outcome.get("abort_reason") or "").strip()
                ):
                    # the system aborted this Run (no operator Stop, no live-rail
                    # latch) and the attempt says why: a gate pause with that reason, not
                    # an operator abort. A new attempt on resume; if this was a pair's second Run, the resume
                    # records the whole pair again (pair interruption rule, _restart_interrupted_pair).
                    self._state.update(
                        current_run_id=outcome.get("run_id", self._state.get("current_run_id")),
                        current_attempt_id=outcome.get("attempt_id", self._state.get("current_attempt_id")),
                    )
                    self._pause(
                        "paused_by_gate",
                        SYSTEM_ABORT_REASON_CODE,
                        str(outcome["abort_reason"]).strip(),
                        # Review: the same mode-dependent next action as an operator abort.
                        next_action=(
                            "continue_full_auto"
                            if self._state.get("mode") == "full_auto"
                            else "run_one_slot_to_retry_same_slot"
                        ),
                        retry=True,
                    )
                    return
                if self._stop_requested.is_set() or outcome.get("status") == "aborted":
                    self._state.update(
                        current_run_id=outcome.get("run_id", self._state.get("current_run_id")),
                        current_attempt_id=outcome.get("attempt_id", self._state.get("current_attempt_id")),
                    )
                    if self._is_operator_stop_run():
                        # what the stop actually did to this slot decides the text.
                        status = str(outcome.get("status") or "")
                        # of (should-fix 2) the stop path reports "aborted" whenever
                        # Stop was requested; the attempt's real on-disk status says whether the Run in
                        # fact completed (safely acquired) as the stop arrived.
                        on_disk = str(outcome.get("attempt_status") or "").upper()
                        if status in ("accepted", "provisionally_acquired") or on_disk in _SAFELY_ACQUIRED:
                            self._pause_operator_stop(slot, outcome="completed")
                        elif outcome.get("attempt_id") or outcome.get("run_id"):
                            self._pause_operator_stop(
                                slot, outcome="aborted", raw=str(outcome.get("abort_reason") or "") or None
                            )
                        else:
                            self._pause_operator_stop(slot, outcome="between")
                        return
                    context = self._state.get("terminal_stop_context") or {
                        "requester": "operator",
                        "reason_code": "operator_abort",
                        "human_reason": (
                            "The current attempt was preserved as ABORTED. An explicit retry "
                            "starts a new attempt; if the pair's first Run had already ended, both Runs of "
                            "the pair are recorded again."
                        ),
                        "desired_pause_state": "paused_by_operator",
                    }
                    next_action = (
                        "continue_full_auto"
                        if self._state.get("mode") == "full_auto"
                        else "run_one_slot_to_retry_same_slot"
                    )
                    self._pause(
                        str(context.get("desired_pause_state") or "paused_by_gate"),
                        str(context.get("reason_code") or "terminal_stop_requested"),
                        str(context.get("human_reason") or "The current attempt was aborted."),
                        next_action=next_action,
                    )
                    return
                if outcome.get("status") == "provisionally_acquired":
                    self._state.update(
                        last_successful_phase="provisionally_acquired",
                        provisional_acquired_count=int(
                            outcome.get("provisional_acquired_count")
                            or int(self._state.get("provisional_acquired_count") or 0) + 1
                        ),
                        acquired_pending_sd_count=int(
                            outcome.get("acquired_pending_sd_count")
                            or int(self._state.get("acquired_pending_sd_count") or 0) + 1
                        ),
                        current_run_id=outcome.get("run_id"),
                        current_attempt_id=outcome.get("attempt_id"),
                        current_phase="advancing_provisional_acquisition",
                        state="advancing",
                        # a safely acquired slot ends a retry streak (kept while a restarted pair's first Run is re-run)
                        auto_retry_streak=self._end_retry_streak_for_slot(slot),
                    )
                    self._persist()
                    self._event(
                        "slot_provisionally_acquired",
                        slot=slot,
                        attempt_id=outcome.get("attempt_id"),
                    )
                    if self._state["mode"] == "single_run" and slot % 2 == 0:
                        self._state.update(
                            state="idle",
                            current_phase="single_run_provisionally_acquired",
                            unattended_continuation_armed=False,
                            next_action="reconcile_deferred_sd_qc_and_formal_acceptance",
                        )
                        self._persist()
                        return
                    continue
                if outcome.get("status") != "accepted":
                    reason_code = str(outcome.get("reason_code") or outcome.get("status") or "required_gate_failed")
                    reason = str(outcome.get("reason") or "A required server-owned check did not pass.")
                    self._state["acquired_pending_sd_count"] = int(outcome.get("acquired_pending_sd_count") or 0)
                    if outcome.get("storage_check") is not None:
                        self._state["storage_check"] = json.loads(
                            json.dumps(outcome["storage_check"])
                        )
                    self._pause(
                        "paused_by_gate",
                        reason_code,
                        reason,
                        next_action=str(outcome.get("next_action") or "continue_full_auto"),
                        retry=True,
                        block_kind=outcome.get("block_kind"),
                        repeat_from_run=outcome.get("repeat_from_run"),
                    )
                    return
                self._state.update(
                    last_successful_phase="accepted",
                    accepted_count=int(
                        outcome.get("accepted_count") if "accepted_count" in outcome else slot
                    ),
                    current_run_id=outcome.get("run_id"),
                    current_attempt_id=outcome.get("attempt_id"),
                    current_phase="advancing",
                    state="advancing",
                    auto_retry_streak=self._end_retry_streak_for_slot(slot),  # an accepted slot ends a retry streak
                )
                self._persist()
                self._event(
                    "slot_accepted",
                    slot=slot,
                    attempt_id=outcome.get("attempt_id"),
                    acceptance=outcome.get("acceptance_mode") or "operator",
                )
                if self._state["mode"] == "single_run" and slot % 2 == 0:
                    self._state.update(
                        state="idle", current_phase="single_run_complete",
                        unattended_continuation_armed=False,
                        next_action="start_full_auto_or_run_one_slot",
                    )
                    self._persist()
                    return
        except asyncio.CancelledError:
            self._retry_candidate = None
            raise
        except Exception as exc:
            self._pause("failed_internal", "unexpected_internal_exception", f"{type(exc).__name__}: {exc}")
            await self._headset_hook(self._on_failure)
        finally:
            # PM pm165: the collection owns the stream between Runs. Whichever way
            # the loop ends, a stream a completed Run held is released before any
            # automatic retry is scheduled (a retry then reconnects, as a person would).
            # eeg-review F5: a release failure never skips the retry scheduling below
            # and never turns this pause into a dead loop.
            try:
                await self._settle_held_stream()
            except Exception:  # noqa: BLE001 -- logged; the pause stands
                logger.exception("Main collection: the held EEG stream release failed at the loop's exit")
            candidate, self._retry_candidate = self._retry_candidate, None
            if candidate is not None:
                try:
                    self._schedule_retry(candidate)
                except Exception:  # pragma: no cover - defensive: never break the pause
                    logger.exception("Main automatic retry could not be scheduled")

    async def _apply_pair_rule(
        self, authority: dict, interruption: dict, *, mode: str, from_retry: bool
    ) -> dict | None:
        """Apply the pair interruption rule before any Run starts (every resume, and every start).

        Every half-recorded pair anywhere in the sequence is restarted, not only the one at the cursor (an
        earlier pair superseded while paused moves the cursor back to an odd slot but leaves a later half pair
        in place). Fail closed: the collection pauses (and an automatic retry's resume is refused) if the rule
        cannot be applied. Returns the authority to continue with, or None when the collection was paused.
        """

        cursor = authority.get("acquisition_cursor_slot", authority.get("current_slot"))
        even_cursor = cursor is not None and int(cursor) % 2 == 0
        hook = getattr(self.executor, "restart_interrupted_pair", None)
        if not callable(hook) and not even_cursor:
            return authority  # no registry to scan, and the cursor is not inside a pair: nothing to apply
        try:
            restarted = await self._restart_interrupted_pair(interruption, require=even_cursor)
        except _PairRestartBlocked as exc:
            self._pause("paused_by_gate", exc.reason_code, exc.reason, next_action=exc.next_action)
            self._refuse_retry_repause(from_retry)
            return None
        if restarted:
            authority = await self.executor.authority_status()
            self._sync_authority_evidence(authority)
            try:
                self._require_ready(authority)
            except MainCollectionGateError as exc:
                self._pause("paused_by_gate", exc.reason_code, exc.reason, next_action=exc.next_action)
                self._refuse_retry_repause(from_retry)
                return None
        return authority

    async def _restart_interrupted_pair(self, interruption: dict, *, require: bool = True) -> list:
        """the operator pair interruption rule, Main side.

        Called on a resume whose acquisition cursor is on an EVEN slot (the pair's first Run has ended and its
        second has not); every resume follows an interruption. The executor supersedes the pair through the
        provenance finality path (the first Run is kept as a superseded attempt with the reason, in content-
        addressed evidence and the pair ledger) and the cursor returns to the odd slot. Main applies the rule
        at resume time, not at pause time, so that a pause caused by a failed boundary contact scan can still
        be resolved through that scan's own pair recovery first (both supersede the same pair generation).
        Fails closed: if the hook is not wired, raises, finds nothing to restart, or the analysis has started,
        ``_PairRestartBlocked`` is raised and the caller keeps the collection paused, so the second Run is
        never recorded alone. ``pair_restarts`` in the controller state is a convenience copy only; the
        authoritative record is the provenance pair state and the pair ledger.
        """

        hook = getattr(self.executor, "restart_interrupted_pair", None)
        if not callable(hook):
            self._note_pair_restart_error("the pair restart is not wired to the attempt registry")
            raise _PairRestartBlocked.failed()
        try:
            result = await asyncio.to_thread(hook, dict(interruption))
            if asyncio.iscoroutine(result):
                result = await result
        except Exception as exc:  # noqa: BLE001 -- every failure keeps the collection paused
            self._note_pair_restart_error(f"{type(exc).__name__}: {exc}")
            # eeg.acquisition.attempts.PairRestartAnalysisStartedError (matched by its reason code, no import cycle)
            if getattr(exc, "reason_code", None) == PAIR_RESTART_ANALYSIS_STARTED_REASON_CODE:
                raise _PairRestartBlocked.analysis_started() from exc
            if getattr(exc, "reason_code", None) == PAIR_RESTART_RECORD_INCOMPLETE_REASON_CODE:
                raise _PairRestartBlocked.record_incomplete() from exc
            raise _PairRestartBlocked.failed() from exc
        restarted = list(result or [])
        if not restarted:
            if require:
                self._note_pair_restart_error("no half-recorded pair was found for the even slot the cursor is on")
                raise _PairRestartBlocked.failed()
            return []
        first = restarted[0]
        self._state["auto_retry_streak_floor_slot"] = int(first.get("even_slot") or 0) or None
        self._state["pair_restarts"] = list(self._state.get("pair_restarts") or []) + [
            {
                "odd_slot": r.get("odd_slot"), "even_slot": r.get("even_slot"), "pair_id": r.get("pair_id"),
                "superseded_generation": r.get("generation"), "kept_partner_attempt_key": r.get("odd_attempt_key"),
                "interruption": dict(interruption), "restarted_at": _now(),
            }
            for r in restarted
        ]
        self._state.pop("pair_restart_error", None)
        self._persist()
        self._event("pair_restarted_after_interruption", pairs=[r.get("pair_id") for r in restarted])
        return restarted

    def _note_pair_restart_error(self, text: str) -> None:
        logger.error("Main pair restart after an interruption could not be applied: %s", text)
        self._state["pair_restart_error"] = text

    def _end_retry_streak_for_slot(self, slot: int) -> int:
        """The retry streak after ``slot`` is safely acquired: 0, unless ``slot`` comes before the interrupted
        second Run of a restarted pair (its first Run being re-recorded), when the streak is kept."""

        floor = self._state.get("auto_retry_streak_floor_slot")
        if floor is not None and int(slot) < int(floor):
            return int(self._state.get("auto_retry_streak") or 0)
        self._state["auto_retry_streak_floor_slot"] = None
        car.reset_accepted_run(self._state)
        return 0

    async def _headset_hook(self, hook) -> None:
        if hook is None:
            return
        try:
            # Blocking ADB work: off the event loop.
            result = await asyncio.to_thread(hook)
            if isinstance(result, dict):
                self._state["headset_restore"] = result
                self._persist()
        except Exception:  # pragma: no cover - never break the controller
            pass

    # ------------------------------------------------- headset health
    def _run_is_active(self) -> bool:
        """guard: True while a Run is in progress. Fail closed: unreadable = active.

        Two sources, either one refuses: the controller's own phase (the executor's Run
        phases, ``RUN_IN_PROGRESS_STATES``) and, when wired, the protocol manager's
        ``active_run`` (``run_active``). An exception reading either is treated as a Run
        in progress."""

        try:
            state = self._state.get("state")
            if not isinstance(state, str) or state in RUN_IN_PROGRESS_STATES:
                return True
            if self._run_active is None:
                return False
            return bool(self._run_active())
        except Exception:  # noqa: BLE001 -- unreadable active-Run state: refuse the reading
            logger.warning("[headset-health] the Main active-Run guard could not be read; reading refused",
                           exc_info=True)
            return True

    async def _recovery_running(self) -> bool:
        """True if an automatic recovery (which may reconnect the board) is still running.

        The recovery launches this loop from its last step (the Re-arm, after any board
        reconnect and contact check), so its task may still be finishing: wait for it,
        bounded, without cancelling it. Fail closed: an unreadable retry state counts as
        running."""

        try:
            if self._retry_phase != "recovering":
                return False
            task = self._retry_task
            if task is None or task.done() or task is asyncio.current_task():
                return self._retry_phase == "recovering"
            await asyncio.wait({task}, timeout=HEADSET_HEALTH_RECOVERY_WAIT_S)
            return self._retry_phase == "recovering"
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 -- unreadable: refuse the reading
            logger.warning("[headset-health] the Main recovery state could not be read; reading refused",
                           exc_info=True)
            return True

    async def _headset_health_worker(self, fn) -> None:
        try:
            await asyncio.to_thread(fn)
        except Exception:  # noqa: BLE001 -- a failed reading stops nothing
            logger.exception("[headset-health] the Main reading could not be taken")

    async def _record_headset_health(self, phase: str, *, run_slot: int | None = None) -> None:
        """take one headset health reading off the event loop and append it.

        Never raises (except a cancel of the collection loop task itself, which first
        waits for the worker thread, as part B's ``CampaignOrchestrator`` does). Refused,
        with a ``refused: run_active`` line and no ADB traffic, while a Run is active or
        the active-Run state cannot be read; refused with ``refused: recovery_active``
        while an automatic recovery is still running. It reads the controller state and
        never writes it: no pause, no attempt, no retry streak or limit change."""

        if not self._headset_health.enabled:
            return
        try:
            refusal = None
            if await self._recovery_running():
                refusal = HEADSET_HEALTH_REFUSED_RECOVERY_ACTIVE
            elif self._run_is_active():
                refusal = headset_health_log.REFUSED_RUN_ACTIVE
            st = self._state
            details = dict(
                campaign_id=st.get("controller_session_id"),
                purpose="main",
                run_slot=run_slot,
                completed_runs=max(
                    int(st.get("accepted_count") or 0), int(st.get("provisional_acquired_count") or 0)
                ),
            )
            if refusal is not None:
                fn = functools.partial(self._headset_health.record_refusal, phase, refusal, **details)
            else:
                fn = functools.partial(self._headset_health.capture_and_record, phase, **details)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 -- never breaks the collection
            logger.exception("[headset-health] Main %s reading could not be prepared", phase)
            return
        inner = asyncio.ensure_future(self._headset_health_worker(fn))
        try:
            await asyncio.shield(inner)
        except asyncio.CancelledError:
            task = asyncio.current_task()
            if inner.cancelled() and not (task is not None and task.cancelling()):
                # Only the reading was cancelled, not the collection: noted, nothing stops.
                logger.warning("[headset-health] Main %s reading was cancelled; the collection continues", phase)
                return
            # The loop task is being cancelled: a worker thread cannot be stopped, so wait
            # for it (its line is still written) before the cancel propagates.
            try:
                await inner
            except asyncio.CancelledError:
                pass
            raise

    def _honour_stop_or_pause_after_reading(self, slot: int | None = None) -> bool:
        """/ review: after a start or between-Runs reading, honour a
        Stop, a latched terminal stop or a Pause-after-Run pressed during it.

        Takes the same pause the loop takes for an operator Stop (the latched
        ``terminal_stop_context`` decides the pause state and reason) or for a
        Pause-after-Run, without executing a slot: no ``execute_slot`` call, no attempt.
        Returns True when the collection was paused (the loop must return)."""

        if self._is_operator_stop_run():
            # Stop this Run now during a between-Runs reading: nothing was aborted.
            self._pause_operator_stop(slot, outcome="between")
            return True
        if self._stop_requested.is_set() or self._state.get("terminal_stop_context") is not None:
            context = self._state.get("terminal_stop_context") or {
                "requester": "operator",
                "reason_code": "operator_abort",
                "human_reason": (
                    "Stopped between Runs, before the next Run started; no attempt was made. "
                    "An explicit retry starts the next Run."
                ),
                "desired_pause_state": "paused_by_operator",
            }
            next_action = (
                "continue_full_auto"
                if self._state.get("mode") == "full_auto"
                else "run_one_slot_to_retry_same_slot"
            )
            self._pause(
                str(context.get("desired_pause_state") or "paused_by_gate"),
                str(context.get("reason_code") or "terminal_stop_requested"),
                str(context.get("human_reason") or "The collection was stopped between Runs."),
                next_action=next_action,
            )
            return True
        if slot is not None and self._pause_after_pair_due(slot):
            self._pause_after_pair(slot)
            return True
        return False

    def _pause_after_pair_due(self, next_slot) -> bool:
        """a pending "Pause after this pair" pauses only at a pair boundary (the next slot is
        the first, odd, Run of a pair, or unknown); inside a pair it waits for the pair's second Run."""

        if not self._state.get("pause_after_pair_requested"):
            return False
        return next_slot is None or int(next_slot) % 2 == 1

    def _pause_after_pair(self, next_slot) -> None:
        ended = int(next_slot) - 1 if next_slot else None
        head = (
            f"Paused after the pair Runs {ended - 1} and {ended} at the operator's request (Pause after this pair). "
            if ended and ended >= 2 else "Paused at the operator's request (Pause after this pair). "
        )
        self._pause(
            "paused_by_operator",
            PAUSE_AFTER_PAIR_REASON_CODE,
            head + (f"Nothing was lost. Press Resume to continue with Run {int(next_slot)}."
                    if next_slot else "Nothing was lost. Press Resume to continue."),
            next_action="continue_full_auto",
        )

    async def _record_headset_health_end(self) -> None:
        """the collection-end reading, once per collection session."""

        session = self._state.get("controller_session_id")
        if session is not None and self._headset_health_end_taken_for == session:
            return
        self._headset_health_end_taken_for = session
        await self._record_headset_health(headset_health_log.PHASE_CAMPAIGN_END)

    def _pause(
        self,
        state: str,
        reason_code: str,
        reason: str,
        *,
        next_action: str = "continue_full_auto",
        retry: bool = False,
        block_kind: str | None = None,
        repeat_from_run: int | None = None,
    ) -> None:
        # ``block_kind`` / ``repeat_from_run``: the boundary block behind a pair-repeat
        # pause (``post_scan_not_valid`` for a not-valid end-of-Run contact check, None
        # otherwise) and the odd Run the pair is recorded again from, kept on the state
        # so the Main panels word the pause by its kind. Every pause sets both.
        # ``retry=True`` only from the run loop's own gate/failure pauses; the
        # decision is made here, the retry is scheduled once the loop has returned.
        if retry:
            # risk 4: an abort that also failed the SD close or left the board
            # needing configuration recovery is never retried (the classifier refuses
            # it); the pause names the power cycle instead.
            reason = car.with_power_cycle_instruction(reason)
        self._pause_seq += 1
        # B3: every pause ends boundary-contact sharing, mirroring
        # eeg.campaign.CampaignOrchestrator._pause's "every pause ends
        # sharing, so the resumed Run takes a fresh scan" -- this is the one
        # method every Main pause path (gate pause, operator-abort pause,
        # internal-failure pause) already funnels through.
        self._invalidate_boundary(
            "retry" if reason_code in {"terminal_stop_requested", "operator_abort", OPERATOR_STOPPED_RUN_REASON_CODE}
            else "pause"
        )
        self._state.update(
            state=state,
            current_phase=state,
            pause_reason_code=reason_code,
            human_pause_reason=reason,
            pause_block_kind=block_kind,
            pause_block_repeat_from_run=repeat_from_run,
            next_action=next_action,
            unattended_continuation_armed=False,
            pause_after_pair_requested=False,
            pause_after_pair_requested_at=None,
        )
        self._persist()
        self._event("collection_paused", reason_code=reason_code, reason=reason)
        self._retry_candidate = (
            self._retry_candidate_for(state, reason_code, reason) if retry else None
        )

    # ------------------------------------------------ automatic retry
    def _policy(self):
        if not self._auto_retry_resolved:
            source = self._auto_retry_source
            if source is not None and not isinstance(source, car.AutoRetryPolicy) and callable(source):
                source = source()
            self._auto_retry_policy = source
            self._auto_retry_resolved = True
        return self._auto_retry_policy

    def _retry_active(self) -> bool:
        task = self._retry_task
        return task is not None and not task.done() and task is not asyncio.current_task()

    def _retry_candidate_for(self, pause_state: str, reason_code: str, reason: str) -> dict | None:
        """What a retry would recover from, or None when this pause is never retried.

        Never: no policy; not a gate pause of Full Auto; any latched terminal stop
        (operator abort, live-rail trip); a code in ``MAIN_NEVER_RETRIED_PAUSE_CODES``; a
        cause the shared classifier does not name (a contact failure naming channels
        included)."""

        if self._policy() is None:
            return None
        if pause_state != "paused_by_gate" or self._state.get("mode") != "full_auto":
            return None
        if self._stop_requested.is_set() or self._state.get("terminal_stop_context") is not None:
            return None
        if str(reason_code or "").strip().lower() in MAIN_NEVER_RETRIED_PAUSE_CODES:
            return None
        if car.is_contact_qc_failure(reason):
            return None
        cause = car.classify_retry_cause(reason_code, reason)
        if cause is None:
            return None
        return {"cause": cause, "run_index": self._state.get("current_formal_slot"),
                "reason_code": reason_code, "raw_reason": reason}

    def _schedule_retry(self, candidate: dict) -> None:
        """Arm the next automatic retry for the CURRENT pause, or give up for a person."""

        policy = self._policy()
        if policy is None or self._state.get("state") != "paused_by_gate":
            return
        streak = int(self._state.get("auto_retry_streak") or 0)
        original = candidate.get("original_reason")
        if original is None:
            original = self._state.get("human_pause_reason")
        # the same check failing for the same reason twice in a row, or 30 minutes of
        # automatic retries of this Run, stops the retrying and leaves the pause to a person.
        now = float(policy.clock())
        stop = car.retry_stop_rule(
            self._state, candidate, now=now, time_limit_s=policy.retry_time_limit_s,
            same_failure_stop=policy.same_failure_stop,
        )
        if stop is not None:
            self._give_up({**candidate, "original_reason": original}, stop[0], stop[1])
            return
        if streak >= policy.max_retries:
            self._give_up({**candidate, "original_reason": original}, "exhausted",
                          f"automatic recovery was tried {policy.max_retries} times and did not succeed")
            return
        number = streak + 1
        # a wait that would cross the Run's 30-minute deadline is cut to the time left.
        wait = car.shortened_wait(
            self._state, candidate.get("run_index"), now, policy.wait_for(number), policy.retry_time_limit_s)
        now = float(policy.clock())
        pending = {
            "retry_id": uuid.uuid4().hex,
            "campaign_id": self._state.get("controller_session_id"),
            "retry_number": number,
            "max_retries": policy.max_retries,
            "cause": candidate["cause"],
            "run_index": candidate.get("run_index"),
            "reason_code": candidate.get("reason_code"),
            "wait_s": wait,
            "deadline_wait": wait < policy.wait_for(number),
            "scheduled_at": now,
            "due_at": now + wait,
            "original_reason": original,
        }
        previous_reason = self._state.get("human_pause_reason")
        self._state["auto_retry_streak"] = number
        self._state["auto_retry_pending"] = pending
        self._state["human_pause_reason"] = car.retry_pause_text(
            original, wait_s=wait, number=number, max_retries=policy.max_retries,
            cause=candidate["cause"], purpose="main",
        )
        if pending["deadline_wait"]:
            self._state["human_pause_reason"] = car.deadline_wait_text(
                original, wait_s=wait, limit_s=policy.retry_time_limit_s, purpose="main")
        if not self._try_persist():
            # never a "will try to recover by itself" screen with no
            # retry task behind it. Roll the pending retry back and give up by name.
            self._state["auto_retry_streak"] = streak
            self._state["auto_retry_pending"] = None
            self._state["human_pause_reason"] = previous_reason
            self._give_up({**candidate, "original_reason": original}, "not_retried",
                          f"the collection state could not be saved ({self._persist_error}), "
                          "so no automatic retry was started")
            return
        try:
            self._event("auto_retry_scheduled", retry_number=number, cause=candidate["cause"], wait_s=wait)
        except Exception as exc:  # noqa: BLE001 -- the retry still runs; the state is saved
            logger.error("Main controller event could not be written (%s: %s)", type(exc).__name__, exc)
        logger.warning("Main collection: automatic retry %d of %d after %s (slot %s) in %.0f s",
                       number, policy.max_retries, candidate["cause"], candidate.get("run_index"), wait)
        self._retry_cancel_reason = None
        self._retry_task = asyncio.get_running_loop().create_task(
            self._run_retry(pending, candidate, self._pause_seq), name=f"main-auto-retry-{number}"
        )

    def _retry_blocker(self, pending: dict, seq: int) -> str | None:
        if self._retry_cancel_reason:
            return self._retry_cancel_reason
        if self._state.get("state") != "paused_by_gate":
            return "collection_no_longer_paused"
        if seq != self._pause_seq:
            return "collection_paused_again"
        if self._state.get("controller_session_id") != pending.get("campaign_id"):
            return "different_collection"
        if self._state.get("terminal_stop_context") is not None:
            return "terminal_stop_latched"
        return None

    async def _run_retry(self, pending: dict, candidate: dict, seq: int) -> None:
        policy = self._policy()
        token = car.IN_AUTO_RETRY.set(True)
        entry = dict(pending)
        result: dict = {}
        try:
            self._retry_phase = "waiting"
            try:
                loop_task = self._task
                if loop_task is not None and not loop_task.done() and loop_task is not asyncio.current_task():
                    await asyncio.wait({loop_task})
                await policy.sleep(pending["wait_s"])
            except asyncio.CancelledError:
                self._finish_retry(entry, "cancelled", self._retry_cancel_reason or "cancelled", result)
                return
            blocker = self._retry_blocker(pending, seq)
            if blocker is not None:
                self._finish_retry(entry, "cancelled", blocker, result)
                return
            if pending.get("deadline_wait") or car.time_is_up(
                    self._state, pending.get("run_index"), policy.clock(), policy.retry_time_limit_s):
                # no recovery or attempt starts at or after the Run's 30-minute deadline
                # (a wait cut to the time left always ends here, whatever the wall clock says).
                self._finish_retry(entry, car.RETRY_TIME_LIMIT_REACHED, car.stop_pause_text(
                    car.RETRY_TIME_LIMIT_REACHED, candidate, limit_s=policy.retry_time_limit_s), result)
                return
            self._retry_phase = "recovering"
            entry["recovery_started_at"] = float(policy.clock())
            try:
                result = dict(await policy.actions.recover(
                    cause=pending["cause"],
                    campaign={**self.status(), "purpose": "main"},
                    should_continue=car.RetryContinue(
                        lambda: self._retry_cancel_reason,
                        lambda: car.time_is_up(
                            self._state, pending.get("run_index"), policy.clock(), policy.retry_time_limit_s)),
                ) or {})
            except asyncio.CancelledError:
                self._finish_retry(entry, "cancelled", self._retry_cancel_reason or "cancelled", result)
                return
            except Exception as exc:  # noqa: BLE001 -- a broken recovery is a failed retry
                result = {"resumed": False, "reason": f"{type(exc).__name__}: {exc}", "steps": []}
        finally:
            self._retry_phase = None
            car.IN_AUTO_RETRY.reset(token)
        if self._retry_cancel_reason and not result.get("resumed"):
            self._finish_retry(entry, "cancelled", self._retry_cancel_reason, result)
        elif result.get("operator_active"):
            self._finish_retry(entry, "cancelled", "operator_activity", result)
        elif result.get("resumed"):
            self._finish_retry(entry, "resumed", None, result)
        elif result.get("contact_qc_failure"):
            self._finish_retry(entry, "stopped_contact_qc_failure",
                               result.get("reason") or "a contact check failed naming channels", result)
        elif result.get("needs_human") and not car.is_time_limit_refusal(result):
            self._finish_retry(entry, "needs_human", result.get("reason") or "needs a person", result)
        elif car.time_is_up(self._state, pending.get("run_index"), policy.clock(),
                                policy.retry_time_limit_s):
            # the deadline passed while recovering and no attempt began.
            self._finish_retry(entry, car.RETRY_TIME_LIMIT_REACHED, car.stop_pause_text(
                car.RETRY_TIME_LIMIT_REACHED, candidate, limit_s=policy.retry_time_limit_s), result)
        else:
            next_cause = car.cause_after_failed_recovery(candidate["cause"], result.get("reason"))
            self._finish_retry(entry, "recovery_failed", result.get("reason") or "recovery failed", result,
                               next_candidate={**candidate, "cause": next_cause,
                                               "from_failed_recovery": True,
                                               "recovery_step": car.failed_recovery_step(result),
                                               "recovery_reason": result.get("reason"),
                                               "original_reason": pending.get("original_reason")})

    def _finish_retry(self, entry: dict, outcome: str, reason: str | None, result: dict,
                      *, next_candidate: dict | None = None) -> None:
        policy = self._policy()
        entry = {**entry, "outcome": outcome, "reason": reason,
                 "steps": list(result.get("steps") or []),
                 "finished_at": float(policy.clock()) if policy is not None else _now()}
        pending = self._state.get("auto_retry_pending")
        own = isinstance(pending, dict) and pending.get("retry_id") == entry.get("retry_id")
        if own:
            self._state["auto_retry_pending"] = None
        self._state.setdefault("auto_retries", []).append(entry)
        still_paused = self._state.get("state") in PAUSED_STATES
        if own and still_paused and outcome in car.STOP_PAUSE_CODES:
            self._state["pause_reason_code"] = car.STOP_PAUSE_CODES[outcome]
            self._state["human_pause_reason"] = reason
        if still_paused and outcome in ("cancelled", "needs_human", "stopped_contact_qc_failure"):
            same_pause = own or self._state.get("human_pause_reason", "").startswith(
                str(entry.get("original_reason") or "\0"))
            base = entry.get("original_reason") if same_pause else self._state.get("human_pause_reason")
            if outcome == "cancelled":
                if own:
                    self._state["human_pause_reason"] = base
            else:
                if outcome == "stopped_contact_qc_failure":
                    from eeg.protocol_execution import boundary_contact

                    why = ("a contact check failed naming channels, it is not retried. "
                           f"{boundary_contact.CONTACT_REMEDY_TEXT}")
                else:
                    why = str(reason or "it needs a person")
                self._state["human_pause_reason"] = f"{base or ''} Automatic recovery stopped: {why}. It needs you now.".strip()
        self._try_persist()  # a failed save never loses the ledger row/event
        self._record_retry(entry)
        if outcome == "recovery_failed" and own and still_paused and next_candidate is not None:
            self._schedule_retry(next_candidate)

    def _give_up(self, candidate: dict, outcome: str, reason: str) -> None:
        policy = self._policy()
        entry = {
            "retry_id": uuid.uuid4().hex, "campaign_id": self._state.get("controller_session_id"),
            "retry_number": None, "max_retries": policy.max_retries if policy else None,
            "cause": candidate.get("cause"), "run_index": candidate.get("run_index"),
            "reason_code": candidate.get("reason_code"), "wait_s": None, "scheduled_at": None,
            "outcome": outcome, "reason": reason, "steps": [],
            "finished_at": float(policy.clock()) if policy else _now(),
        }
        self._state["auto_retry_pending"] = None
        self._state.setdefault("auto_retries", []).append(entry)
        original = candidate.get("original_reason")
        if original is None:
            original = self._state.get("human_pause_reason") or ""
        self._state["human_pause_reason"] = car.give_up_pause_text(original, reason, candidate.get("cause"))
        if outcome in car.STOP_PAUSE_CODES:
            # its own pause code and a plain line naming the check and the reason.
            self._state["pause_reason_code"] = car.STOP_PAUSE_CODES[outcome]
            self._state["human_pause_reason"] = reason
        self._try_persist()  # a failed save never loses the ledger row/event
        self._record_retry(entry)
        # pm343 (A1 consistency): a give-up after a stream loss sets EEG Off.
        car.eeg_off_after_stream_loss_give_up(self.executor, candidate.get("cause"))

    def _record_retry(self, entry: dict) -> None:
        """Durable ledger (``campaign_auto_retries.json``, purpose main) + event + log."""

        text = car.describe(entry)
        (logger.info if entry.get("outcome") == "resumed" else logger.warning)("Main collection: %s", text)
        try:
            car.append_ledger(self._ledger_root, {**entry, "purpose": "main"})
        except Exception as exc:  # noqa: BLE001 -- never breaks the pause
            self._state["auto_retry_ledger_error"] = f"{type(exc).__name__}: {exc}"
            logger.warning("Main automatic retry ledger not written: %s", exc)
        try:
            self._event("auto_retry_finished", retry_number=entry.get("retry_number"),
                        cause=entry.get("cause"), outcome=entry.get("outcome"), reason=entry.get("reason"))
        except Exception:  # pragma: no cover - defensive
            pass

    def _request_retry_cancel(self, reason: str) -> None:
        if not self._retry_active():
            return
        if not self._retry_cancel_reason:
            self._retry_cancel_reason = reason
        if self._retry_phase in (None, "waiting"):
            self._retry_task.cancel()

    async def cancel_auto_retry(self, reason: str = "operator_cancel") -> str:
        """Withdraw any automatic retry (operator abort, pause-after-pair, resume).

        Returns ``"cancelled"`` (a pending/waiting retry was withdrawn and recorded),
        ``"cancel_requested"`` (one already recovering was told to stop) or
        ``"no_retry_pending"`` (nothing was active, so nothing was cancelled).

        A waiting retry is cancelled at once and recorded; one already recovering is told
        to stop (it checks between steps and can never resume once cancelled); the caller
        waits for it only briefly (``AutoRetryPolicy.cancel_wait_s``)."""

        if not self._retry_active():
            return "no_retry_pending"
        self._request_retry_cancel(reason)
        policy = self._policy()
        task = self._retry_task
        await asyncio.wait({task}, timeout=policy.cancel_wait_s if policy else 5.0)
        pending = self._state.get("auto_retry_pending")
        if task.done() and isinstance(pending, dict):
            # Cancelled before its first step ran (as in eeg.campaign): record it here.
            self._finish_retry(dict(pending), "cancelled", self._retry_cancel_reason or reason, {})
        return "cancelled" if task.done() else "cancel_requested"

    def _operator_or_retry_resume(self) -> None:
        """An operator's own resume withdraws a waiting retry; a cancelled retry never resumes."""

        if car.IN_AUTO_RETRY.get():
            if self._retry_cancel_reason:
                raise RuntimeError(
                    f"The automatic retry was cancelled ({self._retry_cancel_reason}); "
                    "the collection stays paused for the operator."
                )
            if self._retry_deadline_passed():
                # the retry's own resume (the Run attempt) never starts at or after the deadline.
                raise RuntimeError(
                    f"{car.TIME_LIMIT_RESUME_REASON}: the automatic retries reached the 30-minute limit; "
                    "the collection stays paused for the operator."
                )
            return
        self._request_retry_cancel("operator_resume")

    def retry_resume_refusal(self) -> str | None:
        """For the Main re-arm route: why the automatic retry in progress may not continue
        the collection (checked BEFORE the pair-state Continue), else None."""

        if car.IN_AUTO_RETRY.get() and self._retry_cancel_reason:
            return f"The automatic retry was cancelled ({self._retry_cancel_reason})."
        if car.IN_AUTO_RETRY.get() and self._retry_deadline_passed():
            return f"{car.TIME_LIMIT_RESUME_REASON}: the automatic retries reached the 30-minute limit."
        return None

    def _retry_deadline_passed(self) -> bool:
        policy = self._policy()
        pending = self._state.get("auto_retry_pending")
        if policy is None or not isinstance(pending, dict):
            return False
        return car.time_is_up(self._state, pending.get("run_index"), policy.clock(), policy.retry_time_limit_s)

    def _refuse_retry_repause(self, from_retry: bool) -> None:
        """A retry's own resume that paused again (reconciliation or a gate) does not
        count as resumed: it stops the retries (fail closed) with that pause's reason."""

        if from_retry:
            raise RuntimeError(
                "The collection paused again while the automatic retry resumed it: "
                f"{self._state.get('human_pause_reason')}"
            )

    async def refresh_authority_counts(self) -> dict:
        """F6: re-read the attempt authority and sync the controller's counts (acquired,
        pending card, pending QC, accepted, cursors) outside a loop transition -- the
        card-import route calls this after each import, so "acquired, pending SD" no
        longer counts Runs the import already attached. Reads only; never starts,
        pauses or changes a Run. Returns the controller status."""

        # No controller lock: a loop transition may hold it for a whole Run start;
        # the sync only writes the same count fields a transition writes.
        authority = await self.executor.authority_status()
        self._sync_authority_evidence(authority)
        self._try_persist()
        return self.status()

    def _sync_authority_evidence(self, authority: dict) -> None:
        # PM pm162: the planned Run count the authority reports (absent from an authority
        # that does not report one: the controller then reads the slot pool, 24).
        planned = _planned_or_none(authority.get("planned_run_count"))
        if planned is not None:
            self._state["planned_run_count"] = planned
        if "current_slot" in authority:
            self._state["current_formal_slot"] = authority.get("current_slot")
        if "accepted_runs" in authority:
            self._state["accepted_count"] = int(authority.get("accepted_runs") or 0)
        for target, source in (
            ("acquisition_cursor_slot", "acquisition_cursor_slot"),
            ("acceptance_cursor_slot", "acceptance_cursor_slot"),
            ("provisional_acquired_count", "provisional_acquired_count"),
            ("acquired_pending_sd_count", "pending_sd_count"),
            ("pending_qc_count", "pending_qc_count"),
            ("pair_recollection_count", "pair_recollection_count"),
        ):
            if source in authority:
                value = authority.get(source)
                self._state[target] = (
                    int(value or 0)
                    if target.endswith("_count")
                    else value
                )
        if "storage_check" in authority:
            self._state["storage_check"] = json.loads(
                json.dumps(authority.get("storage_check"))
            )
        live = authority.get("live_rail_safety")
        if isinstance(live, dict) and not (self._state.get("live_rail_safety") or {}).get("tripped"):
            self._state["live_rail_safety"] = self._untripped_live_rail_safety(authority)

    def _untripped_live_rail_safety(self, authority: dict) -> dict:
        live = authority.get("live_rail_safety") or {}
        return {
            "schema_version": "experiment1_main_live_rail_safety.v1",
            "policy_id": str(live.get("policy_id") or RAIL_DETECTION_POLICY_ID),
            "status": str(live.get("status") or "unavailable"),
            "tripped": False,
            "reason_code": None,
            "channels": list(live.get("channels") or []),
            "rail_channel_mask": int(live.get("rail_channel_mask") or 0),
            "threshold_uv": float(live.get("threshold_uv") or RAILED_UV_THRESHOLD),
            "observed_at": live.get("observed_at"),
            "source_sample_identity": live.get("source_sample_identity"),
            "run_id": None,
            "attempt_id": None,
            "formal_slot": authority.get("current_slot"),
            "acquisition_purpose": None,
            "unavailable_reason": live.get("unavailable_reason"),
        }

    @staticmethod
    def _require_ready(authority: dict) -> None:
        # D2 (variant b): the Cyton SD-card preparation record gate is retired (no
        # writer existed; no preregistered rule depends on it). The card is checked
        # per Run where the firmware and the files can show it: the SD open refuses
        # a card with no FAT16/FAT32 partition, any reply other than one
        # "Corresponding SD file OBCI_XX.TXT" and a repeated name (eeg/board.py);
        # each file is bound to its Run by markers and board-reported name
        # (eeg/protocols/sd_filename_gate.py); a full file is rejected and its pair
        # re-recorded (eeg/protocols/sd_card_full.py).
        if authority.get("storage_ready") is not True:
            storage = authority.get("storage_check") or {}
            reason_code = str(
                storage.get("reason_code") or "production_storage_capacity_insufficient"
            )
            reason = str(
                storage.get("human_reason") or "Storage capacity gate did not pass"
            )
            raise MainCollectionGateError(
                reason_code,
                reason,
                "restore_storage_then_continue_full_auto",
            )
        live = authority.get("live_rail_safety") or {}
        live_status = str(live.get("status") or "unavailable")
        if live_status == "railed":
            channels = ", ".join(str(value) for value in live.get("channels") or [])
            raise MainCollectionGateError(
                "live_wireless_rail_present",
                "Live Wireless amplifier rail is still present"
                + (f" on {channels}. " if channels else ". ")
                + "Reapply gel/check contact and wait until the live rail indicator clears before continuing.",
                "clear_live_rail_then_retry_same_slot",
            )
        if live_status != "clear":
            raise MainCollectionGateError(
                "live_wireless_rail_state_unavailable",
                "The current server-owned live Wireless rail state cannot be evaluated. "
                "Restore the EEG stream and wait for a current clean observation before continuing.",
                "restore_live_eeg_then_retry_same_slot",
            )
        blockers = list(authority.get("blocking_reasons") or [])
        if authority.get("status") != "ready" or not authority.get("start_allowed", False) or blockers:
            raise MainCollectionGateError(
                "authority_gate_blocked",
                "; ".join(blockers) or "Main collection authority is not ready",
                "resolve_authority_gate_then_continue_full_auto",
            )
        if authority.get("unresolved_authority_contradiction", False):
            raise MainCollectionGateError(
                "unresolved_authority_contradiction",
                "Unresolved Main authority contradiction",
                "resolve_authority_contradiction_then_continue_full_auto",
            )



def main_resume_report(status: dict, controller) -> dict:
    """the ``campaign_resume`` block of a Main Arm press. Never ``resumed`` / an
    active state without a live Main loop; a loop that died is reported by name."""

    state = status.get("state")
    if status.get("pause_reason_code") == car.LOOP_DIED_REASON_CODE:
        return {"resumed": False, "reason_code": car.LOOP_DIED_REASON_CODE,
                "reason": str(status.get("human_pause_reason") or "The Main collection loop stopped."),
                "state": state}
    live = bool(getattr(controller, "loop_running", lambda: True)())
    if state in ACTIVE_STATES and not live:
        return {"resumed": False, "reason_code": "campaign_loop_not_running",
                "reason": "The Main collection reads as running but no collection loop is running it.",
                "state": "not_running"}
    return {"resumed": True, "state": state}

__all__ = [
    "ACTIVE_STATES", "CONTROLLER_POLICY_ID", "CONTROLLER_SCHEMA",
    "ENDED_STATE", "MAIN_COLLECTION_ENDED_REASON_CODE", "MainCollectionEndRefused", "MainCollectionEndedError",
    "main_collection_ended_text",
    "CallbackMainCollectionExecutor", "MainCollectionController",
    "MainCollectionExecutor", "MainCollectionGateError",
    "MAIN_COLLECTION_PROCESS_MODEL", "MAIN_NEVER_RETRIED_PAUSE_CODES", "main_resume_report", "PAUSED_STATES",
    "OPERATOR_STOPPED_RUN_REASON_CODE", "OPERATOR_STOPPED_ABORT_REASON", "PAUSE_AFTER_PAIR_REASON_CODE",
    "MainStopRunRefused", "SYSTEM_ABORT_REASON_CODE",
    "validate_inter_run_default_mode_fence",
    "enforce_main_collection_single_process",
]
