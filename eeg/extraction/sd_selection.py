"""Primary-fit-only SD mapping with explicit clock-domain matching."""

from __future__ import annotations

import math

from .slice_policy import (
    RETAINED_SD_SAMPLES,
    SD_OVERLAP_BASIS,
    SD_SLICE_OUTSIDE_STRETCH_ERROR,
    ended_overlap,
)


_INTEGER_BOUNDARY_ULPS = 16


def _ceil_boundary(value: float, tolerance: float) -> int:
    """Apply mathematical ceil after removing float-only integer jitter.

    Affine clock inversion can place an exactly integral sample boundary one or
    two representable floats above that integer. Treat only values within a
    small envelope as the intended integer; genuine fractional boundaries
    continue to use strict ceil selection.

    ``tolerance`` must be supplied by the caller in the *mapped* (post-division)
    domain, already scaled from the ULP of the pre-division host-clock
    timestamp by dividing by the fit slope (see ``_boundary_tolerance``) — the
    rounding error this function exists to absorb originates in the timestamp
    domain and is amplified by that division, not in the ULP of ``value``
    itself.
    """

    nearest = round(value)
    if abs(value - nearest) <= tolerance:
        return int(nearest)
    return math.ceil(value)


def _boundary_tolerance(time_value: float, intercept: float, slope: float) -> float:
    """Tolerance for ``_ceil_boundary``, in the mapped (sample-index) domain.

    The affine inversion computes ``(time_value - intercept) / slope``. Any
    float-only integer jitter in the result traces back to the representation
    error of ``time_value``/``intercept`` themselves (ULP-scale, in the
    host-clock timestamp domain — commonly hundreds to thousands of seconds),
    not to the ULP of the post-division mapped value: dividing by ``slope``
    (typically much less than 1, e.g. 1/250 s/sample) amplifies that
    timestamp-domain error by ``1 / slope`` in the mapped domain. Scaling the
    tolerance by the post-division ULP alone therefore undershoots whenever
    ``slope`` shrinks the number line — this derives it from the correct
    (pre-division) side of the division instead.
    """

    pre_division_ulp = max(math.ulp(time_value), math.ulp(intercept))
    return _INTEGER_BOUNDARY_ULPS * pre_division_ulp / slope


def normalize_fit(phase4b: dict) -> dict:
    alignment = phase4b.get("alignment") or {}
    primary = phase4b.get("primary_fit") or alignment.get("primary_fit") or {}
    intercept = primary.get("intercept", primary.get("observed_intercept_seconds"))
    slope = primary.get("slope", primary.get("host_seconds_per_sd_sample"))
    domain = primary.get("target_clock_domain", alignment.get("host_clock_domain"))
    available = intercept is not None and slope is not None and math.isfinite(float(intercept)) and math.isfinite(float(slope)) and float(slope) > 0
    return {
        "available": available,
        "fit_id": primary.get("fit_id") or "phase4b-primary-fit",
        "mapping_fingerprint": primary.get("mapping_fingerprint"),
        "mapping_direction": primary.get("mapping_direction") or "sample_to_time",
        "intercept": float(intercept) if intercept is not None else None,
        "slope": float(slope) if slope is not None else None,
        "target_clock_domain": domain,
        "residual_diagnostics": primary.get("residual_diagnostics") or {
            "residuals_seconds": primary.get("residuals_seconds"),
            "maximum_absolute_residual_seconds": alignment.get("maximum_absolute_residual_seconds"),
        },
        "primary_status": primary.get("status") or alignment.get("alignment_status") or ("fit_available" if available else "not_evaluable"),
        "sensitivity_reference": (phase4b.get("sensitivity_fit") or alignment.get("sensitivity_fit") or {}).get("fit_id") or "phase4b-sensitivity-fit",
        # the unbroken SD stretch the fit was made in (None for the
        # provisional single-count emulator format); every slice must lie in it.
        "fit_stretch": (phase4b.get("sd_stretch_selection") or {}).get("stretch"),
        "fit_excluded_anchors": alignment.get("fit_excluded_anchors") or [],
    }


def select_sd(
    row_count: int,
    boundary: dict,
    fit: dict,
    *,
    sample_count: int = RETAINED_SD_SAMPLES,
) -> dict:
    """Select one slice: ``ceil(s(t_start))`` then exactly ``sample_count`` rows.

    CONDITION_END is mapped only to report how far the slice's last sample
    lies past it; it never cuts the slice.
    """

    policy = "ceil_start_fixed_length"
    empty = {"start": 0, "end": 0, "count": 0, "mapped_start_float": None, "mapped_end_float": None, "rounding_policy": policy, "last_sample_time": None, "past_ended": None, "overlap_ms": None}
    if boundary["boundary_status"] != "identified":
        return {**empty, "status": "boundary_unavailable", "issues": list(boundary["issues"])}
    if not fit["available"] or fit["mapping_direction"] != "sample_to_time":
        return {**empty, "status": "alignment_fit_invalid", "issues": ["alignment_fit_invalid"]}
    if not fit["target_clock_domain"] or fit["target_clock_domain"] != boundary["host_clock_domain"]:
        return {**empty, "status": "clock_domain_mismatch", "issues": ["clock_domain_mismatch"]}
    intercept, slope = fit["intercept"], fit["slope"]
    mapped_start = (boundary["start_time"] - intercept) / slope
    mapped_end = (boundary["end_time"] - intercept) / slope
    start = _ceil_boundary(mapped_start, _boundary_tolerance(boundary["start_time"], intercept, slope))
    end = start + int(sample_count)
    mapped = {"mapped_start_float": mapped_start, "mapped_end_float": mapped_end, "rounding_policy": policy}
    if start < 0 or end > row_count:
        return {**empty, **mapped, "status": "selection_out_of_bounds", "issues": ["selection_out_of_bounds"]}
    stretch = fit.get("fit_stretch")
    if stretch and not (int(stretch["first_row"]) <= start and end <= int(stretch["end_row"])):
        return {
            **empty, **mapped, "status": "outside_fit_stretch",
            "issues": [SD_SLICE_OUTSIDE_STRETCH_ERROR],
            "attempted_bounds": [start, end],
            "fit_stretch_bounds": [int(stretch["first_row"]), int(stretch["end_row"])],
        }
    overlap = ended_overlap(intercept + slope * (end - 1), boundary["end_time"])
    return {
        **mapped, "status": "selected", "start": start, "end": end, "count": end - start, "issues": [],
        "last_sample_time": overlap["last_sample_time"], "past_ended": overlap["past_ended"],
        "overlap_ms": overlap["overlap_ms"],
        "overlap_basis": SD_OVERLAP_BASIS,
    }
