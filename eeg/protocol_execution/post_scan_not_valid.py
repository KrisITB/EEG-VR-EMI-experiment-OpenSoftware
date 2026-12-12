"""A not-valid end-of-Run contact check is a board fault: the pair is recorded again.

Run 6: the post-Run scan's register verification failed (the board
required configuration recovery), so the scan is not a contact measurement
(``ProtocolConductor._run_automatic_impedance``).

The, replacing the earlier
end-of-Run contact re-check: "after you reset the board re-check shouldn't
happen, run needs to repeat if the board was repeated, or a pair if it was an
even number", confirmed: "yes, 2nd run in pair never happened so its nor
repeated but yes you are recording a pair". So a not-valid end-of-Run contact
check records the ordinary pair-repeat boundary block
(``boundary_contact.record_block``) with ``kind`` :data:`KIND`; the operator
resets the board and presses :data:`ACTION_LABEL`, which takes NO scan of its
own (the repeated odd Run's own start scan is the contact gate, as for every
Run), and the pair is recorded again from its odd Run through the existing
pair-repeat path (``eeg.pair_recovery``; technical validation
``CampaignOrchestrator.recover_failed_pair``).

This module holds what that path and the remaining readers share:

* :func:`post_scan_not_valid_reason` -- whether a post-Run scan is valid;
* :func:`record_post_role_outcome` -- how a VALID post-role scan is recorded;
* the block ``kind``, its fixed reason text and button label, and the
  pair-repeat sentence (:func:`pair_repeat_sentence`);
* the named reason code for an unreadable boundary state.

No threshold, ratio, acceptance rule or QC policy is defined or changed here.
"""

from __future__ import annotations

import re
from typing import Any, Callable, Optional

from eeg.protocol_execution import boundary_contact

#: The boundary block's ``kind`` for a not-valid end-of-Run contact check.
KIND = "post_scan_not_valid"
#: The block's reason / next-action text (exact text).
REASON_TEXT = (
    "End-of-Run contact check not valid (board fault). Reset the board (EEG Off, board off "
    "and on, EEG Real), then press 'Repeat the pair'"
)
#: The pair-repeat button label for this kind (no scan of its own). A real contact
#: failure keeps ``eeg.pair_recovery.ACTION_LABEL`` ("Fresh contact scan and repeat the pair").
ACTION_LABEL = "Repeat the pair"
POST_SCAN_NOT_VALID_VERDICT = "scan not valid: board configuration recovery required"
#: The boundary schedule file cannot be read (``boundary_contact.BoundaryContactStateError``):
#: every reader answers with this named reason code, never a raw 500 (follow-up audit).
BOUNDARY_STATE_UNREADABLE = "boundary_state_unreadable"
BOUNDARY_STATE_UNREADABLE_TEXT = (
    "The saved boundary contact state could not be read, so it cannot be told whether a "
    "boundary contact block is active. Resume and the next Run stay refused. "
    "Stop here and note the time; everything recorded so far is kept."
)


def is_not_valid_block(block: Any) -> bool:
    """True when ``block`` is the pair-repeat block of a not-valid end-of-Run check."""

    return isinstance(block, dict) and block.get("kind") == KIND


def _run_number(run_id: Any) -> Optional[int]:
    match = re.search(r"(\d+)\s*$", str(run_id or ""))
    return int(match.group(1)) if match else None


def pair_repeat_sentence(failed_run: Any) -> str:
    """The pair sentence for a failure after Run ``failed_run`` (a number or a run id).

    The pair is always recorded again from its odd Run: after an odd-Run failure the
    even Run never happened, so it is not "repeated"; after an even-Run failure both
    Runs of the pair are recorded again.
    """

    number = failed_run if isinstance(failed_run, int) else _run_number(failed_run)
    if number is None:
        return "The pair is recorded again from its first Run."
    odd = number if number % 2 == 1 else number - 1
    if number % 2 == 1:
        return f"This pair is recorded again from Run {odd}."
    return f"Both Runs of the pair (Runs {odd} and {number}) are recorded again, from Run {odd}."


