"""the main results recomputed with repaired SD windows dropped (sensitivity check only).

Recorded decision (operator)
"The report adds a sensitivity check: the main results (H1–H3) are recomputed with every
window that contains a repaired card row dropped instead of repaired, and shown next to the
main results in an appendix table. The main results stay as defines them."

What this module does (implementation, not the decision text)

* A *window* is one SD epoch slice (the 10-second slice), the unit already drops
  when it is not evaluable. A window *contains a repaired card row* when a row that
  repaired (``sd_row_repairs.repairs[*].repaired`` true) has a persisted row index inside the
  slice's half-open bounds ``sd.source_persisted_bounds``. A repaired row between slices is in
  no window. Live-stream windows hold no card rows and are never dropped.
* Dropped means the SD epoch is treated exactly like an SD epoch not evaluable: it
  is left out of that Run's SD condition cell. The windows already drops stay dropped.
* The floor (a Run counts only if no condition loses more than 1 of 24 SD epochs) is NOT
  applied: this is a sensitivity check, not an exclusion. No Run is ever dropped. A condition
  that loses every window gets no SD cell for that Run, which the table states; a test that
  rests on it is marked not estimable with the reason.
* "The main results (H1–H3)" are the six D-78 families (H1; H2a.1-.3; H2b.2-.3; since D-178
  H2a.3 and H2b.3 are exploratory, and their rows are marked so)
  which together cover harmonics 1 to 3. They are recomputed with the same estimator (the
  one-sided Run-level t, on the 24 Runs or the 12 reversal-pair means by that recording's own
  run-order check), the same collision-safe controls, the same Holm families and alpha, on
  every data form (raw decides). None of these tests uses a permutation or a seed; the
  maps (which do) are not part of H1–H3 and are not recomputed.

The recompute is on by default in the analysis (``analyze_ordinary_experiment``; an explicit
``sd_repaired_row_sensitivity=False`` turns it off, for tests). The result is saved as a durable analysis output (:data:`D100_ARTIFACT_RELATIVE_PATH`) with
its own digest; the report reads it from disk and recomputes nothing.
"""

from __future__ import annotations

import copy

from eeg.contracts.canonical_json import canonical_json_sha256
from eeg.contracts.d100_digest import D100_SCHEMA, payload_digest, verify_d100_sensitivity

from .confirmatory_families import (
    D78_FAMILIES,
    DATA_FORMS,
    DECIDING_FORM,
    compute_confirmatory_families,
    form_cells_by_region,
)
from .components import build_path_screened_control_registry
from .contracts import AnalysisError
from .regions import REGION_FP1_FP2, REGION_WHOLE_HEAD, split_test_id
from .scientific_policy import CONDITIONS
from .sd_epoch_floor import D96_EVIDENCE_MISSING_ERROR, NOT_EVALUABLE

D100_POLICY_ID = "experiment1_d100_sd_repaired_row_sensitivity.v1"
D100_ARTIFACT_RELATIVE_PATH = (
    "outputs/reporting_support/d100_sd_repaired_row_sensitivity.v1.json"
)
SD_REPAIRED_ROWS_REPAIR = "repair"  # main path
SD_REPAIRED_ROWS_DROP = "drop"  # sensitivity recompute
SD_REPAIRED_ROWS_MODES = (SD_REPAIRED_ROWS_REPAIR, SD_REPAIRED_ROWS_DROP)
D100_MODE_ERROR = "scientific_d100_mode_invalid"
D100_EVIDENCE_ERROR = "scientific_d100_repair_evidence_invalid"
WINDOW_DEFINITION = "sd_epoch_slice_whose_persisted_bounds_hold_a_d96_repaired_row"


def repaired_rows(extraction_manifest: dict) -> list[int]:
    """Persisted row indices of every card row repaired (fails closed without the listing)."""

    block = (extraction_manifest or {}).get("sd_row_repairs")
    if not isinstance(block, dict):
        raise AnalysisError(
            D96_EVIDENCE_MISSING_ERROR,
            "the source extraction has no sd_row_repairs block (D-96); D-100 cannot find the repaired rows",
        )
    rows = set()
    for item in block.get("repairs") or []:
        if not item.get("repaired"):
            continue
        index = item.get("persisted_row_index")
        if isinstance(index, bool) or not isinstance(index, int):
            raise AnalysisError(
                D100_EVIDENCE_ERROR,
                "a repaired card row has no persisted row index (D-100 cannot place it in a window)",
            )
        rows.add(int(index))
    return sorted(rows)


