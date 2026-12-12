"""How long a physical Run's SD file must hold -- and what each preset really holds.

Why this exists. The stock SD presets are labelled
for 8 channels, but on Cyton+Daisy the firmware writes all 16 channels per
250 Hz line. And the old auto-pick (``recommended_sd_duration`` over
``estimate_protocol_duration_s``) counted only the 96 x 10 s epochs plus the
boundaries, not everything between SD open and SD close. A file that fills
makes the firmware call ``board.streamStop`` and close, i.e. the board stops
streaming in the middle of a Run.

Capacity here comes ONLY from the named real-board constants below. Nothing in
``emulators/`` (including the emulator's own SD writer) is evidence for it.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Mapping

from eeg.acquisition.compact_boundary import ADB_VERIFICATION_TIMEOUT_S
from eeg.aliasing_sequence import ALIASING_EPOCH_COUNT
from eeg.contracts.purpose import PHYSICAL_START_PROFILES, AcquisitionPurpose, PhysicalStartProfile
from eeg.contracts.run_timing import EXPERIMENT1_RUN_TIMING
from eeg.contracts.timing import FILTER_ISOLATION_GUARD_HOLD_S
from eeg.cyton_impedance_transaction import estimated_impedance_duration_s
from eeg.sd_card import SD_COMMANDS
from vr.refresh_state import policy_profile

# ---------------------------------------------------------------- real-board capacity

#: Blocks (512 B each) the firmware allocates per preset. Source: OpenBCI_Cyton_Library
#: tag v3.1.2, examples/DefaultBoard/SD_Card_Stuff.ino lines 2-9 (#define BLOCK_5MIN
#: 11000... BLOCK_24HR 3122000) and the ``switch(limit)`` at lines ~114-134 that maps
#: command characters A S F G H J K L to them (SD_COMMANDS in eeg/sd_card.py).
#: ALL EIGHT are read from that source (fetched); none is guessed.
FIRMWARE_BLOCKS: dict[str, int] = {
    "5min": 11_000,
    "15min": 33_000,
    "30min": 66_000,
    "1hr": 131_000,
    "2hr": 261_000,
    "4hr": 521_000,
    "12hr": 1_561_000,
    "24hr": 3_122_000,
}
BLOCK_BYTES = 512

#: Measured on the real session-5 file ``data/sd_dropzone/OBCI_16.TXT`` (command G, a
#: 210 s test): 67,072,000 B = exactly 131,000 blocks x 512 B; 52,538 data lines of
#: 130 B each (16 channels + 3 aux, newline-terminated), written at 250 lines/s.
#: 130 B x 250 /s = 32,500 B/s. (An 8-channel board would write far fewer bytes per
#: line, which is why the preset labels overstate Cyton+Daisy capacity.)
MEASURED_BYTES_PER_LINE = 130
SAMPLE_RATE_HZ = 250
MEASURED_BYTES_PER_SECOND = MEASURED_BYTES_PER_LINE * SAMPLE_RATE_HZ  # 32,500
#: Channels a Cyton+Daisy writes per line (the 130 B/line above is 16 channels + 3 aux).
CYTON_DAISY_CHANNELS = 16

#: Check (i) the preset must hold at least this multiple of the PLANNED span, which uses the
#: scheduler's planned impedance (rule).
SD_CAPACITY_MARGIN = 1.5
#: Check (ii) the preset must hold at least this multiple of the WORST-CASE span, which uses the
#: code's impedance bound (2 x 352 s). -10-21 (both checks must pass).
SD_WORST_CASE_MARGIN = 1.2

#: The scheduler's planned impedance sweep time: ``impedance_per_sweep_s = 16.0 * 5.25``
#: (eeg/protocol_execution/scheduler.py:476; pinned by a test).
PLANNED_IMPEDANCE_PER_SWEEP_S = 16.0 * 5.25


def capacity_s(preset: str) -> float:
    """Seconds of Cyton+Daisy recording the preset's file really holds."""

    return FIRMWARE_BLOCKS[preset] * BLOCK_BYTES / MEASURED_BYTES_PER_SECOND


