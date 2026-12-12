"""Bounded storage audit, cleanup planning, and Tier-4 capacity authority.

The functions in this module deliberately operate only on application-owned
testing workspaces.  Excluded roots are reported without being traversed, and
deletion is possible only from an exact, digest-bound plan.
"""

from __future__ import annotations

import errno
import json
import os
import shutil
import stat
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Iterable

from eeg.acquisition.io import atomic_write_json
from eeg.contracts.canonical_json import canonical_json_sha256, file_sha256
from eeg.release_validation import (
    ReleaseValidationError,
    load_active_validation_record,
    verify_release_validation_capsule,
)

from .workspace import TestingWorkspaceError, TestingWorkspaceManager


PROTECTED_WORKSPACE_IDS = frozenset(
    {"d24", "c-failures-all", "technical_validation_workflows"}
)
TERMINAL_STATUSES = frozenset({"complete", "failed", "cancelled", "interrupted", "paused", "blocked"})
ACTIVE_STATUSES = frozenset({"queued", "running", "stopping"})
LIFECYCLE_CLASSES = frozenset(
    {
        "ephemeral_test",
        "diagnostic_preserved",
        "release_candidate_active",
        "release_candidate_historical",
        "retained_authority",
        "expanded_validation_workspace",
    }
)
SAMPLE_BASELINE_24_RUNS = 1_105_920_000
# Capacity calibration only (ledger the proposal are quoted in
# docs/coordination/T290_TIER4_STORAGE_ESTIMATE_2026-11-12.md).
#
# What was measured, and where each number comes from:
# - Peak disk use of a complete 24-Run Tier 4 campaign: "about 8.7 GB", recorded in
#   ledger row for workspaces t4-p10-20261111b / t4-p12-20261111 and seen
#   again on t4-final-20261112b. The workspaces' data were deleted
#   after the gate and their manifests (.claude/worktrees/tier4-gate-20261111/
#   evidence/tier4_p12/data_manifest_sha256.txt) carry checksums, not sizes, so no
#   byte-exact peak survives. The recorded figure is therefore taken at its
#   largest reading: binary units, top of the rounding interval = 8.75 GiB.
# - Raw evidence plus the attached card-file copy, exact, from the same campaigns'
#   campaign_state.v1.json (completed_run_results[].finalization.raw_inventory
#   + attach_status) 4,467,408,941 bytes for 24 Runs on t4-final-20261112b
#   (.claude/worktrees/final-gate-20261111/local_review/synthetic-harness/) and
#   4,467,401,479 on t4-p12-20261111 = at most 186,142,040 bytes per Run.
# - Analysis outputs at rest, t4-p12-20261111 (evidence/tier4_p12/analyses, all
#   250 files of the manifest) 52,344,409 bytes.
# Extraction and feature sizes were not re-measured; they keep the figures
# measured from one complete ordinary PIPELINE_TEST Run.
OBSERVED_COMPLETE_CAMPAIGN_BYTES = 9_395_240_960  # 8.75 GiB, complete campaign peak
CURRENT_REPRESENTATIVE_RAW_BYTES = 186_142_040
CURRENT_REPRESENTATIVE_EXTRACTION_BYTES = 88_641_420
CURRENT_REPRESENTATIVE_FEATURE_BYTES = 80_707_539
CURRENT_DATASET_METADATA_ALLOWANCE_BYTES = 64 * 1024**2
# The measured peak already contains analysis, report and staging, so these are
# shares of it, not additions to it (the former 4 GiB + 4 GiB placeholders dated
# from when no complete campaign had been measured). Each is several times the
# 52 MB of analysis outputs measured at rest, and every stage check still adds
# the full 25% reserve on top.
CURRENT_ANALYSIS_REPORT_ALLOWANCE_BYTES = 256 * 1024**2
CURRENT_STAGING_ALLOWANCE_BYTES = 256 * 1024**2
# Per-Run share of the measured peak once the three final-stage shares are set
# aside, so that the model adds up to the measurement (366,302,549 bytes; it is
# not below the 186 MB of raw evidence measured per Run).
CURRENT_REPRESENTATIVE_RUN_WORKSPACE_BYTES = (
    OBSERVED_COMPLETE_CAMPAIGN_BYTES
    - CURRENT_DATASET_METADATA_ALLOWANCE_BYTES
    - CURRENT_ANALYSIS_REPORT_ALLOWANCE_BYTES
    - CURRENT_STAGING_ALLOWANCE_BYTES
) // 24
MINIMUM_SAFETY_MARGIN = 0.25


