"""Exclusive stopped-command Cyton+Daisy impedance acquisition transaction."""

from __future__ import annotations

import asyncio
import logging
import math
import re
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable

import numpy as np
from brainflow.board_shim import BoardIds, BoardShim

from eeg.cyton_command_response import (
    ACK_NATIVE_ERROR,
    invoke_raw_config_board,
    parse_mode_query_response,
    reply_ends_with_terminator,
)
from eeg.cyton_delayed_response import drain_cyton_serial_rx_until_cleared
from eeg.cyton_registers import (
    GLOBAL_REGISTER_POWER_CYCLE_ADVICE,
    expected_mismatches,
    has_global_register_mismatch,
    is_global_register_mismatch,
    lead_off_state,
    operator_mismatch_detail,
    query_registers_checked,
    query_registers_stopped,
    REGISTER_SETTLE_S,
    TRAILING_REPLY_MESSAGE,
    settle_and_drain,
    trailing_reply_persisted,
)
from eeg.cyton_command_log import logged_config_board
from eeg.cyton_settings import (
    ADS1299ChannelSettings,
    CYTON_DAISY_SELECTORS,
    impedance_active_settings_for_method,
)
from eeg.impedance_methods import METHOD_ID, resolve_method_id


POST_STOP_SETTLE_S = 0.100
# Quiet-input guard after stopping a running stream (see _await_serial_quiet).
# Human researc: reliability over seconds. It runs only while the
# stream is stopped, so it changes no EEG data and no sample timing.
# Minimum quiet period after the 100 ms settle:
SERIAL_QUIET_INTERVAL_S = 1.000
# Poll cadence while waiting (and the discard-read cadence where a hook exists):
SERIAL_QUIET_POLL_S = 0.050
# Overall cap per wait, so a board that keeps talking is reported, not waited on:
SERIAL_QUIET_BOUND_S = 3.000
POST_PRIOR_DISABLE_SETTLE_S = 0.150
ACTIVE_INTERVAL_S = 5.0
POST_RESTORATION_SETTLE_S = 0.150
INVENTORY_TIMEOUT_S = 12.0
INVENTORY_POLL_S = 0.020
REQUIRED_SAMPLE_RATE_HZ = 125
REQUIRED_ACTIVE_ROWS = 625
REQUIRED_ESTIMATOR_ROWS = 125
STOPPED_COMMAND_RESPONSE_BUDGET_S = 1.25

logger = logging.getLogger("eeg-vr-emi.impedance")

RESPONSE_ACKNOWLEDGED = "acknowledged"
RESPONSE_EXPLICIT_FAILURE = "explicit_failure"
RESPONSE_AMBIGUOUS = "ambiguous"
RESPONSE_MISSING = "missing"
# the residue sync found the radio lock and the board manager reset the
# radio and restored the board's settings; the channel's measurement is redone.
RADIO_LINK_REDO_REASON = "radio_link_recovered_redo"
RADIO_LINK_REDONE_WARNING = "radio_link_recovered_channel_redone"


class RadioLinkRecoveredRedo(RuntimeError):
    """The radio link was recovered mid-channel; redo this channel once."""


def estimated_impedance_duration_s(channel_count: int = 16) -> int:
    """Return a conservative operator estimate for the sequential hardware sweep."""

    count = max(0, int(channel_count))
    per_channel = (
        ACTIVE_INTERVAL_S
        + INVENTORY_TIMEOUT_S
        + POST_STOP_SETTLE_S
        + POST_RESTORATION_SETTLE_S
        + (5 * STOPPED_COMMAND_RESPONSE_BUDGET_S)
    )
    return count * int(math.ceil(per_channel))


async def complete_thread_call(method, *args):
    """Wait for a blocking board call to finish even if its caller is cancelled."""

    worker = asyncio.create_task(asyncio.to_thread(method, *args))
    try:
        return await asyncio.shield(worker)
    except asyncio.CancelledError:
        try:
            await asyncio.shield(worker)
        except Exception:
            pass
        raise


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def classify_stopped_response(
    response: Any,
    selector: str,
    *,
    acknowledgement_frame: str = "lead_off",
) -> dict[str, Any]:
    """Classify one independently terminated stopped-state response frame."""

    text = "" if response is None else str(response)
    stripped = text.strip()
    selector_text = str(selector)
    try:
        response_channel = str(CYTON_DAISY_SELECTORS.index(selector_text) + 1)
    except ValueError:
        response_channel = selector_text
    escaped_response_channel = re.escape(response_channel)
    channel_success = (
        rf"Success:\s*Channel set for\s*{escaped_response_channel}\s*\$\$\$"
    )
    lead_off_success = (
        rf"Success:\s*Lead off set for\s*{escaped_response_channel}\s*\$\$\$"
    )
    patterns = {
        "channel_settings": channel_success,
        "lead_off": lead_off_success,
    }
    if acknowledgement_frame not in patterns:
        raise ValueError("Unsupported Cyton acknowledgement frame")
    acknowledgement_frames: list[str] = []
    if not stripped:
        status = RESPONSE_MISSING
    elif re.search(r"(?:failure|failed|error)", stripped, flags=re.IGNORECASE):
        status = RESPONSE_EXPLICIT_FAILURE
    elif re.fullmatch(
        patterns[acknowledgement_frame],
        stripped,
        flags=re.IGNORECASE,
    ):
        status = RESPONSE_ACKNOWLEDGED
        acknowledgement_frames = [acknowledgement_frame]
    else:
        status = RESPONSE_AMBIGUOUS
    return {
        "classification": status,
        "response": text[:4096],
        "response_truncated": len(text) > 4096,
        "acknowledgement_frames": acknowledgement_frames,
        "claim": (
            "command acknowledged by stopped-state firmware response"
            if status == RESPONSE_ACKNOWLEDGED
            else "no physical register readback claimed"
        ),
    }


def _expected_acknowledgement_text(selector: str, acknowledgement_frame: str) -> str:
    """The exact firmware acknowledgement text for one command frame."""

    channel = str(CYTON_DAISY_SELECTORS.index(str(selector)) + 1)
    if acknowledgement_frame == "channel_settings":
        return f"Success: Channel set for {channel}$$$"
    if acknowledgement_frame == "lead_off":
        return f"Success: Lead off set for {channel}$$$"
    raise ValueError("Unsupported Cyton acknowledgement frame")


