"""Record facts in the setup text (audit C1 first part, C2), filled when a report is built.

The fixed report text (:mod:`eeg.reports.report_text`) keeps two labelled placeholders:
the phantom contact-quality acceptance criterion and the refresh-settling duration. This
module replaces each with what the saved records say:

* the criterion, from the approved watermelon-phantom contact policy record
  (``experiment_manifests/experiment1_phantom_contact_impedance.v1.json``, read and
  digest-checked by :func:`eeg.phantom_impedance_policy.load_active_phantom_impedance_policy`).
  In a Main report the record's digest must be the one the FINAL_IMPEDANCE_CONTACT_AUTHORITY
  slot bound from the freeze; otherwise the placeholder stays.
* the settling duration, from the saved APPROVED_SETTLING_DURATION slot (each Run's
  approved value) in a Main report; a pipeline-test report states plainly that it binds
  no per-Run value.

It also states how the impedance method was approved (D2): in a Main report, from the
method record whose id, digest and approval basis the FINAL_IMPEDANCE_CONTACT_AUTHORITY
slot bound ("Method approved by the investigator (<date>); empirical validation not
performed: <reasons>"), always followed by ledger T-270's limitation sentence.

Pure presentation: no statistic is read or computed here.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Mapping

from eeg.contracts.approval import is_approved
from eeg.contracts.canonical_json import canonical_json_sha256
from eeg.contracts.impedance_method_disclosure import ABSOLUTE_ACCURACY_LIMITATION, approval_disclosure
from eeg.contracts.report_authority import FROZEN
from eeg.phantom_impedance_policy import PhantomImpedancePolicyError, load_active_phantom_impedance_policy

from .finality import FINAL_EMPIRICAL_MODE, settling_values
from .report_text import (
    PHANTOM_CRITERION_LEAD,
    PHANTOM_CRITERION_PLACEHOLDER,
    SETTLING_LEAD,
    SETTLING_PLACEHOLDER,
)

SETTLING_RULE_PROSE = (
    "set for each sitting by the headset response check (the slowest settle of the check "
    "times 1.5; a slowest settle above 2.0 s blocks the sitting) and frozen into each Run"
)


def _number(value: float) -> str:
    return f"{float(value):g}"


def _slots(report_finality: Mapping[str, Any] | None) -> dict[str, Mapping[str, Any]]:
    rows = (report_finality or {}).get("authority_slots") or []
    return {str(row.get("slot_id")): row for row in rows if isinstance(row, Mapping)}


def _final(report_finality: Mapping[str, Any] | None) -> bool:
    return (report_finality or {}).get("mode") == FINAL_EMPIRICAL_MODE


def phantom_criterion_text(report_finality: Mapping[str, Any] | None) -> str | None:
    """The criterion sentence body, or ``None`` when it cannot be stated truthfully."""

    try:
        policy = load_active_phantom_impedance_policy()
    except (OSError, ValueError, PhantomImpedancePolicyError):
        return None
    if not is_approved(policy.get("status")):
        return None
    # pm574 A1: the binding check below still compares the policy identifier and digest; the prose
    # names the policy in words and leaves both to the provenance appendix (Appendix C).
    citation = "the approved phantom contact policy; its identifier and digest are in Appendix C"
    if _final(report_finality):
        slot = _slots(report_finality).get("FINAL_IMPEDANCE_CONTACT_AUTHORITY") or {}
        if slot.get("state") != FROZEN or f"phantom policy {policy['policy_id']} {policy['digest']}" not in str(
            slot.get("binding") or ""
        ):
            return None
        citation += "; the freeze record binds it to every accepted Run"
    else:
        citation += "; a pipeline-test report does not bind it to a freeze record"
    unit = "kOhm" if policy.get("units") == "kOhm" else str(policy.get("units"))
    return (
        f"each Run's contact scan before and after the Run passes when every one of the "
        f"{int(policy['required_channel_count'])} channels reads at most "
        f"{_number(policy['preflight_absolute_max'])} {unit} before the Run and at most "
        f"{_number(policy['postflight_absolute_max'])} {unit} after it, no channel reads more than "
        f"{_number(policy['within_scan_max_to_median_ratio'])} times the median of its scan, no channel "
        f"rises more than {_number(policy['postflight_to_preflight_max_ratio'])}-fold from before to "
        f"after the Run, and no channel rails or saturates ({citation})"
    )


#: The method record (read as data; its digest is recomputed here, so a record whose
#: contents do not give its digest is never stated).
IMPEDANCE_METHOD_RECORD_PATH = (
    Path(__file__).resolve().parents[2] / "experiment_manifests" / "experiment1_impedance_measurement_method.v1.json"
)


def _impedance_method_record() -> dict | None:
    try:
        record = json.loads(IMPEDANCE_METHOD_RECORD_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(record, dict):
        return None
    unsigned = {key: value for key, value in record.items() if key != "digest"}
    return record if record.get("digest") == canonical_json_sha256(unsigned) else None


def impedance_method_approval_text(report_finality: Mapping[str, Any] | None) -> str:
    """How the impedance method was approved, then the T-270 limitation sentence.

    The approval is stated only in a Main report whose impedance slot is FROZEN and
    bound exactly this record's id, digest and approval basis; otherwise only the
    limitation sentence is given (it holds for every report).
    """

    if _final(report_finality):
        slot = _slots(report_finality).get("FINAL_IMPEDANCE_CONTACT_AUTHORITY") or {}
        record = _impedance_method_record()
        disclosure = approval_disclosure(record)
        if (
            slot.get("state") == FROZEN
            and disclosure is not None
            and f"impedance method {record['method_id']} {record['digest']} approval_basis {record['approval_basis']} "
            in str(slot.get("binding") or "")
        ):
            sentence = "Method " + disclosure
            return (sentence if sentence.endswith(".") else sentence + ".") + " " + ABSOLUTE_ACCURACY_LIMITATION
    return ABSOLUTE_ACCURACY_LIMITATION


def settling_text(report_finality: Mapping[str, Any] | None) -> str | None:
    """The settling sentence body, or ``None`` when a Main report cannot state it."""

    if not _final(report_finality):
        return (
            SETTLING_RULE_PROSE
            + "; a pipeline-test report binds no per-Run approved value, so none is listed here"
        )
    slot = _slots(report_finality).get("APPROVED_SETTLING_DURATION") or {}
    values = settling_values(slot.get("binding")) if slot.get("state") == FROZEN else None
    if not values:
        return None
    # pm574 A3: one value for every Run is stated once, not repeated per Run.
    if len({_number(seconds) for _, seconds in values}) == 1 and len(values) > 1:
        return SETTLING_RULE_PROSE + f". The approved value is the same for all {len(values)} Runs: {_number(values[0][1])} s"
    listed = ", ".join(f"{run_id} {_number(seconds)} s" for run_id, seconds in values)
    return SETTLING_RULE_PROSE + f". The approved value of each Run: {listed}"


def fill_record_facts(paragraph: Any, report_finality: Mapping[str, Any] | None) -> Any:
    """``paragraph`` with the two setup placeholders replaced where the records allow."""

    if not isinstance(paragraph, str):
        return paragraph
    if PHANTOM_CRITERION_LEAD + PHANTOM_CRITERION_PLACEHOLDER in paragraph:
        text = phantom_criterion_text(report_finality)
        if text is not None:
            paragraph = paragraph.replace(PHANTOM_CRITERION_PLACEHOLDER, text)
    if SETTLING_LEAD + SETTLING_PLACEHOLDER in paragraph:
        text = settling_text(report_finality)
        if text is not None:
            paragraph = paragraph.replace(SETTLING_PLACEHOLDER, text)
    return paragraph


__all__ = ["fill_record_facts", "impedance_method_approval_text", "phantom_criterion_text", "settling_text"]
