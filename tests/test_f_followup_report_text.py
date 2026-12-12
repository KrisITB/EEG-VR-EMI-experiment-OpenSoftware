"""Two report-text defects found on the HS16 pipeline-test report (PM comment 6593851084)."""

from __future__ import annotations

import pytest

from eeg.reports.d78_view import DECIDING_FORM, FAMILY_ORDER, low_pass_survival_sentence
from eeg.reports.technical_trace import render_technical_summary

pytestmark = pytest.mark.tier1


def test_technical_summary_lists_each_dataset_measure_once() -> None:
    summary = {
        "dataset_design_completeness": {"accepted_run_count": 24, "timing_evidence_row_count": 96, "complete": True},
        "qc_summary": {"accepted_run_count": 24, "timing_evidence_row_count": 96, "feature_issue_count": 0},
    }
    text = render_technical_summary(summary)
    assert text.count("| Accepted Run Count |") == 1
    assert text.count("| Timing Evidence Row Count |") == 1
    assert "| Feature Issue Count | 0 |" in text and "| Complete | True |" in text


def _by_form(supported: bool) -> dict:
    fam = FAMILY_ORDER[0]
    raw_test = {"target_hz": 20, "active_condition_hz": 20, "status": "evaluable"}
    raw = {"tests": {fam: {"c1": raw_test}}, "families": {fam: {"decisions": {"c1": "reject_h0" if supported else "fail_to_reject_h0"}}}}
    low = {"tests": {fam: {"c1": {"status": "ok", "evaluable": True}}}, "families": {fam: {}}}
    return {DECIDING_FORM: raw, "highpass_notch_lowpass40": low}


def test_low_pass_sentence_does_not_say_all_supported_when_none_are() -> None:
    text = low_pass_survival_sentence({"by_form": _by_form(False)})
    assert "0 are supported on the raw form" in text
    assert "all of them are still supported" not in text
    assert "none of them" in text
