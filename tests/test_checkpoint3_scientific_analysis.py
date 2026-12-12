from __future__ import annotations

import itertools
from pathlib import Path

import numpy as np
import pandas as pd
import pytest
from statsmodels.stats.anova import AnovaRM

from eeg.analysis import scientific_service
from eeg.analysis.components import build_component_registry
from eeg.analysis.lmm_v2 import (
    FIXED_EFFECT_NAMES,
    design_contrast,
    fit_all_condition_lmm,
)
from eeg.analysis.map_statistics import (
    _permuted_f_batch,
    cluster_permutation_map,
    permutation_schedule,
    repeated_measures_f_map,
    schedule_digest,
)
from eeg.analysis.scientific_policy import (
    PERMUTATION_SEED,
    SCIENTIFIC_ANALYSIS_POLICY_ID,
    ordinary_scientific_analysis_policy,
)
from eeg.analysis.provenance import scientific_dependency_snapshot
from eeg.analysis.scientific_stats import (
    exact_signed_rank,
    holm_adjust,
    repeated_measures_anova_refresh,
    wilcoxon_hodges_lehmann,
)


def test_scientific_policy_freezes_checkpoint3_boundaries():
    policy = ordinary_scientific_analysis_policy()
    assert policy["analysis_policy_id"] == SCIENTIFIC_ANALYSIS_POLICY_ID
    assert policy["input_authority"]["schema_version"] == (
        "experiment1_continuous_run_features_manifest.v2"
    )
    assert policy["input_authority"]["technical_validation_allowed"] is False
    assert policy["maps"]["permutation_seed"] == PERMUTATION_SEED
    assert policy["maps"]["n_permutations"] == 10_000
    assert len(policy["maps"]["sensor_edges"]) == 37
    assert policy["prohibited"] == {
        "tost": False,  # D-179: two one-sided equivalence tests beside each confirmatory test
        "w_tost": True,
        "result_dependent_fallback": True,
        "result_dependent_model_selection": True,
        "method_voting": True,
        "supporting_method_substitution_for_primary": True,
        "report_layer_calculation": True,
    }
    source = Path("eeg/analysis/scientific_service.py").read_text(
        encoding="utf-8"
    )
    assert "from .equivalence" not in source
    assert "parametric_tost" not in source
    assert "wilcoxon_tost" not in source
    dependencies = scientific_dependency_snapshot()
    assert dependencies["required_python"] == "3.13.7"
    assert dependencies["required_identities"] == {
        "numpy": "2.4.6",
        "scipy": "1.18.0",
        "pandas": "3.0.3",
        "statsmodels": "0.14.6",
        "mne": "1.12.1",
    }



def test_holm_is_deterministic_monotone_and_tie_safe():
    result = holm_adjust(
        {"b": 0.01, "a": 0.01, "d": 0.20, "c": 0.04},
        family_id="frozen-family",
    )
    assert result["ordered_test_ids"] == ["a", "b", "c", "d"]
    ordered_adjusted = [
        result["adjusted_p_values"][key]
        for key in result["ordered_test_ids"]
    ]
    assert ordered_adjusted == sorted(ordered_adjusted)
    assert result["adjusted_p_values"] == pytest.approx(
        {"a": 0.04, "b": 0.04, "c": 0.08, "d": 0.20}
    )


def test_exact_pratt_signed_rank_matches_brute_force_with_ties_and_zeros():
    differences = np.zeros(24)
    differences[:5] = [-3.0, -1.0, 2.0, 2.0, 4.0]
    result = exact_signed_rank(differences, alternative="greater")
    weights = np.asarray(result["scaled_nonzero_ranks"])
    observed = result["statistic_scaled"]
    brute = sum(
        np.sum(weights * np.asarray(signs)) >= observed
        for signs in itertools.product((0, 1), repeat=5)
    ) / (2**5)
    assert result["p_value"] == pytest.approx(brute)
    assert result["zero_method"] == "pratt"
    assert result["zero_count"] == 19
    assert result["rank_scale"] == 2
    all_zero = exact_signed_rank(np.zeros(24), alternative="greater")
    assert all_zero["p_value"] == 1.0
    assert all_zero["all_zero"] is True


def test_hodges_lehmann_persists_exact_walsh_and_interval_authority():
    differences = np.linspace(-1.0, 2.0, 24)
    result = wilcoxon_hodges_lehmann(differences)
    assert result["walsh_average_count"] == 300
    assert result["hodges_lehmann_pseudomedian_db"] == pytest.approx(0.5)
    assert result["interval_method"] == (
        "classical_exact_signed_rank_walsh_order_statistic"
    )
    assert result["confidence_interval_db"][0] <= 0.5
    assert result["confidence_interval_db"][1] >= 0.5


def test_one_way_refresh_anova_matches_statsmodels_oracle():
    rng = np.random.default_rng(42)
    values = rng.normal(size=(24, 4))
    result = repeated_measures_anova_refresh(values)
    frame = pd.DataFrame(
        [
            (run, condition, values[run, condition])
            for run in range(24)
            for condition in range(4)
        ],
        columns=["run", "condition", "value"],
    )
    oracle = AnovaRM(frame, "value", "run", within=["condition"]).fit().anova_table
    assert set(result["effects"]) == {"condition"}
    assert result["effects"]["condition"]["f_value"] == pytest.approx(
        oracle.loc["condition", "F Value"]
    )
    assert result["effects"]["condition"][
        "greenhouse_geisser_epsilon"
    ] <= 1.0