def repaired_row_sd_epochs(epochs: list[dict], extraction_manifest: dict) -> list[int]:
    """Sequence indices of the SD windows (epoch slices) that hold a -repaired card row."""

    rows = repaired_rows(extraction_manifest)
    if not rows:
        return []
    found = []
    for epoch in epochs:
        sd = epoch.get("sd") or {}
        bounds = sd.get("source_persisted_bounds")
        if (
            not isinstance(bounds, (list, tuple))
            or len(bounds) != 2
            or not all(isinstance(v, int) and not isinstance(v, bool) for v in bounds)
            or bounds[0] > bounds[1]
        ):
            raise AnalysisError(
                D100_EVIDENCE_ERROR,
                f'Epoch {epoch.get("sequence_index")} has no SD slice bounds; D-100 cannot tell whether '
                "it holds a repaired card row (re-extract the Run)",
            )
        start, end = int(bounds[0]), int(bounds[1])
        inside = [row for row in rows if start <= row < end]
        listed = sd.get("corrupt_rows_in_slice")
        if listed is not None and not set(inside) <= {int(v) for v in listed}:
            raise AnalysisError(
                D100_EVIDENCE_ERROR,
                f'Epoch {epoch.get("sequence_index")}: the extraction record does not list repaired row(s) '
                f"{sorted(set(inside) - {int(v) for v in listed})} inside its SD slice; the record is inconsistent",
            )
        if inside:
            found.append(int(epoch["sequence_index"]))
    return sorted(found)


def drop_accounting(run_id: str, epochs: list[dict], repaired_epochs: list[int]) -> list[dict]:
    """Per condition: the SD windows out because already drops them, and those adds."""

    rows = []
    repaired = set(repaired_epochs)
    for condition in CONDITIONS:
        members = [row for row in epochs if int(row["condition_hz"]) == condition]
        not_evaluable = sorted(
            int(row["sequence_index"]) for row in members
            if (row.get("sd") or {}).get("sd_evaluability") == NOT_EVALUABLE
        )
        added = sorted(
            int(row["sequence_index"]) for row in members
            if int(row["sequence_index"]) in repaired and int(row["sequence_index"]) not in set(not_evaluable)
        )
        used = len(members) - len(not_evaluable) - len(added)
        rows.append({
            "run_id": run_id,
            "condition_hz": int(condition),
            "planned": len(members),
            "dropped_not_evaluable_sequence_indices": not_evaluable,
            "dropped_repaired_row_sequence_indices": added,
            "sd_windows_used": used,
            "all_windows_lost": used == 0,
        })
    return rows


def _family_view(confirmatory: dict, form_id: str) -> dict:
    return ((confirmatory.get("by_form") or {}).get(form_id) or {})


def _estimable(status: object) -> bool:
    text = str(status or "")
    return text == "complete" or text.startswith("exact_zero_variance")


SENSITIVITY_NO_DECISION = "sensitivity_no_decision"


def relabel_as_sensitivity(form_result: dict) -> dict:
    """Mark one recomputed form as a sensitivity check that issues no decision (numbers unchanged).

    ``compute_confirmatory_families`` labels the raw form "deciding"; here the same Holm
    results are kept, but each family is saved with ``confirmatory`` and ``decisions_issued``
    false, and whether each adjusted p is at or below the family's own alpha is kept as the
    descriptive ``descriptive_holm_below_alpha`` (as the supporting forms already do).
    """

    result = copy.deepcopy(form_result)
    result["source_form_role"] = result.get("role")
    result["role"] = "sensitivity"
    for family in (result.get("families") or {}).values():
        decisions = family.get("decisions") or {}
        if "descriptive_holm_below_alpha" not in family:
            family["descriptive_holm_below_alpha"] = {
                key: value == "reject_h0"
                for key, value in decisions.items()
                if value in {"reject_h0", "fail_to_reject_h0"}
            }
        family["decisions"] = {
            key: (
                SENSITIVITY_NO_DECISION
                if value in {"reject_h0", "fail_to_reject_h0", "supporting_no_decision", "exploratory_no_decision"}
                else value
            )
            for key, value in decisions.items()
        }
        family.pop("any_rejected", None)
        # stats-review S-F2: the D-179 labels derive from the decisions, so a sensitivity form
        # carries none (the two one-sided p values and 90% intervals per test are kept).
        if "equivalence_labels" in family:
            family["equivalence_labels"] = {
                key: (
                    SENSITIVITY_NO_DECISION
                    if value in {"effect_detected", "equivalent_within_3_db", "inconclusive"}
                    else value
                )
                for key, value in family["equivalence_labels"].items()
            }
        family.pop("effect_detected_and_equivalent", None)
        family["confirmatory"] = False
        family["decisions_issued"] = False
        family["scientific_role"] = "sensitivity_check_no_decisions"
    return result


