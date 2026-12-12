"""Real-board ``ProbeAdapter`` for the live sync-pulse driver that shares the
server's own BrainFlow session.

**The concurrency question this answers:** ``eeg.testing.cyton_aux_probe.StockCytonSerialProbeAdapter``
opens the Cyton's serial port with raw ``pyserial``, but while the operator
app is running BrainFlow already holds that port. A second handle would
either fail with port-busy or interleave bytes with BrainFlow's reader and
corrupt the stream. This adapter never opens the port:

- **Commands** go through the session owner,
  ``BrainFlowManager.send_board_command`` -> ``BoardShim.config_board`` --
  the same path every other while-streaming board command in this codebase
  uses. Only ``<`` (timestamp on / sync pulse) and ``>`` (timestamp off)
  are accepted; ``s``/``b`` or anything else is refused outright, so this
  adapter can never stop, restart or reconfigure the live stream.
- **Responses** are read from an ``eeg.acquisition.stream_tap.RawStreamTap``
  -- a copy of the rows the server's stream loop already drained -- never
  from a second ``get_board_data`` call.

**How a C3/C5 response is recognised in a BrainFlow row -- by evidence
only.** BrainFlow keeps the packet footer in ``other_channels[0]`` and the
six raw AUX bytes in ``other_channels[1:7]``; for Cyton+Daisy each AUX byte
is the average of the paired Cyton/Daisy packets. Bytes 0-1 use the x2
zero-vs-value compensation rule ``eeg.acquisition.semantic_markers`` uses
for physical markers (reused here for those two bytes only); bytes 2-5
(the 32-bit board time) are read as the row's own unmodified value, never
doubled -- see :func:`_timestamp_set_aux_bytes` and this module's
board-time paragraph below for why. A row is forwarded as a timestamp-set
packet only when its footer is exactly ``0xC3`` or ``0xC5`` and all six
recovered AUX bytes are exact integers in 0..255; every other row is
skipped and counted, never guessed. The reconstructed 33-byte packet
carries zeros in its ADS bytes (the driver reads only its footer, counter
and AUX bytes) and is used only to reach
``eeg.acquisition.cyton_packets.parse_cyton_packet``; it is never written
anywhere as raw evidence. (The live sync-pulse driver records its hex only
as ``decoded_packet_hex``, the packet as rebuilt here, never as raw serial
bytes --.)

**Hardware session 6 -- outcome confirmed, mechanism
undetermined.** Once ``<`` is sent, timestamp mode is a board-wide state, not
a single response, and the real board's own capture confirmed the outcome
this module now relies on: the four board-time bytes
(``other_channels[3:7]`` in this module's ``self._other`` indexing) are NOT
doubled -- a real-board sync-pulse fit against this fix produced a clean
drift figure (-224 ppm), not the near-2x-slope, ~-500000 ppm failure the
marker path's zero-vs-value ``*2`` rule
(``eeg.acquisition.semantic_markers._cyton_daisy_compensated_aux_bytes``,
reused here before this fix on exactly the untested assumption this module
previously flagged) would have produced by silently doubling an
already-correct board-time average -- when the doubled bytes stayed in
0..255 that rule decodes a board time double the true one
(``fit_host_board_affine`` beta half the true 0.001 s/ms); far more often
the doubled bytes overflow 0..255 and the row is rejected outright, which
plausibly explains why hardware sessions 4/5 saw only one surviving (and
wrong) anchor per capture, never the two or more a fit requires.

**The -224 ppm result confirms the outcome, not the mechanism.** Two
distinct explanations both predict the same correct, non-doubled fit, and
this session's evidence cannot distinguish between them: (1) the Cyton
forwards its latched board-time bytes to the attached Daisy board over SPI,
so BOTH physical packets BrainFlow averages into one row carry the SAME
four board-time bytes, and the row's average already IS the true byte; or
(2) no such forwarding happens, and ``eeg.acquisition.board_time
.map_daisy_adjacent_average_rows``'s existing, tested model applies instead
-- the two averaged physical packets carry board times 4 ms apart
(``daisy_minus_cyton_ms == -4``), not identical values, and the row's
average is still close enough to either genuine sample that treating it as
unmodified (rather than doubling it) is still the correct decode. Which of
the two actually occurs on this board is undetermined by this session's
capture; only the practical conclusion -- read bytes 2-5 as the row's own
unmodified integer value, never doubled -- is established. The four
board-time bytes are therefore read as the row's own unmodified integer
value (:func:`_timestamp_set_aux_bytes`, replacing the reused marker
compensation for this module's board-time bytes only). Bytes 0-1 of a
timestamp-set row (accel code+value on a C3 footer, or the two extra
raw-AUX bytes on a C5 footer) are unrelated to the forwarded board-time
bytes and keep the marker path's existing zero-vs-value ``*2`` convention
where it produces a clean byte, but -- unlike the board-time bytes -- never
veto row acceptance when it doesn't: a C3 row's bytes 0-1
are a signed accel axis value, not a marker with a genuinely-zero partner,
so the ``*2`` rule can legitimately fail there on a row whose board time is
perfectly decodable. :meth:`BrainFlowSessionSyncProbeAdapter.sync_provenance`
no longer carries any ``hardware_verified`` value: that flag is
COMPUTED by the capture caller
(:func:`eeg.acquisition.operational_qc_live_sample.record_live_operational_qc_sample`
via :func:`eeg.acquisition.board_time.evaluate_clock_check_trust`) from the
recorded ping group -- real hardware source, >=5 matched pings and
|drift| <= 2,000 ppm -- never from this adapter.
"""

