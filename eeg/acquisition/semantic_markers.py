"""Production adapter for the existing semantic marker protocol v2."""

from __future__ import annotations

import contextlib
import hashlib
import math
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from eeg.contracts.acquisition import (
    DEFAULT_SEMANTIC_FRAME_RETRY_POLICY,
    marker_authority_withdrawal_cause,
)
from emulators.semantic_marker_codec import (
    ATTEMPT_IDENTITY_DERIVATION_VERSION,
    CAMPAIGN_ATTEMPT_IDENTITY_DERIVATION_VERSION,
    HISTORICAL_RUN_IDENTITY_DERIVATION_VERSION,
    SEMANTIC_MARKER_CODEC_VERSION,
    SEMANTIC_MARKER_PROTOCOL_VERSION,
    FrameType,
    SAFE_MARKER_ALPHABET,
    SemanticMarkerFrame,
    build_condition_payload,
    compact_campaign_attempt_tag,
    compact_run_tag,
)
from emulators.semantic_transmission import (
    DEFAULT_SEMANTIC_TRANSMISSION_TIMING,
    SEMANTIC_TRANSMISSION_MODEL_VERSION,
    apply_complete_frame_attempt,
    calculate_frame_timing,
    plan_complete_frame,
)


CONDITION_CODES = {72: 1, 80: 2, 90: 3, 120: 4}
CYTON_MARKER_MODE_COMMAND = "/4"
CYTON_MARKER_COMMAND_PREFIX = "`"
_DAISY_HALF_BYTE_TOLERANCE = 1e-6


@dataclass(frozen=True)
class PhysicalWirelessMarkerObservation:
    """One marker actually recovered from BrainFlow's Cyton raw-AUX rows."""

    marker_byte: int
    command_ordinal: int
    authoritative_frame_index: int
    expected_packet_group: str
    wireless_packet_index: int
    wireless_packet_counter: int
    packet_production_timestamp_s: float
    packet_delivery_timestamp_s: float
    host_observation_timestamp_s: float
    host_clock_domain: str = "lsl_local_clock.v1"
    status: str = "observed_physical_raw_aux"
    dropped: bool = False
    missing: bool = False


def cyton_daisy_aux_words_from_bytes(
    compensated_aux_bytes: tuple[int, ...] | list[int],
) -> tuple[int, int, int]:
    """Reconstruct the three signed big-endian Cyton AUX words."""

    supplied = tuple(compensated_aux_bytes)
    if len(supplied) != 6:
        raise ValueError("exactly six compensated Cyton AUX bytes are required")
    values = []
    for value in supplied:
        numeric = float(value)
        if not math.isfinite(numeric) or not numeric.is_integer():
            raise ValueError("compensated Cyton AUX values must be integral bytes")
        integer = int(numeric)
        if integer < 0 or integer > 255:
            raise ValueError("compensated Cyton AUX values must be unsigned bytes")
        values.append(integer)

    words = []
    for high_byte, low_byte in zip(values[0::2], values[1::2]):
        unsigned = (high_byte << 8) | low_byte
        words.append(unsigned - 0x10000 if unsigned & 0x8000 else unsigned)
    return words[0], words[1], words[2]


def _cyton_daisy_compensated_aux_bytes(
    data,
    channels: tuple[int, ...],
    column: int,
) -> tuple[int, ...] | None:
    values = []
    for channel in channels[1:7]:
        try:
            compensated = float(data[channel, column]) * 2.0
        except (TypeError, ValueError, OverflowError):
            return None
        if not math.isfinite(compensated):
            return None
        rounded = int(round(compensated))
        if (
            abs(compensated - rounded) > _DAISY_HALF_BYTE_TOLERANCE
            or rounded < 0
            or rounded > 255
        ):
            return None
        values.append(rounded)
    return tuple(values)


