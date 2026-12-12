"""(operator) the 30 s quality-limits recording is
not valid without a fresh contact check immediately before it.

One press runs, server-side, ONE operation:

1. the 16-channel contact check -- the same "Check all" transaction
   ``POST /api/impedance`` runs (hardware ``eeg.impedance.measure_all`` or the
   emulator's ``run_simulated_impedance``) on the CURRENT board connection,
   written as a durable setup contact record
   (:func:`eeg.operational_qc.contact_record.write_contact_record`);
2. its verdict against the frozen phantom contact policy -- the SAME
   evaluator Arm step 3 uses (``eeg.eeg_preflight._contact_qualification_check``)
   read back from the record just written, never a second rule;
3. only if every channel passes: the recording and the limits (the caller's
   ``record_fn``).

If any channel fails, nothing is recorded and no limits are written; the
result carries the 16 values and names each failed channel ("re-gel CH n").
No older contact record can satisfy the operation: the record is made by the
operation itself, and the limits record stores that record's id, digest and
time (``contact_record`` in the durable record, bound into the Pre-run
signature).

Progress is shared server-side state (:class:`QualityLimitsOperation`)
channel n of 16, then the recording, with an elapsed clock and an ETA, so a
reloaded or second browser can read it (``GET
/api/pre-run/hardware-system-test/qc-thresholds/progress`` and the
``quality_limits_operation`` block of ``GET /api/pre-run-validation``).
"""

from __future__ import annotations

import asyncio
import threading
import time
import uuid
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable, Mapping

from eeg.operational_qc.stream_link_guard import stream_lost_reason
from eeg.operational_qc.contact_record import (
    ContactRecordError,
    REQUIRED_CONTACT_CHANNELS,
    write_contact_record,
)

SCHEMA = "quality_limits_operation.v1"
CHANNELS_TOTAL = 16

#: single ping group (60 pings x 2 s = 120 s) that follows the raw window
#: inside the recording stage (see ``eeg.routes_diagnostics_calibration_qc.
#: _SYNC_PULSE_SLEEP``); only used for the stage's ETA, never for a decision.
SYNC_PULSES_ESTIMATE_S = 120.0

STATE_IDLE = "idle"
STATE_RUNNING = "running"
STATE_PASSED = "passed"
STATE_CONTACT_FAILED = "contact_failed"
STATE_FAILED = "failed"

STAGE_CONTACT = "contact"
STAGE_RECORDING = "recording"
STAGE_DONE = "done"


#: settle fix. After the scan the stream loop needs a moment to observe
#: IMPEDANCE_TEST -> NORMAL_EEG; opening the recording tap before then makes
#: the loop's own transition interrupt it. Wait (bounded) for the loop to
#: report NORMAL_EEG and deliver a fresh batch in it; fail closed on expiry.
STREAM_SETTLE_TIMEOUT_S = 10.0
STREAM_SETTLE_POLL_S = 0.05


async def wait_for_stream_settled(
    stream: Any,
    bfm: Any,
    *,
    timeout_s: float = STREAM_SETTLE_TIMEOUT_S,
    poll_s: float = STREAM_SETTLE_POLL_S,
) -> str | None:
    """Return ``None`` once the stream is settled in NORMAL_EEG, else a reason.

    With no polling stream loop the capture reads the board directly and
    there is no loop transition to race, so nothing is waited for.
    """

    probe = getattr(stream, "is_polling", None)
    if stream is None or probe is None or not (probe() if callable(probe) else probe):
        return None
    deadline = time.monotonic() + float(timeout_s)
    while True:
        if (
            not getattr(bfm, "_impedance_running", False)
            and getattr(stream, "observed_signal_state", None) == "NORMAL_EEG"
            and int(getattr(stream, "batches_since_state_change", 0)) >= 1
        ):
            return None
        if time.monotonic() >= deadline:
            return (
                "the EEG stream did not settle back to normal EEG after the contact "
                f"check within {timeout_s:g} s (observed state: "
                f"{getattr(stream, 'observed_signal_state', None)!r})"
            )
        await asyncio.sleep(poll_s)


def _iso_now() -> str:
    return datetime.now(timezone.utc).isoformat()


