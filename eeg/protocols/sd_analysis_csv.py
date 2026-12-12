"""Builds the marker-aligned SD analysis CSV from a parsed SD recording.

Move-only split of the former single-file ``eeg/protocols.py`` ((b)). No logic changed:
``create_sd_marked_analysis_csv`` and the run-manifest / sync-event /
interval helpers it uses stay together in this one module, since they form
a single alignment pipeline that is not used outside it.
"""

from __future__ import annotations

import csv
import json
from pathlib import Path
from typing import Optional

from eeg.acquisition.openbci_sd import OPENBCI_SD_SAMPLE_RATE_HZ

from .manifest_utils import _optional_float, _optional_int


def create_sd_marked_analysis_csv(run_dir: Path, parsed_file: Path) -> dict:
    """
    Creates an analysis-ready SD CSV with appended marker alignments.

    Parameters
    ----------
    run_dir : Path
        The run directory.
    parsed_file : Path
        The parsed, continuous SD CSV.

    Returns
    -------
    dict
        A dictionary containing the generated path and alignment metadata.
    """
    run_dir = Path(run_dir)
    parsed_path = Path(parsed_file)
    if not parsed_path.exists():
        return {
            "path": None,
            "alignment": {
                "status": "not_available",
                "method": "sd_sync_event_rows",
                "reason": "Parsed SD CSV is missing.",
            },
        }

    # Fetch run context to validate marker claims
    manifest = _load_run_manifest(run_dir)
    run_id = str(manifest.get("run_id") or run_dir.name)
    sync_scan = _sd_sync_events_from_csv(parsed_path, run_id=run_id)
    events = sync_scan["events"]
    
    if not events:
        return {
            "path": None,
            "alignment": {
                "status": "missing_sd_sync_markers",
                "method": "sd_sync_event_rows",
                "reason": "No H1 SD-side sync events were found in the SD recording.",
                "event_column": sync_scan.get("event_column"),
                "run_id": run_id,
                "mismatched_events": sync_scan.get("mismatched_events", 0),
            },
        }

    sd_intervals = _sd_intervals_from_sync_events(events)
    if not sd_intervals:
        return {
            "path": None,
            "alignment": {
                "status": "incomplete_sd_sync_markers",
                "method": "sd_sync_event_rows",
                "reason": "SD-side sync events were present, but no complete start/end stimulus interval could be built.",
                "event_count": len(events),
                "run_id": run_id,
            },
        }

    # Write out a new CSV containing all original columns plus condition mappings
    out_path = parsed_path.with_name("sd_card_eeg_250hz_marked.csv")
    with parsed_path.open(newline="", encoding="utf-8") as src_handle, out_path.open("w", newline="", encoding="utf-8") as out_handle:
        reader = csv.reader(src_handle)
        header = next(reader, [])
        timestamp_index = _csv_column_index(header, ("timestamp_s", "timestamp", "time_s"), default=1 if len(header) > 1 else 0)
        writer = csv.writer(out_handle)
        
        # Append alignment fields to header
        writer.writerow(
            header
            + [
                "analysis_marker",
                "interval_type",
                "analysis_role",
                "exclude_reason",
                "sequence_index",
                "condition_id",
                "visual_state",
                "rate_hz",
                "alignment_method",
            ]
        )
        
        # Classify each row based on the timestamp and the inferred intervals
        for row in reader:
            timestamp_s = _row_value_float(row, timestamp_index)
            interval = _interval_for_sd_time(sd_intervals, timestamp_s) if timestamp_s is not None else None
            if interval is None:
                writer.writerow(row + ["", "", "", "", "", "", "", "", "sd_sync_event_rows"])
                continue
                
            marker = _analysis_marker_label(interval)
            writer.writerow(
                row
                + [
                    marker,
                    interval.get("interval_type") or "",
                    interval.get("analysis_role") or "",
                    interval.get("exclude_reason") or "",
                    interval.get("sequence_index") if interval.get("sequence_index") is not None else "",
                    interval.get("condition_id") or "",
                    interval.get("visual_state") or "",
                    interval.get("rate_hz") if interval.get("rate_hz") is not None else "",
                    "sd_sync_event_rows",
                ]
            )

    alignment = {
        "status": "synced",
        "method": "sd_sync_event_rows",
        "source": parsed_path.name,
        "event_count": len(events),
        "interval_count": len(sd_intervals),
        "stimulus_epoch_count": sum(1 for item in sd_intervals if item.get("interval_type") == "stimulus_epoch"),
        "run_id": run_id,
    }
    return {"path": out_path, "alignment": alignment}


