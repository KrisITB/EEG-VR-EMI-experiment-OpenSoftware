"""Deterministic CSV projection of already-saved source values."""

from __future__ import annotations

import csv
import json
import math
from pathlib import Path
from typing import Iterable

import numpy as np

from .contracts import ResearchExportError


CONDITIONS = (72, 80, 90, 120)
STREAMS = ("wireless", "sd")  # saved run-feature array order
# analysis arrays (run_differences_db) use the scientific order, not the feature order.
ANALYSIS_STREAMS = ("sd", "wireless")
NOT_AVAILABLE = "not_available_in_saved_source"
PIPELINES = ("standard_clean",)  # no-notch variant deleted
TARGETS_HZ = (20.0, 35.0, 45.0)
WIDE_VALUE_COLUMNS = tuple(
    f"p_{stream}_{pipeline}_c{condition}_f{str(target).replace('.', 'p')}_db"
    for condition in CONDITIONS
    for stream in STREAMS
    for pipeline in PIPELINES
    for target in TARGETS_HZ
)
# B follow-on: the number of epochs each wide value averages (24, or 23 for an SD
# cell that left its not-evaluable epoch out); blank when the cell has no value.
WIDE_COUNT_COLUMNS = tuple(
    f"n_{stream}_{pipeline}_c{condition}_f{str(target).replace('.', 'p')}_epochs"
    for condition in CONDITIONS
    for stream in STREAMS
    for pipeline in PIPELINES
    for target in TARGETS_HZ
)

CORE_TABLE_HEADERS = {
    "run_inventory.csv": ["run_slot", "run_id", "allocation_slot_ref", "run_feature_id", "scientific_purpose", "provenance_key"],
    "run_sequence.csv": ["run_slot", "run_id", "sequence_index", "condition_hz", "permutation_index", "reversal_pair_id", "reversal_role", "status", "provenance_key"],
    "epoch_index.csv": ["run_slot", "run_id", "sequence_index", "condition_hz", "wireless_sample_count", "sd_sample_count", "wireless_status", "sd_status", "completeness_status", "provenance_key"],
    "epoch_qc.csv": ["run_slot", "run_id", "sequence_index", "extraction_qc_status", "issue_codes", "provenance_key"],
    "synchronization_summary.csv": ["run_slot", "run_id", "clock_domain_match", "primary_fit_status", "slope_seconds_per_sample", "intercept_seconds", "maximum_absolute_residual_seconds", "provenance_key"],
    "impedance_summary.csv": ["run_slot", "run_id", "channel", "pre_impedance_kohm", "post_impedance_kohm", "availability_status", "provenance_key"],
    "component_registry.csv": ["component_id", "harmonic", "condition_hz", "physical_frequency_hz", "expected_path_frequency_hz", "availability_status", "provenance_key"],
    "component_control_table.csv": ["component_id", "control_type", "control_value", "availability_status", "provenance_key"],
    "epoch_target_power_long.csv": ["run_slot", "run_id", "sequence_index", "condition_hz", "stream", "pipeline", "target_index", "target_hz", "power_db", "availability_status", "provenance_key"],
    "run_condition_cells_long.csv": ["run_slot", "run_id", "condition_hz", "stream", "pipeline", "target_hz", "power_db", "linear_power_uv2", "included_epoch_count", "planned_epoch_count", "excluded_epoch_count", "status", "provenance_key"],
    "run_component_effects_long.csv": ["run_slot", "run_id", "component_id", "stream", "effect_id", "effect_db", "availability_status", "provenance_key"],
    "lmm_observations_long.csv": ["component_id", "run_id", "run_epoch_id", "sequence_index", "condition_hz", "stream", "power_db", "time_within_run_centered_min", "planned_observation", "missing_observation", "provenance_key"],
    "run_level_wide.csv": ["run_slot", "run_id", "allocation_slot_ref", *WIDE_VALUE_COLUMNS, *WIDE_COUNT_COLUMNS, "provenance_key"],
    "missingness_long.csv": ["run_slot", "run_id", "sequence_index", "stream", "pipeline", "target_index", "available", "missingness_code", "provenance_key"],
    # pm256 (F): declared vs measured display rates, one row per Run x condition (board clock).
    "display_rates.csv": ["run_slot", "run_id", "condition_hz", "declared_hz", "measured_board_hz", "measured_converted_hz", "deviation_hz", "limit_hz", "limit_source", "status", "provenance_key"],
    "provenance_map.csv": ["provenance_key", "source_id", "source_provenance_model", "source_artifact_key", "source_file_sha256", "source_field_or_json_pointer", "source_array_and_index_range"],
}

