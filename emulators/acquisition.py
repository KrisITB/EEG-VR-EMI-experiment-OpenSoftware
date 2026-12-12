"""Authoritative indexed 250-SPS post-ADS acquisition frame generation.

This Phase 1 generator applies only physical source amplitude and the ideal
ADS1299 sinc-cubed magnitude gain.  It deliberately does not perform the later
Cyton+Daisy adjacent-sample average or expose an independent 125-SPS source.
Exact deterministic equality is supported across chunk boundaries and request
orders within the repository's supported runtime; no cross-platform bitwise
claim is made for NumPy's floating-point trigonometric implementation.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Callable, Protocol

import numpy as np

from emulators.deterministic import indexed_normal
from emulators.experiment1 import Experiment1Profile
from emulators.marker_transport import (
    MARKER_TRANSPORT_MODEL_VERSION,
    MarkerFrameMetadata,
)
from emulators.signal_path import (
    ADJACENT_AVERAGE_MODEL_VERSION,
    ADS1299_MODEL_VERSION,
    AUTHORITATIVE_SAMPLE_RATE_HZ,
    PhysicalComponent,
    ads1299_sinc3_gain,
)


ACQUISITION_MODEL_VERSION = "experiment1_authoritative_250sps_v1"
AUTHORITATIVE_CHANNEL_ORDER = tuple(f"CH{channel:02d}" for channel in range(1, 17))


class IndexedPhysicalSource(Protocol):
    """Optional physical-frequency source rendered before the ADS stage."""

    component_id: str
    physical_frequency_hz: float
    # (#2, Opus) declared explicitly on
    # the protocol, with a stated default below, rather than left implicit
    # and duck-typed via `getattr(source, "ads_gain_applied", False)` at the
    # one call site that reads it -- this is a load-bearing switch (it
    # decides whether the caller applies its own outer ADS1299 gain, or
    # trusts the source to have already applied its own), not an optional
    # nicety, and a source that forgets to set it should be a type-checker
    # error, not a silently-accepted `False`.
    ads_gain_applied: bool = False

    def render_pre_ads_uv(self, absolute_indices: np.ndarray) -> np.ndarray: ...


@dataclass(frozen=True)
class AuthoritativeFrameBatch:
    model_version: str
    ads_model_version: str
    adjacent_average_model_version: str
    start_index: int
    sample_rate_hz: float
    channel_order: tuple[str, ...]
    component_order: tuple[str, ...]
    values_uv: np.ndarray
    actual_board_time_s: np.ndarray | None = None
    marker_transport_model_version: str = MARKER_TRANSPORT_MODEL_VERSION
    marker_frames: tuple[MarkerFrameMetadata, ...] = ()

    def __post_init__(self) -> None:
        values = np.array(self.values_uv, dtype=np.float64, order="C", copy=True)
        if values.ndim != 2 or values.shape[0] != 16:
            raise ValueError("values_uv must have shape (16, frame_count)")
        values.flags.writeable = False
        object.__setattr__(self, "values_uv", values)
        times = (
            np.asarray(self.actual_board_time_s, dtype=np.float64)
            if self.actual_board_time_s is not None
            else np.arange(self.start_index, self.start_index + values.shape[1], dtype=np.float64) / self.sample_rate_hz
        )
        if times.shape != (values.shape[1],) or not np.all(np.isfinite(times)):
            raise ValueError("actual_board_time_s must contain one finite time per frame")
        times = np.array(times, dtype=np.float64, copy=True)
        times.flags.writeable = False
        object.__setattr__(self, "actual_board_time_s", times)
        marker_frames = self.marker_frames
        if not marker_frames:
            marker_frames = tuple(
                MarkerFrameMetadata.empty(self.start_index + offset)
                for offset in range(values.shape[1])
            )
            object.__setattr__(self, "marker_frames", marker_frames)
        if len(marker_frames) != values.shape[1]:
            raise ValueError("marker_frames must contain one entry per authoritative frame")


class Authoritative250HzGenerator:
    """Generate immutable slices of one absolute 250-SPS acquisition timeline."""

    def __init__(
        self,
        profile: Experiment1Profile,
        *,
        additional_components: tuple[PhysicalComponent, ...] = (),
        indexed_physical_sources: tuple[IndexedPhysicalSource, ...] = (),
        sample_time_policy: Callable[[np.ndarray], np.ndarray] | None = None,
    ):
        if not isinstance(profile, Experiment1Profile):
            raise TypeError("profile must be an Experiment1Profile")
        self.profile = profile
        configured_components = (
            tuple(profile.resolved_components()) + tuple(additional_components)
        )
        component_ids = [component.component_id for component in configured_components]
        if len(set(component_ids)) != len(component_ids):
            raise ValueError("physical component IDs must be unique")
        self._components = tuple(
            sorted(
                configured_components,
                key=lambda component: (
                    component.family,
                    component.physical_frequency_hz,
                    component.harmonic_order,
                    component.component_id,
                ),
            )
        )
        self._indexed_physical_sources = tuple(indexed_physical_sources)
        self._sample_time_policy = sample_time_policy
        source_ids = [str(source.component_id) for source in self._indexed_physical_sources]
        if any(not value.strip() for value in source_ids):
            raise ValueError("indexed physical source IDs must not be empty")
        if len(set(source_ids)) != len(source_ids):
            raise ValueError("indexed physical source IDs must be unique")
        if set(source_ids) & {component.component_id for component in self._components}:
            raise ValueError("indexed physical source IDs must not duplicate profile components")

    @property
    def components(self) -> tuple[PhysicalComponent, ...]:
        return self._components

    @property
    def component_order(self) -> tuple[str, ...]:
        return tuple(component.component_id for component in self._components) + tuple(
            source.component_id for source in self._indexed_physical_sources
        )

    def generate_frames(
        self,
        *,
        start_index: int,
        frame_count: int,
    ) -> AuthoritativeFrameBatch:
        if not isinstance(start_index, int) or isinstance(start_index, bool):
            raise ValueError("start_index must be a nonnegative integer")
        if not isinstance(frame_count, int) or isinstance(frame_count, bool):
            raise ValueError("frame_count must be a nonnegative integer")
        if start_index < 0 or frame_count < 0:
            raise ValueError("start_index and frame_count must be nonnegative")

        absolute_indices_int = np.arange(
            start_index, start_index + frame_count, dtype=np.int64
        )
        absolute_indices = absolute_indices_int.astype(np.float64)
        actual_times_s = (
            np.asarray(self._sample_time_policy(absolute_indices_int), dtype=np.float64)
            if self._sample_time_policy is not None
            else absolute_indices / AUTHORITATIVE_SAMPLE_RATE_HZ
        )
        if actual_times_s.shape != absolute_indices.shape or not np.all(np.isfinite(actual_times_s)):
            raise ValueError("sample_time_policy must return one finite time per frame")
        values = np.zeros((16, frame_count), dtype=np.float64)

        for component in self._components:
            ads_gain = ads1299_sinc3_gain(component.physical_frequency_hz)
            phase = (
                (
                    2.0 * np.pi * component.physical_frequency_hz
                    * absolute_indices / AUTHORITATIVE_SAMPLE_RATE_HZ
                )
                if self._sample_time_policy is None
                else 2.0 * np.pi * component.physical_frequency_hz * actual_times_s
            ) + component.phase_rad
            waveform = (
                component.source_amplitude_uv * ads_gain * np.sin(phase)
            ).astype(np.float64, copy=False)
            multipliers = np.asarray(component.channel_multipliers, dtype=np.float64)
            values += multipliers[:, np.newaxis] * waveform[np.newaxis, :]

        for source in self._indexed_physical_sources:
            rendered = np.asarray(
                source.render_pre_ads_uv(absolute_indices_int), dtype=np.float64
            )
            if rendered.shape != (16, frame_count):
                raise ValueError(
                    "indexed physical sources must render shape (16, frame_count)"
                )
            if not np.all(np.isfinite(rendered)):
                raise ValueError("indexed physical source samples must be finite")
            # a source may apply its own per-harmonic
            # ADS1299 sinc3 gain internally (``ads_gain_applied = True``) --
            # needed by a source whose instantaneous physical frequency
            # varies over the batch (mains drift, a refresh-rate
            # transition), where a single outer gain evaluated at one
            # nominal ``physical_frequency_hz`` would be wrong for every
            # harmonic order and every instant in the sweep. Absent that
            # attribute (every source predating this change, e.g. the
            # impedance barcode source), behaviour is unchanged: the outer
            # gain below is applied exactly as before.
            if getattr(source, "ads_gain_applied", False):
                values += rendered
            else:
                values += ads1299_sinc3_gain(source.physical_frequency_hz) * rendered

        noise = self.profile.acquisition_noise
        if noise is not None and noise.standard_deviation_uv != 0.0:
            for channel_index in range(16):
                values[channel_index] += noise.standard_deviation_uv * indexed_normal(
                    self.profile.seed,
                    noise.stream_id,
                    absolute_indices_int,
                    channel_index=channel_index,
                )

        run_intercept_db = float(getattr(self.profile, "run_intercept_db", 0.0))
        if run_intercept_db:
            values *= 10.0 ** (run_intercept_db / 20.0)

        return AuthoritativeFrameBatch(
            model_version=ACQUISITION_MODEL_VERSION,
            ads_model_version=ADS1299_MODEL_VERSION,
            adjacent_average_model_version=ADJACENT_AVERAGE_MODEL_VERSION,
            start_index=start_index,
            sample_rate_hz=AUTHORITATIVE_SAMPLE_RATE_HZ,
            channel_order=AUTHORITATIVE_CHANNEL_ORDER,
            component_order=self.component_order,
            values_uv=values,
            actual_board_time_s=actual_times_s,
        )


__all__ = [
    "ACQUISITION_MODEL_VERSION",
    "AUTHORITATIVE_CHANNEL_ORDER",
    "IndexedPhysicalSource",
    "AuthoritativeFrameBatch",
    "Authoritative250HzGenerator",
]
