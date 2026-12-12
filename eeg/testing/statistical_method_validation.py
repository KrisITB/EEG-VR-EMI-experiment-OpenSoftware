"""Deterministic known-truth validation for Experiment 1 statistics.

This module owns testing data generation only.  It consumes the frozen Run
sequences and emits analysis-ready component values without calling any
candidate estimator while generating the data.
"""

from __future__ import annotations

import argparse
from functools import lru_cache
import hashlib
import json
import math
import platform
import time
import warnings
from dataclasses import asdict, dataclass, replace
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import numpy as np
import scipy
from scipy import stats
from statsmodels.regression.mixed_linear_model import MixedLM, MixedLMParams, VCSpec
from statsmodels.tools.sm_exceptions import ConvergenceWarning

from eeg.analysis.components import build_component_registry
from eeg.analysis.contracts import AnalysisError
from eeg.analysis.lmm_v2 import (
    FIXED_EFFECT_NAMES,
    _design_matrix,
    _frame,
    design_contrast,
    fit_all_condition_lmm,
    fixed_design_row,
)
from eeg.analysis.scientific_stats import (
    exact_signed_rank,
    run_level_one_sample_t,
)


VALIDATION_SCHEMA = "experiment1_statistical_method_validation.v1"
GENERATOR_ID = "experiment1_analysis_ready_known_truth_generator.v1"
ROOT_SEED = 2026081601
CONDITIONS = (72, 80, 90, 120)
STREAMS = ("sd", "wireless")
#: The geometry labels and their control counts. Until the declared display rates (pm256 F) the
#: picks were fixed as 72 Hz x 2 (one control), 80 Hz x 3 (two) and 72 Hz x 1 (three); at the
#: declared rates 72 Hz x 2 and 72 Hz x 1 have two controls each, so the fixed picks no longer
#: covered every geometry. The pick is now the first registry component (registry order) with
#: that control count, which gives exactly the former picks at nominal rates.
REPRESENTATIVE_CONTROL_COUNTS: dict[str, int] = {"one_control": 1, "two_controls": 2, "three_controls": 3}


def representative_components() -> dict[str, str]:
    components = build_component_registry()["components"]
    picks: dict[str, str] = {}
    for label, count in REPRESENTATIVE_CONTROL_COUNTS.items():
        match = next(
            (c["component_id"] for c in components if len(c["final_control_conditions_hz"]) == count), None
        )
        if match is None:
            raise AnalysisError(
                "validation_geometry_missing", f"No registry component has {count} control(s) ({label})"
            )
        picks[label] = match
    return picks


class _RepresentativeComponents(Mapping):
    """Read-only view of :func:`representative_components` on the current declared record."""

    def __getitem__(self, key: str) -> str:
        return representative_components()[key]

    def __iter__(self):
        return iter(REPRESENTATIVE_CONTROL_COUNTS)

    def __len__(self) -> int:
        return len(REPRESENTATIVE_CONTROL_COUNTS)

    def __repr__(self) -> str:
        return repr(representative_components())


REPRESENTATIVE_COMPONENTS: Mapping[str, str] = _RepresentativeComponents()


@dataclass(frozen=True)
class GeneratorParameters:
    baseline_db: float = -15.0
    wireless_offset_db: float = -0.65
    sd_effect_db: float = 0.0
    wireless_effect_db: float = 0.0
    run_sd_db: float = 0.90
    run_condition_sd_db: float = 0.32
    run_stream_condition_sd_db: float = 0.22
    shared_epoch_sd_db: float = 0.75
    stream_residual_sd_db: float = 0.45
    residual_correlation: float = 0.0
    time_slope_db_per_minute: float = 0.025
    heavy_tail_df: int | None = None
    influential_run_index: int | None = None
    influential_active_effect_db: float = 0.0
    missing_run_index: int | None = None
    missing_epoch_index: int | None = None
    exact_run_difference_db: float | None = None


BASELINE = GeneratorParameters()
SCENARIOS: dict[str, GeneratorParameters] = {
    "S0_exact_null": replace(BASELINE, sd_effect_db=0.0, wireless_effect_db=0.0),
    "S0a_sd_null": replace(BASELINE, sd_effect_db=0.0, wireless_effect_db=0.5),
    "S0a_wireless_null": replace(BASELINE, sd_effect_db=0.5, wireless_effect_db=0.0),
    "S1_modest_positive": replace(BASELINE, sd_effect_db=0.5, wireless_effect_db=0.5),
    "S2_strong_positive": replace(BASELINE, sd_effect_db=2.0, wireless_effect_db=2.0),
    "S3_negative": replace(BASELINE, sd_effect_db=-0.75, wireless_effect_db=-0.75),
    "S4_near_zero_run_null": replace(BASELINE, run_sd_db=0.005),
    "S4_near_zero_run_positive": replace(
        BASELINE, run_sd_db=0.005, sd_effect_db=0.5, wireless_effect_db=0.5
    ),
    "S5_realistic_run": BASELINE,
    "S6_near_zero_epoch_null": replace(BASELINE, shared_epoch_sd_db=0.005),
    "S6_near_zero_epoch_positive": replace(
        BASELINE, shared_epoch_sd_db=0.005, sd_effect_db=0.5, wireless_effect_db=0.5
    ),
    "S7_realistic_epoch": BASELINE,
    "S8_strong_drift_null": replace(BASELINE, time_slope_db_per_minute=0.15),
    "S8_strong_drift_positive": replace(
        BASELINE,
        time_slope_db_per_minute=0.15,
        sd_effect_db=0.5,
        wireless_effect_db=0.5,
    ),
    "S9_strong_pairing": replace(BASELINE, residual_correlation=0.70),
    "S10_heavy_tail": replace(BASELINE, heavy_tail_df=4),
    "S11_influential_run": replace(
        BASELINE,
        sd_effect_db=0.5,
        wireless_effect_db=0.5,
        influential_run_index=23,
        influential_active_effect_db=4.0,
    ),
    "S12_missing_input": replace(
        BASELINE, missing_run_index=23, missing_epoch_index=95
    ),
    "S13_exact_zero_null": replace(BASELINE, exact_run_difference_db=0.0),
    "S14_exact_zero_positive": replace(BASELINE, exact_run_difference_db=0.5),
    "S15_exact_zero_negative": replace(BASELINE, exact_run_difference_db=-0.5),
}


