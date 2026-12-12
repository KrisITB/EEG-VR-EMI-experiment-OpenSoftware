"""technical-validation campaigns analysed as a pipeline test.

A technical-validation (TV) campaign may be put through analysis and report in
PIPELINE-TEST mode, to test the software on real recordings. The report is
stamped as a pipeline test (the same marking as the synthetic reports), is
never cited as a result, and its data never join Main.

This module is read-only: it inspects the saved TV campaign, decides whether
it is complete enough to analyse, and builds the small mode record that the
analysis/report stamp. It never writes anything, so a refused (partial)
campaign leaves no output behind, and it never reads or writes Main's
locations (``experiment1/main``).
"""

from __future__ import annotations

import json
from pathlib import Path

from eeg.run_count import study_run_count, validate_run_count

from .contracts import AnalysisError

PIPELINE_TEST_MODE = "PIPELINE_TEST"
TV_SOURCE = "technical_validation"
PIPELINE_TEST_MARKING_ID = "pipeline_test_non_scientific_v1"
# A TV attempt is a COMPLETED Run when it reached the post-stop stage a real Run reaches
# (run_manager sets AWAITING_SD at stop; SD attach and QC advance it). ABORTED, RESERVED,
# RECORDING and REJECTED never count. Non-scientific inclusion rule for a never-cited
# pipeline-test report; it is not a QC rule.
COMPLETED_RUN_DISPOSITIONS = frozenset({
    "acquisition_complete", "awaiting_sd", "sd_attached", "qc_running",
    "qc_passed", "qc_failed", "not_evaluable", "accepted",
})
# The extraction (eeg/extraction/ordinary.py) reads only an SD-finalized attempt that has an
# SD raw file; mirror that so a counted slot can actually be extracted.
SD_READY_DISPOSITIONS = frozenset({"sd_attached", "qc_passed", "qc_failed", "not_evaluable"})
SD_FILE_MISSING = "SD file not attached"
NOT_RECORDED = "not recorded"
# the one fixed statement the experimenter signs (by name) for a technical test. It is stored
# verbatim in every confirmation record; no distance or facing is entered or measured.
PLACEMENT_CONFIRMATION_STATEMENT = (
    "TECHNICAL TEST: I confirm the VR headset is at least 2 m from the phantom and not facing it (D-84)."
)
#: pm256 ("Software says 2 m", D-152; contract R3): confirmations signed before pm256 carry
#: the 1 m statement. They stay readable (an earlier campaign's pipeline-test report still
#: rebuilds) and their report line quotes the distance of the statement actually stored.
#: New confirmations are only ever written with :data:`PLACEMENT_CONFIRMATION_STATEMENT`.
LEGACY_PLACEMENT_STATEMENTS = (
    "TECHNICAL TEST: I confirm the VR headset is at least 1 m from the phantom and not facing it (D-84).",
)
_PLACEMENT_DISTANCE_TEXT = {
    PLACEMENT_CONFIRMATION_STATEMENT: "at least 2 m",
    LEGACY_PLACEMENT_STATEMENTS[0]: "at least 1 m",
}
READABLE_PLACEMENT_STATEMENTS = tuple(_PLACEMENT_DISTANCE_TEXT)


_NOT_CHECKED = object()

#: The TV campaign's slot count (its planned Run count, ``eeg.run_count``) when the caller names
#: none: the configured study count (24 Runs, 12 pairs by default). A 6-Run campaign (slots 1..6,
#: 3 odd/even pairs) is assessed when its caller passes ``slot_count=6``.
DEFAULT_SLOT_COUNT = study_run_count()
#: The Run sequence allocation (``experiment_manifests/experiment1.v1``) has the study count of
#: slots; a campaign cannot plan a slot the allocation does not hold.
MAX_SLOT_COUNT = study_run_count()


def validate_slot_count(slot_count) -> int:
    """The planned Run count (``eeg.run_count.validate_run_count``), at most the allocation's slots."""

    try:
        planned = validate_run_count(slot_count)
    except ValueError as exc:
        raise AnalysisError("unsupported_input_contract", f"TV campaign slot count: {exc}") from exc
    if planned > MAX_SLOT_COUNT:
        raise AnalysisError(
            "unsupported_input_contract",
            f"TV campaign slot count {planned} exceeds the {MAX_SLOT_COUNT} slots of the Run sequence allocation",
        )
    return planned


