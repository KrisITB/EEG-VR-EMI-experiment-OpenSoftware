"""Diagnostic-only coherent-frequency tracking for EEG Flightdeck.

This module is intentionally independent of extraction, Experiment analysis,
QC, and reporting. It consumes only an indexed raw/pre-notch live window.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Iterable, Mapping

import numpy as np

from eeg.analysis.components import alias_coordinate_hz


TRACKER_WINDOW_SECONDS = 20.0
TRACKER_UPDATE_HZ = 1.0
TRACKER_GRID_RESOLUTION_HZ = 0.01
TRACKER_CANDIDATE_BATCH_SIZE = 64
TRACKER_CONFIRMATION_UPDATES = 3
TRACKER_CONFIRMATION_TOLERANCE_HZ = 0.05
TRACKER_MIN_PROMINENCE_DB = 3.0
TRACKER_MIN_DISTINCT_PEAK_MARGIN_DB = 1.0
TRACKER_DISTINCT_PEAK_SEPARATION_HZ = 0.20
TRACKER_LOCAL_HALF_WIDTH_HZ = 0.25
TRACKER_ROBUST_HISTORY_LENGTH = 5
TRACKER_LOCK_OLD_WEIGHT = 0.8
TRACKER_LOST_AFTER_POOR_UPDATES = 3
TRACKER_SEARCH_RANGES_HZ = {
    25.0: (23.5, 26.5),
    50.0: (48.5, 51.5),
}
TRACKER_SCHEMA_VERSION = "coherent_frequency_tracker.v2"


def predict_mains_harmonic_alias_targets(
    locked_mains_frequency_hz: float,
    sample_rate_hz: float,
) -> dict:
    """Predict diagnostic H2/H3 aliases with the canonical folding authority."""

    mains_frequency = float(locked_mains_frequency_hz)
    sample_rate = float(sample_rate_hz)
    if not np.isfinite(mains_frequency) or mains_frequency <= 0.0:
        raise ValueError("locked_mains_frequency_hz must be positive and finite")
    if not np.isfinite(sample_rate) or sample_rate <= 0.0:
        raise ValueError("sample_rate_hz must be positive and finite")
    targets = {
        f"H{harmonic}": {
            "identity": f"H{harmonic}",
            "harmonic": harmonic,
            "physical_frequency_hz": float(harmonic * mains_frequency),
            "frequency_hz": alias_coordinate_hz(
                harmonic * mains_frequency,
                sample_rate,
            ),
            "availability": "available",
        }
        for harmonic in (2, 3)
    }
    ordered = sorted(
        targets.values(),
        key=lambda item: (item["frequency_hz"], item["identity"]),
    )
    return {
        "status": "diagnostic_prediction",
        "source": "locked_mains_tracker",
        "locked_mains_frequency_hz": mains_frequency,
        "wireless_sample_rate_hz": sample_rate,
        "folding_authority": "eeg.analysis.components.alias_coordinate_hz",
        "targets": targets,
        "display_order": {
            "left_identity": ordered[0]["identity"],
            "right_identity": ordered[1]["identity"],
        },
        "alias_separation_hz": abs(
            targets["H2"]["frequency_hz"] - targets["H3"]["frequency_hz"]
        ),
        "interpretation": "exploratory_diagnostic_prediction_not_scientific_verdict",
    }


def _candidate_grid(nominal_frequency_hz: float) -> np.ndarray:
    nominal = float(nominal_frequency_hz)
    if nominal not in TRACKER_SEARCH_RANGES_HZ:
        raise ValueError("nominal_frequency_hz must be 25.0 or 50.0")
    lower, upper = TRACKER_SEARCH_RANGES_HZ[nominal]
    steps = int(round((upper - lower) / TRACKER_GRID_RESOLUTION_HZ))
    return lower + np.arange(steps + 1, dtype=float) * TRACKER_GRID_RESOLUTION_HZ


def refine_log_power_peak(
    frequencies_hz: np.ndarray,
    power: np.ndarray,
    peak_index: int,
) -> float:
    """Refine an interior grid peak with a bounded three-point parabola."""

    frequencies = np.asarray(frequencies_hz, dtype=float)
    scores = np.asarray(power, dtype=float)
    index = int(peak_index)
    grid_peak = float(frequencies[index])
    if index <= 0 or index >= frequencies.size - 1:
        return grid_peak
    neighbours = scores[index - 1:index + 2]
    if not np.all(np.isfinite(neighbours)) or np.any(neighbours <= 0.0):
        return grid_peak
    log_power = np.log(neighbours)
    denominator = float(log_power[0] - 2.0 * log_power[1] + log_power[2])
    if not np.isfinite(denominator) or denominator >= 0.0 or abs(denominator) < 1e-15:
        return grid_peak
    offset_bins = 0.5 * float(log_power[0] - log_power[2]) / denominator
    if not np.isfinite(offset_bins):
        return grid_peak
    offset_bins = float(np.clip(offset_bins, -1.0, 1.0))
    step_hz = float(frequencies[index + 1] - frequencies[index])
    refined = grid_peak + float(np.clip(offset_bins, -1.0, 1.0)) * step_hz
    return float(np.clip(refined, frequencies[index - 1], frequencies[index + 1]))


def _frequency_profiles(
    centered: np.ndarray,
    hann: np.ndarray,
    frequencies_hz: np.ndarray,
    sample_rate_hz: float,
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Return equal-channel location score and ordinary power using small batches."""

    frequencies = np.asarray(frequencies_hz, dtype=float)
    channel_power = np.empty((centered.shape[0], frequencies.size), dtype=float)
    local_indices = np.arange(centered.shape[1], dtype=float)
    weight_sum = float(np.sum(hann))
    weighted = centered * hann
    for start in range(0, frequencies.size, TRACKER_CANDIDATE_BATCH_SIZE):
        stop = min(frequencies.size, start + TRACKER_CANDIDATE_BATCH_SIZE)
        batch = frequencies[start:stop]
        kernels = np.exp(
            -1j * 2.0 * np.pi * batch[:, None] * local_indices[None, :] / sample_rate_hz
        )
        coefficients = (2.0 / weight_sum) * (weighted @ kernels.T)
        channel_power[:, start:stop] = np.abs(coefficients) ** 2
    profile_totals = np.sum(channel_power, axis=1, keepdims=True)
    normalized = np.divide(
        channel_power,
        profile_totals,
        out=np.zeros_like(channel_power),
        where=profile_totals > np.finfo(float).eps,
    )
    return (
        np.mean(normalized, axis=0),
        np.mean(channel_power, axis=0),
        channel_power,
    )


