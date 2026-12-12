"""Complete-frame scheduling over the Phase 3A one-byte marker latch."""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Protocol

from emulators.marker_transport import CONFIGURED_INTER_BYTE_SPACING_S
from emulators.semantic_marker_codec import (
    EncodedSemanticFrame,
    FrameType,
    SemanticMarkerFrame,
    encode_frame,
)


SEMANTIC_TRANSMISSION_MODEL_VERSION = "experiment1_complete_frame_transport_v2"


@dataclass(frozen=True)
class SemanticTransmissionTiming:
    authoritative_sample_rate_hz: float = 250.0
    inter_byte_interval_s: float = CONFIGURED_INTER_BYTE_SPACING_S
    repetition_delay_s: float = 0.100
    maximum_complete_attempts: int = 2
    allowed_stabilization_intervals: tuple[tuple[FrameType, float], ...] = (
        (FrameType.RUN_START, 2.0),
        (FrameType.RUN_END, 2.0),
        (FrameType.CONDITION_ONSET, 2.0),
        (FrameType.PERMUTATION_ONSET, 2.0),
    )

    def __post_init__(self) -> None:
        if self.authoritative_sample_rate_hz != 250.0:
            raise ValueError("Semantic marker scheduling must use the 250-SPS timeline")
        if self.inter_byte_interval_s <= 0.0 or self.repetition_delay_s < 0.0:
            raise ValueError("Transmission intervals must be nonnegative")
        if self.maximum_complete_attempts != 2:
            raise ValueError("Phase 3B permits one original and one complete-frame resend")
        interval_frames = self.inter_byte_interval_s * self.authoritative_sample_rate_hz
        if not interval_frames.is_integer():
            raise ValueError("inter-byte interval must align to an authoritative frame")

    @property
    def inter_byte_interval_frames(self) -> int:
        return int(self.inter_byte_interval_s * self.authoritative_sample_rate_hz)

    @property
    def repetition_delay_frames(self) -> int:
        return int(round(self.repetition_delay_s * self.authoritative_sample_rate_hz))

    def allowed_interval(self, frame_type: FrameType) -> float:
        values = dict(self.allowed_stabilization_intervals)
        return float(values[FrameType(frame_type)])

    def with_allowed_interval(
        self, frame_type: FrameType, interval_s: float
    ) -> "SemanticTransmissionTiming":
        values = dict(self.allowed_stabilization_intervals)
        values[FrameType(frame_type)] = float(interval_s)
        ordered = tuple((kind, values[kind]) for kind, _ in self.allowed_stabilization_intervals)
        return replace(self, allowed_stabilization_intervals=ordered)


DEFAULT_SEMANTIC_TRANSMISSION_TIMING = SemanticTransmissionTiming()


@dataclass(frozen=True)
class SemanticFrameTiming:
    frame_type: FrameType
    logical_payload_length: int
    encoded_byte_count: int
    inter_byte_interval_s: float
    complete_transmission_duration_s: float
    repetition_delay_s: float
    maximum_retry_duration_s: float
    total_stabilization_budget_use_s: float
    allowed_stabilization_interval_s: float


@dataclass(frozen=True)
class ScheduledMarkerByte:
    byte_ordinal: int
    marker_byte: int
    authoritative_frame_index: int


@dataclass(frozen=True)
class CompleteFrameAttempt:
    model_version: str
    frame: SemanticMarkerFrame
    encoded_frame: EncodedSemanticFrame
    attempt_number: int
    scheduled_bytes: tuple[ScheduledMarkerByte, ...]
    byte_observation_status: tuple[str, ...]
    wireless_frame_observed: bool | None = None

    def __post_init__(self) -> None:
        if len(self.scheduled_bytes) != len(self.encoded_frame.marker_bytes):
            raise ValueError("Every encoded byte must be scheduled exactly once per attempt")
        if len(self.byte_observation_status) != len(self.scheduled_bytes):
            raise ValueError("Byte observation status must cover the complete attempt")

    def with_marker_bytes(self, marker_bytes: bytes) -> "CompleteFrameAttempt":
        """Test/capture adapter for a received corrupt complete attempt."""

        values = bytes(marker_bytes)
        if len(values) != len(self.scheduled_bytes):
            raise ValueError("Replacement capture must preserve complete-frame length")
        encoded = replace(self.encoded_frame, marker_bytes=values)
        scheduled = tuple(
            replace(item, marker_byte=values[item.byte_ordinal])
            for item in self.scheduled_bytes
        )
        return replace(self, encoded_frame=encoded, scheduled_bytes=scheduled)

    def record_wireless_observation(
        self, observed_marker_bytes: bytes
    ) -> "CompleteFrameAttempt":
        observed = bytes(observed_marker_bytes)
        statuses = tuple(
            "observed"
            if ordinal < len(observed) and observed[ordinal] == scheduled.marker_byte
            else "missing_or_different"
            for ordinal, scheduled in enumerate(self.scheduled_bytes)
        )
        return replace(
            self,
            byte_observation_status=statuses,
            wireless_frame_observed=(observed == self.encoded_frame.marker_bytes),
        )


