"""Every number the results report quotes from the null and power calibration (D-149).

The only home of calibration-derived numbers in :mod:`eeg.reports`. Nothing here is computed
at report time: the numbers are copied, with their source, from the tracked calibration records.
The false-positive figures the report quotes are those of the FOUR confirmatory families (D-178),
from ``docs/calibration/four_family_calibration_c.v1.json`` (calibration C; basis ``designated``;
the same campaigns as the grid below). The power figures, and the six-family false-positive
figures that only an output saved before D-178 quotes, come from the grid record
``docs/calibration/option_c_channel_level_calibration_grid.v2.json`` (the eight-test families:
four refresh rates on two regions, Holm over eight, simulated at the final declared display
rates, decision F). ``...grid.v1.json`` is the same grid at the nominal refresh rates, kept as
history (``NOMINAL_RATE_CALIBRATION``); the report does not quote it. The record is a grid of
nine cells, fixed before the run: equal between-channel correlations of 0, 0.5 and 0.9 (ruling 1
of pm242) x the assumed run-by-condition noise at 0.5, 1 and 2 times its standard deviation
(0.32 dB); 10,000 null campaigns and 2,000 power campaigns per cell. The noise levels are
ASSUMED, not estimated from data, and the report says so. The report states all nine
across-family rates, and quotes the HIGHEST false-positive rate (the study-wide one with its
interval, labelled "highest over cells") and the LOWEST power over the
nine cells (per family, effect on all electrodes; the Fp1/Fp2-only power is listed separately).

The literals below were generated from the records with ``tools.final_rates.calibration_literals``,
not typed; ``tests/test_d149_calibration_figures_match_record.py`` fails if the module and the
record drift apart. While any field is ``None`` the report says "pending" instead of a number.
"""

from __future__ import annotations

from dataclasses import dataclass, fields
from typing import Final

from ..contracts.family_roles import EXPLORATORY_FAMILY_IDS


@dataclass(frozen=True)
class GridCellRate:
    """One cell of the calibration grid: the across-family false-positive rate there."""

    run_condition_sd_multiplier: float
    between_channel_correlation: float
    rate: float
    interval: tuple[float, float]


#: ``(family id, rate)`` per family, in the record's family order.
FamilyRates = tuple[tuple[str, float], ...]


@dataclass(frozen=True)
class CalibrationFigures:
    """The calibration numbers the report quotes; ``None`` means pending (not yet calibrated)."""

    #: Design of the calibration (fixed before the run).
    tests_per_family: int
    null_campaigns: int
    power_campaigns: int
    between_channel_correlations: tuple[float, ...]
    #: Multiples of the assumed run-by-condition noise SD, and that SD in dB.
    run_condition_sd_multipliers: tuple[float, ...]
    run_condition_sd_reference_db: float
    #: Where the numbers come from (document); empty while pending.
    source: str
    #: True: the simulation's noise levels are assumed, not estimated from data.
    noise_levels_assumed: bool | None
    #: Chance of at least one false positive across the families counted (four confirmatory; six in
    #: the grid records), in each of the nine cells.
    across_family_rates_by_cell: tuple[GridCellRate, ...] | None
    #: The highest of the nine, as a fraction, with its 95% interval.
    across_family_false_positive_rate: float | None
    across_family_interval_highest: tuple[float, float] | None
    #: The highest per-family false-positive rate over the families counted and the nine cells, as a
    #: fraction, with its 95% interval and its family.
    per_family_false_positive_rate_highest: float | None
    per_family_false_positive_interval_highest: tuple[float, float] | None
    per_family_false_positive_family_highest: str | None
    #: Whether every per-family gate of the record passed (95% lower bound at or below 5%).
    calibration_gates_passed: bool | None
    #: Power per family, the lowest over the nine cells: at the modelled amplitude and at ten
    #: times it, with the interference on all electrodes, and (listed separately) on Fp1 and Fp2 only.
    power_lowest_modelled_all_electrodes: FamilyRates | None
    power_lowest_ten_times_all_electrodes: FamilyRates | None
    power_lowest_modelled_fp_pair_only: FamilyRates | None
    power_lowest_ten_times_fp_pair_only: FamilyRates | None
    #: Families whose power at ten times the modelled amplitude (all electrodes) stayed under 10%
    #: in every cell, and their highest power over the nine cells.
    families_at_chance_at_ten_times: tuple[str, ...] | None
    power_highest_ten_times_all_electrodes_at_chance: FamilyRates | None
    #: The single test of the 1st harmonic at 120 Hz on the live stream (folded to 5.527 Hz at the
    #: declared rate), interference on all electrodes: its lowest rejection rate over the nine
    #: cells, as ``((k, test region), rate)`` for amplitude multiples k = 1 and 10 and the
    #: whole-head and Fp1/Fp2 tests.
    live_120hz_first_harmonic_power_lowest: tuple[tuple[tuple[int, str], float], ...] | None


