"""P21 (T-261 item 1): a cancelled EEG connect ends in a definite state (idle), not STARTING."""

from __future__ import annotations

import asyncio

import anyio
import pytest

from eeg.device_state import DeviceMode, LifecycleStatus
from eeg.eeg_device import EEGDeviceFacade

pytestmark = pytest.mark.tier1


class _Stream:
    def __init__(self) -> None:
        self.start_calls = 0
        self.stop_calls = 0

    async def start(self):
        self.start_calls += 1

    async def stop(self):
        self.stop_calls += 1


class _Board:
    """Board double: start() completes the bring-up, then the awaiting task is cancelled
    (what ``_complete_worker_call`` does: wait for the worker, then raise the cancel)."""

    def __init__(self, *, cancel_after_up=False, error=None):
        self.cancel_after_up = cancel_after_up
        self.error = error
        self.is_streaming = False
        self.serial_port = None
        self.stop_calls = 0
        self.fail_stops = 0  # the next N stop() calls report an error and leave the board streaming
        self.up = asyncio.Event()
        self.go = asyncio.Event()

    async def start(self, *, serial_port=None, emulator=False):
        if self.error is not None:
            raise self.error
        self.is_streaming = True
        self.source_mode = "emulator" if emulator else "hardware"
        self.serial_port = "EMULATOR" if emulator else "COM7"
        if self.cancel_after_up:
            self.up.set()
            try:
                await self.go.wait()
            except asyncio.CancelledError:
                raise  # the board is up and streaming when the cancel is delivered
        return {"status": "streaming", "serial_port": self.serial_port}

    async def stop(self):
        self.stop_calls += 1
        if self.fail_stops > 0:
            self.fail_stops -= 1
            return {"status": "error", "error": "release timed out"}
        self.is_streaming = False
        self.serial_port = None
        return {"status": "stopped"}


async def _noop(*_a):
    return None


def _facade(board, stream=None):
    return EEGDeviceFacade(board, stream or _Stream(), availability_detector=lambda: "COM7", state_callback=_noop)


async def _selected(board, stream=None, mode="emulator"):
    device = _facade(board, stream)
    await device.select_mode(mode, request_id="sel")
    return device


async def test_cancelled_connect_after_the_board_came_up_ends_idle_and_releases_the_board():
    board, stream = _Board(cancel_after_up=True), _Stream()
    device = await _selected(board, stream)
    task = asyncio.ensure_future(device.activate(request_id="act"))
    await board.up.wait()
    assert device.state.lifecycle_status is LifecycleStatus.STARTING
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    state = device.state
    assert state.lifecycle_status is LifecycleStatus.IDLE
    assert state.connected is False and state.active_source.value == "none"
    assert state.selected_mode is DeviceMode.EMULATOR
    assert "cancelled" in state.last_error
    assert board.stop_calls == 1 and board.is_streaming is False
    assert stream.start_calls == 0


async def test_level_cancelled_connect_under_an_anyio_scope_also_ends_idle():
    board, stream = _Board(cancel_after_up=True), _Stream()
    device = await _selected(board, stream)

    async def run():
        with anyio.CancelScope() as scope:
            asyncio.get_running_loop().call_later(0.05, scope.cancel)
            await device.activate(request_id="act")
        return scope.cancelled_caught

    assert await run() is True
    assert device.state.lifecycle_status is LifecycleStatus.IDLE
    assert board.stop_calls == 1 and stream.start_calls == 0


async def test_ordinary_success_is_unchanged():
    board, stream = _Board(), _Stream()
    device = await _selected(board, stream)
    state = await device.activate(request_id="act")
    assert state.lifecycle_status is LifecycleStatus.ACTIVE and state.connected is True
    assert state.last_error is None
    assert board.stop_calls == 0 and stream.start_calls == 1


async def test_ordinary_failure_is_unchanged():
    board, stream = _Board(error=RuntimeError("board did not answer")), _Stream()
    device = await _selected(board, stream)
    state = await device.activate(request_id="act")
    assert state.lifecycle_status is LifecycleStatus.ERROR
    assert state.last_error == "board did not answer"
    assert board.stop_calls == 0 and stream.start_calls == 0


async def test_release_failure_during_a_cancelled_connect_ends_error_and_off_retries():
    board, stream = _Board(cancel_after_up=True), _Stream()
    board.fail_stops = 1
    device = await _selected(board, stream)
    task = asyncio.ensure_future(device.activate(request_id="act"))
    await board.up.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    state = device.state
    assert state.lifecycle_status is LifecycleStatus.ERROR
    assert board.is_streaming is True and state.active_source.value == "emulator" and state.connected is True
    assert "releasing the board failed" in state.last_error and "release timed out" in state.last_error
    assert "was released" not in state.last_error
    await device.select_mode("off", request_id="off")
    assert board.stop_calls == 2 and board.is_streaming is False
    assert device.state.lifecycle_status is LifecycleStatus.IDLE


async def test_cancel_during_the_transition_start_publish_ends_idle():
    board, stream = _Board(), _Stream()
    blocked = asyncio.Event()

    async def callback(_d, _s, reason):
        if reason == "transition_start":
            blocked.set()
            await asyncio.Event().wait()

    device = EEGDeviceFacade(board, stream, availability_detector=lambda: "COM7", state_callback=_noop)
    await device.select_mode("emulator", request_id="sel")
    device._state_callback = callback
    task = asyncio.ensure_future(device.activate(request_id="act"))
    await blocked.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert device.state.lifecycle_status is LifecycleStatus.IDLE
    assert "cancelled" in device.state.last_error


async def test_repeated_native_cancels_do_not_interrupt_the_settle():
    board, stream = _Board(cancel_after_up=True), _Stream()
    device = await _selected(board, stream)
    real_stop = board.stop

    async def slow_stop():
        await asyncio.sleep(0.2)
        return await real_stop()

    board.stop = slow_stop
    task = asyncio.ensure_future(device.activate(request_id="act"))
    await board.up.wait()
    task.cancel()
    await asyncio.sleep(0.05)
    task.cancel()
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert board.is_streaming is False
    assert device.state.lifecycle_status is LifecycleStatus.IDLE
