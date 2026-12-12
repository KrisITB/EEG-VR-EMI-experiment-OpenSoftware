"""Deterministic known-answer validation for continuous filter windowing.

This is a developer-only method harness.  It deliberately does not participate
in ordinary extraction or production Run-feature generation.
"""

from __future__ import annotations

import hashlib
import json
import math
import statistics
from dataclasses import dataclass
from functools import lru_cache
from typing import Iterable

import numpy as np
from scipy import signal

from eeg.analysis.components import build_component_registry
from eeg.analysis.features import whole_head_db
from eeg.analysis.processing import LOWPASS_HZ, filter_continuous, slice_retained_epoch
from eeg.analysis.spectral import welch_density, welch_policy
from eeg.analysis.target_power import integrate_target_window


SAMPLE_RATES = (125, 250)
# the two context-requiring filtered forms. The no-notch
# and BrainFlow variants were deleted; raw needs no filter context.
PIPELINES = (
    "highpass_notch",
    "highpass_notch_lowpass40",
)
GUARD_GRID_S = (0.0, 0.05, 0.10, 0.20, 0.25, 0.50, 0.75, 1.0, 1.5, 2.0, 3.0, 5.0, 8.0)
TOLERANCES_DB = (0.10, 0.05, 0.01)
TARGET_SECONDS = 10.0
REFERENCE_CONTEXT_S = 30.0
GENEROUS_CONTEXT_S = 12.0
FILE_MARGIN_S = 16.0


@dataclass(frozen=True)
class ValidationCase:
    case_id: str
    profile: str
    target_condition_hz: int | None = None
    before_condition_hz: int | None = None
    after_condition_hz: int | None = None


CASES = (
    ValidationCase("stationary_multitone", "A"),
    ValidationCase("realistic_target_72", "B", 72, 120, 80),
    ValidationCase("realistic_target_80", "B", 80, 72, 90),
    ValidationCase("realistic_target_90", "B", 90, 80, 120),
    ValidationCase("realistic_target_120", "B", 120, 90, 72),
    ValidationCase("amplitude_phase_discontinuity", "C"),
    ValidationCase("low_frequency_dc_step", "D"),
)


def candidate_welch_density(epoch_uv: np.ndarray, sample_rate_hz: int) -> dict:
    """Frozen Welch geometry applied to an exact full retained 10-second epoch."""

    sample_rate = int(sample_rate_hz)
    policy = welch_policy(sample_rate)
    data = np.asarray(epoch_uv, dtype="<f8")
    expected = sample_rate * 10
    if data.shape != (16, expected) or not np.isfinite(data).all():
        raise ValueError("Candidate Welch requires an exact finite 10-second 16-channel epoch")
    window = signal.windows.hann(policy["nperseg"], sym=False).astype("<f8")
    frequencies, density = signal.welch(
        data,
        fs=float(sample_rate),
        window=window,
        nperseg=policy["nperseg"],
        noverlap=policy["noverlap"],
        nfft=policy["nfft"],
        detrend="constant",
        return_onesided=True,
        scaling="density",
        axis=-1,
        average="mean",
    )
    expected_grid = np.arange(len(frequencies), dtype="<f8") * 0.25
    if not np.array_equal(frequencies, expected_grid):
        raise ValueError("Candidate Welch frequency grid differs from 0.25 Hz")
    step = policy["nperseg"] - policy["noverlap"]
    starts = list(range(0, expected - policy["nperseg"] + 1, step))
    if len(starts) != 4:
        raise ValueError("Candidate Welch must use exactly four segments")
    return {
        "frequencies_hz": np.asarray(frequencies, dtype="<f8"),
        "psd_uv2_per_hz": np.asarray(density, dtype="<f8"),
        "window": window,
        "segment_starts": starts,
        "policy": policy,
    }


def filter_genuinely_contiguous(
    values_uv: np.ndarray,
    sample_rate_hz: int,
    pipeline: str,
    *,
    source_indices: np.ndarray,
) -> np.ndarray:
    """Use the production filter owner only after proving source contiguity."""

    data = np.asarray(values_uv, dtype="<f8")
    indices = np.asarray(source_indices)
    if pipeline not in PIPELINES:
        raise ValueError("Validation supports only current context-requiring pipelines")
    if data.ndim != 2 or data.shape[0] != 16 or data.shape[1] != len(indices):
        raise ValueError("Signal/source-index shape mismatch")
    if len(indices) < 2 or not np.array_equal(np.diff(indices), np.ones(len(indices) - 1, dtype=indices.dtype)):
        raise ValueError("Continuous filtering cannot cross an artificial retained-epoch concatenation")
    if not np.isfinite(data).all():
        raise ValueError("Continuous filter input must be finite")
    return filter_continuous(
        data, int(sample_rate_hz), pipeline, source_indices=indices
    )


