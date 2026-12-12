from __future__ import annotations

import json
import multiprocessing
import os
import shutil
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from tests.freeze_record_helpers import frozen_record_refs
from eeg.acquisition import FrozenAllocationRuntime
from eeg.acquisition.attempts import AttemptRegistry
from eeg.acquisition.study_state import Experiment1StudyState
from eeg.contracts.purpose import AcquisitionPurpose
from eeg.contracts.registry_lock import registry_write_lock
from eeg.research_provenance import (
    QC_SCHEMA,
    ResearchProvenanceError,
    ResearchProvenanceStore,
    human_attempt_id,
    parse_attempt_id,
)


COMMIT = "a" * 40
DIGEST = "sha256:" + "b" * 64


def _purpose() -> dict:
    return {
        "purpose": "MAIN_EXPERIMENT",
        "operator_id": "stabilization-test",
        "context_id": None,
    }


def _allocate(store: ResearchProvenanceStore, number: int = 1) -> dict:
    snapshot = FrozenAllocationRuntime().execution_snapshot(
        number, AcquisitionPurpose.MAIN_EXPERIMENT
    )
    return store.allocate(snapshot, _purpose())


def _raw_and_qc(store: ResearchProvenanceStore, state: dict) -> dict:
    root = Path(state["run_dir"])
    wireless = root / "raw" / "wireless" / "continuous_eeg.csv"
    sd = root / "raw" / "sd" / "original.txt"
    wireless.write_bytes(b"wireless")
    sd.write_bytes(b"original-sd")
    raw = store.record_raw_files(root, [("wireless", wireless), ("sd", sd)])
    record = {
        "schema_version": QC_SCHEMA,
        "run_id": state["run_id"],
        "attempt_id": state["attempt_id"],
        "purpose": state["scientific_purpose"],
        "evaluated_at": "2026-08-08T00:00:00+00:00",
        "evaluator_version": "stabilization-test.v1",
        "input_manifest": "run_manifest.json",
        "raw_checksums": [
            {
                "relative_path": item["relative_path"],
                "byte_size": item["byte_size"],
                "sha256": item["sha256"],
            }
            for item in raw
        ],
        "hard_invariant_checks": {"channels": {"status": "passed"}},
        "threshold_checks": {},
        "impedance": {"preflight": "passed", "postflight": "passed"},
        "warnings": [],
        "errors": [],
        "overall_status": "passed",
        "scientific_analysis_generated": False,
        "exclusion_reasons": [],
        "reviewer": "stabilization-test",
        "decision_at": "2026-08-08T00:01:00+00:00",
        "required_authorities": {"thresholds": "approved-stabilization-test"},
    }
    store.write_qc(root, record)
    return record


def _collection_active(data: Path) -> Experiment1StudyState:
    study = Experiment1StudyState(data)
    study.transition(
        "technical_validation",
        reason="stabilization test",
        software_commit=COMMIT,
        record_refs={},
    )
    study.transition(
        "preregistration_frozen",
        reason="stabilization test freeze",
        software_commit=COMMIT,
        record_refs=frozen_record_refs(COMMIT, frozen_at="2026-08-08T00:00:00Z"),
    )
    study.enter_for_first_reservation(
        AcquisitionPurpose.MAIN_EXPERIMENT,
        allocation_slot_ref="experiment1.v1-run-01",
    )
    return study


def _accepted_collection(data: Path, count: int) -> tuple[ResearchProvenanceStore, Experiment1StudyState]:
    study = _collection_active(data)
    store = ResearchProvenanceStore(data)
    for number in range(1, count + 1):
        attempt = _allocate(store, number)
        qc = _raw_and_qc(store, attempt)
        store.accept(
            attempt["run_dir"],
            operator_identity="stabilization-test",
            reason="prepare collection reconciliation",
            required_authorities=qc["required_authorities"],
        )
    return store, study


def test_final_acceptance_reconciles_after_reload_without_unlocking_analysis(tmp_path, monkeypatch):
    monkeypatch.setattr("eeg.research_provenance._git_state", lambda: (COMMIT, True))
    data = tmp_path / "data"
    store, study = _accepted_collection(data, 24)
    before = store.accepted_path.read_bytes()
    attempts_before = sum(
        len(AttemptRegistry._ordinary_attempt_dirs(store.root / "main" / f"run_{number:03d}"))
        for number in range(1, 25)
    )
    assert study.status()["study_phase"] == "collection_active"

    reloaded = AttemptRegistry(data, study_state=study)
    result = reloaded.reconcile_collection_completion()

    assert result["status"] == "reconciled"
    assert store.accepted_path.read_bytes() == before
    assert len(store.accepted_index()["accepted"]) == 24
    assert study.status()["study_phase"] == "collection_complete"
    assert study.status()["analysis_lock"] is True
    assert sum(
        len(AttemptRegistry._ordinary_attempt_dirs(store.root / "main" / f"run_{number:03d}"))
        for number in range(1, 25)
    ) == attempts_before

    revision = study.current()["revision"]
    assert reloaded.reconcile_collection_completion()["status"] == "no_op"
    assert study.current()["revision"] == revision