def _repository_root() -> Path:
    return Path(__file__).resolve().parents[2]


@lru_cache(maxsize=1)
def _frozen_sequences() -> tuple[tuple[str, ...], tuple[tuple[int, ...], ...]]:
    path = (
        _repository_root()
        / "experiment_manifests"
        / "experiment1.v1"
        / "experiment_sequence_allocation.v1.json"
    )
    allocation = json.loads(path.read_text(encoding="utf-8"))
    sequences: list[list[int] | None] = [None] * 24
    run_ids = [f"run_{index:03d}" for index in range(1, 25)]
    for pair in allocation["runs"]:
        sequences[int(pair["odd_run_number"]) - 1] = list(pair["odd_flat_sequence"])
        sequences[int(pair["even_run_number"]) - 1] = list(pair["even_flat_sequence"])
    if any(value is None or len(value) != 96 for value in sequences):
        raise RuntimeError("Frozen validation sequences are incomplete")
    return tuple(run_ids), tuple(
        tuple(value) for value in sequences if value is not None
    )


def stable_seed(*identities: object, root_seed: int = ROOT_SEED) -> int:
    payload = "\x00".join([str(root_seed), *(str(value) for value in identities)])
    digest = hashlib.sha256(payload.encode("utf-8")).digest()
    return int.from_bytes(digest[:8], "little", signed=False)


def _component(component_id: str) -> dict:
    """One registry component, cached per declared display-rate record digest (stats-review S3)."""

    from eeg.analysis.declared_rates import load_declared_rates

    return _component_for_digest(load_declared_rates().record_digest, component_id)


@lru_cache(maxsize=48)
def _component_for_digest(record_digest: str, component_id: str) -> dict:
    registry = build_component_registry()
    if (registry.get("declared_display_rates") or {}).get("record_digest") != record_digest:
        raise AnalysisError("declared_rates_digest_mismatch", "The component registry is bound to another declared record")
    for component in registry["components"]:
        if component["component_id"] == component_id:
            return component
    raise KeyError(component_id)


def condition_time_contrast_by_run(component_id: str) -> np.ndarray:
    """Return the frozen active-minus-control mean-time contrast for each Run."""

    component = _component(component_id)
    _, sequences = _frozen_sequences()
    centered = (
        (np.arange(96, dtype=float) * 12.0 + 5.0)
        - np.mean(np.arange(96, dtype=float) * 12.0 + 5.0)
    ) / 60.0
    active = int(component["active_condition_hz"])
    controls = [int(value) for value in component["final_control_conditions_hz"]]
    contrasts = []
    for sequence in sequences:
        active_mean = float(np.mean(centered[np.asarray(sequence) == active]))
        control_mean = float(
            np.mean(
                [
                    np.mean(centered[np.asarray(sequence) == condition])
                    for condition in controls
                ]
            )
        )
        contrasts.append(active_mean - control_mean)
    return np.asarray(contrasts, dtype=float)


def _scaled_random(
    rng: np.random.Generator,
    shape: tuple[int, ...],
    sd: float,
    heavy_tail_df: int | None,
) -> np.ndarray:
    if sd == 0.0:
        return np.zeros(shape, dtype=float)
    if heavy_tail_df is None:
        return rng.normal(0.0, sd, shape)
    scale = sd / math.sqrt(heavy_tail_df / (heavy_tail_df - 2.0))
    return rng.standard_t(heavy_tail_df, shape) * scale


