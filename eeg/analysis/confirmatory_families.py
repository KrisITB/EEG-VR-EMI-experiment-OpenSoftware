"""confirmatory hypothesis families and the data forms.

Recorded design decisions (see ``docs/reports/REPORT_REVIEW_PLAN_2026-10-29.md``)

replaces the three harmonic families and ("the card decides")

    Family What it tests Recording Tests
    H1 the interference exists: unfolded 1st harmonic SD card 4
              (72, 80, 90, 120 Hz)
    H2a.1-.3 aliasing: folded harmonics 1, 2, 3 at their predicted live 4 each
              positions
    H2b.2-.3 aliasing: folded harmonics 2, 3 at their predicted SD card 4 each
              positions

* Every test is the within-recording contrast: power at the target position
  with the headset at that refresh rate minus the equal-weight mean of the
  collision-safe other rates in the SAME recording (controls screened on the
  tested recording only, :func:`eeg.analysis.components.path_screened_controls`).
  One number per Run; one-sided one-sample t over the 24 Runs, or over the 12
  reversal-pair means when THAT recording's own run-order check trips
  (supersedes the card-only basis; since only a positive lag-1
  correlation above +0.3 or a trend p below 0.05 trips it).
*: each recording has its own list of collision-safe control rates
  screened against that recording's own target position. Every one of the
  24 tests has at least one (pinned by a unit test), so no special path
  exists for a test without one.
* Holm within each family (D-149: eight tests, four rates x two regions); each confirmatory family keeps its own 5% error rate.
  Across the confirmatory families the chance of at least one false positive is
  higher -- the report must say so.
* D-178: H2a.3 and H2b.3 are exploratory (computed, reported, no decision, in no
  confirmatory Holm family); four confirmatory families of eight remain (32 tests).
* D-179: two one-sided equivalence tests (bounds +/-3 dB) beside each confirmatory test,
  a label per test, and both forms (Runs and pair means) of every test.
* H2 is tested whatever H1's result (no gatekeeping).
* A test that fails for a data reason makes its whole family not evaluable
  (no subset adjustment after results;).
* Supporting, never confirmatory: the difference of differences beside H2a
  (:func:`compute_difference_of_differences`).

three data forms are analysed in full. ``raw`` decides; ``highpass_notch``
(HP 1 Hz + notch 50 Hz) and ``highpass_notch_lowpass40`` (+ LP 40 Hz) are
supporting; for the low-pass form any target above 40 Hz is "not applicable".
"""

from __future__ import annotations

import numpy as np

from functools import lru_cache

from .components import (
    CONDITIONS,
    PATH_SCREENED_REGISTRY_ID,
    TARGET_HALF_WIDTH_HZ,
    build_path_screened_control_registry,
)
from eeg.contracts.family_roles import EXPLORATORY_FAMILY_IDS
from eeg.run_count import (
    DESCRIPTIVE_ONLY_DECISION,
    MAIN_DECISION_MINIMUM_RUNS,
    decisions_issued_for,
)

from .contracts import AnalysisError
from .declared_rates import DIGEST_MISMATCH_REASON, load_declared_rates
from .regions import (
    REGION_BY_ID,
    REGION_FP1_FP2,
    REGION_IDS,
    REGION_POLICY_ID,
    REGION_WHOLE_HEAD,
    fp1_fp2_cells_db,
    make_test_id,
    member_test_ids,
)
from .run_order_dependence import (
    BASIS_REVERSAL_PAIR_MEANS,
    BASIS_TWENTY_FOUR_RUN,
    path_dependence_check,
    reversal_pair_means,
)
from .scientific_stats import TOST_BOUND_DB, holm_adjust, run_level_one_sample_t, tost_equivalence
from .target_power import integrate_target_window


# v2 (D-149, option C): eight tests per family (four rates x two regions), keyed by test id.
# v3 (D-178/D-179): four confirmatory families and two exploratory ones; every test carries both
# forms (Runs and pair means); each confirmatory test carries the two one-sided equivalence tests.
CONFIRMATORY_SCHEMA = "experiment1_d78_confirmatory_families.v3"
TEST_SCHEMA = "experiment1_d78_within_recording_test.v3"
DOD_SCHEMA = "experiment1_d78_difference_of_differences.v1"
CELL_STREAM_ORDER = ("sd", "wireless")
FAMILY_ALPHA = 0.05
LOWPASS_HZ = 40.0

_FAMILY_ROWS = (
    ("H1", "sd", 1, "interference_exists_unfolded_first_harmonic"),
    ("H2a.1", "wireless", 1, "aliasing_folded_harmonic_1_live_stream"),
    ("H2a.2", "wireless", 2, "aliasing_folded_harmonic_2_live_stream"),
    ("H2a.3", "wireless", 3, "aliasing_folded_harmonic_3_live_stream"),
    ("H2b.2", "sd", 2, "aliasing_folded_harmonic_2_sd_card"),
    ("H2b.3", "sd", 3, "aliasing_folded_harmonic_3_sd_card"),
)

