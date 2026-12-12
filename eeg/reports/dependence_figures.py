"""Every number the results report quotes from the run-to-run dependence simulation.

The run-order rule is unchanged ("Keep rule, state sensitivity", the human researcher): these
figures only state how far the per-family false-positive rate moves when successive Runs are
correlated or drift. Same pattern as :mod:`eeg.reports.calibration_figures`: nothing is computed
from the record at report time; the numbers are literals generated from tracked records (the
declared display rates; synthetic data only) with ``python -m tools.final_rates.dependence_literals``,
and ``tests/test_run_dependence_figures_match_record.py`` fails if the module and a record, or a
record and the study's declared-rate record, drift apart. The report quotes the FOUR confirmatory
families (D-178): ``docs/calibration/four_family_calibration_c.v1.json``, its
``dependence_figures_four_families`` of basis ``designated`` (calibration C, the same campaigns).
The six-family figures of ``docs/calibration/run_dependence_simulation.v2.json`` are quoted only
for an output saved before D-178. While any field is ``None`` the report
says "pending" instead of a number.

Each quoted per-family figure is the HIGHEST rate over the between-channel correlations of 0, 0.5
and 0.9 (the across-Run drift figure also over its two sizes). The no-dependence figure is the
record's ``no_dependence_control`` (the calibration grid's 1x noise cells). The drift claim is
checked cell by cell, so the module also holds the drift and no-dependence rates at each correlation.

The report's two claims are decided from the numbers, never fixed text. "Raised" means above the
same family's no-dependence figure by more than ``TOLERANCE_STANDARD_ERRORS`` (2) Monte Carlo
standard errors of the difference of the two rates, ``sqrt(p1(1-p1)/n + p0(1-p0)/n)``. Serial
correlation "makes the test liberal" only if every family at both lag-1 values is raised in that
sense AND above the nominal 5% by more than 2 standard errors of its own rate. A linear drift "did
not raise the false-positive rate" only if, in every drift cell, no family is raised above its
no-dependence rate at the SAME between-channel correlation. That also covers the comparison of the
highest rates: when a family's highest drift rate is raised above its highest no-dependence rate, the
cell holding that highest drift rate is raised too (rates below 50%).
"""

from __future__ import annotations

from dataclasses import dataclass
from math import sqrt
from typing import Final

from .calibration_figures import FamilyRates, _list, _percent

DEPENDENCE_RECORD: Final[str] = "docs/calibration/four_family_calibration_c.v1.json"
SIX_FAMILY_DEPENDENCE_RECORD: Final[str] = "docs/calibration/run_dependence_simulation.v2.json"
NOMINAL_ALPHA: Final[float] = 0.05
TOLERANCE_STANDARD_ERRORS: Final[float] = 2.0

#: ``(per-family literal, highest literal)`` for the five quoted conditions.
CONDITION_FIELDS: Final[tuple[tuple[str, str], ...]] = (
    ("no_dependence_by_family", "no_dependence_highest"),
    ("lag_03_by_family", "lag_03_highest"),
    ("lag_05_by_family", "lag_05_highest"),
    ("across_run_drift_by_family", "across_run_drift_highest"),
    ("within_run_drift_by_family", "within_run_drift_highest"),
)

#: The record's two drift kinds and the report's words for them.
DRIFT_KINDS: Final[tuple[tuple[str, str], ...]] = (
    ("across_run_drift", "across Runs"),
    ("within_run_drift", "within a Run"),
)

#: ``(between-channel correlation, per-family rates)``.
CorrelationRates = tuple[tuple[float, FamilyRates], ...]
#: ``(drift kind, drift size, between-channel correlation, per-family rates)``, one per drift cell.
DriftCellRates = tuple[tuple[str, float, float, FamilyRates], ...]

#: The literals that must be filled in from the recorded simulation before the report is final.
DEPENDENCE_FIELDS: Final[tuple[str, ...]] = (
    "declared_display_rates_binding",
    *(name for pair in CONDITION_FIELDS for name in pair),
    "no_dependence_by_correlation",
    "drift_by_correlation",
)


