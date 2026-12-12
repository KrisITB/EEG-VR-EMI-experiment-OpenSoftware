"""D-54 (human researcher, 2026-09-30, option A): the D-44 noise floor is
computed AFTER collection, from the collected data, by a result-independent
rule (FR-03 closure).  Analytic known-PSD cases, missing/invalid inputs,
identity/digest, saved-output round trip, and the render layer.
"""

from __future__ import annotations

import copy
import json
import math
from pathlib import Path

import numpy as np
import pytest

from eeg.analysis.components import build_component_registry
from eeg.analysis.noise_floor import (
    D54_ARTIFACT_RELATIVE_PATH,
    D54_POLICY_ID,
    NEIGHBOURHOOD_INNER_HZ,
    NEIGHBOURHOOD_OUTER_HZ,
    build_noise_floor_sensitivity,
    neighbourhood_bin_mask,
    neighbourhood_median_psd,
    pooled_retained_epoch_psd,
    verify_noise_floor_sensitivity,
)
from eeg.analysis.sensitivity_table import component_gain_linear

FREQ = np.arange(501, dtype="<f8") * 0.25  # the frozen primary 0.25 Hz grid


def _flat_inputs(level: float = 2.0, *, wireless_nan_above: float = 62.5) -> dict:
    """24 Runs x (sd, wireless) x 4 conditions x 16 channels x 501 bins."""
    psd = np.full((24, 2, 4, 16, 501), level, dtype="<f8")
    psd[:, 1, :, :, FREQ > wireless_nan_above] = np.nan
    return {
        "run_psd_linear_uv2_per_hz": psd,
        "frequency_hz": FREQ.copy(),
        "ordered_authority": [
            {"run_id": f"run_{i:03d}", "run_feature_id": f"rf_{i:03d}"}
            for i in range(1, 25)
        ],
    }


DATASET = {"dataset_id": "dataset_test_001"}


# --- neighbourhood definition ------------------------------------------------

def test_neighbourhood_constants_are_the_preregistered_ones() -> None:
    assert (NEIGHBOURHOOD_INNER_HZ, NEIGHBOURHOOD_OUTER_HZ) == (1.0, 4.0)


def test_neighbourhood_mask_boundaries_are_1_to_4_hz_either_side() -> None:
    mask = neighbourhood_bin_mask(FREQ, 20.0)
    chosen = FREQ[mask]
    expected = np.concatenate([np.arange(16.0, 19.0001, 0.25), np.arange(21.0, 24.0001, 0.25)])
    assert np.array_equal(chosen, expected)
    # inside +/-1 Hz excluded, beyond 4 Hz excluded
    for f in (19.25, 19.5, 19.75, 20.0, 20.25, 20.75, 15.75, 24.25):
        assert f not in chosen


# --- estimator on known PSDs -------------------------------------------------

def test_flat_psd_floor_equals_the_level() -> None:
    psd = np.full((16, 501), 3.5)
    result = neighbourhood_median_psd(FREQ, psd, 45.0)
    assert result["median_psd_uv2_per_hz"] == pytest.approx(3.5)
    assert result["bin_count"] == 26


def test_peak_inside_excluded_band_does_not_change_the_floor() -> None:
    psd = np.full((16, 501), 1.0)
    inside = np.abs(FREQ - 45.0) < 1.0
    psd[:, inside] = 1.0e6  # a huge line at the target and to +/-0.75 Hz
    result = neighbourhood_median_psd(FREQ, psd, 45.0)
    assert result["median_psd_uv2_per_hz"] == pytest.approx(1.0)


def test_peaks_just_outside_4_hz_do_not_change_the_floor() -> None:
    psd = np.full((16, 501), 1.0)
    psd[:, np.abs(FREQ - 45.0) > 4.0 + 1e-9] = 1.0e6
    assert neighbourhood_median_psd(FREQ, psd, 45.0)["median_psd_uv2_per_hz"] == pytest.approx(1.0)


def test_median_is_robust_to_a_minority_of_line_bins_in_the_neighbourhood() -> None:
    psd = np.full((16, 501), 2.0)
    psd[:, np.isclose(FREQ, 42.0)] = 1.0e6
    psd[:, np.isclose(FREQ, 48.0)] = 1.0e6
    assert neighbourhood_median_psd(FREQ, psd, 45.0)["median_psd_uv2_per_hz"] == pytest.approx(2.0)


def test_floor_is_median_over_bins_then_mean_over_channels() -> None:
    psd = np.ones((16, 501))
    psd[0] = 3.0  # channel 0 floor 3, the other fifteen 1
    result = neighbourhood_median_psd(FREQ, psd, 30.0)
    assert result["median_psd_uv2_per_hz"] == pytest.approx((3.0 + 15 * 1.0) / 16)


