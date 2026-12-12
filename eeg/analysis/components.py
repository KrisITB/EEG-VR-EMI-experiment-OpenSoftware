"""Frozen H1-H3 physical-component and collision-safe control registry.

Decision F (pm254/pm256): every component is built at the DECLARED display rate of
its condition (board clock, ``eeg/analysis/declared_rates.py``), not at the nominal
label. Physical frequency of component (c, h) = D_c * h; its alias coordinate on a
recording path is ``alias_coordinate_hz(D_c * h, fs)``. A non-active condition k is
not a control when any audited harmonic of D_k lands within the control exclusion
distance (leakage distance 1.0 Hz + control margin 0.1 Hz = 1.1 Hz) of the target;
the same distance screens the card position (R5). The nominal labels (72, 80, 90,
120) stay the condition identity everywhere (component ids, saved fields).
"""

from __future__ import annotations

import math

import numpy as np

from eeg.contracts.canonical_json import canonical_json_sha256

from .declared_rates import DeclaredRates, load_declared_rates


CONDITIONS = (72, 80, 90, 120)
COMPONENT_HARMONICS = (1, 2, 3)
CONTROL_AUDIT_HARMONICS = (1, 2, 3, 4)
PATHS = {"wireless": 125.0, "sd": 250.0}
LEAKAGE_EXCLUSION_DISTANCE_HZ = 1.0
UNION_REGISTRY_SCHEMA = "experiment1_component_control_registry.v3"
UNION_REGISTRY_ID = "experiment1_h1_h3_declared_rate_controls.v3"
PATH_SCREENED_REGISTRY_SCHEMA = "experiment1_component_control_registry.v4"
TARGET_HALF_WIDTH_HZ = 0.5
ADS1299_MODULATOR_HZ = 1_024_000.0
ADS1299_DECIMATION_RATIO = 4096


def alias_coordinate_hz(frequency_hz: float, sample_rate_hz: float) -> float:
    folded = abs(
        ((float(frequency_hz) + float(sample_rate_hz) / 2.0) % float(sample_rate_hz))
        - float(sample_rate_hz) / 2.0
    )
    return 0.0 if folded == 0.0 else float(folded)


def _near_integer(value: float) -> bool:
    nearest = round(value)
    tolerance = 64.0 * np.finfo(np.float64).eps * max(1.0, abs(value))
    return abs(value - nearest) <= tolerance


def ads1299_sinc3_gain(frequency_hz: float) -> float:
    frequency = abs(float(frequency_hz))
    if frequency == 0.0:
        return 1.0
    denominator = frequency / ADS1299_MODULATOR_HZ
    numerator = ADS1299_DECIMATION_RATIO * denominator
    if _near_integer(denominator):
        return 1.0
    if _near_integer(numerator):
        return 0.0
    return float(abs(np.sinc(numerator) / np.sinc(denominator)) ** 3)


def adjacent_average_gain(frequency_hz: float) -> float:
    coordinate = abs(float(frequency_hz)) / 250.0
    doubled = 2.0 * coordinate
    if _near_integer(doubled) and round(doubled) % 2:
        return 0.0
    return float(abs(math.cos(math.pi * coordinate)))


def component_id(condition_hz: int, harmonic: int) -> str:
    return f"condition_{condition_hz}_h{harmonic}"


def _declared(declared: DeclaredRates | None) -> DeclaredRates:
    return declared if declared is not None else load_declared_rates()


def declared_rate_hz(condition_hz: int, declared: DeclaredRates | None = None) -> float:
    """The declared display rate (board clock) of a nominal condition label."""

    return _declared(declared).rate_hz(int(condition_hz))


def physical_frequency_hz(
    condition_hz: int, harmonic: int, declared: DeclaredRates | None = None
) -> float:
    """D_c * h: the physical frequency of component (c, h) at the declared rate."""

    return declared_rate_hz(condition_hz, declared) * int(harmonic)


def control_exclusion_distance_hz(declared: DeclaredRates | None = None) -> float:
    """1.0 Hz leakage exclusion distance + 0.1 Hz control margin, both from the record."""

    return _declared(declared).control_exclusion_distance_hz


def _declared_block(declared: DeclaredRates) -> dict:
    return {
        "declared_display_rates": declared.binding(),
        "declared_rates_hz": declared.rates_by_label(),
        "declared_rates_clock": declared.clock,
        "leakage_exclusion_distance_hz": declared.leakage_exclusion_distance_hz,
        "control_margin_hz": declared.control_margin_hz,
        "control_exclusion_distance_hz": declared.control_exclusion_distance_hz,
    }