def generate_analysis_ready_component(
    scenario_id: str,
    repetition: int,
    component_id: str,
    *,
    heterogeneous: bool,
    include_observations: bool = True,
) -> dict[str, Any]:
    if scenario_id not in SCENARIOS:
        raise KeyError(scenario_id)
    parameters = SCENARIOS[scenario_id]
    component = _component(component_id)
    run_ids, sequences = _frozen_sequences()
    seed = stable_seed("data", scenario_id, repetition, component_id, heterogeneous)
    rng = np.random.default_rng(seed)
    centered_minutes = (
        (np.arange(96, dtype=float) * 12.0 + 5.0)
        - np.mean(np.arange(96, dtype=float) * 12.0 + 5.0)
    ) / 60.0
    run_condition_sd = parameters.run_condition_sd_db if heterogeneous else 0.0
    run_stream_condition_sd = (
        parameters.run_stream_condition_sd_db if heterogeneous else 0.0
    )
    run_effect = _scaled_random(
        rng, (24,), parameters.run_sd_db, parameters.heavy_tail_df
    )
    run_condition = _scaled_random(
        rng, (24, 4), run_condition_sd, parameters.heavy_tail_df
    )
    run_stream_condition = _scaled_random(
        rng, (24, 2, 4), run_stream_condition_sd, parameters.heavy_tail_df
    )
    epoch_shared = rng.normal(0.0, parameters.shared_epoch_sd_db, (24, 96))
    independent = rng.normal(size=(24, 96, 2))
    rho = float(parameters.residual_correlation)
    if not -1.0 < rho < 1.0:
        raise ValueError("Residual correlation must be strictly between -1 and 1")
    correlated = np.empty_like(independent)
    correlated[..., 0] = independent[..., 0]
    correlated[..., 1] = rho * independent[..., 0] + math.sqrt(1.0 - rho**2) * independent[..., 1]
    stream_residual = parameters.stream_residual_sd_db * correlated
    cells = np.empty((24, 2, 4), dtype=float)
    rows: list[dict[str, Any]] = []
    missing_identity = None
    active = int(component["active_condition_hz"])
    effects = np.asarray(
        [parameters.sd_effect_db, parameters.wireless_effect_db], dtype=float
    )

    for run_index, sequence in enumerate(sequences):
        by_cell = {
            (stream_index, condition): []
            for stream_index in range(2)
            for condition in CONDITIONS
        }
        for epoch_index, condition in enumerate(sequence):
            condition_index = CONDITIONS.index(condition)
            missing = (
                parameters.missing_run_index == run_index
                and parameters.missing_epoch_index == epoch_index
            )
            if missing:
                missing_identity = {
                    "run_id": run_ids[run_index],
                    "epoch_index": epoch_index,
                    "condition_hz": condition,
                }
                continue
            for stream_index, stream in enumerate(STREAMS):
                active_effect = effects[stream_index] if condition == active else 0.0
                if (
                    parameters.influential_run_index == run_index
                    and condition == active
                ):
                    active_effect += parameters.influential_active_effect_db
                value = (
                    parameters.baseline_db
                    + (parameters.wireless_offset_db if stream == "wireless" else 0.0)
                    + active_effect
                    + run_effect[run_index]
                    + run_condition[run_index, condition_index]
                    + run_stream_condition[run_index, stream_index, condition_index]
                    + parameters.time_slope_db_per_minute * centered_minutes[epoch_index]
                    + epoch_shared[run_index, epoch_index]
                    + stream_residual[run_index, epoch_index, stream_index]
                )
                by_cell[(stream_index, condition)].append(float(value))
                if include_observations:
                    rows.append(
                        {
                            "Power_dB": float(value),
                            "run_id": run_ids[run_index],
                            "run_epoch_id": f"{run_ids[run_index]}:epoch:{epoch_index:02d}",
                            "stream": stream,
                            "condition_hz": condition,
                            "TimeWithinRun_centered_min": float(centered_minutes[epoch_index]),
                        }
                    )
        for stream_index in range(2):
            for condition_index, condition in enumerate(CONDITIONS):
                values = by_cell[(stream_index, condition)]
                cells[run_index, stream_index, condition_index] = (
                    float(np.mean(values)) if len(values) == 24 else np.nan
                )

    controls = [
        CONDITIONS.index(int(value))
        for value in component["final_control_conditions_hz"]
    ]
    active_index = CONDITIONS.index(active)
    differences = cells[:, :, active_index] - np.mean(cells[:, :, controls], axis=2)
    if parameters.exact_run_difference_db is not None:
        differences = np.full((24, 2), parameters.exact_run_difference_db, dtype=float)
    return {
        "schema_version": VALIDATION_SCHEMA,
        "generator_id": GENERATOR_ID,
        "scenario_id": scenario_id,
        "repetition": int(repetition),
        "component_id": component_id,
        "heterogeneous": bool(heterogeneous),
        "seed": seed,
        "parameters": asdict(parameters),
        "true_effects_db": {
            "sd": parameters.exact_run_difference_db
            if parameters.exact_run_difference_db is not None
            else parameters.sd_effect_db,
            "wireless": parameters.exact_run_difference_db
            if parameters.exact_run_difference_db is not None
            else parameters.wireless_effect_db,
        },
        "run_ids": list(run_ids),
        "run_cells_db": cells,
        "run_differences_db": differences,
        "observations": rows,
        "control_conditions_hz": list(component["final_control_conditions_hz"]),
        "missing_identity": missing_identity,
        "complete": missing_identity is None,
    }


def evaluate_run_methods(dataset: dict[str, Any], *, include_wilcoxon: bool) -> dict:
    differences = np.asarray(dataset["run_differences_db"], dtype=float)
    primary: dict[str, dict] = {}
    robustness: dict[str, dict] = {}
    for stream_index, stream in enumerate(STREAMS):
        try:
            primary[stream] = run_level_one_sample_t(
                differences[:, stream_index], dataset["run_ids"]
            )
        except AnalysisError as exc:
            primary[stream] = {
                "status": "not_evaluable",
                "evaluable": False,
                **exc.to_dict(),
            }
        if include_wilcoxon:
            try:
                values = differences[:, stream_index]
                signed_rank = exact_signed_rank(values, alternative="greater")
                walsh = np.asarray(
                    [
                        (values[left] + values[right]) / 2.0
                        for left in range(24)
                        for right in range(left, 24)
                    ],
                    dtype=float,
                )
                robustness[stream] = {
                    "schema_version": "experiment1_validation_wilcoxon_hl.v1",
                    "status": "complete",
                    "evaluable": True,
                    **signed_rank,
                    "hodges_lehmann_pseudomedian_db": float(np.median(walsh)),
                    "production_interval_inversion_executed": False,
                    "production_equivalence_scope": "exact_p_value_and_walsh_pseudomedian",
                }
            except AnalysisError as exc:
                robustness[stream] = {
                    "status": "not_evaluable",
                    "evaluable": False,
                    **exc.to_dict(),
                }
    joint = _both_recordings_conjunction(dataset["component_id"], primary)
    robust_joint = (
        _both_recordings_conjunction(
            dataset["component_id"],
            robustness,
            schema_version="experiment1_run_level_robustness_component.v1",
        )
        if include_wilcoxon
        else None
    )
    return {"primary": primary, "joint": joint, "robustness": robustness, "robust_joint": robust_joint}


