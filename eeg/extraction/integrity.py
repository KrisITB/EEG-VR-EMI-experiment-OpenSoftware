"""Strict scientific-row and compact-integrity readers."""

from __future__ import annotations

import csv
import json
import re
from dataclasses import dataclass
from pathlib import Path

import numpy as np

from eeg.acquisition.openbci_sd import parse_openbci_cyton_daisy_sd

from .sd_corrupt_rows import DETECTOR_ID, repair_by_interpolation, scan_sd_file, scan_warnings

from .contracts import ExtractionError


SOURCE_MAP_DTYPE = np.dtype([
    ("persisted_row_index", "<i8"),
    ("source_row_index", "<i8"),
    ("source_identity_ref", "<i8"),
    ("packet_counter", "<i8"),
    ("quality_status_bitmask", "<u4"),
    ("rail_channel_mask", "<u4"),
    ("discontinuity_id", "<i8"),
    ("anomaly_identity_ref", "<i8"),
])


@dataclass(frozen=True)
class ScientificRows:
    values: np.ndarray
    timestamps: np.ndarray | None
    source_map: np.ndarray
    identity_dictionary: list[str]
    anomaly_dictionary: list[str]
    monotonic: bool
    #: every corrupt SD row found and repaired (empty for the live path and the emulator format).
    sd_repairs: tuple[dict, ...] = ()
    #: persisted-row indices of every row the detector flagged on either chip.
    sd_flagged_rows: tuple[int, ...] = ()
    #: record-only per-file warnings from the scan (never a gate).
    sd_repair_warnings: tuple[str, ...] = ()


def _ref(value: str, dictionary: list[str], lookup: dict[str, int]) -> int:
    if not value:
        return -1
    if value not in lookup:
        lookup[value] = len(dictionary)
        dictionary.append(value)
    return lookup[value]


def _index_rows(path: Path) -> list[dict]:
    with path.open("r", newline="", encoding="utf-8") as handle:
        return list(csv.DictReader(handle))


def _source_map(index_rows: list[dict], persisted_count: int) -> tuple[np.ndarray, list[str], list[str]]:
    selected = [row for row in index_rows if str(row.get("persisted_row_index", "")).strip() != ""]
    persisted = [int(row["persisted_row_index"]) for row in selected]
    if persisted != list(range(persisted_count)):
        raise ExtractionError("source_artifact_mismatch", "Compact row index does not map every persisted scientific row exactly once")
    identities: list[str] = []
    anomalies: list[str] = []
    identity_lookup: dict[str, int] = {}
    anomaly_lookup: dict[str, int] = {}
    # Preserve deterministic identities for excluded malformed source rows as
    # well as persisted rows.  Only persisted rows enter the numeric map.
    for row in index_rows:
        _ref(str(row.get("source_sample_identity") or ""), identities, identity_lookup)
        _ref(str(row.get("anomaly_record_id") or ""), anomalies, anomaly_lookup)
    result = np.empty(persisted_count, dtype=SOURCE_MAP_DTYPE)
    for position, row in enumerate(selected):
        result[position] = (
            position,
            int(row.get("source_row_index") or -1),
            _ref(str(row.get("source_sample_identity") or ""), identities, identity_lookup),
            int(row["packet_counter"]) if str(row.get("packet_counter", "")).strip() else -1,
            int(row.get("quality_status_bitmask") or 0),
            int(row.get("rail_channel_mask") or 0),
            int(row["discontinuity_id"]) if str(row.get("discontinuity_id", "")).strip() else -1,
            _ref(str(row.get("anomaly_record_id") or ""), anomalies, anomaly_lookup),
        )
    return result, identities, anomalies


def read_live(eeg_path: Path, index_path: Path, summary_path: Path) -> ScientificRows:
    summary = json.loads(summary_path.read_text(encoding="utf-8"))
    if summary.get("status") == "failed" or summary.get("failure"):
        raise ExtractionError("source_artifact_mismatch", "Wireless recording integrity failed upstream")
    with eeg_path.open("r", newline="", encoding="utf-8") as handle:
        rows = list(csv.reader(handle))
    if not rows or rows[0] != ["lsl_timestamp", *[f"CH{i}" for i in range(1, 17)]]:
        raise ExtractionError("unsupported_input_contract", "Live scientific recording must have the Phase 7A1 16-channel schema")
    try:
        matrix = np.asarray([[float(value) for value in row] for row in rows[1:]], dtype="<f8")
    except (TypeError, ValueError) as exc:
        raise ExtractionError("source_artifact_mismatch", "Scientific Live rows contain malformed values") from exc
    if matrix.ndim != 2 or matrix.shape[1] != 17 or not np.isfinite(matrix).all():
        raise ExtractionError("source_artifact_mismatch", "Scientific Live rows have an invalid shape or nonfinite values")
    timestamps = np.asarray(matrix[:, 0], dtype="<f8")
    values = np.asarray(matrix[:, 1:], dtype="<f8")
    source_map, identities, anomalies = _source_map(_index_rows(index_path), len(values))
    monotonic = bool(len(timestamps) < 2 or np.all(timestamps[1:] >= timestamps[:-1]))
    return ScientificRows(values, timestamps, source_map, identities, anomalies, monotonic)


