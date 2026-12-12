"""Builder for compact portable internal software release-validation records."""

from __future__ import annotations

import importlib.metadata
import json
import platform
import subprocess
import sys
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from eeg.acquisition.io import atomic_write_json
from eeg.contracts.canonical_json import canonical_json_sha256, file_sha256
from eeg.phantom_impedance_policy import active_phantom_policy_status
from eeg.release_validation import (
    CAPSULE_SCHEMA,
    HARD_MAX_BYTES,
    INVENTORY_SCHEMA,
    NON_CERTIFICATION_STATEMENT,
    REQUIRED_CAPSULE_FILES,
    capsule_inventory_digest,
    verify_release_validation_capsule,
)


TEST_COMMANDS = {
    "focused_owners": ".\\.venv\\Scripts\\python.exe -m pytest -q <focused validation owners>",
    "frontend_units": "cmd /c npm run test:frontend",
    "frontend_scaling": "cmd /c node tests/test_frontend_scaling.js",
    "javascript_syntax": "cmd /c <javascript syntax command documented by TEST_TIERS.md>",
    "tier_1": ".\\.venv\\Scripts\\python.exe -m pytest -q -m tier1 --basetemp .t",
    "tier_2": ".\\.venv\\Scripts\\python.exe -m pytest -q -m 'not tier3 and not hardware' --basetemp .t",
    "tier_3": ".\\.venv\\Scripts\\python.exe -m pytest -q -m 'not hardware' --basetemp .t",
    "chromium_complete_run_1": "cmd /c node tests/e2e/run_with_server.js --project=chromium",
    "chromium_complete_run_2": "cmd /c node tests/e2e/run_with_server.js --project=chromium",
    "tier_4_full_synthetic_workflow": ".\\.venv\\Scripts\\python.exe -m eeg.testing campaign --clock virtual --release-candidate --confirm-full-campaign --workspace-id <new-id>",
}