class StorageCapacityError(TestingWorkspaceError):
    """Raised before a large write when the storage budget cannot be met."""

    def __init__(self, check: dict) -> None:
        self.check = check
        super().__init__(
            "Storage capacity blocked before "
            f"{check['stage']}: required {check['total_required_free_bytes']} bytes, "
            f"available {check['available_bytes']} bytes "
            f"(shortfall {check['difference_bytes']} bytes)"
        )


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _state_reference_paths(repository_root: Path, workspace_id: str) -> list[str]:
    """Read only the small release-authority surface for workspace references."""

    migration = _verified_workspace_migration(repository_root, workspace_id)
    if migration is not None:
        return []
    authority_root = repository_root / "retained" / "software_readiness"
    if not authority_root.is_dir():
        return []
    references: list[str] = []
    for path in sorted(authority_root.glob("*.json"), key=lambda item: item.name):
        try:
            if workspace_id in path.read_text(encoding="utf-8"):
                references.append(path.relative_to(repository_root).as_posix())
        except OSError as exc:
            raise TestingWorkspaceError("Release authority reference check failed") from exc
    return references


def _verified_workspace_migration(
    repository_root: Path, workspace_id: str
) -> dict | None:
    """Return a checked compact-capsule retirement authorization, if present."""

    record_path = (
        repository_root
        / "retained"
        / "software_release_validation"
        / "active_validation_record.v1.json"
    )
    if not record_path.is_file():
        return None
    try:
        record = load_active_validation_record(record_path)
    except (OSError, ReleaseValidationError):
        return None
    for row in record.get("expanded_workspace_retirement") or []:
        if row.get("workspace_id") != workspace_id:
            continue
        if row.get("operator_reviewed") is not True or row.get("cleanup_authorized") is not True:
            return None
        capsule_relative = str(row.get("capsule") or "")
        capsule_path = repository_root / capsule_relative
        try:
            verification = verify_release_validation_capsule(
                capsule_path,
                repository_root=repository_root,
            )
        except (OSError, ReleaseValidationError):
            return None
        if verification.get("capsule_digest") != row.get("capsule_digest"):
            return None
        return {
            "record": record_path.relative_to(repository_root).as_posix(),
            "capsule": capsule_relative,
            "capsule_digest": verification["capsule_digest"],
        }
    return None


def _is_release_candidate(state: dict) -> bool:
    return bool(
        state.get("release_candidate_validation")
        or state.get("validation_scope")
        or (state.get("configuration") or {}).get("validation_scope")
    )


def workspace_lifecycle(
    state: dict, *, referenced: bool, workspace_migration: dict | None = None
) -> str:
    if referenced:
        return "retained_authority"
    if workspace_migration is not None:
        return "expanded_validation_workspace"
    if _is_release_candidate(state):
        if state.get("status") == "complete":
            return "release_candidate_historical"
        return "release_candidate_active"
    if state.get("preserved", True):
        return "diagnostic_preserved"
    return "ephemeral_test"


