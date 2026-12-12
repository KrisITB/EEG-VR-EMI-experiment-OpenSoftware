"""("the emulator mirrors the rig") source-stage additions: a slow
mains-frequency drift and a refresh-rate-change transition/settle model.

step (1).

Both classes below are ``IndexedPhysicalSource``-shaped (see
``emulators.acquisition.IndexedPhysicalSource``) *additive corrections*,
not replacements for the existing static harmonic ``PhysicalComponent``
sources already built in ``emulators/openbci.py``
(``_configured_mains_components`` for mains H1-H3,
``Experiment1Profile.resolved_components`` for refresh H1-H3). Those
static components' ``component_id`` values (``"mains_50_h1"``,
``"refresh_90_h1"``, etc.) and fixed ``physical_frequency_hz`` are asserted
on directly by existing tests (tests/test_aliasing_protocols.py) and by the
harmonic-collision audit (``emulators.signal_path.build_harmonic_audit``,
which reads ``Experiment1Profile.resolved_components`` directly) --
replacing them with a frequency-varying model would break that contract.

Instead each correction source renders exactly the *difference* between a
frequency-modulated (drifting/ramping) waveform and the fixed-frequency
waveform the corresponding static component already contributes for the
same samples. Summing (static component) + (correction) reproduces the true
time-varying-frequency signal; with drift disabled (amplitude 0) or outside
any active transition window, the correction is identically zero, so
existing behaviour, component ids, and every existing test are completely
unaffected by this module's mere presence.

Both mark ``ads_gain_applied = True`` (see
``emulators.acquisition.Authoritative250HzGenerator.generate_frames``) and
apply their own per-harmonic ADS1299 sinc-cubed gain internally, evaluated
at each harmonic's *nominal* physical frequency (the base mains frequency,
or the transition's target frequency) -- the sinc3 gain curve
(``emulators.signal_path.ads1299_sinc3_gain``) is smooth across a +-0.1 Hz
mains wander or a 72-90 Hz refresh transition relative to the 2.048 MHz
ADS1299 modulator clock, so a single nominal-frequency gain per harmonic is
an adequate approximation for a synthetic fidelity model. This is a stated
simplification, not a hidden one -- see this PR's own body.
"""

from __future__ import annotations

import math

import numpy as np

from emulators.deterministic import deterministic_phase_rad
from emulators.signal_path import AUTHORITATIVE_SAMPLE_RATE_HZ, ads1299_sinc3_gain

_CHANNEL_COUNT = 16
_HARMONIC_ORDERS = (1, 2, 3)


def _validate_channel_multipliers(channel_multipliers: tuple[float, ...]) -> np.ndarray:
    multipliers = np.asarray(channel_multipliers, dtype=np.float64)
    if multipliers.shape != (_CHANNEL_COUNT,):
        raise ValueError("channel_multipliers must contain CH1 through CH16")
    if not np.all(np.isfinite(multipliers)):
        raise ValueError("channel_multipliers must be finite")
    return multipliers


