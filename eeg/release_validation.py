"""Portable internal software release-validation capsules.

The capsule is a compact software-quality record.  It deliberately contains
identities, summaries and bounded incident evidence rather than acquisition or
scientific arrays.  Verification is read-only and location independent.
"""

from __future__ import annotations

import json
import os
import re
import stat
import subprocess
from pathlib import Path, PurePosixPath
from typing import Any

from eeg.contracts.canonical_json import canonical_json_sha256, file_sha256
from eeg.contracts.scientific_design import EXPERIMENT1_DESIGN
from eeg.phantom_impedance_policy import active_phantom_policy_status


CAPSULE_SCHEMA = "experiment1_software_release_validation.v1"
INVENTORY_SCHEMA = "software_release_validation_inventory.v1"
ACTIVE_RECORD_SCHEMA = "experiment1_active_software_release_validation.v1"
IMPEDANCE_FIXTURE_CAPSULE_SCHEMA = (
    "experiment1_impedance_fixture_software_validation.v1"
)
IMPEDANCE_FIXTURE_INVENTORY_SCHEMA = (
    "software_impedance_fixture_validation_inventory.v1"
)
IMPEDANCE_FIXTURE_READY_STATUS = (
    "software_ready_for_supervised_impedance_fixture_validation"
)
PREFERRED_MAX_BYTES = 50 * 1024 * 1024
HARD_MAX_BYTES = 100 * 1024 * 1024
NON_CERTIFICATION_STATEMENT = (
    "This is an internal software-validation record. It is not independent "
    "certification, regulatory approval, hardware validation, or scientific "
    "validation."
)
REQUIRED_CAPSULE_FILES = frozenset(
    {
        "environment.v1.json",
        "incidents.v1.json",
        "milestone_summary.v1.json",
        "reproduction.md",
        "run_inventory.v1.json",
        "test_results.v1.json",
        "validation_record.v1.json",
        "validation_report.md",
    }
)
IMPEDANCE_FIXTURE_CAPSULE_FILES = frozenset(
    {
        "changed_path_audit.v1.json",
        "test_results.v1.json",
        "validation_record.v1.json",
        "validation_report.md",
    }
)
PROHIBITED_BULK_SUFFIXES = frozenset(
    {".bdf", ".edf", ".h5", ".hdf5", ".npy", ".npz", ".raw"}
)
PRIVATE_TEXT = re.compile(
    r"(?:[A-Za-z]:[\\/]|/Users/|/home/|\\Users\\|BEGIN (?:RSA |OPENSSH )?PRIVATE KEY|"
    r"(?:api|access|secret)[_-]?token\s*[:=])",
    re.IGNORECASE,
)


class ReleaseValidationError(ValueError):
    """A capsule or active validation record failed closed verification."""


def _load_object(path: Path, label: str) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ReleaseValidationError(f"{label} is unreadable") from exc
    if not isinstance(value, dict):
        raise ReleaseValidationError(f"{label} must be a JSON object")
    return value


def _relative_file(value: str) -> str:
    text = str(value).replace("\\", "/")
    path = PurePosixPath(text)
    if (
        not text
        or path.is_absolute()
        or ".." in path.parts
        or text.startswith("./")
        or re.match(r"^[A-Za-z]:/", text)
    ):
        raise ReleaseValidationError("capsule inventory paths must be relative")
    return path.as_posix()


def _is_reparse(path: Path) -> bool:
    try:
        info = path.stat(follow_symlinks=False)
    except OSError as exc:
        raise ReleaseValidationError("capsule entry cannot be inspected") from exc
    return path.is_symlink() or bool(
        getattr(info, "st_file_attributes", 0)
        & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    )


def capsule_inventory_digest(inventory: dict[str, Any]) -> str:
    unsigned = {
        key: value
        for key, value in inventory.items()
        if key not in {"capsule_digest", "created_at", "descriptive_duration_s"}
    }
    return canonical_json_sha256(unsigned)


def active_validation_record_digest(record: dict[str, Any]) -> str:
    unsigned = {
        key: value
        for key, value in record.items()
        if key not in {"record_digest", "created_at"}
    }
    return canonical_json_sha256(unsigned)


