"""Technical-validation scoring of the boundary rows 10-15 (report only).

A technical-validation (TV) Run exercises the same refresh-change procedure as
Main (``main_refresh_adherence_boundary_policy`` at the approved settling).
This module scores that Run's recorded boundary evidence against the same
seven limits Main enforces, using the pure Main evaluator
(``eeg.operational_qc.automation._refresh_evidence``) and the Main limits
(``eeg.operational_qc.qc_record.main_boundary_thresholds``). It REPORTS; it
never fails, excludes or blocks a TV Run, and it adds no rule or number.

Pure: no I/O, no clock, no config read.
"""

from __future__ import annotations

from typing import Any, Mapping

from eeg.operational_qc.thresholds import THRESHOLD_TABLE, threshold_comparison_passes

SCHEMA_VERSION = "tv_refresh_rows_10_16.v1"

#: row number -> (threshold name, metric name from ``_refresh_evidence``).
#: Rows are the 1-based positions in ``THRESHOLD_TABLE``.
ROW_METRICS: dict[int, tuple[str, str]] = {
    10: ("changed_rate_boundary_timeout_max_s", "maximum_changed_rate_boundary_s"),
    11: ("same_rate_boundary_timeout_max_s", "maximum_same_rate_boundary_s"),
    12: ("adb_verification_timeout_max_s", "maximum_adb_verification_s"),
    13: ("screenshot_timeout_max_s", "maximum_screenshot_s"),
    14: ("marker_timestamp_readiness_timeout_max_s", "marker_timestamp_readiness_s"),
    15: ("post_restoration_settling_interval_min_s", "post_restoration_settling_s"),
}


#: rows 13 and 14 are judged on the Run's record after the Run, never during it.
POST_RUN_ROWS = frozenset({13, 14})


def score_tv_refresh_rows(
    runtime: Mapping[str, Any], approved_refresh_stabilization_s: float
) -> dict[str, Any]:
    """Score rows 10-15 (removed row 16) from a Run's recorded runtime document."""

    from eeg.operational_qc.automation import _refresh_evidence
    from eeg.operational_qc.qc_record import main_boundary_thresholds

    limits = main_boundary_thresholds(float(approved_refresh_stabilization_s))
    flags, metrics = _refresh_evidence(dict(runtime))
    rows = []
    for row, (name, metric) in ROW_METRICS.items():
        # Generic over the limits table: a row the table or the Main limits do not
        # carry is simply not scored.
        if name not in THRESHOLD_TABLE or name not in limits:
            continue
        observed = metrics.get(metric)
        spec = {"value": limits[name], "comparison": THRESHOLD_TABLE[name]["comparison"]}
        if isinstance(observed, bool) or not isinstance(observed, (int, float)):
            status = "not_evaluable"
        else:
            status = "passed" if threshold_comparison_passes(float(observed), spec) else "failed"
        rows.append({
            "row": row,
            "name": name,
            "unit": THRESHOLD_TABLE[name]["unit"],
            "comparison": spec["comparison"],
            "limit": spec["value"],
            "observed": observed,
            "status": status,
            "checked": (
                "after_the_run_on_the_record" if row in POST_RUN_ROWS
                else "during_the_run_and_on_the_record"
            ),
        })
    statuses = {item["status"] for item in rows}
    return {
        "schema_version": SCHEMA_VERSION,
        "purpose": "TECHNICAL_VALIDATION",
        "approved_refresh_stabilization_s": float(approved_refresh_stabilization_s),
        "rows": rows,
        "refresh_evidence_flags": flags,
        "overall": (
            "failed" if "failed" in statuses
            else "not_evaluable" if "not_evaluable" in statuses
            else "passed"
        ),
        "reported_only": True,
    }


__all__ = ["ROW_METRICS", "SCHEMA_VERSION", "score_tv_refresh_rows"]
