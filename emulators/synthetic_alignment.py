"""Deterministic Phase 4B alignment scenarios and separate source truth.

Production alignment never imports this module and never consumes
``SyntheticAlignmentTruth``.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable

from emulators.run_signature_matching import HostRunMarkerManifest
from emulators.semantic_event_normalization import (
    NormalizedDecodedEvent,
    SourcePath,
)
from emulators.semantic_marker_codec import (
    FrameType,
    build_condition_payload,
)


SYNTHETIC_ALIGNMENT_TRUTH_SCHEMA = "phase4b_synthetic_alignment_truth_v1"


@dataclass(frozen=True)
class SyntheticAlignmentTruth:
    true_clock_offset_seconds: float
    fixed_delivery_latency_seconds: float
    true_observed_intercept_seconds: float
    true_board_drift_ppm: float
    true_host_seconds_per_sd_sample: float
    true_marker_production_indices: tuple[int, ...]
    delivery_jitter_seconds: tuple[float, ...]
    truth_schema: str = SYNTHETIC_ALIGNMENT_TRUTH_SCHEMA


@dataclass(frozen=True)
class SyntheticAlignmentCase:
    production_events: tuple[NormalizedDecodedEvent, ...]
    truth: SyntheticAlignmentTruth


def _payload(
    manifest: HostRunMarkerManifest,
    frame_type: FrameType,
    event_id: int,
    event_ordinal: int,
) -> bytes:
    if frame_type in (FrameType.RUN_START, FrameType.RUN_END):
        return manifest.compact_run_tag
    return build_condition_payload(
        condition_code=(event_ordinal + 1) % 256,
        sequence_index=event_ordinal,
        permutation_index=event_ordinal,
        position_within_permutation=0,
    )


def build_synthetic_alignment_case(
    manifest: HostRunMarkerManifest,
    *,
    sd_sample_indices: Iterable[int],
    true_clock_offset_seconds: float = 0.0,
    fixed_delivery_latency_seconds: float = 0.0,
    true_board_drift_ppm: float = 0.0,
    delivery_jitter_seconds: Iterable[float] = (),
    host_clock_domain: str = "synthetic_host_clock",
) -> SyntheticAlignmentCase:
    """Create production-like normalized inputs plus an independent truth value."""

    indices = tuple(int(value) for value in sd_sample_indices)
    if len(indices) != len(manifest.semantic_event_ids):
        raise ValueError("One SD sample index is required for every manifest event")
    if len(manifest.expected_frame_sequence) != len(manifest.semantic_event_ids):
        raise ValueError("Synthetic manifests require one frame type per event ID")
    jitter_values = tuple(float(value) for value in delivery_jitter_seconds)
    if not jitter_values:
        jitter_values = (0.0,) * len(indices)
    if len(jitter_values) != len(indices):
        raise ValueError("One deterministic jitter value is required per event")
    effective_rate = 250.0 * (1.0 + float(true_board_drift_ppm) * 1e-6)
    if effective_rate <= 0.0:
        raise ValueError("Synthetic effective board rate must be positive")
    slope = 1.0 / effective_rate
    observed_intercept = (
        float(true_clock_offset_seconds) + float(fixed_delivery_latency_seconds)
    )
    events: list[NormalizedDecodedEvent] = []
    for ordinal, (event_id, frame_type, index, jitter) in enumerate(
        zip(
            manifest.semantic_event_ids,
            manifest.expected_frame_sequence,
            indices,
            jitter_values,
        )
    ):
        payload = _payload(manifest, frame_type, event_id, ordinal)
        host_time = observed_intercept + slope * index + jitter
        common = dict(
            protocol_version=manifest.protocol_version,
            frame_type=frame_type,
            semantic_event_id=event_id,
            logical_payload=payload,
            transmission_attempt=1,
            frame_start_offset=index,
            frame_end_offset=index + 33,
        )
        events.append(
            NormalizedDecodedEvent(
                **common,
                source_path=SourcePath.SD,
                sd_sample_index=index,
            )
        )
        events.append(
            NormalizedDecodedEvent(
                **common,
                source_path=SourcePath.WIRELESS,
                wireless_packet_index=index,
                wireless_package_counter=index % 256,
                host_observation_time=host_time,
                host_clock_domain=host_clock_domain,
                frame_completion_time=host_time + 0.660,
                encoded_duration_seconds=0.660,
            )
        )
    return SyntheticAlignmentCase(
        production_events=tuple(events),
        truth=SyntheticAlignmentTruth(
            true_clock_offset_seconds=float(true_clock_offset_seconds),
            fixed_delivery_latency_seconds=float(fixed_delivery_latency_seconds),
            true_observed_intercept_seconds=observed_intercept,
            true_board_drift_ppm=float(true_board_drift_ppm),
            true_host_seconds_per_sd_sample=slope,
            true_marker_production_indices=indices,
            delivery_jitter_seconds=jitter_values,
        ),
    )


__all__ = [
    "SYNTHETIC_ALIGNMENT_TRUTH_SCHEMA",
    "SyntheticAlignmentTruth",
    "SyntheticAlignmentCase",
    "build_synthetic_alignment_case",
]
