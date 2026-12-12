"""Persistent, fail-closed Experiment 1 study-state authority."""

from __future__ import annotations

import json
import re
import threading
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path

from eeg import allow_freeze, main_test_mode

from eeg.contracts.canonical_json import canonical_json_sha256
from eeg.contracts.purpose import AcquisitionPurpose, normalize_acquisition_purpose
from eeg.contracts.report_authority import (
    DONGLE_FIRMWARE_NOT_AVAILABLE_REASON,
    NOT_AVAILABLE,
    compared_hardware_identity,
)
from eeg.cyton_firmware import FIRMWARE_UNKNOWN
from eeg.contracts.study_state import (
    ALLOWED_TRANSITIONS,
    FREEZE_SOURCE_PHASES,
    PREREGISTRATION_NOT_PRESENT_REASON,
    STUDY_STATE_POLICY_ID,
    StudyPhase,
    StudyStateError,
)

import eeg.run_count as run_count_module
from eeg.run_count import (
    MAIN_PLANNED_RUN_COUNT_BELOW_MINIMUM,
    MAIN_PLANNED_RUN_COUNT_CONFIG_UNAVAILABLE,
    MAIN_PLANNED_RUN_COUNT_IMMUTABLE,
    MAIN_PLANNED_RUN_COUNT_INVALID,
    MAIN_PLANNED_RUN_COUNT_RECORD_INVALID,
    PLANNED_COUNT_SOURCE_CONFIGURED,
    PLANNED_COUNT_SOURCE_OPERATOR_CHOICE,
    PLANNED_COUNT_SOURCES,
    PLANNED_MAIN_RUN_COUNT_RECORD_KEY,
    PLANNED_MAIN_RUN_COUNT_SOURCE_KEY,
    MainPlannedCountRefused,
    booked_from_operator_choice,
    configured_main_planned_run_count,
    main_planned_run_count_refusal,
    recorded_main_planned_run_count,
    study_run_count,
    validate_bookable_main_planned_run_count,
    validate_main_planned_run_count,
    validate_operator_main_planned_run_count,
)

from .io import append_jsonl, atomic_write_json

#: T-452: the operator's Main planned Run count choice, saved beside the study state before the
#: first Main booking (the booking records it; it is locked afterwards).
MAIN_PLANNED_COUNT_SELECTION_FILENAME = "main_planned_run_count_selection.v1.json"
MAIN_PLANNED_COUNT_SELECTION_SCHEMA = "experiment1_main_planned_run_count_selection.v1"


STARTING_SOFTWARE_COMMIT = "f606a0a7f40fc0cd69fceff15abe6d855a51480a"

# --- M1 freeze record (PM brief pm135 item 3; D4, pm143) ---------------------
# The PREREGISTRATION_FROZEN transition's record_refs. D4 (the human researcher,
# pm143): the freeze takes NO typed input. Every field is COMPUTED by the
# software from live truth (eeg.freeze_facts.collect_freeze_facts ->
# build_freeze_record); ``frozen_at`` is the server's own UTC time at the
# freeze and ``release_version`` the committed root ``VERSION`` file (pm148,
# required, MAJOR.MINOR.PATCH). The field set is shared with the binder/report lane: do not
# change it without both lanes.
FREEZE_SOURCE_ARCHIVE_COMPONENTS = ("acquisition", "extraction", "analysis", "reporting")
FREEZE_IMPEDANCE_CONTACT_FIELDS = ("method_id", "method_digest", "phantom_id", "phantom_digest")
FREEZE_HARDWARE_IDENTITY_FIELDS = (
    "board_id", "firmware", "dongle_usb_serial", "quest_serial", "quest_build",
    # pm137 (A), review F4: the headset browser version (compared exactly), and
    # the dongle firmware recorded honestly as not available (never compared).
    "quest_browser_version", "dongle_firmware", "dongle_firmware_reason",
)
#: Fixed values of the not-available dongle firmware (never read, never blocks).
FREEZE_HARDWARE_FIXED_VALUES = {
    "dongle_firmware": NOT_AVAILABLE,
    "dongle_firmware_reason": DONGLE_FIRMWARE_NOT_AVAILABLE_REASON,
}
FROZEN_ALLOCATION_IDENTITY = "experiment1.sequence_allocation.v1"
FREEZE_COMPUTED_FIELDS = (
    "frozen_at",
    "release_version",
    # pm154: the preregistration file's sha256, recorded for information only
    # (None with the reason "file not present" when the file is absent).
    "preregistration_digest",
    "preregistration_digest_reason",
    "software_head",
    "runtime_fingerprint",
    "source_archive_digests",
    "dependency_lock_digest",
    "policy_and_schema_identities",
    "technical_validation_approval_record",
    "frozen_technical_thresholds",
    "impedance_contact",
    "hardware_identities",
    "frozen_allocation_identity",
    # pm256 (F): the declared display-rate record the freeze is made on
    # ({record_id, status, record_digest, note}); see DECLARED_RATES_* below.
    "declared_display_rates",
    "freeze_record_digest",
)
FREEZE_RECORD_FIELDS = FREEZE_COMPUTED_FIELDS
#: Freeze fields added after records already existed: a record frozen before the field
#: existed has no such key and keeps verifying against its own digest (read-only; every
#: new record carries the key, and dropping it from a new record breaks its digest).
FREEZE_FIELDS_ADDED_LATER = frozenset({"declared_display_rates"})

# --- pm256 (F): declared display rates at the freeze ------------------------------
# The human researcher (pm256 item 1): the declared rates are placeholders until they are
# replaced from a board-only card recording (pm258: card rows per computer second); the freeze refuses while they are
# placeholders. Contract R2: outside Main test mode only. The test sitting's throwaway
# freeze (D-151) is pressed BEFORE the final rates exist, so in test mode the freeze records
# the placeholder status and DECLARED_RATES_TEST_FREEZE_NOTE instead of refusing. This is the
# one test-mode difference in the freeze code path.
DECLARED_RATES_STATUSES = frozenset({"placeholder", "final"})
DECLARED_RATES_TEST_FREEZE_NOTE = "test freeze on placeholder display rates (F)"
DECLARED_RATES_PLACEHOLDER_CODE = "freeze_declared_rates_placeholder"
DECLARED_RATES_PLACEHOLDER_MESSAGE = (
    "The declared display rates are still placeholders. Replace them from a board-only card "
    "recording (tools/declared_rates) before the freeze."
)
DECLARED_RATES_INVALID_CODE = "declared_rates_invalid"


def _declared_rates_ref(fact, *, test_mode: bool) -> tuple[dict | None, str | None]:
    """``(record_refs block, None)`` for a valid fact, else ``(None, detail)``. Pure."""

    if not isinstance(fact, dict):
        return None, "no declared display-rate record was read"
    if fact.get("valid") is not True:
        return None, str(fact.get("detail") or "the record did not load")
    status = fact.get("status")
    if status not in DECLARED_RATES_STATUSES:
        return None, f"status {status!r} is not placeholder or final"
    if not _nonempty_str(fact.get("record_id")):
        return None, "the record has no record_id"
    if _SHA256.fullmatch(str(fact.get("record_digest"))) is None:
        return None, "the record digest is not a sha256 digest"
    note = DECLARED_RATES_TEST_FREEZE_NOTE if status == "placeholder" and test_mode else None
    return {
        "record_id": fact["record_id"],
        "status": status,
        "record_digest": fact["record_digest"],
        "note": note,
    }, None

#: pm148 (the human researcher: "I think this should be fetched automatically
#: from some metadata file"; replaces pm145's required git tag): the release
#: version is REQUIRED and is the root VERSION file committed at HEAD
#: (eeg.freeze_facts.read_release_version). The freeze refuses when it is
#: missing (``freeze_version_missing``), not MAJOR.MINOR.PATCH
#: (``freeze_version_invalid``) or differs from the committed one
#: (``freeze_version_not_committed``). No git tag is read or created; the report
#: cites it as ``release v<VERSION>``.
RELEASE_VERSION_PATTERN = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+")
RELEASE_VERSION_INSTRUCTION = (
    "Create a VERSION file at the repository root containing the release version, "
    "for example 1.0.0, and commit it"
)
#: The freeze time as recorded: UTC, seconds, ``Z``.
_FROZEN_AT = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z")