_REGION_SHORT = {REGION_WHOLE_HEAD: "whole head", REGION_FP1_FP2: "Fp1/Fp2"}


def _holm_note(form_result: dict, family_id: str, family: dict) -> str | None:
    """a data failure makes the whole family not evaluable; say so and name the failed tests."""

    if family.get("status") != "family_not_evaluable":
        return None
    tests = (form_result.get("tests") or {}).get(family_id) or {}
    # D-149: a family holds both regions, so each failed test names its region.
    failed = [
        f'{test.get("active_condition_hz")} Hz {_REGION_SHORT.get(split_test_id(key)[1], "")}'.rstrip()
        for key, test in tests.items()
        if not _estimable(test.get("status"))
    ]
    return (
        "Holm not applied: family not evaluable (D-82(b)); "
        f'{", ".join(failed) or "a member test"} not estimable'
    )


def _test_summary(form_result: dict, family_id: str, component_id: str) -> dict:
    """``component_id`` is the test id (``component@region``) since D-149."""

    test = ((form_result.get("tests") or {}).get(family_id) or {}).get(component_id) or {}
    family = (form_result.get("families") or {}).get(family_id) or {}
    interval = test.get("confidence_interval_95_db")
    status = str(test.get("status") or form_result.get("status") or "not_evaluable")
    estimable = _estimable(status)
    decision = (family.get("decisions") or {}).get(component_id)
    below = (family.get("descriptive_holm_below_alpha") or {}).get(component_id)
    if below is None and decision in {"reject_h0", "fail_to_reject_h0"}:
        below = decision == "reject_h0"
    return {
        "status": status,
        "estimate_db": test.get("mean_difference_db") if estimable else None,
        "confidence_interval_95_db": list(interval) if estimable and interval else None,
        "p_value": test.get("p_value") if estimable else None,
        "holm_adjusted_p": (family.get("adjusted_p_values") or {}).get(component_id),
        "holm_below_alpha": below,
        "alpha": family.get("alpha"),
        "decision": decision,
        "family_status": family.get("status"),
        "holm_note": _holm_note(form_result, family_id, family),
        "analysis_basis": test.get("analysis_basis"),
    }


def _lost_reason(lost: list[dict], conditions: list[int]) -> str | None:
    hits = [item for item in lost if int(item["condition_hz"]) in set(conditions)]
    if not hits:
        return None
    named = ", ".join(f'{item["run_id"]} at {item["condition_hz"]} Hz' for item in hits)
    return (
        "not estimable: every SD window was dropped for a condition this test uses "
        f"({named}), so that Run has no SD cell for it; the floor rule is not applied and no Run is dropped"
    )


# T-431: the digest and its check live in a pure contract module the report imports.
_payload_digest = payload_digest


