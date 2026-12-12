"""Lossless parsing for stock-firmware 33-byte Cyton packets.

The packet footer is authoritative for the interpretation of the six AUX
bytes.  This module deliberately keeps raw counts and raw bytes; engineering
conversions and host-clock fits belong to later, capability-gated layers.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from enum import IntEnum
from typing import Any, Mapping


CYTON_PACKET_BYTES = 33
CYTON_HEADER = 0xA0
ADS_CHANNEL_COUNT = 8
AUX_BYTE_COUNT = 6
AUX_START = 26


class CytonStopByte(IntEnum):
    STANDARD_ACCEL = 0xC0
    STANDARD_RAW_AUX = 0xC1
    USER_DEFINED = 0xC2
    TIMESTAMP_SET_ACCEL = 0xC3
    TIMESTAMP_ACCEL = 0xC4
    TIMESTAMP_SET_RAW_AUX = 0xC5
    TIMESTAMP_RAW_AUX = 0xC6


STOP_BYTE_NAMES = {
    CytonStopByte.STANDARD_ACCEL: "standard_accel",
    CytonStopByte.STANDARD_RAW_AUX: "standard_raw_aux",
    CytonStopByte.USER_DEFINED: "user_defined",
    CytonStopByte.TIMESTAMP_SET_ACCEL: "timestamp_set_accel",
    CytonStopByte.TIMESTAMP_ACCEL: "timestamp_accel",
    CytonStopByte.TIMESTAMP_SET_RAW_AUX: "timestamp_set_raw_aux",
    CytonStopByte.TIMESTAMP_RAW_AUX: "timestamp_raw_aux",
}


def _signed_24_msb(value: bytes) -> int:
    raw = int.from_bytes(value, "big", signed=False)
    return raw - (1 << 24) if raw & (1 << 23) else raw


def cyton_daisy_parity(sample_counter: int, *, daisy_attached: bool) -> str:
    """Return the existing model's packet-origin interpretation.

    Cyton-only packets are always labelled ``cyton``.  The repository's
    established Daisy model labels odd production counters Cyton and even
    counters Daisy; the probe retains the counter so a hardware record can
    reject that policy if observed evidence disagrees.
    """

    counter = int(sample_counter)
    if not 0 <= counter <= 255:
        raise ValueError("sample_counter must be an unsigned byte")
    if not daisy_attached:
        return "cyton"
    return "cyton" if counter % 2 else "daisy"


@dataclass(frozen=True)
class ParsedCytonPacket:
    raw_packet_hex: str
    header: int
    sample_counter: int
    ads_counts: tuple[int, ...]
    raw_aux_bytes: tuple[int, ...]
    stop_byte: int
    packet_type: str
    packet_type_known: bool
    udf_bytes: tuple[int, ...]
    board_time_ms_raw: int | None
    accel_code: int | None
    accel_value_byte: int | None
    parity_interpretation: str

    def __post_init__(self) -> None:
        raw = bytes.fromhex(self.raw_packet_hex)
        if len(raw) != CYTON_PACKET_BYTES:
            raise ValueError("raw_packet_hex must contain one complete 33-byte packet")
        if len(self.ads_counts) != ADS_CHANNEL_COUNT:
            raise ValueError("exactly eight raw ADS values are required")
        if len(self.raw_aux_bytes) != AUX_BYTE_COUNT:
            raise ValueError("exactly six raw AUX bytes are required")

    @property
    def is_timestamp_packet(self) -> bool:
        return self.stop_byte in {
            CytonStopByte.TIMESTAMP_SET_ACCEL,
            CytonStopByte.TIMESTAMP_ACCEL,
            CytonStopByte.TIMESTAMP_SET_RAW_AUX,
            CytonStopByte.TIMESTAMP_RAW_AUX,
        }

    @property
    def is_timestamp_sync_packet(self) -> bool:
        return self.stop_byte in {
            CytonStopByte.TIMESTAMP_SET_ACCEL,
            CytonStopByte.TIMESTAMP_SET_RAW_AUX,
        }

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def parse_cyton_packet(packet: bytes, *, daisy_attached: bool = False) -> ParsedCytonPacket:
    raw = bytes(packet)
    if len(raw) != CYTON_PACKET_BYTES:
        raise ValueError(f"Cyton packets must contain {CYTON_PACKET_BYTES} bytes")
    if raw[0] != CYTON_HEADER:
        raise ValueError(f"invalid Cyton header 0x{raw[0]:02X}")
    stop = raw[-1]
    if stop & 0xF0 != 0xC0:
        raise ValueError(f"invalid Cyton stop byte 0x{stop:02X}")

    ads = tuple(
        _signed_24_msb(raw[2 + channel * 3 : 5 + channel * 3])
        for channel in range(ADS_CHANNEL_COUNT)
    )
    aux = tuple(raw[AUX_START : AUX_START + AUX_BYTE_COUNT])
    try:
        stop_kind = CytonStopByte(stop)
    except ValueError:
        stop_kind = None
    packet_type = STOP_BYTE_NAMES.get(stop_kind, f"unknown_0x{stop:02x}")

    timestamp_stops = {
        CytonStopByte.TIMESTAMP_SET_ACCEL,
        CytonStopByte.TIMESTAMP_ACCEL,
        CytonStopByte.TIMESTAMP_SET_RAW_AUX,
        CytonStopByte.TIMESTAMP_RAW_AUX,
    }
    raw_timestamp_stops = {
        CytonStopByte.TIMESTAMP_SET_RAW_AUX,
        CytonStopByte.TIMESTAMP_RAW_AUX,
    }
    accel_timestamp_stops = {
        CytonStopByte.TIMESTAMP_SET_ACCEL,
        CytonStopByte.TIMESTAMP_ACCEL,
    }
    board_time = int.from_bytes(bytes(aux[2:6]), "big") if stop_kind in timestamp_stops else None
    udf = tuple(aux[:2]) if stop_kind in raw_timestamp_stops else (
        tuple(aux) if stop_kind in {CytonStopByte.STANDARD_RAW_AUX, CytonStopByte.USER_DEFINED} else ()
    )

    return ParsedCytonPacket(
        raw_packet_hex=raw.hex(),
        header=raw[0],
        sample_counter=raw[1],
        ads_counts=ads,
        raw_aux_bytes=aux,
        stop_byte=stop,
        packet_type=packet_type,
        packet_type_known=stop_kind is not None,
        udf_bytes=udf,
        board_time_ms_raw=board_time,
        accel_code=aux[0] if stop_kind in accel_timestamp_stops else None,
        accel_value_byte=aux[1] if stop_kind in accel_timestamp_stops else None,
        parity_interpretation=cyton_daisy_parity(raw[1], daisy_attached=daisy_attached),
    )


@dataclass(frozen=True)
class RawPacketEvidence:
    capture_id: str
    packet_ordinal: int
    host_serial_receive_time_s: float
    host_monotonic_time_s: float
    brainflow_metadata: Mapping[str, Any]
    parsed: ParsedCytonPacket

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": "cyton_raw_packet_evidence.v1",
            "capture_id": self.capture_id,
            "packet_ordinal": self.packet_ordinal,
            "complete_packet_bytes": CYTON_PACKET_BYTES,
            "host_serial_receive_time_s": self.host_serial_receive_time_s,
            "host_monotonic_time_s": self.host_monotonic_time_s,
            "brainflow_metadata": dict(self.brainflow_metadata),
            "parser_result": self.parsed.to_dict(),
        }


__all__ = [
    "ADS_CHANNEL_COUNT",
    "AUX_BYTE_COUNT",
    "CYTON_HEADER",
    "CYTON_PACKET_BYTES",
    "CytonStopByte",
    "ParsedCytonPacket",
    "RawPacketEvidence",
    "cyton_daisy_parity",
    "parse_cyton_packet",
]
