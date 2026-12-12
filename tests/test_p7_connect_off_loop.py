"""P7 item 5 (A): the board connect runs off the server's event loop.

Campaign session of 2026-11-09: the loop-lag probe logged one 38.8 s hold at
10:53:22Z, at the EEG connect.  ``BrainFlowManager.start`` was ``async`` but its
whole hardware bring-up was synchronous on the loop: ``prepare_session``, the
stopped firmware query, ``_establish_hardware_configuration`` (16 channels x
channel_settings + lead_off, each one acknowledged, about 1 s per command on the
real board) and ``start_stream``.  Nothing else in the server could run for
those ~39 s.

The bring-up now runs on a worker thread while ``start`` holds ``self._lock``
(so ``stop``/``reopen``/a second ``start`` still wait for it), with the board
command lock held on the worker (no ``send_board_command`` from any thread can
reach a half-configured board).  The bring-up itself -- command order, retries,
error handling, the state it commits -- is unchanged.

These tests use a BoardShim double whose ``config_board`` takes real time and
run a lag probe on the test's own loop.  They need no hardware.
"""

from __future__ import annotations

import asyncio
import threading
import time

import pytest

from eeg.board import BrainFlowManager
from eeg.cyton_settings import CYTON_DAISY_SELECTORS

pytestmark = pytest.mark.tier1

#: per stopped command; 32 channel commands -> ~1.3 s of bring-up
CONFIG_COMMAND_S = 0.04
PREPARE_S = 0.1
#: a loop block this long or longer is the connect running on the loop
MAX_LOOP_BLOCK_S = 0.25
PORT = "/dev/ttyP7FAKE"


class _SlowShim:
    """A BoardShim double at (scaled-down) real-board timing.

    ``config_board`` answers Cyton channel_settings / lead_off commands the way a
    healthy board does and sleeps ``CONFIG_COMMAND_S`` per command; every native
    call records the thread it ran on.
    """

    instances: list = []

    def __init__(self, board_id, params):
        self.serial_port = params.serial_port
        self.prepared = False
        self.streaming = False
        self.calls: list[tuple[str, str, int]] = []  # (call, arg, thread ident)
        self.fail_channel_settings_for: int | None = None
        self.entered_config = threading.Event()
        self.release_config = threading.Event()
        self.release_config.set()
        # D-127: the connect reads the registers back with `?` (answered only while
        # stopped, from the emulator's register model, as the firmware does).
        from emulators.cyton_registers import CytonRegisterModel

        self.registers = CytonRegisterModel()
        type(self).instances.append(self)

    @staticmethod
    def enable_dev_board_logger():
        pass

    @staticmethod
    def get_eeg_channels(_board_id):
        return list(range(16))

    def _record(self, call: str, arg: str = "") -> None:
        self.calls.append((call, arg, threading.get_ident()))

    def prepare_session(self):
        self._record("prepare_session")
        time.sleep(PREPARE_S)
        self.prepared = True

    def is_prepared(self):
        return self.prepared

    def config_board(self, command):
        clean = str(command).strip()
        self._record("config_board", clean)
        self.entered_config.set()
        assert self.release_config.wait(30), "the test never released config_board"
        time.sleep(CONFIG_COMMAND_S)
        if clean == "?":
            return "" if self.streaming else self.registers.dump()
        self.registers.apply(clean)
        if len(clean) < 2 or clean[0] not in ("x", "z"):
            return ""
        channel = CYTON_DAISY_SELECTORS.index(clean[1]) + 1
        if clean[0] == "x" and clean.endswith("X"):
            if channel == self.fail_channel_settings_for:
                return "Failure: too few chars$$$"
            return f"Success: Channel set for {channel}$$$"
        if clean[0] == "z" and clean.endswith("Z"):
            return f"Success: Lead off set for {channel}$$$"
        return ""

    def start_stream(self, _buffer_size):
        self._record("start_stream")
        self.streaming = True

    def stop_stream(self):
        self._record("stop_stream")
        self.streaming = False

    def release_session(self):
        self._record("release_session")
        self.prepared = False


@pytest.fixture(autouse=True)
def _slow_shim(monkeypatch):
    _SlowShim.instances = []
    monkeypatch.setattr("eeg.board.BoardShim", _SlowShim)
    monkeypatch.setattr("eeg.board.find_openbci_port", lambda: PORT)
    yield
    _SlowShim.instances = []


def _manager(monkeypatch) -> BrainFlowManager:
    manager = BrainFlowManager()
    monkeypatch.setattr(manager, "_create_lsl_outlets", lambda *a, **kw: None)
    # The stopped firmware query is a separate, unchanged step; the double records
    # where it ran without sending bytes.
    manager.firmware_thread = None

    def query_firmware():
        manager.firmware_thread = threading.get_ident()
        return {}

    monkeypatch.setattr(manager, "_query_firmware_identity", query_firmware)
    return manager


