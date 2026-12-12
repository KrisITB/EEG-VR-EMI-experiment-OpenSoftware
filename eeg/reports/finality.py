"""Report-purpose authority slots for Experiment 1 presentation outputs.

These bindings govern whether a report may call itself a final empirical
report.  They do not alter analysis results or confer acquisition authority.

A Main dataset binds the six slots once, at creation, from the freeze record and
the accepted Run manifests (``eeg.extraction.report_authority``); the analysis
copies them into ``source_metadata``. Here a Main report is final only when every
slot is FROZEN, its binding carries no placeholder word, it cites the dataset's
freeze-record digest, and the analysis copy equals the dataset's saved slot; and
then, against the records ON FILE (PR #745 review F1, F4; second review F1, F2): a
freeze record is on file and its digest is the dataset's; the study phase on file is
collection complete or analysis unlocked and the append-only transition journal holds
the PREREGISTRATION_FROZEN event carrying that digest; the dataset's entries, in
formal-run order, are exactly the study's Runs (``eeg.run_count.slot_ids``), each
(Run, attempt) once and each the accepted attempt in
``experiment1/main/accepted_attempts.json``; each Run's manifest is its own
attempt's; and the binder, run again over those saved records (read-only, no
recomputation of any result), gives exactly the saved slots. A pipeline-test report
never binds the slots; it prints the texts below.

The binding wording is a STAGE CONTRACT (second review F3). Finality compares the
binder's exact wording at report time with the wording saved at dataset time, so a
change to that wording (``eeg.extraction.report_authority``) after Main data exist
makes every saved Main dataset non-final: it means rebuilding the dataset and
re-running the analysis, not only regenerating the report.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

from eeg.contracts.report_authority import (
    FROZEN,
    REPORT_AUTHORITY_SLOT_IDS,
    binding_has_placeholder,
    freeze_citation,
    is_digest,
)
from eeg.contracts.study_state import METHODOLOGY_VERSION, StudyPhase
# The one extraction-stage import the report package makes (see
# tests/test_phase7c_architecture.py): the read-only binder over saved records. It
# makes no direct scientific import; numpy loads through the package __init__s;
# scipy and eeg.analysis are not loaded by it (second stats-review of #745, F4).
from eeg.extraction.report_authority import (
    SETTLING_RULE_TEXT,
    build_report_authority_slots,
    load_freeze_record,
    run_set_refusal,
)
from eeg.run_count import main_planned_run_count, slot_ids

from .contracts import ReportError


PIPELINE_TEST_MODE = "PIPELINE_TEST"
FINAL_EMPIRICAL_MODE = "FINAL_EMPIRICAL_REPORT"

#: The state a pipeline-test report prints for every slot.
PIPELINE_TEST_SLOT_STATE = "NOT_BOUND_IN_PIPELINE_TEST"

AUTHORITY_SLOT_DEFINITIONS = (
    (
        "FINAL_METHODOLOGY_AUTHORITY",
        PIPELINE_TEST_SLOT_STATE,
        f"Preregistration v{METHODOLOGY_VERSION} is the methodology; a Main report binds what the "
        "freeze recorded: \"methodology recorded at freeze: <document digest, or not present>; "
        "release v<VERSION>\". The document is a reference and is never compared.",
    ),
    (
        "APPROVED_SETTLING_DURATION",
        PIPELINE_TEST_SLOT_STATE,
        "Settling time A is set per sitting by the headset response check (slowest settle × 1.5; "
        "a slowest settle above 2.0 s blocks) and frozen into each Main Run; a Main report lists "
        "each Run's approved value.",
    ),
    (
        "FINAL_IMPEDANCE_CONTACT_AUTHORITY",
        PIPELINE_TEST_SLOT_STATE,
        "A Main report binds the impedance method and phantom contact policy recorded on every "
        "accepted Run, which must equal the freeze record's.",
    ),
    (
        "FINAL_HARDWARE_IDENTITIES",
        PIPELINE_TEST_SLOT_STATE,
        "A Main report binds the EEG board, firmware, dongle and headset identities recorded on "
        "every accepted Run, which must equal the freeze record's.",
    ),
    (
        "FINAL_SOFTWARE_SOURCE_DEPENDENCY_FREEZE",
        PIPELINE_TEST_SLOT_STATE,
        "A Main report binds the frozen commit, runtime fingerprint, dependency lock and source "
        "archive digests; every accepted Run's runtime fingerprint must equal the frozen one.",
    ),
    (
        "DEFERRED_SD_OVERNIGHT_COLLECTION_METHODOLOGY",
        PIPELINE_TEST_SLOT_STATE,
        f"Preregistration v{METHODOLOGY_VERSION} covers attaching card files after the sitting "
        "(copy the card files and press import); a Main report binds it to the methodology "
        "recorded at freeze.",
    ),
)
assert tuple(row[0] for row in AUTHORITY_SLOT_DEFINITIONS) == REPORT_AUTHORITY_SLOT_IDS


_SETTLING_ENTRY = re.compile(r"(run_\d{3}) ([0-9]+(?:\.[0-9]+)?(?:e[-+]?[0-9]+)?) s")


def settling_values(binding: object) -> list[tuple[str, float]] | None:
    """Each Run's approved settling duration from a saved APPROVED_SETTLING_DURATION
    binding (the binder's own wording, ``eeg.extraction.report_authority._settling``),
    or ``None`` when the text is not exactly that wording. Read-only parsing of the saved
    slot (audit C2); nothing is recomputed."""

    prefix = SETTLING_RULE_TEXT + "; "
    if not isinstance(binding, str) or not binding.startswith(prefix):
        return None
    body = binding[len(prefix):].split("; freeze ", 1)[0]
    values = []
    for item in body.split(", "):
        match = _SETTLING_ENTRY.fullmatch(item)
        if match is None:
            return None
        values.append((match.group(1), float(match.group(2))))
    return values or None


def _pipeline_slots() -> list[dict[str, str]]:
    return [
        {"slot_id": slot_id, "state": state, "binding": binding}
        for slot_id, state, binding in AUTHORITY_SLOT_DEFINITIONS
    ]


def _incomplete(missing: list[str], reasons: dict[str, str]) -> ReportError:
    return ReportError(
        "final_empirical_authority_incomplete",
        "FINAL_EMPIRICAL_REPORT requires all report authority slots to be frozen and bound",
        details={"missing_slots": missing, "slot_reasons": reasons},
    )


def _all_slots(reason: str) -> ReportError:
    return _incomplete(list(REPORT_AUTHORITY_SLOT_IDS), {slot: reason for slot in REPORT_AUTHORITY_SLOT_IDS})


#: The study phases in which Main collection is complete (the freeze lies behind them).
_REPORTABLE_PHASES = (StudyPhase.COLLECTION_COMPLETE.value, StudyPhase.ANALYSIS_UNLOCKED.value)
_STUDY_STATE_DIR = ("acquisition", "experiment1.v1", "study_state")
_ACCEPTED_INDEX_REF = ("experiment1", "main", "accepted_attempts.json")


def _read_json_object(path: Path) -> dict | None:
    """A plain, read-only JSON read; ``None`` when absent, unreadable or not an object."""

    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    return value if isinstance(value, dict) else None


def _journal_freezes_digest(path: Path, digest: str) -> bool:
    """True when the append-only transition journal (written by
    ``Experiment1StudyState.transition``) holds a PREREGISTRATION_FROZEN event whose
    ``operator_supplied_record_references.freeze_record_digest`` is ``digest``. A line
    that does not parse is not an event."""

    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError):
        return False
    for line in lines:
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(event, dict) or event.get("new_state") != StudyPhase.PREREGISTRATION_FROZEN.value:
            continue
        refs = event.get("operator_supplied_record_references")
        if isinstance(refs, dict) and refs.get("freeze_record_digest") == digest:
            return True
    return False


def _verify_study_state_on_file(root: Path, dataset_digest: str) -> None:
    """Second stats-review of #745, F2: a self-consistent ``record_refs`` is not enough.
    The study must be past collection, and the journal must hold the freeze itself."""

    state_dir = root.joinpath(*_STUDY_STATE_DIR)
    phase = (_read_json_object(state_dir / "current.v1.json") or {}).get("study_phase")
    if phase not in _REPORTABLE_PHASES:
        raise _all_slots(
            f"The study phase on file is {phase!r}, not {' or '.join(_REPORTABLE_PHASES)}: "
            "Main collection is not complete"
        )
    if not _journal_freezes_digest(state_dir / "transitions.v1.jsonl", dataset_digest):
        raise _all_slots(
            "The study-state transition journal holds no PREREGISTRATION_FROZEN event "
            "carrying the dataset's freeze-record digest"
        )


def _verify_entries_are_the_accepted_runs(root: Path, entries: list, required: int) -> None:
    """Second stats-review of #745, F1: the entries, in formal-run order, are exactly the
    study's Runs, each (run, attempt) once, each the accepted attempt on file."""

    refusal = run_set_refusal(entries, run_count=required)
    if refusal is not None:
        raise _all_slots(refusal)
    numbers = [entry.get("formal_run_number") for entry in entries]
    if any(isinstance(number, bool) or not isinstance(number, int) for number in numbers):
        raise _all_slots("An accepted Run entry has no whole formal run number")
    ordered = sorted(entries, key=lambda entry: entry["formal_run_number"])
    expected = slot_ids(required)
    if [entry["formal_run_number"] for entry in ordered] != list(range(1, required + 1)) or [
        str(entry["run_id"]) for entry in ordered
    ] != expected:
        raise _all_slots(
            f"The accepted Runs in formal-run order are not {expected[0]} to {expected[-1]} "
            f"in formal slots 1 to {required}"
        )
    pairs = [(str(entry.get("run_id")), str(entry.get("attempt_id"))) for entry in entries]
    if len(set(pairs)) != len(pairs):
        raise _all_slots("A (Run, attempt) pair is listed more than once")
    index = _read_json_object(root.joinpath(*_ACCEPTED_INDEX_REF))
    accepted = index.get("accepted") if index is not None else None
    if not isinstance(accepted, dict):
        raise _all_slots("No readable accepted-attempt index (experiment1/main/accepted_attempts.json) is on file")
    for run_id, attempt_id in pairs:
        row = accepted.get(run_id)
        if not isinstance(row, dict) or str(row.get("attempt_id")) != attempt_id:
            raise _all_slots(f"{run_id}'s {attempt_id} is not the accepted attempt on file")
    for entry, (run_id, attempt_id) in zip(entries, pairs):
        if entry.get("run_manifest_ref") != f"experiment1/main/{run_id}/{attempt_id}/run_manifest.json":
            raise _all_slots(f"{run_id}'s run manifest reference is not its accepted attempt's own")


def _verify_against_records_on_file(data_root, dataset: dict, dataset_digest: str) -> None:
    """The saved slots must be what the records on file give (F1, F4)."""

    if data_root is None:
        raise _all_slots("The freeze record on file was not checked (no data root was given)")
    root = Path(data_root)
    freeze = load_freeze_record(root)
    if freeze is None:
        raise _all_slots(
            "No usable freeze record is on file (none, or its contents no longer match its digest)"
        )
    if freeze["freeze_record_digest"] != dataset_digest:
        raise _all_slots("The dataset's freeze-record digest is not the freeze record on file")
    _verify_study_state_on_file(root, dataset_digest)
    entries = dataset.get("accepted_inputs")
    # PM pm162: the Main planned Run count the first Main booking recorded (24 by default).
    try:
        required = main_planned_run_count(root)
    except Exception as exc:  # noqa: BLE001 -- an unreadable count withholds finality
        raise _all_slots(f"The Main planned Run count cannot be read from the study state ({exc})") from exc
    if dataset.get("run_count") != required or not isinstance(entries, list) or len(entries) != required:
        raise _all_slots(
            f"A Main report binds exactly the {required} planned accepted Runs "
            f"(the dataset records {dataset.get('run_count')!r})"
        )
    _verify_entries_are_the_accepted_runs(root, entries, required)
    rebuilt = build_report_authority_slots(root, entries, freeze_record=freeze, run_count=required)
    saved = dataset.get("report_authority_slots") or {}
    differing = [slot for slot in REPORT_AUTHORITY_SLOT_IDS if rebuilt.get(slot) != saved.get(slot)]
    if differing:
        raise _incomplete(
            differing,
            {
                slot: "The saved slot differs from the slot rebuilt from the freeze record and Run manifests on file"
                + (f": {rebuilt[slot]['reason']}" if rebuilt[slot].get("reason") else "")
                for slot in differing
            },
        )


def resolve_report_finality(
    analysis_manifest: dict,
    *,
    dataset_manifest: dict | None = None,
    data_root: str | Path | None = None,
) -> dict:
    """Resolve test/final mode and fail closed for an unbound empirical report.

    ``dataset_manifest`` is the analysis's saved, verified dataset manifest; a Main
    report needs it to check each slot's cited freeze-record digest. ``data_root``
    is where the freeze record and the accepted Run manifests are on file; a Main
    report without it is never final.
    """

    purpose = analysis_manifest.get("purpose")
    if purpose == PIPELINE_TEST_MODE:
        return {
            "mode": PIPELINE_TEST_MODE,
            "required_authorities_frozen": False,
            "authority_slots": _pipeline_slots(),
        }
    if purpose != "MAIN_EXPERIMENT":
        raise ReportError(
            "report_finality_purpose_invalid",
            "Scientific report purpose is neither PIPELINE_TEST nor MAIN_EXPERIMENT",
        )

    supplied = (analysis_manifest.get("source_metadata") or {}).get(
        "report_authority_slots"
    )
    if not isinstance(supplied, dict):
        reason = "The analysis carries no report authority slots"
        raise _incomplete(list(REPORT_AUTHORITY_SLOT_IDS), {slot: reason for slot in REPORT_AUTHORITY_SLOT_IDS})
    dataset = dataset_manifest if isinstance(dataset_manifest, dict) else {}
    dataset_digest = dataset.get("report_authority_freeze_record_digest")
    dataset_slots = dataset.get("report_authority_slots")
    if not isinstance(dataset_slots, dict):
        dataset_slots = {}

    resolved = []
    missing = []
    reasons: dict[str, str] = {}
    for slot_id in REPORT_AUTHORITY_SLOT_IDS:
        row = supplied.get(slot_id)
        row = row if isinstance(row, dict) else {}
        binding = row.get("binding")
        if row.get("state") != FROZEN:
            reason = str(row.get("reason") or "The slot is not frozen")
        elif binding_has_placeholder(binding):
            reason = "The binding is blank or contains a placeholder word"
        elif not is_digest(dataset_digest):
            reason = "The dataset records no freeze-record digest"
        elif row.get("freeze_record_digest") != dataset_digest or not binding.strip().endswith(
            freeze_citation(dataset_digest)
        ):
            reason = "The slot does not cite the dataset's freeze-record digest"
        elif dataset_slots.get(slot_id) != supplied.get(slot_id):
            reason = "The analysis copy of the slot differs from the dataset's saved slot"
        else:
            resolved.append({"slot_id": slot_id, "state": FROZEN, "binding": binding.strip()})
            continue
        missing.append(slot_id)
        reasons[slot_id] = reason
    if missing:
        raise _incomplete(missing, reasons)
    _verify_against_records_on_file(data_root, dataset, dataset_digest)
    return {
        "mode": FINAL_EMPIRICAL_MODE,
        "required_authorities_frozen": True,
        "authority_slots": resolved,
    }


__all__ = [
    "AUTHORITY_SLOT_DEFINITIONS",
    "FINAL_EMPIRICAL_MODE",
    "PIPELINE_TEST_MODE",
    "PIPELINE_TEST_SLOT_STATE",
    "resolve_report_finality",
]
