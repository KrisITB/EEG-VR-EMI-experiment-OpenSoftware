"""Versioned explicit device-selection and lifecycle API."""

from __future__ import annotations

from fastapi.responses import JSONResponse

from eeg.api_models import DeviceModePayload, EEGDeviceActivationPayload


def register_device_routes(app, state) -> None:
    @app.get("/api/devices/state")
    async def device_state():
        return state.device_state_payload()

    async def set_mode(device: str, payload: DeviceModePayload):
        try:
            return await state.request_device_mode(
                device,
                payload.selected_mode,
                selected_by=payload.selected_by,
                request_id=payload.request_id,
                expected_revision=payload.expected_revision,
            )
        except ValueError as exc:
            return JSONResponse(status_code=400, content={"error": str(exc), **state.device_state_payload()})
        except RuntimeError as exc:
            return JSONResponse(status_code=409, content={"error": str(exc), **state.device_state_payload()})

    @app.post("/api/devices/eeg/mode")
    async def set_eeg_mode(payload: DeviceModePayload):
        return await set_mode("eeg", payload)

    @app.post("/api/devices/vr/mode")
    async def set_vr_mode(payload: DeviceModePayload):
        return await set_mode("vr", payload)

    @app.post("/api/devices/eeg/activate")
    async def activate_eeg(payload: EEGDeviceActivationPayload | None = None):
        payload = payload or EEGDeviceActivationPayload()
        try:
            return await state.activate_eeg_device(
                serial_port=payload.serial_port,
                selected_by=payload.selected_by,
                request_id=payload.request_id,
                expected_revision=payload.expected_revision,
            )
        except ValueError as exc:
            return JSONResponse(status_code=400, content={"error": str(exc), **state.device_state_payload()})
        except RuntimeError as exc:
            return JSONResponse(status_code=409, content={"error": str(exc), **state.device_state_payload()})
