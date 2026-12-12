"""Persist preregistered descriptive diagnostics for frozen Run contrasts.

This module belongs to the scientific-analysis layer.  It receives the same
already-frozen Run differences used by the primary analysis and persists
descriptive summaries and plot coordinates only.  It does not select a method,
change an inferential result, or expose a report-layer calculation path.
"""

from __future__ import annotations

import numpy as np
from scipy import stats

from eeg.run_count import study_run_count, validate_run_count


POLICY_ID = "experiment1_run_level_descriptive_diagnostics.v1"
SCHEMA_VERSION = "experiment1_run_level_descriptive_diagnostics.v1"


def build_run_level_descriptive_diagnostics(
    component_id: str,
    differences_db: np.ndarray,
    primary_component_result: dict,
    *,
    run_ids: list[str] | tuple[str, ...] | None = None,
    run_count: int | None = None,
) -> dict:
    """Return deterministic descriptive evidence for both saved pathways.

    ``run_count`` is the planned Run count N (default: the study count, 24);
    the values must be exactly (N, 2) with N Run labels. Below, "24" reads as N.

    ``differences_db`` is always the full 24 chronologically ordered Run
    contrasts -- this descriptive layer never switches basis and is
    unaffected by the run-order-dependence fallback (that fallback only
    changes what the *primary inferential test* is computed on, per
    component; the raw 24-Run descriptive evidence is always reported).
    ``run_ids`` therefore defaults to the primary pathway's own saved
    ``run_ids`` for backward compatibility with a primary result that is
    still computed on the full 24-Run basis, but a caller whose primary
    result may have switched to the pair-mean basis (and so no longer
    carries 24 Run identities on ``pathways[stream]["run_ids"]``) must pass
    the true 24 chronological Run identities explicitly.

    The 95% confidence interval reported here is likewise always computed
    fresh from the 24-Run ``differences_db`` passed in -- it is never read
    off ``primary_component_result``. When the run-order-dependence check
    trips, the primary result's own saved CI becomes a 12-reversal-pair-mean
    (df 11) statistic; copying that value here would silently contradict
    this module's own "never switches basis" guarantee by putting a
    different-basis, unlabelled CI beside the 24-Run mean/SD/IQR/range in
    the rendered appendix.
    """

    runs = validate_run_count(study_run_count() if run_count is None else run_count)
    values = np.asarray(differences_db, dtype="<f8")
    if values.shape != (runs, 2) or not np.all(np.isfinite(values)):
        raise ValueError(f"Run-level descriptive diagnostics require finite ({runs}, 2) values")

    explicit_run_ids = list(run_ids) if run_ids is not None else None

    pathways = {}
    for stream_index, stream in enumerate(("sd", "wireless")):
        current = values[:, stream_index]
        primary = (primary_component_result.get("pathways") or {}).get(stream) or {}
        stream_run_ids = (
            explicit_run_ids
            if explicit_run_ids is not None
            else list(primary.get("run_ids") or [])
        )
        run_ids_for_stream = stream_run_ids
        if len(run_ids_for_stream) != runs:
            raise ValueError(f"Run-level descriptive diagnostics require {runs} saved Run labels")
        q1, q3 = np.quantile(current, [0.25, 0.75], method="linear")
        n = current.shape[0]
        mean_db = float(np.mean(current))
        sample_sd_db = float(np.std(current, ddof=1))
        if sample_sd_db == 0.0:
            # Same exact-equality continuous-t-limit convention used by the
            # primary analysis (eeg.analysis.scientific_stats) for a
            # zero-variance sample: the CI collapses to the point estimate.
            confidence_interval_95_db = [mean_db, mean_db]
        else:
            standard_error_db = sample_sd_db / float(np.sqrt(n))
            critical = float(stats.t.ppf(0.975, n - 1))
            confidence_interval_95_db = [
                float(mean_db - critical * standard_error_db),
                float(mean_db + critical * standard_error_db),
            ]
        shapiro = stats.shapiro(current)
        (theoretical, ordered), _ = stats.probplot(current, dist="norm", fit=True)
        counts, edges = np.histogram(current, bins=8)
        pathways[stream] = {
            "status": "complete",
            "run_ids": run_ids_for_stream,
            "values_db": current.tolist(),
            "chronological_order": True,
            "mean_db": mean_db,
            "median_db": float(np.median(current)),
            "sample_standard_deviation_db": sample_sd_db,
            "interquartile_range_db": float(q3 - q1),
            "range_db": [float(np.min(current)), float(np.max(current))],
            "confidence_interval_95_db": confidence_interval_95_db,
            "confidence_interval_95_db_basis": "24_run_descriptive",
            "skewness_bias_corrected": float(stats.skew(current, bias=False)),
            "shapiro_wilk": {
                "statistic": float(shapiro.statistic),
                "p_value": float(shapiro.pvalue),
                "role": "descriptive_only_no_method_switching",
            },
            "histogram": {
                "binning": "numpy_histogram_8_equal_width_bins",
                "counts": counts.astype(int).tolist(),
                "bin_edges_db": edges.tolist(),
            },
            "qq_plot": {
                "distribution": "standard_normal",
                "theoretical_quantiles": np.asarray(theoretical).tolist(),
                "ordered_values_db": np.asarray(ordered).tolist(),
            },
        }
    return {
        "schema_version": SCHEMA_VERSION,
        "policy_id": POLICY_ID,
        "component_id": component_id,
        "scientific_role": "preregistered_descriptive_output_only",
        "inference_performed": False,
        "method_selection_allowed": False,
        "pathways": pathways,
    }


__all__ = [
    "POLICY_ID",
    "SCHEMA_VERSION",
    "build_run_level_descriptive_diagnostics",
]
