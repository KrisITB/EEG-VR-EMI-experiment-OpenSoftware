"""Impedance baseline artifact exports for protocol runs."""

from __future__ import annotations

import csv
import math
from pathlib import Path
from typing import Optional

from eeg.operator_guidance import montage_for_channel


IMPEDANCE_BASELINES_CSV = "impedance_baselines.csv"


def write_impedance_baseline_csv(run_dir: Path, manifest: dict) -> Optional[Path]:
    """
    Write one pre/post impedance comparison CSV for a run manifest.

    This function extracts the pre-flight and post-flight impedance baseline data from
    the provided run manifest, calculates the signal power metrics, and saves the
    consolidated results as a CSV file in the run directory.

    Parameters
    ----------
    run_dir : Path
        The directory path for the current protocol run where the CSV will be saved.
    manifest : dict
        The run manifest containing the impedance baselines and recording provenance.

    Returns
    -------
    Optional[Path]
        The absolute path to the written CSV file if successful and data is present,
        otherwise None.
    """
    run_dir = Path(run_dir)
    
    # Calculate the RMS and power of the EEG signal from the continuous CSV
    # to measure whether signal quality deteriorated over the course of the run.
    signal_power = live_signal_power_by_channel(run_dir, manifest)
    
    # Format the combined baseline data into flat dictionary rows for the CSV.
    rows = impedance_baseline_rows(manifest, signal_power=signal_power)
    if not rows:
        return None

    destination = run_dir / IMPEDANCE_BASELINES_CSV
    fieldnames = [
        "channel",
        "electrode",
        "location",
        "wire",
        "board",
        "pre_recorded_at",
        "post_recorded_at",
        "pre_cutoff_kohm",
        "post_cutoff_kohm",
        "pre_z_kohm",
        "post_z_kohm",
        "delta_kohm",
        "percent_change",
        "pre_status",
        "post_status",
        "pre_warning",
        "post_warning",
        "pre_coupling_gain",
        "post_coupling_gain",
        "pre_signal_rms_uv",
        "post_signal_rms_uv",
        "signal_rms_percent_change",
        "pre_signal_power_uv2",
        "post_signal_power_uv2",
        "signal_power_ratio",
        "signal_power_loss_percent",
    ]
    with destination.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(rows)
    return destination


def impedance_baseline_rows(manifest: dict, *, signal_power: Optional[dict[str, dict]] = None) -> list[dict]:
    """
    Generate a list of flat dictionary rows containing pre/post impedance and signal power metrics.

    Parameters
    ----------
    manifest : dict
        The run manifest dictionary containing impedance baseline data.
    signal_power : Optional[dict[str, dict]], optional
        A dictionary mapping channel names to their corresponding pre/post signal
        power metrics. Defaults to an empty dict if not provided.

    Returns
    -------
    list[dict]
        A list of dictionaries, where each dictionary represents the metrics for one
        specific EEG channel (e.g., 'CH01').
    """
    # Extract the 'pre' and 'post' baseline structures from the manifest.
    pre = _baseline(manifest, "pre")
    post = _baseline(manifest, "post")
    
    pre_channels = ((pre.get("summary") or {}).get("channels") or {}) if pre else {}
    post_channels = ((post.get("summary") or {}).get("channels") or {}) if post else {}
    
    # Collect all unique channels present in either the pre or post baseline.
    channel_labels = sorted(set(pre_channels) | set(post_channels), key=_channel_sort_key)
    
    signal_power = signal_power or {}
    rows = []
    
    for channel in channel_labels:
        # Get standard 10-20 montage information for this specific hardware channel.
        montage = montage_for_channel(channel)
        
        pre_result = pre_channels.get(channel) or {}
        post_result = post_channels.get(channel) or {}
        power = signal_power.get(channel) or {}
        
        pre_z = _float_or_none(pre_result.get("z_kohm"))
        post_z = _float_or_none(post_result.get("z_kohm"))
        
        # Calculate the absolute difference in impedance from start to end of the run.
        delta = post_z - pre_z if pre_z is not None and post_z is not None else None
        
        # Calculate the percentage change, avoiding division by zero.
        percent = (delta / pre_z * 100.0) if delta is not None and pre_z not in (None, 0.0) else None
        
        rows.append(
            {
                "channel": channel,
                "electrode": montage.get("electrode") or channel,
                "location": montage.get("location") or "",
                "wire": montage.get("wire") or "",
                "board": montage.get("board") or "",
                "pre_recorded_at": pre.get("recorded_at") if pre else "",
                "post_recorded_at": post.get("recorded_at") if post else "",
                "pre_cutoff_kohm": _round_or_blank(pre.get("warning_cutoff_kohm") if pre else None),
                "post_cutoff_kohm": _round_or_blank(post.get("warning_cutoff_kohm") if post else None),
                "pre_z_kohm": _round_or_blank(pre_z),
                "post_z_kohm": _round_or_blank(post_z),
                "delta_kohm": _round_or_blank(delta),
                "percent_change": _round_or_blank(percent),
                "pre_status": str(pre_result.get("status") or ""),
                "post_status": str(post_result.get("status") or ""),
                "pre_warning": _warning_for(pre, channel),
                "post_warning": _warning_for(post, channel),
                "pre_coupling_gain": _emulator_coupling_gain(pre_result),
                "post_coupling_gain": _emulator_coupling_gain(post_result),
                "pre_signal_rms_uv": _round_or_blank(power.get("pre_signal_rms_uv")),
                "post_signal_rms_uv": _round_or_blank(power.get("post_signal_rms_uv")),
                "signal_rms_percent_change": _round_or_blank(power.get("signal_rms_percent_change")),
                "pre_signal_power_uv2": _round_or_blank(power.get("pre_signal_power_uv2")),
                "post_signal_power_uv2": _round_or_blank(power.get("post_signal_power_uv2")),
                "signal_power_ratio": _round_or_blank(power.get("signal_power_ratio")),
                "signal_power_loss_percent": _round_or_blank(power.get("signal_power_loss_percent")),
            }
        )
    return rows


