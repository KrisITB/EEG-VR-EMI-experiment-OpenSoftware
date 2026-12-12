"""Neutral Cyton board-time evidence and cross-path mapping.

Board uptime is kept in its native unsigned-millisecond clock domain.  Nothing
in this module labels board uptime as Unix or LSL time; a separately fitted
anchor model is required for that conversion.
"""

from __future__ import annotations

import math
from dataclasses import asdict, dataclass
from enum import Enum
from typing import Any, Iterable, Mapping, Sequence

from eeg.acquisition.cyton_packets import ParsedCytonPacket


UINT32_MODULUS = 1 << 32
UINT32_MAX = UINT32_MODULUS - 1
BOARD_TIME_CLOCK_DOMAIN = "openbci_board_uptime_uint32_ms.v1"
HOST_BOARD_FIT_SCHEMA = "host_board_time_affine_fit.v2"
#: host side of each pair is the midpoint of send and receive.
HOST_TIME_BASIS_MIDPOINT = "midpoint_send_receive"


class BoardTimeStatus(Enum):
    ACCEPTED = "accepted"
    WRAP = "wrap"
    DUPLICATE = "duplicate"
    MISSING = "missing"
    DISCONTINUITY = "discontinuity"
    BACKWARD_REJECTED = "backward_rejected"


class BoardTimeMappingError(ValueError):
    """Raised when a board-time mapping is absent or ambiguous."""


@dataclass(frozen=True)
class BoardTimeObservation:
    source_identity: str
    source_ordinal: int
    raw_time_ms: int | None
    unwrapped_time_ms: int | None
    packet_parity: str | None
    status: BoardTimeStatus
    delta_ms: int | None
    wrap_count: int
    detail: str | None = None

    @property
    def accepted(self) -> bool:
        return self.status not in {
            BoardTimeStatus.MISSING,
            BoardTimeStatus.BACKWARD_REJECTED,
        }

    def to_dict(self) -> dict[str, Any]:
        value = asdict(self)
        value["status"] = self.status.value
        value["clock_domain"] = BOARD_TIME_CLOCK_DOMAIN
        return value


class BoardTimeUnwrapper:
    """Stateful uint32 millisecond unwrapping with explicit diagnostics."""

    def __init__(self, *, expected_increment_ms: int | None = None, tolerance_ms: int = 0):
        if expected_increment_ms is not None and int(expected_increment_ms) <= 0:
            raise ValueError("expected_increment_ms must be positive")
        if int(tolerance_ms) < 0:
            raise ValueError("tolerance_ms must be nonnegative")
        self.expected_increment_ms = (
            int(expected_increment_ms) if expected_increment_ms is not None else None
        )
        self.tolerance_ms = int(tolerance_ms)
        self._last_raw: int | None = None
        self._last_unwrapped: int | None = None
        self._wrap_count = 0

    def observe(
        self,
        raw_time_ms: int | None,
        *,
        source_identity: str,
        source_ordinal: int,
        packet_parity: str | None = None,
    ) -> BoardTimeObservation:
        if raw_time_ms is None:
            return BoardTimeObservation(
                source_identity, int(source_ordinal), None, None, packet_parity,
                BoardTimeStatus.MISSING, None, self._wrap_count,
                "source has no board timestamp",
            )
        raw = int(raw_time_ms)
        if not 0 <= raw <= UINT32_MAX:
            raise ValueError("board time must be an unsigned 32-bit millisecond value")
        if self._last_raw is None:
            self._last_raw = raw
            self._last_unwrapped = raw
            return BoardTimeObservation(
                source_identity, int(source_ordinal), raw, raw, packet_parity,
                BoardTimeStatus.ACCEPTED, None, self._wrap_count,
            )

        previous_raw = self._last_raw
        previous_unwrapped = int(self._last_unwrapped)
        if raw == previous_raw:
            return BoardTimeObservation(
                source_identity, int(source_ordinal), raw, previous_unwrapped,
                packet_parity, BoardTimeStatus.DUPLICATE, 0, self._wrap_count,
                "duplicate board timestamp retained as a diagnostic",
            )

        wrapped = previous_raw >= 0xC0000000 and raw <= 0x3FFFFFFF
        if raw < previous_raw and not wrapped:
            return BoardTimeObservation(
                source_identity, int(source_ordinal), raw, None, packet_parity,
                BoardTimeStatus.BACKWARD_REJECTED, raw - previous_raw,
                self._wrap_count, "backward jump is not an unsigned-32 wrap",
            )
        if wrapped:
            self._wrap_count += 1
        unwrapped = raw + self._wrap_count * UINT32_MODULUS
        delta = unwrapped - previous_unwrapped
        status = BoardTimeStatus.WRAP if wrapped else BoardTimeStatus.ACCEPTED
        detail = None
        if self.expected_increment_ms is not None:
            deviation = abs(delta - self.expected_increment_ms)
            if deviation > self.tolerance_ms:
                status = BoardTimeStatus.DISCONTINUITY
                detail = (
                    f"observed increment {delta} ms; expected "
                    f"{self.expected_increment_ms}±{self.tolerance_ms} ms"
                )
        self._last_raw = raw
        self._last_unwrapped = unwrapped
        return BoardTimeObservation(
            source_identity, int(source_ordinal), raw, unwrapped, packet_parity,
            status, delta, self._wrap_count, detail,
        )


def unwrap_packet_board_times(
    packets: Iterable[ParsedCytonPacket], *, expected_increment_ms: int = 4
) -> tuple[BoardTimeObservation, ...]:
    unwrapper = BoardTimeUnwrapper(expected_increment_ms=expected_increment_ms)
    return tuple(
        unwrapper.observe(
            packet.board_time_ms_raw,
            source_identity=f"wireless-packet:{ordinal}",
            source_ordinal=ordinal,
            packet_parity=packet.parity_interpretation,
        )
        for ordinal, packet in enumerate(packets)
    )


@dataclass(frozen=True)
class WirelessBoardTimeRow:
    row_ordinal: int
    cyton_packet_ordinal: int
    daisy_packet_ordinal: int
    cyton_source_counter: int
    daisy_source_counter: int
    cyton_contributing_250sps_indices: tuple[int, int]
    daisy_contributing_250sps_indices: tuple[int, int]
    cyton_board_times_ms: tuple[int, int]
    daisy_board_times_ms: tuple[int, int]
    cyton_row_time_ms: float
    daisy_row_time_ms: float
    timing_offset_ms: float
    model_version: str = "cyton_daisy_brainflow_5_22_2_pairing.v2"


