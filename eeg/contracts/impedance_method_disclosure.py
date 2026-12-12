"""How the impedance method's approval is stated (D2, PM pm145-pm147).

The human researcher: "Approved doesn't mean validated." An approved method record
names its basis (``eeg.contracts.approval.APPROVAL_BASES``); under
``approved_without_empirical_validation`` each of the three physical checks is
``not_performed`` with its reason. This module builds the one plain statement every
reader uses -- the investigator approval, Main readiness and the report -- from the
record alone, and holds ledger T-270's limitation sentence.

Pure stdlib, like the rest of ``eeg.contracts``, so the report package can use it
without importing the estimator (numpy/scipy) the method authority module needs.
"""

from __future__ import annotations

from datetime import date
from typing import Any, Mapping

from eeg.contracts.approval import (
    APPROVAL_BASES,
    APPROVAL_BASIS_FIELD,
    EMPIRICAL_VALIDATION_BASIS,
    is_approved,
)

PHYSICAL_VALIDATIONS = ("passive_fixture_validation", "pinned_gui_comparison", "watermelon_confirmation")
NOT_PERFORMED = "not_performed"

#: Ledger T-270's limitation sentence, quoted as the ledger states it; the report
#: carries it wherever it states the method's approval.
ABSOLUTE_ACCURACY_LIMITATION = (
    "Limitation: the current (T-246) impedance method's absolute accuracy has not been "
    "verified on a passive bench fixture; its values track its own tone (rho 0.997) and "
    "the contact rules (500 kOhm, 3x, 2x) are applied to it."
)

_CHECK_LABELS = {
    "passive_fixture_validation": "passive fixture validation",
    "pinned_gui_comparison": "pinned GUI comparison",
    "watermelon_confirmation": "watermelon confirmation",
}


def _iso_day(value: Any) -> str | None:
    """The ``YYYY-MM-DD`` day a record timestamp names, or ``None`` when it names none."""

    if not isinstance(value, str):
        return None
    day = value.strip()[:10]
    try:
        date.fromisoformat(day)
    except ValueError:
        return None
    return day


def current_approval_date(record: Mapping[str, Any] | None) -> str | None:
    """The day of the CURRENT approval of a method record, read from the record itself.

    PM pm406 item 1: "a decision stands until a later one overrides it". The record's
    ``effective_timestamp`` is the day it took effect as approved (2026-11-24 for the
    current record), later than ``investigator_approval.approved_at`` (2026-11-09) when
    the approval was renewed. An ``effective_timestamp`` that is missing, not a date, or
    earlier than ``approved_at`` cannot name a later approval, so the record's own
    ``approved_at`` day is kept. ``None`` when the record names no approval day.
    """

    if not isinstance(record, Mapping):
        return None
    approved = _iso_day((record.get("investigator_approval") or {}).get("approved_at"))
    if approved is None:
        return None
    effective = _iso_day(record.get("effective_timestamp"))
    return effective if effective is not None and effective > approved else approved


def approval_disclosure(record: Mapping[str, Any] | None) -> str | None:
    """The plain statement of how an approved method record was approved, or ``None``.

    Built only from the record (the current approval date, ``current_approval_date``,
    and, under the D2 basis, the three recorded reasons), so every place that states the
    approval states the same thing. A record that is not approved, or names no basis,
    has no disclosure. Only NEW statements are built here; a statement already stored in
    a record is shown as stored, never rebuilt.
    """

    if not isinstance(record, Mapping) or not is_approved(record.get("status")):
        return None
    date_text = current_approval_date(record) or ""
    basis = record.get(APPROVAL_BASIS_FIELD)
    if not date_text or basis not in APPROVAL_BASES:
        return None
    lead = f"approved by the investigator ({date_text})"
    if basis == EMPIRICAL_VALIDATION_BASIS:
        return lead + "; empirical validation passed: " + ", ".join(_CHECK_LABELS.values())
    reasons = []
    for name in PHYSICAL_VALIDATIONS:
        reason = str((record.get(name) or {}).get("reason") or "").strip()
        if not reason:
            return None
        reasons.append(f"{_CHECK_LABELS[name]}: {reason}")
    return lead + "; empirical validation not performed: " + " ".join(reasons)


__all__ = [
    "ABSOLUTE_ACCURACY_LIMITATION",
    "NOT_PERFORMED",
    "PHYSICAL_VALIDATIONS",
    "approval_disclosure",
    "current_approval_date",
]
