from __future__ import annotations

import copy
import json
import hashlib
import re
import shutil
from datetime import datetime, timezone
from html import escape as html_escape
from html import unescape
from pathlib import Path

import numpy as np
import pytest
from reportlab.pdfgen import canvas
from reportlab.lib.pagesizes import A4

from eeg.analysis.scientific_service import EXPLORATORY_TIER
from eeg.reports import (
    OrdinaryReportConfig,
    ReportError,
    generate_ordinary_report,
    get_ordinary_report,
    list_ordinary_analyses,
    list_ordinary_reports,
    resolve_report_artifact,
    verify_ordinary_report,
)


def test_discovery_exposes_invalid_analysis_as_nonselectable(tmp_path: Path):
    analysis = (
        tmp_path / "data" / "analyses" / "experiment1"
        / "analysis_20260808_001"
    )
    analysis.mkdir(parents=True)
    (analysis / "analysis_manifest.json").write_text("{not-json", encoding="utf-8")

    rows = list_ordinary_analyses(tmp_path / "data")

    assert rows == [{
        "path": str(analysis),
        "analysis_id": "analysis_20260808_001",
        "valid": False,
        "verified": False,
        "selectable": False,
        "status": "invalid",
        "reason_code": "analysis_reference_missing",
        "message": "Named ordinary analysis manifest is unreadable",
    }]


def test_discovery_exposes_invalid_report_bound_to_requested_analysis(tmp_path: Path):
    report = (
        tmp_path / "data" / "reports" / "experiment1"
        / "report_20260808_001"
    )
    report.mkdir(parents=True)
    (report / "report_manifest.json").write_text(
        json.dumps({
            "schema_version": "experiment1_report_manifest.v1",
            "report_id": "report_20260808_001",
            "analysis": {"analysis_id": "analysis_20260808_001"},
            "execution_status": "complete",
        }),
        encoding="utf-8",
    )

    rows = list_ordinary_reports(tmp_path / "data", "analysis_20260808_001")

    assert len(rows) == 1
    assert rows[0]["report_id"] == "report_20260808_001"
    assert rows[0]["analysis_id"] == "analysis_20260808_001"
    assert rows[0]["valid"] is False
    assert rows[0]["verified"] is False
    assert rows[0]["selectable"] is False
    assert rows[0]["status"] == "invalid"
    assert rows[0]["reason_code"] == "report_publication_failure"


@pytest.fixture(autouse=True)
def _unit_report_pdf_compiler(monkeypatch: pytest.MonkeyPatch):
    """Keep report projection tests independent of the machine TeX install."""

    def compile_pdf(root: Path, *_: object, **__: object) -> dict:
        path = Path(root) / "report.pdf"
        document = canvas.Canvas(str(path), pagesize=A4)
        document.drawString(72, 720, "unit-test TeX presentation derivative")
        document.save()
        payload = path.read_bytes()
        return {
            "compiler_path": "test-node",
            "compiler_capability": "playwright_chromium_print_to_pdf",
            "compiler_identity": "Chromium test via Playwright test",
            "compiler_version": "test",
            "distribution": "Playwright Chromium",
            "distribution_version": "test",
            "passes": 1,
            "timeout_seconds_per_pass": 120,
            "shell_escape_used": False,
            "network_package_install_used": False,
            "page_count": 1,
            "page_dimensions_points": [[595.28, 841.89]],
            "text_page_count": 1,
            "blank_page_count": 0,
            "pdf_sha256": hashlib.sha256(payload).hexdigest(),
            "pdf_bytes": len(payload),
            "export_policy_id": "experiment1_html_chromium_pdf_export.v1",
            "html_layout_diagnostics": {"scrollWidth": 1240, "clientWidth": 1240},
        }

    monkeypatch.setattr("eeg.reports.ordinary.export_html_report", compile_pdf)
    monkeypatch.setattr(
        "eeg.reports.ordinary.validate_pdf_semantic_parity",
        lambda *_args, **_kwargs: None,
    )


UNIT_TEST_FREEZE_DIGEST = "sha256:" + "f" * 64


def unit_test_bound_slots() -> dict:
    """Six FROZEN slots shaped as eeg.extraction.report_authority binds them."""

    from eeg.contracts.report_authority import REPORT_AUTHORITY_SLOT_IDS

    return {
        slot: {
            "state": "FROZEN",
            "binding": f"unit-test binding for {slot}; freeze {UNIT_TEST_FREEZE_DIGEST}",
            "freeze_record_digest": UNIT_TEST_FREEZE_DIGEST,
        }
        for slot in REPORT_AUTHORITY_SLOT_IDS
    }


def _write_json(path: Path, value: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value), encoding="utf-8")


