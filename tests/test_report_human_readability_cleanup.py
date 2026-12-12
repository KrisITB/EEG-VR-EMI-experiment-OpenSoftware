from __future__ import annotations

import json
import os
import re
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[1]
CURRENT = Path(
    os.environ.get(
        "EXPERIMENT1_REPORT_REVIEW_ROOT",
        str(ROOT / "private_review_examples" / "synthetic_report_v7_candidate"),
    )
)

# private_review_examples/ was removed from main-testing (round-17 PM item 4, human researcher
# decision): 2,597,607 lines / 841 generated review artefacts, not source, not needed to run or
# reproduce. Its history is preserved on branch archive/private-review-examples @
# d1730c1ee719c4fbf554ebb44ea64ca9367375bd. Every test in this file except the last one reads fixed
# content from that folder via CURRENT; set EXPERIMENT1_REPORT_REVIEW_ROOT to a local checkout of
# that branch's private_review_examples/ to run them.
_requires_review_root = pytest.mark.skipif(
    not CURRENT.exists(),
    reason=(
        "private_review_examples removed from main-testing (round-17 item 4); archived on branch "
        "archive/private-review-examples @ d1730c1ee719c4fbf554ebb44ea64ca9367375bd — set "
        "EXPERIMENT1_REPORT_REVIEW_ROOT to a local checkout of that branch to run this test"
    ),
)


def _root(scenario: str) -> Path:
    return CURRENT / scenario


def _summary(scenario: str = "mixed") -> dict:
    return json.loads((_root(scenario) / "report_summary.v4.json").read_text(encoding="utf-8"))


def _tables(summary: dict) -> list[dict]:
    return [table for tables in summary["tables"].values() for table in tables] + list(
        summary.get("appendix_only_tables", [])
    )


def _table(summary: dict, table_id: str) -> dict:
    return next(table for table in _tables(summary) if table["table_id"] == table_id)


@_requires_review_root
def test_component_table_uses_reader_labels_and_correct_folded_coordinates() -> None:
    table = _table(_summary(), "coordinate-registry")
    assert table["columns"] == [
        "Refresh condition",
        "Harmonic order",
        "Physical component",
        "Wireless recorded coordinate",
        "SD-card recorded coordinate",
        "Control condition(s)",
    ]
    assert [(row[0], row[1]) for row in table["rows"]] == [
        (f"{refresh} Hz", label)
        for refresh in (72, 80, 90, 120)
        for label in ("Fundamental", "Second harmonic", "Third harmonic")
    ]
    assert table["rows"][1] == ["72 Hz", "Second harmonic", "144 Hz", "19 Hz", "106 Hz", "80 Hz"]


@_requires_review_root
def test_coordinate_figures_show_one_saved_target_in_reader_order() -> None:
    labels = ("Fundamental", "Second harmonic", "Third harmonic")
    for pathway, recorded in (
        ("wireless", ((53, 19, 34), (45, 35, 10), (35, 55, 20), (5, 10, 15))),
        ("sd", ((72, 106, 34), (80, 90, 10), (90, 70, 20), (120, 10, 110))),
    ):
        svg = (_root("mixed") / "figures" / f"{pathway}_target_control_coordinates.svg").read_text(encoding="utf-8")
        expected = [
            f"{refresh} Hz · {label} · {refresh * (index + 1)} → {recorded[row][index]} Hz"
            for row, refresh in enumerate((72, 80, 90, 120))
            for index, label in enumerate(labels)
        ]
        positions = [svg.index(label) for label in expected]
        assert positions == sorted(positions)
        assert svg.count('data-symbol="target"') == 12
        assert "control-cross" not in svg


@_requires_review_root
def test_redundant_control_and_key_result_tables_are_removed() -> None:
    summary = _summary()
    ids = {table["table_id"] for table in _tables(summary)}
    assert "control-condition-matrix" not in ids
    assert "key-results" not in ids
    primary = _table(summary, "primary-contrasts")
    assert len(primary["rows"]) == 24
    assert primary["columns"][-4:] == [
        "One-sided p-value",
        "Joint p-value",
        "Holm-adjusted joint p-value",
        "Decision",
    ]


