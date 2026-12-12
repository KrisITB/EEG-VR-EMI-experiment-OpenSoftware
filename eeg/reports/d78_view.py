"""Reader-facing view of the saved six-family results (D-178: four confirmatory, two exploratory).

Presentation only. Every number printed here is read from a saved analysis
artifact; nothing is recomputed (a later stage never forces an earlier one)

* ``outputs/multiplicity/confirmatory_families.v4.json`` -- the six confirmatory
  families, one test per refresh rate and region (D-149: eight per family, the whole head
  and Fp1/Fp2), Holm within each family. An output saved before D-149 (four whole-head tests
  per family, keyed by component) is shown exactly as it was saved and named as such; it is
  never shown as an incomplete family of eight.
* ``outputs/reporting_support/d82_compatible_interference.v1.json`` -- the
  largest interference compatible with the data beside the minimum detectable
  amplitude
* ``outputs/supporting/difference_of_differences.v1.json`` -- the supporting
  difference of differences beside H2a
* ``outputs/reporting_support/slice_dependence.v1.json`` -- descriptive
  slice-level dependence.

The superseded "SD card decides" view was deleted when this module
replaced it.
"""

from __future__ import annotations

import math

import re
from typing import Final

from eeg.run_count import (
    DESCRIPTIVE_ONLY_DECISION,
    MAIN_DECISION_MINIMUM_RUNS,
    decisions_issued_for,
    descriptive_only_label,
)

from . import dependence_figures
from .formatting import format_fixed, format_p_value, p_relation
from .report_text import BOTH_LABELS_LEGEND, SIMULATED_RUN_COUNT, run_wording

DECIDING_FORM: Final[str] = "raw"
FAMILY_ORDER: Final[tuple[str, ...]] = ("H1", "H2a.1", "H2a.2", "H2a.3", "H2b.2", "H2b.3")
REFRESH_RATES_HZ: Final[tuple[int, ...]] = (72, 80, 90, 120)

RECORDING_LABEL: Final[dict[str, str]] = {"sd": "SD card", "wireless": "Live stream"}


def recording_mid_sentence(recording: str) -> str:
    """The recording's name inside a sentence or a header: "SD card" / "live stream"."""

    return "SD card" if recording == "sd" else "live stream"

#: Plain-words title and one-line question for each family.
FAMILY_PLAIN: Final[dict[str, dict[str, str]]] = {
    "H1": {
        "recording": "sd",
        "title": "H1: does the interference exist?",
        "question": (
            "Is there more power at the headset's own (unfolded) first-harmonic "
            "frequency when the headset runs at that refresh rate, in the SD-card recording?"
        ),
    },
    "H2a.1": {
        "recording": "wireless",
        "title": "H2a.1: aliasing of the 1st harmonic on the live stream",
        "question": (
            "Is there more power at the position where the 1st harmonic folds to on the "
            "live stream, when the headset runs at that refresh rate?"
        ),
    },
    "H2a.2": {
        "recording": "wireless",
        "title": "H2a.2: aliasing of the 2nd harmonic on the live stream",
        "question": "The same question for the 2nd harmonic, live stream.",
    },
    "H2a.3": {
        "recording": "wireless",
        "title": "H2a.3: aliasing of the 3rd harmonic on the live stream",
        "question": "The same question for the 3rd harmonic, live stream.",
    },
    "H2b.2": {
        "recording": "sd",
        "title": "H2b.2: aliasing of the 2nd harmonic on the SD card",
        "question": "The same question for the 2nd harmonic, SD-card recording.",
    },
    "H2b.3": {
        "recording": "sd",
        "title": "H2b.3: aliasing of the 3rd harmonic on the SD card",
        "question": "The same question for the 3rd harmonic, SD-card recording.",
    },
}


def raw_form(confirmatory: dict | None) -> dict:
    return ((confirmatory or {}).get("by_form") or {}).get(DECIDING_FORM) or {}


#: D-178: the saved decision word of an exploratory test (no decision is issued).
EXPLORATORY_DECISION: Final[str] = "exploratory_no_decision"


def _saved_family_ids(confirmatory: dict | None, key: str) -> list[str] | None:
    ids = raw_form(confirmatory).get(key)
    return [str(value) for value in ids] if isinstance(ids, list) else None


def confirmatory_family_order(confirmatory: dict | None) -> tuple[str, ...]:
    """The saved confirmatory families in report order (D-178: four).

    An output saved before D-178 names no split; its six families are shown exactly as saved
    (all confirmatory), and :func:`third_harmonic_scope_sentence` says so.
    """

    ids = _saved_family_ids(confirmatory, "confirmatory_family_ids")
    return FAMILY_ORDER if ids is None else tuple(f for f in FAMILY_ORDER if f in ids)


def exploratory_family_order(confirmatory: dict | None) -> tuple[str, ...]:
    """The saved exploratory families in report order (D-178: H2a.3, H2b.3); none before D-178."""

    ids = _saved_family_ids(confirmatory, "exploratory_family_ids") or []
    return tuple(f for f in FAMILY_ORDER if f in ids)


def is_exploratory_family(confirmatory: dict | None, family_id: str) -> bool:
    return family_id in exploratory_family_order(confirmatory)


def third_harmonic_scope_sentence(confirmatory: dict | None) -> str | None:
    """A plain sentence when the saved output predates D-178/D-179 (six confirmatory families)."""

    form = raw_form(confirmatory)
    if not form.get("tests") or _saved_family_ids(confirmatory, "confirmatory_family_ids") is not None:
        return None
    return (
        "This saved analysis was made before the two third-harmonic families (H2a.3, H2b.3) were made "
        "exploratory and before the equivalence tests were added: it holds six confirmatory families, and "
        "the tables show it exactly as it was saved. Re-run the analysis for the confirmatory and exploratory families of D-178, "
        "the equivalence tests and both forms of every test."
    )


#: D-178 in plain words (the human researcher's reasons), for the exploratory tables.
EXPLORATORY_REASON: Final[str] = (
    "Exploratory (D-178): computed and reported exactly like the confirmatory tests, but in no "
    "confirmatory Holm family and with no decision. The converter's own filter weakens the third "
    "harmonics by 40 to 83 dB, and at the declared display rates the 5th harmonic of 72 Hz lies about "
    "0.01 Hz from the 3rd harmonic of 120 Hz (on the card at about 108.4 Hz, on the live stream at about "
    "16.6 Hz), outside the harmonic 1-4 screen of the control rates, so 72 Hz is not a clean control "
    "for the 120 Hz third harmonic."
)


#: D-149: the two confirmatory regions in plain words, in their fixed order.
REGION_ORDER: Final[tuple[str, ...]] = ("whole_head", "fp1_fp2")
REGION_PLAIN: Final[dict[str, str]] = {"whole_head": "whole head", "fp1_fp2": "Fp1 and Fp2"}
TESTS_PER_REGIONAL_FAMILY: Final[int] = 8


def _form_is_regional(form: dict) -> bool:
    return any(
        isinstance(test, dict) and "region_id" in test
        for tests in (form.get("tests") or {}).values()
        for test in (tests or {}).values()
    )


def is_regional(confirmatory: dict | None) -> bool:
    """True when the saved deciding form holds the D-149 families (tests carry a region)."""

    return _form_is_regional(raw_form(confirmatory))


def region_words(test: dict) -> str:
    return REGION_PLAIN.get(str(test.get("region_id")), "—")


def _test_order(item: tuple[str, dict]) -> tuple[int, int]:
    region = item[1].get("region_id")
    index = REGION_ORDER.index(region) if region in REGION_ORDER else 0
    return index, int(item[1].get("active_condition_hz") or 0)


def ordered_tests(tests: dict | None) -> list[tuple[str, dict]]:
    """The saved tests of one family in report order: region (whole head first), then rate."""

    return sorted((tests or {}).items(), key=_test_order)


