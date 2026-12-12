"""Deterministic, non-scientific Main Experiment operational QC."""

from __future__ import annotations

import json
import math
import re
import threading
from datetime import datetime, timezone
from pathlib import Path

from eeg.acquisition.io import atomic_write_json
from eeg.contracts.canonical_json import canonical_json_bytes, canonical_json_sha256, file_sha256, always_full_rehash
from eeg.contracts.purpose import AcquisitionPurpose
from eeg.impedance_method_authority import (
    ImpedanceMethodAuthorityError,
    validate_impedance_method_authority,
)
from eeg.phantom_impedance_policy import (
    PhantomImpedancePolicyError,
    validate_phantom_impedance_policy,
)
from eeg.phantom_impedance_qc import (
    PhantomImpedanceScanError,
    evaluate_phantom_impedance_pair,
)
from eeg.research_provenance import (
    QC_SCHEMA,
    ResearchProvenanceError,
    ResearchProvenanceStore,
    is_simple_run_manifest,
    validate_qc_record,
    verify_raw_inventory,
)

from .board_clock_rates import COMPARISON_DECIMALS as DISPLAY_RATE_COMPARISON_DECIMALS
from .board_clock_rates import evaluate_board_clock_display_rates
from .live_corrupt_copies import CHECK_NAME as LIVE_COPIES_CHECK
from .live_corrupt_copies import EVIDENCE_KEY as LIVE_COPIES_KEY
from .live_corrupt_copies import CONSECUTIVE_REASON_CODE as LIVE_CONSECUTIVE_COPIES_REASON_CODE
from eeg.extraction.sd_corrupt_rows import consecutive_runs
from .thresholds import (
    DISPLAY_RATE_LIMIT_KEY,
    DISPLAY_RATE_LIMIT_SOURCE,
    REQUIRED_THRESHOLDS,
    ThresholdAuthorityError,
    signed_display_rate_limit,
    threshold_comparison_passes,
    validate_operational_threshold_authority,
)


#: v2: the same evidence can now get a different verdict (a lost
#: onset has its own rejection; the extraction's refusals and the floor are hard checks)
#: so the id moves, as ``main_attempt_operational_authorities`` did (v1 -> v2 -> v3). This id
#: had not been bumped before. Record: docs/coordination/D135_FEASIBILITY_CHECKS_AT_MAIN_QC_2026-11-12.md, section 5.
#: v3 (lane L1; review findings Q-04, Q-05, Q-07) the same evidence can again get a
#: different verdict (a headset read within 0.5 Hz now counts; limit rows 10-15 need a
#: value at every boundary; a rail flag on a -flagged card row is no longer counted). Also
#: in v3 (Q-13, names only, no verdict change) the marker and synchronization checks read
#: ``run_identity_matches`` and ``sd_alignment_complete_without_conflicts``, and the duplicate
#: ``retry_resend_valid`` is gone.
#: Record: docs/coordination/L1_MAIN_QC_FREEZE_FIXES_2026-11-13.md.
#: v4 (PM ruling L2, 2026-11-29) the same evidence can again get a different verdict: quality
#: limit 16 (display rate) is judged against the limit in the signed quality-limits record as
#: the Main attempt froze it, and a record with only fifteen limits now fails it
#: (``display_rate_limit_not_signed``); under v3 the limit came from the declared-rate record.
#: v3 stays the historical definition above; its rules are not kept in code. A stored record
#: judged under another id is still read and verified unchanged (verification never re-judges),
#: but acceptance, which re-judges the evidence, refuses it with a plain reason
#: (:func:`superseded_policy_refusal`). Record: the EEG workroom handoff of 2026-11-29 (L2).
#: v5 (D-155, the human researcher, 2026-11-30) the same evidence can again get a different
#: verdict: identical copies of a marker frame from the two sends (at most two per recording,
#: attempts 1 and 2) are one valid frame, not a conflict, in ``markers``, ``run_signature`` and
#: ``synchronization_evidence`` (``automation.main_qc_marker_conflicts``); under v4 any duplicate
#: was a conflict, so every real twice-sent Run failed. A payload difference, a third copy, a
#: repeated attempt number and an ambiguous id still fail. v4 stays the historical definition,
#: read and verified unchanged, refused at acceptance like v3. Record: the EEG workroom handoff of
#: 2026-11-30 (D-9).
#: v6 (D-161 and G6, PM ruling pm339 Q3: one shared bump, 2026-12-03): the same evidence can
#: again get a different verdict. G6: ``refresh_evidence_structure`` also requires, for every
#: epoch, the headset's acknowledgement that the evidence panel was hidden before the epoch
#: (``refresh_evidence.evidence_overlay_hidden_acknowledged``); v5 had no such record. D-161
#: (definition A) and D-164 (pm341): every refresh result it reads must have been judged by
#: the v6 retained-window rule (``refresh_evidence.retained_window_rule_current``:
#: ``retained_coverage.coverage_rule`` and ``retained_window_verification.rule``) -- heartbeat
#: gaps on the page clock, the mean frame interval within 2 %, missed frames and long gaps
#: recorded without failing. A Run whose records predate v6 cannot pass it; the refusal says
#: to record the pair again.
#: v5 stays the historical definition, read and verified unchanged, refused at acceptance.
#: v7 (pm577, the human researcher's decision "Enforce on live stream", 2026-12-11): the same
#: evidence can again get a different verdict. ``wireless_corrupt_card_row_copies``: a retained
#: live epoch fails when one of its rows is an exact radio copy of a card row the D-96 detector
#: flags as corrupt (P:115 "every channel valid" applied to the live stream;
#: ``live_corrupt_copies.py``); evidence without the per-epoch list fails closed. v6 stays the
#: historical definition, read and verified unchanged, refused at acceptance.
#: v8 (pm623, the human researcher's decision of 12 Dec): the same evidence can again get a
#: different verdict. ``wireless_corrupt_card_row_copies``: an isolated live copy of a flagged
#: card row is repaired in memory by the extraction (interpolated between its live neighbours on
#: that chip's 8 channels, the raw file unchanged, every repair listed) and no longer fails its
#: epoch; two or more copied live rows in a row inside one retained epoch fail it (reason code
#: ``live_consecutive_corrupt_copies``; the pair is re-recorded); a run touching the epoch counts
#: whole, also across the epoch edge (PM ruling pm630, as the card rule). v7 (any copy fails) stays the
#: historical definition, read and verified unchanged, refused at acceptance.
POLICY_ID = "main_run_hard_invariant_qc.v8"
#: What changed after each superseded policy, in operator words (no decision numbers). A stored
#: result names its policy; the refusal lists every change since then.
_POLICY_CHANGES_AFTER = (
    ("main_run_hard_invariant_qc.v3", "the display-rate limit now comes from the signed quality-limits record"),
    ("main_run_hard_invariant_qc.v4", "identical copies of a marker frame from its two sends are no longer counted as a conflict"),
    ("main_run_hard_invariant_qc.v5", "every epoch needs the headset's confirmation that the evidence panel was hidden; gaps between headset messages are timed on the headset's own clock; an epoch's display rate is judged from its average frame interval, and missed frames or long gaps are reported without failing the Run"),
    ("main_run_hard_invariant_qc.v6", "a live-stream row that is a copy of a corrupt card row now fails its epoch"),
    ("main_run_hard_invariant_qc.v7", "a single live-stream copy of a corrupt card row is now repaired from its neighbours, and only two or more in a row fail the epoch"),
)
#: The last policy whose records lack the headset's per-epoch evidence-panel confirmation.
_LAST_POLICY_WITHOUT_PANEL_CONFIRMATION = "main_run_hard_invariant_qc.v5"
EXPECTED_CHANNELS = [f"CH{index}" for index in range(1, 17)]
EXPECTED_CONDITIONS = {72: 24, 80: 24, 90: 24, 120: 24}
#: (operator, "q02 - a") a lost condition-onset marker is fine for
#: linking the SD file (attach only) but fails Main QC, so the pair is re-recorded.
LOST_ONSET_REASON_CODE = "lost_onset_attach_only"
#: A loss the attach itself refuses (more than 3 lost onsets, or the first or the last).
LOST_ONSET_NOT_ATTACHABLE_REASON_CODE = "lost_onset_not_attachable"
#: (operator, "q01 - a") the extraction's own refusals and the
#: floor are checked at Main QC, before acceptance. A refused Run carries the extraction's own
#: reason code (for example ``d98_slice_placement_unplaceable``); these two are QC's own.
EXTRACTION_FEASIBILITY_ABSENT_REASON_CODE = "extraction_feasibility_evidence_absent"
SD_EPOCH_FLOOR_REASON_CODE = "sd_epoch_floor_not_met"
SD_EPOCH_FLOOR_ABSENT_REASON_CODE = "sd_epoch_floor_evidence_absent"
PROHIBITED_TOKENS = {
    "fft", "psd", "target_power", "spectral", "effect_size", "effect_estimate", "p_value",
    "cluster", "fdr", "model_estimate", "active_minus_control",
}


class MainRunBoundaryRefusalError(RuntimeError):
    """this attempt's own boundary post-scan failed.

    Deliberately NOT a ``MainRunOperationalQCError`` subclass so the route
    can give it its own ``reason_code``; it is still a ``RuntimeError`` and
    so is caught by every existing ``except RuntimeError`` refusal path.
    """

    def __init__(self, message: str, *, reason_code: str = "own_boundary_scan_failed_repeat_pair") -> None:
        super().__init__(message)
        self.reason_code = reason_code