class QualityLimitsOperation:
    """Server-held progress of the contact-then-record press (one at a time).

    Thread-safe; every reader gets a fresh dict from :meth:`snapshot` with
    elapsed seconds and ETAs computed at read time, so two browsers polling
    the same operation see the same stage and the same clock.
    """

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._lock = threading.Lock()
        self._reset()

    def _reset(self) -> None:
        self._state = STATE_IDLE
        self._operation_id: str | None = None
        self._stage: str | None = None
        self._started_at: str | None = None
        self._finished_at: str | None = None
        self._t_started: float | None = None
        self._t_finished: float | None = None
        self._contact_estimate_s = 0.0
        self._t_contact_started: float | None = None
        self._t_contact_finished: float | None = None
        self._channels: dict[str, dict[str, Any]] = {}
        self._contact_verdict: dict[str, Any] | None = None
        self._recording_duration_s: float | None = None
        self._recording_estimate_s = 0.0
        self._t_recording_started: float | None = None
        self._t_recording_finished: float | None = None
        self._stream_settling = False
        self._result: dict[str, Any] | None = None
        self._error: str | None = None

    # -- writers ---------------------------------------------------------
    @property
    def running(self) -> bool:
        with self._lock:
            return self._state == STATE_RUNNING

    def begin(self, *, contact_estimate_s: float, recording_duration_s: float) -> str | None:
        """Start a new operation; ``None`` if one is already running."""

        with self._lock:
            if self._state == STATE_RUNNING:
                return None
            self._reset()
            self._state = STATE_RUNNING
            self._operation_id = uuid.uuid4().hex
            self._stage = STAGE_CONTACT
            self._started_at = _iso_now()
            self._t_started = self._t_contact_started = self._clock()
            self._contact_estimate_s = float(contact_estimate_s)
            self._recording_duration_s = float(recording_duration_s)
            self._recording_estimate_s = float(recording_duration_s) + SYNC_PULSES_ESTIMATE_S
            return self._operation_id

    def channel_done(self, label: str, result: Mapping[str, Any] | None) -> None:
        result = result or {}
        value = result.get("compatibility_estimate_kohm", result.get("z_kohm"))
        numeric = isinstance(value, (int, float)) and not isinstance(value, bool)
        with self._lock:
            self._channels[str(label)] = {
                "kohm": round(float(value), 2) if numeric else None,
                "evaluable": result.get("evaluable"),
                "status": result.get("status"),
            }

    def contact_finished(self, verdict: Mapping[str, Any]) -> None:
        with self._lock:
            self._t_contact_finished = self._clock()
            self._contact_verdict = dict(verdict)

    def recording_stage_entered(self) -> None:
        """The contact check passed: show step 2 now. The recording clock
        starts later, at :meth:`recording_started`, once the stream has
        settled."""

        with self._lock:
            self._stage = STAGE_RECORDING

    def recording_started(self) -> None:
        with self._lock:
            self._stage = STAGE_RECORDING
            self._t_recording_started = self._clock()

    def stream_settling(self, settling: bool) -> None:
        with self._lock:
            self._stream_settling = bool(settling)

    def finish(self, state: str, *, result: Mapping[str, Any] | None = None, error: str | None = None) -> None:
        with self._lock:
            now = self._clock()
            if self._t_contact_finished is None and self._t_contact_started is not None:
                self._t_contact_finished = now
            if self._t_recording_started is not None and self._t_recording_finished is None:
                self._t_recording_finished = now
            self._state = state
            self._stream_settling = False
            self._stage = STAGE_DONE
            self._t_finished = now
            self._finished_at = _iso_now()
            self._result = dict(result) if result is not None else None
            self._error = error

    def reset(self) -> None:
        """Test helper: forget any prior operation."""

        with self._lock:
            self._reset()

    # -- reader ----------------------------------------------------------
    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            now = self._clock()
            if self._operation_id is None:
                return {"schema": SCHEMA, "state": STATE_IDLE, "running": False, "stage": None}
            end = self._t_finished if self._t_finished is not None else now
            elapsed = max(0.0, end - (self._t_started or end))

            contact_end = self._t_contact_finished if self._t_contact_finished is not None else end
            contact_elapsed = max(0.0, contact_end - (self._t_contact_started or contact_end))
            contact_active = self._stage == STAGE_CONTACT
            contact: dict[str, Any] = {
                "channels_total": CHANNELS_TOTAL,
                "channels_done": len(self._channels),
                # The channel being measured right now (1-based); once the
                # scan is over, the last channel reported.
                "channel": min(CHANNELS_TOTAL, len(self._channels) + (1 if contact_active else 0)) or None,
                "channels": {k: dict(v) for k, v in sorted(self._channels.items())},
                "elapsed_s": round(contact_elapsed, 1),
                "estimate_s": round(self._contact_estimate_s, 1),
                "eta_s": round(max(0.0, self._contact_estimate_s - contact_elapsed), 1) if contact_active else 0.0,
                "active": contact_active,
                "passed": None,
                "failed_channels": [],
                "re_gel": [],
                "board_fault_channels": [],
                "transport": {"polluted_replies": 0, "retries": 0},
                "record": None,
            }
            if self._contact_verdict is not None:
                for key in (
                    "passed", "failed_channels", "re_gel", "board_fault_channels",
                    "transport", "record", "message",
                ):
                    if key in self._contact_verdict:
                        contact[key] = self._contact_verdict[key]

            recording: dict[str, Any] | None = None
            if self._t_recording_started is not None:
                rec_end = self._t_recording_finished if self._t_recording_finished is not None else now
                rec_elapsed = max(0.0, rec_end - self._t_recording_started)
                rec_active = self._stage == STAGE_RECORDING
                recording = {
                    "duration_s": self._recording_duration_s,
                    "elapsed_s": round(rec_elapsed, 1),
                    "estimate_s": round(self._recording_estimate_s, 1),
                    "eta_s": round(max(0.0, self._recording_estimate_s - rec_elapsed), 1) if rec_active else 0.0,
                    "active": rec_active,
                }

            if self._state == STATE_RUNNING:
                if self._stage == STAGE_CONTACT:
                    eta = max(0.0, self._contact_estimate_s - contact_elapsed) + self._recording_estimate_s
                else:
                    rec_elapsed = (recording or {}).get("elapsed_s") or 0.0
                    eta = max(0.0, self._recording_estimate_s - rec_elapsed)
            else:
                eta = 0.0
            return {
                "schema": SCHEMA,
                "operation_id": self._operation_id,
                "state": self._state,
                "running": self._state == STATE_RUNNING,
                "stage": self._stage,
                "started_at": self._started_at,
                "finished_at": self._finished_at,
                "elapsed_s": round(elapsed, 1),
                "eta_s": round(eta, 1),
                "contact": contact,
                "recording": recording,
                "stream_settling": bool(self._stream_settling),
                "result": dict(self._result) if self._result is not None else None,
                "error": self._error,
            }


