"""Pure phase helpers shared by live diagnostics and future offline analysis."""

from __future__ import annotations

from dataclasses import dataclass
import time
from typing import Iterable, Optional

import numpy as np

from eeg.coherent_frequency import predict_mains_harmonic_alias_targets


LIVE_PHASE_FREQUENCIES_HZ = (25.0, 50.0)
PHASE_WINDOW_SECONDS = 2.0
TARGET_DIAGNOSTIC_UPDATE_HZ = 5.0
THEORETICAL_LAG_MS = 4.0
PHASE_DIAGNOSTIC_SNAPSHOT_SCHEMA_VERSION = "phase_cycle_diagnostic_snapshot.v2"
# Compatibility names for callers that explicitly request the 50-Hz default.
PHASE50_FREQUENCY_HZ = 50.0
PHASE50_WINDOW_SECONDS = PHASE_WINDOW_SECONDS
PHASE50_THEORETICAL_LAG_MS = THEORETICAL_LAG_MS
PHASE50_THEORETICAL_LAG_DEG = -72.0
CYTON_CHANNEL_INDICES = tuple(range(8))
DAISY_CHANNEL_INDICES = tuple(range(8, 16))


@dataclass(frozen=True)
class FrequencyProjection:
    """Exact Hann-windowed complex projection for one channel."""

    coefficient_uv: complex
    phase_rad: float
    amplitude_uv: float

    @property
    def phase_deg(self) -> float:
        return float(np.degrees(self.phase_rad))


@dataclass(frozen=True)
class CircularSummary:
    """Equal-observation circular mean and concentration."""

    phase_rad: float
    concentration: float


@dataclass(frozen=True)
class FoldedCycle:
    """Fixed phase-bin centres and their raw mean voltage."""

    phase_nodes_deg: tuple[float, ...]
    mean_uv: tuple[float, ...]


def wrap_phase_rad(phase_rad: float) -> float:
    """Wrap a finite phase to the signed interval [-pi, pi)."""

    value = float(phase_rad)
    if not np.isfinite(value):
        raise ValueError("phase_rad must be finite")
    return float((value + np.pi) % (2.0 * np.pi) - np.pi)


def circular_mean(phases_rad: Iterable[float]) -> Optional[CircularSummary]:
    """Return an equal-weight circular mean without amplitude weighting."""

    phases = np.asarray(list(phases_rad), dtype=float)
    phases = phases[np.isfinite(phases)]
    if phases.size == 0:
        return None
    mean_vector = np.mean(np.exp(1j * phases))
    concentration = float(np.abs(mean_vector))
    if not np.isfinite(concentration):
        return None
    return CircularSummary(
        phase_rad=wrap_phase_rad(float(np.angle(mean_vector))),
        concentration=concentration,
    )


def normalize_live_frequency_hz(value: float) -> float:
    """Return one of the two explicitly supported live diagnostic focuses."""

    frequency = float(value)
    for allowed in LIVE_PHASE_FREQUENCIES_HZ:
        if np.isclose(frequency, allowed, rtol=0.0, atol=1e-9):
            return allowed
    raise ValueError("target_frequency_hz must be 25.0 or 50.0")


def _validate_phase_frequency_hz(value: float) -> float:
    """Validate a nominal or diagnostic-only tracked target frequency."""

    frequency = float(value)
    if not np.isfinite(frequency) or frequency <= 0.0:
        raise ValueError("frequency_hz must be positive and finite")
    return frequency


def theoretical_lag_deg(
    frequency_hz: float,
    lag_ms: float = THEORETICAL_LAG_MS,
) -> float:
    """Convert a positive delay to signed phase under the live convention."""

    frequency = _validate_phase_frequency_hz(frequency_hz)
    return float(-360.0 * frequency * float(lag_ms) / 1000.0)


def _batch_exact_hann_coefficients(
    channel_samples: np.ndarray,
    *,
    sample_rate_hz: float,
    frequencies_hz: Iterable[float],
    sample_start_index: int,
) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    """Project every channel/frequency from one immutable sample matrix.

    The phase kernel uses the persistent stream-generation sample coordinate.
    Its start phase is reduced before constructing the short local kernel, so
    numerical accuracy does not degrade as the absolute sample index grows.
    """

    sample_rate = float(sample_rate_hz)
    if not np.isfinite(sample_rate) or sample_rate <= 0:
        raise ValueError("sample_rate_hz must be positive and finite")
    frequencies = np.asarray(list(frequencies_hz), dtype=float)
    if frequencies.ndim != 1 or frequencies.size == 0:
        raise ValueError("frequencies_hz must contain at least one frequency")
    if not np.all(np.isfinite(frequencies)) or np.any(frequencies < 0):
        raise ValueError("frequencies_hz must be non-negative and finite")
    matrix = np.asarray(channel_samples, dtype=float)
    if matrix.ndim != 2 or matrix.shape[1] < 2:
        raise ValueError("channel_samples must have shape (channels, samples>=2)")

    channel_valid = np.all(np.isfinite(matrix), axis=1)
    safe = np.where(channel_valid[:, None], matrix, 0.0)
    centered = safe - np.mean(safe, axis=1, keepdims=True)
    hann = np.hanning(matrix.shape[1])
    weight_sum = float(np.sum(hann))
    if weight_sum <= 0:
        raise ValueError("Hann window has no positive weight")

    local_indices = np.arange(matrix.shape[1], dtype=float)
    # Reduce the start angle itself, rather than the sample index. This remains
    # equivalent to the absolute stream coordinate for non-integer tracked
    # frequencies while avoiding very large trigonometric arguments.
    start_cycles = np.remainder(
        frequencies * float(sample_start_index) / sample_rate,
        1.0,
    )
    theta = (
        2.0
        * np.pi
        * (
            start_cycles[:, None]
            + frequencies[:, None] * local_indices[None, :] / sample_rate
        )
    )
    kernels = np.exp(-1j * theta)
    coefficients = (2.0 / weight_sum) * ((centered * hann) @ kernels.T)
    amplitudes = np.abs(coefficients)
    valid = (
        channel_valid[:, None]
        & np.isfinite(coefficients.real)
        & np.isfinite(coefficients.imag)
        & (amplitudes > 0.0)
    )
    phases = np.angle(coefficients)
    return coefficients, amplitudes, phases, valid


