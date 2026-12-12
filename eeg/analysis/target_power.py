"""Geometric fixed-window integration of one-sided PSD density."""

from __future__ import annotations

import numpy as np


def frequency_cells(frequencies_hz: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    frequencies = np.asarray(frequencies_hz, dtype="<f8")
    if frequencies.ndim != 1 or len(frequencies) < 2 or not np.all(np.diff(frequencies) > 0):
        raise ValueError("Frequencies must be a strictly increasing vector")
    midpoints = (frequencies[:-1] + frequencies[1:]) / 2.0
    left = np.empty_like(frequencies)
    right = np.empty_like(frequencies)
    left[1:] = midpoints
    right[:-1] = midpoints
    left[0] = max(0.0, frequencies[0] - (midpoints[0] - frequencies[0]))
    right[-1] = frequencies[-1] + (frequencies[-1] - midpoints[-1])
    return left, right


def integrate_target_window(
    psd_density: np.ndarray,
    frequencies_hz: np.ndarray,
    target_hz: float,
    *,
    half_width_hz: float = .5,
    coverage_tolerance_hz: float = 1e-12,
) -> dict:
    density = np.asarray(psd_density, dtype="<f8")
    frequencies = np.asarray(frequencies_hz, dtype="<f8")
    if density.ndim != 2 or density.shape[1] != len(frequencies) or not np.isfinite(density).all():
        raise ValueError("PSD density must be a finite channel-by-frequency matrix")
    left, right = frequency_cells(frequencies)
    low, high = float(target_hz) - half_width_hz, float(target_hz) + half_width_hz
    overlap = np.maximum(0.0, np.minimum(right, high) - np.maximum(left, low))
    included = np.flatnonzero(overlap > 0)
    coverage = float(np.sum(overlap[included]))
    if abs(coverage - 2 * half_width_hz) > coverage_tolerance_hz:
        raise ValueError("Target interval is not completely covered by PSD frequency cells")
    contributions_matrix = density[:, included] * overlap[included]
    bandpower = np.sum(contributions_matrix, axis=1)
    if not np.isfinite(bandpower).all() or np.any(bandpower <= 0):
        raise ValueError("Target bandpower must be finite and strictly positive")
    contributions = [
        {
            "bin_index": int(index), "bin_center_hz": float(frequencies[index]),
            "cell_left_hz": float(left[index]), "cell_right_hz": float(right[index]),
            "overlap_width_hz": float(overlap[index]),
            "channel_contributions_uv2": contributions_matrix[:, position].tolist(),
        }
        for position, index in enumerate(included)
    ]
    return {
        "target_hz": float(target_hz), "target_interval_hz": [low, high],
        "total_covered_width_hz": coverage,
        "bandpower_uv2": np.asarray(bandpower, dtype="<f8"),
        "contributions": contributions,
    }