#: The one operation of this server process (one board, one press at a time).
OPERATION = QualityLimitsOperation()


def quality_limits_operation_snapshot() -> dict[str, Any]:
    """The shared progress of the press, for any reader (poll endpoint, the
    Pre-run state payload)."""

    return OPERATION.snapshot()


def re_gel_instructions(failed_channels: list[str]) -> list[str]:
    """``["CH03", "CH07"]`` -> ``["re-gel CH03", "re-gel CH07"]``."""

    return [f"re-gel {label}" for label in failed_channels]


async def _run_scan(bfm: Any, on_channel: Callable[[int, dict], Awaitable[None] | None]) -> dict:
    """The "Check all" scan, exactly as ``POST /api/impedance`` runs it."""

    if getattr(bfm, "is_emulator", False):
        summary = await bfm.run_simulated_impedance(progress_callback=on_channel)
        # fix round: stamp the synthetic press scan with the current
        # method exactly as hardware scans are stamped.
        from eeg.impedance import stamp_emulated_method

        return await asyncio.to_thread(stamp_emulated_method, summary)
    from eeg.impedance import measure_all

    return await measure_all(
        bfm,
        on_channel,
        skip_channels=set(getattr(bfm, "railed_channels", set()) or set()),
    )


def _contact_estimate_s(bfm: Any) -> float:
    try:
        if getattr(bfm, "is_emulator", False):
            return float(bfm.emulator_impedance_estimated_duration_s())
        from eeg.board import NUM_EEG_CHANNELS
        from eeg.cyton_impedance_transaction import estimated_impedance_duration_s

        railed = {
            int(c)
            for c in (getattr(bfm, "railed_channels", set()) or set())
            if 1 <= int(c) <= NUM_EEG_CHANNELS
        }
        return float(estimated_impedance_duration_s(NUM_EEG_CHANNELS - len(railed)))
    except Exception:  # an estimate only; never a reason to refuse
        return 0.0


