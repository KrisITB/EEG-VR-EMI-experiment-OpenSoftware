"""The 10-minute clock-timing information recording (issue #588 pm231 (d), pm233, pm235).

A SECOND, separate recording that follows Preparation step 3b's 25-second Cyton-Daisy
timing check. It has its own workflow profile, its own Run, its own card file and its
own store, and it is INFORMATION ONLY:

- it has no verdict, gates nothing and refuses nothing; the 25-second check, its
  verdict, admission and the signature's currency comparison never read it;
- it records RUN_START, one condition-shaped marker every ``MARKER_SPACING_S`` and
  RUN_END (the frame shape gives the card fit its anchors; the condition code means
  nothing here), with the stream running as found;
- its Recheck (a worker thread) attaches this recording's own card file and computes
  the ``timing_information`` block (``eeg.operational_qc.clock_timing_metrics``) once,
  from Main's own card-to-computer fit, and stores only that block (under 2 KB) in the
  workflow state. No live window is captured (the live buffer is not used) and no
  card or live rows are stored beyond the normal Run folder and the card file.

Every Recheck ends with a stated ``recheck.outcome``; a failure to compute the block
stores the block with ``unavailable_reason`` and never fails the recording.
"""

from __future__ import annotations

import asyncio
import json
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping

from eeg.acquisition.run_artifacts import resolve_run_artifacts
from eeg.operational_qc.clock_timing_metrics import build_timing_information
from eeg.protocols.sd_session_record import run_card_filename
from eeg.testing.cyton_daisy_timing_collector import (
    CytonDaisyTimingCollectionError,
    CytonDaisyTimingCollector,
    _AnchorSendFailed,
    _cancel_failure_reason,
)
from eeg.testing.technical_workflows import (
    TechnicalValidationWorkflowService,
    TechnicalWorkflowError,
)

PROFILE = "technical_validation_clock_timing_information.v1"
STATE_SCHEMA = "technical_validation_clock_timing_information_state.v1"
RECORDING_DURATION_S = 600.0
#: The ONE marker-spacing constant. A rig measurement may widen it (for example to 15
#: or 20 s) if the marker pauses come too close to the stream-loss threshold; the
#: threshold itself is never changed here.
MARKER_SPACING_S = 10.0
MARKER_RATES_HZ = (72, 80, 90)
MARKER_ROLE = "clock_timing_information_marker.v1"
OPEN_STATES = frozenset({"queued", "running"})
#: The plain reason a recording whose Run ended under it is failed with (for example the
#: stream service aborts the Run after a stream loss). Its figures are never computed.
RUN_ENDED_REASON = (
    "The Run ended during the clock-timing information recording (for example the EEG stream "
    "was lost); the recording was stopped and gives no figures"
)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def marker_offsets_s(
    duration_s: float = RECORDING_DURATION_S, spacing_s: float = MARKER_SPACING_S
) -> tuple[float, ...]:
    """Offsets from the recording start: one every ``spacing_s``, the last at least
    ``spacing_s`` before the end (so its frame is on the card before RUN_END)."""

    offsets: list[float] = []
    index = 1
    while index * float(spacing_s) <= float(duration_s) - float(spacing_s) + 1e-9:
        offsets.append(round(index * float(spacing_s), 6))
        index += 1
    return tuple(offsets)


