"""the one rule for matching a Run's frozen context against the context asked.

The real start path stamps ``campaign_id`` on a non-Main attempt's purpose snapshot but never
``context_id``, so those Runs are recorded under the ``unassigned`` fallback folder
(``eeg.research_provenance._purpose_root``). A snapshot WITHOUT ``context_id`` is therefore
accepted only when all of these hold (fail-closed)

1. the context asked for is the fallback (``unassigned``; an empty string is accepted only together
   with a folder literally named ``unassigned``);
2. the snapshot's ``campaign_id`` equals the campaign id passed in, which is required;
3. the Run's folder is the ``unassigned`` fallback.

A snapshot that carries a ``context_id`` (even an empty one) must equal the context asked.
"""

from __future__ import annotations

FALLBACK_CONTEXT = "unassigned"
MATCH_EXACT = "exact"
MATCH_ABSENT_BY_CAMPAIGN = "absent_context_matched_by_campaign_id"


def _normalise(context: str | None) -> str | None:
    if context is None:
        return None
    text = str(context).strip()
    return FALLBACK_CONTEXT if text in {"", FALLBACK_CONTEXT} else text


def frozen_context_match(
    manifest: dict, *, context_id: str | None, campaign_id: str | None, folder: str | None
) -> str | None:
    """Return ``"exact"``, ``"absent_context_matched_by_campaign_id"`` or ``None`` (refuse)."""

    snapshot = (manifest.get("operational_metadata") or {}).get("purpose_snapshot") or {}
    if snapshot.get("context_id") is not None:
        return MATCH_EXACT if snapshot["context_id"] == context_id else None
    if _normalise(context_id) != FALLBACK_CONTEXT or folder != FALLBACK_CONTEXT:
        return None
    if not campaign_id or snapshot.get("campaign_id") != campaign_id:
        return None
    return MATCH_ABSENT_BY_CAMPAIGN
