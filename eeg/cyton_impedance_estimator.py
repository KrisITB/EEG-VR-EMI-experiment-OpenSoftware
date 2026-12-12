"""Cyton+Daisy impedance estimators: the current (new) method and the legacy one.

(option 1A) ``METHOD_ID`` -- the
id every caller already imports -- now denotes the NEW method:

* channel settings from OpenBCI_GUI commit 446d51a (bias not included, SRB2
  connected; ``eeg.cyton_settings.impedance_active_settings``);
* estimator: 4th-order Butterworth band-pass 27-37 Hz around the 31.25 Hz
  lead-off tone (``scipy.signal.butter(..., output="sos")``, applied causally
  with ``scipy.signal.sosfilt`` over the whole bounded five-second window,
  started from its STEADY STATE: initial state ``sosfilt_zi`` scaled by the
  first sample, so a DC offset in the first samples does not ring through
  window 1; P14 /, operator decisi, option 2), split into five consecutive 1-s windows (125 rows each)
  each window's population standard deviation gives a clamped estimate by the
  unchanged formula ``max(0, sqrt(2)*std_uV*1e-6/6e-9 - 2200)``; the reported
  estimate is the MEDIAN of the five. This is estimator (c) of the
  re-analysis (``imp_reanalysis.py``: ``filt_b``/``win_est``/``median``).

The previous method is kept byte-for-byte as the legacy code path
(``legacy_estimate_acquisition``, ``apply_compatibility_filter``,
``legacy_method_record``) under ``LEGACY_METHOD_ID``.
"""

from __future__ import annotations

import hashlib
import json
import math
from pathlib import Path
from typing import Any

import numpy as np
from brainflow.board_shim import BoardShim
from brainflow.data_filter import DataFilter, FilterTypes, NoiseTypes
from scipy import signal as scipy_signal

from eeg.cyton_impedance_transaction import (
    REQUIRED_ACTIVE_ROWS,
    REQUIRED_ESTIMATOR_ROWS,
    REQUIRED_SAMPLE_RATE_HZ,
    CytonImpedanceAcquisition,
)
from eeg.impedance_methods import (
    IMPEDANCE_ACTIVE_SETTINGS_FIELDS,
    KNOWN_METHOD_IDS,
    LEGACY_IMPEDANCE_ACTIVE_SETTINGS_FIELDS,
    LEGACY_METHOD_ID,
    METHOD_ID,
    OPENBCI_GUI_IMPEDANCE_SETTINGS_SOURCE,
    resolve_method_id,
)


METHOD_DESCRIPTION = (
    "Tone-band median impedance estimator (27-37 Hz Butterworth band around the "
    "31.25 Hz lead-off tone, median of five 1-s windows) with OpenBCI GUI 446d51a "
    "impedance-check channel settings (bias not included, SRB2 connected)"
)
LEGACY_METHOD_DESCRIPTION = (
    "Legacy: OpenBCI GUI v6.0.0-beta.1 source-default-compatible impedance estimator"
)
MEASUREMENT_SCHEMA_VERSION = "experiment1_impedance_measurement.v2"
RAW_EVIDENCE_SCHEMA_VERSION = "experiment1_impedance_raw_window.v1"
OPENBCI_GUI_VERSION = "v6.0.0-beta.1"
OPENBCI_GUI_COMMIT = "d8543aafe2eea9d5f1394502d88bc11f43636021"
BRAINFLOW_VERSION = "5.22.2"
BRAINFLOW_COMMIT = "bf1dbb3fe5c689bff6ac1f6f870da2f9f039aba5"
GUI_BRAINFLOW_VERSION = "5.10.0"
GUI_BRAINFLOW_COMMIT = "d71b4cabe8f7bc4c1cda21a5ead404f0c56e00be"
LEAD_OFF_CURRENT_A = 6e-9
LEAD_OFF_FREQUENCY_HZ = 31.5
SERIES_RESISTANCE_OHM = 2200.0
FILTER_ID = "openbci_gui_v6_0_0_beta_1_source_defaults_5_50_bp_env_50_60.v1"
MAX_RAW_EVIDENCE_BYTES = 200_000

