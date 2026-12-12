from __future__ import annotations

import json
import os
import shutil
import tempfile
from pathlib import Path

import pytest


# Round-29 item 1(b)/1(c) fix-forward (PR #256): rendered order/ids follow the
# twelve-section manifest (eeg/reports/report_structure.py) plus a thirteenth
# "Appendices" section; "exploratory-acquisition-context" is no longer an
# independently rendered section (folded into
# "spectral-spatial-time-frequency-evidence").
SECTION_IDS = (
    "study-overview",
    "background-plain-words",
    "experimental-design-acquisition",
    "reading-guide",
    "signal-processing-statistical-methods",
    "primary-h1-h3-results",
    "supporting-robustness-analyses",
    "interpretation-limitations",
    "appendices",
)


def test_synthetic_destination_name_cannot_escape_fixture_root(tmp_path: Path):
    from eeg.testing.synthetic_validation_report import (
        SyntheticValidationReportError,
        generate_synthetic_validation_report,
    )

    with pytest.raises(
        SyntheticValidationReportError,
        match="destination must be a supported local name",
    ):
        generate_synthetic_validation_report(
            tmp_path,
            tmp_path,
            tmp_path,
            destination_name="../synthetic_validation_report",
        )


@pytest.fixture(autouse=True)
def isolated_application_environment():
    """Set a fresh short system-temp workspace before application imports."""

    root = Path(tempfile.mkdtemp(prefix="svr-test-"))
    previous = {
        key: os.environ.get(key)
        for key in ("EEG_DATA_ROOT", "EXPERIMENT1_DATA_ROOT", "EEG_TESTING_WORKSPACE_ROOT")
    }
    for key in previous:
        os.environ[key] = str(root / key.lower())
    yield root
    for key, value in previous.items():
        if value is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = value
    shutil.rmtree(root, ignore_errors=True)