def map_daisy_adjacent_average_rows(
    packets: Sequence[ParsedCytonPacket],
) -> tuple[WirelessBoardTimeRow, ...]:
    """Map packets to the exact BrainFlow 5.22.2 serial Daisy rows.

    BrainFlow retains an even Daisy packet and commits after the following odd
    Cyton packet. For even counter ``n``, Daisy averages physical samples
    ``(n-1,n)`` and Cyton averages ``(n,n+1)``. Daisy is therefore one physical
    250-SPS sample earlier: ``daisy_minus_cyton_ms == -4``.
    """

    values = tuple(packets)
    observations = unwrap_packet_board_times(values)
    usable = {
        index: observation
        for index, observation in enumerate(observations)
        if observation.unwrapped_time_ms is not None
    }
    rows: list[WirelessBoardTimeRow] = []
    row = 0
    # Three consecutive physical sample times express both adjacent averages.
    # The middle packet is the even Daisy packet retained by BrainFlow; the
    # following odd Cyton packet triggers the 16-channel row commit.
    for middle in range(1, len(values) - 1):
        daisy = values[middle]
        cyton = values[middle + 1]
        if daisy.parity_interpretation != "daisy" or cyton.parity_interpretation != "cyton":
            continue
        indices = (middle - 1, middle, middle + 1)
        if any(index not in usable for index in indices):
            continue
        times = tuple(int(usable[index].unwrapped_time_ms) for index in indices)
        daisy_time = (times[0] + times[1]) / 2.0
        cyton_time = (times[1] + times[2]) / 2.0
        rows.append(WirelessBoardTimeRow(
            row_ordinal=row,
            cyton_packet_ordinal=middle + 1,
            daisy_packet_ordinal=middle,
            cyton_source_counter=cyton.sample_counter,
            daisy_source_counter=daisy.sample_counter,
            cyton_contributing_250sps_indices=(middle, middle + 1),
            daisy_contributing_250sps_indices=(middle - 1, middle),
            cyton_board_times_ms=(times[1], times[2]),
            daisy_board_times_ms=(times[0], times[1]),
            cyton_row_time_ms=cyton_time,
            daisy_row_time_ms=daisy_time,
            timing_offset_ms=daisy_time - cyton_time,
        ))
        row += 1
    if not rows:
        raise BoardTimeMappingError("no unambiguous Cyton/Daisy adjacent-average rows")
    return tuple(rows)


@dataclass(frozen=True)
class SDBoardTimeRow:
    source_row_identity: str
    source_row_ordinal: int
    raw_time_ms: int
    unwrapped_time_ms: int
    delta_ms: int | None
    status: str


def map_sd_board_times(
    rows: Iterable[Mapping[str, Any]], *, timestamp_column: str,
    expected_increment_ms: int = 4,
) -> tuple[SDBoardTimeRow, ...]:
    source_rows = tuple(rows)
    if not source_rows:
        raise BoardTimeMappingError("SD evidence contains no rows")
    if not timestamp_column or any(timestamp_column not in row for row in source_rows):
        raise BoardTimeMappingError("SD board timestamp is absent")
    unwrapper = BoardTimeUnwrapper(expected_increment_ms=expected_increment_ms)
    mapped: list[SDBoardTimeRow] = []
    for ordinal, row in enumerate(source_rows):
        raw_value = row.get(timestamp_column)
        if raw_value in (None, ""):
            raise BoardTimeMappingError(f"SD board timestamp missing at row {ordinal}")
        try:
            text = str(raw_value).strip()
            try:
                raw = int(text, 0)
            except ValueError:
                raw = int(text, 16) if any(character in "abcdefABCDEF" for character in text) else int(text, 10)
        except ValueError as exc:
            raise BoardTimeMappingError(f"invalid SD board timestamp at row {ordinal}") from exc
        identity = str(row.get("source_row_identity") or f"sd-row:{ordinal}")
        observation = unwrapper.observe(
            raw, source_identity=identity, source_ordinal=ordinal,
        )
        if observation.status in {
            BoardTimeStatus.DUPLICATE,
            BoardTimeStatus.BACKWARD_REJECTED,
            BoardTimeStatus.DISCONTINUITY,
        }:
            raise BoardTimeMappingError(
                f"ambiguous SD board-time mapping at row {ordinal}: {observation.status.value}"
            )
        mapped.append(SDBoardTimeRow(
            source_row_identity=identity,
            source_row_ordinal=ordinal,
            raw_time_ms=raw,
            unwrapped_time_ms=int(observation.unwrapped_time_ms),
            delta_ms=observation.delta_ms,
            status=observation.status.value,
        ))
    return tuple(mapped)


@dataclass(frozen=True)
class HostBoardAnchor:
    anchor_identity: str
    board_time_ms: int
    host_time_s: float
    round_trip_ms: float | None = None
    semantic_event_identity: str | None = None
    status: str = "matched"
    sync_command_id: str | None = None
    packet_identity: str | None = None
    packet_continuity_status: str = "accepted"
    #: host monotonic time the ``<`` command was sent. ``host_time_s``
    #: stays the RECEIVE time. ``None`` only on legacy records; the fit
    #: refuses those (fail closed).
    host_send_time_s: float | None = None

    @property
    def host_midpoint_s(self) -> float | None:
        """(send + receive) / 2 -- Cristian's algorithm host-side pairing."""

        if self.host_send_time_s is None:
            return None
        return (float(self.host_send_time_s) + float(self.host_time_s)) / 2.0


class SyncAnchorStatus(str, Enum):
    MATCHED = "matched"
    TIMED_OUT = "timed_out"
    FAILED = "failed"
    AMBIGUOUS = "ambiguous"
    UNEXPECTED = "unexpected"


@dataclass(frozen=True)
class SyncPulseEvidence:
    status: SyncAnchorStatus
    sync_command_id: str | None
    packet_identity: str | None
    host_send_wall_time: float | None
    host_send_monotonic_time: float | None
    host_receive_monotonic_time: float | None
    serial_write_result: Any
    expected_packet_type: str
    observed_packet_type: str | None
    response_window_start: float | None
    response_window_end: float | None
    board_time_ms: int | None
    packet_continuity_status: str | None
    reason: str
    eligible_for_fit: bool = False
    candidate_packet_identities: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        value = asdict(self)
        value["status"] = self.status.value
        return value