def _load_run_manifest(run_dir: Path) -> dict:
    """
    Loads a run manifest payload from disk safely.

    Parameters
    ----------
    run_dir : Path
        The directory containing the manifest.

    Returns
    -------
    dict
        The parsed manifest, or empty dict if not found or corrupted.
    """
    manifest_path = Path(run_dir) / "run_manifest.json"
    if not manifest_path.exists():
        return {}
    try:
        return json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}


def _sd_sync_events_from_csv(parsed_path: Path, *, run_id: str) -> dict:
    """
    Scans a parsed SD CSV for injected synchronization events.

    Parameters
    ----------
    parsed_path : Path
        The CSV file.
    run_id : str
        The run ID to match against embedded event attributes.

    Returns
    -------
    dict
        A dictionary of the extracted events and metadata.
    """
    events: list[dict] = []
    mismatched_events = 0
    event_column = None
    
    with Path(parsed_path).open(newline="", encoding="utf-8") as handle:
        reader = csv.DictReader(handle)
        fieldnames = reader.fieldnames or []
        normalized = {name.strip().lower(): name for name in fieldnames}
        event_column = (
            normalized.get("sd_sync_events")
            or normalized.get("sd_sync_event")
            or normalized.get("sync_events")
            or normalized.get("sync_event")
        )
        if event_column is None:
            return {"events": [], "event_column": None, "mismatched_events": 0}
            
        timestamp_column = normalized.get("timestamp_s") or normalized.get("timestamp") or normalized.get("time_s")
        
        for row_index, row in enumerate(reader):
            timestamp_s = _optional_float(row.get(timestamp_column)) if timestamp_column else None
            if timestamp_s is None:
                # Approximate time if the explicit timestamp is missing
                timestamp_s = row_index / float(OPENBCI_SD_SAMPLE_RATE_HZ)
                
            # Multiple events could hypothetically cluster on one row
            for raw_event in _split_sd_sync_events(row.get(event_column) or ""):
                event = _parse_sd_sync_event(raw_event)
                if event is None:
                    continue
                event_run = str(event.get("run") or "").strip()
                if event_run and event_run != run_id:
                    mismatched_events += 1
                    continue
                    
                event["timestamp_s"] = float(timestamp_s)
                event["row_index"] = row_index
                events.append(event)
                
    return {"events": events, "event_column": event_column, "mismatched_events": mismatched_events}


def _split_sd_sync_events(value: str) -> list[str]:
    """
    Splits semicolon-separated sync events into a list.

    Parameters
    ----------
    value : str
        The combined string.

    Returns
    -------
    list[str]
        A list of individual events.
    """
    return [item.strip() for item in str(value or "").split(";") if item.strip()]


def _parse_sd_sync_event(raw_event: str) -> Optional[dict]:
    """
    Parses a single key-value style sync event string.

    Parameters
    ----------
    raw_event : str
        The raw marker format, e.g., 'H1SYNCv1|event=START|rate=90'

    Returns
    -------
    dict or None
        The parsed dictionary, or None if invalid.
    """
    parts = [part.strip() for part in str(raw_event or "").split("|") if part.strip()]
    if not parts or parts[0] != "H1SYNCv1":
        return None

    event: dict = {"schema": parts[0], "raw": raw_event}
    for part in parts[1:]:
        key, sep, value = part.partition("=")
        if sep:
            event[key.strip()] = value.strip()
    if not event.get("event"):
        return None
    return event


