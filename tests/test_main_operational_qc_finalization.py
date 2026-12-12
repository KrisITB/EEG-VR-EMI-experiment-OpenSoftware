from __future__ import annotations

from copy import deepcopy
from pathlib import Path

import pytest

from eeg.acquisition.allocation_runtime import FrozenAllocationRuntime
from eeg.acquisition.attempts import AttemptRegistry
from eeg.acquisition.study_state import Experiment1StudyState
from eeg.contracts.canonical_json import canonical_json_sha256
from eeg.contracts.purpose import AcquisitionPurpose
from eeg.impedance_method_authority import load_active_impedance_method_authority
from eeg.operational_qc.automation import (
    auto_publish_finalized_run_outputs,
    reconcile_main_operational_qc,
)
from eeg.operational_qc.main_run import (
    MainRunOperationalQCError,
    MainRunProgression,
)
from eeg.phantom_impedance_policy import load_active_phantom_impedance_policy
from eeg.study_config import fingerprint as compute_study_config_fingerprint
from eeg.technical_validation.refresh_settling import METHOD_ID as REFRESH_SETTLING_METHOD_ID
from eeg.technical_validation.refresh_settling import (
    RESULT_SCHEMA as REFRESH_SETTLING_RESULT_SCHEMA,
)
from tests.impedance_v2_fixtures import scan_v2
from tests.test_main_run_operational_qc import (
    _freeze,
    add_simple_raw,
    complete_evidence,
    threshold_authority,
)


def _production_threshold(*, config_fingerprint: str | None = None) -> dict:
    """D-26 stage 2 (round 20 item 1): the new bare threshold-set shape,
    built the same way :func:`build_threshold_set` does -- this file's own
    fixture stays self-built (rather than importing `build_threshold_set`
    directly) so it keeps exercising `validate_operational_threshold_authority`'s
    real shape checks, matching `tests/test_main_run_operational_qc.py`'s own
    `threshold_authority()` fixture."""

    value = threshold_authority()
    value.update(
        schema_version="experiment1_operational_qc_threshold_set.v1",
        config_fingerprint=config_fingerprint or compute_study_config_fingerprint(),
    )
    value["authority_digest"] = canonical_json_sha256(
        {key: item for key, item in value.items() if key != "authority_digest"}
    )
    return value


def _frozen_authorities(label: str = "p1") -> dict:
    fingerprint = compute_study_config_fingerprint()
    threshold = _production_threshold(config_fingerprint=fingerprint)
    method = load_active_impedance_method_authority()
    phantom = load_active_phantom_impedance_policy()
    method_approval = {
        "kind": "impedance_method", "approval_id": f"method-{label}",
        "method_id": method["method_id"], "candidate_digest": method["digest"],
        "current": True,
    }
    phantom_approval = {
        "kind": "phantom_contact_policy", "approval_id": f"phantom-{label}",
        "policy_id": phantom["policy_id"], "candidate_digest": phantom["digest"],
        "approved_values": {
            "preflight_absolute_max": 500.0,
            "postflight_absolute_max": 500.0,
            "within_scan_max_to_median_ratio": 3.0,
            "postflight_to_preflight_max_ratio": 2.0,
            "rail_and_saturation_rule": "fail_if_any_railing_or_saturation",
        },
        "current": True,
    }
    snapshot = {
        # Real shape: this must match exactly what
        # MainExperimentAuthority._attempt_authority_snapshot() (the only
        # producer) actually emits -- v3 (round 20 item 1, D-26 stage 2:
        # operational_qc_approval is retired along with the old
        # investigator-approved authority-document builder; the threshold
        # set is now built straight from config/study_config.yaml plus this
        # module's own constant direction/unit table) -- not a stale
        # hand-picked subset (round-13 item 1's own lesson, still followed).
        "schema_version": "main_attempt_operational_authorities.v3",
        "operational_qc_thresholds": threshold,
        "impedance_method_approval": method_approval,
        "impedance_measurement_method": method,
        "phantom_contact_policy_approval": phantom_approval,
        "phantom_contact_policy": phantom,
        "refresh_settling_approval": {
            "kind": "refresh_settling", "approval_id": f"settling-{label}",
            "approved_value_s": 2.0, "current": True,
        },
        "approved_refresh_stabilization_s": 2.0,
        "refresh_settling_method_id": REFRESH_SETTLING_METHOD_ID,
        "refresh_settling_result_schema": REFRESH_SETTLING_RESULT_SCHEMA,
        "config_fingerprint": fingerprint,
        "technical_validation_set": {
            "kind": "technical_validation_set", "approval_id": f"technical-{label}",
            "selected_records": {
                "software_applicability": "software_applicability_current",
                "impedance_method": f"method-{label}",
                "phantom_contact_policy": f"phantom-{label}",
                "refresh_settling": f"settling-{label}",
            },
            "current": True,
        },
    }
    snapshot["authority_set_digest"] = canonical_json_sha256(snapshot)
    return snapshot