def _repair_corrupt_rows(
    raw_path: Path,
    matrix: np.ndarray,
    persisted_by_line: dict[int, int],
    counter_by_line: dict[int, int],
) -> tuple[np.ndarray, tuple[dict, ...], tuple[int, ...], tuple[str, ...]]:
    """scan the card text for corrupt rows and repair them chip by chip.

    The raw file on disk is never touched; only the in-memory scientific rows
    change. Every flagged row is listed (chip, arm, decode offset, file line,
    byte offset, counter and position against the 512-byte card block).
    """

    scan = scan_sd_file(raw_path)
    flagged_by_chip: dict[str, list[int]] = {}
    listing: list[dict] = []
    for item in scan.flagged:
        persisted = persisted_by_line.get(item.line_number)
        # Fail closed: the scanner and the stock parser must agree on which row this is.
        if persisted is not None and counter_by_line.get(item.line_number) != item.counter:
            raise ExtractionError(
                "source_artifact_mismatch",
                f"D-96 corrupt-row scan and the stock SD parser disagree at file line {item.line_number}: "
                f"sample counter {item.counter} against {counter_by_line.get(item.line_number)}",
            )
        listing.append({**item.to_dict(), "persisted_row_index": persisted})
        if persisted is not None:
            flagged_by_chip.setdefault(item.chip, []).append(persisted)
    repaired, runs = repair_by_interpolation(matrix, flagged_by_chip)
    run_by_row = {
        (run["chip"], index): run for run in runs for index in run["rows"]
    }
    repairs = tuple(
        {
            **row,
            "detector": DETECTOR_ID,
            "repaired": bool(run_by_row[(row["chip"], row["persisted_row_index"])]["repaired"]),
            "method": run_by_row[(row["chip"], row["persisted_row_index"])]["method"],
            "run_length": run_by_row[(row["chip"], row["persisted_row_index"])]["run_length"],
        }
        if row["persisted_row_index"] is not None
        else {**row, "detector": DETECTOR_ID, "repaired": False, "method": None, "run_length": 1,
              "note": "row not among the persisted scientific rows"}
        for row in listing
    )
    flagged_rows = tuple(sorted({row["persisted_row_index"] for row in listing if row["persisted_row_index"] is not None}))
    return repaired, repairs, flagged_rows, tuple(scan_warnings(scan.flagged))


def read_sd(
    raw_path: Path,
    index_path: Path,
    summary_path: Path,
    *,
    source_kind: str = "emulator_provisional",
) -> ScientificRows:
    summary = json.loads(summary_path.read_text(encoding="utf-8"))
    if summary.get("status") == "failed" or summary.get("failure"):
        raise ExtractionError("source_artifact_mismatch", "SD recording integrity failed upstream")
    if source_kind == "physical_openbci_cyton_daisy":
        if summary.get("source_kind") != source_kind:
            raise ExtractionError(
                "source_artifact_mismatch",
                "Physical SD integrity was not derived from the stock decoder",
            )
        parsed = parse_openbci_cyton_daisy_sd(raw_path)
        by_source_index = {row.source_line_number - 1: row for row in parsed}
        index_rows = _index_rows(index_path)
        selected = [
            row for row in index_rows
            if str(row.get("persisted_row_index", "")).strip() != ""
        ]
        values = []
        persisted_by_line: dict[int, int] = {}
        counter_by_line: dict[int, int] = {}
        for item in selected:
            try:
                source_index = int(item["source_row_index"])
                decoded = by_source_index[source_index]
                if int(item["packet_counter"]) != decoded.board_sample_counter:
                    raise ValueError("sample counter mismatch")
                persisted_by_line[decoded.source_line_number] = len(values)
                counter_by_line[decoded.source_line_number] = decoded.board_sample_counter
                values.append(decoded.channel_values_uv)
            except (KeyError, TypeError, ValueError) as exc:
                raise ExtractionError(
                    "source_artifact_mismatch",
                    "Physical SD compact index cannot reproduce a stock scientific row",
                ) from exc
        matrix = np.asarray(values, dtype="<f8").reshape((-1, 16))
        source_map, identities, anomalies = _source_map(index_rows, len(matrix))
        matrix, repairs, flagged_rows, repair_warnings = _repair_corrupt_rows(
            raw_path, matrix, persisted_by_line, counter_by_line
        )
        return ScientificRows(matrix, None, source_map, identities, anomalies, True, repairs, flagged_rows, repair_warnings)
    if source_kind != "emulator_provisional":
        raise ExtractionError(
            "unsupported_input_contract",
            f"Unsupported authoritative SD source kind: {source_kind}",
        )
    physical = []
    with raw_path.open("r", encoding="utf-8", errors="strict") as handle:
        for line in handle:
            if not line.strip() or line.startswith("%"):
                continue
            physical.append(next(csv.reader([line])))
    if not physical:
        raise ExtractionError("source_artifact_mismatch", "SD source has no rows")
    normalized = [str(value).strip().lower() for value in physical[0]]
    channel_indices = [i for i, name in enumerate(normalized) if re.fullmatch(r"(?:ch|channel)_?\d+", name)][:16]
    if len(channel_indices) != 16:
        raise ExtractionError("unsupported_input_contract", "SD scientific recording must expose exactly 16 channels")
    index_rows = _index_rows(index_path)
    selected = [row for row in index_rows if str(row.get("persisted_row_index", "")).strip() != ""]
    values = []
    for row in selected:
        source_index = int(row["source_row_index"])
        try:
            source = physical[source_index + 1]
            values.append([float(source[i]) for i in channel_indices])
        except (IndexError, ValueError) as exc:
            raise ExtractionError("source_artifact_mismatch", "SD compact index cannot reproduce a scientific row") from exc
    matrix = np.asarray(values, dtype="<f8").reshape((-1, 16))
    if not np.isfinite(matrix).all():
        raise ExtractionError("source_artifact_mismatch", "Persisted SD rows contain nonfinite values")
    source_map, identities, anomalies = _source_map(index_rows, len(matrix))
    return ScientificRows(matrix, None, source_map, identities, anomalies, True)