def seed_ordinary_analysis(
    tmp_path: Path,
    *,
    analysis_id: str = "analysis_20260808_001",
    purpose: str = "MAIN_EXPERIMENT",
    marking: str | None = None,
    freeze_on_file: bool = True,
) -> Path:
    """A complete ordinary analysis over a 24-Run dataset.

    For Main, ``freeze_on_file`` (the default) puts a REAL freeze record in the study
    state and a matching run manifest per Run, and saves the six slots the binder
    builds from them, so the report's on-file re-check
    (``eeg.reports.finality``) passes honestly. ``freeze_on_file=False`` keeps the
    older hand-shaped slots with no freeze on file (the browser seed's shape); a
    Main report over it is not final."""

    data = tmp_path / "data"
    campaign_context = (
        "ordinary-report-fixture" if purpose == "PIPELINE_TEST" else None
    )
    accepted = [
        {
            "formal_run_number": number,
            "run_id": f"run_{number:03d}",
            "attempt_id": "attempt_01",
        }
        for number in range(1, 25)
    ]
    dataset_id = "dataset_20260808_001"
    dataset_manifest = {
        "schema_version": "experiment1_experiment_dataset_manifest.v1",
        "dataset_id": dataset_id,
        "purpose": purpose,
        "accepted_inputs": accepted,
        "completeness_status": "complete_24_run_set",
        "run_count": 24,
    }
    if campaign_context is not None:
        dataset_manifest["campaign_context"] = campaign_context
    if purpose == "MAIN_EXPERIMENT":
        # The six slots as the Main dataset binder saves them (each citing the
        # dataset's freeze-record digest); the analysis below copies them unchanged.
        if freeze_on_file:
            from tests.freeze_record_helpers import seed_main_report_authority

            # Adds each accepted entry's run_manifest_ref in place (the dataset
            # and the analysis below share the same list, as the real ones agree).
            bound = seed_main_report_authority(data, accepted)
        else:
            bound = {
                "report_authority_freeze_record_digest": UNIT_TEST_FREEZE_DIGEST,
                "report_authority_slots": unit_test_bound_slots(),
            }
        dataset_manifest.update(copy.deepcopy(bound))
    _write_json(
        data
        / "derived"
        / "experiment1"
        / "datasets"
        / dataset_id
        / "experiment_dataset_manifest.json",
        dataset_manifest,
    )
    ordered = []
    for number in range(1, 25):
        run_id = f"run_{number:03d}"
        attempt_id = "attempt_01"
        config_id = "experiment1_primary_features_v1"
        feature_id = f"{run_id}_{attempt_id}_{config_id}"
        purpose_parts = (
            ("pipeline_test", campaign_context)
            if campaign_context is not None
            else ("main",)
        )
        feature = data / "experiment1"
        for part in (
            *purpose_parts,
            run_id,
            attempt_id,
            "derived",
            "run_features",
            config_id,
        ):
            feature = feature / str(part)
        _write_json(
            feature / "run_features_manifest.json",
            {
                "schema_version": "experiment1_continuous_run_features_manifest.v2",
                "run_feature_id": feature_id,
                "run_id": run_id,
                "attempt_id": attempt_id,
                "scientific_purpose": purpose,
                "feature_configuration": {"id": config_id, "version": "1"},
                "required_report_markings": [marking] if marking else [],
            },
        )
        _write_json(feature / "run_feature_policy_snapshot.v2.json", {"processing": {}})
        for name, value in (
            ("feature_issues.v1.jsonl", ""),
            ("timing_evidence.v1.jsonl", ""),
            ("processing_evidence.v1.jsonl", "{}\n{}\n{}\n{}\n{}\n"),
            ("run_cells.v1.jsonl", ""),
        ):
            (feature / name).write_text(value, encoding="utf-8")
        ordered_row = {
            "run_id": run_id,
            "attempt_id": attempt_id,
            "feature_config_id": config_id,
            "run_feature_id": feature_id,
            "run_feature_schema": "experiment1_continuous_run_features_manifest.v2",
        }
        if campaign_context is not None:
            ordered_row["feature_manifest_ref"] = (
                feature / "run_features_manifest.json"
            ).relative_to(data).as_posix()
        ordered.append(ordered_row)

    analysis = data / "analyses" / "experiment1" / analysis_id
    _write_json(
        analysis / "outputs" / "inputs" / "ordered_run_features.v1.json",
        ordered,
    )
    _write_json(
        analysis / "outputs" / "inputs" / "component_control_registry.v1.json",
        {
            "components": [
                {
                    "component_id": "condition_72_h1",
                    "active_condition_hz": 72,
                    "harmonic": 1,
                    "physical_frequency_hz": 72,
                    "aliases_hz": {"wireless": 53, "sd": 72},
                    "final_control_conditions_hz": [80, 90],
                }
            ]
        },
    )
    _write_json(
        analysis / "outputs" / "components" / "condition_72_h1" / "primary_run_level.v1.json",
        {
            "status": "complete",
            "pathways": {
                "sd": {"mean_difference_db": 1.25, "confidence_interval_95_db": [0.5, 2.0], "standard_error_db": 0.3, "t_statistic": 4.0, "p_value": 0.001, "direction": "positive"},
                "wireless": {"mean_difference_db": 1.0, "confidence_interval_95_db": [0.25, 1.75], "standard_error_db": 0.3, "t_statistic": 3.3, "p_value": 0.002, "direction": "positive"},
            },
            "joint": {"status": "complete", "p_value": 0.002},
        },
    )
    _write_json(
        analysis / "outputs" / "components" / "condition_72_h1" / "wilcoxon_hl_robustness.v2.json",
        {
            "sd": {"hodges_lehmann_pseudomedian_db": 1.1, "confidence_interval_db": [0.4, 1.8], "statistic": 280, "p_value": 0.01, "n": 24, "zero_count": 0},
            "wireless": {"hodges_lehmann_pseudomedian_db": 0.8, "confidence_interval_db": [0.2, 1.4], "statistic": 270, "p_value": 0.02, "n": 24, "zero_count": 0},
        },
    )
    _write_json(
        analysis / "outputs" / "multiplicity" / "planned_families.v2.json",
        {"primary": {"h1": {"adjusted_p_values": {"condition_72_h1": 0.002}, "decisions": {"condition_72_h1": "reject_h0"}}}},
    )
    descriptor = {
        "schema_version": "experiment1_epoch_frequency_heatmap.v1",
        "stream_order": ["sd", "wireless"],
        "epoch_position_count": 96,
        "frequency_center_count": 66,
    }
    _write_json(analysis / "figure_data" / "epoch_frequency_heatmap.v1.json", descriptor)
    heatmap = analysis / "figure_data" / "epoch_frequency_heatmap_db.f64.npy"
    heatmap.parent.mkdir(parents=True, exist_ok=True)
    np.save(heatmap, np.zeros((2, 96, 66), dtype="<f8"), allow_pickle=False)
    states = {
        "analysis_execution_status": "complete",
        "scientific_purpose": purpose,
        "dataset_scope": "complete_24_run_set",
        "run_count": 24,
        "report_layer_calculations_allowed": False,
        "result_dependent_fallback_allowed": False,
        "result_state_policy_id": "experiment1_run_level_result_states.v2",
        "primary_inference": "run_level_parametric",
        "lmm_role": EXPLORATORY_TIER,
    }
    manifest = {
        "schema_version": "experiment1_run_level_analysis_manifest.v2",
        "analysis_id": analysis_id,
        "created_at": "2026-08-08T00:00:00+00:00",
        "purpose": purpose,
        "experiment_dataset": {
            "dataset_id": dataset_id,
            "manifest_ref": f"derived/experiment1/datasets/{dataset_id}/experiment_dataset_manifest.json",
        },
        "accepted_inputs": accepted,
        "ordered_run_features": ordered,
        "result_states": states,
        "figure_data": {"epoch_frequency_heatmap": descriptor},
        "required_report_markings": [marking] if marking else [],
        "warnings": [],
        "errors": [],
        "execution_status": "complete",
    }
    if purpose == "MAIN_EXPERIMENT":
        manifest["source_metadata"] = {
            "report_authority_slots": copy.deepcopy(bound["report_authority_slots"])
        }
    manifest["output_files"] = [
        {"role": path.stem, "relative_path": path.relative_to(analysis).as_posix()}
        for path in sorted(analysis.rglob("*"))
        if path.is_file()
    ]
    _write_json(analysis / "analysis_manifest.json", manifest)
    return analysis