class Phase3AMarkerBoard(Protocol):
    def queue_marker_byte(self, marker_byte: int, *, scheduled_frame_index: int): ...

    def generate_authoritative_batch(self, *, start_index: int, frame_count: int): ...


def calculate_frame_timing(
    frame: SemanticMarkerFrame,
    *,
    timing: SemanticTransmissionTiming = DEFAULT_SEMANTIC_TRANSMISSION_TIMING,
) -> SemanticFrameTiming:
    encoded = encode_frame(frame)
    duration = max(0, encoded.encoded_byte_count - 1) * timing.inter_byte_interval_s
    maximum_retry_duration = (
        duration * timing.maximum_complete_attempts
        + timing.repetition_delay_s * (timing.maximum_complete_attempts - 1)
    )
    allowed = timing.allowed_interval(frame.frame_type)
    result = SemanticFrameTiming(
        frame_type=frame.frame_type,
        logical_payload_length=len(frame.payload),
        encoded_byte_count=encoded.encoded_byte_count,
        inter_byte_interval_s=timing.inter_byte_interval_s,
        complete_transmission_duration_s=duration,
        repetition_delay_s=timing.repetition_delay_s,
        maximum_retry_duration_s=maximum_retry_duration,
        total_stabilization_budget_use_s=maximum_retry_duration,
        allowed_stabilization_interval_s=allowed,
    )
    if result.total_stabilization_budget_use_s > allowed:
        raise ValueError(
            f"Worst-case complete-frame resend exceeds the {allowed:.3f}s stabilization interval"
        )
    return result


def plan_complete_frame(
    frame: SemanticMarkerFrame,
    *,
    start_frame_index: int,
    attempt_number: int = 1,
    timing: SemanticTransmissionTiming = DEFAULT_SEMANTIC_TRANSMISSION_TIMING,
) -> CompleteFrameAttempt:
    if not isinstance(start_frame_index, int) or start_frame_index < 0:
        raise ValueError("start_frame_index must be a nonnegative integer")
    if attempt_number not in (1, 2):
        raise ValueError("Only an original and one complete-frame resend are supported")
    calculate_frame_timing(frame, timing=timing)
    encoded = encode_frame(frame)
    scheduled = tuple(
        ScheduledMarkerByte(
            byte_ordinal=ordinal,
            marker_byte=value,
            authoritative_frame_index=(
                start_frame_index + ordinal * timing.inter_byte_interval_frames
            ),
        )
        for ordinal, value in enumerate(encoded.marker_bytes)
    )
    return CompleteFrameAttempt(
        model_version=SEMANTIC_TRANSMISSION_MODEL_VERSION,
        frame=frame,
        encoded_frame=encoded,
        attempt_number=attempt_number,
        scheduled_bytes=scheduled,
        byte_observation_status=("not_observed",) * len(scheduled),
    )


def plan_complete_frame_resend(
    original: CompleteFrameAttempt,
    *,
    start_frame_index: int,
    timing: SemanticTransmissionTiming = DEFAULT_SEMANTIC_TRANSMISSION_TIMING,
) -> CompleteFrameAttempt:
    if original.attempt_number != 1:
        raise ValueError("Only the original complete frame may trigger a resend")
    return plan_complete_frame(
        original.frame,
        start_frame_index=start_frame_index,
        attempt_number=2,
        timing=timing,
    )


def plan_resend_if_unobserved(
    original: CompleteFrameAttempt,
    *,
    timing: SemanticTransmissionTiming = DEFAULT_SEMANTIC_TRANSMISSION_TIMING,
) -> CompleteFrameAttempt | None:
    """Plan one whole-frame resend only after recording original observation."""

    if original.wireless_frame_observed is None:
        raise ValueError("Original attempt observation status must be recorded first")
    if original.wireless_frame_observed:
        return None
    start_frame_index = (
        original.scheduled_bytes[-1].authoritative_frame_index
        + timing.repetition_delay_frames
    )
    return plan_complete_frame_resend(
        original, start_frame_index=start_frame_index, timing=timing
    )


def apply_complete_frame_attempt(
    board: Phase3AMarkerBoard, attempt: CompleteFrameAttempt
) -> None:
    """Issue each byte once and let its scheduled authoritative frame consume it."""

    for scheduled in attempt.scheduled_bytes:
        board.queue_marker_byte(
            scheduled.marker_byte,
            scheduled_frame_index=scheduled.authoritative_frame_index,
        )
        board.generate_authoritative_batch(
            start_index=scheduled.authoritative_frame_index,
            frame_count=1,
        )


__all__ = [
    "SEMANTIC_TRANSMISSION_MODEL_VERSION",
    "SemanticTransmissionTiming",
    "DEFAULT_SEMANTIC_TRANSMISSION_TIMING",
    "SemanticFrameTiming",
    "ScheduledMarkerByte",
    "CompleteFrameAttempt",
    "calculate_frame_timing",
    "plan_complete_frame",
    "plan_complete_frame_resend",
    "plan_resend_if_unobserved",
    "apply_complete_frame_attempt",
]