class TechnicalValidationCampaignRefused(AnalysisError):
    """The TV campaign is not a complete set of its planned Run count; nothing was produced."""

    def __init__(self, message: str, *, missing_slots=(), broken_pairs=(), ambiguous_slots=(), reason_code=None):
        details = {
            "missing_slots": list(missing_slots),
            "broken_pairs": list(broken_pairs),
            "ambiguous_slots": list(ambiguous_slots),
        }
        if reason_code:
            details["reason_code"] = reason_code
        super().__init__("technical_validation_campaign_incomplete", message, details=details)


def reject_main_location(path: str | Path) -> Path:
    """Refuse any path inside Main's tree (``.../experiment1/main/...``)."""

    parts = Path(path).parts
    for index, part in enumerate(parts[:-1]):
        if part == "experiment1" and parts[index + 1] == "main":
            raise AnalysisError(
                "pipeline_test_main_location_refused",
                "Pipeline-test mode never reads or writes Main's locations",
            )
    return Path(path)


def _attempt_number(name: str) -> int:
    try:
        return int(name.rsplit("_", 1)[1])
    except (IndexError, ValueError):
        return -1


def _read_attempts(root: Path) -> tuple[list[dict], dict[int, list[str]]]:
    """Every attempt under ``root`` as a flat record; unreadable manifests listed per slot."""

    records: list[dict] = []
    unreadable: dict[int, list[str]] = {}
    for number in range(1, MAX_SLOT_COUNT + 1):
        slot_root = root / f"run_{number:03d}"
        if not slot_root.is_dir():
            continue
        for attempt in sorted(slot_root.glob("attempt_*"), key=lambda path: _attempt_number(path.name)):
            try:
                manifest = json.loads((attempt / "run_manifest.json").read_text(encoding="utf-8"))
                meta = manifest["operational_metadata"]
                identity = manifest["scientific_identity"]
                disposition = str(meta["disposition"]).strip().lower()
                has_sd = any(
                    isinstance(item, dict) and item.get("role") == "sd"
                    for item in meta.get("raw_files") or []
                )
                snapshot = meta.get("purpose_snapshot") if isinstance(meta.get("purpose_snapshot"), dict) else {}
                campaign = meta.get("campaign_id") or snapshot.get("campaign_id")
                started = str(meta.get("started_at") or "")
            except (OSError, ValueError, KeyError, TypeError, AttributeError):
                unreadable.setdefault(number, []).append(attempt.name)
                continue
            records.append({
                "slot": number,
                "attempt_id": attempt.name,
                "attempt_number": _attempt_number(attempt.name),
                "disposition": disposition,
                "campaign_id": str(campaign) if campaign else None,
                "has_sd": has_sd,
                "started_at": started,
                "identity": identity,
            })
    return records, unreadable


