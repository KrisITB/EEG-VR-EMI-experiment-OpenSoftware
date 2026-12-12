"""Bounded delayed response collection for stopped-state Cyton commands.

BrainFlow 5.22.2's OpenBCI serial implementation writes the supplied config
bytes and then drains the serial response until its read timeout.  A delayed
Cyton reply can therefore arrive after the first config call has already
returned.  This module preserves the one-command side-effect boundary and uses
only empty-config drains afterwards.  In the exact BrainFlow 5.22.2 path an
empty config has ``strlen == 0``: no Cyton command byte is supplied, while the
same owned serial session is read for pending response bytes.

This is intentionally separate from retry logic: the side-effecting command is
invoked exactly once.
"""

from __future__ import annotations

import math
import time
from typing import Callable, Iterable

from eeg.cyton_command_response import (
    ACK_NATIVE_ERROR,
    NATIVE_OK,
    PARSERS,
    invoke_raw_config_board,
    response_is_framed,
)


DEFAULT_DELAYED_DRAIN_DELAYS_S = (0.25, 0.75, 1.0)
DEFAULT_SERIAL_RX_CLEARANCE_MAX_READS = 4
DEFAULT_REQUIRED_CONSECUTIVE_EMPTY_READS = 3
CYTON_SD_CLOSE_COMMAND = "j"
ZERO_BYTE_DRAIN_CONFIG = ""

# Historical diagnostic CLI compatibility only. Production clearance uses the
# read-count contract above and never consumes this former delay schedule.
DEFAULT_SERIAL_QUIESCENCE_DRAIN_DELAYS_S = (0.0, 0.25, 0.75, 1.0)


def _validate_delays(values: Iterable[float]) -> tuple[float, ...]:
    delays = tuple(float(value) for value in values)
    if any(not math.isfinite(value) or value < 0 for value in delays):
        raise ValueError("Delayed Cyton response drain delays must be finite and nonnegative")
    return delays


def _aggregate_raw_chunks(command: str, chunks: tuple[dict, ...]) -> dict:
    """Combine exact response chunks without decoding, deletion, or repair."""

    raw = b"".join(bytes(chunk.get("raw_response_bytes") or ()) for chunk in chunks)
    native_error = next(
        (
            int(chunk.get("native_exit_code", NATIVE_OK))
            for chunk in chunks
            if int(chunk.get("native_exit_code", NATIVE_OK)) != NATIVE_OK
        ),
        NATIVE_OK,
    )
    length_valid = all(bool(chunk.get("response_length_valid")) for chunk in chunks)
    transports = []
    for chunk in chunks:
        transport = str(chunk.get("native_transport") or "unknown")
        if transport not in transports:
            transports.append(transport)

    return {
        "command": str(command),
        "native_exit_code": native_error,
        "response_length": len(raw),
        "response_length_valid": length_valid,
        "raw_response_bytes": list(raw),
        "raw_response_hex": raw.hex(),
        "native_transport": "+".join(transports),
        "parsed_ascii_frame": None,
        "contamination_before_frame": False,
        "contamination_before_frame_count": 0,
        "contamination_after_frame": False,
        "contamination_after_frame_count": 0,
        "acknowledgement_classification": (
            ACK_NATIVE_ERROR if native_error != NATIVE_OK or not length_valid else "complete_frame_missing"
        ),
    }


