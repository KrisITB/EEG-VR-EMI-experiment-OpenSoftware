"""Deterministic Run-level statistics for Experiment 1 v0.9."""

from __future__ import annotations

from collections import defaultdict

import numpy as np
from scipy import stats

from eeg.contracts.canonical_json import canonical_json_sha256
from eeg.run_count import pair_count, study_run_count, validate_run_count

from .contracts import AnalysisError
from .scientific_policy import (
    ANOVA_REFRESH_POLICY_ID,
    FRIEDMAN_POLICY_ID,
    HODGES_LEHMANN_POLICY_ID,
    PRIMARY_RUN_LEVEL_POLICY_ID,
    WILCOXON_POLICY_ID,
)


PRIMARY_COMPONENT_SCHEMA = "experiment1_run_level_primary_component.v1"

# Analysis bases. The labels are historical names, not counts: "24_run" means
# "one row per Run" for any planned Run count N; "reversal_pair_means" means one
# row per odd/even reversal pair (N/2 rows). The basis is always named by the
# caller, never inferred from a vector's length (a 12-Run campaign on the Run
# basis has 12 rows, exactly like the 24-Run pair means).
BASIS_RUN = "24_run"
BASIS_PAIRS = "reversal_pair_means"
ANALYSIS_BASES = (BASIS_RUN, BASIS_PAIRS)

INSUFFICIENT_RUN_COUNT = "insufficient_run_count"

# Smallest number of independent units (Runs or pairs) for which each procedure
# is computable / meaningful. Below it the procedure records ``not_evaluable``.
MINIMUM_UNITS = {
    "one_sample_t": 2,
    "wilcoxon_hodges_lehmann": 6,  # exact 95% HL interval is empty for n < 6
    "anova_greenhouse_geisser": 4,
    "friedman": 2,
    "leave_one_out": 3,
    "run_order_lag1": 4,  # with 3 pair means the linear-detrended residuals are always (1, -2, 1): lag-1 is fixed at -2/3
}


def basis_unit_count(analysis_basis: str, run_count: int | None = None) -> int:
    """Rows a vector on ``analysis_basis`` has for a planned Run count (default: the study count)."""

    count = validate_run_count(study_run_count() if run_count is None else run_count)
    if analysis_basis == BASIS_RUN:
        return count
    if analysis_basis == BASIS_PAIRS:
        return pair_count(count)
    raise AnalysisError("analysis_basis_invalid", f"unknown analysis basis {analysis_basis!r}")


def insufficient_units(procedure: str, n: int, **extra) -> dict | None:
    """An explicit ``not_evaluable`` record when ``n`` is below the procedure's minimum, else None."""

    minimum = MINIMUM_UNITS[procedure]
    if int(n) >= minimum:
        return None
    return {
        "status": "not_evaluable",
        "evaluable": False,
        "reason_code": INSUFFICIENT_RUN_COUNT,
        "procedure": procedure,
        "n": int(n),
        "minimum_n": minimum,
        "message": f"{procedure} needs at least {minimum} independent units; this analysis has {int(n)}",
        **extra,
    }


