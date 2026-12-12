"""Exact half-open Live retained-interval selection."""

from __future__ import annotations

import numpy as np

from .integrity import ScientificRows
from .slice_policy import RETAINED_LIVE_SAMPLES, ended_overlap


def select_live(
    rows: ScientificRows,
    boundary: dict,
    *,
    sample_count: int = RETAINED_LIVE_SAMPLES,
) -> dict:
    """Select one slice: first sample at/after condition start, then exactly ``sample_count``.

    CONDITION_END never cuts the slice; it is used only to report how far the
    slice's last sample lies past it.
    """

    empty = {"start": 0, "end": 0, "count": 0, "last_sample_time": None, "past_ended": None, "overlap_ms": None}
    if boundary["boundary_status"] != "identified":
        return {**empty, "status": "boundary_unavailable", "issues": list(boundary["issues"])}
    if not rows.monotonic:
        return {**empty, "status": "timestamp_nonmonotonic", "issues": ["decreasing_live_timestamps"]}
    start = int(np.searchsorted(rows.timestamps, boundary["start_time"], side="left"))
    end = start + int(sample_count)
    if end > len(rows.timestamps):
        return {**empty, "status": "selection_out_of_bounds", "issues": ["live_selection_out_of_bounds"]}
    overlap = ended_overlap(float(rows.timestamps[end - 1]), boundary["end_time"])
    return {
        "status": "selected", "start": start, "end": end, "count": end - start, "issues": [],
        "last_sample_time": overlap["last_sample_time"], "past_ended": overlap["past_ended"],
        "overlap_ms": overlap["overlap_ms"],
    }
