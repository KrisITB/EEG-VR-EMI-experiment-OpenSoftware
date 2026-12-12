"""Sandbox WebXR session API route registration."""

from __future__ import annotations

import asyncio
import json
import os
from typing import Optional
from urllib.parse import urlencode

from fastapi import Request
from fastapi.responses import JSONResponse

from eeg.api_models import SandboxCommandPayload, SandboxEndPayload, SandboxConditionPayload, SandboxHeadsetLaunchPayload
from eeg.contracts.scientific_design import REFRESH_RATES_HZ
from vr.quest_control import DEVTOOLS_FIXED_ORIGIN_PORT

SANDBOX_VISUAL_STATES = {"BLACK", "GRAY", "RED", "YELLOW", "WHITE", "NOISE"}
SANDBOX_REFRESH_RATES = set(REFRESH_RATES_HZ)
SANDBOX_COLOR_HEX = {
    "BLACK": "#000000",
    "GRAY": "#808080",
    "RED": "#ff0000",
    "YELLOW": "#ffff00",
    "WHITE": "#ffffff",
}


def build_sandbox_headset_url(
    base_url: str,
    *,
    session_id: str,
    visual_state: str,
    rate_hz: int,
    duration_s: int,
) -> str:
    """
    Construct the full URL for launching the VR sandbox client.

    Parameters
    ----------
    base_url : str
        The base URL for the VR application.
    session_id : str
        The active session ID.
    visual_state : str
        The initial visual color state.
    rate_hz : int
        The display refresh rate in Hz.
    duration_s : int
        The expected duration in seconds.

    Returns
    -------
    str
        The formatted launch URL with query parameters.
    """
    # Build query parameters encoding the initial sandbox condition
    query = urlencode(
        {
            "mode": "sandbox",
            "session": session_id,
            "rate": int(rate_hz),
            "colors": visual_state.strip().upper(),
            "dur": int(duration_s),
        }
    )
    return f"{base_url.rstrip('/')}/vr.html?{query}"


def resolve_wireless_launch_base_url(request: Request) -> str:
    """Return the live operator origin unless an explicit override is configured.

    The host can receive a new DHCP address while Uvicorn remains bound to all
    interfaces. Deriving this value from each launch request prevents the Quest
    browser from receiving an IP address cached when the server first started.
    """
    override = os.getenv("VR_LAUNCH_BASE_URL", "").strip()
    return (override or str(request.base_url)).rstrip("/")


def normalize_sandbox_condition(visual_state: str, rate_hz: int) -> tuple[str, int]:
    """
    Validate and normalize the requested sandbox condition.

    Parameters
    ----------
    visual_state : str
        The requested visual state/color.
    rate_hz : int
        The requested refresh rate.

    Returns
    -------
    tuple[str, int]
        The normalized visual state and refresh rate.

    Raises
    ------
    ValueError
        If the visual state or refresh rate is not supported.
    """
    # Normalize and validate the visual state
    normalized_state = visual_state.strip().upper()
    if normalized_state not in SANDBOX_VISUAL_STATES:
        raise ValueError(f"Unsupported sandbox visual state '{visual_state}'.")

    # Normalize and validate the refresh rate
    normalized_rate = int(rate_hz)
    if normalized_rate not in SANDBOX_REFRESH_RATES:
        raise ValueError(f"Unsupported Quest refresh rate '{rate_hz}'.")

    return normalized_state, normalized_rate


def sandbox_visual_state_from_color(value: Optional[str]) -> Optional[str]:
    """
    Convert a hex color string into a known sandbox visual state.

    Parameters
    ----------
    value : Optional[str]
        The color string (either state name or hex code).

    Returns
    -------
    Optional[str]
        The matched visual state name, or None if not found.
    """
    if value is None:
        return None
    normalized = value.strip().upper()
    if normalized in SANDBOX_VISUAL_STATES:
        return normalized
    # Map common hex codes to their named counterparts
    return {
        "#000000": "BLACK",
        "#808080": "GRAY",
        "#FF0000": "RED",
        "#FFFF00": "YELLOW",
        "#FFFFFF": "WHITE",
    }.get(normalized)


