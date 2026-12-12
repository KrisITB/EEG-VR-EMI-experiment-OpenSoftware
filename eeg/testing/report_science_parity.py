"""Explicit v5-to-v6 synthetic-report scientific semantic comparison."""

from __future__ import annotations

import argparse
import json
import math
from pathlib import Path
from typing import Any


BASELINE_REF = "review/report-v5-investigator-20260818"
BASELINE_SNAPSHOT = "946a81a95a89231c51c5e564a0e197f0b1f0dc61"


def _numeric_leaves(value: Any, prefix: str = "") -> dict[str, int | float]:
    leaves: dict[str, int | float] = {}
    if isinstance(value, bool) or value is None:
        return leaves
    if isinstance(value, (int, float)):
        if isinstance(value, float) and not math.isfinite(value):
            return leaves
        leaves[prefix or "/"] = value
    elif isinstance(value, list):
        for index, item in enumerate(value):
            leaves.update(_numeric_leaves(item, f"{prefix}/{index}"))
    elif isinstance(value, dict):
        for key in sorted(value):
            leaves.update(_numeric_leaves(value[key], f"{prefix}/{key}"))
    return leaves


def _table(summary: dict, table_id: str) -> dict:
    for section_tables in (summary.get("tables") or {}).values():
        for table in section_tables or []:
            if table.get("table_id") == table_id:
                return table
    for table in summary.get("appendix_only_tables") or []:
        if table.get("table_id") == table_id:
            return table
    return {}


def _lmm_existing_projection(summary: dict) -> dict:
    table = _table(summary, "diagnostic-summary")
    rows = []
    for row in table.get("rows") or []:
        numeric = []
        for value in row[2:6]:
            try:
                numeric.append(float(value))
            except (TypeError, ValueError):
                numeric.append(None)
        rows.append({"component": row[0], "estimate_and_se": numeric})
    return {"rows": sorted(rows, key=lambda item: str(item["component"]))}


def _sorted_records(rows: Any, *keys: str) -> list[dict]:
    values = [dict(row) for row in (rows or []) if isinstance(row, dict)]
    return sorted(
        values,
        key=lambda row: tuple(str(row.get(key) or "") for key in keys),
    )


def scientific_projection(summary: dict) -> dict[str, Any]:
    """Return only pre-existing scientific values grouped by declared role."""

    return {
        "primary": {
            "key_results": _sorted_records(summary.get("key_results"), "hypothesis", "component", "active_hz"),
            "primary_contrasts": _sorted_records(summary.get("primary_contrasts"), "hypothesis", "component", "stream"),
        },
        "robustness": {
            "wilcoxon_hl_summaries": _sorted_records(summary.get("wilcoxon_hl_summaries"), "component", "stream"),
            "anova_summaries": _sorted_records(summary.get("anova_summaries"), "component", "effect"),
            "friedman_summaries": _sorted_records(summary.get("friedman_summaries"), "component", "stream"),
            "leave_one_run_out_summaries": _sorted_records(summary.get("leave_one_run_out_summaries"), "component", "stream"),
        },
        "supporting": {
            "mains_context": summary.get("mains_context") or {},
            "heatmap_display_bounds_db": summary.get("heatmap_display_bounds_db") or {},
        },
        "sensitivity": {
            # v5 exposed aggregate model diagnostics but not the v6 detailed
            # LMM estimate table. Detailed v6 LMM cells are therefore a new
            # presentation field, while these pre-existing counts remain exact.
            "diagnostics_summary": summary.get("diagnostics_summary") or {},
            "model_diagnostics": summary.get("model_diagnostics") or {},
        },
        "existing_maps": {
            "cluster_fdr_summaries": _sorted_records(summary.get("cluster_fdr_summaries"), "map"),
        },
    }


def compare_scientific_summaries(baseline: dict, current: dict) -> dict:
    baseline_projection = scientific_projection(baseline)
    current_projection = scientific_projection(current)
    labels = {
        "primary": "PRIMARY_NUMERIC_DRIFT",
        "robustness": "ROBUSTNESS_NUMERIC_DRIFT",
        "supporting": "SUPPORTING_NUMERIC_DRIFT",
        "sensitivity": "SENSITIVITY_NUMERIC_DRIFT",
        "existing_maps": "EXISTING_MAP_NUMERIC_DRIFT",
    }
    counts = {}
    mismatches = {}
    for category, label in labels.items():
        before = _numeric_leaves(baseline_projection[category])
        after = _numeric_leaves(current_projection[category])
        paths = sorted({*before, *after})
        changed = [
            path for path in paths
            if path not in before or path not in after or before[path] != after[path]
        ]
        counts[label] = len(changed)
        mismatches[category] = changed
    return {
        "schema_version": "experiment1_report_v5_scientific_semantic_comparison.v1",
        "baseline_ref": BASELINE_REF,
        "baseline_snapshot": BASELINE_SNAPSHOT,
        **counts,
        "PREEXISTING_SCIENTIFIC_VALUE_DRIFT": sum(counts.values()),
        "mismatch_paths": mismatches,
        "comparison_rule": "exact numeric equality; IDs, timestamps, hashes, prose, ordering metadata, and new reporting-support fields are outside this projection",
    }


def compare_files(baseline_path: Path, current_path: Path) -> dict:
    baseline = json.loads(baseline_path.read_text(encoding="utf-8"))
    current = json.loads(current_path.read_text(encoding="utf-8"))
    return compare_scientific_summaries(baseline, current)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("baseline", type=Path)
    parser.add_argument("current", type=Path)
    args = parser.parse_args(argv)
    result = compare_files(args.baseline, args.current)
    print(json.dumps(result, indent=2, sort_keys=True))
    return int(result["PREEXISTING_SCIENTIFIC_VALUE_DRIFT"] != 0)


if __name__ == "__main__":
    raise SystemExit(main())