STATISTICAL_TABLE_HEADERS = {
    "lmm_models.csv": ["component_id", "status", "converged", "reason_code", "optimizer_attempt_count", "provenance_key"],
    "lmm_coefficients.csv": ["component_id", "coefficient", "estimate", "standard_error", "statistic", "p_value", "availability_status", "provenance_key"],
    "planned_contrasts.csv": ["component_id", "stream", "contrast_id", "direction", "status", "estimate", "p_value", "provenance_key"],
    "holm_families.csv": ["family", "test_id", "raw_p_value", "adjusted_p_value", "rejected", "status", "provenance_key"],
    "repeated_measures_anova.csv": ["component_id", "stream", "effect", "statistic", "degrees_of_freedom_1", "degrees_of_freedom_2", "p_value", "status", "n_units", "analysis_basis", "provenance_key"],
    "wilcoxon_hodges_lehmann.csv": ["component_id", "stream", "n", "statistic", "p_value", "hodges_lehmann_pseudomedian_db", "confidence_interval_db", "status", "provenance_key"],
    "friedman.csv": ["component_id", "stream", "n_runs", "statistic", "degrees_of_freedom", "p_value", "status", "n_units", "analysis_basis", "provenance_key"],
    "leave_one_run_out.csv": ["component_id", "omitted_run_id", "stream", "estimate", "p_value", "status", "provenance_key"],
    "cluster_summary.csv": ["map_id", "cluster_index", "cluster_p_value", "familywise_significant", "mass", "size", "frequency_min_hz", "frequency_max_hz", "status", "provenance_key"],
    "cluster_membership_long.csv": ["map_id", "cluster_index", "node_index", "channel_index", "frequency_index", "electrode", "provenance_key"],
    "pointwise_fdr_summary.csv": ["map_id", "family_size", "q", "critical_p_value", "critical_rank", "rejection_count", "status", "provenance_key"],
    "pointwise_fdr_points_long.csv": ["map_id", "channel_index", "frequency_index", "adjusted_p_value", "rejected", "provenance_key"],
    "analysis_result_states.csv": ["state_path", "state_value", "provenance_key"],
}


def _json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def _df_part(row: dict, flat_key: str, index: int):
    """ANOVA degrees of freedom paired with the p value the row lists.

    The listed p is ``p_value`` when present, otherwise the Greenhouse-Geisser p; in the second
    case the df are the corrected (epsilon-scaled) pair, so ``f.sf(F, df1, df2) == p_value``.
    """

    if row.get(flat_key) is not None:
        return row[flat_key]
    if row.get("p_value") is None and row.get("p_value_greenhouse_geisser") is not None:
        pair = row.get("corrected_degrees_of_freedom")
    else:
        pair = row.get("degrees_of_freedom")
    if isinstance(pair, (list, tuple)) and len(pair) > index:
        return pair[index]
    return None


def _jsonl(path: Path) -> list[dict]:
    if not path.is_file():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def _slot(value: str) -> int:
    try:
        return int(str(value).rsplit("-", 1)[-1])
    except ValueError:
        return 0


def _source_by_kind(sources: list[dict], *kinds: str) -> list[dict]:
    return [source for source in sources if source["source_kind"] in kinds]


def provenance_key(source: dict, artifact: str) -> str:
    token = source["publication_id"].split(":", 1)[-1][:16]
    return f"prov-{source['source_kind']}-{token}-{artifact.replace('/', '-').replace('.', '-')}"


def provenance_row(source: dict, artifact: str, pointer: str = "", index: str = "") -> dict:
    item = next((row for row in source["inventory"].get("artifacts", []) if row.get("relative_path") == artifact), {})
    return {
        "provenance_key": provenance_key(source, artifact),
        "source_id": source["publication_id"],
        "source_provenance_model": source.get("provenance_model", "ordinary_explicit_sources"),
        "source_artifact_key": artifact,
        "source_file_sha256": item.get("byte_sha256", NOT_AVAILABLE),
        "source_field_or_json_pointer": pointer,
        "source_array_and_index_range": index,
    }


def _flatten(value, prefix=""):
    if isinstance(value, dict):
        for key in sorted(value):
            yield from _flatten(value[key], f"{prefix}/{key}")
    elif isinstance(value, list):
        for index, item in enumerate(value):
            yield from _flatten(item, f"{prefix}/{index}")
    else:
        yield prefix or "/", value


#: pm256 (F): the declared display-rate record as the analysis copies it into its inputs.
DECLARED_RATES_INPUT = "inputs/declared_display_rates.v1.json"


def _by_condition(block, label: int) -> dict:
    measured = (block or {}).get("measured_by_condition") if isinstance(block, dict) else None
    if not isinstance(measured, dict):
        return {}
    value = measured.get(str(label), measured.get(label))
    return value if isinstance(value, dict) else {}


def _number(value):
    try:
        number = float(value)
    except (TypeError, ValueError):
        return ""
    return number if math.isfinite(number) else ""


#: ``limit_source`` when the export's sources hold no judged-limit entry for the Run.
LIMIT_SOURCE_NOT_RECORDED = "not_recorded"


