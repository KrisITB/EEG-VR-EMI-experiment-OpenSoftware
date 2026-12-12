"""Post-restoration settling must end on the same clock that judges it.

Rig incident 2026-11-08: a technical-validation Run aborted at an inter-epoch
boundary with ``post-restoration minimum settling interval is incomplete``
(minimum 1.625035 s). The live server runs on uvloop (``uvicorn[standard]``):

* ``uvloop.Loop.call_later`` -- and so ``asyncio.sleep`` -- rounds the delay to
  the NEAREST whole millisecond (``round(delay * 1000)``), so a 1.625035 s sleep
  is a 1625 ms timer, up to 0.5 ms short;
* ``uvloop.Loop.time`` -- the conductor's boundary clock -- is a whole-millisecond
  reading, so when the task resumes in the same millisecond tick the timer fired
  in, the boundary measures exactly 1.625 s < 1.625035 s.

Earlier boundaries of the same Run measured 1.627 s (resumed two ticks later).
These tests reproduce that mechanism and pin the fix: the runtime sleep and the
conductor's settling wait both finish on the boundary clock, the minimum and its
1e-9 tolerance are unchanged, and a boundary that is still short after a bounded
number of top-up waits fails with full diagnostics written to the manifest.
"""

from __future__ import annotations

import asyncio
import dataclasses
from types import SimpleNamespace

import pytest

from eeg.acquisition.compact_boundary import (
    NONFORMAL_COMPACT_BOUNDARY_POLICY,
    BoundaryStep,
    CompactEvidenceBoundary,
    SettlingIncompleteError,
)
from eeg.campaign_auto_retry import classify_retry_cause
from eeg.protocol_execution import ProtocolBlock, ProtocolConductor, ProtocolExecutionPlan
from eeg.protocol_execution import conductor as conductor_module

from tests.test_d97_adb_verification_limit import _Manager, _step

pytestmark = pytest.mark.tier1

#: The approved settling value on the rig when the Run aborted.
RIG_MINIMUM_S = 1.625035


class _MillisecondClock:
    """uvloop's clock: a whole-millisecond count divided by 1000."""

    def __init__(self, start_ms: int = 400_000_000) -> None:
        self.ms = int(start_ms)

    def __call__(self) -> float:
        return self.ms / 1000

    def advance_ms(self, ms: int) -> None:
        self.ms += int(ms)


class _UvloopLikeRuntime:
    """A refresh runtime whose ``sleep`` behaves like ``asyncio.sleep`` on uvloop
    when the task resumes in the same tick the timer fired in: the delay is
    rounded to the nearest millisecond and the clock advances by exactly that."""

    def __init__(self, clock: _MillisecondClock, *, sleep_advances: bool = True) -> None:
        self.clock = clock
        self.sleep_advances = sleep_advances
        self.sleeps: list[float] = []

    async def sleep(self, seconds):
        self.sleeps.append(float(seconds))
        if self.sleep_advances:
            self.clock.advance_ms(round(float(seconds) * 1000))

    async def prepare_phase6b_refresh(self, run_id, block, *, same_rate, policy_name=None, **judgement):
        self.clock.advance_ms(100)
        return {
            "condition_id": block.condition_id, "refresh_revision": 1,
            "requested_target_rate_hz": block.rate_hz,
            "adb_active_mode_hz": block.rate_hz, "verified_active_rate_hz": block.rate_hz,
            "verification_status": "verified",
            "adb_active_mode_time_to_match_s": 0.0, "adb_active_mode_read_count": 1,
        }

    async def capture_screenshot(self):
        return {"status": "error", "message": "synthetic fixture failure", "synthetic": True}

    async def attach_phase6b_screenshot(self, revision, screenshot):
        return screenshot


def _block(index, rate):
    return ProtocolBlock(
        index=index, condition_id=f"c{index}", condition=f"WHITE_{rate}HZ",
        visual_state="WHITE", rate_hz=rate, duration_s=10, requires_vr_ack=False,
    )


@pytest.fixture
def rig_minimum(monkeypatch):
    policy = dataclasses.replace(
        NONFORMAL_COMPACT_BOUNDARY_POLICY, post_restoration_minimum_s=RIG_MINIMUM_S,
    )
    monkeypatch.setattr(conductor_module, "NONFORMAL_COMPACT_BOUNDARY_POLICY", policy)
    return policy


async def _inter_epoch_boundary(tmp_path, runtime, clock):
    manager = _Manager(tmp_path)
    conductor = ProtocolConductor(manager, SimpleNamespace(), runtime, None, monotonic_clock=clock)
    previous, upcoming = _block(0, 72), _block(1, 90)
    plan = ProtocolExecutionPlan(
        run_id="run-1", hypothesis_name="aliasing_nyquist_proof", blocks=(previous, upcoming),
        design={"phase6b_nonformal_enabled": True, "acquisition_mode": "nonformal"},
    )
    return manager, conductor._prepare_phase6b_upcoming_epoch(plan, upcoming, previous_block=previous)


