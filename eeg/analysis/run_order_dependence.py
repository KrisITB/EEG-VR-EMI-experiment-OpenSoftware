"""run-order dependence check with preregistered pair-mean fallback.

Recorded decision (operator, /19; PM4 §4
``coordination/knowledge/specialists/devops-pm/PM4_STATE_2026-09-19.md``)
"Run-order dependence check with preregistered fallback: trend + lag-1
autocorrelation of the 24 detrended Run contrasts per component/path;
thresholds proposed 0.05 / 0.3 (set in v0.12 by the researcher); fallback =
12 reversal-pair means (df 11), same test/conjunction/Holm. Reported for
every component with Run-order panels." The four follow-up answers the
researcher gave the same day (PM4 §4) are implemented here exactly:

    (a) [Superseded, below.] The WHOLE component moves to
        pair means on BOTH paths -- never one path on 24-Run and the
        other on pair-mean.
    (b) An unevaluable trend or lag-1 check counts as TRIPPED (the
        conservative direction: fail toward the fallback, never toward
        keeping the 24-Run basis on an unevaluable check).
    (c) Between-pair dependence is acknowledged as a limitation; lag-1
        autocorrelation is ALSO computed and reported at the pair level
        (on the 12 pair means), regardless of which basis the component
        ends up using.
    (d) The epoch-level mixed model stays exploratory-only -- this module
        computes nothing about it and never treats it as a fallback path;
        see ``eeg.reports.primary_results_text`` for the fenced,
        impossible-to-miss statement of that status in the rendered report.

amendment (operator
part 2 (a)) the confirmatory decision rule is no longer
"both rails must agree" -- the SD rail (250 sps, direct from the converter)
is the sole confirmatory/primary path; the wireless rail (125 sps,
Daisy-averaged) is computed and reported beside it but never gates a
decision (rationale: the wireless rail cannot resolve 120 Hz, so the old
both-paths rule let the instrument, not the effect, decide that component).
This changes gating answer (a) above accordingly: it is no longer "either
path tripping moves the whole component to the fallback on both paths" --
it is now "the confirmatory (SD) path tripping moves the whole component to
the fallback on both paths; the wireless path's own trend/lag-1 outcome is
still always computed and reported (this module's existing per-path and
pair-level machinery is unchanged), but it is non-gating, exactly mirroring
its own primary-rail change." ``component_dependence_outcome`` below
takes an explicit ``confirmatory_rail`` parameter (default ``"sd"``) so this
is a named, overridable configuration value, never a bare literal.

One analysis basis per component, decided by the SD-card rail only.
The SD rail's outcome sets the component's basis (24 Runs or 12
reversal-pair means) and that ONE basis is used for BOTH the SD result and
the wireless result reported beside it. The wireless rail's own dependence
statistics are still computed and printed, but never change the basis. The
code applying this is ``scientific_service._compute_component_statistics``
(``use_pair_means`` is applied to every stream in ``STREAMS``).

(operator; amends) a recording's
tests switch from the 24 Runs to the 12 reversal-pair means only when that
recording's run-order check shows a POSITIVE lag-1 correlation above the
predefined threshold (r1 > +0.3) or a significant trend.
A negative correlation no longer triggers the switch (it makes the 24-Run
test conservative; switching on it inflated false positives to 5.3-6.0% per
family). Both statistics are still computed and reported; an unevaluable
check still counts as tripped (answer (b)). ``lag1_direction="absolute"``
reproduces the |r1| rule for comparison only; no analysis uses it.

(operator) supersedes the card-only
basis: every test uses the 12 reversal-pair means when THAT recording's own
run-order check trips, and the 24 Runs otherwise. ``component_dependence_
outcome`` therefore also returns ``analysis_basis_by_recording`` (the
basis of each recording, the one the v4 analysis uses); the legacy
``analysis_basis`` field is kept as the SD card's own basis (which equals its
basis) for readers of the old per-component layout.

This module is pure computation over already-saved Run-level contrasts
(the 24 "active minus control" decibel differences per component and path
that :mod:`eeg.analysis.scientific_stats` already builds the primary
one-sample-t result). It does not read or write any file; the caller
(:mod:`eeg.analysis.scientific_service`) is responsible for persisting one
run-order panel JSON document per component.
"""

from __future__ import annotations

import warnings

import numpy as np
from scipy import stats as scipy_stats

