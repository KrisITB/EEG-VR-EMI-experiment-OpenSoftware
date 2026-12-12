"""Current one-sided four-second periodic-Hann Welch estimator."""

from __future__ import annotations

import numpy as np
from scipy import signal


def welch_policy(sample_rate_hz: int) -> dict:
    sample_rate = int(sample_rate_hz)
    if sample_rate not in {125, 250}:
        raise ValueError("Welch supports only the declared 125 and 250 SPS streams")
    nperseg = sample_rate * 4
    return {
        "policy_id": "phase7b_welch_full_10s_four_segment.v2",
        "input_duration_s": 10,
        "sample_rate_hz": sample_rate,
        "window": "periodic_hann_fftbins_true",
        "nperseg": nperseg,
        "noverlap": nperseg // 2,
        "nfft": nperseg,
        "detrend": "constant",
        "return_onesided": True,
        "scaling": "density",
        "average": "mean",
        "zero_padding": False,
        "segment_count": 4,
        "segment_starts_s": [0, 2, 4, 6],
        "frequency_spacing_hz": 0.25,
    }


def welch_density(epoch_uv: np.ndarray, sample_rate_hz: int) -> dict:
    policy = welch_policy(sample_rate_hz)
    data = np.asarray(epoch_uv, dtype="<f8")
    expected = int(sample_rate_hz) * 10
    if data.shape != (16, expected) or not np.isfinite(data).all():
        raise ValueError("Welch requires an exact finite 10-second 16-channel epoch")
    window = signal.windows.hann(policy["nperseg"], sym=False).astype("<f8")
    frequencies, density = signal.welch(
        data, fs=float(sample_rate_hz), window=window,
        nperseg=policy["nperseg"], noverlap=policy["noverlap"], nfft=policy["nfft"],
        detrend="constant", return_onesided=True, scaling="density", axis=-1,
        average="mean",
    )
    expected_grid = np.arange(len(frequencies), dtype=float) * .25
    if not np.array_equal(frequencies, expected_grid):
        raise ValueError("Welch frequency grid differs from the frozen 0.25 Hz grid")
    starts = list(range(0, expected - policy["nperseg"] + 1, policy["nperseg"] - policy["noverlap"]))
    if len(starts) != 4 or starts != [0, 2 * int(sample_rate_hz), 4 * int(sample_rate_hz), 6 * int(sample_rate_hz)]:
        raise ValueError("Welch must use exactly four segments starting at 0, 2, 4, and 6 seconds")
    return {
        "frequencies_hz": np.asarray(frequencies, dtype="<f8"),
        "psd_uv2_per_hz": np.asarray(density, dtype="<f8"),
        "window": window,
        "segment_starts": starts,
        "policy": policy,
    }
