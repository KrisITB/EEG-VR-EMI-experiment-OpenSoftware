"""Board, marker, status, and impedance API route registration."""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any, Optional

from fastapi.responses import JSONResponse

from eeg.api_models import (
    BoardStatus,
    MainsFrequencyPayload,
    MarkerRequest,
)
from eeg.board import BOARD_ID, NUM_EEG_CHANNELS, StreamClaimedError, diagnostics_capture_busy_reason
from eeg.cyton_impedance_transaction import estimated_impedance_duration_s
from eeg.filters import OPENBCI_GUI_ENV_NOISE_MODE, OPENBCI_GUI_FILTER_PROFILE
from eeg.impedance import (
    measure_all,
    measure_channel,
    skipped_railed_result,
    stamp_emulated_method,
)
from eeg.impedance_methods import (
    KNOWN_METHOD_IDS,
    LEGACY_METHOD_ALIAS,
    LEGACY_METHOD_ID,
    UnknownImpedanceMethodError,
    resolve_method_id,
)
from eeg.operational_qc.contact_record import SITTING_PHASE, ContactRecordError, write_contact_record
from eeg.operational_qc.stream_link_guard import stream_lost_reason
from eeg.operator_flow import ProtocolOperatorFlow
from eeg.pre_run_refusal_log import log_pre_run_refusals
from eeg.serial_detect import find_openbci_port


def _write_contact_record_best_effort(
    bfm, summary: dict, phase: Optional[str] = None, state: Any = None,
    campaign_id: Optional[str] = None,
) -> None:
    """a
    completed "Check All" scan writes a durable CONTACT RECORD so Arm step
    7's contact sub-check (``eeg/eeg_preflight.py``) can read it without
    measuring anything itself. Best-effort by design: a record-write
    failure (for example, no established connection_identity) must never
    turn an otherwise-successful impedance scan into a reported failure --
    it is logged and the scan's own result is returned unchanged; the
    absence of a record is what Arm step 7 will honestly report later
    ("run Check electrode contact first").

    ``state`` (the ``AppState``) is threaded through to
    :func:`write_contact_record` so it can capture the setup-identity
    facts (board/headset/software identity) --
without it, every production-written
    record had an all-``None`` ``setup_identity`` and was therefore
    invisible to :func:`find_latest_contact_record_by_identity`, so a real
    reconnect never found its own prior record. Both call sites below are
    inside ``register_board_routes(app, state, bfm, ws_mgr)``, where
    ``state`` is already in closure scope."""

    try:
        write_contact_record(bfm, summary, phase=phase, state=state, campaign_id=campaign_id)
    except ContactRecordError as exc:
        logger.warning("Could not write contact record after Check All: %s", exc)
    except Exception:
        logger.exception("Unexpected error writing contact record after Check All")

logger = logging.getLogger("eeg-vr-emi")


def _resolve_impedance_method(
    method: Optional[str], phase: Optional[str] = None
) -> tuple[Optional[str], Optional[JSONResponse]]:
    """resolve the optional ``method`` query parameter.

    ``None``/empty = the current (new) method; the full legacy id or the alias
    ``"legacy"`` = the legacy method; anything else is refused with 422 before
    any board command. fix round (decision, fail closed) the legacy
    method is DIAGNOSTIC ONLY, so legacy combined with any ``phase`` (pre/post
    baselines, the between-sittings check, or any other phase that would write
    a baseline or boundary/sitting record) is refused with 422 too.
    """

    try:
        resolved = resolve_method_id(method)
    except UnknownImpedanceMethodError as exc:
        return None, JSONResponse(
            status_code=422,
            content={
                "error": str(exc),
                "reason_code": "unknown_impedance_method",
                "allowed_methods": [*KNOWN_METHOD_IDS, LEGACY_METHOD_ALIAS],
            },
        )
    if resolved == LEGACY_METHOD_ID and str(phase or "").strip():
        return None, JSONResponse(
            status_code=422,
            content={
                "error": (
                    "The legacy impedance method is diagnostic only: it cannot be run "
                    f"for phase {phase!r} (baselines, boundary and sitting checks use "
                    "the current method). Run it without a phase."
                ),
                "reason_code": "legacy_method_diagnostic_only",
            },
        )
    return resolved, None


