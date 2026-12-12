"""modelled chain gain and minimum-detectable-amplitude calculators.

The noise floor is fixed by (operator; closes FR-03)
it is computed after collection by :mod:`eeg.analysis.noise_floor` (median PSD
over the 1-4 Hz neighbourhood, +/-1 Hz excluded, all retained epochs of all
accepted Runs). That module reuses the pure calculators here:

* :func:`component_gain_db` / :func:`component_gain_linear` -- the modelled
  chain gain |G(f)| per rail for one component registry entry, taken from the
  frozen transfer model already in :mod:`eeg.analysis.components` (ADS1299
  sinc3 decimation; Daisy adjacent-sample average). This reproduces Astra's
  hardware-session-5 ``nominal_transfer`` figures exactly (checked in
  ``tests/test_sensitivity_table.py`` against fixed numeric fixtures; no audit
  file is read at runtime).
* :func:`minimum_detectable_amplitude` -- the formula
  ``A_min = sqrt(P_floor,band) / |G(f)|``: the electrode-referred amplitude
  whose chain-gain-attenuated output power equals the floor's band power
  (+3 dB above the floor), amplitude taken as the square root of power.

The module reads no data, runs no estimator, and prints no table; the table
is the saved artifact rendered by :mod:`eeg.reports.sensitivity_table`.
"""

from __future__ import annotations

import math


DETECTION_CRITERION_DB = 3.0


def _linear_gain_to_db(linear_gain: object) -> float | None:
    """20*log10(|gain|); ``None`` for a zero/negative/missing linear gain
    (an exact null in the sinc filter -- infinite attenuation, not a real
    finite dB figure to report)."""

    if not isinstance(linear_gain, (int, float)):
        return None
    value = float(linear_gain)
    if value <= 0.0:
        return None
    return 20.0 * math.log10(value)


def component_gain_db(component: dict) -> dict:
    """Per-rail modelled gain (dB) for one component registry entry.

    ``wireless_total_gain_db`` composes the same-chip ADS1299 sinc3
    decimation the Daisy board's own converter performs (identical formula
    to the SD rail, evaluated at the same physical frequency) with the
    additional adjacent-sample-averaging attenuation the wireless link
    applies on top -- dB values add under this multiplicative-in-linear-gain
    model. This reproduces Astra's own ``wireless_total_gain_db`` figures
    exactly (see the test module). Printed alongside the table as an
    assumption; :func:`component_gain_linear` below is what the A_min
    formula itself uses.
    """

    prediction = component.get("transfer_prediction") or {}
    sd_gain_db = _linear_gain_to_db(prediction.get("ads1299_gain_linear"))
    wireless_averaging_gain_db = _linear_gain_to_db(
        prediction.get("wireless_averaging_gain_linear")
    )
    wireless_total_gain_db = (
        None
        if sd_gain_db is None or wireless_averaging_gain_db is None
        else sd_gain_db + wireless_averaging_gain_db
    )
    return {
        "sd_gain_db": sd_gain_db,
        "wireless_averaging_gain_db": wireless_averaging_gain_db,
        "wireless_gain_db": wireless_total_gain_db,
    }


def component_gain_linear(component: dict) -> dict:
    """Per-rail modelled |G(f)| (linear, unitless) for one component
    registry entry -- exactly Astra's ``nominal_transfer`` chain gain, in
    the linear units :func:`minimum_detectable_amplitude` divides by.
    ``None`` when the registry's own transfer prediction is missing or an
    exact null (never a fabricated gain)."""

    prediction = component.get("transfer_prediction") or {}
    sd_gain = prediction.get("ads1299_gain_linear")
    sd_gain_linear = float(sd_gain) if isinstance(sd_gain, (int, float)) else None
    wireless_averaging = prediction.get("wireless_averaging_gain_linear")
    wireless_gain_linear = (
        None
        if sd_gain_linear is None or not isinstance(wireless_averaging, (int, float))
        else sd_gain_linear * float(wireless_averaging)
    )
    return {
        "sd_gain_linear": sd_gain_linear,
        "wireless_gain_linear": wireless_gain_linear,
    }


def minimum_detectable_amplitude(
    band_power_uv2: float | None, gain_linear: float | None
) -> float | None:
    """A_min = sqrt(P_floor,band) / |G(f)|. ``None`` when either
    input is unavailable, the band power is negative, or the gain is
    exactly zero (an exact null in the sinc filter -- undefined/infinite
    minimum detectable amplitude, never a fabricated finite number)."""

    if not isinstance(band_power_uv2, (int, float)) or band_power_uv2 < 0:
        return None
    if not isinstance(gain_linear, (int, float)) or gain_linear == 0:
        return None
    return float(math.sqrt(float(band_power_uv2)) / abs(float(gain_linear)))


__all__ = [
    "DETECTION_CRITERION_DB",
    "component_gain_db",
    "component_gain_linear",
    "minimum_detectable_amplitude",
]
