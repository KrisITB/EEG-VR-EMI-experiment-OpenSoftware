"""Authoritative Experiment 1 design constants (Foundation Gate)."""

from __future__ import annotations

from dataclasses import asdict, dataclass


SCIENTIFIC_DESIGN_SCHEMA_VERSION = "experiment1_scientific_design.v1"

# The one declaration of the H1 refresh-rate condition set, in presentation
# order. Everything that needs these four rates -- sequence planning
# preregistration QC, the settling evaluator, the synthetic source, the sandbox
# route, the Quest control service and both emulators -- imports this name
# rather than repeating the literal.
# found nine independent copies; tests/test_refresh_rate_single_source.py
# is the forcing function that keeps them collapsed into this one.
#
# Order is load-bearing: eeg/aliasing_sequence.py permutes this tuple to build
# the counterbalanced epoch schedule.
REFRESH_RATES_HZ: tuple[int, ...] = (72, 80, 90, 120)


@dataclass(frozen=True)
class ScientificDesign:
    schema_version: str = SCIENTIFIC_DESIGN_SCHEMA_VERSION
    experiment_id: str = "experiment1.v1"
    condition_set_hz: tuple[int, ...] = REFRESH_RATES_HZ
    formal_run_count: int = 24
    reversal_pair_count: int = 12
    epochs_per_run: int = 96
    permutations_per_run: int = 24
    permutation_pairs_per_run: int = 12
    epochs_per_condition_per_run: int = 24
    experiment_epoch_count: int = 2304
    experiment_epochs_per_condition: int = 576

    def to_dict(self) -> dict:
        value = asdict(self)
        value["condition_set_hz"] = list(self.condition_set_hz)
        return value

    def validate(self) -> None:
        condition_count = len(self.condition_set_hz)
        if len(set(self.condition_set_hz)) != condition_count or condition_count != 4:
            raise ValueError("condition_set_hz must contain four distinct conditions")
        expected_permutations = 1
        for factor in range(2, condition_count + 1):
            expected_permutations *= factor
        checks = {
            "formal_run_count": self.reversal_pair_count * 2,
            "permutations_per_run": expected_permutations,
            "permutation_pairs_per_run": self.permutations_per_run // 2,
            "epochs_per_run": self.permutations_per_run * condition_count,
            "epochs_per_condition_per_run": self.permutations_per_run,
            "experiment_epoch_count": self.formal_run_count * self.epochs_per_run,
            "experiment_epochs_per_condition": self.formal_run_count * self.epochs_per_condition_per_run,
        }
        for field_name, expected in checks.items():
            if getattr(self, field_name) != expected:
                raise ValueError(f"{field_name} must be {expected}")


# The one accessor for Experiment 1's fixed scalar design facts.  Every module
# that needs a Run, epoch, permutation or pair count reads it as
# ``EXPERIMENT1_DESIGN.<field>`` rather than re-typing the number.
#
# Read the field by name, never by numeral.  ``24`` is simultaneously
# ``formal_run_count`` (24 accepted Runs), ``permutations_per_run`` (4! orderings
# of the four conditions within one Run) and ``epochs_per_condition_per_run``
# (24 epochs of each rate within one Run); ``12`` is both ``reversal_pair_count``
# (odd/even Run pairs across the study) and ``permutation_pairs_per_run`` (paired
# rows inside one Run).  They are equal today and mean different things, so a
# find-and-replace on the numeral would miswire sites silently.
#
# ``validate`` above does **not** protect you from that.  It enforces each
# field's own derivation relation -- pairs = permutations / 2, epochs =
# permutations * conditions, totals = runs * per-run -- and pins
# ``permutations_per_run`` to 4! for the four conditions.  It does not tie
# ``formal_run_count`` to ``permutations_per_run`` at all: a design with 26 Runs
# and 24 permutations/Run validates cleanly.  The numerals coincide today by
# arithmetic accident, not by constraint, and they may diverge.  That is exactly
# why the field name, not the numeral, is the load-bearing part of a read here.
# ``tests/test_run_count_single_source.py`` is the forcing function that keeps
# adopting sites reading this record instead of re-declaring it.
EXPERIMENT1_DESIGN = ScientificDesign()
EXPERIMENT1_DESIGN.validate()
