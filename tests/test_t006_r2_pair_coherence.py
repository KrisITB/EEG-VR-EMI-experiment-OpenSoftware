from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from eeg.acquisition import AttemptRegistry, FrozenAllocationRuntime
from eeg.contracts.purpose import AcquisitionPurpose
import eeg.research_provenance as provenance_module
from eeg.research_provenance import (
    QC_SCHEMA,
    ResearchProvenanceError,
    ResearchProvenanceStore,
)


DIGEST = "sha256:" + "a" * 64
AUTHORITIES = {"operational_qc": "approved-test-authority"}


def _purpose() -> dict:
    return {
        "purpose": "MAIN_EXPERIMENT",
        "operator_id": "r2-test-operator",
        "required_report_markings": [],
        "scientific_analysis_allowed": True,
        "main_experiment_slot_eligible": True,
    }


def _reserve(registry: AttemptRegistry, run_number: int) -> dict:
    allocation = FrozenAllocationRuntime().execution_snapshot(
        run_number, AcquisitionPurpose.MAIN_EXPERIMENT
    )
    return registry.reserve(allocation, _purpose())


def _allocate(store: ResearchProvenanceStore, run_number: int) -> dict:
    allocation = FrozenAllocationRuntime().execution_snapshot(
        run_number, AcquisitionPurpose.MAIN_EXPERIMENT
    )
    return store.allocate(allocation, _purpose())


def _write_qc(
    store: ResearchProvenanceStore,
    state: dict,
    status: str = "passed",
    *,
    authorities: dict | None = None,
    before_write=None,
) -> dict:
    authorities = AUTHORITIES if authorities is None else authorities
    root = Path(state["run_dir"])
    wireless = root / "raw" / "wireless" / "continuous_eeg.csv"
    sd = root / "raw" / "sd" / "original.txt"
    wireless.write_bytes(b"timestamp,CH1\n1,2\n")
    sd.write_bytes(b"original-sd")
    raw = store.record_raw_files(root, [("wireless", wireless), ("sd", sd)])
    record = {
        "schema_version": QC_SCHEMA,
        "run_id": state["run_id"],
        "attempt_id": state["attempt_id"],
        "purpose": state["scientific_purpose"],
        "evaluated_at": "2026-08-29T00:00:00+00:00",
        "evaluator_version": "t006-r2-test.v1",
        "input_manifest": "run_manifest.json",
        "raw_checksums": [
            {
                "relative_path": item["relative_path"],
                "byte_size": item["byte_size"],
                "sha256": item["sha256"],
            }
            for item in raw
        ],
        "hard_invariant_checks": {"technical": {"status": status}},
        "threshold_checks": {},
        "impedance": {"preflight": status, "postflight": status},
        "warnings": [],
        "errors": [] if status == "passed" else ["technical failure"],
        "overall_status": status,
        "exclusion_reasons": [] if status == "passed" else ["technical failure"],
        "reviewer": "r2-test-reviewer",
        "decision_at": "2026-08-29T00:01:00+00:00",
        "required_authorities": authorities,
        "scientific_analysis_generated": False,
    }
    if before_write is not None:
        before_write()
    return store.write_qc(root, record)


def _accept(store: ResearchProvenanceStore, state: dict, *, operator="r2-operator") -> dict:
    return store.accept(
        state["run_dir"],
        operator_identity=operator,
        reason="pair-coherent technical acceptance",
        required_authorities=AUTHORITIES,
    )


def _stage_first(tmp_path: Path):
    registry = AttemptRegistry(tmp_path / "data")
    first = _reserve(registry, 1)
    _write_qc(registry.provenance, first)
    staged = _accept(registry.provenance, first)
    return registry, first, staged


def _commit_first_pair(tmp_path: Path):
    registry, first, staged = _stage_first(tmp_path)
    second = _reserve(registry, 2)
    _write_qc(registry.provenance, second)
    committed = _accept(registry.provenance, second)
    return registry, first, second, staged, committed


