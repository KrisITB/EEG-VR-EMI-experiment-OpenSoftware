from __future__ import annotations

import asyncio
import inspect
import json
import time
from types import SimpleNamespace

import numpy as np
import pytest

from eeg.app_runtime import EEGStreamService, WSClientManager
from eeg.board import BrainFlowManager
from eeg.filters import StreamingDisplayFilter
from eeg.protocols import ProtocolRunManager
from eeg.protocol_execution import ProtocolConductor
from emulators.openbci import SyntheticOpenBCIBoard


class _StopLoop(RuntimeError):
    pass


def test_quest_state_snapshot_rebuilds_authoritative_source_at_most_once(tmp_path):
    manager = BrainFlowManager()
    board = SyntheticOpenBCIBoard(sd_root=tmp_path / "sd", seed=17)
    manager.board = board
    manager.source_mode = "emulator"
    rebuilds = []
    original = board._rebuild_acquisition_source

    def counted_rebuild():
        rebuilds.append(1)
        original()

    board._rebuild_acquisition_source = counted_rebuild
    manager.update_emulator_vr_state(
        enabled=True,
        display_active=True,
        visual_state="BLACK",
        rate_hz=90,
        brightness_percent=100,
    )
    assert len(rebuilds) == 1

    manager.update_emulator_vr_state(
        enabled=True,
        display_active=True,
        visual_state="BLACK",
        rate_hz=90,
        brightness_percent=100,
    )
    assert len(rebuilds) == 1