THIRD_HARMONIC_DECISION = "D-178"


def _historical_family_row(family_id: str, recording: str, harmonic: int, label: str) -> dict:
    """One family exactly as D-78/D-149 defined it (every family confirmatory).

    The superseded policy builders v4-v7 read these rows, so their frozen digests do not move.
    """

    return {
        "family_id": family_id,
        "recording": recording,
        "harmonic": harmonic,
        "what_it_tests": label,
        "member_component_ids": [
            f"condition_{condition}_h{harmonic}" for condition in CONDITIONS
        ],
        "alpha": FAMILY_ALPHA,
        "multiplicity": "holm_within_family",
        "error_rate_scope": "own_family_only",
        "confirmatory": True,
        "gated_by_other_family": False,
        # D-149: each family holds eight tests, one per refresh rate and region, Holm over
        # all eight; neither region gates the other. (The v4-v6 policy builders copy only
        # the keys above, so their frozen digests do not move.)
        "regions": list(REGION_IDS),
        "member_test_ids": member_test_ids(
            [f"condition_{condition}_h{harmonic}" for condition in CONDITIONS]
        ),
        "test_count": len(CONDITIONS) * len(REGION_IDS),
        "region_gates_other_region": False,
    }


#: The six D-78 families as v4-v7 recorded them (all confirmatory); historical record only.
HISTORICAL_D78_FAMILIES: list[dict] = [_historical_family_row(*row) for row in _FAMILY_ROWS]


def _current_family_row(row: dict) -> dict:
    if row["family_id"] not in EXPLORATORY_FAMILY_IDS:
        return {**row, "analysis_role": "confirmatory"}
    return {
        **row,
        "confirmatory": False,
        "analysis_role": "exploratory",
        "multiplicity": "none_in_no_confirmatory_holm_family",
        "error_rate_scope": "exploratory_no_familywise_claim",
        "demoted_by_decision": THIRD_HARMONIC_DECISION,
    }


#: All six families in the D-78 order (four confirmatory, two exploratory since D-178). Computed,
#: saved and reported together; only ``CONFIRMATORY_FAMILIES`` decide.
D78_FAMILIES: list[dict] = [_current_family_row(row) for row in HISTORICAL_D78_FAMILIES]
CONFIRMATORY_FAMILIES: list[dict] = [row for row in D78_FAMILIES if row["confirmatory"]]
EXPLORATORY_FAMILIES: list[dict] = [row for row in D78_FAMILIES if not row["confirmatory"]]
TESTS_PER_FAMILY = len(CONDITIONS) * len(REGION_IDS)
CONFIRMATORY_TEST_COUNT = TESTS_PER_FAMILY * len(CONFIRMATORY_FAMILIES)
EXPLORATORY_TEST_COUNT = TESTS_PER_FAMILY * len(EXPLORATORY_FAMILIES)
HOLM_FAMILY_PREFIX = "experiment1.d149"
FAMILY_BY_ID = {row["family_id"]: row for row in D78_FAMILIES}

#: D-179 (item 4): equivalence bounds of the two one-sided tests beside each confirmatory test.
EQUIVALENCE_BOUND_DB = TOST_BOUND_DB
EQUIVALENCE_LABELS = ("effect_detected", "equivalent_within_3_db", "inconclusive")

DATA_FORMS: list[dict] = [
    {
        "form_id": "raw",
        "pipeline": "raw",
        "role": "deciding",
        "operations": ["continuous_identity"],
        "lowpass_hz": None,
    },
    {
        "form_id": "highpass_notch",
        "pipeline": "highpass_notch",
        "role": "supporting",
        "operations": ["highpass_1hz", "notch_50hz"],
        "lowpass_hz": None,
    },
    {
        "form_id": "highpass_notch_lowpass40",
        "pipeline": "highpass_notch_lowpass40",
        "role": "supporting",
        "operations": ["highpass_1hz", "notch_50hz", "lowpass_40hz"],
        "lowpass_hz": LOWPASS_HZ,
        "targets_above_lowpass": "not_applicable",
    },
]
FORM_BY_ID = {row["form_id"]: row for row in DATA_FORMS}
DECIDING_FORM = "raw"


def _check_registry_record(registry: dict, record_digest: str) -> dict:
    """Refuse a registry built from another declared display-rate record (stats-review S3)."""

    bound = (registry.get("declared_display_rates") or {}).get("record_digest")
    if bound != record_digest:
        raise AnalysisError(
            DIGEST_MISMATCH_REASON,
            "The path-screened registry was built from another declared display-rate record",
            details={"registry_record_digest": bound, "declared_record_digest": record_digest},
        )
    return registry


