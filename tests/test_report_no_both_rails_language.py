"""Regression guard for round-29 part 2 stats-review finding S1/S9.

S1 found four fixed-text strings in ``eeg/reports/results_summary.py`` that
still stated the abolished both-rails-must-agree conjunction rule (a
pre-D-42 rule text left behind after the D-42 SD-rail-primary rewrite).
Nothing at the time asserted this could not happen again -- this test is
that assertion.

The check is a static scan of the report modules' own source for phrases
that claim a *current* both-paths/both-rails requirement. A source scan
(rather than rendering a full report end to end) is deliberate: the
offending strings were fixed narrative/table-note text, not values computed
per fixture, so scanning the source for the fixed portions of those strings
covers exactly the class of bug S1 was. Lines that frame the phrase as
*historical* (the pre-D-42 rule being described, replaced, or superseded)
are allowed -- the report is expected to explain what D-42 changed and
why, which necessarily mentions the old rule by name.
"""

from __future__ import annotations

import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent

# Report modules whose fixed/template text renders into the results report.
REPORT_MODULES = [
    REPO_ROOT / "eeg" / "reports" / "results_summary.py",
    REPO_ROOT / "eeg" / "reports" / "scientific_report.py",
    REPO_ROOT / "eeg" / "reports" / "primary_results_text.py",
    REPO_ROOT / "eeg" / "reports" / "report_structure.py",
    REPO_ROOT / "eeg" / "reports" / "glossary.py",
]

# Phrases that assert (rather than merely mention historically) a current
# requirement of evidence/support/agreement on both recording paths/rails.
BANNED_PATTERNS = [
    re.compile(r"requir\w*\s+(evidence\s+)?on both (paths|rails)", re.IGNORECASE),
    re.compile(r"both[- ]path (max-p )?conjunction", re.IGNORECASE),
    re.compile(r"support on both sd and wireless", re.IGNORECASE),
    re.compile(r"satisfy both[- ]path", re.IGNORECASE),
]

# A line containing one of the banned patterns is exempt only when it also
# clearly frames the rule as historical/superseded -- i.e. it is explaining
# what D-42 replaced, not asserting the rule is the current one.
HISTORICAL_CONTEXT_MARKERS = (
    "d-42",
    "earlier",
    "replaced",
    "superseded",
    "pre-d-42",
    "no longer",
    "abolished",
    "historical",
)


def _normalized_text_with_line_starts(path: Path) -> tuple[str, list[int]]:
    """Join the file's lines with a single space so a banned phrase split
    across a Python multi-line string-literal boundary (stats-review
    finding F2: the original per-line scan missed exactly this case, verified
    empirically against the pre-D-42 text) is still visible to a substring
    search, while keeping enough position bookkeeping to report a line
    number for any match found in the joined text."""

    lines = path.read_text(encoding="utf-8").splitlines()
    starts = []
    pieces = []
    offset = 0
    for line in lines:
        starts.append(offset)
        pieces.append(line)
        offset += len(line) + 1  # +1 for the joining space below
    return " ".join(pieces), starts


def _matchable_text(text: str) -> str:
    """A copy of ``text`` for pattern matching only, with quote characters
    replaced one-for-one by a space. Adjacent implicit-concatenation string
    literals (``"foo " "bar"``) join with just a quote-space-quote between
    them once joined by ``_normalized_text_with_line_starts``, which blocks
    a ``\\s+``-based regex from bridging the two fragments even though
    Python itself concatenates them into one string at runtime (the exact
    gap stats-review finding F2 demonstrated). Replacing quotes with spaces
    is length-preserving, so match offsets still index correctly into the
    original ``text`` for line-number lookup and violation-context display."""

    return text.replace('"', " ").replace("'", " ")


def _line_number_for_offset(line_starts: list[int], offset: int) -> int:
    lineno = 1
    for start in line_starts:
        if start > offset:
            break
        lineno += 1
    return lineno - 1


def test_no_report_module_asserts_a_current_both_rails_requirement() -> None:
    violations = []
    for module_path in REPORT_MODULES:
        assert module_path.is_file(), f"expected report module missing: {module_path}"
        text, line_starts = _normalized_text_with_line_starts(module_path)
        matchable = _matchable_text(text)
        lowered = text.lower()
        for pattern in BANNED_PATTERNS:
            for match in pattern.finditer(matchable):
                # Historical framing is checked in a window around the match,
                # not the whole file -- a marker far away in an unrelated
                # sentence must not excuse a real violation elsewhere.
                window_start = max(0, match.start() - 200)
                window_end = min(len(text), match.end() + 200)
                window = lowered[window_start:window_end]
                if any(marker in window for marker in HISTORICAL_CONTEXT_MARKERS):
                    continue
                lineno = _line_number_for_offset(line_starts, match.start())
                violations.append(
                    f"{module_path.relative_to(REPO_ROOT)}:{lineno}: "
                    f"...{text[max(0, match.start() - 40):match.end() + 40]}..."
                )
    assert not violations, (
        "Found report text asserting a current both-paths/both-rails "
        "requirement (the rule D-42 abolished) without historical framing:\n"
        + "\n".join(violations)
    )


def test_d42_1_evidence_label_sentence_is_present_in_report_source():
    """D42-1/T-048: the report must keep stating which document its analysis
    rules come from and which is the authority (since the Q-08 re-pin, DRAFT:
    both the pinned v1.0)."""

    source = (REPO_ROOT / "eeg" / "reports" / "results_summary.py").read_text(encoding="utf-8")
    assert (
        'f"analysis rules per preregistration v{METHODOLOGY_VERSION}; methodology authority v{METHODOLOGY_VERSION}"'
        in source
    )
