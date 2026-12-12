"""PM brief pm132 item 4: the Analysis page's routes for a completed technical-validation campaign.

``GET  /api/analysis/tv-campaigns``                        -- the campaigns on disk (read-only).
``POST /api/analysis/tv-campaigns/{campaign_id}/dataset``  -- build its PIPELINE_TEST dataset (body ``{}``).

The build runs in the threadpool (about five minutes on a 4-Run campaign: the extraction is ~74 s per Run)
and broadcasts one ``tv_dataset_progress`` WebSocket event as each step starts and ends, then
``data_library_updated`` (reason ``tv_dataset_completed``). Analyse and Report use the existing
``/api/research-provenance/analyses`` and ``/reports`` routes, unchanged.
"""

from __future__ import annotations

import asyncio
import json
import threading
from typing import Optional

from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict
from starlette.concurrency import run_in_threadpool

from eeg import tv_mode
from eeg.tv_analysis_source import (
    CAMPAIGN_ID_PATTERN,
    SCHEMA_VERSION,
    TvAnalysisRefused,
    build_dataset,
    list_eligible_campaigns,
)


class TvDatasetPayload(BaseModel):
    # extra="forbid": the client chooses nothing; the Run count and configurations come from the campaign.
    model_config = ConfigDict(extra="forbid")


_BUILDING: set[str] = set()
_BUILDING_LOCK = threading.Lock()


def register_tv_analysis_routes(app, state, ws_mgr) -> None:
    def data_root():
        return state.attempt_registry.data_root

    @app.get("/api/analysis/tv-campaigns")
    async def list_tv_analysis_campaigns():
        return {
            "schema_version": SCHEMA_VERSION,
            "campaigns": await run_in_threadpool(list_eligible_campaigns, data_root()),
        }

    @app.post("/api/analysis/tv-campaigns/{campaign_id}/dataset")
    async def build_tv_analysis_dataset(campaign_id: str, payload: Optional[TvDatasetPayload] = None):
        del payload
        # pm224: the TV analysis build needs TV mode (the listing GET stays).
        if not tv_mode.enabled():
            return JSONResponse(status_code=409, content={
                "status": "blocked", "stage": "request", "slot": None, "campaign_id": campaign_id,
                **tv_mode.refusal_body(),
            })
        if not CAMPAIGN_ID_PATTERN.match(campaign_id or ""):
            return JSONResponse(status_code=422, content={
                "status": "blocked", "stage": "request", "slot": None, "campaign_id": None,
                "reason_code": "invalid_campaign_id",
                "message": "The campaign id must be 32 lower-case hexadecimal characters.",
            })
        with _BUILDING_LOCK:
            if campaign_id in _BUILDING:
                return JSONResponse(status_code=409, content={
                    "status": "blocked", "stage": "request", "slot": None, "campaign_id": campaign_id,
                    "reason_code": "dataset_build_in_progress",
                    "message": "A dataset for this campaign is already being built.",
                })
            _BUILDING.add(campaign_id)
        loop = asyncio.get_running_loop()

        def emit(event: dict) -> None:
            message = json.dumps({"type": "tv_dataset_progress", **event})
            asyncio.run_coroutine_threadsafe(ws_mgr.broadcast(message), loop)

        try:
            result = await run_in_threadpool(build_dataset, data_root(), campaign_id, emit)
        except TvAnalysisRefused as exc:
            return JSONResponse(status_code=exc.status_code, content=exc.to_dict())
        finally:
            with _BUILDING_LOCK:
                _BUILDING.discard(campaign_id)
        await ws_mgr.broadcast(json.dumps({
            "type": "data_library_updated", "reason": "tv_dataset_completed",
            "campaign_id": campaign_id, "dataset_id": result["dataset_id"],
        }))
        return result


__all__ = ["register_tv_analysis_routes"]