def _cleanup_disposition(
    state: dict,
    inspection: dict,
    references: list[str],
    *,
    workspace_migration: dict | None = None,
) -> tuple[str, str]:
    if references:
        return "retain_authoritative", "referenced by retained software authority"
    if inspection.get("main_experiment_evidence_count"):
        return "retain_authoritative", "contains Main Experiment evidence"
    if inspection.get("technical_validation_evidence_count"):
        return "retain_authoritative", "contains technical-validation evidence"
    if bool(state.get("production_eligibility")):
        return "retain_authoritative", "production eligibility is enabled"
    if state.get("formal_slot_effect") not in {None, "none"}:
        return "retain_authoritative", "formal-slot evidence is present"
    if state.get("purpose") != "PIPELINE_TEST":
        return "ambiguous_stop", "purpose is not PIPELINE_TEST"
    if state.get("status") in ACTIVE_STATUSES:
        return "retain_until_revalidation", "workspace is active"
    if state.get("status") not in TERMINAL_STATUSES:
        return "ambiguous_stop", "workspace status is not a recognized terminal state"
    if (
        _is_release_candidate(state)
        and state.get("status") == "complete"
        and workspace_migration is not None
    ):
        return (
            "cleanup_safe",
            "expanded validation workspace was reviewed and replaced by a verified compact capsule",
        )
    if _is_release_candidate(state) and state.get("status") == "complete":
        return "retain_historical_reference", "successful historical release candidate"
    if state.get("status") in {"failed", "cancelled", "interrupted", "blocked"}:
        return "cleanup_safe", "terminal synthetic failure was reviewed and requires a compact closeout"
    return "cleanup_safe", "unreferenced terminal synthetic test workspace"


def audit_workspace(
    manager: TestingWorkspaceManager,
    workspace_id: str,
    *,
    repository_root: str | Path,
) -> dict:
    state = manager.load(workspace_id)
    inspection = manager.inspect_cleanup_candidate(workspace_id, allow_legacy_authority=True)
    repository = Path(repository_root).resolve(strict=False)
    migration = _verified_workspace_migration(repository, workspace_id)
    references = _state_reference_paths(repository, workspace_id)
    disposition, reason = _cleanup_disposition(
        state,
        inspection,
        references,
        workspace_migration=migration,
    )
    lifecycle = workspace_lifecycle(
        state,
        referenced=bool(references),
        workspace_migration=migration,
    )
    return {
        "workspace_id": workspace_id,
        "workspace_path": inspection["workspace_path"],
        "profile": state.get("workflow_profile"),
        "purpose": state.get("purpose"),
        "status": state.get("status"),
        "creation_time": state.get("created_at"),
        "last_activity": state.get("updated_at"),
        "logical_bytes": inspection["byte_count"],
        "allocated_bytes": None,
        "completed_runs": int((state.get("run_progress") or {}).get("completed") or 0),
        "production_eligibility": bool(state.get("production_eligibility", False)),
        "formal_slot_effect": state.get("formal_slot_effect", "none"),
        "preservation_state": bool(state.get("preserved", True)),
        "lifecycle_class": lifecycle,
        "authority_status": inspection["authority_status"],
        "authority_reference_identities": references,
        "reference_count": len(references),
        "workspace_migration": migration,
        "cleanup_disposition": disposition,
        "cleanup_reason": reason,
        "cleanup_eligible": disposition == "cleanup_safe",
        "inspection": inspection,
    }


def _resolve_excluded_ids(manager: TestingWorkspaceManager, excluded_paths: Iterable[str | Path]) -> set[str]:
    excluded: set[str] = set(PROTECTED_WORKSPACE_IDS)
    for value in excluded_paths:
        candidate = Path(value)
        if not candidate.is_absolute():
            candidate = manager.root / candidate
        resolved = candidate.resolve(strict=False)
        if resolved == manager.root or manager.root not in resolved.parents:
            raise TestingWorkspaceError("Excluded storage-audit path must be a child of the workspace root")
        excluded.add(resolved.name.lower())
    return excluded