def _peak_description(
    grid: np.ndarray,
    shared_score: np.ndarray,
    ordinary_power: np.ndarray,
    *,
    allowed: np.ndarray | None = None,
) -> dict | None:
    finite = np.isfinite(shared_score)
    selectable = finite if allowed is None else finite & np.asarray(allowed, dtype=bool)
    if not np.any(selectable):
        return None
    safe = np.where(selectable, shared_score, -np.inf)
    peak_index = int(np.argmax(safe))
    peak_score = float(shared_score[peak_index])
    if not np.isfinite(peak_score) or peak_score <= 0.0:
        return None
    candidate = refine_log_power_peak(grid, shared_score, peak_index)
    positive = shared_score[finite & (shared_score > 0.0)]
    median_score = float(np.median(positive)) if positive.size else 0.0
    prominence_db = (
        float(10.0 * np.log10(peak_score / median_score))
        if median_score > 0.0
        else float("inf")
    )
    distinct = finite & (
        np.abs(grid - float(grid[peak_index])) >= TRACKER_DISTINCT_PEAK_SEPARATION_HZ
    )
    secondary_score = float(np.max(shared_score[distinct])) if np.any(distinct) else 0.0
    distinct_margin_db = (
        float(10.0 * np.log10(peak_score / secondary_score))
        if secondary_score > 0.0
        else float("inf")
    )
    at_search_edge = peak_index in (0, grid.size - 1)
    quality_secure = (
        prominence_db >= TRACKER_MIN_PROMINENCE_DB
        and distinct_margin_db >= TRACKER_MIN_DISTINCT_PEAK_MARGIN_DB
        and not at_search_edge
    )
    return {
        "frequency_hz": candidate,
        "grid_peak_frequency_hz": float(grid[peak_index]),
        "shared_score": peak_score,
        "ordinary_mean_power_uv2": float(ordinary_power[peak_index]),
        "prominence_db": prominence_db,
        "distinct_peak_margin_db": distinct_margin_db,
        "at_search_edge": at_search_edge,
        "quality_secure": bool(quality_secure),
        "quality_label": "secure" if quality_secure else "weak",
    }