def _both_recordings_conjunction(
    component_id: str,
    pathway_results: dict[str, dict],
    *,
    schema_version: str = "experiment1_run_level_primary_component.v1",
) -> dict:
    """Validation-only: the larger of the two recordings' one-sided p-values.

    This is a property of the simulated data ("both recordings reject"), kept so
    the recorded joint Type-I gates stay comparable. No production code uses it:
     each recording is tested on its own, and the old conjunction
    function was deleted from ``eeg.analysis.scientific_stats``.
    """

    required = ("sd", "wireless")
    statuses = {
        pathway: (pathway_results.get(pathway) or {}).get("status", "missing")
        for pathway in required
    }
    if set(pathway_results) != set(required) or not all(
        bool((pathway_results.get(pathway) or {}).get("evaluable"))
        for pathway in required
    ):
        return {
            "schema_version": schema_version,
            "component_id": str(component_id),
            "status": "not_evaluable_incomplete_pathway_pair",
            "evaluable": False,
            "pathway_statuses": statuses,
            "combination_rule": "maximum_one_sided_pathway_p_value",
        }
    p_values = {pathway: float(pathway_results[pathway]["p_value"]) for pathway in required}
    if any(not np.isfinite(value) or not 0.0 <= value <= 1.0 for value in p_values.values()):
        raise AnalysisError(
            "primary_pathway_p_value_invalid",
            "Pathway p-values must be finite probabilities",
        )
    return {
        "schema_version": schema_version,
        "component_id": str(component_id),
        "status": "complete",
        "evaluable": True,
        "pathway_statuses": statuses,
        "pathway_p_values": p_values,
        "combination_rule": "maximum_one_sided_pathway_p_value",
        "p_value": max(p_values.values()),
    }


def _fixed_contrast_vector(component: dict, stream: str) -> np.ndarray:
    active = fixed_design_row(
        stream=stream, condition_hz=int(component["active_condition_hz"])
    )
    controls = [
        fixed_design_row(stream=stream, condition_hz=int(condition))
        for condition in component["final_control_conditions_hz"]
    ]
    return np.asarray(
        [
            active[name] - float(np.mean([row[name] for row in controls]))
            for name in FIXED_EFFECT_NAMES
        ],
        dtype=float,
    )


def _test_lmm_candidate(dataset: dict[str, Any], *, candidate: str) -> dict[str, Any]:
    """Fit one frozen test-only LMM candidate with one L-BFGS attempt."""

    frame = _frame(dataset["observations"])
    exog = _design_matrix(frame)
    groups = frame["run_id"].astype(str).to_numpy()
    exog_vc = None
    if candidate == "run_intercept":
        exog_re = np.ones((len(frame), 1), dtype=float)
    elif candidate == "active_control_random_slope":
        component = _component(dataset["component_id"])
        controls = {
            int(value): -1.0 / len(component["final_control_conditions_hz"])
            for value in component["final_control_conditions_hz"]
        }
        slope = np.asarray(
            [
                1.0
                if int(condition) == int(component["active_condition_hz"])
                else controls.get(int(condition), 0.0)
                for condition in frame["condition_hz"]
            ],
            dtype=float,
        )
        exog_re = np.column_stack([np.ones(len(frame), dtype=float), slope])
        vc_matrices = []
        vc_column_names = []
        for run_id in sorted(frame["run_id"].astype(str).unique()):
            group = frame[frame["run_id"].astype(str) == run_id]
            categories = sorted(group["run_epoch_id"].astype(str).unique())
            lookup = {value: index for index, value in enumerate(categories)}
            matrix = np.zeros((len(group), len(categories)), dtype=float)
            matrix[
                np.arange(len(group)),
                [lookup[str(value)] for value in group["run_epoch_id"]],
            ] = 1.0
            vc_matrices.append(matrix)
            vc_column_names.append(categories)
        exog_vc = VCSpec(["RunEpoch"], [vc_column_names], [vc_matrices])
    else:
        raise ValueError(candidate)
    model = MixedLM(
        frame["Power_dB"].to_numpy(dtype=float),
        exog,
        groups=groups,
        exog_re=exog_re,
        exog_vc=exog_vc,
    )
    model.exog_names[:] = list(FIXED_EFFECT_NAMES)
    start = MixedLMParams.from_components(
        fe_params=np.zeros(model.k_fe),
        cov_re=np.eye(model.k_re),
        vcomp=np.ones(model.k_vc),
    )
    started = time.perf_counter()
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        try:
            result = model.fit(
                start_params=start,
                reml=True,
                method="lbfgs",
                maxiter=1000,
                gtol=1e-7,
                ftol=1e-12,
                maxls=50,
                full_output=True,
                disp=False,
            )
        except Exception as exc:
            return {
                "candidate": candidate,
                "status": "fit_exception",
                "evaluable": False,
                "message": str(exc),
                "runtime_seconds": time.perf_counter() - started,
            }
    warning_messages = [str(item.message) for item in caught]
    convergence_warnings = [
        str(item.message)
        for item in caught
        if issubclass(item.category, ConvergenceWarning)
    ]
    parameters = np.asarray(result.params, dtype=float)
    covariance = np.asarray(result.cov_params(), dtype=float)
    fixed_count = len(FIXED_EFFECT_NAMES)
    finite = bool(np.isfinite(parameters).all() and np.isfinite(covariance).all())
    evaluable = bool(result.converged and finite)
    component = _component(dataset["component_id"])
    pathways = {}
    if evaluable:
        for stream in STREAMS:
            vector = _fixed_contrast_vector(component, stream)
            estimate = float(vector @ parameters[:fixed_count])
            variance = float(vector @ covariance[:fixed_count, :fixed_count] @ vector)
            if not np.isfinite(variance) or variance <= 0.0:
                pathways[stream] = {"status": "not_evaluable", "evaluable": False}
                evaluable = False
                continue
            standard_error = math.sqrt(variance)
            z_value = estimate / standard_error
            pathways[stream] = {
                "status": "complete",
                "evaluable": True,
                "estimate_db": estimate,
                "standard_error_db": standard_error,
                "z_value": z_value,
                "p_value": float(stats.norm.sf(z_value)),
                "confidence_interval_95_db": [
                    estimate - float(stats.norm.ppf(0.975)) * standard_error,
                    estimate + float(stats.norm.ppf(0.975)) * standard_error,
                ],
            }
    return {
        "candidate": candidate,
        "formula": (
            "current fixed design + (1|Run)"
            if candidate == "run_intercept"
            else "current fixed design + (1+active_control_weight|Run) + per-epoch variance component (test-only candidate)"
        ),
        "optimizer": "single_lbfgs_reml",
        "status": "complete" if evaluable else "not_evaluable",
        "evaluable": evaluable,
        "strict_warning_policy_evaluable": bool(evaluable and not convergence_warnings),
        "converged": bool(result.converged),
        "finite_parameters_and_covariance": finite,
        "convergence_warnings": convergence_warnings,
        "all_warnings": warning_messages,
        "boundary_warning": any("boundary" in value.lower() for value in warning_messages),
        "hessian_warning": any("hessian" in value.lower() for value in warning_messages),
        "run_covariance": np.asarray(result.cov_re, dtype=float).tolist(),
        "run_epoch_variance": float(result.vcomp[0]) if len(result.vcomp) else None,
        "pathways": pathways,
        "runtime_seconds": time.perf_counter() - started,
    }


