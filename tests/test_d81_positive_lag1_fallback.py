"""D-81 (human researcher, 2026-10-29, issue #2; amends D-36): tests first.

A recording's tests switch from the 24 Runs to the 12 reversal-pair means
only when that recording's run-order check shows a POSITIVE lag-1
correlation above the predefined threshold (r1 > +0.3) or a significant
trend (p < 0.05, as D-36). A negative correlation no longer triggers the
switch. Both statistics are still computed and reported; an unevaluable
check still counts as tripped (D-36 answer (b), unchanged).
"""

from __future__ import annotations

import numpy as np
import pytest

from eeg.analysis import run_order_dependence as d36
from eeg.analysis.confirmatory_families import one_recording_test
from eeg.analysis.scientific_policy import (
    scientific_analysis_policy_v2,
    scientific_analysis_policy_v3,
    scientific_analysis_policy_v4,
)

pytestmark = pytest.mark.tier1

RUN_IDS = [f"run_{index:03d}" for index in range(1, 25)]


def _alternating() -> np.ndarray:
    """Strong NEGATIVE lag-1 (r1 about -0.96), no trend (p about 0.85)."""

    rng = np.random.default_rng(3)
    signs = np.array([(-1.0) ** index for index in range(24)])
    return 0.5 + 0.3 * signs + rng.normal(scale=0.05, size=24)


def _slow_wave() -> np.ndarray:
    """Strong POSITIVE lag-1 (r1 about +0.77), trend not significant (p about 0.07)."""

    rng = np.random.default_rng(4)
    return 0.5 + 0.3 * np.sin(2 * np.pi * np.arange(24) / 12) + rng.normal(scale=0.05, size=24)


def test_negative_lag1_no_longer_trips_the_fallback() -> None:
    result = d36.path_dependence_check(_alternating())
    lag1 = result["lag1_autocorrelation"]
    assert lag1["status"] == "complete"
    assert lag1["r"] < -0.3  # still computed and reported
    assert result["trend"]["status"] == "complete"
    assert result["trend"]["p_value"] >= 0.05
    assert result["lag1_tripped"] is False
    assert result["tripped"] is False


def test_positive_lag1_above_threshold_trips_the_fallback() -> None:
    result = d36.path_dependence_check(_slow_wave())
    assert result["lag1_autocorrelation"]["r"] > 0.3
    assert result["trend"]["p_value"] >= 0.05
    assert result["trend_tripped"] is False
    assert result["lag1_tripped"] is True
    assert result["tripped"] is True


def test_positive_boundary_is_strict() -> None:
    values = _slow_wave()
    r1 = d36.path_dependence_check(values)["lag1_autocorrelation"]["r"]
    at_boundary = d36.path_dependence_check(values, lag1_r_threshold=r1)
    assert at_boundary["lag1_tripped"] is False


def test_legacy_absolute_rule_is_still_available_for_comparison() -> None:
    legacy = d36.path_dependence_check(_alternating(), lag1_direction="absolute")
    assert legacy["lag1_tripped"] is True
    assert legacy["thresholds"]["lag1_direction"] == "absolute"
    with pytest.raises(Exception):
        d36.path_dependence_check(_alternating(), lag1_direction="negative")


def test_result_records_the_d81_rule() -> None:
    result = d36.path_dependence_check(_alternating())
    assert result["thresholds"]["lag1_direction"] == "positive"
    assert result["thresholds"]["lag1_autocorrelation_positive"] == 0.3
    assert "lag1_autocorrelation_absolute" not in result["thresholds"]
    assert result["policy_id"] == d36.D36_POLICY_ID


def test_unevaluable_still_counts_as_tripped() -> None:
    result = d36.path_dependence_check(np.full(24, 0.5))
    assert result["status"] == "not_evaluable"
    assert result["tripped"] is True


def test_one_recording_test_keeps_24_runs_on_negative_lag1() -> None:
    test = one_recording_test(_alternating(), RUN_IDS)
    assert test["analysis_basis"] == d36.BASIS_TWENTY_FOUR_RUN
    assert test["n_units"] == 24
    assert test["run_order_check"]["lag1_autocorrelation"]["r"] < -0.3


def test_one_recording_test_moves_to_pairs_on_positive_lag1() -> None:
    test = one_recording_test(_slow_wave(), RUN_IDS)
    assert test["analysis_basis"] == d36.BASIS_REVERSAL_PAIR_MEANS
    assert test["n_units"] == 12


def test_component_outcome_basis_follows_d81_per_recording() -> None:
    outcome = d36.component_dependence_outcome(
        "condition_90_h1", {"sd": _alternating(), "wireless": _slow_wave()}
    )
    assert outcome["analysis_basis_by_recording"] == {
        "sd": d36.BASIS_TWENTY_FOUR_RUN,
        "wireless": d36.BASIS_REVERSAL_PAIR_MEANS,
    }


def test_policy_id_and_schema_are_bumped_and_history_kept() -> None:
    assert d36.D36_POLICY_ID == "experiment1_run_order_dependence_check.v3_d81"
    assert d36.D36_POLICY_ID_HISTORY == (
        "experiment1_run_order_dependence_check.v1_proposed",
        "experiment1_run_order_dependence_check.v2_d78_proposed",
        "experiment1_run_order_dependence_check.v3_d81",
    )
    assert d36.RUN_ORDER_DEPENDENCE_SCHEMA == "experiment1_run_order_dependence_check.v3"
    policy = d36.run_order_dependence_policy()
    assert policy["schema_version"] == "experiment1_run_order_dependence_policy.v4"
    assert policy["policy_id"] == d36.D36_POLICY_ID
    assert policy["amended_by"] == ["D-42", "D-78", "D-81"]
    assert policy["trip_rule"] == "positive_lag1_above_threshold_or_trend_p_below_threshold"
    assert policy["thresholds"]["lag1_direction"] == "positive"
    assert policy["thresholds"]["lag1_autocorrelation_positive"] == 0.3
    assert policy["both_statistics_always_reported"] is True


def test_v4_policy_names_the_d81_rule_and_frozen_policies_do_not() -> None:
    v4 = scientific_analysis_policy_v4()["confirmatory_decision"]
    assert v4["run_order_trip_rule"] == "d81_positive_lag1_above_0_3_or_trend_p_below_0_05"
    assert v4["run_order_dependence_policy_id"] == d36.D36_POLICY_ID
    for frozen in (scientific_analysis_policy_v2(), scientific_analysis_policy_v3()):
        assert "D-81" not in repr(frozen)
        assert d36.D36_POLICY_ID not in repr(frozen)