def _candidate_control(
    active_condition: int,
    harmonic: int,
    candidate_condition: int,
    declared: DeclaredRates | None = None,
) -> dict:
    declared = _declared(declared)
    guard = declared.control_exclusion_distance_hz
    physical = physical_frequency_hz(active_condition, harmonic, declared)
    target_by_path = {
        path: alias_coordinate_hz(physical, sample_rate)
        for path, sample_rate in PATHS.items()
    }
    collisions = []
    for path, sample_rate in PATHS.items():
        target = target_by_path[path]
        for candidate_harmonic in CONTROL_AUDIT_HARMONICS:
            alias = alias_coordinate_hz(
                physical_frequency_hz(candidate_condition, candidate_harmonic, declared),
                sample_rate,
            )
            distance = abs(alias - target)
            if distance <= guard:
                collisions.append(
                    {
                        "path": path,
                        "candidate_harmonic": candidate_harmonic,
                        "candidate_alias_hz": alias,
                        "target_hz": target,
                        "center_distance_hz": distance,
                        "collision_status": (
                            "exact" if distance <= 1e-12 else "leakage_overlap"
                        ),
                    }
                )
    return {
        "condition_hz": candidate_condition,
        "evaluated_harmonics": list(CONTROL_AUDIT_HARMONICS),
        "pathway_collisions": collisions,
        "eligible": not collisions,
    }


def build_component_registry(declared: DeclaredRates | None = None) -> dict:
    declared = _declared(declared)
    guard = declared.control_exclusion_distance_hz
    components = []
    for condition in CONDITIONS:
        for harmonic in COMPONENT_HARMONICS:
            physical = physical_frequency_hz(condition, harmonic, declared)
            aliases = {
                path: alias_coordinate_hz(physical, sample_rate)
                for path, sample_rate in PATHS.items()
            }
            candidates = [
                _candidate_control(condition, harmonic, candidate, declared)
                for candidate in CONDITIONS
                if candidate != condition
            ]
            eligible = [
                row["condition_hz"] for row in candidates if row["eligible"]
            ]
            weights = {
                str(candidate): 1.0 / len(eligible) for candidate in eligible
            } if eligible else {}
            components.append(
                {
                    "component_id": component_id(condition, harmonic),
                    "active_condition_hz": condition,
                    "harmonic": harmonic,
                    "declared_rate_hz": declared.rate_hz(condition),
                    "physical_frequency_hz": physical,
                    "aliases_hz": aliases,
                    "transfer_prediction": {
                        "ads1299_model_id": "ads1299_sinc3_ideal_magnitude_v1",
                        "ads1299_gain_linear": ads1299_sinc3_gain(physical),
                        "wireless_averaging_model_id": (
                            "cyton_daisy_adjacent_average_expected_v1"
                        ),
                        "wireless_averaging_gain_linear": adjacent_average_gain(
                            physical
                        ),
                    },
                    "target_windows_hz": {
                        path: [
                            center - TARGET_HALF_WIDTH_HZ,
                            center + TARGET_HALF_WIDTH_HZ,
                        ]
                        for path, center in aliases.items()
                    },
                    "candidate_controls": candidates,
                    "pathway_collision_status": (
                        "collision_safe_controls_available"
                        if eligible
                        else "no_collision_safe_control"
                    ),
                    "leakage_guard": {
                        "target_window_half_width_hz": TARGET_HALF_WIDTH_HZ,
                        "additional_margin_hz": 0.5,
                        "declared_rate_control_margin_hz": declared.control_margin_hz,
                        "unsafe_center_distance_operator": "<=",
                        "unsafe_center_distance_hz": guard,
                        "path_combination": "union_wireless_and_sd",
                    },
                    "final_control_conditions_hz": eligible,
                    "final_control_weights": weights,
                    "testability_status": (
                        "uniquely_testable"
                        if eligible
                        else "not_uniquely_testable"
                    ),
                    "testability_reason": (
                        "one_to_three_collision_safe_nonactive_conditions"
                        if eligible
                        else "all_nonactive_conditions_conflict_on_at_least_one_path"
                    ),
                }
            )
    value = {
        "schema_version": UNION_REGISTRY_SCHEMA,
        "registry_id": UNION_REGISTRY_ID,
        "status": "frozen_pre_integrated_phantom_technical_validation",
        "decision": "F (pm254/pm256): components at the declared display rates",
        "condition_levels_hz": list(CONDITIONS),
        **_declared_block(declared),
        "component_harmonics": list(COMPONENT_HARMONICS),
        "control_collision_audit_harmonics": list(CONTROL_AUDIT_HARMONICS),
        "sampling_paths_hz": PATHS,
        "selection_uses_observed_spectra": False,
        "components": components,
    }
    value["registry_digest"] = canonical_json_sha256(value)
    return value


# ---------------------------------------------------------------------------
# (operator) controls are screened on the
# TESTED recording only. The v1 registry above screens the union of both
# recordings (a control unsafe on either path was dropped for both) and stays
# unchanged, because every saved Run-feature publication embeds it byte for
# byte. The path-screened registry below is what the v4 confirmatory analysis
# uses. It is built from the same alias coordinates, the same audited
# harmonics (1-4) and the same guard (1.0 Hz leakage distance + 0.1 Hz declared-rate
# margin, F/pm256); it never reads data.
# ---------------------------------------------------------------------------

PATH_SCREENED_REGISTRY_ID = "experiment1_h1_h3_path_screened_controls.v4"


