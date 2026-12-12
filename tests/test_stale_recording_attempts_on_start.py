"""PR E2: an attempt left RECORDING by a killed backend is ABORTED at server start (non-Main only)."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from eeg.acquisition import FrozenAllocationRuntime
from eeg.contracts.purpose import AcquisitionPurpose
from eeg.research_provenance import ResearchProvenanceStore


def _allocate(store, run_number, purpose):
    allocation = FrozenAllocationRuntime().execution_snapshot(run_number, purpose)
    return store.allocate(allocation, {"purpose": purpose.value, "operator_id": "op", "context_id": "ctx"})


def _meta(state):
    return json.loads((Path(state["run_dir"]) / "run_manifest.json").read_text())["operational_metadata"]


@pytest.mark.tier1
def test_non_main_recording_attempt_is_aborted_kept_and_idempotent(tmp_path):
    store = ResearchProvenanceStore(tmp_path)
    tv = _allocate(store, 3, AcquisitionPurpose.TECHNICAL_VALIDATION)
    store.transition(tv["run_dir"], "recording")
    reserved = _allocate(store, 4, AcquisitionPurpose.TECHNICAL_VALIDATION)
    main = _allocate(store, 1, AcquisitionPurpose.MAIN_EXPERIMENT)
    store.transition(main["run_dir"], "recording")

    aborted = store.abort_stale_recording_attempts("the backend stopped while this Run was recording (crash or kill)")

    assert aborted == [tv["attempt_id"]]
    meta = _meta(tv)
    assert meta["disposition"] == "aborted"
    assert "crash or kill" in meta["status_details"]["abort_reason"]
    assert Path(tv["run_dir"], "run_manifest.json").is_file()
    assert _meta(reserved)["disposition"] == "reserved"
    assert _meta(main)["disposition"] == "recording"  # Main has its own reconcile path
    assert store.abort_stale_recording_attempts("again") == []
    assert _allocate(store, 3, AcquisitionPurpose.TECHNICAL_VALIDATION)["attempt_id"] == "attempt_02"


@pytest.mark.tier1
def test_corrupt_manifest_is_skipped_and_others_still_aborted(tmp_path):
    store = ResearchProvenanceStore(tmp_path)
    bad = _allocate(store, 3, AcquisitionPurpose.TECHNICAL_VALIDATION)
    store.transition(bad["run_dir"], "recording")
    good = _allocate(store, 4, AcquisitionPurpose.TECHNICAL_VALIDATION)
    store.transition(good["run_dir"], "recording")
    Path(bad["run_dir"], "run_manifest.json").write_text("{not json")
    assert store.abort_stale_recording_attempts("r") == [good["attempt_id"]]
    assert _meta(good)["disposition"] == "aborted"


@pytest.mark.tier1
def test_instance_lock_is_exclusive_and_released_on_close(tmp_path):
    from eeg.research_provenance import acquire_backend_instance_lock

    first = acquire_backend_instance_lock(tmp_path)
    assert first is not None
    assert acquire_backend_instance_lock(tmp_path) is None  # second holder: caller must not abort
    first.close()
    again = acquire_backend_instance_lock(tmp_path)
    assert again is not None
    again.close()
