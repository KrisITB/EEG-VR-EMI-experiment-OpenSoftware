"""D-60 ping-schedule fix (hardware session 7, press 4).

On the rig the single 60-ping group was refused with "exceeded its bounded
run time of 140.0s": each ping slept ``interval`` and THEN listened (0.25 s
to the 1.0 s response window when no reply came, about half the time), so the
group really took ~118 s + 60 x (0.25-1.25 s) = 150-165 s. The instant
emulator never showed it.

These tests drive the real driver on a VIRTUAL clock (injected ``clock`` and
``sleep``) with an adapter that behaves like the rig: 20-70 ms reply latency
and about half the pings never answered, running the full poll deadline.
"""

from __future__ import annotations

import asyncio
import random

import pytest

from eeg.acquisition.board_time import fit_host_board_affine, match_sync_pulses
from eeg.acquisition.cyton_packets import CytonStopByte
from eeg.acquisition.live_sync_pulse_driver import (
    CLOCK_CHECK_LABEL,
    CLOCK_CHECK_PING_COUNT,
    CLOCK_CHECK_PING_SPACING_S,
    DEFAULT_COLLECT_TIMEOUT_S,
    DEFAULT_MAX_DURATION_S,
    DEFAULT_RESPONSE_WINDOW_S,
    DEFAULT_SCALE_TIMEOUT_PAD_S,
    LiveSyncPulseDriverError,
    capture_clock_check_sync,
    capture_sync_pulse_scale,
    sync_pulse_schedule_bound_s,
)
from emulators.cyton_aux_packets import build_cyton_packet
from eeg.operational_qc.qc_record import fit_operational_qc_sample_sync

pytestmark = pytest.mark.tier1

OLD_REFUSED_BOUND_S = 140.0  # the bound the rig refused the press at


class VirtualClock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.now += max(0.0, seconds)
        await asyncio.sleep(0)


class RigLikeAdapter:
    """Reply latency 20-70 ms for answered pings; ~50 % of pings are never
    answered (so the driver polls to its full deadline). ``write_stall`` maps
    a ping index to extra virtual seconds the write blocks for."""

    def __init__(self, clock: VirtualClock, *, seed: int = 7, write_stall=None,
                 reply_probability: float = 0.5) -> None:
        self.clock = clock
        self.rng = random.Random(seed)
        self.reply_probability = reply_probability
        self.write_stall = dict(write_stall or {})
        self.opened = False
        self.pings = 0
        self.pending: float | None = None

    def open(self) -> None:
        self.opened = True

    def close(self) -> None:
        self.opened = False

    def write(self, command: bytes):
        if command == b"<":
            index = self.pings
            self.pings += 1
            self.clock.now += self.write_stall.get(index, 0.0)
            answered = self.rng.random() < self.reply_probability
            self.pending = self.clock.now + self.rng.uniform(0.020, 0.070) if answered else None
        return b""

    def collect_packets(self, timeout_s: float):  # protocol requirement
        raise AssertionError("async path expected")

    async def collect_packets_async(self, timeout_s: float):
        await asyncio.sleep(0)
        deadline = self.clock.now + timeout_s
        if self.pending is not None and self.pending <= deadline:
            self.clock.now = max(self.clock.now, self.pending)
            board_ms = int(self.clock.now * 1000)
            self.pending = None
            raw = build_cyton_packet(
                sample_counter=1,
                stop_byte=int(CytonStopByte.TIMESTAMP_SET_RAW_AUX),
                raw_aux_bytes=(0, 0, *(board_ms & 0xFFFFFFFF).to_bytes(4, "big")),
            )
            return [(raw, self.clock.now, self.clock.now)]
        self.clock.now = deadline
        return []


class HungAdapter(RigLikeAdapter):
    async def collect_packets_async(self, timeout_s: float):
        await asyncio.sleep(30)
        return []


