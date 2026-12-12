"""Eight-section results-report structure manifest (Stage B rewrite).

Authority: ``docs/reports/REPORT_REVIEW_PLAN_2026-10-29.md`` ("Report structure"),
agreed by the operator. The main text has eight sections
the appendices A to D (full methods, decision index, glossary, data accounting
and provenance) are generated beside it as the companion appendix document.

Each entry is tagged with exactly one of three content bins: fixed text,
computed content, or conditional text chosen by an explicit rule. The manifest
declares the order, title and bin of each section;
:mod:`eeg.reports.scientific_report` builds its ``SECTIONS`` list by walking it
(a manifest entry with no matching content raises ``KeyError`` at import time,
so the two cannot drift apart silently), and :mod:`eeg.reports.results_summary`
supplies the computed content. Nothing here computes or chooses content.
"""

from __future__ import annotations

from typing import Final


FIXED_TEXT = "fixed_text"
COMPUTED = "computed"
RULE_CHOSEN = "rule_chosen"

REPORT_STRUCTURE_BINS: Final[frozenset[str]] = frozenset(
    {FIXED_TEXT, COMPUTED, RULE_CHOSEN}
)

REPORT_STRUCTURE: Final[tuple[dict, ...]] = (
    {
        "number": 1,
        "section_id": "summary",
        "title": "Summary",
        "bin": COMPUTED,
        "source": "Review plan: 1 Summary - the question, what was done, the answer, one key figure",
        "rationale": "The answer is a function of the saved six-family results; the question and method are fixed text.",
    },
    {
        "number": 2,
        "section_id": "background",
        "title": "Background in plain words",
        "bin": FIXED_TEXT,
        "source": "Review plan: 2 Background in plain words",
        "rationale": "Why VR might disturb EEG, refresh rates, aliasing and the two recordings; result-independent.",
    },
    {
        "number": 3,
        "section_id": "experiment",
        "title": "The experiment",
        "bin": COMPUTED,
        "source": "Review plan: 3 The experiment",
        "rationale": "Fixed description of the phantom, cap, headset and Runs; the equipment and sample-count tables are computed.",
    },
    {
        "number": 4,
        "section_id": "reading-guide",
        "title": "Reading guide",
        "bin": FIXED_TEXT,
        "source": "Review plan: 4 Reading guide",
        "rationale": "What every figure and table in the results shows and how to read it; result-independent.",
    },
    {
        "number": 5,
        "section_id": "how-the-analysis-works",
        "title": "How the analysis works",
        "bin": COMPUTED,
        "source": "Review plan: 5 How the analysis works",
        "rationale": "Fixed explanation and boxes; the control-list and coordinate tables are read from the saved registry.",
    },
    {
        "number": 6,
        "section_id": "results",
        "title": "Results",
        "bin": RULE_CHOSEN,
        "source": "Review plan: 6 Results; addendum A1 to A4, A9",
        "rationale": "Tables are read from saved artifacts; the sentences about unsupported components are chosen by the saved verdict.",
    },
    {
        "number": 7,
        "section_id": "robustness",
        "title": "Robustness",
        "bin": COMPUTED,
        "source": "Review plan: 7 Robustness",
        "rationale": "Extra checks and their tables, read from saved artifacts.",
    },
    {
        "number": 8,
        "section_id": "implications",
        "title": "What this means for EEG + VR experiments",
        "bin": RULE_CHOSEN,
        "source": "Review plan: 8 What this means; addendum A3, A10",
        "rationale": "Practical guidance chosen from the saved largest-compatible-interference values.",
    },
)


def report_structure_by_id() -> dict[str, dict]:
    return {entry["section_id"]: entry for entry in REPORT_STRUCTURE}


__all__ = [
    "FIXED_TEXT",
    "COMPUTED",
    "RULE_CHOSEN",
    "REPORT_STRUCTURE_BINS",
    "REPORT_STRUCTURE",
    "report_structure_by_id",
]