def test_collection_reconciliation_does_not_advance_with_23_acceptances(tmp_path, monkeypatch):
    monkeypatch.setattr("eeg.research_provenance._git_state", lambda: (COMMIT, True))
    data = tmp_path / "data"
    _store, study = _accepted_collection(data, 23)

    result = AttemptRegistry(data, study_state=study).reconcile_collection_completion()

    assert result["status"] == "not_ready"
    assert result["accepted_runs"] == 22
    assert study.status()["study_phase"] == "collection_active"


def test_collection_reconciliation_fails_closed_on_corrupt_acceptance(tmp_path, monkeypatch):
    monkeypatch.setattr("eeg.research_provenance._git_state", lambda: (COMMIT, True))
    data = tmp_path / "data"
    store, study = _accepted_collection(data, 24)
    index = json.loads(store.accepted_path.read_text(encoding="utf-8"))
    index["accepted"]["run_024"]["reason"] = "corrupted after acceptance"
    store.accepted_path.write_text(json.dumps(index), encoding="utf-8")

    with pytest.raises(ResearchProvenanceError, match="disagrees"):
        AttemptRegistry(data, study_state=study).reconcile_collection_completion()
    assert study.status()["study_phase"] == "collection_active"


def test_collection_reconciliation_refuses_an_unresolved_main_attempt(tmp_path, monkeypatch):
    monkeypatch.setattr("eeg.research_provenance._git_state", lambda: (COMMIT, True))
    data = tmp_path / "data"
    store, study = _accepted_collection(data, 24)
    with pytest.raises(
        ResearchProvenanceError,
        match="accepted pair generation cannot allocate replacement attempts",
    ):
        _allocate(store, 24)
    assert study.status()["study_phase"] == "collection_active"


def test_sd_retry_adopts_atomically_published_uninventoried_destination(tmp_path, monkeypatch):
    store = ResearchProvenanceStore(tmp_path / "data")
    state = _allocate(store)
    source = tmp_path / "OpenBCI-RAW-recovery.txt"
    source.write_bytes(b"complete-original-sd")
    original_record = store.record_raw_files

    def interrupt_inventory(*_args, **_kwargs):
        raise RuntimeError("injected interruption after publish")

    monkeypatch.setattr(store, "record_raw_files", interrupt_inventory)
    with pytest.raises(RuntimeError, match="injected interruption"):
        store.import_sd(state["run_dir"], source, provenance="first-attempt")

    destination = Path(state["run_dir"]) / "raw" / "sd" / source.name
    assert destination.read_bytes() == source.read_bytes()
    assert not [
        item for item in store.load(state["run_dir"])["operational_metadata"]["raw_files"]
        if item["role"] == "sd"
    ]
    published_stat = destination.stat()
    monkeypatch.setattr(store, "record_raw_files", original_record)

    result = ResearchProvenanceStore(tmp_path / "data").import_sd(
        state["run_dir"], source, provenance="retry-after-interruption"
    )

    assert result["sha256"].startswith("sha256:")
    assert result["size_bytes"] == len(b"complete-original-sd")
    assert destination.read_bytes() == source.read_bytes()
    assert destination.stat().st_mtime_ns == published_stat.st_mtime_ns


def test_sd_retry_refuses_a_different_orphan_without_touching_it(tmp_path):
    store = ResearchProvenanceStore(tmp_path / "data")
    state = _allocate(store)
    source = tmp_path / "OpenBCI-RAW-mismatch.txt"
    source.write_bytes(b"intended-source")
    destination = Path(state["run_dir"]) / "raw" / "sd" / source.name
    destination.write_bytes(b"different-orphan")
    before = destination.read_bytes()

    with pytest.raises(ResearchProvenanceError, match="differs from the supplied source"):
        store.import_sd(state["run_dir"], source, provenance="mismatch-retry")

    assert destination.read_bytes() == before
    assert store.load(state["run_dir"])["operational_metadata"]["raw_files"] == []


