"""Live sync-pulse command/response driver for ``operational_qc_sample.v1``'s
``sync`` block (one ping group, ``sync.clock_check``; closes the gap flagged at length in
``eeg.acquisition.operational_qc_live_sample``'s module docstring).

**What this closes.** ``eeg.acquisition.board_time.match_sync_pulses`` /
``fit_host_board_affine`` (both UNCHANGED, black-box -- this module never
edits either) require a sequence of host-timestamped sync-pulse *commands*
matched against board-time-stamped C5 *response packets*. Until this module,
nothing in this codebase issued that command or read back that response --
every existing test fixture, including
``tests/test_aud15_03_qc_record.py``'s ``_make_sync_sample``, hand-constructs
synthetic ``sync`` data rather than deriving it from a live capture.

**What this module drives.** The documented stock Cyton
``b"<"`` command (``timestamp_enable`` in
``eeg.testing.cyton_aux_probe._case_commands``'s own naming for
``ProbeCase.B_TIMESTAMP_RAW_AUX``/``F_REPEATED_TIMESTAMP_SYNC``) each call
both enables timestamp mode and, when timestamp mode is already active,
triggers a fresh board-time-stamped ``C5``
(``CytonStopByte.TIMESTAMP_SET_RAW_AUX``) response packet
(``eeg.acquisition.cyton_packets.ParsedCytonPacket.is_timestamp_sync_packet``).
This module issues that command through the
``eeg.testing.cyton_aux_probe.ProbeAdapter`` protocol
(``open``/``close``/``write``/``collect_packets``/``identity``) -- the same
protocol ``eeg.testing.cyton_aux_probe.run_probe_matrix`` already drives, so
this module works unchanged against both
``eeg.testing.cyton_aux_probe.StockCytonSerialProbeAdapter`` (real hardware)
and ``emulators.cyton_aux_probe_adapter.EmulatedCytonAuxProbeAdapter``
(tested here).

**Scope of this round's dispatch.** This item is scoped to the emulator
marker path only. Whether a real-hardware ``ProbeAdapter`` (raw serial) can
share the same physical Cyton connection concurrently with the BrainFlow
session ``eeg.acquisition.operational_qc_live_sample`` already reads
raw-AUX windows through is a genuinely separate hardware-session question,
not answered or assumed here -- this module is built and tested against the
``ProbeAdapter`` protocol in isolation, exactly as the dispatch asked.

**Real board: one session, never a second serial handle** (hardware
session 5, answering the review's concurrency
heads-up). On the real rig the adapter is
``eeg.acquisition.brainflow_session_sync_adapter.BrainFlowSessionSyncProbeAdapter``:
``<`` goes through the BrainFlow session that already owns the serial port
(``BrainFlowManager.send_board_command`` -> ``config_board``), and response
packets are read from a copy of the server stream loop's own drained rows.
Such an adapter declares ``stream_lifecycle_owned_by_session = True``; this
driver then never sends ``s``/``b`` (which would stop the live stream under
BrainFlow), and restores timestamp mode off with ``>`` when it finishes. An
adapter may also provide ``collect_packets_async``, which this driver
awaits so the event loop -- and the stream loop that feeds the adapter --
keeps running between polls.

**Refuse, never fabricate.** A command whose response window closes with no
matching C5 packet is recorded honestly as a command with no matched packet
(``match_sync_pulses`` marks it ``timed_out``, not a fabricated anchor) --
this module never invents a packet or pads a board-time value to make a
window "succeed".

**Keep every reply; the matcher decides (Astra R-01).** For each ``<`` the driver listens for its whole poll window and
records every timestamp-set (C3/C5) reply it collects there -- never only
the first or the last. If more than one reply falls inside the matcher's
own response window, ``board_time.SyncPulseMatcher.close_window`` refuses
that command as ``ambiguous`` and it yields no anchor. The driver records no
sample-counter continuity verdict: the real-rig adapter forwards only
timestamp-set rows, so continuity is not observable from what it is handed

**Absolute schedule (press-4 fix).** Ping ``i`` is sent at
``t0 + i x interval`` (``interval`` = ``span_s / pulse_count`` = 2.0 s) on
the monotonic clock; time spent listening for a reply comes OUT of the gap,
never on top of it. A slot already past when its ping is due is sent
immediately and recorded late (``sent_late``/``lateness_s``); no ping is
skipped and no later ping is shifted. Evidence recorded: per command
``scheduled_monotonic_time``, ``lateness_s`` (send minus scheduled) and
``sent_late``; per group ``schedule`` (``elapsed_s``, ``lateness_max_s``,
``late_count``, ``interval_s``, ``bound_s``). Older samples without these
fields load unchanged (the reader uses only ``commands``/``packets``).

**Bounded run time.** Every capture call runs under an explicit
``asyncio.wait_for`` wall-clock bound, sized to the schedule by
:func:`sync_pulse_schedule_bound_s`: last slot ``(n-1) x interval`` + the
longest listen (``response_window_s`` + one ``collect_timeout_s`` poll) +
:data:`DEFAULT_SCALE_TIMEOUT_PAD_S`. For the group: 118 + 1.0 + 0.25 +
20 = 139.25 s (the per-scale bound); the whole-capture bound
:data:`DEFAULT_MAX_DURATION_S` adds one more pad for session open/close =
159.25 s, so the inner bound can never exceed the outer one. (The old
sleep-then-listen loop really took 150-165 s against a 140 s bound.) A
capture that runs past its bound raises :class:`LiveSyncPulseDriverError`
rather than running open-ended.
"""

