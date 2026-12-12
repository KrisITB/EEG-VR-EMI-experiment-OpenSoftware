"""Server-owned 25-second Cyton/Daisy timing validation collector."""

from __future__ import annotations

import asyncio
import json
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Mapping

from pylsl import local_clock

from eeg.acquisition.io import atomic_write_json
from eeg.acquisition.openbci_sd import parse_openbci_cyton_daisy_sd
from eeg.acquisition.run_artifacts import resolve_run_artifacts
from eeg.acquisition.semantic_markers import SemanticMarkerTransmitter
from eeg.contracts.canonical_json import canonical_json_sha256, file_sha256
from eeg.evidence.bundle_finalization import RunBundleFinalizer
from eeg.protocols.run_manager import ProtocolRunManager, RunStopIncompleteError, _diagnostic_workflow_id
from eeg.protocols.sd_session_record import run_card_filename
from eeg.study_config import fingerprint as study_config_fingerprint
from eeg.technical_validation.cyton_daisy_timing import (
    RECORDING_DURATION_S,
    WORKFLOW_PROFILE,
    assess_cyton_daisy_timing,
    publish_timing_result,
    resolve_counter_anchors,
)
from eeg.testing.technical_workflows import (
    TechnicalValidationWorkflowService,
    TechnicalWorkflowError,
)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


# Alignment anchors (PM ruling, 3b fix): the SD-to-host fit needs CONDITION_ONSET
# anchors on the card (D-76 stretch rule, ``select_run_fit_stretch``) and at least
# four matched events for residual QC (``residual_qc_eligible``). The timing Run
# has no refresh condition, so these frames carry the production CONDITION_ONSET
# frame shape only to give the fit its anchors: host-clock offsets from the
# recording start, spread across the 25 s, one sequence index each. The condition
# code is required by the frame format and means nothing here; the Run is
# attempt-less, TECHNICAL_VALIDATION, outside data/experiment1/. No rule or
# threshold is changed by sending them.
ALIGNMENT_ANCHOR_OFFSETS_S = (6.0, 12.0, 18.0)
ALIGNMENT_ANCHOR_RATE_HZ = (72, 80, 90)
ALIGNMENT_ANCHOR_ROLE = "timing_check_alignment_anchor.v1"


class CytonDaisyTimingCollectionError(RuntimeError):
    pass


class TimingStopRecordNotSaved(CytonDaisyTimingCollectionError):
    """PM pm409 S2: a stop closed the recording's Run, but the stop path then failed (the
    workflow's record could not be saved or read). ``answer()`` is the plain body."""

    reason_code = "timing_stop_record_not_saved"

    def __init__(self, run_id: str, cause: BaseException) -> None:
        super().__init__(
            "The Run was stopped, but the timing recording's own record could not be saved "
            f"({ProtocolRunManager._plain_stop_error(cause)}). Put that right, restart the server "
            "if the page still shows the timing recording as running, then run it again."
        )
        self.run_id = run_id

    def answer(self) -> dict[str, Any]:
        return {"reason_code": self.reason_code, "error": str(self), "message": str(self), "run_id": self.run_id}


class _AnchorSendFailed(RuntimeError):
    """T-449: an anchor send failed; carries the anchors already sent, so they stay in the evidence."""

    def __init__(self, cause: BaseException, sent: list[dict[str, Any]]) -> None:
        super().__init__(str(cause))
        self.cause = cause
        self.sent = sent


class _CancelledWithFailure(asyncio.CancelledError):
    """A cancel that arrived while a board operation was in flight (the Run start, a
    RUN_START / RUN_END frame), re-raised once it returned, carrying what failed meanwhile
    so the stop reason keeps it (eeg-review of PR #811 F2, of PR #814 R2-2 / R2-3)."""

    def __init__(self, failure: BaseException, prefix: str) -> None:
        super().__init__()
        self.failure = failure
        self.prefix = prefix


class _RunEventRecordFailed(RuntimeError):
    """R2-3: a RUN_START / RUN_END frame was sent, but its evidence could not be recorded."""


class _RunEndedUnderFrame(RuntimeError):
    """R2-1: the Run was no longer this recording's when its frame finished; its evidence is
    not recorded into whatever Run is open now."""


#: The stop reason (saved in the workflow) and the Run's abort reason for a plain Stop.
_OPERATOR_STOP = ("Investigator requested a safe stop", "operator_stop")


#: The plain reason a timing check whose Run ended under it is failed with (eeg-review R1;
#: the information recording's ``RUN_ENDED_REASON``, worded for this check).
TIMING_CHECK_RUN_ENDED_REASON = (
    "The Run ended during the Cyton-Daisy timing check (for example the EEG stream was "
    "lost); the check was stopped and gives no result"
)


async def _await_to_completion(future: asyncio.Future) -> bool:
    """Await ``future`` until it is done, however many cancels arrive; return whether any
    arrived (eeg-review of PR #811, F1: a board operation in flight is never abandoned).
    The caller reads the result or failure from ``future`` and re-raises the cancel."""

    cancelled = False
    while not future.done():
        try:
            await asyncio.shield(future)
        except asyncio.CancelledError:
            cancelled = True
        except Exception:  # noqa: BLE001 -- the caller reads it from the future
            break
    return cancelled