def _judged_limit_columns(judged: dict | None) -> dict:
    """PM ruling L2: ``limit_hz`` is the limit the Run was judged against (its QC row 16, the
    signed record's value, as the analysis saved it), never the declared record's limit;
    ``limit_source`` says where it came from, or why there is none (older evidence, a Run with
    no Main QC record)."""

    judged = judged if isinstance(judged, dict) else {}
    return {
        "limit_hz": _number(judged.get("value_hz")),
        "limit_source": str(judged.get("status") or LIMIT_SOURCE_NOT_RECORDED),
    }


def display_rate_rows(
    run_slot, run_id: str, manifest: dict, declared_record: dict | None, pkey: str,
    judged_limit: dict | None = None,
) -> list[dict]:
    """pm256 (F): rows of ``display_rates.csv`` for one Run, from saved records only.

    ``manifest["display_rates"]`` is the Run's block (declared record identity and rates, the
    computer-clock Run means converted to the board clock); ``manifest["board_clock_display_rates"]``
    is the QC block written after the card attach (board clock, from the Run's board rate against the host, pm258). The
    deviation is the board-clock one when the card is attached (it supersedes the converted
    one), else the converted one. ``declared_record`` (the analysis-input copy of the record)
    supplies what the Run block does not (its status). The limit is ``judged_limit`` (the
    analysis's saved entry for the Run, PM ruling L2). Nothing else is computed."""

    block = manifest.get("display_rates") if isinstance(manifest, dict) else None
    if not isinstance(block, dict):
        return []
    declared = {**(declared_record or {}), **(block.get("declared") or {})}
    rates = declared.get("rates_hz") or {}
    board = manifest.get("board_clock_display_rates")
    rows = []
    for label in CONDITIONS:
        declared_hz = _number(rates.get(str(label), rates.get(label)))
        converted = _number(_by_condition(block, label).get("run_mean_hz_converted"))
        board_row = _by_condition(board, label)
        measured_board = _number(board_row.get("run_mean_hz_board", board_row.get("run_mean_hz")))
        measured = measured_board if measured_board != "" else converted
        rows.append({
            "run_slot": run_slot, "run_id": run_id, "condition_hz": label, "declared_hz": declared_hz,
            "measured_board_hz": measured_board, "measured_converted_hz": converted,
            "deviation_hz": measured - declared_hz if measured != "" and declared_hz != "" else "",
            **_judged_limit_columns(judged_limit), "status": declared.get("status") or "",
            "provenance_key": pkey,
        })
    return rows


#: pm256 (F) integration: the analysis's saved per-Run QC summary, which carries each Run's
#: display-rate evidence (``display_rates``: the Run manifest's converted rates and the QC
#: record's board-clock rates, read by the analysis from disk, lane L1).
ACQUISITION_QC_SUMMARY = "reporting_support/acquisition_qc_summary.v1.json"


def display_rate_rows_from_analysis(
    run_slot, run_id: str, evidence: dict, declared_record: dict | None, pkey: str,
    judged_limit: dict | None = None,
) -> list[dict]:
    """Rows of ``display_rates.csv`` for one Run from the analysis's saved QC summary.

    ``evidence`` is the Run's ``display_rates`` entry of ``acquisition_qc_summary.v1.json``
    (rows with ``condition_hz``, ``declared_hz``, ``measured_converted_hz``, ``measured_board_hz``,
    ``deviation_hz``). The status comes from the declared record the analysis copied into its
    inputs; the limit is ``judged_limit`` (the Run's ``display_rate_limit`` entry of the same
    summary: its QC row 16, PM ruling L2). Nothing is recomputed: the deviation is the analysis's own (board clock when
    the card is attached, else converted)."""

    if not isinstance(evidence, dict):
        return []
    declared = {**(declared_record or {}), **(evidence.get("declared") or {})}
    by_label = {
        int(row["condition_hz"]): row for row in evidence.get("rows") or []
        if isinstance(row, dict) and isinstance(row.get("condition_hz"), int) and row["condition_hz"] in CONDITIONS
    }
    if not by_label:
        return []
    rows = []
    for label in CONDITIONS:
        row = by_label.get(label) or {}
        rows.append({
            "run_slot": run_slot, "run_id": run_id, "condition_hz": label,
            "declared_hz": _number(row.get("declared_hz")),
            "measured_board_hz": _number(row.get("measured_board_hz")),
            "measured_converted_hz": _number(row.get("measured_converted_hz")),
            "deviation_hz": _number(row.get("deviation_hz")),
            **_judged_limit_columns(judged_limit), "status": declared.get("status") or "",
            "provenance_key": pkey,
        })
    return rows