class MainRunOperationalQCError(RuntimeError):
    pass


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def superseded_policy_refusal(result: dict) -> str | None:
    """The plain reason a stored QC result judged under another quality policy is not accepted.

    ``None`` when the result names the current :data:`POLICY_ID` (or names none: such a result
    still meets the re-judging comparison, which refuses it). Acceptance re-judges the stored
    evidence with this software's rules; a result judged under an earlier policy (for example
    ``main_run_hard_invariant_qc.v3``, whose display-rate limit came from the declared-rate
    record, or ``.v4``, which counted the second copy of a twice-sent marker frame as a
    conflict) would be re-judged under different rules, so it is refused by name instead of by
    the generic mismatch. The record itself is left exactly as stored."""

    stored = result.get("policy_id") if isinstance(result, dict) else None
    if stored is None or stored == POLICY_ID:
        return None
    ids = [policy for policy, _change in _POLICY_CHANGES_AFTER]
    changes = [change for _policy, change in _POLICY_CHANGES_AFTER[ids.index(stored):]] if stored in ids else []
    differ = f"whose rules differ ({'; '.join(changes)})" if changes else "whose rules differ"
    # eeg-review R2: every policy before v6 was judged on records without the headset's
    # per-epoch confirmation that the evidence panel was hidden (and without the v6
    # retained-window figures), so checking the same Run again can never pass: the true
    # next step is recording the pair again. A v6 record (pm577) lacks the live-copy list; a
    # published QC record is sealed and not judged again, so the next step is the same.
    if stored in ids and ids.index(stored) <= ids.index(_LAST_POLICY_WITHOUT_PANEL_CONFIRMATION):
        missing = (
            "This Run was recorded without the records the current check needs (the headset's "
            "confirmation that the evidence panel was hidden before each epoch), so checking it "
            "again cannot pass. "
        )
    elif stored == "main_run_hard_invariant_qc.v6":
        missing = (
            "Its stored check does not say whether a live-stream row copies a corrupt card row, "
            "and a stored check is not judged again. "
        )
    else:
        # pm623: a v7 record was judged under the rule that any live copy fails; a published QC
        # record is sealed and not judged again, so the next step is the same.
        missing = "A stored check is not judged again. "
    return (
        f"This Run's quality check was judged under quality policy {stored}; this software "
        f"judges under {POLICY_ID}, {differ}. The stored check is kept as it is. "
        + missing
        + "Record the pair again."
    )


def _walk_keys(value, prefix=""):
    if isinstance(value, dict):
        for key, item in value.items():
            path = f"{prefix}.{key}" if prefix else str(key)
            yield path
            yield from _walk_keys(item, path)
    elif isinstance(value, list):
        for index, item in enumerate(value):
            yield from _walk_keys(item, f"{prefix}[{index}]")


#: A decision number as the extraction writes it: "", " b" (inside brackets), "".
_DECISION_REF = r"D-\d+(?:\s*\([0-9a-z]+\))?"
#: A bracket that holds only a decision number: "", "", "".
_DECISION_BRACKET = re.compile(rf"\s*\(\s*{_DECISION_REF}(?:\s+[a-z])?\s*\)")
#: A decision number that opens a bracket with more text in it: "(b; change time...)".
_DECISION_BRACKET_LEAD = re.compile(rf"\(\s*{_DECISION_REF}(?:\s+[a-z])?\s*[;,:]\s*")
#: Any decision number left anywhere else in the text.
_DECISION_LOOSE = re.compile(rf"\s*\b{_DECISION_REF}")


def without_decision_numbers(message: str) -> str:
    """An extraction message as operator text: the same sentence with no decision number.

    Operator text carries no decision number (standing rule). The extraction's messages name
    theirs in several forms; all are removed and the rest of the sentence is kept.
    """

    text = _DECISION_BRACKET.sub("", str(message))
    text = _DECISION_BRACKET_LEAD.sub("(", text)
    return _DECISION_LOOSE.sub("", text)


def _check(
    checks: dict, failures: list[str], name: str, passed: bool, reason: str, *,
    reason_code: str | None = None, decision: str | None = None,
) -> None:
    """Record one hard check. With a ``reason_code`` the operator text is the plain sentence
    first and the code after, "(reason code: X)" (the P20 / format), and the code is
    also stored on its own. The operator text carries no decision number; ``decision`` is
    stored as its own field on a failed check."""

    if reason_code:
        reason = f"{reason} (reason code: {reason_code})"
    checks[name] = {"status": "passed" if passed else "failed", "reason": None if passed else reason}
    if not passed:
        if reason_code:
            checks[name]["reason_code"] = reason_code
        if decision:
            checks[name]["decision"] = decision
        failures.append(reason)


def _check_live_corrupt_card_row_copies(checks: dict, failures: list[str], epoch_records: list[dict]) -> None:
    """P:115 "every channel valid" on the live stream (pm577), policy v8 (pm623).

    A live row that is an exact radio copy of a card row the P:184 detector flags as corrupt
    (``eeg/operational_qc/live_corrupt_copies.py``: found from card evidence by the pairing
    identity, no amplitude threshold) is repaired in memory by the extraction when it is isolated
    (``repair_live_copies``) and is listed on the passed check. A retained live epoch holding two
    or more copied rows in a row fails (``live_consecutive_corrupt_copies``; the pair is
    re-recorded). The epoch's list carries each run touching it whole, also its rows past the
    epoch edge (``automation._epoch_source``, PM ruling pm630, as the card rule). Evidence with no list for an epoch was not checked and fails closed. Live sample
    losses are not judged here (P:115, P:186).
    """

    lists = [item.get("wireless", {}).get(LIVE_COPIES_KEY) for item in epoch_records]
    unchecked = [item.get("index") for item, value in zip(epoch_records, lists) if not isinstance(value, list)]
    found = [
        (item.get("index"), copy)
        for item, value in zip(epoch_records, lists) if isinstance(value, list)
        for copy in value
    ]
    in_a_row = [
        (item.get("index"), run)
        for item, value in zip(epoch_records, lists) if isinstance(value, list)
        for run in consecutive_runs(copy.get("wireless_row_index") for copy in value)
        if len(run) >= 2
    ]
    if unchecked:
        reason = (
            "Live copies of corrupt card rows were not checked for retained epoch(s) "
            + ", ".join(str(index) for index in unchecked[:10])
            + (" and more" if len(unchecked) > 10 else "")
        )
    elif in_a_row:
        reason = "Every channel valid fails on the live stream: " + "; ".join(
            f"epoch {index}, live rows {', '.join(str(row) for row in run)} are {len(run)} copies of "
            "corrupt card rows in a row and cannot be repaired from their neighbours"
            for index, run in in_a_row[:10]
        ) + (f"; and {len(in_a_row) - 10} more" if len(in_a_row) > 10 else "") + ". The pair is re-recorded"
    elif not epoch_records:
        reason = "No retained epoch to check for live copies of corrupt card rows"
    else:
        reason = ""
    _check(checks, failures, LIVE_COPIES_CHECK, bool(epoch_records) and not unchecked and not in_a_row,
           reason, reason_code=LIVE_CONSECUTIVE_COPIES_REASON_CODE if in_a_row and not unchecked else None)
    # every copy found in a retained epoch, listed on the check (the extraction repairs each
    # isolated one and lists the repair; a run of two or more fails the check above)
    checks[LIVE_COPIES_CHECK]["repaired_live_copies"] = [
        {"epoch": index, **{key: copy.get(key) for key in ("wireless_row_index", "chip", "sd_line_number", "sd_counter")}}
        for index, copy in found
    ]


def _judge_display_rate_limit(
    threshold_checks: dict, failures: list[str], verdict: dict, signed_limit: dict | None,
) -> None:
    """Quality limit 16 (pm262): judged like the other fifteen, in ``threshold_checks``.

    Observed: the largest |Run-mean board-clock rate - declared rate| over the conditions
    measured; threshold: the signed quality-limits record's display-rate limit as this Main
    attempt froze it (``signed_limit``, decision of 2026-11-29), ``le`` (exactly the limit
    passes, pm261). No observed value (no measured rate, no board rate against the host, an
    invalid declared record) or no signed limit fails the limit, as a missing value fails rows 1-15.
    """

    rows = verdict.get("measured_by_condition") or {}
    observed = (
        max(round(abs(float(row["deviation_hz"])), DISPLAY_RATE_COMPARISON_DECIMALS) for row in rows.values())
        if rows else None
    )
    passed = verdict.get("status") == "passed" and observed is not None and signed_limit is not None
    threshold_checks[DISPLAY_RATE_LIMIT_KEY] = {
        "status": "passed" if passed else "failed",
        "observed": observed,
        "threshold": dict(signed_limit) if signed_limit is not None else None,
        "source": DISPLAY_RATE_LIMIT_SOURCE,
        "reason": None if passed else verdict.get("reason"),
        "reason_code": None if passed else verdict.get("reason_code"),
    }
    if not passed:
        failures.append(f"Approved threshold failed: {DISPLAY_RATE_LIMIT_KEY}")


def _lost_onset_count(evidence: dict) -> int | None:
    """The number of lost condition onsets when the Run signature is ``matched_incomplete`` for that
    reason and the evidence says whether the attach allows the loss (``lost_onset_attachable``)."""

    lost = evidence.get("lost_condition_onset_count")
    if (
        evidence.get("run_signature_state") == "matched_incomplete"
        and isinstance(lost, int)
        and not isinstance(lost, bool)
        and lost > 0
        and isinstance(evidence.get("lost_onset_attachable"), bool)
    ):
        return lost
    return None


