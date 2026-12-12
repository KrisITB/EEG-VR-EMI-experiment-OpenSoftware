"""Non-inferential reporting-support artifacts for Experiment 1.

These builders consolidate already-prepared analysis/QC inputs.  They do not
select observations, fit models, calculate hypothesis-test p-values, or alter
the frozen primary, robustness, sensitivity, or supporting results.
"""

from __future__ import annotations

import math
from typing import Any

import numpy as np

from eeg.run_count import run_count_of

from .components import build_path_screened_control_registry
from .processing import LOWPASS_HZ
from .scientific_policy import CONDITIONS, STREAMS


QC_SCHEMA = "experiment1_analysis_acquisition_qc_summary.v1"
PROCESSING_SENSITIVITY_SCHEMA = "experiment1_processing_sensitivity_summary.v2"
REPORTING_SUPPORT_ROLE = "reporting_support_extension_non_inferential"


def _available(value: Any) -> Any:
    return value if value is not None else "not_available_in_prepared_analysis_input"


def build_acquisition_qc_summary(dataset: dict, inputs: dict) -> dict:
    """Consolidate only QC evidence already carried into analysis preparation."""

    accepted = list(dataset.get("accepted_inputs") or [])
    authority = {
        str(row.get("run_id")): row for row in inputs.get("ordered_authority") or []
    }
    prepared_qc = {
        str(row.get("run_id")): row for row in inputs.get("acquisition_qc_evidence") or []
    }
    timing = {
        str(row.get("run_id")): row for row in inputs.get("timing_evidence") or []
    }
    synthetic = str(dataset.get("source_type") or "") == "synthetic_report_fixture"
    runs = []
    for position, row in enumerate(accepted, 1):
        run_id = str(row.get("run_id") or "")
        source = authority.get(run_id) or {}
        qc = prepared_qc.get(run_id) or {}
        centered = timing.get(run_id) or {}
        included_epochs = list(centered.get("included_epoch_identities") or [])
        runs.append({
            "accepted_run_position": position,
            "formal_slot": _available(row.get("formal_slot") or row.get("allocation_slot_ref")),
            "run_id": run_id,
            "accepted_attempt": _available(row.get("attempt_id") or source.get("attempt_id")),
            "reversal_pair_identity": _available(row.get("reversal_pair_id")),
            "reversal_role": _available(row.get("reversal_role")),
            "attempt_status": "accepted" if run_id else "not_available_in_prepared_analysis_input",
            "retained_epoch_count": len(included_epochs),
            # a Run that lost SD epochs to corrupt card rows is not reported as plainly complete.
            "retained_epoch_completeness": (
                "incomplete_or_unavailable" if len(included_epochs) != 96
                else "complete_96_of_96" if not (qc.get("sd_not_evaluable_sequence_indices") or [])
                else f"complete_96_of_96_sd_{96 - len(qc['sd_not_evaluable_sequence_indices'])}_of_96_evaluable"
            ),
            "sd_epoch_floor_per_condition": (qc.get("sd_epoch_floor") or {}).get("per_condition") or {},
            "wireless_packet_integrity": _available(qc.get("wireless_packet_integrity")),
            "sd_row_integrity": _available(qc.get("sd_row_integrity")),
            # every corrupt card row repaired by linear interpolation, and the SD epochs lost to two or more in a row.
            "sd_corrupt_row_repairs": list(qc.get("sd_corrupt_row_repairs") or []),
            # pm623: every live row repaired as a copy of a corrupt card row (reporting only).
            "live_corrupt_copy_repairs": list(qc.get("live_corrupt_copy_repairs") or []),
            "sd_not_evaluable_sequence_indices": list(qc.get("sd_not_evaluable_sequence_indices") or []),
            # how the slices were placed on the computer's clock (reporting only; the allowance is OPEN).
            "slice_placement": qc.get("d98_placement") or "not_available_in_prepared_analysis_input",
            "rail_saturation_state": _available(qc.get("rail_saturation_state")),
            "refresh_adherence_status": _available(qc.get("refresh_adherence_status")),
            "screenshot_evidence_completeness": _available(qc.get("screenshot_evidence_completeness")),
            "semantic_marker_completeness": _available(qc.get("semantic_marker_completeness")),
            "synchronization_anchor_count": _available(qc.get("synchronization_anchor_count")),
            "synchronization_anchor_temporal_span_seconds": _available(qc.get("synchronization_anchor_temporal_span_seconds")),
            "effective_sd_sps": _available(qc.get("effective_sd_sps")),
            "clock_drift_ppm": _available(qc.get("clock_drift_ppm")),
            "synchronization_residual_rms_seconds": _available(qc.get("synchronization_residual_rms_seconds")),
            "synchronization_residual_median_absolute_seconds": _available(qc.get("synchronization_residual_median_absolute_seconds")),
            "synchronization_residual_p95_absolute_seconds": _available(qc.get("synchronization_residual_p95_absolute_seconds")),
            "synchronization_residual_maximum_absolute_seconds": _available(qc.get("synchronization_residual_maximum_absolute_seconds")),
            "feature_issue_codes": list(qc.get("feature_issue_codes") or []),
            # F (pm256): measured headset rates against the declared ones (reporting only).
            "display_rates": dict(qc.get("display_rates") or {"status": "not_recorded", "rows": []}),
            # PM ruling L2: the display-rate limit the Run was judged against (its QC row 16).
            "display_rate_limit": dict(
                qc.get("display_rate_limit") or {"status": "not_recorded", "value_hz": None}
            ),
            "source_identities": {
                key: source[key]
                for key in (
                    "run_feature_id", "feature_config_id", "source_extraction_id",
                    "feature_manifest_ref", "component_registry_digest",
                )
                if source.get(key) is not None
            },
            "evidence_class": "synthetic_test_qc_evidence" if synthetic else "saved_operational_qc_evidence",
        })
    return {
        "schema_version": QC_SCHEMA,
        "scientific_role": REPORTING_SUPPORT_ROLE,
        "inference_performed": False,
        "scientific_outcomes_used_as_qc_inputs": False,
        "evidence_class": "synthetic_test_qc_evidence_not_hardware_validation" if synthetic else "saved_operational_qc_evidence",
        "dataset_id": dataset.get("dataset_id"),
        "aggregate": {
            "accepted_run_count": len(runs),
            "expected_accepted_run_count": run_count_of(inputs),
            "complete_retained_epoch_run_count": sum(
                item["retained_epoch_completeness"] == "complete_96_of_96" for item in runs
            ),
            "reversal_pair_count": len({
                item["reversal_pair_identity"] for item in runs
                if isinstance(item["reversal_pair_identity"], str)
                and not item["reversal_pair_identity"].startswith("not_available")
            }),
            "failed_attempt_count": _available(dataset.get("failed_attempt_count")),
            "repeated_attempt_count": _available(dataset.get("repeated_attempt_count")),
            "hardware_validation_claimed": False,
        },
        "runs": runs,
        "limitations": [
            "Unavailable fields remain explicitly unavailable; this artifact does not infer them.",
            *(
                ["The fast mathematical fixture begins at the prepared-analysis boundary and is not hardware, packet, SD-row, refresh, screenshot, marker, or synchronization validation."]
                if synthetic else []
            ),
        ],
    }


