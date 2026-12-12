"""D-78/D-81/D-82 wording guard (replaces the D-42 wording tests).

The report must not state that the SD card alone decides (D-42), must not cite
the superseded D-42/D-53 as current authority, and the main text must say
"recording" (SD card / live stream), never "rail" (review plan F6, A11).
"""

from __future__ import annotations

import re
from pathlib import Path

from eeg.reports import report_text

ROOT = Path(__file__).resolve().parents[1]
STALE = re.compile(
    r"the sd card decides|sd[- ]card rail decides|sd rail decides|\bD-42\b|\bD-53\b|"
    r"joint p-value|larger pathway p-value|both-path conjunction",
    re.I,
)
RAIL = re.compile(r"\brails?\b", re.I)


def _fixed_text() -> str:
    parts: list[str] = list(report_text.SUMMARY_PARAGRAPHS)
    for content in (
        report_text.BACKGROUND,
        report_text.experiment_content(),
        report_text.READING_GUIDE,
        report_text.analysis_content(),
        report_text.IMPLICATIONS,
    ):
        parts.append(str(content.get("narrative", "")))
        for subsection in content.get("subsections", []):
            parts.extend(subsection.get("paragraphs", []))
    parts.append(report_text.ROBUSTNESS_NARRATIVE)
    return "\n".join(parts)


def test_fixed_main_text_has_no_card_decides_or_superseded_decision_citations() -> None:
    assert not STALE.search(_fixed_text()), STALE.search(_fixed_text())


def test_fixed_main_text_says_recording_not_rail() -> None:
    assert not RAIL.search(_fixed_text()), RAIL.search(_fixed_text())


def test_report_sources_name_d78_not_d42_as_authority() -> None:
    for name in ("scientific_report.py", "report_text.py", "d78_view.py", "report_structure.py"):
        text = (ROOT / "eeg" / "reports" / name).read_text(encoding="utf-8")
        assert not re.search(r"\bD-42\b|\bD-53\b", text), name
