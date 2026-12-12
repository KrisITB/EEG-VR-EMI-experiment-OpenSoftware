"""Independent raw oracle for the Cyton+Daisy SD production contract.

This diagnostic-only module deliberately uses only the Python standard
library.  It owns a narrow frozen copy of the physical row and semantic-frame
contract so a production parser or codec change cannot silently make both
validation paths agree.
"""

from __future__ import annotations

import hashlib
import math
import re
import statistics
from collections import Counter, defaultdict
from typing import Iterable, Mapping


ORACLE_POLICY_VERSION = "experiment1_cyton_sd_contract_raw_oracle.v1"
EXPECTED_MANIFEST_SCHEMA = "experiment1_cyton_sd_contract_expected_transmission.v1"
EXPECTED_RESULT_SCHEMA = "cyton_sd_contract_raw_oracle_result.v1"
FROZEN_MARKER_PROTOCOL_VERSION = 2
FROZEN_MARKER_CODEC_ID = "experiment1_semantic_marker_nibble_v2"
FROZEN_SAFE_MARKER_ALPHABET = b"9()_oOfghklnNM,."
FROZEN_START_DELIMITER = 0xA5
FROZEN_END_DELIMITER = 0x5A
FROZEN_FRAME_PAYLOAD_LENGTHS = {1: 8, 2: 8, 3: 6}
FROZEN_V312_STREAM_BOUNDARY_LABELS = frozenset({"%START AT", "%STOP AT"})
EXPECTED_COLUMNS_WITHOUT_AUX = 17
EXPECTED_COLUMNS_WITH_AUX = 20
EXPECTED_CHANNELS = 16
EXPECTED_AUX_WORDS = 3
EXPECTED_SAMPLE_RATE_HZ = 250.0

_HEX = set("0123456789abcdefABCDEF")
_METRIC_RE = re.compile(
    r"(?P<label>total(?:\s*elapsed)?\s*time|min(?:imum)?\s*write\s*time|max(?:imum)?\s*write\s*time|overruns?)"
    r"\s*[:=]\s*(?P<value>[-+]?\d+(?:\.\d+)?)\s*(?P<unit>us|µs|ms|s|seconds?)?",
    re.IGNORECASE,
)
_SAMPLE_RATE_RE = re.compile(
    r"(?:sample|sampling)\s*(?:rate|frequency)\s*[:=]\s*(\d+(?:\.\d+)?)\s*(?:hz)?",
    re.IGNORECASE,
)


def _sha256(raw: bytes) -> str:
    return "sha256:" + hashlib.sha256(raw).hexdigest()


def crc16_ccitt_oracle(data: bytes, *, initial: int = 0xFFFF) -> int:
    """Frozen CRC-16/CCITT-FALSE implementation owned by this oracle."""

    crc = int(initial) & 0xFFFF
    for value in bytes(data):
        crc ^= value << 8
        for _ in range(8):
            top = bool(crc & 0x8000)
            crc = (crc << 1) & 0xFFFF
            if top:
                crc ^= 0x1021
    return crc


def _signed_hex(text: str, width: int) -> int:
    value = str(text).strip()
    if len(value) != width or any(char not in _HEX for char in value):
        raise ValueError(f"expected exactly {width} HEX digits")
    raw = int(value, 16)
    bits = width * 4
    return raw - (1 << bits) if raw & (1 << (bits - 1)) else raw


def _uint32_hex(text: str) -> int:
    value = str(text).strip()
    if len(value) != 8 or any(char not in _HEX for char in value):
        raise ValueError("expected exactly eight HEX digits")
    return int(value, 16)


def _seconds(value: float, unit: str | None) -> float | None:
    normalized = str(unit or "").lower()
    if normalized in {"s", "second", "seconds"}:
        return float(value)
    if normalized == "ms":
        return float(value) / 1_000.0
    if normalized in {"us", "µs"}:
        return float(value) / 1_000_000.0
    return None