def cyton_daisy_marker_observations(
    data,
    sample_timestamps: tuple[float, ...] | list[float],
    *,
    other_channels: tuple[int, ...] | list[int],
    package_channel: int,
    first_wireless_packet_index: int,
    first_command_ordinal: int,
) -> tuple[PhysicalWirelessMarkerObservation, ...]:
    """Recover physical markers from BrainFlow's paired Daisy raw AUX words.

    BrainFlow retains the packet footer in ``other_channels[0]`` and the six
    packet AUX bytes in ``other_channels[1:7]``.  Its Daisy adapter averages
    each byte across the even/odd Cyton packets, so each byte is recovered by
    multiplying it by two.  The compensated bytes form three signed,
    big-endian 16-bit words.  A marker is AUX1 when AUX2 and AUX3 are zero.
    This function never reads BrainFlow's host-only marker channel.
    """

    channels = tuple(int(value) for value in other_channels)
    if len(channels) < 7:
        raise ValueError(
            "BrainFlow Cyton+Daisy footer plus six raw AUX channels are unavailable"
        )
    permitted = set(SAFE_MARKER_ALPHABET)
    observations = []
    ordinal = int(first_command_ordinal)
    for column, timestamp in enumerate(sample_timestamps):
        compensated_bytes = _cyton_daisy_compensated_aux_bytes(
            data,
            channels,
            column,
        )
        if compensated_bytes is None:
            continue
        aux1, aux2, aux3 = cyton_daisy_aux_words_from_bytes(compensated_bytes)
        if aux1 not in permitted or aux2 != 0 or aux3 != 0:
            continue
        marker = aux1
        packet_counter = int(round(float(data[int(package_channel), column]))) & 0xFF
        observations.append(PhysicalWirelessMarkerObservation(
            marker_byte=marker,
            command_ordinal=ordinal,
            authoritative_frame_index=packet_counter,
            expected_packet_group="cyton_daisy_pair",
            wireless_packet_index=int(first_wireless_packet_index) + column,
            wireless_packet_counter=packet_counter,
            packet_production_timestamp_s=float(timestamp),
            packet_delivery_timestamp_s=float(timestamp),
            host_observation_timestamp_s=float(timestamp),
        ))
        ordinal += 1
    return tuple(observations)


def semantic_event_id_int(run_id: str, event_type: str, sequence_index: int | None) -> int:
    """Return the historical formal-Run-only semantic event ID."""

    material = f"experiment1-semantic-event-v1\0{run_id}\0{event_type}\0{sequence_index}".encode("utf-8")
    return int.from_bytes(hashlib.blake2s(material, digest_size=4).digest(), "big")


def attempt_semantic_event_id_int(
    attempt_key: str,
    event_type: str,
    sequence_index: int | None,
) -> int:
    """Return the v2 attempt-derived 32-bit semantic event ID."""

    canonical = str(attempt_key).strip()
    if not canonical:
        raise ValueError("attempt_key must be nonempty")
    material = (
        f"experiment1-semantic-event-attempt-v2\0{canonical}\0"
        f"{event_type}\0{sequence_index}"
    ).encode("utf-8")
    return int.from_bytes(hashlib.blake2s(material, digest_size=4).digest(), "big")


SEMANTIC_CAMPAIGN_ID_MISSING = "semantic_campaign_id_missing"


