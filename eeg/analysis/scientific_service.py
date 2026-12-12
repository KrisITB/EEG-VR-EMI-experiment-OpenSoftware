"""Current ordinary scientific-analysis service with Run-level primary inference."""

from __future__ import annotations

import json
import os
from copy import deepcopy
import platform
import shutil
import uuid
from pathlib import Path

import numpy as np

from .noise_floor import (
    D54_ARTIFACT_RELATIVE_PATH,
    build_noise_floor_sensitivity,
)
from .run_level_diagnostics import build_run_level_descriptive_diagnostics
from .reporting_support import (
    build_acquisition_qc_summary,
    build_processing_sensitivity_summary,
)
from eeg.acquisition.io import atomic_write_json
from eeg.acquisition.study_state import Experiment1StudyState
from eeg.contracts.canonical_json import canonical_json_sha256
from eeg.contracts.registry_lock import registry_write_lock
from eeg.contracts.study_state import StudyStateError
from eeg.extraction.dataset import verify_experiment_dataset
from eeg.extraction.ordinary import verify_ordinary_run_extraction

from .components import (
    PATH_SCREENED_REGISTRY_SCHEMA,
    UNION_REGISTRY_SCHEMA,
    build_component_registry,
    build_path_screened_control_registry,
)
from .declared_rates import load_declared_rates
from .confirmatory_families import (
    CONFIRMATORY_FAMILIES,
    D78_FAMILIES,
    DATA_FORMS,
    EXPLORATORY_FAMILIES,
    DECIDING_FORM,
    compute_confirmatory_families,
    compute_difference_of_differences,
    form_cells_by_region,
    within_recording_contrast,
)
from .slice_dependence import slice_dependence_summary
from .regions import REGION_IDS, REGION_WHOLE_HEAD, split_test_id
from .robustness_disagreement import rank_check_disagreements
from .compatible_interference import (
    D82C_ARTIFACT_RELATIVE_PATH,
    build_compatible_interference,
)
from .contracts import (
    LEAVE_ONE_OUT_SCHEMA_VERSION,
    AnalysisConfig,
    AnalysisError,
    OrdinaryAnalysisResultRef,
    PROCESSING_POLICY_ID,
    ProgressCallback,
    TARGET_POLICY_ID,
    WELCH_POLICY_ID,
)
from .lmm_v2 import design_contrast, fit_recording_condition_lmm
from .map_statistics import (
    benjamini_hochberg,
    cluster_permutation_map,
    permutation_schedule,
    schedule_digest,
)
from .provenance import (
    git_provenance,
    scientific_dependency_snapshot,
)
from .run_order_dependence import (
    BASIS_REVERSAL_PAIR_MEANS,
    BASIS_TWENTY_FOUR_RUN,
    RUN_ORDER_DEPENDENCE_SCHEMA,
    component_dependence_outcome,
    reversal_pair_means,
    run_order_dependence_policy,
    run_order_panel_data,
)
from .run_features import (
    DEFAULT_FEATURE_CONFIG_ID,
    ORDINARY_RUN_FEATURE_SCHEMA,
    build_ordinary_run_features,
    verify_ordinary_run_features,
)
from .scientific_inputs import prepare_scientific_inputs
from .scientific_stats import MINIMUM_UNITS, insufficient_units
from eeg.run_count import pair_count, run_count_of, study_run_count
from .d100_sensitivity import (
    D100_ARTIFACT_RELATIVE_PATH,
    SD_REPAIRED_ROWS_DROP,
    build_d100_sensitivity,
)
from .visualizations import build_publication_visualizations, topomap_sensor_coordinates
from .scientific_policy import (
    CONDITIONS,
    INFLUENCE_POLICY_ID,
    PERMUTATION_COUNT,
    PRIMARY_RESULT_STATE_POLICY_ID,
    ROBUSTNESS_SCOPE_POLICY_ID,
    SCIENTIFIC_ANALYSIS_POLICY_ID,
    STREAMS,
    heatmap_minimum_contributing_runs,
    ordinary_scientific_analysis_policy,
)
from .scientific_stats import (
    PRIMARY_COMPONENT_SCHEMA,
    friedman_four_condition,
    holm_adjust,
    repeated_measures_anova_refresh,
    run_level_one_sample_t,
    wilcoxon_hodges_lehmann,
)
from .storage import (
    now,
    write_array,
    write_json,
    write_jsonl,
)


SCIENTIFIC_STORAGE_SCHEMA = "experiment1_scientific_numpy_jsonl.v1"
# Recorded decision (operator) the epoch-level LMM is an
# exploratory/additional analysis. It stays in the saved output and in the report,
# but it owns no confirmatory decision and emits no `rejected` flags. The frozen
# v0.10 policy text in scientific_policy.py is unchanged by this labelling.
EXPLORATORY_TIER = "exploratory_additional"
LMM_SENSITIVITY_FAMILY_ROLE = "exploratory_additional_no_decisions"
ORDINARY_ANALYSIS_SCHEMA = "experiment1_run_level_analysis_manifest.v2"
ORDINARY_ANALYSIS_FILENAME = "analysis_manifest.json"
DEFAULT_ANALYSIS_CONFIG_ID = "experiment1_run_level_scientific_analysis_v2"
MAP_ARRAY_KEYS = (
    "f_value",
    "p_value_uncorrected",
    "greenhouse_geisser_epsilon",
    "p_value_greenhouse_geisser",
    "null_max_cluster_mass",
)


def _emit(
    progress: ProgressCallback | None, stage: str, **details: object
) -> None:
    if progress:
        progress(
            {
                "schema_version": "analysis_progress.v1",
                "stage": stage,
                **details,
            }
        )


def _strict_holm(
    tests: dict[str, dict],
    *,
    family_id: str,
    p_key: str = "p_value",
) -> dict:
    statuses = {
        test_id: result.get("status", "not_evaluable")
        for test_id, result in tests.items()
    }
    if not tests:
        return holm_adjust({}, family_id=family_id)
    if any(status != "complete" for status in statuses.values()):
        return {
            "schema_version": "experiment1_holm_family.v1",
            "family_id": family_id,
            "status": "not_evaluable_incomplete_frozen_family",
            "required_test_ids": sorted(tests),
            "test_statuses": statuses,
            "eligible_tests_removed_after_results": False,
        }
    return holm_adjust(
        {
            test_id: float(result[p_key])
            for test_id, result in tests.items()
        },
        family_id=family_id,
    )


def _unit_basis_label(basis: str) -> str:
    return "reversal_pair_means" if basis == BASIS_REVERSAL_PAIR_MEANS else "24_run"


def _non_evaluable_result(schema_version: str, exc: Exception) -> dict:
    return {
        "schema_version": schema_version,
        "status": "not_evaluable",
        "evaluable": False,
        "reason_code": getattr(exc, "code", type(exc).__name__),
        "message": str(exc),
    }


def _pathway_primary(
    differences: np.ndarray,
    basis_by_recording: dict,
    path_controls: dict,
    run_ids: list[str],
    pair_ids: list[str],
    run_count: int,
    n_pairs: int,
) -> dict:
    """Each recording's own one-sided Run-level t on its own basis (24 Runs or 12 pair means)."""

    path_primary = {}
    for stream_index, stream in enumerate(STREAMS):
        try:
            if basis_by_recording[stream] == BASIS_REVERSAL_PAIR_MEANS:
                pair_values = reversal_pair_means(
                    differences[:, stream_index]
                )
                path_primary[stream] = run_level_one_sample_t(
                    pair_values, pair_ids, required_n=n_pairs
                )
            else:
                path_primary[stream] = run_level_one_sample_t(
                    differences[:, stream_index], run_ids, required_n=run_count
                )
        except Exception as exc:
            path_primary[stream] = _non_evaluable_result(
                "experiment1_run_level_pathway_primary.v1", exc
            )
        path_primary[stream]["analysis_basis"] = basis_by_recording[stream]
        path_primary[stream]["control_conditions_hz"] = path_controls[stream]
    return path_primary


def _wilcoxon_by_recording(
    differences: np.ndarray, basis_by_recording: dict, run_count: int, n_pairs: int
) -> dict:
    """The rank check on each recording, on the same basis as that recording's main test."""

    path_wilcoxon = {}
    for stream_index, stream in enumerate(STREAMS):
        try:
            # Lane C: same basis as this recording's primary test.
            if basis_by_recording[stream] == BASIS_REVERSAL_PAIR_MEANS:
                path_wilcoxon[stream] = wilcoxon_hodges_lehmann(
                    reversal_pair_means(differences[:, stream_index]),
                    required_n=n_pairs,
                )
            else:
                path_wilcoxon[stream] = wilcoxon_hodges_lehmann(
                    differences[:, stream_index], required_n=run_count
                )
        except Exception as exc:
            path_wilcoxon[stream] = _non_evaluable_result(
                "experiment1_wilcoxon_hodges_lehmann.v2", exc
            )
        path_wilcoxon[stream]["scientific_role"] = (
            "run_level_robustness_only_no_primary_decision"
        )
        path_wilcoxon[stream]["analysis_basis"] = basis_by_recording[stream]
        path_wilcoxon[stream]["independent_unit"] = (
            "reversal_pair_mean"
            if basis_by_recording[stream] == BASIS_REVERSAL_PAIR_MEANS
            else "Run"
        )
    return path_wilcoxon


