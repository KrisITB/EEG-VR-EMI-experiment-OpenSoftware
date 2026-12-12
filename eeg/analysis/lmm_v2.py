"""Frozen all-condition MixedLM implementation for Experiment 1 v0.9."""

from __future__ import annotations

import warnings

import numpy as np
import pandas as pd
from scipy import stats
from statsmodels.regression.mixed_linear_model import MixedLM, MixedLMParams, VCSpec
from statsmodels.tools.sm_exceptions import ConvergenceWarning

from .contracts import AnalysisError
from .scientific_policy import CONDITIONS, LMM_CODING_POLICY_ID


def _jsonable(value):
    """Return ``value`` with numpy arrays/scalars turned into plain Python
    values, recursing through dicts, lists and tuples. Values are unchanged."""
    if isinstance(value, np.ndarray):
        return value.tolist()
    if isinstance(value, np.generic):
        return value.item()
    if isinstance(value, dict):
        return {str(key): _jsonable(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(item) for item in value]
    return value


FIXED_EFFECT_NAMES = (
    "Intercept",
    "Stream[T.Wireless]",
    "Condition[T.80]",
    "Condition[T.90]",
    "Condition[T.120]",
    "Stream[T.Wireless]:Condition[T.80]",
    "Stream[T.Wireless]:Condition[T.90]",
    "Stream[T.Wireless]:Condition[T.120]",
    "TimeWithinRun_centered_min",
)

# the exploratory mixed model is fitted on ONE recording at a time
# so the Stream main effect and Stream x Condition terms do not exist.
RECORDING_FIXED_EFFECT_NAMES = (
    "Intercept",
    "Condition[T.80]",
    "Condition[T.90]",
    "Condition[T.120]",
    "TimeWithinRun_centered_min",
)
RECORDING_MODEL_SCHEMA = "experiment1_recording_condition_mixedlm.v1"

OPTIMIZER_POLICY = {
    "schema_version": "experiment1_lmm_bfgs_policy.v1",
    # `converged` in a saved fit concerns the optimiser only (its flag and the
    # absence of convergence warnings); acceptance is the named checks below.
    # maxiter and gtol are the only settings set explicitly; the rest are
    # statsmodels 0.14.6 defaults (norm=inf defines what gtol measures).
    # BFGS replaces L-BFGS. Only the settings BFGS actually uses are
    # listed (maxiter, gtol); ftol and maxls were ignored by L-BFGS and do not
    # exist for BFGS, so they are not recorded.
    "method": "bfgs",
    "reml": True,
    "maxiter": 1000,
    "gtol": 1e-7,
    "optimizer_attempt_count": 1,
    "fallback_allowed": False,
    "result_dependent_model_selection": False,
    "warning_policy": "any_convergence_warning_fails_model.v1",
    "relative_singularity_tolerance": 1e-8,
    "absolute_gradient_tolerance": 1e-5,
    "starting_parameters": {
        "fixed_effects": "zeros_profiled_by_mixedlm",
        "run_random_intercept_covariance": 1.0,
        "run_epoch_variance_component": 1.0,
    },
}


def fixed_design_row(
    *,
    stream: str,
    condition_hz: int,
    time_centered_min: float = 0.0,
) -> dict[str, float]:
    normalized_stream = str(stream).lower()
    condition = int(condition_hz)
    if normalized_stream not in {"sd", "wireless"} or condition not in CONDITIONS:
        raise AnalysisError(
            "lmm_design_level_invalid",
            "LMM design row uses an undeclared factor level",
        )
    wireless = float(normalized_stream == "wireless")
    row = {
        "Intercept": 1.0,
        "Stream[T.Wireless]": wireless,
        "Condition[T.80]": float(condition == 80),
        "Condition[T.90]": float(condition == 90),
        "Condition[T.120]": float(condition == 120),
        "Stream[T.Wireless]:Condition[T.80]": wireless
        * float(condition == 80),
        "Stream[T.Wireless]:Condition[T.90]": wireless
        * float(condition == 90),
        "Stream[T.Wireless]:Condition[T.120]": wireless
        * float(condition == 120),
        "TimeWithinRun_centered_min": float(time_centered_min),
    }
    return row


def _frame(rows: list[dict], recording: str | None = None) -> pd.DataFrame:
    required = {
        "Power_dB",
        "run_id",
        "run_epoch_id",
        "stream",
        "condition_hz",
        "TimeWithinRun_centered_min",
    }
    frame = pd.DataFrame(rows)
    if frame.empty or not required.issubset(frame):
        raise AnalysisError(
            "model_table_incomplete",
            "All-condition MixedLM observation table is incomplete",
        )
    if not np.isfinite(
        frame[["Power_dB", "TimeWithinRun_centered_min"]].to_numpy(dtype=float)
    ).all():
        raise AnalysisError(
            "model_table_nonfinite",
            "All-condition MixedLM observation table contains nonfinite values",
        )
    if recording is not None:
        frame = frame[frame["stream"].str.lower() == recording].reset_index(drop=True)
        if frame.empty:
            raise AnalysisError(
                "model_stream_levels_incomplete",
                f"No observations for the {recording} recording",
            )
    elif set(frame["stream"].str.lower()) != {"sd", "wireless"}:
        raise AnalysisError(
            "model_stream_levels_incomplete", "Both stream levels are required"
        )
    if set(frame["condition_hz"].astype(int)) != set(CONDITIONS):
        raise AnalysisError(
            "model_condition_levels_incomplete", "All four conditions are required"
        )
    if (
        frame["run_epoch_id"]
        .astype(str)
        .str.split(":epoch:")
        .str[0]
        .ne(frame["run_id"].astype(str))
        .any()
    ):
        raise AnalysisError(
            "nested_epoch_identity_invalid",
            "Run by Epoch identities must be globally unique and nested in Run",
        )
    if recording is not None and not bool(
        (frame.groupby("run_epoch_id", sort=False).size() == 1).all()
    ):
        # The per-recording model drops the Run:Epoch term because each physical
        # epoch contributes exactly one observation per recording.
        raise AnalysisError(
            "mixedlm_run_epoch_not_one_observation_per_recording",
            "Each run_epoch_id must appear exactly once within a recording",
        )
    if recording is None and not bool(
        (frame.groupby("run_epoch_id", sort=False).size() == 2).all()
    ):
        raise AnalysisError(
            "mixedlm_run_epoch_component_not_identifiable",
            "Every model-eligible physical epoch requires its paired streams",
        )
    return frame


def _design_matrix(
    frame: pd.DataFrame, names: tuple[str, ...] = FIXED_EFFECT_NAMES
) -> np.ndarray:
    rows = [
        fixed_design_row(
            stream=row.stream,
            condition_hz=int(row.condition_hz),
            time_centered_min=float(row.TimeWithinRun_centered_min),
        )
        for row in frame.itertuples(index=False)
    ]
    return np.asarray(
        [[row[name] for name in names] for row in rows],
        dtype=float,
    )


def fit_recording_condition_lmm(rows: list[dict], recording: str) -> dict:
    """Exploratory mixed model on one recording.

    Power_dB ~ Condition + TimeWithinRun_centered_min + (1 | Run). Each
    physical epoch has a single observation in one recording, so the
    Run:Epoch variance component of the two-recording model is not
    identifiable here and is not fitted. A fit that does not converge is
    returned as ``failed_closed`` with its reason and solver messages.
    """

    recording = str(recording).lower()
    if recording not in {"sd", "wireless"}:
        raise AnalysisError("lmm_design_level_invalid", "Unknown recording")
    try:
        result = fit_all_condition_lmm(rows, recording=recording)
    except AnalysisError as exc:
        result = {
            "status": "failed_closed",
            "reason_code": getattr(exc, "code", type(exc).__name__),
            "message": str(exc),
        }
    result["recording"] = recording
    return result


def fit_all_condition_lmm(rows: list[dict], *, recording: str | None = None) -> dict:
    frame = _frame(rows, recording)
    names = FIXED_EFFECT_NAMES if recording is None else RECORDING_FIXED_EFFECT_NAMES
    exog = _design_matrix(frame, names)
    design_specification = {
        "coding_policy_id": LMM_CODING_POLICY_ID,
        "fixed_effect_columns": list(names),
        "design_matrix_column_order": list(names),
        "stream_levels": ["sd", "wireless"] if recording is None else [recording],
        "stream_reference_level": "sd" if recording is None else recording,
        "condition_levels_hz": list(CONDITIONS),
        "condition_reference_hz": 72,
        "time_interactions_in_primary_model": False,
        "run_grouping_factor": "run_id",
        "run_random_intercept_design": "one_column_per_observation",
        "nested_variance_component": (
            "run_id:run_epoch_id" if recording is None else "not_identifiable_one_observation_per_epoch"
        ),
        "permutation_rows_are_clusters": False,
        "reverse_pair_blocks_are_clusters": False,
    }
    if np.linalg.matrix_rank(exog) != len(names):
        return {
            "status": "failed_closed",
            "reason_code": "mixedlm_fixed_design_singular",
            "design_specification": design_specification,
            "policy": OPTIMIZER_POLICY,
        }
    run_ids = sorted(frame["run_id"].astype(str).unique())
    if len(run_ids) < 2:
        return {
            "status": "failed_closed",
            "reason_code": "mixedlm_run_component_not_identifiable",
            "design_specification": design_specification,
            "policy": OPTIMIZER_POLICY,
        }

    vc_matrices = []
    vc_column_names = []
    run_epoch_columns = {}
    for run_id in ([] if recording is not None else run_ids):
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
        run_epoch_columns[run_id] = categories
    design_specification["run_epoch_columns_by_run"] = run_epoch_columns
    variance_components = (
        VCSpec(["RunEpoch"], [vc_column_names], [vc_matrices])
        if recording is None
        else None
    )
    model = MixedLM(
        frame["Power_dB"].to_numpy(dtype=float),
        exog,
        groups=frame["run_id"].astype(str).to_numpy(),
        exog_re=np.ones((len(frame), 1), dtype=float),
        exog_vc=variance_components,
    )
    model.exog_names[:] = list(names)
    start = MixedLMParams.from_components(
        fe_params=np.zeros(model.k_fe),
        cov_re=np.eye(model.k_re),
        vcomp=np.ones(model.k_vc) if recording is None else np.zeros(0),
    )
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        try:
            result = model.fit(
                start_params=start,
                reml=True,
                method=OPTIMIZER_POLICY["method"],
                maxiter=OPTIMIZER_POLICY["maxiter"],
                gtol=OPTIMIZER_POLICY["gtol"],
                full_output=True,
                disp=False,
            )
        except Exception as exc:
            return {
                "status": "failed_closed",
                "reason_code": "mixedlm_fit_exception",
                "message": str(exc),
                "design_specification": design_specification,
                "optimizer_attempt_count": 1,
                "policy": OPTIMIZER_POLICY,
            }
    convergence_warnings = [
        str(item.message)
        for item in caught
        if issubclass(item.category, ConvergenceWarning)
    ]
    history = result.hist or []
    gradient = (
        np.asarray(history[-1].get("gopt", []), dtype=float)
        if history
        else np.asarray([], dtype=float)
    )
    gradient_max = (
        float(np.max(np.abs(gradient))) if gradient.size else None
    )
    parameters = np.asarray(result.params, dtype=float)
    covariance = np.asarray(result.cov_params(), dtype=float)
    try:
        hessian, hessian_singular = model.hessian(result.params_object)
        hessian = np.asarray(hessian, dtype=float)
    except Exception:
        hessian, hessian_singular = np.empty((0, 0)), True
    scale = max(1.0, float(np.max(np.abs(parameters))))
    singular_tolerance = (
        OPTIMIZER_POLICY["relative_singularity_tolerance"] * scale
    )
    run_variance = float(result.cov_re[0, 0])
    run_epoch_variance = float(result.vcomp[0]) if recording is None else None
    log_likelihood = float(result.llf)
    optimizer_reported_converged = bool(result.converged)
    failure = None
    if not np.isfinite(log_likelihood):
        # a non-finite likelihood is its own named failure.
        failure = "mixedlm_nonfinite_log_likelihood"
    elif not optimizer_reported_converged or convergence_warnings:
        failure = "mixedlm_not_converged"
    elif not np.isfinite(parameters).all() or not np.isfinite(covariance).all():
        failure = "mixedlm_nonfinite_result"
    elif (
        gradient_max is None
        or gradient_max > OPTIMIZER_POLICY["absolute_gradient_tolerance"]
    ):
        failure = "mixedlm_gradient_invalid"
    elif (
        hessian_singular
        or not hessian.size
        or not np.isfinite(hessian).all()
    ):
        failure = "mixedlm_hessian_invalid"
    elif run_variance <= singular_tolerance:
        failure = "mixedlm_run_variance_singular"
    elif run_epoch_variance is not None and run_epoch_variance <= singular_tolerance:
        failure = "mixedlm_run_epoch_variance_singular"
    if failure:
        def _finite_or_none(value):
            return float(value) if np.isfinite(value) else None

        eigenvalues = []
        if hessian.size and np.isfinite(hessian).all():
            eigenvalues = np.linalg.eigvalsh(
                (hessian + hessian.T) / 2.0
            ).tolist()
        return {
            "status": "failed_closed",
            "reason_code": failure,
            "strict_acceptance_result": "rejected",
            "failed_acceptance_check": failure,
            # "converged" means the optimiser said so AND no convergence
            # warning was raised; the optimiser's own flag is kept separately.
            "converged": bool(
                optimizer_reported_converged and not convergence_warnings
            ),
            "optimizer_reported_converged": optimizer_reported_converged,
            "convergence_warnings": convergence_warnings,
            "gradient_max_abs": gradient_max,
            "singularity_tolerance": singular_tolerance,
            "run_variance": _finite_or_none(run_variance),
            "run_epoch_variance": (
                None if run_epoch_variance is None
                else _finite_or_none(run_epoch_variance)
            ),
            "residual_scale": _finite_or_none(result.scale),
            "log_likelihood": _finite_or_none(log_likelihood),
            "hessian_eigenvalues": eigenvalues,
            "design_specification": design_specification,
            "optimizer_attempt_count": 1,
            "policy": OPTIMIZER_POLICY,
        }
    fixed_count = len(names)
    fitted = np.asarray(result.fittedvalues, dtype=float)
    residuals = frame["Power_dB"].to_numpy(dtype=float) - fitted
    random_effects = {
        str(key): np.asarray(value, dtype=float).tolist()
        for key, value in result.random_effects.items()
    }
    return {
        "schema_version": (
            "experiment1_all_condition_mixedlm.v1"
            if recording is None
            else RECORDING_MODEL_SCHEMA
        ),
        "status": "complete",
        "strict_acceptance_result": "accepted",
        "converged": optimizer_reported_converged,
        "optimizer_reported_converged": optimizer_reported_converged,
        "finite_parameters_and_covariance": True,
        "hessian_finite_and_nonsingular": True,
        "model_policy_id": LMM_CODING_POLICY_ID,
        "fixed_effect_names": list(names),
        "coefficient_names": list(names),
        "parameter_names": list(names)
        + (["Run Var", "RunEpoch Var"] if recording is None else ["Run Var"]),
        "parameters": parameters.tolist(),
        "fixed_effect_covariance": covariance[
            :fixed_count, :fixed_count
        ].tolist(),
        "complete_parameter_covariance": covariance.tolist(),
        "fixed_effect_count": fixed_count,
        "run_variance": run_variance,
        "run_epoch_variance": run_epoch_variance,
        "residual_scale": float(result.scale),
        "log_likelihood": log_likelihood,
        "gradient_max_abs": gradient_max,
        "singularity_tolerance": singular_tolerance,
        "hessian_eigenvalues": np.linalg.eigvalsh(
            (hessian + hessian.T) / 2.0
        ).tolist(),
        # BFGS history items also carry ``allvecs`` (a list of arrays)
        # and ``Hinv`` (an array); every entry is kept, converted to plain
        # JSON values so the saved record can be written and re-read.
        "optimizer_history": [_jsonable(item) for item in history],
        "design_specification": design_specification,
        "optimizer_attempt_count": 1,
        "policy": OPTIMIZER_POLICY,
        "convergence_warnings": [],
        "observation_count": len(frame),
        "run_count": len(run_ids),
        "fitted_values_db": fitted.tolist(),
        "residuals_db": residuals.tolist(),
        "residual_observation_identities": [
            {
                "run_id": str(row.run_id),
                "run_epoch_id": str(row.run_epoch_id),
                "stream": str(row.stream),
                "condition_hz": int(row.condition_hz),
                "time_centered_min": float(
                    row.TimeWithinRun_centered_min
                ),
            }
            for row in frame.itertuples(index=False)
        ],
        "random_effects_by_run": random_effects,
    }


def design_contrast(
    model_result: dict,
    *,
    active_condition_hz: int,
    control_conditions_hz: list[int],
    stream: str,
    contrast_id: str,
) -> dict:
    if model_result.get("status") != "complete":
        return {
            "contrast_id": contrast_id,
            "status": "not_evaluable_model_failed",
            "direction": "greater",
        }
    if not control_conditions_hz:
        return {
            "contrast_id": contrast_id,
            "status": "not_uniquely_testable",
            "direction": "greater",
        }
    names = tuple(model_result.get("fixed_effect_names") or FIXED_EFFECT_NAMES)
    active_row = fixed_design_row(
        stream=stream, condition_hz=active_condition_hz
    )
    control_rows = [
        fixed_design_row(stream=stream, condition_hz=condition)
        for condition in control_conditions_hz
    ]
    mean_control = {
        name: float(np.mean([row[name] for row in control_rows]))
        for name in names
    }
    weights = {
        name: active_row[name] - mean_control[name]
        for name in names
    }
    vector = np.asarray(
        [weights[name] for name in names], dtype=float
    )
    parameters = np.asarray(
        model_result["parameters"][: len(names)], dtype=float
    )
    covariance = np.asarray(
        model_result["fixed_effect_covariance"], dtype=float
    )
    estimate = float(vector @ parameters)
    variance = float(vector @ covariance @ vector)
    if not np.isfinite(variance) or variance <= 0.0:
        return {
            "contrast_id": contrast_id,
            "status": "not_evaluable_covariance",
            "contrast_vector": vector.tolist(),
            "direction": "greater",
        }
    standard_error = float(np.sqrt(variance))
    z_value = estimate / standard_error
    return {
        "schema_version": "experiment1_named_lmm_contrast.v1",
        "contrast_id": contrast_id,
        "status": "complete",
        "coding_policy_id": LMM_CODING_POLICY_ID,
        "coefficient_names": list(names),
        "design_matrix_column_order": list(names),
        "active_condition_hz": int(active_condition_hz),
        "control_conditions_hz": [
            int(value) for value in control_conditions_hz
        ],
        "control_weights": [
            1.0 / len(control_conditions_hz)
            for _ in control_conditions_hz
        ],
        "stream": str(stream).lower(),
        "active_design_row": active_row,
        "control_design_rows": control_rows,
        "mean_control_design_row": mean_control,
        "contrast_weights_by_name": weights,
        "contrast_vector": vector.tolist(),
        "direction": "greater",
        "estimate_db": estimate,
        "standard_error_db": standard_error,
        "z_value": z_value,
        "p_value": float(stats.norm.sf(z_value)),
        "reference_distribution": "standard_normal_z",
        "covariance_source": "complete_mixedlm_fixed_effect_covariance",
    }