def test_cross_pair_pair01_acceptance_allows_pair02_run03_generation_one(tmp_path):
    registry, _first, _second, _staged, _committed = _commit_first_pair(tmp_path)
    pair_01_before = registry.provenance.accepted_index()["accepted_pairs"][
        "experiment1.v1-pair-01::g1"
    ]

    pair_02 = _reserve(registry, 3)

    assert pair_02["reversal_pair_id"] == "experiment1.v1-pair-02"
    assert pair_02["pair_generation"] == 1
    assert registry.provenance.accepted_index()["accepted_pairs"][
        "experiment1.v1-pair-01::g1"
    ] == pair_01_before


def test_cross_pair_pair02_reconciliation_ignores_pair01_slots(tmp_path):
    registry, _first, _staged = _stage_first(tmp_path)
    before = registry.provenance.accepted_index()

    reconciled = registry.provenance.reconcile_committed_qc_failures(
        "experiment1.v1-pair-02"
    )

    assert reconciled == before
    assert registry.provenance.accepted_index() == before


def test_cross_pair_pair01_finality_does_not_mutate_or_block_pair02(tmp_path):
    registry = AttemptRegistry(tmp_path / "data")
    pair_01 = _reserve(registry, 1)
    pair_02 = _allocate(registry.provenance, 3)
    pair_02_manifest_before = registry.provenance.load(pair_02["run_dir"])

    registry.provenance.record_final_technical_invalidity(
        pair_01["run_dir"],
        reason_class="required_technical_evidence_irrecoverable",
        technical_evidence_ref="technical/evidence.json",
        technical_evidence_digest=DIGEST,
        recovery_paths_exhausted=True,
        reconciliation_paths_exhausted=True,
        finality_bound_to_attempt_generation=True,
        scientific_output_firewall_clean=True,
        evidence_irrecoverable=True,
    )

    index = registry.provenance.accepted_index()
    pair_01_state = index["pair_states"]["experiment1.v1-pair-01"]
    assert pair_01_state["active_generation"] == 2
    assert pair_01_state["generations"]["1"]["state"] == "superseded"
    assert "experiment1.v1-pair-02" not in index["pair_states"]
    assert registry.provenance._active_pair_generation(
        index, "experiment1.v1-pair-02"
    ) == 1
    assert registry.provenance.load(pair_02["run_dir"]) == pair_02_manifest_before
    reconciled = registry.provenance.reconcile_committed_qc_failures(
        "experiment1.v1-pair-02"
    )
    assert reconciled == index
    _write_qc(registry.provenance, pair_02)
    pair_02_after = registry.provenance.load(pair_02["run_dir"])
    assert pair_02_after["scientific_identity"]["pair_generation"] == 1
    assert pair_02_after["operational_metadata"]["disposition"] == "qc_passed"


def test_cross_pair_expected_pair_slot_wrong_identity_still_fails_closed(tmp_path):
    registry = AttemptRegistry(tmp_path / "data")
    pair_02 = _allocate(registry.provenance, 3)
    manifest_path = Path(pair_02["run_dir"]) / "run_manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["scientific_identity"][
        "reversal_pair_id"
    ] = "experiment1.v1-pair-01"
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    contradictory_manifest = manifest_path.read_bytes()

    with pytest.raises(ResearchProvenanceError, match="contradictory pair identity"):
        registry.provenance.reconcile_committed_qc_failures(
            "experiment1.v1-pair-02"
        )

    assert manifest_path.read_bytes() == contradictory_manifest
    assert not registry.provenance.accepted_path.exists()
    assert registry.provenance.accepted_index()["pair_states"] == {}


def test_initial_reservation_freezes_generation_one(tmp_path):
    registry = AttemptRegistry(tmp_path / "data")
    attempt = _reserve(registry, 1)
    manifest = registry.provenance.load(attempt["run_dir"])
    assert attempt["pair_generation"] == 1
    assert manifest["scientific_identity"]["pair_generation"] == 1
    assert attempt["reversal_pair_id"] == "experiment1.v1-pair-01"