def region_scope_sentence(confirmatory: dict | None) -> str | None:
    """A plain sentence when the saved output predates D-149 (four whole-head tests per family)."""

    form = raw_form(confirmatory)
    if not form.get("tests") or _form_is_regional(form):
        return None
    return (
        "This saved analysis was made before the Fp1 and Fp2 region was added: each family holds "
        "the four whole-head tests, one per refresh rate, with Holm's correction over those four, "
        "and the tables show it exactly as it was saved. Re-run the analysis for the families of "
        "eight tests (four refresh rates on the whole head and on Fp1 and Fp2)."
    )


def decision_floor(confirmatory: dict | None, run_count: int | None = None) -> int | None:
    """The analysed Run count when the saved deciding form issued no decision because it is
    below the decision floor (PM pm162; the decided minimum, issue #588 pm165); ``None`` otherwise.

    stats-review F4: keyed on ``run_count`` (the saved analysis's planned count) when the
    caller names it, so a set in which every family is not evaluable (no complete family
    carries the floor fields) is still recognised as below the floor. Without ``run_count``
    the floor is read from the saved complete families, as before.
    """

    if run_count is not None and not decisions_issued_for(run_count):
        return int(run_count)
    for family in (raw_form(confirmatory).get("families") or {}).values():
        if isinstance(family, dict) and "decision_minimum_runs" in family:
            count = family.get("analysed_run_count")
            return int(count) if isinstance(count, int) and not isinstance(count, bool) else 0
    return None


def verdict_label(decision: object, status: object = None, *, run_count: int | None = None) -> str:
    """Map the saved decision state to the reader-facing word."""

    if decision == DESCRIPTIVE_ONLY_DECISION:
        return descriptive_only_label(run_count)
    if decision == EXPLORATORY_DECISION:
        return "Exploratory (no decision)"
    if decision == "reject_h0":
        return "Supported"
    if decision == "fail_to_reject_h0":
        return "Not supported"
    if decision == "not_applicable":
        return "Not applicable"
    return "Not evaluable"


def basis_label(basis: object, run_count: int | None = None) -> str:
    """The saved ``analysis_basis`` in words (``24_run`` means "per Run" for any planned count)."""

    if basis == "reversal_pair_means":
        return f"{run_wording(run_count).pairs} pair means"
    if basis == "24_run":
        return f"{run_wording(run_count).runs} Runs"
    return "—"


def interval_basis_text(basis: object, degrees_of_freedom: object, run_count: int | None = None) -> str | None:
    """pm574 B1: the unit and t degrees of freedom of one saved 95% interval, in words.

    Read from the saved ``analysis_basis`` and ``degrees_of_freedom``; ``None`` when either is
    missing, so a figure never states a unit the saved record does not give.
    """

    label = basis_label(basis, run_count)
    if label == "—" or isinstance(degrees_of_freedom, bool) or not isinstance(degrees_of_freedom, (int, float)):
        return None
    if float(degrees_of_freedom) != int(degrees_of_freedom):
        return None
    return f"{label}, t, df = {int(degrees_of_freedom)}"


def _fmt(value: object, digits: int = 2) -> str:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return "—"
    return format_fixed(value, digits)


def _hz(value: object) -> str:
    if isinstance(value, (int, float)):
        return f"{value:g}"
    return "—"


def _p(value: object) -> str:
    """pm574 C2: the shared p-value display (three decimals or "< 0.001")."""

    return format_p_value(value)


def _interval(interval: object) -> str:
    if isinstance(interval, (list, tuple)) and len(interval) == 2:
        return f"[{_fmt(interval[0])}, {_fmt(interval[1])}]"
    return "—"


def _rate_order(item: tuple[str, dict]) -> int:
    return int(item[1].get("active_condition_hz") or 0)


def family_table(confirmatory: dict | None, family_id: str, run_count: int | None = None) -> dict | None:
    """One A1 table: one row per refresh rate of the family, deciding form."""

    form = raw_form(confirmatory)
    tests = (form.get("tests") or {}).get(family_id)
    family = (form.get("families") or {}).get(family_id) or {}
    if not tests:
        return None
    regional = _form_is_regional(form)
    plain = FAMILY_PLAIN[family_id]
    exploratory = is_exploratory_family(confirmatory, family_id)
    title = plain["title"] + (" (exploratory)" if exploratory else "")
    w = run_wording(run_count)
    recording_mid = recording_mid_sentence(plain["recording"])
    columns = [
        "Refresh rate (Hz)",
        *(["Region"] if regional else []),
        f"Target position, {recording_mid} (Hz)",
        "Control rate(s) used (Hz)",
        "Effect (dB)",
        "95% confidence interval (dB)",
        # PM pm413: an exploratory family prints both saved p values, the unadjusted one first.
        *(["One-sided p, not adjusted (exploratory)", "Holm-adjusted p within this family (exploratory)"]
          if exploratory else ["Holm-adjusted p"]),
        "Verdict",
        "Run-order basis",
        *(["Run-order check", "Other form: effect (dB), one-sided p"] if exploratory else []),
    ]
    table_id = f"family-{family_id.lower().replace('.', '-')}"
    if regional and len(tests) != TESTS_PER_REGIONAL_FAMILY:
        # D-149: a family is eight tests; a saved family with fewer is never shown as a partial one.
        return {
            "table_id": table_id,
            "title": title,
            "columns": columns,
            "rows": [["—"] * (len(columns) - 1) + ["not shown"]],
            "notes": [
                f"This saved family holds {len(tests)} of the {TESTS_PER_REGIONAL_FAMILY} tests (four refresh "
                "rates on each of the two regions), so it is not shown as a partial family. Re-run the analysis."
            ],
        }
    rows: list[list[str]] = []
    for key, test in ordered_tests(tests) if regional else sorted(tests.items(), key=_rate_order):
        interval = test.get("confidence_interval_95_db")
        controls = ", ".join(str(v) for v in test.get("control_conditions_hz") or []) or "none"
        decision = (family.get("decisions") or {}).get(key)
        rows.append(
            [
                _hz(test.get("active_condition_hz")),
                *([region_words(test)] if regional else []),
                _hz(test.get("target_hz")),
                controls,
                _fmt(test.get("mean_difference_db")),
                _interval(interval),
                *([_p(test.get("p_value"))] if exploratory else []),
                _p((family.get("adjusted_p_values") or {}).get(key)),
                verdict_label(decision, test.get("status"), run_count=family.get("analysed_run_count")),
                basis_label(test.get("analysis_basis"), run_count),
                *([
                    # D-179 / M-F5: the run-order check beside an exploratory test, as for the
                    # confirmatory tests' both-forms tables.
                    _run_order_check_cell(test)
                    + f"; designated: {basis_label(test.get('designated_basis') or test.get('analysis_basis'), run_count)}",
                    _other_form_cell(test, run_count),
                ] if exploratory else []),
            ]
        )
    if exploratory:
        note = (
            plain["question"] + " " + EXPLORATORY_REASON + " Effect = power at the target position with the "
            "headset at this refresh rate, minus the equal-weight average over the control rates, both in the "
            f"same recording ({recording_mid}) and region. One-sided test. The exploratory figure is the "
            "unadjusted p; the column beside it gives the p with Holm's adjustment within this family's "
            "own tests, as saved (a dash where none was saved). Both are exploratory and neither supports "
            "a claim. 'Run-order basis' "
            f"is the form the run-order check designated ({w.runs} Runs or {w.pairs} reversal-pair means); "
            "'Run-order check' gives the check's trend p value and lag-1 correlation of neighbouring Runs and the "
            "form it designates; the last column gives the other form, which decides nothing."
        )
        return {"table_id": table_id, "title": title, "columns": columns, "rows": rows, "notes": [note]}
    if regional:
        note = (
            plain["question"]
            + " Each refresh rate is tested on two regions: the whole head (the average over the 16 "
            "channels) and Fp1 and Fp2 (the two electrodes nearest the display). Effect = power at the "
            "target position with the headset at this refresh rate, minus the equal-weight average over "
            f"the control rates, both in the same recording ({recording_mid}) and region. One-sided test; "
            "p is Holm-adjusted within this family of eight (four refresh rates on two regions); neither "
            f"region gates the other. 'Run-order basis' says whether the {w.runs} Runs or the {w.pairs} "
            "reversal-pair means were tested (this test's own check, in its recording and region)."
        )
        if w.runs == SIMULATED_RUN_COUNT:  # the dependence simulation covers 24-Run campaigns only
            # stats-review S-F6: an output saved before D-178 has six confirmatory families.
            figures = (
                dependence_figures.SIX_FAMILY_DEPENDENCE if third_harmonic_scope_sentence(confirmatory)
                else dependence_figures.DEPENDENCE
            )
            note += " " + dependence_figures.family_dependence_sentence(family_id, figures)
    else:
        note = (
            plain["question"]
            + " Effect = power at the target position with the headset at this refresh "
            "rate, minus the equal-weight average over the control rates, both in the "
            f"same recording ({recording_mid}). One-sided test; p is Holm-adjusted "
            f"within this family of four only. 'Run-order basis' says whether the {w.runs} Runs "
            f"or the {w.pairs} reversal-pair means were tested (this recording's own check)."
        )
    return {
        "table_id": table_id,
        "title": title,
        "columns": columns,
        "rows": rows,
        "notes": [note],
    }