#: The numbers that must be filled in from the recorded calibration before the report is final.
CALIBRATION_FIELDS: Final[tuple[str, ...]] = (
    "noise_levels_assumed",
    "across_family_rates_by_cell",
    "across_family_false_positive_rate",
    "across_family_interval_highest",
    "per_family_false_positive_rate_highest",
    "per_family_false_positive_interval_highest",
    "per_family_false_positive_family_highest",
    "calibration_gates_passed",
    "power_lowest_modelled_all_electrodes",
    "power_lowest_ten_times_all_electrodes",
    "power_lowest_modelled_fp_pair_only",
    "power_lowest_ten_times_fp_pair_only",
    "families_at_chance_at_ten_times",
    "power_highest_ten_times_all_electrodes_at_chance",
    "live_120hz_first_harmonic_power_lowest",
)

#: History: the grid simulated at the NOMINAL refresh rates. Not quoted by the report.
NOMINAL_RATE_CALIBRATION_RECORD: Final[str] = "docs/calibration/option_c_channel_level_calibration_grid.v1.json"
#: The calibration of record: the same grid at the final declared display rates (decision F).
DECLARED_RATE_CALIBRATION_RECORD: Final[str] = "docs/calibration/option_c_channel_level_calibration_grid.v2.json"
#: The record the report names as the source of its power figures.
CALIBRATION_RECORD: Final[str] = DECLARED_RATE_CALIBRATION_RECORD
#: The record the report names as the source of its false-positive figures (calibration C: the four
#: confirmatory families of D-178, counted on the same campaigns as the grid record).
FOUR_FAMILY_CALIBRATION_RECORD: Final[str] = "docs/calibration/four_family_calibration_c.v1.json"

