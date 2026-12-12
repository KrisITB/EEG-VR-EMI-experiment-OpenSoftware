"""Rule-chosen text helpers for the results report (data accounting, mixed model).

Pure classifiers over already-saved analysis output plus fixed lookup text. Nothing
here fits a model, recomputes a p-value or chooses wording from an observed effect.

Stage B: the per-component "supported on the SD card" states
the wireless-context note, the harmonic-family patterns and the card-only run-order
outcomes that once required were deleted here. The six-family
confirmatory results are read directly from the saved
``confirmatory_families.v4.json`` by :mod:`eeg.reports.d78_view`.
"""

from __future__ import annotations

import re

from typing import Final

from .contracts import ReportError
from .formatting import P_VALUE_DISPLAY_FLOOR, p_relation
from .report_text import SIMULATED_RUN_COUNT, SIMULATION_APPENDIX, calibration_pointer, run_wording
from . import dependence_figures
from .calibration_figures import run_order_calibration_sentence


# ---------------------------------------------------------------------------
# Data-accounting cases (Section 5's "data-accounting table:
# expected/attempted/accepted/repeated/excluded"). Five states over the
# five named counts; every accepted-Run count below "expected" without a
# recorded exclusion is reported as still-incomplete rather than silently
# treated as a pass.
# ---------------------------------------------------------------------------
DATA_ACCOUNTING_COMPLETE_AS_EXPECTED = "complete_as_expected"
DATA_ACCOUNTING_REPEATED_TO_COMPLETION = "repeated_to_completion"
DATA_ACCOUNTING_INCOMPLETE_WITH_EXCLUSIONS = "incomplete_with_exclusions"
DATA_ACCOUNTING_INCOMPLETE_IN_PROGRESS = "incomplete_in_progress"
DATA_ACCOUNTING_NOT_EVALUABLE = "not_evaluable"

DATA_ACCOUNTING_CASES: Final[tuple[str, ...]] = (
    DATA_ACCOUNTING_COMPLETE_AS_EXPECTED,
    DATA_ACCOUNTING_REPEATED_TO_COMPLETION,
    DATA_ACCOUNTING_INCOMPLETE_WITH_EXCLUSIONS,
    DATA_ACCOUNTING_INCOMPLETE_IN_PROGRESS,
    DATA_ACCOUNTING_NOT_EVALUABLE,
)

def data_accounting_text(run_count: int | None = None) -> dict[str, str]:
    """The fixed sentence for each data-accounting case, worded for the planned Run count."""

    runs = run_wording(run_count).runs
    return {
        DATA_ACCOUNTING_COMPLETE_AS_EXPECTED: (
            "Every expected Run was attempted once and accepted on that first attempt, "
            "with no repeats and no exclusions."
        ),
        DATA_ACCOUNTING_REPEATED_TO_COMPLETION: (
            f"The expected {runs} accepted Runs were reached, but some slots were repeated: "
            "an earlier attempt at a repeated slot was preserved as a failed attempt "
            "rather than deleted, and the slot was repeated from its first epoch until "
            "it produced an accepted attempt (Section 3, Run acceptance and replacement)."
        ),
        DATA_ACCOUNTING_INCOMPLETE_WITH_EXCLUSIONS: (
            f"Fewer than the expected {runs} Runs are currently accepted, and some "
            "attempts were excluded rather than repaired -- a failed or incomplete "
            "attempt is preserved and marked excluded, never silently dropped or "
            "patched by removing selected channels, samples, or epochs."
        ),
        DATA_ACCOUNTING_INCOMPLETE_IN_PROGRESS: (
            f"Fewer than the expected {runs} Runs are currently attempted or accepted, and "
            "no attempt has yet been marked excluded: data collection for this dataset "
            "has not yet reached its expected scope. This is a still-in-progress state, "
            "not a quality failure."
        ),
        DATA_ACCOUNTING_NOT_EVALUABLE: (
            "The data-accounting counts for this dataset are missing or malformed "
            f"(a required count is absent, negative, or exceeds the expected {runs}), so the "
            "data-accounting state cannot be classified. This is reported explicitly "
            "as not evaluable rather than assumed complete."
        ),
    }


#: The sentences at the configured study count.
DATA_ACCOUNTING_TEXT: Final[dict[str, str]] = data_accounting_text()


