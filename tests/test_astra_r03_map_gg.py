"""RED tests for external review finding Astra R-03 (b3fc9f57).

`repeated_measures_f_map` (eeg/analysis/map_statistics.py) forms the
Greenhouse-Geisser "covariance" from Run-centred values without removing the
across-Run mean of each condition, i.e. an uncentred cross-product, so the
condition effect itself leaks into epsilon.  The textbook (Box 1954;
Greenhouse & Geisser 1959) estimator uses the *sample* covariance of the k
condition scores, projected onto k-1 orthonormal contrasts:

    V   = C' S C            (S: k x k sample covariance, C: k x (k-1) orthonormal)
    eps = tr(V)**2 / ((k-1) * tr(V @ V)),   clipped to [1/(k-1), 1]

Because S is a covariance, adding a fixed per-condition offset to every Run
cannot change eps.  The scalar `greenhouse_geisser_epsilon`
(eeg/analysis/scientific_stats.py) already obeys this; the map does not.

These tests are written RED on purpose (verification lane, no fix).  Whether
to change the map estimator is a method decision for the human researcher.
"""

from __future__ import annotations

import mne
import numpy as np
import pytest
from scipy import stats

from eeg.analysis.map_statistics import repeated_measures_f_map
from eeg.analysis.scientific_stats import greenhouse_geisser_epsilon

OFFSET = np.array([-1.5, -0.5, 0.5, 1.5])


def _helmert_orthonormal(k: int) -> np.ndarray:
    """k x (k-1) orthonormal contrasts, built by hand (no QR, no np.cov)."""
    columns = []
    for j in range(1, k):
        column = np.zeros(k)
        column[:j] = 1.0
        column[j] = -float(j)
        columns.append(column / np.sqrt(j * (j + 1)))
    return np.column_stack(columns)


def _reference_gg_epsilon(scores: np.ndarray) -> float:
    """Independent Box/Greenhouse-Geisser epsilon for one Run x k array."""
    n, k = scores.shape
    deviations = scores - scores.mean(axis=0, keepdims=True)
    sample_cov = (deviations.T @ deviations) / (n - 1)
    contrasts = _helmert_orthonormal(k)
    v = contrasts.T @ sample_cov @ contrasts
    eps = np.trace(v) ** 2 / ((k - 1) * np.trace(v @ v))
    return float(np.clip(eps, 1.0 / (k - 1), 1.0))


def _reference_map_epsilon(values: np.ndarray) -> np.ndarray:
    flat = values.reshape(values.shape[0], values.shape[1], -1)
    return np.array(
        [_reference_gg_epsilon(flat[:, :, p]) for p in range(flat.shape[2])]
    ).reshape(values.shape[2:])


def test_control_reference_matches_scalar_epsilon_and_is_offset_invariant():
    """Control (expected GREEN): the reference agrees with the scalar path."""
    base = np.random.default_rng(19).normal(size=(24, 4))
    for data in (base, base + OFFSET):
        assert greenhouse_geisser_epsilon(data) == pytest.approx(
            _reference_gg_epsilon(data), rel=1e-12
        )
    assert _reference_gg_epsilon(base + OFFSET) == pytest.approx(
        _reference_gg_epsilon(base), rel=1e-12
    )


def test_control_observed_f_map_matches_mne_with_condition_offset():
    """Control (expected GREEN): the observed F map (not epsilon) agrees with MNE."""
    values = np.random.default_rng(19).normal(size=(24, 4)) + OFFSET
    mne_f, _ = mne.stats.f_mway_rm(
        values[:, :, None], factor_levels=[4], effects="A", correction=False
    )
    result = repeated_measures_f_map(values[:, :, None])
    assert float(result["f_value"][0]) == pytest.approx(
        float(np.ravel(mne_f)[0]), rel=1e-11
    )


def test_map_gg_epsilon_is_invariant_to_a_fixed_condition_offset():
    """RED: a fixed per-condition offset must not change epsilon."""
    base = np.random.default_rng(19).normal(size=(24, 4))
    eps_base = float(
        repeated_measures_f_map(base[:, :, None])[
            "greenhouse_geisser_epsilon"
        ][0]
    )
    eps_offset = float(
        repeated_measures_f_map((base + OFFSET)[:, :, None])[
            "greenhouse_geisser_epsilon"
        ][0]
    )
    assert eps_offset == pytest.approx(eps_base, rel=1e-9)


def test_map_gg_epsilon_matches_scalar_epsilon_for_the_same_values():
    """RED: one map point must equal the scalar ANOVA epsilon for that point."""
    values = np.random.default_rng(157).normal(size=(24, 4)) + np.array(
        [-0.3, -0.1, 0.1, 0.3]
    )
    result = repeated_measures_f_map(values[:, :, None])
    assert float(result["greenhouse_geisser_epsilon"][0]) == pytest.approx(
        greenhouse_geisser_epsilon(values), rel=1e-9
    )
    scalar_eps = greenhouse_geisser_epsilon(values)
    expected_p = stats.f.sf(
        float(result["f_value"][0]), 3.0 * scalar_eps, 69.0 * scalar_eps
    )
    assert float(result["p_value_greenhouse_geisser"][0]) == pytest.approx(
        expected_p, rel=1e-9
    )


def test_map_gg_epsilon_matches_independent_reference_on_a_full_map():
    """RED: every point of a 16 x 5 map against the hand-built reference."""
    rng = np.random.default_rng(41)
    effect = np.array([-0.4, -0.1, 0.2, 0.3])[None, :, None, None]
    values = rng.normal(size=(24, 4, 16, 5)) + effect
    result = repeated_measures_f_map(values)
    np.testing.assert_allclose(
        result["greenhouse_geisser_epsilon"],
        _reference_map_epsilon(values),
        rtol=1e-9,
    )
