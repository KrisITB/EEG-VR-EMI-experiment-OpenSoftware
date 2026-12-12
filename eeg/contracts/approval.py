"""The one place that decides what counts as an approved Experiment 1 record.

The T-CMS central-record check
(``docs/coordination/T_CMS_CENTRAL_RECORD_CHECK_2026-09-06.md``) found
five independently coded "is this approved" checks. Each spelled the ``approved``
token out for itself, and two of them re-implemented the same
lifecycle-versus-approval-record validation almost line for line, so a
correctness fix applied to one had nothing carrying it to the other.

This module holds the token, the lifecycle vocabulary and the shared validation.
It is deliberately dependency-free stdlib so that every stage -- acquisition,
analysis, the contracts layer and the operator routes -- can read it without
importing anything that could pull runtime state across a pipeline boundary.

What this module does **not** do is unify record *schemas*. The detached
allocation-approval record uses ``pending`` where the two authority records use
``candidate``; that difference belongs to the record definitions and changing it
would be a methodology decision, not a refactor. Only the approved token itself
is shared, and each caller keeps its own error type and its own wording.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, Iterable


APPROVED_STATUS = "approved"
CANDIDATE_STATUS = "candidate"
REJECTED_STATUS = "rejected"
SUPERSEDED_STATUS = "superseded"

#: The lifecycle vocabulary shared by the versioned authority records
#: (phantom contact policy, impedance measurement method).
LIFECYCLE_STATES = frozenset(
    {CANDIDATE_STATUS, APPROVED_STATUS, REJECTED_STATUS, SUPERSEDED_STATUS}
)

#: The exact field set an investigator-approval sub-record must carry.
INVESTIGATOR_APPROVAL_FIELDS = frozenset({"approved", "approved_by", "approved_at"})

#: D2 (PM pm145-pm147; the human researcher: "Approved doesn't mean validated"):
#: the basis an approved record names. ``None`` is never a basis; a record that
#: is not approved names none.
APPROVAL_BASIS_FIELD = "approval_basis"
EMPIRICAL_VALIDATION_BASIS = "empirical_validation"
WITHOUT_EMPIRICAL_VALIDATION_BASIS = "approved_without_empirical_validation"
APPROVAL_BASES = frozenset({EMPIRICAL_VALIDATION_BASIS, WITHOUT_EMPIRICAL_VALIDATION_BASIS})

APPROVAL_FIELD = "investigator_approval"
STATUS_FIELD = "status"
EFFECTIVE_TIMESTAMP_FIELD = "effective_timestamp"


def is_approved(status: Any) -> bool:
    """Return whether ``status`` is the approved lifecycle token.

    The comparison is exact, exactly as every replaced site's ``== "approved"``
    was: no case folding, no stripping, no truthiness. A record that spells the
    token differently is not approved, and must not be treated as if it were.
    """

    return status == APPROVED_STATUS


@dataclass(frozen=True)
class ApprovalMessages:
    """Per-record wording for the shared validator.

    The messages stay with the caller because they name the record the operator
    is looking at. Only the *logic* is shared; sharing the wording too would
    make failures less legible, not more.
    """

    malformed: str
    disagree: str
    missing_identity: str
    unexpected_metadata: str


def validate_investigator_approval(
    record: dict[str, Any],
    *,
    error_cls: type[Exception],
    messages: ApprovalMessages,
    timestamp: Callable[..., None],
    extra_approved_checks: Iterable[Callable[[], None]] = (),
) -> bool:
    """Validate one record's lifecycle status against its approval sub-record.

    Returns whether the record is approved. Raises ``error_cls`` with the
    caller's own wording when the two disagree, when the approval sub-record is
    malformed, when an approved record lacks investigator identity or a valid
    timestamp, or when an unapproved record carries approval metadata it should
    not have.

    ``extra_approved_checks`` run first inside the approved branch, before the
    investigator-identity check, because a caller may have a stronger
    precondition for approval than identity alone and its failure must be the
    one the operator sees.
    """

    approval = record[APPROVAL_FIELD]
    if not isinstance(approval, dict) or set(approval) != INVESTIGATOR_APPROVAL_FIELDS:
        raise error_cls(messages.malformed)
    approved = is_approved(record[STATUS_FIELD])
    if approval["approved"] is not approved:
        raise error_cls(messages.disagree)
    if approved:
        for check in extra_approved_checks:
            check()
        if not isinstance(approval["approved_by"], str) or not approval["approved_by"].strip():
            raise error_cls(messages.missing_identity)
        timestamp(approval["approved_at"], "investigator approval timestamp", optional=False)
        timestamp(record[EFFECTIVE_TIMESTAMP_FIELD], "effective timestamp", optional=False)
    else:
        if approval["approved_by"] is not None or approval["approved_at"] is not None:
            raise error_cls(messages.unexpected_metadata)
        timestamp(record[EFFECTIVE_TIMESTAMP_FIELD], "effective timestamp", optional=True)
    return approved


__all__ = [
    "APPROVAL_BASES",
    "APPROVAL_BASIS_FIELD",
    "APPROVAL_FIELD",
    "APPROVED_STATUS",
    "ApprovalMessages",
    "CANDIDATE_STATUS",
    "EFFECTIVE_TIMESTAMP_FIELD",
    "EMPIRICAL_VALIDATION_BASIS",
    "INVESTIGATOR_APPROVAL_FIELDS",
    "LIFECYCLE_STATES",
    "REJECTED_STATUS",
    "STATUS_FIELD",
    "SUPERSEDED_STATUS",
    "WITHOUT_EMPIRICAL_VALIDATION_BASIS",
    "is_approved",
    "validate_investigator_approval",
]
