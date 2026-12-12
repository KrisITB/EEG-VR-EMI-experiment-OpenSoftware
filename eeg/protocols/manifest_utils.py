"""Generic manifest, provenance and JSON-safety helpers used across the
``eeg.protocols`` package.

Move-only split of the former single-file ``eeg/protocols.py`` ((b)). No logic changed. This
module is the true dependency leaf of the package: it uses only the
standard library and is imported by every other submodule that needs
``_now``, ``_json_safe``, timestamp/number coercion, or the manifest/
provenance-block helpers below. It is deliberately the *last* file in the
original single-file module's line order but the *first* (base) module in
this package's import graph -- file order in the original module never
implied an import direction.
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional


def _protocol_intervals_from_manifest(manifest: dict) -> list[dict]:
    """
    Builds a list of analytical intervals by scanning the manifest's event log.

    This correlates `START` and `END` events to define continuous epochs of 
    data presentation, as well as exclusions like stabilization blocks.

    Parameters
    ----------
    manifest : dict
        The run manifest dictionary.

    Returns
    -------
    list[dict]
        Chronologically sorted definitions of intervals for analysis.
    """
    intervals: list[dict] = []
    condition_starts: dict[int, dict] = {}
    refresh_start: Optional[dict] = None

    for event in manifest.get("events") or []:
        event_type = event.get("type")
        ts = _optional_float(event.get("lsl_timestamp"))
        payload = event.get("payload") if isinstance(event.get("payload"), dict) else {}
        
        # Track active stimulus boundaries
        if event_type == "CONDITION_START" and ts is not None:
            sequence_index = _optional_int(payload.get("sequence_index"))
            if sequence_index is not None:
                condition_starts[sequence_index] = event
        elif event_type == "CONDITION_END" and ts is not None:
            sequence_index = _optional_int(payload.get("sequence_index"))
            # Pair this end event with its corresponding start event
            start_event = condition_starts.pop(sequence_index, None) if sequence_index is not None else None
            start_ts = _optional_float((start_event or {}).get("lsl_timestamp"))
            
            if start_event is not None and start_ts is not None:
                start_payload = start_event.get("payload") if isinstance(start_event.get("payload"), dict) else {}
                condition = start_payload.get("condition") if isinstance(start_payload.get("condition"), dict) else {}
                
                # Append a valid epoch to the timeline
                intervals.append(
                    {
                        "interval_type": "stimulus_epoch",
                        "analysis_role": "retain_candidate",
                        "exclude_reason": None,
                        "sequence_index": sequence_index,
                        "condition_id": condition.get("condition_id"),
                        "visual_state": condition.get("visual_state"),
                        "rate_hz": _optional_int(condition.get("rate_hz")),
                        "from_rate_hz": None,
                        "to_rate_hz": None,
                        "start_lsl_timestamp": start_ts,
                        "end_lsl_timestamp": ts,
                        "duration_s": round(max(0.0, ts - start_ts), 6),
                    }
                )
                
        # Track transient stabilization buffers that should be excluded from analysis
        elif event_type == "REFRESH_STABILIZATION_START" and ts is not None:
            refresh_start = event
        elif event_type == "REFRESH_STABILIZATION_END" and ts is not None and refresh_start is not None:
            start_ts = _optional_float(refresh_start.get("lsl_timestamp"))
            start_payload = refresh_start.get("payload") if isinstance(refresh_start.get("payload"), dict) else {}
            if start_ts is not None:
                intervals.append(
                    {
                        "interval_type": "refresh_stabilization",
                        "analysis_role": "exclude",
                        "exclude_reason": "inter_epoch_stabilization_buffer",
                        "sequence_index": None,
                        "condition_id": None,
                        "visual_state": str(start_payload.get("visual_state") or "BLACK").upper(),
                        "rate_hz": None,
                        "from_rate_hz": _optional_int(start_payload.get("from_rate_hz")),
                        "to_rate_hz": _optional_int(start_payload.get("to_rate_hz")),
                        "boundary_index": _optional_int(start_payload.get("boundary_index")),
                        "rate_changed": bool(start_payload.get("rate_changed")),
                        "start_lsl_timestamp": start_ts,
                        "end_lsl_timestamp": ts,
                        "duration_s": round(max(0.0, ts - start_ts), 6),
                    }
                )
            refresh_start = None

    # Guarantee monotonic ordering by timestamp
    return sorted(
        intervals,
        key=lambda item: (
            _optional_float(item.get("start_lsl_timestamp")) or 0.0,
            str(item.get("interval_type") or ""),
        ),
    )


def _parse_datetime(value) -> Optional[datetime]:
    """
    Safely coerces various representations of a timestamp into a UTC datetime.

    Parameters
    ----------
    value : any
        The timestamp string or object to parse.

    Returns
    -------
    datetime or None
        The UTC normalized datetime.
    """
    if not value:
        return None
    if isinstance(value, datetime):
        parsed = value
    else:
        try:
            # Handle standard ISO formats, ensuring trailing Z becomes an offset
            parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        except ValueError:
            return None
            
    # Assign UTC strictly if the payload omitted timezone data entirely
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _sync_manifest_provenance(manifest: dict) -> None:
    """
    Ensures legacy top-level keys are properly synchronized into the provenance block.

    Parameters
    ----------
    manifest : dict
        The run manifest object.
    """
    provenance = manifest.setdefault("provenance", {})
    baselines = provenance.setdefault("impedance_baselines", {"pre": None, "post": None})
    
    # Copy impedance baselines down into provenance
    for phase in ("pre", "post"):
        baseline = manifest.get(f"impedance_baseline_{phase}")
        if baseline is not None:
            baselines[phase] = _json_safe(baseline)

    # Replicate SD transfer status into provenance for easy audit views
    transfer_status = (manifest.get("sd_card") or {}).get("transfer_status")
    if isinstance(transfer_status, dict):
        provenance["sd_transfer_status"] = transfer_status.get("status")
        provenance["sd_transfer_provenance"] = transfer_status.get("provenance")
        provenance["sd_transfer"] = _json_safe(transfer_status)
    else:
        provenance.setdefault("sd_transfer_status", None)
        provenance.setdefault("sd_transfer_provenance", None)
        provenance.setdefault("sd_transfer", None)


def _optional_int(value) -> Optional[int]:
    """
    Type-safe coercion to integer.

    Parameters
    ----------
    value : any
        The value to convert.

    Returns
    -------
    int or None
        The integer if successfully parsed.
    """
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _optional_float(value) -> Optional[float]:
    """
    Type-safe coercion to float.

    Parameters
    ----------
    value : any
        The value to convert.

    Returns
    -------
    float or None
        The float if successfully parsed.
    """
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _normalize_enum_value(value) -> Optional[str]:
    """
    Converts enum types or arbitrary objects safely into strings.

    Parameters
    ----------
    value : any
        The enum or object.

    Returns
    -------
    str or None
        The string name.
    """
    if value is None:
        return None
    name = getattr(value, "name", None)
    if name:
        return str(name)
    return str(value)


def _looks_like_git_hash(value: Optional[str]) -> bool:
    """
    Validates if a string is a standard SHA-1 or SHA-256 hex string.

    Parameters
    ----------
    value : str
        The candidate hash.

    Returns
    -------
    bool
        True if valid.
    """
    if not value:
        return False
    text = str(value).strip()
    return len(text) in {40, 64} and all(char in "0123456789abcdefABCDEF" for char in text)


def _deep_update(target: dict, patch: dict) -> None:
    """
    Recursively applies dictionary updates.

    Parameters
    ----------
    target : dict
        The original dict to modify.
    patch : dict
        The updates to merge in.
    """
    for key, value in patch.items():
        if isinstance(value, dict) and isinstance(target.get(key), dict):
            _deep_update(target[key], value)
        else:
            target[key] = value


def sequence_payload_hash(value) -> str:
    """
    Calculates a deterministic SHA-256 hash for complex dictionary structures.

    Parameters
    ----------
    value : any
        The object to hash.

    Returns
    -------
    str
        The hex digest.
    """
    payload = _json_safe(value)
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _json_safe(value):
    """
    Recursively scrubs objects to ensure they are fully JSON serializable.

    Parameters
    ----------
    value : any
        The object to sanitize.

    Returns
    -------
    any
        The primitive representation.
    """
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, dict):
        return {str(key): _json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [_json_safe(item) for item in value]
    return str(value)


def _format_number(value: float) -> str:
    """
    Formats a float to string, trimming unnecessary trailing zeros.

    Parameters
    ----------
    value : float
        The number.

    Returns
    -------
    str
        The compact string representation.
    """
    number = float(value)
    if number.is_integer():
        return str(int(number))
    return f"{number:.6f}".rstrip("0").rstrip(".")


def _now() -> str:
    """
    Returns the current UTC time as an ISO string.

    Returns
    -------
    str
        ISO timestamp.
    """
    return datetime.now(timezone.utc).isoformat(timespec="seconds")
