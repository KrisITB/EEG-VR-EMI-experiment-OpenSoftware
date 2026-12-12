"""Curated, presentation-only summaries of saved Experiment 1 results.

This owner reads canonical analysis artifacts and selects or descriptively
summarizes values for human reporting.  It never fits a model, runs a test,
changes multiplicity, or replaces the saved artifacts as scientific authority.
"""

from __future__ import annotations

import json
import math
import re
from typing import Final
from copy import deepcopy
from pathlib import Path

import numpy as np

from eeg.contracts.canonical_json import file_sha256
from eeg.contracts.study_state import METHODOLOGY_VERSION

from . import polish
from .contracts import (
    LEAVE_ONE_OUT_SCHEMA_VERSION,
    ORDINARY_REPORT_POLICY_ID,
    ORDINARY_REPORT_RENDERER_ID,
    leave_one_out_older_schema,
)
from .formatting import format_fixed, format_value
from .placeholders import CAP_AND_WIRING_SOURCE, detail_missing, set_at_freeze
from .table_wording import apply_table_wording
from .sensitivity_table import sensitivity_rows_for_report
from .radio_link_trace import collect_radio_link_recoveries
from .continuation_trace import collect_reconnect_continuations
from .wireless_skip_trace import collect_wireless_packet_skips
from .live_sample_counter_trace import collect_live_sample_counters
from . import d78_view
from . import calibration_figures
from .d100_view import d100_report_projection
from eeg.run_count import (
    DESCRIPTIVE_ONLY_DECISION,
    MAIN_DECISION_MINIMUM_RUNS,
    descriptive_only_label,
    run_count_of,
)

from .report_text import (
    FOUR_TEST_SCOPE,
    SIX_FAMILY_SCOPE,
    SIMULATED_RUN_COUNT,
    Y_SPLITTER_FACT,
    box,
    SIMULATION_APPENDIX,
    calibration_pointer,
    run_wording,
    six_family_wording,
)
from .markings import d84_outcome_counts
from .sensitivity_table import SENSITIVITY_TABLE_LIMITATIONS_CITATION
from .primary_results_text import (
    classify_data_accounting_case,
    data_accounting_sentence,
    data_accounting_evaluation_rows,
    mixed_model_exploratory_subsection,
    path_accepted_evaluation_rows,
)
from .synthetic_bracket import (
    bracket_synthetic_paragraphs,
    bracket_synthetic_table_note,
    rehearsal_status_block,
)


# The report states plainly, once
# which document its analysis rules come from and which is the authority.
# The analysis rules and the methodology authority are the same document
# (v1.0, approved by the operator); the sentence names its version. pm154:
# the document is a reference, never pinned by digest.
EVIDENCE_LABEL_SENTENCE = (
    f"analysis rules per preregistration v{METHODOLOGY_VERSION}; methodology authority v{METHODOLOGY_VERSION}"
)

REPORT_SUMMARY_SCHEMA = "experiment1_report_summary.v4"

_SOURCE_SET_BY_TABLE = {
    "equipment-setup": "dataset",
    "channel-montage": "dataset",
    "processing-effect-comparison": "reporting_support",
    "coordinate-registry": "primary_results",
    "control-condition-matrix": "primary_results",
    "dataset-summary": "dataset",
    "d84-slot-attempts": "dataset",
    "data-accounting": "dataset",
    "data-accounting-by-path": "dataset",
    "worked-example-run-cells": "primary_results",
    "d44-sensitivity": "reporting_support",
    "worked-example-run-contrast-strip": "primary_results",
    "key-results": "key_results",
    "primary-contrasts": "primary_results",
    "primary-results-concise": "primary_results",
    "d78-confirmatory-families": "primary_results",
    "wilcoxon-summary": "robustness",
    "wilcoxon-summary-fundamental": "robustness",
    "wilcoxon-summary-second-harmonic": "robustness",
    "wilcoxon-summary-third-harmonic": "robustness",
    "anova-summary": "robustness",
    "friedman-summary": "robustness",
    "diagnostic-summary": "diagnostics",
    "influence-summary": "robustness",
    "map-summary": "spectral_maps",
    "cluster-map-summary": "spectral_maps",
    "significant-cluster-detail": "spectral_maps",
    "fdr-map-summary": "spectral_maps",
    "run-qc-summary": "run_features",
    "mains-summary": "mains_context",
    "reproducibility-summary": "reproducibility",
    "report-authority-state": "reproducibility",
    "decision-summary": "key_results",
    "sample-counts": "dataset",
    "control-lists": "primary_results",
    "declared-display-rates": "primary_results",
    "run-order-checks": "primary_results",
    "compatible-interference": "primary_results",
    "minimum-detectable-amplitude": "primary_results",
    "difference-of-differences": "primary_results",
    "slice-dependence": "primary_results",
    "insensitivity-power": "primary_results",
    "data-forms": "primary_results",
    **{
        f"family-{name}": "primary_results"
        for name in ("h1", "h2a-1", "h2a-2", "h2a-3", "h2b-2", "h2b-3")
    },
    # D-179: both forms and the equivalence tests, one table per confirmatory family.
    **{
        f"equivalence-{name}": "primary_results"
        for name in ("h1", "h2a-1", "h2a-2", "h2b-2")
    },
}


# Recorded decision (operator) the epoch-level linear
# mixed model stays in the report but is presented as an exploratory/additional
# analysis, never as the main analysis, and carries no decision flags.
LMM_EXPLORATORY_LABEL = "exploratory / additional — not the main analysis"
LMM_EXPLORATORY_SENTENCE = (
    "The epoch-level linear mixed model (LMM) is an exploratory, additional "
    "analysis. It is not the main analysis, and no decision flag is derived from it."
)
SAME_TARGET_POSITION_NOTE = (
    "Rows whose target position is the same on the same recording use the same data and are "
    "therefore identical (for example the 80 Hz 3rd harmonic and the 120 Hz 2nd harmonic, "
    "both at 10 Hz)."
)


def _unit_text(result: dict, run_count: int | None = None) -> str:
    """Unit used by an ANOVA / Friedman row, read from the saved result."""

    return _unit_fields(result, run_count)[0]


def _unit_fields(result: dict, run_count: int | None = None) -> tuple[str, str | None, int | None]:
    """(unit text, analysis_basis, n_units) read from a saved ANOVA / Friedman result.

    The basis is the saved ``analysis_basis`` (``24_run`` means "per Run" for any planned count).
    An older complete result without ``analysis_basis``/``n_units`` is the per-Run analysis it always
    was (read from ``n_runs``, ``input_shape[0]`` or ``repeated_unit == "Run"``), and its unit is
    read from the saved count against the planned Run and pair counts."""

    w = run_wording(run_count)
    result = result or {}
    n = result.get("n_units") or result.get("n_runs")
    if not n and result.get("status") == "complete":
        shape = result.get("input_shape")
        if isinstance(shape, (list, tuple)) and shape:
            n = shape[0]
        elif result.get("repeated_unit") == "Run":
            n = w.runs
    basis = result.get("analysis_basis") or {w.pairs: "reversal_pair_means", w.runs: "24_run"}.get(n)
    if basis == "reversal_pair_means" and n == w.pairs:
        return f"{w.pairs} reversal-pair means", basis, w.pairs
    if basis == "24_run" and n == w.runs:
        return f"{w.runs} Runs", basis, w.runs
    return ("not evaluable" if result else "not available"), None, None


def _rank_not_evaluated_words(n: object, minimum_n: object, basis: object) -> str:
    """pm577 (a)/(b): why one rank-check row has no value, from its saved n and minimum."""

    unit = "reversal pairs" if "pair" in str(basis or "") else "Runs"
    return (
        f"not evaluated: only {n} {unit}; the exact 95% Hodges–Lehmann interval needs at least {minimum_n}"
    )


def _robustness_sample_sentence(
    wilcoxon_bases: list, run_count: int | None = None, *, not_evaluated: list | None = None
) -> str:
    """Sample size sentence true for both analysis bases (N Runs / N/2 reversal-pair means).

    Reads only the ``analysis_basis`` saved on each Wilcoxon row. ANOVA and Friedman rows use
    the same unit as that component's main test on that recording; each row's own unit
    is printed in its table."""

    w = run_wording(run_count)
    # pm577 (a): a row saved as not evaluable is not counted as using its basis.
    skipped = list(not_evaluated or [])
    pairs = sum(1 for basis in wilcoxon_bases if basis == "reversal_pair_means") - sum(
        1 for item in skipped if item[0] == "reversal_pair_means"
    )
    runs = sum(1 for basis in wilcoxon_bases if basis == "24_run") - sum(1 for item in skipped if item[0] == "24_run")
    skipped_sentence = "".join(
        f"{count} {'row' if count == 1 else 'rows'} switched to the {w.pairs} reversal-pair means "
        f"{'was' if count == 1 else 'were'} {words} (shown as 'not evaluated' in the tables). "
        for words, count in _count_words(
            [_rank_not_evaluated_words(n, minimum_n, basis) for basis, n, minimum_n in skipped]
        )
    )
    friedman = (
        "The repeated-measures ANOVA and Friedman rows use the same unit as the main test for "
        f"that component on that recording ({w.runs} Runs, or the {w.pairs} reversal-pair means where it "
        "switched, D-83); the unit is printed on each row."
    )
    if skipped:
        head = (
            f"Wilcoxon rows use the {w.runs} Runs ({runs} rows)"
            + (f" or the {w.pairs} reversal-pair means ({pairs} rows)" if pairs else "")
            + ". "
        )
        return head + skipped_sentence + friedman
    if pairs and runs:
        return (
            f"Wilcoxon rows use the {w.runs} Runs ({runs} rows) or, where the run-order check switched "
            f"that recording to the {w.pairs} reversal-pair means (D-81), the {w.pairs} pair means ({pairs} rows); "
            "the sample size is printed on each row in the machine summary. " + friedman
        )
    if pairs:
        return (
            f"Wilcoxon rows use the {w.pairs} reversal-pair means, because the run-order check switched "
            "their recording to pair means (D-81). " + friedman
        )
    return f"Wilcoxon rows use the {w.runs} Runs. " + friedman


def _count_words(items: list[str]) -> list[tuple[str, int]]:
    counts: dict[str, int] = {}
    for item in items:
        counts[item] = counts.get(item, 0) + 1
    return list(counts.items())


def _d78_family_status(families: dict | None, stream: str, test_key: str) -> str | None:
    """pm577 (b): the saved status of the family holding one test (own recording)."""

    for family in (families or {}).values():
        if family.get("recording") != stream:
            continue
        members = set(family.get("member_test_ids") or []) | set(family.get("required_test_ids") or [])
        if test_key in members or f"{test_key}@whole_head" in members:
            return str(family.get("status") or "")
    return None


LMM_TABLE_TITLE = f"Mixed-model component summary ({LMM_EXPLORATORY_LABEL})"
_LMM_TABLE_COLUMNS = [
    "Component", "Status", "SD estimate (dB)", "SD SE (dB)",
    "Wireless estimate (dB)", "Wireless SE (dB)", "Declared contrast",
    "Convergence / acceptance diagnostics",
]
_LMM_TABLE_PROTECTED_COLUMNS = {
    "Component", "Status", "Declared contrast",
    "Convergence / acceptance diagnostics",
}


def _diagnostic_summary_table_columns_and_rows(
    lmm_rows: list[list[object]],
) -> tuple[list[str], list[list[object]]]:
    """R18-08 guard (the mixed-model component summary; "Table 12" when R18-08 was raised,
    tables are now numbered by position and the tables moved it) when every mixed model in the run is
    non-evaluable, the SD/Wireless estimate and SE columns would otherwise
    print as an uninformative run of missing-value dashes across all 12
    rows. Drop exactly those columns rather than deliver a blank-looking
    table; keep them the moment even one component has a real estimate."""

    columns, rows, _dropped = _without_uniformly_missing_columns(
        _LMM_TABLE_COLUMNS, lmm_rows, _LMM_TABLE_PROTECTED_COLUMNS
    )
    # pm577 (pm575 item 3): a missing estimate says why (display only; the machine summary keeps null).
    rows = [
        [
            "n/a: the model on this recording was not accepted"
            if cell is None and column not in _LMM_TABLE_PROTECTED_COLUMNS else cell
            for column, cell in zip(columns, row)
        ]
        for row in rows
    ]
    return columns, rows


def _diagnostic_summary_table_notes(lmm_rows: list[list[object]]) -> list[str] | None:
    _columns, _rows, dropped = _without_uniformly_missing_columns(
        _LMM_TABLE_COLUMNS, lmm_rows, _LMM_TABLE_PROTECTED_COLUMNS
    )
    if not dropped:
        return None
    return [
        f"{', '.join(dropped)} removed from this table: every mixed model in "
        "this run was non-evaluable, so these columns would otherwise show "
        "only missing-value placeholders in all rows. See Status and "
        "Convergence / acceptance diagnostics for why each model did not "
        "evaluate."
    ]


def _lmm_status_paragraph(
    diagnostics: dict, decision_counts: dict, *, below_floor: int | None = None
) -> str:
    """Reader-facing LMM status sentence, always led by the exploratory label.

    ``below_floor`` (stats-review F2): the analysed Run count when it is below the decision
    floor; then no primary decision exists, so the sentence never says one is left unaltered.
    """

    model_count = int(diagnostics.get("model_count") or 0)
    complete_model_count = int(diagnostics.get("complete_model_count") or 0)
    incomplete = model_count - complete_model_count
    if below_floor is not None:
        floor = (
            f"No Run-level primary decision is issued at {below_floor} Runs (decisions need at least "
            f"{MAIN_DECISION_MINIMUM_RUNS}); the LMM is exploratory only and adds none."
        )
        detail = (
            "None of the 12 exploratory LMM components (24 fits: each component on the SD card and "
            "on the live stream) passed the predefined acceptance checks on both recordings; "
            "the exact reason for each fit is in Appendix A. " + floor
            if model_count == 12 and complete_model_count == 0
            else floor
        )
    elif model_count == 12 and complete_model_count == 0:
        detail = (
            "None of the 12 exploratory LMM components (24 fits: each component on the SD card and "
            "on the live stream) passed the predefined acceptance checks on both recordings; "
            "the exact reason for each fit is in Appendix A. Because the LMM is exploratory only, this does not "
            "alter the valid Run-level primary decisions."
        )
    elif incomplete and not decision_counts.get("Not evaluable"):
        detail = (
            "The Run-level primary analysis above remains fully evaluable. The listed "
            "exploratory epoch-level LMM fits that did not satisfy the predefined "
            "acceptance checks do not alter any primary decision."
        )
    else:
        detail = (
            "The epoch-level LMM remains exploratory and does not own any primary "
            "decision."
        )
    return f"{LMM_EXPLORATORY_SENTENCE} {detail}"


def leave_one_out_sentence(influence_rows: list, older_schema: dict, run_count: int | None = None) -> str:
    if older_schema:
        return (
            "Leave-one-Run-out estimates were saved in an older schema ("
            + ", ".join(sorted({str(value) for value in older_schema.values()}))
            + f") for {len(older_schema)} component(s); the current report reads "
            + f"{LEAVE_ONE_OUT_SCHEMA_VERSION}. Re-run the analysis to refresh them."
        )
    if not any(isinstance(row[2], (int, float)) for row in influence_rows):
        return "Leave-one-Run-out Run-level sensitivity estimates are unavailable in the saved source."
    w = run_wording(run_count)
    return (
        "Leave-one-Run-out estimates show the sensitivity to omitting each independent Run "
        f"({w.df_runs} Runs remain; on a recording that uses the {w.pairs} reversal-pair means, omitting a Run "
        f"drops its whole pair and {w.df_pairs} pair means remain)."
    )


_SCHEMA_BY_NAME = {
    "analysis_manifest.json": "experiment1_run_level_analysis_manifest.v2",
    "cluster_result.v1.json": "experiment1_cluster_permutation_map.v1",
    "component_control_registry.v1.json": "experiment1_component_control_registry.v3",
    "friedman.v1.json": "experiment1_friedman_result.v1",
    "leave_one_run_out_primary.v2.json": LEAVE_ONE_OUT_SCHEMA_VERSION,
    "lmm_sensitivity_contrasts.v2.json": "experiment1_named_lmm_contrast.v1",
    "lmm_sensitivity.v2.json": "experiment1_recording_condition_mixedlm.v1",
    "run_level_diagnostics.v1.json": "experiment1_run_level_descriptive_diagnostics.v1",
    "acquisition_qc_summary.v1.json": "experiment1_analysis_acquisition_qc_summary.v1",
    "processing_sensitivity_summary.v1.json": "experiment1_processing_sensitivity_summary.v2",
    "confirmatory_families.v4.json": "experiment1_d78_confirmatory_results.v1",
    "d44_noise_floor_sensitivity.v1.json": "experiment1_d44_d54_noise_floor_sensitivity.v1",
    "d82_compatible_interference.v1.json": "experiment1_d82c_compatible_interference.v1",
    "d100_sd_repaired_row_sensitivity.v1.json": "experiment1_d100_sd_repaired_row_sensitivity.v1",
    "cluster_fdr_figure_data.v1.json": "experiment1_cluster_fdr_figure_data.v1",
    "planned_families.v2.json": "experiment1_run_level_multiplicity_results.v2",
    "primary_run_level.v1.json": "experiment1_run_level_primary_component.v1",
    "pointwise_fdr_result.v1.json": "experiment1_pointwise_bh_fdr.v1",
    "rm_anova_refresh.v1.json": "experiment1_rm_anova_refresh_result.v1",
    "run_features_manifest.json": "experiment1_continuous_run_features_manifest.v2",
    "wilcoxon_hl_robustness.v2.json": "experiment1_wilcoxon_hodges_lehmann.v2",
}


