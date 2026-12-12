"""Deterministic stock-packet fixtures for AUX clock/marker software tests.

These fixtures prove parser and orchestration behavior only.  They can never
authorize a real-hardware capability classification or production promotion.
"""

from __future__ import annotations

from dataclasses import dataclass

from eeg.acquisition.cyton_packets import CYTON_HEADER, CYTON_PACKET_BYTES, CytonStopByte


def _signed24(value: int) -> bytes:
    raw = int(value)
    if not -(1 << 23) <= raw < (1 << 23):
        raise ValueError("ADS fixture value is outside signed 24-bit range")
    return (raw & 0xFFFFFF).to_bytes(3, "big")


def build_cyton_packet(
    *,
    sample_counter: int,
    stop_byte: int,
    ads_counts: tuple[int, ...] = (0,) * 8,
    raw_aux_bytes: tuple[int, ...] = (0,) * 6,
) -> bytes:
    if len(ads_counts) != 8 or len(raw_aux_bytes) != 6:
        raise ValueError("fixtures require eight ADS values and six AUX bytes")
    packet = bytearray((CYTON_HEADER, int(sample_counter) & 0xFF))
    for value in ads_counts:
        packet.extend(_signed24(value))
    packet.extend(int(value) & 0xFF for value in raw_aux_bytes)
    packet.append(int(stop_byte) & 0xFF)
    if len(packet) != CYTON_PACKET_BYTES:
        raise AssertionError("invalid deterministic Cyton fixture width")
    return bytes(packet)


def timestamp_packet(
    *, sample_counter: int, board_time_ms: int, udf: tuple[int, int] = (0, 0), sync: bool = False
) -> bytes:
    stop = CytonStopByte.TIMESTAMP_SET_RAW_AUX if sync else CytonStopByte.TIMESTAMP_RAW_AUX
    aux = tuple(udf) + tuple((int(board_time_ms) & 0xFFFFFFFF).to_bytes(4, "big"))
    return build_cyton_packet(sample_counter=sample_counter, stop_byte=stop, raw_aux_bytes=aux)


@dataclass(frozen=True)
class CytonAuxCandidateFixture:
    name: str
    packets: tuple[bytes, ...]
    evidence_origin: str = "emulator_fixture"
    hardware_approval_allowed: bool = False


def documented_packet_type_fixture() -> CytonAuxCandidateFixture:
    packets = tuple(
        build_cyton_packet(
            sample_counter=index + 1,
            stop_byte=stop,
            raw_aux_bytes=(index + 1,) * 6,
        )
        for index, stop in enumerate(range(0xC0, 0xC7))
    )
    return CytonAuxCandidateFixture("documented_packet_types", packets)


def combined_mode_success_fixture() -> CytonAuxCandidateFixture:
    return CytonAuxCandidateFixture(
        "combined_mode_success",
        tuple(timestamp_packet(sample_counter=i, board_time_ms=1000 + i * 4, udf=(0x39, 0)) for i in range(1, 6)),
    )


def combined_mode_failure_fixture() -> CytonAuxCandidateFixture:
    return CytonAuxCandidateFixture(
        "combined_mode_failure",
        tuple(
            build_cyton_packet(
                sample_counter=i,
                stop_byte=CytonStopByte.STANDARD_RAW_AUX,
                raw_aux_bytes=(0x39 if i == 2 else 0, 0, 0, 0, 0, 0),
            )
            for i in range(1, 6)
        ),
    )


def mode_transition_gap_fixture() -> CytonAuxCandidateFixture:
    return CytonAuxCandidateFixture(
        "mode_transition_gap",
        (
            timestamp_packet(sample_counter=10, board_time_ms=400),
            build_cyton_packet(sample_counter=13, stop_byte=CytonStopByte.STANDARD_RAW_AUX),
            timestamp_packet(sample_counter=14, board_time_ms=416, sync=True),
        ),
    )


def timestamp_wrap_fixture() -> CytonAuxCandidateFixture:
    return CytonAuxCandidateFixture(
        "timestamp_wrap",
        (
            timestamp_packet(sample_counter=254, board_time_ms=0xFFFFFFFC),
            timestamp_packet(sample_counter=255, board_time_ms=0),
            timestamp_packet(sample_counter=0, board_time_ms=4),
        ),
    )


def daisy_parity_fixture() -> CytonAuxCandidateFixture:
    return CytonAuxCandidateFixture(
        "daisy_parity",
        tuple(timestamp_packet(sample_counter=i, board_time_ms=i * 4) for i in range(1, 7)),
    )


def sd_preserved_timestamp_fixture() -> str:
    return "\n".join((
        "%START AT", "000003E8",
        "%Columns = sample_index,package_counter,ch_1,aux_1,aux_2,board_time_ms",
        "0,1,0.0,57,0,1000", "1,2,0.0,0,0,1004",
        "%STOP AT", "000003F0", "%Total time mS:", "00000008",
    )) + "\n"


def sd_missing_timestamp_fixture() -> str:
    return "\n".join((
        "%START AT", "000003E8",
        "%Columns = sample_index,package_counter,ch_1,aux_1,aux_2",
        "0,1,0.0,57,0", "1,2,0.0,0,0",
        "%STOP AT", "000003F0",
    )) + "\n"


__all__ = [
    "CytonAuxCandidateFixture",
    "build_cyton_packet",
    "combined_mode_failure_fixture",
    "combined_mode_success_fixture",
    "daisy_parity_fixture",
    "documented_packet_type_fixture",
    "mode_transition_gap_fixture",
    "sd_missing_timestamp_fixture",
    "sd_preserved_timestamp_fixture",
    "timestamp_packet",
    "timestamp_wrap_fixture",
]
