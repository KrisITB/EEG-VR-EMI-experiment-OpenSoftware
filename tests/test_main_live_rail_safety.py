from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

from eeg.acquisition import AttemptRegistry, FrozenAllocationRuntime
from eeg.acquisition.main_collection import MainCollectionController
from eeg.app_runtime import EEGStreamService
from eeg.board import BrainFlowManager
from eeg.contracts.purpose import AcquisitionPurpose
from eeg.extraction.contracts import ExtractionError
from eeg.extraction.dataset import create_experiment_dataset
from eeg.research_provenance import ResearchProvenanceError
from eeg.rail_detection import (
    RAIL_DETECTION_POLICY_ID,
    RAILED_UV_THRESHOLD,
    rail_channel_labels,
    rail_channel_mask,
)
from test_main_collection_controller import SyntheticMainExecutor
from test_pipeline_runtime_sync import _CaptureBroadcasts, _ChunkBoard, _stream_board_manager


def _trip(
    *,
    slot: int = 1,
    attempt: int = 1,
    mask: int = 1 << 2,
    purpose: str = "MAIN_EXPERIMENT",
    signal_state: str = "NORMAL_EEG",
) -> dict:
    return {
        "schema_version": "experiment1_live_rail_trip.v1",
        "policy_id": RAIL_DETECTION_POLICY_ID,
        "reason_code": "live_wireless_rail_detected",
        "run_id": f"run_{slot:03d}",
        "attempt_id": f"attempt_{attempt:02d}",
        "formal_slot": slot,
        "acquisition_purpose": purpose,
        "observed_at": "2026-08-17T12:00:01+00:00",
        "source_sample_identity": "wireless-cycle:1234",
        "rail_channel_mask": mask,
        "channels": rail_channel_labels(mask),
        "threshold_uv": RAILED_UV_THRESHOLD,
        "source": "raw_live_wireless",
        "signal_state": signal_state,
    }


def test_shared_rail_contract_preserves_strict_boundary_and_sign():
    assert rail_channel_mask([187000.0, -187000.0, 0.0]) == 0
    assert rail_channel_mask([187000.000001, 0.0, 0.0]) == 1
    assert rail_channel_mask([0.0, -190000.0, 0.0]) == 1 << 1
    mask = rail_channel_mask([0.0, 190000.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, -190000.0])
    assert mask == (1 << 1) | (1 << 8)
    assert rail_channel_labels(mask) == ["CH2", "CH9"]


def test_stream_enqueues_every_raw_row_before_emitting_main_rail_trip():
    chunk = np.zeros((16, 3), dtype=float)
    chunk[2, 0] = 190000.0
    chunk[1, 1] = -190000.0
    chunk[8, 1] = 190000.0
    board = _ChunkBoard([chunk])
    manager = _stream_board_manager(board, "raw", 125)
    observations = []
    manager.update_live_rail_observation = lambda **value: observations.append(value)

    class Recorder:
        def __init__(self):
            self.samples = []
            self.active_run = SimpleNamespace(
                run_id="run_007",
                config={
                    "scientific_purpose": "MAIN_EXPERIMENT",
                    "phase7a1_attempt": {
                        "run_id": "run_007",
                        "attempt_id": "attempt_01",
                        "run_number": 7,
                    },
                    "frozen_allocation": {"run_number": 7},
                },
            )

        def write_sample(self, timestamp, sample, **metadata):
            self.samples.append((timestamp, list(sample), metadata))
            return True

        def record_mains_frequency_observation(self, *_args, **_kwargs):
            return None

    recorder = Recorder()
    manager.protocol_recording_service = recorder
    broadcasts = _CaptureBroadcasts(manager)
    callback_observations = []

    async def rail_callback(event):
        callback_observations.append((len(recorder.samples), event))
        return {"latched": True}

    service = EEGStreamService(
        manager,
        broadcasts,
        poll_interval_s=0.0,
        protocol_manager=recorder,
    )
    service.set_live_rail_safety_callback(rail_callback)
    asyncio.run(service._run())

    assert len(recorder.samples) == 3
    assert recorder.samples[0][1][2] == 190000.0
    assert recorder.samples[1][1][1] == -190000.0
    assert all(enqueued_count == 3 for enqueued_count, _event in callback_observations)
    assert [event["channels"] for _count, event in callback_observations] == [
        ["CH3"],
        ["CH2", "CH9"],
    ]
    assert all("raw_values" not in event for _count, event in callback_observations)
    assert observations[-1]["rail_mask"] == (1 << 1) | (1 << 2) | (1 << 8)