def run_level_one_sample_t(
    differences_db: np.ndarray,
    run_ids: list[str] | tuple[str, ...],
    *,
    required_n: int | None = None,
) -> dict:
    """One-sided one-sample t inference on independent Run contrasts.

    Exact equality, rather than a numerical tolerance, owns the three
    zero-variance limit states.  ``required_n`` is the unit count on the
    caller's basis (default: the study Run count, 24): N Runs, N/2 pairs, or
    one fewer for the explicitly labelled leave-one-out diagnostic.
    """

    if required_n is None:
        required_n = study_run_count()
    values = np.asarray(differences_db, dtype=float)
    identities = [str(value) for value in run_ids]
    if values.shape != (required_n,) or len(identities) != required_n:
        raise AnalysisError(
            "primary_run_count_invalid",
            f"Run-level inference requires exactly {required_n} Run differences",
        )
    if any(not value for value in identities):
        raise AnalysisError(
            "primary_run_identity_invalid",
            "Run-level inference requires nonempty Run identities",
        )
    if len(set(identities)) != required_n:
        raise AnalysisError(
            "primary_run_identity_duplicate",
            "Run-level inference requires distinct Run identities",
        )
    if not np.isfinite(values).all():
        raise AnalysisError(
            "primary_run_difference_nonfinite",
            "Run-level differences must all be finite",
        )

    too_small = insufficient_units(
        "one_sample_t", required_n,
        policy_id=PRIMARY_RUN_LEVEL_POLICY_ID, n_runs=required_n, run_ids=identities,
    )
    if too_small is not None:
        return too_small
    mean = float(np.mean(values))
    df = required_n - 1
    direction = "positive" if mean > 0.0 else "negative" if mean < 0.0 else "zero"
    base = {
        "schema_version": "experiment1_run_level_pathway_primary.v1",
        "policy_id": PRIMARY_RUN_LEVEL_POLICY_ID,
        "evaluable": True,
        "n_runs": required_n,
        "run_ids": identities,
        "differences_db": values.tolist(),
        "mean_difference_db": mean,
        "degrees_of_freedom": df,
        "alternative": "greater",
        "confidence_level": 0.95,
        "confidence_interval_kind": "ordinary_two_sided_t_mean_effect",
        "direction": direction,
        "zero_variance_rule": "exact_equality_continuous_t_limit.v1",
        "variance_floor_used": False,
        "epsilon_used": False,
    }
    if bool(np.all(values == values[0])):
        if mean > 0.0:
            status, p_value = "exact_zero_variance_positive", 0.0
        elif mean < 0.0:
            status, p_value = "exact_zero_variance_negative", 1.0
        else:
            status, p_value = "exact_zero_variance_null", 1.0
        return {
            **base,
            "status": status,
            "sample_sd_db": 0.0,
            "standard_error_db": 0.0,
            "t_statistic": None,
            "p_value": p_value,
            "confidence_interval_95_db": [mean, mean],
        }

    sample_sd = float(np.std(values, ddof=1))
    standard_error = sample_sd / float(np.sqrt(required_n))
    t_statistic = mean / standard_error
    critical = float(stats.t.ppf(0.975, df))
    return {
        **base,
        "status": "complete",
        "sample_sd_db": sample_sd,
        "standard_error_db": standard_error,
        "t_statistic": float(t_statistic),
        "p_value": float(stats.t.sf(t_statistic, df)),
        "confidence_interval_95_db": [
            float(mean - critical * standard_error),
            float(mean + critical * standard_error),
        ],
    }


TOST_SCHEMA = "experiment1_d179_tost_equivalence.v1"
TOST_BOUND_DB = 3.0
TOST_ALPHA = 0.05


def tost_equivalence(
    differences_db: np.ndarray,
    run_ids: list[str] | tuple[str, ...],
    *,
    required_n: int | None = None,
    bound_db: float = TOST_BOUND_DB,
    alpha: float = TOST_ALPHA,
) -> dict:
    """D-179 (item 4): two one-sided t tests against -bound and +bound on one Run-level contrast.

    Reuses :func:`run_level_one_sample_t` for the validation, mean, standard error and degrees of
    freedom, so the TOST is on exactly the same contrast and unit as the one-sided test beside it.
    ``p_value_lower`` tests H0: mean <= -bound; ``p_value_upper`` tests H0: mean >= +bound. The
    pair is significant ("equivalent") when both p values are at or below ``alpha``, which is the
    same as the two-sided 90% interval (for alpha 0.05) lying inside [-bound, +bound]. No
    multiplicity adjustment: equivalence is claimed test by test.

    Zero variance follows the same exact-equality limit as the one-sided test: a constant vector
    strictly inside the bounds gives both p values 0; on or outside a bound, that side's p is 1.
    With identical effects exactly on a bound (zero variance) the 90% interval lies on the closed
    bound but the p rule reports not equivalent; this is the only case where the two statements differ.
    """

    base_result = run_level_one_sample_t(differences_db, run_ids, required_n=required_n)
    lower_bound, upper_bound = -float(bound_db), float(bound_db)
    record = {
        "schema_version": TOST_SCHEMA,
        "decision": "D-179",
        "bounds_db": [lower_bound, upper_bound],
        "alpha": float(alpha),
        "confidence_level": 1.0 - 2.0 * float(alpha),
        "multiplicity_adjustment": "none_test_by_test",
        "alters_confirmatory_verdict": False,
    }
    if not base_result.get("evaluable"):
        return {
            **record,
            "status": "not_evaluable",
            "reason_code": base_result.get("reason_code"),
            "p_value_lower": None,
            "p_value_upper": None,
            "confidence_interval_90_db": None,
            "equivalent": None,
        }
    mean = float(base_result["mean_difference_db"])
    df = int(base_result["degrees_of_freedom"])
    standard_error = float(base_result["standard_error_db"])
    if standard_error == 0.0:
        p_lower = 0.0 if mean > lower_bound else 1.0
        p_upper = 0.0 if mean < upper_bound else 1.0
        interval = [mean, mean]
        status = "exact_zero_variance"
    else:
        p_lower = float(stats.t.sf((mean - lower_bound) / standard_error, df))
        p_upper = float(stats.t.cdf((mean - upper_bound) / standard_error, df))
        half = float(stats.t.ppf(1.0 - float(alpha), df)) * standard_error
        interval = [mean - half, mean + half]
        status = "complete"
    return {
        **record,
        "status": status,
        "n_units": int(base_result["n_runs"]),
        "degrees_of_freedom": df,
        "mean_difference_db": mean,
        "standard_error_db": standard_error,
        "p_value_lower": p_lower,
        "p_value_upper": p_upper,
        "confidence_interval_90_db": [float(interval[0]), float(interval[1])],
        "equivalent": bool(max(p_lower, p_upper) <= float(alpha)),
    }


