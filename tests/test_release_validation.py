from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

import eeg.testing.release_validation as capsule_builder
from eeg.contracts.canonical_json import canonical_json_sha256, file_sha256
from eeg.phantom_impedance_policy import active_phantom_policy_status
from eeg.release_validation import (
    HARD_MAX_BYTES,
    IMPEDANCE_FIXTURE_CAPSULE_SCHEMA,
    IMPEDANCE_FIXTURE_INVENTORY_SCHEMA,
    IMPEDANCE_FIXTURE_READY_STATUS,
    NON_CERTIFICATION_STATEMENT,
    ReleaseValidationError,
    capsule_inventory_digest,
    verify_release_validation_capsule,
)


PROJECT_ROOT = Path(__file__).resolve().parents[1]


def _git(*args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=PROJECT_ROOT, check=True, capture_output=True, text=True
    ).stdout.strip()


def _write(path: Path, value: dict) -> None:
    path.write_text(json.dumps(value, sort_keys=True), encoding="utf-8")


def _source_workspace(tmp_path: Path) -> tuple[Path, Path]:
    workspace = tmp_path / "source"
    workspace.mkdir(parents=True)
    runs = []
    for slot in range(1, 25):
        run_id = f"experiment1.v1-run-{slot:02d}-pt-a0001-compact"
        runs.append(
            {
                "run_number": slot,
                "run_id": run_id,
                "reversal_pair_id": f"pair-{(slot + 1) // 2:02d}",
                "epoch_count": 96,
                "condition_sequence": [72] * 24 + [80] * 24 + [90] * 24 + [120] * 24,
                "run_extraction": {
                    "extraction_id": f"extract-{slot:02d}",
                    "extraction_seal_id": f"extract-seal-{slot:02d}",
                    "extraction_seal_digest": f"sha256:extract-{slot:02d}",
                },
            }
        )
    state = {
        "workspace_id": "software-rc-fixture",
        "status": "complete",
        "purpose": "PIPELINE_TEST",
        "evidence_class": "PIPELINE_TEST_SYNTHETIC",
        "production_eligibility": False,
        "formal_slot_effect": "none",
        "completed_run_results": runs,
        "result": {
            "nominal_samples_per_epoch": {"wireless": 1250, "sd": 2500},
            "expectation_status": "pass",
        },
    }
    _write(workspace / "campaign_state.v1.json", state)
    _write(
        workspace / "milestone_validation.v2.json",
        {
            "schema_version": "synthetic_milestone_validation.v2",
            "canonical_evidence": {
                "status": "pass",
                "milestone_policy": {
                    "policy_id": "exact-10000",
                    "policy_digest": "sha256:policy",
                    "permutation_count": 10000,
                    "seed": 20260716,
                },
                "schedule_identity": {"schedule_digest": "sha256:schedule"},
                "experiment_extraction": {
                    "experiment_extraction_id": "experiment-extraction",
                    "extraction_seal_id": "experiment-extraction-seal",
                    "extraction_seal_digest": "sha256:experiment-extraction",
                },
                "run_features": [
                    {"run_id": row["run_id"], "feature_seal_digest": f"sha256:feature-{index:02d}"}
                    for index, row in enumerate(runs, start=1)
                ],
                "analysis": {
                    "analysis_id": "analysis",
                    "analysis_seal_id": "analysis-seal",
                    "analysis_seal_digest": "sha256:analysis",
                },
                "report": {
                    "report_id": "report",
                    "report_seal_id": "report-seal",
                    "report_seal_digest": "sha256:report",
                },
                "synthetic_expectation_result": {"status": "pass"},
                "reuse_verification": {
                    "experiment_extraction": "reused_verified",
                    "run_features": "reused_verified",
                    "analysis": "reused_verified",
                    "report": "reused_verified",
                },
                "failed_checks": [],
            },
        },
    )
    gates = []
    for name in (
        "focused_owners",
        "frontend_units",
        "javascript_syntax",
        "tier_1",
        "tier_2",
        "tier_3",
        "chromium_complete_run_1",
        "chromium_complete_run_2",
        "tier_4_exact_release_candidate",
    ):
        gates.append({"gate": name, "status": "pass", "passed": 1, "failed": 0})
    authority = {
        "tested_git_commit": _git("rev-parse", "HEAD"),
        "tested_tree_identity": _git("rev-parse", "HEAD^{tree}"),
        "software_gates": gates,
        "active_authorities": {"schema_version": "fixture_authorities.v1"},
        "exact_milestone": {
            "schema_version": "synthetic_milestone_validation.v2",
            "status": "pass",
            "policy_id": "exact-10000",
            "policy_digest": "sha256:policy",
            "permutation_count": 10000,
            "permutation_seed": 20260716,
            "validation_digest": "sha256:milestone",
            "schedule_digest": "sha256:schedule",
            "failed_checks": [],
        },
        "known_unresolved_software_issues": [],
    }
    authority_path = tmp_path / "authority.json"
    _write(authority_path, authority)
    return workspace, authority_path


