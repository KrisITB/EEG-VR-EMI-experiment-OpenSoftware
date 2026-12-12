"""D-52 follow-up: KeyError 'empirical_validation' after an emulator/real protocol signature.

The atomic protocol-signature path wrote an ``impedance_method`` approval with no
``empirical_validation`` key, and ``MainExperimentAuthority.status()`` indexed it
directly -> KeyError -> HTTP 500 on /api/arm and study-state. A signature-derived
approval records no empirical-validation evidence and must say so explicitly;
a missing key must read as "not recorded", never as validated, never a 500.
"""

from __future__ import annotations

import pytest

from eeg.acquisition.allocation_runtime import FrozenAllocationRuntime
from eeg.acquisition.attempts import AttemptRegistry
from eeg.acquisition.main_experiment import MainExperimentAuthority
from eeg.acquisition.study_state import Experiment1StudyState
from eeg.investigator_validation import InvestigatorValidationService

KEYS = {"passive_fixture_validation", "pinned_gui_comparison", "watermelon_confirmation"}
ITEMS = [
    {"kind": "impedance_method", "record_id": "m1", "digest": "sha256:" + "1" * 64},
    {"kind": "phantom_contact_policy", "record_id": "p1", "digest": "sha256:" + "2" * 64},
]


def _service(tmp_path):
    return InvestigatorValidationService(tmp_path / "decisions", commit_provider=lambda: "b" * 40)


def _authority(decisions):
    data_root = decisions.root.parent / "data"
    study = Experiment1StudyState(data_root)
    return MainExperimentAuthority(
        study_state=study,
        frozen_allocation=FrozenAllocationRuntime(),
        attempt_registry=AttemptRegistry(data_root, study_state=study),
        allow_test_only_threshold_authority=True,
        allow_test_only_phantom_policy=True,
        allow_test_only_impedance_method=True,
        isolated_test=True,
        investigator_validation=decisions,
    )


def _sign(decisions, scope):
    emulated = scope == "emulator"
    decisions.approve_protocol_snapshot(
        snapshot={
            "snapshot_id": "snap-1",
            "content": {
                "approval_items": ITEMS,
                "device_provenance": {
                    "signature_scope": scope,
                    "emulator_sourced": emulated,
                    "main_eligible": not emulated,
                },
            },
        },
        name="Tester",
        timestamp="2026-09-24T00:00:00+00:00",
    )
    # fix664 (EEG MINOR-1): Main refuses a store with no live check wired; the
    # wired check agrees with the stored record here (these tests judge scope).
    decisions.protocol_currency_provider = lambda: {
        "status": "signed", "signature_id": (decisions.latest_protocol_signature() or {}).get("signature_id")}


@pytest.mark.parametrize("scope", ["emulator", "hardware"])
def test_signature_approval_carries_not_recorded_and_status_does_not_keyerror(tmp_path, scope):
    decisions = _service(tmp_path)
    _sign(decisions, scope)
    record = decisions.current_approval("impedance_method")
    assert record is not None
    assert set(record["empirical_validation"]) == KEYS
    assert set(record["empirical_validation"].values()) == {"not_recorded"}

    status = _authority(decisions).status(eeg_source="hardware", quest_source="hardware")
    method = status["impedance_measurement_method"]
    assert set(method["empirical_validation"].values()) == {"not_recorded"}


def test_emulator_signature_still_refused_by_main_gate(tmp_path):
    decisions = _service(tmp_path)
    _sign(decisions, "emulator")
    status = _authority(decisions).status(eeg_source="hardware", quest_source="hardware")
    assert "Signature was taken on emulator sources; sign in the hardware session." in status[
        "blocking_reasons"
    ]


def test_missing_key_on_a_stored_record_reads_as_not_recorded(tmp_path):
    decisions = _service(tmp_path)
    _sign(decisions, "hardware")
    state = decisions.load()
    for rec in state["approvals"]:
        rec.pop("empirical_validation", None)
    decisions._save(state)
    method = _authority(decisions).status(eeg_source="hardware", quest_source="hardware")[
        "impedance_measurement_method"
    ]
    assert set(method["empirical_validation"].values()) == {"not_recorded"}