def exact_acknowledgement_in_raw(
    raw: Any, selector: str, acknowledgement_frame: str
) -> str | None:
    """Return the expected acknowledgement text iff it occurs exactly once in ``raw``.

    Used only when BrainFlow could not decode a reply because stream residue
    preceded it. Accepts nothing but the EXACT ASCII frame for this channel and
    frame: it must appear once, no other ``$$$`` terminator may be present (a
    second frame is a different reply), and no failure wording may appear in the
    printable text. NUL padding (BrainFlow's fixed buffer) is ignored. Anything
    else returns ``None`` and the reply stays missing -> fail closed.
    """

    if not isinstance(raw, (bytes, bytearray)):
        return None
    data = bytes(raw).rstrip(b"\x00")
    expected = _expected_acknowledgement_text(selector, acknowledgement_frame)
    needle = expected.encode("ascii")
    if data.count(needle) != 1 or data.count(b"$$$") != 1:
        return None
    # Nothing but NUL/whitespace padding may follow the frame: trailing bytes
    # could be the start of a different reply.
    if data.split(needle, 1)[1].strip(b" \t\r\n\x00"):
        return None
    printable = data.decode("latin-1")
    if re.search(r"(?:failure|failed|error)", printable, flags=re.IGNORECASE):
        return None
    return expected


@dataclass(frozen=True)
class TransactionTiming:
    post_stop_s: float = POST_STOP_SETTLE_S
    post_prior_disable_s: float = POST_PRIOR_DISABLE_SETTLE_S
    active_interval_s: float = ACTIVE_INTERVAL_S
    post_restoration_s: float = POST_RESTORATION_SETTLE_S
    inventory_timeout_s: float = INVENTORY_TIMEOUT_S
    inventory_poll_s: float = INVENTORY_POLL_S
    quiet_interval_s: float = SERIAL_QUIET_INTERVAL_S
    quiet_poll_s: float = SERIAL_QUIET_POLL_S
    quiet_bound_s: float = SERIAL_QUIET_BOUND_S
    # plan C1 fix 2: settle (and drain) after the scan's x/z bursts, before the `?`.
    register_settle_s: float = REGISTER_SETTLE_S


@dataclass
class CytonImpedanceAcquisition:
    transaction_id: str
    channel: int
    selector: str
    connection_generation: int
    status: str
    blocking_reasons: list[str]
    warnings: list[str]
    events: list[dict[str, Any]]
    configuration_snapshot: dict[str, Any] | None
    active_command: str | None
    active_response: dict[str, Any] | None
    disable_restore_command: str | None
    disable_restore_response: dict[str, Any] | None
    prior_stream_intent: bool
    prior_stream_restored: bool
    restoration_status: str
    active_sample_count: int = 0
    # The rollback's own restore response (when a rollback ran). Kept apart from
    # ``disable_restore_response`` -- which a rollback replaces for compatibility --
    # so in-line polluted attempts are never hidden by the clean rollback reply.
    rollback_restore_response: dict[str, Any] | None = None
    inline_disable_restore_response: dict[str, Any] | None = field(default=None, repr=False)
    board_data: np.ndarray | None = field(default=None, repr=False)
    # "restored" | "not_required" | "deferred_to_scan_end" | "failed". Alongside
    # prior_stream_restored so a bare True is never the only signal: in a
    # multi-channel scan the restart happens once, at scan end.
    stream_restore: str = "not_required"
    # the impedance method this transaction ran (current id = new method
    # ``legacy_``-prefixed id = the method). Chooses the estimator.
    method_id: str = METHOD_ID

    @property
    def succeeded(self) -> bool:
        return self.status == "acquired"

    def evidence(self) -> dict[str, Any]:
        return {
            "transaction_id": self.transaction_id,
            "channel": self.channel,
            "selector": self.selector,
            "connection_generation": self.connection_generation,
            "status": self.status,
            "blocking_reasons": list(self.blocking_reasons),
            "warnings": list(self.warnings),
            "events": list(self.events),
            "configuration_snapshot": self.configuration_snapshot,
            "active_command": self.active_command,
            "active_response": self.active_response,
            "disable_restore_command": self.disable_restore_command,
            "disable_restore_response": self.disable_restore_response,
            "prior_stream_intent": self.prior_stream_intent,
            "prior_stream_restored": self.prior_stream_restored,
            "stream_restore": self.stream_restore,
            "rollback_restore_response": self.rollback_restore_response,
            "inline_disable_restore_response": self.inline_disable_restore_response,
            "restoration_status": self.restoration_status,
            "active_sample_count": self.active_sample_count,
            "method_id": self.method_id,
        }