#: History only: the numbers of the nominal-rate record (generated from its JSON). Decision F
#: (pm256) builds the components at the declared display rates, so these are not quoted.
NOMINAL_RATE_CALIBRATION: Final[CalibrationFigures] = CalibrationFigures(
    tests_per_family=8,
    null_campaigns=10_000,
    power_campaigns=2_000,
    between_channel_correlations=(0.0, 0.5, 0.9),
    run_condition_sd_multipliers=(0.5, 1.0, 2.0),
    run_condition_sd_reference_db=0.32,
    source=NOMINAL_RATE_CALIBRATION_RECORD + " (D-149 calibration grid, nine cells)",
    noise_levels_assumed=True,
    across_family_rates_by_cell=(
        GridCellRate(0.5, 0.0, 0.2195, (0.21142014416067095, 0.22774352662779554)),
        GridCellRate(0.5, 0.5, 0.1942, (0.18648660662998118, 0.20209189320525364)),
        GridCellRate(0.5, 0.9, 0.1593, (0.1521773845019731, 0.1666216225565796)),
        GridCellRate(1.0, 0.0, 0.222, (0.21388643039480068, 0.23027577635870644)),
        GridCellRate(1.0, 0.5, 0.1936, (0.18589588498303622, 0.2014829668522009)),
        GridCellRate(1.0, 0.9, 0.1538, (0.14678086496465478, 0.16102138121167234)),
        GridCellRate(2.0, 0.0, 0.2063, (0.198405443017289, 0.21436596151896203)),
        GridCellRate(2.0, 0.5, 0.1763, (0.16887613646146452, 0.18391287245218407)),
        GridCellRate(2.0, 0.9, 0.1378, (0.13110039132848966, 0.14471129281822526)),
    ),
    across_family_false_positive_rate=0.222,
    across_family_interval_highest=(0.21388643039480068, 0.23027577635870644),
    per_family_false_positive_rate_highest=0.0489,
    per_family_false_positive_interval_highest=(0.044755067245831545, 0.0533100908591842),
    per_family_false_positive_family_highest='H2a.3',
    calibration_gates_passed=True,
    power_lowest_modelled_all_electrodes=(('H1', 1.0), ('H2a.1', 0.929), ('H2a.2', 0.0265), ('H2a.3', 0.0275), ('H2b.2', 0.059), ('H2b.3', 0.03)),
    power_lowest_ten_times_all_electrodes=(('H1', 1.0), ('H2a.1', 1.0), ('H2a.2', 0.839), ('H2a.3', 0.028), ('H2b.2', 1.0), ('H2b.3', 0.0405)),
    power_lowest_modelled_fp_pair_only=(('H1', 0.974), ('H2a.1', 0.229), ('H2a.2', 0.0265), ('H2a.3', 0.026), ('H2b.2', 0.051), ('H2b.3', 0.0305)),
    power_lowest_ten_times_fp_pair_only=(('H1', 1.0), ('H2a.1', 1.0), ('H2a.2', 0.203), ('H2a.3', 0.028), ('H2b.2', 1.0), ('H2b.3', 0.0305)),
    families_at_chance_at_ten_times=('H2a.3', 'H2b.3'),
    power_highest_ten_times_all_electrodes_at_chance=(('H2a.3', 0.05), ('H2b.3', 0.069)),
    live_120hz_first_harmonic_power_lowest=(
        ((1, "whole_head"), 0.005), ((1, "fp1_fp2"), 0.0075), ((10, "whole_head"), 0.1235), ((10, "fp1_fp2"), 0.06),
    ),
)

assert set(CALIBRATION_FIELDS) <= {item.name for item in fields(CalibrationFigures)}

#: The six-family grid at the final declared display rates: printed by
#: ``python -m tools.final_rates.calibration_literals --record <DECLARED_RATE_CALIBRATION_RECORD>``
#: and pasted unchanged.
DECLARED_RATE_CALIBRATION: Final[CalibrationFigures] = CalibrationFigures(
    tests_per_family=8,
    null_campaigns=10000,
    power_campaigns=2000,
    between_channel_correlations=(0.0, 0.5, 0.9),
    run_condition_sd_multipliers=(0.5, 1.0, 2.0),
    run_condition_sd_reference_db=0.32,
    source='docs/calibration/option_c_channel_level_calibration_grid.v2.json (D-149 calibration grid, nine cells)',
    noise_levels_assumed=True,
    across_family_rates_by_cell=(
        GridCellRate(0.5, 0.0, 0.2218, (0.2136891117282448, 0.23007321214045812)),
        GridCellRate(0.5, 0.5, 0.1945, (0.1867819781447225, 0.20239634569673076)),
        GridCellRate(0.5, 0.9, 0.1569, (0.1498221600491842, 0.16417826014944126)),
        GridCellRate(1.0, 0.0, 0.2214, (0.21329448259652906, 0.22966807550650192)),
        GridCellRate(1.0, 0.5, 0.1933, (0.18560053487599093, 0.20117849296549944)),
        GridCellRate(1.0, 0.9, 0.1535, (0.1464865989169553, 0.16071582400833467)),
        GridCellRate(2.0, 0.0, 0.2006, (0.19278939076349486, 0.2085853554104662)),
        GridCellRate(2.0, 0.5, 0.1722, (0.16484633139289384, 0.17974508711645484)),
        GridCellRate(2.0, 0.9, 0.1377, (0.13100248032509765, 0.14460926288857237)),
    ),
    across_family_false_positive_rate=0.2218,
    across_family_interval_highest=(0.2136891117282448, 0.23007321214045812),
    per_family_false_positive_rate_highest=0.0478,
    per_family_false_positive_interval_highest=(0.04370078368784691, 0.052165064984417586),
    per_family_false_positive_family_highest='H2a.3',
    calibration_gates_passed=True,
    power_lowest_modelled_all_electrodes=(('H1', 1.0), ('H2a.1', 0.9205), ('H2a.2', 0.0255), ('H2a.3', 0.023), ('H2b.2', 0.0675), ('H2b.3', 0.033)),
    power_lowest_ten_times_all_electrodes=(('H1', 1.0), ('H2a.1', 1.0), ('H2a.2', 0.8785), ('H2a.3', 0.0285), ('H2b.2', 1.0), ('H2b.3', 0.042)),
    power_lowest_modelled_fp_pair_only=(('H1', 0.97), ('H2a.1', 0.2285), ('H2a.2', 0.0295), ('H2a.3', 0.0275), ('H2b.2', 0.0505), ('H2b.3', 0.03)),
    power_lowest_ten_times_fp_pair_only=(('H1', 1.0), ('H2a.1', 1.0), ('H2a.2', 0.217), ('H2a.3', 0.0265), ('H2b.2', 1.0), ('H2b.3', 0.032)),
    families_at_chance_at_ten_times=('H2a.3', 'H2b.3'),
    power_highest_ten_times_all_electrodes_at_chance=(('H2a.3', 0.0485), ('H2b.3', 0.069)),
    live_120hz_first_harmonic_power_lowest=(((1, 'whole_head'), 0.005), ((1, 'fp1_fp2'), 0.0075), ((10, 'whole_head'), 0.171), ((10, 'fp1_fp2'), 0.071)),
)

