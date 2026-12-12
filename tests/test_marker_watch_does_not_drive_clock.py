"""The closing-marker watcher must not drive the coordinator's injected clock.

j9 rehearsal regression (2026-11-13, bisected to #632): the synthetic runtime
builds ``QuestRefreshCoordinator(sleep=clock.sleep)``, where ``clock.sleep``
is ``SyntheticAcquisitionClock.sleep`` -- it advances the Run's acquisition
clock and generates and records EEG samples. The N2 closing-marker watcher
(a background task started for every labelled retained window) awaited that
same ``sleep``, so each window spawned a concurrent second driver of the
acquisition clock: extra samples written into the Run, the board's sample
index advanced behind the protocol's back, and the rehearsal single Run no
longer completing in time. The watcher is a timer; it must wait on its own
timer, never on the acquisition clock.
"""

from __future__ import annotations

import asyncio
import importlib.util
import pathlib

import pytest

_helpers = pathlib.Path(__file__).resolve().parent / "test_r05_r06_retained_coordinator.py"
_spec = importlib.util.spec_from_file_location("r05_r06_helpers_marker_watch", _helpers)
H = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(H)


class _Quest:
    def emulator_status(self):
        return {}


class _AcquisitionClock:
    """Stands in for ``SyntheticAcquisitionClock``: every sleep is acquisition."""

    def __init__(self) -> None:
        self.value_s = 1000.0
        self.sleeps: list[float] = []

    def now(self) -> float:
        return self.value_s

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(float(seconds))
        self.value_s += float(seconds)
        await asyncio.sleep(0)


@pytest.mark.asyncio
async def test_closing_marker_watcher_does_not_advance_the_acquisition_clock(tmp_path):
    clock = _AcquisitionClock()
    coordinator = H.QuestRefreshCoordinator(
        quest_service=_Quest(),
        vr_device=H.SimpleNamespace(state=H.SimpleNamespace(
            selected_mode=H.SimpleNamespace(value="emulator"), selection_revision=1,
        )),
        ws_manager=H._WS(),
        protocol_manager=H.SimpleNamespace(
            active_run=H.SimpleNamespace(run_id=H.RUN_ID, run_dir=str(tmp_path))
        ),
        monotonic_clock=clock.now,
        sleep=clock.sleep,
    )
    result = await H._verified_epoch(coordinator)
    await H._clean_window(H._Feed(coordinator, result))
    before = list(clock.sleeps)
    await coordinator.finalize_retained(1, post_audit_complete=True)
    assert coordinator._marker_watch_tasks, "the N2 watcher should be pending"
    for _ in range(20):  # let the watcher task start and reach its first await
        await asyncio.sleep(0)
    await coordinator.shutdown()
    assert clock.sleeps == before, (
        "the closing-marker watcher awaited the injected acquisition-clock sleep "
        f"(new sleeps: {clock.sleeps[len(before):]})"
    )
