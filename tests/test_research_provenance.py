from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from eeg.acquisition import FrozenAllocationRuntime
from eeg.contracts.purpose import AcquisitionPurpose
from eeg.evidence import RunBundleFinalizer
from eeg.research_provenance import (
    QC_SCHEMA,
    ResearchProvenanceError,
    ResearchProvenanceStore,
    human_attempt_id,
    human_run_id,
    verify_raw_inventory,
)


def _purpose(purpose: AcquisitionPurpose) -> dict:
    return {
        "purpose": purpose.value,
        "operator_id": "operator-test",
        "context_id": "campaign_test",
    }


def _allocate(store: ResearchProvenanceStore, run_number: int = 1, purpose=AcquisitionPurpose.MAIN_EXPERIMENT):
    allocation = FrozenAllocationRuntime().execution_snapshot(run_number, purpose)
    return store.allocate(allocation, _purpose(purpose))


def _raw_and_qc(store: ResearchProvenanceStore, state: dict, *, overall_status: str = "passed") -> dict:
    root = Path(state["run_dir"])
    wireless = root / "raw" / "wireless" / "continuous_eeg.csv"
    wireless.write_bytes(b"timestamp,CH1\n1,2\n")
    sd = root / "raw" / "sd" / "original.txt"
    sd.write_bytes(b"original-sd")
    raw = store.record_raw_files(root, [("wireless", wireless), ("sd", sd)])
    record = {
        "schema_version": QC_SCHEMA,
        "run_id": state["run_id"],
        "attempt_id": state["attempt_id"],
        "purpose": state["scientific_purpose"],
        "evaluated_at": "2026-08-08T00:00:00+00:00",
        "evaluator_version": "test-evaluator.v1",
        "input_manifest": "run_manifest.json",
        "raw_checksums": [
            {"relative_path": item["relative_path"], "byte_size": item["byte_size"], "sha256": item["sha256"]}
            for item in raw
        ],
        "hard_invariant_checks": {"channels": {"status": "passed"}},
        "threshold_checks": {},
        "impedance": {"preflight": "passed", "postflight": "passed"},
        "warnings": [],
        "errors": [],
        "overall_status": overall_status,
        "scientific_analysis_generated": False,
        "exclusion_reasons": [],
        "reviewer": "reviewer-test",
        "decision_at": "2026-08-08T00:01:00+00:00",
        "required_authorities": {"thresholds": "approved-test-authority"},
    }
    store.write_qc(root, record)
    return record


@pytest.mark.tier1
def test_data_library_projects_ordinary_attempt_for_explicit_extraction(tmp_path):
    from eeg.extraction.library import ExtractionLibraryService

    store = ResearchProvenanceStore(tmp_path)
    state = _allocate(store)
    qc = _raw_and_qc(store, state)
    store.accept(
        state["run_dir"], operator_identity="operator-test",
        reason="controlled test acceptance",
        required_authorities=qc["required_authorities"],
    )
    rows = ExtractionLibraryService(tmp_path).list_runs()
    ordinary = [row for row in rows if row.get("provenance_format") == "ordinary"]
    assert len(ordinary) == 1
    assert ordinary[0]["run_id"] == "run_001"
    assert ordinary[0]["attempt_id"] == "attempt_01"
    assert ordinary[0]["extraction_status"]["state"] == "ready"
    assert ordinary[0]["extraction_status"]["can_extract"] is True


@pytest.mark.tier1
def test_data_library_exposes_corrupt_attempt_as_nonselectable_invalid_row(tmp_path):
    from eeg.extraction.library import ExtractionLibraryService

    store = ResearchProvenanceStore(tmp_path)
    state = _allocate(store)
    Path(state["run_dir"], "run_manifest.json").write_text(
        "{not-json", encoding="utf-8"
    )

    rows = ExtractionLibraryService(tmp_path).list_runs()

    assert len(rows) == 1
    assert rows[0]["run_id"] == "run_001"
    assert rows[0]["attempt_id"] == "attempt_01"
    assert rows[0]["status"] == "invalid"
    assert rows[0]["valid"] is False
    assert rows[0]["verified"] is False
    assert rows[0]["selectable"] is False
    assert rows[0]["reason_code"] == "run_manifest_invalid"
    assert rows[0]["extraction_status"]["can_extract"] is False
    assert rows[0]["analysis_stage"]["available"] is False


def test_human_ids_and_atomic_attempt_allocation(tmp_path):
    store = ResearchProvenanceStore(tmp_path)

    def allocate_one(_):
        return _allocate(store)

    with ThreadPoolExecutor(max_workers=8) as pool:
        states = list(pool.map(allocate_one, range(12)))

    assert human_run_id(1) == "run_001"
    assert {state["run_id"] for state in states} == {"run_001"}
    assert sorted(state["attempt_id"] for state in states) == [
        human_attempt_id(index) for index in range(1, 13)
    ]
    assert len({state["run_dir"] for state in states}) == 12
    assert all(Path(state["run_dir"], "run_manifest.json").is_file() for state in states)
    assert not (tmp_path / "acquisition" / "experiment1.v1" / "attempt_registry.v1.json").exists()