def _check_run_signature(checks: dict, failures: list[str], evidence: dict) -> None:
    passed = (
        evidence.get("run_signature_complete") is True
        and evidence.get("run_signature_unambiguous") is True
    )
    lost = _lost_onset_count(evidence)
    if lost is not None:
        missing = (
            f"Lost onset: {lost} of the 96 condition-onset markers "
            f"{'is' if lost == 1 else 'are'} missing from the SD card file."
        )
        if evidence["lost_onset_attachable"] is True:
            # a loss the attach allows gets its own sentence and reason code.
            _check(
                checks, failures, "run_signature", passed,
                f"{missing} A lost onset is allowed for "
                "linking the SD file only, so this Run does not pass and its pair is re-recorded",
                reason_code=LOST_ONSET_REASON_CODE, decision="D-134",
            )
        else:
            # A loss the attach refuses : the "allowed for linking" sentence would be false.
            _check(
                checks, failures, "run_signature", passed,
                f"{missing} An SD file with this loss is not accepted for linking either, so this "
                "Run does not pass and its pair is re-recorded",
                reason_code=LOST_ONSET_NOT_ATTACHABLE_REASON_CODE, decision="D-103",
            )
        return
    _check(checks, failures, "run_signature", passed, "Run signature is incomplete or ambiguous")


def _check_extraction_feasibility(checks: dict, failures: list[str], evidence: dict) -> None:
    """a Run the extraction would refuse, or that fails the floor, fails QC here.

    The evidence block is made by ``eeg.extraction.feasibility.assess_run_feasibility``, the
    same code the extraction runs; nothing is re-decided here.
    """

    block = evidence.get("extraction_feasibility")
    block = block if isinstance(block, dict) else {}
    refusal = block.get("refusal") if isinstance(block.get("refusal"), dict) else None
    extractable = block.get("extractable") is True and refusal is None
    if refusal is not None:
        code = str(refusal.get("reason_code") or EXTRACTION_FEASIBILITY_ABSENT_REASON_CODE)
        reason = (
            "The Run cannot be extracted for analysis, so it does not pass and its pair is "
            f"re-recorded: {without_decision_numbers(refusal.get('message') or 'no reason was recorded')}"
        )
    else:
        code = EXTRACTION_FEASIBILITY_ABSENT_REASON_CODE
        reason = "The check that the Run can be extracted for analysis is absent from the QC evidence"
    _check(checks, failures, "extraction_feasibility", extractable, reason, reason_code=code, decision="D-135")

    floor = block.get("sd_epoch_floor") if isinstance(block.get("sd_epoch_floor"), dict) else None
    if not extractable:
        # No slices were placed, so the floor could not be counted; the check above says why.
        checks["sd_epoch_floor"] = {"status": "not_evaluable", "reason": None}
        return
    if floor is None or not isinstance(floor.get("run_counts"), bool):
        _check(checks, failures, "sd_epoch_floor", False,
               "The count of SD windows lost to corrupt card rows is absent from the QC evidence",
               reason_code=SD_EPOCH_FLOOR_ABSENT_REASON_CODE, decision="D-135")
        return
    worst = [
        f"{condition} Hz: {item.get('sd_epochs_lost')}"
        for condition, item in sorted((floor.get("per_condition") or {}).items(), key=lambda kv: int(kv[0]))
        if isinstance(item, dict) and item.get("within_floor") is False
    ]
    _check(
        checks, failures, "sd_epoch_floor",
        floor["run_counts"] is True and block.get("feasible") is True,
        "A condition loses more than "
        f"{floor.get('max_sd_epochs_lost_per_condition')} of its 24 SD windows to corrupt card rows "
        f"({'; '.join(worst) or 'see the evidence'}), so the Run does not count and its pair is "
        "re-recorded",
        reason_code=SD_EPOCH_FLOOR_REASON_CODE, decision="D-135",
    )


def _study_approved_candidate(
    candidate: dict | None,
    approval: dict | None,
    *,
    kind: str,
) -> bool:
    if not isinstance(candidate, dict) or not isinstance(approval, dict):
        return False
    if approval.get("kind") != kind or approval.get("current") is not True:
        return False
    if not approval.get("approval_id"):
        return False
    if kind == "impedance_method":
        return bool(
            approval.get("method_id") == candidate.get("method_id")
            and approval.get("candidate_digest") == candidate.get("digest")
        )
    return bool(
        approval.get("policy_id") == candidate.get("policy_id")
        and approval.get("candidate_digest") == candidate.get("digest")
        and isinstance(approval.get("approved_values"), dict)
    )


def _validate_attempt_authorities(value: dict | None) -> dict:
    if not isinstance(value, dict):
        raise MainRunOperationalQCError("Attempt-bound operational authorities are absent")
    if value.get("schema_version") != "main_attempt_operational_authorities.v3":
        raise MainRunOperationalQCError("Attempt-bound authority schema is invalid")
    unsigned = {key: item for key, item in value.items() if key != "authority_set_digest"}
    if value.get("authority_set_digest") != canonical_json_sha256(unsigned):
        raise MainRunOperationalQCError("Attempt-bound authority digest mismatch")
    # stage 2: the threshold set is built straight
    # from config/study_config.yaml plus this module's own constant
    # direction/unit table (eeg.operational_qc.thresholds.build_threshold_set)
    # -- there is no separate "operational_qc_policy" investigator-approval
    # record to cross-check any more (the legacy approve_operational_qc
    # writer and its InvestigatorValidationService kind are deleted; see
    # eeg/investigator_validation.py's disposition note). The threshold
    # set's own config_fingerprint must still match this snapshot's own
    # frozen config_fingerprint -- both are read from the same
    # eeg.study_config.fingerprint call at Arm time, so they can only
    # diverge if one side of the snapshot was hand-edited.
    threshold = validate_operational_threshold_authority(
        value.get("operational_qc_thresholds")
    )
    if threshold.get("config_fingerprint") != value.get("config_fingerprint"):
        raise MainRunOperationalQCError("Frozen operational QC config fingerprint mismatch")
    method = validate_impedance_method_authority(
        value.get("impedance_measurement_method")
    )
    phantom = validate_phantom_impedance_policy(value.get("phantom_contact_policy"))
    if not _study_approved_candidate(
        method, value.get("impedance_method_approval"), kind="impedance_method"
    ) and method.get("status") != "approved":
        raise MainRunOperationalQCError("Frozen impedance method approval mismatch")
    if not _study_approved_candidate(
        phantom,
        value.get("phantom_contact_policy_approval"),
        kind="phantom_contact_policy",
    ) and phantom.get("status") != "approved":
        raise MainRunOperationalQCError("Frozen phantom policy approval mismatch")
    duration = value.get("approved_refresh_stabilization_s")
    settling = value.get("refresh_settling_approval") or {}
    if (
        not isinstance(duration, (int, float))
        or isinstance(duration, bool)
        or not math.isfinite(float(duration))
        or float(duration) <= 0
        or float(settling.get("approved_value_s") or 0) != float(duration)
        or settling.get("current") is not True
        or not settling.get("approval_id")
    ):
        raise MainRunOperationalQCError("Frozen refresh-settling approval mismatch")
    technical = value.get("technical_validation_set") or {}
    if (
        technical.get("kind") != "technical_validation_set"
        or technical.get("current") is not True
        or not technical.get("approval_id")
    ):
        raise MainRunOperationalQCError("The frozen signature's validation items are invalid")
    selected = set((technical.get("selected_records") or {}).values())
    exact_components = {
        (value.get("impedance_method_approval") or {}).get("approval_id"),
        (value.get("phantom_contact_policy_approval") or {}).get("approval_id"),
        settling.get("approval_id"),
    }
    if not exact_components.issubset(selected):
        raise MainRunOperationalQCError(
            "The frozen signature's validation items do not bind the exact approvals"
        )
    return value