def _registry_targets(sample_rate_hz: int) -> list[dict]:
    path = "wireless" if int(sample_rate_hz) == 125 else "sd"
    rows = []
    for component in build_component_registry()["components"]:
        rows.append(
            {
                "component_id": component["component_id"],
                "pathway": path,
                "physical_frequency_hz": float(component["physical_frequency_hz"]),
                "target_hz": float(component["aliases_hz"][path]),
                "supplemental": False,
            }
        )
    return rows


def coordinate_groups(sample_rate_hz: int) -> list[dict]:
    groups: dict[float, list[str]] = {}
    for row in _registry_targets(sample_rate_hz):
        if not row["supplemental"]:
            groups.setdefault(row["target_hz"], []).append(row["component_id"])
    return [
        {"target_hz": coordinate, "component_ids": sorted(component_ids)}
        for coordinate, component_ids in sorted(groups.items())
    ]


def _samples(seconds: float, sample_rate_hz: int) -> int:
    return int(np.rint(float(seconds) * int(sample_rate_hz)))


def _times(start_s: float, stop_s: float, sample_rate_hz: int) -> np.ndarray:
    count = _samples(stop_s - start_s, sample_rate_hz)
    return float(start_s) + np.arange(count, dtype="<f8") / float(sample_rate_hz)


def _all_coordinates(sample_rate_hz: int) -> tuple[float, ...]:
    # Supplemental 1/5/50-Hz tones stress the high-pass and notch even though
    # they are not H1-H3 target coordinates and therefore are not promoted to
    # decision target-power metrics (50 Hz is intentionally nulled by primary).
    return tuple(
        sorted({row["target_hz"] for row in _registry_targets(sample_rate_hz)} | {1.0, 5.0, 50.0})
    )


def _tone_bank(
    times_s: np.ndarray,
    sample_rate_hz: int,
    *,
    condition_hz: int | None = None,
    amplitude_scale: float = 1.0,
    phase_shift: float = 0.0,
) -> np.ndarray:
    """Deterministic, non-identical 16-channel signal with registry-owned tones."""

    registry = build_component_registry()["components"]
    path = "wireless" if int(sample_rate_hz) == 125 else "sd"
    active = {
        float(row["aliases_hz"][path]): int(row["harmonic"])
        for row in registry
        if condition_hz is not None and int(row["active_condition_hz"]) == condition_hz
    }
    coordinates = _all_coordinates(sample_rate_hz)
    channels = np.arange(16, dtype="<f8")[:, None]
    result = np.zeros((16, len(times_s)), dtype="<f8")
    for tone_index, frequency in enumerate(coordinates):
        base = 0.32 + 0.025 * ((tone_index % 7) + 1)
        if frequency in active:
            base += 1.15 / float(active[frequency])
        channel_scale = 0.78 + 0.035 * channels
        phase = phase_shift + 0.071 * channels + 0.113 * tone_index
        result += amplitude_scale * base * channel_scale * np.sin(
            2.0 * np.pi * frequency * times_s[None, :] + phase
        )
    return np.asarray(result, dtype="<f8")


def _target_signal(case: ValidationCase, times_s: np.ndarray, sample_rate_hz: int) -> np.ndarray:
    return _tone_bank(
        times_s,
        sample_rate_hz,
        condition_hz=case.target_condition_hz,
    )


def _outside_signal(
    case: ValidationCase,
    times_s: np.ndarray,
    sample_rate_hz: int,
    *,
    side: str,
) -> np.ndarray:
    if case.profile == "A":
        return _target_signal(case, times_s, sample_rate_hz)
    if case.profile == "B":
        condition = case.before_condition_hz if side == "pre" else case.after_condition_hz
        return _tone_bank(times_s, sample_rate_hz, condition_hz=condition)
    if case.profile == "C":
        return _tone_bank(
            times_s,
            sample_rate_hz,
            amplitude_scale=0.05 if side == "pre" else 25.0,
            phase_shift=-1.1 if side == "pre" else 1.7,
        )
    target = _target_signal(case, times_s, sample_rate_hz)
    channels = np.arange(16, dtype="<f8")[:, None]
    # Deliberately non-physiological large step: Profile D is a numerical
    # stress bound, not a model of biological EEG or expected refresh EMI.
    offset = (-9000.0 if side == "pre" else 11000.0) * (0.85 + 0.02 * channels)
    slow_phase = 0.17 * channels + (-0.8 if side == "pre" else 1.2)
    slow = 4000.0 * np.sin(2.0 * np.pi * 0.23 * times_s[None, :] + slow_phase)
    return np.asarray(target + offset + slow, dtype="<f8")