def holm_adjust(
    raw_p_values: dict[str, float],
    *,
    family_id: str,
    alpha: float = 0.05,
) -> dict:
    if not raw_p_values:
        return {
            "schema_version": "experiment1_holm_family.v1",
            "family_id": family_id,
            "status": "not_evaluable_no_eligible_tests",
            "raw_p_values": {},
        }
    values = {str(key): float(value) for key, value in raw_p_values.items()}
    if any(not np.isfinite(value) or not 0.0 <= value <= 1.0 for value in values.values()):
        raise AnalysisError(
            "holm_input_invalid", "Holm inputs must be finite probabilities"
        )
    ordered = sorted(values, key=lambda key: (values[key], key))
    count = len(ordered)
    running = 0.0
    adjusted = {}
    steps = []
    for position, key in enumerate(ordered):
        multiplier = count - position
        candidate = min(1.0, multiplier * values[key])
        running = max(running, candidate)
        adjusted[key] = running
        steps.append(
            {
                "position": position + 1,
                "test_id": key,
                "raw_p_value": values[key],
                "multiplier": multiplier,
                "adjusted_p_value": running,
            }
        )
    return {
        "schema_version": "experiment1_holm_family.v1",
        "family_id": family_id,
        "status": "complete",
        "method": "holm_step_down",
        "alpha": alpha,
        "tie_order": "raw_p_then_test_id",
        "ordered_test_ids": ordered,
        "raw_p_values": values,
        "adjusted_p_values": adjusted,
        "rejected": {key: adjusted[key] <= alpha for key in values},
        "steps": steps,
    }


def greenhouse_geisser_epsilon(values: np.ndarray) -> float:
    data = np.asarray(values, dtype=float)
    if data.ndim != 2 or data.shape[1] != 4 or data.shape[0] < 2:
        raise AnalysisError(
            "greenhouse_geisser_input_invalid",
            "Greenhouse-Geisser epsilon requires Run by four-condition input",
        )
    if not np.isfinite(data).all():
        raise AnalysisError(
            "greenhouse_geisser_input_nonfinite",
            "Greenhouse-Geisser input must be finite",
        )
    covariance = np.cov(data, rowvar=False, ddof=1)
    centering = np.eye(4) - np.ones((4, 4)) / 4.0
    projected = centering @ covariance @ centering
    numerator = float(np.trace(projected) ** 2)
    denominator = float(3.0 * np.trace(projected @ projected))
    if denominator <= 0.0:
        return 1.0
    return float(np.clip(numerator / denominator, 1.0 / 3.0, 1.0))