def sandbox_rate_command(session_id: str, rate_hz: int) -> dict:
    """
    Construct a VR command payload for setting the refresh rate.

    Parameters
    ----------
    session_id : str
        The session ID.
    rate_hz : int
        The target refresh rate.

    Returns
    -------
    dict
        The command dictionary.
    """
    return {
        "type": "vr_cmd",
        "session_id": session_id,
        "action": "set_rate",
        "rate_hz": int(rate_hz),
    }


def sandbox_visual_command(session_id: str, visual_state: str) -> dict:
    """
    Construct a VR command payload for setting the visual state.

    Parameters
    ----------
    session_id : str
        The session ID.
    visual_state : str
        The target visual state.

    Returns
    -------
    dict
        The command dictionary.
    """
    # Noise requires a different action than solid colors
    if visual_state == "NOISE":
        return {
            "type": "vr_cmd",
            "session_id": session_id,
            "action": "start_noise",
            "visual_state": "NOISE",
        }
    return {
        "type": "vr_cmd",
        "session_id": session_id,
        "action": "set_color",
        "visual_state": visual_state,
        "color": SANDBOX_COLOR_HEX[visual_state],
    }


def sandbox_immersive_state(state, headset_connected: Optional[bool] = None) -> dict:
    """Immersive state as last self-reported by the headset page (never inferred from adb).

    When a sandbox session is running but its headset page is not connected
    (reload / disconnect), the last report is stale: report "unknown".
    """
    report = None
    try:
        report = state.quest.get_page_report()
    except Exception:  # noqa: BLE001 - status read must never break the panel
        report = None
    reported = (report or {}).get("xr_session_state")
    mapped = {"started": "active", "ended": "inactive"}.get(reported, "unknown")
    if headset_connected is False:
        mapped = "unknown"
    return {"state": mapped, "reported": reported}


def sandbox_end_blocked_reason(state) -> Optional[str]:
    """Plain reason the sandbox controls must stay inert, or None when allowed.

    The sandbox controls only ever act on the sandbox session; they refuse
    while a protocol run, Main collection or Pre-run campaign is active
    (paused included:, a paused campaign keeps its signed protocol).
    """
    if getattr(getattr(state, "protocols", None), "active_run", None) is not None:
        return "A protocol run is active; the sandbox controls are inert until it finishes."
    conductor = getattr(state, "protocol_conductor", None)
    if conductor is not None and conductor.is_running():
        return "A protocol run is active; the sandbox controls are inert until it finishes."
    purpose_fn = getattr(state, "campaign_active_purpose", None)
    purpose = purpose_fn() if callable(purpose_fn) else None
    if purpose == "main":
        return "A Main collection is active; the sandbox controls are inert."
    if purpose:
        return "A Preparation campaign is active; the sandbox controls are inert."
    return None