def estimate_tier4_storage(
    *,
    run_count: int = 24,
    epochs_per_run: int = 96,
    wireless_samples_per_epoch: int = 1_250,
    sd_samples_per_epoch: int = 2_500,
    channel_count: int = 16,
    dtype_bytes: int = 8,
    verified_reusable_bytes: int = 0,
    observed_complete_bytes: int | None = OBSERVED_COMPLETE_CAMPAIGN_BYTES,
    analysis_report_allowance_bytes: int = CURRENT_ANALYSIS_REPORT_ALLOWANCE_BYTES,
    staging_allowance_bytes: int = CURRENT_STAGING_ALLOWANCE_BYTES,
    dataset_metadata_allowance_bytes: int = CURRENT_DATASET_METADATA_ALLOWANCE_BYTES,
    safety_margin: float = MINIMUM_SAFETY_MARGIN,
) -> dict:
    if run_count <= 0 or epochs_per_run <= 0 or channel_count <= 0 or dtype_bytes <= 0:
        raise ValueError("Storage-estimator dimensions must be positive")
    if safety_margin < MINIMUM_SAFETY_MARGIN:
        raise ValueError("Tier 4 storage safety margin must be at least 25%")
    core_samples = (
        run_count
        * epochs_per_run
        * (wireless_samples_per_epoch + sd_samples_per_epoch)
        * channel_count
        * dtype_bytes
    )
    scale = run_count / 24
    measured_raw = int(CURRENT_REPRESENTATIVE_RAW_BYTES * run_count)
    measured_extraction = int(CURRENT_REPRESENTATIVE_EXTRACTION_BYTES * run_count)
    measured_features = int(CURRENT_REPRESENTATIVE_FEATURE_BYTES * run_count)
    measured_other = int(
        (
            CURRENT_REPRESENTATIVE_RUN_WORKSPACE_BYTES
            - CURRENT_REPRESENTATIVE_RAW_BYTES
            - CURRENT_REPRESENTATIVE_EXTRACTION_BYTES
            - CURRENT_REPRESENTATIVE_FEATURE_BYTES
        )
        * run_count
    )
    components = {
        "single_copy_core_samples": core_samples,
        "measured_raw_and_sd_evidence": measured_raw,
        "measured_other_per_run_evidence": measured_other,
        "run_and_experiment_extractions": (
            measured_extraction + int(dataset_metadata_allowance_bytes * scale)
        ),
        "features_analysis_permutation_cache": (
            measured_features + int(analysis_report_allowance_bytes * scale)
        ),
        "report_export_and_atomic_staging": int(staging_allowance_bytes * scale),
    }
    # single_copy_core_samples is retained as a sample-contract cross-check; it
    # is already represented inside the measured current-workspace components.
    modeled = (
        sum(value for key, value in components.items() if key != "single_copy_core_samples")
        - int(verified_reusable_bytes)
    )
    scaled_observed = (
        int(observed_complete_bytes * run_count / 24)
        if observed_complete_bytes is not None
        else 0
    )
    peak = max(modeled, scaled_observed, 0)
    reserve = int(peak * safety_margin)
    return {
        "schema_version": "tier4_storage_estimate.v2",
        "run_count": run_count,
        "epochs_per_run": epochs_per_run,
        "sample_contract": {
            "wireless_samples_per_epoch": wireless_samples_per_epoch,
            "sd_samples_per_epoch": sd_samples_per_epoch,
            "channel_count": channel_count,
            "dtype_bytes": dtype_bytes,
        },
        "workspace_retention_mode": "release_candidate_active",
        "current_architecture_calibration": {
            "measured_at": "2026-11-12",
            "representative_run_workspace_bytes": CURRENT_REPRESENTATIVE_RUN_WORKSPACE_BYTES,
            "representative_raw_bytes": CURRENT_REPRESENTATIVE_RAW_BYTES,
            "representative_extraction_bytes": CURRENT_REPRESENTATIVE_EXTRACTION_BYTES,
            "representative_feature_bytes": CURRENT_REPRESENTATIVE_FEATURE_BYTES,
            "projected_run_workspace_bytes": int(
                CURRENT_REPRESENTATIVE_RUN_WORKSPACE_BYTES * run_count
            ),
            "dataset_metadata_allowance_bytes": int(dataset_metadata_allowance_bytes * scale),
            "analysis_report_allowance_bytes": int(analysis_report_allowance_bytes * scale),
            "temporary_staging_allowance_bytes": int(staging_allowance_bytes * scale),
            "complete_current_report_measured": True,
        },
        "verified_reusable_bytes": int(verified_reusable_bytes),
        "components": components,
        "modeled_peak_additional_bytes": modeled,
        "observed_calibration_bytes": scaled_observed or None,
        "estimated_peak_additional_bytes": peak,
        "safety_margin_fraction": safety_margin,
        "required_safety_reserve_bytes": reserve,
        "total_required_free_bytes": peak + reserve,
    }