def _display(value: object, *, digits: int = 4) -> str:
    if value is None:
        return "—"
    if isinstance(value, bool):
        return "yes" if value else "no"
    if isinstance(value, float):
        if not math.isfinite(value):
            return "not finite"
        return f"{value:.{digits}g}"
    if isinstance(value, (list, tuple)):
        return "[" + ", ".join(_display(item, digits=digits) for item in value) + "]"
    return str(value)


def _decision_label(rejected: object, saved_status: object = None) -> str:
    """Map only the frozen saved decision state to reader-facing terminology."""
    if rejected == DESCRIPTIVE_ONLY_DECISION:
        return descriptive_only_label(None)
    normalized_status = str(saved_status or "").casefold().replace("-", "_")
    if normalized_status.startswith("not_evaluable"):
        return "Not evaluable"
    if rejected in {True, "reject_h0"}:
        return "Reject H0"
    if rejected in {False, "fail_to_reject_h0"}:
        return "Fail to reject H0"
    return "Not evaluable"


def _is_p_value_column(column: str) -> bool:
    normalized = column.casefold().replace("-", " ")
    return bool(
        re.search(r"(^|\s)p($|\s|\()", normalized)
        or "p value" in normalized
    )


def _hypothesis(component: dict) -> str:
    harmonic = component.get("harmonic")
    return f"H{harmonic}" if harmonic in {1, 2, 3} else "Exploratory"


def _harmonic_reader(harmonic: object) -> str:
    return {
        1: "Fundamental",
        2: "Second harmonic",
        3: "Third harmonic",
    }.get(harmonic, "Exploratory component")


def _component_label(component: dict) -> str:
    condition = component.get("active_condition_hz")
    return f"{_harmonic_reader(component.get('harmonic'))} — {condition} Hz"


def _hz(value: object) -> str:
    return f"{float(value):g}" if isinstance(value, (int, float)) else "—"


#: F (pm256): the status cell of a placeholder declared rate, in the report's labelled
#: placeholder form (rendered in bold as an unresolved value).
DECLARED_RATES_PLACEHOLDER_CELL: Final[str] = set_at_freeze(
    "PLACEHOLDER declared rate, replaced from a board-only card recording"
)


def declared_display_rate_rows(manifest: dict, registry: dict) -> tuple[list[list[str]], str]:
    """Rows of the Methods table "Declared display rates (board clock)" and the record status.

    Read from the saved analysis (its manifest, else its saved component registry); an
    analysis saved before decision F carries neither and is shown as built at the nominal rates.
    """

    block = manifest.get("declared_display_rates") if isinstance(manifest, dict) else None
    block = block if isinstance(block, dict) else {}
    saved = registry.get("declared_display_rates") if isinstance(registry, dict) else None
    saved = saved if isinstance(saved, dict) else {}
    rates = block.get("rates_hz") or (registry or {}).get("declared_rates_hz")
    status = str(block.get("status") or saved.get("status") or "not_recorded")
    if not isinstance(rates, dict) or not rates:
        return (
            [[f"{label} Hz", "not recorded: this analysis was built at the nominal rate", "—"]
             for label in (72, 80, 90, 120)],
            "not_recorded",
        )
    status_cell = DECLARED_RATES_PLACEHOLDER_CELL if status == "placeholder" else status
    return (
        [[f"{label} Hz", f"{float(rates[str(label)]):.3f} Hz", status_cell]
         for label in (72, 80, 90, 120) if str(label) in rates],
        status,
    )


def _short_digest(value: object) -> str:
    text = str(value or "")
    return text[: len("sha256:") + 12] if text.startswith("sha256:") else (text[:12] or "not recorded")


def declared_record_comparison_notes(manifest: dict, registry: dict, runs: list) -> list[str]:
    """stats-review S7 (display only): the declared record each Run was checked against at quality
    control, beside the record this analysis was built at; a difference is flagged, never resolved.
    """

    block = manifest.get("declared_display_rates") if isinstance(manifest, dict) else None
    saved = registry.get("declared_display_rates") if isinstance(registry, dict) else None
    analysis_digest = (
        (block or {}).get("record_digest") if isinstance(block, dict) else None
    ) or ((saved or {}).get("record_digest") if isinstance(saved, dict) else None)
    if not analysis_digest:
        return []
    by_digest: dict[str, list[str]] = {}
    for run in runs or []:
        if not isinstance(run, dict):
            continue
        rates = run.get("display_rates") if isinstance(run.get("display_rates"), dict) else {}
        declared = rates.get("declared") if isinstance(rates.get("declared"), dict) else {}
        digest = declared.get("record_digest")
        by_digest.setdefault(str(digest) if digest else "", []).append(str(run.get("run_id") or "—"))
    if not by_digest:
        return []
    same = by_digest.pop(str(analysis_digest), [])
    unrecorded = by_digest.pop("", [])
    notes = [
        # pm574 A1: no digest in prose; the record's digest is provenance (Appendix C).
        "This analysis is built at one declared display-rate record. At quality control, "
        f"{len(same)} Run(s) were checked against the same record"
        + (f"; {len(unrecorded)} Run(s) recorded no declared record" if unrecorded else "")
        + "."
    ]
    for digest, run_ids in sorted(by_digest.items()):
        notes.append(
            f"DECLARED RECORD DIFFERS: {', '.join(run_ids)} WERE CHECKED AT QUALITY CONTROL AGAINST "
            f"{_short_digest(digest)}, NOT THE RECORD OF THIS ANALYSIS ({_short_digest(analysis_digest)})."
        )
    return notes


#: The analysis's ``display_rate_limit.status`` for a Run whose QC row 16 holds the signed value
#: (``eeg.analysis.scientific_inputs.JUDGED_LIMIT_SIGNED``; restated, the report reads saved files only).
_JUDGED_LIMIT_SIGNED = "signed_quality_limits_record"


def judged_display_rate_limit_note(runs: list) -> str:
    """PM ruling L2 (display only): the sixteenth quality limit as each Run was judged against it.

    Read from the analysis's saved per-Run ``display_rate_limit`` (the Run's QC row 16, the
    signed quality-limits record's value), never the declared record's limit. Runs without that
    row (older evidence, technical-validation or pipeline-test Runs) are counted and named as
    such, never given a value."""

    signed: dict[float, list[str]] = {}
    unsigned: list[str] = []
    for run in runs or []:
        if not isinstance(run, dict):
            continue
        judged = run.get("display_rate_limit") if isinstance(run.get("display_rate_limit"), dict) else {}
        value = judged.get("value_hz")
        run_id = str(run.get("run_id") or "—")
        if (
            judged.get("status") == _JUDGED_LIMIT_SIGNED
            and isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)
        ):
            signed.setdefault(float(value), []).append(run_id)
        else:
            unsigned.append(run_id)
    if len(signed) == 1 and not unsigned:
        (value,) = signed
        return (
            f"The sixteenth quality limit: a Run whose headset rate is more than {value:g} Hz from the "
            "declared rate fails quality control (the limit each Run was judged against, from the "
            "signed quality-limits record)."
        )
    parts = [
        f"{len(run_ids)} Run(s) were judged against {value:g} Hz from the signed quality-limits record"
        for value, run_ids in sorted(signed.items())
    ]
    if unsigned:
        parts.append(
            f"{len(unsigned)} Run(s) have no signed limit in their quality check (older evidence, or a "
            "technical-validation or pipeline-test Run), so no limit is shown for them"
        )
    if not parts:
        parts.append("this analysis records no Run's limit")
    return (
        "The sixteenth quality limit: a Run whose headset rate is further from the declared rate "
        "than the limit it was judged against fails quality control. " + "; ".join(parts) + "."
    )


def _warning_categories(warnings: list[object], status: object) -> str:
    """Compress saved optimizer warnings into deterministic reader categories."""
    text = " ".join(str(item).casefold() for item in warnings)
    categories = []
    for token, label in (
        ("converg", "convergence"),
        ("covariance", "covariance"),
        ("singular", "singularity"),
        ("hessian", "Hessian"),
        ("boundary", "boundary solution"),
    ):
        if token in text and label not in categories:
            categories.append(label)
    if str(status).casefold() != "complete" and not categories:
        categories.append("Did not satisfy the frozen LMM acceptance checks")
    return ", ".join(categories) or "No diagnostic warning"


def _d78_adjusted_p(
    families: dict | None, stream: str, component_id: str
) -> object:
    """Holm-adjusted p of one test inside its own family (own recording)."""

    for family in (families or {}).values():
        if family.get("recording") == stream:
            values = family.get("adjusted_p_values") or {}
            # D-149: per-test keys (``<component>@<region>``); these per-component rows are the
            # whole head's. A saved output from before D-149 is keyed by component.
            adjusted = values.get(component_id)
            if adjusted is None:
                adjusted = values.get(f"{component_id}@whole_head")
            if adjusted is not None:
                return adjusted
    return None


def _human_anova_effect(value: object) -> str:
    normalized = str(value).casefold().replace("×", "_x_").replace(" ", "_")
    if "stream_x_condition" in normalized or "stream_condition" in normalized:
        return "Stream × Condition"
    if normalized == "stream":
        return "Stream"
    if normalized == "condition":
        return "Condition"
    return str(value).replace("_x_", " × ").replace("_", " ")


def _human_map_label(map_id: object) -> str:
    return {
        "sd_condition": "SD card",
        "stream_condition_difference": "Difference between the two",
        "wireless_condition": "Live stream",
    }.get(str(map_id), str(map_id).replace("_", " ").title())


def _lmm_failure_reason(model: dict) -> str:
    persisted = [
        str(model.get("reason_code") or "").strip(),
        str(model.get("message") or "").strip(),
        *[str(value).strip() for value in model.get("convergence_warnings") or []],
    ]
    values = [value for value in persisted if value]
    return "; ".join(dict.fromkeys(values)) or "Persisted acceptance failure reason unavailable"


def _lmm_acceptance_summary(model: dict) -> str:
    if model.get("status") != "complete":
        return _lmm_failure_reason(model)
    policy = model.get("policy") or {}
    eigenvalues = [
        float(value) for value in model.get("hessian_eigenvalues") or []
        if isinstance(value, (int, float)) and math.isfinite(float(value))
    ]
    hessian = (
        f"Hessian eigenvalue range {_display([min(eigenvalues), max(eigenvalues)])}"
        if eigenvalues else "Hessian eigenvalues unavailable"
    )
    return (
        f"Accepted; optimizer attempts={model.get('optimizer_attempt_count')}; "
        f"max |gradient|={_display(model.get('gradient_max_abs'))} "
        f"(limit {_display(policy.get('absolute_gradient_tolerance'))}); {hessian}; "
        f"Run variance={_display(model.get('run_variance'))}; "
        f"Run:Epoch variance={_display(model.get('run_epoch_variance'))}; "
        f"singularity tolerance={_display(model.get('singularity_tolerance'))}; "
        f"warnings={len(model.get('convergence_warnings') or [])}"
    )


def _human_list(values: list[object]) -> str:
    labels = [f"{value} Hz" for value in values]
    if len(labels) < 2:
        return labels[0] if labels else "none"
    return ", ".join(labels[:-1]) + f" and {labels[-1]}"


def _primary_family_sentence(harmonic_label: str, rows: list[dict]) -> str:
    grouped = {
        state: [
            row["active_refresh_hz"] for row in rows if row["decision"] == state
        ]
        for state in ("Reject H0", "Fail to reject H0", "Not evaluable")
    }
    parts = []
    if grouped["Reject H0"]:
        parts.append(
            f"{_human_list(grouped['Reject H0'])} rejected H0 after the {harmonic_label.casefold()} Holm correction"
        )
    if grouped["Fail to reject H0"]:
        parts.append(
            f"{_human_list(grouped['Fail to reject H0'])} failed to reject H0"
        )
    if grouped["Not evaluable"]:
        parts.append(f"{_human_list(grouped['Not evaluable'])} were Not evaluable")
    return f"{harmonic_label}: " + "; ".join(parts) + "."


def _count_jsonl(path: Path) -> int:
    with path.open("r", encoding="utf-8") as handle:
        return sum(1 for line in handle if line.strip())


class _SummarySources:
    def __init__(self, authority: dict):
        self.authority = authority
        self._json_cache: dict[str, dict] = {}
        self._reference_cache: dict[Path, dict] = {}

    def artifact(self, key: str) -> dict | None:
        return self.authority.get("artifacts", {}).get(key)

    def load(self, key: str) -> dict | None:
        artifact = self.artifact(key)
        if not artifact:
            return None
        if key not in self._json_cache:
            try:
                value = json.loads(artifact["path"].read_text(encoding="utf-8"))
            except (OSError, UnicodeDecodeError, json.JSONDecodeError):
                return None
            if not isinstance(value, dict):
                return None
            self._json_cache[key] = value
        return self._json_cache[key]

    def reference(
        self,
        key: str,
        *,
        component: str | None = None,
        schema: str | None = None,
    ) -> dict | None:
        artifact = self.artifact(key)
        if not artifact:
            return None
        base = self.reference_for_artifact(artifact, schema=schema)
        return {**base, **({"component": component} if component else {})}

    def reference_for_artifact(
        self, artifact: dict, *, schema: str | None = None
    ) -> dict:
        path = Path(artifact["path"])
        if path not in self._reference_cache:
            self._reference_cache[path] = {
                "artifact": artifact["source_file"],
                "schema": schema or _SCHEMA_BY_NAME.get(path.name, "artifact-specific schema"),
                "sha256": file_sha256(path),
                "byte_size": path.stat().st_size,
            }
        value = dict(self._reference_cache[path])
        if schema:
            value["schema"] = schema
        return value

    def field(
        self,
        key: str,
        *,
        field_id: str,
        pointer: str,
        value: object,
        display: str | None = None,
    ) -> dict | None:
        artifact = self.artifact(key)
        if not artifact:
            return None
        return {
            "field_id": field_id,
            "saved_source_value": value,
            "display_formatted_value": (
                display if display is not None else format_value(value, field_id)
            ),
            "source_artifact_key": artifact["source_file"],
            "source_field_or_json_pointer": pointer,
            "source_status": artifact.get(
                "source_status", "available_in_saved_source"
            ),
        }


def _unique_sources(values: list[dict | None]) -> list[dict]:
    result = {}
    for value in values:
        if value:
            key = (value["artifact"], value.get("component") or "")
            result[key] = value
    return [result[key] for key in sorted(result)]


def _without_uniformly_missing_columns(
    columns: list[str], rows: list[list[object]], protected: set[str]
) -> tuple[list[str], list[list[object]], list[str]]:
    """R18-08 guard (raised against the mixed-model summary, then "Table 12"; tables are now
    numbered by position): a printed column that is missing in every row
    carries no information and must never reach the reader as a silent run of
    blank/placeholder cells. Drop such a column (never a ``protected`` one,
    such as the identifying or status columns) and report what was removed so
    the omission is explained rather than merely invisible."""

    if not rows:
        return columns, rows, []
    dropped: list[str] = []
    keep_indices: list[int] = []
    for index, column in enumerate(columns):
        if column in protected:
            keep_indices.append(index)
            continue
        if all(row[index] is None for row in rows):
            dropped.append(column)
        else:
            keep_indices.append(index)
    if not dropped:
        return columns, rows, []
    new_columns = [columns[index] for index in keep_indices]
    new_rows = [[row[index] for index in keep_indices] for row in rows]
    return new_columns, new_rows, dropped


def _table(
    table_id: str,
    title: str,
    columns: list[str],
    rows: list[list[object]],
    sources: list[dict | None],
    *,
    notes: list[str] | None = None,
) -> dict:
    del sources
    columns, rows, notes = apply_table_wording(table_id, columns, rows, notes)
    return {
        "table_id": table_id,
        "title": title,
        "columns": columns,
        "rows": [
            [
                format_value(cell, "p_value" if _is_p_value_column(column) else column)
                for column, cell in zip(columns, row)
            ]
            for row in rows
        ],
        "sources": [],
        "source_set": f"#/source_sets/{_SOURCE_SET_BY_TABLE[table_id]}",
        "notes": list(notes or []),
    }