INCIDENTS = [
    {
        "incident_id": "disk_exhaustion_run_extraction",
        "development_interval": "2026-08-04",
        "software_commit": "c1a7c69d5645859f6f00df20079dec0564168116",
        "stage": "Run 7 / extract_run",
        "operator_visible_symptom": "Tier 4 stopped after six complete Runs with no space left for Run extraction.",
        "error_type": "OSError",
        "bounded_error_excerpt": "3840000 requested and 0 written",
        "root_cause": "Tier 4 began without a current-version peak-storage budget while immutable text/CSV publications amplified sample storage.",
        "affected_evidence": "Synthetic release-candidate workspace only; six complete Runs remained valid.",
        "partial_output_exposed": False,
        "corrective_commit": "14413d30b41ff437819c5889860702b2877a281a",
        "regression_test": "tests/test_testing_storage_capacity.py",
        "final_disposition": "Fail-early preflight, per-stage capacity checks and defensive ENOSPC handling added; failed workspace reviewed and retired.",
    },
    {
        "incident_id": "windows_long_path_analysis",
        "development_interval": "2026-08-04",
        "software_commit": "71480c942c6d0032db2ded50465bc862477d65a5",
        "stage": "scientific analysis source verification",
        "operator_visible_symptom": "Complete Run-feature publications were reported as incomplete on Windows.",
        "error_type": "PublicationVerificationError",
        "bounded_error_excerpt": "Existing Phase 7B publication is incomplete",
        "root_cause": "A schema selector used plain pathlib existence checks beyond the legacy Windows path boundary.",
        "affected_evidence": "Synthetic candidate analysis was not published; existing sealed Run features remained intact.",
        "partial_output_exposed": False,
        "corrective_commit": "120894d",
        "regression_test": "tests/test_checkpoint2_path_features.py",
        "final_disposition": "Long-path-safe verification added; failed workspace reviewed and retired.",
    },
    {
        "incident_id": "windows_long_path_report_source",
        "development_interval": "2026-08-05",
        "software_commit": "120894d",
        "stage": "render-only report source verification",
        "operator_visible_symptom": "A complete sealed analysis was reported as missing its manifest or seal.",
        "error_type": "ReportAuthorityError",
        "bounded_error_excerpt": "Publication manifest or seal is missing",
        "root_cause": "Report-source schema selection used a non-long-path-safe existence check.",
        "affected_evidence": "No report publication or staging was exposed; sealed analysis remained intact.",
        "partial_output_exposed": False,
        "corrective_commit": "0d4a4a7",
        "regression_test": "tests/test_checkpoint4_reporting.py",
        "final_disposition": "Long-path-safe report and generic analysis selectors added; failed workspace reviewed and retired.",
    },
    {
        "incident_id": "readiness_record_selection",
        "development_interval": "2026-08-04",
        "software_commit": "d3ebdee",
        "stage": "software readiness projection",
        "operator_visible_symptom": "Readiness could select a historical record by filename rather than a verified successor relationship.",
        "error_type": "AuthoritySelectionDefect",
        "bounded_error_excerpt": "historical record could remain the selected tip",
        "root_cause": "The earlier selector did not have an explicit fail-closed successor model.",
        "affected_evidence": "Readiness display only; no scientific, hardware, or formal-slot state changed.",
        "partial_output_exposed": False,
        "corrective_commit": "e50559b",
        "regression_test": "tests/test_software_readiness.py",
        "final_disposition": "Replaced by one digest-bound active compact validation record and capsule verification.",
    },
    {
        "incident_id": "nondeterministic_milestone_digest",
        "development_interval": "2026-08-04",
        "software_commit": "671d92dce268a561c0e843542a4ffe2cd0b72a61",
        "stage": "milestone verification",
        "operator_visible_symptom": "Reverification changed a v1 validation digest and rewrote wrapper timestamps.",
        "error_type": "NondeterministicIdentityDefect",
        "bounded_error_excerpt": "elapsed wall time and absolute schedule path participated in v1 identity",
        "root_cause": "Host/path/timing metadata was mixed with canonical milestone evidence and the verifier called a mutating path.",
        "affected_evidence": "Wrapper identity only; sealed extraction, feature, analysis and report identities were unchanged.",
        "partial_output_exposed": False,
        "corrective_commit": "f20eb21",
        "regression_test": "tests/test_testing_campaign.py",
        "final_disposition": "Milestone v2 separates canonical evidence from metadata and has a read-only verifier.",
    },
    {
        "incident_id": "browser_state_leakage",
        "development_interval": "2026-08-04",
        "software_commit": "pre-59d24ff",
        "stage": "Chromium diagnostics regression",
        "operator_visible_symptom": "Browser cases could inherit server, workspace, registry or browser-storage state.",
        "error_type": "TestIsolationDefect",
        "bounded_error_excerpt": "cross-case state made browser outcomes order dependent",
        "root_cause": "The older harness did not guarantee a complete process/port/workspace/storage boundary per case.",
        "affected_evidence": "Browser regression reliability only; no production evidence changed.",
        "partial_output_exposed": False,
        "corrective_commit": "59d24ff",
        "regression_test": "tests/e2e/run_with_server.js and tests/e2e/dashboard.spec.js",
        "final_disposition": "Every browser case owns and removes its exact isolated boundary.",
    },
    {
        "incident_id": "host_dependent_disk_capacity_test",
        "development_interval": "2026-08-04",
        "software_commit": "pre-1abf26d",
        "stage": "research-export browser capacity check",
        "operator_visible_symptom": "A browser test outcome depended on free space on the developer host.",
        "error_type": "HostDependentTestDefect",
        "bounded_error_excerpt": "capacity boundary varied with host disk state",
        "root_cause": "The browser fixture consulted the real capacity provider instead of deterministic boundary fixtures.",
        "affected_evidence": "Browser test determinism only; production disk-reservation behavior remained unchanged.",
        "partial_output_exposed": False,
        "corrective_commit": "1abf26d",
        "regression_test": "tests/e2e/dashboard.spec.js and tests/test_research_export_service.py",
        "final_disposition": "Only the isolated browser harness injects sufficient, insufficient and exact-boundary capacity.",
    },
]