def evaluate_lmm_candidates(dataset: dict[str, Any]) -> dict[str, Any]:
    """Evaluate current strict and two frozen test-only candidate models."""

    component = _component(dataset["component_id"])
    started = time.perf_counter()
    strict_model = fit_all_condition_lmm(dataset["observations"])
    strict_runtime = time.perf_counter() - started
    strict_paths = {
        stream: design_contrast(
            strict_model,
            active_condition_hz=int(component["active_condition_hz"]),
            control_conditions_hz=list(component["final_control_conditions_hz"]),
            stream=stream,
            contrast_id=f"{dataset['component_id']}.{stream}.validation",
        )
        for stream in STREAMS
    }
    strict = {
        "candidate": "current_strict_nested_lmm",
        "status": strict_model.get("status"),
        "evaluable": strict_model.get("status") == "complete",
        "reason_code": strict_model.get("reason_code"),
        "converged": (
            True
            if strict_model.get("status") == "complete"
            else strict_model.get("converged")
        ),
        "strict_warning_policy_evaluable": strict_model.get("status") == "complete",
        "convergence_warnings": strict_model.get("convergence_warnings") or [],
        "boundary_warning": any(
            "boundary" in value.lower()
            for value in (strict_model.get("convergence_warnings") or [])
        ),
        "hessian_warning": any(
            "hessian" in value.lower()
            for value in (strict_model.get("convergence_warnings") or [])
        ),
        "pathways": strict_paths,
        "runtime_seconds": strict_runtime,
    }
    return {
        "current_strict_nested_lmm": strict,
        "run_intercept_lmm": _test_lmm_candidate(dataset, candidate="run_intercept"),
        "active_control_random_slope_lmm": _test_lmm_candidate(
            dataset, candidate="active_control_random_slope"
        ),
    }


def aggregate_lmm_scenario(
    scenario_id: str,
    repetitions: int,
    component_id: str,
    *,
    heterogeneous: bool,
) -> dict[str, Any]:
    candidate_ids = (
        "current_strict_nested_lmm",
        "run_intercept_lmm",
        "active_control_random_slope_lmm",
    )
    aggregates = {
        candidate: {
            "evaluable": 0,
            "strict_warning_policy_evaluable": 0,
            "converged": 0,
            "boundary": 0,
            "hessian": 0,
            "runtime": 0.0,
            "estimates": {stream: [] for stream in STREAMS},
            "coverage": {stream: 0 for stream in STREAMS},
            "rejections": {stream: 0 for stream in STREAMS},
            "reason_codes": {},
        }
        for candidate in candidate_ids
    }
    truth_parameters = SCENARIOS[scenario_id]
    truth = {
        "sd": truth_parameters.sd_effect_db,
        "wireless": truth_parameters.wireless_effect_db,
    }
    for repetition in range(repetitions):
        dataset = generate_analysis_ready_component(
            scenario_id,
            repetition,
            component_id,
            heterogeneous=heterogeneous,
            include_observations=True,
        )
        results = evaluate_lmm_candidates(dataset)
        for candidate, result in results.items():
            row = aggregates[candidate]
            row["evaluable"] += int(bool(result.get("evaluable")))
            row["strict_warning_policy_evaluable"] += int(
                bool(result.get("strict_warning_policy_evaluable"))
            )
            row["converged"] += int(bool(result.get("converged")))
            row["boundary"] += int(bool(result.get("boundary_warning")))
            row["hessian"] += int(bool(result.get("hessian_warning")))
            row["runtime"] += float(result.get("runtime_seconds") or 0.0)
            reason = result.get("reason_code")
            if reason:
                row["reason_codes"][reason] = row["reason_codes"].get(reason, 0) + 1
            if not result.get("evaluable"):
                continue
            for stream in STREAMS:
                pathway = result["pathways"].get(stream) or {}
                if pathway.get("status") != "complete":
                    continue
                estimate = float(pathway["estimate_db"])
                row["estimates"][stream].append(estimate)
                row["rejections"][stream] += int(float(pathway["p_value"]) <= 0.05)
                if "confidence_interval_95_db" in pathway:
                    low, high = pathway["confidence_interval_95_db"]
                else:
                    standard_error = float(pathway["standard_error_db"])
                    critical = float(stats.norm.ppf(0.975))
                    low, high = estimate - critical * standard_error, estimate + critical * standard_error
                row["coverage"][stream] += int(low <= truth[stream] <= high)
    return {
        "scenario_id": scenario_id,
        "component_id": component_id,
        "heterogeneity": "realistic" if heterogeneous else "model_aligned",
        "repetitions": repetitions,
        "truth_effects_db": truth,
        "candidates": {
            candidate: {
                "evaluable_rate": row["evaluable"] / repetitions,
                "strict_warning_policy_evaluable_rate": row[
                    "strict_warning_policy_evaluable"
                ]
                / repetitions,
                "convergence_rate": row["converged"] / repetitions,
                "boundary_warning_rate": row["boundary"] / repetitions,
                "hessian_warning_rate": row["hessian"] / repetitions,
                "mean_runtime_seconds": row["runtime"] / repetitions,
                "reason_codes": row["reason_codes"],
                "pathway": {
                    stream: {
                        "mean_estimate_db": float(np.mean(row["estimates"][stream]))
                        if row["estimates"][stream]
                        else None,
                        "bias_db": float(np.mean(row["estimates"][stream]) - truth[stream])
                        if row["estimates"][stream]
                        else None,
                        "rejection_rate": row["rejections"][stream] / repetitions,
                        "ci_coverage": row["coverage"][stream] / repetitions,
                    }
                    for stream in STREAMS
                },
            }
            for candidate, row in aggregates.items()
        },
    }