def capture_stopped_response_with_delayed_zero_byte_drains(
    board,
    command: str,
    response_kind: str,
    *,
    drain_delays_s: Iterable[float] = DEFAULT_DELAYED_DRAIN_DELAYS_S,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> dict:
    """Invoke one stopped command, then collect only delayed pending bytes.

    The initial ``command`` is sent exactly once.  If its response is not yet a
    complete accepted frame, each subsequent collection request uses the empty
    config string.  Under BrainFlow 5.22.2 this reaches the OpenBCI serial
    ``send_to_board`` path with a byte length of zero before the serial response
    drain, so no second Cyton command character is supplied.
    """

    token = str(command)
    if not token:
        raise ValueError("The initial stopped command must be nonempty")
    try:
        parser = PARSERS[str(response_kind)]
    except KeyError as exc:
        raise ValueError(f"Unsupported stopped-response kind: {response_kind}") from exc
    delays = _validate_delays(drain_delays_s)

    initial = invoke_raw_config_board(board, token)
    initial["collection_role"] = "side_effecting_command_response"
    initial["request_byte_length"] = len(token.encode("utf-8"))
    chunks: list[dict] = [initial]

    def parsed_aggregate() -> dict:
        parsed = parser(_aggregate_raw_chunks(token, tuple(chunks)))
        parsed.update({
            "side_effecting_command_invocation_count": 1,
            "zero_byte_drain_invocation_count": len(chunks) - 1,
            "collection_chunks": [dict(chunk) for chunk in chunks],
            "delayed_collection_used": len(chunks) > 1,
            "zero_byte_drain_config": ZERO_BYTE_DRAIN_CONFIG,
        })
        return parsed

    result = parsed_aggregate()
    if response_is_framed(result):
        return result

    for ordinal, delay_s in enumerate(delays, start=1):
        sleep_fn(delay_s)
        drained = invoke_raw_config_board(board, ZERO_BYTE_DRAIN_CONFIG)
        drained.update({
            "collection_role": "zero_byte_delayed_response_drain",
            "drain_ordinal": ordinal,
            "scheduled_delay_s": delay_s,
            "request_byte_length": 0,
        })
        chunks.append(drained)
        result = parsed_aggregate()
        if response_is_framed(result):
            break

    return result


def drain_cyton_serial_rx_until_cleared(
    board,
    *,
    max_reads: int = DEFAULT_SERIAL_RX_CLEARANCE_MAX_READS,
    required_consecutive_empty_reads: int = DEFAULT_REQUIRED_CONSECUTIVE_EMPTY_READS,
) -> dict:
    """Drain stopped-board serial RX until three valid empty reads prove clearance.

    Every read uses the empty config string, which sends no command bytes.
    Nonempty responses are preserved as exact residual evidence and reset the
    consecutive-empty count. Native transport errors or invalid lengths prevent
    clearance even if later reads are empty. Each underlying raw-config read is
    transport-bounded, and this loop adds no external inter-read sleeps.
    """

    read_limit = int(max_reads)
    required = int(required_consecutive_empty_reads)
    if read_limit <= 0:
        raise ValueError("Maximum serial RX clearance reads must be positive")
    if required <= 0:
        raise ValueError("Required consecutive empty reads must be positive")

    reads: list[dict] = []
    consecutive_empty = 0
    transport_valid = True

    for ordinal in range(1, read_limit + 1):
        drained = invoke_raw_config_board(board, ZERO_BYTE_DRAIN_CONFIG)
        drained.update({
            "collection_role": "serial_rx_clearance_read",
            "read_ordinal": ordinal,
            "request_byte_length": 0,
        })
        reads.append(drained)

        valid = (
            int(drained.get("native_exit_code", NATIVE_OK)) == NATIVE_OK
            and bool(drained.get("response_length_valid"))
        )
        if not valid:
            transport_valid = False
            consecutive_empty = 0
        elif int(drained.get("response_length", 0)) == 0:
            consecutive_empty += 1
        else:
            consecutive_empty = 0

        if transport_valid and consecutive_empty >= required:
            break

    return {
        "serial_rx_cleared": transport_valid and consecutive_empty >= required,
        "required_consecutive_empty_reads": required,
        "consecutive_empty_reads": consecutive_empty,
        "max_reads": read_limit,
        "read_count": len(reads),
        "total_drained_bytes": sum(
            int(read.get("response_length", 0)) for read in reads
        ),
        "transport_valid": transport_valid,
        "reads": [dict(read) for read in reads],
    }


__all__ = [
    "CYTON_SD_CLOSE_COMMAND",
    "DEFAULT_DELAYED_DRAIN_DELAYS_S",
    "DEFAULT_REQUIRED_CONSECUTIVE_EMPTY_READS",
    "DEFAULT_SERIAL_RX_CLEARANCE_MAX_READS",
    "ZERO_BYTE_DRAIN_CONFIG",
    "capture_stopped_response_with_delayed_zero_byte_drains",
    "drain_cyton_serial_rx_until_cleared",
]
