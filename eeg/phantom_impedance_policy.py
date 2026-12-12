"""Versioned Experiment 1 watermelon-phantom impedance policy authority."""

from __future__ import annotations

import json
import logging
import math
from datetime import datetime
from pathlib import Path
from typing import Any, Mapping

from eeg.contracts.approval import (
    APPROVED_STATUS,
    CANDIDATE_STATUS,
    LIFECYCLE_STATES,
    REJECTED_STATUS,
    SUPERSEDED_STATUS,
    ApprovalMessages,
    is_approved,
    validate_investigator_approval,
)
from eeg.contracts.canonical_json import canonical_json_sha256


logger = logging.getLogger("eeg-vr-emi.phantom_impedance_policy")

POLICY_ID = "experiment1.phantom_contact_impedance.v1"
SCHEMA_VERSION = "experiment1_phantom_contact_impedance_policy.v1"
TEST_SCHEMA_VERSION = "experiment1_test_only_phantom_contact_impedance_policy.v1"
# The lifecycle vocabulary is owned by eeg/contracts/approval.py; kept a mutable
# set here so the exported name behaves exactly as it always has.
ALLOWED_STATES = set(LIFECYCLE_STATES)

APPROVAL_MESSAGES = ApprovalMessages(
    malformed="Phantom investigator approval record is malformed",
    disagree="Phantom lifecycle and investigator approval disagree",
    missing_identity="Approved phantom policy lacks investigator identity",
    unexpected_metadata="Unapproved phantom policy contains approval metadata",
)
WATERMELON_INPUT = "watermelon_phantom"
DUMMY_LOAD_INPUT = "dummy_load"
HUMAN_OR_OTHER_INPUT = "human_or_other"
SYNTHETIC_FIXTURE_INPUT = "synthetic_fixture"
CANONICAL_UNIT = "kOhm"
MEASUREMENT_METHOD_ID = "experiment1.openbci_gui_v6_0_0_beta_1_impedance_compatibility.v1"
ACTIVE_POLICY_PATH = (
    Path(__file__).resolve().parents[1]
    / "experiment_manifests"
    / "experiment1_phantom_contact_impedance.v1.json"
)

CHANNEL_POSITION_MAP = {
    "CH01": "Fp1", "CH02": "Fp2", "CH03": "F7", "CH04": "F3",
    "CH05": "Fz", "CH06": "F4", "CH07": "F8", "CH08": "T3",
    "CH09": "C3", "CH10": "Cz", "CH11": "C4", "CH12": "T4",
    "CH13": "P3", "CH14": "P4", "CH15": "O1", "CH16": "O2",
}

# Every numeric limit the policy record owns. Lookups are restricted to these so
# a mistyped name fails closed instead of quietly applying no limit at all.
POLICY_LIMIT_KEYS = frozenset({
    "preflight_absolute_max",
    "postflight_absolute_max",
    "within_scan_max_to_median_ratio",
    "postflight_to_preflight_max_ratio",
})

# The frozen numeric contact-policy limits `validate_phantom_impedance_policy`
# below enforces, single-sourced here (not just inline in that function) so
# `eeg/study_config.py`'s `FROZEN_PHANTOM_CONTACT_POLICY` (stage 1) can
# import this dict instead of retyping it as an independent, driftable copy
# Key names are load-bearing --
# `policy_limit` looks values up by these exact strings.
FROZEN_CONTACT_LIMITS: dict[str, float] = {
    "preflight_absolute_max": 500.0,
    "postflight_absolute_max": 500.0,
    "within_scan_max_to_median_ratio": 3.0,
    "postflight_to_preflight_max_ratio": 2.0,
    "measurement_frequency": 31.5,
}

REQUIRED_FIELDS = {
    "policy_id", "schema_version", "status", "input_type", "phantom_material",
    "electrode_montage", "active_input_side", "channel_position_map", "units",
    "required_channel_count", "preflight_absolute_max", "postflight_absolute_max",
    "within_scan_max_to_median_ratio", "postflight_to_preflight_max_ratio",
    "rail_and_saturation_rule", "measurement_method", "measurement_frequency",
    "source_device", "source_firmware", "investigator_approval",
    "effective_timestamp", "methodology_reference", "digest",
}