def aggregate_scenario(
    scenario_id: str,
    repetitions: int,
    component_id: str,
    *,
    heterogeneous: bool,
    include_wilcoxon: bool,
) -> dict[str, Any]:
    start = time.perf_counter()
    pathway_estimates = {stream: [] for stream in STREAMS}
    pathway_rejections = {stream: 0 for stream in STREAMS}
    pathway_coverages = {stream: 0 for stream in STREAMS}
    joint_rejections = 0
    robust_joint_rejections = 0
    evaluable = 0
    robust_evaluable = 0
    failure_codes: dict[str, int] = {}
    truth = SCENARIOS[scenario_id]
    effective_truth = {
        "sd": truth.exact_run_difference_db if truth.exact_run_difference_db is not None else truth.sd_effect_db,
        "wireless": truth.exact_run_difference_db if truth.exact_run_difference_db is not None else truth.wireless_effect_db,
    }
    for repetition in range(repetitions):
        dataset = generate_analysis_ready_component(
            scenario_id,
            repetition,
            component_id,
            heterogeneous=heterogeneous,
            include_observations=False,
        )
        result = evaluate_run_methods(dataset, include_wilcoxon=include_wilcoxon)
        if result["joint"].get("evaluable"):
            evaluable += 1
            joint_rejections += int(float(result["joint"]["p_value"]) <= 0.05)
            for stream in STREAMS:
                pathway = result["primary"][stream]
                pathway_estimates[stream].append(float(pathway["mean_difference_db"]))
                pathway_rejections[stream] += int(float(pathway["p_value"]) <= 0.05)
                low, high = pathway["confidence_interval_95_db"]
                pathway_coverages[stream] += int(low <= effective_truth[stream] <= high)
        else:
            code = str(result["primary"].get("sd", {}).get("reason_code") or "not_evaluable")
            failure_codes[code] = failure_codes.get(code, 0) + 1
        if include_wilcoxon and result["robust_joint"] and result["robust_joint"].get("evaluable"):
            robust_evaluable += 1
            robust_joint_rejections += int(float(result["robust_joint"]["p_value"]) <= 0.05)
    return {
        "scenario_id": scenario_id,
        "component_id": component_id,
        "control_count": len(_component(component_id)["final_control_conditions_hz"]),
        "heterogeneity": "realistic" if heterogeneous else "model_aligned",
        "repetitions": repetitions,
        "truth_effects_db": effective_truth,
        "primary_evaluable_rate": evaluable / repetitions,
        "pathway": {
            stream: {
                "mean_estimate_db": float(np.mean(pathway_estimates[stream])) if pathway_estimates[stream] else None,
                "bias_db": float(np.mean(pathway_estimates[stream]) - effective_truth[stream]) if pathway_estimates[stream] else None,
                "rejection_rate": pathway_rejections[stream] / repetitions,
                "ci_coverage": pathway_coverages[stream] / repetitions,
            }
            for stream in STREAMS
        },
        "joint_rejection_rate": joint_rejections / repetitions,
        "wilcoxon_joint_rejection_rate": robust_joint_rejections / repetitions if include_wilcoxon else None,
        "wilcoxon_evaluable_rate": robust_evaluable / repetitions if include_wilcoxon else None,
        "failure_codes": failure_codes,
        "runtime_seconds": time.perf_counter() - start,
    }


# Electrode-referred source amplitude, as a multiple of the reference
# amplitude whose unity-gain output power equals the band noise floor (the
# +3 dB detection criterion). Each component's modelled effect is
# 10*log10(1 + k^2 |G|^2) with |G| the chain gain of that recording.
POWER_AMPLITUDE_MULTIPLES = (0.5, 1.0, 10.0)


def _condition_time_means(sequences: tuple[tuple[int, ...], ...]) -> np.ndarray:
    centered = (
        (np.arange(96, dtype=float) * 12.0 + 5.0)
        - np.mean(np.arange(96, dtype=float) * 12.0 + 5.0)
    ) / 60.0
    return np.asarray(
        [
            [float(np.mean(centered[np.asarray(sequence) == condition])) for condition in CONDITIONS]
            for sequence in sequences
        ],
        dtype=float,
    )


def modelled_effects_db(amplitude_multiple: float) -> dict[tuple[str, str], float]:
    """chain-gain effect (dB) per (component, recording) at one amplitude."""

    from eeg.analysis.sensitivity_table import component_gain_linear

    effects = {}
    for component in build_component_registry()["components"]:
        gains = component_gain_linear(component)
        for recording, key in (("sd", "sd_gain_linear"), ("wireless", "wireless_gain_linear")):
            gain = float(gains[key] or 0.0)
            effects[(component["component_id"], recording)] = float(
                10.0 * math.log10(1.0 + (amplitude_multiple * gain) ** 2)
            )
    return effects


