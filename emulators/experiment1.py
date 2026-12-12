"""Immutable Experiment 1 source profiles and scientific invariants."""

from __future__ import annotations

from dataclasses import dataclass, field
import math
from typing import Any

from eeg.contracts.scientific_design import REFRESH_RATES_HZ
from emulators.deterministic import deterministic_phase_rad
from emulators.signal_path import (
    ADJACENT_AVERAGE_MODEL_VERSION,
    ADS1299_MODEL_VERSION,
    PhysicalComponent,
)


EXPERIMENT1_REFRESH_RATES_HZ = REFRESH_RATES_HZ
EXPERIMENT1_VISUAL_HEX = "#FFFFFF"
EXPERIMENT1_BRIGHTNESS_PERCENT = 100
EXPERIMENT1_HARDWARE_INTERFACE_STATUS = "provisional"


def _finite(value: float, label: str) -> float:
    number = float(value)
    if not math.isfinite(number):
        raise ValueError(f"{label} must be finite")
    return number


@dataclass(frozen=True)
class RefreshComponentConfig:
    harmonic_order: int
    source_amplitude_uv: float
    phase_rad: float | None
    provenance: str
    channel_multipliers: tuple[float, ...] = (1.0,) * 16

    def __post_init__(self) -> None:
        if self.harmonic_order not in (1, 2, 3):
            raise ValueError("Generated refresh components must be H1, H2, or H3")
        amplitude = _finite(self.source_amplitude_uv, "source_amplitude_uv")
        if amplitude < 0.0:
            raise ValueError("source_amplitude_uv must be nonnegative")
        if self.phase_rad is not None:
            phase = _finite(self.phase_rad, "phase_rad")
            object.__setattr__(self, "phase_rad", phase)
        if not str(self.provenance).strip():
            raise ValueError("provenance must not be empty")
        multipliers = tuple(float(value) for value in self.channel_multipliers)
        if len(multipliers) != 16:
            raise ValueError("channel_multipliers must contain CH1 through CH16")
        if not all(math.isfinite(value) for value in multipliers):
            raise ValueError("channel_multipliers must be finite")
        object.__setattr__(self, "source_amplitude_uv", amplitude)
        object.__setattr__(self, "channel_multipliers", multipliers)


@dataclass(frozen=True)
class AcquisitionNoiseConfig:
    standard_deviation_uv: float
    stream_id: str
    stage: str = "acquisition_output"

    def __post_init__(self) -> None:
        standard_deviation = _finite(
            self.standard_deviation_uv, "standard_deviation_uv"
        )
        if standard_deviation < 0.0:
            raise ValueError("standard_deviation_uv must be nonnegative")
        if not str(self.stream_id).strip():
            raise ValueError("stream_id must not be empty")
        if self.stage != "acquisition_output":
            raise ValueError("Noise in Phase 1 must be acquisition-output referred")
        object.__setattr__(self, "standard_deviation_uv", standard_deviation)

    def to_metadata(self) -> dict[str, Any]:
        return {
            "standard_deviation_uv": self.standard_deviation_uv,
            "stream_id": self.stream_id,
            "stage": self.stage,
        }