def repeat_from_run(failed_run: Any) -> Optional[int]:
    """The odd Run the pair is recorded again from, for a failure after Run ``failed_run``.

    ``failed_run`` is a Run number or a run id (``run_NNN``); ``None`` when unknown.
    """

    number = failed_run if isinstance(failed_run, int) else _run_number(failed_run)
    if number is None:
        return None
    return number if number % 2 == 1 else number - 1


def block_kind_fields(block: Any) -> dict:
    """``kind`` and ``repeat_from_run`` of a (possibly resolved) block, for the panels.

    The panels do not read the block itself; these two fields let them say which kind
    of pair repeat it is (a not-valid end-of-Run check vs a real contact failure).
    """

    if not isinstance(block, dict):
        return {"kind": None, "repeat_from_run": None}
    return {"kind": block.get("kind"), "repeat_from_run": repeat_from_run(block.get("blocked_after_run_id"))}


_FROM_BLOCK = object()


def block_text(block: dict, failed_run: Any = _FROM_BLOCK) -> str:
    """The operator text for an active boundary block, branched on its ``kind``.

    ``failed_run`` is the Run number the pair sentence names. By default it is
    read from the block's Run id (Main: ``run_NNN`` is the formal Run number);
    technical validation passes its own campaign Run index (its Run ids are not
    campaign positions), or ``None`` when it is unknown.
    """

    if is_not_valid_block(block):
        number = block.get("blocked_after_run_id") if failed_run is _FROM_BLOCK else failed_run
        if number is None:
            return f"{REASON_TEXT}. The pair is recorded again from its first Run."
        return f"{REASON_TEXT}. {pair_repeat_sentence(number)}"
    return (
        "The last boundary contact scan failed "
        f"(channels {block.get('channels')}, rule {block.get('rule')})."
    )


def post_scan_not_valid_reason(summary) -> Optional[str]:
    """Why a post-Run scan is not a valid contact measurement, or ``None``.

    Not valid when the board required configuration recovery during the scan,
    when the scan's own ``scan_status`` is ``recovery_required``, or when
    channels were scanned and the scan-end register verification is anything
    other than ``verified`` (``eeg.impedance.measure_all`` fields
    review). A summary without these fields (synthetic/emulated scans) is
    valid, as is a scan that sent no board commands.
    """

    summary = summary or {}
    verification = summary.get("register_verification")
    if bool(summary.get("recovery_required")):
        return str(summary.get("recovery_reason") or "board configuration recovery required")
    if summary.get("scan_status") == "recovery_required":
        return str(summary.get("recovery_reason") or "scan status: board configuration recovery required")
    if isinstance(verification, dict) and verification.get("status") == "failed":
        detail = verification.get("detail") or verification.get("failure") or "register verification failed"
        return f"register verification failed: {detail}"
    if (
        isinstance(verification, dict)
        and summary.get("channels")
        and verification.get("status") not in {"verified", "not_run_no_board_commands"}
    ):
        status = verification.get("status") or "missing"
        detail = verification.get("detail") or verification.get("failure")
        return f"register verification not verified ({status})" + (f": {detail}" if detail else "")
    return None


def record_not_valid_block(
    base_dir,
    *,
    run_id: str,
    reason: str,
    reversal_pair: dict,
    attempt_id: Optional[str],
    pair_generation: Optional[int],
    scientific_purpose: Optional[str],
    campaign_id: Optional[str],
    record_event: Callable[[str, dict], Any],
) -> dict:
    """Record the pair-repeat block for a not-valid end-of-Run contact check.

    The same identity as a valid post-role failure (:func:`record_post_role_outcome`):
    attempt id, pair generation, purpose, campaign id and reversal pair. No channel
    failed (the scan was not a measurement), so ``channels`` is empty.
    """

    block = boundary_contact.record_block(
        base_dir,
        run_id=run_id,
        channels=[],
        values={},
        rule=f"{KIND} ({reason})",
        diagnosis=str(reason) or None,
        next_action=REASON_TEXT,
        reversal_pair=reversal_pair,
        attempt_id=attempt_id,
        pair_generation=pair_generation,
        scientific_purpose=scientific_purpose,
        campaign_id=campaign_id,
        kind=KIND,
    )
    record_event(
        "boundary_contact_scan_not_valid_block",
        {
            "schema_version": "d47_boundary_contact_block.v1",
            "run_id": run_id,
            "kind": KIND,
            "block": block,
        },
    )
    return block


