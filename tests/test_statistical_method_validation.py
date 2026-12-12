from __future__ import annotations

import numpy as np
import pytest

from eeg.analysis.scientific_stats import wilcoxon_hodges_lehmann
from eeg.testing.statistical_method_validation import (
    REPRESENTATIVE_COMPONENTS,
    condition_time_contrast_by_run,
    evaluate_run_methods,
    generate_analysis_ready_component,
    stable_seed,
    validation_identity,
)


def test_validation_seed_is_stable_and_identity_sensitive() -> None:
    first = stable_seed("S0", 1, "condition_72_h1", True)
    assert first == stable_seed("S0", 1, "condition_72_h1", True)
    assert first != stable_seed("S0", 2, "condition_72_h1", True)
    assert validation_identity()["root_seed"] == 2026081601


@pytest.mark.parametrize(
    ("label", "expected_count"),
    [("one_control", 1), ("two_controls", 2), ("three_controls", 3)],
)
def test_generator_uses_all_current_control_count_geometries(
    label: str, expected_count: int
) -> None:
    dataset = generate_analysis_ready_component(
        "S1_modest_positive",
        0,
        REPRESENTATIVE_COMPONENTS[label],
        heterogeneous=True,
    )
    assert dataset["complete"] is True
    assert len(dataset["control_conditions_hz"]) == expected_count
    assert dataset["run_cells_db"].shape == (24, 2, 4)
    assert dataset["run_differences_db"].shape == (24, 2)
    assert len(dataset["observations"]) == 24 * 96 * 2


def test_exact_zero_scenarios_are_generator_truth_not_estimator_backsolves() -> None:
    expected = {
        "S13_exact_zero_null": (0.0, "exact_zero_variance_null", 1.0),
        "S14_exact_zero_positive": (0.5, "exact_zero_variance_positive", 0.0),
        "S15_exact_zero_negative": (-0.5, "exact_zero_variance_negative", 1.0),
    }
    for scenario, (value, status, p_value) in expected.items():
        dataset = generate_analysis_ready_component(
            scenario,
            0,
            REPRESENTATIVE_COMPONENTS["three_controls"],
            heterogeneous=True,
        )
        assert np.array_equal(dataset["run_differences_db"], np.full((24, 2), value))
        result = evaluate_run_methods(dataset, include_wilcoxon=False)
        for stream in ("sd", "wireless"):
            assert result["primary"][stream]["status"] == status
            assert result["primary"][stream]["p_value"] == p_value


def test_missing_paired_input_fails_closed_without_complete_case_substitution() -> None:
    dataset = generate_analysis_ready_component(
        "S12_missing_input",
        0,
        REPRESENTATIVE_COMPONENTS["three_controls"],
        heterogeneous=True,
    )
    assert dataset["complete"] is False
    assert dataset["missing_identity"] == {
        "run_id": "run_024",
        "epoch_index": 95,
        "condition_hz": dataset["missing_identity"]["condition_hz"],
    }
    result = evaluate_run_methods(dataset, include_wilcoxon=False)
    assert result["joint"]["evaluable"] is False
    assert result["primary"]["sd"]["reason_code"] == "primary_run_difference_nonfinite"


def test_frozen_odd_even_reversal_cancels_linear_time_contrast_in_grand_mean() -> None:
    for component_id in REPRESENTATIVE_COMPONENTS.values():
        contrasts = condition_time_contrast_by_run(component_id)
        assert contrasts.shape == (24,)
        assert float(np.mean(contrasts)) == pytest.approx(0.0, abs=1e-15)
        assert np.allclose(contrasts[0::2], -contrasts[1::2], rtol=0.0, atol=1e-15)


def test_wilcoxon_existing_exact_policy_handles_equal_positive_differences() -> None:
    result = wilcoxon_hodges_lehmann(np.full(24, 0.5))
    assert result["status"] == "complete"
    assert result["zero_count"] == 0
    assert result["positive_count"] == 24
    assert result["hodges_lehmann_pseudomedian_db"] == 0.5
    assert result["p_value"] == pytest.approx(1.0 / (2**24))


def test_validation_wilcoxon_matches_production_p_and_hl_without_interval_cost() -> None:
    dataset = generate_analysis_ready_component(
        "S1_modest_positive",
        17,
        REPRESENTATIVE_COMPONENTS["two_controls"],
        heterogeneous=True,
    )
    validation = evaluate_run_methods(dataset, include_wilcoxon=True)["robustness"]
    for stream_index, stream in enumerate(("sd", "wireless")):
        production = wilcoxon_hodges_lehmann(dataset["run_differences_db"][:, stream_index])
        assert validation[stream]["p_value"] == production["p_value"]
        assert validation[stream]["hodges_lehmann_pseudomedian_db"] == production[
            "hodges_lehmann_pseudomedian_db"
        ]
        assert validation[stream]["production_interval_inversion_executed"] is False


def test_d78_four_test_six_family_calibration_refuses_after_d149() -> None:
    """D-149: the four-test calibration would no longer calibrate the eight-test
    families; it refuses clearly (no silent four-test run) and names the
    channel-level calibration that replaces it."""

    from eeg.testing.statistical_method_validation import (
        FourTestCalibrationSuperseded,
        main,
        modelled_effects_db,
        primary_validation_suite,
        six_family_calibration,
    )

    for call in (
        lambda: six_family_calibration(40, power_repetitions=20, amplitude_multiples=(10.0,)),
        lambda: main(["--six-family", "--repetitions", "40"]),
        lambda: primary_validation_suite(stage2_repetitions=1, stage3_repetitions=1, holm_repetitions=1),
    ):
        with pytest.raises(FourTestCalibrationSuperseded) as raised:
            call()
        message = str(raised.value)
        assert "D-149" in message
        assert "eeg.testing.channel_level_calibration" in message
    effects = modelled_effects_db(1.0)
    assert effects[("condition_120_h1", "wireless")] < 0.01
    assert effects[("condition_72_h1", "sd")] > 1.0


@pytest.mark.tier1
def test_validation_harness_does_not_name_the_dropped_run_epoch_term() -> None:
    """The per-recording model is Power_dB ~ Condition + Time + (1|Run); the Run:Epoch term was dropped."""

    import inspect

    from eeg.testing import statistical_method_validation as module

    assert "Run:Epoch" not in inspect.getsource(module)


def test_representative_geometries_are_the_former_picks_at_nominal_rates(monkeypatch, tmp_path) -> None:
    """Fix lane (pm256 F): with the declared record forced to nominal rates and factor 1 the picks
    are exactly the former fixed constants; at the committed declared rates each label still has
    its own control count (the former 72 Hz x 2 and 72 Hz x 1 picks now have two controls each)."""

    from eeg.analysis.components import build_component_registry
    from eeg.analysis import declared_rates as dr
    from eeg.testing.statistical_method_validation import representative_components
    from tests.declared_nominal_helpers import write_nominal_record

    declared = representative_components()
    counts = {c["component_id"]: len(c["final_control_conditions_hz"]) for c in build_component_registry()["components"]}
    assert {label: counts[cid] for label, cid in declared.items()} == {
        "one_control": 1, "two_controls": 2, "three_controls": 3,
    }
    monkeypatch.setattr(dr, "RECORD_PATH", write_nominal_record(tmp_path))
    assert representative_components() == {
        "one_control": "condition_72_h2",
        "two_controls": "condition_80_h3",
        "three_controls": "condition_72_h1",
    }
