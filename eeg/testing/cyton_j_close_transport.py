"""One-shot technical diagnostic for delayed Cyton v3.1.2 SD responses.

The caller owns a prepared, stopped real Cyton+Daisy BoardShim session. This
workflow opens one short stock SD allocation exactly once, allows its filename
acknowledgement to arrive through bounded zero-byte response drains, streams
briefly, proves the stream has stopped and clears the serial RX path,
invokes the SD-close command exactly once, and again uses only bounded response
drains. It never changes board mode and never issues ``/0``.

This is technical validation only and cannot consume a Main Experiment slot or
become scientific evidence.
"""

from __future__ import annotations

import time
from typing import Callable, Iterable

from eeg.cyton_command_response import (
    SD_OPEN_RESULT_NOT_OPENED_FAT_PARTITION_UNAVAILABLE,
    capture_stopped_response,
    response_is_framed,
)
from eeg.cyton_delayed_response import (
    CYTON_SD_CLOSE_COMMAND,
    DEFAULT_DELAYED_DRAIN_DELAYS_S,
    DEFAULT_SERIAL_RX_CLEARANCE_MAX_READS,
    DEFAULT_SERIAL_QUIESCENCE_DRAIN_DELAYS_S,
    capture_stopped_response_with_delayed_zero_byte_drains,
    drain_cyton_serial_rx_until_cleared,
)


DIAGNOSTIC_SCHEMA = "experiment1_cyton_sd_close_transport_diagnostic.v2"
SHORT_SD_COMMAND = "a"  # stock v3.1.2: 512 blocks
STREAM_BUFFER_SIZE = 45_000


class CytonSDCloseDiagnosticError(RuntimeError):
    """Fail-closed diagnostic error carrying evidence collected before failure."""

    def __init__(self, message: str, *, evidence: dict) -> None:
        super().__init__(message)
        self.evidence = evidence


def _base_result() -> dict:
    return {
        "schema_version": DIAGNOSTIC_SCHEMA,
        "technical_validation_only": True,
        "scientific_authority": False,
        "main_slot_consumed": False,
        "hardware_used": True,
        "board_mode_changed": False,
        "default_restore_command_used": False,
        "sd_open_command": SHORT_SD_COMMAND,
        "sd_open_invocation_count": 0,
        "sd_open_zero_byte_drain_invocation_count": 0,
        "sd_open_known_not_open": False,
        "sd_close_invocation_count": 0,
        "sd_close_response": None,
        "sd_close_confirmed": False,
        "sd_close_zero_byte_drain_invocation_count": 0,
        "stream_started": False,
        "stream_stop_confirmed": False,
        "host_board_buffer_drained": False,
        "serial_rx_clearance_obj": None,
        "passed": False,
        "classification": "NOT_RUN",
    }


