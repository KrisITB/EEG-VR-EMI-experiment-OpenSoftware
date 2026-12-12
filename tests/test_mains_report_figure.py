from __future__ import annotations

import json
from pathlib import Path

from eeg.reports.contracts import ORDINARY_REPORT_POLICY_ID
from eeg.reports.mains_figure import build_mains_frequency_chart
from eeg.reports.policies import report_policy
from eeg.reports.validation import validate_svg


def _plot_data(*, missing_only: bool = False) -> dict:
    observations = [
        {
            "accepted_run_position": 1,
            "run_id": "run_001",
            "attempt_id": "attempt_01",
            "retained_epoch_position": 1,
            "plot_position": 0.75,
            "refresh_hz": 72,
            "locked_epoch_median_hz": None if missing_only else 49.96,
        },
        {
            "accepted_run_position": 1,
            "run_id": "run_001",
            "attempt_id": "attempt_01",
            "retained_epoch_position": 2,
            "plot_position": 1.25,
            "refresh_hz": 80,
            "locked_epoch_median_hz": None,
        },
        {
            "accepted_run_position": 2,
            "run_id": "run_002",
            "attempt_id": "attempt_01",
            "retained_epoch_position": 1,
            "plot_position": 1.75,
            "refresh_hz": 120,
            "locked_epoch_median_hz": None if missing_only else 50.04,
        },
    ]
    return {
        "schema_version": "mains_frequency_retained_epoch_plot_data.v1",
        "scientific_role": "descriptive_acquisition_context_not_confirmatory_outcome",
        "x_axis": "accepted_run_position_with_retained_epochs_ordered_within_run",
        "y_axis": "locked_epoch_median_mains_frequency_hz",
        "nominal_reference_hz": 50.0,
        "display_domain_hz": [49.8, 50.2],
        "accepted_run_count": 2,
        "runs": [
            {
                "accepted_run_position": position,
                "run_id": f"run_{position:03d}",
                "attempt_id": "attempt_01",
                "availability": "available",
                "expected_retained_epoch_count": 2,
                "retained_epoch_summary_count": 2 if position == 1 else 1,
            }
            for position in (1, 2)
        ],
        "observations": observations,
        "missing_value_semantics": "gap_not_zero_and_no_nominal_fallback",
        "observation_unit": "retained_epoch_tracker_summary_not_independent_experimental_replicate",
    }


def _authority(tmp_path: Path, plot_data: dict | None) -> dict:
    context = tmp_path / "mains_frequency_context.v1.json"
    value = {"schema_version": "mains_frequency_dataset_summary.v1"}
    if plot_data is not None:
        value["plot_data"] = plot_data
    context.write_text(json.dumps(value), encoding="utf-8")
    return {
        "artifacts": {
            "descriptive/mains_frequency_context.v1.json": {
                "path": context,
                "source_file": "derived/experiment1/datasets/dataset_20260813_001/mains_frequency_context.v1.json",
                "source_status": "available_in_saved_source",
            }
        }
    }


def test_mains_figure_is_deterministic_traceable_and_equal_to_saved_plot_data(
    tmp_path: Path,
):
    saved = _plot_data()
    authority = _authority(tmp_path, saved)
    first_chart, first_svg = build_mains_frequency_chart(
        authority, "report_20260813_001"
    )
    second_chart, second_svg = build_mains_frequency_chart(
        authority, "report_20260813_001"
    )

    assert first_chart == second_chart
    assert first_svg == second_svg
    assert first_chart is not None and first_svg is not None
    assert first_chart["data"][0]["saved_source_value"] == saved
    assert first_chart["data"][0]["source_field_or_json_pointer"] == "/plot_data"
    assert first_chart["chart_id"] == "mains_frequency_retained_epochs"
    # pm574 B5: no internal "LOCKED" wording; every Run labelled.
    assert "Epoch median mains frequency (Hz)" in first_svg and "LOCKED" not in first_svg
    assert "Accepted Run (the epochs of each Run in recording order)" in first_svg
    assert "Nominal 50.00 Hz" in first_svg
    assert 'data-mains-frequency-hz="49.96"' in first_svg
    assert 'data-mains-frequency-hz="50.04"' in first_svg
    assert 'data-missing-lock-epoch-count="1"' in first_svg
    validate_svg(first_chart, first_svg, ORDINARY_REPORT_POLICY_ID)

    caption = report_policy(ORDINARY_REPORT_POLICY_ID)["svg_policy"][
        "mains_frequency_context"
    ]["caption"]
    # Report polish item 8 rewrote this caption in plain words; the meaning held:
    # descriptive context only (no hypothesis test uses it) and the points are not
    # independent replicates.
    assert "not a result: no hypothesis test uses it" in caption["scope"]
    assert "not independent repeats of the experiment" in caption["limitation"]


def test_mains_figure_keeps_missing_values_unavailable_and_is_optional(tmp_path: Path):
    chart, svg = build_mains_frequency_chart(
        _authority(tmp_path, _plot_data(missing_only=True)),
        "report_20260813_002",
    )
    assert chart is not None and svg is not None
    assert "Epoch medians unavailable" in svg and "LOCKED" not in svg  # pm574 B5
    assert 'data-available-lock-epoch-count="0"' in svg
    assert 'data-missing-lock-epoch-count="3"' in svg
    assert 'data-mains-frequency-hz="0"' not in svg
    validate_svg(chart, svg, ORDINARY_REPORT_POLICY_ID)

    assert build_mains_frequency_chart(
        _authority(tmp_path, None), "report_20260813_003"
    ) == (None, None)
