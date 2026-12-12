"""OpenBCI emulator with one authoritative source and derived wireless output."""

from __future__ import annotations

import json
import math
import os
import re
import time
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

import numpy as np

from emulators.acquisition import (
    Authoritative250HzGenerator,
    AuthoritativeFrameBatch,
)
from emulators.cyton_wireless import (
    CYTON_DAISY_WIRELESS_MODEL_VERSION,
    CytonDaisyWirelessDeriver,
    ProvisionalWirelessInterface,
    WirelessMatrixBatch,
    splice_lost_rows,
    wireless_loss_schedule,
)
from emulators.deterministic import deterministic_phase_rad
from emulators.emulator_config import load_emulator_config, refresh_settle_s
from emulators.emulator_sources import (
    MainsDriftCorrectionSource,
    RefreshTransitionCorrectionSource,
)
from emulators.experiment1 import (
    AcquisitionNoiseConfig,
    Experiment1Profile,
    RefreshComponentConfig,
)
from emulators.marker_transport import (
    MARKER_TRANSPORT_MODEL_VERSION,
    MarkerCommandResult,
    MarkerLatchTimeline,
    MarkerModeState,
    ProvisionalMarkerTransportInterface,
)
from emulators.provisional_sd import (
    PROVISIONAL_SD_COLUMNS,
    PROVISIONAL_SD_FORMAT_VERSION,
)
from emulators.signal_path import (
    AUTHORITATIVE_SAMPLE_RATE_HZ,
    PhysicalComponent,
    component_transfer,
)

from eeg.cyton_registers import REGISTER_QUERY_COMMAND
from eeg.cyton_settings import CYTON_DAISY_SELECTORS
from emulators.cyton_registers import CytonRegisterModel
from eeg.phantom_impedance_policy import phase_absolute_max_kohm

NUM_EMULATED_CHANNELS = 16

# CH16's selector character, per eeg.cyton_settings.CYTON_DAISY_SELECTORS --
# used below to site the CH16 config-failure fault injection on the actual
# channel_settings command for channel 16, not just any command.
_CH16_SELECTOR = CYTON_DAISY_SELECTORS[15]

# Rail value for ungrounded/dry channels: above the 187000 µV detection
# threshold (ADS1299 rail at 24x gain), so the pipeline flags them railed.
EMULATOR_RAIL_UV = 187500.0

# Observed transport failure signatures (Hardware Session 2).
# See docs/coordination/hardware_session_2/SIGNATURES.md and the raw
# captures under docs/coordination/hardware_session_2/captures/.
BOARD_NOT_READY_ERROR_DONGLE_IN_BOARD_OFF = (
    "BOARD_NOT_READY_ERROR:7 unable to prepare streaming session"
)
UNABLE_TO_OPEN_PORT_ERROR = "UNABLE_TO_OPEN_PORT_ERROR:2 unable to prepare streaming session"
BOARD_WRITE_ERROR_RELEASE = "BOARD_WRITE_ERROR:4 unable to stop streaming session"
# The raw firmware response text for the CH16 transient (S1.8) what
# config_board returns while inject_ch16_config_failure is armed, for
# eeg.cyton_impedance_transaction.classify_stopped_response to classify as
# RESPONSE_EXPLICIT_FAILURE -- eeg.board._establish_hardware_configuration
# wraps that classification into the full "Could not establish CH16 normal
# channel_settings: explicit_failure; bounded response...; attempts N"
# RuntimeError text itself; this constant models only the raw wire response,
# not that wrapped message.
CH16_CONFIG_FAILURE_RESPONSE = "Failure: too few chars$$$"
# real-board `j` statistics frame, bench capture
# (docs/coordination/hardware_session_13/SD_CLOSE_BENCH_2026-10-23.md).
EMULATOR_SD_CLOSE_STATISTICS_REPLY = (
    "Total Elapsed Time: 0 mS\r\nMax write time: 332 uS\r\n"
    "Min write time: 326 uS\r\nOverruns: 0\r\n$$$"
)


def _parse_railed_channels(value: object) -> set[int]:
    """Parse a comma/space-separated list of 1-based channel numbers."""
    channels: set[int] = set()
    for token in re.split(r"[,\s]+", str(value or "").strip()):
        if not token:
            continue
        try:
            number = int(token)
        except ValueError:
            continue
        if 1 <= number <= NUM_EMULATED_CHANNELS:
            channels.add(number)
    return channels
# step (4)
# every emulator model parameter below this line that used to be a bare
# code constant is now read from config/study_config.yaml's `emulator`
# block (validated and fingerprinted by eeg.study_config), via
# emulators.emulator_config.load_emulator_config -- these module
# constants are kept (same names, same call sites) purely so every
# existing importer (e.g. eeg/board.py's `from emulators.openbci import
# EMULATOR_SD_SAMPLE_RATE, EMULATOR_STREAM_SAMPLE_RATE`) is unaffected.
#
# (#2, Opus) the load used to run
# unconditionally at *import* time (a bare `_EMULATOR_CONFIG_DEFAULT =
# load_emulator_config` module-level statement), which meant merely
# importing `emulators.openbci` -- with no emulator ever constructed --
# pulled the eeg.study_config load/validate chain into the importer's own
# import (this is what made `eeg/testing/service.py`'s import eager too).
# The five names below are now resolved lazily via `_resolve_emulator_
# config_defaults` (cached after first call) and served through this
# module's own `__getattr__` (PEP 562) for `from emulators.openbci import
# NAME`-style external importers, and through the same function for every
# internal use site in this module (none of the five bare names below are
# referenced anywhere else in this file any more -- see
# `_resolve_emulator_config_defaults` call sites). A caller that never
# touches one of these five names no longer forces the eeg.study_config
# chain to run at all.
_LAZY_EMULATOR_CONFIG_ATTRS = (
    "EMULATOR_MODEL_VERSION",
    "EMULATOR_STREAM_SAMPLE_RATE",
    "EMULATOR_SD_SAMPLE_RATE",
    "EXPERIMENT1_REFRESH_SOURCE_AMPLITUDES_UV",
    "EMULATOR_MAINS_SOURCE_AMPLITUDES_UV",
)
_emulator_config_defaults_cache: dict | None = None


def _resolve_emulator_config_defaults() -> dict:
    """Lazily load and cache the config-derived module-level defaults."""

    global _emulator_config_defaults_cache
    if _emulator_config_defaults_cache is None:
        config = load_emulator_config()
        _emulator_config_defaults_cache = {
            "EMULATOR_MODEL_VERSION": config["model_version"],
            "EMULATOR_STREAM_SAMPLE_RATE": int(config["sample_rates_hz"]["wireless_hz"]),
            "EMULATOR_SD_SAMPLE_RATE": int(config["sample_rates_hz"]["authoritative_hz"]),
            "EXPERIMENT1_REFRESH_SOURCE_AMPLITUDES_UV": tuple(
                float(v) for v in config["refresh"]["harmonic_amplitudes_uv"]
            ),
            "EMULATOR_MAINS_SOURCE_AMPLITUDES_UV": tuple(
                float(v) for v in config["mains"]["harmonic_amplitudes_uv"]
            ),
        }
    return _emulator_config_defaults_cache


def __getattr__(name: str):
    """PEP 562 lazy module attributes for the five config-derived names."""

    if name in _LAZY_EMULATOR_CONFIG_ATTRS:
        return _resolve_emulator_config_defaults()[name]
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


DEFAULT_DISPLAY_BRIGHTNESS_PERCENT = 100
IMPEDANCE_MODEL_NAME = "synthetic_exponential_gel_evaporation_contact"
IMPEDANCE_SETTLE_WINDOW_S = 900.0
GEL_EVAPORATION_ONSET_S = 600.0
GEL_EVAPORATION_TAU_S = 5400.0
GEL_EVAPORATION_RISE_KOHM = 15.0
CONTACT_COUPLING_GAIN_PER_KOHM = 0.035
CONTACT_COUPLING_MIN_GAIN = 0.82
CONTACT_COUPLING_MAX_GAIN = 1.50
CONTACT_COUPLING_SCOPE = "openbci_emulator_only"
EMULATOR_ACQUISITION_NOISE_UV = 3.0
SD_DURATION_COMMANDS = {
    "5min": "A",
    "15min": "S",
    "30min": "F",
    "1hr": "G",
    "2hr": "H",
    "4hr": "J",
    "12hr": "K",
    "24hr": "L",
    "test": "a",
}
SD_COMMAND_DURATIONS = {command: duration for duration, command in SD_DURATION_COMMANDS.items()}


BALANCED_CONTACT_OFFSETS_KOHM = np.array(
    [
        -0.60,
        -0.40,
        -0.20,
        0.00,
        0.20,
        0.40,
        0.60,
        -0.25,
        -0.50,
        -0.25,
        0.00,
        0.25,
        0.25,
        0.50,
        -0.30,
        0.30,
    ],
    dtype=float,
)
VR_SPATIAL_MULTIPLIERS = np.array(
    [
        1.0, 1.0, 1.0, 0.7, 0.5, 0.5, 1.0, 0.4,
        0.4, 0.3, 0.3, 0.2, 0.2, 0.15, 0.1, 0.1
    ],
    dtype=float,
)
# Display (refresh H1-H3) channel patterns for the synthetic source. "default" is the
# one pattern every emulator and synthetic Run uses. "fp1_fp2_only" puts the display
# effect on CH01 (Fp1) and CH02 (Fp2) only, for the Tier 4 small check of the Fp1/Fp2
# region (pm242 ruling 4). It is reachable only through the testing-only board subclass
# eeg.testing.synthetic_runtime.Fp1Fp2SyntheticOpenBCIBoard, chosen explicitly on
# ``python -m eeg.testing single --vr-spatial-profile``; no constructor argument,
# environment variable or config key of SyntheticOpenBCIBoard selects it.
DEFAULT_VR_SPATIAL_PROFILE_ID = "default"
FP1_FP2_VR_SPATIAL_PROFILE_ID = "fp1_fp2_only"
_FP1_FP2_VR_SPATIAL_MULTIPLIERS = np.array([1.0, 1.0] + [0.0] * 14, dtype=float)
_FP1_FP2_VR_SPATIAL_MULTIPLIERS.setflags(write=False)
VR_SPATIAL_PROFILES = {
    DEFAULT_VR_SPATIAL_PROFILE_ID: VR_SPATIAL_MULTIPLIERS,
    FP1_FP2_VR_SPATIAL_PROFILE_ID: _FP1_FP2_VR_SPATIAL_MULTIPLIERS,
}


def vr_spatial_multipliers(profile_id: str) -> np.ndarray:
    """The display channel pattern for one named profile; an unknown name fails closed."""

    try:
        return VR_SPATIAL_PROFILES[str(profile_id)]
    except KeyError:
        raise ValueError(f"Unknown synthetic display spatial profile: {profile_id!r}") from None


MAINS_SPATIAL_MULTIPLIERS = np.array(
    [
        1.12, 1.05, 0.95, 1.08, 0.90, 0.98, 1.02, 1.15,
        1.10, 0.85, 0.95, 0.92, 0.98, 1.10, 1.05, 0.90,
    ],
    dtype=float,
)
@dataclass(frozen=True)
class DisplayPanelProfile:
    model: str
    technology: str
    vr_backend: str
    panel_floor: float
    pixel_drive_scale: float

    def to_dict(self) -> dict:
        return {
            "model": self.model,
            "technology": self.technology,
            "vr_backend": self.vr_backend,
            "panel_floor": round(self.panel_floor, 6),
            "pixel_drive_scale": round(self.pixel_drive_scale, 6),
        }


QUEST_2_PROFILE = DisplayPanelProfile(
    model="Meta Quest 2",
    technology="quest2_panel",
    vr_backend="quest_adb",
    panel_floor=0.34,
    pixel_drive_scale=0.76,
)



def display_profile_for_headset(model: Optional[str]) -> DisplayPanelProfile:
    return QUEST_2_PROFILE


SCREEN_RGB = {
    "BLACK": (0, 0, 0),
    "GRAY": (128, 128, 128),
    "GREY": (128, 128, 128),
    "RED": (255, 0, 0),
    "YELLOW": (255, 255, 0),
    "WHITE": (255, 255, 255),
    "NOISE": (128, 128, 128),
    "COMPLETE": (0, 0, 0),
}


def _clamp(value: float, minimum: float, maximum: float) -> float:
    return max(minimum, min(maximum, value))


def _srgb_channel_to_linear(value: int) -> float:
    normalized = _clamp(value / 255.0, 0.0, 1.0)
    if normalized <= 0.04045:
        return normalized / 12.92
    return ((normalized + 0.055) / 1.055) ** 2.4


def _relative_luminance(rgb: tuple[int, int, int]) -> float:
    r, g, b = (_srgb_channel_to_linear(channel) for channel in rgb)
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def _normalize_visual_state(value: str | None) -> str:
    normalized = str(value or "BLACK").strip().upper()
    if normalized.endswith("_OFF"):
        return "BLACK"
    if normalized.startswith("#") and len(normalized) == 7:
        return normalized
    return normalized or "BLACK"


def _rgb_for_visual_state(visual_state: str) -> tuple[int, int, int]:
    if visual_state.startswith("#") and len(visual_state) == 7:
        try:
            return (
                int(visual_state[1:3], 16),
                int(visual_state[3:5], 16),
                int(visual_state[5:7], 16),
            )
        except ValueError:
            return SCREEN_RGB["BLACK"]
    return SCREEN_RGB.get(visual_state, SCREEN_RGB["GRAY"])


