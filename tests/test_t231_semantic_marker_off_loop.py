"""T-231: physical semantic marker frames must not block the asyncio event loop.

A physical frame is sent one byte per ``send_board_command`` with a 20 ms sleep
between bytes and a 100 ms sleep between its two complete attempts (38 bytes x 2
for a Run frame, about 1.6 s). Before T-231 the conductor called the transmitter
synchronously from its coroutine, so the whole server loop (stream poll, live
views, websockets) stopped for that time (ledger T-231, live log 2026-11-06).

These tests pin what must NOT change when the frame moves to a worker thread:
the wire byte order, the atomicity of a frame (no other board command between
its bytes), the 20 ms / 100 ms spacing, the ordering of the abort RUN_END after
a frame that was on the wire when the Run was cancelled, and error propagation.
They use a real ``BrainFlowManager`` over a fake board that records every
``config_board`` call; no device is touched.
"""

from __future__ import annotations

import asyncio
import contextlib
import threading
import time
from types import SimpleNamespace

import pytest

from eeg.acquisition.semantic_markers import CYTON_MARKER_COMMAND_PREFIX, SemanticMarkerTransmitter
from eeg.board import BrainFlowManager
from eeg.protocol_execution import ProtocolBlock, ProtocolConductor, ProtocolExecutionPlan
from emulators.semantic_marker_codec import encode_frame
from emulators.semantic_transmission import DEFAULT_SEMANTIC_TRANSMISSION_TIMING

MAX_LOOP_BLOCK_S = 0.25  # the tests/test_event_loop_safety.py limit
INTER_BYTE_S = DEFAULT_SEMANTIC_TRANSMISSION_TIMING.inter_byte_interval_s
REPETITION_S = DEFAULT_SEMANTIC_TRANSMISSION_TIMING.repetition_delay_s
CLOCK_SLACK_S = 0.001


# --------------------------------------------------------------------------- fakes


class _WireBoard:
    """Records every config_board call as (command, monotonic, thread id)."""

    def __init__(self) -> None:
        self.wire: list[tuple[str, float, int]] = []
        self._guard = threading.Lock()
        self.first_marker_byte = threading.Event()
        self.fail_at_call: int | None = None
        self.claimed_during_send: list[bool] = []
        self.manager: BrainFlowManager | None = None

    def config_board(self, command):
        with self._guard:
            self.wire.append((str(command), time.monotonic(), threading.get_ident()))
            count = len(self.wire)
        if self.manager is not None:
            self.claimed_during_send.append(bool(self.manager.stream_claimed))
        if str(command).startswith(CYTON_MARKER_COMMAND_PREFIX):
            self.first_marker_byte.set()
        if self.fail_at_call is not None and count == self.fail_at_call:
            raise RuntimeError("injected serial write failure")
        return ""

    def get_board_data(self, *_args):
        return []

    def stop_stream(self):
        return None

    def commands(self) -> list[str]:
        with self._guard:
            return [command for command, _, _ in self.wire]


def _physical_manager(board: _WireBoard) -> BrainFlowManager:
    manager = BrainFlowManager()
    manager.board = board
    manager.source_mode = "hardware"
    manager.is_streaming = True
    manager._physical_streaming = True
    manager.connection_generation = 7
    manager.connection_identity = "connection-7"
    manager.configuration_authority = SimpleNamespace(known=True, mark_unknown=lambda _reason: None)
    manager.recovery_required = False
    manager.recovery_reason = None
    manager._semantic_marker_mode_generation = 7
    manager.semantic_marker_transport_status = "physical_raw_aux_active"
    board.manager = manager
    return manager


def _wire_for(frame) -> list[str]:
    encoded = encode_frame(frame)
    one_attempt = [CYTON_MARKER_COMMAND_PREFIX + chr(value) for value in encoded.marker_bytes]
    return one_attempt * 2  # max_frame_attempts == 2


class _ProtocolManager:
    def __init__(self, base_dir) -> None:
        self.base_dir = base_dir
        self.active_run = SimpleNamespace(run_dir=base_dir, config={})
        self.events: list[tuple[str, dict]] = []
        self.evidence: list[dict] = []
        self.stop_calls: list[str] = []

    def record_execution_plan(self, payload) -> None:
        return None

    def record_manifest_event(self, event_type: str, payload=None) -> dict:
        self.events.append((event_type, dict(payload or {})))
        return {"type": event_type}

    def record_semantic_marker_evidence(self, evidence) -> None:
        self.evidence.append(evidence)

    def stop(self, *, board_manager=None, status: str = "stopped", abort_reason=None) -> dict:
        self.stop_calls.append(status)
        self.active_run = None
        return {"status": status, "abort_reason": abort_reason, "run_id": "run-t231"}

    def status(self) -> dict:
        return {}