class SyncPulseMatcher:
    """round-trip-window C5 response matcher (binding, resolving the "Not
    fixed" `SyncPulseMatcher` question)

    * Each outbound pulse (``begin_command``) opens its own round-trip window
      at emission: ``[sent, sent + window_bound_s)``.
    * A reply is credited to the pulse whose own window it falls inside.
    * The window bound is adaptive: ``10 * median(round-trip times of
      already-matched replies so far)``, capped at :data:`WINDOW_CAP_S`
      (0.5 s). Before any reply has matched there is nothing to compute a
      median from -- :data:`BOOTSTRAP_WINDOW_S` seeds the very first window
      at the same 0.5 s cap (the widest window the rule ever permits), which
      maximizes the chance of catching the first reply with zero prior
      information; every window after that first match narrows to the
      measured 10x-median rule like the rule states.
    * An unanswered pulse (``close_window`` reaches its bound with no
      candidate) stays ``TIMED_OUT`` permanently -- it is never retroactively
      assigned a reply that arrives after its own window closes. This
      replaces the previous "late-response debt" mechanism
      (:class:`SyncAnchorStatus` no longer has a ``LATE`` member), which
      was found to be the actual cause of 0 `MATCHED` anchors on
      a real capture where 3-10 individually correct, cleanly time-aligned
      board-time observations existed in the same capture.
    * A reply that lands outside every open window -- no outstanding command,
      or outside the current command's ``[start, end)``, or the wrong packet
      type -- is dropped (recorded as :attr:`SyncAnchorStatus.UNEXPECTED` in
      the evidence, never fabricated into a pairing) and counted; see
      :attr:`dropped_outside_window_count`.
    """

    #: 10x the median round-trip of already-matched replies.
    WINDOW_MULTIPLIER = 10.0
    #: cap: no window, including the bootstrap seed below, may exceed
    #: this regardless of what the adaptive multiplier would otherwise give.
    WINDOW_CAP_S = 0.5
    #: Seed used before any reply has matched (no median exists yet).
    #: cap applies to every window, so the most permissive honest choice
    #: before any measurement exists is the cap itself -- this maximizes the
    #: chance of catching the first reply; every window computed after that
    #: first match narrows to the measured 10x-median rule.
    BOOTSTRAP_WINDOW_S = WINDOW_CAP_S

    def __init__(self) -> None:
        self._outstanding: dict[str, Any] | None = None
        self._candidates: list[dict[str, Any]] = []
        self._evidence: list[SyncPulseEvidence] = []
        self._command_ids: set[str] = set()
        self._matched_packet_ids: set[str] = set()
        self._matched_round_trips_s: list[float] = []
        self._dropped_outside_window_count = 0

    @property
    def evidence(self) -> tuple[SyncPulseEvidence, ...]:
        return tuple(self._evidence)

    @property
    def has_outstanding_command(self) -> bool:
        return self._outstanding is not None

    @property
    def outstanding_window_end(self) -> float | None:
        return self._outstanding["response_window_end"] if self._outstanding else None

    @property
    def dropped_outside_window_count(self) -> int:
        """Replies that landed outside every open window -- dropped, never
        fabricated into a pairing."""

        return self._dropped_outside_window_count

    def _window_bound_s(self) -> float:
        if not self._matched_round_trips_s:
            return self.BOOTSTRAP_WINDOW_S
        return min(self.WINDOW_MULTIPLIER * _median(self._matched_round_trips_s), self.WINDOW_CAP_S)

    def begin_command(
        self,
        *,
        sync_command_id: str,
        host_send_wall_time: float,
        host_send_monotonic_time: float,
        serial_write_result: Any,
        expected_packet_type: str = "C5",
        semantic_event_identity: str | None = None,
    ) -> None:
        identity = str(sync_command_id).strip()
        if self._outstanding is not None:
            raise BoardTimeMappingError("only one timestamp synchronization command may be outstanding")
        if not identity or identity in self._command_ids:
            raise BoardTimeMappingError("sync command identity must be nonempty and unique")
        sent = float(host_send_monotonic_time)
        # "each outbound pulse opens a round-trip window at emission" --
        # the window always starts at the send time; its width is the
        # adaptive bound computed from matched-reply history so far.
        start = sent
        end = sent + self._window_bound_s()
        self._command_ids.add(identity)
        command = {
            "sync_command_id": identity,
            "host_send_wall_time": float(host_send_wall_time),
            "host_send_monotonic_time": sent,
            "serial_write_result": serial_write_result,
            "expected_packet_type": str(expected_packet_type).upper(),
            "response_window_start": start,
            "response_window_end": end,
            "semantic_event_identity": semantic_event_identity,
        }
        write_status = (
            str(serial_write_result.get("status") or "")
            if isinstance(serial_write_result, Mapping)
            else str(serial_write_result)
        ).strip().lower()
        if write_status not in {"ok", "success", "written", "true", "1"}:
            self._evidence.append(self._terminal_evidence(
                command, SyncAnchorStatus.FAILED,
                reason="serial_write_failed",
            ))
            return
        self._outstanding = command
        self._candidates = []

    @staticmethod
    def _packet_type(packet: Mapping[str, Any]) -> str:
        raw = packet.get("packet_type", packet.get("type", "C5"))
        if isinstance(raw, int):
            return f"C{raw & 0x0F:X}" if raw >= 0xC0 else str(raw)
        value = str(raw).strip().upper()
        # Both C3 (TIMESTAMP_SET_ACCEL) and C5 (TIMESTAMP_SET_RAW_AUX) are
        # genuine, board-time-carrying responses to a `<` sync command (the
        # two timestamp-set special packet types). Hardware session 6
        # showed the real board answering exclusively with C3 in this
        # session's samples, so the equivalence class recognized here must
        # include the C3 spellings too, normalized into the same accepted
        # "C5" bucket this matcher's `expected_packet_type` already checks
        # against -- this is additive normalization only, not a change to
        # the pairing logic below (see class docstring).
        aliases = {
            "TIMESTAMP_SET_RAW_AUX": "C5", "0XC5": "C5", "197": "C5",
            "TIMESTAMP_SET_ACCEL": "C5", "0XC3": "C5", "195": "C5",
        }
        return aliases.get(value, value)

    @staticmethod
    def _packet_identity(packet: Mapping[str, Any]) -> str:
        identity = packet.get("packet_identity") or packet.get("source_identity")
        if identity is None and packet.get("packet_ordinal") is not None:
            identity = f"wireless-packet:{int(packet['packet_ordinal'])}"
        return str(identity or "").strip()

    def observe_c5(self, packet: Mapping[str, Any]) -> SyncPulseEvidence | None:
        value = dict(packet)
        packet_type = self._packet_type(value)
        identity = self._packet_identity(value)
        received = float(
            value.get("host_receive_monotonic_time", value.get("host_receive_time_s"))
        )
        if not identity:
            raise BoardTimeMappingError("C5 packet identity is required")
        if self._outstanding is None:
            # no window is open at all -- this reply cannot be credited
            # to anything. Dropped and counted, never retroactively assigned
            # to a pulse whose own window already closed.
            evidence = SyncPulseEvidence(
                status=SyncAnchorStatus.UNEXPECTED, sync_command_id=None,
                packet_identity=identity, host_send_wall_time=None,
                host_send_monotonic_time=None,
                host_receive_monotonic_time=received,
                serial_write_result=None, expected_packet_type="C5",
                observed_packet_type=packet_type,
                response_window_start=None, response_window_end=None,
                board_time_ms=(int(value["board_time_ms"]) if value.get("board_time_ms") is not None else None),
                packet_continuity_status=value.get("packet_continuity_status"),
                reason="no_outstanding_command",
            )
            self._evidence.append(evidence)
            self._dropped_outside_window_count += 1
            return evidence
        command = self._outstanding
        if received > command["response_window_end"]:
            self.close_window(command["response_window_end"])
            return self.observe_c5(value)
        if received < command["response_window_start"] or packet_type != command["expected_packet_type"]:
            # outside this pulse's own window (or the wrong packet type)
            # -- dropped and counted, never shifted onto a different pulse.
            evidence = self._packet_evidence(
                command, value, SyncAnchorStatus.UNEXPECTED,
                reason="outside_response_window_or_wrong_packet_type",
            )
            self._evidence.append(evidence)
            self._dropped_outside_window_count += 1
            return evidence
        self._candidates.append(value)
        return None

    def close_window(self, now_monotonic_time: float) -> SyncPulseEvidence:
        if self._outstanding is None:
            raise BoardTimeMappingError("no timestamp synchronization command is outstanding")
        command = self._outstanding
        if float(now_monotonic_time) < command["response_window_end"]:
            raise BoardTimeMappingError("cannot close a synchronization response window early")
        candidates = tuple(self._candidates)
        if not candidates:
            # an unanswered pulse stays unanswered, permanently -- no
            # "late-response debt" is created for a future reply to settle.
            evidence = self._terminal_evidence(
                command, SyncAnchorStatus.TIMED_OUT, reason="missing_c5",
            )
        elif len(candidates) > 1:
            base = self._terminal_evidence(
                command, SyncAnchorStatus.AMBIGUOUS,
                reason="multiple_eligible_c5_packets",
            )
            evidence = SyncPulseEvidence(
                **{
                    **asdict(base),
                    "status": base.status,
                    "candidate_packet_identities": tuple(
                        self._packet_identity(packet) for packet in candidates
                    ),
                }
            )
        else:
            packet = candidates[0]
            packet_id = self._packet_identity(packet)
            board_time = packet.get("board_time_ms")
            if board_time is None or packet_id in self._matched_packet_ids:
                evidence = self._packet_evidence(
                    command, packet, SyncAnchorStatus.AMBIGUOUS,
                    reason="missing_board_timestamp_or_reused_packet_identity",
                )
            else:
                self._matched_packet_ids.add(packet_id)
                continuity = str(packet.get("packet_continuity_status") or "accepted")
                eligible = continuity in {"accepted", "continuous", "wrap", "valid"}
                evidence = self._packet_evidence(
                    command, packet, SyncAnchorStatus.MATCHED,
                    reason="unique_c5_in_response_window",
                    eligible_for_fit=eligible,
                )
                # feed this matched round-trip into the adaptive window
                # bound for every subsequent pulse (10x its median, capped).
                receive_time = float(packet.get(
                    "host_receive_monotonic_time", packet.get("host_receive_time_s")
                ))
                self._matched_round_trips_s.append(receive_time - float(command["host_send_monotonic_time"]))
        self._evidence.append(evidence)
        self._outstanding = None
        self._candidates = []
        return evidence

    def _terminal_evidence(
        self, command: Mapping[str, Any], status: SyncAnchorStatus, *, reason: str,
    ) -> SyncPulseEvidence:
        return SyncPulseEvidence(
            status=status, sync_command_id=str(command["sync_command_id"]),
            packet_identity=None,
            host_send_wall_time=float(command["host_send_wall_time"]),
            host_send_monotonic_time=float(command["host_send_monotonic_time"]),
            host_receive_monotonic_time=None,
            serial_write_result=command["serial_write_result"],
            expected_packet_type=str(command["expected_packet_type"]),
            observed_packet_type=None,
            response_window_start=float(command["response_window_start"]),
            response_window_end=float(command["response_window_end"]),
            board_time_ms=None, packet_continuity_status=None, reason=reason,
        )

    def _packet_evidence(
        self, command: Mapping[str, Any], packet: Mapping[str, Any],
        status: SyncAnchorStatus, *, reason: str,
        eligible_for_fit: bool = False,
    ) -> SyncPulseEvidence:
        return SyncPulseEvidence(
            status=status,
            sync_command_id=str(command["sync_command_id"]),
            packet_identity=self._packet_identity(packet),
            host_send_wall_time=float(command["host_send_wall_time"]),
            host_send_monotonic_time=float(command["host_send_monotonic_time"]),
            host_receive_monotonic_time=float(packet.get(
                "host_receive_monotonic_time", packet.get("host_receive_time_s")
            )),
            serial_write_result=command["serial_write_result"],
            expected_packet_type=str(command["expected_packet_type"]),
            observed_packet_type=self._packet_type(packet),
            response_window_start=float(command["response_window_start"]),
            response_window_end=float(command["response_window_end"]),
            board_time_ms=(int(packet["board_time_ms"]) if packet.get("board_time_ms") is not None else None),
            packet_continuity_status=str(packet.get("packet_continuity_status") or "accepted"),
            reason=reason, eligible_for_fit=eligible_for_fit,
        )

    def fit_anchors(self) -> tuple[HostBoardAnchor, ...]:
        return tuple(
            HostBoardAnchor(
                anchor_identity=str(item.sync_command_id),
                sync_command_id=str(item.sync_command_id),
                packet_identity=str(item.packet_identity),
                board_time_ms=int(item.board_time_ms),
                host_time_s=float(item.host_receive_monotonic_time),
                host_send_time_s=float(item.host_send_monotonic_time),
                round_trip_ms=(
                    float(item.host_receive_monotonic_time - item.host_send_monotonic_time) * 1000.0
                ),
                status=item.status.value,
                packet_continuity_status=str(item.packet_continuity_status),
            )
            for item in self._evidence
            if item.status is SyncAnchorStatus.MATCHED and item.eligible_for_fit
        )