def _run_order_check_cell(test: dict) -> str:
    """The run-order check's trend p value and lag-1 correlation, as saved (D-179 item 5)."""

    check = test.get("run_order_check") or {}
    if not check:
        return "—"
    return (
        f"trend p {p_relation((check.get('trend') or {}).get('p_value'))}; "
        f"lag-1 r = {_fmt((check.get('lag1_autocorrelation') or {}).get('r'), 3)}"
    )


def _other_basis(test: dict) -> str | None:
    designated = test.get("designated_basis") or test.get("analysis_basis")
    forms = test.get("both_forms") or {}
    others = [basis for basis in forms if basis != designated]
    return others[0] if others else None


def _other_form_cell(test: dict, run_count: int | None) -> str:
    """D-179 item 5: the form the run-order check did not designate, as saved."""

    basis = _other_basis(test)
    form = (test.get("both_forms") or {}).get(basis) if basis else None
    if not form:
        return "—"
    if form.get("evaluable") is False:
        return f"{basis_label(basis, run_count)}: not evaluable"
    return f"{basis_label(basis, run_count)}: {_fmt(form.get('mean_difference_db'))} dB, p {p_relation(form.get('p_value'))}"


#: D-179: the saved equivalence label of one test in plain words.
EQUIVALENCE_LABEL_WORDS: Final[dict[str, str]] = {
    "effect_detected": "effect detected",
    "equivalent_within_3_db": "equivalent within 3 dB",
    "inconclusive": "inconclusive",
    "not_applicable": "not applicable",
    "not_evaluable": "not evaluable",
}


def equivalence_label_words(label: object, run_count: int | None = None) -> str:
    if label == DESCRIPTIVE_ONLY_DECISION:
        return descriptive_only_label(run_count)
    return EQUIVALENCE_LABEL_WORDS.get(str(label), "—") if label else "—"


#: PM pm403 (pending the human researcher's answer): a test both significant after Holm and within
#: 3 dB keeps the label "effect detected" with this small note beside it, wherever the label is printed.
ALSO_WITHIN_NOTE: Final[str] = " (also within ±3 dB)"


#: pm575 item 3: the reason printed where a cell has no value because the row is the other form.
NOT_DESIGNATED: Final[str] = "n/a: not the designated form"


def equivalence_table(
    confirmatory: dict | None, family_id: str, run_count: int | None = None, *, first_family_id: str | None = None
) -> dict | None:
    """D-179 (items 4 and 5): both forms of every test of one confirmatory family, side by side,
    with the run-order check's outcome, the two one-sided equivalence tests (+/-3 dB), the 90%
    interval and the saved label. Read from the saved output; nothing is recomputed. ``None`` for
    an exploratory family or an output saved before D-179 (no both forms)."""

    form = raw_form(confirmatory)
    tests = (form.get("tests") or {}).get(family_id) or {}
    family = (form.get("families") or {}).get(family_id) or {}
    if (
        not tests
        or is_exploratory_family(confirmatory, family_id)
        or not any(isinstance(t, dict) and "both_forms" in t for t in tests.values())
    ):
        return None
    regional = _form_is_regional(form)
    labels = family.get("equivalence_labels") or {}
    both = set(family.get("effect_detected_and_equivalent") or [])
    rows: list[list[str]] = []
    for key, test in ordered_tests(tests):
        check_cell = _run_order_check_cell(test)
        designated = test.get("designated_basis") or test.get("analysis_basis")
        forms = test.get("both_forms") or {}
        if not forms:
            rows.append([
                _hz(test.get("active_condition_hz")), *([region_words(test)] if regional else []),
                check_cell, *(["n/a: no result saved for this test"] * 6),
                f"{equivalence_label_words(labels.get(key), family.get('analysed_run_count'))} "
                f"({str(test.get('status') or 'no result').replace('_', ' ')})",
            ])
            continue
        for basis in (designated, *[b for b in forms if b != designated]):
            row_form = forms.get(basis) or {}
            equivalence = row_form.get("equivalence") or {}
            is_designated = basis == designated
            if is_designated:
                label = equivalence_label_words(labels.get(key), family.get("analysed_run_count"))
                if key in both:
                    label += ALSO_WITHIN_NOTE
            else:
                # PM pm403: only the designated form gets a label.
                label = NOT_DESIGNATED
            rows.append([
                _hz(test.get("active_condition_hz")),
                *([region_words(test)] if regional else []),
                check_cell,
                basis_label(basis, run_count) + (" (designated)" if is_designated else ""),
                _fmt(row_form.get("mean_difference_db")) if row_form.get("evaluable") is not False else "not evaluable",
                _p(row_form.get("p_value")),
                _p((family.get("adjusted_p_values") or {}).get(key)) if is_designated else NOT_DESIGNATED,
                f"{_p(equivalence.get('p_value_lower'))} / {_p(equivalence.get('p_value_upper'))}",
                _interval(equivalence.get("confidence_interval_90_db")),
                label,
            ])
    w = run_wording(run_count)
    plain = FAMILY_PLAIN[family_id]
    return {
        "table_id": f"equivalence-{family_id.lower().replace('.', '-')}",
        "title": f"{family_id}: both forms of each test and the equivalence tests (within 3 dB)",
        "columns": [
            "Refresh rate (Hz)",
            *(["Region"] if regional else []),
            "Run-order check",
            "Form",
            "Effect (dB)",
            "One-sided p (not adjusted)",
            "Holm-adjusted p",
            "Equivalence p (-3 dB / +3 dB)",
            "90% confidence interval (dB)",
            "Label",
        ],
        "rows": rows,
        "notes": [
            (
                # pm574 A3: the full explanation is given once, under the first family's table.
                f"Every test of {family_id} ({recording_mid_sentence(plain['recording'])}) is shown in both forms, "
                f"on the {w.runs} Runs and on the {w.pairs} reversal-pair means. The forms, the equivalence tests "
                f"and the labels are explained in the note to the {first_family_id} table of this kind."
                if first_family_id and first_family_id != family_id else
            f"Every test of {family_id} ({recording_mid_sentence(plain['recording'])}) is shown in both forms: "
            f"on the {w.runs} Runs and on the {w.pairs} reversal-pair means. The run-order check (trend p value "
            "and lag-1 correlation of neighbouring Runs) designates the form, and only the designated form "
            "decides; the other form is printed beside it, decides nothing and gets no label. The equivalence tests are two "
            "one-sided t tests on the same contrast and the same unit as the test beside them, against "
            "-3 dB and +3 dB, each at the 5% level; both significant is the same as the 90% interval lying "
            "inside -3 to +3 dB. 3 dB is the threshold the report uses for its sensitivity statement; a "
            "+3 dB contrast means the target band holds twice the power with the headset at that rate. "
            "Label: 'effect detected' when the test is significant after Holm's correction, 'equivalent "
            "within 3 dB' when it is not and both equivalence tests are significant, 'inconclusive' when "
            "neither. A test that is both significant and equivalent is labelled 'effect detected' (the "
            "equivalence result never changes a confirmatory result) with '(also within ±3 dB)' beside it. "
            "The equivalence tests "
            "are not corrected for multiplicity: a claim of a negligible effect is made test by test, never "
            "for a family as a whole. They are secondary."
            # PM pm413: the legend line, only where labels are issued.
            + ("" if decision_floor(confirmatory, run_count) is not None else " " + BOTH_LABELS_LEGEND)
            )
        ],
    }