class _MarkerOutlet:
    def __init__(self) -> None:
        self.markers: list[str] = []

    def push_marker(self, marker: str, ts=None):
        self.markers.append(marker)
        return 0.0


class _Runtime:
    def __init__(self) -> None:
        self.closes: list[bool] = []

    async def close_phase7a1_physical_sd(self, plan, *, restore_stream: bool) -> dict:
        self.closes.append(bool(restore_stream))
        return {"status": "awaiting_sd", "physical_close": {"final_state": "awaiting_sd"}}

    async def prepare_phase7a1_sd_handoff(self, plan, completed_run):
        return {"status": "awaiting_sd", "phase": "operator_dropzone_copy_required"}

    async def finalize_phase7a1_sd_handoff(self, plan, completed_run, prepared):
        return dict(prepared or {})

    async def stop_eeg_stream(self) -> dict:
        return {"status": "stopped"}

    async def restore_screen_timeout_default(self) -> dict:
        return {"status": "ok"}

    async def disable_screen_timeout_for_experiment(self) -> dict:
        return {"status": "ok"}

    async def broadcast_event(self, message) -> None:
        return None

    async def sleep(self, seconds) -> None:
        return None


def _plan() -> ProtocolExecutionPlan:
    return ProtocolExecutionPlan(
        run_id="run-t231",
        hypothesis_name="aliasing_nyquist_proof",
        blocks=(
            ProtocolBlock(
                index=0,
                condition_id="run-t231-001",
                visual_state="WHITE",
                rate_hz=90,
                duration_s=0.02,
                condition="WHITE_90HZ",
            ),
        ),
        headset_model="Meta Quest 2",
        vr_backend="quest_adb",
        design={"phase7a1_attempt": True},
        more_runs_follow=False,
    )


def _conductor(tmp_path):
    board = _WireBoard()
    manager = _physical_manager(board)
    protocol_manager = _ProtocolManager(tmp_path)
    runtime = _Runtime()
    conductor = ProtocolConductor(protocol_manager, _MarkerOutlet(), runtime)
    conductor._semantic_transmitter = SemanticMarkerTransmitter(manager)
    return conductor, board, manager, protocol_manager, runtime


class _Heartbeat:
    """Loop-lag probe: records how late each 10 ms sleep wakes up."""

    def __init__(self) -> None:
        self.lags: list[float] = []
        self._task: asyncio.Task | None = None

    async def _run(self) -> None:
        while True:
            t0 = time.perf_counter()
            await asyncio.sleep(0.01)
            self.lags.append(max(0.0, time.perf_counter() - t0 - 0.01))

    def start(self) -> None:
        self._task = asyncio.ensure_future(self._run())

    async def stop(self) -> float:
        await asyncio.sleep(0.02)
        self._task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await self._task
        return max(self.lags, default=0.0)


def _block_after_run_start(conductor):
    """Make the Run park right after RUN_START (its first await after the frame)."""

    parked = asyncio.Event()

    async def park(*_args, **_kwargs):
        parked.set()
        await asyncio.sleep(3600)

    conductor._run_adb_step = park
    return parked


# --------------------------------------------------------------------------- (a) loop lag


async def test_run_start_frame_does_not_block_the_event_loop(tmp_path):
    conductor, board, _manager, protocol_manager, _runtime = _conductor(tmp_path)
    parked = _block_after_run_start(conductor)
    heartbeat = _Heartbeat()
    heartbeat.start()
    await asyncio.sleep(0.05)
    conductor.start(_plan())
    await asyncio.wait_for(parked.wait(), 10)
    max_lag = await heartbeat.stop()
    # Park reached: RUN_START is complete on the wire and recorded.
    assert len(protocol_manager.evidence) == 1
    assert len([c for c in board.commands() if c.startswith("`")]) == 76
    with contextlib.suppress(Exception):
        await asyncio.wait_for(conductor.stop("test_end"), 15)
    assert max_lag <= MAX_LOOP_BLOCK_S, (
        f"T-231: a RUN_START marker frame held the event loop for {max_lag:.3f} s "
        f"(limit {MAX_LOOP_BLOCK_S} s)"
    )
    loop_thread = threading.get_ident()
    run_start_threads = {tid for c, _, tid in board.wire[:76]}
    assert loop_thread not in run_start_threads


# --------------------------------------------------------------------------- (b) byte order