@dataclass(frozen=True)
class HostBoardAffineFit:
    alpha_s: float
    beta_s_per_ms: float
    drift_ppm: float
    residuals_s: tuple[float, ...]
    residual_rms_s: float
    residual_median_abs_s: float
    residual_p95_abs_s: float
    residual_max_abs_s: float
    temporal_span_s: float
    anchor_identities: tuple[str, ...]
    round_trip_ms: tuple[float | None, ...]
    host_time_basis: str = HOST_TIME_BASIS_MIDPOINT
    source_clock_domain: str = BOARD_TIME_CLOCK_DOMAIN
    target_clock_domain: str = "host_clock_explicit.v1"
    schema_version: str = HOST_BOARD_FIT_SCHEMA

    def host_time(self, board_time_ms: int | float) -> float:
        return self.alpha_s + self.beta_s_per_ms * float(board_time_ms)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _percentile_nearest(values: Sequence[float], probability: float) -> float:
    ordered = sorted(float(value) for value in values)
    if not ordered:
        return math.nan
    index = min(len(ordered) - 1, max(0, math.ceil(probability * len(ordered)) - 1))
    return ordered[index]


def _mean(values: Sequence[float]) -> float:
    if not values:
        raise ValueError("mean requires at least one value")
    return math.fsum(values) / len(values)


