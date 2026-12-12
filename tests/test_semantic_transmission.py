from __future__ import annotations

import inspect

import numpy as np
import pytest

from emulators.openbci import SyntheticOpenBCIBoard
from emulators.semantic_marker_codec import FrameType, SemanticMarkerFrame, decode_marker_bytes
from emulators.semantic_transmission import (
    DEFAULT_SEMANTIC_TRANSMISSION_TIMING,
    apply_complete_frame_attempt,
    calculate_frame_timing,
    plan_resend_if_unobserved,
    plan_complete_frame,
    plan_complete_frame_resend,
)


def _frame(frame_type=FrameType.RUN_START, event_id=7, payload=b"12345678"):
    return SemanticMarkerFrame(frame_type, 2, event_id, payload)


def test_complete_frame_schedule_has_no_individual_byte_retry_api():
    attempt = plan_complete_frame(_frame(), start_frame_index=1)
    marker_bytes = [item.marker_byte for item in attempt.scheduled_bytes]
    assert marker_bytes == list(attempt.encoded_frame.marker_bytes)
    assert len({item.byte_ordinal for item in attempt.scheduled_bytes}) == len(marker_bytes)
    assert not hasattr(attempt, "retry_byte")
    assert "retry_byte" not in inspect.getsource(plan_complete_frame)


def test_whole_frame_resend_preserves_event_id_and_every_encoded_byte():
    original = plan_complete_frame(_frame(event_id=99), start_frame_index=1)
    resend = plan_complete_frame_resend(original, start_frame_index=300)
    assert resend.attempt_number == 2
    assert resend.frame.semantic_event_id == original.frame.semantic_event_id == 99
    assert resend.encoded_frame.marker_bytes == original.encoded_frame.marker_bytes
    assert [item.marker_byte for item in resend.scheduled_bytes] == list(original.encoded_frame.marker_bytes)


def test_resend_policy_records_original_byte_status_and_never_resends_observed_frame():
    original = plan_complete_frame(_frame(event_id=101), start_frame_index=1)
    fully_observed = original.record_wireless_observation(original.encoded_frame.marker_bytes)
    assert plan_resend_if_unobserved(fully_observed) is None

    partial = original.record_wireless_observation(original.encoded_frame.marker_bytes[:9])
    resend = plan_resend_if_unobserved(partial)
    assert resend is not None
    assert partial.wireless_frame_observed is False
    assert partial.byte_observation_status[:9] == ("observed",) * 9
    assert all(value == "missing_or_different" for value in partial.byte_observation_status[9:])
    assert resend.frame.semantic_event_id == original.frame.semantic_event_id
    assert resend.scheduled_bytes[0].authoritative_frame_index > original.scheduled_bytes[-1].authoritative_frame_index


def test_partial_original_and_complete_resend_decode_to_one_event():
    original = plan_complete_frame(_frame(frame_type=FrameType.CONDITION_ONSET, payload=b"123456"), start_frame_index=1)
    resend = plan_complete_frame_resend(original, start_frame_index=400)
    stream = original.encoded_frame.marker_bytes[:17] + resend.encoded_frame.marker_bytes
    decoded = decode_marker_bytes(stream)
    assert decoded.frames == (original.frame,)


@pytest.mark.parametrize("frame_type,payload", [
    (FrameType.RUN_START, b"12345678"),
    (FrameType.RUN_END, b"12345678"),
    (FrameType.CONDITION_ONSET, b"123456"),
])
def test_worst_case_frame_lengths_fit_declared_stabilization_budget(frame_type, payload):
    timing = calculate_frame_timing(_frame(frame_type=frame_type, payload=payload))
    assert timing.inter_byte_interval_s == 0.020
    assert timing.total_stabilization_budget_use_s <= timing.allowed_stabilization_interval_s


def test_invalid_timing_configuration_that_cannot_fit_is_rejected():
    impossible = DEFAULT_SEMANTIC_TRANSMISSION_TIMING.with_allowed_interval(
        FrameType.CONDITION_ONSET, 0.5
    )
    with pytest.raises(ValueError, match="stabilization"):
        calculate_frame_timing(
            _frame(frame_type=FrameType.CONDITION_ONSET, payload=b"123456"),
            timing=impossible,
        )


def test_complete_frame_byte_placement_is_chunk_and_request_order_invariant(tmp_path):
    whole_board = SyntheticOpenBCIBoard(sd_root=tmp_path / "whole", seed=810)
    split_board = SyntheticOpenBCIBoard(sd_root=tmp_path / "split", seed=810)
    attempt = plan_complete_frame(_frame(), start_frame_index=1)
    for board in (whole_board, split_board):
        board.enter_marker_mode()
        apply_complete_frame_attempt(board, attempt)
    end = attempt.scheduled_bytes[-1].authoritative_frame_index + 1
    whole = whole_board.generate_authoritative_batch(start_index=0, frame_count=end)
    midpoint = end // 2
    late = split_board.generate_authoritative_batch(start_index=midpoint, frame_count=end - midpoint)
    early = split_board.generate_authoritative_batch(start_index=0, frame_count=midpoint)
    assert [item.marker_byte for item in whole.marker_frames] == [
        item.marker_byte for item in early.marker_frames + late.marker_frames
    ]
    assert np.array_equal(whole.values_uv, np.concatenate((early.values_uv, late.values_uv), axis=1))


def test_semantic_marker_transmission_does_not_change_eeg_values(tmp_path):
    marked = SyntheticOpenBCIBoard(sd_root=tmp_path / "marked", seed=811)
    plain = SyntheticOpenBCIBoard(sd_root=tmp_path / "plain", seed=811)
    marked.enter_marker_mode()
    attempt = plan_complete_frame(_frame(), start_frame_index=1)
    apply_complete_frame_attempt(marked, attempt)
    count = attempt.scheduled_bytes[-1].authoritative_frame_index + 1
    marked_batch = marked.generate_authoritative_batch(start_index=0, frame_count=count)
    plain_batch = plain.generate_authoritative_batch(start_index=0, frame_count=count)
    assert np.array_equal(marked_batch.values_uv, plain_batch.values_uv)