NO_REPEAT_REASON_SENTENCE = " The saved record does not state why the slots were repeated."


def _attempt_number(text: object) -> int | None:
    match = re.fullmatch(r"attempt_(\d+)", str(text or ""))
    return int(match.group(1)) if match else None


def _outcome_reason(outcome: dict | None) -> str | None:
    """Plain-English own-attempt failure from a saved acceptance-outcome row, or None when it did not fail."""

    if not isinstance(outcome, dict):
        return None
    code = str((outcome.get("acceptance") or {}).get("reason_code") or "")
    if outcome.get("import_outcome") not in (None, "matched", "already_imported"):
        text = str(outcome.get("import_rerecord_reason_text") or outcome.get("import_reason") or "").strip().rstrip(".")
        label = "card not imported" + (f": {text}" if text else "")
        detail = str(outcome.get("import_reason_code") or code)
        return f"{label} ({detail})" if detail else label
    if outcome.get("status") == "qc_failed" or outcome.get("qc_overall_status") == "failed":
        return "quality check failed" + (f" ({code})" if code else "")
    return None


def _accepted_detail(outcome: dict | None) -> str:
    if not isinstance(outcome, dict) or outcome.get("qc_overall_status") != "passed":
        return "accepted"
    # "together with its pair partner" only where the saved outcome says the Run waited for its partner
    if outcome.get("status") == "accepted_pending_partner" or (outcome.get("acceptance") or {}).get("reason_code") == "qc_passed_waiting_for_pair_partner":
        return "accepted (quality check passed, accepted together with its pair partner)"
    return "accepted (quality check passed)"


def repeated_attempt_sentence(
    runs: list | None, pair_attempts: list | None, outcomes: list | None = None
) -> str | None:
    """pm574 A4: every repeated attempt by name, each with its reason from the saved record.

    The repeated attempts of a slot are the attempts numbered below its accepted attempt. A reason is
    the saved re-record row for that attempt (its kind and recorded text). An attempt of the other Run
    of a reversal pair that was re-recorded is named as set aside with its pair, citing the attempt
    whose failure did it. Any other repeated attempt is named as having no reason in the saved record.
    ``outcomes`` (optional) are the saved acceptance-outcome rows (``acceptance_outcomes.v1.jsonl``): an
    attempt with no re-record row but its own saved failure (a failed quality check, a card that would not
    import, e.g. a lost marker) is named with that reason before any pair-partner reason, and the accepted
    attempt of every Run is listed with its saved outcome. Read-only: nothing is inferred beyond those saved
    fields. ``None`` when nothing can be listed.
    """

    from eeg.pair_rerecord import SYSTEM_OPERATOR, row_kind

    rows = [r for r in pair_attempts or [] if isinstance(r, dict) and r.get("attempt_key")]
    by_key = {str(r["attempt_key"]): r for r in rows}
    last_outcome: dict[str, dict] = {}
    for o in outcomes or []:
        if isinstance(o, dict) and o.get("run_id") and o.get("attempt_id"):
            last_outcome[f"{o['run_id']}_{o['attempt_id']}"] = o
    items: list[str] = []
    accepted_items: list[str] = []
    for run in runs or []:
        if not isinstance(run, dict):
            continue
        run_id = str(run.get("run_id") or "")
        accepted = _attempt_number(run.get("accepted_attempt"))
        run_match = re.fullmatch(r"run_(\d+)", run_id)
        if accepted is None or run_match is None:
            continue
        pair_number = (int(run_match.group(1)) + 1) // 2
        accepted_key = f"{run_id}_attempt_{accepted:02d}"
        accepted_items.append(f"{accepted_key}: " + _accepted_detail(last_outcome.get(accepted_key)))
        for number in range(1, accepted):
            key = f"{run_id}_attempt_{number:02d}"
            row = by_key.get(key)
            if row is not None:
                reason = str(row.get("reason_text") or "").strip().rstrip(".")
                kind = row_kind(row)
                if reason.lower().startswith(kind.lower()):
                    text = reason
                else:
                    text = kind + (f" ({reason})" if reason else "")
                operator = str(row.get("operator") or "").strip()
                if operator and operator != SYSTEM_OPERATOR:
                    text += f", set aside by {operator}"
                items.append(f"{key}: {text}")
                continue
            own = _outcome_reason(last_outcome.get(key))
            if own is not None:
                items.append(f"{key}: {own}")
                continue
            partners = [
                r for r in rows
                if str(r.get("pair_id") or "").endswith(f"pair-{pair_number:02d}")
                and not str(r["attempt_key"]).startswith(run_id + "_")
            ]
            # the partner Run's attempt of the same recording round, when it is the one that failed
            partner = next((r for r in partners if str(r["attempt_key"]).endswith(f"_attempt_{number:02d}")), None) or next(iter(partners), None)
            if partner is not None:
                items.append(
                    f"{key}: set aside with its reversal pair, which was recorded again after "
                    f"{partner['attempt_key']} failed ({row_kind(partner)})"
                )
            else:
                items.append(f"{key}: no reason is stated in the saved record")
    if not items:
        return None
    text = " Every repeated attempt, with the reason from the saved record: " + "; ".join(items) + "."
    if accepted_items and outcomes:
        text += " Accepted attempts: " + "; ".join(accepted_items) + "."
    return text