from __future__ import annotations

import asyncio
import time
from typing import Any, Callable, Sequence

from eeg.acquisition.cyton_packets import parse_cyton_packet
from eeg.testing.cyton_aux_probe import ProbeAdapter

# (operator) the quality-limits press measures the host-board
# clock link with ONE ping group -- 60 pings, one every 2 s (120 s span) --
# after the 30 s recording. The earlier 7-ping/6 s "drill" group and the
# 15-ping/60 s "baseline" group are retired.
CLOCK_CHECK_LABEL = "clock_check"
CLOCK_CHECK_PING_COUNT = 60
CLOCK_CHECK_PING_SPACING_S = 2.0
CLOCK_CHECK_SPAN_S = CLOCK_CHECK_PING_COUNT * CLOCK_CHECK_PING_SPACING_S  # 120.0

DEFAULT_COLLECT_TIMEOUT_S = 0.25
DEFAULT_RESPONSE_WINDOW_S = 1.0
DEFAULT_SCALE_TIMEOUT_PAD_S = 20.0
_MAX_EXTRA_POLLS = 8


def sync_pulse_schedule_bound_s(
    *,
    pulse_count: int,
    span_s: float,
    collect_timeout_s: float = DEFAULT_COLLECT_TIMEOUT_S,
    response_window_s: float = DEFAULT_RESPONSE_WINDOW_S,
    pad_s: float = DEFAULT_SCALE_TIMEOUT_PAD_S,
) -> float:
    """Per-scale bound for the absolute ping schedule: last slot
    ``(pulse_count - 1) x span_s / pulse_count`` + longest listen
    (``response_window_s`` + one ``collect_timeout_s`` poll) + ``pad_s``."""

    last_slot_s = (pulse_count - 1) * (span_s / pulse_count)
    return last_slot_s + response_window_s + collect_timeout_s + pad_s


# 118 + 1.0 + 0.25 + 20 = 139.25 s per scale; one more pad for session
# open/close = 159.25 s for the whole capture. Explicit, never open-ended.
DEFAULT_MAX_DURATION_S = (
    sync_pulse_schedule_bound_s(
        pulse_count=CLOCK_CHECK_PING_COUNT, span_s=CLOCK_CHECK_SPAN_S
    )
    + DEFAULT_SCALE_TIMEOUT_PAD_S
)


