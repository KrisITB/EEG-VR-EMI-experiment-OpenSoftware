from __future__ import annotations

from dataclasses import replace

import pytest

from emulators.run_signature_matching import build_host_run_marker_manifest
from emulators.sd_host_alignment import (
    AlignmentStatus,
    AlignmentThresholds,
    RoundingPolicy,
    ThresholdStatus,
    align_normalized_events,
    host_time_to_integer_sd_index,
    host_time_to_sd_index,
    sd_index_to_host_time,
)
from emulators.semantic_event_normalization import (
    ConflictStatus,
    DuplicateStatus,
    NormalizedDecodedEvent,
    SourcePath,
)
from emulators.semantic_marker_codec import (
    FrameType,
    build_condition_payload,
    compact_run_tag,
)


def _manifest(count: int = 4, *, run_id: str = "phase4b-run"):
    frame_types = [FrameType.RUN_START]
    frame_types.extend([FrameType.CONDITION_ONSET] * max(0, count - 2))
    if count > 1:
        frame_types.append(FrameType.RUN_END)
    return build_host_run_marker_manifest(
        run_id,
        protocol_version=2,
        expected_event_ids=range(1, count + 1),
        expected_frame_sequence=frame_types,
    )


def _payload(frame_type: FrameType, run_id: str, event_id: int) -> bytes:
    if frame_type in (FrameType.RUN_START, FrameType.RUN_END):
        return compact_run_tag(run_id, protocol_version=2)
    return build_condition_payload(
        condition_code=event_id,
        sequence_index=event_id - 1,
        permutation_index=event_id - 1,
        position_within_permutation=0,
    )


def _event_pair(
    *,
    run_id: str,
    event_id: int,
    frame_type: FrameType,
    sd_index: int,
    host_time: float,
    attempt: int = 1,
):
    payload = _payload(frame_type, run_id, event_id)
    common = dict(
        protocol_version=2,
        frame_type=frame_type,
        semantic_event_id=event_id,
        logical_payload=payload,
        checksum_valid=True,
        duplicate_status=DuplicateStatus.UNIQUE,
        conflict_status=ConflictStatus.NONE,
        transmission_attempt=attempt,
        frame_start_offset=sd_index,
        frame_end_offset=sd_index + 33,
        anchor_policy="semantic_frame_start_delimiter",
    )
    return (
        NormalizedDecodedEvent(
            **common,
            source_path=SourcePath.SD,
            sd_sample_index=sd_index,
        ),
        NormalizedDecodedEvent(
            **common,
            source_path=SourcePath.WIRELESS,
            wireless_packet_index=sd_index,
            wireless_package_counter=sd_index % 256,
            host_observation_time=host_time,
            host_clock_domain="lsl_local_clock",
        ),
    )


def _events(
    count: int = 4,
    *,
    intercept: float = 10.0,
    slope: float = 0.004,
    jitter: tuple[float, ...] = (),
    run_id: str = "phase4b-run",
):
    frame_types = [FrameType.RUN_START]
    frame_types.extend([FrameType.CONDITION_ONSET] * max(0, count - 2))
    if count > 1:
        frame_types.append(FrameType.RUN_END)
    values = []
    for offset, frame_type in enumerate(frame_types):
        sd_index = 100 + offset * 1000
        error = jitter[offset] if offset < len(jitter) else 0.0
        values.extend(
            _event_pair(
                run_id=run_id,
                event_id=offset + 1,
                frame_type=frame_type,
                sd_index=sd_index,
                host_time=intercept + slope * sd_index + error,
            )
        )
    return tuple(values)


@pytest.mark.parametrize(
    ("count", "status"),
    [
        (1, AlignmentStatus.INVALID),
        (2, AlignmentStatus.FIT_ONLY),
        (3, AlignmentStatus.LIMITED_QC),
        (4, AlignmentStatus.QC_EVALUABLE),
    ],
)
def test_fit_and_residual_qc_eligibility_are_distinct(count, status):
    result = align_normalized_events(_events(count), _manifest(count))
    assert result.alignment_status is status
    assert result.matched_event_count == count
    assert result.distinct_sd_index_count == count
    assert result.primary_fit is (None if count < 2 else result.primary_fit)
    if count < 2:
        assert result.observed_intercept_seconds is None
    else:
        assert result.observed_intercept_seconds == pytest.approx(10.0)
    assert result.threshold_status in {
        ThresholdStatus.NOT_EVALUABLE,
        ThresholdStatus.UNCONFIGURED,
    }
    assert result.fit_available is (count >= 2)
    assert result.residual_qc_eligible is (count >= 4)
    assert result.thresholds_configured is False
    assert result.hardware_interface_confirmed is False