def _cancel_failure_reason(cancel: BaseException) -> str | None:
    """What failed while the cancel was pending (:class:`_CancelledWithFailure`), else None."""

    failure = getattr(cancel, "failure", None)
    if failure is None:
        return None
    return f"{cancel.prefix}: {str(failure) or type(failure).__name__}"


_TIMING_COLLECTOR_ATTRS = ("cyton_daisy_timing_collector", "clock_timing_information_collector")


def timing_recording_owning_run(state) -> "tuple[CytonDaisyTimingCollector, str] | None":
    """The timing collector (and workflow id) whose running recording owns the open Run,
    else ``None``. The Run's stored diagnostic session names the workflow (D-WALK-1)."""

    run = getattr(getattr(state, "protocols", None), "active_run", None)
    if run is None:
        return None
    workflow_id = _diagnostic_workflow_id(dict(getattr(run, "config", None) or {}))
    if not workflow_id:
        return None
    for name in _TIMING_COLLECTOR_ATTRS:
        collector = getattr(state, name, None)
        task = (getattr(collector, "_tasks", None) or {}).get(workflow_id)
        if task is not None and not task.done():
            return collector, workflow_id
    return None


async def stop_timing_recording_owning_run(state, *, ended_by: str | None = None) -> dict[str, Any] | None:
    """eeg-review of PR #814, R2-1 (c): stop a timing recording's Run THROUGH its collector,
    as the general Stop does for the conductor, so a frame or board operation in flight
    finishes before the SD close and the recording closes its own Run. ``ended_by`` names a
    stop that is not the operator's (``stream_loss``, an integrity failure): the workflow is
    failed with the recording's run-ended reason naming it. ``None`` when no timing recording
    owns the open Run (the caller then stops it as before). The answer names the Run
    (``run_id``). A stop that did not finish is raised, never answered (PM pm409):
    :class:`RunStopIncompleteError` when the Run is still the active one, whatever its
    status, :class:`TimingStopRecordNotSaved` when the Run was closed but the stop path
    then failed."""

    owner = timing_recording_owning_run(state)
    if owner is None:
        return None
    collector, workflow_id = owner
    run_id = str(state.protocols.active_run.run_id)
    words = {} if ended_by is None else {
        "reason": f"{collector.RUN_ENDED_REASON} ({ended_by})", "close_reason": str(ended_by),
    }
    try:
        result = await collector.request_stop(workflow_id, **words)
    except Exception as exc:
        _raise_if_run_left_open(state, run_id, cause=exc)
        raise TimingStopRecordNotSaved(run_id, exc) from exc
    # the collector keeps a failed close in the workflow's own reason; it is not a success
    _raise_if_run_left_open(state, run_id)
    return {**result, "run_id": run_id}


#: PR #823 review F1: the Run is still open and still marked recording after the
#: collector's stop path finished (``lingering_run_refusal`` says nothing about it).
_RUN_STILL_OPEN_MESSAGE = (
    "The timing recording was stopped, but its Run could not be closed and is still open. "
    "Press Stop again to end the Run (its recorded data are kept)."
)


def _raise_if_run_left_open(state, run_id: str, *, cause: BaseException | None = None) -> None:
    if str(getattr(state.protocols.active_run, "run_id", "")) != run_id:
        return
    refusal_of = getattr(state.protocols, "lingering_run_refusal", None)
    refusal = refusal_of() if callable(refusal_of) else None
    message = _RUN_STILL_OPEN_MESSAGE if refusal is None else refusal["error"]
    raise RunStopIncompleteError(message, run_id=run_id) from cause


