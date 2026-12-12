"""D-78 / D-79 / D-80 analysis rebuild (Stage A): tests written first.

D-78 (human researcher, 2026-10-29, issue #2): six confirmatory families of
four -- H1 (SD card, unfolded 1st harmonic), H2a.1/.2/.3 (live stream, folded
harmonics 1-3), H2b.2/.3 (SD card, folded harmonics 2-3); Holm within each
family; every test is a within-recording "on minus collision-safe controls"
contrast with controls screened on the tested recording only; one number per
Run, one-sided over 24 Runs, or 12 reversal-pair means when that recording's
own run-order check trips. The difference of differences beside H2a is
supporting only. D-79: raw decides; HP+notch and HP+notch+LP40 support.
D-80: slice-level dependence table, descriptive only.
"""

from __future__ import annotations

import numpy as np
import pytest

from eeg.analysis.components import (
    build_component_registry,
    build_path_screened_control_registry,
    card_position_screen,
    path_screened_controls,
)
from eeg.analysis.confirmatory_families import (
    CONFIRMATORY_FAMILIES,
    D78_FAMILIES,
    DATA_FORMS,
    DECIDING_FORM,
    compute_confirmatory_families,
    compute_difference_of_differences,
    within_recording_contrast,
)
from eeg.analysis.slice_dependence import slice_dependence_summary
from eeg.analysis.scientific_policy import (
    SCIENTIFIC_ANALYSIS_POLICY_ID,
    SCIENTIFIC_ANALYSIS_POLICY_ID_V3,
    SCIENTIFIC_ANALYSIS_POLICY_ID_V4,
    scientific_analysis_policy,
    scientific_analysis_policy_v3,
)

pytestmark = pytest.mark.tier1

RUN_IDS = [f"run_{index:03d}" for index in range(1, 25)]

# Per-recording collision-safe controls (harmonics 1-4 audited), screened on the
# tested recording only (D-78). F (pm256/pm262): at the declared display rates with
# the 1.1 Hz guard (1.0 Hz + 0.1 Hz margin); the pm256 contract's section-2 table.
EXPECTED_CONTROLS = {
    ("condition_72_h1", "wireless"): [80, 120],
    ("condition_72_h1", "sd"): [80, 120],
    ("condition_80_h1", "wireless"): [72, 90, 120],
    ("condition_80_h1", "sd"): [72, 90, 120],
    ("condition_90_h1", "wireless"): [120],
    ("condition_90_h1", "sd"): [72, 120],
    ("condition_120_h1", "wireless"): [72, 80, 90],
    ("condition_120_h1", "sd"): [72, 80, 90],
    ("condition_72_h2", "wireless"): [80, 120],
    ("condition_72_h2", "sd"): [80, 90, 120],
    ("condition_80_h2", "wireless"): [120],
    ("condition_80_h2", "sd"): [72, 120],
    ("condition_90_h2", "wireless"): [80, 120],
    ("condition_90_h2", "sd"): [80, 120],
    ("condition_120_h2", "wireless"): [72, 90],
    ("condition_120_h2", "sd"): [72, 90],
    ("condition_72_h3", "wireless"): [120],
    ("condition_72_h3", "sd"): [80, 90, 120],
    ("condition_80_h3", "wireless"): [72, 90],
    ("condition_80_h3", "sd"): [72, 90],
    ("condition_90_h3", "wireless"): [80, 120],
    ("condition_90_h3", "sd"): [72, 80, 120],
    ("condition_120_h3", "wireless"): [72, 80],
    ("condition_120_h3", "sd"): [72, 80],
}


# ---------------------------------------------------------------- registry


def test_controls_are_screened_on_the_tested_recording_only() -> None:
    for (component_id, path), expected in EXPECTED_CONTROLS.items():
        condition = int(component_id.split("_")[1])
        harmonic = int(component_id[-1])
        assert path_screened_controls(condition, harmonic, path) == expected, (
            component_id, path,
        )