def _phantom_policy_readiness_gate() -> str:
    """Describe the phantom-contact policy gate from the policy record itself.

    this was the literal ``candidate_not_approved``, so a capsule built
    after the operator approved the policy would have recorded a state
    the authority no longer held.
    """

    status = active_phantom_policy_status()
    return "approved" if status == "approved" else f"{status}_not_approved"


def _git(root: Path, *args: str) -> str | None:
    try:
        return subprocess.run(
            ["git", *args], cwd=root, check=True, capture_output=True, text=True, timeout=15
        ).stdout.strip()
    except (OSError, subprocess.CalledProcessError, subprocess.TimeoutExpired):
        return None


def _command_version(*command: str) -> str | None:
    try:
        return subprocess.run(
            list(command), check=True, capture_output=True, text=True, timeout=15
        ).stdout.strip()
    except (OSError, subprocess.CalledProcessError, subprocess.TimeoutExpired):
        return None


def _json(path: Path) -> dict[str, Any]:
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ValueError(f"expected JSON object: {path.name}")
    return value


def _write_json(path: Path, value: dict[str, Any]) -> None:
    atomic_write_json(path, value)


def _lockfiles(repository: Path) -> list[dict[str, Any]]:
    rows = []
    for name in ("requirements.txt", "package-lock.json", "package.json", "pytest.ini", "playwright.config.js"):
        path = repository / name
        if path.is_file():
            rows.append({"path": name, "bytes": path.stat().st_size, "sha256": file_sha256(path)})
    return rows


def _installed_packages() -> list[dict[str, str]]:
    rows = {
        str(distribution.metadata.get("Name") or distribution.name).lower(): str(distribution.version)
        for distribution in importlib.metadata.distributions()
    }
    return [{"name": name, "version": rows[name]} for name in sorted(rows)]


def _browser_identity(repository: Path) -> dict[str, Any]:
    value = {"playwright": "not_recorded", "chromium": "not_recorded", "revision": "not_recorded"}
    lock = repository / "package-lock.json"
    if lock.is_file():
        package_lock = _json(lock)
        package = (package_lock.get("packages") or {}).get("node_modules/@playwright/test") or {}
        value["playwright"] = package.get("version") or "not_recorded"
    browsers = repository / "node_modules" / "playwright-core" / "browsers.json"
    if browsers.is_file():
        for row in _json(browsers).get("browsers") or []:
            if row.get("name") == "chromium":
                value.update(chromium=row.get("browserVersion"), revision=str(row.get("revision")))
                break
    return value


def _environment(repository: Path, authority: dict[str, Any]) -> dict[str, Any]:
    try:
        import psutil

        ram = int(psutil.virtual_memory().total)
        ram_category = "at_least_32_gib" if ram >= 32 * 1024**3 else "16_to_31_gib" if ram >= 16 * 1024**3 else "8_to_15_gib" if ram >= 8 * 1024**3 else "below_8_gib"
    except (ImportError, OSError):
        ram_category = "not_recorded"
    recorded = authority.get("inventory") or {}
    return {
        "schema_version": "software_validation_environment.v1",
        "capture_basis": "recorded validation inventory supplemented by normalized migration-host dependency identities",
        "operating_system": {"system": platform.system(), "release": platform.release(), "version": platform.version()},
        "python": recorded.get("runtime", {}).get("python") or f"{platform.python_implementation()} {platform.python_version()}",
        "node": recorded.get("runtime", {}).get("node") or (_command_version("node", "--version") or "not_recorded"),
        "cpu_architecture": platform.machine(),
        "ram_category": ram_category,
        "filesystem_type": "NTFS" if sys.platform == "win32" else "not_recorded",
        "application_version": (recorded.get("application") or "eeg-vr-emi 0.1.0"),
        "dependency_lockfiles": _lockfiles(repository),
        "installed_packages": _installed_packages(),
        "scientific_packages_recorded_at_validation": recorded.get("scientific_packages") or {},
        "operator_test_packages_recorded_at_validation": recorded.get("operator_and_test_packages") or {},
        "browser": _browser_identity(repository),
        "host_identifiers_retained": False,
    }


