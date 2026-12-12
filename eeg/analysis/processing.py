"""Current Experiment 1 continuous-span processing: the three data forms.

(operator) three forms are analysed in
full -- ``raw`` (decides), ``highpass_notch`` (high-pass 1 Hz + notch 50 Hz,
supporting) and ``highpass_notch_lowpass40`` (the same plus low-pass 40 Hz,
supporting: does folded interference survive a typical lab pipeline?). The
former no-notch and BrainFlow variants were dropped and their code deleted in
the same change. The low-pass uses the high-pass's own design rules
(Butterworth, order 4, second-order sections, forward-backward ``sosfiltfilt``
with odd padding, padlen 15), applied after the notch on the continuous span.
"""

from __future__ import annotations

import hashlib

import numpy as np
from scipy import signal

from eeg.contracts.timing import FILTER_ISOLATION_CONTEXT_S


PIPELINES = (
    "raw",
    "highpass_notch",
    "highpass_notch_lowpass40",
)
FILTER_ORDER = 4
HIGHPASS_HZ = 1.0
NOTCH_HZ = 50.0
NOTCH_Q = 30.0
NOTCH_BANDWIDTH_HZ = NOTCH_HZ / NOTCH_Q
LOWPASS_HZ = 40.0
SOS_PADLEN = 15
NOTCH_PADLEN = 9
SAMPLE_CONTRACTS = {
    "125": {"retained": 1250, "after": 1250},
    "250": {"retained": 2500, "after": 2500},
}


def array_digest(array: np.ndarray) -> str:
    """Hash an array together with its exact dtype and shape contract."""

    value = np.ascontiguousarray(np.asarray(array, dtype="<f8"))
    digest = hashlib.sha256()
    digest.update(value.dtype.str.encode("ascii"))
    digest.update(b"\0")
    digest.update(",".join(str(item) for item in value.shape).encode("ascii"))
    digest.update(b"\0")
    digest.update(value.tobytes(order="C"))
    return "sha256:" + digest.hexdigest()


def processing_policy() -> dict:
    return {
        "policy_id": "experiment1_continuous_full_10s_processing.v5",
        "status": "frozen_pre_main_experiment",
        "decision": "D-79",
        "change_reason": (
            "D-79 (2026-10-29): forms raw (deciding), highpass_notch and "
            "highpass_notch_lowpass40 (supporting); no-notch and BrainFlow "
            "variants deleted. Filter context 1.5 s unchanged (measured "
            "2026-09-12; docs/methods/FILTER_CONTEXT_DERIVATION_2026-09-13.md)."
        ),
        "deciding_pipeline": "raw",
        "deleted_pipelines": ["scipy_no_notch", "brainflow_standard_clean"],
        "hardware_confirmation": "pending",
        "pipelines": list(PIPELINES),
        "continuous_filter_source_required": True,
        "per_epoch_filter_restart": False,
        "filter_isolation_context_s": FILTER_ISOLATION_CONTEXT_S,
        "input_contract": {
            "units": "microvolts",
            "channel_order": [f"CH{index}" for index in range(1, 17)],
            "resampling": False,
            "rereferencing": False,
            "gain_change": False,
            "channel_replacement": False,
            "missing_sample_padding": False,
        },
        "raw": {
            "operation_order": ["continuous_identity", "exact_10s_pointer_slice"],
            "scientific_role": "deciding",
        },
        "scipy": {
            "package": "scipy",
            "filter_family": "butterworth_and_iirnotch",
            "filter_design_functions": ["scipy.signal.butter", "scipy.signal.iirnotch"],
            "forward_backward_functions": ["scipy.signal.sosfiltfilt", "scipy.signal.filtfilt"],
            "order": FILTER_ORDER,
            "highpass_hz": HIGHPASS_HZ,
            "notch_hz": NOTCH_HZ,
            "notch_q": NOTCH_Q,
            "padtype": "odd",
            "sos_padlen": SOS_PADLEN,
            "notch_padlen": NOTCH_PADLEN,
            "lowpass_hz": LOWPASS_HZ,
            "lowpass_design": "butterworth_order_4_sos_sosfiltfilt_odd_padlen_15",
            "pipelines": {
                "highpass_notch": {
                    "operation_order": ["continuous_highpass", "continuous_notch", "exact_10s_pointer_slice"],
                    "scientific_role": "supporting",
                },
                "highpass_notch_lowpass40": {
                    "operation_order": [
                        "continuous_highpass", "continuous_notch",
                        "continuous_lowpass", "exact_10s_pointer_slice",
                    ],
                    "scientific_role": "supporting",
                    "targets_above_lowpass": "not_applicable",
                },
            },
            "operation_order": ["continuous_highpass", "continuous_notch", "continuous_lowpass_if_enabled", "exact_10s_pointer_slice"],
        },
        "finite_input_required": True,
        "crop_each_edge_seconds": 0,
        "retained_window_seconds": 10,
        "interpolation_or_resampling": "none",
        "sample_contracts": SAMPLE_CONTRACTS,
    }