def test_sd_recovery_rejects_unexplained_claims_multiplicity_and_identity_ambiguity(tmp_path):
    data = tmp_path / "data"

    claimed_store = ResearchProvenanceStore(data / "claimed")
    claimed = _allocate(claimed_store)
    claimed_source = tmp_path / "claimed.txt"
    claimed_source.write_bytes(b"claimed-source")
    claimed_destination = Path(claimed["run_dir"]) / "raw" / "sd" / claimed_source.name
    claimed_destination.write_bytes(b"claimed-old-bytes")
    claimed_store.record_raw_files(
        claimed["run_dir"], [("host_events", claimed_destination)]
    )
    with pytest.raises(ResearchProvenanceError, match="already claims"):
        claimed_store.import_sd(
            claimed["run_dir"], claimed_source, provenance="claimed-destination"
        )

    multiple_store = ResearchProvenanceStore(data / "multiple")
    multiple = _allocate(multiple_store)
    multiple_source = tmp_path / "multiple.txt"
    multiple_source.write_bytes(b"same-intended-source")
    multiple_destination = Path(multiple["run_dir"]) / "raw" / "sd" / multiple_source.name
    multiple_destination.write_bytes(multiple_source.read_bytes())
    (multiple_destination.parent / "another-unexplained.txt").write_bytes(b"other")
    with pytest.raises(ResearchProvenanceError, match="Multiple unexplained"):
        multiple_store.import_sd(
            multiple["run_dir"], multiple_source, provenance="multiple-orphans"
        )

    ambiguous_store = ResearchProvenanceStore(data / "ambiguous")
    ambiguous = _allocate(ambiguous_store)
    ambiguous_source = Path(ambiguous["run_dir"]) / "raw" / "sd" / "inside.txt"
    ambiguous_source.write_bytes(b"inside-attempt")
    with pytest.raises(ResearchProvenanceError, match="identity is ambiguous"):
        ambiguous_store.import_sd(
            ambiguous["run_dir"], ambiguous_source, provenance="ambiguous-source"
        )


def _allocate_process(data_root: str, allocation: dict, purpose: dict, gate, results) -> None:
    gate.wait(10)
    try:
        state = ResearchProvenanceStore(data_root).allocate(allocation, purpose)
        results.put(("ok", state["attempt_id"], state["run_dir"]))
    except Exception as exc:  # pragma: no cover - reported to the parent assertion
        results.put(("error", type(exc).__name__, str(exc)))


def _abandon_lock_process(registry_path: str, ready, abandon) -> None:
    with registry_write_lock(registry_path):
        ready.set()
        abandon.wait(10)
        os._exit(0)


def _acquire_lock_process(registry_path: str, acquired) -> None:
    with registry_write_lock(registry_path):
        acquired.set()


def test_cross_process_allocation_is_unique_monotonic_and_valid(tmp_path):
    context = multiprocessing.get_context("spawn")
    gate = context.Event()
    results = context.Queue()
    allocation = FrozenAllocationRuntime().execution_snapshot(
        1, AcquisitionPurpose.MAIN_EXPERIMENT
    )
    processes = [
        context.Process(
            target=_allocate_process,
            args=(str(tmp_path / "data"), allocation, _purpose(), gate, results),
        )
        for _ in range(4)
    ]
    for process in processes:
        process.start()
    gate.set()
    for process in processes:
        process.join(20)
        assert not process.is_alive()
        assert process.exitcode == 0
    outcomes = [results.get(timeout=2) for _ in processes]
    assert all(item[0] == "ok" for item in outcomes), outcomes
    assert sorted(item[1] for item in outcomes) == [
        human_attempt_id(number) for number in range(1, 5)
    ]
    assert len({item[2] for item in outcomes}) == 4
    store = ResearchProvenanceStore(tmp_path / "data")
    assert all(store.load(item[2])["scientific_identity"]["attempt_id"] == item[1] for item in outcomes)


def test_process_lock_is_reacquired_after_holder_terminates(tmp_path):
    context = multiprocessing.get_context("spawn")
    registry_path = str(tmp_path / "allocation.json")
    ready = context.Event()
    abandon = context.Event()
    holder = context.Process(
        target=_abandon_lock_process, args=(registry_path, ready, abandon)
    )
    holder.start()
    assert ready.wait(10)
    abandon.set()
    holder.join(10)
    assert not holder.is_alive()

    acquired = context.Event()
    successor = context.Process(
        target=_acquire_lock_process, args=(registry_path, acquired)
    )
    successor.start()
    assert acquired.wait(10)
    successor.join(10)
    assert successor.exitcode == 0