def test_timing_interval_uses_append_journal_without_full_manifest_rewrite(tmp_path):
    manager = ProtocolRunManager(base_dir=tmp_path)
    manager.active_run = SimpleNamespace(run_dir=tmp_path)
    manager._manifest = {}
    manager.record_timing_qc_interval(
        {"interval_type": "stimulus_epoch", "sequence_index": 1},
        {"overall_qc_level": "PASS", "interval_count": 1},
    )

    assert not (tmp_path / "run_manifest.json").exists()
    assert not (tmp_path / "timing_qc.json").exists()
    rows = [
        json.loads(line)
        for line in (tmp_path / "timing_qc.intervals.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    assert rows == [{"interval_type": "stimulus_epoch", "sequence_index": 1}]


def test_condition_end_does_not_wait_for_redundant_status_broadcast():
    source = inspect.getsource(ProtocolConductor._run_timed_stimulus)
    block_complete_tail = source.split('phase="block_complete"', 1)[1]

    assert "await self._broadcast_status()" not in block_complete_tail

def _tone_amplitude(signal, frequency_hz, sample_rate_hz):
    values = np.asarray(signal, dtype=float)
    time_s = np.arange(values.size, dtype=float) / float(sample_rate_hz)
    basis = np.exp(-2j * np.pi * float(frequency_hz) * time_s)
    return float(2.0 * np.abs(np.dot(values, basis)) / values.size)


class _ChunkBoard:
    def __init__(self, chunks):
        self.chunks = list(chunks)
        self.poll_count = 0

    def get_board_data(self):
        self.poll_count += 1
        return self.chunks.pop(0) if self.chunks else np.zeros((16, 0), dtype=float)


class _CaptureBroadcasts:
    def __init__(self, board_manager):
        self.board_manager = board_manager
        self.payloads = []

    async def broadcast(self, message):
        self.payloads.append(json.loads(message))
        self.board_manager.is_streaming = False


class _CaptureCountBroadcasts:
    def __init__(self, board_manager, count):
        self.board_manager = board_manager
        self.count = int(count)
        self.payloads = []

    async def broadcast(self, message):
        self.payloads.append(json.loads(message))
        if len(self.payloads) >= self.count:
            self.board_manager.is_streaming = False


class _FilterSwitchBroadcasts:
    def __init__(self, board_manager, next_filter_mode):
        self.board_manager = board_manager
        self.next_filter_mode = next_filter_mode
        self.payloads = []

    async def broadcast(self, message):
        self.payloads.append(json.loads(message))
        if len(self.payloads) == 1:
            self.board_manager.filter_mode = self.next_filter_mode
        else:
            self.board_manager.is_streaming = False


class _PhaseFocusSwitchBroadcasts:
    def __init__(self, board_manager):
        self.board_manager = board_manager
        self.service = None
        self.payloads = []

    async def broadcast(self, message):
        self.payloads.append(json.loads(message))
        if len(self.payloads) == 1:
            self.service.set_phase_target_frequency_hz(25.0)
        else:
            self.board_manager.is_streaming = False


def test_websocket_broadcast_drops_stalled_client_without_blocking_healthy_client():
    class HealthySocket:
        def __init__(self):
            self.messages = []

        async def send_text(self, message):
            self.messages.append(message)

    class StalledSocket:
        async def send_text(self, _message):
            await asyncio.Event().wait()

    async def exercise():
        manager = WSClientManager(send_timeout_s=0.01)
        healthy = HealthySocket()
        stalled = StalledSocket()
        assert await manager.add(healthy) is True
        assert await manager.add(stalled) is True

        # broadcast only enqueues (per-client sender tasks, 2026-11-09); the
        # stalled client is dropped at its 0.01 s no-progress bound.
        await asyncio.wait_for(manager.broadcast("state-change"), timeout=0.2)
        await asyncio.sleep(0.1)

        assert healthy.messages == ["state-change"]
        assert await manager.count() == 1
        assert healthy in manager.clients
        assert stalled not in manager.clients
        await manager.shutdown()

    asyncio.run(exercise())


def test_stalled_dashboard_broadcast_does_not_delay_targeted_vr_command():
    class StalledDashboard:
        def __init__(self):
            self.started = asyncio.Event()
            self.release = asyncio.Event()

        async def send_text(self, _message):
            self.started.set()
            await self.release.wait()

    class VrSocket:
        def __init__(self):
            self.messages = []

        async def send_text(self, message):
            self.messages.append(message)

    async def exercise():
        manager = WSClientManager(send_timeout_s=0.2)
        dashboard = StalledDashboard()
        vr = VrSocket()
        assert await manager.add(dashboard) is True
        assert await manager.add(vr) is True
        await manager.register(dashboard, role="ui", session_id="run-1")
        await manager.register(vr, role="vr", session_id="run-1")

        broadcast_task = asyncio.create_task(manager.broadcast("eeg-payload"))
        await asyncio.wait_for(dashboard.started.wait(), timeout=0.05)
        sent = await asyncio.wait_for(
            manager.send_session("run-1", "blackout", role="vr"),
            timeout=0.05,
        )

        assert sent == 1
        # Queued for the VR socket's own sender, which the stalled dashboard
        # cannot hold up: delivered within a few loop turns.
        for _ in range(5):
            await asyncio.sleep(0)
        assert vr.messages == ["eeg-payload", "blackout"]
        dashboard.release.set()
        await broadcast_task
        await manager.shutdown()

    asyncio.run(exercise())


def test_board_stop_keeps_event_loop_responsive_during_slow_sync_cleanup(monkeypatch):
    manager = BrainFlowManager()
    manager.board = object()
    manager.is_streaming = True

    def slow_cleanup():
        time.sleep(0.1)
        manager.board = None
        manager.source_mode = "idle"
        return None

    monkeypatch.setattr(manager, "_safe_release", slow_cleanup)

    async def exercise():
        heartbeat_started_at = time.perf_counter()
        stop_task = asyncio.create_task(manager.stop())
        await asyncio.sleep(0.01)
        heartbeat_elapsed_s = time.perf_counter() - heartbeat_started_at

        assert heartbeat_elapsed_s < 0.05
        assert await stop_task == {"status": "stopped"}
        assert manager.is_streaming is False

    asyncio.run(exercise())


def _stream_board_manager(board, filter_mode, sample_rate_hz=250):
    return SimpleNamespace(
        is_streaming=True,
        board=board,
        _impedance_running=False,
        filter_mode=filter_mode,
        mains_freq=50,
        is_emulator=False,
        eeg_channels=list(range(16)),
        sample_rate=sample_rate_hz,
        railed_channels=set(),
        lsl_eeg_outlet=None,
        protocol_recording_service=None,
        source_mode="hardware",
    )


def test_impedance_display_observes_non_destructive_data_and_skips_scientific_sinks():
    chunk = np.tile(np.sin(2 * np.pi * 31.5 * np.arange(125) / 125.0), (16, 1))

    class ObserverBoard:
        destructive_reads = 0

        def get_board_data_count(self):
            return chunk.shape[1]

        def get_current_board_data(self, count):
            assert count == chunk.shape[1]
            return chunk

        def get_board_data(self):
            self.destructive_reads += 1
            raise AssertionError("diagnostic observer must not drain impedance transaction data")

    class Sink:
        def __init__(self):
            self.calls = 0

        def push_sample(self, *_args):
            self.calls += 1

        def write_sample(self, *_args, **_kwargs):
            self.calls += 1

    board = ObserverBoard()
    sink = Sink()
    manager = _stream_board_manager(board, "raw", 125)
    manager._impedance_running = True
    manager._impedance_active_channel = 7
    manager._impedance_progress_index = 7
    manager._impedance_progress_total = 16
    manager.recovery_required = False
    manager.lsl_eeg_outlet = sink
    manager.protocol_recording_service = sink
    broadcasts = _CaptureBroadcasts(manager)

    asyncio.run(EEGStreamService(manager, broadcasts, poll_interval_s=0.0)._run())

    assert board.destructive_reads == 0
    assert sink.calls == 0
    assert len(broadcasts.payloads) == 1
    payload = broadcasts.payloads[0]
    assert payload["signal_state"] == "IMPEDANCE_TEST"
    assert payload["scientific_eligible"] is False
    assert payload["impedance_context"] == {
        "frequency_hz": 31.5,
        "channel": 7,
        "index": 7,
        "total": 16,
    }
    observed = np.asarray(payload["data"], dtype=float)[:, 0]
    assert _tone_amplitude(observed, 31.5, 125) > 0.5


@pytest.mark.parametrize(
    ("filter_mode", "low_frequency_present", "mains_frequency_present"),
    [
        ("raw", True, True),
        ("notch", True, False),
        ("hp", False, True),
        ("full", False, False),
    ],
)
def test_dashboard_waveform_and_fft_share_selected_filter(
    filter_mode,
    low_frequency_present,
    mains_frequency_present,
):
    sample_rate_hz = 250
    time_s = np.arange(sample_rate_hz * 4, dtype=float) / sample_rate_hz
    signal = (
        20.0 * np.sin(2 * np.pi * 1.0 * time_s)
        + 20.0 * np.sin(2 * np.pi * 10.0 * time_s)
        + 20.0 * np.sin(2 * np.pi * 50.0 * time_s)
    )
    board = _ChunkBoard([np.tile(signal, (16, 1))])
    board_manager = _stream_board_manager(board, filter_mode, sample_rate_hz)
    broadcasts = _CaptureBroadcasts(board_manager)

    asyncio.run(EEGStreamService(board_manager, broadcasts, poll_interval_s=0.0)._run())

    assert len(broadcasts.payloads) == 1
    payload = broadcasts.payloads[0]
    assert payload["filter_mode"] == filter_mode
    assert payload["display_pipeline_version"] == "eeg_processed_signal_v3"
    assert payload["fft_source"] == "data"
    assert payload["filter_applied"] is True
    assert payload["display_mode"] == ("raw" if filter_mode == "raw" else "filtered")
    assert payload["data"] == payload["fft_data"]
    assert payload["spectrogram_pipeline_version"] == "eeg_spectrogram_signal_v1"
    assert payload["spectrogram_filter_mode"] == "full"
    assert len(payload["spectrogram_data"]) == len(payload["data"])
    assert payload["polar_filter_mode"] == "full"
    assert len(payload["polar_data"]) == len(payload["data"])
    output = np.asarray(payload["data"], dtype=float)[:, 0]
    assert (_tone_amplitude(output, 1.0, sample_rate_hz) > 10.0) is low_frequency_present
    assert (_tone_amplitude(output, 50.0, sample_rate_hz) > 10.0) is mains_frequency_present
    assert _tone_amplitude(output, 10.0, sample_rate_hz) > 10.0


def test_spectrogram_filter_is_independent_from_waveform_and_fft_filter():
    sample_rate_hz = 250
    time_s = np.arange(sample_rate_hz * 4, dtype=float) / sample_rate_hz
    signal = (
        20.0 * np.sin(2 * np.pi * 1.0 * time_s)
        + 20.0 * np.sin(2 * np.pi * 10.0 * time_s)
        + 20.0 * np.sin(2 * np.pi * 50.0 * time_s)
    )
    board = _ChunkBoard([np.tile(signal, (16, 1))])
    board_manager = _stream_board_manager(board, "full", sample_rate_hz)
    broadcasts = _CaptureBroadcasts(board_manager)
    service = EEGStreamService(board_manager, broadcasts, poll_interval_s=0.0)
    assert service.set_spectrogram_filter_mode("raw") == "raw"

    asyncio.run(service._run())

    payload = broadcasts.payloads[0]
    fft_signal = np.asarray(payload["data"], dtype=float)[:, 0]
    spectrogram_signal = np.asarray(payload["spectrogram_data"], dtype=float)[:, 0]
    assert payload["filter_mode"] == "full"
    assert payload["spectrogram_filter_mode"] == "raw"
    assert _tone_amplitude(fft_signal, 1.0, sample_rate_hz) < 10.0
    assert _tone_amplitude(fft_signal, 50.0, sample_rate_hz) < 10.0
    assert _tone_amplitude(spectrogram_signal, 1.0, sample_rate_hz) > 10.0
    assert _tone_amplitude(spectrogram_signal, 50.0, sample_rate_hz) > 10.0
    with pytest.raises(ValueError, match="Unknown spectrogram filter mode"):
        service.set_spectrogram_filter_mode("invented")


def test_phase_polar_filter_is_independent_from_fft_and_spectrogram_filters():
    sample_rate_hz = 250
    time_s = np.arange(sample_rate_hz * 4, dtype=float) / sample_rate_hz
    signal = (
        20.0 * np.sin(2 * np.pi * 1.0 * time_s)
        + 20.0 * np.sin(2 * np.pi * 10.0 * time_s)
        + 20.0 * np.sin(2 * np.pi * 50.0 * time_s)
    )
    board = _ChunkBoard([np.tile(signal, (16, 1))])
    board_manager = _stream_board_manager(board, "full", sample_rate_hz)
    broadcasts = _CaptureBroadcasts(board_manager)
    service = EEGStreamService(board_manager, broadcasts, poll_interval_s=0.0)
    assert service.set_polar_filter_mode("raw") == "raw"

    asyncio.run(service._run())

    payload = broadcasts.payloads[0]
    fft_signal = np.asarray(payload["data"], dtype=float)[:, 0]
    polar_signal = np.asarray(payload["polar_data"], dtype=float)[:, 0]
    assert payload["filter_mode"] == "full"
    assert payload["spectrogram_filter_mode"] == "full"
    assert payload["polar_filter_mode"] == "raw"
    assert _tone_amplitude(fft_signal, 1.0, sample_rate_hz) < 10.0
    assert _tone_amplitude(fft_signal, 50.0, sample_rate_hz) < 10.0
    assert _tone_amplitude(polar_signal, 1.0, sample_rate_hz) > 10.0
    assert _tone_amplitude(polar_signal, 50.0, sample_rate_hz) > 10.0
    with pytest.raises(ValueError, match="Unknown polar filter mode"):
        service.set_polar_filter_mode("invented")


def test_cycle_diagnostic_uses_raw_pre_notch_data_when_display_is_full_filtered():
    sample_rate_hz = 125
    time_s = np.arange(sample_rate_hz * 2, dtype=float) / sample_rate_hz
    channel_phases_deg = np.asarray([0.0] * 8 + [-72.0] * 8)
    eeg = np.asarray([
        4.0 * np.cos(2.0 * np.pi * 50.0 * time_s + np.deg2rad(phase_deg))
        for phase_deg in channel_phases_deg
    ])
    board = _ChunkBoard([eeg])
    board_manager = _stream_board_manager(board, "full", sample_rate_hz)
    broadcasts = _CaptureBroadcasts(board_manager)

    asyncio.run(EEGStreamService(board_manager, broadcasts, poll_interval_s=0.0)._run())

    payload = broadcasts.payloads[0]
    snapshot = payload["phase_cycle_diagnostic"]
    diagnostic = snapshot["targets"]["50"]
    filtered_signal = np.asarray(payload["data"], dtype=float)[:, 0]
    assert payload["phase_cycle_source"] == "dashboard_data_raw_pre_notch_uv"
    assert payload["phase_cycle_filter_mode"] == "raw_pre_notch"
    assert diagnostic["status"] == "established"
    assert diagnostic["source_mode"] == "hardware"
    assert abs(diagnostic["groups"]["daisy"]["phase_deg"] + 72.0) < 0.2
    assert _tone_amplitude(filtered_signal, 50.0, sample_rate_hz) < 1.0
    assert diagnostic["groups"]["cyton"]["mean_amplitude_uv"] > 3.9
    assert diagnostic["groups"]["cyton"]["coherent_component"]["amplitude_uv"] > 3.9
    assert abs(diagnostic["groups"]["daisy"]["coherent_component"]["phase_deg"] + 72.0) < 0.2
    assert diagnostic["channels"][0]["relative_coefficient_uv"]["real"] > 3.9
    assert diagnostic["phase_nodes_deg"] == [0.0, 72.0, 144.0, 216.0, 288.0]
    assert max(abs(value) for value in diagnostic["groups"]["cyton"]["folded_uv"]) > 3.0


def test_cycle_diagnostic_snapshot_updates_at_five_hz_by_sample_count():
    sample_rate_hz = 125
    chunk_samples = 5
    time_s = np.arange(sample_rate_hz * 3, dtype=float) / sample_rate_hz
    signal = 4.0 * np.cos(2.0 * np.pi * 50.0 * time_s)
    chunks = [np.tile(chunk, (16, 1)) for chunk in np.split(signal, 75)]
    board = _ChunkBoard(chunks)
    board_manager = _stream_board_manager(board, "full", sample_rate_hz)
    broadcasts = _CaptureCountBroadcasts(board_manager, count=len(chunks))
    service = EEGStreamService(board_manager, broadcasts, poll_interval_s=0.0)

    asyncio.run(service._run())

    snapshots = [
        payload["phase_cycle_diagnostic"]
        for payload in broadcasts.payloads
        if payload["phase_cycle_diagnostic"] is not None
    ]
    assert len(broadcasts.payloads) == 75
    assert [snapshot["diagnostic_sequence_id"] for snapshot in snapshots] == list(range(1, 8))
    assert snapshots[0]["status"] == "waiting"
    assert snapshots[-1]["status"] == "established"
    assert [snapshot["sample_end_index"] for snapshot in snapshots[1:]] == [250, 275, 300, 325, 350, 375]
    assert snapshots[-1]["targets"]["25"]["sample_end_index"] == 375
    assert snapshots[-1]["targets"]["50"]["sample_end_index"] == 375
    assert snapshots[-1]["tracker"]["status"] == "acquiring"
    history = service.get_history(float("-inf"), float("inf"))
    assert len(history) == len(broadcasts.payloads)
    assert all(payload["phase_cycle_diagnostic"] is None for payload in history)
    assert chunk_samples == sample_rate_hz // 25


def test_coherent_tracker_uses_twenty_seconds_three_confirmations_and_is_held():
    sample_rate_hz = 125
    chunk_samples = 25
    total_samples = sample_rate_hz * 23
    time_s = np.arange(total_samples, dtype=float) / sample_rate_hz
    signal = (
        5.0 * np.cos(2.0 * np.pi * 49.98 * time_s)
        + 3.0 * np.cos(2.0 * np.pi * 24.97 * time_s)
    )
    chunks = [
        np.tile(signal[start:start + chunk_samples], (16, 1))
        for start in range(0, total_samples, chunk_samples)
    ]
    board = _ChunkBoard(chunks)
    board_manager = _stream_board_manager(board, "full", sample_rate_hz)
    broadcasts = _CaptureCountBroadcasts(board_manager, count=len(chunks))
    service = EEGStreamService(board_manager, broadcasts, poll_interval_s=0.0)

    asyncio.run(service._run())

    snapshots = [
        payload["phase_cycle_diagnostic"]
        for payload in broadcasts.payloads
        if payload["phase_cycle_diagnostic"] is not None
    ]
    locked_tracker_snapshots = [
        snapshot for snapshot in snapshots
        if snapshot["tracker"]["estimates"]["50"].get("lifecycle_state") == "LOCKED"
    ]
    assert locked_tracker_snapshots[0]["sample_end_index"] == 2750
    assert locked_tracker_snapshots[0]["tracker"]["tracker_sequence_id"] == 4
    assert locked_tracker_snapshots[-1]["sample_end_index"] == 2875
    assert locked_tracker_snapshots[-1]["tracker"]["tracker_sequence_id"] == 5
    held_ids = [
        snapshot["tracker"]["tracker_sequence_id"]
        for snapshot in locked_tracker_snapshots
        if snapshot["sample_end_index"] < 2875
    ]
    assert held_ids and set(held_ids) == {4}
    tracked_50 = locked_tracker_snapshots[-1]["target_sets"]["tracked"]["50"]
    tracked_25 = locked_tracker_snapshots[-1]["target_sets"]["tracked"]["25"]
    assert tracked_50["active_target_frequency_hz"] == pytest.approx(49.98, abs=0.015)
    assert tracked_25["active_target_frequency_hz"] is None
    assert tracked_25["status"] == "established"
    assert tracked_25["observed_25hz_tracker_context"]["locked_hz"] == pytest.approx(
        24.97, abs=0.015
    )
    assert tracked_25["observed_25hz_tracker_context"]["role"] == (
        "observed_strongest_local_peak_context_only"
    )
    assert tracked_25["predicted_alias_targets"]["H2"][
        "active_target_frequency_hz"
    ] == pytest.approx(25.04, abs=0.03)
    assert tracked_25["predicted_alias_targets"]["H3"][
        "active_target_frequency_hz"
    ] == pytest.approx(24.94, abs=0.03)
    assert tracked_50["tracker_sequence_id"] == 5
    assert tracked_25["tracker_sequence_id"] == 5
    assert locked_tracker_snapshots[-1]["tracker"]["stream_generation"] == (
        locked_tracker_snapshots[-1]["stream_generation"]
    )
    assert locked_tracker_snapshots[-1]["tracker"]["source_identity"] == (
        locked_tracker_snapshots[-1]["source_identity"]
    )


def test_phase_snapshot_batches_both_focuses_without_recalculation_on_focus_change():
    sample_rate_hz = 125
    time_s = np.arange(sample_rate_hz * 2 + 12, dtype=float) / sample_rate_hz
    signal = (
        3.0 * np.cos(2.0 * np.pi * 50.0 * time_s)
        + 2.0 * np.cos(2.0 * np.pi * 25.0 * time_s)
    )
    chunks = [
        np.tile(signal[: sample_rate_hz * 2], (16, 1)),
        np.tile(signal[sample_rate_hz * 2 :], (16, 1)),
    ]
    board = _ChunkBoard(chunks)
    board_manager = _stream_board_manager(board, "full", sample_rate_hz)
    broadcasts = _PhaseFocusSwitchBroadcasts(board_manager)
    service = EEGStreamService(board_manager, broadcasts, poll_interval_s=0.0)
    broadcasts.service = service

    asyncio.run(service._run())

    snapshot = broadcasts.payloads[0]["phase_cycle_diagnostic"]
    assert broadcasts.payloads[1]["phase_cycle_diagnostic"] is None
    target_25 = snapshot["targets"]["25"]
    target_50 = snapshot["targets"]["50"]
    assert snapshot["status"] == "established"
    assert snapshot["window_samples"] == 250
    assert snapshot["sample_start_index"] == 0
    assert snapshot["sample_end_index"] == 250
    assert target_25["phase_time_origin"] == "stream_generation_sample_index_0"
    assert target_25["signal_source"] == "dashboard_data_raw_pre_notch_uv"
    assert target_25["signal_filter"] == "raw_pre_notch"
    assert target_25["groups"]["cyton"]["mean_amplitude_uv"] > 1.9
    assert target_50["groups"]["cyton"]["mean_amplitude_uv"] > 2.9
    assert abs(target_25["groups"]["cyton"]["stream_phase_deg"]) < 0.2
    assert broadcasts.payloads[0]["filter_mode"] == "full"
    assert broadcasts.payloads[1]["filter_mode"] == "full"


def test_filtered_stream_emits_the_first_arriving_chunk_without_raw_warmup():
    sample_rate_hz = 125
    time_s = np.arange(128, dtype=float) / sample_rate_hz
    signal = 20.0 * np.sin(2 * np.pi * 10.0 * time_s)
    chunks = [np.tile(part, (16, 1)) for part in np.split(signal, 4)]
    board = _ChunkBoard(chunks)
    board_manager = _stream_board_manager(board, "full", sample_rate_hz)
    broadcasts = _CaptureBroadcasts(board_manager)

    asyncio.run(EEGStreamService(board_manager, broadcasts, poll_interval_s=0.0)._run())

    assert board.poll_count == 1
    assert len(broadcasts.payloads) == 1
    payload = broadcasts.payloads[0]
    assert payload["filter_mode"] == "full"
    assert payload["display_mode"] == "filtered"
    assert payload["data"] == payload["fft_data"]
    assert len(payload["fft_data"]) == 32


def test_filter_switch_resets_causal_state_and_emits_next_arriving_chunk():
    sample_rate_hz = 250
    first_time = np.arange(sample_rate_hz * 4, dtype=float) / sample_rate_hz
    next_time = np.arange(25, dtype=float) / sample_rate_hz + 4.0
    first = 15.0 * np.sin(2 * np.pi * 50.0 * first_time)
    following = 15.0 * np.sin(2 * np.pi * 50.0 * next_time)
    board = _ChunkBoard([
        np.tile(first, (16, 1)),
        np.tile(following, (16, 1)),
    ])
    board_manager = _stream_board_manager(board, "raw", sample_rate_hz)
    broadcasts = _FilterSwitchBroadcasts(board_manager, "notch")

    asyncio.run(EEGStreamService(board_manager, broadcasts, poll_interval_s=0.0)._run())

    assert board.poll_count == 2
    assert [payload["filter_mode"] for payload in broadcasts.payloads] == ["raw", "notch"]
    switched = broadcasts.payloads[1]
    assert switched["display_pipeline_version"] == "eeg_processed_signal_v3"
    assert switched["fft_source"] == "data"
    assert switched["data"] == switched["fft_data"]
    assert len(switched["data"]) == len(following)
    expected_filter = StreamingDisplayFilter(
        channel_count=1,
        sample_rate_hz=sample_rate_hz,
        filter_mode="notch",
        mains_freq=50,
    )
    expected = expected_filter.process(following)
    assert np.allclose(np.asarray(switched["data"])[:, 0], expected, atol=0.011)


@pytest.mark.parametrize("filter_mode", ["notch", "hp", "full"])
def test_streaming_display_filter_is_chunk_partition_invariant(filter_mode):
    sample_rate_hz = 125
    time_s = np.arange(sample_rate_hz * 12, dtype=float) / sample_rate_hz
    signal = (
        20.0 * np.sin(2 * np.pi * 1.0 * time_s)
        + 20.0 * np.sin(2 * np.pi * 10.0 * time_s)
        + 20.0 * np.sin(2 * np.pi * 50.0 * time_s)
        + 20.0 * np.sin(2 * np.pi * 60.0 * time_s)
    )
    matrix = np.tile(signal, (16, 1))

    whole_filter = StreamingDisplayFilter(
        channel_count=16,
        sample_rate_hz=sample_rate_hz,
        filter_mode=filter_mode,
        mains_freq=50,
    )
    expected = whole_filter.process(matrix)

    chunked_filter = StreamingDisplayFilter(
        channel_count=16,
        sample_rate_hz=sample_rate_hz,
        filter_mode=filter_mode,
        mains_freq=50,
    )
    chunk_widths = (3, 5, 4, 17, 2, 11)
    chunks = []
    start = 0
    width_index = 0
    while start < matrix.shape[1]:
        stop = min(matrix.shape[1], start + chunk_widths[width_index % len(chunk_widths)])
        chunks.append(chunked_filter.process(matrix[:, start:stop]))
        start = stop
        width_index += 1
    actual = np.concatenate(chunks, axis=1)

    assert np.array_equal(actual, expected)
    settled = actual[0, sample_rate_hz * 4:]
    if filter_mode in {"hp", "full"}:
        assert _tone_amplitude(settled, 1.0, sample_rate_hz) < 0.1
    else:
        assert _tone_amplitude(settled, 1.0, sample_rate_hz) > 10.0
    if filter_mode in {"notch", "full"}:
        assert _tone_amplitude(settled, 50.0, sample_rate_hz) < 0.1
        assert _tone_amplitude(settled, 60.0, sample_rate_hz) < 0.1
    else:
        assert _tone_amplitude(settled, 50.0, sample_rate_hz) > 10.0
    assert _tone_amplitude(settled, 10.0, sample_rate_hz) > 10.0


def test_marker_observation_waits_for_sample_clock_mapping(monkeypatch):
    observation = SimpleNamespace(host_observation_timestamp_s=4.5)
    metadata = SimpleNamespace(
        completed_delivery_timestamp_s=5.0,
        cycle_index=37,
        daisy_production_index=75,
    )

    class Board:
        def __init__(self):
            self.poll = 0

        def get_board_data(self):
            self.poll += 1
            if self.poll == 1:
                return np.zeros((16, 0), dtype=float)
            return np.zeros((16, 1), dtype=float)

        def drain_wireless_row_metadata(self):
            return () if self.poll == 1 else (metadata,)

        def drain_wireless_marker_observations(self):
            return (observation,) if self.poll == 1 else ()

    class Recorder:
        def __init__(self):
            self.marker_calls = []
            self.sample_calls = []

        def write_wireless_marker_observation(self, item, **kwargs):
            self.marker_calls.append((item, kwargs))

        def write_sample(self, *_args, **kwargs):
            self.sample_calls.append(kwargs)
            raise _StopLoop

    recorder = Recorder()
    board_manager = SimpleNamespace(
        is_streaming=True,
        board=Board(),
        _impedance_running=False,
        filter_mode="raw",
        mains_freq=50,
        is_emulator=True,
        eeg_channels=list(range(16)),
        sample_rate=125,
        railed_channels=set(),
        lsl_eeg_outlet=None,
        protocol_recording_service=recorder,
    )
    monkeypatch.setattr("eeg.app_runtime.local_clock", lambda: 100.0)
    service = EEGStreamService(
        board_manager,
        SimpleNamespace(),
        poll_interval_s=0.0,
    )

    with pytest.raises(_StopLoop):
        asyncio.run(service._run())

    assert recorder.marker_calls == [
        (
            observation,
            {
                "host_observation_timestamp_s": 99.5,
                "host_clock_domain": "lsl_local_clock.v1",
            },
        )
    ]
    assert recorder.sample_calls == [
        {
            "source_sample_identity": "wireless-cycle:37",
            "packet_counter": 37,
        }
    ]