def test_abort_and_same_slot_retry_remain_in_generation_one(tmp_path):
    registry = AttemptRegistry(tmp_path / "data")
    first = _reserve(registry, 1)
    registry.transition(first["run_dir"], "ABORTED", reason="ordinary retry")
    retry = _reserve(registry, 1)
    assert retry["attempt_id"] == "attempt_02"
    assert retry["pair_generation"] == 1
    assert registry.provenance.accepted_index()["pair_states"] == {}


def test_recoverable_nonfinal_qc_does_not_advance_generation(tmp_path):
    registry = AttemptRegistry(tmp_path / "data")
    attempt = _reserve(registry, 1)
    _write_qc(registry.provenance, attempt, "not_evaluable")
    index = registry.provenance.accepted_index()
    assert index["pair_states"] == {}
    assert attempt["pair_generation"] == 1


def test_current_candidate_failed_qc_supersedes_complete_generation_once(tmp_path):
    registry = AttemptRegistry(tmp_path / "data")
    attempt = _reserve(registry, 1)
    _write_qc(registry.provenance, attempt, "failed")
    state = registry.provenance.accepted_index()["pair_states"][
        attempt["reversal_pair_id"]
    ]
    assert state["active_generation"] == 2
    assert state["generations"]["1"]["state"] == "superseded"
    assert state["generations"]["1"]["final_technical_invalidity"][
        "reason_class"
    ] == "qc_failed"


def test_strict_non_qc_irrecoverable_finality_advances_once(tmp_path):
    registry = AttemptRegistry(tmp_path / "data")
    attempt = _reserve(registry, 1)
    result = registry.provenance.record_final_technical_invalidity(
        attempt["run_dir"],
        reason_class="required_technical_evidence_irrecoverable",
        technical_evidence_ref="technical/evidence.json",
        technical_evidence_digest=DIGEST,
        recovery_paths_exhausted=True,
        reconciliation_paths_exhausted=True,
        finality_bound_to_attempt_generation=True,
        scientific_output_firewall_clean=True,
        evidence_irrecoverable=True,
    )
    assert result["active_generation"] == 2


def test_exact_finality_replay_is_idempotent(tmp_path):
    registry = AttemptRegistry(tmp_path / "data")
    attempt = _reserve(registry, 1)
    arguments = dict(
        reason_class="required_technical_evidence_irrecoverable",
        technical_evidence_ref="technical/evidence.json",
        technical_evidence_digest=DIGEST,
        recovery_paths_exhausted=True,
        reconciliation_paths_exhausted=True,
        finality_bound_to_attempt_generation=True,
        scientific_output_firewall_clean=True,
        evidence_irrecoverable=True,
    )
    first = registry.provenance.record_final_technical_invalidity(
        attempt["run_dir"], **arguments
    )
    second = registry.provenance.record_final_technical_invalidity(
        attempt["run_dir"], **arguments
    )
    assert first == second
    assert registry.provenance.accepted_index()["pair_states"][
        attempt["reversal_pair_id"]
    ]["active_generation"] == 2


def test_stale_older_retry_finality_cannot_supersede(tmp_path):
    store = ResearchProvenanceStore(tmp_path / "data")
    allocation = FrozenAllocationRuntime().execution_snapshot(
        1, AcquisitionPurpose.MAIN_EXPERIMENT
    )
    older = store.allocate(allocation, _purpose())
    newer = store.allocate(allocation, _purpose())
    assert newer["attempt_id"] == "attempt_02"
    with pytest.raises(ResearchProvenanceError, match="current candidate"):
        _write_qc(store, older, "failed")
    assert store.accepted_index()["pair_states"] == {}


def test_first_member_acceptance_is_pending_only(tmp_path):
    registry, first, staged = _stage_first(tmp_path)
    index = registry.provenance.accepted_index()
    assert staged["pair_acceptance_state"] == "pending_partner"
    assert index["accepted"] == {}
    assert len(index["pending_pair_acceptance"]) == 1
    assert registry.provenance.state(first["run_dir"])["status"] == "QC_PASSED"