class SemanticIdentityError(ValueError):
    """A semantic Run identity cannot be built; fails closed with ``code``."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def campaign_attempt_semantic_event_id_int(
    campaign_id: str,
    attempt_key: str,
    event_type: str,
    sequence_index: int | None,
) -> int:
    """Return the v3 campaign+attempt-derived 32-bit semantic event ID.

    The ID keeps its four-byte width; it is derived from the campaign as well,
    so two campaigns that each hold the same Run and attempt never share
    event IDs (they would otherwise read as an event-ID collision between two
    pending attempts).
    """

    campaign = str(campaign_id).strip()
    canonical = str(attempt_key).strip()
    if not campaign or not canonical:
        raise ValueError("campaign_id and attempt_key must be nonempty")
    material = (
        f"experiment1-semantic-event-campaign-attempt-v3\0{campaign}\0{canonical}\0"
        f"{event_type}\0{sequence_index}"
    ).encode("utf-8")
    return int.from_bytes(hashlib.blake2s(material, digest_size=4).digest(), "big")


def _identity_derivation(
    attempt_key: str | None, campaign_id: str | None = None
) -> tuple[str | None, str | None, str]:
    """Return ``(attempt_key, campaign_id, derivation)``.

    A Run that has an attempt key is a NEW-format Run and is always v3: with no
    campaign id it is refused (``semantic_campaign_id_missing``), never emitted
    as v2. Without an attempt key the historical formal-Run-only (v1) fixture
    path is unchanged.
    """

    if attempt_key is None:
        if campaign_id is not None:
            raise SemanticIdentityError(
                "semantic_campaign_id_without_attempt",
                "A campaign id needs an attempt_key; a Run without one is the historical form",
            )
        return None, None, HISTORICAL_RUN_IDENTITY_DERIVATION_VERSION
    canonical = str(attempt_key).strip()
    if not canonical:
        raise ValueError("attempt_key must be nonempty when supplied")
    campaign = None if campaign_id is None else str(campaign_id).strip()
    if not campaign:
        raise SemanticIdentityError(
            SEMANTIC_CAMPAIGN_ID_MISSING,
            f"Attempt {canonical} has no campaign id in its record; a new Run's "
            "marker identity is made from the campaign id and the attempt key "
            "(D-106) and is never built without one",
        )
    return canonical, campaign, CAMPAIGN_ATTEMPT_IDENTITY_DERIVATION_VERSION


def semantic_event_id_text(value: int) -> str:
    return f"semantic-v2-{int(value):08x}"


class SemanticMarkerTransmitter:
    """Schedule complete semantic frames on a compatible board timeline."""

    def __init__(self, board_manager, *, retry_policy=DEFAULT_SEMANTIC_FRAME_RETRY_POLICY) -> None:
        retry_policy.validate()
        self.board_manager = board_manager
        self.retry_policy = retry_policy

    def run_event(
        self,
        run_id: str,
        event_type: str,
        *,
        attempt_key: str | None = None,
        campaign_id: str | None = None,
    ) -> dict[str, Any]:
        canonical_attempt, canonical_campaign, derivation_version = _identity_derivation(
            attempt_key, campaign_id
        )
        frame = self.build_run_frame(
            run_id,
            event_type,
            attempt_key=canonical_attempt,
            campaign_id=canonical_campaign,
        )
        return self.transmit_frame(
            frame,
            run_id=run_id,
            sequence_index=None,
            attempt_key=canonical_attempt,
            campaign_id=canonical_campaign,
            identity_derivation_version=derivation_version,
        )

    @staticmethod
    def build_run_frame(
        run_id: str,
        event_type: str,
        *,
        attempt_key: str | None = None,
        campaign_id: str | None = None,
    ) -> SemanticMarkerFrame:
        """Build the exact production Run-boundary frame without transmitting it."""

        frame_type = FrameType.RUN_START if event_type == "RUN_START" else FrameType.RUN_END
        canonical_attempt, canonical_campaign, _ = _identity_derivation(
            attempt_key, campaign_id
        )
        event_id = (
            campaign_attempt_semantic_event_id_int(
                canonical_campaign, canonical_attempt, event_type, None
            )
            if canonical_attempt is not None
            else semantic_event_id_int(run_id, event_type, None)
        )
        return SemanticMarkerFrame(
            frame_type=frame_type,
            protocol_version=SEMANTIC_MARKER_PROTOCOL_VERSION,
            semantic_event_id=event_id,
            payload=(
                compact_campaign_attempt_tag(
                    canonical_campaign,
                    canonical_attempt,
                    protocol_version=SEMANTIC_MARKER_PROTOCOL_VERSION,
                )
                if canonical_attempt is not None
                else compact_run_tag(
                    run_id, protocol_version=SEMANTIC_MARKER_PROTOCOL_VERSION
                )
            ),
        )

    def condition_onset(
        self,
        *,
        run_id: str,
        attempt_key: str | None = None,
        campaign_id: str | None = None,
        sequence_index: int,
        rate_hz: int,
        permutation_index: int,
        position_in_permutation: int,
    ) -> dict[str, Any]:
        canonical_attempt, canonical_campaign, derivation_version = _identity_derivation(
            attempt_key, campaign_id
        )
        frame = self.build_condition_frame(
            run_id=run_id,
            attempt_key=canonical_attempt,
            campaign_id=canonical_campaign,
            sequence_index=sequence_index,
            rate_hz=rate_hz,
            permutation_index=permutation_index,
            position_in_permutation=position_in_permutation,
        )
        return self.transmit_frame(
            frame,
            run_id=run_id,
            sequence_index=sequence_index,
            attempt_key=canonical_attempt,
            campaign_id=canonical_campaign,
            identity_derivation_version=derivation_version,
        )

    @staticmethod
    def build_condition_frame(
        *,
        run_id: str,
        attempt_key: str | None = None,
        campaign_id: str | None = None,
        sequence_index: int,
        rate_hz: int,
        permutation_index: int,
        position_in_permutation: int,
    ) -> SemanticMarkerFrame:
        """Build the exact production condition frame without transmitting it."""

        canonical_attempt, canonical_campaign, _ = _identity_derivation(
            attempt_key, campaign_id
        )
        event_id = (
            campaign_attempt_semantic_event_id_int(
                canonical_campaign,
                canonical_attempt,
                "CONDITION_ONSET",
                int(sequence_index),
            )
            if canonical_attempt is not None
            else semantic_event_id_int(run_id, "CONDITION_ONSET", int(sequence_index))
        )
        return SemanticMarkerFrame(
            frame_type=FrameType.CONDITION_ONSET,
            protocol_version=SEMANTIC_MARKER_PROTOCOL_VERSION,
            semantic_event_id=event_id,
            payload=build_condition_payload(
                condition_code=CONDITION_CODES[int(rate_hz)],
                sequence_index=int(sequence_index),
                permutation_index=int(permutation_index),
                position_within_permutation=int(position_in_permutation),
            ),
        )

    def transmit_frame(
        self,
        frame: SemanticMarkerFrame,
        *,
        run_id: str,
        sequence_index: int | None,
        attempt_key: str | None = None,
        campaign_id: str | None = None,
        identity_derivation_version: str = HISTORICAL_RUN_IDENTITY_DERIVATION_VERSION,
    ) -> dict[str, Any]:
        """Transmit a frame built by this production adapter."""

        canonical_attempt, canonical_campaign, expected_derivation = _identity_derivation(
            attempt_key, campaign_id
        )
        if identity_derivation_version != expected_derivation:
            raise ValueError(
                "Semantic identity derivation version disagrees with attempt_key"
            )
        return self._transmit(
            frame,
            run_id=run_id,
            sequence_index=sequence_index,
            attempt_key=canonical_attempt,
            campaign_id=canonical_campaign,
            identity_derivation_version=identity_derivation_version,
        )

    def _transmit(
        self,
        frame: SemanticMarkerFrame,
        *,
        run_id: str,
        sequence_index: int | None,
        attempt_key: str | None,
        campaign_id: str | None = None,
        identity_derivation_version: str,
    ) -> dict[str, Any]:
        frame_timing = calculate_frame_timing(
            frame, timing=DEFAULT_SEMANTIC_TRANSMISSION_TIMING
        )
        board = getattr(self.board_manager, "board", None)
        transport_available = board is not None and hasattr(board, "queue_marker_byte")
        attempts = []
        if transport_available:
            if hasattr(board, "enter_marker_mode"):
                board.enter_marker_mode()
            if hasattr(board, "semantic_marker_start_frame_index"):
                base_index = int(board.semantic_marker_start_frame_index())
            else:
                base_index = max(
                    int(getattr(board, "_sd_live_sample_index", 0) or 0),
                    int(getattr(board, "_stream_sample_index", 0) or 0) * 2,
                ) + 2
            next_start = base_index
            for attempt_number in range(1, self.retry_policy.max_frame_attempts + 1):
                planned = plan_complete_frame(
                    frame,
                    start_frame_index=next_start,
                    attempt_number=attempt_number,
                    timing=DEFAULT_SEMANTIC_TRANSMISSION_TIMING,
                )
                # Consume each emulated latch byte on its named frame so later
                # bytes cannot overwrite it. A physical adapter must expose an
                # equivalent complete-frame operation.
                if hasattr(board, "generate_authoritative_batch"):
                    apply_complete_frame_attempt(board, planned)
                elif hasattr(board, "schedule_semantic_frame_attempt"):
                    board.schedule_semantic_frame_attempt(planned)
                else:
                    raise RuntimeError(
                        "board marker queue lacks a complete-frame consumption adapter"
                    )
                # per-byte host send times, as on the physical path, so the slices of an emulated or
                # synthetic Run are placed by the production method. The board supplies the host time of the
                # authoritative frame carrying each byte (``semantic_marker_host_time_s``) when it has a clock.
                host_time = getattr(board, "semantic_marker_host_time_s", None)
                marker_writes = (
                    [
                        {
                            "attempt_number": attempt_number,
                            "byte_ordinal": ordinal,
                            "marker_byte": int(scheduled.marker_byte),
                            "authoritative_frame_index": int(scheduled.authoritative_frame_index),
                            "host_send_monotonic_time_s": float(host_time(int(scheduled.authoritative_frame_index))),
                            "board_response": "",
                        }
                        for ordinal, scheduled in enumerate(planned.scheduled_bytes)
                    ]
                    if callable(host_time)
                    else []
                )
                attempts.append({
                    "attempt_number": attempt_number,
                    "status": "scheduled",
                    **({"marker_writes": marker_writes} if marker_writes else {}),
                    "reason": "initial" if attempt_number == 1 else "wireless_observation_unavailable_retry",
                    "scheduled_start_frame_index": next_start,
                    "scheduled_end_frame_index": planned.scheduled_bytes[-1].authoritative_frame_index,
                    "encoded_marker_bytes": list(planned.encoded_frame.marker_bytes),
                    "wireless_observation_status": "unavailable_at_boundary",
                })
                next_start = (
                    planned.scheduled_bytes[-1].authoritative_frame_index
                    + DEFAULT_SEMANTIC_TRANSMISSION_TIMING.repetition_delay_frames
                )
        elif self.uses_blocking_physical_transport():
            self._transmit_physical(frame, attempts)
        else:
            attempts.append({
                "attempt_number": 1,
                "status": "transport_unavailable",
                "reason": "board_does_not_expose_phase3a_marker_queue",
                "wireless_observation_status": "unavailable",
            })
        return {
            "schema_version": "semantic_marker_transmission_evidence.v1",
            "semantic_marker_protocol_version": SEMANTIC_MARKER_PROTOCOL_VERSION,
            "semantic_marker_codec_version": SEMANTIC_MARKER_CODEC_VERSION,
            "transmission_model_version": SEMANTIC_TRANSMISSION_MODEL_VERSION,
            "semantic_event_id": semantic_event_id_text(frame.semantic_event_id),
            "semantic_event_id_uint32": frame.semantic_event_id,
            "frame_type": frame.frame_type.name,
            "run_id": run_id,
            "attempt_key": attempt_key,
            "campaign_id": campaign_id,
            "semantic_identity_derivation_version": identity_derivation_version,
            "sequence_index": sequence_index,
            "retry_policy": self.retry_policy.to_dict(),
            "wireless_observation_boundary": {
                "status": "bounded_timeout_required",
                "timeout_s": frame_timing.maximum_retry_duration_s,
                "basis": "maximum whole-frame retry-policy duration",
            },
            "attempts": attempts,
            "recorded_at": datetime.now(timezone.utc).isoformat(),
            "formal_observation_requirement_satisfied": False,
        }

    def uses_blocking_physical_transport(self) -> bool:
        """True when ``_transmit`` would take the physical (byte-by-byte) path.

        That path sleeps 20 ms between bytes and 100 ms between attempts (about
        1.6 s for a Run frame), so the conductor runs it on a worker thread