from .contracts import AnalysisError
from eeg.run_count import pair_count, validate_run_count


# ---------------------------------------------------------------------------
# CONFIG PARAMETERS -- PREREGISTERED IN v1.0
#
# records the *procedure* (trend + lag-1 autocorrelation check with a
# preregistered pair-mean fallback) as a decided method. The two numeric
# thresholds below were recorded in that decision as "proposed" (PM4 section 4:
# "thresholds proposed 0.05 / 0.3 (set in v0.12 by the researcher)"); the
# methodology, preregistration v1.0, settles them. They are named
# configuration parameters, not bare magic numbers in the analysis logic below,
# and every result that uses them carries `"status": "preregistered_v1_0"`
# under its thresholds so a reader of a saved artifact can see which authority
# settles the numeric cut. Changing either value is a methodology decision
# (CLAUDE.md section 2 rule 2) for the operator, never a code change
# made on inference from observed data.
# ---------------------------------------------------------------------------
D36_TREND_P_THRESHOLD_PROPOSED_UNTIL_V0_12: float = 0.05
D36_LAG1_R_THRESHOLD_PROPOSED_UNTIL_V0_12: float = 0.3
# Label only, renamed from "proposed_until_v0_12";
# no value changed. The constant names keep "PROPOSED_UNTIL_V0_12" so importers
# do not break.
D36_THRESHOLDS_STATUS = "preregistered_v1_0"

# only a POSITIVE lag-1 correlation above the threshold trips.
D81_LAG1_DIRECTION = "positive"
LAG1_DIRECTIONS = ("positive", "absolute")

# changed the policy's content (basis rule), and
#  changed the trip rule (positive lag-1 only), so the id is
# bumped each time; earlier ids are kept in the history so saved artifacts
# made under them remain recognisable (their digests were computed under
# those ids).
D36_POLICY_ID_HISTORY = (
    "experiment1_run_order_dependence_check.v1_proposed",
    "experiment1_run_order_dependence_check.v2_d78_proposed",
    "experiment1_run_order_dependence_check.v3_d81",
)
D36_POLICY_ID = D36_POLICY_ID_HISTORY[-1]
D36_REQUIRED_RUN_COUNT = 24
D36_REQUIRED_PAIR_COUNT = 12
D36_PAIR_DEGREES_OF_FREEDOM = 11

RUN_ORDER_DEPENDENCE_SCHEMA = "experiment1_run_order_dependence_check.v3"
RUN_ORDER_PANEL_SCHEMA = "experiment1_run_order_dependence_panel.v2"

BASIS_TWENTY_FOUR_RUN = "24_run"
BASIS_REVERSAL_PAIR_MEANS = "reversal_pair_means"

# the SD rail is the sole confirmatory path, so it is also the sole
# rail whose trip status gates the analysis basis. Named configuration
# never a bare literal in the gating logic below.
D36_CONFIRMATORY_RAIL = "sd"


def run_order_dependence_policy(run_count: int | None = None) -> dict:
    """Provenance-facing description of the config, thresholds included.

    ``run_count``: the planned Run count of the saved analysis (PM pm162, S3); the required
    Runs, pairs and pair degrees of freedom follow it. ``None`` (or 24) gives the 24-Run values,
    byte-identical to before.
    """

    if run_count is None:
        runs, pairs = D36_REQUIRED_RUN_COUNT, D36_REQUIRED_PAIR_COUNT
    else:
        runs = validate_run_count(run_count)
        pairs = pair_count(runs)
    return {
        "schema_version": "experiment1_run_order_dependence_policy.v4",
        "policy_id": D36_POLICY_ID,
        "decision": "D-36",
        "decided_by": "human_researcher",
        "decision_date": "2026-09-18",
        "answers_recorded_date": "2026-09-19",
        "amended_by": ["D-42", "D-78", "D-81"],
        "amendment_date": "2026-10-29",
        "procedure": "trend_p_value_and_detrended_lag1_autocorrelation",
        "trip_rule": "positive_lag1_above_threshold_or_trend_p_below_threshold",
        "trip_rule_decision": "D-81 (2026-10-29): a negative lag-1 correlation no longer trips",
        "both_statistics_always_reported": True,
        "legacy_sd_view": {"confirmatory_rail": D36_CONFIRMATORY_RAIL},
        "required_run_count": runs,
        "required_pair_count": pairs,
        "pair_degrees_of_freedom": pairs - 1,
        "thresholds": {
            "trend_p_value": D36_TREND_P_THRESHOLD_PROPOSED_UNTIL_V0_12,
            "lag1_autocorrelation_positive": (
                D36_LAG1_R_THRESHOLD_PROPOSED_UNTIL_V0_12
            ),
            "lag1_direction": D81_LAG1_DIRECTION,
            "status": D36_THRESHOLDS_STATUS,
        },
        "fallback": "twelve_reversal_pair_means_same_test_conjunction_holm",
        # gating is now the confirmatory (SD) rail only. The
        # non-confirmatory (wireless) rail's trend/lag-1 outcome is still
        # always computed and reported, but never gates the basis.
        "whole_component_both_paths_on_confirmatory_rail_trip": False,
        "non_confirmatory_rail_reported_non_gating": False,
        "basis_rule": "d78_each_recordings_own_check",
        "basis_rule_decision": "D-78 (2026-10-29), supersedes D-53",
        "unevaluable_counts_as_tripped": True,
        "pair_level_lag1_always_reported": True,
        "mixed_model_role": "exploratory_only_never_the_fallback",
    }