@dataclass(frozen=True)
class ScreenState:
    visual_state: str
    refresh_rate_hz: int
    brightness_percent: int
    rgb: tuple[int, int, int]
    relative_luminance: float
    rgb_load: float
    brightness_norm: float
    pixel_load: float
    dynamic_activity: float
    panel_drive: float
    panel_technology: str
    panel_model: str
    vr_backend: str
    panel_floor_drive: float

    @classmethod
    def from_values(
        cls,
        visual_state: str,
        refresh_rate_hz: int,
        brightness_percent: int,
        panel_profile: Optional[DisplayPanelProfile] = None,
    ) -> "ScreenState":
        profile = panel_profile or QUEST_2_PROFILE
        normalized_state = _normalize_visual_state(visual_state)
        rgb = _rgb_for_visual_state(normalized_state)
        brightness_norm = _clamp(float(brightness_percent) / 100.0, 0.01, 1.0)
        relative_luminance = _relative_luminance(rgb)
        rgb_load = sum(channel / 255.0 for channel in rgb) / 3.0
        pixel_load = _clamp((0.65 * relative_luminance) + (0.35 * rgb_load), 0.0, 1.0)
        is_dynamic_noise = normalized_state == "NOISE"
        dynamic_activity = 1.0 if is_dynamic_noise else _clamp(0.08 + (0.32 * rgb_load), 0.02, 0.55)
        panel_floor_drive = brightness_norm * profile.panel_floor
        pixel_drive = brightness_norm * pixel_load * profile.pixel_drive_scale
        panel_drive = _clamp(panel_floor_drive + pixel_drive, 0.0, 1.35)
        return cls(
            visual_state=normalized_state,
            refresh_rate_hz=int(refresh_rate_hz),
            brightness_percent=int(brightness_percent),
            rgb=rgb,
            relative_luminance=relative_luminance,
            rgb_load=rgb_load,
            brightness_norm=brightness_norm,
            pixel_load=pixel_load,
            dynamic_activity=dynamic_activity,
            panel_drive=panel_drive,
            panel_technology=profile.technology,
            panel_model=profile.model,
            vr_backend=profile.vr_backend,
            panel_floor_drive=panel_floor_drive,
        )

    def to_dict(self) -> dict:
        return {
            "visual_state": self.visual_state,
            "refresh_rate_hz": self.refresh_rate_hz,
            "brightness_percent": self.brightness_percent,
            "rgb": list(self.rgb),
            "relative_luminance": round(self.relative_luminance, 6),
            "rgb_load": round(self.rgb_load, 6),
            "brightness_norm": round(self.brightness_norm, 6),
            "pixel_load": round(self.pixel_load, 6),
            "dynamic_activity": round(self.dynamic_activity, 6),
            "panel_drive": round(self.panel_drive, 6),
            "panel_technology": self.panel_technology,
            "panel_model": self.panel_model,
            "vr_backend": self.vr_backend,
            "panel_floor_drive": round(self.panel_floor_drive, 6),
        }


@dataclass(frozen=True)
class SyntheticImpedanceContact:
    initial_kohm: float
    settled_kohm: float
    tau_s: float
    evaporation_onset_s: float
    evaporation_tau_s: float
    evaporation_rise_kohm: float
    slow_phase: float
    fast_phase: float

    def state_at(self, age_s: float) -> dict:
        age = max(0.0, float(age_s))
        tau_s = max(0.001, float(self.tau_s))
        settling_fraction = _clamp(1.0 - math.exp(-age / tau_s), 0.0, 1.0)
        wetting_z = self.initial_kohm - ((self.initial_kohm - self.settled_kohm) * settling_fraction)
        evaporation_age = max(0.0, age - self.evaporation_onset_s)
        evaporation_fraction = 0.0
        if evaporation_age > 0.0:
            evaporation_tau_s = max(0.001, float(self.evaporation_tau_s))
            evaporation_fraction = _clamp(1.0 - math.exp(-evaporation_age / evaporation_tau_s), 0.0, 1.0)
        evaporation_kohm = self.evaporation_rise_kohm * evaporation_fraction
        slow_variance_kohm = (
            0.06 * math.sin((age / 240.0) + self.slow_phase)
            + 0.03 * math.sin((age / 900.0) + self.fast_phase)
        )
        z_kohm = _clamp(
            wetting_z + evaporation_kohm + slow_variance_kohm,
            self.settled_kohm * 0.82,
            self.initial_kohm + (self.evaporation_rise_kohm * 1.08),
        )
        return {
            "z_kohm": z_kohm,
            "settling_fraction": settling_fraction,
            "wetting_z_kohm": wetting_z,
            "evaporation_fraction": evaporation_fraction,
            "gel_dry_fraction": evaporation_fraction,
            "evaporation_kohm": evaporation_kohm,
            "slow_variance_kohm": slow_variance_kohm,
        }

    def value_at(self, age_s: float) -> tuple[float, float]:
        state = self.state_at(age_s)
        return round(state["z_kohm"], 2), round(state["settling_fraction"], 4)


def declared_board_clock_factor() -> float:
    """The emulated board's clock against the host clock (pm256 F, pm258).

    The declared display-rate record's factor: board seconds per computer second
    (card rows per host second / 250). The emulated page runs at D x factor on the
    computer clock (``vr.declared_rate_check.emulator_frame_rate_hz``), so the emulated
    board runs at the same factor and quality limit 16 (the Run's own card rows per host
    second, ``host_placement.board_rate_hz_vs_host``) reads the declared rate D. Without a
    valid record, 1.0 (the page then keeps its nominal label too). The QC never sees this:
    it is the emulated world, not a check.
    """

    try:
        from eeg.analysis.declared_rates import load_declared_rates

        factor = float(load_declared_rates().factor)
    except Exception:  # noqa: BLE001 -- no valid record: the nominal world
        return 1.0
    return factor if math.isfinite(factor) and factor > 0 else 1.0


class SyntheticSDCardRecorder:
    """Writes an OpenBCI-like local TXT file at the emulator SD sample rate."""

    def __init__(self, root_dir: Path, sample_rate_hz: int | None = None) -> None:
        # F11: `None` (not a bare `EMULATOR_SD_SAMPLE_RATE` default) so this
        # class definition itself does not force the lazy config load at
        # import time -- a default argument value is evaluated once, at
        # `def` time, which is import time for a module-level class.
        self.root_dir = root_dir
        self.sample_rate_hz = (
            sample_rate_hz
            if sample_rate_hz is not None
            else _resolve_emulator_config_defaults()["EMULATOR_SD_SAMPLE_RATE"]
        )
        # "both" (virtual clock) multiplies the wall-clock generation
        # cadence only. self.sample_rate_hz itself never changes, so
        # frame_index / sample_rate_hz (the truth-sidecar's own
        # frame_time_rule, below) still names the correct *virtual* second
        # under acceleration -- see eeg/contracts/virtual_clock.py.
        self.virtual_clock_scale = 1.0
        #: the emulated board clock against the host (``declared_board_clock_factor``); the
        #: owning board sets it. Rows per host second = sample_rate_hz x scale x this.
        self.board_clock_factor = 1.0
        self.running = False
        self.duration_key: Optional[str] = None
        self.file_path: Optional[Path] = None
        self.run_id: Optional[str] = None
        self.hypothesis_name: Optional[str] = None
        self._file = None
        self._sample_index = 0
        self._last_flush_s: Optional[float] = None
        self._started_perf_s: Optional[float] = None
        self._truth_markers: list[dict] = []
        self._segments: list[dict] = []
        self._lock = threading.RLock()

    def start(
        self,
        duration_key: str,
        board: "SyntheticOpenBCIBoard",
        *,
        run_id: Optional[str] = None,
        hypothesis_name: Optional[str] = None,
    ) -> dict:
        with self._lock:
            if self.running:
                return {
                    "status": "already_recording",
                    "path": str(self.file_path) if self.file_path else None,
                    "duration": self.duration_key,
                    "sample_rate_hz": self.sample_rate_hz,
                }
    
            self.root_dir.mkdir(parents=True, exist_ok=True)
            self.file_path = self._next_file_path()
            self._file = self.file_path.open("w", newline="", encoding="utf-8")
            self.duration_key = duration_key
            self.run_id = run_id
            self.hypothesis_name = hypothesis_name
            self.running = True
            self._sample_index = 0
            self._truth_markers = []

            self._file.write("%Synthetic OpenBCI SD Card = true\n")
            self._file.write(f"%SD Format = {PROVISIONAL_SD_FORMAT_VERSION}\n")
            self._file.write("%Hardware Interface Status = provisional\n")
            self._file.write(
                f"%Marker Transport = {MARKER_TRANSPORT_MODEL_VERSION}\n"
            )
            self._file.write(",".join(PROVISIONAL_SD_COLUMNS) + "\n")
            
            now_s = time.perf_counter()
            self._last_flush_s = now_s
            self._started_perf_s = now_s
            
            return {
                "status": "started",
                "path": str(self.file_path),
                "duration": self.duration_key,
                "sample_rate_hz": self.sample_rate_hz,
                "run_id": self.run_id,
                "hypothesis_name": self.hypothesis_name,
                "sd_format_version": PROVISIONAL_SD_FORMAT_VERSION,
            }

    def stop(self, board: "SyntheticOpenBCIBoard") -> dict:
        with self._lock:
            if not self.running:
                return {
                    "status": "not_recording"
                }
    
            if self._last_flush_s is not None:
                now_s = time.perf_counter()
                elapsed = max(0.0, now_s - self._last_flush_s)
                num_samples = int(elapsed * self.sample_rate_hz * self.virtual_clock_scale * self.board_clock_factor)
                if num_samples > 0:
                    batch = board.generate_authoritative_batch(
                        start_index=self._sample_index,
                        frame_count=num_samples,
                    )
                    self._write_sample_rows(batch)
            path = self.file_path
            samples_written = self._sample_index
            segment = {
                "path": str(path) if path else None,
                "duration": self.duration_key,
                "sample_rate_hz": self.sample_rate_hz,
                "samples_written": samples_written,
                "run_id": self.run_id,
                "hypothesis_name": self.hypothesis_name,
                "sd_format_version": PROVISIONAL_SD_FORMAT_VERSION,
            }
            if self._file is not None and not self._file.closed:
                self._file.close()
            self.running = False
            self._file = None
            self._last_flush_s = None
            self._started_perf_s = None
            self._segments.append(segment)
            truth_sidecar = self._write_truth_sidecar(path, board)
            return {
                "status": "stopped",
                "path": str(path) if path else None,
                "duration": self.duration_key,
                "sample_rate_hz": self.sample_rate_hz,
                "samples_written": samples_written,
                "run_id": self.run_id,
                "hypothesis_name": self.hypothesis_name,
                "sd_format_version": PROVISIONAL_SD_FORMAT_VERSION,
                "truth_sidecar": str(truth_sidecar) if truth_sidecar else None,
            }

    def flush_until(self, now_s: float, board: "SyntheticOpenBCIBoard") -> None:
        with self._lock:
            if not self.running or self._file is None or self._last_flush_s is None:
                return

            effective_rate = self.sample_rate_hz * self.virtual_clock_scale * self.board_clock_factor
            elapsed = max(0.0, now_s - self._last_flush_s)
            num_samples = int(elapsed * effective_rate)
            if num_samples <= 0:
                return

            max_chunk = effective_rate * 5
            if num_samples > max_chunk:
                num_samples = int(max_chunk)
                self._last_flush_s = now_s - (num_samples / effective_rate)

            batch = board.generate_authoritative_batch(
                start_index=self._sample_index,
                frame_count=num_samples,
            )
            self._write_sample_rows(batch)

            self._file.flush()
            self._last_flush_s += num_samples / effective_rate

    def projected_sample_index(self, now_s: Optional[float] = None) -> int:
        """Return the next SD frame index after all elapsed recording time.

        The disk writer intentionally catches up in bounded chunks during live
        polling. Semantic markers must nevertheless be scheduled after every
        row that the recorder will later materialize, including time spent in
        an impedance sweep while the wireless stream is paused.
        """

        with self._lock:
            projected = int(self._sample_index)
            if self.running and self._last_flush_s is not None:
                current = time.perf_counter() if now_s is None else float(now_s)
                effective_rate = self.sample_rate_hz * self.virtual_clock_scale * self.board_clock_factor
                projected += max(
                    0,
                    int(max(0.0, current - self._last_flush_s) * effective_rate),
                )
            return projected

    def _write_sample_rows(self, batch: AuthoritativeFrameBatch) -> None:
        if self._file is None:
            return
        if batch.start_index != self._sample_index:
            raise ValueError("SD rows must remain on the authoritative frame index")
        for col, marker in enumerate(batch.marker_frames):
            values = ",".join(
                format(batch.values_uv[ch, col], ".17g")
                for ch in range(NUM_EMULATED_CHANNELS)
            )
            aux = ",".join(str(value) for value in marker.raw_aux_bytes)
            package_counter = self._sample_index % 256
            self._file.write(
                f"{self._sample_index},{package_counter},{values},{aux}\n"
            )
            if marker.marker_byte != 0:
                self._truth_markers.append(
                    {
                        "marker_byte": marker.marker_byte,
                        "command_ordinal": marker.command_ordinal,
                        "frame_index": marker.consumed_frame_index,
                    }
                )
            self._sample_index += 1

    def _write_truth_sidecar(
        self, path: Optional[Path], board: "SyntheticOpenBCIBoard"
    ) -> Optional[Path]:
        if path is None:
            return None
        truth_path = path.with_suffix(".truth.json")
        payload = {
            "truth_schema": "phase3a_emulator_marker_truth_v1",
            "hardware_interface_status": "provisional",
            "authoritative_model_version": board._authoritative_generator.generate_frames(
                start_index=0, frame_count=0
            ).model_version,
            "marker_transport_model_version": board._marker_descriptor.model_version,
            "clock": {
                "sample_rate_hz": float(self.sample_rate_hz),
                "start_frame_index": 0,
                "frame_time_rule": "frame_index / sample_rate_hz",
                # "both" (virtual clock) a
                # sidecar separated from its run directory (and so from
                # run_manifest.json / protocol_runtime.json, where the
                # scale is otherwise recorded) can still self-declare which
                # timebase acceleration it was captured.
                # sample_rate_hz above never changes under acceleration --
                # only wall-clock generation cadence does -- so this is the
                # multiplier that produced it, not a second sample rate.
                "clock_scale": float(self.virtual_clock_scale),
            },
            "expected_marker_mapping": list(self._truth_markers),
        }
        truth_path.write_text(
            json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )
        return truth_path

    def apply_virtual_clock(self, scale: float) -> None:
        """Set the wall-clock generation-cadence multiplier ("both").

        Never changes ``sample_rate_hz`` itself -- see __init__.
        """
        scale = float(scale)
        if not (scale > 0.0):
            raise ValueError("virtual clock scale must be positive")
        self.virtual_clock_scale = scale

    def status(self) -> dict:
        return {
            "running": self.running,
            "duration": self.duration_key,
            "path": str(self.file_path) if self.file_path else None,
            "sample_rate_hz": self.sample_rate_hz,
            "samples_written": self._sample_index,
            "drive": str(self.root_dir),
            "run_id": self.run_id,
            "hypothesis_name": self.hypothesis_name,
            "sd_format_version": PROVISIONAL_SD_FORMAT_VERSION,
        }

    def list_files(self) -> list[dict]:
        if not self.root_dir.exists():
            return []
        files = []
        for path in self.root_dir.iterdir():
            if path.is_file() and path.name.startswith("OBCI_") and path.suffix.upper() in {".TXT", ".BIN"}:
                stat = path.stat()
                files.append(
                    {
                        "name": path.name,
                        "size_bytes": stat.st_size,
                        "modified": stat.st_mtime,
                        "path": str(path),
                        "segment": next((segment for segment in reversed(self._segments) if segment.get("path") == str(path)), None),
                    }
                )
        return sorted(files, key=lambda item: item["modified"], reverse=True)

    def _next_file_path(self) -> Path:
        existing = sorted(self.root_dir.glob("OBCI_*.TXT"))
        highest = 0
        for path in existing:
            match = re.match(r"OBCI_(\d+)\.TXT$", path.name, flags=re.IGNORECASE)
            if match:
                highest = max(highest, int(match.group(1)))
        return self.root_dir / f"OBCI_{highest + 1:02d}.TXT"


