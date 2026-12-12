"""WebSocket route registration."""

from __future__ import annotations

import json
import logging
import time

from fastapi import WebSocket, WebSocketDisconnect

from eeg.app_runtime.ws_manager import broadcast_typed
from eeg.filters import OPENBCI_GUI_ENV_NOISE_MODE, OPENBCI_GUI_FILTER_PROFILE
from eeg.static_files import refresh_evidence_client_version_status

logger = logging.getLogger("eeg-vr-emi")


def _log_refresh_evidence_client_version(register: dict):
    """Log the page's refresh-evidence client version; never raise.

    A malformed registration or an unreadable script must not end the socket
    or block page registration, so any error is logged and swallowed.
    """

    try:
        return refresh_evidence_client_version_status(register)
    except Exception:
        logger.exception("refresh-evidence client version check failed; registration continues")
        return None


def register_ws_routes(app, state, bfm, ws_mgr) -> None:
    """
    Register WebSocket routes for the application.

    Parameters
    ----------
    app : FastAPI
        The FastAPI application instance.
    state : AppState
        The global application state.
    bfm : BoardManager
        The board manager handling the EEG hardware/emulator.
    ws_mgr : WebSocketManager
        The WebSocket manager for handling active connections.
    """
    @app.websocket("/ws/eeg")
    async def ws_eeg(ws: WebSocket):
        """
        Handle an incoming WebSocket connection for EEG data and commands.

        Parameters
        ----------
        ws : WebSocket
            The WebSocket connection instance.
        """
        # Accept the incoming connection
        await ws.accept()
        # Add the connection to the manager
        added = await ws_mgr.add(ws)
        if not added:
            # Reject connection if the maximum number of clients is reached
            await ws.close(code=1013, reason="Too many clients")
            return

        logger.info("WS client connected (%d total)", await ws_mgr.count())
        try:
            while True:
                # Receive the next message from the client
                msg = await ws.receive_text()
                try:
                    data = json.loads(msg)
                except json.JSONDecodeError:
                    # Ignore invalid JSON messages
                    continue

                if data.get("type") == "config":
                    # Handle configuration changes requested by the client
                    if "filter_mode" in data:
                        next_filter_mode = str(data["filter_mode"])
                        filter_accepted = next_filter_mode in ("raw", "notch", "hp", "full")
                        if filter_accepted:
                            previous_filter_mode = str(bfm.filter_mode)
                            bfm.filter_mode = next_filter_mode
                            logger.info(
                                "Dashboard filter request accepted: %s -> %s",
                                previous_filter_mode,
                                bfm.filter_mode,
                            )
                        else:
                            logger.warning("Dashboard rejected unknown filter mode: %r", next_filter_mode)
                        await ws.send_text(json.dumps({
                            "type": "eeg_filter_state.v1",
                            "accepted": filter_accepted,
                            "requested_filter_mode": next_filter_mode,
                            "filter_mode": str(bfm.filter_mode),
                            "filter_profile": OPENBCI_GUI_FILTER_PROFILE,
                            "env_noise_mode": OPENBCI_GUI_ENV_NOISE_MODE,
                            "mains_freq_hz": int(getattr(bfm, "mains_freq", 50) or 50),
                        }))
                    if "spectrogram_filter_mode" in data:
                        requested_spectrogram_mode = str(data["spectrogram_filter_mode"])
                        try:
                            spectrogram_mode = state.stream.set_spectrogram_filter_mode(
                                requested_spectrogram_mode
                            )
                            spectrogram_accepted = True
                            logger.info(
                                "Dashboard spectrogram filter request accepted: %s",
                                spectrogram_mode,
                            )
                        except ValueError:
                            spectrogram_accepted = False
                            spectrogram_mode = state.stream.spectrogram_filter_mode
                            logger.warning(
                                "Dashboard rejected unknown spectrogram filter mode: %r",
                                requested_spectrogram_mode,
                            )
                        await ws.send_text(json.dumps({
                            "type": "spectrogram_filter_state.v1",
                            "accepted": spectrogram_accepted,
                            "requested_filter_mode": requested_spectrogram_mode,
                            "filter_mode": spectrogram_mode,
                            "filter_profile": OPENBCI_GUI_FILTER_PROFILE,
                            "env_noise_mode": OPENBCI_GUI_ENV_NOISE_MODE,
                            "mains_freq_hz": int(getattr(bfm, "mains_freq", 50) or 50),
                        }))
                    if "polar_filter_mode" in data:
                        requested_polar_mode = str(data["polar_filter_mode"])
                        try:
                            polar_mode = state.stream.set_polar_filter_mode(
                                requested_polar_mode
                            )
                            polar_accepted = True
                            logger.info(
                                "Dashboard phase-polar filter request accepted: %s",
                                polar_mode,
                            )
                        except ValueError:
                            polar_accepted = False
                            polar_mode = state.stream.polar_filter_mode
                            logger.warning(
                                "Dashboard rejected unknown phase-polar filter mode: %r",
                                requested_polar_mode,
                            )
                        await ws.send_text(json.dumps({
                            "type": "polar_filter_state.v1",
                            "accepted": polar_accepted,
                            "requested_filter_mode": requested_polar_mode,
                            "filter_mode": polar_mode,
                            "filter_profile": OPENBCI_GUI_FILTER_PROFILE,
                            "env_noise_mode": OPENBCI_GUI_ENV_NOISE_MODE,
                            "mains_freq_hz": int(getattr(bfm, "mains_freq", 50) or 50),
                        }))
                    if "phase_target_frequency_hz" in data:
                        requested_phase_frequency = data["phase_target_frequency_hz"]
                        try:
                            phase_frequency = state.stream.set_phase_target_frequency_hz(
                                requested_phase_frequency
                            )
                            phase_frequency_accepted = True
                            logger.info(
                                "Raw phase/cycle diagnostic focus accepted: %s Hz",
                                phase_frequency,
                            )
                        except (TypeError, ValueError):
                            phase_frequency_accepted = False
                            phase_frequency = state.stream.phase_target_frequency_hz
                            logger.warning(
                                "Dashboard rejected unknown phase/cycle frequency: %r",
                                requested_phase_frequency,
                            )
                        await ws.send_text(json.dumps({
                            "type": "phase_focus_state.v1",
                            "accepted": phase_frequency_accepted,
                            "requested_frequency_hz": requested_phase_frequency,
                            "frequency_hz": phase_frequency,
                        }))
                    if "stream_window_ms" in data:
                        previous_window_ms = state.stream.stream_window_ms
                        window_ms = state.stream.set_stream_window_ms(data["stream_window_ms"])
                        if window_ms != previous_window_ms:
                            logger.info("Dashboard stream window set to: %sms", window_ms)
                    if "stream_source" in data:
                        previous_source = state.stream.stream_source
                        source = state.stream.set_stream_source(data["stream_source"])
                        if source != previous_source:
                            logger.info("Dashboard stream source set to: %s", source)
                elif data.get("type") == "phase_diagnostic_latest_request.v1":
                    snapshot = state.stream.latest_phase_diagnostic_snapshot
                    await ws.send_text(json.dumps({
                        "type": "phase_diagnostic_latest_response.v1",
                        "request_id": data.get("request_id"),
                        "snapshot": snapshot,
                    }))
                elif data.get("type") == "register":
                    # Handle client registration (e.g., assigning roles and session IDs)
                    role = str(data.get("role") or "unknown")
                    if role == "vr" and data.get("mode") == "protocol":
                        # Plain, non-fatal: logs a missing/stale cached refresh script.
                        _log_refresh_evidence_client_version(data)
                    browser_registration = (
                        state.refresh_coordinator.register_browser(run_id=data.get("session_id"))
                        if role == "vr"
                        else {}
                    )
                    await ws_mgr.register(
                        ws,
                        role=role,
                        session_id=data.get("session_id"),
                        metadata=data,
                        browser_session_id=browser_registration.get("browser_session_id"),
                        connection_generation=browser_registration.get("connection_generation"),
                    )
                    await ws.send_text(
                        json.dumps(
                            {
                                "type": "device_state.v1",
                                "changed_device": None,
                                "reason": "client_registered",
                                **state.device_state_payload(),
                            }
                        )
                    )
                    if browser_registration:
                        await ws.send_text(json.dumps({
                            "type": "vr_browser_registered.v1",
                            "schema_version": "vr_browser_registered.v1",
                            **browser_registration,
                        }))
                elif data.get("type") in {"quest_refresh_request_result.v1", "quest_refresh_evidence.v1"}:
                    info = await ws_mgr.info(ws)
                    ingestion = await state.refresh_coordinator.ingest_browser_evidence(
                        data,
                        registered_browser_session_id=(info.browser_session_id if info else None),
                    )
                    await ws.send_text(json.dumps({
                        "type": "quest_refresh_evidence_receipt.v1",
                        "refresh_revision": data.get("refresh_revision"),
                        "evidence_sequence": data.get("evidence_sequence"),
                        "accepted": ingestion.accepted,
                        "duplicate": ingestion.duplicate,
                        "incomplete": ingestion.incomplete,
                        "reason": ingestion.reason,
                    }))
                elif data.get("type") == "vr_telemetry":
                    # Handle incoming telemetry data from a VR headset
                    state.latest_vr_telemetry = {
                        **data,
                        "received_at_unix": time.time(),
                    }
                    session_id = data.get("session_id")
                    session = (
                        state.sessions.find_session(session_id=session_id)
                        if session_id
                        else state.sessions.active_session
                    )
                    rate = data.get("activeRate") or data.get("refresh_rate")
                    visual_state = data.get("activeColor") or data.get("visual_state")
                    # Legacy telemetry no longer writes session condition state;
                    # coordinator/condition commands remain authoritative.
                    # Legacy telemetry is diagnostic only. It must never mutate
                    # scientific EEG emulator state or refresh verification.
                    # Re-broadcast telemetry to other clients: enqueue only,
                    # coalesced to the latest, so this VR receive loop never
                    # waits for a dashboard (2.96 s evidence gap).
                    # Not echoed back to headset pages (eeg re-check), and not
                    # at all from a headset socket that was dropped after a send
                    # stall: its dashboards must not look live (eeg E5).
                    if ws_mgr.is_registered(ws):
                        await broadcast_typed(
                            ws_mgr, msg, kind="status", key="vr_telemetry",
                            exclude_roles=("vr",),
                        )
                elif data.get("type") in {"protocol_condition_ack", "protocol_visual_applied.v1"}:
                    # G6 (vr review V4; eeg-review N1): stamp which registered browser
                    # sent EVERY visual ACK received over a socket, so the conductor's
                    # authoritative-browser check also covers an ACK that carries the hide
                    # id without ``ack_semantics``. A page-supplied value is overwritten.
                    # In-process ACKs (emulator, synthetic runtime) never pass here.
                    info = await ws_mgr.info(ws)
                    data = {**data, "received_from_browser_session_id": (info.browser_session_id if info else None)}
                    # Handle protocol condition acknowledgments
                    accepted = await state.protocol_ack_router.record(data)
                    # Log every ACK so a run can distinguish "page never ACKed"
                    # from "page ACKed but run_id/condition_id did not match a
                    # pending wait" (the latter returns accepted=False).
                    logger.info(
                        "protocol visual acknowledgment received: run=%s cond=%s accepted=%s",
                        data.get("run_id") or data.get("session_id"),
                        data.get("condition_id"),
                        accepted,
                    )
                    if accepted:
                        # Broadcast acknowledgment to clients if successfully recorded
                        # Operator display only; not echoed back to headset pages.
                        await ws_mgr.broadcast(
                            json.dumps({"type": "protocol_ack", "ack": data}),
                            exclude_roles=("vr",),
                        )
        except (WebSocketDisconnect, RuntimeError):
            # Ignore expected disconnection exceptions
            pass
        finally:
            # Clean up the connection on disconnect
            info = await ws_mgr.info(ws)
            if info is not None and info.role == "vr":
                await state.refresh_coordinator.browser_disconnected(
                    browser_session_id=info.browser_session_id,
                    run_id=info.session_id,
                )
            await ws_mgr.remove(ws)
            logger.info("WS client disconnected (%d remaining)", await ws_mgr.count())