def equivalence_summary_sentence(confirmatory: dict | None, run_count: int | None = None) -> str | None:
    """One plain sentence counting the saved labels over the confirmatory families (D-179)."""

    form = raw_form(confirmatory)
    if _saved_family_ids(confirmatory, "confirmatory_family_ids") is None or not form.get("tests"):
        return None
    if decision_floor(confirmatory, run_count) is not None:
        return (
            "Equivalence within 3 dB (secondary): no label is issued below the decision floor; the two "
            "one-sided p values and the 90% intervals are reported descriptively."
        )
    counts: dict[str, int] = {}
    total = 0
    also_within = 0
    for family_id in confirmatory_family_order(confirmatory):
        family = (form.get("families") or {}).get(family_id) or {}
        for label in family.get("equivalence_labels", {}).values():
            counts[label] = counts.get(label, 0) + 1
            total += 1
        also_within += len(family.get("effect_detected_and_equivalent") or [])
    if not total:
        return None
    parts = [
        f"{counts[key]} {EQUIVALENCE_LABEL_WORDS[key]}"
        + (f" ({also_within} of them also within ±3 dB)" if key == "effect_detected" and also_within else "")
        for key in ("effect_detected", "equivalent_within_3_db", "inconclusive", "not_applicable", "not_evaluable")
        if counts.get(key)
    ]
    return (
        f"Equivalence within 3 dB (secondary, test by test, no multiplicity correction): of the {total} "
        "confirmatory tests, " + ", ".join(parts) + "."
    )


def not_supported_sentences(confirmatory: dict | None, run_count: int | None = None) -> list[str]:
    """one sentence per component that is not supported (or not evaluable)."""

    form = raw_form(confirmatory)
    below = decision_floor(confirmatory, run_count)
    if below is not None:
        return [
            f"No hypothesis decision is issued: {below} Runs were analysed and decisions need at least "
            f"{MAIN_DECISION_MINIMUM_RUNS}. Every effect, interval and Holm-adjusted p in the tables is "
            "reported descriptively."
        ]
    out: list[str] = []
    for family_id in confirmatory_family_order(confirmatory):
        tests = (form.get("tests") or {}).get(family_id) or {}
        family = (form.get("families") or {}).get(family_id) or {}
        recording = recording_mid_sentence(FAMILY_PLAIN[family_id]["recording"])
        for component_id, test in ordered_tests(tests):
            decision = (family.get("decisions") or {}).get(component_id)
            label = verdict_label(decision, test.get("status"))
            if label == "Supported":
                continue
            rate = _hz(test.get("active_condition_hz"))
            where = f"{rate} Hz, {region_words(test)}" if "region_id" in test else f"{rate} Hz"
            if label == "Not supported":
                out.append(
                    f"{family_id}, {where} ({recording}): not supported. The effect was "
                    f"{_fmt(test.get('mean_difference_db'))} dB (95% CI {_interval(test.get('confidence_interval_95_db'))}), "
                    f"Holm-adjusted p {p_relation((family.get('adjusted_p_values') or {}).get(component_id))}."
                )
            else:
                out.append(
                    f"{family_id}, {where} ({recording}): {label.lower()} "
                    f"({str(test.get('status') or family.get('status') or 'no result').replace('_', ' ')})."
                )
    return out


def run_order_table(confirmatory: dict | None, run_count: int | None = None) -> dict | None:
    """one table of the Run-level independence (run-order) checks."""

    form = raw_form(confirmatory)
    regional = _form_is_regional(form)
    rows: list[list[str]] = []
    for family_id in FAMILY_ORDER:
        tests = (form.get("tests") or {}).get(family_id) or {}
        # D-178 (stats-review S-F4): an exploratory family's rows are marked so.
        family_cell = f"{family_id} (exploratory)" if is_exploratory_family(confirmatory, family_id) else family_id
        for component_id, test in ordered_tests(tests):
            check = test.get("run_order_check") or {}
            lag1 = (check.get("lag1_autocorrelation") or {}).get("r")
            trend = (check.get("trend") or {}).get("p_value")
            if not check:
                continue
            reasons = []
            if check.get("status") != "complete":
                # R3: an unevaluable check is named as such; its stored flags are not read as findings.
                reasons.append("not evaluable (counts as tripped)")
            else:
                if check.get("lag1_tripped"):
                    reasons.append("positive lag-1 correlation")
                if check.get("trend_tripped"):
                    reasons.append("trend over the Runs")
            rows.append(
                [
                    family_cell,
                    _hz(test.get("active_condition_hz")),
                    *([region_words(test)] if regional else []),
                    _fmt(lag1, 3),
                    _p(trend),
                    "Yes: " + " and ".join(reasons) if check.get("tripped") else "No",
                    basis_label(test.get("analysis_basis"), run_count),
                ]
            )
    if not rows:
        return None
    w = run_wording(run_count)
    # PM pm162 (Q2/S4): one plain note per distinct trigger limit the saved checks carry.
    limit_notes = list(dict.fromkeys(
        str(test["run_order_check"]["trigger_limit_note"])
        for family_id in FAMILY_ORDER
        for test in ((form.get("tests") or {}).get(family_id) or {}).values()
        if (test.get("run_order_check") or {}).get("trigger_limit_note")
    ))
    return {
        "table_id": "run-order-checks",
        "title": f"Run-level independence check: was the {w.runs}-Run or the pair-mean test used?",
        "columns": [
            "Family",
            "Refresh rate (Hz)",
            *(["Region"] if regional else []),
            "Lag-1 correlation of neighbouring Runs",
            "Trend p-value",
            "Check tripped?",
            "Basis used",
        ],
        "rows": rows,
        "notes": [
            ("The check is made separately for each test in its own recording and region. Only a positive "
             if regional else "The check is made separately for each test in its own recording. Only a positive ")
            + f"lag-1 correlation above +0.3, or a significant trend, switches that test to the {w.pairs} "
            "reversal-pair means; a negative correlation does not (D-81).",
            *limit_notes,
            *([
                "Rows marked (exploratory) are the third-harmonic tests (D-178): the check is made and its basis "
                "used in the same way, but those tests decide nothing."
            ] if exploratory_family_order(confirmatory) else []),
        ],
    }


#: the bound is the upper end of the
#: two-sided 95% interval already shown in the family tables, and is labelled exactly so.
UPPER_END_LABEL: Final[str] = (
    "Largest interference compatible with the data: upper end of the two-sided 95% interval (dB)"
)


#: The SD-card sample rate: the ADS1299's sinc3 filter has its first null here (card path, 250 rows
#: per board second). Used only when a saved registry does not state its sampling paths.
CARD_FILTER_NULL_HZ: Final[float] = 250.0


def _nominal_physical_hz(component_id: object) -> float | None:
    match = re.fullmatch(r"condition_(\d+)_h(\d+)", str(component_id or ""))
    return float(int(match.group(1)) * int(match.group(2))) if match else None


