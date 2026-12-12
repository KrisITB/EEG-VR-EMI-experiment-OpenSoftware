"""Dashboard stream normalization, timestamping, and payload construction."""

from __future__ import annotations

import time
from typing import Optional

import numpy as np

from eeg.board import NUM_EEG_CHANNELS, SAMPLE_RATE
from eeg.filters import OPENBCI_GUI_ENV_NOISE_MODE, OPENBCI_GUI_FILTER_PROFILE


DEFAULT_UI_DISPLAY_SAMPLE_RATE_HZ = 25.0
STREAM_WINDOW_MS_OPTIONS = (10000, 5000, 2000, 1000, 500, 100)
DEFAULT_STREAM_WINDOW_MS = 10000
STREAM_SOURCE_LIVE = "live"
STREAM_SOURCE_EMULATOR_SD = "emulator_sd"
STREAM_SOURCE_OPTIONS = (STREAM_SOURCE_LIVE, STREAM_SOURCE_EMULATOR_SD)
DEFAULT_SPECTROGRAM_FILTER_MODE = "full"
DEFAULT_POLAR_FILTER_MODE = "full"
#: pm398: the dashboard payload history (``/api/stream/history``) is bounded by
#: SAMPLES, not chunks: 1800 s at the board's 125 Hz, kept compact
#: (``eeg.app_runtime.stream_history``). The old caps counted chunks: on the emulator
#: rig (30 min, 2026-12-05) they held 76,213 history samples (608.5 s) and 63,205 raw
#: samples (~506 s) -- 279k tracked objects, ~145 + 52 MB. The new bounds keep ~3x
#: (history) and ~3.6x (raw) that span: a deliberate change, visible only in long
#: history windows and in ``/api/stream/gaps`` called without bounds.
STREAM_HISTORY_RETENTION_S = 1800
STREAM_HISTORY_MAX_SAMPLES = STREAM_HISTORY_RETENTION_S * 125
#: PM pm404: while a Run records, ONE ``/api/stream/history`` request serves at most
#: its newest 120 s (outside recording: the whole requested span, bytes unchanged).
#: Every bounded page request fits (``static/modules/features/eeg_stream.js``): live
#: refill 12.5 s, paused step forward <= 14 s, spectrogram replay 60 s + 4096/125 s
#: + 1 s = 93.8 s; catch-up after a long pause asks for the whole pause but its chart
#: series keep 7500 points (60 s at 125 Hz), so the newest 120 s shows the same. A
#: 120 s body measured 8.2 MB, ~0.2 s of worker time and a <= 17 ms loop gap; a long
#: pause's catch-up (up to 1800 s: 122 MB, ~3 s) is what this keeps out of a Run.
STREAM_HISTORY_RECORDING_MAX_SPAN_S = 120.0


def normalize_stream_source(value: object) -> str:
    """Normalize the requested stream source to a supported dashboard source."""

    normalized = str(value or STREAM_SOURCE_LIVE).strip().lower()
    return normalized if normalized in STREAM_SOURCE_OPTIONS else STREAM_SOURCE_LIVE


def normalize_stream_window_ms(value: object) -> int:
    """Normalize dashboard stream-window values expressed in ms or seconds."""

    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return DEFAULT_STREAM_WINDOW_MS
    candidates = (int(round(parsed)), int(round(parsed * 1000)))
    for candidate in candidates:
        if candidate in STREAM_WINDOW_MS_OPTIONS:
            return candidate
    return DEFAULT_STREAM_WINDOW_MS


def chunk_sample_timestamps(
    *,
    chunk_end_ts: float,
    sample_rate_hz: float,
    num_samples: int,
    previous_sample_ts: Optional[float] = None,
    forward_gap_threshold_s: float = 1.0,
) -> list[float]:
    """Return per-sample timestamps for a freshly acquired contiguous chunk."""

    count = max(0, int(num_samples))
    if count <= 0:
        return []
    rate = max(1.0, float(sample_rate_hz or SAMPLE_RATE))
    observed_start_ts = float(chunk_end_ts) - ((count - 1) / rate)
    chunk_start_ts = observed_start_ts
    if previous_sample_ts is not None:
        expected_start_ts = float(previous_sample_ts) + (1.0 / rate)
        threshold = max(1.0 / rate, float(forward_gap_threshold_s))
        chunk_start_ts = (
            observed_start_ts
            if observed_start_ts - expected_start_ts > threshold
            else expected_start_ts
        )
    return [chunk_start_ts + (index / rate) for index in range(count)]


def dashboard_display_downsample_factor(
    *,
    sample_rate_hz: float,
    stream_window_ms: int,
    filter_mode: str,
) -> int:
    """Return the dashboard display averaging width for the current timebase."""

    # Full-rate raw and filtered data avoids amplitude squashing from averaging.
    return 1