@dataclass(frozen=True)
class DependenceFigures:
    """The dependence-simulation numbers the report quotes; ``None`` means pending."""

    #: Design, fixed before the run (``tools/run_dependence/spec.v2.json``).
    null_campaigns: int
    between_channel_correlations: tuple[float, ...]
    lag_correlations: tuple[float, ...]
    across_run_drift_run_sd: tuple[float, ...]
    within_run_drift_db_per_minute: float
    #: Where the numbers come from; empty while pending.
    source: str
    #: ``(key, value)`` rows of the declared-rate record the simulation ran at.
    declared_display_rates_binding: tuple[tuple[str, str], ...] | None
    no_dependence_by_family: FamilyRates | None
    no_dependence_highest: float | None
    lag_03_by_family: FamilyRates | None
    lag_03_highest: float | None
    lag_05_by_family: FamilyRates | None
    lag_05_highest: float | None
    across_run_drift_by_family: FamilyRates | None
    across_run_drift_highest: float | None
    within_run_drift_by_family: FamilyRates | None
    within_run_drift_highest: float | None
    #: The cells behind the drift claim, compared at the same correlation.
    no_dependence_by_correlation: CorrelationRates | None
    drift_by_correlation: DriftCellRates | None


#: The six-family simulation (an output saved before D-178 only): the block
#: ``tools.final_rates.dependence_literals --record <SIX_FAMILY_DEPENDENCE_RECORD>`` prints.
SIX_FAMILY_DEPENDENCE: Final[DependenceFigures] = DependenceFigures(
    null_campaigns=10000,
    between_channel_correlations=(0.0, 0.5, 0.9),
    lag_correlations=(0.3, 0.5),
    across_run_drift_run_sd=(0.5, 1.0),
    within_run_drift_db_per_minute=0.15,
    source='docs/calibration/run_dependence_simulation.v2.json',
    declared_display_rates_binding=(('record_digest', 'sha256:78fb834ce30ab846e4bc8c41723ea1bc8f772fea158b8619fcf5e0b61222c708'), ('record_id', 'experiment1_declared_display_rates.F'), ('status', 'final')),
    no_dependence_by_family=(('H1', 0.0429), ('H2a.1', 0.0442), ('H2a.2', 0.0455), ('H2a.3', 0.0422), ('H2b.2', 0.0444), ('H2b.3', 0.0428)),
    no_dependence_highest=0.0455,
    lag_03_by_family=(('H1', 0.1511), ('H2a.1', 0.1503), ('H2a.2', 0.1493), ('H2a.3', 0.147), ('H2b.2', 0.1472), ('H2b.3', 0.1396)),
    lag_03_highest=0.1511,
    lag_05_by_family=(('H1', 0.2668), ('H2a.1', 0.2686), ('H2a.2', 0.2585), ('H2a.3', 0.2577), ('H2b.2', 0.261), ('H2b.3', 0.2571)),
    lag_05_highest=0.2686,
    across_run_drift_by_family=(('H1', 0.0391), ('H2a.1', 0.0399), ('H2a.2', 0.0378), ('H2a.3', 0.0372), ('H2b.2', 0.0366), ('H2b.3', 0.037)),
    across_run_drift_highest=0.0399,
    within_run_drift_by_family=(('H1', 0.0455), ('H2a.1', 0.0448), ('H2a.2', 0.0428), ('H2a.3', 0.0438), ('H2b.2', 0.0424), ('H2b.3', 0.0449)),
    within_run_drift_highest=0.0455,
    no_dependence_by_correlation=((0.0, (('H1', 0.0429), ('H2a.1', 0.0442), ('H2a.2', 0.0455), ('H2a.3', 0.0422), ('H2b.2', 0.0444), ('H2b.3', 0.0428))), (0.5, (('H1', 0.0396), ('H2a.1', 0.0404), ('H2a.2', 0.0362), ('H2a.3', 0.0389), ('H2b.2', 0.0364), ('H2b.3', 0.041))), (0.9, (('H1', 0.0301), ('H2a.1', 0.0299), ('H2a.2', 0.0288), ('H2a.3', 0.0293), ('H2b.2', 0.0299), ('H2b.3', 0.0296)))),
    drift_by_correlation=(('across_run_drift', 0.5, 0.0, (('H1', 0.038), ('H2a.1', 0.0399), ('H2a.2', 0.0378), ('H2a.3', 0.0372), ('H2b.2', 0.0366), ('H2b.3', 0.037))), ('across_run_drift', 0.5, 0.5, (('H1', 0.0391), ('H2a.1', 0.0337), ('H2a.2', 0.0319), ('H2a.3', 0.033), ('H2b.2', 0.0363), ('H2b.3', 0.0293))), ('across_run_drift', 0.5, 0.9, (('H1', 0.0288), ('H2a.1', 0.0287), ('H2a.2', 0.0249), ('H2a.3', 0.0288), ('H2b.2', 0.0262), ('H2b.3', 0.0276))), ('across_run_drift', 1.0, 0.0, (('H1', 0.0287), ('H2a.1', 0.0293), ('H2a.2', 0.0278), ('H2a.3', 0.027), ('H2b.2', 0.0297), ('H2b.3', 0.0298))), ('across_run_drift', 1.0, 0.5, (('H1', 0.0259), ('H2a.1', 0.0234), ('H2a.2', 0.0244), ('H2a.3', 0.0272), ('H2b.2', 0.0242), ('H2b.3', 0.0256))), ('across_run_drift', 1.0, 0.9, (('H1', 0.018), ('H2a.1', 0.0194), ('H2a.2', 0.0202), ('H2a.3', 0.0191), ('H2b.2', 0.0213), ('H2b.3', 0.0175))), ('within_run_drift', 0.15, 0.0, (('H1', 0.0455), ('H2a.1', 0.0448), ('H2a.2', 0.0428), ('H2a.3', 0.0438), ('H2b.2', 0.0424), ('H2b.3', 0.0449))), ('within_run_drift', 0.15, 0.5, (('H1', 0.038), ('H2a.1', 0.0397), ('H2a.2', 0.0373), ('H2a.3', 0.038), ('H2b.2', 0.0382), ('H2b.3', 0.0402))), ('within_run_drift', 0.15, 0.9, (('H1', 0.0272), ('H2a.1', 0.032), ('H2a.2', 0.0318), ('H2a.3', 0.0311), ('H2b.2', 0.0279), ('H2b.3', 0.0305)))),
)