def data_accounting_sentence(
    counts: dict,
    case: str,
    repeat_reasons: object = None,
    d84_counts: dict | None = None,
    run_count: int | None = None,
) -> str:
    """The run-accounting paragraph: the four numbers, then why any slot was repeated.

    Presentation only: it prints the saved counts and the saved reasons. When a slot was repeated
    and the saved record carries no reason, it says so instead of inventing one.
    """

    text = data_accounting_text(run_count)[case]
    if case == DATA_ACCOUNTING_NOT_EVALUABLE or not isinstance(counts, dict):
        return text
    expected, attempted = counts["expected_count"], counts["attempted_count"]
    accepted, repeated = counts["accepted_count"], counts["repeated_count"]
    numbers = (
        f"{expected} Runs were expected, {attempted} attempted, {accepted} accepted and "
        f"{repeated} repeated (a repeat is a re-attempt of a slot beyond its first)."
    )
    reasons = [str(item).strip() for item in repeat_reasons if str(item).strip()] if isinstance(repeat_reasons, (list, tuple)) else []
    if repeated > 0 and reasons:
        why = " Why the slots were repeated, from the saved record: " + "; ".join(reasons) + "."
    elif repeated > 0:
        why = NO_REPEAT_REASON_SENTENCE
    else:
        why = ""
    if d84_counts and case in {DATA_ACCOUNTING_COMPLETE_AS_EXPECTED, DATA_ACCOUNTING_REPEATED_TO_COMPLETION}:
        # the counted Runs are the newest completed attempt per slot, whatever its QC outcome.
        detail = f"{d84_counts['accepted']} accepted, {d84_counts['failed_qc']} failed QC"
        if d84_counts.get("no_verdict"):
            detail += f", {d84_counts['no_verdict']} with no QC verdict"
        numbers = (
            f"{expected} Runs were expected, {attempted} attempted, {accepted} counted ({detail}; "
            f"see the per-slot table) and {repeated} repeated "
            "(a repeat is a re-attempt of a slot beyond its first)."
        )
        text = (
            f"The {accepted} counted Runs are the newest completed attempt of each slot, including any that "
            "failed QC; this is the inclusion rule for this never-cited pipeline test, not a QC rule."
        )
    return numbers + why + " " + text


def classify_data_accounting_case(counts: dict) -> str:
    """Classify one dataset's expected/attempted/accepted/repeated/excluded counts."""

    if not isinstance(counts, dict):
        return DATA_ACCOUNTING_NOT_EVALUABLE
    expected = counts.get("expected_count")
    attempted = counts.get("attempted_count")
    accepted = counts.get("accepted_count")
    repeated = counts.get("repeated_count")
    excluded = counts.get("excluded_count")
    values = (expected, attempted, accepted, repeated, excluded)
    if any(not isinstance(value, int) or value < 0 for value in values):
        return DATA_ACCOUNTING_NOT_EVALUABLE
    if expected <= 0 or attempted > expected + repeated or accepted > expected:
        return DATA_ACCOUNTING_NOT_EVALUABLE
    if accepted == expected:
        if repeated == 0 and attempted == expected and excluded == 0:
            return DATA_ACCOUNTING_COMPLETE_AS_EXPECTED
        return DATA_ACCOUNTING_REPEATED_TO_COMPLETION
    if excluded > 0:
        return DATA_ACCOUNTING_INCOMPLETE_WITH_EXCLUSIONS
    return DATA_ACCOUNTING_INCOMPLETE_IN_PROGRESS


