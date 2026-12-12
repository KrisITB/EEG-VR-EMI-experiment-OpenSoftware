from __future__ import annotations

import os
from pathlib import Path

import pytest

from eeg.testing.cleanup import (
    create_cleanup_plan,
    create_workspace_closeout,
    verify_cleanup_plan,
    verify_workspace_closeout,
)
from eeg.testing.service import TestingCampaignService as CampaignService
from eeg.testing.workspace import TestingWorkspaceError as WorkspaceError
from eeg.testing.workspace import TestingWorkspaceManager as WorkspaceManager


def _state(workspace_id: str, *, status: str = "complete") -> dict:
    return {
        "schema_version": "diagnostics_campaign_state.v1",
        "workspace_id": workspace_id,
        "purpose": "PIPELINE_TEST",
        "workflow_profile": "synthetic_single_run.v1",
        "created_at": "2026-08-01T00:00:00+00:00",
        "updated_at": "2026-08-01T01:00:00+00:00",
        "status": status,
        "preserved": True,
        "run_progress": {"completed": 0, "total": 1},
        "epoch_progress": {"completed": 95, "total": 96},
        "failures": (
            [{"type": "InjectedFailure", "message": "bounded failure"}]
            if status == "failed"
            else []
        ),
    }


def _manager(tmp_path: Path) -> WorkspaceManager:
    return WorkspaceManager(
        tmp_path / "w", production_data_root=tmp_path / "production"
    )


def test_closeout_is_compact_sealed_and_byte_stable(tmp_path: Path) -> None:
    manager = _manager(tmp_path)
    workspace = manager.create("failed-fixture", _state("failed-fixture", status="failed"))
    (workspace / "data" / "large-array.bin").write_bytes(b"x" * 4096)
    output = tmp_path / "closeouts"
    kwargs = {
        "output_root": output,
        "git_commit": "abc123",
        "dependency_identities": {"requirements": "sha256:dependency"},
        "regression_coverage": ["tests/test_testing_cleanup.py"],
        "created_at": "2026-08-01T02:00:00+00:00",
    }
    first = create_workspace_closeout(manager, "failed-fixture", **kwargs)
    manifest_path = output / "failed-fixture" / "closeout_manifest.v1.json"
    first_bytes = manifest_path.read_bytes()
    second = create_workspace_closeout(manager, "failed-fixture", **kwargs)
    assert manifest_path.read_bytes() == first_bytes
    assert first["manifest"]["closeout_id"] == second["manifest"]["closeout_id"]
    verified = verify_workspace_closeout(output, "failed-fixture")
    assert verified["manifest"]["content_policy"] == {
        "large_arrays_copied": False,
        "rendered_reports_copied": False,
        "sd_files_copied": False,
        "workspace_tree_copied": False,
    }
    assert manifest_path.stat().st_size < 16_384


def test_exact_plan_does_not_clear_preservation_and_executes_via_service(
    tmp_path: Path,
) -> None:
    manager = _manager(tmp_path)
    manager.create("failed-fixture", _state("failed-fixture", status="failed"))
    manager.create("golden-fixture", _state("golden-fixture"))
    closeout_root = tmp_path / "closeouts"
    create_workspace_closeout(
        manager,
        "failed-fixture",
        output_root=closeout_root,
        git_commit="abc123",
        dependency_identities={},
        regression_coverage=["tests/test_testing_cleanup.py"],
        created_at="2026-08-01T02:00:00+00:00",
    )
    expected = manager.inspect_cleanup_candidate("failed-fixture")["byte_count"]
    plan_ref = create_cleanup_plan(
        manager,
        target_ids=["failed-fixture"],
        retained_ids=["golden-fixture"],
        closeout_root=closeout_root,
        output_root=tmp_path / "plans",
        golden_verification={"status": "pass", "workspace_id": "golden-fixture"},
        expected_reclaim_bytes=expected,
        size_tolerance_bytes=0,
        created_at="2026-08-01T03:00:00+00:00",
    )
    assert manager.load("failed-fixture")["preserved"] is True
    plan = verify_cleanup_plan(plan_ref["plan_path"], plan_ref["seal_path"])
    assert plan["target_ids"] == ["failed-fixture"]
    assert plan["preservation_mutated"] is False
    service = CampaignService(
        workspace_root=manager.root,
        production_data_root=manager.production_data_root,
        cleanup_transaction_root=tmp_path / "transactions",
        recover_interrupted=False,
    )
    with pytest.raises(WorkspaceError, match="confirmation"):
        service.execute_cleanup_entry(
            plan_path=plan_ref["plan_path"],
            seal_path=plan_ref["seal_path"],
            workspace_id="failed-fixture",
        )
    transaction = service.execute_cleanup_entry(
        plan_path=plan_ref["plan_path"],
        seal_path=plan_ref["seal_path"],
        workspace_id="failed-fixture",
        confirmed=True,
    )
    assert transaction["status"] == "complete"
    assert not manager.path("failed-fixture").exists()
    assert manager.path("golden-fixture").is_dir()


def test_plan_refuses_inventory_drift_and_unplanned_workspace(tmp_path: Path) -> None:
    manager = _manager(tmp_path)
    manager.create("one-fixture", _state("one-fixture"))
    manager.create("two-fixture", _state("two-fixture"))
    with pytest.raises(WorkspaceError, match="exact workspace inventory"):
        create_cleanup_plan(
            manager,
            target_ids=["one-fixture"],
            retained_ids=[],
            closeout_root=tmp_path / "closeouts",
            output_root=tmp_path / "plans",
            golden_verification={"status": "pass"},
            expected_reclaim_bytes=0,
            size_tolerance_bytes=10_000,
        )


def test_legacy_authority_requires_a_sealed_plan(tmp_path: Path) -> None:
    manager = _manager(tmp_path)
    manager.create("legacy-fixture", _state("legacy-fixture"))
    state = manager.load("legacy-fixture")
    state.pop("workspace_authority")
    manager.save("legacy-fixture", state)
    with pytest.raises(WorkspaceError, match="authority"):
        manager.inspect_cleanup_candidate("legacy-fixture")
    inspection = manager.inspect_cleanup_candidate(
        "legacy-fixture", allow_legacy_authority=True
    )
    assert inspection["authority_status"] == "legacy_unverified"


@pytest.mark.skipif(os.name != "nt", reason="Win32 extended-length path contract")
def test_cleanup_inspection_supports_extended_length_paths(tmp_path: Path) -> None:
    manager = _manager(tmp_path)
    workspace = manager.create("long-path-fixture", _state("long-path-fixture"))
    deep = workspace / "data" / ("segment-" + "a" * 80) / ("segment-" + "b" * 80)
    deep = deep / ("segment-" + "c" * 80)
    os.makedirs(manager._native_path(deep))
    native_file = manager._native_path(deep / "payload.bin")
    with open(native_file, "wb") as handle:
        handle.write(b"verified")
    inspection = manager.inspect_cleanup_candidate("long-path-fixture")
    assert inspection["byte_count"] >= len(b"verified")
    manager.delete("long-path-fixture")
    assert not workspace.exists()


def test_cleanup_rejects_technical_validation_evidence(tmp_path: Path) -> None:
    manager = _manager(tmp_path)
    workspace = manager.create("technical-fixture", _state("technical-fixture"))
    (workspace / "data" / "technical-validation").mkdir(parents=True)
    with pytest.raises(WorkspaceError, match="technical-validation"):
        manager.inspect_cleanup_candidate("technical-fixture")