def _build(tmp_path: Path) -> Path:
    workspace, authority = _source_workspace(tmp_path)
    capsule = tmp_path / "capsule"
    result = capsule_builder.build_release_validation_capsule(
        workspace, authority, capsule, repository_root=PROJECT_ROOT
    )
    assert result["status"] == "pass"
    return capsule


def _build_ordinary(tmp_path: Path) -> Path:
    workspace, authority = _source_workspace(tmp_path)
    _write(
        workspace / "milestone_validation.v2.json",
        {
            "schema_version": "synthetic_milestone_validation.v2",
            "canonical_evidence": {
                "evidence_shape": "ordinary_pipeline_test_campaign.v1",
                "status": "pass",
                "milestone_policy": {
                    "policy_id": "exact-10000",
                    "policy_digest": "sha256:policy",
                    "permutation_count": 10000,
                    "seed": 20260716,
                },
                "schedule_identity": {"schedule_digest": "sha256:schedule"},
                "experiment_dataset": {
                    "dataset_id": "dataset_20260815_001",
                    "purpose": "PIPELINE_TEST",
                    "campaign_context": "software-rc-fixture",
                    "dataset_config_id": "experiment1_pipeline_test_complete24_v1",
                    "run_count": 24,
                    "reversal_pair_count": 12,
                    "scientific_authority": False,
                    "production_eligible": False,
                    "technical_validation_eligible": False,
                    "main_slot_effect": "none",
                    "accepted_main_evidence": False,
                },
                "run_features": [
                    {
                        "run_id": f"run_{index:03d}",
                        "run_feature_id": f"features_run_{index:03d}_attempt_01",
                    }
                    for index in range(1, 25)
                ],
                "analysis": {
                    "analysis_id": "analysis_20260815_001",
                    "dataset_id": "dataset_20260815_001",
                    "purpose": "PIPELINE_TEST",
                    "analysis_config_id": "experiment1_primary_analysis_v1",
                    "execution_status": "complete",
                },
                "report": {
                    "report_id": "report_20260815_001",
                    "analysis_id": "analysis_20260815_001",
                    "purpose": "PIPELINE_TEST",
                    "report_config_id": "experiment1_report_v1",
                    "renderer_id": "experiment1_render_only_v1",
                    "execution_status": "complete",
                },
                "synthetic_expectation_result": {"status": "pass"},
                "checks": {"ordinary_authority_chain_verified": True},
                "failed_checks": [],
            },
        },
    )
    capsule = tmp_path / "ordinary-capsule"
    result = capsule_builder.build_release_validation_capsule(
        workspace, authority, capsule, repository_root=PROJECT_ROOT
    )
    assert result["status"] == "pass"
    return capsule


def _reseal(capsule: Path) -> None:
    inventory_path = capsule / "inventory.v1.json"
    inventory = json.loads(inventory_path.read_text(encoding="utf-8"))
    for row in inventory["files"]:
        path = capsule / row["path"]
        row["bytes"] = path.stat().st_size
        row["sha256"] = file_sha256(path)
    inventory["capsule_digest"] = capsule_inventory_digest(inventory)
    _write(inventory_path, inventory)


