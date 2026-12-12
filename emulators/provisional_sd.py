"""Minimal provisional SD rows for Phase 3A marker persistence tests.

The layout is intentionally versioned and hardware-like, not asserted to be a
confirmed OpenBCI firmware format. Rich semantic events and host timestamps do
not belong in these rows. Emulator truth, when requested, is written to a
separate JSON sidecar and is never required by the parser.
"""

from __future__ import annotations

import csv
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Protocol

from emulators.acquisition import AuthoritativeFrameBatch
from emulators.marker_transport import RAW_AUX_BYTE_COUNT
from emulators.semantic_event_normalization import NormalizationResult


PROVISIONAL_SD_FORMAT_VERSION = "phase3b_hardware_like_sd_raw_aux6_v1"
PROVISIONAL_SD_AUX_COLUMN_NAMES = tuple(
    f"aux_{index}" for index in range(1, RAW_AUX_BYTE_COUNT + 1)
)
PROVISIONAL_SD_CHANNEL_NAMES = tuple(f"ch_{index}" for index in range(1, 17))
PROVISIONAL_SD_COLUMNS = (
    "sample_index",
    "package_counter",
    *PROVISIONAL_SD_CHANNEL_NAMES,
    *PROVISIONAL_SD_AUX_COLUMN_NAMES,
)


class SDMarkerRow(Protocol):
    frame_index: int
    marker_byte: int


@dataclass(frozen=True)
class ProvisionalSDRow:
    frame_index: int
    package_counter: int
    channel_values_uv: tuple[float, ...]
    raw_aux_bytes: tuple[int, ...]

    def __post_init__(self) -> None:
        if len(self.channel_values_uv) != 16:
            raise ValueError("A provisional SD row must contain CH1 through CH16")
        if len(self.raw_aux_bytes) != RAW_AUX_BYTE_COUNT or any(
            not 0 <= value <= 255 for value in self.raw_aux_bytes
        ):
            raise ValueError("A provisional SD row must contain six unsigned raw AUX bytes")

    @property
    def marker_byte(self) -> int:
        return self.raw_aux_bytes[0]


def provisional_sd_rows_from_batch(
    batch: AuthoritativeFrameBatch,
) -> tuple[ProvisionalSDRow, ...]:
    return tuple(
        ProvisionalSDRow(
            frame_index=batch.start_index + offset,
            package_counter=(batch.start_index + offset) % 256,
            channel_values_uv=tuple(float(value) for value in batch.values_uv[:, offset]),
            raw_aux_bytes=batch.marker_frames[offset].raw_aux_bytes,
        )
        for offset in range(batch.values_uv.shape[1])
    )


def write_provisional_sd_file(
    path: Path,
    batch: AuthoritativeFrameBatch,
    *,
    truth_sidecar_path: Path | None = None,
) -> tuple[ProvisionalSDRow, ...]:
    destination = Path(path)
    destination.parent.mkdir(parents=True, exist_ok=True)
    rows = provisional_sd_rows_from_batch(batch)
    with destination.open("w", newline="", encoding="utf-8") as stream:
        stream.write("%Synthetic OpenBCI SD Card = true\n")
        stream.write(f"%SD Format = {PROVISIONAL_SD_FORMAT_VERSION}\n")
        stream.write("%Hardware Interface Status = provisional\n")
        stream.write(f"%Marker Transport = {batch.marker_transport_model_version}\n")
        writer = csv.writer(stream, lineterminator="\n")
        writer.writerow(PROVISIONAL_SD_COLUMNS)
        for row in rows:
            writer.writerow(
                (
                    row.frame_index,
                    row.package_counter,
                    *(format(value, ".17g") for value in row.channel_values_uv),
                    *row.raw_aux_bytes,
                )
            )

    if truth_sidecar_path is not None:
        write_emulator_truth_sidecar(truth_sidecar_path, batch)
    return rows