class ClockTimingInformationStore(TechnicalValidationWorkflowService):
    """The information recording's own records, in their own folder: never listed with,
    matched as, or selected as a 25-second timing check."""

    def begin(  # type: ignore[override]
        self,
        profile_id: str = PROFILE,
        *,
        equipment: Mapping[str, Any],
        operator_confirmed: bool,
        input_confirmed: bool,
    ) -> dict[str, Any]:
        if profile_id != PROFILE:
            raise TechnicalWorkflowError("unknown clock-timing information recording")
        blockers = []
        if not operator_confirmed:
            blockers.append("Explicit operator confirmation is required")
        for key, label in (
            ("real_eeg", "Real Cyton is required"),
            ("daisy", "Daisy must be attached"),
            ("sd", "SD card readiness must be confirmed"),
        ):
            if not equipment.get(key):
                blockers.append(label)
        if equipment.get("clock") != "1x":
            blockers.append("Real-device technical validation requires the 1x real-time clock")
        if not input_confirmed:
            blockers.append("Confirmation that the electrodes are on the phantom and the live traces vary is required")
        if blockers:
            raise TechnicalWorkflowError("; ".join(blockers))
        if any(row.get("status") in OPEN_STATES for row in self.list()):
            raise TechnicalWorkflowError("a clock-timing information recording is already running")
        identity = "clockinfo-" + uuid.uuid4().hex[:16]
        self._path(identity).mkdir(parents=True, exist_ok=False)
        offsets = marker_offsets_s()
        state = {
            "schema_version": STATE_SCHEMA,
            "workflow_id": identity,
            "workflow_profile": PROFILE,
            "purpose": "TECHNICAL_VALIDATION",
            "information_only": True,
            "status": "queued",
            "active_step": "Starting the 10-minute clock-timing information recording",
            "equipment": dict(equipment),
            "current_run_id": None,
            "blocking_reasons": [],
            "markers_planned": len(offsets),
            "marker_spacing_s": MARKER_SPACING_S,
            "markers_sent": None,
            "expected_sd_filename": None,
            "progress": {"elapsed_s": 0.0, "duration_s": RECORDING_DURATION_S, "stage": "queued"},
            "timing_information": None,
            "recheck": None,
            "scientific_outputs_created": False,
            "formal_slot_effect": "none",
            "created_at": _now(),
            "updated_at": _now(),
        }
        self.save(identity, state)
        return state

    def latest(self, profile_id: str = PROFILE) -> dict[str, Any] | None:  # type: ignore[override]
        return super().latest(profile_id)

    def latest_complete_information(self) -> dict[str, Any] | None:
        """The newest stored ``timing_information`` block, or ``None``. Reads only the
        small state files (no evidence, no card)."""

        rows = [
            row for row in self.list()
            if row.get("workflow_profile") == PROFILE and isinstance(row.get("timing_information"), Mapping)
        ]
        if not rows:
            return None
        row = sorted(rows, key=lambda item: str(item.get("created_at") or ""))[-1]
        return {"workflow_id": row.get("workflow_id"), **dict(row["timing_information"])}