def run_prepared_cyton_sd_close_transport_diagnostic(
    board,
    *,
    stream_seconds: float = 1.0,
    drain_delays_s: Iterable[float] = DEFAULT_DELAYED_DRAIN_DELAYS_S,
    serial_rx_clearance_max_reads: int = DEFAULT_SERIAL_RX_CLEARANCE_MAX_READS,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> dict:
    """Run the one-shot SD-close transport diagnostic on a prepared board."""

    duration = float(stream_seconds)
    if duration <= 0:
        raise ValueError("stream_seconds must be positive")

    result = _base_result()

    mode = capture_stopped_response(board, "//", "mode_query")
    result["preflight_mode_response"] = mode
    if not response_is_framed(mode) or mode.get("board_mode") != "default":
        result["classification"] = "FAIL_DEFAULT_MODE_NOT_VERIFIED"
        raise CytonSDCloseDiagnosticError(
            "Default Cyton mode was not verified before the SD side effect",
            evidence=result,
        )

    # Opening the file is itself a side-effect boundary and is deliberately
    # invoked exactly once. The short stock `a` allocation is used only to
    # exercise the same SD writer/closer with minimal card allocation. Any
    # later collection is a zero-byte drain and cannot reopen or retry `a`.
    result["sd_open_invocation_count"] = 1
    sd_open = capture_stopped_response_with_delayed_zero_byte_drains(
        board,
        SHORT_SD_COMMAND,
        "sd_open",
        drain_delays_s=drain_delays_s,
        sleep_fn=sleep_fn,
    )
    result["sd_open_response"] = sd_open
    result["sd_open_zero_byte_drain_invocation_count"] = sd_open[
        "zero_byte_drain_invocation_count"
    ]
    if (
        response_is_framed(sd_open)
        and sd_open.get("sd_open_result")
        == SD_OPEN_RESULT_NOT_OPENED_FAT_PARTITION_UNAVAILABLE
    ):
        # Cyton v3.1.2 setupSDcard returns before file allocation/open on this
        # exact source-defined FAT-volume failure. No close command is required.
        result["sd_open_known_not_open"] = True
        result["classification"] = "SAFE_SD_NOT_OPENED_FAT_PARTITION_UNAVAILABLE"
        raise CytonSDCloseDiagnosticError(
            "Cyton explicitly reported no usable FAT16/FAT32 partition; no SD file was opened and SD close was withheld",
            evidence=result,
        )
    if not response_is_framed(sd_open) or not sd_open.get("obci_filename"):
        result["classification"] = "FAIL_SD_OPEN_ACK_UNCONFIRMED"
        raise CytonSDCloseDiagnosticError(
            "The one-shot diagnostic SD open did not yield an exact filename acknowledgement after bounded delayed collection",
            evidence=result,
        )
    result["obci_filename"] = sd_open["obci_filename"]

    try:
        board.start_stream(STREAM_BUFFER_SIZE)
    except Exception as exc:
        result["classification"] = "FAIL_STREAM_START_UNCONFIRMED"
        result["error"] = f"{type(exc).__name__}: {exc}"
        raise CytonSDCloseDiagnosticError(
            "Stream start could not be confirmed after SD open; do not issue SD close from this state",
            evidence=result,
        ) from exc
    result["stream_started"] = True

    sleep_fn(duration)

    try:
        board.stop_stream()
    except Exception as exc:
        result["classification"] = "FAIL_STREAM_STOP_UNCONFIRMED"
        result["error"] = f"{type(exc).__name__}: {exc}"
        raise CytonSDCloseDiagnosticError(
            "Stream stop could not be confirmed; SD close was withheld",
            evidence=result,
        ) from exc
    result["stream_stop_confirmed"] = True

    # Drain only BrainFlow's host ring buffer; this does not send a board command.
    try:
        board.get_board_data()
        result["host_board_buffer_drained"] = True
    except Exception as exc:
        result["host_board_buffer_drained"] = False
        result["host_board_buffer_drain_error"] = f"{type(exc).__name__}: {exc}"
        result["classification"] = "FAIL_HOST_BOARD_BUFFER_DRAIN_UNCONFIRMED"
        raise CytonSDCloseDiagnosticError(
            "Host board-buffer drain could not be confirmed; SD close was withheld",
            evidence=result,
        ) from exc

    serial_rx_clearance_obj = drain_cyton_serial_rx_until_cleared(
        board,
        max_reads=serial_rx_clearance_max_reads,
    )
    result["serial_rx_clearance_obj"] = serial_rx_clearance_obj
    if not serial_rx_clearance_obj["serial_rx_cleared"]:
        result["classification"] = "FAIL_POST_STOP_SERIAL_RX_UNCLEARED"
        raise CytonSDCloseDiagnosticError(
            "Post-stop serial RX clearance was not proven within the read bound; SD close was withheld",
            evidence=result,
        )

    # This is the only SD-close invocation. Any later collection is
    # an empty-config/zero-byte drain of the same BrainFlow-owned serial session.
    result["sd_close_invocation_count"] = 1
    close = capture_stopped_response_with_delayed_zero_byte_drains(
        board,
        CYTON_SD_CLOSE_COMMAND,
        "sd_close",
        drain_delays_s=drain_delays_s,
        sleep_fn=sleep_fn,
    )
    result["sd_close_response"] = close
    result["sd_close_zero_byte_drain_invocation_count"] = close[
        "zero_byte_drain_invocation_count"
    ]

    if response_is_framed(close) and close.get("close_result") == "closed_with_statistics":
        result["sd_close_confirmed"] = True
        result["passed"] = True
        result["classification"] = "PASS_DELAYED_SD_CLOSE_STATISTICS_RECOVERED"
        result["close_statistics"] = close.get("close_statistics")
    elif response_is_framed(close) and close.get("close_result") == "no_open_file":
        # Safe/closed response, but inconsistent with the acknowledged open, so
        # it does not pass the intended transport diagnostic.
        result["classification"] = "SAFE_CLOSED_BUT_UNEXPECTED_NO_OPEN_FILE"
    else:
        result["classification"] = "FAIL_SD_CLOSE_RESPONSE_UNCONFIRMED"

    return result


__all__ = [
    "CytonSDCloseDiagnosticError",
    "DIAGNOSTIC_SCHEMA",
    "SHORT_SD_COMMAND",
    "run_prepared_cyton_sd_close_transport_diagnostic",
]


# Historical diagnostic-call compatibility. The adapter narrows the former
# delay schedule to a finite read count and delegates to the canonical helper.
CytonJCloseDiagnosticError = CytonSDCloseDiagnosticError


def run_prepared_cyton_j_close_transport_diagnostic(
    board,
    *,
    stream_seconds: float = 1.0,
    drain_delays_s: Iterable[float] = DEFAULT_DELAYED_DRAIN_DELAYS_S,
    quiescence_drain_delays_s: Iterable[
        float
    ] = DEFAULT_SERIAL_QUIESCENCE_DRAIN_DELAYS_S,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> dict:
    read_schedule = tuple(float(value) for value in quiescence_drain_delays_s)
    if not read_schedule:
        raise ValueError("Historical diagnostic RX read schedule must not be empty")
    return run_prepared_cyton_sd_close_transport_diagnostic(
        board,
        stream_seconds=stream_seconds,
        drain_delays_s=drain_delays_s,
        serial_rx_clearance_max_reads=len(read_schedule),
        sleep_fn=sleep_fn,
    )