def evaluate_main_run_operational_qc(
    evidence: dict,
    *,
    expected_slot: dict,
    threshold_authority: dict | None = None,
    phantom_impedance_authority: dict | None = None,
    impedance_method_authority: dict | None = None,
    phantom_policy_approval: dict | None = None,
    impedance_method_approval: dict | None = None,
    allow_test_only_authority: bool = False,
    allow_test_only_phantom_policy: bool = False,
    allow_test_only_impedance_method: bool = False,
    isolated_test: bool = False,
) -> dict:
    """Evaluate hard invariants first, then approved numerical thresholds."""

    if not isinstance(evidence, dict):
        raise MainRunOperationalQCError("Main Run QC evidence must be an object")
    try:
        canonical_json_bytes(evidence)
    except (TypeError, ValueError) as exc:
        raise MainRunOperationalQCError("Main Run QC evidence must be finite canonical JSON") from exc

    checks: dict[str, dict] = {}
    failures: list[str] = []
    warnings: list[str] = []
    identity = evidence.get("identity") if isinstance(evidence.get("identity"), dict) else {}
    candidate_policy = phantom_impedance_authority
    candidate_method = impedance_method_authority
    expected_number = int(expected_slot["run_number"])
    expected_slot_id = str(expected_slot["run_slot_id"])
    expected_sequence = list(expected_slot.get("flat_sequence") or [])
    simple_identity = (
        identity.get("run_id") == f"run_{expected_number:03d}"
        and isinstance(identity.get("attempt_id"), str)
        and str(identity.get("attempt_id")).startswith("attempt_")
    )
    expected_formal_slot = f"run_{expected_number:03d}" if simple_identity else expected_slot_id

    if evidence.get("required_upstream_evidence_available") is False:
        return {
            "schema_version": "main_run_operational_qc.v1",
            "policy_id": POLICY_ID,
            "run_id": identity.get("run_id"),
            "attempt_id": identity.get("attempt_id"),
            "formal_slot": expected_slot_id,
            "slot_number": expected_number,
            "purpose": identity.get("purpose"),
            "frozen_sequence_identity": identity.get("sequence_digest"),
            "acquisition_core_identity": identity.get("acquisition_core_identity"),
            "source_bundle_identity": identity.get("run_bundle_identity"),
            "run_extraction_identity": identity.get("run_extraction_identity"),
            "threshold_authority": "absent",
            "phantom_contact_policy": (
                {
                    "policy_id": candidate_policy["policy_id"],
                    "digest": candidate_policy["digest"],
                    "status": candidate_policy["status"],
                } if isinstance(candidate_policy, dict) else {"status": "absent"}
            ),
            "impedance_measurement_method": (
                {
                    "method_id": candidate_method["method_id"],
                    "digest": candidate_method["digest"],
                    "status": candidate_method["status"],
                } if isinstance(candidate_method, dict) else {"status": "absent"}
            ),
            "hard_invariant_checks": {
                "upstream_evidence": {
                    "status": "not_evaluable",
                    "reason": evidence.get("not_evaluable_reason")
                    or "Required sealed upstream QC evidence is unavailable",
                }
            },
            "threshold_checks": {},
            "blocking_failures": [],
            "blockers": [evidence.get("not_evaluable_reason") or "Required sealed upstream QC evidence is unavailable"],
            "warnings": [],
            "summary": {"epochs": 0, "conditions": {}, "wireless_samples_exact": False, "sd_samples_exact": False, "channels": 0},
            "overall_status": "not_evaluable",
            "scientific_analysis_generated": False,
        }

    prohibited = sorted(
        path for path in _walk_keys(evidence)
        if any(token in path.lower() for token in PROHIBITED_TOKENS)
    )
    _check(checks, failures, "scientific_output_exclusion", not prohibited,
           "Scientific result fields are prohibited in operational QC")
    _check(checks, failures, "purpose", identity.get("purpose") == "MAIN_EXPERIMENT",
           "Purpose is not exactly MAIN_EXPERIMENT")
    _check(checks, failures, "attempt_identity",
           isinstance(identity.get("run_id"), str) and bool(identity.get("run_id"))
           and (
               identity.get("attempt_id") == identity.get("run_id")
               or simple_identity
           ),
           "Run and attempt identity is incomplete or inconsistent")
    try:
        observed_slot_number = int(identity.get("slot_number"))
    except (TypeError, ValueError):
        observed_slot_number = None
    _check(checks, failures, "formal_slot_identity",
           identity.get("formal_slot") == expected_formal_slot and observed_slot_number == expected_number,
           "Attempt does not belong to the authoritative current formal slot")
    _check(checks, failures, "frozen_sequence_identity",
           identity.get("sequence_digest") == expected_slot.get("sequence_digest")
           and identity.get("allocation_slot_entry_digest") == expected_slot.get("allocation_slot_entry_digest"),
           "Frozen sequence identity does not match the authoritative slot")
    _check(checks, failures, "reversal_relationship",
           identity.get("reversal_pair_id") == expected_slot.get("reversal_pair_id")
           and identity.get("reversal_role") == expected_slot.get("reversal_role")
           and evidence.get("reversal_verified") is True,
           "Odd/even reversal relationship is invalid")
    _check_run_signature(checks, failures, evidence)
    _check(checks, failures, "publication_source_identities",
           (
               isinstance(identity.get("run_manifest_ref"), str)
               and bool(identity.get("run_manifest_ref"))
               and evidence.get("raw_inventory_verified") is True
           ) if simple_identity else all(
               isinstance(identity.get(key), str) and bool(identity.get(key))
               for key in ("acquisition_core_identity", "run_bundle_identity", "run_extraction_identity")
           ),
           "Acquisition-core, Run-bundle, or Run-extraction identity is absent")
    _check(checks, failures, "slot_unaccepted",
           evidence.get("accepted_run_already_exists") is False,
           "Another Run is already accepted for the formal slot")

    # before the per-epoch checks, so its reason leads when no slice could be placed.
    _check_extraction_feasibility(checks, failures, evidence)

    epochs = evidence.get("epochs") if isinstance(evidence.get("epochs"), list) else []
    epoch_records = []
    for item in epochs:
        record = dict(item) if isinstance(item, dict) else {}
        for source in ("wireless", "sd"):
            if not isinstance(record.get(source), dict):
                record[source] = {}
        epoch_records.append(record)
    indices = [item.get("index") for item in epoch_records]
    conditions = [item.get("condition_hz") for item in epoch_records]
    _check(checks, failures, "epoch_count", len(epochs) == 96,
           f"Expected 96 retained epochs; observed {len(epochs)}")
    _check(checks, failures, "epoch_identity",
           indices == list(range(1, 97)),
           "Retained epoch identities are duplicated, missing, or out of order")
    _check(checks, failures, "condition_balance",
           {rate: conditions.count(rate) for rate in EXPECTED_CONDITIONS} == EXPECTED_CONDITIONS,
           "Retained condition counts are not exactly 24/24/24/24")
    _check(checks, failures, "condition_order", conditions == expected_sequence,
           "Retained condition order does not match the frozen slot sequence")

    wireless_counts = [item.get("wireless", {}).get("sample_count") for item in epoch_records]
    sd_counts = [item.get("sd", {}).get("sample_count") for item in epoch_records]
    _check(checks, failures, "wireless_sample_counts",
           len(wireless_counts) == 96 and all(value == 1250 for value in wireless_counts),
           "One or more retained epochs does not contain exactly 1,250 Wireless samples")
    _check(checks, failures, "sd_sample_counts",
           len(sd_counts) == 96 and all(value == 2500 for value in sd_counts),
           "One or more retained epochs does not contain exactly 2,500 SD samples")
    _check(checks, failures, "wireless_channels",
           bool(epoch_records) and all(item.get("wireless", {}).get("channels") == EXPECTED_CHANNELS for item in epoch_records),
           "Wireless retained data does not contain CH1–CH16 exactly")
    _check(checks, failures, "sd_channels",
           bool(epoch_records) and all(item.get("sd", {}).get("channels") == EXPECTED_CHANNELS for item in epoch_records),
           "SD retained data does not contain CH1–CH16 exactly")
    _check(checks, failures, "numeric_finite_values",
           bool(epoch_records) and all(item.get(source, {}).get("finite") is True for item in epoch_records for source in ("wireless", "sd")),
           "Retained Wireless or SD values are nonnumeric or nonfinite")
    _check(checks, failures, "prohibited_placeholders",
           bool(epoch_records) and all(item.get(source, {}).get("prohibited_placeholders") == 0 for item in epoch_records for source in ("wireless", "sd")),
           "Retained evidence contains a prohibited placeholder")
    _check(checks, failures, "duplicate_rows",
           bool(epoch_records) and all(item.get(source, {}).get("duplicate_rows") == 0 for item in epoch_records for source in ("wireless", "sd")),
           "Retained evidence contains duplicate persisted or selected rows")
    _check(checks, failures, "packet_continuity",
           bool(epoch_records) and all(item.get("wireless", {}).get("unrecoverable_gaps") == 0 for item in epoch_records),
           "An unrecoverable Wireless packet gap affects a retained epoch")
    _check(checks, failures, "sd_continuity",
           bool(epoch_records) and all(item.get("sd", {}).get("unrecoverable_gaps") == 0 for item in epoch_records),
           "An unrecoverable SD row gap affects a retained epoch")
    _check(checks, failures, "rails_and_saturation",
           bool(epoch_records) and all(item.get(source, {}).get("rail_or_saturation") is False for item in epoch_records for source in ("wireless", "sd")),
           "A rail or saturation event affects retained evidence")
    _check_live_corrupt_card_row_copies(checks, failures, epoch_records)
    sd_source = evidence.get("sd_source") if isinstance(evidence.get("sd_source"), dict) else {}
    _check(checks, failures, "sd_source_integrity",
           sd_source.get("attached") is True and sd_source.get("bytes_verified") is True and sd_source.get("digest_verified") is True,
           "Original SD source bytes or digest are unavailable or invalid")

    markers = evidence.get("markers") if isinstance(evidence.get("markers"), dict) else {}
    marker_ok = all(markers.get(key) is True for key in (
        "run_start_valid", "run_end_valid", "condition_events_complete",
        "event_ids_complete", "run_identity_matches",
        "no_conflicting_valid_frame", "unambiguous",
    ))
    _check(checks, failures, "markers", marker_ok,
           "Marker evidence is incomplete, conflicting, or ambiguous")
    synchronization = (
        evidence.get("synchronization_evidence")
        if isinstance(evidence.get("synchronization_evidence"), dict)
        else {}
    )
    synchronization_ok = all(synchronization.get(key) is True for key in (
        "affine_fit_available", "anchors_present", "epoch_boundaries_unambiguous",
        "sd_alignment_complete_without_conflicts",
    ))
    _check(checks, failures, "synchronization_evidence", synchronization_ok,
           "Synchronization evidence is structurally incomplete or ambiguous")
    refresh = evidence.get("refresh_evidence") if isinstance(evidence.get("refresh_evidence"), dict) else {}
    refresh_ok = all(refresh.get(key) is True for key in (
        "requests_present", "webxr_completion_present", "adb_active_mode_present",
        "screenshots_present", "white_scene_restored", "readiness_before_retained_start",
        "no_post_start_operations", "retained_adherence_complete",
        "evidence_overlay_hidden_acknowledged", "retained_window_rule_current",
    ))
    _check(checks, failures, "refresh_evidence_structure", refresh_ok,
           "Required refresh, retained adherence, screenshot, restoration, evidence-panel hide "
           "confirmation, or pre-retained readiness evidence is absent")
    # pm256 (F) / pm262 / pm258: the headset rate on the board clock, from the Run's board rate
    # against the host (host_placement.board_rate_hz_vs_host; never the card fit), against the
    # declared display rates -- the sixteenth quality limit, judged below with the other
    # fifteen. Evidence with no block is judged on the other fifteen only. A stored block of an
    # earlier schema (only unreleased development software wrote one) has no compatibility
    # branch: it is re-judged by the current rule, and such a development Run must be
    # quality-checked again.
    # Decision of 2026-11-29: the limit is the signed quality-limits record's, as the frozen
    # threshold set carries it (no valid set, or a set frozen from a record made before the
    # limit was kept in it: no signed limit, and the verdict fails closed).
    board_rates_verdict = None
    signed_limit = None
    if isinstance(evidence.get("board_clock_display_rates"), dict):
        if threshold_authority is not None:
            try:
                signed_limit = signed_display_rate_limit(validate_operational_threshold_authority(
                    threshold_authority, allow_test_only=allow_test_only_authority, isolated_test=isolated_test,
                ))
            except ThresholdAuthorityError:
                signed_limit = None  # the threshold section below names the refusal
        board_rates_verdict = evaluate_board_clock_display_rates(
            evidence["board_clock_display_rates"],
            limit_hz=signed_limit["value"] if signed_limit is not None else None,
        )

    scans = (
        evidence.get("phantom_impedance_scans")
        if isinstance(evidence.get("phantom_impedance_scans"), dict)
        else {}
    )
    phantom_qc = None
    phantom_error = None
    try:
        if candidate_policy is None:
            raise PhantomImpedancePolicyError("Watermelon-phantom contact policy is absent")
        phantom_qc = evaluate_phantom_impedance_pair(
            scans.get("preflight"),
            scans.get("postflight"),
            candidate_policy,
            expected_run_identity=str(identity.get("run_id") or ""),
            expected_attempt_identity=str(identity.get("attempt_id") or ""),
            allow_test_only=allow_test_only_phantom_policy,
            isolated_test=isolated_test,
            method_authority=candidate_method,
            method_approval=impedance_method_approval,
            approved_thresholds=(phantom_policy_approval or {}).get(
                "approved_values"
            ),
        )
    except (PhantomImpedancePolicyError, PhantomImpedanceScanError) as exc:
        phantom_error = str(exc)
    _check(
        checks,
        failures,
        "phantom_impedance_evidence",
        phantom_qc is not None,
        phantom_error or "Complete sealed preflight and postflight phantom scans are absent",
    )
    _check(
        checks,
        failures,
        "phantom_impedance_qc",
        phantom_qc is not None and phantom_qc["passed"] is True,
        "; ".join(
            (phantom_qc or {}).get("hard_failure_reasons")
            or ["Phantom contact QC is not evaluable"]
        ),
    )

    publications = (
        evidence.get("publication_integrity")
        if isinstance(evidence.get("publication_integrity"), dict)
        else {}
    )
    publication_ok = (
        all(publications.get(key) is True for key in (
            "run_manifest_valid", "raw_files_present", "byte_sizes_verified",
            "sha256_verified", "source_references_resolve",
        ))
        if simple_identity else all(publications.get(key) is True for key in (
            "acquisition_core_verified", "run_bundle_verified", "run_extraction_verified",
            "inventories_verified", "source_references_resolve", "byte_sizes_verified",
            "sha256_verified", "canonical_registration_resolved", "not_corrupt_or_quarantined",
        ))
    )
    _check(checks, failures, "publication_integrity", publication_ok,
           "Acquisition, bundle, extraction, inventory, source, or seal verification failed")

    threshold_checks: dict[str, dict] = {}
    threshold_identity = None
    phantom_policy_identity = (
        {
            "policy_id": candidate_policy["policy_id"],
            "digest": candidate_policy["digest"],
            "status": candidate_policy["status"],
        }
        if isinstance(candidate_policy, dict)
        else None
    )
    threshold_blockers: list[str] = []
    method_identity = (
        {
            "method_id": candidate_method["method_id"],
            "digest": candidate_method["digest"],
            "status": candidate_method["status"],
        }
        if isinstance(candidate_method, dict)
        else {"status": "absent"}
    )
    try:
        approved_method = validate_impedance_method_authority(
            candidate_method,
            require_approved=False,
            allow_test_only=allow_test_only_impedance_method,
            isolated_test=isolated_test,
        )
        method_identity = {
            "method_id": approved_method["method_id"],
            "digest": approved_method["digest"],
            "status": approved_method["status"],
            "approval_id": (impedance_method_approval or {}).get("approval_id"),
        }
        if (
            approved_method["status"] != "approved"
            and not _study_approved_candidate(
                approved_method, impedance_method_approval, kind="impedance_method"
            )
        ):
            raise ImpedanceMethodAuthorityError(
                "Approved impedance measurement method is absent"
            )
    except ImpedanceMethodAuthorityError:
        threshold_blockers.append("Approved impedance measurement method is absent")
    if not failures:
        try:
            approved_phantom = validate_phantom_impedance_policy(
                candidate_policy,
                require_approved=False,
                allow_test_only=allow_test_only_phantom_policy,
                isolated_test=isolated_test,
            )
            phantom_policy_identity = {
                "policy_id": approved_phantom["policy_id"],
                "digest": approved_phantom["digest"],
                "status": approved_phantom["status"],
                "approval_id": (phantom_policy_approval or {}).get("approval_id"),
            }
            if (
                approved_phantom["status"] != "approved"
                and not _study_approved_candidate(
                    approved_phantom,
                    phantom_policy_approval,
                    kind="phantom_contact_policy",
                )
            ):
                raise PhantomImpedancePolicyError(
                    "Approved watermelon-phantom contact policy is absent"
                )
        except PhantomImpedancePolicyError:
            threshold_blockers.append(
                "Approved watermelon-phantom contact policy is absent"
            )
        if threshold_authority is None:
            threshold_blockers.append("Approved operational QC threshold authority is absent")
        else:
            try:
                authority = validate_operational_threshold_authority(
                    threshold_authority,
                    allow_test_only=allow_test_only_authority,
                    isolated_test=isolated_test,
                )
                threshold_identity = {
                    "authority_digest": authority["authority_digest"],
                    "schema_version": authority["schema_version"],
                    "source": authority["source"],
                    "config_fingerprint": authority["config_fingerprint"],
                }
                metrics = evidence.get("threshold_metrics") or {}
                if not isinstance(metrics, dict):
                    metrics = {}
                observed_by_threshold = {
                    "sync_anchors_min_count": metrics.get("valid_synchronization_anchors"),
                    "anchor_temporal_span_min_s": metrics.get("anchor_temporal_span_s"),
                    "effective_sd_rate_min_hz": metrics.get("effective_sd_rate_hz"),
                    "effective_sd_rate_max_hz": metrics.get("effective_sd_rate_hz"),
                    "absolute_drift_max_ppm": metrics.get("absolute_drift_ppm"),
                    "residual_rms_max_s": metrics.get("residual_rms_s"),
                    "median_absolute_residual_max_s": metrics.get("median_absolute_residual_s"),
                    "p95_absolute_residual_max_s": metrics.get("p95_absolute_residual_s"),
                    "absolute_residual_max_s": metrics.get("maximum_absolute_residual_s"),
                    "changed_rate_boundary_timeout_max_s": metrics.get("maximum_changed_rate_boundary_s"),
                    "same_rate_boundary_timeout_max_s": metrics.get("maximum_same_rate_boundary_s"),
                    "adb_verification_timeout_max_s": metrics.get("maximum_adb_verification_s"),
                    "screenshot_timeout_max_s": metrics.get("maximum_screenshot_s"),
                    "marker_timestamp_readiness_timeout_max_s": metrics.get("marker_timestamp_readiness_s"),
                    "post_restoration_settling_interval_min_s": metrics.get("post_restoration_settling_s"),
                }
                for name in REQUIRED_THRESHOLDS:
                    observed = observed_by_threshold[name]
                    valid = isinstance(observed, (int, float)) and not isinstance(observed, bool) and math.isfinite(observed)
                    passed = valid and threshold_comparison_passes(float(observed), authority["thresholds"][name])
                    threshold_checks[name] = {
                        "status": "passed" if passed else "failed",
                        "observed": observed,
                        "threshold": authority["thresholds"][name],
                    }
                    if not passed:
                        failures.append(f"Approved threshold failed: {name}")
                if board_rates_verdict is not None:
                    _judge_display_rate_limit(
                        threshold_checks, failures, board_rates_verdict, signed_display_rate_limit(authority),
                    )
            except ThresholdAuthorityError as exc:
                threshold_blockers.append(str(exc))

    status = (
        "failed" if failures
        else "blocked_pending_thresholds" if threshold_blockers
        else "passed" if threshold_identity is not None
        else "not_evaluable"
    )
    result = {
        "schema_version": "main_run_operational_qc.v1",
        "policy_id": POLICY_ID,
        "run_id": identity.get("run_id"),
        "attempt_id": identity.get("attempt_id"),
        "formal_slot": expected_formal_slot,
        "slot_number": expected_number,
        "purpose": identity.get("purpose"),
        "frozen_sequence_identity": identity.get("sequence_digest"),
        "acquisition_core_identity": identity.get("acquisition_core_identity"),
        "source_bundle_identity": identity.get("run_bundle_identity"),
        "run_extraction_identity": identity.get("run_extraction_identity"),
        "threshold_authority": threshold_identity or "absent",
        "phantom_contact_policy": phantom_policy_identity or {
            "status": (candidate_policy or {}).get("status", "absent")
        },
        "phantom_impedance_qc": phantom_qc,
        "impedance_measurement_method": method_identity,
        "hard_invariant_checks": checks,
        "threshold_checks": threshold_checks,
        "blocking_failures": failures,
        "blockers": threshold_blockers,
        "warnings": warnings,
        "summary": {
            "epochs": len(epochs),
            "conditions": {str(rate): conditions.count(rate) for rate in EXPECTED_CONDITIONS},
            "wireless_samples_exact": checks["wireless_sample_counts"]["status"] == "passed",
            "sd_samples_exact": checks["sd_sample_counts"]["status"] == "passed",
            "channels": 16 if checks["wireless_channels"]["status"] == checks["sd_channels"]["status"] == "passed" else 0,
        },
        "overall_status": status,
        "scientific_analysis_generated": False,
    }
    if board_rates_verdict is not None:
        result["board_clock_display_rates"] = board_rates_verdict
    return result