def write_emulator_truth_sidecar(path: Path, batch: AuthoritativeFrameBatch) -> None:
    truth_path = Path(path)
    truth_path.parent.mkdir(parents=True, exist_ok=True)
    expected = [
        {
            "marker_byte": marker.marker_byte,
            "command_ordinal": marker.command_ordinal,
            "frame_index": marker.consumed_frame_index,
        }
        for marker in batch.marker_frames
        if marker.marker_byte != 0
    ]
    payload = {
        "truth_schema": "phase3a_emulator_marker_truth_v1",
        "hardware_interface_status": "provisional",
        "authoritative_model_version": batch.model_version,
        "marker_transport_model_version": batch.marker_transport_model_version,
        "clock": {
            "sample_rate_hz": batch.sample_rate_hz,
            "start_frame_index": batch.start_index,
            "frame_time_rule": "frame_index / sample_rate_hz",
        },
        "expected_marker_mapping": expected,
    }
    truth_path.write_text(
        json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )


def parse_provisional_sd_file(path: Path) -> tuple[ProvisionalSDRow, ...]:
    """Parse rows using only the SD file; no emulator sidecar is consulted."""

    source = Path(path)
    data_lines = [
        line for line in source.read_text(encoding="utf-8").splitlines() if not line.startswith("%")
    ]
    reader = csv.DictReader(data_lines)
    if tuple(reader.fieldnames or ()) != PROVISIONAL_SD_COLUMNS:
        raise ValueError("Unsupported provisional Phase 3A SD columns")
    rows: list[ProvisionalSDRow] = []
    for raw in reader:
        rows.append(
            ProvisionalSDRow(
                frame_index=int(raw["sample_index"]),
                package_counter=int(raw["package_counter"]),
                channel_values_uv=tuple(
                    float(raw[name]) for name in PROVISIONAL_SD_CHANNEL_NAMES
                ),
                raw_aux_bytes=tuple(
                    int(raw[name]) for name in PROVISIONAL_SD_AUX_COLUMN_NAMES
                ),
            )
        )
    return tuple(rows)


def sd_marker_frame_lookup(rows: Iterable[SDMarkerRow]) -> dict[tuple[int, int], int]:
    return {
        (int(row.marker_byte), int(row.frame_index)): int(row.frame_index)
        for row in rows
        if int(row.marker_byte) != 0
    }


def normalize_provisional_sd_events(
    rows: Iterable[ProvisionalSDRow],
    *,
    marker_aux_index: int = 0,
    transmission_attempt_by_frame_index: dict[int, int] | None = None,
) -> NormalizationResult:
    """Extract provisional raw AUX markers before normalized-event decoding."""

    from emulators.semantic_event_normalization import (
        MarkerByteObservation,
        SourcePath,
        normalize_marker_observations,
    )

    if not 0 <= int(marker_aux_index) < RAW_AUX_BYTE_COUNT:
        raise ValueError("marker_aux_index is outside the six-byte AUX region")
    attempts = transmission_attempt_by_frame_index or {}
    observations = tuple(
        MarkerByteObservation(
            marker_byte=row.raw_aux_bytes[int(marker_aux_index)],
            source_path=SourcePath.SD,
            source_position=int(row.frame_index),
            sd_sample_index=int(row.frame_index),
            transmission_attempt=attempts.get(int(row.frame_index)),
        )
        for row in rows
    )
    return normalize_marker_observations(observations)


__all__ = [
    "PROVISIONAL_SD_FORMAT_VERSION",
    "PROVISIONAL_SD_AUX_COLUMN_NAMES",
    "PROVISIONAL_SD_CHANNEL_NAMES",
    "PROVISIONAL_SD_COLUMNS",
    "ProvisionalSDRow",
    "provisional_sd_rows_from_batch",
    "write_provisional_sd_file",
    "write_emulator_truth_sidecar",
    "parse_provisional_sd_file",
    "sd_marker_frame_lookup",
    "normalize_provisional_sd_events",
]