def _snapshot(root: Path) -> dict[str, tuple[int, str, int]]:
    return {
        path.relative_to(root).as_posix(): (
            path.stat().st_size,
            file_sha256(path),
            path.stat().st_mtime_ns,
        )
        for path in root.rglob("*")
        if path.is_file()
    }


def _fixture_capsule(tmp_path: Path) -> Path:
    capsule = tmp_path / "impedance-fixture"
    capsule.mkdir(parents=True)
    tests = {
        "schema_version": "impedance_repair_software_test_results.v1",
        "groups": [
            {
                "group": name,
                "status": "not_required" if name == "tier_4" else "pass",
                "command": "maintained command",
                "detail": "recorded result",
            }
            for name in (
                "focused_owners",
                "tier_1",
                "tier_2",
                "tier_3",
                "frontend_complete",
                "frontend_scaling",
                "javascript_syntax",
                "chromium_complete_run_1",
                "chromium_complete_run_2",
                "changed_path_identity_audit",
                "tier_4",
            )
        ],
    }
    changed_paths = {
        "schema_version": "impedance_repair_changed_path_audit.v1",
        "uncertain_paths": [],
        "d24_impact_paths": [],
        "tier_4_required": False,
    }
    record = {
        "schema_version": IMPEDANCE_FIXTURE_CAPSULE_SCHEMA,
        "validation_status": IMPEDANCE_FIXTURE_READY_STATUS,
        "non_certification_statement": NON_CERTIFICATION_STATEMENT,
        "source_state": {
            "tested_git_commit": _git("rev-parse", "HEAD"),
            "tested_git_tree": _git("rev-parse", "HEAD^{tree}"),
            "branch": "fixture-test",
            "tracked_clean_at_testing": True,
            "staged_clean_at_testing": True,
            "changed_path_identity": "sha256:" + "f" * 64,
        },
        "impedance_method": {
            "method_id": "experiment1.openbci_gui_v6_0_0_beta_1_impedance_compatibility.v1",
            "status": "candidate",
            "openbci_gui": {"commit": "d8543aafe2eea9d5f1394502d88bc11f43636021"},
            "brainflow": {"commit": "bf1dbb3fe5c689bff6ac1f6f870da2f9f039aba5"},
            "gui_brainflow": {"commit": "d71b4cabe8f7bc4c1cda21a5ead404f0c56e00be"},
        },
        "readiness_statements": {
            "software_tests_passed": True,
            "passive_resistor_validation_passed": False,
            "pinned_gui_hardware_comparison_occurred": False,
            "watermelon_confirmation_occurred": False,
            "impedance_method_status": "candidate",
            "phantom_contact_policy_status": active_phantom_policy_status(),
            "technical_validation_approved": False,
            "main_experiment_blocked": True,
            "analysis_locked": True,
        },
        "test_results_digest": canonical_json_sha256(tests),
        "changed_path_audit_digest": canonical_json_sha256(changed_paths),
        "limitations": [
            "real_hardware_not_tested",
            "passive_fixture_not_tested",
            "pinned_gui_comparison_not_tested",
            "watermelon_not_tested",
            "impedance_method_candidate",
            "phantom_policy_candidate",
            "technical_validation_not_approved",
            "main_experiment_blocked",
            "analysis_locked",
        ],
    }
    _write(capsule / "test_results.v1.json", tests)
    _write(capsule / "changed_path_audit.v1.json", changed_paths)
    _write(capsule / "validation_record.v1.json", record)
    (capsule / "validation_report.md").write_text("# Fixture validation\n", encoding="utf-8")
    files = []
    for path in sorted(capsule.iterdir()):
        files.append({"path": path.name, "bytes": path.stat().st_size, "sha256": file_sha256(path)})
    inventory = {"schema_version": IMPEDANCE_FIXTURE_INVENTORY_SCHEMA, "files": files}
    inventory["capsule_digest"] = capsule_inventory_digest(inventory)
    _write(capsule / "inventory.v1.json", inventory)
    return capsule