def _parse_metadata(lines: Iterable[str]) -> dict:
    raw_lines = tuple(lines)
    metrics: dict[str, dict] = {}
    sample_rate = None
    for line in raw_lines:
        match = _METRIC_RE.search(line)
        if match:
            label = re.sub(r"\s+", "_", match.group("label").lower())
            numeric = float(match.group("value"))
            metrics[label] = {
                "value": numeric,
                "unit": match.group("unit"),
                "seconds": _seconds(numeric, match.group("unit")),
                "source_line": line,
            }
        rate_match = _SAMPLE_RATE_RE.search(line)
        if rate_match:
            sample_rate = float(rate_match.group(1))
    overrun = next(
        (int(round(value["value"])) for key, value in metrics.items() if key.startswith("overrun")),
        None,
    )
    total = next(
        (value for key, value in metrics.items() if key in {"total_time", "total_elapsed_time"}),
        None,
    )
    minimum = next(
        (value for key, value in metrics.items() if key in {"min_write_time", "minimum_write_time"}),
        None,
    )
    maximum = next(
        (value for key, value in metrics.items() if key in {"max_write_time", "maximum_write_time"}),
        None,
    )
    return {
        "lines": list(raw_lines),
        "line_count": len(raw_lines),
        "sample_rate_hz": sample_rate,
        "total_time": total,
        "minimum_write_time": minimum,
        "maximum_write_time": maximum,
        "overrun_count": overrun,
        "start_metadata": raw_lines[0] if raw_lines else None,
        "stop_metadata": raw_lines[-1] if raw_lines else None,
    }


_FROZEN_ROW_FIELD_WIDTHS = (2,) + (6,) * 16 + (4,) * 3


def _looks_like_trailing_partial(parts: tuple[str, ...]) -> bool:
    # Independent frozen interpretation of a byte-cut v3.1.2 close row (the
    # firmware never flushes the final partial 512-byte block): the fragment
    # is a byte prefix of one stock row, so every token before the last is a
    # complete field of its exact width (2-HEX counter, 6-HEX EEG, 4-HEX AUX)
    # and the last token is an empty-after-comma or HEX prefix of its own
    # field. The caller permits this shape only for the final non-NUL record.
    # Deliberately not imported from production (see module docstring).
    if not 1 <= len(parts) <= len(_FROZEN_ROW_FIELD_WIDTHS):
        return False
    for index, value in enumerate(parts[:-1]):
        if len(value) != _FROZEN_ROW_FIELD_WIDTHS[index] or any(char not in _HEX for char in value):
            return False
    final = parts[-1]
    if len(parts) == 1 and not final:
        return False
    return len(final) <= _FROZEN_ROW_FIELD_WIDTHS[len(parts) - 1] and all(
        char in _HEX for char in final
    )


