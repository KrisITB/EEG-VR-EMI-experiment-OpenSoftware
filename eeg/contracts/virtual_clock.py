"""Virtual clock: one scale factor for BOTH the run schedule and the
acquisition sample clock, together (see
``docs/coordination/ARM_SEQUENCE_DESIGN_2026-09-11.md`` Sec.10).

The design requirement, quoted verbatim: "the virtual clock design
scales BOTH the run schedule AND the sample clock together, not one without
the other -- a drill/accelerated run compresses wall-clock timing and the
acquisition sample-rate clock in lockstep, never one alone."

This module is the single knob that requirement calls. A caller passes one
``clock_scale`` float and gets back a :class:`ResolvedVirtualClock` whose
``schedule_scale`` and ``sample_clock_scale`` are always numerically equal
-- there is no code path, here or in any caller, that can set one without
the other, because there is only one input parameter. ``__post_init__``
additionally guards the invariant so a hand-built instance cannot diverge
either.

This is a distinct, newer mechanism from the older ``drill_timing`` boolean
(``eeg/contracts/run_timing.py``), which shortens the condition, transition
and baseline durations to independent fixed literals with no effect at all
on the acquisition sample clock, and with no single uniform ratio across
those three literals (see that module's own docstring and ``validate``).
``drill_timing`` is kept only as a pre-existing smoke-test alias -- see
``eeg/protocol_start_service.py`` and ``eeg/protocol_execution.py`` -- and
is not extended further; new callers should request an explicit
``clock_scale`` instead.

Timestamps recorded to disk (run manifests, SD truth sidecars) stay in the
*virtual* timebase under a non-unity scale: this module only changes how
many nominal-rate samples the emulator synthesizes per wall-clock second
(see ``emulators/openbci.py::SyntheticOpenBCIBoard.apply_virtual_clock``);
it never changes the declared nominal sample rate that timestamp arithmetic
divides by, so ``frame_index / nominal_sample_rate_hz`` continues to name
the same virtual second it would at unity scale -- only wall-clock delivery
speeds up.
"""

from __future__ import annotations

from dataclasses import dataclass


VIRTUAL_CLOCK_SCHEMA_VERSION = "experiment1_virtual_clock.v1"

# The stated default for an accelerated/drill emulator run.
DEFAULT_VIRTUAL_CLOCK_SCALE = 10.0

# No acceleration: real timing, real sample-clock cadence.
UNITY_VIRTUAL_CLOCK_SCALE = 1.0


@dataclass(frozen=True)
class ResolvedVirtualClock:
    """The one resolved virtual-clock state for a Run.

    ``schedule_scale`` is the divisor applied to every wall-clock schedule
    duration (baseline, condition, transition); ``sample_clock_scale`` is
    the multiplier applied to the emulator's nominal sample-generation
    cadence. They are always numerically equal to ``clock_scale`` -- that
    equality *is* the "both, together, never one alone" contract, and
    ``__post_init__`` enforces it structurally rather than leaving it to
    caller discipline.
    """

    schema_version: str
    clock_scale: float
    schedule_scale: float
    sample_clock_scale: float

    def __post_init__(self) -> None:
        if not (float(self.clock_scale) > 0.0):
            raise ValueError("clock_scale must be positive")
        if (
            float(self.schedule_scale) != float(self.clock_scale)
            or float(self.sample_clock_scale) != float(self.clock_scale)
        ):
            raise ValueError(
                "schedule_scale and sample_clock_scale must both equal "
                "clock_scale -- D-23 scales the run schedule and the "
                "acquisition sample clock together, never one alone"
            )

    @property
    def is_unity(self) -> bool:
        """True when this clock applies no acceleration at all."""
        return float(self.clock_scale) == UNITY_VIRTUAL_CLOCK_SCALE

    def to_dict(self) -> dict:
        return {
            "schema_version": self.schema_version,
            "clock_scale": float(self.clock_scale),
            "schedule_scale": float(self.schedule_scale),
            "sample_clock_scale": float(self.sample_clock_scale),
        }


def resolve_virtual_clock(clock_scale: float | None = None) -> ResolvedVirtualClock:
    """Resolve one scale factor into the schedule + sample-clock pair.

    ``clock_scale=None`` (or ``1.0``) is unity: real timing, real sample
    cadence. Any other positive value scales the run schedule and the
    acquisition sample clock by exactly that same factor -- there is no
    parameter through which they could diverge.
    """
    scale = UNITY_VIRTUAL_CLOCK_SCALE if clock_scale is None else float(clock_scale)
    return ResolvedVirtualClock(
        schema_version=VIRTUAL_CLOCK_SCHEMA_VERSION,
        clock_scale=scale,
        schedule_scale=scale,
        sample_clock_scale=scale,
    )


def scaled_duration_s(real_duration_s: float, clock: ResolvedVirtualClock) -> float:
    """The wall-clock duration for a nominal (real-timebase) duration.

    Dividing by ``clock.schedule_scale`` is what "compresses wall-clock
    timing" means: at scale 10, a 60 s nominal baseline takes
    6 s of wall clock.
    """
    return float(real_duration_s) / float(clock.schedule_scale)


def non_unity_scale_requested(clock_scale: float | None) -> bool:
    """True when ``clock_scale`` names any acceleration at all (not unity/None).

    Used by the hardware guard (``eeg/protocol_start_service.py``): any
    non-unity scale is refused on hardware, exactly as ``drill_timing=True``
    already is -- this generalizes that refusal to the numeric knob.
    """
    if clock_scale is None:
        return False
    return float(clock_scale) != UNITY_VIRTUAL_CLOCK_SCALE
