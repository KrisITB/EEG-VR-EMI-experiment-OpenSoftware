from __future__ import annotations

import csv
import json
from pathlib import Path

import pytest

from eeg.mains_frequency_provenance import (
    EPOCHS_FILENAME,
    HISTORY_FIELDS,
    SUMMARY_FILENAME,
    MainsFrequencyProvenanceRecorder,
    aggregate_accepted_mains_frequency,
    derived_dir,
    export_mains_frequency_provenance,
    history_path,
    load_history,
    observation_epoch_context,
    summarize_history,
)
from eeg.reports.contracts import ORDINARY_REPORT_POLICY_ID
from eeg.reports.report_model import build_report_model


def _snapshot(
    state: str,
    *,
    sequence: int,
    locked: float | None = None,
    candidate: float | None = 50.02,
    source_kind: str = "hardware",
) -> dict:
    return {
        "schema_version": "coherent_frequency_tracker.v2",
        "tracker_sequence_id": sequence,
        "stream_generation": 3,
        "sample_end_index": 2500 + sequence * 125,
        "sample_rate_hz": 125.0,
        "window_seconds": 20.0,
        "update_hz": 1.0,
        "source_kind": source_kind,
        "source_identity": "board-1" if source_kind == "hardware" else "synthetic-board",
        "signal_source": "dashboard_data_raw_pre_notch_uv",
        "signal_filter": "raw_pre_notch",
        "lock_policy": {"confirmation_updates": 3, "lost_after_poor_updates": 3},
        "estimates": {
            "50": {
                "lifecycle_state": state,
                "candidate_frequency_hz": candidate,
                "locked_frequency_hz": locked,
                "prominence_db": 7.25,
                "search_range_hz": [48.5, 51.5],
            },
            "25": {
                "lifecycle_state": "LOCKED",
                "locked_frequency_hz": 25.4,
            },
        },
    }


def _events() -> list[dict]:
    return [
        {
            "type": "CONDITION_START",
            "lsl_timestamp": 100.0,
            "payload": {"sequence_index": 0, "condition": {"rate_hz": 90}},
        },
        {
            "type": "CONDITION_END",
            "lsl_timestamp": 110.0,
            "payload": {"sequence_index": 0, "condition": {"rate_hz": 90}},
        },
        {"type": "REFRESH_STABILIZATION_START", "lsl_timestamp": 110.0, "payload": {}},
        {"type": "REFRESH_STABILIZATION_END", "lsl_timestamp": 112.0, "payload": {}},
        {
            "type": "CONDITION_START",
            "lsl_timestamp": 112.0,
            "payload": {"sequence_index": 1, "condition": {"rate_hz": 90}},
        },
        {
            "type": "CONDITION_END",
            "lsl_timestamp": 122.0,
            "payload": {"sequence_index": 1, "condition": {"rate_hz": 90}},
        },
    ]


def _intervals() -> list[dict]:
    return [
        {
            "interval_type": "stimulus_epoch",
            "sequence_index": 0,
            "rate_hz": 90,
            "start_lsl_timestamp": 100.0,
            "end_lsl_timestamp": 110.0,
        },
        {
            "interval_type": "refresh_stabilization",
            "start_lsl_timestamp": 110.0,
            "end_lsl_timestamp": 112.0,
        },
        {
            "interval_type": "stimulus_epoch",
            "sequence_index": 1,
            "rate_hz": 90,
            "start_lsl_timestamp": 112.0,
            "end_lsl_timestamp": 122.0,
        },
    ]


def _record(
    attempt: Path,
    observations: list[tuple[float, str, float | None]],
    *,
    source_kind: str = "hardware",
) -> None:
    recorder = MainsFrequencyProvenanceRecorder(
        attempt,
        run_id="run_001",
        attempt_id="attempt_01",
        workflow_identity="aliasing_nyquist_proof:MAIN_EXPERIMENT",
        software_git_commit="a" * 40,
    )
    for sequence, (timestamp, state, locked) in enumerate(observations, 1):
        recorder.record(
            _snapshot(
                state,
                sequence=sequence,
                locked=locked,
                source_kind=source_kind,
            ),
            acquisition_time_s=timestamp,
            epoch_context=observation_epoch_context(_events(), timestamp),
        )
    recorder.close()