def parse_raw_sd_bytes(raw: bytes, *, close_response_metadata: str | None = None) -> dict:
    """Parse exact stock HEX rows without repair, conversion, or production imports."""

    source = bytes(raw)
    try:
        text = source.decode("ascii", errors="strict")
    except UnicodeDecodeError as exc:
        return {
            "rows": [],
            "metadata": _parse_metadata(()),
            "stream_boundary_stamps": [],
            "terminal_partial": None,
            "errors": [f"non-ASCII source byte at offset {exc.start}"],
            "warnings": [],
        }
    errors: list[str] = []
    warnings: list[str] = []
    rows: list[dict] = []
    metadata_lines: list[str] = []
    stream_boundary_stamps: list[dict] = []
    terminal_partial = None
    pending_stamp: tuple[str, int] | None = None
    content = text.rstrip("\x00")
    source_lines = content.splitlines()
    meaningful = [index for index, value in enumerate(source_lines) if value.strip().strip("\x00")]
    last_meaningful_index = meaningful[-1] if meaningful else -1
    # Stock rows always end in "\n"; unterminated final content was cut by close.
    unterminated_final_index = (
        len(source_lines) - 1 if source_lines and not content.endswith(("\n", "\r")) else None
    )
    for source_index, raw_line in enumerate(source_lines):
        line_number = source_index + 1
        if "\x00" in raw_line:
            errors.append(f"line {line_number}: embedded NUL byte")
            continue
        line = raw_line.strip()

        if pending_stamp is not None:
            label, label_line = pending_stamp
            pending_stamp = None
            try:
                millis_u32 = _uint32_hex(line)
            except ValueError as exc:
                errors.append(
                    f"line {line_number}: invalid v3.1.2 stream-boundary value after "
                    f"{label!r} on line {label_line}: {exc}"
                )
                continue
            stream_boundary_stamps.append(
                {
                    "label": label,
                    "millis_u32": millis_u32,
                    "source_line_number": label_line,
                    "value_source_line_number": line_number,
                }
            )
            metadata_lines.append(label)
            continue

        if not line:
            continue
        if line in FROZEN_V312_STREAM_BOUNDARY_LABELS:
            pending_stamp = (line, line_number)
            continue
        if line.startswith("%"):
            metadata_lines.append(line)
            continue
        parts = tuple(value.strip() for value in line.split(","))
        if source_index == unterminated_final_index and _looks_like_trailing_partial(parts):
            terminal_partial = {"line_number": line_number, "observed_column_count": len(parts)}
            warnings.append(f"line {line_number}: ignored stock close trailing partial row")
            continue
        if source_index == last_meaningful_index and _looks_like_trailing_partial(parts) and not (
            len(parts) in {EXPECTED_COLUMNS_WITHOUT_AUX, EXPECTED_COLUMNS_WITH_AUX}
            and len(parts[-1]) == _FROZEN_ROW_FIELD_WIDTHS[len(parts) - 1]
        ):
            terminal_partial = {"line_number": line_number, "observed_column_count": len(parts)}
            warnings.append(f"line {line_number}: ignored stock close trailing partial row")
            continue
        if len(parts) not in {EXPECTED_COLUMNS_WITHOUT_AUX, EXPECTED_COLUMNS_WITH_AUX}:
            errors.append(
                f"line {line_number}: expected {EXPECTED_COLUMNS_WITHOUT_AUX} or "
                f"{EXPECTED_COLUMNS_WITH_AUX} columns, found {len(parts)}"
            )
            continue
        try:
            if len(parts[0]) != 2 or any(char not in _HEX for char in parts[0]):
                raise ValueError("sample counter must contain exactly two HEX digits")
            counter = int(parts[0], 16)
            eeg = tuple(_signed_hex(value, 6) for value in parts[1:17])
            aux = (
                tuple(_signed_hex(value, 4) for value in parts[17:20])
                if len(parts) == EXPECTED_COLUMNS_WITH_AUX
                else ()
            )
        except ValueError as exc:
            errors.append(f"line {line_number}: {exc}")
            continue
        rows.append(
            {
                "row_index": len(rows),
                "line_number": line_number,
                "counter": counter,
                "eeg": eeg,
                "aux": aux,
                "marker_byte": (aux[0] & 0xFF) if aux else None,
            }
        )
    if pending_stamp is not None:
        label, label_line = pending_stamp
        errors.append(
            f"line {label_line}: v3.1.2 stream-boundary label {label!r} is missing "
            "its immediate eight-HEX millis value"
        )
    if not rows:
        errors.append("source contains no physical data rows")
    if close_response_metadata:
        metadata_lines.extend(
            line.strip() for line in str(close_response_metadata).splitlines() if line.strip()
        )
    return {
        "rows": rows,
        "metadata": _parse_metadata(metadata_lines),
        "stream_boundary_stamps": stream_boundary_stamps,
        "terminal_partial": terminal_partial,
        "errors": errors,
        "warnings": warnings,
    }


def _decode_nibbles(values: bytes) -> bytes:
    reverse = {value: index for index, value in enumerate(FROZEN_SAFE_MARKER_ALPHABET)}
    if len(values) % 2:
        raise ValueError("odd nibble count")
    if any(value not in reverse for value in values):
        raise ValueError("byte outside frozen marker alphabet")
    return bytes(
        (reverse[values[index]] << 4) | reverse[values[index + 1]]
        for index in range(0, len(values), 2)
    )