def _effect(
    *,
    name: str,
    ss_effect: float,
    df_effect: int,
    ss_error: float,
    df_error: int,
    ss_subject: float,
    epsilon: float,
) -> dict:
    if ss_error <= 0.0:
        raise AnalysisError("anova_zero_error", f"{name} has nonpositive error")
    f_value = (ss_effect / df_effect) / (ss_error / df_error)
    corrected_df = [epsilon * df_effect, epsilon * df_error]
    return {
        "effect": name,
        "sum_squares": ss_effect,
        "error_sum_squares": ss_error,
        "degrees_of_freedom": [df_effect, df_error],
        "f_value": float(f_value),
        "p_value_uncorrected": float(stats.f.sf(f_value, df_effect, df_error)),
        "greenhouse_geisser_epsilon": epsilon,
        "corrected_degrees_of_freedom": corrected_df,
        "p_value_greenhouse_geisser": float(
            stats.f.sf(f_value, corrected_df[0], corrected_df[1])
        ),
        "partial_eta_squared": float(ss_effect / (ss_effect + ss_error)),
        "generalized_eta_squared": float(
            ss_effect / (ss_effect + ss_error + ss_subject)
        ),
        "generalized_eta_formula": (
            "SS_effect/(SS_effect+SS_effect_error+SS_Run)"
        ),
    }


def _unit_basis(
    data: np.ndarray, analysis_basis: str | None, code: str, run_count: int | None
) -> tuple[int, str, str]:
    """Rows are the N Runs or the N/2 reversal-pair means -- as the caller names.

    The basis is explicit (default: the Run basis); the row count is checked
    against that basis and the planned Run count, never used to choose it.
    """

    n = int(data.shape[0])
    basis = BASIS_RUN if analysis_basis is None else analysis_basis
    if basis not in ANALYSIS_BASES:
        raise AnalysisError(code, f"unknown analysis basis {basis!r}")
    try:
        expected = basis_unit_count(basis, run_count)
    except ValueError as exc:
        raise AnalysisError(code, str(exc)) from exc
    if n != expected:
        raise AnalysisError(
            code,
            f"input must have {expected} rows on basis {basis} by four conditions (got {n})",
        )
    return n, basis, ("reversal_pair_mean" if basis == BASIS_PAIRS else "Run")


def repeated_measures_anova_refresh(
    values_db: np.ndarray,
    *,
    analysis_basis: str | None = None,
    run_count: int | None = None,
) -> dict:
    """One-way repeated-measures ANOVA on one recording (refresh-rate factor only).

    the Stream and Stream x Condition terms of the retired 2 x 4
    design are gone (the supporting difference of differences answers that
    question). Input is Run by four refresh conditions for ONE recording.
    """

    data = np.asarray(values_db, dtype=float)
    if data.ndim != 2 or data.shape[1] != 4 or not np.isfinite(data).all():
        raise AnalysisError(
            "anova_input_invalid", "ANOVA requires finite N by 4 (Runs) or N/2 by 4 (pairs) input"
        )
    n, analysis_basis, unit = _unit_basis(data, analysis_basis, "anova_input_invalid", run_count)
    too_small = insufficient_units(
        "anova_greenhouse_geisser", n,
        policy_id=ANOVA_REFRESH_POLICY_ID, analysis_basis=analysis_basis,
        repeated_unit=unit, n_units=n,
    )
    if too_small is not None:
        return too_small
    condition_count = 4
    grand = float(np.mean(data))
    run_mean = np.mean(data, axis=1)
    ss_total = float(np.sum((data - grand) ** 2))
    ss_run = float(condition_count * np.sum((run_mean - grand) ** 2))
    # P12: centre within each Run first; condition and error sums of squares
    # then come from small comparable numbers (no cancelling total - run - condition).
    run_centred = data - run_mean[:, None]
    centred_condition_mean = np.mean(run_centred, axis=0)
    ss_condition = float(n * np.sum(centred_condition_mean**2))
    ss_error = float(
        np.sum((run_centred - centred_condition_mean[None, :]) ** 2)
    )
    return {
        "schema_version": "experiment1_rm_anova_refresh_result.v1",
        "policy_id": ANOVA_REFRESH_POLICY_ID,
        "status": "complete",
        "input_shape": list(data.shape),
        "condition_order_hz": [72, 80, 90, 120],
        "repeated_unit": unit,
        "n_units": n,
        "analysis_basis": analysis_basis,
        "sum_squares_decomposition": {
            "total": ss_total,
            "run": ss_run,
            "condition": ss_condition,
            "run_condition": ss_error,
        },
        "effects": {
            "condition": _effect(
                name="Condition",
                ss_effect=ss_condition,
                df_effect=3,
                ss_error=ss_error,
                df_error=3 * (n - 1),
                ss_subject=ss_run,
                epsilon=greenhouse_geisser_epsilon(data),
            ),
        },
        "planned_contrasts_conditional_on_omnibus": False,
    }