_SHA256 = re.compile(r"sha256:[0-9a-f]{64}")
_HEX64 = re.compile(r"[0-9a-f]{64}")
_HEX40 = re.compile(r"[0-9a-f]{40}")


def _nonempty_str(value) -> bool:
    return isinstance(value, str) and bool(value.strip())


def freeze_record_digest(refs: dict) -> str:
    """sha256 (canonical JSON) over every freeze field except the digest itself.

    An ACCIDENT check, not a seal: it catches a record edited by mistake or
    truncated, but anyone who can write the study-state file can change a field
    and recompute this digest (it has no key). The record's authority comes
    from being built by the software from live facts at the freeze and from
    the append-only transition journal, not from this digest.
    """

    return canonical_json_sha256(
        {
            key: refs.get(key) for key in FREEZE_RECORD_FIELDS
            if key != "freeze_record_digest" and (key in refs or key not in FREEZE_FIELDS_ADDED_LATER)
        }
    )


def release_version_or_none(value) -> str | None:
    """``value`` when it is a valid release version (:data:`RELEASE_VERSION_PATTERN`), else ``None``."""

    return value if isinstance(value, str) and RELEASE_VERSION_PATTERN.fullmatch(value) else None


def _preregistration_digest_shape_valid(refs: dict) -> bool:
    digest = refs.get("preregistration_digest")
    reason = refs.get("preregistration_digest_reason")
    if digest is None:
        return reason == PREREGISTRATION_NOT_PRESENT_REASON
    return isinstance(digest, str) and _SHA256.fullmatch(digest) is not None and reason is None


def _frozen_at_valid(value) -> bool:
    if not isinstance(value, str) or _FROZEN_AT.fullmatch(value) is None:
        return False
    try:
        datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return False
    return True


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def frozen_at_now() -> str:
    """The server's own UTC time, as the freeze records it (``2026-11-24T09:30:00Z``)."""

    return _utc_now().astimezone(timezone.utc).replace(microsecond=0).strftime("%Y-%m-%dT%H:%M:%SZ")


#: Why the preview's digest is not the final one (D4).
PREVIEW_DIGEST_NOT_FINAL_REASON = (
    "The final record digest also carries the freeze time, which the server sets at the freeze; "
    "this is the digest of the computed values"
)


def build_freeze_preview(facts: dict) -> dict:
    """The read-only freeze preview. Pure; never raises.

    D4: :func:`build_freeze_record` with no freeze time. Its
    ``freeze_record_digest`` is the digest of the computed values; the real
    freeze adds ``frozen_at`` (inside the digest), so the preview never claims
    the final digest (``digest_final`` is False)."""

    preview = build_freeze_record(facts)
    preview["freeze_record_digest"] = preview["record_refs"]["freeze_record_digest"]
    preview["digest_final"] = False
    preview["digest_final_reason"] = PREVIEW_DIGEST_NOT_FINAL_REASON
    return preview


def build_freeze_record(facts: dict, *, frozen_at: str | None = None) -> dict:
    """Compute the PREREGISTRATION_FROZEN record from collected live facts.

    Pure: reads nothing but ``facts`` (``eeg.freeze_facts.collect_freeze_facts``)
    and writes nothing. Returns ``{"record_refs", "missing", "refusals",
    "notes", "would_refuse"}``. ``would_refuse`` is True when any computed value
    is missing or any currency rule refuses. ``frozen_at`` is set only by the
    freeze (:meth:`Experiment1StudyState.freeze`, the server's UTC time); a
    preview leaves it ``None``. ``notes`` are plain remarks that never refuse
    (pm256: the Main test-mode freeze on placeholder display rates notes
    :data:`DECLARED_RATES_TEST_FREEZE_NOTE`; the same note sits in
    ``record_refs.declared_display_rates.note``).
    """

    facts = dict(facts or {})
    notes: list[str] = []
    raw_version = facts.get("release_version")
    release_version = release_version_or_none(raw_version)
    archives = dict(facts.get("source_archive_digests") or {})
    impedance = dict(facts.get("impedance_contact") or {})
    hardware = {**FREEZE_HARDWARE_FIXED_VALUES, **dict(facts.get("hardware_identities") or {})}
    # pm154: information only, never a refusal and never compared with anything.
    prereg_digest = facts.get("preregistration_digest")
    if not (isinstance(prereg_digest, str) and _SHA256.fullmatch(prereg_digest)):
        prereg_digest = None
    refs = {
        "frozen_at": frozen_at,
        "release_version": release_version,
        "preregistration_digest": prereg_digest,
        "preregistration_digest_reason": None if prereg_digest else PREREGISTRATION_NOT_PRESENT_REASON,
        "software_head": facts.get("software_head"),
        "runtime_fingerprint": facts.get("runtime_fingerprint"),
        "source_archive_digests": {
            name: archives.get(name) for name in FREEZE_SOURCE_ARCHIVE_COMPONENTS
        },
        "dependency_lock_digest": facts.get("dependency_lock_digest"),
        "policy_and_schema_identities": list(facts.get("policy_and_schema_identities") or []),
        "technical_validation_approval_record": (
            (facts.get("technical_validation_set") or {}).get("approval_record")
        ),
        "frozen_technical_thresholds": facts.get("frozen_technical_thresholds"),
        "impedance_contact": {
            name: impedance.get(name) for name in FREEZE_IMPEDANCE_CONTACT_FIELDS
        },
        "hardware_identities": {
            name: hardware.get(name) for name in FREEZE_HARDWARE_IDENTITY_FIELDS
        },
        "frozen_allocation_identity": FROZEN_ALLOCATION_IDENTITY,
    }
    # pm256 (F), contract R2: fail closed -- a missing test-mode fact is real mode.
    test_mode = facts.get("main_test_mode") is True
    declared_ref, declared_problem = _declared_rates_ref(facts.get("declared_display_rates"), test_mode=test_mode)
    refs["declared_display_rates"] = declared_ref
    if declared_ref is not None and declared_ref["note"]:
        notes.append(declared_ref["note"])
    refs["freeze_record_digest"] = freeze_record_digest(refs)

    missing: list[str] = []
    for key in (
        "software_head", "runtime_fingerprint", "dependency_lock_digest",
        "technical_validation_approval_record", "frozen_technical_thresholds",
    ):
        if not _nonempty_str(refs[key]):
            missing.append(key)
    for group in ("source_archive_digests", "impedance_contact", "hardware_identities"):
        for name, value in refs[group].items():
            if not _nonempty_str(value):
                missing.append(f"{group}.{name}")
    if not refs["policy_and_schema_identities"]:
        missing.append("policy_and_schema_identities")
    if refs["release_version"] is None:
        missing.append("release_version")

    refusals: list[dict] = []

    def refuse(code: str, reason: str) -> None:
        refusals.append({"reason_code": code, "reason": reason})

    signature = facts.get("signature") or {}
    if signature.get("current") is not True:
        refuse(
            "freeze_signature_not_current",
            "The protocol signature is not current: "
            + str(signature.get("reason") or "no current signature"),
        )
    if (facts.get("technical_validation_set") or {}).get("current") is not True:
        refuse(
            "freeze_technical_validation_set_not_current",
            "The signature's validation items are not current",
        )
    fingerprint = refs["runtime_fingerprint"]
    if not (isinstance(fingerprint, str) and _HEX64.fullmatch(fingerprint)):
        refuse("freeze_runtime_fingerprint_unknown", "The runtime fingerprint is unknown")
    elif facts.get("runtime_dirty") is not False:
        refuse(
            "freeze_runtime_dirty",
            "A runtime file differs from its commit (the runtime fingerprint is dirty)",
        )
    elif facts.get("boot_runtime_fingerprint") != fingerprint:
        refuse(
            "freeze_runtime_not_running",
            "The running server's runtime fingerprint differs from the files on disk; restart the server",
        )
    head = refs["software_head"]
    if _nonempty_str(head) and facts.get("boot_source_commit") != head:
        refuse(
            "freeze_software_head_not_running",
            "The running server was started from a different commit than HEAD",
        )
    live = facts.get("live_hardware") or {}
    for name in ("board_id", "quest_serial"):
        signed = refs["hardware_identities"].get(name)
        observed = live.get(name)
        # Compared as eeg.contracts.report_authority defines it (the board by kind
        # only, the same rule as the signature's own currency check).
        if _nonempty_str(signed) and compared_hardware_identity(name, observed) != compared_hardware_identity(
            name, signed
        ):
            refuse(
                "freeze_hardware_identity_mismatch",
                f"The connected {name} ({observed!r}) is not the signed {name} ({signed!r})",
            )
    # F1 (eeg-review of #745): PREREGISTRATION_FROZEN is one-way, so the freeze
    # refuses anything a Main Run could not be bound to. Currency is not enough:
    # the signature must also pass the Main checks (Main scope, hardware sources,
    # nothing emulated). pm154: the preregistration digest is never judged.
    for key, code, what in (
        ("main_refusal", "freeze_signature_not_main_scope",
         "The protocol signature is not a Main-scope hardware signature"),
    ):
        if key not in signature or signature.get(key) is not None:
            refuse(code, f"{what}: " + str(signature.get(key) or "not checked"))
    firmware = refs["hardware_identities"].get("firmware")
    if facts.get("firmware_status") != "established" or (
        isinstance(firmware, str) and firmware.strip().upper() == FIRMWARE_UNKNOWN
    ):
        refuse(
            "freeze_firmware_not_established",
            "The board firmware was not established by its query "
            f"(status {facts.get('firmware_status')!r}, identity {firmware!r}); reconnect the board",
        )
    board = refs["hardware_identities"].get("board_id")
    if _nonempty_str(board) and compared_hardware_identity("board_id", board) != "connected_board":
        refuse("freeze_board_not_connected", f"The signed EEG board ({board!r}) is not a connected board")
    if live.get("quest_source") != "hardware":
        refuse(
            "freeze_headset_not_hardware",
            f"The selected headset source is {live.get('quest_source')!r}, not the hardware headset",
        )
    if declared_ref is None:
        refuse(
            DECLARED_RATES_INVALID_CODE,
            f"The declared display-rate record is missing or invalid: {declared_problem}.",
        )
    elif declared_ref["status"] == "placeholder" and not test_mode:
        refuse(DECLARED_RATES_PLACEHOLDER_CODE, DECLARED_RATES_PLACEHOLDER_MESSAGE)
    for problem in facts.get("problems") or []:
        refuse("freeze_authority_problem", str(problem))
    # pm224: the preview and the press never disagree. Both pass the study phase and the
    # --allow-freeze value (``Experiment1StudyState.freeze``, the preview route); a
    # caller that passes neither (a record builder) is judged on the record alone.
    if "study_phase" in facts:
        phase = facts.get("study_phase")
        if phase not in {item.value for item in FREEZE_SOURCE_PHASES}:
            refuse(
                "invalid_study_phase_transition",
                f"The study is in phase {phase!r}; the freeze is pressed only from "
                "development or technical_validation",
            )
    if "freeze_enabled" in facts and facts.get("freeze_enabled") is not True:
        refuse(allow_freeze.REASON_CODE, allow_freeze.MESSAGE)
    # pm148: the VERSION file, said once by its own plain reason (not again as a
    # missing value). Fail closed: only a fact that says the working copy equals
    # the committed file counts as committed.
    if facts.get("release_version_uncommitted") is not False:
        refuse(
            "freeze_version_not_committed",
            "VERSION has uncommitted changes (the file differs from the one in the commit); "
            "commit the VERSION file and press Check again",
        )
    elif raw_version is None:
        refuse(
            "freeze_version_missing",
            "There is no VERSION file in the software being frozen. "
            + RELEASE_VERSION_INSTRUCTION + ", then press Check again",
        )
    elif release_version is None:
        refuse(
            "freeze_version_invalid",
            f"The VERSION file ({str(raw_version)[:80]!r}) is not a release version "
            "(MAJOR.MINOR.PATCH, for example 1.0.0). "
            + RELEASE_VERSION_INSTRUCTION + ", then press Check again",
        )
    other_missing = [key for key in missing if key != "release_version"]
    if other_missing:
        refuse(
            "freeze_computed_values_missing",
            "Computed freeze values are missing: " + ", ".join(other_missing),
        )
    return {
        "schema_version": "experiment1_freeze_preview.v2",
        "record_refs": refs,
        "missing": missing,
        "refusals": refusals,
        "notes": notes,
        "would_refuse": bool(refusals),
    }