def test_live_rail_state_is_bound_to_current_backend_connection_generation():
    manager = BrainFlowManager()
    assert manager.live_rail_status()["status"] == "unavailable"
    manager.board = object()
    manager.is_streaming = True
    manager.source_mode = "hardware"
    manager.connection_generation = 4
    manager.connection_identity = "connection-4"
    clean = manager.update_live_rail_observation(
        rail_mask=0,
        observed_at="2026-08-17T12:00:00+00:00",
        source_sample_identity="wireless-cycle:10",
        signal_state="NORMAL_EEG",
    )
    assert clean["status"] == "clear"
    assert manager.live_rail_status()["status"] == "clear"

    manager.connection_generation = 5
    manager.connection_identity = "connection-5"
    stale = manager.live_rail_status()
    assert stale["status"] == "unavailable"
    assert stale["unavailable_reason"] == "live_observation_not_current"

    rail = manager.update_live_rail_observation(
        rail_mask=1 << 4,
        observed_at="2026-08-17T12:00:01+00:00",
        source_sample_identity="wireless-cycle:11",
        signal_state="NORMAL_EEG",
    )
    assert rail["status"] == "railed"
    assert rail["channels"] == ["CH5"]


def test_railed_aborted_attempt_cannot_pass_qc_accept_or_enter_dataset(tmp_path: Path):
    registry = AttemptRegistry(tmp_path)
    allocation = FrozenAllocationRuntime().execution_snapshot(
        1, AcquisitionPurpose.MAIN_EXPERIMENT
    )
    purpose = {
        "purpose": "MAIN_EXPERIMENT",
        "required_report_markings": [],
        "scientific_analysis_allowed": True,
        "main_experiment_slot_eligible": True,
    }
    railed = registry.reserve(allocation, purpose)
    registry.transition(railed["run_dir"], "RECORDING")
    aborted = registry.transition(
        railed["run_dir"],
        "ABORTED",
        reason="live_wireless_rail_detected",
        live_rail_safety=_trip(),
    )
    assert aborted["status"] == "ABORTED"
    assert aborted["status_details"]["reason"] == "live_wireless_rail_detected"

    with pytest.raises(RuntimeError, match="final attempt disposition"):
        registry.transition(railed["run_dir"], "QC_PASSED")
    with pytest.raises(ResearchProvenanceError, match="passed QC"):
        registry.provenance.accept(
            railed["run_dir"],
            operator_identity="investigator",
            reason="must not accept",
            required_authorities={"test": True},
        )
    assert registry.provenance.accepted_index()["accepted"] == {}

    replacement = registry.reserve(allocation, purpose)
    assert replacement["attempt_id"] == "attempt_02"
    assert replacement["run_id"] == railed["run_id"]
    with pytest.raises(ExtractionError, match="exactly the accepted Main slots"):
        create_experiment_dataset(tmp_path)
    assert registry.provenance.accepted_index()["accepted"] == {}


