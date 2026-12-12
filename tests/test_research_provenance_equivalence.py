"""Controlled Wave 1 old/new equivalence at the migrated QC boundary."""

from __future__ import annotations

from copy import deepcopy

from eeg.acquisition import FrozenAllocationRuntime
from eeg.operational_qc.main_run import evaluate_main_run_operational_qc
from tests.test_main_run_operational_qc import (
    approved_test_method_authority,
    complete_evidence,
    phantom_authority,
    threshold_authority,
)


def _evaluate(evidence: dict, slot: dict) -> dict:
    return evaluate_main_run_operational_qc(
        evidence,
        expected_slot=slot,
        threshold_authority=threshold_authority(),
        phantom_impedance_authority=phantom_authority(),
        impedance_method_authority=approved_test_method_authority(),
        allow_test_only_authority=True,
        allow_test_only_phantom_policy=True,
        allow_test_only_impedance_method=True,
        isolated_test=True,
    )


def test_old_and_new_provenance_produce_identical_qc_decisions_and_counts():
    slot = FrozenAllocationRuntime().slot(7)
    legacy = complete_evidence(slot, run_id="legacy-attempt-7")
    simple = complete_evidence(slot, run_id="run_007", attempt_id="attempt_02")

    legacy_result = _evaluate(deepcopy(legacy), slot)
    simple_result = _evaluate(deepcopy(simple), slot)

    assert simple_result["overall_status"] == legacy_result["overall_status"] == "passed"
    assert simple_result["hard_invariant_checks"] == legacy_result["hard_invariant_checks"]
    assert simple_result["threshold_checks"] == legacy_result["threshold_checks"]
    assert simple_result["summary"] == legacy_result["summary"] == {
        "epochs": 96,
        "conditions": {"72": 24, "80": 24, "90": 24, "120": 24},
        "wireless_samples_exact": True,
        "sd_samples_exact": True,
        "channels": 16,
    }
    assert [row["condition_hz"] for row in simple["epochs"]] == slot["flat_sequence"]
    assert [row["condition_hz"] for row in legacy["epochs"]] == slot["flat_sequence"]


def test_old_and_new_provenance_reject_the_same_sample_count_change():
    slot = FrozenAllocationRuntime().slot(8)
    legacy = complete_evidence(slot, run_id="legacy-attempt-8")
    simple = complete_evidence(slot, run_id="run_008", attempt_id="attempt_01")
    legacy["epochs"][19]["sd"]["sample_count"] = 2499
    simple["epochs"][19]["sd"]["sample_count"] = 2499

    legacy_result = _evaluate(legacy, slot)
    simple_result = _evaluate(simple, slot)

    assert simple_result["overall_status"] == legacy_result["overall_status"] == "failed"
    assert (
        simple_result["hard_invariant_checks"]["sd_sample_counts"]
        == legacy_result["hard_invariant_checks"]["sd_sample_counts"]
    )
    assert simple_result["blocking_failures"] == legacy_result["blocking_failures"]