def assess_technical_validation_campaign(
    data_root: str | Path,
    context_id: str,
    *,
    campaign_id: str | None = None,
    placement_confirmation=_NOT_CHECKED,
    slot_count: int | None = None,
) -> dict:
    """Check that ONE technical-validation campaign has its planned Run count of usable Runs:
    with ``slot_count=N``, N usable Runs in slots 1..N, N/2 reversal pairs (N even, 2..the
    allocation's slots); with none, the study count (24 Runs, 12 pairs by default).

    Read-only. Only attempts carrying the campaign's ``campaign_id`` (manifest
    ``operational_metadata.campaign_id`` or ``purpose_snapshot.campaign_id``) are considered;
    attempts without one, and other campaigns' attempts, never fill a slot. ``campaign_id=None``
    selects the campaign of the most recently started attempt. Per slot the counted attempt is the newest (highest attempt number) COMPLETED one;
    earlier attempts of the slot are repeats it supersedes. It must also have its SD file.

    Raises :class:`TechnicalValidationCampaignRefused` naming the missing slots (and why), the
    broken pairs and any ambiguous slot. Otherwise returns ``{"campaign_id", "context_id",
    "source", "accepted_by_slot", "slot_count"}``.
    """

    slots = DEFAULT_SLOT_COUNT if slot_count is None else validate_slot_count(slot_count)
    if not context_id or Path(context_id).name != context_id:
        raise AnalysisError("unsupported_input_contract", "TV campaign context id is unsafe")
    root = reject_main_location(Path(data_root) / "experiment1" / TV_SOURCE / context_id)
    records, unreadable = _read_attempts(root)
    attributed = [row for row in records if row["campaign_id"]]
    unattributed = [row for row in records if not row["campaign_id"]]
    if campaign_id is None and attributed:
        newest = max(attributed, key=lambda row: (row["started_at"], row["slot"], row["attempt_number"]))
        campaign_id = newest["campaign_id"]
    mine = [row for row in attributed if row["campaign_id"] == campaign_id]

    accepted: dict[int, dict] = {}
    missing: list[int] = []
    sd_missing: list[int] = []
    ambiguous: list[int] = sorted(number for number in unreadable if number <= slots)
    for number in range(1, slots + 1):
        if number in unreadable:
            continue
        completed = [
            row for row in mine
            if row["slot"] == number and row["disposition"] in COMPLETED_RUN_DISPOSITIONS
        ]
        if not completed:
            missing.append(number)
            continue
        newest = max(completed, key=lambda row: row["attempt_number"])
        if newest["disposition"] not in SD_READY_DISPOSITIONS or not newest["has_sd"]:
            missing.append(number)
            sd_missing.append(number)
            continue
        accepted[number] = {
            "attempt_id": newest["attempt_id"],
            "identity": newest["identity"],
            # report row: the newest completed attempt is used even when it failed QC
            # so the report must say which it was. Reporting only; not a QC rule.
            "disposition": newest["disposition"],
        }
    broken: list[str] = []
    for first in range(1, slots + 1, 2):
        pair_label = f"slots {first}-{first + 1}"
        a, b = accepted.get(first), accepted.get(first + 1)
        if a is None or b is None:
            broken.append(f"{pair_label}: no usable Run in "
                          + ", ".join(f"slot {n}" for n in (first, first + 1) if n not in accepted))
            continue
        ia, ib = a["identity"], b["identity"]
        if (
            ia.get("reversal_pair_id") != ib.get("reversal_pair_id")
            or list(ib.get("condition_sequence") or [])
            != list(reversed(ia.get("condition_sequence") or []))
        ):
            broken.append(f"{pair_label}: the two counted Runs are not an exact reversal pair")
    if missing or ambiguous or broken:
        notes = []
        if sd_missing:
            notes.append(f"{SD_FILE_MISSING} for slots {sd_missing}")
        if campaign_id is None:
            notes.append("no attempt carries a campaign id, so no campaign could be selected")
        elif unattributed:
            notes.append(
                f"{len(unattributed)} attempt(s) carry no campaign id and were not considered"
            )
        raise TechnicalValidationCampaignRefused(
            f"Technical-validation campaign {campaign_id or '(none)'} is not a complete {slots}-Run set; "
            f"nothing was analysed. Missing completed Runs in slots {missing or 'none'}; "
            f"broken pairs {broken or 'none'}; slots with an unreadable attempt manifest "
            f"{ambiguous or 'none'}"
            + (f" (unreadable: {unreadable})" if ambiguous else "")
            + (". " + "; ".join(notes) if notes else "")
            + ".",
            missing_slots=missing,
            broken_pairs=broken,
            ambiguous_slots=ambiguous,
        )
    if placement_confirmation is not _NOT_CHECKED:  # callers that gate the confirmation separately omit it
        require_d84_confirmation(placement_confirmation, campaign_id=campaign_id)
    return {
        "campaign_id": campaign_id,
        "context_id": context_id,
        "source": TV_SOURCE,
        "accepted_by_slot": accepted,
        "slot_count": slots,
    }


def normalize_placement_confirmation(raw: dict | None) -> dict:
    """The experimenter's confirmation record; absent (or not the fixed statement) = 'not recorded'."""

    if (
        not isinstance(raw, dict)
        or raw.get("statement") not in READABLE_PLACEMENT_STATEMENTS
        or not str(raw.get("confirmed_by") or "").strip()
        or not raw.get("confirmed_at")
    ):
        return {"recorded": False}
    return {
        "recorded": True,
        "statement": raw["statement"],
        "confirmed_by": str(raw["confirmed_by"]).strip(),
        "confirmed_at": str(raw["confirmed_at"]),
        "campaign_id": raw.get("campaign_id"),
        "confirmation_id": raw.get("confirmation_id"),
    }


