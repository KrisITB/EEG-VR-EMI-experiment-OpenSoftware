"""
BrainFlow Board Manager.
Handles hardware connection, data acquisition, and LSL streaming.
"""
import asyncio
import functools
import contextlib
import importlib.metadata
import json
import logging
import math
import os
import re
import threading
import time
import uuid
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Any, Callable, Optional, Sequence

import anyio
from brainflow.board_shim import BoardShim, BrainFlowInputParams, BoardIds
from pylsl import StreamInfo, StreamOutlet, local_clock

from eeg import stop_progress
from eeg.contracts.acquisition import marker_authority_withdrawal_cause
from eeg.contracts.purpose import (
    PHYSICAL_START_PROFILES,
    PhysicalStartProfile,
    physical_start_profile,
    physical_start_profile_for_session,
    INITIAL_AUTHORITY_FIRST_FORMAL_ATTEMPT,
    continuation_refusal_text,
    main_start_refusal_text,
    run1_later_attempt_refusal_text,
)
from eeg.serial_detect import find_openbci_port
from eeg.mains_detect import detect_mains_frequency
from eeg.filters import OPENBCI_GUI_ENV_NOISE_MODE, OPENBCI_GUI_FILTER_PROFILE
from eeg.cyton_impedance_transaction import (
    RESPONSE_ACKNOWLEDGED,
    RESPONSE_AMBIGUOUS,
    RESPONSE_EXPLICIT_FAILURE,
    RESPONSE_MISSING,
    classify_stopped_response,
    complete_thread_call,
)
from eeg.cyton_command_log import log_session_event, logged_config_board
from eeg.cyton_registers import (
    BOARD_POWER_CYCLE_STEPS,
    CHANNEL_SETTINGS_RECOVERY_ADVICE,
    GLOBAL_REGISTER_POWER_CYCLE_ADVICE,
    TRAILING_REPLY_MESSAGE,
    UNREADABLE_READBACK_MESSAGE,
    expected_mismatches,
    global_register_mismatches,
    is_global_register_mismatch,
    lead_off_state,
    operator_mismatch_detail,
    query_registers_checked,
    run_start_readback_refusal,
    run_start_resume_control,
    settle_and_drain,
    trailing_reply_persisted,
)
from eeg.cyton_tty_census import tty_holder_census
from eeg.run_checks.contract import (
    CHECK_COULD_NOT_RUN_REASON_CODE,
    StoppedWindowBoard,
    could_not_run_message,
)
from eeg.cyton_settings import CytonConfigurationAuthority, normal_experiment1_channel_settings
from eeg.cyton_firmware import (
    FIRMWARE_UNKNOWN,
    default_unknown_firmware_identity,
    query_prepared_cyton_firmware,
)
from eeg.cyton_command_response import (
    ACK_EXACT_CLEAN,
    ACK_EXACT_CONTAMINATED,
    ACK_NATIVE_ERROR,
    NATIVE_OK,
    CytonStoppedCommandError,
    capture_stopped_response,
    invoke_raw_config_board,
    reply_ends_with_terminator,
    response_is_framed,
    sd_close_reply_cut_off_corrupted_statistics,
    sd_close_reply_cut_off_statistics,
    sd_close_reply_overflow_reset,
)
from eeg.cyton_delayed_response import (
    CYTON_SD_CLOSE_COMMAND,
    capture_stopped_response_with_delayed_zero_byte_drains,
    drain_cyton_serial_rx_until_cleared,
)
from eeg.rail_detection import (
    RAIL_DETECTION_POLICY_ID,
    RAILED_UV_THRESHOLD,
    rail_channel_labels,
    rail_channels_from_mask,
)
from eeg.phantom_impedance_policy import phase_absolute_max_kohm
from emulators.openbci import (
    EMULATOR_SD_SAMPLE_RATE,
    EMULATOR_STREAM_SAMPLE_RATE,
    SD_DURATION_COMMANDS,
    SyntheticOpenBCIBoard,
    display_profile_for_headset,
)

logger = logging.getLogger("eeg-vr-emi.board")

BOARD_ID = BoardIds.CYTON_DAISY_BOARD
SAMPLE_RATE = BoardShim.get_sampling_rate(BOARD_ID)
SD_SAMPLE_RATE = 250
NUM_EEG_CHANNELS = 16

# stream-loss watchdog default threshold (seconds of no new
# samples while the arming signal_state is active). This is the "reasoned
# starting point" from docs/coordination/D16_DESIGN_TO_CODE_PLAN_2026-09-08.md
# S1, NOT a QC-policy decision -- CLAUDE.md S5.1 reserves the final number
# to the operator. Kept as a named module constant, not a magic
# number, so it is easy to find and override once he sets it.
DEFAULT_STREAM_LOSS_THRESHOLD_S = 2.0


class PhysicalMainSessionState(str, Enum):
    """Authoritative lifecycle state for one physical Main SD session."""

    NO_SESSION = "no_session"
    MARKER_MODE_ESTABLISHED_SD_OPEN_NOT_ATTEMPTED = (
        "marker_mode_established_sd_open_not_attempted"
    )
    SD_OPEN_INVOKED_OUTCOME_UNCERTAIN = "sd_open_invoked_outcome_uncertain"
    SD_OPEN_CONFIRMED = "sd_open_confirmed"
    CLOSE_IN_PROGRESS = "close_in_progress"
    CLOSE_CONFIRMED_FOR_RESTORE = "close_confirmed_for_restore"
    RESTORED_CLOSED = "restored_closed"
    UNKNOWN_RECOVERY_REQUIRED = "unknown_recovery_required"


#: How a physical hardware Run start differs per acquisition purpose (Main vs
#: technical-validation: wording, session chain id and schema, identity rule,
#: accepted predecessor chain, Run labels) is ONE central table,
#: ``eeg.contracts.purpose.PHYSICAL_START_PROFILES``; the code below reads it
#: (Item 1, Option 2). A purpose with no row has no
#: physical board path.


def is_technical_physical_session(session: Any) -> bool:
    """True when a physical SD lifecycle record belongs to a marked (non-Main)
    chain. Main and legacy records carry no chain marker."""

    return physical_start_profile_for_session(session).session_chain_id is not None


def _physical_session_scope(session: Any) -> str:
    """The scope label of the chain a lifecycle record belongs to (``"Main"``
    for a Main or legacy record), used in messages."""

    return physical_start_profile_for_session(session).scope_label


def _not_established_firmware_identity() -> dict:
    return {
        "status": "not_established",
        "firmware_query_status": "not_established",
        "identity": None,
        "source_reference": None,
        "recorded_by": None,
        "physical_query_performed": False,
        "query_command": None,
        "query_attempts": 0,
        "raw_response": None,
        "raw_responses": [],
        "query_errors": [],
        "outcome_reason": "not_queried",
    }


def _usb_serial_for_port(port: str | None) -> str | None:
    """the USB serial number the host reports for the serial device at
    ``port`` (the OpenBCI dongle), or ``None`` when the host reports none. Host-side
    device enumeration only (pyserial ``list_ports``, as ``find_openbci_port``);
    nothing is sent to the dongle or the board."""

    if not port:
        return None
    try:
        import serial.tools.list_ports

        for info in serial.tools.list_ports.comports():
            if info.device == port:
                return getattr(info, "serial_number", None) or None
    except Exception:  # noqa: BLE001 -- best effort: no serial number known
        return None
    return None


def _brainflow_version() -> str | None:
    try:
        return importlib.metadata.version("brainflow")
    except importlib.metadata.PackageNotFoundError:
        return None


def marker_log_summary(marker: str) -> str:
    """
    Generate a human-readable summary of an LSL marker payload.

    Parameters
    ----------
    marker : str
        The raw marker string received from the LSL outlet.

    Returns
    -------
    str
        A summary string constructed from the marker's properties.
    """
    # Split the marker into type, separator, and payload
    marker_type, separator, raw_payload = str(marker or "").partition(":")
    
    # Return early if it's just a simple string marker with no payload
    if not separator:
        return marker_type or "UNKNOWN"

    # Attempt to parse the payload as JSON
    try:
        payload = json.loads(raw_payload)
    except json.JSONDecodeError:
        return marker_type
        
    # If the payload is not a dictionary, fallback to returning the type
    if not isinstance(payload, dict):
        return marker_type

    # Extract state variables, navigating nested dicts if necessary
    condition = payload.get("condition") if isinstance(payload.get("condition"), dict) else {}
    run_id = str(payload.get("run_id") or payload.get("session_id") or "")
    
    # The run token is the last part of the run_id
    run_token = run_id.rsplit("-", 1)[-1] if run_id else None
    
    # Fallback logic for retrieving the sequence index and visual properties
    sequence_index = payload.get("sequence_index")
    if sequence_index is None:
        sequence_index = condition.get("index")
    rate_hz = condition.get("rate_hz") or payload.get("rate_hz")
    visual_state = condition.get("visual_state") or payload.get("visual_state")
    status = payload.get("status")

    # Build the summary string dynamically based on available data
    parts = [marker_type]
    if run_token:
        parts.append(f"run={run_token}")
    if sequence_index is not None:
        parts.append(f"idx={sequence_index}")
    if rate_hz is not None:
        parts.append(f"rate={rate_hz}")
    if visual_state:
        parts.append(f"state={visual_state}")
    if status:
        parts.append(f"status={status}")
        
    return " ".join(str(part) for part in parts)


#: the two diagnostics captures that send board
#: commands through the owning session (``<``/``>`` sync pulses) or depend
#: on an undisturbed stream for minutes. The routes in
#: ``eeg.routes_diagnostics_calibration_qc`` set/clear these flags; every
#: impedance start and Run start checks them through
#: :func:`diagnostics_capture_busy_reason` so the guard works both ways.
DIAGNOSTICS_CAPTURE_BUSY_FLAGS: tuple[tuple[str, str], ...] = (
    ("_operational_qc_capture_running", "An operational-QC capture (diagnostics) is running"),
)


def diagnostics_capture_busy_reason(board_manager: Any) -> Optional[str]:
    """Plain-English reason a diagnostics capture currently owns the board,
    or ``None``. Read-only; never changes a flag."""

    for flag, reason in DIAGNOSTICS_CAPTURE_BUSY_FLAGS:
        if bool(getattr(board_manager, flag, False)):
            return reason
    return None


#: robustness: an execution bound (not a QC threshold) on how long one
#: routine may hold the stream claim. A run start (its stop window, at most
#: one radio-link recovery, ``DEFAULT_RESTORE_MAX_ATTEMPTS``-bounded ``/0``
#: restores) fits well inside 120 s; past it the worker is presumed hung and the
#: claim is freed fail-closed (configuration recovery required). The run start
#: re-checks its claim once, just before ``/4`` (``_refuse_if_run_start_claim_lost``),
#: and refuses with nothing further sent; it does not re-check before every
#: write, and a write already inside a native BrainFlow call cannot be stopped.
STREAM_CLAIM_MAX_HOLD_S = 120.0

#: robustness: at most this many acknowledged ``/0`` default-mode restore
#: attempts per restore (initial try plus two retries), then fail closed.
DEFAULT_RESTORE_MAX_ATTEMPTS = 3
DEFAULT_RESTORE_RETRY_DELAY_S = 0.05


class StreamClaimedError(RuntimeError):
    """The stream is claimed by another routine; routes answer HTTP 409."""


class StoppedCommandRefusedError(RuntimeError):
    """``send_stopped_cyton_command`` refused on a guard; nothing was sent."""


class RunStartRefused(RuntimeError):
    """A STOPPED check inside the run-start stop window refused the run (the
    ``?`` readback did not match or could not be read, or a check could not
    run). ``board_state_unknown``: what reached the wire is not known, so the
    stream is not restarted and configuration recovery is required."""

    def __init__(self, message: str, *, board_state_unknown: bool):
        super().__init__(message)
        self.board_state_unknown = bool(board_state_unknown)


class ReconnectContinuationRefused(RuntimeError):
    """A Main start with no authority but the reconnect continuation, refused before any
    board command. ``reconnect_continuation`` is the evidence the board judged (its
    ``reasons`` are the codes), so the run manager can save it in the refused Run's
    card record (methodology). The message is unchanged."""

    def __init__(self, message: str, *, reconnect_continuation: dict):
        super().__init__(message)
        self.reconnect_continuation = dict(reconnect_continuation)


class Run1LaterAttemptRefused(RuntimeError):
    """A2: a later attempt of Run 1 refused by its authority before any board
    command. ``run1_later_attempt`` is the evidence the board judged (its ``reasons`` are
    the codes), so the run manager can keep it in the refused Run's card record."""

    def __init__(self, message: str, *, run1_later_attempt: dict):
        super().__init__(message)
        self.run1_later_attempt = dict(run1_later_attempt)


#: Name the board's own enforced run-start ``?`` readback is recorded under; the
#: same name as the ``register_readback`` run check that makes the readback when
#: a controller passes it in (``eeg/run_checks/checks/register_readback.py``).
RUN_START_ENFORCED_READBACK_NAME = "register_readback"


# ---- radio-link recovery after a stop ---------------------------------------
# Hardware session 13 (benches 9-13): after `s` following a long SD-logged
# stream the radio link can stop returning the board's replies (commands still
# reach the board). One write of 30 x `//` overflows the radio's 496-byte
# outgoing buffer; its own handler soft-resets the board, which prints its
# banner ~1 s later. The board is then at defaults; an open SD file survives.
RADIO_LINK_BURST = "//" * 30
RADIO_LINK_MAX_BURSTS = 2
RADIO_LINK_DRAIN_MAX_READS = 40
RADIO_LINK_DRAIN_INTERVAL_S = 0.25
# (h, W-32) up to 10 s (was 6 s) for the board's start-up text; 40 reads of
# 0.25 s let the bound be reached. A maximum: the loop ends at the banner.
RADIO_LINK_DRAIN_BOUND_S = 10.0
RADIO_LINK_OVERFLOW_WAIT_READS = 8
RADIO_LINK_OVERFLOW_TEXT = "Board RFduino buffer overflowed"
RADIO_LINK_EXPECTED_FIRMWARE = "v3.1.2"
RADIO_LINK_RECOVERED_MESSAGE = (
    "The EEG board's radio link stopped returning replies (a known OpenBCI radio "
    "defect). The software reset the radio and restored the board's settings; "
    "recording continues."
)
#  review (option (a)) under configuration recovery
# the board's configuration is unknown, so the close never resets the radio
# (that would re-send every channel setting and clear the recovery).
SD_CLOSE_UNDER_RECOVERY_NO_WRITE_MESSAGE = (
    "The EEG board stopped replying during the SD close. Configuration recovery is "
    "required, so the board was not written to: no radio reset and no settings were "
    "sent. The SD file may still be open. Handle it at the next start: switch the board "
    "Off, power-cycle it, then choose Real."
)

# Close outcomes where the file is known closed but no `j` statistics reply was
# ever seen (so ``previous_j_confirmed`` is False); still valid predecessors.
SD_CLOSE_FILE_CLOSED_UNCONFIRMED_OUTCOMES = frozenset(
    {"closed_reply_lost", "closed_no_open_file_after_recovery"}
)
SD_CLOSE_REPLY_LOST_MESSAGE = (
    "The EEG board's radio link stopped returning replies at the end of the recording. "
    "The software reset the radio and restored the board's settings, then asked the board "
    "to close the recording a second time and again heard nothing. The board stays silent "
    "on that command only when no recording is open, so the first close had already "
    "worked and only its reply was lost. The card itself cannot show whether a file was "
    "closed, so this rests on the board firmware's rule (a silent reply means no file is "
    "open), not on a check of the card. The Run continues."
)
# PROPOSED extension (held) the
# close reply began with the board's close statistics but was cut off.
SD_CLOSE_REPLY_CUT_OFF_MESSAGE = (
    "The EEG board's radio link stopped returning replies at the end of the recording. "
    "The board began its reply to the close command, but the reply was cut off before it "
    "finished. The software reset the radio and restored the board's settings, then asked "
    "the board to close the recording a second time and again received no complete reply. "
    "The board starts that reply only when it closes an open recording, so the recording "
    "was closed and only the rest of its reply was lost. The card itself cannot show whether "
    "a file was closed, so this rests on the board firmware's reply, not on a check of the "
    "card. The Run continues."
)
# (Run 4) the close reply began
# with the board's close statistics, was cut off, and had one damaged character in
# its last line. It takes the same lost-reply path as a cut-off reply.
SD_CLOSE_REPLY_CUT_OFF_CORRUPTED_MESSAGE = (
    "The EEG board's radio link stopped returning replies at the end of the recording. "
    "The board began its reply to the close command, but the reply was cut off before it "
    "finished and one character in it was damaged. The software reset the radio and "
    "restored the board's settings, then asked the board to close the recording a second "
    "time and again received no complete reply. The board starts that reply only when it "
    "closes an open recording, so the recording was closed and only the rest of its reply "
    "was lost. The card itself cannot show whether a file was closed, so this rests on the "
    "board firmware's reply, not on a check of the card. The Run continues."
)
# a damaged reply to the SECOND close command (after the radio reset) is
# not accepted: the link is not proven good, so the close fails closed.
SD_CLOSE_REPLY_CORRUPTED_AFTER_RECOVERY_MESSAGE = (
    "The EEG board's reply to the close command was damaged again after the software reset "
    "the radio and asked the board a second time, so the end of the recording could not be "
    "confirmed. The Run stops here."
)
# the close reply was the board's radio-buffer overflow text (soft reset) in
# place of the close statistics; the file was being closed, only the reply was lost.
SD_CLOSE_REPLY_OVERFLOW_RESET_MESSAGE = (
    "The EEG board's radio link stopped returning replies at the end of the recording. "
    "The board answered the close command with its own radio-buffer overflow message "
    "(it had started the close statistics and then reset its radio) instead of the close "
    "statistics. The software reset the radio and restored the board's settings, then asked "
    "the board to close the recording a second time and received no complete reply. The "
    "board starts the close statistics only when it closes an open recording, so the "
    "recording was closed and only its reply was lost. The card itself cannot show "
    "whether a file was closed, so this rests on the board firmware's reply, not on a "
    "check of the card. The Run continues."
)
# the board's buffer-overflow text came back after the radio reset too, or a
# second reply of any other incomplete kind followed a first overflow reply:
# the link is not proven good, so the close fails closed.
SD_CLOSE_REPLY_OVERFLOW_AFTER_RECOVERY_MESSAGE = (
    "The EEG board's reply to the close command was again not a complete reply after the "
    "software reset the radio and asked the board a second time (the board's "
    "radio-buffer overflow message came first), so the end of the recording could not be "
    "confirmed. The Run stops here."
)
# the FIRST close reply was silent, the SECOND began and was cut off.
SD_CLOSE_REPLY_SILENT_THEN_CUT_OFF_MESSAGE = (
    "The EEG board's radio link stopped returning replies at the end of the recording: "
    "the board gave no reply to the close command. The software reset the radio and "
    "restored the board's settings, then asked the board to close the recording a second "
    "time. The board began its reply to that second close command, but the reply was cut "
    "off before it finished. The board starts that reply only when it closes an open "
    "recording, so the recording was closed and only the rest of its reply was lost. The "
    "card itself cannot show whether a file was closed, so this rests on the board "
    "firmware's reply, not on a check of the card. The Run continues."
)
SD_CLOSE_REPLY_SHAPE_SILENT = "silent"
SD_CLOSE_REPLY_SHAPE_CUT_OFF = "cut_off_close_statistics"
# cut off AND one damaged byte in the last, unfinished line.
SD_CLOSE_REPLY_SHAPE_CUT_OFF_CORRUPTED = "cut_off_corrupted_close_statistics"
# the reply is the board's radio-buffer overflow / soft-reset text (2026-12-06).
SD_CLOSE_REPLY_SHAPE_OVERFLOW_RESET = "overflow_reset_close_statistics"
# Lost-reply shapes whose reply BEGAN the close statistics (the firmware starts
# them only when it closes an open file).
SD_CLOSE_REPLY_SHAPES_STATISTICS_BEGUN = frozenset({
    SD_CLOSE_REPLY_SHAPE_CUT_OFF,
    SD_CLOSE_REPLY_SHAPE_CUT_OFF_CORRUPTED,
    SD_CLOSE_REPLY_SHAPE_OVERFLOW_RESET,
})
# Shapes of a FRAMED second `j` reply (recorded with the reply sequence only).
SD_CLOSE_REPLY_SHAPE_FULL = "full_close_statistics"
SD_CLOSE_REPLY_SHAPE_NO_OPEN_FILE = "no_open_file"
# sequences that contradict the firmware rule the cut-off path relies on
# (the close statistics begin only when an open file is closed, so after one
# cut-off reply the file is closed and a second `j` cannot start them again).
# Flagged loudly in the evidence and the trace; the Run is NOT stopped for them.
SD_CLOSE_REPLY_SEQUENCES_INCONSISTENT_WITH_FIRMWARE_RULE = frozenset({
    (SD_CLOSE_REPLY_SHAPE_CUT_OFF, SD_CLOSE_REPLY_SHAPE_CUT_OFF),
    (SD_CLOSE_REPLY_SHAPE_CUT_OFF, SD_CLOSE_REPLY_SHAPE_FULL),
    # a damaged cut-off first reply also began the statistics.
    (SD_CLOSE_REPLY_SHAPE_CUT_OFF_CORRUPTED, SD_CLOSE_REPLY_SHAPE_CUT_OFF),
    (SD_CLOSE_REPLY_SHAPE_CUT_OFF_CORRUPTED, SD_CLOSE_REPLY_SHAPE_FULL),
})


#: The radio's soft reset (`v`) returns EVERY board setting to its boot default.
#: Each board command the app sends at Connect, Arm or Run start is listed here
#: with what happens to its effect across that reset: ``restored`` (re-applied
#: and verified by ``_radio_link_restore_settings``), ``reset_default`` (the boot
#: default is the state the Run relies on), ``resent_before_use`` (sent again
#: before it is next needed), ``query`` / ``stream_control`` / ``caller`` (no
#: persistent state; the interrupted caller redoes its own step) or
#: ``survives_reset`` (the open SD file is not touched by the reset).
#: ``tests/test_radio_link_recovery_d74.py`` fails if a command the app sends
#: in those flows is missing from this table.
RADIO_LINK_STATE_COVERAGE: dict[str, tuple[str, str]] = {
    "x": ("restored", "channel settings x...X: _establish_hardware_configuration, acknowledged per channel, then checked by the `?` readback"),
    "z": ("restored", "lead-off z...Z: _establish_hardware_configuration, then checked by the `?` readback"),
    "/4": ("restored", "marker board mode: set and verified by `//` in _radio_link_restore_settings"),
    "/0": ("reset_default", "default board mode is the reset state, verified by `//`"),
    ">": ("reset_default", "timestamp mode OFF is the reset state; `>` only ever restores OFF"),
    "<": ("resent_before_use", "timestamp sync pulse: sent inside every sync-pulse window (live_sync_pulse_driver), never relied on outside it"),
    "`": ("resent_before_use", "marker frame bytes: sent per event in marker mode"),
    "//": ("query", "board-mode query"),
    "?": ("query", "register readback, used to verify the restored settings (16 channels)"),
    "V": ("query", "firmware query"),
    "s": ("stream_control", "stop; the caller restarts its own stream"),
    "b": ("stream_control", "start; the caller restarts its own stream"),
    "j": ("caller", "SD close: sent by the caller once the link is confirmed"),
    "sd_open": ("survives_reset", "SD open (A, S, F, G, H, J, K, L, a): the open file is not touched by the reset"),
}

#: Settings the app never sets, so the board holds its boot default whether it
#: was power-cycled or radio-reset: sample rate (`~`), channel count (`c`/`C`),
#: accelerometer/aux (`n`/`N`).
RADIO_LINK_SETTINGS_NEVER_SENT = frozenset({"~", "c", "C", "n", "N"})


class RadioLinkRecoveryFailed(RuntimeError):
    """The radio link did not come back; ``record`` is the recovery evidence."""

    def __init__(self, message: str, record: dict):
        super().__init__(message)
        self.record = dict(record)


# Total time allowed for the Cyton "Corresponding SD file OBCI_xx.TXT" reply after
# the SD-open command. Source: the reply arrived 1.2 s late in 2 of 5 starts on
# (3 good starts had it at once), so 2 s is too thin; 3.0 s gives 2.5x
# margin over the measured 1.2 s. The command is sent once; only empty reads follow.
# (h, W-30) 5.0 s. A maximum -- the wait ends when the reply arrives.
SD_FILENAME_ACK_DEADLINE_S = 5.0
# plan C5: the first card-close `j` reply starts about 1.0 s after the send, right at
# BrainFlow's read cutoff, and was classed as silence (radio lock) in about 30 % of
# TV closes and 6 of 11 on 2 Dec; the 30 x `//` burst that followed soft-reset the
# board every time (49/49). Same maximum as the SD-open reply: 5.0 s, ending when
# the reply arrives; the command is sent once and only empty reads follow.
SD_CLOSE_ACK_DEADLINE_S = 5.0
_SD_ACK_SLEEP = time.sleep  # indirection so tests need not really sleep


def _ack_drain_delays(deadline_s: float) -> tuple[float, ...]:
    """Sleep schedule before each re-read; its sum equals ``deadline_s``."""

    delays: list[float] = []
    remaining = float(deadline_s)
    for step in (0.25, 0.75):
        take = min(step, remaining)
        if take > 0:
            delays.append(take)
            remaining -= take
    while remaining > 1e-9:
        take = min(1.0, remaining)
        delays.append(take)
        remaining -= take
    return tuple(delays)


async def _complete_worker_call(method: Callable[..., Any], *args: Any) -> Any:
    """Run a blocking board bring-up on a worker thread and own it to the end (P7).

    A board bring-up cannot be interrupted half-way, so a cancellation of the
    awaiting coroutine waits for the worker to return first: the caller's
    ``async with self._lock`` is therefore still held until the board is in the
    state the worker left it in.  Then the worker's own exception, if it raised,
    propagates as it would have uncancelled (its cleanup has already run);
    otherwise the cancellation is raised.  The old on-loop bring-up could not be
    cancelled mid-way either; its caller saw the cancellation at its next await,
    with the bring-up complete.

    Two kinds of cancellation reach this coroutine:

    * native (edge) ``task.cancel()``: each request raises once at the await;
      the first ``CancelledError`` caught is kept and re-raised after the worker
      returns (same object, so its message and identity are preserved);
    * anyio's LEVEL cancellation (Starlette and the TestClient run handlers in
      anyio cancel scopes): a cancelled scope re-delivers ``task.cancel()`` on
      every loop cycle while the task waits.  The wait therefore runs inside a
      shielded anyio scope, so it is not re-cancelled on every cycle (the loop
      thread would spin for the whole bring-up); after the worker returns, one
      checkpoint outside the shield lets the scope deliver its own cancellation,
      which the scope then recognises and catches (``cancelled_caught``).
    """

    worker = asyncio.ensure_future(asyncio.to_thread(method, *args))
    caught: BaseException | None = None
    with anyio.CancelScope(shield=True):
        while True:
            try:
                await asyncio.shield(worker)
            except asyncio.CancelledError as exc:
                if caught is None:
                    caught = exc
                if not worker.done():
                    continue
            except BaseException:  # noqa: BLE001 - re-raised by worker.result below
                pass
            break
    result = worker.result()
    if caught is not None:
        raise caught
    # A level (anyio) cancellation requested during the bring-up is delivered here.
    await asyncio.sleep(0)
    return result


