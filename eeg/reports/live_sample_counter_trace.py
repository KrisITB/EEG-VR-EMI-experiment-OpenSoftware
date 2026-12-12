"""The live sample counter per Run, projected for the report appendix only (pm256).

On the real board BrainFlow's package channel (the board's sample counter) is
summarised per Run by ``eeg.acquisition.live_sample_counter`` into the Run's
``derived/live_sample_counter.v1.json`` (lane L3). This module only reads that
record from disk, from the Run record each accepted input already names
(``run_manifest_ref``), and gives ONE plain line per Run for the appendix,
beside the T-432 wireless-skip line. RECORD ONLY: gaps are reported, nothing is
decided from them; no verdict, no estimate, nothing in the analysis reads it.
A Run whose record is missing or unreadable is shown as not evaluated with the
reason, never as zero. It imports nothing from acquisition (the report reads
saved records only).
"""

from __future__ import annotations

import json
from pathlib import Path

from eeg.contracts.path_authority import PathAuthorityError, authorize_path

#: where lane L3 writes the record, beside the Run record (``run_manifest.json``)
RECORD_RELATIVE = ("derived", "live_sample_counter.v1.json")
RECORD_SCHEMA = "live_sample_counter.v1"
LINE_PREFIX = "Live sample counter"


def _not_evaluated(reason: str) -> dict:
    return {"status": "not_evaluated", "reason": reason}


def read_live_sample_counter(run_dir: Path) -> dict:
    path = Path(run_dir).joinpath(*RECORD_RELATIVE)
    if not path.is_file():
        return _not_evaluated("no live sample counter record for this Run")
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return _not_evaluated("live sample counter record not readable")
    if not isinstance(record, dict) or record.get("schema_version") != RECORD_SCHEMA:
        return _not_evaluated("live sample counter record not readable")
    return record


def live_sample_counter_line(record: dict) -> str:
    if record.get("status") != "evaluated":
        return f"{LINE_PREFIX}: not evaluated ({record.get('reason') or 'no reason recorded'})"
    events = len(record.get("gap_events") or []) + int(record.get("gap_events_not_listed") or 0)
    lost = record.get("lost_rows_estimate_total")
    lost_text = "not estimated" if lost is None else f"about {lost} rows lost"
    return (
        f"{LINE_PREFIX} recorded: {record.get('rows')} rows, step {record.get('expected_stride')}, "
        f"{events} gap events, {lost_text}"
    )


def _record_for(data_root: Path, reference: object) -> dict:
    if not isinstance(reference, str) or not reference:
        return _not_evaluated("no Run record reference")
    try:
        manifest_path = authorize_path(data_root, data_root / reference).resolved_candidate
    except PathAuthorityError:
        return _not_evaluated("Run record not readable")
    return read_live_sample_counter(Path(manifest_path).parent)


def collect_live_sample_counters(authority: dict) -> dict:
    """Per-Run counter lines for ``report_summary.v4.json`` (appendix only)."""

    data_root = Path(authority.get("data_root") or ".")
    accepted = list(((authority.get("dataset") or {}).get("manifest") or {}).get("accepted_inputs") or [])
    runs = []
    for row in accepted:
        record = _record_for(data_root, row.get("run_manifest_ref"))
        evaluated = record.get("status") == "evaluated"
        runs.append({
            "run_id": row.get("run_id"),
            "status": "evaluated" if evaluated else "not_evaluated",
            "gap_event_count": (
                len(record.get("gap_events") or []) + int(record.get("gap_events_not_listed") or 0)
                if evaluated else None
            ),
            "lost_rows_estimate_total": record.get("lost_rows_estimate_total") if evaluated else None,
            "line": live_sample_counter_line(record),
        })
    return {"presentation": "appendix_record_only", "runs": runs}


__all__ = ["collect_live_sample_counters", "live_sample_counter_line", "read_live_sample_counter"]
