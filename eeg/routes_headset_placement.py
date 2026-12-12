"""the experimenter's signed headset-placement confirmation (technical tests only).

``GET/POST /api/headset-placement/confirmation``. The client sends only a name; the
statement, the server time, the confirmation id and the campaign id are generated here.
The contract is in ``docs/API_CONTRACT.md``.
"""

from __future__ import annotations

import asyncio

from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from eeg.analysis.technical_validation_pipeline import PLACEMENT_CONFIRMATION_STATEMENT
from eeg.campaign import CampaignError
from eeg.headset_placement import (
    LIVE_CAMPAIGN_CONTEXT,
    HeadsetPlacementInvalid,
    build_confirmation,
    load_for_campaign,
    save_for_campaign,
)
from eeg.routes_run_page import campaign_purpose, purpose_holder
from eeg.pre_run_readiness import purpose_policy

TECHNICAL_TEST_PURPOSE = "hardware_system_test"
NOT_APPLICABLE_MESSAGE = (
    "A headset placement confirmation applies only to a technical test (hardware system test). "
    "It is never asked for, and cannot be recorded, in a Main or rehearsal context."
)


class PlacementConfirmationPayload(BaseModel):
    # extra="forbid": the client cannot supply the statement, time, ids or campaign.
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=200)


def _held_purpose(state) -> str | None:
    snapshot = purpose_holder(state).snapshot(campaign_purpose(state), purpose_policy(state))
    return snapshot.get("purpose")


def register_headset_placement_routes(app, state) -> None:
    def orchestrator():
        hook = getattr(state, "campaign_rearm", None)
        return hook.orchestrator() if hook is not None else None

    def refuse(status: int, code: str, message: str) -> JSONResponse:
        return JSONResponse(status_code=status, content={"reason_code": code, "error": message})

    @app.get("/api/headset-placement/confirmation")
    async def placement_confirmation_status():
        base = {"statement": PLACEMENT_CONFIRMATION_STATEMENT}
        purpose = _held_purpose(state)
        if purpose != TECHNICAL_TEST_PURPOSE:
            return {**base, "applicable": False, "reason": NOT_APPLICABLE_MESSAGE, "campaign_state": None,
                    "campaign_id": None, "confirmed_for_next_start": None, "last_confirmation": None}
        orch = orchestrator()
        if orch is None:
            return {**base, "applicable": False, "reason": "The campaign controls are not available.",
                    "campaign_state": None, "campaign_id": None, "confirmed_for_next_start": None,
                    "last_confirmation": None}
        info = orch.confirmation_state()
        last = None
        if info.get("campaign_id"):
            try:
                # P7 /: the Campaign page polls this every 10 s, also while a
                # Run records; the glob + parse of every confirmation file runs
                # on a worker thread (pure file read, same answer).
                last = await asyncio.to_thread(
                    load_for_campaign, state.attempt_registry.data_root, LIVE_CAMPAIGN_CONTEXT, info["campaign_id"]
                )
            except HeadsetPlacementInvalid:
                last = None
        return {**base, "applicable": True, "reason": None, **info, "last_confirmation": last}

    @app.post("/api/headset-placement/confirmation")
    async def placement_confirmation_record(payload: PlacementConfirmationPayload):
        if _held_purpose(state) != TECHNICAL_TEST_PURPOSE:
            return refuse(409, "placement_confirmation_not_applicable", NOT_APPLICABLE_MESSAGE)
        orch = orchestrator()
        if orch is None:
            return refuse(409, "campaign_controls_unavailable", "The campaign controls are not available.")
        try:
            campaign_id = orch.confirmation_target()
        except CampaignError as exc:
            return refuse(409, exc.reason_code or "campaign_running", str(exc))
        # Idempotent while an UNUSED confirmation is already pending for the next start of this
        # campaign context (a double-click must not leave a spare that silently covers a later
        # resume): answer with the existing one and write nothing.
        info = orch.confirmation_state()
        if info.get("confirmed_for_next_start"):
            try:
                existing = load_for_campaign(state.attempt_registry.data_root, LIVE_CAMPAIGN_CONTEXT, campaign_id)
            except HeadsetPlacementInvalid:
                existing = None
            if existing is not None:
                return {"recorded": False, "confirmation": existing, **info}
        try:
            record = build_confirmation(payload.name, campaign_id)
            save_for_campaign(state.attempt_registry.data_root, LIVE_CAMPAIGN_CONTEXT, record)
        except HeadsetPlacementInvalid as exc:
            return refuse(422, "placement_confirmation_invalid", str(exc))
        return {"recorded": True, "confirmation": record, **orch.confirmation_state()}