def exact_hann_projection(
    samples: Iterable[float],
    *,
    sample_rate_hz: float,
    frequency_hz: float,
    window_seconds: float,
    start_sample_index: int = 0,
) -> Optional[FrequencyProjection]:
    """Project the most recent complete window at an exact frequency.

    The channel mean is removed before applying a symmetric Hann window. The
    complex convention is
    ``sum(x[n] * hann[n] * exp(-j*2*pi*f*(start+n)/fs))``. Consequently, a
    positive time delay produces a negative phase shift while moving windows
    retain the stream generation's sample-index time origin.
    """

    sample_rate = float(sample_rate_hz)
    frequency = float(frequency_hz)
    duration = float(window_seconds)
    if not np.isfinite(sample_rate) or sample_rate <= 0:
        raise ValueError("sample_rate_hz must be positive and finite")
    if not np.isfinite(frequency) or frequency < 0:
        raise ValueError("frequency_hz must be non-negative and finite")
    if not np.isfinite(duration) or duration <= 0:
        raise ValueError("window_seconds must be positive and finite")

    window_samples = int(round(duration * sample_rate))
    values = np.asarray(list(samples), dtype=float)
    if values.size < window_samples:
        return None
    window_start_sample_index = int(start_sample_index) + values.size - window_samples
    values = values[-window_samples:]
    if values.size < 2 or not np.all(np.isfinite(values)):
        return None

    coefficients, amplitudes, phases, valid = _batch_exact_hann_coefficients(
        values[None, :],
        sample_rate_hz=sample_rate,
        frequencies_hz=(frequency,),
        sample_start_index=window_start_sample_index,
    )
    if not bool(valid[0, 0]):
        return None
    coefficient_uv = complex(coefficients[0, 0])
    return FrequencyProjection(
        coefficient_uv=coefficient_uv,
        phase_rad=wrap_phase_rad(float(phases[0, 0])),
        amplitude_uv=float(amplitudes[0, 0]),
    )


def fold_raw_cycle(
    samples: Iterable[float],
    *,
    sample_rate_hz: float,
    frequency_hz: float,
    window_seconds: float = PHASE_WINDOW_SECONDS,
    start_sample_index: int = 0,
) -> Optional[FoldedCycle]:
    """Mean a DC-centred raw window into five active-target phase bins.

    No frequency filter or interpolation is applied. The fixed bin centres are
    0, 72, 144, 216 and 288 degrees. Any smooth closed curve is a frontend
    presentation of these five raw means.
    """

    sample_rate = float(sample_rate_hz)
    frequency = _validate_phase_frequency_hz(frequency_hz)
    duration = float(window_seconds)
    if not np.isfinite(sample_rate) or sample_rate <= 0:
        raise ValueError("sample_rate_hz must be positive and finite")
    if not np.isfinite(duration) or duration <= 0:
        raise ValueError("window_seconds must be positive and finite")

    window_samples = int(round(duration * sample_rate))
    values = np.asarray(list(samples), dtype=float)
    if values.size < window_samples:
        return None
    window_start_sample_index = int(start_sample_index) + values.size - window_samples
    values = values[-window_samples:]
    if values.size < 2 or not np.all(np.isfinite(values)):
        return None

    centered = values - float(np.mean(values))
    local_indices = np.arange(window_samples, dtype=float)
    start_phase_deg = np.remainder(
        360.0 * frequency * float(window_start_sample_index) / sample_rate,
        360.0,
    )
    phase_deg = np.mod(
        start_phase_deg + 360.0 * frequency * local_indices / sample_rate,
        360.0,
    )
    nodes = np.arange(5, dtype=float) * 72.0
    bins = np.mod(np.floor((phase_deg + 36.0) / 72.0).astype(int), 5)
    means = np.asarray([
        float(np.mean(centered[bins == node_index]))
        if np.any(bins == node_index)
        else float("nan")
        for node_index in range(5)
    ])
    return FoldedCycle(
        phase_nodes_deg=tuple(float(node) for node in nodes),
        mean_uv=tuple(float(value) for value in means),
    )