def _should_auto_continue_preflight(phase: Optional[str], summary: dict, operator_gate: dict) -> bool:
    """
    Determine if a preflight impedance check should automatically continue the protocol.

    Parameters
    ----------
    phase : Optional[str]
        The current protocol phase, e.g., "pre" or "post".
    summary : dict
        The results of the impedance check.
    operator_gate : dict
        The current operator gate status.

    Returns
    -------
    bool
        True if the protocol should automatically continue, False otherwise.
    """
    if str(phase or "").strip().lower() != "pre":
        return False
    # Ensure all channels have been measured before deciding
    channels = (summary or {}).get("channels") or {}
    if len(channels) < NUM_EEG_CHANNELS:
        return False
    if operator_gate.get("input_type") == "watermelon_phantom" and not (
        (summary or {}).get("schema_version") == "experiment1_impedance_scan_summary.v2"
        and (summary or {}).get("all_channels_evaluable") is True
        and (summary or {}).get("method_status") in {"candidate", "approved"}
        and all(
            isinstance(item, dict)
            and item.get("evaluable") is True
            and isinstance(item.get("measurement_record"), dict)
            and item["measurement_record"].get("schema_version")
            == "experiment1_impedance_measurement.v2"
            for item in channels.values()
        )
    ):
        return False
    # Auto-continue only when the hard preregistration gate is active and ready.
    return bool(operator_gate.get("active")) and bool(operator_gate.get("can_continue"))


