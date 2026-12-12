"""Read-only projection of the simple active software-validation record."""

from __future__ import annotations

from pathlib import Path

from eeg.contracts.approval import is_approved
from eeg.software_validation import assess_software_validation


PROJECT_ROOT = Path(__file__).resolve().parents[1]
SOFTWARE_VALIDATION_DIRECTORY = PROJECT_ROOT / "software_validation"
SOFTWARE_VALIDATION_RECORD = SOFTWARE_VALIDATION_DIRECTORY / "validation.json"
RECORD_SCHEMA = "experiment1_software_validation_readiness.v1"
READY_MESSAGE = "Software validation passed; hardware revalidation required"
INVALIDATED_MESSAGE = "Software changed after validation — validation required"


def _signed_technical_validation_set_present(investigator_validation) -> bool:
    """Display only: whether a current Protocol-signed technical-validation
    set exists. Any failure reads as absent (the note is then shown)."""

    if investigator_validation is None:
        return False
    try:
        return investigator_validation.current_technical_validation_set() is not None
    except Exception:
        return False


def hardware_validation_readiness(investigator_validation=None) -> dict:
    assessment = assess_software_validation(SOFTWARE_VALIDATION_RECORD, PROJECT_ROOT)
    record = assessment.get("record") or {}
    software_valid = bool(assessment["software_validation_valid"])
    hardware_status = record.get("hardware_status", "hardware_revalidation_required")
    technical_status = "not_approved"
    main_status = record.get("main_status", "blocked")
    # Constant-false by design: nothing here may grant the technical-validation
    # approval. The token it is measured against is the shared one, so the gate
    # cannot drift open by someone changing what "approved" is spelled elsewhere.
    approvals_present = is_approved(technical_status)
    applicability = (
        investigator_validation.software_applicability(
            validation_id=record.get("validation_id"),
            validated_commit=record.get("tested_commit"),
            current_commit=assessment.get("current_commit", "not_available"),
        )
        if investigator_validation is not None
        else {
            "status": "current" if software_valid else "review_required",
            "exact_match": software_valid,
            "decision": None,
        }
    )
    non_commit_reasons = [
        reason for reason in assessment.get("reasons", [])
        if reason != "tested code does not match the software validation record"
    ]
    if non_commit_reasons:
        applicability = {
            **applicability,
            "status": "review_required",
            "blocking_validation_reasons": non_commit_reasons,
        }
    ready_for_main = software_valid and hardware_status == "passed" and approvals_present and main_status != "blocked"
    reasons = list(assessment["reasons"])
    if hardware_status != "passed":
        reasons.append("required hardware validation is absent")
    if not approvals_present and not _signed_technical_validation_set_present(investigator_validation):
        # P5: this software-validation record never grants
        # the technical-validation set (ready_for_main stays False); the
        # Protocol signature records it. Named only while no current signed
        # set exists.
        reasons.append(
            "signature's validation items are not signed: they are recorded only by "
            "the Protocol signature (Preparation, step 5)"
        )
    if main_status == "blocked":
        reasons.append("Main remains blocked")
    return {
        "schema_version": RECORD_SCHEMA,
        "status": (
            "software_validation_passed_hardware_revalidation_required"
            if software_valid else "software_validation_required"
        ),
        "validation_id": record.get("validation_id"),
        "tested_commit": record.get("tested_commit"),
        "current_git_commit": assessment.get("current_commit", "not_available"),
        "software_validation_valid": software_valid,
        "validation_valid": software_valid,
        "exact_commit_match": applicability["exact_match"],
        "software_applicability": applicability,
        "tracked_worktree_clean": assessment.get("tracked_worktree_clean", False),
        "staged_clean": assessment.get("staged_clean", False),
        "readiness_message": READY_MESSAGE if software_valid else INVALIDATED_MESSAGE,
        "validation_invalidation_reasons": assessment["reasons"],
        "overall_readiness_blockers": reasons,
        "active_validation_record": "software_validation/validation.json" if record else None,
        "historical_capsules": "read_only_compatibility_only",
        "hardware_status": hardware_status,
        "real_hardware_validation_status": "not_completed_for_final_software",
        "hardware_revalidation_required": hardware_status != "passed",
        "hardware_diagnostics_permission": "equipment_prerequisites_only",
        "technical_validation_approval": technical_status,
        "main_experiment_collection": "blocked",
        "analysis_lock_status": record.get(
            "analysis_lock_status",
            "locked_unless_current_study_phase_independently_allows_analysis",
        ),
        "ready_for_main": ready_for_main,
        "no_automatic_approval_or_promotion": True,
        "impedance_method_status": record.get("impedance_method_status", "investigator_review_required"),
        "phantom_policy_status": record.get("phantom_policy_status", "investigator_review_required"),
    }


__all__ = [
    "INVALIDATED_MESSAGE", "PROJECT_ROOT", "READY_MESSAGE", "RECORD_SCHEMA",
    "SOFTWARE_VALIDATION_DIRECTORY", "SOFTWARE_VALIDATION_RECORD",
    "hardware_validation_readiness",
]