def _leave_one_out(
    component_id: str,
    differences: np.ndarray,
    basis_by_recording: dict,
    path_primary: dict,
    run_ids: list[str],
    pair_ids: list[str],
    run_count: int,
    n_pairs: int,
) -> dict:
    """Leave-one-unit-out influence of the main test on each recording."""

    # (lane D) on a pair basis the unit omitted is the reversal
    # pair (12 entries, 11 pair means retained); on the 24-Run basis the
    # unit is the Run (24 entries, 23 retained). Counts follow the saved
    # basis of each recording.
    omissions_by_recording = {}
    expected_by_recording = {}
    too_small_by_recording = {}
    if len(run_ids) == run_count and len(set(run_ids)) == run_count:
        for stream_index, stream in enumerate(STREAMS):
            on_pairs = basis_by_recording[stream] == BASIS_REVERSAL_PAIR_MEANS
            units = n_pairs if on_pairs else run_count
            too_small = insufficient_units("leave_one_out", units)
            if too_small is not None:
                too_small_by_recording[stream] = too_small
                continue
            expected_by_recording[stream] = units
            full = path_primary[stream]
            rows = []
            if on_pairs:
                pair_values = reversal_pair_means(differences[:, stream_index])
                unit_ids = pair_ids
            else:
                pair_values = np.asarray(differences[:, stream_index], dtype=float)
                unit_ids = run_ids
            for omitted_index, omitted_id in enumerate(unit_ids):
                try:
                    omitted = run_level_one_sample_t(
                        np.delete(pair_values, omitted_index),
                        unit_ids[:omitted_index] + unit_ids[omitted_index + 1 :],
                        required_n=len(unit_ids) - 1,
                    )
                    omitted["independent_unit"] = (
                        "reversal_pair_mean" if on_pairs else "Run"
                    )
                    if full.get("evaluable"):
                        omitted["change_from_full_mean_difference_db"] = float(
                            omitted["mean_difference_db"]
                            - full["mean_difference_db"]
                        )
                except Exception as exc:
                    omitted = _non_evaluable_result(
                        "experiment1_run_level_pathway_primary.v1", exc
                    )
                omitted["omitted_unit_id"] = omitted_id
                omitted["analysis_basis"] = basis_by_recording[stream]
                rows.append(omitted)
            omissions_by_recording[stream] = rows
    omission_counts = {
        stream: len(omissions_by_recording.get(stream, [])) for stream in STREAMS
    }
    return {
        "schema_version": LEAVE_ONE_OUT_SCHEMA_VERSION,
        "policy_id": INFLUENCE_POLICY_ID,
        "component_id": component_id,
        "status": (
            "complete"
            if expected_by_recording
            and not too_small_by_recording
            and omission_counts == expected_by_recording
            else "not_evaluable"
        ),
        **(
            {
                "reason_code": "insufficient_run_count",
                "minimum_n": MINIMUM_UNITS["leave_one_out"],
                "not_evaluable_by_recording": too_small_by_recording,
            }
            if too_small_by_recording else {}
        ),
        "full_24_run_primary": path_primary,
        "omission_count_by_recording": omission_counts,
        "expected_omission_count_by_recording": expected_by_recording,
        "omission_unit_by_recording": {
            stream: (
                "reversal_pair_mean"
                if basis_by_recording[stream] == BASIS_REVERSAL_PAIR_MEANS
                else "Run"
            )
            for stream in STREAMS
        },
        "run_exclusion_performed": False,
        "primary_result_replacement_allowed": False,
        "omissions_by_recording": omissions_by_recording,
    }


def _anova_and_friedman(
    cells: np.ndarray, basis_by_recording: dict, run_count: int
) -> tuple[dict, dict]:
    """The one-way refresh-rate ANOVA and the Friedman test on each recording, on the basis
    of that recording's main test (24 Runs x 4 rates, or 12 pair means x 4 rates)."""

    # per recording, refresh-rate factor only, every component.
    anova = {}
    friedman_result = {}
    for stream_index, stream in enumerate(STREAMS):
        # clarification: same basis as this component's main test on
        # this recording (its own run-order check, saved in basis_by_recording).
        stream_cells = cells[:, stream_index, :]
        if basis_by_recording[stream] == BASIS_REVERSAL_PAIR_MEANS:
            stream_cells = np.column_stack(
                [reversal_pair_means(stream_cells[:, c]) for c in range(4)]
            )
        try:
            anova[stream] = repeated_measures_anova_refresh(
                stream_cells,
                analysis_basis=_unit_basis_label(basis_by_recording[stream]),
                run_count=run_count,
            )
        except Exception as exc:
            anova[stream] = _non_evaluable_result(
                "experiment1_rm_anova_refresh_result.v1", exc
            )
        try:
            friedman_result[stream] = friedman_four_condition(
                stream_cells,
                analysis_basis=_unit_basis_label(basis_by_recording[stream]),
                run_count=run_count,
            )
        except Exception as exc:
            friedman_result[stream] = _non_evaluable_result(
                "experiment1_friedman_result.v1", exc
            )
    return anova, friedman_result


REGION_ROBUSTNESS_KINDS = ("wilcoxon", "influence", "anova", "friedman")
REGION_ROBUSTNESS_FILES = {
    "wilcoxon": "wilcoxon_hl_robustness.v2.json",
    "influence": "leave_one_run_out_primary.v2.json",
    "anova": "rm_anova_refresh.v1.json",
    "friedman": "friedman.v1.json",
}


def _region_robustness_not_evaluable(component_id: str, reason: str) -> dict:
    per_recording = {
        stream: {"status": "not_evaluable", "evaluable": False, "reason_code": reason}
        for stream in STREAMS
    }
    return {
        "wilcoxon": deepcopy(per_recording),
        "influence": {
            "schema_version": LEAVE_ONE_OUT_SCHEMA_VERSION,
            "policy_id": INFLUENCE_POLICY_ID,
            "component_id": component_id,
            "status": "not_evaluable",
            "reason_code": reason,
            "run_exclusion_performed": False,
            "primary_result_replacement_allowed": False,
        },
        "anova": deepcopy(per_recording),
        "friedman": deepcopy(per_recording),
        "analysis_basis_by_recording": None,
    }


def _region_robustness(
    region_id: str,
    deciding_cells: dict | None,
    registry: dict,
    path_by_id: dict,
    run_ids: list[str],
    run_count: int,
    n_pairs: int,
) -> dict:
    """``{kind: {component_id: result}}`` of one non-whole-head region (D-149).

    The same calculations as the whole head, on the region's own Run cells: the within-recording
    contrast with the same collision-safe controls, that region's own run-order check (the one
    its main test uses, so the unit is the main test's unit), then the rank check,
    leave-one-unit-out influence, ANOVA and Friedman.
    """

    out: dict[str, dict] = {kind: {} for kind in REGION_ROBUSTNESS_KINDS}
    out["analysis_basis_by_recording"] = {}
    pair_ids = [
        f"{run_ids[2 * pair_index]}+{run_ids[2 * pair_index + 1]}"
        for pair_index in range(n_pairs)
    ]
    for component in registry["components"]:
        component_id = component["component_id"]
        path_controls = {
            stream: list(path_by_id[component_id]["by_recording"][stream]["control_conditions_hz"])
            for stream in STREAMS
        }
        cells = None if deciding_cells is None else (deciding_cells.get(region_id) or {}).get(component_id)
        result = None
        if cells is None:
            result = _region_robustness_not_evaluable(
                component_id, "not_evaluable_saved_form_cells_unavailable"
            )
        else:
            cells = np.asarray(cells, dtype=float)
            differences = np.column_stack(
                [
                    within_recording_contrast(
                        cells, component_id, stream, controls=path_controls[stream]
                    )
                    for stream in STREAMS
                ]
            )
            if not np.isfinite(differences).all():
                result = _region_robustness_not_evaluable(
                    component_id, "not_evaluable_nonfinite_run_cells"
                )
        if result is None:
            basis = component_dependence_outcome(
                component_id,
                {stream: differences[:, index] for index, stream in enumerate(STREAMS)},
            )["analysis_basis_by_recording"]
            primary = _pathway_primary(
                differences, basis, path_controls, run_ids, pair_ids, run_count, n_pairs
            )
            anova, friedman_result = _anova_and_friedman(cells, basis, run_count)
            result = {
                "wilcoxon": _wilcoxon_by_recording(differences, basis, run_count, n_pairs),
                "influence": _leave_one_out(
                    component_id, differences, basis, primary, run_ids, pair_ids,
                    run_count, n_pairs,
                ),
                "anova": anova,
                "friedman": friedman_result,
                "analysis_basis_by_recording": basis,
            }
        for kind in REGION_ROBUSTNESS_KINDS:
            out[kind][component_id] = {**result[kind], "region_id": region_id}
        out["analysis_basis_by_recording"][component_id] = result["analysis_basis_by_recording"]
    return out