def _git(repository_root: Path, *args: str) -> str | None:
    try:
        return subprocess.run(
            ["git", *args],
            cwd=repository_root,
            check=True,
            capture_output=True,
            text=True,
            timeout=10,
        ).stdout.strip()
    except (OSError, subprocess.CalledProcessError, subprocess.TimeoutExpired):
        return None


def _validate_record_content(
    record: dict[str, Any],
    environment: dict[str, Any],
    tests: dict[str, Any],
    runs: dict[str, Any],
    milestone: dict[str, Any],
    incidents: dict[str, Any],
) -> None:
    if record.get("schema_version") != CAPSULE_SCHEMA:
        raise ReleaseValidationError("validation-record schema is unsupported")
    if record.get("non_certification_statement") != NON_CERTIFICATION_STATEMENT:
        raise ReleaseValidationError("non-certification statement is missing")
    source = record.get("source_state") or {}
    required_source = {
        "tested_git_commit",
        "tested_git_tree",
        "record_creation_commit",
        "branch",
        "tracked_clean_at_testing",
        "staged_clean_at_testing",
        "changed_path_identity",
        "active_methodology_identity",
        "active_schema_identities",
        "active_workflow_policy_identities",
    }
    if not required_source <= source.keys():
        raise ReleaseValidationError("source-state identity is incomplete")
    if environment.get("schema_version") != "software_validation_environment.v1":
        raise ReleaseValidationError("environment record is missing")
    required_environment = {
        "operating_system",
        "python",
        "node",
        "cpu_architecture",
        "ram_category",
        "filesystem_type",
        "dependency_lockfiles",
        "installed_packages",
        "browser",
    }
    if not required_environment <= environment.keys():
        raise ReleaseValidationError("environment/dependency identity is incomplete")
    if tests.get("schema_version") != "software_validation_test_results.v1":
        raise ReleaseValidationError("test-result record is missing")
    required_groups = {
        "focused_owners",
        "frontend_units",
        "frontend_scaling",
        "javascript_syntax",
        "tier_1",
        "tier_2",
        "tier_3",
        "chromium_complete_run_1",
        "chromium_complete_run_2",
        "tier_4_full_synthetic_workflow",
    }
    groups = {str(item.get("group")): item for item in tests.get("groups") or []}
    if not required_groups <= groups.keys():
        raise ReleaseValidationError("maintained test-group results are incomplete")
    for name in required_groups:
        item = groups[name]
        if not {"command", "selection_identity", "started_at", "finished_at", "passed", "failed", "skipped", "deselected", "exit_status", "warnings", "known_environmental_conditions"} <= item.keys():
            raise ReleaseValidationError(f"test-group result is incomplete: {name}")
        if record.get("validation_status") == "active_internal_validation" and item.get("status") != "pass":
            raise ReleaseValidationError(f"active validation test group did not pass: {name}")
    if runs.get("schema_version") != "software_validation_run_inventory.v1":
        raise ReleaseValidationError("Run inventory is missing")
    rows = runs.get("runs") or []
    if len(rows) != EXPERIMENT1_DESIGN.formal_run_count or runs.get("run_count") != EXPERIMENT1_DESIGN.formal_run_count:
        raise ReleaseValidationError(
            f"Run inventory must contain {EXPERIMENT1_DESIGN.formal_run_count} Runs"
        )
    if runs.get("reversal_pair_count") != 12 or runs.get("epoch_count") != 2304:
        raise ReleaseValidationError("Run/reversal/epoch contract is incomplete")
    if runs.get("wireless_samples_per_epoch") != 1250 or runs.get("sd_samples_per_epoch") != 2500:
        raise ReleaseValidationError("sample contracts do not match Tier 4")
    if runs.get("production_eligibility") is not False or runs.get("formal_slot_effect") != "none":
        raise ReleaseValidationError("synthetic safety firewall is not preserved")
    pairs: set[str] = set()
    for row in rows:
        pairs.add(str(row.get("reversal_pair_id")))
        if row.get("epoch_count") != EXPERIMENT1_DESIGN.epochs_per_run or row.get("terminal_status") != "complete":
            raise ReleaseValidationError("Run inventory contains an incomplete Run")
        counts = row.get("condition_balance") or {}
        if {str(key): int(value) for key, value in counts.items()} != {
            "72": 24,
            "80": 24,
            "90": 24,
            "120": 24,
        }:
            raise ReleaseValidationError("Run condition balance is invalid")
    if len(pairs) != 12:
        raise ReleaseValidationError("Run inventory does not contain 12 reversal pairs")
    if milestone.get("schema_version") != "software_validation_milestone_summary.v1":
        raise ReleaseValidationError("milestone summary is missing")
    if milestone.get("permutation_count") != 10000 or milestone.get("status") != "pass":
        raise ReleaseValidationError("exact milestone result is invalid")
    if not milestone.get("validation_digest") or not milestone.get("schedule_digest"):
        raise ReleaseValidationError("milestone identities are incomplete")
    publications = record.get("publication_identities") or {}
    analysis = publications.get("analysis") or {}
    report = publications.get("report") or {}
    ordinary = milestone.get("evidence_shape") == "ordinary_pipeline_test_campaign.v1"
    if ordinary:
        dataset = publications.get("experiment_dataset") or {}
        if (
            not milestone.get("ordinary_authority_verified")
            or not dataset.get("dataset_id")
            or dataset.get("purpose") != "PIPELINE_TEST"
            or dataset.get("dataset_config_id")
            != "experiment1_pipeline_test_complete24_v1"
            or dataset.get("run_count") != EXPERIMENT1_DESIGN.formal_run_count
            or dataset.get("reversal_pair_count") != 12
            or dataset.get("scientific_authority") is not False
            or dataset.get("production_eligible") is not False
            or dataset.get("technical_validation_eligible") is not False
            or dataset.get("main_slot_effect") != "none"
            or dataset.get("accepted_main_evidence") is not False
        ):
            raise ReleaseValidationError("ordinary testing-dataset identity is incomplete")
        if (
            not str(analysis.get("analysis_id") or "").startswith("analysis_")
            or analysis.get("dataset_id") != dataset.get("dataset_id")
            or analysis.get("purpose") != "PIPELINE_TEST"
            or not analysis.get("analysis_config_id")
            or analysis.get("execution_status") != "complete"
        ):
            raise ReleaseValidationError("ordinary analysis identity is incomplete")
        if (
            not str(report.get("report_id") or "").startswith("report_")
            or report.get("analysis_id") != analysis.get("analysis_id")
            or report.get("purpose") != "PIPELINE_TEST"
            or not report.get("report_config_id")
            or not report.get("renderer_id")
            or report.get("execution_status") != "complete"
        ):
            raise ReleaseValidationError("ordinary report identity is incomplete")
    else:
        extraction = publications.get("experiment_extraction") or {}
        if not all(
            extraction.get(key)
            for key in ("experiment_extraction_id", "extraction_seal_id", "extraction_seal_digest")
        ):
            raise ReleaseValidationError("experiment-extraction identity is incomplete")
        if not all(analysis.get(key) for key in ("analysis_id", "analysis_seal_id", "analysis_seal_digest")):
            raise ReleaseValidationError("analysis identity is incomplete")
        if not all(report.get(key) for key in ("report_id", "report_seal_id", "report_seal_digest")):
            raise ReleaseValidationError("report identity is incomplete")
    if milestone.get("run_feature_count") != EXPERIMENT1_DESIGN.formal_run_count or not publications.get("run_feature_inventory_digest"):
        raise ReleaseValidationError("Run-feature identity is incomplete")
    if record.get("validation_status") == "active_internal_validation":
        if milestone.get("source_schema_version") != "synthetic_milestone_validation.v2":
            raise ReleaseValidationError("active capsule requires deterministic milestone v2")
        if not isinstance(milestone.get("portable_milestone_v2"), dict):
            raise ReleaseValidationError("portable milestone-v2 record is missing")
        if milestone.get("synthetic_expectation_status") != "pass":
            raise ReleaseValidationError("synthetic expectation result did not pass")
    if incidents.get("schema_version") != "software_validation_incidents.v1":
        raise ReleaseValidationError("incident record is missing")
    required_incidents = {
        "disk_exhaustion_run_extraction",
        "windows_long_path_analysis",
        "windows_long_path_report_source",
        "readiness_record_selection",
        "nondeterministic_milestone_digest",
        "browser_state_leakage",
        "host_dependent_disk_capacity_test",
    }
    if not required_incidents <= {
        str(item.get("incident_id")) for item in incidents.get("incidents") or []
    }:
        raise ReleaseValidationError("material validation incidents are incomplete")
    limitations = set(record.get("limitations") or [])
    if not {
        "real_hardware_not_tested",
        "technical_validation_not_approved",
        "phantom_policy_not_approved",
        "operational_thresholds_unapproved",
        "main_experiment_blocked",
        "scientific_conclusions_not_validated",
    } <= limitations:
        raise ReleaseValidationError("validation limitations are incomplete")