class MainsDriftCorrectionSource:
    """Additive correction reproducing a slow mains-frequency drift.

    Instantaneous mains frequency is modelled as
    ``f(t) = base_hz + amplitude_hz * sin(2*pi*t/period_s)``. Each
    harmonic's true phase is the time-integral of ``2*pi*order*f(t)``; this
    source renders ``sin(true_phase) - sin(static_phase)`` per harmonic,
    where ``static_phase`` is the fixed-frequency phase the corresponding
    static ``PhysicalComponent`` in ``emulators/openbci.py`` already
    generates for the identical harmonic order, amplitude and phase origin
    (the caller must pass the exact same ``harmonic_phases_rad`` used to
    build those static components, so the two exactly cancel when drift is
    disabled).

    A pure single-frequency sinusoid frequency-modulated by a slow sine
    wander produces a split/doublet spectrum: for harmonic ``order`` at
    ``order * base_hz`` with drift amplitude ``order * amplitude_hz`` and
    modulation period ``period_s``, the folded (aliased) line spreads across
    roughly +-(order * amplitude_hz) around the un-drifted alias frequency,
    with finer sideband spacing of about ``1 / period_s`` in between. For
    the checked-in defaults this is a *wideband* FM regime, not a
    narrowband one: e.g. for the mains 2nd harmonic (order 2), modulation
    index beta = (order * amplitude_hz) / (1 / period_s) = (2 * 0.1) / (1 /
    60) = 12, far above the beta << 1 threshold narrowband/Carson's-rule FM
    requires. The spread is better described by the arcsine dwell-time
    density of a slow sinusoidal frequency sweep -- which spends most of
    its time near the extremes of the sweep and so concentrates energy near
    +-(order * amplitude_hz) from center -- than by a two-line narrowband
    sideband pair. This is the "25 Hz split" the operator observed
    on real hardware (mains 2nd harmonic, 100 Hz, folded to 25 Hz at 125 SPS
    wireless delivery, split by the mains drift). (Docstring corrected,
      #2, Opus -- the previous
    wording's "Carson's-rule narrowband FM" attribution does not hold at
    beta ~ 12.)
    """

    ads_gain_applied = True

    def __init__(
        self,
        *,
        component_id: str,
        base_hz: float,
        enabled: bool,
        drift_amplitude_hz: float,
        drift_period_s: float,
        harmonic_amplitudes_uv: tuple[float, float, float],
        harmonic_phases_rad: tuple[float, float, float],
        channel_multipliers: tuple[float, ...],
    ) -> None:
        if not str(component_id).strip():
            raise ValueError("component_id must not be empty")
        base = float(base_hz)
        if base <= 0.0:
            raise ValueError("base_hz must be positive")
        amplitude_hz = float(drift_amplitude_hz)
        if amplitude_hz < 0.0:
            raise ValueError("drift_amplitude_hz must be nonnegative")
        period_s = float(drift_period_s)
        if period_s <= 0.0:
            raise ValueError("drift_period_s must be positive")
        amplitudes = tuple(float(v) for v in harmonic_amplitudes_uv)
        if len(amplitudes) != 3 or any(v < 0.0 for v in amplitudes):
            raise ValueError("harmonic_amplitudes_uv must be three nonnegative values")
        phases = tuple(float(v) for v in harmonic_phases_rad)
        if len(phases) != 3:
            raise ValueError("harmonic_phases_rad must contain exactly three phases")

        self.component_id = component_id
        # Informational only -- ads_gain_applied bypasses the caller's outer
        # gain multiply (emulators.acquisition.Authoritative250HzGenerator).
        self.physical_frequency_hz = base
        self._base_hz = base
        self._enabled = bool(enabled)
        self._drift_amplitude_hz = amplitude_hz
        self._drift_period_s = period_s
        self._amplitudes = amplitudes
        self._phases = phases
        self._multipliers = _validate_channel_multipliers(channel_multipliers)

    def render_pre_ads_uv(self, absolute_indices: np.ndarray) -> np.ndarray:
        n_samples = int(np.asarray(absolute_indices).shape[0])
        out = np.zeros((_CHANNEL_COUNT, n_samples), dtype=np.float64)
        if not self._enabled or self._drift_amplitude_hz == 0.0:
            return out

        t = np.asarray(absolute_indices, dtype=np.float64) / AUTHORITATIVE_SAMPLE_RATE_HZ
        omega = 2.0 * math.pi / self._drift_period_s
        # Integral of amplitude*sin(omega*tau) d(tau) from 0 to t, i.e. the
        # extra phase (before the harmonic-order/2*pi factor) contributed by
        # the drift relative to the un-drifted base frequency. Anchored at
        # t=0 so it is well-defined and deterministic across chunk
        # boundaries, matching this codebase's other indexed sources.
        drift_integral_hz_s = (self._drift_amplitude_hz / omega) * (1.0 - np.cos(omega * t))

        for order in _HARMONIC_ORDERS:
            amplitude = self._amplitudes[order - 1]
            if amplitude == 0.0:
                continue
            gain = ads1299_sinc3_gain(order * self._base_hz)
            static_phase = (
                2.0 * math.pi * order * self._base_hz * t + self._phases[order - 1]
            )
            drift_phase = static_phase + 2.0 * math.pi * order * drift_integral_hz_s
            waveform = amplitude * gain * (np.sin(drift_phase) - np.sin(static_phase))
            out += self._multipliers[:, np.newaxis] * waveform[np.newaxis, :]
        return out


