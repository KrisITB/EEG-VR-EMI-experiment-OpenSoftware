"""Main's clock-timing metrics, in one place, and the step 3b information block.

``main_clock_timing_metrics`` is the block that stood inline in
``derive_main_operational_qc_evidence`` (``threshold_metrics``), lifted unchanged:
same definitions, same ``None`` cases. Main's record calls it; nothing else
defines these metrics.

``build_timing_information`` (issue #588 pm231 (d) / pm233) shows the five
Main clock-timing metrics of a timing-check alignment against the signed
``main_clock_timing_limits`` values, read through the existing loader and its
signature check, compared ``<=``. INFORMATION ONLY: it gates nothing, refuses
nothing, changes no threshold and no timing verdict. It never raises.
"""

from __future__ import annotations

import math
from pathlib import Path
from typing import Any, Mapping, Sequence

import numpy as np

#: The Main metric each signed clock-timing limit is compared with (as Main's
#: own QC does, ``main_run.py`` ``observed_by_threshold``).
METRIC_FOR_LIMIT = {
    "absolute_drift_max_ppm": "absolute_drift_ppm",
    "residual_rms_max_s": "residual_rms_s",
    "median_absolute_residual_max_s": "median_absolute_residual_s",
    "p95_absolute_residual_max_s": "p95_absolute_residual_s",
    "absolute_residual_max_s": "maximum_absolute_residual_s",
}
INFORMATION_SCHEMA = "timing_check_clock_timing_information.v1"


def percentile_nearest(values: Sequence[float], probability: float) -> float | None:
    """Nearest-rank percentile (Main's rule); ``None`` for no values."""

    if not values:
        return None
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, max(0, math.ceil(probability * len(ordered)) - 1))]


def main_clock_timing_metrics(
    *,
    alignment: Mapping[str, Any],
    primary: Mapping[str, Any],
    residuals: Sequence[float],
    host_times: Sequence[float],
) -> dict[str, Any]:
    """Main's synchronization metrics for ``threshold_metrics`` (pure)."""

    return {
        "valid_synchronization_anchors": int(alignment.get("matched_event_count") or 0),
        "anchor_temporal_span_s": max(host_times) - min(host_times) if len(host_times) >= 2 else None,
        "effective_sd_rate_hz": primary.get("effective_sd_samples_per_host_second"),
        "absolute_drift_ppm": (
            abs(float(primary["estimated_clock_drift_ppm"]))
            if primary.get("estimated_clock_drift_ppm") is not None else None
        ),
        "residual_rms_s": (
            math.sqrt(math.fsum(value * value for value in residuals) / len(residuals)) if residuals else None
        ),
        "median_absolute_residual_s": float(np.median(np.abs(residuals))) if residuals else None,
        "p95_absolute_residual_s": percentile_nearest([abs(value) for value in residuals], 0.95),
        "maximum_absolute_residual_s": max((abs(value) for value in residuals), default=None),
    }


