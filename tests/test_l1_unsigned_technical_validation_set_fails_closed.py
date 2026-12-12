"""L1 (P5, pre-freeze batch, inventory cluster 4): ``InvestigatorValidationService.current_technical_validation_set`` used to
accept a stored ``technical_validation_set`` record that was NOT written by
the Protocol signature (no ``source == "protocol_signing_snapshot"``), by
re-checking a legacy component list that still named the dry and
phantom-reversal workflows. Only the retired ``approve_technical_validation_set``
writer ever wrote that shape, but a record written before that route was
retired (2026-09-29) can still be on disk. After this change such a record is
never current: the reader fails closed, so Main stays blocked until the
Protocol is signed. The signed (snapshot) set is unchanged.
"""

from __future__ import annotations

from eeg.investigator_validation import InvestigatorValidationService
from _d50_approval_helpers import seed_signed_d50_line


COMMIT_A = "a" * 40
COMMIT_B = "b" * 40
LEGACY_COMPONENTS = (
    "software_applicability",
    "impedance_method",
    "phantom_contact_policy",
    "refresh_settling",
    "technical_validation_dry.v1",
    "technical_validation_phantom_reversal.v1",
)


def _legacy_on_disk_set(decisions: InvestigatorValidationService, *, source: str | None = None) -> dict:
    """Recreate, through the service's own store, every record the retired
    unsigned writer needed, then the unsigned set record itself -- the shape a
    pre-2026-09-29 ``investigator_validation.v1.json`` can still hold."""

    decisions.decide_software_applicability(
        validation_id="validation_20260809_001", validated_commit=COMMIT_A,
        action="carry_forward", acknowledged=True,
    )
    for profile, result_id in (
        ("technical_validation_dry.v1", "dry-1"),
        ("technical_validation_phantom_reversal.v1", "phantom-1"),
    ):
        decisions.decide_result_applicability(
            result_id=result_id, workflow_profile=profile,
            produced_commit=COMMIT_A, action="use",
        )
    # P6 (eeg-review E1): the settling component is a CURRENT signed D-50
    # line, so every component the set names is current and only the set's
    # own source can refuse it.
    settling_line = seed_signed_d50_line(decisions, value_s=2.5)
    assert decisions.current_approval("refresh_settling")["approval_id"] == settling_line["approval_id"]
    selected = decisions.selected_evidence()
    references = {
        "software_applicability": "software_applicability_current",
        "impedance_method": decisions.current_approval("impedance_method")["approval_id"],
        "phantom_contact_policy": decisions.current_approval("phantom_contact_policy")["approval_id"],
        "refresh_settling": settling_line["approval_id"],
        "technical_validation_dry.v1": selected["technical_validation_dry.v1"]["decision_id"],
        "technical_validation_phantom_reversal.v1": (
            selected["technical_validation_phantom_reversal.v1"]["decision_id"]
        ),
    }
    fields = {"required_components": list(LEGACY_COMPONENTS), "selected_records": references}
    if source is not None:
        fields["source"] = source
    return decisions._approve(
        "technical_validation_set",
        fields,
        rationale="written by the retired unsigned approval route",
    )


def test_l1_legacy_unsigned_set_on_disk_is_never_current(tmp_path):
    decisions = InvestigatorValidationService(
        tmp_path / "decisions", commit_provider=lambda: COMMIT_B
    )
    record = _legacy_on_disk_set(decisions)
    assert record["current"] is True
    assert "source" not in record
    # The stored record is still current in the store (history is kept) ...
    assert decisions.current_approval("technical_validation_set") is not None
    # ... but the reader Main uses fails closed on it.
    assert decisions.current_technical_validation_set() is None
    assert decisions.snapshot()["current_approvals"]["technical_validation_set"] is None


def test_l1_unsigned_set_record_with_any_other_source_is_never_current(tmp_path):
    """The same complete legacy set, but carrying a ``source`` that is not
    ``protocol_signing_snapshot``: also never current (the old reader accepted
    any non-snapshot source through the legacy component re-check)."""

    decisions = InvestigatorValidationService(
        tmp_path / "decisions", commit_provider=lambda: COMMIT_B
    )
    record = _legacy_on_disk_set(decisions, source="manual")
    assert record["source"] == "manual"
    assert decisions.current_approval("technical_validation_set") is not None
    assert decisions.current_technical_validation_set() is None
