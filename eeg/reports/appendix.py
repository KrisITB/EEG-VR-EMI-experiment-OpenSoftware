"""Generated supplementary appendix from verified saved report evidence."""

from __future__ import annotations

from copy import deepcopy

from .d100_view import (
    D100_WINDOWS_COLUMNS,
    D100_WINDOWS_TABLE_ID,
    D100_WINDOWS_TITLE,
    d100_result_tables,
)
from . import polish
from .decision_index import cited_decision_ids, load_decision_registry
from .appendix_figures import LEAVE_ONE_OUT_MINIMUM_RUNS as MINIMUM_RUNS_FOR_DIAGNOSTICS
from .formatting import count_noun, display_units, format_value
from .table_layout import live_before_sd_rows, split_wide_tables
from .policies import regional_from_trace, report_policy, six_family_from_trace
from .record_facts import impedance_method_approval_text
from .report_model import referenced_equation_ids
from .report_text import CARD_ROW_LOSS_PLACEMENT_NOTE, CONTROL_EXCLUSION_TOKEN, control_exclusion_words, glossary_terms
from .table_wording import apply_table_wording
from .tex import _UNICODE as _TEX_UNICODE


APPENDIX_POLICY_ID = "experiment1_scientific_report_appendix.v1"
APPENDIX_MODEL_ID = "experiment1_scientific_report_appendix_model.v1"


def _display(value: object, field: str = "value") -> str:
    return format_value(value, field)


#: F (pm256): the per-Run display-rate table (reporting only, read from the saved QC summary).
DISPLAY_RATE_COLUMNS: tuple[str, ...] = (
    "Run", "Refresh setting", "Measured (computer clock, converted)", "Measured (board clock)",
    "Deviation from declared", "Verdict",
)
DISPLAY_RATE_NOTE = (
    "The measured rate is the Run mean of the headset's frame timing. 'Converted' is the computer-clock "
    "rate divided by the board-to-computer factor; 'board clock' converts the same rate with the Run's own "
    "board rate, measured once the card is attached as card rows per computer second (the marker send times "
    "against the card rows, over gap-free intervals), and supersedes the converted value. The deviation is "
    "measured minus declared."
)


def _rate_cell(value: object) -> str:
    return f"{float(value):.3f} Hz" if isinstance(value, (int, float)) and not isinstance(value, bool) else "not recorded"


def display_rate_rows_by_run(runs: list) -> list[list[str]]:
    rows: list[list[str]] = []
    for run in runs:
        if not isinstance(run, dict):
            continue
        block = run.get("display_rates") if isinstance(run.get("display_rates"), dict) else {}
        entries = [row for row in block.get("rows") or [] if isinstance(row, dict)]
        if not entries:
            rows.append([str(run.get("run_id") or "—"), "all", "not recorded", "not recorded", "not recorded", "not recorded"])
            continue
        for row in entries:
            deviation = row.get("deviation_hz")
            rows.append([
                str(run.get("run_id") or "—"),
                f"{row.get('condition_hz')} Hz",
                _rate_cell(row.get("measured_converted_hz")),
                _rate_cell(row.get("measured_board_hz")),
                f"{float(deviation):+.3f} Hz" if isinstance(deviation, (int, float)) and not isinstance(deviation, bool) else "not recorded",
                str(row.get("verdict") or "not recorded"),
            ])
    return rows


def _list_cell(values, no_reading=None) -> str:
    """An epoch list for a table cell: "not recorded" when the extraction did not record it, "none" when it is empty;
    epochs with no reading (the last epoch of a Run has no next onset frame) are appended."""

    if values is None:
        return "not recorded"
    text = ", ".join(map(str, values)) or "none"
    return f"{text}; no reading: {', '.join(map(str, no_reading))}" if no_reading else text


#: audit A10/C16: the third column of the Evidence class row follows the saved evidence class.
EVIDENCE_CLASS_NOTES = {
    "saved_operational_qc_evidence": "Saved operational QC evidence from the real rig",
    "synthetic_test_qc_evidence_not_hardware_validation": "Synthetic/test evidence is not hardware validation",
}

#: audit C4: where each per-Run integrity and synchronization value comes from.
RUN_INTEGRITY_NOTE = (
    "For a Main Run each value is read from the Run's saved operational QC record (qc.json): the "
    "verdicts are the record's own checks (Wireless: packet continuity, sample counts, channels; SD: "
    "row continuity, sample counts, channels, card file bytes and digest; Refresh: the refresh-evidence "
    "check; Markers: the marker check), and the numbers are the ones its synchronization thresholds "
    "were judged on (valid anchors, effective SD rate, absolute clock drift). A value starting with "
    "'not recorded' says why the record has none; a pipeline-test Run has no Main operational QC record. "
    "These fields are reporting only and enter no estimate."
)


