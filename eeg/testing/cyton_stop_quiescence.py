"""Technical no-SD/no-close probe for stopped Cyton serial-RX clearance.

The caller owns a prepared Cyton+Daisy session.  This probe streams briefly,
stops, drains BrainFlow's host board buffer, and then uses only empty-config
reads to prove bounded serial-RX clearance.  It never opens or
closes an SD file and never changes board mode.
"""

from __future__ import annotations

import math
import time
from typing import Callable, Iterable

from eeg.cyton_delayed_response import (
    DEFAULT_SERIAL_RX_CLEARANCE_MAX_READS,
    DEFAULT_SERIAL_QUIESCENCE_DRAIN_DELAYS_S,
    drain_cyton_serial_rx_until_cleared,
)


PROBE_SCHEMA = "experiment1_cyton_serial_rx_clearance_probe.v2"
STREAM_BUFFER_SIZE = 45_000


class CytonSerialRxClearanceError(RuntimeError):
    """Fail-closed probe error carrying all evidence collected so far."""

    def __init__(self, message: str, *, evidence: dict) -> None:
        super().__init__(message)
        self.evidence = evidence


def _base_result() -> dict:
    return {
        "schema_version": PROBE_SCHEMA,
        "technical_validation_only": True,
        "scientific_authority": False,
        "main_slot_consumed": False,
        "hardware_used": True,
        "sd_open_command_used": False,
        "sd_close_command_used": False,
        "board_mode_command_used": False,
        "default_restore_command_used": False,
        "stream_started": False,
        "stream_stop_confirmed": False,
        "host_board_buffer_drained": False,
        "serial_rx_clearance_obj": None,
        "recovery_required": False,
        "passed": False,
        "classification": "NOT_RUN",
    }


def run_prepared_cyton_serial_rx_clearance_probe(
    board,
    *,
    stream_seconds: float = 1.0,
    serial_rx_clearance_max_reads: int = DEFAULT_SERIAL_RX_CLEARANCE_MAX_READS,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> dict:
    """Run the bounded no-SD/no-close probe on one prepared board session."""

    duration = float(stream_seconds)
    if not math.isfinite(duration) or duration <= 0:
        raise ValueError("stream_seconds must be finite and positive")

    result = _base_result()
    try:
        board.start_stream(STREAM_BUFFER_SIZE)
    except Exception as exc:
        result["classification"] = "FAIL_STREAM_START_UNCONFIRMED"
        result["recovery_required"] = True
        result["error"] = f"{type(exc).__name__}: {exc}"
        raise CytonSerialRxClearanceError(
            "Stream start could not be confirmed; caller-owned release is required",
            evidence=result,
        ) from exc
    result["stream_started"] = True

    sleep_fn(duration)

    try:
        board.stop_stream()
    except Exception as exc:
        result["classification"] = "FAIL_STREAM_STOP_UNCONFIRMED"
        result["recovery_required"] = True
        result["error"] = f"{type(exc).__name__}: {exc}"
        raise CytonSerialRxClearanceError(
            "Stream stop could not be confirmed; host and serial drains were withheld",
            evidence=result,
        ) from exc
    result["stream_stop_confirmed"] = True

    try:
        board.get_board_data()
    except Exception as exc:
        result["classification"] = "FAIL_HOST_BOARD_BUFFER_DRAIN_UNCONFIRMED"
        result["error"] = f"{type(exc).__name__}: {exc}"
        raise CytonSerialRxClearanceError(
            "Host board-buffer drain could not be confirmed; serial drains were withheld",
            evidence=result,
        ) from exc
    result["host_board_buffer_drained"] = True

    serial_rx_clearance_obj = drain_cyton_serial_rx_until_cleared(
        board,
        max_reads=serial_rx_clearance_max_reads,
    )
    result["serial_rx_clearance_obj"] = serial_rx_clearance_obj
    if not serial_rx_clearance_obj["serial_rx_cleared"]:
        result["classification"] = "FAIL_POST_STOP_SERIAL_RX_UNCLEARED"
        result["recovery_required"] = True
        raise CytonSerialRxClearanceError(
            "Post-stop serial RX clearance was not proven within the read bound",
            evidence=result,
        )

    result["passed"] = True
    result["classification"] = "PASS_POST_STOP_SERIAL_RX_CLEARED"
    return result


__all__ = [
    "CytonSerialRxClearanceError",
    "PROBE_SCHEMA",
    "STREAM_BUFFER_SIZE",
    "run_prepared_cyton_serial_rx_clearance_probe",
]


# Compatibility for the historical, inspect-only diagnostic CLI. This adapter
# preserves its invocation surface while delegating to the one canonical RX
# clearance algorithm; the former delays now define only the finite read count.
CytonStopQuiescenceError = CytonSerialRxClearanceError


def run_prepared_cyton_stop_quiescence_probe(
    board,
    *,
    stream_seconds: float = 1.0,
    quiescence_drain_delays_s: Iterable[
        float
    ] = DEFAULT_SERIAL_QUIESCENCE_DRAIN_DELAYS_S,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> dict:
    read_schedule = tuple(float(value) for value in quiescence_drain_delays_s)
    if not read_schedule or any(
        not math.isfinite(value) or value < 0 for value in read_schedule
    ):
        raise ValueError("Historical diagnostic read schedule must be finite and nonnegative")
    return run_prepared_cyton_serial_rx_clearance_probe(
        board,
        stream_seconds=stream_seconds,
        serial_rx_clearance_max_reads=len(read_schedule),
        sleep_fn=sleep_fn,
    )