def _available_bytes(path: Path, provider: Callable[[Path], object]) -> int:
    usage = provider(path)
    if hasattr(usage, "free"):
        return int(usage.free)
    if isinstance(usage, dict) and "free" in usage:
        return int(usage["free"])
    if isinstance(usage, (tuple, list)) and len(usage) >= 3:
        return int(usage[2])
    return int(usage)


def capacity_check(
    path: str | Path,
    *,
    stage: str,
    estimated_additional_bytes: int,
    required_safety_reserve_bytes: int,
    disk_usage_provider: Callable[[Path], object] = shutil.disk_usage,
) -> dict:
    target = Path(path).resolve(strict=False)
    while not target.exists() and target != target.parent:
        target = target.parent
    available = _available_bytes(target, disk_usage_provider)
    total = int(estimated_additional_bytes) + int(required_safety_reserve_bytes)
    check = {
        "schema_version": "tier4_storage_capacity_check.v1",
        "stage": stage,
        "estimated_peak_additional_bytes": int(estimated_additional_bytes),
        "required_safety_reserve_bytes": int(required_safety_reserve_bytes),
        "total_required_free_bytes": total,
        "available_bytes": available,
        "difference_bytes": max(0, total - available),
        "status": "pass" if available >= total else "blocked_insufficient_storage",
    }
    if available < total:
        raise StorageCapacityError(check)
    return check


def stage_budget(estimate: dict, stage: str, *, remaining_runs: int = 0) -> tuple[int, int]:
    total = int(estimate["estimated_peak_additional_bytes"])
    reserve = int(estimate["required_safety_reserve_bytes"])
    calibration = estimate.get("current_architecture_calibration") or {}
    per_run = int(calibration.get("representative_run_workspace_bytes") or max(
        1, total // max(1, int(estimate["run_count"]))
    ))
    analysis_headroom = int(calibration.get("analysis_report_allowance_bytes") or 0)
    report_staging = int(calibration.get("temporary_staging_allowance_bytes") or 0)
    dataset_headroom = int(calibration.get("dataset_metadata_allowance_bytes") or 0)
    final_headroom = dataset_headroom + analysis_headroom + report_staging
    if stage == "campaign_start":
        return total, reserve
    if stage == "before_run":
        return min(total, per_run * max(1, remaining_runs) + final_headroom), reserve
    if stage in {"before_finalize_run", "before_run_extraction"}:
        return per_run, reserve
    if stage == "before_experiment_extraction":
        return max(1, dataset_headroom), reserve
    if stage in {"before_features", "before_analysis"}:
        return max(1, analysis_headroom + report_staging), reserve
    if stage == "before_report":
        return max(1, report_staging), reserve
    return per_run, reserve