def test_pending_pair_recommends_only_complementary_partner(tmp_path):
    registry, first, staged = _stage_first(tmp_path)
    assert staged["partner_formal_run_number"] == 2
    assert registry.recommended_main_experiment_slot() == 2
    assert registry.accepted_main_experiment_slots() == []


def test_second_member_atomically_commits_pair(tmp_path):
    registry, first, second, _staged, committed = _commit_first_pair(tmp_path)
    index = registry.provenance.accepted_index()
    assert committed["pair_acceptance_state"] == "accepted_pair"
    assert set(index["accepted"]) == {"run_001", "run_002"}
    assert index["pending_pair_acceptance"] == {}
    pair = next(iter(index["accepted_pairs"].values()))
    assert [member["reversal_role"] for member in pair["members"]] == [
        "odd_primary",
        "even_session_reversal",
    ]
    assert registry.provenance.state(first["run_dir"])["status"] == "ACCEPTED"
    assert registry.provenance.state(second["run_dir"])["status"] == "ACCEPTED"


def test_pair_role_qc_evidence_and_usability_mismatches_fail_closed(tmp_path):
    registry, _first, staged = _stage_first(tmp_path)
    second = _reserve(registry, 2)
    _write_qc(registry.provenance, second)
    manifest_path = Path(second["run_dir"]) / "run_manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["scientific_identity"]["reversal_role"] = "odd_primary"
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    with pytest.raises(ResearchProvenanceError, match="role"):
        _accept(registry.provenance, second)
    assert registry.provenance.accepted_index()["accepted"] == {}

    manifest["scientific_identity"]["reversal_role"] = "even_session_reversal"
    manifest["scientific_identity"]["pair_generation"] = 2
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    with pytest.raises(ResearchProvenanceError, match="stale|generation"):
        _accept(registry.provenance, second)
    manifest["scientific_identity"]["pair_generation"] = 1
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    qc_path = Path(second["run_dir"]) / "qc.json"
    qc = json.loads(qc_path.read_text(encoding="utf-8"))
    qc["overall_status"] = "failed"
    qc_path.write_text(json.dumps(qc), encoding="utf-8")
    with pytest.raises(ResearchProvenanceError, match="passed QC"):
        _accept(registry.provenance, second)
    qc["overall_status"] = "passed"
    qc_path.write_text(json.dumps(qc), encoding="utf-8")

    index_path = registry.provenance.accepted_path
    index = json.loads(index_path.read_text(encoding="utf-8"))
    key = next(iter(index["pending_pair_acceptance"]))
    index["pending_pair_acceptance"][key]["scientifically_usable"] = False
    index_path.write_text(json.dumps(index), encoding="utf-8")
    with pytest.raises(ResearchProvenanceError, match="digest|provenance"):
        registry.provenance.accepted_index()
    assert staged["pair_acceptance_state"] == "pending_partner"


def test_atomic_pair_write_failure_preserves_pending_and_no_acceptance(
    tmp_path, monkeypatch
):
    registry, _first, _staged = _stage_first(tmp_path)
    second = _reserve(registry, 2)
    _write_qc(registry.provenance, second)
    before = registry.provenance.accepted_path.read_bytes()
    original = provenance_module.atomic_write_json

    def fail_pair_write(path, value, *args, **kwargs):
        if Path(path) == registry.provenance.accepted_path:
            raise OSError("injected pair commit interruption")
        return original(path, value, *args, **kwargs)

    monkeypatch.setattr(provenance_module, "atomic_write_json", fail_pair_write)
    with pytest.raises(OSError, match="injected pair"):
        _accept(registry.provenance, second)
    assert registry.provenance.accepted_path.read_bytes() == before
    index = registry.provenance.accepted_index()
    assert index["accepted"] == {}
    assert len(index["pending_pair_acceptance"]) == 1
    state = next(iter(index["pair_states"].values()))
    assert state["active_generation"] == 1


