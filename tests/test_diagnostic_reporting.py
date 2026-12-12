from __future__ import annotations

import json

import numpy as np
import pytest

from eeg.reports.contracts import ORDINARY_REPORT_POLICY_ID
from eeg.reports.contracts import OrdinaryReportResultRef, ReportError
from eeg.reports.svg import (
    build_epoch_frequency_heatmap_charts,
    build_target_control_coordinate_charts,
)
from eeg.reports.validation import validate_svg
from eeg.testing.reporting import render_diagnostic_test_report
from eeg.testing.service import TestingCampaignService as CampaignService
from eeg.testing.failure_scenarios import FAILURE_SCENARIOS, FAILURE_SCENARIO_TEST_SELECTORS


def test_printable_summary_has_one_canonical_route():
    from main import app

    paths = {getattr(route, "path", "") for route in app.routes}
    assert "/api/diagnostics/testing/workspaces/{workspace_id}/test-report" in paths
    assert "/api/diagnostics/testing/workspaces/{workspace_id}/report" not in paths
    assert "/api/diagnostics/testing/workspaces/{workspace_id}/report/sealed" in paths


def _field(field_id: str, value):
    return {
        "field_id": field_id,
        "saved_source_value": value,
        "display_formatted_value": str(value),
        "source_status": "available_in_saved_source",
        "source_artifact_key": "inputs/component_control_registry.v1.json",
        "source_field_or_json_pointer": "/" + field_id.replace(".", "/"),
        "source_artifact_digest": "sha256:" + "a" * 64,
    }


def test_target_coordinates_render_as_two_traceable_single_marker_maps():
    fields = []
    for index, condition, wireless, sd, control in (
        (0, 72, 53.0, 72.0, 80),
        (1, 80, 45.0, 80.0, 72),
    ):
        prefix = f"components.registry.components.{index}"
        fields.extend([
            _field(f"{prefix}.component_id", f"condition_{condition}_h1"),
            _field(f"{prefix}.active_condition_hz", condition),
            _field(f"{prefix}.harmonic", 1),
            _field(f"{prefix}.physical_frequency_hz", condition),
            _field(f"{prefix}.aliases_hz.wireless", wireless),
            _field(f"{prefix}.aliases_hz.sd", sd),
            _field(f"{prefix}.final_control_conditions_hz.0", control),
        ])
    model = {
        "sections": [{
            "section_id": "signal-processing-statistical-methods",
            "fields": fields,
        }],
        "analysis_reference": {"analysis_id": "analysis_20260815_999"},
        "report_id": "report_20260815_999",
    }
    charts = build_target_control_coordinate_charts(
        model, ORDINARY_REPORT_POLICY_ID
    )
    assert [chart[0]["chart_id"] for chart in charts] == [
        "wireless_target_control_coordinates",
        "sd_target_control_coordinates",
    ]
    for chart, svg in charts:
        assert "Saved target coordinate" not in svg
        assert "Final control coordinate" not in svg
        assert 'data-symbol="control-cross"' not in svg
        assert "Nyquist" in svg
        assert "data-source-field" in svg
        validate_svg(chart, svg, ORDINARY_REPORT_POLICY_ID)