class _BoardAuthoritativeSource:
    """Adapter that makes the board's final 250-SPS frames the packet source."""

    def __init__(self, board: "SyntheticOpenBCIBoard") -> None:
        self.board = board

    def generate_frames(
        self, *, start_index: int, frame_count: int
    ) -> AuthoritativeFrameBatch:
        return self.board._authoritative_batch(
            start_index=start_index,
            frame_count=frame_count,
        )


class SyntheticOpenBCIBoard:
    """Small BrainFlow-compatible stand-in for lab stress tests."""

    # The display channel pattern is a class constant, never an instance or
    # constructor setting: only the testing-only subclass
    # eeg.testing.synthetic_runtime.Fp1Fp2SyntheticOpenBCIBoard overrides it.
    vr_spatial_profile_id = DEFAULT_VR_SPATIAL_PROFILE_ID

    def __init__(
        self,
        *,
        sd_root: Path,
        seed: int = 20260623,
        mains_freq_hz: int = 50,
        headset_model: Optional[str] = None,
        emulator_config: dict | None = None,
    ) -> None:
        # `emulator_config` lets a caller (a test, or a
        # future fidelity-tuning UI) override this session's emulator model
        # parameters (mains drift, refresh transition settle window...)
        # without editing config/study_config.yaml. Defaults to the
        # checked-in `emulator` block via load_emulator_config -- see its
        # use near `_last_displayed_refresh_rate_hz` below.
        self._emulator_config = (
            emulator_config if emulator_config is not None else load_emulator_config()
        )
        _emulator_defaults = _resolve_emulator_config_defaults()
        self.stream_sample_rate_hz = _emulator_defaults["EMULATOR_STREAM_SAMPLE_RATE"]
        self.sd_sample_rate_hz = _emulator_defaults["EMULATOR_SD_SAMPLE_RATE"]
        # "both" (virtual clock) scales wall-clock sample-generation
        # cadence only -- stream_sample_rate_hz/sd_sample_rate_hz (the
        # declared nominal rates) never change. See apply_virtual_clock.
        self._virtual_clock_scale = 1.0
        #: pm258: the emulated board clock runs at the declared record's factor against the
        #: host (perf_counter), as the emulated page runs at D x factor; see
        #: ``declared_board_clock_factor``. Index-based generation is unchanged.
        self.board_clock_factor = 1.0
        self.mains_freq_hz = 60 if int(mains_freq_hz) == 60 else 50
        self.mains_interference_enabled = True
        self._mains_components: tuple[PhysicalComponent, ...] = ()
        self.sd_recorder = SyntheticSDCardRecorder(
            sd_root, sample_rate_hz=self.sd_sample_rate_hz
        )
        self.set_board_clock_factor(declared_board_clock_factor())
        self.seed = int(seed)
        # per-Run gain offset (dB); set by the synthetic testing runtime only.
        self.run_intercept_db = 0.0
        self.visual_state = "BLACK"
        self.refresh_rate_hz = 90
        self.brightness_percent = DEFAULT_DISPLAY_BRIGHTNESS_PERCENT
        self.panel_profile = display_profile_for_headset(headset_model)
        self.vr_emulator_active = False
        self.vr_display_active = False
        # Ungrounded/railed channels for dry-run testing (1-based channel numbers).
        # These saturate to the ADS1299 rail so the detect -> impedance-override ->
        # synthetic-repair path can be exercised without gelling every electrode.
        self._railed_channels: set[int] = _parse_railed_channels(os.getenv("EEG_EMULATOR_RAILED_CHANNELS"))
        self._impedance_active = False
        self._impedance_channel: Optional[int] = None
        self._sd_resume_after_impedance: Optional[str] = None
        self._contact_started_s = time.perf_counter()
        self._prepared = False
        self._streaming = False
        self._stream_started_s: Optional[float] = None
        self._stream_sample_index = 0
        self._sd_live_sample_index = 0
        self._last_stream_pull_s: Optional[float] = None
        self._last_sd_live_pull_s: Optional[float] = None
        seed_phase = (seed % 997) * 0.01
        self._impedance_contacts = tuple(
            SyntheticImpedanceContact(
                initial_kohm=5.6
                + float(BALANCED_CONTACT_OFFSETS_KOHM[ch]) * 0.35
                + 0.04 * math.sin(seed_phase + ch * 0.91),
                settled_kohm=4.25
                + float(BALANCED_CONTACT_OFFSETS_KOHM[ch]) * 0.25
                + 0.03 * math.cos(seed_phase + ch * 0.67),
                tau_s=85.0,
                evaporation_onset_s=GEL_EVAPORATION_ONSET_S,
                evaporation_tau_s=GEL_EVAPORATION_TAU_S,
                evaporation_rise_kohm=GEL_EVAPORATION_RISE_KOHM
                + float(BALANCED_CONTACT_OFFSETS_KOHM[ch]) * 0.80,
                slow_phase=seed_phase + ch * 0.73,
                fast_phase=seed_phase + ch * 1.31,
            )
            for ch in range(NUM_EMULATED_CHANNELS)
        )
        self._wireless_descriptor = ProvisionalWirelessInterface()
        self._marker_descriptor = ProvisionalMarkerTransportInterface()
        self._marker_timeline = MarkerLatchTimeline(self._marker_descriptor)
        self._dropped_wireless_production_indices: set[int] = set()
        self._last_wireless_gaps = ()
        self._pending_wireless_row_metadata = []
        self._pending_wireless_marker_observations = []
        # fault-injection: reproduces the real transport
        # failure signatures. These are now OBSERVED, on real Cyton+Daisy
        # hardware, dated and measured -- not code-derived guesses -- per
        # docs/coordination/hardware_session_2/SIGNATURES.md and its raw
        # evidence in docs/coordination/hardware_session_2/captures/
        # (01_baseline_streaming, 10_dongle_pull/*, 20_power_off/*,
        # 30_vr_cable_pull/*, 00_baseline_board_off/*). The signatures
        # modelled here:
        #   - mid-stream silence (SIGNATURES.md S1.2/S1.3, confirmed live)
        #     the native reader thread never self-stops -- it retries
        #     forever at ~1.024 s/read -- and the ring buffer simply goes
        #     quiet with zero Python exceptions. Modelled by
        #     get_board_data returning zero rows, indefinitely, once
        #     armed.
        #   - device-node presence as the discriminator between a dongle
        #     pull and a board power-off (S1.4) on a real pull the node
        #     vanishes; on a real power-off it stays present while the
        #     native log fills with "unable to read 1 byte". Modelled by
        #     an independent `device_node_present` flag alongside stream
        #     silence, not inferred from it.
        #   - open-time failure with dongle in, board off (S1.5) observed
        #     code is `BOARD_NOT_READY_ERROR:7 unable to prepare streaming
        #     session`, not `UNABLE_TO_OPEN_PORT_ERROR` -- the port opens
        #     fine, the failure is at the config handshake. Modelled by
        #     prepare_session raising when armed (default message is the
        #     observed code; any BrainFlow-style message can still be
        #     injected for other pre-check/reconnect-path tests).
        #   - port renaming across a replug (S1.7) observed directly
        #     ttyUSB0 -> ttyUSB1 -> ttyUSB0. Modelled by a mutable
        #     `device_node_path` a test can change with
        #     `simulate_port_rename`.
        #   - transient CH16 channel-config failure on first connection
        #     after a hot replug (S1.8), where a plain retry succeeded.
        #     Modelled by `inject_ch16_config_failure` failing the CH16
        #     channel_settings `config_board` call a bounded number of
        #     times before succeeding -- not `start_stream`, which runs
        #     only after configuration has already succeeded and cannot see
        #     this fault.
        #   - release-time `BOARD_WRITE_ERROR:4` after transport loss
        #     (S1.9) the code-derived doc treated `BOARD_WRITE_ERROR` as
        #     open-time only; it also fires at release. Modelled by
        #     `inject_release_failure` raising from stop_stream.
        # EOF as a distinct signature remains RESOLVED (negative) per
        # SIGNATURES.md S2: no EOF signal exists on this transport, only
        # silence, so no EOF fault mode is added.
        self._fault_stream_silence_active: bool = False
        self._fault_open_error_message: Optional[str] = None
        self._fault_release_error_message: Optional[str] = None
        self._fault_ch16_config_failures_remaining: int = 0
        # `j` processed but its reply lost (see inject_sd_close_reply_lost).
        self._fault_sd_close_reply_lost_remaining: int = 0
        # the firmware prints "Wiring is correct..." only on the first SD
        # open after power-on (bench: no wiring line on the second
        # `A` without a power cycle; a `v` soft reset does not count).
        self._sd_opened_since_power_on: bool = False
        # ADS1299 register state updated by `x`/`z` and dumped by `?`
        # (session 5 lead-off readback item).
        self.registers = CytonRegisterModel()
        # Device-node presence/path: independent of stream silence so a
        # test can model "dongle pull" (node vanishes) vs "power off"
        # (node stays present) as the two faults SIGNATURES.md S1.4 shows
        # are otherwise indistinguishable from the stream alone.
        self._device_node_present: bool = True
        self._device_node_path: str = "/dev/ttyUSB0"
        # refresh-rate-change transition tracking baseline.
        # self._emulator_config was already resolved above, in __init__'s
        # first block.
        #
        # (#2, Opus) this tracks the
        # last refresh rate that was actually *displayed* (display_enabled
        # True), not merely the last rate this method was called with --
        # `set_condition`/`set_vr_state` can change `self.refresh_rate_hz`
        # while the display is off (e.g. a headset sleep/wake sequence),
        # and a transition must never be fabricated from a rate that was
        # configured but never shown. `None` means "nothing has ever been
        # displayed yet" -- see _rebuild_acquisition_source.
        self._last_displayed_refresh_rate_hz: float | None = None
        # an in-flight RefreshTransitionCorrectionSource must survive an
        # unrelated rebuild (e.g. a `set_condition(visual_state=...)` call
        # at the same refresh rate) until its own settle window has
        # actually elapsed in board time -- otherwise any rebuild during
        # the settle window silently drops the correction mid-ramp and
        # reinstates the instantaneous jump the model exists to avoid.
        # `_active_transition_end_index` is the absolute authoritative
        # sample index at which the active transition (if any) stops
        # applying; it is meaningless while `_active_transition_source` is
        # `None`.
        self._active_transition_source: RefreshTransitionCorrectionSource | None = None
        self._active_transition_end_index: int = 0
        self._rebuild_acquisition_source()

    def inject_stream_silence(
        self, active: bool, *, device_node_present: Optional[bool] = None
    ) -> None:
        """Fault-injection: make get_board_data go silent (or resume).

        Models the confirmed mid-stream signature (SIGNATURES.md S1.2/S1.3):
        the native reader thread never self-stops -- it retries forever --
        and the ring buffer simply stops returning new rows with no Python
        exception. While active, get_board_data() always returns a
        zero-row array and the emulator's internal stream position does
        not advance, so resuming (active=False) picks back up rather than
        skipping ahead.

        ``device_node_present`` models the S1.4 discriminator: pass
        ``False`` for a dongle pull (node vanishes) or ``True`` (the
        default when arming) for a board power-off (node stays present).
        Omit it to leave the current node-presence state untouched, e.g.
        when only toggling silence on/off without changing which fault is
        being modelled.
        """
        self._fault_stream_silence_active = bool(active)
        if device_node_present is not None:
            self._device_node_present = bool(device_node_present)
        elif active:
            # Arming without an explicit choice defaults to "present"
            # (power-off), the more common ambiguous case; callers that
            # want a dongle pull must say so explicitly.
            self._device_node_present = True
        else:
            # Clearing the fault: the node is back (both real fault
            # classes require the device to be present again to recover,
            # per SIGNATURES.md S1.6).
            self._device_node_present = True
        if not self._fault_stream_silence_active and self._streaming:
            # Resuming: treat "now" as the new baseline so the first poll
            # after resumption doesn't try to backfill the silent interval
            # as a burst of samples.
            self._last_stream_pull_s = time.perf_counter()

    @property
    def device_node_present(self) -> bool:
        """Whether the emulated device node is currently present.

        Independent axis from stream silence -- see S1.4: a dongle pull
        makes this False while a power-off leaves it True.
        """
        return self._device_node_present

    @property
    def device_node_path(self) -> str:
        """The emulated device-node path, e.g. ``/dev/ttyUSB0``.

        Mutable via `simulate_port_rename()` to model S1.7.
        """
        return self._device_node_path

    def simulate_port_rename(self, new_path: str) -> None:
        """Fault-injection: model a device-node rename across a replug
        (SIGNATURES.md S1.7: observed ``ttyUSB0`` -> ``ttyUSB1`` ->
        ``ttyUSB0``). Any code that caches the previous path rather than
        re-resolving via `eeg.serial_detect.find_openbci_port()` will miss
        this and fail with `BOARD_NOT_READY_ERROR:7`, indistinguishable
        from "the board is switched off" (S1.5)."""
        self._device_node_path = str(new_path)

    def inject_open_failure(
        self, message: Optional[str] = BOARD_NOT_READY_ERROR_DONGLE_IN_BOARD_OFF
    ) -> None:
        """Fault-injection for open-time failures.

        Default message is the SIGNATURES.md S1.5 observed reality for
        "dongle inserted, Cyton off": ``BOARD_NOT_READY_ERROR:7`` -- the
        port opens fine, the failure is at the config handshake, not the
        port. Pass a different BrainFlow-style message (e.g.
        `UNABLE_TO_OPEN_PORT_ERROR`) to model a different open-time code;
        pass None to clear the fault.
        """
        self._fault_open_error_message = message

    def inject_ch16_config_failure(self, times: int = 1) -> None:
        """Fault-injection: fail the CH16 channel_settings acknowledgement
        (SIGNATURES.md S1.8), observed once on first connection after a hot
        replug, for the next ``times`` matching `config_board` calls, then
        succeed. A plain retry succeeded on real hardware -- this models
        that a single retry is sufficient, not a permanent failure.

        Sited at `config_board` for the real CH16 channel_settings command
        (``x`` + selector ``I`` + fields + ``X``) -- eeg.board's
        `_establish_hardware_configuration` is what actually raises this
        fault in production, by classifying that command's response as
        `RESPONSE_EXPLICIT_FAILURE`. `start_stream` runs only after
        configuration has already succeeded, so it cannot see this failure"""
        self._fault_ch16_config_failures_remaining = max(0, int(times))

    def inject_release_failure(
        self, message: Optional[str] = BOARD_WRITE_ERROR_RELEASE
    ) -> None:
        """Fault-injection: make stop_stream raise once, modelling the
        release-time `BOARD_WRITE_ERROR:4` observed after real transport
        loss (SIGNATURES.md S1.9). The code-derived doc treated
        `BOARD_WRITE_ERROR` as open-time only; it also fires at release.
        Pass None to clear."""
        self._fault_release_error_message = message

    def prepare_session(self) -> None:
        if self._fault_open_error_message:
            raise RuntimeError(self._fault_open_error_message)
        self._prepared = True

    def set_board_clock_factor(self, factor: float) -> None:
        """Board seconds per host second of the emulated sample clock (stream and SD together)."""

        factor = float(factor)
        if not (math.isfinite(factor) and factor > 0.0):
            raise ValueError("board clock factor must be a positive finite number")
        self.board_clock_factor = factor
        self.sd_recorder.board_clock_factor = factor

    def apply_virtual_clock(self, scale: float) -> None:
        """Set the emulator's virtual-clock scale ("both").

        Scales wall-clock sample-generation cadence for the wireless stream
        and the SD path together (forwarded to ``sd_recorder``) -- the
        design-authority run schedule this Run's plan uses must be scaled
        by the same factor (``eeg/contracts/virtual_clock.py``); this method
        is the emulator half of that single scale, never applied alone.
        The declared nominal ``stream_sample_rate_hz`` / ``sd_sample_rate_hz``
        never change, so timestamps computed from them stay in the virtual
        timebase.
        """
        scale = float(scale)
        if not (scale > 0.0):
            raise ValueError("virtual clock scale must be positive")
        self._virtual_clock_scale = scale
        self.sd_recorder.apply_virtual_clock(scale)

    def start_stream(self, buffer_size: int = 45000) -> None:
        now_s = time.perf_counter()
        self._streaming = True
        self._contact_started_s = now_s
        self._stream_started_s = now_s
        self._last_stream_pull_s = now_s
        self._last_sd_live_pull_s = now_s
        self._stream_sample_index = 0
        self._sd_live_sample_index = 0

    def stop_stream(self) -> None:
        # firmware `s` stops streaming but leaves an open SD file open
        # (session 13c's card file had one segment per `b`/`s` window); only
        # `j` (or the end of this emulated power session, release_session)
        # closes it. The recorder is flushed up to now first.
        self.sd_recorder.flush_until(time.perf_counter(), self)
        self._streaming = False
        self._stream_started_s = None
        if self._fault_release_error_message:
            message = self._fault_release_error_message
            self._fault_release_error_message = None
            raise RuntimeError(message)

    def release_session(self) -> None:
        self.stop_stream()
        # The emulated session ends: whatever is still open is written out
        # (the host-side file must not stay open past the session).
        if self.sd_recorder.running:
            self.sd_recorder.stop(self)
        self._prepared = False

    def inject_sd_close_reply_lost(self, times: int = 1) -> None:
        """Fault-injection: the next ``times`` `j` commands are processed
        (an open file IS closed) but no reply is returned, as in sessions 5,
        13c and 13f. ``times=0`` clears the fault."""

        self._fault_sd_close_reply_lost_remaining = max(0, int(times))

    def is_prepared(self) -> bool:
        return self._prepared

    def get_board_data(self) -> np.ndarray:
        if not self._streaming or self._last_stream_pull_s is None:
            return np.zeros((NUM_EMULATED_CHANNELS, 0))
        if self._fault_stream_silence_active:
            # Mirrors the real transport: the call succeeds, it just never
            # has anything new. Stream position intentionally not advanced.
            return np.zeros((NUM_EMULATED_CHANNELS, 0))

        now_s = time.perf_counter()
        self.sd_recorder.flush_until(now_s, self)

        effective_stream_rate = self.stream_sample_rate_hz * self._virtual_clock_scale * self.board_clock_factor
        elapsed = max(0.0, now_s - self._last_stream_pull_s)
        num_samples = int(elapsed * effective_stream_rate)
        if num_samples <= 0:
            return np.zeros((NUM_EMULATED_CHANNELS, 0))

        max_chunk = effective_stream_rate * 2
        if num_samples > max_chunk:
            num_samples = int(max_chunk)
            self._last_stream_pull_s = now_s - (num_samples / effective_stream_rate)

        batch = self.generate_wireless_samples(
            start_cycle=self._stream_sample_index,
            num_rows=num_samples,
        )
        self._stream_sample_index += num_samples
        self._last_stream_pull_s += num_samples / effective_stream_rate
        self._last_wireless_gaps = batch.gaps
        self._pending_wireless_row_metadata.extend(batch.rows)
        self._pending_wireless_marker_observations.extend(batch.marker_observations)
        return batch.values_uv

    def drain_wireless_row_metadata(self) -> tuple:
        """Return metadata corresponding to the most recent public rows once."""

        rows = tuple(self._pending_wireless_row_metadata)
        self._pending_wireless_row_metadata.clear()
        return rows

    def drain_wireless_marker_observations(self) -> tuple:
        """Return each board-path marker-byte observation exactly once."""

        observations = tuple(self._pending_wireless_marker_observations)
        self._pending_wireless_marker_observations.clear()
        return observations

    def get_current_board_data(self, num_samples: int) -> np.ndarray:
        start = max(0, self._stream_sample_index - int(num_samples))
        return self.generate_wireless_samples(
            start_cycle=start, num_rows=int(num_samples)
        ).values_uv

    def get_emulated_sd_live_data(self) -> np.ndarray:
        """Return dashboard-only synthetic SD-rate samples without writing SD files."""
        if not self._streaming or self._stream_started_s is None or self._last_sd_live_pull_s is None:
            return np.zeros((NUM_EMULATED_CHANNELS, 0))

        now_s = time.perf_counter()
        effective_sd_rate = self.sd_sample_rate_hz * self._virtual_clock_scale * self.board_clock_factor
        current_sample_index = int(max(0.0, now_s - self._stream_started_s) * effective_sd_rate)
        num_samples = current_sample_index - self._sd_live_sample_index
        if num_samples <= 0:
            return np.zeros((NUM_EMULATED_CHANNELS, 0))

        max_chunk = int(effective_sd_rate * 2)
        start_index = self._sd_live_sample_index
        if num_samples > max_chunk:
            start_index = max(0, current_sample_index - max_chunk)
            num_samples = max_chunk

        data = self.generate_authoritative_samples(
            start_index=start_index,
            num_samples=num_samples,
        )
        self._sd_live_sample_index = current_sample_index
        self._last_sd_live_pull_s = now_s
        return data

    def config_board(self, command: str) -> str:
        clean = str(command).strip()
        # this is the actual call site
        # eeg.board._establish_hardware_configuration uses -- the CH16
        # channel_settings command is `x` + selector `I` + 6 fields + `X`.
        # start_stream (below, unchanged) runs only after this has
        # already succeeded, so it can never see this fault in production.
        if (
            self._fault_ch16_config_failures_remaining > 0
            and len(clean) > 1
            and clean[0] == "x"
            and clean[1] == _CH16_SELECTOR
            and clean.endswith("X")
        ):
            self._fault_ch16_config_failures_remaining -= 1
            return CH16_CONFIG_FAILURE_RESPONSE
        if clean == REGISTER_QUERY_COMMAND:
            # Firmware v3.1.2 answers `?` only while not streaming
            # (OPENBCI_MISC_QUERY_REGISTER_SETTINGS; see
            # emulators/cyton_registers.py for the source reference).
            return "" if self._streaming else self.registers.dump()
        self.registers.apply(clean)
        if clean.startswith("z") and clean.endswith("Z"):
            return f"Synthetic impedance command accepted: {clean}"
        if clean == "j":
            # Firmware (OpenBCI_Cyton_Library v3.1.2, SD_Card_Stuff.ino)
            # `j` closes the file only if one is open, and prints the
            # statistics only when not streaming; with no open file there is
            # no else branch, so nothing is printed (bench, third
            # `j` silent). The statistics text is the bench capture's own,
            # docs/coordination/hardware_session_13/SD_CLOSE_BENCH_2026-10-23.md
            # (captures/sd_close_bench_20261023T172553.log).
            # https://github.com/OpenBCI/OpenBCI_Cyton_Library/blob/v3.1.2/examples/DefaultBoard/SD_Card_Stuff.ino
            recorder = self.sd_recorder
            if not recorder.running:
                return ""
            recorder.stop(self)
            if self._fault_sd_close_reply_lost_remaining > 0:
                self._fault_sd_close_reply_lost_remaining -= 1
                return ""
            if self._streaming:
                return ""
            return EMULATOR_SD_CLOSE_STATISTICS_REPLY
        if clean in SD_COMMAND_DURATIONS:
            # Source: captured real-board bytes,
            # docs/coordination/hardware_session_5/sd_run/final_status.json:462,464.
            # Firmware (OpenBCI_Cyton_Library v3.1.2, setupSDcard):
            # https://github.com/OpenBCI/OpenBCI_Cyton_Library/blob/v3.1.2/examples/DefaultBoard/SD_Card_Stuff.ino
            self.sd_recorder.start(SD_COMMAND_DURATIONS[clean], self)
            opened = self.sd_recorder.file_path.name
            wiring = (
                "" if self._sd_opened_since_power_on
                else "Wiring is correct and a card is present.\r\n"
            )
            self._sd_opened_since_power_on = True
            return f"{wiring}Corresponding SD file {opened}\r\n$$$"
        return f"Synthetic board ignored command: {clean}"

    def set_condition(self, *, visual_state: Optional[str] = None, rate_hz: Optional[int] = None) -> None:
        changed = False
        if visual_state:
            normalized = _normalize_visual_state(visual_state)
            changed = changed or normalized != self.visual_state
            self.visual_state = normalized
        if rate_hz is not None:
            normalized_rate = int(rate_hz)
            changed = changed or normalized_rate != self.refresh_rate_hz
            self.refresh_rate_hz = normalized_rate
        if changed:
            self._rebuild_acquisition_source()

    def set_vr_emulator_active(self, enabled: bool) -> None:
        was_active = self.vr_emulator_active
        next_active = bool(enabled)
        changed = next_active != self.vr_emulator_active
        self.vr_emulator_active = next_active
        if not self.vr_emulator_active:
            changed = changed or self.vr_display_active
            self.vr_display_active = False
        elif not was_active:
            changed = changed or not self.vr_display_active
            self.vr_display_active = True
        if changed:
            self._rebuild_acquisition_source()

    def set_vr_display_active(self, enabled: bool) -> None:
        next_active = bool(enabled)
        if next_active != self.vr_display_active:
            self.vr_display_active = next_active
            self._rebuild_acquisition_source()

    def set_vr_state(
        self,
        *,
        enabled: bool,
        display_active: Optional[bool] = None,
        visual_state: Optional[str] = None,
        rate_hz: Optional[int] = None,
    ) -> None:
        """Apply one Quest state snapshot with at most one source rebuild."""

        next_enabled = bool(enabled)
        next_display = (
            bool(display_active)
            if next_enabled and display_active is not None
            else (self.vr_display_active if next_enabled else False)
        )
        next_visual = (
            _normalize_visual_state(visual_state)
            if next_enabled and visual_state
            else self.visual_state
        )
        next_rate = int(rate_hz) if next_enabled and rate_hz is not None else self.refresh_rate_hz
        changed = (
            next_enabled != self.vr_emulator_active
            or next_display != self.vr_display_active
            or next_visual != self.visual_state
            or next_rate != self.refresh_rate_hz
        )
        self.vr_emulator_active = next_enabled
        self.vr_display_active = next_display
        self.visual_state = next_visual
        self.refresh_rate_hz = next_rate
        if changed:
            self._rebuild_acquisition_source()

    @property
    def vr_asleep(self) -> bool:
        return bool(self.vr_emulator_active and not self.vr_display_active)

    def set_brightness(self, percent: int) -> None:
        self.brightness_percent = max(1, min(100, int(percent)))

    def set_mains_frequency(self, hz: int) -> None:
        normalized = 60 if int(hz) == 60 else 50
        if normalized != self.mains_freq_hz:
            self.mains_freq_hz = normalized
            self._rebuild_acquisition_source()

    def set_headset_model(self, model: Optional[str]) -> None:
        self.panel_profile = display_profile_for_headset(model)

    def enter_marker_mode(self) -> MarkerModeState:
        """Enter the provisional marker mode; accelerometer AUX is disabled."""

        return self._marker_timeline.enter_marker_mode()

    def queue_marker_byte(
        self, marker_byte: int, *, scheduled_frame_index: int
    ) -> MarkerCommandResult:
        """Queue one byte for the named next authoritative frame."""

        return self._marker_timeline.queue_marker(
            marker_byte, scheduled_frame_index=scheduled_frame_index
        )

    def ingest_marker(self, marker: str) -> None:
        text = str(marker)
        if re.search(r":\s*\{", text):
            # A rich protocol marker ("TYPE:{json}") carries indices, durations and
            # rates of other epochs ("sequence_index":72, "from_rate_hz":80); it is
            # never a display command. Reading numbers from it silently changed the
            # emulator's rate mid-Run (EEG). Only the explicit
            # forms below (RATE:<n>, :<n>HZ, STATE:<X>_ON/OFF) change the display.
            # Any colon followed by "{" marks JSON (e.g. "A:B:{...}"; EEG).
            return
        rate_match = re.search(r"(?:^|RATE:|:)(72|80|90|120)(?:HZ|\b|:)", text)
        if rate_match:
            self.refresh_rate_hz = int(rate_match.group(1))

        state_match = re.search(r"STATE:([A-Z]+)_(ON|OFF)", text)
        if state_match:
            state, state_action = state_match.groups()
            self.visual_state = "BLACK" if state_action == "OFF" else state
        else:
            fallback_state = re.search(r"(?:^|_)(BLACK|GRAY|RED|YELLOW|WHITE|NOISE)_ON\b", text)
            if fallback_state:
                self.visual_state = fallback_state.group(1)

        # Rich host markers intentionally do not enter hardware-like SD rows.
        # The single-byte semantic mapping is deferred to Phase 3B.

    def flush_sd(self) -> None:
        self.sd_recorder.flush_until(time.perf_counter(), self)

    def semantic_marker_start_frame_index(self) -> int:
        """Return a collision-safe future frame for a semantic transmission."""

        return max(
            int(self._sd_live_sample_index),
            int(self._stream_sample_index) * 2,
            self.sd_recorder.projected_sample_index(),
        ) + 2

    def begin_impedance(self, channel: Optional[int] = None) -> dict:
        self._impedance_active = True
        self._impedance_channel = channel
        self._sd_resume_after_impedance = self.sd_recorder.duration_key if self.sd_recorder.running else None
        if self.sd_recorder.running:
            self.sd_recorder.stop(self)
        return {
            "status": "started",
            "emulated": True,
            "channel": channel,
            "sd_paused": self._sd_resume_after_impedance is not None,
        }

    def end_impedance(self) -> dict:
        resume_duration = self._sd_resume_after_impedance
        self._impedance_active = False
        self._impedance_channel = None
        self._sd_resume_after_impedance = None
        resumed = False
        if resume_duration:
            self.sd_recorder.start(
                resume_duration,
                self,
                run_id=self.sd_recorder.run_id,
                hypothesis_name=self.sd_recorder.hypothesis_name,
            )
            resumed = True
        return {"status": "stopped", "emulated": True, "sd_resumed": resumed}

    def screen_state(self) -> ScreenState:
        return ScreenState.from_values(
            visual_state=self.visual_state,
            refresh_rate_hz=self.refresh_rate_hz,
            brightness_percent=self.brightness_percent,
            panel_profile=self.panel_profile,
        )

    def _contact_age_s(self, now_s: Optional[float] = None) -> float:
        now = time.perf_counter() if now_s is None else float(now_s)
        age_s = max(0.0, now - self._contact_started_s)
        if age_s < 1.0:
            return 0.0
        return age_s

    def _contact_states(self, age_s: float) -> list[dict]:
        return [contact.state_at(age_s) for contact in self._impedance_contacts]

    def _contact_coupling_gains(self, age_s: float) -> np.ndarray:
        states = self._contact_states(age_s)
        z_values = np.array([state["z_kohm"] for state in states], dtype=float)
        contact_gains = 1.0 + ((z_values - 5.0) * CONTACT_COUPLING_GAIN_PER_KOHM)
        return np.clip(contact_gains, CONTACT_COUPLING_MIN_GAIN, CONTACT_COUPLING_MAX_GAIN)

    def _mains_harmonic_phases(self) -> tuple[float, float, float]:
        """Return the H1-H3 mains phases shared by the static components
        (below) and by :class:`MainsDriftCorrectionSource` -- the drift
        correction must use exactly these phases (not recompute its own)
        so that it cancels to zero, sample for sample, whenever drift is
        disabled."""

        base_phase = deterministic_phase_rad(
            self.seed,
            f"mains_{self.mains_freq_hz}_base",
        )
        return (
            base_phase,
            (2.0 * base_phase) - (math.pi / 2.0),
            (3.0 * base_phase) + math.pi,
        )

    def _configured_mains_components(self) -> tuple[PhysicalComponent, ...]:
        """Return the explicit nonformal mains fundamental and harmonics."""

        if not self.mains_interference_enabled:
            return ()
        fundamental_hz = float(self.mains_freq_hz)
        harmonic_phases = self._mains_harmonic_phases()
        mains_amplitudes_uv = _resolve_emulator_config_defaults()[
            "EMULATOR_MAINS_SOURCE_AMPLITUDES_UV"
        ]
        return tuple(
            PhysicalComponent(
                component_id=f"mains_{self.mains_freq_hz}_h{order}",
                family="mains_interference",
                condition_refresh_rate_hz=fundamental_hz,
                harmonic_order=order,
                physical_frequency_hz=fundamental_hz * order,
                source_amplitude_uv=mains_amplitudes_uv[order - 1],
                phase_rad=harmonic_phases[order - 1],
                channel_multipliers=tuple(float(value) for value in MAINS_SPATIAL_MULTIPLIERS),
                provenance=(
                    "explicit nonformal OpenBCI emulator mains coupling component; "
                    "never hardware or confirmatory evidence"
                ),
            )
            for order in (1, 2, 3)
        )

    def _rebuild_acquisition_source(self) -> None:
        """Resolve the current condition into one indexed 250-SPS source.

        Refresh H1-H3 are independent components. When the emulated display is
        inactive their amplitudes are set to zero; acquisition-output noise,
        when configured, remains part of the authoritative timeline and is not
        added by SD or wireless consumers.

        this is
        also the single place a refresh-rate change is detected (by
        comparing against ``self._last_displayed_refresh_rate_hz``, the last
        rate that was actually displayed -- below), regardless of
        which caller changed ``self.refresh_rate_hz`` before invoking this
        method -- so every existing call site (``set_condition``,
        ``set_vr_state``...) gets transition tracking for free without
        each needing its own before/after bookkeeping.

         #2 (Opus) findings all
        concern this method:

        -: the transition window's ``start_index`` is anchored to
          :meth:`semantic_marker_start_frame_index` -- the same
          collision-safe, board-time-derived anchor markers use -- instead
          of ``2 * self._stream_sample_index`` alone, which only advances
          when a wireless consumer pulls rows and could anchor the window
          up to ~1 s behind the SD/authoritative rail.
        -: an in-flight transition (``self._active_transition_source``)
          survives an unrelated rebuild (this method running again for any
          other reason, at the same refresh rate) until its own settle
          window has actually elapsed in board time, rather than being
          silently dropped and rebuilt from scratch every call.
        -: a transition is only ever built
          ``self._last_displayed_refresh_rate_hz`` -- the last rate that was
          actually shown with the display on -- never from a rate that was
          merely configured while the display was off (e.g. during a
          headset sleep/wake sequence), which would otherwise fabricate a
          full spurious settle-window sweep from a rate nothing ever
          rendered.
        """

        emulator_defaults = _resolve_emulator_config_defaults()
        display_enabled = bool(
            self.vr_emulator_active and self.vr_display_active and self.refresh_rate_hz
        )
        refresh_amplitudes_uv = emulator_defaults["EXPERIMENT1_REFRESH_SOURCE_AMPLITUDES_UV"]
        amplitudes = refresh_amplitudes_uv if display_enabled else (0.0, 0.0, 0.0)
        display_multipliers = tuple(
            float(value) for value in vr_spatial_multipliers(self.vr_spatial_profile_id)
        )
        components = tuple(
            RefreshComponentConfig(
                harmonic_order=order,
                source_amplitude_uv=amplitudes[order - 1],
                phase_rad=None,
                channel_multipliers=display_multipliers,
                provenance="independent Experiment 1 emulator refresh component",
            )
            for order in (1, 2, 3)
        )
        # pm256 (F): the live emulator's display tone sits at the DECLARED display rate
        # (board clock) x h, as the synthetic source does (lane L1); the nominal label stays
        # the condition identity. Imported here: eeg.testing.synthetic_source imports this module.
        from eeg.testing.synthetic_source import (
            DeclaredRateExperiment1Profile,
            declared_physical_frequency_hz,
        )

        self._experiment1_profile = DeclaredRateExperiment1Profile(
            profile_id="openbci-emulator-validation",
            seed=self.seed,
            refresh_rate_hz=int(self.refresh_rate_hz),
            refresh_components=components,
            pure_emi=False,
            acquisition_noise=AcquisitionNoiseConfig(
                standard_deviation_uv=EMULATOR_ACQUISITION_NOISE_UV,
                stream_id="openbci-authoritative-output-noise",
            ),
            run_intercept_db=float(self.run_intercept_db),
        )

        # step (1) a refresh-rate-change transition/settle model.
        # anchor to the same collision-safe, board-time-derived index
        # markers use (max of the SD-live index, 2x the wireless-read
        # index, and the SD recorder's own projected index, +2) rather than
        # the wireless-read index alone.
        current_anchor_index = self.semantic_marker_start_frame_index()
        current_refresh_rate_hz = float(self.refresh_rate_hz)

        # keep any still-active transition alive across this rebuild
        # unless its settle window has actually elapsed in board time.
        # a surviving transition must also drop out the moment the
        # display goes off -- the static refresh components above already
        # collapse to (0.0, 0.0, 0.0) when `display_enabled` is False (this
        # is how baseline recording is modelled, see
        # eeg/app_runtime/protocol_bridge.py `dim_display_for_baseline` and
        # eeg/protocol_execution/conductor.py), and a transition source left
        # wired into `transition_sources` while display is off would add a
        # spurious frequency sweep on top of what must be silence.
        active_transition = self._active_transition_source
        if active_transition is not None and (
            not display_enabled or current_anchor_index >= self._active_transition_end_index
        ):
            active_transition = None

        # only a rate that was actually displayed before may seed a new
        # transition -- `_last_displayed_refresh_rate_hz` is updated below,
        # only when `display_enabled` is True, so a rate configured while
        # the display was off is never treated as "previously displayed".
        previous_displayed_refresh_rate_hz = self._last_displayed_refresh_rate_hz
        if (
            display_enabled
            and previous_displayed_refresh_rate_hz is not None
            and previous_displayed_refresh_rate_hz != current_refresh_rate_hz
        ):
            settle_s = refresh_settle_s(
                self._emulator_config,
                key=(
                    self.seed,
                    previous_displayed_refresh_rate_hz,
                    current_refresh_rate_hz,
                    current_anchor_index,
                ),
            )
            active_transition = RefreshTransitionCorrectionSource(
                component_id="refresh_transition_correction",
                seed=self.seed,
                # the flicker line moves between the declared rates of the two labels,
                # matching the static components it bridges (pm256, F)
                from_hz=declared_physical_frequency_hz(int(round(previous_displayed_refresh_rate_hz)), 1),
                to_hz=declared_physical_frequency_hz(int(round(current_refresh_rate_hz)), 1),
                start_index=current_anchor_index,
                settle_s=settle_s,
                harmonic_amplitudes_uv=refresh_amplitudes_uv,
                channel_multipliers=display_multipliers,
            )
            # Ceiling + 1 so a sample exactly at the computed end-of-window
            # board time is still treated as "inside" for the purpose of
            # deciding whether the transition needs to survive one more
            # rebuild; RefreshTransitionCorrectionSource itself uses the
            # exact `[start, start+settle_s)` window for rendering.
            self._active_transition_end_index = current_anchor_index + int(
                math.ceil(settle_s * AUTHORITATIVE_SAMPLE_RATE_HZ)
            ) + 1

        self._active_transition_source = active_transition
        transition_sources: tuple = (active_transition,) if active_transition is not None else ()

        if display_enabled:
            self._last_displayed_refresh_rate_hz = current_refresh_rate_hz

        self._mains_components = self._configured_mains_components()
        mains_drift_config = self._emulator_config["mains"]["drift"]
        mains_amplitudes_uv = emulator_defaults["EMULATOR_MAINS_SOURCE_AMPLITUDES_UV"]
        mains_drift_source = MainsDriftCorrectionSource(
            component_id="mains_drift_correction",
            base_hz=float(self.mains_freq_hz),
            enabled=self.mains_interference_enabled and bool(mains_drift_config["enabled"]),
            drift_amplitude_hz=mains_drift_config["amplitude_hz"],
            drift_period_s=mains_drift_config["period_s"],
            harmonic_amplitudes_uv=mains_amplitudes_uv,
            harmonic_phases_rad=self._mains_harmonic_phases(),
            channel_multipliers=tuple(float(value) for value in MAINS_SPATIAL_MULTIPLIERS),
        )
        indexed_sources = (mains_drift_source,) + transition_sources
        self._authoritative_generator = Authoritative250HzGenerator(
            self._experiment1_profile,
            additional_components=self._mains_components,
            indexed_physical_sources=indexed_sources,
        )
        self._board_frame_source = _BoardAuthoritativeSource(self)
        self._wireless_deriver = CytonDaisyWirelessDeriver(
            self._board_frame_source,
            descriptor=self._wireless_descriptor,
        )

    def _authoritative_batch(
        self, *, start_index: int, frame_count: int
    ) -> AuthoritativeFrameBatch:
        batch = self._authoritative_generator.generate_frames(
            start_index=start_index,
            frame_count=frame_count,
        )
        values = batch.values_uv
        if self._railed_channels:
            values = np.array(batch.values_uv, dtype=np.float64, copy=True)
            for channel in self._railed_channels:
                if 1 <= channel <= NUM_EMULATED_CHANNELS:
                    values[channel - 1, :] = EMULATOR_RAIL_UV
        marker_frames = self._marker_timeline.frames_for_range(
            start_index=start_index, frame_count=frame_count
        )
        return AuthoritativeFrameBatch(
            model_version=batch.model_version,
            ads_model_version=batch.ads_model_version,
            adjacent_average_model_version=batch.adjacent_average_model_version,
            start_index=batch.start_index,
            sample_rate_hz=batch.sample_rate_hz,
            channel_order=batch.channel_order,
            component_order=batch.component_order,
            values_uv=values,
            actual_board_time_s=batch.actual_board_time_s,
            marker_transport_model_version=self._marker_descriptor.model_version,
            marker_frames=marker_frames,
        )

    def generate_authoritative_batch(
        self, *, start_index: int, frame_count: int
    ) -> AuthoritativeFrameBatch:
        """Return EEG values and one-byte marker metadata on the same timeline."""

        return self._authoritative_batch(
            start_index=int(start_index), frame_count=int(frame_count)
        )

    def generate_authoritative_samples(
        self, *, start_index: int, num_samples: int
    ) -> np.ndarray:
        """Return the shared post-ADS 250-SPS frames used by SD and wireless."""

        return self._authoritative_batch(
            start_index=int(start_index), frame_count=int(num_samples)
        ).values_uv

    def generate_wireless_samples(
        self,
        *,
        start_cycle: int,
        num_rows: int,
        dropped_production_indices=None,
    ) -> WirelessMatrixBatch:
        """Derive complete public rows from exact Cyton/Daisy packet pairs."""

        dropped = (
            self._dropped_wireless_production_indices
            if dropped_production_indices is None
            else dropped_production_indices
        )
        batch = self._wireless_deriver.derive_rows(
            start_cycle=int(start_cycle),
            cycle_count=int(num_rows),
            dropped_production_indices=dropped,
        )
        if not dropped:
            return batch
        # pm256 E: rows lost on the radio are spliced out as on the real board (the
        # host's 8 ms grid continues; the window keeps 1,250 received rows).
        return splice_lost_rows(
            batch,
            dropped_production_indices=dropped,
            descriptor=self._wireless_deriver.descriptor,
        )

    def set_wireless_packet_loss(self, production_indices) -> set[int]:
        self._dropped_wireless_production_indices = {
            int(index) for index in production_indices if int(index) >= 0
        }
        return set(self._dropped_wireless_production_indices)

    def set_wireless_packet_loss_schedule(
        self, *, seed: int, first_cycle: int, cycle_count: int, lost_rows: int
    ) -> set[int]:
        """A deterministic loss schedule for a campaign (pm256 E): ``lost_rows`` live rows
        in ``[first_cycle, first_cycle + cycle_count)`` chosen by ``seed``."""

        return self.set_wireless_packet_loss(
            wireless_loss_schedule(
                seed=seed, first_cycle=first_cycle, cycle_count=cycle_count, lost_rows=lost_rows
            )
        )

    def impedance_model_status(self, now_s: Optional[float] = None) -> dict:
        contact_age_s = self._contact_age_s(now_s)
        states = self._contact_states(contact_age_s)
        z_values = [state["z_kohm"] for state in states]
        coupling_gains = self._contact_coupling_gains(contact_age_s)
        return {
            "type": IMPEDANCE_MODEL_NAME,
            "synthetic": True,
            "contact_age_s": round(contact_age_s, 2),
            "settle_window_s": IMPEDANCE_SETTLE_WINDOW_S,
            "evaporation_onset_s": GEL_EVAPORATION_ONSET_S,
            "evaporation_tau_s": GEL_EVAPORATION_TAU_S,
            "curve": "wetting: 1 - exp(-age_s / tau_s); gel drying: 1 - exp(-(age_s - onset_s) / tau_s); slow deterministic variance",
            "mean_z_kohm": round(float(np.mean(z_values)), 2),
            "min_z_kohm": round(float(np.min(z_values)), 2),
            "max_z_kohm": round(float(np.max(z_values)), 2),
            "mean_settling_fraction": round(float(np.mean([state["settling_fraction"] for state in states])), 4),
            "mean_evaporation_fraction": round(float(np.mean([state["evaporation_fraction"] for state in states])), 4),
            "coupling_gain_min": round(float(np.min(coupling_gains)), 4),
            "coupling_gain_max": round(float(np.max(coupling_gains)), 4),
            "coupling_gain_scope": CONTACT_COUPLING_SCOPE,
            "coupling_gain_formula": (
                f"clip(1 + (z_kohm - 5.0) * {CONTACT_COUPLING_GAIN_PER_KOHM}, "
                f"{CONTACT_COUPLING_MIN_GAIN}, {CONTACT_COUPLING_MAX_GAIN})"
            ),
            "scope": CONTACT_COUPLING_SCOPE,
        }

    def mains_interference_status(self) -> dict:
        components = [
            component_transfer(component).to_metadata()
            for component in self._mains_components
        ]
        mains_amplitudes_uv = _resolve_emulator_config_defaults()[
            "EMULATOR_MAINS_SOURCE_AMPLITUDES_UV"
        ]
        return {
            "type": "explicit_nonlinear_harmonic_components_v1",
            "scope": "openbci_emulator_only",
            "fundamental_hz": float(self.mains_freq_hz),
            "enabled": bool(self.mains_interference_enabled),
            "source_amplitudes_uv": {
                "h1": mains_amplitudes_uv[0],
                "h2": mains_amplitudes_uv[1],
                "h3": mains_amplitudes_uv[2],
            },
            "components": components,
            "formal_acquisition_allowed": False,
            "authority": "nonformal emulator diagnostic only",
        }

    def display_interference_status(self) -> dict:
        if not self.vr_emulator_active:
            return {
                "enabled": False,
                "type": "inactive",
                "scope": "openbci_emulator_only",
                "reason": "VR emulator is off",
                "refresh_rate_hz": int(self.refresh_rate_hz or 0),
                "visual_state": self.visual_state,
                "brightness_percent": self.brightness_percent,
                "display_active": False,
                "vr_asleep": bool(self.vr_asleep),
                "components": [],
            }
        if not self.vr_display_active:
            return {
                "enabled": False,
                "type": "inactive",
                "scope": "openbci_emulator_only",
                "reason": "Quest emulator display is asleep",
                "refresh_rate_hz": int(self.refresh_rate_hz or 0),
                "visual_state": self.visual_state,
                "brightness_percent": self.brightness_percent,
                "display_active": False,
                "vr_asleep": True,
                "components": [],
            }
        transfers = [
            component_transfer(component).to_metadata()
            for component in self._experiment1_profile.resolved_components()
        ]
        return {
            "enabled": True,
            "type": "independent_refresh_components_after_ads",
            "scope": "openbci_emulator_only",
            "refresh_rate_hz": int(self.refresh_rate_hz or 0),
            "visual_state": self.visual_state,
            "brightness_percent": self.brightness_percent,
            "display_active": True,
            "vr_asleep": False,
            "components": transfers,
        }

    @property
    def railed_channels(self) -> set[int]:
        return set(self._railed_channels)

    def set_railed_channels(self, channels) -> set[int]:
        """Designate ungrounded channels (1-based) that should rail. Accepts a
        collection of ints or a comma/space-separated string. Returns the set."""
        if isinstance(channels, (set, list, tuple)):
            parsed = {
                int(c)
                for c in channels
                if isinstance(c, (int, float)) and 1 <= int(c) <= NUM_EMULATED_CHANNELS
            }
        else:
            parsed = _parse_railed_channels(channels)
        self._railed_channels = parsed
        return set(self._railed_channels)

    def simulated_impedance(self, cutoff_kohm: Optional[float] = None, channel: Optional[int] = None) -> dict:
        # No literal here: the effective cutoff is the same phantom-contact
        # policy record the real acquisition and analysis stages read (single
        # source of truth). A retired 10.0 kOhm wet-scalp cutoff used to be
        # duplicated here, independent of the approved 500 kOhm policy; that
        # let this emulator report "BAD" for channels the real policy would
        # accept (T-CMS central-record check).
        if cutoff_kohm is None:
            cutoff_kohm = phase_absolute_max_kohm(None)
        channels = {}
        failed = []
        max_z = 0.0
        model = self.impedance_model_status()
        contact_age_s = self._contact_age_s()
        contact_gains = self._contact_coupling_gains(contact_age_s)
        indices = [channel] if channel is not None else list(range(1, NUM_EMULATED_CHANNELS + 1))
        for ch in indices:
            contact = self._impedance_contacts[ch - 1]
            state = contact.state_at(contact_age_s)
            z_kohm = round(state["z_kohm"], 2)
            status = "OK" if z_kohm <= cutoff_kohm else "BAD"
            color = "green" if status == "OK" else "red"
            name = f"CH{ch:02d}"
            railed = ch in self._railed_channels
            if railed:
                # Ungrounded/dry electrode: an open contact reads off-scale, so the
                # emulator reports it exactly as the real path does (999 kΩ / RAILED)
                # and it fails the operator impedance gate like real hardware.
                z_kohm = 999.0
                status = "RAILED"
                color = "red"
            channels[name] = {
                "z_kohm": z_kohm,
                "status": status,
                "color": color,
                "railed": railed,
                "synthetic": True,
                "model": IMPEDANCE_MODEL_NAME,
                "contact_age_s": round(contact_age_s, 2),
                "decay_fraction": round(state["settling_fraction"], 4),
                "settling_fraction": round(state["settling_fraction"], 4),
                "wetting_z_kohm": round(state["wetting_z_kohm"], 2),
                "evaporation_fraction": round(state["evaporation_fraction"], 4),
                "gel_dry_fraction": round(state["gel_dry_fraction"], 4),
                "evaporation_kohm": round(state["evaporation_kohm"], 2),
                "slow_variance_kohm": round(state["slow_variance_kohm"], 3),
                "initial_z_kohm": round(contact.initial_kohm, 2),
                "settled_z_kohm": round(contact.settled_kohm, 2),
                "evaporation_onset_s": round(contact.evaporation_onset_s, 2),
                "evaporation_tau_s": round(contact.evaporation_tau_s, 2),
                "evaporation_rise_kohm": round(contact.evaporation_rise_kohm, 2),
                "coupling_gain": round(float(contact_gains[ch - 1]), 4),
                "coupling_gain_scope": CONTACT_COUPLING_SCOPE,
            }
            max_z = max(max_z, z_kohm)
            if status != "OK":
                failed.append(name)
        return {
            "ok": not failed,
            "max_z_kohm": max_z,
            "failed_channels": failed,
            "channels": channels,
            # eeg.operational_qc.contact_record's reader now requires a
            # contact record to name `channel_count` (or `scan_status`) so
            # it can tell a genuine 16-channel "Check All" scan from a
            # partial one -- this method's own return had neither before.
            "channel_count": len(channels),
            "impedance_model": model,
            "emulated": True,
            "synthetic": True,
        }

    def active_noise_components(self) -> list[dict]:
        components = [
            component_transfer(component).to_metadata()
            for component in self._mains_components
        ]
        components.extend(
            component_transfer(component).to_metadata()
            for component in self._experiment1_profile.resolved_components()
            if component.source_amplitude_uv > 0.0
        )
        if self._experiment1_profile.acquisition_noise is not None:
            components.append(
                {
                    "component_id": self._experiment1_profile.acquisition_noise.stream_id,
                    "family": "acquisition_output_noise",
                    **self._experiment1_profile.acquisition_noise.to_metadata(),
                }
            )
        return components

    def status(self) -> dict:
        self.flush_sd()
        screen = self.screen_state()
        return {
            "status": "ok",
            "enabled": True,
            "source": "emulator",
            "stream_sample_rate_hz": self.stream_sample_rate_hz,
            "sd_sample_rate_hz": self.sd_sample_rate_hz,
            "emulator_model_version": self._emulator_config["model_version"],
            "live_stream_source": CYTON_DAISY_WIRELESS_MODEL_VERSION,
            "wireless_interface_status": self._wireless_descriptor.status,
            "wireless_interface": self._wireless_descriptor.to_metadata(),
            "marker_transport": self._marker_descriptor.to_metadata(),
            "marker_mode_enabled": self._marker_timeline.marker_mode_enabled,
            "pending_marker_byte": self._marker_timeline.pending_marker_byte,
            "marker_overwrite_diagnostics": [
                diagnostic.__dict__
                for diagnostic in self._marker_timeline.overwrite_diagnostics
            ],
            "sd_format_version": PROVISIONAL_SD_FORMAT_VERSION,
            "formal_acquisition_allowed": False,
            "authoritative_profile": self._experiment1_profile.to_metadata(),
            "wireless_gap_count": len(self._last_wireless_gaps),
            "mains_freq_hz": self.mains_freq_hz,
            "visual_state": self.visual_state,
            "refresh_rate_hz": self.refresh_rate_hz,
            "brightness_percent": self.brightness_percent,
            "vr_emulator_active": self.vr_emulator_active,
            "vr_display_active": self.vr_display_active,
            "vr_asleep": self.vr_asleep,
            "headset_model": self.panel_profile.model,
            "panel_technology": self.panel_profile.technology,
            "vr_backend": self.panel_profile.vr_backend,
            "impedance_active": self._impedance_active,
            "impedance_channel": self._impedance_channel,
            "railed_channels": sorted(self._railed_channels),
            "sd_paused_for_impedance": self._sd_resume_after_impedance is not None,
            "impedance_model": self.impedance_model_status(),
            "mains_interference": self.mains_interference_status(),
            "display_interference": self.display_interference_status(),
            "screen_state": screen.to_dict(),
            "noise_components": self.active_noise_components(),
            "sd_card": self.sd_recorder.status(),
        }