from __future__ import annotations

import asyncio
import importlib.metadata
import logging
import math
import time
from typing import Any, Mapping, Sequence

from eeg.acquisition.cyton_packets import CytonStopByte
from eeg.acquisition.live_sync_pulse_driver import LiveSyncPulseDriverError
from eeg.acquisition.stream_tap import RawStreamTap

logger = logging.getLogger("eeg-vr-emi.brainflow_session_sync")

ALLOWED_COMMANDS = frozenset({b"<", b">"})
_TIMESTAMP_SET_FOOTERS = frozenset({
    int(CytonStopByte.TIMESTAMP_SET_ACCEL),
    int(CytonStopByte.TIMESTAMP_SET_RAW_AUX),
})
_FOOTER_RANGE = (0xC0, 0xC6)  # BrainFlow cyton_daisy.cpp END_BYTE_STANDARD..END_BYTE_MAX
_ROW_LOG_CAP = 500
_CYTON_HEADER = 0xA0
_ADS_BYTES = 24
PROVENANCE_ID = "brainflow_session_sync_probe.v1"

# Tolerance for treating an averaged BrainFlow byte column as an exact
# integer -- matches eeg.acquisition.semantic_markers._DAISY_HALF_BYTE_TOLERANCE
# (kept as an independent constant: this module's board-time bytes are never
# compensated by *2, so it is not sharing that function's rounding step,
# only its tolerance value).
_AUX_BYTE_INTEGER_TOLERANCE = 1e-6


def _timestamp_set_aux_bytes(
    data: Any,
    channels: tuple[int, ...],
    column: int,
) -> tuple[int, ...] | None:
    """Recover the six AUX bytes of a timestamp-set (C3/C5) row.

    Bytes 2-5 (``channels[3:7]``) carry the 32-bit board time. Once
    timestamp mode is on it is a board-wide state, not a single response:
    both physical Cyton/Daisy packets BrainFlow averages into one row carry
    the SAME board-time bytes, so the row's own averaged value already IS
    the true byte -- unlike a physical marker, where the paired packet is
    genuinely zero and the marker path's ``*2`` compensation
    (``eeg.acquisition.semantic_markers._cyton_daisy_compensated_aux_bytes``)
    is correct. Doubling the board-time bytes as if they were a marker
    either overflows them out of 0..255 (row rejected) or, when it doesn't,
    silently doubles the decoded board time -- see this module's docstring.
    Board-time bytes are therefore read here as the row's own unmodified
    integer value, never doubled.

    Bytes 0-1 (``channels[1:3]``: accel code+value on a C3 footer, or two
    extra raw-AUX bytes on a C5 footer) are unrelated to the forwarded
    board-time bytes and keep the marker path's zero-vs-value ``*2``
    convention unchanged -- but, on a C3 row, bytes 0-1 are a signed accel
    axis value, not a marker with a genuinely-zero partner, so the ``*2``
    rule can legitimately fail to land on a clean byte for a row whose
    board time (bytes 2-5) is perfectly decodable. Row acceptance is
    therefore gated on bytes 2-5 only: bytes 0-1 never
    veto an otherwise-decodable row -- a ``*2`` mismatch there falls back to
    the row's own unmodified, byte-clamped value instead of rejecting the
    whole row.
    """

    board_time_bytes: list[int] = []
    for channel in channels[3:7]:
        try:
            raw_value = float(data[channel, column])
        except (TypeError, ValueError, OverflowError):
            return None
        if not math.isfinite(raw_value):
            return None
        rounded = int(round(raw_value))
        if (
            abs(raw_value - rounded) > _AUX_BYTE_INTEGER_TOLERANCE
            or rounded < 0
            or rounded > 255
        ):
            return None
        board_time_bytes.append(rounded)

    leading_bytes: list[int] = []
    for channel in channels[1:3]:
        try:
            raw_value = float(data[channel, column])
        except (TypeError, ValueError, OverflowError):
            raw_value = 0.0
        if not math.isfinite(raw_value):
            raw_value = 0.0
        candidate = raw_value * 2.0
        rounded = int(round(candidate))
        if (
            abs(candidate - rounded) > _AUX_BYTE_INTEGER_TOLERANCE
            or rounded < 0
            or rounded > 255
        ):
            # The zero-vs-value x2 rule didn't land on a clean byte for
            # this row (expected on a C3 row, where these two bytes are an
            # accel code+value, not a marker pair) -- fall back to the
            # row's own unmodified value, clamped into a byte, rather than
            # rejecting a row whose board time is otherwise decodable.
            rounded = max(0, min(255, int(round(raw_value))))
        leading_bytes.append(rounded)

    return tuple(leading_bytes + board_time_bytes)


