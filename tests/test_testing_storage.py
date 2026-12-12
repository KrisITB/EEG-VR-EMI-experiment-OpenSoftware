from __future__ import annotations

import json
from pathlib import Path

import pytest

from eeg.testing.cleanup import create_workspace_closeout
from eeg.testing.storage import (
    audit_storage,
    create_storage_cleanup_plan,
    execute_storage_cleanup_plan,
    full_reproduction_inventory,
    research_package_manifest_policy,
    source_release_hygiene,
)
from eeg.testing.workspace import TestingWorkspaceError as WorkspaceError
from eeg.testing.workspace import TestingWorkspaceManager as WorkspaceManager


def _manager(tmp_path: Path) -> WorkspaceManager:
    return WorkspaceManager(tmp_path / "w", production_data_root=tmp_path / "production")


def _state(workspace_id: str, *, status: str = "complete", preserved: bool = True) -> dict:
    return {
        "schema_version": "diagnostics_campaign_state.v1",
        "workspace_id": workspace_id,
        "purpose": "PIPELINE_TEST",
        "workflow_profile": "synthetic_single_run.v1",
        "created_at": "2026-08-04T00:00:00+00:00",
        "updated_at": "2026-08-04T01:00:00+00:00",
        "status": status,
        "preserved": preserved,
        "production_eligibility": False,
        "formal_slot_effect": "none",
        "run_progress": {"completed": 1 if status == "complete" else 0, "total": 1},
        "failures": [{"type": "FixtureFailure", "message": "reviewed"}] if status == "failed" else [],
    }


def _audit(manager: WorkspaceManager, tmp_path: Path) -> dict:
    return audit_storage(manager, repository_root=tmp_path)


def test_no_write_audit_creates_no_files_and_attributes_workspace_size(tmp_path: Path) -> None:
    manager = _manager(tmp_path)
    workspace = manager.create("size-fixture", _state("size-fixture"))
    (workspace / "data" / "payload.bin").write_bytes(b"x" * 1234)
    before = sorted(str(path.relative_to(tmp_path)) for path in tmp_path.rglob("*"))
    result = _audit(manager, tmp_path)
    after = sorted(str(path.relative_to(tmp_path)) for path in tmp_path.rglob("*"))
    assert before == after
    row = result["workspaces"][0]
    assert row["logical_bytes"] >= 1234
    assert row["cleanup_eligible"] is True


def test_protected_workspace_ids_are_not_traversed(tmp_path: Path, monkeypatch) -> None:
    manager = _manager(tmp_path)
    protected = manager.root / "d24"
    protected.mkdir(parents=True)
    (protected / "do-not-read.txt").write_text("sentinel", encoding="utf-8")
    original = manager.load

    def guarded(workspace_id: str) -> dict:
        assert workspace_id != "d24"
        return original(workspace_id)

    monkeypatch.setattr(manager, "load", guarded)
    result = _audit(manager, tmp_path)
    assert result["workspaces"] == []
    assert any("d24" in row["path"] for row in result["protected_paths_not_traversed"])


@pytest.mark.parametrize(
    ("field", "value"),
    [("production_eligibility", True), ("formal_slot_effect", "reserved")],
)
def test_production_and_formal_slot_authority_are_never_cleanup_safe(
    tmp_path: Path, field: str, value: object
) -> None:
    manager = _manager(tmp_path)
    state = _state("authority-fixture")
    state[field] = value
    manager.create("authority-fixture", state)
    row = _audit(manager, tmp_path)["workspaces"][0]
    assert row["cleanup_eligible"] is False
    assert row["cleanup_disposition"] == "retain_authoritative"


@pytest.mark.parametrize("evidence", ["main-experiment", "technical-validation"])
def test_scientific_or_technical_evidence_fails_closed(tmp_path: Path, evidence: str) -> None:
    manager = _manager(tmp_path)
    workspace = manager.create("evidence-fixture", _state("evidence-fixture"))
    (workspace / "data" / evidence).mkdir(parents=True)
    row = _audit(manager, tmp_path)["workspaces"][0]
    assert row["cleanup_eligible"] is False
    assert row["cleanup_disposition"] == "ambiguous_stop"


def test_retained_reference_prevents_cleanup(tmp_path: Path) -> None:
    manager = _manager(tmp_path)
    manager.create("referenced-fixture", _state("referenced-fixture"))
    authority = tmp_path / "retained" / "software_readiness"
    authority.mkdir(parents=True)
    (authority / "authority.json").write_text(
        json.dumps({"workspace_id": "referenced-fixture"}), encoding="utf-8"
    )
    row = _audit(manager, tmp_path)["workspaces"][0]
    assert row["reference_count"] == 1
    assert row["cleanup_disposition"] == "retain_authoritative"


def test_active_and_successful_release_candidate_are_retained(tmp_path: Path) -> None:
    manager = _manager(tmp_path)
    active = _state("active-fixture", status="running")
    manager.create("active-fixture", active)
    release = _state("release-fixture")
    release["release_candidate_validation"] = True
    manager.create("release-fixture", release)
    rows = {row["workspace_id"]: row for row in _audit(manager, tmp_path)["workspaces"]}
    assert rows["active-fixture"]["cleanup_eligible"] is False
    assert rows["release-fixture"]["cleanup_disposition"] == "retain_historical_reference"