class BrainFlowManager:
    # Run-check redesign B: the run-start stop window (``prepare_run_start``)
    # is open only between its stop and its `/4`; the window-only port methods
    # refuse outside it.
    _run_start_window_open = False
    _run_start_window_readback_done = False
    _run_start_window_readback_result: dict | None = None
    #: The stream-claim token ``run_start_off_the_loop`` holds while a run start
    #: runs (None otherwise); re-checked just before ``/4``.
    _run_start_claim_token: int | None = None

    """
    Wraps BrainFlow board lifecycle and LSL outlet creation.
    
    This class handles connecting to hardware (or an emulator), starting 
    data streams, managing LSL outlets for EEG and markers, and updating 
    emulator state dynamically.
    """

    def __init__(self) -> None:
        """
        Initialize the BrainFlowManager with default state.
        
        Parameters
        ----------
        None

        Returns
        -------
        None
        """
        # Board instance and streaming state tracking
        self.board: Optional[BoardShim] = None
        # Session 13d P1: ONE BoardShim per port, retained across failed starts,
        # disconnects and reconnects. Two live objects with the same (board id,
        # params) share one native key, and BoardShim.__del__ of a stale one
        # releases the live session. Only _release_retained_shim / _safe_release
        # ever release the native session -- never garbage collection.
        self._hw_shim: Optional[BoardShim] = None
        self._hw_shim_port: Optional[str] = None
        # Session 13d P2: monotonic time the last marker command (backtick prefix)
        # finished, so the stop `s` can be held until a quiet gap has passed.
        self._last_marker_command_end_monotonic: Optional[float] = None
        self.is_streaming: bool = False
        
        # Async lock to ensure thread-safe start/stop operations
        self._lock = asyncio.Lock()
        self._impedance_lock = asyncio.Lock()
        # BLOCKER) the app's own real running event loop, once bound
        # bind_running_loop -- the loop self._lock/self._impedance_lock
        # actually become bound to on first use, since asyncio.Lock lazily
        # binds to whichever loop first awaits it. A cross-loop caller
        # (e.g. eeg_preflight.py's real-hardware sub-checks, run on a
        # worker thread today) can schedule work onto THIS SAME loop via
        # asyncio.run_coroutine_threadsafe instead of creating a second,
        # independent event loop that can never share these locks.
        # ``None`` until something calls bind_running_loop --
        # POST /api/arm binds it; see that method's own docstring.
        self._event_loop: asyncio.AbstractEventLoop | None = None

        # State flags and environment configurati: the claim lock/owner must exist before the first (False) set of
        # the _impedance_running property below.
        self._marker_cycle_flag_lock = threading.Lock()
        # single-flight lock for send_board_command and for a whole
        # physical semantic marker frame (see board_command_lock). A frame takes
        # this lock first, then the stream claim; taking the claim never blocks
        # (it refuses when held), so the two cannot deadlock.
        self._board_command_lock = threading.RLock()
        # the last connect/Arm register readback comparison (evidence).
        self.last_d127_register_check: dict | None = None
        # plan line 2: how the previous physical connection ended (taken at
        # release, before the release resets the lifecycle record). In-process only.
        self._previous_connection_end: dict | None = None
        # the dongle's USB serial number for THIS connection (read once at
        # connect, host side; None when the host reports none).
        self.dongle_usb_serial: str | None = None
        self._stream_claim_owner: str | None = None
        self._stream_claim_token: int = 0
        self._stream_claim_acquired_monotonic: float | None = None
        self._stream_claim_max_hold_s: float = STREAM_CLAIM_MAX_HOLD_S
        self._impedance_running: bool = False
        self._impedance_active_channel: int | None = None
        self._impedance_progress_index: int | None = None
        self._impedance_progress_total: int | None = None
        self._physical_streaming: bool = False
        self.connection_generation: int = 0
        self.connection_identity: str | None = None
        self._semantic_marker_mode_generation: int | None = None
        self.semantic_marker_transport_status: str = "inactive"
        self._physical_main_session_state = PhysicalMainSessionState.NO_SESSION
        self.physical_sd_session: dict = {
            "open_state": "inactive",
            "lifecycle_state": self._physical_main_session_state.value,
            "connection_generation": None,
        }
        # Technical-validation chain separation
        # ``physical_sd_session`` is the ONE device lifecycle
        # record (one board, one SD card). While it holds a technical-
        # validation record, Main's predecessor chain reads this copy of the
        # record that was retained before the first technical session instead
        # (``_main_chain_retained_session``), so a technical history can never
        # satisfy, or change, a Main start's chain classification.
        self._main_chain_session_before_technical: dict = dict(self.physical_sd_session)
        # OpenBCI documents that each SD open increments the hexadecimal
        # OBCI_XX.TXT counter (wrapping FF -> 00).  The acknowledgement is
        # still authoritative: a repeated name can overwrite an earlier file,
        # so never infer uniqueness from the command sequence alone.  Scope
        # observed names to one connection/card session; replacing a card is a
        # stopped/disconnected operation and therefore establishes a new key.
        # https://docs.openbci.com/Cyton/CytonSDCard/#file-naming
        self._physical_sd_filenames_by_card_session: dict[
            tuple[int, str], set[str]
        ] = {}
        self.configuration_authority = CytonConfigurationAuthority()
        self.recovery_required: bool = False
        self.recovery_reason: str | None = None
        # Radio-link recoveries after a stop (one record each, in order) and
        # the one plain-words line the operator screens show for the latest.
        self.radio_link_recoveries: list[dict] = []
        self.radio_link_notice: dict | None = None
        # What "Stop this Run now" is doing (display only; eeg/stop_progress.py).
        self.stop_progress = stop_progress.StopProgress()
        # Latest `?` register readback and the (connection, authority,
        # generation) it was valid for -- see lead_off_status.
        self.last_register_readback: dict | None = None
        self._register_readback_validity: tuple | None = None
        self.firmware_identity: dict = _not_established_firmware_identity()
        self.filter_mode: str = "full"  # Mode for WebSocket filtering
        self.mains_freq = detect_mains_frequency()  # Auto-detect mains frequency
        self.sample_rate = SAMPLE_RATE
        self.sd_sample_rate = SD_SAMPLE_RATE
        self.board_id = BOARD_ID
        self.source_mode = "idle"
        self.railed_channels: set[int] = set()
        self._live_rail_observation: dict | None = None
        self.impedance_evidence_root = Path("data") / "operational_qc" / "impedance_measurements"
        # same overridable-default shape as impedance_evidence_root above --
        # eeg.operational_qc.contact_record.write_contact_record/
        # find_latest_contact_record read this when no explicit data_root is
        # passed, so a test can redirect writes without touching tracked
        # data/ (see tests/test_eeg_preflight.py's _seed_contact_record).
        self.contact_record_root = Path("data") / "operational_qc" / "contact_records"

        # LSL outlets for streaming data and markers out
        self.lsl_eeg_outlet: Optional[StreamOutlet] = None
        self.lsl_marker_outlet: Optional[StreamOutlet] = None

        # Hardware references and external services
        self.eeg_channels: list[int] = []
        self.serial_port: Optional[str] = None
        self.protocol_recording_service = None
        self.emulator_test_data_recorder = None

        # transport-boundary stream-loss watchdog. Threshold
        # is a proposed default from docs/coordination/
        # D16_DESIGN_TO_CODE_PLAN_2026-09-08.md S1 ("a reasoned starting
        # point"), not a QC-policy decision -- CLAUDE.md S5.1 reserves the
        # final number to the operator; it is a named constant here
        # so it is easy to find and override, not silently baked.
        self.stream_loss_threshold_s: float = DEFAULT_STREAM_LOSS_THRESHOLD_S
        self.stream_loss_detected: bool = False
        # plan A1 (pm339 Q7): called (on the stream loop) on the latch's edge with
        # ``{"detected_at", "last_good_sample_at"}``; a listener only schedules work.
        self.stream_loss_listeners: list[Callable[[dict], Any]] = []
        self.stream_loss_detected_at: Optional[float] = None
        self.stream_loss_last_good_sample_at: Optional[float] = None
        self._stream_loss_last_successful_sample_monotonic: Optional[float] = None
        # Session 13e: when the stream reader last polled the board at all
        # (every record_sample_batch_result call is one poll, whatever it
        # returned), and the length of the last pause between two polls that
        # reached stream_loss_threshold_s.  Diagnostic only -- no gate reads
        # these to pass or refuse; they let a server-side reader pause be told
        # apart from a board that stopped delivering.
        self._stream_reader_last_poll_monotonic: Optional[float] = None
        self.stream_reader_last_pause_s: Optional[float] = None
        # Set True only around a routine that legitimately stops and
        # restarts the physical stream while self.is_streaming stays True
        # (configuration recovery, the physical Main SD open/close
        # lifecycle) -- on the. This is
        # deliberately a separate flag from _impedance_running/
        # recovery_required: those drive the operator-facing signal_state
        # label: this one is the transport-truth signal the watchdog itself
        # needs, and is set/cleared only by the specific owning routines.
        self._stream_loss_watchdog_suspended: bool = False
        # Arm step 7's stop/marker-check/restart worker is in flight; the
        # worker owns cleanup, and recovery / register readback / a second
        # cycle refuse while it runs.

        # (SIGNATURES.md S3.1-S3.4) the outcome of the most
        # recent hardware open attempt's device-node diagnosis. Populated
        # fresh on every hardware start/reopen_hardware_session attempt
        # cleared on the next successful open of *either* kind -- hardware
        # or emulator
        # so a stale hardware fault never survives an
        # operator's emulator fallback. Callers must not cache this across a
        # later attempt. Two real hazards, not the auto-detect path's
        # replug/rename (that path always calls find_openbci_port fresh
        # so it cannot go stale that way)
        #   (a) pinned mode (`serial_port` passed explicitly to `start`)
        #       `find_openbci_port` is never called, so
        #       `device_node_present` reflects a direct `os.path.exists`
        #       check on the pinned path at fault time, not a discovery scan
        #       see the failure branch below.
        #   (b) the window between a hardware fault and whichever open
        #       clears it: read this field only as "as of the last open
        #       attempt", never as a live/polled hardware state.
        self.last_open_attempt_diagnosis: Optional[dict] = None

    @property
    def is_emulator(self) -> bool:
        """
        Check if the manager is currently running in emulator mode.

        Returns
        -------
        bool
            True if connected to the synthetic emulator, False otherwise.
        """
        # Verify both the active mode string and the underlying board class
        return self.source_mode == "emulator" and isinstance(self.board, SyntheticOpenBCIBoard)

    def bind_running_loop(self, loop: asyncio.AbstractEventLoop | None = None) -> None:
        """Record the event loop this manager's ``self._lock``/
        ``self._impedance_lock`` are meant to be used.

        ``eeg/routes_arm.py``'s ``POST /api/arm`` calls this before running
        ``attempt_arm`` on a worker thread (``asyncio.to_thread``), so the app's
        running loop is bound by the time Arm's checks run.
        ``eeg.eeg_preflight._run_bounded_coroutine`` (which would schedule onto
        this loop) still has no caller; it is kept, tested, for a future
        coroutine-based check.

        Idempotent and safe to call more than once (a restart/reconnect
        may run on a different loop than the previous one) -- always
        overwrites rather than refusing a second call.
        """

        self._event_loop = loop if loop is not None else asyncio.get_running_loop()

    async def start(self, serial_port: str | None = None, emulator: bool = False) -> dict:
        """
        Start the EEG stream. Connects to hardware or an emulator.

        Parameters
        ----------
        serial_port : str, optional
            The serial port to connect to. If None, auto-detection is attempted.
        emulator : bool, optional
            If True, starts a synthetic emulator instead of hardware. Default is False.

        Returns
        -------
        dict
            A status dictionary detailing the stream configuration.

        Raises
        ------
        RuntimeError
            If board initialization or stream start fails.
        """
        async with self._lock:
            # Check if we are already streaming to prevent duplicate initialization
            if self.is_streaming:
                return {
                    "status": "already_streaming",
                    "serial_port": self.serial_port,
                    "source": self.source_mode,
                    "sample_rate": self.sample_rate,
                    "sd_sample_rate": self.sd_sample_rate,
                    "mains_freq_hz": self.mains_freq,
                    "filter_mode": self.filter_mode,
                    "filter_profile": OPENBCI_GUI_FILTER_PROFILE,
                    "env_noise_mode": OPENBCI_GUI_ENV_NOISE_MODE,
                    "hardware_identity": self.hardware_identity(),
                }

            # P7 (campaign sessi: one 38.8 s loop hold at the EEG
            # connect) the bring-up below is synchronous -- BrainFlow
            # prepare_session, the stopped firmware query, 32 acknowledged
            # channel commands (about 1 s each on the real board) and
            # start_stream -- so it runs on a worker thread. self._lock stays
            # held until the worker has returned, so stop/reopen/a second
            # start still wait for the whole bring-up exactly as before.
            if emulator:
                return await _complete_worker_call(self._start_emulator)
            return await _complete_worker_call(self._start_hardware, serial_port)

    def _start_hardware(self, serial_port: str | None) -> dict:
        """The synchronous hardware bring-up of ``start``; runs on a worker thread.

        Holds ``board_command_lock`` throughout, so no ``send_board_command``
        from any thread can reach the board between two bring-up commands
        (the bring-up used to run on the event loop, where nothing else ran).
        The steps, their order, retries and error handling are unchanged.

        Hazard for future changes: any code that takes
        ``board_command_lock`` SYNCHRONOUSLY ON THE LOOP THREAD while a connect
        runs would block the loop for the REST of the bring-up (up to ~39 s on
        the real board), and a loop-thread BrainFlow call would wait on
        BrainFlow's native lock for the native call in flight (~1 s for a
        ``config_board``, several seconds for ``prepare_session``). Two
        loop-thread paths take the lock today: the abort RUN_END
        (``ProtocolConductor._emit_abort_run_end``, synchronous by design) and
        the operational-QC sync pulse (``BrainFlowSessionSyncAdapter.write`` via
        ``routes_diagnostics_calibration_qc``). Neither can run during a
        connect: the first needs a running Run on a hardware stream with
        marker authority, the second an open raw stream tap; a connect has
        neither. Keep it that way, or move such a path off the loop first.
        """

        with self._board_command_lock:
            return self._start_hardware_locked(serial_port)

    def _start_hardware_locked(self, serial_port: str | None) -> dict:
        # Hardware setup: auto-detect port if not provided.
        # (SIGNATURES.md S3.1) a caller resuming/reopening must never
        # pass a cached serial_port through here -- find_openbci_port
        # is always re-run fresh unless a port is pinned explicitly by
        # the caller for this one call (SIGNATURES.md S5's "pinned mode"
        # exception). reopen_hardware_session below never pins.
        port = serial_port or find_openbci_port()
        if not port:
            # No matching serial device found at all: the S1.4 "dongle
            # pull" signature (device node vanished). Meaningful only
            # for this fresh attempt -- see last_open_attempt_diagnosis
            # docstring at __init__.
            self.last_open_attempt_diagnosis = {
                "device_node_present": False,
                "reason": "no_matching_serial_device_found",
            }
            raise RuntimeError("Could not auto-detect OpenBCI USB dongle. Please set SERIAL_PORT env var.")

        # Configure BrainFlow parameters for the physical board
        params = BrainFlowInputParams()
        params.serial_port = port

        BoardShim.enable_dev_board_logger()

        self.board = self._acquire_hardware_shim(port, params)
        self.serial_port = port
        self.dongle_usb_serial = _usb_serial_for_port(port)
        self.eeg_channels = BoardShim.get_eeg_channels(BOARD_ID)
        self.firmware_identity = _not_established_firmware_identity()
        try:
            # Prepare the session, then explicitly establish the frozen
            # Experiment 1 normal configuration while stopped.  This is
            # acknowledged command state, not physical register readback.
            self._prepare_session_with_one_retry()
            self.connection_generation += 1
            self.connection_identity = str(uuid.uuid4())
            self._clear_physical_marker_authority("new physical board session")
            self._physical_main_session_state = PhysicalMainSessionState.NO_SESSION
            self.physical_sd_session = {
                "open_state": "inactive",
                "lifecycle_state": self._physical_main_session_state.value,
                "connection_generation": self.connection_generation,
            }
            self._live_rail_observation = None
            self.configuration_authority = CytonConfigurationAuthority()
            self._query_firmware_identity()
            self._establish_hardware_configuration()
            # every board connect reads the settings back (stream not yet
            # started) and compares them. A mismatch or an unreadable
            # reply leaves the board connected but stopped for recovery (no Run
            # or Arm is admitted). On the CONNECT path only: radio-link recovery
            # also calls _establish_hardware_configuration and does its own `?`.
            self._d127_register_check("connect")
            # (SIGNATURES.md S3.2/S1.8) a transient
            # channel-config failure was observed once, on the very
            # first start_stream after a hot replug -- a plain retry
            # (no re-prepare) succeeded. Retry that specific step, not
            # the whole open, and only a bounded number of times.
            self._start_stream_with_retry(45000)
            self._physical_streaming = True
        except Exception as exc:
            logger.error("Board start failed: %s", exc)
            # a resolved `port` does NOT mean the
            # device node is present -- when `serial_port` is pinned,
            # `find_openbci_port` above is never called (S5's "pinned
            # mode" short-circuit) and no node is ever inspected, so
            # recording `True` unconditionally would report a stale/
            # renamed pinned port as "board off" when it is really
            # "dongle gone". Stat the node at the moment the fault is
            # caught -- not assumed, and not sampled back at
            # port-resolution time (which can itself be ~1 s stale,
            # SIGNATURES.md S1.5) -- so the S1.4 discriminator is honest
            # on both the auto-detect and the pinned-serial_port paths.
            try:
                node_present = os.path.exists(port)
            except OSError:
                node_present = None
            self.last_open_attempt_diagnosis = {
                "device_node_present": node_present,
                "reason": str(exc),
            }
            cleanup_error = self._safe_release()
            suffix = f"; cleanup also failed: {cleanup_error}" if cleanup_error else ""
            raise RuntimeError(f"Board start failed: {exc}{suffix}") from exc

        # A successful open makes any earlier fault diagnosis stale --
        # it must not be read as if it still applied.
        self.last_open_attempt_diagnosis = None

        # Cache essential board metadata
        self.sample_rate = SAMPLE_RATE
        self.sd_sample_rate = SD_SAMPLE_RATE
        self.source_mode = "hardware"

        # Create LSL outlets to broadcast live data
        self._create_lsl_outlets()

        self.is_streaming = True
        self.reset_stream_loss_watchdog()
        logger.info("Streaming started on %s.", port)
        return {
            "status": "streaming",
            "serial_port": port,
            "source": self.source_mode,
            "sample_rate": self.sample_rate,
            "sd_sample_rate": self.sd_sample_rate,
            "mains_freq_hz": self.mains_freq,
            "filter_mode": self.filter_mode,
            "filter_profile": OPENBCI_GUI_FILTER_PROFILE,
            "env_noise_mode": OPENBCI_GUI_ENV_NOISE_MODE,
            "hardware_identity": self.hardware_identity(),
        }

    def _release_retained_shim(self, reason: str) -> None:
        """Explicitly release the retained shim's native session if it is prepared.

        Tolerant: a failure is logged, never raised (the caller is about to reuse
        or replace the shim). This is the only non-``_safe_release`` release path.
        """
        shim = self._hw_shim
        if shim is None:
            return
        try:
            prepared = bool(shim.is_prepared())
        except Exception as exc:  # noqa: BLE001
            logger.warning("Retained BoardShim prepared-state check failed (%s): %s", reason, exc)
            return
        if not prepared:
            return
        logger.info("Releasing retained BoardShim session (%s).", reason)
        log_session_event("release_retained", port=self._hw_shim_port, board_id=BOARD_ID, detail=reason)
        try:
            shim.stop_stream()
        except Exception as exc:  # noqa: BLE001
            logger.warning("stop_stream error releasing retained BoardShim: %s", exc)
        try:
            shim.release_session()
        except Exception as exc:  # noqa: BLE001
            logger.warning("release_session error releasing retained BoardShim: %s", exc)
            log_session_event("release_retained_failed", port=self._hw_shim_port, board_id=BOARD_ID,
                              detail=f"{type(exc).__name__}: {exc}")

    def _acquire_hardware_shim(self, port: str, params) -> BoardShim:
        """Return the one BoardShim for ``port``, constructing it only if none exists.

        A retained shim for a different port is released explicitly and replaced.
        A retained shim for this port that is still prepared (an unconfirmed earlier
        release) is released explicitly before it is reused, so prepare never runs
        over a live key.
        """
        if self._hw_shim is not None and self._hw_shim_port != port:
            self._release_retained_shim(f"port changed {self._hw_shim_port} -> {port}")
            self._hw_shim = None
            self._hw_shim_port = None
        if self._hw_shim is None:
            self._hw_shim = BoardShim(BOARD_ID, params)
            self._hw_shim_port = port
            logger.info("BoardShim constructed for %s (id %s)", port, BOARD_ID)
            log_session_event(
                "construct", port=port, board_id=BOARD_ID,
                detail=f"params_serial_port={getattr(params, 'serial_port', None)}",
            )
        else:
            self._release_retained_shim("retained shim found prepared before reuse")
        return self._hw_shim

    #: Short pause before the single BOARD_NOT_READY retry of prepare_session.
    PREPARE_RETRY_PAUSE_S = 1.5

    def _prepare_retry_sleep(self, seconds: float) -> None:
        time.sleep(seconds)

    def _prepare_session_with_one_retry(self) -> None:
        """``prepare_session`` with ONE bounded retry for BOARD_NOT_READY.

        Session 9: the board can answer BOARD_NOT_READY just after power-on.
        Exactly one retry after a short pause, logged as a retry; a second
        failure is refused with a plain message. Any other error is not
        retried. Never an unbounded loop.
        """
        port = getattr(self, "_hw_shim_port", None) or self.serial_port
        log_session_event("prepare", port=port, board_id=BOARD_ID, detail="attempt=1")
        try:
            self.board.prepare_session()
            log_session_event("prepared", port=port, board_id=BOARD_ID, detail="attempt=1")
            return
        except Exception as exc:  # noqa: BLE001 - re-raised below
            log_session_event("prepare_failed", port=port, board_id=BOARD_ID,
                              detail=f"attempt=1 {type(exc).__name__}: {exc}")
            if "BOARD_NOT_READY" not in str(exc):
                raise
            first_error = exc
        logger.warning(
            "prepare_session retry 1/1 after BOARD_NOT_READY (%s); pausing %.1f s",
            first_error,
            self.PREPARE_RETRY_PAUSE_S,
        )
        # Drop the failed attempt's exception reference so no traceback keeps
        # an object alive (Session 13d P1).
        first_error = None
        self._prepare_retry_sleep(self.PREPARE_RETRY_PAUSE_S)
        log_session_event("prepare", port=port, board_id=BOARD_ID, detail="attempt=2")
        try:
            self.board.prepare_session()
            log_session_event("prepared", port=port, board_id=BOARD_ID, detail="attempt=2")
        except Exception as exc:  # noqa: BLE001
            log_session_event("prepare_failed", port=port, board_id=BOARD_ID,
                              detail=f"attempt=2 {type(exc).__name__}: {exc}")
            raise RuntimeError(
                f"The EEG board is not ready ({exc}; retried once) -- "
                "switch the board off and on, then try again."
            ) from exc

    def _start_stream_with_retry(self, buffer_size: int, *, attempts: int = 2) -> None:
        """Start streaming, retrying once on failure.

        SIGNATURES.md S1.8: a transient CH16 channel-config failure was
        observed once, immediately after a hot replug, on the very first
        ``start_stream()`` call; a plain retry of ``start_stream()`` alone
        (no re-``prepare_session()``) succeeded on real hardware. ``attempts``
        is deliberately small -- this absorbs one observed transient, not a
        general reconnect loop (that is a dead transport, and belongs to
        ``reopen_hardware_session()``/the stream-loss watchdog, not to a
        tight retry here).
        """
        last_exc: Exception | None = None
        for attempt in range(1, max(1, attempts) + 1):
            try:
                self.board.start_stream(buffer_size)
                return
            except Exception as exc:  # noqa: BLE001 - re-raised below if exhausted
                last_exc = exc
                logger.warning(
                    "start_stream attempt %d/%d failed: %s", attempt, attempts, exc
                )
        assert last_exc is not None
        raise last_exc

    async def reopen_hardware_session(self) -> dict:
        """Recover from a dead hardware transport by fully reopening it.

        SIGNATURES.md S1.6/S3.3: neither observed fault (dongle pull, board
        power-off) ever self-recovers -- there is no "wait and it comes
        back" path, only a full reopen. SIGNATURES.md S1.7/S3.1: the device
        node can rename across a replug, so this method takes **no**
        ``serial_port`` argument at all -- the only way to call it is to let
        ``start()`` re-resolve the port fresh via ``find_openbci_port()``.
        Any caller tempted to pass ``self.serial_port`` back in has, by
        construction, no parameter to pass it through.

        The old session is released tolerantly first (``_safe_release()``
        already tolerates ``BOARD_WRITE_ERROR:4`` at release time, per
        SIGNATURES.md S1.9) so a dying handle cannot block the reopen.
        """
        if self.source_mode == "emulator":
            raise RuntimeError(
                "reopen_hardware_session() is for the hardware transport only "
                "(source_mode is 'emulator')"
            )
        async with self._lock:
            release_error = await asyncio.to_thread(self._safe_release)
            self.is_streaming = False
        if release_error:
            # unlike stop (which captures
            # this as cleanup_error), reopen previously discarded
            # _safe_release's return value entirely. When is_prepared
            # itself raises (the dongle-pull case), _safe_release returns
            # early without calling release_session or clearing
            # self.board, and start below then just overwrites the
            # reference -- orphaning the old native session, which can
            # still hold the port in the S1.4 "board off" case (node
            # present). Do not silently swallow that: log it, and surface
            # it on the result so a caller can tell the reopen followed an
            # unconfirmed release rather than a clean one.
            logger.error(
                "reopen_hardware_session: prior session release was not "
                "confirmed before reopening -- the old board handle may "
                "still hold the port: %s",
                release_error,
            )
        result = await self.start()
        if release_error:
            result["release_unconfirmed"] = release_error
        return result

    def _start_emulator(self) -> dict:
        """
        Initialize and start the synthetic OpenBCI emulator.

        Parameters
        ----------
        None

        Returns
        -------
        dict
            A status dictionary detailing the emulator configuration.
        """
        # Load emulator configurations from environment variables
        sd_dir = Path(os.getenv("EEG_EMULATED_SD_DIR", str(Path("data") / "emulated_sd")))
        seed = int(os.getenv("EEG_EMULATOR_SEED", "20260623"))
        headset_model = os.getenv("EEG_EMULATOR_HEADSET_MODEL", "Meta Quest 2")
        
        # Initialize the synthetic board with the loaded configs
        board = SyntheticOpenBCIBoard(
            sd_root=sd_dir,
            seed=seed,
            mains_freq_hz=self.mains_freq,
            headset_model=headset_model,
        )
        board.prepare_session()
        board.start_stream(45000)

        # a successful
        # emulator start must clear any earlier hardware-open fault
        # diagnosis too, not just a successful hardware open (see
        # last_open_attempt_diagnosis docstring at __init__) -- otherwise a
        # consumer reading it after an operator's emulator fallback would
        # see a stale hardware fault that this successful start has already
        # superseded.
        self.last_open_attempt_diagnosis = None

        self.board = board
        self.connection_generation += 1
        self.connection_identity = str(uuid.uuid4())
        self._clear_physical_marker_authority("emulator board session")
        self._physical_main_session_state = PhysicalMainSessionState.NO_SESSION
        self.physical_sd_session = {
            "open_state": "emulator",
            "lifecycle_state": self._physical_main_session_state.value,
            "connection_generation": self.connection_generation,
        }
        self._live_rail_observation = None
        self._physical_streaming = True
        self.eeg_channels = list(range(NUM_EEG_CHANNELS))
        self.sample_rate = EMULATOR_STREAM_SAMPLE_RATE
        self.sd_sample_rate = EMULATOR_SD_SAMPLE_RATE
        self.source_mode = "emulator"
        self.serial_port = "EMULATOR"
        self.firmware_identity = _not_established_firmware_identity()
        
        # Setup LSL outlets with emulator-specific source ID
        self._create_lsl_outlets(
            sample_rate=self.sample_rate,
            source_id="openbci_cyton_daisy_emulator",
        )

        self.is_streaming = True
        self.reset_stream_loss_watchdog()
        logger.info("Synthetic OpenBCI emulator started.")
        return {
            "status": "streaming",
            "serial_port": self.serial_port,
            "source": self.source_mode,
            "sample_rate": self.sample_rate,
            "sd_sample_rate": self.sd_sample_rate,
            "mains_freq_hz": self.mains_freq,
            "filter_mode": self.filter_mode,
            "filter_profile": OPENBCI_GUI_FILTER_PROFILE,
            "env_noise_mode": OPENBCI_GUI_ENV_NOISE_MODE,
            "emulator": board.status(),
            "hardware_identity": self.hardware_identity(),
        }

    def _create_lsl_outlets(self, sample_rate: int | None = None, source_id: str = "openbci_cyton_daisy_eeg"):
        """
        Creates EEG and Marker LSL streams.

        Parameters
        ----------
        sample_rate : int, optional
            The sample rate for the EEG stream. Defaults to self.sample_rate.
        source_id : str, optional
            The source ID for the LSL stream. Defaults to "openbci_cyton_daisy_eeg".

        Returns
        -------
        None
        """
        # Determine the effective sample rate
        nominal_srate = sample_rate or self.sample_rate or SAMPLE_RATE
        
        # Configure the EEG stream info
        eeg_info = StreamInfo(
            name="OpenBCI_EEG",
            type="EEG",
            channel_count=NUM_EEG_CHANNELS,
            nominal_srate=nominal_srate,
            channel_format="float32",
            source_id=source_id,
        )
        chns = eeg_info.desc().append_child("channels")
        for i in range(NUM_EEG_CHANNELS):
            ch = chns.append_child("channel")
            ch.append_child_value("label", f"EEG_{i+1:02d}")
            ch.append_child_value("unit", "microvolts")
            ch.append_child_value("type", "EEG")
            
        # Initialize the EEG outlet
        self.lsl_eeg_outlet = StreamOutlet(eeg_info, chunk_size=0)

        # Configure and initialize the Marker stream
        marker_info = StreamInfo(
            name="VR_Markers",
            type="Markers",
            channel_count=1,
            nominal_srate=0,
            channel_format="string",
            source_id="vr_paradigm_markers",
        )
        self.lsl_marker_outlet = StreamOutlet(marker_info, chunk_size=0)

    async def stop(self) -> dict:
        """
        Stop the active EEG stream and release hardware resources.

        Parameters
        ----------
        None

        Returns
        -------
        dict
            A status dictionary indicating the result.
        """
        lock_requested_at = time.perf_counter()
        async with self._lock:
            lock_wait_ms = (time.perf_counter() - lock_requested_at) * 1000.0
            # Ignore if we are already stopped
            if not self.is_streaming and self.board is None:
                return {"status": "already_stopped"}
                
            # BrainFlow and pylsl expose synchronous release APIs. Run them away
            # from the application event loop so a slow driver/destructor cannot
            # freeze HTTP responses, WebSocket delivery, or shutdown diagnostics.
            cleanup_started_at = time.perf_counter()
            cleanup_error = await asyncio.to_thread(self._safe_release)
            cleanup_ms = (time.perf_counter() - cleanup_started_at) * 1000.0
            if cleanup_error:
                logger.error(
                    "Board cleanup failed after %.1f ms (lock wait %.1f ms): %s",
                    cleanup_ms,
                    lock_wait_ms,
                    cleanup_error,
                )
                return {"status": "error", "error": cleanup_error}
            self.is_streaming = False
            logger.info(
                "Board stopped. [lock wait: %.1f ms] [cleanup: %.1f ms]",
                lock_wait_ms,
                cleanup_ms,
            )
            return {"status": "stopped"}

    def _safe_release(self) -> str | None:
        """
        Safely stop the BrainFlow stream and release the session.

        Parameters
        ----------
        None

        Returns
        -------
        None
        """
        # only the record made in THIS call can be marked proved; a
        # release that makes none (emulator source, or the cleanup of a failed
        # connect while the source is still idle) never touches an earlier record.
        own_end: dict | None = None
        if self.board is not None:
            if self.source_mode == "hardware" and not self.is_emulator:
                own_end = self._record_connection_end_before_release()
            logger.info("Board cleanup: checking prepared state.")
            try:
                prepared = bool(self.board.is_prepared())
            except Exception as exc:
                reason = (
                    "Could not determine board cleanup state; physical release is unconfirmed: "
                    f"{type(exc).__name__}: {exc}"
                )
                self._mark_physical_release_uncertain(reason)
                return reason
            logger.info("Board cleanup: prepared-state check complete (prepared=%s).", prepared)
            if prepared:
                stop_error = None
                logger.info("Board cleanup: stopping stream.")
                try:
                    self.board.stop_stream()
                except Exception as exc:
                    stop_error = f"{type(exc).__name__}: {exc}"
                    logger.warning("stop_stream error during release: %s", exc)
                else:
                    logger.info("Board cleanup: stream stopped.")
                    self._physical_streaming = False
                logger.info("Board cleanup: releasing board session.")
                release_port = getattr(self, "_hw_shim_port", None) or self.serial_port
                log_session_event("release", port=release_port, board_id=BOARD_ID)
                try:
                    self.board.release_session()
                except Exception as exc:
                    log_session_event("release_failed", port=release_port, board_id=BOARD_ID,
                                      detail=f"{type(exc).__name__}: {exc}")
                    reason = f"release_session failed: {type(exc).__name__}: {exc}"
                    if stop_error is not None:
                        reason = f"stop_stream failed: {stop_error}; {reason}"
                    self._mark_physical_release_uncertain(reason)
                    return reason
                logger.info("Board cleanup: board session released.")
                log_session_event("released", port=release_port, board_id=BOARD_ID)

        # Only clear ownership after release was confirmed or no board existed.
        logger.info("Board cleanup: releasing board and LSL object ownership.")
        self.board = None
        self.serial_port = None
        self.dongle_usb_serial = None
        self.lsl_eeg_outlet = None
        self.lsl_marker_outlet = None
        self.sample_rate = SAMPLE_RATE
        self.sd_sample_rate = SD_SAMPLE_RATE
        self.source_mode = "idle"
        self.railed_channels = set()
        self._live_rail_observation = None
        self._physical_streaming = False
        self.connection_identity = None
        self._clear_physical_marker_authority("board session released")
        self._physical_main_session_state = PhysicalMainSessionState.RESTORED_CLOSED
        self.physical_sd_session = {
            "open_state": "released",
            "lifecycle_state": self._physical_main_session_state.value,
            "connection_generation": self.connection_generation,
        }
        self.firmware_identity = _not_established_firmware_identity()
        self.configuration_authority.mark_unknown("board session released")
        self.recovery_required = False
        self.recovery_reason = None
        if own_end is not None:
            own_end["release_proven"] = True
        logger.info("Board cleanup: object ownership released.")
        return None

    def _record_connection_end_before_release(self) -> dict:
        """plan line 2: keep, for evidence and for the next connection's
        authority, how THIS connection ended, read before the release resets the
        lifecycle record (``_safe_release`` sends no `j`). The lifecycle state at
        release is evidence only: since of
         ("yes, drop it") a file the card may still hold open does not
        refuse the next connection's start."""

        state = self._physical_main_session_state
        session = dict(self.physical_sd_session or {})
        end = {
            "connection_generation": self.connection_generation,
            "connection_identity": self.connection_identity,
            "lifecycle_state": state.value,
            "expected_filename": session.get("expected_filename"),
            "formal_attempt_identity": session.get("formal_attempt_identity"),
            # the board identity the next connection must match
            # (board id, firmware, port and dongle serial; not a physical proof)
            **self._continuation_board_identity(),
            "release_proven": False,
        }
        self._previous_connection_end = end
        return end

    def reset_stream_loss_watchdog(self) -> None:
        """Clear stream-loss watchdog state at the start of a fresh stream.

        Called on every successful (re)start -- hardware and emulator alike
        -- so a stale detection from a previous connection never survives
        into a new one.
        """
        self.stream_loss_detected = False
        self.stream_loss_detected_at = None
        self.stream_loss_last_good_sample_at = None
        self._stream_loss_last_successful_sample_monotonic = None
        self._stream_reader_last_poll_monotonic = None
        self.stream_reader_last_pause_s = None
        self._stream_loss_watchdog_suspended = False

    def _note_stream_reader_poll(self, now: float) -> None:
        """Record one stream-reader poll; log a pause since the previous poll.

        The watchdog below can only count time between polls that happen: if
        the reader itself stops polling (the server's event loop or the poll
        coroutine is held up), no empty batch is ever seen, no loss latches,
        and the delivery timestamp just goes stale.  Session 13e's Arm refusal
        was exactly that, and nothing logged it.  The log bound reuses
        ``stream_loss_threshold_s``; no new threshold, and nothing here passes
        or refuses anything.
        """

        previous = getattr(self, "_stream_reader_last_poll_monotonic", None)
        self._stream_reader_last_poll_monotonic = now
        if previous is None:
            return
        paused_s = now - previous
        if paused_s < self.stream_loss_threshold_s:
            return
        self.stream_reader_last_pause_s = paused_s
        logger.warning(
            "EEG stream reader paused: the server did not poll the board for %.3f s "
            "(log bound %.1f s). Samples were not read during the pause; this is a "
            "server-side pause, not evidence that the board stopped delivering.",
            paused_s,
            self.stream_loss_threshold_s,
        )

    def record_sample_batch_result(
        self,
        signal_state: str,
        row_count: int,
        now: Optional[float] = None,
    ) -> bool:
        """Update the transport-boundary stream-loss watchdog.

        Tracks wall-clock time since the last batch that actually returned
        new rows and compares it against ``stream_loss_threshold_s``, per
        docs/coordination/D16_DESIGN_TO_CODE_PLAN_2026-09-08.md S1. Armed for
        every signal_state except ``IMPEDANCE_TEST`` -- including
        ``CONFIGURATION_UNSAFE``, which takes the same plain data-consuming
        branch as ``NORMAL_EEG`` (G1 fix on the review: excluding it
        would create a blind spot, not prevent a false-fire) -- and also
        suspended whenever ``_stream_loss_watchdog_suspended`` is set (a routine that legitimately
        stops and restarts the physical stream while ``is_streaming`` stays
        True (configuration recovery, the physical Main SD open/close
        lifecycle) sets that flag around its own stop/restart window so the
        gap is not counted, regardless of what display signal_state label is
        current -- ``recovery_required`` outranks ``_impedance_running`` in
        that label, so the label alone cannot distinguish "recovering" from
        "genuinely lost while unsafe". Also suspended whenever
        ``not self._physical_streaming`` (fix on the second
         of this PR) the suspension flag covers only the *body*
        of an SD-lifecycle routine, not a deliberately-stopped state one of
        them can legitimately leave behind when it exits with
        ``restore_stream=False`` (e.g. ``_safely_close_physical_sd_while_stopped``)
        -- its own ``finally`` clears the flag while the board is still
        stopped, on purpose, awaiting the next physical action. Arming on
        transport truth (``_physical_streaming``) rather than only the
        explicit flag closes that gap without touching the flag's own
        semantics; a genuine cable/dongle loss never touches
        ``_physical_streaming`` (it is host-side bookkeeping set only by our
        own stop/start calls), so this cannot mask a real loss. While
        suspended (any of the three forms), the clock is continuously reset
        so it restarts clean on resumption rather than counting the
        suspended window against the gap.

        Parameters
        ----------
        signal_state: str
            One of "NORMAL_EEG", "CONFIGURATION_UNSAFE", "IMPEDANCE_TEST".
        row_count: int
            Number of rows returned by the most recent get_board_data-style
            call (0 for an empty batch or a caught exception).
        now: float, optional
            Monotonic timestamp override, for tests. Defaults to
            ``time.monotonic``.

        Returns
        -------
        bool
            True only on the poll where loss is newly detected (edge, not
            level) -- once detected it stays latched until the watchdog is
            reset by a fresh stream start; there is no auto-clear, per the
             "no retry for a lost link" rule.
        """
        if now is None:
            now = time.monotonic()
        self._note_stream_reader_poll(now)
        if (
            signal_state == "IMPEDANCE_TEST"
            or self._stream_loss_watchdog_suspended
            or not self._physical_streaming
        ):
            self._stream_loss_last_successful_sample_monotonic = now
            return False
        if self._stream_loss_last_successful_sample_monotonic is None:
            self._stream_loss_last_successful_sample_monotonic = now
            return False
        if row_count > 0:
            self._stream_loss_last_successful_sample_monotonic = now
            return False
        if self.stream_loss_detected:
            return False
        gap_s = now - self._stream_loss_last_successful_sample_monotonic
        if gap_s < self.stream_loss_threshold_s:
            return False
        self.stream_loss_detected = True
        self.stream_loss_detected_at = now
        self.stream_loss_last_good_sample_at = self._stream_loss_last_successful_sample_monotonic
        edge = {"detected_at": now, "last_good_sample_at": self.stream_loss_last_good_sample_at}
        for listener in list(getattr(self, "stream_loss_listeners", ()) or ()):
            try:
                listener(dict(edge))
            except Exception:  # noqa: BLE001 -- a listener never breaks the watchdog
                logger.exception("stream-loss listener failed")
        return True

    def update_live_rail_observation(
        self,
        *,
        rail_mask: int,
        observed_at: str,
        source_sample_identity: str | None,
        signal_state: str,
    ) -> dict:
        """Record the latest raw live row for the active board generation."""

        channels = rail_channels_from_mask(rail_mask, channel_count=NUM_EEG_CHANNELS)
        self.railed_channels = set(channels)
        observation = {
            "schema_version": "experiment1_live_rail_state.v1",
            "policy_id": RAIL_DETECTION_POLICY_ID,
            "status": "railed" if channels else "clear",
            "channels": rail_channel_labels(rail_mask, channel_count=NUM_EEG_CHANNELS),
            "channel_numbers": channels,
            "rail_channel_mask": int(rail_mask),
            "threshold_uv": RAILED_UV_THRESHOLD,
            "observed_at": str(observed_at),
            "source_sample_identity": (
                str(source_sample_identity) if source_sample_identity is not None else None
            ),
            "source": "raw_live_wireless",
            "signal_state": str(signal_state),
            "connection_generation": int(self.connection_generation),
            "connection_identity": self.connection_identity,
        }
        self._live_rail_observation = observation
        return dict(observation)

    def live_rail_status(self) -> dict:
        """Return a generation-bound, server-owned live rail readiness state."""

        unavailable = {
            "schema_version": "experiment1_live_rail_state.v1",
            "policy_id": RAIL_DETECTION_POLICY_ID,
            "status": "unavailable",
            "channels": [],
            "channel_numbers": [],
            "rail_channel_mask": 0,
            "threshold_uv": RAILED_UV_THRESHOLD,
            "observed_at": None,
            "source_sample_identity": None,
            "source": "raw_live_wireless",
            "signal_state": None,
            "connection_generation": int(self.connection_generation),
            "connection_identity": self.connection_identity,
        }
        if not self.is_streaming or self.board is None:
            return {**unavailable, "unavailable_reason": "eeg_stream_not_active"}
        if self.recovery_required:
            return {**unavailable, "unavailable_reason": "board_configuration_unsafe"}
        if self._impedance_running:
            return {**unavailable, "unavailable_reason": "impedance_transaction_active"}
        observation = self._live_rail_observation
        if not isinstance(observation, dict):
            return {**unavailable, "unavailable_reason": "no_current_live_observation"}
        if (
            observation.get("connection_generation") != self.connection_generation
            or observation.get("connection_identity") != self.connection_identity
            or observation.get("signal_state") != "NORMAL_EEG"
        ):
            return {**unavailable, "unavailable_reason": "live_observation_not_current"}
        return dict(observation)

    def _establish_hardware_configuration(self, *, clear_recovery: bool = True) -> None:
        """Apply and acknowledge the existing frozen normal channel settings.

        ``clear_recovery=False`` (configuration recovery) leaves
        ``recovery_required`` set: the caller clears it only after a ``?``
        readback has proven the registers. The argument is bound at call
        time, so a cancelled caller cannot let a still-running worker
        thread clear the stop.
        """

        if self.board is None:
            raise RuntimeError("Board is unavailable")
        established = []
        generation = self.configuration_authority.next_generation()
        for channel in range(1, NUM_EEG_CHANNELS + 1):
            stop_progress.note(self, stop_progress.RESTORING_SETTINGS, channel=channel)
            settings = normal_experiment1_channel_settings(
                channel,
                generation=generation,
                source="activation_acknowledged_experiment1_normal_configuration",
            )
            for frame, command in (
                ("channel_settings", settings.settings_command),
                ("lead_off", settings.lead_off_command),
            ):
                attempts = []
                for attempt in range(1, 3):
                    response = logged_config_board(self.board, command)
                    classification = classify_stopped_response(
                        response,
                        settings.selector,
                        acknowledgement_frame=frame,
                    )
                    attempts.append(classification)
                    if classification["classification"] not in {
                        RESPONSE_AMBIGUOUS,
                        RESPONSE_MISSING,
                        # (SIGNATURES.md S1.8/S3.2) the real
                        # observed transient -- "Could not establish CH16
                        # normal channel_settings: explicit_failure...
                        # attempts 1" -- classifies as RESPONSE_EXPLICIT_FAILURE,
                        # not AMBIGUOUS/MISSING. A plain retry of this same
                        # idempotent command succeeded on real hardware, so it
                        # belongs in the retryable set here, at the call that
                        # actually raises this fault -- retrying
                        # start_stream alone (elsewhere in this class) never
                        # reaches this failure, since it happens earlier, in
                        # this loop.
                        RESPONSE_EXPLICIT_FAILURE,
                    }:
                        break
                    if attempt < 2:
                        logger.warning(
                            "CH%02d normal %s response attempt %d was %s; "
                            "retrying the same idempotent command once",
                            channel,
                            frame,
                            attempt,
                            classification["classification"],
                        )
                if classification["classification"] != RESPONSE_ACKNOWLEDGED:
                    logger.error(
                        "CH%02d normal %s response was %s: %r",
                        channel,
                        frame,
                        classification["classification"],
                        classification["response"],
                    )
                    self.configuration_authority.mark_unknown(
                        f"Activation {frame} response for CH{channel:02d} was "
                        f"{classification['classification']}"
                    )
                    raise RuntimeError(
                        f"Could not establish CH{channel:02d} normal {frame}: "
                        f"{classification['classification']}; bounded response "
                        f"{classification['response']!r}; attempts {len(attempts)}"
                    )
            established.append(settings)
        self.configuration_authority.establish(
            established,
            source="activation acknowledged all 16 normal channel commands",
        )
        if clear_recovery:
            self.recovery_required = False
            self.recovery_reason = None

    def require_configuration_recovery(self, reason: str) -> None:
        """Persist a fail-closed state until explicit normal-state recovery."""

        self._clear_physical_marker_authority("configuration recovery required")
        self.recovery_required = True
        self.recovery_reason = str(reason or "Board channel configuration is unknown")
        self.configuration_authority.mark_unknown(self.recovery_reason)
        logger.error("Board configuration recovery required: %s", self.recovery_reason)

    def ensure_acquisition_allowed(self) -> None:
        if self.recovery_required:
            raise RuntimeError(
                "Board configuration recovery required before acquisition: "
                f"{self.recovery_reason or 'unknown configuration'}"
            )
        if self.source_mode == "hardware" and not self.configuration_authority.known:
            raise RuntimeError("Cyton configuration state unknown; explicitly re-establish normal configuration")

    # ----: ONE atomic stream-claim primitive -------------------------------
    # Every routine that takes over the stream sets ``_impedance_running`` (routes,
    # impedance transaction, contact-then-record, protocol bridge, recovery); the
    # register readback, run_start and the semantic marker frame take an
    # exclusive claim. All go
    # through ``_marker_cycle_flag_lock``: the property setter refuses a True
    # while a claim is held, and a claim refuses while ``_impedance_running`` is
    # True -- so no takeover can interleave with a claim holder's cleanup.

    @property
    def _impedance_running(self) -> bool:
        return bool(self.__dict__.get("_impedance_running_value", False))

    @_impedance_running.setter
    def _impedance_running(self, value: bool) -> None:
        if bool(value):
            with self._marker_cycle_flag_lock:
                self._expire_stale_claim_locked()
                owner = self._stream_claim_owner
                if owner is not None:
                    raise StreamClaimedError(
                        f"The board is busy: the stream is claimed by {owner} (in flight). "
                        "Wait for it to finish, then try again."
                    )
                self.__dict__["_impedance_running_value"] = True
        else:
            self.__dict__["_impedance_running_value"] = False

    @property
    def stream_claimed(self) -> bool:
        """True while any stream claim is held (a stale one is expired first).

        The claim holder is then the sole destructive ``get_board_data`` reader;
        the stream poll reads this and skips its own read."""

        with self._marker_cycle_flag_lock:
            self._expire_stale_claim_locked()
            return self._stream_claim_owner is not None

    def _expire_stale_claim_locked(self) -> None:
        """Caller holds ``_marker_cycle_flag_lock``.  A claim held past
        ``_stream_claim_max_hold_s`` belongs to a presumed-hung worker: free it
        fail-closed (configuration recovery required, watchdog suspension
        lifted), never silently "ok".  The token makes the hung worker's late
        release a no-op."""

        owner = self._stream_claim_owner
        since = self._stream_claim_acquired_monotonic
        if owner is None or since is None:
            return
        held = time.monotonic() - since
        if held <= self._stream_claim_max_hold_s:
            return
        self._stream_claim_owner = None
        self._stream_claim_acquired_monotonic = None
        self._stream_loss_watchdog_suspended = False
        self.require_configuration_recovery(
            f"Stream claim held by {owner} was released after {held:.0f} s "
            f"(bound {self._stream_claim_max_hold_s:.0f} s); the worker is presumed hung and the "
            "board state is unknown"
        )

    def _claim_is_current(self, token: int) -> bool:
        """True while ``token`` still names the live claim (expiring a stale one)."""

        with self._marker_cycle_flag_lock:
            self._expire_stale_claim_locked()
            return self._stream_claim_owner is not None and self._stream_claim_token == token

    def _acquire_stream_claim(self, owner: str) -> int:
        with self._marker_cycle_flag_lock:
            self._expire_stale_claim_locked()
            if self._stream_claim_owner is not None:
                raise StreamClaimedError(
                    f"The stream is already claimed by {self._stream_claim_owner} (in flight). "
                    "Wait for it to finish, then try again."
                )
            if self.__dict__.get("_impedance_running_value", False):
                raise RuntimeError("Another routine owns the board (impedance/recovery/protocol takeover)")
            self._stream_claim_owner = owner
            self._stream_claim_token += 1
            self._stream_claim_acquired_monotonic = time.monotonic()
            return self._stream_claim_token

    def _release_stream_claim(self, token: int | None = None) -> None:
        with self._marker_cycle_flag_lock:
            if token is not None and token != self._stream_claim_token:
                return  # the claim was expired and re-taken; not ours to free
            self._stream_claim_owner = None
            self._stream_claim_acquired_monotonic = None

    @contextlib.contextmanager
    def _exclusive_stream_claim(self, owner: str):
        token = self._acquire_stream_claim(owner)
        try:
            yield
        finally:
            self._release_stream_claim(token)

    def configuration_status(self) -> dict:
        with self._marker_cycle_flag_lock:
            self._expire_stale_claim_locked()
            claim_owner = self._stream_claim_owner
        return {
            "source": self.source_mode,
            "connection_generation": self.connection_generation,
            "connection_identity": self.connection_identity,
            "physical_streaming": self._physical_streaming,
            "impedance_operation_active": self._impedance_running,
            "stream_claim_owner": claim_owner,
            "recovery_required": self.recovery_required,
            "recovery_reason": self.recovery_reason,
            "configuration": self.configuration_authority.status(),
            "firmware_identity": dict(self.firmware_identity),
            "hardware_identity": self.hardware_identity(),
            "lead_off": self.lead_off_status(),
            "radio_link": self.radio_link_status(),
        }

    def radio_link_status(self) -> dict:
        """The latest radio-link recovery, for the operator screens."""

        notice = dict(self.radio_link_notice or {})
        return {
            "recovery_count": len(self.radio_link_recoveries),
            "operator_message": notice.get("message"),
            "outcome": notice.get("outcome"),
            "at": notice.get("at"),
            "context": notice.get("context"),
        }

    # ------------------------------------------------------------------
    # Session 5 lead-off item: read-only ADS1299 register readback (`?`).
    # ------------------------------------------------------------------

    def record_register_readback(self, readback: dict) -> None:
        """Remember the latest readback and what it was valid."""

        self.last_register_readback = dict(readback)
        self._register_readback_validity = (
            int(self.connection_generation),
            id(self.configuration_authority),
            int(self.configuration_authority.generation),
        )

    def lead_off_status(self) -> dict:
        """Operator-facing lead-off state; ``off`` only from a current readback.

        A readback stops being current when the connection changes or any
        channel configuration change is recorded after it (the configuration
        authority generation moves) -- the state is then ``unknown``.
        """

        readback = getattr(self, "last_register_readback", None)
        state = lead_off_state(readback)
        if readback is not None and state["state"] != "unknown":
            validity = (
                int(self.connection_generation),
                id(self.configuration_authority),
                int(self.configuration_authority.generation),
            )
            if validity != getattr(self, "_register_readback_validity", None):
                state = dict(state) | {
                    "state": "unknown",
                    "excitation_enabled_channels": None,
                    "reason": "board configuration or connection changed since the last register readback",
                }
        return state

    def _read_registers_locked_sync(self) -> dict:
        """Stop (if needed), query ``?``, restart; caller holds both locks."""

        if self.board is None:
            raise RuntimeError("Board is unavailable")
        was_streaming = bool(self._physical_streaming)
        started = time.monotonic()
        readback: dict | None = None
        restart_error: str | None = None
        self._stream_loss_watchdog_suspended = True
        try:
            if was_streaming:
                self.board.stop_stream()
                self._physical_streaming = False
                time.sleep(0.100)
            # pm339 Q4 / eeg-review F2: text after the dump -> settle, drain, re-read
            # once; a persistent trailing text is judged by _operator_readback_check.
            readback = query_registers_checked(self.board, sleep_fn=self._radio_link_sleep)
        finally:
            if was_streaming:
                try:
                    self.board.start_stream(45000)
                    self._physical_streaming = True
                except Exception as exc:  # fail closed: the stream intent is broken
                    restart_error = f"{type(exc).__name__}: {exc}"
                    self.require_configuration_recovery(
                        f"Stream could not be restarted after register readback: {restart_error}"
                    )
            self._stream_loss_watchdog_suspended = False
            self._stream_loss_last_successful_sample_monotonic = time.monotonic()
        readback = dict(readback or {})
        readback["stream_stopped_for_query"] = was_streaming
        readback["stream_restarted"] = bool(was_streaming and restart_error is None)
        readback["stream_restart_error"] = restart_error
        readback["elapsed_s"] = round(time.monotonic() - started, 3)
        # compared here, in the worker, so a cancelled route can
        # never leave a recorded readback that was not compared.
        readback["register_check"] = self._operator_readback_check(readback)
        self.record_register_readback(readback)
        return readback

    async def query_register_settings(self) -> dict:
        """Read-only ``?`` register readback through the owning BrainFlow session.

        Never opens a second serial handle and never writes a register. The
        Cyton firmware answers ``?`` only while not streaming, so a running
        stream is stopped for the query and restarted afterwards; the result
        says so (``stream_stopped_for_query`` / ``stream_restarted``).
        """

        if self.board is None:
            raise RuntimeError("Board is unavailable")
        if self._impedance_running:
            raise RuntimeError("Register readback is blocked during an impedance transaction")
        busy = diagnostics_capture_busy_reason(self)
        if busy:
            raise RuntimeError(f"Register readback is blocked: {busy}")
        if self._physical_main_session_state != PhysicalMainSessionState.NO_SESSION and (
            self.source_mode == "hardware"
        ):
            raise RuntimeError("Register readback is blocked while a physical SD session is active")
        if getattr(self.protocol_recording_service, "active_run", None) is not None:
            raise RuntimeError("Register readback is blocked while a protocol Run is recording")
        if self.source_mode == "emulator":
            sd_recorder = getattr(self.board, "sd_recorder", None)
            if sd_recorder is not None and getattr(sd_recorder, "running", False):
                raise RuntimeError("Register readback is blocked while an emulated SD recording is active")
        # Atomic claim held across the WHOLE readback: no run start or
        # other claim holder can start, and its cleanup cannot be raced, meanwhile.
        try:
            claim_token = self._acquire_stream_claim("register_readback")
        except StreamClaimedError as exc:
            raise StreamClaimedError(f"Register readback is blocked: {exc}") from exc
        except RuntimeError as exc:
            raise RuntimeError(f"Register readback is blocked: {exc}") from exc
        try:
            async with self._impedance_lock:
                async with self._lock:
                    return await complete_thread_call(self._read_registers_locked_sync)
        finally:
            self._release_stream_claim(claim_token)

    def _operator_readback_check(self, readback: dict) -> dict:
        """compare the operator's ``?`` readback.

        Global registers (CONFIG1-4, LOFF, both chips) need no configuration
        authority and are always compared. Channel settings are compared only
        while the configuration authority is known. Any mismatch, and a
        missing or unparseable reply ("a readback we can't trust must not
        leave the board usable"), stops board use with
        ``require_configuration_recovery``; an earlier stop reason is kept
        (``earlier; reason``). Evidence lists are complete; the parser error
        stays in ``error`` and never reaches the operator text.
        """

        check: dict = {
            "status": "unreadable",
            "mismatches": [],
            "operator_message": None,
            "channels_compared": False,
            "error": readback.get("error"),
        }
        parsed = readback.get("parsed")
        if trailing_reply_persisted(readback):
            # pm339 Q4 (plan C1): text after the dump on the first read AND on the
            # re-read after a settle and drain. The settings cannot be trusted:
            # refuse to start with the power-cycle steps (not a data rule).
            check["status"] = "unexpected_reply"
            check["trailing_text"] = (readback.get("trailing_reply") or {}).get("reread_text")
            check["operator_message"] = TRAILING_REPLY_MESSAGE
            self._require_recovery_keeping_earlier(TRAILING_REPLY_MESSAGE)
            return check
        if readback.get("status") != "parsed" or not parsed:
            check["operator_message"] = UNREADABLE_READBACK_MESSAGE
            self._require_recovery_keeping_earlier(UNREADABLE_READBACK_MESSAGE)
            return check
        if self.configuration_authority.known:
            expected = [
                self.configuration_authority.snapshot(channel) for channel in range(1, NUM_EEG_CHANNELS + 1)
            ]
            mismatches = expected_mismatches(parsed, expected)
            check["channels_compared"] = True
        else:
            mismatches = global_register_mismatches(parsed)
        check["mismatches"] = list(mismatches)  # evidence: complete
        if not mismatches:
            check["status"] = "matches_expected"
            return check
        check["status"] = "mismatch"
        advice = (
            GLOBAL_REGISTER_POWER_CYCLE_ADVICE
            if any(is_global_register_mismatch(text) for text in mismatches)
            else CHANNEL_SETTINGS_RECOVERY_ADVICE
        )
        message = (
            "The board's register check found: "
            f"{operator_mismatch_detail(mismatches, channel_limit=4)}. {advice}"
        )
        check["operator_message"] = message
        self._require_recovery_keeping_earlier(message)
        return check

    def _d127_register_check(self, moment: str) -> dict:
        """(operator "yes") one ``?`` readback, made
        with the stream already stopped by the caller, compared exactly as 's
        operator readback (global registers on both chips; channel settings while
        the configuration authority is known). A mismatch or an unreadable reply
        stops board use (``require_configuration_recovery``, the messages and
        power-cycle advice) before any recording. ``moment`` is ``connect`` or
        ``run_start`` (the run start's stop window, ``prepare_run_start``; the
        Arm moment was removed with Arm step 7d, run-check redesign B); the
        readback is recorded with its comparison."""

        settled = None
        if moment == "connect":
            # plan C1 fix 2: the connect `?` follows the 32-command x/z burst; let
            # any late reply fragment land in a drain (as evidence) first.
            settled = settle_and_drain(self.board, sleep_fn=self._radio_link_sleep)
        # pm339 Q4: text after the dump -> settle, drain, re-read once.
        readback = dict(query_registers_checked(self.board, sleep_fn=self._radio_link_sleep))
        if settled is not None:
            readback["settle_and_drain_before_query"] = settled
        readback["d127_moment"] = moment
        readback["register_check"] = self._operator_readback_check(readback)
        self.record_register_readback(readback)
        self.last_d127_register_check = {
            "moment": moment,
            **readback["register_check"],
            # plan line 2: the connection this readback was made on.
            "connection_generation": self.connection_generation,
            "connection_identity": self.connection_identity,
        }
        return readback

    def _require_recovery_keeping_earlier(self, reason: str) -> None:
        earlier = self.recovery_reason if self.recovery_required else None
        self.require_configuration_recovery(f"{earlier}; {reason}" if earlier else reason)

    def _query_firmware_identity(self) -> dict:
        """Query firmware once per prepared real-board session while stopped."""

        if self.board is None:
            raise RuntimeError("Board is unavailable")
        if self.is_streaming or self._physical_streaming:
            raise RuntimeError("Firmware identity may only be queried while streaming is stopped")
        self.firmware_identity = default_unknown_firmware_identity(
            query_prepared_cyton_firmware(self.board)
        )
        if self.firmware_identity["status"] == "established":
            logger.info("Cyton firmware identity established: %s", self.firmware_identity["identity"])
        else:
            logger.warning(
                "Cyton firmware identity not established after %d attempt(s): %s; "
                "recorded automatically as %s",
                self.firmware_identity["query_attempts"],
                self.firmware_identity["outcome_reason"],
                FIRMWARE_UNKNOWN,
            )
        return dict(self.firmware_identity)

    def hardware_identity(self) -> dict:
        """Return the application-owned hardware identity and compact readout."""

        board_id = int(self.board_id)
        daisy = board_id == int(BoardIds.CYTON_DAISY_BOARD)
        family = "Cyton+Daisy" if daisy else "Cyton"
        display_family = "Cyton + Daisy" if daisy else "Cyton"
        channel_count = len(self.eeg_channels) or (NUM_EEG_CHANNELS if daisy else 8)
        firmware_version = self.firmware_identity.get("identity")
        query_status = self.firmware_identity.get("firmware_query_status") or "not_established"
        brainflow_version = _brainflow_version()
        compact = (
            f"{display_family} · {self.serial_port or 'port not established'} · "
            f"{channel_count} ch · FW {firmware_version or 'not established'} · "
            f"BrainFlow {brainflow_version or 'not established'}"
        )
        return {
            "brainflow_board_id": board_id,
            "board_family": family,
            "hardware_description": f"{family} / {channel_count}-channel configuration",
            "serial_port": self.serial_port,
            "configured_channel_count": channel_count,
            "firmware_version": firmware_version,
            "firmware_query_status": query_status,
            "firmware_raw_response": self.firmware_identity.get("raw_response"),
            "firmware_raw_responses": list(self.firmware_identity.get("raw_responses") or []),
            "firmware_identity_source_reference": self.firmware_identity.get("source_reference"),
            "firmware_identity_recorded_by": self.firmware_identity.get("recorded_by"),
            "firmware_physical_query_performed": bool(
                self.firmware_identity.get("physical_query_performed")
            ),
            "firmware_query_outcome_reason": self.firmware_identity.get("outcome_reason"),
            "brainflow_version": brainflow_version,
            "compact_readout": compact,
            # restart continuation: written into each Main attempt's
            # ``run_manifest.json`` at its Run start (``record_hardware_identity``),
            # so a start after a server restart can compare the dongle with the
            # one recorded for the last Main attempt. Host-side value only.
            "dongle_usb_serial": getattr(self, "dongle_usb_serial", None),
        }

    @property
    def board_command_lock(self) -> "threading.RLock":
        """the single-flight lock for ``send_board_command``.

        Every ``send_board_command`` call holds it, and a physical semantic
        marker frame holds it across ALL of its bytes and both attempts (see
        ``SemanticMarkerTransmitter._transmit_physical``), on whichever thread
        sends the frame. So no other command that shares ``send_board_command``
        (another frame, the abort RUN_END, the operational-QC sync pulse) can
        reach the wire between two bytes of a frame, even when the coroutine
        that awaited the frame was cancelled and the frame finishes on its
        worker thread. Re-entrant, so the frame's own per-byte calls nest.
        """

        return self._board_command_lock

    def send_board_command(self, command: str, *, provenance: str) -> str:
        """Route supported non-channel commands through the session owner.

        Serialised by ``board_command_lock``; the checks below are
        made after the lock is taken, so a command that waited for a frame is
        judged on the state the frame left behind.
        """

        with self._board_command_lock:
            return self._send_board_command_locked(command, provenance=provenance)

    def _send_board_command_locked(self, command: str, *, provenance: str) -> str:
        if self.board is None:
            raise RuntimeError("Board is unavailable")
        if self._impedance_running:
            raise RuntimeError("Board commands are blocked during an impedance transaction")
        if self.recovery_required:
            raise RuntimeError("Board configuration recovery required")
        token = str(command)
        if token.strip() in {"v", "d"}:
            raise ValueError("Lowercase firmware reset/default commands are prohibited")
        try:
            result = logged_config_board(self.board, token)
        finally:
            # A raising marker write may still have put the backtick on the wire.
            if token.startswith("`"):
                self._last_marker_command_end_monotonic = time.monotonic()
        if token.strip() == "/0":
            self._clear_physical_marker_authority("default board mode restored")
        if any(marker in token for marker in ("x", "X", "z", "Z")) or token.strip() == "d":
            self.configuration_authority.mark_unknown(
                f"Unstructured channel command from {str(provenance or 'unknown source')}"
            )
        return result

    def send_stopped_cyton_command(
        self,
        command: str,
        *,
        response_kind: str,
        provenance: str,
        allow_recovery_cleanup: bool = False,
        ack_deadline_s: float | None = None,
        ack_sleep: Callable[[float], None] | None = None,
    ) -> dict:
        """Capture one acknowledgement-bearing Cyton command without text decoding.

        ``ack_deadline_s``: when given, the command is still sent exactly once,
        then the reply is re-read with empty-config reads (no command byte) until
        a complete frame arrives or the deadline's sleep schedule is spent.

        ``allow_recovery_cleanup`` exempts only the ``recovery_required`` and
        ``_impedance_running`` guards, for a cleanup ``/0`` restore that must
        still reach the board, and ((d)) for the
        Run-end SD close's `//` probe and `j`. Lifting ``_impedance_running``
        for `//` and `j` is safe because ``close_physical_main_recording``
        holds both ``_impedance_lock`` and ``_lock`` for the whole close, so no
        impedance transaction can be running or start in between; the
        exemption never covers a channel, lead-off or CONFIG2 write.
        """

        if self.board is None:
            raise StoppedCommandRefusedError("Board is unavailable")
        if self._impedance_running and not allow_recovery_cleanup:
            raise StoppedCommandRefusedError("Board commands are blocked during an impedance transaction")
        if self.recovery_required and not allow_recovery_cleanup:
            raise StoppedCommandRefusedError("Board configuration recovery required")
        if self._physical_streaming:
            raise StoppedCommandRefusedError("Raw Cyton acknowledgement commands require a stopped stream")
        token = str(command)
        if token.strip() in {"v", "d"}:
            raise ValueError("Lowercase firmware reset/default commands are prohibited")
        if ack_deadline_s is None:
            result = capture_stopped_response(self.board, token, response_kind)
        else:
            result = capture_stopped_response_with_delayed_zero_byte_drains(
                self.board,
                token,
                response_kind,
                drain_delays_s=_ack_drain_delays(ack_deadline_s),
                sleep_fn=ack_sleep or (lambda seconds: _SD_ACK_SLEEP(seconds)),
            )
            if not result.get("delayed_collection_used"):
                # Reply was complete on the first read: keep the evidence shape
                # identical to the single-read path (golden-compatible).
                for key in (
                    "side_effecting_command_invocation_count",
                    "zero_byte_drain_invocation_count",
                    "collection_chunks",
                    "delayed_collection_used",
                    "zero_byte_drain_config",
                ):
                    result.pop(key, None)
        result["provenance"] = str(provenance)
        return result

    def query_stopped_cyton_mode(
        self,
        *,
        provenance: str,
        max_attempts: int = 2,
        recover_board_mode: str | None = None,
    ) -> dict:
        """Boundedly synchronize on the idempotent ``//`` board-mode query.

        ``recover_board_mode``: when every attempt came back with zero
        bytes (the radio lock after a stop), reset the radio with
        ``recover_radio_link`` -- restoring that board mode -- and query once
        more. A failed recovery raises ``RadioLinkRecoveryFailed``.
        """

        # Called unbound on purpose: manager doubles that borrow this method
        # (``BrainFlowManager.query_stopped_cyton_mode(fake, ...)``) need only
        # ``send_stopped_cyton_command``; recovery needs the real manager.
        result = BrainFlowManager._query_stopped_cyton_mode_once(
            self, provenance=provenance, max_attempts=max_attempts
        )
        if (
            recover_board_mode is None
            or result["mode_verified"]
            or not result["attempts"]
            or not all(
                BrainFlowManager.radio_link_reply_silent(attempt) for attempt in result["attempts"]
            )
        ):
            return result
        recovery = self.recover_radio_link(
            f"{provenance}_mode_query",
            board_mode=recover_board_mode,
            detection={"command": "//", "query_attempts": len(result["attempts"]), "reply_bytes": 0},
        )
        after = self._query_stopped_cyton_mode_once(
            provenance=f"{provenance}_after_radio_link_recovery", max_attempts=1
        )
        after["attempts"] = list(result["attempts"]) + list(after["attempts"])
        after["attempt_count"] = len(after["attempts"])
        after["radio_link_recovery"] = recovery
        return after

    def _query_stopped_cyton_mode_once(self, *, provenance: str, max_attempts: int = 2) -> dict:
        attempts = []
        for attempt_number in range(1, max(1, int(max_attempts)) + 1):
            try:
                response = self.send_stopped_cyton_command(
                    "//",
                    response_kind="mode_query",
                    provenance=f"{provenance}_attempt_{attempt_number}",
                )
            except Exception as exc:
                response = {
                    "command": "//",
                    "attempt": attempt_number,
                    "acknowledgement_classification": "transport_invocation_exception",
                    "invocation_error": f"{type(exc).__name__}: {exc}",
                    "parsed_ascii_frame": None,
                    "board_mode": None,
                }
            response["attempt"] = attempt_number
            attempts.append(response)
            if response_is_framed(response) and response.get("board_mode"):
                return {
                    "command": "//",
                    "attempts": attempts,
                    "attempt_count": len(attempts),
                    "mode_verified": True,
                    "board_mode": response["board_mode"],
                    "response": response,
                }
        return {
            "command": "//",
            "attempts": attempts,
            "attempt_count": len(attempts),
            "mode_verified": False,
            "board_mode": None,
            "response": attempts[-1] if attempts else None,
        }

    @staticmethod
    def _stopped_transport_failure_classification(evidence: dict) -> str:
        attempts = list(evidence.get("attempts") or ())
        response = evidence.get("response") or (attempts[-1] if attempts else {})
        if response.get("acknowledgement_classification") == ACK_NATIVE_ERROR:
            return "NATIVE_BRAINFLOW_ERROR"
        return "COMMAND_RESPONSE_TRANSPORT_FAILURE"

    def establish_stopped_marker_mode(
        self,
        *,
        provenance: str,
        after_default_proven: Callable[[dict], None] | None = None,
    ) -> dict:
        """Synchronize, set marker mode, and prove current state with ``//``.

        ``after_default_proven`` (run-check redesign B) called with the ``//``
        pre-query's transport evidence once it has proved default mode and
        before ``/4`` is sent -- the run start's STOPPED checks and enforced
        ``?`` readback. If it raises, the exception propagates unchanged and
        ``/4`` is never sent (the caller keeps the pre-query evidence it was
        handed;).
        """

        result = {
            "pre_set_mode_query": None,
            "marker_set_invoked": False,
            "marker_set_response": None,
            "post_set_mode_query": None,
            "marker_mode_verified": False,
            "set_acknowledgement_observed": False,
            "transport_contamination_observed": False,
        }
        try:
            pre_query = self.query_stopped_cyton_mode(
                provenance=f"{provenance}_pre_sync", recover_board_mode="default"
            )
        except RadioLinkRecoveryFailed as exc:
            result["radio_link_recovery"] = exc.record
            raise CytonStoppedCommandError(
                str(exc), classification="RADIO_LINK_NOT_RECOVERED", evidence=result
            ) from exc
        result["pre_set_mode_query"] = pre_query
        if pre_query.get("radio_link_recovery"):
            result["radio_link_recovery"] = pre_query["radio_link_recovery"]
        if (
            not pre_query["mode_verified"]
            or pre_query["response"].get("acknowledgement_classification")
            == ACK_EXACT_CONTAMINATED
        ):
            classification = self._stopped_transport_failure_classification(pre_query)
            raise CytonStoppedCommandError(
                "Cyton stopped serial synchronization did not yield a complete mode frame",
                classification=classification,
                evidence=result,
            )
        if pre_query["board_mode"] != "default":
            raise CytonStoppedCommandError(
                "Cyton pre-command mode query did not prove default mode",
                classification="PRE_MARKER_MODE_NOT_DEFAULT",
                evidence=result,
            )
        if after_default_proven is not None:
            after_default_proven(pre_query)

        result["marker_set_invoked"] = True
        try:
            set_response = self.send_stopped_cyton_command(
                "/4",
                response_kind="marker_set",
                provenance=f"{provenance}_set_marker",
            )
        except Exception as exc:
            set_response = {
                "command": "/4",
                "acknowledgement_classification": "transport_invocation_exception",
                "invocation_error": f"{type(exc).__name__}: {exc}",
                "parsed_ascii_frame": None,
            }
        result["marker_set_response"] = set_response
        result["set_acknowledgement_observed"] = response_is_framed(set_response)
        result["transport_contamination_observed"] = (
            set_response.get("acknowledgement_classification") == ACK_EXACT_CONTAMINATED
        )

        try:
            post_query = self.query_stopped_cyton_mode(
                provenance=f"{provenance}_post_verify", recover_board_mode="marker"
            )
        except RadioLinkRecoveryFailed as exc:
            result["radio_link_recovery"] = exc.record
            raise CytonStoppedCommandError(
                str(exc), classification="RADIO_LINK_NOT_RECOVERED", evidence=result
            ) from exc
        result["post_set_mode_query"] = post_query
        if post_query.get("radio_link_recovery"):
            result["radio_link_recovery"] = post_query["radio_link_recovery"]
        result["marker_mode_verified"] = (
            post_query["mode_verified"] and post_query["board_mode"] == "marker"
        )
        result["transport_contamination_observed"] = bool(
            result["transport_contamination_observed"]
            or any(
                attempt.get("acknowledgement_classification") == ACK_EXACT_CONTAMINATED
                for query in (pre_query, post_query)
                for attempt in query.get("attempts", ())
            )
        )
        if not result["marker_mode_verified"]:
            classification = (
                "MARKER_MODE_NOT_VERIFIED"
                if post_query["mode_verified"]
                else self._stopped_transport_failure_classification(post_query)
            )
            raise CytonStoppedCommandError(
                "Cyton post-command mode query did not prove marker mode",
                classification=classification,
                evidence=result,
            )
        return result

    def _clear_physical_marker_authority(self, reason: str) -> None:
        """Clear generation-bound raw-AUX authority without fabricating state."""

        self._semantic_marker_mode_generation = None
        self.semantic_marker_transport_status = "inactive"
        self._last_arm_marker_aux_check = None  # earlier Arm result no longer current
        logger.info("Physical marker/AUX authority cleared: %s", reason)

    def _set_physical_main_session_state(
        self,
        state: PhysicalMainSessionState,
        evidence: dict | None = None,
    ) -> None:
        """Advance the single authoritative physical Main lifecycle state."""

        self._physical_main_session_state = state
        if evidence is not None:
            evidence["lifecycle_state"] = state.value
            self.physical_sd_session = dict(evidence)

    def physical_sd_close_owed(self) -> bool:
        """Whether the card file is (possibly) open and still owed its close.

narrower than the startup predicate below; a
        session already closing or closed for restore is not owed a close.
        """

        return self._physical_main_session_state in {
            PhysicalMainSessionState.SD_OPEN_INVOKED_OUTCOME_UNCERTAIN,
            PhysicalMainSessionState.SD_OPEN_CONFIRMED,
        }

    def physical_main_session_requires_cleanup(self) -> bool:
        """Return whether startup still owns a possibly side-effected SD session."""

        return self._physical_main_session_state in {
            PhysicalMainSessionState.SD_OPEN_INVOKED_OUTCOME_UNCERTAIN,
            PhysicalMainSessionState.SD_OPEN_CONFIRMED,
            PhysicalMainSessionState.CLOSE_IN_PROGRESS,
            PhysicalMainSessionState.CLOSE_CONFIRMED_FOR_RESTORE,
        }

    def _mark_physical_main_unknown(self, evidence: dict, reason: str) -> None:
        """Invalidate physical authority after a lifecycle outcome cannot be proved."""

        self._clear_physical_marker_authority(reason)
        evidence["open_state"] = "close_unknown"
        evidence["final_state"] = "recovery_required"
        self._set_physical_main_session_state(
            PhysicalMainSessionState.UNKNOWN_RECOVERY_REQUIRED,
            evidence,
        )
        self.require_configuration_recovery(reason)

    def _mark_physical_release_uncertain(self, reason: str) -> None:
        """Invalidate generation authority when board release cannot be proved."""

        evidence = dict(self.physical_sd_session)
        evidence.update({
            "open_state": "release_unknown",
            "final_state": "recovery_required",
            "release_failure": str(reason),
        })
        self._clear_physical_marker_authority(reason)
        self._set_physical_main_session_state(
            PhysicalMainSessionState.UNKNOWN_RECOVERY_REQUIRED,
            evidence,
        )
        self.require_configuration_recovery(reason)

    @staticmethod
    def _normalize_physical_start_context(
        profile: PhysicalStartProfile, start_context: dict | None
    ) -> dict:
        """The one start-context normaliser. The purpose's profile says which
        identity key is required, whether Run/attempt ordinals are, and which
        keys are forbidden (a technical-validation context carries no formal
        Main attempt identity)."""

        messages = profile.messages
        if not isinstance(start_context, dict):
            raise RuntimeError(messages["context_missing"])
        for key in profile.forbidden_context_keys:
            if start_context.get(key) not in (None, "", {}):
                raise RuntimeError(messages["forbidden_key"])
        run_number = attempt_number = 0
        if profile.requires_ordinals:
            try:
                run_number = int(start_context["run_number"])
                attempt_number = int(start_context["attempt_number"])
            except (KeyError, TypeError, ValueError) as exc:
                raise RuntimeError(messages["ordinals_invalid"]) from exc
        purpose = str(start_context.get(profile.context_purpose_key) or "")
        if profile.strip_context_purpose:
            purpose = purpose.strip()
        purpose = purpose.upper()
        if purpose != profile.purpose.value or (
            profile.requires_ordinals and (run_number < 1 or attempt_number < 1)
        ):
            raise RuntimeError(messages["purpose_mismatch"])
        if profile.declared_purpose_key:
            declared = start_context.get(profile.declared_purpose_key)
            if declared is not None and str(declared).strip().upper() != profile.purpose.value:
                raise RuntimeError(messages["declared_purpose_mismatch"])
        identity = str(start_context.get(profile.context_identity_key) or "").strip()
        if not identity:
            raise RuntimeError(messages["identity_missing"])
        normalized: dict = {profile.context_purpose_key: purpose}
        if profile.requires_ordinals:
            normalized["run_number"] = run_number
            normalized["attempt_number"] = attempt_number
        normalized[profile.context_identity_key] = identity
        if profile.requires_ordinals:
            normalized["initial_attempt"] = attempt_number == 1
            normalized["retry"] = attempt_number != 1
            normalized["recollection"] = bool(start_context.get("recollection", False))
        for key in profile.passthrough_context_keys:
            if start_context.get(key) is not None:
                normalized[key] = start_context[key]
        return normalized

    def _qualify_physical_predecessor(
        self,
        profile: PhysicalStartProfile,
        session: dict,
        *,
        current_context: dict,
    ) -> dict:
        """The one predecessor qualifier. The profile says which chain's
        records are accepted (its own context/identity fields and reason
        codes); the physical evidence half is shared. Classifies one retained
        lifecycle without deriving facts from its enum."""

        codes = profile.predecessor_reasons
        reasons: list[str] = []
        prior_context = session.get(profile.context_field)
        if not isinstance(prior_context, dict):
            prior_context = {}
        prior_identity = str(prior_context.get(profile.context_identity_key) or "")
        # The record half (this chain's own context and identity) runs only for a
        # profile that names its codes. (a) Design Y: Main's names none -- the
        # formal half left the board (ordering is the attempt registry's job); a reused
        # Main identity is still refused earlier, by ``already_consumed``.
        if profile.session_chain_id is not None and (
            physical_start_profile_for_session(session) is not profile
        ):
            reasons.append(codes["wrong_chain"])
        if codes.get("context_absent") and not isinstance(session.get(profile.context_field), dict):
            reasons.append(codes["context_absent"])
        if codes.get("purpose_mismatch") and (
            str(prior_context.get(profile.context_purpose_key) or "").upper() != profile.purpose.value
        ):
            reasons.append(codes["purpose_mismatch"])
        if codes.get("identity_absent") and not prior_identity:
            reasons.append(codes["identity_absent"])
        elif codes.get("identity_reused") and (
            prior_identity and prior_identity == current_context[profile.context_identity_key]
        ):
            reasons.append(codes["identity_reused"])
        if codes.get("identity_mixed") and session.get(profile.identity_field) != prior_identity:
            reasons.append(codes["identity_mixed"])
        if any(session.get(field) for field in profile.null_fields):
            reasons.append(codes["foreign_identity"])
        reasons.extend(self._physical_predecessor_evidence_reasons(session))

        snapshot = {
            profile.context_field: dict(prior_context),
            profile.identity_field: prior_identity or None,
            **self._physical_predecessor_evidence_snapshot(session, reasons),
        }
        return {
            "qualified": not reasons,
            "reasons": reasons,
            "predecessor": snapshot,
        }

    def _physical_predecessor_evidence_reasons(self, session: dict) -> list[str]:
        """The physical (device) half of predecessor qualification, shared by
        the Main and technical-validation chains: the retained lifecycle is on
        this connection, closed and restored with exact acknowledgements, and
        left no failure, cleanup error or recovery requirement behind. Reason
        codes are the pre-existing Main ones, unchanged."""

        open_response = session.get("sd_open_response_evidence")
        restore_response = session.get("restore_mode_response_evidence")
        expected_filename = session.get("expected_filename")
        reasons: list[str] = []
        if session.get("connection_generation") != self.connection_generation:
            reasons.append("prior_connection_generation_stale")
        if (
            not self.connection_identity
            or session.get("connection_identity") != self.connection_identity
        ):
            reasons.append("prior_connection_identity_mismatch")
        if session.get("lifecycle_state") != PhysicalMainSessionState.RESTORED_CLOSED.value:
            reasons.append("prior_lifecycle_not_restored_closed")
        if session.get("open_state") != "closed_awaiting_sd":
            reasons.append("prior_lifecycle_not_completed_formal_open")
        if (
            session.get("sd_open_command_invoked") is not True
            or not isinstance(open_response, dict)
            or not response_is_framed(open_response)
            or open_response.get("sd_open_result") != "opened"
            or open_response.get("obci_filename") != expected_filename
            or re.fullmatch(r"OBCI_[0-9A-F]{2}\.TXT", str(expected_filename or "")) is None
        ):
            reasons.append("prior_sd_open_not_exact")
        reasons.extend(self._physical_sd_close_reasons(session))
        if (
            not isinstance(restore_response, dict)
            or restore_response.get("command") != "/0"
            or not response_is_framed(restore_response)
            or restore_response.get("board_mode") != "default"
        ):
            reasons.append("prior_default_restore_not_exact")
        if session.get("cleanup_errors"):
            reasons.append("prior_cleanup_errors_present")
        if session.get("failure"):
            reasons.append("prior_failure_present")
        if session.get("recovery_required_at_completion") is not False:
            reasons.append("prior_recovery_state_not_proven_clear")
        return reasons

    @staticmethod
    def _physical_sd_close_reasons(session: dict) -> list[str]:
        """The SD close half of the device evidence, shared by predecessor
        qualification and Main's device-clean predicate (Design Y): the lifecycle's
        file was closed exactly once with a framed statistics reply. Codes unchanged."""

        close_response = session.get("sd_close_response")
        reasons: list[str] = []
        # (closes) a second `j` is legitimate only after a radio-link
        # recovery that the close evidence itself records as recovered.
        close_outcome = session.get("sd_close_outcome")
        recovered_second_j = (
            session.get("sd_close_invocation_count") == 2
            and close_outcome
            in {"confirmed_after_recovery", *SD_CLOSE_FILE_CLOSED_UNCONFIRMED_OUTCOMES}
            and (session.get("radio_link_recovery_after_sd_close") or {}).get("outcome")
            == "recovered"
        )
        if session.get("sd_close_invocation_count") != 1 and not recovered_second_j:
            reasons.append("prior_sd_close_count_not_one")
        if not (
            recovered_second_j and close_outcome in SD_CLOSE_FILE_CLOSED_UNCONFIRMED_OUTCOMES
        ) and (
            not isinstance(close_response, dict)
            or not response_is_framed(close_response)
            or close_response.get("close_result") != "closed_with_statistics"
        ):
            reasons.append("prior_sd_close_not_actual_success")
        return reasons

    #: The SD lifecycle states in which no SD side effect is open on this board
    #: connection (the start fence of every purpose, Design Y).
    _SD_SESSION_CLOSED_STATES = frozenset({
        PhysicalMainSessionState.NO_SESSION,
        PhysicalMainSessionState.RESTORED_CLOSED,
    })

    def _physical_sd_session_closed(self) -> bool:
        """Whether no SD session on this board connection is open or unproven."""

        return self._physical_main_session_state in self._SD_SESSION_CLOSED_STATES

    def _main_sd_state_fence_reasons(self) -> list[str]:
        """(a) Design Y: Main's explicit SD-state fence, the technical-validation
        fence's own states (``_physical_start_chain_fence``) every Main start, on every
        path, is refused while an SD session on this connection is open or was not proved
        closed. Nothing is sent to the board."""

        if not self._physical_sd_session_closed():
            return ["main_sd_previous_file_not_closed"]
        return []

    def _main_record_on_this_connection(self, session: dict) -> bool:
        """Whether ``session`` is a Main lifecycle record made on THIS connection."""

        return bool(
            session.get("formal_attempt_identity")
            and session.get("connection_generation") == self.connection_generation
            and self.connection_identity
            and session.get("connection_identity") == self.connection_identity
        )

    def _main_same_connection_authority(
        self, profile: PhysicalStartProfile, session: dict
    ) -> dict | None:
        """(a) Design Y: a Main start's
        authority on a connection that already holds a Main lifecycle record, when that
        record is no qualified predecessor (a refused or failed start overwrote it).

        ``None`` unless the purpose is Main (the unmarked chain) and ``session`` (Main's
        retained record) is a Main record made on THIS connection; a fresh connection
        stays with the first-attempt, A2 and continuation paths and their identity
        proofs. Otherwise the evidence, whose ``reasons`` must be empty:

        1. the stream is running (the window stops it, confirmed, and then makes every
           per-run proof: drain, ``//``, the STOPPED checks and the enforced ``?``,
           ``/4``, ``//``, SD open, ``b``);
        2. the device-clean SD predicate over that record: the SD file it opened was
           closed exactly once with a statistics reply (the recovered second ``j``
           is accepted, as for a predecessor), or it opened none (a clean refusal);
        3. its clean-up reported no error.
        The SD-state fence (nothing still open) has already run for every Main start;
        recovery and configuration are refused earlier by ``ensure_acquisition_allowed``.
        The connection is the one the record was made on, and the record exists only
        because a Main start's authority passed on it, so the board id, firmware and
        dongle were already judged for this connection. Order is the attempt registry's
        (the reservation at the acquisition cursor). Nothing is sent to the board."""

        if profile.session_chain_id is not None:
            return None
        if not self._main_record_on_this_connection(session):
            return None
        reasons: list[str] = []
        if self._physical_streaming is not True or not self.is_streaming:
            reasons.append("main_start_stream_not_running")
        if session.get("sd_open_command_invoked") is True:
            close = self._physical_sd_close_reasons(session)
            if "prior_sd_close_count_not_one" in close:
                reasons.append("main_sd_previous_close_not_once")
            if "prior_sd_close_not_actual_success" in close:
                reasons.append("main_sd_previous_close_without_statistics")
            previous_sd_file = "closed_once_with_statistics" if not close else "not_proved_closed"
        else:
            previous_sd_file = "none_opened"
        if session.get("cleanup_errors"):
            reasons.append("main_sd_previous_cleanup_error")
        return {
            "rule": "same_connection_running_stream_device_clean",
            "reasons": reasons,
            "retained_attempt_identity": session.get(profile.identity_field),
            "previous_sd_file": previous_sd_file,
            "previous_start_failure": session.get("failure"),
            "connection_generation": self.connection_generation,
            "connection_identity": self.connection_identity,
        }

    @staticmethod
    def _main_start_refusal_text(
        profile: PhysicalStartProfile, qualification: dict, codes: list[str]
    ) -> str:
        """A Design Y refusal: the no-authority text with the predecessor's codes and
        the Design Y codes (for the evidence), then the plain operator sentences."""

        text = profile.messages["no_authority"].format(
            reasons=",".join([*qualification["reasons"], *codes])
        )
        return f"{text}. {main_start_refusal_text(codes)}"

    @staticmethod
    def _physical_predecessor_evidence_snapshot(session: dict, reasons: list[str]) -> dict:
        """The physical half of a predecessor snapshot (shared by both chains)."""

        close_response = session.get("sd_close_response")
        return {
            "connection_generation": session.get("connection_generation"),
            "connection_identity": session.get("connection_identity"),
            "lifecycle_state": session.get("lifecycle_state"),
            "expected_filename": session.get("expected_filename"),
            "sd_open_acknowledgement_exact": "prior_sd_open_not_exact" not in reasons,
            "sd_close_invocation_count": session.get("sd_close_invocation_count"),
            "sd_close_result": (
                close_response.get("close_result") if isinstance(close_response, dict) else None
            ),
            # A `j` was confirmed only when a framed `closed_with_statistics`
            # reply was seen. A close whose file is known closed but whose
            # confirming reply was lost (or came back as "No open file to
            # close" after the recovery) is NOT a confirmed `j`; it is
            # accepted as a predecessor through ``previous_j_outcome``.
            "previous_j_confirmed": "prior_sd_close_not_actual_success" not in reasons
            and "prior_sd_close_count_not_one" not in reasons
            and session.get("sd_close_outcome")
            not in SD_CLOSE_FILE_CLOSED_UNCONFIRMED_OUTCOMES,
            "previous_j_outcome": session.get("sd_close_outcome"),
            "previous_default_restore_ack_exact": (
                "prior_default_restore_not_exact" not in reasons
            ),
        }

    def _main_chain_retained_session(self) -> dict:
        """The retained physical lifecycle record Main's predecessor chain reads.

        Normally the current ``physical_sd_session``. While that record is a
        technical-validation one, Main instead reads the record retained just
        before the first technical session on this connection lineage, so a
        technical history can neither qualify as a Main predecessor nor change
        a Main start's first-eligible classification. Device safety is not
        hidden by this: see ``_technical_session_blocks_main_reason``.
        """

        session = dict(self.physical_sd_session)
        if is_technical_physical_session(session):
            return dict(self._main_chain_session_before_technical)
        return session

    def _technical_session_blocks_main_reason(self) -> str | None:
        """Device fence for Main: a technical-validation SD lifecycle that is
        still open, or did not end with a proved clean close, blocks a Main
        start (the chain separation must never hide an open file or an unknown
        board state). ``None`` only when the current record is not technical,
        or is a technical lifecycle whose physical evidence is complete --
        the same evidence Main demands of a predecessor
        (``_physical_predecessor_evidence_reasons`` empty), not the
        RESTORED_CLOSED label alone."""

        session = self.physical_sd_session
        if not is_technical_physical_session(session):
            return None
        evidence_reasons = self._physical_predecessor_evidence_reasons(session)
        if (
            self._physical_main_session_state is PhysicalMainSessionState.RESTORED_CLOSED
            and not evidence_reasons
        ):
            return None
        detail = ",".join(evidence_reasons) or "lifecycle_not_restored_closed"
        return (
            "A technical-validation SD session on this board connection is still open or did "
            "not end with a proved clean close (state: "
            f"{self._physical_main_session_state.value}; {detail}). Main cannot start until "
            "that session is closed cleanly; if it ended without a clean close, reconnect the "
            "board."
        )

    def technical_history_main_start_block(self) -> dict | None:
        """Read-only question the Main start door asks BEFORE reserving an
        attempt (option a) would a technical-
        validation session on this connection make this Main start fail at the
        board? Sends nothing to the board and changes nothing. ``None`` when
        the current record is not technical (Main-only behaviour unchanged).

        - an open or unproven technical lifecycle (the board's own Main fence
          would refuse);
        - a technical Run that ended normally leaves the stream stopped, and
          Main's unchanged first-start fence would then fail closed into
          recovery and consume the attempt.
        """

        if not is_technical_physical_session(self.physical_sd_session):
            return None
        unproven = self._technical_session_blocks_main_reason()
        if unproven is not None:
            return {
                "reason_code": "technical_validation_session_not_proved_closed",
                "message": unproven,
            }
        if not self._physical_streaming:
            return {
                "reason_code": "technical_validation_left_eeg_stream_stopped",
                "message": (
                    "A hardware system test left the EEG stream stopped. "
                    "Reconnect the board before a Main Run."
                ),
            }
        return None

    #: ``main_start_preflight``'s reason code (the refusal text is the start's own).
    MAIN_START_PREFLIGHT_REASON_CODE = "main_start_board_refused_before_reservation"

    def main_start_preflight(
        self,
        run_number: int,
        attempt_number: int,
        *,
        attempt_identity: str,
        continuation_claim: dict | None = None,
        recollection: bool = False,
    ) -> dict | None:
        """Read-only question the Main start door asks BEFORE reserving an attempt
        (PM pm158): would the board refuse this Main start before sending anything?

        Runs exactly the board-group refusals of ``prepare_run_start`` that send
        nothing, in the same order and with the same text -- the acquisition guard,
        the connection-identity check and ``_physical_start_authority`` (context,
        device fence, already-consumed, SD-state fence, initial / A2 / same-connection
        / continuation authority) -- for the HYPOTHETICAL attempt the reservation
        would make (``attempt_identity``, ``continuation_claim``: the registry's
        claim for it). No new rule. Sends nothing, writes nothing, changes nothing
        (no lifecycle record, no filename set). ``None`` when the start would pass
        these checks, or when this is no physical board session (the real start
        then decides, unchanged); otherwise ``{"reason_code", "message", "error"}``
        with the start's own refusal text."""

        # The unmarked (Main) chain's profile, read from the table (no purpose named).
        profile = next(
            (item for item in PHYSICAL_START_PROFILES.values() if item.session_chain_id is None),
            None,
        )
        if profile is None:
            return None
        if self.source_mode != "hardware" or self.board is None or self.is_emulator:
            return None
        context: dict = {
            profile.context_purpose_key: profile.purpose.value,
            "run_number": int(run_number),
            "attempt_number": int(attempt_number),
            profile.context_identity_key: str(attempt_identity or ""),
            "recollection": bool(recollection),
        }
        if profile.continuation_classification is not None and isinstance(
            continuation_claim, dict
        ):
            context["continuation_claim"] = dict(continuation_claim)
        try:
            self.ensure_acquisition_allowed()
            if self.connection_generation < 1 or not self.connection_identity:
                raise RuntimeError(
                    f"Physical {profile.scope_label} start lacks current connection "
                    "identity authority"
                )
            self._physical_start_authority(profile, context)
        except RuntimeError as exc:
            text = str(exc)
            return {
                "reason_code": self.MAIN_START_PREFLIGHT_REASON_CODE,
                "message": text,
                "error": text,
            }
        return None

    def _main_chain_holds_formal_record(self) -> bool:
        """Whether Main's chain holds a formal Main record for THIS connection
        (any Main lifecycle that started on it)."""

        return self._main_record_on_this_connection(self._main_chain_retained_session())

    #: Session 13d P2 timings (firmware: `j` replies only when not streaming; a
    #: backtick opens a 1000 ms multi-char window).
    MARKER_BURST_TO_STOP_QUIET_GAP_S = 1.2
    SD_CLOSE_PROBE_ATTEMPTS = 5
    SD_CLOSE_PROBE_SPACING_S = 2.0

    def _sd_close_sleep(self, seconds: float) -> None:
        time.sleep(seconds)

    def _radio_link_sleep(self, seconds: float) -> None:
        time.sleep(seconds)

    # ---- radio-link recovery: ONE primitive for every post-stop check -------

    @staticmethod
    def radio_link_reply_silent(response: dict | None) -> bool:
        """True only for a `//` that was sent and came back with zero bytes.

        A native error, an invocation exception, a refusal or any byte at all
        (garbled or contaminated included) is NOT the lock and keeps its
        existing meaning at the caller.
        """

        if not isinstance(response, dict) or response.get("invocation_error"):
            return False
        if int(response.get("native_exit_code", NATIVE_OK) or 0) != NATIVE_OK:
            return False
        if response.get("acknowledgement_classification") == ACK_NATIVE_ERROR:
            return False
        if response.get("response_length_valid") is False:
            return False
        return int(response.get("response_length") or 0) == 0 and not (
            response.get("raw_response_bytes") or response.get("raw_response_hex")
        )

    @classmethod
    def sd_close_reply_lost_shape(cls, response: dict | None) -> str | None:
        """which kind of LOST `j` reply this is, or None if it is not one.

        ``silent`` (zero bytes, the recorded case) or -- PROPOSED
        extension, held for -- ``cut_off_close_statistics``
        (began with the valid close-statistics header, cut off before its frame).
        ``cut_off_corrupted_close_statistics``
        (the same, with ONE damaged byte in the last, unfinished line; every complete
        line valid), or ``overflow_reset_close_statistics`` (the board's buffer-overflow
        / soft-reset text in place of the statistics). Never a confirmed close. Anything else (framed, garbage, error) -> None.
        """

        if cls.radio_link_reply_silent(response):
            return SD_CLOSE_REPLY_SHAPE_SILENT
        if sd_close_reply_cut_off_statistics(response):
            return SD_CLOSE_REPLY_SHAPE_CUT_OFF
        if sd_close_reply_cut_off_corrupted_statistics(response):
            return SD_CLOSE_REPLY_SHAPE_CUT_OFF_CORRUPTED
        if sd_close_reply_overflow_reset(response):
            return SD_CLOSE_REPLY_SHAPE_OVERFLOW_RESET
        return None

    def _radio_link_needed_board_mode(self) -> str:
        if (
            self._semantic_marker_mode_generation == self.connection_generation
            and self.semantic_marker_transport_status == "physical_raw_aux_active"
        ):
            return "marker"
        return "default"

    @staticmethod
    def _radio_link_now() -> str:
        return datetime.now(timezone.utc).isoformat()

    @staticmethod
    def _radio_link_failure_message(code: str, detail: str | None = None) -> str:
        what_to_do = (
            "Set EEG to Off in the side panel. Switch the EEG board off and on again "
            "\u2014 the recording on the card is safe. Set EEG back to Real, then use "
            "Resume."
        )
        if code == "firmware_changed":
            return (
                "After the automatic radio reset the EEG board reported firmware "
                f"{detail or 'that could not be read'}, not the {RADIO_LINK_EXPECTED_FIRMWARE} "
                "this session uses, so the software has stopped for recovery. " + what_to_do
            )
        if code == "settings_not_restored":
            # ``detail`` names a global-register mismatch (register
            # chip, value read, value required) when that is what failed.
            found = f" The register check found: {detail}." if detail else ""
            return (
                "The EEG board's radio link stopped returning replies (a known OpenBCI radio "
                "defect). The software reset the radio, but could not restore and confirm the "
                "board's settings, so it has stopped for recovery." + found + " " + what_to_do
            )
        return (
            "The EEG board's radio link stopped returning replies (a known OpenBCI radio "
            "defect) and the automatic radio reset did not bring it back, so the software "
            "has stopped for recovery. " + what_to_do
        )

    def _radio_link_burst(self, number: int) -> dict:
        """One write of 30 x `//`, then empty-config drains until the banner."""

        started = time.monotonic()
        burst: dict = {
            "burst": number,
            "command": "// x 30",
            "bytes_written": len(RADIO_LINK_BURST),
            "sent_at": self._radio_link_now(),
            "read_count": 0,
            "raw_response_hex": "",
            "overflow_text_seen": False,
            "overflow_seen_after_s": None,
            "banner_seen": False,
            "banner_seen_after_s": None,
            "banner_firmware": None,
            "post_burst_mode_query": None,
            "link_answered": False,
        }
        raw = bytearray()

        def absorb(evidence: dict) -> None:
            raw.extend(bytes(evidence.get("raw_response_bytes") or ()))
            text = bytes(raw).decode("latin-1")
            elapsed = round(time.monotonic() - started, 3)
            if not burst["overflow_text_seen"] and RADIO_LINK_OVERFLOW_TEXT in text:
                burst["overflow_text_seen"] = True
                burst["overflow_seen_after_s"] = elapsed
            banner = re.search(r"OpenBCI V3.*?Firmware: (v\d+\.\d+\.\d+)\s*\$\$\$", text, re.DOTALL)
            if banner and not burst["banner_seen"]:
                burst["banner_seen"] = True
                burst["banner_seen_after_s"] = elapsed
                burst["banner_firmware"] = banner.group(1)
                burst["banner"] = banner.group(0)

        absorb(invoke_raw_config_board(self.board, RADIO_LINK_BURST))
        deadline = started + RADIO_LINK_DRAIN_BOUND_S
        while (
            not burst["banner_seen"]
            and burst["read_count"] < RADIO_LINK_DRAIN_MAX_READS
            and time.monotonic() < deadline
            # the overflow report arrives within ~0.2 s when the burst works;
            # with none after ~2 s of reads, go on to the next burst
            and (burst["overflow_text_seen"] or burst["read_count"] < RADIO_LINK_OVERFLOW_WAIT_READS)
        ):
            self._radio_link_sleep(RADIO_LINK_DRAIN_INTERVAL_S)
            absorb(invoke_raw_config_board(self.board, ""))
            burst["read_count"] += 1
        text = bytes(raw).decode("latin-1")
        burst["raw_response_hex"] = bytes(raw).hex()
        if burst["overflow_text_seen"]:
            start = text.index(RADIO_LINK_OVERFLOW_TEXT)
            end = text.find("$$$", start)
            line_start = text.rfind("Failure:", 0, start)
            burst["overflow_text"] = text[max(0, line_start): (end + 3) if end >= 0 else None]
        burst["elapsed_s"] = round(time.monotonic() - started, 3)
        return burst

    def recover_radio_link(
        self,
        context: str,
        *,
        board_mode: str | None = None,
        detection: dict | None = None,
    ) -> dict:
        """reset a locked radio link and restore the board's settings.

        Called by every post-stop check (the impedance residue sync, the probe
        before the Run-end SD close, and the stopped `//` mode query that Arm
        and every Run start use) after its `//` came back with zero bytes.
        (1) up to two bursts of 30 x `//`, each requiring the radio's overflow
        report AND a banner naming firmware v3.1.2 and then a clean `//`
        frame; (2) all 16 channel settings re-sent and acknowledged; (3) the
        board mode ``board_mode`` (default: the one the session holds) set and
        verified by `//`; (4) a `?` register readback that matches the
        expected settings. The CALLER then redoes its interrupted step.
        Anything short of that requires configuration recovery and raises
        ``RadioLinkRecoveryFailed``. Runs on the caller's thread (never on the
        event loop) under the caller's locks; it uses only the raw stopped
        transport, so it works inside an impedance transaction.
        """

        if self.board is None:
            raise RadioLinkRecoveryFailed("Board is unavailable", {"context": context})
        needed = str(board_mode or self._radio_link_needed_board_mode())
        record: dict = {
            "kind": "radio_link_recovery",
            "context": str(context),
            "detected_at": self._radio_link_now(),
            "detection": dict(detection or {"command": "//", "reply_bytes": 0}),
            "bursts": [],
            "overflow_text": None,
            "banner": None,
            "configuration": None,
            "board_mode": {"needed": needed, "set_response": None, "verified": None},
            "register_check": None,
            "outcome": "in_progress",
            "failure_code": None,
            "failure_reason": None,
            "operator_message": None,
            "completed_at": None,
        }
        self.radio_link_recoveries.append(record)
        stop_progress.note(self, stop_progress.RADIO_RESET)
        detected_bytes = record["detection"].get("reply_bytes")
        # Only a recorded byte count of a cut-off reply changes the wording
        # (the rig check records a non-numeric "answered" for a forced burst).
        if isinstance(detected_bytes, int) and not isinstance(detected_bytes, bool) and detected_bytes > 0:
            logger.warning(
                "%s: the EEG board's reply to `%s` was cut off after %d bytes; "
                "sending one burst of 30 `//` queries to reset the radio",
                context,
                record["detection"].get("command", "?"),
                detected_bytes,
            )
        else:
            logger.warning(
                "%s: the EEG board's radio link returned no reply after a stop; "
                "sending one burst of 30 `//` queries to reset the radio",
                context,
            )

        def fail(code: str, reason: str, detail: str | None = None):
            message = self._radio_link_failure_message(code, detail)
            record.update({
                "outcome": "failed",
                "failure_code": code,
                "failure_reason": reason,
                "operator_message": message,
                "completed_at": self._radio_link_now(),
            })
            self.radio_link_notice = {
                "message": message, "outcome": "failed",
                "at": record["completed_at"], "context": record["context"],
            }
            logger.error("%s: radio link recovery failed (%s): %s", context, code, reason)
            self.require_configuration_recovery(message)
            return RadioLinkRecoveryFailed(message, record)

        try:
            established = self.firmware_identity.get("identity") if self.firmware_identity else None
            link = False
            for number in range(1, RADIO_LINK_MAX_BURSTS + 1):
                burst = self._radio_link_burst(number)
                record["bursts"].append(burst)
                logger.warning(
                    "%s: radio reset burst %d: overflow report %s, banner %s (firmware %s)",
                    context, number,
                    "seen" if burst["overflow_text_seen"] else "not seen",
                    "seen" if burst["banner_seen"] else "not seen",
                    burst["banner_firmware"],
                )
                if burst["overflow_text_seen"] and record["overflow_text"] is None:
                    record["overflow_text"] = burst.get("overflow_text")
                if burst["banner_seen"]:
                    record["banner"] = burst.get("banner")
                    firmware = burst["banner_firmware"]
                    if firmware != RADIO_LINK_EXPECTED_FIRMWARE or (
                        established not in (None, FIRMWARE_UNKNOWN) and firmware != established
                    ):
                        raise fail(
                            "firmware_changed",
                            f"reset banner reported firmware {firmware}; expected "
                            f"{RADIO_LINK_EXPECTED_FIRMWARE}",
                            firmware,
                        )
                if not (burst["overflow_text_seen"] and burst["banner_seen"]):
                    continue
                query = capture_stopped_response(self.board, "//", "mode_query")
                burst["post_burst_mode_query"] = {
                    "raw_response_hex": query.get("raw_response_hex"),
                    "acknowledgement_classification": query.get("acknowledgement_classification"),
                    "board_mode": query.get("board_mode"),
                }
                burst["link_answered"] = (
                    query.get("acknowledgement_classification") == ACK_EXACT_CLEAN
                    and query.get("board_mode") is not None
                )
                if burst["link_answered"]:
                    link = True
                    break
            if not link:
                raise fail(
                    "link_not_restored",
                    f"no overflow report, v{RADIO_LINK_EXPECTED_FIRMWARE[1:]} banner and clean "
                    f"`//` frame after {len(record['bursts'])} bursts",
                )
            try:
                self._radio_link_restore_settings(record, needed)
            except RadioLinkRecoveryFailed:
                raise
            except Exception as exc:  # noqa: BLE001 -- reported, fail closed
                global_problems = [
                    text for text in ((record.get("register_check") or {}).get("mismatches") or [])
                    if is_global_register_mismatch(text)
                ]
                raise fail(
                    "settings_not_restored",
                    f"{type(exc).__name__}: {exc}",
                    operator_mismatch_detail(global_problems, channel_limit=0) or None,
                ) from exc
        except RadioLinkRecoveryFailed:
            raise
        except Exception as exc:  # noqa: BLE001 -- any transport fault fails closed
            raise fail("link_not_restored", f"{type(exc).__name__}: {exc}") from exc

        record["outcome"] = "recovered"
        record["operator_message"] = RADIO_LINK_RECOVERED_MESSAGE
        record["completed_at"] = self._radio_link_now()
        self.radio_link_notice = {
            "message": RADIO_LINK_RECOVERED_MESSAGE, "outcome": "recovered",
            "at": record["completed_at"], "context": record["context"],
        }
        logger.warning(
            "%s: radio link recovered after %d burst(s); 16 channel settings, board mode %s "
            "and register readback restored",
            context, len(record["bursts"]), needed,
        )
        return dict(record)

    def _radio_link_restore_settings(self, record: dict, needed: str) -> None:
        """Re-apply what the radio's soft reset returned to defaults."""

        failure = None
        try:
            self._establish_hardware_configuration()
        except Exception as exc:  # noqa: BLE001
            failure = f"channel settings not acknowledged: {type(exc).__name__}: {exc}"
        record["configuration"] = {
            "status": "acknowledged" if failure is None else "not_acknowledged",
            "channels_acknowledged": 16 if failure is None else None,
            "configuration_generation": self.configuration_authority.generation,
            "at": self._radio_link_now(),
            "error": failure,
        }
        if failure is not None:
            raise RuntimeError(failure)

        stop_progress.note(self, stop_progress.CHECKING_BOARD)
        mode = record["board_mode"]
        if needed == "marker":
            set_response = capture_stopped_response(self.board, "/4", "marker_set")
            mode["set_response"] = set_response.get("parsed_ascii_frame")
        elif needed != "default":
            raise RuntimeError(f"unsupported board mode for radio-link recovery: {needed}")
        query = capture_stopped_response(self.board, "//", "mode_query")
        mode["verified"] = query.get("board_mode") if response_is_framed(query) else None
        mode["at"] = self._radio_link_now()
        if mode["verified"] != needed:
            raise RuntimeError(f"board mode read {mode['verified']!r}, expected {needed!r}")

        # eeg-review F2: the checked query (text after the dump -> settle, drain,
        # re-read once). A trailing text that persists is recorded here as evidence
        # only: pm339 Q4 is a refusal to START, not a stop rule, and this recovery can
        # run inside a Run's end sequence. On every path, the Run-start path included,
        # the risk is covered by the re-read comparison below: every register is
        # compared with the configuration authority and a mismatch fails the recovery.
        readback = query_registers_checked(self.board, sleep_fn=self._radio_link_sleep)
        self.record_register_readback(readback)
        check: dict = {
            "status": "unreadable",
            "readback_at": readback.get("readback_at"),
            "attempt_count": readback.get("attempt_count"),
            "mismatches": [],
            "error": readback.get("error"),
            "trailing_reply": readback.get("trailing_reply"),
            # P4: keep the raw `?` reply with the recovery evidence (the
            # readback already holds it; hex is capped at 8 KiB by readback_from_raw).
            "response_length": readback.get("response_length"),
            "raw_response_hex": readback.get("raw_response_hex"),
            "raw_response_sha256": readback.get("raw_response_sha256"),
        }
        record["register_check"] = check
        if readback.get("status") != "parsed" or not readback.get("parsed"):
            raise RuntimeError(f"register readback unavailable: {readback.get('error')}")
        expected = [self.configuration_authority.snapshot(channel) for channel in range(1, NUM_EEG_CHANNELS + 1)]
        mismatches = expected_mismatches(readback["parsed"], expected)
        check["mismatches"] = list(mismatches)  # evidence: complete
        check["status"] = "matches_expected" if not mismatches else "mismatch"
        if mismatches:
            raise RuntimeError(
                f"register readback mismatch: {operator_mismatch_detail(mismatches, channel_limit=4)}"
            )

    @staticmethod
    def _attempt_record(attempt: int, response: dict | None, started: float, error: str | None = None) -> dict:
        record = {
            "attempt": attempt,
            "started_monotonic_s": started,
            "elapsed_monotonic_s": time.monotonic() - started,
            "raw_response_hex": str((response or {}).get("raw_response_hex") or ""),
            "acknowledgement_classification": (response or {}).get("acknowledgement_classification"),
        }
        if error is not None:
            record["error"] = error
        return record

    def _probe_board_before_sd_close(
        self, evidence: dict, context: str, *, allow_recovery_cleanup: bool = False
    ) -> None:
        """Require a `//` reply (bytes ending `$$$`) before sending `j`; else fail closed.

        when every probe came back with zero bytes (the radio lock) the
        radio is reset and the board's settings restored by
        ``recover_radio_link`` first; `j` then follows as usual, so the Run
        still gets exactly one confirmed close. Garbled replies, errors and a
        failed recovery fail closed as before.
        """

        attempts: list[dict] = []
        replied = False
        all_silent = True
        for number in range(1, max(1, self.SD_CLOSE_PROBE_ATTEMPTS) + 1):
            started = time.monotonic()
            response = None
            error = None
            try:
                response = self.send_stopped_cyton_command(
                    "//", response_kind="mode_query", provenance=f"{context}_sd_close_probe_{number}",
                    allow_recovery_cleanup=allow_recovery_cleanup,
                )
            except Exception as exc:  # noqa: BLE001
                error = f"{type(exc).__name__}: {exc}"
            record = self._attempt_record(number, response, started, error)
            raw = bytes.fromhex(record["raw_response_hex"])
            record["replied"] = reply_ends_with_terminator(raw)
            all_silent = all_silent and error is None and self.radio_link_reply_silent(response)
            attempts.append(record)
            if record["replied"]:
                replied = True
                break
            if number < self.SD_CLOSE_PROBE_ATTEMPTS:
                self._sd_close_sleep(self.SD_CLOSE_PROBE_SPACING_S)
        evidence["sd_close_probe"] = {"command": "//", "attempts": attempts, "replied": replied}
        self.physical_sd_session = dict(evidence)
        operator_message = None
        if not replied and all_silent and self.recovery_required:
            #  (the rule (a)) under recovery the configuration is
            # unknown, so nothing may write to the board; no radio reset.
            evidence["radio_link_recovery_withheld_under_recovery"] = {
                "detected_by": "//",
                "probe_attempts": len(attempts),
                "reason": "configuration recovery required",
            }
            operator_message = SD_CLOSE_UNDER_RECOVERY_NO_WRITE_MESSAGE
            self.physical_sd_session = dict(evidence)
        elif not replied and all_silent:
            # zero bytes to every `//` after the confirmed stop is the
            # radio lock. Reset the radio and restore the board's settings
            # BEFORE `j`, so the Run still gets exactly one confirmed close.
            try:
                evidence["radio_link_recovery"] = self.recover_radio_link(
                    f"{context}_before_sd_close",
                    detection={"command": "//", "probe_attempts": len(attempts), "reply_bytes": 0},
                )
                replied = True
                evidence["sd_close_probe"]["replied_after_radio_link_recovery"] = True
                stop_progress.note(self, stop_progress.CLOSING_CARD)
            except RadioLinkRecoveryFailed as exc:
                evidence["radio_link_recovery"] = exc.record
                operator_message = str(exc)
            self.physical_sd_session = dict(evidence)
        if not replied:
            evidence["board_unresponsive_before_sd_close"] = True
            failure = RuntimeError(
                "board_unresponsive_before_sd_close: the board gave no reply to the `//` probe "
                f"after {len(attempts)} attempts; `j` was not sent"
                + (f". {operator_message}" if operator_message else "")
            )
            evidence["failure"] = f"{type(failure).__name__}: {failure}"
            self._mark_physical_main_unknown(
                evidence,
                f"{context}: board_unresponsive_before_sd_close; SD close and `/0` withheld"
                + (f". {operator_message}" if operator_message else ""),
            )
            raise failure

    def _diagnose_missing_sd_close_ack(self, evidence: dict, context: str) -> str:
        """Diagnostics before a missing-`j` fail-closed (evidence only).

        ONE `//` (did the board answer after `j`?) and a census of who holds
        the dongle's tty. Records both in the close evidence and returns the
        plain-words summary the abort message carries. Never raises and never
        changes the outcome: the caller fails closed whatever is found.
        """

        started = time.monotonic()
        response: dict = {}
        error = None
        try:
            response = self.send_stopped_cyton_command(
                "//", response_kind="mode_query", provenance=f"{context}_sd_close_missing_ack_probe"
            )
        except Exception as exc:  # noqa: BLE001
            error = f"{type(exc).__name__}: {exc}"
        probe = self._attempt_record(1, response, started, error)
        probe["command"] = "//"
        probe["board_mode"] = response.get("board_mode")
        # A probe that was refused or raised was never asked: "not asked", not "no".
        answered = (
            None
            if error
            else bytes.fromhex(probe["raw_response_hex"]).rstrip(b"\r\n \x00").endswith(b"$$$")
        )
        probe["replied"] = answered
        probe["not_asked_error"] = error
        try:
            census = tty_holder_census(self.serial_port)
        except Exception as exc:  # noqa: BLE001
            census = {"port": self.serial_port, "in_process_fd_count": None,
                      "other_processes": [], "error": f"{type(exc).__name__}: {exc}"}
        in_process = census.get("in_process_fd_count")
        others = census.get("other_processes") or []
        evidence["sd_close_missing_ack_diagnostic"] = {
            "after_j_probe": probe,
            "board_answered_after_j": answered,
            "tty_census": census,
        }
        evidence["board_answered_after_j"] = answered
        evidence["tty_openers_in_process"] = in_process
        evidence["tty_other_process_holders"] = len(others)
        self.physical_sd_session = dict(evidence)
        summary = (
            f"board answered after j: {f'not asked ({error})' if error else ('yes' if answered else 'no')}; "
            f"tty openers in-process: {'unknown' if in_process is None else in_process}; "
            f"other processes holding the port: {len(others)}"
        )
        unreadable = int(census.get("unreadable_process_count") or 0)
        logger.error(
            "%s: SD close `j` acknowledgement missing. %s (port %s; unreadable processes %d; "
            "in-process fds %s; other holders %s)",
            context,
            summary,
            census.get("port"),
            unreadable,
            census.get("in_process_fds"),
            others,
        )
        return summary

    def _sd_close_after_radio_lock(
        self,
        evidence: dict,
        attempts: list[dict],
        context: str,
        *,
        first_reply_shape: str = SD_CLOSE_REPLY_SHAPE_SILENT,
        first_reply_bytes: int = 0,
    ) -> dict:
        """`j` came back with zero bytes (the radio lock at the close).

        PROPOSED extension (held) a `j`
        reply cut off inside a valid close-statistics frame
        (``first_reply_shape="cut_off_close_statistics"``) takes this same
        path, and a cut-off second `j` counts like a silent one. A cut-off
        reply is never a confirmed close (that needs the framed reply).

        a FIRST reply cut off with
        one damaged byte in its last line (``cut_off_corrupted_close_statistics``)
        takes this same path. A damaged SECOND reply is not accepted: the close
        fails closed (``SD_CLOSE_REPLY_CORRUPTED_AFTER_RECOVERY_MESSAGE``).

        Run the recovery (one burst, confirm the link, restore the
        settings), then send `j` exactly once more:

        * a framed reply confirms the close (``confirmed_after_recovery``);
        * silent again, link confirmed: the firmware is silent on `j` only when
          no file is open, so the first `j` closed the file and only its reply
          was lost -- ``closed_reply_lost``, recorded loudly, the Run continues;
        * recovery failed (or the line is not proved quiet) raises, the close
          fails closed as before.

        Returns the second `j`'s response evidence.
        """

        try:
            recovery = self.recover_radio_link(
                f"{context}_after_sd_close",
                detection={
                    "command": CYTON_SD_CLOSE_COMMAND,
                    "reply_bytes": int(first_reply_bytes),
                    "reply_shape": first_reply_shape,
                },
            )
        except RadioLinkRecoveryFailed as exc:
            evidence["radio_link_recovery_after_sd_close"] = exc.record
            evidence["sd_close_outcome"] = "recovery_failed"
            self.physical_sd_session = dict(evidence)
            raise
        evidence["radio_link_recovery_after_sd_close"] = recovery
        self.physical_sd_session = dict(evidence)
        stop_progress.note(self, stop_progress.CONFIRMING_CLOSE)
        # The second `j` goes only into a line proved quiet and empty.
        drain = drain_cyton_serial_rx_until_cleared(self.board)
        evidence["sd_close_second_j_drain"] = drain
        if not drain["serial_rx_cleared"]:
            evidence["sd_close_second_j_withheld"] = "drain_not_cleared"
            raise RuntimeError("Second SD close withheld: serial RX clearance not proven")
        if drain["total_drained_bytes"]:
            evidence["sd_close_second_j_withheld"] = "drain_not_empty"
            raise RuntimeError("Second SD close withheld: bytes arrived after the radio recovery")
        evidence["sd_close_invocation_count"] = 2
        started = time.monotonic()
        response = self.send_stopped_cyton_command(
            CYTON_SD_CLOSE_COMMAND,
            response_kind="sd_close",
            provenance=f"{context}_sd_close_after_recovery",
        )
        attempts.append(self._attempt_record(2, response, started))
        evidence["sd_close_response"] = response
        second_reply_bytes = len(bytes.fromhex(attempts[-1]["raw_response_hex"]))
        framed = response_is_framed(response)
        if framed:
            second_reply_shape = (
                SD_CLOSE_REPLY_SHAPE_NO_OPEN_FILE
                if response.get("close_result") == "no_open_file"
                else SD_CLOSE_REPLY_SHAPE_FULL
            )
        else:
            second_reply_shape = self.sd_close_reply_lost_shape(response)
        if second_reply_shape is not None:
            # the reply sequence travels with the recovery record into
            # the Run summary and the technical trace.
            shapes = [first_reply_shape, second_reply_shape]
            inconsistent = (
                tuple(shapes) in SD_CLOSE_REPLY_SEQUENCES_INCONSISTENT_WITH_FIRMWARE_RULE
            )
            evidence["sd_close_reply_shapes"] = list(shapes)
            evidence["sd_close_reply_bytes"] = [int(first_reply_bytes), second_reply_bytes]
            evidence["reply_sequence_inconsistent_with_firmware_rule"] = inconsistent
            recovery = dict(
                recovery,
                sd_close_reply_shapes=list(shapes),
                sd_close_reply_bytes=[int(first_reply_bytes), second_reply_bytes],
                reply_sequence_inconsistent_with_firmware_rule=inconsistent,
            )
            evidence["radio_link_recovery_after_sd_close"] = recovery
            if inconsistent:
                logger.error(
                    "%s: SD close reply sequence %s contradicts the firmware rule "
                    "(close statistics begin only when an open file is closed); "
                    "recorded, the Run is not stopped for it",
                    context,
                    " then ".join(shapes),
                )
        if framed:
            # A framed "No open file to close" means the first `j` closed the
            # file (its statistics reply was lost): the file is closed, but no
            # `j` statistics reply was ever seen, so it is not a confirmation.
            evidence["sd_close_outcome"] = (
                "closed_no_open_file_after_recovery"
                if response.get("close_result") == "no_open_file"
                else "confirmed_after_recovery"
            )
            recovery = dict(recovery, sd_close_outcome=evidence["sd_close_outcome"])
            evidence["radio_link_recovery_after_sd_close"] = recovery
        elif second_reply_shape is not None and (
            second_reply_shape == SD_CLOSE_REPLY_SHAPE_OVERFLOW_RESET
            or (
                first_reply_shape == SD_CLOSE_REPLY_SHAPE_OVERFLOW_RESET
                and second_reply_shape != SD_CLOSE_REPLY_SHAPE_SILENT
            )
        ):
            # the board's overflow text again after the radio reset, or any
            # incomplete second reply after a first overflow reply: only a
            # framed or a silent second reply is accepted. Fail closed.
            evidence["sd_close_second_reply_overflow_or_incomplete"] = True
            self.physical_sd_session = dict(evidence)
            raise RuntimeError(SD_CLOSE_REPLY_OVERFLOW_AFTER_RECOVERY_MESSAGE)
        elif second_reply_shape == SD_CLOSE_REPLY_SHAPE_CUT_OFF_CORRUPTED:
            # after the radio reset the link must answer cleanly; a
            # damaged second reply is never taken as a lost one. Fail closed.
            evidence["sd_close_second_reply_corrupted"] = True
            self.physical_sd_session = dict(evidence)
            raise RuntimeError(SD_CLOSE_REPLY_CORRUPTED_AFTER_RECOVERY_MESSAGE)
        elif second_reply_shape is not None:
            cut_off = bool(SD_CLOSE_REPLY_SHAPES_STATISTICS_BEGUN.intersection(shapes))
            overflow = shapes[0] == SD_CLOSE_REPLY_SHAPE_OVERFLOW_RESET
            if overflow:
                message = SD_CLOSE_REPLY_OVERFLOW_RESET_MESSAGE
            elif shapes == [SD_CLOSE_REPLY_SHAPE_SILENT, SD_CLOSE_REPLY_SHAPE_CUT_OFF]:
                message = SD_CLOSE_REPLY_SILENT_THEN_CUT_OFF_MESSAGE
            elif shapes[0] == SD_CLOSE_REPLY_SHAPE_CUT_OFF_CORRUPTED:
                message = SD_CLOSE_REPLY_CUT_OFF_CORRUPTED_MESSAGE
            elif cut_off:
                message = SD_CLOSE_REPLY_CUT_OFF_MESSAGE
            else:
                message = SD_CLOSE_REPLY_LOST_MESSAGE
            evidence["sd_close_outcome"] = "closed_reply_lost"
            recovery = dict(recovery, sd_close_outcome="closed_reply_lost")
            evidence["radio_link_recovery_after_sd_close"] = recovery
            evidence["sd_close_reply_lost"] = {
                "operator_message": message,
                "reply_shapes": shapes,
                "reply_bytes": [int(first_reply_bytes), second_reply_bytes],
                "reply_sequence_inconsistent_with_firmware_rule": inconsistent,
                "reasoning": (
                    (
                        f"the j replies were {shapes[0]} then {shapes[1]}, with the radio link "
                        "recovered and confirmed between them; the first reply was the "
                        "board's radio-buffer overflow text (it had started the close "
                        "statistics and then reset its radio) and the second was silent, "
                        "and the firmware starts the close statistics only when it closes "
                        "an open file"
                    )
                    if overflow
                    else (
                        f"the j replies were {shapes[0]} then {shapes[1]}, with the radio link "
                        "recovered and confirmed between them; a cut-off reply began with the "
                        "close-statistics header and was cut off before its frame, and the "
                        "firmware starts that reply only when it closes an open file"
                    )
                    if cut_off
                    else (
                        "j was silent, the radio link was recovered and confirmed, and a second "
                        "j was silent again; the firmware is silent on j only when no file is open"
                    )
                ),
                "attempts": [dict(a) for a in attempts],
                "radio_link_recovery_outcome": recovery.get("outcome"),
                # Run 1's card readout showed the card cannot distinguish a
                # closed from an unclosed file in firmware v3.1.2.
                "card_readout_confirms": "not_determinable_from_card",
            }
            self.radio_link_notice = {
                "message": message,
                "outcome": "closed_reply_lost",
                "at": self._radio_link_now(),
                "context": f"{context}_after_sd_close",
            }
            logger.error(
                "%s: SD close CLOSED, REPLY LOST. `j` replies were %s with the radio link "
                "recovered between; the file is closed, only its reply was lost "
                "(attempts: %s)",
                context,
                " then ".join(shapes),
                attempts,
            )
        self.physical_sd_session = dict(evidence)
        return response

    def _safely_close_physical_sd_while_stopped(
        self,
        evidence: dict,
        *,
        close_delay_s: float,
        restore_stream: bool,
        context: str,
        harden_sd_close: bool = False,
        allow_recovery_cleanup: bool = False,
    ) -> dict:
        """Own stopped-state physical SD close, settlement, and safe `/0` restore.

        ``harden_sd_close`` (Session 13d P2, set by ``close_physical_main_recording``
        only) require a `//` reply first; if `j` is then silent, recovery and one more `j`.

        ``allow_recovery_cleanup`` ((d); set by
        ``close_physical_main_recording`` only when this connection generation
        owns the open session and configuration recovery is required) the `//`
        probe, the `j` close and the `/0` restore pass the ``recovery_required``
        guard of ``send_stopped_cyton_command``, as the recovery's own `/0`
        cleanup does. Under recovery the only commands this close sends are
        `//`, `j` and `/0` (plus the stream stop and, if asked, the restart)
        a silent `//` probe or a silent / cut-off `j` does NOT start the
         radio-link recovery (that would re-send every channel and
        lead-off setting and clear the recovery); the close fails closed, the
        session is marked unknown and ``recovery_required`` stays True
         (review option (a)). Only the operator's Off ->
        power-cycle -> Real clears it.

        Shared by the Main and technical-validation paths (one board, one SD
        lifecycle); only the wording in evidence names which session it was.
        """

        scope = _physical_session_scope(evidence)
        if self._physical_main_session_state not in {
            PhysicalMainSessionState.SD_OPEN_INVOKED_OUTCOME_UNCERTAIN,
            PhysicalMainSessionState.SD_OPEN_CONFIRMED,
            PhysicalMainSessionState.CLOSE_IN_PROGRESS,
        }:
            raise RuntimeError(f"No current physical {scope} SD side effect is owned for close")
        stop_progress.note(self, stop_progress.CLOSING_CARD)

        # fix: this routine stops the
        # physical stream, drains, closes the SD file and (if
        # restore_stream) restarts the stream while is_streaming stays
        # True. Command drains alone total well over the watchdog's
        # default threshold, so suspend it directly for the whole
        # attempt, success or failure -- identical treatment of
        # recover_normal_configuration.
        self._stream_loss_watchdog_suspended = True
        try:
            evidence.update({
                "host_board_buffer_drained": False,
                "serial_rx_clearance_obj": None,
                "sd_close_invocation_count": 0,
                "sd_close_response": None,
                "sd_close_confirmed": False,
                "close_delay_s": float(close_delay_s),
                "close_delay_completed": False,
                "restore_mode_command": "/0",
                "restore_mode_response": None,
                "stream_restored": False,
                "stream_stop_confirmed": not self._physical_streaming,
                "final_state": "close_in_progress",
            })
            self._set_physical_main_session_state(
                PhysicalMainSessionState.CLOSE_IN_PROGRESS,
                evidence,
            )

            if self._physical_streaming:
                try:
                    self._stop_physical_stream_for_lifecycle(context)
                except Exception as exc:
                    reason = self.recovery_reason or (
                        f"{context}: physical stream cessation could not be proved: "
                        f"{type(exc).__name__}: {exc}"
                    )
                    evidence["failure"] = f"{type(exc).__name__}: {exc}"
                    self._mark_physical_main_unknown(evidence, reason)
                    raise
                evidence["stream_stop_confirmed"] = True

            try:
                self.board.get_board_data()
                evidence["host_board_buffer_drained"] = True
                self.physical_sd_session = dict(evidence)
            except Exception as exc:
                evidence["failure"] = f"{type(exc).__name__}: {exc}"
                reason = (
                    f"{context}: host board-buffer drain could not be confirmed before "
                    f"serial RX clearance: {type(exc).__name__}: {exc}"
                )
                self._mark_physical_main_unknown(evidence, reason)
                raise RuntimeError(reason) from exc

            try:
                serial_rx_clearance_obj = drain_cyton_serial_rx_until_cleared(self.board)
            except Exception as exc:
                evidence["failure"] = f"{type(exc).__name__}: {exc}"
                reason = (
                    f"{context}: serial RX clearance could not be completed: "
                    f"{type(exc).__name__}: {exc}"
                )
                self._mark_physical_main_unknown(evidence, reason)
                raise RuntimeError(reason) from exc
            evidence["serial_rx_clearance_obj"] = serial_rx_clearance_obj
            self.physical_sd_session = dict(evidence)
            if not serial_rx_clearance_obj["serial_rx_cleared"]:
                failure = RuntimeError(
                    "Cyton serial RX clearance was not proven within the bounded read limit"
                )
                evidence["failure"] = f"{type(failure).__name__}: {failure}"
                self._mark_physical_main_unknown(
                    evidence,
                    f"{context}: serial RX clearance was not proven; SD close and `/0` withheld",
                )
                raise failure

            if harden_sd_close:
                self._probe_board_before_sd_close(
                    evidence, context, allow_recovery_cleanup=allow_recovery_cleanup
                )

            close_failure: Exception | None = None
            evidence["sd_close_invocation_count"] = 1
            self.physical_sd_session = dict(evidence)
            settled_at = None
            try:
                first_started = time.monotonic()
                # plan C5: the first `j` gets up to SD_CLOSE_ACK_DEADLINE_S for a late
                # reply (empty re-reads only); silence is classed after the deadline.
                response_evidence = self.send_stopped_cyton_command(
                    CYTON_SD_CLOSE_COMMAND,
                    response_kind="sd_close",
                    provenance=f"{context}_sd_close",
                    allow_recovery_cleanup=allow_recovery_cleanup,
                    ack_deadline_s=SD_CLOSE_ACK_DEADLINE_S,
                    ack_sleep=self._sd_close_sleep,
                )
                evidence["sd_close_response"] = response_evidence
                if harden_sd_close:
                    attempts = [self._attempt_record(1, response_evidence, first_started)]
                    evidence["sd_close_attempts"] = attempts
                    first_shape = self.sd_close_reply_lost_shape(response_evidence)
                    if first_shape is not None:
                        # silence after `j` is the radio lock. Recover the
                        # link, then ONE more `j`. No blind re-send.
                        # PROPOSED extension: a reply cut off inside the valid
                        # close-statistics frame takes the same path. so
                        # does one cut off with a damaged byte in its last line.
                        evidence["sd_close_first_reply_shape"] = first_shape
                        if self.recovery_required:
                            #  (the rule (a)) never the
                            # recovery under recovery; fail closed unwritten.
                            evidence["radio_link_recovery_withheld_under_recovery"] = {
                                "detected_by": CYTON_SD_CLOSE_COMMAND,
                                "reply_shape": first_shape,
                                "reason": "configuration recovery required",
                            }
                            self.physical_sd_session = dict(evidence)
                            raise RuntimeError(SD_CLOSE_UNDER_RECOVERY_NO_WRITE_MESSAGE)
                        response_evidence = self._sd_close_after_radio_lock(
                            evidence,
                            attempts,
                            context,
                            first_reply_shape=first_shape,
                            first_reply_bytes=len(
                                bytes.fromhex(attempts[0]["raw_response_hex"])
                            ),
                        )
            except Exception as exc:
                close_failure = exc
                evidence["close_failure"] = f"{type(exc).__name__}: {exc}"
            finally:
                settled_at = time.monotonic()
                deadline = settled_at + max(0.0, float(close_delay_s))
                while True:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        break
                    time.sleep(remaining)
                evidence["close_delay_completed"] = True
                evidence["close_settled_monotonic_s"] = settled_at
                self.physical_sd_session = dict(evidence)

            evidence["sd_close_confirmed"] = close_failure is None and response_is_framed(
                evidence.get("sd_close_response") or {}
            )
            reply_lost = (
                close_failure is None and evidence.get("sd_close_outcome") == "closed_reply_lost"
            )
            if not evidence["sd_close_confirmed"] and not reply_lost:
                failure = close_failure or RuntimeError(
                    "Cyton SD close acknowledgement is missing or unknown"
                )
                if harden_sd_close:
                    # amendment to brief (declined) evidence
                    # only, the close still fails closed exactly as before.
                    findings = self._diagnose_missing_sd_close_ack(evidence, context)
                    loud = RuntimeError(f"{failure} ({findings})")
                    loud.__cause__ = close_failure
                    failure = loud
                evidence["failure"] = f"{type(failure).__name__}: {failure}"
                reason = (
                    f"{context}: physical {scope} SD close could not be confirmed after "
                    f"settlement: {type(failure).__name__}: {failure}"
                )
                self._mark_physical_main_unknown(evidence, reason)
                raise failure

            evidence["final_state"] = "close_confirmed_for_restore"
            self._set_physical_main_session_state(
                PhysicalMainSessionState.CLOSE_CONFIRMED_FOR_RESTORE,
                evidence,
            )
            stop_progress.note(self, stop_progress.RESTORING_MODE)
            try:
                restore_evidence = self.send_stopped_cyton_command(
                    "/0",
                    response_kind="default_set",
                    provenance=f"{context}_restore_default_mode",
                    allow_recovery_cleanup=allow_recovery_cleanup,
                )
                evidence["restore_mode_response_evidence"] = restore_evidence
                evidence["restore_mode_response"] = restore_evidence.get("parsed_ascii_frame")
                if not response_is_framed(restore_evidence):
                    raise RuntimeError("Cyton /0 restoration acknowledgement is missing or invalid")
                self._clear_physical_marker_authority("default board mode restored")
                if restore_stream:
                    self.board.start_stream(45000)
                    self._physical_streaming = True
                    evidence["stream_restored"] = True
            except Exception as exc:
                evidence["failure"] = f"{type(exc).__name__}: {exc}"
                self._mark_physical_main_unknown(
                    evidence,
                    f"{context}: physical {scope} `/0` restoration or stream restoration "
                    f"could not be confirmed: {type(exc).__name__}: {exc}",
                )
                raise

            evidence["open_state"] = "closed_awaiting_sd"
            evidence["final_state"] = "awaiting_sd"
            # (d) a close under configuration recovery records that
            # the recovery still stands (the next start's predecessor check reads it).
            evidence["recovery_required_at_completion"] = bool(self.recovery_required)
            self._clear_physical_marker_authority(f"physical {scope} recording closed")
            self._set_physical_main_session_state(
                PhysicalMainSessionState.RESTORED_CLOSED,
                evidence,
            )
            return dict(evidence)
        finally:
            self._stream_loss_watchdog_suspended = False
            self._stream_loss_last_successful_sample_monotonic = time.monotonic()

    def _stop_physical_stream_for_lifecycle(self, context: str) -> None:
        """Stop the stream or make the physical session recovery-required."""

        # Session 13d P2: keep a quiet gap after the end of a marker burst before `s`.
        last_marker = self._last_marker_command_end_monotonic
        if last_marker is not None:
            remaining = self.MARKER_BURST_TO_STOP_QUIET_GAP_S - (time.monotonic() - last_marker)
            if remaining > 0:
                self._sd_close_sleep(remaining)
            self._last_marker_command_end_monotonic = None
        try:
            self.board.stop_stream()
        except Exception as exc:
            reason = (
                f"{context}: stop_stream failed; physical stream cessation is unconfirmed: "
                f"{type(exc).__name__}: {exc}"
            )
            self._clear_physical_marker_authority(reason)
            self.require_configuration_recovery(reason)
            raise RuntimeError(reason) from exc
        self._physical_streaming = False

    def _post_stop_serial_rx_clearance(self, context: str) -> dict:
        """The Run-end close path's serial RX clearance, between a stop that really
        stopped the stream and the first stopped-state `//`.

        Session 13f: Arm's and the Run start's `s` and `//` went out 1 ms and 9 ms
        apart, while every other stop in the log was 1.0-1.8 s ahead of its next
        command -- the close path's spacing, which comes from this same
        ``drain_cyton_serial_rx_until_cleared`` (empty reads, no command bytes,
        until three in a row come back empty). It also consumes stream residue
        (session 13: >= 1.5 s of it after a stop, until a read takes it) so the
        first `//` reads a clean frame. Evidence only, never a refusal: the `//`
        checks that follow stay the gate, and a zero-byte `//` there is still the
         lock handled by ``recover_radio_link``.
        """

        try:
            clearance = drain_cyton_serial_rx_until_cleared(self.board)
        except Exception as exc:  # noqa: BLE001 -- evidence only; the `//` that follows decides
            clearance = {
                "serial_rx_cleared": False,
                "error": f"{type(exc).__name__}: {exc}",
            }
        if not clearance.get("serial_rx_cleared"):
            logger.warning(
                "%s: serial RX clearance after the stop was not proven (%s); the board-mode "
                "query that follows decides",
                context,
                clearance.get("error")
                or f"{clearance.get('total_drained_bytes')} bytes in {clearance.get('read_count')} reads",
            )
        return clearance

    def _restore_default_with_retries(
        self,
        provenance: str,
        *,
        evidence: dict | None = None,
        allow_recovery_cleanup: bool = False,
    ) -> dict:
        """Send ``/0`` up to ``DEFAULT_RESTORE_MAX_ATTEMPTS`` times, requiring a
        framed acknowledgement after each; raise RuntimeError when all fail
        (the caller then fails closed / requires configuration recovery)."""

        errors: list[str] = []
        sends = 0
        refusals = 0

        def _record(exhausted: bool = False, message: str | None = None) -> None:
            if evidence is None:
                return
            evidence["restore_attempts"] = int(evidence.get("restore_attempts", 0)) + sends
            evidence["restore_guard_refusals"] = int(evidence.get("restore_guard_refusals", 0)) + refusals
            if exhausted:
                evidence["restore_attempts_exhausted"] = True
                evidence["restore_error"] = message

        for attempt in range(1, DEFAULT_RESTORE_MAX_ATTEMPTS + 1):
            try:
                sends += 1
                restore = self.send_stopped_cyton_command(
                    "/0", response_kind="default_set",
                    provenance=f"{provenance}_attempt_{attempt}",
                    allow_recovery_cleanup=allow_recovery_cleanup,
                )
                if response_is_framed(restore):
                    _record()
                    return restore
                errors.append(f"attempt {attempt}: acknowledgement missing or invalid")
            except StoppedCommandRefusedError as exc:
                sends -= 1  # refused by a guard: nothing reached the board
                refusals += 1
                errors.append(f"attempt {attempt}: refused: {exc}")
            except Exception as exc:  # noqa: BLE001 -- retried, then reported
                errors.append(f"attempt {attempt}: {type(exc).__name__}: {exc}")
            if attempt < DEFAULT_RESTORE_MAX_ATTEMPTS:
                time.sleep(DEFAULT_RESTORE_RETRY_DELAY_S)
        message = (
            f"Cyton /0 restoration not acknowledged after {DEFAULT_RESTORE_MAX_ATTEMPTS} attempts "
            f"({'; '.join(errors)})"
        )
        _record(exhausted=True, message=message)
        raise RuntimeError(message)

    def prepare_run_start(
        self,
        command: str,
        *,
        purpose: Any,
        start_context: dict | None = None,
        shared_scan: bool = False,
        stopped_checks: Sequence[Any] | None = None,
        close_delay_s: float = 2.0,
    ) -> dict:
        """The ONE run start on the real board, for every purpose with a
        profile (``eeg.contracts.purpose.PHYSICAL_START_PROFILES``): one stop
        window that ends with an acknowledged SD file, marker mode and the
        stream restarted (run-check redesign B, plan Addendum 6 (2)).

        Runs ``_run_start_window``: ``s`` -> drain / RX clearance -> ``//``
        (default) -> the STOPPED checks and the ENFORCED ``?`` readback ->
        ``/4`` -> ``//`` (marker) -> SD open with an exact unique
        ``OBCI_XX.TXT`` acknowledgement -> ``b``, with the failure restore and
        recovery escalation; closed by ``close_physical_main_recording``.

        ``stopped_checks``: the STOPPED run checks to run inside the window
        (``RunStartController.stopped_window_checks``), each called once with
        a ``StoppedBoardPort``. Whatever is passed, the board makes its own
        ``?`` readback when none of them made one, so the readback is always
        enforced and never sent twice. ``shared_scan``: the run's start contact
        scan is shared with the previous run's end (the conductor skips its own
        start scan); it makes no difference here and is recorded only.

        What differs per purpose -- which identity the start context must
        carry, which predecessor chain authorizes an already-stopped entry,
        which chain marker the record gets -- is read from the purpose's
        profile; nothing here names a purpose. The run lock, stream claim and
        board/impedance locks are held by the caller for the whole call
        (``run_start_off_the_loop``). The public
        ``prepare_physical_main_recording`` / ``prepare_physical_technical_recording``
        names are thin callers bound from the table (see the end of the class),
        so the run manager is unchanged.
        """

        profile = physical_start_profile(purpose)
        if profile is None:
            raise RuntimeError(
                f"Acquisition purpose {purpose!r} has no physical start profile, so it cannot "
                "record on the real board"
            )
        scope = profile.scope_label
        if self.source_mode != "hardware" or self.board is None or self.is_emulator:
            raise RuntimeError("Physical Cyton+Daisy board session is unavailable")
        self.ensure_acquisition_allowed()
        generation = self.connection_generation
        if generation < 1 or not self.connection_identity:
            raise RuntimeError(
                f"Physical {scope} start lacks current connection identity authority"
            )
        card_session_key = (generation, str(self.connection_identity))
        used_filenames = self._physical_sd_filenames_by_card_session.setdefault(
            card_session_key, set()
        )
        authority = self._physical_start_authority(profile, start_context)
        context = authority["context"]
        retained_session = authority["retained_session"]
        qualification = authority["qualification"]
        start_path_classification = authority["start_path_classification"]
        continuation = authority["continuation"]
        later_attempt = authority["later_attempt"]
        main_authority = authority["main_authority"]
        if (
            profile.session_chain_id is not None
            and physical_start_profile_for_session(retained_session) is not profile
        ):
            # Keep the record the unmarked (Main) chain will keep reading while
            # this board holds records of this marked chain.
            self._main_chain_session_before_technical = dict(retained_session)
        command = str(command)
        chain_fields: dict = dict(profile.marker_fields)
        chain_fields[profile.context_field] = context
        chain_fields[profile.identity_field] = context[profile.context_identity_key]
        for field in profile.null_fields:
            chain_fields[field] = None
        chain_fields.update({
            "start_path_classification": start_path_classification,
            "predecessor_qualification": qualification,
            "qualified_predecessor": (
                qualification["predecessor"] if qualification["qualified"] else None
            ),
        })
        if continuation is not None:
            chain_fields["reconnect_continuation"] = continuation
        if later_attempt is not None:
            chain_fields["run1_later_attempt"] = later_attempt
        if main_authority is not None:
            chain_fields["main_start_authority"] = main_authority
        chain_fields.update(self._intervening_foreign_chain_fields(profile))
        evidence = self._new_physical_start_evidence(
            schema_version=profile.session_schema_version,
            command=command,
            generation=generation,
            used_filenames=used_filenames,
            chain_fields=chain_fields,
            shared_scan=shared_scan,
        )
        return self._run_start_window(
            evidence,
            command=command,
            generation=generation,
            used_filenames=used_filenames,
            stream_already_stopped_authorized=(
                start_path_classification == profile.subsequent_classification
            ),
            close_delay_s=close_delay_s,
            profile=profile,
            stopped_checks=stopped_checks,
        )

    def _physical_start_authority(
        self, profile: PhysicalStartProfile, start_context: dict | None
    ) -> dict:
        """The board-group refusals of a physical start that send NOTHING to the
        board, in order: the context normaliser, the device (chain) fence, an
        already-consumed identity, Main's SD-state fence, then the start-path
        authority (qualified predecessor, initial, A2 later attempt, same-connection,
        reconnect continuation). Raises the start's own refusal; otherwise returns
        what the start window needs. Read-only: no command, no record change (shared
        by ``prepare_run_start`` and the read-only ``main_start_preflight``)."""

        context = self._normalize_physical_start_context(profile, start_context)
        # Device fence: the chain separation below must never hide an SD side
        # effect that is still open or was not proved closed.
        self._physical_start_chain_fence(profile)
        retained_session = self._physical_chain_retained_session(profile)
        retained_identity = str(retained_session.get(profile.identity_field) or "")
        if retained_identity == context[profile.context_identity_key]:
            raise RuntimeError(profile.messages["already_consumed"])
        qualification = self._qualify_physical_predecessor(
            profile, retained_session, current_context=context
        )
        if profile.session_chain_id is None:
            # (a) Design Y: Main's SD-state fence, on every Main path.
            fence = self._main_sd_state_fence_reasons()
            if fence:
                raise RuntimeError(
                    self._main_start_refusal_text(profile, qualification, fence)
                )
        continuation: dict | None = None
        later_attempt: dict | None = None
        main_authority: dict | None = None
        if qualification["qualified"]:
            start_path_classification = profile.subsequent_classification
        elif self._physical_initial_authority(profile, context, retained_identity):
            # Any stream stop is confirmed live by the shared lifecycle.
            start_path_classification = profile.initial_classification
        elif (
            later_attempt := self._run1_later_attempt_authority(
                profile, context, (start_context or {}).get("continuation_claim")
            )
        ) is not None:
            # A2: Run 1 attempt 2 or later while no Main attempt has entered
            # RECORDING (no campaign-level cap:, "no new cap").
            if later_attempt["reasons"]:
                reasons = [*qualification["reasons"], *later_attempt["reasons"]]
                text = profile.messages["no_authority"].format(reasons=",".join(reasons))
                raise Run1LaterAttemptRefused(
                    f"{text}. {run1_later_attempt_refusal_text(later_attempt['reasons'])}",
                    run1_later_attempt=later_attempt,
                )
            start_path_classification = profile.later_attempt_classification
        elif (
            main_authority := self._main_same_connection_authority(profile, retained_session)
        ) is not None:
            # (a) Design Y: this connection holds a Main record that is no
            # qualified predecessor (a refused or failed start overwrote it). A running
            # stream plus the device-clean SD predicate; the window's per-run proofs then
            # run as for every start. Classified as a start with no qualified
            # predecessor (as technical validation's running-stream start is).
            if main_authority["reasons"]:
                raise RuntimeError(
                    self._main_start_refusal_text(profile, qualification, main_authority["reasons"])
                )
            start_path_classification = profile.initial_classification
        else:
            continuation = self._reconnect_continuation_authority(
                profile, context, (start_context or {}).get("continuation_claim")
            )
            if continuation is None or continuation["reasons"]:
                reasons = list(qualification["reasons"])
                if continuation is not None:
                    reasons.extend(continuation["reasons"])
                text = profile.messages["no_authority"].format(reasons=",".join(reasons))
                if continuation is not None:
                    # the codes for the evidence, then plain words.
                    text = f"{text}. {continuation_refusal_text(continuation['reasons'])}"
                    # methodology: the evidence travels with the refusal (a
                    # RuntimeError, as before) into the refused Run's card record.
                    raise ReconnectContinuationRefused(
                        text, reconnect_continuation=continuation
                    )
                raise RuntimeError(text)
            start_path_classification = profile.continuation_classification
        return {
            "context": context,
            "retained_session": retained_session,
            "qualification": qualification,
            "start_path_classification": start_path_classification,
            "continuation": continuation,
            "later_attempt": later_attempt,
            "main_authority": main_authority,
        }

    #: plan line 2: the continuation claim's schema (built by
    #: ``AttemptRegistry.main_continuation_claim`` from the registry on disk).
    MAIN_CONTINUATION_CLAIM_SCHEMA = "experiment1_main_continuation_claim.v1"

    def _reconnect_continuation_authority(
        self, profile: PhysicalStartProfile, context: dict, claim: Any
    ) -> dict | None:
        """plan line 2 (prereg v1.0 L730/L734/L1195) authority for a
        formal start on a FRESH connection after a reconnect. ``None`` when the
        purpose has no such path or no claim was supplied (the caller then refuses
        exactly as before); otherwise the evidence, whose ``reasons`` must be empty.

        The old connection's predecessor is gone by construction (the connect
        resets the lifecycle record), so authority comes from fresh proof the board
        makes itself on THIS connection, plus the registry's claim (which replaces
        only the predecessor chain, never a device proof)

        1. this connection holds no Main record and its lifecycle is NO_SESSION;
        2. the stream is running (the window stops and restarts it, confirmed);
        3. no recovery is required and the configuration authority is known;
        4. the connect readback was made on THIS connection and matched
        5. the previous connection's end was recorded at its release in this
           process, as the immediately previous generation, with the release
           proved (a file the card may still hold open does not refuse: the human
           researcher's decision), and the SAME board id, firmware
           and dongle (port and USB serial) as this connection (the
           software cannot prove it is the same Cyton; it proves the same board
           id, firmware and dongle); OR, after a server restart (the first connection
           of this process, so no in-process end exists), the registry's durable
           checkpoint stands in for it (``previous_connection_source:
           "registry_checkpoint"``; the old connection's release is inferred from the
           process having exited, ``release_basis: "inferred_from_process_exit"``);
        5b. on BOTH paths, this connection's board id, established firmware, port and
           (when recorded) dongle USB serial equal the identity RECORDED at the start of
           the last Main attempt the claim names, and that attempt is terminal (the
           restart reconciliation aborted it if it was in flight). Without 5b one extra
           EEG Off / EEG Real after a restart would compare the board only with a
           post-restart connection that never held a Main record;
        6. the registry's claim: a real Main collection that was running, this
           exact attempt (identity and ordinals), the pair rule applied (no
           half-recorded pair). The sitting verdict is NOT part of it.
        The per-Run ``?`` readback in ``_run_start_window`` then proves the
        registers at the start, as for every start."""

        if profile.continuation_classification is None or claim is None:
            return None
        # One reason code per condition; each has a plain operator
        # sentence in ``eeg.contracts.purpose.CONTINUATION_REFUSAL_SENTENCES``.
        reasons: list[str] = []
        session = dict(self.physical_sd_session or {})
        # 1. a fresh connection
        if self._main_chain_holds_formal_record():
            reasons.append("continuation_connection_holds_main_record")
        if is_technical_physical_session(session):
            reasons.append("continuation_connection_holds_technical_record")
        if (
            self._physical_main_session_state is not PhysicalMainSessionState.NO_SESSION
            or session.get("lifecycle_state") != PhysicalMainSessionState.NO_SESSION.value
            or session.get("connection_generation") != self.connection_generation
            or session.get(profile.identity_field)
        ):
            reasons.append("continuation_connection_not_fresh")
        # 2. the stream
        if self._physical_streaming is not True or not self.is_streaming:
            reasons.append("continuation_stream_not_running")
        # 3. recovery and configuration (``ensure_acquisition_allowed`` refuses both
        # earlier; kept here as defense in depth)
        if self.recovery_required:
            reasons.append("continuation_recovery_required")
        if not self.configuration_authority.known:
            reasons.append("continuation_configuration_authority_unknown")
        # 4. the connect readback, made on THIS connection and matched
        check = self.last_d127_register_check
        if not isinstance(check, dict) or check.get("moment") != "connect":
            reasons.append("continuation_connect_readback_absent")
        elif check.get("status") != "matches_expected" or check.get("channels_compared") is not True:
            reasons.append("continuation_connect_readback_not_matched")
        elif not (
            check.get("connection_generation") == self.connection_generation
            and self.connection_identity
            and check.get("connection_identity") == self.connection_identity
        ):
            reasons.append("continuation_connect_readback_from_another_connection")
        # 5. the previous connection: its end recorded at its release in THIS process,
        # or -- after a server restart -- the registry's durable checkpoint
        previous = self._previous_connection_end
        last_attempt = claim.get("last_main_attempt") if isinstance(claim, dict) else None
        previous_source: str | None = None
        release_basis: str | None = None
        if isinstance(previous, dict):
            previous_source = "process"
            release_basis = "release_recorded_in_process"
            if previous.get("connection_generation") != self.connection_generation - 1:
                reasons.append("continuation_previous_connection_not_immediately_previous")
            if not previous.get("connection_identity") or (
                previous.get("connection_identity") == self.connection_identity
            ):
                reasons.append("continuation_previous_connection_same_identity")
            if previous.get("release_proven") is not True:
                reasons.append("continuation_previous_connection_release_not_proven")
            reasons.extend(self._continuation_board_identity_reasons(previous))
        elif self.connection_generation == 1:
            # restart continuation: the FIRST connection of this process has no
            # in-process previous end by construction (the server restarted). The
            # checkpoint is the registry's last Main attempt (no journal). "Release
            # proved" is an INFERENCE here: the old process exited, so its serial
            # session is closed by the host; nothing on the board proves it.
            # Known gap (fail closed, no behaviour here) a process whose first
            # connection was NOT this hardware one has generation > 1 at the first
            # hardware connect and lands in the ``else`` below (``..._end_absent``)
            # unless an in-process end was recorded: the emulator-first case, and the
            # failed-connect case (a first hardware connect that failed after
            # ``connection_generation`` was taken, then EEG Real again).
            previous_source = "registry_checkpoint"
            release_basis = "inferred_from_process_exit"
        else:
            reasons.append("continuation_previous_connection_end_absent")
        # 5b. on BOTH paths: this connection must match the board identity RECORDED for
        # the last Main attempt. The in-process comparison alone (5 above) only compares
        # with the immediately previous connection, which after a restart and one extra
        # EEG Off / EEG Real is a post-restart connection that never held a Main record.
        reasons.extend(self._continuation_recorded_identity_reasons(last_attempt))
        # 6. the registry's claim
        identity = context[profile.context_identity_key]
        if not isinstance(claim, dict):
            reasons.append("continuation_claim_malformed")
            claim = {}
        else:
            if claim.get("schema_version") != self.MAIN_CONTINUATION_CLAIM_SCHEMA:
                reasons.append("continuation_claim_schema_unknown")
            if str(claim.get("scientific_purpose") or "").upper() != profile.purpose.value:
                reasons.append("continuation_claim_purpose_mismatch")
            if str(claim.get("attempt_key") or "") != identity:
                reasons.append("continuation_claim_attempt_key_mismatch")
            if claim.get("run_number") != context.get("run_number"):
                reasons.append("continuation_claim_run_number_mismatch")
            if claim.get("run_attempt_number") != context.get("attempt_number"):
                reasons.append("continuation_claim_attempt_number_mismatch")
            if claim.get("eligible") is not True or claim.get("reasons"):
                reasons.append("continuation_claim_not_eligible")
                # the registry's own reasons (or ``unavailable``), named after it
                # (built at runtime: no literal for the test to see; refuses by default)
                for item in claim.get("reasons") or []:
                    reasons.append(f"continuation_claim_{item}")
            else:
                # an eligible claim must also say so in its content (defense in depth)
                if not isinstance(claim.get("prior_main_attempt_count"), int) or (
                    claim["prior_main_attempt_count"] < 1
                ):
                    reasons.append("continuation_claim_no_running_collection")
                if claim.get("half_recorded_pairs") != []:
                    reasons.append("continuation_claim_half_recorded_pair")
        # one code once (the firmware code can come from both comparisons), in order
        reasons = list(dict.fromkeys(reasons))
        return {
            "classification": profile.continuation_classification,
            "reasons": reasons,
            "claim": dict(claim),
            "connection_generation": self.connection_generation,
            "connection_identity": self.connection_identity,
            "board_identity": self._continuation_board_identity(),
            "connect_readback": dict(check) if isinstance(check, dict) else None,
            "previous_connection_end": dict(previous) if isinstance(previous, dict) else None,
            # restart continuation: where "the previous connection" came
            # ("process": its end recorded at release in this process;
            # "registry_checkpoint": the first connection after a server restart, judged
            # against the registry's last Main attempt), and how its release is known
            # ("inferred_from_process_exit" is an inference, not a proof).
            "previous_connection_source": previous_source,
            "release_basis": release_basis,
            "last_main_attempt": dict(last_attempt) if isinstance(last_attempt, dict) else None,
        }

    #: A2 (listed one by one, no prefix rule) the
    #: continuation's reason codes a later attempt of Run 1 IGNORES, because they judge a
    #: Run that has been recorded or are judged again by the later-attempt rule itself:
    #: condition 1 (a fresh connection; replaced by the same-connection rule), 4 (the
    #: connect readback; judged again, accepting the run-start readback on the same
    #: connection), 5 (the previous connection's end) and 5b (the last attempt that
    #: entered RECORDING; replaced by the Run 1 identity anchor, which also checks this
    #: connection's firmware).
    _RUN1_LATER_ATTEMPT_IGNORED_CONTINUATION_CODES = frozenset({
        "continuation_connection_holds_main_record",
        "continuation_connection_not_fresh",
        "continuation_connect_readback_absent",
        "continuation_connect_readback_not_matched",
        "continuation_connect_readback_from_another_connection",
        "continuation_previous_connection_not_immediately_previous",
        "continuation_previous_connection_same_identity",
        "continuation_previous_connection_release_not_proven",
        "continuation_previous_connection_end_absent",
        "continuation_board_id_differs",
        "continuation_firmware_not_established",
        "continuation_firmware_differs",
        "continuation_dongle_differs",
        "continuation_restart_checkpoint_absent",
        "continuation_restart_last_attempt_not_terminal",
        "continuation_restart_identity_not_recorded",
        "continuation_restart_board_id_differs",
        "continuation_restart_firmware_differs",
        "continuation_restart_dongle_differs",
    })
    #: The continuation's reason codes that APPLY (refuse a later attempt of Run 1 too):
    #: a technical record, the stream, recovery, configuration and the registry claim
    #: (and every ``continuation_claim_<registry reason>`` passed through). A code in
    #: neither set also refuses (fail closed); the test pins that every LITERAL code the
    #: continuation can emit is in exactly one of the two (the ``continuation_claim_{item}``
    #: codes are built at runtime, so the test cannot see them; they refuse by default).
    _RUN1_LATER_ATTEMPT_APPLIED_CONTINUATION_CODES = frozenset({
        "continuation_connection_holds_technical_record",
        "continuation_stream_not_running",
        "continuation_recovery_required",
        "continuation_configuration_authority_unknown",
        "continuation_claim_malformed",
        "continuation_claim_schema_unknown",
        "continuation_claim_purpose_mismatch",
        "continuation_claim_attempt_key_mismatch",
        "continuation_claim_run_number_mismatch",
        "continuation_claim_attempt_number_mismatch",
        "continuation_claim_not_eligible",
        "continuation_claim_no_running_collection",
        "continuation_claim_half_recorded_pair",
    })
    #: The recorded-identity comparison's codes, named for the Run 1 anchor (the
    #: firmware code is split by side in ``_run1_anchor_identity_reasons``).
    _RUN1_ANCHOR_CODES = {
        "continuation_restart_last_attempt_not_terminal": "run1_retry_earlier_attempt_not_finished",
        "continuation_restart_identity_not_recorded": "run1_retry_identity_not_recorded",
        "continuation_restart_board_id_differs": "run1_retry_board_id_differs",
        "continuation_restart_firmware_differs": "run1_retry_firmware_differs",
        "continuation_restart_dongle_differs": "run1_retry_dongle_differs",
    }

    def _run1_later_attempt_authority(
        self, profile: PhysicalStartProfile, context: dict, claim: Any
    ) -> dict | None:
        """A2 (the operator design item (b) "a later attempt for
        Run 1, with the existing at most 3 pre-check tries, no new cap";, his
        words: "existing 3 tries within a start; no new cap") authority for Run 1
        attempt ``n`` (2 <= n) after earlier Run 1 attempts were refused or aborted
        before any Main attempt entered RECORDING. There is NO campaign-level cap on the
        attempt number or on the attempts that reached the board: the existing pre-check
        budget (``eeg.pair_state_machine``, reset per pair Continue / Restart) limits the
        tries within a start; the attempt number increments for every attempt, refused
        ones included, as a record, not a limit.

        ``None`` (the caller goes on to the continuation exactly as before) unless: the
        purpose has this path, this is Run 1 with attempt number >= 2, a registry claim
        was supplied, and the claim counts NO earlier Main attempt that entered RECORDING
        (an int 0). Once any attempt has entered RECORDING the subsequent and
        continuation paths decide, unchanged; Runs 2+ never reach this. Otherwise the
        evidence, whose ``reasons`` must be empty:

        1. the start is not a pair recollection;
        2. the registry names at least one earlier Run 1 attempt and every one is
           terminal (none entered RECORDING: the claim's count is 0);
        3. the continuation's own proofs on THIS connection and the registry claim
           (``_reconnect_continuation_authority``), minus the conditions that judge a
           recorded Run (``_RUN1_LATER_ATTEMPT_IGNORED_CONTINUATION_CODES``) stream running, no
           recovery, configuration known, no technical record, the claim for this exact
           attempt and eligible; and (3b) the readback made on THIS connection and
           matched -- at connect, or by an earlier Run 1 attempt's own run-start ``?``
           readback on this same connection;
        4. this connection holds no Main record other than an earlier Run 1 attempt's,
           and its lifecycle is closed (NO_SESSION or RESTORED_CLOSED) the same
           connection after a refused attempt, or a fresh one after EEG Off / EEG Real, a
           reconnect or a server restart;
        5. this connection's board id, established firmware, port and (when recorded)
           dongle USB serial equal the identity recorded for the EARLIEST Run 1 attempt
           the board opened its start window for (``run1_identity_anchor``), compared
           exactly as the restart checkpoint is. An attempt refused before any board
           command is never the anchor, although its identity was recorded. With no such attempt there is nothing to compare; this connection's
           firmware must still be established and it must hold no Main record. The
           anchor never moves to a later, refused attempt. A port-only difference (same dongle USB serial) is still refused
           named ``run1_retry_port_differs``; an anchor whose firmware was not read is
           ``run1_retry_anchor_firmware_not_established`` (a power cycle cannot help).
        The window's own fences and the per-Run ``?`` readback then run as for every
        start. Nothing is sent to the board by this check."""

        if profile.later_attempt_classification is None:
            return None
        if not isinstance(claim, dict):
            return None
        if context.get("run_number") != 1 or int(context.get("attempt_number") or 0) < 2:
            return None
        recorded_count = claim.get("entered_recording_count")
        if type(recorded_count) is not int or recorded_count != 0:
            return None
        reasons: list[str] = []
        earlier = [item for item in claim.get("run1_earlier_attempts") or [] if isinstance(item, dict)]
        # 1. not a pair recollection
        if context.get("recollection"):
            reasons.append("run1_retry_recollection")
        # 2. the earlier Run 1 attempts, all terminal
        if not earlier:
            reasons.append("run1_retry_no_earlier_attempt")
        elif any(item.get("terminal") is not True or item.get("recording_started") for item in earlier):
            reasons.append("run1_retry_earlier_attempt_not_finished")
        # 3. the continuation's own proofs on this connection and the claim (every code
        # not listed as ignored refuses, a new one included)
        proofs = self._reconnect_continuation_authority(profile, context, claim) or {}
        for code in proofs.get("reasons") or []:
            if code not in self._RUN1_LATER_ATTEMPT_IGNORED_CONTINUATION_CODES:
                reasons.append(code)
        # 3b. the registers read back on THIS connection and matched: at connect (as the
        # continuation requires), or -- on the same connection after a refused attempt --
        # by that attempt's own run-start ``?`` readback, the same comparison made
        # later (a mismatch or an unreadable reply has already required recovery). The
        # start window then reads the registers back again before ``/4``.
        check = self.last_d127_register_check
        if not isinstance(check, dict) or check.get("moment") not in {"connect", "run_start"}:
            reasons.append("continuation_connect_readback_absent")
        elif check.get("status") != "matches_expected" or check.get("channels_compared") is not True:
            reasons.append("continuation_connect_readback_not_matched")
        elif not (
            check.get("connection_generation") == self.connection_generation
            and self.connection_identity
            and check.get("connection_identity") == self.connection_identity
        ):
            reasons.append("continuation_connect_readback_from_another_connection")
        # 4. this connection's own record: none, or an earlier Run 1 attempt's, closed
        holds_record = self._main_chain_holds_formal_record()
        retained = self._main_chain_retained_session()
        retained_identity = str(retained.get(profile.identity_field) or "") if holds_record else ""
        earlier_keys = {str(item.get("attempt_key") or "") for item in earlier} - {""}
        if holds_record and retained_identity not in earlier_keys:
            reasons.append("run1_retry_connection_holds_another_record")
        closed = {
            PhysicalMainSessionState.NO_SESSION,
            PhysicalMainSessionState.RESTORED_CLOSED,
        }
        if self._physical_main_session_state not in closed or retained.get("lifecycle_state") not in {
            state.value for state in closed
        }:
            reasons.append("run1_retry_connection_record_not_closed")
        # 5. the identity recorded for the earliest Run 1 attempt the board opened its
        # start window for
        anchor = claim.get("run1_identity_anchor")
        if isinstance(anchor, dict):
            if anchor.get("identity_read_error"):
                reasons.append("run1_retry_identity_unreadable")
            else:
                reasons.extend(self._run1_anchor_identity_reasons(anchor))
        else:
            if anchor is not None:
                reasons.append("run1_retry_identity_unreadable")
            elif holds_record:
                reasons.append("run1_retry_identity_not_recorded")
            if self._continuation_board_identity()["firmware_status"] != "established":
                reasons.append("continuation_firmware_not_established")
        reasons = list(dict.fromkeys(reasons))
        return {
            "classification": profile.later_attempt_classification,
            "reasons": reasons,
            "claim": dict(claim),
            "connection_generation": self.connection_generation,
            "connection_identity": self.connection_identity,
            "board_identity": self._continuation_board_identity(),
            "identity_anchor": dict(anchor) if isinstance(anchor, dict) else None,
            "retained_attempt_identity": retained_identity or None,
            "connect_readback": dict(check) if isinstance(check, dict) else None,
            # for the record only (not a condition here): how the previous connection
            # ended in this process, if it did
            "previous_connection_end": proofs.get("previous_connection_end"),
        }

    def _run1_anchor_identity_reasons(self, anchor: dict) -> list[str]:
        """A2: this connection compared with the Run 1 identity anchor, exactly as
        the restart checkpoint is compared (``_continuation_recorded_identity_reasons``),
        with the codes named for Run 1:

        * the firmware code is split by side: ``run1_retry_anchor_firmware_not_established``
          when the firmware was not read when Run 1 first reached the board (a saved
          record: a power cycle cannot help); ``continuation_firmware_not_established``
          when it was not read on THIS connection (a power cycle can help);
        * a dongle difference where the recorded dongle USB serial EQUALS this one and
          only the serial port differs is ``run1_retry_port_differs`` (still refused: the
          port is part of the recorded identity; a replug can renumber it)."""

        current = self._continuation_board_identity()
        reasons: list[str] = []
        for code in self._continuation_recorded_identity_reasons(anchor):
            if code == "continuation_firmware_not_established":
                if (
                    anchor.get("firmware_query_status") != "established"
                    or not anchor.get("firmware_version")
                ):
                    reasons.append("run1_retry_anchor_firmware_not_established")
                if current["firmware_status"] != "established" or not current["firmware_identity"]:
                    reasons.append("continuation_firmware_not_established")
            elif code == "continuation_restart_dongle_differs" and (
                anchor.get("dongle_usb_serial")
                and anchor.get("dongle_usb_serial") == current["dongle_usb_serial"]
                and current["serial_port"]
                and anchor.get("serial_port") != current["serial_port"]
            ):
                reasons.append("run1_retry_port_differs")
            else:
                reasons.append(self._RUN1_ANCHOR_CODES.get(code, code))
        return reasons

    def _continuation_board_identity(self) -> dict:
        """what the software can say about the board behind THIS
        connection: the configured BrainFlow board id, the firmware identity read at
        connect, the serial port and the dongle's USB serial number (as the host
        reports it). The software cannot prove it is the same Cyton; it proves the
        same board id, firmware and dongle."""

        firmware = dict(getattr(self, "firmware_identity", None) or {})
        return {
            "board_id": int(getattr(self, "board_id", BOARD_ID)),
            "firmware_identity": firmware.get("identity"),
            "firmware_status": firmware.get("status"),
            "serial_port": getattr(self, "serial_port", None),
            "dongle_usb_serial": getattr(self, "dongle_usb_serial", None),
        }

    def _continuation_board_identity_reasons(self, previous: dict) -> list[str]:
        """the previous connection's recorded board identity must be
        EQUAL to this connection's. The connection uuid is fresh per connection, so it
        says nothing about the hardware; these fields are what is checked instead. A
        firmware identity that was not established on either connection refuses
        (fail closed) equal unknowns prove nothing."""

        current = self._continuation_board_identity()
        reasons: list[str] = []
        if previous.get("board_id") != current["board_id"]:
            reasons.append("continuation_board_id_differs")
        if (
            previous.get("firmware_status") != "established"
            or current["firmware_status"] != "established"
        ):
            reasons.append("continuation_firmware_not_established")
        elif previous.get("firmware_identity") != current["firmware_identity"]:
            reasons.append("continuation_firmware_differs")
        if (
            previous.get("serial_port") != current["serial_port"]
            or previous.get("dongle_usb_serial") != current["dongle_usb_serial"]
        ):
            reasons.append("continuation_dongle_differs")
        return reasons

    def _continuation_recorded_identity_reasons(self, last_attempt: Any) -> list[str]:
        """restart continuation: THIS connection's board identity must EQUAL the
        identity RECORDED (``run_manifest.json`` ``devices.eeg``, written at the Run
        start) for the last Main attempt the registry names -- on the in-process path
        and after a server restart alike. The software cannot prove it is the same
        Cyton; it proves the same board id, firmware and dongle/port.

        Fail closed: no checkpoint, a last attempt still in flight (the reconciliation
        has not aborted it), no recorded identity, or firmware not established on
        either side each refuse. The dongle's USB serial is compared only when it was
        recorded (an attempt recorded before it was written has the port only).

        Rule for an attempt with NO recorded identity: refused on BOTH paths
        (``continuation_restart_identity_not_recorded``). Production always records the
        identity at each Main Run start (``ProtocolRunManager.start``), so this refuses
        only a record that lacks it; the in-process real-path tests record it the same
        way at each earlier Run start."""

        if not isinstance(last_attempt, dict):
            return ["continuation_restart_checkpoint_absent"]
        reasons: list[str] = []
        if last_attempt.get("terminal") is not True:
            reasons.append("continuation_restart_last_attempt_not_terminal")
        if last_attempt.get("identity_recorded") is not True:
            reasons.append("continuation_restart_identity_not_recorded")
            return reasons
        current = self._continuation_board_identity()
        try:
            recorded_board_id = int(last_attempt.get("board_id"))
        except (TypeError, ValueError):
            recorded_board_id = None
        if recorded_board_id != current["board_id"]:
            reasons.append("continuation_restart_board_id_differs")
        if (
            last_attempt.get("firmware_query_status") != "established"
            or current["firmware_status"] != "established"
            or not last_attempt.get("firmware_version")
            or not current["firmware_identity"]
        ):
            reasons.append("continuation_firmware_not_established")
        elif last_attempt.get("firmware_version") != current["firmware_identity"]:
            reasons.append("continuation_restart_firmware_differs")
        if not current["serial_port"] or last_attempt.get("serial_port") != current["serial_port"]:
            reasons.append("continuation_restart_dongle_differs")
        elif "dongle_usb_serial" in last_attempt and (
            last_attempt.get("dongle_usb_serial") != current["dongle_usb_serial"]
        ):
            reasons.append("continuation_restart_dongle_differs")
        return reasons

    def _physical_initial_authority(
        self, profile: PhysicalStartProfile, context: dict, retained_identity: str
    ) -> bool:
        """Whether a start with no qualified predecessor still has authority.
        Main: only the unique first Run/attempt, never a retry or recollection, with
        no formal record already retained -- since (a) Design Y this decides only
        a connection that holds no Main record (where it sends every later start to
        the A2 / continuation identity proofs); a connection that holds one is
        ``_main_same_connection_authority``'s. Otherwise a running stream the
        lifecycle will stop."""

        if profile.initial_authority == INITIAL_AUTHORITY_FIRST_FORMAL_ATTEMPT:
            return (
                context["run_number"] == 1
                and context["attempt_number"] == 1
                and context["initial_attempt"] is True
                and context["retry"] is False
                and context["recollection"] is False
                and not retained_identity
            )
        return bool(self._physical_streaming)

    # ---- cross-chain fences (named in the structural validator)

    def _physical_chain_retained_session(self, profile: PhysicalStartProfile) -> dict:
        """The retained lifecycle record this purpose's predecessor chain reads:
        the unmarked (Main) chain never reads a marked chain's record
        (``_main_chain_retained_session``); a marked chain reads the current one."""

        if profile.session_chain_id is None:
            return self._main_chain_retained_session()
        return dict(self.physical_sd_session)

    def _physical_start_chain_fence(self, profile: PhysicalStartProfile) -> None:
        """Device fence for a start of this purpose, before any command is sent."""

        if profile.session_chain_id is None:
            technical_block = self._technical_session_blocks_main_reason()
            if technical_block is not None:
                raise RuntimeError(technical_block)
            return
        # One board has one SD card: any SD side effect still owned by it blocks
        # the start whatever its purpose (Main: ``_main_sd_state_fence_reasons``).
        if not self._physical_sd_session_closed():
            raise RuntimeError(
                "A physical SD session on this board connection is still open or was not proved "
                f"closed (state: {self._physical_main_session_state.value}); a "
                f"{profile.scope_label} Run cannot start until it is closed, or the board is "
                "reconnected."
            )
        # marked-chain work never follows Main on one
        # connection (Main's chain is never read for, or extended by, it).
        if self._main_chain_holds_formal_record():
            raise RuntimeError(
                "A Main Run has already started on this board connection; a "
                f"{profile.scope_label} Run cannot start on it. Reconnect the board first. "
                "Nothing was sent to the board."
            )

    def _intervening_foreign_chain_fields(self, profile: PhysicalStartProfile) -> dict:
        """Main's evidence names a technical lifecycle its chain
        skipped (fields only, never classification). Empty for any other case."""

        current_session = self.physical_sd_session
        if profile.session_chain_id is not None or not is_technical_physical_session(
            current_session
        ):
            return {}
        return {
            "intervening_technical_lifecycle": {
                "technical_session_identity": current_session.get("technical_session_identity"),
                **self._physical_predecessor_evidence_snapshot(
                    current_session,
                    self._physical_predecessor_evidence_reasons(current_session),
                ),
            }
        }

    def _new_physical_start_evidence(
        self,
        *,
        schema_version: str,
        command: str,
        generation: int,
        used_filenames: set[str],
        chain_fields: dict,
        shared_scan: bool = False,
    ) -> dict:
        """One physical start's initial evidence record (shared by both paths)."""

        return {
            "schema_version": schema_version,
            "command": command,
            "response": None,
            "expected_filename": None,
            "connection_generation": generation,
            "connection_identity": self.connection_identity,
            "sd_card_session_identity": {
                "connection_generation": generation,
                "connection_identity": self.connection_identity,
            },
            "used_filenames_before_open": sorted(used_filenames),
            "acknowledged_filename_unique": None,
            **chain_fields,
            "marker_mode_command": "/4",
            "marker_mode_command_invoked": False,
            "marker_mode_response": None,
            "marker_mode_transport_evidence": None,
            "open_state": "not_open",
            "lifecycle_state": PhysicalMainSessionState.NO_SESSION.value,
            "sd_open_command_invoked": False,
            "stream_stop_confirmed": False,
            "stream_entered_already_stopped": False,
            "start_host_board_buffer_drained": False,
            "stream_restart_confirmed": False,
            "shared_start_scan": bool(shared_scan),
            "pre_marker_mode_default_proven": False,
            "stopped_window_checks": [],
        }

    def _run_start_window(
        self,
        evidence: dict,
        *,
        command: str,
        generation: int,
        used_filenames: set[str],
        stream_already_stopped_authorized: bool,
        close_delay_s: float,
        profile: PhysicalStartProfile,
        stopped_checks: Sequence[Any] | None,
    ) -> dict:
        """The ONE run-start stop window and its failure restore, shared by the
        Main and technical-validation paths (run-check redesign B, plan
        Addendum 6 (2)). Exactly: stream stop (or a predecessor-authorized
        stopped entry) -> host drain / serial RX clearance -> ``//`` must read
        default -> the STOPPED checks and the ENFORCED ``?`` readback (default
        mode, before ``/4``) -> ``/4`` with ``//`` proof -> SD open with an
        exact unique filename acknowledgement -> ``b``. Every device-safety
        fence lives here, once: generation/identity re-checks, filename
        uniqueness, the one-shot close, the ``/0`` restore and recovery
        escalation.

        End-states (each tested, ``tests/test_run_start_board_sequence_characterization.py``)

        * (a) success: SD open, marker mode, streaming;
        * (b) failure before the stop is confirmed: recovery required, stream
          state unknown;
        * (c) a ``?`` readback that does not match or cannot be read (or a
          STOPPED check that refuses after raising) recovery required
          default mode, stream stopped, no SD file, no RUN_START;
        * (d) failure after ``/4`` before SD open: ``/0`` confirmed, then the
          stream is restored; otherwise recovery required, stopped;
        * (e) failure after SD open: ``j`` close confirmed, ``/0``, then the
          stream is restored (never a second ``b`` after a ``b`` that raised);
          otherwise recovery required, stopped.

        A failure after the stop and before ``/4`` restores the stream only
        when the ``//`` pre-query proved default mode, the connection is
        unchanged and nothing raised inside a check -- or when
        the pre-query read another mode and an acknowledged ``/0`` plus one
        bounded ``//`` then proved default; otherwise recovery is required. No end-state is "stopped, no recovery flag": the last step of
        the failure path requires recovery if the stream is still stopped.
        The stream-loss watchdog suspension and the window's port are cleared
        in ``finally``.
        """

        stream_stop_confirmed = False
        window_state = {"default_mode_proven": False, "board_state_unknown": False, "pre_query": None}
        restart_attempted = False
        port = StoppedWindowBoard(self)
        # fix: this routine stops the
        # physical stream, opens the SD file, and restarts the stream while
        # is_streaming stays True -- suspend the watchdog for the whole
        # attempt, success or failure, matching recover_normal_configuration
        #  and _safely_close_physical_sd_while_stopped (above).
        self._stream_loss_watchdog_suspended = True
        self._run_start_window_open = True
        self._run_start_window_readback_done = False
        self._run_start_window_readback_result = None

        def _stopped_window(pre_query: dict) -> None:
            # Called by establish_stopped_marker_mode once the `//` pre-query
            # has proved default mode, before `/4` is sent.
            window_state["default_mode_proven"] = True
            window_state["pre_query"] = pre_query
            evidence["pre_marker_mode_default_proven"] = True
            self._run_stopped_window_checks(
                evidence, port, stopped_checks, window_state, purpose=profile.purpose
            )
            # the run start re-checks its stream claim just before `/4`
            # (the first mode-changing write); a claim lost to the hold bound refuses
            # with nothing further sent.
            try:
                self._refuse_if_run_start_claim_lost(purpose=profile.purpose)
            except RunStartRefused:
                window_state["board_state_unknown"] = True
                raise

        try:
            if self._physical_streaming:
                self._stop_physical_stream_for_lifecycle(f"{profile.title} preparation")
                stream_stop_confirmed = True
                evidence["stream_stop_confirmed"] = True
            elif stream_already_stopped_authorized:
                stream_stop_confirmed = True
                evidence["stream_stop_confirmed"] = True
                evidence["stream_entered_already_stopped"] = True
            else:
                raise RuntimeError(
                    f"Initial {profile.lower} stopped state is unknown before preparation"
                )
            self.board.get_board_data()
            evidence["start_host_board_buffer_drained"] = True
            if not evidence["stream_entered_already_stopped"]:
                evidence["post_stop_serial_rx_clearance"] = self._post_stop_serial_rx_clearance(
                    f"{profile.title} preparation"
                )
            if self.connection_generation != generation:
                raise RuntimeError("Physical connection generation changed before marker-mode establishment")
            if self.connection_identity != evidence["connection_identity"]:
                raise RuntimeError("Physical connection identity changed before marker-mode establishment")
            try:
                marker_transport = self.establish_stopped_marker_mode(
                    provenance=f"{profile.provenance}_marker_mode_start",
                    after_default_proven=_stopped_window,
                )
            except CytonStoppedCommandError as marker_exc:
                marker_transport = marker_exc.evidence
                evidence["marker_mode_transport_evidence"] = marker_transport
                pre_set = marker_transport.get("pre_set_mode_query")
                if isinstance(pre_set, dict):
                    evidence["pre_marker_mode_query"] = pre_set.get("board_mode")
                evidence["marker_mode_command_invoked"] = bool(
                    marker_transport.get("marker_set_invoked")
                )
                evidence["command_response_failure_classification"] = marker_exc.classification
                raise
            evidence["marker_mode_transport_evidence"] = marker_transport
            evidence["marker_mode_command_invoked"] = True
            marker_set = marker_transport["marker_set_response"]
            evidence["marker_mode_response"] = marker_set.get("parsed_ascii_frame")
            evidence["marker_mode_set_acknowledgement_observed"] = marker_transport[
                "set_acknowledgement_observed"
            ]
            evidence["marker_mode_transport_contamination"] = marker_transport[
                "transport_contamination_observed"
            ]
            evidence["marker_mode_post_query_response"] = marker_transport[
                "post_set_mode_query"
            ]["response"].get("parsed_ascii_frame")
            evidence["pre_marker_mode_query"] = marker_transport[
                "pre_set_mode_query"
            ].get("board_mode")
            evidence["post_marker_mode_query"] = marker_transport[
                "post_set_mode_query"
            ].get("board_mode")
            self._semantic_marker_mode_generation = generation
            self.semantic_marker_transport_status = "physical_raw_aux_active"
            self._set_physical_main_session_state(
                PhysicalMainSessionState.MARKER_MODE_ESTABLISHED_SD_OPEN_NOT_ATTEMPTED,
                evidence,
            )
            if self.connection_generation != generation:
                raise RuntimeError("Physical connection generation changed before SD open")
            if self.connection_identity != evidence["connection_identity"]:
                raise RuntimeError("Physical connection identity changed before SD open")
            # Invocation itself is the side-effect boundary. A host exception or
            # malformed reply cannot prove that firmware did not open a file.
            evidence["sd_open_command_invoked"] = True
            evidence["open_state"] = "open_invoked_outcome_uncertain"
            self._set_physical_main_session_state(
                PhysicalMainSessionState.SD_OPEN_INVOKED_OUTCOME_UNCERTAIN,
                evidence,
            )
            sd_response_evidence = self.send_stopped_cyton_command(
                command,
                response_kind="sd_open",
                provenance=f"{profile.provenance}_sd_start",
                ack_deadline_s=SD_FILENAME_ACK_DEADLINE_S,
            )
            evidence["sd_open_response_evidence"] = sd_response_evidence
            evidence["response"] = sd_response_evidence.get("parsed_ascii_frame")
            if (
                sd_response_evidence.get("sd_open_result")
                == "not_opened_fat_partition_unavailable"
            ):
                raise RuntimeError(
                    "Cyton refused to open an SD file because no usable FAT card was available"
                )
            if not response_is_framed(sd_response_evidence):
                if int(sd_response_evidence.get("response_length") or 0) == 0:
                    raise RuntimeError(
                        "Cyton SD filename acknowledgement was missing; no filename was returned"
                    )
                raise RuntimeError(
                    "Cyton SD filename acknowledgement was malformed; expected exactly one "
                    "'Corresponding SD file OBCI_XX.TXT' reply"
                )
            if (
                sd_response_evidence.get("sd_open_result") != "opened"
                or not sd_response_evidence.get("obci_filename")
            ):
                raise RuntimeError(
                    "Cyton SD filename acknowledgement was malformed; expected exactly one "
                    "'Corresponding SD file OBCI_XX.TXT' reply"
                )
            acknowledged_filename = str(sd_response_evidence["obci_filename"])
            evidence["acknowledged_filename"] = acknowledged_filename
            if acknowledged_filename in used_filenames:
                evidence["acknowledged_filename_unique"] = False
                raise RuntimeError(
                    "Cyton acknowledged SD filename "
                    f"{acknowledged_filename}, but that filename was already used in "
                    "this board/card session"
                )
            evidence["acknowledged_filename_unique"] = True
            used_filenames.add(acknowledged_filename)
            evidence["used_filenames_after_open"] = sorted(used_filenames)
            evidence["expected_filename"] = acknowledged_filename
            evidence["open_state"] = "acknowledged_open"
            self._set_physical_main_session_state(
                PhysicalMainSessionState.SD_OPEN_CONFIRMED,
                evidence,
            )
            if self.connection_generation != generation:
                raise RuntimeError("Physical connection generation changed before stream restart")
            if self.connection_identity != evidence["connection_identity"]:
                raise RuntimeError("Physical connection identity changed before stream restart")
            restart_attempted = True
            try:
                self.board.start_stream(45000)
            except Exception as exc:
                raise RuntimeError(f"Physical stream restart failed: {exc}") from exc
            self._physical_streaming = True
            evidence["stream_restart_confirmed"] = True
            self.physical_sd_session = dict(evidence)
            return dict(evidence)
        except Exception as exc:
            if (
                window_state.get("pre_query") is not None
                and evidence.get("marker_mode_transport_evidence") is None
            ):
                # a refusal inside the stopped window (a check, the
                # readback, a lost claim) raised before establish_stopped_marker_mode
                # returned its transport evidence; keep the `//` pre-query's.
                evidence["pre_marker_mode_query"] = window_state["pre_query"].get("board_mode")
                evidence["pre_marker_mode_query_evidence"] = window_state["pre_query"]
            if not stream_stop_confirmed:
                # (b) unchanged: the stream state is unknown.
                reason = (
                    self.recovery_reason
                    if self.recovery_required
                    else (
                        f"{profile.title} preparation did not confirm stream cessation: "
                        f"{type(exc).__name__}: {exc}"
                    )
                )
                self._clear_physical_marker_authority(reason)
                if not self.recovery_required:
                    self.require_configuration_recovery(reason)
                evidence["open_state"] = "stop_unconfirmed"
                evidence["failure"] = f"{type(exc).__name__}: {exc}"
                evidence["cleanup_errors"] = ["stream_stop_unconfirmed"]
                self._set_physical_main_session_state(
                    PhysicalMainSessionState.UNKNOWN_RECOVERY_REQUIRED,
                    evidence,
                )
                raise RuntimeError(str(exc)) from exc

            connection_unchanged = (
                self.connection_generation == generation
                and self.connection_identity == evidence["connection_identity"]
            )
            cleanup_errors: list[str] = []
            if self.physical_main_session_requires_cleanup():
                # (e) after SD open: `j` close confirmed, `/0`, then the stream
                # restored -- never a second `b` after a `b` that raised, and
                # never on a changed connection or under recovery.
                # End-states (phase 3, docs/coordination/B_RUN_START_END_STATES_2026-11-16.md rows 11-12):
                # - `b` already raised: file closed and default mode once `j`/`/0` confirm, so the
                #   configuration is known; only the stream state is uncertain -> recovery (CANDIDATE).
                # - connection changed: the attached board is not the one that opened the file, so
                #   restarting is not this start's to do -> recovery.
                restore_stream = (
                    not restart_attempted and connection_unchanged and not self.recovery_required
                )
                evidence["failure_stream_restore_attempted"] = restore_stream
                try:
                    closed = self._safely_close_physical_sd_while_stopped(
                        evidence,
                        close_delay_s=close_delay_s,
                        restore_stream=restore_stream,
                        context=f"{profile.provenance}_start_failure",
                    )
                    evidence.update(closed)
                except Exception as close_exc:
                    cleanup_errors.append(
                        f"sd_close:{type(close_exc).__name__}:{close_exc}"
                    )
                    evidence.update(self.physical_sd_session)
            elif evidence.get("marker_mode_command_invoked"):
                # (d) marker-mode invocation may itself have taken effect, but no
                # SD open was invoked. Restore `/0` directly and fail closed if
                # that restoration cannot be proved; then restore the stream.
                try:
                    restore_evidence = self.send_stopped_cyton_command(
                        "/0",
                        response_kind="default_set",
                        provenance=f"{profile.provenance}_sd_start_failure_restore",
                    )
                    evidence["failure_restore_response_evidence"] = restore_evidence
                    evidence["failure_restore_response"] = restore_evidence.get(
                        "parsed_ascii_frame"
                    )
                    if not response_is_framed(restore_evidence):
                        raise RuntimeError("Cyton /0 restoration acknowledgement is missing or invalid")
                    evidence["open_state"] = "start_failed_closed"
                    self._clear_physical_marker_authority(
                        f"{profile.lower} start failed before SD open"
                    )
                    self._set_physical_main_session_state(
                        PhysicalMainSessionState.RESTORED_CLOSED,
                        evidence,
                    )
                except Exception as restore_exc:
                    cleanup_errors.append(f"/0:{type(restore_exc).__name__}:{restore_exc}")
                    evidence["failure"] = f"{type(restore_exc).__name__}: {restore_exc}"
                    self._mark_physical_main_unknown(
                        evidence,
                        f"{profile.title} marker-mode startup cleanup could not confirm "
                        "`/0` restoration",
                    )
                else:
                    # (d) `/0` confirmed (default mode known). Recovery if the connection changed (not
                    # this start's board to restart) or the restore `b` raised (configuration known,
                    # only the stream state uncertain: CANDIDATE) -- docs/coordination/B_RUN_START_END_STATES_2026-11-16.md rows 9-10.
                    self._restore_stream_after_failed_start(
                        evidence, allowed=connection_unchanged
                    )
            else:
                # Before `/4`: no mode change and no SD side effect was invoked.
                evidence["open_state"] = "start_failed_closed"
                self._clear_physical_marker_authority(
                    f"{profile.lower} start failed before marker-mode command"
                )
                self._set_physical_main_session_state(
                    PhysicalMainSessionState.RESTORED_CLOSED,
                    evidence,
                )
                # (c) a refused or unreadable readback, or a check that raised,
                # keeps the stream stopped under recovery; a failure before the
                # pre-query proved default mode does too.
                # End-states (phase 3, docs/coordination/B_RUN_START_END_STATES_2026-11-16.md rows 1-8), why no stream restore:
                # - drain failure: `//` never ran, mode unproven, host read path just failed.
                # - connection changed: the attached board was never proved by this start.
                # - `//` no complete frame: mode unknown.
                # - `//` read a mode other than default: an acknowledged `/0`
                #   (at most DEFAULT_RESTORE_MAX_ATTEMPTS) and one bounded `//` (no
                #   recovery) that reads default restore the stream with no recovery flag; an
                #   unacknowledged `/0`, a verify that fails or reads non-default, or a restore
                #   `b` that raises -> recovery. The failure text is unchanged either way.
                # - `?` mismatch / unreadable: registers known wrong / unknown (recovery set).
                # - a check raised or said board_state_unknown: what it put on the wire is unknown.
                # - restore `b` raised in the allowed case: configuration known, only the stream
                #   state uncertain (CANDIDATE: stream restored, retryable).
                restore_allowed = (
                    connection_unchanged
                    and window_state["default_mode_proven"]
                    and not window_state["board_state_unknown"]
                )
                if (
                    not restore_allowed
                    and connection_unchanged
                    and not window_state["board_state_unknown"]
                    and evidence.get("command_response_failure_classification")
                    == "PRE_MARKER_MODE_NOT_DEFAULT"
                ):
                    restore_allowed = self._restore_default_after_wrong_pre_query_mode(
                        evidence, profile
                    )
                self._restore_stream_after_failed_start(evidence, allowed=restore_allowed)

            evidence["failure"] = f"{type(exc).__name__}: {exc}"
            evidence["cleanup_errors"] = cleanup_errors
            if cleanup_errors and not self.recovery_required:
                self.require_configuration_recovery(
                    f"{profile.title} start cleanup could not prove a safe board/SD state"
                )
            if not self._physical_streaming and not self.recovery_required:
                # No end-state is "stopped, no recovery flag".
                self.require_configuration_recovery(
                    f"{profile.title} start failed and the stream was left stopped: "
                    f"{type(exc).__name__}: {exc}"
                )
            evidence["stream_state_after_failure"] = (
                "streaming" if self._physical_streaming else "stopped"
            )
            evidence["recovery_required_after_failure"] = bool(self.recovery_required)
            self.physical_sd_session = dict(evidence)
            raise RuntimeError(str(exc)) from exc
        finally:
            port.close()
            self._run_start_window_open = False
            self._stream_loss_watchdog_suspended = False
            self._stream_loss_last_successful_sample_monotonic = time.monotonic()

    def _run_stopped_window_checks(
        self,
        evidence: dict,
        port: StoppedWindowBoard,
        stopped_checks: Sequence[Any] | None,
        window_state: dict,
        *,
        purpose: Any = None,
    ) -> None:
        """Inside the stop window, after the `//` pre-query proved default mode
        and before `/4`: run the STOPPED checks in order, then the board's own
        ENFORCED ``?`` readback if none of them made one. A refusal raises
        :class:`RunStartRefused`; nothing after it is sent. A check that raises
        fails closed (``could_not_run_message``) with the board state unknown."""

        # fix (third) the readback refusal names the software
        # channel recovery only when the RETRY has a qualified predecessor. It
        # never does after a refusal in this window (a Main retry may still start on
        # Design Y's running-stream authority, but never on a predecessor, and a
        # readback refusal leaves recovery required anyway) the failure path replaces
        # the retained lifecycle record with this refused start's evidence
        # (``physical_sd_session = dict(evidence)``, which carries ``failure`` and
        # no SD open), so the retry's ``_qualify_physical_predecessor`` fails
        # whatever this start's own classification was. Hence ``False`` (the
        # power cycle) for every purpose and Run; pinned by
        # ``tests/run_checks/test_check_register_readback.py``.
        retry_has_qualified_predecessor = False
        records: list[dict] = []
        evidence["stopped_window_checks"] = records
        for check in tuple(stopped_checks or ()):
            name = str(getattr(check, "name", None) or "stopped check")
            try:
                verdict = check(port)
            except Exception as exc:  # noqa: BLE001 -- fail closed
                logger.exception("Run-start stopped check %r could not run", name)
                window_state["board_state_unknown"] = True
                records.append({
                    "name": name,
                    "passed": False,
                    "reason_code": CHECK_COULD_NOT_RUN_REASON_CODE,
                    "error": f"{type(exc).__name__}: {exc}",
                })
                raise RunStartRefused(could_not_run_message(name, exc), board_state_unknown=True) from exc
            records.append({
                "name": verdict.name,
                "passed": bool(verdict.passed),
                "reason_code": verdict.reason_code,
                "message": verdict.message,
                "evidence": dict(verdict.evidence or {}),
            })
            if verdict.board_state_unknown:
                window_state["board_state_unknown"] = True
            if verdict.refuses:
                raise RunStartRefused(
                    verdict.message, board_state_unknown=bool(verdict.board_state_unknown)
                )
        if self._run_start_window_readback_done:
            # A check already made the readback. The board still applies the refusal itself, so a check
            # re-declared ADVISORY (or one that swallowed the mismatch) cannot weaken this fence.
            stored = self._run_start_window_readback_result
            stored_refusal = (
                run_start_readback_refusal(
                    stored, purpose=purpose, qualified_predecessor=retry_has_qualified_predecessor
                )
                if stored is not None
                else None
            )
            if stored_refusal is not None:
                raise RunStartRefused(stored_refusal, board_state_unknown=False)
            if self.recovery_required:
                # fix: the real control for the purpose (old: "then Resume.").
                raise RunStartRefused(
                    "The EEG board needs configuration recovery, so this run was not started. Switch EEG Off, "
                    "switch the board off and on, set EEG back to Real, then "
                    f"{run_start_resume_control(purpose)}.",
                    board_state_unknown=True,
                )
            return
        # The board's own enforced readback: a "drop" of the register_readback
        # check from the registry can never remove this device-safety fence.
        try:
            register_check = port.register_readback()
        except Exception as exc:  # noqa: BLE001 -- fail closed
            logger.exception("Run-start register readback could not run")
            window_state["board_state_unknown"] = True
            records.append({
                "name": RUN_START_ENFORCED_READBACK_NAME,
                "passed": False,
                "reason_code": CHECK_COULD_NOT_RUN_REASON_CODE,
                "error": f"{type(exc).__name__}: {exc}",
            })
            raise RunStartRefused(
                could_not_run_message(RUN_START_ENFORCED_READBACK_NAME, exc),
                board_state_unknown=True,
            ) from exc
        refusal = run_start_readback_refusal(
            register_check, purpose=purpose, qualified_predecessor=retry_has_qualified_predecessor
        )
        records.append({
            "name": RUN_START_ENFORCED_READBACK_NAME,
            "passed": refusal is None,
            "reason_code": "passed" if refusal is None else RUN_START_ENFORCED_READBACK_NAME,
            "message": refusal,
            "evidence": {"register_check": dict(register_check)},
        })
        if refusal is not None:
            raise RunStartRefused(refusal, board_state_unknown=False)

    def _restore_default_after_wrong_pre_query_mode(
        self, evidence: dict, profile: PhysicalStartProfile
    ) -> bool:
        """the run start's ``//`` pre-query read a mode other than
        default (nothing else was sent since the stop). Send an acknowledged
        ``/0`` (``_restore_default_with_retries``, at most
        ``DEFAULT_RESTORE_MAX_ATTEMPTS`` tries), then ONE bounded ``//`` with no
         radio-link recovery. True only when that ``//`` reads default in a
        clean frame (``ACK_EXACT_CLEAN``, the pre-query's own rule); the
        caller then restores the stream. Evidence goes to
        ``evidence["pre_query_wrong_mode_restore"]``."""

        record: dict = {
            "pre_query_board_mode": evidence.get("pre_marker_mode_query"),
            "default_restore_acknowledged": False,
            "verify_query": None,
            "default_verified": False,
        }
        evidence["pre_query_wrong_mode_restore"] = record
        if self.recovery_required:
            record["skipped"] = "recovery_required"
            return False
        try:
            restore = self._restore_default_with_retries(
                f"{profile.provenance}_pre_query_wrong_mode_restore", evidence=record
            )
        except Exception as exc:  # noqa: BLE001 -- the caller requires recovery
            record["default_restore_error"] = f"{type(exc).__name__}: {exc}"
            return False
        record["default_restore_acknowledged"] = True
        record["default_restore_response_evidence"] = restore
        try:
            verify = self._query_stopped_cyton_mode_once(
                provenance=f"{profile.provenance}_pre_query_wrong_mode_verify", max_attempts=1
            )
        except Exception as exc:  # noqa: BLE001 -- the caller requires recovery
            record["verify_query_error"] = f"{type(exc).__name__}: {exc}"
            return False
        record["verify_query"] = verify
        # Second: as strict as the pre-query rule -- a "default"
        # frame with stray bytes ahead of or after it (ACK_EXACT_CONTAMINATED)
        # does not prove default, so the stream is not restarted.
        record["default_verified"] = bool(
            verify.get("mode_verified")
            and verify.get("board_mode") == "default"
            and (verify.get("response") or {}).get("acknowledgement_classification")
            == ACK_EXACT_CLEAN
        )
        return record["default_verified"]

    def _refuse_if_run_start_claim_lost(self, *, purpose: Any = None) -> None:
        """inside the run-start window, just before ``/4``. When
        the start runs under ``run_start_off_the_loop``'s stream claim and that
        claim is no longer current (expired past ``_stream_claim_max_hold_s``,
        which already required configuration recovery), refuse; nothing further
        is sent. A direct call with no claim (tests, the thin callers) is not
        checked here."""

        token = self._run_start_claim_token
        if token is None or self._claim_is_current(token):
            return
        raise RunStartRefused(
            "The run start held the EEG board longer than its time bound, so it was stopped "
            "before marker mode and this run was not started. Switch EEG Off, switch the board "
            f"off and on, set EEG back to Real, then {run_start_resume_control(purpose)}.",
            board_state_unknown=True,
        )

    def _restore_stream_after_failed_start(self, evidence: dict, *, allowed: bool) -> None:
        """One stream restart after a failed run start that left the board in
        default mode with no SD side effect open. Skipped when not ``allowed``
        or under recovery; a failed restart leaves the stream stopped, which the
        caller turns into required recovery."""

        evidence["failure_stream_restore_attempted"] = bool(allowed and not self.recovery_required)
        if not evidence["failure_stream_restore_attempted"]:
            return
        try:
            self.board.start_stream(45000)
        except Exception as exc:  # noqa: BLE001 -- the caller requires recovery
            evidence["failure_stream_restore_error"] = f"{type(exc).__name__}: {exc}"
            return
        self._physical_streaming = True
        evidence["stream_restored"] = True

    def stopped_window_register_readback(self) -> dict:
        """The window-only ``?`` readback (``StoppedBoardPort.register_readback``)
        the ``_d127_register_check("run_start")``, compared as (a
        mismatch or an unreadable reply requires configuration recovery).
        Refuses outside the run-start stop window or while streaming."""

        if not self._run_start_window_open:
            raise RuntimeError("The register readback check runs only inside the run-start stop window")
        if self._physical_streaming:
            raise RuntimeError("The register readback check needs the stream stopped")
        result = dict(self._d127_register_check("run_start")["register_check"])
        self._run_start_window_readback_result = result
        self._run_start_window_readback_done = True
        return result

    def stopped_window_mode_query(self) -> dict:
        """The window-only ``//`` board-mode query (``StoppedBoardPort.query_board_mode``),
        one bounded query, no radio-link recovery. Refuses outside the window."""

        if not self._run_start_window_open:
            raise RuntimeError("The board-mode query check runs only inside the run-start stop window")
        if self._physical_streaming:
            raise RuntimeError("The board-mode query check needs the stream stopped")
        return self._query_stopped_cyton_mode_once(provenance="run_start_stopped_check", max_attempts=1)


    async def run_start_off_the_loop(self, start: Callable[[], Any]) -> Any:
        """Run a Run's start on a worker thread, never on the event loop.

        ``start`` is ``state.protocols.start``: on a hardware source it runs the
        stopped-state start lifecycle (`s`, `//`, `?`, `/4`, `//`, SD open, `b`, and a
         ``recover_radio_link`` when the `//` comes back silent; the `?` is the
        run-check redesign's enforced readback, ``prepare_run_start``) -- 6.7 s on
        the loop in session 13f. While it runs this holds:

        * the stream claim, so the stream poll makes no native read (BrainFlow
          runs every native call under one lock, so a poll's ``get_board_data``
          would otherwise wait, on the loop, behind each stopped command); and
        * the two locks the SD close, register readback, configuration recovery,
          impedance and disconnect take, so none of them interleaves with it.

        That is the exclusion the start had while it ran on the loop. A claim
        already held (a register readback, a semantic marker frame) refuses the
        start with ``StreamClaimedError`` before anything is sent. The worker
        always finishes, even if the caller is cancelled (``complete_thread_call``).
        """

        token = self._acquire_stream_claim("run_start")
        try:
            async with self._impedance_lock:
                async with self._lock:
                    # the window re-checks this claim just before `/4`.
                    self._run_start_claim_token = token
                    try:
                        return await complete_thread_call(start)
                    finally:
                        self._run_start_claim_token = None
        finally:
            self._release_stream_claim(token)

    async def close_physical_main_recording(
        self,
        *,
        close_delay_s: float = 2.0,
        restore_stream: bool = False,
    ) -> dict:
        """Close the generation-bound physical SD file while streaming is stopped.

        This is the ONE physical SD close: it closes whichever session the
        board owns, a Main or a technical-validation one (OPTION 1)
        through the same stopped-state close / settle / ``/0`` restore.
        """

        async with self._impedance_lock:
            async with self._lock:
                session = dict(self.physical_sd_session)
                generation = self.connection_generation
                owns_open_session = (
                    self._physical_main_session_state
                    in {
                        PhysicalMainSessionState.SD_OPEN_INVOKED_OUTCOME_UNCERTAIN,
                        PhysicalMainSessionState.SD_OPEN_CONFIRMED,
                    }
                    and session.get("connection_generation") == generation
                )
                # (d), (Run 6) when THIS
                # connection generation owns the open SD session, the close is
                # attempted even though configuration recovery withdrew the
                # marker authority -- closing a file does not change the board
                # configuration. A session that is not this generation's (a
                # reconnect) is still refused, with the same text as before.
                recovery_cause = marker_authority_withdrawal_cause(self) if owns_open_session else None
                if not owns_open_session or (
                    recovery_cause is None
                    and (
                        self._semantic_marker_mode_generation != generation
                        or self.semantic_marker_transport_status != "physical_raw_aux_active"
                    )
                ):
                    raise RuntimeError(
                        "Current connection generation does not own a physical SD/marker session requiring close"
                    )
                evidence = dict(session)
                if recovery_cause is not None:
                    evidence["closed_while_recovery_required"] = (
                        f"SD file closed although {recovery_cause}; closing a file does not "
                        "change the board configuration, and the recovery still stands."
                    )
                    logger.warning(
                        "Physical SD close attempted while configuration recovery is required: %s",
                        recovery_cause,
                    )
                # the close context names the session it closes
                # ("physical_main_close" for Main, unchanged).
                close_context = physical_start_profile_for_session(evidence).close_context
                cancellation_requested = False

                async def complete_safe_close() -> None:
                    """Own the non-interruptible hardware-safety close sequence."""

                    result = await complete_thread_call(
                        lambda: self._safely_close_physical_sd_while_stopped(
                            evidence,
                            close_delay_s=close_delay_s,
                            restore_stream=restore_stream,
                            context=close_context,
                            harden_sd_close=True,
                            allow_recovery_cleanup=recovery_cause is not None,
                        )
                    )
                    evidence.update(result)

                try:
                    close_task = asyncio.create_task(complete_safe_close())
                    try:
                        await asyncio.shield(close_task)
                    except asyncio.CancelledError:
                        cancellation_requested = True
                        evidence["cancellation_requested"] = True
                        # Repeated cancellation requests still may not detach the
                        # owner of an in-flight firmware/thread operation.
                        while not close_task.done():
                            try:
                                await asyncio.shield(close_task)
                            except asyncio.CancelledError:
                                continue
                        close_task.result()
                    if cancellation_requested:
                        evidence["cancellation_requested"] = True
                    self.physical_sd_session = dict(evidence)
                    if cancellation_requested:
                        raise asyncio.CancelledError
                    return dict(evidence)
                except (Exception, asyncio.CancelledError) as exc:
                    # Cancellation is propagated only after a known-safe close;
                    # do not reclassify that completed hardware state as unknown.
                    if cancellation_requested and evidence.get("final_state") == "awaiting_sd":
                        raise
                    if not self.recovery_required:
                        evidence["failure"] = f"{type(exc).__name__}: {exc}"
                        self._mark_physical_main_unknown(
                            evidence,
                            f"Physical {_physical_session_scope(evidence)} SD close or `/0` "
                            "restoration could not be confirmed",
                        )
                    raise

    def _restore_default_mode_for_recovery(self) -> None:
        self._restore_default_with_retries(
            "recover_normal_configuration_default", allow_recovery_cleanup=True
        )
        self._clear_physical_marker_authority("configuration recovery restored default mode")

    def _recovery_failure_state(self, prior_stream_intent: bool) -> dict:
        streaming = bool(self._physical_streaming)
        return {
            "board_mode": "unknown",
            "stream_state": "streaming" if streaming else "stopped",
            "previous_stream_left_stopped": bool(prior_stream_intent and not streaming),
        }

    def _recovery_register_check(self) -> dict:
        """One stopped ``?`` readback compared with the established authority."""

        # eeg-review F2 / pm339 Q4: a recovery never clears the stop while the board
        # keeps sending text after its settings (re-read once after a settle and drain).
        readback = query_registers_checked(self.board, sleep_fn=self._radio_link_sleep)
        self.record_register_readback(readback)
        check: dict = {
            "status": "unreadable",
            "readback_at": readback.get("readback_at"),
            "attempt_count": readback.get("attempt_count"),
            "mismatches": [],
            "error": readback.get("error"),
            "response_length": readback.get("response_length"),
            "raw_response_sha256": readback.get("raw_response_sha256"),
            "operator_message": None,
        }
        if trailing_reply_persisted(readback):
            check["status"] = "unexpected_reply"
            check["operator_message"] = "Configuration recovery stopped: " + TRAILING_REPLY_MESSAGE
            return check
        if readback.get("status") != "parsed" or not readback.get("parsed"):
            # plain words for the operator; the parser error stays in
            # the evidence (check["error"]).
            check["operator_message"] = (
                "Configuration recovery stopped: the EEG board did not return a readable "
                "copy of its settings, so they could not be confirmed. " + BOARD_POWER_CYCLE_STEPS
            )
            return check
        expected = [
            self.configuration_authority.snapshot(channel) for channel in range(1, NUM_EEG_CHANNELS + 1)
        ]
        mismatches = expected_mismatches(readback["parsed"], expected)
        check["mismatches"] = list(mismatches)
        if not mismatches:
            check["status"] = "matches_expected"
            return check
        check["status"] = "mismatch"
        message = (
            "Configuration recovery stopped: after the channel settings were re-sent the "
            f"board's register check found: {operator_mismatch_detail(mismatches, channel_limit=4)}."
        )
        if any(is_global_register_mismatch(text) for text in mismatches):
            message = f"{message} {GLOBAL_REGISTER_POWER_CYCLE_ADVICE}"
        else:
            message = f"{message} {BOARD_POWER_CYCLE_STEPS}"
        check["operator_message"] = message
        return check

    async def recover_normal_configuration(self) -> dict:
        """Explicitly reapply all 16 frozen settings without using global `d`."""

        async with self._impedance_lock:
            async with self._lock:
                if self.board is None or self.source_mode != "hardware":
                    raise RuntimeError("Real Cyton+Daisy must be connected for configuration recovery")
                prior_stream_intent = bool(self.is_streaming and self._physical_streaming)
                events = []
                self._impedance_running = True
                # fix: this routine stops
                # and restarts the physical stream while is_streaming stays
                # True, and recovery_required (still True here, cleared only
                # on success below) outranks _impedance_running in the
                # operator-facing signal_state label -- so the stream-loss
                # watchdog cannot tell "recovering" from "genuinely lost
                # while unsafe" from that label alone. Suspend it directly
                # for the whole attempt, success or failure.
                self._stream_loss_watchdog_suspended = True
                try:
                    if self._physical_streaming:
                        await complete_thread_call(self.board.stop_stream)
                        self._physical_streaming = False
                    events.append({"step": "stop", "status": "ok"})
                    await asyncio.sleep(0.100)
                    await complete_thread_call(self.board.get_board_data)
                    # Recovery must be a real way out of marker mode whatever
                    # race left the board there: acknowledged `/0` first.
                    await complete_thread_call(self._restore_default_mode_for_recovery)
                    events.append({"step": "restore_default_mode", "status": "acknowledged"})
                    events.append({"step": "clean_boundary", "status": "ok"})
                    self.configuration_authority = CytonConfigurationAuthority()
                    await complete_thread_call(
                        functools.partial(self._establish_hardware_configuration, clear_recovery=False)
                    )
                    events.append({"step": "restore_all_channels", "status": "acknowledged"})
                    # x/z re-sends never write CONFIG1-4/LOFF, so the
                    # stop is cleared only after a `?` readback proves every
                    # channel AND global register against the authority just
                    # established. Unreadable or mismatched: stay stopped.
                    check = await complete_thread_call(self._recovery_register_check)
                    events.append({"step": "register_readback", **check})
                    if check["status"] != "matches_expected":
                        raise RuntimeError(check["operator_message"])
                    await complete_thread_call(self.board.get_board_data)
                    if prior_stream_intent:
                        await complete_thread_call(self.board.start_stream, 45000)
                        self._physical_streaming = True
                    self.recovery_required = False
                    self.recovery_reason = None
                    events.append({"step": "restore_stream_intent", "status": "ok"})
                    return {
                        "status": "recovered",
                        "recovery_required": False,
                        "global_default_reset_used": False,
                        "events": events,
                        "configuration": self.configuration_authority.status(),
                    }
                except asyncio.CancelledError:
                    self.require_configuration_recovery(
                        "Configuration recovery was cancelled before completion"
                    )
                    events.append({"step": "recovery", "status": "cancelled"})
                    return {
                        "status": "recovery_required",
                        "recovery_required": True,
                        **self._recovery_failure_state(prior_stream_intent),
                        "error": "Configuration recovery was cancelled before completion",
                        "global_default_reset_used": False,
                        "events": events,
                    }
                except Exception as exc:
                    self.require_configuration_recovery(str(exc))
                    events.append({"step": "recovery", "status": "failed", "error": str(exc)})
                    return {
                        "status": "recovery_required",
                        "recovery_required": True,
                        **self._recovery_failure_state(prior_stream_intent),
                        "error": str(exc),
                        "global_default_reset_used": False,
                        "events": events,
                    }
                finally:
                    self._impedance_running = False
                    self._stream_loss_watchdog_suspended = False
                    self._stream_loss_last_successful_sample_monotonic = time.monotonic()

    def push_marker(self, marker: str, ts: float = None) -> float:
        """
        Push a marker string into LSL and the active protocol recorder.

        Parameters
        ----------
        marker : str
            The marker payload to send.
        ts : float, optional
            The timestamp to associate with the marker. Defaults to local_clock().

        Returns
        -------
        float
            The timestamp used for the marker.
        """
        # Obtain current LSL clock time if not explicitly provided
        if ts is None:
            ts = local_clock()
            
        # Push to LSL marker outlet
        if self.lsl_marker_outlet is not None:
            self.lsl_marker_outlet.push_sample([marker], ts)
            logger.info("Marker pushed: %s @ LSL t=%.6f", marker_log_summary(marker), ts)
            logger.debug("Marker payload: %r", marker)

        # Record in the protocol service if active
        if self.protocol_recording_service is not None:
            self.protocol_recording_service.write_marker(ts, marker)

        # Record in emulator test data if active
        recorder = getattr(self, "emulator_test_data_recorder", None)
        if recorder is not None:
            recorder.write_marker(ts, marker)

        # Let the emulator ingest the marker directly if we are simulating
        if self.is_emulator:
            self.board.ingest_marker(marker)

        return ts

    def update_emulator_condition(
        self,
        *,
        visual_state: Optional[str] = None,
        rate_hz: Optional[int] = None,
    ) -> Optional[dict]:
        """
        Update the current visual stimulus condition in the emulator.

        Parameters
        ----------
        visual_state : str, optional
            The current visual state (e.g. "BLACK", "FLICKER").
        rate_hz : int, optional
            The flicker rate in Hz.

        Returns
        -------
        dict or None
            The updated emulator status, or None if not in emulator mode.
        """
        # Read the board once (eeg-review F2, as ``update_emulator_vr_state``): an EEG
        # release (BrainFlowManager.stop, pm343 Q8's operator-Stop release) can set
        # ``self.board`` to None between the check and the use.
        board = self.board
        if self.source_mode != "emulator" or not isinstance(board, SyntheticOpenBCIBoard):
            return None
        board.set_condition(visual_state=visual_state, rate_hz=rate_hz)
        return board.status()

    def update_emulator_vr_state(
        self,
        *,
        enabled: bool,
        visual_state: Optional[str] = None,
        rate_hz: Optional[int] = None,
        brightness_percent: Optional[int] = None,
        display_active: Optional[bool] = None,
    ) -> Optional[dict]:
        """
        Update the overall VR emulator state including conditions and brightness.

        Parameters
        ----------
        enabled : bool
            Whether VR emulation is currently active.
        visual_state : str, optional
            The current visual state (e.g. "BLACK", "FLICKER").
        rate_hz : int, optional
            The flicker rate in Hz.
        brightness_percent : int, optional
            Display brightness in percent (0-100).
        display_active : bool, optional
            Whether the synthetic headset display is awake and emitting refresh EMI.

        Returns
        -------
        dict or None
            The updated emulator status, or None if not in emulator mode.
        """
        # Read the board once: an EEG release (BrainFlowManager.stop, its native
        # release in a worker thread) can set ``self.board`` to None while a VR mode
        # change syncs the synthetic display (pm343 Q8's operator-Stop release made
        # this race reachable). A released emulator has no display state to update.
        board = self.board
        if self.source_mode != "emulator" or not isinstance(board, SyntheticOpenBCIBoard):
            return None

        if hasattr(board, "set_vr_state"):
            board.set_vr_state(
                enabled=enabled,
                display_active=display_active,
                visual_state=visual_state,
                rate_hz=rate_hz,
            )
        else:  # pragma: no cover - compatibility with external emulator doubles
            board.set_vr_emulator_active(enabled)
            if enabled and display_active is not None:
                board.set_vr_display_active(display_active)
            if enabled:
                board.set_condition(visual_state=visual_state, rate_hz=rate_hz)
        if enabled and brightness_percent is not None:
            board.set_brightness(brightness_percent)

        return board.status()

    def set_mains_frequency(self, hz: int) -> dict:
        """
        Configure the emulator mains source and displayed line frequency.

        The live Notch and Full modes continue to suppress both 50 and 60 Hz;
        this selection changes the explicit nonformal emulator source.

        Parameters
        ----------
        hz : int
            The mains frequency in Hz (typically 50 or 60).

        Returns
        -------
        dict
            Status containing the updated filter configuration.
        """
        self.mains_freq = 60 if int(hz) == 60 else 50
        emulator_status = None
        
        # If in emulator mode, propagate the change directly to the synthetic board
        if self.is_emulator:
            self.board.set_mains_frequency(self.mains_freq)
            emulator_status = self.board.status()
            emulator_status["filter_mode"] = self.filter_mode
            emulator_status["filter_profile"] = OPENBCI_GUI_FILTER_PROFILE
            emulator_status["env_noise_mode"] = OPENBCI_GUI_ENV_NOISE_MODE
            
        return {
            "status": "ok",
            "mains_freq_hz": self.mains_freq,
            "filter_mode": self.filter_mode,
            "filter_profile": OPENBCI_GUI_FILTER_PROFILE,
            "env_noise_mode": OPENBCI_GUI_ENV_NOISE_MODE,
            "emulator": emulator_status,
        }

    def update_emulator_headset_model(self, model: Optional[str]) -> Optional[dict]:
        """
        Update the VR headset model being simulated.

        Parameters
        ----------
        model : str, optional
            The name of the headset model (e.g. "Meta Quest 3").

        Returns
        -------
        dict or None
            The updated emulator status, or None if not simulating.
        """
        if not self.is_emulator:
            return None
        self.board.set_headset_model(model)
        return self.board.status()

    def set_emulator_railed_channels(self, channels) -> Optional[dict]:
        """
        Designate which emulated channels are ungrounded (railed) for dry runs.

        Ungrounded electrodes saturate to the ADS1299 rail, so live detection and
        impedance both flag them. This deliberately exercises the preregistered
        whole-run rejection path; no channel repair or reconstruction is performed.

        Parameters
        ----------
        channels : Iterable[int] | str
            1-based channel numbers, as a collection or a comma/space string.

        Returns
        -------
        dict or None
            The updated emulator status, or None if not simulating.
        """
        if not self.is_emulator:
            return None
        self.board.set_railed_channels(channels)
        return self.emulator_status()

    def flush_emulator(self) -> None:
        """
        Force the emulator to flush its internal buffers (e.g. SD recording).

        Parameters
        ----------
        None

        Returns
        -------
        None
        """
        if self.is_emulator:
            self.board.flush_sd()

    def get_emulator_sd_live_data(self):
        """
        Retrieve live SD-card emulated data directly from the synthetic board.

        Parameters
        ----------
        None

        Returns
        -------
        np.ndarray or None
            The SD card buffer data array, or None if not simulating.
        """
        if not self.is_emulator:
            return None
        return self.board.get_emulated_sd_live_data()

    def emulator_status(self) -> dict:
        """
        Retrieve the overall configuration and state of the emulator.

        Parameters
        ----------
        None

        Returns
        -------
        dict
            Emulator state details or a disabled status stub if running on real hardware.
        """
        if not self.is_emulator:
            # Return a stub status indicating the emulator is not in use
            return {
                "status": "disabled",
                "enabled": False,
                "source": self.source_mode,
                "stream_sample_rate_hz": EMULATOR_STREAM_SAMPLE_RATE,
                "sd_sample_rate_hz": EMULATOR_SD_SAMPLE_RATE,
                "mains_freq_hz": self.mains_freq,
                "headset_model": display_profile_for_headset(None).model,
                "panel_technology": display_profile_for_headset(None).technology,
                "filter_mode": self.filter_mode,
                "filter_profile": OPENBCI_GUI_FILTER_PROFILE,
                "env_noise_mode": OPENBCI_GUI_ENV_NOISE_MODE,
            }
            
        status = self.board.status()
        status["filter_mode"] = self.filter_mode
        status["filter_profile"] = OPENBCI_GUI_FILTER_PROFILE
        status["env_noise_mode"] = OPENBCI_GUI_ENV_NOISE_MODE
        return status

    def simulated_impedance(self, cutoff_kohm: Optional[float] = None, channel: Optional[int] = None) -> dict:
        """
        Calculate an instantaneous simulated impedance reading.

        Parameters
        ----------
        cutoff_kohm : float, optional
            The threshold for acceptable impedance in kOhm. Defaults to None,
            which resolves to the single-source phantom-contact policy limit
            (:func:`eeg.phantom_impedance_policy.phase_absolute_max_kohm`) —
            the same limit the real acquisition and analysis stages read.
            No literal is kept here.
        channel : int, optional
            Specific channel to measure (1-indexed). Defaults to None for all.

        Returns
        -------
        dict
            Impedance measurements for requested channels.

        Raises
        ------
        RuntimeError
            If the emulator is not currently active.
        """
        if not self.is_emulator:
            raise RuntimeError("OpenBCI emulator is not active")
        resolved_cutoff = cutoff_kohm if cutoff_kohm is not None else phase_absolute_max_kohm(None)
        return self.board.simulated_impedance(cutoff_kohm=resolved_cutoff, channel=channel)

    def emulator_impedance_channel_delay_s(self) -> float:
        """
        Get the simulated delay per channel during impedance checks.

        Returns
        -------
        float
            Delay in seconds per channel measurement.
        """
        # Load from environment, defaulting to 5 seconds per channel
        raw = os.getenv("EEG_EMULATOR_IMPEDANCE_CHANNEL_DELAY_S", "5.0")
        try:
            return max(0.0, float(raw))
        except ValueError:
            return 5.0

    def emulator_impedance_estimated_duration_s(self, channel: Optional[int] = None) -> float:
        """
        Estimate the total duration of a simulated impedance check.

        Parameters
        ----------
        channel : int, optional
            Specific channel to measure, or None for all.

        Returns
        -------
        float
            Estimated duration in seconds.
        """
        channel_count = 1 if channel is not None else NUM_EEG_CHANNELS
        return round(self.emulator_impedance_channel_delay_s() * channel_count, 2)

    async def run_simulated_impedance(
        self,
        *,
        cutoff_kohm: Optional[float] = None,
        channel: Optional[int] = None,
        progress_callback=None,
    ) -> dict:
        """
        Run a full simulated impedance sweep with progress callbacks.

        Parameters
        ----------
        cutoff_kohm : float, optional
            The threshold for acceptable impedance. Defaults to None, which
            resolves to the single-source phantom-contact policy limit
            (:func:`eeg.phantom_impedance_policy.phase_absolute_max_kohm`) —
            the same limit the real acquisition and analysis stages read.
            No literal is kept here.
        channel : int, optional
            Specific channel to measure (1-indexed), or None for all.
        progress_callback : callable, optional
            Async or sync callback function to report per-channel progress.

        Returns
        -------
        dict
            Final impedance results across all measured channels.

        Raises
        ------
        RuntimeError
            If the emulator is not currently active.
        """
        if not self.is_emulator:
            raise RuntimeError("OpenBCI emulator is not active")

        resolved_cutoff = cutoff_kohm if cutoff_kohm is not None else phase_absolute_max_kohm(None)

        # Determine which channels to measure based on inputs
        indices = [channel] if channel is not None else list(range(1, NUM_EEG_CHANNELS + 1))
        delay_s = self.emulator_impedance_channel_delay_s()
        
        channels = {}
        failed = []
        measured_values = []
        impedance_model = None
        
        # Keep the synthetic SD recording continuous through emulator impedance.
        # Real hardware can pause for impedance, but pausing the emulator splits
        # one protocol run into multiple OBCI_*.TXT segments.
        self._impedance_running = True
        self._impedance_progress_total = len(indices)
            
        # Push start marker
        self.push_marker(f"IMPEDANCE_START:EMULATOR:{'ALL' if channel is None else f'CH{channel:02d}'}")
        
        try:
            for progress_index, ch in enumerate(indices, start=1):
                self._impedance_active_channel = ch
                self._impedance_progress_index = progress_index
                # Simulate the time delay it takes hardware to measure impedance
                if delay_s > 0:
                    await asyncio.sleep(delay_s)
                    
                # Collect simulated reading
                summary = self.board.simulated_impedance(cutoff_kohm=resolved_cutoff, channel=ch)
                impedance_model = summary.get("impedance_model") or impedance_model
                result = summary["channels"].get(f"CH{ch:02d}", {})
                channels[f"CH{ch:02d}"] = result
                raw_z_kohm = result.get("z_kohm")
                if isinstance(raw_z_kohm, (int, float)) and math.isfinite(float(raw_z_kohm)):
                    measured_values.append(float(raw_z_kohm))
                elif f"CH{ch:02d}" not in failed:
                    failed.append(f"CH{ch:02d}")
                
                # Check for failure status
                if result.get("status") != "OK":
                    failed.append(f"CH{ch:02d}")
                    
                # Log channel result
                self.push_marker(f"IMPEDANCE_CHANNEL:EMULATOR:CH{ch:02d}:{result.get('z_kohm', '--')}KOHM:{result.get('status', '--')}")
                
                # Notify UI or caller of the progress
                if progress_callback is not None:
                    if asyncio.iscoroutinefunction(progress_callback):
                        await progress_callback(ch, result)
                    else:
                        progress_callback(ch, result)

            return {
                "ok": not failed,
                "cutoff_kohm": float(resolved_cutoff),
                "max_z_kohm": round(max(measured_values), 2) if measured_values else None,
                "failed_channels": failed,
                "channels": channels,
                # same reason as emulators.openbci.SyntheticOpenBCIBoard
                # .simulated_impedance's own new `channel_count` field --
                # the contact-record reader needs to tell a complete scan
                # from a partial one.
                "channel_count": len(channels),
                "emulated": True,
                "synthetic": True,
                "impedance_model": impedance_model,
                "duration_s": self.emulator_impedance_estimated_duration_s(channel),
            }
        finally:
            # Always ensure the state is restored when the check finishes
            self.push_marker("IMPEDANCE_STOP:EMULATOR")
            self._impedance_running = False
            self._impedance_active_channel = None
            self._impedance_progress_index = None
            self._impedance_progress_total = None

    def start_emulated_sd_recording(
        self,
        duration: str,
        *,
        run_id: Optional[str] = None,
        hypothesis_name: Optional[str] = None,
    ) -> dict:
        """
        Start recording EEG data to the emulated SD card.

        Parameters
        ----------
        duration : str
            Command character defining max duration (e.g. "14" for 1 hour).
        run_id : str, optional
            The active protocol run ID.
        hypothesis_name : str, optional
            The active protocol hypothesis name.

        Returns
        -------
        dict
            Status of the recording start action.

        Raises
        ------
        RuntimeError
            If the emulator is not active.
        ValueError
            If the requested duration command is invalid.
        """
        if not self.is_emulator:
            raise RuntimeError("OpenBCI emulator is not active")
            
        if duration not in SD_DURATION_COMMANDS:
            raise ValueError(f"Invalid duration: {duration}. Must be one of {list(SD_DURATION_COMMANDS.keys())}")
            
        command = SD_DURATION_COMMANDS[duration]
        started = self.board.sd_recorder.start(
            duration,
            self.board,
            run_id=run_id,
            hypothesis_name=hypothesis_name,
        )
        return {
            "status": "started",
            "duration": duration,
            "command": command,
            "sd_card": started,
            "emulator": self.board.status(),
        }

    def stop_emulated_sd_recording(self) -> dict:
        """
        Stop the current emulated SD card recording early.

        Returns
        -------
        dict
            Status indicating the recording was stopped.

        Raises
        ------
        RuntimeError
            If the emulator is not active.
        """
        if not self.is_emulator:
            raise RuntimeError("OpenBCI emulator is not active")
            
        self.board.config_board(CYTON_SD_CLOSE_COMMAND)
        return {"status": "stopped", "emulator": self.board.status()}

    def list_emulated_sd_recordings(self) -> list[dict]:
        """
        List all files currently present on the emulated SD card.

        Returns
        -------
        list of dict
            Details about each SD file.
        """
        if not self.is_emulator:
            return []
            
        # Ensure latest data is written before listing
        self.board.flush_sd()
        return self.board.sd_recorder.list_files()


def _bind_physical_start_entry_points() -> None:
    """Bind each purpose's public board entry (``board_entry_method`` in its
    profile) to the ONE run start, ``BrainFlowManager.prepare_run_start``, as a
    thin caller (no stopped checks of its own: the board's enforced readback
    still runs). A purpose with no profile gets no entry point."""

    for profile in PHYSICAL_START_PROFILES.values():
        def entry(
            self,
            sd_command: str,
            *,
            start_context: dict | None = None,
            close_delay_s: float = 2.0,
            _purpose=profile.purpose,
        ) -> dict:
            return self.prepare_run_start(
                sd_command,
                purpose=_purpose,
                start_context=start_context,
                shared_scan=False,
                close_delay_s=close_delay_s,
            )

        entry.__name__ = profile.board_entry_method
        entry.__qualname__ = f"BrainFlowManager.{profile.board_entry_method}"
        entry.__doc__ = (
            f"Physical {profile.scope_label} recording start: "
            "``prepare_run_start`` bound to this purpose's profile."
        )
        setattr(BrainFlowManager, profile.board_entry_method, entry)


_bind_physical_start_entry_points()