#: PM pm446 item 2: the saved analysis states two formulas in ASCII; the report prints them in
#: words (the formula itself is the "Minimum detectable amplitude" equation in Appendix A).
_ASCII_MATHS_IN_WORDS: dict[str, str] = {
    "P_floor,band = median PSD (uV^2/Hz) x target band width (Hz)":
        "the floor band power is the median power spectral density (µV²/Hz) times the target band width (Hz)",
    "RMS-equivalent, sqrt(power)": "RMS-equivalent (the square root of the power)",
}

MINIMUM_AMPLITUDE_IN_WORDS: str = (
    "The minimum detectable amplitude (the equation of that name in Appendix A) is the square root "
    "of the floor band power divided by the magnitude of the modelled chain gain G(f) (D-44): "
)


def words_for_ascii_maths(text: str) -> str:
    if not polish.FORMULAS_IN_WORDS:
        return text
    for formula, words in _ASCII_MATHS_IN_WORDS.items():
        text = text.replace(formula, words)
    return text


def _d44_table_notes(report: dict) -> list[str]:
    """Notes printed beside the table: source, assumptions, identity
    digest, and every not-evaluable reason. Reads only saved values."""

    notes = [
        "Source: saved analysis output "
        "outputs/reporting_support/d44_noise_floor_sensitivity.v1.json, computed "
        "after collection from the collected data (D-54); the report only reads and "
        "formats it and does not re-derive any value.",
        (MINIMUM_AMPLITUDE_IN_WORDS if polish.FORMULAS_IN_WORDS else "A_min = sqrt(P_floor,band) / magnitude of G(f) (D-44): ")
        + "the electrode-referred "
        "line amplitude that would raise the ±0.5-Hz target band's power by +3 dB above "
        "the observed noise floor, where G(f) is the modelled chain gain "
        "(ADS1299 sinc³ decimation; Daisy adjacent-sample average).",
    ]
    if report.get("region_rows"):
        # D-149: the Fp1/Fp2 rows come from that region's own noise floor.
        notes.append(
            "Each region has its own rows: the whole head from the 16-channel noise floor, and Fp1 and "
            "Fp2 from their own noise floor (the same neighbourhood rule on those two channels, then "
            "their equal-weight mean), so each region's minimum detectable amplitude comes from its own "
            "aggregate (D-149)."
        )
    if report["status"] == "not_evaluable" and report.get("identity") is None:
        notes.append(
            "Not evaluable: " + str(report.get("reason") or "no reason recorded") + ". "
            "No amplitude is printed and no gains-only figure stands in for it."
        )
        return notes
    assumptions = report.get("assumptions") or {}
    identity = report.get("identity") or {}
    digest = report.get("digest") or {}
    notes.extend(
        [
            "Noise floor (D-54): " + str(assumptions.get("neighbourhood_rule")) + "; "
            "statistic: median power spectral density; pool: "
            + str(assumptions.get("epoch_pool")) + "; Welch settings: "
            + str(assumptions.get("welch_settings")) + "; aggregation: "
            + str(assumptions.get("aggregation")) + "; "
            + words_for_ascii_maths(str(assumptions.get("floor_band_power"))) + ". No pre-experiment "
            "measurement is used.",
            f"Input identity: dataset {identity.get('dataset_id')}; "
            f"{identity.get('accepted_run_count')} accepted Runs; "
            f"{_retained_epoch_text(identity.get('retained_epoch_count'))} retained epochs; rails "
            f"{', '.join(identity.get('rails') or [])}; pipeline {identity.get('pipeline')}; "
            f"Welch policy {identity.get('welch_policy_id')}.",
            str(assumptions.get("retained_epoch_count_note") or ""),
            words_for_ascii_maths(str(assumptions.get("notch_and_amplitude_note") or "")),
            f"Digests: input array {digest.get('input_array_sha256')}; identity "
            f"{digest.get('identity_sha256')}; result {digest.get('result_sha256')}.",
        ]
    )
    if report.get("reason"):
        notes.append("Not evaluable: " + str(report["reason"]) + ".")
    for line in report.get("cell_reasons") or []:
        notes.append("Not evaluable — " + line + ".")
    return [note for note in notes if note]


def _artifact_groups(sources: _SummarySources) -> tuple[dict, int, int]:
    grouped: dict[str, dict] = {}
    artifacts = list(sources.authority.get("artifacts", {}).items())
    for feature in sources.authority.get("run_features", []):
        artifacts.extend(
            (f"run_{feature['position'] + 1:03d}:{key}", artifact)
            for key, artifact in feature.get("artifacts", {}).items()
        )
    for role, artifact in artifacts:
        relative = artifact["source_file"]
        item = grouped.setdefault(relative, {"roles": [], "artifact": artifact})
        item["roles"].append(role)
    component_ids = sorted(
        {
            relative.split("/")[2]
            for relative in grouped
            if relative.startswith("outputs/components/")
            and len(relative.split("/")) > 3
        }
    )
    result_types = sorted(
        {
            Path(relative).name
            for relative in grouped
            if relative.startswith("outputs/components/")
        }
    )
    map_ids = sorted(
        {
            relative.split("/")[2]
            for relative in grouped
            if relative.startswith("outputs/maps/")
            and len(relative.split("/")) > 3
        }
    )
    run_features = list(sources.authority.get("run_features", []))
    timing_count = sum(
        "timing_evidence.v1.jsonl" in feature.get("artifacts", {})
        for feature in run_features
    )
    issue_count = sum(
        "feature_issues.v1.jsonl" in feature.get("artifacts", {})
        for feature in run_features
    )
    missing_count = sum(
        item["artifact"].get("source_status", "available_in_saved_source")
        != "available_in_saved_source"
        for item in grouped.values()
    )
    return (
        {
            "run_features": {
                "run_count": len(run_features),
                "manifest_count": len(run_features),
                "timing_evidence_file_count": timing_count,
                "issues_file_count": issue_count,
                "root_pattern": "derived/experiment1/run_features/run_*/",
                "full_inventory": "analysis_manifest.json",
            },
            "component_models": {
                "component_count": len(component_ids),
                "component_ids": component_ids,
                "available_result_types": result_types,
                "root": "outputs/components/",
                "full_inventory": "analysis_manifest.json",
            },
            "maps": {
                "map_count": len(map_ids),
                "map_ids": map_ids,
                "root": "outputs/maps/",
                "full_inventory": "analysis_manifest.json",
            },
            "canonical_artifacts": {
                "saved_count": len(grouped),
                "missing_or_unavailable_count": missing_count,
                "full_inventory": "analysis_manifest.json",
            },
        },
        len(grouped),
        missing_count,
    )


def _records(columns: list[str], rows: list[list[object]]) -> list[dict]:
    keys = []
    for column in columns:
        key = re.sub(r"[^a-z0-9]+", "_", column.casefold()).strip("_")
        keys.append(key or "value")
    return [dict(zip(keys, row, strict=True)) for row in rows]


def _source_set(description: str, values: list[dict | None]) -> dict:
    return {"description": description, "artifacts": _unique_sources(values)}


def _synthetic_fixture_summary(authority: dict, sources: _SummarySources) -> dict | None:
    metadata = authority["manifest"].get("source_metadata") or {}
    if metadata.get("source_type") != "synthetic_report_fixture":
        return None
    data_root = Path(authority["data_root"])
    fixture_root = data_root.parent
    paths = {
        "parameters": fixture_root / "synthetic_report_fixture_parameters.json",
        "known_truth": fixture_root / "known_truth.json",
        "coverage": fixture_root / "coverage.json",
    }
    if not all(path.is_file() for path in paths.values()):
        return {
            "profile": (metadata.get("synthetic_fixture") or {}).get("fixture_profile"),
            "seed": (metadata.get("synthetic_fixture") or {}).get("seed"),
            "scientific_fixture_config_id": (metadata.get("synthetic_fixture") or {}).get("scientific_fixture_config_id"),
            "availability": "fixture authorities unavailable beside saved workspace",
        }
    values = {
        key: json.loads(path.read_text(encoding="utf-8"))
        for key, path in paths.items()
    }
    parameters = values["parameters"]
    known_truth = values["known_truth"]
    coverage = values["coverage"]
    model = deepcopy(parameters.get("model") or {})
    declared_effects = model.pop("active_condition_effects_db", {})
    equations = model.pop("equations", {})
    variance = model.pop("variance_parameters", {})
    component_baseline = model.get("component_baseline") or {}
    derived = {
        "channel_offsets_db": model.pop("channel_offsets_db", []),
        "component_baseline_values_db_by_component": component_baseline.pop(
            "values_db_by_component", {}
        ),
    }
    artifacts = {
        key: sources.reference_for_artifact(
            {"path": path, "source_file": path.name},
            schema=values[key].get("schema_version"),
        )
        for key, path in paths.items()
    }
    return {
        "profile": parameters.get("fixture_profile"),
        "seed": parameters.get("seed"),
        "scientific_fixture_config_id": parameters.get("scientific_fixture_config_id"),
        "equations": equations,
        "independent_generator_parameters": model,
        "declared_active_effects": declared_effects,
        "declared_null_effects": known_truth.get("declared_null_effects") or [],
        "variance_parameters": variance,
        "derived_parameters": derived,
        "coverage": coverage,
        "upstream_limitations": list(coverage.get("not_validated") or []),
        "artifacts": artifacts,
    }


def authority_state_note(mode: object) -> str:
    """Audit A11: the report-authority table note; the PIPELINE_TEST sentence only in that mode."""

    if mode == "FINAL_EMPIRICAL_REPORT":
        return (
            "This FINAL_EMPIRICAL_REPORT was generated only because every required slot is FROZEN "
            "and bound from the freeze record. These slots do not change statistical results."
        )
    return (
        "PIPELINE_TEST may display unresolved states. FINAL_EMPIRICAL_REPORT generation fails closed "
        "unless every required slot is FROZEN and bound. These slots do not change statistical results."
    )


