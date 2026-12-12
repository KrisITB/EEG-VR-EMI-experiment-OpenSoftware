from __future__ import annotations

import numpy as np
import pytest
from scipy import stats

from eeg.analysis.contracts import AnalysisError
from eeg.analysis.scientific_stats import run_level_one_sample_t


RUN_IDS = [f"run_{index:03d}" for index in range(1, 25)]


def test_run_level_primary_matches_known_one_sample_t_and_ci() -> None:
    values = np.linspace(-0.3, 1.5, 24, dtype=float)
    result = run_level_one_sample_t(values, RUN_IDS)
    expected = stats.ttest_1samp(values, 0.0, alternative="greater")
    mean = float(np.mean(values))
    sd = float(np.std(values, ddof=1))
    se = sd / np.sqrt(24.0)
    critical = float(stats.t.ppf(0.975, 23))

    assert result["status"] == "complete"
    assert result["n_runs"] == 24
    assert result["degrees_of_freedom"] == 23
    assert result["mean_difference_db"] == pytest.approx(mean)
    assert result["sample_sd_db"] == pytest.approx(sd)
    assert result["standard_error_db"] == pytest.approx(se)
    assert result["t_statistic"] == pytest.approx(float(expected.statistic))
    assert result["p_value"] == pytest.approx(float(expected.pvalue))
    assert result["confidence_interval_95_db"] == pytest.approx(
        [mean - critical * se, mean + critical * se]
    )
    assert result["run_ids"] == RUN_IDS


def test_run_level_primary_preserves_negative_direction() -> None:
    result = run_level_one_sample_t(np.linspace(-2.0, -0.5, 24), RUN_IDS)
    assert result["mean_difference_db"] < 0
    assert result["direction"] == "negative"
    assert result["p_value"] > 0.99


@pytest.mark.parametrize(
    ("value", "status", "p_value", "direction"),
    [
        (0.5, "exact_zero_variance_positive", 0.0, "positive"),
        (0.0, "exact_zero_variance_null", 1.0, "zero"),
        (-0.5, "exact_zero_variance_negative", 1.0, "negative"),
    ],
)
def test_run_level_primary_exact_zero_variance_policy(
    value: float, status: str, p_value: float, direction: str
) -> None:
    result = run_level_one_sample_t(np.full(24, value), RUN_IDS)
    assert result["status"] == status
    assert result["evaluable"] is True
    assert result["mean_difference_db"] == value
    assert result["sample_sd_db"] == 0.0
    assert result["standard_error_db"] == 0.0
    assert result["t_statistic"] is None
    assert result["p_value"] == p_value
    assert result["confidence_interval_95_db"] == [value, value]
    assert result["direction"] == direction
    assert "epsilon" not in result
    assert "variance_floor" not in result


def test_near_zero_positive_variance_remains_ordinary_and_converges_to_limit() -> None:
    centered = np.arange(24, dtype=float) - 11.5
    widths = []
    for scale in (1e-3, 1e-5, 1e-7, 1e-9):
        result = run_level_one_sample_t(0.5 + scale * centered, RUN_IDS)
        assert result["status"] == "complete"
        assert result["evaluable"] is True
        assert result["sample_sd_db"] > 0.0
        assert result["p_value"] <= 1e-12
        widths.append(
            result["confidence_interval_95_db"][1]
            - result["confidence_interval_95_db"][0]
        )
    assert widths == sorted(widths, reverse=True)
    assert widths[-1] < 1e-8


@pytest.mark.parametrize(
    ("values", "run_ids", "reason"),
    [
        (np.ones(23), RUN_IDS[:23], "primary_run_count_invalid"),
        (np.ones(24), RUN_IDS[:23] + [RUN_IDS[0]], "primary_run_identity_duplicate"),
        (
            np.concatenate([np.ones(23), [np.nan]]),
            RUN_IDS,
            "primary_run_difference_nonfinite",
        ),
    ],
)
def test_run_level_primary_rejects_invalid_run_authority(
    values: np.ndarray, run_ids: list[str], reason: str
) -> None:
    with pytest.raises(AnalysisError) as caught:
        run_level_one_sample_t(values, run_ids)
    assert caught.value.code == reason






# ---------------------------------------------------------------------------
# D-42 (round-29 part 2, item 1(a)): the confirmatory decision is the SD
# rail alone; wireless is computed and reported beside it, never gating.
# ---------------------------------------------------------------------------


