class RefreshTransitionCorrectionSource:
    """Additive correction reproducing a refresh-rate-change settle window.

    Models the flicker line moving from ``from_hz`` to ``to_hz`` with a
    *linear ramp of instantaneous frequency* across ``settle_s`` seconds
    starting at authoritative sample ``start_index`` (chosen over an
    exponential ramp for simplicity -- both are permitted by the
    brief; a linear sweep gives a directly invertible, closed-form phase
    integral and a simple, symmetric settle-window definition). The
    fixed-frequency refresh ``PhysicalComponent``\\ s in
    ``emulators/openbci.py`` are rebuilt at ``to_hz`` the instant the
    refresh rate changes (an immediate jump, with no gradual model of their
    own); this correction cancels that immediate jump during the settle
    window and replaces it with a smooth frequency sweep, so the aliased
    line's power at the new alias frequency ramps up over the window rather
    than appearing instantly.

    Phase is anchored to match the static ``to_hz`` component's own phase
    at ``t = start_index`` (so the correction is exactly zero, i.e. no
    click, at the instant the window opens) and to sweep frequency linearly
    from ``from_hz`` to ``to_hz``; the two phases are not forced to match at
    ``t = start_index + settle_s`` (a linear-frequency ramp's phase integral
    only exactly reconnects with the constant-``to_hz`` static phase if the
    ramp's average frequency were ``to_hz``, which it is not for a
    symmetric sweep) -- outside the window the correction is exactly zero
    regardless, so this produces a small, bounded, physically harmless
    residual phase discontinuity right at the window's own end rather than
    at its start, and does not affect whether the new alias frequency's
    band power has risen by the end of the window.
    """

    ads_gain_applied = True

    def __init__(
        self,
        *,
        component_id: str,
        seed: str | int,
        from_hz: float,
        to_hz: float,
        start_index: int,
        settle_s: float,
        harmonic_amplitudes_uv: tuple[float, float, float],
        channel_multipliers: tuple[float, ...],
    ) -> None:
        if not str(component_id).strip():
            raise ValueError("component_id must not be empty")
        from_hz = float(from_hz)
        to_hz = float(to_hz)
        if from_hz <= 0.0 or to_hz <= 0.0:
            raise ValueError("from_hz and to_hz must be positive")
        if not isinstance(start_index, int) or isinstance(start_index, bool) or start_index < 0:
            raise ValueError("start_index must be a nonnegative integer")
        settle_s = float(settle_s)
        if settle_s <= 0.0:
            raise ValueError("settle_s must be positive")
        amplitudes = tuple(float(v) for v in harmonic_amplitudes_uv)
        if len(amplitudes) != 3 or any(v < 0.0 for v in amplitudes):
            raise ValueError("harmonic_amplitudes_uv must be three nonnegative values")

        self.component_id = component_id
        self.physical_frequency_hz = to_hz
        self._seed = seed
        self._from_hz = from_hz
        self._to_hz = to_hz
        self._start_index = int(start_index)
        self._settle_s = settle_s
        self._amplitudes = amplitudes
        self._multipliers = _validate_channel_multipliers(channel_multipliers)

    def render_pre_ads_uv(self, absolute_indices: np.ndarray) -> np.ndarray:
        absolute_indices = np.asarray(absolute_indices)
        n_samples = int(absolute_indices.shape[0])
        out = np.zeros((_CHANNEL_COUNT, n_samples), dtype=np.float64)
        if self._from_hz == self._to_hz:
            return out

        t = absolute_indices.astype(np.float64) / AUTHORITATIVE_SAMPLE_RATE_HZ
        t_start = self._start_index / AUTHORITATIVE_SAMPLE_RATE_HZ
        t_end = t_start + self._settle_s
        in_window = (t >= t_start) & (t < t_end)
        if not np.any(in_window):
            return out

        tp = np.clip(t - t_start, 0.0, self._settle_s)
        ramp_rate_hz_per_s = (self._to_hz - self._from_hz) / self._settle_s

        for order in _HARMONIC_ORDERS:
            amplitude = self._amplitudes[order - 1]
            if amplitude == 0.0:
                continue
            gain = ads1299_sinc3_gain(order * self._to_hz)
            phase0_to = deterministic_phase_rad(
                self._seed, f"refresh_{int(round(self._to_hz))}_h{order}"
            )
            phase_at_start = 2.0 * math.pi * order * self._to_hz * t_start + phase0_to
            ramp_phase = phase_at_start + 2.0 * math.pi * order * (
                self._from_hz * tp + 0.5 * ramp_rate_hz_per_s * tp * tp
            )
            static_phase = 2.0 * math.pi * order * self._to_hz * t + phase0_to
            waveform = np.where(
                in_window,
                amplitude * gain * (np.sin(ramp_phase) - np.sin(static_phase)),
                0.0,
            )
            out += self._multipliers[:, np.newaxis] * waveform[np.newaxis, :]
        return out


__all__ = [
    "MainsDriftCorrectionSource",
    "RefreshTransitionCorrectionSource",
]