@pytest.mark.parametrize(
    "psd_factory,reason",
    [
        (lambda: None, "missing"),
        (lambda: np.full((16, 100), 1.0), "shape"),
        (lambda: np.where(np.isclose(FREQ, 44.0), np.nan, 1.0) * np.ones((16, 501)), "not finite"),
        (lambda: np.zeros((16, 501)), "not positive"),
        (lambda: -np.ones((16, 501)), "not positive"),
    ],
)
def test_invalid_input_is_not_evaluable_with_reason(psd_factory, reason) -> None:
    result = neighbourhood_median_psd(FREQ, psd_factory(), 45.0)
    assert result["median_psd_uv2_per_hz"] is None
    assert reason in result["reason"]


def test_neighbourhood_outside_the_frequency_range_is_not_evaluable() -> None:
    result = neighbourhood_median_psd(FREQ[:251], np.ones((16, 251)), 62.0)
    assert result["median_psd_uv2_per_hz"] is None
    assert "outside" in result["reason"] or "incomplete" in result["reason"]


# --- pooling ------------------------------------------------------------------

def test_pooling_is_the_equal_weight_mean_over_runs_and_conditions() -> None:
    rng = np.random.default_rng(1)
    psd = rng.uniform(1.0, 2.0, size=(24, 2, 4, 16, 501))
    pooled = pooled_retained_epoch_psd(psd)
    assert pooled.shape == (2, 16, 501)
    assert np.allclose(pooled[1, 3, 10], psd[:, 1, :, 3, 10].mean())


# --- the full table -----------------------------------------------------------

def test_flat_campaign_gives_twelve_components_two_rails_with_known_amplitudes() -> None:
    artifact = build_noise_floor_sensitivity(_flat_inputs(2.0), DATASET)
    assert artifact["status"] == "complete"
    assert artifact["policy_id"] == D54_POLICY_ID
    rows = artifact["rows"]
    assert len(rows) == 12
    registry = {c["component_id"]: c for c in build_component_registry()["components"]}
    for row in rows:
        gains = component_gain_linear(registry[row["component_id"]])
        for rail, gain in (("sd", gains["sd_gain_linear"]), ("wireless", gains["wireless_gain_linear"])):
            cell = row["rails"][rail]
            if gain and gain > 0:
                assert cell["status"] == "evaluable"
                # median PSD 2.0 uV^2/Hz x 1.0 Hz target band -> sqrt(2)/|G|
                assert cell["minimum_detectable_amplitude_uv"] == pytest.approx(math.sqrt(2.0) / gain)
                assert cell["observed_noise_floor_psd_uv2_per_hz"] == pytest.approx(2.0)
                assert cell["floor_band_power_uv2"] == pytest.approx(2.0)
            else:
                assert cell["status"] == "not_evaluable"


def test_artifact_records_input_identity_and_assumptions() -> None:
    artifact = build_noise_floor_sensitivity(_flat_inputs(), DATASET)
    identity = artifact["input_identity"]
    assert identity["dataset_id"] == "dataset_test_001"
    assert identity["rails"] == ["sd", "wireless"]
    assert identity["accepted_run_count"] == 24
    assert identity["retained_epoch_count"] == {"sd": 24 * 96, "wireless": 24 * 96}
    assert identity["planned_epoch_count_per_rail"] == 24 * 96
    assert identity["conditions_pooled"] == [72, 80, 90, 120]
    assert identity["welch_policy_id"] == "phase7b_welch_full_10s_four_segment.v2"
    assert identity["neighbourhood_hz"] == {"inner_exclusion_hz": 1.0, "outer_hz": 4.0}
    assert len(identity["run_feature_ids"]) == 24
    assert artifact["digest"]["input_array_sha256"].startswith("sha256:")
    assert artifact["digest"]["identity_sha256"].startswith("sha256:")
    assert artifact["digest"]["result_sha256"].startswith("sha256:")
    assumptions = artifact["assumptions"]
    for key in ("aggregation", "target_band_width_hz", "amplitude_formula",
                "transfer_model", "pre_experiment_measurement_used"):
        assert key in assumptions
    assert assumptions["pre_experiment_measurement_used"] is False


def test_digest_is_deterministic_and_sensitive_to_the_data() -> None:
    a = build_noise_floor_sensitivity(_flat_inputs(2.0), DATASET)
    b = build_noise_floor_sensitivity(_flat_inputs(2.0), DATASET)
    c = build_noise_floor_sensitivity(_flat_inputs(2.5), DATASET)
    assert a["digest"] == b["digest"]
    assert a["digest"]["input_array_sha256"] != c["digest"]["input_array_sha256"]