def test_saved_epoch_frequency_artifact_renders_without_report_layer_analysis(tmp_path):
    descriptor_path = tmp_path / "epoch_frequency_heatmap.v1.json"
    array_path = tmp_path / "epoch_frequency_heatmap_db.f64.npy"
    descriptor_path.write_text(json.dumps({
        "schema_version": "experiment1_epoch_frequency_heatmap.v1",
        "stream_order": ["sd", "wireless"],
        "epoch_position_count": 96,
        "frequency_center_count": 66,
    }), encoding="utf-8")
    values = np.linspace(-50.0, 30.0, 2 * 96 * 66, dtype="<f8").reshape(2, 96, 66)
    with array_path.open("wb") as handle:
        np.save(handle, values, allow_pickle=False)
    authority = {"source_kind": "ordinary", "manifest": {"analysis_id": "analysis_20260815_999"}, "artifacts": {
        "visualizations/epoch_frequency_heatmap.v1.json": {
            "path": descriptor_path,
            "byte_sha256": "sha256:" + "b" * 64,
        },
        "visualizations/epoch_frequency_heatmap_db.f64.npy": {
            "path": array_path,
            "byte_sha256": "sha256:" + "c" * 64,
        },
    }}
    charts = build_epoch_frequency_heatmap_charts(
        authority, ORDINARY_REPORT_POLICY_ID
    )
    assert [chart[0]["chart_id"] for chart in charts] == [
        "wireless_epoch_frequency_heatmap",
        "sd_epoch_frequency_heatmap",
    ]
    for chart, svg in charts:
        assert "Within-Run epoch position" in svg
        assert "Frequency (Hz)" in svg
        assert "data-color-bar=\"true\"" in svg
        assert "data-q02-db=" in svg
        assert chart["display_scaling"] == (
            "finite_q02_q98_minimum_6db_pad_5pct_round_outward_1db_per_stream"
        )
        assert chart["display_domain_db"] != [-60, 40]
        frequency_count = (
            63 if chart["display_frequency_domain_hz"] == [0.0, 62.5] else 66
        )
        assert svg.count("<rect") == 96 * frequency_count + 1 + 48
        validate_svg(chart, svg, ORDINARY_REPORT_POLICY_ID)


def test_epoch_frequency_heatmap_fails_closed_on_partial_saved_artifact(tmp_path):
    descriptor_path = tmp_path / "epoch_frequency_heatmap.v1.json"
    descriptor_path.write_text(json.dumps({
        "schema_version": "experiment1_epoch_frequency_heatmap.v1",
        "stream_order": ["sd", "wireless"],
        "epoch_position_count": 96,
        "frequency_center_count": 66,
    }), encoding="utf-8")
    authority = {"source_kind": "ordinary", "artifacts": {
        "visualizations/epoch_frequency_heatmap.v1.json": {
            "path": descriptor_path,
            "byte_sha256": "sha256:" + "b" * 64,
        },
    }}
    with pytest.raises(ReportError, match="must be saved together"):
        build_epoch_frequency_heatmap_charts(
            authority, ORDINARY_REPORT_POLICY_ID
        )


def test_full_campaign_diagnostic_report_is_top_level_and_run_specific():
    runs = [
        {
            "run_slot": slot,
            "run_id": f"synthetic-run-{slot:02d}",
            "reversal_pair_id": f"pair-{(slot + 1) // 2:02d}",
            "epoch_count": 96,
            "condition_sequence": [72, 80, 90, 120] * 24,
            "finalization": {"verification_status": "sealed_bundle_verified"},
            "run_extraction": {"outcome": "created_new"},
        }
        for slot in range(1, 25)
    ]
    state = {
        "workspace_id": "synthetic-report-test",
        "workflow_profile": "synthetic_full_campaign.v1",
        "status": "complete",
        "clock_mode": "100x",
        "created_at": "2026-08-03T00:00:00Z",
        "started_at": "2026-08-03T00:00:01Z",
        "completed_at": "2026-08-03T00:45:00Z",
        "updated_at": "2026-08-03T00:45:00Z",
        "completed_run_results": runs,
        "stage_timings_s": {"scientific_analysis": 12.5},
        "result": {
            "expectation_status": "pass",
            "analysis": {"analysis_id": "sha256:analysis"},
            "report": {"report_id": "sha256:report"},
            "reuse_verification": {"analysis": "reused_verified"},
        },
    }
    saved = {
        "result_id": state["workspace_id"],
        "status": "Passed",
        "result_summary": "All 24 synthetic Runs completed.",
        "what_passed": ["24 Runs preserved", "2,304 epochs retained"],
        "what_failed": [],
        "does_not_prove": ["real equipment", "empirical EEG effects"],
        "execution_summary": {
            "started_at": state["started_at"],
            "completed_at": state["completed_at"],
            "elapsed_wall_time_s": 2699,
            "clock_mode": "100x",
        },
    }
    html = render_diagnostic_test_report(
        state["workflow_profile"], state, saved,
        workflow_report_url="/report/sealed",
        scientific_report_url="/scientific-report/sealed",
    )
    assert "Synthetic data — software validation only" in html
    assert "This output tests mathematical and software recovery." in html
    assert "Test Procedure" in html
    assert "Run-by-Run Evidence" in html
    assert "synthetic-run-01" in html and "synthetic-run-24" in html
    assert "2,304 epochs retained" in html
    assert "/report/sealed" in html
    assert "/scientific-report/sealed" in html
    assert "Reuse verified — analysis: reused_verified" in html
    assert "Reuse result unavailable" not in html
    assert "Printable diagnostic summary" in html
    assert "Separate synthetic scientific-format report" in html
    assert "Open the separate sealed synthetic scientific-format report" in html
    assert "Production eligibility" in html
    assert "Main Experiment slot effect" in html
    assert "Next recommended action" in html
    assert "<iframe" not in html


