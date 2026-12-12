"""Actual retained-host-time construction and within-Run centering."""

from __future__ import annotations

import numpy as np


def centered_elapsed_times(epochs: list[dict]) -> dict:
    if not epochs:
        raise ValueError("At least one paired model-eligible epoch is required")
    domains = {row.get("clock_domain") for row in epochs}
    if len(domains) != 1 or None in domains:
        raise ValueError("All timing evidence must use one declared host clock domain")
    if next(iter(domains)) != "lsl_local_clock.v1":
        raise ValueError("Primary time must use the sealed LSL local clock domain")
    identities = [str(row.get("epoch_id") or "") for row in epochs]
    if not all(identities) or len(set(identities)) != len(identities):
        raise ValueError("Timing epochs require distinct stable identities")
    starts = np.asarray([float(row["start"]) for row in epochs], dtype="<f8")
    ends = np.asarray([float(row["end"]) for row in epochs], dtype="<f8")
    if not np.isfinite(starts).all() or not np.isfinite(ends).all() or np.any(ends <= starts):
        raise ValueError("Retained host boundaries are invalid")
    first_start = float(np.min(starts))
    midpoints = (starts + ends) / 2.0
    elapsed = (midpoints - first_start) / 60.0
    mean = float(np.mean(elapsed))
    centered = elapsed - mean
    return {
        "policy_id": "elapsed_retained_midpoint_centering.v1",
        "clock_domain_identity": next(iter(domains)),
        "first_retained_start_host_time": first_start,
        "retained_midpoints_host_time": midpoints.tolist(),
        "elapsed_minutes": elapsed.tolist(),
        "centering_mean_minutes": mean,
        "centered_minutes": centered.tolist(),
        "included_epoch_identities": identities,
    }