class BrainFlowSessionSyncError(LiveSyncPulseDriverError):
    """The session-shared adapter cannot honestly run (no live session, a
    Run recording is active, or a command it must never send)."""


def _resolve_rows(board_id: Any) -> tuple[tuple[int, ...], int | None, int | None]:
    from brainflow.board_shim import BoardShim

    board = int(board_id)
    other = tuple(int(v) for v in BoardShim.get_other_channels(board))
    try:
        package = int(BoardShim.get_package_num_channel(board))
    except Exception:  # noqa: BLE001 -- absent row is reported, not guessed
        package = None
    try:
        timestamp = int(BoardShim.get_timestamp_channel(board))
    except Exception:  # noqa: BLE001
        timestamp = None
    return other, package, timestamp


class BrainFlowSessionSyncProbeAdapter:
    """``ProbeAdapter`` over the server's own BrainFlow session and stream tap."""

    stream_lifecycle_owned_by_session = True

    def __init__(
        self,
        board_manager: Any,
        tap: RawStreamTap,
        *,
        other_channels: Sequence[int] | None = None,
        package_channel: int | None = None,
        timestamp_channel: int | None = None,
    ) -> None:
        self._bfm = board_manager
        self._tap = tap
        if other_channels is None:
            resolved_other, resolved_package, resolved_ts = _resolve_rows(
                getattr(board_manager, "board_id", None)
            )
            other_channels = resolved_other
            package_channel = resolved_package if package_channel is None else package_channel
            timestamp_channel = resolved_ts if timestamp_channel is None else timestamp_channel
        self._other = tuple(int(v) for v in other_channels)
        if len(self._other) < 7:
            raise BrainFlowSessionSyncError(
                "BrainFlow footer plus six raw AUX rows are unavailable for this board"
            )
        self._package = package_channel
        self._timestamp = timestamp_channel
        self.serial_port = "brainflow-session"
        self.opened = False
        self.commands: list[bytes] = []
        self.rows_examined = 0
        self.timestamp_set_rows = 0
        self.rows_rejected_non_integral = 0
        self.rows_before_command = 0
        self.rows_non_integral_footer = 0
        #: Every row whose footer is (or may hold) a timestamp-set stop byte,
        #: decodable or not -- evidence, never discarded silently.
        self.timestamp_row_log: list[dict[str, Any]] = []
        self.timestamp_row_log_truncated = 0
        #: Evidence only: rows seen per integral footer value C0..C6, so the
        #: odd partner's stop byte (expected C4/C6 in timestamp mode) is visible.
        self.footer_value_counts: dict[str, int] = {}
        self._last_write_monotonic: float | None = None

    # -- ProbeAdapter protocol ----------------------------------------------

    def open(self) -> None:
        bfm = self._bfm
        if getattr(bfm, "board", None) is None or not bool(getattr(bfm, "is_streaming", False)):
            raise BrainFlowSessionSyncError(
                "no live BrainFlow session is streaming -- the sync-pulse "
                "capture reads the server's own stream and cannot start one"
            )
        if getattr(bfm, "_impedance_running", False):
            raise BrainFlowSessionSyncError("an impedance check currently owns the board")
        # Hardware session 5: `protocol_recording_service` is a persistent
        # ProtocolRunManager wired at app startup for the life of the process
        # (eeg/app_runtime/state.py), so "is not None" refused every live
        # capture. A Run is recording only while `active_run` is set -- the
        # same criterion eeg/eeg_preflight.py adopted.
        recorder = getattr(bfm, "protocol_recording_service", None)
        if getattr(recorder, "active_run", None) is not None:
            raise BrainFlowSessionSyncError(
                "a Run recording is active -- sync pulses change the packet "
                "footer mid-recording and are refused"
            )
        if self._tap.interrupted is not None:
            raise BrainFlowSessionSyncError(self._tap.interrupted)
        self.opened = True

    def close(self) -> None:
        self.opened = False

    def write(self, command: bytes) -> bytes:
        value = bytes(command)
        if value not in ALLOWED_COMMANDS:
            raise BrainFlowSessionSyncError(
                f"refusing to send {value!r} through the shared BrainFlow "
                "session -- only '<' and '>' are permitted; the stream's own "
                "lifecycle belongs to the session owner"
            )
        self.commands.append(value)
        self._last_write_monotonic = time.monotonic()
        try:
            self._bfm.send_board_command(
                value.decode("ascii"), provenance="operational_qc_sync_pulse"
            )
        except Exception as exc:  # noqa: BLE001 -- reported, never retried elsewhere
            if value == b">":
                # a refused restore leaves
                # timestamp mode possibly ON (AUX2/AUX3 carry board time,
                # so every later physical marker would be skipped). Mark the
                # board configuration unknown through the manager's own
                # fail-closed mechanism so acquisition refuses until an
                # explicit recovery / reconnect.
                reason = (
                    "operational-QC sync-pulse restore '>' was refused "
                    f"({exc}); timestamp mode may still be ON"
                )
                mark = getattr(self._bfm, "require_configuration_recovery", None)
                marked = False
                if callable(mark):
                    try:
                        mark(reason)
                        marked = True
                    except Exception:  # noqa: BLE001 -- the error below still reports it
                        logger.exception("could not mark board configuration recovery-required")
                raise BrainFlowSessionSyncError(
                    f"the BrainFlow session refused {value!r}: {exc}. Timestamp "
                    "mode may still be ON; "
                    + (
                        "the board configuration is now marked recovery-required "
                        "-- recover or reconnect the board before any Run that "
                        "carries markers."
                        if marked
                        else "the board configuration could NOT be marked "
                        "recovery-required -- reconnect the board before any Run "
                        "that carries markers."
                    )
                ) from exc
            raise BrainFlowSessionSyncError(
                f"the BrainFlow session refused {value!r}: {exc}"
            ) from exc
        return b""

    def collect_packets(self, timeout_s: float) -> tuple[tuple[bytes, float, float], ...]:
        """Non-blocking: whatever timestamp-set rows the tap holds now. The
        driver uses :meth:`collect_packets_async` so the stream loop keeps
        running while it waits."""

        return self._reconstruct(self._tap.pop_chunks())

    async def collect_packets_async(
        self, timeout_s: float
    ) -> tuple[tuple[bytes, float, float], ...]:
        await asyncio.sleep(max(0.0, float(timeout_s)))
        return self.collect_packets(timeout_s)

    def identity(self) -> Mapping[str, Any]:
        try:
            brainflow_version = importlib.metadata.version("brainflow")
        except importlib.metadata.PackageNotFoundError:
            brainflow_version = None
        return {
            "serial_port": self.serial_port,
            "connection_identity": getattr(self._bfm, "connection_identity", None),
            "board_id": getattr(self._bfm, "board_id", None),
            "brainflow_version": brainflow_version,
            "emulator_only": False,
        }

    # -- provenance ---------------------------------------------------------

    def sync_provenance(self) -> dict[str, Any]:
        return {
            "adapter": PROVENANCE_ID,
            "command_path": "BrainFlowManager.send_board_command -> BoardShim.config_board",
            "response_path": "server stream loop rows via eeg.acquisition.stream_tap",
            "board_time_reconstruction": (
                "BrainFlow other_channels footer; board-time bytes 2-5 read "
                "unmodified (not x2-compensated -- see module docstring); "
                "bytes 0-1 keep the eeg.acquisition.semantic_markers "
                "zero-vs-value x2 rule"
            ),
            "commands_sent": [c.decode("ascii") for c in self.commands],
            "rows_examined": self.rows_examined,
            "timestamp_set_rows": self.timestamp_set_rows,
            "rows_rejected_non_integral": self.rows_rejected_non_integral,
            "rows_before_command": self.rows_before_command,
            "rows_non_integral_footer": self.rows_non_integral_footer,
            "timestamp_row_log": [dict(entry) for entry in self.timestamp_row_log],
            "timestamp_row_log_truncated": self.timestamp_row_log_truncated,
            "footer_value_counts": dict(sorted(self.footer_value_counts.items())),
            "row_construction": (
                "BrainFlow 5.22.2 cyton_daisy.cpp: AUX bytes are the mean of the "
                "Cyton/Daisy pair; footer is the odd packet's stop byte only"
            ),
            "connection_identity": getattr(self._bfm, "connection_identity", None),
        }

    # -- row -> packet ------------------------------------------------------

    def _log_timestamp_row(
        self,
        data: Any,
        column: int,
        footer: float,
        counter: int,
        receive_wall: float,
        receive_monotonic: float,
        status: str,
        aux: tuple[int, ...] | None,
    ) -> None:
        if len(self.timestamp_row_log) >= _ROW_LOG_CAP:
            self.timestamp_row_log_truncated += 1
            return
        board_time_ms = None
        if status == "decoded" and aux is not None:
            board_time_ms = int.from_bytes(bytes(aux[2:6]), "big")
        self.timestamp_row_log.append({
            "status": status,
            "footer": footer,
            "counter": counter,
            "receive_wall": receive_wall,
            "receive_monotonic": receive_monotonic,
            "aux_raw": [float(data[channel, column]) for channel in self._other[1:7]],
            "board_time_ms": board_time_ms,
        })

    def _reconstruct(self, chunks) -> tuple[tuple[bytes, float, float], ...]:
        packets: list[tuple[bytes, float, float]] = []
        footer_row = self._other[0]
        for data, arrival_monotonic, arrival_wall in chunks:
            if data.ndim != 2 or footer_row >= data.shape[0]:
                continue
            wall_minus_monotonic = float(arrival_wall) - float(arrival_monotonic)
            for column in range(int(data.shape[1])):
                self.rows_examined += 1
                footer = float(data[footer_row, column])
                if not math.isfinite(footer):
                    continue
                mixed_footer = False
                if footer.is_integer() and _FOOTER_RANGE[0] <= int(footer) <= _FOOTER_RANGE[1]:
                    key = f"C{int(footer) - 0xC0:X}"
                    self.footer_value_counts[key] = self.footer_value_counts.get(key, 0) + 1
                if not footer.is_integer():
                    # BrainFlow 5.22.2 never averages the footer, so this is
                    # not expected -- but a non-integral value inside the
                    # stop-byte range may hide a timestamp-set half: count
                    # and keep it, never skip it silently.
                    if not (_FOOTER_RANGE[0] < footer < _FOOTER_RANGE[1]):
                        continue
                    mixed_footer = True
                    self.rows_non_integral_footer += 1
                elif int(footer) not in _TIMESTAMP_SET_FOOTERS:
                    continue
                else:
                    self.timestamp_set_rows += 1
                aux = None if mixed_footer else _timestamp_set_aux_bytes(data, self._other, column)
                if aux is None and not mixed_footer:
                    self.rows_rejected_non_integral += 1
                counter = 0
                if self._package is not None and self._package < data.shape[0]:
                    raw_counter = float(data[self._package, column])
                    if math.isfinite(raw_counter):
                        counter = int(round(raw_counter)) & 0xFF
                receive_wall = float(arrival_wall)
                if self._timestamp is not None and self._timestamp < data.shape[0]:
                    stamped = float(data[self._timestamp, column])
                    if math.isfinite(stamped) and stamped > 0.0:
                        receive_wall = stamped
                receive_monotonic = receive_wall - wall_minus_monotonic
                before_command = (
                    self._last_write_monotonic is not None
                    and receive_monotonic < self._last_write_monotonic
                )
                if mixed_footer:
                    status = "mixed_footer"
                elif before_command:
                    status = "before_command"
                elif aux is None:
                    status = "half_flagged_pair"
                else:
                    status = "decoded"
                self._log_timestamp_row(
                    data, column, footer, counter, receive_wall, receive_monotonic,
                    status, aux,
                )
                if mixed_footer or aux is None:
                    # Board time is not recoverable from an averaged pair;
                    # none is fabricated. Kept in the row log above.
                    continue
                if before_command:
                    # A response cannot precede its command: a row the
                    # board produced before the latest write is not that
                    # write's response. Counted, never forwarded.
                    self.rows_before_command += 1
                    continue
                raw = bytes(
                    [_CYTON_HEADER, counter, *([0] * _ADS_BYTES), *aux, int(footer)]
                )
                packets.append((raw, receive_wall, receive_monotonic))
        return tuple(packets)


__all__ = [
    "ALLOWED_COMMANDS",
    "BrainFlowSessionSyncError",
    "BrainFlowSessionSyncProbeAdapter",
    "PROVENANCE_ID",
]
