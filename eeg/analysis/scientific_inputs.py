"""Exact ordinary input construction for Experiment 1 scientific analysis."""

from __future__ import annotations

import json
from pathlib import Path

import numpy as np

from .components import build_component_registry, build_path_screened_control_registry
from .declared_rates import DIGEST_MISMATCH_REASON, DIGEST_MISMATCH_TEXT
from .contracts import AnalysisError
from .d98_placement import require_host_placement, require_one_allowance
from .run_features import (
    extraction_manifest_digest,
    ORDINARY_RUN_FEATURE_SCHEMA,
    SD_RUN_SPECTRUM_EXCLUSION_KEY,
    sd_run_spectrum_excluded_by_condition,
    verify_ordinary_run_features,
)
from .processing import PIPELINES
from .d100_sensitivity import (
    D100_MODE_ERROR,
    SD_REPAIRED_ROWS_DROP,
    SD_REPAIRED_ROWS_MODES,
    SD_REPAIRED_ROWS_REPAIR,
    drop_accounting,
    repaired_row_sd_epochs,
)
from .sd_epoch_floor import (
    D96_EVIDENCE_MISSING_ERROR,
    FEATURE_EXTRACTION_MISMATCH_ERROR,
    FLOOR_NOT_MET_ERROR,
    PLANNED_EPOCHS_PER_CONDITION,
    sd_epoch_floor,
)
from .scientific_policy import (
    CONDITIONS,
    HEATMAP_MINIMUM_CONTRIBUTING_RUNS,
    heatmap_minimum_contributing_runs,
    PRIMARY_PIPELINE,
    PRIMARY_PIPELINE_INDEX,
    STREAMS,
)
from .timing import centered_elapsed_times
from eeg.run_count import study_run_count, validate_run_count


SD_SPECTRUM_EXCLUSION_MISMATCH_ERROR = "scientific_sd_run_spectrum_exclusion_mismatch"
#: B follow-on (display rule, 's) a per-epoch
#: heatmap slot averages the Runs that have that epoch (an SD slot skips each Run's
#: not-evaluable epoch) and shows the count; it is drawn when at least 12 of the 24 Runs
#: have it (``scientific_policy.HEATMAP_MINIMUM_CONTRIBUTING_RUNS``). No existing
#: minimum-Run threshold was found in the analysis code, so 12 of 24. PM pm162 (S6): for
#: another planned count, half the planned Runs (``heatmap_minimum_contributing_runs``).

def expected_slots(run_count: int) -> tuple[str, ...]:
    """The allocation slot refs of a complete planned set of ``run_count`` Runs."""

    return tuple(
        f"experiment1.v1-run-{position:02d}"
        for position in range(1, validate_run_count(run_count) + 1)
    )


#: The study's default (24-Run) slot set.
# PM pm162 (NCO, lane B2): no module-level 24-slot constant. The slot expectation is
# always ``expected_slots(run_count)`` for the planned count the saved dataset records
# (``scientific_service`` passes ``run_count_of(dataset)``).