def near_null_component_ids(registry: dict | None) -> set[str]:
    """The components next to the converter's filter null (stats-review S2).

    Selected by NOMINAL ranking (refresh-rate label x harmonic, from the component id): every
    component at the nearest nominal frequency below the SD-card sample rate and at the nearest
    above it, which is 80 Hz x 3 and 120 Hz x 2 (nominally 240 Hz) and 90 Hz x 3 (270 Hz). The
    selection therefore does not depend on whether two saved physical frequencies are equal; every
    frequency the caveat words is still read from the saved registry and rows.
    """

    components = list((registry or {}).get("components") or [])
    null_hz = ((registry or {}).get("sampling_paths_hz") or {}).get("sd") or CARD_FILTER_NULL_HZ
    nominal = {
        str(c.get("component_id")): value
        for c in components
        if (value := _nominal_physical_hz(c.get("component_id"))) is not None
    }
    below = [f for f in nominal.values() if f < null_hz]
    above = [f for f in nominal.values() if f > null_hz]
    chosen = {max(below)} if below else set()
    chosen |= {min(above)} if above else set()
    return {cid for cid, f in nominal.items() if f in chosen}


def _near_hz(value: float) -> str:
    return f"{round(float(value), 2):g} Hz"


def _near_words(values: list[float]) -> str:
    """The saved values in ascending order, each printed form once: "A", "A and B", "A, B and C"."""

    words = list(dict.fromkeys(_near_hz(v) for v in sorted(values)))
    return ", ".join(words[:-1]) + " and " + words[-1] if len(words) > 1 else "".join(words)


def d82c_table(d82c: dict | None, registry: dict | None = None) -> dict | None:
    """A2: upper confidence bound beside the minimum detectable amplitude.

    ``registry`` is the saved component registry of the same analysis; the near-null caveat
    selects and words its frequencies from it (S2). Without it the caveat selects by the nominal
    order of the component ids (the same components) and names no physical frequency.
    """

    rows_in = (d82c or {}).get("rows") or []
    if not rows_in:
        return None
    # D-149: rows saved per test carry a region; keyed on family, rate AND region. An output
    # saved before D-149 (no region) is keyed and shown as before.
    regional = any("region_id" in r for r in rows_in)
    regions = REGION_ORDER if regional else (None,)
    by_key = {(r.get("family_id"), r.get("active_condition_hz"), r.get("region_id")): r for r in rows_in}
    # D-178: rows saved with an exploratory role are named so (never read as confirmatory).
    exploratory_ids = {r.get("family_id") for r in rows_in if r.get("analysis_role") == "exploratory"}
    rows: list[list[str]] = []
    for family_id in FAMILY_ORDER:
        recording = RECORDING_LABEL[FAMILY_PLAIN[family_id]["recording"]]
        family_cell = f"{family_id} (exploratory)" if family_id in exploratory_ids else family_id
        for region_id in regions:
            region_cell = [REGION_PLAIN[region_id]] if regional else []
            ub = [family_cell, recording, *region_cell, UPPER_END_LABEL]
            mda = [family_cell, recording, *region_cell, "Minimum detectable amplitude (µV)"]
            for rate in REFRESH_RATES_HZ:
                row = by_key.get((family_id, rate, region_id)) or {}
                if row.get("status") == "evaluable":
                    ub.append(_fmt(row.get("upper_confidence_bound_db")))
                else:
                    ub.append("not evaluable")
                if row.get("mda_status") == "evaluable":
                    mda.append(_fmt(row.get("minimum_detectable_amplitude_uv"), 3))
                elif row.get("mda_status") == "not_computed":
                    mda.append("not computed")
                else:
                    mda.append("not evaluable")
            rows.extend([ub, mda])
    # S2: the near-null components come from the saved registry's physical frequencies, never from
    # exact nominal target values (which the declared display rates move).
    if registry and registry.get("components"):
        near_ids = near_null_component_ids(registry)
        physical_by_id = {
            str(c.get("component_id")): c.get("physical_frequency_hz") for c in registry.get("components") or []
        }
    else:
        near_ids = near_null_component_ids({"components": [{"component_id": r.get("component_id")} for r in rows_in]})
        physical_by_id = {}
    null_hz = ((registry or {}).get("sampling_paths_hz") or {}).get("sd") or CARD_FILTER_NULL_HZ
    blind_rows = [
        row for row in rows_in
        if row.get("mda_status") == "evaluable"
        and isinstance(row.get("minimum_detectable_amplitude_uv"), (int, float))
        and str(row.get("component_id")) in near_ids
    ]
    blind_mda_mv = sorted(float(row["minimum_detectable_amplitude_uv"]) / 1000.0 for row in blind_rows)
    blind_targets = [
        float(row["mda_target_hz"]) for row in blind_rows
        if isinstance(row.get("mda_target_hz"), (int, float)) and not isinstance(row.get("mda_target_hz"), bool)
    ]
    blind_physical = [
        float(physical_by_id[str(row.get("component_id"))]) for row in blind_rows
        if isinstance(physical_by_id.get(str(row.get("component_id"))), (int, float))
    ]
    _targets_words = _near_words(blind_targets)
    _source_words = (
        "come from " + _near_words(blind_physical) + ", next to"
        if blind_physical else "come from harmonics next to"
    )
    blind_sentence = (
        f" The {_targets_words} targets {_source_words} the converter's own filter null at "
        f"{float(null_hz):g} Hz, so their minimum detectable amplitudes are {_fmt(blind_mda_mv[0], 1)}"
        f"\u2013{_fmt(blind_mda_mv[-1], 1)} mV and those tests are practically blind."
        if blind_mda_mv
        else ""
    )
    return {
        "table_id": "compatible-interference",
        "title": "The largest interference compatible with the data, beside the smallest this setup could detect",
        "columns": ["Family", "Recording", *(["Region"] if regional else []), "Quantity", "72 Hz", "80 Hz", "90 Hz", "120 Hz"],
        "rows": rows,
        "notes": [
            "The first row of each pair is the upper end of the two-sided 95% interval of the effect "
            "already shown in the family tables, in dB of power: the largest interference compatible "
            "with the data. A non-significant test does not show that a refresh rate is safe. The "
            "minimum detectable amplitude is the electrode-referred amplitude (µV) at which the "
            "interference would exceed the noise floor by the 3 dB detection criterion; the two are "
            "not converted into one another." + blind_sentence
            + (
                " Each region has its own pair of rows (whole head; Fp1 and Fp2), and its minimum detectable "
                "amplitude comes from that region's own noise floor; 'not computed' means this saved analysis "
                "holds no noise floor for that region."
                if regional else ""
            ),
        ],
    }


def amplitude_display(value_uv: object) -> str:
    """pm574 C1: a minimum detectable amplitude to three significant figures, with its unit.

    Below 1000 µV it prints in µV ("0.293 µV", "115 µV"); from 1000 µV it prints in mV
    ("23.9 mV"). Display rounding only; the saved value is unchanged.
    """

    if isinstance(value_uv, bool) or not isinstance(value_uv, (int, float)) or not math.isfinite(float(value_uv)):
        return "—"
    value = float(value_uv)
    rounded_uv = float(f"{value:.3g}")
    unit, shown = ("mV", rounded_uv / 1000.0) if abs(rounded_uv) >= 1000.0 else ("µV", rounded_uv)
    if shown == 0:
        return f"0 {unit}"
    digits = max(0, 2 - int(math.floor(math.log10(abs(shown)))))
    return f"{shown:.{digits}f} {unit}"


def chain_gains_db(d44: dict | None) -> dict:
    """pm575 item 3: the modelled chain gain (dB) at each component's physical frequency, per
    recording, as saved by the analysis (D-44: ADS1299 sinc3; the live stream adds the
    two-sample average). Keyed by (component_id, recording); read only."""

    gains: dict = {}
    for row in (d44 or {}).get("rows") or []:
        for recording, rail in (row.get("rails") or {}).items():
            value = (rail or {}).get("modelled_gain_db")
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                gains[(row.get("component_id"), recording)] = float(value)
    return gains


