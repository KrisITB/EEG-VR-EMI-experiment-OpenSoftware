from __future__ import annotations

from eeg.routes_protocols import experiment1_acquisition_gate
from emulators.marker_transport import ProvisionalMarkerTransportInterface
from emulators.openbci import SyntheticOpenBCIBoard
from emulators.semantic_marker_codec import FrameType, SemanticMarkerFrame, decode_marker_bytes
from emulators.semantic_transmission import apply_complete_frame_attempt, plan_complete_frame


def test_phase3b_uses_abstract_marker_channel_over_six_raw_aux_bytes(tmp_path):
    descriptor = ProvisionalMarkerTransportInterface()
    assert descriptor.raw_aux_byte_count == 6
    assert descriptor.marker_byte_index == 0
    board = SyntheticOpenBCIBoard(sd_root=tmp_path / "sd")
    board.enter_marker_mode()
    board.queue_marker_byte(0x5A, scheduled_frame_index=1)
    marker = board.generate_authoritative_batch(start_index=1, frame_count=1).marker_frames[0]
    assert marker.raw_aux_bytes == (0x5A, 0, 0, 0, 0, 0)


def test_complete_semantic_frame_uses_phase3a_one_byte_transport(tmp_path):
    board = SyntheticOpenBCIBoard(sd_root=tmp_path / "sd")
    board.enter_marker_mode()
    frame = SemanticMarkerFrame(FrameType.RUN_START, 2, 55, b"12345678")
    attempt = plan_complete_frame(frame, start_frame_index=1)
    apply_complete_frame_attempt(board, attempt)
    last = attempt.scheduled_bytes[-1].authoritative_frame_index + 1
    batch = board.generate_authoritative_batch(start_index=0, frame_count=last)
    observed = bytes(marker.marker_byte for marker in batch.marker_frames if marker.marker_byte)
    assert observed == attempt.encoded_frame.marker_bytes
    assert decode_marker_bytes(observed).frames == (frame,)


def test_formal_acquisition_stays_blocked_after_phase3b():
    blocked = experiment1_acquisition_gate("aliasing_nyquist_proof", "formal")
    assert blocked["allowed"] is False
    assert blocked["hardware_interface_status"] == "provisional"