@pytest.mark.tier1
def test_capsule_contains_complete_compact_release_validation(tmp_path):
    capsule = _build(tmp_path)
    record = json.loads((capsule / "validation_record.v1.json").read_text(encoding="utf-8"))
    environment = json.loads((capsule / "environment.v1.json").read_text(encoding="utf-8"))
    tests = json.loads((capsule / "test_results.v1.json").read_text(encoding="utf-8"))
    runs = json.loads((capsule / "run_inventory.v1.json").read_text(encoding="utf-8"))
    milestone = json.loads((capsule / "milestone_summary.v1.json").read_text(encoding="utf-8"))
    incidents = json.loads((capsule / "incidents.v1.json").read_text(encoding="utf-8"))

    assert record["non_certification_statement"] == NON_CERTIFICATION_STATEMENT
    assert record["source_state"]["tested_git_commit"] == _git("rev-parse", "HEAD")
    assert environment["dependency_lockfiles"] and environment["installed_packages"]
    assert len(tests["groups"]) == 10
    assert all(row["command"] and row["status"] == "pass" for row in tests["groups"])
    assert (runs["run_count"], runs["reversal_pair_count"], runs["epoch_count"]) == (24, 12, 2304)
    assert (runs["wireless_samples_per_epoch"], runs["sd_samples_per_epoch"]) == (1250, 2500)
    assert all(row["epoch_count"] == 96 for row in runs["runs"])
    assert milestone["source_schema_version"] == "synthetic_milestone_validation.v2"
    assert milestone["permutation_count"] == 10000
    assert len(incidents["incidents"]) == 7
    assert record["campaign_summary"]["production_eligibility"] is False
    assert record["campaign_summary"]["formal_slot_effect"] == "none"
    assert record["readiness_gates"]["main_experiment"] == "blocked"
    assert record["readiness_gates"]["technical_validation"] == "not_approved"
    assert record["readiness_gates"]["phantom_policy"] == "approved"
    assert record["readiness_gates"]["analysis"] == "locked"
    assert record["scientific_outcomes_used_for_validation"] is False


@pytest.mark.tier1
def test_capsule_projects_current_ordinary_milestone_without_sealed_reuse(tmp_path):
    capsule = _build_ordinary(tmp_path)

    verified = verify_release_validation_capsule(
        capsule, repository_root=PROJECT_ROOT
    )
    milestone = json.loads(
        (capsule / "milestone_summary.v1.json").read_text(encoding="utf-8")
    )
    record = json.loads(
        (capsule / "validation_record.v1.json").read_text(encoding="utf-8")
    )

    assert verified["status"] == "pass"
    assert milestone["evidence_shape"] == "ordinary_pipeline_test_campaign.v1"
    assert milestone["ordinary_authority_verified"] is True
    assert milestone["experiment_dataset"]["dataset_id"] == "dataset_20260815_001"
    assert "experiment_extraction" not in milestone
    assert "reuse_verification" not in milestone
    assert "experiment_dataset" in record["publication_identities"]
    assert "experiment_extraction" not in record["publication_identities"]
    assert "ordinary_authority_validation" in record["qc_safety_summary"]
    assert "reuse_validation" not in record["qc_safety_summary"]


@pytest.mark.tier1
def test_capsule_is_small_portable_and_verification_is_no_write(tmp_path):
    capsule = _build(tmp_path)
    first = verify_release_validation_capsule(capsule, repository_root=PROJECT_ROOT)
    before = _snapshot(capsule)
    relocated = tmp_path / "different-parent" / "relocated"
    shutil.copytree(capsule, relocated)
    relocated_before = _snapshot(relocated)
    second = verify_release_validation_capsule(relocated, repository_root=PROJECT_ROOT)

    assert first["capsule_digest"] == second["capsule_digest"]
    assert first["capsule_bytes"] < 50 * 1024 * 1024
    assert first["writes_performed"] is False
    assert before == _snapshot(capsule)
    assert relocated_before == _snapshot(relocated)
    canonical = "\n".join(path.read_text(encoding="utf-8") for path in capsule.glob("*.json"))
    assert str(tmp_path) not in canonical
    assert "C:\\Users\\" not in canonical