# ---------------------------------------------------------------------------
# the Cyton radio link (RFduino) and its 496-byte outgoing buffer.
#
# Ground truth (docs/coordination/hardware_session_13/captures/, benches 9-13;
# on for the OpenBCI_Radios v2.0.4 mechanism)
# * Long SD-logged streams can leave a misfiled packet stuck in the radio's
#   outgoing page after `s`; every later reply from the board piles up behind
#   it and never reaches the PC (the "lock"). Commands from the PC still
#   reach the board.
# * When the radio's 496-byte outgoing buffer overflows, its own handler
#   clears its buffers, sends `v` (soft reset) to the board and reports
#   "Failure: Board RFduino buffer overflowed. Soft reset command sent to
#   Board.$$$". One write of 30 x `//` (60 bytes; 30 replies x 19 bytes =
#   570 bytes) fires it within ~0.2 s whether or not the link is locked
#   (bench 13). The board's banner follows ~1.05 s later.
# * After the soft reset the board is at its power-on defaults (channel
#   settings, lead-off, board mode) but an open SD file stays open (bench 13:
#   OBCI_33 intact, `j` afterwards returned a statistics frame).
# The wire text below is the bench 13 capture's own bytes
# (sd_overflow_bench13_20261024T125424.log, lines 13-14).
# ---------------------------------------------------------------------------

