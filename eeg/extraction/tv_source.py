"""the gate every pipeline-test stage on a technical-validation campaign passes first.

Read-only. Order: (1) assess the campaign (partial/ambiguous refused), which also
chooses the campaign when the assessment can name one; (2) read the experimenter's
placement confirmation from disk for that campaign (an unreadable newest entry
refuses); (3) require one bound to the chosen campaign (a confirmation for another
campaign, or bound to none, never applies, also when passed in directly). Nothing is written by any of this, so a
refusal leaves no output behind.
"""

from __future__ import annotations

import inspect
from pathlib import Path

from eeg.analysis import technical_validation_pipeline as tvp
from eeg.analysis.contracts import AnalysisError
from eeg.headset_placement import HeadsetPlacementInvalid, count_for_campaign, load_for_campaign

from .contracts import ExtractionError

_NOT_GIVEN = object()


def _assess(data_root, context_id: str, campaign_id: str | None, slot_count: int | None = None) -> dict:
    kwargs = {}
    parameters = inspect.signature(tvp.assess_technical_validation_campaign).parameters
    if campaign_id is not None and "campaign_id" in parameters:
        kwargs["campaign_id"] = campaign_id
    # The campaign's planned Run count (6-Run campaign: 6); None is the study count (eeg.run_count).
    if slot_count is not None and "slot_count" in parameters:
        kwargs["slot_count"] = slot_count
    return tvp.assess_technical_validation_campaign(data_root, context_id, **kwargs)


def gate_technical_validation_campaign(
    data_root: str | Path,
    context_id: str,
    *,
    campaign_id: str | None = None,
    placement_confirmation=_NOT_GIVEN,
    slot_count: int | None = None,
) -> dict:
    """Return ``{"assessment", "campaign_id", "placement_confirmation"}`` or raise ExtractionError.

    ``slot_count`` is the campaign's planned Run count when the caller knows it (None: the study count)."""

    try:
        assessment = _assess(data_root, context_id, campaign_id, slot_count)
    except tvp.TechnicalValidationCampaignRefused as exc:
        raise ExtractionError("scientific_scope_invalid", str(exc), details=exc.details) from exc
    except AnalysisError as exc:
        raise ExtractionError(exc.code if hasattr(exc, "code") else "unsupported_input_contract", str(exc)) from exc
    chosen = assessment.get("campaign_id") or campaign_id
    confirmation = placement_confirmation
    if confirmation is _NOT_GIVEN or confirmation is None:
        try:
            confirmation = load_for_campaign(data_root, context_id, chosen)
        except HeadsetPlacementInvalid as exc:
            raise ExtractionError("placement_confirmation_unreadable", str(exc)) from exc
    try:
        tvp.require_d84_confirmation(confirmation, campaign_id=chosen)
    except AnalysisError as exc:
        details = getattr(exc, "details", None) or {}
        raise ExtractionError(
            details.get("reason_code") or "placement_confirmation_missing", str(exc), details=details
        ) from exc
    try:
        count = count_for_campaign(data_root, context_id, chosen)
    except HeadsetPlacementInvalid:
        count = None
    return {
        "assessment": assessment,
        "campaign_id": chosen,
        "placement_confirmation": confirmation,
        "confirmation_count": count,
    }