class ClockTimingInformationCollector(CytonDaisyTimingCollector):
    """RUN_START, a marker every ``MARKER_SPACING_S``, RUN_END; no live capture, no verdict.

    Reuses the 25-second collector's tested stop and marker-recording paths (a frame on
    the wire is never abandoned; RUN_END failure still closes the recording; the stream
    is left as found; a Run that ended under it is reported with ``RUN_ENDED_REASON``).
    Its own ``run`` and Recheck replace the timing check's.
    """

    RUN_ENDED_REASON = RUN_ENDED_REASON

    def __init__(
        self, store: ClockTimingInformationStore, *, protocol_manager, board_manager,
        sleeper=asyncio.sleep, run_start_state=None,
    ):
        super().__init__(
            store, protocol_manager=protocol_manager, board_manager=board_manager,
            stream_service=None, sleeper=sleeper, run_start_state=run_start_state,
        )
        self._run_end_recorded = False

    def assert_available(self) -> None:
        if any(not task.done() for task in self._tasks.values()):
            raise CytonDaisyTimingCollectionError("a clock-timing information recording is already running")

    def start(self, workflow_id: str) -> dict[str, Any]:
        self.assert_available()
        task = asyncio.create_task(self.run(workflow_id), name=f"clock-timing-information-{workflow_id}")
        self._tasks[workflow_id] = task
        task.add_done_callback(lambda _task: self._forget(workflow_id))
        return self.workflows.status(workflow_id)

    def _send_alignment_anchors(self, run_id: str, start_s: float, stop: threading.Event) -> list[dict[str, Any]]:
        sent: list[dict[str, Any]] = []
        for index, offset in enumerate(marker_offsets_s()):
            if not self._wait_until(float(start_s) + float(offset), stop):
                break
            sent_at = self._host_clock()
            try:
                marker = dict(self._semantic.condition_onset(
                    run_id=run_id,
                    sequence_index=index,
                    rate_hz=int(MARKER_RATES_HZ[index % len(MARKER_RATES_HZ)]),
                    permutation_index=0,
                    position_in_permutation=index % 256,
                ))
            except Exception as exc:  # noqa: BLE001 -- re-raised with the markers already sent
                raise _AnchorSendFailed(exc, sent) from exc
            marker["collector_host_clock_s"] = sent_at
            marker["clock_timing_information_marker"] = {
                "role": MARKER_ROLE,
                "planned_offset_s": float(offset),
                "scientific_condition": None,
            }
            sent.append(marker)
        return sent

    def _progress(self, workflow_id: str, elapsed: float, stage: str) -> None:
        current = self.workflows.status(workflow_id)
        current.update(
            progress={"elapsed_s": float(elapsed), "duration_s": RECORDING_DURATION_S, "stage": stage},
            updated_at=_now(),
        )
        self.workflows.save(workflow_id, current)

    async def run(self, workflow_id: str) -> dict[str, Any]:
        state = self.workflows.status(workflow_id)
        if state.get("workflow_profile") != PROFILE or state.get("status") != "queued":
            raise CytonDaisyTimingCollectionError("clock-timing information recording is not queued")
        session: dict[str, Any] | None = None
        anchors: dict[str, Any] | None = None
        self._restore_stream = self._stream_running()
        self._run_start_attempted_for = None
        sent_count = 0
        try:
            try:
                started = await self._start_recording_run(workflow_id, PROFILE)
            except asyncio.CancelledError:
                session = self._session_of_cancelled_start(workflow_id, "clock-timing-information-")
                raise
            session = {
                "workflow_id": workflow_id,
                "run_id": started["run_id"],
                "run_dir": started["run_dir"],
                "collector_session_id": "clock-timing-information-" + uuid.uuid4().hex,
            }
            self._run_start_attempted_for = str(started["run_id"])
            await self._send_and_record_run_event(started["run_id"], "RUN_START")
            sent_count = 1
            start_s = self._host_clock()
            stop_markers = threading.Event()
            anchors = {
                "stop": stop_markers,
                "recorded": False,
                "future": asyncio.get_running_loop().run_in_executor(
                    None, self._send_alignment_anchors, str(started["run_id"]), start_s, stop_markers
                ),
            }
            state.update(
                status="running",
                current_run_id=started["run_id"],
                collector_session=session,
                active_step="Recording the 10-minute clock-timing information recording",
                progress={"elapsed_s": 0.0, "duration_s": RECORDING_DURATION_S, "stage": "recording"},
                updated_at=_now(),
            )
            self.workflows.save(workflow_id, state)
            for elapsed in range(1, int(RECORDING_DURATION_S) + 1):
                await self._sleep(1.0)
                self._assert_run_still_ours(session)
                self._progress(workflow_id, elapsed, "recording")
            await self._finish_anchors(anchors, cancel=False)
            sent_count += len(anchors.get("sent_markers") or [])
            self._assert_run_still_ours(session)
            self._run_end_recorded = False
            run_end_error = await self._stop_recording(session, complete=True, reason=None)
            if run_end_error is not None:
                raise CytonDaisyTimingCollectionError(run_end_error)
            if not self._run_end_recorded:
                raise CytonDaisyTimingCollectionError("RUN_END not sent")
            current = self.workflows.status(workflow_id)
            current.update(
                status="awaiting_sd",
                completed_run_ids=[str(started["run_id"])],
                active_step="Recording complete; copy this recording's card file, then Recheck",
                blocking_reasons=[],
                markers_sent=sent_count + 1,  # RUN_START + markers + RUN_END (recorded, checked above)
                progress={"elapsed_s": RECORDING_DURATION_S, "duration_s": RECORDING_DURATION_S, "stage": "awaiting_sd"},
                updated_at=_now(),
            )
            self.workflows.save(workflow_id, current)
            return current
        except asyncio.CancelledError as cancel:
            stop_reason, close_reason = self._stop_request(workflow_id)
            reason = self._join_reason(stop_reason, _cancel_failure_reason(cancel))
            try:
                await self._finish_anchors(anchors, cancel=True)
            except (Exception, asyncio.CancelledError) as marker_exc:  # noqa: BLE001
                reason = self._join_reason(reason, f"marker evidence not recorded: {str(marker_exc) or type(marker_exc).__name__}")
            if session is not None:
                reason = self._join_reason(reason, await self._close_after_failure(session, close_reason))
            return self.workflows.stop_incomplete(workflow_id, reason=reason)
        except Exception as exc:
            reason = str(exc)
            try:
                await self._finish_anchors(anchors, cancel=True)
            except Exception as marker_exc:  # noqa: BLE001
                reason = self._join_reason(reason, f"marker evidence not recorded: {marker_exc}")
            if session is not None:
                reason = self._join_reason(reason, await self._close_after_failure(session, reason))
            current = self.workflows.status(workflow_id)
            if current.get("status") in {"queued", "running"}:
                return self.workflows.stop_incomplete(workflow_id, reason=reason)
            raise

    def _assert_run_still_ours(self, session: Mapping[str, Any]) -> None:
        if not self._run_is_ours(session):
            raise CytonDaisyTimingCollectionError(RUN_ENDED_REASON)

    async def _stop_recording(self, session: Mapping[str, Any], *, complete: bool, reason: str | None) -> str | None:
        """As the timing check's (which never stops a Run that is not this recording's and
        reports a Run that ended under it, even during the RUN_END close, with
        ``RUN_ENDED_REASON``), and records whether RUN_END was recorded."""

        original = self._record_marker

        def noting(value):
            original(value)
            # R2-1 (b): counted only when recorded into this recording's own Run
            if isinstance(value, Mapping) and value.get("frame_type") == "RUN_END" and self._run_is_ours(session):
                self._run_end_recorded = True

        self._record_marker = noting  # type: ignore[method-assign]
        try:
            return await super()._stop_recording(session, complete=complete, reason=reason)
        finally:
            self._record_marker = original  # type: ignore[method-assign]

    async def _finish_anchors(self, anchors: dict[str, Any] | None, *, cancel: bool) -> None:
        """As the timing check's, and keeps the count of markers recorded."""

        if anchors and not anchors["recorded"]:
            original = self._record_marker
            recorded: list[dict[str, Any]] = []

            def counting(value):
                recorded.append(value)
                original(value)

            self._record_marker = counting  # type: ignore[method-assign]
            try:
                await super()._finish_anchors(anchors, cancel=cancel)
            finally:
                self._record_marker = original  # type: ignore[method-assign]
                anchors["sent_markers"] = recorded
            return
        await super()._finish_anchors(anchors, cancel=cancel)

    # ------------------------------------------------------------------ card and Recheck

    def expected_sd_filename(self, workflow_id: str) -> str | None:  # type: ignore[override]
        """This recording's card file name, as the board reported it
        (:func:`run_card_filename` on this recording's own Run). Reads only."""

        try:
            state = self.workflows.status(workflow_id)
            stored = state.get("expected_sd_filename")
            if isinstance(stored, str) and stored and Path(stored).name == stored:
                return stored  # kept once read: the attach rewrites the transfer status
            run_dir = Path(str((state.get("collector_session") or {})["run_dir"]))
        except (TechnicalWorkflowError, OSError, KeyError, TypeError, ValueError):
            return None
        return run_card_filename(run_dir)

    def status_with_filename(self, workflow_id: str) -> dict[str, Any]:
        state = self.workflows.status(workflow_id)
        if state.get("status") in {"awaiting_sd", "complete"}:
            state["expected_sd_filename"] = self.expected_sd_filename(workflow_id)
        return state

    def scan_and_recheck_sd(self, workflow_id: str) -> dict[str, Any]:  # type: ignore[override]
        """Worker thread. Attach THIS recording's own card file, then compute the block
        once. Always saves and returns a state whose ``recheck`` states the outcome."""

        state = self.workflows.status(workflow_id)
        if state.get("workflow_profile") != PROFILE:
            raise TechnicalWorkflowError("not a clock-timing information recording")
        name = self.expected_sd_filename(workflow_id)
        if name and state.get("expected_sd_filename") != name:
            state["expected_sd_filename"] = name
            self.workflows.save(workflow_id, state)
        try:
            outcome = self._recheck(state, workflow_id)
        except Exception as exc:  # noqa: BLE001 -- Recheck always ends with a stated outcome
            outcome = {"outcome": "error", "message": f"Recheck could not finish: {type(exc).__name__}: {exc}"}
        current = self.workflows.status(workflow_id)
        current["recheck"] = {**outcome, "checked_at": _now()}
        current["expected_sd_filename"] = current.get("expected_sd_filename") or self.expected_sd_filename(workflow_id)
        current["updated_at"] = _now()
        if "timing_information" in outcome:
            current["timing_information"] = outcome.pop("timing_information")
            current["recheck"].pop("timing_information", None)
            current.update(status="complete", active_step="Clock-timing information ready (information only)")
        self.workflows.save(workflow_id, current)
        return current

    def _recheck(self, state: Mapping[str, Any], workflow_id: str) -> dict[str, Any]:
        status = state.get("status")
        if status == "complete" and isinstance(state.get("timing_information"), Mapping):
            return {"outcome": "already_computed", "message": "The information was already computed for this recording"}
        if status != "awaiting_sd":
            return {"outcome": "not_ready", "message": f"Not checked: the recording is {status}"}
        if getattr(self.protocol_manager, "active_run", None) is not None:
            return {"outcome": "recording", "message": "Not checked: a recording is running"}
        run_dir = Path(str((state.get("collector_session") or {}).get("run_dir") or "")).resolve(strict=False)
        name = self.expected_sd_filename(workflow_id)
        try:
            attached = resolve_run_artifacts(run_dir).sd_source
        except (OSError, ValueError, json.JSONDecodeError):
            attached = None
        scan: dict[str, Any] = {"outcome": "already_attached", "filename": attached.name if attached else None}
        if attached is None:
            if name is None:
                return {"outcome": "name_unavailable", "filename": None,
                        "message": "Not checked: the board did not report this recording's card file name"}
            from eeg.protocols import SDDropzoneService

            found = SDDropzoneService(data_dir=Path(self.protocol_manager.base_dir)).scan_expected_file(
                run_id=str(state.get("current_run_id")), expected_filename=name,
            )
            scan = {key: found.get(key) for key in ("outcome", "filename", "message")}
            if scan["outcome"] != "attached":
                return scan
            try:
                attached = resolve_run_artifacts(run_dir).sd_source
            except (OSError, ValueError, json.JSONDecodeError):
                attached = None
            if attached is None:
                return {"outcome": "not_attached", "filename": name,
                        "message": f"{name} was scanned but is not attached to this recording"}
        block = self._information_block(run_dir, attached, int(state.get("markers_sent") or 0))
        return {
            "outcome": "computed" if block.get("unavailable_reason") is None else "computed_with_limitations",
            "filename": attached.name,
            "message": "Clock-timing information computed (information only)",
            "timing_information": block,
        }

    def _information_block(self, run_dir: Path, sd_source: Path, markers_sent: int) -> dict[str, Any]:
        """Main's own card-to-computer fit, then the shared helper. Never raises."""

        from eeg.evidence.bundle_finalization import RunBundleFinalizer

        alignment = None
        reason = None
        limitation = None
        try:
            phase4b = RunBundleFinalizer(self.protocol_manager.base_dir).evaluate_sd_alignment(run_dir, sd_source)
            alignment = phase4b.get("alignment")
            if not isinstance(alignment, Mapping) or not alignment.get("fit_available"):
                reason = (
                    "The card-to-computer fit is not available: "
                    + str(phase4b.get("alignment_error") or (alignment or {}).get("status") or "no fit")
                )
            else:
                match_state = str((phase4b.get("run_match") or {}).get("state") or "unknown")
                parts = []
                if alignment.get("run_complete") is not True:
                    parts.append("the card file does not hold the whole Run")
                if match_state != "matched_complete":
                    parts.append(f"the card file's match to this Run is {match_state}")
                if parts:
                    limitation = "; ".join(parts)
        except Exception as exc:  # noqa: BLE001
            reason = f"The card-to-computer fit could not be computed: {type(exc).__name__}: {exc}"
        block = build_timing_information(alignment, anchors_expected=markers_sent)
        if limitation is not None:
            # lost markers are tolerated: the figures stay (information only), the limitation is stated
            reason = (
                f"Computed with limitations: {limitation}; the figures use "
                f"{block.get('anchors_matched')} of {block.get('anchors_expected')} markers"
            )
        if reason is not None:
            block["unavailable_reason"] = "; ".join(part for part in (reason, block.get("unavailable_reason")) if part)
        return block


__all__ = [
    "ClockTimingInformationCollector", "ClockTimingInformationStore", "MARKER_SPACING_S",
    "PROFILE", "RECORDING_DURATION_S", "marker_offsets_s",
]