class _Probe:
    """Ticks on the running loop; ``max_block_s`` is the worst late wake-up."""

    TICK_S = 0.01

    def __init__(self) -> None:
        self.max_block_s = 0.0
        self._task: asyncio.Task | None = None

    async def _run(self) -> None:
        while True:
            t0 = time.perf_counter()
            await asyncio.sleep(self.TICK_S)
            self.max_block_s = max(self.max_block_s, time.perf_counter() - t0 - self.TICK_S)

    async def __aenter__(self) -> "_Probe":
        self._task = asyncio.create_task(self._run())
        await asyncio.sleep(0.05)
        return self

    async def __aexit__(self, *exc) -> None:
        assert self._task is not None
        # let the probe wake once more, so a hold that ended just now is measured
        await asyncio.sleep(3 * self.TICK_S)
        self._task.cancel()
        try:
            await self._task
        except asyncio.CancelledError:
            pass


def _board_threads(shim: _SlowShim) -> set[int]:
    return {thread for _call, _arg, thread in shim.calls}


async def _wait_for(event: threading.Event, timeout_s: float = 10.0) -> None:
    deadline = time.monotonic() + timeout_s
    while not event.is_set():
        assert time.monotonic() < deadline, "timed out waiting for the worker"
        await asyncio.sleep(0.005)


# --------------------------------------------------------------------------- the hold


async def test_hardware_connect_does_not_hold_the_event_loop(monkeypatch):
    """RED on the old code: the whole bring-up (~1.4 s here, ~39 s on the board) held the loop."""

    manager = _manager(monkeypatch)
    loop_thread = threading.get_ident()
    async with _Probe() as probe:
        t0 = time.perf_counter()
        result = await manager.start(serial_port=PORT)
        elapsed = time.perf_counter() - t0
    shim = _SlowShim.instances[0]
    assert result["status"] == "streaming", result
    assert elapsed >= 32 * CONFIG_COMMAND_S, elapsed  # the slow bring-up really ran
    assert probe.max_block_s < MAX_LOOP_BLOCK_S, (probe.max_block_s, elapsed)
    assert loop_thread not in _board_threads(shim), "a BrainFlow call ran on the event-loop thread"
    assert manager.firmware_thread not in {None, loop_thread}


async def test_connect_keeps_the_bring_up_order_and_commits_the_same_state(monkeypatch):
    manager = _manager(monkeypatch)
    generation_before = manager.connection_generation
    result = await manager.start(serial_port=PORT)
    shim = _SlowShim.instances[0]
    names = [call for call, _arg, _thread in shim.calls]
    assert names[0] == "prepare_session"
    assert names[-1] == "start_stream"
    # 16 x channel_settings + 16 x lead_off, no retry, then D-127's one `?` readback.
    # Lane B plan C1 fix 2 (pm339 Q4): before that `?` the line is settled and drained
    # with zero-byte reads only (no command byte), so a late reply fragment of the
    # x/z burst lands in the drain, not after the dump.
    config = [arg for call, arg, _t in shim.calls if call == "config_board"]
    commands = [c for c in config if c != ""]
    assert len(commands) == 33
    assert [c[0] for c in commands] == ["x", "z"] * 16 + ["?"]
    last_burst = max(i for i, c in enumerate(config) if c[:1] in ("x", "z"))
    drain = config[last_burst + 1:-1]
    assert drain and set(drain) == {""}, drain  # the drain sends no command byte
    assert config[-1] == "?" and config.count("") == len(drain)
    assert manager.recovery_required is False
    assert len({thread for _c, _a, thread in shim.calls}) == 1, "the bring-up split across threads"
    assert manager.is_streaming is True and manager._physical_streaming is True
    assert manager.source_mode == "hardware" and manager.serial_port == PORT
    assert manager.connection_generation == generation_before + 1
    assert manager.configuration_authority.known is True
    assert manager.last_open_attempt_diagnosis is None
    assert result["serial_port"] == PORT


# --------------------------------------------------------------------------- failure modes


async def test_connect_raising_releases_reraises_and_frees_the_lock(monkeypatch):
    manager = _manager(monkeypatch)
    original_init = _SlowShim.__init__

    def failing_init(self, board_id, params):
        original_init(self, board_id, params)
        self.fail_channel_settings_for = 16

    monkeypatch.setattr(_SlowShim, "__init__", failing_init)
    with pytest.raises(RuntimeError, match=r"Board start failed: Could not establish CH16 normal"):
        await manager.start(serial_port=PORT)
    shim = _SlowShim.instances[0]
    assert [c for c, _a, _t in shim.calls if c == "release_session"] == ["release_session"]
    assert manager.board is None and manager.is_streaming is False
    assert manager.last_open_attempt_diagnosis is not None
    assert "CH16" in manager.last_open_attempt_diagnosis["reason"]
    assert not manager._lock.locked()
    # the failure left nothing held: the next connect succeeds
    monkeypatch.setattr(_SlowShim, "__init__", original_init)
    shim.fail_channel_settings_for = None
    result = await asyncio.wait_for(manager.start(serial_port=PORT), timeout=30)
    assert result["status"] == "streaming"