def _attempt(tmp_path: Path, *, authorities: dict | None = None):
    data = tmp_path / "data"
    study = Experiment1StudyState(data)
    _freeze(study)
    allocation = FrozenAllocationRuntime()
    registry = AttemptRegistry(data, study_state=study)
    purpose = {
        "purpose": "MAIN_EXPERIMENT",
        "required_report_markings": [],
        "scientific_analysis_allowed": True,
        "main_experiment_slot_eligible": True,
    }
    if authorities is not None:
        purpose["operational_authorities"] = deepcopy(authorities)
    attempt = registry.reserve(
        allocation.execution_snapshot(1, AcquisitionPurpose.MAIN_EXPERIMENT), purpose
    )
    add_simple_raw(registry, attempt)
    registry.transition(attempt["run_dir"], "SD_ATTACHED")
    evidence = complete_evidence(
        allocation.slot(1), run_id=attempt["run_id"], attempt_id=attempt["attempt_id"]
    )
    evidence["phantom_impedance_scans"] = {
        "preflight": scan_v2(
            attempt["run_id"], "preflight", attempt_id=attempt["attempt_id"],
            # D2: a scan states the method record's status (Phantom QC compares them).
            method_status=load_active_impedance_method_authority()["status"],
        ),
        "postflight": scan_v2(
            attempt["run_id"], "postflight", attempt_id=attempt["attempt_id"],
            method_status=load_active_impedance_method_authority()["status"],
        ),
    }
    return data, study, allocation, registry, attempt, evidence


def _attach(attempt: dict) -> dict:
    return {
        "status": "complete", "format": "simple_manifest",
        "run_id": attempt["run_id"], "attempt_id": attempt["attempt_id"],
        "scientific_purpose": "MAIN_EXPERIMENT",
        "run_manifest": str(Path(attempt["run_dir"]) / "run_manifest.json"),
    }


def test_sd_finalization_publishes_frozen_qc_and_acceptance_advances_once(tmp_path, monkeypatch):
    frozen = _frozen_authorities("p1")
    data, study, allocation, registry, attempt, evidence = _attempt(
        tmp_path, authorities=frozen
    )
    monkeypatch.setattr(
        "eeg.operational_qc.automation.derive_main_operational_qc_evidence",
        lambda _attempt_dir: deepcopy(evidence),
    )
    publication = auto_publish_finalized_run_outputs(
        _attach(attempt), data_root=data, attempt_registry=registry,
    )
    assert publication["status"] == "complete"
    assert publication["result"]["overall_status"] == "passed"
    assert publication["threshold_authority"]["schema_version"] == (
        "experiment1_operational_qc_threshold_set.v1"
    )
    assert Path(attempt["run_dir"], "qc.json").is_file()
    assert publication["qc"]["authority_records"]["attempt_authorities"] == frozen
    # Round-13 item 1: a real (v2) attempt-bound authority snapshot must
    # surface a non-null provenance digest in the published QC record --
    # this was silently null because the validator still hard-required the
    # dead v1 literal against the only schema the real producer ever emits.
    assert publication["qc"]["required_authorities"]["attempt_authority_set"] == (
        frozen["authority_set_digest"]
    )
    assert publication["qc"]["required_authorities"]["attempt_authority_set"] is not None
    assert registry.recommended_main_experiment_slot() == 1

    accepted = MainRunProgression(
        attempt_registry=registry, frozen_allocation=allocation, study_state=study
    ).accept(
        run_id=attempt["run_id"], qc_publication_path=publication["path"],
        operator_identity="isolated-test", reason="authoritative QC passed",
    )
    assert accepted["next_slot"] == 2
    assert registry.recommended_main_experiment_slot() == 2

    repeated = auto_publish_finalized_run_outputs(
        _attach(attempt), data_root=data, attempt_registry=registry
    )
    assert repeated["status"] == "complete"
    assert repeated["reused"] is True
    assert repeated["manifest"]["publication_id"] == publication["manifest"]["publication_id"]
    assert registry.recommended_main_experiment_slot() == 2