#: What the report quotes: the four confirmatory families (calibration C), printed by
#: ``python -m tools.final_rates.dependence_literals --record <DEPENDENCE_RECORD>``.
DEPENDENCE: Final[DependenceFigures] = DependenceFigures(
    null_campaigns=10000,
    between_channel_correlations=(0.0, 0.5, 0.9),
    lag_correlations=(0.3, 0.5),
    across_run_drift_run_sd=(0.5, 1.0),
    within_run_drift_db_per_minute=0.15,
    source='docs/calibration/four_family_calibration_c.v1.json',
    declared_display_rates_binding=(('record_digest', 'sha256:78fb834ce30ab846e4bc8c41723ea1bc8f772fea158b8619fcf5e0b61222c708'), ('record_id', 'experiment1_declared_display_rates.F'), ('status', 'final')),
    no_dependence_by_family=(('H1', 0.0429), ('H2a.1', 0.0442), ('H2a.2', 0.0455), ('H2b.2', 0.0444)),
    no_dependence_highest=0.0455,
    lag_03_by_family=(('H1', 0.1511), ('H2a.1', 0.1503), ('H2a.2', 0.1493), ('H2b.2', 0.1472)),
    lag_03_highest=0.1511,
    lag_05_by_family=(('H1', 0.2668), ('H2a.1', 0.2686), ('H2a.2', 0.2585), ('H2b.2', 0.261)),
    lag_05_highest=0.2686,
    across_run_drift_by_family=(('H1', 0.0391), ('H2a.1', 0.0399), ('H2a.2', 0.0378), ('H2b.2', 0.0366)),
    across_run_drift_highest=0.0399,
    within_run_drift_by_family=(('H1', 0.0455), ('H2a.1', 0.0448), ('H2a.2', 0.0428), ('H2b.2', 0.0424)),
    within_run_drift_highest=0.0455,
    no_dependence_by_correlation=((0.0, (('H1', 0.0429), ('H2a.1', 0.0442), ('H2a.2', 0.0455), ('H2b.2', 0.0444))), (0.5, (('H1', 0.0396), ('H2a.1', 0.0404), ('H2a.2', 0.0362), ('H2b.2', 0.0364))), (0.9, (('H1', 0.0301), ('H2a.1', 0.0299), ('H2a.2', 0.0288), ('H2b.2', 0.0299)))),
    drift_by_correlation=(('across_run_drift', 0.5, 0.0, (('H1', 0.038), ('H2a.1', 0.0399), ('H2a.2', 0.0378), ('H2b.2', 0.0366))), ('across_run_drift', 0.5, 0.5, (('H1', 0.0391), ('H2a.1', 0.0337), ('H2a.2', 0.0319), ('H2b.2', 0.0363))), ('across_run_drift', 0.5, 0.9, (('H1', 0.0288), ('H2a.1', 0.0287), ('H2a.2', 0.0249), ('H2b.2', 0.0262))), ('across_run_drift', 1.0, 0.0, (('H1', 0.0287), ('H2a.1', 0.0293), ('H2a.2', 0.0278), ('H2b.2', 0.0297))), ('across_run_drift', 1.0, 0.5, (('H1', 0.0259), ('H2a.1', 0.0234), ('H2a.2', 0.0244), ('H2b.2', 0.0242))), ('across_run_drift', 1.0, 0.9, (('H1', 0.018), ('H2a.1', 0.0194), ('H2a.2', 0.0202), ('H2b.2', 0.0213))), ('within_run_drift', 0.15, 0.0, (('H1', 0.0455), ('H2a.1', 0.0448), ('H2a.2', 0.0428), ('H2b.2', 0.0424))), ('within_run_drift', 0.15, 0.5, (('H1', 0.038), ('H2a.1', 0.0397), ('H2a.2', 0.0373), ('H2b.2', 0.0382))), ('within_run_drift', 0.15, 0.9, (('H1', 0.0272), ('H2a.1', 0.032), ('H2a.2', 0.0318), ('H2b.2', 0.0279)))),
)