def _sos(cutoff: float, sample_rate: int, btype: str) -> np.ndarray:
    return signal.butter(
        FILTER_ORDER, cutoff, btype=btype, fs=float(sample_rate), output="sos"
    )


def _validated_continuous_input(values_uv: np.ndarray, sample_rate_hz: int, source_indices: np.ndarray) -> np.ndarray:
    sample_rate = int(sample_rate_hz)
    data = np.asarray(values_uv, dtype="<f8")
    indices = np.asarray(source_indices)
    if (
        str(sample_rate) not in SAMPLE_CONTRACTS
        or data.ndim != 2
        or data.shape[0] != 16
        or data.shape[1] < SAMPLE_CONTRACTS[str(sample_rate)]["retained"]
        or not np.isfinite(data).all()
        or indices.ndim != 1
        or len(indices) != data.shape[1]
        or not np.array_equal(indices, np.arange(int(indices[0]), int(indices[0]) + len(indices)))
    ):
        raise ValueError(
            "Continuous input must be finite, exact-rate, and have gap-free unique source indices"
        )
    return data


def _process_scipy(data: np.ndarray, sample_rate: int, pipeline: str) -> np.ndarray:
    filtered = signal.sosfiltfilt(
        _sos(HIGHPASS_HZ, sample_rate, "highpass"),
        data,
        axis=-1,
        padtype="odd",
        padlen=SOS_PADLEN,
    )
    b, a = signal.iirnotch(NOTCH_HZ, NOTCH_Q, fs=float(sample_rate))
    filtered = signal.filtfilt(
        b, a, filtered, axis=-1, padtype="odd", padlen=NOTCH_PADLEN
    )
    if pipeline == "highpass_notch_lowpass40":
        filtered = signal.sosfiltfilt(
            _sos(LOWPASS_HZ, sample_rate, "lowpass"),
            filtered,
            axis=-1,
            padtype="odd",
            padlen=SOS_PADLEN,
        )
    return np.asarray(filtered, dtype="<f8")


def filter_continuous(
    values_uv: np.ndarray,
    sample_rate_hz: int,
    pipeline: str,
    *,
    source_indices: np.ndarray,
) -> np.ndarray:
    if pipeline not in PIPELINES:
        raise ValueError("Unknown Experiment 1 processing pipeline")
    data = _validated_continuous_input(values_uv, sample_rate_hz, source_indices)
    if pipeline == "raw":
        processed = np.array(data, dtype="<f8", copy=True)
    else:
        processed = _process_scipy(data, int(sample_rate_hz), pipeline)
    if processed.shape != data.shape or not np.isfinite(processed).all():
        raise ValueError("Continuous processing changed shape or produced nonfinite values")
    return np.asarray(processed, dtype="<f8")


def slice_retained_epoch(
    filtered_values_uv: np.ndarray,
    sample_rate_hz: int,
    start: int,
    stop: int,
) -> np.ndarray:
    expected = SAMPLE_CONTRACTS.get(str(int(sample_rate_hz)), {}).get("retained")
    data = np.asarray(filtered_values_uv, dtype="<f8")
    if expected is None or stop - start != expected or start < 0 or stop > data.shape[1]:
        raise ValueError("Retained pointer must identify an exact complete ten-second epoch")
    retained = np.asarray(data[:, start:stop], dtype="<f8")
    if retained.shape != (16, expected) or not np.isfinite(retained).all():
        raise ValueError("Retained epoch slice is invalid")
    return retained
