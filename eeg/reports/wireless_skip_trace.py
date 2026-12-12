"""Wireless packet skips per Run, projected for the report appendix only (T-432).

The live stream's lost radio packets are recorded after the Run, by pairing the
live rows with the SD card (``eeg.acquisition.wireless_skip_counter``; this module reads it only
through ``eeg.contracts.wireless_discontinuities``, the report's render-only boundary), in the
Run's ``derived/wireless_discontinuities.v1.json``. This module only reads that
record, from the Run record each accepted input already names
(``run_manifest_ref``), and gives ONE plain line per Run for the appendix, beside
the D-98 placement table. It is record only: no verdict, no estimate, nothing in
the analysis reads it. A Run whose record is missing or unreadable is shown as
not evaluated, with the reason, never as zero.
"""

from __future__ import annotations

from pathlib import Path

from eeg.contracts.path_authority import PathAuthorityError, authorize_path
from eeg.contracts.wireless_discontinuities import (
    not_evaluated as _not_evaluated,
    read_wireless_discontinuities,
    wireless_skip_line,
)


def _record_for(data_root: Path, reference: object) -> dict:
    if not isinstance(reference, str) or not reference:
        return _not_evaluated("no Run record reference")
    try:
        manifest_path = authorize_path(data_root, data_root / reference).resolved_candidate
    except PathAuthorityError:
        return _not_evaluated("Run record not readable")
    return read_wireless_discontinuities(Path(manifest_path).parent)


def collect_wireless_packet_skips(authority: dict) -> dict:
    """Per-Run skip lines for ``report_summary.v4.json`` (appendix only)."""

    data_root = Path(authority.get("data_root") or ".")
    accepted = list(((authority.get("dataset") or {}).get("manifest") or {}).get("accepted_inputs") or [])
    runs = []
    for row in accepted:
        record = _record_for(data_root, row.get("run_manifest_ref"))
        evaluated = record.get("status") == "evaluated"
        runs.append({
            "run_id": row.get("run_id"),
            "status": "evaluated" if evaluated else "not_evaluated",
            "event_count": record.get("event_count") if evaluated else None,
            "lost_row_count": record.get("lost_row_count") if evaluated else None,
            "line": wireless_skip_line(record),
        })
    return {"presentation": "appendix_record_only", "runs": runs}


__all__ = ["collect_wireless_packet_skips"]