def test_path_screened_registry_is_versioned_and_leaves_v1_untouched() -> None:
    v1 = build_component_registry()
    v2 = build_path_screened_control_registry()
    assert v1["registry_id"] == "experiment1_h1_h3_declared_rate_controls.v3"
    assert v2["registry_id"] != v1["registry_id"]
    assert v2["selection_uses_observed_spectra"] is False
    assert v2["control_screening"] == "tested_recording_only"
    assert v2["registry_digest"].startswith("sha256:")
    by_id = {row["component_id"]: row for row in v2["components"]}
    assert set(by_id) == {row["component_id"] for row in v1["components"]}
    for (component_id, path), expected in EXPECTED_CONTROLS.items():
        entry = by_id[component_id]["by_recording"][path]
        assert entry["control_conditions_hz"] == expected
        assert entry["control_weights"] == {
            str(value): 1.0 / len(expected) for value in expected
        }


def test_card_position_screen_for_the_live_fold_positions() -> None:
    # 90 Hz h1 folds to 35 Hz on the live stream. On the card, 72 Hz's 3rd
    # harmonic aliases to 34 Hz (within the 1 Hz guard), so 72 is not a safe
    # card control at 35 Hz; the active 90 Hz has nothing near 35 Hz on the
    # card, so the card is clean there.
    screen = card_position_screen(90, 35.0)
    assert screen["card_clean_at_position"] is True
    assert screen["active_condition_collisions"] == []
    assert screen["control_conditions_hz"] == [80, 120]
    # 72 Hz h3 folds to 34 Hz on live; on the card 72 Hz h3 is ALSO at 34 Hz
    # (216 Hz -> 34 Hz at 250 sps): the card is not clean at that position.
    blocked = card_position_screen(72, 34.0)
    assert blocked["card_clean_at_position"] is False
    assert blocked["active_condition_collisions"]


# ---------------------------------------------------------------- families


def test_six_families_of_four_exactly_as_d78() -> None:
    # D-178: the six D-78 families are still defined and computed; four are confirmatory.
    assert [family["family_id"] for family in D78_FAMILIES] == [
        "H1", "H2a.1", "H2a.2", "H2a.3", "H2b.2", "H2b.3",
    ]
    assert [family["family_id"] for family in CONFIRMATORY_FAMILIES] == ["H1", "H2a.1", "H2a.2", "H2b.2"]
    recordings = {family["family_id"]: family["recording"] for family in D78_FAMILIES}
    assert recordings == {
        "H1": "sd", "H2a.1": "wireless", "H2a.2": "wireless",
        "H2a.3": "wireless", "H2b.2": "sd", "H2b.3": "sd",
    }
    harmonics = {family["family_id"]: family["harmonic"] for family in D78_FAMILIES}
    assert harmonics == {
        "H1": 1, "H2a.1": 1, "H2a.2": 2, "H2a.3": 3, "H2b.2": 2, "H2b.3": 3,
    }
    for family in D78_FAMILIES:
        assert family["member_component_ids"] == [
            f"condition_{condition}_h{family['harmonic']}"
            for condition in (72, 80, 90, 120)
        ]
        assert family["alpha"] == 0.05
        assert family["confirmatory"] is (family["harmonic"] != 3)
        assert family["multiplicity"] == (
            "holm_within_family" if family["confirmatory"] else "none_in_no_confirmatory_holm_family"
        )


def test_data_forms_raw_decides() -> None:
    assert DECIDING_FORM == "raw"
    assert [form["form_id"] for form in DATA_FORMS] == [
        "raw", "highpass_notch", "highpass_notch_lowpass40",
    ]
    roles = {form["form_id"]: form["role"] for form in DATA_FORMS}
    assert roles == {
        "raw": "deciding",
        "highpass_notch": "supporting",
        "highpass_notch_lowpass40": "supporting",
    }