def physical_sd_presets() -> dict[str, dict]:
    """What the operator panel shows for a physical Run, per purpose: the profile's
    SD preset and the real Cyton+Daisy capacity of that preset. Derived
    ``PHYSICAL_START_PROFILES`` and ``capacity_s`` -- the same table the validator
    uses -- so the front end never carries a second copy of the numbers."""

    out: dict[str, dict] = {}
    for purpose, profile in PHYSICAL_START_PROFILES.items():
        seconds = capacity_s(profile.sd_duration)
        out[purpose.value] = {
            "preset": profile.sd_duration,
            "channels": CYTON_DAISY_CHANNELS,
            "capacity_s": seconds,
            "capacity_min": int(seconds // 60),
        }
    return out


# ---------------------------------------------------------------- the planned span

#: RUN_START / RUN_END semantic frame, worst-case retry duration. Equals
#: ``calculate_frame_timing(...).maximum_retry_duration_s`` for a RUN_END frame under
#: ``DEFAULT_SEMANTIC_TRANSMISSION_TIMING`` (pinned by a test; the scheduler uses the
#: same call at eeg/protocol_execution/scheduler.py:486-497). Kept as a constant so this
#: module imports nothing from ``emulators/``.
SEMANTIC_FRAME_MAX_RETRY_S = 1.58

#: Operator-signed per-Run refresh settling (the wait after a boundary's evidence
#: completes). It is signed at runtime (``approved_refresh_stabilization_duration``,
#: eeg/investigator_validation.py:929) and cannot be derived from code; 2.5 s is the
#: figure plan with, and above the code default (2.0 s).
ASSUMED_APPROVED_REFRESH_SETTLING_S = 2.5

#: Not derivable from code (ADB command latency is unbounded by the conductor:
#: eeg/protocol_execution/conductor.py:988-995 awaits with no timeout). Conservative
#: allowance: the six ADB steps (screen-timeout, sleep pre/post, wake pre, immersive
#: launch, session-start screenshot) at the ADB verification timeout each (10 s; eeg/acquisition/compact_boundary.py ADB_VERIFICATION_TIMEOUT_S).
ADB_STEP_COUNT = 6
ADB_STEP_ALLOWANCE_S = ADB_VERIFICATION_TIMEOUT_S

#: SD open acknowledgement and the stopped-state close (``j`` + close delay): the delay is
#: EEG_SD_CLOSE_DELAY_S default 2.0 (eeg/app_runtime/protocol_bridge.py close_phase7a1_physical_sd);
#: command round trips are not derivable, so a 8 s flat allowance is added (flagged).
SD_OPEN_CLOSE_ALLOWANCE_S = 10.0


@dataclass(frozen=True)
class SpanTerm:
    name: str
    seconds: float
    source: str
    derived: bool = True  # False = conservative allowance, not derivable from code


@dataclass(frozen=True)
class PlannedSpan:
    terms: tuple[SpanTerm, ...]

    @property
    def total_s(self) -> float:
        return float(sum(term.seconds for term in self.terms))

    def to_dict(self) -> dict:
        return {
            "total_s": self.total_s,
            "terms": [
                {"name": t.name, "seconds": t.seconds, "source": t.source, "derived": t.derived}
                for t in self.terms
            ],
        }


def planned_physical_run_sd_span(
    *,
    epoch_count: int = ALIASING_EPOCH_COUNT,
    approved_refresh_settling_s: float = ASSUMED_APPROVED_REFRESH_SETTLING_S,
    planned_impedance: bool = False,
) -> PlannedSpan:
    """Planned seconds from SD open to SD close of one hardware Run at REAL timing
    (no drill/clock scaling), worst case where the code gives a range: every
    boundary is a changed-rate boundary, impedance uses the code's own
    conservative sweep estimate, immersive entry uses all three attempts.

    Purpose-independent on purpose: Main and technical validation run the same
    conductor flow, so one span bounds both rows of ``PHYSICAL_START_PROFILES``.
    """

    timing = EXPERIMENT1_RUN_TIMING
    refresh = policy_profile("experiment1_main_refresh_adherence").thresholds
    changed_boundary_s = float(refresh["real_changed_boundary_seconds"]) + float(approved_refresh_settling_s)
    impedance_per_sweep_s = (
        PLANNED_IMPEDANCE_PER_SWEEP_S if planned_impedance else float(estimated_impedance_duration_s(16))
    )
    return PlannedSpan(
        terms=(
            SpanTerm("stimulus_epochs", epoch_count * timing.condition_duration_s,
                     "eeg/contracts/run_timing.py condition_duration_s x epochs"),
            SpanTerm("filter_isolation_guards", epoch_count * FILTER_ISOLATION_GUARD_HOLD_S,
                     "eeg/protocol_execution/scheduler.py (after every epoch), eeg/contracts/timing.py FILTER_ISOLATION_GUARD_HOLD_S = 1.5 s + 50 ms (D-76 b)"),
            SpanTerm("refresh_boundaries", epoch_count * changed_boundary_s,
                     "(epochs-1) boundaries + 1 initial condition preparation, each changed-rate "
                     "real_changed_boundary_seconds (vr/refresh_state.py:114) + approved settling "
                     "(settling assumed, see ASSUMED_APPROVED_REFRESH_SETTLING_S)"),
            SpanTerm("final_post_epoch_audit", float(refresh["real_changed_boundary_seconds"]),
                     "eeg/protocol_execution/scheduler.py:463-468 (final audit allowance)"),
            SpanTerm("baselines", 2 * timing.master_baseline_duration_s,
                     "eeg/protocol_execution/conductor.py:527,739 (pre + post baseline); run_timing.py"),
            SpanTerm("vr_sleep_wake_settles", 3 * 3.0,
                     "MASTER_HARDWARE_SETTLE_S x3 (pre sleep, pre wake, post sleep): "
                     "eeg/protocol_execution/shared.py:43, conductor.py:524,707,738"),
            SpanTerm("immersive_entry", 3 * (8.0 + 3.0) + 2.0,
                     "3 attempts x (MASTER_IMMERSIVE_SETTLE_S 8 + PROBE_SETTLE_S 3) + FINAL_SETTLE_S 2: "
                     "eeg/protocol_execution/shared.py:44-46, conductor.py:1498-1657"),
            SpanTerm("impedance_sweeps", 2 * impedance_per_sweep_s,
                     "pre + post sweep x per-sweep time: worst case = eeg/cyton_impedance_transaction.py "
                     "estimated_impedance_duration_s(16)=352 (the code's bound); planned = "
                     "scheduler.py:476 16x5.25=84 (planned_impedance=True)"),
            SpanTerm("semantic_frames", 3 * SEMANTIC_FRAME_MAX_RETRY_S,
                     "RUN_START + RUN_END retry + RUN_END observation wait: conductor.py:508-512,744-750"),
            SpanTerm("adb_step_allowance", ADB_STEP_COUNT * ADB_STEP_ALLOWANCE_S,
                     "not derivable from code (conductor.py:988-995 has no timeout)", derived=False),
            SpanTerm("sd_open_close_allowance", SD_OPEN_CLOSE_ALLOWANCE_S,
                     "EEG_SD_CLOSE_DELAY_S 2.0 + command round trips (not derivable)", derived=False),
        )
    )


# ---------------------------------------------------------------- the validator


def validate_physical_sd_presets(
    profiles: Mapping[AcquisitionPurpose, PhysicalStartProfile] | None = None,
    *,
    margin: float = SD_CAPACITY_MARGIN,
    worst_case_margin: float = SD_WORST_CASE_MARGIN,
    blocks: Mapping[str, int] | None = None,
) -> None:
    """Every physical profile's SD preset must be a real stock preset whose
    Cyton+Daisy capacity satisfies BOTH: (i) >= ``margin`` x the planned span
    (scheduler's planned impedance), and (ii) >= ``worst_case_margin`` x the
    worst-case span (the code's impedance bound). Raises ``ValueError`` naming
    the purpose, preset and the failing check. ``blocks`` overrides the firmware
    table (tests only)."""

    profiles = PHYSICAL_START_PROFILES if profiles is None else profiles
    table = FIRMWARE_BLOCKS if blocks is None else blocks
    planned_s = planned_physical_run_sd_span(planned_impedance=True).total_s
    worst_s = planned_physical_run_sd_span().total_s
    for purpose, profile in profiles.items():
        preset = profile.sd_duration
        if preset not in table or preset not in SD_COMMANDS:
            raise ValueError(f"{purpose.value} physical profile names an unknown SD preset {preset!r}")
        have_s = table[preset] * BLOCK_BYTES / MEASURED_BYTES_PER_SECOND
        if have_s < margin * planned_s:
            raise ValueError(
                f"{purpose.value} physical profile SD preset {preset!r} holds {have_s:.0f} s on "
                f"Cyton+Daisy but a Run needs {margin * planned_s:.0f} s ({margin} x the planned span "
                f"{planned_s:.0f} s)"
            )
        if have_s < worst_case_margin * worst_s:
            raise ValueError(
                f"{purpose.value} physical profile SD preset {preset!r} holds {have_s:.0f} s on "
                f"Cyton+Daisy but a Run needs {worst_case_margin * worst_s:.0f} s ({worst_case_margin} x the "
                f"worst-case span {worst_s:.0f} s)"
            )
