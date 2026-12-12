"""appendix tables: the main results beside the repaired-window-dropped recompute.

Pure presentation. Reads the saved analysis output
``outputs/reporting_support/d100_sd_repaired_row_sensitivity.v1.json`` (built by
:mod:`eeg.analysis.d100_sensitivity`), checks its own digest and formats it. It fits
nothing and recomputes nothing. A missing output says "not computed"; an output whose
digest does not match prints no numbers.
"""

from __future__ import annotations

from typing import Final

from ..contracts.d100_digest import verify_d100_sensitivity
from .d78_view import REGION_PLAIN, basis_label, verdict_label
from .formatting import format_fixed, format_p_value, p_relation

D100_TABLE_ID: Final[str] = "appendix-d100-sd-repaired-row-sensitivity"
D100_SENSITIVITY_TABLE_ID: Final[str] = "appendix-d100-sensitivity-results"
D100_WINDOWS_TABLE_ID: Final[str] = "appendix-d100-windows-dropped"
D100_TITLE: Final[str] = (
    "Sensitivity check: H1–H3 with every SD window holding a repaired card row dropped (D-100)"
)
#: The results are two tables (the report refuses more than 12 columns): (table id, title ending,
#: the prefix of the columns it holds after the columns that key a row).
_RESULT_PARTS: Final[tuple[tuple[str, str, str], ...]] = (
    (D100_TABLE_ID, ": main results", "Main: "),
    (D100_SENSITIVITY_TABLE_ID, ": sensitivity results", "Sensitivity: "),
)
D100_WINDOWS_TITLE: Final[str] = "SD windows dropped for the D-100 sensitivity check, per Run and condition"
D100_COLUMNS: Final[list[str]] = [
    "Family", "Test", "Recording",
    "Main: effect (dB)", "Main: 95% CI (dB)", "Main: Holm p", "Main: verdict",
    "Sensitivity: effect (dB)", "Sensitivity: 95% CI (dB)", "Sensitivity: Holm p",
    "Sensitivity: Holm p at or below the family alpha", "Sensitivity: basis or reason",
]
D100_WINDOWS_COLUMNS: Final[list[str]] = [
    "Run", "Condition", "Planned SD windows", "Dropped as in the main results (D-96, not evaluable)",
    "Dropped for a repaired card row (D-100)", "SD windows used", "Every window lost",
]
D100_NOTES: Final[list[str]] = [
    "The D-96 floor rule (a Run counts only if no condition loses more than 1 of its 24 SD epochs) "
    "is not applied to this recompute: it is a sensitivity check, not an exclusion, and no Run is "
    "dropped. The main results are unchanged and remain as D-96 defines them (a single corrupt card "
    "row repaired by interpolation).",
    "A window is one 10-second SD epoch. A window is dropped when a card row that D-96 repaired "
    "lies inside its epoch; a repaired row between epochs is in no window. A dropped window is left "
    "out of that Run's SD cell exactly as an SD epoch not evaluable under D-96 is. The live stream "
    "holds no card rows, so its tests (H2a) are the same in both columns.",
    "Same estimator, controls, run-order rule, Holm families and data forms as the main results; "
    "the deciding (raw) form is shown. None of these tests uses a permutation. If a condition loses "
    "every window in a Run, that Run has no SD cell there and a test using that condition is marked "
    "not estimable, with the reason.",
]


def _fmt(value: object, digits: int = 3) -> str:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return "—"
    return format_fixed(float(value), digits)


def _interval(value: object) -> str:
    if isinstance(value, (list, tuple)) and len(value) == 2:
        return f"[{_fmt(value[0])}, {_fmt(value[1])}]"
    return "—"


def _p(value: object) -> str:
    """pm574 C2: the shared p-value display (three decimals or "< 0.001")."""

    return format_p_value(value)


def _unadjusted(value: object) -> str:
    text = _p(value)
    return text if text == "—" else f"{text} (one-sided, not adjusted)"


