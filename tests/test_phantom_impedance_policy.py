from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest

from eeg.contracts.canonical_json import canonical_json_sha256
from eeg.phantom_impedance_policy import (
    ACTIVE_POLICY_PATH,
    DUMMY_LOAD_INPUT,
    HUMAN_OR_OTHER_INPUT,
    TEST_SCHEMA_VERSION,
    WATERMELON_INPUT,
    PhantomImpedancePolicyError,
    load_active_phantom_impedance_policy,
    resolve_impedance_policy,
    validate_phantom_impedance_policy,
)


def _resign(value: dict) -> dict:
    value["digest"] = canonical_json_sha256(
        {key: item for key, item in value.items() if key != "digest"}
    )
    return value


def _with_lifecycle(status: str) -> dict:
    """Return the committed policy re-signed into another lifecycle state.

    The validator requires the lifecycle and the approval block to agree, so a
    test that only rewrote ``status`` would fail on that cross-check rather than
    on the behaviour it means to exercise.
    """

    value = copy.deepcopy(load_active_phantom_impedance_policy())
    value["status"] = status
    if status == "approved":
        value["investigator_approval"] = {
            "approved": True,
            "approved_by": "isolated-test-investigator",
            "approved_at": "2026-08-03T12:00:00+00:00",
        }
        value["effective_timestamp"] = "2026-08-03T12:00:00+00:00"
    else:
        value["investigator_approval"] = {
            "approved": False, "approved_by": None, "approved_at": None,
        }
        value["effective_timestamp"] = None
    return _resign(value)


def _test_approved_policy() -> dict:
    value = copy.deepcopy(load_active_phantom_impedance_policy())
    value.update(
        schema_version=TEST_SCHEMA_VERSION,
        status="approved",
        test_only=True,
        investigator_approval={
            "approved": True,
            "approved_by": "isolated-test-investigator",
            "approved_at": "2026-08-03T12:00:00+00:00",
        },
        effective_timestamp="2026-08-03T12:00:00+00:00",
    )
    return _resign(value)


def test_committed_policy_is_digest_verified_and_carries_the_recorded_approval():
    """D-06: the committed record is approved, signed, and internally consistent.

    Loading it at all proves the digest verifies and that the lifecycle agrees
    with the approval block, because the validator fails closed on either. The
    approving identity is asserted only as a non-empty recorded string; the name
    itself lives in the policy record, which is the one place it belongs.
    """

    value = load_active_phantom_impedance_policy()
    assert ACTIVE_POLICY_PATH.is_file()
    assert value["status"] == "approved"
    assert value["investigator_approval"]["approved"] is True
    assert str(value["investigator_approval"]["approved_by"] or "").strip()
    assert str(value["investigator_approval"]["approved_at"] or "").startswith("2026-09-05")
    assert value["effective_timestamp"] == value["investigator_approval"]["approved_at"]


def test_watermelon_policy_is_approved_and_production_eligible():
    result = resolve_impedance_policy("phantom", purpose="TECHNICAL_VALIDATION")
    assert result["input_type"] == WATERMELON_INPUT
    assert result["status"] == "approved"
    assert result["evaluable"] is True
    assert result["production_eligible"] is True


@pytest.mark.parametrize("input_type", ["dummy_load", "stable dummy load"])
def test_dummy_load_never_inherits_phantom_threshold(input_type):
    result = resolve_impedance_policy(input_type, purpose="TECHNICAL_VALIDATION")
    assert result["input_type"] == DUMMY_LOAD_INPUT
    assert result["status"] == "not_applicable"
    assert result["policy"] is None


@pytest.mark.parametrize("input_type", ["human", "scalp EEG", "other", None])
def test_human_or_other_is_unsupported_for_formal_experiment(input_type):
    result = resolve_impedance_policy(input_type, purpose="TECHNICAL_VALIDATION")
    assert result["input_type"] == HUMAN_OR_OTHER_INPUT
    assert result["status"] == "unsupported"
    assert result["policy"] is None