def _ols_trend(values: np.ndarray) -> dict:
    """OLS regression of ``values`` on Run order 0..n-1; slope != 0 test."""

    n = int(values.shape[0])
    if n < 3 or not np.isfinite(values).all():
        return {"status": "not_evaluable", "reason_code": "insufficient_or_nonfinite"}
    order = np.arange(n, dtype=float)
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        regression = scipy_stats.linregress(order, values)
    slope = float(regression.slope)
    p_value = float(regression.pvalue)
    if not np.isfinite(slope) or not np.isfinite(p_value):
        return {"status": "not_evaluable", "reason_code": "degenerate_regression"}
    return {
        "status": "complete",
        "slope_db_per_run": slope,
        "intercept_db": float(regression.intercept),
        "r_value": float(regression.rvalue),
        "p_value": p_value,
    }


def _detrended_residuals(values: np.ndarray, trend: dict) -> np.ndarray | None:
    if trend["status"] != "complete":
        return None
    n = values.shape[0]
    order = np.arange(n, dtype=float)
    fitted = trend["slope_db_per_run"] * order + trend["intercept_db"]
    return values - fitted


def _lag1_autocorrelation(residuals: np.ndarray | None) -> dict:
    """Pearson correlation between residuals[:-1] and residuals[1:].

    (documentation only) this is the
    Pearson-of-shifted-residuals form of lag-1 autocorrelation (``r`` is
    ``scipy.stats.pearsonr(residuals[:-1], residuals[1:])[0]``), not the
    normalized-autocovariance/ACF form (``statsmodels.tsa.acf``-style,
    dividing by the full-sample variance rather than by the two shifted
    subsamples' own standard deviations). The two forms agree closely for a
    long series but can diverge slightly for the short (24-Run, 12-pair)
    series uses; recording which form is in effect here is not a
    threshold or logic change.
    """

    if residuals is None or residuals.shape[0] < 3:
        return {"status": "not_evaluable", "reason_code": "insufficient_or_undetrended"}
    if not np.isfinite(residuals).all():
        return {"status": "not_evaluable", "reason_code": "nonfinite_residuals"}
    lagged, current = residuals[:-1], residuals[1:]
    if float(np.std(lagged)) == 0.0 or float(np.std(current)) == 0.0:
        return {"status": "not_evaluable", "reason_code": "zero_variance_residuals"}
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        r_value, p_value = scipy_stats.pearsonr(lagged, current)
    if not np.isfinite(r_value):
        return {"status": "not_evaluable", "reason_code": "degenerate_correlation"}
    return {"status": "complete", "r": float(r_value), "p_value": float(p_value)}


def reversal_pair_means(values_24: np.ndarray) -> np.ndarray:
    """Twelve immediate odd/even reversal-pair means, in chronological order.

    The design (``eeg.reports.scientific_report`` "design" section) fixes
    the pairing structure: the 24 accepted Runs are 12 immediate odd/even
    reversal pairs -- Run 1 with Run 2, Run 3 with Run 4, and so on. This is
    a property of the preregistered protocol, not something inferred from
    data, so pairing is always "consecutive pairs of the chronologically
    ordered 24-Run vector", never looked up from a per-run label.
    """

    values = np.asarray(values_24, dtype=float)
    try:
        pairs = pair_count(int(values.shape[0])) if values.ndim == 1 else None
    except ValueError:
        pairs = None
    if pairs is None:
        raise AnalysisError(
            "run_order_dependence_input_invalid",
            "Reversal-pair means require a one-dimensional vector of an even number "
            f"(at least 2) of Run values (the study plans {D36_REQUIRED_RUN_COUNT})",
        )
    return values.reshape(pairs, 2).mean(axis=1)


