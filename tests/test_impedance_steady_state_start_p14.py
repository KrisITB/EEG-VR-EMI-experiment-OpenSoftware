"""P14 / T-271 (human researcher, D-129, option 2): the new impedance method's
band-pass starts from its steady state (``sosfilt_zi`` scaled by the first
sample), so a DC offset in the first samples no longer rings through window 1.
All five windows are kept; tolerance, contact limits and the median rule are
unchanged."""

from __future__ import annotations

import math

import numpy as np
import pytest
from brainflow.board_shim import BoardShim
from scipy import signal as scipy_signal

from eeg import cyton_impedance_estimator as estimator
from eeg.cyton_impedance_transaction import CytonImpedanceAcquisition

pytestmark = pytest.mark.tier1

SELECTORS = "12345678QWERTYUI"
SOS = scipy_signal.butter(4, [27.0, 37.0], btype="bandpass", fs=125, output="sos")


def _acq(channel, values):
    data = np.zeros((BoardShim.get_num_rows(2), 625), dtype=np.float64)
    data[BoardShim.get_timestamp_channel(2)] = np.arange(625) / 125.0
    data[BoardShim.get_eeg_channels(2)[channel - 1]] = values
    return CytonImpedanceAcquisition(
        transaction_id="33333333-3333-3333-3333-333333333333", channel=channel,
        selector=SELECTORS[channel - 1], connection_generation=1, status="acquired",
        blocking_reasons=[], warnings=[], events=[], configuration_snapshot={},
        active_command="x", active_response=None, disable_restore_command="r",
        disable_restore_response=None, prior_stream_intent=True, prior_stream_restored=True,
        restoration_status="acknowledged", active_sample_count=625, board_data=data,
        method_id=estimator.METHOD_ID,
    )


def _kohm(std):
    return max(0.0, math.sqrt(2) * std * 1e-6 / 6e-9 - 2200.0) / 1000.0


def _zero_state_windows(values):
    """The pre-P14 (zero initial state) per-window estimates, kohm."""
    f = scipy_signal.sosfilt(SOS, np.asarray(values, dtype=np.float64))
    return [_kohm(np.std(f[i * 125:(i + 1) * 125])) for i in range(5)]


def _tone(kohm, t):
    std_uv = (kohm * 1000.0 + 2200.0) * 6e-9 / math.sqrt(2.0) / 1e-6
    return std_uv * math.sqrt(2.0) * np.sin(2 * np.pi * 31.25 * t + 0.7)


def test_dc_offset_does_not_inflate_window_one():
    t = np.arange(625) / 125.0
    rng = np.random.default_rng(14)
    values = 300_000.0 + _tone(100.0, t) + rng.normal(0.0, 5.0, 625)
    # The scenario is meaningful: the old zero-state start inflates window 1.
    old = _zero_state_windows(values)
    assert max(old) / min(old) > 1.5
    result = estimator.estimate_acquisition(_acq(1, values))
    w = result["window_estimates_kohm"]
    assert len(w) == 5
    # Stated tolerance: window 1 within 8 % of the median of windows 2-5 (window 1
    # reads about 5 % low by construction: the 8-pole band-pass's own turn-on delay
    # for the tone, ~17 samples to 95 % level, not the tone's phase at sample 0; it
    # is rejected by the median of five; the old start gave ~18x), every window
    # within 10 % of each other, and the median within 5 % of the true 100 kOhm.
    assert w[0] == pytest.approx(float(np.median(w[1:])), rel=0.08)
    assert max(w) / min(w) < 1.10
    assert result["compatibility_estimate_kohm"] == pytest.approx(100.0, rel=0.05)


def test_no_dc_offset_result_unchanged():
    t = np.arange(625) / 125.0
    rng = np.random.default_rng(15)
    values = _tone(60.0, t) + rng.normal(0.0, 5.0, 625)
    result = estimator.estimate_acquisition(_acq(2, values))
    old = _zero_state_windows(values)
    # Stated tolerance: windows 2-5 and the median within 0.1 % of the old code.
    assert result["window_estimates_kohm"][1:] == pytest.approx(old[1:], rel=1e-3)
    assert result["compatibility_estimate_kohm"] == pytest.approx(float(np.median(old)), rel=1e-3)


def test_filter_identity_names_the_steady_state_start():
    record = estimator.method_record()["filter_pipeline"]
    assert record["operations"][1]["initial_state"] == "steady_state_sosfilt_zi_scaled_by_first_sample"
    assert "zero_state" not in estimator.TONE_FILTER_ID


def _summary(*, with_filter_id=True):
    params = dict(estimator.method_parameters(estimator.METHOD_ID))
    params["method_record_digest"] = "sha256:x"
    if not with_filter_id:
        params.pop("filter_id", None)  # a scan stamped before P14 (zero-state start)
    return {"method_id": estimator.METHOD_ID, "method_parameters": params}


def test_zero_state_stamped_summary_does_not_pair_with_current_filter_summary():
    from eeg import impedance_methods as im
    old, new = _summary(with_filter_id=False), _summary()
    assert estimator.method_parameters(estimator.METHOD_ID)["filter_id"] == estimator.TONE_FILTER_ID
    assert im.stored_method_pairing_key(old) != im.stored_method_pairing_key(new)
    # old records stay readable: they still qualify for display/gates by status.
    assert im.stored_method_qualifies(old)


def test_two_current_filter_summaries_still_pair():
    from eeg import impedance_methods as im
    assert im.stored_method_pairing_key(_summary()) == im.stored_method_pairing_key(_summary())