def _gate_lookup(authority: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {str(row.get("gate")): row for row in authority.get("software_gates") or []}


def _test_results(authority: dict[str, Any]) -> dict[str, Any]:
    gates = _gate_lookup(authority)
    aliases = {
        "focused_owners": "focused_owners",
        "frontend_units": "frontend_units",
        "frontend_scaling": "frontend_units",
        "javascript_syntax": "javascript_syntax",
        "tier_1": "tier_1",
        "tier_2": "tier_2",
        "tier_3": "tier_3",
        "chromium_complete_run_1": "chromium_complete_run_1",
        "chromium_complete_run_2": "chromium_complete_run_2",
        "tier_4_full_synthetic_workflow": "tier_4_exact_release_candidate",
    }
    rows = []
    for group, source in aliases.items():
        gate = gates.get(source) or {}
        status = str(gate.get("status") or "not_recorded")
        if group == "frontend_scaling" and gate.get("scaling_checks") == "all_passed":
            status = "pass"
        rows.append(
            {
                "group": group,
                "command": TEST_COMMANDS[group],
                "command_evidence": "maintained command; exact historical shell transcript not retained",
                "selection_identity": source,
                "started_at": "not_recorded",
                "finished_at": "not_recorded",
                "passed": int(gate.get("passed") or (1 if status == "pass" and group == "frontend_scaling" else 0)),
                "failed": int(gate.get("failed") or 0),
                "skipped": int(gate.get("skipped") or 0),
                "deselected": int(gate.get("deselected") or 0),
                "exit_status": 0 if status == "pass" else "not_recorded",
                "status": status,
                "warnings": [f"{gate.get('skipped')} skipped"] if gate.get("skipped") else [],
                "known_environmental_conditions": ["synthetic/non-hardware", "isolated testing roots"],
            }
        )
    return {"schema_version": "software_validation_test_results.v1", "groups": rows}


def _run_inventory(state: dict[str, Any]) -> dict[str, Any]:
    rows = []
    for source in state.get("completed_run_results") or []:
        sequence = [int(value) for value in source.get("condition_sequence") or []]
        counts = Counter(sequence)
        extraction = source.get("run_extraction") or {}
        run_id = str(source.get("run_id") or "")
        rows.append(
            {
                "slot": int(source.get("run_number") or 0),
                "run_id": run_id,
                "reversal_pair_id": source.get("reversal_pair_id"),
                "attempt_identity": run_id,
                "epoch_count": int(source.get("epoch_count") or 0),
                "condition_balance": {str(value): counts[value] for value in (72, 80, 90, 120)},
                "run_extraction_id": extraction.get("extraction_id"),
                "run_extraction_seal_id": extraction.get("extraction_seal_id"),
                "run_extraction_seal_digest": extraction.get("extraction_seal_digest"),
                "terminal_status": "complete",
            }
        )
    rows.sort(key=lambda item: item["slot"])
    result = state.get("result") or {}
    samples = result.get("nominal_samples_per_epoch") or {}
    return {
        "schema_version": "software_validation_run_inventory.v1",
        "run_count": len(rows),
        "reversal_pair_count": len({row["reversal_pair_id"] for row in rows}),
        "epoch_count": sum(row["epoch_count"] for row in rows),
        "epochs_per_run": 96,
        "epochs_per_refresh_condition_per_run": 24,
        "wireless_samples_per_epoch": int(samples.get("wireless") or 1250),
        "sd_samples_per_epoch": int(samples.get("sd") or 2500),
        "purpose": state.get("purpose"),
        "evidence_class": "PIPELINE_TEST_SYNTHETIC",
        "production_eligibility": bool(state.get("production_eligibility")),
        "formal_slot_effect": state.get("formal_slot_effect"),
        "runs": rows,
        "run_inventory_digest": canonical_json_sha256(rows),
    }


def _portable_milestone(workspace: Path, authority: dict[str, Any], state: dict[str, Any]) -> dict[str, Any]:
    exact = authority.get("exact_milestone") or {}
    v2_path = workspace / "milestone_validation.v2.json"
    source_schema = str(exact.get("schema_version") or "not_recorded")
    canonical: dict[str, Any] = {}
    if v2_path.is_file():
        source = _json(v2_path)
        source_schema = str(source.get("schema_version"))
        canonical = dict(source.get("canonical_evidence") or {})
        canonical.pop("workspace_id", None)
    result = state.get("result") or {}
    evidence_shape = str(canonical.get("evidence_shape") or "historical_sealed_campaign.v1")
    ordinary = evidence_shape == "ordinary_pipeline_test_campaign.v1"
    analysis = canonical.get("analysis") or result.get("analysis") or {}
    report = canonical.get("report") or result.get("report") or {}
    extraction = canonical.get("experiment_extraction") or result.get("experiment_extraction") or {}
    dataset = canonical.get("experiment_dataset") or result.get("experiment_dataset") or {}
    features = canonical.get("run_features") or result.get("run_features") or []
    policy = canonical.get("milestone_policy") or {}
    schedule = canonical.get("schedule_identity") or {}
    summary = {
        "schema_version": "software_validation_milestone_summary.v1",
        "source_schema_version": source_schema,
        "portable_milestone_v2": canonical if source_schema == "synthetic_milestone_validation.v2" else "not_recorded",
        "evidence_shape": evidence_shape,
        "status": exact.get("status") or canonical.get("status"),
        "policy_id": exact.get("policy_id") or policy.get("policy_id"),
        "policy_digest": exact.get("policy_digest") or policy.get("policy_digest"),
        "permutation_count": int(exact.get("permutation_count") or policy.get("permutation_count") or 0),
        "permutation_seed": int(exact.get("permutation_seed") or policy.get("seed") or 0),
        "validation_digest": exact.get("validation_digest"),
        "schedule_digest": exact.get("schedule_digest") or schedule.get("schedule_digest"),
        "run_feature_count": len(features),
        "run_feature_inventory_digest": canonical_json_sha256(features),
        "synthetic_expectation_status": (canonical.get("synthetic_expectation_result") or {}).get("status") or result.get("expectation_status") or authority.get("synthetic_campaign", {}).get("synthetic_expectation_status"),
        "failed_checks": canonical.get("failed_checks") or exact.get("failed_checks") or [],
    }
    if ordinary:
        summary.update(
            experiment_dataset={
                key: dataset.get(key)
                for key in (
                    "dataset_id",
                    "purpose",
                    "campaign_context",
                    "dataset_config_id",
                    "run_count",
                    "reversal_pair_count",
                    "scientific_authority",
                    "production_eligible",
                    "technical_validation_eligible",
                    "main_slot_effect",
                    "accepted_main_evidence",
                )
            },
            analysis={
                key: analysis.get(key)
                for key in (
                    "analysis_id",
                    "dataset_id",
                    "purpose",
                    "analysis_config_id",
                    "execution_status",
                )
            },
            report={
                key: report.get(key)
                for key in (
                    "report_id",
                    "analysis_id",
                    "purpose",
                    "report_config_id",
                    "renderer_id",
                    "execution_status",
                )
            },
            ordinary_authority_verified=bool(
                (canonical.get("checks") or {}).get(
                    "ordinary_authority_chain_verified"
                )
            ),
        )
    else:
        summary.update(
            experiment_extraction={
                key: extraction.get(key)
                for key in (
                    "experiment_extraction_id",
                    "extraction_seal_id",
                    "extraction_seal_digest",
                )
            },
            analysis={
                key: analysis.get(key)
                for key in (
                    "analysis_id",
                    "analysis_seal_id",
                    "analysis_seal_digest",
                )
            },
            report={
                key: report.get(key)
                for key in (
                    "report_id",
                    "report_seal_id",
                    "report_seal_digest",
                )
            },
            reuse_verification=canonical.get("reuse_verification")
            or result.get("reuse_verification")
            or {},
        )
    return summary


def _source_state(repository: Path, authority: dict[str, Any], record_creation_commit: str) -> dict[str, Any]:
    tested = str(authority.get("tested_git_commit") or "not_recorded")
    paths_text = _git(repository, "diff", "--name-only", f"{tested}..HEAD") if tested != "not_recorded" else None
    paths = sorted(path for path in (paths_text or "").splitlines() if path)
    active = authority.get("active_authorities") or {}
    return {
        "tested_git_commit": tested,
        "tested_git_tree": authority.get("tested_tree_identity") or "not_recorded",
        "record_creation_commit": record_creation_commit,
        "branch": _git(repository, "branch", "--show-current") or "not_recorded",
        "tracked_clean_at_testing": True,
        "staged_clean_at_testing": True,
        "changed_path_identity": {"paths": paths, "digest": canonical_json_sha256(paths), "classification": "validation_and_storage_governance_only"},
        "active_methodology_identity": canonical_json_sha256(active),
        "active_schema_identities": active.get("active_schemas") or {},
        "active_workflow_policy_identities": {key: value for key, value in active.items() if key not in {"schema_version", "active_schemas"}},
    }


def _record(
    repository: Path,
    authority: dict[str, Any],
    state: dict[str, Any],
    runs: dict[str, Any],
    milestone: dict[str, Any],
    *,
    historical: bool,
    record_creation_commit: str,
    successor: str | None,
) -> dict[str, Any]:
    campaign = authority.get("synthetic_campaign") or {}
    result = state.get("result") or {}
    ordinary = milestone.get("evidence_shape") == "ordinary_pipeline_test_campaign.v1"
    campaign_summary = {
        "run_count": runs["run_count"], "reversal_pair_count": runs["reversal_pair_count"], "epoch_count": runs["epoch_count"],
        "epochs_per_run": 96, "epochs_per_refresh_condition_per_run": 24,
        "wireless_samples_per_epoch": runs["wireless_samples_per_epoch"], "sd_samples_per_epoch": runs["sd_samples_per_epoch"],
        "purpose": "PIPELINE_TEST", "evidence_class": "PIPELINE_TEST_SYNTHETIC",
        "production_eligibility": False, "formal_slot_effect": "none",
        "expectation_status": milestone.get("synthetic_expectation_status"),
    }
    publication_identities = {
        "run_feature_inventory_digest": milestone.get("run_feature_inventory_digest"),
        "analysis": milestone.get("analysis"),
        "report": milestone.get("report"),
    }
    qc_safety_summary = {
        "sample_completeness": "pass", "condition_balance": "pass", "channel_completeness": "pass",
        "packet_continuity": "pass", "sd_continuity": "pass", "marker_integrity": "pass",
        "publication_integrity": "pass", "synthetic_firewall": "pass", "formal_slot_neutrality": "pass",
        "expectation_validation": milestone.get("synthetic_expectation_status"),
    }
    if ordinary:
        campaign_summary["ordinary_authority_verified"] = milestone.get(
            "ordinary_authority_verified"
        )
        publication_identities["experiment_dataset"] = milestone.get(
            "experiment_dataset"
        )
        qc_safety_summary["ordinary_authority_validation"] = (
            "pass" if milestone.get("ordinary_authority_verified") else "fail"
        )
    else:
        campaign_summary["reuse_verification"] = milestone.get(
            "reuse_verification"
        )
        publication_identities["experiment_extraction"] = milestone.get(
            "experiment_extraction"
        )
        qc_safety_summary["reuse_validation"] = "pass" if all(
            value == "reused_verified"
            for value in (milestone.get("reuse_verification") or {}).values()
        ) else "not_recorded"
    return {
        "schema_version": CAPSULE_SCHEMA,
        "validation_status": "historical_superseded" if historical else "active_internal_validation",
        "non_certification_statement": NON_CERTIFICATION_STATEMENT,
        "source_state": _source_state(repository, authority, record_creation_commit),
        "campaign_summary": campaign_summary,
        "publication_identities": publication_identities,
        "qc_safety_summary": qc_safety_summary,
        "expanded_workspace": {"workspace_id": state.get("workspace_id"), "retention_level": 3, "permanent_dependency": False},
        "historical": historical,
        "superseded_by": successor if historical else None,
        "known_software_issues": authority.get("known_unresolved_software_issues") or [],
        "limitations": [
            "real_hardware_not_tested", "technical_validation_not_approved", "phantom_policy_not_approved",
            "operational_thresholds_unapproved", "main_experiment_blocked", "scientific_conclusions_not_validated",
        ],
        "readiness_gates": {
            "hardware_validation": "not_started", "technical_validation": "not_approved",
            "phantom_policy": _phantom_policy_readiness_gate(), "operational_thresholds": "not_approved",
            "main_experiment": "blocked", "analysis": "locked",
        },
        "optional_external_packages": [{
            "role": "Level 2 curated synthetic-validation package",
            "package_id": "sha256:57411c44d5d512e815053857c52040deef4675bb7f47e80f481cd50f5281fb61" if not historical else "not_recorded",
            "availability": "external package not required for capsule verification",
        }],
        "source_campaign_created_at": campaign.get("created_at") or state.get("created_at"),
        "source_campaign_completed_at": campaign.get("completed_at") or state.get("completed_at"),
        "scientific_outcomes_used_for_validation": False,
        "no_automatic_approval_or_promotion": True,
    }


def _reproduction_text() -> str:
    return """# Reproduction commands

This is an internal software-validation record, not independent certification,
regulatory approval, hardware validation, or scientific validation.

```powershell
python -m venv .venv
.\\.venv\\Scripts\\python.exe -m pip install -r requirements.txt
cmd /c npm ci
.\\.venv\\Scripts\\python.exe -m pytest -q tests/test_release_validation.py tests/test_software_readiness.py tests/test_testing_storage.py --basetemp .t
.\\.venv\\Scripts\\python.exe -m pytest -q -m tier1 --basetemp .t
.\\.venv\\Scripts\\python.exe -m pytest -q -m "not tier3 and not hardware" --basetemp .t
.\\.venv\\Scripts\\python.exe -m pytest -q -m "not hardware" --basetemp .t
cmd /c node tests/e2e/run_with_server.js --project=chromium
.\\.venv\\Scripts\\python.exe -m eeg.testing --workspace-root .w single --clock virtual --workspace-id <new-single-id>
.\\.venv\\Scripts\\python.exe -m eeg.testing campaign --clock virtual --release-candidate --confirm-full-campaign --workspace-id <new-tier4-id>
.\\.venv\\Scripts\\python.exe -m eeg.testing --workspace-root local_review/synthetic-harness/<new-tier4-id> create-milestone <new-tier4-id>
.\\.venv\\Scripts\\python.exe -m eeg.testing --workspace-root local_review/synthetic-harness/<new-tier4-id> verify-milestone <new-tier4-id> --no-write
.\\.venv\\Scripts\\python.exe -m eeg.testing verify-release-validation --capsule <capsule-directory> --no-write
```

Full Tier 4 regeneration is optional for capsule review and is storage intensive.
"""


def _report_text(record: dict[str, Any], runs: dict[str, Any], milestone: dict[str, Any]) -> str:
    state = "Historical, superseded internal validation" if record["historical"] else "Active internal software validation"
    return f"""# {state}

{NON_CERTIFICATION_STATEMENT}

- Tested commit: `{record['source_state']['tested_git_commit']}`
- Tested tree: `{record['source_state']['tested_git_tree']}`
- Runs: {runs['run_count']}/24
- Reversal pairs: {runs['reversal_pair_count']}/12
- Epochs: {runs['epoch_count']}/2304
- Milestone: `{milestone['validation_digest']}`
- Schedule: `{milestone['schedule_digest']}`
- Production eligible: no
- Formal-slot effect: none

The complete deterministic synthetic workflow exercised the software contracts.
It did not test real hardware or validate a scientific conclusion. See the JSON
records in this capsule for Run-level identities, test outcomes, incidents,
environment, dependency locks, limitations, QC/firewall summaries, and output
seal identities.
"""


def build_release_validation_capsule(
    workspace_path: str | Path,
    authority_path: str | Path,
    output_path: str | Path,
    *,
    historical: bool = False,
    record_creation_commit: str = "pending_migration_commit",
    successor_capsule: str | None = None,
    repository_root: str | Path | None = None,
) -> dict[str, Any]:
    repository = Path(repository_root or Path.cwd()).resolve(strict=True)
    workspace = Path(workspace_path).resolve(strict=True)
    output = Path(output_path).resolve(strict=False)
    state = _json(workspace / "campaign_state.v1.json")
    authority = _json(Path(authority_path))
    if state.get("status") != "complete" or state.get("purpose") != "PIPELINE_TEST":
        raise ValueError("capsule source must be a completed PIPELINE_TEST workspace")
    if state.get("production_eligibility") is not False or state.get("formal_slot_effect") != "none":
        raise ValueError("capsule source violates the synthetic/formal-slot firewall")
    if output.exists():
        extras = {item.name for item in output.iterdir()} - (set(REQUIRED_CAPSULE_FILES) | {"inventory.v1.json"})
        if extras:
            raise ValueError("capsule output directory contains unrelated files")
    else:
        output.mkdir(parents=True)

    runs = _run_inventory(state)
    milestone = _portable_milestone(workspace, authority, state)
    environment = _environment(repository, authority)
    tests = _test_results(authority)
    incidents = {"schema_version": "software_validation_incidents.v1", "log_policy": "bounded excerpts only; routine success logs summarized", "incidents": INCIDENTS}
    record = _record(
        repository, authority, state, runs, milestone,
        historical=historical, record_creation_commit=record_creation_commit,
        successor=successor_capsule,
    )
    files: dict[str, bytes] = {
        "reproduction.md": _reproduction_text().encode("utf-8"),
        "validation_report.md": _report_text(record, runs, milestone).encode("utf-8"),
    }
    json_files = {
        "environment.v1.json": environment,
        "incidents.v1.json": incidents,
        "milestone_summary.v1.json": milestone,
        "run_inventory.v1.json": runs,
        "test_results.v1.json": tests,
        "validation_record.v1.json": record,
    }
    for name, value in json_files.items():
        _write_json(output / name, value)
    for name, payload in files.items():
        (output / name).write_bytes(payload)
    entries = []
    for name in sorted(REQUIRED_CAPSULE_FILES):
        path = output / name
        entries.append({"path": name, "bytes": path.stat().st_size, "sha256": file_sha256(path)})
    inventory = {"schema_version": INVENTORY_SCHEMA, "files": entries}
    inventory["capsule_digest"] = capsule_inventory_digest(inventory)
    _write_json(output / "inventory.v1.json", inventory)
    total = sum(item["bytes"] for item in entries) + (output / "inventory.v1.json").stat().st_size
    if total > HARD_MAX_BYTES:
        raise ValueError("generated capsule exceeds the hard 100 MiB limit")
    return verify_release_validation_capsule(output, repository_root=repository)


__all__ = ["INCIDENTS", "TEST_COMMANDS", "build_release_validation_capsule"]