def _piecewise_signal(
    case: ValidationCase,
    sample_rate_hz: int,
    pre_context_s: float,
    post_context_s: float,
) -> tuple[np.ndarray, np.ndarray, slice]:
    start_s = -float(pre_context_s) - FILE_MARGIN_S
    stop_s = TARGET_SECONDS + float(post_context_s) + FILE_MARGIN_S
    times_s = _times(start_s, stop_s, sample_rate_hz)
    values = _target_signal(case, times_s, sample_rate_hz)
    pre = times_s < -float(pre_context_s) + 0.25 / float(sample_rate_hz)
    post = times_s >= TARGET_SECONDS + float(post_context_s) - 0.25 / float(sample_rate_hz)
    if np.any(pre):
        values[:, pre] = _outside_signal(case, times_s[pre], sample_rate_hz, side="pre")
    if np.any(post):
        values[:, post] = _outside_signal(case, times_s[post], sample_rate_hz, side="post")
    target_start = int(np.searchsorted(times_s, 0.0, side="left"))
    target_stop = target_start + _samples(TARGET_SECONDS, sample_rate_hz)
    return values, np.arange(len(times_s), dtype=np.int64), slice(target_start, target_stop)


@lru_cache(maxsize=None)
def _reference_epoch(case: ValidationCase, sample_rate_hz: int, pipeline: str) -> np.ndarray:
    times_s = _times(-REFERENCE_CONTEXT_S, TARGET_SECONDS + REFERENCE_CONTEXT_S, sample_rate_hz)
    values = _target_signal(case, times_s, sample_rate_hz)
    filtered = filter_genuinely_contiguous(
        values,
        sample_rate_hz,
        pipeline,
        source_indices=np.arange(len(times_s), dtype=np.int64),
    )
    start = _samples(REFERENCE_CONTEXT_S, sample_rate_hz)
    return np.asarray(filtered[:, start : start + _samples(TARGET_SECONDS, sample_rate_hz)], dtype="<f8")


def _target_errors(
    candidate_epoch: np.ndarray, reference_epoch: np.ndarray, sample_rate_hz: int,
    pipeline: str | None = None,
) -> list[dict]:
    candidate = candidate_welch_density(candidate_epoch, sample_rate_hz)
    reference = candidate_welch_density(reference_epoch, sample_rate_hz)
    return _psd_target_errors(candidate, reference, sample_rate_hz, pipeline)


def _psd_target_errors(
    candidate: dict, reference: dict, sample_rate_hz: int, pipeline: str | None = None,
) -> list[dict]:
    rows = []
    for target in _registry_targets(sample_rate_hz):
        # for the 40 Hz low-pass form, targets above 40 Hz are "not
        # applicable" and are not part of the filter-context validation.
        if pipeline == "highpass_notch_lowpass40" and target["target_hz"] > LOWPASS_HZ:
            continue
        candidate_power = integrate_target_window(
            candidate["psd_uv2_per_hz"], candidate["frequencies_hz"], target["target_hz"]
        )["bandpower_uv2"]
        reference_power = integrate_target_window(
            reference["psd_uv2_per_hz"], reference["frequencies_hz"], target["target_hz"]
        )["bandpower_uv2"]
        candidate_db = whole_head_db(candidate_power)
        reference_db = whole_head_db(reference_power)
        rows.append({**target, "absolute_target_power_error_db": abs(candidate_db - reference_db)})
    return rows