#: The calibration of record since calibration C: the false-positive figures of the four
#: confirmatory families; the power figures of the grid record (the same campaigns). Printed by
#: ``python -m tools.final_rates.calibration_literals --record <DECLARED_RATE_CALIBRATION_RECORD>
#: --four-family-record <FOUR_FAMILY_CALIBRATION_RECORD>`` and pasted unchanged.
FOUR_FAMILY_CALIBRATION: Final[CalibrationFigures] = CalibrationFigures(
    tests_per_family=8,
    null_campaigns=10000,
    power_campaigns=2000,
    between_channel_correlations=(0.0, 0.5, 0.9),
    run_condition_sd_multipliers=(0.5, 1.0, 2.0),
    run_condition_sd_reference_db=0.32,
    source='docs/calibration/four_family_calibration_c.v1.json (calibration C, four confirmatory families); power figures: docs/calibration/option_c_channel_level_calibration_grid.v2.json (D-149 calibration grid, nine cells)',
    noise_levels_assumed=True,
    across_family_rates_by_cell=(
        GridCellRate(0.5, 0.0, 0.156, (0.1489391015300888, 0.16326184871171567)),
        GridCellRate(0.5, 0.5, 0.1342, (0.12757635761741487, 0.14103745363748274)),
        GridCellRate(0.5, 0.9, 0.1059, (0.09993440273135884, 0.11209619188594382)),
        GridCellRate(1.0, 0.0, 0.1533, (0.14629042678089427, 0.16051211398117965)),
        GridCellRate(1.0, 0.5, 0.1313, (0.12473871633104408, 0.13807680951334544)),
        GridCellRate(1.0, 0.9, 0.1042, (0.09827781230433921, 0.11035379490473687)),
        GridCellRate(2.0, 0.0, 0.1379, (0.13119830352833747, 0.14481332155250543)),
        GridCellRate(2.0, 0.5, 0.1156, (0.10939571914841563, 0.12202910855458753)),
        GridCellRate(2.0, 0.9, 0.0948, (0.08912711678979399, 0.10071010146768572)),
    ),
    across_family_false_positive_rate=0.156,
    across_family_interval_highest=(0.1489391015300888, 0.16326184871171567),
    per_family_false_positive_rate_highest=0.0469,
    per_family_false_positive_interval_highest=(0.042838641507346835, 0.05122777349902755),
    per_family_false_positive_family_highest='H2a.2',
    calibration_gates_passed=True,
    power_lowest_modelled_all_electrodes=(('H1', 1.0), ('H2a.1', 0.9205), ('H2a.2', 0.0255), ('H2a.3', 0.023), ('H2b.2', 0.0675), ('H2b.3', 0.033)),
    power_lowest_ten_times_all_electrodes=(('H1', 1.0), ('H2a.1', 1.0), ('H2a.2', 0.8785), ('H2a.3', 0.0285), ('H2b.2', 1.0), ('H2b.3', 0.042)),
    power_lowest_modelled_fp_pair_only=(('H1', 0.97), ('H2a.1', 0.2285), ('H2a.2', 0.0295), ('H2a.3', 0.0275), ('H2b.2', 0.0505), ('H2b.3', 0.03)),
    power_lowest_ten_times_fp_pair_only=(('H1', 1.0), ('H2a.1', 1.0), ('H2a.2', 0.217), ('H2a.3', 0.0265), ('H2b.2', 1.0), ('H2b.3', 0.032)),
    families_at_chance_at_ten_times=('H2a.3', 'H2b.3'),
    power_highest_ten_times_all_electrodes_at_chance=(('H2a.3', 0.0485), ('H2b.3', 0.069)),
    live_120hz_first_harmonic_power_lowest=(((1, 'whole_head'), 0.005), ((1, 'fp1_fp2'), 0.0075), ((10, 'whole_head'), 0.171), ((10, 'fp1_fp2'), 0.071)),
)