def test_history_capture_uses_authoritative_50_hz_state_without_nominal_fallback(tmp_path: Path):
    attempt = tmp_path / "attempt_01"
    (attempt / "raw" / "host_events").mkdir(parents=True)
    (attempt / "derived").mkdir()
    _record(
        attempt,
        [
            (100.5, "ACQUIRING", None),
            (101.5, "LOCKED", 49.9),
            (102.5, "LOCKED", 50.1),
            (110.5, "WEAK", None),
        ],
    )

    rows = load_history(attempt)
    assert [row["tracker_state"] for row in rows] == ["ACQUIRING", "LOCKED", "LOCKED", "WEAK"]
    assert [row["locked_frequency_hz"] for row in rows] == [None, 49.9, 50.1, None]
    assert all(row["candidate_frequency_hz"] == pytest.approx(50.02) for row in rows)
    assert rows[0]["epoch_index"] == 0
    assert rows[-1]["epoch_index"] is None
    assert rows[-1]["epoch_relation"] == "refresh_stabilization"
    assert rows[0]["source_type"] == "real_hardware"
    assert rows[0]["tracker_update_hz"] == 1.0
    with history_path(attempt).open(newline="", encoding="utf-8") as handle:
        assert tuple(csv.DictReader(handle).fieldnames or ()) == HISTORY_FIELDS


def test_epoch_summary_excludes_stabilization_and_preserves_same_rate_identity():
    rows = []
    for index, timestamp in enumerate([100.0, 101.0, 102.0, 103.0, 104.0, 105.0, 106.0, 107.0, 108.0, 109.0]):
        state = "LOCKED" if index < 6 else "ACQUIRING" if index < 8 else "WEAK"
        rows.append({
            "acquisition_time_s": timestamp,
            "tracker_state": state,
            "locked_frequency_hz": 49.9 + index * 0.01 if state == "LOCKED" else None,
        })
    rows.extend([
        {"acquisition_time_s": 110.0, "tracker_state": "LOCKED", "locked_frequency_hz": 51.0},
        {"acquisition_time_s": 111.0, "tracker_state": "LOCKED", "locked_frequency_hz": 51.0},
        {"acquisition_time_s": 112.0, "tracker_state": "WEAK", "locked_frequency_hz": None},
        {"acquisition_time_s": 113.0, "tracker_state": "ACQUIRING", "locked_frequency_hz": None},
    ])

    epochs, run = summarize_history(
        rows, _intervals(), run_id="run_001", attempt_id="attempt_01"
    )
    assert [(row["epoch_index"], row["sequence_position"], row["refresh_hz"]) for row in epochs] == [
        (0, 1, 90),
        (1, 2, 90),
    ]
    assert epochs[0]["tracker_observation_count"] == 10
    assert epochs[0]["locked_observation_count"] == 6
    assert epochs[0]["lock_fraction"] == pytest.approx(0.6)
    assert epochs[0]["mains_min_hz"] == pytest.approx(49.9)
    assert epochs[0]["mains_max_hz"] == pytest.approx(49.95)
    assert epochs[1]["tracker_observation_count"] == 2
    assert epochs[1]["lock_fraction"] == 0
    assert epochs[1]["mains_median_hz"] is None
    assert run["tracker_observation_count"] == 14
    assert run["locked_observation_count"] == 8  # stabilization remains Run context


def test_restart_export_is_identical_and_interrupted_attempt_is_explicit(tmp_path: Path):
    attempt = tmp_path / "attempt_01"
    (attempt / "raw" / "host_events").mkdir(parents=True)
    (attempt / "derived").mkdir()
    _record(attempt, [(100.5, "LOCKED", 49.95), (112.5, "WEAK", None)])

    first = export_mains_frequency_provenance(
        attempt,
        run_id="run_001",
        attempt_id="attempt_01",
        retained_intervals=_intervals(),
        attempt_status="aborted",
        expected_retained_epoch_count=96,
    )
    second = export_mains_frequency_provenance(
        attempt,
        run_id="run_001",
        attempt_id="attempt_01",
        retained_intervals=_intervals(),
        attempt_status="aborted",
        expected_retained_epoch_count=96,
    )
    for value in (first, second):
        value.pop("generated_at")
    assert first == second
    assert first["attempt_complete"] is False
    assert (derived_dir(attempt) / EPOCHS_FILENAME).is_file()
    saved = json.loads((derived_dir(attempt) / SUMMARY_FILENAME).read_text(encoding="utf-8"))
    assert saved["attempt_status"] == "aborted"
    assert saved["interpretation"]["lock_coverage_threshold"] is None
    assert saved["interpretation"]["affects_filtering_or_notch"] is False