def _validate_impedance_fixture_capsule(
    record: dict[str, Any],
    tests: dict[str, Any],
    changed_paths: dict[str, Any],
) -> None:
    if record.get("schema_version") != IMPEDANCE_FIXTURE_CAPSULE_SCHEMA:
        raise ReleaseValidationError("impedance-fixture validation-record schema is unsupported")
    if record.get("validation_status") != IMPEDANCE_FIXTURE_READY_STATUS:
        raise ReleaseValidationError("impedance-fixture validation status is not ready")
    if record.get("non_certification_statement") != NON_CERTIFICATION_STATEMENT:
        raise ReleaseValidationError("non-certification statement is missing")
    source = record.get("source_state") or {}
    if not {
        "tested_git_commit", "tested_git_tree", "branch", "tracked_clean_at_testing",
        "staged_clean_at_testing", "changed_path_identity",
    } <= source.keys():
        raise ReleaseValidationError("impedance-fixture source-state identity is incomplete")
    if (
        source.get("tracked_clean_at_testing") is not True
        or source.get("staged_clean_at_testing") is not True
    ):
        raise ReleaseValidationError("impedance-fixture tested source was not clean")
    for name in ("tested_git_commit", "tested_git_tree"):
        if not re.fullmatch(r"[0-9a-f]{40}", str(source.get(name) or "")):
            raise ReleaseValidationError(f"impedance-fixture {name} is invalid")
    if not str(source.get("branch") or "").strip():
        raise ReleaseValidationError("impedance-fixture branch identity is missing")
    if not re.fullmatch(
        r"sha256:[0-9a-f]{64}", str(source.get("changed_path_identity") or "")
    ):
        raise ReleaseValidationError("impedance-fixture changed-path identity is invalid")
    method = record.get("impedance_method") or {}
    if (
        method.get("method_id")
        != "experiment1.openbci_gui_v6_0_0_beta_1_impedance_compatibility.v1"
        or method.get("status") != "candidate"
        or (method.get("openbci_gui") or {}).get("commit")
        != "d8543aafe2eea9d5f1394502d88bc11f43636021"
        or (method.get("brainflow") or {}).get("commit")
        != "bf1dbb3fe5c689bff6ac1f6f870da2f9f039aba5"
        or (method.get("gui_brainflow") or {}).get("commit")
        != "d71b4cabe8f7bc4c1cda21a5ead404f0c56e00be"
    ):
        raise ReleaseValidationError("impedance method and pinned sources are incomplete")
    required_statements = {
        "software_tests_passed": True,
        "passive_resistor_validation_passed": False,
        "pinned_gui_hardware_comparison_occurred": False,
        "watermelon_confirmation_occurred": False,
        "impedance_method_status": "candidate",
        "phantom_contact_policy_status": active_phantom_policy_status(),
        "technical_validation_approved": False,
        "main_experiment_blocked": True,
        "analysis_locked": True,
    }
    if record.get("readiness_statements") != required_statements:
        raise ReleaseValidationError("impedance-fixture readiness statements are incomplete")
    if tests.get("schema_version") != "impedance_repair_software_test_results.v1":
        raise ReleaseValidationError("impedance-repair test results are missing")
    required_groups = {
        "focused_owners", "tier_1", "tier_2", "tier_3", "frontend_complete",
        "frontend_scaling", "javascript_syntax", "chromium_complete_run_1",
        "chromium_complete_run_2", "changed_path_identity_audit", "tier_4",
    }
    groups = {str(item.get("group")): item for item in tests.get("groups") or []}
    if required_groups != groups.keys():
        raise ReleaseValidationError("impedance-repair maintained test groups are incomplete")
    for name, item in groups.items():
        expected = "not_required" if name == "tier_4" else "pass"
        if item.get("status") != expected or not item.get("command") or not item.get("detail"):
            raise ReleaseValidationError(f"impedance-repair test group is not complete: {name}")
    if changed_paths.get("schema_version") != "impedance_repair_changed_path_audit.v1":
        raise ReleaseValidationError("impedance-repair changed-path audit is missing")
    if changed_paths.get("uncertain_paths") or changed_paths.get("d24_impact_paths"):
        raise ReleaseValidationError("changed-path audit requires additional validation")
    if changed_paths.get("tier_4_required") is not False:
        raise ReleaseValidationError("changed-path Tier 4 disposition is incomplete")
    if record.get("test_results_digest") != canonical_json_sha256(tests):
        raise ReleaseValidationError("impedance-repair test-result digest does not verify")
    if record.get("changed_path_audit_digest") != canonical_json_sha256(changed_paths):
        raise ReleaseValidationError("impedance-repair changed-path digest does not verify")
    limitations = set(record.get("limitations") or [])
    if not {
        "real_hardware_not_tested", "passive_fixture_not_tested",
        "pinned_gui_comparison_not_tested", "watermelon_not_tested",
        "impedance_method_candidate", "phantom_policy_candidate",
        "technical_validation_not_approved", "main_experiment_blocked",
        "analysis_locked",
    } <= limitations:
        raise ReleaseValidationError("impedance-fixture validation limitations are incomplete")