# New method estimator constants.
TONE_FREQUENCY_HZ = 31.25
TONE_BAND_HZ = (27.0, 37.0)
TONE_BAND_ORDER = 4
TONE_FILTER_ID = "scipy_butter4_bandpass_27_37_sos_causal_steady_state_start.v2"
TONE_INITIAL_STATE = "steady_state_sosfilt_zi_scaled_by_first_sample"
WINDOW_ROWS = REQUIRED_ESTIMATOR_ROWS  # 1 s at 125 SPS
WINDOW_COUNT = REQUIRED_ACTIVE_ROWS // WINDOW_ROWS  # 5
SCIPY_VERSION = "1.18.0"
_TONE_SOS = scipy_signal.butter(
    TONE_BAND_ORDER,
    list(TONE_BAND_HZ),
    btype="bandpass",
    fs=REQUIRED_SAMPLE_RATE_HZ,
    output="sos",
)


def legacy_method_record() -> dict[str, Any]:
    """Return the immutable implementation authority of the legacy method.

    Identical to the ``method_record`` except for the id and the
    description, which name it as legacy.
    """

    return {
        "method_id": LEGACY_METHOD_ID,
        "description": LEGACY_METHOD_DESCRIPTION,
        "lifecycle": "candidate",
        "openbci_gui": {
            "version": OPENBCI_GUI_VERSION,
            "tag": OPENBCI_GUI_VERSION,
            "commit": OPENBCI_GUI_COMMIT,
        },
        "brainflow": {"version": BRAINFLOW_VERSION, "commit": BRAINFLOW_COMMIT},
        "gui_bundled_brainflow": {
            "version": GUI_BRAINFLOW_VERSION,
            "commit": GUI_BRAINFLOW_COMMIT,
        },
        "board_id": 2,
        "sampling_rate_hz": REQUIRED_SAMPLE_RATE_HZ,
        "tested_side": "N",
        "active_channel_settings": {
            "powered": True,
            "gain": 1,
            "input_type": "normal",
            "bias_included": True,
            "srb2_connected": False,
            "srb1_connected": False,
        },
        "active_command_template": "x<selector>000100Xz<selector>01Z",
        "restore_strategy": "acknowledged per-channel software-known snapshot restoration",
        "source_current_a": LEAD_OFF_CURRENT_A,
        "series_resistance_ohm": SERIES_RESISTANCE_OHM,
        "filter_pipeline": {
            "filter_id": FILTER_ID,
            "input_sampling_rate_hz": REQUIRED_SAMPLE_RATE_HZ,
            "operations": [
                {
                    "operation": "perform_bandpass",
                    "low_hz": 5.0,
                    "high_hz": 50.0,
                    "order": 4,
                    "family": "BUTTERWORTH",
                    "phase": "causal/plain",
                    "ripple": 1.0,
                },
                {"operation": "remove_environmental_noise", "noise": "FIFTY"},
                {"operation": "remove_environmental_noise", "noise": "SIXTY"},
            ],
            "operation_order": "bandpass_then_50_then_60",
            "padding_transient_behavior": (
                "BrainFlow 5.22.2 in-place array operations over the exact bounded "
                "five-second window; no application padding or dashboard filter state"
            ),
        },
        "active_interval_s": 5.0,
        "active_inventory_rows_minimum": REQUIRED_ACTIVE_ROWS,
        "retained_estimator_tail_rows": REQUIRED_ESTIMATOR_ROWS,
        "retained_estimator_tail_s": 1.0,
        "standard_deviation": "population ddof=0",
        "preclamp_formula": "sqrt(2)*population_std_uV*1e-6/6e-9-2200",
        "clamp_rule": "max(0, preclamp_ohm)",
        "display_rule": "one decimal kOhm; display rounding has no authority",
        "acknowledgement_policy": "stopped-state firmware response classifier v1",
        "restoration_policy": "snapshot command acknowledged; global d is not routine restoration",
        "exact_gui_value_claimed": False,
    }