def test_dataset_summary_uses_only_explicit_accepted_attempts(tmp_path: Path):
    data_root = tmp_path / "data"
    accepted = data_root / "experiment1" / "main" / "run_001" / "attempt_01"
    failed = data_root / "experiment1" / "main" / "run_001" / "attempt_02"
    for attempt in (accepted, failed):
        (attempt / "raw" / "host_events").mkdir(parents=True)
        (attempt / "derived").mkdir()
    _record(accepted, [(100.5, "LOCKED", 49.9)])
    _record(failed, [(100.5, "LOCKED", 51.2)])
    accepted_summary = export_mains_frequency_provenance(
        accepted,
        run_id="run_001",
        attempt_id="attempt_01",
        retained_intervals=_intervals(),
        attempt_status="stopped",
        expected_retained_epoch_count=2,
    )

    summary = aggregate_accepted_mains_frequency(
        data_root,
        "dataset_20260813_001",
        [{"run_id": "run_001", "attempt_id": "attempt_01"}],
    )
    assert summary["study_summary"]["locked_observation_count"] == 1
    assert summary["study_summary"]["mains_median_hz"] == pytest.approx(49.9)
    assert summary["failed_attempts_in_headline_summary"] is False
    assert summary["runs"][0]["attempt_id"] == "attempt_01"
    plot_data = summary["plot_data"]
    assert plot_data["schema_version"] == "mains_frequency_retained_epoch_plot_data.v1"
    assert plot_data["missing_value_semantics"] == "gap_not_zero_and_no_nominal_fallback"
    assert plot_data["runs"] == [
        {
            "accepted_run_position": 1,
            "run_id": "run_001",
            "attempt_id": "attempt_01",
            "availability": "available",
            "expected_retained_epoch_count": 2,
            "retained_epoch_summary_count": 2,
        }
    ]
    assert [
        item["locked_epoch_median_hz"]
        for item in plot_data["observations"]
    ] == [pytest.approx(49.9), None]
    assert [
        item["locked_epoch_median_hz"]
        for item in plot_data["observations"]
    ] == [
        item["mains_median_hz"]
        for item in accepted_summary["epoch_summaries"]
    ]
    assert all(
        item["locked_epoch_median_hz"] != 51.2
        for item in plot_data["observations"]
    )


def test_render_only_report_model_projects_precomputed_mains_context(tmp_path: Path):
    context = tmp_path / "mains_frequency_context.v1.json"
    context.write_text(
        json.dumps({
            "study_summary": {
                "tracker_observation_count": 10,
                "locked_observation_count": 6,
                "lock_fraction": 0.6,
                "mains_median_hz": 50.01,
                "mains_min_hz": 49.9,
                "mains_max_hz": 50.1,
                "nominal_reference_hz": 50.0,
            },
            "runs": [],
        }),
        encoding="utf-8",
    )
    dataset_path = tmp_path / "experiment_dataset_manifest.json"
    dataset_path.write_text(
        json.dumps(
            {
                "schema_version": "experiment1_experiment_dataset_manifest.v1",
                "dataset_id": "dataset_test",
                "accepted_inputs": [],
            }
        ),
        encoding="utf-8",
    )
    authority = {
        "source_kind": "ordinary",
        "manifest": {"analysis_id": "analysis_20260813_001", "scientific_purpose": "MAIN_EXPERIMENT"},
        "states": {},
        "required_report_markings": [],
        "artifacts": {
            "descriptive/mains_frequency_context.v1.json": {
                "path": context,
                "source_file": "outputs/descriptive/mains_frequency_context.v1.json",
                "source_status": "available_in_saved_source",
            }
        },
        "run_features": [],
        "dataset": {
            "path": dataset_path,
            "manifest_ref": "derived/experiment1/datasets/dataset_test/experiment_dataset_manifest.json",
            "manifest": json.loads(dataset_path.read_text(encoding="utf-8")),
        },
        "publication_visualizations_available": False,
    }
    model = build_report_model(
        "report_20260813_001", authority, ORDINARY_REPORT_POLICY_ID
    )
    # Round-29 item 1(b)/1(c) fix-forward (PR #256): "exploratory-acquisition-
    # context" is no longer an independently rendered section -- its content
    # (narrative, table) is now folded into "spectral-spatial-time-frequency-
    # evidence" ("What the recordings look like") via `merged_ids`.
    section = next(
        row for row in model["sections"]
        if row["section_id"] == "primary-h1-h3-results"
    )
    assert section["availability"] == "available"
    assert any(
        "Mains electricity drifts slightly around 50 Hz" in paragraph
        for subsection in section["subsections"]
        for paragraph in subsection.get("paragraphs", [])
    )
    # The mains table is an Appendix A table (R19), not a main-report table.
    from eeg.reports.results_summary import prepare_report_summary

    summary = prepare_report_summary("report_20260813_001", authority)
    appendix_tables = {table["table_id"]: table for table in summary.get("appendix_only_tables", [])}
    assert ["Median (Hz)", "50.01"] in appendix_tables["mains-summary"]["rows"]
