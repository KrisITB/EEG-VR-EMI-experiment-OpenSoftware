"""Raw OpenBCI SD card text/HEX file parsing.

Move-only split of the former single-file ``eeg/protocols.py`` ((b)). No logic changed:
``parse_sd_text_to_csv`` and its hex/row-decoding helpers stay together in
this one module, since they form a single parsing pipeline.
"""

from __future__ import annotations

import csv
import re
from pathlib import Path
from typing import Optional

from eeg.acquisition.openbci_sd import (
    OPENBCI_ADS1299_GAIN,
    OPENBCI_ADS1299_SCALE_UV,
    OPENBCI_ADS1299_VREF_V,
    OPENBCI_SD_SAMPLE_RATE_HZ,
    OPENBCI_V312_STREAM_BOUNDARY_LABELS,
    parse_openbci_cyton_daisy_sd,
)

from .definitions import NUM_EEG_CHANNELS


def parse_sd_text_to_csv(src_file: Path, dest_csv: Path) -> Path:
    """
    Parses a raw OpenBCI SD card text/HEX file into a normalized CSV.

    This function unpacks the proprietary 24-bit/16-bit HEX formats used by 
    the Cyton board's firmware and writes them out as standard floats. It also 
    handles standard comma-separated text dumps if the board is configured differently.

    Parameters
    ----------
    src_file : Path
        The path to the raw SD file.
    dest_csv : Path
        The output path for the standardized CSV.

    Returns
    -------
    Path
        The path to the generated CSV file.
    """
    src = Path(src_file)
    dest = Path(dest_csv)
    dest.parent.mkdir(parents=True, exist_ok=True)

    header: Optional[list[str]] = None
    rows: list[list[str]] = []
    openbci_hex_channel_count = 0
    openbci_hex_aux_count = 0
    openbci_hex_row_index = 0
    
    # The exact production Cyton+Daisy shape is delegated to the canonical
    # physical parser so attachment and Phase 4B share one decoder.
    physical_rows = None
    first_data_line = None
    # A v3.1.2 stream-boundary stamp ("%START AT"/"%STOP AT" + one eight-HEX
    # millis line) commonly opens a real card file; its value line is not a
    # data row and must not hide the physical format from this sniff, or the
    # file falls to the lenient compatibility decoder below, which would turn a
    # close-cut terminal partial into a data row.
    skip_stamp_value = False
    with src.open("r", encoding="utf-8", errors="strict", newline="") as handle:
        for raw_line in handle:
            candidate = raw_line.strip().strip("\x00")
            if skip_stamp_value:
                skip_stamp_value = False
                continue
            if candidate in OPENBCI_V312_STREAM_BOUNDARY_LABELS:
                skip_stamp_value = True
                continue
            if candidate and not candidate.startswith("%"):
                first_data_line = candidate
                break
    if first_data_line is not None and len(first_data_line.split(",")) == 20:
        physical_rows = parse_openbci_cyton_daisy_sd(src)
        header = (
            ["sample_index", "timestamp_s"]
            + [f"CH{i}" for i in range(1, 17)]
            + [f"AUX{i}" for i in range(1, 4)]
        )
        rows = [
            [
                str(row.frame_index),
                f"{row.frame_index / OPENBCI_SD_SAMPLE_RATE_HZ:.6f}",
                *[f"{value:.6f}" for value in row.channel_values_uv],
                *[str(value) for value in row.raw_aux_words],
            ]
            for row in physical_rows
        ]

    # Process compatibility formats only when the exact physical parser did
    # not claim the file.
    for raw_line in ([] if physical_rows is not None else src.read_text(encoding="utf-8", errors="replace").splitlines()):
        line = raw_line.strip()
        if not line:
            continue
            
        # Parse standard OpenBCI header metadata blocks
        if line.startswith("%"):
            if line.lower().startswith("%columns"):
                _, _, columns = line.partition("=")
                header = [item.strip() for item in columns.split(",") if item.strip()]
            continue
            
        parts = [item.strip() for item in line.split(",")]
        
        # Check if the line matches the OpenBCI HEX format and decode it
        hex_row = _openbci_hex_sd_row_with_counts(parts, openbci_hex_row_index)
        if hex_row is not None:
            openbci_hex_row_index += 1
            openbci_hex_channel_count = max(openbci_hex_channel_count, int(hex_row["channel_count"]))
            openbci_hex_aux_count = max(openbci_hex_aux_count, int(hex_row["aux_count"]))
            rows.append(hex_row["row"])
            continue

        # Preserve an explicit header from plain-text OpenBCI/emulator exports.
        # Without this check, the header itself becomes the first data row and a
        # synthetic timestamp/channel layout is incorrectly imposed on the file.
        normalized_parts = [item.strip().lower() for item in parts]
        if (
            header is None
            and not rows
            and normalized_parts
            and normalized_parts[0] in {"sample_index", "sample", "row_index"}
            and any(
                item in {"package_counter", "packet_counter", "timestamp_s"}
                for item in normalized_parts[1:3]
            )
            and any(
                item.startswith("ch_") or re.fullmatch(r"ch\d+", item)
                for item in normalized_parts
            )
        ):
            header = parts
            continue
            
        # Fallback for plain-text CSV formats
        if any(item for item in parts):
            rows.append(parts)

    # Synthesize a standard header if the file didn't declare one
    if header is None:
        if openbci_hex_channel_count:
            header = (
                ["sample_index", "timestamp_s"]
                + [f"CH{i}" for i in range(1, openbci_hex_channel_count + 1)]
                + [f"AUX{i}" for i in range(1, openbci_hex_aux_count + 1)]
            )
        else:
            max_cols = max((len(row) for row in rows), default=0)
            if max_cols >= NUM_EEG_CHANNELS + 2:
                header = ["sample_index", "timestamp_s"] + [f"CH{i}" for i in range(1, max_cols - 1)]
            else:
                header = [f"col{i}" for i in range(1, max_cols + 1)]

    # Write out the processed data block
    with dest.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(header)
        writer.writerows(rows)
        
    return dest