def _new_method_record() -> dict[str, Any]:
    return {
        "method_id": METHOD_ID,
        "description": METHOD_DESCRIPTION,
        "lifecycle": "candidate",
        "openbci_gui": {
            "version": OPENBCI_GUI_VERSION,
            "tag": OPENBCI_GUI_VERSION,
            "commit": OPENBCI_GUI_COMMIT,
        },
        "openbci_gui_impedance_settings": dict(OPENBCI_GUI_IMPEDANCE_SETTINGS_SOURCE),
        "brainflow": {"version": BRAINFLOW_VERSION, "commit": BRAINFLOW_COMMIT},
        "gui_bundled_brainflow": {
            "version": GUI_BRAINFLOW_VERSION,
            "commit": GUI_BRAINFLOW_COMMIT,
        },
        "scipy": {"version": SCIPY_VERSION},
        "board_id": 2,
        "sampling_rate_hz": REQUIRED_SAMPLE_RATE_HZ,
        "tested_side": "N",
        "active_channel_settings": {
            "powered": True,
            "gain": 1,
            "input_type": "normal",
            "bias_included": False,
            "srb2_connected": True,
            "srb1_connected": False,
        },
        "active_command_template": f"x<selector>{IMPEDANCE_ACTIVE_SETTINGS_FIELDS}Xz<selector>01Z",
        "restore_strategy": "acknowledged per-channel software-known snapshot restoration",
        "source_current_a": LEAD_OFF_CURRENT_A,
        "lead_off_current_verification": (
            "scan-end ADS1299 register readback: LOFF current magnitude 6nA and "
            "frequency 31.2Hz on both ADS chips; recorded only; not an evaluability rule"
        ),
        "tone_frequency_hz": TONE_FREQUENCY_HZ,
        "series_resistance_ohm": SERIES_RESISTANCE_OHM,
        "filter_pipeline": {
            "filter_id": TONE_FILTER_ID,
            "input_sampling_rate_hz": REQUIRED_SAMPLE_RATE_HZ,
            "operations": [
                {
                    "operation": "scipy.signal.butter",
                    "order": TONE_BAND_ORDER,
                    "low_hz": TONE_BAND_HZ[0],
                    "high_hz": TONE_BAND_HZ[1],
                    "btype": "bandpass",
                    "family": "BUTTERWORTH",
                    "output": "sos",
                },
                {
                    "operation": "scipy.signal.sosfilt",
                    "phase": "causal/single pass",
                    "initial_state": TONE_INITIAL_STATE,
                },
            ],
            "operation_order": "bandpass_over_whole_window_then_split",
            "padding_transient_behavior": (
                "filter runs once over the exact bounded five-second window, started "
                "from its steady state (sosfilt_zi scaled by the first sample, D-129) so a "
                "DC offset does not inflate the first 1-s window (window 1 still reads about "
                "5% low by construction, from the band-pass's own turn-on delay for the tone, "
                "and is rejected by the median of five); all five windows are "
                "kept and the median of five is unchanged; no application padding or "
                "dashboard filter state"
            ),
        },
        "active_interval_s": 5.0,
        "active_inventory_rows_minimum": REQUIRED_ACTIVE_ROWS,
        "estimator_window": {
            "window_s": 1.0,
            "window_rows": WINDOW_ROWS,
            "window_count": WINDOW_COUNT,
            "aggregation": "median of the five per-window clamped estimates",
        },
        "standard_deviation": "population ddof=0 per 1-s window",
        "preclamp_formula": "sqrt(2)*population_std_uV*1e-6/6e-9-2200",
        "clamp_rule": "max(0, preclamp_ohm)",
        "display_rule": "one decimal kOhm; display rounding has no authority",
        "acknowledgement_policy": "stopped-state firmware response classifier v1",
        "restoration_policy": "snapshot command acknowledged; global d is not routine restoration",
        "reanalysis_reference": "estimator (c), impedance re-analysis 2026-11-09 (imp_reanalysis.py)",
        "exact_gui_value_claimed": False,
    }