async def test_cancel_mid_connect_waits_for_the_worker_then_raises_cancelled(monkeypatch):
    """A cancelled connect cannot interrupt the board mid-bring-up: the lock stays held
    until the worker returns, the connect commits as it would have, then the caller
    sees ``CancelledError`` (the old on-loop connect could not be cancelled mid-way
    either; its caller saw the cancellation at its next await, with the board up)."""

    manager = _manager(monkeypatch)
    task = asyncio.create_task(manager.start(serial_port=PORT))
    while not _SlowShim.instances:
        await asyncio.sleep(0.005)
    shim = _SlowShim.instances[0]
    shim.release_config.clear()
    await _wait_for(shim.entered_config)
    task.cancel()
    await asyncio.sleep(0.05)
    assert not task.done(), "the cancelled connect detached from its in-flight worker"
    assert manager._lock.locked(), "the lock was released while the worker still ran"
    task.cancel()  # a second cancellation request does not detach it either
    await asyncio.sleep(0.05)
    assert not task.done()
    shim.release_config.set()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, timeout=30)
    assert manager.is_streaming is True and manager.configuration_authority.known is True
    assert not manager._lock.locked()
    stopped = await manager.stop()
    assert stopped.get("status") != "already_stopped", stopped
    assert shim.calls[-1][0] == "release_session"


async def test_second_connect_while_connecting_waits_and_reports_already_streaming(monkeypatch):
    manager = _manager(monkeypatch)
    first = asyncio.create_task(manager.start(serial_port=PORT))
    while not _SlowShim.instances:
        await asyncio.sleep(0.005)
    await _wait_for(_SlowShim.instances[0].entered_config)
    second = asyncio.create_task(manager.start(serial_port=PORT))
    first_result, second_result = await asyncio.wait_for(asyncio.gather(first, second), timeout=30)
    assert first_result["status"] == "streaming"
    assert second_result["status"] == "already_streaming"
    assert len(_SlowShim.instances) == 1
    assert [c for c, _a, _t in _SlowShim.instances[0].calls].count("prepare_session") == 1


async def test_disconnect_during_connect_waits_for_the_connect_then_releases(monkeypatch):
    manager = _manager(monkeypatch)
    loop_thread = threading.get_ident()
    async with _Probe() as probe:
        connect = asyncio.create_task(manager.start(serial_port=PORT))
        while not _SlowShim.instances:
            await asyncio.sleep(0.005)
        shim = _SlowShim.instances[0]
        await _wait_for(shim.entered_config)
        stop = asyncio.create_task(manager.stop())
        await asyncio.sleep(0.05)
        assert not stop.done(), "stop() did not wait for the in-flight connect"
        connected, stopped = await asyncio.wait_for(asyncio.gather(connect, stop), timeout=30)
    assert connected["status"] == "streaming"
    assert stopped.get("status") != "already_stopped", stopped
    names = [c for c, _a, _t in shim.calls]
    # every channel command was sent and acknowledged before the release, none after it
    assert names.index("start_stream") < names.index("release_session")
    assert "config_board" not in names[names.index("release_session"):]
    assert manager.board is None and manager.is_streaming is False
    assert probe.max_block_s < MAX_LOOP_BLOCK_S, probe.max_block_s
    assert loop_thread not in _board_threads(shim)


async def test_a_board_command_from_another_thread_waits_for_the_connect(monkeypatch):
    """No ``send_board_command`` can reach the board between two bring-up commands."""

    manager = _manager(monkeypatch)
    connect = asyncio.create_task(manager.start(serial_port=PORT))
    while not _SlowShim.instances:
        await asyncio.sleep(0.005)
    shim = _SlowShim.instances[0]
    await _wait_for(shim.entered_config)
    sent = await asyncio.wait_for(
        asyncio.gather(connect, asyncio.to_thread(manager.send_board_command, "~~", provenance="p7-test")),
        timeout=30,
    )
    assert sent[0]["status"] == "streaming"
    names = [(c, a) for c, a, _t in shim.calls]
    # the outside command reached the wire only after the bring-up's start_stream
    assert names.index(("config_board", "~~")) > names.index(("start_stream", ""))


async def test_emulator_connect_runs_through_the_same_off_loop_path(monkeypatch, tmp_path):
    monkeypatch.setenv("EEG_EMULATED_SD_DIR", str(tmp_path / "emulated_sd"))
    manager = BrainFlowManager()
    monkeypatch.setattr(manager, "_create_lsl_outlets", lambda *a, **kw: None)
    seen: dict = {}
    original = manager._start_emulator

    def recording_start_emulator():
        seen["thread"] = threading.get_ident()
        return original()

    monkeypatch.setattr(manager, "_start_emulator", recording_start_emulator)
    result = await manager.start(emulator=True)
    try:
        assert result["status"] == "streaming" and result["source"] == "emulator"
        assert seen["thread"] != threading.get_ident()
    finally:
        await manager.stop()