@lru_cache(maxsize=4)
def _registry_by_id_for_digest(record_digest: str) -> dict[str, dict]:
    registry = _check_registry_record(build_path_screened_control_registry(), record_digest)
    return {row["component_id"]: row for row in registry["components"]}


def _registry_by_id() -> dict[str, dict]:
    """Read-only view of the data-free path-screened registry (never mutated).

    Cached per declared display-rate record digest (S3): one record is built once per process,
    and a changed record (or a test pointing the reader at another one) is never served the
    registry of the previous record.
    """

    return _registry_by_id_for_digest(load_declared_rates().record_digest)


def _controls(
    component: dict, recording: str, control_override: dict | None
) -> list[int]:
    key = (component["component_id"], recording)
    if control_override and key in control_override:
        return [int(value) for value in control_override[key]]
    return list(component["by_recording"][recording]["control_conditions_hz"])


def _contrast(cells: np.ndarray, stream: str, active: int, controls: list[int]) -> np.ndarray:
    data = np.asarray(cells, dtype=float)
    if data.ndim != 2 or data.shape[1] != len(CONDITIONS):
        raise AnalysisError(
            "within_recording_contrast_input_invalid",
            "Within-recording contrast requires Run by four-condition cells",
        )
    active_index = CONDITIONS.index(int(active))
    control_indices = [CONDITIONS.index(int(value)) for value in controls]
    return data[:, active_index] - np.mean(data[:, control_indices], axis=1)


def within_recording_contrast(
    cells: np.ndarray,
    component_id: str,
    recording: str,
    *,
    controls: list[int] | None = None,
) -> np.ndarray:
    """Active minus the equal-weight mean of that recording's safe controls.

    ``cells`` is the saved (Run, stream[sd, wireless], condition) dB array of
    one component. Returns one number per Run.
    """

    component = _registry_by_id()[component_id]
    selected = (
        list(controls)
        if controls is not None
        else list(component["by_recording"][recording]["control_conditions_hz"])
    )
    stream_index = CELL_STREAM_ORDER.index(recording)
    return _contrast(
        np.asarray(cells, dtype=float)[:, stream_index, :],
        recording,
        int(component["active_condition_hz"]),
        selected,
    )