def test_map_statistic_matches_mne_and_permutation_is_point_complete():
    rng = np.random.default_rng(41)
    values = rng.normal(size=(24, 4, 16, 5))
    result = repeated_measures_f_map(values)
    assert result["equivalent_oracle_verified"] is True
    assert result["f_value"].shape == (16, 5)
    first = permutation_schedule(count=3)
    second = permutation_schedule(count=3)
    assert np.array_equal(first, second)
    assert schedule_digest(first) == schedule_digest(second)
    permuted = _permuted_f_batch(values.reshape(24, 4, -1), first)
    assert permuted.shape == (3, 80)
    cluster = cluster_permutation_map(
        values,
        np.arange(5, dtype=float) + 1.0,
        first,
        map_id="test",
        batch_size=2,
    )
    assert cluster["n_permutations"] == 3
    assert cluster["null_max_cluster_mass"].shape == (3,)


def test_all_condition_lmm_named_design_and_contrast():
    rng = np.random.default_rng(5)
    rows = []
    for run in range(8):
        run_effect = rng.normal(scale=0.5)
        for epoch in range(24):
            condition_index = epoch % 4
            condition = (72, 80, 90, 120)[condition_index]
            epoch_effect = rng.normal(scale=0.25)
            time = (epoch - 11.5) / 10.0
            for wireless in (0, 1):
                rows.append(
                    {
                        "Power_dB": (
                            2
                            + run_effect
                            + epoch_effect
                            + 0.2 * wireless
                            + 0.15 * condition_index
                            + 0.08 * wireless * condition_index
                            + 0.03 * time
                            + rng.normal(scale=0.08)
                        ),
                        "run_id": f"run-{run}",
                        "run_epoch_id": f"run-{run}:epoch:{epoch:02d}",
                        "stream": "wireless" if wireless else "sd",
                        "condition_hz": condition,
                        "TimeWithinRun_centered_min": time,
                    }
                )
    model = fit_all_condition_lmm(rows)
    assert model["status"] == "complete"
    assert model["fixed_effect_names"] == list(FIXED_EFFECT_NAMES)
    assert model["optimizer_attempt_count"] == 1
    assert model["policy"]["fallback_allowed"] is False
    contrast = design_contrast(
        model,
        active_condition_hz=120,
        control_conditions_hz=[72, 80, 90],
        stream="wireless",
        contrast_id="condition_120_h1.wireless",
    )
    assert contrast["status"] == "complete"
    assert contrast["coefficient_names"] == list(FIXED_EFFECT_NAMES)
    assert contrast["control_weights"] == pytest.approx([1 / 3] * 3)
    assert contrast["covariance_source"] == (
        "complete_mixedlm_fixed_effect_covariance"
    )
    assert contrast["reference_distribution"] == "standard_normal_z"


@pytest.mark.tier3
def test_checkpoint3_component_orchestration_emits_only_frozen_families(
    monkeypatch: pytest.MonkeyPatch,
):
    registry = build_component_registry()
    rng = np.random.default_rng(99)
    observations = {
        component["component_id"]: [
            {"run_id": f"run-{run:02d}"} for run in range(24)
        ]
        for component in registry["components"]
    }
    cells = {}
    differences = {}
    for component in registry["components"]:
        component_id = component["component_id"]
        value = rng.normal(size=(24, 2, 4))
        value[:, :, 1:] += np.asarray([0.2, 0.4, 0.7])[None, None, :]
        cells[component_id] = value
        active = (72, 80, 90, 120).index(
            component["active_condition_hz"]
        )
        controls = [
            (72, 80, 90, 120).index(condition)
            for condition in component["final_control_conditions_hz"]
        ]
        differences[component_id] = (
            value[:, :, active] - np.mean(value[:, :, controls], axis=2)
        )
    monkeypatch.setattr(
        scientific_service,
        "fit_recording_condition_lmm",
        lambda rows, recording: {
            "status": "complete",
            "run_count": len({row["run_id"] for row in rows}),
            "observation_count": len(rows),
        },
    )
    monkeypatch.setattr(
        scientific_service,
        "design_contrast",
        lambda model, *, stream, contrast_id, **kwargs: {
            "status": "complete",
            "contrast_id": contrast_id,
            "estimate_db": 0.5 if stream == "sd" else 0.6,
            "p_value": 0.02 if stream == "sd" else 0.03,
        },
    )
    result = scientific_service._compute_component_statistics(
        {
            "ordered_authority": [
                {"run_id": f"run-{run:02d}"} for run in range(24)
            ],
            "component_registry": registry,
            "observations": observations,
            "run_component_cells_db": cells,
            # D-149: per-channel Run cells (all channels equal) for the Fp1/Fp2 region.
            "run_component_channels_linear": {
                key: np.repeat(np.power(10.0, np.asarray(value) / 10.0)[..., None], 16, axis=-1)
                for key, value in cells.items()
            },
            "run_differences_db": differences,
        }
    )
    assert len(result["primary_component_results"]) == 12
    assert len(result["lmm_sensitivity"]) == 12
    assert len(result["anovas"]) == 12
    assert len(result["wilcoxon_robustness"]) == 12
    assert len(result["friedman"]) == 12
    # D-78: the six confirmatory families, on every data form; raw decides.
    raw_families = result["confirmatory_by_form"]["raw"]["families"]
    assert set(raw_families) == {"H1", "H2a.1", "H2a.2", "H2a.3", "H2b.2", "H2b.3"}
    assert all(
        all(
            count == (12 if influence["full_24_run_primary"][stream]["analysis_basis"] == "reversal_pair_means" else 24)
            for stream, count in influence["omission_count_by_recording"].items()
        )
        for influence in result["influence"].values()
    )
    assert not {
        "tost",
        "w_tost",
        "mne_clusters",
        "pointwise_fdr",
    } & set(result)