async def test_off_loop_wire_bytes_match_the_codec_in_order(tmp_path):
    conductor, board, _manager, protocol_manager, _runtime = _conductor(tmp_path)
    transmitter = conductor._semantic_transmitter
    plan = _plan()
    evidence = await conductor._transmit_semantic_marker(
        "condition_onset",
        run_id=plan.run_id,
        sequence_index=3,
        rate_hz=90,
        permutation_index=1,
        position_in_permutation=2,
    )
    end_evidence = await conductor._transmit_semantic_marker("run_event", plan.run_id, "RUN_END")
    expected = _wire_for(
        transmitter.build_condition_frame(
            run_id=plan.run_id,
            sequence_index=3,
            rate_hz=90,
            permutation_index=1,
            position_in_permutation=2,
        )
    ) + _wire_for(transmitter.build_run_frame(plan.run_id, "RUN_END"))
    assert board.commands() == expected
    # Evidence shape is unchanged: both attempts, every byte, recorded once each.
    assert protocol_manager.evidence == [evidence, end_evidence]
    for item in (evidence, end_evidence):
        assert [a["status"] for a in item["attempts"]] == ["transmitted_to_physical_aux"] * 2
        for attempt in item["attempts"]:
            assert [w["byte_ordinal"] for w in attempt["marker_writes"]] == list(
                range(len(attempt["encoded_marker_bytes"]))
            )
            assert [w["marker_byte"] for w in attempt["marker_writes"]] == attempt["encoded_marker_bytes"]


# --------------------------------------------------------------------------- (c) atomicity


def _assert_contiguous(commands: list[str], frames: list[list[str]]) -> None:
    """``commands`` is the frames concatenated in some order, each one unbroken."""

    remaining = [list(f) for f in frames]
    position = 0
    while remaining:
        for index, frame in enumerate(remaining):
            if commands[position:position + len(frame)] == frame:
                position += len(frame)
                remaining.pop(index)
                break
        else:
            raise AssertionError(
                f"interleaved board commands at position {position}: {commands[position:position + 6]}"
            )
    assert position == len(commands), commands[position:]


def test_two_frames_from_two_threads_never_interleave():
    board = _WireBoard()
    manager = _physical_manager(board)
    transmitter = SemanticMarkerTransmitter(manager)
    barrier = threading.Barrier(2)
    errors: list[BaseException] = []

    def send(event_type):
        try:
            barrier.wait(5)
            transmitter.run_event("run-t231", event_type)
        except BaseException as exc:  # noqa: BLE001 -- reported by the assertion below
            errors.append(exc)

    threads = [threading.Thread(target=send, args=(kind,)) for kind in ("RUN_START", "RUN_END")]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(15)
    assert not errors, errors
    _assert_contiguous(
        board.commands(),
        [
            _wire_for(transmitter.build_run_frame("run-t231", "RUN_START")),
            _wire_for(transmitter.build_run_frame("run-t231", "RUN_END")),
        ],
    )


async def test_two_concurrent_conductor_frames_never_interleave(tmp_path):
    conductor, board, _manager, _protocol_manager, _runtime = _conductor(tmp_path)
    transmitter = conductor._semantic_transmitter
    await asyncio.gather(
        conductor._transmit_semantic_marker("run_event", "run-t231", "RUN_START"),
        conductor._transmit_semantic_marker("run_event", "run-t231", "RUN_END"),
    )
    _assert_contiguous(
        board.commands(),
        [
            _wire_for(transmitter.build_run_frame("run-t231", "RUN_START")),
            _wire_for(transmitter.build_run_frame("run-t231", "RUN_END")),
        ],
    )


def test_other_board_command_waits_for_an_in_flight_frame():
    board = _WireBoard()
    manager = _physical_manager(board)
    transmitter = SemanticMarkerTransmitter(manager)
    sender = threading.Thread(target=transmitter.run_event, args=("run-t231", "RUN_START"))
    sender.start()
    assert board.first_marker_byte.wait(5)
    # e.g. the operational-QC sync pulse, which shares send_board_command
    manager.send_board_command("<", provenance="operational_qc_sync_pulse")
    sender.join(15)
    frame = _wire_for(transmitter.build_run_frame("run-t231", "RUN_START"))
    assert board.commands() == frame + ["<"]


def test_stream_poll_is_held_off_for_the_frame_only():
    board = _WireBoard()
    manager = _physical_manager(board)
    transmitter = SemanticMarkerTransmitter(manager)
    assert manager.stream_claimed is False
    transmitter.run_event("run-t231", "RUN_START")
    assert board.claimed_during_send and all(board.claimed_during_send)
    assert manager.stream_claimed is False


# --------------------------------------------------------------------------- (d) timing