#: D-178: the note under the D-100 results table when it holds exploratory rows.
EXPLORATORY_D100_NOTE: Final[str] = (
    "Rows marked (exploratory) are the third-harmonic tests (D-178): they are in no confirmatory Holm "
    "family and decide nothing. Their exploratory figure is the one-sided p, not adjusted; beside it is "
    "the p with Holm's adjustment within the exploratory family, as saved. Both are exploratory and "
    "neither supports a claim."
)
#: PM pm413: the headings used only when the results table holds exploratory rows.
_EXPLORATORY_HEADINGS: Final[dict[str, tuple[str, str]]] = {
    "Main: Holm p": ("Main: p (Holm; exploratory: unadjusted)", "Main: exploratory Holm p within family"),
    "Sensitivity: Holm p": (
        "Sensitivity: p (Holm; exploratory: unadjusted)", "Sensitivity: exploratory Holm p within family",
    ),
}


def _test_name(row: dict) -> str:
    component = str(row.get("component_id") or "")
    harmonic = component.rsplit("_h", 1)[-1] if "_h" in component else "?"
    return f'{row.get("active_condition_hz")} Hz (harmonic {harmonic})'


def d100_report_projection(artifact: object, manifest_block: dict | None = None) -> dict:
    """What the report shows, from the saved output only.

    ``manifest_block`` is the analysis manifest's ``d100_sd_repaired_row_sensitivity`` entry,
    when the analysis ran with the option; its digest must match the saved output's.
    """

    if artifact is None:
        if manifest_block:
            return {
                "status": "not_verified",
                "reason": "not shown: the analysis lists a D-100 output but it cannot be read",
            }
        return {"status": "not_computed", "reason": "not computed for this analysis"}
    ok, reason = verify_d100_sensitivity(artifact)
    if not ok:
        return {"status": "not_verified", "reason": f"not shown: {reason}"}
    if manifest_block and manifest_block.get("digest") != artifact.get("digest"):
        return {
            "status": "not_verified",
            "reason": "not shown: saved D-100 output digest does not match the analysis manifest",
        }
    return {
        "status": "computed",
        "digest": artifact["digest"],
        "rows": artifact["rows"],
        "windows_dropped": artifact["windows_dropped"],
        "conditions_with_all_windows_lost": artifact["conditions_with_all_windows_lost"],
        "totals": artifact["totals"],
    }


def _regional(projection: dict | None) -> bool:
    """D-149: rows saved per test (rate x region) carry a region; older outputs do not."""

    return bool(projection) and projection.get("status") == "computed" and any(
        "region_id" in row for row in projection.get("rows") or []
    )


def _has_exploratory(projection: dict | None) -> bool:
    return bool(projection) and projection.get("status") == "computed" and any(
        row.get("analysis_role") == "exploratory" for row in projection.get("rows") or []
    )


def d100_columns(projection: dict | None) -> list[str]:
    """The results-table columns: a Region column after "Recording" for D-149 rows; with exploratory
    rows (PM pm413) a Holm column beside each p. As before otherwise."""

    columns = list(D100_COLUMNS)
    if _has_exploratory(projection):
        columns = [name for column in columns for name in _EXPLORATORY_HEADINGS.get(column, (column,))]
    if _regional(projection):
        columns.insert(columns.index("Recording") + 1, "Region")
    return columns


def _blank_row(text: str) -> list[str]:
    return [text, *([""] * (len(D100_COLUMNS) - 1))]