def _artifact(path: Path, root: Path) -> dict:
    return {
        "relative_path": path.relative_to(root).as_posix(),
        "byte_size": path.stat().st_size,
        "byte_sha256": file_sha256(path),
    }


def _simple_attempt_dir(data_root: str | Path, run_id: str, attempt_id: str) -> Path | None:
    candidate = Path(data_root) / "experiment1" / "main" / str(run_id) / str(attempt_id)
    return candidate if is_simple_run_manifest(candidate) else None


def _simple_qc_record(
    *,
    attempt_dir: Path,
    evidence: dict,
    result: dict,
    threshold_authority: dict | None,
    phantom_authority: dict | None,
    impedance_method_authority: dict | None,
    phantom_policy_approval: dict | None,
    impedance_method_approval: dict | None,
    attempt_authorities: dict | None,
) -> dict:
    store = ResearchProvenanceStore(attempt_dir.parents[3])
    manifest = store.load(attempt_dir)
    raw = verify_raw_inventory(attempt_dir, manifest, trust_unchanged_files=False)
    authorities = {
        "operational_qc_thresholds": (
            threshold_authority.get("authority_digest") if threshold_authority else None
        ),
        "phantom_impedance_policy": (
            phantom_authority.get("digest") if phantom_authority else None
        ),
        "impedance_measurement_method": (
            impedance_method_authority.get("digest") if impedance_method_authority else None
        ),
        "phantom_contact_policy_approval": (
            phantom_policy_approval.get("approval_id") if phantom_policy_approval else None
        ),
        "impedance_method_approval": (
            impedance_method_approval.get("approval_id") if impedance_method_approval else None
        ),
        "attempt_authority_set": (
            attempt_authorities.get("authority_set_digest") if attempt_authorities else None
        ),
    }
    return {
        "schema_version": QC_SCHEMA,
        "run_id": result["run_id"],
        "attempt_id": result["attempt_id"],
        "purpose": result["purpose"],
        "evaluated_at": _now(),
        "evaluator_version": POLICY_ID,
        "input_manifest": "run_manifest.json",
        "raw_checksums": [
            {"relative_path": item["relative_path"], "byte_size": item["byte_size"], "sha256": item["sha256"]}
            for item in raw
        ],
        "hard_invariant_checks": result["hard_invariant_checks"],
        "threshold_checks": result["threshold_checks"],
        "impedance": result.get("phantom_impedance_qc"),
        "warnings": list(result.get("warnings") or []),
        "errors": list(result.get("blocking_failures") or result.get("blockers") or []),
        "overall_status": result["overall_status"],
        "exclusion_reasons": list(result.get("blocking_failures") or []),
        "reviewer": None,
        "decision_at": None,
        "required_authorities": authorities,
        "authority_records": {
            "operational_qc_thresholds": threshold_authority,
            "phantom_impedance_policy": phantom_authority,
            "impedance_measurement_method": impedance_method_authority,
            "phantom_contact_policy_approval": phantom_policy_approval,
            "impedance_method_approval": impedance_method_approval,
            "attempt_authorities": attempt_authorities,
        },
        "input_evidence": evidence,
        "operational_result": result,
        "scientific_analysis_generated": False,
    }