def _write_json(path: Path, value: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def _authorities(
    root: Path,
    *,
    seed: int = 20260813,
    run_sd: float = 0.90,
    profile: str = "mixed",
):
    from eeg.reports.html import render_html
    from eeg.reports.markdown import render_markdown
    from eeg.reports.markings import resolve_markings
    from eeg.reports.policies import ORDINARY_REPORT_POLICY_ID, report_policy
    from eeg.reports.report_model import finalize_report_model
    from eeg.reports.tex import render_tex
    from eeg.reports.validation import validate_marking_placement
    from eeg.testing.synthetic_report_fixture import synthetic_fixture_manifest

    safety = {
        "source_type": "synthetic_report_fixture",
        "scientific_authority": False,
        "main_slot_effect": "none",
        "real_hardware": False,
        "production_eligible": False,
        "technical_validation_eligible": False,
    }
    parameters = synthetic_fixture_manifest(profile=profile, seed=seed)
    parameters["model"]["variance_parameters"]["run_intercept_sd_db"] = run_sd
    scientific_digest = "sha256:" + "1" * 64
    fixture_binding = {
        "fixture_version": parameters["fixture_version"],
        "fixture_profile": parameters["fixture_profile"],
        "seed": seed,
        "scientific_fixture_config_id": parameters["scientific_fixture_config_id"],
        "scientific_numeric_content_identity": scientific_digest,
    }
    known_truth = {
        "schema_version": "experiment1_synthetic_report_fixture_known_truth.v1",
        "fixture_version": parameters["fixture_version"],
        "fixture_profile": parameters["fixture_profile"],
        "seed": seed,
        **safety,
        "declared_active_condition_effects_db": parameters["model"][
            "active_condition_effects_db"
        ],
        "declared_model_parameters": parameters["model"],
        "generated_dataset_dimensions": {
            "run_count": 24,
            "reversal_pair_count": 12,
            "epoch_count": 2304,
            "epochs_per_run": 96,
            "epochs_per_condition_per_run": 24,
            "conditions_hz": [72, 80, 90, 120],
        },
    }
    analysis_input = {
        "schema_version": "experiment1_synthetic_analysis_input_manifest.v1",
        "fixture_version": parameters["fixture_version"],
        **safety,
        "run_count": 24,
        "epoch_count": 2304,
        "scientific_numeric_content_digest": scientific_digest,
    }
    _write_json(root / "synthetic_report_fixture_parameters.json", parameters)
    _write_json(root / "known_truth.json", known_truth)
    _write_json(root / "coverage.json", parameters["coverage"])
    _write_json(root / "analysis_input" / "analysis_input_manifest.json", analysis_input)

    analysis = root / "workspace" / "analyses" / "experiment1" / "analysis_20260813_001"
    analysis_manifest = {
        "schema_version": "experiment1_run_level_analysis_manifest.v2",
        "analysis_id": analysis.name,
        "purpose": "PIPELINE_TEST",
        "execution_status": "complete",
        "software_version": "test-analysis",
        "git_commit": "0" * 40,
        "analysis_configuration": {"id": "fixture", "version": "1"},
        "source_metadata": {**safety, "synthetic_fixture": fixture_binding},
    }
    _write_json(analysis / "analysis_manifest.json", analysis_manifest)

    report = root / "workspace" / "reports" / "experiment1" / "report_20260813_001"
    report.mkdir(parents=True)
    policy = report_policy(ORDINARY_REPORT_POLICY_ID)
    source = {
        "artifact": "outputs/components/condition_72_h1/lmm_sensitivity_contrasts.v2.json",
        "schema": "experiment1_named_lmm_contrast.v1",
        "sha256": "sha256:" + "2" * 64,
        "byte_size": 128,
        "component": "condition_72_h1",
    }
    model = {
        "report_id": report.name,
        "analysis_reference": {"analysis_id": analysis.name},
        "policy_trace": {"report_policy_id": ORDINARY_REPORT_POLICY_ID},
        "markings": resolve_markings(
            "PIPELINE_TEST", ["pipeline_test_non_scientific_v1"]
        ),
        "charts": [
            {
                "chart_id": figure_id,
                "data": [{"source_artifact_key": f"canonical-{figure_id}"}],
            }
            for figure_id in (
                "primary_run_level_effects_sd",
                "primary_run_level_effects_wireless",
                "wireless_epoch_frequency_heatmap",
                "sd_epoch_frequency_heatmap",
                "mains_frequency_retained_epochs",
            )
        ],
        "sections": [
            {
                "section_id": section["id"],
                "number": index,
                "title": section["title"],
                "print_break_before": False,
                "narrative": section["narrative"],
                "equations": [],
                "subsections": [],
                "paragraphs": [],
                "availability": "available",
                "fields": [],
                "tables": [
                    {
                        "table_id": f"fixture-{index}",
                        "title": f"Fixture table {index}",
                        "columns": ["Estimate", "95% CI", "p", "Holm p"],
                        "rows": [[f"{index}.125", "1.0 to 2.0", "0.02", "0.04"]],
                        "sources": [source],
                        "source_set": "#/source_sets/key_results",
                    }
                ],
                "policy_source": {
                    "source_artifact_key": "report_policy",
                    "source_field_or_json_pointer": f"/sections/{index - 1}",
                },
            }
            for index, section in enumerate(policy["section_policy"]["sections"], 1)
        ],
        "presentation": {
            "title": policy["report_title"],
            "subtitle": policy["report_subtitle"],
            "front_matter": policy["front_matter"],
            "table_inventory": [
                {
                    "table_id": f"fixture-{index}",
                    "number": index,
                    "title": f"Fixture table {index}",
                    "section_id": section["id"],
                }
                for index, section in enumerate(policy["section_policy"]["sections"], 1)
            ],
            "figure_inventory": [],
            "equation_inventory": [],
            "official_pdf_route": "HTML_CHROMIUM",
        },
    }
    finalize_report_model(model)
    figure_order = {
        item["figure_id"]: item["number"]
        for item in model["presentation"]["figure_inventory"]
    }
    model["charts"].sort(key=lambda item: figure_order[item["chart_id"]])
    inline_svgs = {
        chart["chart_id"]: f'<svg data-source="canonical-{chart["chart_id"]}"/>'
        for chart in model["charts"]
    }
    ordinary = {
        "html": render_html(model, inline_svgs),
        "markdown": render_markdown(model),
        "tex": render_tex(model),
    }
    validate_marking_placement(
        model,
        {
            "report.html": ordinary["html"],
            "report.md": ordinary["markdown"],
            "report.tex": ordinary["tex"],
        },
    )
    (report / "report.html").write_text(ordinary["html"], encoding="utf-8")
    (report / "report.md").write_text(ordinary["markdown"], encoding="utf-8")
    (report / "report.tex").write_text(ordinary["tex"], encoding="utf-8")
    figure_root = report / "figures"
    figure_root.mkdir()
    for figure_id in (
        "primary_run_level_effects_sd",
        "primary_run_level_effects_wireless",
        "wireless_epoch_frequency_heatmap",
        "sd_epoch_frequency_heatmap",
        "mains_frequency_retained_epochs",
    ):
        (figure_root / f"{figure_id}.svg").write_text(
            f'<svg data-source="canonical-{figure_id}"/>\n', encoding="utf-8"
        )
    report_manifest = {
        "schema_version": "experiment1_report_manifest.v4",
        "report_id": report.name,
        "analysis": {
            "analysis_id": analysis.name,
            "analysis_purpose": "PIPELINE_TEST",
            "analysis_execution_status": "complete",
        },
        "source_state": {
            **safety,
            "synthetic_fixture": fixture_binding,
            "scientific_purpose": "PIPELINE_TEST",
            "required_report_markings": ["pipeline_test_non_scientific_v1"],
        },
        "software": {"git_commit": "0" * 40, "software_version": "test-report"},
        "renderer": {"renderer_id": "ordinary", "renderer_version": "1"},
        "report_configuration": {"report_config_id": "ordinary", "report_config_version": "1"},
        "execution_status": "complete",
    }
    _write_json(report / "report_manifest.json", report_manifest)
    _write_json(
        report / "report_summary.v4.json",
        {
            "schema_version": "experiment1_report_summary.v4",
            "report_id": report.name,
            "analysis_id": analysis.name,
            "source_purpose": "PIPELINE_TEST",
            "source_metadata": analysis_manifest["source_metadata"],
            "scientific_authority": False,
            "summary_role": "presentation_summary_and_ai_audit_entry_point",
            "inference_performed": False,
            "source_analysis_execution_status": "complete",
            "tables": {},
            "trace_fields": {},
            "diagnostics_summary": {
                "model_count": 1,
                "complete_model_count": 1,
                "warning_count": 0,
                "flagged_models": [],
            },
            "qc_summary": {"accepted_run_count": 24, "feature_issue_count": 0},
            "artifact_groups": {
                "saved_canonical_artifacts": {
                    "artifact_count": 1,
                    "full_inventory": "analysis_manifest.json",
                }
            },
            "source_sets": {
                "reproducibility": {
                    "artifacts": [
                        {
                            "artifact": "analysis_manifest.json",
                            "schema": "experiment1_run_level_analysis_manifest.v2",
                            "byte_size": (
                                analysis / "analysis_manifest.json"
                            ).stat().st_size,
                            "sha256": "sha256:" + "2" * 64,
                            "availability": "available_in_saved_source",
                        }
                    ]
                }
            },
            "missing_or_unavailable": [],
            "detail_routing": {
                "complete result schemas": "canonical JSON artifacts",
                "QC internals": "canonical Run-feature JSON/JSONL artifacts",
            },
        },
    )
    (report / "technical_summary.md").write_text(
        "# Experiment 1 Technical Summary\n\nCanonical artifact groups.\n",
        encoding="utf-8",
    )
    return parameters, analysis, analysis_manifest, report, report_manifest, ordinary


def _patch_report_verifier(monkeypatch, report_manifest):
    import eeg.testing.synthetic_validation_report as synthetic_report

    monkeypatch.setattr(
        synthetic_report,
        "verify_ordinary_report",
        lambda root: {"root": Path(root), "manifest": report_manifest},
    )
    return synthetic_report


def test_parameter_authority_drives_all_three_preambles(
    isolated_application_environment, monkeypatch,
):
    parameters, analysis, _, report, report_manifest, _ = _authorities(
        isolated_application_environment, run_sd=1.234567
    )
    module = _patch_report_verifier(monkeypatch, report_manifest)
    data = module.build_synthetic_preamble_data(
        isolated_application_environment,
        report,
        analysis,
        generated_at="2026-08-13T12:00:00+00:00",
    )
    parameter = next(
        row for row in data["parameter_rows"]
        if row["parameter"] == "model.variance_parameters.run_intercept_sd_db"
    )
    assert parameter["value"] == "1.234567"
    channel = next(
        row for row in data["parameter_rows"]
        if row["parameter"] == "model.channel_offsets_db"
    )
    offsets = parameters["model"]["channel_offsets_db"]
    assert str(len(offsets)) in channel["value"]
    assert str(min(offsets)) in channel["value"]
    assert str(max(offsets)) in channel["value"]
    assert len(data["effect_rows"]) == len(
        parameters["model"]["active_condition_effects_db"]
    )
    assert len(data["coverage_rows"]) == 4
    assert len(data["limitations"]) == 4
    for rendered in (
        module.render_synthetic_preamble_html(data),
        module.render_synthetic_preamble_markdown(data),
        module.render_synthetic_preamble_tex(data),
    ):
        assert "1.234567" in rendered
        assert str(parameters["seed"]) in rendered
        normalized = rendered.replace(r"\_", "_").replace(
            r"\textbackslash{}", "\\"
        ).replace(r"\allowbreak{}", "")
        assert parameters["model"]["equations"]["component_observation"] in normalized
        assert rendered.count("Validation Scope") == 1
        assert "Software Path Coverage" in rendered
        assert "report_summary.v4.json" in normalized
        assert "Manifest Authorities" not in rendered
        assert "values_db_by_component" not in rendered
        assert "16 channel offsets linearly spanning -1.2 to 1.2 dB" in rendered
        assert "Quest / VR" not in rendered
        assert "OpenBCI raw SD parsing" not in rendered


@pytest.mark.parametrize(
    "profile",
    (
        "mixed",
        "strong_positive",
        "global_null",
        "primary_valid_lmm_not_evaluable",
    ),
)
def test_preamble_accepts_every_supported_fixture_profile(
    isolated_application_environment, monkeypatch, profile,
):
    _, analysis, _, report, report_manifest, _ = _authorities(
        isolated_application_environment, profile=profile
    )
    module = _patch_report_verifier(monkeypatch, report_manifest)
    data = module.build_synthetic_preamble_data(
        isolated_application_environment, report, analysis
    )
    assert data["fixture"]["profile"] == profile


@pytest.mark.parametrize(
    ("mutation", "reason"),
    [
        ("missing_parameters", "synthetic_manifest_invalid"),
        ("bad_schema", "synthetic_manifest_schema_unsupported"),
        ("seed_mismatch", "synthetic_manifest_inconsistent"),
        ("dimension_mismatch", "synthetic_manifest_inconsistent"),
    ],
)
def test_manifest_disclosure_authorities_fail_closed(
    isolated_application_environment, monkeypatch, mutation, reason,
):
    _, analysis, _, report, report_manifest, _ = _authorities(isolated_application_environment)
    module = _patch_report_verifier(monkeypatch, report_manifest)
    if mutation == "missing_parameters":
        (isolated_application_environment / "synthetic_report_fixture_parameters.json").unlink()
    elif mutation == "bad_schema":
        path = isolated_application_environment / "synthetic_report_fixture_parameters.json"
        value = json.loads(path.read_text(encoding="utf-8"))
        value["schema_version"] = "unsupported"
        _write_json(path, value)
    elif mutation == "seed_mismatch":
        path = isolated_application_environment / "known_truth.json"
        value = json.loads(path.read_text(encoding="utf-8"))
        value["seed"] += 1
        _write_json(path, value)
    else:
        path = isolated_application_environment / "analysis_input" / "analysis_input_manifest.json"
        value = json.loads(path.read_text(encoding="utf-8"))
        value["epoch_count"] = 1
        _write_json(path, value)
    with pytest.raises(module.SyntheticValidationReportError) as caught:
        module.build_synthetic_preamble_data(isolated_application_environment, report, analysis)
    assert caught.value.code == reason


def test_wrapper_preserves_exact_ordinary_body_figures_and_firewall(
    isolated_application_environment, monkeypatch,
):
    _, analysis, _, report, report_manifest, ordinary = _authorities(
        isolated_application_environment
    )
    module = _patch_report_verifier(monkeypatch, report_manifest)
    result = module.generate_synthetic_validation_report(
        isolated_application_environment,
        report,
        analysis,
        generated_at="2026-08-13T12:00:00+00:00",
    )
    manifest = json.loads(Path(result["manifest"]).read_text(encoding="utf-8"))
    assert manifest["ordinary_report_body"]["analysis_rerun"] is False
    assert manifest["ordinary_report_body"]["report_id"] == report.name
    assert manifest["source_type"] == "synthetic_report_fixture"
    assert manifest["purpose"] == "PIPELINE_TEST"
    assert manifest["scientific_authority"] is False
    assert manifest["main_slot_effect"] == "none"
    assert manifest["production_eligible"] is False
    assert manifest["technical_validation_eligible"] is False
    assert Path(result["path"]).parent == isolated_application_environment.resolve()
    assert not (isolated_application_environment / "workspace" / "accepted_attempts.json").exists()
    assert not (isolated_application_environment / "workspace" / "study_state.json").exists()
    assert not (isolated_application_environment / "workspace" / "technical_validation").exists()

    synthetic = {
        "html": Path(result["html"]).read_text(encoding="utf-8"),
        "markdown": Path(result["markdown"]).read_text(encoding="utf-8"),
        "tex": Path(result["tex"]).read_text(encoding="utf-8"),
    }
    for format_name in ordinary:
        assert module.remove_synthetic_preamble(synthetic[format_name], format_name) == ordinary[
            format_name
        ]
    assert "% REPORT-MARKING:pipeline_test_non_scientific_v1:COVER" in synthetic["tex"]
    html_positions = [synthetic["html"].index(f'id="{section_id}"') for section_id in SECTION_IDS]
    assert html_positions == sorted(html_positions) and len(html_positions) == 9
    assert synthetic["html"].index("SYNTHETIC SOFTWARE VALIDATION REPORT") < html_positions[0]
    for phrase in (
        "SYNTHETIC SOFTWARE VALIDATION REPORT",
        "MATHEMATICALLY GENERATED DATA",
        "NOT EMPIRICAL EEG",
        "no participant EEG data",
        "not scientific evidence",
        "does not replace the final full raw synthetic campaign",
    ):
        assert phrase.casefold() in synthetic["html"].casefold()
        assert phrase.casefold() in synthetic["markdown"].casefold()
        tex_normalized = synthetic["tex"].replace(r"\allowbreak{}", "")
        assert phrase.replace(" ", "").casefold() in tex_normalized.replace("\\ ", "").replace(" ", "").casefold()
    for figure_id in (
        "primary_run_level_effects_sd",
        "primary_run_level_effects_wireless",
        "wireless_epoch_frequency_heatmap",
        "sd_epoch_frequency_heatmap",
        "mains_frequency_retained_epochs",
    ):
        copied = Path(result["path"]) / "figures" / f"{figure_id}.svg"
        source = report / "figures" / f"{figure_id}.svg"
        assert copied.read_bytes() == source.read_bytes()
        assert figure_id in synthetic["html"]
    report_outputs = [
        item for item in manifest["output_files"]
        if item["role"].startswith("synthetic_validation_report_")
    ]
    assert all(item["preamble_contribution_bytes"] > 0 for item in report_outputs)
    summary_outputs = [
        item for item in manifest["output_files"]
        if item["role"] == "synthetic_validation_technical_summary_markdown"
    ]
    assert len(summary_outputs) == 1
    technical = Path(result["technical_summary"])
    assert technical.name == "technical_summary.md"
    technical_text = technical.read_text(encoding="utf-8")
    assert "SYNTHETIC / PIPELINE TEST" in technical_text
    assert "analysis_manifest.json" in technical_text
    assert "Source sets and important artifacts" in technical_text
    assert not (Path(result["path"]) / "technical_summary.html").exists()
    assert not (Path(result["path"]) / "technical_summary.tex").exists()
    assert Path(result["report_summary"]).read_bytes() == (
        report / "report_summary.v4.json"
    ).read_bytes()
    assert result["preamble_contribution_bytes"] < 500_000


def test_deterministic_preamble_and_ordinary_renderer_non_regression(
    isolated_application_environment, monkeypatch,
):
    _, analysis, _, report, report_manifest, ordinary = _authorities(
        isolated_application_environment
    )
    module = _patch_report_verifier(monkeypatch, report_manifest)
    first = module.build_synthetic_preamble_data(
        isolated_application_environment,
        report,
        analysis,
        generated_at="2026-08-13T12:00:00+00:00",
    )
    second = module.build_synthetic_preamble_data(
        isolated_application_environment,
        report,
        analysis,
        generated_at="2026-08-13T12:00:00+00:00",
    )
    assert module.render_synthetic_preamble_html(first) == module.render_synthetic_preamble_html(second)
    assert module.render_synthetic_preamble_markdown(first) == module.render_synthetic_preamble_markdown(second)
    assert module.render_synthetic_preamble_tex(first) == module.render_synthetic_preamble_tex(second)
    for text in ordinary.values():
        assert "SYNTHETIC SOFTWARE VALIDATION REPORT" not in text
        assert "Independent Generator Parameters" not in text
        assert "Software Path Coverage" not in text
    assert (report / "report.html").read_text(encoding="utf-8") == ordinary["html"]
    assert (report / "report.md").read_text(encoding="utf-8") == ordinary["markdown"]
    assert (report / "report.tex").read_text(encoding="utf-8") == ordinary["tex"]