def _cells(rng: np.random.Generator, effects: dict[tuple[str, str], float] | None = None) -> dict:
    """(24, 2[sd, wireless], 4) dB cells per component with optional effects."""

    effects = effects or {}
    cells = {}
    for component in build_component_registry()["components"]:
        component_id = component["component_id"]
        values = rng.normal(-15.0, 1.0, size=(24, 2, 4))
        active = (72, 80, 90, 120).index(int(component["active_condition_hz"]))
        for stream_index, stream in enumerate(("sd", "wireless")):
            values[:, stream_index, active] += effects.get((component_id, stream), 0.0)
        cells[component_id] = values
    return cells


def _regions(cells: dict, rng: np.random.Generator | None = None) -> dict:
    """D-149: both regions; the Fp1/Fp2 cells are independent null cells unless given."""

    rng = rng or np.random.default_rng(101)
    return {"whole_head": cells, "fp1_fp2": _cells(rng)}


def _key(component_id: str, region: str = "whole_head") -> str:
    return f"{component_id}@{region}"


def test_within_recording_contrast_uses_that_recordings_controls() -> None:
    cells = np.zeros((24, 2, 4))
    # condition_90_h1: SD controls 72 and 120; live control 120 only.
    cells[:, 0, :] = [1.0, 50.0, 7.0, 3.0]  # SD: 72, 80, 90, 120
    cells[:, 1, :] = [100.0, 100.0, 7.0, 5.0]  # wireless
    sd = within_recording_contrast(cells, "condition_90_h1", "sd")
    live = within_recording_contrast(cells, "condition_90_h1", "wireless")
    assert np.allclose(sd, 7.0 - (1.0 + 3.0) / 2.0)
    assert np.allclose(live, 7.0 - 5.0)


def test_strong_effect_rejects_in_its_own_family_only() -> None:
    rng = np.random.default_rng(7)
    cells = _cells(rng, {("condition_72_h1", "sd"): 6.0})
    result = compute_confirmatory_families(_regions(cells), RUN_IDS, form_id="raw")
    assert result["form_id"] == "raw"
    assert result["role"] == "deciding"
    h1 = result["families"]["H1"]
    assert h1["status"] == "complete"
    assert h1["decisions"][_key("condition_72_h1")] == "reject_h0"
    assert h1["decisions"][_key("condition_72_h1", "fp1_fp2")] == "fail_to_reject_h0"
    assert result["families"]["H2a.1"]["decisions"][_key("condition_72_h1")] == "fail_to_reject_h0"
    for family in result["families"].values():
        assert family["decisions_issued"] is family["confirmatory"]  # D-178
        assert set(family["adjusted_p_values"]) == set(family["member_test_ids"])


def test_holm_is_within_each_family_of_eight() -> None:
    rng = np.random.default_rng(11)
    cells = _cells(rng)
    result = compute_confirmatory_families(_regions(cells), RUN_IDS, form_id="raw")
    for family in result["families"].values():
        raw = family["raw_p_values"]
        assert len(raw) == 8
        ordered = sorted(raw, key=lambda key: (raw[key], key))
        running = 0.0
        for position, key in enumerate(ordered):
            running = max(running, min(1.0, (8 - position) * raw[key]))
            assert family["adjusted_p_values"][key] == pytest.approx(running)


def test_run_order_basis_is_decided_by_each_recordings_own_check() -> None:
    rng = np.random.default_rng(3)
    cells = _cells(rng)
    # A strong linear trend over Run order on the LIVE stream only, at the
    # active condition of condition_72_h1: live trips, SD does not.
    cells["condition_72_h1"][:, 1, 0] += np.linspace(0.0, 12.0, 24)
    result = compute_confirmatory_families(_regions(cells), RUN_IDS, form_id="raw")
    live = result["tests"]["H2a.1"][_key("condition_72_h1")]
    card = result["tests"]["H1"][_key("condition_72_h1")]
    assert live["analysis_basis"] == "reversal_pair_means"
    assert live["n_units"] == 12
    assert card["analysis_basis"] == "24_run"
    assert card["n_units"] == 24
    assert live["run_order_check"]["tripped"] is True


