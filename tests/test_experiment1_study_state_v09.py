from __future__ import annotations

import json
from pathlib import Path

import pytest

from tests.freeze_record_helpers import complete_unlock_facts, frozen_record_refs, unlock_record_from_facts
from eeg.acquisition.allocation_runtime import FrozenAllocationRuntime
from eeg.acquisition.attempts import AttemptRegistry
from eeg.acquisition.study_state import Experiment1StudyState
from eeg.contracts.purpose import AcquisitionPurpose, normalize_acquisition_purpose
from eeg.contracts.study_state import (
    StudyStateError,
)
from eeg.research_provenance import QC_SCHEMA


COMMIT = "1" * 40
DIGEST = "sha256:" + ("2" * 64)


def _acceptance_evidence(qc_ref: str = "qc:1") -> dict:
    return {
        "schema_version": "main_experiment_run_acceptance_evidence.v1",
        "paired_processable_epochs": 96,
        "processable_epochs_by_condition": {"72": 24, "80": 24, "90": 24, "120": 24},
        "wireless_evidence_valid": True,
        "sd_evidence_valid": True,
        "valid_channel_ids": [f"CH{index}" for index in range(1, 17)],
        "sample_contracts_valid": True,
        "missing_primary_run_cells": 0,
        "unrecoverable_packet_or_row_discontinuities": 0,
        "rail_or_saturation_observed": False,
        "marker_ambiguity_or_conflict_observed": False,
        "synchronization_within_frozen_thresholds": True,
        "refresh_adherence_valid": True,
        "acquisition_seal_ref": "acquisition-seal:1",
        "bundle_seal_ref": "bundle-seal:1",
        "extraction_seal_ref": "extraction-seal:1",
        "qc_seal_ref": "qc-seal:1",
        "qc_publication_ref": qc_ref,
    }


def _freeze(store: Experiment1StudyState) -> None:
    store.transition(
        "technical_validation",
        reason="begin approved technical validation",
        software_commit=COMMIT,
        record_refs={},
    )
    store.transition(
        "preregistration_frozen",
        reason="freeze final preregistration and software",
        software_commit=COMMIT,
        record_refs=frozen_record_refs(COMMIT, frozen_at="2026-07-30T12:00:00Z"),
    )


def _accept_new_attempt(registry: AttemptRegistry, attempt: dict, qc_ref: str) -> None:
    root = Path(attempt["run_dir"])
    wireless = root / "raw" / "wireless" / "continuous_eeg.csv"
    sd = root / "raw" / "sd" / "original.txt"
    wireless.write_bytes(b"wireless")
    sd.write_bytes(b"sd")
    raw = registry.provenance.record_raw_files(
        root, [("wireless", wireless), ("sd", sd)]
    )
    authorities = {"test_authority": qc_ref}
    registry.provenance.write_qc(root, {
        "schema_version": QC_SCHEMA,
        "run_id": attempt["run_id"],
        "attempt_id": attempt["attempt_id"],
        "purpose": "MAIN_EXPERIMENT",
        "evaluated_at": "2026-08-08T00:00:00+00:00",
        "evaluator_version": "study-state-test.v1",
        "input_manifest": "run_manifest.json",
        "raw_checksums": [
            {"relative_path": item["relative_path"], "byte_size": item["byte_size"], "sha256": item["sha256"]}
            for item in raw
        ],
        "hard_invariant_checks": {},
        "threshold_checks": {},
        "impedance": {},
        "warnings": [],
        "errors": [],
        "overall_status": "passed",
        "scientific_analysis_generated": False,
        "exclusion_reasons": [],
        "reviewer": "test",
        "decision_at": "2026-08-08T00:01:00+00:00",
        "required_authorities": authorities,
    })
    registry.provenance.accept(
        root, operator_identity="test", reason="study-state test",
        required_authorities=authorities,
    )


def test_current_purpose_vocabulary_rejects_historical_literals():
    assert [item.value for item in AcquisitionPurpose] == [
        "PIPELINE_TEST",
        "TECHNICAL_VALIDATION",
        "MAIN_EXPERIMENT",
    ]
    with pytest.raises(ValueError):
        normalize_acquisition_purpose("TECHNICAL_PILOT")
    with pytest.raises(ValueError):
        normalize_acquisition_purpose("FORMAL")