class CytonImpedanceTransaction:
    """Own board commands and the BrainFlow ring buffer for one scan."""

    def __init__(
        self,
        board_manager,
        *,
        timing: TransactionTiming | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        method_id: str = METHOD_ID,
    ) -> None:
        self.manager = board_manager
        # chooses the active channel settings (and, downstream, the
        # estimator). Default = the current (new) method.
        self.method_id = resolve_method_id(method_id)
        self.timing = timing or TransactionTiming()
        self.sleep = sleep
        # Outcome of the scan-end restore + register readback (see
        # _final_restore_and_verify); None until a scan has started.
        self.final_verification: dict[str, Any] | None = None
        # Channels whose per-channel restore has not been acknowledged in the
        # current scan; the final pass re-sends settings only to these (plus
        # any channel whose readback mismatches).
        self._restore_unconfirmed: set[int] = set()

    async def acquire_channels(
        self,
        channels: list[int] | tuple[int, ...],
        *,
        progress_callback=None,
    ) -> list[CytonImpedanceAcquisition]:
        requested = [int(channel) for channel in channels]
        if not requested or any(channel not in range(1, 17) for channel in requested):
            raise ValueError("Cyton+Daisy impedance channels must be between 1 and 16")
        results: list[CytonImpedanceAcquisition] = []
        async with self.manager._impedance_lock:
            async with self.manager._lock:
                if self.manager.recovery_required:
                    raise RuntimeError("Board configuration recovery required")
                if self.manager.board is None or not self.manager.is_streaming:
                    raise RuntimeError("Board must be connected with an active stream intent")
                if self.manager.is_emulator:
                    raise RuntimeError("Physical impedance transaction cannot use the emulator")
                if int(self.manager.board_id) != int(BoardIds.CYTON_DAISY_BOARD):
                    raise RuntimeError("Impedance transaction requires Cyton+Daisy board ID 2")
                if not self.manager.configuration_authority.known:
                    raise RuntimeError("Cyton configuration state unknown")
                # Session 5 lead-off item: the per-scan restore target is the
                # pre-scan software-known configuration of all 16 channels with
                # lead-off P/N forced off. On the real board that baseline is
                # the frozen Experiment 1 normal (`060110`, established on
                # activation / explicit recovery; any manual channel command
                # makes the authority unknown, which this scan refuses above).
                final_targets = [
                    snapshot.with_generation(
                        snapshot.configuration_generation,
                        "impedance_final_restore_lead_off_off",
                        lead_off_p=False,
                        lead_off_n=False,
                    )
                    for snapshot in (
                        self.manager.configuration_authority.snapshot(number)
                        for number in range(1, 17)
                    )
                ]
                scan_prior_stream_intent = bool(
                    self.manager.is_streaming and self.manager._physical_streaming
                )
                scan_connection = (
                    int(self.manager.connection_generation),
                    self.manager.connection_identity,
                    self.manager.board,
                )
                self.final_verification = None
                self._restore_unconfirmed = set()
                self.manager._impedance_running = True
                self.manager._impedance_progress_total = len(requested)
                try:
                    for index, channel in enumerate(requested, start=1):
                        self.manager._impedance_active_channel = channel
                        self.manager._impedance_progress_index = index
                        self._restore_unconfirmed.add(channel)
                        result = await self._acquire_locked(
                            channel,
                            connection_generation=int(self.manager.connection_generation),
                            connection_identity=self.manager.connection_identity,
                            board=self.manager.board,
                            scan_prior_stream_intent=scan_prior_stream_intent,
                            restore_stream_each_channel=len(requested) == 1,
                        )
                        if (
                            RADIO_LINK_REDO_REASON in result.blocking_reasons
                            and result.status == "not_evaluable"
                            and not self.manager.recovery_required
                        ):
                            # the radio was reset and the board's settings
                            # restored mid-channel; redo this channel ONCE. The
                            # first attempt's events stay on the record.
                            redo = await self._acquire_locked(
                                channel,
                                connection_generation=int(self.manager.connection_generation),
                                connection_identity=self.manager.connection_identity,
                                board=self.manager.board,
                                scan_prior_stream_intent=scan_prior_stream_intent,
                                restore_stream_each_channel=len(requested) == 1,
                            )
                            redo.events[:0] = list(result.events) + [{
                                "step": "channel_redo_after_radio_link_recovery",
                                "status": "ok",
                                "timestamp": utc_now(),
                                "first_attempt_transaction_id": result.transaction_id,
                            }]
                            redo.warnings.append(RADIO_LINK_REDONE_WARNING)
                            result = redo
                        results.append(result)
                        if result.restoration_status in {"acknowledged", "restored"}:
                            self._restore_unconfirmed.discard(channel)
                        if progress_callback is not None:
                            callback_result = progress_callback(channel, result)
                            if asyncio.iscoroutine(callback_result):
                                await callback_result
                        if self.manager.recovery_required or result.status == "cancelled":
                            break
                finally:
                    # Runs on every exit path: normal end, exception,
                    # cancellation, recovery-required. Shielded so a second
                    # cancellation cannot interrupt the restore/readback.
                    self.final_verification = await self._shielded(
                        self._final_restore_and_verify(
                            final_targets,
                            scan_prior_stream_intent,
                            connection_generation=scan_connection[0],
                            connection_identity=scan_connection[1],
                            board=scan_connection[2],
                        )
                    )
                    # Recorded after any recovery/authority change the
                    # verification made, so the status field reflects this
                    # readback rather than calling it stale.
                    recorder = getattr(self.manager, "record_register_readback", None)
                    readback = self.final_verification.get("readback")
                    if readback is not None and callable(recorder):
                        recorder(readback)
                    self.manager._impedance_running = False
                    self.manager._impedance_active_channel = None
                    self.manager._impedance_progress_index = None
                    self.manager._impedance_progress_total = None
        return results

    async def _call(self, method, *args):
        # Cancelling asyncio.to_thread does not stop its worker thread. The
        # helper prevents rollback from overlapping the unfinished board call.
        return await complete_thread_call(method, *args)

    @staticmethod
    def _event(events: list[dict[str, Any]], step: str, status: str, **details) -> None:
        events.append({"step": step, "status": status, "timestamp": utc_now(), **details})

    async def _stop_physical(self, events: list[dict[str, Any]], step: str = "stop") -> bool:
        """Stop a running stream; return True when a stop was actually issued."""

        stopped = False
        if self.manager._physical_streaming:
            await self._call(self.manager.board.stop_stream)
            self.manager._physical_streaming = False
            stopped = True
        self._event(events, step, "ok")
        return stopped

    async def _await_serial_quiet(self, events: list[dict[str, Any]], step: str) -> None:
        """Wait before a stopped-state command, after stopping a running stream.

        BrainFlow's ``BoardShim`` has no raw serial peek or discard, so on real
        hardware this is ONLY an extra fixed settle and quiet is NOT verified: the
        event status is ``settle_only_unverified``, never ``ok``. Only a board
        object that provides ``drain_serial_input()`` (the test double / emulator)
        can discard pending bytes and prove quiet (status ``ok``, or ``not_quiet``
        if input is still arriving at ``quiet_bound_s``). In the 16-channel scan
        the stream IS started and stopped around every channel's measurement
        window, and session 13 showed residual stream bytes outlast this settle
        (>= 1.5 s) and spoil the first stopped-state reply after every stop; that
        residue is absorbed by ``_absorb_stream_residue`` (a serial RX drain, then one
        read-only ``//`` query that must answer ``$$$``) and, as the last safety net, by the
        bounded retry in ``_command`` that accepts only the exact acknowledgement.
        The command always proceeds -- an acknowledgement is never inferred, and
        lead-off must not be left on by refusing to send the restore.
        """

        interval = float(self.timing.quiet_interval_s)
        if interval <= 0:
            return
        poll = max(float(self.timing.quiet_poll_s), 1e-6)
        bound = max(float(self.timing.quiet_bound_s), interval)
        drain = getattr(self.manager.board, "drain_serial_input", None)
        quiet_for = 0.0
        waited = 0.0
        discarded = 0
        while quiet_for < interval and waited < bound:
            pending = int(await self._call(drain)) if callable(drain) else 0
            if pending > 0:
                discarded += pending
                quiet_for = 0.0
            else:
                quiet_for += poll
            await self.sleep(poll)
            waited += poll
        self._event(
            events,
            step,
            (
                "settle_only_unverified"
                if not callable(drain)
                else "ok" if quiet_for >= interval else "not_quiet"
            ),
            quiet_interval_s=interval,
            waited_s=round(waited, 3),
            discarded_bytes=discarded,
            discard_hook=callable(drain),
        )

    async def _absorb_stream_residue(self, events: list[dict[str, Any]], step: str = "residue_absorbed") -> None:
        """Send one read-only ``//`` board-mode query and DISCARD its reply.

        After a stop that really stopped a stream, residual 0xA0 stream bytes
        stay in the serial input (session 13: >= 1.5 s, until a read consumes
        them) and the first stopped-state reply read ahead of them is lost. This
        sacrificial read consumes that residue so the first real command is
        clean. ``//`` is the firmware's board-mode GET: in OpenBCI_32bit_Library
        v3.1.2 ``processChar`` routes the first ``/`` to
        ``startMultiCharCmdTimer(MULTI_CHAR_CMD_SETTINGS_BOARD_MODE)`` and the
        second ``/`` to ``processIncomingBoardMode``, which only prints
        ``getBoardMode`` and never calls ``setBoardMode`` (that is reached only
        by a digit). It writes no register and changes no board state. Source:
        OpenBCI_32bit_Library v3.1.2, file ``OpenBCI_32bit_Library.cpp``
        (``processChar`` / ``processIncomingBoardMode``); same command Arm uses as
        its ``//`` pre-sync (``BoardManager.query_stopped_cyton_mode``).

        A garbled, contaminated, unparseable or UnicodeDecodeError reply that
        still ends with the ``$$$`` terminator is tolerated: it is not an error
        and not evidence of anything. Fail closed (``RuntimeError``) on: a native
        BrainFlow error exit code, a zero-length reply (``residue_sync_no_reply``),
        any other invocation exception, and non-empty bytes with NO ``$$$``
        terminator after the serial RX drain -- stream residue, not an answer
        (``residue_sync_residue_only``; length and first-16-bytes hex are in the
        event, not in the reason code).

        a zero-length reply is the radio lock. When
        the manager offers ``recover_radio_link`` it is called first; if the
        radio reset and the settings restore succeed this raises
        ``RadioLinkRecoveredRedo`` so ``acquire_channels`` redoes the channel
        once; if not, it fails closed exactly as above.
        """

        started = time.monotonic()
        # drain the serial RX first -- the same clearance the Run-end close
        # path uses (BrainFlowManager._post_stop_serial_rx_clearance: plain empty
        # reads, no transmit, until consecutive reads come back empty). Residue is
        # consumed by READS, so the single `//` below meets a clean line. Evidence
        # only: the `//` that follows stays the gate.
        clearance_fn = getattr(self.manager, "_post_stop_serial_rx_clearance", None)
        if callable(clearance_fn):
            clearance = await self._call(clearance_fn, f"impedance_{step}")
        else:
            try:
                clearance = await self._call(drain_cyton_serial_rx_until_cleared, self.manager.board)
            except Exception as exc:  # noqa: BLE001 -- evidence only
                clearance = {"serial_rx_cleared": False, "error": f"{type(exc).__name__}: {exc}"}
        self._event(
            events, f"rx_clearance_before_{step}",
            "ok" if clearance.get("serial_rx_cleared") else "not_proven",
            serial_rx_cleared=bool(clearance.get("serial_rx_cleared")),
            total_drained_bytes=clearance.get("total_drained_bytes"),
            read_count=clearance.get("read_count"),
        )
        raw_classification = None
        bytes_seen = 0
        raw = b""
        try:
            evidence = await self._call(invoke_raw_config_board, self.manager.board, "//")
        except UnicodeDecodeError as exc:
            # Python-fallback boards decode inside config_board; the residue is
            # exactly what we wanted to consume.
            raw_object = getattr(exc, "object", b"") or b""
            if isinstance(raw_object, (bytes, bytearray)):
                raw = bytes(raw_object).rstrip(b"\x00")
            bytes_seen = len(raw)
            raw_classification = "decode_error_absorbed"
        except Exception as exc:
            self._event(
                events, step, "no_reply", command="//", bytes_seen=0,
                raw_classification="invocation_exception",
                error=f"{type(exc).__name__}: {exc}",
                duration_s=round(time.monotonic() - started, 4),
            )
            raise RuntimeError("residue_sync_no_reply") from exc
        else:
            raw = bytes(evidence.get("raw_response_bytes") or b"")
            bytes_seen = len(raw)
            raw_classification = parse_mode_query_response(evidence).get(
                "acknowledgement_classification"
            )
            if (
                raw_classification == ACK_NATIVE_ERROR
                or not evidence.get("response_length")
                or not raw
            ):
                recover = getattr(self.manager, "recover_radio_link", None)
                silent = raw_classification != ACK_NATIVE_ERROR and not raw
                if silent and callable(recover):
                    # zero bytes after a real stop is the radio lock.
                    # Reset the radio and restore the board's settings, then
                    # make the caller redo this channel's measurement.
                    try:
                        record = await self._call(
                            lambda: recover(
                                f"impedance_{step}",
                                detection={"command": "//", "reply_bytes": 0, "step": step},
                            )
                        )
                    except Exception as exc:
                        self._event(
                            events, step, "no_reply", command="//", bytes_seen=0,
                            raw_classification=raw_classification,
                            radio_link_recovery=getattr(exc, "record", None),
                            error=f"{type(exc).__name__}: {exc}",
                            duration_s=round(time.monotonic() - started, 4),
                        )
                        raise RuntimeError("residue_sync_no_reply") from exc
                    self._event(
                        events, step, "radio_link_recovered", command="//", bytes_seen=0,
                        raw_classification=raw_classification,
                        radio_link_recovery=record,
                        duration_s=round(time.monotonic() - started, 4),
                    )
                    raise RadioLinkRecoveredRedo(RADIO_LINK_REDO_REASON)
                self._event(
                    events, step, "no_reply", command="//", bytes_seen=bytes_seen,
                    raw_classification=raw_classification,
                    duration_s=round(time.monotonic() - started, 4),
                )
                raise RuntimeError("residue_sync_no_reply")
        # a real board answer ends `$$$` (same test as the SD-close probe).
        # Non-empty bytes without it are stream residue, not an answer. No blind
        # re-send: residue after the drain is a named fail-closed.
        if not reply_ends_with_terminator(raw):
            self._event(
                events, step, "no_reply", command="//", bytes_seen=bytes_seen,
                raw_classification="residue_only_no_terminator",
                raw_length=len(raw),
                raw_prefix_hex=raw[:16].hex(),
                duration_s=round(time.monotonic() - started, 4),
            )
            raise RuntimeError("residue_sync_residue_only")
        self._event(
            events, step, "ok", command="//", bytes_seen=bytes_seen,
            raw_classification=raw_classification,
            duration_s=round(time.monotonic() - started, 4),
        )

    async def _start_physical(self, events: list[dict[str, Any]], step: str = "start") -> None:
        if not self.manager._physical_streaming:
            # Set BEFORE the call: if start_stream raises after the board has
            # started, rollback's stop must still be attempted (and fail
            # closed if it errors) rather than be skipped as a no-op.
            self.manager._physical_streaming = True
            await self._call(self.manager.board.start_stream, 45000)
        self._event(events, step, "ok")

    async def _command(self, settings: ADS1299ChannelSettings, events: list[dict[str, Any]], step: str) -> dict:
        if self.manager._physical_streaming:
            raise RuntimeError("Stopped-state board command attempted while streaming")
        responses: dict[str, dict[str, Any]] = {}
        commands = (
            ("channel_settings", settings.settings_command),
            ("lead_off", settings.lead_off_command),
        )
        for frame, command in commands:
            attempts = []
            for attempt in range(1, 3):
                try:
                    # plan C1 (gap G1): every contact-scan board command is logged
                    # (``cyton_port config_board``); the call itself is unchanged.
                    response = await self._call(
                        logged_config_board, self.manager.board, command
                    )
                except UnicodeDecodeError as exc:
                    # BrainFlow decodes Cyton stopped-state replies as UTF-8. A
                    # residual binary stream byte can contaminate that bounded
                    # reply even after stop + buffer drain. Treat that one frame
                    # as missing and retry the same idempotent settings command;
                    # acknowledgement is still mandatory on the retry.
                    raw_object = getattr(exc, "object", b"")
                    recovered = exact_acknowledgement_in_raw(
                        raw_object, settings.selector, frame
                    )
                    classified = classify_stopped_response(
                        recovered,
                        settings.selector,
                        acknowledgement_frame=frame,
                    )
                    offending = raw_object
                    offending_repr = repr(
                        bytes(offending)[max(0, exc.start - 8): exc.end + 8]
                        if isinstance(offending, (bytes, bytearray))
                        else offending
                    )[:200]
                    classified["transport_error"] = {
                        "type": type(exc).__name__,
                        "reason": str(exc),
                        "retryable": True,
                        "offending_bytes": offending_repr,
                    }
                    if classified["classification"] == RESPONSE_ACKNOWLEDGED:
                        classified["transport_error"]["tolerated_exact_acknowledgement"] = True
                    if classified["classification"] == RESPONSE_ACKNOWLEDGED:
                        logger.warning(
                            "Cyton CH%02d %s polluted reply, exact acknowledgement "
                            "recovered, no retry (residual bytes %s)",
                            int(settings.channel),
                            frame,
                            offending_repr,
                        )
                    else:
                        logger.warning(
                            "Cyton CH%02d %s acknowledgement contained a residual "
                            "binary byte %s; bounded retry %d of 2",
                            int(settings.channel),
                            frame,
                            offending_repr,
                            attempt,
                        )
                else:
                    classified = classify_stopped_response(
                        response,
                        settings.selector,
                        acknowledgement_frame=frame,
                    )
                attempts.append(classified)
                if classified["classification"] not in {
                    RESPONSE_AMBIGUOUS,
                    RESPONSE_MISSING,
                }:
                    break
            classified = dict(classified) | {"attempts": attempts}
            responses[frame] = classified
            if classified["classification"] != RESPONSE_ACKNOWLEDGED:
                break
        classifications = [item["classification"] for item in responses.values()]
        status = (
            RESPONSE_ACKNOWLEDGED
            if len(responses) == 2 and all(item == RESPONSE_ACKNOWLEDGED for item in classifications)
            else next((item for item in classifications if item != RESPONSE_ACKNOWLEDGED), RESPONSE_MISSING)
        )
        result = {
            "classification": status,
            "responses": responses,
            "acknowledgement_frames": [
                frame
                for frame, item in responses.items()
                if item["classification"] == RESPONSE_ACKNOWLEDGED
            ],
            "claim": (
                "both stopped-state firmware commands independently acknowledged"
                if status == RESPONSE_ACKNOWLEDGED
                else "no complete settings-pair acknowledgement claimed"
            ),
        }
        frame_attempts = [item.get("attempts") or [] for item in responses.values()]
        self._event(
            events,
            step,
            status,
            commands=[command for _frame, command in commands],
            acknowledgement_frames=result["acknowledgement_frames"],
            # Transport evidence for EVERY stopped-state command, kept on the
            # event so a later rollback response cannot replace it.
            attempt_count=sum(len(item) for item in frame_attempts),
            polluted_replies=sum(
                1 for item in frame_attempts for a in item if a.get("transport_error")
            ),
            retries=sum(max(0, len(item) - 1) for item in frame_attempts),
        )
        return result

    async def _clean_boundary(self, events: list[dict[str, Any]], step: str) -> None:
        await self._call(self.manager.board.get_board_data)
        self._event(events, step, "ok")

    async def _disable_prior_sources(self, events: list[dict[str, Any]]) -> None:
        for active in self.manager.configuration_authority.active_lead_off():
            disabled = active.with_generation(
                self.manager.configuration_authority.generation + 1,
                "impedance_prior_source_disable",
                lead_off_p=False,
                lead_off_n=False,
            )
            response = await self._command(disabled, events, "prior_lead_off_disable")
            if response["classification"] != RESPONSE_ACKNOWLEDGED:
                self.manager.configuration_authority.mark_channel_unknown(
                    active.channel, "Previous lead-off disable was not acknowledged"
                )
                raise RuntimeError("Previous lead-off disable was not acknowledged")
            self.manager.configuration_authority.apply_acknowledged(disabled)
            await self.sleep(self.timing.post_prior_disable_s)

    async def _collect(self, channel: int, events: list[dict[str, Any]]) -> tuple[np.ndarray, int]:
        started = asyncio.get_running_loop().time()
        await self.sleep(self.timing.active_interval_s)
        deadline = asyncio.get_running_loop().time() + self.timing.inventory_timeout_s
        count = int(await self._call(self.manager.board.get_board_data_count))
        count_after_active_interval = count
        maximum_observed_count = count
        while count < REQUIRED_ACTIVE_ROWS and asyncio.get_running_loop().time() < deadline:
            await self.sleep(self.timing.inventory_poll_s)
            count = int(await self._call(self.manager.board.get_board_data_count))
            maximum_observed_count = max(maximum_observed_count, count)
        data = np.asarray(await self._call(self.manager.board.get_board_data), dtype=np.float64)
        actual = int(data.shape[1]) if data.ndim == 2 else 0
        elapsed_s = round(asyncio.get_running_loop().time() - started, 3)
        self._event(
            events,
            "collect",
            "ok" if actual >= REQUIRED_ACTIVE_ROWS else "insufficient",
            rows=actual,
            required_rows=REQUIRED_ACTIVE_ROWS,
            rows_after_active_interval=count_after_active_interval,
            maximum_observed_rows=maximum_observed_count,
            elapsed_s=elapsed_s,
        )
        if actual < REQUIRED_ACTIVE_ROWS:
            logger.warning(
                "CH%02d impedance sample inventory insufficient: fetched=%d required=%d "
                "after_active_interval=%d maximum_observed=%d elapsed=%.3fs",
                int(channel),
                actual,
                REQUIRED_ACTIVE_ROWS,
                count_after_active_interval,
                maximum_observed_count,
                elapsed_s,
            )
        return data, actual

    async def _rollback(
        self,
        snapshot: ADS1299ChannelSettings | None,
        events: list[dict[str, Any]],
        prior_stream_intent: bool,
        *,
        connection_generation: int,
        connection_identity: str | None,
        board,
    ) -> tuple[str, dict[str, Any] | None, bool]:
        response = None
        restored = False
        if not self._connection_matches(connection_generation, connection_identity, board):
            self.manager.require_configuration_recovery(
                "Connection changed during impedance transaction; restoration was not attempted"
            )
            self._event(events, "rollback_connection", "changed")
            return "restoration_failed", response, False
        try:
            stopped_now = await self._stop_physical(events, "rollback_stop")
        except Exception as exc:
            # Fail closed (rollback gap) a board that may still be
            # streaming is never sent a configuration command. No restore is
            # attempted; the channel is unknown and recovery is required.
            self._event(events, "rollback_stop", "failed", error=str(exc))
            if snapshot is not None:
                self.manager.configuration_authority.mark_channel_unknown(
                    snapshot.channel, "Rollback stop failed; restoration not sent"
                )
            self.manager.require_configuration_recovery(
                "Impedance rollback stop failed; restoration not sent"
            )
            return "restoration_failed", response, False
        try:
            await self.sleep(self.timing.post_stop_s)
            if stopped_now:
                await self._await_serial_quiet(events, "rollback_serial_quiet")
            # The drain only empties BrainFlow's ring buffer; the protection
            # against a residual stream byte is the post_stop_s settle and the
            # serial quiet guard above.
            await self._clean_boundary(events, "rollback_pre_restore_clean_boundary")
        except Exception as exc:
            # Never send a command into an undrained stopped-state tail.
            self._event(events, "rollback_pre_restore_clean_boundary", "failed", error=str(exc))
            if snapshot is not None:
                self.manager.configuration_authority.mark_channel_unknown(
                    snapshot.channel, "Rollback settle/drain failed; restoration not sent"
                )
            self.manager.require_configuration_recovery("Impedance restoration failed")
            return "restoration_failed", response, False
        if snapshot is not None:
            try:
                response = await self._command(snapshot, events, "rollback_restore")
                if response["classification"] == RESPONSE_ACKNOWLEDGED:
                    self.manager.configuration_authority.apply_acknowledged(snapshot)
                    restored = True
                else:
                    self.manager.configuration_authority.mark_channel_unknown(
                        snapshot.channel, "Rollback restoration was not acknowledged"
                    )
            except Exception as exc:
                self._event(events, "rollback_restore", "failed", error=str(exc))
                self.manager.configuration_authority.mark_channel_unknown(
                    snapshot.channel, "Rollback restoration failed"
                )
        if not restored:
            self.manager.require_configuration_recovery("Impedance restoration failed")
            return "restoration_failed", response, False
        try:
            await self.sleep(self.timing.post_restoration_s)
            await self._clean_boundary(events, "rollback_clean_boundary")
            if prior_stream_intent:
                await self._start_physical(events, "rollback_restore_stream_intent")
            return "restored", response, bool(not prior_stream_intent or self.manager._physical_streaming)
        except Exception as exc:
            self._event(events, "rollback_restore_stream_intent", "failed", error=str(exc))
            self.manager.require_configuration_recovery("Prior stream intent could not be restored")
            return "restoration_failed", response, False

    def _connection_matches(
        self,
        generation: int,
        identity: str | None,
        board,
    ) -> bool:
        return (
            int(self.manager.connection_generation) == int(generation)
            and self.manager.connection_identity == identity
            and self.manager.board is board
        )

    def _require_connection(
        self,
        generation: int,
        identity: str | None,
        board,
    ) -> None:
        if not self._connection_matches(generation, identity, board):
            raise RuntimeError("connection_changed")

    @staticmethod
    async def _shielded(coroutine, *, reraise_cancel: bool = False):
        """Run ``coroutine`` to completion even if the caller is cancelled.

        With ``reraise_cancel`` a cancellation that arrived meanwhile is
        re-raised once the work has finished, so the caller still stops (EEG
        Off must not let a scan go on to drive lead-off current into the next
        channel) after the shielded restore completed.
        """

        task = asyncio.create_task(coroutine)
        cancelled = False
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                cancelled = True
                continue
        if cancelled and reraise_cancel:
            task.result()  # surface a real failure first
            raise asyncio.CancelledError()
        return task.result()

    @staticmethod
    def _channels_to_reassert(
        mismatches: list[str], by_channel: dict[int, ADS1299ChannelSettings]
    ) -> set[int]:
        """Map readback mismatch strings to the channels to re-send.

        A per-ADS SRB1 mismatch is repaired by re-sending the highest channel
        on that ADS (the one whose write owns the shared switch, as in the old
        full sweep). Any unrecognised mismatch re-sends every channel.
        A global-register mismatch (CONFIG1-4, LOFF) maps to no
        channel: no ``x``/``z`` command writes those registers, so a re-send
        cannot repair it and the readback fails closed on it.
        """

        channels: set[int] = set()
        for text in mismatches:
            if is_global_register_mismatch(text):
                continue
            head = text.split(":", 1)[0]
            if head.startswith("CH") and head[2:].isdigit() and int(head[2:]) in by_channel:
                channels.add(int(head[2:]))
            elif head == "board ADS":
                channels.add(max(c for c in by_channel if c <= 8) if any(c <= 8 for c in by_channel) else 0)
            elif head == "daisy ADS":
                channels.add(max(c for c in by_channel if c > 8) if any(c > 8 for c in by_channel) else 0)
            else:
                return set(by_channel)
        channels.discard(0)
        return channels

    async def _final_restore_and_verify(
        self,
        targets: list[ADS1299ChannelSettings],
        prior_stream_intent: bool,
        *,
        connection_generation: int,
        connection_identity: str | None,
        board,
    ) -> dict[str, Any]:
        """Restore every channel with lead-off off, then prove it by readback.

        Returns ``status == "verified"`` only when the ``?`` register dump
        parses and every channel matches its target with no lead-off P/N
        sensing bit set. Anything else is a named failure that marks the
        board configuration recovery-required; it never reports complete.
        """

        events: list[dict[str, Any]] = []
        result: dict[str, Any] = {
            "status": "failed",
            "failure": None,
            "detail": None,
            "restore_acknowledgements": {},
            "unacknowledged_restore_channels": [],
            "reasserted_channels": [],
            "readback_passes": 0,
            "readback_attempts_total": 0,
            "readback_unparsed_attempts": 0,
            "readback": None,
            "mismatches": [],
            "lead_off": lead_off_state(None),
            "prior_stream_intent": prior_stream_intent,
            "prior_stream_restored": False,
            "events": events,
        }

        def fail(failure: str, detail: str) -> dict[str, Any]:
            result["status"] = "failed"
            result["failure"] = failure
            result["detail"] = detail
            reason = f"Post-impedance lead-off verification failed ({failure}): {detail}"
            if failure == "register_readback_mismatch" and has_global_register_mismatch(
                result.get("mismatches") or []
            ):
                # a global register cannot be fixed by recovery's re-send.
                reason = f"{reason}. {GLOBAL_REGISTER_POWER_CYCLE_ADVICE}"
            earlier = (
                getattr(self.manager, "recovery_reason", None)
                if self.manager.recovery_required
                else None
            )
            self.manager.require_configuration_recovery(
                f"{earlier}; {reason}" if earlier else reason
            )
            self._event(events, "final_verification", "failed", failure=failure)
            return result

        if not self._connection_matches(connection_generation, connection_identity, board):
            return fail(
                "connection_changed",
                "connection changed during the impedance scan; final restore and readback not attempted",
            )
        try:
            stopped_now = await self._stop_physical(events, "final_stop")
            await self.sleep(self.timing.post_stop_s)
            if stopped_now:
                await self._await_serial_quiet(events, "final_serial_quiet")
            await self._clean_boundary(events, "final_clean_boundary")
        except Exception as exc:
            return fail("final_stop_failed", f"{type(exc).__name__}: {exc}")
        # Readback first: every per-channel transaction already restored its
        # channel to the pre-scan snapshot with lead-off off and continued only
        # on acknowledgement, so the registers are normally already correct.
        # Settings are re-sent only to channels whose per-channel restore was
        # not acknowledged, or whose registers do not match; the result is then
        # read back again and verified against every target. Verification is
        # unchanged and fail-closed.
        by_channel = {settings.channel: settings for settings in targets}
        pending = {
            channel for channel in getattr(self, "_restore_unconfirmed", set())
            if channel in by_channel
        }
        reasserted: set[int] = set()

        async def resend(channels: set[int]) -> dict[str, Any] | None:
            # Re-sending any channel rewrites its ADS's shared SRB1 bit, so the
            # ADS's highest channel (the SRB1 owner checked by the readback) is
            # always sent too, last.
            expanded = set(channels)
            for group in ([c for c in by_channel if c <= 8], [c for c in by_channel if c > 8]):
                if group and expanded & set(group):
                    expanded.add(max(group))
            reasserted.update(expanded)
            result["reasserted_channels"] = sorted(reasserted)
            for channel in sorted(expanded):
                name = f"CH{channel:02d}"
                if not self._connection_matches(connection_generation, connection_identity, board):
                    return fail("connection_changed", f"connection changed before {name} final restore")
                try:
                    response = await self._command(by_channel[channel], events, f"final_restore_{name}")
                    classification = response["classification"]
                except Exception as exc:
                    classification = f"transport_exception: {type(exc).__name__}: {exc}"
                result["restore_acknowledgements"][name] = classification
                if (
                    classification != RESPONSE_ACKNOWLEDGED
                    and channel not in result["unacknowledged_restore_channels"]
                ):
                    result["unacknowledged_restore_channels"].append(channel)
            await self.sleep(self.timing.post_restoration_s)
            return None

        # Unconfirmed channels are restored BEFORE any readback so a failing
        # `?` can never leave a channel in active lead-off mode.
        if pending:
            failed = await resend(pending)
            if failed is not None:
                return failed
        passes = 0
        while True:
            try:
                if not self._connection_matches(connection_generation, connection_identity, board):
                    return fail("connection_changed", "connection changed before register readback")
                # plan C1: settle, then drain, after the x/z writes and before the
                # `?` (a late fragment lands in the drain as evidence); text after
                # the dump -> settle, drain, re-read once (pm339 Q4).
                settle_s = float(self.timing.register_settle_s)
                await self.sleep(settle_s)
                drained = await self._call(
                    lambda: settle_and_drain(board, sleep_fn=lambda _s: None, settle_s=0.0)
                )
                drained["settle_s"] = settle_s
                self._event(
                    events, "settle_and_drain_before_readback",
                    "ok" if drained.get("serial_rx_cleared") else "not_proven",
                    **{k: drained.get(k) for k in ("settle_s", "total_drained_bytes", "drained_hex")},
                )
                readback = await self._call(
                    lambda: query_registers_checked(
                        board, sleep_fn=time.sleep, settle_s=float(self.timing.register_settle_s)
                    )
                )
            except Exception as exc:
                readback = None
                result["readback"] = {"status": "unknown", "error": f"{type(exc).__name__}: {exc}"}
            else:
                result["readback"] = readback
            passes += 1
            result["readback_passes"] = passes
            for _attempt in (readback or {}).get("attempts") or []:
                result["readback_attempts_total"] += 1
                if _attempt.get("status") != "parsed":
                    result["readback_unparsed_attempts"] += 1
            result["lead_off"] = lead_off_state(readback)
            self._event(
                events,
                "final_register_readback",
                "parsed" if readback and readback.get("status") == "parsed" else "unknown",
            )
            if not readback or readback.get("status") != "parsed":
                return fail(
                    "register_readback_unavailable",
                    (readback or result["readback"] or {}).get("error") or "register readback did not parse",
                )
            if trailing_reply_persisted(readback):
                # pm339 Q4: refuse the next start with the power-cycle steps. The
                # scan's own verification is still judged on the registers below
                # (a refusal to start, not a data rule).
                result["trailing_reply"] = readback.get("trailing_reply")
                earlier = (
                    getattr(self.manager, "recovery_reason", None)
                    if self.manager.recovery_required
                    else None
                )
                self.manager.require_configuration_recovery(
                    f"{earlier}; {TRAILING_REPLY_MESSAGE}" if earlier else TRAILING_REPLY_MESSAGE
                )
            mismatches = expected_mismatches(readback["parsed"], targets)
            result["mismatches"] = mismatches
            if passes > 1:
                break
            mismatched = self._channels_to_reassert(mismatches, by_channel)
            if not mismatched:
                break
            failed = await resend(mismatched)
            if failed is not None:
                return failed
        if mismatches:
            return fail("register_readback_mismatch", operator_mismatch_detail(mismatches, channel_limit=8))
        result["status"] = "verified"
        self._event(events, "final_verification", "verified")
        if self.manager.recovery_required:
            # A per-channel transaction already required recovery. The
            # registers are proven normal with lead-off off, but recovery is
            # still cleared only by the existing explicit mechanism, and the
            # stream is not restarted (same rule as the per-channel rollback).
            return result
        self.manager.configuration_authority.establish(
            targets,
            source="post-impedance restore verified by ADS1299 register readback",
        )
        try:
            if prior_stream_intent:
                await self._start_physical(events, "final_restore_stream_intent")
            result["prior_stream_restored"] = bool(
                not prior_stream_intent or self.manager._physical_streaming
            )
        except Exception as exc:
            return fail("stream_restart_failed", f"{type(exc).__name__}: {exc}")
        return result

    async def _rollback_after_cancellation(self, *args, **kwargs):
        rollback = asyncio.create_task(self._rollback(*args, **kwargs))
        while not rollback.done():
            try:
                await asyncio.shield(rollback)
            except asyncio.CancelledError:
                continue
        return rollback.result()

    async def _acquire_locked(
        self,
        channel: int,
        *,
        connection_generation: int,
        connection_identity: str | None,
        board,
        scan_prior_stream_intent: bool | None = None,
        restore_stream_each_channel: bool = True,
    ) -> CytonImpedanceAcquisition:
        """Run one channel's transaction.

        ``restore_stream_each_channel=False`` is the multi-channel scan mode: the
        stream still runs for this channel's measurement window (start ->
        collect -> stop_after_collect) but is left STOPPED afterwards; the one
        restore of ``scan_prior_stream_intent`` happens in
        ``_final_restore_and_verify``. Single-channel calls keep the per-channel
        restore.
        """

        transaction_id = str(uuid.uuid4())
        events: list[dict[str, Any]] = []
        reasons: list[str] = []
        warnings: list[str] = []
        if scan_prior_stream_intent is None:
            prior_stream_intent = bool(self.manager.is_streaming and self.manager._physical_streaming)
        else:
            prior_stream_intent = bool(scan_prior_stream_intent)
        defer_stream_restore = bool(prior_stream_intent and not restore_stream_each_channel)
        snapshot = self.manager.configuration_authority.snapshot(channel)
        active = impedance_active_settings_for_method(
            snapshot,
            generation=self.manager.configuration_authority.generation + 1,
            method_id=self.method_id,
        )
        active_response = None
        restore_response = None
        inline_restore_response = None
        rollback_response = None
        data = None
        sample_count = 0
        restoration_status = "not_attempted"
        prior_stream_restored = False
        stream_restore = "failed"
        status = "transaction_failed"
        self._event(events, "lock", "ok", transaction_id=transaction_id)
        try:
            if connection_generation <= 0:
                raise RuntimeError("Connection generation is unavailable")
            self._require_connection(connection_generation, connection_identity, board)
            self._event(events, "validate", "ok", connection_generation=connection_generation)
            stopped_now = await self._stop_physical(events)
            self._require_connection(connection_generation, connection_identity, board)
            await self.sleep(self.timing.post_stop_s)
            if stopped_now:
                await self._await_serial_quiet(events, "serial_quiet")
                await self._absorb_stream_residue(events)
            await self._clean_boundary(events, "clean_boundary")
            self._require_connection(connection_generation, connection_identity, board)
            await self._disable_prior_sources(events)
            active_response = await self._command(active, events, "active_command")
            self._require_connection(connection_generation, connection_identity, board)
            if active_response["classification"] != RESPONSE_ACKNOWLEDGED:
                reasons.append(f"active_command_{active_response['classification']}")
                self.manager.configuration_authority.mark_channel_unknown(
                    channel, "Active impedance command was not acknowledged"
                )
                raise RuntimeError(reasons[-1])
            self.manager.configuration_authority.apply_acknowledged(active)
            await self._start_physical(events)
            data, sample_count = await self._collect(channel, events)
            stopped_now = await self._stop_physical(events, "stop_after_collect")
            self._require_connection(connection_generation, connection_identity, board)
            if sample_count < REQUIRED_ACTIVE_ROWS:
                reasons.append("not_evaluable_sample_count")
                raise RuntimeError(reasons[-1])
            # Same stop -> settle -> quiet -> drain boundary as the active path: a
            # residual stream byte must not reach the firmware as a command
            # character or ahead of its reply (session 8, CH11).
            await self.sleep(self.timing.post_stop_s)
            if stopped_now:
                await self._await_serial_quiet(events, "serial_quiet_after_collect")
                await self._absorb_stream_residue(events, "residue_absorbed_after_collect")
            # Drain only empties BrainFlow's ring buffer; the post_stop_s settle
            # above is the protection against a residual stream byte.
            await self._clean_boundary(events, "pre_restore_clean_boundary")
            self._require_connection(connection_generation, connection_identity, board)
            restore_response = await self._command(snapshot, events, "disable_restore")
            inline_restore_response = restore_response
            self._require_connection(connection_generation, connection_identity, board)
            if restore_response["classification"] != RESPONSE_ACKNOWLEDGED:
                reasons.extend(("disable_failed", "restoration_failed"))
                self.manager.configuration_authority.mark_channel_unknown(
                    channel, "Lead-off disable/restoration was not acknowledged"
                )
                raise RuntimeError("restoration_failed")
            self.manager.configuration_authority.apply_acknowledged(snapshot)
            restoration_status = "acknowledged"
            await self.sleep(self.timing.post_restoration_s)
            await self._clean_boundary(events, "post_restore_clean_boundary")
            if defer_stream_restore:
                # Multi-channel scan: stream stays stopped; restored once at scan end.
                self._event(events, "stream_restore_deferred_to_scan_end", "ok")
                self._require_connection(connection_generation, connection_identity, board)
                prior_stream_restored = True
                stream_restore = "deferred_to_scan_end"
            else:
                if prior_stream_intent:
                    await self._start_physical(events, "restore_stream_intent")
                self._require_connection(connection_generation, connection_identity, board)
                prior_stream_restored = bool(not prior_stream_intent or self.manager._physical_streaming)
                stream_restore = "restored" if prior_stream_intent else "not_required"
            if not prior_stream_restored:
                reasons.append("restoration_failed")
                raise RuntimeError(reasons[-1])
            status = "acquired"
        except asyncio.CancelledError:
            reasons.append("cancelled")
            inline_restore_response = restore_response
            restoration_status, restore_response, prior_stream_restored = await self._rollback_after_cancellation(
                snapshot,
                events,
                prior_stream_intent and not defer_stream_restore,
                connection_generation=connection_generation,
                connection_identity=connection_identity,
                board=board,
            )
            rollback_response = restore_response
            status = "cancelled"
        except Exception as exc:
            if not reasons:
                reasons.append(str(exc) or "transaction_failed")
            if restoration_status != "acknowledged":
                inline_restore_response = restore_response
                restoration_status, restore_response, prior_stream_restored = await self._shielded(
                    self._rollback(
                        snapshot,
                        events,
                        prior_stream_intent and not defer_stream_restore,
                        connection_generation=connection_generation,
                        connection_identity=connection_identity,
                        board=board,
                    ),
                    reraise_cancel=True,
                )
                rollback_response = restore_response
            if self.manager.recovery_required:
                status = "recovery_required"
                if "restoration_failed" not in reasons:
                    reasons.append("restoration_failed")
            else:
                status = "not_evaluable"
        finally:
            self._event(events, "unlock", "ok")
        return CytonImpedanceAcquisition(
            transaction_id=transaction_id,
            channel=channel,
            selector=snapshot.selector,
            connection_generation=connection_generation,
            status=status,
            blocking_reasons=list(dict.fromkeys(reasons)),
            warnings=warnings,
            events=events,
            configuration_snapshot=snapshot.to_dict(),
            active_command=active.compound_command,
            active_response=active_response,
            disable_restore_command=snapshot.compound_command,
            disable_restore_response=restore_response,
            prior_stream_intent=prior_stream_intent,
            prior_stream_restored=prior_stream_restored,
            stream_restore=(
                stream_restore
                if status == "acquired"
                else "failed" if not prior_stream_restored
                else "deferred_to_scan_end" if defer_stream_restore
                else "restored" if prior_stream_intent
                else "not_required"
            ),
            restoration_status=restoration_status,
            rollback_restore_response=rollback_response,
            inline_disable_restore_response=inline_restore_response,
            active_sample_count=sample_count,
            board_data=data,
            method_id=self.method_id,
        )


__all__ = [
    "ACTIVE_INTERVAL_S",
    "RADIO_LINK_REDO_REASON",
    "RADIO_LINK_REDONE_WARNING",
    "RadioLinkRecoveredRedo",
    "CytonImpedanceAcquisition",
    "CytonImpedanceTransaction",
    "REQUIRED_ACTIVE_ROWS",
    "REQUIRED_ESTIMATOR_ROWS",
    "REQUIRED_SAMPLE_RATE_HZ",
    "TransactionTiming",
    "classify_stopped_response",
    "complete_thread_call",
    "estimated_impedance_duration_s",
]
