"""P23 (D-133, Astra R-03 option B): map Greenhouse-Geisser epsilon from residual covariance.

The human researcher's decision D-133 ("R-03 - B"): the broad-map epsilon uses the
textbook Greenhouse-Geisser estimator (sample covariance of the four condition scores,
i.e. both the Run means and the condition means removed), the same estimator as the
scalar path in scientific_stats.greenhouse_geisser_epsilon. MNE 1.12.1's f_mway_rm
builds epsilon from uncentred moments, so its corrected p is no longer the oracle for the
map's corrected p; an independent covariance reference (orthonormal contrast scores, then
their sample covariance) is used instead. The MNE F and uncorrected-p oracle is unchanged
and the tolerances (rtol 2e-11, atol 2e-12) are unchanged.
"""

from __future__ import annotations

import numpy as np
import pytest

from eeg.analysis import map_statistics
from eeg.analysis.contracts import AnalysisError
from eeg.analysis.scientific_stats import greenhouse_geisser_epsilon

pytestmark = pytest.mark.tier1

OFFSET = np.array([-1.5, -0.5, 0.5, 1.5])


@pytest.mark.parametrize("seed", [19, 157])
def test_map_epsilon_ignores_a_fixed_condition_offset(seed: int) -> None:
    base = np.random.default_rng(seed).normal(size=(24, 4, 16, 3))
    shifted = base + OFFSET[None, :, None, None]
    a = map_statistics.repeated_measures_f_map(base)
    b = map_statistics.repeated_measures_f_map(shifted)
    np.testing.assert_allclose(
        b["greenhouse_geisser_epsilon"], a["greenhouse_geisser_epsilon"], rtol=1e-9
    )


@pytest.mark.parametrize("seed", [19, 157])
def test_single_point_map_epsilon_equals_scalar_epsilon(seed: int) -> None:
    values = np.random.default_rng(seed).normal(size=(24, 4)) + OFFSET
    result = map_statistics.repeated_measures_f_map(values[:, :, None])
    assert float(result["greenhouse_geisser_epsilon"][0]) == pytest.approx(
        greenhouse_geisser_epsilon(values), rel=1e-12
    )


def test_reference_check_rejects_a_wrong_epsilon(monkeypatch: pytest.MonkeyPatch) -> None:
    data = np.random.default_rng(3).normal(size=(24, 4, 16, 2))
    real = map_statistics._reference_greenhouse_geisser_epsilon

    def wrong(flattened: np.ndarray) -> np.ndarray:
        return np.clip(real(flattened) * (1.0 + 1e-9), 1.0 / 3.0, 1.0)

    monkeypatch.setattr(map_statistics, "_reference_greenhouse_geisser_epsilon", wrong)
    with pytest.raises(AnalysisError) as raised:
        map_statistics.repeated_measures_f_map(data)
    assert raised.value.code == "greenhouse_geisser_reference_mismatch"


def test_map_result_names_the_epsilon_estimator_and_reference() -> None:
    data = np.random.default_rng(5).normal(size=(24, 4, 16, 2))
    result = map_statistics.repeated_measures_f_map(data)
    assert result["greenhouse_geisser_oracle_verified"] is True
    assert result["greenhouse_geisser_estimator"] == (
        "residual_covariance_run_and_condition_means_removed"
    )
    assert result["greenhouse_geisser_reference"] == (
        "independent_orthonormal_contrast_sample_covariance"
    )
    assert result["mne_function"] == "mne.stats.f_mway_rm"


def test_large_run_gain_small_residual_still_passes_the_reference_check() -> None:
    # Same cell shape as the P12 (#614) stability tests: large Run gain, tiny residual.
    rng = np.random.default_rng(7)
    data = (
        28.0
        + rng.normal(0.0, 0.5, size=(1, 1, 64))
        + rng.normal(0.0, 1.2, size=(24, 1, 64))
        + rng.normal(0.0, 0.005, size=(1, 4, 64))
        + rng.normal(0.0, 0.006, size=(24, 4, 64))
    )
    result = map_statistics.repeated_measures_f_map(data)
    flat = data.reshape(24, 4, -1)
    expected = np.array([greenhouse_geisser_epsilon(flat[:, :, p]) for p in range(64)])
    np.testing.assert_allclose(result["greenhouse_geisser_epsilon"], expected, rtol=1e-10)


# D-133 policy-id bump (PM ruling, issue #588, 2026-11-12 17:25Z): pointwise id v1 -> v2.
_FROZEN_DIGESTS = {
    "v2": "sha256:1d83fd711870b84cd5db47231fd6dd8cda91255741de5af1fd1f6c2cacdb15c3",
    "v3": "sha256:c3d801128c1552581a021bea330d7174ca8d22a9d28210549eb7b73f41e84f64",
    "v4": "sha256:1fbc6d6fbbe47a40e2e5d9e11159b008717b9dddc954be2f3158d4e1b276758a",
    "v5": "sha256:d2fbf0d02a1ac2acf70f2edb43eb1fc577062af41ef580d07bc316bc3c224b08",
}


def test_pointwise_policy_id_is_v2_and_v1_is_historical() -> None:
    from eeg.analysis import scientific_policy as sp

    assert sp.POINTWISE_POLICY_ID == "experiment1_pointwise_gg_bh_maps.v2"
    assert sp.POINTWISE_POLICY_ID_V1_HISTORICAL == "experiment1_pointwise_gg_bh_maps.v1"
    assert sp.MAP_POLICY_ID == "experiment1_mne_rm_f_cluster_maps.v1"
    fdr = map_statistics.benjamini_hochberg(np.array([0.01, 0.2, 0.04]))
    assert fdr["policy_id"] == sp.POINTWISE_POLICY_ID


@pytest.mark.parametrize("version", sorted(_FROZEN_DIGESTS))
def test_frozen_policy_digests_v2_to_v5_still_reproduce(version: str) -> None:
    from eeg.analysis import scientific_policy as sp

    value = getattr(sp, f"scientific_analysis_policy_{version}")()
    assert value["policy_digest"] == _FROZEN_DIGESTS[version]
    assert value["maps"]["pointwise_policy_id"] == sp.POINTWISE_POLICY_ID_V1_HISTORICAL
    assert "pointwise_greenhouse_geisser_estimator" not in value["maps"]


def test_v6_policy_states_pointwise_v2_and_the_estimator() -> None:
    from eeg.analysis import scientific_policy as sp

    maps = sp.scientific_analysis_policy_v6()["maps"]
    assert maps["pointwise_policy_id"] == "experiment1_pointwise_gg_bh_maps.v2"
    assert maps["cluster_policy_id"] == sp.MAP_POLICY_ID
    assert maps["pointwise_greenhouse_geisser_estimator"] == (
        "residual_covariance_run_and_condition_means_removed"
    )
    assert maps["pointwise_corrected_p_reference"] == (
        "independent_orthonormal_contrast_sample_covariance"
    )
    assert sp.ordinary_scientific_analysis_policy()["maps"] == maps
