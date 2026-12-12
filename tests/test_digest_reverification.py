"""D-19 full digest-vs-disk re-verification tests (D-16 tranche 2, item 58).

Tier 2 (B): digest-at-acceptance is computed once (manifest and raw-data)
and a corrupted/mismatched digest found at a scheduled re-verification
point hard-stops and marks the experiment invalid rather than silently
proceeding; manifest fields (`stream_loss_detected_at`) are written once at
the event and never rewritten on a later read.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from eeg.acquisition import FrozenAllocationRuntime
from eeg.contracts.digest_reverification import (
    DigestMismatchError,
    full_digest_reverification,
)
from eeg.contracts.purpose import AcquisitionPurpose
from eeg.research_provenance import (
    QC_SCHEMA,
    ResearchProvenanceError,
    ResearchProvenanceStore,
)


def _purpose(purpose: AcquisitionPurpose) -> dict:
    return {
        "purpose": purpose.value,
        "operator_id": "operator-test",
        "context_id": "campaign_test",
    }


def _allocate(store: ResearchProvenanceStore, run_number: int, purpose=AcquisitionPurpose.MAIN_EXPERIMENT):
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


def _accept_pair(store: ResearchProvenanceStore) -> dict:
    """Allocate, QC-pass, and formally accept one complete odd/even pair."""

    odd = _allocate(store, 1)
    qc_odd = _raw_and_qc(store, odd)
    store.accept(
        odd["run_dir"], operator_identity="investigator", reason="reviewed",
        required_authorities=qc_odd["required_authorities"],
    )
    even = _allocate(store, 2)
    qc_even = _raw_and_qc(store, even)
    outcome = store.accept(
        even["run_dir"], operator_identity="investigator", reason="reviewed",
        required_authorities=qc_even["required_authorities"],
    )
    assert outcome["pair_acceptance_state"] == "accepted_pair"
    return {"odd": odd, "even": even}


def test_full_reverification_passes_on_an_untouched_accepted_pair(tmp_path):
    store = ResearchProvenanceStore(tmp_path)
    _accept_pair(store)

    result = full_digest_reverification(store, checkpoint="session_start")

    assert result["status"] == "verified"
    assert result["accepted_entries_checked"] == 2
    assert result["checkpoint"] == "session_start"


def test_full_reverification_rejects_unknown_checkpoint(tmp_path):
    store = ResearchProvenanceStore(tmp_path)
    _accept_pair(store)

    with pytest.raises(ValueError):
        full_digest_reverification(store, checkpoint="whenever_convenient")


def test_full_reverification_hard_stops_on_raw_data_digest_mismatch(tmp_path):
    """Corrupting an accepted attempt's raw bytes on disk must hard-stop,
    attributed to the exact run/attempt it belongs to.

    NOTE on an ambiguity found while writing this test, flagged rather than
    silently resolved (see the PR description): `accepted_index()`'s own
    `_validate_pair_index()` already recomputes the raw-data digest from
    disk for every MAIN_EXPERIMENT pair-tracked accepted entry, on every
    ordinary call -- not just at the three D-19 scheduled checkpoints. That
    is *stronger* than D-19's "ordinary reads are ledger-integrity-only, no
    recompute" rule asks for (plan §4's item 52, explicitly out of scope
    here), so `full_digest_reverification` cannot demonstrate a case where
    `accepted_index()` misses this corruption today. What this test does
    demonstrate is what item 58 was actually asked to guarantee: the
    scheduled-checkpoint call hard-stops on the mismatch and attributes it
    to the correct run/attempt, which is what the pair state machine's
    `Stopped -> Continue` transition (and pre-run-gate/session-start) needs.
    """

    store = ResearchProvenanceStore(tmp_path)
    pair = _accept_pair(store)
    store.accepted_index()  # passes on the untouched pair

    wireless = Path(pair["odd"]["run_dir"]) / "raw" / "wireless" / "continuous_eeg.csv"
    wireless.write_bytes(b"timestamp,CH1\n1,999999\n")

    with pytest.raises(DigestMismatchError) as excinfo:
        full_digest_reverification(store, checkpoint="pre_run_gate")
    assert excinfo.value.run_id == pair["odd"]["run_id"]
    assert excinfo.value.check == "raw_data_digest"


def test_full_reverification_hard_stops_on_manifest_digest_mismatch(tmp_path):
    store = ResearchProvenanceStore(tmp_path)
    pair = _accept_pair(store)

    import json

    manifest_path = Path(pair["even"]["run_dir"]) / "run_manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["human_notes"]["operator_notes"] = "tampered after acceptance"
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    with pytest.raises(DigestMismatchError):
        full_digest_reverification(store, checkpoint="resume")


def test_full_reverification_never_silently_proceeds_past_a_mismatch(tmp_path):
    """A mismatch stops re-verification outright -- it is not collected as
    a warning alongside a partial "verified" result."""

    store = ResearchProvenanceStore(tmp_path)
    pair = _accept_pair(store)
    wireless = Path(pair["odd"]["run_dir"]) / "raw" / "wireless" / "continuous_eeg.csv"
    wireless.write_bytes(b"corrupted")

    try:
        full_digest_reverification(store, checkpoint="session_start")
        assert False, "expected DigestMismatchError"
    except DigestMismatchError as exc:
        as_dict = exc.to_dict()
        assert as_dict["status"] == "mismatch"
        assert as_dict["run_id"] == pair["odd"]["run_id"]


# ---------------------------------------------------------------------
# Manifest fields: written once at the event, never rewritten on a later read
# ---------------------------------------------------------------------


def test_stream_loss_detected_at_is_written_once_and_never_rewritten(tmp_path):
    store = ResearchProvenanceStore(tmp_path)
    state = _allocate(store, 1)
    root = state["run_dir"]

    fresh = store.state(root)
    assert fresh["stream_loss_detected_at"] is None

    recorded = store.record_stream_loss_detected(root, detected_at="2026-09-09T00:00:00+00:00")
    assert recorded == "2026-09-09T00:00:00+00:00"

    after = store.state(root)
    assert after["stream_loss_detected_at"] == "2026-09-09T00:00:00+00:00"

    # Re-recording the identical timestamp is idempotent (a retried event
    # observation, not a rewrite)...
    store.record_stream_loss_detected(root, detected_at="2026-09-09T00:00:00+00:00")
    assert store.state(root)["stream_loss_detected_at"] == "2026-09-09T00:00:00+00:00"

    # ...but a genuinely different timestamp is a rewrite attempt and is
    # refused -- the field is write-once, not last-write-wins.
    with pytest.raises(ResearchProvenanceError, match="write-once"):
        store.record_stream_loss_detected(root, detected_at="2026-09-09T00:05:00+00:00")
    assert store.state(root)["stream_loss_detected_at"] == "2026-09-09T00:00:00+00:00"


def test_stream_loss_detected_at_cannot_be_recorded_on_an_accepted_attempt(tmp_path):
    store = ResearchProvenanceStore(tmp_path)
    pair = _accept_pair(store)

    with pytest.raises(ResearchProvenanceError, match="immutable"):
        store.record_stream_loss_detected(pair["odd"]["run_dir"])