# ---------------------------------------------------------------------------
# (a) the data-accounting table printed in Section 5 needs
# every one of the five named counts (expected/attempted/accepted/repeated/
# excluded) to state explicitly whether it was evaluated or is currently
# unavailable -- never a silent omission. ``classify_data_accounting_case``
# above already collapses a missing count into one aggregate
# ``not_evaluable`` case for the narrative paragraph; this is a distinct,
# per-count breakdown for the table itself, so a reader can see *which*
# count is the reason, not just that the aggregate case was not evaluable.
#
# As, ``attempted_count`` and ``excluded_count`` were not
# tracked by any producer in this pipeline
# (``results_summary.py`` hard-coded both to ``None``). This closes that gap: both are
# now sourced from the dataset manifest's own ``attempted_count``/
# ``excluded_count`` fields, computed once from the attempt registry at
# dataset-creation time (``eeg.extraction.dataset.
# _main_experiment_attempt_counts`` / ``_pipeline_test_attempt_counts``) and
# read here, never re-derived live. A dataset built before this change
# still reports "not evaluated" for these two counts (the field is simply
# absent), which remains correct behaviour, not a bug to paper over.
# DA-1 ``repeated_count`` is sourced from the
# dataset manifest's ``repeated_attempt_count``, now produced by the same
# attempt-registry helpers. It counts ATTEMPTS (re-attempts beyond the first
# on each formal slot), the definition under which the classifier's
# ``attempted > expected + repeated`` check holds for a slot attempted
# three times. A dataset built before this change still reports "not
# evaluated" for it.
# ---------------------------------------------------------------------------
DATA_ACCOUNTING_CHECK_NAMES: Final[tuple[str, ...]] = (
    "expected_count",
    "attempted_count",
    "accepted_count",
    "repeated_count",
    "excluded_count",
)

DATA_ACCOUNTING_CHECK_LABELS: Final[dict[str, str]] = {
    "expected_count": "Expected Runs",
    "attempted_count": "Attempted Runs (including any later repeated)",
    "accepted_count": "Accepted Runs",
    "repeated_count": "Repeated attempts (re-attempts of a formal slot beyond its first)",
    "excluded_count": "Attempts excluded (preserved, not repaired or deleted)",
}

DATA_ACCOUNTING_NOT_EVALUATED_DISPLAY: Final[str] = "not evaluated"


def classify_count_evaluation_status(value: object) -> str:
    """Classify one saved count as evaluated or not, without inventing a number.

    A count is "evaluated" only when it is a real, non-negative integer
    already saved by a producer. Anything else (missing, ``None``, a
    negative value, a non-integer placeholder) is reported as "not
    evaluated" -- this function never substitutes a default or an inferred
    value.
    """

    if isinstance(value, bool):
        return "not_evaluated"
    if isinstance(value, int) and value >= 0:
        return "evaluated"
    return "not_evaluated"


def data_accounting_evaluation_rows(counts: dict) -> list[dict]:
    """Per-check evaluated/not-evaluated rows for the Section 5 data-accounting table.

    Every one of the five named counts (PM4 §3: "data-accounting table:
    expected/attempted/accepted/repeated/excluded") gets its own row
    regardless of whether a real saved value currently exists for it, so an
    unavailable check is printed explicitly as "not evaluated" rather than
    silently missing from the table.
    """

    counts = counts if isinstance(counts, dict) else {}
    rows = []
    for key in DATA_ACCOUNTING_CHECK_NAMES:
        value = counts.get(key)
        status = classify_count_evaluation_status(value)
        rows.append(
            {
                "check": DATA_ACCOUNTING_CHECK_LABELS[key],
                "count_key": key,
                "value": value if status == "evaluated" else DATA_ACCOUNTING_NOT_EVALUATED_DISPLAY,
                "status": status,
            }
        )
    return rows