def compare_current_epoch_local() -> list[dict]:
    """Exercise the current production 0.75-s continuous-window implementation."""

    summaries = []
    for sample_rate in SAMPLE_RATES:
        for pipeline in PIPELINES:
            rows = []
            for case in CASES:
                values, indices, retained = _piecewise_signal(
                    case, sample_rate, 0.75, 0.75
                )
                continuous = filter_continuous(
                    values, sample_rate, pipeline, source_indices=indices
                )
                isolated = slice_retained_epoch(
                    continuous, sample_rate, retained.start, retained.stop
                )
                gold = _reference_epoch(case, sample_rate, pipeline)
                errors = _psd_target_errors(
                    welch_density(isolated, sample_rate),
                    welch_density(gold, sample_rate),
                    sample_rate,
                    pipeline,
                )
                rows.append({"case_id": case.case_id, "profile": case.profile, "target_errors": errors})
            flattened = [
                target["absolute_target_power_error_db"]
                for row in rows for target in row["target_errors"]
            ]
            summaries.append(
                {
                    "sample_rate_hz": sample_rate,
                    "pipeline": pipeline,
                    "maximum_target_power_error_db": max(flattened),
                    "median_target_power_error_db": statistics.median(flattened),
                    "worst": _worst_row(rows),
                    "analysis_seconds": 10,
                    "welch_segment_count": 4,
                }
            )
    return summaries


def evaluate_case(
    case: ValidationCase,
    sample_rate_hz: int,
    pipeline: str,
    pre_context_s: float,
    post_context_s: float,
) -> dict:
    values, indices, retained = _piecewise_signal(case, sample_rate_hz, pre_context_s, post_context_s)
    filtered = filter_genuinely_contiguous(
        values, sample_rate_hz, pipeline, source_indices=indices
    )[:, retained]
    reference = _reference_epoch(case, sample_rate_hz, pipeline)
    difference = filtered - reference
    errors = _target_errors(filtered, reference, sample_rate_hz, pipeline)
    return {
        "case_id": case.case_id,
        "profile": case.profile,
        "sample_rate_hz": int(sample_rate_hz),
        "pipeline": pipeline,
        "nominal_pre_context_s": float(pre_context_s),
        "nominal_post_context_s": float(post_context_s),
        "actual_pre_context_s": _samples(pre_context_s, sample_rate_hz) / float(sample_rate_hz),
        "actual_post_context_s": _samples(post_context_s, sample_rate_hz) / float(sample_rate_hz),
        "target_errors": errors,
        "maximum_target_power_error_db": max(row["absolute_target_power_error_db"] for row in errors),
        "median_target_power_error_db": statistics.median(row["absolute_target_power_error_db"] for row in errors),
        "waveform_rms_error_uv": float(np.sqrt(np.mean(np.square(difference)))),
        "waveform_maximum_absolute_error_uv": float(np.max(np.abs(difference))),
    }


def _finite_target_epoch(
    case: ValidationCase,
    sample_rate_hz: int,
    pipeline: str,
    start_context_s: float,
    end_context_s: float,
) -> tuple[np.ndarray, np.ndarray]:
    times_s = _times(-start_context_s, TARGET_SECONDS + end_context_s, sample_rate_hz)
    values = _target_signal(case, times_s, sample_rate_hz)
    filtered = filter_genuinely_contiguous(
        values,
        sample_rate_hz,
        pipeline,
        source_indices=np.arange(len(times_s), dtype=np.int64),
    )
    start = _samples(start_context_s, sample_rate_hz)
    retained = filtered[:, start : start + _samples(TARGET_SECONDS, sample_rate_hz)]
    return retained, _reference_epoch(case, sample_rate_hz, pipeline)


def _worst_row(case_results: Iterable[dict]) -> dict:
    candidates = []
    for result in case_results:
        for target in result["target_errors"]:
            candidates.append(
                {
                    "error_db": target["absolute_target_power_error_db"],
                    "profile": result["profile"],
                    "case_id": result["case_id"],
                    "component_id": target["component_id"],
                    "pathway": target["pathway"],
                    "target_hz": target["target_hz"],
                    "physical_frequency_hz": target["physical_frequency_hz"],
                }
            )
    return max(candidates, key=lambda row: row["error_db"])


def _thresholds(maximum_by_guard: dict[float, float]) -> dict[str, float | None]:
    guards = sorted(maximum_by_guard)
    tail_maximum = {
        guard: max(maximum_by_guard[later] for later in guards if later >= guard)
        for guard in guards
    }
    return {
        f"{tolerance:.2f}": next(
            (guard for guard in guards if tail_maximum[guard] <= tolerance), None
        )
        for tolerance in TOLERANCES_DB
    }


def run_validation() -> dict:
    """Run all deterministic guard and outer-edge known-answer cases.

    Cached per declared display-rate record digest (stats-review S3 pattern): the cases sit at
    the registry's target coordinates, which the declared record sets.
    """

    from eeg.analysis.declared_rates import load_declared_rates

    return _run_validation_for_digest(load_declared_rates().record_digest)