def register_sandbox_routes(app, state, bfm, ws_mgr) -> None:
    """
    Register Sandbox WebXR session API routes.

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
    @app.get("/api/sandbox/session")
    async def sandbox_session_status():
        """
        Retrieve the active sandbox session status.

        Returns
        -------
        dict
            The session details if active, else None.
        """
        active = state.sessions.active_session
        connected = (
            (await ws_mgr.session_client_count(active.session_id, role="vr")) > 0 if active else None
        )
        return {
            "active_session": active.to_dict() if active else None,
            "immersive": sandbox_immersive_state(state, connected),
            "end_blocked_reason": sandbox_end_blocked_reason(state),
        }

    def _no_headset_action(session_id: str, action: str) -> dict:
        """Page-level WebSocket command: no device (adb) operation of any kind."""
        return {"type": "vr_cmd", "session_id": session_id, "action": action}

    @app.post("/api/sandbox/exit_immersive")
    async def sandbox_exit_immersive(payload: SandboxEndPayload):
        """Ask the headset page to leave WebXR (XRSession.end); page and session stay."""
        blocked = sandbox_end_blocked_reason(state)
        if blocked:
            return JSONResponse(status_code=409, content={"error": blocked})
        session = state.sessions.find_session()
        if session is None:
            return {"status": "no_active_session", "message": "No sandbox session is running."}
        if payload.session_id and payload.session_id != session.session_id:
            return JSONResponse(status_code=409, content={"error": "That is not the running sandbox session."})
        sent = await ws_mgr.send_session(
            session.session_id, json.dumps(_no_headset_action(session.session_id, "exit_immersive")), role="vr"
        )
        return {
            "status": "sent" if sent else "no_vr_client",
            "message": None if sent else "The headset page is not connected, so there is nothing to exit.",
            "commands_sent": sent,
            "session": session.to_dict(),
        }

    @app.post("/api/sandbox/end")
    async def sandbox_end(payload: SandboxEndPayload):
        """End the SANDBOX SESSION: leave WebXR, stop sandbox rendering, record stop + marker."""
        blocked = sandbox_end_blocked_reason(state)
        if blocked:
            return JSONResponse(status_code=409, content={"error": blocked})
        session = state.sessions.find_session()
        if session is None:
            return {"status": "no_active_session", "message": "No sandbox session is running.", "session": None}
        if payload.session_id and payload.session_id != session.session_id:
            return JSONResponse(status_code=409, content={"error": "That is not the running sandbox session."})
        commands_sent = 0
        for action in ("exit_immersive", "stop"):
            commands_sent += await ws_mgr.send_session(
                session.session_id, json.dumps(_no_headset_action(session.session_id, action)), role="vr"
            )
        stopped = state.sessions.stop(status="ENDED")
        if stopped is None:
            # A concurrent end already stopped it: no duplicate marker.
            return {"status": "no_active_session", "message": "No sandbox session is running.", "session": None}
        markers = state.markers.stop_session(stopped, "ENDED")
        await ws_mgr.broadcast(json.dumps({"type": "sandbox_session", "session": stopped.to_dict()}))
        return {
            "status": "ended",
            "commands_sent": commands_sent,
            "markers": markers,
            "session": stopped.to_dict(),
        }

    async def apply_sandbox_condition(session, visual_state: str, rate_hz: int) -> dict:
        """
        Apply a combined sandbox condition (visual and rate) to the session.

        Parameters
        ----------
        session : Session
            The active sandbox session.
        visual_state : str
            The visual state to apply.
        rate_hz : int
            The refresh rate to apply.

        Returns
        -------
        dict
            A status dictionary containing the sent commands and markers.
        """
        markers: list[str] = []
        commands_sent = 0
        # Update the hardware emulator states
        quest_emulator_status = state.quest.update_emulator_condition(visual_state=visual_state, rate_hz=rate_hz)
        emulator_status = state.synthetic_display_adapter.sync()

        # Dispatch rate command and record marker
        rate_command = sandbox_rate_command(session.session_id, rate_hz)
        commands_sent += await ws_mgr.send_session(session.session_id, json.dumps(rate_command), role="vr")
        markers.extend(state.markers.sandbox_command(session, action="set_rate", rate_hz=rate_hz))

        # Dispatch visual command and record marker
        visual_command = sandbox_visual_command(session.session_id, visual_state)
        if visual_state == "NOISE":
            markers.extend(state.markers.sandbox_command(session, action="start_noise"))
        else:
            markers.extend(
                state.markers.sandbox_command(
                    session,
                    action="set_color",
                    color=SANDBOX_COLOR_HEX[visual_state],
                )
            )

        commands_sent += await ws_mgr.send_session(session.session_id, json.dumps(visual_command), role="vr")
        # Broadcast the updated session to dashboards
        await ws_mgr.broadcast(json.dumps({"type": "sandbox_session", "session": session.to_dict()}))
        return {
            "markers": markers,
            "commands_sent": commands_sent,
            "session": session.to_dict(),
            "emulator": emulator_status,
            "quest_emulator": quest_emulator_status,
        }

    @app.post("/api/sandbox/command")
    async def sandbox_command(payload: SandboxCommandPayload):
        """
        Send a specific VR command to an active sandbox session.

        Parameters
        ----------
        payload : SandboxCommandPayload
            The payload specifying the session and the command action.

        Returns
        -------
        dict
            The command status, including updated session and emulator states.
        """
        if state.vr_device.state.active_source.value == "none":
            return JSONResponse(
                status_code=409,
                content={"error": "Select VR Emulator or an available VR Real source before sending sandbox commands."},
            )
        session = state.sessions.find_session(session_id=payload.session_id)
        if session is None:
            return {"error": "No active sandbox session"}

        # Construct and send the VR command payload
        command = {
            "type": "vr_cmd",
            "session_id": session.session_id,
            "action": payload.action,
            "color": payload.color,
            "rate_hz": payload.rate_hz,
        }
        await ws_mgr.send_session(session.session_id, json.dumps(command), role="vr")
        # Record the command marker in the telemetry timeline
        markers = state.markers.sandbox_command(
            session,
            action=payload.action,
            rate_hz=payload.rate_hz,
            color=payload.color,
        )
        quest_emulator_status = None
        emulator_status = None
        # Handle the specific actions and update emulators
        if payload.action == "set_rate" and payload.rate_hz is not None:
            quest_emulator_status = state.quest.update_emulator_condition(rate_hz=payload.rate_hz)
            emulator_status = state.synthetic_display_adapter.sync()
        elif payload.action == "set_color":
            visual_state = sandbox_visual_state_from_color(payload.color)
            if visual_state:
                quest_emulator_status = state.quest.update_emulator_condition(visual_state=visual_state)
                emulator_status = state.synthetic_display_adapter.sync()
        elif payload.action == "start_noise":
            quest_emulator_status = state.quest.update_emulator_condition(visual_state="NOISE")
            emulator_status = state.synthetic_display_adapter.sync()
        elif payload.action == "stop_noise":
            quest_emulator_status = state.quest.update_emulator_condition(visual_state="BLACK")
            emulator_status = state.synthetic_display_adapter.sync()
        # Broadcast the new session state to all clients
        await ws_mgr.broadcast(json.dumps({"type": "sandbox_session", "session": session.to_dict()}))
        if emulator_status is None:
            emulator_status = bfm.emulator_status() if bfm.is_emulator else None
        return {
            "status": "sent",
            "markers": markers,
            "session": session.to_dict(),
            "emulator": emulator_status,
            "quest_emulator": quest_emulator_status,
        }

    @app.post("/api/sandbox/condition")
    async def sandbox_condition(payload: SandboxConditionPayload):
        """
        Request a combination of visual state and refresh rate.

        Parameters
        ----------
        payload : SandboxConditionPayload
            The condition requested (color and rate).

        Returns
        -------
        dict | JSONResponse
            The result of applying the sandbox condition, or an error response.
        """
        if state.vr_device.state.active_source.value == "none":
            return JSONResponse(
                status_code=409,
                content={"error": "Select VR Emulator or an available VR Real source before applying a condition."},
            )
        try:
            # Validate and parse the condition
            visual_state, rate_hz = normalize_sandbox_condition(payload.color, payload.rate_hz)
        except ValueError as exc:
            return JSONResponse(status_code=400, content={"error": str(exc)})

        # Ensure an active session exists
        session = state.sessions.find_session(session_id=payload.session_id)
        if session is None:
            return {"error": "No active sandbox session. Launch the VR client once first."}

        # Dispatch the combined commands
        result = await apply_sandbox_condition(session, visual_state, rate_hz)
        return {
            "status": "sent" if result["commands_sent"] else "no_vr_client",
            "visual_state": visual_state,
            "rate_hz": rate_hz,
            **result,
        }

    @app.post("/api/sandbox/headset_launch")
    async def sandbox_headset_launch(payload: SandboxHeadsetLaunchPayload, request: Request):
        """
        Launch the sandbox environment on the VR headset.

        Parameters
        ----------
        payload : SandboxHeadsetLaunchPayload
            Configuration for the headset launch, including connection mode.
        request : Request
            The incoming FastAPI request.

        Returns
        -------
        dict | JSONResponse
            The result of the launch operation and ADB automation steps.
        """
        if state.vr_device.state.active_source.value == "none":
            return JSONResponse(
                status_code=409,
                content={"error": "Select VR Emulator or an available VR Real source before launching the headset."},
            )
        try:
            # Validate the desired visual state and refresh rate
            visual_state, rate_hz = normalize_sandbox_condition(payload.color, payload.rate_hz)
        except ValueError as exc:
            return JSONResponse(status_code=400, content={"error": str(exc)})

        duration_s = max(1, int(payload.duration_s))
        connection_mode = payload.connection_mode.strip().lower()
        if connection_mode not in {"usb", "network"}:
            return JSONResponse(
                status_code=400,
                content={"error": f"Unsupported connection mode '{payload.connection_mode}'."},
            )

        # Create or fetch an active session for the launch
        session = state.sessions.find_session()
        session_started = False
        markers: list[str] = []

        if session is None:
            try:
                session = state.sessions.start()
            except (RuntimeError, ValueError) as exc:
                return JSONResponse(status_code=400, content={"error": str(exc)})
            session_started = True
            markers.extend(state.markers.start_session(session))

        adb_disconnect_result = None
        adb_reverse_result = None
        # Setup the connection base URL for the headset. (human
        # researcher) the headset ALWAYS
        # opens the app at the fixed origin http://127.0.0.1:8000
        # (`vr.quest_control.DEVTOOLS_FIXED_ORIGIN_PORT`) -- the Oculus
        # Browser's WebXR permission is per-origin INCLUDING the port, so a
        # base_url that varied with wherever the app actually listens would
        # silently hit an unapproved origin. `reverse_port` tunnels the
        # fixed headset-side port to the app's real host port.
        if connection_mode == "usb":
            host_port = int(os.getenv("EEG_PORT") or request.url.port or DEVTOOLS_FIXED_ORIGIN_PORT)
            adb_disconnect_result = await asyncio.to_thread(state.quest.disconnect_wireless)
            adb_reverse_result = await asyncio.to_thread(
                state.quest.reverse_port, DEVTOOLS_FIXED_ORIGIN_PORT, host_port=host_port
            )
            if adb_reverse_result.get("status") != "ok":
                return JSONResponse(
                    status_code=400,
                    content={
                        "error": adb_reverse_result.get("message", "USB reverse setup failed."),
                        "connection_mode": connection_mode,
                        "adb_disconnect": adb_disconnect_result,
                        "adb_reverse": adb_reverse_result,
                        "session": session.to_dict(),
                    },
                )
            base_url = f"http://127.0.0.1:{DEVTOOLS_FIXED_ORIGIN_PORT}"
        else:
            base_url = resolve_wireless_launch_base_url(request)

        launch_url = build_sandbox_headset_url(
            base_url,
            session_id=session.session_id,
            visual_state=visual_state,
            rate_hz=rate_hz,
            duration_s=duration_s,
        )

        # Apply various ADB configurations and automations. Event-loop safety
        # each is blocking ADB, so it runs on a worker thread like the
        # reverse/launch/immersive calls in this route already do.
        continue_without_tracking_result = (
            await asyncio.to_thread(state.quest.continue_without_tracking, fallback_tap=True)
            if payload.continue_without_tracking else None
        )
        if continue_without_tracking_result and continue_without_tracking_result.get("status") in {"ok", "fallback_tapped"}:
            await asyncio.sleep(2.0)
        # Exit Quest Link (PC VR streaming) first. When the headset is USB-linked
        # to a PC running Meta Quest Link it hands the immersive view to
        # com.oculus.xrstreamingclient, and the standalone Browser can never
        # surface. Force-stopping it drops the headset back to Home so the
        # Browser launch below can take the VR foreground.
        link_stop_result = (
            await asyncio.to_thread(state.quest.stop_link_streaming) if payload.exit_link else None
        )
        if link_stop_result and link_stop_result.get("status") == "ok":
            await asyncio.sleep(1.0)
        # Hardware session 5, gap (c), REVISED by correction: manual
        # passes m1/m3/m4 (`data/hardware_session_5/manual_m{1,3,4}.log`)
        # proved that force-stopping the browser makes the very next
        # `am start` swallow the intent and show the New Tab page instead of
        # navigating -- so this outer force-stop is DROPPED for the
        # immersive path, not just made redundant; `enter_immersive_
        # verified` never force-stops the browser anywhere in its own
        # sequence either (see its docstring, step 5b). The non-immersive
        # path (`payload.enter_immersive is False`, which calls `launch_url`
        # directly and never reaches that internal sequence) keeps this
        # call unchanged.
        browser_stop_result = (
            await asyncio.to_thread(state.quest.stop_browser)
            if (payload.restart_browser and not payload.enter_immersive)
            else None
        )
        if browser_stop_result and browser_stop_result.get("status") == "ok":
            await asyncio.sleep(0.8)

        immersive_result = None
        if payload.enter_immersive:
            # the verified core's own `open_page`
            # (DevTools, nonce-embedded) must be what actually opens the
            # page -- a separate blind `launch_url` here, followed by
            # `relaunch=False`, left the core waiting for a nonce'd tab
            # that was never created (the blind launch carries no nonce),
            # so this path always ended `stale_page`. `relaunch=True` here
            # drops that separate pre-launch entirely; the core launches
            # `launch_url` itself. Run off the event loop thread: the
            # verified core blocks on bounded `time.sleep` polls.
            immersive_result = await asyncio.to_thread(
                state.quest.enter_immersive_verified,
                launch_url,
                relaunch=True,
                # Hardware session 5, gap (a): floor raised from 8s to 30s --
                # this bound also has to cover gap (c) point 3's own bounded
                # `am start` re-issue (up to 3 issues total, ~8s apart by
                # default) for a browser that turns out to be cold or
                # tab-less, and any transport error during that window is
                # retried within the same bound (`enter_immersive_
                # verified`'s nonce-wait loop), never treated as an
                # immediate failure.
                nonce_wait_timeout_s=max(30.0, max(0, min(int(payload.immersive_delay_ms), 10000)) / 1000),
            )
            failed_before_open = immersive_result.get("stage") in {
                "device_not_found", "reverse_port_failed", "devtools_forward_failed", "browser_launch_failed",
            }
            launch_result = (
                {"status": "error", "message": immersive_result.get("message")}
                if failed_before_open
                else {"status": "ok"}
            )
        else:
            # No immersive entry requested: just fire the intent to launch
            # the URL in the browser (the old, direct path).
            launch_result = await asyncio.to_thread(state.quest.launch_url, launch_url)

        # Verify the standalone Browser actually reached the VR foreground. If the
        # headset slipped back into Quest Link streaming, force it out once more
        # and re-launch. This keeps the flow fully standalone -- no host-side
        # Quest Link / OculusDash needed, USB is only the ADB control + tunnel.
        vr_focus_result = None
        link_recovery_result = None
        if payload.exit_link and launch_result.get("status") == "ok":
            vr_focus_result = await asyncio.to_thread(state.quest.vr_focus_status)
            if vr_focus_result.get("link_streaming_active"):
                # A plain force-stop loses to the headset watchdog (it respawns the
                # client while a Link host is present), so escalate to disabling the
                # package. This keeps the headset standalone with the Meta Quest
                # Link app still running on the PC; reversible via the enable route.
                link_recovery_result = await asyncio.to_thread(state.quest.disable_link_streaming)
                await asyncio.sleep(1.5)
                if payload.enter_immersive:
                    # same fix as above -- the
                    # verified core's own `open_page` must do the (re)launch
                    # so the nonce it waits for actually exists.
                    immersive_result = await asyncio.to_thread(
                        state.quest.enter_immersive_verified,
                        launch_url,
                        relaunch=True,
                        # Hardware session 5, gap (a): same 30s floor as above.
                        nonce_wait_timeout_s=max(30.0, max(0.5, min(int(payload.immersive_delay_ms), 10000) / 1000)),
                    )
                    failed_before_open = immersive_result.get("stage") in {
                        "device_not_found", "reverse_port_failed", "devtools_forward_failed", "browser_launch_failed",
                    }
                    launch_result = (
                        {"status": "error", "message": immersive_result.get("message")}
                        if failed_before_open
                        else {"status": "ok"}
                    )
                else:
                    launch_result = await asyncio.to_thread(state.quest.launch_url, launch_url)
                vr_focus_result = await asyncio.to_thread(state.quest.vr_focus_status)

        # Update the backend and emulator with the state
        condition_result = await apply_sandbox_condition(session, visual_state, rate_hz)
        markers.extend(condition_result["markers"])

        return {
            "status": "launched" if launch_result.get("status") == "ok" else "error",
            "session_started": session_started,
            "session": session.to_dict(),
            "launch_url": launch_url,
            "base_url": base_url,
            "connection_mode": connection_mode,
            "visual_state": visual_state,
            "rate_hz": rate_hz,
            "duration_s": duration_s,
            "adb_disconnect": adb_disconnect_result,
            "adb_reverse": adb_reverse_result,
            "continue_without_tracking": continue_without_tracking_result,
            "link_stop": link_stop_result,
            "link_recovery": link_recovery_result,
            "vr_focus": vr_focus_result,
            "browser_stop": browser_stop_result,
            "adb": launch_result,
            "immersive": immersive_result,
            "commands_sent": condition_result["commands_sent"],
            "markers": markers,
            "emulator": condition_result["emulator"],
            "quest_emulator": condition_result["quest_emulator"],
        }