def _inspect_sd_rows(path: Path) -> dict:
    """
    Calculates essential metadata directly from a raw SD file without full parsing.

    Parameters
    ----------
    path : Path
        The raw SD file.

    Returns
    -------
    dict
        Extracted properties like sample rate, duration, and row count.
    """
    sample_rate_hz: Optional[float] = None
    row_count = 0
    first_timestamp: Optional[float] = None
    last_timestamp: Optional[float] = None
    hex_row_count = 0
    sample_index_column: Optional[int] = None

    with Path(path).open("r", encoding="utf-8", errors="replace", newline="") as handle:
        for raw_line in handle:
            line = raw_line.strip()
            if not line:
                continue
                
            # Intercept metadata headers for the sample rate
            if line.startswith("%"):
                if "sample rate" in line.lower():
                    sample_rate_hz = _parse_sample_rate(line)
                continue

            parts = [item.strip() for item in line.split(",")]
            if not parts:
                continue
            # Detect CSV headers before treating column 1 as a literal timestamp.
            # Synthetic hardware-like SD files use sample_index, package_counter;
            # package_counter wraps and must never be reported as duration.
            if row_count == 0:
                header = [item.lower() for item in parts]
                if "sample_index" in header:
                    sample_index_column = header.index("sample_index")
                    if sample_rate_hz is None:
                        sample_rate_hz = OPENBCI_SD_SAMPLE_RATE_HZ
                    continue
                if any(item in {"timestamp_s", "timestamp", "time_s"} for item in header):
                    continue

            # Calculate theoretical timestamp based on row index and sample rate
            if sample_index_column is not None:
                try:
                    timestamp = float(parts[sample_index_column]) / float(sample_rate_hz)
                except (IndexError, TypeError, ValueError, ZeroDivisionError):
                    timestamp = None
            elif _openbci_hex_sd_row(parts, hex_row_count) is not None:
                if sample_rate_hz is None:
                    sample_rate_hz = OPENBCI_SD_SAMPLE_RATE_HZ
                timestamp = hex_row_count / float(sample_rate_hz)
                hex_row_count += 1
            else:
                # Or extract literal timestamp if provided by the format
                timestamp = _row_timestamp_s(parts)
                
            if timestamp is not None:
                if first_timestamp is None:
                    first_timestamp = timestamp
                last_timestamp = timestamp
            row_count += 1

    # Finalize the estimated duration from the timestamp spans
    duration_s = None
    if first_timestamp is not None and last_timestamp is not None:
        duration_s = max(0.0, last_timestamp - first_timestamp)
        # Add one sample-period to cover the end of the last sample
        if row_count > 1 and sample_rate_hz:
            duration_s += 1.0 / float(sample_rate_hz)
    elif row_count > 1 and sample_rate_hz:
        # Fallback: estimate from total row count
        duration_s = row_count / float(sample_rate_hz)

    return {
        "sample_rate_hz": sample_rate_hz,
        "duration_s": round(duration_s, 3) if duration_s is not None else None,
        "row_count": row_count,
    }


