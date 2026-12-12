from __future__ import annotations

import copy

import pytest

from eeg.contracts.canonical_json import canonical_json_sha256
from eeg.impedance_method_authority import (
    ImpedanceMethodAuthorityError,
    load_active_impedance_method_authority,
    validate_impedance_method_authority,
)
from tests.impedance_v2_fixtures import approved_test_method_authority


pytestmark = pytest.mark.tier1


def reseal(value: dict) -> dict:
    value["digest"] = canonical_json_sha256(
        {key: item for key, item in value.items() if key != "digest"}
    )
    return value


def test_active_method_is_source_pinned_and_approved_without_empirical_validation():
    # D2 (PM pm145-pm147): "Approved doesn't mean validated" -- the record was the
    # unapproved candidate before; it is now approved on the basis that names it.
    authority = load_active_impedance_method_authority()
    assert authority["status"] == "approved"
    assert authority["approval_basis"] == "approved_without_empirical_validation"
    assert authority["tested_side"] == "N"
    assert authority["passive_fixture_validation"]["status"] == "not_performed"
    assert validate_impedance_method_authority(authority, require_approved=True)["status"] == "approved"


def test_approval_requires_every_physical_gate_and_investigator_authority():
    authority = copy.deepcopy(load_active_impedance_method_authority())
    authority.update(
        status="approved",
        investigator_approval={
            "approved": True,
            "approved_by": "investigator",
            "approved_at": "2026-08-02T00:00:00+00:00",
        },
        effective_timestamp="2026-08-02T00:00:00+00:00",
        # D2: on the empirical basis every physical gate must have passed.
        approval_basis="empirical_validation",
        passive_fixture_validation={"status": "not_completed", "evidence_ref": None},
        pinned_gui_comparison={"status": "not_completed", "evidence_ref": None},
        watermelon_confirmation={"status": "not_completed", "evidence_ref": None},
    )
    reseal(authority)
    with pytest.raises(ImpedanceMethodAuthorityError, match="physical validation"):
        validate_impedance_method_authority(authority)


def test_approved_fixture_authority_is_usable_only_in_isolated_tests():
    authority = approved_test_method_authority()
    with pytest.raises(ImpedanceMethodAuthorityError, match="forbidden in production"):
        validate_impedance_method_authority(authority, require_approved=True)
    validated = validate_impedance_method_authority(
        authority, require_approved=True, allow_test_only=True, isolated_test=True
    )
    assert validated["status"] == "approved"


def test_pinned_source_identity_is_not_mutable():
    authority = copy.deepcopy(load_active_impedance_method_authority())
    authority["source_authorities"]["openbci_gui"]["commit"] = "0" * 40
    reseal(authority)
    with pytest.raises(ImpedanceMethodAuthorityError, match="Pinned openbci_gui"):
        validate_impedance_method_authority(authority)