def test_concurrent_accept_and_retry_never_create_a_competing_attempt(tmp_path):
    data = tmp_path / "data"
    registry = AttemptRegistry(data)
    allocation = FrozenAllocationRuntime()
    snapshot = allocation.execution_snapshot(1, AcquisitionPurpose.MAIN_EXPERIMENT)
    attempt = registry.reserve(snapshot, _purpose())
    qc = _raw_and_qc(registry.provenance, attempt)
    barrier = threading.Barrier(2)

    def accept():
        barrier.wait()
        return registry.provenance.accept(
            attempt["run_dir"], operator_identity="stabilization-test",
            reason="concurrent acceptance",
            required_authorities=qc["required_authorities"],
        )

    def retry():
        barrier.wait()
        try:
            return registry.reserve(snapshot, _purpose())
        except RuntimeError as exc:
            return exc

    with ThreadPoolExecutor(max_workers=2) as pool:
        accepted_future = pool.submit(accept)
        retry_future = pool.submit(retry)
        accepted = accepted_future.result(timeout=15)
        retry_result = retry_future.result(timeout=15)

    assert accepted["pair_acceptance_state"] == "pending_partner"
    assert accepted["attempt"]["status"] == "QC_PASSED"
    assert isinstance(retry_result, RuntimeError)
    attempts = AttemptRegistry._ordinary_attempt_dirs(
        registry.provenance.root / "main" / "run_001"
    )
    assert [path.name for path in attempts] == ["attempt_01"]
    assert registry.provenance.accepted_index()["accepted"] == {}


def test_manifest_inventory_mutation_after_qc_blocks_acceptance(tmp_path):
    store = ResearchProvenanceStore(tmp_path / "data")
    attempt = _allocate(store)
    qc = _raw_and_qc(store, attempt)
    added = Path(attempt["run_dir"]) / "raw" / "host_events" / "late.json"
    added.write_text("{}", encoding="utf-8")
    store.record_raw_files(attempt["run_dir"], [("host_events", added)])

    with pytest.raises(ResearchProvenanceError, match="QC raw inventory"):
        store.accept(
            attempt["run_dir"], operator_identity="stabilization-test",
            reason="must fail closed",
            required_authorities=qc["required_authorities"],
        )
    assert store.accepted_index()["accepted"] == {}


def test_partial_manifest_write_never_replaces_previous_authority(tmp_path, monkeypatch):
    store = ResearchProvenanceStore(tmp_path / "data")
    attempt = _allocate(store)
    manifest_path = Path(attempt["run_dir"]) / "run_manifest.json"
    before = manifest_path.read_bytes()

    def interrupted_write(path, payload):
        Path(path).with_name(".tmp-injected-partial").write_bytes(bytes(payload)[:17])
        raise OSError("injected manifest finalization interruption")

    monkeypatch.setattr("eeg.acquisition.io.atomic_write_bytes", interrupted_write)
    with pytest.raises(OSError, match="injected manifest"):
        store.transition(attempt["run_dir"], "recording")

    assert manifest_path.read_bytes() == before
    assert store.load(attempt["run_dir"])["operational_metadata"]["disposition"] == "reserved"
    assert (manifest_path.parent / ".tmp-injected-partial").is_file()


def test_direct_accept_ignores_historical_overlap_and_advances_current_slot(tmp_path):
    data = tmp_path / "data"
    store = ResearchProvenanceStore(data)
    attempt = _allocate(store)
    qc = _raw_and_qc(store, attempt)
    legacy = (
        data / "acquisition" / "experiment1.v1" / "main-experiment" / "run-01"
        / "attempts" / "legacy-accepted" / "attempt_state" / "current.v1.json"
    )
    legacy.parent.mkdir(parents=True)
    legacy.write_text(
        json.dumps({
            "allocation_slot_ref": "experiment1.v1-run-01",
            "scientific_purpose": "MAIN_EXPERIMENT",
            "status": "ACCEPTED",
            "run_id": "legacy-accepted",
            "attempt_id": "legacy-accepted",
            "acceptance_evidence_digest": DIGEST,
        }),
        encoding="utf-8",
    )

    accepted = store.accept(
        attempt["run_dir"], operator_identity="stabilization-test",
        reason="historical overlap is outside current authority",
        required_authorities=qc["required_authorities"],
    )

    registry = AttemptRegistry(data)
    assert accepted["pair_acceptance_state"] == "pending_partner"
    assert accepted["attempt"]["status"] == "QC_PASSED"
    assert registry.accepted_main_experiment_slots() == []
    assert registry.recommended_main_experiment_slot() == 2


def test_attempt_name_parser_is_exact_and_supports_numbers_above_99(tmp_path):
    assert parse_attempt_id("attempt_100") == 100
    for invalid in ("attempt_02_backup", "attempt_0", "attempt_1", "attempt_-1"):
        with pytest.raises(ResearchProvenanceError):
            parse_attempt_id(invalid)

    store = ResearchProvenanceStore(tmp_path / "data")
    first = _allocate(store)
    misleading = Path(first["run_dir"]).parent / "attempt_02_backup"
    misleading.mkdir()
    shutil.copy2(Path(first["run_dir"]) / "run_manifest.json", misleading / "run_manifest.json")
    assert store.find_main_attempt("run_001") == Path(first["run_dir"])
    with pytest.raises(ResearchProvenanceError, match="Attempt ID must match"):
        _allocate(store)
    shutil.rmtree(misleading)
    second = _allocate(store)
    assert second["attempt_id"] == "attempt_02"
