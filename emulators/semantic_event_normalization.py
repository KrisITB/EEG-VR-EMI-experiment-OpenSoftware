"""Provenance-aware semantic events for SD-to-host alignment.

Raw AUX selection belongs to source adapters.  This module accepts only an
ordered marker-byte observation stream and emits decoded semantic events with
source positions.  The alignment implementation therefore never needs to know
which firmware byte carried a marker.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, replace
from enum import Enum
from typing import Iterable

from emulators.semantic_marker_codec import (
    DecodeDiagnostic,
    DecodeDiagnosticKind,
    FrameType,
    SEMANTIC_MARKER_PROTOCOL_VERSION,
    decode_marker_bytes,
    encode_frame,
)


NORMALIZED_SEMANTIC_EVENT_SCHEMA = "experiment1_normalized_semantic_event_v1"
START_DELIMITER_ANCHOR_POLICY = "semantic_frame_start_delimiter"


class SourcePath(str, Enum):
    SD = "sd"
    WIRELESS = "wireless"


class DuplicateStatus(str, Enum):
    UNIQUE = "unique"
    IDENTICAL_DUPLICATE = "identical_duplicate"


class ConflictStatus(str, Enum):
    NONE = "none"
    HARD_CONFLICT = "hard_conflict"


@dataclass(frozen=True)
class MarkerByteObservation:
    """One marker byte plus source provenance, after raw AUX extraction."""

    marker_byte: int
    source_path: SourcePath
    source_position: int
    sd_sample_index: int | None = None
    wireless_packet_index: int | None = None
    wireless_package_counter: int | None = None
    host_observation_time: float | None = None
    host_clock_domain: str | None = None
    transmission_attempt: int | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "source_path", SourcePath(self.source_path))
        if not 0 <= int(self.marker_byte) <= 255:
            raise ValueError("marker_byte must be an unsigned byte")
        if int(self.source_position) < 0:
            raise ValueError("source_position must be nonnegative")
        if self.source_path is SourcePath.SD:
            if self.sd_sample_index is None or int(self.sd_sample_index) < 0:
                raise ValueError("An SD marker observation requires a nonnegative sample index")
        if self.source_path is SourcePath.WIRELESS:
            if self.wireless_packet_index is None or int(self.wireless_packet_index) < 0:
                raise ValueError("A wireless observation requires a nonnegative packet index")
            if self.wireless_package_counter is None or not 0 <= int(
                self.wireless_package_counter
            ) <= 255:
                raise ValueError("A wireless observation requires an unsigned package counter")
            if self.host_observation_time is not None and not math.isfinite(
                float(self.host_observation_time)
            ):
                raise ValueError("host_observation_time must be finite")
        if self.transmission_attempt is not None and int(self.transmission_attempt) < 1:
            raise ValueError("transmission_attempt must be positive")


@dataclass(frozen=True)
class NormalizedDecodedEvent:
    protocol_version: int
    frame_type: FrameType
    semantic_event_id: int
    logical_payload: bytes
    source_path: SourcePath
    sd_sample_index: int | None = None
    wireless_packet_index: int | None = None
    wireless_package_counter: int | None = None
    host_observation_time: float | None = None
    host_clock_domain: str | None = None
    checksum_valid: bool = True
    duplicate_status: DuplicateStatus = DuplicateStatus.UNIQUE
    conflict_status: ConflictStatus = ConflictStatus.NONE
    transmission_attempt: int = 1
    frame_start_offset: int = 0
    frame_end_offset: int = 0
    frame_completion_time: float | None = None
    encoded_duration_seconds: float | None = None
    anchor_policy: str = START_DELIMITER_ANCHOR_POLICY
    schema_version: str = NORMALIZED_SEMANTIC_EVENT_SCHEMA

    def __post_init__(self) -> None:
        object.__setattr__(self, "frame_type", FrameType(self.frame_type))
        object.__setattr__(self, "source_path", SourcePath(self.source_path))
        object.__setattr__(self, "logical_payload", bytes(self.logical_payload))
        object.__setattr__(self, "duplicate_status", DuplicateStatus(self.duplicate_status))
        object.__setattr__(self, "conflict_status", ConflictStatus(self.conflict_status))
        if int(self.transmission_attempt) < 1:
            raise ValueError("transmission_attempt must be positive")
        if self.anchor_policy != START_DELIMITER_ANCHOR_POLICY:
            raise ValueError("Phase 4B requires start-delimiter anchoring")
        if self.source_path is SourcePath.SD and self.sd_sample_index is None:
            raise ValueError("An SD event requires sd_sample_index")
        if self.source_path is SourcePath.WIRELESS:
            if self.wireless_packet_index is None:
                raise ValueError("A wireless event requires wireless_packet_index")
            if self.wireless_package_counter is None:
                raise ValueError("A wireless event requires wireless_package_counter")
        for value, label in (
            (self.host_observation_time, "host_observation_time"),
            (self.frame_completion_time, "frame_completion_time"),
            (self.encoded_duration_seconds, "encoded_duration_seconds"),
        ):
            if value is not None and not math.isfinite(float(value)):
                raise ValueError(f"{label} must be finite")

    @property
    def identity_key(self) -> tuple[int, int, int]:
        return (
            int(self.protocol_version),
            int(self.frame_type),
            int(self.semantic_event_id),
        )

    def to_dict(self) -> dict:
        return {
            "schema_version": self.schema_version,
            "protocol_version": self.protocol_version,
            "frame_type": self.frame_type.name.lower(),
            "semantic_event_id": self.semantic_event_id,
            "logical_payload_hex": self.logical_payload.hex(),
            "source_path": self.source_path.value,
            "sd_sample_index": self.sd_sample_index,
            "wireless_packet_index": self.wireless_packet_index,
            "wireless_package_counter": self.wireless_package_counter,
            "host_observation_time": self.host_observation_time,
            "host_clock_domain": self.host_clock_domain,
            "checksum_valid": self.checksum_valid,
            "duplicate_status": self.duplicate_status.value,
            "conflict_status": self.conflict_status.value,
            "transmission_attempt": self.transmission_attempt,
            "frame_start_offset": self.frame_start_offset,
            "frame_end_offset": self.frame_end_offset,
            "frame_completion_time": self.frame_completion_time,
            "encoded_duration_seconds": self.encoded_duration_seconds,
            "anchor_policy": self.anchor_policy,
        }


@dataclass(frozen=True)
class NormalizedDecodeDiagnostic:
    kind: DecodeDiagnosticKind
    source_path: SourcePath
    marker_offset: int
    source_position: int | None
    sd_sample_index: int | None
    wireless_packet_index: int | None
    detail: str

    def to_dict(self) -> dict:
        return {
            "kind": self.kind.value,
            "source_path": self.source_path.value,
            "marker_offset": self.marker_offset,
            "source_position": self.source_position,
            "sd_sample_index": self.sd_sample_index,
            "wireless_packet_index": self.wireless_packet_index,
            "detail": self.detail,
        }


@dataclass(frozen=True)
class NormalizationResult:
    events: tuple[NormalizedDecodedEvent, ...]
    diagnostics: tuple[NormalizedDecodeDiagnostic, ...]

    def to_dict(self) -> dict:
        return {
            "events": [event.to_dict() for event in self.events],
            "diagnostics": [diagnostic.to_dict() for diagnostic in self.diagnostics],
        }


def _diagnostic_with_provenance(
    diagnostic: DecodeDiagnostic,
    observations: tuple[MarkerByteObservation, ...],
    source_path: SourcePath,
) -> NormalizedDecodeDiagnostic:
    observation = (
        observations[diagnostic.marker_offset]
        if 0 <= diagnostic.marker_offset < len(observations)
        else None
    )
    return NormalizedDecodeDiagnostic(
        kind=diagnostic.kind,
        source_path=source_path,
        marker_offset=diagnostic.marker_offset,
        source_position=(observation.source_position if observation else None),
        sd_sample_index=(observation.sd_sample_index if observation else None),
        wireless_packet_index=(
            observation.wireless_packet_index if observation else None
        ),
        detail=diagnostic.detail,
    )


def _dropped_byte_diagnostics(
    marker_stream: bytes,
    covered: list[bool],
    ordered: tuple[MarkerByteObservation, ...],
    source_path: SourcePath,
) -> tuple[NormalizedDecodeDiagnostic, ...]:
    """name every run of marker bytes that no valid frame accounts.

    A short or corrupt frame is never lost silently: each contiguous run of
    non-zero marker bytes outside every decoded frame is reported with its
    first row, byte count and the number of frame starts it swallowed.
    """

    from emulators.semantic_marker_codec import _ENCODED_START

    found: list[NormalizedDecodeDiagnostic] = []
    position = 0
    while position < len(marker_stream):
        if covered[position]:
            position += 1
            continue
        end = position
        while end < len(marker_stream) and not covered[end]:
            end += 1
        run = marker_stream[position:end]
        starts = sum(
            1 for index in range(len(run) - 1) if run[index : index + 2] == _ENCODED_START
        )
        first = ordered[position]
        last = ordered[end - 1]
        found.append(
            NormalizedDecodeDiagnostic(
                kind=DecodeDiagnosticKind.DROPPED_MARKER_BYTES,
                source_path=source_path,
                marker_offset=position,
                source_position=first.source_position,
                sd_sample_index=first.sd_sample_index,
                wireless_packet_index=first.wireless_packet_index,
                detail=(
                    f"short or dropped frame: {len(run)} marker bytes outside any valid "
                    f"frame, rows/positions {first.source_position}-{last.source_position}, "
                    f"{starts} frame start(s) dropped"
                ),
            )
        )
        position = end
    return tuple(found)


def normalize_marker_observations(
    observations: Iterable[MarkerByteObservation],
    *,
    expected_protocol_version: int = SEMANTIC_MARKER_PROTOCOL_VERSION,
) -> NormalizationResult:
    """Decode one source stream and anchor valid events at start delimiters."""

    ordered = tuple(
        sorted(
            (value for value in observations if int(value.marker_byte) != 0),
            key=lambda value: value.source_position,
        )
    )
    if not ordered:
        return NormalizationResult((), ())
    source_paths = {value.source_path for value in ordered}
    if len(source_paths) != 1:
        raise ValueError("Marker normalization accepts exactly one source path")
    if len({value.source_position for value in ordered}) != len(ordered):
        raise ValueError("Marker source positions must be unique")
    source_path = next(iter(source_paths))
    marker_stream = bytes(value.marker_byte for value in ordered)
    decoded = decode_marker_bytes(
        marker_stream, expected_protocol_version=expected_protocol_version
    )
    diagnostics = tuple(
        _diagnostic_with_provenance(value, ordered, source_path)
        for value in decoded.diagnostics
    )

    events: list[NormalizedDecodedEvent] = []
    covered = [False] * len(marker_stream)
    search_offset = 0
    occurrence_counts: dict[tuple[int, int, int], int] = {}
    for frame in decoded.frames:
        # Phase 4B is v2-only, so every accepted frame has a current encoding.
        encoded = encode_frame(frame).marker_bytes
        marker_offset = marker_stream.find(encoded, search_offset)
        if marker_offset < 0:
            raise RuntimeError("Decoded semantic frame provenance could not be located")
        end_offset = marker_offset + len(encoded) - 1
        # NOTE: for a short frame recovered by the resync, the encoded
        # frame is longer than the bytes that were on the card, so ``end_offset``
        # (and hence frame_end_offset / frame_completion_time below) is taken
        # from the NEXT frame's first byte, not from the frame's own last byte.
        start = ordered[marker_offset]
        end = ordered[end_offset]
        key = frame.identity_key
        occurrence_counts[key] = occurrence_counts.get(key, 0) + 1
        attempt = start.transmission_attempt or occurrence_counts[key]
        completion_time = end.host_observation_time
        encoded_duration = (
            completion_time - start.host_observation_time
            if completion_time is not None and start.host_observation_time is not None
            else None
        )
        events.append(
            NormalizedDecodedEvent(
                protocol_version=frame.protocol_version,
                frame_type=frame.frame_type,
                semantic_event_id=frame.semantic_event_id,
                logical_payload=frame.payload,
                source_path=source_path,
                sd_sample_index=start.sd_sample_index,
                wireless_packet_index=start.wireless_packet_index,
                wireless_package_counter=start.wireless_package_counter,
                host_observation_time=start.host_observation_time,
                host_clock_domain=start.host_clock_domain,
                checksum_valid=True,
                transmission_attempt=attempt,
                frame_start_offset=start.source_position,
                frame_end_offset=end.source_position,
                frame_completion_time=completion_time,
                encoded_duration_seconds=encoded_duration,
            )
        )
        for position in range(marker_offset, marker_offset + len(encoded)):
            covered[position] = True
        # -1: a frame one byte short shares its last byte with the next start.
        search_offset = marker_offset + len(encoded) - 1

    diagnostics = (
        *diagnostics,
        *_dropped_byte_diagnostics(marker_stream, covered, ordered, source_path),
    )

    groups: dict[tuple[int, int, int], list[int]] = {}
    for index, event in enumerate(events):
        groups.setdefault(event.identity_key, []).append(index)
    for indices in groups.values():
        payloads = {events[index].logical_payload for index in indices}
        conflict = len(payloads) > 1
        duplicate = len(indices) > 1 and not conflict
        for index in indices:
            events[index] = replace(
                events[index],
                duplicate_status=(
                    DuplicateStatus.IDENTICAL_DUPLICATE
                    if duplicate
                    else DuplicateStatus.UNIQUE
                ),
                conflict_status=(
                    ConflictStatus.HARD_CONFLICT if conflict else ConflictStatus.NONE
                ),
            )
    return NormalizationResult(tuple(events), diagnostics)


def normalize_marker_observation_chunks(
    chunks: Iterable[Iterable[MarkerByteObservation]],
    *,
    expected_protocol_version: int = SEMANTIC_MARKER_PROTOCOL_VERSION,
) -> NormalizationResult:
    """Normalize chunked input identically to a single batch request."""

    return normalize_marker_observations(
        (observation for chunk in chunks for observation in chunk),
        expected_protocol_version=expected_protocol_version,
    )


__all__ = [
    "NORMALIZED_SEMANTIC_EVENT_SCHEMA",
    "START_DELIMITER_ANCHOR_POLICY",
    "SourcePath",
    "DuplicateStatus",
    "ConflictStatus",
    "MarkerByteObservation",
    "NormalizedDecodedEvent",
    "NormalizedDecodeDiagnostic",
    "NormalizationResult",
    "normalize_marker_observations",
    "normalize_marker_observation_chunks",
]