def prepare_report_summary(
    report_id: str,
    authority: dict,
    *,
    producer: dict | None = None,
    report_finality: dict | None = None,
) -> dict:
    """Build a compact report-data artifact from already-saved results."""

    sources = _SummarySources(authority)
    manifest = authority["manifest"]
    dataset = authority["dataset"]["manifest"]
    states = authority["states"]
    wording = run_wording(run_count_of(states))
    # (d) whether this report reflects synthetic/rehearsal
    # data at all -- computed early (before any table/subsection content
    # that needs to know it) from the same source_metadata.source_type field
    # _synthetic_fixture_summary keys off of, further down in this module.
    is_synthetic_source = (
        str((manifest.get("source_metadata") or {}).get("source_type") or "")
        == "synthetic_report_fixture"
    )
    fixture_profile = ((manifest.get("source_metadata") or {}).get("synthetic_fixture") or {}).get("fixture_profile")
    registry_key = "inputs/component_control_registry.v1.json"
    registry = sources.load(registry_key) or {"components": []}
    components = list(registry.get("components") or [])
    multiplicity_key = "multiplicity/planned_families.v2.json"
    multiplicity = sources.load(multiplicity_key) or manifest.get("multiplicity") or {}
    # the saved six-family results and their reporting extensions.
    d78_key = "multiplicity/confirmatory_families.v4.json"
    d78_saved = sources.load(d78_key) or {}
    # The file name is unchanged across D-149; the reference names the saved wrapper and family
    # schemas read from the file itself (v1 = four tests per family; v2 = eight, two regions).
    _d78_form_schema = d78_view.raw_form(d78_saved).get("schema_version")
    if d78_saved:
        sources.reference(
            d78_key,
            schema=" / ".join(
                str(value) for value in (
                    d78_saved.get("schema_version") or _SCHEMA_BY_NAME["confirmatory_families.v4.json"],
                    _d78_form_schema,
                ) if value
            ),
        )
    d78_regional = d78_view.is_regional(d78_saved)
    # stats-review F8: an older saved four-test (whole-head) analysis is worded as such.
    d78_four_test = bool(d78_view.raw_form(d78_saved).get("tests")) and not d78_regional
    d78_family_words = "eight" if d78_regional else "four"
    _confirmatory_table_words = {4: "four", 6: "six"}.get(
        len(d78_view.confirmatory_family_order(d78_saved)), str(len(d78_view.confirmatory_family_order(d78_saved)))
    )
    d82c_key = "reporting_support/d82_compatible_interference.v1.json"
    d82c_saved = sources.load(d82c_key) or {}
    dod_key = "supporting/difference_of_differences.v1.json"
    dod_saved = sources.load(dod_key) or {}
    slice_key = "reporting_support/slice_dependence.v1.json"
    slice_saved = sources.load(slice_key) or {}
    path_registry_components = list(
        (sources.load("inputs/path_screened_control_registry.v2.json") or {}).get("components") or []
    )

    issue_count = 0
    timing_count = 0
    run_rows = []
    accepted = list(dataset.get("accepted_inputs") or [])
    for index, feature in enumerate(authority.get("run_features", [])):
        feature_artifacts = feature.get("artifacts", {})
        issues = feature_artifacts.get("feature_issues.v1.jsonl")
        timing = feature_artifacts.get("timing_evidence.v1.jsonl")
        run_issues = _count_jsonl(issues["path"]) if issues else 0
        run_timing = _count_jsonl(timing["path"]) if timing else 0
        issue_count += run_issues
        timing_count += run_timing
        accepted_row = accepted[index] if index < len(accepted) else {}
        feature_manifest = feature.get("manifest") or {}
        run_rows.append(
            [
                feature_manifest.get("run_id", f"run_{index + 1:03d}"),
                accepted_row.get("reversal_pair_id", "not recorded"),
                accepted_row.get("reversal_role", "not recorded"),
                run_timing,
                run_issues,
                "available" if feature_artifacts else "unavailable",
            ]
        )

    missing_cells = 0
    run_cell_artifact_count = 0
    for key, artifact in authority.get("artifacts", {}).items():
        if not key.endswith("/run_cells_db.f64.npy"):
            continue
        run_cell_artifact_count += 1
        values = np.load(artifact["path"], allow_pickle=False, mmap_mode="r")
        missing_cells += int(values.size - np.count_nonzero(np.isfinite(values)))
    missing_display: object = missing_cells if run_cell_artifact_count else "not saved"

    analysis_ref = sources.reference("analysis_manifest.v2.json")
    dataset_ref = sources.reference_for_artifact(
        {
            "path": authority["dataset"]["path"],
            "source_file": authority["dataset"]["manifest_ref"],
        },
        schema=dataset.get("schema_version"),
    )
    dataset_rows = [
        ["Dataset", dataset.get("dataset_id")],
        ["Counted Runs (accepted or failed QC)" if d84_outcome_counts(dataset) is not None else "Accepted Runs", len(accepted)],
        ["Expected Runs", states.get("run_count", wording.runs)],
        ["Reversal pairs", len({row.get("reversal_pair_id") for row in accepted if row.get("reversal_pair_id")})],
        ["Timing-evidence records", timing_count],
        ["Conditions", ", ".join(str(value) for value in sorted({c.get("active_condition_hz") for c in components if c.get("active_condition_hz") is not None})) or "not saved"],
        ["Recordings", "SD card; live stream"],
        ["Major QC status", "No feature issues" if issue_count == 0 else f"{issue_count} feature issue record(s)"],
        ["Missing Run-cell values", missing_display],
    ]
    equipment_rows = [
        ["Head-mounted display", "Meta Quest 2", "Displays the fixed full-white scene at 72, 80, 90, or 120 Hz"],
        ["Biosensing board", "OpenBCI Cyton", "Records channels 1–8 and writes the physical SD-card data"],
        ["Expansion module", "OpenBCI Daisy", "Adds channels 9–16 for 16-channel operation"],
        ["SD-card recording path", "On-board microSD card", "Stores the physical 250-samples-per-second recording"],
        ["Conductive phantom", "Watermelon (Citrullus lanatus), commercially obtained", "Conducts like a head but has no eye, blink, muscle or brain activity"],
        ["Electrode cap", "OpenBCI EEG Electrocap, large, coated Ag/AgCl", "Holds the 16 measurement sites, reference (REF) and ground (GND)"],
        ["Conductive gel", "ZERO GEL (VARIA, 250 ml)", "Makes electrical contact between the cap electrodes and the phantom"],
        ["Y-splitter cable", Y_SPLITTER_FACT, "Connects the Cyton and Daisy boards to the same electrode; the Y-splitter also joins both SRB pins to REF"],
    ]
    # board pins per the OpenBCI cap guide. Cyton bottom N1P-N8P = channels 1-8
    # Daisy bottom N1P-N8P = channels 9-16; both bottom SRB pins via the Y-splitter to
    # REF (CPz); the Cyton bottom BIAS pin to GND (AFz).
    montage_locations = [
        ("Fp1", "Left pre-frontal", "Gray"), ("Fp2", "Right pre-frontal", "Purple"),
        ("F7", "Left inferior frontal", "Blue"), ("F3", "Left mid-frontal", "Green"),
        ("Fz", "Midline frontal", "Yellow"), ("F4", "Right mid-frontal", "Orange"),
        ("F8", "Right inferior frontal", "Red"), ("T3", "Left temporal", "Brown"),
        ("C3", "Left central", "Gray"), ("Cz", "Midline central", "Purple"),
        ("C4", "Right central", "Blue"), ("T4", "Right temporal", "Green"),
        ("P3", "Left parietal", "Yellow"), ("P4", "Right parietal", "Orange"),
        ("O1", "Left occipital", "Red"), ("O2", "Right occipital", "Brown"),
    ]
    montage_rows = [
        [
            (
                f"Cyton bottom N{index}P"
                if index <= 8
                else f"Daisy bottom N{index - 8}P"
            ),
            str(index),
            f"{electrode} — {location}",
            colour,
        ]
        for index, (electrode, location, colour) in enumerate(montage_locations, 1)
    ]

    key_rows = []
    key_display_rows = []
    primary_rows = []
    primary_component_results_by_id: dict[str, dict] = {}
    dependence_outcomes_by_id: dict[str, str] = {}
    dependence_outcomes_by_recording_id: dict[str, dict[str, str]] = {}
    dependence_results_by_id: dict[str, dict] = {}
    primary_display_rows = []
    coordinate_rows = []
    control_matrix_rows = []
    primary_sentence_rows = []
    primary_sources: list[dict | None] = [sources.reference(multiplicity_key)]
    primary_fields = []
    run_level_diagnostic_summaries = []
    accepted_by_run = {
        str(row.get("run_id")): row for row in accepted if row.get("run_id")
    }
    registry_ref = sources.reference(registry_key)
    for index, component in enumerate(components):
        component_id = str(component.get("component_id"))
        hypothesis = _hypothesis(component)
        primary_key = f"components/{component_id}/primary_run_level.v1.json"
        primary = sources.load(primary_key) or {}
        primary_component_results_by_id[component_id] = primary
        contrasts = primary.get("pathways") or {}
        component_sources = [
            sources.reference(primary_key, component=component_id),
        ]
        primary_sources.extend(component_sources)
        diagnostic_key = f"components/{component_id}/run_level_diagnostics.v1.json"
        saved_diagnostics = sources.load(diagnostic_key) or {}
        for diagnostic_stream in ("sd", "wireless"):
            saved_pathway = (saved_diagnostics.get("pathways") or {}).get(diagnostic_stream) or {}
            labels = list(saved_pathway.get("run_ids") or [])
            values = list(saved_pathway.get("values_db") or [])
            if labels and len(labels) == len(values):
                run_level_diagnostic_summaries.append(
                    {
                        "component": _component_label(component),
                        "component_id": component_id,
                        "stream": diagnostic_stream,
                        "observations": [
                            {
                                "run_id": run_id,
                                "reversal_pair_id": (accepted_by_run.get(str(run_id)) or {}).get("reversal_pair_id", "not recorded"),
                                "value_db": value,
                            }
                            for run_id, value in zip(labels, values, strict=True)
                        ],
                        "mean_db": saved_pathway.get("mean_db"),
                        "median_db": saved_pathway.get("median_db"),
                        "sample_standard_deviation_db": saved_pathway.get("sample_standard_deviation_db"),
                        "interquartile_range_db": saved_pathway.get("interquartile_range_db"),
                        "range_db": saved_pathway.get("range_db"),
                        "confidence_interval_95_db": saved_pathway.get("confidence_interval_95_db"),
                        "skewness_bias_corrected": saved_pathway.get("skewness_bias_corrected"),
                        "shapiro_wilk": saved_pathway.get("shapiro_wilk"),
                        "histogram": saved_pathway.get("histogram"),
                        "qq_plot": saved_pathway.get("qq_plot"),
                        "source": sources.reference(diagnostic_key, component=component_id),
                    }
                )
                primary_sources.append(sources.reference(diagnostic_key, component=component_id))
        estimates = {}
        confidence_intervals = {}
        stream_p_values = {}
        for stream in ("sd", "wireless"):
            result = contrasts.get(stream) or {}
            estimate = result.get("mean_difference_db")
            estimates[stream] = estimate
            confidence_intervals[stream] = result.get("confidence_interval_95_db")
            raw_p = result.get("p_value")
            stream_p_values[stream] = raw_p
            field = sources.field(
                primary_key,
                field_id=f"primary.{component_id}.{stream}.estimate_db",
                pointer=f"/pathways/{stream}/mean_difference_db",
                value=estimate,
                display=(
                    f"{_component_label(component)} {stream}: "
                    f"{format_value(estimate, 'estimate_db')} dB"
                ),
            )
            if field and isinstance(estimate, (int, float)):
                primary_fields.append(field)
            ci = result.get("confidence_interval_95_db")
            ci_field = sources.field(
                primary_key,
                field_id=f"primary.{component_id}.{stream}.confidence_interval_95_db",
                pointer=f"/pathways/{stream}/confidence_interval_95_db",
                value=ci,
            )
            if ci_field and isinstance(ci, list) and len(ci) == 2:
                # pm574 B1: the unit and df of this interval, as words, for the figure caption.
                basis_text = d78_view.interval_basis_text(
                    result.get("analysis_basis"), result.get("degrees_of_freedom"), run_count_of(states)
                )
                if basis_text:
                    ci_field["interval_basis"] = basis_text
                primary_fields.append(ci_field)
        harmonic_label = _harmonic_reader(component.get("harmonic"))
        harmonic_display = harmonic_label
        controls = ", ".join(
            str(value) for value in component.get("final_control_conditions_hz") or []
        ) or "—"
        coordinate_rows.append(
            [
                f"{component.get('active_condition_hz')} Hz",
                harmonic_display,
                f"{_hz(component.get('physical_frequency_hz'))} Hz",
                f"{_hz((component.get('aliases_hz') or {}).get('wireless'))} Hz",
                f"{_hz((component.get('aliases_hz') or {}).get('sd'))} Hz",
            ]
        )
        active_condition = component.get("active_condition_hz")
        final_controls = set(component.get("final_control_conditions_hz") or [])
        control_matrix_rows.append(
            [
                f"{active_condition} Hz · {harmonic_display}",
                *[
                    "A" if condition == active_condition else "C" if condition in final_controls else "—"
                    for condition in (72, 80, 90, 120)
                ],
            ]
        )
        for name, value in (
            ("component_id", component.get("component_id")),
            ("active_condition_hz", component.get("active_condition_hz")),
            ("harmonic", component.get("harmonic")),
            ("physical_frequency_hz", component.get("physical_frequency_hz")),
            ("aliases_hz.wireless", (component.get("aliases_hz") or {}).get("wireless")),
            ("aliases_hz.sd", (component.get("aliases_hz") or {}).get("sd")),
        ):
            pointer = "/components/{}/{}".format(index, name.replace(".", "/"))
            field = sources.field(
                registry_key,
                field_id=f"components.registry.components.{index}.{name}",
                pointer=pointer,
                value=value,
            )
            if field:
                primary_fields.append(field)
        for control_index, value in enumerate(
            component.get("final_control_conditions_hz") or []
        ):
            field = sources.field(
                registry_key,
                field_id=(
                    f"components.registry.components.{index}."
                    f"final_control_conditions_hz.{control_index}"
                ),
                pointer=(
                    f"/components/{index}/final_control_conditions_hz/{control_index}"
                ),
                value=value,
            )
            if field:
                primary_fields.append(field)

    harmonic_reader_order = {"Fundamental": 1, "Second harmonic": 2, "Third harmonic": 3}
    coordinate_rows.sort(key=lambda row: (float(str(row[0]).split()[0]), harmonic_reader_order.get(row[1], 99)))
    control_matrix_rows.sort(key=lambda row: (float(str(row[0]).split()[0]), {"1st": 1, "2nd": 2, "3rd": 3}.get(str(row[0]).split("·")[1].strip().split()[0], 99)))
    family_order = {"H1": 1, "H2": 2, "H3": 3}
    diagnostics = {
        "model_count": 0,
        "complete_model_count": 0,
        "warning_count": 0,
        "flagged_models": [],
    }
    supporting_tables = []
    wilcoxon_rows = []
    wilcoxon_bases: list[object] = []
    wilcoxon_component_rows = []
    wilcoxon_not_evaluated: list = []
    friedman_rows = []
    anova_rows = []
    influence_rows = []
    influence_older_schema = {}
    lmm_rows = []
    lmm_diagnostic_rows = []
    supporting_sources: list[dict | None] = [sources.reference(multiplicity_key)]
    for component in components:
        component_id = str(component.get("component_id"))
        model_key = f"components/{component_id}/lmm_sensitivity.v2.json"
        models = sources.load(model_key)
        if models:
            # one exploratory fit per recording; a component is
            # "accepted" only when both of its recordings' fits were.
            fits = {stream: (models.get(stream) or {}) for stream in ("sd", "wireless")}
            diagnostics["model_count"] += 1
            complete = all(fit.get("status") == "complete" for fit in fits.values())
            diagnostics["complete_model_count"] += int(complete)
            warnings = [
                *(w for fit in fits.values() for w in fit.get("convergence_warnings") or [])
            ]
            diagnostics["warning_count"] += len(warnings) + int(not complete)
            if warnings or not complete:
                diagnostics["flagged_models"].append(
                    {
                        "component": component_id,
                        "status": "complete" if complete else "not_evaluable",
                        "warnings": warnings,
                        "warning_categories": _warning_categories(
                            warnings, "complete" if complete else "not_evaluable"
                        ),
                    }
                )
            supporting_sources.append(sources.reference(model_key, component=component_id))
            contrast_key = f"components/{component_id}/lmm_sensitivity_contrasts.v2.json"
            contrasts = sources.load(contrast_key) or {}
            sd_contrast = contrasts.get("sd") or {}
            wireless_contrast = contrasts.get("wireless") or {}
            lmm_rows.append(
                [
                    _component_label(component),
                    "Accepted" if complete else "Not evaluable",
                    sd_contrast.get("estimate_db") if fits["sd"].get("status") == "complete" else None,
                    sd_contrast.get("standard_error_db") if fits["sd"].get("status") == "complete" else None,
                    wireless_contrast.get("estimate_db") if fits["wireless"].get("status") == "complete" else None,
                    wireless_contrast.get("standard_error_db") if fits["wireless"].get("status") == "complete" else None,
                    "Each recording's own active minus equal-weight predefined controls, from a model fitted on that recording alone",
                    "; ".join(
                        f"{'SD' if stream == 'sd' else 'Wireless'}: {_lmm_acceptance_summary(fit)}"
                        for stream, fit in fits.items()
                    ),
                ]
            )
            for stream, model in fits.items():
                model_complete = model.get("status") == "complete"
                policy = model.get("policy") or {}
                eigenvalues = [
                    value for value in model.get("hessian_eigenvalues") or []
                    if isinstance(value, (int, float))
                ]
                lmm_diagnostic_rows.append([
                    _component_label(component),
                    "SD card" if stream == "sd" else "Wireless",
                    model.get("status"),
                    model.get("strict_acceptance_result", "accepted" if model_complete else "not accepted"),
                    model.get("converged"),
                    model.get("optimizer_attempt_count"),
                    model.get("gradient_max_abs"),
                    policy.get("absolute_gradient_tolerance"),
                    [min(eigenvalues), max(eigenvalues)] if eigenvalues else None,
                    model.get("run_variance"),
                    model.get("run_epoch_variance"),
                    model.get("singularity_tolerance"),
                    len(model.get("convergence_warnings") or []),
                    _lmm_failure_reason(model) if not model_complete else "none",
                ])
        # D-149 (ruling 3): the rank check, the analysis of variance and the Friedman test are
        # made per region, eight per family (Holm keyed by test id). The whole head reads the
        # unchanged per-component files; Fp1/Fp2 reads components/<id>/regions/fp1_fp2/, and is
        # skipped when this saved analysis has no such files (an output from before D-149).
        for _region_id, _region_root, _region_key, _region_suffix in (
            ("whole_head", f"components/{component_id}/", component_id, ""),
            ("fp1_fp2", f"components/{component_id}/regions/fp1_fp2/", f"{component_id}@fp1_fp2", ", Fp1 and Fp2"),
        ):
            wilcoxon_key = f"{_region_root}wilcoxon_hl_robustness.v2.json"
            wilcoxon = sources.load(wilcoxon_key)
            if wilcoxon is None and _region_id != "whole_head":
                continue
            wilcoxon = wilcoxon or {}
            wilcoxon_adjusted_by_stream = {
                stream: _d78_adjusted_p(
                    multiplicity.get("wilcoxon_robustness_by_d78_family"), stream, _region_key
                )
                for stream in ("sd", "wireless")
            }
            for stream in ("sd", "wireless"):
                result = wilcoxon.get(stream) or {}
                wilcoxon_rows.append(
                    [
                        _component_label(component) + _region_suffix,
                        stream.upper() if stream == "sd" else "Wireless",
                        result.get("hodges_lehmann_pseudomedian_db"),
                        result.get("confidence_interval_db"),
                        result.get("statistic"),
                        result.get("p_value"),
                        wilcoxon_adjusted_by_stream[stream],
                        result.get("n"),
                        result.get("zero_count"),
                    ]
                )
                wilcoxon_bases.append(result.get("analysis_basis"))
                if result.get("status") == "not_evaluable":
                    wilcoxon_not_evaluated.append(
                        (result.get("analysis_basis"), result.get("n"), result.get("minimum_n"))
                    )
            supporting_sources.append(sources.reference(wilcoxon_key, component=component_id))
            sd_wilcoxon = wilcoxon.get("sd") or {}
            wireless_wilcoxon = wilcoxon.get("wireless") or {}

            def _rank_cells(result: dict) -> list:
                if result.get("status") == "not_evaluable":
                    why = _rank_not_evaluated_words(
                        result.get("n"), result.get("minimum_n"), result.get("analysis_basis")
                    )
                    return [why, "n/a: not evaluated", "n/a: not evaluated"]
                return [
                    result.get("hodges_lehmann_pseudomedian_db"),
                    result.get("confidence_interval_db"),
                    result.get("p_value"),
                ]

            def _rank_holm(stream: str, result: dict) -> object:
                adjusted = wilcoxon_adjusted_by_stream[stream]
                if adjusted is not None:
                    return adjusted
                if result.get("status") == "not_evaluable":
                    return "n/a: not evaluated"
                status = _d78_family_status(
                    multiplicity.get("wilcoxon_robustness_by_d78_family"), stream, _region_key
                )
                if status and status.startswith("not_evaluable"):
                    return "n/a: family incomplete (a test in it was not evaluated), so no Holm p"
                return adjusted

            wilcoxon_component_rows.append(
                [
                    _harmonic_reader(component.get("harmonic")),
                    component.get("active_condition_hz"),
                    ", ".join(str(value) for value in component.get("final_control_conditions_hz") or []) or "—",
                    *_rank_cells(sd_wilcoxon),
                    *_rank_cells(wireless_wilcoxon),
                    _rank_holm("sd", sd_wilcoxon),
                    _rank_holm("wireless", wireless_wilcoxon),
                    _region_suffix,
                ]
            )

            friedman_key = f"{_region_root}friedman.v1.json"
            friedman = sources.load(friedman_key) or {}
            anova_key = f"{_region_root}rm_anova_refresh.v1.json"
            anova = sources.load(anova_key) or {}
            for stream in ("sd", "wireless"):
                result = friedman.get(stream) or {}
                friedman_rows.append(
                    [
                        _component_label(component) + _region_suffix,
                        stream.upper() if stream == "sd" else "Wireless",
                        result.get("statistic"),
                        result.get("degrees_of_freedom"),
                        result.get("p_value"),
                        _d78_adjusted_p(
                            multiplicity.get("friedman_by_d78_family"), stream, _region_key
                        ),
                        result.get("n_runs"),
                        *_unit_fields(result, wording.runs),
                    ]
                )
                anova_result = anova.get(stream) or {}
                for effect_id, result in (anova_result.get("effects") or {}).items():
                    anova_rows.append(
                        [
                            _component_label(component) + _region_suffix,
                            "SD" if stream == "sd" else "Wireless",
                            _human_anova_effect(result.get("effect", effect_id)),
                            result.get("degrees_of_freedom"),
                            result.get("corrected_degrees_of_freedom"),
                            result.get("f_value"),
                            result.get("p_value_greenhouse_geisser"),
                            _d78_adjusted_p(
                                multiplicity.get("anova_by_d78_family"), stream, _region_key
                            ),
                            result.get("greenhouse_geisser_epsilon"),
                            result.get("partial_eta_squared"),
                            *_unit_fields(anova_result, wording.runs),
                        ]
                    )
            supporting_sources.append(sources.reference(friedman_key, component=component_id))
            supporting_sources.append(sources.reference(anova_key, component=component_id))

        influence_key = f"components/{component_id}/leave_one_run_out_primary.v2.json"
        influence = sources.load(influence_key) or {}
        older = leave_one_out_older_schema(influence)
        if older:
            # Saved before the per-recording format: say so, never read it as v2.
            influence_older_schema[component_id] = older
            influence = {}
        for stream in ("sd", "wireless"):
            full = ((influence.get("full_24_run_primary") or {}).get(stream) or {}).get(
                "mean_difference_db"
            )
            omissions = [
                (row.get("omitted_unit_id"), row.get("mean_difference_db"))
                for row in (influence.get("omissions_by_recording") or {}).get(stream) or []
            ]
            numeric = [(run, value) for run, value in omissions if isinstance(value, (int, float))]
            if numeric and isinstance(full, (int, float)):
                most = max(numeric, key=lambda row: abs(row[1] - full))
                low = min(value for _, value in numeric)
                high = max(value for _, value in numeric)
                change = abs(most[1] - full)
                sign_changed = any(
                    value != 0 and full != 0 and (value > 0) != (full > 0)
                    for _, value in numeric
                )
            else:
                most, low, high, change, sign_changed = (None, None), None, None, None, None
            influence_rows.append(
                [
                    _component_label(component),
                    stream.upper() if stream == "sd" else "Wireless",
                    full,
                    [low, high] if low is not None else None,
                    change,
                    sign_changed,
                    most[0],
                ]
            )
        supporting_sources.append(sources.reference(influence_key, component=component_id))

    show_wilcoxon_zeros = any(row[8] not in {0, None} for row in wilcoxon_rows)
    wilcoxon_component_rows.sort(
        key=lambda row: (harmonic_reader_order.get(row[0], 99), float(row[1]))
    )
    friedman_display_rows = [row[:6] + [row[7]] for row in friedman_rows]
    anova_display_rows = []
    for row in anova_rows:
        corrected = row[4] if isinstance(row[4], (list, tuple)) else row[3]
        if isinstance(corrected, (list, tuple)) and len(corrected) == 2:
            f_text = (
                f"F({_display(corrected[0])}, {_display(corrected[1])}) = "
                f"{_display(row[5])}"
            )
        else:
            f_text = f"F = {_display(row[5])}"
        anova_display_rows.append(
            [row[0], row[1], row[2], f_text, row[6], row[7], row[8], row[9], row[10]]
        )
    lmm_rows.sort(
        key=lambda row: (
            harmonic_reader_order.get(str(row[0]).rsplit(" — ", 1)[0], 99),
            int(str(row[0]).rsplit(" — ", 1)[1].split()[0]),
        )
    )
    # D-178: with the third harmonics saved as exploratory families, their rows are labelled so.
    exploratory_third = bool(d78_view.exploratory_family_order(d78_saved))
    third_harmonic_rows_note = (
        " Third-harmonic rows are exploratory (D-178); their p and Holm p support no claim."
        if exploratory_third
        else ""
    )
    wilcoxon_tables = []
    wilcoxon_ids = {
        "Fundamental": "wilcoxon-summary-fundamental",
        "Second harmonic": "wilcoxon-summary-second-harmonic",
        "Third harmonic": "wilcoxon-summary-third-harmonic",
    }
    for harmonic_label, table_id in wilcoxon_ids.items():
        rows = []
        for row in wilcoxon_component_rows:
            if row[0] != harmonic_label:
                continue
            # pm577 (c): each row names its region.
            region = "Fp1 and Fp2" if "Fp1" in str(row[11] or "") else "whole head"
            rows.extend([
                [row[1], row[2], region, "SD-card", row[3], row[4], row[5], row[9]],
                [row[1], row[2], region, "Wireless", row[6], row[7], row[8], row[10]],
            ])
        wilcoxon_tables.append(_table(
            table_id,
            f"{harmonic_label} Wilcoxon signed-rank and Hodges–Lehmann results",
            ["Refresh setting (Hz)", "Control setting(s) (Hz)", "Region", "Recording path", "Hodges–Lehmann estimate (dB)", "95% confidence interval", "One-sided p-value", "Holm-adjusted p-value"],
            rows,
            supporting_sources,
            notes=[
                "Each component occupies two recording rows. The rank-based check is a robustness check only and "
                + (
                    "decides nothing; the verdicts are in the family tables. "
                    if d78_view.decision_floor(d78_saved, wording.runs) is None
                    # stats-review F3: below the decision floor no verdict exists.
                    else "decides nothing; the family tables report the same tests descriptively. "
                )
                + (
                    "Each row is one exploratory third-harmonic test (D-178) on its own recording; its "
                    "Holm-adjusted p is taken inside that exploratory family, as saved, and like the "
                    "one-sided p it supports no claim."
                    if exploratory_third and harmonic_label == "Third harmonic"
                    else "Each row is one confirmatory test on its own "
                    "recording, and the Holm-adjusted p is taken inside that test's own family."
                )
            ],
        ))
    supporting_tables.extend(
        [
            *wilcoxon_tables,
            _table(
                "anova-summary",
                "Repeated-measures analysis of variance summary",
                ["Component", "Recording", "Effect", "F(df1, df2)", "Greenhouse–Geisser p-value", "Holm-adjusted p-value", "Greenhouse–Geisser ε", "Partial η²", "Unit used"],
                anova_display_rows,
                supporting_sources,
                notes=[
                    "One-way repeated-measures analysis on each recording separately (refresh-rate factor only). Greenhouse–Geisser correction adjusts the within-subject degrees of freedom and p-value when sphericity is not assumed. Holm adjustment is taken inside the test's own family. Each row uses the same unit as the main test for that component on that recording: the " + f"{wording.runs} Runs, or the {wording.pairs} reversal-pair means" + " where the run-order check switched it (D-83); the unit is printed in the last column. " + SAME_TARGET_POSITION_NOTE + third_harmonic_rows_note
                ],
            ),
            _table(
                "friedman-summary",
                "Friedman summary",
                ["Component", "Stream", "χ²", "df", "p", "Holm p", "Unit used"],
                friedman_display_rows,
                supporting_sources,
                notes=[
                    "Each row uses the same unit as the main test for that component on that recording: the " + f"{wording.runs} Runs, or the {wording.pairs} reversal-pair means" + " where the run-order check switched it (D-83); the unit is printed in the last column. "
                    + SAME_TARGET_POSITION_NOTE
                    + third_harmonic_rows_note
                ],
            ),
            _table(
                "diagnostic-summary",
                LMM_TABLE_TITLE,
                *_diagnostic_summary_table_columns_and_rows(lmm_rows),
                supporting_sources,
                notes=_diagnostic_summary_table_notes(lmm_rows),
            ),
        ]
    )
    if any(isinstance(row[2], (int, float)) for row in influence_rows):
        supporting_tables.append(
            _table(
                "influence-summary",
                "Leave-one-Run-out influence summary",
                ["Component", "Stream", "Full Δ (dB)", "Omission range (dB)", "Max |change| (dB)", "Sign changed", "Most influential Run"],
                influence_rows,
                supporting_sources,
            )
        )

    map_rows = []
    cluster_rows = []
    cluster_detail_rows = []
    fdr_rows = []
    map_sources: list[dict | None] = []
    map_ids = sorted(
        {
            key.split("/")[1]
            for key in authority.get("artifacts", {})
            if key.startswith("maps/") and key.endswith("/cluster_result.v1.json")
        }
    )
    for map_id in map_ids:
        cluster_key = f"maps/{map_id}/cluster_result.v1.json"
        fdr_key = f"maps/{map_id}/pointwise_fdr_result.v1.json"
        cluster = sources.load(cluster_key) or {}
        fdr = sources.load(fdr_key) or {}
        clusters = list(cluster.get("clusters") or [])
        significant = [row for row in clusters if row.get("familywise_significant")]
        frequencies = [
            float(value)
            for row in significant
            for value in (row.get("frequency_range_hz") or [])
            if isinstance(value, (int, float)) and math.isfinite(float(value))
        ]
        extents = (
            f"{min(frequencies):g}–{max(frequencies):g} Hz"
            if frequencies else "none"
        )
        cluster_p_values = [
            float(row["cluster_p_value"])
            for row in significant
            if isinstance(row.get("cluster_p_value"), (int, float))
        ]
        p_values = min(cluster_p_values) if cluster_p_values else None
        map_label = _human_map_label(map_id)
        map_rows.append(
            [
                map_label,
                len(clusters),
                len(significant),
                extents,
                p_values,
                fdr.get("rejection_count"),
                fdr.get("critical_p_value"),
            ]
        )
        cluster_rows.append(
            map_rows[-1][:4] + [p_values if p_values is not None else "n/a: no significant cluster"]
        )
        for row in significant:
            frequency_range = row.get("frequency_range_hz") or []
            frequency_span = (
                f"{float(frequency_range[0]):g}–{float(frequency_range[-1]):g} Hz"
                if len(frequency_range) >= 2
                else "—"
            )
            electrodes = row.get("electrodes") or []
            spatial_extent = ", ".join(str(value) for value in electrodes) or (
                f"{len(row.get('channel_indices') or [])} channels"
                if row.get("channel_indices")
                else "—"
            )
            cluster_detail_rows.append(
                [
                    map_label,
                    row.get("cluster_index"),
                    frequency_span,
                    spatial_extent,
                    row.get("mass"),
                    row.get("cluster_p_value"),
                ]
            )
        saved_frequency = cluster.get("frequency_hz") or []
        frequency_scope = (
            f"{float(saved_frequency[0]):g}–{float(saved_frequency[-1]):g} Hz"
            if len(saved_frequency) >= 2
            else "—"
        )
        fdr_rows.append(
            [
                map_label,
                fdr.get("family_size"),
                fdr.get("rejection_count"),
                fdr.get("q"),
                fdr.get("critical_p_value")
                if fdr.get("critical_p_value") is not None
                else ("n/a: no FDR discovery, so no BH critical p" if fdr.get("rejection_count") == 0 else None),
                frequency_scope,
                str(fdr.get("status") or "not available").replace("_", " ").title(),
            ]
        )
        map_sources.extend([sources.reference(cluster_key), sources.reference(fdr_key)])

    acquisition_qc_key = "reporting_support/acquisition_qc_summary.v1.json"
    processing_sensitivity_key = "reporting_support/processing_sensitivity_summary.v1.json"
    d44_noise_floor_key = "reporting_support/d44_noise_floor_sensitivity.v1.json"
    d44_noise_floor_saved = sources.load(d44_noise_floor_key)
    d44_report = sensitivity_rows_for_report(d44_noise_floor_saved, manifest)
    acquisition_qc_support = sources.load(acquisition_qc_key) or {}
    processing_sensitivity_support = sources.load(processing_sensitivity_key) or {}
    processing_by_key = {
        (row.get("component_id"), row.get("pathway"), row.get("pipeline")): row
        for row in processing_sensitivity_support.get("series") or []
    }
    processing_rows = []
    for component in components:
        component_id = component.get("component_id")
        for pathway in ("sd", "wireless"):
            value = lambda pipeline: (
                processing_by_key.get((component_id, pathway, pipeline)) or {}
            ).get("mean_active_minus_control_db")
            processing_rows.append([
                _harmonic_reader(component.get("harmonic")),
                component.get("active_condition_hz"),
                "SD-card" if pathway == "sd" else "Wireless",
                value("raw"),
                value("highpass_notch"),
                value("highpass_notch_lowpass40"),
            ])
    processing_rows.sort(
        key=lambda row: (harmonic_reader_order.get(row[0], 99), float(row[1]), row[2])
    )
    mains_key = "descriptive/mains_frequency_context.v1.json"
    mains = sources.load(mains_key) or {}
    mains_summary = mains.get("study_summary") or {}
    mains_rows = [
        ["Tracker observations", mains_summary.get("tracker_observation_count")],
        ["Locked observations", mains_summary.get("locked_observation_count")],
        ["Lock fraction", mains_summary.get("lock_fraction")],
        ["Median (Hz)", mains_summary.get("mains_median_hz")],
        ["Mean (Hz)", mains_summary.get("mains_mean_hz")],
        ["Minimum (Hz)", mains_summary.get("mains_min_hz")],
        ["Maximum (Hz)", mains_summary.get("mains_max_hz")],
        ["SD (Hz)", mains_summary.get("mains_standard_deviation_hz")],
        ["Nominal reference (Hz)", mains_summary.get("nominal_reference_hz")],
    ]

    artifact_groups, artifact_count, unavailable_artifact_count = _artifact_groups(
        sources
    )
    dependencies = manifest.get("dependency_versions") or {}
    packages = dependencies.get("packages") or {}
    package_labels = {
        "mne": "MNE", "numpy": "NumPy", "pandas": "pandas",
        "scipy": "SciPy", "statsmodels": "statsmodels",
    }
    package_text = "; ".join(
        f"{package_labels.get(str(key), str(key))} {value}"
        for key, value in sorted(packages.items())
    ) or "Not available"
    report_finality = report_finality or {
        "mode": "PIPELINE_TEST",
        "required_authorities_frozen": False,
        "authority_slots": [],
    }
    # pm154: the report states what the freeze recorded (report slot 1), never a
    # pinned text digest; a pipeline-test report has no freeze and says so.
    methodology_binding = next(
        (
            str(slot.get("binding"))
            for slot in report_finality.get("authority_slots") or []
            if isinstance(slot, dict)
            and slot.get("slot_id") == "FINAL_METHODOLOGY_AUTHORITY"
            and slot.get("state") == "FROZEN"
            and slot.get("binding")
        ),
        "document digest recorded at the preregistration freeze (none in a pipeline test)",
    )
    reproducibility_rows = [
        ["Dataset ID", dataset.get("dataset_id")],
        ["Analysis ID", manifest.get("analysis_id")],
        ["Report ID", report_id],
        ["Methodology", f"v{METHODOLOGY_VERSION}; {methodology_binding}"],
        ["Source Git commit", manifest.get("git_commit", "Not available")],
        # (Dry Run 3 gap) the
        # Arm-bound eeg.study_config.fingerprint value -- captured
        # correctly at Arm time (SessionManifest.config_fingerprint) but
        # previously dropped before it ever reached a report artifact.
        # Threaded here from the dataset manifest
        # (eeg.extraction.dataset.create_pipeline_test_experiment_dataset),
        # which itself reads it from each accepted Run's own
        # run_manifest.json (eeg.research_provenance.ResearchProvenanceStore.
        # record_config_fingerprint).
        ["Config fingerprint", dataset.get("config_fingerprint") or "Not available"],
        ["Analysis policy ID", (manifest.get("processing") or {}).get("statistical_policy", "Not available")],
        ["Report policy ID", ORDINARY_REPORT_POLICY_ID],
        ["Renderer ID", ORDINARY_REPORT_RENDERER_ID],
        ["Python version", dependencies.get("python", "Not available")],
        ["Package versions", package_text],
    ]
    authority_rows = [
        [row["slot_id"], row["state"], row["binding"]]
        for row in report_finality["authority_slots"]
    ]

    # decisions are counted straight from the saved six-family result.
    # stats-review F2: a descriptive-only cell (below the decision floor) is its own bucket,
    # never counted as "Not evaluable".
    decision_counts = {"Supported": 0, "Not supported": 0, "Not evaluable": 0, "Descriptive only": 0}
    family_rows = []
    confirm_raw = d78_view.raw_form(d78_saved)
    # D-178: only the confirmatory families are counted (the exploratory ones decide nothing).
    for family_id in d78_view.confirmatory_family_order(d78_saved):
        family = (confirm_raw.get("families") or {}).get(family_id) or {}
        counts = {"Supported": 0, "Not supported": 0, "Not evaluable": 0, "Descriptive only": 0}
        for component_id in (confirm_raw.get("tests") or {}).get(family_id) or {}:
            decision = (family.get("decisions") or {}).get(component_id)
            label = (
                "Descriptive only" if decision == DESCRIPTIVE_ONLY_DECISION
                else d78_view.verdict_label(decision)
            )
            label = label if label in counts else "Not evaluable"
            counts[label] += 1
            decision_counts[label] += 1
        family_rows.append(
            [
                family_id,
                d78_view.RECORDING_LABEL[d78_view.FAMILY_PLAIN[family_id]["recording"]],
                counts["Supported"],
                counts["Not supported"],
                counts["Not evaluable"],
                sum(counts.values()),
            ]
        )

    _raw_failed_attempt_count = dataset.get("failed_attempt_count")
    _raw_repeated_attempt_count = dataset.get("repeated_attempt_count")
    _raw_attempted_count = dataset.get("attempted_count")
    _raw_excluded_count = dataset.get("excluded_count")
    _expected_run_count = states.get("run_count", wording.runs)
    data_accounting_counts = {
        "expected_count": _expected_run_count if isinstance(_expected_run_count, int) else None,
        # attempted_count/excluded_count are now sourced from the dataset
        # manifest's own fields, written once at dataset-creation time from
        # the attempt registry (eeg.extraction.dataset.
        # _main_experiment_attempt_counts / _pipeline_test_attempt_counts) --
        # never re-derived here at report time. A dataset built before this
        # change (no such field saved) leaves the count "not evaluated"
        # rather than fabricating a number; classify_data_accounting_case
        # already reports that honestly. repeated_count remains sourced
        # from repeated_attempt_count, now also written by the same
        # producers (DA-1: re-attempts beyond the first, per slot).
        "attempted_count": (
            _raw_attempted_count if isinstance(_raw_attempted_count, int) else None
        ),
        "accepted_count": len(accepted),
        "repeated_count": (
            _raw_repeated_attempt_count
            if isinstance(_raw_repeated_attempt_count, int)
            else None
        ),
        "excluded_count": (
            _raw_excluded_count if isinstance(_raw_excluded_count, int) else None
        ),
    }
    data_accounting_case = classify_data_accounting_case(data_accounting_counts)
    data_accounting_paragraph = data_accounting_sentence(
        data_accounting_counts, data_accounting_case, dataset.get("repeat_reasons"),
        d84_counts=d84_outcome_counts(dataset), run_count=wording.runs,
    )

    # (a) a real, per-count evaluated/not-evaluated
    # breakdown table for Section 5, printed before Section 6's
    # calculations (Section 5 already precedes Section 6 in
    # report_structure.REPORT_STRUCTURE's fixed order). This is additional
    # to, not a replacement of, the aggregate data_accounting_paragraph
    # above: the table names *which* of the five counts is or is not
    # evaluated, rather than only stating one aggregate case.
    data_accounting_table_rows = [
        [row["check"], "not available" if row["status"] != "evaluated" else row["value"]]
        for row in data_accounting_evaluation_rows(data_accounting_counts)
    ]
    if d84_outcome_counts(dataset) is not None:
        data_accounting_table_rows = [
            [str(label).replace("Accepted Runs", "Counted Runs (accepted or failed QC)"), value]
            for label, value in data_accounting_table_rows
        ]
    # "Both SD and wireless paths assessed separately": the accepted-Run
    # count above is dataset-wide (a Run is accepted or not as a whole, not
    # per path); this second table states plainly, per path, whether the
    # saved QC evidence that would let a reviewer assess that path
    # separately is itself evaluated in this dataset -- see
    # primary_results_text.path_accepted_evaluation_rows's own docstring
    # for why this is not the same claim as a separate per-path count.
    path_evaluation_table_rows = [
        [row["path"], row["status"].replace("_", " "), row["note"]]
        for row in path_accepted_evaluation_rows(list(acquisition_qc_support.get("runs") or []))
    ]

    # Reader-facing tables built from the saved artifacts (eeg.reports.d78_view).
    def _view_table(view: dict | None, sources_used: list[dict | None]) -> list[dict]:
        if not view:
            return []
        return [
            _table(
                view["table_id"], view["title"], view["columns"], view["rows"],
                sources_used, notes=view.get("notes"),
            )
        ]

    family_view_tables = [
        table
        for family_id in d78_view.confirmatory_family_order(d78_saved)
        for table in _view_table(d78_view.family_table(d78_saved, family_id, wording.runs), [sources.reference(d78_key)])
    ]
    # D-179: both forms of every confirmatory test and its equivalence tests, one table per family.
    equivalence_view_tables = [
        table
        for family_id in d78_view.confirmatory_family_order(d78_saved)
        for table in _view_table(d78_view.equivalence_table(d78_saved, family_id, wording.runs, first_family_id=next(iter(d78_view.confirmatory_family_order(d78_saved)), None)), [sources.reference(d78_key)])
    ]
    # D-178: the two exploratory third-harmonic families, after the confirmatory ones.
    exploratory_view_tables = [
        table
        for family_id in d78_view.exploratory_family_order(d78_saved)
        for table in _view_table(d78_view.family_table(d78_saved, family_id, wording.runs), [sources.reference(d78_key)])
    ]
    run_order_view_tables = _view_table(d78_view.run_order_table(d78_saved, wording.runs), [sources.reference(d78_key)])
    # pm574 C1: Table 24 is two tables, the dB upper ends and the µV/mV detectable amplitudes.
    d82c_view_tables = [
        table
        for view in d78_view.d82c_tables(
            d82c_saved, registry,
            d78_view.chain_gains_db(sources.load("reporting_support/d44_noise_floor_sensitivity.v1.json")),
        )
        for table in _view_table(view, [sources.reference(d82c_key)])
    ]
    _dod_view, dod_skipped_notes = d78_view.difference_of_differences_table(dod_saved, wording.runs)
    dod_view_tables = _view_table(_dod_view, [sources.reference(dod_key)])
    # pm575 item 3: each component's saved target frequency per recording (the analysis's registry).
    _slice_targets = {
        (str(item.get("component_id")), recording): hz
        for item in registry.get("components") or []
        for recording, hz in (item.get("aliases_hz") or {}).items()
        if isinstance(hz, (int, float))
    }
    slice_view_tables = _view_table(
        d78_view.slice_dependence_table(slice_saved, wording.runs, _slice_targets), [sources.reference(slice_key)]
    )
    # pm575 item 3: the insensitivity figures as one table (the recorded calibration, as quoted before).
    insensitivity_view_tables = _view_table(calibration_figures.insensitivity_table(), [])
    not_supported_paragraphs = d78_view.not_supported_sentences(d78_saved, wording.runs)
    forms_view_tables = _view_table(d78_view.forms_table(d78_saved), [sources.reference(d78_key)])

    tbl_sample_counts = _table(
        "sample-counts",
        "How many samples were recorded",
        ["Recording", "One sample", "One 10-s epoch", "One Run (96 epochs)", f"Whole campaign ({wording.runs} Runs)"],
        [
            [
                label,
                f"{per_sample:,}",
                f"{per_sample * rate * 10:,}",
                f"{per_sample * rate * 10 * 96:,}",
                f"{per_sample * rate * 10 * 96 * wording.runs:,}",
            ]
            for label, per_sample, rate in (
                ("SD card, per channel", 1, 250),
                ("SD card, all 16 channels", 16, 250),
                ("Live stream, per channel", 1, 125),
                ("Live stream, all 16 channels", 16, 125),
            )
        ],
        [analysis_ref],
        notes=[
            "Counts are exact for a complete campaign: 250 or 125 samples per second times 10 seconds "
            f"times 96 epochs per Run times {wording.runs} Runs. A live-stream sample is one 16-channel record."
        ],
    )
    # A6: which refresh rates serve as controls for each target, per recording.
    control_list_rows = []
    for component in sorted(
        path_registry_components,
        key=lambda c: (int(c.get("harmonic") or 0), int(c.get("active_condition_hz") or 0)),
    ):
        by_recording = component.get("by_recording") or {}
        control_list_rows.append(
            [
                f"{_harmonic_reader(component.get('harmonic'))} of {component.get('active_condition_hz')} Hz",
                f"{_hz(component.get('physical_frequency_hz'))}",
                f"{_hz((by_recording.get('sd') or {}).get('target_hz'))}",
                ", ".join(str(v) for v in (by_recording.get("sd") or {}).get("control_conditions_hz") or []) or "none",
                f"{_hz((by_recording.get('wireless') or {}).get('target_hz'))}",
                ", ".join(str(v) for v in (by_recording.get("wireless") or {}).get("control_conditions_hz") or []) or "none",
            ]
        )
    _guard = registry.get("control_exclusion_distance_hz")
    _leak = registry.get("leakage_exclusion_distance_hz")
    _margin = registry.get("control_margin_hz")
    _is_num = lambda v: isinstance(v, (int, float)) and not isinstance(v, bool)  # noqa: E731
    # stats-review S1: every number here is the saved registry's own.
    _guard_words = (
        f"lands within {float(_guard):g} Hz of that target in the same recording"
        + (
            f" (the {float(_leak):g} Hz leakage distance plus a {float(_margin):g} Hz margin, because the "
            "targets are built at the declared display rates). "
            if _is_num(_leak) and _is_num(_margin) else ". "
        )
        if _is_num(_guard)
        else "lands within the leakage exclusion distance of that target in the same recording. "
    )
    _declared_rows, _declared_status = declared_display_rate_rows(manifest, registry)
    tbl_declared_display_rates = _table(
        "declared-display-rates",
        "Declared display rates (board clock)",
        ["Refresh setting", "Declared rate (board clock)", "Status"],
        _declared_rows,
        [registry_ref],
        notes=[
            "Every component, target window and control is built at the declared rate of its refresh "
            "setting, measured on the EEG board's own sample clock; the setting (72, 80, 90 or 120 Hz) "
            "stays the name of the condition.",
            judged_display_rate_limit_note(list(acquisition_qc_support.get("runs") or [])),
            *declared_record_comparison_notes(
                manifest, registry, list(acquisition_qc_support.get("runs") or [])
            ),
            *(
                ["THE DECLARED RATES ARE PLACEHOLDERS (technical-validation estimates); they are "
                 "replaced from a board-only card recording before the freeze."]
                if _declared_status == "placeholder" else []
            ),
        ],
    )
    tbl_control_lists = _table(
        "control-lists",
        "Which refresh rates are safe controls, recording by recording",
        [
            "Component", "Physical frequency (Hz)", "SD-card position (Hz)", "SD-card controls (Hz)",
            "Live-stream position (Hz)", "Live-stream controls (Hz)",
        ],
        control_list_rows,
        [registry_ref],
        notes=[
            "A refresh rate is a safe control for a target only if none of its own harmonics (1st to 4th) "
            + _guard_words
            + "Each recording has its own list; a component with no safe control is reported as not evaluable.",
        ],
    )

    tbl_equipment_setup = _table(
                "equipment-setup",
                "Equipment and role in the experiment",
                ["Equipment / component", "Model / identity", "Role in experiment"],
                equipment_rows,
                [analysis_ref],
            )

    tbl_channel_montage = _table(
                "channel-montage",
                "Sixteen-channel electrode and lead mapping",
                ["Board pin / input ID", "OpenBCI channel number", "Topological / electrode location", "Cable colour"],
                montage_rows,
                [analysis_ref],
                notes=[
                    "The channel locations and the repeating Gray, Purple, Blue, Green, Yellow, Orange, Red, and Brown lead sequence come from the bench wiring record. Board pins follow the OpenBCI cap guide: Cyton bottom N1P to N8P are channels 1 to 8 and Daisy bottom N1P to N8P are channels 9 to 16. Both boards' bottom SRB pins are joined with a Y-splitter to the reference electrode REF (CPz); the Cyton bottom BIAS pin goes to ground GND (AFz)."
                ],
            )

    tbl_coordinate_registry = _table(
                "coordinate-registry",
                "Predefined components and recorded coordinates",
                ["Refresh condition", "Harmonic order", "Physical component", "Live-stream recorded coordinate", "SD-card recorded coordinate"],
                coordinate_rows,
                [registry_ref],
            )

    tbl_processing_effect_comparison = _table(
                "processing-effect-comparison",
                "Saved comparison of signal-processing outputs",
                ["Harmonic order", "Refresh setting (Hz)", "Recording path", "Raw (deciding) difference (dB)", "High-pass + notch difference (dB)", "High-pass + notch + 40 Hz low-pass difference (dB)"],
                processing_rows,
                [sources.reference(processing_sensitivity_key)],
                notes=[
                    "These are saved active-minus-control component summaries, not newly calculated spectra. Raw decides (D-79); the two filtered forms are supporting; for the 40 Hz low-pass form a target above 40 Hz is not applicable and its cell is empty."
                ],
            )

    # D-149: with the Fp1/Fp2 noise floor saved, the table holds both regions (whole head first),
    # each from its own aggregate; an output saved before D-149 renders as before.
    _d44_regions = [("whole head", d44_report["rows"])] + [
        ("Fp1 and Fp2", rows) for region_id, rows in (d44_report.get("region_rows") or {}).items()
        if region_id == "fp1_fp2"
    ]
    _d44_regional = len(_d44_regions) > 1
    tbl_d44_sensitivity = _table(
                "d44-sensitivity",
                "Sensitivity: modelled minimum detectable amplitude (D-44/D-54)",
                [
                    "Component",
                    *(["Region"] if _d44_regional else []),
                    "Physical frequency (Hz)",
                    "SD-card gain",
                    "Wireless gain",
                    "SD-card noise floor",
                    "Wireless noise floor",
                    "SD-card A_min",
                    "Wireless A_min",
                    "Status",
                ],
                [
                    [
                        row["component_label"],
                        *([_region_words] if _d44_regional else []),
                        (
                            f"{row['physical_frequency_hz']:g}"
                            if isinstance(row["physical_frequency_hz"], (int, float))
                            else row["physical_frequency_hz"]
                        ),
                        row["sd_gain_db_display"],
                        row["wireless_gain_db_display"],
                        row["sd_noise_floor_display"],
                        row["wireless_noise_floor_display"],
                        row["sd_minimum_detectable_amplitude_display"],
                        row["wireless_minimum_detectable_amplitude_display"],
                        row["status"].replace("_", " "),
                    ]
                    for _region_words, _region_rows in _d44_regions
                    for row in _region_rows
                ],
                [registry_ref, sources.reference(d44_noise_floor_key)],
                notes=_d44_table_notes(d44_report),
            )

    tbl_data_accounting = _table(
                "data-accounting",
                (
                    "Data accounting: expected, attempted, counted, repeated, excluded"
                    if d84_outcome_counts(dataset) is not None
                    else "Data accounting: expected, attempted, accepted, repeated, excluded"
                ),
                ["Check", "Value"],
                data_accounting_table_rows,
                [analysis_ref, dataset_ref],
            )

    tbl_dataset_summary = _table(
                "dataset-summary",
                "Dataset completeness and QC summary",
                ["Item", "Status/value"],
                dataset_rows,
                [analysis_ref, dataset_ref],
            )

    tbl_cluster_map_summary = _table(
                "cluster-map-summary",
                "Cluster-permutation summary",
                ["Scan of", "Clusters", "Significant clusters", "Min–max frequency across significant clusters", "Minimum cluster FWE p"],
                cluster_rows,
                map_sources,
                notes=["Each scan covers every channel and every frequency, beyond the predicted targets. 'SD card' and 'Live stream' scan each recording for a difference between refresh rates; 'Difference between the two' scans for a difference between the recordings in that comparison."],
            )

    tbl_significant_cluster_detail = _table(
                "significant-cluster-detail",
                "Significant-cluster details",
                ["Scan of", "Cluster index", "Frequency span", "Spatial extent", "Cluster mass", "Cluster-FWE p"],
                cluster_detail_rows,
                map_sources,
                notes=[
                    "Rows report the analysis cluster results directly; report generation does not recompute a cluster statistic or p-value. Cluster mass is the aggregate cluster test statistic, not an effect size."
                ],
            )

    tbl_fdr_map_summary = _table(
                "fdr-map-summary",
                "Pointwise false-discovery-rate summary",
                ["Scan of", "Tested point count", "FDR discoveries", "q", "BH critical p", "Frequency scope", "Status"],
                fdr_rows,
                map_sources,
                notes=["Every channel-by-frequency point is tested; the false-discovery-rate control limits the expected share of false discoveries among those flagged."],
            )

    tbl_mains_summary = _table(
                "mains-summary",
                "Mains-frequency context",
                ["Measure", "Value"],
                mains_rows,
                [sources.reference(mains_key)],
            )

    tbl_reproducibility_summary = _table(
                "reproducibility-summary",
                "Reproducibility references",
                ["Item", "Identity/value"],
                reproducibility_rows,
                [analysis_ref, dataset_ref],
            )

    tbl_report_authority_state = _table(
                "report-authority-state",
                "Report-purpose authority state",
                ["Authority slot", "State", "Current binding"],
                authority_rows,
                [analysis_ref],
                notes=[EVIDENCE_LABEL_SENTENCE, authority_state_note(report_finality.get("mode"))],
            )

    # only: one row per slot saying whether the counted attempt was accepted or failed
    # QC (never-cited pipeline-test inclusion rule). Absent for every other report.
    _d84_mode = (authority["dataset"]["manifest"]).get("pipeline_test_mode")
    _d84_rows = (
        [
            [row.get("slot"), row.get("attempt_id"), row.get("qc_outcome")]
            for row in _d84_mode.get("slot_attempts") or []
            if isinstance(row, dict)
        ]
        if isinstance(_d84_mode, dict)
        and authority["dataset"]["manifest"].get("purpose") == "PIPELINE_TEST"
        and authority["dataset"]["manifest"].get("source_type") == "technical_validation_campaign"
        else []
    )
    tbl_d84_slot_attempts = (
        _table(
            "d84-slot-attempts",
            "Counted attempt per slot (D-84)",
            ["Slot", "Attempt", "QC outcome of counted attempt"],
            _d84_rows,
            [analysis_ref, dataset_ref],
            notes=[
                "The newest completed attempt of each slot is used, including one that failed QC. "
                "This is the inclusion rule for this never-cited pipeline test, not a QC rule."
            ],
        )
        if _d84_rows
        else None
    )
    tables = {
        "experimental-design-acquisition": [
            tbl_equipment_setup, tbl_channel_montage, tbl_sample_counts,
            *([tbl_d84_slot_attempts] if tbl_d84_slot_attempts else []),
        ],
        "sampling-path-folding-coordinates": [
            tbl_declared_display_rates, tbl_coordinate_registry, tbl_control_lists,
        ],
        "signal-processing-statistical-methods": [],
        "primary-h1-h3-results": [
            *family_view_tables,
            *equivalence_view_tables,
            *exploratory_view_tables,
            *insensitivity_view_tables,
            *run_order_view_tables,
            *d82c_view_tables,
            *dod_view_tables,
            *slice_view_tables,
        ],
        # Items 7 and 10 the three-forms table and the mixed-model
        # table live in Appendix A only; every other robustness table keeps its single
        # main-text copy.
        "supporting-robustness-analyses": [
            table for table in supporting_tables if table["table_id"] != "diagnostic-summary"
        ],
        "spectral-spatial-time-frequency-evidence": [tbl_cluster_map_summary, tbl_fdr_map_summary],
    }
    # Appendix tables (the main text keeps a plain sentence for each): R15 sensitivity
    # table, R16 processing comparison, R19 mains tracking, cluster detail, and Appendix D
    # (data accounting and provenance).
    appendix_only_tables = [
        *forms_view_tables,
        *[table for table in supporting_tables if table["table_id"] == "diagnostic-summary"],
        tbl_d44_sensitivity,
        tbl_processing_effect_comparison,
        *([tbl_mains_summary] if mains else []),
        tbl_significant_cluster_detail,
        tbl_data_accounting,
        tbl_dataset_summary,
        tbl_reproducibility_summary,
        tbl_report_authority_state,
    ]
    # D-149: the Fp1/Fp2 effect of every test, read from the saved six-family output (raw form
    # decides), so the primary-effects figures can draw both regions. The whole-head points stay
    # the saved per-component primary fields above; nothing is recomputed.
    # The key results and the figure fields are read from that file, so it is named among their sources.
    if d78_saved:
        primary_sources.append(sources.reference(d78_key))
    for _family_id in d78_view.FAMILY_ORDER:
        for _test_id, _test in d78_view.ordered_tests((d78_view.raw_form(d78_saved).get("tests") or {}).get(_family_id)):
            if _test.get("region_id") != "fp1_fp2":
                continue
            _component = str(_test.get("component_id") or _test_id.split("@")[0])
            _stream = str(_test.get("recording"))
            _pointer = f"/by_form/{d78_view.DECIDING_FORM}/tests/{_family_id}/{_test_id}"
            _estimate = _test.get("mean_difference_db")
            _field = sources.field(
                d78_key,
                field_id=f"region.fp1_fp2.{_component}.{_stream}.estimate_db",
                pointer=f"{_pointer}/mean_difference_db",
                value=_estimate,
            )
            if _field and isinstance(_estimate, (int, float)):
                primary_fields.append(_field)
            _ci = _test.get("confidence_interval_95_db")
            _ci_field = sources.field(
                d78_key,
                field_id=f"region.fp1_fp2.{_component}.{_stream}.confidence_interval_95_db",
                pointer=f"{_pointer}/confidence_interval_95_db",
                value=_ci,
            )
            if _ci_field and isinstance(_ci, list) and len(_ci) == 2:
                _basis_text = d78_view.interval_basis_text(
                    _test.get("analysis_basis"), _test.get("degrees_of_freedom"), run_count_of(states)
                )
                if _basis_text:
                    _ci_field["interval_basis"] = _basis_text
                primary_fields.append(_ci_field)
    trace_fields = {
        "primary-h1-h3-results": primary_fields,
        "sampling-path-folding-coordinates": primary_fields,
    }
    # (d) the Summary-section rehearsal-status block, present
    # only when this report is built from synthetic/rehearsal data.
    # `recovered_from_prior_run` is `None` (not `False`) as of
    # nothing in this pipeline tracks whether a rendering session's dataset
    # was recovered from an earlier saved run, so this reports "not
    # evaluated" for that item honestly rather than asserting "no".
    _rehearsal_status = rehearsal_status_block(
        is_synthetic=is_synthetic_source,
        fixture_profile=fixture_profile,
        recovered_from_prior_run=None,
        unverified_items=[
            "the analysis numbers themselves (statistical significance, effect "
            "direction) are not independently re-verified by this status block -- "
            "they are read from the saved analysis artifacts as-is",
            "hardware-adjacent QC fields (packet/row integrity, refresh adherence, "
            "synchronization) are unavailable at this synthetic fixture's analysis-"
            "preparation boundary, per the data-accounting table above",
        ],
    )
    study_overview_subsections = [_rehearsal_status] if _rehearsal_status else []

    # A5/A3: the plain multiplicity statement and the insensitivity statement. The
    # simulated across-family figure and the modelled powers are quoted from the recorded
    # method validation (docs/STATISTICAL_METHOD_VALIDATION.md), not recomputed here.
    results_not_supported = list(not_supported_paragraphs)
    raw_form_has_tests = bool(d78_view.raw_form(d78_saved).get("tests"))
    _below_floor = d78_view.decision_floor(d78_saved, wording.runs)
    summary_answer = [
        f"No hypothesis decision is issued: {_below_floor} Runs were analysed and decisions need at "
        f"least {MAIN_DECISION_MINIMUM_RUNS}. The "
        "tables report every effect, interval and Holm-adjusted p descriptively."
    ] if _below_floor is not None else [
        "The answer, family by family: "
        + "; ".join(
            f"{row[0]} ({'SD card' if row[1] == 'SD card' else 'live stream'}): {row[2]} of {row[5]} supported"
            + (f", {row[4]} not evaluable" if row[4] else "")
            for row in family_rows
        )
        + ". 'Supported' means the test found more power at the predicted position with the "
        "headset at that rate than at the safe rates, after correction inside the family"
        + (
            " (eight tests: the four refresh rates on the whole head and on Fp1 and Fp2)."
            if d78_regional else "."
        ),
    ]
    _scope_sentence = d78_view.region_scope_sentence(d78_saved)
    if _scope_sentence:
        summary_answer.append(_scope_sentence)
    # D-178/D-179: an output saved before the split says so; a current one counts its labels.
    _third_harmonic_sentence = d78_view.third_harmonic_scope_sentence(d78_saved)
    if _third_harmonic_sentence:
        summary_answer.append(_third_harmonic_sentence)
    _equivalence_sentence = d78_view.equivalence_summary_sentence(d78_saved, wording.runs)
    if _equivalence_sentence:
        summary_answer.append(_equivalence_sentence)
    summary_answer.append(
        "Each confirmatory family keeps its own 5% false-positive rate. Across the four confirmatory families together the chance of "
        f"at least one false positive is higher ({wording.familywise}; "
        f"D-81 calibration; the simulation is described in {SIMULATION_APPENDIX})."
        if wording.runs == SIMULATED_RUN_COUNT else
        "Each confirmatory family is corrected on its own (Holm) at a nominal 5% level; "
        f"{calibration_pointer(wording.runs)} (D-81 calibration)."
    )
    # D-149: the power figures come from eeg.reports.calibration_figures (pending until the
    # eight-test calibration is recorded); stats-review F3 wording below the decision floor kept.
    insensitivity_paragraphs = calibration_figures.insensitivity_sentences(below_floor=_below_floor is not None)
    low_pass_sentence = d78_view.low_pass_survival_sentence(d78_saved, wording.runs)
    d82c_rows_saved = list((d82c_saved or {}).get("rows") or [])
    safe_candidates = sorted(
        (
            row for row in d82c_rows_saved
            if row.get("status") == "evaluable"
            and isinstance(row.get("upper_confidence_bound_db"), (int, float))
        ),
        key=lambda row: row["upper_confidence_bound_db"],
    )
    guidance_paragraphs = [
        "Which refresh rates showed the smallest compatible interference. "
        + (
            "The lowest upper ends of the two-sided 95% interval were: "
            + "; ".join(
                f"{row.get('family_id')} at {row.get('active_condition_hz')} Hz"
                + (f", {d78_view.REGION_PLAIN.get(str(row.get('region_id')), '—')}" if "region_id" in row else "")
                + f" ({format_fixed(row['upper_confidence_bound_db'], 2)} dB)"
                for row in safe_candidates[:3]
            )
            + ". "
            if safe_candidates
            else ""
        )
        + "A non-significant test does not prove that a refresh rate is safe: a low upper bound only "
        "says that the data did not rule out interference larger than that value. Read the bounds "
        "beside the minimum detectable amplitude in the results table.",
        "For an EEG + VR experiment this suggests: check the position where each refresh rate lands on "
        "your own recording (the control-list table shows where), choose the refresh rate whose "
        "predicted positions fall outside your band of interest, and prefer the SD-card-rate "
        "recording when aliasing could land inside that band.",
    ]
    # R19: plain sentence about mains tracking (criteria are in Appendix A).
    mains_sentence = (
        "Mains electricity drifts slightly around 50 Hz; the analysis tracks it and reports the "
        "tracked value as context. The tracking criteria are in Appendix A."
    )
    if mains:
        results_context_paragraph = mains_sentence
    else:
        results_context_paragraph = (
            "Saved mains-frequency context is not available in this pipeline-test analysis. "
            + mains_sentence
        )
    dod_explanation = box(
        "Reading the difference of differences",
        "At each live fold position, take the live rise (power with the headset at that rate minus "
        "power at the safe rates, in the live stream) minus the SD-card rise (the same, in the SD-card "
        "recording at the same frequency). It is used only where the SD card is screened clean at that "
        "position. Three outcomes are possible. Pure folding: the live rise is above zero and the card "
        "rise is about zero, so the difference is above zero. Genuine signal at the fold frequency: both "
        "rise equally and the difference is about zero. Both: the difference is above zero but smaller "
        "than the live rise.",
    )
    if dod_skipped_notes:
        dod_explanation["paragraphs"].append(
            "Not shown: "
            + " ".join(note.replace(": not shown, because", ": because") for note in dod_skipped_notes)
        )

    lmm_status_paragraph = _lmm_status_paragraph(diagnostics, decision_counts, below_floor=_below_floor)
    # stats-review F3: below the decision floor the subsection lists no "not supported" verdicts.
    not_supported_title = (
        "Components not supported" if _below_floor is None else "Descriptive results (no decision issued)"
    )
    section_subsections = {
        "study-overview": study_overview_subsections,
        "supporting-robustness-analyses": [
            {
                "title": mixed_model_exploratory_subsection()["title"],
                "paragraphs": mixed_model_exploratory_subsection(lmm_status_paragraph, wording.runs)["paragraphs"],
                "role": "exploratory_fenced",
            }
        ],
        "primary-h1-h3-results": [
            {
                "title": not_supported_title,
                "paragraphs": results_not_supported
                or (
                    ["Every component was supported."]
                    if raw_form_has_tests
                    else ["The six-family confirmatory results are not available in this saved analysis."]
                ),
            },
            {
                "title": "Where the tests were insensitive",
                "paragraphs": insensitivity_paragraphs,
            },
            *([dod_explanation] if dod_view_tables else []),
            {
                "title": "Mains-frequency context",
                "paragraphs": [results_context_paragraph],
            },
        ],
    }
    mixed_fixture_note = (
        [
            "Pipeline-test context: this synthetic mixed-result profile is deliberately constructed to "
            "exercise both rejecting and non-rejecting branches of the predefined analysis."
        ]
        if fixture_profile == "mixed"
        else []
    )
    section_paragraphs = {
        "study-overview": summary_answer,
        "primary-h1-h3-results": [
            *mixed_fixture_note,
            (
                f"The {_confirmatory_table_words} tables below are the confirmatory results. Each has "
                + ("eight rows, one per refresh rate on each region (whole head; Fp1 and Fp2); the "
                   if d78_regional else "one row per refresh rate; the ")
                + f"verdict is read from the Holm-adjusted p-value inside the family of {d78_family_words}. H2 is tested "
                "whatever the result for H1."
                + (" Neither region gates the other." if d78_regional else "")
            ) if _below_floor is None else (
                # stats-review F3
                f"The {_confirmatory_table_words} tables below are the confirmatory results. Each has "
                + ("eight rows, one per refresh rate on each region (whole head; Fp1 and Fp2); no "
                   if d78_regional else "one row per refresh rate; no ")
                + f"decision is issued at {_below_floor} Runs (decisions need at least {MAIN_DECISION_MINIMUM_RUNS}), "
                f"so the Holm-adjusted p-value inside the family of {d78_family_words} is reported descriptively. H2 is "
                "tested whatever the result for H1."
            ),
            *([_scope_sentence] if _scope_sentence else []),
            *([_third_harmonic_sentence] if _third_harmonic_sentence else []),
            *([
                "After the confirmatory tables, one table per confirmatory family shows every test in both "
                f"forms ({wording.runs} Runs and {wording.pairs} pair means) with the run-order check and the two "
                "one-sided equivalence tests (within 3 dB); then the two exploratory third-harmonic families "
                "(H2a.3, H2b.3), which decide nothing (D-178, D-179)."
            ] if equivalence_view_tables or exploratory_view_tables else []),
            "Run-level independence check: each test makes its own check of whether neighbouring Runs "
            f"resemble each other, and uses the {wording.pairs} reversal-pair means when that recording shows a positive "
            "relationship or a trend (D-81). A table further down this section lists the outcome for "
            "every test.",
        ],
        "supporting-robustness-analyses": [
            _robustness_sample_sentence(wilcoxon_bases, wording.runs, not_evaluated=wilcoxon_not_evaluated)
            + " "
            + (
                "No exact zero Run-level differences occurred in these contrasts."
                if wilcoxon_rows and all(row[8] == 0 for row in wilcoxon_rows)
                else "Exact zero-difference counts remain available in the machine summary."
            ),
            leave_one_out_sentence(influence_rows, influence_older_schema, wording.runs),
            d78_view.rank_check_disagreement_paragraph(
                multiplicity.get("rank_check_disagreement_with_primary"), below_floor=_below_floor
            ),
            "Filtered data forms. The filters barely touch the target frequencies, so the raw, "
            "high-pass + notch and low-pass results are expected to agree closely (D-79). "
            + low_pass_sentence,
            "Smallest interference this setup could have seen. The table of the largest compatible "
            "interference in the Results gives, beside each bound, the minimum detectable amplitude: the "
            "smallest electrode-referred interference that would have stood out above the measured noise "
            "by 3 dB. The same quantity for every component, and its equation, are in Appendix A.",
        ],
        "spectral-spatial-time-frequency-evidence": [
            "The tables below scan every channel and frequency, beyond the predicted targets, for any "
            "difference between refresh rates: for the SD card, for the live stream, and for the "
            "difference between the two. Cluster inference asks whether a connected region of channels "
            "and frequencies survives correction; the false-discovery-rate scan asks the same point by "
            "point. Both are exploratory.",
        ],
        "dataset-qc-summary": [data_accounting_paragraph],
        "interpretation-limitations": [
            *guidance_paragraphs,
            "Robustness, supporting, sensitivity and exploratory results are interpreted only for "
            "consistency and model context. Results are described as associated with, and consistent "
            "with, the controlled manipulation and the acquisition model, not as proof of causation.",
            "Several tests were insensitive (practically unable to see the modelled interference); for "
            + (
                "them 'not supported' does not mean the interference is absent. "
                if _below_floor is None
                # stats-review F3
                else "them a small or uncertain effect does not mean the interference is absent. "
            )
            + "The figures are given once, "
            "under 'Where the tests were insensitive' in the Results.",
            SENSITIVITY_TABLE_LIMITATIONS_CITATION,
        ],
    }
    # Reading order of the Results section (.8, first review) the six family tables
    # straight after the intro; then "not supported", "insensitive", the independence check,
    # the compatible-interference table, the difference of differences, the slice table; then
    # the figures; the whole-spectrum scan paragraph and its tables last. Presentation only:
    # the tables themselves and their numbers are unchanged. Indices refer to this section's
    # own lists (the Results section has no fixed subsections or paragraphs).
    # stats-review S-F6: an output saved before D-178/D-179 (six confirmatory families, no split
    # recorded) is worded as one, as the report policy is (report_text.six_family_wording).
    d78_six_family = d78_view.third_harmonic_scope_sentence(d78_saved) is not None
    if d78_six_family:
        section_paragraphs = six_family_wording(section_paragraphs)
        section_subsections = six_family_wording(section_subsections)
        # pm575 item 3: in that scope no family is exploratory, in the insensitivity table too.
        for table in insensitivity_view_tables:
            table["rows"] = [[str(row[0]).removesuffix(" (exploratory)"), *row[1:]] for row in table["rows"]]
    _res_subs = list(section_subsections["primary-h1-h3-results"])
    _res_pars = list(section_paragraphs["primary-h1-h3-results"])
    _scan_pars = list(section_paragraphs["spectral-spatial-time-frequency-evidence"])
    section_paragraphs["spectral-spatial-time-frequency-evidence"] = []
    _by_title = {item["title"]: index for index, item in enumerate(_res_subs)}
    _res_pars.extend(_scan_pars)
    _n_intro = len(_res_pars) - len(_scan_pars)
    results_layout: list[dict] = [{"paragraph": index} for index in range(_n_intro)]
    results_layout += [{"table": table["table_id"]} for table in family_view_tables]
    results_layout += [{"table": table["table_id"]} for table in equivalence_view_tables]
    results_layout += [{"table": table["table_id"]} for table in exploratory_view_tables]
    results_layout += [
        {"subsection": _by_title[not_supported_title]},
        {"subsection": _by_title["Where the tests were insensitive"]},
        *[{"table": table["table_id"]} for table in insensitivity_view_tables],
        *[{"table": table["table_id"]} for table in run_order_view_tables],
        *[{"table": table["table_id"]} for table in d82c_view_tables],
    ]
    if dod_view_tables:
        results_layout.append({"subsection": _by_title["Reading the difference of differences"]})
    results_layout += [{"table": table["table_id"]} for table in dod_view_tables]
    results_layout += [{"table": table["table_id"]} for table in slice_view_tables]
    results_layout += [
        {"subsection": _by_title["Mains-frequency context"]},
        {"figures": "rest"},
        *[{"paragraph": index} for index in range(_n_intro, len(_res_pars))],
        {"table": tbl_cluster_map_summary["table_id"]},
        {"table": tbl_fdr_map_summary["table_id"]},
    ]
    section_subsections["primary-h1-h3-results"] = _res_subs
    section_paragraphs["primary-h1-h3-results"] = _res_pars
    section_layout = {"primary-h1-h3-results": results_layout}

    missing_notes = []
    if not authority.get("publication_visualizations_available"):
        missing_notes.append(
            "Raw-only Welch/topography/distribution/phase/Morlet figures are unavailable in this saved analysis."
        )
    if not mains:
        missing_notes.append("Saved mains-frequency context is unavailable.")
    if diagnostics["model_count"] == 0:
        missing_notes.append("Saved MixedLM diagnostic artifacts are unavailable.")

    source_sets = {
        "dataset": _source_set(
            "Dataset design, completeness, and analysis identity.",
            [analysis_ref, dataset_ref],
        ),
        "key_results": _source_set(
            "H1-H3 headline contrasts and multiplicity decisions.",
            primary_sources,
        ),
        "primary_results": _source_set(
            "Saved per-stream primary contrasts and component definitions.",
            primary_sources + [registry_ref],
        ),
        "robustness": _source_set(
            "Wilcoxon/HL, ANOVA, Friedman, and leave-one-Run-out results.",
            supporting_sources,
        ),
        "diagnostics": _source_set(
            "Saved model fits and diagnostic warnings.",
            supporting_sources,
        ),
        "reporting_support": _source_set(
            "Non-inferential acquisition/QC, predefined processing-sensitivity, and D-44/D-54 noise-floor sensitivity reporting extensions.",
            [
                sources.reference(acquisition_qc_key),
                sources.reference(processing_sensitivity_key),
                sources.reference(d44_noise_floor_key),
            ],
        ),
        "spectral_maps": _source_set(
            "Cluster-permutation and pointwise-FDR map summaries.",
            map_sources,
        ),
        "run_features": _source_set(
            "Run-feature availability, timing evidence, and issues.",
            [analysis_ref, dataset_ref],
        ),
        "mains_context": _source_set(
            "Saved retained-epoch mains-frequency context.",
            [sources.reference(mains_key)],
        ),
        "reproducibility": _source_set(
            "Report, analysis, dataset, software, and configuration identities.",
            [analysis_ref, dataset_ref],
        ),
    }
    qc_summary = {
        "accepted_run_count": len(accepted),
        "feature_issue_count": issue_count,
        "timing_evidence_row_count": timing_count,
        "missing_run_cell_count": missing_display,
    }
    identity = {
        "analysis_id": manifest.get("analysis_id"),
        "report_id": report_id,
        "dataset_id": dataset.get("dataset_id"),
        "source_purpose": manifest.get("purpose"),
        "source_analysis_execution_status": manifest.get("execution_status"),
    }
    authority_summary = {
        "scientific_authority": False,
        "inference_performed": False,
        "summary_role": "presentation_summary_and_ai_audit_entry_point",
        "canonical_scientific_authority": "saved analysis artifacts referenced by source_sets",
        "exhaustive_inventory": "analysis_manifest.json",
    }
    dataset_design = {
        "accepted_run_count": len(accepted),
        "expected_run_count": states.get("run_count", wording.runs),
        "complete": len(accepted) == states.get("run_count", wording.runs),
        "conditions_hz": sorted(
            {
                component.get("active_condition_hz")
                for component in components
                if component.get("active_condition_hz") is not None
            }
        ),
        "streams": ["sd", "wireless"],
        "component_count": len(components),
        "timing_evidence_row_count": timing_count,
    }
    multiplicity_status = {
        "artifact": sources.reference(multiplicity_key),
        "lmm_sensitivity_families": sorted((multiplicity.get("lmm_sensitivity_by_d78_family") or {}).keys()),
        "wilcoxon_robustness_families": sorted((multiplicity.get("wilcoxon_robustness_by_d78_family") or {}).keys()),
        "anova_families": sorted((multiplicity.get("anova_by_d78_family") or {}).keys()),
        "friedman_families": sorted((multiplicity.get("friedman_by_d78_family") or {}).keys()),
    }
    synthetic_fixture = _synthetic_fixture_summary(authority, sources)
    key_result_rows: list[list[object]] = []
    primary_contrast_rows: list[list[object]] = []
    _confirm = d78_view.raw_form(d78_saved)
    # PM pm413: the extra column exists only for an output that holds exploratory families.
    _has_exploratory = bool(d78_view.exploratory_family_order(d78_saved))
    for _family_id in d78_view.FAMILY_ORDER:
        _family = (_confirm.get("families") or {}).get(_family_id) or {}
        # D-178 (methodology-review M-F2): an exploratory family is marked so. PM pm413: it gives
        # its unadjusted one-sided p and, beside it, the saved Holm p within the family.
        _exploratory = d78_view.is_exploratory_family(d78_saved, _family_id)
        _family_cell = f"{_family_id} (exploratory)" if _exploratory else _family_id
        for _component_id, _test in d78_view.ordered_tests((_confirm.get("tests") or {}).get(_family_id)):
            _recording = d78_view.RECORDING_LABEL.get(str(_test.get("recording")), "—")
            # D-149: the region in plain words, only for an output that has regions.
            _region = [d78_view.region_words(_test)] if d78_regional else []
            key_result_rows.append(
                [
                    _family_cell, _recording, *_region, _test.get("active_condition_hz"), _test.get("target_hz"),
                    _test.get("mean_difference_db"), _test.get("confidence_interval_95_db"),
                    *([_test.get("p_value") if _exploratory else "—"] if _has_exploratory else []),
                    (_family.get("adjusted_p_values") or {}).get(_component_id, "—" if _exploratory else None),
                    d78_view.verdict_label(
                        (_family.get("decisions") or {}).get(_component_id),
                        run_count=_family.get("analysed_run_count"),
                    ),
                    d78_view.basis_label(_test.get("analysis_basis"), wording.runs),
                ]
            )
            primary_contrast_rows.append(
                [
                    _family_cell, _recording, *_region, _test.get("active_condition_hz"),
                    _test.get("mean_difference_db"), _test.get("standard_error_db"),
                    _test.get("t_statistic"), _test.get("p_value"), "dB of power",
                ]
            )

    summary = {
        "schema_version": REPORT_SUMMARY_SCHEMA,
        "report_id": report_id,
        "analysis_id": manifest.get("analysis_id"),
        "source_purpose": manifest.get("purpose"),
        "source_metadata": manifest.get("source_metadata") or {},
        "scientific_authority": False,
        "summary_role": "presentation_summary_and_ai_audit_entry_point",
        "inference_performed": False,
        "source_analysis_execution_status": manifest.get("execution_status"),
        "analysis_configuration": manifest.get("analysis_configuration") or {},
        "dependency_versions": manifest.get("dependency_versions") or {},
        "producer": {
            "module": "eeg.reports.results_summary",
            "git_commit": (producer or {}).get("git_commit", "not recorded"),
            "software_version": (producer or {}).get(
                "software_version", "not recorded"
            ),
            "report_configuration": (producer or {}).get(
                "report_configuration", {}
            ),
        },
        "report_finality": report_finality,
        "tables": tables,
        "appendix_only_tables": appendix_only_tables,
        "section_paragraphs": section_paragraphs,
        # R1: the saved registry's own numbers, for the appendix's control-selection text.
        "control_exclusion": {
            "distance_hz": _guard if _is_num(_guard) else None,
            "leakage_hz": _leak if _is_num(_leak) else None,
            "margin_hz": _margin if _is_num(_margin) else None,
        },
        "section_subsections": section_subsections,
        "section_layout": section_layout,
        "trace_fields": trace_fields,
        **({"confirmatory_scope": FOUR_TEST_SCOPE} if d78_four_test else {}),
        **({"third_harmonic_scope": SIX_FAMILY_SCOPE} if d78_six_family else {}),
        "identity": identity,
        "authority": authority_summary,
        "dataset_design_completeness": dataset_design,
        "key_results": _records(
            ["Family", "Recording", *(["Region"] if d78_regional else []), "Refresh rate (Hz)", "Target (Hz)", "Effect (dB)", "95% CI (dB)", *(["Exploratory unadjusted one-sided p"] if _has_exploratory else []), "Holm-adjusted p", "Result state", "Run-order basis"],
            key_result_rows,
        ),
        "primary_contrasts": _records(
            ["Family", "Recording", *(["Region"] if d78_regional else []), "Refresh rate (Hz)", "Mean difference (dB)", "Standard error (dB)", "t", "One-sided p", "Units"],
            primary_contrast_rows,
        ),
        "multiplicity_status": multiplicity_status,
        "wilcoxon_hl_summaries": _records(
            ["Component", "Stream", "HL estimate (dB)", "95% CI", "W", "p", "Holm p (own family)", "n", "Zeros"],
            wilcoxon_rows,
        ),
        "anova_summaries": _records(
            ["Component", "Recording", "Effect", "df", "Corrected df", "F", "GG p", "Holm p", "GG epsilon", "Partial eta squared", "Unit used", "Analysis basis", "Units"],
            anova_rows,
        ),
        "friedman_summaries": _records(
            ["Component", "Stream", "Statistic", "df", "p", "Holm p", "Runs", "Unit used", "Analysis basis", "Units"],
            friedman_rows,
        ),
        "model_diagnostics": diagnostics,
        "lmm_component_summaries": _records(
            ["Component", "Status", "SD estimate (dB)", "SD SE (dB)", "Wireless estimate (dB)", "Wireless SE (dB)", "Declared contrast", "Convergence / acceptance diagnostics"],
            lmm_rows,
        ),
        "lmm_acceptance_diagnostics": _records(
            ["Component", "Recording", "Status", "Strict acceptance", "Converged", "Optimizer attempts", "Max absolute gradient", "Gradient limit", "Hessian eigenvalue range", "Run variance", "Run:Epoch variance", "Singularity tolerance", "Warning count", "Failure reason"],
            lmm_diagnostic_rows,
        ),
        "run_level_diagnostics": run_level_diagnostic_summaries,
        "leave_one_run_out_summaries": _records(
            ["Component", "Stream", "Full estimate", "Omission range", "Maximum absolute change", "Sign changed", "Most influential Run"],
            influence_rows,
        ),
        "cluster_fdr_summaries": _records(
            ["Map", "Clusters", "Significant clusters", "Significant frequency extent", "Cluster FWE p", "FDR discoveries", "FDR critical p"],
            map_rows,
        ),
        "acquisition_qc_reporting_support": acquisition_qc_support,
        # read from the saved analysis output and digest-checked; recomputed nowhere.
        "d100_sd_repaired_row_sensitivity": d100_report_projection(
            sources.load("reporting_support/d100_sd_repaired_row_sensitivity.v1.json"),
            manifest.get("d100_sd_repaired_row_sensitivity"),
        ),
        "processing_sensitivity_reporting_support": processing_sensitivity_support,
        "d44_noise_floor_reporting_support": {
            "status": d44_report["status"],
            "reason": d44_report["reason"],
            "cell_reasons": d44_report["cell_reasons"],
            "input_identity": d44_report["identity"],
            "digest": d44_report["digest"],
        },
        "mains_context": {
            re.sub(r"[^a-z0-9]+", "_", str(name).casefold()).strip("_"): value
            for name, value in mains_rows
        },
        "figure_inventory": [],
        "report_reproducibility_identities": {
            "analysis_configuration": manifest.get("analysis_configuration") or {},
            "dependency_versions": manifest.get("dependency_versions") or {},
            "producer": producer or {},
        },
        "source_sets": source_sets,
        "artifact_groups": artifact_groups,
        "diagnostics_summary": diagnostics,
        "qc_summary": qc_summary,
        "run_qc_rows": _records(
            ["Run", "Reversal pair", "Reversal role", "Timing records", "Feature issues", "Source completeness"],
            run_rows,
        ),
        #  radio-link recoveries per Run, for the technical
        # trace only -- never rendered in the scientific results.
        "radio_link_recoveries": collect_radio_link_recoveries(authority),
        # Main Runs continued after a reconnect or a server restart
        # each Run's card record, for the technical trace only.
        "reconnect_continuations": collect_reconnect_continuations(authority),
        # T-432: wireless packet skips per Run (record only), for the appendix line
        # beside the D-98 placement table; nothing in the analysis reads it.
        "wireless_packet_skips": collect_wireless_packet_skips(authority),
        # pm256: the real board's live sample counter per Run (record only), for the
        # appendix line beside T-432; nothing in the analysis reads it.
        "live_sample_counters": collect_live_sample_counters(authority),
        "missing_or_unavailable": missing_notes,
        "detail_routing": {
            "covariance matrices": "canonical mixedlm JSON",
            "design matrices": "canonical mixedlm and contrast JSON",
            "dynamic-programming support": "canonical Wilcoxon JSON",
            "full condition sequences": "allocation and Run-feature artifacts",
            "complete result schemas": "canonical JSON artifacts",
            "per-scalar source pointers": "canonical source map",
            "full cluster/FDR arrays": "canonical map JSON/NumPy artifacts",
            "influence refit internals": "canonical leave-one-Run-out JSON",
            "QC internals": "canonical Run-feature JSON/JSONL artifacts",
        },
    }
    # a technical-validation campaign analysed as a pipeline test carries
    # its mode record (and the experimenter's headset placement confirmation) in the
    # dataset manifest; the report only reads and restates it.
    dataset_manifest = authority["dataset"]["manifest"]
    pipeline_test_mode = dataset_manifest.get("pipeline_test_mode")
    if (
        isinstance(pipeline_test_mode, dict)
        and dataset_manifest.get("purpose") == "PIPELINE_TEST"
        and dataset_manifest.get("source_type") == "technical_validation_campaign"
    ):
        summary["pipeline_test_mode"] = pipeline_test_mode
    if synthetic_fixture is not None:
        summary["synthetic_fixture"] = synthetic_fixture
    summary["artifact_groups"]["canonical_artifacts"][
        "missing_or_unavailable_count"
    ] = unavailable_artifact_count
    return summary


__all__ = ["REPORT_SUMMARY_SCHEMA", "prepare_report_summary"]


def _retained_epoch_text(value) -> str:
    """retained epochs: per rail: B (an SD cell may retain 23)."""

    if isinstance(value, dict):
        names = {"sd": "SD", "wireless": "Wireless"}
        return ", ".join(f"{names.get(rail, rail)} {count}" for rail, count in value.items())
    return str(value)