class CytonDaisyTimingCollector:
    """Record Wireless evidence, then evaluate only after exact SD attachment."""

    RUN_ENDED_REASON = TIMING_CHECK_RUN_ENDED_REASON

    def __init__(
        self,
        workflows: TechnicalValidationWorkflowService,
        *,
        protocol_manager,
        board_manager,
        stream_service,
        sleeper=asyncio.sleep,
        run_start_state=None,
    ) -> None:
        self.workflows = workflows
        self.protocol_manager = protocol_manager
        # PM pm405 item 1: the Run start runs off the loop through the same helper as a
        # campaign Run (``_start_run_off_the_loop``). The live server passes its AppState,
        # so an operator Stop is held back behind this start like behind any Run start;
        # a collector built without one uses a state of its own.
        self._run_start_state = (
            run_start_state if run_start_state is not None else SimpleNamespace(protocols=protocol_manager)
        )
        self.board_manager = board_manager
        self.stream_service = stream_service
        self._sleep = sleeper
        self._semantic = SemanticMarkerTransmitter(board_manager)
        self._tasks: dict[str, asyncio.Task] = {}
        # The anchor worker waits on the host clock in short slices; tests
        # replace it to drive a fake clock. Returns False when told to stop.
        self._wait_until = self._wait_on_host_clock
        # D-WALK-4 (PM pm157): whether the physical stream was running when this
        # check started; its SD close restarts the stream only then.
        self._restore_stream = False
        # eeg-review of PR #811, F4: the Run whose RUN_START send was attempted; RUN_END is
        # sent only for that Run (a Stop during the start closes the Run without one).
        self._run_start_attempted_for: str | None = None
        # R2-1 (c): the first stop request's (workflow reason, Run abort reason) per workflow.
        self._stop_requests: dict[str, tuple[str, str]] = {}

    def assert_available(self) -> None:
        if any(not task.done() for task in self._tasks.values()):
            raise CytonDaisyTimingCollectionError("another Cyton-Daisy timing check is running")

    def start(self, workflow_id: str) -> dict[str, Any]:
        self.assert_available()
        task = asyncio.create_task(self.run(workflow_id), name=f"cyton-daisy-timing-{workflow_id}")
        self._tasks[workflow_id] = task
        task.add_done_callback(lambda _task: self._forget(workflow_id))
        return self.workflows.status(workflow_id)

    def _forget(self, workflow_id: str) -> None:
        self._tasks.pop(workflow_id, None)
        self._stop_requests.pop(workflow_id, None)

    def _stop_request(self, workflow_id: str) -> tuple[str, str]:
        return self._stop_requests.get(workflow_id, _OPERATOR_STOP)

    def _record_marker(self, value: Mapping[str, Any]) -> None:
        self.protocol_manager.record_semantic_marker_evidence(dict(value))

    @staticmethod
    def _host_clock() -> float:
        return float(local_clock())

    def _send_run_event(self, run_id: str, event_type: str) -> dict[str, Any]:
        sent_at = self._host_clock()
        marker = dict(self._semantic.run_event(run_id, event_type))
        marker["collector_host_clock_s"] = sent_at
        return marker

    async def _send_and_record_run_event(self, run_id: str, event_type: str) -> dict[str, Any]:
        """Send RUN_START / RUN_END and record it, OFF the loop on a physical board (PM pm406
        item 3).

        Reuses the off-loop marker path campaign Runs use (the conductor's
        ``_transmit_semantic_marker``): when ``uses_blocking_physical_transport`` (about
        1.6 s of 20 ms-spaced bytes) the whole frame is ONE worker call, so its bytes stay
        in order and the transmitter holds ``board_command_lock`` and the stream claim for
        the whole frame, exactly as on the loop; the emulated queue stays inline. Unlike
        the conductor's, the frame is held to completion under ANY number of cancels
        (:func:`_await_to_completion`, the F1 lesson), then recorded, then the cancel is
        raised, so no stop path's bytes can interleave with it. The frame's host time is
        read on the worker just before its bytes, as before.
        """

        off_loop = getattr(self._semantic, "uses_blocking_physical_transport", None)
        if not (callable(off_loop) and off_loop()):
            marker = self._send_run_event(run_id, event_type)  # a send failure raised, as before
            self._record_run_event(marker, run_id, event_type)
            return marker
        worker = asyncio.ensure_future(asyncio.to_thread(self._send_run_event, run_id, event_type))
        cancelled = await _await_to_completion(worker)
        failure = None if worker.cancelled() else worker.exception()
        if failure is not None:
            if cancelled:  # R2-2: the failure is kept with the pending cancel
                raise _CancelledWithFailure(failure, f"{event_type} not sent")
            raise failure
        marker = worker.result()
        try:
            # R2-3: recording is its own step, after the send, with its own wording
            self._record_run_event(marker, run_id, event_type)
        except _RunEndedUnderFrame:
            if cancelled:
                raise asyncio.CancelledError() from None
            raise
        except _RunEventRecordFailed as record_failure:
            if cancelled:  # never replaces the pending cancel
                raise _CancelledWithFailure(
                    record_failure.__cause__ or record_failure,
                    f"{event_type} was sent but its evidence could not be recorded",
                ) from None
            raise
        if cancelled:
            raise asyncio.CancelledError()
        return marker

    def _record_run_event(self, marker: Mapping[str, Any], run_id: str, event_type: str) -> None:
        """Record a sent RUN_START / RUN_END into THIS recording's Run only (R2-1): a Run
        ended meanwhile raises :class:`_RunEndedUnderFrame` (nothing is written into another
        Run); a recording failure raises :class:`_RunEventRecordFailed` (R2-3)."""

        if not self._run_is_ours({"run_id": run_id}):
            raise _RunEndedUnderFrame(self.RUN_ENDED_REASON)
        try:
            self._record_marker(marker)
        except Exception as exc:  # noqa: BLE001 -- reported with its own wording
            raise _RunEventRecordFailed(
                f"{event_type} was sent but its evidence could not be recorded: {str(exc) or type(exc).__name__}"
            ) from exc

    def _wait_on_host_clock(self, target_s: float, stop: threading.Event) -> bool:
        while not stop.is_set():
            remaining = float(target_s) - self._host_clock()
            if remaining <= 0.0:
                return True
            stop.wait(min(remaining, 0.05))
        return False

    def _send_alignment_anchors(self, run_id: str, start_s: float, stop: threading.Event) -> list[dict[str, Any]]:
        """Worker thread: send each anchor when the host clock reaches its offset.

        Timed by the host clock on this thread, not by event-loop ticks, so a
        hold of the event loop cannot bunch or delay the anchors. A physical
        frame (about 1.6 s of 20 ms-spaced bytes) holds the board command lock
        and the stream claim itself (``SemanticMarkerTransmitter``), as for the
        conductor's off-loop frames.
        """

        sent: list[dict[str, Any]] = []
        for index, (offset, rate) in enumerate(zip(ALIGNMENT_ANCHOR_OFFSETS_S, ALIGNMENT_ANCHOR_RATE_HZ)):
            if not self._wait_until(float(start_s) + float(offset), stop):
                break
            sent_at = self._host_clock()
            try:
                marker = dict(self._semantic.condition_onset(
                    run_id=run_id,
                    sequence_index=index,
                    rate_hz=int(rate),
                    permutation_index=0,
                    position_in_permutation=index,
                ))
            except Exception as exc:  # noqa: BLE001 -- re-raised with the anchors already sent
                raise _AnchorSendFailed(exc, sent) from exc
            marker["collector_host_clock_s"] = sent_at
            marker["timing_check_alignment_anchor"] = {
                "role": ALIGNMENT_ANCHOR_ROLE,
                "planned_offset_s": float(offset),
                "scientific_condition": None,
            }
            sent.append(marker)
        return sent

    async def _finish_anchors(self, anchors: dict[str, Any] | None, *, cancel: bool) -> None:
        """Wait for the anchor worker and record its frames, once.

        A frame on the wire is never abandoned: a cancellation (operator Stop)
        tells the worker to send nothing further and still waits for the frame
        in flight, records what was sent, then re-raises. On the normal path a
        worker failure (for example marker authority withdrawn) is raised so the
        check stops incomplete with that reason; on an abort path it is not.
        """

        if not anchors or anchors["recorded"]:
            return
        worker = anchors["future"]
        stop: threading.Event = anchors["stop"]
        if cancel:
            stop.set()
        cancelled = False
        while not worker.done():
            try:
                await asyncio.shield(worker)
            except asyncio.CancelledError:
                cancelled = True
                stop.set()
            except Exception:
                break
        anchors["recorded"] = True
        failure = None if worker.cancelled() else worker.exception()
        if worker.cancelled():
            sent = []
        elif isinstance(failure, _AnchorSendFailed):
            # T-449: the anchors sent before the failure are on the card; keep them in the evidence.
            sent = list(failure.sent)
        elif failure is not None:
            sent = []
        else:
            sent = list(worker.result())
        for marker in sent:
            self._record_marker(marker)
        if cancelled:
            raise asyncio.CancelledError()
        if failure is not None and not cancel:
            cause = failure.cause if isinstance(failure, _AnchorSendFailed) else failure
            raise CytonDaisyTimingCollectionError(f"alignment anchor not sent: {cause}") from failure

    async def _start_recording_run(self, workflow_id: str, profile: str) -> dict[str, Any]:
        """Open this recording's Run OFF the event loop (PM pm405 item 1).

        On a physical board ``ProtocolRunManager.start`` is the stopped-state start
        lifecycle (seconds of board commands); on the loop it froze the server. It runs
        through ``_start_run_off_the_loop``, the helper campaign Runs use: on a worker
        thread, under the board's stream claim and locks, with an operator Stop held
        back until it returns. The config and the diagnostic session are unchanged.
        The helper runs as its own task and is awaited through ``asyncio.shield`` until
        it is done, however many cancels arrive (a second Stop, a shutdown after a
        pending Stop; eeg-review of PR #811, F1): the board's claim and locks are held
        until the worker has returned, and no stop path runs while it is still sending
        board commands. A remembered cancel is then raised as :class:`_CancelledWithFailure`
        (carrying the start's failure, if any, F2); :meth:`_session_of_cancelled_start`
        names the Run it opened so the stop path closes it. Same pattern as
        :meth:`_finish_anchors`.
        """

        # imported here: protocol_start_service imports the route layer
        from eeg.protocol_start_service import _start_run_off_the_loop

        starting = asyncio.ensure_future(_start_run_off_the_loop(
            self._run_start_state,
            self.board_manager,
            "aliasing_nyquist_proof",
            {
                "scientific_purpose": "TECHNICAL_VALIDATION",
                "acquisition_mode": "nonformal",
                "input_type": "dummy_load",
                "operator_label": profile,
                "phase6b_nonformal_enabled": True,
                "formal_slot_effect": "none",
                "scientific_outputs_created": False,
            },
            # D-WALK-1 (PM pm156): this recording has no technical-validation
            # attempt record; the run manager matches this workflow id to the
            # open record and uses it as the Run's own session identity on a
            # physical board. Only these collectors pass it.
            diagnostic_session={"workflow_profile": profile, "workflow_id": workflow_id},
        ))
        cancelled = await _await_to_completion(starting)
        failure = None if starting.cancelled() else starting.exception()
        if cancelled:
            raise _CancelledWithFailure(failure, "the Run start failed")
        if failure is not None:
            raise failure
        started, _opened_run = starting.result()
        return started

    def _session_of_cancelled_start(self, workflow_id: str, session_prefix: str) -> dict[str, Any] | None:
        """After a cancel during :meth:`_start_recording_run`: the session of the Run that
        start opened for THIS workflow (its stored diagnostic session names the workflow),
        so the stop path closes it; ``None`` when it opened none."""

        run = getattr(self.protocol_manager, "active_run", None)
        if run is None or _diagnostic_workflow_id(dict(getattr(run, "config", None) or {})) != workflow_id:
            return None
        return {
            "workflow_id": workflow_id,
            "run_id": str(run.run_id),
            "run_dir": str(run.run_dir),
            "collector_session_id": session_prefix + uuid.uuid4().hex,
        }

    def _run_is_ours(self, session: Mapping[str, Any]) -> bool:
        run = getattr(self.protocol_manager, "active_run", None)
        return run is not None and str(getattr(run, "run_id", "")) == str(session["run_id"])

    def _stream_running(self) -> bool:
        manager = self.board_manager
        return bool(getattr(manager, "is_streaming", False) and getattr(manager, "_physical_streaming", True))

    async def _stop_recording(self, session: Mapping[str, Any], *, complete: bool, reason: str | None) -> str | None:
        """Send RUN_END and close the recording. Returns ``None``, or the reason RUN_END could not
        be sent (T-449): the recording is closed (aborted, with that reason) either way, so a
        failed RUN_END never leaves the recording open or the workflow running."""

        # eeg-review of PR #811, F3: never stops a Run that is not this recording's; R1: a
        # Run that ended under the recording is reported, never closed as complete.
        if not self._run_is_ours(session):
            return self.RUN_ENDED_REASON if complete else None
        run = self.protocol_manager.active_run
        run_end_error = None
        stopped_here = False
        phase = "send"
        try:
            # F4: no RUN_END for a Run whose RUN_START was never attempted (a Stop
            # during the start); the Run is still closed below.
            if self._run_start_attempted_for == str(session["run_id"]):
                try:
                    marker = await self._send_and_record_run_event(str(session["run_id"]), "RUN_END")
                except _RunEndedUnderFrame:
                    pass  # reported below: this recording did not stop its Run
                except _RunEventRecordFailed as exc:
                    run_end_error = str(exc)
                except Exception as exc:  # noqa: BLE001 -- reported, and the recording still closed
                    run_end_error = f"RUN_END not sent: {exc}"
                else:
                    phase = "wait"
                    await self._sleep(float(marker["wireless_observation_boundary"]["timeout_s"]))
        except asyncio.CancelledError as cancel:
            # Delta review E1-r: a cancel during the RUN_END send or wait still closes the Run
            # below (finally) with the reason, then propagates. R2-5: the reason says which.
            run_end_error = _cancel_failure_reason(cancel) or (
                "a stop arrived while RUN_END was on the wire; the frame was completed"
                if phase == "send" else "RUN_END observation wait cancelled"
            )
            raise
        finally:
            # R2-1 (a): only this recording's own Run, still open, is stopped here -- a Run
            # another caller stopped meanwhile is never stopped again, and its "stopped" is
            # never taken as this recording's.
            if self.protocol_manager.active_run is run:
                # D-WALK-4 (PM pm157): leave the board as it was found -- on every stop path
                # (complete, failed, aborted, stopped early) the SD close restarts the
                # stream as its own last step when it was running before the check.
                self.protocol_manager.stop(
                    board_manager=self.board_manager,
                    status="stopped" if complete and run_end_error is None else "aborted",
                    abort_reason="; ".join(part for part in (reason, run_end_error) if part) or None,
                    restore_stream=self._restore_stream,
                )
                stopped_here = True
        if complete and not stopped_here:
            # ended elsewhere, even during the RUN_END close (a RUN_END failure caused by
            # that other stop is kept after the reason)
            return self._join_reason(self.RUN_ENDED_REASON, run_end_error)
        return run_end_error

    def _save_draft(self, workflow_id: str, draft: Mapping[str, Any]) -> dict[str, Any]:
        state = self.workflows.status(workflow_id)
        path = self.workflows._path(workflow_id) / "timing_evidence_draft.v1.json"
        atomic_write_json(path, dict(draft), canonical=True)
        state.update(
            status="awaiting_sd",
            completed_run_ids=[str(draft["run_id"])],
            current_run_id=str(draft["run_id"]),
            active_step="Wireless recording complete; waiting for matched physical SD and Phase 4B alignment",
            blocking_reasons=["Attach the exact physical SD recording, then recheck"],
            timing_evidence_draft={
                "relative_path": path.relative_to(self.workflows._path(workflow_id)).as_posix(),
                "digest": canonical_json_sha256(dict(draft)),
                "evidence_id": draft["evidence_id"],
            },
            progress={
                "wireless": "recorded",
                "sd": "awaiting_attachment",
                "alignment": "awaiting_phase4b",
                "elapsed_s": RECORDING_DURATION_S,
                "duration_s": RECORDING_DURATION_S,
                "stage": "awaiting_sd",
            },
            result={
                "status": "incomplete",
                "classification": "awaiting_sd",
                "scientific_authority": False,
                "main_slot_effect": "none",
                "correction_applied": False,
            },
            updated_at=_now(),
        )
        self.workflows.save(workflow_id, state)
        return state

    def _load_draft(self, workflow_id: str) -> tuple[dict[str, Any], dict[str, Any]]:
        state = self.workflows.status(workflow_id)
        reference = state.get("timing_evidence_draft") or {}
        path = self.workflows._path(workflow_id) / str(reference.get("relative_path") or "")
        try:
            draft = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise CytonDaisyTimingCollectionError("saved timing evidence draft is unavailable") from exc
        if (
            canonical_json_sha256(draft) != reference.get("digest")
            or draft.get("evidence_id") != reference.get("evidence_id")
            or draft.get("workflow_id") != workflow_id
            or draft.get("evidence_origin") != "server_owned_pending_sd"
        ):
            raise CytonDaisyTimingCollectionError("saved timing evidence binding is invalid")
        return state, draft

    async def run(self, workflow_id: str) -> dict[str, Any]:
        state = self.workflows.status(workflow_id)
        if state.get("workflow_profile") != WORKFLOW_PROFILE or state.get("status") != "queued":
            raise CytonDaisyTimingCollectionError("timing workflow is not queued")
        session: dict[str, Any] | None = None
        anchors: dict[str, Any] | None = None
        self._restore_stream = self._stream_running()
        self._run_start_attempted_for = None
        try:
            try:
                started = await self._start_recording_run(workflow_id, WORKFLOW_PROFILE)
            except asyncio.CancelledError:
                session = self._session_of_cancelled_start(workflow_id, "cyton-daisy-timing-")
                raise
            session = {
                "workflow_id": workflow_id,
                "run_id": started["run_id"],
                "run_dir": started["run_dir"],
                "collector_session_id": "cyton-daisy-timing-" + uuid.uuid4().hex,
            }
            self._run_start_attempted_for = str(started["run_id"])
            await self._send_and_record_run_event(started["run_id"], "RUN_START")
            start_s = self._host_clock()
            stop_anchors = threading.Event()
            anchors = {
                "stop": stop_anchors,
                "recorded": False,
                # submitted to the worker thread now, not at the loop's next turn,
                # so even a hold of the loop right after this line cannot delay it
                "future": asyncio.get_running_loop().run_in_executor(
                    None, self._send_alignment_anchors, str(started["run_id"]), start_s, stop_anchors
                ),
            }
            state.update(
                status="running",
                current_run_id=started["run_id"],
                collector_session=session,
                active_step="Recording simultaneous Wireless125 and physical SD250",
                progress={
                    "wireless": "recording",
                    "sd": "recording_on_card",
                    "alignment": "markers_recording",
                    "elapsed_s": 0.0,
                    "duration_s": RECORDING_DURATION_S,
                    "stage": "recording",
                },
                updated_at=_now(),
            )
            self.workflows.save(workflow_id, state)
            for elapsed in range(1, int(RECORDING_DURATION_S) + 1):
                await self._sleep(1.0)
                current = self.workflows.status(workflow_id)
                progress = dict(current.get("progress") or {})
                progress["elapsed_s"] = float(elapsed)
                current.update(progress=progress, updated_at=_now())
                self.workflows.save(workflow_id, current)
            # every anchor is on the card and recorded before the window is read and RUN_END sent
            await self._finish_anchors(anchors, cancel=False)
            end_s = start_s + RECORDING_DURATION_S
            wireless = self.stream_service.capture_raw_pre_notch_interval(start_s, end_s)
            if wireless.get("server_owned") is not True or wireless.get("continuity_status") != "complete":
                raise CytonDaisyTimingCollectionError("Wireless interval is incomplete or discontinuous")
            run_end_error = await self._stop_recording(session, complete=True, reason=None)
            if run_end_error is not None:
                raise CytonDaisyTimingCollectionError(run_end_error)
            draft = {
                "schema_version": "technical_validation_cyton_daisy_timing_evidence_draft.v1",
                "evidence_origin": "server_owned_pending_sd",
                "evidence_id": "timing-evidence-" + uuid.uuid4().hex,
                "workflow_id": workflow_id,
                "run_id": started["run_id"],
                "run_dir": started["run_dir"],
                "recording_duration_s": RECORDING_DURATION_S,
                "host_interval_start_s": start_s,
                "host_interval_end_s": end_s,
                "wireless": wireless,
                "hardware_identity": dict(state.get("equipment") or {}),
                "created_at": _now(),
            }
            return self._save_draft(workflow_id, draft)
        except asyncio.CancelledError as cancel:
            stop_reason, close_reason = self._stop_request(workflow_id)
            reason = self._join_reason(stop_reason, _cancel_failure_reason(cancel))
            # Review E1: as the Exception branch -- an error or a second cancel while the anchors
            # are finished never leaves the recording open or the workflow running.
            try:
                await self._finish_anchors(anchors, cancel=True)
            except (Exception, asyncio.CancelledError) as anchor_exc:  # noqa: BLE001
                detail = str(anchor_exc) or type(anchor_exc).__name__
                reason = self._join_reason(reason, f"anchor evidence not recorded: {detail}")
            if session is not None:
                reason = self._join_reason(reason, await self._close_after_failure(session, close_reason))
            return self.workflows.stop_incomplete(workflow_id, reason=reason)
        except Exception as exc:
            reason = str(exc)
            # T-449: the reason is saved and the workflow leaves running whatever else fails
            # here; the anchors already sent are recorded before the recording is closed.
            try:
                await self._finish_anchors(anchors, cancel=True)
            except Exception as anchor_exc:  # noqa: BLE001
                reason = self._join_reason(reason, f"anchor evidence not recorded: {anchor_exc}")
            if session is not None:
                reason = self._join_reason(reason, await self._close_after_failure(session, reason))
            current = self.workflows.status(workflow_id)
            if current.get("status") in {"queued", "running"}:
                return self.workflows.stop_incomplete(workflow_id, reason=reason)
            raise

    @staticmethod
    def _join_reason(reason: str, extra: str | None) -> str:
        return f"{reason}; {extra}" if extra and extra not in reason else reason

    async def _close_after_failure(self, session: Mapping[str, Any], reason: str) -> str | None:
        """Close the recording on a stop or failure path; never raises (T-449). Returns what went
        wrong while closing (RUN_END not sent, or the close itself failing), else ``None``."""

        try:
            return await self._stop_recording(session, complete=False, reason=reason)
        except (Exception, asyncio.CancelledError) as exc:  # noqa: BLE001 -- reported in the saved reason
            return f"the recording could not be closed cleanly: {str(exc) or type(exc).__name__}"

    async def request_stop(
        self, workflow_id: str, *, reason: str | None = None, close_reason: str | None = None,
    ) -> dict[str, Any]:
        """Stop the recording and wait for its stop path. Idempotent (eeg-review of PR #811,
        F1): a Stop while one is already pending (``task.cancelling()``) does not cancel
        again, and waiting never cancels the task (``asyncio.wait``), so neither a second
        Stop nor a shutdown can cut into the start or the close the first Stop began."""

        task = self._tasks.get(workflow_id)
        if task is not None and not task.done():
            if not task.cancelling():
                # the first stop's reasons are kept (a later Stop does not reword it)
                self._stop_requests.setdefault(
                    workflow_id, (reason or _OPERATOR_STOP[0], close_reason or _OPERATOR_STOP[1]),
                )
                task.cancel()
            await asyncio.wait({task})
            # as before: a stop path that itself failed is raised to the caller
            failure = None if task.cancelled() else task.exception()
            if failure is not None:
                raise failure
        return self.workflows.status(workflow_id)

    async def shutdown(self) -> None:
        for workflow_id in list(self._tasks):
            await self.request_stop(workflow_id)

    def expected_sd_filename(self, workflow_id: str) -> str | None:
        """The card file name the board reported when this check's SD file was opened
        (:func:`run_card_filename` on this check's own Run); ``None`` until this check
        has its draft or when the board named none. Reads only.
        """

        try:
            _state, draft = self._load_draft(workflow_id)
            run_dir = Path(str(draft["run_dir"]))
        except (CytonDaisyTimingCollectionError, OSError, KeyError, ValueError):
            return None
        return run_card_filename(run_dir)

    def scan_and_recheck_sd(self, workflow_id: str) -> dict[str, Any]:
        """"Recheck matched SD" on Preparation step 3b: scan the drop folder for THIS
        check's expected card file, attach only that file to only this Run, then recheck.

        Synchronous (the card file can be ~134 MB): the route runs it on a worker
        thread. No scan while a recording is running. The reply carries
        ``sd_scan`` = ``{"outcome", "filename", "message"}`` for the page's one line.
        """

        from eeg.protocols import SDDropzoneService

        state, draft = self._load_draft(workflow_id)
        name = self.expected_sd_filename(workflow_id)
        scan: dict[str, Any]
        try:
            artifacts = resolve_run_artifacts(Path(str(draft["run_dir"])).resolve(strict=False))
            attached = artifacts.sd_source
        except (OSError, ValueError, json.JSONDecodeError):
            attached = None
        if attached is not None:
            scan = {"outcome": "already_attached", "filename": attached.name,
                    "message": f"{attached.name} is already attached"}
        elif getattr(self.protocol_manager, "active_run", None) is not None or any(
            not task.done() for task in self._tasks.values()
        ):
            scan = {"outcome": "recording", "filename": name,
                    "message": "not scanned: a recording is running"}
        elif name is None:
            scan = {"outcome": "name_unavailable", "filename": None,
                    "message": "not scanned: the board did not report this check's card file name"}
        else:
            found = SDDropzoneService(data_dir=Path(self.protocol_manager.base_dir)).scan_expected_file(
                run_id=str(draft["run_id"]), expected_filename=name,
            )
            scan = {key: found[key] for key in ("outcome", "filename", "message")}
        result = dict(self.recheck_sd(workflow_id))
        result["sd_scan"] = scan
        result["expected_sd_filename"] = name
        return result

    def recheck_sd(self, workflow_id: str) -> dict[str, Any]:
        state, draft = self._load_draft(workflow_id)
        run_dir = Path(str(draft["run_dir"])).resolve(strict=False)
        try:
            artifacts = resolve_run_artifacts(run_dir)
        except (OSError, ValueError, json.JSONDecodeError) as exc:
            raise CytonDaisyTimingCollectionError(f"completed Run evidence is unavailable: {exc}") from exc
        if artifacts.sd_source is None:
            return state
        if artifacts.sd_source_kind != "physical_openbci_cyton_daisy":
            raise CytonDaisyTimingCollectionError("timing validation requires the physical Cyton-Daisy SD format")
        phase4b = RunBundleFinalizer(self.protocol_manager.base_dir).evaluate_sd_alignment(
            run_dir, artifacts.sd_source
        )
        association = phase4b.get("run_match") or {}
        alignment = phase4b.get("alignment") or {}
        primary = alignment.get("primary_fit") or phase4b.get("primary_fit") or {}
        if association.get("state") != "matched_complete":
            return state
        if association.get("canonical_run_id") != draft.get("run_id"):
            raise CytonDaisyTimingCollectionError("matched SD belongs to another Run")
        if not (
            alignment.get("fit_available") is True
            and alignment.get("run_complete") is True
            and alignment.get("residual_qc_eligible") is True
            and alignment.get("host_clock_domain") == "lsl_local_clock.v1"
        ):
            state.update(
                active_step="Matched SD is present; waiting for an evaluable primary Phase 4B alignment",
                blocking_reasons=["Primary Phase 4B affine authority is not evaluable"],
                updated_at=_now(),
            )
            self.workflows.save(workflow_id, state)
            return state
        rows = parse_openbci_cyton_daisy_sd(artifacts.sd_source)
        anchors = resolve_counter_anchors(
            draft["wireless"],
            rows,
            intercept_s=float(primary["observed_intercept_seconds"]),
            seconds_per_sample=float(primary["host_seconds_per_sd_sample"]),
        )
        sd_identity = file_sha256(artifacts.sd_source)
        manifest = artifacts.runtime_manifest
        provenance = manifest.get("provenance") or {}
        operational = manifest.get("operational_metadata") or {}
        hardware_identity = dict(provenance.get("hardware_identity") or {})
        hardware_identity.update(draft.get("hardware_identity") or {})
        evidence = {
            "schema_version": "technical_validation_cyton_daisy_timing_evidence.v1",
            "evidence_origin": "server_owned_real_hardware",
            "evidence_id": draft["evidence_id"],
            "workflow_id": workflow_id,
            "run_id": draft["run_id"],
            "wireless": draft["wireless"],
            "sd": {
                "server_owned": True,
                "sample_rate_hz": 250,
                "signal_filter": "physical_raw_unaveraged",
                "continuity_status": "complete" if all(
                    row.continuous_from_previous is not False for row in rows
                ) else "discontinuous",
                "continuity": [row.continuous_from_previous is not False for row in rows],
                "channels_uv": [list(row.channel_values_uv) for row in rows],
                "sample_coordinates": [row.frame_index for row in rows],
                "packet_counters": [row.board_sample_counter for row in rows],
            },
            "wireless_to_sd_even_indices": anchors,
            "wireless_source_identity": canonical_json_sha256(draft["wireless"]),
            "sd_source_identity": sd_identity,
            "sd_association": association,
            "phase4b_alignment": alignment,
            "phase4b_alignment_identity": canonical_json_sha256(alignment),
            "hardware_identity": hardware_identity,
            # the config the timing was collected under, so
            # signing can apply the configuration-fingerprint leg.
            "config_fingerprint": study_config_fingerprint(),
            "software_provenance": {
                "git_commit": operational.get("git_commit") or provenance.get("git_hash"),
                # provenance above; currency of this evidence is judged
                # by the runtime fingerprint.
                "runtime_fingerprint": provenance.get("runtime_fingerprint"),
                "software_version": operational.get("software_version"),
                "brainflow_version": operational.get("brainflow_version") or provenance.get("brainflow_version"),
            },
        }
        evidence_path = self.workflows._path(workflow_id) / "timing_evidence.v1.json"
        atomic_write_json(evidence_path, evidence, canonical=True)
        result = assess_cyton_daisy_timing(evidence)
        publication = publish_timing_result(
            result, root=self.workflows._path(workflow_id) / "publications"
        )
        state.update(
            status="complete" if result.get("status") == "candidate_review_required" else "not_evaluable",
            active_step=(
                "Timing result ready for investigator review"
                if result.get("status") == "candidate_review_required"
                else "Timing relationship is inconclusive or invalid"
            ),
            blocking_reasons=[] if result.get("status") == "candidate_review_required" else list(result.get("limitations") or []),
            timing_evidence={
                "relative_path": evidence_path.relative_to(self.workflows._path(workflow_id)).as_posix(),
                "digest": canonical_json_sha256(evidence),
                "evidence_id": evidence["evidence_id"],
            },
            result=result,
            publication=publication,
            progress={
                "wireless": "recorded",
                "sd": "matched",
                "alignment": "phase4b_evaluable",
                "elapsed_s": RECORDING_DURATION_S,
                "duration_s": RECORDING_DURATION_S,
                "stage": "complete",
            },
            updated_at=_now(),
        )
        self.workflows.save(workflow_id, state)
        return state


__all__ = ["CytonDaisyTimingCollectionError", "CytonDaisyTimingCollector"]