def test_transition_journal_is_ordered_persisted_and_fail_closed(tmp_path):
    store = Experiment1StudyState(tmp_path)
    assert store.status()["study_phase"] == "development"
    with pytest.raises(StudyStateError, match="not allowed"):
        store.transition(
            "analysis_unlocked",
            reason="skip",
            software_commit=COMMIT,
            record_refs={},
        )
    with pytest.raises(StudyStateError) as malformed_commit:
        store.transition(
            "technical_validation",
            reason="invalid commit",
            software_commit="z" * 40,
            record_refs={},
        )
    assert malformed_commit.value.code == "study_transition_software_commit_invalid"
    _freeze(store)
    current = json.loads(store.current_path.read_text(encoding="utf-8"))
    events = [
        json.loads(line)
        for line in store.journal_path.read_text(encoding="utf-8").splitlines()
    ]
    assert current["study_phase"] == "preregistration_frozen"
    assert current["revision"] == 2
    assert [(item["previous_state"], item["new_state"]) for item in events] == [
        ("development", "technical_validation"),
        ("technical_validation", "preregistration_frozen"),
    ]
    # pm154: no methodology digest is required, so none is recorded by default.
    assert all(item["methodology_digest"] is None for item in events)
    assert all(item["state_policy_version"] == "experiment1_study_state.v1" for item in events)


def test_first_main_reservation_locks_root_and_same_slot_retries(tmp_path):
    store = Experiment1StudyState(tmp_path)
    _freeze(store)
    registry = AttemptRegistry(tmp_path, study_state=store)
    allocation = FrozenAllocationRuntime()
    slot1 = allocation.execution_snapshot(1, AcquisitionPurpose.MAIN_EXPERIMENT)
    purpose = {
        "purpose": "MAIN_EXPERIMENT",
        "required_report_markings": [],
        "scientific_analysis_allowed": True,
        "main_experiment_slot_eligible": True,
    }
    first = registry.reserve(slot1, purpose)
    assert store.status()["study_phase"] == "collection_active"
    with pytest.raises(StudyStateError) as blocked:
        store.assert_acquisition_allowed("PIPELINE_TEST")
    assert blocked.value.code == "production_collection_acquisition_locked"
    with pytest.raises(StudyStateError) as analysis_blocked:
        store.assert_scientific_analysis_allowed("PIPELINE_TEST")
    assert (
        analysis_blocked.value.code
        == "scientific_analysis_blocked_during_collection"
    )
    registry.transition(first["run_dir"], "REJECTED", reason="QC failed")
    assert registry.recommended_main_experiment_slot() == 1
    with pytest.raises(RuntimeError, match="slot 01"):
        registry.reserve(
            allocation.execution_snapshot(2, AcquisitionPurpose.MAIN_EXPERIMENT),
            purpose,
        )
    retry = registry.reserve(slot1, purpose)
    with pytest.raises(RuntimeError, match="atomic accepted-attempt"):
        registry.transition(retry["run_dir"], "ACCEPTED", qc_publication_ref="qc:1")
    _accept_new_attempt(registry, retry, "qc:1")
    assert registry.recommended_main_experiment_slot() == 2
    assert registry.accepted_main_experiment_attempt_records() == []
    assert registry.provenance.state(retry["run_dir"])["status"] == "QC_PASSED"