def method_record(method_id: str = METHOD_ID) -> dict[str, Any]:
    """Return the immutable implementation authority for ``method_id``.

    The default (``METHOD_ID``) is the current (new) method.
    """

    if resolve_method_id(method_id) == LEGACY_METHOD_ID:
        return legacy_method_record()
    return _new_method_record()


def method_parameters(method_id: str = METHOD_ID) -> dict[str, Any] | None:
    """The new method's parameters as stored on its records; ``None`` for legacy.

    The running code's commit is added by the caller at run time
    (``eeg.impedance``), since it is a property of the process, not the method.
    """

    if resolve_method_id(method_id) == LEGACY_METHOD_ID:
        return None
    return {
        "method_id": METHOD_ID,
        "filter_id": TONE_FILTER_ID,
        "band_hz": [TONE_BAND_HZ[0], TONE_BAND_HZ[1]],
        "filter": {
            "family": "BUTTERWORTH",
            "order": TONE_BAND_ORDER,
            "implementation": "scipy.signal.butter(output='sos') + scipy.signal.sosfilt",
            "phase": "causal, steady-state initial condition (sosfilt_zi * first sample), over the whole 5-s window",
        },
        "window": {"window_s": 1.0, "window_rows": WINDOW_ROWS, "window_count": WINDOW_COUNT, "aggregation": "median"},
        "tone_frequency_hz": TONE_FREQUENCY_HZ,
        "lead_off_current_a": LEAD_OFF_CURRENT_A,
        "series_resistance_ohm": SERIES_RESISTANCE_OHM,
        "formula": "max(0, sqrt(2)*population_std_uV*1e-6/6e-9 - 2200) per window; median of 5",
        "scan_settings": {
            "settings_command_template": f"x<selector>{IMPEDANCE_ACTIVE_SETTINGS_FIELDS}X",
            "lead_off_command_template": "z<selector>01Z",
            "settings_fields": IMPEDANCE_ACTIVE_SETTINGS_FIELDS,
            "settings": {
                "powered": True,
                "gain": 1,
                "input_type": "normal",
                "bias_included": False,
                "srb2_connected": True,
                "srb1_connected": False,
                "lead_off_p": False,
                "lead_off_n": True,
            },
            "source": dict(OPENBCI_GUI_IMPEDANCE_SETTINGS_SOURCE),
        },
    }


def apply_tone_band_filter(data_uv: np.ndarray, sample_rate_hz: int) -> np.ndarray:
    """New method: causal 4th-order Butterworth 27-37 Hz band-pass (SOS), started
    from its steady state (``sosfilt_zi`` scaled by the first sample;)."""

    if int(sample_rate_hz) != REQUIRED_SAMPLE_RATE_HZ:
        raise ValueError("Pinned Cyton+Daisy impedance method requires 125 SPS")
    values = np.asarray(data_uv, dtype=np.float64)
    if values.ndim != 1 or values.size < REQUIRED_ACTIVE_ROWS:
        raise ValueError("Tone-band filter requires at least 625 target-channel rows")
    zi = scipy_signal.sosfilt_zi(_TONE_SOS) * values[0]
    filtered, _ = scipy_signal.sosfilt(_TONE_SOS, values, zi=zi)
    return filtered