def build_d100_sensitivity(main_confirmatory: dict, sensitivity_inputs: dict) -> dict:
    """Recompute the families from drop-mode inputs and save them beside the main results."""

    accounting = list(sensitivity_inputs.get("d100_sd_drop_accounting") or [])
    if not accounting:
        raise AnalysisError(
            D100_MODE_ERROR, "D-100 sensitivity inputs were not prepared in drop mode"
        )
    run_ids = [str(row.get("run_id") or "") for row in sensitivity_inputs["ordered_authority"]]
    by_form = {}
    for form in DATA_FORMS:
        # D-149: both regions, from the drop-mode inputs' own per-channel cells.
        cells = form_cells_by_region(sensitivity_inputs, form)
        if cells is None:
            by_form[form["form_id"]] = {
                "form_id": form["form_id"], "role": form["role"],
                "status": "not_evaluable_saved_form_cells_unavailable",
            }
            continue
        by_form[form["form_id"]] = relabel_as_sensitivity(
            compute_confirmatory_families(cells, run_ids, form_id=form["form_id"])
        )
    lost = [
        {"run_id": row["run_id"], "condition_hz": row["condition_hz"]}
        for row in accounting if row["all_windows_lost"]
    ]
    registry = {
        row["component_id"]: row for row in build_path_screened_control_registry()["components"]
    }
    main_deciding = _family_view(main_confirmatory, DECIDING_FORM)
    sens_deciding = by_form.get(DECIDING_FORM) or {}
    rows = []
    for family in D78_FAMILIES:
        recording = family["recording"]
        # D-149: one row per test of the family (rate x region), 48 in all. D-178: the 16
        # third-harmonic rows stay, marked exploratory.
        for key in family["member_test_ids"]:
            component_id, region_id = split_test_id(key)
            component = registry[component_id]
            controls = [int(v) for v in component["by_recording"][recording]["control_conditions_hz"]]
            used = sorted({int(component["active_condition_hz"]), *controls})
            sensitivity = _test_summary(sens_deciding, family["family_id"], key)
            reason = _lost_reason(lost, used) if recording == "sd" else None
            if reason and sensitivity["estimate_db"] is None:
                sensitivity["reason"] = reason
            elif sensitivity["estimate_db"] is None:
                sensitivity["reason"] = f'not estimable: {sensitivity["status"]}'
            rows.append({
                "family_id": family["family_id"],
                "analysis_role": family["analysis_role"],
                "component_id": component_id,
                "region_id": region_id,
                "test_id": key,
                "recording": recording,
                "active_condition_hz": int(component["active_condition_hz"]),
                "conditions_used_hz": used,
                "main": _test_summary(main_deciding, family["family_id"], key),
                "sensitivity": sensitivity,
            })
    windows = [
        {
            "run_id": row["run_id"],
            "condition_hz": row["condition_hz"],
            "planned": row["planned"],
            "dropped_not_evaluable": len(row["dropped_not_evaluable_sequence_indices"]),
            "dropped_repaired_row": len(row["dropped_repaired_row_sequence_indices"]),
            "dropped_repaired_row_sequence_indices": list(row["dropped_repaired_row_sequence_indices"]),
            "sd_windows_used": row["sd_windows_used"],
            "all_windows_lost": row["all_windows_lost"],
        }
        for row in accounting
    ]
    artifact = {
        "schema_version": D100_SCHEMA,
        "policy_id": D100_POLICY_ID,
        "decision": "D-100",
        "scientific_role": "sensitivity_check_not_an_exclusion",
        "main_results_unchanged": True,
        "sd_epoch_floor_applied": False,
        "window_definition": WINDOW_DEFINITION,
        "drop_rule": "treated_as_sd_epoch_not_evaluable_left_out_of_the_sd_condition_cell",
        "live_stream_affected": False,
        "deciding_form": DECIDING_FORM,
        "decisions_issued": False,
        "same_as_main": [
            "within_recording_contrast_and_collision_safe_controls",
            "one_sided_run_level_t_with_own_run_order_check",
            "holm_within_each_d78_family_alpha_0.05",
            "data_forms_d79",
        ],
        "not_recomputed": [
            "maps (cluster and FDR permutation tests are not part of H1-H3)",
            "robustness checks, mixed model, ANOVA, Friedman",
            "difference of differences (supporting)",
        ],
        "totals": {
            "runs": len({row["run_id"] for row in accounting}),
            "windows_dropped_for_repaired_rows": sum(w["dropped_repaired_row"] for w in windows),
            "windows_dropped_not_evaluable_as_in_main": sum(w["dropped_not_evaluable"] for w in windows),
        },
        "conditions_with_all_windows_lost": lost,
        "windows_dropped": windows,
        "rows": rows,
        "sensitivity_confirmatory_by_form": by_form,
        "main_confirmatory_reference": {
            "artifact": "outputs/multiplicity/confirmatory_families.v4.json",
            "deciding_form_sha256": canonical_json_sha256(copy.deepcopy(main_deciding)),
        },
    }
    artifact["digest"] = {"result_sha256": _payload_digest(artifact)}
    return artifact


__all__ = [
    "D100_ARTIFACT_RELATIVE_PATH",
    "D100_POLICY_ID",
    "D100_SCHEMA",
    "SD_REPAIRED_ROWS_DROP",
    "SD_REPAIRED_ROWS_MODES",
    "SD_REPAIRED_ROWS_REPAIR",
    "build_d100_sensitivity",
    "drop_accounting",
    "repaired_row_sd_epochs",
    "repaired_rows",
    "verify_d100_sensitivity",
]