def record_post_role_outcome(
    base_dir,
    *,
    post_role_verdict: dict,
    pipeline_bypass: bool,
    summary: dict,
    baseline: dict,
    run_id: str,
    connection: dict,
    reversal_pair: dict,
    attempt_id: Optional[str],
    pair_generation: Optional[int],
    campaign_id: Optional[str],
    board_stopped_hint: str,
    record_event: Callable[[str, dict], Any],
) -> dict:
    """Record a VALID post-role scan's verdict at the end of a Run.

    A failure ends sharing and records the durable pair-repeat block; a
    PIPELINE_TEST failure is bypassed but not shared; a pass is the pending
    shared boundary scan. Returns ``{"outcome": "failed" | "bypassed" |
    "passed", "block": <block or None>}``.
    """

    post_role_exclusion_reasons = list(post_role_verdict.get("exclusion_reasons") or [])
    if post_role_exclusion_reasons and not pipeline_bypass:
        boundary_contact.invalidate(base_dir, reason="failed_scan")
        failed_channels = post_role_verdict.get("failed_channels")
        if failed_channels is None:
            structured_channels = [
                str(row.get("channel"))
                for row in (baseline.get("quality_warnings") or [])
                if isinstance(row, dict) and row.get("channel") and row.get("channel") != "all"
            ]
            # Non-phantom inputs (the synthetic/dummy_load/pipeline-
            # test path exercised in the campaign harness) report
            # failures as plain sentences from eeg.preregistration_qc.
            # impedance_exclusion_reasons rather than structured
            # per-channel rows -- extract the channel token each
            # sentence already names, matching OF-13's "failed
            # channels and units are available in an accessible
            # table" without inventing a new QC-facing structure.
            mentioned_channels = sorted(
                set(re.findall(r"CH\d{2}", " ".join(post_role_exclusion_reasons)))
            )
            failed_channels = (
                structured_channels or mentioned_channels or list(post_role_exclusion_reasons)
            )
        channel_values = post_role_verdict.get("channel_values")
        if channel_values is None:
            channel_values = {
                str(name): (result or {}).get("z_kohm")
                for name, result in ((summary or {}).get("channels") or {}).items()
                if str(name) in failed_channels
            }
        # name the both-Runs-of-the-pair
        # recovery requirement in next_action itself, not only in
        # the (read-only, uninterpreted) reversal_pair citation.
        pair_note = ""
        if reversal_pair.get("reversal_pair_id"):
            pair_note = (
                " This boundary scan sits in reversal pair "
                f"{reversal_pair['reversal_pair_id']!r} (Run slot "
                f"{reversal_pair.get('run_slot_id')!r}); BOTH Runs of "
                "that pair must be repeated once the block is "
                "resolved, not only this one."
            )
        block_record = boundary_contact.record_block(
            base_dir,
            run_id=run_id,
            channels=failed_channels,
            values=channel_values,
            rule="postflight_policy (" + "; ".join(post_role_exclusion_reasons) + ")",
            diagnosis=board_stopped_hint or None,
            next_action=(
                (
                    f"The {board_stopped_hint}: check the battery and the "
                    "radio link and reconnect the board. "
                    if board_stopped_hint
                    else ""
                )
                + f"{boundary_contact.CONTACT_REMEDY_TEXT}; the next Run cannot retain "
                "any epoch until its own start scan passes." + pair_note
            ),
            reversal_pair=reversal_pair,
            attempt_id=attempt_id,
            pair_generation=pair_generation,
            scientific_purpose=connection.get("scientific_purpose") or None,
            # Set by the campaign's executor for the Run it starts; None
            # for a plain Run (such a block belongs to no campaign).
            campaign_id=campaign_id,
        )
        record_event(
            "boundary_contact_scan_failed_post_role",
            {
                "schema_version": "d47_boundary_contact_block.v1",
                "run_id": run_id,
                "block": block_record,
                "verdict_source": post_role_verdict.get("verdict_source"),
            },
        )
        return {"outcome": "failed", "block": block_record}
    if post_role_exclusion_reasons:
        # a PIPELINE_TEST Run's post-role failure
        # must not turn into a hard-abort block on the NEXT Run,
        # which has no bypass of its own -- mirrors the pre-phase
        # gate's own "and not pipeline_bypass" above. The scan is
        # still not offered forward as a shared pre-scan.
        boundary_contact.invalidate(base_dir, reason="failed_scan")
        record_event(
            "purpose_qc_bypass",
            {
                "schema_version": "purpose_bypass_record.v1",
                "scientific_purpose": "PIPELINE_TEST",
                "gate_id": "boundary_contact_post_role",
                "bypassed": True,
                "reason": (
                    "Pipeline-test policy bypasses the boundary-"
                    "contact post-role block; the scan is still not "
                    "shared forward as the next Run's pre-scan."
                ),
                "observed_exclusion_reasons": list(post_role_exclusion_reasons),
                "scientific_validity": False,
                "required_report_marking": "pipeline_test_non_scientific_v1",
            },
        )
        return {"outcome": "bypassed", "block": None}
    boundary_contact.record_post_scan(
        base_dir,
        run_id=run_id,
        connection=connection,
        summary=summary,
        post_role_verdict=baseline,
        attempt_id=attempt_id,
    )
    return {"outcome": "passed", "block": None}


