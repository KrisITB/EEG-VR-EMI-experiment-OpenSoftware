"""EEG Flightdeck diagnostic snapshot download action."""

from __future__ import annotations

import json
from datetime import datetime, timezone

from fastapi import Request
from fastapi.responses import JSONResponse

from eeg.flightdeck_snapshot import (
    build_flightdeck_snapshot,
    capture_process_git_provenance,
    snapshot_filename,
)


MAX_RENDERER_STATE_BYTES = 8 * 1024 * 1024


def register_flightdeck_snapshot_routes(app, state, *, git_provenance=None) -> None:
    process_git_provenance = dict(
        capture_process_git_provenance() if git_provenance is None else git_provenance
    )

    @app.post("/api/diagnostics/eeg-flightdeck-snapshot", include_in_schema=False)
    async def export_eeg_flightdeck_snapshot(request: Request):
        raw = await request.body()
        if len(raw) > MAX_RENDERER_STATE_BYTES:
            return JSONResponse(status_code=413, content={"error": "renderer diagnostic state too large"})
        try:
            renderer_state = json.loads(raw or b"{}")
        except (TypeError, ValueError, json.JSONDecodeError):
            return JSONResponse(status_code=400, content={"error": "invalid renderer diagnostic JSON"})
        if not isinstance(renderer_state, dict):
            return JSONResponse(status_code=400, content={"error": "renderer diagnostic state must be an object"})

        created_at = datetime.now(timezone.utc)
        snapshot = build_flightdeck_snapshot(
            renderer_state,
            phase_snapshot=state.stream.latest_phase_diagnostic_snapshot,
            device_state=state.device_state_payload(),
            hardware_identity=state.bfm.hardware_identity(),
            created_at=created_at,
            git_provenance=process_git_provenance,
        )
        filename = snapshot_filename(created_at)
        return JSONResponse(
            content=snapshot,
            headers={
                "Content-Disposition": f'attachment; filename="{filename}"',
                "Cache-Control": "no-store",
                "X-Content-Type-Options": "nosniff",
            },
        )
