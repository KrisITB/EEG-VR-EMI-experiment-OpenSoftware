"""Re-arm of a paused campaign: the signed CONTENT a signature carries
(row 3, fix/dead-ends-20261115;).

A re-arm may not change the protocol a campaign started with. It is compared
as the signed content, not as the ``signature_id``: signing again on the same
runtime with identical content is the same protocol. The digest is taken over the
currency view of the signed snapshot (``eeg.protocol_signing._currency_view``), the
same view the signature's own currency check compares, so what currency ignores
(the commit, the methodology digest, the informational setup contact) is ignored
here too.

The frozen signature is found by id in the stored signature history, so a campaign
started before this change (whose frozen identity holds only ``signature_id``)
resumes too. Anything that cannot be read gives ``None``; the caller refuses on it
(fail closed).
"""

from __future__ import annotations

from typing import Any, Mapping, Optional

from eeg.contracts.canonical_json import canonical_json_sha256
from eeg.protocol_signing import _currency_view


def signed_content_digest(content: Any) -> Optional[str]:
    """``sha256:`` digest of the currency view of a signed snapshot's content, or None."""

    if not isinstance(content, Mapping) or not content:
        return None
    try:
        return canonical_json_sha256(_currency_view(content))
    except Exception:  # noqa: BLE001 -- an unreadable content is not "the same content"
        return None


def signature_content_digest(store: Any, signature_id: Any) -> Optional[str]:
    """The signed-content digest of the signature ``signature_id`` in ``store``'s
    history (``store.load()["protocol_signatures"]``), current or not; None when the
    id is empty, the record is missing or its snapshot is unreadable."""

    if not signature_id or store is None:
        return None
    try:
        signatures = (store.load() or {}).get("protocol_signatures") or []
    except Exception:  # noqa: BLE001 -- an unreadable store is never a match
        return None
    for record in reversed(list(signatures)):
        if isinstance(record, Mapping) and record.get("signature_id") == signature_id:
            snapshot = record.get("snapshot")
            content = snapshot.get("content") if isinstance(snapshot, Mapping) else None
            return signed_content_digest(content)
    return None


__all__ = ["signed_content_digest", "signature_content_digest"]