#: What the report quotes. A figure set with a ``None`` field or no source prints "pending".
CALIBRATION: Final[CalibrationFigures] = FOUR_FAMILY_CALIBRATION


def missing_fields(figures: CalibrationFigures = CALIBRATION) -> list[str]:
    """The calibration numbers still pending."""

    return [name for name in CALIBRATION_FIELDS if getattr(figures, name) is None]


def calibration_pending(figures: CalibrationFigures = CALIBRATION) -> bool:
    return bool(missing_fields(figures)) or not figures.source


def _percent(fraction: float) -> str:
    return f"{100.0 * float(fraction):.1f}%"


def _list(values: list[str]) -> str:
    return ", ".join(values[:-1]) + " and " + values[-1] if len(values) > 1 else values[0]


def _correlations(figures: CalibrationFigures) -> str:
    return _list([f"{value:g}" for value in figures.between_channel_correlations])


def _noise_multiples(figures: CalibrationFigures) -> str:
    return _list([f"{value:g}" for value in figures.run_condition_sd_multipliers])


def _grid(figures: CalibrationFigures) -> str:
    """The nine-cell design, in the preregistration's words."""

    return (
        f"at equal between-channel correlations of {_correlations(figures)} and with the assumed "
        f"run-by-condition noise at {_noise_multiples(figures)} times its standard deviation"
    )


#: Said wherever a calibration figure is quoted (approved preregistration sentence).
NOISE_ASSUMED: Final[str] = "the simulation's noise levels are assumed, not estimated from data"


def _family_rates(rates: FamilyRates) -> str:
    return ", ".join(f"{family} {_percent(rate)}" for family, rate in rates)


def _nine_rates(figures: CalibrationFigures) -> str:
    """All nine across-family rates, one group per correlation."""

    groups = []
    for rho in figures.between_channel_correlations:
        cells = [c for c in figures.across_family_rates_by_cell if c.between_channel_correlation == rho]
        cells.sort(key=lambda c: c.run_condition_sd_multiplier)
        groups.append(
            f"correlation {rho:g}: " + _list([_percent(c.rate) for c in cells])
        )
    return "; ".join(groups)


PENDING_ACROSS_FAMILY: Final[str] = (
    "not yet known: the simulation of the eight-test families is pending"
)


#: The label of a study-wide rate quoted as the maximum over the grid's cells.
HIGHEST_OVER_CELLS: Final[str] = "highest over cells"


def across_family_sentence(figures: CalibrationFigures = CALIBRATION, *, six_family: bool = False) -> str:
    """Fragment after "the chance of at least one false positive is higher: ..." (24 Runs).

    ``six_family``: the wording of an output saved before D-178 (with the six-family figures)."""

    if calibration_pending(figures):
        return PENDING_ACROSS_FAMILY
    campaigns = f"in null simulations of {figures.null_campaigns:,} campaigns each, {_grid(figures)}"
    if six_family:
        return (
            f"at most {_percent(figures.across_family_false_positive_rate)} {campaigns} (the highest of the "
            f"nine; all nine are stated in Appendix A, and {NOISE_ASSUMED})"
        )
    low, high = figures.across_family_interval_highest
    return (
        f"at most {_percent(figures.across_family_false_positive_rate)} ({HIGHEST_OVER_CELLS}; 95% interval "
        f"{_percent(low)} to {_percent(high)}) {campaigns} (all nine are stated in Appendix A, and {NOISE_ASSUMED})"
    )


