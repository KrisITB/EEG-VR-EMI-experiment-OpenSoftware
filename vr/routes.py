"""Quest API route registration for the H1 aliasing project."""

from __future__ import annotations

import asyncio
from typing import Optional

from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel

from eeg.api_models import (
    QuestBrightnessPayload,
    QuestRefreshRatePayload,
)
from eeg.device_state import utc_now_iso
from vr.link_loss_detector import LINK_LOSS_SCHEMA_VERSION, VrLinkLossDetector, vr_off_link_state

# P9 (i): while a Run is being recorded the two headset STATUS polls answer
# 200 {busy: true} instead of 409 (which the access log printed on every
# poll). The headset is not queried then; the page waits this long before
# asking again. A busy answer is never "link ok" / "ready": the verdict
# fields are None (unknown), not False/True.
RUN_BUSY_RETRY_AFTER_S = 30
# The link banner is a safety indicator: its poll asks again sooner (the busy
# answer is one in-memory check and quiet in the access log): with the page's
# 4 s poll plus this 5 s wait, the link is checked again within about 8 s once
# the Run has ended.
RUN_BUSY_LINK_RETRY_AFTER_S = 5
RUN_BUSY_MESSAGE = (
    "Not checked: a Run is being recorded, and the headset is not queried during a Run. "
    "It is checked again after the Run."
)


def _busy_fields(retry_after_s: int = RUN_BUSY_RETRY_AFTER_S) -> dict:
    return {
        "busy": True,
        "retained_acquisition_active": True,
        "formal_acquisition_allowed": False,
        "retry_after_s": retry_after_s,
    }


def busy_adb_status() -> dict:
    """``GET /api/quest/adb_status`` during a Run (same keys the page reads, plus ``busy``)."""
    return {
        **_busy_fields(),
        "status": "busy",
        "authorized": None,
        "adb_available": None,
        "devices": [],
        "message": RUN_BUSY_MESSAGE,
    }


def busy_link_status() -> dict:
    """``GET /api/quest/link_status`` during a Run: the link was NOT checked, so the
    verdict is unknown (``link_lost``/``detected`` None) -- never "connected"."""
    return {
        **_busy_fields(RUN_BUSY_LINK_RETRY_AFTER_S),
        "schema_version": LINK_LOSS_SCHEMA_VERSION,
        "link_lost": None,
        "detected": None,
        "reason": "not_checked_during_run",
        "detail": RUN_BUSY_MESSAGE,
        # Nothing was checked: no check time. ``answered_at`` is when this answer was given.
        "checked_at": None,
        "answered_at": utc_now_iso(),
        "raw": {},
    }


class QuestLinkFaultPayload(BaseModel):
    """51-VR emulator-only fault injection: arm/clear a synthetic link loss.

    ``fault`` is one of ``None`` (clear), ``"get_state_error"`` or
    ``"empty_devices"`` -- see `vr.link_loss_detector` for what each means.
    """

    fault: Optional[str] = None


class QuestPageReportPayload(BaseModel):
    """the VR page's own self-report, POSTed by
    ``static/vr.html``. This is the only channel the server trusts to know a
    WebXR session actually started (vs. a tap merely having been sent), the
    browser-reported refresh rate, and the immersive button's current screen
    position -- see ``vr.quest_control.QuestService.record_page_report``.
    """

    xr_session_state: Optional[str] = None  # "started" | "ended"
    refresh_rate_hz: Optional[float] = None
    button_rect: Optional[dict] = None  # {x, y, width, height, window_width, window_height} CSS px
    # (review) the field this model was missing --
    # without it, pydantic silently dropped the `attempt_nonce` that
    # `static/vr.html` (its POST body key is `attempt_nonce`, see
    # `static/vr.html:299`) already sent, so `record_page_report` always
    # stored `None` on real hardware and the required page-report gate in
    # `vr.quest_control.QuestService.enter_immersive_verified` could never
    # actually tell whether a report belonged to the current attempt.
    attempt_nonce: Optional[str] = None