class LiveSyncPulseDriverError(RuntimeError):
    """Raised when a live sync-pulse capture cannot honestly complete
    (bounded-run-time exceeded, or the adapter/protocol misbehaves) --
    never raised for an individual missed pulse, which is recorded as an
    unmatched command instead of failing the whole capture."""


async def _collect(adapter: ProbeAdapter, timeout_s: float) -> list[tuple[bytes, float, float]]:
    """``collect_packets_async`` when the adapter has one (it must yield
    to the event loop while waiting), else the protocol's own synchronous
    ``collect_packets``."""

    collect_async = getattr(adapter, "collect_packets_async", None)
    if collect_async is not None:
        return list(await collect_async(timeout_s))
    return list(adapter.collect_packets(timeout_s))


def _write_status(write_result: Any) -> str:
    """review: never let raw ``bytes`` reach the JSON sample."""

    if not write_result:
        return "ok"
    if isinstance(write_result, (bytes, bytearray)):
        return bytes(write_result).decode("ascii", errors="replace")
    return str(write_result)


def _timestamp_set_replies(
    collected: Sequence[tuple[bytes, float, float]], *, poll_index: int,
) -> list[dict[str, Any]]:
    """Every timestamp-set (C3/C5) reply in one collect, in arrival order,
    with its identity as decoded: sample counter and the decoded 33-byte
    packet (Astra R-01). No continuity verdict is derived here: an adapter
    may forward only timestamp-set packets (the BrainFlow session adapter
    does), so the packet before a reply is not necessarily its neighbour on
    the wire."""

    replies: list[dict[str, Any]] = []
    for raw, host_wall, host_monotonic in collected:
        try:
            parsed = parse_cyton_packet(raw)
        except ValueError:
            continue
        if not parsed.is_timestamp_sync_packet:
            continue
        replies.append({
            "parsed": parsed,
            "host_receive_wall_time": host_wall,
            "host_receive_monotonic_time": host_monotonic,
            "collect_poll_index": poll_index,
            "sample_counter": int(parsed.sample_counter),
            # The packet as handed to parse_cyton_packet. On the real rig the
            # BrainFlow session adapter REBUILDS it from a BrainFlow row
            # (zeroed ADS bytes, recovered AUX bytes), so it is never raw
            # serial evidence -- hence "decoded", not "raw".
            "decoded_packet_hex": parsed.raw_packet_hex,
        })
    return replies