def test_finality_after_pending_clears_pair_and_next_retry_uses_generation_two(tmp_path):
    registry, first, _staged = _stage_first(tmp_path)
    registry.provenance.record_final_technical_invalidity(
        first["run_dir"],
        reason_class="frozen_preregistration_technical_rejection",
        technical_evidence_ref="technical/frozen-criterion.json",
        technical_evidence_digest=DIGEST,
        recovery_paths_exhausted=True,
        reconciliation_paths_exhausted=True,
        finality_bound_to_attempt_generation=True,
        scientific_output_firewall_clean=True,
        criterion_final_rejection=True,
    )
    index = registry.provenance.accepted_index()
    assert index["pending_pair_acceptance"] == {}
    assert index["accepted"] == {}
    replacement = _reserve(registry, 1)
    assert replacement["reversal_pair_id"] == first["reversal_pair_id"]
    assert replacement["pair_generation"] == 2


def test_staged_and_committed_replays_are_idempotent_and_conflicts_fail(tmp_path):
    registry, first, staged = _stage_first(tmp_path)
    staged_replay = _accept(registry.provenance, first)
    assert staged_replay["idempotent_replay"] is True
    assert staged_replay["pending_pair_acceptance"]["staged_at"] == staged[
        "pending_pair_acceptance"
    ]["staged_at"]
    second = _reserve(registry, 2)
    _write_qc(registry.provenance, second)
    committed = _accept(registry.provenance, second)
    replay = _accept(registry.provenance, second)
    assert replay["idempotent_replay"] is True
    assert replay["accepted_pair"]["accepted_at"] == committed["accepted_pair"][
        "accepted_at"
    ]
    with pytest.raises(ResearchProvenanceError, match="conflicts"):
        _accept(registry.provenance, first, operator="different-operator")
    assert staged["pending_pair_acceptance"]["staged_at"]


def test_accepted_pair_identity_comes_from_immutable_index(tmp_path, monkeypatch):
    registry, _first, _second, _staged, committed = _commit_first_pair(tmp_path)
    immutable = committed["accepted_pair"]
    monkeypatch.setattr(registry, "recommended_main_experiment_slot", lambda: 24)
    index = registry.provenance.accepted_index()
    assert index["accepted_pairs"]["experiment1.v1-pair-01::g1"] == immutable


def test_scientific_output_injection_is_rejected_and_not_persisted(tmp_path):
    registry = AttemptRegistry(tmp_path / "data")
    attempt = _reserve(registry, 1)
    with pytest.raises(TypeError):
        registry.provenance.record_final_technical_invalidity(
            attempt["run_dir"],
            reason_class="required_technical_evidence_irrecoverable",
            technical_evidence_ref="technical/evidence.json",
            technical_evidence_digest=DIGEST,
            recovery_paths_exhausted=True,
            reconciliation_paths_exhausted=True,
            finality_bound_to_attempt_generation=True,
            scientific_output_firewall_clean=True,
            evidence_irrecoverable=True,
            scientific_output_payload={"eeg_samples": [1.0]},
        )
    assert not registry.provenance.accepted_path.exists()

    scientific_authorities = {
        "operational_qc": "approved-test-authority",
        "scientific_output": {"eeg_samples": [1.0]},
    }
    _write_qc(
        registry.provenance, attempt, authorities=scientific_authorities
    )
    with pytest.raises(ResearchProvenanceError, match="Scientific-output"):
        registry.provenance.accept(
            attempt["run_dir"],
            operator_identity="r2-operator",
            reason="must reject payload",
            required_authorities=scientific_authorities,
        )
    assert registry.provenance.accepted_index()["accepted"] == {}


