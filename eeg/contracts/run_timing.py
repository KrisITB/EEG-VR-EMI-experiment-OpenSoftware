"""Authoritative Experiment 1 Run duration constants (Foundation Gate).

Follows the same convention as ``eeg/contracts/scientific_design.py``: one
frozen dataclass instance is the single declaration of a fixed Run-level
quantity, ``validate()`` enforces the derivation relation between its fields
rather than trusting a typed numeral, and every consuming module imports the
singleton (or the resolved values from :func:`resolve_run_timing`) instead of
repeating a duration literal.

Before this module, ``MASTER_BASELINE_DURATION_S`` (protocol_execution.py),
``DEFAULT_BLOCK_DURATION_S`` / ``ALIASING_DEFAULT_BLOCK_DURATION_S``
(protocol_execution.py and aliasing_sequence.py) and
``ALIASING_REFRESH_STABILIZATION_S`` (aliasing_sequence.py) were independent
literals with no recorded relationship to one another. This module makes that
relationship explicit and adds the "drill timing" mode: a design-authority
scaling used for rehearsal/drill Runs, where the condition (per-epoch block)
and transition (inter-epoch refresh-stabilization) durations are collapsed to
short fixed values, and the baseline duration is scaled *proportionally to
the condition ratio* -- baseline is, structurally, a held single-condition
period like a stimulus block, not a transition -- rather than being given its
own independent drill literal. ``validate()`` pins that relationship so the
two numbers cannot drift apart silently.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass


RUN_TIMING_SCHEMA_VERSION = "experiment1_run_timing.v1"


@dataclass(frozen=True)
class RunTimingDesign:
    schema_version: str = RUN_TIMING_SCHEMA_VERSION
    # Real-timing (drill timing off) durations -- unchanged from the prior
    # per-module literals; see tests/test_run_timing_design_authority.py for
    # the snapshot proof that these numbers did not move.
    master_baseline_duration_s: float = 60.0
    condition_duration_s: float = 10.0
    transition_duration_s: float = 2.0
    # Drill-timing durations. condition_duration_s and transition_duration_s
    # each have their own explicit drill target; master_baseline_duration_s does not get an independent
    # target -- it is derived below from the condition ratio.
    drill_condition_duration_s: float = 1.0
    drill_transition_duration_s: float = 0.5
    drill_master_baseline_duration_s: float = 6.0

    @property
    def drill_condition_scale(self) -> float:
        """Ratio applied to the condition (per-epoch block) duration under drill timing."""
        return self.drill_condition_duration_s / self.condition_duration_s

    @property
    def drill_transition_scale(self) -> float:
        """Ratio applied to the transition (inter-epoch stabilization) duration under drill timing."""
        return self.drill_transition_duration_s / self.transition_duration_s

    def validate(self) -> None:
        for field_name in (
            "master_baseline_duration_s",
            "condition_duration_s",
            "transition_duration_s",
            "drill_condition_duration_s",
            "drill_transition_duration_s",
            "drill_master_baseline_duration_s",
        ):
            value = getattr(self, field_name)
            if not (float(value) > 0.0):
                raise ValueError(f"{field_name} must be positive")
        if self.drill_condition_duration_s >= self.condition_duration_s:
            raise ValueError("drill_condition_duration_s must be shorter than the real duration")
        if self.drill_transition_duration_s >= self.transition_duration_s:
            raise ValueError("drill_transition_duration_s must be shorter than the real duration")
        expected_drill_baseline = round(
            self.master_baseline_duration_s * self.drill_condition_scale, 6
        )
        if round(self.drill_master_baseline_duration_s, 6) != expected_drill_baseline:
            raise ValueError(
                "drill_master_baseline_duration_s must equal "
                "master_baseline_duration_s * drill_condition_scale "
                f"({expected_drill_baseline}), got {self.drill_master_baseline_duration_s}"
            )

    def to_dict(self) -> dict:
        return asdict(self)


# The one accessor for Experiment 1's Run-level duration facts. Every module
# that reads a baseline, condition (block) or transition (refresh-
# stabilization) duration reads it from here -- via the module-level
# constants derived below, or via :func:`resolve_run_timing` when it needs
# the value that applies for a given ``drill_timing`` flag -- instead of
# re-typing the number.
EXPERIMENT1_RUN_TIMING = RunTimingDesign()
EXPERIMENT1_RUN_TIMING.validate()


@dataclass(frozen=True)
class ResolvedRunTiming:
    """The Run durations that actually apply for one Run, given its drill-timing flag."""

    master_baseline_duration_s: float
    condition_duration_s: float
    transition_duration_s: float
    drill_timing: bool

    def to_dict(self) -> dict:
        return asdict(self)


def resolve_run_timing(drill_timing: bool = False, *, design: RunTimingDesign = EXPERIMENT1_RUN_TIMING) -> ResolvedRunTiming:
    """Return the durations that apply for one Run, real or drill-scaled.

    ``drill_timing=False`` (the default, and what every Run uses today)
    returns exactly ``design``'s real-timing fields, unchanged. ``drill_timing
    =True`` returns the design's drill fields.
    """
    if drill_timing:
        return ResolvedRunTiming(
            master_baseline_duration_s=design.drill_master_baseline_duration_s,
            condition_duration_s=design.drill_condition_duration_s,
            transition_duration_s=design.drill_transition_duration_s,
            drill_timing=True,
        )
    return ResolvedRunTiming(
        master_baseline_duration_s=design.master_baseline_duration_s,
        condition_duration_s=design.condition_duration_s,
        transition_duration_s=design.transition_duration_s,
        drill_timing=False,
    )