def test_exact_centered_fit_and_bidirectional_conversions():
    result = align_normalized_events(_events(), _manifest())
    assert result.observed_intercept_seconds == pytest.approx(10.0)
    assert result.host_seconds_per_sd_sample == pytest.approx(0.004)
    assert result.effective_sd_samples_per_host_second == pytest.approx(250.0)
    assert result.estimated_clock_drift_ppm == pytest.approx(0.0, abs=1e-9)
    assert result.residuals_seconds == pytest.approx((0.0, 0.0, 0.0, 0.0), abs=1e-12)
    assert sd_index_to_host_time(result, 500.0) == pytest.approx(12.0)
    assert host_time_to_sd_index(result, 12.0) == pytest.approx(500.0)
    assert host_time_to_integer_sd_index(result, 12.002, RoundingPolicy.NEAREST) == 500
    assert host_time_to_integer_sd_index(result, 12.002, RoundingPolicy.FLOOR) == 500
    assert host_time_to_integer_sd_index(result, 12.002, RoundingPolicy.CEILING) == 501


@pytest.mark.parametrize("ppm", [125.0, -125.0])
def test_clock_drift_uses_effective_board_rate_sign_convention(ppm):
    slope = 1.0 / (250.0 * (1.0 + ppm * 1e-6))
    result = align_normalized_events(
        _events(slope=slope),
        _manifest(),
    )
    assert result.estimated_clock_drift_ppm == pytest.approx(ppm, abs=1e-7)


def test_request_order_is_exactly_invariant():
    events = _events(intercept=1_700_000_000.0, slope=0.0040002)
    forward = align_normalized_events(events, _manifest())
    reverse = align_normalized_events(tuple(reversed(events)), _manifest())
    assert reverse == forward


def test_missing_duplicate_conflicting_and_ambiguous_events_are_reported_safely():
    events = list(_events())
    events = [
        event
        for event in events
        if not (
            event.source_path is SourcePath.WIRELESS
            and event.semantic_event_id == 2
        )
    ]
    duplicate_pair = _event_pair(
        run_id="phase4b-run",
        event_id=3,
        frame_type=FrameType.CONDITION_ONSET,
        sd_index=2100,
        host_time=18.4,
        attempt=2,
    )
    events.extend(duplicate_pair)
    ambiguous_sd, ambiguous_wireless = _event_pair(
        run_id="phase4b-run",
        event_id=4,
        frame_type=FrameType.RUN_END,
        sd_index=3100,
        host_time=22.4,
    )
    events = [event for event in events if event.semantic_event_id != 4]
    events.extend((ambiguous_sd, replace(ambiguous_wireless, transmission_attempt=2)))
    result = align_normalized_events(events, _manifest())
    assert result.missing_wireless_event_ids == (2,)
    assert result.duplicate_event_ids == (3,)
    assert result.ambiguous_event_ids == (4,)

    missing_sd_events = tuple(
        event
        for event in _events()
        if not (
            event.source_path is SourcePath.SD and event.semantic_event_id == 2
        )
    )
    missing_sd = align_normalized_events(missing_sd_events, _manifest())
    assert missing_sd.missing_sd_event_ids == (2,)

    conflict = replace(
        next(
            event
            for event in _events()
            if event.source_path is SourcePath.SD and event.semantic_event_id == 2
        ),
        logical_payload=build_condition_payload(
            condition_code=99,
            sequence_index=1,
            permutation_index=1,
            position_within_permutation=0,
        ),
    )
    conflicted = align_normalized_events(_events() + (conflict,), _manifest())
    assert conflicted.conflicting_event_ids == (2,)
    assert 2 not in conflicted.primary_fit.event_ids


def test_mixed_clock_domains_and_semantic_reordering_are_invalid():
    events = list(_events())
    wireless = next(
        index
        for index, event in enumerate(events)
        if event.source_path is SourcePath.WIRELESS and event.semantic_event_id == 2
    )
    events[wireless] = replace(events[wireless], host_clock_domain="host_wall_clock")
    mixed = align_normalized_events(events, _manifest())
    assert mixed.alignment_status is AlignmentStatus.INVALID
    assert any("clock domain" in reason for reason in mixed.failure_reasons)

    reordered = list(_events())
    for index, event in enumerate(reordered):
        if event.source_path is SourcePath.SD and event.semantic_event_id == 2:
            reordered[index] = replace(event, frame_start_offset=2500, sd_sample_index=2500)
        if event.source_path is SourcePath.SD and event.semantic_event_id == 3:
            reordered[index] = replace(event, frame_start_offset=1500, sd_sample_index=1500)
    invalid_order = align_normalized_events(reordered, _manifest())
    assert invalid_order.alignment_status is AlignmentStatus.INVALID
    assert any("order" in reason for reason in invalid_order.failure_reasons)

    absent = tuple(
        replace(event, host_clock_domain=None)
        if event.source_path is SourcePath.WIRELESS
        else event
        for event in _events()
    )
    absent_domain = align_normalized_events(absent, _manifest())
    assert absent_domain.alignment_status is AlignmentStatus.INVALID
    assert absent_domain.host_clock_domain is None

    nonmonotonic = tuple(
        replace(event, host_observation_time=5.0)
        if event.source_path is SourcePath.WIRELESS and event.semantic_event_id == 3
        else event
        for event in _events()
    )
    invalid_host_order = align_normalized_events(nonmonotonic, _manifest())
    assert invalid_host_order.alignment_status is AlignmentStatus.INVALID
    assert any("nonmonotonic" in reason for reason in invalid_host_order.failure_reasons)