def audit_storage(
    manager: TestingWorkspaceManager,
    *,
    repository_root: str | Path,
    excluded_paths: Iterable[str | Path] = (),
    disk_usage_provider: Callable[[Path], object] = shutil.disk_usage,
) -> dict:
    excluded = _resolve_excluded_ids(manager, excluded_paths)
    workspaces: list[dict] = []
    skipped: list[dict] = []
    if manager.root.exists():
        with os.scandir(manager._native_path(manager.root)) as entries:
            rows = sorted(entries, key=lambda item: item.name.lower())
        for entry in rows:
            name = entry.name.lower()
            try:
                info = entry.stat(follow_symlinks=False)
            except OSError as exc:
                raise TestingWorkspaceError("Workspace-root audit failed closed") from exc
            if name in excluded:
                skipped.append({"path": str(manager.root / entry.name), "reason": "protected_or_explicitly_excluded"})
                continue
            if name.startswith((".q", ".t", ".z")):
                skipped.append({"path": str(manager.root / entry.name), "reason": "unrelated_temporary_path_not_traversed"})
                continue
            if not stat.S_ISDIR(info.st_mode) or manager._is_reparse_stat(info):
                skipped.append({"path": str(manager.root / entry.name), "reason": "not_a_plain_workspace_directory"})
                continue
            state_path = manager.root / entry.name / "campaign_state.v1.json"
            if not state_path.is_file():
                skipped.append({"path": str(manager.root / entry.name), "reason": "not_a_testing_workspace"})
                continue
            try:
                workspaces.append(audit_workspace(manager, entry.name, repository_root=repository_root))
            except TestingWorkspaceError as exc:
                try:
                    state = manager.load(entry.name)
                except TestingWorkspaceError:
                    state = {}
                workspaces.append(
                    {
                        "workspace_id": entry.name,
                        "workspace_path": str(manager.root / entry.name),
                        "profile": state.get("workflow_profile"),
                        "purpose": state.get("purpose"),
                        "status": state.get("status"),
                        "creation_time": state.get("created_at"),
                        "last_activity": state.get("updated_at"),
                        "logical_bytes": 0,
                        "allocated_bytes": None,
                        "completed_runs": int((state.get("run_progress") or {}).get("completed") or 0),
                        "production_eligibility": bool(state.get("production_eligibility", False)),
                        "formal_slot_effect": state.get("formal_slot_effect"),
                        "preservation_state": bool(state.get("preserved", True)),
                        "lifecycle_class": "retained_authority",
                        "authority_reference_identities": [],
                        "reference_count": 0,
                        "cleanup_disposition": "ambiguous_stop",
                        "cleanup_reason": str(exc),
                        "cleanup_eligible": False,
                    }
                )
    estimate = estimate_tier4_storage()
    available = _available_bytes(manager.root if manager.root.exists() else manager.root.parent, disk_usage_provider)
    cleanup = sum(row["logical_bytes"] for row in workspaces if row["cleanup_eligible"])
    generated = sum(row["logical_bytes"] for row in workspaces)
    return {
        "schema_version": "testing_storage_audit.v1",
        "workspace_root": str(manager.root),
        "production_data_root": str(manager.production_data_root),
        "protected_paths_not_traversed": skipped,
        "workspaces": workspaces,
        "generated_test_storage_bytes": generated,
        "cleanup_eligible_storage_bytes": cleanup,
        "tier4_estimate": estimate,
        "current_free_bytes": available,
        "tier4_capacity_status": "pass" if available >= estimate["total_required_free_bytes"] else "blocked_insufficient_storage",
    }


def create_storage_cleanup_plan(
    audit: dict,
    *,
    output_path: str | Path,
    target_ids: Iterable[str],
    closeout_root: str | Path | None = None,
) -> dict:
    targets = list(dict.fromkeys(str(value) for value in target_ids))
    rows = {row["workspace_id"]: row for row in audit.get("workspaces", [])}
    if not targets or any(value not in rows for value in targets):
        raise TestingWorkspaceError("Cleanup plan contains an unknown workspace")
    entries = []
    for workspace_id in targets:
        row = rows[workspace_id]
        if not row.get("cleanup_eligible") or row.get("reference_count"):
            raise TestingWorkspaceError("Cleanup plan contains a retained or ambiguous workspace")
        closeout = None
        if row.get("status") in {"failed", "cancelled", "interrupted", "blocked"}:
            if closeout_root is None:
                raise TestingWorkspaceError("Terminal failure cleanup requires a compact closeout")
            from .cleanup import verify_workspace_closeout

            verified = verify_workspace_closeout(closeout_root, workspace_id)
            closeout = verified["seal"]
        entries.append(
            {
                **row,
                "classification": "cleanup_safe",
                "containment_check": "verified",
                "preservation_check": "clear_only_during_checked_execution",
                "reference_check": "unreferenced",
                "planned_action": "delete_exact_workspace",
                "expected_reclaimed_bytes": row["logical_bytes"],
                "closeout": closeout,
            }
        )
    core = {
        "schema_version": "testing_storage_cleanup_plan.v1",
        "created_at": _now(),
        "workspace_root": audit["workspace_root"],
        "production_data_root": audit["production_data_root"],
        "entries": entries,
        "protected_paths_not_traversed": audit.get("protected_paths_not_traversed", []),
        "expected_reclaimed_bytes": sum(row["logical_bytes"] for row in entries),
        "status": "approved_dry_run",
    }
    plan = {**core, "plan_id": canonical_json_sha256(core)}
    path = Path(output_path)
    atomic_write_json(path, plan, canonical=True)
    return plan