async def capture_sync_pulse_scale(
    adapter: ProbeAdapter,
    *,
    pulse_count: int,
    span_s: float,
    scale_label: str,
    semantic_event_identity: str | None = None,
    collect_timeout_s: float = DEFAULT_COLLECT_TIMEOUT_S,
    response_window_s: float = DEFAULT_RESPONSE_WINDOW_S,
    max_duration_s: float | None = None,
    sleep: Callable[[float], Any] | None = None,
    clock: Callable[[], float] | None = None,
) -> dict[str, Any]:
    """Issue ``pulse_count`` ``b"<"`` sync-pulse commands spaced evenly over
    ``span_s`` seconds against ``adapter`` (already open and streaming --
    see :func:`capture_clock_check_sync` for the lifecycle wrapper),
    and read back each command's board-time-stamped C5 response.

    Returns ``{"commands": [...], "packets": [...]}`` in the exact shape
    ``eeg.acquisition.board_time.match_sync_pulses``/``fit_host_board_affine``
    already expect (also the shape
    ``tests/test_aud15_03_qc_record.py``'s ``_make_sync_sample`` hand-builds
    for its synthetic fixtures) -- unmatched pulses contribute a command with
    no corresponding packet, which ``match_sync_pulses`` itself classifies as
    ``timed_out`` rather than a fabricated anchor.
    """

    if pulse_count < 2:
        raise LiveSyncPulseDriverError(
            "pulse_count must be at least 2 -- fit_host_board_affine requires "
            "two or more anchors"
        )
    if span_s <= 0.0:
        raise LiveSyncPulseDriverError("span_s must be positive")

    sleeper = sleep
    if sleeper is None:
        sleeper = asyncio.sleep
    now = clock if clock is not None else time.monotonic

    bound = float(max_duration_s) if max_duration_s is not None else (
        sync_pulse_schedule_bound_s(
            pulse_count=pulse_count,
            span_s=span_s,
            collect_timeout_s=collect_timeout_s,
            response_window_s=response_window_s,
        )
    )

    async def _run() -> dict[str, Any]:
        interval_s = span_s / pulse_count
        commands: list[dict[str, Any]] = []
        packets: list[dict[str, Any]] = []
        t0 = now()
        late_count = 0
        lateness_max_s = 0.0

        for index in range(pulse_count):
            scheduled = t0 + index * interval_s
            sent_late = False
            if index > 0:
                remaining = scheduled - now()
                if remaining > 0.0:
                    await sleeper(remaining)
                else:
                    sent_late = True

            send_wall = time.time()
            send_monotonic = now()
            lateness_s = send_monotonic - scheduled
            # A slot already past when the ping was due: sent immediately
            # (no sleep above), recorded late; later pings keep their slots.
            if sent_late:
                late_count += 1
            lateness_max_s = max(lateness_max_s, lateness_s)
            write_result = adapter.write(b"<")
            # This driver's OWN listen deadline -- how long it, locally,
            # keeps collecting from the adapter after this pulse. Since
            # Astra R-01 it always listens until this deadline (or the
            # extra-poll cap), whether or not a reply has arrived, and keeps
            # every timestamp-set reply it collects. This is deliberately NOT written
            # into the command dict below:, eeg.acquisition.board_time.match_sync_pulses/
            # SyncPulseMatcher opens each command's own response window at
            # its own send time and sizes it with the matcher's own
            # adaptive 10x-median-matched-round-trip rule (capped at 0.5s)
            # -- it no longer derives a window from the *next* command's
            # send time, and a caller-supplied response_window_start/end is
            # ignored even if present (the same shape
            # tests/test_aud15_03_qc_record.py's _make_sync_sample and
            # tests/test_board_time_sync.py's own fixtures already use).
            # This driver's own inter-pulse cadence (span_s / pulse_count,
            # above) still has to stay wider than the matcher's window cap
            # or one pulse's window can swallow the next pulse's reply --
            #   for the open question of whether that
            # relationship should be asserted here.
            poll_deadline = send_monotonic + max(collect_timeout_s, response_window_s)

            # Astra R-01: keep listening through the
            # WHOLE poll window and retain EVERY timestamp-set reply seen in
            # it -- never stop at, or keep only, the first (or last). Whether
            # a window with more than one eligible reply is ambiguous is the
            # matcher's decision (board_time.SyncPulseMatcher.close_window),
            # never this capture's.
            replies = _timestamp_set_replies(
                await _collect(adapter, collect_timeout_s), poll_index=0,
            )
            polls = 0
            while now() < poll_deadline and polls < _MAX_EXTRA_POLLS:
                polls += 1
                replies.extend(_timestamp_set_replies(
                    await _collect(adapter, collect_timeout_s), poll_index=polls,
                ))

            command_identity = f"{scale_label}:sync:{index}"
            commands.append({
                "command_identity": command_identity,
                "sync_command_id": command_identity,
                "semantic_event_identity": semantic_event_identity,
                "host_send_wall_time": send_wall,
                "host_send_time_s": send_monotonic,
                "host_send_monotonic_time": send_monotonic,
                "serial_write_result": _write_status(write_result),
                "expected_packet_type": "C5",
                "scheduled_monotonic_time": scheduled,
                "lateness_s": round(lateness_s, 6),
                "sent_late": sent_late,
            })

            # Every timestamp-set reply collected during this command's
            # listen is recorded (Astra R-01); zero, one or several -- the
            # matcher classifies the command (timed_out / matched /
            # ambiguous) against its OWN, narrower response window.
            reply_identities: list[str] = []
            replies_without_board_time = 0
            for reply in replies:
                parsed = reply["parsed"]
                if parsed.board_time_ms_raw is None:
                    # A timestamp-set footer with no board time: never
                    # fabricate one; counted on the command, not a packet.
                    replies_without_board_time += 1
                    continue
                # One counter: ``reply_ordinal`` k is this
                # reply's position among the RECORDED replies of this
                # command, and the identity suffix uses the same k. The
                # first keeps the historical ``<scale>:packet:<i>``; any
                # further one is ``<scale>:packet:<i>:<k>``.
                reply_ordinal = len(reply_identities)
                packet_identity = (
                    f"{scale_label}:packet:{index}"
                    if reply_ordinal == 0
                    else f"{scale_label}:packet:{index}:{reply_ordinal}"
                )
                reply_identities.append(packet_identity)
                receive_monotonic = reply["host_receive_monotonic_time"]
                packets.append({
                    "packet_identity": packet_identity,
                    "source_identity": packet_identity,
                    "packet_ordinal": index,
                    "reply_ordinal": reply_ordinal,
                    "board_time_ms": int(parsed.board_time_ms_raw),
                    "host_receive_wall_time": reply["host_receive_wall_time"],
                    "host_receive_time_s": receive_monotonic,
                    "host_receive_monotonic_time": receive_monotonic,
                    "packet_continuity_status": "accepted",
                    # Identity of this reply as decoded (record only; the
                    # matcher's eligibility rule reads
                    # packet_continuity_status above, unchanged).
                    "sample_counter": reply["sample_counter"],
                    "decoded_packet_hex": reply["decoded_packet_hex"],
                    "collect_poll_index": reply["collect_poll_index"],
                    # Hardware session 6: the real Cyton+Daisy interleaves its
                    # normal accel/raw-AUX packet cycle even with timestamp mode
                    # on, so a '<' response legitimately arrives as EITHER a C5
                    # (TIMESTAMP_SET_RAW_AUX) or a C3 (TIMESTAMP_SET_ACCEL)
                    # footer -- `_timestamp_set_replies` accepts both via
                    # `is_timestamp_sync_packet`, and both carry a genuine
                    # board-time value (only the reused bytes 0-1 differ:
                    # raw-AUX vs accel code+value).
                    #
                    # Record the OBSERVED spelling honestly (`parsed.packet_type`,
                    # e.g. "timestamp_set_accel" for a real C3 footer) rather than
                    # rewriting it to a fixed "C5" label -- the durable QC record
                    # must never assert a packet type that did not occur. This
                    # driver previously hard-coded "C5" here for every response
                    # (including real C3 ones) purely so
                    # `eeg.acquisition.board_time.match_sync_pulses`'s equality
                    # check against `expected_packet_type` would accept it;
                    # `board_time.SyncPulseMatcher._packet_type`'s alias table
                    # (UNCHANGED matching/pairing logic; only its normalization
                    # dict gained the missing C3 spellings) now folds a genuine
                    # C3 response into the same accepted class instead, so this
                    # module no longer needs to fabricate the label to get a
                    # match. Both timestamp-set special packet types (C3
                    # "timestamp_set_accel" and C5 "timestamp_set_raw_aux") are
                    # valid sync-pulse responses; Hardware Session 6 showed the
                    # real board answering with C3.
                    "packet_type": parsed.packet_type,
                })
            # Replies collected during this command's listen (the driver's
            # ~1.0-1.25 s window, NOT the matcher's <=0.5 s response
            # window) a count of 2 can sit beside a MATCHED status when the
            # second reply fell outside the matcher's window.
            commands[-1]["timestamp_set_reply_count"] = len(replies)
            commands[-1]["timestamp_set_reply_identities"] = reply_identities
            commands[-1]["timestamp_set_replies_without_board_time"] = replies_without_board_time

        return {
            "commands": commands,
            "packets": packets,
            "schedule": {
                "interval_s": interval_s,
                "t0_monotonic_time": t0,
                "elapsed_s": round(now() - t0, 6),
                "lateness_max_s": round(lateness_max_s, 6),
                "late_count": late_count,
                "bound_s": bound,
            },
        }

    try:
        return await asyncio.wait_for(_run(), timeout=bound)
    except asyncio.TimeoutError as exc:
        raise LiveSyncPulseDriverError(
            f"live sync-pulse capture for scale {scale_label!r} exceeded its "
            f"bounded run time of {bound}s"
        ) from exc


