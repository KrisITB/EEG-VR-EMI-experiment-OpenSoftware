from __future__ import annotations

from types import SimpleNamespace
import time

import pytest

from eeg.acquisition.semantic_markers import (
    CAMPAIGN_ATTEMPT_IDENTITY_DERIVATION_VERSION,
    SemanticMarkerTransmitter,
)
from eeg.protocol_execution import ProtocolBlock, ProtocolConductor, ProtocolExecutionPlan
from emulators.openbci import SyntheticOpenBCIBoard
from emulators.semantic_marker_codec import SAFE_MARKER_ALPHABET, encode_frame


class _Manager:
    def __init__(self, board):
        self.board = board


def test_condition_onset_uses_v2_and_one_complete_retry_with_same_identity(tmp_path):
    board = SyntheticOpenBCIBoard(sd_root=tmp_path / "sd", seed=1)
    result = SemanticMarkerTransmitter(_Manager(board)).condition_onset(
        run_id="run-1",
        sequence_index=0,
        rate_hz=90,
        permutation_index=1,
        position_in_permutation=1,
    )
    assert result["semantic_marker_protocol_version"] == 2
    assert result["frame_type"] == "CONDITION_ONSET"
    assert len(result["attempts"]) == 2
    assert all(item["status"] == "scheduled" for item in result["attempts"])
    assert result["retry_policy"]["byte_retry_allowed"] is False
    assert result["retry_policy"]["reuse_semantic_event_id"] is True
    expected_bytes = sum(len(item["encoded_marker_bytes"]) for item in result["attempts"])
    truth = board._marker_timeline.marker_truth()
    assert len(truth) == expected_bytes
    assert not board._marker_timeline.overwrite_diagnostics