# (a), "Both SD and wireless paths assessed separately": the
# saved per-run QC evidence (``eeg.analysis.reporting_support.
# build_acquisition_qc_summary``) carries ``sd_row_integrity`` and
# ``wireless_packet_integrity`` per accepted Run. For a Main Run they are read
# from the Run's saved operational QC record (audit C4,
# ``eeg.analysis.scientific_inputs._run_qc_reporting_fields``); a pipeline-test
# Run or a record that lacks the value carries an explicit ``not_...`` code
# instead, never a pass/fail value. This classifier reads that convention
# generically (any string beginning with ``"not_"`` counts as unavailable).
UNAVAILABLE_EVIDENCE_PREFIX: Final[str] = "not_"


def classify_path_evidence_availability(values: list[object]) -> str:
    """Classify a list of saved per-Run values for one path/field as evaluated.

    Returns "evaluated" only when at least one value is a real (non-"not_"
    prefixed) saved string; returns "not_evaluated" when the list is empty
    or every value is an explicit unavailable placeholder.
    """

    if not values:
        return "not_evaluated"
    for value in values:
        if isinstance(value, str) and value and not value.startswith(UNAVAILABLE_EVIDENCE_PREFIX):
            return "evaluated"
    return "not_evaluated"


#: audit C4: why a per-Run integrity value is absent, by the saved value's own code.
_UNAVAILABLE_REASONS: Final[dict[str, str]] = {
    "not_recorded_pipeline_test_run_has_no_main_operational_qc_record": (
        "a pipeline-test Run has no Main operational QC record, so this field has no saved value"
    ),
    "not_recorded_in_run_operational_qc_record": (
        "the Run's operational QC record does not hold this value"
    ),
}


def _unavailable_reason(values: list[object]) -> str:
    codes = sorted({value for value in values if isinstance(value, str) and value})
    if not codes:
        return "no per-Run value is saved for this field"
    return "; ".join(
        _UNAVAILABLE_REASONS.get(code, "the saved value is " + code.replace("_", " ")) for code in codes
    )


def path_accepted_evaluation_rows(qc_runs: list[dict]) -> list[dict]:
    """Per-path (SD / wireless) accepted-Run evidence-availability rows.

    The dataset-wide accepted-Run count is a single real number (every
    accepted Run has both streams recorded together); this function does
    not invent a separate per-path accepted count where none is saved. It
    instead states plainly, per path, whether the saved per-run QC evidence
    that *would* let a reviewer assess that path separately (row/packet
    integrity) is itself evaluated or not evaluated in this dataset.
    """

    qc_runs = qc_runs if isinstance(qc_runs, list) else []
    rows = []
    for path_label, field in (("SD-card path", "sd_row_integrity"), ("Wireless path", "wireless_packet_integrity")):
        values = [row.get(field) for row in qc_runs if isinstance(row, dict)]
        status = classify_path_evidence_availability(values)
        rows.append(
            {
                "path": path_label,
                "evidence_field": field,
                "status": status,
                "note": (
                    "Per-run row/packet-integrity evidence for this path is available and was assessed."
                    if status == "evaluated"
                    else DATA_ACCOUNTING_NOT_EVALUATED_DISPLAY
                    + " -- "
                    + _unavailable_reason(values)
                    + "; the accepted-Run count above is the same for both paths because a Run "
                    "is only accepted as a whole, not per path."
                ),
            }
        )
    return rows


# ---------------------------------------------------------------------------
# p-value display flooring -- DISPLAY ONLY. The underlying computed value
# (in ``adjusted_p_values`` / ``p_value`` fields on the saved analysis
# artifacts) is never altered by this function; it is a pure formatter that
# a caller applies only when producing display text, never when deciding a
# primary_decision or Holm adjustment (those are computed upstream in
# ``eeg.analysis.scientific_stats`` on the exact float).
# ---------------------------------------------------------------------------
def floor_p_value_for_display(p_value: float | None) -> str:
    if p_value is None or not isinstance(p_value, (int, float)):
        return "not available"
    return f"p {p_relation(p_value)}"


# ---------------------------------------------------------------------------
# Item 2(d): the fenced, impossible-to-miss exploratory-only mixed-model
# subsection for Section 10 (Robustness). Structurally fenced as a
# blockquote-style subsection, distinct from the surrounding narrative
# subsections rendered in the same section (matching the existing
# SYNTHETIC-REHEARSAL bold-capitals bracket convention this report already
# uses elsewhere, per CLAUDE.md v0.9's readability rule).
# ---------------------------------------------------------------------------
MIXED_MODEL_EXPLORATORY_ONLY_HEADLINE = (
    "This model is exploratory and additional only: it issues no decision and cannot "
    "rescue or reverse the Run-level result."
)

