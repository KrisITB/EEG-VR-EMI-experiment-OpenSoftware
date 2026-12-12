"""F2 fix-forward (round-34 independent review, issue #2, MAJOR on
item-3-phase-4): ``ProtocolConductor.stop()`` must be safe to call while
another ``stop()`` call is already unwinding.

``execute_collection_slot``'s M5 loop-break ``stop()`` call
(``eeg/routes_protocols.py``) races ``abort_collection_current``'s own
``stop()`` call: the physical SD close inside the first caller's cleanup
(``_close_physical_sd_for_run``, ``_run``'s ``except asyncio.CancelledError``
handler) awaits at an *unshielded* point for ``EEG_SD_CLOSE_DELAY_S``
(>= 2s on real hardware) before the abort is recorded. A second, un-guarded
``self._task.cancel()`` landing during that window injects a further
``CancelledError`` right there, interrupting the close mid-flight and
skipping the success event; both callers then see
``protocol_manager.active_run`` still set (the interrupted abort never
reached ``protocol_manager.stop()``) and each independently retries the
physical close, producing duplicate ``physical_main_sd_close`` attempts and
a doubled ``protocol_manager.stop()`` call -- corrupting the manifest.

This test uses the REAL ``ProtocolConductor.stop()`` (unmocked). Per the
reviewer's own stand-in demo technique (reasoned from ``board.py``'s SD-close
shielding, not run on real hardware), the Run body driving the race is a
stand-in coroutine assigned as ``conductor._task`` -- it reproduces the exact
shape of ``ProtocolConductor._run``'s ``except asyncio.CancelledError``
handler (an active Run, then an unshielded ``await`` of a slow physical SD
close before the abort is recorded) without needing to drive the full
production Run sequence (ADB steps, impedance, epochs, ...) through a real
hardware-shaped stack. The stand-in's SD-close step takes 200ms -- long
enough, on this host, to reliably create the same race window a real
physical Cyton SD close creates.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from eeg.protocol_execution import ProtocolConductor


class _Manager:
    """Minimal real-shaped stand-in for ``ProtocolRunManager``: only the
    surface ``ProtocolConductor.stop()``/``_close_physical_sd_for_run``
    actually touch."""

    def __init__(self, base_dir) -> None:
        self.base_dir = base_dir
        self.active_run: SimpleNamespace | None = None
        self.stop_calls: list[str] = []

    def record_manifest_event(self, event: str, payload: dict) -> None:
        pass

    def stop(self, *, board_manager, status: str, abort_reason: str) -> dict:
        self.stop_calls.append(abort_reason)
        # Mirrors the real ProtocolRunManager.stop(): clears active_run once
        # the abort is actually recorded.
        self.active_run = None
        return {"status": status, "abort_reason": abort_reason, "run_id": "run-f2"}

    def status(self) -> dict:
        return {}


class _Runtime:
    """Stand-in whose ``close_phase7a1_physical_sd`` is slow enough (200ms)
    to open the same race window a real physical Cyton SD close
    (``EEG_SD_CLOSE_DELAY_S``, >= 2s) opens on real hardware."""

    def __init__(self, delay_s: float) -> None:
        self.delay_s = delay_s
        self.close_calls = 0

    async def close_phase7a1_physical_sd(self, plan, *, restore_stream: bool) -> dict:
        self.close_calls += 1
        await asyncio.sleep(self.delay_s)
        return {"status": "ok", "restore_stream": restore_stream}


def _build_conductor(tmp_path):
    manager = _Manager(base_dir=tmp_path)
    runtime = _Runtime(delay_s=0.2)
    board_manager = SimpleNamespace()
    conductor = ProtocolConductor(manager, board_manager, runtime)
    # phase7a1_attempt=True: exercises the physical-SD-close retry path in
    # stop()'s own fallback branch (the one a second concurrent caller can
    # independently re-enter once the first's close has been corrupted by
    # a second, un-guarded cancel()) -- without it the bug's second-caller
    # retry is silently skipped and this test cannot see it.
    plan = SimpleNamespace(run_id="run-f2", design={"phase7a1_attempt": True})

    async def stand_in_run_body(_plan):
        # Mirrors ProtocolConductor._run's real shape: an active Run, and a
        # CancelledError handler that awaits the physical SD close at an
        # UNSHIELDED point before the abort is recorded via
        # protocol_manager.stop() -- exactly the window F2 races.
        manager.active_run = SimpleNamespace(run_dir=None)
        try:
            await asyncio.sleep(10)
        except asyncio.CancelledError:
            await conductor._close_physical_sd_for_run(plan, restore_stream=True)
            conductor._last_stop_result = manager.stop(
                board_manager=board_manager,
                status="aborted",
                abort_reason=conductor._stop_reason,
            )
            raise

    conductor._plan = plan
    conductor._task = asyncio.ensure_future(stand_in_run_body(plan))
    return conductor, manager, runtime


@pytest.mark.tier1
@pytest.mark.asyncio
async def test_concurrent_stop_calls_do_not_double_close_or_double_stop(tmp_path):
    conductor, manager, runtime = _build_conductor(tmp_path)

    # Let the stand-in Run body actually start and set active_run before
    # either stop() call races it (mirrors execute_collection_slot only
    # racing abort_collection_current once a Run is genuinely in flight).
    await asyncio.sleep(0.05)

    first_reason = "stop_requested_before_slot_acquisition"
    second_reason = "stop_requested_during_slot_acquisition"
    # Deterministic race window: start the first stop() call, let it
    # actually cancel the stand-in Run body and enter its (200ms) physical
    # SD close, THEN start the second call -- guaranteeing it lands inside
    # the close window every run, rather than depending on incidental
    # asyncio.gather scheduling order.
    first_task = asyncio.ensure_future(conductor.stop(first_reason))
    await asyncio.sleep(0.05)
    second_task = asyncio.ensure_future(conductor.stop(second_reason))
    first_result, second_result = await asyncio.gather(first_task, second_task)

    assert runtime.close_calls == 1, (
        "F2 regression: a second concurrent stop() call re-cancelled the "
        "task mid-close and forced a repeat physical SD close attempt "
        f"(saw {runtime.close_calls} close attempts)"
    )
    assert manager.stop_calls == [first_reason], (
        "F2 regression: the interrupted first close left active_run set, "
        "so a second concurrent stop() caller independently called "
        f"protocol_manager.stop() a second time (saw {manager.stop_calls}); "
        "the in-flight stop's own reason must also win -- a second "
        "concurrent caller must never overwrite it"
    )
    assert first_result == second_result, (
        "a second caller arriving while a stop is already in flight must "
        "see exactly the result the in-flight stop produces, not run its "
        "own independent cleanup"
    )
    assert "physical_sd_close_failed" not in str(first_result.get("abort_reason", "")), (
        "F2 regression: a race-corrupted close appends a spurious "
        "physical_sd_close_failed suffix to the abort reason"
    )


@pytest.mark.tier1
@pytest.mark.asyncio
async def test_stop_still_works_when_called_only_once(tmp_path):
    """Sanity: the in-flight guard must not change ordinary single-caller
    behaviour -- the close still runs exactly once and the abort reason is
    the one the single caller passed."""

    conductor, manager, runtime = _build_conductor(tmp_path)
    await asyncio.sleep(0.05)

    result = await conductor.stop("operator_stop_button")

    assert runtime.close_calls == 1
    assert manager.stop_calls == ["operator_stop_button"]
    assert result["abort_reason"] == "operator_stop_button"