@dataclass(frozen=True)
class Experiment1Profile:
    profile_id: str
    seed: str | int
    refresh_rate_hz: int
    refresh_components: tuple[RefreshComponentConfig, ...]
    pure_emi: bool
    acquisition_noise: AcquisitionNoiseConfig | None = None
    # a per-Run gain offset (dB) applied to the whole frame; 0.0 changes nothing.
    run_intercept_db: float = 0.0
    visual_hex: str = EXPERIMENT1_VISUAL_HEX
    brightness_percent: int = EXPERIMENT1_BRIGHTNESS_PERCENT
    display_active: bool = True
    manipulated_factors: tuple[str, ...] = field(
        default=("refresh_rate_hz",), init=False
    )
    confirmatory_questions: tuple[str, ...] = field(default=("RQ1", "RQ2"), init=False)
    hardware_interface_status: str = field(
        default=EXPERIMENT1_HARDWARE_INTERFACE_STATUS, init=False
    )
    formal_acquisition_allowed: bool = field(default=False, init=False)

    def __post_init__(self) -> None:
        if not str(self.profile_id).strip():
            raise ValueError("profile_id must not be empty")
        if self.refresh_rate_hz not in EXPERIMENT1_REFRESH_RATES_HZ:
            raise ValueError("refresh_rate_hz must be 72, 80, 90, or 120")
        components = tuple(self.refresh_components)
        orders = sorted(component.harmonic_order for component in components)
        if orders != [1, 2, 3]:
            raise ValueError("Experiment 1 profiles require exactly H1, H2, and H3")
        if self.visual_hex != EXPERIMENT1_VISUAL_HEX:
            raise ValueError("Experiment 1 visual state must be #FFFFFF")
        if self.brightness_percent != EXPERIMENT1_BRIGHTNESS_PERCENT:
            raise ValueError("Experiment 1 brightness must remain fixed at 100%")
        if self.display_active is not True:
            raise ValueError("Experiment 1 requires an active display")
        if self.pure_emi and self.acquisition_noise is not None:
            raise ValueError("Pure-EMI profiles cannot contain acquisition noise")
        if not isinstance(self.pure_emi, bool):
            raise ValueError("pure_emi must be boolean")
        object.__setattr__(self, "refresh_components", components)

    def resolved_components(self) -> tuple[PhysicalComponent, ...]:
        resolved: list[PhysicalComponent] = []
        for config in sorted(
            self.refresh_components,
            key=lambda item: item.harmonic_order,
        ):
            component_id = f"refresh_{self.refresh_rate_hz}_h{config.harmonic_order}"
            phase = (
                config.phase_rad
                if config.phase_rad is not None
                else deterministic_phase_rad(self.seed, component_id)
            )
            resolved.append(
                PhysicalComponent(
                    component_id=component_id,
                    family="refresh",
                    condition_refresh_rate_hz=float(self.refresh_rate_hz),
                    harmonic_order=config.harmonic_order,
                    physical_frequency_hz=float(
                        self.refresh_rate_hz * config.harmonic_order
                    ),
                    source_amplitude_uv=config.source_amplitude_uv,
                    phase_rad=phase,
                    channel_multipliers=config.channel_multipliers,
                    provenance=config.provenance,
                )
            )
        return tuple(resolved)

    def to_metadata(self) -> dict[str, Any]:
        return {
            "profile_id": self.profile_id,
            "seed": self.seed,
            "refresh_rate_hz": self.refresh_rate_hz,
            "visual_hex": self.visual_hex,
            "brightness_percent": self.brightness_percent,
            "display_active": self.display_active,
            "pure_emi": self.pure_emi,
            "manipulated_factors": list(self.manipulated_factors),
            "confirmatory_questions": list(self.confirmatory_questions),
            "hardware_interface_status": self.hardware_interface_status,
            "formal_acquisition_allowed": self.formal_acquisition_allowed,
            "ads_model_version": ADS1299_MODEL_VERSION,
            "adjacent_average_model_version": ADJACENT_AVERAGE_MODEL_VERSION,
            "refresh_components": [
                component.to_metadata() for component in self.resolved_components()
            ],
            "acquisition_noise": (
                self.acquisition_noise.to_metadata() if self.acquisition_noise else None
            ),
            **(
                {"run_intercept_db": float(self.run_intercept_db)}
                if self.run_intercept_db
                else {}
            ),
        }


__all__ = [
    "EXPERIMENT1_REFRESH_RATES_HZ",
    "EXPERIMENT1_VISUAL_HEX",
    "EXPERIMENT1_BRIGHTNESS_PERCENT",
    "EXPERIMENT1_HARDWARE_INTERFACE_STATUS",
    "RefreshComponentConfig",
    "AcquisitionNoiseConfig",
    "Experiment1Profile",
]
