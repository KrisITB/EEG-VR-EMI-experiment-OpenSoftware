from __future__ import annotations

from dataclasses import asdict
from pathlib import Path

import pytest

from emulators.marker_transport import (
    MARKER_TRANSPORT_MODEL_VERSION,
    MarkerLatchTimeline,
    ProvisionalMarkerTransportInterface,
    load_marker_transport_capture,
)


FIXTURE = Path(__file__).parent / "fixtures" / "phase3a_marker_transport_golden.json"


def test_provisional_descriptor_centralizes_only_phase3a_assumptions():
    descriptor = ProvisionalMarkerTransportInterface()
    metadata = descriptor.to_metadata()
    assert descriptor.model_version == MARKER_TRANSPORT_MODEL_VERSION
    assert descriptor.hardware_interface_status == "provisional"
    assert descriptor.formal_acquisition_allowed is False
    assert descriptor.marker_mode_command == "/4"
    assert descriptor.marker_byte_index == 0
    assert descriptor.raw_aux_byte_count == 6
    assert descriptor.accelerometer_semantics_in_marker_mode == "disabled"
    assert descriptor.latch_consumption_timing == "next_authoritative_frame"
    assert metadata["authoritative_to_sd"] == "one_frame_to_one_row"
    assert metadata["authoritative_to_wireless"] == "production_frame_exposes_aux"
    assert not any(key in metadata for key in ("crc", "run_id", "semantic_frame"))


def test_marker_mode_disables_accelerometer_aux_semantics():
    timeline = MarkerLatchTimeline()
    state = timeline.enter_marker_mode()
    assert state.marker_mode_enabled is True
    assert state.accelerometer_aux_enabled is False
    assert state.aux_semantics == (
        "marker_byte",
        "reserved_zero",
        "reserved_zero",
        "reserved_zero",
        "reserved_zero",
        "reserved_zero",
    )


def test_queued_marker_is_consumed_once_and_latch_resets():
    timeline = MarkerLatchTimeline()
    timeline.enter_marker_mode()
    command = timeline.queue_marker(0x5A, scheduled_frame_index=4)
    frames = timeline.frames_for_range(start_index=3, frame_count=3)
    assert [frame.marker_byte for frame in frames] == [0, 0x5A, 0]
    marker = frames[1]
    assert marker.command_ordinal == command.command_ordinal == 1
    assert marker.scheduled_frame_index == 4
    assert marker.consumed_frame_index == 4
    assert timeline.pending_marker_byte == 0
    assert timeline.frames_for_range(start_index=4, frame_count=1)[0] == marker


def test_second_command_before_consumption_overwrites_with_explicit_diagnostic():
    timeline = MarkerLatchTimeline()
    timeline.enter_marker_mode()
    first = timeline.queue_marker(0x11, scheduled_frame_index=10)
    second = timeline.queue_marker(0x22, scheduled_frame_index=10)
    assert first.command_ordinal == 1
    assert second.command_ordinal == 2
    assert second.overwrote_command_ordinal == 1
    assert second.unsafe_spacing is True
    assert timeline.frames_for_range(start_index=10, frame_count=1)[0].marker_byte == 0x22
    diagnostic = timeline.overwrite_diagnostics[0]
    assert diagnostic.overwritten_command_ordinal == 1
    assert diagnostic.replacement_command_ordinal == 2
    assert diagnostic.status == "overwritten_before_consumption"


def test_authoritative_marker_metadata_contains_no_rich_semantic_text():
    timeline = MarkerLatchTimeline()
    timeline.enter_marker_mode()
    timeline.queue_marker(0x5A, scheduled_frame_index=2)
    marker = timeline.frames_for_range(start_index=2, frame_count=1)[0]
    assert asdict(marker) == {
        "marker_byte": 90,
        "command_ordinal": 1,
        "scheduled_frame_index": 2,
        "consumed_frame_index": 2,
        "marker_mode_enabled": True,
    }
    assert "json" not in repr(marker).lower()


def test_marker_capture_fixture_loader_preserves_raw_bytes_and_synthetic_payload():
    capture = load_marker_transport_capture(FIXTURE)
    assert capture.source_path == FIXTURE
    assert capture.raw_bytes
    assert capture.synthetic_payload["marker_byte"] == 90
    assert capture.synthetic_payload["hardware_interface_status"] == "provisional"


@pytest.mark.parametrize("marker_byte", [-1, 0, 256, 1.5, "5A"])
def test_marker_bytes_reject_reserved_or_out_of_range_values(marker_byte):
    timeline = MarkerLatchTimeline()
    timeline.enter_marker_mode()
    with pytest.raises((TypeError, ValueError)):
        timeline.queue_marker(marker_byte, scheduled_frame_index=0)