@_requires_review_root
def test_methods_use_plain_explanations_and_semantic_math() -> None:
    markdown = (_root("mixed") / "report.md").read_text(encoding="utf-8")
    html = (_root("mixed") / "report.html").read_text(encoding="utf-8")
    tex = (_root("mixed") / "report.tex").read_text(encoding="utf-8")
    for phrase in (
        "every other refresh setting begins as a possible control",
        "1-Hz centre-to-centre distance",
        "r identifies the Run, s the recording path, c the target component",
        "the primary alternative is directional",
        "the joint p-value is the larger of the SD-card and wireless p-values",
        "linear mixed-effects model",
        "restricted maximum likelihood",
        "sensitivity analysis only",
    ):
        assert phrase in markdown
    assert r"$D_{r,s,c}" in markdown
    assert r"\bar{D}" in markdown
    assert "<math " in html and "<msqrt><mi>n</mi></msqrt>" in html
    assert r"t=\frac{\bar{D}}{s_D/\sqrt{n}}" in tex and "n=12" in tex and "df=11" in tex


@_requires_review_root
def test_lmm_failure_fixture_keeps_primary_status_unambiguous() -> None:
    markdown = (_root("primary_valid_lmm_not_evaluable") / "report.md").read_text(encoding="utf-8")
    assert "All 12 LMM sensitivity fits were non-evaluable" in markdown
    assert "does not alter the valid Run-level primary decisions" in markdown
    assert "synthetic_lmm_sensitivity_not_evaluable" in markdown


@_requires_review_root
def test_processing_and_path_specific_frequency_presentations_are_explicit() -> None:
    summary = _summary()
    markdown = (_root("mixed") / "report.md").read_text(encoding="utf-8")
    processing = _table(summary, "processing-effect-comparison")
    assert len(processing["rows"]) == 24
    assert processing["columns"][3:] == [
        "Raw descriptive difference (dB)",
        "Primary standard-clean difference (dB)",
        "No-notch sensitivity difference (dB)",
        "BrainFlow sensitivity difference (dB)",
    ]
    assert "do not contain paired raw and primary-filtered spectral arrays" in markdown
    assert "Wireless is displayed from 0 to 62.5 Hz and SD-card from 0 to 125 Hz" in markdown
    assert "saved 0–65-Hz zoom" in markdown


@_requires_review_root
def test_reader_facing_terminology_and_tex_breaks_are_clean() -> None:
    markdown = (_root("mixed") / "report.md").read_text(encoding="utf-8")
    tex = (_root("mixed") / "report.tex").read_text(encoding="utf-8")
    main_before_reproducibility = markdown.split("## 11. Reproducibility", 1)[0]
    main_before_reproducibility = re.sub(r"\(#primary-h1-h3-results\)", "", main_before_reproducibility)
    assert not re.search(r"\bH[123]\b", main_before_reproducibility)
    assert "frozen controls" not in main_before_reproducibility
    assert "historical wet-scalp" not in main_before_reproducibility
    assert "FINAL_EMPIRICAL_REPORT must project" not in main_before_reproducibility
    assert re.findall(r"[A-Za-z]\\allowbreak\{\}[A-Za-z]", tex) == []


@_requires_review_root
def test_v7_inventory_and_report_markings_are_complete() -> None:
    summary = _summary()
    manifest = json.loads((_root("mixed") / "report_manifest.json").read_text(encoding="utf-8"))
    assert summary["presentation_inventory"]["main_table_count"] == 19
    assert summary["presentation_inventory"]["main_figure_count"] == 14
    assert manifest["report_configuration"]["report_config_id"].endswith(".v7")
    assert manifest["renderer"]["renderer_id"].endswith(".v7")
    assert manifest["pdf"]["status"] == "complete"
    html = (_root("mixed") / "report.html").read_text(encoding="utf-8")
    assert "PIPELINE TEST — SYNTHETIC / NON-SCIENTIFIC DATA" in html


def test_chromium_warning_uses_the_reserved_header_margin() -> None:
    from eeg.reports.templates import REPORT_CSS

    script = (ROOT / "eeg" / "reports" / "html_to_pdf.js").read_text(encoding="utf-8")
    assert "printWarningText" in script
    assert "headerTemplate" in script
    assert "escapeHtml(diagnostics.printWarningText)" in script
    assert ".print-warning{display:none!important}" in REPORT_CSS