def across_family_appendix_sentence(
    figures: CalibrationFigures = CALIBRATION, *, six_family: bool = False
) -> str:
    """The Appendix A form of the same figure: all nine rates and the highest per-family rate."""

    if calibration_pending(figures):
        return (
            f"{PENDING_ACROSS_FAMILY} ({figures.null_campaigns:,} campaigns with no true effect at between-channel "
            f"correlations of {_correlations(figures)}; the simulation is described in Appendix A)"
        )
    low, high = figures.per_family_false_positive_interval_highest
    a_low, a_high = figures.across_family_interval_highest
    label = "" if six_family else f"{HIGHEST_OVER_CELLS}; "
    of_families = "" if six_family else " of the four confirmatory families"
    return (
        f"at most {_percent(figures.across_family_false_positive_rate)} ({label}95% interval {_percent(a_low)} to "
        f"{_percent(a_high)}), the highest of nine null simulations of {figures.null_campaigns:,} campaigns "
        f"each, {_grid(figures)}. The nine rates, at {_noise_multiples(figures)} times the noise "
        f"in turn, were {_nine_rates(figures)}. The highest single-family rate{of_families} in any cell was "
        f"{_percent(figures.per_family_false_positive_rate_highest)} ({figures.per_family_false_positive_family_highest}, "
        f"95% interval {_percent(low)} to {_percent(high)}); {NOISE_ASSUMED}"
    )


def simulation_method_paragraphs(run_count: int, figures: CalibrationFigures = CALIBRATION) -> list[str]:
    """pm574 A1: the simulation behind every error rate and power figure, described in the report
    itself (Appendix A), in place of a pointer to a repository document. Every number is read from
    ``figures``; nothing is computed here."""

    if calibration_pending(figures):
        return [
            "How the error rates and power were simulated. The simulation of the families of eight tests "
            "is pending; no simulated error rate or power figure is quoted in this report."
        ]
    low, high = figures.per_family_false_positive_interval_highest
    a_low, a_high = figures.across_family_interval_highest
    gates = (
        "no family's own false-positive rate was shown to exceed 5% in any cell (the lower end of every "
        "family's 95% interval was at or below 5%)"
        if figures.calibration_gates_passed
        else "at least one family's own false-positive rate exceeded 5% in at least one cell"
    )
    first = (
        "The error rates and the power figures quoted in this report were not estimated from these data. "
        "They come from computer simulations of the whole analysis, fixed and run before the Main "
        "experiment: the Run-order check, the switch to pair means, the one-sided t tests and Holm's "
        f"correction within each family of {figures.tests_per_family} tests (four refresh rates on two "
        "regions). Each simulated campaign had 24 Runs. The simulations covered nine cells: equal "
        f"between-channel correlations of {_correlations(figures)}, each with the assumed Run-by-condition "
        f"noise at {_noise_multiples(figures)} times its standard deviation of "
        f"{figures.run_condition_sd_reference_db:g} dB. {NOISE_ASSUMED[0].upper() + NOISE_ASSUMED[1:]}."
    )
    second = (
        f"False positives: in each cell, {figures.null_campaigns:,} campaigns with no true effect. Over the "
        f"nine cells, {gates}; the highest single-family rate was "
        f"{_percent(figures.per_family_false_positive_rate_highest)} "
        f"({figures.per_family_false_positive_family_highest}, 95% interval {_percent(low)} to {_percent(high)}). "
        "The chance of at least one false positive across the four confirmatory families was at most "
        f"{_percent(figures.across_family_false_positive_rate)} ({HIGHEST_OVER_CELLS}; 95% interval "
        f"{_percent(a_low)} to {_percent(a_high)}); the nine rates were {_nine_rates(figures)} (at "
        f"{_noise_multiples(figures)} times the noise in turn)."
    )
    third = (
        f"Power: in each cell, {figures.power_campaigns:,} campaigns with interference added at the modelled "
        "amplitude and at ten times it, either on all electrodes or on Fp1 and Fp2 only; the share of "
        "campaigns in which a family detected it is the power quoted in the results."
    )
    paragraphs = [first, second, third]
    if int(run_count) != 24:
        paragraphs.append(
            f"This report has {int(run_count)} Runs. The simulations above are of 24-Run campaigns only, so "
            f"for {int(run_count)} Runs the per-family rates and the across-family figure are not known; "
            "each family is still corrected on its own (Holm) at a nominal 5% level."
        )
    return paragraphs