def test_every_one_of_the_24_tests_has_a_safe_control_under_d82a() -> None:
    registry = {
        row["component_id"]: row
        for row in build_path_screened_control_registry()["components"]
    }
    tests = [
        (family["family_id"], component_id, family["recording"])
        for family in D78_FAMILIES
        for component_id in family["member_component_ids"]
    ]
    assert len(tests) == 24
    for family_id, component_id, recording in tests:
        controls = registry[component_id]["by_recording"][recording]["control_conditions_hz"]
        assert len(controls) >= 1, (family_id, component_id, recording)


def test_lowpass_form_marks_targets_above_40_hz_not_applicable() -> None:
    rng = np.random.default_rng(9)
    cells = _cells(rng)
    result = compute_confirmatory_families(
        _regions(cells), RUN_IDS, form_id="highpass_notch_lowpass40"
    )
    assert result["role"] == "supporting"
    # Every SD H1 target (72-120 Hz) is above 40 Hz.
    assert len(result["tests"]["H1"]) == 8
    for component_id, test in result["tests"]["H1"].items():
        assert test["status"] == "not_applicable_target_above_lowpass"
    assert result["families"]["H1"]["status"] == "not_applicable_all_targets_above_lowpass"
    # Live 72 Hz h1 folds to 53 Hz: not applicable; live 120 Hz h1 at 5 Hz is.
    for region in ("whole_head", "fp1_fp2"):
        assert result["tests"]["H2a.1"][_key("condition_72_h1", region)]["status"] == (
            "not_applicable_target_above_lowpass"
        )
        assert result["tests"]["H2a.1"][_key("condition_120_h1", region)]["status"] == "complete"
    for family in result["families"].values():
        assert family["decisions_issued"] is False


# ------------------------------------------------- difference of differences


def test_difference_of_differences_pure_folding_vs_genuine_signal() -> None:
    rng = np.random.default_rng(13)
    frequencies = np.arange(0.0, 125.25, 0.25)
    # Run-condition linear PSD for the card: flat; the live rise is in cells.
    card_psd = np.full((24, 4, 16, frequencies.size), 1.0)
    card_psd *= np.exp(rng.normal(0.0, 0.05, size=card_psd.shape))
    cells = _cells(rng, {("condition_90_h1", "wireless"): 3.0})
    result = compute_difference_of_differences(
        cells, card_psd, frequencies, RUN_IDS, form_id="raw"
    )
    assert result["scientific_role"] == "supporting_never_confirmatory"
    assert result["decisions_issued"] is False
    row = result["tests"]["condition_90_h1"]
    from eeg.analysis.components import path_target_hz

    live_target = path_target_hz(90, 1, "wireless")
    assert row["live_target_hz"] == live_target
    assert row["card_control_conditions_hz"] == [80, 120]
    assert row["status"] == "complete"
    assert row["mean_difference_db"] > 2.0
    # Genuine signal at the fold frequency on BOTH recordings cancels.
    index = int(round(live_target / 0.25))
    card_psd_both = card_psd.copy()
    card_psd_both[:, 2, :, index - 2 : index + 3] *= 10 ** (3.0 / 10.0)
    both = compute_difference_of_differences(
        cells, card_psd_both, frequencies, RUN_IDS, form_id="raw"
    )
    assert abs(both["tests"]["condition_90_h1"]["mean_difference_db"]) < 1.0
    blocked = result["tests"]["condition_72_h3"]
    assert blocked["status"] == "not_applicable_card_not_clean_at_position"


# ---------------------------------------------------------------- D-80