def apply_compatibility_filter(data_uv: np.ndarray, sample_rate_hz: int) -> np.ndarray:
    """Apply the exact pinned GUI source-default calls and order."""

    if int(sample_rate_hz) != REQUIRED_SAMPLE_RATE_HZ:
        raise ValueError("Pinned Cyton+Daisy impedance method requires 125 SPS")
    values = np.ascontiguousarray(data_uv, dtype=np.float64).copy()
    if values.ndim != 1 or values.size < REQUIRED_ACTIVE_ROWS:
        raise ValueError("Compatibility filter requires at least 625 target-channel rows")
    DataFilter.perform_bandpass(
        values,
        REQUIRED_SAMPLE_RATE_HZ,
        5.0,
        50.0,
        4,
        FilterTypes.BUTTERWORTH.value,
        1.0,
    )
    DataFilter.remove_environmental_noise(
        values, REQUIRED_SAMPLE_RATE_HZ, NoiseTypes.FIFTY.value
    )
    DataFilter.remove_environmental_noise(
        values, REQUIRED_SAMPLE_RATE_HZ, NoiseTypes.SIXTY.value
    )
    return values


def calculate_compatibility_estimate(std_uv: float) -> tuple[float, float]:
    value = float(std_uv)
    if not math.isfinite(value):
        raise ValueError("Population standard deviation must be finite")
    preclamp_ohm = (math.sqrt(2.0) * value * 1e-6 / LEAD_OFF_CURRENT_A) - SERIES_RESISTANCE_OHM
    return preclamp_ohm, max(0.0, preclamp_ohm)


def _required_rows(board_id: int) -> tuple[list[int], int]:
    eeg_rows = [int(row) for row in BoardShim.get_eeg_channels(int(board_id))]
    if len(eeg_rows) != 16:
        raise ValueError("Cyton+Daisy impedance method requires exactly 16 EEG rows")
    timestamp_row = int(BoardShim.get_timestamp_channel(int(board_id)))
    return eeg_rows, timestamp_row


def _bounded_target(
    acquisition: CytonImpedanceAcquisition,
    board_id: int,
    sample_rate_hz: int,
) -> np.ndarray:
    """Shared input checks (same as the legacy path); returns the 625-row target."""

    if not acquisition.succeeded or acquisition.board_data is None:
        raise ValueError("A complete acquired transaction is required for Layer A")
    if int(sample_rate_hz) != REQUIRED_SAMPLE_RATE_HZ:
        raise ValueError("Pinned Cyton+Daisy impedance method requires 125 SPS")
    data = np.asarray(acquisition.board_data, dtype=np.float64)
    if data.ndim != 2 or data.shape[1] < REQUIRED_ACTIVE_ROWS:
        raise ValueError("At least 625 complete combined rows are required")
    eeg_rows, timestamp_row = _required_rows(board_id)
    required_max = max(*eeg_rows, timestamp_row)
    if data.shape[0] <= required_max:
        raise ValueError("Board data is missing required Cyton+Daisy rows")
    bounded = np.ascontiguousarray(data[:, -REQUIRED_ACTIVE_ROWS:], dtype=np.float64)
    timestamps = bounded[timestamp_row]
    raw = bounded[eeg_rows[acquisition.channel - 1]]
    if not np.all(np.isfinite(timestamps)):
        raise ValueError("Active impedance timestamps must be finite")
    if not np.all(np.isfinite(raw)):
        raise ValueError("Target-channel impedance samples must be finite")
    return raw