def verify_storage_cleanup_plan(path: str | Path) -> dict:
    plan_path = Path(path)
    try:
        plan = json.loads(plan_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise TestingWorkspaceError("Storage cleanup plan is unreadable") from exc
    core = dict(plan)
    identity = core.pop("plan_id", None)
    if identity != canonical_json_sha256(core) or plan.get("status") != "approved_dry_run":
        raise TestingWorkspaceError("Storage cleanup plan identity is invalid")
    return plan


def execute_storage_cleanup_plan(
    manager: TestingWorkspaceManager,
    *,
    repository_root: str | Path,
    plan_path: str | Path,
    output_path: str | Path,
) -> dict:
    plan = verify_storage_cleanup_plan(plan_path)
    if Path(plan["workspace_root"]).resolve(strict=False) != manager.root:
        raise TestingWorkspaceError("Storage cleanup plan belongs to another workspace root")
    transactions = []
    for expected in plan["entries"]:
        workspace_id = expected["workspace_id"]
        if manager.active_campaign_lock(workspace_id) is not None:
            raise TestingWorkspaceError("Active workspace cannot be cleaned")
        observed = audit_workspace(manager, workspace_id, repository_root=repository_root)
        stable = (
            "workspace_id", "workspace_path", "status", "logical_bytes", "reference_count",
            "cleanup_disposition", "authority_status", "purpose", "profile",
        )
        if any(observed.get(key) != expected.get(key) for key in stable):
            raise TestingWorkspaceError("Workspace drifted after cleanup planning; deletion refused")
        closeout = expected.get("closeout")
        if closeout:
            manifest = Path(closeout.get("manifest_path", ""))
            if not manifest.is_file() or file_sha256(manifest) != closeout.get("manifest_sha256"):
                raise TestingWorkspaceError("Required failure closeout is missing or changed")
        state = manager.load(workspace_id)
        state["preserved"] = False
        state["retention_class"] = "ephemeral_test"
        state["updated_at"] = _now()
        manager.save(workspace_id, state)
        manager.delete(workspace_id, allow_legacy_authority=True)
        transactions.append(
            {
                "workspace_id": workspace_id,
                "workspace_path": expected["workspace_path"],
                "reclaimed_bytes": expected["logical_bytes"],
                "exact_root_absent": not manager.path(workspace_id).exists(),
                "status": "complete",
            }
        )
    core = {
        "schema_version": "testing_storage_cleanup_execution.v1",
        "plan_id": plan["plan_id"],
        "plan_sha256": file_sha256(Path(plan_path)),
        "completed_at": _now(),
        "transactions": transactions,
        "reclaimed_bytes": sum(row["reclaimed_bytes"] for row in transactions),
        "status": "complete",
    }
    result = {**core, "execution_id": canonical_json_sha256(core)}
    atomic_write_json(Path(output_path), result, canonical=True)
    return result


def assert_not_enospc(exc: OSError) -> None:
    if exc.errno == errno.ENOSPC or getattr(exc, "winerror", None) == 112:
        raise StorageCapacityError(
            {
                "schema_version": "tier4_storage_capacity_check.v1",
                "stage": "concurrent_filesystem_write",
                "estimated_peak_additional_bytes": 0,
                "required_safety_reserve_bytes": 0,
                "total_required_free_bytes": 0,
                "available_bytes": 0,
                "difference_bytes": 1,
                "status": "blocked_enospc",
            }
        ) from exc
    raise exc


def source_release_hygiene(
    repository_root: str | Path,
    *,
    size_threshold_bytes: int = 10 * 1024**2,
) -> dict:
    root = Path(repository_root).resolve(strict=False)
    result = subprocess.run(
        ["git", "ls-files", "-z"], cwd=root, check=True, capture_output=True
    )
    tracked = [value.decode("utf-8") for value in result.stdout.split(b"\0") if value]
    forbidden_prefixes = (".w/", "data/", "playwright-report/", "test-results/", "pytest_tmp/")
    large_extensions = {".npy", ".npz", ".h5", ".hdf5", ".xdf", ".fif", ".edf"}
    violations = []
    largest = 0
    for relative in tracked:
        path = root / relative
        size = path.stat().st_size if path.is_file() else 0
        largest = max(largest, size)
        reasons = []
        if relative.replace("\\", "/").startswith(forbidden_prefixes):
            reasons.append("generated_or_evidence_root")
        if path.suffix.lower() in large_extensions and size > 5 * 1024**2:
            reasons.append("large_scientific_data_extension")
        if size > size_threshold_bytes:
            reasons.append("oversized_tracked_file")
        if reasons:
            violations.append({"path": relative, "bytes": size, "reasons": reasons})
    return {
        "schema_version": "source_release_hygiene.v1",
        "tracked_file_count": len(tracked),
        "tracked_bytes": sum((root / value).stat().st_size for value in tracked if (root / value).is_file()),
        "largest_tracked_file_bytes": largest,
        "size_threshold_bytes": size_threshold_bytes,
        "violations": violations,
        "status": "pass" if not violations else "fail",
    }


def research_package_manifest_policy() -> dict:
    sections = [
        "analysis-ready research data",
        "software-neutral tables",
        "code/version references",
        "methodology",
        "schemas/data dictionary",
        "QC and provenance summaries",
        "release-candidate verification",
    ]
    return {
        "schema_version": "research_package_manifest_policy.v1",
        "sections": sections,
        "excluded_prefixes": [".w/", "pytest_tmp/", "playwright-report/", "test-results/"],
        "internal_workspace_paths_included": False,
    }


def full_reproduction_inventory(
    roots: Iterable[str | Path],
    *,
    overlap_digests: dict[str, list[str]] | None = None,
) -> dict:
    """Inventory explicit portable-package roots without inventing archive splits."""

    files: list[dict] = []
    for supplied in roots:
        root = Path(supplied).resolve(strict=True)
        if root.is_symlink() or (
            getattr(root.stat(), "st_file_attributes", 0)
            & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
        ):
            raise TestingWorkspaceError("Reproduction inventory refuses links/reparse points")
        candidates = [root] if root.is_file() else sorted(root.rglob("*"), key=lambda item: str(item))
        for path in candidates:
            if path.is_symlink():
                raise TestingWorkspaceError("Reproduction inventory refuses links/reparse points")
            if path.is_file():
                files.append({"path": str(path), "bytes": path.stat().st_size})
    largest = max(files, key=lambda row: row["bytes"], default=None)
    over_limit = [row for row in files if row["bytes"] > 5 * 1024**3]
    overlaps = [
        {"content_digest": digest, "packages": sorted(set(packages))}
        for digest, packages in sorted((overlap_digests or {}).items())
        if len(set(packages)) > 1
    ]
    return {
        "schema_version": "full_reproduction_inventory.v1",
        "file_count": len(files),
        "total_bytes": sum(row["bytes"] for row in files),
        "largest_file": largest,
        "every_file_below_5_gib": not over_limit,
        "files_over_5_gib": over_limit,
        "content_overlap": overlaps,
        "compression_note": (
            "Archive compression may reduce repeated text, but sealed files retain their exact identities."
        ),
        "split_policy": (
            "Split only by logical artifact with a verified reconstruction manifest; never split sealed files arbitrarily."
        ),
    }