def _batch_fold_raw_cycles(
    channel_samples: np.ndarray,
    *,
    sample_rate_hz: float,
    frequencies_hz: Iterable[float],
    sample_start_index: int,
) -> dict[float, tuple[np.ndarray, np.ndarray]]:
    """Fold all channels for each target using the same centred raw window."""

    matrix = np.asarray(channel_samples, dtype=float)
    channel_valid = np.all(np.isfinite(matrix), axis=1)
    safe = np.where(channel_valid[:, None], matrix, 0.0)
    centered = safe - np.mean(safe, axis=1, keepdims=True)
    local_indices = np.arange(matrix.shape[1], dtype=float)
    results: dict[float, tuple[np.ndarray, np.ndarray]] = {}
    for value in frequencies_hz:
        frequency = _validate_phase_frequency_hz(float(value))
        start_phase_deg = np.remainder(
            360.0 * frequency * float(sample_start_index) / float(sample_rate_hz),
            360.0,
        )
        phases = np.mod(
            start_phase_deg
            + 360.0 * frequency * local_indices / float(sample_rate_hz),
            360.0,
        )
        nodes = np.arange(5, dtype=float) * 72.0
        bins = np.mod(np.floor((phases + 36.0) / 72.0).astype(int), 5)
        folded = np.stack(
            [np.mean(centered[:, bins == node_index], axis=1) for node_index in range(5)],
            axis=1,
        )
        folded[~channel_valid, :] = np.nan
        results[frequency] = (nodes, folded)
    return results


def _degrees(phase_rad: Optional[float]) -> Optional[float]:
    return None if phase_rad is None else float(np.degrees(wrap_phase_rad(phase_rad)))


def _waiting_payload(
    *,
    sample_rate_hz: float,
    window_samples: int,
    target_frequency_hz: float,
    source_mode: str,
    window_start_sample_index: int,
) -> dict:
    frequency = normalize_live_frequency_hz(target_frequency_hz)
    return {
        "schema_version": "phase_cycle_live_diagnostic.v1",
        "status": "waiting",
        "status_message": "Waiting for 2.0 s of raw data",
        "raw_source_status": "waiting",
        "phase_reference_status": "waiting",
        "frequency_hz": frequency,
        "cycle_period_ms": 1000.0 / frequency,
        "window_seconds": PHASE_WINDOW_SECONDS,
        "window_samples": int(window_samples),
        "sample_rate_hz": float(sample_rate_hz),
        "window_start_sample_index": int(window_start_sample_index),
        "phase_time_origin": "stream_generation_sample_index_0",
        "source_mode": str(source_mode),
        "signal_source": "dashboard_data_raw_pre_notch_uv",
        "signal_filter": "raw_pre_notch",
        "phase_range": "[-180, 180)",
        "sign_convention": "positive_time_delay_is_negative_phase",
        "theoretical_lag_ms": THEORETICAL_LAG_MS,
        "theoretical_lag_deg": theoretical_lag_deg(frequency),
        "phase_nodes_deg": [],
        "fold_method": "raw_dc_centered_equal_cycle_phase_mean",
        "reference": None,
        "groups": None,
        "channels": [],
    }