def build_eeg_chunk_payload(
    *,
    ws_chunk: list[list[float]],
    display_sample_rate_hz: float,
    display_window_samples: int,
    display_mode: str,
    mains_freq_hz: int,
    filter_mode: str,
    source: str,
    spectrogram_chunk: Optional[list[list[float]]] = None,
    spectrogram_filter_mode: Optional[str] = None,
    polar_chunk: Optional[list[list[float]]] = None,
    polar_filter_mode: Optional[str] = None,
    phase_cycle_diagnostic: Optional[dict] = None,
    mains_interference_enabled: Optional[bool] = None,
    stream_source: str = STREAM_SOURCE_LIVE,
    railed_channels: Optional[list[int]] = None,
    timestamp_s: Optional[float] = None,
    signal_state: str = "NORMAL_EEG",
    impedance_context: Optional[dict] = None,
) -> dict:
    """Build one processed EEG signal payload for every dashboard consumer."""

    signal_rate = float(display_sample_rate_hz)
    effective_spectrogram_mode = str(spectrogram_filter_mode or filter_mode)
    effective_spectrogram_chunk = (
        ws_chunk if spectrogram_chunk is None else spectrogram_chunk
    )
    effective_polar_mode = str(polar_filter_mode or filter_mode)
    effective_polar_chunk = ws_chunk if polar_chunk is None else polar_chunk
    return {
        "type": "eeg_chunk",
        "display_pipeline_version": "eeg_processed_signal_v3",
        "data": ws_chunk,
        "fft_data": ws_chunk,
        "fft_source": "data",
        "spectrogram_pipeline_version": "eeg_spectrogram_signal_v1",
        "spectrogram_data": effective_spectrogram_chunk,
        "spectrogram_source": "spectrogram_data",
        "spectrogram_sample_rate_hz": signal_rate,
        "spectrogram_filter_mode": effective_spectrogram_mode,
        "spectrogram_filter_applied": True,
        "polar_pipeline_version": "eeg_polar_phase_signal_v1",
        "polar_data": effective_polar_chunk,
        "polar_source": "polar_data",
        "polar_sample_rate_hz": signal_rate,
        "polar_filter_mode": effective_polar_mode,
        "polar_filter_applied": True,
        "phase_cycle_pipeline_version": "phase_cycle_diagnostic_snapshot.v2",
        "phase_cycle_diagnostic": phase_cycle_diagnostic,
        "phase_cycle_source": "dashboard_data_raw_pre_notch_uv",
        "phase_cycle_filter_mode": "raw_pre_notch",
        "filter_applied": str(filter_mode) == "raw" or str(display_mode) != "raw_warmup",
        "sample_rate_hz": signal_rate,
        "fft_sample_rate_hz": signal_rate,
        "display_mode": str(display_mode or "raw"),
        "display_window_samples": int(display_window_samples),
        "source_sample_rate_hz": signal_rate,
        "mains_freq_hz": int(mains_freq_hz),
        "mains_interference_enabled": mains_interference_enabled,
        "filter_mode": str(filter_mode),
        "filter_profile": OPENBCI_GUI_FILTER_PROFILE,
        "env_noise_mode": OPENBCI_GUI_ENV_NOISE_MODE,
        "source": str(source or "hardware"),
        "stream_source": normalize_stream_source(stream_source),
        "railed_channels": list(railed_channels or []),
        "signal_state": str(signal_state or "NORMAL_EEG"),
        "scientific_eligible": str(signal_state or "NORMAL_EEG") == "NORMAL_EEG",
        "impedance_context": dict(impedance_context or {}),
        "ts": time.time() if timestamp_s is None else float(timestamp_s),
    }


def build_dashboard_display_chunk(
    display_buffer: np.ndarray,
    *,
    downsample_factor: int,
) -> tuple[list[list[float]], np.ndarray]:
    """Return websocket chart samples plus the unconsumed display buffer."""

    factor = max(1, int(downsample_factor))
    usable_samples = (display_buffer.shape[1] // factor) * factor
    if usable_samples <= 0:
        return [], display_buffer
    usable = display_buffer[:, :usable_samples]
    if factor == 1:
        prepared = usable
    else:
        windowed = usable.reshape(NUM_EEG_CHANNELS, -1, factor)
        prepared = np.mean(windowed, axis=2)
    ws_chunk = []
    for col in range(prepared.shape[1]):
        sample = prepared[:, col].tolist()
        ws_chunk.append([round(float(value), 2) for value in sample])
    return ws_chunk, display_buffer[:, usable_samples:]


__all__ = [
    "DEFAULT_POLAR_FILTER_MODE",
    "DEFAULT_SPECTROGRAM_FILTER_MODE",
    "DEFAULT_STREAM_WINDOW_MS",
    "DEFAULT_UI_DISPLAY_SAMPLE_RATE_HZ",
    "STREAM_HISTORY_MAX_SAMPLES",
    "STREAM_HISTORY_RECORDING_MAX_SPAN_S",
    "STREAM_HISTORY_RETENTION_S",
    "STREAM_SOURCE_EMULATOR_SD",
    "STREAM_SOURCE_LIVE",
    "build_dashboard_display_chunk",
    "build_eeg_chunk_payload",
    "chunk_sample_timestamps",
    "dashboard_display_downsample_factor",
    "normalize_stream_source",
    "normalize_stream_window_ms",
]
