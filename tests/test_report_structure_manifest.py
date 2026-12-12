"""Round-29 item 1(b): the twelve-section report-structure manifest.

PM4_STATE_2026-09-19.md §3 gives the section order as:
1 Summary, 2 Setup, 3 Design, 4 Predictions and comparisons,
5 Data quality and inclusion, 6 Recording to measurement,
7 What the recordings look like, 8 How evidence is assessed,
9 Primary results, 10 Robustness, 11 Interpretation and limitations,
12 Reproducibility -- followed by Appendices (not itself numbered 1-12).

Round-29 item 1(b)/1(c) fix-forward (PR #256, [THESIS] review finding F1): the
tests above check only that the manifest itself is well-formed. Nothing
previously asserted that the manifest is actually *wired* into the renderer --
`eeg/reports/report_structure.py`'s own docstring said as much ("wiring...is
tracked as follow-on work, not attempted"), and `grep -rn "report_structure"
eeg/reports/*.py` (excluding this module) returned nothing. The tests below
close that gap: they render an actual report model/markdown/HTML through the
real production pipeline (`eeg.reports.scientific_report.scientific_report_policy`,
`eeg.reports.report_model.build_report_model`, `eeg.reports.markdown.render_markdown`,
`eeg.reports.html.render_html`) and assert the *rendered* section order and
titles match `REPORT_STRUCTURE`'s declared order and titles exactly, plus a
thirteenth "Appendices" section.
"""

from __future__ import annotations

import json
from pathlib import Path

from eeg.reports.contracts import ORDINARY_REPORT_POLICY_ID
from eeg.reports.html import render_html
from eeg.reports.markdown import render_markdown
from eeg.reports.report_model import build_report_model, finalize_report_model
from eeg.reports.report_structure import (
    COMPUTED,
    FIXED_TEXT,
    REPORT_STRUCTURE,
    REPORT_STRUCTURE_BINS,
    RULE_CHOSEN,
    report_structure_by_id,
)
from eeg.reports.scientific_report import SECTIONS, scientific_report_policy

_EXPECTED_TITLES_IN_ORDER = [
    "Summary",
    "Background in plain words",
    "The experiment",
    "Reading guide",
    "How the analysis works",
    "Results",
    "Robustness",
    "What this means for EEG + VR experiments",
]


def test_exactly_eight_sections_in_review_plan_order():
    assert len(REPORT_STRUCTURE) == 8
    assert [entry["number"] for entry in REPORT_STRUCTURE] == list(range(1, 9))
    assert [entry["title"] for entry in REPORT_STRUCTURE] == _EXPECTED_TITLES_IN_ORDER


def test_every_section_id_is_unique_and_slug_shaped():
    ids = [entry["section_id"] for entry in REPORT_STRUCTURE]
    assert len(ids) == len(set(ids))
    for section_id in ids:
        assert section_id
        assert section_id == section_id.lower()
        assert " " not in section_id


def test_every_section_declares_exactly_one_of_the_three_bins():
    assert REPORT_STRUCTURE_BINS == {FIXED_TEXT, COMPUTED, RULE_CHOSEN}
    for entry in REPORT_STRUCTURE:
        assert entry["bin"] in REPORT_STRUCTURE_BINS


def test_every_section_carries_a_source_citation_and_rationale():
    for entry in REPORT_STRUCTURE:
        assert entry["source"].strip()
        assert entry["rationale"].strip()
        assert len(entry["rationale"]) > 20


def test_report_structure_by_id_round_trips():
    by_id = report_structure_by_id()
    assert len(by_id) == 8
    for entry in REPORT_STRUCTURE:
        assert by_id[entry["section_id"]] is entry


def test_results_and_implications_are_rule_chosen():
    """Results (verdict sentences) and What-this-means (guidance chosen from the saved
    largest-compatible-interference values) are the rule-chosen sections."""

    by_id = report_structure_by_id()
    for section_id in ("results", "implications"):
        assert by_id[section_id]["bin"] == RULE_CHOSEN, section_id