def max_detrended_lag1_r(n: int) -> float:
    """The largest lag-1 correlation the check can produce for ``n`` detrended values.

    ``cos(2 pi / (n - 1))``: matches a numerical maximisation of the check's own statistic for
    n = 3..7 (-1, -0.5, 0, 0.309, 0.5); the note below depends on it only for n <= 5, where the
    bound is at or below 0 and so cannot exceed +0.3. Descriptive only:
    it decides when the run-order panel says a trigger cannot fire (PM pm162, Q2/S4); it is
    never used by the check itself.
    """

    return float(np.cos(2.0 * np.pi / (int(n) - 1)))


def trigger_limit_note(
    n: int,
    lag1_r_threshold: float = D36_LAG1_R_THRESHOLD_PROPOSED_UNTIL_V0_12,
    lag1_direction: str = D81_LAG1_DIRECTION,
) -> str | None:
    """A plain note when one of the two triggers cannot fire for ``n`` values (else ``None``).

    No new rule: an unevaluable check still counts as tripped (answer (b)).
    """

    if n < 3:
        return (
            f"At {n} Runs neither trigger can be evaluated (a trend needs at least 3 values); an "
            "unevaluable check counts as tripped, so this recording is tested on the reversal-pair means."
        )
    largest = max_detrended_lag1_r(n)
    if lag1_direction == "positive" and largest <= lag1_r_threshold:
        return (
            f"At {n} Runs the lag-1 trigger cannot fire: the largest lag-1 correlation possible for "
            f"{n} detrended values is {largest:+.2f}, not above {lag1_r_threshold:+.1f}; only the trend "
            "trigger (or an unevaluable check, which counts as tripped) can switch this recording to "
            "the reversal-pair means."
        )
    return None


def path_dependence_check(
    values_24,
    *,
    trend_p_threshold: float = D36_TREND_P_THRESHOLD_PROPOSED_UNTIL_V0_12,
    lag1_r_threshold: float = D36_LAG1_R_THRESHOLD_PROPOSED_UNTIL_V0_12,
    lag1_direction: str = D81_LAG1_DIRECTION,
) -> dict:
    """Single-path check: trend + lag-1 autocorrelation of detrended values.

    Returns a dict always carrying ``tripped`` (bool) and ``status``; an
    unevaluable trend or lag-1 result counts as tripped (answer (b)).

    (documentation only) the boundary conventions
    below are strict, so a value exactly on the threshold does NOT trip --
    ``trend["p_value"] < trend_p_threshold`` (``p == 0.05`` does not trip;
    only ``p < 0.05`` does) and, ``lag1["r"] > lag1_r_threshold``
    (``r == 0.3`` does not trip; only ``r > +0.3`` does; a negative ``r`` never
    trips). ``lag1_direction="absolute"`` restores the pre-
    ``abs(r) > threshold`` comparison for method comparisons only.
    """

    if lag1_direction not in LAG1_DIRECTIONS:
        raise AnalysisError(
            "run_order_dependence_lag1_direction_invalid",
            f"lag1_direction must be one of {LAG1_DIRECTIONS}, not {lag1_direction!r}",
        )
    values = np.asarray(values_24, dtype=float)
    n = int(values.shape[0])
    trend = _ols_trend(values) if n >= 3 else {
        "status": "not_evaluable", "reason_code": "insufficient_run_count",
    }
    residuals = _detrended_residuals(values, trend)
    lag1 = _lag1_autocorrelation(residuals)

    trend_tripped = (
        trend["status"] != "complete"
        or trend["p_value"] < trend_p_threshold
    )
    lag1_tripped = lag1["status"] != "complete" or (
        (lag1["r"] if lag1_direction == "positive" else abs(lag1["r"]))
        > lag1_r_threshold
    )
    tripped = bool(trend_tripped or lag1_tripped)
    both_evaluable = trend["status"] == "complete" and lag1["status"] == "complete"
    return {
        "schema_version": RUN_ORDER_DEPENDENCE_SCHEMA,
        "policy_id": D36_POLICY_ID,
        "n_runs": n,
        "trend": trend,
        "lag1_autocorrelation": lag1,
        "thresholds": {
            "trend_p_value": trend_p_threshold,
            (
                "lag1_autocorrelation_positive"
                if lag1_direction == "positive"
                else "lag1_autocorrelation_absolute"
            ): lag1_r_threshold,
            "lag1_direction": lag1_direction,
            "status": D36_THRESHOLDS_STATUS,
        },
        "trend_tripped": bool(trend_tripped),
        "lag1_tripped": bool(lag1_tripped),
        "status": "complete" if both_evaluable else "not_evaluable",
        "tripped": tripped,
        # PM pm162 (Q2/S4): present only when a trigger cannot fire at this count.
        **({"trigger_limit_note": note} if (note := trigger_limit_note(n, lag1_r_threshold, lag1_direction)) else {}),
    }


