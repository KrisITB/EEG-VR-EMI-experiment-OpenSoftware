"""Regression test for the appendix figure-numbering defect found in Dry Run 2.

`build_appendix_model` used to number figures by `technical_charts`' own build
(insertion) order rather than by the order the renderers actually place them
(one contiguous block per appendix section, in section-rendering order).
`technical_charts` interleaves sections: build_publication_figure_charts
contributes a handful of appendix-d chart-ids first, then
build_appendix_figure_charts contributes appendix-b (run-level diagnostics),
then appendix-c (sensitivity/influence), then more appendix-d (cluster/FDR map)
figures. Numbering by simple insertion order therefore produced a
non-sequential `<strong>Figure N.` sequence in the rendered HTML/Markdown/TeX
once every diagnostic/map figure was present -- exactly what happened on Dry
Run 2's 24/24-run campaign, where `report_publication_failure` /
"HTML figure numbering is inconsistent" was raised by
`eeg.reports.validation.validate_generated_text`.

This is a report-generation correctness fix only: no figure's scientific
content, caption, or inclusion changes -- only the number/order in which
already-selected appendix figures are presented.
"""

from __future__ import annotations

import re

from eeg.reports.appendix import build_appendix_model
from eeg.reports.contracts import ORDINARY_REPORT_POLICY_ID
from eeg.reports.html import render_html
from eeg.reports.markdown import render_markdown


def _caption(title: str) -> dict:
    return {
        "title": title,
        "method": "Synthetic test method.",
        "scope": "Synthetic test scope.",
        "units": "Synthetic units.",
        "stream_condition": "Synthetic condition.",
        "limitation": "Synthetic limitation.",
    }


def _chart(chart_id: str, section_id: str) -> dict:
    return {
        "chart_id": chart_id,
        "section_id": section_id,
        "caption": _caption(chart_id),
        "scientific_role": "SUPPLEMENTARY_TECHNICAL",
    }


def _minimal_main_model() -> dict:
    return {
        "report_id": "report_test_001",
        "policy_trace": {"report_policy_id": ORDINARY_REPORT_POLICY_ID},
        "sections": [],
        "analysis_reference": {},
        "markings": [],
        "scientific_purpose": "PIPELINE_TEST",
        "dataset_id": None,
        "report_finality": {},
    }


def _interleaved_technical_charts() -> list[dict]:
    """Reproduce the exact build order that caused the Dry Run 2 failure:

    a few appendix-d chart-ids from `build_publication_figure_charts`, then
    appendix-b diagnostics, then appendix-c influence/sensitivity, then more
    appendix-d cluster/FDR map figures from `build_appendix_figure_charts` --
    section D's own figures split across two disjoint insertion positions.
    """

    return [
        *[_chart(f"publication_technical_{i}", "appendix-a-full-methods") for i in range(2)],
        *[_chart(f"diagnostic_{i}", "appendix-a-full-methods") for i in range(4)],
        *[_chart(f"influence_{i}", "appendix-a-full-methods") for i in range(3)],
        *[_chart(f"cluster_fdr_map_{i}", "appendix-a-full-methods") for i in range(3)],
    ]


def _figure_numbers_in_document_order(html: str) -> list[int]:
    return [int(value) for value in re.findall(r"<strong>Figure (\d+)\.", html)]


def test_appendix_figure_numbers_are_sequential_across_interleaved_sections() -> None:
    main_model = _minimal_main_model()
    technical_charts = _interleaved_technical_charts()

    appendix_model = build_appendix_model(main_model, {}, technical_charts)

    figure_inventory = appendix_model["presentation"]["figure_inventory"]
    assert len(figure_inventory) == len(technical_charts)

    # The inventory's own "number" field must already be 1..N in ascending order
    # once sorted by rendering position (section order, then within-section order).
    assert sorted(item["number"] for item in figure_inventory) == list(
        range(1, len(figure_inventory) + 1)
    )

    inline_svgs = {chart["chart_id"]: "<svg></svg>" for chart in technical_charts}
    html = render_html(appendix_model, inline_svgs)
    numbers_in_order = _figure_numbers_in_document_order(html)

    # This is exactly the check eeg.reports.validation.validate_generated_text
    # applies to report.html: sequential from 1 with no gaps, repeats, or
    # out-of-order values.
    assert numbers_in_order == list(range(1, len(numbers_in_order) + 1))

    markdown = render_markdown(appendix_model)
    markdown_numbers = [
        int(value) for value in re.findall(r"\*\*Figure (\d+)\.", markdown)
    ]
    assert markdown_numbers == numbers_in_order

    # Section D's figures (both build positions) must appear contiguously,
    # after sections B and C, matching APPENDIX_SECTIONS' declared order.
    section_ids_in_order = [
        item["section_id"]
        for item in sorted(figure_inventory, key=lambda item: item["number"])
    ]
    assert section_ids_in_order == [
        "appendix-a-full-methods",
        "appendix-a-full-methods",
        "appendix-a-full-methods",
        "appendix-a-full-methods",
        "appendix-a-full-methods",
        "appendix-a-full-methods",
        "appendix-a-full-methods",
        "appendix-a-full-methods",
        "appendix-a-full-methods",
        "appendix-a-full-methods",
        "appendix-a-full-methods",
        "appendix-a-full-methods",
    ]