def test_qc_commit_crash_window_reconciles_before_new_reservation(
    tmp_path, monkeypatch
):
    registry = AttemptRegistry(tmp_path / "data")
    attempt = _reserve(registry, 1)
    original = provenance_module.atomic_write_json
    manifest_path = Path(attempt["run_dir"]) / "run_manifest.json"

    def fail_pair_state(path, value, *args, **kwargs):
        if Path(path) == manifest_path:
            raise OSError("injected post-QC progression interruption")
        return original(path, value, *args, **kwargs)

    with pytest.raises(OSError, match="post-QC"):
        _write_qc(
            registry.provenance,
            attempt,
            "failed",
            before_write=lambda: monkeypatch.setattr(
                provenance_module, "atomic_write_json", fail_pair_state
            ),
        )
    assert Path(attempt["run_dir"], "qc.json").is_file()
    assert not registry.provenance.accepted_path.exists()

    monkeypatch.setattr(provenance_module, "atomic_write_json", original)
    replacement = _reserve(registry, 1)
    assert replacement["pair_generation"] == 2
    state = registry.provenance.accepted_index()["pair_states"][
        attempt["reversal_pair_id"]
    ]
    assert state["active_generation"] == 2


def test_historical_one_member_pair_contradiction_fails_closed(tmp_path):
    registry, _first, _second, _staged, _committed = _commit_first_pair(tmp_path)
    path = registry.provenance.accepted_path
    value = json.loads(path.read_text(encoding="utf-8"))
    value["accepted"].pop("run_002")
    path.write_text(json.dumps(value), encoding="utf-8")
    with pytest.raises(ResearchProvenanceError, match="one-member"):
        registry.provenance.accepted_index()


def test_main_run_progression_exposes_pending_then_atomic_pair_commit(
    tmp_path, monkeypatch
):
    import eeg.operational_qc.main_run as main_run_module

    registry = AttemptRegistry(tmp_path / "data")
    allocation = FrozenAllocationRuntime()
    study = SimpleNamespace(
        status=lambda: {"study_phase": "collection_active", "analysis_lock": True}
    )
    progression = main_run_module.MainRunProgression(
        attempt_registry=registry,
        frozen_allocation=allocation,
        study_state=study,
    )

    monkeypatch.setattr(
        main_run_module, "validate_operational_threshold_authority", lambda *a, **k: None
    )
    monkeypatch.setattr(
        main_run_module, "validate_phantom_impedance_policy", lambda *a, **k: None
    )
    monkeypatch.setattr(
        main_run_module, "validate_impedance_method_authority", lambda *a, **k: None
    )
    monkeypatch.setattr(
        main_run_module,
        "evaluate_main_run_operational_qc",
        lambda evidence, **kwargs: evidence["result"],
    )

    def accept_through_progression(state: dict) -> dict:
        qc_path = Path(state["run_dir"]) / "qc.json"
        qc = json.loads(qc_path.read_text(encoding="utf-8"))
        result = {
            "overall_status": "passed",
            "run_id": state["run_id"],
            "attempt_id": state["attempt_id"],
        }
        monkeypatch.setattr(
            main_run_module,
            "verify_main_run_operational_qc",
            lambda *a, **k: {
                "format": "simple_manifest",
                "result": result,
                "evidence": {"result": result},
                "qc": qc,
                "threshold_authority": {},
                "phantom_impedance_authority": {},
                "impedance_method_authority": {},
                "phantom_policy_approval": None,
                "impedance_method_approval": None,
                "attempt_authorities": None,
            },
        )
        return progression.accept(
            run_id=state["run_id"],
            qc_publication_path=qc_path,
            operator_identity="r2-operator",
            reason="pair-coherent technical acceptance",
        )

    first = _reserve(registry, 1)
    _write_qc(registry.provenance, first)
    staged = accept_through_progression(first)
    assert staged["acceptance_status"] == "pending_partner"
    assert staged["accepted_runs"] == 0
    assert staged["next_slot"] == 2

    second = _reserve(registry, 2)
    _write_qc(registry.provenance, second)
    committed = accept_through_progression(second)
    assert committed["acceptance_status"] == "accepted"
    assert committed["pair_acceptance_state"] == "accepted_pair"
    assert committed["accepted_runs"] == 2
    assert committed["next_slot"] == 3
