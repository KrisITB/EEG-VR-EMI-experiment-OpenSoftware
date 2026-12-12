"""Lifecycle authority for the Experiment 1 Cyton impedance method."""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from typing import Any, Mapping

from eeg.contracts.approval import (
    APPROVAL_BASES,
    APPROVAL_BASIS_FIELD,
    EMPIRICAL_VALIDATION_BASIS,
    LIFECYCLE_STATES,
    WITHOUT_EMPIRICAL_VALIDATION_BASIS,
    ApprovalMessages,
    validate_investigator_approval,
)
from eeg.contracts.impedance_method_disclosure import (
    ABSOLUTE_ACCURACY_LIMITATION,
    NOT_PERFORMED,
    PHYSICAL_VALIDATIONS,
    approval_disclosure,
)
from eeg.contracts.canonical_json import canonical_json_sha256
from eeg.cyton_impedance_estimator import METHOD_ID


SCHEMA_VERSION = "experiment1_impedance_measurement_method_authority.v1"
TEST_SCHEMA_VERSION = "experiment1_test_only_impedance_measurement_method_authority.v1"
# The lifecycle vocabulary is owned by eeg/contracts/approval.py; kept a mutable
# set here so the exported name behaves exactly as it always has.
ALLOWED_STATES = set(LIFECYCLE_STATES)

APPROVAL_MESSAGES = ApprovalMessages(
    malformed="Impedance method investigator approval is malformed",
    disagree="Impedance method lifecycle and approval disagree",
    missing_identity="Approved impedance method lacks investigator identity",
    unexpected_metadata="Unapproved impedance method contains approval metadata",
)
ACTIVE_AUTHORITY_PATH = (
    Path(__file__).resolve().parents[1]
    / "experiment_manifests"
    / "experiment1_impedance_measurement_method.v1.json"
)
REQUIRED_FIELDS = {
    "method_id", "schema_version", "status", "description", "compatibility_target",
    "tested_side", "source_authorities", "firmware_identity_required",
    "passive_fixture_validation", "pinned_gui_comparison", "watermelon_confirmation",
    "investigator_approval", "effective_timestamp", "methodology_reference", "digest",
}
#: D2 (PM pm145-pm147; the human researcher: "Approved doesn't mean validated").
#: An approved record names the basis it was approved on. The field is optional
#: only so the records made before D2 (no field; a candidate; digest 5650e119...)
#: stay valid history: an absent field means ``None``, and ``None`` is never an
#: approval basis.
#: The vocabulary is eeg/contracts/approval.py's; the statement built from it is
#: eeg/contracts/impedance_method_disclosure.py's (pure, so the report can use it).


class ImpedanceMethodAuthorityError(ValueError):
    """Raised when impedance-method authority is absent or malformed."""


def _timestamp(value: Any, name: str, *, optional: bool) -> None:
    if value is None and optional:
        return
    try:
        parsed = datetime.fromisoformat(str(value))
    except (TypeError, ValueError) as exc:
        raise ImpedanceMethodAuthorityError(f"{name} is invalid") from exc
    if parsed.tzinfo is None:
        raise ImpedanceMethodAuthorityError(f"{name} must include a timezone")