def _json(path: Path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise AnalysisError(
            "scientific_input_corrupt", f"Cannot read {path.name}"
        ) from exc


def _jsonl(path: Path) -> list[dict]:
    try:
        return [
            json.loads(line)
            for line in path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise AnalysisError(
            "scientific_input_corrupt", f"Cannot read {path.name}"
        ) from exc


#: Audit C4: a Main Run's operational QC record (qc.json) that the extraction names but
#: that cannot be read refuses the analysis by name.
RUN_QC_RECORD_UNREADABLE_ERROR = "scientific_run_qc_record_unreadable"
#: The per-Run reporting value when the Run's QC record does not hold the field.
NOT_IN_RUN_QC_RECORD = "not_recorded_in_run_operational_qc_record"
#: The per-Run reporting value for a pipeline-test Run (it has no Main operational QC record).
NOT_RECORDED_PIPELINE_TEST = "not_recorded_pipeline_test_run_has_no_main_operational_qc_record"

#: Which saved QC checks make up each reported integrity verdict (eeg.operational_qc.main_run).
_RUN_QC_CHECK_GROUPS = {
    "wireless_packet_integrity": ("packet_continuity", "wireless_sample_counts", "wireless_channels"),
    "sd_row_integrity": ("sd_continuity", "sd_sample_counts", "sd_channels", "sd_source_integrity"),
    "refresh_adherence_status": ("refresh_evidence_structure",),
    "semantic_marker_completeness": ("markers",),
}
#: Reported field <- the QC record's ``input_evidence.threshold_metrics`` key (the values
#: the approved synchronization thresholds were judged on; drift is the absolute value).
_RUN_QC_METRICS = {
    "synchronization_anchor_count": "valid_synchronization_anchors",
    "synchronization_anchor_temporal_span_seconds": "anchor_temporal_span_s",
    "effective_sd_sps": "effective_sd_rate_hz",
    "clock_drift_ppm": "absolute_drift_ppm",
    "synchronization_residual_rms_seconds": "residual_rms_s",
    "synchronization_residual_median_absolute_seconds": "median_absolute_residual_s",
    "synchronization_residual_p95_absolute_seconds": "p95_absolute_residual_s",
    "synchronization_residual_maximum_absolute_seconds": "maximum_absolute_residual_s",
}


def _run_qc_record(manifest: dict, extraction: dict) -> dict | None:
    """The accepted Main Run's saved operational QC record, or ``None`` for a non-Main Run.

    Read from the path the extraction manifest itself names (``source.qc_ref``,
    relative to the extraction root). Reporting only: nothing here reaches an estimate.
    """

    run_id = manifest["run_id"]
    if manifest.get("scientific_purpose") != "MAIN_EXPERIMENT":
        return None
    ref = ((extraction.get("manifest") or {}).get("source") or {}).get("qc_ref")
    root = extraction.get("root")
    if not isinstance(ref, str) or not ref or root is None:
        raise AnalysisError(
            RUN_QC_RECORD_UNREADABLE_ERROR,
            f"Run {run_id}: its extraction names no operational QC record (qc.json); "
            "an accepted Main Run must have one",
        )
    path = Path(root) / ref
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise AnalysisError(
            RUN_QC_RECORD_UNREADABLE_ERROR,
            f"Run {run_id}: its operational QC record {ref} cannot be read",
        ) from exc
    if (
        not isinstance(record, dict)
        or record.get("run_id") != run_id
        or record.get("attempt_id") != manifest.get("attempt_id")
    ):
        raise AnalysisError(
            RUN_QC_RECORD_UNREADABLE_ERROR,
            f"Run {run_id}: its operational QC record {ref} is not this Run's attempt's record",
        )
    return record


def _run_qc_reporting_fields(record: dict | None, extraction_manifest: dict) -> dict:
    """The per-Run integrity and synchronization reporting fields (audit C4)."""

    if record is None:
        return {
            **{field: NOT_RECORDED_PIPELINE_TEST for field in _RUN_QC_CHECK_GROUPS},
            "screenshot_evidence_completeness": NOT_RECORDED_PIPELINE_TEST,
            **{field: NOT_RECORDED_PIPELINE_TEST for field in _RUN_QC_METRICS},
        }
    checks = record.get("hard_invariant_checks")
    checks = checks if isinstance(checks, dict) else {}
    evidence = record.get("input_evidence")
    evidence = evidence if isinstance(evidence, dict) else {}
    fields: dict = {}
    for field, names in _RUN_QC_CHECK_GROUPS.items():
        states = {
            name: (checks.get(name) or {}).get("status") if isinstance(checks.get(name), dict) else None
            for name in names
        }
        if any(state is None for state in states.values()):
            fields[field] = NOT_IN_RUN_QC_RECORD
            continue
        failed = [name for name, state in states.items() if state != "passed"]
        fields[field] = "passed" if not failed else "failed: " + ", ".join(failed)
    repaired = sum(
        1 for item in (extraction_manifest.get("sd_row_repairs") or {}).get("repairs") or []
        if isinstance(item, dict) and item.get("repaired")
    )
    if repaired and not fields["sd_row_integrity"].startswith("not_"):
        noun = "row" if repaired == 1 else "rows"
        fields["sd_row_integrity"] += f"; {repaired} corrupt card {noun} repaired (D-96)"
    refresh = evidence.get("refresh_evidence")
    screenshots = refresh.get("screenshots_present") if isinstance(refresh, dict) else None
    fields["screenshot_evidence_completeness"] = (
        "complete" if screenshots is True else "incomplete" if screenshots is False else NOT_IN_RUN_QC_RECORD
    )
    metrics = evidence.get("threshold_metrics")
    metrics = metrics if isinstance(metrics, dict) else {}
    for field, key in _RUN_QC_METRICS.items():
        value = metrics.get(key)
        fields[field] = (
            value
            if isinstance(value, (int, float)) and not isinstance(value, bool) and np.isfinite(value)
            else NOT_IN_RUN_QC_RECORD
        )
    return fields


def _finite_or_none(value) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value) if np.isfinite(value) else None


#: Quality limit 16's key in a Run's QC ``threshold_checks`` (``eeg.operational_qc.thresholds.
#: DISPLAY_RATE_LIMIT_KEY``). Restated, not imported: importing ``eeg.operational_qc`` loads its
#: whole package (Main QC, automation, extraction) into the analysis stage; a test pins the two equal.
DISPLAY_RATE_LIMIT_KEY = "display_rate_departure_max_hz"
#: ``display_rate_limit.status`` when the Run's QC row 16 carries the signed record's value.
JUDGED_LIMIT_SIGNED = "signed_quality_limits_record"
#: ... when row 16 exists but holds no signed value (the Run failed the limit for that reason).
JUDGED_LIMIT_NOT_SIGNED = "no_signed_limit_run_failed_limit"


def judged_display_rate_limit(qc_record: dict | None) -> dict:
    """PM ruling L2, reporting only: the display-rate limit the Run was judged against.

    Read from the Run's saved QC record, ``threshold_checks`` row 16 (its ``threshold`` is the
    signed quality-limits record's value as the Main attempt froze it). Never the declared
    record's limit: a Run whose QC record has no row 16 (older evidence) reads
    :data:`NOT_IN_RUN_QC_RECORD`, a Run with no Main QC record (technical validation, pipeline
    test) :data:`NOT_RECORDED_PIPELINE_TEST`, both with no value."""

    if not isinstance(qc_record, dict):
        return {"status": NOT_RECORDED_PIPELINE_TEST, "value_hz": None}
    checks = qc_record.get("threshold_checks")
    row = checks.get(DISPLAY_RATE_LIMIT_KEY) if isinstance(checks, dict) else None
    if not isinstance(row, dict):
        return {"status": NOT_IN_RUN_QC_RECORD, "value_hz": None}
    threshold = row.get("threshold")
    value = _finite_or_none(threshold.get("value")) if isinstance(threshold, dict) else None
    return {
        "status": JUDGED_LIMIT_SIGNED if value is not None else JUDGED_LIMIT_NOT_SIGNED,
        "value_hz": value,
        "check_status": str(row.get("status") or "not_recorded"),
        "source": row.get("source"),
    }


def display_rate_evidence(extraction: dict, qc_record: dict | None) -> dict:
    """F (pm256), reporting only: per condition, the Run's measured headset rate.

    Two saved sources, never recomputed: the run manifest's ``display_rates`` block (the
    computer-clock rate converted to the board clock, written at Run stop) and the Run's
    QC record ``board_clock_display_rates`` block (the board clock from the Run's board rate against the host, written after
    card attach). The board-clock verdict supersedes the converted one when both exist.
    Nothing here reaches an estimate.
    """

    converted: dict = {}
    run_manifest_ref = ((extraction.get("manifest") or {}).get("source") or {}).get("run_manifest_ref")
    root = extraction.get("root")
    if isinstance(run_manifest_ref, str) and run_manifest_ref and root is not None:
        try:
            run_manifest = json.loads((Path(root) / run_manifest_ref).read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            run_manifest = {}
        block = run_manifest.get("display_rates") if isinstance(run_manifest, dict) else None
        if isinstance(block, dict):
            converted = block
    # #880: the saved QC record keeps this block under ``operational_result`` (the older top-level
    # location is read as a fallback so a record that carries it there still reads).
    result = qc_record.get("operational_result") if isinstance(qc_record, dict) else None
    board = (result or {}).get("board_clock_display_rates") if isinstance(result, dict) else None
    if not isinstance(board, dict) and isinstance(qc_record, dict):
        board = qc_record.get("board_clock_display_rates")
    board = board if isinstance(board, dict) else {}
    declared = (converted.get("declared") or board.get("declared") or {})
    declared_rates = declared.get("rates_hz") if isinstance(declared, dict) else None
    rows = []
    converted_rows = converted.get("measured_by_condition") or {}
    board_rows = board.get("measured_by_condition") or {}
    for label in CONDITIONS:
        c_row = converted_rows.get(str(label)) if isinstance(converted_rows, dict) else None
        b_row = board_rows.get(str(label)) if isinstance(board_rows, dict) else None
        c_row = c_row if isinstance(c_row, dict) else {}
        b_row = b_row if isinstance(b_row, dict) else {}
        if not c_row and not b_row:
            continue
        measured_converted = _finite_or_none(c_row.get("run_mean_hz_converted"))
        measured_board = _finite_or_none(
            b_row.get("run_mean_hz_board", b_row.get("run_mean_hz"))
        )
        declared_hz = _finite_or_none((declared_rates or {}).get(str(label))) if isinstance(declared_rates, dict) else None
        best = measured_board if measured_board is not None else measured_converted
        rows.append({
            "condition_hz": int(label),
            "declared_hz": declared_hz,
            "measured_converted_hz": measured_converted,
            "measured_board_hz": measured_board,
            "deviation_hz": (
                None if best is None or declared_hz is None else best - declared_hz
            ),
            "verdict": str(b_row.get("verdict") or c_row.get("verdict") or "not_recorded"),
        })
    return {
        "status": "recorded" if rows else "not_recorded",
        "declared": declared if isinstance(declared, dict) else {},
        "rows": rows,
        # the QC record's block (lane L3) carries its verdict as ``status``; the Run manifest's
        # block (lane L2) as ``verdict``.
        "verdict": str(
            board.get("verdict") or board.get("status") or converted.get("verdict") or "not_recorded"
        ),
    }


def _slot_position(slot: str, slots: tuple[str, ...]) -> int:
    if slot not in slots:
        raise AnalysisError(
            "scientific_scope_invalid",
            f"Scientific analysis requires the exact {len(slots)} allocation slots",
        )
    return slots.index(slot)


def _time_by_epoch(root: Path, source_epochs: list[dict]) -> tuple[dict, dict]:
    timing_rows = _jsonl(root / "timing_evidence.v1.jsonl")
    epochs = sorted(source_epochs, key=lambda row: int(row["sequence_index"]))
    if (
        len(epochs) != 96
        or [int(row["sequence_index"]) for row in epochs] != list(range(96))
        or {int(row["condition_hz"]) for row in epochs} != set(CONDITIONS)
        or any(
            sum(int(row["condition_hz"]) == condition for row in epochs) != 24
            for condition in CONDITIONS
        )
        or len(timing_rows) != 96
    ):
        raise AnalysisError(
            "scientific_run_epoch_contract_invalid",
            "Every scientific Run requires the exact 96-epoch four-condition design",
        )
    timing_lookup = {
        int(row["sequence_index"]): row for row in timing_rows
    }
    if set(timing_lookup) != set(range(96)):
        raise AnalysisError(
            "scientific_timing_incomplete",
            "Recorded timing evidence does not cover every Run epoch",
        )
    eligible = []
    for epoch in epochs:
        sequence = int(epoch["sequence_index"])
        timing = timing_lookup[sequence]
        if int(timing["condition_hz"]) != int(epoch["condition_hz"]):
            raise AnalysisError(
                "scientific_timing_mismatch",
                "Timing and source condition identities disagree",
            )
        eligible.append(
            {
                "epoch_id": timing["epoch_identity"],
                "start": timing["retained_start_host_time"],
                "end": timing["retained_end_host_time"],
                "clock_domain": timing["clock_domain_identity"],
            }
        )
    try:
        centered = centered_elapsed_times(eligible)
    except (KeyError, TypeError, ValueError) as exc:
        raise AnalysisError(
            "scientific_timing_invalid",
            "Saved retained-host timing cannot construct the frozen covariate",
        ) from exc
    values = dict(
        zip(
            centered["included_epoch_identities"],
            centered["centered_minutes"],
            strict=True,
        )
    )
    return values, centered


def prepare_scientific_inputs(
    features: list[dict],
    *,
    sd_repaired_rows: str = SD_REPAIRED_ROWS_REPAIR,
    run_count: int | None = None,
) -> dict:
    """Verify and transform exactly ``run_count`` (default 24) explicitly identified Run features.

    ``sd_repaired_rows`` is ``"repair"`` for the main analysis (the default and the
    only mode the main results use). ``"drop"`` is the sensitivity recompute: every
    SD window holding a -repaired card row is also left out of the SD cell, and the
     floor is not applied (a sensitivity check, not an exclusion).
    """
    if sd_repaired_rows not in SD_REPAIRED_ROWS_MODES:
        raise AnalysisError(
            D100_MODE_ERROR,
            f"Unknown SD repaired-row mode {sd_repaired_rows!r}; expected one of {SD_REPAIRED_ROWS_MODES}",
        )
    d100_accounting: list[dict] = []
    try:
        run_count = validate_run_count(
            study_run_count() if run_count is None else run_count
        )
    except ValueError as exc:
        raise AnalysisError("scientific_scope_invalid", str(exc)) from exc
    planned_slots = expected_slots(run_count)
    if len(features) != run_count:
        raise AnalysisError(
            "scientific_scope_invalid",
            f"Scientific analysis requires exactly {run_count} accepted Runs",
        )
    ordered = sorted(
        features,
        key=lambda row: _slot_position(
            str(row["manifest"]["allocation_slot_ref"]), planned_slots
        ),
    )
    slots = tuple(
        str(row["manifest"]["allocation_slot_ref"]) for row in ordered
    )
    if slots != planned_slots:
        raise AnalysisError(
            "scientific_scope_invalid",
            "Scientific analysis requires each allocation slot exactly once",
        )

    canonical_registry = build_component_registry()
    components = canonical_registry["components"]
    component_ids = [row["component_id"] for row in components]
    observations = {component_id: [] for component_id in component_ids}
    run_cells = {
        component_id: np.full((run_count, 2, 4), np.nan, dtype="<f8")
        for component_id in component_ids
    }
    run_component_channels = {
        component_id: np.full((run_count, 2, 4, 16), np.nan, dtype="<f8")
        for component_id in component_ids
    }
    run_pipeline_cells = {
        pipeline: {
            component_id: np.full((run_count, 2, 4), np.nan, dtype="<f8")
            for component_id in component_ids
        }
        for pipeline in PIPELINES
    }
    # D-149: the per-channel Run-cell powers of every data form (the same retained epochs as
    # the whole-head cells), from which the Fp1/Fp2 region of each form is aggregated.
    run_pipeline_channels = {
        pipeline: {
            component_id: np.full((run_count, 2, 4, 16), np.nan, dtype="<f8")
            for component_id in component_ids
        }
        for pipeline in PIPELINES
    }
    run_psd = np.full((run_count, 2, 4, 16, 501), np.nan, dtype="<f8")
    run_psd_linear = np.full_like(run_psd, np.nan)
    run_psd_used_epoch_count = np.zeros((run_count, 2, 4), dtype="<i8")
    # supporting difference of differences needs the card's Run-mean
    # spectrum at the live fold positions for every data form.
    run_psd_linear_by_pipeline = {
        pipeline: np.full_like(run_psd, np.nan) for pipeline in PIPELINES
    }
    timing_evidence = []
    acquisition_qc_evidence = []
    ordered_authority = []
    frequencies = None
    heatmap_frequency_hz = np.arange(66, dtype="<f8")
    heatmap_linear_sum = np.zeros((2, 96, 66), dtype="<f8")
    heatmap_run_count = np.zeros((2, 96, 66), dtype="<i2")

    for run_position, feature in enumerate(ordered):
        root = Path(feature["path"])
        requested_manifest = feature.get("manifest") or {}
        verified = verify_ordinary_run_features(
            root,
            expected_run_id=requested_manifest.get("run_id"),
            expected_attempt_id=requested_manifest.get("attempt_id"),
            expected_config_id=(
                requested_manifest.get("feature_configuration") or {}
            ).get("id"),
        )
        root = verified.get("root", root)
        manifest = verified["manifest"]
        arrays = verified["arrays"]
        if (
            manifest.get("schema_version") != ORDINARY_RUN_FEATURE_SCHEMA
            or manifest.get("scientific_purpose")
            != feature["manifest"].get("scientific_purpose")
            or manifest.get("allocation_slot_ref") != planned_slots[run_position]
            or manifest.get("dimensions", {}).get("stream")
            != ["wireless", "sd"]
            or manifest.get("dimensions", {}).get("pipeline", [])[
                PRIMARY_PIPELINE_INDEX
            ]
            != PRIMARY_PIPELINE
            or manifest.get("dimensions", {}).get("condition_hz")
            != list(CONDITIONS)
            or manifest.get("dimensions", {}).get("component_id")
            != component_ids
        ):
            raise AnalysisError(
                "scientific_feature_authority_invalid",
                "Scientific inputs require the exact supported feature contract",
            )
        # F (pm256): every Run publication must be built at the current declared display rates
        # (the manifest's binding, else the one its saved registry carries).
        registry = _json(root / "component_control_registry.v1.json")
        declared_binding = manifest.get("declared_display_rates") or (
            registry.get("declared_display_rates") if isinstance(registry, dict) else None
        )
        if declared_binding != canonical_registry["declared_display_rates"]:
            current = canonical_registry["declared_display_rates"]
            raise AnalysisError(
                DIGEST_MISMATCH_REASON,
                DIGEST_MISMATCH_TEXT.format(
                    detail=(
                        f"Run {manifest.get('run_id')}: "
                        f"{(declared_binding or {}).get('record_digest', 'none recorded')}; "
                        f"current {current['record_digest']} ({current['status']})"
                    )
                ),
            )
        if registry != canonical_registry:
            raise AnalysisError(
                "scientific_component_registry_mismatch",
                "Run features do not share the frozen component registry",
            )
        source_epochs = feature.get("source_epochs")
        if not isinstance(source_epochs, list):
            raise AnalysisError(
                "scientific_epoch_authority_missing",
                "Verified source epoch authority is required",
            )
        # The features must have been built from the very extraction they are paired with:
        # same-config re-extraction keeps the extraction id, so the content digest decides.
        recorded_digest = (manifest.get("source_run_extraction") or {}).get("manifest_sha256")
        paired_root = (feature.get("source_extraction") or {}).get("root")
        if (
            not recorded_digest
            or paired_root is None
            or recorded_digest != extraction_manifest_digest(paired_root)
        ):
            raise AnalysisError(
                FEATURE_EXTRACTION_MISMATCH_ERROR,
                f'Run {manifest["run_id"]}: its Run features were not built from the extraction they are '
                "paired with (the extraction was re-made, or the features predate the extraction digest); "
                "re-run features",
            )
        time_lookup, centered = _time_by_epoch(root, source_epochs)
        timing_evidence.append(
            {"run_id": manifest["run_id"], **centered}
        )
        epochs = sorted(
            source_epochs, key=lambda row: int(row["sequence_index"])
        )
        # SD epochs lost to two or more consecutive corrupt card rows. The source
        # extraction must carry the corrupt-row listing, even when it is empty.
        extraction_manifest = (feature.get("source_extraction") or {}).get("manifest") or {}
        if not isinstance(extraction_manifest.get("sd_row_repairs"), dict):
            raise AnalysisError(
                D96_EVIDENCE_MISSING_ERROR,
                f'Run {manifest["run_id"]}: the source extraction has no sd_row_repairs block (D-96); '
                "re-extract the Run with the current extraction before analysis",
            )
        # the slices must have been placed from the marker send times (reporting only; no exclusion).
        d98_placement = require_host_placement(manifest["run_id"], extraction_manifest)
        sd_floor = sd_epoch_floor(epochs)
        if sd_repaired_rows == SD_REPAIRED_ROWS_DROP:
            # sensitivity: also drop every SD window holding a repaired card row.
            # The floor is not applied here; no Run is ever dropped.
            repaired_epochs = repaired_row_sd_epochs(epochs, extraction_manifest)
            d100_accounting.extend(drop_accounting(manifest["run_id"], epochs, repaired_epochs))
            sd_excluded = set(sd_floor["sd_not_evaluable_sequence_indices"]) | set(repaired_epochs)
        else:
            if not sd_floor["run_counts"]:
                raise AnalysisError(
                    FLOOR_NOT_MET_ERROR,
                    f'Run {manifest["run_id"]} loses more than '
                    f'{sd_floor["max_sd_epochs_lost_per_condition"]} of 24 SD epochs in a condition '
                    "to corrupt card rows; it does not count and its pair is re-recorded (D-96)",
                )
            sd_excluded = set(sd_floor["sd_not_evaluable_sequence_indices"])
        # B: the saved SD Run spectrum must leave out exactly the SD epochs calls
        # not evaluable (the ones the SD cell leaves out). Features that kept one in, or
        # left out a different one, are refused rather than mixed with the cell.
        # Compared condition by condition, not as one combined set.
        spectrum_excluded = sd_run_spectrum_excluded_by_condition(manifest)
        floor_excluded = {
            int(condition): sorted(
                int(v) for v in sd_floor["per_condition"][str(condition)]["lost_sequence_indices"]
            )
            for condition in CONDITIONS
        }
        if spectrum_excluded != floor_excluded:
            raise AnalysisError(
                SD_SPECTRUM_EXCLUSION_MISMATCH_ERROR,
                f'Run {manifest["run_id"]}: its SD Run spectrum leaves out SD epochs '
                f"{spectrum_excluded} (by condition) but D-96 calls {floor_excluded} "
                "not evaluable (D-96: B); re-run features with the current feature configuration",
            )
        # Retained epochs behind each saved Run-condition spectrum (scientific order SD, Wireless).
        run_psd_used_epoch_count[run_position, 0] = [
            PLANNED_EPOCHS_PER_CONDITION - len(floor_excluded[int(c)]) for c in CONDITIONS
        ]
        run_psd_used_epoch_count[run_position, 1] = PLANNED_EPOCHS_PER_CONDITION
        spectrum_record = (
            "recorded" if SD_RUN_SPECTRUM_EXCLUSION_KEY in manifest
            else "absent_pre_d96b_features_nothing_was_lost"
        )

        component_mask = arrays["component_availability_mask"][
            :, :, PRIMARY_PIPELINE_INDEX, :
        ].astype(bool)
        if not np.all(component_mask):
            raise AnalysisError(
                "scientific_component_input_incomplete",
                "All planned component observations must be complete",
            )
        component_db = np.asarray(
            arrays["component_whole_head_power_db"][
                :, :, PRIMARY_PIPELINE_INDEX, :
            ],
            dtype=float,
        )
        all_component_linear = np.asarray(
            arrays["component_target_power_uv2"], dtype=float
        )
        component_linear = np.asarray(
            all_component_linear[
                :, :, PRIMARY_PIPELINE_INDEX, :, :
            ],
            dtype=float,
        )
        if (
            not np.isfinite(component_db).all()
            or not np.isfinite(component_linear).all()
            or np.any(component_linear <= 0.0)
        ):
            raise AnalysisError(
                "scientific_component_input_invalid",
                "Component inputs must be complete, finite, and positive",
            )

        # Saved feature stream order is Wireless, SD. Scientific coding is
        # deliberately SD, Wireless.
        feature_stream_index = {"wireless": 0, "sd": 1}
        for component_index, component_id in enumerate(component_ids):
            for condition_index, condition in enumerate(CONDITIONS):
                indices = [
                    int(row["sequence_index"])
                    for row in epochs
                    if int(row["condition_hz"]) == condition
                ]
                all_indices = indices
                if len(indices) != 24:
                    raise AnalysisError(
                        "scientific_condition_count_invalid",
                        "Every condition requires exactly 24 retained epochs",
                    )
                for stream_index, stream in enumerate(STREAMS):
                    source_index = feature_stream_index[stream]
                    # an SD epoch that is not evaluable is out of the SD cell (23 of 24 at most).
                    indices = (
                        [i for i in all_indices if i not in sd_excluded]
                        if stream == "sd" else all_indices
                    )
                    if not indices:
                        # drop mode only (the floor keeps >= 23 in the main path)
                        # every SD window of this condition was dropped, so the cell stays NaN.
                        continue
                    linear = float(
                        np.mean(
                            component_linear[
                                indices, source_index, component_index, :
                            ]
                        )
                    )
                    run_cells[component_id][
                        run_position, stream_index, condition_index
                    ] = 10.0 * np.log10(linear)
                    run_component_channels[component_id][
                        run_position, stream_index, condition_index
                    ] = np.mean(
                        component_linear[
                            indices, source_index, component_index, :
                        ],
                        axis=0,
                    )
                    for pipeline_index, pipeline in enumerate(PIPELINES):
                        run_pipeline_channels[pipeline][component_id][
                            run_position, stream_index, condition_index
                        ] = np.mean(
                            all_component_linear[
                                indices, source_index, pipeline_index, component_index, :
                            ],
                            axis=0,
                        )
                        pipeline_linear = float(
                            np.mean(
                                all_component_linear[
                                    indices,
                                    source_index,
                                    pipeline_index,
                                    component_index,
                                    :,
                                ]
                            )
                        )
                        if np.isfinite(pipeline_linear) and pipeline_linear > 0.0:
                            run_pipeline_cells[pipeline][component_id][
                                run_position, stream_index, condition_index
                            ] = 10.0 * np.log10(pipeline_linear)
            for epoch in epochs:
                sequence = int(epoch["sequence_index"])
                condition = int(epoch["condition_hz"])
                epoch_id = f'{manifest["run_id"]}:epoch:{sequence:02d}'
                if epoch_id not in time_lookup:
                    raise AnalysisError(
                        "scientific_timing_identity_invalid",
                        "Timing evidence uses an unexpected epoch identity",
                    )
                for stream in STREAMS:
                    if stream == "sd" and sequence in sd_excluded:
                        continue
                    source_index = feature_stream_index[stream]
                    observations[component_id].append(
                        {
                            "schema_version": (
                                "experiment1_lmm_observation.v1"
                            ),
                            "run_id": manifest["run_id"],
                            "run_epoch_id": epoch_id,
                            "allocation_slot_ref": planned_slots[
                                run_position
                            ],
                            "sequence_index_design_metadata": sequence,
                            "stream": stream,
                            "condition_hz": condition,
                            "Power_dB": float(
                                component_db[
                                    sequence, source_index, component_index
                                ]
                            ),
                            "TimeWithinRun_centered_min": float(
                                time_lookup[epoch_id]
                            ),
                        }
                    )

        current_frequencies = np.asarray(arrays["frequency_hz"], dtype="<f8")
        if frequencies is None:
            frequencies = current_frequencies.copy()
        elif not np.array_equal(frequencies, current_frequencies):
            raise AnalysisError(
                "scientific_frequency_grid_mismatch",
                "Run features do not share the frozen frequency grid",
            )
        feature_stream_index = {"wireless": 0, "sd": 1}
        maximum_center = {"wireless": 62, "sd": 65}
        for stream_index, stream in enumerate(STREAMS):
            source_index = feature_stream_index[stream]
            source_psd = np.asarray(
                arrays["epoch_psd_uv2_per_hz"][
                    :, source_index, PRIMARY_PIPELINE_INDEX, :, :
                ],
                dtype=float,
            )
            source_mask = arrays["epoch_psd_availability_mask"][
                :, source_index, PRIMARY_PIPELINE_INDEX, :
            ].astype(bool)
            for frequency_index, center_hz in enumerate(heatmap_frequency_hz):
                if center_hz > maximum_center[stream]:
                    continue
                lower = max(0.0, float(center_hz) - 0.5)
                upper = float(center_hz) + 0.5
                selected_bins = (
                    (current_frequencies >= lower)
                    & (current_frequencies < upper)
                )
                if not np.any(selected_bins):
                    continue
                available = np.all(source_mask[:, selected_bins], axis=1)
                if not np.any(available):
                    continue
                epoch_means = np.mean(
                    source_psd[:, :, selected_bins], axis=(1, 2)
                )
                usable = available & np.isfinite(epoch_means) & (epoch_means > 0)
                if stream == "sd" and sd_excluded:
                    # B follow-on: this Run's not-evaluable SD epoch is left out of
                    # its slot; the slot then averages the Runs that do have it.
                    usable[sorted(int(i) for i in sd_excluded if 0 <= int(i) < 96)] = False
                heatmap_linear_sum[stream_index, usable, frequency_index] += (
                    epoch_means[usable]
                )
                heatmap_run_count[stream_index, usable, frequency_index] += 1
        psd_mask = arrays["run_psd_availability_mask"][
            :, PRIMARY_PIPELINE_INDEX, :, :
        ].astype(bool)
        wireless_required = (
            (current_frequencies >= 1.0) & (current_frequencies <= 62.5)
        )
        sd_required = current_frequencies >= 1.0
        if not np.all(psd_mask[0][:, wireless_required]) or not np.all(
            psd_mask[1][:, sd_required]
        ):
            raise AnalysisError(
                "scientific_map_input_incomplete",
                "Broad maps require complete primary-pipeline Run spectra",
            )
        run_psd[run_position, 0] = arrays["run_psd_db"][
            1, PRIMARY_PIPELINE_INDEX
        ]
        run_psd[run_position, 1] = arrays["run_psd_db"][
            0, PRIMARY_PIPELINE_INDEX
        ]
        run_psd_linear[run_position, 0] = arrays[
            "run_psd_linear_uv2_per_hz"
        ][1, PRIMARY_PIPELINE_INDEX]
        run_psd_linear[run_position, 1] = arrays[
            "run_psd_linear_uv2_per_hz"
        ][0, PRIMARY_PIPELINE_INDEX]
        for pipeline_index, pipeline in enumerate(PIPELINES):
            run_psd_linear_by_pipeline[pipeline][run_position, 0] = arrays[
                "run_psd_linear_uv2_per_hz"
            ][1, pipeline_index]
            run_psd_linear_by_pipeline[pipeline][run_position, 1] = arrays[
                "run_psd_linear_uv2_per_hz"
            ][0, pipeline_index]
        if (
            not np.isfinite(
                run_psd[run_position, 0][:, :, sd_required]
            ).all()
            or not np.isfinite(
                run_psd[run_position, 1][:, :, wireless_required]
            ).all()
        ):
            raise AnalysisError(
                "scientific_map_input_invalid",
                "Broad-map values must be finite over the planned ranges",
            )
        authority = {
                "allocation_slot_ref": planned_slots[run_position],
                "run_id": manifest["run_id"],
                "run_feature_id": feature["run_feature_id"],
                "run_feature_schema": manifest["schema_version"],
                "component_registry_digest": manifest[
                    "component_registry_digest"
                ],
            }
        authority.update(
            {
                "attempt_id": manifest["attempt_id"],
                "feature_config_id": manifest["feature_configuration"]["id"],
                "source_extraction_id": manifest["source_run_extraction"][
                    "extraction_id"
                ],
            }
        )
        if feature.get("feature_manifest_ref") is not None:
            authority["feature_manifest_ref"] = str(
                feature["feature_manifest_ref"]
            )
        ordered_authority.append(authority)
        issue_path = root / "feature_issues.v1.jsonl"
        issue_rows = _jsonl(issue_path) if issue_path.is_file() else []
        # audit C4: reporting-only integrity/sync fields from the Run's saved QC record.
        run_qc_record = _run_qc_record(manifest, feature.get("source_extraction") or {})
        run_qc_fields = _run_qc_reporting_fields(run_qc_record, extraction_manifest)
        acquisition_qc_evidence.append({
            **run_qc_fields,
            "run_id": manifest["run_id"],
            # F (pm256): reporting only; the Run's measured headset rates against the declared ones.
            "display_rates": display_rate_evidence(
                feature.get("source_extraction") or {}, run_qc_record
            ),
            # PM ruling L2: the limit the Run was judged against (its QC row 16), reporting only.
            "display_rate_limit": judged_display_rate_limit(run_qc_record),
            "d98_placement": d98_placement,
            "sd_corrupt_row_repairs": list(
                (extraction_manifest.get("sd_row_repairs") or {}).get("repairs") or []
            ),
            # pm623: every live row repaired as a copy of a corrupt card row (reporting only).
            "live_corrupt_copy_repairs": list(
                (extraction_manifest.get("live_row_repairs") or {}).get("repairs") or []
            ),
            "sd_not_evaluable_sequence_indices": sd_floor["sd_not_evaluable_sequence_indices"],
            "sd_epoch_floor": sd_floor,
            # B: whether the features carry their SD Run-spectrum exclusion record. Absent
            # only reaches here when lists no loss for the Run (else the mismatch refuses).
            "sd_run_spectrum_exclusion_record": spectrum_record,
            "feature_issue_evidence": (
                "saved_feature_issue_log" if issue_path.is_file() else "unavailable"
            ),
            "feature_issue_codes": sorted({
                str(item.get("issue_code"))
                for item in issue_rows
                if item.get("issue_code")
            }),
            "rail_saturation_state": (
                "no_saved_rail_or_saturation_feature_issue"
                if not any(
                    "rail" in str(item.get("issue_code") or "").casefold()
                    or "satur" in str(item.get("issue_code") or "").casefold()
                    for item in issue_rows
                )
                else "saved_rail_or_saturation_feature_issue_present"
            ),
        })

    assert frequencies is not None
    heatmap_available = heatmap_run_count >= heatmap_minimum_contributing_runs(run_count)
    heatmap_linear = np.full((2, 96, 66), np.nan, dtype="<f8")
    heatmap_linear[heatmap_available] = (
        heatmap_linear_sum[heatmap_available]
        / heatmap_run_count[heatmap_available]
    )
    heatmap_db = np.full_like(heatmap_linear, np.nan)
    heatmap_db[heatmap_available] = 10.0 * np.log10(
        heatmap_linear[heatmap_available]
    )
    # each recording's contrast uses the controls screened on THAT
    # recording only (path-screened registry v2), column order SD, Wireless.
    path_registry = build_path_screened_control_registry()
    path_by_id = {row["component_id"]: row for row in path_registry["components"]}
    differences = {}
    for component in components:
        component_id = component["component_id"]
        active_index = CONDITIONS.index(component["active_condition_hz"])
        columns = []
        for stream_index, stream in enumerate(STREAMS):
            controls = path_by_id[component_id]["by_recording"][stream][
                "control_conditions_hz"
            ]
            if not controls:
                columns.append(np.full(run_count, np.nan, dtype="<f8"))
                continue
            control_indices = [CONDITIONS.index(value) for value in controls]
            columns.append(
                run_cells[component_id][:, stream_index, active_index]
                - np.mean(
                    run_cells[component_id][:, stream_index, control_indices],
                    axis=1,
                )
            )
        differences[component_id] = np.stack(columns, axis=1)
    require_one_allowance(acquisition_qc_evidence)
    extra = (
        {"d100_sd_drop_accounting": d100_accounting}
        if sd_repaired_rows == SD_REPAIRED_ROWS_DROP else {}
    )
    return {
        **extra,
        "run_count": run_count,
        "ordered_authority": ordered_authority,
        "component_registry": canonical_registry,
        "path_screened_control_registry": path_registry,
        "observations": observations,
        "run_component_cells_db": run_cells,
        "run_component_channels_linear": run_component_channels,
        "run_component_cells_by_pipeline_db": run_pipeline_cells,
        "run_component_channels_linear_by_pipeline": run_pipeline_channels,
        "run_differences_db": differences,
        "run_psd_db": run_psd,
        "run_psd_linear_uv2_per_hz": run_psd_linear,
        "run_psd_used_epoch_count": run_psd_used_epoch_count,
        "run_psd_linear_by_pipeline_uv2_per_hz": run_psd_linear_by_pipeline,
        "frequency_hz": frequencies,
        "epoch_frequency_heatmap_frequency_hz": heatmap_frequency_hz,
        "epoch_frequency_heatmap_db": heatmap_db,
        "epoch_frequency_heatmap_availability": heatmap_available.astype("u1"),
        "epoch_frequency_heatmap_run_count": heatmap_run_count.astype("<i2"),
        "timing_evidence": timing_evidence,
        "acquisition_qc_evidence": acquisition_qc_evidence,
    }
