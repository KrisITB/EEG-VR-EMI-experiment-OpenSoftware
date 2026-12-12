"""the largest interference compatible with the data, per test.

Recorded decision
part (c), a descriptive addition: for each test, the upper
confidence bound of the effect, saved beside the minimum detectable amplitude
 so the report can show them side by side across refresh rates and
say which rates showed the least interference **without claiming any is safe
from a non-significant test**. No decision uses it.

Stage boundary: this module only COPIES numbers already saved by the analysis
the 95% interval of each deciding-form (``raw``) test and the
minimum detectable amplitude of the same component on the same recording. It
re-derives no statistic. The result is written as a durable analysis output
(:data:`D82C_ARTIFACT_RELATIVE_PATH`); the report reads it from disk.

The bound is the upper limit of the same ordinary two-sided 95% t interval of
the mean effect that each saved test already carries
(``confidence_interval_kind``), in dB of power (on minus the equal-weight mean
of that recording's safe controls). The minimum detectable amplitude is in uV,
electrode-referred, and corresponds to a ``detection_criterion_db`` (+3 dB)
excess over the observed noise floor; the two are shown beside each other and
are not converted into one another.
"""

from __future__ import annotations

from typing import Any

from eeg.contracts.canonical_json import canonical_json_sha256

from .confirmatory_families import (
    D78_FAMILIES,
    DECIDING_FORM,
    READING_RULE_ID,
)
from .sensitivity_table import DETECTION_CRITERION_DB
from .regions import REGION_WHOLE_HEAD, split_test_id

D82C_SCHEMA = "experiment1_d82c_compatible_interference.v1"
D82C_POLICY_ID = "experiment1_d82c_compatible_interference.v1"
D82C_ARTIFACT_RELATIVE_PATH = (
    "outputs/reporting_support/d82_compatible_interference.v1.json"
)


def _mda_cell(
    noise_floor: dict | None, component_id: str, recording: str, region_id: str = REGION_WHOLE_HEAD
) -> dict:
    if not isinstance(noise_floor, dict):
        return {"status": "not_evaluable", "reason": "noise_floor_artifact_unavailable"}
    if region_id == REGION_WHOLE_HEAD:
        region_rows = noise_floor.get("rows") or []
    else:
        # D-149: the region's own floor; never the whole-head floor in its place.
        region_rows = (noise_floor.get("rows_by_region") or {}).get(region_id)
        if region_rows is None:
            return {"status": "not_evaluable", "reason": "noise_floor_region_rows_unavailable"}
    for row in region_rows:
        if row.get("component_id") == component_id:
            cell = (row.get("rails") or {}).get(recording)
            if isinstance(cell, dict):
                return cell
    return {"status": "not_evaluable", "reason": "noise_floor_cell_missing"}