def _pair_level_lag1(values_24: np.ndarray) -> dict:
    """Lag-1 autocorrelation of the 12 detrended reversal-pair means.

    Always computed and reported (answer (c)), independent of which
    basis the component ends up using, so the between-pair-dependence
    limitation is visible whether or not the pair-mean fallback fired.
    """

    # Imported here: scientific_policy imports this module at load time.
    from .scientific_stats import MINIMUM_UNITS, insufficient_units

    pairs = reversal_pair_means(values_24)
    n_pairs = int(pairs.shape[0])
    if n_pairs < MINIMUM_UNITS["run_order_lag1"]:
        too_small = insufficient_units("run_order_lag1", n_pairs)
        trend = lag1 = too_small
    else:
        trend = _ols_trend(pairs)
        residuals = _detrended_residuals(pairs, trend)
        lag1 = _lag1_autocorrelation(residuals)
    return {
        "schema_version": RUN_ORDER_DEPENDENCE_SCHEMA,
        "level": "reversal_pair_means",
        "n_pairs": n_pairs,
        "pair_means_db": pairs.tolist(),
        "trend": trend,
        "lag1_autocorrelation": lag1,
    }


def component_dependence_outcome(
    component_id: str,
    path_values_24: dict[str, np.ndarray],
    *,
    trend_p_threshold: float = D36_TREND_P_THRESHOLD_PROPOSED_UNTIL_V0_12,
    lag1_r_threshold: float = D36_LAG1_R_THRESHOLD_PROPOSED_UNTIL_V0_12,
    confirmatory_rail: str = D36_CONFIRMATORY_RAIL,
) -> dict:
    """Whole-component outcome across both recording paths.

    amendment: the analysis basis (24-Run vs. the reversal-pair-mean
    fallback) is now gated ONLY by ``confirmatory_rail`` (the SD path,
    default) tripping -- not by either path tripping. The non-confirmatory
    (wireless) path's own trend/lag-1 outcome is still always computed and
    returned in ``per_path`` and reported (answer (c)'s pair-level
    lag-1 is also still always computed for both paths); it never moves
    ``analysis_basis`` on its own. answer (a), unchanged: when the
    confirmatory path does trip, the WHOLE component -- both recording
    paths -- moves to the reversal-pair-mean basis; there is no per-path
    basis split.
    """

    per_path = {}
    for stream, values in path_values_24.items():
        per_path[stream] = path_dependence_check(
            values,
            trend_p_threshold=trend_p_threshold,
            lag1_r_threshold=lag1_r_threshold,
        )

    if confirmatory_rail not in per_path:
        raise AnalysisError(
            "run_order_dependence_confirmatory_rail_missing",
            f"Confirmatory rail {confirmatory_rail!r} has no path values supplied",
        )

    confirmatory_result = per_path[confirmatory_rail]
    confirmatory_tripped = bool(confirmatory_result["tripped"])
    confirmatory_not_evaluable = confirmatory_result["status"] != "complete"
    basis = (
        BASIS_REVERSAL_PAIR_MEANS if confirmatory_tripped else BASIS_TWENTY_FOUR_RUN
    )

    any_tripped = any(result["tripped"] for result in per_path.values())
    any_not_evaluable = any(
        result["status"] != "complete" for result in per_path.values()
    )

    pair_level = {
        stream: _pair_level_lag1(np.asarray(values, dtype=float))
        for stream, values in path_values_24.items()
    }

    basis_by_recording = {
        stream: (
            BASIS_REVERSAL_PAIR_MEANS if result["tripped"] else BASIS_TWENTY_FOUR_RUN
        )
        for stream, result in per_path.items()
    }
    return {
        "schema_version": RUN_ORDER_DEPENDENCE_SCHEMA,
        "policy_id": D36_POLICY_ID,
        "component_id": component_id,
        "basis_rule": "d78_each_recordings_own_check",
        "analysis_basis_by_recording": basis_by_recording,
        "per_path": per_path,
        "pair_level_lag1_autocorrelation": pair_level,
        # -only fields, kept for readers of the old per-component layout
        #  no rail decides another recording's basis.
        "legacy_sd_view": {"confirmatory_rail": confirmatory_rail},
        "confirmatory_path_tripped": confirmatory_tripped,
        "confirmatory_path_not_evaluable": bool(confirmatory_not_evaluable),
        # Descriptive/reported-non-gating: whether ANY path (including the
        # non-confirmatory/wireless one) tripped or was unevaluable. Kept
        # for the report's limitations narrative; no longer drives basis.
        "any_path_tripped": bool(any_tripped),
        "any_path_not_evaluable": bool(any_not_evaluable),
        "analysis_basis": basis,
        "between_pair_dependence_acknowledged_as_limitation": True,
    }