def test_collection_lock_is_root_scoped_and_even_slot_must_retry(tmp_path):
    production = Experiment1StudyState(tmp_path / "production")
    _freeze(production)
    registry = AttemptRegistry(tmp_path / "production", study_state=production)
    allocation = FrozenAllocationRuntime()
    purpose = {
        "purpose": "MAIN_EXPERIMENT",
        "required_report_markings": [],
        "scientific_analysis_allowed": True,
        "main_experiment_slot_eligible": True,
    }
    odd = registry.reserve(allocation.execution_snapshot(1, AcquisitionPurpose.MAIN_EXPERIMENT), purpose)
    _accept_new_attempt(registry, odd, "qc:odd")
    even = registry.reserve(allocation.execution_snapshot(2, AcquisitionPurpose.MAIN_EXPERIMENT), purpose)
    registry.transition(even["run_dir"], "REJECTED", reason="even slot QC failed")
    assert registry.recommended_main_experiment_slot() == 2
    with pytest.raises(RuntimeError, match="slot 02"):
        registry.reserve(
            allocation.execution_snapshot(3, AcquisitionPurpose.MAIN_EXPERIMENT),
            purpose,
        )
    isolated = Experiment1StudyState(tmp_path / "isolated")
    assert isolated.assert_acquisition_allowed("PIPELINE_TEST") is AcquisitionPurpose.PIPELINE_TEST
    assert isolated.status()["study_phase"] == "development"


def test_collection_complete_requires_exact_24_then_explicit_unlock(tmp_path):
    store = Experiment1StudyState(tmp_path)
    _freeze(store)
    store.enter_for_first_reservation(
        "MAIN_EXPERIMENT",
        allocation_slot_ref="experiment1.v1-run-01",
    )
    with pytest.raises(StudyStateError) as incomplete:
        store.transition(
            "collection_complete",
            reason="invalid incomplete set",
            software_commit=COMMIT,
            record_refs={
                "accepted_main_experiment_slots": ["experiment1.v1-run-01"],
                "collection_completion_record": "completion:bad",
                "completed_experiment_extraction": "extraction:bad",
                "unresolved_current_slot_attempt": False,
                "accepted_main_experiment_attempt_records": [],
                "odd_even_reversal_verification": "reversal-verification:bad",
                "frozen_sequence_verification": "sequence-verification:bad",
                "required_seal_verification": "seal-verification:bad",
            },
        )
    # PM pm162: exactly the planned slots (24 here: no planned count configured).
    assert incomplete.value.code == "collection_complete_exact_planned_required"
    slots = [f"experiment1.v1-run-{index:02d}" for index in range(1, 25)]
    attempt_records = [
        {
            "run_slot_id": slot,
            "run_id": f"{slot}-main-a0001",
            "acceptance_evidence_digest": DIGEST,
        }
        for slot in slots
    ]
    with pytest.raises(StudyStateError) as unresolved_assertion_missing:
        store.transition(
            "collection_complete",
            reason="missing explicit unresolved-attempt assertion",
            software_commit=COMMIT,
            record_refs={
                "accepted_main_experiment_slots": slots,
                "collection_completion_record": "completion:1",
                "completed_experiment_extraction": "extraction:24",
            },
        )
    assert unresolved_assertion_missing.value.code == "study_transition_records_missing"
    store.transition(
        "collection_complete",
        reason="all frozen slots accepted and sealed",
        software_commit=COMMIT,
        record_refs={
            "accepted_main_experiment_slots": slots,
            "collection_completion_record": "completion:1",
            "completed_experiment_extraction": "extraction:24",
            "unresolved_current_slot_attempt": False,
            "accepted_main_experiment_attempt_records": attempt_records,
            "odd_even_reversal_verification": "reversal-verification:1",
            "frozen_sequence_verification": "sequence-verification:1",
            "required_seal_verification": "seal-verification:1",
        },
    )
    with pytest.raises(StudyStateError) as locked:
        store.assert_scientific_analysis_allowed("MAIN_EXPERIMENT")
    assert locked.value.code == "main_experiment_scientific_analysis_locked"
    store.transition(
        "analysis_unlocked",
        reason="explicit post-collection unlock",
        software_commit=COMMIT,
        # pm144: the unlock record is computed by the software (no typed values).
        record_refs=unlock_record_from_facts(complete_unlock_facts(store.current())),
    )
    assert store.assert_scientific_analysis_allowed("MAIN_EXPERIMENT") is AcquisitionPurpose.MAIN_EXPERIMENT
    with pytest.raises(StudyStateError) as permanent:
        store.assert_scientific_analysis_allowed("TECHNICAL_VALIDATION")
    assert permanent.value.code == "technical_validation_scientific_analysis_blocked"