def test_successful_release_candidate_is_cleanup_safe_only_after_verified_capsule_migration(
    monkeypatch, tmp_path: Path
) -> None:
    manager = _manager(tmp_path)
    release = _state("migrated-fixture")
    release["release_candidate_validation"] = True
    manager.create("migrated-fixture", release)
    monkeypatch.setattr(
        "eeg.testing.storage._verified_workspace_migration",
        lambda _root, workspace_id: (
            {"capsule": "retained/software_release_validation/capsules/current"}
            if workspace_id == "migrated-fixture"
            else None
        ),
    )

    row = _audit(manager, tmp_path)["workspaces"][0]

    assert row["cleanup_disposition"] == "cleanup_safe"
    assert row["lifecycle_class"] == "expanded_validation_workspace"
    assert "verified compact capsule" in row["cleanup_reason"]


def test_failed_unreferenced_workspace_requires_closeout_then_exactly_deletes(
    tmp_path: Path,
) -> None:
    manager = _manager(tmp_path)
    target = manager.create("failed-fixture", _state("failed-fixture", status="failed"))
    retained = manager.create("other-fixture", _state("other-fixture"))
    (target / "data" / "payload.bin").write_bytes(b"x" * 4096)
    closeouts = tmp_path / "closeouts"
    create_workspace_closeout(
        manager,
        "failed-fixture",
        output_root=closeouts,
        git_commit="fixture",
        dependency_identities={},
        regression_coverage=["tests/test_testing_storage.py"],
    )
    audit = _audit(manager, tmp_path)
    plan_path = tmp_path / "plan.json"
    plan = create_storage_cleanup_plan(
        audit,
        output_path=plan_path,
        target_ids=["failed-fixture"],
        closeout_root=closeouts,
    )
    assert manager.load("failed-fixture")["preserved"] is True
    result = execute_storage_cleanup_plan(
        manager,
        repository_root=tmp_path,
        plan_path=plan_path,
        output_path=tmp_path / "execution.json",
    )
    assert not target.exists()
    assert retained.exists()
    assert result["reclaimed_bytes"] == plan["expected_reclaimed_bytes"]
    assert (closeouts / "failed-fixture" / "closeout_manifest.v1.json").is_file()


def test_plan_execution_blocks_workspace_drift(tmp_path: Path) -> None:
    manager = _manager(tmp_path)
    workspace = manager.create("drift-fixture", _state("drift-fixture"))
    plan_path = tmp_path / "plan.json"
    create_storage_cleanup_plan(
        _audit(manager, tmp_path), output_path=plan_path, target_ids=["drift-fixture"]
    )
    (workspace / "data" / "late.bin").write_bytes(b"changed")
    with pytest.raises(WorkspaceError, match="drifted"):
        execute_storage_cleanup_plan(
            manager,
            repository_root=tmp_path,
            plan_path=plan_path,
            output_path=tmp_path / "execution.json",
        )
    assert workspace.is_dir()


def test_symlink_escape_fails_closed_when_supported(tmp_path: Path) -> None:
    manager = _manager(tmp_path)
    workspace = manager.create("link-fixture", _state("link-fixture"))
    outside = tmp_path / "outside"
    outside.mkdir()
    try:
        link = workspace / "data" / "escape"
        link.symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("symlink creation is unavailable")
    row = _audit(manager, tmp_path)["workspaces"][0]
    assert row["cleanup_eligible"] is False
    assert outside.is_dir()


def test_research_manifest_policy_excludes_internal_workspaces() -> None:
    policy = research_package_manifest_policy()
    assert policy["internal_workspace_paths_included"] is False
    assert ".w/" in policy["excluded_prefixes"]


def test_full_reproduction_inventory_reports_limits_and_overlap(tmp_path: Path) -> None:
    package = tmp_path / "package"
    package.mkdir()
    (package / "one.txt").write_bytes(b"one")
    result = full_reproduction_inventory(
        [package], overlap_digests={"sha256:same": ["research", "reproduction"]}
    )
    assert result["total_bytes"] == 3
    assert result["largest_file"]["bytes"] == 3
    assert result["every_file_below_5_gib"] is True
    assert result["content_overlap"][0]["packages"] == ["reproduction", "research"]


def test_source_release_hygiene_rejects_workspace_and_oversized_tracking(
    tmp_path: Path,
) -> None:
    import subprocess

    subprocess.run(["git", "init"], cwd=tmp_path, check=True, capture_output=True)
    (tmp_path / ".w").mkdir()
    (tmp_path / ".w" / "payload.bin").write_bytes(b"x")
    (tmp_path / "large.bin").write_bytes(b"x" * 32)
    subprocess.run(["git", "add", "-f", ".w/payload.bin", "large.bin"], cwd=tmp_path, check=True)
    result = source_release_hygiene(tmp_path, size_threshold_bytes=16)
    assert result["status"] == "fail"
    reasons = {reason for row in result["violations"] for reason in row["reasons"]}
    assert "generated_or_evidence_root" in reasons
    assert "oversized_tracked_file" in reasons