def test_single_run_report_accepts_formal_slot_identity():
    state = {
        "workspace_id": "historical-single-run",
        "workflow_profile": "synthetic_single_run.v1",
        "status": "complete",
        "updated_at": "2026-08-03T00:25:36Z",
        "result": {
            "run_id": "synthetic-run-01",
            "run_slot": "experiment1.v1-run-01",
            "run_number": 1,
            "epoch_count": 96,
            "condition_sequence": [72, 80, 90, 120] * 24,
            "report": {"report_id": "sha256:one-run-report"},
        },
    }
    saved = {
        "status": "Passed",
        "result_summary": "The simulated Run completed.",
        "what_passed": ["96 epochs retained"],
    }

    html = render_diagnostic_test_report(
        state["workflow_profile"], state, saved,
        workflow_report_url="/report/sealed",
    )

    assert "synthetic-run-01" in html
    assert "<td>1</td>" in html
    assert "Reuse not requested — the one-Run workflow does not request protected-result reuse." in html
    assert "Open the separate sealed synthetic scientific-format report" in html
    assert "confirm protected-result reuse" not in html


def test_report_explains_when_diagnostic_summary_is_the_only_report():
    state = {
        "workspace_id": "single-without-report",
        "workflow_profile": "synthetic_single_run.v1",
        "status": "failed",
        "updated_at": "2026-08-03T00:25:36Z",
        "result": {"production_eligible": False, "formal_slot_effect": "none"},
    }
    saved = {
        "status": "Failed",
        "result_summary": "The simulated Run stopped before report production.",
        "what_failed": ["Report publication was not reached."],
    }

    html = render_diagnostic_test_report(state["workflow_profile"], state, saved)

    assert "Printable diagnostic summary" in html
    assert "The printable diagnostic summary is the only available report" in html
    assert "Open the separate sealed synthetic scientific-format report" not in html
    assert "Reuse not requested" in html


def test_fault_report_lists_each_detector_and_fixed_regression():
    state = {
        "workspace_id": "fault-report-test",
        "workflow_profile": "synthetic_failure_scenarios.v1",
        "status": "failed",
        "updated_at": "2026-08-03T00:00:00Z",
        "result": {"failure_scenario_results": [{
            "scenario_id": "missing_run_start",
            "title": "Missing Run-start marker",
            "status": "fail",
            "detector_contract": "run_signature_boundary_contract.v1",
            "test_selector": "tests/test_phase7a2_selection.py::test_missing_boundaries",
            "failure_summary": "Expected detector response was not observed.",
        }]},
    }
    saved = {
        "status": "Failed", "result_summary": "One check failed.",
        "what_passed": [], "what_failed": ["Missing Run-start marker"],
        "does_not_prove": ["real hardware"], "execution_summary": {},
    }
    html = render_diagnostic_test_report(
        state["workflow_profile"], state, saved
    )
    assert "Injected Fault Results" in html
    assert "run_signature_boundary_contract.v1" in html
    assert "test_missing_boundaries" in html
    assert "Expected detector response was not observed" in html


def test_complete_fault_report_projects_all_current_prepared_scenarios():
    results = [{
        "scenario_id": scenario.scenario_id,
        "title": scenario.title,
        "status": "pass",
        "detector_contract": scenario.detector_contract,
        "test_selector": FAILURE_SCENARIO_TEST_SELECTORS[scenario.scenario_id],
    } for scenario in FAILURE_SCENARIOS]
    state = {
        "workspace_id": "all-current-faults",
        "workflow_profile": "synthetic_failure_scenarios.v1",
        "status": "complete",
        "updated_at": "2026-08-03T00:00:00Z",
        "result": {"failure_scenario_results": results},
    }
    saved = {
        "status": "Passed",
        "result_summary": "All prepared detector regressions passed.",
        "what_passed": ["25 of 25 prepared scenarios passed."],
    }

    html = render_diagnostic_test_report(state["workflow_profile"], state, saved)

    assert len(results) == 25
    assert all(scenario.title in html for scenario in FAILURE_SCENARIOS)
    assert "25 of 25 prepared scenarios passed" in html