def build_phase_live_diagnostic(
    channel_samples: np.ndarray,
    *,
    sample_rate_hz: float,
    target_frequency_hz: float = PHASE50_FREQUENCY_HZ,
    source_mode: str = "hardware",
    unavailable_channels: Iterable[int] = (),
    window_start_sample_index: int = 0,
    _batch: Optional[dict] = None,
) -> dict:
    """Build one raw phase-folded diagnostic with both supported references.

    ``channel_samples`` is the channel-major raw/pre-notch µV window. Exact
    projection values and direct folded nodes are calculated once per channel
    and reused for both group and channel displays.
    """

    sample_rate = float(sample_rate_hz)
    frequency = (
        normalize_live_frequency_hz(target_frequency_hz)
        if _batch is None
        else _validate_phase_frequency_hz(target_frequency_hz)
    )
    if not np.isfinite(sample_rate) or sample_rate <= 0:
        raise ValueError("sample_rate_hz must be positive and finite")
    matrix = np.asarray(channel_samples, dtype=float)
    if matrix.ndim != 2:
        raise ValueError("channel_samples must have shape (channels, samples)")
    window_samples = int(round(PHASE_WINDOW_SECONDS * sample_rate))
    if matrix.shape[1] < window_samples:
        return _waiting_payload(
            sample_rate_hz=sample_rate,
            window_samples=window_samples,
            target_frequency_hz=frequency,
            source_mode=source_mode,
            window_start_sample_index=window_start_sample_index,
        )

    window_start_sample_index = (
        int(window_start_sample_index) + matrix.shape[1] - window_samples
    )
    matrix = np.array(matrix[:, -window_samples:], dtype=float, copy=True)
    matrix.setflags(write=False)
    unavailable = {int(channel) for channel in unavailable_channels}
    if _batch is None:
        coefficients, amplitudes, phases, valid = _batch_exact_hann_coefficients(
            matrix,
            sample_rate_hz=sample_rate,
            frequencies_hz=(frequency,),
            sample_start_index=window_start_sample_index,
        )
        folded_by_frequency = _batch_fold_raw_cycles(
            matrix,
            sample_rate_hz=sample_rate,
            frequencies_hz=(frequency,),
            sample_start_index=window_start_sample_index,
        )
        frequency_index = 0
    else:
        frequencies = tuple(float(item) for item in _batch["frequencies_hz"])
        frequency_index = frequencies.index(frequency)
        coefficients = _batch["coefficients"]
        amplitudes = _batch["amplitudes"]
        phases = _batch["phases"]
        valid = _batch["valid"]
        folded_by_frequency = _batch["folded_by_frequency"]
    phase_nodes, folded_matrix = folded_by_frequency[frequency]
    projections: list[Optional[FrequencyProjection]] = []
    folded_cycles: list[Optional[FoldedCycle]] = []
    for channel_index in range(16):
        channel_available = (
            channel_index < matrix.shape[0]
            and channel_index + 1 not in unavailable
            and bool(valid[channel_index, frequency_index])
        )
        fold_available = (
            channel_index < matrix.shape[0]
            and channel_index + 1 not in unavailable
            and np.all(np.isfinite(folded_matrix[channel_index]))
        )
        if not channel_available:
            projections.append(None)
        else:
            projections.append(FrequencyProjection(
                coefficient_uv=complex(coefficients[channel_index, frequency_index]),
                phase_rad=wrap_phase_rad(float(phases[channel_index, frequency_index])),
                amplitude_uv=float(amplitudes[channel_index, frequency_index]),
            ))
        if not fold_available:
            folded_cycles.append(None)
        else:
            folded_cycles.append(FoldedCycle(
                phase_nodes_deg=tuple(float(node) for node in phase_nodes),
                mean_uv=tuple(float(item) for item in folded_matrix[channel_index]),
            ))

    phase_nodes_deg = next(
        (list(cycle.phase_nodes_deg) for cycle in folded_cycles if cycle is not None),
        [],
    )
    reference_inputs = [
        projections[index].phase_rad
        for index in CYTON_CHANNEL_INDICES
        if projections[index] is not None
    ]
    reference = circular_mean(reference_inputs)
    relative_phases: list[Optional[float]] = [
        (
            wrap_phase_rad(projection.phase_rad - reference.phase_rad)
            if projection is not None and reference is not None
            else None
        )
        for projection in projections
    ]
    relative_coefficients: list[Optional[complex]] = [
        (
            projection.coefficient_uv * np.exp(-1j * reference.phase_rad)
            if projection is not None and reference is not None
            else None
        )
        for projection in projections
    ]

    channels = []
    for channel_index, (projection, relative_coefficient, folded) in enumerate(
        zip(projections, relative_coefficients, folded_cycles)
    ):
        group = "cyton" if channel_index in CYTON_CHANNEL_INDICES else "daisy"
        channels.append({
            "channel": channel_index + 1,
            "group": group,
            "status": "available" if folded is not None else "unavailable",
            "phase_status": "available" if projection is not None else "unavailable",
            "phase_deg": _degrees(projection.phase_rad) if projection is not None else None,
            "relative_phase_deg": _degrees(relative_phases[channel_index]),
            "amplitude_uv": projection.amplitude_uv if projection is not None else None,
            "coefficient_uv": (
                {
                    "real": float(projection.coefficient_uv.real),
                    "imag": float(projection.coefficient_uv.imag),
                }
                if projection is not None
                else None
            ),
            "relative_coefficient_uv": (
                {
                    "real": float(relative_coefficient.real),
                    "imag": float(relative_coefficient.imag),
                }
                if relative_coefficient is not None
                else None
            ),
            "folded_uv": list(folded.mean_uv) if folded is not None else None,
        })

    groups = {}
    for group_name, indices in (
        ("cyton", CYTON_CHANNEL_INDICES),
        ("daisy", DAISY_CHANNEL_INDICES),
    ):
        group_stream_phases = [
            projections[index].phase_rad
            for index in indices
            if projections[index] is not None
        ]
        group_amplitudes = [
            projections[index].amplitude_uv
            for index in indices
            if projections[index] is not None
        ]
        group_relative_coefficients = [
            relative_coefficients[index]
            for index in indices
            if relative_coefficients[index] is not None
        ]
        group_stream_coefficients = [
            projections[index].coefficient_uv
            for index in indices
            if projections[index] is not None
        ]
        group_folded = [
            folded_cycles[index].mean_uv
            for index in indices
            if folded_cycles[index] is not None
        ]
        stream_summary = circular_mean(group_stream_phases)
        relative_group_phase = (
            0.0
            if group_name == "cyton" and reference is not None
            else wrap_phase_rad(stream_summary.phase_rad - reference.phase_rad)
            if stream_summary is not None and reference is not None
            else None
        )
        mean_amplitude = (
            float(np.mean(group_amplitudes)) if group_amplitudes else None
        )
        coherent_component = (
            complex(np.mean(np.asarray(group_relative_coefficients, dtype=complex)))
            if group_relative_coefficients
            else None
        )
        stream_component = (
            complex(np.mean(np.asarray(group_stream_coefficients, dtype=complex)))
            if group_stream_coefficients
            else None
        )
        operator_component = (
            complex(mean_amplitude * np.exp(1j * relative_group_phase))
            if mean_amplitude is not None and relative_group_phase is not None
            else None
        )
        stream_operator_component = (
            complex(mean_amplitude * np.exp(1j * stream_summary.phase_rad))
            if mean_amplitude is not None and stream_summary is not None
            else None
        )
        def serialize_component(component: Optional[complex], definition: str) -> Optional[dict]:
            if component is None:
                return None
            return {
                "real_uv": float(component.real),
                "imag_uv": float(component.imag),
                "amplitude_uv": float(abs(component)),
                "phase_deg": _degrees(float(np.angle(component))),
                "contributing_channels": len(group_stream_phases),
                "definition": definition,
            }
        groups[group_name] = {
            "phase_deg": _degrees(relative_group_phase),
            "stream_phase_deg": (
                _degrees(stream_summary.phase_rad) if stream_summary is not None else None
            ),
            "mean_amplitude_uv": mean_amplitude,
            "amplitude_definition": "arithmetic_mean_valid_channel_target_amplitudes",
            "phase_definition": "equal_weight_circular_mean_valid_channel_phases",
            "concentration": (
                stream_summary.concentration if stream_summary is not None else None
            ),
            "contributing_channels": len(group_stream_phases),
            "operator_component": serialize_component(
                operator_component,
                "group_mean_amplitude_at_equal_weight_relative_phase",
            ),
            "stream_operator_component": serialize_component(
                stream_operator_component,
                "group_mean_amplitude_at_equal_weight_stream_phase",
            ),
            "coherent_component": (
                {
                    "real_uv": float(coherent_component.real),
                    "imag_uv": float(coherent_component.imag),
                    "amplitude_uv": float(abs(coherent_component)),
                    "phase_deg": (
                        _degrees(float(np.angle(coherent_component)))
                        if abs(coherent_component) > 0.0
                        else None
                    ),
                    "contributing_channels": len(group_relative_coefficients),
                    "definition": "amplitude_weighted_coherent_resultant_relative",
                }
                if coherent_component is not None
                else None
            ),
            "stream_component": (
                {
                    "real_uv": float(stream_component.real),
                    "imag_uv": float(stream_component.imag),
                    "amplitude_uv": float(abs(stream_component)),
                    "phase_deg": (
                        _degrees(float(np.angle(stream_component)))
                        if abs(stream_component) > 0.0
                        else None
                    ),
                    "contributing_channels": len(group_stream_coefficients),
                    "definition": "amplitude_weighted_coherent_resultant_stream_time",
                }
                if stream_component is not None
                else None
            ),
            "folded_uv": (
                np.mean(np.asarray(group_folded, dtype=float), axis=0).tolist()
                if group_folded
                else None
            ),
            "folded_contributing_channels": len(group_folded),
        }

    reference_established = reference is not None
    return {
        "schema_version": "phase_cycle_live_diagnostic.v1",
        "status": "established",
        "status_message": f"Live {frequency:g}-Hz raw cycle diagnostic",
        "raw_source_status": "established",
        "phase_reference_status": "established" if reference_established else "unavailable",
        "frequency_hz": frequency,
        "cycle_period_ms": 1000.0 / frequency,
        "window_seconds": PHASE_WINDOW_SECONDS,
        "window_samples": window_samples,
        "sample_rate_hz": sample_rate,
        "window_start_sample_index": int(window_start_sample_index),
        "phase_time_origin": "stream_generation_sample_index_0",
        "source_mode": str(source_mode),
        "signal_source": "dashboard_data_raw_pre_notch_uv",
        "signal_filter": "raw_pre_notch",
        "phase_range": "[-180, 180)",
        "sign_convention": "positive_time_delay_is_negative_phase",
        "theoretical_lag_ms": THEORETICAL_LAG_MS,
        "theoretical_lag_deg": theoretical_lag_deg(frequency),
        "phase_nodes_deg": phase_nodes_deg,
        "fold_method": "raw_dc_centered_equal_cycle_phase_mean",
        "reference": (
            {
                "definition": "equal_weight_circular_mean_ch1_ch8",
                "phase_deg": _degrees(reference.phase_rad),
                "concentration": reference.concentration,
            }
            if reference is not None
            else None
        ),
        "groups": groups,
        "channels": channels,
    }


