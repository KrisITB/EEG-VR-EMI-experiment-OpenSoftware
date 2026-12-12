"""The D-100 sensitivity output's schema id and its own-digest check (T-431).

Pure: it imports only the canonical-JSON digest, so the report process can verify a
saved ``d100_sd_repaired_row_sensitivity.v1.json`` without loading ``eeg.analysis``
(and so scipy). :mod:`eeg.analysis.d100_sensitivity` builds the output and re-exports
these names unchanged.
"""

from __future__ import annotations

from eeg.contracts.canonical_json import canonical_json_sha256

D100_SCHEMA = "experiment1_d100_sd_repaired_row_sensitivity.v1"


def payload_digest(artifact: dict) -> str:
    """The digest of everything in ``artifact`` except its ``digest`` block."""

    return canonical_json_sha256({key: value for key, value in artifact.items() if key != "digest"})


def verify_d100_sensitivity(artifact: object) -> tuple[bool, str | None]:
    """Check a saved artifact's own digest; the report never recomputes it."""

    if not isinstance(artifact, dict) or artifact.get("schema_version") != D100_SCHEMA:
        return False, "saved D-100 sensitivity output is missing or has an unknown schema"
    try:
        expected = payload_digest(artifact)
    except (TypeError, ValueError):
        return False, "saved D-100 sensitivity output is malformed (digest cannot be checked)"
    if (artifact.get("digest") or {}).get("result_sha256") != expected:
        return False, "saved D-100 sensitivity output digest mismatch"
    return True, None


__all__ = ["D100_SCHEMA", "payload_digest", "verify_d100_sensitivity"]
