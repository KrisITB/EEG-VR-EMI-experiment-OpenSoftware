from __future__ import annotations

from dataclasses import replace

from emulators.semantic_event_normalization import (
    MarkerByteObservation,
    SourcePath,
    normalize_marker_observation_chunks,
    normalize_marker_observations,
)
from emulators.semantic_marker_codec import (
    DecodeDiagnosticKind,
    FrameType,
    SemanticMarkerFrame,
    build_condition_payload,
    encode_frame,
)


def _frame(event_id: int = 7) -> SemanticMarkerFrame:
    return SemanticMarkerFrame(
        frame_type=FrameType.CONDITION_ONSET,
        protocol_version=2,
        semantic_event_id=event_id,
        payload=build_condition_payload(
            condition_code=3,
            sequence_index=4,
            permutation_index=5,
            position_within_permutation=0,
        ),
    )


def _wireless_observations(frame: SemanticMarkerFrame, *, start: int = 40):
    encoded = encode_frame(frame).marker_bytes
    return tuple(
        MarkerByteObservation(
            marker_byte=value,
            source_path=SourcePath.WIRELESS,
            source_position=start + offset,
            wireless_packet_index=start + offset,
            wireless_package_counter=(start + offset) % 256,
            host_observation_time=1_700_000_000.0 + (start + offset) * 0.02,
            host_clock_domain="host_wall_clock",
            transmission_attempt=1,
        )
        for offset, value in enumerate(encoded)
    )


def test_normalized_event_uses_start_delimiter_anchor_and_retains_completion_diagnostics():
    frame = _frame()
    observations = _wireless_observations(frame)
    result = normalize_marker_observations(observations)

    assert result.diagnostics == ()
    assert len(result.events) == 1
    event = result.events[0]
    assert event.semantic_event_id == frame.semantic_event_id
    assert event.logical_payload == frame.payload
    assert event.wireless_packet_index == observations[0].wireless_packet_index
    assert event.host_observation_time == observations[0].host_observation_time
    assert event.frame_start_offset == observations[0].source_position
    assert event.frame_end_offset == observations[-1].source_position
    assert event.frame_completion_time == observations[-1].host_observation_time
    assert event.encoded_duration_seconds == (
        observations[-1].host_observation_time - observations[0].host_observation_time
    )
    assert event.anchor_policy == "semantic_frame_start_delimiter"


def test_sd_normalization_anchors_to_start_delimiter_sample_row():
    frame = _frame()
    encoded = encode_frame(frame).marker_bytes
    observations = tuple(
        MarkerByteObservation(
            marker_byte=value,
            source_path=SourcePath.SD,
            source_position=500 + offset * 5,
            sd_sample_index=500 + offset * 5,
            transmission_attempt=1,
        )
        for offset, value in enumerate(encoded)
    )
    event = normalize_marker_observations(observations).events[0]
    assert event.sd_sample_index == 500
    assert event.host_observation_time is None
    assert event.frame_end_offset == observations[-1].source_position


def test_corrupt_frame_is_diagnostic_and_not_a_normalized_valid_event():
    observations = list(_wireless_observations(_frame()))
    observations[-6] = replace(
        observations[-6], marker_byte=observations[-5].marker_byte
    )
    result = normalize_marker_observations(observations)
    assert result.events == ()
    assert any(
        diagnostic.kind is DecodeDiagnosticKind.INVALID_CHECKSUM
        for diagnostic in result.diagnostics
    )


def test_corrupt_original_followed_by_valid_resend_anchors_the_identified_resend():
    frame = _frame()
    original = list(_wireless_observations(frame, start=40))
    original[-6] = replace(original[-6], marker_byte=original[-5].marker_byte)
    resend = tuple(
        replace(
            observation,
            source_position=400 + offset,
            wireless_packet_index=400 + offset,
            wireless_package_counter=(400 + offset) % 256,
            host_observation_time=200.0 + offset * 0.02,
            transmission_attempt=2,
        )
        for offset, observation in enumerate(_wireless_observations(frame, start=400))
    )
    result = normalize_marker_observations(tuple(original) + resend)
    assert result.events[0].transmission_attempt == 2
    assert result.events[0].wireless_packet_index == 400
    assert any(
        diagnostic.kind is DecodeDiagnosticKind.INVALID_CHECKSUM
        for diagnostic in result.diagnostics
    )


def test_chunking_and_request_container_boundaries_do_not_change_normalization():
    observations = _wireless_observations(_frame())
    expected = normalize_marker_observations(observations)
    for split in range(len(observations) + 1):
        actual = normalize_marker_observation_chunks(
            (observations[:split], observations[split:])
        )
        assert actual == expected


def test_normalization_rejects_mixed_source_paths():
    observations = list(_wireless_observations(_frame()))
    observations[-1] = replace(
        observations[-1],
        source_path=SourcePath.SD,
        sd_sample_index=observations[-1].source_position,
        wireless_packet_index=None,
        wireless_package_counter=None,
        host_observation_time=None,
        host_clock_domain=None,
    )
    try:
        normalize_marker_observations(observations)
    except ValueError as exc:
        assert "one source path" in str(exc)
    else:
        raise AssertionError("mixed source paths must be rejected")