def _clopper_pearson(successes: int, trials: int) -> list[float]:
    lower = 0.0 if successes == 0 else float(stats.beta.ppf(0.025, successes, trials - successes + 1))
    upper = 1.0 if successes == trials else float(stats.beta.ppf(0.975, successes + 1, trials - successes))
    return [lower, upper]


class FourTestCalibrationSuperseded(RuntimeError):
    """The four-test six-family calibration no longer calibrates the decision code."""


FOUR_TEST_SUPERSEDED_MESSAGE = (
    "D-149 (option C): each confirmatory family now holds eight tests (four refresh rates x the "
    "whole head and Fp1/Fp2), so the four-test six-family calibration (one whole-head region, no "
    "channel axis) no longer calibrates the decision code and is refused rather than run. Use the "
    "channel-level calibration, one command per correlation then a merge: "
    "python -m eeg.testing.channel_level_calibration run-correlation --help "
    "(eeg.testing.channel_level_calibration). Its generator choices are the human researcher's."
)


def six_family_calibration(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
    """Refused since D-149; see :data:`FOUR_TEST_SUPERSEDED_MESSAGE`."""

    raise FourTestCalibrationSuperseded(FOUR_TEST_SUPERSEDED_MESSAGE)


def _row_key(row: dict[str, Any]) -> tuple[str, str, str]:
    return row["scenario_id"], row["component_id"], row["heterogeneity"]


def primary_validation_suite(
    *, stage2_repetitions: int = 100, stage3_repetitions: int = 300, holm_repetitions: int = 200
) -> dict[str, Any]:
    """Run the approved broad, calibration, and global-Holm stages.

    Stage 4 (the four-test six-family calibration) is refused since D-149, so
    the suite refuses before spending time on stages 2 and 3.
    """

    six_family_calibration(holm_repetitions, amplitude_multiples=())
    three = REPRESENTATIVE_COMPONENTS["three_controls"]
    stage2_configs = [(scenario, three, True) for scenario in SCENARIOS]
    for scenario in (
        "S0_exact_null",
        "S1_modest_positive",
        "S4_near_zero_run_null",
        "S4_near_zero_run_positive",
        "S6_near_zero_epoch_null",
        "S6_near_zero_epoch_positive",
        "S8_strong_drift_null",
        "S8_strong_drift_positive",
    ):
        stage2_configs.append((scenario, three, False))
    for component in (
        REPRESENTATIVE_COMPONENTS["one_control"],
        REPRESENTATIVE_COMPONENTS["two_controls"],
    ):
        stage2_configs.extend(
            (scenario, component, True)
            for scenario in ("S0_exact_null", "S1_modest_positive")
        )
    stage2 = [
        aggregate_scenario(
            scenario,
            stage2_repetitions,
            component,
            heterogeneous=heterogeneous,
            include_wilcoxon=True,
        )
        for scenario, component, heterogeneous in stage2_configs
    ]

    stage3_configs = [
        (scenario, three, True)
        for scenario in (
            "S0_exact_null",
            "S0a_sd_null",
            "S0a_wireless_null",
            "S1_modest_positive",
            "S2_strong_positive",
            "S3_negative",
            "S4_near_zero_run_null",
            "S4_near_zero_run_positive",
            "S6_near_zero_epoch_null",
            "S6_near_zero_epoch_positive",
            "S8_strong_drift_null",
            "S8_strong_drift_positive",
            "S10_heavy_tail",
        )
    ]
    stage3_configs.extend(
        (scenario, three, False)
        for scenario in (
            "S0_exact_null",
            "S1_modest_positive",
            "S4_near_zero_run_null",
            "S4_near_zero_run_positive",
            "S6_near_zero_epoch_null",
            "S6_near_zero_epoch_positive",
            "S8_strong_drift_null",
            "S8_strong_drift_positive",
        )
    )
    stage3 = [
        aggregate_scenario(
            scenario,
            stage3_repetitions,
            component,
            heterogeneous=heterogeneous,
            include_wilcoxon=True,
        )
        for scenario, component, heterogeneous in stage3_configs
    ]
    lookup = {_row_key(row): row for row in stage3}

    gates: dict[str, dict[str, Any]] = {}

    def gate(name: str, observed: float, operator: str, threshold: float) -> None:
        passed = observed <= threshold if operator == "<=" else observed >= threshold
        gates[name] = {
            "observed": observed,
            "operator": operator,
            "threshold": threshold,
            "status": "pass" if passed else "fail",
        }

    ordinary_null = lookup[("S0_exact_null", three, "realistic")]
    for stream in STREAMS:
        gate(
            f"ordinary_null_{stream}_type_i",
            ordinary_null["pathway"][stream]["rejection_rate"],
            "<=",
            0.08,
        )
    gate("ordinary_null_joint_type_i", ordinary_null["joint_rejection_rate"], "<=", 0.08)
    for scenario in ("S0a_sd_null", "S0a_wireless_null"):
        gate(
            f"{scenario}_joint_type_i",
            lookup[(scenario, three, "realistic")]["joint_rejection_rate"],
            "<=",
            0.08,
        )
    for scenario in ("S0_exact_null", "S1_modest_positive", "S2_strong_positive"):
        row = lookup[(scenario, three, "realistic")]
        for stream in STREAMS:
            gate(
                f"{scenario}_{stream}_ci_coverage",
                row["pathway"][stream]["ci_coverage"],
                ">=",
                0.92,
            )
    for scenario in ("S1_modest_positive", "S2_strong_positive"):
        row = lookup[(scenario, three, "realistic")]
        for stream in STREAMS:
            gate(
                f"{scenario}_{stream}_absolute_bias",
                abs(row["pathway"][stream]["bias_db"]),
                "<=",
                0.05,
            )
    for scenario in ("S4_near_zero_run_positive", "S6_near_zero_epoch_positive"):
        gate(
            f"{scenario}_evaluability",
            lookup[(scenario, three, "realistic")]["primary_evaluable_rate"],
            ">=",
            1.0,
        )
    gate(
        "strong_drift_null_joint_type_i",
        lookup[("S8_strong_drift_null", three, "realistic")]["joint_rejection_rate"],
        "<=",
        0.08,
    )
    gate(
        "wilcoxon_ordinary_null_joint_type_i",
        ordinary_null["wilcoxon_joint_rejection_rate"],
        "<=",
        0.08,
    )
    holm = six_family_calibration(holm_repetitions, amplitude_multiples=())
    for family_id, row in holm["fwer_gates"].items():
        gate(f"d78_{family_id}_family_fwer_ci_lower", row["ci95"][0], "<=", 0.05)
    exact_rows = {
        row["scenario_id"]: row
        for row in stage2
        if row["scenario_id"] in {
            "S13_exact_zero_null",
            "S14_exact_zero_positive",
            "S15_exact_zero_negative",
        }
        and row["component_id"] == three
        and row["heterogeneity"] == "realistic"
    }
    exact_expected = {
        "S13_exact_zero_null": 0.0,
        "S14_exact_zero_positive": 1.0,
        "S15_exact_zero_negative": 0.0,
    }
    exact_pass = all(
        exact_rows[scenario]["primary_evaluable_rate"] == 1.0
        and exact_rows[scenario]["joint_rejection_rate"] == expected
        for scenario, expected in exact_expected.items()
    )
    gates["exact_zero_policy"] = {
        "observed": exact_pass,
        "operator": "is",
        "threshold": True,
        "status": "pass" if exact_pass else "fail",
    }
    return {
        "schema_version": VALIDATION_SCHEMA,
        "stage2_repetitions": stage2_repetitions,
        "stage3_repetitions": stage3_repetitions,
        "holm_repetitions": holm_repetitions,
        "stage2_broad": stage2,
        "stage3_calibration": stage3,
        "stage4_d78_six_family_calibration": holm,
        "gates": gates,
        "status": "pass" if all(row["status"] == "pass" for row in gates.values()) else "blocked",
    }


def lmm_diagnostic_suite(repetitions: int = 25) -> dict[str, Any]:
    three = REPRESENTATIVE_COMPONENTS["three_controls"]
    configs = [
        ("S0_exact_null", False),
        ("S0_exact_null", True),
        ("S1_modest_positive", False),
        ("S1_modest_positive", True),
        ("S4_near_zero_run_positive", True),
        ("S6_near_zero_epoch_positive", True),
        ("S8_strong_drift_null", True),
        ("S8_strong_drift_positive", True),
    ]
    return {
        "schema_version": VALIDATION_SCHEMA,
        "repetitions": repetitions,
        "optimizer_strategy": "one_predeclared_lbfgs_reml_attempt_per_candidate",
        "candidate_promotion_automatic": False,
        "results": [
            aggregate_lmm_scenario(
                scenario, repetitions, three, heterogeneous=heterogeneous
            )
            for scenario, heterogeneous in configs
        ],
    }


def validation_identity() -> dict[str, Any]:
    return {
        "schema_version": VALIDATION_SCHEMA,
        "generator_id": GENERATOR_ID,
        "root_seed": ROOT_SEED,
        "child_seed_policy": "sha256(root,scope,scenario,repetition,component,heterogeneity) first_u64_le",
        "method_seed_policy": "append_method_identity_only_for_methods_requiring_randomness",
        "scenarios": {key: asdict(value) for key, value in SCENARIOS.items()},
        "representative_components": dict(REPRESENTATIVE_COMPONENTS),
        "python": platform.python_version(),
        "numpy": np.__version__,
        "scipy": scipy.__version__,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--scenario", choices=sorted(SCENARIOS))
    parser.add_argument("--repetitions", type=int, default=25)
    parser.add_argument("--component", default=REPRESENTATIVE_COMPONENTS["three_controls"])
    parser.add_argument("--model-aligned", action="store_true")
    parser.add_argument("--skip-wilcoxon", action="store_true")
    parser.add_argument("--six-family", action="store_true")
    parser.add_argument("--power-repetitions", type=int)
    parser.add_argument("--suite", choices=("primary", "lmm", "identity"))
    parser.add_argument("--stage2-repetitions", type=int, default=100)
    parser.add_argument("--stage3-repetitions", type=int, default=300)
    parser.add_argument("--holm-repetitions", type=int, default=200)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args(argv)
    if args.suite == "primary":
        result = primary_validation_suite(
            stage2_repetitions=args.stage2_repetitions,
            stage3_repetitions=args.stage3_repetitions,
            holm_repetitions=args.holm_repetitions,
        )
    elif args.suite == "lmm":
        result = lmm_diagnostic_suite(args.repetitions)
    elif args.suite == "identity":
        result = validation_identity()
    elif args.six_family:
        result = six_family_calibration(
            args.repetitions, power_repetitions=args.power_repetitions
        )
    else:
        result = aggregate_scenario(
            args.scenario or "S0_exact_null",
            args.repetitions,
            args.component,
            heterogeneous=not args.model_aligned,
            include_wilcoxon=not args.skip_wilcoxon,
        )
    payload = {"identity": validation_identity(), "result": result}
    encoded = json.dumps(payload, indent=2, sort_keys=True)
    if args.output:
        args.output.write_text(encoded + "\n", encoding="utf-8")
    else:
        print(encoded)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