# --- Analysis unlock record (audit A rows 2 and 9; PM pm144) ----------------
# The COLLECTION_COMPLETE -> ANALYSIS_UNLOCKED transition's record_refs. pm144:
# like the freeze (D4), the unlock takes NO typed input; every field is
# COMPUTED by the software from live truth (eeg.unlock_facts.
# collect_unlock_facts -> build_unlock_record), the operator presses one button
# after a read-only preview and ONE confirm. ``unlocked_at`` is the server's
# own UTC time at the unlock.

#: The extraction configuration the Main Analysis page builds its dataset from
#: (static/modules/features/data_library.js, selectedAnalysisDatasets); the
#: unlock binds the planned accepted Runs' extractions (24 by default) under this id.
UNLOCK_EXTRACTION_CONFIG_ID = "experiment1_continuous_primary_v2"
COMPLETED_EXTRACTION_SCHEMA = "experiment1_completed_experiment_extraction.v1"
COMPLETED_EXTRACTION_RUN_FIELDS = (
    "run_id", "attempt_id", "extraction_id", "extraction_manifest_ref", "extraction_manifest_sha256",
)
UNLOCK_RECORD_FIELDS = (
    "unlocked_at",
    "unlock_software_head",
    "completed_experiment_extraction",
    "completed_experiment_extraction_record",
    "collection_completion_record",
    "freeze_record_digest",
    "frozen_analysis_policy",
    "frozen_software_identity",
    "frozen_dependency_identity",
    "analysis_unlock_record",
)
_ANALYSIS_POLICY_REF = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,199}@sha256:[0-9a-f]{64}")

#: Why the preview's digest is not the final one.
UNLOCK_PREVIEW_DIGEST_NOT_FINAL_REASON = (
    "The final unlock record digest also carries the unlock time, which the server sets at the unlock; "
    "this is the digest of the computed values"
)


def completed_extraction_digest(record: dict) -> str:
    """sha256 (canonical JSON) of the completed-extraction record (the planned Runs'
    extraction manifests, by reference and file digest)."""

    return canonical_json_sha256(record)


def frozen_software_identity_of(frozen_refs: dict) -> str | None:
    """``<frozen commit>@runtime:<frozen runtime fingerprint>``, from the freeze record."""

    head, fingerprint = frozen_refs.get("software_head"), frozen_refs.get("runtime_fingerprint")
    if not (_nonempty_str(head) and _nonempty_str(fingerprint)):
        return None
    return f"{head}@runtime:{fingerprint}"


def analysis_unlock_record_digest(refs: dict) -> str:
    """sha256 (canonical JSON) over every unlock field except this digest itself.

    An accident check, like :func:`freeze_record_digest` (no key): the record's
    authority is that the software built it from live facts at the unlock and
    the append-only transition journal."""

    return canonical_json_sha256(
        {key: refs.get(key) for key in UNLOCK_RECORD_FIELDS if key != "analysis_unlock_record"}
    )


def planned_vs_collected_text(planned: int, collected: int) -> str:
    """The plain sentence every Main status shows (PM pm162, Q7): a collection with fewer
    accepted Runs than planned cannot be analysed."""

    if int(collected) >= int(planned):
        return f"Planned {int(planned)} Runs, collected {int(collected)}."
    return (
        f"Planned {int(planned)} Runs, collected {int(collected)}; "
        f"the analysis needs all {int(planned)} planned Runs."
    )


def _planned_from_refs(refs: dict | None) -> int:
    """The Main planned Run count a booked record carries (PM pm162); a record without the
    field (older, or not yet booked) reads as the slot pool count, 24."""

    refs = refs or {}
    if PLANNED_MAIN_RUN_COUNT_RECORD_KEY in refs:
        return validate_main_planned_run_count(refs[PLANNED_MAIN_RUN_COUNT_RECORD_KEY])
    return study_run_count()