# --- (b)/(c) the rig mechanism, reproduced -------------------------------------------


async def test_millisecond_rounded_sleep_no_longer_aborts_the_boundary(tmp_path, rig_minimum):
    clock = _MillisecondClock()
    runtime = _UvloopLikeRuntime(clock)
    manager, prepare = await _inter_epoch_boundary(tmp_path, runtime, clock)
    await prepare  # before the fix: "post-restoration minimum settling interval is incomplete"

    ready = [p for k, p in manager.events if k == "quest_refresh_upcoming_epoch_ready"]
    assert len(ready) == 1
    settled = _step(ready[0]["compact_boundary"], "post_restoration_settled")
    # Nothing relaxed: the observed interval reaches the full minimum on the same clock.
    assert settled["evidence"]["minimum_s"] == RIG_MINIMUM_S
    assert settled["evidence"]["observed_s"] + 1e-9 >= RIG_MINIMUM_S
    # One policy wait, then one bounded top-up of the sub-millisecond shortfall.
    assert runtime.sleeps[0] == RIG_MINIMUM_S
    assert len(runtime.sleeps) == 2
    assert settled["evidence"]["settling_topup_sleeps"] == 1
    restored = _step(ready[0]["compact_boundary"], "pure_white_restored")
    assert settled["evidence"]["restored_monotonic_s"] == restored["monotonic_s"]
    assert settled["evidence"]["clock_source"].startswith("injected:")
    assert ready[0]["compact_boundary"]["boundary_failed"] is False


async def test_exact_sleep_needs_no_top_up(tmp_path):
    clock = _MillisecondClock()
    runtime = _UvloopLikeRuntime(clock)  # 0.5 s is a whole number of milliseconds
    manager, prepare = await _inter_epoch_boundary(tmp_path, runtime, clock)
    await prepare
    assert runtime.sleeps == [NONFORMAL_COMPACT_BOUNDARY_POLICY.post_restoration_minimum_s]
    ready = [p for k, p in manager.events if k == "quest_refresh_upcoming_epoch_ready"]
    assert _step(ready[0]["compact_boundary"], "post_restoration_settled")["evidence"][
        "settling_topup_sleeps"] == 0


# --- (a) a boundary still short after the bounded top-ups fails loud, on file ----------


async def test_still_short_after_bounded_top_ups_fails_with_full_diagnostics(tmp_path, rig_minimum):
    clock = _MillisecondClock()
    runtime = _UvloopLikeRuntime(clock, sleep_advances=False)
    manager, prepare = await _inter_epoch_boundary(tmp_path, runtime, clock)
    with pytest.raises(SettlingIncompleteError) as caught:
        await prepare

    error = caught.value
    assert isinstance(error, RuntimeError)
    assert str(error).startswith("post-restoration minimum settling interval is incomplete")
    # Bounded: one policy wait plus at most the fixed number of top-ups.
    assert 1 < len(runtime.sleeps) <= 1 + conductor_module.SETTLING_TOPUP_MAX_SLEEPS
    diag = error.diagnostics
    assert diag["minimum_s"] == RIG_MINIMUM_S
    assert diag["elapsed_s"] == 0.0
    assert diag["now_monotonic_s"] == clock()
    assert diag["restored_monotonic_s"] == clock()
    assert diag["tolerance_s"] == 1e-9
    assert diag["clock_source"].startswith("injected:")
    assert diag["settling_topup_sleeps"] == len(runtime.sleeps) - 1
    # Full precision in the message: repr of every float.
    for key in ("elapsed_s", "minimum_s", "restored_monotonic_s", "now_monotonic_s"):
        assert f"{key}={diag[key]!r}" in str(error)
    assert "clock_source=" in str(error)

    # No "ready" record, but a failed boundary record carrying the same diagnostics.
    assert not [p for k, p in manager.events if k == "quest_refresh_upcoming_epoch_ready"]
    failed = [p for k, p in manager.events if k == "quest_refresh_upcoming_epoch_failed"]
    assert len(failed) == 1
    compact = failed[0]["compact_boundary"]
    assert compact["boundary_failed"] is True
    assert compact["failure"] == diag
    assert compact["events"][-1]["step"] == "pure_white_restored"
    assert failed[0]["failure"] == diag
    assert failed[0]["sequence_index"] == 1


