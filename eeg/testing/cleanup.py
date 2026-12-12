"""Sealed, exact-scope maintenance records for testing-workspace cleanup.

This module deliberately does not expose an arbitrary filesystem deletion helper.
It binds existing application-owned workspaces to compact closeouts and to an
exact cleanup plan that the testing service can execute one entry at a time.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable

from eeg.acquisition.io import atomic_write_json
from eeg.contracts.canonical_json import canonical_json_sha256, file_sha256

from .workspace import TestingWorkspaceError, TestingWorkspaceManager


TERMINAL_CLOSEOUT_STATUSES = {"cancelled", "failed", "interrupted", "paused"}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _identity_excerpt(value: object) -> object:
    """Retain publication identities while dropping arrays and artifact paths."""

    identity_suffixes = ("_id", "_digest")
    if isinstance(value, dict):
        selected = {}
        for key, child in value.items():
            if key.endswith(identity_suffixes) or key in {
                "outcome",
                "production_eligible",
                "run_number",
                "run_slot",
                "status",
            }:
                if isinstance(child, (str, int, float, bool)) or child is None:
                    selected[key] = child
            elif isinstance(child, dict):
                nested = _identity_excerpt(child)
                if nested:
                    selected[key] = nested
        return selected
    return None


def _failure_excerpt(failures: Iterable[dict]) -> list[dict]:
    values = []
    for row in failures:
        message = str(row.get("message") or "")
        lowered = message.lower()
        affected = {
            key: row[key]
            for key in ("failed_run", "completed_runs_preserved", "recorded_at")
            if key in row
        }
        if "component_whole_head_power_db" in message:
            affected["component"] = "component_whole_head_power_db"
        if "sequence_index': 71" in message or 'sequence_index": 71' in message:
            affected["epoch_index"] = 71
        if "run-01" in lowered and "run" not in affected:
            affected["run"] = 1
        values.append(
            {
                "failure_code": str(row.get("type") or "UnknownError"),
                "explanation": message[:2048],
                "explanation_truncated": len(message) > 2048,
                "affected_scope": affected,
            }
        )
    return values


def _closeout_paths(root: Path, workspace_id: str) -> tuple[Path, Path]:
    directory = root / workspace_id
    return directory / "closeout_manifest.v1.json", directory / "closeout_seal.v1.json"


def _workspace_seal_identities(workspace: Path) -> list[dict]:
    """Read only small, known seal documents; never copy their publications."""

    patterns = (
        "data/synthetic_sources/*/synthetic_source.v1.json",
        "data/synthetic_sources/*/synthetic_source_seal.v1.json",
        "data/acquisition/experiment1.v1/pipeline-test/run-*/attempts/*/"
        "acquisition_core/acquisition_core_seal.v1.json",
    )
    identities = []
    for pattern in patterns:
        for path in sorted(workspace.glob(pattern), key=lambda item: str(item)):
            try:
                value = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            identities.append(
                {
                    key: value[key]
                    for key in (
                        "schema_version",
                        "policy_id",
                        "synthetic_source_id",
                        "run_id",
                        "seal_id",
                        "seal_digest",
                    )
                    if value.get(key) is not None
                }
            )
    return identities


def create_workspace_closeout(
    manager: TestingWorkspaceManager,
    workspace_id: str,
    *,
    output_root: str | Path,
    git_commit: str,
    dependency_identities: dict,
    regression_coverage: list[str],
    created_at: str | None = None,
) -> dict:
    """Create a small, sealed historical record outside the deleted workspace."""

    state = manager.load(workspace_id)
    if state.get("status") not in TERMINAL_CLOSEOUT_STATUSES:
        raise TestingWorkspaceError(
            "Closeouts are limited to failed, paused, cancelled, or interrupted workspaces"
        )
    inspection = manager.inspect_cleanup_candidate(
        workspace_id, allow_legacy_authority=True
    )
    state_path = manager.path(workspace_id) / "campaign_state.v1.json"
    completed = list(state.get("completed_run_results") or [])
    result = state.get("result") or {}
    core = {
        "schema_version": "synthetic_workspace_closeout.v1",
        "created_at": created_at or _now(),
        "workspace": {
            "workspace_id": workspace_id,
            "purpose": state.get("purpose"),
            "workflow_profile": state.get("workflow_profile"),
            "clock_mode": state.get("clock_mode"),
            "created_at": state.get("created_at"),
            "started_at": state.get("started_at"),
            "completed_at": state.get("completed_at"),
            "updated_at": state.get("updated_at"),
            "terminal_status": state.get("status"),
            "active_stage": state.get("active_stage"),
            "run_progress": state.get("run_progress"),
            "epoch_progress": state.get("epoch_progress"),
            "original_size_bytes": inspection["byte_count"],
            "planned_disposition": "delete_after_exact_plan_verification",
        },
        "policy_identities": {
            key: state.get(key)
            for key in (
                "expectation_policy_id",
                "expectation_policy_digest",
                "synthetic_authorization",
            )
            if state.get(key) is not None
        },
        "failures": _failure_excerpt(state.get("failures") or []),
        "qc_excerpt": {
            "run_progress": state.get("run_progress"),
            "epoch_progress": state.get("epoch_progress"),
            "analysis_progress": state.get("analysis_progress"),
            "report_progress": state.get("report_progress"),
            "failed_stage": state.get("failed_stage"),
            "stage_timings_s": state.get("stage_timings_s"),
            "expectation_status": result.get("expectation_status"),
            "reuse_verification": result.get("reuse_verification"),
        },
        "publication_identities": {
            "completed_run_count": len(completed),
            "first_completed_run": _identity_excerpt(completed[0]) if completed else None,
            "last_completed_run": _identity_excerpt(completed[-1]) if completed else None,
            "terminal_result": _identity_excerpt(result),
            "workspace_seals": _workspace_seal_identities(
                manager.path(workspace_id)
            ),
        },
        "provenance": {
            "git_commit": git_commit,
            "dependency_identities": dependency_identities,
            "campaign_state_sha256": file_sha256(state_path),
            "regression_coverage": sorted(set(regression_coverage)),
        },
        "content_policy": {
            "large_arrays_copied": False,
            "rendered_reports_copied": False,
            "sd_files_copied": False,
            "workspace_tree_copied": False,
        },
    }
    core["policy_identities"]["synthetic_signal_policy_ids"] = sorted(
        {
            str(row["synthetic_signal_policy_id"])
            for row in completed
            if row.get("synthetic_signal_policy_id")
        }
    )
    manifest = {
        **core,
        "closeout_id": canonical_json_sha256(core),
    }
    manifest_path, seal_path = _closeout_paths(Path(output_root), workspace_id)
    atomic_write_json(manifest_path, manifest, canonical=True)
    seal_core = {
        "schema_version": "synthetic_workspace_closeout_seal.v1",
        "closeout_id": manifest["closeout_id"],
        "workspace_id": workspace_id,
        "manifest_path": str(manifest_path.resolve(strict=False)),
        "manifest_sha256": file_sha256(manifest_path),
    }
    seal = {**seal_core, "seal_digest": canonical_json_sha256(seal_core)}
    atomic_write_json(seal_path, seal, canonical=True)
    return {"manifest": manifest, "seal": seal, "seal_path": str(seal_path)}


def verify_workspace_closeout(
    output_root: str | Path, workspace_id: str
) -> dict:
    manifest_path, seal_path = _closeout_paths(Path(output_root), workspace_id)
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        seal = json.loads(seal_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise TestingWorkspaceError("Workspace closeout is unreadable") from exc
    manifest_core = dict(manifest)
    closeout_id = manifest_core.pop("closeout_id", None)
    if closeout_id != canonical_json_sha256(manifest_core):
        raise TestingWorkspaceError("Workspace closeout identity is invalid")
    seal_core = dict(seal)
    seal_digest = seal_core.pop("seal_digest", None)
    if (
        seal_digest != canonical_json_sha256(seal_core)
        or seal.get("workspace_id") != workspace_id
        or seal.get("closeout_id") != closeout_id
        or seal.get("manifest_sha256") != file_sha256(manifest_path)
        or Path(seal.get("manifest_path", "")).resolve(strict=False)
        != manifest_path.resolve(strict=False)
    ):
        raise TestingWorkspaceError("Workspace closeout seal is invalid")
    return {"manifest": manifest, "seal": seal, "seal_path": str(seal_path)}


def create_cleanup_plan(
    manager: TestingWorkspaceManager,
    *,
    target_ids: list[str],
    retained_ids: list[str],
    closeout_root: str | Path,
    output_root: str | Path,
    golden_verification: dict,
    expected_reclaim_bytes: int,
    size_tolerance_bytes: int,
    created_at: str | None = None,
) -> dict:
    """Seal a dry run only when it covers the exact current workspace inventory."""

    targets = list(dict.fromkeys(target_ids))
    retained = list(dict.fromkeys(retained_ids))
    if len(targets) != len(target_ids) or set(targets) & set(retained):
        raise TestingWorkspaceError("Cleanup plan identities must be unique and disjoint")
    present = {str(row.get("workspace_id")) for row in manager.list()}
    if present != set(targets) | set(retained):
        raise TestingWorkspaceError("Cleanup plan does not match the exact workspace inventory")
    if golden_verification.get("status") != "pass":
        raise TestingWorkspaceError("Retained golden workspace verification did not pass")

    entries = []
    for workspace_id in targets:
        inspection = manager.inspect_cleanup_candidate(
            workspace_id, allow_legacy_authority=True
        )
        state = manager.load(workspace_id)
        closeout = None
        if state.get("status") in TERMINAL_CLOSEOUT_STATUSES:
            closeout = verify_workspace_closeout(closeout_root, workspace_id)["seal"]
        entries.append(
            {
                **inspection,
                "approved": True,
                "preservation_action": "clear_only_during_execution",
                "closeout": closeout,
            }
        )
    observed = sum(int(row["byte_count"]) for row in entries)
    if abs(observed - int(expected_reclaim_bytes)) > int(size_tolerance_bytes):
        raise TestingWorkspaceError(
            "Cleanup dry-run size is outside the authorized tolerance"
        )
    retained_inspections = [
        manager.inspect_cleanup_candidate(wid, allow_legacy_authority=True)
        for wid in retained
    ]
    core = {
        "schema_version": "synthetic_workspace_cleanup_plan.v1",
        "created_at": created_at or _now(),
        "workspace_root": str(manager.root),
        "production_data_root": str(manager.production_data_root),
        "target_ids": targets,
        "retained_ids": retained,
        "entries": entries,
        "retained_workspace_inspections": retained_inspections,
        "target_count": len(entries),
        "reclaim_bytes": observed,
        "authorized_reclaim_bytes": int(expected_reclaim_bytes),
        "size_tolerance_bytes": int(size_tolerance_bytes),
        "golden_verification": golden_verification,
        "preservation_mutated": False,
        "deletion_performed": False,
        "status": "approved_dry_run",
    }
    plan = {**core, "plan_id": canonical_json_sha256(core)}
    plan_dir = Path(output_root) / plan["plan_id"].split(":", 1)[-1]
    plan_path = plan_dir / "cleanup_plan.v1.json"
    seal_path = plan_dir / "cleanup_plan_seal.v1.json"
    atomic_write_json(plan_path, plan, canonical=True)
    seal_core = {
        "schema_version": "synthetic_workspace_cleanup_plan_seal.v1",
        "plan_id": plan["plan_id"],
        "plan_path": str(plan_path.resolve(strict=False)),
        "plan_sha256": file_sha256(plan_path),
    }
    seal = {**seal_core, "seal_digest": canonical_json_sha256(seal_core)}
    atomic_write_json(seal_path, seal, canonical=True)
    return {
        "plan": plan,
        "seal": seal,
        "plan_path": str(plan_path),
        "seal_path": str(seal_path),
    }


def verify_cleanup_plan(plan_path: str | Path, seal_path: str | Path) -> dict:
    plan_path = Path(plan_path)
    seal_path = Path(seal_path)
    try:
        plan = json.loads(plan_path.read_text(encoding="utf-8"))
        seal = json.loads(seal_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise TestingWorkspaceError("Cleanup plan is unreadable") from exc
    plan_core = dict(plan)
    plan_id = plan_core.pop("plan_id", None)
    seal_core = dict(seal)
    seal_digest = seal_core.pop("seal_digest", None)
    if (
        plan_id != canonical_json_sha256(plan_core)
        or seal_digest != canonical_json_sha256(seal_core)
        or seal.get("plan_id") != plan_id
        or seal.get("plan_sha256") != file_sha256(plan_path)
        or Path(seal.get("plan_path", "")).resolve(strict=False)
        != plan_path.resolve(strict=False)
        or plan.get("status") != "approved_dry_run"
        or plan.get("preservation_mutated") is not False
        or plan.get("deletion_performed") is not False
    ):
        raise TestingWorkspaceError("Cleanup plan seal is invalid")
    return plan