def _collisions_on_path(
    candidate_condition: int,
    target_hz: float,
    path: str,
    declared: DeclaredRates | None = None,
) -> list[dict]:
    declared = _declared(declared)
    guard = declared.control_exclusion_distance_hz
    sample_rate = PATHS[path]
    rows = []
    for candidate_harmonic in CONTROL_AUDIT_HARMONICS:
        alias = alias_coordinate_hz(
            physical_frequency_hz(candidate_condition, candidate_harmonic, declared),
            sample_rate,
        )
        distance = abs(alias - float(target_hz))
        if distance <= guard:
            rows.append(
                {
                    "path": path,
                    "candidate_condition_hz": int(candidate_condition),
                    "candidate_harmonic": candidate_harmonic,
                    "candidate_alias_hz": alias,
                    "target_hz": float(target_hz),
                    "center_distance_hz": distance,
                    "collision_status": (
                        "exact" if distance <= 1e-12 else "leakage_overlap"
                    ),
                }
            )
    return rows


def path_target_hz(
    active_condition: int, harmonic: int, path: str, declared: DeclaredRates | None = None
) -> float:
    """Alias coordinate of component (c, h) on ``path`` at the declared rate."""

    return alias_coordinate_hz(
        physical_frequency_hz(active_condition, harmonic, declared), PATHS[path]
    )


def path_screened_controls(
    active_condition: int,
    harmonic: int,
    path: str,
    declared: DeclaredRates | None = None,
) -> list[int]:
    """Non-active conditions with no audited harmonic near the target on ``path``."""

    declared = _declared(declared)
    target = path_target_hz(active_condition, harmonic, path, declared)
    return [
        candidate
        for candidate in CONDITIONS
        if candidate != int(active_condition)
        and not _collisions_on_path(candidate, target, path, declared)
    ]


def card_position_screen(
    active_condition: int, live_target_hz: float, declared: DeclaredRates | None = None
) -> dict:
    """Is the SD card clean at a live-stream fold position (supporting test)?

    The card is "screened clean" at the live target position when the active
    condition has no audited harmonic (1-4) within the leakage guard of that
    position on the card, and at least one non-active condition is likewise
    collision-free there (it is then a card control at that position).
    """

    declared = _declared(declared)
    active_collisions = _collisions_on_path(
        int(active_condition), live_target_hz, "sd", declared
    )
    controls = [
        candidate
        for candidate in CONDITIONS
        if candidate != int(active_condition)
        and not _collisions_on_path(candidate, live_target_hz, "sd", declared)
    ]
    return {
        "live_target_hz": float(live_target_hz),
        "exclusion_distance_hz": declared.control_exclusion_distance_hz,
        "active_condition_hz": int(active_condition),
        "active_condition_collisions": active_collisions,
        "control_conditions_hz": controls,
        "card_clean_at_position": not active_collisions and bool(controls),
    }


def build_path_screened_control_registry(declared: DeclaredRates | None = None) -> dict:
    declared = _declared(declared)
    components = []
    for condition in CONDITIONS:
        for harmonic in COMPONENT_HARMONICS:
            physical = physical_frequency_hz(condition, harmonic, declared)
            by_recording = {}
            for path, sample_rate in PATHS.items():
                target = alias_coordinate_hz(physical, sample_rate)
                controls = path_screened_controls(condition, harmonic, path, declared)
                by_recording[path] = {
                    "target_hz": target,
                    "target_window_hz": [
                        target - TARGET_HALF_WIDTH_HZ,
                        target + TARGET_HALF_WIDTH_HZ,
                    ],
                    "control_conditions_hz": controls,
                    "control_weights": {
                        str(value): 1.0 / len(controls) for value in controls
                    },
                    "rejected_candidates": [
                        {
                            "condition_hz": candidate,
                            "collisions": _collisions_on_path(
                                candidate, target, path, declared
                            ),
                        }
                        for candidate in CONDITIONS
                        if candidate != condition and candidate not in controls
                    ],
                }
            components.append(
                {
                    "component_id": component_id(condition, harmonic),
                    "active_condition_hz": condition,
                    "harmonic": harmonic,
                    "declared_rate_hz": declared.rate_hz(condition),
                    "physical_frequency_hz": physical,
                    "by_recording": by_recording,
                    "card_screen_at_live_position": card_position_screen(
                        condition, by_recording["wireless"]["target_hz"], declared
                    ),
                }
            )
    value = {
        "schema_version": PATH_SCREENED_REGISTRY_SCHEMA,
        "registry_id": PATH_SCREENED_REGISTRY_ID,
        "decision": "D-78; F (pm254/pm256): declared display rates, 1.1 Hz control guard",
        "status": "frozen_pre_main_experiment",
        "control_screening": "tested_recording_only",
        "supersedes_for_analysis": UNION_REGISTRY_ID,
        "v1_registry_retained_in_run_features": True,
        "condition_levels_hz": list(CONDITIONS),
        "component_harmonics": list(COMPONENT_HARMONICS),
        "control_collision_audit_harmonics": list(CONTROL_AUDIT_HARMONICS),
        **_declared_block(declared),
        "unsafe_center_distance_operator": "<=",
        "sampling_paths_hz": PATHS,
        "selection_uses_observed_spectra": False,
        "components": components,
    }
    value["registry_digest"] = canonical_json_sha256(value)
    return value
