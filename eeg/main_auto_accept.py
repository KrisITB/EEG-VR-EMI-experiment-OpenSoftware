"""automatic formal acceptance for purpose ``main``.

A Main Run whose operational QC passed (attempt status ``QC_PASSED``) AND whose
own post-role boundary scan passed is accepted through the *same*
``MainRunProgression.accept`` transaction a human accept uses, so the audit
trail and provenance records are identical -- only the operator identity and
the reason text say the acceptance was automatic and by what
evidence.

This module changes no QC threshold, QC definition or boundary-scan
criterion. It only decides *who triggers* the existing accept when the
existing checks already passed. Anything else -- a boundary block, no
recorded passing scan for this Run, a missing QC publication, a non-passed
attempt, or the authority refusing -- is NOT accepted: the outcome names a
reason code, a plain-English reason and the next action, and the Main
collection controller pauses on it (/OF-08).
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from eeg.protocol_execution import boundary_contact, post_scan_not_valid

AUTO_ACCEPT_IDENTITY = "automatic_acceptance_d51"
ACCEPTANCE_MODE = "automatic_d51"

_MANUAL_NEXT_ACTION = "accept_run_and_advance"
_BOUNDARY_NEXT_ACTION = "resolve_boundary_contact_scan_then_resume"


def _stop(status: str, reason_code: str, reason: str, next_action: str) -> dict:
    return {
        "status": status,
        "reason_code": reason_code,
        "reason": reason,
        "next_action": next_action,
    }


def auto_accept_main_run(*, progression: Any, base_dir: Path, attempt: dict) -> dict:
    """Accept ``attempt`` automatically if, and only if, QC and its boundary scan passed.

    Returns ``{"status": "accepted", ...}`` on success, otherwise a stop
    outcome (never raises for an ordinary refusal).

    Stricter refusal: while ANY boundary-contact block is active, no Run is
    accepted -- whichever Run the block names, and even with QC passed and this
    Run's own scan recorded. A not-valid end-of-Run contact check is such a block
    (``kind`` ``post_scan_not_valid``: reset the board, then "Repeat the pair";
    the pair is recorded again). An unreadable boundary state is
    ``boundary_state_unreadable``. The hand-accept route refuses every Run while a
    not-valid block is active (``eeg.routes_protocols.accept_main_run_and_advance``).
    """

    run_id = str(attempt.get("run_id") or "")
    status = str(attempt.get("status") or "").upper()
    if status != "QC_PASSED":
        return _stop(
            "required_gate_failed",
            f"attempt_{status.lower() or 'not_evaluable'}",
            f"Run {run_id or '?'} is in state {status or 'NOT_EVALUABLE'}, not QC passed, so it was not accepted.",
            _MANUAL_NEXT_ACTION,
        )

    try:
        block = boundary_contact.active_block(base_dir)
        # this attempt's own record first (survives ``pending`` being
        # consumed); fall back to the pending scan as before.
        # M-2: a Main acceptance only ever uses a MAIN_EXPERIMENT scan.
        scan = boundary_contact.post_scan_for_attempt(
            base_dir,
            run_id=run_id,
            attempt_id=str(attempt.get("attempt_id") or "") or None,
            scientific_purpose="MAIN_EXPERIMENT",
        ) or boundary_contact.latest_post_scan(base_dir)
        if scan is not None and str(
            (scan.get("connection") or {}).get("scientific_purpose") or ""
        ).upper() != "MAIN_EXPERIMENT":
            scan = None
    except boundary_contact.BoundaryContactStateError as exc:
        return _stop(
            "boundary_blocked",
            "boundary_state_unreadable",
            "Operational QC passed, but the saved boundary contact state could not be read "
            f"({exc}), so the Run was not accepted. Fix or restore it, record a fresh passing "
            "boundary scan, then resume.",
            _BOUNDARY_NEXT_ACTION,
        )
    if post_scan_not_valid.is_not_valid_block(block):
        return _stop(
            "boundary_blocked",
            "boundary_contact_blocked",
            "Operational QC passed, but " + post_scan_not_valid.block_text(block)
            + " The Run was not accepted and no further Run is started.",
            _BOUNDARY_NEXT_ACTION,
        )
    if block is not None:
        return _stop(
            "boundary_blocked",
            "boundary_contact_blocked",
            "Operational QC passed, but the boundary contact scan failed: "
            f"{boundary_contact.failed_electrodes_text(block)}. The Run was not accepted and no "
            f"further Run is started. {boundary_contact.CONTACT_REMEDY_TEXT}.",
            _BOUNDARY_NEXT_ACTION,
        )

    attempt_id = str(attempt.get("attempt_id") or "")
    scan_attempt_id = str((scan or {}).get("produced_by_attempt_id") or "")
    # the boundary
    # post-scan now records the closing attempt's attempt_id, not only its
    # run_id, so this check is attempt_id-aware where it matters -- this
    # is exactly the SD/AWAITING_SD recovery path, where ``attempt`` may be
    # a different in-memory object than the one the conductor recorded the
    # scan against for what is logically the same Run. The attempt_id check
    # only applies when BOTH sides have a recorded value, so a legacy/
    # synthetic scan or attempt with no attempt_id never spuriously mismatches
    # -- run_id match remains required unconditionally, unchanged.
    attempt_id_mismatch = bool(attempt_id and scan_attempt_id and scan_attempt_id != attempt_id)
    if (
        scan is None
        or str(scan.get("produced_by_run_id") or "") != run_id
        or not scan.get("scan_id")
        or attempt_id_mismatch
    ):
        return _stop(
            "boundary_scan_not_passed",
            "boundary_scan_not_recorded",
            "Operational QC passed, but no passing boundary contact scan is recorded for "
            f"Run {run_id or '?'}, so it was not accepted. Record a passing scan, then resume.",
            _BOUNDARY_NEXT_ACTION,
        )

    qc_ref = attempt.get("qc_publication_ref")
    if not qc_ref:
        return _stop(
            "auto_accept_refused",
            "qc_publication_missing",
            f"Run {run_id} has no operational QC publication to accept against.",
            _MANUAL_NEXT_ACTION,
        )

    qc_path = Path(str(qc_ref))
    qc_relative = f"{qc_path.parent.name}/{qc_path.name}"  # run-relative, never the host path
    reason = (
        "Automatic acceptance under D-51 (no operator action): operational QC passed "
        f"({qc_relative}) and the D-47 boundary contact scan {scan['scan_id']} "
        f"(produced by {run_id}) passed its post-role policy."
    )
    try:
        result = progression.accept(
            run_id=run_id,
            qc_publication_path=str(qc_ref),
            operator_identity=AUTO_ACCEPT_IDENTITY,
            reason=reason,
        )
    except (RuntimeError, ValueError, OSError, TypeError, KeyError) as exc:
        stop = _stop(
            "auto_accept_refused",
            "auto_accept_refused",
            f"Automatic acceptance of Run {run_id} was refused by the Main authority: {exc}",
            _MANUAL_NEXT_ACTION,
        )
        # G10: the exception class travels with its text, so the caller can save both.
        stop["exception_type"] = type(exc).__name__
        return stop

    return {
        "status": "accepted",
        "acceptance_mode": ACCEPTANCE_MODE,
        "accepted_count": int((result or {}).get("accepted_runs") or 0),
        "pair_acceptance_state": (result or {}).get("pair_acceptance_state"),
        "auto_accept": {
            "ruling": "D-51",
            "operator_identity": AUTO_ACCEPT_IDENTITY,
            "reason": reason,
            "qc_publication_path": str(qc_ref),
            "boundary_scan_id": scan["scan_id"],
            "boundary_scan_produced_by_run_id": run_id,
        },
    }


__all__ = ["ACCEPTANCE_MODE", "AUTO_ACCEPT_IDENTITY", "auto_accept_main_run"]
