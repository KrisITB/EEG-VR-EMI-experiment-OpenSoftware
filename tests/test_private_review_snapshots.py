from __future__ import annotations

import json
from pathlib import Path

import pytest

from eeg.reports.contracts import ReportError
from eeg.reports.private_review import publish_private_review_snapshots


def _source_report(root: Path, label: str) -> Path:
    root.mkdir(parents=True)
    for name in (
        "report.pdf",
        "report.tex",
        "report.html",
        "report.md",
        "report_appendix.pdf",
        "report_appendix.tex",
        "report_appendix.html",
        "report_appendix.md",
        "report_manifest.json",
        "report_summary.v4.json",
        "technical_summary.md",
        "decision_index.html",
        "decision_index.md",
    ):
        (root / name).write_bytes((label + ":" + name).encode("utf-8"))
    # D-75: a current report's manifest says so; the decision index is then required.
    (root / "report_manifest.json").write_text(
        json.dumps({"software": {"software_version": "experiment1-current-method-report-v7-d75"}}),
        encoding="utf-8",
    )
    (root / "figures").mkdir()
    (root / "figures" / "primary.svg").write_text("<svg/>", encoding="utf-8")
    (root / "figures_pdf").mkdir()
    (root / "figures_pdf" / "primary.pdf").write_bytes(b"pdf")
    (root / "appendix_figures").mkdir()
    (root / "appendix_figures" / "diagnostic.svg").write_text("<svg/>", encoding="utf-8")
    (root / "appendix_figures_pdf").mkdir()
    (root / "appendix_figures_pdf" / "diagnostic.pdf").write_bytes(b"pdf")
    return root


def test_private_review_publisher_rotates_exactly_two_allowlisted_generations(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    review_root = tmp_path / "private_review_examples"
    legacy = review_root / "synthetic_report_current"
    legacy.mkdir(parents=True)
    (legacy / "legacy.txt").write_text("previous generation", encoding="utf-8")
    scenarios = {
        name: _source_report(tmp_path / "sources" / name, name)
        for name in ("mixed", "strong_positive", "global_null", "primary_valid_lmm_not_evaluable")
    }
    monkeypatch.setattr(
        "eeg.reports.private_review._validate_scenario",
        lambda name, root: {
            "scenario": name,
            "new_report_id": root.name,
            "source_analysis_id": "analysis_20260815_001",
            "purpose": "PIPELINE_TEST",
            "positive_decisions": {"mixed": 5, "strong_positive": 12, "global_null": 0, "primary_valid_lmm_not_evaluable": 5}[name],
            "negative_decisions": {"mixed": 7, "strong_positive": 0, "global_null": 12, "primary_valid_lmm_not_evaluable": 7}[name],
            "expected_primary_counts": {
                "reject_h0": {"mixed": 5, "strong_positive": 12, "global_null": 0, "primary_valid_lmm_not_evaluable": 5}[name],
                "fail_to_reject_h0": {"mixed": 7, "strong_positive": 0, "global_null": 12, "primary_valid_lmm_not_evaluable": 7}[name],
                "not_evaluable": 0,
            },
            "pdf_page_count": 14,
        },
    )

    result = publish_private_review_snapshots(
        review_root,
        scenarios,
        development_source_commit="a" * 40,
    )

    assert result["generation_count"] == 2
    assert (review_root / "synthetic_report_previous/legacy.txt").read_text(encoding="utf-8") == "previous generation"
    current = review_root / "synthetic_report_current"
    assert {path.name for path in current.iterdir()} == {
        "mixed",
        "strong_positive",
        "global_null",
        "primary_valid_lmm_not_evaluable",
        "review_manifest.json",
    }
    assert not any(path.name.startswith(".tmp-") for path in review_root.iterdir())
    manifest = json.loads((current / "review_manifest.json").read_text(encoding="utf-8"))
    assert manifest["scientific_authority"] is False
    assert manifest["production_eligible"] is False
    assert manifest["technical_validation_eligible"] is False
    assert manifest["main_slot_effect"] == "none"
    assert manifest["human_readability_approval"] == "pending"
    assert manifest["development_source_commit"] == "a" * 40
    by_scenario = {item["scenario"]: item for item in manifest["scenarios"]}
    assert by_scenario["primary_valid_lmm_not_evaluable"]["expected_primary_counts"] == {
        "reject_h0": 5,
        "fail_to_reject_h0": 7,
        "not_evaluable": 0,
    }
    assert by_scenario["primary_valid_lmm_not_evaluable"]["pdf_page_count"] >= 1
    for scenario in scenarios:
        copied = current / scenario
        assert not (copied / "unexpected.bin").exists()
        assert (copied / "report.pdf").is_file()
        assert (copied / "report_appendix.pdf").is_file()
        assert (copied / "figures/primary.svg").is_file()
        assert (copied / "figures_pdf/primary.pdf").is_file()

    refreshed = publish_private_review_snapshots(
        review_root,
        scenarios,
        development_source_commit="a" * 40,
    )
    assert refreshed["generation_count"] == 2
    assert (review_root / "synthetic_report_previous/legacy.txt").read_text(
        encoding="utf-8"
    ) == "previous generation"


def test_private_review_publisher_rejects_unsupported_or_linked_source_entries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    sources = {
        name: _source_report(tmp_path / name, name)
        for name in ("mixed", "strong_positive", "global_null", "primary_valid_lmm_not_evaluable")
    }
    (sources["mixed"] / "raw_data.bin").write_bytes(b"not allowlisted")
    monkeypatch.setattr(
        "eeg.reports.private_review._validate_scenario",
        lambda name, root: {"scenario": name},
    )
    with pytest.raises(ReportError, match="unsupported"):
        publish_private_review_snapshots(
            tmp_path / "review",
            sources,
            development_source_commit="b" * 40,
        )
    (sources["mixed"] / "raw_data.bin").unlink()
    monkeypatch.setattr(
        "eeg.reports.private_review._is_reparse",
        lambda path: path.name == "primary.svg",
    )
    with pytest.raises(ReportError, match="link or reparse"):
        publish_private_review_snapshots(
            tmp_path / "review",
            sources,
            development_source_commit="b" * 40,
        )