RADIO_OUTGOING_BUFFER_BYTES = 496
RADIO_OVERFLOW_TEXT = (
    "Failure: Board RFduino buffer overflowed. Soft reset command sent to Board.$$$"
)
# The cut-off remainder of the reply that overflowed (bench 13, both runs).
RADIO_OVERFLOW_FRAGMENT = "ces: de$$"
RADIO_RESET_BANNER_DELAY_S = 1.05
CYTON_STOCK_FIRMWARE = "v3.1.2"
_SD_PRESET_COMMANDS = frozenset("ASFGHJKLa")
_BOARD_MODE_DIGITS = {"0": "default", "1": "debug", "2": "analog", "3": "digital", "4": "marker", "5": "BLE"}


def cyton_reset_banner(firmware: str = CYTON_STOCK_FIRMWARE) -> str:
    """The 133-byte banner a Cyton+Daisy prints after `v` (bench 13 capture)."""

    return (
        "OpenBCI V3 8-16 channel\nOn Board ADS1299 Device ID: 0x3E\n"
        "On Daisy ADS1299 Device ID: 0x3E\nLIS3DH Device ID: 0x33\n"
        f"Firmware: {firmware}\n$$$"
    )


#: The emulator's reply to a wire `d` (channel settings to default). UNVERIFIED
#: against the real firmware wire text.
CHANNEL_DEFAULT_REPLY = "updating channel settings to default$$$"
#: plan C1: the text that trailed the 2 Dec 03:41:15 connect ``?`` dump (verbatim
#: from the logged raw hex, ``main_test_report/keep-20261202/logs/diagnostics.log``).
STRAY_TEST_SIGNAL_TRAILING_REPLY = (
    "Success: Configured internal test signal.$$$"
    "Timeout processing multi byte message - please send all commands at once as of v2$$$"
)