def evidence_class_note(evidence_class: object) -> str:
    """The plain note for a saved evidence class; an unknown class is named, not guessed."""

    if evidence_class in EVIDENCE_CLASS_NOTES:
        return EVIDENCE_CLASS_NOTES[str(evidence_class)]
    return f"Evidence class {evidence_class} is not a known class" if evidence_class else "Evidence class not recorded"


def _table(table_id: str, title: str, columns: list[str], rows: list[list[object]], *, notes: list[str] | None = None) -> dict:
    columns, rows, notes = apply_table_wording(table_id, columns, rows, notes)
    return {
        "table_id": table_id,
        "title": title,
        "columns": columns,
        "rows": [[_display(value, column) for column, value in zip(columns, row, strict=True)] for row in rows],
        "sources": [],
        "source_set": "saved_report_summary",
        "notes": list(notes or []),
    }


def _tex_safe(text: str) -> str:
    """Keep the registry's text printable in TeX (e.g. r-subscript-1 becomes r1)."""

    import unicodedata

    out = []
    for char in text:
        if ord(char) < 128 or char in _TEX_UNICODE:
            out.append(char)
        else:
            out.append(unicodedata.normalize("NFKD", char).encode("ascii", "ignore").decode("ascii"))
    return "".join(out)


#: T-432: one plain line per Run, beside the D-98 placement table (record only, no verdict).
WIRELESS_PACKET_SKIPS_TABLE_ID = "appendix-wireless-packet-skips"
#: Seam for the byte-identity test only: False renders the appendix exactly as before T-432.
T432_INCLUDE_WIRELESS_SKIP_TABLE = True
#: Seam for the byte-identity test only (same pattern as T-432): False renders the appendix
#: without the D-160 note on the slice-placement table.
D160_INCLUDE_CARD_ROW_LOSS_NOTE = True
WIRELESS_PACKET_SKIPS_TITLE = "Wireless packet skips per Run (record only)"
WIRELESS_PACKET_SKIPS_NOTE = (
    "Read with the epoch-placement table (D-98). Every live-stream sample loss the SD card shows: after the Run each live row is paired with the "
    "card by content (the live row is the average of two card rows on the eight Cyton channels), and "
    "a step of more than two card rows is a skip; each lost row is 8 ms. The live window stays 1,250 "
    "rows and no window is left out for a loss. Recorded and reported only; nothing in the analysis "
    "reads it. 'Not evaluated' gives the reason (for example no SD card file, or the Run was recorded "
    "before the counter existed); it never means zero."
)


def wireless_packet_skip_rows(block: dict | None) -> list[list[object]]:
    return [[run.get("run_id"), run.get("line")] for run in (block or {}).get("runs") or []]


#: pm256: the real board's live sample counter, one plain line per Run beside T-432 (record only).
LIVE_SAMPLE_COUNTER_TABLE_ID = "appendix-live-sample-counter"
#: Seam for the byte-identity test only: False renders the appendix exactly as before pm256.
PM256_INCLUDE_LIVE_SAMPLE_COUNTER_TABLE = True
LIVE_SAMPLE_COUNTER_TITLE = "Live sample counter per Run (record only)"
LIVE_SAMPLE_COUNTER_NOTE = (
    "Read with the wireless packet skips. On the real board every live row carries the board's own sample "
    "counter; after the Run its steps are counted and every step other than the usual one is listed as a gap, "
    "with the rows it implies. Recorded and reported only: gaps are reported, nothing is decided from them, "
    "and nothing in the analysis reads it. 'Not evaluated' gives the reason (for example the emulator, or a "
    "Run recorded before the counter was saved); it never means zero."
)


def live_sample_counter_rows(block: dict | None) -> list[list[object]]:
    return [[run.get("run_id"), run.get("line")] for run in (block or {}).get("runs") or []]


