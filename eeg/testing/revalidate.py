"""Re-validate an EXISTING synthetic campaign workspace against a chosen analysis.

Read-only with respect to the campaign and the analysis: no Run is re-collected,
no stage is re-run, nothing in the workspace is modified.  The expectation
policy (``eeg.testing.expectations``) compares the analysis's saved outputs with
the emulator's ground truth; this module only gathers the campaign's records and
writes its own report to a new file.  By default that file goes OUTSIDE the
workspace, to ``revalidation_reports/`` in the current working directory (or, if
the current directory is inside the workspace, next to the workspace); ``output``
overrides this.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

from eeg.acquisition.io import atomic_write_json
from eeg.reports.ordinary import list_ordinary_reports

from .expectations import validate_synthetic_campaign

REVALIDATION_SCHEMA = "synthetic_revalidation_report.v1"
STATE_FILENAME = "campaign_state.v1.json"


class RevalidationError(RuntimeError):
    pass


def _rebase(value, old: str, new: str):
    """Point absolute paths recorded at campaign time at the workspace's present location."""

    if isinstance(value, str):
        return new + value[len(old):] if value.startswith(old) else value
    if isinstance(value, list):
        return [_rebase(item, old, new) for item in value]
    if isinstance(value, dict):
        return {key: _rebase(item, old, new) for key, item in value.items()}
    return value


def default_output_path(workspace: Path, analysis_id: str) -> Path:
    """A new file outside the workspace: ``<cwd>/revalidation_reports/…``."""

    base = Path.cwd().resolve()
    workspace = Path(workspace).resolve()
    if base == workspace or workspace in base.parents:
        base = workspace.parent
    return (
        base
        / "revalidation_reports"
        / f"{workspace.name}.{analysis_id}.synthetic_revalidation_report.v1.json"
    )


def revalidate_workspace(
    workspace: str | Path,
    analysis_id: str,
    *,
    output: str | Path | None = None,
) -> dict:
    workspace = Path(workspace).resolve()
    state_path = workspace / STATE_FILENAME
    if not state_path.is_file():
        raise RevalidationError(f"{state_path} not found: not a campaign workspace")
    state = json.loads(state_path.read_text(encoding="utf-8"))
    data_root = workspace / "data"
    recorded_root = str(state.get("data_root") or "")
    run_results = state.get("completed_run_results") or []
    if len(run_results) != 24:
        raise RevalidationError(
            f"workspace has {len(run_results)} completed Run results, expected 24"
        )
    if recorded_root:
        run_results = _rebase(run_results, recorded_root, str(data_root))
    analysis_path = data_root / "analyses" / "experiment1" / analysis_id
    manifest_path = analysis_path / "analysis_manifest.json"
    if not manifest_path.is_file():
        raise RevalidationError(f"analysis {analysis_id!r} not found under {analysis_path.parent}")
    analysis_manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    dataset_id = (analysis_manifest.get("experiment_dataset") or {}).get("dataset_id")
    if not dataset_id:
        raise RevalidationError("analysis manifest names no experiment dataset")
    experiment = {
        "dataset_id": dataset_id,
        "path": str(data_root / "derived" / "experiment1" / "datasets" / dataset_id),
    }
    reports = [
        row for row in list_ordinary_reports(data_root, analysis_id)
        if row.get("valid", row.get("verified", True)) is not False
        and row.get("status") != "invalid"
    ]
    report = (
        {"report_id": reports[-1]["report_id"], "path": reports[-1]["path"]}
        if reports else None
    )
    expectation = validate_synthetic_campaign(
        data_root=data_root,
        run_results=run_results,
        experiment=experiment,
        analysis={"analysis_id": analysis_id, "path": str(analysis_path)},
        report=report,
    )
    result = {
        "schema_version": REVALIDATION_SCHEMA,
        "workspace_id": state.get("workspace_id"),
        "workspace_path": str(workspace),
        "analysis_id": analysis_id,
        "dataset_id": dataset_id,
        "report_id": report["report_id"] if report else None,
        "revalidated_at": datetime.now(timezone.utc).isoformat(),
        "modifies_campaign_or_analysis": False,
        "status": expectation["status"],
        "failed_checks": expectation["failed_checks"],
        "expectation_report": expectation,
    }
    target = Path(output) if output is not None else default_output_path(workspace, analysis_id)
    target.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_json(target, result)
    result["report_path"] = str(target)
    return result


def format_check_table(result: dict) -> str:
    checks = result["expectation_report"]["checks"]
    width = max(len(row["check_id"]) for row in checks)
    lines = [
        f"workspace {result['workspace_id']}  analysis {result['analysis_id']}  "
        f"dataset {result['dataset_id']}  report {result['report_id']}",
        f"{'check':<{width}}  result",
        f"{'-' * width}  ------",
    ]
    lines += [f"{row['check_id']:<{width}}  {row['status'].upper()}" for row in checks]
    lines.append(f"OVERALL: {result['status'].upper()}")
    if result["failed_checks"]:
        lines.append("FAILED: " + ", ".join(result["failed_checks"]))
    lines.append(f"report written to {result.get('report_path')}")
    return "\n".join(lines)
