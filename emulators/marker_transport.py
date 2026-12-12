"""Provisional one-byte board-marker transport for Experiment 1 technical work.

Nothing in this module claims confirmed Cyton/Daisy firmware behaviour.  It
models only the Phase 3A assumptions needed to place one marker byte on the
authoritative 250-SPS timeline and trace that byte through SD and wireless
representations.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any


MARKER_TRANSPORT_MODEL_VERSION = "cyton_marker_raw_aux6_provisional_v3"
MARKER_MODE_COMMAND = "/4"
MARKER_BYTE_COMMAND_PREFIX = "`"
MARKER_BYTE_INDEX = 0
RAW_AUX_BYTE_COUNT = 6
MARKER_RESET_BYTE = 0
CONFIGURED_INTER_BYTE_SPACING_S = 0.020
CONFIGURED_INTER_BYTE_SPACING_FRAMES = 5
ASSUMED_MARKER_MODE_SETTLE_FRAMES = 1
FIRMWARE_CONFIRMATION_REQUIRED = (
    "The installed firmware accepts /4 as the Marker mode command.",
    "Marker mode disables accelerometer semantics and assigns the marker to AUX byte index 0.",
    "The raw AUX region has six bytes and unused bytes are zero.",
    "The firmware has one pending marker byte and a later unconsumed command overwrites it.",
    "The pending byte is consumed by exactly the next 250-SPS authoritative frame and then resets to zero.",
    "The same authoritative AUX marker is retained in the corresponding SD row and wireless production packet.",
    "A wireless packet exposes the AUX value of its production frame rather than the other frame in its adjacent average.",
    "Package counters equal production frame indices modulo 256.",
    "Board timestamps identify production frames and delivery/host latency assumptions are valid.",
    "A 20-ms command interval and one-frame Marker mode settling are safe.",
    "The provisional six-byte AUX SD columns and package-counter column match installed-firmware output.",
)


@dataclass(frozen=True)
class ProvisionalMarkerTransportInterface:
    model_version: str = MARKER_TRANSPORT_MODEL_VERSION
    hardware_interface_status: str = "provisional"
    formal_acquisition_allowed: bool = False
    marker_mode_command: str = MARKER_MODE_COMMAND
    marker_byte_command_prefix: str = MARKER_BYTE_COMMAND_PREFIX
    marker_mode_state: str = "marker"
    accelerometer_semantics_in_marker_mode: str = "disabled"
    marker_byte_index: int = MARKER_BYTE_INDEX
    raw_aux_byte_count: int = RAW_AUX_BYTE_COUNT
    pending_latch_capacity_bytes: int = 1
    latch_consumption_timing: str = "next_authoritative_frame"
    marker_overwrite_behavior: str = "latest_unconsumed_byte_wins_with_diagnostic"
    configured_inter_byte_spacing_frames: int = CONFIGURED_INTER_BYTE_SPACING_FRAMES
    marker_mode_settle_frames: int = ASSUMED_MARKER_MODE_SETTLE_FRAMES
    authoritative_sample_rate_hz: float = 250.0
    authoritative_to_sd: str = "one_frame_to_one_row"
    authoritative_to_wireless: str = "production_frame_exposes_aux"

    def __post_init__(self) -> None:
        if self.hardware_interface_status != "provisional":
            raise ValueError("Phase 3A marker transport must remain provisional")
        if self.formal_acquisition_allowed:
            raise ValueError("Formal acquisition cannot be enabled in Phase 3A")
        if (
            self.marker_byte_index != MARKER_BYTE_INDEX
            or self.raw_aux_byte_count != RAW_AUX_BYTE_COUNT
        ):
            raise ValueError("The provisional transport requires marker byte 0 in six raw AUX bytes")
        if self.pending_latch_capacity_bytes != 1:
            raise ValueError("Phase 3A models a one-byte pending latch")
        if self.authoritative_sample_rate_hz != 250.0:
            raise ValueError("Marker transport must use the authoritative 250-SPS timeline")

    @property
    def configured_inter_byte_spacing_s(self) -> float:
        return self.configured_inter_byte_spacing_frames / self.authoritative_sample_rate_hz

    @property
    def assumed_marker_mode_settle_s(self) -> float:
        return self.marker_mode_settle_frames / self.authoritative_sample_rate_hz

    def to_metadata(self) -> dict:
        return {
            "model_version": self.model_version,
            "hardware_interface_status": self.hardware_interface_status,
            "formal_acquisition_allowed": self.formal_acquisition_allowed,
            "marker_mode_command": self.marker_mode_command,
            "marker_byte_command_prefix": self.marker_byte_command_prefix,
            "marker_mode_state": self.marker_mode_state,
            "accelerometer_semantics_in_marker_mode": self.accelerometer_semantics_in_marker_mode,
            "marker_byte_index": self.marker_byte_index,
            "raw_aux_byte_count": self.raw_aux_byte_count,
            "pending_latch_capacity_bytes": self.pending_latch_capacity_bytes,
            "latch_consumption_timing": self.latch_consumption_timing,
            "marker_overwrite_behavior": self.marker_overwrite_behavior,
            "configured_inter_byte_spacing_frames": self.configured_inter_byte_spacing_frames,
            "configured_inter_byte_spacing_s": self.configured_inter_byte_spacing_s,
            "marker_mode_settle_frames": self.marker_mode_settle_frames,
            "assumed_marker_mode_settle_s": self.assumed_marker_mode_settle_s,
            "authoritative_sample_rate_hz": self.authoritative_sample_rate_hz,
            "authoritative_to_sd": self.authoritative_to_sd,
            "authoritative_to_wireless": self.authoritative_to_wireless,
            "firmware_confirmation_required": list(FIRMWARE_CONFIRMATION_REQUIRED),
        }


@dataclass(frozen=True)
class MarkerModeState:
    marker_mode_enabled: bool
    accelerometer_aux_enabled: bool
    aux_semantics: tuple[str, ...]


@dataclass(frozen=True)
class MarkerFrameMetadata:
    marker_byte: int
    command_ordinal: int | None
    scheduled_frame_index: int | None
    consumed_frame_index: int | None
    marker_mode_enabled: bool

    @classmethod
    def empty(cls, frame_index: int, *, marker_mode_enabled: bool = False) -> "MarkerFrameMetadata":
        if frame_index < 0:
            raise ValueError("frame_index must be nonnegative")
        return cls(
            marker_byte=MARKER_RESET_BYTE,
            command_ordinal=None,
            scheduled_frame_index=None,
            consumed_frame_index=None,
            marker_mode_enabled=marker_mode_enabled,
        )

    @property
    def raw_aux_bytes(self) -> tuple[int, ...]:
        values = [0] * RAW_AUX_BYTE_COUNT
        values[MARKER_BYTE_INDEX] = self.marker_byte
        return tuple(values)


@dataclass(frozen=True)
class MarkerCommandResult:
    marker_byte: int
    command_ordinal: int
    scheduled_frame_index: int
    overwrote_command_ordinal: int | None
    unsafe_spacing: bool


@dataclass(frozen=True)
class MarkerOverwriteDiagnostic:
    overwritten_marker_byte: int
    overwritten_command_ordinal: int
    replacement_marker_byte: int
    replacement_command_ordinal: int
    scheduled_frame_index: int
    status: str = "overwritten_before_consumption"


@dataclass(frozen=True)
class HostMarkerObservation:
    marker_byte: int
    command_ordinal: int
    authoritative_frame_index: int
    expected_packet_group: Any
    wireless_packet_index: int
    wireless_packet_counter: int
    packet_production_timestamp_s: float
    packet_delivery_timestamp_s: float
    host_observation_timestamp_s: float | None
    sd_decoded_frame_index: int | None = None
    status: str = "observed"
    dropped: bool = False
    overwritten: bool = False
    duplicated: bool = False
    missing: bool = False

    def with_sd_decoded_frame_index(self, frame_index: int | None) -> "HostMarkerObservation":
        return replace(self, sd_decoded_frame_index=frame_index)


@dataclass(frozen=True)
class MarkerTransportCapture:
    source_path: Path
    raw_bytes: bytes
    synthetic_payload: dict | None


@dataclass(frozen=True)
class _PendingMarker:
    marker_byte: int
    command_ordinal: int
    scheduled_frame_index: int


class MarkerLatchTimeline:
    """Index-addressable model of a provisional one-byte marker latch."""

    def __init__(
        self, descriptor: ProvisionalMarkerTransportInterface | None = None
    ) -> None:
        self.descriptor = descriptor or ProvisionalMarkerTransportInterface()
        self._marker_mode_enabled = False
        self._pending: _PendingMarker | None = None
        self._next_command_ordinal = 1
        self._frames: dict[int, MarkerFrameMetadata] = {}
        self._overwrite_diagnostics: list[MarkerOverwriteDiagnostic] = []

    @property
    def marker_mode_enabled(self) -> bool:
        return self._marker_mode_enabled

    @property
    def pending_marker_byte(self) -> int:
        return self._pending.marker_byte if self._pending is not None else MARKER_RESET_BYTE

    @property
    def overwrite_diagnostics(self) -> tuple[MarkerOverwriteDiagnostic, ...]:
        return tuple(self._overwrite_diagnostics)

    def enter_marker_mode(self) -> MarkerModeState:
        self._marker_mode_enabled = True
        return MarkerModeState(
            marker_mode_enabled=True,
            accelerometer_aux_enabled=False,
            aux_semantics=("marker_byte",) + ("reserved_zero",) * (
                RAW_AUX_BYTE_COUNT - 1
            ),
        )

    def queue_marker(
        self, marker_byte: int, *, scheduled_frame_index: int
    ) -> MarkerCommandResult:
        if not self._marker_mode_enabled:
            raise RuntimeError("Marker mode must be enabled before queuing a marker byte")
        if not isinstance(marker_byte, int) or isinstance(marker_byte, bool):
            raise TypeError("marker_byte must be an integer")
        if not 1 <= marker_byte <= 255:
            raise ValueError("marker_byte must be in the nonzero unsigned-byte range")
        if (
            not isinstance(scheduled_frame_index, int)
            or isinstance(scheduled_frame_index, bool)
            or scheduled_frame_index < 0
        ):
            raise ValueError("scheduled_frame_index must be a nonnegative integer")

        ordinal = self._next_command_ordinal
        self._next_command_ordinal += 1
        overwritten = self._pending
        if overwritten is not None:
            self._frames.pop(overwritten.scheduled_frame_index, None)
            self._overwrite_diagnostics.append(
                MarkerOverwriteDiagnostic(
                    overwritten_marker_byte=overwritten.marker_byte,
                    overwritten_command_ordinal=overwritten.command_ordinal,
                    replacement_marker_byte=marker_byte,
                    replacement_command_ordinal=ordinal,
                    scheduled_frame_index=scheduled_frame_index,
                )
            )

        pending = _PendingMarker(marker_byte, ordinal, scheduled_frame_index)
        self._pending = pending
        self._frames[scheduled_frame_index] = MarkerFrameMetadata(
            marker_byte=marker_byte,
            command_ordinal=ordinal,
            scheduled_frame_index=scheduled_frame_index,
            consumed_frame_index=scheduled_frame_index,
            marker_mode_enabled=True,
        )
        return MarkerCommandResult(
            marker_byte=marker_byte,
            command_ordinal=ordinal,
            scheduled_frame_index=scheduled_frame_index,
            overwrote_command_ordinal=(
                overwritten.command_ordinal if overwritten is not None else None
            ),
            unsafe_spacing=overwritten is not None,
        )

    def frames_for_range(
        self, *, start_index: int, frame_count: int
    ) -> tuple[MarkerFrameMetadata, ...]:
        if start_index < 0 or frame_count < 0:
            raise ValueError("start_index and frame_count must be nonnegative")
        stop_index = start_index + frame_count
        if self._pending is not None and self._pending.scheduled_frame_index < stop_index:
            self._pending = None
        return tuple(
            self._frames.get(
                frame_index,
                MarkerFrameMetadata.empty(
                    frame_index, marker_mode_enabled=self._marker_mode_enabled
                ),
            )
            for frame_index in range(start_index, stop_index)
        )

    def marker_truth(self) -> tuple[MarkerFrameMetadata, ...]:
        return tuple(self._frames[index] for index in sorted(self._frames))


def load_marker_transport_capture(path: Path) -> MarkerTransportCapture:
    """Load a future raw capture without asserting a hardware file format."""

    source_path = Path(path)
    raw_bytes = source_path.read_bytes()
    synthetic_payload = None
    if source_path.suffix.lower() == ".json":
        payload = json.loads(raw_bytes.decode("utf-8"))
        if isinstance(payload, dict):
            synthetic_payload = payload
    return MarkerTransportCapture(
        source_path=source_path,
        raw_bytes=raw_bytes,
        synthetic_payload=synthetic_payload,
    )


__all__ = [
    "MARKER_TRANSPORT_MODEL_VERSION",
    "MARKER_MODE_COMMAND",
    "MARKER_BYTE_COMMAND_PREFIX",
    "MARKER_BYTE_INDEX",
    "RAW_AUX_BYTE_COUNT",
    "MARKER_RESET_BYTE",
    "CONFIGURED_INTER_BYTE_SPACING_FRAMES",
    "CONFIGURED_INTER_BYTE_SPACING_S",
    "ASSUMED_MARKER_MODE_SETTLE_FRAMES",
    "FIRMWARE_CONFIRMATION_REQUIRED",
    "ProvisionalMarkerTransportInterface",
    "MarkerModeState",
    "MarkerFrameMetadata",
    "MarkerCommandResult",
    "MarkerOverwriteDiagnostic",
    "HostMarkerObservation",
    "MarkerTransportCapture",
    "MarkerLatchTimeline",
    "load_marker_transport_capture",
]
