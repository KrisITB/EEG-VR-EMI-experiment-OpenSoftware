from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

import pytest

from emulators.run_signature_matching import build_host_run_marker_manifest
from emulators.sd_host_alignment import AlignmentStatus, align_normalized_events
from emulators.semantic_event_normalization import SourcePath
from emulators.semantic_marker_codec import FrameType
from emulators.synthetic_alignment import build_synthetic_alignment_case


FIXTURES = Path(__file__).parent / "fixtures"


def _manifest(count: int = 5):
    return build_host_run_marker_manifest(
        "phase4b-synthetic-run",
        protocol_version=2,
        expected_event_ids=range(1, count + 1),
        expected_frame_sequence=(
            FrameType.RUN_START,
            *([FrameType.CONDITION_ONSET] * (count - 2)),
            FrameType.RUN_END,
        ),
    )


@pytest.mark.parametrize(
    ("clock_offset", "latency", "ppm", "jitter"),
    [
        (0.0, 0.0, 0.0, (0.0,) * 5),
        (12.5, 0.0, 0.0, (0.0,) * 5),
        (0.0, 0.035, 0.0, (0.0,) * 5),
        (3.0, 0.020, 150.0, (0.0,) * 5),
        (3.0, 0.020, -150.0, (0.0,) * 5),
        (3.0, 0.020, 0.0, (0.0, 0.001, -0.001, 0.002, -0.002)),
    ],
)
def test_synthetic_clock_offset_latency_drift_and_jitter_are_deterministic(
    clock_offset, latency, ppm, jitter
):
    case = build_synthetic_alignment_case(
        _manifest(),
        sd_sample_indices=(100, 1100, 2100, 3100, 4100),
        true_clock_offset_seconds=clock_offset,
        fixed_delivery_latency_seconds=latency,
        true_board_drift_ppm=ppm,
        delivery_jitter_seconds=jitter,
    )
    result = align_normalized_events(case.production_events, _manifest())
    assert case.truth.true_observed_intercept_seconds == clock_offset + latency
    assert result.observed_intercept_seconds is not None
    if not any(jitter):
        assert result.observed_intercept_seconds == pytest.approx(
            case.truth.true_observed_intercept_seconds
        )
        assert result.host_seconds_per_sd_sample == pytest.approx(
            case.truth.true_host_seconds_per_sd_sample
        )
        assert result.estimated_clock_drift_ppm == pytest.approx(ppm, abs=1e-7)


def test_synthetic_truth_is_separate_from_production_fixture_and_not_required_for_fit():
    production = json.loads(
        (FIXTURES / "phase4b_normalized_event_scenarios.json").read_text(
            encoding="utf-8"
        )
    )
    truth = json.loads(
        (FIXTURES / "phase4b_synthetic_alignment_truth.json").read_text(
            encoding="utf-8"
        )
    )
    assert production["schema"] == "phase4b_normalized_event_scenarios_v1"
    assert truth["truth_schema"] == "phase4b_synthetic_alignment_truth_v1"
    assert "true_clock_offset_seconds" not in json.dumps(production)
    assert truth["scenarios"][0]["true_clock_offset_seconds"] == 4.0


def test_packet_loss_original_then_valid_resend_uses_lowest_common_identifiable_attempt():
    case = build_synthetic_alignment_case(
        _manifest(),
        sd_sample_indices=(100, 1100, 2100, 3100, 4100),
    )
    events = list(case.production_events)
    target = [event for event in events if event.semantic_event_id == 3]
    resend = tuple(
        replace(
            event,
            transmission_attempt=2,
            frame_start_offset=event.frame_start_offset + 200,
            frame_end_offset=event.frame_end_offset + 200,
            sd_sample_index=(
                event.sd_sample_index + 200 if event.sd_sample_index is not None else None
            ),
            wireless_packet_index=(
                event.wireless_packet_index + 200
                if event.wireless_packet_index is not None
                else None
            ),
            wireless_package_counter=(
                (event.wireless_package_counter + 200) % 256
                if event.wireless_package_counter is not None
                else None
            ),
            host_observation_time=(
                event.host_observation_time
                + 200 * case.truth.true_host_seconds_per_sd_sample
                if event.host_observation_time is not None
                else None
            ),
        )
        for event in target
    )
    events.extend(resend)
    events = [
        event
        for event in events
        if not (
            event.semantic_event_id == 3
            and event.source_path is SourcePath.WIRELESS
            and event.transmission_attempt == 1
        )
    ]
    result = align_normalized_events(events, _manifest())
    assert result.alignment_status is AlignmentStatus.QC_EVALUABLE
    assert 3 in result.duplicate_event_ids
    assert 3 not in result.ambiguous_event_ids
    assert result.primary_fit is not None