def _raw_span_boundaries(
    frequency_hz: float,
    *,
    sample_rate_hz: float,
    window_start_sample_index: int,
    sample_end_index: int,
) -> dict[str, dict]:
    """Describe actual sample support for the latest 1×/2×/4× target spans."""

    frequency = _validate_phase_frequency_hz(frequency_hz)
    sample_rate = float(sample_rate_hz)
    result = {}
    for cycle_span in (1, 2, 4):
        span_samples_exact = cycle_span * sample_rate / frequency
        span_start_coordinate = float(sample_end_index) - span_samples_exact
        span_start_index = max(
            int(window_start_sample_index),
            int(np.ceil(span_start_coordinate - 1e-12)),
        )
        sample_indices = np.arange(span_start_index, int(sample_end_index), dtype=float)
        display_phases = (
            360.0 * (sample_indices - span_start_coordinate) / span_samples_exact
        )
        result[str(cycle_span)] = {
            "cycle_span": cycle_span,
            "span_duration_ms": float(1000.0 * cycle_span / frequency),
            "sample_start_index": span_start_index,
            "sample_end_index": int(sample_end_index),
            "sample_count": int(sample_indices.size),
            "display_phase_deg": display_phases.tolist(),
            "mapping": "actual_sample_time_across_requested_target_span",
        }
    return result