def estimate_acquisition(
    acquisition: CytonImpedanceAcquisition,
    *,
    board_id: int = 2,
    sample_rate_hz: int = REQUIRED_SAMPLE_RATE_HZ,
    method_id: str | None = None,
) -> dict[str, Any]:
    """Produce Layer A with the acquisition's method (default: the new method).

    ``method_id`` overrides the acquisition's own ``method_id``; normally the
    acquisition carries the method its transaction ran, so the estimator always
    matches the channel settings that were on the board.
    """

    resolved = resolve_method_id(
        method_id if method_id is not None else getattr(acquisition, "method_id", METHOD_ID)
    )
    if resolved == LEGACY_METHOD_ID:
        return legacy_estimate_acquisition(
            acquisition, board_id=board_id, sample_rate_hz=sample_rate_hz
        )
    raw = _bounded_target(acquisition, board_id, sample_rate_hz)
    filtered = apply_tone_band_filter(raw, sample_rate_hz)
    window_std = [
        float(np.std(filtered[index * WINDOW_ROWS:(index + 1) * WINDOW_ROWS], ddof=0))
        for index in range(WINDOW_COUNT)
    ]
    window_preclamp = []
    window_kohm = []
    for value in window_std:
        preclamp, clamped = calculate_compatibility_estimate(value)
        window_preclamp.append(preclamp)
        window_kohm.append(clamped / 1000.0)
    # Median of an odd count is one of the five values; the estimate is a
    # monotonic function of the std, so the median estimate, median std and
    # median preclamp all come from the same window.
    median_std = float(np.median(window_std))
    preclamp_ohm, estimate_ohm = calculate_compatibility_estimate(median_std)
    if estimate_ohm / 1000.0 != float(np.median(window_kohm)):  # pragma: no cover - invariant
        raise ValueError("Median window estimate and median window std disagree")
    return {
        "schema_version": MEASUREMENT_SCHEMA_VERSION,
        "channel": acquisition.channel,
        "selector": acquisition.selector,
        "tested_side": "N",
        "method_id": METHOD_ID,
        "sample_rate_hz": int(sample_rate_hz),
        "active_sample_count": int(acquisition.active_sample_count),
        "bounded_active_sample_count": REQUIRED_ACTIVE_ROWS,
        # Rows per estimator window (1 s); the estimator uses all five windows.
        "retained_sample_count": WINDOW_ROWS,
        "estimator_window_count": WINDOW_COUNT,
        "population_std_uV": median_std,
        "window_population_std_uV": window_std,
        "window_preclamp_ohm": window_preclamp,
        "window_estimates_kohm": window_kohm,
        "preclamp_ohm": preclamp_ohm,
        "preclamp_kohm": preclamp_ohm / 1000.0,
        "compatibility_estimate_ohm": estimate_ohm,
        "compatibility_estimate_kohm": estimate_ohm / 1000.0,
        "display_rounded_kohm": round(estimate_ohm / 1000.0, 1),
        "raw_minimum_uV": float(np.min(raw)),
        "raw_maximum_uV": float(np.max(raw)),
        "raw_mean_uV": float(np.mean(raw)),
        "raw_std_uV": float(np.std(raw, ddof=0)),
        "filter_identity": _new_method_record()["filter_pipeline"],
        "method_parameters": method_parameters(METHOD_ID),
        "manual_gain_correction": None,
        "brainflow_output_units": "gain-aware microvolts",
    }