def test_verify_accepts_untouched_and_rejects_tampered_artifact() -> None:
    artifact = build_noise_floor_sensitivity(_flat_inputs(), DATASET)
    assert verify_noise_floor_sensitivity(artifact) == (True, None)
    tampered = copy.deepcopy(artifact)
    tampered["input_identity"]["dataset_id"] = "other"
    ok, reason = verify_noise_floor_sensitivity(tampered)
    assert ok is False and "digest" in reason
    tampered = copy.deepcopy(artifact)
    tampered["rows"][0]["rails"]["sd"]["minimum_detectable_amplitude_uv"] = 0.0
    ok, reason = verify_noise_floor_sensitivity(tampered)
    assert ok is False and "digest" in reason


def test_missing_psd_input_is_not_evaluable_never_gains_only() -> None:
    artifact = build_noise_floor_sensitivity({"ordered_authority": []}, DATASET)
    assert artifact["status"] == "not_evaluable"
    assert "run_psd_linear_uv2_per_hz" in artifact["reason"]
    assert len(artifact["rows"]) == 12
    for row in artifact["rows"]:
        for cell in row["rails"].values():
            assert cell["status"] == "not_evaluable"
            assert cell["minimum_detectable_amplitude_uv"] is None
            assert cell["reason"]
    assert verify_noise_floor_sensitivity(artifact) == (True, None)


def test_invalid_shape_pooled_input_is_not_evaluable() -> None:
    bad = _flat_inputs()
    bad["run_psd_linear_uv2_per_hz"] = bad["run_psd_linear_uv2_per_hz"][:10]
    artifact = build_noise_floor_sensitivity(bad, DATASET)
    assert artifact["status"] == "not_evaluable" and "shape" in artifact["reason"]


def test_nan_inside_one_neighbourhood_fails_only_that_target() -> None:
    inputs = _flat_inputs()
    # SD alias for condition_72_h3 is 34 Hz -> neighbourhood includes 31.0 Hz
    inputs["run_psd_linear_uv2_per_hz"][0, 0, 0, 0, int(31.0 / 0.25)] = np.nan
    artifact = build_noise_floor_sensitivity(inputs, DATASET)
    cells = {r["component_id"]: r["rails"]["sd"] for r in artifact["rows"]}
    assert cells["condition_72_h3"]["status"] == "not_evaluable"
    assert "not finite" in cells["condition_72_h3"]["reason"]
    assert cells["condition_80_h1"]["status"] == "evaluable"
    assert artifact["status"] == "partial"


def test_zero_modelled_gain_is_reported_not_evaluable_with_reason(monkeypatch) -> None:
    import eeg.analysis.noise_floor as nf

    monkeypatch.setattr(
        nf, "component_gain_linear",
        lambda component: {"sd_gain_linear": 0.0, "wireless_gain_linear": None},
    )
    artifact = nf.build_noise_floor_sensitivity(_flat_inputs(), DATASET)
    cell = artifact["rows"][0]["rails"]["sd"]
    assert cell["status"] == "not_evaluable" and "gain" in cell["reason"]
    cell = artifact["rows"][0]["rails"]["wireless"]
    assert cell["status"] == "not_evaluable" and "gain" in cell["reason"]


def test_artifact_is_json_serialisable_and_path_constant() -> None:
    artifact = build_noise_floor_sensitivity(_flat_inputs(), DATASET)
    json.dumps(artifact)
    assert D54_ARTIFACT_RELATIVE_PATH == "outputs/reporting_support/d44_noise_floor_sensitivity.v1.json"


# --- FR-03 review-response tests (F5) -----------------------------------------

@pytest.mark.parametrize("boundary_offset_hz", [1.0, 4.0])
def test_bins_at_exactly_1_and_4_hz_are_included_by_the_estimator(
    boundary_offset_hz: float,
) -> None:
    """Distinct values on the exact boundary bins change the median only if
    those bins are in the neighbourhood: 11 interior + 2 boundary high bins
    of 26 gives 50.5 when included (would be 1.0 if the boundary were dropped)."""

    target = 30.0
    psd = np.ones((16, 501))
    for d in np.arange(1.25, 3.76, 0.25):  # 11 interior bins on the upper side
        psd[:, np.isclose(FREQ, target + d)] = 100.0
    for sign in (-1.0, 1.0):
        psd[:, np.isclose(FREQ, target + sign * boundary_offset_hz)] = 100.0
    result = neighbourhood_median_psd(FREQ, psd, target)
    assert result["bin_count"] == 26
    assert result["median_psd_uv2_per_hz"] == pytest.approx(50.5)