def validate_impedance_method_authority(
    authority: Mapping[str, Any] | None,
    *,
    require_approved: bool = False,
    allow_test_only: bool = False,
    isolated_test: bool = False,
) -> dict[str, Any]:
    if not isinstance(authority, Mapping):
        raise ImpedanceMethodAuthorityError("Impedance measurement method authority is absent")
    value = dict(authority)
    test_only = value.get("schema_version") == TEST_SCHEMA_VERSION
    allowed_fields = REQUIRED_FIELDS | ({"test_only"} if test_only else set())
    # ``approval_basis`` (D2) is the one optional field: absent on the records
    # made before it existed, where it means ``None``.
    if not (allowed_fields <= set(value) <= allowed_fields | {APPROVAL_BASIS_FIELD}):
        raise ImpedanceMethodAuthorityError("Impedance measurement method authority schema is incomplete")
    if value["schema_version"] not in {SCHEMA_VERSION, TEST_SCHEMA_VERSION}:
        raise ImpedanceMethodAuthorityError("Unsupported impedance method authority schema")
    if test_only:
        if value.get("test_only") is not True or not (allow_test_only and isolated_test):
            raise ImpedanceMethodAuthorityError("Test-only impedance method authority is forbidden in production")
    if value["method_id"] != METHOD_ID:
        raise ImpedanceMethodAuthorityError("Unexpected impedance measurement method identity")
    if value["status"] not in ALLOWED_STATES:
        raise ImpedanceMethodAuthorityError("Unsupported impedance method lifecycle state")
    if value["tested_side"] != "N":
        raise ImpedanceMethodAuthorityError("Experiment 1 impedance method must test the N side")
    for name in ("description", "compatibility_target", "methodology_reference"):
        if not isinstance(value[name], str) or not value[name].strip():
            raise ImpedanceMethodAuthorityError(f"Impedance method {name} is invalid")
    sources = value["source_authorities"]
    # the new method's channel settings come from OpenBCI_GUI commit
    # 446d51a (setCheckingImpedanceCyton), pinned alongside the GUI release.
    if not isinstance(sources, dict) or set(sources) != {
        "openbci_gui", "openbci_gui_impedance_settings", "experiment_brainflow", "gui_brainflow"
    }:
        raise ImpedanceMethodAuthorityError("Pinned impedance source authorities are incomplete")
    expected = {
        "openbci_gui": ("v6.0.0-beta.1", "d8543aafe2eea9d5f1394502d88bc11f43636021"),
        "openbci_gui_impedance_settings": ("446d51a", "446d51a169ad6f7595b41ae01acc9bf45382159f"),
        "experiment_brainflow": ("5.22.2", "bf1dbb3fe5c689bff6ac1f6f870da2f9f039aba5"),
        "gui_brainflow": ("5.10.0", "d71b4cabe8f7bc4c1cda21a5ead404f0c56e00be"),
    }
    for name, (version, commit) in expected.items():
        if sources.get(name) != {"version": version, "commit": commit}:
            raise ImpedanceMethodAuthorityError(f"Pinned {name} authority mismatch")
    if value["firmware_identity_required"] is not True:
        raise ImpedanceMethodAuthorityError("Firmware identity must be required")
    basis = value.get(APPROVAL_BASIS_FIELD)
    if basis is not None and basis not in APPROVAL_BASES:
        raise ImpedanceMethodAuthorityError("Impedance method approval basis is not a known basis")
    physical = PHYSICAL_VALIDATIONS
    for name in physical:
        item = value[name]
        if not isinstance(item, dict):
            raise ImpedanceMethodAuthorityError(f"{name} record is malformed")
        if item.get("status") == NOT_PERFORMED:
            # Only an approval without empirical validation may say a check was
            # not performed, and only with its reason and no evidence.
            if set(item) != {"status", "evidence_ref", "reason"}:
                raise ImpedanceMethodAuthorityError(f"{name} record is malformed")
            if basis != WITHOUT_EMPIRICAL_VALIDATION_BASIS:
                raise ImpedanceMethodAuthorityError(
                    f"{name} is not_performed but the record is not approved without empirical validation"
                )
            if item["evidence_ref"] is not None:
                raise ImpedanceMethodAuthorityError(f"{name} has unapproved evidence")
            if not isinstance(item["reason"], str) or not item["reason"].strip():
                raise ImpedanceMethodAuthorityError(f"{name} is not_performed without a reason")
            continue
        if set(item) != {"status", "evidence_ref"}:
            raise ImpedanceMethodAuthorityError(f"{name} record is malformed")
        if item["status"] not in {"not_completed", "passed", "failed"}:
            raise ImpedanceMethodAuthorityError(f"{name} status is invalid")
        if item["status"] == "passed" and not isinstance(item["evidence_ref"], str):
            raise ImpedanceMethodAuthorityError(f"{name} passed without evidence")
        if item["status"] != "passed" and item["evidence_ref"] is not None:
            raise ImpedanceMethodAuthorityError(f"{name} has unapproved evidence")
    def _require_physical_validation() -> None:
        # Method-specific precondition: an approval names its basis, and the
        # three checks must say what that basis says. Runs before the shared
        # investigator-identity check so this is the failure the operator sees.
        if basis is None:
            raise ImpedanceMethodAuthorityError("Approved impedance method names no approval basis")
        if basis == WITHOUT_EMPIRICAL_VALIDATION_BASIS:
            if any(value[name]["status"] != NOT_PERFORMED for name in physical):
                raise ImpedanceMethodAuthorityError(
                    "An impedance method approved without empirical validation must record "
                    "all three checks as not_performed with a reason"
                )
            return
        if any(value[name]["status"] != "passed" for name in physical):
            raise ImpedanceMethodAuthorityError("Approved impedance method lacks physical validation")

    approved = validate_investigator_approval(
        value,
        error_cls=ImpedanceMethodAuthorityError,
        messages=APPROVAL_MESSAGES,
        timestamp=_timestamp,
        extra_approved_checks=(_require_physical_validation,),
    )
    if not approved and basis is not None:
        raise ImpedanceMethodAuthorityError("An impedance method that is not approved names an approval basis")
    if require_approved and not approved:
        raise ImpedanceMethodAuthorityError("Approved impedance measurement method is absent")
    unsigned = {key: item for key, item in value.items() if key != "digest"}
    if value["digest"] != canonical_json_sha256(unsigned):
        raise ImpedanceMethodAuthorityError("Impedance method authority digest mismatch")
    return value


def load_active_impedance_method_authority(
    path: str | Path = ACTIVE_AUTHORITY_PATH,
) -> dict[str, Any]:
    try:
        value = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ImpedanceMethodAuthorityError("Impedance measurement method authority is unavailable") from exc
    return validate_impedance_method_authority(value)


__all__ = [
    "ABSOLUTE_ACCURACY_LIMITATION", "ACTIVE_AUTHORITY_PATH", "ALLOWED_STATES", "APPROVAL_BASES", "APPROVAL_BASIS_FIELD",
    "EMPIRICAL_VALIDATION_BASIS", "ImpedanceMethodAuthorityError", "NOT_PERFORMED",
    "PHYSICAL_VALIDATIONS", "WITHOUT_EMPIRICAL_VALIDATION_BASIS", "approval_disclosure",
    "SCHEMA_VERSION", "TEST_SCHEMA_VERSION", "load_active_impedance_method_authority",
    "validate_impedance_method_authority",
]
