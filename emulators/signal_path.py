"""Pure Experiment 1 acquisition-path mathematics.

The physical source, ideal ADS1299 sinc-cubed magnitude response, sampled
250-SPS representation, and expected Cyton+Daisy adjacent-sample average are
kept as separate sequential stages.  ADS gain is evaluated at the physical
frequency before sampling at 250 SPS.  The adjacent-average response describes
a later operation on that 250-SPS sequence; because its magnitude response is
250-Hz periodic and even, it can equivalently be evaluated at the physical
frequency or at its 250-SPS alias coordinate.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
import math
from typing import Any

import numpy as np


ADS1299_CLOCK_HZ = 2_048_000.0
ADS1299_MODULATOR_HZ = 1_024_000.0
ADS1299_DECIMATION_RATIO = 4096
AUTHORITATIVE_SAMPLE_RATE_HZ = 250.0
WIRELESS_SAMPLE_RATE_HZ = 125.0

ADS1299_MODEL_VERSION = "ads1299_sinc3_ideal_magnitude_v1"
ADJACENT_AVERAGE_MODEL_VERSION = "cyton_daisy_adjacent_average_expected_v1"

_CHANNEL_COUNT = 16
_EXACT_COLLISION_ABS_TOL_HZ = 1e-12
_ZERO_LOCATION_EPS_MULTIPLIER = 64.0


def _finite(value: float, label: str) -> float:
    number = float(value)
    if not math.isfinite(number):
        raise ValueError(f"{label} must be finite")
    return number


def _json_number(value: float) -> float | None:
    return float(value) if math.isfinite(float(value)) else None


@dataclass(frozen=True)
class PhysicalComponent:
    """One independently configured physical-frequency source component."""

    component_id: str
    family: str
    condition_refresh_rate_hz: float
    harmonic_order: int
    physical_frequency_hz: float
    source_amplitude_uv: float
    phase_rad: float
    channel_multipliers: tuple[float, ...]
    provenance: str

    def __post_init__(self) -> None:
        if not str(self.component_id).strip():
            raise ValueError("component_id must not be empty")
        if not str(self.family).strip():
            raise ValueError("family must not be empty")
        if not str(self.provenance).strip():
            raise ValueError("provenance must not be empty")
        refresh_rate = _finite(self.condition_refresh_rate_hz, "condition_refresh_rate_hz")
        frequency = _finite(self.physical_frequency_hz, "physical_frequency_hz")
        amplitude = _finite(self.source_amplitude_uv, "source_amplitude_uv")
        phase = _finite(self.phase_rad, "phase_rad")
        if refresh_rate <= 0.0 or frequency < 0.0:
            raise ValueError("component frequencies must be positive or zero as appropriate")
        if not isinstance(self.harmonic_order, int) or isinstance(self.harmonic_order, bool):
            raise ValueError("harmonic_order must be a positive integer")
        if self.harmonic_order <= 0:
            raise ValueError("harmonic_order must be a positive integer")
        if amplitude < 0.0:
            raise ValueError("source_amplitude_uv must be nonnegative")
        multipliers = tuple(float(value) for value in self.channel_multipliers)
        if len(multipliers) != _CHANNEL_COUNT:
            raise ValueError("channel_multipliers must contain CH1 through CH16")
        if not all(math.isfinite(value) for value in multipliers):
            raise ValueError("channel_multipliers must be finite")
        object.__setattr__(self, "condition_refresh_rate_hz", refresh_rate)
        object.__setattr__(self, "physical_frequency_hz", frequency)
        object.__setattr__(self, "source_amplitude_uv", amplitude)
        object.__setattr__(self, "phase_rad", phase)
        object.__setattr__(self, "channel_multipliers", multipliers)

    def to_metadata(self) -> dict[str, Any]:
        return {
            "component_id": self.component_id,
            "family": self.family,
            "condition_refresh_rate_hz": self.condition_refresh_rate_hz,
            "harmonic_order": self.harmonic_order,
            "physical_frequency_hz": self.physical_frequency_hz,
            "source_amplitude_uv": self.source_amplitude_uv,
            "phase_rad": self.phase_rad,
            "channel_multipliers": list(self.channel_multipliers),
            "provenance": self.provenance,
        }


@dataclass(frozen=True)
class ComponentTransfer:
    """Stage-separated transfer metadata for one physical component."""

    component: PhysicalComponent
    ads_model_version: str
    ads_gain_linear: float
    ads_gain_db: float
    ads_attenuation_db: float
    ads_zero_gain: bool
    sd_sample_rate_hz: float
    sd_alias_hz: float
    sd_amplitudes_uv: tuple[float, ...]
    adjacent_average_model_version: str
    adjacent_average_gain_linear: float
    adjacent_average_gain_db: float
    adjacent_average_attenuation_db: float
    adjacent_average_zero_gain: bool
    wireless_sample_rate_hz: float
    wireless_alias_hz: float
    wireless_amplitudes_uv: tuple[float, ...]

    def to_metadata(self) -> dict[str, Any]:
        """Return strict-JSON-compatible metadata.

        Infinite gain/attenuation values remain exact in this dataclass and are
        converted to ``None`` only at this serialization boundary.
        """

        return {
            **self.component.to_metadata(),
            "ads_model_version": self.ads_model_version,
            "ads_gain_linear": self.ads_gain_linear,
            "ads_gain_db": _json_number(self.ads_gain_db),
            "ads_attenuation_db": _json_number(self.ads_attenuation_db),
            "ads_zero_gain": self.ads_zero_gain,
            "sd_sample_rate_hz": self.sd_sample_rate_hz,
            "sd_alias_hz": self.sd_alias_hz,
            "sd_amplitudes_uv": list(self.sd_amplitudes_uv),
            "adjacent_average_model_version": self.adjacent_average_model_version,
            "adjacent_average_gain_linear": self.adjacent_average_gain_linear,
            "adjacent_average_gain_db": _json_number(self.adjacent_average_gain_db),
            "adjacent_average_attenuation_db": _json_number(
                self.adjacent_average_attenuation_db
            ),
            "adjacent_average_zero_gain": self.adjacent_average_zero_gain,
            "wireless_sample_rate_hz": self.wireless_sample_rate_hz,
            "wireless_alias_hz": self.wireless_alias_hz,
            "wireless_amplitudes_uv": list(self.wireless_amplitudes_uv),
        }


class CollisionKind(Enum):
    EXACT = "exact"
    NEAR = "near"
    NONE = "none"


@dataclass(frozen=True)
class HarmonicAuditEntry:
    condition_refresh_rate_hz: float
    harmonic_order: int
    physical_frequency_hz: float
    sd_alias_hz: float
    wireless_alias_hz: float
    ads_gain_linear: float
    adjacent_average_gain_linear: float
    generated: bool
    generated_component_id: str | None
    source_amplitude_uv: float | None
    provenance: str
    ads_model_version: str = ADS1299_MODEL_VERSION
    adjacent_average_model_version: str = ADJACENT_AVERAGE_MODEL_VERSION

    def to_metadata(self) -> dict[str, Any]:
        return {
            "condition_refresh_rate_hz": self.condition_refresh_rate_hz,
            "harmonic_order": self.harmonic_order,
            "physical_frequency_hz": self.physical_frequency_hz,
            "sd_alias_hz": self.sd_alias_hz,
            "wireless_alias_hz": self.wireless_alias_hz,
            "ads_gain_linear": self.ads_gain_linear,
            "adjacent_average_gain_linear": self.adjacent_average_gain_linear,
            "generated": self.generated,
            "generated_component_id": self.generated_component_id,
            "source_amplitude_uv": self.source_amplitude_uv,
            "provenance": self.provenance,
            "ads_model_version": self.ads_model_version,
            "adjacent_average_model_version": self.adjacent_average_model_version,
        }


def alias_coordinate_hz(frequency_hz: float, sample_rate_hz: float) -> float:
    """Fold a frequency to the nonnegative Nyquist coordinate."""

    frequency = _finite(frequency_hz, "frequency_hz")
    sample_rate = _finite(sample_rate_hz, "sample_rate_hz")
    if sample_rate <= 0.0:
        raise ValueError("sample_rate_hz must be positive")
    folded = abs(((frequency + sample_rate / 2.0) % sample_rate) - sample_rate / 2.0)
    return 0.0 if folded == 0.0 else float(folded)


def _is_near_integer(value: float) -> bool:
    nearest = round(value)
    tolerance = _ZERO_LOCATION_EPS_MULTIPLIER * np.finfo(np.float64).eps * max(
        1.0, abs(value)
    )
    return abs(value - nearest) <= tolerance


def ads1299_sinc3_gain(
    frequency_hz: float,
    *,
    modulator_hz: float = ADS1299_MODULATOR_HZ,
    decimation_ratio: int = ADS1299_DECIMATION_RATIO,
) -> float:
    """Ideal ADS1299 sinc-cubed magnitude gain at physical frequency.

    The result is applied before the physical component is sampled into the
    authoritative 250-SPS representation.
    """

    frequency = abs(_finite(frequency_hz, "frequency_hz"))
    modulator = _finite(modulator_hz, "modulator_hz")
    if modulator <= 0.0:
        raise ValueError("modulator_hz must be positive")
    if not isinstance(decimation_ratio, int) or isinstance(decimation_ratio, bool):
        raise ValueError("decimation_ratio must be a positive integer")
    if decimation_ratio <= 0:
        raise ValueError("decimation_ratio must be a positive integer")
    if frequency == 0.0:
        return 1.0

    denominator_coordinate = frequency / modulator
    numerator_coordinate = decimation_ratio * denominator_coordinate

    # At an integer modulator multiple both numerator and denominator vanish;
    # the continuous limiting magnitude is unity.  Otherwise a nonzero integer
    # numerator coordinate is an exact sinc zero.
    if _is_near_integer(denominator_coordinate):
        return 1.0
    if _is_near_integer(numerator_coordinate):
        return 0.0

    ratio = np.sinc(numerator_coordinate) / np.sinc(denominator_coordinate)
    return float(abs(ratio) ** 3)


def adjacent_average_gain(
    frequency_hz: float,
    *,
    source_sample_rate_hz: float = AUTHORITATIVE_SAMPLE_RATE_HZ,
) -> float:
    """Magnitude response of the later two-point adjacent-sample average."""

    frequency = abs(_finite(frequency_hz, "frequency_hz"))
    sample_rate = _finite(source_sample_rate_hz, "source_sample_rate_hz")
    if sample_rate <= 0.0:
        raise ValueError("source_sample_rate_hz must be positive")
    half_cycle_coordinate = frequency / sample_rate
    # cos(pi*x) is zero at half-integers. Preserve exact model zeros rather
    # than the small residual returned by floating-point cos(pi/2).
    doubled = 2.0 * half_cycle_coordinate
    if _is_near_integer(doubled) and round(doubled) % 2:
        return 0.0
    return float(abs(math.cos(math.pi * half_cycle_coordinate)))


def linear_gain_to_db(gain_linear: float) -> float:
    gain = _finite(gain_linear, "gain_linear")
    if gain < 0.0:
        raise ValueError("gain_linear must be nonnegative")
    if gain == 0.0:
        return -math.inf
    return float(20.0 * math.log10(gain))


def component_transfer(component: PhysicalComponent) -> ComponentTransfer:
    """Calculate source, ADS, SD, and expected wireless metadata separately."""

    ads_gain = ads1299_sinc3_gain(component.physical_frequency_hz)
    ads_gain_db = linear_gain_to_db(ads_gain)
    ads_zero = ads_gain == 0.0
    sd_amplitudes = tuple(
        component.source_amplitude_uv * ads_gain * multiplier
        for multiplier in component.channel_multipliers
    )

    average_gain = adjacent_average_gain(component.physical_frequency_hz)
    average_gain_db = linear_gain_to_db(average_gain)
    average_zero = average_gain == 0.0
    wireless_amplitudes = tuple(value * average_gain for value in sd_amplitudes)

    return ComponentTransfer(
        component=component,
        ads_model_version=ADS1299_MODEL_VERSION,
        ads_gain_linear=ads_gain,
        ads_gain_db=ads_gain_db,
        ads_attenuation_db=-ads_gain_db,
        ads_zero_gain=ads_zero,
        sd_sample_rate_hz=AUTHORITATIVE_SAMPLE_RATE_HZ,
        sd_alias_hz=alias_coordinate_hz(
            component.physical_frequency_hz, AUTHORITATIVE_SAMPLE_RATE_HZ
        ),
        sd_amplitudes_uv=sd_amplitudes,
        adjacent_average_model_version=ADJACENT_AVERAGE_MODEL_VERSION,
        adjacent_average_gain_linear=average_gain,
        adjacent_average_gain_db=average_gain_db,
        adjacent_average_attenuation_db=-average_gain_db,
        adjacent_average_zero_gain=average_zero,
        wireless_sample_rate_hz=WIRELESS_SAMPLE_RATE_HZ,
        wireless_alias_hz=alias_coordinate_hz(
            component.physical_frequency_hz, WIRELESS_SAMPLE_RATE_HZ
        ),
        wireless_amplitudes_uv=wireless_amplitudes,
    )


def classify_collision(
    left_hz: float,
    right_hz: float,
    near_tolerance_hz: float,
    *,
    exact_tolerance_hz: float = _EXACT_COLLISION_ABS_TOL_HZ,
) -> CollisionKind:
    left = _finite(left_hz, "left_hz")
    right = _finite(right_hz, "right_hz")
    near_tolerance = _finite(near_tolerance_hz, "near_tolerance_hz")
    exact_tolerance = _finite(exact_tolerance_hz, "exact_tolerance_hz")
    if near_tolerance < 0.0 or exact_tolerance < 0.0:
        raise ValueError("collision tolerances must be nonnegative")
    delta = abs(left - right)
    if delta <= exact_tolerance:
        return CollisionKind.EXACT
    if delta <= near_tolerance:
        return CollisionKind.NEAR
    return CollisionKind.NONE


def build_harmonic_audit(
    profile: Any,
    max_harmonic_order: int = 4,
) -> tuple[HarmonicAuditEntry, ...]:
    """Calculate collision coordinates without adding audit-only harmonics.

    H1-H3 link to configured physical components. H4 and higher contain only
    calculated coordinates and transfer gains; they never become signal sources.
    """

    if not isinstance(max_harmonic_order, int) or isinstance(max_harmonic_order, bool):
        raise ValueError("max_harmonic_order must be an integer")
    if max_harmonic_order < 1 or max_harmonic_order > 10:
        raise ValueError("max_harmonic_order must be between H1 and H10")

    refresh_rate = _finite(profile.refresh_rate_hz, "profile.refresh_rate_hz")
    generated_by_order = {
        component.harmonic_order: component for component in profile.resolved_components()
    }
    rows: list[HarmonicAuditEntry] = []
    for order in range(1, max_harmonic_order + 1):
        physical_frequency = refresh_rate * order
        component = generated_by_order.get(order)
        rows.append(
            HarmonicAuditEntry(
                condition_refresh_rate_hz=refresh_rate,
                harmonic_order=order,
                physical_frequency_hz=physical_frequency,
                sd_alias_hz=alias_coordinate_hz(
                    physical_frequency, AUTHORITATIVE_SAMPLE_RATE_HZ
                ),
                wireless_alias_hz=alias_coordinate_hz(
                    physical_frequency, WIRELESS_SAMPLE_RATE_HZ
                ),
                ads_gain_linear=ads1299_sinc3_gain(physical_frequency),
                adjacent_average_gain_linear=adjacent_average_gain(physical_frequency),
                generated=component is not None,
                generated_component_id=component.component_id if component else None,
                source_amplitude_uv=component.source_amplitude_uv if component else None,
                provenance=(
                    component.provenance
                    if component
                    else "collision audit only; no generated signal energy"
                ),
            )
        )
    return tuple(rows)


__all__ = [
    "ADS1299_CLOCK_HZ",
    "ADS1299_MODULATOR_HZ",
    "ADS1299_DECIMATION_RATIO",
    "AUTHORITATIVE_SAMPLE_RATE_HZ",
    "WIRELESS_SAMPLE_RATE_HZ",
    "ADS1299_MODEL_VERSION",
    "ADJACENT_AVERAGE_MODEL_VERSION",
    "PhysicalComponent",
    "ComponentTransfer",
    "CollisionKind",
    "HarmonicAuditEntry",
    "alias_coordinate_hz",
    "ads1299_sinc3_gain",
    "adjacent_average_gain",
    "linear_gain_to_db",
    "component_transfer",
    "classify_collision",
    "build_harmonic_audit",
]