def build_phase_diagnostic_snapshot(
    channel_samples: np.ndarray,
    *,
    sample_rate_hz: float,
    stream_generation: int | str,
    diagnostic_sequence_id: int,
    sample_start_index: int,
    sample_end_index: Optional[int] = None,
    source_kind: str = "hardware",
    source_identity: Optional[str] = None,
    source_description: Optional[str] = None,
    unavailable_channels: Iterable[int] = (),
    tracker_snapshot: Optional[dict] = None,
    created_at_unix_s: Optional[float] = None,
) -> dict:
    """Build nominal and held tracked targets from one immutable raw window."""

    sample_rate = float(sample_rate_hz)
    if not np.isfinite(sample_rate) or sample_rate <= 0:
        raise ValueError("sample_rate_hz must be positive and finite")
    matrix = np.asarray(channel_samples, dtype=float)
    if matrix.ndim != 2:
        raise ValueError("channel_samples must have shape (channels, samples)")
    input_start = int(sample_start_index)
    computed_input_end = input_start + int(matrix.shape[1])
    input_end = computed_input_end if sample_end_index is None else int(sample_end_index)
    if input_end != computed_input_end:
        raise ValueError("sample indices must exactly describe channel_samples")
    window_samples = int(round(PHASE_WINDOW_SECONDS * sample_rate))
    window_start = input_start + max(0, matrix.shape[1] - window_samples)
    atomic_window = np.array(matrix[:, -window_samples:], dtype=float, copy=True)
    atomic_window.setflags(write=False)

    tracked_frequencies: dict[str, float | None] = {}
    tracked_states: dict[str, dict] = {}
    tracker_estimates = (
        tracker_snapshot.get("estimates", {})
        if isinstance(tracker_snapshot, dict)
        else {}
    )
    for nominal in LIVE_PHASE_FREQUENCIES_HZ:
        key = f"{nominal:g}"
        estimate = tracker_estimates.get(key, {})
        lifecycle_state = str(estimate.get("lifecycle_state") or "ACQUIRING").upper()
        locked = estimate.get("locked_frequency_hz")
        frequency = float(locked) if lifecycle_state == "LOCKED" and locked is not None else None
        if frequency is not None and (not np.isfinite(frequency) or frequency <= 0.0):
            frequency = None
            lifecycle_state = "WEAK"
        tracked_frequencies[key] = frequency
        tracked_states[key] = {
            "lifecycle_state": lifecycle_state,
            "using_nominal_fallback": False,
            "candidate_frequency_hz": estimate.get("candidate_frequency_hz"),
            "locked_frequency_hz": locked if lifecycle_state == "LOCKED" else None,
            "prominence_db": estimate.get("prominence_db"),
            "distinct_peak_margin_db": estimate.get("distinct_peak_margin_db"),
        }

    mains_state = tracked_states["50"]["lifecycle_state"]
    locked_mains_frequency = tracked_states["50"]["locked_frequency_hz"]
    alias_prediction = None
    if mains_state == "LOCKED" and locked_mains_frequency is not None:
        alias_prediction = predict_mains_harmonic_alias_targets(
            locked_mains_frequency,
            sample_rate,
        )

    batch = None
    if atomic_window.shape[1] >= window_samples:
        calculation_frequencies = list(LIVE_PHASE_FREQUENCIES_HZ)
        tracked_50_frequency = tracked_frequencies.get("50")
        for frequency in (() if tracked_50_frequency is None else (tracked_50_frequency,)):
            if not any(np.isclose(frequency, item, rtol=0.0, atol=1e-12) for item in calculation_frequencies):
                calculation_frequencies.append(frequency)
        for prediction in (alias_prediction or {}).get("targets", {}).values():
            frequency = float(prediction["frequency_hz"])
            if not any(np.isclose(frequency, item, rtol=0.0, atol=1e-12) for item in calculation_frequencies):
                calculation_frequencies.append(frequency)
        calculation_frequencies_tuple = tuple(calculation_frequencies)
        coefficients, amplitudes, phases, valid = _batch_exact_hann_coefficients(
            atomic_window,
            sample_rate_hz=sample_rate,
            frequencies_hz=calculation_frequencies_tuple,
            sample_start_index=window_start,
        )
        batch = {
            "frequencies_hz": calculation_frequencies_tuple,
            "coefficients": coefficients,
            "amplitudes": amplitudes,
            "phases": phases,
            "valid": valid,
            "folded_by_frequency": _batch_fold_raw_cycles(
                atomic_window,
                sample_rate_hz=sample_rate,
                frequencies_hz=calculation_frequencies_tuple,
                sample_start_index=window_start,
            ),
        }

    targets = {}
    for frequency in LIVE_PHASE_FREQUENCIES_HZ:
        target = build_phase_live_diagnostic(
            atomic_window,
            sample_rate_hz=sample_rate,
            target_frequency_hz=frequency,
            source_mode=source_kind,
            unavailable_channels=unavailable_channels,
            window_start_sample_index=window_start,
            _batch=batch,
        )
        target.update({
            "target_mode": "nominal",
            "nominal_frequency_hz": frequency,
            "active_target_frequency_hz": frequency,
            "tracker_sequence_id": None,
            "stream_generation": stream_generation,
            "diagnostic_sequence_id": int(diagnostic_sequence_id),
            "sample_start_index": int(window_start),
            "sample_end_index": int(input_end),
            "source_identity": str(source_identity or source_description or source_kind),
            "raw_span_boundaries": _raw_span_boundaries(
                frequency,
                sample_rate_hz=sample_rate,
                window_start_sample_index=window_start,
                sample_end_index=input_end,
            ),
        })
        targets[f"{frequency:g}"] = target

    tracked_targets = {}
    tracker_sequence_id = (
        tracker_snapshot.get("tracker_sequence_id")
        if isinstance(tracker_snapshot, dict)
        else None
    )
    for nominal in LIVE_PHASE_FREQUENCIES_HZ:
        key = f"{nominal:g}"
        tracked_frequency = tracked_frequencies.get(key)
        tracking_state = tracked_states[key]
        if nominal == 25.0:
            observed = tracked_states["25"]
            observed_context = {
                "candidate_hz": observed["candidate_frequency_hz"],
                "locked_hz": observed["locked_frequency_hz"],
                "state": observed["lifecycle_state"],
                "prominence_db": observed["prominence_db"],
                "role": "observed_strongest_local_peak_context_only",
            }
            predicted_targets = {}
            if alias_prediction is not None and batch is not None:
                for identity, prediction in alias_prediction["targets"].items():
                    frequency = float(prediction["frequency_hz"])
                    target = build_phase_live_diagnostic(
                        atomic_window,
                        sample_rate_hz=sample_rate,
                        target_frequency_hz=frequency,
                        source_mode=source_kind,
                        unavailable_channels=unavailable_channels,
                        window_start_sample_index=window_start,
                        _batch=batch,
                    )
                    target.update({
                        "target_mode": "tracked",
                        "target_kind": "predicted_mains_harmonic_alias",
                        "identity": identity,
                        "harmonic": prediction["harmonic"],
                        "availability": "available",
                        "nominal_frequency_hz": nominal,
                        "active_target_frequency_hz": frequency,
                        "exact_target_frequency_hz": frequency,
                        "tracker_sequence_id": tracker_sequence_id,
                        "stream_generation": stream_generation,
                        "diagnostic_sequence_id": int(diagnostic_sequence_id),
                        "sample_start_index": int(window_start),
                        "sample_end_index": int(input_end),
                        "source_identity": str(source_identity or source_description or source_kind),
                        "tracking_state": mains_state,
                        "tracking_using_nominal_fallback": False,
                        "tracking_locked_frequency_hz": locked_mains_frequency,
                        "prediction_source": "locked_mains_tracker",
                        "folding_authority": alias_prediction["folding_authority"],
                        "raw_span_boundaries": _raw_span_boundaries(
                            frequency,
                            sample_rate_hz=sample_rate,
                            window_start_sample_index=window_start,
                            sample_end_index=input_end,
                        ),
                    })
                    predicted_targets[identity] = target
                status = "established"
                status_message = "Dual predicted alias targets from locked mains frequency"
            else:
                for identity in ("H2", "H3"):
                    predicted_targets[identity] = {
                        "identity": identity,
                        "harmonic": int(identity[1:]),
                        "availability": "unavailable",
                        "frequency_hz": None,
                        "active_target_frequency_hz": None,
                        "exact_target_frequency_hz": None,
                        "status": "unavailable",
                    }
                status = "unavailable"
                status_message = "Predicted alias targets unavailable · mains tracker not locked"
            tracked_targets[key] = {
                "schema_version": "phase_cycle_dual_alias_diagnostic.v1",
                "status": status,
                "status_message": status_message,
                "target_mode": "tracked",
                "target_kind": "dual_predicted_mains_harmonic_alias",
                "nominal_frequency_hz": nominal,
                "active_target_frequency_hz": None,
                "frequency_hz": None,
                "locked_mains_frequency_hz": locked_mains_frequency,
                "mains_tracking_state": mains_state,
                "predicted_alias_targets": predicted_targets,
                "display_order": (
                    alias_prediction["display_order"]
                    if alias_prediction is not None
                    else {"left_identity": None, "right_identity": None}
                ),
                "alias_separation_hz": (
                    alias_prediction["alias_separation_hz"]
                    if alias_prediction is not None
                    else None
                ),
                "observed_25hz_tracker_context": observed_context,
                "tracker_sequence_id": tracker_sequence_id,
                "stream_generation": stream_generation,
                "diagnostic_sequence_id": int(diagnostic_sequence_id),
                "sample_start_index": int(window_start),
                "sample_end_index": int(input_end),
                "signal_source": "dashboard_data_raw_pre_notch_uv",
                "signal_filter": "raw_pre_notch",
                "source_mode": str(source_kind),
                "exploratory_diagnostic_only": True,
            }
            continue
        if tracked_frequency is None or batch is None:
            tracked_targets[key] = {
                "schema_version": "phase_cycle_live_diagnostic.v1",
                "status": "unavailable",
                "status_message": "Tracked coherent frequency unavailable",
                "raw_source_status": "established" if atomic_window.shape[1] >= window_samples else "waiting",
                "phase_reference_status": "unavailable",
                "target_mode": "tracked",
                "nominal_frequency_hz": nominal,
                "active_target_frequency_hz": None,
                "frequency_hz": None,
                "tracker_sequence_id": tracker_sequence_id,
                "stream_generation": stream_generation,
                "diagnostic_sequence_id": int(diagnostic_sequence_id),
                "sample_start_index": int(window_start),
                "sample_end_index": int(input_end),
                "signal_source": "dashboard_data_raw_pre_notch_uv",
                "signal_filter": "raw_pre_notch",
                "source_mode": str(source_kind),
                "tracking_state": tracking_state["lifecycle_state"],
                "tracking_using_nominal_fallback": False,
                "tracking_candidate_frequency_hz": tracking_state["candidate_frequency_hz"],
                "tracking_locked_frequency_hz": None,
                "groups": None,
                "channels": [],
                "phase_nodes_deg": [],
            }
            continue
        tracked_target = build_phase_live_diagnostic(
            atomic_window,
            sample_rate_hz=sample_rate,
            target_frequency_hz=tracked_frequency,
            source_mode=source_kind,
            unavailable_channels=unavailable_channels,
            window_start_sample_index=window_start,
            _batch=batch,
        )
        tracked_target.update({
            "target_mode": "tracked",
            "nominal_frequency_hz": nominal,
            "active_target_frequency_hz": tracked_frequency,
            "tracker_sequence_id": tracker_sequence_id,
            "stream_generation": stream_generation,
            "diagnostic_sequence_id": int(diagnostic_sequence_id),
            "sample_start_index": int(window_start),
            "sample_end_index": int(input_end),
            "source_identity": str(source_identity or source_description or source_kind),
            "tracking_state": tracking_state["lifecycle_state"],
            "tracking_using_nominal_fallback": tracking_state["using_nominal_fallback"],
            "tracking_candidate_frequency_hz": tracking_state["candidate_frequency_hz"],
            "tracking_locked_frequency_hz": tracking_state["locked_frequency_hz"],
            "tracking_prominence_db": tracking_state["prominence_db"],
            "tracking_distinct_peak_margin_db": tracking_state["distinct_peak_margin_db"],
            "raw_span_boundaries": _raw_span_boundaries(
                tracked_frequency,
                sample_rate_hz=sample_rate,
                window_start_sample_index=window_start,
                sample_end_index=input_end,
            ),
        })
        tracked_targets[key] = tracked_target

    raw_span_targets = list(targets.values()) + [tracked_targets.get("50", {})]
    raw_span_targets.extend(
        tracked_targets.get("25", {}).get("predicted_alias_targets", {}).values()
    )
    maximum_raw_span_start = min(
        boundary["sample_start_index"]
        for target in raw_span_targets
        for boundary in target.get("raw_span_boundaries", {}).values()
    ) if batch is not None else input_end
    raw_tail_offset = max(0, maximum_raw_span_start - window_start)
    channel_window_means = (
        np.mean(atomic_window, axis=1)
        if atomic_window.shape[1]
        else np.full(atomic_window.shape[0], np.nan, dtype=float)
    )
    raw_tail = {
        "sample_start_index": int(maximum_raw_span_start),
        "sample_end_index": int(input_end),
        "sample_rate_hz": sample_rate,
        "sample_indices": list(range(int(maximum_raw_span_start), int(input_end))),
        "channel_uv": atomic_window[:, raw_tail_offset:].tolist(),
        "channel_window_mean_uv": [
            float(value) if np.isfinite(value) else None
            for value in channel_window_means
        ],
        "dc_centering_reference": "full_2s_diagnostic_window_channel_mean",
        "signal_source": "dashboard_data_raw_pre_notch_uv",
        "signal_filter": "raw_pre_notch",
    }
    raw_excerpt = {
        "sample_start_index": int(window_start),
        "sample_end_index": int(input_end),
        "sample_rate_hz": sample_rate,
        "sample_indices": list(range(int(window_start), int(input_end))),
        "channel_labels": [f"CH{index:02d}" for index in range(1, atomic_window.shape[0] + 1)],
        "rows_uv": atomic_window.T.tolist(),
        "signal_source": "dashboard_data_raw_pre_notch_uv",
        "signal_filter": "raw_pre_notch",
    }

    return {
        "schema_version": PHASE_DIAGNOSTIC_SNAPSHOT_SCHEMA_VERSION,
        "status": "established" if atomic_window.shape[1] >= window_samples else "waiting",
        "stream_generation": stream_generation,
        "diagnostic_sequence_id": int(diagnostic_sequence_id),
        "sample_start_index": int(window_start),
        # End is exclusive; end-start is exactly 250 for a complete 125-SPS window.
        "sample_end_index": int(input_end),
        "sample_index_interval": "start_inclusive_end_exclusive",
        "sample_rate_hz": sample_rate,
        "window_seconds": PHASE_WINDOW_SECONDS,
        "window_samples": window_samples,
        "captured_channel_count": int(min(16, atomic_window.shape[0])),
        "captured_sample_count": int(atomic_window.shape[1]),
        "source_kind": str(source_kind),
        "source_identity": str(source_identity or source_description or source_kind),
        "source_description": str(source_description or source_kind),
        "signal_source": "dashboard_data_raw_pre_notch_uv",
        "signal_filter": "raw_pre_notch",
        "created_at_unix_s": (
            float(time.time()) if created_at_unix_s is None else float(created_at_unix_s)
        ),
        "target_frequencies_hz": list(LIVE_PHASE_FREQUENCIES_HZ),
        "targets": targets,
        "target_sets": {
            "nominal": targets,
            "tracked": tracked_targets,
        },
        "tracker": tracker_snapshot,
        "raw_tail": raw_tail,
        "raw_excerpt": raw_excerpt,
    }