def legacy_estimate_acquisition(
    acquisition: CytonImpedanceAcquisition,
    *,
    board_id: int = 2,
    sample_rate_hz: int = REQUIRED_SAMPLE_RATE_HZ,
) -> dict[str, Any]:
    """Legacy method Layer A (unchanged estimator); evaluability is separate."""

    if not acquisition.succeeded or acquisition.board_data is None:
        raise ValueError("A complete acquired transaction is required for Layer A")
    if int(sample_rate_hz) != REQUIRED_SAMPLE_RATE_HZ:
        raise ValueError("Pinned Cyton+Daisy impedance method requires 125 SPS")
    data = np.asarray(acquisition.board_data, dtype=np.float64)
    if data.ndim != 2 or data.shape[1] < REQUIRED_ACTIVE_ROWS:
        raise ValueError("At least 625 complete combined rows are required")
    eeg_rows, timestamp_row = _required_rows(board_id)
    required_max = max(*eeg_rows, timestamp_row)
    if data.shape[0] <= required_max:
        raise ValueError("Board data is missing required Cyton+Daisy rows")
    bounded = np.ascontiguousarray(data[:, -REQUIRED_ACTIVE_ROWS:], dtype=np.float64)
    timestamps = bounded[timestamp_row]
    target_row = eeg_rows[acquisition.channel - 1]
    raw = bounded[target_row]
    if not np.all(np.isfinite(timestamps)):
        raise ValueError("Active impedance timestamps must be finite")
    if not np.all(np.isfinite(raw)):
        raise ValueError("Target-channel impedance samples must be finite")
    filtered = apply_compatibility_filter(raw, sample_rate_hz)
    retained = filtered[-REQUIRED_ESTIMATOR_ROWS:]
    population_std_uv = float(np.std(retained, ddof=0))
    preclamp_ohm, estimate_ohm = calculate_compatibility_estimate(population_std_uv)
    return {
        "schema_version": MEASUREMENT_SCHEMA_VERSION,
        "channel": acquisition.channel,
        "selector": acquisition.selector,
        "tested_side": "N",
        "method_id": LEGACY_METHOD_ID,
        "sample_rate_hz": int(sample_rate_hz),
        "active_sample_count": int(acquisition.active_sample_count),
        "bounded_active_sample_count": REQUIRED_ACTIVE_ROWS,
        "retained_sample_count": REQUIRED_ESTIMATOR_ROWS,
        "population_std_uV": population_std_uv,
        "preclamp_ohm": preclamp_ohm,
        "preclamp_kohm": preclamp_ohm / 1000.0,
        "compatibility_estimate_ohm": estimate_ohm,
        "compatibility_estimate_kohm": estimate_ohm / 1000.0,
        "display_rounded_kohm": round(estimate_ohm / 1000.0, 1),
        "raw_minimum_uV": float(np.min(raw)),
        "raw_maximum_uV": float(np.max(raw)),
        "raw_mean_uV": float(np.mean(raw)),
        "raw_std_uV": float(np.std(raw, ddof=0)),
        "filter_identity": legacy_method_record()["filter_pipeline"],
        "manual_gain_correction": None,
        "brainflow_output_units": "gain-aware microvolts",
    }