@always_full_rehash
def publish_main_run_operational_qc(
    *,
    evidence: dict,
    expected_slot: dict,
    data_root: str | Path,
    threshold_authority: dict | None = None,
    phantom_impedance_authority: dict | None = None,
    impedance_method_authority: dict | None = None,
    phantom_policy_approval: dict | None = None,
    impedance_method_approval: dict | None = None,
    attempt_authorities: dict | None = None,
    allow_test_only_authority: bool = False,
    allow_test_only_phantom_policy: bool = False,
    allow_test_only_impedance_method: bool = False,
    isolated_test: bool = False,
) -> dict:
    evidence_identity = evidence.get("identity") if isinstance(evidence, dict) else {}
    existing_simple = _simple_attempt_dir(
        data_root,
        str((evidence_identity or {}).get("run_id") or ""),
        str((evidence_identity or {}).get("attempt_id") or ""),
    )
    if existing_simple is not None and (existing_simple / "qc.json").is_file():
        return verify_main_run_operational_qc(
            existing_simple / "qc.json",
            allow_test_only_authority=allow_test_only_authority,
            allow_test_only_phantom_policy=allow_test_only_phantom_policy,
            allow_test_only_impedance_method=allow_test_only_impedance_method,
            isolated_test=isolated_test,
        )
    resolved_phantom_authority = phantom_impedance_authority
    resolved_method_authority = impedance_method_authority
    result = evaluate_main_run_operational_qc(
        evidence,
        expected_slot=expected_slot,
        threshold_authority=threshold_authority,
        phantom_impedance_authority=resolved_phantom_authority,
        impedance_method_authority=resolved_method_authority,
        phantom_policy_approval=phantom_policy_approval,
        impedance_method_approval=impedance_method_approval,
        allow_test_only_authority=allow_test_only_authority,
        allow_test_only_phantom_policy=allow_test_only_phantom_policy,
        allow_test_only_impedance_method=allow_test_only_impedance_method,
        isolated_test=isolated_test,
    )
    simple_dir = _simple_attempt_dir(
        data_root, str(result.get("run_id") or ""), str(result.get("attempt_id") or "")
    )
    if simple_dir is not None:
        record = _simple_qc_record(
            attempt_dir=simple_dir,
            evidence=evidence,
            result=result,
            threshold_authority=threshold_authority,
            phantom_authority=resolved_phantom_authority,
            impedance_method_authority=resolved_method_authority,
            phantom_policy_approval=phantom_policy_approval,
            impedance_method_approval=impedance_method_approval,
            attempt_authorities=attempt_authorities,
        )
        ResearchProvenanceStore(data_root).write_qc(simple_dir, record)
        return verify_main_run_operational_qc(
            simple_dir / "qc.json",
            allow_test_only_authority=allow_test_only_authority,
            allow_test_only_phantom_policy=allow_test_only_phantom_policy,
            allow_test_only_impedance_method=allow_test_only_impedance_method,
            isolated_test=isolated_test,
        )
    identity = {
        "schema_version": "main_run_operational_qc_identity.v1",
        "policy_id": POLICY_ID,
        "evidence_digest": canonical_json_sha256(evidence),
        "result_digest": canonical_json_sha256(result),
        "threshold_authority_digest": (
            threshold_authority.get("authority_digest") if threshold_authority else None
        ),
        "phantom_impedance_policy_digest": (
            resolved_phantom_authority.get("digest")
            if resolved_phantom_authority else None
        ),
        "impedance_measurement_method_digest": (
            resolved_method_authority.get("digest") if resolved_method_authority else None
        ),
    }
    publication_id = canonical_json_sha256(identity)
    attempt_id = str(result.get("attempt_id") or "")
    if not attempt_id:
        raise MainRunOperationalQCError("QC evidence does not identify an attempt")
    destination = (
        Path(data_root) / "acquisition" / "experiment1.v1"
        / "main_operational_qc" / publication_id.split(":", 1)[1]
    )
    if destination.exists():
        verified = verify_main_run_operational_qc(
            destination,
            allow_test_only_authority=allow_test_only_authority,
            allow_test_only_phantom_policy=allow_test_only_phantom_policy,
            allow_test_only_impedance_method=allow_test_only_impedance_method,
            isolated_test=isolated_test,
        )
        if verified["manifest"]["publication_id"] != publication_id:
            raise MainRunOperationalQCError("Existing QC publication identity mismatch")
        return verified
    destination.mkdir(parents=True, exist_ok=False)
    atomic_write_json(destination / "qc_evidence.v1.json", evidence, canonical=True)
    atomic_write_json(destination / "qc_result.v1.json", result, canonical=True)
    if threshold_authority is not None:
        atomic_write_json(destination / "threshold_authority.v1.json", threshold_authority, canonical=True)
    if resolved_phantom_authority is not None:
        atomic_write_json(
            destination / "phantom_impedance_policy.v1.json",
            resolved_phantom_authority,
            canonical=True,
        )
    if resolved_method_authority is not None:
        atomic_write_json(
            destination / "impedance_measurement_method.v1.json",
            resolved_method_authority,
            canonical=True,
        )
    manifest = {
        "schema_version": "main_run_operational_qc_manifest.v1",
        "publication_id": publication_id,
        "identity": identity,
        "run_id": result["run_id"],
        "attempt_id": attempt_id,
        "formal_slot": result["formal_slot"],
        "overall_status": result["overall_status"],
        "scientific_analysis_generated": False,
        "created_at": _now(),
    }
    atomic_write_json(destination / "qc_manifest.v1.json", manifest, canonical=True)
    artifact_paths = sorted(
        path for path in destination.iterdir() if path.is_file()
    )
    inventory = {
        "schema_version": "main_run_operational_qc_inventory.v1",
        "publication_id": publication_id,
        "artifacts": [_artifact(path, destination) for path in artifact_paths],
    }
    atomic_write_json(destination / "artifact_inventory.v1.json", inventory, canonical=True)
    seal = {
        "schema_version": "main_run_operational_qc_seal.v1",
        "publication_id": publication_id,
        "inventory_digest": canonical_json_sha256(inventory),
        "policy_id": POLICY_ID,
        "overall_status": result["overall_status"],
    }
    seal["seal_digest"] = canonical_json_sha256(seal)
    atomic_write_json(destination / "qc_seal.v1.json", seal, canonical=True)
    return verify_main_run_operational_qc(
        destination,
        allow_test_only_authority=allow_test_only_authority,
        allow_test_only_phantom_policy=allow_test_only_phantom_policy,
        allow_test_only_impedance_method=allow_test_only_impedance_method,
        isolated_test=isolated_test,
    )