def test_raw_files_are_write_once_and_checksum_verified(tmp_path):
    store = ResearchProvenanceStore(tmp_path)
    state = _allocate(store)
    root = Path(state["run_dir"])
    raw = root / "raw" / "wireless" / "continuous_eeg.csv"
    raw.write_bytes(b"original")
    inventory = store.record_raw_files(root, [("wireless", raw)])
    assert inventory[0]["relative_path"] == "raw/wireless/continuous_eeg.csv"
    assert verify_raw_inventory(root) == inventory

    raw.write_bytes(b"changed")
    with pytest.raises(ResearchProvenanceError, match="raw_integrity_failed|Write-once"):
        store.record_raw_files(root, [("wireless", raw)])
    with pytest.raises(ResearchProvenanceError, match="raw_integrity_failed"):
        verify_raw_inventory(root)


def test_sd_import_preserves_exact_bytes_and_refuses_replacement(tmp_path):
    store = ResearchProvenanceStore(tmp_path / "data")
    state = _allocate(store)
    source = tmp_path / "OpenBCI-RAW-test.txt"
    source.write_bytes(b"%OpenBCI Raw EEG Data\n1,2,3\n")
    result = store.import_sd(state["run_dir"], source, provenance="manual_upload")
    destination = Path(state["run_dir"], result["raw_file"])
    assert result["format"] == "simple_manifest"
    assert result["run_id"] == "run_001"
    assert result["attempt_id"] == "attempt_01"
    assert destination.read_bytes() == source.read_bytes()
    with pytest.raises(FileExistsError):
        store.import_sd(state["run_dir"], source, provenance="retry")


def test_new_attempt_sd_finalizer_dispatches_without_a_sealed_bundle(tmp_path, monkeypatch):
    # This test is about routing (no sealed bundle for a current-layout Run). The D-106
    # fingerprint check of the card file has its own tests; the bytes here are not a card.
    monkeypatch.setattr(
        "eeg.protocols.sd_run_match.verify_card_file_matches_run", lambda *_a, **_k: {}
    )
    data = tmp_path / "data"
    store = ResearchProvenanceStore(data)
    state = _allocate(store)
    source = tmp_path / "OpenBCI-RAW-dispatch.txt"
    source.write_bytes(b"raw-sd-dispatch")

    result = RunBundleFinalizer(data).attach_sd(
        state["run_dir"], source,
        operator_identity="operator-test", idempotency_key="dispatch-test",
    )

    assert result["format"] == "simple_manifest"
    assert result["attempt_id"] == "attempt_01"
    assert not Path(state["run_dir"], "bundle_revisions").exists()
    assert not Path(state["run_dir"], "acquisition_core").exists()


def test_impedance_evidence_is_raw_checksummed_and_referenced(tmp_path):
    store = ResearchProvenanceStore(tmp_path)
    state = _allocate(store)
    item = store.record_impedance_evidence(
        state["run_dir"], "pre", {"channels": {"CH1": {"z_kohm": 155.0}}}
    )
    manifest = store.load(state["run_dir"])
    assert item["role"] == "impedance"
    assert manifest["operational_metadata"]["impedance"]["preflight_ref"] == item["relative_path"]
    assert verify_raw_inventory(state["run_dir"])[0] == item


def test_main_acceptance_is_unique_and_same_slot_retries(tmp_path):
    store = ResearchProvenanceStore(tmp_path)
    first = _allocate(store)
    _raw_and_qc(store, first, overall_status="failed")
    assert store.state(first["run_dir"])["status"] == "QC_FAILED"

    retry = _allocate(store)
    qc = _raw_and_qc(store, retry)
    accepted = store.accept(
        retry["run_dir"],
        operator_identity="investigator",
        reason="QC reviewed",
        required_authorities=qc["required_authorities"],
    )
    assert accepted["pair_acceptance_state"] == "pending_partner"
    assert accepted["attempt"]["status"] == "QC_PASSED"
    index = store.accepted_index()
    assert index["accepted"] == {}
    assert index["pending_pair_acceptance"]
    manifest = store.load(retry["run_dir"])
    assert manifest["operational_metadata"]["disposition"] == "qc_passed"
    assert store.state(retry["run_dir"])["status"] == "QC_PASSED"

    duplicate = _allocate(store)
    with pytest.raises(
        ResearchProvenanceError,
        match="Pair acceptance member is not the current slot candidate",
    ):
        _raw_and_qc(store, duplicate)


def test_accepted_index_fails_closed_if_bound_manifest_changes(tmp_path):
    store = ResearchProvenanceStore(tmp_path)
    state = _allocate(store)
    qc = _raw_and_qc(store, state)
    store.accept(
        state["run_dir"], operator_identity="investigator", reason="reviewed",
        required_authorities=qc["required_authorities"],
    )
    path = Path(state["run_dir"], "run_manifest.json")
    manifest = json.loads(path.read_text(encoding="utf-8"))
    manifest["human_notes"]["operator_notes"] = "changed after acceptance"
    path.write_text(json.dumps(manifest), encoding="utf-8")

    with pytest.raises(
        ResearchProvenanceError,
        match="Pair acceptance member contradicts immutable attempt provenance",
    ):
        store.accepted_index()


def test_nonmain_purpose_can_never_be_accepted(tmp_path):
    store = ResearchProvenanceStore(tmp_path)
    state = _allocate(store, purpose=AcquisitionPurpose.TECHNICAL_VALIDATION)
    qc = _raw_and_qc(store, state)
    manifest = json.loads(Path(state["run_dir"], "run_manifest.json").read_text(encoding="utf-8"))
    assert manifest["scientific_identity"]["eligible_for_main_acceptance"] is False
    with pytest.raises(ResearchProvenanceError, match="non-Main"):
        store.accept(
            state["run_dir"],
            operator_identity="investigator",
            reason="must fail",
            required_authorities=qc["required_authorities"],
        )