def _run_group(adapter, clock, **kwargs):
    return asyncio.run(capture_clock_check_sync(adapter, sleep=clock.sleep, clock=clock, **kwargs))


def test_GREEN_bound_is_explicit_and_sized_to_the_schedule():
    last_slot = (CLOCK_CHECK_PING_COUNT - 1) * CLOCK_CHECK_PING_SPACING_S
    listen = DEFAULT_RESPONSE_WINDOW_S + DEFAULT_COLLECT_TIMEOUT_S
    assert last_slot == 118.0
    scale_bound = sync_pulse_schedule_bound_s(
        pulse_count=CLOCK_CHECK_PING_COUNT, span_s=120.0,
        collect_timeout_s=DEFAULT_COLLECT_TIMEOUT_S, response_window_s=DEFAULT_RESPONSE_WINDOW_S)
    assert scale_bound == last_slot + listen + DEFAULT_SCALE_TIMEOUT_PAD_S
    # the outer bound is never smaller than the inner one's need (plus
    # session open/close overhead pad)
    assert DEFAULT_MAX_DURATION_S == scale_bound + DEFAULT_SCALE_TIMEOUT_PAD_S
    assert DEFAULT_MAX_DURATION_S > scale_bound


def test_GREEN_group_completes_inside_the_bound_on_a_rig_like_adapter():
    clock = VirtualClock()
    adapter = RigLikeAdapter(clock)
    start = clock.now
    result = _run_group(adapter, clock)
    elapsed = clock.now - start
    assert len(result["commands"]) == CLOCK_CHECK_PING_COUNT
    assert elapsed <= DEFAULT_MAX_DURATION_S
    assert elapsed < OLD_REFUSED_BOUND_S
    # last slot 118 s + the last ping's listen (<= response window + one poll)
    assert elapsed <= 118.0 + DEFAULT_RESPONSE_WINDOW_S + DEFAULT_COLLECT_TIMEOUT_S + 0.01
    assert 0 < len(result["packets"]) < CLOCK_CHECK_PING_COUNT  # ~half unanswered
    assert adapter.opened is False


def test_RED_old_sleep_then_listen_shape_exceeds_140s_and_new_schedule_does_not():
    """Reproduces the press-4 failure: sleep(interval) then send+listen."""
    clock = VirtualClock()
    adapter = RigLikeAdapter(clock)
    start = clock.now

    async def old_loop():
        for index in range(CLOCK_CHECK_PING_COUNT):
            if index:
                await clock.sleep(CLOCK_CHECK_PING_SPACING_S)
            adapter.write(b"<")
            deadline = clock.now + DEFAULT_RESPONSE_WINDOW_S
            got = await adapter.collect_packets_async(DEFAULT_COLLECT_TIMEOUT_S)
            while not got and clock.now < deadline:
                got = await adapter.collect_packets_async(DEFAULT_COLLECT_TIMEOUT_S)

    asyncio.run(old_loop())
    old_elapsed = clock.now - start
    assert old_elapsed > OLD_REFUSED_BOUND_S

    clock2 = VirtualClock()
    start2 = clock2.now
    _run_group(RigLikeAdapter(clock2), clock2)
    assert clock2.now - start2 < OLD_REFUSED_BOUND_S


def test_GREEN_sends_sit_on_the_2s_grid():
    clock = VirtualClock()
    result = _run_group(RigLikeAdapter(clock), clock)
    commands = result["commands"]
    t0 = commands[0]["host_send_monotonic_time"]
    for index, command in enumerate(commands):
        assert command["host_send_monotonic_time"] - t0 == pytest.approx(
            index * CLOCK_CHECK_PING_SPACING_S, abs=0.01)
        assert command["scheduled_monotonic_time"] - t0 == pytest.approx(
            index * CLOCK_CHECK_PING_SPACING_S, abs=1e-9)
        assert command["lateness_s"] == pytest.approx(0.0, abs=0.01)
        assert command["sent_late"] is False
    schedule = result["schedule"]
    assert schedule["late_count"] == 0
    assert schedule["lateness_max_s"] == pytest.approx(0.0, abs=0.01)
    assert 118.0 <= schedule["elapsed_s"] <= 119.3
    assert schedule["bound_s"] == DEFAULT_MAX_DURATION_S - DEFAULT_SCALE_TIMEOUT_PAD_S