def test_candidate_lifecycle_still_cannot_authorize_main_experiment():
    """The gate is on the lifecycle, not on which record happens to be committed."""

    with pytest.raises(
        PhantomImpedancePolicyError,
        match="Approved watermelon-phantom contact policy is absent",
    ):
        resolve_impedance_policy(
            "watermelon",
            purpose="MAIN_EXPERIMENT",
            authority=_with_lifecycle("candidate"),
        )


def test_approved_committed_policy_satisfies_the_phantom_policy_gate():
    """D-06 removes this one Main blocker and nothing else about Main changes."""

    result = resolve_impedance_policy("watermelon", purpose="MAIN_EXPERIMENT")
    assert result["status"] == "approved"
    assert result["production_eligible"] is True
    assert result["reason"] is None


def test_approved_test_fixture_satisfies_gate_only_in_explicit_isolation():
    authority = _test_approved_policy()
    result = resolve_impedance_policy(
        "watermelon_phantom",
        purpose="MAIN_EXPERIMENT",
        authority=authority,
        allow_test_only=True,
        isolated_test=True,
    )
    assert result["status"] == "approved"
    assert result["evaluable"] is True
    assert result["production_eligible"] is False


@pytest.mark.parametrize("status", ["rejected", "superseded"])
def test_rejected_and_superseded_policies_cannot_authorize_main(status):
    authority = _with_lifecycle(status)
    with pytest.raises(PhantomImpedancePolicyError, match="Approved watermelon"):
        resolve_impedance_policy(
            "watermelon_phantom", purpose="MAIN_EXPERIMENT", authority=authority
        )
    technical = resolve_impedance_policy(
        "watermelon_phantom", purpose="TECHNICAL_VALIDATION", authority=authority
    )
    assert technical["evaluable"] is False


@pytest.mark.parametrize("unit", ["kOhm", "kΩ", "kΩ"])
def test_units_are_explicit_and_canonicalizable(unit):
    authority = copy.deepcopy(load_active_phantom_impedance_policy())
    authority["units"] = unit
    _resign(authority)
    assert validate_phantom_impedance_policy(authority)["units"] == unit


def test_malformed_unsigned_and_tampered_authorities_fail_closed():
    authority = copy.deepcopy(load_active_phantom_impedance_policy())
    del authority["digest"]
    with pytest.raises(PhantomImpedancePolicyError, match="missing digest"):
        validate_phantom_impedance_policy(authority)
    authority = copy.deepcopy(load_active_phantom_impedance_policy())
    authority["preflight_absolute_max"] = 499.0
    with pytest.raises(PhantomImpedancePolicyError):
        validate_phantom_impedance_policy(authority)


def test_test_only_authority_cannot_enter_production():
    with pytest.raises(PhantomImpedancePolicyError, match="forbidden in production"):
        validate_phantom_impedance_policy(_test_approved_policy(), require_approved=True)


def test_schema_declares_exact_candidate_lifecycle_and_required_fields():
    schema_path = (
        Path(__file__).resolve().parents[1]
        / "experiment_manifests"
        / "schemas"
        / "experiment1_phantom_contact_impedance.v1.schema.json"
    )
    schema = json.loads(schema_path.read_text(encoding="utf-8"))
    assert schema["additionalProperties"] is False
    assert schema["properties"]["status"]["enum"] == [
        "candidate", "approved", "superseded", "rejected"
    ]
    assert set(schema["required"]) >= {
        "channel_position_map", "investigator_approval", "methodology_reference", "digest"
    }


def test_historical_amendment_preserves_old_policy_without_approval_claim():
    path = (
        Path(__file__).resolve().parents[1]
        / "experiment_manifests"
        / "experiment1_phantom_contact_impedance_amendment.v1.json"
    )
    amendment = json.loads(path.read_text(encoding="utf-8"))
    assert amendment["historical_policy"]["preflight_absolute_max_kohm"] == 6.0
    assert amendment["historical_policy"]["postflight_absolute_max_kohm"] == 10.0
    assert amendment["historical_records_mutated"] is False
    assert amendment["formal_main_data_accepted_under_historical_policy"] is False
    assert amendment["investigator_approval_required"] is True