def build_appendix_model(
    main_model: dict,
    report_summary: dict,
    technical_charts: list[dict],
) -> dict:
    """Project saved report evidence into the four fixed appendix sections."""

    run_count = main_model.get("run_count")
    policy = report_policy(
        main_model["policy_trace"]["report_policy_id"], run_count,
        regional=regional_from_trace(main_model["policy_trace"]),
        six_family=six_family_from_trace(main_model["policy_trace"]),
    )
    qc = report_summary.get("qc_summary") or {}
    qc_support = report_summary.get("acquisition_qc_reporting_support") or {}
    qc_aggregate = qc_support.get("aggregate") or {}
    finality = report_summary.get("report_finality") or {}
    authority_states = {row.get("slot_id"): row for row in finality.get("authority_slots") or []}
    impedance_authority = authority_states.get("FINAL_IMPEDANCE_CONTACT_AUTHORITY") or {}
    acquisition_rows = [
        ["Failed attempts", qc_aggregate.get("failed_attempt_count"), "Saved QC reporting-support summary; unavailable is not inferred"],
        ["Repeated attempts", qc_aggregate.get("repeated_attempt_count"), "Saved QC reporting-support summary; unavailable is not inferred"],
        [("Counted Runs (accepted or failed QC)" if report_summary.get("pipeline_test_mode") else "Accepted Runs"), qc_aggregate.get("accepted_run_count", qc.get("accepted_run_count")), "Saved QC reporting-support summary"],
        ["Complete retained-epoch Runs", qc_aggregate.get("complete_retained_epoch_run_count"), "Saved QC reporting-support summary"],
        ["Reversal-pair coverage", qc_aggregate.get("reversal_pair_count"), "Saved QC reporting-support summary"],
        ["Contact/impedance authority", impedance_authority.get("state", "NOT_BOUND"), (
            "Bound from the freeze record; the same method and phantom policy on every accepted Run. "
            if impedance_authority.get("state") == "FROZEN"
            else "Not bound in this report; a Main report binds it from the freeze record. "
        ) + impedance_method_approval_text(finality)],
        ["Evidence class", qc_support.get("evidence_class"), evidence_class_note(qc_support.get("evidence_class"))],
        ["Missing Run-cell values", qc.get("missing_run_cell_count"), "Saved Run-cell arrays"],
    ]
    run_qc_rows = [[
        row.get("accepted_run_position"), row.get("formal_slot"), row.get("run_id"),
        row.get("accepted_attempt"), row.get("reversal_pair_identity"), row.get("reversal_role"),
        row.get("retained_epoch_completeness"), row.get("evidence_class"),
    ] for row in qc_support.get("runs") or []]
    # only: the ledger gains one column saying whether each slot's counted attempt
    # was accepted or failed QC. Synthetic reports keep the original columns.
    ledger_columns = ["Position", "Formal slot", "Run", "Attempt", "Reversal pair", "Role", "Retained epochs", "Evidence class"]
    d84_mode = report_summary.get("pipeline_test_mode")
    d84_slots = {}
    if isinstance(d84_mode, dict):
        for item in d84_mode.get("slot_attempts") or []:
            if isinstance(item, dict):
                d84_slots[(f"run_{int(item.get('slot')):03d}", item.get("attempt_id"))] = item.get("qc_outcome")
    if d84_slots:
        ledger_columns = [*ledger_columns, "QC outcome of counted attempt"]
        run_qc_rows = [
            [*row, d84_slots.get((row[2], row[3]), "not recorded")]
            for row in run_qc_rows
        ]
    run_integrity_rows = [[
        row.get("run_id"), row.get("wireless_packet_integrity"),
        row.get("sd_row_integrity"), row.get("rail_saturation_state"),
        row.get("refresh_adherence_status"), row.get("semantic_marker_completeness"),
        row.get("synchronization_anchor_count"), row.get("effective_sd_sps"),
        row.get("clock_drift_ppm"),
    ] for row in qc_support.get("runs") or []]

    display_rate_rows = display_rate_rows_by_run(qc_support.get("runs") or [])

    # every repaired card row, listed (one row per repair; "none" when a Run had none).
    sd_repair_rows = []
    for run in qc_support.get("runs") or []:
        listed = run.get("sd_corrupt_row_repairs") or []
        lost = run.get("sd_not_evaluable_sequence_indices") or []
        if not listed:
            sd_repair_rows.append([run.get("run_id"), "none", "", "", "", "", "", "", ", ".join(map(str, lost))])
        for item in listed:
            sd_repair_rows.append([
                run.get("run_id"), item.get("chip"), item.get("arm"), item.get("line_number"),
                item.get("byte_offset"), item.get("counter"), item.get("block_position"),
                "yes" if item.get("repaired") else "no", ", ".join(map(str, lost)),
            ])

    # pm623: every live row repaired as a copy of a corrupt card row (one row per repair; "none" when a Run had none).
    live_repair_rows = []
    for run in qc_support.get("runs") or []:
        listed = run.get("live_corrupt_copy_repairs") or []
        if not listed:
            live_repair_rows.append([run.get("run_id"), "none", "", "", "", "", ""])
        for item in listed:
            epoch = item.get("sequence_index")
            live_repair_rows.append([
                run.get("run_id"), item.get("wireless_row_index"), item.get("chip"),
                "outside the epochs" if epoch is None else int(epoch) + 1,
                ", ".join(map(str, item.get("sd_line_numbers") or [])),
                "yes" if item.get("repaired") else "no", item.get("largest_step_uv"),
            ])

    # how each Run's slices were placed on the computer's clock (reporting only; the open parts were decided).
    placement_rows = []
    for run in qc_support.get("runs") or []:
        placed = run.get("slice_placement")
        if not isinstance(placed, dict):
            placement_rows.append([run.get("run_id"), "not available", "", "", "", "", "", "", "", "", "", ""])
            continue
        placement_rows.append([
            run.get("run_id"), f"{placed.get('latency_allowance_ms')} ms ({placed.get('latency_allowance_status')})",
            f"{placed.get('pause_handling')} ({placed.get('pause_rule_status')})",
            f"{placed.get('board_rate_hz_vs_host')} Hz; {placed.get('anchor_attempts_used')} anchor attempts",
            ", ".join(map(str, placed.get("c3a_failures") or [])) or "none (a C3a failure refuses the Run)",
            ", ".join(map(str, placed.get("c3a_attempts_disagree") or [])) or "none",
            _list_cell(placed.get("c3b_epochs_with_pause_in_bracket"), placed.get("c3b_no_reading_epochs")),
            _list_cell(placed.get("live_rows_lost_or_pause_in_bracket"), placed.get("live_c3_no_reading_epochs")),
            _list_cell(placed.get("live_anchor_not_last_attempt")),
            _list_cell(placed.get("live_attempts_disagree")),
            _list_cell(placed.get("live_only_row_loss_epochs")),
            "SD: " + _list_cell(placed.get("sd_guard_spare_negative_after_loss"))
            + "; live: " + _list_cell(placed.get("live_guard_spare_negative_after_loss")),
        ])

    sd_floor_rows = [
        [run.get("run_id"), f"{condition} Hz", item.get("planned"), item.get("sd_epochs_used"),
         item.get("sd_epochs_lost"), "yes" if item.get("within_floor") else "no"]
        for run in qc_support.get("runs") or []
        for condition, item in sorted((run.get("sd_epoch_floor_per_condition") or {}).items(), key=lambda kv: int(kv[0]))
    ]

    # R7: below three Runs Shapiro-Wilk, the histogram/Q-Q pages and leave-one-out cannot be computed or drawn.
    too_few_runs = isinstance(run_count, int) and run_count < MINIMUM_RUNS_FOR_DIAGNOSTICS
    not_computable = f"not computable (needs >= {MINIMUM_RUNS_FOR_DIAGNOSTICS} Runs)"
    diagnostic_summary_rows = []
    observation_rows = []
    diagnostic_artifact_rows = []
    for item in report_summary.get("run_level_diagnostics") or []:
        shapiro = item.get("shapiro_wilk") or {}
        diagnostic_summary_rows.append([
            item.get("component"), str(item.get("stream") or "").upper(), item.get("mean_db"), item.get("median_db"),
            item.get("sample_standard_deviation_db"), item.get("interquartile_range_db"), item.get("range_db"),
            item.get("confidence_interval_95_db"), item.get("skewness_bias_corrected"), *([not_computable, not_computable] if too_few_runs else [shapiro.get("statistic"), shapiro.get("p_value")]),
        ])
        for observation in item.get("observations") or []:
            observation_rows.append([
                item.get("component"), str(item.get("stream") or "").upper(), observation.get("run_id"),
                observation.get("reversal_pair_id"), observation.get("value_db"),
            ])
        histogram = item.get("histogram") or {}
        qq = item.get("qq_plot") or {}
        diagnostic_artifact_rows.append([
            item.get("component"), str(item.get("stream") or "").upper(), histogram.get("binning"),
            histogram.get("counts"), histogram.get("bin_edges_db"), qq.get("distribution"),
            len(qq.get("theoretical_quantiles") or []), "Saved analysis-owned coordinates",
        ])

    main_tables = {
        table["table_id"]: deepcopy(table)
        for section in main_model.get("sections") or []
        for table in section.get("tables") or []
    }
    main_tables.update({table["table_id"]: deepcopy(table) for table in report_summary.get("appendix_only_tables") or []})
    c_tables = [
        main_tables[table_id]
        # Item 10 the ANOVA, Friedman and leave-one-Run-out tables keep their one
        # copy in the main text; only the mixed-model table (not converged) lives here.
        for table_id in ("diagnostic-summary",)
        if table_id in main_tables
    ]
    lmm_rows = [[
        row.get("component"), row.get("recording"), row.get("status"), row.get("strict_acceptance"),
        row.get("converged"), row.get("optimizer_attempts"), row.get("max_absolute_gradient"),
        row.get("gradient_limit"), row.get("failure_reason"),
    ] for row in report_summary.get("lmm_acceptance_diagnostics") or []]
    lmm_structure_rows = [[
        row.get("component"), row.get("recording"), row.get("hessian_eigenvalue_range"), row.get("run_variance"),
        row.get("singularity_tolerance"), row.get("warning_count"),
    ] for row in report_summary.get("lmm_acceptance_diagnostics") or []]
    c_tables.append(_table(
        "appendix-lmm-acceptance-diagnostics",
        "Saved LMM strict-acceptance diagnostics",
        ["Component", "Recording", "Status", "Strict acceptance", "Converged", "Attempts", "Max |gradient|", "Gradient limit", "Exact failure reason"],
        lmm_rows,
        notes=["Every value/state is projected from the saved LMM result. The LMM is EXPLORATORY / ADDITIONAL, not the main analysis, and issues no decision."],
    ))
    c_tables.append(_table(
        "appendix-lmm-structure-diagnostics",
        "Saved LMM Hessian, variance, singularity, and warning diagnostics",
        ["Component", "Recording", "Hessian eigenvalue range", "Run variance", "Singularity tolerance", "Warnings"],
        lmm_structure_rows,
        notes=["A Run:Epoch variance is not fitted: each epoch has one observation per recording, so it is not identifiable."],
    ))
    d_tables = [
        main_tables[table_id]
        for table_id in ()
        if table_id in main_tables
    ]
    d_tables.append(_table(
        "appendix-map-visual-coverage",
        "Cluster/FDR and technical visual coverage",
        ["Evidence", "Status"],
        [
            ["Cluster-FWE maps", "Rendered below from experiment1_cluster_fdr_figure_data.v1"],
            ["Pointwise FDR maps", "Rendered below from the same saved figure-data artifact"],
            ["Cyton-Daisy phase / Morlet / stitched views", "Projected below when saved figure-data artifacts are present"],
        ],
    ))

    # Appendix A: full methods for specialists (statistics in full, sensitivity, mains
    # tracking, scans, secondary tests, run-order checks).
    # The comparison of the three data forms is printed once: the table when the saved
    # confirmatory output has it, the older saved comparison only as a fallback.
    forms_table_id = "data-forms" if "data-forms" in main_tables else "processing-effect-comparison"
    method_tables = [
        main_tables[table_id]
        for table_id in (
            "d44-sensitivity",
            forms_table_id,
            "mains-summary",
            "significant-cluster-detail",
        )
        if table_id in main_tables
    ]
    # the main results beside the recompute with repaired SD windows dropped (saved output only).
    _d100_projection = report_summary.get("d100_sd_repaired_row_sensitivity")
    d100_results, d100_windows = d100_result_tables(_d100_projection)
    if not d100_windows:
        d100_windows = [[d100_results[0]["rows"][0][0], *([""] * (len(D100_WINDOWS_COLUMNS) - 1))]]
    d100_tables = [
        *(_table(t["table_id"], t["title"], t["columns"], t["rows"], notes=t["notes"]) for t in d100_results),
        _table(D100_WINDOWS_TABLE_ID, D100_WINDOWS_TITLE, list(D100_WINDOWS_COLUMNS), d100_windows),
    ]
    a_tables = [
        _table("appendix-run-diagnostic-summary", "Run-level descriptive diagnostics", ["Component", "Pathway", "Mean (dB)", "Median (dB)", "Sample SD (dB)", "IQR (dB)", "Range (dB)", "95% CI (dB)", "Skewness", "Shapiro W", "Shapiro p"], diagnostic_summary_rows),
        _table("appendix-labelled-run-contrasts", "All labelled chronological Run contrasts", ["Component", "Pathway", "Run", "Reversal pair", "Active-minus-control (dB)"], observation_rows),
        _table("appendix-diagnostic-artifacts", "Saved histogram and Q–Q diagnostic artifact inventory", ["Component", "Pathway", "Histogram rule", "Counts", "Bin edges (dB)", "Q–Q distribution", "Q–Q points", "Ownership"], diagnostic_artifact_rows, notes=["The report layer displays saved bins and coordinates and does not run Shapiro–Wilk, construct Q–Q coordinates, or calculate any statistic."]),
        *method_tables,
        # these three tables sit before the mixed-model tables, so every later appendix
        # table number moves up by three (numbers are assigned by position below).
        *d100_tables,
        *c_tables,
        *d_tables,
    ]
    # Appendix B (only with polish.APPENDIX_WITHOUT_DECISION_INDEX off, the former layout):
    # every decision cited in the main report, (slice placement) and (the repaired-window
    # sensitivity table in Appendix A).
    b_tables = []
    if not polish.APPENDIX_WITHOUT_DECISION_INDEX:
        texts: list[str] = []
        for section in main_model.get("sections") or []:
            texts.append(str(section.get("narrative") or ""))
            texts.extend(str(p) for p in section.get("paragraphs") or [])
            for sub in section.get("subsections") or []:
                texts.extend(str(p) for p in sub.get("paragraphs") or [])
            for table in section.get("tables") or []:
                texts.extend(str(n) for n in table.get("notes") or [])
        registry = load_decision_registry()
        decision_ids = sorted(
            set(cited_decision_ids(texts)) | {"D-75", "D-78", "D-79", "D-80", "D-81", "D-82", "D-98", "D-100"},
            key=lambda value: int(value.split("-")[1]),
        )
        decision_rows = [
            [decision_id, _tex_safe(registry[decision_id]["title"]), _tex_safe(registry[decision_id]["text"] or "Not recorded.")]
            for decision_id in decision_ids
            if decision_id in registry
        ]
        b_tables = [
            _table(
                "appendix-decision-index",
                "Decisions cited in this report",
                ["Decision", "Title", "Recorded text"],
                decision_rows,
                notes=["Decision IDs link to decision_index.html in the report bundle, which states the rule each ID refers to."],
            )
        ]
    glossary_rows = [[term, meaning] for term, meaning in glossary_terms(run_count)]
    c_glossary_tables = [_table("appendix-glossary", "Glossary", ["Term", "Meaning"], glossary_rows)]
    d_data_tables = [
        main_tables[table_id]
        for table_id in ("data-accounting", "dataset-summary", "reproducibility-summary", "report-authority-state")
        if table_id in main_tables
    ] + [
        _table("appendix-acquisition-qc", "Acquisition/QC evidence and authority status", ["Item", "Saved/current value", "Source or gap"], acquisition_rows),
        _table("appendix-run-ledger", "Counted Run and reversal-pair ledger (D-84)" if d84_slots else "Accepted Run and reversal-pair ledger", ledger_columns, run_qc_rows),
        _table("appendix-sd-row-repairs", "SD card rows repaired by linear interpolation (D-96)", ["Run", "Chip", "Detector arm", "File line", "Byte offset", "Counter", "Card block position", "Repaired", "SD epochs not evaluable"], sd_repair_rows),
        _table("appendix-slice-placement", "Epoch placement on the computer's clock (D-98)", ["Run", "Latency allowance", "Hidden-pause handling", "Board rate vs host; anchor attempts", "C3a failures (always empty: a failure refuses the Run)", "C3a: onset attempts disagree (epochs)", "C3b: hidden pause between frames (epochs)", "Live: rows lost or pause between frames (epochs)", "Live: anchor not the frame's last attempt (epochs)", "Live: onset attempts disagree (epochs)", "Live-only row loss in the bracket (epochs)", "D-76(b) guard spare negative once the loss is taken off (epochs)"], placement_rows, notes=["Live epochs listed under 'rows lost or pause between frames' are used as placed. Their start is not corrected. The bracket runs from the onset frame to the next epoch's onset frame, so a listed loss may fall after the start (which leaves the start correct); 'live-only row loss' is the part of the lag drop that no board pause explains (the board kept sampling). Live starts listed as late are late because live-only rows were lost before the start; they are kept as placed, flagged and listed, not corrected (D-115), and such an epoch can end later than the D-76 (b) guard can see, because the guard reads live stamps the loss made early. A board pause before the start (C3b) can also make an epoch late by more than 0.1 s. The last epoch of each Run has no next onset frame, so it has no C3b or live C3 reading (listed as 'no reading'). The guard column is an upper bound: it takes the whole pause or loss off the spare, record only.", *([CARD_ROW_LOSS_PLACEMENT_NOTE] if D160_INCLUDE_CARD_ROW_LOSS_NOTE else [])]),
        _table("appendix-sd-epoch-floor", "SD epochs used per condition after corrupt card rows (D-96 floor: at most 1 of 24 lost)", ["Run", "Condition", "Planned", "SD epochs used", "SD epochs lost", "Within floor"], sd_floor_rows),
        _table("appendix-run-integrity-sync", "Per-Run integrity and synchronization fields", ["Run", "Wireless packets", "SD rows", "Amplifier saturation", "Refresh", "Markers", "Sync anchors", "Effective SD SPS", "Clock drift (absolute ppm)"], run_integrity_rows, notes=[RUN_INTEGRITY_NOTE]),
        _table("appendix-display-rates-by-run", "Headset display rate by Run against the declared rate (board clock)", list(DISPLAY_RATE_COLUMNS), display_rate_rows, notes=[DISPLAY_RATE_NOTE]),
    ]
    # every attempt of a pair that was re-recorded, with the reason it failed. Present only when a
    # pair was re-recorded; report-only (nothing is recomputed).
    from eeg.pair_rerecord import REPORT_COLUMNS, REPORT_NOTE, report_rows

    pair_attempt_rows = report_rows(list(report_summary.get("pair_attempts") or []))
    if pair_attempt_rows:
        d_data_tables.append(
            _table(
                "appendix-pair-attempts",
                "Pair re-records: every set-aside attempt and why (D-103)",
                list(REPORT_COLUMNS),
                pair_attempt_rows,
                notes=[REPORT_NOTE],
            )
        )
    # T-432: the per-Run wireless packet-skip line (record only), read with the D-98 placement
    # table. Appended LAST so no earlier table is renumbered and the rest of the report is
    # byte-identical.
    if T432_INCLUDE_WIRELESS_SKIP_TABLE:
        d_data_tables.append(
            _table(
                WIRELESS_PACKET_SKIPS_TABLE_ID,
                WIRELESS_PACKET_SKIPS_TITLE,
                ["Run", "Wireless packet skips"],
                wireless_packet_skip_rows(report_summary.get("wireless_packet_skips")),
                notes=[WIRELESS_PACKET_SKIPS_NOTE],
            )
        )
    # pm256: the live sample counter line per Run (record only), appended after T-432's table
    # so no earlier table is renumbered. A summary made before pm256 has no block: no table.
    if PM256_INCLUDE_LIVE_SAMPLE_COUNTER_TABLE and isinstance(report_summary.get("live_sample_counters"), dict):
        d_data_tables.append(
            _table(
                LIVE_SAMPLE_COUNTER_TABLE_ID,
                LIVE_SAMPLE_COUNTER_TITLE,
                ["Run", "Live sample counter"],
                live_sample_counter_rows(report_summary.get("live_sample_counters")),
                notes=[LIVE_SAMPLE_COUNTER_NOTE],
            )
        )
    # pm623/pm630 (lane B, PR #869): every live row repaired as a copy of a corrupt card row.
    # Appended LAST (gate finding on 51c29420) so no earlier table is renumbered.
    d_data_tables.append(
        _table("appendix-live-row-repairs", "Live rows repaired by linear interpolation: copies of corrupt card rows", ["Run", "Live row", "Chip", "Epoch", "Card file lines", "Repaired", "Largest change (µV)"], live_repair_rows)
    )
    table_sets = {
        "appendix-a-full-methods": a_tables,
        "appendix-b-decision-index": b_tables,
        "appendix-c-glossary": c_glossary_tables,
        "appendix-d-data-accounting-provenance": d_data_tables,
    }

    saved_exclusion = report_summary.get("control_exclusion") or {}
    control_words = control_exclusion_words(
        saved_exclusion.get("distance_hz"), saved_exclusion.get("leakage_hz"), saved_exclusion.get("margin_hz")
    )
    sections = []
    table_inventory = []
    table_number = 0
    for number, spec in enumerate(policy["appendix_section_policy"]["sections"], 1):
        tables = table_sets[spec["id"]]
        if polish.LIVE_BEFORE_SD:
            tables = [live_before_sd_rows(table) for table in tables]
        if polish.SPLIT_WIDE_TABLES:
            tables = split_wide_tables(tables)
        for table in tables:
            table_number += 1
            table_inventory.append({"table_id": table["table_id"], "number": table_number, "title": table["title"], "section_id": spec["id"]})
        sections.append({
            "section_id": spec["id"], "number": number, "title": spec["title"], "print_break_before": number > 1,
            "policy_source": {"source_artifact_key": "eeg/reports/scientific_report.py", "source_field_or_json_pointer": f"/APPENDIX_SECTIONS/{number - 1}"},
            "narrative": spec["narrative"], "equations": [], "subsections": [
                {
                    **{key: deepcopy(value) for key, value in item.items() if key not in ("equation_ids", "paragraphs")},
                    **({"paragraphs": [
                        paragraph.replace(CONTROL_EXCLUSION_TOKEN, control_words) if isinstance(paragraph, str) else paragraph
                        for paragraph in item["paragraphs"]
                    ]} if "paragraphs" in item else {}),
                    "equations": [
                        {"equation_id": equation_id, **deepcopy(policy["equations"][equation_id])}
                        for equation_id in item.get("equation_ids", [])
                    ],
                }
                for item in spec.get("subsections") or []
            ], "paragraphs": (
                [
                    f"Histogram and Q-Q pages are not drawn: this campaign has {count_noun(run_count, 'Run')} and they need "
                    f">= {MINIMUM_RUNS_FOR_DIAGNOSTICS} Runs.",
                    f"Leave-one-Run-out pages are not drawn: this campaign has {count_noun(run_count, 'Run')} and they need "
                    f">= {MINIMUM_RUNS_FOR_DIAGNOSTICS} Runs.",
                ] if too_few_runs and spec["id"] == "appendix-a-full-methods" else []
            ), "fields": [], "tables": tables, "availability": "available",
        })

    # Figures must be numbered in the order the HTML/Markdown/TeX renderers actually
    # place them -- one contiguous block per section, in section-rendering order --
    # not in `technical_charts`' own build order. `technical_charts` interleaves
    # sections (e.g. five appendix-d chart-ids are appended first, then
    # appendix-b/-c diagnostics, then more appendix-d map figures), so numbering
    # by simple insertion order previously produced a non-sequential HTML figure
    # list (e.g. 6..29, 1..5, 30..32) once every technical/diagnostic/map figure
    # was present, which `validate_generated_text` correctly rejects.
    appendix_section_order = {
        spec["id"]: index
        for index, spec in enumerate(policy["appendix_section_policy"]["sections"])
    }
    ordered_charts = sorted(
        enumerate(technical_charts),
        key=lambda pair: (
            appendix_section_order.get(
                pair[1].get("section_id", "appendix-a-full-methods"),
                len(appendix_section_order),
            ),
            pair[0],
        ),
    )
    figure_inventory = []
    for number, (_, chart) in enumerate(ordered_charts, 1):
        caption = deepcopy(chart.get("caption") or (policy["svg_policy"]["publication_visualizations"]["figures"] or {})[chart["chart_id"]])
        section_id = chart.get("section_id", "appendix-a-full-methods")
        figure_inventory.append({
            "figure_id": chart["chart_id"], "section_id": section_id, "placement": "after_table", "caption": caption,
            "scientific_role": chart.get("scientific_role", "SUPPLEMENTARY_TECHNICAL"), "inclusion": "APPENDIX", "number": number,
            "relative_svg_path": f"appendix_figures/{chart['chart_id']}.svg", "relative_pdf_path": f"appendix_figures_pdf/{chart['chart_id']}.pdf",
            "caption_text": display_units(" ".join(caption[key] for key in ("method", "scope", "units", "stream_condition", "limitation") if caption.get(key))),
        })
    return {
        "schema_version": APPENDIX_MODEL_ID,
        "report_id": main_model["report_id"] + "-appendix",
        "analysis_reference": deepcopy(main_model.get("analysis_reference") or {}),
        "sections": sections,
        "markings": deepcopy(main_model.get("markings") or []),
        "charts": technical_charts,
        "policy_trace": deepcopy(main_model["policy_trace"]),
        "scientific_purpose": main_model.get("scientific_purpose"),
        "dataset_id": main_model.get("dataset_id"),
        "report_finality": deepcopy(main_model.get("report_finality") or {}),
        "presentation": {
            "title": policy["report_title"] + " — Supplementary Appendix",
            "subtitle": "Experiment 1 Scientific Report Appendix",
            "front_matter": deepcopy(policy["front_matter"]),
            "table_inventory": table_inventory,
            "figure_inventory": figure_inventory,
            "equation_inventory": [
                {"equation_id": equation_id, **deepcopy(policy["equations"][equation_id])}
                for equation_id in sorted(referenced_equation_ids(policy["appendix_section_policy"]["sections"]))
            ],
            "official_pdf_route": "HTML_CHROMIUM",
        },
    }


__all__ = ["APPENDIX_MODEL_ID", "APPENDIX_POLICY_ID", "build_appendix_model"]