def _compute_component_statistics(inputs: dict) -> dict:
    registry = inputs["component_registry"]
    run_ids = [
        str(row.get("run_id") or "") for row in inputs["ordered_authority"]
    ]
    # The planned Run count this analysis is for (recorded by prepare_scientific_inputs
    # from the dataset manifest; default the study count, 24). Never inferred from a
    # vector's length.
    run_count = run_count_of(inputs)
    n_pairs = pair_count(run_count)
    primary_component_results = {}
    lmm_sensitivity = {}
    lmm_sensitivity_contrasts = {}
    anovas = {}
    wilcoxon_robustness = {}
    friedman = {}
    influence = {}

    eligible_by_harmonic: dict[int, list[str]] = {1: [], 2: [], 3: []}
    components_by_harmonic: dict[int, list[str]] = {1: [], 2: [], 3: []}
    run_order_dependence: dict[str, dict] = {}
    run_order_panels: dict[str, dict] = {}
    path_registry = inputs.get("path_screened_control_registry") or (
        build_path_screened_control_registry()
    )
    path_by_id = {row["component_id"]: row for row in path_registry["components"]}
    for component in registry["components"]:
        component_id = component["component_id"]
        harmonic = int(component["harmonic"])
        components_by_harmonic[harmonic].append(component_id)
        path_controls = {
            stream: list(
                path_by_id[component_id]["by_recording"][stream]["control_conditions_hz"]
            )
            for stream in STREAMS
        }
        # every one of the 24 tests has at least one collision-safe
        # control on its own recording (pinned by a unit test), so there is
        # no "not uniquely testable" path here.
        eligible_by_harmonic[harmonic].append(component_id)

        differences = inputs["run_differences_db"][component_id]

        # run-order dependence check (trend + detrended lag-1) with the
        # preregistered 12-pair fallback, computed from the same 24 Run-level
        # contrasts the test uses. supersedes: each
        # recording's OWN check sets that recording's basis.
        dependence_outcome = component_dependence_outcome(
            component_id,
            {
                stream: differences[:, stream_index]
                for stream_index, stream in enumerate(STREAMS)
            },
        )
        run_order_dependence[component_id] = dependence_outcome
        run_order_panels[component_id] = run_order_panel_data(
            component_id, dependence_outcome
        )
        # supersedes: each recording's own check sets its basis.
        basis_by_recording = dependence_outcome["analysis_basis_by_recording"]
        pair_ids = [
            f"{run_ids[2 * pair_index]}+{run_ids[2 * pair_index + 1]}"
            for pair_index in range(n_pairs)
        ]

        path_primary = _pathway_primary(
            differences, basis_by_recording, path_controls, run_ids, pair_ids, run_count, n_pairs
        )
        primary_component_results[component_id] = {
            "schema_version": PRIMARY_COMPONENT_SCHEMA,
            "component_id": component_id,
            "harmonic": harmonic,
            "active_condition_hz": int(component["active_condition_hz"]),
            # controls screened on each recording separately.
            "control_conditions_hz_by_recording": path_controls,
            # The decisions are in multiplicity.confirmatory_families; this
            # file holds each recording's own descriptive Run-level effect.
            # the unit is per recording; the legacy scalar is the SD
            # card's own basis and is no longer read for any decision.
            "independent_unit_by_recording": {
                stream: (
                    "reversal_pair_mean"
                    if basis_by_recording[stream] == "reversal_pair_means"
                    else "Run"
                )
                for stream in STREAMS
            },
            "independent_unit": (
                "reversal_pair_mean"
                if basis_by_recording["sd"] == "reversal_pair_means"
                else "Run"
            ),
            "required_run_count": (
                n_pairs if basis_by_recording["sd"] == "reversal_pair_means" else run_count
            ),
            # the basis printed beside every affected component's
            # result (PM4 §4: "Basis printed beside every affected
            # component's result").
            "analysis_basis": dependence_outcome["analysis_basis"],
            "analysis_basis_by_recording": basis_by_recording,
            "pathways": path_primary,
        }

        # the exploratory mixed model is fitted on each
        # recording separately; a fit that does not converge is reported as
        # such and its contrasts are not evaluable.
        recording_models = {}
        path_contrasts = {}
        for stream in STREAMS:
            try:
                if inputs.get("force_lmm_sensitivity_not_evaluable"):
                    raise AnalysisError(
                        "synthetic_lmm_sensitivity_not_evaluable",
                        "Synthetic review scenario intentionally makes LMM sensitivity non-evaluable",
                    )
                model = fit_recording_condition_lmm(
                    inputs["observations"][component_id], stream
                )
            except Exception as exc:
                model = _non_evaluable_result(
                    "experiment1_recording_condition_mixedlm.v1", exc
                )
            model["component_id"] = component_id
            model["recording"] = stream
            model["scientific_role"] = "epoch_level_time_adjusted_sensitivity_only"
            model["analysis_tier"] = EXPLORATORY_TIER
            model["owns_primary_decision"] = False
            recording_models[stream] = model
            path_contrasts[stream] = design_contrast(
                model,
                active_condition_hz=component["active_condition_hz"],
                control_conditions_hz=path_controls[stream],
                stream=stream,
                contrast_id=f"{component_id}.{stream}.active_minus_control",
            )
            path_contrasts[stream]["scientific_role"] = "lmm_sensitivity_only"
            path_contrasts[stream]["analysis_tier"] = EXPLORATORY_TIER
            path_contrasts[stream]["owns_primary_decision"] = False
        lmm_sensitivity[component_id] = recording_models
        lmm_sensitivity_contrasts[component_id] = path_contrasts

        wilcoxon_robustness[component_id] = _wilcoxon_by_recording(
            differences, basis_by_recording, run_count, n_pairs
        )
        influence[component_id] = _leave_one_out(
            component_id, differences, basis_by_recording, path_primary,
            run_ids, pair_ids, run_count, n_pairs,
        )

        # per recording, refresh-rate factor only, every component.
        anovas[component_id], friedman[component_id] = _anova_and_friedman(
            inputs["run_component_cells_db"][component_id], basis_by_recording, run_count
        )

    # D-149 (ruling 3; v1.0 L905 "the robustness checks run the same way as the main tests"):
    # the rank check, leave-one-out influence, ANOVA and Friedman on every other region, each on
    # that region's own contrast and run-order basis, from the deciding (raw) form's cells.
    deciding_form = next(form for form in DATA_FORMS if form["form_id"] == DECIDING_FORM)
    deciding_cells = form_cells_by_region(inputs, deciding_form)
    region_robustness = {
        region_id: _region_robustness(
            region_id, deciding_cells, registry, path_by_id, run_ids, run_count, n_pairs
        )
        for region_id in REGION_IDS
        if region_id != REGION_WHOLE_HEAD
    }

    # every robustness check is Holm-adjusted inside the same six
    # families as the D-78 tests (each family is one recording). D-178: the two exploratory
    # third-harmonic families keep their robustness checks, which never issue decisions.
    def _by_d78_family(kind: str, per_test) -> dict:
        families = {}
        for family in D78_FAMILIES:
            stream = family["recording"]
            holm = _strict_holm(
                {
                    component_id: per_test(component_id, stream)
                    for component_id in family["member_component_ids"]
                },
                family_id=f"experiment1.{kind}.{family['family_id']}.v4",
            )
            holm.pop("rejected", None)
            holm["recording"] = stream
            families[family["family_id"]] = holm
        return families

    # D-149 (ruling 3): the rank check, ANOVA and Friedman are Holm-adjusted over the EIGHT tests
    # of each family (four rates x two regions), keyed by test id; each test on its own region's
    # basis. The mixed model above stays whole-head with its Holm sets of four.
    def _by_d78_family_of_eight(kind: str, per_test) -> dict:
        families = {}
        for family in D78_FAMILIES:
            stream = family["recording"]
            holm = _strict_holm(
                {
                    key: per_test(*split_test_id(key), stream)
                    for key in family["member_test_ids"]
                },
                family_id=f"experiment1.{kind}.{family['family_id']}.v5",
            )
            holm.pop("rejected", None)
            holm["recording"] = stream
            holm["member_test_ids"] = list(family["member_test_ids"])
            holm["regions"] = list(family["regions"])
            families[family["family_id"]] = holm
        return families

    def _robustness_of(kind: str, component_id: str, region_id: str, stream: str) -> dict:
        if region_id == REGION_WHOLE_HEAD:
            source = {"wilcoxon": wilcoxon_robustness, "anova": anovas, "friedman": friedman}[kind]
        else:
            source = region_robustness[region_id][kind]
        return (source.get(component_id) or {}).get(stream) or {"status": "not_evaluable"}

    lmm_sensitivity_by_d78_family = _by_d78_family(
        "lmm_sensitivity",
        lambda component_id, stream: lmm_sensitivity_contrasts[component_id][stream],
    )
    for family in lmm_sensitivity_by_d78_family.values():
        family["scientific_role"] = LMM_SENSITIVITY_FAMILY_ROLE
        family["analysis_tier"] = EXPLORATORY_TIER
        family["confirmatory"] = False
        family["decisions_issued"] = False

    def _anova_p(component_id: str, region_id: str, stream: str) -> dict:
        result = _robustness_of("anova", component_id, region_id, stream)
        if result.get("status") != "complete":
            return {"status": result.get("status", "not_evaluable")}
        return {
            "status": "complete",
            "p_value": result["effects"]["condition"]["p_value_greenhouse_geisser"],
        }

    anova_families = _by_d78_family_of_eight("anova_refresh", _anova_p)
    friedman_families = _by_d78_family_of_eight(
        "friedman", lambda component_id, region_id, stream: _robustness_of(
            "friedman", component_id, region_id, stream
        )
    )
    for families in (anova_families, friedman_families):
        for family in families.values():
            family["scientific_role"] = "robustness_only_no_decisions"
    # the six D-78 families (four confirmatory, two exploratory since D-178) on every data form
    # (raw decides; the filtered forms are supporting), the supporting difference
    # of differences beside H2a, and the slice-dependence table.
    psd_by_pipeline = inputs.get("run_psd_linear_by_pipeline_uv2_per_hz") or {}
    confirmatory_by_form = {}
    difference_of_differences = {}
    for form in DATA_FORMS:
        form_id = form["form_id"]
        cells_by_region = form_cells_by_region(inputs, form)
        if cells_by_region is None:
            confirmatory_by_form[form_id] = {
                "form_id": form_id, "role": form["role"],
                "status": "not_evaluable_saved_form_cells_unavailable",
            }
            difference_of_differences[form_id] = {
                "form_id": form_id, "status": "not_evaluable_saved_form_cells_unavailable",
            }
            continue
        confirmatory_by_form[form_id] = compute_confirmatory_families(
            cells_by_region, run_ids, form_id=form_id
        )
        # The supporting difference of differences stays on the whole head (D-149 ruling 3).
        cells = cells_by_region[REGION_WHOLE_HEAD]
        psd = psd_by_pipeline.get(form["pipeline"])
        if psd is None and form_id == DECIDING_FORM:
            psd = inputs.get("run_psd_linear_uv2_per_hz")
        if psd is None:
            difference_of_differences[form_id] = {
                "form_id": form_id, "status": "not_evaluable_saved_card_spectra_unavailable",
            }
        else:
            difference_of_differences[form_id] = compute_difference_of_differences(
                cells, np.asarray(psd)[:, 0], inputs["frequency_hz"], run_ids,
                form_id=form_id,
            )
    slice_dependence = slice_dependence_summary(
        inputs.get("observations") or {}, form_id=DECIDING_FORM
    )
    wilcoxon_by_family = _by_d78_family_of_eight(
        "wilcoxon_robustness",
        lambda component_id, region_id, stream: _robustness_of(
            "wilcoxon", component_id, region_id, stream
        ),
    )
    for family in wilcoxon_by_family.values():
        family["scientific_role"] = "robustness_only_no_decisions"
    # Lane C 4b: tests where the rank check's Holm verdict differs from the primary.
    rank_check_disagreement = rank_check_disagreements(
        confirmatory_by_form.get(DECIDING_FORM) or {}, wilcoxon_by_family
    )

    return {
        "confirmatory_by_form": confirmatory_by_form,
        "difference_of_differences": difference_of_differences,
        "slice_dependence": slice_dependence,
        "wilcoxon_robustness_by_d78_family": wilcoxon_by_family,
        "rank_check_disagreement_with_primary": rank_check_disagreement,
        "primary_component_results": primary_component_results,
        "run_order_dependence": run_order_dependence,
        "run_order_panels": run_order_panels,
        "lmm_sensitivity": lmm_sensitivity,
        "lmm_sensitivity_contrasts": lmm_sensitivity_contrasts,
        "lmm_sensitivity_by_d78_family": lmm_sensitivity_by_d78_family,
        "anovas": anovas,
        "anova_families": anova_families,
        "wilcoxon_robustness": wilcoxon_robustness,
        "friedman": friedman,
        "friedman_families": friedman_families,
        "influence": influence,
        "region_robustness": region_robustness,
        "eligible_by_harmonic": eligible_by_harmonic,
    }