def decode_semantic_marker_stream(marker_rows: Iterable[tuple[int, int]]) -> dict:
    """Decode semantic frames with the oracle's frozen constants and CRC."""

    observations = tuple((int(position), int(value)) for position, value in marker_rows)
    stream = bytes(value for _, value in observations)
    encoded_start = bytes(
        (
            FROZEN_SAFE_MARKER_ALPHABET[FROZEN_START_DELIMITER >> 4],
            FROZEN_SAFE_MARKER_ALPHABET[FROZEN_START_DELIMITER & 0x0F],
        )
    )
    frames: list[dict] = []
    diagnostics: list[dict] = []
    offset = 0
    while offset < len(stream):
        if stream[offset : offset + 2] != encoded_start:
            offset += 1
            continue
        if len(stream) - offset < 16:
            diagnostics.append({"kind": "truncated_header", "marker_offset": offset})
            break
        try:
            header = _decode_nibbles(stream[offset : offset + 16])
        except ValueError as exc:
            diagnostics.append({"kind": "invalid_header", "marker_offset": offset, "detail": str(exc)})
            offset += 1
            continue
        frame_type = header[1]
        protocol_version = header[2]
        declared_length = header[7]
        required_length = FROZEN_FRAME_PAYLOAD_LENGTHS.get(frame_type)
        if protocol_version != FROZEN_MARKER_PROTOCOL_VERSION:
            diagnostics.append({"kind": "protocol_version", "marker_offset": offset, "observed": protocol_version})
            offset += 1
            continue
        if required_length is None or declared_length != required_length:
            diagnostics.append({
                "kind": "payload_length",
                "marker_offset": offset,
                "frame_type": frame_type,
                "declared": declared_length,
                "required": required_length,
            })
            offset += 1
            continue
        encoded_length = (11 + declared_length) * 2
        if len(stream) - offset < encoded_length:
            diagnostics.append({
                "kind": "truncated_frame",
                "marker_offset": offset,
                "required_marker_bytes": encoded_length,
                "available_marker_bytes": len(stream) - offset,
            })
            break
        try:
            candidate = _decode_nibbles(stream[offset : offset + encoded_length])
        except ValueError as exc:
            diagnostics.append({"kind": "unsafe_byte", "marker_offset": offset, "detail": str(exc)})
            offset += 1
            continue
        checksum_expected = int.from_bytes(candidate[-3:-1], "big")
        checksum_observed = crc16_ccitt_oracle(candidate[1:-3])
        if candidate[-1] != FROZEN_END_DELIMITER:
            diagnostics.append({"kind": "end_delimiter", "marker_offset": offset})
            offset += 1
            continue
        if checksum_expected != checksum_observed:
            diagnostics.append({
                "kind": "checksum",
                "marker_offset": offset,
                "expected": checksum_expected,
                "observed": checksum_observed,
            })
            offset += 1
            continue
        frames.append(
            {
                "frame_type_code": frame_type,
                "frame_type": {1: "RUN_START", 2: "RUN_END", 3: "CONDITION_ONSET"}[frame_type],
                "protocol_version": protocol_version,
                "semantic_event_id": int.from_bytes(candidate[3:7], "big"),
                "declared_payload_length": declared_length,
                "payload_hex": candidate[8 : 8 + declared_length].hex(),
                "checksum": checksum_expected,
                "checksum_valid": True,
                "marker_offset": offset,
                "sd_sample_index": observations[offset][0],
                "frame_end_sd_sample_index": observations[offset + encoded_length - 1][0],
                "encoded_marker_count": encoded_length,
            }
        )
        offset += encoded_length
    return {"frames": frames, "diagnostics": diagnostics}


def _event_key(frame: Mapping) -> tuple:
    return (
        int(frame["protocol_version"]),
        int(frame.get("frame_type_code") or frame.get("frame_type_value")),
        int(frame["semantic_event_id"]),
        str(frame["payload_hex"]).lower(),
    )