# ---------------------------------------------------------------------------
# contact-scan model of the radio-link emulator.
# The lead-off excitation is the ADS1299 AC lead-off source the firmware
# configures (``LOFF = 0x02``: 6 nA at fDR/4 = 31.25 Hz at 125 SPS on the
# Cyton+Daisy radio stream). A channel whose LOFF_SENSP or LOFF_SENSN bit is
# set sees a 31.25 Hz tone whose peak amplitude is the current through the
# electrode plus the 2.2 kOhm series resistor: ``A_uV = (R_ohm + 2200) * 6e-9
# * 1e6`` -- the inverse of the estimator in ``eeg.cyton_impedance_estimator``
# (``R = sqrt(2) * std_uV * 1e-6 / 6e-9 - 2200``) and the same tone the tests
# already build (``tests/test_impedance_two_methods_t246.py``
# ``_tone_amplitude_for_kohm``). No noise, no DC offset, no electrode
# dynamics: this is a model of the measurement arithmetic, not of skin.
# ---------------------------------------------------------------------------

CONTACT_TONE_HZ = 31.25
CONTACT_SAMPLE_RATE_HZ = 125
CONTACT_LEAD_OFF_CURRENT_A = 6e-9
CONTACT_SERIES_RESISTANCE_OHM = 2200.0
DEFAULT_CONTACT_KOHM = 20.0
#: A fixed phase so a 125-row window (31 periods + 1 sample) is not a
#: worst-case alignment; the same 0.7 rad the P14 tone test uses.
CONTACT_TONE_PHASE_RAD = 0.7