def test_boundary_settling_error_and_failed_evidence():
    clock = _MillisecondClock()
    boundary = CompactEvidenceBoundary(
        "run:boundary:9", "run", 9, False, NONFORMAL_COMPACT_BOUNDARY_POLICY, clock,
        clock_source="test:ms",
    )
    for step in (
        BoundaryStep.PREVIOUS_EPOCH_FINALIZED, BoundaryStep.WEBXR_COMPLETION_OBSERVED,
        BoundaryStep.ADB_MODE_VERIFIED, BoundaryStep.EVIDENCE_OVERLAY_DISPLAYED,
        BoundaryStep.SCREENSHOT_CAPTURE_VERIFIED, BoundaryStep.PURE_WHITE_RESTORED,
    ):
        boundary.complete(step)
    clock.advance_ms(499)
    assert boundary.settling_remaining_s() == pytest.approx(0.001)
    with pytest.raises(SettlingIncompleteError) as caught:
        boundary.assert_settling_elapsed()
    diag = caught.value.diagnostics
    assert diag["clock_source"] == "test:ms"
    assert diag["boundary_identity"] == "run:boundary:9"
    assert diag["shortfall_s"] == pytest.approx(0.001)
    assert boundary.evidence()["boundary_failed"] is False
    assert boundary.evidence()["clock_source"] == "test:ms"
    boundary.mark_failed(diag)
    assert boundary.evidence()["boundary_failed"] is True
    assert boundary.evidence()["failure"] == diag
    clock.advance_ms(1)
    assert boundary.assert_settling_elapsed() == pytest.approx(0.5)


# --- (c) the real uvloop: why the live sleep was short, and the runtime fix ------------


def _run_on_uvloop(coro_factory):
    uvloop = pytest.importorskip("uvloop")
    with asyncio.Runner(loop_factory=uvloop.new_event_loop) as runner:
        return runner.run(coro_factory())


async def _elapsed_on_loop_clock(sleeper, seconds, attempts):
    loop = asyncio.get_running_loop()
    out = []
    for _ in range(attempts):
        started = loop.time()
        await sleeper(seconds)
        out.append(loop.time() - started)
    return out


def test_uvloop_asyncio_sleep_can_end_short_on_its_own_clock():
    # 0.4 ms rounds to a 0 ms timer: the task resumes in the same millisecond tick.
    elapsed = _run_on_uvloop(lambda: _elapsed_on_loop_clock(asyncio.sleep, 0.0004, 50))
    assert any(value < 0.0004 for value in elapsed)


@pytest.mark.parametrize("seconds", [0.0004, 0.002035])
def test_runtime_sleep_reaches_its_duration_on_the_uvloop_clock(seconds):
    from eeg.app_runtime.protocol_bridge import AppProtocolRuntime

    async def runtime_sleep(value):
        await AppProtocolRuntime.sleep(object(), value)

    elapsed = _run_on_uvloop(lambda: _elapsed_on_loop_clock(runtime_sleep, seconds, 20))
    assert all(value + 1e-9 >= seconds for value in elapsed), elapsed


async def test_runtime_sleep_is_bounded_when_the_clock_never_moves():
    from eeg.app_runtime import protocol_bridge

    calls = []

    async def frozen_sleep(value):
        calls.append(value)

    await protocol_bridge.sleep_at_least(1.5, clock=lambda: 100.0, sleep=frozen_sleep)
    assert calls[0] == 1.5
    assert len(calls) == 1 + protocol_bridge.SLEEP_TOPUP_MAX_SLEEPS


async def test_runtime_sleep_tops_up_a_rounded_wait():
    from eeg.app_runtime import protocol_bridge

    clock = _MillisecondClock()
    calls = []

    async def rounded_sleep(value):
        calls.append(value)
        clock.advance_ms(round(value * 1000))

    await protocol_bridge.sleep_at_least(RIG_MINIMUM_S, clock=clock, sleep=rounded_sleep)
    assert calls == [RIG_MINIMUM_S, protocol_bridge.SLEEP_TOPUP_MIN_S]


# --- (d) retry classification is NOT changed by this work ------------------------------


def test_settling_abort_classification_is_unchanged_not_retried():
    """Pins the current D-120 outcome so the longer diagnostic message cannot
    accidentally become retryable. Whether this abort is transient is a decision
    for the reviewers / PM, not for this change."""

    clock = _MillisecondClock()
    error = SettlingIncompleteError({
        "boundary_identity": "run:boundary:002", "elapsed_s": 1.625, "minimum_s": RIG_MINIMUM_S,
        "shortfall_s": 3.5e-05, "tolerance_s": 1e-9, "restored_monotonic_s": clock(),
        "now_monotonic_s": clock() + 1.625, "clock_source": "event_loop:uvloop.Loop.time",
        "settling_topup_sleeps": 5,
    })
    assert classify_retry_cause("run_aborted", str(error)) is None
    assert classify_retry_cause(
        "run_aborted", "post-restoration minimum settling interval is incomplete") is None