def build_compatible_interference(
    confirmatory: dict,
    noise_floor: dict | None,
    difference_of_differences: dict | None = None,
) -> dict:
    """Build the artifact from saved confirmatory results + floor.

    ``confirmatory`` is the saved ``confirmatory_families.v4.json`` content
    (``by_form[deciding_form]["tests"]``); ``noise_floor`` the saved
    artifact (or ``None`` if unavailable).
    """

    form_id = str((confirmatory or {}).get("deciding_form") or DECIDING_FORM)
    form = ((confirmatory or {}).get("by_form") or {}).get(form_id) or {}
    # Saved supporting difference of differences (card-rise CI + reading are
    # COPIED from it; nothing is recomputed here).
    dod_tests = (
        ((difference_of_differences or {}).get("by_form") or {}).get(form_id) or {}
    ).get("tests") or {}
    tests = form.get("tests") or {}
    rows: list[dict[str, Any]] = []
    for family in D78_FAMILIES:
        # D-149: one row per test (rate x region), 48 in all. D-178: the 16 third-harmonic rows
        # stay, marked exploratory (the table is non-inferential reporting support).
        for key in family["member_test_ids"]:
            component_id, region_id = split_test_id(key)
            test = (tests.get(family["family_id"]) or {}).get(key) or {}
            interval = test.get("confidence_interval_95_db")
            evaluable = bool(test.get("evaluable")) and isinstance(interval, (list, tuple)) and len(interval) == 2
            # D-149 (Change 6): each row's MDA comes from its own region's floor.
            mda = _mda_cell(noise_floor, component_id, family["recording"], region_id)
            amplitude = mda.get("minimum_detectable_amplitude_uv")
            row: dict[str, Any] = {
                "family_id": family["family_id"],
                "analysis_role": family["analysis_role"],
                "component_id": component_id,
                "region_id": region_id,
                "test_id": key,
                "recording": family["recording"],
                "harmonic": family["harmonic"],
                "active_condition_hz": test.get("active_condition_hz"),
                "target_hz": test.get("target_hz"),
                "status": "evaluable" if evaluable else "not_evaluable",
                # S6: copy the family's and the test's own status; never collapse
                # them into one generic reason.
                "family_status": (form.get("families") or {}).get(
                    family["family_id"], {}
                ).get("status", "family_missing"),
                "test_status": test.get("status", "test_missing"),
                "test_reason_code": test.get("reason_code"),
                "reason": None if evaluable else (
                    test.get("reason_code")
                    or test.get("status")
                    or "test_missing"
                ),
                "mean_difference_db": test.get("mean_difference_db") if evaluable else None,
                "lower_confidence_bound_db": float(interval[0]) if evaluable else None,
                "upper_confidence_bound_db": float(interval[1]) if evaluable else None,
                "confidence_level": test.get("confidence_level", 0.95) if evaluable else None,
                "confidence_interval_kind": test.get("confidence_interval_kind"),
                "analysis_basis": test.get("analysis_basis"),
                "n_units": test.get("n_units"),
                "minimum_detectable_amplitude_uv": amplitude,
                "mda_target_hz": mda.get("target_hz"),
                "mda_status": mda.get("status", "not_evaluable"),
                "mda_reason": mda.get("reason"),
                "mda_region_id": region_id,
                "detection_criterion_db": DETECTION_CRITERION_DB,
                "upper_bound_is_not_a_safety_claim": True,
            }
            # The difference of differences is whole-head only (D-149 ruling 3).
            dod = (dod_tests.get(component_id) or {}) if region_id == REGION_WHOLE_HEAD else {}
            if dod.get("beside_family_id") != family["family_id"]:
                dod = {}
            row.update(
                {
                    "card_rise_difference_confidence_interval_95_db": dod.get("confidence_interval_95_db"),
                    "card_rise_confidence_interval_95_db": dod.get("card_rise_confidence_interval_95_db"),
                    "card_rise_ci_basis": dod.get("card_rise_ci_basis"),
                    "mean_card_rise_db": dod.get("mean_card_rise_db"),
                    "mean_live_rise_db": dod.get("mean_live_rise_db"),
                    "card_rise_reading": dod.get("reading"),
                    "card_rise_reading_status": dod.get("status", "no_difference_of_differences_test"),
                }
            )
            rows.append(row)
    artifact = {
        "schema_version": D82C_SCHEMA,
        "policy_id": D82C_POLICY_ID,
        "decision": "D-82(c)",
        "scientific_role": "reporting_support_extension_non_inferential",
        "inference_performed": False,
        "no_decision_uses_this": True,
        "form_id": form_id,
        "reading_rule_id": READING_RULE_ID,
        "reading_rule": (
            "folding: difference CI above zero and card-rise CI includes zero; both: difference CI "
            "above zero and card-rise CI above zero; genuine signal: difference CI includes zero; "
            "card larger: difference CI below zero; folding: card lower: difference CI above zero and "
            "card-rise CI wholly below zero. A description of two saved intervals, not a test."
        ),
        "units": {
            "effect": "dB of power, on minus equal-weight mean of safe controls, same recording",
            "minimum_detectable_amplitude": "uV (electrode-referred), D-44/D-54",
        },
        "interpretation": (
            "The upper bound is the largest effect compatible with the data at the "
            "stated confidence level. A non-significant test does not show that a "
            "refresh rate is safe."
        ),
        "sources": {
            "confirmatory": "outputs/multiplicity/confirmatory_families.v4.json",
            "noise_floor": "outputs/reporting_support/d44_noise_floor_sensitivity.v1.json",
            "difference_of_differences": "outputs/supporting/difference_of_differences.v1.json",
            "noise_floor_digest": (
                (noise_floor or {}).get("digest") if isinstance(noise_floor, dict) else None
            ),
        },
        "rows": rows,
    }
    artifact["digest"] = {"result_sha256": canonical_json_sha256(rows)}
    return artifact