def _sd_intervals_from_sync_events(events: list[dict]) -> list[dict]:
    """
    Translates discrete marker events into concrete contiguous intervals.

    Parameters
    ----------
    events : list[dict]
        The chronologically sorted event dicts.

    Returns
    -------
    list[dict]
        The sequence of classified time intervals.
    """
    intervals: list[dict] = []
    condition_starts: dict[int, dict] = {}
    refresh_start: Optional[dict] = None
    
    # Process events strictly in chronological and row order
    for event in sorted(events, key=lambda item: (float(item.get("timestamp_s") or 0.0), int(item.get("row_index") or 0))):
        event_type = str(event.get("event") or "")
        timestamp_s = _optional_float(event.get("timestamp_s"))
        if timestamp_s is None:
            continue
            
        if event_type == "CONDITION_START":
            sequence_index = _optional_int(event.get("idx"))
            if sequence_index is not None:
                condition_starts[sequence_index] = event
        elif event_type == "CONDITION_END":
            sequence_index = _optional_int(event.get("idx"))
            start_event = condition_starts.pop(sequence_index, None) if sequence_index is not None else None
            start_s = _optional_float((start_event or {}).get("timestamp_s"))
            if start_event is None or start_s is None:
                continue
                
            rate_hz = _optional_int(start_event.get("rate") or event.get("rate"))
            visual_state = str(start_event.get("state") or event.get("state") or "").upper()
            condition_id = f"{visual_state}_{rate_hz}HZ" if visual_state and rate_hz is not None else ""
            
            intervals.append(
                {
                    "interval_type": "stimulus_epoch",
                    "analysis_role": "retain_candidate",
                    "start_sd_s": start_s,
                    "end_sd_s": max(start_s, timestamp_s),
                    "sequence_index": sequence_index,
                    "condition_id": condition_id,
                    "visual_state": visual_state,
                    "rate_hz": rate_hz,
                }
            )
        elif event_type == "REFRESH_STABILIZATION_START":
            refresh_start = event
        elif event_type == "REFRESH_STABILIZATION_END" and refresh_start is not None:
            start_s = _optional_float(refresh_start.get("timestamp_s"))
            if start_s is None:
                refresh_start = None
                continue
            intervals.append(
                {
                    "interval_type": "refresh_stabilization",
                    "analysis_role": "exclude",
                    "exclude_reason": "inter_epoch_stabilization_buffer",
                    "start_sd_s": start_s,
                    "end_sd_s": max(start_s, timestamp_s),
                    "sequence_index": _optional_int(refresh_start.get("boundary")),
                    "condition_id": "refresh_stabilization",
                    "visual_state": str(refresh_start.get("state") or "BLACK").upper(),
                    "rate_hz": _optional_int(refresh_start.get("to_rate") or refresh_start.get("from_rate")),
                }
            )
            refresh_start = None
            
    return sorted(intervals, key=lambda item: float(item.get("start_sd_s") or 0.0))

def _csv_column_index(header: list[str], names: tuple[str, ...], *, default: int) -> int:
    """
    Locates the column index corresponding to a list of allowed names.

    Parameters
    ----------
    header : list[str]
        The CSV header row.
    names : tuple[str]
        The allowed names.
    default : int
        Fallback index.

    Returns
    -------
    int
        The matching column index or the default.
    """
    normalized = [str(value or "").strip().lower() for value in header]
    for name in names:
        if name in normalized:
            return normalized.index(name)
    return default


def _row_value_float(row: list[str], index: int) -> Optional[float]:
    """
    Safely retrieves a float from a CSV row by index.

    Parameters
    ----------
    row : list[str]
        The current row.
    index : int
        The target column.

    Returns
    -------
    float or None
        The parsed float or None.
    """
    if index < 0 or index >= len(row):
        return None
    try:
        return float(row[index])
    except (TypeError, ValueError):
        return None


def _interval_for_sd_time(intervals: list[dict], timestamp_s: float) -> Optional[dict]:
    """
    Finds the specific epoch interval a timestamp belongs to.

    Parameters
    ----------
    intervals : list[dict]
        The known intervals.
    timestamp_s : float
        The time coordinate to look up.

    Returns
    -------
    dict or None
        The covering interval, giving priority to exclusions if bounds overlap.
    """
    matches = [
        interval
        for interval in intervals
        if float(interval.get("start_sd_s") or 0.0) <= timestamp_s < float(interval.get("end_sd_s") or 0.0)
    ]
    if not matches:
        return None
        
    # Exclusions take precedence over retain_candidate overlaps to err on the side of caution
    excluded = [interval for interval in matches if interval.get("analysis_role") == "exclude"]
    return excluded[0] if excluded else matches[0]


def _analysis_marker_label(interval: dict) -> str:
    """
    Formats an interval into a concise, readable marker string.

    Parameters
    ----------
    interval : dict
        The interval dict.

    Returns
    -------
    str
        The formatted marker label.
    """
    if interval.get("interval_type") == "stimulus_epoch":
        parts = [
            "STIM",
            str(interval.get("sequence_index") if interval.get("sequence_index") is not None else ""),
            str(interval.get("visual_state") or ""),
            f"{interval.get('rate_hz')}HZ" if interval.get("rate_hz") is not None else "",
        ]
        return ":".join(part for part in parts if part)
        
    if interval.get("interval_type") == "refresh_stabilization":
        return "EXCLUDE:REFRESH_STABILIZATION"
        
    return str(interval.get("interval_type") or "")