def missing_fields(figures: DependenceFigures = DEPENDENCE) -> list[str]:
    return [name for name in DEPENDENCE_FIELDS if getattr(figures, name) is None]


def dependence_pending(figures: DependenceFigures = DEPENDENCE) -> bool:
    return bool(missing_fields(figures)) or not figures.source


def raised_above(rate: float, reference: float, campaigns: int) -> bool:
    """``rate`` exceeds ``reference`` by more than the tolerance (both simulated rates)."""

    se = sqrt((rate * (1.0 - rate) + reference * (1.0 - reference)) / campaigns)
    return rate - reference > TOLERANCE_STANDARD_ERRORS * se


def above_nominal(rate: float, campaigns: int) -> bool:
    return rate - NOMINAL_ALPHA > TOLERANCE_STANDARD_ERRORS * sqrt(rate * (1.0 - rate) / campaigns)


def serial_exceptions(figures: DependenceFigures) -> list[tuple[str, float]]:
    """``(family, lag-1)`` where serial correlation does NOT make the test liberal; empty = it does."""

    base = dict(figures.no_dependence_by_family)
    out = []
    for lag, rates in zip(figures.lag_correlations, (figures.lag_03_by_family, figures.lag_05_by_family)):
        for family, rate in rates:
            n = figures.null_campaigns
            if not (raised_above(rate, base[family], n) and above_nominal(rate, n)):
                out.append((family, lag))
    return out


def drift_exceptions(figures: DependenceFigures) -> list[tuple[str, str, float]]:
    """``(family, drift kind, between-channel correlation)`` where a linear drift DID raise the rate
    above the no-dependence rate at that same correlation; empty = it did not."""

    base = {rho: dict(rates) for rho, rates in figures.no_dependence_by_correlation}
    out: list[tuple[str, str, float]] = []
    for kind, words in DRIFT_KINDS:
        for cell_kind, _, rho, rates in figures.drift_by_correlation:
            if cell_kind != kind:
                continue
            for family, rate in rates:
                found = (family, words, rho)
                if raised_above(rate, base[rho][family], figures.null_campaigns) and found not in out:
                    out.append(found)
    return out


def _drift_names(exceptions: list[tuple[str, str, float]]) -> str:
    """Each raised family and drift kind once, with every correlation at which it was raised."""

    grouped: dict[tuple[str, str], list[float]] = {}
    for family, words, rho in exceptions:
        grouped.setdefault((family, words), []).append(rho)
    return _list([
        f"{family} (drift {words}, between-channel correlation{'s' if len(rhos) > 1 else ''} "
        f"{_list([f'{rho:g}' for rho in sorted(rhos)])})"
        for (family, words), rhos in grouped.items()
    ])