@pytest.mark.tier1
def test_ordinary_reports_are_new_simple_publications(tmp_path: Path):
    analysis = seed_ordinary_analysis(tmp_path)
    config = OrdinaryReportConfig(tmp_path / "data")
    first = generate_ordinary_report(analysis.name, config)
    second = generate_ordinary_report(
        analysis.name,
        OrdinaryReportConfig(
            tmp_path / "data",
            repeats_report_id=first.report_id,
            include_pdf=True,
        ),
    )
    date_token = datetime.now(timezone.utc).strftime("%Y%m%d")
    assert first.report_id == f"report_{date_token}_001"
    assert second.report_id == f"report_{date_token}_002"
    assert first.report_id != second.report_id
    root = Path(first.path)
    manifest = verify_ordinary_report(root, expected_report_id=first.report_id)["manifest"]
    assert manifest["schema_version"] == "experiment1_report_manifest.v4"
    assert manifest["analysis"]["analysis_id"] == analysis.name
    assert manifest["output_formats"] == ["html", "markdown", "tex"]
    assert "pdf" not in manifest
    assert not (root / "report.pdf").exists()
    pdf_root = Path(second.path)
    pdf_manifest = verify_ordinary_report(pdf_root)["manifest"]
    # The PDF is a presentation derivative and never carries scientific
    # authority, whether or not a compiler was available on this host.
    assert pdf_manifest["pdf"]["presentation_derivative"] is True
    assert pdf_manifest["pdf"]["scientific_authority"] is False
    # `output_formats` must name exactly the formats actually published: the
    # core three, plus "pdf" if and only if the PDF compiled and is on disk.
    # Asserting only the no-compiler outcome made this test depend on whether
    # the host happened to have the Chromium/Playwright export toolchain.
    pdf_complete = pdf_manifest["pdf"]["status"] == "complete"
    assert pdf_manifest["pdf"]["status"] in {"complete", "failed"}
    assert pdf_complete == (pdf_manifest["pdf"]["compiler"] is not None)
    assert pdf_complete == (pdf_root / "report.pdf").exists()
    assert pdf_manifest["output_formats"] == (
        ["html", "markdown", "tex", "pdf"] if pdf_complete
        else ["html", "markdown", "tex"]
    )
    assert manifest["analysis"] == {
        "analysis_id": analysis.name,
        "analysis_manifest_ref": f"analyses/experiment1/{analysis.name}/analysis_manifest.json",
        "analysis_purpose": "MAIN_EXPERIMENT",
        "analysis_execution_status": "complete",
    }
    assert manifest["renderer"]["renderer_id"] == "experiment1_scientific_report_renderer.v7"
    assert manifest["report_configuration"]["report_config_id"] == "experiment1_scientific_report.v7"
    assert manifest["source_state"]["required_report_markings"] == []
    assert all(
        set(item) == {"figure_id", "source_figure_data", "relative_path", "media_type"}
        for item in manifest["figure_files"]
    )
    assert not any(
        item["figure_id"] == "mains_frequency_retained_epochs"
        for item in manifest["figure_files"]
    )
    assert "report_model" not in {item["role"] for item in manifest["output_files"]}
    assert {"report_summary", "technical_summary_markdown"}.issubset(
        {item["role"] for item in manifest["output_files"]}
    )
    assert not (root / "report_model.json").exists()
    assert not (root / "artifact_inventory.v1.json").exists()
    assert not (root / "report_seal.v1.json").exists()
    assert not (tmp_path / "data/reports/experiment1.v1/report_registry.v1.json").exists()
    serialized = json.dumps(manifest)
    for forbidden in ("byte_sha256", "seal_digest", "artifact_inventory", "report_registry"):
        assert forbidden not in serialized
    reports = list_ordinary_reports(tmp_path / "data", analysis.name)
    assert [item["report_id"] for item in reports] == [first.report_id, second.report_id]
    fetched = get_ordinary_report(tmp_path / "data", first.report_id)
    item, report_html = resolve_report_artifact(fetched, "report_html")
    assert item["media_type"].startswith("text/html")
    assert report_html.name == "report.html"
    html = report_html.read_text(encoding="utf-8")
    assert "Source digest" not in html
    assert "artifact_inventory" not in html
    assert "Reading guide" in html
    assert "How the analysis works" in html
    summary_item, summary_path = resolve_report_artifact(fetched, "technical_summary_markdown")
    assert summary_item["media_type"].startswith("text/markdown")
    assert summary_path.name == "technical_summary.md"
    with pytest.raises(ReportError, match="role was not found"):
        resolve_report_artifact(fetched, "unlisted_artifact")
    unlisted = root / "unlisted.txt"
    unlisted.write_text("not manifest-authorized", encoding="utf-8")
    with pytest.raises(ReportError, match="outputs are incomplete"):
        get_ordinary_report(tmp_path / "data", first.report_id)
    unlisted.unlink()