def test_slice_dependence_recovers_known_ar1_and_icc() -> None:
    rng = np.random.default_rng(17)
    rho = 0.5
    run_sd, slice_sd = 1.0, 1.0
    rows = []
    sequence = [72, 80, 90, 120] * 24
    for run in range(24):
        run_effect = rng.normal(0.0, run_sd)
        noise = np.empty(96)
        noise[0] = rng.normal(0.0, slice_sd)
        for index in range(1, 96):
            noise[index] = rho * noise[index - 1] + rng.normal(
                0.0, slice_sd * np.sqrt(1 - rho**2)
            )
        for index in range(96):
            rows.append({
                "run_id": RUN_IDS[run],
                "sequence_index_design_metadata": index,
                "condition_hz": sequence[index],
                "stream": "sd",
                "Power_dB": float(-15.0 + run_effect + noise[index]),
            })
    summary = slice_dependence_summary({"condition_72_h1": rows}, streams=("sd",))
    assert summary["scientific_role"] == "descriptive_only_no_decision_uses_it"
    row = summary["components"]["condition_72_h1"]["sd"]
    assert row["lag1_autocorrelation"] == pytest.approx(rho, abs=0.12)
    assert 0.2 < row["icc_between_runs"] < 0.8
    assert 1.0 <= row["effective_independent_slices_total"] <= 24 * 96
    assert row["effective_independent_slices_per_run"] < 96
    assert row["n_runs"] == 24
    assert row["slices_per_run"] == 96


# ---------------------------------------------------------------- policy


def test_policy_v4_content_kept_and_v3_kept_byte_identical() -> None:
    # v5 is current (tests/test_policy_v5_hl_and_influence_wording.py); v4 stays
    # as the D-78 record and is checked here by calling it directly.
    assert SCIENTIFIC_ANALYSIS_POLICY_ID != SCIENTIFIC_ANALYSIS_POLICY_ID_V4
    v3 = scientific_analysis_policy_v3()
    assert v3["analysis_policy_id"] == SCIENTIFIC_ANALYSIS_POLICY_ID_V3
    assert v3["policy_digest"] == (
        "sha256:c3d801128c1552581a021bea330d7174ca8d22a9d28210549eb7b73f41e84f64"
    )
    from eeg.analysis.scientific_policy import scientific_analysis_policy_v4
    v4 = scientific_analysis_policy_v4()
    assert v4["analysis_policy_id"] == SCIENTIFIC_ANALYSIS_POLICY_ID_V4
    assert v4["supersedes"] == SCIENTIFIC_ANALYSIS_POLICY_ID_V3
    # S4: v4 is a historical record; its digest is pinned to the value at fd5b9819 and it keeps
    # the v1 ANOVA/Friedman ids (the .v2 ids belong to v5 only).
    assert v4["policy_digest"] == (
        "sha256:1fbc6d6fbbe47a40e2e5d9e11159b008717b9dddc954be2f3158d4e1b276758a"
    )
    assert v4["anova"]["policy_id"] == "experiment1_rm_anova_refresh_one_way.v1"
    assert v4["friedman"]["policy_id"] == "experiment1_friedman_four_condition.v1"
    decision = v4["confirmatory_decision"]
    assert decision["decision"] == "D-78"
    assert decision["superseded_decisions"] == ["D-42", "D-53 card-only run-order basis"]
    assert [row["family_id"] for row in decision["families"]] == [
        "H1", "H2a.1", "H2a.2", "H2a.3", "H2b.2", "H2b.3",
    ]
    assert decision["h2_tested_regardless_of_h1"] is True
    assert decision["run_order_basis"] == "each_recordings_own_check"
    assert v4["data_forms"]["deciding_form"] == "raw"
    assert v4["data_forms"]["deleted_variants"] == ["scipy_no_notch", "brainflow_standard_clean"]
    assert v4["slice_dependence"]["decision"] == "D-80"
    assert v4["slice_dependence"]["decisions_use_it"] is False
    assert v4["supporting_difference_of_differences"]["confirmatory"] is False
    assert "confirmatory_rail" not in v4["primary_run_level"]