def _map_inputs(inputs: dict) -> dict[str, tuple[np.ndarray, np.ndarray]]:
    frequencies = inputs["frequency_hz"]
    common = (frequencies >= 1.0) & (frequencies <= 62.5)
    sd = frequencies >= 1.0
    values = inputs["run_psd_db"]
    return {
        "wireless_condition": (
            values[:, 1, :, :, :][..., common],
            frequencies[common],
        ),
        "sd_condition": (
            values[:, 0, :, :, :][..., sd],
            frequencies[sd],
        ),
        "stream_condition_difference": (
            values[:, 1, :, :, :][..., common]
            - values[:, 0, :, :, :][..., common],
            frequencies[common],
        ),
    }


def _write_map_artifacts(
    staging: Path,
    inputs: dict,
    schedule: np.ndarray,
    progress: ProgressCallback | None,
) -> dict:
    summaries = {}
    for map_id, (values, frequencies) in _map_inputs(inputs).items():
        _emit(progress, "scientific_map_started", map_id=map_id)
        cluster = cluster_permutation_map(
            values, frequencies, schedule, map_id=map_id, batch_size=8,
            run_count=run_count_of(inputs),
        )
        if cluster.get("status") == "not_evaluable":
            # Too few Runs for the map (MINIMUM_UNITS): the explicit record is saved.
            write_json(staging / "maps" / map_id / "cluster_result.v1.json", cluster)
            summaries[map_id] = {"status": "not_evaluable", "reason_code": cluster["reason_code"]}
            _emit(progress, "scientific_map_complete", map_id=map_id)
            continue
        fdr = benjamini_hochberg(
            cluster["p_value_greenhouse_geisser"], q=0.05
        )
        map_root = staging / "maps" / map_id
        arrays = {
            key: np.asarray(cluster[key])
            for key in MAP_ARRAY_KEYS
        }
        arrays.update(
            {
                "fdr_adjusted_p_values": np.asarray(
                    fdr["adjusted_p_values"], dtype="<f8"
                ),
                "fdr_rejected": np.asarray(fdr["rejected"], dtype="u1"),
            }
        )
        metadata = {}
        for key, value in arrays.items():
            item = write_array(
                map_root / "arrays" / f"{key}.npy",
                np.ascontiguousarray(value),
            )
            item["path"] = Path(item["path"]).relative_to(staging).as_posix()
            metadata[key] = item
        cluster_summary = {
            key: value
            for key, value in cluster.items()
            if key not in MAP_ARRAY_KEYS
        }
        cluster_summary["array_metadata"] = {
            key: metadata[key] for key in MAP_ARRAY_KEYS
        }
        pointwise_summary = {
            key: value
            for key, value in fdr.items()
            if key not in {"adjusted_p_values", "rejected"}
        }
        pointwise_summary.update(
            {
                "map_id": map_id,
                "input_statistic": (
                    "same_four_level_repeated_measures_f_as_cluster_map"
                ),
                "greenhouse_geisser_p_array": metadata[
                    "p_value_greenhouse_geisser"
                ],
                "array_metadata": {
                    "adjusted_p_values": metadata[
                        "fdr_adjusted_p_values"
                    ],
                    "rejected": metadata["fdr_rejected"],
                },
            }
        )
        cluster_membership = np.zeros(arrays["f_value"].shape, dtype="<i4")
        significant_cluster_membership = np.zeros(arrays["f_value"].shape, dtype="<i4")
        for row in cluster_summary["clusters"]:
            cluster_label = int(row["cluster_index"]) + 1
            flat = np.asarray(row.get("node_indices") or [], dtype=int)
            cluster_membership.reshape(-1)[flat] = cluster_label
            if row.get("familywise_significant"):
                significant_cluster_membership.reshape(-1)[flat] = cluster_label
        for key, value in (
            ("cluster_membership_id", cluster_membership),
            ("significant_cluster_membership_id", significant_cluster_membership),
        ):
            item = write_array(
                map_root / "arrays" / f"{key}.npy", np.ascontiguousarray(value)
            )
            item["path"] = Path(item["path"]).relative_to(staging).as_posix()
            metadata[key] = item
        figure_data = {
            "schema_version": "experiment1_cluster_fdr_figure_data.v1",
            "scientific_role": "reporting_support_extension_representation_of_saved_supporting_results",
            "inference_performed": False,
            "permutation_rerun_for_figure": False,
            "fdr_recomputed_for_figure": False,
            "map_id": map_id,
            "display_statistic": "observed_repeated_measures_f",
            "frequency_hz": cluster_summary["frequency_hz"],
            "sensor_labels": cluster_summary["electrodes"],
            "sensor_coordinates": topomap_sensor_coordinates().tolist(),
            "sensor_coordinate_role": "frozen_standard_1020_two_dimensional_display_geometry",
            "cluster_fwe_alpha": cluster_summary["familywise_alpha"],
            "clusters": [
                {
                    key: row.get(key)
                    for key in (
                        "cluster_index", "cluster_p_value", "familywise_significant",
                        "frequency_range_hz", "electrodes",
                    )
                }
                for row in cluster_summary["clusters"]
            ],
            "pointwise_fdr": {
                "q": pointwise_summary.get("q"),
                "critical_p_value": pointwise_summary.get("critical_p_value"),
                "rejection_count": pointwise_summary.get("rejection_count"),
            },
            "array_metadata": {
                key: metadata[key]
                for key in (
                    "f_value", "cluster_membership_id",
                    "significant_cluster_membership_id", "fdr_rejected",
                )
            },
            "display_provenance": {
                "cluster_result": f"outputs/maps/{map_id}/cluster_result.v1.json",
                "pointwise_fdr_result": f"outputs/maps/{map_id}/pointwise_fdr_result.v1.json",
                "graphical_interpolation": "none",
            },
        }
        write_json(map_root / "cluster_result.v1.json", cluster_summary)
        write_json(map_root / "pointwise_fdr_result.v1.json", pointwise_summary)
        write_json(map_root / "cluster_fdr_figure_data.v1.json", figure_data)
        summaries[map_id] = {
            "cluster_count": len(cluster_summary["clusters"]),
            "significant_cluster_count": sum(
                row["familywise_significant"]
                for row in cluster_summary["clusters"]
            ),
            "fdr_rejection_count": pointwise_summary["rejection_count"],
            "frequency_bin_count": len(frequencies),
        }
        _emit(progress, "scientific_map_complete", map_id=map_id)
    return summaries