def verify_main_run_operational_qc(
    path: str | Path,
    *,
    allow_test_only_authority: bool = False,
    allow_test_only_phantom_policy: bool = False,
    allow_test_only_impedance_method: bool = False,
    isolated_test: bool = False,
    trust_unchanged_files: bool | None = None,
) -> dict:
    root = Path(path)
    simple_qc = root if root.name == "qc.json" else root / "qc.json"
    if simple_qc.is_file() and is_simple_run_manifest(simple_qc.parent):
        try:
            store = ResearchProvenanceStore(simple_qc.parents[4])
            manifest = store.load(simple_qc.parent)
            record = json.loads(simple_qc.read_text(encoding="utf-8"))
            validate_qc_record(record, manifest=manifest)
            verify_raw_inventory(simple_qc.parent, manifest, trust_unchanged_files=trust_unchanged_files)
            if record.get("scientific_analysis_generated") is not False:
                raise ResearchProvenanceError("Scientific output firewall failed")
            result = record["operational_result"]
            if result["overall_status"] != record["overall_status"]:
                raise ResearchProvenanceError("QC result/status mismatch")
            records = record.get("authority_records") or {}
            threshold = records.get("operational_qc_thresholds")
            phantom = records.get("phantom_impedance_policy")
            method = records.get("impedance_measurement_method")
            phantom_approval = records.get("phantom_contact_policy_approval")
            method_approval = records.get("impedance_method_approval")
            attempt_authorities = records.get("attempt_authorities")
            if threshold is not None:
                validate_operational_threshold_authority(
                    threshold, allow_test_only=allow_test_only_authority, isolated_test=isolated_test,
                )
            if phantom is not None:
                validate_phantom_impedance_policy(
                    phantom,
                    require_approved=(
                        result["overall_status"] == "passed"
                        and not _study_approved_candidate(
                            phantom, phantom_approval, kind="phantom_contact_policy"
                        )
                    ),
                    allow_test_only=allow_test_only_phantom_policy, isolated_test=isolated_test,
                )
            if method is not None:
                validate_impedance_method_authority(
                    method,
                    require_approved=(
                        result["overall_status"] == "passed"
                        and not _study_approved_candidate(
                            method, method_approval, kind="impedance_method"
                        )
                    ),
                    allow_test_only=allow_test_only_impedance_method, isolated_test=isolated_test,
                )
            if attempt_authorities is not None:
                _validate_attempt_authorities(attempt_authorities)
                frozen = (
                    (manifest.get("operational_metadata") or {})
                    .get("purpose_snapshot", {})
                    .get("operational_authorities")
                )
                if frozen != attempt_authorities:
                    raise ResearchProvenanceError(
                        "QC authority set is not the exact attempt-bound snapshot"
                    )
        except (
            KeyError, OSError, ValueError, TypeError, json.JSONDecodeError,
            ResearchProvenanceError, ThresholdAuthorityError,
            PhantomImpedancePolicyError, ImpedanceMethodAuthorityError,
        ) as exc:
            raise MainRunOperationalQCError("Operational QC record verification failed") from exc
        identity = manifest["scientific_identity"]
        return {
            "status": "verified",
            "format": "simple_manifest",
            "path": str(simple_qc),
            "manifest": {
                "schema_version": QC_SCHEMA,
                "publication_id": identity["attempt_key"],
                "run_id": identity["run_id"],
                "attempt_id": identity["attempt_id"],
                "overall_status": record["overall_status"],
            },
            "result": result,
            "seal": None,
            "evidence": record["input_evidence"],
            "qc": record,
            "threshold_authority": threshold,
            "phantom_impedance_authority": phantom,
            "impedance_method_authority": method,
            "phantom_policy_approval": phantom_approval,
            "impedance_method_approval": method_approval,
            "attempt_authorities": attempt_authorities,
        }
    try:
        evidence = json.loads((root / "qc_evidence.v1.json").read_text(encoding="utf-8"))
        result = json.loads((root / "qc_result.v1.json").read_text(encoding="utf-8"))
        manifest = json.loads((root / "qc_manifest.v1.json").read_text(encoding="utf-8"))
        inventory = json.loads((root / "artifact_inventory.v1.json").read_text(encoding="utf-8"))
        seal = json.loads((root / "qc_seal.v1.json").read_text(encoding="utf-8"))
        identity = manifest["identity"]
        if identity["evidence_digest"] != canonical_json_sha256(evidence):
            raise ValueError("evidence digest mismatch")
        if identity["result_digest"] != canonical_json_sha256(result):
            raise ValueError("result digest mismatch")
        if manifest["publication_id"] != canonical_json_sha256(identity):
            raise ValueError("publication identity mismatch")
        if manifest["scientific_analysis_generated"] is not False or result["scientific_analysis_generated"] is not False:
            raise ValueError("scientific output firewall failed")
        expected_artifacts = []
        for item in inventory["artifacts"]:
            artifact_path = root / item["relative_path"]
            if item != _artifact(artifact_path, root):
                raise ValueError("artifact inventory mismatch")
            expected_artifacts.append(item)
        if inventory["publication_id"] != manifest["publication_id"]:
            raise ValueError("inventory publication mismatch")
        unsigned_seal = {key: value for key, value in seal.items() if key != "seal_digest"}
        if seal["inventory_digest"] != canonical_json_sha256(inventory) or seal["seal_digest"] != canonical_json_sha256(unsigned_seal):
            raise ValueError("seal mismatch")
        authority_path = root / "threshold_authority.v1.json"
        authority = None
        if authority_path.exists():
            authority = json.loads(authority_path.read_text(encoding="utf-8"))
            validate_operational_threshold_authority(
                authority,
                allow_test_only=allow_test_only_authority,
                isolated_test=isolated_test,
            )
            if identity["threshold_authority_digest"] != authority["authority_digest"]:
                raise ValueError("threshold authority binding mismatch")
        elif result["overall_status"] == "passed":
            raise ValueError("passed QC has no threshold authority")
        phantom_path = root / "phantom_impedance_policy.v1.json"
        phantom_authority = None
        if phantom_path.exists():
            phantom_authority = json.loads(phantom_path.read_text(encoding="utf-8"))
            validate_phantom_impedance_policy(
                phantom_authority,
                require_approved=result["overall_status"] == "passed",
                allow_test_only=allow_test_only_phantom_policy,
                isolated_test=isolated_test,
            )
            if identity["phantom_impedance_policy_digest"] != phantom_authority["digest"]:
                raise ValueError("phantom impedance policy binding mismatch")
            result_policy = result.get("phantom_contact_policy") or {}
            if result_policy.get("digest") != phantom_authority["digest"]:
                raise ValueError("phantom impedance result authority mismatch")
        elif result["overall_status"] == "passed":
            raise ValueError("passed QC has no approved phantom impedance policy")
        method_path = root / "impedance_measurement_method.v1.json"
        method_authority = None
        if method_path.exists():
            method_authority = json.loads(method_path.read_text(encoding="utf-8"))
            validate_impedance_method_authority(
                method_authority,
                require_approved=result["overall_status"] == "passed",
                allow_test_only=allow_test_only_impedance_method,
                isolated_test=isolated_test,
            )
            if identity["impedance_measurement_method_digest"] != method_authority["digest"]:
                raise ValueError("impedance method authority binding mismatch")
            result_method = result.get("impedance_measurement_method") or {}
            if result_method.get("digest") != method_authority["digest"]:
                raise ValueError("impedance method result authority mismatch")
        elif result["overall_status"] == "passed":
            raise ValueError("passed QC has no approved impedance measurement method")
    except (KeyError, OSError, ValueError, TypeError, json.JSONDecodeError) as exc:
        raise MainRunOperationalQCError("Operational QC publication verification failed") from exc
    return {
        "status": "verified",
        "path": str(root),
        "manifest": manifest,
        "result": result,
        "seal": seal,
        "evidence": evidence,
        "threshold_authority": authority,
        "phantom_impedance_authority": phantom_authority,
        "impedance_method_authority": method_authority,
    }


def _planned_main_run_count(attempt_registry) -> int:
    """The Main planned Run count (PM pm162) through the registry's read API; the slot pool
    (24) for a registry without one."""

    reader = getattr(attempt_registry, "planned_main_run_count", None)
    if not callable(reader):
        from eeg.run_count import main_slot_pool_count

        return main_slot_pool_count()
    return int(reader())