def test_missing_frozen_policy_is_not_evaluable_and_slot_does_not_advance(tmp_path):
    data, _study, _allocation, registry, attempt, _evidence = _attempt(tmp_path)
    publication = auto_publish_finalized_run_outputs(
        _attach(attempt), data_root=data, attempt_registry=registry
    )
    assert publication["result"]["overall_status"] == "not_evaluable"
    assert registry.recommended_main_experiment_slot() == 1
    assert registry.main_experiment_attempt_state(attempt["run_id"])["status"] == "QC_NOT_EVALUABLE"


def test_present_but_tampered_frozen_authorities_fails_loud(tmp_path, monkeypatch):
    """A present-but-invalid attempt-bound snapshot must never be swallowed.

    Round-13 item 1: only a genuinely *absent* frozen snapshot (the test
    above) is legitimately "not evaluable". A snapshot that is present but
    fails validation (here: a tampered authority_set_digest) is a real
    provenance defect for a MAIN_EXPERIMENT attempt and must propagate as a
    hard failure, never get downgraded into a not_evaluable result with a
    null attempt_authority_set digest.
    """

    frozen = _frozen_authorities("p1")
    frozen["authority_set_digest"] = "0" * 64  # tampered
    data, _study, _allocation, registry, attempt, evidence = _attempt(
        tmp_path, authorities=frozen
    )
    monkeypatch.setattr(
        "eeg.operational_qc.automation.derive_main_operational_qc_evidence",
        lambda _attempt_dir: deepcopy(evidence),
    )
    with pytest.raises(MainRunOperationalQCError, match="digest mismatch"):
        auto_publish_finalized_run_outputs(
            _attach(attempt), data_root=data, attempt_registry=registry
        )
    assert not Path(attempt["run_dir"], "qc.json").exists()
    assert registry.recommended_main_experiment_slot() == 1


def test_restart_reconciliation_recovers_qc_running_after_publication_failure(tmp_path, monkeypatch):
    frozen = _frozen_authorities("p1")
    data, _study, _allocation, registry, attempt, evidence = _attempt(
        tmp_path, authorities=frozen
    )
    monkeypatch.setattr(
        "eeg.operational_qc.automation.derive_main_operational_qc_evidence",
        lambda _attempt_dir: deepcopy(evidence),
    )
    real_publisher = __import__(
        "eeg.operational_qc.automation", fromlist=["publish_main_run_operational_qc"]
    ).publish_main_run_operational_qc
    monkeypatch.setattr(
        "eeg.operational_qc.automation.publish_main_run_operational_qc",
        lambda **_kwargs: (_ for _ in ()).throw(OSError("injected publication failure")),
    )
    with pytest.raises(OSError, match="injected publication failure"):
        auto_publish_finalized_run_outputs(
            _attach(attempt), data_root=data, attempt_registry=registry
        )
    assert registry.main_experiment_attempt_state(attempt["run_id"])["status"] == "QC_RUNNING"
    assert not Path(attempt["run_dir"], "qc.json").exists()
    assert registry.recommended_main_experiment_slot() == 1

    monkeypatch.setattr(
        "eeg.operational_qc.automation.publish_main_run_operational_qc", real_publisher
    )
    recovered = reconcile_main_operational_qc(
        data_root=data, attempt_registry=registry
    )
    assert len(recovered) == 1
    assert recovered[0]["result"]["overall_status"] == "passed"
    assert Path(attempt["run_dir"], "qc.json").is_file()
    assert registry.recommended_main_experiment_slot() == 1