def _judge_fresh_record(state: Any, bfm: Any, record: Mapping[str, Any]) -> dict[str, Any]:
    """Judge the record just written with Arm step 3's own evaluator, and
    verify the evaluator really read THAT record (not an older one)."""

    from eeg.eeg_preflight import _contact_qualification_check

    result = _contact_qualification_check(
        bfm,
        "hardware",
        investigator_validation=getattr(state, "investigator_validation", None),
    )
    detail = result.get("detail") or {}
    if detail.get("record_measured_at") not in (None, record.get("measured_at")):
        # The evaluator read a different (older) record: fail closed.
        return {
            "passed": False,
            "message": (
                "The contact check just made could not be read back as the latest "
                "contact record -- nothing was recorded."
            ),
            "detail": detail,
        }
    return result


async def run_contact_then_record(
    state: Any,
    bfm: Any,
    *,
    recording_duration_s: float,
    record_fn: Callable[[dict[str, Any]], Awaitable[tuple[int, dict[str, Any]]]],
    operation: QualityLimitsOperation | None = None,
    stream: Any = None,
) -> tuple[int, dict[str, Any]]:
    """The operation. Returns ``(http_status, body)``.

    ``record_fn(contact_record_identity)`` does the recording and the limits
    write (stage 3); it is only ever called after a fresh, passing contact
    check, with that check's ``{id, digest, measured_at...}``.
    """

    op = operation or OPERATION
    if not getattr(bfm, "is_streaming", False) or getattr(bfm, "board", None) is None:
        return 409, {"error": "Board not streaming -- the contact check cannot run."}
    # Session 9: refuse before any board command when the link is already dead.
    lost = stream_lost_reason(bfm)
    if lost is not None:
        return 409, {"error": lost, "recorded": False, "limits_written": False}
    busy = None
    for flag, reason in (
        ("_impedance_running", "An impedance check is currently using the board"),
        ("_operational_qc_capture_running", "An operational-QC capture is already running"),
    ):
        if getattr(bfm, flag, False):
            busy = reason
            break
    if busy is not None:
        return 409, {"error": f"{busy} -- wait for it to finish first."}

    operation_id = op.begin(
        contact_estimate_s=_contact_estimate_s(bfm), recording_duration_s=recording_duration_s
    )
    if operation_id is None:
        return 409, {
            "error": "A quality-limits capture is already running -- wait for it to finish first.",
            "operation": op.snapshot(),
        }

    def _fail(status_state: str, status: int, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        body = {**body, "operation_id": operation_id}
        op.finish(status_state, result=body, error=body.get("error"))
        body["operation"] = op.snapshot()
        return status, body

    try:
        # -- 1. the fresh 16-channel contact check ------------------------
        async def on_channel(channel: int, result: dict) -> None:
            op.channel_done(f"CH{int(channel):02d}", result)

        bfm._impedance_running = True
        try:
            summary = await _run_scan(bfm, on_channel)
        finally:
            bfm._impedance_running = False

        try:
            record = write_contact_record(bfm, summary, phase=None, state=state)
        except ContactRecordError as exc:
            op.contact_finished({"passed": False, "failed_channels": [], "re_gel": [], "record": None})
            return _fail(
                STATE_FAILED,
                409,
                {
                    "error": f"The contact check could not be recorded: {exc}",
                    "recorded": False,
                    "limits_written": False,
                },
            )
        contact_identity = {
            "id": record["record_digest"],
            "digest": record["record_digest"],
            "measured_at": record["measured_at"],
            "connection_identity": (record.get("board_identity") or {}).get("connection_identity"),
        }

        # -- 2. the verdict, by Arm step 3's own evaluator -----------------
        verdict = _judge_fresh_record(state, bfm, record)
        detail = verdict.get("detail") or {}
        channels = dict(detail.get("channels") or {})
        failed = list(detail.get("failed_channels") or [])
        scan_complete = set((record.get("channels") or {})) >= set(REQUIRED_CONTACT_CHANNELS)
        passed = bool(verdict.get("passed")) and scan_complete
        evidence = record.get("transport_evidence") or {}
        fault_set = set(evidence.get("board_fault_channels") or [])
        # Display split only: failed_channels (the verdict) is unchanged. A
        # channel that failed because the board link failed is not re-gelled.
        board_fault = sorted(fault_set)
        electrode_failed = [label for label in failed if label not in fault_set]
        transport = {
            "polluted_replies": int(evidence.get("polluted_replies") or 0),
            "retries": int(evidence.get("retries") or 0),
        }
        op.contact_finished(
            {
                "passed": passed,
                "failed_channels": failed,
                "re_gel": re_gel_instructions(electrode_failed),
                "board_fault_channels": board_fault,
                "transport": transport,
                "record": contact_identity,
                "message": verdict.get("message"),
            }
        )
        if not passed:
            values = channels or {
                label: (entry or {}).get("z_kohm")
                for label, entry in (record.get("channels") or {}).items()
            }
            regel = re_gel_instructions(electrode_failed)
            return _fail(
                STATE_CONTACT_FAILED,
                409,
                {
                    "error": (
                        "Quality-limits capture refused: the fresh contact check did not "
                        "pass. "
                        + (("; ".join(regel)[:1].upper() + "; ".join(regel)[1:] + ". ") if regel else "")
                        + (
                            "Board communication fault, not the electrode, on "
                            + ", ".join(board_fault)
                            + " (polluted or missing board replies). "
                            if board_fault
                            else ""
                        )
                        + str(verdict.get("message") or "")
                    ).strip(),
                    "contact_passed": False,
                    "recorded": False,
                    "limits_written": False,
                    "channels_kohm": values,
                    "failed_channels": failed,
                    "re_gel": regel,
                    "board_fault_channels": board_fault,
                    "transport": transport,
                    "contact_record": contact_identity,
                    "action": (
                        (
                            "Board communication fault on "
                            + ", ".join(board_fault)
                            + ": do not re-gel for that; press again"
                            + (
                                ", and re-gel " + ", ".join(electrode_failed) + " first"
                                if electrode_failed
                                else ""
                            )
                        )
                        if board_fault
                        else verdict.get("action") or "Re-gel the named channels and press again"
                    ),
                    "detail": detail,
                },
            )

        # -- 3. only now: the recording and the limits --------------------
        op.recording_stage_entered()
        op.stream_settling(True)
        try:
            unsettled = await wait_for_stream_settled(stream, bfm)
        finally:
            op.stream_settling(False)
        if unsettled is not None:
            return _fail(
                STATE_FAILED,
                409,
                {
                    "error": (
                        "Quality-limits capture refused: " + unsettled
                        + ". Nothing was recorded and no limits were written; press again."
                    ),
                    "recorded": False,
                    "limits_written": False,
                    "contact_passed": True,
                    "contact_record": contact_identity,
                },
            )
        # The recording clock and ETA start only once the stream has settled
        # so a refused settle never leaves a started recording.
        op.recording_started()
        status, body = await record_fn(contact_identity)
        body = {
            **body,
            "contact_passed": True,
            "channels_kohm": channels,
            "contact_record": contact_identity,
            "operation_id": operation_id,
        }
        op.finish(
            STATE_PASSED if status == 200 else STATE_FAILED,
            result=body,
            error=None if status == 200 else str(body.get("error") or "recording failed"),
        )
        body["operation"] = op.snapshot()
        return status, body
    except asyncio.CancelledError:
        op.finish(STATE_FAILED, error="The quality-limits capture was cancelled.")
        raise
    except Exception as exc:  # fail closed, always leave a readable end state
        return _fail(
            STATE_FAILED,
            409,
            {
                "error": f"The quality-limits capture stopped: {exc}",
                "recorded": False,
                "limits_written": False,
            },
        )


__all__ = [
    "CHANNELS_TOTAL",
    "OPERATION",
    "QualityLimitsOperation",
    "SCHEMA",
    "run_contact_then_record",
    "quality_limits_operation_snapshot",
    "re_gel_instructions",
    "wait_for_stream_settled",
    "STREAM_SETTLE_TIMEOUT_S",
    "STREAM_SETTLE_POLL_S",
]