class MainRunProgression:
    """Atomic QC re-verification and formal acceptance transaction."""

    def __init__(
        self, *, attempt_registry, frozen_allocation, study_state, boundary_base_dir=None
    ) -> None:
        self.attempt_registry = attempt_registry
        self.frozen_allocation = frozen_allocation
        self.study_state = study_state
        # the durable boundary state's base_dir
        # (``state.protocols.base_dir``). Optional so callers with no
        # boundary state keep working; every live caller passes it.
        self.boundary_base_dir = boundary_base_dir
        self._lock = getattr(attempt_registry, "_lock", threading.RLock())

    def _refuse_if_own_boundary_scan_failed(self, state: dict) -> None:
        """on the hand-accept path."""

        if self.boundary_base_dir is None:
            return
        if str(state.get("status") or "").upper() != "QC_PASSED":
            return
        from eeg.protocol_execution import boundary_contact

        try:
            history = boundary_contact.find_block_history_for_run(
                self.boundary_base_dir,
                run_id=str(state.get("run_id") or ""),
                attempt_id=state.get("attempt_id"),
                scientific_purpose="MAIN_EXPERIMENT",
            )
        except boundary_contact.BoundaryContactStateError as exc:
            raise MainRunBoundaryRefusalError(
                "The saved boundary contact state could not be read "
                f"({exc}); the Run is not accepted until it is restored.",
                reason_code="boundary_state_unreadable",
            ) from exc
        if history is None:
            return
        from eeg.protocol_execution import post_scan_not_valid

        if post_scan_not_valid.is_not_valid_block(history):
            # A not-valid end-of-Run contact check is a board fault, not a contact
            # failure: the pair is recorded again from its odd Run (the block's text).
            raise MainRunBoundaryRefusalError(
                post_scan_not_valid.block_text(history)
                + " This Run is never accepted by hand."
            )
        pair = (history.get("reversal_pair") or {}).get("reversal_pair_id")
        pair_note = f" It sits in reversal pair {pair!r}." if pair else ""
        raise MainRunBoundaryRefusalError(
            "This Run's own boundary contact scan (after the Run) failed, so it is "
            "never accepted by hand; BOTH Runs of its reversal pair must be "
            "repeated." + pair_note
        )

    @always_full_rehash
    def accept(
        self,
        *,
        run_id: str,
        qc_publication_path: str | Path,
        operator_identity: str,
        reason: str,
        allow_test_only_authority: bool = False,
        allow_test_only_phantom_policy: bool = False,
        allow_test_only_impedance_method: bool = False,
        isolated_test: bool = False,
    ) -> dict:
        with self._lock:
            # first: cheapest, and independent of the QC record.
            self._refuse_if_own_boundary_scan_failed(
                self.attempt_registry.main_experiment_attempt_state(run_id)
            )
            requested_qc = Path(qc_publication_path).resolve(strict=False)
            simple_root = (
                Path(self.attempt_registry.data_root) / "experiment1" / "main"
            ).resolve(strict=False)
            simple_candidate = (
                requested_qc.name == "qc.json"
                and simple_root in requested_qc.parents
                and is_simple_run_manifest(requested_qc.parent)
            )
            if not simple_candidate:
                raise MainRunOperationalQCError(
                    "Current Main acceptance requires an ordinary Run qc.json publication"
                )
            verified = verify_main_run_operational_qc(
                requested_qc,
                allow_test_only_authority=allow_test_only_authority,
                allow_test_only_phantom_policy=allow_test_only_phantom_policy,
                allow_test_only_impedance_method=allow_test_only_impedance_method,
                isolated_test=isolated_test,
            )
            if verified.get("format") != "simple_manifest":
                raise MainRunOperationalQCError(
                    "Current Main acceptance requires ordinary Run provenance"
                )
            return self._accept_simple(
                run_id=run_id,
                verified=verified,
                requested_qc=requested_qc,
                operator_identity=operator_identity,
                reason=reason,
                allow_test_only_authority=allow_test_only_authority,
                allow_test_only_phantom_policy=allow_test_only_phantom_policy,
                allow_test_only_impedance_method=allow_test_only_impedance_method,
                isolated_test=isolated_test,
            )

    def _accept_simple(
        self,
        *,
        run_id: str,
        verified: dict,
        requested_qc: Path,
        operator_identity: str,
        reason: str,
        allow_test_only_authority: bool,
        allow_test_only_phantom_policy: bool,
        allow_test_only_impedance_method: bool,
        isolated_test: bool,
    ) -> dict:
        result = verified["result"]
        evidence = verified["evidence"]
        qc = verified["qc"]
        if result["overall_status"] != "passed":
            raise MainRunOperationalQCError("Only passed operational QC may be accepted")
        superseded = superseded_policy_refusal(result)
        if superseded is not None:
            raise MainRunOperationalQCError(superseded)
        state = self.attempt_registry.main_experiment_attempt_state(run_id)
        if state.get("status") not in {"QC_PASSED", "ACCEPTED"}:
            raise MainRunOperationalQCError(
                "Attempt is neither awaiting pair acceptance nor already pair-accepted"
            )
        if state.get("scientific_purpose") != "MAIN_EXPERIMENT":
            raise MainRunOperationalQCError("A non-Main attempt cannot be accepted")
        slot_number = int(state["run_number"])
        if result["run_id"] != state["run_id"] or result["attempt_id"] != state["attempt_id"]:
            raise MainRunOperationalQCError("QC record does not bind the requested Run/attempt")
        threshold = verified["threshold_authority"]
        phantom = verified["phantom_impedance_authority"]
        method = verified["impedance_method_authority"]
        phantom_approval = verified.get("phantom_policy_approval")
        method_approval = verified.get("impedance_method_approval")
        attempt_authorities = verified.get("attempt_authorities")
        if threshold is None or phantom is None or method is None:
            raise MainRunOperationalQCError("All approved required authorities are required")
        validate_operational_threshold_authority(
            threshold, allow_test_only=allow_test_only_authority, isolated_test=isolated_test,
        )
        validate_phantom_impedance_policy(
            phantom,
            require_approved=not _study_approved_candidate(
                phantom, phantom_approval, kind="phantom_contact_policy"
            ),
            allow_test_only=allow_test_only_phantom_policy, isolated_test=isolated_test,
        )
        validate_impedance_method_authority(
            method,
            require_approved=not _study_approved_candidate(
                method, method_approval, kind="impedance_method"
            ),
            allow_test_only=allow_test_only_impedance_method, isolated_test=isolated_test,
        )
        recalculated = evaluate_main_run_operational_qc(
            evidence,
            expected_slot=self.frozen_allocation.slot(slot_number),
            threshold_authority=threshold,
            phantom_impedance_authority=phantom,
            impedance_method_authority=method,
            phantom_policy_approval=phantom_approval,
            impedance_method_approval=method_approval,
            allow_test_only_authority=allow_test_only_authority,
            allow_test_only_phantom_policy=allow_test_only_phantom_policy,
            allow_test_only_impedance_method=allow_test_only_impedance_method,
            isolated_test=isolated_test,
        )
        if attempt_authorities is not None:
            _validate_attempt_authorities(attempt_authorities)
        if canonical_json_bytes(recalculated) != canonical_json_bytes(result):
            raise MainRunOperationalQCError("Operational QC does not match re-evaluated evidence")
        # PM pm162: the last planned Run is the planned count N (24 by default), never a
        # literal; read BEFORE the acceptance is saved, so nothing after it can refuse on it.
        planned = _planned_main_run_count(self.attempt_registry)
        try:
            accepted_result = self.attempt_registry.provenance.accept(
                requested_qc.parent,
                operator_identity=operator_identity,
                reason=reason,
                required_authorities=qc["required_authorities"],
            )
        except ResearchProvenanceError as exc:
            raise MainRunOperationalQCError(str(exc)) from exc
        accepted = accepted_result["attempt"]
        pair_state = accepted_result["pair_acceptance_state"]
        reconciliation = {
            "status": "pending",
            "reason": f"Collection remains open until all {planned} Runs are accepted",
        }
        if pair_state == "pending_partner":
            next_slot = int(accepted_result["partner_formal_run_number"])
            return {
                "schema_version": "main_run_acceptance_transaction.v2",
                "format": "simple_manifest",
                "acceptance_status": "pending_partner",
                "pair_acceptance_state": "pending_partner",
                "attempt": accepted,
                "pending_pair_acceptance": accepted_result[
                    "pending_pair_acceptance"
                ],
                "accepted_runs": len(
                    self.attempt_registry.accepted_main_experiment_slots()
                ),
                "next_slot": next_slot,
                "collection_completion": reconciliation,
                "collection_state": self.study_state.status()["study_phase"],
                "analysis_lock": self.study_state.status()["analysis_lock"],
            }
        pair = accepted_result["accepted_pair"]
        committed_runs = {
            int(member["formal_run_number"]) for member in pair["members"]
        }
        if planned in committed_runs:
            try:
                reconciliation = self.attempt_registry.reconcile_collection_completion()
            except (ResearchProvenanceError, RuntimeError, OSError, ValueError) as exc:
                reconciliation = {
                    "status": "blocked",
                    "reason": str(exc),
                }
            next_slot = None
        else:
            next_slot = self.attempt_registry.recommended_main_experiment_slot()
        return {
            "schema_version": "main_run_acceptance_transaction.v2",
            "format": "simple_manifest",
            "acceptance_status": "accepted",
            "pair_acceptance_state": "accepted_pair",
            "attempt": accepted,
            "accepted_pair": pair,
            "accepted_runs": len(self.attempt_registry.accepted_main_experiment_slots()),
            "next_slot": next_slot,
            "collection_completion": reconciliation,
            "collection_state": self.study_state.status()["study_phase"],
            "analysis_lock": self.study_state.status()["analysis_lock"],
        }


__all__ = [
    "MainRunOperationalQCError",
    "MainRunProgression",
    "evaluate_main_run_operational_qc",
    "publish_main_run_operational_qc",
    "verify_main_run_operational_qc",
]