_TOLERANCE_WORDS: Final[str] = "by more than two Monte Carlo standard errors"


def _claims(figures: DependenceFigures) -> str:
    serial = serial_exceptions(figures)
    if not serial:
        first = "Positive serial correlation between Runs therefore makes the test liberal"
    else:
        first = (
            "The simulation does not show that positive serial correlation between Runs makes every "
            f"family's test liberal: it did not raise the rate above both the no-dependence value and 5% "
            f"{_TOLERANCE_WORDS} for "
            + _list([f"{family} at {lag:g}" for family, lag in serial])
        )
    drift = drift_exceptions(figures)
    if not drift:
        second = (
            "a linear drift did not raise the false-positive rate (at each between-channel correlation, "
            "no family's rate with a drift exceeded its rate with no dependence at that correlation "
            f"{_TOLERANCE_WORDS})"
        )
    else:
        second = (
            "a linear drift also raised the rate above the no-dependence value at the same between-channel "
            f"correlation {_TOLERANCE_WORDS} for {_drift_names(drift)}"
        )
    return f"{first}; {second}"


def run_order_dependence_sentence(figures: DependenceFigures = DEPENDENCE, *, six_family: bool = False) -> str:
    """The sentence next to the run-order calibration sentence (24 Runs); ends with a full stop.

    ``six_family``: the wording of an output saved before D-178 (with the six-family figures)."""

    correlations = _list([f"{value:g}" for value in figures.between_channel_correlations])
    if dependence_pending(figures):
        return (
            "The sensitivity of the per-family false-positive rate to dependence between Runs (serial "
            "correlation and drift) is measured by a further simulation at the declared display rates "
            f"({figures.null_campaigns:,} campaigns with no true effect per setting, at between-channel "
            f"correlations of {correlations}); those figures are pending and are not quoted here."
        )
    low, high = figures.lag_correlations
    counted = "" if six_family else " (over the four confirmatory families)"
    sizes = " or ".join(f"{value:g}" for value in figures.across_run_drift_run_sd)
    return (
        "In null simulations of the whole decision procedure at the declared display rates, under assumed "
        f"noise levels ({figures.null_campaigns:,} campaigns per setting, at between-channel correlations "
        f"of {correlations}), the highest per-family false-positive rate{counted} was "
        f"{_percent(figures.no_dependence_highest)} with no dependence between Runs, "
        f"{_percent(figures.lag_03_highest)} with Run noise drawn at a lag-1 correlation of {low:g} between "
        f"successive Runs and {_percent(figures.lag_05_highest)} at {high:g}; a linear drift across Runs of "
        f"{sizes} Run standard deviations gave at most {_percent(figures.across_run_drift_highest)}, and a "
        f"drift within each Run of {figures.within_run_drift_db_per_minute:g} dB per minute at most "
        f"{_percent(figures.within_run_drift_highest)}. {_claims(figures)}. These simulations are described in "
        "Appendix A, 'How the error rates and power were simulated'."
    )


def family_dependence_sentence(family_id: str, figures: DependenceFigures = DEPENDENCE) -> str:
    """The clause in one family's results-table note (24 Runs)."""

    low, high = figures.lag_correlations
    head = f"False-positive rate of family {family_id} in null simulations with dependence between Runs"
    if dependence_pending(figures):
        return (
            f"{head} (none, and a lag-1 correlation of {low:g} and {high:g}): pending, not quoted here."
        )
    return (
        f"{head}: {_percent(dict(figures.no_dependence_by_family)[family_id])} with no dependence, "
        f"{_percent(dict(figures.lag_03_by_family)[family_id])} at a lag-1 correlation of {low:g} and "
        f"{_percent(dict(figures.lag_05_by_family)[family_id])} at {high:g} (each the highest over the "
        "between-channel correlations simulated)."
    )


__all__ = [
    "CONDITION_FIELDS",
    "DEPENDENCE",
    "DEPENDENCE_FIELDS",
    "DEPENDENCE_RECORD",
    "DRIFT_KINDS",
    "DependenceFigures",
    "SIX_FAMILY_DEPENDENCE",
    "SIX_FAMILY_DEPENDENCE_RECORD",
    "above_nominal",
    "dependence_pending",
    "drift_exceptions",
    "family_dependence_sentence",
    "missing_fields",
    "raised_above",
    "run_order_dependence_sentence",
    "serial_exceptions",
]
