from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

import eeg.contracts.bundle_catalog as bundle_catalog_module
from eeg.acquisition.sealing import AcquisitionCoreSealer
from eeg.contracts.bundle_catalog import Phase7A1BundleCatalog
from eeg.contracts.canonical_json import file_sha256
from eeg.evidence.bundle_finalization import RunBundleFinalizer


@pytest.fixture(autouse=True)
def _isolate_finalizer_tests_from_bundle_verifier(monkeypatch):
    def verified(_data_root, run_dir, revision_dir):
        revision_root = Path(revision_dir)
        return SimpleNamespace(
            run_dir=Path(run_dir),
            revision_dir=revision_root,
            revision=json.loads((revision_root / "bundle_revision.v1.json").read_text(encoding="utf-8")),
            bundle_manifest=json.loads(
                (revision_root / "sealed_run_bundle_manifest.v1.json").read_text(encoding="utf-8")
            ),
            bundle_seal=json.loads((revision_root / "run_bundle_seal.v1.json").read_text(encoding="utf-8")),
        )

    monkeypatch.setattr(bundle_catalog_module, "verify_bundle_publication", verified)
    # This module protects bundle lifecycle/idempotency. Phase 4B marker and SD
    # parsing have dedicated tests with format-correct fixtures, so keep the
    # lifecycle fixture small and isolate that downstream boundary here.
    monkeypatch.setattr(
        RunBundleFinalizer,
        "_phase4b_result",
        lambda _self, _run_dir, _sd_path: {
            "status": "finalized",
            "evidence_status": "run_match_incomplete",
        },
    )


def _attempt(run_dir):
    return {
        "run_id": run_dir.name,
        "scientific_purpose": "PIPELINE_TEST",
        "allocation_slot_ref": "experiment1.v1-run-01",
        "allocation_slot_entry_digest": "sha256:" + "a" * 64,
        "purpose_snapshot": {
            "confirmatory_eligible": False,
            "required_report_markings": ["pipeline_test_non_scientific_v1"],
        },
    }


def _sealed_core(tmp_path):
    run_dir = tmp_path / "run-1"
    run_dir.mkdir()
    # The retained legacy writer resolves acquisition artifacts through the
    # historical runtime-manifest shape. Keep that prerequisite explicit in
    # this compatibility fixture without creating a current simple manifest.
    (run_dir / "run_manifest.json").write_text(
        json.dumps({
            "run_id": run_dir.name,
            "sources": {"lsl": {"source": "emulator"}},
            "files": {},
        }),
        encoding="utf-8",
    )
    (run_dir / "continuous_eeg.csv").write_text("lsl_timestamp,CH1\n1,2\n", encoding="utf-8")
    (run_dir / "attempt_state").mkdir()
    (run_dir / "attempt_state" / "events.v1.jsonl").write_text("{}\n", encoding="utf-8")
    seal = AcquisitionCoreSealer().seal(
        run_dir,
        manifest={"status": "stopped", "abort_reason": None},
        attempt_state=_attempt(run_dir),
    )
    return run_dir, seal


def _tree_digests(root: Path) -> dict[str, str]:
    return {
        path.relative_to(root).as_posix(): file_sha256(path)
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }


def test_core_seal_is_authoritative_awaiting_sd_and_does_not_create_r1(tmp_path):
    run_dir, seal = _sealed_core(tmp_path)
    lifecycle = json.loads((run_dir / "run_lifecycle.v1.json").read_text(encoding="utf-8"))
    assert seal["schema_version"] == "acquisition_core_seal.v1"
    assert lifecycle["state"] == "awaiting_sd"
    assert lifecycle["latest_bundle_revision_id"] is None
    assert not (run_dir / "bundle_revisions" / "r1").exists()


def test_historical_bundle_writer_is_read_only_by_default(tmp_path):
    run_dir, _ = _sealed_core(tmp_path)
    with pytest.raises(RuntimeError, match="Historical sealed attempts are read-only"):
        RunBundleFinalizer(tmp_path).finalize_without_sd(
            run_dir,
            operator_identity="operator",
            reason="must use reader only",
            confirmation=True,
            idempotency_key="read-only",
        )
    assert not (run_dir / "bundle_revisions" / "r1").exists()


def test_integrity_failure_never_publishes_a_valid_looking_core(tmp_path):
    run_dir = tmp_path / "integrity-failed"
    run_dir.mkdir()
    seal = AcquisitionCoreSealer().seal(
        run_dir,
        manifest={"status": "integrity_failed", "abort_reason": "writer_failure"},
        attempt_state=_attempt(run_dir),
    )
    assert seal["seal_status"] == "sealed_incomplete"
    assert seal["scientific_validity"] == "invalid"