def _finite(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    return number if math.isfinite(number) else None


def _fit_inputs(alignment: Any) -> tuple[dict, dict, list[float], list[float]]:
    """Main's own reading of the alignment, made safe for any input."""

    alignment = dict(alignment) if isinstance(alignment, Mapping) else {}
    primary = alignment.get("primary_fit")
    primary = dict(primary) if isinstance(primary, Mapping) else {}
    try:
        residuals = [float(value) for value in primary.get("residuals_seconds") or []]
    except (TypeError, ValueError):
        residuals = []
    try:
        host_times = [float(value) for value in primary.get("host_observation_times") or []]
    except (TypeError, ValueError):
        host_times = []
    if not all(math.isfinite(value) for value in residuals):
        residuals = []
    if not all(math.isfinite(value) for value in host_times):
        host_times = []
    drift = primary.get("estimated_clock_drift_ppm")
    if drift is not None and _finite(drift) is None:
        primary.pop("estimated_clock_drift_ppm", None)
    return alignment, primary, residuals, host_times


def _signed_limits(limits_path: str | Path | None, repo_root: Path | None) -> tuple[dict | None, dict | None, str | None]:
    """``(values, source, reason)`` from the signed file; never raises."""

    from eeg.operational_qc import qc_record

    try:
        loaded = qc_record.load_main_clock_timing_limits(limits_path, repo_root=repo_root)
    except Exception as exc:  # noqa: BLE001 -- information only: an unreadable file is shown, never raised
        return None, None, f"The signed Main clock-timing limits could not be read: {exc}"
    if loaded is None:
        return None, None, "The signed Main clock-timing limits file is not present."
    try:
        refusal = qc_record.main_clock_timing_signature_refusal(loaded.get("document"))
    except Exception as exc:  # noqa: BLE001
        return None, None, f"The signed Main clock-timing limits could not be checked: {exc}"
    if refusal is not None:
        return None, None, refusal
    document = loaded.get("document") or {}
    return (
        dict(loaded.get("values") or {}),
        {"digest": str(loaded.get("digest")), "approved_by": str(document.get("approved_by"))},
        None,
    )


def _labels() -> dict[str, str]:
    try:
        from eeg.investigator_validation import THRESHOLD_MEANINGS

        return dict(THRESHOLD_MEANINGS)
    except Exception:  # noqa: BLE001 -- a label never stops the block
        return {}


def _units() -> dict[str, str]:
    from eeg.operational_qc.thresholds import THRESHOLD_TABLE

    return {key: ("ppm" if entry.get("unit") == "ppm" else "s") for key, entry in THRESHOLD_TABLE.items()}


def build_timing_information(
    alignment: Any,
    *,
    anchors_expected: int,
    limits_path: str | Path | None = None,
    repo_root: Path | None = None,
) -> dict[str, Any]:
    """The step 3b ``timing_information`` block (contract_tencheck.md). Never raises."""

    from eeg.operational_qc.qc_record import CLOCK_TIMING_LIMIT_KEYS

    try:
        alignment_map, primary, residuals, host_times = _fit_inputs(alignment)
        metrics = main_clock_timing_metrics(
            alignment=alignment_map, primary=primary, residuals=residuals, host_times=host_times,
        )
        if not isinstance(alignment, Mapping) or not isinstance(alignment.get("primary_fit"), Mapping):
            metrics = {key: None for key in metrics} | {"valid_synchronization_anchors": 0}
    except Exception:  # noqa: BLE001 -- e.g. a non-integer matched_event_count
        metrics = {name: None for name in METRIC_FOR_LIMIT.values()}
        metrics.update(valid_synchronization_anchors=0, anchor_temporal_span_s=None)
    values, source, reason = _signed_limits(limits_path, repo_root)
    labels, units = _labels(), _units()
    rows = []
    for key in CLOCK_TIMING_LIMIT_KEYS:
        measured = _finite(metrics.get(METRIC_FOR_LIMIT[key]))
        limit = _finite((values or {}).get(key))
        if measured is None or limit is None:
            comparison = "not_evaluable"
        else:
            comparison = "within" if measured <= limit else "outside"
        rows.append({
            "key": key,
            "label": labels.get(key, key),
            "unit": units.get(key, "s"),
            "measured": measured,
            "limit": limit,
            "comparison": comparison,
        })
    try:
        expected = int(anchors_expected)
    except (TypeError, ValueError):
        expected = 0
    return {
        "information_only": True,
        "anchors_matched": int(metrics.get("valid_synchronization_anchors") or 0),
        "anchors_expected": expected,
        "anchor_span_s": _finite(metrics.get("anchor_temporal_span_s")),
        "metrics": rows,
        "limits_source": source,
        "unavailable_reason": reason,
    }


__all__ = [
    "INFORMATION_SCHEMA", "METRIC_FOR_LIMIT", "build_timing_information",
    "main_clock_timing_metrics", "percentile_nearest",
]