def test_report_stamps_session_purpose_on_cover_and_repeated_page_header():
    """Round-13 item 2 (PM brief, issue #2, comment 5655452912): the campaign
    report's cover page and repeated per-page header stamp the session's
    ``purpose`` (read from the workflow profile the campaign manifest
    resolves to) as plain descriptive text. This is deliberately NOT a
    ``resolve_markings`` directive -- ``policies.py``, ``markings.py`` and
    ``report_model.py`` are untouched; the marking-axis integration
    (making REHEARSAL a resolve_markings directive) is a post-freeze
    follow-up, not done here.
    """
    state = {
        "workspace_id": "purpose-stamp-test",
        "workflow_profile": "synthetic_full_campaign.v1",
        "status": "complete",
        "updated_at": "2026-08-03T00:00:00Z",
        "result": {},
    }
    saved = {
        "status": "Passed",
        "result_summary": "All 24 synthetic Runs completed.",
    }

    html = render_diagnostic_test_report(state["workflow_profile"], state, saved)

    # Repeated per-page header: a fixed-position banner (CSS already
    # carried a dormant `.synthetic-header{position:fixed}` rule with no
    # matching element -- this is what wires it up) that repeats on every
    # printed page and carries the stamped purpose text.
    assert '<div class="synthetic-header">' in html
    header_start = html.index('<div class="synthetic-header">')
    header_end = html.index('</div>', header_start)
    header_html = html[header_start:header_end]
    assert "PIPELINE_TEST" in header_html

    # Cover page: the same purpose value appears as a labelled fact inside
    # the cover section, not folded only into the existing "Purpose/evidence
    # class" line buried in the collapsed Technical details block.
    cover_start = html.index('<section class="cover">')
    cover_end = html.index('</section>', cover_start)
    cover_html = html[cover_start:cover_end]
    assert "Session purpose" in cover_html
    assert "PIPELINE_TEST" in cover_html


def test_scientific_format_report_is_explicitly_generated_from_complete_campaign(
    tmp_path, monkeypatch,
):
    state = {
        "workspace_id": "synthetic-full",
        "workflow_profile": "synthetic_full_campaign.v1",
        "status": "complete",
        "updated_at": "2026-08-03T00:00:00Z",
        "result": {"analysis": {"analysis_id": "analysis_20260803_001"}},
    }

    class Workspaces:
        def __init__(self):
            self.saved = None

        def path(self, workspace_id):
            path = tmp_path / workspace_id
            path.mkdir(exist_ok=True)
            return path

        def save(self, workspace_id, value):
            self.saved = value

    service = object.__new__(CampaignService)
    service.workspaces = Workspaces()
    service.status = lambda workspace_id: dict(state)
    generated = OrdinaryReportResultRef(
        "report_20260803_001",
        "analysis_20260803_001",
        str(tmp_path / "report"),
        "complete",
        ("html", "markdown", "tex"),
        (),
        (),
        (),
        "created",
    )
    monkeypatch.setattr("eeg.testing.service.generate_ordinary_report", lambda *args, **kwargs: generated)
    monkeypatch.setattr("eeg.testing.service.get_ordinary_report", lambda *args, **kwargs: {
        "markings": [{"full_text": "PIPELINE TEST MODE — NON-SCIENTIFIC DATA"}],
    })

    response = service.generate_scientific_review_report("synthetic-full")

    assert response["report_url"].endswith("/scientific-report/sealed")
    assert response["synthetic_data"] is True
    saved_ref = service.workspaces.saved["result"]["synthetic_scientific_review_report"]
    assert saved_ref["report_id"] == "report_20260803_001"
    assert saved_ref["presentation_role"] == "real_experiment_format_review_only"
