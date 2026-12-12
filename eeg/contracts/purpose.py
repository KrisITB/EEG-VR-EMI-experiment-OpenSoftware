"""Experiment 1 acquisition-purpose contracts."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from enum import Enum
from typing import Any, Mapping


PURPOSE_SCHEMA_VERSION = "acquisition_purpose.v2"
class AcquisitionPurpose(str, Enum):
    PIPELINE_TEST = "PIPELINE_TEST"
    TECHNICAL_VALIDATION = "TECHNICAL_VALIDATION"
    MAIN_EXPERIMENT = "MAIN_EXPERIMENT"

class RuntimePurposeState(str, Enum):
    UNSELECTED = "UNSELECTED"


def normalize_acquisition_purpose(value: str | AcquisitionPurpose) -> AcquisitionPurpose:
    if isinstance(value, AcquisitionPurpose):
        return value
    return AcquisitionPurpose(str(value).strip().upper())


@dataclass(frozen=True)
class ReportMarkingDirective:
    directive_id: str
    mandatory: bool
    label: str
    schema_version: str = "report_marking_directive.v2"

    def to_dict(self) -> dict:
        if not self.directive_id or not self.label:
            raise ValueError("report marking directives require an identity and label")
        return asdict(self)


@dataclass(frozen=True)
class PurposePolicy:
    purpose: AcquisitionPurpose
    scientific_analysis_allowed: bool
    main_experiment_slot_eligible: bool
    evidence_requirement_profile: str
    report_marking_directive: str | None
    schema_version: str = "acquisition_purpose_policy.v2"

    def validate(self) -> None:
        if self.purpose is AcquisitionPurpose.PIPELINE_TEST:
            if self.main_experiment_slot_eligible:
                raise ValueError("PIPELINE_TEST cannot consume main-experiment slots")
            if self.report_marking_directive != "pipeline_test_non_scientific_v1":
                raise ValueError("PIPELINE_TEST requires the non-scientific marking")
        if self.purpose is AcquisitionPurpose.TECHNICAL_VALIDATION:
            if self.scientific_analysis_allowed or self.main_experiment_slot_eligible:
                raise ValueError("TECHNICAL_VALIDATION is permanently QC-only")
            if self.report_marking_directive != "technical_validation_qc_only_v1":
                raise ValueError("TECHNICAL_VALIDATION requires the QC-only marking")

    def to_dict(self) -> dict:
        self.validate()
        result = asdict(self)
        result["purpose"] = self.purpose.value
        return result


@dataclass(frozen=True)
class PurposeBypassRecord:
    """Compatibility contract for explicit non-main acquisition bypass evidence."""

    purpose: AcquisitionPurpose
    gate_id: str
    bypassed: bool
    reason: str
    authorized_by: str | None
    recorded_at: str
    scientific_validity: bool
    schema_version: str = "purpose_bypass_record.v1"

    def to_dict(self) -> dict:
        purpose = normalize_acquisition_purpose(self.purpose)
        if self.bypassed and not self.reason:
            raise ValueError("a bypass requires a reason")
        if purpose is AcquisitionPurpose.PIPELINE_TEST and self.scientific_validity:
            raise ValueError("PIPELINE_TEST bypasses cannot assert scientific validity")
        if purpose is AcquisitionPurpose.TECHNICAL_VALIDATION and self.scientific_validity:
            raise ValueError("TECHNICAL_VALIDATION bypasses cannot assert scientific validity")
        result = asdict(self)
        result["purpose"] = purpose.value
        return result


PURPOSE_POLICIES = {
    AcquisitionPurpose.PIPELINE_TEST: PurposePolicy(
        AcquisitionPurpose.PIPELINE_TEST, True, False,
        "pipeline_test_evidence_requirements.v2", "pipeline_test_non_scientific_v1",
    ),
    AcquisitionPurpose.TECHNICAL_VALIDATION: PurposePolicy(
        AcquisitionPurpose.TECHNICAL_VALIDATION, False, False,
        "technical_validation_evidence_requirements.v1", "technical_validation_qc_only_v1",
    ),
    AcquisitionPurpose.MAIN_EXPERIMENT: PurposePolicy(
        AcquisitionPurpose.MAIN_EXPERIMENT, True, True,
        "main_experiment_evidence_requirements.v1", None,
    ),
}


PURPOSE_EVIDENCE_REQUIREMENT_PROFILES = {
    policy.evidence_requirement_profile: {
        "purpose": purpose.value,
        "required_evidence": (
            ["artifact_inventory", "bypass_records", "explicit_missing_evidence"]
            if purpose is AcquisitionPurpose.PIPELINE_TEST
            else ["artifact_inventory", "structural_extraction", "operational_qc", "synchronization_qc"]
            if purpose is AcquisitionPurpose.TECHNICAL_VALIDATION
            else ["marker_v2", "alignment", "impedance", "quest_refresh", "artifact_inventory", "run_acceptance"]
        ),
        "bypass_allowed": purpose is AcquisitionPurpose.PIPELINE_TEST,
        "scientific_analysis_allowed": policy.scientific_analysis_allowed,
        "main_experiment_slot_eligible": policy.main_experiment_slot_eligible,
    }
    for purpose, policy in PURPOSE_POLICIES.items()
}


PIPELINE_TEST_REPORT_MARKING = ReportMarkingDirective(
    "pipeline_test_non_scientific_v1", True, "PIPELINE TEST — NON-SCIENTIFIC"
)
TECHNICAL_VALIDATION_REPORT_MARKING = ReportMarkingDirective(
    "technical_validation_qc_only_v1", True,
    "TECHNICAL VALIDATION — OPERATIONAL QC ONLY",
)


# ---------------------------------------------------------------------------
# Physical-start profiles (Item 1, operator Option 2)
#
# Every way the hardware Run start of one acquisition purpose differs from
# another's is a SETTING in this table, read by the one start lifecycle in
# ``eeg/board.py`` and the one hardware branch in
# ``eeg/protocols/run_manager.py``. Main and technical-validation differ by
# these settings, not by parallel code.
#
# It is a sibling table (not a PurposePolicy field) because
# ``PurposePolicy.to_dict`` is serialised into purpose snapshots and
# evidence records: adding a field there would change a record. A purpose with
# no row here has no physical board path and is refused on hardware (the plain
# refusal in ``run_manager._hardware_purpose_refusal``) PIPELINE_TEST.
# ---------------------------------------------------------------------------

#: Placeholder in ``run_label_fields``: replaced by the Run's own session identity.
RUN_IDENTITY_PLACEHOLDER = "<run session identity>"

INITIAL_AUTHORITY_FIRST_FORMAL_ATTEMPT = "first_formal_attempt"
INITIAL_AUTHORITY_RUNNING_STREAM = "running_stream"


@dataclass(frozen=True)
class PhysicalStartProfile:
    purpose: AcquisitionPurpose

    # -- wording (operator / evidence strings)
    scope_label: str
    title: str
    lower: str
    provenance: str
    close_context: str
    board_entry_method: str

    # -- SD preset (a key of ``eeg.sd_card.SD_COMMANDS``) a physical Run of this purpose
    # opens. Sized against the real Cyton+Daisy capacity and the Run's planned
    # SD-open-to-close span by ``eeg.protocols.sd_span.validate_physical_sd_presets``.
    sd_duration: str

    # -- session chain and schema of the lifecycle record this start writes.
    # ``session_chain_id`` None = the unmarked (Main) chain: Main records carry
    # no chain field and no extra fields (``marker_fields`` empty).
    session_schema_version: str
    session_chain_id: str | None
    marker_fields: tuple[tuple[str, Any], ...]

    # -- identity rule (board level)
    context_purpose_key: str
    strip_context_purpose: bool
    declared_purpose_key: str | None
    requires_ordinals: bool
    forbidden_context_keys: tuple[str, ...]
    context_identity_key: str
    passthrough_context_keys: tuple[str, ...]
    identity_field: str
    context_field: str
    null_fields: tuple[str, ...]

    # -- which predecessor chain is accepted (reason codes are record contents)
    predecessor_reasons: Mapping[str, str | None]
    initial_authority: str
    initial_classification: str
    subsequent_classification: str
    initial_fence_prefix: str
    checks_identity_on_subsequent: bool

    # -- Run level (run manager)
    run_identity_attempt_field: str
    run_identity_purpose_prefixed: bool
    close_identity_argument: str
    refuses_main_eligible_records: bool
    run_label_fields: tuple[tuple[str, Any], ...]

    # -- operator-visible refusal strings that differ per purpose
    messages: Mapping[str, str]

    # plan line 2 (prereg v1.0 L730/L734/L1195) a formal start on a
    # FRESH connection after a reconnect, authorized by the board's own proofs on the
    # new connection plus the attempt registry's continuation claim (never by the old
    # connection's predecessor, which a reconnect resets by construction). ``None``:
    # this purpose has no reconnect-continuation path.
    continuation_classification: str | None = None
    continuation_fence_prefix: str | None = None

    # A2 (the operator design item (b) "a later attempt for
    # Run 1, with the existing at most 3 pre-check tries, no new cap";: "existing
    # 3 tries within a start; no new cap") Run 1 attempt 2 or later, with no
    # campaign-level cap, while no Main attempt has entered RECORDING
    # (``eeg.board.BrainFlowManager._run1_later_attempt_authority``). ``None``: this
    # purpose has no such path.
    later_attempt_classification: str | None = None
    later_attempt_fence_prefix: str | None = None


_REQUIRED_MESSAGE_KEYS = (
    "context_missing", "purpose_mismatch", "identity_missing", "already_consumed", "no_authority",
)
_REQUIRED_REASON_KEYS = (
    "context_absent", "purpose_mismatch", "identity_absent", "identity_reused", "identity_mixed",
)


_MAIN_PHYSICAL_START_PROFILE = PhysicalStartProfile(
    purpose=AcquisitionPurpose.MAIN_EXPERIMENT,
    scope_label="Main",
    title="Physical Main",
    lower="physical Main",
    provenance="physical_main",
    close_context="physical_main_close",
    board_entry_method="prepare_physical_main_recording",
    sd_duration="2hr",
    session_schema_version="physical_cyton_main_sd_session.v2",
    session_chain_id=None,
    marker_fields=(),
    context_purpose_key="scientific_purpose",
    strip_context_purpose=False,
    declared_purpose_key=None,
    requires_ordinals=True,
    forbidden_context_keys=(),
    context_identity_key="attempt_identity",
    passthrough_context_keys=(),
    identity_field="formal_attempt_identity",
    context_field="formal_start_context",
    null_fields=(),
    # (a) Design Y: the formal (record) half
    # of Main's predecessor chain -- "the previous record must be a formal Main attempt"
    # -- has left the board; ordering is the attempt registry's job. Main's predecessor
    # is judged by the physical (device) half only (``eeg.board.BrainFlowManager.
    # _physical_predecessor_evidence_reasons``). Old codes, now never emitted:
    # prior_formal_context_absent, prior_purpose_not_formal_main,
    # prior_attempt_identity_absent, prior_attempt_identity_reused (the board's
    # ``already_consumed`` refusal still refuses a reused identity, earlier),
    # prior_attempt_identity_mixed.
    predecessor_reasons={
        "wrong_chain": None,
        "context_absent": None,
        "purpose_mismatch": None,
        "identity_absent": None,
        "identity_reused": None,
        "identity_mixed": None,
        "foreign_identity": None,
    },
    initial_authority=INITIAL_AUTHORITY_FIRST_FORMAL_ATTEMPT,
    initial_classification="initial_formal_no_predecessor",
    subsequent_classification="subsequent_formal_with_qualified_predecessor",
    initial_fence_prefix="initial_formal_start_fence",
    checks_identity_on_subsequent=False,
    run_identity_attempt_field="attempt_key",
    run_identity_purpose_prefixed=False,
    close_identity_argument="attempt_identity",
    refuses_main_eligible_records=False,
    run_label_fields=(),
    messages={
        "context_missing": "Physical Main start requires frozen formal attempt context",
        "ordinals_invalid": "Physical Main start context has invalid Run/attempt ordinals",
        "purpose_mismatch": "Physical Main start context is not a formal Main attempt",
        "identity_missing": "Physical Main start context lacks an attempt identity",
        "already_consumed": "Physical Main attempt has already consumed a start",
        "no_authority": (
            "Physical Main start has neither unique initial-attempt authority nor "
            "a qualified predecessor: {reasons}"
        ),
        "run_context_missing": "Physical Main start requires frozen formal Run/attempt context",
        "run_ordinals_invalid": "Physical Main start has invalid frozen Run/attempt ordinals",
        "run_identity_differs": "Physical Main attempt and frozen allocation Run identities differ",
        "run_identity_absent": "Physical Main attempt identity is absent",
    },
    continuation_classification="reconnect_continuation_formal_fresh_connection",
    continuation_fence_prefix="reconnect_continuation_start_fence",
    later_attempt_classification="run1_later_attempt_formal_no_recorded_run",
    later_attempt_fence_prefix="run1_later_attempt_start_fence",
)

#: one plain operator sentence per reason code of the
#: reconnect-continuation authority (``eeg.board.BrainFlowManager.
#: _reconnect_continuation_authority``). The refusal text keeps the codes for the
#: evidence and then says these sentences. No sentence uses a wording the automatic
#: retry reads as a retryable cause or a power cycle (pinned by
#: ``tests/test_t355_continuation_units.py``).
CONTINUATION_REFUSAL_SENTENCES: Mapping[str, str] = {
    "continuation_connection_holds_main_record": "A Main Run has already started on this EEG connection.",
    "continuation_connection_holds_technical_record": (
        "A hardware system test record is held on this EEG connection."
    ),
    "continuation_connection_not_fresh": "This EEG connection's Run record is not a fresh one.",
    "continuation_stream_not_running": "The EEG data stream is not running.",
    "continuation_recovery_required": "The EEG board's settings must be restored first.",
    "continuation_configuration_authority_unknown": "The EEG board's settings are not known.",
    "continuation_connect_readback_absent": (
        "The EEG board's settings were not read back when it connected."
    ),
    "continuation_connect_readback_not_matched": (
        "The settings read back when the EEG board connected did not match the expected settings."
    ),
    "continuation_connect_readback_from_another_connection": (
        "The settings read-back belongs to an earlier EEG connection, not this one."
    ),
    "continuation_previous_connection_end_absent": (
        "This server did not record how the previous EEG connection ended, so it cannot "
        "continue the Main collection on this one."
    ),
    "continuation_previous_connection_not_immediately_previous": (
        "The previous EEG connection on record is not the one just before this one."
    ),
    "continuation_previous_connection_same_identity": (
        "The previous EEG connection cannot be told apart from this one."
    ),
    "continuation_previous_connection_release_not_proven": (
        "The previous EEG connection was not shown to be released."
    ),
    "continuation_board_id_differs": "The EEG board type differs from the previous connection.",
    # The: fail closed with exactly
    # this text. It tells the OPERATOR to power-cycle the board; the automatic retry does
    # not read it as a retryable cause or as its own power-cycle flag (pinned).
    "continuation_firmware_not_established": (
        "The EEG board's firmware could not be read on this connection. Switch EEG Off, "
        "switch the board off and on, set EEG back to Real."
    ),
    "continuation_firmware_differs": (
        "The EEG board's firmware version differs from the previous connection."
    ),
    "continuation_dongle_differs": (
        "The USB dongle (its port or serial number) differs from the previous connection. "
        "The software cannot prove it is the same Cyton; it checks the same board id, "
        "firmware and dongle."
    ),
    # restart continuation: the comparison with the board identity RECORDED for the
    # last Main attempt (the registry checkpoint), on the in-process path and after a
    # server restart alike.
    "continuation_restart_checkpoint_absent": (
        "The saved attempt records do not name the last Main Run, so the software cannot "
        "check that this is the same EEG board."
    ),
    "continuation_restart_last_attempt_not_terminal": (
        "The last Main Run in the saved attempt records was not finished or closed off, so "
        "the Main collection cannot continue yet."
    ),
    "continuation_restart_identity_not_recorded": (
        "The saved attempt records hold no EEG board details for the last Main Run, so the "
        "software cannot check that this is the same EEG board."
    ),
    "continuation_restart_board_id_differs": (
        "The EEG board type differs from the one recorded at the last Main Run's start."
    ),
    "continuation_restart_firmware_differs": (
        "The EEG board's firmware version differs from the one recorded at the last Main "
        "Run's start."
    ),
    "continuation_restart_dongle_differs": (
        "The USB dongle (its port or serial number) differs from the one recorded at the "
        "last Main Run's start. The software cannot prove it is the same Cyton; it checks "
        "the same board id, firmware and dongle."
    ),
    "continuation_claim_malformed": "The saved attempt records could not be read for this Run start.",
    "continuation_claim_schema_unknown": "The saved attempt records are in a form this software does not know.",
    "continuation_claim_purpose_mismatch": "The saved attempt records are not for a Main Run.",
    "continuation_claim_attempt_key_mismatch": "The saved attempt records name a different attempt.",
    "continuation_claim_run_number_mismatch": "The saved attempt records name a different Run number.",
    "continuation_claim_attempt_number_mismatch": (
        "The saved attempt records name a different attempt number."
    ),
    "continuation_claim_not_eligible": (
        "The saved attempt records do not show a Main collection ready to continue here."
    ),
    "continuation_claim_unavailable": "The saved attempt records could not be read.",
    "continuation_claim_no_running_collection": (
        "The saved attempt records show no earlier Main Run, so there is nothing to continue."
    ),
    "continuation_claim_half_recorded_pair": (
        "The saved attempt records still show a pair with only its first Run recorded."
    ),
}

_CONTINUATION_GENERAL_SENTENCE = (
    "The saved attempt records do not show a Main collection ready to continue here ({code})."
)
_CONTINUATION_REFUSAL_LEAD = "The Main collection cannot continue on this new EEG connection:"


def continuation_refusal_text(codes: Any) -> str:
    """The plain operator words for a reconnect-continuation refusal:
    one sentence per code, an unknown code (a registry reason passed through) gets the
    general sentence naming it, and the statement that nothing was sent."""

    sentences: list[str] = []
    for code in list(codes or []):
        sentence = CONTINUATION_REFUSAL_SENTENCES.get(str(code)) or (
            _CONTINUATION_GENERAL_SENTENCE.format(code=code)
        )
        if sentence not in sentences:
            sentences.append(sentence)
    return " ".join([_CONTINUATION_REFUSAL_LEAD, *sentences, _TECHNICAL_RUN_NOTHING_SENT])


_TECHNICAL_RUN_NOTHING_SENT = "Nothing was sent to the EEG board."

#: the plain words the attempt table and the report's
#: technical trace show for a Run's ``sd_card.reconnect_continuation`` evidence.
_CONTINUATION_SOURCE_WORDS: Mapping[str, str] = {
    "process": "reconnect",
    "registry_checkpoint": "server restart",
}
#: Each compared item and the ``board_identity`` fields that carry it
#: (the software proves the same board id, firmware and dongle, not the same Cyton).
_CONTINUATION_IDENTITY_ITEMS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("board id", ("board_id",)),
    ("firmware", ("firmware_identity",)),
    ("dongle", ("serial_port", "dongle_usb_serial")),
)
_CONTINUATION_RELEASE_INFERRED = "Release of the previous connection inferred, not proved."


def continuation_record_text(evidence: Any) -> str:
    """Plain operator words for one Run's recorded continuation evidence, or ``""``
    when the Run has none (read with ``.get``; never raises on a malformed record).

    Shows "Continued after reconnect." (``previous_connection_source: process``) or
    "Continued after server restart." (``registry_checkpoint``), then the identity
    items actually compared, then -- after a restart -- that the previous connection's
    release is inferred, not proved. A refused continuation names its refusal
    sentences instead."""

    if not isinstance(evidence, Mapping) or not evidence:
        return ""
    source = str(evidence.get("previous_connection_source") or "")
    words = _CONTINUATION_SOURCE_WORDS.get(source)
    reasons = evidence.get("reasons")
    if isinstance(reasons, (list, tuple)) and reasons:
        lead = (
            f"Continuation after {words} refused:" if words else "Continuation refused:"
        )
        sentences: list[str] = []
        for code in reasons:
            sentence = CONTINUATION_REFUSAL_SENTENCES.get(str(code)) or (
                _CONTINUATION_GENERAL_SENTENCE.format(code=code)
            )
            if sentence not in sentences:
                sentences.append(sentence)
        return " ".join([lead, *sentences])
    parts = [f"Continued after {words}." if words else "Continued on a new EEG connection."]
    identity = evidence.get("board_identity")
    compared = []
    if isinstance(identity, Mapping):
        compared = [
            label
            for label, fields in _CONTINUATION_IDENTITY_ITEMS
            if any(identity.get(name) not in (None, "") for name in fields)
        ]
    parts.append(
        f"Identity compared: {', '.join(compared)}." if compared
        else "Identity compared: not recorded."
    )
    if source == "registry_checkpoint" or (
        evidence.get("release_basis") == "inferred_from_process_exit"
    ):
        parts.append(_CONTINUATION_RELEASE_INFERRED)
    return " ".join(parts)

#: A2: one plain operator sentence per reason code the Run 1 later-attempt
#: authority emits itself (``eeg.board.BrainFlowManager._run1_later_attempt_authority``).
#: The codes it reuses from the continuation's own proofs keep their sentences in
#: ``CONTINUATION_REFUSAL_SENTENCES``. Campaign/Run/attempt terms only; no sentence uses
#: a wording the automatic retry reads as a retryable cause or a power cycle (pinned by
#: ``tests/test_t355_run1_later_attempt_real_path.py``).
RUN1_LATER_ATTEMPT_REFUSAL_SENTENCES: Mapping[str, str] = {
    # "cannot be started again" only where it is true -- the
    # identity codes (until the recorded board and dongle are connected again, or never,
    # for a saved record that cannot be compared); each names the way forward. The rule
    # reads every Run 1 attempt in the attempt registry, whatever campaign made it, so a
    # new campaign is NOT offered as a way back. ("no new cap") there is no
    # limit code and no sentence names a limit.
    "run1_retry_recollection": (
        "This Run 1 start is a pair recollection, not a later attempt of Run 1."
    ),
    "run1_retry_no_earlier_attempt": (
        "The saved attempt records show no earlier attempt of Run 1."
    ),
    "run1_retry_earlier_attempt_not_finished": (
        "An earlier attempt of Run 1 in the saved attempt records is not finished or closed off yet."
    ),
    "run1_retry_connection_holds_another_record": (
        "This EEG connection holds the record of a Run start that is not an earlier "
        "attempt of Run 1."
    ),
    "run1_retry_connection_record_not_closed": (
        "The earlier Run start on this EEG connection was not closed off cleanly."
    ),
    "run1_retry_identity_unreadable": (
        "Run 1 cannot be started again: the saved records of the Run 1 attempt that first "
        "reached the EEG board could not be read, so the software cannot check that this "
        "is the same EEG board. Stop here and note the time; everything recorded so far "
        "is kept."
    ),
    "run1_retry_identity_not_recorded": (
        "Run 1 cannot be started again: the saved attempt records hold no EEG board "
        "details for the Run 1 attempt that first reached the EEG board, so the software "
        "cannot check that this is the same EEG board. Stop here and note the time; "
        "everything recorded so far is kept."
    ),
    "run1_retry_anchor_firmware_not_established": (
        "Run 1 cannot be started again: the EEG board's firmware was not read when Run 1 "
        "first reached the EEG board, so the saved record cannot be compared with this "
        "board. Reconnecting the board does not change a saved record. Stop here and "
        "note the time; everything recorded so far is kept."
    ),
    "run1_retry_board_id_differs": (
        "Run 1 cannot be started again on this EEG board: the board type differs from the "
        "one recorded when Run 1 first reached the EEG board. To try again, switch EEG "
        "Off, connect the recorded board, set EEG back to Real."
    ),
    "run1_retry_firmware_differs": (
        "Run 1 cannot be started again on this EEG board: its firmware version differs "
        "from the one recorded when Run 1 first reached the EEG board. To try again, "
        "switch EEG Off, connect the recorded board, set EEG back to Real."
    ),
    "run1_retry_dongle_differs": (
        "Run 1 cannot be started again with this USB dongle: its serial number or port "
        "differs from the one recorded when Run 1 first reached the EEG board. The "
        "identity is compared by port, dongle serial number and board id; the software "
        "cannot prove it is the same Cyton. To try again, switch EEG Off, plug in the "
        "recorded dongle, set EEG back to Real."
    ),
    "run1_retry_port_differs": (
        "Run 1 cannot be started again on this serial port: the USB dongle is the one "
        "recorded when Run 1 first reached the EEG board (same serial number), but only "
        "its serial port number changed, as a replug can renumber it. The identity is "
        "compared by port, dongle serial number and board id. To try again, switch EEG "
        "Off, plug the dongle in again so it gets the recorded port, set EEG back to Real."
    ),
}

_RUN1_LATER_ATTEMPT_REFUSAL_LEAD = "This attempt of Run 1 was not started:"


def run1_later_attempt_refusal_text(codes: Any) -> str:
    """The plain operator words for a refused later attempt of Run 1: one
    sentence per code (its own, else the continuation's sentence for a reused proof,
    else the general sentence naming it), and the statement that nothing was sent."""

    sentences: list[str] = []
    for code in list(codes or []):
        sentence = (
            RUN1_LATER_ATTEMPT_REFUSAL_SENTENCES.get(str(code))
            or CONTINUATION_REFUSAL_SENTENCES.get(str(code))
            or _CONTINUATION_GENERAL_SENTENCE.format(code=code)
        )
        if sentence not in sentences:
            sentences.append(sentence)
    return " ".join([_RUN1_LATER_ATTEMPT_REFUSAL_LEAD, *sentences, _TECHNICAL_RUN_NOTHING_SENT])


#: (a) Design Y: one plain operator sentence per reason code of Main's start
#: authority on a connection that already holds a Main Run record
#: (``eeg.board.BrainFlowManager._main_same_connection_authority``) and of the Main
#: SD-state fence (``_main_sd_state_fence_reasons``). Campaign/Run/attempt words only;
#: no sentence uses a wording the automatic retry reads as a retryable cause or a power
#: cycle (pinned by ``tests/test_t355_design_y_real_path.py``).
MAIN_START_REFUSAL_SENTENCES: Mapping[str, str] = {
    "main_sd_previous_file_not_closed": (
        "The card file of the last Run start on this EEG connection is still open or was "
        "not shown to be closed."
    ),
    "main_sd_previous_close_not_once": (
        "The card file of the last Run start on this EEG connection was not closed exactly once."
    ),
    "main_sd_previous_close_without_statistics": (
        "The card file of the last Run start on this EEG connection was not closed with "
        "the board's file statistics reply."
    ),
    "main_sd_previous_cleanup_error": (
        "The clean-up after the last Run start on this EEG connection reported an error."
    ),
    "main_start_stream_not_running": (
        "The EEG data stream is not running, and the last Run start on this EEG "
        "connection did not end in a state the next Run can start from."
    ),
}

_MAIN_START_REFUSAL_LEAD = "This Run was not started on this EEG connection:"


def main_start_refusal_text(codes: Any) -> str:
    """The plain operator words for a refused Main start under Design Y ((a))
    one sentence per code (else the general sentence naming it), and the statement
    that nothing was sent."""

    sentences: list[str] = []
    for code in list(codes or []):
        sentence = MAIN_START_REFUSAL_SENTENCES.get(str(code)) or (
            _CONTINUATION_GENERAL_SENTENCE.format(code=code)
        )
        if sentence not in sentences:
            sentences.append(sentence)
    return " ".join([_MAIN_START_REFUSAL_LEAD, *sentences, _TECHNICAL_RUN_NOTHING_SENT])


_TECHNICAL_PHYSICAL_START_PROFILE = PhysicalStartProfile(
    purpose=AcquisitionPurpose.TECHNICAL_VALIDATION,
    scope_label="technical-validation",
    title="Physical technical-validation",
    lower="physical technical-validation",
    provenance="physical_technical",
    close_context="physical_technical_close",
    board_entry_method="prepare_physical_technical_recording",
    sd_duration="2hr",
    session_schema_version="physical_cyton_technical_sd_session.v1",
    session_chain_id="technical_validation",
    marker_fields=(
        ("physical_session_chain", "technical_validation"),
        ("acquisition_purpose", "TECHNICAL_VALIDATION"),
        ("main_experiment_slot_eligible", False),
        ("scientific_analysis_allowed", False),
    ),
    context_purpose_key="acquisition_purpose",
    strip_context_purpose=True,
    declared_purpose_key="scientific_purpose",
    requires_ordinals=False,
    forbidden_context_keys=("attempt_identity", "formal_attempt_identity", "formal_start_context"),
    context_identity_key="technical_session_identity",
    passthrough_context_keys=("run_id", "attempt_key", "allocation_run_number"),
    identity_field="technical_session_identity",
    context_field="technical_start_context",
    null_fields=("formal_start_context", "formal_attempt_identity"),
    predecessor_reasons={
        "wrong_chain": "prior_session_not_technical_validation",
        "context_absent": "prior_technical_context_absent",
        "purpose_mismatch": "prior_purpose_not_technical_validation",
        "identity_absent": "prior_technical_session_identity_absent",
        "identity_reused": "prior_technical_session_identity_reused",
        "identity_mixed": "prior_technical_session_identity_mixed",
        "foreign_identity": "prior_technical_session_carries_formal_identity",
    },
    initial_authority=INITIAL_AUTHORITY_RUNNING_STREAM,
    initial_classification="initial_technical_no_qualified_predecessor",
    subsequent_classification="subsequent_technical_with_qualified_predecessor",
    initial_fence_prefix="initial_technical_start_fence",
    checks_identity_on_subsequent=True,
    run_identity_attempt_field="run_dir",
    run_identity_purpose_prefixed=True,
    close_identity_argument="technical_session_identity",
    refuses_main_eligible_records=True,
    run_label_fields=(
        ("physical_session_chain", "technical_validation"),
        ("acquisition_purpose", "TECHNICAL_VALIDATION"),
        ("technical_session_identity", RUN_IDENTITY_PLACEHOLDER),
        ("main_experiment_slot_eligible", False),
        ("scientific_analysis_allowed", False),
    ),
    messages={
        "context_missing": (
            "Physical technical-validation start requires a technical-validation start context"
        ),
        "forbidden_key": (
            "Physical technical-validation start context carries a formal Main attempt "
            "identity; a technical-validation Run never has one"
        ),
        "purpose_mismatch": (
            "Physical technical-validation start context is not a TECHNICAL_VALIDATION acquisition"
        ),
        "declared_purpose_mismatch": (
            "Physical technical-validation start context declares a different scientific purpose"
        ),
        "identity_missing": (
            "Physical technical-validation start context lacks a technical session identity"
        ),
        "already_consumed": "Physical technical-validation session has already consumed a start",
        "no_authority": (
            "Physical technical-validation start has neither a running stream to stop nor "
            "a qualified technical-validation predecessor: {reasons}"
        ),
        "run_slot_eligible": (
            "A technical-validation Run is never Main-slot-eligible, but this Run's record "
            f"says it is. {_TECHNICAL_RUN_NOTHING_SENT}"
        ),
        "run_analysis_allowed": (
            "A technical-validation Run is QC-only, but this Run's record allows scientific "
            f"analysis. {_TECHNICAL_RUN_NOTHING_SENT}"
        ),
        "run_allocation_slot": (
            "A technical-validation Run never reserves a formal slot, but this Run's "
            f"allocation says it does. {_TECHNICAL_RUN_NOTHING_SENT}"
        ),
        "run_attempt_missing": (
            "A physical technical-validation start needs this Run's own "
            f"technical-validation attempt record, and there is none. {_TECHNICAL_RUN_NOTHING_SENT}"
        ),
        "run_attempt_not_technical": (
            "A physical technical-validation start was given an attempt record that is not "
            "a technical-validation attempt (it could count toward Main). "
            f"{_TECHNICAL_RUN_NOTHING_SENT}"
        ),
    },
)

#: Purposes with no row here have no physical board path (refused on hardware).
PHYSICAL_START_PROFILES: dict[AcquisitionPurpose, PhysicalStartProfile] = {
    AcquisitionPurpose.MAIN_EXPERIMENT: _MAIN_PHYSICAL_START_PROFILE,
    AcquisitionPurpose.TECHNICAL_VALIDATION: _TECHNICAL_PHYSICAL_START_PROFILE,
}


def physical_start_profile(purpose: Any) -> PhysicalStartProfile | None:
    """The physical-start profile for ``purpose`` (enum or string), or ``None``
    when that purpose has no physical board path (it is refused on hardware)."""

    try:
        resolved = normalize_acquisition_purpose(purpose)
    except ValueError:
        return None
    return PHYSICAL_START_PROFILES.get(resolved)


def physical_start_profile_for_session(session: Any) -> PhysicalStartProfile:
    """The profile a retained physical SD lifecycle record belongs to: the row
    whose chain id or schema it carries, else the unmarked (Main) row -- Main
    and legacy records carry neither."""

    unmarked = None
    for profile in PHYSICAL_START_PROFILES.values():
        if profile.session_chain_id is None:
            unmarked = profile
            continue
        if isinstance(session, dict) and (
            session.get("physical_session_chain") == profile.session_chain_id
            or session.get("schema_version") == profile.session_schema_version
        ):
            return profile
    assert unmarked is not None  # guaranteed by validate_physical_start_profiles
    return unmarked


def validate_physical_start_profiles(
    profiles: Mapping[AcquisitionPurpose, PhysicalStartProfile] | None = None,
    policies: Mapping[AcquisitionPurpose, PurposePolicy] | None = None,
) -> None:
    """Enforce that the physical-start table is consistent with the purpose
    policies: a purpose that is not Main-slot-eligible can never share Main's
    (unmarked) chain, a Main-eligible purpose carries no chain marker, a
    rehearsal purpose has no physical profile, and chain ids / schemas are
    unique. Raises ``ValueError`` naming the purpose."""

    profiles = PHYSICAL_START_PROFILES if profiles is None else profiles
    policies = PURPOSE_POLICIES if policies is None else policies
    for policy in policies.values():
        policy.validate()
    unmarked = 0
    chains: list[str] = []
    schemas: list[str] = []
    for key, profile in profiles.items():
        name = profile.purpose.value
        if key is not profile.purpose:
            raise ValueError(f"{name} physical profile is filed under the wrong purpose")
        policy = policies.get(profile.purpose)
        if policy is None:
            raise ValueError(f"{name} has a physical profile but no purpose policy")
        if policy.report_marking_directive == PIPELINE_TEST_REPORT_MARKING.directive_id:
            raise ValueError(f"{name} is a rehearsal purpose and cannot have a physical profile")
        for required in _REQUIRED_MESSAGE_KEYS:
            if required not in profile.messages:
                raise ValueError(f"{name} physical profile lacks the message {required!r}")
        # A marked chain judges its own record half (its context and identity); Main's
        # unmarked chain has none since (a) Design Y, so it names no such code.
        for required in _REQUIRED_REASON_KEYS:
            present = bool(profile.predecessor_reasons.get(required))
            if profile.session_chain_id is not None and not present:
                raise ValueError(f"{name} physical profile lacks the predecessor reason {required!r}")
            if profile.session_chain_id is None and present:
                raise ValueError(
                    f"{name} physical profile names the record-half predecessor reason "
                    f"{required!r}, which Main's chain no longer judges (Design Y)"
                )
        if profile.initial_authority not in {
            INITIAL_AUTHORITY_FIRST_FORMAL_ATTEMPT, INITIAL_AUTHORITY_RUNNING_STREAM
        }:
            raise ValueError(f"{name} physical profile has an unknown initial authority")
        schemas.append(profile.session_schema_version)
        if policy.main_experiment_slot_eligible:
            if (
                profile.session_chain_id is not None
                or profile.marker_fields
                or profile.run_label_fields
                or profile.null_fields
                or profile.forbidden_context_keys
            ):
                raise ValueError(
                    f"{name} is Main-slot-eligible, so its physical records stay unmarked: "
                    "no chain id and no extra record or label fields"
                )
            unmarked += 1
        else:
            if profile.session_chain_id is None:
                raise ValueError(
                    f"{name} is not Main-slot-eligible, so it cannot share Main's unmarked "
                    "session chain: it needs its own chain id"
                )
            marker = dict(profile.marker_fields)
            if (
                marker.get("physical_session_chain") != profile.session_chain_id
                or marker.get("acquisition_purpose") != name
                or marker.get("main_experiment_slot_eligible") is not False
                or marker.get("scientific_analysis_allowed") is not False
            ):
                raise ValueError(
                    f"{name} physical records must be marked with their chain, purpose and "
                    "no Main-slot / no scientific-analysis flags"
                )
            if not profile.refuses_main_eligible_records:
                raise ValueError(f"{name} physical Runs must refuse Main-eligible records")
            chains.append(profile.session_chain_id)
    if unmarked != 1:
        raise ValueError("exactly one physical profile (Main) may use the unmarked session chain")
    if len(set(chains)) != len(chains):
        raise ValueError("physical profiles share a session chain id")
    if len(set(schemas)) != len(schemas):
        raise ValueError("physical profiles share a session schema version")


validate_physical_start_profiles()