def test_forged_formal_state_cannot_create_core_or_bundle_artifacts(tmp_path):
    run_dir = tmp_path / "forged-formal"
    run_dir.mkdir()
    attempt = _attempt(run_dir)
    attempt["scientific_purpose"] = "FORMAL"
    with pytest.raises(RuntimeError, match="read-only"):
        AcquisitionCoreSealer().seal(run_dir, manifest={"status": "stopped"}, attempt_state=attempt)
    assert not (run_dir / "acquisition_core").exists()

    core = run_dir / "acquisition_core"
    core.mkdir()
    (core / "acquisition_core_manifest.v1.json").write_text(
        json.dumps({"scientific_purpose": "FORMAL"}), encoding="utf-8"
    )
    with pytest.raises(RuntimeError, match="read-only"):
        RunBundleFinalizer(tmp_path, allow_legacy_test_writer=True).finalize_without_sd(
            run_dir,
            operator_identity="forger",
            reason="forged",
            confirmation=True,
            idempotency_key="forged",
        )
    assert not (run_dir / "bundle_revisions").exists()


def test_append_only_attempt_journal_is_snapshotted_not_left_mutable_in_core_inventory(tmp_path):
    run_dir, seal = _sealed_core(tmp_path)
    inventory = seal["artifact_inventory"]["artifacts"]
    assert all(not item["relative_path"].startswith("attempt_state/") for item in inventory)
    core_manifest_path = run_dir / "acquisition_core" / "acquisition_core_manifest.v1.json"
    core_digest = file_sha256(core_manifest_path)
    with (run_dir / "attempt_state" / "events.v1.jsonl").open("a", encoding="utf-8") as handle:
        handle.write('{"event":"CORE_SEALED"}\n')
    assert file_sha256(core_manifest_path) == core_digest
    core_manifest = json.loads(core_manifest_path.read_text(encoding="utf-8"))
    assert core_manifest["attempt_journal_at_seal"] == [{}]


def test_finalize_without_sd_is_explicit_idempotent_and_later_sd_is_r2(tmp_path):
    run_dir, _ = _sealed_core(tmp_path)
    finalizer = RunBundleFinalizer(tmp_path, allow_legacy_test_writer=True)
    core_before = _tree_digests(run_dir / "acquisition_core")
    r1 = finalizer.finalize_without_sd(
        run_dir,
        operator_identity="operator",
        reason="card unavailable",
        confirmation=True,
        idempotency_key="close-1",
    )
    assert r1["revision"]["revision_number"] == 1
    assert r1["manifest"]["sd_status"] == "finalized_without_sd"
    assert r1["seal"]["seal_status"] == "sealed_incomplete"
    assert r1["manifest"]["scientific_purpose"] == "PIPELINE_TEST"
    assert r1["manifest"]["confirmatory_eligible"] is False
    assert r1["manifest"]["formal_readiness"] is False
    assert r1["manifest"]["required_report_markings"] == ["pipeline_test_non_scientific_v1"]
    r1_before = _tree_digests(run_dir / "bundle_revisions" / "r1")
    assert finalizer.finalize_without_sd(
        run_dir,
        operator_identity="operator",
        reason="card unavailable",
        confirmation=True,
        idempotency_key="close-1",
    )["revision"] == r1["revision"]
    assert _tree_digests(run_dir / "acquisition_core") == core_before
    assert _tree_digests(run_dir / "bundle_revisions" / "r1") == r1_before

    sd = tmp_path / "late.csv"
    sd.write_text("sample,timestamp,CH1\n0,0.0,1\n", encoding="utf-8")
    r2 = finalizer.attach_sd(
        run_dir, sd, operator_identity="operator", idempotency_key="sd-1"
    )
    assert r2["revision"]["revision_number"] == 2
    assert r2["revision"]["parent_bundle_revision_id"] == r1["revision"]["bundle_revision_id"]
    assert r2["manifest"]["required_report_markings"] == ["pipeline_test_non_scientific_v1"]
    assert _tree_digests(run_dir / "acquisition_core") == core_before
    assert _tree_digests(run_dir / "bundle_revisions" / "r1") == r1_before
    lifecycle = json.loads((run_dir / "run_lifecycle.v1.json").read_text(encoding="utf-8"))
    assert lifecycle["latest_bundle_revision_id"] == r2["revision"]["bundle_revision_id"]
    assert lifecycle["preferred_bundle_revision_id"] is None


