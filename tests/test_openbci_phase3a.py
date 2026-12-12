from __future__ import annotations

import numpy as np
import pytest

from eeg.routes_protocols import experiment1_acquisition_gate
from emulators.cyton_wireless import BoardGroup
from emulators.openbci import SyntheticOpenBCIBoard
from emulators.provisional_sd import parse_provisional_sd_file, write_provisional_sd_file


def _board(tmp_path, *, seed=404):
    board = SyntheticOpenBCIBoard(sd_root=tmp_path / f"sd-{seed}", seed=seed)
    board.enter_marker_mode()
    return board


def test_same_authoritative_marker_frame_feeds_sd_and_expected_wireless_packet(tmp_path):
    board = _board(tmp_path)
    board.queue_marker_byte(0x5A, scheduled_frame_index=1)
    authoritative = board.generate_authoritative_batch(start_index=0, frame_count=3)
    sd_path = tmp_path / "marker.TXT"
    write_provisional_sd_file(sd_path, authoritative)
    wireless = board.generate_wireless_samples(start_cycle=0, num_rows=1)
    packet = wireless.packets[0]
    assert authoritative.marker_frames[1].marker_byte == 0x5A
    assert parse_provisional_sd_file(sd_path)[1].raw_aux_bytes == (0x5A, 0, 0, 0, 0, 0)
    assert packet.board_group is BoardGroup.CYTON
    assert packet.production_index == 1
    assert packet.package_counter == 1
    assert packet.marker_frame_index == 1
    assert packet.marker_byte == 0x5A
    observation = wireless.marker_observations[0]
    assert observation.marker_byte == 0x5A
    assert observation.authoritative_frame_index == 1
    assert observation.wireless_packet_index == 1
    assert observation.wireless_packet_counter == 1
    assert observation.status == "observed"


def test_dropped_wireless_marker_packet_retains_sd_and_reports_missing_observation(tmp_path):
    board = _board(tmp_path)
    board.queue_marker_byte(0x66, scheduled_frame_index=2)
    authoritative = board.generate_authoritative_batch(start_index=0, frame_count=3)
    sd_path = tmp_path / "loss.TXT"
    write_provisional_sd_file(sd_path, authoritative)
    wireless = board.generate_wireless_samples(
        start_cycle=0, num_rows=1, dropped_production_indices={2}
    )
    assert parse_provisional_sd_file(sd_path)[2].marker_byte == 0x66
    observation = wireless.marker_observations[0]
    assert observation.authoritative_frame_index == 2
    assert observation.expected_packet_group is BoardGroup.DAISY
    assert observation.dropped is True
    assert observation.missing is True
    assert observation.status == "missing_wireless_observation"
    assert observation.wireless_packet_index == 2
    assert observation.wireless_packet_counter == 2


def test_marker_placement_is_chunk_and_request_order_invariant(tmp_path):
    whole_board = _board(tmp_path, seed=501)
    split_board = _board(tmp_path, seed=501)
    for board in (whole_board, split_board):
        board.queue_marker_byte(0x44, scheduled_frame_index=7)
    whole = whole_board.generate_authoritative_batch(start_index=0, frame_count=12)
    late = split_board.generate_authoritative_batch(start_index=6, frame_count=6)
    early = split_board.generate_authoritative_batch(start_index=0, frame_count=6)
    split_markers = early.marker_frames + late.marker_frames
    assert [item.marker_byte for item in whole.marker_frames] == [
        item.marker_byte for item in split_markers
    ]
    assert np.array_equal(whole.values_uv, np.concatenate((early.values_uv, late.values_uv), axis=1))
    assert [item.marker_byte for item in whole.marker_frames].count(0x44) == 1


def test_marker_transport_uses_authoritative_timeline_only(tmp_path):
    board = _board(tmp_path)
    board.queue_marker_byte(0x21, scheduled_frame_index=3)
    wireless = board.generate_wireless_samples(start_cycle=0, num_rows=3)
    assert wireless.authoritative_model_version == board.generate_authoritative_batch(
        start_index=0, frame_count=1
    ).model_version
    assert wireless.marker_observations[0].authoritative_frame_index == 3
    assert not hasattr(board, "generate_marker_timeline")
    assert not hasattr(board, "generate_125hz_markers")


def test_host_observation_can_be_completed_with_sd_decoded_index(tmp_path):
    board = _board(tmp_path)
    board.queue_marker_byte(0x7E, scheduled_frame_index=1)
    authoritative = board.generate_authoritative_batch(start_index=0, frame_count=3)
    path = tmp_path / "roundtrip.TXT"
    write_provisional_sd_file(path, authoritative)
    wireless = board.generate_wireless_samples(start_cycle=0, num_rows=1)
    completed = wireless.with_sd_rows(parse_provisional_sd_file(path))
    assert completed.marker_observations[0].sd_decoded_frame_index == 1
    assert completed.marker_observations[0].dropped is False
    assert completed.marker_observations[0].overwritten is False
    assert completed.marker_observations[0].duplicated is False
    assert completed.marker_observations[0].missing is False


def test_formal_gate_remains_scoped_after_marker_transport():
    assert experiment1_acquisition_gate("aliasing_nyquist_proof", "formal")["allowed"] is False
    for mode in ("technical_pilot", "emulator_validation", "sandbox"):
        result = experiment1_acquisition_gate("aliasing_nyquist_proof", mode)
        assert result["allowed"] is True
        assert result["hardware_interface_status"] == "provisional"


def test_marker_command_requires_marker_mode(tmp_path):
    board = SyntheticOpenBCIBoard(sd_root=tmp_path / "sd")
    with pytest.raises(RuntimeError, match="Marker mode"):
        board.queue_marker_byte(0x5A, scheduled_frame_index=1)