def publish_bounded_raw_evidence(
    acquisition: CytonImpedanceAcquisition,
    output_root: str | Path,
    *,
    board_id: int = 2,
    sample_rate_hz: int = REQUIRED_SAMPLE_RATE_HZ,
) -> dict[str, Any]:
    """Write one bounded compressed NPZ record; never a verbose EEG CSV."""

    if acquisition.board_data is None:
        raise ValueError("Raw evidence requires acquired board data")
    data = np.asarray(acquisition.board_data, dtype=np.float64)
    if data.ndim != 2 or data.shape[1] < REQUIRED_ACTIVE_ROWS:
        raise ValueError("Raw evidence requires at least 625 complete rows")
    eeg_rows, timestamp_row = _required_rows(board_id)
    bounded = np.ascontiguousarray(data[:, -REQUIRED_ACTIVE_ROWS:], dtype=np.float64)
    eeg = np.ascontiguousarray(bounded[eeg_rows, :], dtype=np.float64)
    timestamps = np.ascontiguousarray(bounded[timestamp_row, :], dtype=np.float64)
    method = resolve_method_id(getattr(acquisition, "method_id", METHOD_ID))
    legacy = method == LEGACY_METHOD_ID
    # Legacy estimates from the final 1 s (125 rows); the current method from
    # all 625 rows as five consecutive 1-s windows (fix round).
    # The current method's estimator input IS the full ``eeg_uv`` window, so it
    # is not stored twice (keeps the file well inside its 200000-byte bound).
    estimator_rows = REQUIRED_ESTIMATOR_ROWS if legacy else REQUIRED_ACTIVE_ROWS
    estimator_windows = (
        None if legacy
        else {"window_rows": WINDOW_ROWS, "window_count": WINDOW_COUNT, "aggregation": "median"}
    )
    arrays = {"eeg_uv": eeg, "timestamps": timestamps}
    if legacy:
        arrays["estimator_eeg_uv"] = np.ascontiguousarray(eeg[:, -estimator_rows:], dtype=np.float64)
    inventory = [*arrays, "metadata_json"]
    if not np.all(np.isfinite(eeg)) or not np.all(np.isfinite(timestamps)):
        raise ValueError("Raw evidence contains non-finite values")
    destination = Path(output_root) / acquisition.transaction_id
    destination.mkdir(parents=True, exist_ok=False)
    path = destination / "impedance_window.v1.npz"
    temporary = destination / ".impedance_window.v1.npz.tmp"
    metadata = {
        "schema_version": RAW_EVIDENCE_SCHEMA_VERSION,
        "transaction_id": acquisition.transaction_id,
        "method_id": method,
        "dtype": "float64",
        "shape": [16, REQUIRED_ACTIVE_ROWS],
        "estimator_shape": [16, estimator_rows],
        "timestamp_shape": [REQUIRED_ACTIVE_ROWS],
        "sample_rate_hz": int(sample_rate_hz),
        "active_sample_inventory": int(acquisition.active_sample_count),
        "bounded_active_rows": REQUIRED_ACTIVE_ROWS,
        "retained_estimator_rows": estimator_rows,
        **(
            {"estimator_windows": estimator_windows, "estimator_source": "eeg_uv (all 625 rows)"}
            if estimator_windows else {}
        ),
        "channel_row_map": {f"CH{index:02d}": row for index, row in enumerate(eeg_rows, start=1)},
        "timestamp_row": timestamp_row,
        "scientific_analysis_eligible": False,
        "evidence_class": "operational_qc_only",
    }
    try:
        with temporary.open("wb") as handle:
            np.savez_compressed(
                handle,
                **arrays,
                metadata_json=np.asarray(json.dumps(metadata, sort_keys=True, separators=(",", ":"))),
            )
        temporary.replace(path)
        if path.stat().st_size > MAX_RAW_EVIDENCE_BYTES:
            raise ValueError("Compressed impedance evidence exceeds its 200000-byte bound")
    except Exception:
        if path.exists():
            path.unlink()
        raise
    finally:
        if temporary.exists():
            temporary.unlink()
        if not path.exists() and destination.exists():
            destination.rmdir()
    content = path.read_bytes()
    record = {
        "schema_version": RAW_EVIDENCE_SCHEMA_VERSION,
        "reference": f"{acquisition.transaction_id}/impedance_window.v1.npz",
        "byte_size": len(content),
        "sha256": "sha256:" + hashlib.sha256(content).hexdigest(),
        "dtype": "float64",
        "shape": [16, REQUIRED_ACTIVE_ROWS],
        "estimator_shape": [16, estimator_rows],
        "sample_rate_hz": int(sample_rate_hz),
        "active_sample_inventory": int(acquisition.active_sample_count),
        "scientific_analysis_eligible": False,
        "inventory": inventory,
    }
    if estimator_windows:
        record["estimator_windows"] = dict(estimator_windows)
    return record


__all__ = [
    "FILTER_ID",
    "KNOWN_METHOD_IDS",
    "LEGACY_IMPEDANCE_ACTIVE_SETTINGS_FIELDS",
    "LEGACY_METHOD_DESCRIPTION",
    "LEGACY_METHOD_ID",
    "METHOD_DESCRIPTION",
    "METHOD_ID",
    "MAX_RAW_EVIDENCE_BYTES",
    "MEASUREMENT_SCHEMA_VERSION",
    "TONE_BAND_HZ",
    "TONE_FILTER_ID",
    "TONE_FREQUENCY_HZ",
    "apply_compatibility_filter",
    "apply_tone_band_filter",
    "calculate_compatibility_estimate",
    "estimate_acquisition",
    "legacy_estimate_acquisition",
    "legacy_method_record",
    "method_parameters",
    "method_record",
    "publish_bounded_raw_evidence",
]