def _median(values: Sequence[float]) -> float:
    ordered = sorted(float(value) for value in values)
    if not ordered:
        raise ValueError("median requires at least one value")
    midpoint = len(ordered) // 2
    return (
        ordered[midpoint]
        if len(ordered) % 2
        else (ordered[midpoint - 1] + ordered[midpoint]) / 2.0
    )


def fit_host_board_affine(anchors: Iterable[HostBoardAnchor]) -> HostBoardAffineFit:
    values = tuple(anchors)
    if any(item.status != "matched" for item in values):
        raise BoardTimeMappingError("only matched synchronization anchors may enter the fit")
    command_ids = tuple(item.sync_command_id or item.anchor_identity for item in values)
    packet_ids = tuple(item.packet_identity or f"legacy:{item.anchor_identity}" for item in values)
    if len(set(command_ids)) != len(command_ids) or len(set(packet_ids)) != len(packet_ids):
        raise BoardTimeMappingError("fit anchors require unique command and C5 packet identities")
    if any(item.packet_continuity_status not in {"accepted", "continuous", "wrap", "valid"} for item in values):
        raise BoardTimeMappingError("fit anchors require valid packet continuity")
    if len(values) < 2 or len({item.board_time_ms for item in values}) < 2:
        raise BoardTimeMappingError("at least two unique board-time anchors are required")
    if any(item.host_send_time_s is None for item in values):
        # fail closed. A legacy anchor has receive time only; inventing
        # a midpoint, or silently falling back to receive time, would be a
        # second clock-pairing method.
        raise BoardTimeMappingError(
            "fit anchors require host send time (D-59 round-trip midpoint); "
            "legacy receive-time-only anchors are refused"
        )
    x = [float(item.board_time_ms) for item in values]
    y = [float(item.host_midpoint_s) for item in values]
    x_mean = _mean(x)
    y_mean = _mean(y)
    denominator = sum((value - x_mean) ** 2 for value in x)
    if denominator == 0.0:
        raise BoardTimeMappingError("board-time anchors have zero temporal span")
    beta = sum((xi - x_mean) * (yi - y_mean) for xi, yi in zip(x, y)) / denominator
    if beta <= 0.0:
        raise BoardTimeMappingError("host/board clock slope must be positive")
    alpha = y_mean - beta * x_mean
    residuals = tuple(yi - (alpha + beta * xi) for xi, yi in zip(x, y))
    absolute = tuple(abs(value) for value in residuals)
    return HostBoardAffineFit(
        alpha_s=alpha,
        beta_s_per_ms=beta,
        drift_ppm=(beta / 0.001 - 1.0) * 1_000_000.0,
        residuals_s=residuals,
        residual_rms_s=math.sqrt(_mean(tuple(value * value for value in residuals))),
        residual_median_abs_s=_median(absolute),
        residual_p95_abs_s=_percentile_nearest(absolute, 0.95),
        residual_max_abs_s=max(absolute),
        temporal_span_s=max(y) - min(y),
        anchor_identities=tuple(item.anchor_identity for item in values),
        round_trip_ms=tuple(item.round_trip_ms for item in values),
    )


def _run_sync_pulse_matcher(
    commands: Iterable[Mapping[str, Any]],
    packets: Iterable[Mapping[str, Any]],
) -> SyncPulseMatcher:
    """Feed ``commands``/``packets`` through :class:`SyncPulseMatcher` in
    strict send order: each
    command's window is opened at its own send time and sized by the
    matcher's own adaptive 10x-median-round-trip rule (capped at 0.5 s) --
    it is no longer derived from the *next* command's send time or from a
    caller-supplied ``response_window_start``/``response_window_end`` (both
    now ignored if present, for the same reason the matcher's own
    ``begin_command`` no longer accepts them: the window bound is the
    matcher's own responsibility, not the caller's).

    Returns the matcher itself (not just its fitted anchors) so a caller
    that also needs :attr:`SyncPulseMatcher.dropped_outside_window_count`
    ("dropped and counted" replies) does not have to re-run the match
    a second time through a duplicated code path --
    :func:`match_sync_pulses` and :func:`match_sync_pulses_with_dropped_count`
    are both thin wrappers over this single implementation.
    """

    command_values = tuple(dict(value) for value in commands)
    packet_values = sorted(
        (dict(value) for value in packets),
        key=lambda value: float(value.get("host_receive_monotonic_time", value.get("host_receive_time_s"))),
    )
    if not command_values:
        raise BoardTimeMappingError("at least one sync pulse command is required")
    matcher = SyncPulseMatcher()
    pending = list(packet_values)
    for command in command_values:
        sent = float(command.get("host_send_monotonic_time", command.get("host_send_time_s")))
        matcher.begin_command(
            sync_command_id=str(command.get("sync_command_id") or command["command_identity"]),
            host_send_wall_time=float(command.get("host_send_wall_time", sent)),
            host_send_monotonic_time=sent,
            serial_write_result=command.get("serial_write_result", "ok"),
            expected_packet_type=str(command.get("expected_packet_type", "C5")),
            semantic_event_identity=command.get("semantic_event_identity"),
        )
        if not matcher.has_outstanding_command:
            # begin_command recorded a terminal FAILED evidence (bad write
            # status) and never opened a window -- nothing to match here.
            continue
        end = matcher.outstanding_window_end
        eligible = [value for value in pending if float(value.get(
            "host_receive_monotonic_time", value.get("host_receive_time_s")
        )) <= end]
        pending = [value for value in pending if value not in eligible]
        for packet in eligible:
            matcher.observe_c5(packet)
        if matcher.has_outstanding_command:
            matcher.close_window(matcher.outstanding_window_end)
    for packet in pending:
        matcher.observe_c5(packet)
    return matcher