def _pair_ids(identities: list[str]) -> list[str]:
    return [
        f"{identities[2 * index]}+{identities[2 * index + 1]}"
        for index in range(len(identities) // 2)
    ]


def _test_on_basis(values: np.ndarray, identities: list[str], basis: str) -> dict:
    """The one-sided t on one named basis, or a ``not_evaluable`` record (never raises)."""

    try:
        if basis == BASIS_REVERSAL_PAIR_MEANS:
            pair_ids = _pair_ids(identities)
            return run_level_one_sample_t(
                reversal_pair_means(values), pair_ids, required_n=len(pair_ids)
            )
        return run_level_one_sample_t(values, identities, required_n=len(identities))
    except AnalysisError as exc:
        return {
            "status": "not_evaluable",
            "evaluable": False,
            "reason_code": exc.code,
            "message": str(exc),
        }


def _equivalence_on_basis(values: np.ndarray, identities: list[str], basis: str) -> dict:
    """D-179: the two one-sided tests on the same contrast and unit as :func:`_test_on_basis`."""

    try:
        if basis == BASIS_REVERSAL_PAIR_MEANS:
            pair_ids = _pair_ids(identities)
            return tost_equivalence(
                reversal_pair_means(values), pair_ids, required_n=len(pair_ids)
            )
        return tost_equivalence(values, identities, required_n=len(identities))
    except AnalysisError as exc:
        return {
            "status": "not_evaluable",
            "decision": "D-179",
            "reason_code": exc.code,
            "p_value_lower": None,
            "p_value_upper": None,
            "confidence_interval_90_db": None,
            "equivalent": None,
        }


_FORM_KEYS = (
    "status", "evaluable", "reason_code", "mean_difference_db", "sample_sd_db",
    "standard_error_db", "degrees_of_freedom", "t_statistic", "p_value",
    "confidence_interval_95_db",
)


def one_recording_test(
    values_24: np.ndarray,
    run_ids: list[str],
    *,
    with_both_forms: bool = False,
    with_equivalence: bool = False,
) -> dict:
    """Run-order check on THIS vector, then the one-sided t on the chosen basis.

    The top-level result is the designated (deciding) form, exactly as before. D-179 (item 5):
    ``both_forms`` also holds the one-sided t on BOTH bases (one row per Run, and the reversal-
    pair means), each marked whether the run-order check designated it; only the designated form
    decides (``with_both_forms``; the family tests). ``with_equivalence`` (D-179 item 4, the
    confirmatory tests only; implies both forms) adds the two one-sided equivalence tests on each
    form, and the designated form's as ``equivalence``. Without either flag the record is
    exactly as before D-178/D-179 (the supporting difference of differences). At an odd Run
    count the pair form cannot be formed, so a test whose check trips is not evaluable (and so
    is its family, D-82(b)) while its Run form is still saved beside it, deciding nothing.
    """

    values = np.asarray(values_24, dtype=float)
    identities = [str(value) for value in run_ids]
    check = path_dependence_check(values)
    use_pairs = bool(check["tripped"])
    designated = BASIS_REVERSAL_PAIR_MEANS if use_pairs else BASIS_TWENTY_FOUR_RUN
    n_units = len(identities) // 2 if use_pairs else len(identities)
    if not (with_both_forms or with_equivalence):
        return {
            **_test_on_basis(values, identities, designated),
            "schema_version": TEST_SCHEMA,
            "analysis_basis": designated,
            "n_units": n_units,
            "run_count": len(identities),
            "run_differences_db": values.tolist(),
            "run_order_check": check,
            "run_order_basis_rule": "this_recordings_own_check",
        }
    by_basis = {
        basis: _test_on_basis(values, identities, basis)
        for basis in (BASIS_TWENTY_FOUR_RUN, BASIS_REVERSAL_PAIR_MEANS)
    }
    result = by_basis[designated]
    both_forms = {}
    for basis, form_result in by_basis.items():
        row = {key: form_result[key] for key in _FORM_KEYS if key in form_result}
        row["analysis_basis"] = basis
        row["n_units"] = len(identities) // 2 if basis == BASIS_REVERSAL_PAIR_MEANS else len(identities)
        row["designated"] = basis == designated
        if with_equivalence:
            row["equivalence"] = _equivalence_on_basis(values, identities, basis)
        both_forms[basis] = row
    extra = {"equivalence": both_forms[designated]["equivalence"]} if with_equivalence else {}
    return {
        **result,
        "schema_version": TEST_SCHEMA,
        "analysis_basis": designated,
        "designated_basis": designated,
        "n_units": n_units,
        "run_count": len(identities),
        "run_differences_db": values.tolist(),
        "run_order_check": check,
        "run_order_basis_rule": "this_recordings_own_check",
        "both_forms": both_forms,
        "both_forms_rule": "both_reported_only_the_designated_form_decides",
        **extra,
    }


READING_RULE_ID = "experiment1_card_rise_ci_reading.v1"


def _ci(value: object) -> tuple[float, float] | None:
    if isinstance(value, (list, tuple)) and len(value) == 2:
        try:
            low, high = float(value[0]), float(value[1])
        except (TypeError, ValueError):
            return None
        if np.isfinite(low) and np.isfinite(high):
            return low, high
    return None


def card_rise_reading(difference_ci: object, card_rise_ci: object) -> str | None:
    """Descriptive reading of one supporting row from two intervals already saved.

    Not a further test. folding: difference CI above zero and card-rise CI
    includes zero; both: difference CI above zero and card-rise CI above zero;
    genuine signal: difference CI includes zero; card larger: difference CI
    below zero; folding: card lower: difference CI above zero and card-rise CI
    wholly below zero (the rise is specific to the live stream; fourth
    description of folding).
    """

    diff = _ci(difference_ci)
    card = _ci(card_rise_ci)
    if diff is None or card is None:
        return None
    if diff[1] < 0.0:
        return "card larger"
    if diff[0] <= 0.0:
        return "genuine signal"
    if card[1] < 0.0:
        return "folding: card lower"
    if card[0] > 0.0:
        return "both"
    return "folding"


def _card_rise_interval(card_rise: np.ndarray, run_ids: list[str], basis: str) -> list[float] | None:
    """Same CI as the difference test (``run_level_one_sample_t``), on that test's basis."""

    result = _test_on_basis(np.asarray(card_rise, dtype=float), [str(r) for r in run_ids], basis)
    interval = result.get("confidence_interval_95_db")
    return [float(interval[0]), float(interval[1])] if interval else None


def equivalence_labels(decisions: dict[str, str], tests: dict[str, dict]) -> dict:
    """D-179 (item 4): one label per confirmatory test of a decided family, from saved results.

    "effect_detected": the confirmatory test is significant after Holm (``reject_h0``);
    "equivalent_within_3_db": not that, and the designated form's two one-sided tests are both
    significant; "inconclusive": neither. A test that is both Holm-significant and equivalent is
    labelled "effect_detected" (equivalence is secondary and never alters a confirmatory verdict)
    and is also listed in ``effect_detected_and_equivalent``. Not applicable / not evaluable tests
    keep that state.
    """

    labels: dict[str, str] = {}
    both: list[str] = []
    for key, decision in decisions.items():
        equivalent = ((tests.get(key) or {}).get("equivalence") or {}).get("equivalent")
        if decision == "reject_h0":
            labels[key] = "effect_detected"
            if equivalent is True:
                both.append(key)
        elif decision == "fail_to_reject_h0":
            labels[key] = "equivalent_within_3_db" if equivalent is True else "inconclusive"
        else:
            labels[key] = str(decision)
    return {
        "equivalence_labels": labels,
        "effect_detected_and_equivalent": both,
        "equivalence_label_rule": (
            "effect_detected_if_holm_significant_else_equivalent_within_3_db_if_both_one_sided_"
            "tests_significant_else_inconclusive"
        ),
    }


def _family_result(
    family: dict, tests: dict[str, dict], *, role: str, run_count: int | None = None
) -> dict:
    members = list(family["member_test_ids"])
    statuses = {key: tests[key]["status"] for key in members}
    not_applicable = [
        key for key in members
        if statuses[key] == "not_applicable_target_above_lowpass"
    ]
    eligible = [key for key in members if key not in not_applicable]
    exploratory = not family["confirmatory"]
    base = {
        "schema_version": CONFIRMATORY_SCHEMA,
        "family_id": family["family_id"],
        "analysis_role": family["analysis_role"],
        "recording": family["recording"],
        "harmonic": family["harmonic"],
        "member_component_ids": list(family["member_component_ids"]),
        "member_test_ids": members,
        "regions": list(family["regions"]),
        "region_gates_other_region": False,
        "alpha": FAMILY_ALPHA,
        "test_statuses": statuses,
        "not_applicable_test_ids": not_applicable,
        "holm_set_fixed_before_data": True,
        "eligible_tests_removed_after_results": False,
        "confirmatory": role == "deciding" and not exploratory,
        "decisions_issued": False,
    }
    if exploratory:
        # D-178: computed and saved, never decides; in no confirmatory Holm family.
        base["in_confirmatory_holm_family"] = False
        base["demoted_by_decision"] = family.get("demoted_by_decision")
    labelled = role == "deciding" and not exploratory
    if not eligible:
        return {**base, "status": "not_applicable_all_targets_above_lowpass",
                "raw_p_values": {}, "adjusted_p_values": {},
                "decisions": {key: "not_applicable" for key in members},
                **({"equivalence_labels": {key: "not_applicable" for key in members},
                    "effect_detected_and_equivalent": []} if labelled else {})}
    if any(tests[key]["status"] not in {"complete"} and not str(tests[key]["status"]).startswith("exact_zero_variance")
           for key in eligible):
        return {**base, "status": "family_not_evaluable", "raw_p_values": {}, "adjusted_p_values": {},
                "decisions": {key: "not_evaluable" for key in members},
                **({"equivalence_labels": {key: "not_evaluable" for key in members},
                    "effect_detected_and_equivalent": []} if labelled else {})}
    adjusted = holm_adjust(
        {key: float(tests[key]["p_value"]) for key in eligible},
        family_id=f"{HOLM_FAMILY_PREFIX}.{family['family_id']}",
        alpha=FAMILY_ALPHA,
    )
    result = {
        **base,
        **{key: value for key, value in adjusted.items() if key != "schema_version"},
        "holm_family_size": len(eligible),
        "status": "complete",
    }
    rejected = adjusted.pop("rejected", {})
    result.pop("rejected", None)
    if exploratory:
        # D-178: the Holm numbers over this family's own eight tests are kept as a description
        # only (as for the supporting forms); no decision, no familywise claim.
        # Returned before the decision-floor branch: an exploratory test issues no decision at any count.
        result["descriptive_holm_below_alpha"] = rejected
        result["decisions"] = {
            key: "not_applicable" if key in not_applicable else "exploratory_no_decision"
            for key in members
        }
        return result
    if role == "deciding" and run_count is not None and not decisions_issued_for(run_count):
        # PM pm162 decision floor (the decided minimum, issue #588 pm165): below MAIN_DECISION_MINIMUM_RUNS the
        # deciding family is computed and saved exactly as before but issues no decision.
        # The fields below appear only here, so the output at 8 Runs and above is unchanged.
        result["decision_minimum_runs"] = MAIN_DECISION_MINIMUM_RUNS
        result["analysed_run_count"] = int(run_count)
        result["descriptive_holm_below_alpha"] = rejected
        result["decisions"] = {
            key: "not_applicable" if key in not_applicable else DESCRIPTIVE_ONLY_DECISION
            for key in members
        }
        # D-179: no label without a decision; the equivalence numbers stay descriptive.
        result["equivalence_labels"] = dict(result["decisions"])
        result["effect_detected_and_equivalent"] = []
    elif role == "deciding":
        result["decisions_issued"] = True
        result["decisions"] = {
            key: (
                "not_applicable" if key in not_applicable
                else "reject_h0" if rejected[key] else "fail_to_reject_h0"
            )
            for key in members
        }
        result["any_rejected"] = any(rejected.values())
        result.update(equivalence_labels(result["decisions"], tests))
    else:
        result["descriptive_holm_below_alpha"] = rejected
        result["decisions"] = {key: "supporting_no_decision" for key in members}
    return result


def _cells_by_region(cells_by_region: object) -> dict[str, dict[str, np.ndarray]]:
    """Both regions' cells, or a refusal: a family is never silently cut to four tests."""

    if not isinstance(cells_by_region, dict) or set(cells_by_region) != set(REGION_IDS):
        given = sorted(cells_by_region) if isinstance(cells_by_region, dict) else type(cells_by_region).__name__
        raise AnalysisError(
            "confirmatory_regions_incomplete",
            "The confirmatory families need the Run cells of both regions "
            f"{list(REGION_IDS)} (D-149: eight tests per family); got {given}",
        )
    return cells_by_region


def compute_confirmatory_families(
    cells_by_region: dict[str, dict[str, np.ndarray]],
    run_ids: list[str],
    *,
    form_id: str,
    control_override: dict | None = None,
) -> dict:
    """All six families of eight tests on one data form: four confirmatory, two exploratory (D-178).

    ``cells_by_region`` is ``{region_id: {component_id: (Run, stream[sd, wireless],
    condition) dB cells}}`` for both regions of :mod:`eeg.analysis.regions`. Each test (one
    refresh rate on one region) is the same within-recording contrast, its own run-order
    check and the one-sided t on the chosen basis; Holm runs over all eight tests of the
    family. The collision-safe controls are the same for both regions.

    D-178: H2a.3 and H2b.3 are computed exactly as before but are exploratory: no decision, in no
    confirmatory Holm family. D-179: every test carries both forms (Runs and pair means); each
    confirmatory test also carries the two one-sided equivalence tests (bounds +/-3 dB), and each
    decided confirmatory family a label per test.
    """

    if form_id not in FORM_BY_ID:
        raise AnalysisError("unknown_data_form", f"Unknown D-79 data form {form_id!r}")
    regions = _cells_by_region(cells_by_region)
    form = FORM_BY_ID[form_id]
    registry = _registry_by_id()
    lowpass = form.get("lowpass_hz")
    tests: dict[str, dict[str, dict]] = {}
    families: dict[str, dict] = {}
    for family in D78_FAMILIES:
        recording = family["recording"]
        family_tests = {}
        for region_id in REGION_IDS:
            region_cells = regions[region_id]
            for component_id in family["member_component_ids"]:
                component = registry[component_id]
                key = make_test_id(component_id, region_id)
                target = float(component["by_recording"][recording]["target_hz"])
                controls = _controls(component, recording, control_override)
                identity = {
                    "test_id": key,
                    "component_id": component_id,
                    "region_id": region_id,
                    "family_id": family["family_id"],
                    "recording": recording,
                    "form_id": form_id,
                    "active_condition_hz": int(component["active_condition_hz"]),
                    "target_hz": target,
                    "control_conditions_hz": controls,
                    "control_weights": {str(value): 1.0 / len(controls) for value in controls},
                    "estimand": "active_minus_equal_weight_collision_safe_controls_same_recording_same_region",
                    "alternative": "greater",
                }
                if lowpass is not None and target > lowpass:
                    family_tests[key] = {
                        **identity, "schema_version": TEST_SCHEMA,
                        "status": "not_applicable_target_above_lowpass", "evaluable": False,
                        "lowpass_hz": lowpass,
                    }
                    continue
                if component_id not in region_cells:
                    raise AnalysisError(
                        "confirmatory_region_cells_incomplete",
                        f"Region {region_id!r} has no Run cells for component {component_id!r}",
                    )
                cells = np.asarray(region_cells[component_id], dtype=float)
                values = _contrast(
                    cells[:, CELL_STREAM_ORDER.index(recording), :],
                    recording,
                    int(component["active_condition_hz"]),
                    controls,
                )
                if not np.isfinite(values).all():
                    family_tests[key] = {
                        **identity, "schema_version": TEST_SCHEMA,
                        "status": "not_evaluable_nonfinite_run_cells", "evaluable": False,
                    }
                    continue
                family_tests[key] = {
                    **identity,
                    **one_recording_test(
                        values, run_ids, with_both_forms=True,
                        with_equivalence=bool(family["confirmatory"]),
                    ),
                }
        tests[family["family_id"]] = family_tests
        families[family["family_id"]] = _family_result(
            family, family_tests, role=form["role"], run_count=len(run_ids)
        )
    return {
        "schema_version": CONFIRMATORY_SCHEMA,
        "decision": "D-78",
        "region_decision": "D-149",
        "form_id": form_id,
        "role": form["role"],
        "data_form": dict(form),
        "registry_id": PATH_SCREENED_REGISTRY_ID,
        "region_policy_id": REGION_POLICY_ID,
        "regions": [
            {
                "region_id": region_id,
                "channel_indices": list(REGION_BY_ID[region_id]["channel_indices"]),
                "aggregate": REGION_BY_ID[region_id]["aggregate"],
            }
            for region_id in REGION_IDS
        ],
        "test_id_rule": "component_id@region_id",
        "tests_per_family": TESTS_PER_FAMILY,
        "test_count": CONFIRMATORY_TEST_COUNT,
        "third_harmonic_decision": THIRD_HARMONIC_DECISION,
        "confirmatory_family_ids": [row["family_id"] for row in CONFIRMATORY_FAMILIES],
        "exploratory_family_ids": [row["family_id"] for row in EXPLORATORY_FAMILIES],
        "exploratory_test_count": EXPLORATORY_TEST_COUNT,
        "equivalence_decision": "D-179",
        "equivalence_bounds_db": [-EQUIVALENCE_BOUND_DB, EQUIVALENCE_BOUND_DB],
        "families": families,
        "tests": tests,
        "family_error_rate_statement": (
            "Each confirmatory family of eight tests (four refresh rates x two regions) keeps its "
            "own 5% familywise error rate (Holm over the eight tests of the family). Across all "
            "four confirmatory families the chance of at least one false positive is higher than "
            "5%. The two third-harmonic families (H2a.3, H2b.3) are exploratory (D-178): computed "
            "and reported, in no confirmatory Holm family."
        ),
        "h2_tested_regardless_of_h1": True,
        "region_gates_other_region": False,
    }


def whole_head_cells(cells_by_region: dict) -> dict[str, np.ndarray]:
    """The whole-head cells of a ``cells_by_region`` mapping (difference of differences, mixed model)."""

    return _cells_by_region(cells_by_region)[REGION_WHOLE_HEAD]


def form_cells_by_region(inputs: dict, form: dict) -> dict | None:
    """``{region_id: {component_id: dB cells}}`` of one data form, or ``None`` when the saved
    inputs lack either region (the whole form is then not evaluable; never cut to one region).

    The whole-head cells are the saved ones, exactly as before D-149. The Fp1/Fp2 cells are the
    equal-weight linear mean of the Fp1 and Fp2 per-channel Run-cell powers of the same form
    (the same retained epochs), then dB.
    """

    if form["form_id"] == DECIDING_FORM:
        whole = inputs.get("run_component_cells_db")
        channels = inputs.get("run_component_channels_linear")
    else:
        whole = (inputs.get("run_component_cells_by_pipeline_db") or {}).get(form["pipeline"])
        channels = (inputs.get("run_component_channels_linear_by_pipeline") or {}).get(form["pipeline"])
    if whole is None or channels is None:
        return None
    return {REGION_WHOLE_HEAD: whole, REGION_FP1_FP2: fp1_fp2_cells_db(channels)}


def _card_power_db_at(
    card_run_psd_linear: np.ndarray, frequencies_hz: np.ndarray, target_hz: float
) -> np.ndarray:
    """(Run, condition) whole-head dB at ``target_hz`` on the card.

    Integrates each Run-condition mean linear PSD over the frozen +/-0.5 Hz
    window (the same geometric integration as the Run features), takes the
    arithmetic mean over the 16 channels, then 10 log10 -- the same
    linear-then-dB rule as the saved component cells.
    """

    psd = np.asarray(card_run_psd_linear, dtype=float)
    out = np.full((psd.shape[0], psd.shape[1]), np.nan)
    for run_index in range(psd.shape[0]):
        for condition_index in range(psd.shape[1]):
            bandpower = integrate_target_window(
                psd[run_index, condition_index], frequencies_hz, float(target_hz),
                half_width_hz=TARGET_HALF_WIDTH_HZ,
            )["bandpower_uv2"]
            out[run_index, condition_index] = 10.0 * np.log10(float(np.mean(bandpower)))
    return out


def compute_difference_of_differences(
    cells_by_component: dict[str, np.ndarray],
    card_run_psd_linear: np.ndarray,
    frequencies_hz: np.ndarray,
    run_ids: list[str],
    *,
    form_id: str,
) -> dict:
    """Supporting test beside H2a: live rise minus card rise at the live fold position.

    A rise is power with the headset at that rate minus power at the safe
    rates, each within its own recording. Used only where the card is screened
    clean at that position. Never confirmatory; issues no decision.
    ``card_run_psd_linear`` is the card's (Run, condition, channel, frequency)
    Run-mean linear PSD for this data form.
    """

    if form_id not in FORM_BY_ID:
        raise AnalysisError("unknown_data_form", f"Unknown D-79 data form {form_id!r}")
    lowpass = FORM_BY_ID[form_id].get("lowpass_hz")
    registry = _registry_by_id()
    frequencies = np.asarray(frequencies_hz, dtype=float)
    tests = {}
    for family in D78_FAMILIES:  # beside H2a.1-.3, as before D-178
        if family["recording"] != "wireless":
            continue
        for component_id in family["member_component_ids"]:
            component = registry[component_id]
            screen = component["card_screen_at_live_position"]
            target = float(component["by_recording"]["wireless"]["target_hz"])
            live_controls = list(component["by_recording"]["wireless"]["control_conditions_hz"])
            row = {
                "component_id": component_id,
                "beside_family_id": family["family_id"],
                "live_target_hz": target,
                "active_condition_hz": int(component["active_condition_hz"]),
                "live_control_conditions_hz": live_controls,
                "card_control_conditions_hz": list(screen["control_conditions_hz"]),
                "card_active_condition_collisions": screen["active_condition_collisions"],
                "card_clean_at_position": bool(screen["card_clean_at_position"]),
                "estimand": "live_rise_minus_card_rise_at_live_fold_position",
                "alternative": "greater",
                "scientific_role": "supporting_never_confirmatory",
            }
            if not screen["card_clean_at_position"]:
                tests[component_id] = {**row, "status": "not_applicable_card_not_clean_at_position"}
                continue
            if lowpass is not None and target > lowpass:
                tests[component_id] = {**row, "status": "not_applicable_target_above_lowpass"}
                continue
            cells = np.asarray(cells_by_component[component_id], dtype=float)
            live_rise = _contrast(
                cells[:, CELL_STREAM_ORDER.index("wireless"), :], "wireless",
                int(component["active_condition_hz"]), live_controls,
            )
            try:
                card_cells = _card_power_db_at(card_run_psd_linear, frequencies, target)
            except (ValueError, IndexError) as exc:
                tests[component_id] = {
                    **row,
                    "status": "not_evaluable_card_spectrum_invalid",
                    "message": str(exc),
                }
                continue
            card_rise = _contrast(
                card_cells, "sd", int(component["active_condition_hz"]),
                list(screen["control_conditions_hz"]),
            )
            values = live_rise - card_rise
            if not np.isfinite(values).all():
                tests[component_id] = {**row, "status": "not_evaluable_nonfinite_run_cells"}
                continue
            test = one_recording_test(values, run_ids)
            card_interval = (
                _card_rise_interval(card_rise, run_ids, test["analysis_basis"])
                if test.get("evaluable")
                else None
            )
            tests[component_id] = {
                **row,
                **test,
                "schema_version": DOD_SCHEMA,
                "live_rise_db": live_rise.tolist(),
                "card_rise_db": card_rise.tolist(),
                "mean_live_rise_db": float(np.mean(live_rise)),
                "mean_card_rise_db": float(np.mean(card_rise)),
                # Lane C 4a: same CI definition and same basis as the difference.
                "card_rise_confidence_interval_95_db": card_interval,
                "card_rise_ci_basis": test["analysis_basis"],
                "reading_rule_id": READING_RULE_ID,
                "reading": card_rise_reading(
                    test.get("confidence_interval_95_db"), card_interval
                ),
            }
    return {
        "schema_version": DOD_SCHEMA,
        "decision": "D-78",
        "form_id": form_id,
        "scientific_role": "supporting_never_confirmatory",
        "decisions_issued": False,
        "multiplicity_adjustment": "none_supporting_only",
        "interpretation_scenarios": {
            "pure_folding": "live rise > 0, card rise ~ 0: difference > 0",
            "genuine_signal_at_fold_frequency": "both rise equally: difference ~ 0",
            "both": "difference > 0 but smaller than the live rise",
        },
        "tests": tests,
    }


__all__ = [
    "CONFIRMATORY_FAMILIES",
    "D78_FAMILIES",
    "EQUIVALENCE_BOUND_DB",
    "EXPLORATORY_FAMILIES",
    "EXPLORATORY_TEST_COUNT",
    "HISTORICAL_D78_FAMILIES",
    "equivalence_labels",
    "DATA_FORMS",
    "DECIDING_FORM",
    "FAMILY_BY_ID",
    "FORM_BY_ID",
    "compute_confirmatory_families",
    "CONFIRMATORY_TEST_COUNT",
    "TESTS_PER_FAMILY",
    "compute_difference_of_differences",
    "form_cells_by_region",
    "one_recording_test",
    "whole_head_cells",
    "within_recording_contrast",
]