def _completed_extraction_record_problems(record, planned: int | None = None) -> list[str]:
    if not isinstance(record, dict) or record.get("schema_version") != COMPLETED_EXTRACTION_SCHEMA:
        return ["schema"]
    problems = []
    if not _nonempty_str(record.get("extraction_config_id")):
        problems.append("extraction_config_id")
    runs = record.get("runs")
    count = study_run_count() if planned is None else int(planned)
    expected = [f"run_{number:03d}" for number in range(1, count + 1)]
    if (
        not isinstance(runs, list)
        or [row.get("run_id") if isinstance(row, dict) else None for row in runs] != expected
        or any(
            set(row) != set(COMPLETED_EXTRACTION_RUN_FIELDS)
            or any(not _nonempty_str(row[key]) for key in COMPLETED_EXTRACTION_RUN_FIELDS)
            or _SHA256.fullmatch(str(row["extraction_manifest_sha256"])) is None
            for row in runs
        )
    ):
        problems.append("runs")
    return problems


def build_unlock_record(facts: dict, *, unlocked_at: str | None = None) -> dict:
    """Compute the ANALYSIS_UNLOCKED record from collected live facts.

    Pure: reads nothing but ``facts`` (``eeg.unlock_facts.collect_unlock_facts``
    plus the current ``study_phase`` and ``record_refs``) and writes nothing.
    Returns ``{"record_refs", "missing", "refusals", "notes", "would_refuse",
    "extraction"}``. ``unlocked_at`` is set only by the unlock
    (:meth:`Experiment1StudyState.unlock_analysis`); a preview leaves it ``None``.

    Refuses (``would_refuse``) when the study is not at collection_complete,
    the freeze record does not verify, any of the planned accepted Runs (the
    recorded Main planned Run count, 24 by default) has no verified
    extraction, the running software is not the frozen software (runtime fingerprint unknown, dirty, not the running one, or different
    from the frozen one), or the dependency lock is not the frozen one. A new
    commit whose runtime fingerprint is still the frozen one is a note (D-67:
    currency is judged by the runtime fingerprint, not the commit).
    """

    facts = dict(facts or {})
    frozen = dict(facts.get("record_refs") or {})
    phase = facts.get("study_phase")
    planned = _planned_from_refs(frozen)
    notes: list[str] = []
    refusals: list[dict] = []

    def refuse(code: str, reason: str) -> None:
        refusals.append({"reason_code": code, "reason": reason})

    extraction = dict(facts.get("extraction") or {})
    config_id = extraction.get("extraction_config_id")
    runs = [
        {key: row.get(key) for key in COMPLETED_EXTRACTION_RUN_FIELDS}
        for row in (extraction.get("runs") or []) if isinstance(row, dict)
    ]
    runs.sort(key=lambda row: str(row.get("run_id")))
    missing_runs = [dict(row) for row in (extraction.get("missing") or []) if isinstance(row, dict)]
    record = {
        "schema_version": COMPLETED_EXTRACTION_SCHEMA,
        "extraction_config_id": config_id,
        "runs": runs,
    }
    record_complete = not missing_runs and not _completed_extraction_record_problems(record, planned)
    policy = dict(facts.get("analysis_policy") or {})
    policy_ref = (
        f"{policy['policy_id']}@{policy['policy_digest']}"
        if _nonempty_str(policy.get("policy_id")) and _nonempty_str(policy.get("policy_digest"))
        else None
    )
    if policy_ref is not None and _ANALYSIS_POLICY_REF.fullmatch(policy_ref) is None:
        policy_ref = None
    refs = {
        "unlocked_at": unlocked_at,
        "unlock_software_head": facts.get("software_head"),
        "completed_experiment_extraction": completed_extraction_digest(record) if record_complete else None,
        "completed_experiment_extraction_record": record if record_complete else None,
        "collection_completion_record": frozen.get("collection_completion_record"),
        "freeze_record_digest": frozen.get("freeze_record_digest"),
        "frozen_analysis_policy": policy_ref,
        "frozen_software_identity": frozen_software_identity_of(frozen),
        "frozen_dependency_identity": frozen.get("dependency_lock_digest"),
    }
    refs["analysis_unlock_record"] = analysis_unlock_record_digest(refs)

    if phase != StudyPhase.COLLECTION_COMPLETE.value:
        refuse(
            "unlock_not_collection_complete",
            "Analysis is unlocked once, after Main collection is complete; the study phase is "
            + repr(phase),
        )
    digest = frozen.get("freeze_record_digest")
    if _SHA256.fullmatch(str(digest)) is None or digest != freeze_record_digest(frozen):
        refuse(
            "unlock_freeze_record_invalid",
            "The preregistration freeze record on file does not verify (its record digest does not match)",
        )
    if missing_runs:
        named = ", ".join(f"{row.get('run_id')} ({row.get('reason')})" for row in missing_runs)
        refuse(
            "unlock_extraction_incomplete",
            f"Not every accepted Run has a verified extraction ({config_id}): {named}",
        )
    elif not record_complete:
        refuse(
            "unlock_extraction_incomplete",
            "The extraction record of the accepted Runs is incomplete: "
            + ", ".join(_completed_extraction_record_problems(record, planned)),
        )
    fingerprint = facts.get("runtime_fingerprint")
    frozen_fingerprint = frozen.get("runtime_fingerprint")
    if not (isinstance(fingerprint, str) and _HEX64.fullmatch(fingerprint)):
        refuse("unlock_runtime_fingerprint_unknown", "The runtime fingerprint is unknown")
    elif facts.get("runtime_dirty") is not False:
        refuse(
            "unlock_runtime_dirty",
            "A runtime file differs from its commit (the runtime fingerprint is dirty)",
        )
    elif facts.get("boot_runtime_fingerprint") != fingerprint:
        refuse(
            "unlock_runtime_not_running",
            "The running server's runtime fingerprint differs from the files on disk; restart the server",
        )
    elif fingerprint != frozen_fingerprint:
        refuse(
            "unlock_runtime_not_frozen",
            f"The running software (runtime fingerprint {fingerprint[:12]}...) differs from the frozen "
            f"software (runtime fingerprint {str(frozen_fingerprint)[:12]}...); the analysis is unlocked "
            "only on the software frozen for Main",
        )
    lock = facts.get("dependency_lock_digest")
    if _nonempty_str(lock) and lock != frozen.get("dependency_lock_digest"):
        refuse(
            "unlock_dependency_lock_not_frozen",
            "The Python dependency lock differs from the frozen one",
        )
    head = facts.get("software_head")
    if _nonempty_str(head) and head != frozen.get("software_head") and fingerprint == frozen_fingerprint:
        notes.append(
            f"The software commit ({head[:12]}) is not the frozen commit "
            f"({str(frozen.get('software_head'))[:12]}), but the runtime fingerprint is the frozen one, "
            "so the running software is the frozen software"
        )

    missing = [
        key for key in (
            "unlock_software_head", "collection_completion_record", "freeze_record_digest",
            "frozen_analysis_policy", "frozen_software_identity", "frozen_dependency_identity",
        )
        if not _nonempty_str(refs[key])
    ]
    if _nonempty_str(head) and _HEX40.fullmatch(head) is None:
        missing.append("unlock_software_head")
    if not _nonempty_str(lock):
        missing.append("dependency_lock_digest")
    missing = sorted(set(missing))
    if missing:
        refuse(
            "unlock_computed_values_missing",
            "Computed unlock values are missing: " + ", ".join(missing),
        )
    return {
        "schema_version": "experiment1_analysis_unlock_preview.v1",
        "record_refs": refs,
        "missing": missing,
        "refusals": refusals,
        "notes": notes,
        "would_refuse": bool(refusals),
        "planned_run_count": planned,
        "extraction": {
            "extraction_config_id": config_id,
            "extracted_runs": len(runs),
            "required_runs": planned,
            "missing_runs": missing_runs,
        },
    }