@pytest.mark.asyncio
async def test_full_auto_slot_7_live_rail_aborts_once_and_recovers_same_slot(tmp_path: Path):
    executor = SyntheticMainExecutor(block_slot=7)
    controller = MainCollectionController(tmp_path, executor)
    await controller.start(mode="full_auto", operator_identity="investigator")
    await executor.started.wait()

    await controller.trip_live_rail(_trip(slot=7, mask=1 << 2))
    paused = await controller.wait()

    assert executor.accepted == list(range(1, 7))
    assert executor.abort_calls == 1
    assert executor.attempts[7][0]["status"] == "ABORTED"
    assert 8 not in executor.attempts
    assert paused["state"] == "paused_by_gate"
    assert paused["pause_reason_code"] == "live_wireless_rail_detected"
    assert paused["current_formal_slot"] == 7
    assert paused["accepted_count"] == 6
    assert paused["unattended_continuation_armed"] is False
    assert paused["live_rail_safety"]["channels"] == ["CH3"]
    assert paused["live_rail_safety"]["source_sample_identity"] == "wireless-cycle:1234"

    events = [json.loads(line) for line in controller.events_path.read_text(encoding="utf-8").splitlines()]
    assert sum(row["event"] == "live_rail_safety_tripped" for row in events) == 1

    executor.block_slot = None
    executor.release.set()
    executor.live_rail = {
        **executor.live_rail,
        "status": "clear",
        "channels": [],
        "rail_channel_mask": 0,
        "source_sample_identity": "wireless-cycle:1300",
    }
    await controller.continue_full_auto(operator_identity="investigator")
    complete = await controller.wait()

    assert complete["state"] == "collection_complete"
    assert executor.accepted == list(range(1, 25))
    assert len(executor.attempts[7]) == 2
    assert executor.attempts[7][1]["first_epoch"] == 1
    assert executor.attempts[7][0]["allocation"] == executor.attempts[7][1]["allocation"]
    assert complete["live_rail_safety"]["tripped"] is False


@pytest.mark.asyncio
async def test_repeated_and_multichannel_rows_create_one_trip_and_one_abort(tmp_path: Path):
    executor = SyntheticMainExecutor(block_slot=1)
    controller = MainCollectionController(tmp_path, executor)
    await controller.start(mode="full_auto", operator_identity="investigator")
    await executor.started.wait()
    event = _trip(mask=(1 << 1) | (1 << 8))

    await asyncio.gather(*(controller.trip_live_rail(event) for _ in range(50)))
    paused = await controller.wait()

    assert paused["state"] == "paused_by_gate"
    assert paused["live_rail_safety"]["channels"] == ["CH2", "CH9"]
    assert executor.abort_calls == 1
    assert len(executor.attempts[1]) == 1
    events = controller.events_path.read_text(encoding="utf-8").splitlines()
    assert sum(json.loads(line)["event"] == "live_rail_safety_tripped" for line in events) == 1


@pytest.mark.asyncio
async def test_continue_while_still_railed_blocks_before_replacement(tmp_path: Path):
    executor = SyntheticMainExecutor(block_slot=1)
    controller = MainCollectionController(tmp_path, executor)
    await controller.start(mode="full_auto", operator_identity="investigator")
    await executor.started.wait()
    await controller.trip_live_rail(_trip())
    await controller.wait()

    executor.block_slot = None
    executor.release.set()
    executor.live_rail = {
        **executor.live_rail,
        "status": "railed",
        "channels": ["CH3"],
        "rail_channel_mask": 1 << 2,
    }
    blocked = await controller.continue_full_auto(operator_identity="investigator")
    assert blocked["state"] == "paused_by_gate"
    assert blocked["pause_reason_code"] == "live_wireless_rail_present"
    assert blocked["current_formal_slot"] == 1
    assert len(executor.attempts[1]) == 1

    executor.live_rail = {
        **executor.live_rail,
        "status": "clear",
        "channels": [],
        "rail_channel_mask": 0,
    }
    await controller.continue_full_auto(operator_identity="investigator")
    assert (await controller.wait())["state"] == "collection_complete"
    assert len(executor.attempts[1]) == 2


@pytest.mark.asyncio
async def test_single_run_rail_uses_run_one_slot_retry_without_mode_change(tmp_path: Path):
    executor = SyntheticMainExecutor(block_slot=1)
    controller = MainCollectionController(tmp_path, executor)
    await controller.start(mode="single_run", operator_identity="investigator")
    await executor.started.wait()
    await controller.trip_live_rail(_trip())
    paused = await controller.wait()

    assert paused["state"] == "paused_by_gate"
    assert paused["mode"] == "single_run"
    assert paused["next_action"] == "run_one_slot_to_retry_same_slot"
    with pytest.raises(RuntimeError, match="Run one pair"):
        await controller.continue_full_auto(operator_identity="investigator")

    executor.block_slot = None
    executor.release.set()
    await controller.start(mode="single_run", operator_identity="investigator")
    retried = await controller.wait()
    assert retried["mode"] == "single_run"
    assert retried["current_phase"] == "single_run_complete"
    # Pair interruption rule (PM ruling): Run one pair on a first Run records the whole pair, then stops.
    assert executor.accepted == [1, 2]
    assert 3 not in executor.attempts
    assert len(executor.attempts[1]) == 2
    assert executor.attempts[1][1]["first_epoch"] == 1