def build_tables(sources: list[dict]) -> tuple[dict[str, list[dict]], dict[str, list[dict]]]:
    core = {name: [] for name in CORE_TABLE_HEADERS}
    stats = {name: [] for name in STATISTICAL_TABLE_HEADERS}
    provenance: dict[str, dict] = {}

    features = sorted(_source_by_kind(sources, "run_feature", "run_features"), key=lambda source: _slot(source["manifest"].get("allocation_slot_ref", "")))
    extractions = {source["manifest"].get("run_id"): source for source in _source_by_kind(sources, "run_extraction")}
    declared_record = None
    analysis_display_rates: dict[str, dict] = {}
    analysis_judged_limits: dict[str, dict] = {}
    analysis_display_pkey = ""
    for analysis_source in _source_by_kind(sources, "analysis")[:1]:
        aroot = analysis_source["root"]
        for candidate in (aroot / "outputs" / DECLARED_RATES_INPUT, aroot / DECLARED_RATES_INPUT):
            if candidate.is_file():
                declared_record = _json(candidate)
                break
        for prefix in ("outputs/", ""):
            summary_path = aroot / (prefix + ACQUISITION_QC_SUMMARY)
            if summary_path.is_file():
                summary = _json(summary_path)
                analysis_display_rates = {
                    str(run.get("run_id")): run.get("display_rates")
                    for run in summary.get("runs") or [] if isinstance(run, dict)
                }
                analysis_judged_limits = {
                    str(run.get("run_id")): run.get("display_rate_limit")
                    for run in summary.get("runs") or [] if isinstance(run, dict)
                }
                analysis_display_pkey = provenance_key(analysis_source, prefix + ACQUISITION_QC_SUMMARY)
                provenance[analysis_display_pkey] = provenance_row(analysis_source, prefix + ACQUISITION_QC_SUMMARY)
                break
    for feature in features:
        manifest, root = feature["manifest"], feature["root"]
        run_id = str(manifest.get("run_id"))
        run_slot = _slot(manifest.get("allocation_slot_ref", ""))
        pkey = provenance_key(feature, Path(feature["manifest_path"]).name)
        provenance[pkey] = provenance_row(feature, Path(feature["manifest_path"]).name)
        # A Run-feature manifest carrying the Run's own blocks is read first; otherwise the
        # analysis's saved per-Run summary (the run features do not copy the QC record).
        judged_limit = analysis_judged_limits.get(run_id)
        display_rows = display_rate_rows(run_slot, run_id, manifest, declared_record, pkey, judged_limit) or (
            display_rate_rows_from_analysis(
                run_slot, run_id, analysis_display_rates.get(run_id), declared_record, analysis_display_pkey,
                judged_limit,
            )
        )
        core["display_rates.csv"].extend(display_rows)
        core["run_inventory.csv"].append({
            "run_slot": run_slot, "run_id": run_id, "allocation_slot_ref": manifest.get("allocation_slot_ref"),
            "run_feature_id": feature["publication_id"],
            "scientific_purpose": feature["scientific_purpose"], "provenance_key": pkey,
        })
        timing = _jsonl(root / "timing_evidence.v1.jsonl")
        for row in timing:
            core["run_sequence.csv"].append({
                "run_slot": run_slot, "run_id": run_id, "sequence_index": row.get("sequence_index"),
                "condition_hz": row.get("condition_hz"), "permutation_index": "", "reversal_pair_id": "",
                "reversal_role": "", "status": "complete", "provenance_key": provenance_key(feature, "timing_evidence.v1.jsonl"),
            })
        for row in _jsonl(root / "run_cells.v1.jsonl"):
            core["run_condition_cells_long.csv"].append({
                "run_slot": run_slot, "run_id": run_id, **{key: row.get(key) for key in (
                    "condition_hz", "stream", "pipeline", "target_hz", "power_db", "linear_power_uv2", "included_epoch_count", "planned_epoch_count", "excluded_epoch_count", "status",
                )}, "provenance_key": provenance_key(feature, "run_cells.v1.jsonl"),
            })
        arrays = root / "arrays"
        power_path, mask_path, frequency_path = arrays / "whole_head_power_db.f64.npy", arrays / "primary_availability_mask.u8.npy", arrays / "frequency_hz.f64.npy"
        if power_path.is_file() and mask_path.is_file():
            power = np.load(power_path, allow_pickle=False, mmap_mode="r")
            mask = np.load(mask_path, allow_pickle=False, mmap_mode="r")
            target_hz = list(((manifest.get("dimensions") or {}).get("analysis_ready_export") or {}).get("target_hz") or [])
            conditions = {int(row.get("sequence_index")): int(row.get("condition_hz")) for row in timing}
            for epoch in range(power.shape[0]):
                for stream_index, stream in enumerate(STREAMS[: power.shape[1]]):
                    for target_index in range(power.shape[-1]):
                        available = bool(mask[epoch, stream_index, 0, target_index])
                        core["epoch_target_power_long.csv"].append({
                            "run_slot": run_slot, "run_id": run_id, "sequence_index": epoch,
                            "condition_hz": conditions.get(epoch, ""), "stream": stream, "pipeline": "standard_clean",
                            "target_index": target_index, "target_hz": target_hz[target_index] if target_index < len(target_hz) else "",
                            "power_db": float(power[epoch, stream_index, 0, target_index]) if available else "",
                            "availability_status": "available" if available else "missing",
                            "provenance_key": provenance_key(feature, "arrays/whole_head_power_db.f64.npy"),
                        })
                        core["missingness_long.csv"].append({
                            "run_slot": run_slot, "run_id": run_id, "sequence_index": epoch, "stream": stream,
                            "pipeline": "standard_clean", "target_index": target_index, "available": available,
                            "missingness_code": "" if available else "saved_primary_unavailable",
                            "provenance_key": provenance_key(feature, "arrays/primary_availability_mask.u8.npy"),
                        })
        extraction = extractions.get(run_id)
        if extraction:
            eroot = extraction["root"]
            epkey = provenance_key(extraction, "epoch_index.v1.jsonl")
            epoch_rows = _jsonl(eroot / "epoch_index.v1.jsonl")
            sequence_by_index = {
                int(row["sequence_index"]): row for row in core["run_sequence.csv"]
                if row["run_id"] == run_id
            }
            for row in epoch_rows:
                core["epoch_index.csv"].append({
                    "run_slot": run_slot, "run_id": run_id, "sequence_index": row.get("sequence_index"), "condition_hz": row.get("condition_hz"),
                    "wireless_sample_count": (row.get("live") or {}).get("count"), "sd_sample_count": (row.get("sd") or {}).get("count"),
                    "wireless_status": (row.get("live") or {}).get("status"), "sd_status": (row.get("sd") or {}).get("status"),
                    "completeness_status": row.get("completeness_status"), "provenance_key": epkey,
                })
                sequence = sequence_by_index.get(int(row.get("sequence_index", -1)))
                if sequence:
                    sequence.update({
                        "permutation_index": row.get("permutation_index"),
                        "reversal_pair_id": row.get("reversal_pair_id"),
                        "reversal_role": row.get("reversal_role"),
                        "status": row.get("completeness_status"),
                    })
            for row in _jsonl(eroot / "epoch_qc.v1.jsonl"):
                core["epoch_qc.csv"].append({
                    "run_slot": run_slot, "run_id": run_id, "sequence_index": row.get("sequence_index"),
                    "extraction_qc_status": row.get("extraction_qc_status"), "issue_codes": "|".join(row.get("issue_codes") or []),
                    "provenance_key": provenance_key(extraction, "epoch_qc.v1.jsonl"),
                })
            alignment_path = eroot / "alignment_summary.v1.json"
            if alignment_path.is_file():
                row, fit = _json(alignment_path), _json(alignment_path).get("primary_fit") or {}
                residual = fit.get("residual_diagnostics") or {}
                core["synchronization_summary.csv"].append({
                    "run_slot": run_slot, "run_id": run_id, "clock_domain_match": row.get("clock_domain_match"),
                    "primary_fit_status": fit.get("primary_status"), "slope_seconds_per_sample": fit.get("slope"),
                    "intercept_seconds": fit.get("intercept"), "maximum_absolute_residual_seconds": residual.get("maximum_absolute_residual_seconds"),
                    "provenance_key": provenance_key(extraction, "alignment_summary.v1.json"),
                })

    analyses = _source_by_kind(sources, "analysis")
    if analyses:
        analysis, root = analyses[0], analyses[0]["root"]
        data_root = root / "outputs" if (root / "outputs").is_dir() else root
        prefix = "outputs/" if data_root != root else ""
        ordered_run_ids = [str(item.get("run_id") or "") for item in analysis["manifest"].get("ordered_run_features", [])]
        component_path = data_root / "inputs" / "component_control_registry.v1.json"
        if component_path.is_file():
            value = _json(component_path)
            components = value.get("components") or value.get("registry") or []
            if isinstance(components, dict):
                components = [{"component_id": key, **(item if isinstance(item, dict) else {"value": item})} for key, item in components.items()]
            for item in components:
                core["component_registry.csv"].append({
                    "component_id": item.get("component_id"), "harmonic": item.get("harmonic"), "condition_hz": item.get("active_condition_hz", item.get("condition_hz")),
                    "physical_frequency_hz": item.get("physical_frequency_hz"), "expected_path_frequency_hz": (item.get("transfer_prediction") or {}).get("expected_path_frequency_hz"),
                    "availability_status": "available", "provenance_key": provenance_key(analysis, "inputs/component_control_registry.v1.json"),
                })
                controls = item.get("controls") or {}
                if isinstance(controls, dict):
                    for key, control_value in sorted(controls.items()):
                        core["component_control_table.csv"].append({"component_id": item.get("component_id"), "control_type": key, "control_value": control_value, "availability_status": "available", "provenance_key": provenance_key(analysis, "inputs/component_control_registry.v1.json")})
                conditions = item.get("final_control_conditions_hz") or []
                weights = item.get("final_control_weights") or []
                for index, condition in enumerate(conditions):
                    if isinstance(weights, dict):
                        weight_available = str(condition) in weights or condition in weights
                        weight = weights.get(str(condition), weights.get(condition, NOT_AVAILABLE))
                    else:
                        weight_available = index < len(weights)
                        weight = weights[index] if weight_available else NOT_AVAILABLE
                    core["component_control_table.csv"].append({"component_id": item.get("component_id"), "control_type": f"final_control_condition_{index + 1}_hz", "control_value": condition, "availability_status": "available", "provenance_key": provenance_key(analysis, "inputs/component_control_registry.v1.json")})
                    core["component_control_table.csv"].append({"component_id": item.get("component_id"), "control_type": f"final_control_weight_{index + 1}", "control_value": weight, "availability_status": "available" if weight_available else NOT_AVAILABLE, "provenance_key": provenance_key(analysis, "inputs/component_control_registry.v1.json")})
        for component_dir in sorted((data_root / "components").glob("*")) if (data_root / "components").is_dir() else []:
            cid = component_dir.name
            mixed = component_dir / "mixedlm.v1.json"
            if mixed.is_file():
                row = _json(mixed)
                stats["lmm_models.csv"].append({"component_id": cid, "status": row.get("status"), "converged": row.get("converged"), "reason_code": row.get("reason_code"), "optimizer_attempt_count": row.get("optimizer_attempt_count"), "provenance_key": provenance_key(analysis, f"components/{cid}/mixedlm.v1.json")})
                params = row.get("coefficients") or row.get("fixed_effects") or {}
                for name, value in sorted(params.items()) if isinstance(params, dict) else []:
                    item = value if isinstance(value, dict) else {"estimate": value}
                    stats["lmm_coefficients.csv"].append({"component_id": cid, "coefficient": name, "estimate": item.get("estimate"), "standard_error": item.get("standard_error"), "statistic": item.get("statistic"), "p_value": item.get("p_value"), "availability_status": "available", "provenance_key": provenance_key(analysis, f"components/{cid}/mixedlm.v1.json")})
            contrasts = component_dir / "lmm_contrasts.v1.json"
            if contrasts.is_file():
                for stream, row in sorted(_json(contrasts).items()):
                    if isinstance(row, dict):
                        stats["planned_contrasts.csv"].append({"component_id": cid, "stream": stream, "contrast_id": row.get("contrast_id"), "direction": row.get("direction"), "status": row.get("status"), "estimate": row.get("estimate"), "p_value": row.get("p_value"), "provenance_key": provenance_key(analysis, f"components/{cid}/lmm_contrasts.v1.json")})
            for filename, table in (("wilcoxon_hl.v1.json", "wilcoxon_hodges_lehmann.csv"), ("friedman.v1.json", "friedman.csv")):
                path = component_dir / filename
                if path.is_file():
                    for stream, row in sorted(_json(path).items()):
                        if isinstance(row, dict):
                            output = {"component_id": cid, "stream": stream, "provenance_key": provenance_key(analysis, f"components/{cid}/{filename}")}
                            for key in STATISTICAL_TABLE_HEADERS[table]:
                                if key not in output:
                                    output[key] = row.get(key)
                            stats[table].append(output)
            anova = component_dir / "rm_anova_refresh.v1.json"
            if anova.is_file():
                for stream, value in sorted(_json(anova).items()):
                    if not isinstance(value, dict):
                        continue
                    for effect, row in sorted((value.get("effects") or {}).items()):
                        if isinstance(row, dict):
                            stats["repeated_measures_anova.csv"].append({"component_id": cid, "stream": stream, "effect": effect, "statistic": row.get("statistic", row.get("f_value")), "degrees_of_freedom_1": _df_part(row, "df1", 0), "degrees_of_freedom_2": _df_part(row, "df2", 1), "p_value": row.get("p_value", row.get("p_value_greenhouse_geisser")), "status": row.get("status", value.get("status")), "n_units": value.get("n_units"), "analysis_basis": value.get("analysis_basis"), "provenance_key": provenance_key(analysis, f"components/{cid}/rm_anova_refresh.v1.json")})
            loo = component_dir / "leave_one_run_out.v1.json"
            if loo.is_file():
                value = _json(loo)
                for omission in value.get("omissions") or []:
                    for stream, row in sorted((omission.get("contrasts") or {}).items()):
                        if isinstance(row, dict):
                            stats["leave_one_run_out.csv"].append({"component_id": cid, "omitted_run_id": omission.get("omitted_run_id"), "stream": stream, "estimate": row.get("estimate"), "p_value": row.get("p_value"), "status": row.get("status", value.get("status")), "provenance_key": provenance_key(analysis, f"components/{cid}/leave_one_run_out.v1.json")})
            observations = component_dir / "lmm_observations.v1.jsonl"
            for row in _jsonl(observations):
                core["lmm_observations_long.csv"].append({"component_id": cid, "run_id": row.get("run_id"), "run_epoch_id": row.get("run_epoch_id"), "sequence_index": row.get("sequence_index_design_metadata"), "condition_hz": row.get("condition_hz"), "stream": row.get("stream"), "power_db": row.get("Power_dB"), "time_within_run_centered_min": row.get("TimeWithinRun_centered_min"), "planned_observation": row.get("planned_observation"), "missing_observation": row.get("missing_observation"), "provenance_key": provenance_key(analysis, f"components/{cid}/lmm_observations.v1.jsonl")})
            differences = component_dir / "run_differences_db.f64.npy"
            if differences.is_file():
                values = np.load(differences, allow_pickle=False, mmap_mode="r")
                for run_index in range(values.shape[0]):
                    stream_count = values.shape[1] if values.ndim > 1 else 1
                    for stream_index in range(stream_count):
                        saved = values[run_index, stream_index] if values.ndim > 1 else values[run_index]
                        core["run_component_effects_long.csv"].append({
                            "run_slot": run_index + 1, "run_id": ordered_run_ids[run_index] if run_index < len(ordered_run_ids) else "", "component_id": cid,
                            "stream": ANALYSIS_STREAMS[stream_index] if stream_index < len(ANALYSIS_STREAMS) else str(stream_index),
                            "effect_id": "saved_run_difference_db",
                            "effect_db": float(saved) if np.isfinite(saved) else "",
                            "availability_status": "available" if np.isfinite(saved) else "missing",
                            "provenance_key": provenance_key(analysis, f"components/{cid}/run_differences_db.f64.npy"),
                        })
        maps_root = data_root / "maps"
        for map_dir in sorted(maps_root.glob("*")) if maps_root.is_dir() else []:
            cluster_path = map_dir / "cluster_result.v1.json"
            if cluster_path.is_file():
                value = _json(cluster_path)
                for cluster in value.get("clusters") or []:
                    frequency_range = cluster.get("frequency_range_hz") or [None, None]
                    stats["cluster_summary.csv"].append({"map_id": value.get("map_id", map_dir.name), "cluster_index": cluster.get("cluster_index"), "cluster_p_value": cluster.get("cluster_p_value"), "familywise_significant": cluster.get("familywise_significant"), "mass": cluster.get("mass"), "size": cluster.get("size"), "frequency_min_hz": frequency_range[0], "frequency_max_hz": frequency_range[-1], "status": value.get("status"), "provenance_key": provenance_key(analysis, f"maps/{map_dir.name}/cluster_result.v1.json")})
                    nodes, channels, frequencies, electrodes = cluster.get("node_indices") or [], cluster.get("channel_indices") or [], cluster.get("frequency_indices") or [], cluster.get("electrodes") or []
                    for index, node in enumerate(nodes):
                        stats["cluster_membership_long.csv"].append({"map_id": value.get("map_id", map_dir.name), "cluster_index": cluster.get("cluster_index"), "node_index": node, "channel_index": channels[index] if index < len(channels) else "", "frequency_index": frequencies[index] if index < len(frequencies) else "", "electrode": electrodes[index] if index < len(electrodes) else "", "provenance_key": provenance_key(analysis, f"maps/{map_dir.name}/cluster_result.v1.json")})
            fdr_path = map_dir / "pointwise_fdr_result.v1.json"
            if fdr_path.is_file():
                value = _json(fdr_path)
                stats["pointwise_fdr_summary.csv"].append({"map_id": value.get("map_id", map_dir.name), "family_size": value.get("family_size"), "q": value.get("q"), "critical_p_value": value.get("critical_p_value"), "critical_rank": value.get("critical_rank"), "rejection_count": value.get("rejection_count"), "status": value.get("status"), "provenance_key": provenance_key(analysis, f"maps/{map_dir.name}/pointwise_fdr_result.v1.json")})
                adjusted, rejected = map_dir / "arrays" / "fdr_adjusted_p_values.npy", map_dir / "arrays" / "fdr_rejected.npy"
                if adjusted.is_file() and rejected.is_file():
                    av, rv = np.load(adjusted, allow_pickle=False, mmap_mode="r"), np.load(rejected, allow_pickle=False, mmap_mode="r")
                    for index in np.ndindex(av.shape):
                        stats["pointwise_fdr_points_long.csv"].append({"map_id": value.get("map_id", map_dir.name), "channel_index": index[0] if len(index) > 1 else "", "frequency_index": index[-1], "adjusted_p_value": float(av[index]), "rejected": bool(rv[index]), "provenance_key": provenance_key(analysis, f"maps/{map_dir.name}/arrays/fdr_adjusted_p_values.npy")})
        states_path = data_root / "result_states.v2.json"
        if states_path.is_file():
            for pointer, value in _flatten(_json(states_path)):
                stats["analysis_result_states.csv"].append({"state_path": pointer, "state_value": value, "provenance_key": provenance_key(analysis, "result_states.v2.json")})
        elif isinstance(analysis["manifest"].get("result_states"), dict):
            artifact = Path(analysis["manifest_path"]).name
            for pointer, value in _flatten(analysis["manifest"]["result_states"], "/result_states"):
                stats["analysis_result_states.csv"].append({"state_path": pointer, "state_value": value, "provenance_key": provenance_key(analysis, artifact)})

    for acquisition in _source_by_kind(sources, "acquisition_core"):
        manifest = acquisition["manifest"]
        run_id = str(manifest.get("run_id") or "")
        slot_value = str(manifest.get("allocation_slot_ref") or manifest.get("run_slot") or "")
        run_slot = _slot(slot_value)
        impedance = acquisition.get("artifact_root", acquisition["root"]) / "impedance_baselines.csv"
        if impedance.is_file():
            with impedance.open("r", encoding="utf-8", newline="") as handle:
                for row in csv.DictReader(handle):
                    core["impedance_summary.csv"].append({
                        "run_slot": run_slot, "run_id": run_id, "channel": row.get("channel"),
                        "pre_impedance_kohm": row.get("pre_z_kohm"), "post_impedance_kohm": row.get("post_z_kohm"),
                        "availability_status": "available" if row.get("pre_z_kohm") and row.get("post_z_kohm") else "missing",
                        "provenance_key": provenance_key(acquisition, "impedance_baselines.csv"),
                    })

    # Deterministic wide pivot from exact saved run cells; no aggregation occurs.
    cells_by_run: dict[tuple[int, str], list[dict]] = {}
    for row in core["run_condition_cells_long.csv"]:
        cells_by_run.setdefault((row["run_slot"], row["run_id"]), []).append(row)
    for key, cells in sorted(cells_by_run.items()):
        output = {"run_slot": key[0], "run_id": key[1], "allocation_slot_ref": f"experiment1.v1-run-{key[0]:02d}", "provenance_key": cells[0]["provenance_key"]}
        complete_cells = [
            row for row in cells
            if row.get("condition_hz") is not None
            and str(row.get("stream")) in STREAMS
            and row.get("pipeline") is not None
            and row.get("target_hz") is not None
            and int(row["condition_hz"]) in CONDITIONS
        ]
        for row in sorted(complete_cells, key=lambda item: (CONDITIONS.index(int(item["condition_hz"])), STREAMS.index(str(item["stream"])), str(item["pipeline"]), float(item["target_hz"]))):
            name = f"p_{row['stream']}_{row['pipeline']}_c{int(row['condition_hz'])}_f{str(row['target_hz']).replace('.', 'p')}_db"
            output[name] = row["power_db"]
            # A value's epoch count (24, or 23 for a SD cell); blank without a value.
            count_name = f"n_{row['stream']}_{row['pipeline']}_c{int(row['condition_hz'])}_f{str(row['target_hz']).replace('.', 'p')}_epochs"
            output[count_name] = row.get("included_epoch_count") if row.get("power_db") is not None else None
        core["run_level_wide.csv"].append(output)
    for source in sources:
        for artifact in source["inventory"].get("artifacts", []):
            key = provenance_key(source, artifact.get("relative_path", ""))
            provenance.setdefault(key, provenance_row(source, artifact.get("relative_path", "")))
    core["provenance_map.csv"] = sorted(provenance.values(), key=lambda row: row["provenance_key"])
    return core, stats


def _cell(value) -> str:
    if value is None:
        return ""
    if isinstance(value, (float, np.floating)):
        if not math.isfinite(float(value)):
            return ""
        return repr(float(value))
    if isinstance(value, bool):
        return "1" if value else "0"
    if isinstance(value, (dict, list, tuple)):
        return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    text = str(value)
    if text in {"NaN", "Infinity", "-Infinity"}:
        return ""
    return text


def write_csv(path: Path, headers: list[str], rows: Iterable[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=headers, extrasaction="ignore", lineterminator="\n")
        writer.writeheader()
        for row in rows:
            writer.writerow({key: _cell(row.get(key)) for key in headers})


def write_all_tables(staging: Path, core: dict[str, list[dict]], stats: dict[str, list[dict]]) -> dict[str, int]:
    counts = {}
    for name, headers in CORE_TABLE_HEADERS.items():
        rows = core[name]
        write_csv(staging / "analysis_ready" / name, headers, rows)
        counts[f"analysis_ready/{name}"] = len(rows)
    for name, headers in STATISTICAL_TABLE_HEADERS.items():
        rows = stats[name]
        write_csv(staging / "statistical_results" / name, headers, rows)
        counts[f"statistical_results/{name}"] = len(rows)
    return counts