def validate_raw_sd_bytes(
    raw: bytes,
    manifest: Mapping,
    *,
    original_filename: str,
    expected_filename: str | None = None,
    close_response_metadata: str | None = None,
) -> dict:
    """Validate one immutable physical source against a pre-run manifest."""

    failures: list[dict] = []

    def fail(code: str, detail: str) -> None:
        failures.append({"code": code, "detail": detail})

    if manifest.get("schema_version") != EXPECTED_MANIFEST_SCHEMA:
        fail("FAIL_MANIFEST", "unexpected expected-transmission manifest schema")
    if int(manifest.get("marker_protocol_version") or -1) != FROZEN_MARKER_PROTOCOL_VERSION:
        fail("FAIL_MANIFEST", "manifest marker protocol differs from oracle v1")
    if manifest.get("marker_codec_identity") != FROZEN_MARKER_CODEC_ID:
        fail("FAIL_MANIFEST", "manifest marker codec differs from oracle v1")
    if expected_filename and original_filename.lower() != expected_filename.lower():
        fail("FAIL_WRONG_SD_SOURCE", f"expected {expected_filename}, received {original_filename}")

    parsed = parse_raw_sd_bytes(raw, close_response_metadata=close_response_metadata)
    rows = parsed["rows"]
    if parsed["errors"]:
        fail("FAIL_RAW_FORMAT", "; ".join(parsed["errors"][:8]))

    counters = [int(row["counter"]) for row in rows]
    duplicates = 0
    skipped = 0
    discontinuities = []
    for index, (previous, current) in enumerate(zip(counters, counters[1:]), start=1):
        if current == previous:
            duplicates += 1
        if current != (previous + 1) % 256:
            skipped += (current - previous - 1) % 256
            discontinuities.append({"row_index": index, "previous": previous, "current": current})
    if discontinuities:
        fail("FAIL_COUNTER_CONTINUITY", f"{len(discontinuities)} counter discontinuities")

    expected_duration_s = float(manifest.get("test_duration_s") or 0.0)
    metadata_duration = (parsed["metadata"].get("total_time") or {}).get("seconds")
    duration_basis = metadata_duration if metadata_duration and metadata_duration > 0 else expected_duration_s
    effective_rate = len(rows) / duration_basis if duration_basis > 0 else None
    rate_tolerance = float(manifest.get("sample_rate_tolerance_fraction") or 0.05)
    rate_pass = bool(
        effective_rate is not None
        and abs(effective_rate - EXPECTED_SAMPLE_RATE_HZ) <= EXPECTED_SAMPLE_RATE_HZ * rate_tolerance
    )
    declared_rate = parsed["metadata"].get("sample_rate_hz")
    if declared_rate is not None and not math.isclose(declared_rate, EXPECTED_SAMPLE_RATE_HZ, abs_tol=0.01):
        rate_pass = False
    if not rate_pass:
        fail("FAIL_SD_RATE", f"effective SD rate {effective_rate!r} is outside diagnostic tolerance")

    aux_row_count = sum(bool(row["aux"]) for row in rows)
    marker_mode_pass = bool(rows) and aux_row_count == len(rows)
    if not marker_mode_pass:
        fail(
            "FAIL_MARKER_MODE_NOT_ESTABLISHED",
            f"AUX was present on {aux_row_count}/{len(rows)} complete rows; marker mode requires AUX on every row",
        )

    overrun_count = parsed["metadata"].get("overrun_count")
    write_health_pass = overrun_count == 0
    if not write_health_pass:
        reason = "write-overrun metadata is absent" if overrun_count is None else f"{overrun_count} SD write overruns"
        fail("FAIL_SD_WRITE_OVERRUN", reason)

    marker_rows = tuple(
        (int(row["row_index"]), int(row["marker_byte"]))
        for row in rows
        if row["marker_byte"] not in {None, 0}
    )
    phase_a_expected = bytes((manifest.get("phase_a") or {}).get("marker_bytes") or ())
    phase_b_expected = bytes((manifest.get("phase_b") or {}).get("encoded_marker_bytes") or ())
    phase_a_observed_rows = marker_rows[: len(phase_a_expected)]
    phase_a_observed = bytes(value for _, value in phase_a_observed_rows)
    phase_a_pass = phase_a_observed == phase_a_expected
    if not phase_a_pass:
        fail("FAIL_MARKER_ALPHABET", "physical alphabet sweep did not match exact expected order")
    expected_counts = Counter(phase_a_expected)
    observed_counts = Counter(phase_a_observed)
    alphabet_report = [
        {
            "marker_byte": value,
            "character": chr(value),
            "expected_count": expected_counts[value],
            "observed_count": observed_counts[value],
            "passed": observed_counts[value] == expected_counts[value],
        }
        for value in FROZEN_SAFE_MARKER_ALPHABET
    ]

    phase_b_rows = marker_rows[len(phase_a_expected) :]
    phase_b_observed = bytes(value for _, value in phase_b_rows)
    quiet_rows = None
    if phase_a_observed_rows and phase_b_rows:
        quiet_rows = phase_b_rows[0][0] - phase_a_observed_rows[-1][0] - 1
    quiet_min_rows = int((manifest.get("phase_a") or {}).get("quiet_min_rows") or 0)
    quiet_pass = quiet_rows is not None and quiet_rows >= quiet_min_rows
    if not quiet_pass:
        fail("FAIL_MARKER_ALPHABET", "required quiet interval before Phase B was not preserved")
    marker_sequence_pass = phase_b_observed == phase_b_expected
    if not marker_sequence_pass:
        fail("FAIL_SEMANTIC_MARKERS", "Phase-B physical marker-byte sequence differs from the manifest")

    decoded = decode_semantic_marker_stream(phase_b_rows)
    expected_frames = list((manifest.get("phase_b") or {}).get("frame_attempts") or ())
    expected_keys = [_event_key(frame) for frame in expected_frames]
    observed_keys = [_event_key(frame) for frame in decoded["frames"]]
    semantic_pass = observed_keys == expected_keys and not decoded["diagnostics"]
    grouped_payloads: dict[tuple, set[str]] = defaultdict(set)
    for frame in decoded["frames"]:
        grouped_payloads[
            (frame["protocol_version"], frame["frame_type_code"], frame["semantic_event_id"])
        ].add(frame["payload_hex"])
    conflicts = [list(key) for key, payloads in grouped_payloads.items() if len(payloads) > 1]
    if conflicts:
        semantic_pass = False
    if not semantic_pass:
        fail("FAIL_SEMANTIC_MARKERS", "independent semantic decode did not exactly match expected attempts")

    unique_frames = []
    seen = set()
    for frame in decoded["frames"]:
        key = _event_key(frame)
        if key not in seen:
            seen.add(key)
            unique_frames.append(frame)
    condition_codes = {
        int(bytes.fromhex(frame["payload_hex"])[0])
        for frame in unique_frames
        if frame["frame_type_code"] == 3 and frame["payload_hex"]
    }
    if condition_codes != {1, 2, 3, 4}:
        semantic_pass = False
        fail("FAIL_SEMANTIC_MARKERS", "all four formal condition codes were not recovered")

    checks = {
        "row_format": not parsed["errors"],
        "channel_count": bool(rows) and all(len(row["eeg"]) == EXPECTED_CHANNELS for row in rows),
        "aux_format": marker_mode_pass and all(len(row["aux"]) == EXPECTED_AUX_WORDS for row in rows),
        "counter_continuity": not discontinuities,
        "sd_rate": rate_pass,
        "sd_write_health": write_health_pass,
        "marker_alphabet": phase_a_pass and quiet_pass,
        "semantic_markers": semantic_pass and marker_sequence_pass,
    }
    return {
        "schema_version": EXPECTED_RESULT_SCHEMA,
        "oracle_policy_version": ORACLE_POLICY_VERSION,
        "software_test_only": bool(manifest.get("software_test_only")),
        "evidence_class": (
            "SOFTWARE_TEST_ONLY_NOT_REAL_HARDWARE_EVIDENCE"
            if manifest.get("software_test_only")
            else "REAL_HARDWARE_ORIGINAL_SD_CANDIDATE"
        ),
        "source_sha256": _sha256(bytes(raw)),
        "original_filename": original_filename,
        "expected_filename": expected_filename,
        "passed": all(checks.values()) and not failures,
        "checks": checks,
        "failure_reasons": failures,
        "row_format": {
            "passed": checks["row_format"],
            "row_count": len(rows),
            "metadata_line_count": parsed["metadata"]["line_count"],
            "errors": parsed["errors"],
            "warnings": parsed["warnings"],
        },
        "firmware_bookkeeping": {
            "stream_boundary_stamps": parsed["stream_boundary_stamps"],
            "terminal_partial": parsed["terminal_partial"],
        },
        "channel_count": {"passed": checks["channel_count"], "expected": EXPECTED_CHANNELS},
        "aux_format": {
            "passed": checks["aux_format"],
            "expected_words": EXPECTED_AUX_WORDS,
            "rows_with_aux": aux_row_count,
            "complete_row_count": len(rows),
            "marker_mode_established": marker_mode_pass,
        },
        "counter_continuity": {
            "passed": checks["counter_continuity"],
            "discontinuity_count": len(discontinuities),
            "duplicate_count": duplicates,
            "skipped_counter_count": skipped,
            "discontinuities": discontinuities[:100],
        },
        "effective_rate": {
            "passed": rate_pass,
            "row_count": len(rows),
            "duration_s": duration_basis,
            "duration_basis": "stock_metadata" if metadata_duration else "planned_hardware_duration",
            "effective_rate_hz": effective_rate,
            "expected_rate_hz": EXPECTED_SAMPLE_RATE_HZ,
            "tolerance_fraction": rate_tolerance,
            "metadata_sample_rate_hz": declared_rate,
        },
        "sd_write_health": {
            "passed": write_health_pass,
            "overrun_count": overrun_count,
            "minimum_write_time": parsed["metadata"].get("minimum_write_time"),
            "maximum_write_time": parsed["metadata"].get("maximum_write_time"),
            "total_time": parsed["metadata"].get("total_time"),
            "metadata_source": (
                "close_command_response" if close_response_metadata else "sd_file_footer"
            ),
        },
        "alphabet_sweep": {
            "passed": checks["marker_alphabet"],
            "expected_count": len(phase_a_expected),
            "observed_count": len(phase_a_observed),
            "quiet_rows": quiet_rows,
            "quiet_min_rows": quiet_min_rows,
            "characters": alphabet_report,
        },
        "semantic_decode": {
            "passed": checks["semantic_markers"],
            "expected_attempt_count": len(expected_frames),
            "recovered_attempt_count": len(decoded["frames"]),
            "unique_event_count": len(unique_frames),
            "condition_codes": sorted(condition_codes),
            "hard_conflicts": conflicts,
            "diagnostics": decoded["diagnostics"],
            "frames": decoded["frames"],
        },
        "nonzero_marker_observations": [
            {"sd_sample_index": position, "marker_byte": value}
            for position, value in marker_rows
        ],
        "metadata": parsed["metadata"],
    }


__all__ = [
    "EXPECTED_MANIFEST_SCHEMA",
    "EXPECTED_RESULT_SCHEMA",
    "FROZEN_MARKER_CODEC_ID",
    "FROZEN_MARKER_PROTOCOL_VERSION",
    "FROZEN_SAFE_MARKER_ALPHABET",
    "FROZEN_V312_STREAM_BOUNDARY_LABELS",
    "ORACLE_POLICY_VERSION",
    "crc16_ccitt_oracle",
    "decode_semantic_marker_stream",
    "parse_raw_sd_bytes",
    "validate_raw_sd_bytes",
]