@pytest.mark.asyncio
async def test_first_authoritative_terminal_request_wins_both_orderings(tmp_path: Path):
    rail_executor = SyntheticMainExecutor(block_slot=1)
    rail_controller = MainCollectionController(tmp_path / "rail-first", rail_executor)
    await rail_controller.start(mode="full_auto", operator_identity="investigator")
    await rail_executor.started.wait()
    await rail_controller.trip_live_rail(_trip())
    await rail_controller.abort_current(operator_identity="investigator")
    assert rail_controller.status()["pause_reason_code"] == "live_wireless_rail_detected"
    assert rail_executor.abort_calls == 1

    operator_executor = SyntheticMainExecutor(block_slot=1)
    operator_controller = MainCollectionController(tmp_path / "operator-first", operator_executor)
    await operator_controller.start(mode="full_auto", operator_identity="investigator")
    await operator_executor.started.wait()
    stop = asyncio.create_task(
        operator_controller.abort_current(operator_identity="investigator")
    )
    while operator_controller.status().get("terminal_stop_context") is None:
        await asyncio.sleep(0)
    await operator_controller.trip_live_rail(_trip())
    await stop
    assert operator_controller.status()["pause_reason_code"] == "operator_abort"
    assert operator_executor.abort_calls == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "purpose,signal_state",
    [("PIPELINE_TEST", "NORMAL_EEG"), ("MAIN_EXPERIMENT", "IMPEDANCE_TEST")],
)
async def test_non_main_or_impedance_rail_cannot_mutate_main_progression(
    tmp_path: Path,
    purpose: str,
    signal_state: str,
):
    executor = SyntheticMainExecutor(block_slot=1)
    controller = MainCollectionController(tmp_path, executor)
    await controller.start(mode="full_auto", operator_identity="investigator")
    await executor.started.wait()
    before = controller.status()
    await controller.trip_live_rail(_trip(purpose=purpose, signal_state=signal_state))
    after = controller.status()
    assert after["terminal_stop_context"] is None
    assert after["state"] == before["state"]
    assert executor.abort_calls == 0
    executor.release.set()
    assert (await controller.wait())["state"] == "collection_complete"


@pytest.mark.asyncio
async def test_prestart_rail_and_unavailable_state_fail_closed_without_reservation(tmp_path: Path):
    for name, status, code in (
        ("railed", "railed", "live_wireless_rail_present"),
        ("unavailable", "unavailable", "live_wireless_rail_state_unavailable"),
    ):
        executor = SyntheticMainExecutor()
        executor.live_rail = {
            **executor.live_rail,
            "status": status,
            "channels": ["CH5"] if status == "railed" else [],
            "rail_channel_mask": 1 << 4 if status == "railed" else 0,
        }
        controller = MainCollectionController(tmp_path / name, executor)
        blocked = await controller.start(mode="full_auto", operator_identity="investigator")
        assert blocked["state"] == "paused_by_gate"
        assert blocked["pause_reason_code"] == code
        assert executor.attempts == {}