def _allocate_analysis_id(root: Path) -> str:
    from datetime import datetime, timezone

    today = datetime.now(timezone.utc).strftime("%Y%m%d")
    allocation = root / ".analysis_allocation.json"
    with registry_write_lock(allocation):
        value = {"date": today, "last": 0}
        if allocation.exists():
            try:
                observed = json.loads(allocation.read_text(encoding="utf-8"))
                if observed.get("date") == today:
                    value["last"] = int(observed.get("last") or 0)
            except (OSError, ValueError, json.JSONDecodeError):
                pass
        while True:
            value["last"] += 1
            analysis_id = f"analysis_{today}_{value['last']:03d}"
            if not (root / analysis_id).exists():
                atomic_write_json(allocation, value)
                return analysis_id


def _ordinary_output_files(root: Path) -> list[dict]:
    return [
        {
            "role": path.stem,
            "relative_path": path.relative_to(root).as_posix(),
        }
        for path in sorted(root.rglob("*"))
        if path.is_file() and path.name != ORDINARY_ANALYSIS_FILENAME
    ]


def _write_publication_figure_data(root: Path, staging: Path, inputs: dict) -> dict:
    """Persist analysis-owned visualization values for render-only reports."""

    bundle = build_publication_visualizations(inputs)

    def save(name: str, values: np.ndarray) -> dict:
        item = write_array(root / name, np.ascontiguousarray(values))
        item["path"] = Path(item["path"]).relative_to(staging).as_posix()
        item.pop("byte_sha256", None)
        return item

    descriptors: dict[str, dict] = {}
    welch = bundle["welch_psd_overlay"]
    descriptors["welch_psd_overlay"] = {
        "schema_version": "experiment1_welch_psd_overlay.v1",
        **{key: value for key, value in welch.items() if not isinstance(value, np.ndarray)},
        "array_metadata": {
            "frequency_hz": save("welch_psd_overlay_frequency_hz.f64.npy", welch["frequency_hz"]),
            "power_db": save("welch_psd_overlay_power_db.f64.npy", welch["power_db"]),
        },
    }
    topo = bundle["spatial_topographies"]
    descriptors["spatial_topographies"] = {
        "schema_version": "experiment1_spatial_topographies.v1",
        **{key: value for key, value in topo.items() if not isinstance(value, np.ndarray)},
        "array_metadata": {
            key: save(f"spatial_topographies_{key}.npy", topo[key])
            for key in ("grid", "extent", "mask", "grid_coordinates", "sensor_coordinates", "channel_values_db", "effect_channel_values_db", "effect_grid")
        },
    }
    distribution = bundle["run_distributions"]
    descriptors["run_distributions"] = {
        "schema_version": "experiment1_run_distributions.v1",
        "n_runs": distribution["n_runs"],
        "units": distribution["units"],
        "series": [
            {key: value for key, value in row.items() if key not in {"values_db", "jitter"}}
            for row in distribution["series"]
        ],
        "medians_db": distribution["medians_db"],
        "array_metadata": {
            "values_db": save("run_distributions_values_db.f64.npy", np.stack([row["values_db"] for row in distribution["series"]])),
            "deterministic_jitter": save("run_distributions_jitter.f64.npy", distribution["series"][0]["jitter"]),
        },
    }
    heatmaps = bundle["run_condition_frequency_heatmaps"]
    descriptors["run_condition_frequency_heatmaps"] = {
        "schema_version": "experiment1_run_condition_frequency_heatmaps.v1",
        **{key: value for key, value in heatmaps.items() if not isinstance(value, np.ndarray)},
        "array_metadata": {
            "frequency_hz": save("run_condition_frequency_hz.f64.npy", heatmaps["frequency_hz"]),
            "power_db": save("run_condition_frequency_power_db.f64.npy", heatmaps["power_db"]),
        },
    }
    if "cyton_daisy_phase" in bundle:
        phase = bundle["cyton_daisy_phase"]
        descriptors["cyton_daisy_phase"] = {
            "schema_version": "experiment1_cyton_daisy_phase.v1",
            **{key: value for key, value in phase.items() if not isinstance(value, np.ndarray)},
            "array_metadata": {
                key: save(f"cyton_daisy_phase_{key}.npy", phase[key])
                for key in (
                    "relative_phase_radians", "relative_phase_degrees",
                    "magnitude_uv", "display_magnitude_relative", "availability",
                    "run_count",
                )
            },
        }
    if "morlet_power" in bundle:
        morlet = bundle["morlet_power"]
        morlet_arrays = {}
        for stream in ("wireless", "sd"):
            for key, suffix in (
                ("frequency_hz", "frequency_hz"),
                ("time_seconds", "time_seconds"),
                ("averaged_power_db", "averaged_power_db"),
                ("stitched_power_db", "stitched_power_db"),
            ):
                morlet_arrays[f"{stream}_{suffix}"] = save(
                    f"morlet_{stream}_{suffix}.f64.npy", morlet[key][stream]
                )
        descriptors["morlet_power"] = {
            "schema_version": "experiment1_morlet_power.v1",
            **{key: value for key, value in morlet.items() if key not in {"frequency_hz", "time_seconds", "averaged_power_db", "stitched_power_db"}},
            "array_metadata": morlet_arrays,
        }
    for name, descriptor in descriptors.items():
        write_json(root / f"{name}.v1.json", descriptor)
    suite = {
        "schema_version": "experiment1_publication_visualization_suite.v3",
        "policy": bundle["policy"],
        "families": descriptors,
        "scientific_role": "descriptive_visualization_not_inferential_input",
    }
    write_json(root / "publication_visualization_suite.v1.json", suite)
    return suite


#: Dataset keys the analysis manifest copies into ``source_metadata``.
ANALYSIS_SOURCE_METADATA_KEYS = (
    "source_type",
    "scientific_authority",
    "main_slot_effect",
    "real_hardware",
    "production_eligible",
    "technical_validation_eligible",
    "synthetic_fixture",
    "campaign_context",
    "dataset_statement",
    # M1: the Main dataset's bound report-authority slots, read by the report's
    # finality gate; copied as saved, never into result_states.
    "report_authority_slots",
)
#: Copied into ``source_metadata`` but kept out of ``result_states``.
_SOURCE_METADATA_ONLY_KEYS = frozenset({"report_authority_slots"})


def analysis_source_metadata(dataset: dict) -> tuple[dict, dict]:
    """``(source_metadata, result_state_metadata)`` copied from the saved dataset manifest."""

    source_metadata = {
        key: dataset[key] for key in ANALYSIS_SOURCE_METADATA_KEYS if key in dataset
    }
    state_metadata = {
        key: value for key, value in source_metadata.items()
        if key not in _SOURCE_METADATA_ONLY_KEYS
    }
    return source_metadata, state_metadata


