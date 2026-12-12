from __future__ import annotations

import json
from pathlib import Path

import pytest

from eeg.acquisition.allocation_runtime import FrozenAllocationRuntime
from eeg.acquisition.attempts import AttemptRegistry
from eeg.acquisition.purpose_state import AcquisitionPurposeController
from eeg.acquisition.study_state import Experiment1StudyState
from eeg.contracts.acquisition import (
    AllocationSlotEffect,
    DEFAULT_SEMANTIC_FRAME_RETRY_POLICY,
    HostConditionEvent,
)
from eeg.contracts.purpose import AcquisitionPurpose


def test_purpose_controller_starts_unselected_and_pipeline_confirmation_is_single_use():
    controller = AcquisitionPurposeController(challenge_ttl_s=30)
    assert controller.status()["runtime_state"] == "UNSELECTED"
    challenge = controller.select("PIPELINE_TEST")
    assert controller.status()["runtime_state"] == "UNSELECTED"
    selected = controller.confirm_pipeline_test(challenge["confirmation_token"])
    assert selected["scientific_purpose"] == "PIPELINE_TEST"
    assert selected["scientific_analysis_allowed"] is True
    assert selected["main_experiment_slot_eligible"] is False
    assert selected["required_report_markings"] == ["pipeline_test_non_scientific_v1"]
    with pytest.raises(ValueError, match="no PIPELINE_TEST"):
        controller.confirm_pipeline_test(challenge["confirmation_token"])


def test_purpose_is_immutable_while_attempt_snapshot_is_active():
    controller = AcquisitionPurposeController()
    controller.select("TECHNICAL_VALIDATION")
    snapshot = controller.snapshot_for_attempt("run-1")
    assert snapshot.to_dict()["purpose"] == "TECHNICAL_VALIDATION"
    with pytest.raises(RuntimeError, match="immutable"):
        controller.clear()
    controller.finish_attempt("run-1")
    assert controller.clear()["runtime_state"] == "UNSELECTED"


def test_main_experiment_is_blocked_before_preregistration_freeze(tmp_path):
    study = Experiment1StudyState(tmp_path)
    controller = AcquisitionPurposeController(study_state=study)
    with pytest.raises(RuntimeError, match="blocked"):
        controller.select("MAIN_EXPERIMENT")
    assert controller.status()["runtime_state"] == "UNSELECTED"

    runtime = FrozenAllocationRuntime()
    registry = AttemptRegistry(tmp_path, study_state=study)
    forged_allocation = {
        **runtime.execution_snapshot(1, AcquisitionPurpose.MAIN_EXPERIMENT),
        "consumes_formal_slot": True,
        "formal_slot_effect": "reserved",
    }
    with pytest.raises(RuntimeError, match="blocked"):
        registry.reserve(forged_allocation, {"purpose": "MAIN_EXPERIMENT"})
    assert not registry.registry_path.exists()
    assert not registry.root.exists()


def test_frozen_runtime_is_only_sequence_authority_and_nonformal_has_no_slot_effect():
    runtime = FrozenAllocationRuntime()
    snapshot = runtime.execution_snapshot(2, AcquisitionPurpose.PIPELINE_TEST)
    assert snapshot["run_number"] == 2
    assert len(snapshot["flat_sequence"]) == 96
    assert snapshot["stored_sequence_authority"] is True
    assert snapshot["seed_execution_authority"] is False
    assert snapshot["consumes_formal_slot"] is False
    assert snapshot["formal_slot_effect"] == "none"
    assert snapshot["allocation_slot_entry_digest"].startswith("sha256:")


def test_nonformal_slot_effect_cannot_consume_or_change_formal_slot():
    with pytest.raises(ValueError, match="no formal slot effect"):
        AllocationSlotEffect(
            "experiment1.v1-run-01",
            "sha256:" + "a" * 64,
            AcquisitionPurpose.TECHNICAL_VALIDATION,
            True,
            "completed",
        ).to_dict()


def test_attempt_numbers_are_purpose_aware_and_manifest_backed(tmp_path):
    runtime = FrozenAllocationRuntime()
    registry = AttemptRegistry(tmp_path)
    controller = AcquisitionPurposeController()

    controller.select("TECHNICAL_VALIDATION")
    pilot_purpose = controller.snapshot_for_attempt("reservation").to_dict()
    controller.finish_attempt("reservation")
    allocation = runtime.execution_snapshot(1, AcquisitionPurpose.TECHNICAL_VALIDATION)
    first = registry.reserve(allocation, pilot_purpose)
    second = registry.reserve(allocation, pilot_purpose)
    assert first["run_attempt_number"] == 1
    assert second["run_attempt_number"] == 2

    controller.clear()
    challenge = controller.select("PIPELINE_TEST")
    controller.confirm_pipeline_test(challenge["confirmation_token"])
    pipeline_purpose = controller.snapshot_for_attempt("reservation-2").to_dict()
    pipeline = registry.reserve(
        runtime.execution_snapshot(1, AcquisitionPurpose.PIPELINE_TEST),
        pipeline_purpose,
    )
    assert pipeline["run_attempt_number"] == 1
    assert pipeline["formal_slot_effect"] == "none"
    registry.transition(first["run_dir"], "ACQUISITION_COMPLETE")
    registry.transition(second["run_dir"], "ABORTED", reason="audit failure")
    first_manifest = json.loads(
        (Path(first["run_dir"]) / "run_manifest.json").read_text(encoding="utf-8")
    )
    assert first_manifest["schema_version"] == "experiment1_run_manifest.v1"
    assert first_manifest["scientific_identity"]["purpose"] == "TECHNICAL_VALIDATION"
    assert first_manifest["scientific_identity"]["eligible_for_main_acceptance"] is False
    assert registry.recommended_formal_slot() == 1
    assert not registry.registry_path.exists()


def test_host_condition_event_name_is_distinct_from_semantic_marker_v2():
    event = HostConditionEvent(
        "CONDITION_START", "host-1", "semantic-1", "run-1", "epoch-1",
        "90_hz", 0, 10.0, 11.0, "2026-01-01T00:00:00Z",
    ).to_dict()
    assert event["schema_version"] == "host_condition_event.v2"
    assert event["event_type"] == "CONDITION_START"


def test_semantic_retry_policy_is_one_initial_plus_one_whole_frame_retry():
    policy = DEFAULT_SEMANTIC_FRAME_RETRY_POLICY.to_dict()
    assert policy == {
        "max_frame_attempts": 2,
        "byte_retry_allowed": False,
        "reuse_semantic_event_id": True,
        "schema_version": "semantic_frame_retry_policy.v1",
    }


def test_phase7a1_schemas_are_parseable_and_distinctly_named():
    root = Path(__file__).parents[1] / "experiment_manifests" / "schemas"
    combined = json.loads((root / "phase7a1_acquisition.v1.schema.json").read_text(encoding="utf-8"))
    assert "host_condition_event" in combined["$defs"]
    assert "host_marker" not in combined["$defs"]
    for name in (
        "semantic_frame_retry_policy.v1.schema.json",
        "host_condition_event.v2.schema.json",
        "allocation_slot_effect.v1.schema.json",
        "run_evidence_lifecycle.v1.schema.json",
    ):
        assert json.loads((root / name).read_text(encoding="utf-8"))["$schema"].endswith("2020-12/schema")