def _component_differences(cells: np.ndarray, component: dict, path_component: dict) -> np.ndarray:
    """(N, stream) within-recording contrasts with that recording's own controls."""

    active = CONDITIONS.index(int(component["active_condition_hz"]))
    columns = []
    for stream_index, stream in enumerate(STREAMS):
        controls = [
            CONDITIONS.index(int(value))
            for value in path_component["by_recording"][stream]["control_conditions_hz"]
        ]
        if not controls:
            columns.append(np.full(cells.shape[0], np.nan, dtype="<f8"))
            continue
        columns.append(cells[:, stream_index, active] - np.mean(cells[:, stream_index, controls], axis=1))
    return np.stack(columns, axis=1)


# raw decides; the two filtered forms support. The no-notch
# and BrainFlow variants (and the SciPy-BrainFlow comparison) were deleted.
PIPELINE_ROLES = {
    "raw": "DECIDING",
    "highpass_notch": "SUPPORTING",
    "highpass_notch_lowpass40": "SUPPORTING",
}


def build_processing_sensitivity_summary(inputs: dict) -> dict:
    """Summarize the three data forms' contrasts without adding inference."""

    run_count = run_count_of(inputs)
    pipeline_cells = inputs.get("run_component_cells_by_pipeline_db") or {}
    registry = inputs["component_registry"]
    path_registry = inputs.get("path_screened_control_registry") or build_path_screened_control_registry()
    path_by_id = {row["component_id"]: row for row in path_registry["components"]}
    rows = []
    primary_signs: dict[tuple[str, str], int] = {}
    for component in registry["components"]:
        component_id = str(component["component_id"])
        primary_cells = np.asarray(inputs["run_component_cells_db"][component_id], dtype="<f8")
        primary_diff = _component_differences(primary_cells, component, path_by_id[component_id])
        for stream_index, stream in enumerate(STREAMS):
            mean = float(np.mean(primary_diff[:, stream_index]))
            primary_signs[(component_id, stream)] = 0 if mean == 0.0 else (1 if mean > 0.0 else -1)

    roles = dict(PIPELINE_ROLES)
    for component in registry["components"]:
        component_id = str(component["component_id"])
        for pipeline in roles:
            component_cells = (pipeline_cells.get(pipeline) or {}).get(component_id)
            if component_cells is None and pipeline == "raw":
                component_cells = inputs["run_component_cells_db"].get(component_id)
            if component_cells is None:
                for stream in STREAMS:
                    rows.append({
                        "component_id": component_id,
                        "pathway": stream,
                        "pipeline": pipeline,
                        "pipeline_role": roles[pipeline],
                        "evaluability": "not_evaluable_saved_pipeline_cells_unavailable",
                    })
                continue
            values = _component_differences(
                np.asarray(component_cells, dtype="<f8"), component, path_by_id[component_id]
            )
            for stream_index, stream in enumerate(STREAMS):
                target = float(path_by_id[component_id]["by_recording"][stream]["target_hz"])
                if pipeline == "highpass_notch_lowpass40" and target > LOWPASS_HZ:
                    rows.append({
                        "component_id": component_id,
                        "pathway": stream,
                        "pipeline": pipeline,
                        "pipeline_role": roles[pipeline],
                        "target_hz": target,
                        "evaluability": "not_applicable_target_above_lowpass",
                    })
                    continue
                current = values[:, stream_index]
                finite = np.isfinite(current)
                if current.shape[0] != run_count or np.count_nonzero(finite) != run_count:
                    rows.append({
                        "component_id": component_id,
                        "pathway": stream,
                        "pipeline": pipeline,
                        "pipeline_role": roles[pipeline],
                        "evaluability": "not_evaluable_incomplete_run_series",
                        "run_count": run_count,
                    })
                    continue
                mean = float(np.mean(current))
                sign = 0 if mean == 0.0 else (1 if mean > 0.0 else -1)
                rows.append({
                    "component_id": component_id,
                    "pathway": stream,
                    "pipeline": pipeline,
                    "pipeline_role": roles[pipeline],
                    "target_hz": target,
                    "evaluability": "complete",
                    "run_count": run_count,
                    "mean_active_minus_control_db": mean,
                    "sample_standard_deviation_db": float(np.std(current, ddof=1)),
                    "range_db": [float(np.min(current)), float(np.max(current))],
                    "direction_sign": sign,
                    "direction_consistent_with_primary": sign == primary_signs[(component_id, stream)],
                    "run_values_db": current.tolist(),
                })
    return {
        "schema_version": PROCESSING_SENSITIVITY_SCHEMA,
        "scientific_role": REPORTING_SUPPORT_ROLE,
        "decision": "D-79",
        "inference_performed": False,
        "confirmatory_family_created": False,
        "primary_result_replacement_allowed": False,
        "estimator": "same_frozen_run_cell_active_minus_equal_weight_path_screened_control_estimator",
        "pipelines": roles,
        "series": rows,
        "interpretation": (
            "Raw decides. The high-pass + notch and high-pass + notch + 40 Hz low-pass "
            "forms are supporting summaries (targets above 40 Hz are not applicable "
            "for the low-pass form); neither can rescue, invalidate, replace, or vote "
            "with the raw result."
        ),
    }


__all__ = [
    "QC_SCHEMA",
    "PROCESSING_SENSITIVITY_SCHEMA",
    "build_acquisition_qc_summary",
    "build_processing_sensitivity_summary",
]