def _ranked_nonzero(values: np.ndarray) -> tuple[np.ndarray, np.ndarray, int]:
    absolute = np.abs(values)
    ranks = stats.rankdata(absolute, method="average")
    nonzero = values != 0.0
    scaled = np.rint(ranks[nonzero] * 2.0).astype(np.int64)
    if not np.allclose(scaled / 2.0, ranks[nonzero], rtol=0.0, atol=1e-12):
        raise AnalysisError("signed_rank_scale_invalid", "Rank scale is not exact")
    return ranks, scaled, 2


def _subset_sum_counts(weights: np.ndarray) -> dict[int, int]:
    counts: dict[int, int] = {0: 1}
    for weight in weights.tolist():
        updated = defaultdict(int, counts)
        for total, count in counts.items():
            updated[total + int(weight)] += count
        counts = dict(updated)
    return counts


def exact_signed_rank(
    differences: np.ndarray,
    *,
    alternative: str,
    required_n: int | None = None,
) -> dict:
    if required_n is None:
        required_n = study_run_count()
    values = np.asarray(differences, dtype=float)
    if values.shape != (required_n,) or not np.isfinite(values).all():
        raise AnalysisError(
            "wilcoxon_input_invalid",
            f"Signed-rank input must contain exactly {required_n} finite "
            "independent-unit differences",
        )
    ranks, scaled_ranks, scale = _ranked_nonzero(values)
    positive = values > 0.0
    negative = values < 0.0
    observed_scaled = int(np.rint(np.sum(ranks[positive]) * scale))
    counts = _subset_sum_counts(scaled_ranks)
    total_assignments = 2 ** int(np.count_nonzero(values))
    upper = sum(count for total, count in counts.items() if total >= observed_scaled)
    lower = sum(count for total, count in counts.items() if total <= observed_scaled)
    if alternative == "greater":
        p_value = upper / total_assignments
    elif alternative == "two-sided":
        p_value = min(1.0, 2.0 * min(upper, lower) / total_assignments)
    else:
        raise ValueError("Signed-rank alternative must be greater or two-sided")
    positive_rank = float(np.sum(ranks[positive]))
    negative_rank = float(np.sum(ranks[negative]))
    denominator = positive_rank + negative_rank
    return {
        "statistic": positive_rank,
        "statistic_scaled": observed_scaled,
        "p_value": float(p_value),
        "alternative": alternative,
        "zero_method": "pratt",
        "tie_method": "average_ranks",
        "rank_scale": scale,
        "ranks": ranks.tolist(),
        "scaled_nonzero_ranks": scaled_ranks.tolist(),
        "positive_count": int(np.count_nonzero(positive)),
        "negative_count": int(np.count_nonzero(negative)),
        "zero_count": int(np.count_nonzero(values == 0.0)),
        "positive_rank_sum": positive_rank,
        "negative_rank_sum": negative_rank,
        "rank_biserial": float(
            (positive_rank - negative_rank) / denominator
        )
        if denominator
        else 0.0,
        "all_zero": bool(not denominator),
        "conditional_assignment_count": total_assignments,
        "dynamic_programming_support": {
            str(total): count for total, count in sorted(counts.items())
        },
    }