def d82c_tables(d82c: dict | None, registry: dict | None = None, gains: dict | None = None) -> list[dict]:
    """pm574 C1: Table 24 as two tables, one per unit -- the upper ends in dB, the minimum
    detectable amplitudes in µV or mV (three significant figures, unit in each cell).

    The rows, the wording of each quantity and the near-null note are ``d82c_table``'s
    (code reuse); only the layout and the amplitude display change.
    """

    combined = d82c_table(d82c, registry)
    if not combined:
        return []
    columns = list(combined["columns"])
    quantity = columns.index("Quantity")
    keys = columns[:quantity]
    rates = columns[quantity + 1:]
    upper_rows = [row[:quantity] + row[quantity + 1:] for row in combined["rows"] if row[quantity] == UPPER_END_LABEL]
    mda_rows = [row for row in combined["rows"] if row[quantity] != UPPER_END_LABEL]
    rows_in = {(r.get("family_id"), r.get("active_condition_hz"), r.get("region_id")): r for r in (d82c or {}).get("rows") or []}
    regional = "Region" in keys
    amplitude_rows = []
    for row in mda_rows:
        family_id = str(row[0]).removesuffix(" (exploratory)")
        region_id = next((rid for rid, words in REGION_PLAIN.items() if regional and words == row[2]), None)
        cells = []
        for offset, rate in enumerate(REFRESH_RATES_HZ):
            saved = rows_in.get((family_id, rate, region_id)) or {}
            text = row[quantity + 1 + offset]
            if saved.get("mda_status") == "evaluable":
                text = amplitude_display(saved.get("minimum_detectable_amplitude_uv"))
                gain = (gains or {}).get((saved.get("component_id"), saved.get("recording")))
                if gain is not None:
                    text += f"; gain {gain:.1f} dB"
            cells.append(text)
        amplitude_rows.append(row[:quantity] + cells)
    blind = ""
    for part in combined["notes"][0].split(". "):
        if "practically blind" in part:
            blind = " " + part.strip().rstrip(".") + "."
    note = (
        "Each cell is the minimum detectable amplitude: the electrode-referred amplitude at which the "
        "interference would exceed the noise floor by the 3 dB detection criterion, shown in µV, or in mV "
        "from 1000 µV, to three significant figures. It is not converted into the dB bound of the previous "
        "table."
        + (
            " Beside each amplitude is the chain's modelled gain at that component's physical frequency, "
            "as saved by the analysis: the ADS1299 sinc3 filter response, and for the live stream also its "
            "two-sample averaging. A component near the filter's null at 250 Hz is attenuated by tens of dB, "
            "which is why the detectable amplitude runs from well under 1 µV to tens of mV."
            if gains else ""
        )
        + blind
        + (
            " Each region has its own row (whole head; Fp1 and Fp2), with its own noise floor; 'not computed' "
            "means this saved analysis holds no noise floor for that region."
            if regional else ""
        )
    )
    return [
        {
            "table_id": "compatible-interference",
            "title": "The largest interference compatible with the data (upper end of the two-sided 95% interval, dB)",
            "columns": [*keys, *rates],
            "rows": upper_rows,
            "notes": [
                "Each cell is the upper end of the two-sided 95% interval of the effect already shown in "
                "the family tables, in dB of power: the largest interference compatible with the data. A "
                "non-significant test does not show that a refresh rate is safe. The smallest interference "
                "this setup could detect is in the next table, in µV or mV; the two are not converted into one another."
            ],
        },
        {
            "table_id": "minimum-detectable-amplitude",
            "title": "The smallest interference this setup could detect (minimum detectable amplitude)",
            "columns": [*keys, *rates],
            "rows": amplitude_rows,
            "notes": [note],
        },
    ]


#: Plain wording for the saved ``reading`` of one supporting row. The reading itself is decided
#: and saved by the analysis stage (``experiment1_card_rise_ci_reading.v1``) from two confidence
#: intervals; the report only names it. There are no ratio cut-offs anywhere.
READING_WORDS: Final[dict[str, str]] = {
    "folding": "folding",
    "both": "both",
    "genuine signal": "genuine signal",
    "card larger": "card larger",
    "folding: card lower": "folding: card lower",
}


def reading_words(saved_reading: object) -> str:
    """The saved reading in plain words; a missing reading prints as a dash."""

    return READING_WORDS.get(str(saved_reading), "—") if saved_reading else "—"


def displayed_reading(test: dict) -> str:
    """pm574 C3: the Reading cell of one supporting row: the saved reading, in words."""

    # stats-review F1 (pm574): the "no difference shown" rule changes the saved reading rule and is a
    # decision for the human researcher; until he decides, the saved reading is shown as saved and the
    # note discloses what 'genuine signal' covers.
    return reading_words(test.get("reading"))


def rank_check_disagreement_paragraph(saved: dict | None, *, below_floor: int | None = None) -> str:
    """4b: name where the rank-based check disagrees with the primary verdict (saved list).

    ``below_floor`` (stats-review F3): the analysed Run count when it is below the decision
    floor; then there is no primary decision to disagree with.
    """

    if below_floor is not None:
        return (
            f"No primary decision is issued at {below_floor} Runs (decisions need at least "
            f"{MAIN_DECISION_MINIMUM_RUNS}), so the rank-based check is not compared with one."
        )
    if not isinstance(saved, dict) or "disagreements" not in saved:
        return (
            "Where the rank-based check disagrees with the primary verdict: not available in this "
            "saved analysis."
        )
    alpha = saved.get("alpha")
    level = f"{float(alpha) * 100:g}%" if isinstance(alpha, (int, float)) else "5%"
    items = []
    for entry in saved.get("disagreements") or []:
        component = str(entry.get("component_id", ""))
        parts = component.split("_")
        where = (
            f"{parts[1]} Hz, harmonic {parts[2].lstrip('h')}"
            if len(parts) == 3 and parts[0] == "condition"
            else component
        )
        if "region_id" in entry:  # D-149: saved per test (rate x region)
            where += f", {REGION_PLAIN.get(str(entry.get('region_id')), '—')}"
        items.append(
            f"{entry.get('family_id')}, {where}, {recording_mid_sentence(str(entry.get('recording')))} "
            f"(Holm-adjusted p {p_relation(entry.get('rank_check_holm_adjusted_p'))}; primary verdict "
            f"{verdict_label(entry.get('primary_verdict')).lower()}, rank check "
            f"{verdict_label(entry.get('rank_check_verdict')).lower()})"
        )
    head = (
        f"Where the rank-based check disagrees with the primary verdict at the Holm {level} level: "
        + ("none." if not items else "; ".join(items) + ".")
    )
    not_compared = saved.get("families_not_compared") or []
    if not_compared:
        head += " Not compared (rank-check result not evaluable): " + "; ".join(
            f"{entry.get('family_id')} ({str(entry.get('reason', 'unknown')).replace('_', ' ')})"
            for entry in not_compared
        ) + "."
    else:
        head += " Every family was compared."
    count = saved.get("compared_test_count")
    if isinstance(count, int) and not isinstance(count, bool):  # D-149 (schema v2)
        head += f" Tests compared: {count}."
    return head