def run_order_panel_data(component_id: str, dependence_outcome: dict) -> dict:
    """One Run-order panel document per component ("Run-order panels
    one per component"). Pure projection of ``dependence_outcome`` into a
    render-ready shape; performs no further inference.
    """

    return {
        "schema_version": RUN_ORDER_PANEL_SCHEMA,
        "policy_id": D36_POLICY_ID,
        "component_id": component_id,
        "panel_id": f"run-order-{component_id}",
        "analysis_basis": dependence_outcome["analysis_basis"],
        "analysis_basis_by_recording": dependence_outcome.get("analysis_basis_by_recording"),
        "any_path_tripped": dependence_outcome["any_path_tripped"],
        "any_path_not_evaluable": dependence_outcome["any_path_not_evaluable"],
        "paths": {
            stream: {
                "n_runs": result["n_runs"],
                "trend_slope_db_per_run": (
                    result["trend"].get("slope_db_per_run")
                    if result["trend"]["status"] == "complete"
                    else None
                ),
                "trend_p_value": (
                    result["trend"].get("p_value")
                    if result["trend"]["status"] == "complete"
                    else None
                ),
                "trend_tripped": result["trend_tripped"],
                "lag1_r": (
                    result["lag1_autocorrelation"].get("r")
                    if result["lag1_autocorrelation"]["status"] == "complete"
                    else None
                ),
                "lag1_tripped": result["lag1_tripped"],
                "tripped": result["tripped"],
                "status": result["status"],
                "pair_level_lag1_r": (
                    dependence_outcome["pair_level_lag1_autocorrelation"][stream][
                        "lag1_autocorrelation"
                    ].get("r")
                    if dependence_outcome["pair_level_lag1_autocorrelation"][stream][
                        "lag1_autocorrelation"
                    ]["status"] == "complete"
                    else None
                ),
                **(
                    {"trigger_limit_note": result["trigger_limit_note"]}
                    if result.get("trigger_limit_note") else {}
                ),
            }
            for stream, result in dependence_outcome["per_path"].items()
        },
    }


__all__ = [
    "D36_TREND_P_THRESHOLD_PROPOSED_UNTIL_V0_12",
    "D36_LAG1_R_THRESHOLD_PROPOSED_UNTIL_V0_12",
    "D36_THRESHOLDS_STATUS",
    "D81_LAG1_DIRECTION",
    "LAG1_DIRECTIONS",
    "D36_POLICY_ID",
    "D36_POLICY_ID_HISTORY",
    "D36_REQUIRED_RUN_COUNT",
    "D36_REQUIRED_PAIR_COUNT",
    "D36_PAIR_DEGREES_OF_FREEDOM",
    "D36_CONFIRMATORY_RAIL",
    "BASIS_TWENTY_FOUR_RUN",
    "BASIS_REVERSAL_PAIR_MEANS",
    "run_order_dependence_policy",
    "reversal_pair_means",
    "path_dependence_check",
    "component_dependence_outcome",
    "run_order_panel_data",
    "max_detrended_lag1_r",
    "trigger_limit_note",
]
