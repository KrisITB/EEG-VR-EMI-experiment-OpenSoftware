"""Reader-facing labelling of the LMM as exploratory/additional.

Recorded decision D-05 (human researcher, 2026-09-05, category 1): the epoch-level
linear mixed model is an exploratory/additional analysis, kept in the report, not the
main analysis, and it produces no `rejected` decision flags.
"""

from __future__ import annotations

from eeg.reports import results_summary, scientific_report


def _diagnostics(model_count: int, complete_model_count: int) -> dict:
    return {
        "model_count": model_count,
        "complete_model_count": complete_model_count,
        "warning_count": 0,
        "flagged_models": [],
    }


def _decision_counts(not_evaluable: int = 0) -> dict:
    return {
        "Reject H0": 12 - not_evaluable,
        "Fail to reject H0": 0,
        "Not evaluable": not_evaluable,
    }


def test_exploratory_label_is_declared_once() -> None:
    assert results_summary.LMM_EXPLORATORY_LABEL == (
        "exploratory / additional — not the main analysis"
    )
    assert "exploratory" in results_summary.LMM_EXPLORATORY_SENTENCE.casefold()
    assert "additional" in results_summary.LMM_EXPLORATORY_SENTENCE.casefold()
    assert "not the main analysis" in (
        results_summary.LMM_EXPLORATORY_SENTENCE.casefold()
    )


def test_every_lmm_status_paragraph_leads_with_the_exploratory_label() -> None:
    cases = (
        (_diagnostics(12, 0), _decision_counts()),
        (_diagnostics(12, 8), _decision_counts()),
        (_diagnostics(12, 12), _decision_counts()),
        (_diagnostics(12, 8), _decision_counts(not_evaluable=3)),
        (_diagnostics(0, 0), _decision_counts()),
    )
    for diagnostics, decision_counts in cases:
        paragraph = results_summary._lmm_status_paragraph(
            diagnostics, decision_counts
        )
        assert paragraph.startswith(results_summary.LMM_EXPLORATORY_SENTENCE)
        assert "exploratory" in paragraph.casefold()


def test_lmm_table_title_marks_the_analysis_as_exploratory() -> None:
    assert results_summary.LMM_TABLE_TITLE == (
        "Mixed-model component summary "
        f"({results_summary.LMM_EXPLORATORY_LABEL})"
    )


def mixed_model_exploratory_subsection_blocks() -> list[dict]:
    return [
        block
        for section in scientific_report.SECTIONS
        for block in (section.get("subsections") or [])
    ]


def test_method_section_headings_say_exploratory_not_confirmatory() -> None:
    from eeg.reports.primary_results_text import mixed_model_exploratory_subsection

    headings = []
    # The robustness section's one mixed-model subsection comes from the exploratory-subsection
    # engine (item 2.6, PM first review: the fixed duplicate was removed).
    for block in [*mixed_model_exploratory_subsection_blocks(), mixed_model_exploratory_subsection()]:
        title = str(block.get("title") or "")
        if "mixed model" in title.casefold() or "mixed-model" in title.casefold():
            headings.append((title, " ".join(block.get("paragraphs") or [])))
    assert headings, "no mixed-model method subsection was found"
    for title, prose in headings:
        assert "exploratory" in title.casefold()
        assert "exploratory" in prose.casefold()
        assert "additional" in prose.casefold()
        assert "no reject" in prose.casefold() or "no decision" in prose.casefold()


def test_report_describes_the_per_recording_model_not_the_two_recording_one() -> None:
    from eeg.reports import primary_results_text, report_text

    plain = scientific_report.EQUATIONS["lmm_sensitivity"]["plain"]
    assert "Run:Epoch" not in plain and "Stream" not in plain
    assert "(1 | Run)" in plain and "each recording separately" in plain
    texts = " ".join(
        p for sec in report_text.APPENDIX_A_SUBSECTIONS for p in sec.get("paragraphs", [])
        if isinstance(p, str)
    ) + " " + repr(vars(primary_results_text))
    assert "refresh rate and their interaction" not in texts
    assert "random intercepts for Run and slice" not in texts
    assert "fitted separately on each recording" in texts
    assert "cannot be told apart from the residual" in texts
    paragraph = results_summary._lmm_status_paragraph(_diagnostics(12, 0), _decision_counts())
    assert "none converged" not in paragraph
    # F6 (D-94): the count stays; a failure is not described as a property of the data.
    assert "None of the 12" in paragraph and "24 fits" in paragraph
    assert "exact reason for each fit" in paragraph
    assert "non-positive-definite Hessian" not in paragraph
    assert "property of the data" not in paragraph