def test_bins_just_inside_1_hz_and_just_beyond_4_hz_are_excluded_by_the_estimator() -> None:
    target = 30.0
    psd = np.ones((16, 501))
    for d in np.arange(1.25, 3.76, 0.25):  # 11 interior high bins (of 26)
        psd[:, np.isclose(FREQ, target + d)] = 100.0
    for d in (0.75, 4.25):  # excluded bins, both sides
        for sign in (-1.0, 1.0):
            psd[:, np.isclose(FREQ, target + sign * d)] = 100.0
    result = neighbourhood_median_psd(FREQ, psd, target)
    assert result["median_psd_uv2_per_hz"] == pytest.approx(1.0)


def test_rail_order_sd_first_then_wireless_in_the_saved_artifact() -> None:
    """Different PSD levels per rail: the sd cell must carry the rail-0 level
    and the wireless cell the rail-1 level."""

    inputs = _flat_inputs(2.0)
    inputs["run_psd_linear_uv2_per_hz"][:, 1, :, :, FREQ <= 62.5] = 8.0
    artifact = build_noise_floor_sensitivity(inputs, DATASET)
    for row in artifact["rows"]:
        sd, wireless = row["rails"]["sd"], row["rails"]["wireless"]
        assert sd["observed_noise_floor_psd_uv2_per_hz"] == pytest.approx(2.0)
        assert wireless["observed_noise_floor_psd_uv2_per_hz"] == pytest.approx(8.0)


def test_artifact_assumptions_record_epoch_count_derivation_and_notch_note() -> None:
    artifact = build_noise_floor_sensitivity(_flat_inputs(), DATASET)
    assumptions = artifact["assumptions"]
    assert "planned: 24 per cell" in assumptions["retained_epoch_count_note"]
    # D-96: B: an SD cell may retain 23 epochs; the count is per rail and the pool weighs epochs.
    assert "D-96: B" in assumptions["retained_epoch_count_note"]
    assert "23 on SD under D-96: B" in assumptions["aggregation"]
    assert "every retained epoch weighs the same" in assumptions["aggregation"]
    # D-79: the deciding form is raw (no notch).
    assert "D-79" in assumptions["notch_and_amplitude_note"]
    assert "raw, with no notch" in assumptions["notch_and_amplitude_note"]
    assert "sqrt(power)" in assumptions["notch_and_amplitude_note"]
    assert artifact["input_identity"]["retained_epoch_count"] == {"sd": 24 * 96, "wireless": 24 * 96}


def test_a_23_epoch_sd_cell_is_weighted_by_its_epochs_in_the_pool() -> None:
    """D-96: B with D-54 "over all retained epochs": every retained epoch weighs the same, so a
    23-epoch SD cell weighs 23/24 of a full cell."""
    psd = np.full((24, 2, 4, 16, 501), 2.0, dtype="<f8")
    psd[0, 0, 1] = 4.0  # Run 1, SD, 80 Hz: a cell that rests on 23 epochs, value as saved
    counts = np.full((24, 2, 4), 24, dtype=int)
    counts[0, 0, 1] = 23
    pooled = pooled_retained_epoch_psd(psd, counts)
    assert pooled[0, 0, 0] == pytest.approx((95 * 24 * 2.0 + 23 * 4.0) / (95 * 24 + 23))
    assert pooled[1, 0, 0] == pytest.approx(2.0)
    # Without counts (every cell 24) the pool is the plain mean of the cells.
    assert pooled_retained_epoch_psd(psd)[0, 0, 0] == pytest.approx((95 * 2.0 + 4.0) / 96)


def test_the_retained_epoch_count_is_per_rail_from_the_prepared_counts() -> None:
    inputs = _flat_inputs()
    counts = np.full((24, 2, 4), 24, dtype=int)
    counts[0, 0, 1] = 23
    inputs["run_psd_used_epoch_count"] = counts
    artifact = build_noise_floor_sensitivity(inputs, DATASET)
    identity = artifact["input_identity"]
    assert identity["retained_epoch_count"] == {"sd": 24 * 96 - 1, "wireless": 24 * 96}
    assert identity["retained_epoch_count_source"] == "prepared_input_counts"
    assert artifact["digest"]["input_array_sha256"] != build_noise_floor_sensitivity(_flat_inputs(), DATASET)["digest"]["input_array_sha256"]


def test_malformed_retained_epoch_counts_make_the_table_not_evaluable() -> None:
    inputs = _flat_inputs()
    inputs["run_psd_used_epoch_count"] = np.full((24, 2, 4), 25, dtype=int)
    artifact = build_noise_floor_sensitivity(inputs, DATASET)
    assert artifact["status"] == "not_evaluable" and "retained-epoch counts" in artifact["reason"]