@lru_cache(maxsize=2)
def _run_validation_for_digest(record_digest: str) -> dict:

    guard_summaries = []
    outer_summaries = []
    all_case_results = []
    for sample_rate in SAMPLE_RATES:
        for pipeline in PIPELINES:
            direction_results: dict[str, dict[float, list[dict]]] = {
                "pre": {}, "post": {}, "symmetric": {}
            }
            for guard in GUARD_GRID_S:
                configurations = {
                    "pre": (guard, GENEROUS_CONTEXT_S),
                    "post": (GENEROUS_CONTEXT_S, guard),
                    "symmetric": (guard, guard),
                }
                for direction, (pre, post) in configurations.items():
                    results = [
                        evaluate_case(case, sample_rate, pipeline, pre, post)
                        for case in CASES
                    ]
                    direction_results[direction][guard] = results
                    all_case_results.extend(results)
            summary = {"sample_rate_hz": sample_rate, "pipeline": pipeline}
            for direction, by_guard in direction_results.items():
                maxima = {
                    guard: max(result["maximum_target_power_error_db"] for result in results)
                    for guard, results in by_guard.items()
                }
                summary[f"{direction}_maximum_error_db_by_guard"] = maxima
                summary[f"{direction}_thresholds_s"] = _thresholds(maxima)
                summary[f"{direction}_worst_at_zero"] = _worst_row(by_guard[0.0])
            guard_summaries.append(summary)

            outer = {"sample_rate_hz": sample_rate, "pipeline": pipeline}
            for edge in ("start", "end"):
                maxima = {}
                worst_by_guard = {}
                for guard in GUARD_GRID_S:
                    rows = []
                    for case in CASES:
                        start_context = guard if edge == "start" else GENEROUS_CONTEXT_S
                        end_context = guard if edge == "end" else GENEROUS_CONTEXT_S
                        retained, reference = _finite_target_epoch(
                            case, sample_rate, pipeline, start_context, end_context
                        )
                        errors = _target_errors(retained, reference, sample_rate, pipeline)
                        rows.append(
                            {
                                "case_id": case.case_id,
                                "profile": case.profile,
                                "target_errors": errors,
                            }
                        )
                    maxima[guard] = max(
                        target["absolute_target_power_error_db"]
                        for row in rows for target in row["target_errors"]
                    )
                    worst_by_guard[guard] = _worst_row(rows)
                outer[f"{edge}_maximum_error_db_by_guard"] = maxima
                outer[f"{edge}_thresholds_s"] = _thresholds(maxima)
                outer[f"{edge}_worst_at_zero"] = worst_by_guard[0.0]
            outer_summaries.append(outer)

    zero_results = [
        row for row in all_case_results
        if row["nominal_post_context_s"] == 0.0 and row["nominal_pre_context_s"] == GENEROUS_CONTEXT_S
    ]
    long_results = [
        row for row in all_case_results
        if row["nominal_post_context_s"] == 8.0 and row["nominal_pre_context_s"] == GENEROUS_CONTEXT_S
    ]
    stationary = [row for row in all_case_results if row["profile"] == "A"]
    payload = {
        "schema_version": "filter_window_known_answer.v1",
        "sample_rates_hz": list(SAMPLE_RATES),
        "pipelines": list(PIPELINES),
        "guard_grid_s": list(GUARD_GRID_S),
        "guard_rounding": "nearest_integer_sample_per_sample_rate",
        "profiles": {
            "A": "stationary multi-tone",
            "B": "registry-based realistic condition transition",
            "C": "amplitude/phase discontinuity numerical stress",
            "D": "low-frequency/DC-step numerical stress",
        },
        "coordinate_groups": {
            str(rate): coordinate_groups(rate) for rate in SAMPLE_RATES
        },
        "guard_summaries": guard_summaries,
        "outer_edge_summaries": outer_summaries,
        "diagnostics": {
            "stationary_maximum_target_error_db": max(
                row["maximum_target_power_error_db"] for row in stationary
            ),
            "zero_post_context_maximum_target_error_db": max(
                row["maximum_target_power_error_db"] for row in zero_results
            ),
            "eight_second_post_context_maximum_target_error_db": max(
                row["maximum_target_power_error_db"] for row in long_results
            ),
            "worst_zero_post_context": _worst_row(zero_results),
            "maximum_waveform_rms_error_uv": max(row["waveform_rms_error_uv"] for row in all_case_results),
            "maximum_waveform_absolute_error_uv": max(
                row["waveform_maximum_absolute_error_uv"] for row in all_case_results
            ),
        },
    }
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False)
    payload["deterministic_sha256"] = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    return payload