def live_signal_power_by_channel(run_dir: Path, manifest: dict, *, window_s: float = 30.0) -> dict[str, dict]:
    """
    Summarize first/last-window EEG RMS and power by channel.

    This parses the continuous EEG recording file associated with the run, extracting
    signal amplitude metrics for the first and last `window_s` seconds of the recording.
    This helps in assessing if signal quality changed (e.g. electrode dried out) during the run.

    Parameters
    ----------
    run_dir : Path
        The directory path for the current protocol run.
    manifest : dict
        The run manifest dictionary.
    window_s : float, optional
        The duration of the analysis window in seconds at the start and end of the recording.
        Default is 30.0 seconds.

    Returns
    -------
    dict[str, dict]
        A mapping of channel names (e.g., 'CH01') to a dictionary containing their
        calculated pre/post RMS and power metrics. Returns an empty dict if the file
        is missing or unreadable.
    """
    path = _continuous_eeg_path(Path(run_dir), manifest)
    if path is None or not path.exists():
        return {}

    try:
        with path.open("r", newline="", encoding="utf-8") as handle:
            reader = csv.DictReader(handle)
            fieldnames = reader.fieldnames or []
            timestamp_field = _timestamp_field(fieldnames)
            if timestamp_field is None:
                return {}
            
            # Read the entire file into memory as a list of (timestamp, row) tuples.
            records = []
            for row in reader:
                ts = _float_or_none(row.get(timestamp_field))
                if ts is None:
                    continue
                records.append((ts, row))
    except OSError:
        return {}

    if not records:
        return {}

    first_ts = records[0][0]
    last_ts = records[-1][0]
    window = max(0.001, float(window_s))
    
    # Define the time boundaries for the 'pre' (start) and 'post' (end) windows.
    pre_end = first_ts + window
    post_start = max(first_ts, last_ts - window)

    channel_fields = _channel_field_map(records[0][1].keys())
    metrics = {}
    
    for channel, field in channel_fields.items():
        # Extract values that fall within the 'pre' window duration.
        pre_values = [
            value
            for ts, row in records
            if first_ts <= ts < pre_end
            for value in [_float_or_none(row.get(field))]
            if value is not None
        ]
        # Extract values that fall within the 'post' window duration.
        post_values = [
            value
            for ts, row in records
            if post_start <= ts <= last_ts
            for value in [_float_or_none(row.get(field))]
            if value is not None
        ]
        
        # Calculate the mean square (power) for both windows.
        pre_power = _mean_square(pre_values)
        post_power = _mean_square(post_values)
        if pre_power is None or post_power is None:
            continue
            
        pre_rms = math.sqrt(pre_power)
        post_rms = math.sqrt(post_power)
        metrics[channel] = {
            "pre_signal_rms_uv": pre_rms,
            "post_signal_rms_uv": post_rms,
            "signal_rms_percent_change": ((post_rms - pre_rms) / pre_rms * 100.0) if pre_rms else None,
            "pre_signal_power_uv2": pre_power,
            "post_signal_power_uv2": post_power,
            "signal_power_ratio": (post_power / pre_power) if pre_power else None,
            "signal_power_loss_percent": ((pre_power - post_power) / pre_power * 100.0) if pre_power else None,
        }
    return metrics


def _baseline(manifest: dict, phase: str) -> dict:
    """
    Extract the baseline dictionary for the specified phase ('pre' or 'post').

    Parameters
    ----------
    manifest : dict
        The run manifest dictionary.
    phase : str
        The phase to retrieve, typically 'pre' or 'post'.

    Returns
    -------
    dict
        The baseline dictionary, or an empty dict if not found.
    """
    direct = manifest.get(f"impedance_baseline_{phase}")
    if isinstance(direct, dict):
        return direct
    provenance = manifest.get("provenance") or {}
    baselines = provenance.get("impedance_baselines") or manifest.get("impedance_baselines") or {}
    value = baselines.get(phase)
    return value if isinstance(value, dict) else {}