def test_emulator_exposes_each_wireless_marker_observation_once(tmp_path):
    board = SyntheticOpenBCIBoard(sd_root=tmp_path / "sd", seed=1)
    board.prepare_session()
    board.start_stream()
    result = SemanticMarkerTransmitter(_Manager(board)).run_event("run-1", "RUN_START")
    last_frame = max(item["scheduled_end_frame_index"] for item in result["attempts"])
    batch = board.generate_wireless_samples(start_cycle=0, num_rows=(last_frame // 2) + 2)
    board._pending_wireless_marker_observations.extend(batch.marker_observations)
    first = board.drain_wireless_marker_observations()
    second = board.drain_wireless_marker_observations()
    assert len(first) == sum(len(item["encoded_marker_bytes"]) for item in result["attempts"])
    assert second == ()


def test_unavailable_transport_is_evidence_not_a_fake_observation():
    result = SemanticMarkerTransmitter(_Manager(object())).run_event("run-1", "RUN_START")
    assert result["attempts"] == [{
        "attempt_number": 1,
        "status": "transport_unavailable",
        "reason": "board_does_not_expose_phase3a_marker_queue",
        "wireless_observation_status": "unavailable",
    }]
    assert result["formal_observation_requirement_satisfied"] is False


def test_run_end_is_scheduled_after_elapsed_sd_rows_when_stream_lags(tmp_path):
    board = SyntheticOpenBCIBoard(sd_root=tmp_path / "sd", seed=1)
    board.prepare_session()
    board.start_stream()
    board.sd_recorder.start("30min", board, run_id="run-1")
    try:
        # Model the post-flight impedance interval: SD time advances while the
        # wireless stream index remains behind and disk catch-up is deferred.
        board.sd_recorder._last_flush_s = time.perf_counter() - 2.0
        projected = board.sd_recorder.projected_sample_index()

        result = SemanticMarkerTransmitter(_Manager(board)).run_event(
            "run-1", "RUN_END"
        )

        assert result["attempts"][0]["scheduled_start_frame_index"] >= projected + 2
    finally:
        board.sd_recorder.stop(board)


def test_attempt_identity_changes_only_tag_and_event_ids_not_wire_shape():
    run_id = "run_007"
    first_key = "run_007_attempt_01"
    second_key = "run_007_attempt_02"
    first_run = SemanticMarkerTransmitter.build_run_frame(
        run_id, "RUN_START", attempt_key=first_key, campaign_id="campaign-0001"
    )
    second_run = SemanticMarkerTransmitter.build_run_frame(
        run_id, "RUN_START", attempt_key=second_key, campaign_id="campaign-0001"
    )
    first_condition = SemanticMarkerTransmitter.build_condition_frame(
        run_id=run_id,
        attempt_key=first_key,
        campaign_id="campaign-0001",
        sequence_index=17,
        rate_hz=90,
        permutation_index=4,
        position_in_permutation=1,
    )
    second_condition = SemanticMarkerTransmitter.build_condition_frame(
        run_id=run_id,
        attempt_key=second_key,
        campaign_id="campaign-0001",
        sequence_index=17,
        rate_hz=90,
        permutation_index=4,
        position_in_permutation=1,
    )

    assert first_run.payload != second_run.payload
    assert first_run.semantic_event_id != second_run.semantic_event_id
    assert first_condition.semantic_event_id != second_condition.semantic_event_id
    assert first_condition.payload == second_condition.payload
    for first, second in ((first_run, second_run), (first_condition, second_condition)):
        first_encoded = encode_frame(first)
        second_encoded = encode_frame(second)
        assert len(first.payload) == len(second.payload)
        assert len(first_encoded.raw_bytes) == len(second_encoded.raw_bytes)
        assert len(first_encoded.marker_bytes) == len(second_encoded.marker_bytes)
        assert set(first_encoded.marker_bytes) <= set(SAFE_MARKER_ALPHABET)
        assert set(second_encoded.marker_bytes) <= set(SAFE_MARKER_ALPHABET)


@pytest.mark.asyncio
async def test_conductor_plumbs_attempt_key_into_semantic_condition_evidence():
    recorded = []

    class Runtime:
        async def sleep(self, _seconds):
            return None

        async def set_vr_refresh_rate(self, _hz):
            return {"status": "ok"}

        async def capture_screenshot(self):
            return {"status": "error", "message": "audit capture"}

        async def broadcast_event(self, _event):
            return None

    class Manager:
        active_run = SimpleNamespace(run_dir=None)

        def record_manifest_event(self, _event, _payload):
            return None

        def record_semantic_marker_evidence(self, evidence):
            recorded.append(evidence)

        def record_host_condition_event(self, _evidence):
            return None

        def status(self):
            return {}

    class BoardManager:
        board = object()

        def push_marker(self, _marker):
            return 1.0

    conductor = ProtocolConductor(Manager(), BoardManager(), Runtime())
    block = ProtocolBlock(
        0, "90_hz", "WHITE", 90, 0.0, "WHITE_90HZ", requires_vr_ack=False,
        permutation_index=1, position_in_permutation=1,
    )
    plan = ProtocolExecutionPlan(
        "run_007",
        "aliasing_nyquist_proof",
        (block,),
        require_vr_ack=False,
        design={
            "phase7a1_attempt": True,
            "phase6b_nonformal_enabled": False,
            "attempt_key": "run_007_attempt_02",
            "campaign_id": "campaign-0001",
        },
    )

    await conductor._run_block(plan, block)

    assert recorded[0]["attempt_key"] == "run_007_attempt_02"
    assert recorded[0]["campaign_id"] == "campaign-0001"
    assert (
        recorded[0]["semantic_identity_derivation_version"]
        == CAMPAIGN_ATTEMPT_IDENTITY_DERIVATION_VERSION
    )


@pytest.mark.asyncio
async def test_fallback_epoch_orders_screenshot_semantics_observation_and_retained_boundary():
    events = []

    class Clock:
        value = 10.0

        def now(self):
            return self.value

        async def sleep(self, seconds):
            events.append(("sleep", float(seconds)))
            self.value += max(0.0, float(seconds))

    class Runtime:
        async def sleep(self, seconds):
            await clock.sleep(seconds)

        async def set_vr_refresh_rate(self, hz):
            events.append(("refresh_verified", hz))
            return {"status": "ok"}

        async def capture_screenshot(self):
            events.append(("screenshot", None))
            return {"status": "error", "message": "audit capture"}

        async def broadcast_event(self, _event):
            return None

    class Manager:
        active_run = SimpleNamespace(run_dir=None)

        def record_manifest_event(self, event, payload):
            events.append((event, payload))

        def record_semantic_marker_evidence(self, evidence):
            events.append(("semantic_condition_onset", evidence["semantic_event_id"]))

        def record_host_condition_event(self, evidence):
            events.append((f"host_{evidence['event_type'].lower()}", evidence["semantic_event_id"]))

        def status(self):
            return {}

    class BoardManager:
        board = object()

        def push_marker(self, marker):
            marker_type = marker.split(":", 1)[0]
            events.append((f"lsl_{marker_type.lower()}", None))
            return 1.0

    clock = Clock()
    conductor = ProtocolConductor(
        Manager(), BoardManager(), Runtime(), monotonic_clock=clock.now, deadline_sleep=clock.sleep
    )
    block = ProtocolBlock(
        0, "90_hz", "WHITE", 90, 0.1, "WHITE_90HZ", requires_vr_ack=False,
        permutation_index=1, position_in_permutation=1,
    )
    plan = ProtocolExecutionPlan(
        "audit-run", "aliasing_nyquist_proof", (block,), require_vr_ack=False,
        design={"phase7a1_attempt": True, "phase6b_nonformal_enabled": False},
    )
    await conductor._run_block(plan, block)

    names = [name for name, _payload in events]
    assert names.index("refresh_verified") < names.index("screenshot")
    assert names.index("screenshot") < names.index("semantic_condition_onset")
    assert names.index("semantic_condition_onset") < names.index("semantic_marker_observation_boundary")
    assert names.index("semantic_marker_observation_boundary") < names.index("lsl_condition_start")
    assert names.index("lsl_condition_start") < names.index("lsl_condition_end")
    retained = names[names.index("lsl_condition_start") + 1:names.index("lsl_condition_end")]
    assert "screenshot" not in retained
    assert "refresh_verified" not in retained