def match_sync_pulses(
    commands: Iterable[Mapping[str, Any]],
    packets: Iterable[Mapping[str, Any]],
) -> tuple[HostBoardAnchor, ...]:
    """Thin wrapper over :func:`_run_sync_pulse_matcher` that returns only
    the fitted anchors -- the shape most callers (and the tests) need. A
    caller that also needs the count of replies says are "dropped and
    counted" (never fabricated into a pairing) wants
    :func:`match_sync_pulses_with_dropped_count` instead.
    """

    return _run_sync_pulse_matcher(commands, packets).fit_anchors()


def match_sync_pulses_with_dropped_count(
    commands: Iterable[Mapping[str, Any]],
    packets: Iterable[Mapping[str, Any]],
) -> tuple[tuple[HostBoardAnchor, ...], int]:
    """Same matching pass as :func:`match_sync_pulses`, but also returns
    :attr:`SyncPulseMatcher.dropped_outside_window_count` -- the number of
    replies says were dropped (landed outside every open window, or the
    wrong packet type) and counted, never fabricated into a pairing. Exists
    so a caller assembling a persisted sync/pairing record (for example
    ``eeg.operational_qc.qc_record._fit_scale``) can carry that count into
    the record instead of it being visible only to a caller that talks to
    the matcher instance directly (previously only tests did this).
    """

    matcher = _run_sync_pulse_matcher(commands, packets)
    return matcher.fit_anchors(), matcher.dropped_outside_window_count


#: "'Sync verified' = >=2 matched anchors under this rule with drift within
#: +/-2,000 ppm." This is the QC-policy threshold value itself (owned by the
#: operator, CLAUDE.md section 5) -- this module only implements the
#: rule as specified; it does not set or revise the number.
SYNC_VERIFIED_MIN_ANCHOR_COUNT = 2
SYNC_VERIFIED_MAX_ABS_DRIFT_PPM = 2000.0


#: Reason text and class name for an anchor excluded as a half-value pulse.
HALF_VALUE_PULSE_REASON = "half_value_pulse"
_HALF_VALUE_PULSE_NOTE = (
    "decoded board time is exactly half of a value that lies on the clock line "
    "(BrainFlow averaged a real pair with a zero partner packet); excluded, "
    "never corrected"
)


@dataclass(frozen=True)
class ExcludedHalvedPulse:
    """One anchor dropped from the clock fit as a half-value pulse. Units:
    board times in ms; host times and residuals in s."""

    anchor_index: int
    anchor_identity: str
    sync_command_id: str | None
    packet_identity: str | None
    board_time_ms: int
    doubled_board_time_ms: int
    host_midpoint_s: float
    line_host_s_for_own_value: float
    line_host_s_for_doubled_value: float
    own_value_residual_s: float
    doubled_value_residual_s: float
    tolerance_s: float
    anchor_span_s: float
    max_abs_drift_ppm: float
    reference_line_drift_ppm: float
    reason: str = HALF_VALUE_PULSE_REASON
    note: str = _HALF_VALUE_PULSE_NOTE

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class HalvedPulseScreen:
    kept: tuple[HostBoardAnchor, ...]
    excluded: tuple[ExcludedHalvedPulse, ...]
    tolerance_s: float | None


def _theil_sen_line(points: Sequence[tuple[float, float]]) -> tuple[float, float] | None:
    """Robust line host_s = alpha + beta * board_ms (Theil-Sen: median of
    pairwise slopes, median intercept). ``None`` when no slope is defined."""

    slopes = [
        (y2 - y1) / (x2 - x1)
        for i, (x1, y1) in enumerate(points)
        for (x2, y2) in points[i + 1:]
        if x2 != x1
    ]
    if not slopes:
        return None
    beta = _median(slopes)
    alpha = _median([y - beta * x for x, y in points])
    return alpha, beta