def migrate_waiting_recheck(base_dir) -> Optional[dict]:
    """Server startup  a waiting end-of-Run re-check becomes a not-valid block.

    The re-check is gone. A record
    left waiting in the boundary store's ``recheck`` key by older code is turned
    into the ``kind`` :data:`KIND` pair-repeat block, with the same identity
    (Run, attempt, pair generation, purpose, campaign, reversal pair), and moved
    into the store's history (kept, never deleted). Idempotent: nothing waits ->
    ``None``. The block is not overwritten when one is already active (a block
    already pauses everything); the re-check is still archived next to it.
    Returns the block now active (or ``None``). Raises
    ``BoundaryContactStateError`` on an unreadable store, as every reader; the
    startup caller catches everything.
    """

    record = boundary_contact.active_recheck(base_dir)
    if record is None:
        return None  # nothing waits: nothing is written
    not_valid = record.get("not_valid_scan") or {}
    reason = str(not_valid.get("reason") or POST_SCAN_NOT_VALID_VERDICT)
    existing = boundary_contact.active_block(base_dir)
    block = existing
    # One atomic store write: the block and the archived re-check land together.
    with boundary_contact.transaction(base_dir):
        if existing is None:
            block = boundary_contact.record_block(
                base_dir,
                run_id=str(record.get("run_id") or ""),
                channels=[],
                values={},
                rule=f"{KIND} ({reason})",
                diagnosis=reason,
                next_action=REASON_TEXT,
                reversal_pair=record.get("reversal_pair") or None,
                attempt_id=record.get("attempt_id"),
                pair_generation=record.get("pair_generation"),
                scientific_purpose=record.get("scientific_purpose"),
                campaign_id=record.get("campaign_id"),
                kind=KIND,
            )
        boundary_contact.archive_recheck(
            base_dir,
            campaign_id=record.get("campaign_id"),
            reason="recheck_replaced_by_pair_repeat_block",
        )
    return block


__all__ = [
    "ACTION_LABEL",
    "BOUNDARY_STATE_UNREADABLE",
    "BOUNDARY_STATE_UNREADABLE_TEXT",
    "KIND",
    "POST_SCAN_NOT_VALID_VERDICT",
    "REASON_TEXT",
    "block_kind_fields",
    "block_text",
    "is_not_valid_block",
    "migrate_waiting_recheck",
    "pair_repeat_sentence",
    "post_scan_not_valid_reason",
    "record_not_valid_block",
    "record_post_role_outcome",
    "repeat_from_run",
]