def _parse_sample_rate(line: str) -> Optional[float]:
    """
    Extracts the numeric sample rate from an OpenBCI metadata header comment.

    Parameters
    ----------
    line : str
        The header line containing rate info.

    Returns
    -------
    float or None
        The parsed rate.
    """
    import re

    # Try standard 'sample rate = X' format
    match = re.search(r"sample\s*rate\s*=\s*([0-9.]+)", line, flags=re.IGNORECASE)
    if not match:
        # Fallback to 'X Hz'
        match = re.search(r"([0-9.]+)\s*Hz", line, flags=re.IGNORECASE)
    if not match:
        return None
        
    try:
        return float(match.group(1))
    except ValueError:
        return None


def _row_timestamp_s(parts: list[str]) -> Optional[float]:
    """
    Extracts a literal timestamp from a parsed CSV row array.

    Assumes the standard column index 1 represents seconds.

    Parameters
    ----------
    parts : list[str]
        The string values of the row.

    Returns
    -------
    float or None
        The parsed float value.
    """
    if len(parts) >= 2:
        try:
            return float(parts[1])
        except ValueError:
            return None
    return None


def _openbci_hex_sd_row(parts: list[str], row_index: int) -> Optional[list[str]]:
    """
    Attempts to decode a raw HEX row, discarding metadata outputs.

    Parameters
    ----------
    parts : list[str]
        The raw line split by commas.
    row_index : int
        The sequential index of the row.

    Returns
    -------
    list[str] or None
        The decoded array of floats.
    """
    parsed = _openbci_hex_sd_row_with_counts(parts, row_index)
    return parsed["row"] if parsed is not None else None


def _openbci_hex_sd_row_with_counts(parts: list[str], row_index: int) -> Optional[dict]:
    """
    Decodes an OpenBCI Cyton HEX line into microvolts and aux units.

    Parameters
    ----------
    parts : list[str]
        The raw comma-separated elements.
    row_index : int
        The sequential row index, used to compute timing.

    Returns
    -------
    dict or None
        A dictionary containing the parsed row and channel counts.
    """
    if len(parts) < 9:
        return None
        
    cleaned = [part.strip() for part in parts]
    # The first token is usually a short packet ID
    if not _is_hex_token(cleaned[0], max_len=2):
        return None
        
    # The remaining tokens represent 24-bit (6 hex char) channel readings
    data_tokens = [token for token in cleaned[1:] if _is_hex_token(token, max_len=6)]
    if len(data_tokens) < 8:
        return None
        
    channel_count = NUM_EEG_CHANNELS if len(data_tokens) >= NUM_EEG_CHANNELS else 8
    channel_tokens = data_tokens[:channel_count]
    aux_tokens = data_tokens[channel_count:]
    
    # Process custom scaling on the channel and aux values
    values_uv = [_openbci_24bit_hex_to_uv(token) for token in channel_tokens]
    aux_values = [_openbci_16bit_hex_to_int(token[-4:]) for token in aux_tokens[:3]]
    timestamp_s = float(row_index) / OPENBCI_SD_SAMPLE_RATE_HZ
    
    return {
        "row": [
            str(int(row_index)),
            f"{timestamp_s:.6f}",
            *[f"{value:.6f}" for value in values_uv],
            *[str(value) for value in aux_values],
        ],
        "channel_count": channel_count,
        "aux_count": len(aux_values),
    }


def _is_hex_token(value: str, *, max_len: int) -> bool:
    """
    Validates whether a string token strictly conforms to a hex value.

    Parameters
    ----------
    value : str
        The token to test.
    max_len : int
        The strict maximum allowed length.

    Returns
    -------
    bool
        True if valid hex string.
    """
    text = str(value or "").strip()
    if not text or len(text) > max_len:
        return False
    return all(char in "0123456789abcdefABCDEF" for char in text)


def _openbci_24bit_hex_to_uv(value: str) -> float:
    """
    Converts a 24-bit Cyton hex string to physical microvolts.

    Parameters
    ----------
    value : str
        The 24-bit hex string.

    Returns
    -------
    float
        The scaled microvolt reading.
    """
    raw = int(str(value).strip(), 16)
    # Apply two's complement handling for negative values
    if raw & 0x800000:
        raw -= 0x1000000
    # Apply the hardware-specific ADS1299 scalar constant
    return float(raw) * OPENBCI_ADS1299_SCALE_UV


def _openbci_16bit_hex_to_int(value: str) -> int:
    """
    Converts a 16-bit hex string to a signed integer.

    Parameters
    ----------
    value : str
        The 16-bit hex string.

    Returns
    -------
    int
        The parsed signed integer.
    """
    raw = int(str(value).strip(), 16)
    # Two's complement conversion
    if raw & 0x8000:
        raw -= 0x10000
    return int(raw)


