"""R18-04 CRITICAL guard: diagnostic status vocabulary and self-contradiction.

REVIEW_2026-09-18_SYNTHETIC_REPORTS.md (PR #213) found a diagnostic page
marking a stage "Failed" immediately followed by "...were produced" -- a
self-contradictory pair. The review's revision closure criterion is: use
Passed / Failed / Not verified / Not run as distinct states, with
state-dependent messages, and no unsupported success sentence for a
negative/missing-record fixture.

The defect's actual site is `eeg/testing/operator_catalog.py`
(`_software_operator_result`), which is `[SOFTWARE]`-owned and out of
`eeg/reports/**` scope for this dispatch. This test exercises the shared
vocabulary contract published in `eeg.reports.contracts` so that module (or
any other diagnostic-status producer) has one canonical, importable check to
validate against rather than re-inventing the wording per call site.
"""

from __future__ import annotations

import pytest

from eeg.reports.contracts import (
    DIAGNOSTIC_STATUS_VALUES,
    ReportError,
    assert_status_message_not_self_contradictory,
    assert_valid_diagnostic_status,
)


def test_vocabulary_is_exactly_the_four_words():
    assert DIAGNOSTIC_STATUS_VALUES == {"passed", "failed", "not_verified", "not_run"}


@pytest.mark.parametrize("status", ["passed", "failed", "not_verified", "not_run"])
def test_valid_status_values_are_accepted(status: str):
    assert assert_valid_diagnostic_status(status) == status


@pytest.mark.parametrize(
    "status",
    ["Passed", "FAILED", "unknown", "no record", "success", "", None, 1],
)
def test_invalid_status_values_are_rejected(status):
    with pytest.raises(ReportError) as captured:
        assert_valid_diagnostic_status(status, context="analysis stage")
    assert captured.value.code == "diagnostic_status_vocabulary_violation"
    assert "analysis stage" in captured.value.message


def test_reproduces_r18_04_exact_self_contradiction():
    """The exact pattern the review found on 1.pdf p.3: 'Failed', immediately
    followed by a sentence claiming the same authorities were produced."""

    with pytest.raises(ReportError) as captured:
        assert_status_message_not_self_contradictory(
            "failed",
            "Verified experiment extraction and synthetic scientific analysis "
            "authorities were produced.",
            context="experiment_extraction_and_scientific_analysis",
        )
    assert captured.value.code == "diagnostic_status_self_contradiction"


def test_failed_status_with_an_honest_failure_message_is_accepted():
    assert_status_message_not_self_contradictory(
        "failed",
        "No reuse result was recorded.",
        context="protected_reuse",
    )


def test_passed_status_with_a_success_message_is_accepted():
    assert_status_message_not_self_contradictory(
        "passed",
        "Verified experiment extraction and scientific analysis authorities were produced.",
        context="experiment_extraction_and_scientific_analysis",
    )


def test_invalid_status_value_still_rejected_even_with_an_honest_message():
    with pytest.raises(ReportError) as captured:
        assert_status_message_not_self_contradictory(
            "unknown",
            "No result was available.",
            context="protected_reuse",
        )
    assert captured.value.code == "diagnostic_status_vocabulary_violation"