def run_order_calibration_sentence(figures: CalibrationFigures = CALIBRATION, *, six_family: bool = False) -> str:
    """The mixed-model subsection's sentence on the error rates of the run-order rule (24 Runs)."""

    if calibration_pending(figures):
        return (
            "The error rates of the run-order check and the switch to pair means are measured by "
            f"simulating the whole procedure on {figures.null_campaigns:,} campaigns with no true effect, "
            f"for the families of eight tests at between-channel correlations of {_correlations(figures)}; "
            "those figures are pending and are not quoted here"
        )
    gates = (
        "with every per-family calibration gate passed" if figures.calibration_gates_passed
        else "with at least one per-family calibration gate not passed"
    )
    counted = "six families" if six_family else "four confirmatory families"
    return (
        "The error rates of the run-order check and the switch to pair means were measured by "
        "simulating the whole procedure before Main, under assumed noise levels, on "
        f"{figures.null_campaigns:,} campaigns with no true effect in each of nine cells ({_grid(figures)}): "
        f"at most {_percent(figures.per_family_false_positive_rate_highest)} false positives per family "
        f"(the highest over the {counted} and the nine cells), "
        + gates
    )


#: pm575 item 3: what "the modelled amplitude" is, in one sentence.
MODELLED_AMPLITUDE_SENTENCE: Final[str] = (
    "The modelled amplitude (k = 1) is the electrode-referred interference amplitude whose power, before the "
    "recording chain, equals the noise floor of the target band; the simulated effect on a recording is "
    "10 log10(1 + (kG)²) dB, with G the size of that recording's chain gain at the component, so a heavily "
    "attenuated component adds almost nothing even at ten times the modelled amplitude (k = 10)."
)


def insensitivity_table(figures: CalibrationFigures = CALIBRATION) -> dict | None:
    """pm575 item 3: the lowest power over the nine noise cells, one row per family, with the
    120 Hz live-stream test at 5.527 Hz as its own row. ``None`` while the figures are pending."""

    if calibration_pending(figures):
        return None
    columns = [
        "Family",
        "All electrodes, modelled amplitude",
        "All electrodes, ten times",
        "Fp1 and Fp2 only, modelled amplitude",
        "Fp1 and Fp2 only, ten times",
    ]
    sources = (
        dict(figures.power_lowest_modelled_all_electrodes),
        dict(figures.power_lowest_ten_times_all_electrodes),
        dict(figures.power_lowest_modelled_fp_pair_only),
        dict(figures.power_lowest_ten_times_fp_pair_only),
    )
    rows = [
        [
            family + (" (exploratory)" if family in EXPLORATORY_FAMILY_IDS else ""),
            *[_percent(source[family]) if family in source else "n/a: not simulated" for source in sources],
        ]
        for family, _ in figures.power_lowest_modelled_all_electrodes
    ]
    live = dict(figures.live_120hz_first_harmonic_power_lowest)
    rows.append([
        "H2a.1, the single test of the 120 Hz fundamental on the live stream (target 5.527 Hz)",
        _percent(live[(1, "whole_head")]), _percent(live[(10, "whole_head")]),
        _percent(live[(1, "fp1_fp2")]), _percent(live[(10, "fp1_fp2")]),
    ])
    return {
        "table_id": "insensitivity-power",
        "title": "Where the tests were insensitive: the lowest simulated power over the nine noise cells",
        "columns": columns,
        "rows": rows,
        "notes": [
            "Each cell is the share of simulated campaigns in which the family detected the interference, "
            f"the lowest over the nine noise cells ({figures.power_campaigns:,} campaigns per cell). "
            + MODELLED_AMPLITUDE_SENTENCE + " "
            + NOISE_ASSUMED[0].upper() + NOISE_ASSUMED[1:] + "."
        ],
    }