def wilcoxon_hodges_lehmann(
    differences_db: np.ndarray, *, required_n: int | None = None
) -> dict:
    """Exact Wilcoxon/Hodges-Lehmann on 24 Run contrasts, or (Lane C) on the
    12 reversal-pair means when the primary test switched to that basis."""

    values = np.asarray(differences_db, dtype=float)
    if required_n is None:
        # Legacy default only (callers pass ``required_n`` explicitly): the
        # two independent-unit counts of the 24-Run study.
        required_n = int(values.shape[0]) if values.shape in {(12,), (24,)} else 24
    if values.shape == (required_n,):
        too_small = insufficient_units(
            "wilcoxon_hodges_lehmann", required_n,
            policy_id=WILCOXON_POLICY_ID,
            hodges_lehmann_policy_id=HODGES_LEHMANN_POLICY_ID,
            differences_db=values.tolist(),
        )
        if too_small is not None:
            return too_small
    primary = exact_signed_rank(values, alternative="greater", required_n=required_n)
    walsh = np.sort(
        np.asarray(
            [
                (values[left] + values[right]) / 2.0
                for left in range(required_n)
                for right in range(left, required_n)
            ],
            dtype=float,
        )
    )
    estimate = float(np.median(walsh))
    # Classical exact interval [W_(c+1), W_(M-c)] of the sorted Walsh averages
    # (M = n(n+1)/2), c = largest integer with P(T+ <= c) <= alpha/2 under the
    # exact untied signed-rank null (S10; the earlier test-inversion at Walsh
    # averages was one average too narrow because testing at a Walsh average
    # creates a Pratt zero).
    null_counts = _subset_sum_counts(np.arange(1, required_n + 1))
    null_total = 2**required_n
    walsh_count = len(walsh)
    cumulative = 0
    critical = -1
    for total in range(walsh_count + 1):
        cumulative += null_counts.get(total, 0)
        if 2 * cumulative <= 0.05 * null_total:
            critical = total
        else:
            break
    if critical < 0 or critical >= walsh_count - critical:
        raise AnalysisError(
            "hodges_lehmann_interval_empty",
            "Exact signed-rank null yields no classical confidence interval",
        )
    lower_index = int(critical)
    upper_index = int(walsh_count - 1 - critical)
    lower, upper = float(walsh[lower_index]), float(walsh[upper_index])
    return {
        "schema_version": "experiment1_wilcoxon_hodges_lehmann.v2",
        "policy_id": WILCOXON_POLICY_ID,
        "hodges_lehmann_policy_id": HODGES_LEHMANN_POLICY_ID,
        "status": "complete",
        "n": required_n,
        "differences_db": values.tolist(),
        **primary,
        "hodges_lehmann_pseudomedian_db": estimate,
        "confidence_level": 0.95,
        "confidence_interval_db": [lower, upper],
        "interval_indices_zero_based": [lower_index, upper_index],
        "walsh_average_count": len(walsh),
        "walsh_averages_db": walsh.tolist(),
        "walsh_averages_digest": canonical_json_sha256(walsh.tolist()),
        "interval_method": "classical_exact_signed_rank_walsh_order_statistic",
        "interval_critical_count": lower_index,
        "algorithm_identity": (
            "pratt_average_rank_scaled_integer_subset_sum_dp_and_"
            "classical_exact_walsh_order_statistic_interval.v2"
        ),
    }


def friedman_four_condition(
    values_db: np.ndarray,
    *,
    analysis_basis: str | None = None,
    run_count: int | None = None,
) -> dict:
    data = np.asarray(values_db, dtype=float)
    if data.ndim != 2 or data.shape[1] != 4 or not np.isfinite(data).all():
        raise AnalysisError(
            "friedman_input_invalid",
            "Friedman input must be finite N by 4 (Runs) or N/2 by 4 (pairs) data",
        )
    n, analysis_basis, unit = _unit_basis(data, analysis_basis, "friedman_input_invalid", run_count)
    planned = validate_run_count(study_run_count() if run_count is None else run_count)
    too_small = insufficient_units(
        "friedman", n, policy_id=FRIEDMAN_POLICY_ID, analysis_basis=analysis_basis,
        repeated_unit=unit, n_units=n, n_runs=planned,
    )
    if too_small is not None:
        return too_small
    result = stats.friedmanchisquare(*(data[:, index] for index in range(4)))
    return {
        "schema_version": "experiment1_friedman_result.v1",
        "policy_id": FRIEDMAN_POLICY_ID,
        "status": "complete",
        "n_runs": planned,
        "n_units": n,
        "analysis_basis": analysis_basis,
        "repeated_unit": unit,
        "condition_order_hz": [72, 80, 90, 120],
        "statistic": float(result.statistic),
        "degrees_of_freedom": 3,
        "p_value": float(result.pvalue),
        "tie_handling": "scipy_rankdata_average_with_standard_tie_correction",
        "post_hoc_all_pairs_performed": False,
        "omnibus_used_as_gatekeeper": False,
    }