#: Source of the false-positive rates quoted below.
CALIBRATION_SOURCE = SIMULATION_APPENDIX


def mixed_model_exploratory_subsection(status_paragraph: str | None = None, run_count: int | None = None) -> dict:
    """The single exploratory mixed-model subsection of the robustness section.

    One paragraph describes the model and (when the caller passes it) its saved fit status;
    the earlier separate status paragraph was merged into it. The run-order procedure's error
    rates were measured and are quoted from ``docs/STATISTICAL_METHOD_VALIDATION.md``.
    """

    w = run_wording(run_count)
    model_paragraph = (
        "A predefined linear mixed model is fitted separately on each recording, on the whole-head aggregate only (the SD card "
        f"recording and the live stream), using that recording's {w.slices:,} epochs, with refresh rate, "
        "time within the Run, and a random intercept for Run. An epoch-level random term is not "
        "fitted: each epoch has one observation per recording, so it cannot be told apart from the "
        "residual. Its epochs from one Run are not independent replications of that Run's effect: "
        "they share the same recording, hardware state and phantom preparation. Its optimizer is "
        "fixed, with no refitting after seeing a result, so a fit that does not converge is "
        "reported as such rather than retried with a different specification. It issues no verdict "
        "and contributes no term to any Holm-adjusted family. It is never the fallback when the "
        f"run-order check switches a test to the {w.pairs} reversal-pair means: that fallback is only the "
        "same Run-level test applied to the pair means (D-81)."
    )
    if status_paragraph:
        model_paragraph += " " + status_paragraph
    return {
        "title": "Epoch-level mixed model (exploratory)",
        "fence_kind": "blockquote",
        "fenced": True,
        "headline": MIXED_MODEL_EXPLORATORY_ONLY_HEADLINE,
        "paragraphs": [
            MIXED_MODEL_EXPLORATORY_ONLY_HEADLINE,
            model_paragraph,
            (
                # D-149: the numbers come from eeg.reports.calibration_figures (pending until
                # the eight-test calibration is recorded).
                run_order_calibration_sentence() + " (D-81; " + CALIBRATION_SOURCE + "). "
                # Run-order rule unchanged; its sensitivity to dependence between Runs is
                # stated from eeg.reports.dependence_figures (pending until recorded).
                + dependence_figures.run_order_dependence_sentence()
            ) if w.runs == SIMULATED_RUN_COUNT else (
                # stats-review F1: the D-81 calibration simulated 24-Run campaigns only.
                "The error rates of the run-order check and the switch to pair means were "
                "measured by simulating the whole procedure on 10,000 campaigns with no "
                f"true effect; {calibration_pointer(w.runs)} (D-81)."
            ),
        ],
    }


__all__ = [
    "DATA_ACCOUNTING_COMPLETE_AS_EXPECTED",
    "DATA_ACCOUNTING_REPEATED_TO_COMPLETION",
    "DATA_ACCOUNTING_INCOMPLETE_WITH_EXCLUSIONS",
    "DATA_ACCOUNTING_INCOMPLETE_IN_PROGRESS",
    "DATA_ACCOUNTING_NOT_EVALUABLE",
    "DATA_ACCOUNTING_CASES",
    "DATA_ACCOUNTING_TEXT",
    "classify_data_accounting_case",
    "data_accounting_sentence",
    "DATA_ACCOUNTING_CHECK_NAMES",
    "DATA_ACCOUNTING_CHECK_LABELS",
    "DATA_ACCOUNTING_NOT_EVALUATED_DISPLAY",
    "classify_count_evaluation_status",
    "data_accounting_evaluation_rows",
    "UNAVAILABLE_EVIDENCE_PREFIX",
    "classify_path_evidence_availability",
    "path_accepted_evaluation_rows",
    "P_VALUE_DISPLAY_FLOOR",
    "floor_p_value_for_display",
    "MIXED_MODEL_EXPLORATORY_ONLY_HEADLINE",
    "mixed_model_exploratory_subsection",
]