def verify_release_validation_capsule(
    capsule_path: str | Path,
    *,
    repository_root: str | Path | None = None,
) -> dict[str, Any]:
    """Verify a portable capsule without modifying it or its repository."""

    root = Path(capsule_path).resolve(strict=True)
    if not root.is_dir() or _is_reparse(root):
        raise ReleaseValidationError("capsule root must be a plain directory")
    inventory_path = root / "inventory.v1.json"
    inventory = _load_object(inventory_path, "capsule inventory")
    inventory_schema = inventory.get("schema_version")
    if inventory_schema not in {INVENTORY_SCHEMA, IMPEDANCE_FIXTURE_INVENTORY_SCHEMA}:
        raise ReleaseValidationError("capsule inventory schema is unsupported")
    entries = inventory.get("files")
    if not isinstance(entries, list):
        raise ReleaseValidationError("capsule inventory file list is missing")
    declared: set[str] = set()
    total_bytes = inventory_path.stat().st_size
    for row in entries:
        if not isinstance(row, dict):
            raise ReleaseValidationError("capsule inventory entry is invalid")
        relative = _relative_file(str(row.get("path") or ""))
        if relative in declared:
            raise ReleaseValidationError("capsule inventory contains a duplicate path")
        declared.add(relative)
        path = root / Path(relative)
        if not path.is_file() or _is_reparse(path):
            raise ReleaseValidationError(f"capsule file is missing or unsafe: {relative}")
        if path.suffix.lower() in PROHIBITED_BULK_SUFFIXES:
            raise ReleaseValidationError("bulk numeric/acquisition files are prohibited")
        size = path.stat().st_size
        total_bytes += size
        if row.get("bytes") != size or row.get("sha256") != file_sha256(path):
            raise ReleaseValidationError(f"capsule file identity mismatch: {relative}")
    actual = {
        item.relative_to(root).as_posix()
        for item in root.rglob("*")
        if item.is_file()
    }
    if actual != declared | {"inventory.v1.json"}:
        raise ReleaseValidationError("capsule contains unlisted or missing files")
    required_files = (
        IMPEDANCE_FIXTURE_CAPSULE_FILES
        if inventory_schema == IMPEDANCE_FIXTURE_INVENTORY_SCHEMA
        else REQUIRED_CAPSULE_FILES
    )
    if not required_files <= declared:
        raise ReleaseValidationError("capsule required files are incomplete")
    if total_bytes > HARD_MAX_BYTES:
        raise ReleaseValidationError("capsule exceeds the hard 100 MiB limit")
    if inventory.get("capsule_digest") != capsule_inventory_digest(inventory):
        raise ReleaseValidationError("capsule inventory digest does not verify")

    record = _load_object(root / "validation_record.v1.json", "validation record")
    if inventory_schema == IMPEDANCE_FIXTURE_INVENTORY_SCHEMA:
        tests = _load_object(root / "test_results.v1.json", "test results")
        changed_paths = _load_object(root / "changed_path_audit.v1.json", "changed-path audit")
        _validate_impedance_fixture_capsule(record, tests, changed_paths)
        canonical_values = (record, tests, changed_paths)
    else:
        environment = _load_object(root / "environment.v1.json", "environment record")
        tests = _load_object(root / "test_results.v1.json", "test results")
        runs = _load_object(root / "run_inventory.v1.json", "Run inventory")
        milestone = _load_object(root / "milestone_summary.v1.json", "milestone summary")
        incidents = _load_object(root / "incidents.v1.json", "incident record")
        _validate_record_content(record, environment, tests, runs, milestone, incidents)
        canonical_values = (record, environment, tests, runs, milestone, incidents)

    canonical_text = "\n".join(
        json.dumps(value, ensure_ascii=False, sort_keys=True)
        for value in canonical_values
    )
    if PRIVATE_TEXT.search(canonical_text):
        raise ReleaseValidationError("capsule canonical fields contain a private or absolute path")

    git_identity = {"checked": False, "status": "repository_not_supplied"}
    if repository_root is not None:
        repository = Path(repository_root).resolve(strict=True)
        tested_commit = str(record["source_state"]["tested_git_commit"])
        tested_tree = str(record["source_state"]["tested_git_tree"])
        resolved = _git(repository, "rev-parse", "--verify", f"{tested_commit}^{{commit}}")
        actual_tree = _git(repository, "rev-parse", f"{tested_commit}^{{tree}}")
        if resolved != tested_commit or actual_tree != tested_tree:
            raise ReleaseValidationError("tested Git commit/tree does not verify")
        git_identity = {"checked": True, "status": "verified", "commit": resolved, "tree": actual_tree}

    return {
        "schema_version": "software_release_validation_verification.v1",
        "status": "pass",
        "capsule_digest": inventory["capsule_digest"],
        "capsule_bytes": total_bytes,
        "preferred_size_status": "pass" if total_bytes <= PREFERRED_MAX_BYTES else "above_preferred_below_hard",
        "file_count": len(entries) + 1,
        "validation_status": record.get("validation_status"),
        "tested_git_identity": git_identity,
        "missing_optional_external_packages": record.get("optional_external_packages") or [],
        "writes_performed": False,
    }


def load_active_validation_record(path: str | Path) -> dict[str, Any]:
    record = _load_object(Path(path), "active release-validation record")
    if record.get("schema_version") != ACTIVE_RECORD_SCHEMA:
        raise ReleaseValidationError("active validation-record schema is unsupported")
    if record.get("record_digest") != active_validation_record_digest(record):
        raise ReleaseValidationError("active validation-record digest does not verify")
    if record.get("non_certification_statement") != NON_CERTIFICATION_STATEMENT:
        raise ReleaseValidationError("active validation record lacks the non-certification statement")
    return record


__all__ = [
    "ACTIVE_RECORD_SCHEMA",
    "CAPSULE_SCHEMA",
    "HARD_MAX_BYTES",
    "IMPEDANCE_FIXTURE_CAPSULE_SCHEMA",
    "IMPEDANCE_FIXTURE_INVENTORY_SCHEMA",
    "IMPEDANCE_FIXTURE_READY_STATUS",
    "INVENTORY_SCHEMA",
    "NON_CERTIFICATION_STATEMENT",
    "PREFERRED_MAX_BYTES",
    "ReleaseValidationError",
    "active_validation_record_digest",
    "capsule_inventory_digest",
    "load_active_validation_record",
    "verify_release_validation_capsule",
]