@pytest.mark.tier1
def test_rendered_ordinary_report_wires_rule_chosen_prose_f2(tmp_path: Path):
    """F2, Stage B edition: the rule-chosen prose reaches the rendered report.html.

    The seeded analysis has no six-family confirmatory artifact, so the rule-chosen
    Results text must say so plainly instead of claiming every component was supported;
    the data-accounting case text must also appear. The per-component "SD card decides"
    prose this test once covered was deleted with D-42/D-53.
    """

    from eeg.reports import primary_results_text as engine

    analysis = seed_ordinary_analysis(tmp_path)
    result = generate_ordinary_report(analysis.name, OrdinaryReportConfig(tmp_path / "data"))
    from html import unescape

    from eeg.reports.decision_index import unlink_html

    html = unescape(unlink_html((Path(result.path) / "report.html").read_text(encoding="utf-8")))
    assert "Components not supported" in html
    assert "The six-family confirmatory results are not available in this saved analysis." in html
    assert "Every component was supported." not in html
    assert any(text in html for text in engine.DATA_ACCOUNTING_TEXT.values())


# Tier 1 owns the failed-PDF branch: this case forces the failure by
# monkeypatch, so it is host-independent and does not depend on whether the
# optional PDF toolchain is installed.
@pytest.mark.tier1
def test_optional_pdf_failure_preserves_a_complete_core_report(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    analysis = seed_ordinary_analysis(tmp_path)

    def fail_pdf(*_: object, **__: object) -> dict:
        raise ReportError("report_pdf_compilation_failure", "forced pdflatex failure")

    monkeypatch.setattr("eeg.reports.ordinary.export_html_report", fail_pdf)
    result = generate_ordinary_report(
        analysis.name, OrdinaryReportConfig(tmp_path / "data", include_pdf=True)
    )
    report_root = next(
        path for path in (tmp_path / "data/reports/experiment1").iterdir()
        if path.is_dir() and path.name.startswith("report_")
    )
    manifest = verify_ordinary_report(report_root)["manifest"]
    assert result.execution_status == "complete"
    assert manifest["execution_status"] == "complete"
    assert manifest["output_formats"] == ["html", "markdown", "tex"]
    assert manifest["pdf"]["status"] == "failed"
    assert manifest["warnings"][0]["code"] == "report_pdf_compilation_failure"
    assert not (report_root / "report.pdf").exists()
    assert (report_root / "figures_pdf").is_dir()
    assert all((report_root / name).is_file() for name in (
        "report.html", "report.md", "report.tex", "report_summary.v4.json",
        "technical_summary.md", "report_manifest.json",
    ))


def test_core_report_does_not_touch_optional_pdf_tooling(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    analysis = seed_ordinary_analysis(tmp_path)

    def unavailable(*_: object, **__: object):
        raise AssertionError("optional PDF tooling was touched")

    monkeypatch.setattr("eeg.reports.ordinary.export_html_report", unavailable)
    result = generate_ordinary_report(
        analysis.name, OrdinaryReportConfig(tmp_path / "data")
    )
    assert result.available_formats == ("html", "markdown", "tex")


def test_ordinary_report_renders_saved_dataset_mains_frequency_context(tmp_path: Path):
    analysis = seed_ordinary_analysis(tmp_path)
    dataset = (
        tmp_path
        / "data"
        / "derived"
        / "experiment1"
        / "datasets"
        / "dataset_20260808_001"
    )
    context = {
        "schema_version": "mains_frequency_dataset_summary.v1",
        "scientific_role": "descriptive_acquisition_context_not_confirmatory_outcome",
        "dataset_id": dataset.name,
        "accepted_run_count": 24,
        "study_summary": {
            "tracker_observation_count": 100,
            "locked_observation_count": 60,
            "lock_fraction": 0.6,
            "mains_median_hz": 50.01,
            "mains_min_hz": 49.9,
            "mains_max_hz": 50.1,
            "nominal_reference_hz": 50.0,
        },
        "runs": [],
        "plot_data": {
            "schema_version": "mains_frequency_retained_epoch_plot_data.v1",
            "scientific_role": "descriptive_acquisition_context_not_confirmatory_outcome",
            "x_axis": "accepted_run_position_with_retained_epochs_ordered_within_run",
            "y_axis": "locked_epoch_median_mains_frequency_hz",
            "nominal_reference_hz": 50.0,
            "display_domain_hz": [49.8, 50.2],
            "accepted_run_count": 24,
            "runs": [
                {
                    "accepted_run_position": position,
                    "run_id": f"run_{position:03d}",
                    "attempt_id": "attempt_01",
                    "availability": "available",
                    "expected_retained_epoch_count": 96,
                    "retained_epoch_summary_count": 0,
                }
                for position in range(1, 25)
            ],
            "observations": [
                {
                    "accepted_run_position": 1,
                    "run_id": "run_001",
                    "attempt_id": "attempt_01",
                    "retained_epoch_position": 1,
                    "plot_position": 0.5052083333333334,
                    "refresh_hz": 72,
                    "locked_epoch_median_hz": 49.98,
                },
                {
                    "accepted_run_position": 1,
                    "run_id": "run_001",
                    "attempt_id": "attempt_01",
                    "retained_epoch_position": 2,
                    "plot_position": 0.515625,
                    "refresh_hz": 80,
                    "locked_epoch_median_hz": None,
                },
                {
                    "accepted_run_position": 2,
                    "run_id": "run_002",
                    "attempt_id": "attempt_01",
                    "retained_epoch_position": 1,
                    "plot_position": 1.5052083333333333,
                    "refresh_hz": 90,
                    "locked_epoch_median_hz": 50.02,
                },
            ],
            "missing_value_semantics": "gap_not_zero_and_no_nominal_fallback",
            "observation_unit": "retained_epoch_tracker_summary_not_independent_experimental_replicate",
        },
    }
    _write_json(dataset / "mains_frequency_context.v1.json", context)
    dataset_manifest_path = dataset / "experiment_dataset_manifest.json"
    dataset_manifest = json.loads(dataset_manifest_path.read_text(encoding="utf-8"))
    dataset_manifest["descriptive_acquisition_context"] = {
        "mains_frequency": {
            "artifact": "mains_frequency_context.v1.json",
            "schema_version": context["schema_version"],
            "scientific_role": context["scientific_role"],
            "used_by_confirmatory_model": False,
        }
    }
    _write_json(dataset_manifest_path, dataset_manifest)

    result = generate_ordinary_report(
        analysis.name,
        OrdinaryReportConfig(tmp_path / "data", include_pdf=True),
    )
    html = (Path(result.path) / "report.html").read_text(encoding="utf-8")
    assert "Mains electricity drifts slightly around 50 Hz" in unescape(html)
    assert "mains_frequency.study_summary.mains_median_hz" not in html
    # The tracking criteria and the mains table are in Appendix A (R19).
    appendix = unescape((Path(result.path) / "report_appendix.html").read_text(encoding="utf-8"))
    assert "Mains-frequency tracking supplies descriptive acquisition context" in appendix
    assert "Median (Hz)" in appendix and "50.01" in appendix
    assert 'data-chart-id="mains_frequency_retained_epochs"' in html
    assert "Retained-epoch measured mains frequency" in html
    assert "Epoch median mains frequency (Hz)" in html and "LOCKED" not in html  # pm574 B5
    assert "not independent repeats of the experiment" in html  # PM pm446 item 8
    assert '.figure-panel{break-before:page;break-inside:avoid;page-break-inside:avoid;overflow:visible' in html
    assert '.figure-panel svg{width:100%;height:auto;max-height:none}' in html

    # Round-29 item 1(b)/1(c) fix-forward (PR #256): rendered section order/ids
    # now follow the twelve-section manifest (eeg/reports/report_structure.py)
    # plus a thirteenth "Appendices" section; "exploratory-acquisition-context"
    # is no longer an independently rendered section -- its mains-frequency
    # content is folded into "spectral-spatial-time-frequency-evidence" (see
    # `merged_ids` in eeg/reports/scientific_report.py).
    section_ids = [
        "study-overview",
        "background-plain-words",
        "experimental-design-acquisition",
        "reading-guide",
        "signal-processing-statistical-methods",
        "primary-h1-h3-results",
        "supporting-robustness-analyses",
        "interpretation-limitations",
        "appendices",
    ]
    assert [html.index(f'id="{section_id}"') for section_id in section_ids] == sorted(
        html.index(f'id="{section_id}"') for section_id in section_ids
    )
    for heading in (
        "Summary",
        "Background in plain words",
        "The experiment",
        "Reading guide",
        "How the analysis works",
        "Results",
        "Robustness",
        "What this means for EEG + VR experiments",
        "Appendices",
    ):
        assert heading in html
    assert "Which comparisons are safe, and why" in html
    assert 'body{margin:0;font-family:"Segoe UI",Arial,Helvetica,sans-serif' in html
    assert html.count("<table") >= 8
    assert "Report outputs are listed in <code>report_manifest.json</code>." not in html

    mains_section = html.split('<section id="primary-h1-h3-results"', 1)[1].split("</section>", 1)[0]
    assert 'data-chart-id="mains_frequency_retained_epochs"' in mains_section
    report_manifest = verify_ordinary_report(
        result.path, expected_report_id=result.report_id
    )["manifest"]
    mains_descriptor = next(
        item
        for item in report_manifest["figure_files"]
        if item["figure_id"] == "mains_frequency_retained_epochs"
    )
    assert mains_descriptor["source_figure_data"] == [
        {
            "source_file": (
                "derived/experiment1/datasets/dataset_20260808_001/"
                "mains_frequency_context.v1.json"
            ),
            "source_pointer": "/plot_data",
        }
    ]
    assert (Path(result.path) / mains_descriptor["relative_path"]).is_file()
    for name, expected_figure_path in (
        ("report.md", "figures/mains_frequency_retained_epochs.svg"),
        ("report.tex", "figures_pdf/mains_frequency_retained_epochs.pdf"),
    ):
        text = (Path(result.path) / name).read_text(encoding="utf-8")
        assert "Mains frequency during the recording (background only)" in text  # PM pm446 item 8
        normalized = text.replace(r"\_", "_").replace(r"\allowbreak{}", "")
        assert expected_figure_path in normalized
        if name.endswith(".tex"):
            assert r"\documentclass[11pt,a4paper]{article}" in text
            assert r"\tableofcontents" in text
            assert r"\usepackage{pdflscape}" in text
            assert r"\usepackage{fancyhdr}" in text


def test_concise_results_report_preserves_exhaustive_saved_detail(tmp_path: Path):
    analysis = seed_ordinary_analysis(tmp_path)
    exhaustive = (
        analysis
        / "outputs"
        / "components"
        / "condition_72_h1"
        / "wilcoxon_hl_robustness.v2.json"
    )
    saved = json.loads(exhaustive.read_text(encoding="utf-8"))
    saved.update(
        {
            "dynamic_programming_support": list(range(25_000)),
            "condition_sequence": [72, 80, 90, 120] * 24,
        }
    )
    _write_json(exhaustive, saved)
    model_detail = exhaustive.with_name("lmm_sensitivity.v2.json")
    _write_json(
        model_detail,
        {
            # T-067 / D-78: one exploratory fit per recording.
            stream: {
                "status": "failed",
                "convergence_warnings": ["singular covariance warning"],
                "complete_parameter_covariance": [[1.0, 0.25], [0.25, 2.0]],
            }
            for stream in ("sd", "wireless")
        },
    )
    analysis_manifest_path = analysis / "analysis_manifest.json"
    analysis_manifest = json.loads(
        analysis_manifest_path.read_text(encoding="utf-8")
    )
    analysis_manifest["output_files"].append(
        {
            "role": "lmm_sensitivity.v2",
            "relative_path": model_detail.relative_to(analysis).as_posix(),
        }
    )
    _write_json(analysis_manifest_path, analysis_manifest)
    before = {path: path.read_bytes() for path in (exhaustive, model_detail)}

    result = generate_ordinary_report(
        analysis.name,
        OrdinaryReportConfig(tmp_path / "data"),
    )
    root = Path(result.path)
    rendered = {
        name: (root / name).read_text(encoding="utf-8")
        for name in ("report.html", "report.md", "report.tex")
    }
    for text in rendered.values():
        human_text = text.replace(r"\%", "%")
        assert "95% confidence interval" in human_text
        assert "Holm-adjusted p" in human_text
        assert "complete_parameter_covariance" not in text
        assert "dynamic_programming_support" not in text
        assert "condition_sequence" not in text
        normalized = text.replace(r"\_", "_").replace(r"\allowbreak{}", "")
        # pm574 A1: the report stands alone; the saved detail is pointed to as Appendix C, not a file name.
        assert "report_summary.v4.json" not in normalized and "Appendix C" in normalized
    assert "<strong>Source:</strong>" not in rendered["report.html"]
    assert "**Source:**" not in rendered["report.md"]
    assert r"\noindent\textbf{Source:}" not in rendered["report.tex"]
    assert rendered["report.md"].count("**Trace:**") == 0
    assert max((root / name).stat().st_size for name in rendered) < 50_000_000
    assert {path: path.read_bytes() for path in before} == before
    assert json.loads(model_detail.read_text(encoding="utf-8"))["sd"][
        "complete_parameter_covariance"
    ][0][1] == pytest.approx(0.25)

    summary = json.loads((root / "report_summary.v4.json").read_text(encoding="utf-8"))
    assert summary["schema_version"] == "experiment1_report_summary.v4"
    assert summary["scientific_authority"] is False
    assert summary["inference_performed"] is False
    assert len(summary["tables"]) == 6
    technical = (root / "technical_summary.md").read_text(encoding="utf-8")
    assert "Artifact groups" in technical
    assert "Source sets and important artifacts" in technical
    assert "analysis_manifest.json" in technical
    assert "Dataset, QC, and diagnostics" in technical
    assert "dynamic-programming support" in technical
    assert "singular covariance warning" in technical
    assert "Canonical source artifact index" not in technical
    assert not (root / "technical_summary.html").exists()
    assert not (root / "technical_summary.tex").exists()

    manifest = verify_ordinary_report(
        root, expected_report_id=result.report_id
    )["manifest"]
    roles = {item["role"] for item in manifest["output_files"]}
    assert "report_summary" in roles
    assert "technical_summary_markdown" in roles


def test_report_summary_is_bounded_ai_snapshot_with_exact_drilldowns(tmp_path: Path):
    from eeg.reports.ordinary import resolve_ordinary_analysis
    from eeg.reports.results_summary import prepare_report_summary
    from eeg.testing.synthetic_report_fixture import synthetic_fixture_manifest

    analysis = seed_ordinary_analysis(
        tmp_path,
        purpose="PIPELINE_TEST",
        marking="pipeline_test_non_scientific_v1",
    )
    component = analysis / "outputs/components/condition_72_h1"
    _write_json(component / "wilcoxon_hl_robustness.v2.json", {
        "sd": {"hodges_lehmann_pseudomedian_db": 1.1, "p_value": 0.01, "n": 24, "zero_count": 0},
        "wireless": {"hodges_lehmann_pseudomedian_db": 0.7, "p_value": 0.03, "n": 24, "zero_count": 0},
    })
    _write_json(
        analysis / "outputs/multiplicity/planned_families.v2.json",
        {
            "primary": {
                "h1": {
                    "adjusted_p_values": {"condition_72_h1": 0.04},
                    "decisions": {"condition_72_h1": "reject_h0"},
                }
            },
            "wilcoxon_robustness": {"h1": {"adjusted_p_values": {"condition_72_h1": 0.04}}},
        },
    )
    _write_json(
        analysis / "outputs/maps/sd_condition/cluster_result.v1.json",
        {"clusters": [], "schema_version": "experiment1_cluster_permutation_map.v1"},
    )
    _write_json(
        analysis / "outputs/maps/sd_condition/pointwise_fdr_result.v1.json",
        {"rejection_count": 0, "critical_p_value": None},
    )
    dataset = tmp_path / "data/derived/experiment1/datasets/dataset_20260808_001"
    _write_json(
        dataset / "mains_frequency_context.v1.json",
        {
            "schema_version": "mains_frequency_dataset_summary.v1",
            "study_summary": {
                "tracker_observation_count": 24,
                "locked_observation_count": 24,
                "lock_fraction": 1.0,
                "mains_median_hz": 50.0,
            },
        },
    )
    dataset_manifest_path = dataset / "experiment_dataset_manifest.json"
    dataset_manifest = json.loads(dataset_manifest_path.read_text(encoding="utf-8"))
    dataset_manifest["descriptive_acquisition_context"] = {
        "mains_frequency": {
            "artifact": "mains_frequency_context.v1.json",
            "schema_version": "mains_frequency_dataset_summary.v1",
            "scientific_role": "descriptive_acquisition_context_not_confirmatory_outcome",
            "used_by_confirmatory_model": False,
        }
    }
    _write_json(dataset_manifest_path, dataset_manifest)

    parameters = synthetic_fixture_manifest()
    _write_json(tmp_path / "synthetic_report_fixture_parameters.json", parameters)
    _write_json(
        tmp_path / "known_truth.json",
        {
            "schema_version": "experiment1_synthetic_report_fixture_known_truth.v1",
            "declared_null_effects": ["condition_72_h3.sd"],
        },
    )
    _write_json(tmp_path / "coverage.json", parameters["coverage"])
    manifest_path = analysis / "analysis_manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["source_metadata"] = {
        "source_type": "synthetic_report_fixture",
        "synthetic_fixture": {
            "fixture_profile": parameters["fixture_profile"],
            "seed": parameters["seed"],
        },
    }
    manifest["output_files"] = [
        {"role": path.stem, "relative_path": path.relative_to(analysis).as_posix()}
        for path in sorted(analysis.rglob("*"))
        if path.is_file() and path != manifest_path
    ]
    _write_json(manifest_path, manifest)

    summary = prepare_report_summary(
        "report_20260808_099",
        resolve_ordinary_analysis(tmp_path / "data", analysis.name),
    )
    required_blocks = {
        "identity", "authority", "dataset_design_completeness", "qc_summary",
        "key_results", "primary_contrasts", "multiplicity_status",
        "wilcoxon_hl_summaries", "anova_summaries", "friedman_summaries",
        "model_diagnostics", "leave_one_run_out_summaries",
        "cluster_fdr_summaries", "mains_context", "figure_inventory",
        "report_reproducibility_identities", "source_sets", "artifact_groups",
        "synthetic_fixture",
    }
    assert required_blocks.issubset(summary)
    assert summary["scientific_authority"] is False
    assert summary["inference_performed"] is False
    assert "artifact_index" not in summary
    encoded = json.dumps(summary, sort_keys=True).encode("utf-8")
    assert len(encoded) < 1024 * 1024
    assert not any(
        token in encoded.decode("utf-8")
        for token in (
            "complete_parameter_covariance",
            "dynamic_programming_support",
            "condition_sequence",
        )
    )

    def artifacts(source_set: str) -> list[str]:
        return [
            item["artifact"]
            for item in summary["source_sets"][source_set]["artifacts"]
        ]

    assert any(
        path.endswith("condition_72_h1/primary_run_level.v1.json")
        for path in artifacts("primary_results")
    )
    assert any(
        path.endswith("condition_72_h1/wilcoxon_hl_robustness.v2.json")
        for path in artifacts("robustness")
    )
    assert any(
        path.endswith("maps/sd_condition/cluster_result.v1.json")
        for path in artifacts("spectral_maps")
    )
    assert any(
        path.endswith("mains_frequency_context.v1.json")
        for path in artifacts("mains_context")
    )
    assert any(
        path.endswith("experiment_dataset_manifest.json")
        for path in artifacts("dataset")
    )
    assert summary["synthetic_fixture"]["profile"] == parameters["fixture_profile"]
    assert summary["synthetic_fixture"]["declared_active_effects"]
    assert summary["artifact_groups"]["canonical_artifacts"]["full_inventory"] == (
        "analysis_manifest.json"
    )


@pytest.mark.tier1
def test_ordinary_report_rejects_unknown_failed_missing_and_unsafe_sources(tmp_path: Path):
    data = tmp_path / "data"
    with pytest.raises(ReportError, match="does not exist"):
        generate_ordinary_report("analysis_20260808_999", OrdinaryReportConfig(data))
    date_token = datetime.now(timezone.utc).strftime("%Y%m%d")
    failed_report = data / "reports" / "experiment1" / f"report_{date_token}_001" / "report_manifest.json"
    assert failed_report.is_file()
    failed = json.loads(failed_report.read_text(encoding="utf-8"))
    schema = json.loads(
        (
            Path.cwd()
            / "experiment_manifests/schemas/research_provenance/experiment1_report_manifest.v4.schema.json"
        ).read_text(encoding="utf-8")
    )
    assert set(schema["required"]) <= set(failed)
    assert failed["execution_status"] == "failed"
    assert failed["output_files"] == []
    assert verify_ordinary_report(failed_report.parent)["manifest"] == failed
    analysis = seed_ordinary_analysis(tmp_path)
    manifest_path = analysis / "analysis_manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["execution_status"] = "failed"
    _write_json(manifest_path, manifest)
    with pytest.raises(ReportError, match="completed render-only source"):
        generate_ordinary_report(analysis.name, OrdinaryReportConfig(data))
    manifest["execution_status"] = "complete"
    manifest["output_files"][0]["relative_path"] = "../escape.json"
    _write_json(manifest_path, manifest)
    with pytest.raises(ReportError, match="normalized relative"):
        generate_ordinary_report(analysis.name, OrdinaryReportConfig(data))

    missing_root = tmp_path / "missing"
    missing = seed_ordinary_analysis(missing_root)
    missing_manifest = json.loads(
        (missing / "analysis_manifest.json").read_text(encoding="utf-8")
    )
    missing_output = missing / missing_manifest["output_files"][0]["relative_path"]
    missing_output.unlink()
    with pytest.raises(ReportError, match="missing"):
        generate_ordinary_report(
            missing.name, OrdinaryReportConfig(missing_root / "data")
        )

    feature_root = tmp_path / "missing-feature"
    feature_analysis = seed_ordinary_analysis(feature_root)
    (
        feature_root
        / "data/experiment1/main/run_001/attempt_01/derived/run_features/experiment1_primary_features_v1/run_features_manifest.json"
    ).unlink()
    with pytest.raises(ReportError, match="Run-feature manifest"):
        generate_ordinary_report(
            feature_analysis.name, OrdinaryReportConfig(feature_root / "data")
        )


@pytest.mark.tier1
def test_ordinary_report_preserves_pipeline_test_marking(tmp_path: Path):
    analysis = seed_ordinary_analysis(
        tmp_path,
        purpose="PIPELINE_TEST",
        marking="pipeline_test_non_scientific_v1",
    )
    result = generate_ordinary_report(
        analysis.name, OrdinaryReportConfig(tmp_path / "data")
    )
    report = get_ordinary_report(tmp_path / "data", result.report_id)
    assert report["markings"][0]["directive_id"] == "pipeline_test_non_scientific_v1"
    html = (Path(result.path) / "report.html").read_text(encoding="utf-8")
    assert "PIPELINE TEST — SYNTHETIC / NON-SCIENTIFIC DATA" in html
    assert html.count('class="section-warning"') == 0


@pytest.mark.tier1
def test_current_scientific_report_rejects_retired_technical_validation_purpose(tmp_path: Path):
    analysis = seed_ordinary_analysis(
        tmp_path,
        purpose="TECHNICAL_VALIDATION",
        marking="technical_pilot_provisional_v1",
    )
    with pytest.raises(ReportError, match="completed render-only source"):
        generate_ordinary_report(
            analysis.name, OrdinaryReportConfig(tmp_path / "data")
        )


@pytest.mark.tier1
def test_dispatch_rejects_ambiguous_identity_families(tmp_path: Path):
    with pytest.raises(ReportError, match="report_id must match"):
        get_ordinary_report(tmp_path / "data", "latest")
    with pytest.raises(ReportError, match="analysis_id must match"):
        list_ordinary_reports(tmp_path / "data", "../analysis_20260808_001")


def test_ordinary_reporting_api_and_independent_stage(tmp_path: Path):
    from fastapi.testclient import TestClient

    from eeg.acquisition import AttemptRegistry
    from eeg.pipeline_stages import IndependentPipelineStages
    from main import app, state

    analysis = seed_ordinary_analysis(tmp_path)
    old_registry = state.attempt_registry
    old_manager_registry = state.protocols.attempt_registry
    registry = AttemptRegistry(tmp_path / "data")
    state.attempt_registry = registry
    state.protocols.attempt_registry = registry
    try:
        with TestClient(app) as client:
            discovered = client.get("/api/research-provenance/analyses")
            assert discovered.status_code == 200
            assert [row["analysis_id"] for row in discovered.json()["analyses"]] == [analysis.name]
            response = client.post(
                "/api/research-provenance/reports",
                json={"analysis_id": analysis.name},
            )
            assert response.status_code == 200
            report = response.json()
            assert report["report_id"].startswith("report_")
            assert report["available_formats"] == ["html", "markdown", "tex"]
            html = client.get(
                f"/api/reports/{report['report_id']}/artifacts/report_html"
            )
            assert html.status_code == 200
            assert html.headers["x-content-type-options"] == "nosniff"
            assert "frame-ancestors 'self'" in html.headers["content-security-policy"]
            assert client.post(
                "/api/research-provenance/reports",
                json={"analysis_id": "../analysis_20260808_001"},
            ).status_code == 422
    finally:
        state.attempt_registry = old_registry
        state.protocols.attempt_registry = old_manager_registry

    stage = IndependentPipelineStages(tmp_path / "data").execute(
        "generate_report", {"analysis_id": analysis.name}, {}
    )
    assert stage.status.value == "completed"
    assert stage.output_ref["report_id"].startswith("report_")
    assert "report_seal_digest" not in stage.output_ref


def _hand_edit_main_slots(analysis: Path, digest: str) -> None:
    """Rewrite the saved dataset and analysis so they agree on six FROZEN rows citing
    ``digest`` (PR #745 review F1's attack)."""

    from eeg.contracts.report_authority import REPORT_AUTHORITY_SLOT_IDS

    slots = {
        slot: {"state": "FROZEN", "binding": f"hand edit {slot}; freeze {digest}", "freeze_record_digest": digest}
        for slot in REPORT_AUTHORITY_SLOT_IDS
    }
    manifest_path = analysis / "analysis_manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["source_metadata"]["report_authority_slots"] = slots
    _write_json(manifest_path, manifest)
    data = analysis.parents[2]
    dataset_path = data / manifest["experiment_dataset"]["manifest_ref"]
    dataset = json.loads(dataset_path.read_text(encoding="utf-8"))
    dataset["report_authority_slots"] = copy.deepcopy(slots)
    dataset["report_authority_freeze_record_digest"] = digest
    _write_json(dataset_path, dataset)


@pytest.mark.tier1
def test_main_report_over_a_real_freeze_on_file_is_final(tmp_path: Path):
    analysis = seed_ordinary_analysis(tmp_path)
    result = generate_ordinary_report(analysis.name, OrdinaryReportConfig(tmp_path / "data"))
    assert result.execution_status == "complete"
    report = json.loads((Path(result.path) / "report_manifest.json").read_text(encoding="utf-8"))
    assert report["report_finality"]["mode"] == "FINAL_EMPIRICAL_REPORT"


@pytest.mark.tier1
@pytest.mark.parametrize("freeze_on_file", [False, True], ids=["no_freeze_on_file", "other_freeze_on_file"])
def test_hand_edited_agreeing_main_slots_are_refused_409(tmp_path: Path, freeze_on_file: bool):
    """The report route answers this ReportError code with 409
    (eeg/routes_data.py report_error_response: every code but the not-found and
    publication-failure ones)."""

    analysis = seed_ordinary_analysis(tmp_path)
    if not freeze_on_file:
        (tmp_path / "data" / "acquisition" / "experiment1.v1" / "study_state" / "current.v1.json").unlink()
    _hand_edit_main_slots(analysis, "sha256:" + "9" * 64)
    with pytest.raises(ReportError) as error:
        generate_ordinary_report(analysis.name, OrdinaryReportConfig(tmp_path / "data"))
    assert error.value.code == "final_empirical_authority_incomplete"
    assert error.value.details["missing_slots"] == [
        "FINAL_METHODOLOGY_AUTHORITY", "APPROVED_SETTLING_DURATION", "FINAL_IMPEDANCE_CONTACT_AUTHORITY",
        "FINAL_HARDWARE_IDENTITIES", "FINAL_SOFTWARE_SOURCE_DEPENDENCY_FREEZE",
        "DEFERRED_SD_OVERNIGHT_COLLECTION_METHODOLOGY",
    ]


@pytest.mark.tier1
def test_ordinary_reporting_runtime_has_no_scientific_dependency(tmp_path: Path, monkeypatch):
    import sys
    import types

    analysis = seed_ordinary_analysis(tmp_path)

    class TrapModule(types.ModuleType):
        def __getattr__(self, name):
            raise AssertionError(
                f"ordinary reporting attempted scientific runtime access: {self.__name__}.{name}"
            )

    for name in ("numpy", "scipy", "statsmodels", "mne", "eeg.analysis"):
        monkeypatch.setitem(sys.modules, name, TrapModule(name))
    result = generate_ordinary_report(
        analysis.name, OrdinaryReportConfig(tmp_path / "data")
    )
    assert result.execution_status == "complete"
    source = Path("eeg/reports/ordinary.py").read_text(encoding="utf-8")
    assert "from eeg.analysis" not in source
    assert "import eeg.analysis" not in source