def difference_of_differences_table(dod: dict | None, run_count: int | None = None) -> tuple[dict | None, list[str]]:
    """A4: live rise minus card rise, only where the card is clean at that position."""

    form = ((dod or {}).get("by_form") or {}).get(DECIDING_FORM) or {}
    tests = form.get("tests") or {}
    if not tests:
        return None, []
    rows: list[list[str]] = []
    skipped: list[str] = []
    for component_id, test in sorted(
        tests.items(),
        key=lambda item: (item[1].get("beside_family_id") or "", int(item[1].get("active_condition_hz") or 0)),
    ):
        family_id = test.get("beside_family_id")
        rate = _hz(test.get("active_condition_hz"))
        if str(test.get("status", "")).startswith("not_applicable_card_not_clean"):
            skipped.append(
                f"{family_id}, {rate} Hz: not shown, because the SD card is not screened clean at "
                f"{_hz(test.get('live_target_hz'))} Hz for this component."
            )
            continue
        if test.get("status") != "complete":
            skipped.append(
                f"{family_id}, {rate} Hz: not evaluable ({str(test.get('status')).replace('_', ' ')})."
            )
            continue
        interval = test.get("confidence_interval_95_db")
        rows.append(
            [
                str(family_id),
                rate,
                _hz(test.get("live_target_hz")),
                _fmt(test.get("mean_live_rise_db")),
                _fmt(test.get("mean_card_rise_db")),
                _fmt(test.get("mean_difference_db")),
                _interval(interval),
                _p(test.get("p_value")),
                _interval(test.get("card_rise_confidence_interval_95_db")),
                displayed_reading(test),
            ]
        )
    if not rows:
        return None, skipped
    table = {
        "table_id": "difference-of-differences",
        "title": "Supporting test beside H2a: the live rise minus the SD-card rise",
        "columns": [
            "Beside family",
            "Refresh rate (Hz)",
            "Fold position (Hz)",
            "Live rise (dB)",
            "SD-card rise (dB)",
            "Difference (dB)",
            "95% confidence interval (dB)",
            "One-sided p (not adjusted)",
            "SD-card rise 95% confidence interval (dB)",
            "Reading",
        ],
        "rows": rows,
        "notes": [
            "A rise is power with the headset at that refresh rate minus power at the safe "
            "rates, each in its own recording. Supporting only: no decision is issued and "
            "no multiplicity adjustment is applied. Listed only where the SD card is screened "
            "clean at the live fold position. 'Reading' is a description of two saved 95% confidence "
            "intervals, not a further test: 'folding' (the difference interval is above zero and the "
            "SD-card rise interval includes zero), 'both' (the difference interval is above zero and "
            "the SD-card rise interval is above zero), 'genuine signal' (the difference interval "
            "includes zero; this is assigned whenever it does, including where neither recording rose "
            "or both fell, so it does not by itself show a rise), 'card larger' (the difference interval is below zero) or 'folding: card lower' "
            "(the difference interval is above zero and the SD-card rise interval is wholly below "
            "zero), a fourth description of folding: the rise is specific to the live stream. The SD-card rise "
            f"interval uses the same basis ({run_wording(run_count).runs} Runs or {run_wording(run_count).pairs} pair means) as the difference interval."
            ,
        ],
    }
    return table, skipped


def _dependence_definition_note(per_run: int | None, nominal: int | None) -> str:
    """pm590: what the dependence table is computed on and what each column means (caption only)."""

    m = f"{per_run} epochs" if per_run else "the same number of epochs"
    per_rate = f"{per_run // 4} times" if per_run and per_run % 4 == 0 else "equally often"
    cap = f"the {nominal} epochs counted" if nominal else "the number of epochs counted"
    return (
        f"What the table is computed on: the cluster is the Run, with {m} nested in each. The per-epoch "
        "variable is the whole-head power in dB at the component's target frequency on that recording "
        f"(the raw data form that decides). By the protocol design each of the four refresh rates occurs {per_rate} in every Run, so a "
        "refresh-rate effect falls within Runs, not between them. Condition means are removed before both "
        "columns: for the lag-1 correlation each epoch is centred on its own Run's mean for its refresh rate, "
        "for the ICC on the campaign-wide mean for its refresh rate. The ICC is the one-way random-effects "
        "ICC(1) with Runs as groups, (MSB - MSW) / (MSB + (m - 1) MSW); a negative estimate is shown as "
        f"computed, and the effective number is capped at {cap}. The ICC is a shared Run-level offset (cap, "
        "gel, drift); the lag-1 correlation is epoch-to-epoch similarity around the Run's own mean (which includes drift within the Run). Limitation: "
        "because condition means are removed, a refresh-rate effect that is the same in every Run does not "
        "enter either column; were they not removed, a real refresh-rate effect would raise within-Run "
        "variance, lower the ICC and raise the effective number. The table is descriptive and decides "
        "nothing: the tests use one value per Run, or per reversal pair."
    )


def slice_dependence_table(
    slice_dep: dict | None, run_count: int | None = None, targets: dict | None = None
) -> dict | None:
    """A9 /: epoch-level dependence, descriptive only."""

    comps = (slice_dep or {}).get("components") or {}
    if not comps:
        return None
    rows: list[list[str]] = []

    def order(component_id: str) -> tuple[int, int]:
        parts = component_id.split("_")
        return int(parts[2][1:]), int(parts[1])

    for component_id in sorted(comps, key=order):
        for recording in ("sd", "wireless"):
            cell = (comps[component_id] or {}).get(recording) or {}
            if cell.get("status") != "complete":
                why = str(cell.get("reason") or cell.get("status") or "no result saved").replace("_", " ")
                rows.append([component_id, RECORDING_LABEL[recording], *([f"n/a: {why}"] * 4)])
                continue
            rows.append(
                [
                    component_id.replace("condition_", "").replace("_h", " Hz, harmonic "),
                    RECORDING_LABEL[recording],
                    _fmt(cell.get("lag1_autocorrelation"), 3),
                    _fmt(cell.get("icc_between_runs"), 3),
                    _fmt(cell.get("effective_independent_slices_total"), 0),
                    str(cell.get("nominal_slices_total", "—")),
                ]
            )
    effective = [
        float(cell.get("effective_independent_slices_total"))
        for comp in comps.values()
        for cell in (comp or {}).values()
        if isinstance(cell, dict)
        and cell.get("status") == "complete"
        and isinstance(cell.get("effective_independent_slices_total"), (int, float))
    ]
    count_sentence = (
        # pm581 F4: the range as printed in the table (whole epochs), not rounded to hundreds.
        f"Counting epochs as independent would have given the tests "
        f"{min(effective):,.0f}\u2013{max(effective):,.0f} effective "
        f"observations instead of {run_wording(run_count).runs} Runs (the effective numbers in this table), which would make "
        "the evidence look far stronger than it is. That is not done: epochs from one Run share "
        "the same cap, gel and drift, so the Run (or the reversal pair) is the independent unit. "
        if effective
        else "Counting epochs as independent would have made the evidence look stronger than it is, so it is not done. "
    )
    # pm575 item 3: the formula, and which rows are the same data.
    # Two rows whose target frequencies on one recording lie within 0.1 Hz (the epoch's frequency
    # resolution) read the same spectral bins: they are the same data.
    same_groups: list[str] = []
    for recording in ("sd", "wireless"):
        placed = sorted(
            (float(targets[(component_id, recording)]), component_id)
            for component_id in comps
            if (component_id, recording) in (targets or {})
            and ((comps[component_id] or {}).get(recording) or {}).get("status") == "complete"
        )
        group: list[tuple[float, str]] = []
        for hz, component_id in [*placed, (float("inf"), "")]:
            if group and hz - group[0][0] > 0.1:
                if len(group) > 1:
                    same_groups.append(
                        " and ".join(
                            c.replace("condition_", "").replace("_h", " Hz, harmonic ") for _, c in group
                        )
                        + f" ({RECORDING_LABEL[recording]}, target about {group[0][0]:.2f} Hz)"
                    )
                group = []
            group.append((hz, component_id))
    lags = [
        float(cell.get("lag1_autocorrelation"))
        for comp in comps.values() for cell in (comp or {}).values()
        if isinstance(cell, dict) and cell.get("status") == "complete"
        and isinstance(cell.get("lag1_autocorrelation"), (int, float))
    ]
    per_run = next(
        (
            cell.get("slices_per_run") for comp in comps.values() for cell in (comp or {}).values()
            if isinstance(cell, dict) and cell.get("slices_per_run")
        ),
        None,
    )
    nominal = max(
        (
            int(cell["nominal_slices_total"]) for comp in comps.values() for cell in (comp or {}).values()
            if isinstance(cell, dict) and isinstance(cell.get("nominal_slices_total"), (int, float))
        ),
        default=None,
    )
    m_words = f"m = {per_run} epochs per Run" if per_run else "m epochs per Run"
    formula_note = (
        "How the effective number is worked out: the Runs times M / (1 + (M - 1) x ICC), the "
        "design effect of the between-Run share (ICC), where " + m_words + " and M = m x (1 - r) / (1 + r) "
        "with r the lag-1 correlation, counted only when it is positive (a zero or negative r leaves M = m); a "
        "negative ICC counts as 0. "
        + (
            f"Here every lag-1 correlation is at most {max(lags):.3f}, so the number is driven by the ICC "
            "column, not the lag-1 column. "
            if lags and max(lags) < 0.3 else ""
        )
        + (
            "Rows with the same target frequency on a recording are the same data, so their values agree: "
            + "; ".join(same_groups) + "."
            if same_groups else ""
        )
    )
    return {
        "table_id": "slice-dependence",
        "title": "How dependent are neighbouring 10-second epochs? (descriptive only)",
        "columns": [
            "Component",
            "Recording",
            "Lag-1 correlation of epochs within a Run",
            "Share of variation between Runs (ICC)",
            "Effective number of independent epochs",
            "Epochs counted",
        ],
        "rows": rows,
        "notes": [
            count_sentence
            + "The tests therefore use one number per Run (or per reversal pair). Nothing in this "
            "table feeds any decision (D-80).",
            formula_note.strip(),
            _dependence_definition_note(per_run, nominal),
        ],
    }


