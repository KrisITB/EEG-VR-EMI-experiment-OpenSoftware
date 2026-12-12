from __future__ import annotations

from copy import deepcopy

import numpy as np

from eeg.analysis import scientific_service
from eeg.analysis.components import build_component_registry


def _inputs(*, observation_copies: int = 1) -> dict:
    registry = build_component_registry()
    run_ids = [f"run-{index:02d}" for index in range(1, 25)]
    observations = {}
    cells = {}
    differences = {}
    for component_index, component in enumerate(registry["components"]):
        component_id = component["component_id"]
        observations[component_id] = [
            {
                "run_id": run_id,
                "duplicate": duplicate,
            }
            for run_id in run_ids
            for duplicate in range(observation_copies)
        ]
        component_cells = np.zeros((24, 2, 4), dtype=float)
        active_index = (72, 80, 90, 120).index(component["active_condition_hz"])
        control_indices = [
            (72, 80, 90, 120).index(value)
            for value in component["final_control_conditions_hz"]
        ]
        vector = 0.4 + 0.01 * component_index + np.linspace(-0.1, 0.1, 24)
        component_cells[:, 0, active_index] = vector
        component_cells[:, 1, active_index] = vector + 0.05
        cells[component_id] = component_cells
        differences[component_id] = (
            component_cells[:, :, active_index]
            - np.mean(component_cells[:, :, control_indices], axis=2)
        )
    return {
        "ordered_authority": [{"run_id": run_id} for run_id in run_ids],
        "component_registry": registry,
        "observations": observations,
        "run_component_cells_db": cells,
        # D-149: the per-channel Run cells (all channels equal here) give the Fp1/Fp2 region.
        "run_component_channels_linear": {
            key: np.repeat(np.power(10.0, value / 10.0)[..., None], 16, axis=-1)
            for key, value in cells.items()
        },
        "run_differences_db": differences,
    }


def _patch_supporting_methods(monkeypatch, *, lmm_status: str) -> None:
    monkeypatch.setattr(
        scientific_service,
        "fit_recording_condition_lmm",
        lambda rows, recording: {"status": lmm_status, "reason_code": "forced_test_state"},
    )
    monkeypatch.setattr(
        scientific_service,
        "design_contrast",
        lambda model, *, stream, contrast_id, **kwargs: {
            "status": "complete" if model["status"] == "complete" else "failed_closed",
            "contrast_id": contrast_id,
            "estimate_db": 99.0,
            "p_value": 0.0,
        },
    )
    monkeypatch.setattr(
        scientific_service,
        "wilcoxon_hodges_lehmann",
        lambda values: {
            "schema_version": "experiment1_wilcoxon_hodges_lehmann.v2",
            "status": "complete",
            "p_value": 0.01,
            "hodges_lehmann_pseudomedian_db": float(np.median(values)),
        },
    )
    monkeypatch.setattr(
        scientific_service,
        "repeated_measures_anova_refresh",
        lambda values: {
            "status": "complete",
            "effects": {"condition": {"p_value_greenhouse_geisser": 0.2}},
        },
    )
    monkeypatch.setattr(
        scientific_service,
        "friedman_four_condition",
        lambda values: {"status": "complete", "p_value": 0.4},
    )


def test_primary_and_robustness_cover_all_12_components_on_each_recording(
    monkeypatch,
) -> None:
    _patch_supporting_methods(monkeypatch, lmm_status="failed_closed")
    result = scientific_service._compute_component_statistics(_inputs())

    assert len(result["primary_component_results"]) == 12
    assert len(result["wilcoxon_robustness"]) == 12
    assert len(result["influence"]) == 12
    assert len(result["anovas"]) == 12
    assert len(result["friedman"]) == 12
    # D-78: the decisions are the six confirmatory families, not a per-harmonic view.
    families = result["confirmatory_by_form"]["raw"]["families"]
    assert set(families) == {"H1", "H2a.1", "H2a.2", "H2a.3", "H2b.2", "H2b.3"}
    assert all(family["status"] == "complete" for family in families.values())
    assert "primary_families" not in result
    assert all(
        "primary_decision" not in component and "joint" not in component
        for component in result["primary_component_results"].values()
    )
    assert all(
        "decisions" not in family
        for family in result["wilcoxon_robustness_by_d78_family"].values()
    )


def test_failed_lmm_sensitivity_does_not_change_valid_primary(monkeypatch) -> None:
    inputs = _inputs()
    _patch_supporting_methods(monkeypatch, lmm_status="failed_closed")
    failed_lmm = scientific_service._compute_component_statistics(inputs)
    _patch_supporting_methods(monkeypatch, lmm_status="complete")
    complete_lmm = scientific_service._compute_component_statistics(inputs)

    assert failed_lmm["primary_component_results"] == complete_lmm[
        "primary_component_results"
    ]
    assert all(
        fit["status"] == "failed_closed"
        for model in failed_lmm["lmm_sensitivity"].values()
        for fit in model.values()
    )


def test_primary_uses_run_vectors_not_epoch_observation_count(monkeypatch) -> None:
    _patch_supporting_methods(monkeypatch, lmm_status="failed_closed")
    ordinary = scientific_service._compute_component_statistics(_inputs())
    duplicated = scientific_service._compute_component_statistics(
        _inputs(observation_copies=9)
    )
    assert ordinary["primary_component_results"] == duplicated[
        "primary_component_results"
    ]


def test_invalid_primary_is_not_rescued_by_valid_supporting_methods(monkeypatch) -> None:
    inputs = _inputs()
    broken_id = "condition_72_h1"
    inputs["run_differences_db"][broken_id] = deepcopy(
        inputs["run_differences_db"][broken_id]
    )
    inputs["run_differences_db"][broken_id][0, 0] = np.nan
    _patch_supporting_methods(monkeypatch, lmm_status="complete")

    result = scientific_service._compute_component_statistics(inputs)

    pathways = result["primary_component_results"][broken_id]["pathways"]
    assert pathways["sd"]["evaluable"] is False
    assert "primary_families" not in result
    assert all(
        "primary_decision" not in component
        for component in result["primary_component_results"].values()
    )


def test_global_run_level_null_has_zero_primary_rejections_despite_lmm_signal(
    monkeypatch,
) -> None:
    inputs = _inputs()
    for component_id in inputs["run_differences_db"]:
        inputs["run_differences_db"][component_id][:] = 0.0
        inputs["run_component_cells_db"][component_id][:] = 0.0
        inputs["run_component_channels_linear"][component_id][:] = 1.0  # 0 dB on every channel (D-149)
    _patch_supporting_methods(monkeypatch, lmm_status="complete")

    result = scientific_service._compute_component_statistics(inputs)

    families = result["confirmatory_by_form"]["raw"]["families"]
    decisions = [
        decision for family in families.values() for decision in family["decisions"].values()
    ]
    assert decisions.count("reject_h0") == 0
    assert len(decisions) == 48  # D-149: six families of eight