@pytest.mark.asyncio
async def test_rail_pause_and_evidence_survive_page_and_server_reload(tmp_path: Path):
    executor = SyntheticMainExecutor(block_slot=1)
    controller = MainCollectionController(tmp_path, executor)
    await controller.start(mode="full_auto", operator_identity="investigator")
    await executor.started.wait()
    await controller.trip_live_rail(_trip(mask=1 << 4))
    paused = await controller.wait()
    reloaded_page = controller.status(
        live_rail_state={
            "status": "clear",
            "channels": [],
            "rail_channel_mask": 0,
            "observed_at": "2026-08-17T12:00:02+00:00",
            "source_sample_identity": "wireless-cycle:1300",
        }
    )
    restarted = MainCollectionController(tmp_path, executor)

    for state in (paused, reloaded_page, restarted.status()):
        assert state["state"] == "paused_by_gate"
        assert state["pause_reason_code"] == "live_wireless_rail_detected"
        assert state["current_formal_slot"] == 1
        assert state["live_rail_safety"]["channels"] == ["CH5"]
        assert state["live_rail_safety"]["attempt_id"] == "attempt_01"
        assert state["unattended_continuation_armed"] is False
    assert reloaded_page["live_rail_safety"]["status"] == "clear"
    assert reloaded_page["live_rail_safety"]["current_channels"] == []
    assert reloaded_page["live_rail_safety"]["channels"] == ["CH5"]


@pytest.mark.asyncio
async def test_restart_during_latched_rail_shutdown_fails_closed_until_explicit_continue(
    tmp_path: Path,
):
    class SlowAbortExecutor(SyntheticMainExecutor):
        def __init__(self):
            super().__init__(block_slot=1)
            self.allow_abort = asyncio.Event()

        async def abort_current(self, reason):
            self.abort_calls += 1
            await self.allow_abort.wait()
            return {"status": "aborted", "reason": reason}

    executor = SlowAbortExecutor()
    first = MainCollectionController(tmp_path, executor)
    await first.start(mode="full_auto", operator_identity="investigator")
    await executor.started.wait()
    await first.trip_live_rail(_trip())

    restarted = MainCollectionController(tmp_path, executor)
    state = restarted.status()
    assert state["state"] == "restart_recovery_required"
    assert state["pause_reason_code"] == "live_wireless_rail_detected"
    assert state["unattended_continuation_armed"] is False
    assert len(executor.attempts[1]) == 1

    first._task.cancel()
    if first._abort_task is not None:
        first._abort_task.cancel()
    await asyncio.gather(
        first._task,
        *(tuple([first._abort_task]) if first._abort_task is not None else tuple()),
        return_exceptions=True,
    )
    executor.allow_abort.set()
    executor.block_slot = None
    executor.release.set()
    await restarted.continue_full_auto(operator_identity="investigator")
    completed = await restarted.wait()
    assert completed["state"] == "collection_complete"
    assert executor.attempts[1][0]["status"] == "ABORTED"
    assert len(executor.attempts[1]) == 2
    assert executor.attempts[1][1]["first_epoch"] == 1


@pytest.mark.asyncio
async def test_ten_night_live_rail_soak_has_no_latch_task_or_attempt_leak(tmp_path: Path):
    for cycle in range(10):
        rail_slot = None if cycle % 3 == 0 else (1 if cycle % 2 else 21)
        executor = SyntheticMainExecutor(block_slot=rail_slot)
        controller = MainCollectionController(tmp_path / f"night-{cycle}", executor)
        await controller.start(mode="full_auto", operator_identity="soak")
        if rail_slot is not None:
            await executor.started.wait()
            event = _trip(slot=rail_slot)
            await asyncio.gather(*(controller.trip_live_rail(event) for _ in range(8)))
            paused = await controller.wait()
            assert paused["state"] == "paused_by_gate"
            assert paused["current_formal_slot"] == rail_slot
            assert executor.abort_calls == 1
            for _ in range(5):
                assert controller.status()["pause_reason_code"] == "live_wireless_rail_detected"
            executor.block_slot = None
            executor.release.set()
            await controller.continue_full_auto(operator_identity="soak")
        completed = await controller.wait()
        assert completed["state"] == "collection_complete"
        assert completed["accepted_count"] == 24
        assert completed["live_rail_safety"]["tripped"] is False
        assert executor.accepted == list(range(1, 25))
        assert sum(len(rows) for rows in executor.attempts.values()) == (
            25 if rail_slot is not None else 24
        )
        assert controller._task is None or controller._task.done()
        assert controller._abort_task is None or controller._abort_task.done()
        assert len(controller.events_path.read_text(encoding="utf-8").splitlines()) <= 2048