def estimate_coherent_frequencies(
    channel_samples: np.ndarray,
    *,
    sample_rate_hz: float,
    stream_generation: int | str,
    tracker_sequence_id: int,
    sample_start_index: int,
    sample_end_index: int | None = None,
    unavailable_channels: Iterable[int] = (),
    source_kind: str = "hardware",
    source_identity: str | None = None,
    source_description: str | None = None,
    locked_frequencies_hz: Mapping[float, float] | None = None,
) -> dict:
    """Calculate raw candidates for both focuses from one atomic 20-s window."""

    sample_rate = float(sample_rate_hz)
    if not np.isfinite(sample_rate) or sample_rate <= 0.0:
        raise ValueError("sample_rate_hz must be positive and finite")
    matrix = np.asarray(channel_samples, dtype=float)
    if matrix.ndim != 2:
        raise ValueError("channel_samples must have shape (channels, samples)")
    input_start = int(sample_start_index)
    input_end = input_start + matrix.shape[1] if sample_end_index is None else int(sample_end_index)
    if input_end != input_start + matrix.shape[1]:
        raise ValueError("sample indices must exactly describe channel_samples")

    window_samples = int(round(TRACKER_WINDOW_SECONDS * sample_rate))
    window_start = input_start + max(0, matrix.shape[1] - window_samples)
    atomic_window = np.array(matrix[:, -window_samples:], dtype=float, copy=True)
    atomic_window.setflags(write=False)
    base = {
        "schema_version": TRACKER_SCHEMA_VERSION,
        "stream_generation": stream_generation,
        "tracker_sequence_id": int(tracker_sequence_id),
        "sample_start_index": int(window_start),
        "sample_end_index": int(input_end),
        "sample_index_interval": "start_inclusive_end_exclusive",
        "sample_rate_hz": sample_rate,
        "window_seconds": TRACKER_WINDOW_SECONDS,
        "window_samples": window_samples,
        "captured_channel_count": int(min(16, atomic_window.shape[0])),
        "captured_sample_count": int(atomic_window.shape[1]),
        "source_kind": str(source_kind),
        "source_identity": str(source_identity or source_description or source_kind),
        "source_description": str(source_description or source_kind),
        "signal_source": "dashboard_data_raw_pre_notch_uv",
        "signal_filter": "raw_pre_notch",
        "update_hz": TRACKER_UPDATE_HZ,
        "grid_resolution_hz": TRACKER_GRID_RESOLUTION_HZ,
        "candidate_batch_size": TRACKER_CANDIDATE_BATCH_SIZE,
        "channel_aggregation": "mean_of_per_channel_search_band_normalized_power_profiles",
        "diagnostic_power_aggregation": "arithmetic_mean_valid_channel_linear_power",
        "peak_refinement": "three_point_parabolic_log_shared_score",
        "quality_definition": {
            "minimum_prominence_db": TRACKER_MIN_PROMINENCE_DB,
            "minimum_distinct_peak_margin_db": TRACKER_MIN_DISTINCT_PEAK_MARGIN_DB,
            "distinct_peak_separation_hz": TRACKER_DISTINCT_PEAK_SEPARATION_HZ,
            "search_edge_is_secure": False,
        },
    }
    if atomic_window.shape[1] < window_samples:
        return {
            **base,
            "status": "waiting",
            "status_message": "Waiting for 20.0 s of raw data",
            "estimates": {
                f"{nominal:g}": {
                    "status": "waiting",
                    "nominal_frequency_hz": nominal,
                    "candidate_frequency_hz": None,
                }
                for nominal in TRACKER_SEARCH_RANGES_HZ
            },
        }

    unavailable = {int(channel) for channel in unavailable_channels}
    channel_valid = np.all(np.isfinite(atomic_window), axis=1)
    for channel_index in range(channel_valid.size):
        if channel_index + 1 in unavailable:
            channel_valid[channel_index] = False
    valid_count = int(np.count_nonzero(channel_valid))
    if valid_count == 0:
        return {
            **base,
            "status": "unavailable",
            "status_message": "Coherent-frequency candidate unavailable",
            "estimates": {
                f"{nominal:g}": {
                    "status": "unavailable",
                    "nominal_frequency_hz": nominal,
                    "candidate_frequency_hz": None,
                }
                for nominal in TRACKER_SEARCH_RANGES_HZ
            },
        }

    valid_matrix = atomic_window[channel_valid]
    centered = valid_matrix - np.mean(valid_matrix, axis=1, keepdims=True)
    hann = np.hanning(window_samples)
    locks = {float(key): float(value) for key, value in (locked_frequencies_hz or {}).items()}
    estimates = {}
    for nominal in TRACKER_SEARCH_RANGES_HZ:
        grid = _candidate_grid(nominal)
        shared_score, ordinary_power, channel_power = _frequency_profiles(
            centered, hann, grid, sample_rate
        )
        broad = _peak_description(grid, shared_score, ordinary_power)
        locked = locks.get(nominal)
        local = None
        if locked is not None and np.isfinite(locked):
            allowed = np.abs(grid - locked) <= TRACKER_LOCAL_HALF_WIDTH_HZ + 1e-12
            local = _peak_description(grid, shared_score, ordinary_power, allowed=allowed)
        selected = local or broad
        if broad is None or selected is None:
            estimates[f"{nominal:g}"] = {
                "status": "unavailable",
                "nominal_frequency_hz": nominal,
                "candidate_frequency_hz": None,
                "valid_channel_count": valid_count,
            }
            continue
        estimates[f"{nominal:g}"] = {
            "status": "candidate",
            "nominal_frequency_hz": nominal,
            "candidate_frequency_hz": broad["frequency_hz"],
            "candidate_score": broad["shared_score"],
            "candidate_ordinary_mean_power_uv2": broad["ordinary_mean_power_uv2"],
            "candidate_prominence_db": broad["prominence_db"],
            "candidate_distinct_peak_margin_db": broad["distinct_peak_margin_db"],
            "candidate_at_search_edge": broad["at_search_edge"],
            "tracking_candidate_frequency_hz": selected["frequency_hz"],
            "tracking_candidate_score": selected["shared_score"],
            "prominence_db": selected["prominence_db"],
            "distinct_peak_margin_db": selected["distinct_peak_margin_db"],
            "at_search_edge": selected["at_search_edge"],
            "quality_secure": selected["quality_secure"],
            "quality_label": selected["quality_label"],
            "search_mode": "locked_local" if local is not None else "broad_acquisition",
            "local_search_range_hz": (
                [max(TRACKER_SEARCH_RANGES_HZ[nominal][0], locked - TRACKER_LOCAL_HALF_WIDTH_HZ),
                 min(TRACKER_SEARCH_RANGES_HZ[nominal][1], locked + TRACKER_LOCAL_HALF_WIDTH_HZ)]
                if local is not None
                else None
            ),
            "search_range_hz": list(TRACKER_SEARCH_RANGES_HZ[nominal]),
            "grid_resolution_hz": TRACKER_GRID_RESOLUTION_HZ,
            "valid_channel_count": valid_count,
            "temporary_channel_power_shape": list(channel_power.shape),
            "sample_start_index": int(window_start),
            "sample_end_index": int(input_end),
            "stream_generation": stream_generation,
            "tracker_sequence_id": int(tracker_sequence_id),
        }

    return {
        **base,
        "status": "candidate",
        "status_message": "Coherent-frequency candidates calculated",
        "estimates": estimates,
    }