def d100_table_rows(projection: dict | None) -> tuple[list[list[str]], list[list[str]], list[str]]:
    """(results rows, windows rows, extra notes) for the two appendix tables."""

    projection = projection or d100_report_projection(None)
    if projection.get("status") != "computed":
        return [_blank_row(str(projection.get("reason")))], [], []
    regional = _regional(projection)
    rows = []
    any_exploratory = _has_exploratory(projection)
    for row in projection["rows"]:
        main, sens = row["main"], row["sensitivity"]
        # D-178 (methodology-review M-F2, stats-review S-F5): an exploratory row prints its
        # one-sided p, not adjusted, and never the saved descriptive Holm flag. PM pm413: beside
        # it, the saved Holm p within the exploratory family.
        exploratory = row.get("analysis_role") == "exploratory"
        estimable = sens.get("estimate_db") is not None
        # The saved flag (adjusted p at or below the family's own alpha), never a constant here.
        saved_below = sens.get("holm_below_alpha")
        # pm577 (pm575 item 3): an empty cell says why.
        not_estimable = "n/a: not estimable without the repaired rows"
        below = (
            "n/a: exploratory, decides nothing" if exploratory
            else not_estimable if not estimable
            else "n/a: no saved flag" if saved_below is None
            else "yes" if saved_below else "no"
        )
        if exploratory:
            main_p = _unadjusted(main.get("p_value"))
            sens_p = _unadjusted(sens.get("p_value")) if estimable else not_estimable
        else:
            main_p = _p(main.get("holm_adjusted_p"))
            sens_p = _p(sens.get("holm_adjusted_p")) if estimable else not_estimable
        confirmatory_cell = "n/a: confirmatory family (its Holm p is in the p column)"
        main_holm = [_p(main.get("holm_adjusted_p")) if exploratory else confirmatory_cell] if any_exploratory else []
        sens_holm = (
            [
                _p(sens.get("holm_adjusted_p")) if exploratory and estimable
                else confirmatory_cell if not exploratory else not_estimable
            ] if any_exploratory else []
        )
        basis_or_reason = "; ".join(
            part for part in (
                basis_label(sens.get("analysis_basis")) if estimable else str(sens.get("reason") or "not estimable"),
                sens.get("holm_note"),
            ) if part
        )
        rows.append([
            # D-178: rows saved with an exploratory role are named so.
            f'{row["family_id"]} (exploratory)' if exploratory else row["family_id"],
            _test_name(row), row["recording"],
            *([REGION_PLAIN.get(str(row.get("region_id")), "—")] if regional else []),
            _fmt(main.get("estimate_db")), _interval(main.get("confidence_interval_95_db")),
            main_p, *main_holm, verdict_label(main.get("decision"), main.get("status")),
            _fmt(sens.get("estimate_db")), _interval(sens.get("confidence_interval_95_db")),
            sens_p, *sens_holm, below, basis_or_reason,
        ])
    windows = [
        [
            item["run_id"], f'{item["condition_hz"]} Hz', item["planned"], item["dropped_not_evaluable"],
            item["dropped_repaired_row"], item["sd_windows_used"], "yes" if item["all_windows_lost"] else "no",
        ]
        for item in projection["windows_dropped"]
    ]
    totals = projection.get("totals") or {}
    affected = sorted({item["run_id"] for item in projection["windows_dropped"] if item["dropped_repaired_row"]})
    notes = [
        f'{totals.get("windows_dropped_for_repaired_rows", 0)} SD window(s) dropped for a repaired card row, '
        f'in {len(affected)} of {totals.get("runs", 0)} Runs'
        + (f' ({", ".join(affected)})' if affected else "")
        + "."
    ]
    if any_exploratory:
        notes.append(EXPLORATORY_D100_NOTE)
    lost = projection.get("conditions_with_all_windows_lost") or []
    notes.append(
        "Conditions that lost every SD window: "
        + (", ".join(f'{item["run_id"]} at {item["condition_hz"]} Hz' for item in lost) or "none")
        + "."
    )
    return rows, windows, notes


def d100_result_tables(projection: dict | None) -> tuple[list[dict], list[list[str]]]:
    """(the two results tables, windows rows). The tables are the columns of
    :func:`d100_columns` and :func:`d100_table_rows` divided between the main results and the
    sensitivity results, each keyed by the columns before the first "Main:" one. The first table
    holds the notes; the exploratory note is repeated under the second, which prints exploratory
    figures too."""

    columns = d100_columns(projection)
    rows, windows, extra_notes = d100_table_rows(projection)
    keys = next(index for index, name in enumerate(columns) if name.startswith(_RESULT_PARTS[0][2]))
    tables = []
    for table_id, ending, prefix in _RESULT_PARTS:
        held = [*range(keys), *(i for i, name in enumerate(columns) if name.startswith(prefix))]
        if table_id == D100_TABLE_ID:
            notes = [*D100_NOTES, *extra_notes]
        else:
            notes = [note for note in extra_notes if note == EXPLORATORY_D100_NOTE]
        # a "not computed" row holds its reason in the first column, so both tables say it
        cells = [[row[i] for i in held] for row in rows]
        tables.append({
            "table_id": table_id, "title": D100_TITLE + ending,
            "columns": [columns[i] for i in held], "rows": cells, "notes": notes,
        })
    return tables, windows


__all__ = [
    "D100_COLUMNS",
    "D100_NOTES",
    "D100_SENSITIVITY_TABLE_ID",
    "D100_TABLE_ID",
    "D100_TITLE",
    "D100_WINDOWS_COLUMNS",
    "D100_WINDOWS_TABLE_ID",
    "D100_WINDOWS_TITLE",
    "d100_columns",
    "d100_report_projection",
    "d100_result_tables",
    "d100_table_rows",
]