def screen_halved_pulse_anchors(anchors: Iterable[HostBoardAnchor]) -> HalvedPulseScreen:
    """THE one place a halved pulse is recognised (live capture, per-run
    check and offline replay all reach it through
    :func:`evaluate_sync_verification`, :func:`evaluate_clock_check_trust` and
    ``eeg.operational_qc.qc_record._fit_scale``). Exclude only; never correct.

    An anchor is excluded when BOTH hold, against a line fitted through the
    OTHER anchors (leave-one-out, Theil-Sen so that two halved rows cannot
    drag it)

    (i) its own board time is off the line by more than ``tolerance_s``
    (ii) its DOUBLED board time lies on the line within ``tolerance_s``.

    ``tolerance_s = SYNC_VERIFIED_MAX_ABS_DRIFT_PPM * 1e-6 * anchor_span_s``
    -- the existing 2,000 ppm bound as a position tolerance over the anchor
    span (a 2,000 ppm clock moves 0.002 s per host second; board ms convert at
    the line's slope, ~0.001 s/ms). Real sample: span 115.99 s ->
    0.232 s; row 0 reads 19,861,779 ms, the line says ~39,723,556 ms, so (i)
    it is ~19,862 s off, (ii) 2 x 19,861,779 = 39,723,558 ms is 0.002 s off.

    No rescue of a bad clock: if the line through the others itself drifts
    more than the bound, nothing is excluded. Needs at least
    ``SYNC_VERIFIED_MIN_ANCHOR_COUNT`` other anchors. The decision for each
    anchor is made on the input set, so re-screening the kept anchors
    excludes nothing further.
    """

    values = tuple(anchors)
    if (
        len(values) < SYNC_VERIFIED_MIN_ANCHOR_COUNT + 1
        or any(item.status != "matched" or item.host_midpoint_s is None for item in values)
    ):
        return HalvedPulseScreen(values, (), None)
    points = [(float(item.board_time_ms), float(item.host_midpoint_s)) for item in values]
    span_s = max(y for _, y in points) - min(y for _, y in points)
    tolerance_s = SYNC_VERIFIED_MAX_ABS_DRIFT_PPM * 1e-6 * span_s
    excluded: list[ExcludedHalvedPulse] = []
    for index, item in enumerate(values):
        others = points[:index] + points[index + 1:]
        if len(others) < SYNC_VERIFIED_MIN_ANCHOR_COUNT:
            continue
        line = _theil_sen_line(others)
        if line is None:
            continue
        alpha, beta = line
        line_drift_ppm = (beta / 0.001 - 1.0) * 1_000_000.0
        if abs(line_drift_ppm) > SYNC_VERIFIED_MAX_ABS_DRIFT_PPM:
            continue  # the clock itself is not believed; do not rescue
        x, y = points[index]
        own_residual = y - (alpha + beta * x)
        doubled_residual = y - (alpha + beta * (2.0 * x))
        if abs(own_residual) > tolerance_s and abs(doubled_residual) <= tolerance_s:
            excluded.append(ExcludedHalvedPulse(
                anchor_index=index,
                anchor_identity=item.anchor_identity,
                sync_command_id=item.sync_command_id,
                packet_identity=item.packet_identity,
                board_time_ms=int(item.board_time_ms),
                doubled_board_time_ms=2 * int(item.board_time_ms),
                host_midpoint_s=y,
                line_host_s_for_own_value=alpha + beta * x,
                line_host_s_for_doubled_value=alpha + beta * 2.0 * x,
                own_value_residual_s=own_residual,
                doubled_value_residual_s=doubled_residual,
                tolerance_s=tolerance_s,
                anchor_span_s=span_s,
                max_abs_drift_ppm=SYNC_VERIFIED_MAX_ABS_DRIFT_PPM,
                reference_line_drift_ppm=line_drift_ppm,
            ))
    dropped = {item.anchor_index for item in excluded}
    kept = tuple(item for index, item in enumerate(values) if index not in dropped)
    return HalvedPulseScreen(kept, tuple(excluded), tolerance_s)


@dataclass(frozen=True)
class SyncVerificationResult:
    verified: bool
    anchor_count: int
    drift_ppm: float | None
    reason: str | None
    #: Halved pulses dropped before the fit (``ExcludedHalvedPulse`` dicts).
    excluded_halved_pulses: tuple[dict[str, Any], ...] = ()

    def to_dict(self) -> dict[str, Any]:
        record = asdict(self)
        if not record["excluded_halved_pulses"]:
            # Present only when a pulse was excluded (earlier shape otherwise).
            del record["excluded_halved_pulses"]
        return record


def evaluate_sync_verification(
    anchors: Iterable[HostBoardAnchor],
) -> SyncVerificationResult:
    """The single canonical "sync verified" verdict: >=2 matched anchors
    (as :func:`SyncPulseMatcher.fit_anchors`/:func:`match_sync_pulses`
    actually produced under the pairing rule above) AND drift within
    +/-2,000 ppm from :func:`fit_host_board_affine` over those anchors.

    Never a stale or hardcoded value: every field here is derived from the
    ``anchors`` passed in, on every call. A caller that wants to report
    "sync verified" to an operator must call this against the matcher's own
    output, not assert a boolean independently.
    """

    screen = screen_halved_pulse_anchors(anchors)
    values = screen.kept
    excluded = tuple(item.to_dict() for item in screen.excluded)
    if len(values) < SYNC_VERIFIED_MIN_ANCHOR_COUNT:
        return SyncVerificationResult(
            verified=False, anchor_count=len(values), drift_ppm=None,
            reason=f"fewer than {SYNC_VERIFIED_MIN_ANCHOR_COUNT} matched anchors",
            excluded_halved_pulses=excluded,
        )
    try:
        fit = fit_host_board_affine(values)
    except BoardTimeMappingError as exc:
        return SyncVerificationResult(
            verified=False, anchor_count=len(values), drift_ppm=None, reason=str(exc),
            excluded_halved_pulses=excluded,
        )
    if abs(fit.drift_ppm) > SYNC_VERIFIED_MAX_ABS_DRIFT_PPM:
        return SyncVerificationResult(
            verified=False, anchor_count=len(values), drift_ppm=fit.drift_ppm,
            reason=f"|drift| {abs(fit.drift_ppm):.1f} ppm exceeds {SYNC_VERIFIED_MAX_ABS_DRIFT_PPM} ppm",
            excluded_halved_pulses=excluded,
        )
    return SyncVerificationResult(
        verified=True, anchor_count=len(values), drift_ppm=fit.drift_ppm, reason=None,
        excluded_halved_pulses=excluded,
    )


#: (operator) the host-board clock check is TRUSTED only when
#: it was made on real hardware AND the single ping group has >=5 matched
#: pings with |drift| <= 2,000 ppm (round-trip midpoint fit). The ppm
#: ceiling is the same value above; the 5-anchor floor is its own.
CLOCK_CHECK_MIN_MATCHED_ANCHORS = 5
CLOCK_CHECK_MAX_ABS_DRIFT_PPM = SYNC_VERIFIED_MAX_ABS_DRIFT_PPM


@dataclass(frozen=True)
class ClockCheckTrust:
    trusted: bool
    active_source: str | None
    anchor_count: int
    drift_ppm: float | None
    reason: str | None
    excluded_halved_pulses: tuple[dict[str, Any], ...] = ()

    def to_dict(self) -> dict[str, Any]:
        record = {
            **asdict(self),
            "min_matched_anchors": CLOCK_CHECK_MIN_MATCHED_ANCHORS,
            "max_abs_drift_ppm": CLOCK_CHECK_MAX_ABS_DRIFT_PPM,
        }
        if not record["excluded_halved_pulses"]:
            # Present only when a pulse was excluded, so every stored record
            # without one keeps exactly its earlier shape.
            del record["excluded_halved_pulses"]
        return record


