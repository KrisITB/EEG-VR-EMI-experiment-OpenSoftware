"""Lane C (4a): card-rise 95% CI and the interval-based 'reading' on the D-82(c) rows."""

from __future__ import annotations

import numpy as np
import pytest

from eeg.analysis.compatible_interference import build_compatible_interference
from eeg.analysis.confirmatory_families import (
    card_rise_reading,
    compute_difference_of_differences,
)
from eeg.analysis.scientific_stats import run_level_one_sample_t

pytestmark = pytest.mark.tier1

RUN_IDS = [f"run_{i:03d}" for i in range(1, 25)]


@pytest.mark.parametrize(
    "diff_ci,card_ci,expected",
    [
        ([0.5, 2.0], [-0.3, 0.4], "folding"),
        ([0.5, 2.0], [0.2, 1.0], "both"),
        ([-0.4, 0.9], [0.2, 1.0], "genuine signal"),
        ([-0.4, 0.9], [-0.3, 0.4], "genuine signal"),
        ([-2.0, -0.5], [0.2, 1.0], "card larger"),
        ([0.5, 2.0], [-1.0, -0.2], "folding: card lower"),
        (None, [0.2, 1.0], None),
        ([0.5, 2.0], None, None),
    ],
)
def test_reading_rule_uses_only_the_two_intervals(diff_ci, card_ci, expected) -> None:
    assert card_rise_reading(diff_ci, card_ci) == expected


def _dod_inputs(rng, card_shift: float):
    from tests.test_d78_confirmatory_families import _cells

    frequencies = np.arange(0.0, 125.25, 0.25)
    card_psd = np.full((24, 4, 16, frequencies.size), 1.0)
    card_psd *= np.exp(rng.normal(0.0, 0.05, size=card_psd.shape))
    index = int(round(35.0 / 0.25))
    card_psd[:, 2, :, index - 2 : index + 3] *= 10 ** (card_shift / 10.0)
    cells = _cells(rng, {("condition_90_h1", "wireless"): 3.0})
    return cells, card_psd, frequencies


def test_card_rise_ci_uses_the_difference_tests_method_and_basis() -> None:
    rng = np.random.default_rng(13)
    cells, card_psd, freqs = _dod_inputs(rng, 0.0)
    result = compute_difference_of_differences(cells, card_psd, freqs, RUN_IDS, form_id="raw")
    test = result["tests"]["condition_90_h1"]
    card = np.asarray(test["card_rise_db"])
    # Same function the difference CI comes from, same basis as that test.
    assert test["card_rise_ci_basis"] == test["analysis_basis"]
    if test["n_units"] == 24:
        expected = run_level_one_sample_t(card, RUN_IDS)["confidence_interval_95_db"]
    else:
        pairs = card.reshape(12, 2).mean(axis=1)
        expected = run_level_one_sample_t(
            pairs, [f"p{i}" for i in range(12)], required_n=12
        )["confidence_interval_95_db"]
    assert test["card_rise_confidence_interval_95_db"] == pytest.approx(expected)
    assert test["reading"] == card_rise_reading(
        test["confidence_interval_95_db"], test["card_rise_confidence_interval_95_db"]
    )
    assert test["reading"] == "folding"


def test_d82c_rows_copy_card_rise_ci_and_reading_from_saved_dod() -> None:
    from tests.test_d82_compatible_interference import _confirmatory, _noise_floor

    rng = np.random.default_rng(13)
    cells, card_psd, freqs = _dod_inputs(rng, 3.0)
    dod = compute_difference_of_differences(cells, card_psd, freqs, RUN_IDS, form_id="raw")
    saved = {"by_form": {"raw": dod}}
    result = build_compatible_interference(_confirmatory(3.0), _noise_floor(), saved)
    rows = result["rows"]
    assert len(rows) == 48  # D-149: one row per test, both regions
    with_dod = [r for r in rows if r["card_rise_reading"] is not None]
    assert with_dod
    # The difference of differences is whole-head only (D-149 ruling 3).
    assert {r["region_id"] for r in with_dod} == {"whole_head"}
    test = dod["tests"]["condition_90_h1"]
    row = next(r for r in rows if r["family_id"] == "H2a.1" and r["test_id"] == "condition_90_h1@whole_head")
    assert row["card_rise_confidence_interval_95_db"] == test["card_rise_confidence_interval_95_db"]
    assert row["card_rise_reading"] == test["reading"]
    assert row["card_rise_difference_confidence_interval_95_db"] == test["confidence_interval_95_db"]
    # Rows with no DoD test carry explicit nulls, not missing keys.
    other = next(r for r in rows if r["card_rise_reading"] is None)
    assert "card_rise_confidence_interval_95_db" in other
    assert result["reading_rule_id"]


def test_d82c_without_dod_artifact_still_builds_with_null_readings() -> None:
    from tests.test_d82_compatible_interference import _confirmatory, _noise_floor

    result = build_compatible_interference(_confirmatory(), _noise_floor())
    assert all(r["card_rise_reading"] is None for r in result["rows"])