def _continuous_eeg_path(run_dir: Path, manifest: dict) -> Optional[Path]:
    """
    Resolve the absolute path to the continuous EEG CSV file.

    Parameters
    ----------
    run_dir : Path
        The base directory of the run.
    manifest : dict
        The run manifest dictionary containing file references.

    Returns
    -------
    Optional[Path]
        The resolved Path to the continuous EEG CSV, or None if unspecified.
    """
    files = manifest.get("files") if isinstance(manifest.get("files"), dict) else {}
    relative = files.get("continuous_eeg") or "continuous_eeg.csv"
    if not relative:
        return None
    path = Path(relative)
    return path if path.is_absolute() else run_dir / path


def _timestamp_field(fieldnames: list[str]) -> Optional[str]:
    """
    Identify the column name corresponding to the LSL or system timestamp.

    Parameters
    ----------
    fieldnames : list of str
        The list of column headers from the CSV file.

    Returns
    -------
    Optional[str]
        The exact case-sensitive column name for the timestamp, or None if not found.
    """
    normalized = {str(name).strip().lower(): name for name in fieldnames}
    for candidate in ("lsl_timestamp", "timestamp", "time", "ts"):
        if candidate in normalized:
            return normalized[candidate]
    return None


def _channel_field_map(fieldnames) -> dict[str, str]:
    """
    Map canonical channel names (e.g., 'CH01') to their CSV column headers.

    Parameters
    ----------
    fieldnames : iterable of str
        The column headers from the CSV file.

    Returns
    -------
    dict[str, str]
        A mapping from standard 'CH01' string to the actual column header.
    """
    mapping = {}
    for field in fieldnames:
        normalized = str(field or "").strip().upper()
        if not normalized.startswith("CH"):
            continue
        # Extract the digits to normalize the channel number format (e.g., CH1 -> CH01).
        digits = "".join(ch for ch in normalized[2:] if ch.isdigit())
        if not digits:
            continue
        mapping[f"CH{int(digits):02d}"] = field
    return mapping


def _mean_square(values: list[float]) -> Optional[float]:
    """
    Calculate the mean square (power) of a list of values.

    Parameters
    ----------
    values : list of float
        The numerical values to process.

    Returns
    -------
    Optional[float]
        The calculated mean square, or None if the list is empty.
    """
    if not values:
        return None
    return sum(value * value for value in values) / len(values)


def _warning_for(baseline: dict, channel: str) -> bool:
    """
    Check if a specific channel has a quality warning in the given baseline.

    Parameters
    ----------
    baseline : dict
        The baseline dictionary for a given phase.
    channel : str
        The channel name to check (e.g., 'CH01').

    Returns
    -------
    bool
        True if the channel has a quality warning, False otherwise.
    """
    if not baseline:
        return False
    warnings = baseline.get("quality_warnings") or []
    return any(str(item.get("channel") or "") == channel for item in warnings if isinstance(item, dict))


def _emulator_coupling_gain(channel_result: dict) -> str:
    """
    Return synthetic coupling gain only for emulator-scoped impedance data.

    Parameters
    ----------
    channel_result : dict
        The impedance results for a specific channel.

    Returns
    -------
    str
        The formatted coupling gain string if applicable, otherwise an empty string.
    """
    if not isinstance(channel_result, dict):
        return ""
    scope = str(channel_result.get("coupling_gain_scope") or channel_result.get("scope") or "")
    model = str(channel_result.get("model") or "")
    is_emulator = (
        channel_result.get("synthetic") is True
        or channel_result.get("emulated") is True
        or scope == "openbci_emulator_only"
        or model.startswith("synthetic_")
    )
    return _round_or_blank(channel_result.get("coupling_gain")) if is_emulator else ""


def _float_or_none(value) -> Optional[float]:
    """
    Attempt to convert a value to a float, returning None on failure.

    Parameters
    ----------
    value : Any
        The value to convert.

    Returns
    -------
    Optional[float]
        The converted float, or None if conversion fails.
    """
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _round_or_blank(value) -> str:
    """
    Format a value to 3 decimal places, stripping trailing zeros, or return an empty string.

    Parameters
    ----------
    value : Any
        The value to format.

    Returns
    -------
    str
        The formatted string representation or an empty string.
    """
    number = _float_or_none(value)
    if number is None:
        return ""
    return f"{number:.3f}".rstrip("0").rstrip(".")


def _channel_sort_key(value: str) -> tuple[int, str]:
    """
    Generate a sort key for channel names to ensure correct numerical ordering.

    Parameters
    ----------
    value : str
        The channel name (e.g., 'CH02', 'CH10').

    Returns
    -------
    tuple of (int, str)
        A tuple containing the extracted integer and the original string.
    """
    digits = "".join(ch for ch in str(value or "") if ch.isdigit())
    return (int(digits or 0), str(value or ""))