async def test_inter_byte_and_repetition_spacing_unchanged(tmp_path):
    conductor, board, _manager, _protocol_manager, _runtime = _conductor(tmp_path)
    evidence = await conductor._transmit_semantic_marker("run_event", "run-t231", "RUN_START")
    stamps = [t for command, t, _ in board.wire]
    n = len(evidence["attempts"][0]["encoded_marker_bytes"])
    assert len(stamps) == 2 * n
    for attempt_index in range(2):
        block = stamps[attempt_index * n:(attempt_index + 1) * n]
        gaps = [b - a for a, b in zip(block, block[1:])]
        assert min(gaps) >= INTER_BYTE_S - CLOCK_SLACK_S, min(gaps)
    assert stamps[n] - stamps[n - 1] >= REPETITION_S - CLOCK_SLACK_S
    for attempt in evidence["attempts"]:
        host = [w["host_send_monotonic_time_s"] for w in attempt["marker_writes"]]
        assert min(b - a for a, b in zip(host, host[1:])) >= INTER_BYTE_S - CLOCK_SLACK_S


# --------------------------------------------------------------------------- (e) cancel


async def test_cancel_during_frame_finishes_frame_then_sends_abort_run_end(tmp_path):
    conductor, board, _manager, protocol_manager, runtime = _conductor(tmp_path)
    _block_after_run_start(conductor)
    plan = _plan()
    conductor.start(plan)
    assert await asyncio.to_thread(board.first_marker_byte.wait, 5)
    stop_issued = time.monotonic()
    with contextlib.suppress(Exception):
        await asyncio.wait_for(conductor.stop("operator_stop"), 20)
    transmitter = conductor._semantic_transmitter
    run_start = _wire_for(transmitter.build_run_frame(plan.run_id, "RUN_START"))
    run_end = _wire_for(transmitter.build_run_frame(plan.run_id, "RUN_END"))
    # The stop was taken while RUN_START was still on the wire (the loop was free) ...
    assert stop_issued < board.wire[len(run_start) - 1][1]
    # ... yet the frame completed, unbroken, before the abort RUN_END started.
    assert board.commands() == run_start + run_end
    # Both frames' evidence is kept, in wire order, and the cancellation is recorded.
    assert [e["frame_type"] for e in protocol_manager.evidence] == ["RUN_START", "RUN_END"]
    event_types = [t for t, _ in protocol_manager.events]
    assert "semantic_marker_frame_completed_after_cancel" in event_types
    assert runtime.closes == [True]


async def test_repeated_cancel_during_frame_still_never_interleaves(tmp_path):
    conductor, board, _manager, protocol_manager, runtime = _conductor(tmp_path)
    _block_after_run_start(conductor)
    plan = _plan()
    conductor.start(plan)
    assert await asyncio.to_thread(board.first_marker_byte.wait, 5)
    task = conductor._task
    task.cancel()
    await asyncio.sleep(0.05)
    task.cancel()  # a second cancel stops the wait for the in-flight frame
    with contextlib.suppress(BaseException):
        await asyncio.wait_for(task, 20)
    await asyncio.sleep(0.05)  # let the in-flight frame's done-callback run
    transmitter = conductor._semantic_transmitter
    run_start = _wire_for(transmitter.build_run_frame(plan.run_id, "RUN_START"))
    run_end = _wire_for(transmitter.build_run_frame(plan.run_id, "RUN_END"))
    assert board.commands() == run_start + run_end
    assert sorted(e["frame_type"] for e in protocol_manager.evidence) == ["RUN_END", "RUN_START"]
    assert runtime.closes == [True]


# --------------------------------------------------------------------------- (f) errors


async def test_worker_error_propagates_and_releases_the_board(tmp_path):
    conductor, board, manager, protocol_manager, _runtime = _conductor(tmp_path)
    board.fail_at_call = 5
    with pytest.raises(RuntimeError, match="injected serial write failure"):
        await conductor._transmit_semantic_marker("run_event", "run-t231", "RUN_START")
    assert len(board.commands()) == 5  # nothing sent after the failing byte
    assert protocol_manager.evidence == []
    assert manager.stream_claimed is False
    # The command lock was released: an ordinary board command goes straight through.
    board.fail_at_call = None
    assert manager.send_board_command("<", provenance="operational_qc_sync_pulse") == ""


async def test_run_start_failure_still_takes_the_generic_abort_path(tmp_path):
    conductor, board, _manager, protocol_manager, runtime = _conductor(tmp_path)
    board.fail_at_call = 3
    with contextlib.suppress(Exception):
        await conductor._run(_plan())
    assert protocol_manager.stop_calls == ["aborted"]
    assert conductor.status()["phase"] == "aborted"
    assert runtime.closes == [True]