def build_unlock_preview(facts: dict) -> dict:
    """The read-only unlock preview. Pure; never raises. Its
    ``analysis_unlock_record`` is the digest of the computed values; the real
    unlock adds ``unlocked_at`` (inside the digest), so ``digest_final`` is False."""

    preview = build_unlock_record(facts)
    preview["analysis_unlock_record"] = preview["record_refs"]["analysis_unlock_record"]
    preview["digest_final"] = False
    preview["digest_final_reason"] = UNLOCK_PREVIEW_DIGEST_NOT_FINAL_REASON
    return preview


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


class Experiment1StudyState:
    """Own one current state record and its append-only transition journal."""

    def __init__(
        self,
        data_root: str | Path = "data",
        *,
        configured_main_planned_run_count: Callable[[], int] | None = None,
    ) -> None:
        """``configured_main_planned_run_count``: where the configured Main planned Run count
        comes from (PM pm162); ``None`` reads the active study config at the moment it is
        needed (the first Main booking and each later Main acquisition check)."""
        self.data_root = Path(data_root)
        self._configured_planned_count = configured_main_planned_run_count
        self.root = self.data_root / "acquisition" / "experiment1.v1" / "study_state"
        self.current_path = self.root / "current.v1.json"
        self.main_planned_count_selection_path = self.root / MAIN_PLANNED_COUNT_SELECTION_FILENAME
        self.journal_path = self.root / "transitions.v1.jsonl"
        self._lock = threading.RLock()

    def current(self) -> dict:
        with self._lock:
            if not self.current_path.exists():
                return {
                    "schema_version": "experiment1_study_state.v1",
                    "experiment_id": "experiment1.v1",
                    "study_phase": StudyPhase.DEVELOPMENT.value,
                    "revision": 0,
                    "state_policy_id": STUDY_STATE_POLICY_ID,
                    "software_commit": STARTING_SOFTWARE_COMMIT,
                    "record_refs": {},
                    "updated_at": None,
                }
            try:
                value = json.loads(self.current_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError) as exc:
                raise StudyStateError("study_state_unreadable", "Study-state authority is unreadable") from exc
            self._validate_current(value)
            return value

    def status(self) -> dict:
        state = self.current()
        phase = StudyPhase(state["study_phase"])
        allowed = {purpose.value: self._purpose_allowed(purpose, phase) for purpose in AcquisitionPurpose}
        accepted = self._accepted_count(state)
        # PM pm162: the recorded count once booked, the configured one before (24 by
        # default). A configured count that cannot be read before booking reads None here
        # (the booking itself refuses by code); status never raises for it.
        planned = recorded_main_planned_run_count(state)
        if planned is None:
            try:
                planned = self.configured_main_planned_run_count()
            except StudyStateError:
                planned = None
        return {
            **state,
            "allowed_purposes": [key for key, value in allowed.items() if value],
            "blocked_purposes": [key for key, value in allowed.items() if not value],
            "purpose_permissions": allowed,
            "accepted_main_runs": accepted,
            "required_main_runs": planned,
            "planned_run_count": planned,
            "accepted_run_count": accepted,
            "planned_vs_collected": (
                planned_vs_collected_text(planned, accepted) if planned is not None else None
            ),
            "collection_lock": phase in {
                StudyPhase.COLLECTION_ACTIVE,
                StudyPhase.COLLECTION_COMPLETE,
                StudyPhase.ANALYSIS_UNLOCKED,
            },
            "analysis_lock": phase is not StudyPhase.ANALYSIS_UNLOCKED,
            "technical_validation_scientific_analysis_allowed": False,
        }

    def transition(
        self,
        new_phase: str | StudyPhase,
        *,
        reason: str,
        software_commit: str,
        record_refs: dict,
        methodology_digest: str | None = None,
    ) -> dict:
        """``methodology_digest`` is an optional record kept in the journal event
        (pm154): it is never required, compared or pinned, in any phase."""
        target = new_phase if isinstance(new_phase, StudyPhase) else StudyPhase(str(new_phase))
        if not str(reason).strip():
            raise StudyStateError("study_transition_reason_required", "A transition reason is required")
        if re.fullmatch(r"[0-9a-f]{40}", str(software_commit)) is None:
            raise StudyStateError(
                "study_transition_software_commit_invalid",
                "An exact lowercase 40-hex-character software commit is required",
            )
        if not isinstance(record_refs, dict):
            raise StudyStateError("study_transition_record_refs_invalid", "Transition record references must be an object")
        if target is StudyPhase.PREREGISTRATION_FROZEN and not allow_freeze.enabled():
            # pm224: every route that reaches the frozen phase passes here.
            raise StudyStateError(allow_freeze.REASON_CODE, allow_freeze.MESSAGE)
        with self._lock:
            previous = self.current()
            source = StudyPhase(previous["study_phase"])
            if target not in ALLOWED_TRANSITIONS[source]:
                raise StudyStateError(
                    "invalid_study_phase_transition",
                    f"Transition {source.value} -> {target.value} is not allowed",
                )
            record_refs = self._with_planned_main_run_count(target, record_refs, previous)
            self._validate_target(
                target,
                record_refs,
                previous=previous,
                software_commit=str(software_commit),
            )
            timestamp = _now()
            event = {
                "schema_version": "experiment1_study_transition.v1",
                "experiment_id": "experiment1.v1",
                "previous_state": source.value,
                "new_state": target.value,
                "timestamp": timestamp,
                "reason": str(reason),
                "software_commit": str(software_commit),
                "methodology_digest": methodology_digest or None,
                "operator_supplied_record_references": record_refs,
                "state_policy_version": STUDY_STATE_POLICY_ID,
                "previous_revision": int(previous["revision"]),
                "new_revision": int(previous["revision"]) + 1,
            }
            updated = {
                "schema_version": "experiment1_study_state.v1",
                "experiment_id": "experiment1.v1",
                "study_phase": target.value,
                "revision": event["new_revision"],
                "state_policy_id": STUDY_STATE_POLICY_ID,
                "software_commit": str(software_commit),
                "record_refs": {**previous.get("record_refs", {}), **record_refs},
                "updated_at": timestamp,
            }
            # Main test mode (pm160): labelled inside both records; no-op for real data.
            main_test_mode.stamp(event, data_root=self.data_root)
            main_test_mode.stamp(updated, data_root=self.data_root)
            append_jsonl(self.journal_path, event)
            atomic_write_json(self.current_path, updated)
            return self.status()

    def freeze(
        self,
        *,
        facts: dict,
        reason: str = "final preregistration freeze",
    ) -> dict:
        """The PREREGISTRATION_FROZEN transition built by the software.

        D4 (pm143): nothing is typed. Every field is computed from ``facts``
        (``eeg.freeze_facts.collect_freeze_facts``); ``frozen_at`` is set here,
        once, to the server's own UTC time and is inside the record digest.
        Refuses, writing nothing, when any computed value is missing or any
        currency rule refuses (signature or technical-validation set not
        current, runtime fingerprint unknown/dirty/not the running one).
        Writes only the study-state record under ``data/``.
        """

        # pm224: --allow-freeze first (writes nothing, reads no further), then the same
        # facts the preview judges: the study phase and the switch.
        if not allow_freeze.enabled():
            raise StudyStateError(allow_freeze.REASON_CODE, allow_freeze.MESSAGE)
        facts = {**dict(facts or {}), "study_phase": self.current()["study_phase"], "freeze_enabled": True}
        preview = build_freeze_record(facts, frozen_at=frozen_at_now())
        if preview["would_refuse"]:
            raise StudyStateError(
                "preregistration_freeze_refused",
                "The preregistration freeze is refused: "
                + "; ".join(item["reason"] for item in preview["refusals"]),
                details={"missing": preview["missing"], "refusals": preview["refusals"]},
            )
        refs = preview["record_refs"]
        return self.transition(
            StudyPhase.PREREGISTRATION_FROZEN,
            reason=reason,
            software_commit=refs["software_head"],
            record_refs=refs,
        )

    def unlock_analysis(
        self,
        *,
        facts: dict,
        reason: str = "post-collection analysis unlock",
    ) -> dict:
        """The ANALYSIS_UNLOCKED transition built by the software (pm144).

        Nothing is typed. Every field is computed from ``facts``
        (``eeg.unlock_facts.collect_unlock_facts``) and the study state on
        file; ``unlocked_at`` is set here, once, to the server's own UTC time
        and is inside the unlock record digest. Refuses, writing nothing, when
        :func:`build_unlock_record` refuses. Writes only the study-state record
        under ``data/``.
        """

        with self._lock:
            current = self.current()
            built = build_unlock_record(
                {**dict(facts or {}), "study_phase": current["study_phase"],
                 "record_refs": current.get("record_refs", {})},
                unlocked_at=frozen_at_now(),
            )
            if built["would_refuse"]:
                raise StudyStateError(
                    "analysis_unlock_refused",
                    "The analysis unlock is refused: "
                    + "; ".join(item["reason"] for item in built["refusals"]),
                    details={"missing": built["missing"], "refusals": built["refusals"]},
                )
            refs = built["record_refs"]
            return self.transition(
                StudyPhase.ANALYSIS_UNLOCKED,
                reason=reason,
                software_commit=refs["unlock_software_head"],
                record_refs=refs,
            )

    def selected_main_planned_run_count(self) -> int | None:
        """T-452: the operator's saved Main planned count choice (``None`` when none was made).
        An unreadable or invalid choice file is a StudyStateError (never silently ignored)."""

        path = self.main_planned_count_selection_path
        if not path.is_file():
            return None
        try:
            saved = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(saved, dict) or saved.get("schema_version") != MAIN_PLANNED_COUNT_SELECTION_SCHEMA:
                raise ValueError("not a Main planned Run count choice record")
            return validate_operator_main_planned_run_count(saved.get("value"))
        except (OSError, ValueError) as exc:
            raise StudyStateError(
                MAIN_PLANNED_RUN_COUNT_INVALID,
                f"The saved Main planned Run count choice cannot be used ({exc})",
            ) from exc

    def select_main_planned_run_count(self, value, *, operator_identity: str) -> int:
        """T-452: save the operator's Main planned count (even, 8..24; 2..8 in Main test mode) before the first Main booking.
        Refused after the booking (the recorded count is locked) and for any other value
        (:class:`eeg.run_count.MainPlannedCountRefused`, nothing written)."""

        count = validate_operator_main_planned_run_count(value)
        with self._lock:
            state = self.current()
            if recorded_main_planned_run_count(state) is not None:
                raise StudyStateError(
                    MAIN_PLANNED_RUN_COUNT_IMMUTABLE,
                    "The Main planned Run count was recorded at the first Main booking and cannot be changed",
                    details={"recorded": recorded_main_planned_run_count(state), "supplied": count},
                )
            atomic_write_json(self.main_planned_count_selection_path, {
                "schema_version": MAIN_PLANNED_COUNT_SELECTION_SCHEMA,
                "value": count,
                "selected_at": _now(),
                "operator_identity": str(operator_identity),
            })
        return count

    def configured_main_planned_run_count(self) -> int:
        """The configured Main planned Run count, or a StudyStateError naming why it cannot be used.

        T-452: the operator's saved choice (Campaign page) when one was made; else the configured
        source (the ``design.main_planned_run_count`` fallback default, 24 when absent)."""

        from eeg.study_config import StudyConfigError  # lazy: stage-1 config module

        selected = self.selected_main_planned_run_count()
        if selected is not None:
            return selected
        try:
            value = (
                self._configured_planned_count()
                if self._configured_planned_count is not None
                else configured_main_planned_run_count()
            )
            return validate_main_planned_run_count(value)
        except StudyStateError:
            raise
        except (StudyConfigError, OSError) as exc:
            raise StudyStateError(
                MAIN_PLANNED_RUN_COUNT_CONFIG_UNAVAILABLE,
                f"The study configuration cannot be read for the Main planned Run count ({exc})",
            ) from exc
        except ValueError as exc:
            raise StudyStateError(MAIN_PLANNED_RUN_COUNT_INVALID, str(exc)) from exc

    def _with_planned_main_run_count(self, target: StudyPhase, record_refs: dict, previous: dict) -> dict:
        """PM pm162: only the software writes the Main planned Run count, at the first Main
        booking (-> COLLECTION_ACTIVE), from the configured value.

        * Any other transition (typed routes included) refuses a caller-supplied count, so a
          count can neither be planted before the booking nor typed into a later transition
          (for example a COLLECTION_COMPLETE of an older booked record that lacks the field
          and reads as 24).
        * At the booking the configured count is always written; a supplied count, and any
          count already sitting in the inherited record, must equal it.
        """

        inherited = previous.get("record_refs") or {}
        key = PLANNED_MAIN_RUN_COUNT_RECORD_KEY
        if PLANNED_MAIN_RUN_COUNT_SOURCE_KEY in record_refs:
            # review C2: written by the software at the first Main booking only
            raise StudyStateError(
                MAIN_PLANNED_RUN_COUNT_IMMUTABLE,
                "Where the Main planned Run count came from is written by the software at the first "
                "Main booking only; it cannot be supplied in a transition",
                details={"supplied": record_refs[PLANNED_MAIN_RUN_COUNT_SOURCE_KEY]},
            )
        if target is not StudyPhase.COLLECTION_ACTIVE:
            if key in record_refs:
                if key in inherited:
                    message = (
                        f"The Main planned Run count was recorded as {inherited[key]} at the first "
                        "Main booking and cannot be rewritten"
                    )
                else:
                    message = (
                        "The Main planned Run count is written by the software at the first Main "
                        "booking only; it cannot be supplied in a transition"
                    )
                raise StudyStateError(
                    MAIN_PLANNED_RUN_COUNT_IMMUTABLE,
                    message,
                    details={"recorded": inherited.get(key), "supplied": record_refs[key]},
                )
            return record_refs
        selected = self.selected_main_planned_run_count()
        configured = selected if selected is not None else self.configured_main_planned_run_count()
        origin = PLANNED_COUNT_SOURCE_OPERATOR_CHOICE if selected is not None else PLANNED_COUNT_SOURCE_CONFIGURED
        try:
            # PM pm247: the floor (even, 8..24; 2..8 in Main test mode, pm348/pm349) is enforced at the booking itself, so no path books
            # fewer; refused here, before anything is written.
            validate_bookable_main_planned_run_count(configured)
        except MainPlannedCountRefused as exc:
            raise StudyStateError(
                exc.code, str(exc),
                details={"planned": configured, "source": origin,
                         "minimum": run_count_module.main_planned_minimum_runs()},
            ) from exc
        for source, refs in (("supplied", record_refs), ("inherited", inherited)):
            value = refs.get(key)
            if key in refs and value != configured:
                raise StudyStateError(
                    MAIN_PLANNED_RUN_COUNT_INVALID,
                    f"The {source} Main planned Run count {value!r} is not the configured "
                    f"count {configured}",
                    details={"configured": configured, source: value},
                )
        return {**record_refs, key: configured, PLANNED_MAIN_RUN_COUNT_SOURCE_KEY: origin}

    def assert_main_planned_run_count_unchanged(self, state: dict | None = None) -> None:
        """The integrity guard (PM pm162): after the first Main booking the configured Main
        planned Run count must equal the recorded one; else ``StudyStateError`` with code
        ``main_planned_run_count_changed_after_booking`` (or the config-unavailable/invalid code)."""

        state = self.current() if state is None else state
        if recorded_main_planned_run_count(state) is None:
            return  # not booked: nothing recorded yet
        if booked_from_operator_choice(state):
            return  # review C2: booked from the operator's choice; the record is the authority
        configured = self.configured_main_planned_run_count()
        refusal = main_planned_run_count_refusal(state, configured=configured)
        if refusal is not None:
            raise StudyStateError(
                refusal["code"], refusal["reason"],
                details={"recorded": refusal["recorded"], "configured": refusal["configured"]},
            )

    def assert_acquisition_allowed(self, purpose: str | AcquisitionPurpose) -> AcquisitionPurpose:
        normalized = normalize_acquisition_purpose(purpose)
        state = self.current()
        phase = StudyPhase(state["study_phase"])
        if not self._purpose_allowed(normalized, phase):
            collection_locked = phase in {
                StudyPhase.COLLECTION_ACTIVE,
                StudyPhase.COLLECTION_COMPLETE,
                StudyPhase.ANALYSIS_UNLOCKED,
            }
            code = (
                "production_collection_acquisition_locked"
                if collection_locked and normalized is not AcquisitionPurpose.MAIN_EXPERIMENT
                else "acquisition_purpose_blocked_by_study_phase"
            )
            raise StudyStateError(
                code,
                f"{normalized.value} acquisition is blocked in study phase {phase.value}",
                details={"purpose": normalized.value, "study_phase": phase.value},
            )
        if normalized is AcquisitionPurpose.MAIN_EXPERIMENT and phase is StudyPhase.COLLECTION_ACTIVE:
            # PM pm162: Main must not proceed on a planned count changed after booking.
            self.assert_main_planned_run_count_unchanged(state)
            # PM pm247: a booked count below the minimum can only be an old or hand-made record. It
            # stays readable and is shown as recorded (never re-interpreted), but no further Main Run
            # is collected on it.
            recorded = recorded_main_planned_run_count(state)
            minimum = run_count_module.main_planned_minimum_runs()
            if recorded is not None and recorded < minimum:
                raise StudyStateError(
                    MAIN_PLANNED_RUN_COUNT_BELOW_MINIMUM,
                    f"This Main collection was booked with {recorded} planned Runs, below the minimum of "
                    f"{minimum}. It can be read, but no further Main Run is collected on it.",
                    details={"recorded": recorded, "minimum": minimum},
                )
        return normalized

    def enter_for_first_reservation(
        self,
        purpose: str | AcquisitionPurpose,
        *,
        allocation_slot_ref: str,
    ) -> dict:
        normalized = self.assert_acquisition_allowed(purpose)
        current = self.current()
        phase = StudyPhase(current["study_phase"])
        if normalized is AcquisitionPurpose.TECHNICAL_VALIDATION and phase is StudyPhase.DEVELOPMENT:
            return self.transition(
                StudyPhase.TECHNICAL_VALIDATION,
                reason="first technical-validation acquisition reserved",
                software_commit=current["software_commit"],
                record_refs={"first_technical_validation_allocation_slot_ref": allocation_slot_ref},
            )
        if normalized is AcquisitionPurpose.MAIN_EXPERIMENT and phase is StudyPhase.PREREGISTRATION_FROZEN:
            return self.transition(
                StudyPhase.COLLECTION_ACTIVE,
                reason="first main-experiment allocation slot reserved",
                software_commit=current["software_commit"],
                record_refs={"first_main_experiment_allocation_slot_ref": allocation_slot_ref},
            )
        return self.status()

    def assert_scientific_analysis_allowed(self, purpose: str | AcquisitionPurpose) -> AcquisitionPurpose:
        normalized = normalize_acquisition_purpose(purpose)
        if normalized is AcquisitionPurpose.TECHNICAL_VALIDATION:
            raise StudyStateError(
                "technical_validation_scientific_analysis_blocked",
                "Technical-validation evidence is permanently restricted to operational QC",
            )
        phase = StudyPhase(self.current()["study_phase"])
        if phase is StudyPhase.COLLECTION_ACTIVE:
            raise StudyStateError(
                "scientific_analysis_blocked_during_collection",
                "Scientific analysis is blocked while main-experiment collection is active",
                details={"study_phase": phase.value},
            )
        if normalized is AcquisitionPurpose.MAIN_EXPERIMENT:
            if phase is not StudyPhase.ANALYSIS_UNLOCKED:
                raise StudyStateError(
                    "main_experiment_scientific_analysis_locked",
                    "Main-experiment scientific analysis is locked until analysis_unlocked",
                    details={"study_phase": phase.value},
                )
        return normalized

    @staticmethod
    def _purpose_allowed(purpose: AcquisitionPurpose, phase: StudyPhase) -> bool:
        if purpose in {AcquisitionPurpose.PIPELINE_TEST, AcquisitionPurpose.TECHNICAL_VALIDATION}:
            return phase in {
                StudyPhase.DEVELOPMENT,
                StudyPhase.TECHNICAL_VALIDATION,
                StudyPhase.PREREGISTRATION_FROZEN,
            }
        return phase in {StudyPhase.PREREGISTRATION_FROZEN, StudyPhase.COLLECTION_ACTIVE}

    @staticmethod
    def _accepted_count(state: dict) -> int:
        slots = state.get("record_refs", {}).get("accepted_main_experiment_slots", [])
        return len(slots) if isinstance(slots, list) else 0

    @staticmethod
    def _validate_identity(value: dict) -> None:
        if (
            value.get("schema_version") != "experiment1_study_state.v1"
            or value.get("experiment_id") != "experiment1.v1"
            or value.get("state_policy_id") != STUDY_STATE_POLICY_ID
        ):
            raise StudyStateError("study_state_authority_mismatch", "Study-state authority identity is invalid")

    @staticmethod
    def _validate_current(value: dict) -> None:
        Experiment1StudyState._validate_identity(value)
        # pm154: a stored ``methodology_digest`` (older records carry one) is a
        # record only; it is never compared with the preregistration file.
        try:
            StudyPhase(value["study_phase"])
            int(value["revision"])
        except (KeyError, TypeError, ValueError) as exc:
            raise StudyStateError("study_state_invalid", "Study-state phase or revision is invalid") from exc
        # PM pm162: a recorded Main planned Run count is an even whole number from 2 to 24.
        # A record without the field (older records) is valid and reads as 24.
        refs = value.get("record_refs") or {}
        if PLANNED_MAIN_RUN_COUNT_RECORD_KEY in refs:
            try:
                validate_main_planned_run_count(refs[PLANNED_MAIN_RUN_COUNT_RECORD_KEY])
            except ValueError as exc:
                raise StudyStateError(MAIN_PLANNED_RUN_COUNT_RECORD_INVALID, str(exc)) from exc
        if PLANNED_MAIN_RUN_COUNT_SOURCE_KEY in refs and refs[PLANNED_MAIN_RUN_COUNT_SOURCE_KEY] not in PLANNED_COUNT_SOURCES:
            raise StudyStateError(
                MAIN_PLANNED_RUN_COUNT_RECORD_INVALID,
                f"Unknown Main planned Run count source {refs[PLANNED_MAIN_RUN_COUNT_SOURCE_KEY]!r}",
            )

    @staticmethod
    def _validate_target(
        target: StudyPhase,
        refs: dict,
        *,
        previous: dict,
        software_commit: str,
    ) -> None:
        required = {
            StudyPhase.TECHNICAL_VALIDATION: set(),
            StudyPhase.PREREGISTRATION_FROZEN: set(FREEZE_RECORD_FIELDS),
            StudyPhase.COLLECTION_ACTIVE: {"first_main_experiment_allocation_slot_ref"},
            StudyPhase.COLLECTION_COMPLETE: {
                "accepted_main_experiment_slots",
                "collection_completion_record",
                # Audit A row 9: collection completion records no extraction
                # (it used to carry the placeholder "pending_analysis_unlock");
                # the unlock computes and records the completed extraction.
                "unresolved_current_slot_attempt",
                "accepted_main_experiment_attempt_records",
                "odd_even_reversal_verification",
                "frozen_sequence_verification",
                "required_seal_verification",
            },
            # pm144: every unlock field is computed (build_unlock_record);
            # D4: the unlock names the freeze by its record digest.
            StudyPhase.ANALYSIS_UNLOCKED: set(UNLOCK_RECORD_FIELDS),
        }[target]
        missing = sorted(required - set(refs))
        if missing:
            raise StudyStateError(
                "study_transition_records_missing",
                "Required transition records are missing",
                details={"missing": missing},
            )
        reference_fields = required - {
            "accepted_main_experiment_slots",
            "accepted_main_experiment_attempt_records",
            "unresolved_current_slot_attempt",
            "policy_and_schema_identities",
            "software_head",
            "preregistration_digest",
            "preregistration_digest_reason",
            "dependency_lock_digest",
            # M1 freeze record: structured or digest fields, checked below.
            "runtime_fingerprint",
            "source_archive_digests",
            "impedance_contact",
            "hardware_identities",
            "freeze_record_digest",
            # pm256: a structured block, checked below.
            "declared_display_rates",
            # pm144: the unlock's structured extraction record, checked below.
            "completed_experiment_extraction_record",
        }
        invalid_references = sorted(
            key for key in reference_fields
            if not isinstance(refs.get(key), str) or not refs[key].strip()
        )
        if invalid_references:
            raise StudyStateError(
                "study_transition_record_refs_invalid",
                "Required transition record references must be non-empty strings",
                details={"invalid": invalid_references},
            )
        if target is StudyPhase.PREREGISTRATION_FROZEN:
            invalid_digests = [
                key for key in ("dependency_lock_digest", "freeze_record_digest")
                if _SHA256.fullmatch(str(refs.get(key))) is None
            ]
            archives = refs.get("source_archive_digests")
            if not isinstance(archives, dict) or set(archives) != set(FREEZE_SOURCE_ARCHIVE_COMPONENTS) or any(
                _SHA256.fullmatch(str(value)) is None for value in archives.values()
            ):
                invalid_digests.append("source_archive_digests")
            invalid_groups = [
                group for group, names in (
                    ("impedance_contact", FREEZE_IMPEDANCE_CONTACT_FIELDS),
                    ("hardware_identities", FREEZE_HARDWARE_IDENTITY_FIELDS),
                )
                if not isinstance(refs.get(group), dict)
                or set(refs[group]) != set(names)
                or any(not _nonempty_str(value) for value in refs[group].values())
            ]
            # pm256: the declared display-rate block, exactly as build_freeze_record makes it.
            declared = refs.get("declared_display_rates")
            if not (
                isinstance(declared, dict)
                and set(declared) == {"record_id", "status", "record_digest", "note"}
                and _nonempty_str(declared.get("record_id"))
                and declared.get("status") in DECLARED_RATES_STATUSES
                and _SHA256.fullmatch(str(declared.get("record_digest"))) is not None
                and declared.get("note") in (None, DECLARED_RATES_TEST_FREEZE_NOTE)
            ):
                invalid_groups.append("declared_display_rates")
            identities = refs.get("policy_and_schema_identities")
            if (
                invalid_digests
                or invalid_groups
                # pm154: the preregistration digest is a record, never a pin --
                # only its shape is checked (a digest, or None with its reason).
                or not _preregistration_digest_shape_valid(refs)
                or refs.get("software_head") != software_commit
                or _HEX40.fullmatch(str(refs.get("software_head"))) is None
                or _HEX64.fullmatch(str(refs.get("runtime_fingerprint"))) is None
                or not _frozen_at_valid(refs.get("frozen_at"))
                # pm148: a freeze record always carries its release version.
                or release_version_or_none(refs.get("release_version")) is None
                or not isinstance(identities, list)
                or not identities
                or any(not isinstance(value, str) or not value.strip() for value in identities)
            ):
                raise StudyStateError(
                    "preregistration_frozen_record_invalid",
                    "The complete frozen preregistration record is invalid",
                    details={
                        "invalid_digest_fields": invalid_digests,
                        "invalid_groups": invalid_groups,
                    },
                )
            if refs["freeze_record_digest"] != freeze_record_digest(refs):
                raise StudyStateError(
                    "preregistration_frozen_record_digest_mismatch",
                    "The freeze record digest does not match its contents",
                )
        if (
            target is StudyPhase.PREREGISTRATION_FROZEN
            and refs["frozen_allocation_identity"] != FROZEN_ALLOCATION_IDENTITY
        ):
            raise StudyStateError(
                "study_transition_allocation_identity_mismatch",
                "The frozen Experiment 1 allocation identity is required",
            )
        if target is StudyPhase.COLLECTION_ACTIVE and re.fullmatch(
            r"experiment1\.v1-run-(0[1-9]|1[0-9]|2[0-4])",
            refs["first_main_experiment_allocation_slot_ref"],
        ) is None:
            raise StudyStateError(
                "study_transition_allocation_slot_invalid",
                "The first main-experiment reservation must reference a frozen slot",
            )
        if target is StudyPhase.COLLECTION_COMPLETE:
            slots = refs["accepted_main_experiment_slots"]
            # PM pm162: exactly the planned slots 1..N (N recorded at the first booking).
            required = _planned_from_refs({**(previous.get("record_refs") or {}), **refs})
            expected = {f"experiment1.v1-run-{index:02d}" for index in range(1, required + 1)}
            if not isinstance(slots, list) or len(slots) != required or set(slots) != expected:
                raise StudyStateError(
                    "collection_complete_exact_planned_required",
                    f"Collection completion requires each of the {required} planned frozen slots "
                    f"(experiment1.v1-run-01 to -{required:02d}) exactly once",
                    details={"planned_run_count": required, "supplied_slots": len(slots) if isinstance(slots, list) else None},
                )
            attempts = refs["accepted_main_experiment_attempt_records"]
            if (
                not isinstance(attempts, list)
                or len(attempts) != required
                or {item.get("run_slot_id") for item in attempts if isinstance(item, dict)} != expected
                or any(
                    not isinstance(item, dict)
                    or not isinstance(item.get("run_id"), str)
                    or not item["run_id"]
                    or re.fullmatch(
                        r"sha256:[0-9a-f]{64}",
                        str(item.get("acceptance_evidence_digest")),
                    ) is None
                    for item in attempts
                )
            ):
                raise StudyStateError(
                    "collection_complete_attempt_records_invalid",
                    "Collection completion requires one checksummed acceptance record per frozen slot",
                )
            if refs["unresolved_current_slot_attempt"] is not False:
                raise StudyStateError(
                    "collection_complete_unresolved_attempt",
                    "Collection cannot complete with an unresolved current-slot attempt",
                )
        if target is StudyPhase.ANALYSIS_UNLOCKED:
            inherited = previous.get("record_refs", {})
            linked_fields = (
                "collection_completion_record",
                # D4: the freeze is named by its record digest (which covers
                # frozen_at and release_version), and the frozen one must be a digest.
                "freeze_record_digest",
            )
            mismatched = [
                key for key in linked_fields
                if refs.get(key) != inherited.get(key)
            ]
            if _SHA256.fullmatch(str(inherited.get("freeze_record_digest"))) is None:
                mismatched.append("freeze_record_digest")
            # pm144: the unlock names the FROZEN software and dependency lock.
            if refs.get("frozen_software_identity") != frozen_software_identity_of(inherited):
                mismatched.append("frozen_software_identity")
            if refs.get("frozen_dependency_identity") != inherited.get("dependency_lock_digest"):
                mismatched.append("frozen_dependency_identity")
            # The unlock never rewrites a frozen field (record_refs are merged
            # over the frozen ones): any freeze field it names, frozen_at
            # included, must be the frozen value.
            mismatched += [
                key for key in FREEZE_RECORD_FIELDS
                if key not in linked_fields and key in refs and refs[key] != inherited.get(key)
            ]
            mismatched = sorted(set(mismatched))
            if mismatched:
                raise StudyStateError(
                    "analysis_unlock_record_mismatch",
                    "Analysis unlock must reference the sealed collection and preregistration authorities",
                    details={"mismatched": mismatched},
                )
            # pm144 / audit A row 9: the computed values, in their computed form.
            record = refs.get("completed_experiment_extraction_record")
            invalid = []
            if (
                _SHA256.fullmatch(str(refs.get("completed_experiment_extraction"))) is None
                or _completed_extraction_record_problems(record, _planned_from_refs(inherited))
                or refs["completed_experiment_extraction"] != completed_extraction_digest(record)
            ):
                invalid.append("completed_experiment_extraction")
            if not _frozen_at_valid(refs.get("unlocked_at")):
                invalid.append("unlocked_at")
            if refs.get("unlock_software_head") != software_commit or _HEX40.fullmatch(
                str(refs.get("unlock_software_head"))
            ) is None:
                invalid.append("unlock_software_head")
            if _ANALYSIS_POLICY_REF.fullmatch(str(refs.get("frozen_analysis_policy"))) is None:
                invalid.append("frozen_analysis_policy")
            if _SHA256.fullmatch(str(refs.get("analysis_unlock_record"))) is None or (
                refs["analysis_unlock_record"] != analysis_unlock_record_digest(refs)
            ):
                invalid.append("analysis_unlock_record")
            if invalid:
                raise StudyStateError(
                    "analysis_unlock_record_invalid",
                    "The computed analysis unlock record is invalid",
                    details={"invalid": invalid},
                )