def evaluate_clock_check_trust(
    active_source: str | None,
    commands: Sequence[Mapping[str, Any]],
    packets: Sequence[Mapping[str, Any]],
    *,
    replayed: bool = False,
) -> ClockCheckTrust:
    """COMPUTED ``sync_provenance.hardware_verified`` -- never a
    stored or hardcoded value. True only when ``active_source`` is
    ``"hardware"`` AND the single ping group has >=5 matched anchors AND
    |drift| <= 2,000 ppm, over the unchanged matcher/fit. Never true for
    an emulator source, nor for a ``replayed`` sample (trust is established
    only by the capture itself, on the rig)."""

    source = None if active_source is None else str(active_source)
    if replayed:
        return ClockCheckTrust(False, source, 0, None, "replayed sample: the clock check is trusted only when made live on real hardware")
    if source != "hardware":
        return ClockCheckTrust(False, source, 0, None, f"active_source {source!r} is not real hardware")
    try:
        anchors, _dropped = match_sync_pulses_with_dropped_count(list(commands), list(packets))
    except BoardTimeMappingError as exc:
        return ClockCheckTrust(False, source, 0, None, str(exc))
    screen = screen_halved_pulse_anchors(anchors)
    anchors = screen.kept
    excluded = tuple(item.to_dict() for item in screen.excluded)
    count = len(anchors)
    if count < CLOCK_CHECK_MIN_MATCHED_ANCHORS:
        return ClockCheckTrust(
            False, source, count, None,
            f"{count} matched pings, fewer than {CLOCK_CHECK_MIN_MATCHED_ANCHORS}"
            + (f" (after excluding {len(excluded)} half-value pulse(s))" if excluded else ""),
            excluded,
        )
    try:
        fit = fit_host_board_affine(anchors)
    except BoardTimeMappingError as exc:
        return ClockCheckTrust(False, source, count, None, str(exc), excluded)
    if abs(fit.drift_ppm) > CLOCK_CHECK_MAX_ABS_DRIFT_PPM:
        return ClockCheckTrust(
            False, source, count, fit.drift_ppm,
            f"|drift| {abs(fit.drift_ppm):.1f} ppm exceeds {CLOCK_CHECK_MAX_ABS_DRIFT_PPM} ppm",
            excluded,
        )
    return ClockCheckTrust(True, source, count, fit.drift_ppm, None, excluded)


@dataclass(frozen=True)
class CrossPathPair:
    board_time_ms: int
    wireless_identity: str
    sd_identity: str


def pair_cross_path_board_times(
    wireless: Iterable[Mapping[str, Any]], sd: Iterable[Mapping[str, Any]],
) -> tuple[CrossPathPair, ...]:
    def index_unique(values: Iterable[Mapping[str, Any]], label: str) -> dict[int, str]:
        result: dict[int, str] = {}
        for item in values:
            coordinate = int(item["unwrapped_time_ms"])
            if coordinate in result:
                raise BoardTimeMappingError(f"duplicate {label} board-time coordinate {coordinate}")
            result[coordinate] = str(item["source_identity"])
        return result

    wireless_index = index_unique(wireless, "wireless")
    sd_index = index_unique(sd, "SD")
    return tuple(
        CrossPathPair(coordinate, wireless_index[coordinate], sd_index[coordinate])
        for coordinate in sorted(wireless_index.keys() & sd_index.keys())
    )


def compare_alignment_methods(
    existing: Mapping[str, Any], board_time_assisted: Mapping[str, Any],
) -> dict[str, Any]:
    """Compare frozen semantic-affine and candidate board-assisted summaries."""

    fields = (
        "anchor_count", "temporal_span_s", "effective_sd_sample_rate_hz",
        "clock_drift_ppm", "residual_rms_s", "residual_median_abs_s",
        "residual_p95_abs_s", "residual_max_abs_s",
    )
    metrics = {
        name: {
            "existing": existing.get(name),
            "board_time_assisted": board_time_assisted.get(name),
        }
        for name in fields
    }
    old_bounds = dict(existing.get("epoch_sample_selections") or {})
    new_bounds = dict(board_time_assisted.get("epoch_sample_selections") or {})
    boundary_rows = []
    count_disagreements = 0
    for identity in sorted(old_bounds.keys() | new_bounds.keys()):
        old = old_bounds.get(identity)
        new = new_bounds.get(identity)
        if old is None or new is None:
            count_disagreements += 1
            boundary_rows.append({"epoch_identity": identity, "status": "missing_method_selection"})
            continue
        old_start, old_end = (int(old[0]), int(old[1]))
        new_start, new_end = (int(new[0]), int(new[1]))
        if (old_start, old_end) != (new_start, new_end):
            count_disagreements += 1
        rate = float(board_time_assisted.get("effective_sd_sample_rate_hz") or 250.0)
        boundary_rows.append({
            "epoch_identity": identity,
            "existing_start": old_start,
            "existing_end": old_end,
            "board_start": new_start,
            "board_end": new_end,
            "start_disagreement_samples": new_start - old_start,
            "end_disagreement_samples": new_end - old_end,
            "start_disagreement_ms": (new_start - old_start) * 1000.0 / rate,
            "end_disagreement_ms": (new_end - old_end) * 1000.0 / rate,
        })
    return {
        "schema_version": "dual_alignment_comparison.v1",
        "policy": "frozen_pre_integrated_phantom_comparison.v1",
        "existing_semantic_affine_remains_authoritative": True,
        "metrics": metrics,
        "epoch_count_disagreements": count_disagreements,
        "boundary_disagreements": boundary_rows,
        "selection_decision": "comparison_only_no_automatic_promotion",
    }


__all__ = [
    "BOARD_TIME_CLOCK_DOMAIN", "BoardTimeMappingError", "BoardTimeObservation",
    "BoardTimeStatus", "BoardTimeUnwrapper", "CrossPathPair", "HostBoardAffineFit",
    "HostBoardAnchor", "SDBoardTimeRow", "SyncAnchorStatus", "SyncPulseEvidence",
    "SyncPulseMatcher", "SyncVerificationResult", "SYNC_VERIFIED_MIN_ANCHOR_COUNT",
    "ClockCheckTrust", "evaluate_clock_check_trust", "ExcludedHalvedPulse", "HalvedPulseScreen",
    "HALF_VALUE_PULSE_REASON", "screen_halved_pulse_anchors", "CLOCK_CHECK_MIN_MATCHED_ANCHORS", "CLOCK_CHECK_MAX_ABS_DRIFT_PPM",
    "SYNC_VERIFIED_MAX_ABS_DRIFT_PPM", "WirelessBoardTimeRow",
    "compare_alignment_methods", "evaluate_sync_verification", "fit_host_board_affine",
    "map_daisy_adjacent_average_rows", "map_sd_board_times", "match_sync_pulses",
    "match_sync_pulses_with_dropped_count",
    "pair_cross_path_board_times", "unwrap_packet_board_times",
]