def test_normal_sd_path_creates_r1_directly(tmp_path):
    run_dir, _ = _sealed_core(tmp_path)
    sd = tmp_path / "normal.csv"
    sd.write_text("sample,timestamp,CH1\n0,0.0,1\n", encoding="utf-8")
    result = RunBundleFinalizer(tmp_path, allow_legacy_test_writer=True).attach_sd(
        run_dir, sd, operator_identity="operator", idempotency_key="sd-normal"
    )
    assert result["revision"]["revision_number"] == 1
    assert result["revision"]["parent_bundle_revision_id"] is None
    assert result["manifest"]["sd_status"] == "attached"


def test_failed_sd_staging_is_not_exposed_and_lifecycle_is_unchanged(tmp_path, monkeypatch):
    run_dir, _ = _sealed_core(tmp_path)
    finalizer = RunBundleFinalizer(tmp_path, allow_legacy_test_writer=True)
    sd = tmp_path / "broken.csv"
    sd.write_text("sample,timestamp,CH1\n0,0.0,1\n", encoding="utf-8")
    before = (run_dir / "run_lifecycle.v1.json").read_bytes()

    def fail_phase4b(*_args, **_kwargs):
        raise RuntimeError("injected finalization failure")

    monkeypatch.setattr(finalizer, "_phase4b_result", fail_phase4b)
    try:
        finalizer.attach_sd(run_dir, sd, operator_identity="operator", idempotency_key="failed")
    except RuntimeError as exc:
        assert "injected" in str(exc)
    else:
        raise AssertionError("injected finalization failure was not raised")
    assert (run_dir / "run_lifecycle.v1.json").read_bytes() == before
    assert not list((run_dir / "bundle_revisions").glob("r[0-9]*"))
    assert not list((run_dir / "bundle_revisions").glob(".staging-*"))


def test_retry_recovers_revision_published_before_catalog_failure(tmp_path, monkeypatch):
    run_dir, _ = _sealed_core(tmp_path)
    finalizer = RunBundleFinalizer(tmp_path, allow_legacy_test_writer=True)
    sd = tmp_path / "recover.csv"
    sd.write_text("sample,timestamp,CH1\n0,0.0,1\n", encoding="utf-8")
    original_register = Phase7A1BundleCatalog.register
    calls = 0

    def fail_first_register(self, received_run_dir, revision_dir):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RuntimeError("injected catalog failure")
        return original_register(self, received_run_dir, revision_dir)

    monkeypatch.setattr(Phase7A1BundleCatalog, "register", fail_first_register)

    with pytest.raises(RuntimeError, match="catalog failure"):
        finalizer.attach_sd(
            run_dir,
            sd,
            operator_identity="operator",
            idempotency_key="recover-attachment",
        )

    assert (run_dir / "bundle_revisions" / "r1").is_dir()
    lifecycle = json.loads((run_dir / "run_lifecycle.v1.json").read_text(encoding="utf-8"))
    assert lifecycle["state"] == "awaiting_sd"

    recovered = finalizer.attach_sd(
        run_dir,
        sd,
        operator_identity="operator",
        idempotency_key="recover-attachment",
    )

    assert recovered["outcome"] == "recovered_published_revision"
    assert recovered["revision"]["revision_number"] == 1
    assert not (run_dir / "bundle_revisions" / "r2").exists()
    lifecycle = json.loads((run_dir / "run_lifecycle.v1.json").read_text(encoding="utf-8"))
    assert lifecycle["state"] == "bundle_sealed"
    assert lifecycle["latest_bundle_revision_id"] == recovered["revision"]["bundle_revision_id"]


def test_mutable_library_metadata_cannot_change_sealed_bytes(tmp_path):
    run_dir, _ = _sealed_core(tmp_path)
    finalizer = RunBundleFinalizer(tmp_path, allow_legacy_test_writer=True)
    result = finalizer.finalize_without_sd(
        run_dir,
        operator_identity="operator",
        reason="card unavailable",
        confirmation=True,
        idempotency_key="metadata-run",
    )
    sealed_before = {
        "core": _tree_digests(run_dir / "acquisition_core"),
        "revision": _tree_digests(run_dir / "bundle_revisions" / "r1"),
    }
    metadata_path = tmp_path / "library_metadata" / f"{run_dir.name}.json"
    metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
    metadata.update({"display_name": "Audit label", "tags": ["pilot"], "notes": "mutable"})
    metadata_path.write_text(json.dumps(metadata), encoding="utf-8")
    assert result["manifest"]["scientific_purpose"] == "PIPELINE_TEST"
    assert _tree_digests(run_dir / "acquisition_core") == sealed_before["core"]
    assert _tree_digests(run_dir / "bundle_revisions" / "r1") == sealed_before["revision"]