def test_outlier_remains_in_primary_fit_and_sensitivity_fit_requires_three_remaining_points():
    manifest = _manifest(6)
    events = _events(6, jitter=(0.0, 0.0, 0.0, 0.080, 0.0, 0.0))
    thresholds = AlignmentThresholds(
        outlier_absolute_residual_seconds=0.030,
        maximum_absolute_residual_seconds=0.100,
    )
    result = align_normalized_events(
        events,
        manifest,
        thresholds=thresholds,
        enable_sensitivity_fit=True,
    )
    assert result.outlier_event_ids
    assert set(result.outlier_event_ids) <= set(result.primary_fit.event_ids)
    assert result.sensitivity_fit is not None
    assert not set(result.outlier_event_ids) & set(result.sensitivity_fit.event_ids)
    assert result.primary_fit.residual_degrees_of_freedom == 4
    assert result.sensitivity_fit.residual_degrees_of_freedom >= 1

    three = align_normalized_events(
        _events(3, jitter=(0.0, 0.080, 0.0)),
        _manifest(3),
        thresholds=AlignmentThresholds(outlier_absolute_residual_seconds=0.010),
        enable_sensitivity_fit=True,
    )
    assert three.outlier_event_ids
    assert three.sensitivity_fit is None


def test_configured_provisional_thresholds_control_pass_fail_without_hiding_fit():
    passing = align_normalized_events(
        _events(jitter=(0.0, 0.001, -0.001, 0.0)),
        _manifest(),
        thresholds=AlignmentThresholds(maximum_absolute_residual_seconds=0.010),
    )
    assert passing.alignment_status is AlignmentStatus.QC_PASS
    assert passing.threshold_status is ThresholdStatus.PROVISIONAL_PASS

    failing = align_normalized_events(
        _events(jitter=(0.0, 0.020, -0.020, 0.0)),
        _manifest(),
        thresholds=AlignmentThresholds(maximum_absolute_residual_seconds=0.001),
    )
    assert failing.alignment_status is AlignmentStatus.QC_FAIL
    assert failing.threshold_status is ThresholdStatus.PROVISIONAL_FAIL
    assert failing.primary_fit is not None
    serialized = failing.to_dict()
    assert serialized["observed_intercept_seconds"] is not None
    assert serialized["alignment_status"] == "qc_fail"
    assert serialized["primary_fit"]["residual_degrees_of_freedom"] == 2


def test_incomplete_run_can_fit_but_remains_explicitly_incomplete():
    events = tuple(event for event in _events() if event.semantic_event_id != 4)
    result = align_normalized_events(events, _manifest())
    assert result.run_complete is False
    assert result.primary_fit is not None
    assert result.missing_sd_event_ids == ()
    assert result.missing_wireless_event_ids == ()


def test_incompatible_protocol_is_invalid_and_numerical_values_are_unavailable():
    events = tuple(replace(event, protocol_version=1) for event in _events())
    result = align_normalized_events(events, _manifest())
    assert result.alignment_status is AlignmentStatus.INVALID
    assert result.primary_fit is None
    assert result.observed_intercept_seconds is None
    assert any("protocol" in reason for reason in result.failure_reasons)


def test_excluded_event_count_ignores_recovered_short_frames_and_duplicate_diagnostics():
    from emulators.semantic_event_normalization import NormalizedDecodeDiagnostic
    from emulators.semantic_marker_codec import DecodeDiagnosticKind

    def _diag(kind, offset):
        return NormalizedDecodeDiagnostic(
            kind=kind, source_path=SourcePath.SD, marker_offset=offset,
            source_position=None, sd_sample_index=None, wireless_packet_index=None, detail="x",
        )

    diagnostics = [
        _diag(DecodeDiagnosticKind.SHORT_FRAME_RECOVERED, 10),  # kept: not excluded
        _diag(DecodeDiagnosticKind.INVALID_CHECKSUM, 50),
        _diag(DecodeDiagnosticKind.DROPPED_MARKER_BYTES, 50),  # same lost bytes: once
        _diag(DecodeDiagnosticKind.DROPPED_MARKER_BYTES, 90),
    ]
    result = align_normalized_events((), _manifest(), normalization_diagnostics=diagnostics)
    assert result.excluded_event_count == 2
    only_recovered = align_normalized_events(
        (), _manifest(), normalization_diagnostics=diagnostics[:1]
    )
    assert only_recovered.excluded_event_count == 0