The emulated marker queue is in-memory and does not sleep; it
        stays on the caller's thread. Same condition as ``_transmit`` uses.
        """

        board = getattr(self.board_manager, "board", None)
        return (
            board is not None
            and not hasattr(board, "queue_marker_byte")
            and getattr(self.board_manager, "source_mode", None) == "hardware"
            and callable(getattr(self.board_manager, "send_board_command", None))
        )

    def _transmit_physical(self, frame: SemanticMarkerFrame, attempts: list[dict]) -> None:
        """Use stock Cyton marker mode; actual observations remain stream-owned.

        the whole frame (every byte of both attempts) is sent while
        holding the board manager's ``board_command_lock``, so no other
        ``send_board_command`` caller on any thread can put a byte between two
        bytes of this frame, and two frames never interleave. Inside the lock
        the frame also holds the stream claim, so the stream poll makes no
        native ``get_board_data`` read while the frame is on the wire -- the
        same exclusion the frame had when it ran on the event loop (the poll
        could not run then). Byte order, the 20 ms inter-byte sleep and the
        100 ms repetition delay are unchanged.
        """

        command_lock = getattr(self.board_manager, "board_command_lock", None)
        with command_lock if command_lock is not None else contextlib.nullcontext():
            claim_token = None
            acquire_claim = getattr(self.board_manager, "_acquire_stream_claim", None)
            self._require_physical_marker_authority()
            if callable(acquire_claim):
                claim_token = acquire_claim("semantic_marker_frame")
            try:
                self._transmit_physical_locked(frame, attempts)
            finally:
                if claim_token is not None:
                    self.board_manager._release_stream_claim(claim_token)

    def _require_physical_marker_authority(self) -> None:
        generation = getattr(self.board_manager, "connection_generation", None)
        if (
            generation is None
            or getattr(self.board_manager, "_semantic_marker_mode_generation", None) != generation
            or getattr(self.board_manager, "semantic_marker_transport_status", None)
            != "physical_raw_aux_active"
        ):
            cause = marker_authority_withdrawal_cause(self.board_manager)
            if cause is not None:
                raise RuntimeError(f"Physical semantic marker frame not sent: {cause}")
            raise RuntimeError(
                "Physical semantic transmission requires current-generation marker-mode authority"
            )

    def _transmit_physical_locked(self, frame: SemanticMarkerFrame, attempts: list[dict]) -> None:
        sender = self.board_manager.send_board_command
        from emulators.semantic_marker_codec import encode_frame

        encoded = encode_frame(frame)
        if any(value not in set(SAFE_MARKER_ALPHABET) for value in encoded.marker_bytes):
            raise RuntimeError("Semantic marker codec emitted a byte outside the Cyton-safe alphabet")
        for attempt_number in range(1, self.retry_policy.max_frame_attempts + 1):
            started = time.monotonic()
            marker_writes = []
            for ordinal, marker_byte in enumerate(encoded.marker_bytes):
                send_wall_time_s = time.time()
                send_monotonic_time_s = time.monotonic()
                response = sender(
                    CYTON_MARKER_COMMAND_PREFIX + chr(marker_byte),
                    provenance="semantic_marker_byte",
                )
                marker_writes.append({
                    "attempt_number": attempt_number,
                    "byte_ordinal": ordinal,
                    "marker_byte": marker_byte,
                    "host_send_wall_time_s": send_wall_time_s,
                    "host_send_monotonic_time_s": send_monotonic_time_s,
                    "board_response": response,
                })
                if ordinal + 1 < len(encoded.marker_bytes):
                    time.sleep(DEFAULT_SEMANTIC_TRANSMISSION_TIMING.inter_byte_interval_s)
            attempts.append({
                "attempt_number": attempt_number,
                "status": "transmitted_to_physical_aux",
                "reason": "initial" if attempt_number == 1 else "bounded_complete_frame_resend",
                "transport": "stock_cyton_marker_mode_raw_aux",
                "encoded_marker_bytes": list(encoded.marker_bytes),
                "marker_writes": marker_writes,
                "host_transmission_duration_s": time.monotonic() - started,
                "wireless_observation_status": "recorded_asynchronously_from_physical_raw_aux",
            })
            if attempt_number < self.retry_policy.max_frame_attempts:
                time.sleep(DEFAULT_SEMANTIC_TRANSMISSION_TIMING.repetition_delay_s)


__all__ = [
    "ATTEMPT_IDENTITY_DERIVATION_VERSION",
    "CAMPAIGN_ATTEMPT_IDENTITY_DERIVATION_VERSION",
    "HISTORICAL_RUN_IDENTITY_DERIVATION_VERSION",
    "PhysicalWirelessMarkerObservation",
    "SEMANTIC_CAMPAIGN_ID_MISSING",
    "SemanticIdentityError",
    "SemanticMarkerTransmitter",
    "attempt_semantic_event_id_int",
    "campaign_attempt_semantic_event_id_int",
    "cyton_daisy_aux_words_from_bytes",
    "cyton_daisy_marker_observations",
    "semantic_event_id_int",
    "semantic_event_id_text",
]