async def capture_clock_check_sync(
    adapter: ProbeAdapter,
    *,
    ping_count: int = CLOCK_CHECK_PING_COUNT,
    span_s: float = CLOCK_CHECK_SPAN_S,
    collect_timeout_s: float = DEFAULT_COLLECT_TIMEOUT_S,
    response_window_s: float = DEFAULT_RESPONSE_WINDOW_S,
    max_duration_s: float | None = None,
    sleep: Callable[[float], Any] | None = None,
    clock: Callable[[], float] | None = None,
) -> dict[str, Any]:
    """Drive the single ping group through one ``ProbeAdapter``
    session: opens it, puts it into a known stopped+restreamed state, runs
    the one group (60 pings, one every 2 s, 120 s span), then stops the
    stream and closes the adapter.

    Bounded at ``max_duration_s`` (default: the schedule bound plus one pad
    :data:`DEFAULT_MAX_DURATION_S` for the group); raises :class:`LiveSyncPulseDriverError`
    on overrun rather than running open-ended.

    Returns ``{"commands": [...], "packets": [...], "schedule": {...}}`` --
    directly assignable to an ``operational_qc_sample.v1`` document's
    ``sync.clock_check`` (the reader uses only commands/packets).
    """

    scale_bound = sync_pulse_schedule_bound_s(
        pulse_count=ping_count,
        span_s=span_s,
        collect_timeout_s=collect_timeout_s,
        response_window_s=response_window_s,
    )
    bound = float(max_duration_s) if max_duration_s is not None else (
        scale_bound + DEFAULT_SCALE_TIMEOUT_PAD_S
    )

    session_owned = bool(getattr(adapter, "stream_lifecycle_owned_by_session", False))

    async def _run() -> dict[str, Any]:
        adapter.open()
        try:
            if not session_owned:
                adapter.write(b"s")
                adapter.write(b"b")

            group = await capture_sync_pulse_scale(
                adapter,
                pulse_count=ping_count,
                span_s=span_s,
                scale_label=CLOCK_CHECK_LABEL,
                semantic_event_identity="operational_qc_clock_check",
                collect_timeout_s=collect_timeout_s,
                response_window_s=response_window_s,
                max_duration_s=min(scale_bound, bound),
                sleep=sleep,
                clock=clock,
            )
        finally:
            try:
                # A session-owned stream keeps running: only timestamp mode
                # is switched back off. A raw adapter owns its own stream.
                adapter.write(b">" if session_owned else b"s")
            finally:
                adapter.close()

        return group

    try:
        return await asyncio.wait_for(_run(), timeout=bound)
    except asyncio.TimeoutError as exc:
        raise LiveSyncPulseDriverError(
            f"live clock-check sync-pulse capture exceeded its bounded "
            f"run time of {bound}s"
        ) from exc


__all__ = [
    "LiveSyncPulseDriverError",
    "CLOCK_CHECK_LABEL",
    "CLOCK_CHECK_PING_COUNT",
    "CLOCK_CHECK_PING_SPACING_S",
    "CLOCK_CHECK_SPAN_S",
    "DEFAULT_COLLECT_TIMEOUT_S",
    "DEFAULT_RESPONSE_WINDOW_S",
    "DEFAULT_SCALE_TIMEOUT_PAD_S",
    "DEFAULT_MAX_DURATION_S",
    "sync_pulse_schedule_bound_s",
    "capture_sync_pulse_scale",
    "capture_clock_check_sync",
]