def register_vr_routes(app, state, bfm) -> None:
    """
    Register API routes for VR headset control and status.

    Parameters
    ----------
    app : FastAPI
        The FastAPI application instance.
    state : AppState
        The global application state.
    bfm : BoardManager
        The board manager for updating emulator state.
    """
    def sync_eeg_vr_emulator_state() -> dict | None:
        """
        Synchronize the VR emulator state with the EEG board manager.

        Returns
        -------
        dict | None
            The updated emulator state if applicable.
        """
        return state.synthetic_display_adapter.sync()

    def retained_operation_denied(operation: str):
        if state.refresh_coordinator.retained_active():
            return JSONResponse(
                status_code=409,
                content={
                    "error": (
                        f"Quest operation '{operation}' is blocked while a Run is "
                        "recording (the refresh rate is held for the recording)"
                    ),
                    "retained_acquisition_active": True,
                    "formal_acquisition_allowed": False,
                },
            )
        return None

    # Event-loop safety: every QuestService call below that talks to the
    # headset is blocking ADB (``subprocess.run`` under the process-wide
    # ``_ADB_LOCK``), so it runs on a worker thread via ``asyncio.to_thread`` --
    # the EEG stream reader shares this loop. The order of checks and calls
    # and every result, is unchanged.

    def operation_denied(operation: str):
        if denied := retained_operation_denied(operation):
            return denied
        try:
            state.vr_device.require_operation(operation)
        except RuntimeError as exc:
            return JSONResponse(
                status_code=409,
                content={"error": str(exc), "device_state": state.vr_device.state.to_dict()},
            )
        return None

    @app.get("/api/quest/adb_status")
    async def adb_status():
        """
        Retrieve the current ADB connection status.

        Returns
        -------
        dict
            The ADB status dictionary.
        """
        # Return the overall ADB connection and authorization status. Offload
        # the blocking adb subprocess to a thread so this poll (the flightdeck
        # hits it repeatedly during a run) never stalls the event loop and
        # freezes the EEG stream / WebSocket broadcasts.
        # P9 (i): during a Run, one in-memory check and a busy answer; no ADB.
        if state.refresh_coordinator.retained_active():
            return busy_adb_status()
        if denied := operation_denied("adb_status"):
            return denied
        if state.vr_device.state.selected_mode.value == "emulator":
            # The active Quest runner is synthetic; this never reaches real ADB.
            return await asyncio.to_thread(state.quest.adb_status)
        await state.vr_device.probe_availability()
        return state.vr_device.last_adb_status or {"status": "no_device", "authorized": False, "devices": []}

    @app.get("/api/quest/link_status")
    async def quest_link_status():
        """
        Detect VR transport-boundary link loss (51-VR).

        Checks both failure shapes -- `adb get-state` raising/erroring, and
        `adb devices -l` returning empty while the daemon is up -- and
        returns one unified verdict for the operator panel's red banner.

        Returns
        -------
        dict
            A serialized `vr.link_loss_detector.LinkLossState`.
        """
        # P9 (i): during a Run, one in-memory check and a busy answer; no ADB.
        if state.refresh_coordinator.retained_active():
            return busy_link_status()
        if denied := operation_denied("link_status"):
            return denied
        # A headset that was never selected has no transport to lose --
        # avoid a false "VR connection lost" alarm before an operator has
        # ever turned VR on.
        if state.vr_device.state.selected_mode.value == "off":
            return vr_off_link_state().to_dict()
        detector = VrLinkLossDetector(state.quest)
        result = await asyncio.to_thread(detector.check)
        return result.to_dict()

    @app.post("/api/quest/emulator/link_fault")
    async def quest_emulator_link_fault(payload: QuestLinkFaultPayload):
        """
        Arm or clear (``fault: null``) a synthetic VR link-loss fault (51-VR).

        Emulator-only test hook: has no effect against a real headset. Lets
        automated tests (and the release-candidate rehearsal) exercise the
        red "VR connection lost" banner without physical hardware.

        Returns
        -------
        dict
            The updated emulator status, including the armed ``link_fault``.
        """
        if denied := operation_denied("inject_link_fault"):
            return denied
        try:
            return state.quest.inject_emulator_link_fault(payload.fault)
        except ValueError as exc:
            return JSONResponse(status_code=400, content={"error": str(exc)})
        except RuntimeError as exc:
            # fix: the emulator must actually be
            # active for a fault to mean anything -- silently accepting one
            # against the real transport would be a false "requested ==
            # armed" signal with no effect on what's actually being checked.
            return JSONResponse(status_code=409, content={"error": str(exc)})

    @app.post("/api/quest/restart_adb")
    async def restart_adb():
        """
        Restart the ADB server.

        Returns
        -------
        dict
            The result of the ADB restart operation.
        """
        # Kill and restart the ADB server
        if denied := operation_denied("restart_adb"):
            return denied
        return await asyncio.to_thread(state.quest.restart_adb_server)

    @app.get("/api/quest/power_status")
    async def quest_power_status():
        """
        Retrieve the headset's power status.

        Returns
        -------
        dict
            The current power status and settings.
        """
        # Fetch power state and screen timeout settings (blocking adb → thread)
        if denied := operation_denied("power_status"):
            return denied
        result = await asyncio.to_thread(state.quest.power_status)
        if result.get("status") == "ok" and state.quest.is_emulator_enabled:
            emulator = sync_eeg_vr_emulator_state()
            if emulator is not None:
                result = {**result, "emulator": emulator}
        return result

    @app.get("/api/quest/brightness")
    async def quest_brightness_status():
        """
        Retrieve the headset's screen brightness.

        Returns
        -------
        dict
            The brightness configuration and percentage.
        """
        # Query the brightness settings from the headset (blocking adb → thread)
        if denied := operation_denied("brightness_status"):
            return denied
        result = await asyncio.to_thread(state.quest.brightness_status)
        # Attach emulator state if the emulator is enabled
        if result.get("status") == "ok" and state.quest.is_emulator_enabled:
            emulator = sync_eeg_vr_emulator_state()
            if emulator is not None:
                result = {**result, "emulator": emulator}
        return result

    @app.post("/api/quest/brightness")
    async def quest_set_brightness(payload: QuestBrightnessPayload):
        """
        Set the headset's screen brightness.

        Parameters
        ----------
        payload : QuestBrightnessPayload
            The requested brightness percentage.

        Returns
        -------
        dict
            The result of the operation.
        """
        # Apply the new brightness setting
        if denied := operation_denied("set_brightness"):
            return denied
        result = await asyncio.to_thread(state.quest.set_brightness, payload.percent)
        # Sync the new brightness with the emulator if active
        emulator = sync_eeg_vr_emulator_state()
        if emulator is not None:
            result = {**result, "emulator": emulator}
        return result

    @app.get("/api/quest/refresh_rate")
    async def quest_refresh_rate_status():
        """
        Retrieve the headset's current display refresh rate.

        Returns
        -------
        dict
            The refresh rate configuration and actual Hz.
        """
        # Fetch the active refresh rate (blocking adb → thread)
        if denied := retained_operation_denied("refresh_rate_status"):
            return denied
        legacy = await asyncio.to_thread(state.quest.refresh_rate_status)
        current = state.refresh_coordinator.current()
        return {
            **legacy,
            "deprecated": True,
            "legacy_field_semantics": {"refresh_rate_hz": "requested_or_configured_rate_not_verified"},
            "refresh_verification": current.to_dict() if current else None,
        }

    @app.post("/api/quest/refresh_rate")
    async def quest_set_refresh_rate(payload: QuestRefreshRatePayload):
        """
        Force the headset to a specific refresh rate.

        Parameters
        ----------
        payload : QuestRefreshRatePayload
            The target refresh rate in Hz.

        Returns
        -------
        dict
            The result of the operation.
        """
        if denied := retained_operation_denied("set_refresh_rate"):
            return denied
        before = state.quest.emulator_status().get("synthetic_active_rate_hz")
        refresh = await state.refresh_coordinator.begin_request(
            run_id=None,
            condition_id="manual_legacy_refresh_control",
            sequence_index=None,
            requested_target_rate_hz=payload.hz,
            same_rate=(before is not None and int(before) == int(payload.hz)),
        )
        # Compatibility wrapper delegates identity to the coordinator, then
        # applies the physical/synthetic command through the existing adapter.
        result = await asyncio.to_thread(state.quest.force_refresh_rate, payload.hz)
        # Sync the change if the emulator is running
        emulator = sync_eeg_vr_emulator_state()
        if emulator is not None:
            result = {**result, "emulator": emulator}
        snapshot = await asyncio.to_thread(state.quest.refresh_evidence_snapshot)
        await state.refresh_coordinator.add_headset_snapshot(refresh.refresh_revision, snapshot)
        if state.quest.is_emulator_enabled:
            verification = await state.refresh_coordinator.synthesize_emulator_evidence(
                refresh.refresh_revision
            )
        else:
            # This compatibility endpoint has no browser request identity, so
            # Real mode remains descriptive/insufficient rather than gaining a
            # hardware-valid pass from ADB alone.
            verification = await state.refresh_coordinator.finalize_verification(
                refresh.refresh_revision
            )
        return {
            **result,
            "refresh_revision": refresh.refresh_revision,
            "refresh_verification": verification.to_dict(),
            "deprecated": True,
        }

    @app.get("/api/quest/refresh-verification")
    async def quest_refresh_verification():
        current = state.refresh_coordinator.current()
        if current is None:
            return {
                "schema_version": "quest_refresh_state.v1",
                "verification_status": "unverified",
                "operator_summary": "Unverified — NONFORMAL / PROVISIONAL",
                "formal_acquisition_allowed": False,
            }
        return current.to_dict()

    @app.get("/api/quest/refresh-verification/{refresh_revision}")
    async def quest_refresh_verification_revision(refresh_revision: int):
        result = state.refresh_coordinator.get(refresh_revision)
        if result is None:
            return JSONResponse(status_code=404, content={"error": "Refresh revision not found"})
        return result.to_dict()

    @app.get("/api/quest/vr_focus_status")
    async def quest_vr_focus_status():
        """
        Retrieve the VR focus state (active app, visibility).

        Returns
        -------
        dict
            The window focus and immersive state.
        """
        # Query which app has focus and if it's immersive
        if denied := operation_denied("vr_focus_status"):
            return denied
        return await asyncio.to_thread(state.quest.vr_focus_status)

    @app.get("/api/quest/vr_telemetry")
    async def quest_vr_telemetry():
        """
        Retrieve the latest VR telemetry data.

        Returns
        -------
        dict
            The most recent telemetry payload from the headset.
        """
        # Provide synthetic telemetry if the emulator is enabled
        if state.quest.is_emulator_enabled:
            return {
                "status": "ok",
                "synthetic": True,
                "source": "quest_headset_emulator",
                "telemetry": state.quest.emulator.telemetry(),
            }
        # Otherwise return the latest real telemetry
        return {
            "status": "ok" if state.latest_vr_telemetry else "idle",
            "telemetry": state.latest_vr_telemetry,
        }

    @app.post("/api/quest/page_report")
    async def quest_page_report(payload: QuestPageReportPayload):
        """
accept the VR page's own self-report of its WebXR
        session state, browser-reported refresh rate, and immersive
        button's screen position. `enter_immersive_verified` and
        `launch_and_enter_immersive` poll this to tell a sent tap apart from
        a confirmed WebXR session.

        Returns
        -------
        dict
            Acknowledgement.
        """
        return state.quest.record_page_report(payload.model_dump())


    # Green only when the marker status is "prepared" (the full read-back
    # passed); a failed Connect leaves an "applying" marker (so Disconnect / the
    # next Connect can restore) but is not green. Both buttons go through
    # eeg.headset_session.change_headset_connection -- the SAME function the
    # side-panel VR switch (and so Pre-run "Connect both devices") uses.

    async def _headset_button(action: str):
        from eeg import headset_session

        body = await headset_session.change_headset_connection(state, action, reason="disconnect")
        if body.get("refused"):
            return JSONResponse(status_code=409, content=body)
        emulator = sync_eeg_vr_emulator_state()
        if emulator is not None:
            body["emulator"] = emulator
        return body

    @app.post("/api/quest/connect")
    async def quest_connect_headset():
        """
        Connect headset: prepare the Quest once over ADB (stay awake
        proximity override, Guardian paused), read every value back.

        Returns
        -------
        dict
            ``connected`` / ``prepared`` (green only when every setting read back),
            ``message`` (plain English; ``headset not prepared: <setting>`` when
            not), ``failed_setting`` and the full ``headset_preparation`` result.
        """
        if denied := operation_denied("connect_headset"):
            return denied
        return await _headset_button("connect")

    @app.post("/api/quest/disconnect")
    async def quest_disconnect_headset():
        """
        Disconnect headset: restore the declared normal settings and read
        them back. ``restored`` False means the headset could NOT be restored; it
        then still counts as connected (the marker is kept for the next Connect).
        """
        # Deliberately NOT gated by the VR-mode check: restoring must always be possible.
        return await _headset_button("disconnect")

    @app.get("/api/quest/headset_state")
    async def quest_headset_state():
        """Cheap marker-only state for the Connect/Disconnect buttons (no ADB traffic)."""
        from eeg.headset_session import headset_marker_state, headset_state_body

        marker = headset_marker_state(state.quest)
        prepared = marker["prepared"]
        return headset_state_body(
            prepared, "headset prepared" if prepared else "headset not connected",
            restorable=marker["restorable"], last_restore=marker["last_restore"])

    @app.post("/api/quest/wake")
    async def quest_wake():
        """
        Send a wake keyevent to the headset.

        Returns
        -------
        dict
            The result of the wake operation.
        """
        # Simulate a power button press to wake the device
        if denied := operation_denied("wake"):
            return denied
        result = await asyncio.to_thread(state.quest.wake)
        if result.get("status") == "ok":
            emulator = sync_eeg_vr_emulator_state()
            if emulator is not None:
                result = {**result, "emulator": emulator}
        return result

    @app.post("/api/quest/sleep")
    async def quest_sleep():
        """
        Send a sleep keyevent to the headset.

        Returns
        -------
        dict
            The result of the sleep operation.
        """
        # Simulate a power button press to put the device to sleep
        if denied := operation_denied("sleep"):
            return denied
        result = await asyncio.to_thread(state.quest.sleep)
        if result.get("status") == "ok":
            emulator = sync_eeg_vr_emulator_state()
            if emulator is not None:
                result = {**result, "emulator": emulator}
        return result

    @app.post("/api/quest/stop_browser")
    async def quest_stop_browser():
        """
        Force-stop the Oculus Browser application.

        Returns
        -------
        dict
            The result of the force-stop operation.
        """
        # Kill the browser process via ADB
        if denied := operation_denied("stop_browser"):
            return denied
        return await asyncio.to_thread(state.quest.stop_browser)

    @app.post("/api/quest/link_streaming/disable")
    async def quest_disable_link_streaming():
        """
        Disable the Quest Link streaming client so the headset stays standalone.

        Returns
        -------
        dict
            The result of disabling the Link streaming package(s).
        """
        if denied := operation_denied("disable_link"):
            return denied
        return await asyncio.to_thread(state.quest.disable_link_streaming)

    @app.post("/api/quest/link_streaming/enable")
    async def quest_enable_link_streaming():
        """
        Re-enable the Quest Link streaming client (restore normal Link).

        Returns
        -------
        dict
            The result of re-enabling the Link streaming package(s).
        """
        if denied := operation_denied("enable_link"):
            return denied
        return await asyncio.to_thread(state.quest.enable_link_streaming)

    @app.get("/api/quest/link_diagnostics")
    async def quest_link_diagnostics():
        """
        Report what is holding the immersive foreground and which streaming/Link
        packages exist, to identify every respawning process.

        Returns
        -------
        dict
            VR focus, running Oculus processes, and candidate/disabled packages.
        """
        if denied := operation_denied("link_diagnostics"):
            return denied
        return await asyncio.to_thread(state.quest.link_diagnostics)

    @app.post("/api/quest/continue_without_tracking")
    async def quest_continue_without_tracking():
        """
        Attempt to tap the 'Continue without tracking' button.

        Returns
        -------
        dict
            The result of the UI interaction.
        """
        # Use UIAutomator or a fallback tap to bypass the tracking dialog
        if denied := operation_denied("continue_without_tracking"):
            return denied
        return await asyncio.to_thread(state.quest.continue_without_tracking, fallback_tap=True)

    @app.post("/api/quest/enter_immersive")
    async def quest_enter_immersive():
        """
        Hands-off, VERIFIED entry into immersive WebXR mode (the flight-deck
        button). this endpoint no longer sends blind
        fixed-fraction taps (the former `QuestService.enter_immersive`,
        deleted before the freeze) --
        it waits for the VR page to report its immersive button's screen
        position, taps THAT position, and only reports success once the
        page itself reports a started WebXR session. `url` is not sent from
        here (this button re-confirms whatever page is already loaded on
        the headset); the sandbox launch and calibration/experiment paths
        pass their own `url` directly into `enter_immersive_verified`.

        Returns
        -------
        dict
            The result of the verified immersive-entry sequence -- see
            `QuestService.enter_immersive_verified` for the "stage" values
            on a non-"ok" result.
        """
        if denied := operation_denied("enter_immersive"):
            return denied
        result = await asyncio.to_thread(state.quest.enter_immersive_verified, None)
        if result.get("status") == "ok":
            emulator = sync_eeg_vr_emulator_state()
            if emulator is not None:
                result = {**result, "emulator": emulator}
        return result

    @app.get("/api/quest/screenshot.png")
    async def quest_screenshot():
        """
        Capture and return a screenshot from the headset.

        Returns
        -------
        Response
            The PNG image data or an error JSON response.
        """
        # Execute screencap via ADB (a ~1-2s blocking subprocess) on a thread so
        # this poll -- the VR Preview hits it every few seconds during a run --
        # never stalls the event loop. Running it inline froze the EEG stream/FFT
        # and delayed the conductor's condition scheduling (huge timing errors).
        if denied := operation_denied("screenshot"):
            return denied
        result = await asyncio.to_thread(state.quest.screenshot_png)
        if result.get("status") != "ok":
            # Return a JSON error if the capture failed
            return JSONResponse(status_code=400, content={k: v for k, v in result.items() if k != "content"})
        # Serve the PNG image directly to the client
        return Response(
            content=result["content"],
            media_type="image/png",
            headers={
                "Cache-Control": "no-store, max-age=0",
                "X-EEG-VR-Source": result.get("source", "quest_adb"),
                "X-EEG-VR-Synthetic": "true" if result.get("synthetic") else "false",
            },
        )
