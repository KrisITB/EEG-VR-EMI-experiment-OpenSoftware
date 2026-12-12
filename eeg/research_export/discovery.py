"""Read-only discovery of current ordinary export source sets."""

from __future__ import annotations

from pathlib import Path

from eeg.reports import ReportError
from eeg.reports.ordinary import get_ordinary_report, resolve_ordinary_analysis

from .contracts import EvidenceClass, ResearchExportError, block_d84_export


def discover_analysis_source_set(
    data_root: str | Path,
    analysis_id: str,
    *,
    report_id: str | None = None,
) -> dict:
    """Return explicit current ordinary IDs for operator transports."""

    root = Path(data_root).resolve(strict=False)
    if not analysis_id.startswith("analysis_"):
        raise ResearchExportError(
            "analysis_source_not_found",
            "Research export requires a current ordinary analysis identity",
        )
    try:
        authority = resolve_ordinary_analysis(root, analysis_id)
    except ReportError as exc:
        raise ResearchExportError("analysis_source_not_found", str(exc)) from exc
    manifest = authority["manifest"]
    purpose = str(manifest.get("purpose") or "")
    block_d84_export((authority.get("dataset") or {}).get("manifest", {}).get("source_type"))
    block_d84_export((manifest.get("source_metadata") or {}).get("source_type"))
    sources = [
        {
            "source_kind": "run",
            "run_id": row["run_id"],
            "attempt_id": row["attempt_id"],
            "scientific_purpose": purpose,
        }
        for row in manifest["accepted_inputs"]
    ]
    sources.extend(
        [
            {
                "source_kind": "dataset",
                "dataset_id": manifest["experiment_dataset"]["dataset_id"],
                "scientific_purpose": purpose,
            },
            {
                "source_kind": "analysis",
                "analysis_id": analysis_id,
                "scientific_purpose": purpose,
            },
        ]
    )
    if report_id:
        try:
            report = get_ordinary_report(root, report_id)
        except ReportError as exc:
            raise ResearchExportError("report_source_not_found", str(exc)) from exc
        if report.get("analysis_id") != analysis_id:
            raise ResearchExportError(
                "report_analysis_mismatch",
                "Optional report does not belong to the explicit analysis",
            )
        sources.append(
            {
                "source_kind": "report",
                "report_id": report_id,
                "scientific_purpose": purpose,
            }
        )
    return {
        "schema_version": "research_export_source_selection.v2",
        "provenance_model": "ordinary_explicit_ids",
        "analysis_id": analysis_id,
        "report_id": report_id,
        "evidence_class": EvidenceClass.MAIN_EXPERIMENT.value,
        "scientific_purpose": purpose,
        "source_count": len(sources),
        "sources": sources,
        "source_display": sources,
    }