@pytest.mark.tier1
def test_impedance_fixture_successor_capsule_verifies_without_hardware_claims(tmp_path):
    capsule = _fixture_capsule(tmp_path)
    result = verify_release_validation_capsule(capsule, repository_root=PROJECT_ROOT)

    assert result["status"] == "pass"
    assert result["validation_status"] == IMPEDANCE_FIXTURE_READY_STATUS
    assert result["writes_performed"] is False

    record_path = capsule / "validation_record.v1.json"
    record = json.loads(record_path.read_text(encoding="utf-8"))
    record["readiness_statements"]["passive_resistor_validation_passed"] = True
    _write(record_path, record)
    _reseal(capsule)
    with pytest.raises(ReleaseValidationError, match="readiness statements"):
        verify_release_validation_capsule(capsule, repository_root=PROJECT_ROOT)


@pytest.mark.tier1
@pytest.mark.parametrize("suffix", [".raw", ".npy", ".h5", ".edf"])
def test_bulk_acquisition_and_numeric_files_cannot_enter_capsule(tmp_path, suffix):
    capsule = _build(tmp_path)
    (capsule / f"forbidden{suffix}").write_bytes(b"bulk")
    with pytest.raises(ReleaseValidationError):
        verify_release_validation_capsule(capsule, repository_root=PROJECT_ROOT)


@pytest.mark.tier1
def test_capsule_corruption_and_missing_required_metadata_fail_closed(tmp_path):
    capsule = _build(tmp_path)
    (capsule / "validation_report.md").write_text("corrupt", encoding="utf-8")
    with pytest.raises(ReleaseValidationError, match="identity mismatch"):
        verify_release_validation_capsule(capsule, repository_root=PROJECT_ROOT)

    capsule = _build(tmp_path / "second")
    record_path = capsule / "validation_record.v1.json"
    record = json.loads(record_path.read_text(encoding="utf-8"))
    record.pop("limitations")
    _write(record_path, record)
    _reseal(capsule)
    with pytest.raises(ReleaseValidationError, match="limitations"):
        verify_release_validation_capsule(capsule, repository_root=PROJECT_ROOT)


@pytest.mark.tier1
def test_private_paths_wrong_git_identity_and_failed_test_fail_closed(tmp_path):
    capsule = _build(tmp_path)
    record_path = capsule / "validation_record.v1.json"
    record = json.loads(record_path.read_text(encoding="utf-8"))
    record["source_state"]["branch"] = r"C:\Users\someone\private"
    _write(record_path, record)
    _reseal(capsule)
    with pytest.raises(ReleaseValidationError, match="private or absolute"):
        verify_release_validation_capsule(capsule, repository_root=PROJECT_ROOT)

    capsule = _build(tmp_path / "wrong-git")
    record_path = capsule / "validation_record.v1.json"
    record = json.loads(record_path.read_text(encoding="utf-8"))
    record["source_state"]["tested_git_commit"] = "0" * 40
    _write(record_path, record)
    _reseal(capsule)
    with pytest.raises(ReleaseValidationError, match="commit/tree"):
        verify_release_validation_capsule(capsule, repository_root=PROJECT_ROOT)

    capsule = _build(tmp_path / "failed-test")
    tests_path = capsule / "test_results.v1.json"
    tests = json.loads(tests_path.read_text(encoding="utf-8"))
    tests["groups"][0]["status"] = "fail"
    tests["groups"][0]["failed"] = 1
    _write(tests_path, tests)
    _reseal(capsule)
    with pytest.raises(ReleaseValidationError, match="did not pass"):
        verify_release_validation_capsule(capsule, repository_root=PROJECT_ROOT)


@pytest.mark.tier1
def test_builder_fails_when_hard_size_limit_is_exceeded(monkeypatch, tmp_path):
    workspace, authority = _source_workspace(tmp_path)
    monkeypatch.setattr(capsule_builder, "HARD_MAX_BYTES", 1)
    with pytest.raises(ValueError, match="hard 100 MiB"):
        capsule_builder.build_release_validation_capsule(
            workspace, authority, tmp_path / "capsule", repository_root=PROJECT_ROOT
        )
    assert HARD_MAX_BYTES == 100 * 1024 * 1024
