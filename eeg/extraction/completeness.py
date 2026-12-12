"""Factual completeness summaries without scientific-policy decisions."""

from __future__ import annotations


def summarize(epochs: list[dict]) -> dict:
    by_condition = {}
    for rate in (72, 80, 90, 120):
        items = [row for row in epochs if row["condition_hz"] == rate]
        by_condition[str(rate)] = {
            "planned": len(items),
            "live_extracted": sum(row["live"]["count"] > 0 for row in items),
            "sd_extracted": sum(row["sd"]["count"] > 0 for row in items),
            "paired_extractable": sum(row["structural_extractability"] == "paired_extractable" for row in items),
        }
    paired = sum(row["structural_extractability"] == "paired_extractable" for row in epochs)
    return {
        "schema_version": "extraction_completeness_summary.v1",
        "planned_epochs": len(epochs),
        "live_extracted_epochs": sum(row["live"]["count"] > 0 for row in epochs),
        "sd_extracted_epochs": sum(row["sd"]["count"] > 0 for row in epochs),
        "paired_extractable_epochs": paired,
        "incomplete_epochs": sum(row["boundary_status"] in {"incomplete", "unidentified"} for row in epochs),
        "ambiguous_epochs": sum(row["boundary_status"] == "ambiguous" for row in epochs),
        "corrupt_epochs": sum(row["boundary_status"] == "corrupt" for row in epochs),
        "extraction_qc_failures": sum(row["extraction_qc_status"] == "fail" for row in epochs),
        "upstream_evidence_failures": sum(row["upstream_evidence_summary"]["failure_count"] > 0 for row in epochs),
        "issue_count": sum(len(row.get("issue_codes") or []) for row in epochs),
        "warning_count": sum(len(row.get("warning_codes") or []) for row in epochs),
        "structural_extractability": {
            status: sum(row["structural_extractability"] == status for row in epochs)
            for status in ("paired_extractable", "live_only_extractable", "sd_only_extractable", "not_extractable")
        },
        "per_condition": by_condition,
        "completeness_status": "complete_96_of_96" if paired == 96 else f"partial_{paired}_of_96",
        "confirmatory_eligibility": "unresolved_policy",
    }