FORM_LABELS: Final[tuple[tuple[str, str], ...]] = (
    ("raw", "Raw (decides)"),
    ("highpass_notch", "High-pass 1 Hz + notch 50 Hz (supporting)"),
    ("highpass_notch_lowpass40", "High-pass + notch + low-pass 40 Hz (supporting)"),
)


def forms_table(confirmatory: dict | None) -> dict | None:
    """the same tests on the three data forms, side by side (raw decides)."""

    by_form = (confirmatory or {}).get("by_form") or {}
    if not by_form.get(DECIDING_FORM):
        return None
    regional = _form_is_regional(by_form[DECIDING_FORM])
    rows: list[list[str]] = []
    exploratory_note = (
        " In the exploratory rows (third harmonics) each form gives the unadjusted p and beside it the "
        "saved p with Holm's adjustment within that family; both are exploratory and neither supports a claim."
        if exploratory_family_order(confirmatory) else ""
    )
    for family_id in FAMILY_ORDER:
        raw_tests = (by_form[DECIDING_FORM].get("tests") or {}).get(family_id) or {}
        family_cell = f"{family_id} (exploratory)" if is_exploratory_family(confirmatory, family_id) else family_id
        for component_id, raw_test in ordered_tests(raw_tests):
            row = [family_cell, _hz(raw_test.get("active_condition_hz")), *([region_words(raw_test)] if regional else [])]
            for form_id, _label in FORM_LABELS:
                form = by_form.get(form_id) or {}
                test = ((form.get("tests") or {}).get(family_id) or {}).get(component_id) or {}
                family = (form.get("families") or {}).get(family_id) or {}
                if str(test.get("status", "")).startswith("not_applicable"):
                    row.append("not applicable (above 40 Hz)")
                elif test.get("evaluable") is False or not test:
                    row.append("not evaluable")
                else:
                    adjusted = (family.get("adjusted_p_values") or {}).get(component_id)
                    if family.get("analysis_role") == "exploratory":
                        row.append(
                            f"{_fmt(test.get('mean_difference_db'))} dB, p {p_relation(test.get('p_value'))} (not adjusted), "
                            f"Holm p {p_relation(adjusted)} (both exploratory)"
                        )
                        continue
                    row.append(f"{_fmt(test.get('mean_difference_db'))} dB, Holm p {p_relation(adjusted)}")
            rows.append(row)
    if not rows:
        return None
    return {
        "table_id": "data-forms",
        "title": "The same tests on three forms of the data",
        "columns": ["Family", "Refresh rate (Hz)", *(["Region"] if regional else []), *[label for _, label in FORM_LABELS]],
        "rows": rows,
        "notes": [
            "Raw decides. The two filtered forms are supporting: they show whether the folded interference "
            "survives a typical laboratory pipeline. For the low-pass form, targets above 40 Hz are "
            "not applicable, because the filter removes them before analysis."
            + exploratory_note
        ],
    }


def low_pass_survival_sentence(confirmatory: dict | None, run_count: int | None = None) -> str:
    """R16: the one main-text sentence that replaces the three-forms table (now in Appendix A).

    Which folded targets lie at or below 40 Hz, and whether they survived the 40 Hz low-pass
    form. Read from the saved forms; nothing is recomputed.
    """

    by_form = (confirmatory or {}).get("by_form") or {}
    raw = by_form.get(DECIDING_FORM)
    low = by_form.get("highpass_notch_lowpass40")
    if not raw or not low:
        return "The comparison of the three data forms is in Appendix A."
    below = decision_floor(confirmatory, run_count)
    if below is not None:
        return (
            f"No decision is issued at {below} Runs (decisions need at least {MAIN_DECISION_MINIMUM_RUNS}), "
            "so no decision is carried across the data forms. The full comparison of the three data forms "
            "is in Appendix A."
        )
    inside: list[tuple[str, str]] = []
    supported_raw: list[tuple[str, str]] = []
    lost: list[tuple[str, str]] = []
    total = 0
    for family_id in confirmatory_family_order(confirmatory):
        raw_family = (raw.get("families") or {}).get(family_id) or {}
        low_family = (low.get("families") or {}).get(family_id) or {}
        for component_id, test in ordered_tests((raw.get("tests") or {}).get(family_id)):
            total += 1
            target = test.get("target_hz")
            if not isinstance(target, (int, float)) or target > 40:
                continue
            rate_words = f"{_hz(test.get('active_condition_hz'))} Hz"
            name = (family_id, f"{rate_words}, {region_words(test)}" if "region_id" in test else rate_words)
            inside.append(name)
            if verdict_label((raw_family.get("decisions") or {}).get(component_id), test.get("status")) != "Supported":
                continue
            supported_raw.append(name)
            low_test = ((low.get("tests") or {}).get(family_id) or {}).get(component_id) or {}
            # The supporting forms issue no verdict of their own; "still supported" means the
            # saved Holm-adjusted p of that form is below the family's alpha (descriptive).
            survived = (
                bool(low_test)
                and not str(low_test.get("status", "")).startswith("not_applicable")
                and low_test.get("evaluable") is not False
                and (low_family.get("descriptive_holm_below_alpha") or {}).get(component_id) is True
            )
            if not survived:
                lost.append(name)
    listing = "; ".join(f"{family} {rate}" for family, rate in inside) or "none"
    if not inside:
        return "No target lies at or below 40 Hz, so the 40 Hz low-pass form has nothing to test; the comparison of the three data forms is in Appendix A."
    kept = len(supported_raw) - len(lost)
    tail = (
        "none of them can carry over to the 40 Hz low-pass form"
        if not supported_raw
        else "all of them are still supported after the 40 Hz low-pass"
        if not lost
        else f"{kept} of them are still supported after the 40 Hz low-pass; not kept: "
        + "; ".join(f"{family} {rate}" for family, rate in lost)
    )
    return (
        f"{len(inside)} of the {total} {'tests have targets that' if _form_is_regional(raw) else 'targets'} "
        f"lie at or below 40 Hz ({listing}); the others are removed by the "
        f"low-pass filter and are not applicable there. Of those {len(inside)}, {len(supported_raw)} are supported "
        f"on the raw form and {tail}. The full comparison of the three data forms is in Appendix A."
    )