@dataclass
class _LockState:
    lifecycle_state: str = "ACQUIRING"
    locked_frequency_hz: float | None = None
    confirmation_candidates_hz: list[float] = field(default_factory=list)
    valid_candidate_history_hz: list[float] = field(default_factory=list)
    consecutive_poor_updates: int = 0


class CoherentFrequencyLockController:
    """Convert raw candidates into stable held Flightdeck target frequencies."""

    def __init__(self) -> None:
        self._states = {nominal: _LockState() for nominal in TRACKER_SEARCH_RANGES_HZ}

    @property
    def locked_frequencies_hz(self) -> dict[float, float]:
        return {
            nominal: state.locked_frequency_hz
            for nominal, state in self._states.items()
            if state.locked_frequency_hz is not None
        }

    @staticmethod
    def _append_bounded(values: list[float], value: float, maximum: int) -> None:
        values.append(float(value))
        del values[:-maximum]

    def update(self, candidate_snapshot: dict) -> dict:
        estimates = candidate_snapshot.get("estimates", {})
        published = {}
        for nominal, state in self._states.items():
            key = f"{nominal:g}"
            candidate = dict(estimates.get(key, {}))
            selected_value = candidate.get("tracking_candidate_frequency_hz")
            selected = float(selected_value) if selected_value is not None else None
            secure = bool(candidate.get("quality_secure")) and selected is not None and np.isfinite(selected)
            if state.locked_frequency_hz is None:
                if secure:
                    state.consecutive_poor_updates = 0
                    if (
                        state.confirmation_candidates_hz
                        and abs(selected - state.confirmation_candidates_hz[-1])
                        > TRACKER_CONFIRMATION_TOLERANCE_HZ
                    ):
                        state.confirmation_candidates_hz = [selected]
                    else:
                        self._append_bounded(
                            state.confirmation_candidates_hz,
                            selected,
                            TRACKER_CONFIRMATION_UPDATES,
                        )
                    self._append_bounded(
                        state.valid_candidate_history_hz,
                        selected,
                        TRACKER_ROBUST_HISTORY_LENGTH,
                    )
                    if len(state.confirmation_candidates_hz) >= TRACKER_CONFIRMATION_UPDATES:
                        state.locked_frequency_hz = float(np.median(state.confirmation_candidates_hz))
                        state.lifecycle_state = "LOCKED"
                    else:
                        state.lifecycle_state = "ACQUIRING"
                else:
                    state.consecutive_poor_updates += 1
                    state.confirmation_candidates_hz.clear()
                    state.lifecycle_state = (
                        "WEAK"
                        if state.consecutive_poor_updates >= TRACKER_LOST_AFTER_POOR_UPDATES
                        else "ACQUIRING"
                    )
            elif secure:
                state.consecutive_poor_updates = 0
                self._append_bounded(
                    state.valid_candidate_history_hz,
                    selected,
                    TRACKER_ROBUST_HISTORY_LENGTH,
                )
                robust_candidate = float(np.median(state.valid_candidate_history_hz))
                state.locked_frequency_hz = float(
                    TRACKER_LOCK_OLD_WEIGHT * state.locked_frequency_hz
                    + (1.0 - TRACKER_LOCK_OLD_WEIGHT) * robust_candidate
                )
                state.lifecycle_state = "LOCKED"
            else:
                state.consecutive_poor_updates += 1
                if state.consecutive_poor_updates >= TRACKER_LOST_AFTER_POOR_UPDATES:
                    state.locked_frequency_hz = None
                    state.confirmation_candidates_hz.clear()
                    state.valid_candidate_history_hz.clear()
                    state.lifecycle_state = "WEAK"

            locked = state.locked_frequency_hz
            candidate.update({
                "lifecycle_state": state.lifecycle_state,
                "locked_frequency_hz": locked,
                "estimated_frequency_hz": locked,
                "offset_hz": float(locked - nominal) if locked is not None else None,
                "active_frequency_hz": float(locked if locked is not None else nominal),
                "using_nominal_fallback": locked is None,
                "confirmation_count": len(state.confirmation_candidates_hz),
                "confirmation_required": TRACKER_CONFIRMATION_UPDATES,
                "consecutive_poor_updates": state.consecutive_poor_updates,
                "candidate_history_hz": list(state.valid_candidate_history_hz),
                "robustification": "median_latest_5_then_0.8_old_plus_0.2_median",
                "status": state.lifecycle_state.lower(),
            })
            published[key] = candidate

        tracked_50 = published["50"].get("locked_frequency_hz")
        sample_rate = float(candidate_snapshot.get("sample_rate_hz") or 0.0)
        alias_prediction = None
        if (
            tracked_50 is not None
            and published["50"].get("lifecycle_state") == "LOCKED"
            and np.isfinite(sample_rate)
            and sample_rate > 0.0
        ):
            alias_prediction = predict_mains_harmonic_alias_targets(
                tracked_50,
                sample_rate,
            )
            # Compatibility value for existing contextual alias-comparison readers.
            alias_prediction["predicted_alias_hz"] = alias_prediction["targets"]["H2"]["frequency_hz"]
            tracked_25 = published["25"].get("locked_frequency_hz")
            alias_prediction["locked_25_difference_hz"] = (
                float(tracked_25) - alias_prediction["predicted_alias_hz"]
                if tracked_25 is not None
                else None
            )
        states = {item["lifecycle_state"] for item in published.values()}
        overall = "LOCKED" if states == {"LOCKED"} else "WEAK" if "WEAK" in states else "ACQUIRING"
        return {
            **candidate_snapshot,
            "status": overall.lower(),
            "status_message": f"Coherent-frequency tracker {overall.lower()}",
            "lifecycle_state": overall,
            "estimates": published,
            "alias_prediction": alias_prediction,
            "lock_policy": {
                "confirmation_updates": TRACKER_CONFIRMATION_UPDATES,
                "confirmation_tolerance_hz": TRACKER_CONFIRMATION_TOLERANCE_HZ,
                "local_half_width_hz": TRACKER_LOCAL_HALF_WIDTH_HZ,
                "robust_history_length": TRACKER_ROBUST_HISTORY_LENGTH,
                "old_lock_weight": TRACKER_LOCK_OLD_WEIGHT,
                "lost_after_poor_updates": TRACKER_LOST_AFTER_POOR_UPDATES,
            },
        }