def insensitivity_sentences(*, below_floor: bool, figures: CalibrationFigures = CALIBRATION) -> list[str]:
    """The "where the test could barely detect anything" paragraph."""

    tail = (
        "For these tests, 'not supported' means the test was insensitive, not that the "
        if not below_floor
        else "For these tests, a small or uncertain effect means the test was insensitive, not that the "
    )
    if calibration_pending(figures):
        return [
            "Where the test could barely detect anything. The power of each test at the modelled "
            "interference amplitudes is being simulated again for the families of eight tests "
            f"({figures.power_campaigns:,} campaigns at each between-channel correlation of "
            f"{_correlations(figures)}); those figures are pending and are not quoted here. "
            + tail
            + "interference is absent wherever a test's power is low.",
        ]
    at_chance = list(figures.families_at_chance_at_ten_times)
    highest = dict(figures.power_highest_ten_times_all_electrodes_at_chance)
    exploratory_at_chance = [family for family in at_chance if family in EXPLORATORY_FAMILY_IDS]
    chance_sentence = (
        f"Some families are no better than chance even at ten times the modelled amplitude: "
        f"{_list(at_chance)} detected it in at most "
        f"{_list([_percent(highest[family]) for family in at_chance])} of simulated campaigns in any of "
        "the nine cells, about the 5% rate of a false positive. "
        + (f"({_list(exploratory_at_chance)} {'is' if len(exploratory_at_chance) == 1 else 'are'} exploratory "
           "since D-178.) " if exploratory_at_chance else "")
    ) if at_chance else ""
    live = dict(figures.live_120hz_first_harmonic_power_lowest)
    live_sentence = (
        "The single test of the 1st harmonic at 120 Hz on the live stream (declared target 5.527 Hz) "
        f"detected it in at least {_percent(live[(1, 'whole_head')])} (whole head) and {_percent(live[(1, 'fp1_fp2')])} (Fp1 and Fp2) "
        "of campaigns at the modelled amplitude (k = 1), and in at least "
        f"{_percent(live[(10, 'whole_head')])} and {_percent(live[(10, 'fp1_fp2')])} at ten times it (k = 10). "
    )
    del live_sentence  # pm575 item 3: the 120 Hz case is a row of the table below
    return [
        "Where the test could barely detect anything. The table below gives, from the recorded power "
        f"simulation ({figures.power_campaigns:,} campaigns in each of nine cells, {_grid(figures)}), the "
        "lowest share of simulated campaigns in which each family detected the interference, with the "
        "interference on all electrodes or on Fp1 and Fp2 only, at the modelled amplitude and at ten times "
        "it. " + MODELLED_AMPLITUDE_SENTENCE + " "
        + chance_sentence
        + tail
        + f"interference is absent. {NOISE_ASSUMED[0].upper() + NOISE_ASSUMED[1:]}. The power simulation is "
        "described in Appendix A, 'How the error rates and power were simulated'.",
    ]


__all__ = [
    "simulation_method_paragraphs",
    "insensitivity_table",
    "MODELLED_AMPLITUDE_SENTENCE",
    "CALIBRATION",
    "CALIBRATION_RECORD",
    "DECLARED_RATE_CALIBRATION",
    "DECLARED_RATE_CALIBRATION_RECORD",
    "FOUR_FAMILY_CALIBRATION",
    "FOUR_FAMILY_CALIBRATION_RECORD",
    "HIGHEST_OVER_CELLS",
    "NOMINAL_RATE_CALIBRATION",
    "NOMINAL_RATE_CALIBRATION_RECORD",
    "GridCellRate",
    "NOISE_ASSUMED",
    "CALIBRATION_FIELDS",
    "CalibrationFigures",
    "PENDING_ACROSS_FAMILY",
    "across_family_appendix_sentence",
    "across_family_sentence",
    "run_order_calibration_sentence",
    "calibration_pending",
    "insensitivity_sentences",
    "missing_fields",
]