def _write_ordinary_analysis(
    *,
    inputs: dict,
    dataset: dict,
    data_root: str | Path,
    analysis_config_id: str,
    progress: ProgressCallback | None,
    repeats_analysis_id: str | None,
    include_publication_visualizations: bool = True,
    permutation_count: int = PERMUTATION_COUNT,
    d100_sensitivity_inputs: dict | None = None,
) -> OrdinaryAnalysisResultRef:
    analysis_root = Path(data_root) / "analyses" / "experiment1"
    analysis_root.mkdir(parents=True, exist_ok=True)
    analysis_id = _allocate_analysis_id(analysis_root)
    destination = analysis_root / analysis_id
    staging = analysis_root / f".tmp-{analysis_id}-{uuid.uuid4().hex[:10]}"
    policy = ordinary_scientific_analysis_policy()
    dependencies = scientific_dependency_snapshot()
    git = git_provenance()
    _emit(progress, "scientific_statistics_started", analysis_id=analysis_id)
    component_results = _compute_component_statistics(inputs)
    schedule = permutation_schedule(count=permutation_count, run_count=run_count_of(inputs))
    try:
        staging.mkdir(parents=False, exist_ok=False)
        schedule_meta = write_array(
            staging / "outputs" / "maps" / "permutation_schedule.u8.npy",
            schedule,
        )
        schedule_meta["path"] = Path(schedule_meta["path"]).relative_to(
            staging
        ).as_posix()
        schedule_meta.pop("byte_sha256", None)
        # The statistical implementations and persisted numerical structures
        # are the same as the historical path; only provenance/storage differs.
        map_summaries = _write_map_artifacts(
            staging / "outputs", inputs, schedule, progress
        )
        figure_root = staging / "figure_data"
        heatmap_metadata = {}
        for key, filename, values in (
            (
                "frequency_hz",
                "epoch_frequency_heatmap_frequency_hz.f64.npy",
                inputs["epoch_frequency_heatmap_frequency_hz"],
            ),
            (
                "power_db",
                "epoch_frequency_heatmap_db.f64.npy",
                inputs["epoch_frequency_heatmap_db"],
            ),
            (
                "availability",
                "epoch_frequency_heatmap_availability.u8.npy",
                inputs["epoch_frequency_heatmap_availability"],
            ),
            (
                "contributing_run_count",
                "epoch_frequency_heatmap_run_count.i16.npy",
                inputs["epoch_frequency_heatmap_run_count"],
            ),
        ):
            item = write_array(figure_root / filename, np.ascontiguousarray(values))
            item["path"] = Path(item["path"]).relative_to(staging).as_posix()
            item.pop("byte_sha256", None)
            heatmap_metadata[key] = item
        heatmap_descriptor = {
            "schema_version": "experiment1_epoch_frequency_heatmap.v1",
            "policy": policy["report_visualizations"]["epoch_frequency_heatmap"],
            "stream_order": list(STREAMS),
            "epoch_position_count": 96,
            "frequency_center_count": 66,
            "units": "dB uV^2/Hz",
            "array_metadata": heatmap_metadata,
        }
        if run_count_of(inputs) != study_run_count():
            # PM pm162 (S6): the minimum applied for a planned count other than 24 (half the
            # planned Runs); absent at 24, so the 24-Run descriptor is unchanged.
            heatmap_descriptor["minimum_contributing_runs_applied"] = (
                heatmap_minimum_contributing_runs(run_count_of(inputs))
            )
        write_json(figure_root / "epoch_frequency_heatmap.v1.json", heatmap_descriptor)
        publication_figures = _write_publication_figure_data(
            figure_root,
            staging,
            {
                **inputs,
                **({} if include_publication_visualizations else {"visualization_runs": None}),
            },
        )
        for component in inputs["component_registry"]["components"]:
            component_id = component["component_id"]
            component_root = staging / "outputs" / "components" / component_id
            write_jsonl(
                component_root / "lmm_observations.v1.jsonl",
                inputs["observations"][component_id],
            )
            write_array(
                component_root / "run_cells_db.f64.npy",
                inputs["run_component_cells_db"][component_id],
            )
            differences = inputs["run_differences_db"][component_id]
            if differences is not None:
                write_array(
                    component_root / "run_differences_db.f64.npy", differences
                )
            write_json(
                component_root / "primary_run_level.v1.json",
                component_results["primary_component_results"][component_id],
            )
            # the run-order dependence check and its Run-order panel
            # (PM4 §4, "Reported for every component with Run-order
            # panels") -- one panel document per component, matching the
            # analysis basis already recorded on this component's own
            # primary_run_level.v1.json.
            write_json(
                component_root / "run_order_dependence.v1.json",
                component_results.get("run_order_dependence", {}).get(
                    component_id,
                    {
                        "schema_version": RUN_ORDER_DEPENDENCE_SCHEMA,
                        "component_id": component_id,
                        "status": "not_available",
                    },
                ),
            )
            write_json(
                component_root / "run_order_dependence_panel.v1.json",
                component_results.get("run_order_panels", {}).get(
                    component_id,
                    {
                        "schema_version": "experiment1_run_order_dependence_panel.v1",
                        "component_id": component_id,
                        "status": "not_available",
                    },
                ),
            )
            if differences is not None:
                write_json(
                    component_root / "run_level_diagnostics.v1.json",
                    build_run_level_descriptive_diagnostics(
                        component_id,
                        differences,
                        component_results["primary_component_results"][component_id],
                        # the descriptive diagnostics always describe
                        # the full 24 chronological Run contrasts -- pass
                        # the true 24 Run identities explicitly rather than
                        # reading them off the primary pathway result, which
                        # may now carry only 12 reversal-pair identities
                        # when that component's primary test moved to the
                        # pair-mean fallback basis.
                        run_ids=[
                            str(row.get("run_id") or "")
                            for row in inputs["ordered_authority"]
                        ],
                        run_count=run_count_of(inputs),
                    ),
                )
            write_json(
                component_root / "lmm_sensitivity.v2.json",
                component_results["lmm_sensitivity"][component_id],
            )
            write_json(
                component_root / "lmm_sensitivity_contrasts.v2.json",
                component_results["lmm_sensitivity_contrasts"][component_id],
            )
            write_json(
                component_root / "wilcoxon_hl_robustness.v2.json",
                component_results["wilcoxon_robustness"][component_id],
            )
            write_json(
                component_root / "leave_one_run_out_primary.v2.json",
                component_results["influence"][component_id],
            )
            write_json(
                component_root / "rm_anova_refresh.v1.json",
                component_results["anovas"][component_id],
            )
            write_json(
                component_root / "friedman.v1.json",
                component_results["friedman"][component_id],
            )
            # D-149: the same robustness files for every other region, beside the whole head.
            for region_id, region in (component_results.get("region_robustness") or {}).items():
                for kind, filename in REGION_ROBUSTNESS_FILES.items():
                    write_json(
                        component_root / "regions" / region_id / filename,
                        region[kind][component_id],
                    )
        confirmatory = {
            "schema_version": "experiment1_d78_confirmatory_results.v1",
            "decision": "D-78",
            "deciding_form": DECIDING_FORM,
            "family_order": [row["family_id"] for row in D78_FAMILIES],
            # D-178: four confirmatory families decide; the two third-harmonic ones are exploratory.
            "confirmatory_family_order": [row["family_id"] for row in CONFIRMATORY_FAMILIES],
            "exploratory_family_order": [row["family_id"] for row in EXPLORATORY_FAMILIES],
            "by_form": component_results["confirmatory_by_form"],
        }
        write_json(
            staging / "outputs" / "multiplicity" / "confirmatory_families.v4.json",
            confirmatory,
        )
        # (only when asked) the same families recomputed with every SD window holding a
        # repaired card row dropped, saved beside the main results. The main results above are
        # untouched; without the option nothing here is written.
        d100_sensitivity = (
            build_d100_sensitivity(confirmatory, d100_sensitivity_inputs)
            if d100_sensitivity_inputs is not None else None
        )
        if d100_sensitivity is not None:
            write_json(staging / D100_ARTIFACT_RELATIVE_PATH, d100_sensitivity)
        write_json(
            staging / "outputs" / "supporting" / "difference_of_differences.v1.json",
            {
                "schema_version": "experiment1_d78_difference_of_differences_results.v1",
                "scientific_role": "supporting_never_confirmatory",
                "by_form": component_results["difference_of_differences"],
            },
        )
        write_json(
            staging / "outputs" / "reporting_support" / "slice_dependence.v1.json",
            component_results["slice_dependence"],
        )
        write_json(
            staging / "outputs" / "inputs" / "path_screened_control_registry.v2.json",
            inputs.get("path_screened_control_registry")
            or build_path_screened_control_registry(),
        )
        multiplicity = {
            "schema_version": "experiment1_run_level_multiplicity_results.v2",
            # the four confirmatory families (raw form decides; D-178).
            "confirmatory_families": {
                family_id: family
                for family_id, family in (
                    component_results["confirmatory_by_form"][DECIDING_FORM].get("families") or {}
                ).items()
                if family.get("analysis_role") != "exploratory"
            },
            # D-178: the two exploratory third-harmonic families, no decisions.
            "exploratory_families": {
                family_id: family
                for family_id, family in (
                    component_results["confirmatory_by_form"][DECIDING_FORM].get("families") or {}
                ).items()
                if family.get("analysis_role") == "exploratory"
            },
            "wilcoxon_robustness_by_d78_family": component_results[
                "wilcoxon_robustness_by_d78_family"
            ],
            "rank_check_disagreement_with_primary": component_results.get(
                "rank_check_disagreement_with_primary"
            )
            or rank_check_disagreements(
                (component_results.get("confirmatory_by_form") or {}).get(DECIDING_FORM) or {},
                component_results.get("wilcoxon_robustness_by_d78_family") or {},
            ),
            "lmm_sensitivity_by_d78_family": component_results[
                "lmm_sensitivity_by_d78_family"
            ],
            "anova_by_d78_family": component_results["anova_families"],
            "friedman_by_d78_family": component_results["friedman_families"],
        }
        write_json(
            staging / "outputs" / "multiplicity" / "planned_families.v2.json",
            multiplicity,
        )
        write_json(
            staging / "outputs" / "inputs" / "component_control_registry.v1.json",
            inputs["component_registry"],
        )
        # F (pm256) integration: the declared display-rate record the registry binds, copied
        # into the analysis inputs so later stages (export, report) read it from this analysis
        # and never from the live repository. Only the record whose digest the registry binds.
        declared_record = load_declared_rates()
        if declared_record.record_digest == (
            (inputs["component_registry"].get("declared_display_rates") or {}).get("record_digest")
        ):
            write_json(
                staging / "outputs" / "inputs" / "declared_display_rates.v1.json",
                dict(declared_record.record),
            )
        write_json(
            staging / "outputs" / "inputs" / "ordered_run_features.v1.json",
            inputs["ordered_authority"],
        )
        write_json(
            staging / "outputs" / "inputs" / "timing_centering.v1.json",
            inputs["timing_evidence"],
        )
        write_array(
            staging / "outputs" / "inputs" / "frequency_hz.f64.npy",
            inputs["frequency_hz"],
        )
        acquisition_qc_summary = build_acquisition_qc_summary(dataset, inputs)
        processing_sensitivity_summary = build_processing_sensitivity_summary(inputs)
        write_json(
            staging / "outputs" / "reporting_support" / "acquisition_qc_summary.v1.json",
            acquisition_qc_summary,
        )
        write_json(
            staging / "outputs" / "reporting_support" / "processing_sensitivity_summary.v1.json",
            processing_sensitivity_summary,
        )
        # (FR-03) the noise floor is computed here, after
        # collection, from the prepared analysis inputs, and saved (identity +
        # digest) so the renderer only reads it.
        noise_floor_sensitivity = build_noise_floor_sensitivity(inputs, dataset)
        write_json(staging / D54_ARTIFACT_RELATIVE_PATH, noise_floor_sensitivity)
        # the upper confidence bound of each test beside its minimum
        # detectable amplitude, copied from the saved results above and saved
        # for the report to read (descriptive; no decision uses it).
        compatible_interference = build_compatible_interference(
            confirmatory,
            noise_floor_sensitivity,
            {"by_form": component_results["difference_of_differences"]},
        )
        write_json(staging / D82C_ARTIFACT_RELATIVE_PATH, compatible_interference)
        scientific_purpose = str(dataset.get("purpose") or "MAIN_EXPERIMENT")
        source_metadata, state_source_metadata = analysis_source_metadata(dataset)
        states = {
            "analysis_execution_status": "complete",
            "scientific_purpose": scientific_purpose,
            "study_phase_requirement": (
                "analysis_unlocked_for_MAIN_EXPERIMENT"
                if scientific_purpose == "MAIN_EXPERIMENT"
                else "synthetic_pipeline_test_no_study_phase_effect"
            ),
            "dataset_scope": "complete_24_run_set",
            "run_count": run_count_of(inputs),
            "pair_count": pair_count(run_count_of(inputs)),
            "run_count_basis": {
                "run_basis": "24_run",
                "run_basis_label_meaning": "one row per planned Run (label is historical, not a count)",
                "pair_basis": "reversal_pair_means",
                "minimum_units_by_procedure": dict(MINIMUM_UNITS),
            },
            "input_feature_schema": ORDINARY_RUN_FEATURE_SCHEMA,
            "report_layer_calculations_allowed": False,
            "result_dependent_fallback_allowed": False,
            "result_state_policy_id": PRIMARY_RESULT_STATE_POLICY_ID,
            "primary_inference": "run_level_parametric",
            "lmm_role": EXPLORATORY_TIER,
            "robustness_scope_policy_id": ROBUSTNESS_SCOPE_POLICY_ID,
            **state_source_metadata,
        }
        manifest = {
            "schema_version": ORDINARY_ANALYSIS_SCHEMA,
            "analysis_id": analysis_id,
            "created_at": now(),
            "purpose": scientific_purpose,
            "study_phase": (
                "analysis_unlocked"
                if scientific_purpose == "MAIN_EXPERIMENT"
                else "not_applicable_pipeline_test"
            ),
            **({"source_metadata": source_metadata} if source_metadata else {}),
            "git_commit": git.get("commit", "not_recorded"),
            "software_version": "experiment1-research-provenance-wave2",
            "dependency_versions": {
                "python": platform.python_version(),
                **dependencies,
            },
            "analysis_configuration": {
                "id": analysis_config_id,
                "version": "2",
            },
            "experiment_dataset": {
                "dataset_id": dataset["dataset_id"],
                "manifest_ref": f"derived/experiment1/datasets/{dataset['dataset_id']}/experiment_dataset_manifest.json",
            },
            "accepted_inputs": dataset["accepted_inputs"],
            "ordered_run_features": inputs["ordered_authority"],
            "processing": {
                "filter_policy": PROCESSING_POLICY_ID,
                "welch_policy": WELCH_POLICY_ID,
                "target_policy": TARGET_POLICY_ID,
                "component_policy": UNION_REGISTRY_SCHEMA,
                "control_screening_policy": PATH_SCREENED_REGISTRY_SCHEMA,
                "statistical_policy": SCIENTIFIC_ANALYSIS_POLICY_ID,
            },
            "result_states": states,
            "component_registry_digest": inputs["component_registry"]["registry_digest"],
            # F (pm256): the declared display rates the whole analysis was built at.
            "declared_display_rates": {
                **inputs["component_registry"]["declared_display_rates"],
                "rates_hz": dict(inputs["component_registry"]["declared_rates_hz"]),
                "clock": inputs["component_registry"]["declared_rates_clock"],
                "control_exclusion_distance_hz": inputs["component_registry"][
                    "control_exclusion_distance_hz"
                ],
            },
            # The sixteenth quality limit (PM ruling L2): the limit each Run was judged against, read
            # from its QC record's row 16 (the signed quality-limits record), never the declared
            # record's limit; a Run without that row keeps its label and no value.
            "display_rate_limit_by_run": {
                str(run.get("run_id")): dict(run.get("display_rate_limit") or {})
                for run in acquisition_qc_summary.get("runs") or [] if isinstance(run, dict)
            },
            "eligible_components_by_harmonic": component_results["eligible_by_harmonic"],
            "multiplicity": multiplicity,
            "run_order_dependence_policy": run_order_dependence_policy(run_count_of(inputs)),
            "d78_confirmatory": {
                "decision": "D-78",
                "artifact": "outputs/multiplicity/confirmatory_families.v4.json",
                "deciding_form": DECIDING_FORM,
                "forms": [row["form_id"] for row in DATA_FORMS],
                "path_screened_control_registry_digest": (
                    inputs.get("path_screened_control_registry")
                    or build_path_screened_control_registry()
                )["registry_digest"],
                "supporting_difference_of_differences": (
                    "outputs/supporting/difference_of_differences.v1.json"
                ),
                "slice_dependence": "outputs/reporting_support/slice_dependence.v1.json",
            },
            "map_summaries": map_summaries,
            "figure_data": {
                "epoch_frequency_heatmap": heatmap_descriptor,
                "publication_visualization_suite": publication_figures,
            },
            "reporting_support_extensions": {
                "schema_version": "experiment1_analysis_reporting_support_inventory.v1",
                "statistical_policy_changed": False,
                "artifacts": [
                    "outputs/reporting_support/acquisition_qc_summary.v1.json",
                    "outputs/reporting_support/processing_sensitivity_summary.v1.json",
                    "outputs/reporting_support/slice_dependence.v1.json",
                    D54_ARTIFACT_RELATIVE_PATH,
                    D82C_ARTIFACT_RELATIVE_PATH,
                    "outputs/maps/*/cluster_fdr_figure_data.v1.json",
                    *([D100_ARTIFACT_RELATIVE_PATH] if d100_sensitivity is not None else []),
                ],
            },
            **(
                {
                    "d100_sd_repaired_row_sensitivity": {
                        "decision": "D-100",
                        "artifact": D100_ARTIFACT_RELATIVE_PATH,
                        "digest": d100_sensitivity["digest"],
                        "scientific_role": d100_sensitivity["scientific_role"],
                        "sd_epoch_floor_applied": False,
                        "main_results_unchanged": True,
                    }
                }
                if d100_sensitivity is not None else {}
            ),
            "d82c_compatible_interference": {
                "decision": "D-82(c)",
                "artifact": D82C_ARTIFACT_RELATIVE_PATH,
                "digest": compatible_interference["digest"],
                "no_decision_uses_this": True,
            },
            "d44_noise_floor": {
                "decision": "D-54",
                "policy_id": noise_floor_sensitivity["policy_id"],
                "status": noise_floor_sensitivity["status"],
                "reason": noise_floor_sensitivity["reason"],
                "artifact": D54_ARTIFACT_RELATIVE_PATH,
                "digest": noise_floor_sensitivity["digest"],
            },
            "permutation_schedule": schedule_meta,
            "repeats_analysis_id": repeats_analysis_id,
            "reporting_compatibility": "experiment1_scientific_report.v7",
            "warnings": [],
            "errors": [],
            "execution_status": "complete",
        }
        manifest["output_files"] = _ordinary_output_files(staging)
        write_json(staging / ORDINARY_ANALYSIS_FILENAME, manifest)
        verify_ordinary_analysis(staging, expected_analysis_id=analysis_id)
        os.replace(staging, destination)
    except Exception as exc:
        if staging.exists():
            try:
                failed = {
                    "schema_version": ORDINARY_ANALYSIS_SCHEMA,
                    "analysis_id": analysis_id,
                    "created_at": now(),
                    "purpose": str(dataset.get("purpose") or "MAIN_EXPERIMENT"),
                    "study_phase": (
                        "analysis_unlocked"
                        if dataset.get("purpose") in {None, "MAIN_EXPERIMENT"}
                        else "not_applicable_pipeline_test"
                    ),
                    **(
                        {
                            "source_metadata": {
                                key: dataset[key]
                                for key in (
                                    "source_type",
                                    "scientific_authority",
                                    "main_slot_effect",
                                    "real_hardware",
                                    "production_eligible",
                                    "technical_validation_eligible",
                                    "synthetic_fixture",
                                )
                                if key in dataset
                            }
                        }
                        if any(
                            key in dataset
                            for key in (
                                "source_type",
                                "scientific_authority",
                                "main_slot_effect",
                                "real_hardware",
                                "production_eligible",
                                "technical_validation_eligible",
                                "synthetic_fixture",
                            )
                        )
                        else {}
                    ),
                    "git_commit": git.get("commit", "not_recorded"),
                    "software_version": "experiment1-research-provenance-wave2",
                    "dependency_versions": {
                        "python": platform.python_version(),
                        **dependencies,
                    },
                    "experiment_dataset": {
                        "dataset_id": dataset["dataset_id"],
                        "manifest_ref": (
                            "derived/experiment1/datasets/"
                            f"{dataset['dataset_id']}/experiment_dataset_manifest.json"
                        ),
                    },
                    "analysis_configuration": {"id": analysis_config_id, "version": "2"},
                    "accepted_inputs": dataset["accepted_inputs"],
                    "processing": {
                        "filter_policy": PROCESSING_POLICY_ID,
                        "welch_policy": WELCH_POLICY_ID,
                        "target_policy": TARGET_POLICY_ID,
                        "component_policy": UNION_REGISTRY_SCHEMA,
                        "statistical_policy": SCIENTIFIC_ANALYSIS_POLICY_ID,
                    },
                    "result_states": {
                        "analysis_execution_status": "failed",
                        "result_state_policy_id": PRIMARY_RESULT_STATE_POLICY_ID,
                        "primary_inference": "run_level_parametric",
                        "lmm_role": EXPLORATORY_TIER,
                    },
                    "multiplicity": {
                        "primary": {},
                        "lmm_sensitivity_by_d78_family": {},
                        "wilcoxon_robustness_by_d78_family": {},
                        "anova_by_d78_family": {},
                        "friedman_by_d78_family": {},
                    },
                    "output_files": _ordinary_output_files(staging),
                    "warnings": [],
                    "errors": [{"code": getattr(exc, "code", type(exc).__name__), "message": str(exc)}],
                    "execution_status": "failed",
                }
                write_json(staging / ORDINARY_ANALYSIS_FILENAME, failed)
                os.replace(staging, destination)
            except Exception:
                shutil.rmtree(staging, ignore_errors=True)
        raise
    _emit(progress, "complete", analysis_id=analysis_id, outcome="created")
    return OrdinaryAnalysisResultRef(
        analysis_id,
        dataset["dataset_id"],
        str(destination),
        "created",
        str(dataset.get("purpose") or "MAIN_EXPERIMENT"),
    )