class PhantomImpedancePolicyError(ValueError):
    """Raised when a phantom-contact policy fails closed."""


def normalize_impedance_input_type(value: Any) -> str:
    token = str(value or "").strip().lower().replace("-", "_").replace(" ", "_")
    if token in {
        "phantom", "watermelon", "watermelon_phantom", "phantom_watermelon",
        "phantom/watermelon", "phantom/watermelon_setup",
    }:
        return WATERMELON_INPUT
    if token in {"dummy", "dummy_load", "passive_dummy_load", "stable_dummy_load"}:
        return DUMMY_LOAD_INPUT
    if token in {"synthetic", "synthetic_fixture", "emulator"}:
        return SYNTHETIC_FIXTURE_INPUT
    return HUMAN_OR_OTHER_INPUT


def canonical_impedance_unit(value: Any) -> str:
    token = str(value or "").strip().lower().replace(" ", "")
    if token in {"kohm", "kω", "kΩ", "kiloohm", "kiloohms"}:
        return CANONICAL_UNIT
    raise PhantomImpedancePolicyError("Impedance units must be explicit kOhm or kΩ")


def _finite_positive(value: Any, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise PhantomImpedancePolicyError(f"{name} must be numeric")
    number = float(value)
    if not math.isfinite(number) or number <= 0:
        raise PhantomImpedancePolicyError(f"{name} must be finite and positive")
    return number


def _timestamp(value: Any, name: str, *, optional: bool) -> str | None:
    if value is None and optional:
        return None
    try:
        parsed = datetime.fromisoformat(str(value))
    except (TypeError, ValueError) as exc:
        raise PhantomImpedancePolicyError(f"{name} is invalid") from exc
    if parsed.tzinfo is None:
        raise PhantomImpedancePolicyError(f"{name} must include a timezone")
    return str(value)


def validate_phantom_impedance_policy(
    authority: Mapping[str, Any] | None,
    *,
    require_approved: bool = False,
    allow_test_only: bool = False,
    isolated_test: bool = False,
) -> dict[str, Any]:
    if not isinstance(authority, Mapping):
        raise PhantomImpedancePolicyError("Watermelon-phantom contact policy is absent")
    value = dict(authority)
    test_only = value.get("schema_version") == TEST_SCHEMA_VERSION
    allowed_fields = REQUIRED_FIELDS | ({"test_only"} if test_only else set())
    if set(value) != allowed_fields:
        missing = sorted(REQUIRED_FIELDS - set(value))
        extra = sorted(set(value) - allowed_fields)
        detail = ", ".join([*(f"missing {item}" for item in missing), *(f"unknown {item}" for item in extra)])
        raise PhantomImpedancePolicyError(f"Phantom policy schema is incomplete: {detail}")
    if value["schema_version"] not in {SCHEMA_VERSION, TEST_SCHEMA_VERSION}:
        raise PhantomImpedancePolicyError("Unsupported phantom policy schema")
    if test_only:
        if value.get("test_only") is not True:
            raise PhantomImpedancePolicyError("Test-only phantom policy is not marked test-only")
        if not (allow_test_only and isolated_test):
            raise PhantomImpedancePolicyError("Test-only phantom policy is forbidden in production")
    if value["policy_id"] != POLICY_ID:
        raise PhantomImpedancePolicyError("Unexpected phantom policy identity")
    if value["status"] not in ALLOWED_STATES:
        raise PhantomImpedancePolicyError("Unsupported phantom policy lifecycle state")
    if value["input_type"] != WATERMELON_INPUT:
        raise PhantomImpedancePolicyError("Phantom policy input type is invalid")
    for name in (
        "phantom_material", "electrode_montage", "rail_and_saturation_rule",
        "measurement_method", "source_device", "source_firmware", "methodology_reference",
    ):
        if not isinstance(value[name], str) or not value[name].strip():
            raise PhantomImpedancePolicyError(f"Phantom policy {name} is invalid")
    if value["phantom_material"].strip().lower() != "watermelon":
        raise PhantomImpedancePolicyError("Phantom material must be watermelon")
    if value["active_input_side"] not in {"N", "P"}:
        raise PhantomImpedancePolicyError("Phantom active input side must resolve to N or P")
    if value["channel_position_map"] != CHANNEL_POSITION_MAP:
        raise PhantomImpedancePolicyError("Phantom channel-position map does not match the frozen montage")
    if canonical_impedance_unit(value["units"]) != CANONICAL_UNIT:
        raise PhantomImpedancePolicyError("Phantom policy units are invalid")
    if value["required_channel_count"] != 16:
        raise PhantomImpedancePolicyError("Phantom policy requires exactly 16 channels")
    expected = FROZEN_CONTACT_LIMITS
    for name, expected_value in expected.items():
        if _finite_positive(value[name], name) != expected_value:
            raise PhantomImpedancePolicyError(f"Phantom policy {name} is not the frozen value")
    if value["rail_and_saturation_rule"] != "fail_if_any_railing_or_saturation":
        raise PhantomImpedancePolicyError("Phantom rail and saturation rule is invalid")
    if value["measurement_method"] != MEASUREMENT_METHOD_ID:
        raise PhantomImpedancePolicyError("Phantom policy measurement method is invalid")
    approved = validate_investigator_approval(
        value,
        error_cls=PhantomImpedancePolicyError,
        messages=APPROVAL_MESSAGES,
        timestamp=_timestamp,
    )
    if require_approved and not approved:
        raise PhantomImpedancePolicyError("Approved watermelon-phantom contact policy is absent")
    unsigned = {key: item for key, item in value.items() if key != "digest"}
    if value["digest"] != canonical_json_sha256(unsigned):
        raise PhantomImpedancePolicyError("Phantom policy digest mismatch")
    return value


def load_active_phantom_impedance_policy(path: str | Path | None = None) -> dict[str, Any]:
    # Resolved at call time so the active authority location stays overridable.
    resolved_path = ACTIVE_POLICY_PATH if path is None else path
    try:
        value = json.loads(Path(resolved_path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise PhantomImpedancePolicyError("Watermelon-phantom contact policy is unavailable") from exc
    return validate_phantom_impedance_policy(value)


def phase_absolute_max_kohm(
    phase: Any, *, policy: Mapping[str, Any] | None = None
) -> float:
    """Return the active policy's per-channel absolute impedance ceiling for one phase.

    This is the single source of truth for the numeric contact-impedance ceiling.
    Both the acquisition stage and the analysis-stage preregistration QC read it
    from here so the limit that is published is the limit that is enforced.

    The value supersedes the historical wet-scalp 6.0 kOhm preflight / 10.0 kOhm
    postflight pair; that succession is recorded in
    ``experiment_manifests/experiment1_phantom_contact_impedance_amendment.v1.json``
    and described in ``docs/PHANTOM_CONTACT_IMPEDANCE_POLICY.md``.

    Raises ``PhantomImpedancePolicyError`` when no valid authority record can be
    read, so callers fail closed rather than falling back to a guessed number.
    """

    key = (
        "postflight_absolute_max"
        if str(phase or "").strip().lower() == "post"
        else "preflight_absolute_max"
    )
    return policy_limit(key, policy=policy)


def policy_limit(name: str, *, policy: Mapping[str, Any] | None = None) -> float:
    """Return one numeric limit from the versioned phantom-contact policy record.

    This is the general form of :func:`phase_absolute_max_kohm`: every numeric
    phantom limit is looked up here, so no stage has to keep its own copy of a
    number. ``name`` must be one the policy actually defines; an unknown name is
    an error rather than a silent ``None``, because a caller that mistypes a
    limit must not end up applying no limit at all.
    """

    key = str(name)
    if key not in POLICY_LIMIT_KEYS:
        raise PhantomImpedancePolicyError(f"{key} is not a phantom policy limit")
    resolved = (
        dict(policy)
        if policy is not None
        else load_active_phantom_impedance_policy()
    )
    if key not in resolved:
        raise PhantomImpedancePolicyError(f"Phantom policy is missing {key}")
    return _finite_positive(resolved[key], key)


def active_phantom_policy_status(*, policy: Mapping[str, Any] | None = None) -> str:
    """Return the lifecycle status the phantom-contact policy record actually holds.

    Any stage that stamps the policy's lifecycle into a durable record - a run
    manifest, a technical-validation workflow state, a release-validation
    readiness statement - reads it from here instead of keeping a literal of its
    own. A literal cannot be kept in step with the authority, and a record that
    names the wrong lifecycle is false provenance about whether the human
    researcher has approved the policy. Reading fails closed when no valid
    authority record can be loaded.
    """

    resolved = (
        dict(policy)
        if policy is not None
        else load_active_phantom_impedance_policy()
    )
    status = resolved.get("status")
    if status not in ALLOWED_STATES:
        raise PhantomImpedancePolicyError("Phantom policy lifecycle status is unavailable")
    return str(status)


def active_phantom_policy_projection(
    *, policy: Mapping[str, Any] | None = None
) -> dict[str, Any]:
    """Return the operator-facing projection of the active phantom-contact policy.

    The operator panel's phantom-contact card states the lifecycle of the policy
    *record*, and step 2a of the operator walkthrough reads it with no run
    started. Until this projection existed the panel could only learn that
    lifecycle from a technical-validation workflow's own saved state, which is
    written by
    :meth:`eeg.testing.technical_workflows.TechnicalValidationWorkflows.begin`.
    On a host where no phantom workflow had ever been started the panel therefore
    had nothing to read and fell back to "absent", telling the operator that the
    approved policy was unavailable while the authority record on disk was
    approved and loading correctly.

    The lifecycle here comes from :func:`active_phantom_policy_status`, the same
    single source the workflow projection and the run manifests read, so the card
    cannot drift from the record. Reading fails closed: when no valid authority
    record can be read the projection says ``absent`` and carries the reason,
    rather than implying a lifecycle nobody recorded.
    """

    try:
        resolved = (
            validate_phantom_impedance_policy(policy)
            if policy is not None
            else load_active_phantom_impedance_policy()
        )
        status = active_phantom_policy_status(policy=resolved)
    except PhantomImpedancePolicyError as exc:
        logger.warning("Active phantom contact policy is not readable: %s", exc)
        return {
            "policy_id": None,
            "status": "absent",
            "digest": None,
            "units": None,
            "approval_effect": "none",
            "reason": str(exc),
        }
    return {
        "policy_id": resolved["policy_id"],
        "status": status,
        "digest": resolved["digest"],
        "units": resolved["units"],
        "approval_effect": "none",
    }


def within_scan_max_to_median_ratio(*, policy: Mapping[str, Any] | None = None) -> float:
    """Return the within-scan maximum-to-median balance ratio from the policy."""

    return policy_limit("within_scan_max_to_median_ratio", policy=policy)


def applied_phantom_limit(
    name: str,
    *,
    policy: Mapping[str, Any] | None = None,
    investigator_approval: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Reconcile the two authorities that can carry a phantom limit.

    Two records can legitimately hold these numbers:

    * the versioned policy record read by :func:`policy_limit`, which is the
      *published* authority and the one the analysis stage judges against; and
    * an investigator approval record
      (``InvestigatorValidationService.current_approval("phantom_contact_policy")``),
      whose ``approved_values`` the operator may deliberately set to
      something other than the values in the policy record.

    They cannot simply be collapsed into a single lookup: doing so would discard
    an investigator decision, and scientific thresholds are the human
    researcher's alone (CLAUDE.md section 5). So they are reconciled instead.
    The policy value is always resolved; the investigator value is applied when
    one exists; and a disagreement between them is logged at WARNING and
    reported in the returned record. A future divergence is therefore loud
    rather than silent, and no caller keeps a literal of its own.
    """

    policy_value = policy_limit(name, policy=policy)
    approved_values = (investigator_approval or {}).get("approved_values")
    raw = approved_values.get(name) if isinstance(approved_values, Mapping) else None
    investigator_value = None if raw is None else _finite_positive(raw, name)
    applied = policy_value if investigator_value is None else investigator_value
    agree = investigator_value is None or investigator_value == policy_value
    if not agree:
        logger.warning(
            "Phantom contact limit %s diverges: investigator approval says %s, "
            "policy record %s says %s. Applying the investigator value.",
            name, investigator_value, POLICY_ID, policy_value,
        )
    return {
        "name": name,
        "limit": applied,
        "policy_value": policy_value,
        "investigator_value": investigator_value,
        "source": "policy_record" if investigator_value is None else "investigator_approval",
        "authorities_agree": agree,
    }


def resolve_impedance_policy(
    input_type: Any,
    *,
    purpose: str,
    authority: Mapping[str, Any] | None = None,
    allow_test_only: bool = False,
    isolated_test: bool = False,
) -> dict[str, Any]:
    resolved = normalize_impedance_input_type(input_type)
    normalized_purpose = str(purpose or "").strip().upper()
    if resolved == DUMMY_LOAD_INPUT:
        return {
            "input_type": resolved,
            "status": "not_applicable",
            "evaluable": False,
            "production_eligible": False,
            "reason": "A passive dummy load requires its own declared fixture contract",
            "policy": None,
        }
    if resolved == HUMAN_OR_OTHER_INPUT:
        return {
            "input_type": resolved,
            "status": "unsupported",
            "evaluable": False,
            "production_eligible": False,
            "reason": "Human or other inputs are unsupported for formal Experiment 1 collection",
            "policy": None,
        }
    if resolved == SYNTHETIC_FIXTURE_INPUT:
        return {
            "input_type": resolved,
            "status": "test_only",
            "evaluable": False,
            "production_eligible": False,
            "reason": "Synthetic impedance cannot satisfy production policy",
            "policy": None,
        }
    policy = validate_phantom_impedance_policy(
        authority if authority is not None else load_active_phantom_impedance_policy(),
        require_approved=normalized_purpose == "MAIN_EXPERIMENT",
        allow_test_only=allow_test_only,
        isolated_test=isolated_test,
    )
    return {
        "input_type": resolved,
        "status": policy["status"],
        "evaluable": policy["status"] in {CANDIDATE_STATUS, APPROVED_STATUS} and (
            normalized_purpose == "TECHNICAL_VALIDATION" or is_approved(policy["status"])
        ),
        "production_eligible": is_approved(policy["status"]) and not bool(policy.get("test_only")),
        "reason": (
            "Candidate policy may produce qualification evidence but cannot authorize Main collection"
            if policy["status"] == CANDIDATE_STATUS
            else (
                "Rejected or superseded policy is not evaluable"
                if policy["status"] in {REJECTED_STATUS, SUPERSEDED_STATUS}
                else None
            )
        ),
        "policy": policy,
    }


__all__ = [
    "ACTIVE_POLICY_PATH", "CANONICAL_UNIT", "CHANNEL_POSITION_MAP", "DUMMY_LOAD_INPUT",
    "FROZEN_CONTACT_LIMITS",
    "HUMAN_OR_OTHER_INPUT", "MEASUREMENT_METHOD_ID", "POLICY_ID", "POLICY_LIMIT_KEYS",
    "PhantomImpedancePolicyError", "SCHEMA_VERSION", "SYNTHETIC_FIXTURE_INPUT",
    "TEST_SCHEMA_VERSION", "WATERMELON_INPUT",
    "active_phantom_policy_projection", "active_phantom_policy_status",
    "applied_phantom_limit",
    "canonical_impedance_unit",
    "load_active_phantom_impedance_policy", "normalize_impedance_input_type",
    "phase_absolute_max_kohm", "policy_limit",
    "resolve_impedance_policy", "validate_phantom_impedance_policy",
    "within_scan_max_to_median_ratio",
]
