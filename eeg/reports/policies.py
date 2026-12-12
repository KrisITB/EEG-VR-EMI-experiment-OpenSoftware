"""Identities for the code-owned Experiment 1 scientific-report policy."""

from __future__ import annotations

from pathlib import Path

from eeg.contracts.canonical_json import canonical_json_sha256, file_sha256

from .contracts import ORDINARY_REPORT_POLICY_ID, ReportError
from .report_text import FOUR_TEST_SCOPE, SIX_FAMILY_SCOPE
from .scientific_report import scientific_report_policy


REPO_ROOT = Path(__file__).resolve().parents[2]
REPORT_SCHEMA_PATHS = (
    REPO_ROOT
    / "experiment_manifests"
    / "schemas"
    / "research_provenance"
    / "experiment1_report_manifest.v4.schema.json",
)
FORMAT_SET = ["html", "markdown", "tex", "json", "svg"]




def report_policy(
    report_policy_id: str = ORDINARY_REPORT_POLICY_ID,
    run_count: int | None = None,
    *,
    regional: bool = True,
    six_family: bool = False,
) -> dict:
    """The report policy, worded for ``run_count`` planned Runs (the study count when ``None``),
    for a regional (D-149, default) or older four-test saved analysis (F8), and for a current
    (default) or pre-D-178 six-family saved analysis (S-F6)."""

    if report_policy_id != ORDINARY_REPORT_POLICY_ID:
        raise ReportError("report_policy_invalid", "Unsupported report policy")
    from .decision_index import map_model_display_text
    from .formatting import singular_counts

    # R4: "1 Runs" -> "1 Run" in every policy sentence that interpolates the count.
    return map_model_display_text(
        scientific_report_policy(run_count, regional=regional, six_family=six_family), singular_counts
    )


def regional_from_trace(policy_trace: dict | None) -> bool:
    """False only when a report model's ``policy_trace`` names the four-test scope (F8)."""

    return (policy_trace or {}).get("confirmatory_scope") != FOUR_TEST_SCOPE


def six_family_from_trace(policy_trace: dict | None) -> bool:
    """True only when a report model's ``policy_trace`` names the pre-D-178 six-family scope (S-F6)."""

    return (policy_trace or {}).get("third_harmonic_scope") == SIX_FAMILY_SCOPE


def source_map(report_policy_id: str = ORDINARY_REPORT_POLICY_ID) -> dict:
    if report_policy_id != ORDINARY_REPORT_POLICY_ID:
        raise ReportError("source_map_invalid", "Unsupported report source map")
    return {"source_map_id": "experiment1_report_summary_source_sets.v4", "records": []}


def schema_digests() -> dict:
    return {
        path.relative_to(REPO_ROOT).as_posix(): file_sha256(path)
        for path in REPORT_SCHEMA_PATHS
    }


def renderer_source_digest() -> str:
    package = Path(__file__).resolve().parent
    sources = {
        path.name: file_sha256(path)
        for path in sorted(package.glob("*.py"))
        if path.name != "__pycache__"
    }
    return canonical_json_sha256(sources)


def policy_artifact_name(report_policy_id: str = ORDINARY_REPORT_POLICY_ID) -> str:
    if report_policy_id != ORDINARY_REPORT_POLICY_ID:
        raise ReportError("report_policy_invalid", "Unsupported report policy")
    return "eeg/reports/scientific_report.py"


__all__ = [
    "FORMAT_SET",
    "policy_artifact_name",
    "renderer_source_digest",
    "report_policy",
    "schema_digests",
    "source_map",
]
