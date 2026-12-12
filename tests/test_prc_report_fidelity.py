"""Report-wording/labelling guards (final review 2026-09-29: D42-1, D44-1), Stage B edition.

Report-wording/labelling only -- no estimator, threshold or QC change.
DA-1 is covered in ``test_d44_data_accounting_attempt_counts.py`` (real producer).
The worked-example (WE-1) tests and the sealed legacy-state fixtures were deleted with
the SD-card-decides view (D-28); the report now reads the six D-78 families.
"""

from __future__ import annotations

import re
from html import unescape
from pathlib import Path

import pytest

from eeg.reports import OrdinaryReportConfig, generate_ordinary_report
from eeg.reports.results_summary import EVIDENCE_LABEL_SENTENCE

pytestmark = pytest.mark.tier1


def _normalize(text: str) -> str:
    text = unescape(re.sub(r"<[^>]+>", " ", text))
    text = re.sub(r"-\s+", "-", text)
    return re.sub(r"\s+", " ", text)


@pytest.fixture(scope="module")
def appendix_html(tmp_path_factory) -> str:
    from tests.test_wave3a_reporting_provenance import seed_ordinary_analysis

    root = tmp_path_factory.mktemp("prc")
    analysis = seed_ordinary_analysis(root)
    result = generate_ordinary_report(
        analysis.name, OrdinaryReportConfig(root / "data", include_pdf=False)
    )
    return _normalize((Path(result.path) / "report_appendix.html").read_text(encoding="utf-8"))


def test_d42_1_evidence_label_sentence_appears_exactly_once(appendix_html: str):
    assert (
        EVIDENCE_LABEL_SENTENCE
        == "analysis rules per preregistration v1.0; methodology authority v1.0"  # Q-08 re-pin (DRAFT)
    )
    assert appendix_html.count(_normalize(EVIDENCE_LABEL_SENTENCE)) == 1


def test_d44_1_sensitivity_table_states_saved_source_and_not_evaluable_without_it(
    appendix_html: str,
):
    """D-54 (FR-03): the table's source is the saved analysis artifact; this seeded
    fixture predates it, so every amplitude prints 'not evaluable' with the reason --
    never a gains-only figure. The table is in Appendix A."""

    assert (
        "Source: saved analysis output "
        "outputs/reporting_support/d44_noise_floor_sensitivity.v1.json"
    ) in appendix_html
    assert (
        "Not evaluable: no saved noise-floor artifact accompanies this "  # PM pm446: no decision IDs
        "analysis output"
    ) in appendix_html
    assert "No amplitude is printed and no gains-only figure stands in for it" in appendix_html
