"""Which marker identity a Run's own record proves.

A card file is bound to its campaign, Run and attempt by the identity
fingerprint in its Run-start and Run-end markers. The fingerprint is rebuilt
here from the Run's OWN record: the campaign id written into the attempt's
record at allocation, the attempt key, and the marker evidence the Run wrote.
Never from "the current campaign". Three derivations stay readable:

* v3 (``experiment1_semantic_identity_attempt_v3``) campaign id + attempt key
  (every new Run; the markers' evidence must carry the same campaign id as
  the record);
* v2 (``..._attempt_v2``) attempt key only (the 24 Runs already recorded)
* v1 (``..._formal_run_v1``) the historical formal-Run-only form.

Nothing here ever turns a v3 Run into a v2 one: any disagreement is a refusal
with a named code.
"""

from __future__ import annotations

from typing import Iterable, Optional

from emulators.semantic_marker_codec import (
    ATTEMPT_IDENTITY_DERIVATION_VERSION,
    CAMPAIGN_ATTEMPT_IDENTITY_DERIVATION_VERSION,
    HISTORICAL_RUN_IDENTITY_DERIVATION_VERSION,
)

SUPPORTED_DERIVATIONS = frozenset({
    HISTORICAL_RUN_IDENTITY_DERIVATION_VERSION,
    ATTEMPT_IDENTITY_DERIVATION_VERSION,
    CAMPAIGN_ATTEMPT_IDENTITY_DERIVATION_VERSION,
})


class IdentityMismatch(Exception):
    def __init__(self, code: str, reason: str) -> None:
        super().__init__(reason)
        self.code = code
        self.reason = reason


def resolve_manifest_identity(
    *,
    run_id: str,
    record_attempt_key: Optional[str],
    record_campaign_id: Optional[str],
    derivations: Iterable[str],
    evidence_attempt_keys: Iterable[Optional[str]],
    evidence_campaign_ids: Iterable[Optional[str]],
    evidence_run_ids: Iterable[Optional[str]],
) -> tuple[str, Optional[str], Optional[str]]:
    """Return ``(derivation, attempt_key, campaign_id)`` the record proves.

    Raises :class:`IdentityMismatch` (``unsupported_identity_derivation`` or
    ``evidence_identity_mismatch``) when the evidence and the record disagree.
    """

    kinds = set(derivations)
    if len(kinds) != 1:
        raise IdentityMismatch(
            "unsupported_identity_derivation", "marker events mix identity derivations"
        )
    derivation = next(iter(kinds))
    if derivation not in SUPPORTED_DERIVATIONS:
        raise IdentityMismatch(
            "unsupported_identity_derivation", f"unsupported derivation {derivation!r}"
        )
    attempt_keys = set(evidence_attempt_keys)
    campaign_ids = set(evidence_campaign_ids)
    run_ids = {str(value or "") for value in evidence_run_ids}
    mismatch = IdentityMismatch(
        "evidence_identity_mismatch",
        "marker events' campaign/attempt_key/run_id disagree with the Run's own record",
    )
    if derivation == CAMPAIGN_ATTEMPT_IDENTITY_DERIVATION_VERSION:
        if (
            not record_attempt_key
            or not record_campaign_id
            or attempt_keys != {record_attempt_key}
            or campaign_ids != {record_campaign_id}
            or run_ids != {str(run_id)}
        ):
            raise mismatch
        return derivation, str(record_attempt_key), str(record_campaign_id)
    if any(value is not None for value in campaign_ids):
        raise mismatch
    if derivation == ATTEMPT_IDENTITY_DERIVATION_VERSION:
        if (
            not record_attempt_key
            or attempt_keys != {record_attempt_key}
            or run_ids != {str(run_id)}
        ):
            raise mismatch
        return derivation, str(record_attempt_key), None
    if any(value is not None for value in attempt_keys) or any(
        value and value != str(run_id) for value in run_ids
    ):
        raise mismatch
    return derivation, None, None


__all__ = ["IdentityMismatch", "SUPPORTED_DERIVATIONS", "resolve_manifest_identity"]