def contact_tone_amplitude_uv(kohm: float) -> float:
    """Peak amplitude (uV) of the lead-off tone seen through ``kohm`` of contact."""

    return (float(kohm) * 1000.0 + CONTACT_SERIES_RESISTANCE_OHM) * CONTACT_LEAD_OFF_CURRENT_A * 1e6


def _cyton_daisy_rows() -> tuple[list[int], int, int, int]:
    """BrainFlow's Cyton+Daisy (board id 2) row layout, from BoardShim itself."""

    from brainflow.board_shim import BoardShim

    board_id = 2
    return (
        [int(row) for row in BoardShim.get_eeg_channels(board_id)],
        int(BoardShim.get_timestamp_channel(board_id)),
        int(BoardShim.get_package_num_channel(board_id)),
        int(BoardShim.get_num_rows(board_id)),
    )


class CytonRadioLinkEmulator:
    """A stopped-state Cyton+Daisy firmware model behind the radio link.

    Speaks the ``config_board_raw`` protocol the stopped-command layer uses
    (``eeg.cyton_command_response``) plus ``config_board`` for the channel
    configuration path, so the physical lifecycle in ``eeg.board`` runs
    against it unchanged. Time comes from an injectable ``clock`` so tests
    never wait for the banner.

    Fault modes (all off by default; with none set the link is healthy)

    * ``inject_lock_after_stop(stuck_bytes)`` -- the next ``stop_stream``
      leaves a page stuck in the radio: replies are withheld and accumulate
      until they exceed the 496-byte buffer, which fires the overflow handler.
    * ``burst_recovers = False`` -- the overflow handler never fires: withheld
      bytes are dropped and the link stays silent (the fail-closed case).
    * ``banner_firmware`` -- the firmware version the reset banner reports.
    * ``inject_lock_at_j(executes=...)`` -- the radio locks at the close
      command `j`. With ``executes=True`` the board closes the file and its
      statistics reply is lost behind the lock; with ``executes=False`` the
      `j` never reaches the firmware. A re-sent `j` after the radio reset then
      behaves as on the real board: it replies if a file is open, else silent.
    * ``drop_link`` -- the radio link drops (a dropout). Nothing the
      PC sends reaches the board and nothing comes back; the stream delivers
      no samples. The board keeps running unchanged: its mode, its registers
      and an open SD file (no `j` reaches it). ``prepare_session`` brings
      the link back.
    * ``power_cycle`` --: a person switches the board off and on: no
      open SD file, default mode, power-on registers, the file counter kept
      (UNVERIFIED against the real firmware; see the method).

    Host session: ``is_prepared`` / ``release_session`` are the
    BoardShim calls ``BrainFlowManager._safe_release`` makes (EEG Off); the
    release is host side only, so an open SD file stays open.
    ``prepare_session`` is a new session on the same board (EEG Real)
    modelled on BrainFlow 5.22.2 ``OpenBCISerialBoard::prepare_session`` (the
    pinned pip package; upstream source read at tag 5.22.2) the port opens
    ``set_port_settings`` sends ``v``; ``status_check`` reads up to 500
    bytes for three consecutive ``$`` (more than 5 empty reads in a row, or no
    ``$$$``, is BOARD_NOT_READY_ERROR); then ``d`` is sent, and a reply starting
    with ``Failure`` is "dongle inserted but the Cyton is off"
    (BOARD_NOT_READY_ERROR, the serial object is deleted). Here:

    * ``v`` (unless ``soft_reset_on_prepare`` is False) is the existing
      soft-reset model (``_soft_reset``: defaults, stream stopped, an open SD
      file stays open, bench 13);
    * ``d`` (unless ``default_on_prepare`` is False) is ``_channels_to_default``:
      the channel settings (``CHnSET``, ``BIAS_SENSP/N``, ``LOFF_SENSP/N``,
      ``MISC1``) of both chips back to their power-on values; CONFIG1-4 and
      LOFF are not touched (UNVERIFIED in the firmware source);
    * ``board_reachable = False`` (dongle present, board off) ``v`` and ``d``
      are written and lost, the ``d`` reply is the dongle's ``Failure`` text,
      and prepare raises a ``RuntimeError`` naming BOARD_NOT_READY without
      preparing (UNVERIFIED: that the dongle answers ``v`` with a ``$$$``-ended
      ``Failure`` text, so the status check passes and the ``d`` check is the
      one that fails; if it is silent instead, the real board fails at the
      status check after ``v`` alone).

    The replies of ``v`` and ``d`` at prepare are consumed by BrainFlow, so
    nothing is queued for the next ``config_board_raw``. A wire ``d`` sent
    through ``config_board_raw`` applies ``_channels_to_default`` too and
    replies ``updating channel settings to default$$$`` (UNVERIFIED against
    the real firmware wire text).

    Contact-scan model (see ``CONTACT_TONE_HZ`` above)
    ``contact_kohm[ch - 1]`` (default 20 kOhm, ``set_contact(ch, kohm)``) is the
    electrode contact of channel ``ch``. ``get_board_data`` returns a
    BrainFlow-shaped ``(32, count)`` frame: a running sample index in the
    package row, timestamps at 125 SPS ending at ``clock`` in the timestamp
    row, and, on every channel whose ``LOFF_SENSP`` or ``LOFF_SENSN`` bit is set
    in ``registers`` at read time (the ``z`` commands), the lead-off tone for
    that channel's contact. Every other EEG row is 0, as before. ``V`` answers
    ``<banner_firmware>$$$`` so the real firmware-identity query can run
    (UNVERIFIED against the real firmware wire text; the parser needs only one
    ``vX.Y.Z`` in the reply).

    Synthetic-ness lives in ``metadata``; the wire text is firmware-faithful.
    """

    board_id = 2
    metadata = {
        "synthetic": True,
        "model": "cyton_radio_link_emulator.v1",
        "source": "D-74; hardware session 13 benches 9-13",
    }

    def __init__(self, *, clock=None, first_file_index: int = 0x33) -> None:
        self.clock = clock or time.monotonic
        self.registers = CytonRegisterModel()
        self.board_mode = "default"
        self.streaming = False
        self.sd_open_file: Optional[str] = None
        self.sd_files: list[dict] = []
        self._next_file_index = int(first_file_index)
        self.calls: list[str] = []
        self.count = 0
        # radio state
        self.locked = False
        self.stuck_bytes = 0
        self._lock_after_next_stop: Optional[int] = None
        self._lock_stops_remaining = 0
        self._lock_at_next_j: Optional[bool] = None
        self._lock_at_j_stuck_bytes = 33
        self.burst_recovers = True
        self.banner_firmware = CYTON_STOCK_FIRMWARE
        self.overflow_count = 0
        self.soft_reset_count = 0
        self._pending: list[tuple[float, bytes]] = []
        self.dropped_bytes = 0
        self._stray_after_query: Optional[tuple[bool, bool]] = None
        self.sd_close_reply_delay_s = 0.0
        # host session and link
        self.prepared = True
        self.link_dropped = False
        self.soft_reset_on_prepare = True
        self.default_on_prepare = True
        self.board_reachable = True
        self.prepare_count = 0
        self.prepare_attempts = 0
        self.channel_default_count = 0
        self.release_count = 0
        self.power_cycle_count = 0
        # contact-scan model
        self.contact_kohm: list[float] = [DEFAULT_CONTACT_KOHM] * 16
        self._sample_index = 0

    # contact-scan model -----------------------------------
    def set_contact(self, channel: int, kohm: float) -> None:
        """Set the electrode contact of ``channel`` (1-16) to ``kohm``."""

        number = int(channel)
        value = float(kohm)
        if number not in range(1, 17):
            raise ValueError("Cyton+Daisy channels are 1-16")
        if not math.isfinite(value) or value < 0:
            raise ValueError("contact must be a finite, non-negative kOhm value")
        self.contact_kohm[number - 1] = value

    def lead_off_channels(self) -> list[int]:
        """Channels (1-16) whose LOFF_SENSP or LOFF_SENSN bit is set now."""

        active = []
        for number in range(1, 17):
            chip = "board" if number <= 8 else "daisy"
            bit = 1 << ((number - 1) % 8)
            registers = self.registers.ads[chip]
            if (registers["LOFF_SENSP"] | registers["LOFF_SENSN"]) & bit:
                active.append(number)
        return active

    def _frame(self, count: int) -> np.ndarray:
        eeg_rows, timestamp_row, package_row, num_rows = _cyton_daisy_rows()
        frame = np.zeros((max(32, num_rows), count), dtype=np.float64)
        if count <= 0:
            return frame
        index = self._sample_index + np.arange(count, dtype=np.float64)
        self._sample_index += count
        frame[package_row] = np.mod(index, 256)
        period = 1.0 / CONTACT_SAMPLE_RATE_HZ
        frame[timestamp_row] = float(self.clock()) - period * (count - 1 - np.arange(count))
        phase = 2.0 * math.pi * CONTACT_TONE_HZ * index / CONTACT_SAMPLE_RATE_HZ + CONTACT_TONE_PHASE_RAD
        tone = np.sin(phase)
        for number in self.lead_off_channels():
            frame[eeg_rows[number - 1]] = contact_tone_amplitude_uv(self.contact_kohm[number - 1]) * tone
        return frame

    # host session and link -------------------------------------
    def is_prepared(self) -> bool:
        return bool(self.prepared)

    def release_session(self) -> None:
        """Host side only: the serial session closes; nothing reaches the board."""

        self.prepared = False
        self.release_count += 1

    def drop_link(self) -> None:
        """The link drops: commands are lost both ways and the stream goes silent.

        The board state is kept as it is (mode, registers, an open SD file).
        """

        self.link_dropped = True
        self._pending.clear()
        self.count = 0

    def power_cycle(self) -> None:
        """a person switches the Cyton off and on (the dongle and the host
        session are not touched).

        Modelled: no SD file is open afterwards (the file that was open stays on the
        card as written so far, marked ``closed: False`` and ``ended_by_power_cycle``:
        no `j` ever closed it); board mode ``default``; the stream stopped; the
        power-on register defaults; the radio lock and any pending or stuck bytes
        cleared; the link back (the board's radio rejoins the dongle). Kept: the SD
        file counter (the next open continues the OBCI_XX count), the electrode
        contacts (physical), the banner firmware, and the host session state
        (``prepared``).

        UNVERIFIED against the real firmware: whether the real Cyton continues its
        OBCI_XX counter after a power cycle or restarts it, what happens to a file
        left open (how much of it is on the card), and whether the radio rejoins the
        dongle without a new host session.
        """

        if self.sd_open_file is not None and self.sd_files:
            self.sd_files[-1]["ended_by_power_cycle"] = True
        self.sd_open_file = None
        self.registers = CytonRegisterModel()
        self.board_mode = "default"
        self.streaming = False
        self.locked = False
        self.stuck_bytes = 0
        self._lock_after_next_stop = None
        self._lock_stops_remaining = 0
        self._lock_at_next_j = None
        self._pending.clear()
        self.count = 0
        self.link_dropped = False
        self.power_cycle_count += 1

    def prepare_session(self) -> None:
        """A new host session on the same board, as BrainFlow 5.22.2 prepares a
        Cyton: ``v``, the ``$$$`` status check, then ``d`` (see the class
        docstring). With ``board_reachable`` False it raises BOARD_NOT_READY."""

        self.prepare_attempts += 1
        if not self.board_reachable:
            # Dongle present, board off: both writes are lost; the `d` reply
            # starts with "Failure" (UNVERIFIED wire text), so BrainFlow returns
            # BOARD_NOT_READY_ERROR and deletes the serial object.
            self.calls.extend(["v", "d"])
            self.prepared = False
            raise RuntimeError(
                "BOARD_NOT_READY_ERROR:7 unable to prepare streaming session "
                "(emulator: dongle present, board off)"
            )
        self.prepared = True
        self.link_dropped = False
        self.prepare_count += 1
        self._pending.clear()
        self.count = 0
        if self.soft_reset_on_prepare:
            self.calls.append("v")
            self._soft_reset()
        if self.default_on_prepare:
            self.calls.append("d")
            self._channels_to_default()

    # -- fault injection -------------------------------------------------
    def inject_lock_after_stop(self, stuck_bytes: int = 33, *, after_stops: int = 1) -> None:
        """The ``after_stops``-th next ``stop_stream`` leaves ``stuck_bytes``
        stuck in the radio page (the lock)."""

        self._lock_after_next_stop = max(1, int(stuck_bytes))
        self._lock_stops_remaining = max(1, int(after_stops))

    def inject_lock_at_j(self, *, executes: bool = True, stuck_bytes: int = 33) -> None:
        """the next `j` locks the radio (replies withheld behind a stuck page).

        ``executes`` says whether the firmware processed that `j` (file closed,
        statistics reply lost) or never saw it.
        """

        self._lock_at_next_j = bool(executes)
        self._lock_at_j_stuck_bytes = max(1, int(stuck_bytes))

    # -- stream ------------------------------------------------------------
    def inject_stray_reply_after_query(self, *, persist: bool = False, flip_registers: bool = True) -> None:
        """plan C1: the next ``?`` reply (every one with ``persist``) carries the
        stray test-signal replies after the dump; with ``flip_registers`` the
        registers then read as after a lone ``0`` (CHnSET 0x69, CONFIG2 0xD0)."""

        self._stray_after_query = (bool(persist), bool(flip_registers))

    def start_stream(self, buffer_size: int = 45000) -> None:
        self.calls.append("b")
        if self.link_dropped:
            return  # the `b` never reaches the board
        self.streaming = True
        self.count = 625
        if self.sd_open_file is not None:
            self.sd_files[-1]["segments"] += 1

    def stop_stream(self) -> None:
        self.calls.append("s")
        if self.link_dropped:
            return  # the `s` never reaches the board: it keeps its state
        self.streaming = False
        if self._lock_after_next_stop is not None:
            self._lock_stops_remaining -= 1
            if self._lock_stops_remaining > 0:
                return
            self.locked = True
            self.stuck_bytes = self._lock_after_next_stop
            self._lock_after_next_stop = None

    def get_board_data_count(self) -> int:
        return self.count

    def get_board_data(self, *_args) -> np.ndarray:
        if self.link_dropped:
            self.count = 0
        count, self.count = self.count, 0
        return self._frame(count)

    # -- firmware ----------------------------------------------------------
    def _soft_reset(self) -> None:
        """Firmware `v`: defaults for channels, lead-off and board mode; SD stays open."""

        self.soft_reset_count += 1
        self.registers = CytonRegisterModel()
        self.board_mode = "default"
        self.streaming = False

    def _channels_to_default(self) -> None:
        """Firmware `d`: every channel's settings back to the power-on defaults.

        Only ``CHnSET``, ``BIAS_SENSP/N``, ``LOFF_SENSP/N`` and ``MISC1`` (the
        registers the ``x``/``z`` commands write), on both chips. CONFIG1-4 and
        LOFF are left as they are (UNVERIFIED in the firmware source); board
        mode, the stream and an open SD file are not touched.
        """

        self.channel_default_count += 1
        defaults = CytonRegisterModel()
        names = [f"CH{index}SET" for index in range(1, 9)]
        names += ["BIAS_SENSP", "BIAS_SENSN", "LOFF_SENSP", "LOFF_SENSN", "MISC1"]
        for chip in ("board", "daisy"):
            for name in names:
                self.registers.ads[chip][name] = defaults.ads[chip][name]

    def _open_sd(self) -> str:
        name = f"OBCI_{self._next_file_index:02X}.TXT"
        self._next_file_index += 1
        self.sd_open_file = name
        self.sd_files.append({"name": name, "closed": False, "segments": 0})
        return f"Corresponding SD file {name}\r\n$$$"

    def _close_sd(self) -> str:
        if self.sd_open_file is None:
            return ""  # firmware: nothing printed with no open file
        self.sd_files[-1]["closed"] = True
        self.sd_open_file = None
        return "" if self.streaming else EMULATOR_SD_CLOSE_STATISTICS_REPLY

    def _replies_for(self, token: str) -> list[str]:
        if token == "":
            return []
        if len(token) >= 2 and len(token) % 2 == 0 and set(token) == {"/"}:
            return [f"Success: {self.board_mode}$$$" for _ in range(len(token) // 2)]
        if len(token) == 2 and token[0] == "/" and token[1] in _BOARD_MODE_DIGITS:
            self.board_mode = _BOARD_MODE_DIGITS[token[1]]
            return [f"Success: {self.board_mode}$$$"]
        if token == REGISTER_QUERY_COMMAND:
            if self.streaming:
                return []
            reply = self.registers.dump()
            if self._stray_after_query is not None:
                # plan C1: a stray test-signal command lands right after the dump
                # (2 Dec 03:41:15): its replies trail the dump in the same read,
                # and the registers flip after the dump was printed.
                persist, flip = self._stray_after_query
                if not persist:
                    self._stray_after_query = None
                reply += STRAY_TEST_SIGNAL_TRAILING_REPLY
                if flip:
                    self.registers.apply_all_inputs_shorted_test_signal()
            return [reply]
        if token == "0":
            # UNVERIFIED firmware wire text and effect (plan C1, board.md): all
            # inputs shorted, internal test signal on.
            self.registers.apply_all_inputs_shorted_test_signal()
            return ["Success: Configured internal test signal.$$$"]
        if token == "V":
            # UNVERIFIED wire text: the firmware version and the end marker.
            return [f"{self.banner_firmware}$$$"]
        if token == "j":
            if self._lock_at_next_j is not None:
                executes, self._lock_at_next_j = self._lock_at_next_j, None
                if executes:
                    self._close_sd()  # processed; its reply is lost behind the lock
                self.locked = True
                self.stuck_bytes = self._lock_at_j_stuck_bytes
                return []
            reply = self._close_sd()
            return [reply] if reply else []
        if token in _SD_PRESET_COMMANDS:
            return [self._open_sd()]
        if token == "d":
            self._channels_to_default()
            # UNVERIFIED against the real firmware wire text.
            return [CHANNEL_DEFAULT_REPLY]
        channel = self.registers.apply(token)
        if channel is not None:
            frame = "Channel set" if token.startswith("x") else "Lead off set"
            return [f"Success: {frame} for {channel}$$$"]
        return []

    # -- radio -------------------------------------------------------------
    def _transmit(self, replies: list[str]) -> None:
        """Pass one write's replies through the radio's outgoing buffer.

        A single reply on a healthy link always goes out. A write that makes
        the board answer several times at once (the `//` burst) fills the
        buffer; while locked every reply is withheld behind the stuck page.
        Either way, more than 496 bytes fires the overflow handler.
        """

        now = self.clock()
        burst = len(replies) > 1
        backlog = self.stuck_bytes if self.locked else 0
        queued_before = len(self._pending)
        for index, reply in enumerate(replies):
            data = reply.encode("ascii")
            if not self.locked and not burst:
                self._pending.append((now, data))
                continue
            if backlog + len(data) <= RADIO_OUTGOING_BUFFER_BYTES:
                backlog += len(data)
                if self.locked:
                    self.stuck_bytes = backlog
                else:
                    self._pending.append((now, data))
                continue
            if not self.burst_recovers:
                self.dropped_bytes += len(data)
                continue
            # Overflow handler: clear its buffers (this write's queued replies
            # and any stuck page), report, soft-reset the board. Bench 13: the
            # PC saw only the report, the cut-off reply and the 3 replies to
            # the queries after the overflow, then the banner.
            self.overflow_count += 1
            self.locked = False
            self.stuck_bytes = 0
            del self._pending[queued_before:]
            self._pending.append(
                (now, (RADIO_OVERFLOW_TEXT + RADIO_OVERFLOW_FRAGMENT).encode("ascii"))
            )
            for later in replies[index + 1:]:
                self._pending.append((now, later.encode("ascii")))
            self._soft_reset()
            self._pending.append(
                (now + RADIO_RESET_BANNER_DELAY_S,
                 cyton_reset_banner(self.banner_firmware).encode("ascii"))
            )
            return

    def _deliver(self) -> bytes:
        now = self.clock()
        ready = [data for at, data in self._pending if at <= now]
        self._pending = [(at, data) for at, data in self._pending if at > now]
        return b"".join(ready)

    def config_board_raw(self, command: str):
        token = str(command)
        self.calls.append(token)
        if self.link_dropped:
            return 0, b"", 0  # lost both ways: nothing applied, nothing back
        if not self.streaming:
            replies = self._replies_for(token)
            if token == "j" and self.sd_close_reply_delay_s > 0 and replies and not self.locked:
                # plan C5: the close reply starts late (about 1.0 s on 2 Dec); it
                # is delivered to the first read at or after the delay.
                at = self.clock() + float(self.sd_close_reply_delay_s)
                self._pending.extend((at, reply.encode("ascii")) for reply in replies)
            else:
                self._transmit(replies)
        raw = self._deliver()
        return 0, raw, len(raw)

    def config_board(self, command: str) -> str:
        _code, raw, _length = self.config_board_raw(command)
        return raw.decode("ascii", "replace")
