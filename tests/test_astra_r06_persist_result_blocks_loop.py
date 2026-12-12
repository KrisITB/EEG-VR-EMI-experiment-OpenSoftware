"""RED tests for Astra R-06: ``_persist_result`` writes on the event loop.

``QuestRefreshCoordinator._persist_result`` (vr/refresh_verification.py) does a
synchronous ``mkdir`` + ``Path.write_text`` and is called from async handlers
(``start_retained``, ``finalize_retained``, ``finalize_verification``,
``browser_disconnected``). A slow disk therefore stalls every other task on the
loop. A 150 ms delay is injected into ``Path.write_text``; a 5 ms heartbeat task
measures the longest loop stall while the production async handler runs.
"""

from __future__ import annotations

import asyncio
import pathlib
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from vr.refresh_adherence import QuestRetainedAdherenceMonitor
from vr.refresh_state import QuestRefreshResult, policy_profile
from vr.refresh_verification import QuestRefreshCoordinator

WRITE_DELAY_S = 0.150
MAX_LOOP_STALL_S = 0.050


class _WS:
    async def broadcast(self, *_args, **_kwargs):
        return None


def _coordinator(run_dir: Path) -> QuestRefreshCoordinator:
    return QuestRefreshCoordinator(
        quest_service=SimpleNamespace(),
        vr_device=SimpleNamespace(
            state=SimpleNamespace(selected_mode=SimpleNamespace(value="real"))
        ),
        ws_manager=_WS(),
        protocol_manager=SimpleNamespace(
            active_run=SimpleNamespace(run_id="astra-r06-run", run_dir=str(run_dir))
        ),
    )


def _verified(coordinator: QuestRefreshCoordinator, revision: int = 1) -> QuestRefreshResult:
    result = QuestRefreshResult(
        policy=policy_profile("experiment1_main_refresh_adherence"),
        run_id="astra-r06-run",
        condition_id="condition-1",
        refresh_revision=revision,
        browser_session_id="browser-main",
        requested_target_rate_hz=90,
    )
    result.verified_active_rate_hz = 90.0
    result.adb_active_mode_hz = 90.0
    result.headset_wake_state = "Awake"
    result.brightness_verified_at_start = True
    result.brightness_percent = 100
    result.threshold_status["brightness_percent_at_verification"] = 100
    coordinator._results[revision] = result
    coordinator._callback_timestamps[revision] = []
    return result


def _slow_write_text(monkeypatch):
    original = pathlib.Path.write_text

    def slow(self, *args, **kwargs):
        time.sleep(WRITE_DELAY_S)
        return original(self, *args, **kwargs)

    monkeypatch.setattr(pathlib.Path, "write_text", slow)


async def _max_stall_during(awaitable) -> float:
    gaps: list[float] = []
    stop = asyncio.Event()

    async def heartbeat():
        last = time.perf_counter()
        while not stop.is_set():
            await asyncio.sleep(0.005)
            now = time.perf_counter()
            gaps.append(now - last)
            last = now

    task = asyncio.create_task(heartbeat())
    await asyncio.sleep(0.02)
    gaps.clear()
    await awaitable
    await asyncio.sleep(0.02)
    stop.set()
    await task
    return max(gaps)


@pytest.mark.asyncio
async def test_r06_start_retained_does_not_block_event_loop(tmp_path, monkeypatch):
    coordinator = _coordinator(tmp_path)
    _verified(coordinator)
    _slow_write_text(monkeypatch)
    stall = await _max_stall_during(
        coordinator.start_retained(1, {"condition_event_id": 1})
    )
    await coordinator.shutdown()
    assert stall < MAX_LOOP_STALL_S, f"start_retained stalled the event loop {stall * 1000:.0f} ms"


@pytest.mark.asyncio
async def test_r06_browser_disconnect_inside_retained_epoch_does_not_block_loop(tmp_path, monkeypatch):
    """The one persist that runs while the retained epoch is still active."""

    coordinator = _coordinator(tmp_path)
    result = _verified(coordinator)
    QuestRetainedAdherenceMonitor().start(result, marker_linkage={"condition_event_id": 1})
    coordinator._refresh_revision = 1
    _slow_write_text(monkeypatch)
    stall = await _max_stall_during(
        coordinator.browser_disconnected(browser_session_id="browser-main", run_id="astra-r06-run")
    )
    await coordinator.shutdown()
    assert stall < MAX_LOOP_STALL_S, (
        f"browser_disconnected during retained stalled the event loop {stall * 1000:.0f} ms"
    )


@pytest.mark.asyncio
async def test_r06_finalize_retained_does_not_block_event_loop(tmp_path, monkeypatch):
    coordinator = _coordinator(tmp_path)
    result = _verified(coordinator)
    QuestRetainedAdherenceMonitor().start(result, marker_linkage={"condition_event_id": 1})
    _slow_write_text(monkeypatch)
    stall = await _max_stall_during(coordinator.finalize_retained(1, post_audit_complete=True))
    await coordinator.shutdown()
    assert stall < MAX_LOOP_STALL_S, f"finalize_retained stalled the event loop {stall * 1000:.0f} ms"