def test_GREEN_late_slot_is_sent_immediately_recorded_and_later_pings_not_shifted():
    clock = VirtualClock()
    # ping 3's write stalls 2.5 s: its listen then runs past slot 4 (8 s).
    adapter = RigLikeAdapter(clock, reply_probability=0.0, write_stall={3: 2.5})
    result = _run_group(adapter, clock)
    commands = result["commands"]
    assert len(commands) == CLOCK_CHECK_PING_COUNT  # none skipped
    t0 = commands[0]["host_send_monotonic_time"]
    late = [c for c in commands if c["sent_late"]]
    assert late, "a slot that was already past must be recorded as late"
    first_late = commands[4]
    assert first_late["sent_late"] is True
    assert first_late["lateness_s"] > 0.5
    # sent immediately: right after ping 3's listen finished, not re-slept
    assert first_late["host_send_monotonic_time"] - t0 < 4 * 2.0 + first_late["lateness_s"] + 0.01
    # the cascade recovers: pings from the first on-time slot return to the grid
    for index in range(8, CLOCK_CHECK_PING_COUNT):
        assert commands[index]["sent_late"] is False
        assert commands[index]["host_send_monotonic_time"] - t0 == pytest.approx(index * 2.0, abs=0.01)
    assert result["schedule"]["late_count"] == len(late)
    assert result["schedule"]["lateness_max_s"] == pytest.approx(
        max(c["lateness_s"] for c in commands), abs=1e-6)


def test_RED_bound_still_fires_on_a_genuinely_hung_adapter():
    clock = VirtualClock()
    adapter = HungAdapter(clock)
    with pytest.raises(LiveSyncPulseDriverError, match="bounded run time"):
        asyncio.run(capture_clock_check_sync(
            adapter, sleep=clock.sleep, clock=clock, max_duration_s=0.3))
    assert adapter.opened is False


def test_RED_scale_bound_fires_on_a_hung_adapter():
    clock = VirtualClock()
    adapter = HungAdapter(clock)
    adapter.open()
    with pytest.raises(LiveSyncPulseDriverError, match="bounded run time"):
        asyncio.run(capture_sync_pulse_scale(
            adapter, pulse_count=3, span_s=1.0, scale_label=CLOCK_CHECK_LABEL,
            sleep=clock.sleep, clock=clock, max_duration_s=0.2))


def test_GREEN_new_evidence_fields_do_not_disturb_the_reader_and_old_samples_still_load():
    clock = VirtualClock()
    group = _run_group(RigLikeAdapter(clock, reply_probability=1.0), clock)
    new_sample = {"sync": {CLOCK_CHECK_LABEL: group},
                  "device_identity": {"sample_rate_hz": 125.0}}
    # an old sample: same group stripped of every new field
    old_group = {
        "commands": [{k: v for k, v in c.items()
                      if k not in ("scheduled_monotonic_time", "lateness_s", "sent_late")}
                     for c in group["commands"]],
        "packets": group["packets"],
    }
    old_sample = {"sync": {CLOCK_CHECK_LABEL: old_group},
                  "device_identity": {"sample_rate_hz": 125.0}}
    new_fit = fit_operational_qc_sample_sync(new_sample)
    old_fit = fit_operational_qc_sample_sync(old_sample)
    assert new_fit == old_fit
    anchors = match_sync_pulses(group["commands"], group["packets"])
    assert len(anchors) >= 5
    assert abs(fit_host_board_affine(anchors).drift_ppm) < 2000