def register_board_routes(app, state, bfm, ws_mgr) -> None:
    """
    Register API routes for board control, markers, status, and impedance checks.

    Parameters
    ----------
    app : FastAPI
        The FastAPI application instance.
    state : AppState
        The global application state.
    bfm : BoardManager
        The board manager handling the EEG hardware/emulator.
    ws_mgr : WebSocketManager
        The WebSocket manager for broadcasting updates.
    """
    @app.exception_handler(StreamClaimedError)
    async def _stream_claimed(request, exc):
        # another routine (e.g. the Arm marker/AUX stream cycle) holds the
        # stream; this is a "busy, try again" refusal, never a 500.
        return JSONResponse(status_code=409, content={"reason_code": "stream_claim_held", "error": str(exc)})

    def _diagnostics_capture_refusal() -> Optional[JSONResponse]:
        """the reverse busy-guard. While a
        diagnostics operational-QC capture or calibration measurement owns
        the board, an impedance transaction would refuse that capture's own
        '>' restore and leave the board in timestamp mode -- so impedance
        never starts then."""

        busy = diagnostics_capture_busy_reason(bfm)
        if busy is None:
            return None
        return JSONResponse(
            status_code=409,
            content={
                "error": f"{busy} -- the impedance check cannot start until it finishes."
            },
        )

    def operator_flow() -> ProtocolOperatorFlow:
        """
        Create a ProtocolOperatorFlow instance for the current state.

        Returns
        -------
        ProtocolOperatorFlow
            An initialized operator flow instance for managing gates.

        Notes
        -----
          (round #2) verified this
        is a genuinely live, third `continue_protocol` call site (used
        below by ``handle_impedance_gate_completion``'s pre-flight
        auto-continue, `_should_auto_continue_preflight`) -- not dead code.
        It is intentionally left without an injected canonical
        ``readiness_check`` because it serves a different concern than the
        item-3/"one door, real brake" Continue-admission gap: it is the
        fresh-start pre-flight-gate-to-Run-collection transition for a pair
        that has never yet entered Run collection (pair state ``pre_check``
        at the time this factory's `continue_protocol` runs -- the pair
        state machine only enters `run_collection` later, inside
        `ProtocolConductor._run`), never a resume of a Stopped/Paused
        pair. `ProtocolOperatorFlow._continue_preflight`'s own pair-state
        guard (`eeg/operator_flow.py`) still applies unconditionally here
        regardless of the missing `readiness_check`: it is a fail-closed
        allowlist admitting only `pre_check`, so if this pair is ever
        Stopped/Paused/mid-flight when this factory's `continue_protocol`
        runs, the guard refuses it exactly as the pair-state and
        operator-flow doors do. Whether the pre-run panel's full readiness
        (gates 1-6) should also be enforced server-side at this fresh-start
        admission point -- rather than only client-side, before the
        operator clicks Start -- is a separate gap from the Continue-
        admission scope and is flagged in the PR description as a
        follow-up question for /operator, not decided here.
        """
        return ProtocolOperatorFlow(
            gate_manager=state.operator_gate,
            protocol_conductor=state.protocol_conductor,
            protocol_manager=state.protocols,
        )

    async def handle_impedance_gate_completion(phase: Optional[str], summary: dict) -> tuple[dict, Optional[dict], Optional[dict]]:
        """
        Process the completion of an impedance check to handle protocol gates.

        Parameters
        ----------
        phase : Optional[str]
            The phase of the impedance check ("pre" or "post").
        summary : dict
            The results of the impedance check.

        Returns
        -------
        tuple[dict, Optional[dict], Optional[dict]]
            A tuple containing the updated operator gate status, postflight stop status, and auto-continue status.
        """
        normalized = str(phase or "").strip().lower()
        if normalized not in {"pre", "post"}:
            return state.operator_gate.status(), None, None

        # Record the impedance result with the operator flow
        operator_gate = operator_flow().record_impedance_result(summary, phase=normalized)
        postflight_stop = None
        auto_continue = None
        
        # Check if we can automatically proceed after a successful preflight check
        if _should_auto_continue_preflight(normalized, summary, operator_gate):
            try:
                auto_continue = operator_flow().continue_protocol()
                operator_gate = state.operator_gate.status()
                await ws_mgr.broadcast(
                    json.dumps(
                        {
                            "type": "protocol_status",
                            "protocol": state.protocols.status(),
                            "conductor": state.protocol_conductor.status(),
                            "operator_gate": operator_gate,
                            "auto_continue": True,
                        }
                    )
                )
            except Exception as exc:
                logger.error("Clean preflight auto-continue failed: %s", exc)
                auto_continue = {"status": "error", "error": str(exc)}
                
        active_run = state.protocols.active_run
        # Handle the conclusion of a postflight check to finalize the protocol run
        if normalized == "post" and active_run is not None and active_run.status == "post_impedance_required":
            state.protocols.emit_protocol_stop_marker(bfm, status="complete")
            postflight_stop = state.protocols.stop(board_manager=bfm, status="ended")
            state.operator_gate.clear()
            state.protocol_conductor.mark_postflight_complete(postflight_stop)
            operator_gate = state.operator_gate.status()
            await ws_mgr.broadcast(
                json.dumps(
                    {
                        "type": "protocol_status",
                        "protocol": state.protocols.status(),
                        "conductor": state.protocol_conductor.status(),
                        "operator_gate": operator_gate,
                    }
                )
            )
        return operator_gate, postflight_stop, auto_continue

    def sitting_campaign_id() -> Optional[str]:
        """Id of the paused campaign a ``phase=sitting`` check binds to, else
        None (no campaign paused, or the campaign hook is unavailable)."""

        rearm = getattr(state, "campaign_rearm", None)
        if rearm is None:
            return None
        try:
            return rearm.paused_campaign_id()
        except Exception:  # fail closed: an unreadable campaign state is "not paused"
            logger.exception("Could not read the paused campaign for a sitting check")
            return None

    def is_baseline_phase(phase: Optional[str]) -> bool:
        return str(phase or "").strip().lower() in {"pre", "post"}

    def validate_impedance_baseline_phase(phase: Optional[str]) -> Optional[JSONResponse]:
        """
        Reject unsafe baseline requests before lead-off commands touch hardware.

        Parameters
        ----------
        phase : Optional[str]
            The phase of the impedance check.

        Returns
        -------
        Optional[JSONResponse]
            An error response if invalid, or None if valid.
        """
        if phase is None or str(phase).strip() == "":
            return None
        normalized = str(phase).strip().lower()
        if normalized == SITTING_PHASE:
            # Between-sittings check: only while a campaign is paused.
            if sitting_campaign_id() is None:
                return JSONResponse(
                    status_code=409,
                    content={
                        "reason_code": "sitting_check_requires_paused_campaign",
                        "error": (
                            "A between-sittings contact check is only for a paused "
                            "campaign (technical validation or Main), and no campaign is paused. "
                            "Use Check electrode contact for a setup check."
                        ),
                    },
                )
            return None
        # Verify the phase is a known value
        if normalized not in {"pre", "post"}:
            return JSONResponse(
                status_code=400,
                content={"error": "Impedance baseline phase must be 'pre', 'post' or 'sitting'"},
            )
        # Verify there's an active run for baseline association
        if state.protocols.active_run is None:
            return JSONResponse(
                status_code=400,
                content={"error": "No active protocol run for impedance baseline"},
            )
        return None

    def active_preflight_gate_allows_impedance() -> bool:
        """
        Check if the current protocol gate allows a preflight impedance check.

        Returns
        -------
        bool
            True if allowed, False otherwise.
        """
        active_run = state.protocols.active_run
        if active_run is None:
            return False
        gate = state.operator_gate.status()
        if not gate.get("active"):
            return False
        # Ensure the gate belongs to the currently active run
        if gate.get("run_id") != active_run.run_id:
            return False
        # Ensure the gate phase matches
        return str(gate.get("phase") or "").strip().lower().startswith("preflight")

    def validate_impedance_protocol_gate(phase: Optional[str]) -> Optional[JSONResponse]:
        """
        Validate whether the impedance request aligns with the current operator gate.

        Parameters
        ----------
        phase : Optional[str]
            The requested phase (e.g., "pre").

        Returns
        -------
        Optional[JSONResponse]
            An error response if the gate does not allow it, or None if valid.
        """
        normalized = str(phase or "").strip().lower()
        if normalized != "pre":
            return None
        # Enforce that pre-flight checks must happen within a preflight gate if a protocol is running
        if state.protocols.active_run is not None and not active_preflight_gate_allows_impedance():
            return JSONResponse(
                status_code=409,
                content={"error": "Pre-flight impedance must be run from the active protocol gate."},
            )
        return None

    @app.post("/api/marker")
    async def post_marker(payload: MarkerRequest):
        """
        Inject a custom software marker into the data stream.

        Parameters
        ----------
        payload : MarkerRequest
            The marker payload data.

        Returns
        -------
        dict
            The status of the injection.
        """
        # Pass the marker to the system's marker manager
        result = state.markers.event(
            rate_hz=payload.rate_hz,
            visual_state=payload.visual_state,
            raw_marker=payload.marker,
        )
        return {"status": "ok", **result}

    @app.get("/api/serial/detect")
    async def detect_serial() -> dict:
        """
        Probe the host for a physical OpenBCI USB dongle.

        Used by the sidebar "Real hardware" button to decide whether the EEG
        hardware route is available (enabled) or grayed out. Auto-detection
        iterates the available COM ports looking for an FTDI / OpenBCI dongle,
        and honours an explicit ``SERIAL_PORT`` env override when present. A
        streaming board is also treated as available so a connection already in
        flight never disables the real-hardware route.

        Returns
        -------
        dict
            ``{"available": bool, "serial_port": str | None, "configured": bool}``.
        """
        device = await state.eeg_device.probe_availability()
        port = device.hardware_identifier
        configured = bool(port)
        streaming_hardware = bfm.is_streaming and not bfm.is_emulator
        return {
            "available": configured or streaming_hardware,
            "serial_port": port,
            "configured": configured,
            "streaming_hardware": streaming_hardware,
            "probe_suppressed": device.selected_mode.value == "emulator",
            "device_state": device.to_dict(),
        }

    @app.post("/api/impedance")
    @log_pre_run_refusals("Contact check (impedance)", "POST /api/impedance")
    async def start_impedance(
        phase: Optional[str] = None,
        operator_notes: Optional[str] = None,
        method: Optional[str] = None,
    ):
        """
        Start the safe/manual impedance check.
        
        Progress is sent via WebSocket. Rejects requests if not in a valid phase.

        Parameters
        ----------
        phase: Optional[str], optional
            The protocol phase (e.g., "pre" or "post") if running within a protocol,
            or "sitting" for a between-sittings check while a campaign is paused
            (bound to that campaign; does not void the protocol signature; refused
            with 409 ``sitting_check_requires_paused_campaign`` when none is paused).
        operator_notes: Optional[str], optional
            Any notes provided by the operator.
        method: Optional[str], optional
             impedance method. Omitted = the current (new) method
            ``experiment1.openbci_gui_v6_0_0_beta_1_impedance_compatibility.v1``;
            ``legacy_experiment1.openbci_gui_v6_0_0_beta_1_impedance_compatibility.v1``
            (or ``legacy``) = the legacy method. Unknown -> 422.

        Returns
        -------
        dict
            Status of starting the impedance check.
        """
        method_id, method_error = _resolve_impedance_method(method, phase)
        if method_error is not None:
            return method_error
        if not bfm.is_streaming or bfm.board is None:
            return JSONResponse(status_code=409, content={"error": "Board not streaming"})

        phase_error = validate_impedance_baseline_phase(phase)
        if phase_error is not None:
            return phase_error
        gate_error = validate_impedance_protocol_gate(phase)
        if gate_error is not None:
            return gate_error

        if bfm._impedance_running:
            return JSONResponse(status_code=409, content={"error": "Impedance check already running"})

        diagnostics_refusal = _diagnostics_capture_refusal()
        if diagnostics_refusal is not None:
            return diagnostics_refusal

        # Session 9: refuse before any board command on an already-dead link.
        stream_lost = stream_lost_reason(bfm)
        if stream_lost is not None:
            return JSONResponse(status_code=409, content={"error": stream_lost})

        # Between-sittings check: bound to the campaign paused at request time.
        # It is not a Run-boundary baseline (no record_impedance_baseline).
        record_campaign_id = (
            sitting_campaign_id()
            if str(phase or "").strip().lower() == SITTING_PHASE
            else None
        )

        if bfm.is_emulator:
            bfm._impedance_running = True

            async def run_emulated_impedance():
                try:
                    async def progress_cb(ch: int, result: dict):
                        await ws_mgr.broadcast(
                            json.dumps(
                                {
                                    "type": "impedance_progress",
                                    "channel": ch,
                                    "result": result,
                                    "emulated": True,
                                    "synthetic": True,
                                }
                            )
                        )

                    summary = await bfm.run_simulated_impedance(progress_callback=progress_cb)
                    summary = await asyncio.to_thread(stamp_emulated_method, summary, method_id)
                    _write_contact_record_best_effort(
                        bfm, summary, phase, state, campaign_id=record_campaign_id
                    )
                    baseline = None
                    if is_baseline_phase(phase):
                        baseline = state.protocols.record_impedance_baseline(
                            phase,
                            summary,
                            operator_notes=operator_notes,
                        )
                    operator_gate, postflight_stop, auto_continue = await handle_impedance_gate_completion(phase, summary)
                    await ws_mgr.broadcast(
                        json.dumps(
                            {
                                "type": "impedance_complete",
                                "emulated": True,
                                "synthetic": True,
                                "summary": summary,
                                "baseline": baseline,
                                "operator_gate": operator_gate,
                                "postflight_stop": postflight_stop,
                                "auto_continue": auto_continue,
                            }
                        )
                    )
                except Exception as exc:
                    logger.error("Emulated impedance check failed: %s", exc)
                    await ws_mgr.broadcast(
                        json.dumps({"type": "impedance_complete", "emulated": True, "error": str(exc)})
                    )
                finally:
                    bfm._impedance_running = False

            state.create_background_task(
                run_emulated_impedance(), name="emulated-impedance-all"
            )
            return {
                "status": "started",
                "method_id": method_id,
                "estimated_duration_s": bfm.emulator_impedance_estimated_duration_s(),
                "emulated": True,
                "synthetic": True,
                "stream_paused": True,
                "sd_paused": True,
            }

        bfm._impedance_running = True

        async def progress_cb(ch: int, result: dict):
            await ws_mgr.broadcast(
                json.dumps(
                    {
                        "type": "impedance_progress",
                        "channel": ch,
                        "result": result,
                    }
                )
            )

        async def run_impedance():
            try:
                logger.info("Starting impedance check...")
                summary = await measure_all(
                    bfm,
                    progress_cb,
                    skip_channels=set(getattr(bfm, "railed_channels", set()) or set()),
                    method_id=method_id,
                )
                _write_contact_record_best_effort(
                    bfm, summary, phase, state, campaign_id=record_campaign_id
                )
                baseline = None
                if is_baseline_phase(phase):
                    baseline = state.protocols.record_impedance_baseline(
                        phase,
                        summary,
                        operator_notes=operator_notes,
                    )
                if str(phase or "").strip().lower() == "pre":
                    bfm._impedance_running = False
                operator_gate, postflight_stop, auto_continue = await handle_impedance_gate_completion(phase, summary)
                logger.info("Impedance check complete.")
            except Exception as exc:
                logger.error("Impedance check failed: %s", exc)
                await ws_mgr.broadcast(json.dumps({"type": "impedance_complete", "error": str(exc)}))
                return
            finally:
                bfm._impedance_running = False
            recovery_error = None
            if summary.get("recovery_required"):
                recovery_error = summary.get("recovery_reason") or "Board configuration recovery is required"
            await ws_mgr.broadcast(
                json.dumps(
                    {
                        "type": "impedance_complete",
                        "summary": summary,
                        "error": recovery_error,
                        "baseline": baseline,
                        "operator_gate": operator_gate,
                        "postflight_stop": postflight_stop,
                        "auto_continue": auto_continue,
                    }
                )
            )

        state.create_background_task(run_impedance(), name="hardware-impedance-all")
        railed = {
            int(channel)
            for channel in (getattr(bfm, "railed_channels", set()) or set())
            if 1 <= int(channel) <= NUM_EEG_CHANNELS
        }
        active_channel_count = NUM_EEG_CHANNELS - len(railed)
        return {
            "status": "started",
            "method_id": method_id,
            "estimated_duration_s": estimated_impedance_duration_s(active_channel_count),
        }

    @app.post("/api/impedance/{channel}")
    async def start_impedance_single(
        channel: int,
        phase: Optional[str] = None,
        operator_notes: Optional[str] = None,
        method: Optional[str] = None,
    ):
        """
        Start the safe/manual impedance check for a single channel.

        Parameters
        ----------
        channel: int
            The specific channel number to measure.
        phase: Optional[str], optional
            The protocol phase context, if applicable.
        operator_notes: Optional[str], optional
            Optional notes provided by the operator.
        method: Optional[str], optional
             impedance method; same values as ``POST /api/impedance``.

        Returns
        -------
        dict
            Status of the impedance check.
        """
        method_id, method_error = _resolve_impedance_method(method, phase)
        if method_error is not None:
            return method_error
        if str(phase or "").strip().lower() == SITTING_PHASE:
            return JSONResponse(
                status_code=400,
                content={
                    "error": (
                        "A between-sittings contact check must cover all channels "
                        "(POST /api/impedance?phase=sitting), not one channel."
                    )
                },
            )

        # Ensure that the board is streaming before attempting to measure impedance
        if not bfm.is_streaming or bfm.board is None:
            return JSONResponse(status_code=409, content={"error": "Board not streaming"})

        phase_error = validate_impedance_baseline_phase(phase)
        if phase_error is not None:
            return phase_error
        gate_error = validate_impedance_protocol_gate(phase)
        if gate_error is not None:
            return gate_error

        if bfm._impedance_running:
            return JSONResponse(status_code=409, content={"error": "Impedance check already running"})

        diagnostics_refusal = _diagnostics_capture_refusal()
        if diagnostics_refusal is not None:
            return diagnostics_refusal

        # Session 9: refuse before any board command on an already-dead link.
        stream_lost = stream_lost_reason(bfm)
        if stream_lost is not None:
            return JSONResponse(status_code=409, content={"error": stream_lost})

        if channel < 1 or channel > NUM_EEG_CHANNELS:
            return JSONResponse(status_code=400, content={"error": f"Invalid channel (1-{NUM_EEG_CHANNELS})"})

        if bfm.is_emulator:
            bfm._impedance_running = True

            async def run_emulated_single_impedance():
                try:
                    async def progress_cb(ch: int, result: dict):
                        await ws_mgr.broadcast(
                            json.dumps(
                                {
                                    "type": "impedance_progress",
                                    "channel": ch,
                                    "result": result,
                                    "emulated": True,
                                    "synthetic": True,
                                }
                            )
                        )

                    summary = await bfm.run_simulated_impedance(channel=channel, progress_callback=progress_cb)
                    summary = await asyncio.to_thread(stamp_emulated_method, summary, method_id)
                    baseline = None
                    if phase:
                        baseline = state.protocols.record_impedance_baseline(
                            phase,
                            summary,
                            operator_notes=operator_notes,
                        )
                    await ws_mgr.broadcast(
                        json.dumps(
                            {
                                "type": "impedance_complete",
                                "emulated": True,
                                "synthetic": True,
                                "summary": summary,
                                "baseline": baseline,
                            }
                        )
                    )
                except Exception as exc:
                    logger.error("Emulated single-channel impedance failed: %s", exc)
                    await ws_mgr.broadcast(
                        json.dumps({"type": "impedance_complete", "emulated": True, "error": str(exc)})
                    )
                finally:
                    bfm._impedance_running = False

            state.create_background_task(
                run_emulated_single_impedance(),
                name=f"emulated-impedance-channel-{channel}",
            )
            return {
                "status": "started",
                "method_id": method_id,
                "estimated_duration_s": bfm.emulator_impedance_estimated_duration_s(channel=channel),
                "emulated": True,
                "synthetic": True,
                "stream_paused": True,
                "sd_paused": True,
            }

        bfm._impedance_running = True

        async def run_single_impedance():
            try:
                logger.info("Starting impedance check for CH%d...", channel)
                if channel in set(getattr(bfm, "railed_channels", set()) or set()):
                    res = skipped_railed_result(method_id)
                else:
                    res = await measure_channel(bfm, channel, method_id=method_id)
                summary = {"channels": {f"CH{channel:02d}": res}}
                # stamped like every other scan path --
                # the method id and, for the current method, its parameters.
                summary = await asyncio.to_thread(stamp_emulated_method, summary, method_id)
                baseline = None
                if phase:
                    baseline = state.protocols.record_impedance_baseline(
                        phase,
                        summary,
                        operator_notes=operator_notes,
                    )
                await ws_mgr.broadcast(
                    json.dumps(
                        {
                            "type": "impedance_progress",
                            "channel": channel,
                            "result": res,
                        }
                    )
                )
                logger.info("Impedance check for CH%d complete.", channel)
            except Exception as exc:
                logger.error("Impedance check failed: %s", exc)
                await ws_mgr.broadcast(json.dumps({"type": "impedance_complete", "error": str(exc)}))
                return
            finally:
                bfm._impedance_running = False
            recovery_error = None
            if summary.get("recovery_required"):
                recovery_error = summary.get("recovery_reason") or "Board configuration recovery is required"
            await ws_mgr.broadcast(
                json.dumps(
                    {
                        "type": "impedance_complete",
                        "summary": summary,
                        "baseline": baseline,
                        "error": recovery_error,
                    }
                )
            )

        state.create_background_task(
            run_single_impedance(), name=f"hardware-impedance-channel-{channel}"
        )
        return {
            "status": "started",
            "method_id": method_id,
            "estimated_duration_s": estimated_impedance_duration_s(1),
        }

    @app.get("/api/status")
    async def get_status():
        """
        Get the current streaming and configuration status of the board.

        Returns
        -------
        BoardStatus
            The compiled status model of the board.
        """
        return BoardStatus(
            streaming=bfm.is_streaming,
            serial_port=bfm.serial_port if bfm.is_streaming else None,
            board_id=BOARD_ID,
            sample_rate=bfm.sample_rate,
            sd_sample_rate=bfm.sd_sample_rate,
            num_channels=NUM_EEG_CHANNELS,
            source=bfm.source_mode,
            mains_freq_hz=int(bfm.mains_freq),
            filter_mode=str(bfm.filter_mode),
            filter_profile=OPENBCI_GUI_FILTER_PROFILE,
            env_noise_mode=OPENBCI_GUI_ENV_NOISE_MODE,
            configuration_state=bfm.configuration_status(),
            recovery_required=bool(bfm.recovery_required),
            recovery_reason=bfm.recovery_reason,
            firmware_identity=dict(bfm.firmware_identity),
            hardware_identity=bfm.hardware_identity(),
        )

    @app.get("/api/board/configuration")
    async def board_configuration_status():
        return bfm.configuration_status()

    @app.post("/api/board/registers")
    async def read_board_registers():
        """ADS1299 register readback (Cyton ``?``) via the owning session.

        POST, not GET (session 11 audit): it stops and restarts a running
        stream, so no poll or page load may be able to reach it.

        The firmware answers ``?`` only while not streaming, so a running
        stream is stopped for the query and restarted; the response states
        ``stream_stopped_for_query`` and ``stream_restarted``. A failed or
        unparseable read reports ``lead_off.state == "unknown"``, never off.
        """

        try:
            readback = await bfm.query_register_settings()
        except RuntimeError as exc:
            return JSONResponse(
                status_code=409,
                content={"error": str(exc), "lead_off": bfm.lead_off_status()},
            )
        return {
            "readback": readback,
            "lead_off": bfm.lead_off_status(),
            "recovery_required": bool(bfm.recovery_required),
            # global-register (and, with a known authority, channel)
            # comparison; a global mismatch has already stopped board use.
            "register_check": readback.get("register_check"),
        }

    @app.post("/api/board/configuration/recover")
    async def recover_board_configuration():
        if bfm._impedance_running:
            return JSONResponse(
                status_code=409,
                content={"error": "Wait for the active impedance transaction to finish."},
            )
        result = await bfm.recover_normal_configuration()
        if result.get("status") != "recovered":
            return JSONResponse(status_code=409, content=result)
        return result

    @app.get("/api/emulator/status")
    async def emulator_status():
        """
        Retrieve the current status of the hardware emulator.

        Returns
        -------
        dict
            The emulator status configuration.
        """
        return bfm.emulator_status()

    @app.post("/api/emulator/mains_frequency")
    async def set_emulator_mains_frequency(payload: MainsFrequencyPayload):
        """
        Select the explicit nonformal emulator mains source frequency.

        Notch and Full remain fixed 50/60-removal display modes. This endpoint
        changes the emulator source and its provenance metadata, not scientific
        analysis or hardware acquisition.

        Parameters
        ----------
        payload : MainsFrequencyPayload
            The requested mains frequency.

        Returns
        -------
        dict | JSONResponse
            The updated emulator status, or an error response.
        """
        # Strictly enforce valid mains frequencies
        if int(payload.hz) not in {50, 60}:
            return JSONResponse(status_code=400, content={"error": "Mains frequency must be 50 or 60 Hz"})
        return bfm.set_mains_frequency(int(payload.hz))