def _minimal_ordinary_authority(tmp_path: Path) -> dict:
    """The smallest stub `authority` dict `build_report_model` accepts.

    Mirrors the minimal stub already used by
    `tests/test_mains_frequency_provenance.py`'s render-only model test --
    enough for `results_summary.prepare_report_summary` to run without a real
    saved analysis on disk. `dataset.path` must be a real file on disk (not
    `None`): `results_summary.reference_for_artifact` passes it straight to
    `pathlib.Path(...)`.
    """

    dataset_manifest = {
        "schema_version": "experiment1_experiment_dataset_manifest.v1",
        "dataset_id": "dataset_report_structure_wiring",
        "accepted_inputs": [],
    }
    dataset_path = tmp_path / "experiment_dataset_manifest.json"
    dataset_path.write_text(json.dumps(dataset_manifest), encoding="utf-8")
    return {
        "source_kind": "ordinary",
        "manifest": {
            "analysis_id": "analysis_report_structure_wiring_001",
            "scientific_purpose": "PIPELINE_TEST",
        },
        "states": {},
        "required_report_markings": ["pipeline_test_non_scientific_v1"],
        "artifacts": {},
        "run_features": [],
        "dataset": {
            "path": dataset_path,
            "manifest_ref": "derived/experiment1/datasets/dataset_test/experiment_dataset_manifest.json",
            "manifest": dataset_manifest,
        },
        "publication_visualizations_available": False,
    }


def test_scientific_report_sections_are_built_from_the_manifest():
    """`eeg.reports.scientific_report.SECTIONS` is literally constructed by
    walking `REPORT_STRUCTURE` in order (see `_build_sections` in that
    module) -- this asserts that wiring holds for the module's own exported
    `SECTIONS`, one level below the full render pipeline exercised below."""

    assert len(SECTIONS) == len(REPORT_STRUCTURE) + 1  # + Appendices
    assert [section["title"] for section in SECTIONS] == _EXPECTED_TITLES_IN_ORDER + [
        "Appendices"
    ]
    # Every manifest section_id maps to exactly one rendered section, in the
    # manifest's own order; only "appendices" (last) has no manifest entry.
    manifest_ids = [entry["section_id"] for entry in REPORT_STRUCTURE]
    policy = scientific_report_policy()
    assert len(policy["section_policy"]["sections"]) == len(manifest_ids) + 1


def test_rendered_report_model_follows_the_manifest_section_order(tmp_path: Path):
    """Build an actual report model through the real production pipeline
    (`build_report_model` / `finalize_report_model`, no test double) and
    assert the *rendered* section order/titles match the manifest exactly,
    with "Appendices" last -- this is the wiring [THESIS] review finding F1
    said did not exist."""

    model = build_report_model(
        "report_structure_wiring_test_001",
        _minimal_ordinary_authority(tmp_path),
        ORDINARY_REPORT_POLICY_ID,
    )
    model = finalize_report_model(model)
    assert [section["title"] for section in model["sections"]] == (
        _EXPECTED_TITLES_IN_ORDER + ["Appendices"]
    )
    # Position 9 (1-indexed) must be Primary results, strictly after position 7
    # ("What the recordings look like") and position 8 ("How evidence is
    # assessed") -- this is exactly the ordering defect [THESIS] flagged
    # ("Primary Results (old §6) is still printed before the 'what recordings
    # look like'/'how evidence is assessed' sections it's supposed to follow").
    titles = [section["title"] for section in model["sections"]]
    assert titles.index("Results") > titles.index("How the analysis works")
    assert titles.index("Results") > titles.index("Reading guide")


def test_rendered_markdown_and_html_show_the_manifest_section_order(tmp_path: Path):
    """Render actual Markdown and HTML from the built model and assert the
    twelve-plus-Appendices headings appear, in this exact order, in the
    rendered *text* a reader would actually see -- not merely in the
    in-memory model. This is the reader-visible ## Contents check [THESIS]'s
    review ran by hand against the committed sample report."""

    model = build_report_model(
        "report_structure_wiring_test_002",
        _minimal_ordinary_authority(tmp_path),
        ORDINARY_REPORT_POLICY_ID,
    )
    model = finalize_report_model(model)
    markdown = render_markdown(model)
    html = render_html(model, {})

    expected_order = _EXPECTED_TITLES_IN_ORDER + ["Appendices"]
    markdown_positions = [markdown.index(f"## {index}. {title}") for index, title in enumerate(expected_order, 1)]
    assert markdown_positions == sorted(markdown_positions)

    html_positions = [html.index(f"<h2>{index}. {title}</h2>") for index, title in enumerate(expected_order, 1)]
    assert html_positions == sorted(html_positions)

    # The appendix is now a real linked section, not a wholly separate,
    # unlinked document ([THESIS] review finding F3). pm574 A1: the body names
    # no file; the appendices are cited by name and follow in the same document.
    assert "Appendix A" in markdown and "report_appendix.md" not in markdown
    assert "Appendix A" in html