def verify_ordinary_analysis(
    root: str | Path, *, expected_analysis_id: str | None = None
) -> dict:
    publication = Path(root)
    try:
        manifest = json.loads(
            (publication / ORDINARY_ANALYSIS_FILENAME).read_text(encoding="utf-8")
        )
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise AnalysisError(
            "existing_analysis_corrupt", "Ordinary analysis manifest is unreadable"
        ) from exc
    if (
        manifest.get("schema_version") != ORDINARY_ANALYSIS_SCHEMA
        or (expected_analysis_id and manifest.get("analysis_id") != expected_analysis_id)
        or manifest.get("execution_status") not in {"complete", "failed"}
    ):
        raise AnalysisError(
            "existing_analysis_corrupt", "Ordinary analysis identity is invalid"
        )
    if manifest["execution_status"] == "complete":
        for item in manifest.get("output_files") or []:
            relative = Path(str(item.get("relative_path") or ""))
            if relative.is_absolute() or ".." in relative.parts or not (publication / relative).is_file():
                raise AnalysisError(
                    "existing_analysis_corrupt", "Ordinary analysis output is missing"
                )
    return {"root": publication, "manifest": manifest}


def get_ordinary_analysis(data_root: str | Path, analysis_id: str) -> dict:
    """Resolve one explicit current ordinary analysis identity."""

    if not analysis_id.startswith("analysis_") or Path(analysis_id).name != analysis_id:
        raise AnalysisError(
            "unsupported_input_contract",
            "Analysis ID must be an ordinary analysis_ identity",
        )
    root = Path(data_root) / "analyses" / "experiment1" / analysis_id
    verified = verify_ordinary_analysis(root, expected_analysis_id=analysis_id)
    return {
        "path": str(root),
        **verified["manifest"],
        "verified": True,
    }