def headset_placement_statement(confirmation: dict | None, *, count: int | None = None) -> str:
    """One report line. It is an experimenter's confirmation, never a measured distance."""

    confirmation = confirmation if isinstance(confirmation, dict) else {}
    if not confirmation.get("recorded"):
        return f"Headset placement (D-84): {NOT_RECORDED}."
    # pm256 R3: quote the distance of the statement actually stored (2 m now; 1 m legacy).
    distance = _PLACEMENT_DISTANCE_TEXT.get(confirmation.get("statement"), "at least 2 m")
    if isinstance(count, int) and count > 1:
        who = (
            f"{count} confirmations recorded for this campaign; newest by {confirmation['confirmed_by']} "
            f"at {confirmation['confirmed_at']}"
        )
        return (
            f"Headset placement (D-84, experimenter confirmation, not measured): {who}: the VR headset was "
            f"{distance} from the phantom and not facing it."
        )
    return (
        f"Headset placement (D-84, experimenter confirmation, not measured): {confirmation['confirmed_by']} "
        f"confirmed on {confirmation['confirmed_at']} that the VR headset was {distance} from the "
        "phantom and not facing it."
    )


def require_d84_confirmation(confirmation: dict | None, *, campaign_id: str | None) -> dict:
    """Fail closed unless the campaign has the experimenter's placement confirmation.

    The confirmation must be bound to ``campaign_id`` (the campaign being analysed) a
    confirmation bound to another campaign, or to none, never applies. Returns the normalised
    record; otherwise raises :class:`TechnicalValidationCampaignRefused` with a plain message.
    A record that exists but is not the fixed statement is reported as invalid
    (``reason_code`` ``placement_confirmation_invalid``), not as missing.
    """

    normalized = normalize_placement_confirmation(confirmation)
    if not normalized.get("recorded"):
        if isinstance(confirmation, dict) and confirmation:
            raise TechnicalValidationCampaignRefused(
                "A headset placement confirmation is recorded for this campaign, but it is not the fixed "
                "D-84 statement with a name and a time; it cannot be used. Record a new confirmation. "
                "Nothing was analysed.",
                reason_code="placement_confirmation_invalid",
            )
        raise TechnicalValidationCampaignRefused(
            "No headset placement confirmation is recorded for this campaign; pipeline-test analysis of a "
            "technical-validation campaign needs it (D-84). Nothing was analysed.",
            reason_code="placement_confirmation_missing",
        )
    bound = normalized.get("campaign_id")
    if not campaign_id or not bound or bound != campaign_id:
        raise TechnicalValidationCampaignRefused(
            "No headset placement confirmation is recorded for this campaign; the one supplied is "
            + ("not bound to any campaign" if not bound else "bound to a different campaign")
            + ". Pipeline-test analysis of a technical-validation campaign needs its own (D-84). "
            "Nothing was analysed.",
            reason_code="placement_confirmation_missing",
        )
    return normalized


def slot_qc_outcome(disposition: str | None) -> str:
    """Plain words for a counted attempt's QC state (reporting only)."""

    value = str(disposition or "").strip().lower()
    if value in {"qc_passed", "accepted"}:
        return "accepted"
    if value == "qc_failed":
        return "failed QC"
    return f"no QC verdict ({value or 'unknown'})"


def slot_attempt_rows(assessment: dict) -> list[dict]:
    rows = []
    for slot, entry in sorted((assessment.get("accepted_by_slot") or {}).items()):
        disposition = entry.get("disposition")
        rows.append({
            "slot": int(slot),
            "attempt_id": entry.get("attempt_id"),
            "disposition": disposition,
            "qc_outcome": slot_qc_outcome(disposition),
        })
    return rows


def pipeline_test_mode_record(
    assessment: dict, placement_confirmation: dict | None = None, *, confirmation_count: int | None = None
) -> dict:
    placement = normalize_placement_confirmation(placement_confirmation)
    if placement.get("recorded") and confirmation_count:
        placement["confirmation_count"] = int(confirmation_count)
    return {
        "mode": PIPELINE_TEST_MODE,
        "decision": "D-84",
        "source": TV_SOURCE,
        "campaign_context": assessment["context_id"],
        "campaign_id": assessment.get("campaign_id"),
        "marking_id": PIPELINE_TEST_MARKING_ID,
        "cited_as_result": False,
        "joins_main": False,
        "reads_main_locations": False,
        "writes_main_locations": False,
        "placement_confirmation": placement,
        "headset_placement_statement": headset_placement_statement(placement, count=confirmation_count),
        "slot_attempts": slot_attempt_rows(assessment),
    }