def analyze_ordinary_experiment(
    dataset_id: str,
    config: AnalysisConfig,
    *,
    analysis_config_id: str = DEFAULT_ANALYSIS_CONFIG_ID,
    feature_config_id: str = DEFAULT_FEATURE_CONFIG_ID,
    repeats_analysis_id: str | None = None,
    progress: ProgressCallback | None = None,
    sd_repaired_row_sensitivity: bool = True,
) -> OrdinaryAnalysisResultRef:
    """Analyze one explicit ordinary dataset; no latest/registry selection.

    ``sd_repaired_row_sensitivity`` (on by default; ``False`` is the explicit off switch
    for tests) also saves the H1-H3 recompute with every SD window holding a repaired card row
    dropped. It only adds its own output and manifest block; the main results never change.
    """

    if config.analysis_policy_id != SCIENTIFIC_ANALYSIS_POLICY_ID:
        raise AnalysisError(
            "unsupported_analysis_policy", "The frozen scientific policy is required"
        )
    for value, field in (
        (dataset_id, "dataset_id"),
        (analysis_config_id, "analysis_config_id"),
        (feature_config_id, "feature_config_id"),
    ):
        if not value or Path(value).name != value:
            raise AnalysisError("unsupported_analysis_policy", f"{field} is unsafe")
    dataset_root = (
        Path(config.data_root)
        / "derived"
        / "experiment1"
        / "datasets"
        / dataset_id
    )
    try:
        verified_dataset = verify_experiment_dataset(
            dataset_root, data_root=config.data_root
        )
    except Exception as exc:
        if isinstance(exc, AnalysisError):
            raise
        raise AnalysisError(
            getattr(exc, "code", "scientific_input_corrupt"), str(exc)
        ) from exc
    dataset = verified_dataset["manifest"]
    try:
        Experiment1StudyState(config.data_root).assert_scientific_analysis_allowed(
            dataset["purpose"]
        )
    except StudyStateError as exc:
        raise AnalysisError(exc.code, str(exc), details=exc.details) from exc
    # the analysis may start only when all the planned Main Runs are accepted (PM pm162: the
    # Main planned Run count the first Main booking recorded, 24 by default, and the dataset
    # must record that same count); the first statistical analysis run then writes the
    # immutable "analysis started" record (below), after which no pair is re-recorded.
    # Extraction and QC never write it.
    analysis_guard = None
    if dataset["purpose"] == "MAIN_EXPERIMENT":
        from eeg.pair_rerecord import RerecordError, main_analysis_gate

        try:
            analysis_guard = main_analysis_gate(config.data_root, dataset)
        except RerecordError as exc:
            raise AnalysisError(exc.reason_code, str(exc)) from exc
    else:
        # the same guard for a technical-validation campaign's pipeline-test dataset.
        from eeg.tv_rerecord import analysis_gate

        analysis_guard = analysis_gate(config.data_root, dataset)
    features = []
    for entry in verified_dataset["entries"]:
        extraction_root = Path(config.data_root) / entry["extraction_manifest_ref"]
        extraction = verify_ordinary_run_extraction(
            extraction_root.parent,
            expected_run_id=entry["run_id"],
            expected_attempt_id=entry["attempt_id"],
            expected_config_id=entry["extraction_config_id"],
        )
        feature_ref = build_ordinary_run_features(
            extraction,
            config.data_root,
            progress,
            feature_config_id=feature_config_id,
        )
        feature = verify_ordinary_run_features(
            feature_ref.path,
            expected_run_id=entry["run_id"],
            expected_attempt_id=entry["attempt_id"],
            expected_config_id=feature_config_id,
        )
        # the feature path is absolute while the data root may be relative: resolve both
        feature_manifest_ref = (
            Path(feature_ref.path) / "run_features_manifest.json"
        ).resolve(strict=False).relative_to(Path(config.data_root).resolve(strict=False)).as_posix()
        if entry.get("feature_manifest_ref") is not None and (
            entry.get("feature_manifest_ref") != feature_manifest_ref
            or entry.get("run_feature_id") != feature_ref.run_feature_id
            or entry.get("feature_config_id") != feature_config_id
        ):
            raise AnalysisError(
                "scientific_feature_authority_invalid",
                "Dataset-bound ordinary Run feature disagrees with the current feature owner",
            )
        features.append(
            {
                "run_feature_id": feature_ref.run_feature_id,
                "path": feature_ref.path,
                "manifest": feature["manifest"],
                "source_epochs": extraction["epochs"],
                "source_extraction": extraction,
                "feature_manifest_ref": feature_manifest_ref,
            }
        )
    run_count = run_count_of(dataset)
    inputs = prepare_scientific_inputs(features, run_count=run_count)
    inputs["visualization_runs"] = [
        feature["source_extraction"] for feature in features
    ]
    # Review finding Q-12: both input sets are prepared BEFORE the immutable "analysis started"
    # record is written so a failure while preparing the sensitivity inputs
    # cannot lock re-recording with no analysis output.
    sensitivity = (
        {
            "d100_sensitivity_inputs": prepare_scientific_inputs(
                features, sd_repaired_rows=SD_REPAIRED_ROWS_DROP, run_count=run_count
            )
        }
        if sd_repaired_row_sensitivity else {}
    )
    if analysis_guard is not None:
        analysis_guard.mark_started(dataset_id)
    return _write_ordinary_analysis(
        inputs=inputs,
        dataset=dataset,
        data_root=config.data_root,
        analysis_config_id=analysis_config_id,
        progress=progress,
        repeats_analysis_id=repeats_analysis_id,
        **sensitivity,
    )
