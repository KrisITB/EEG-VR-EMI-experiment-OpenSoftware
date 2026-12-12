"""FR-01: one operator action to recover from a failed boundary scan.

D-158 (2026-11-30) replaces FR-01's "Fresh contact scan and repeat the pair"
(OF-08: only a separate passing scan clears a block): the operator re-gels and
presses Resume once; :func:`resume_clears_contact_block` supersedes the pair, clears
the block (``resolved_by: "resume_start_scan_gate"``) and the repeated odd Run's own
fresh start scan is the gate. The FR-01 text below describes the old engine's
resolve route, which stays until the old engine is deleted (D-154).

Final freeze review, FR-01: from a failed boundary contact
scan on EITHER member of a reversal pair (odd or even, the final boundary
after Run 24, or a ``hardware_system_test`` campaign) the operator must be
able to recover from the Pre-run/Main panel with ONE action -- "Fresh contact
scan and repeat the pair" -- with no Accept/Resume bypass. A not-valid end-of-Run
contact check (a board fault: block ``kind`` ``post_scan_not_valid``)
uses the same path with the label "Repeat the pair" and no scan of its own.

This module is the durable, read-from-disk contract behind that action. It
decides no QC policy and no threshold: the fresh scan is taken and judged by
the existing measured-recovery route
(``POST /api/experiments/experiment1.v1/boundary-contact/resolve``, judged by
``ProtocolRunManager.resolve_boundary_contact_block``); this module only

* names BOTH affected attempts of the pair, the single recovery action and
  the post-recovery state (:func:`main_pair_recovery_state`,
  ``CampaignOrchestrator.pair_recovery_state`` for hardware_system_test), and
* performs the pair-generation SUPERSESSION that route needs before it clears
  the block (:func:`supersede_for_block`) the failed generation and every
  attempt in it are preserved (never deleted); the pair is re-collected as
  the next generation through ordinary admission.

Everything is derived from durable files (the boundary schedule, the
research-provenance pair index, ``campaign_state.json``), never from live
in-memory state, so a browser reload or a server restart preserves the block
and the provenance (CLAUDE.md S1).

UI contract -- see ``recovery_action`` and the ``pair_recovery`` object
returned by ``GET /api/campaign/status`` and by the resolve route.
"""

from __future__ import annotations

import hashlib
import json
import os
import time
from pathlib import Path
from typing import Optional

from eeg.protocol_execution import boundary_contact, post_scan_not_valid
from eeg.research_provenance import BOUNDARY_CONTACT_FINALITY_REASON

PAIR_RECOVERY_SCHEMA = "fr01_pair_recovery.v1"
ACTION_ID = "fresh_contact_scan_and_repeat_pair"
ACTION_LABEL = boundary_contact.CONTACT_REMEDY_TEXT
RESOLVE_ROUTE = "/api/experiments/experiment1.v1/boundary-contact/resolve"
#: a paused campaign continues only through a full Arm (the existing Arm press).
RESUME_ROUTE = "/api/arm"
NEXT_ACTION_AFTER_RECOVERY = "resume_to_recollect_both_runs"
EVIDENCE_DIRNAME = "pair_recovery_evidence"
MAIN_PURPOSE = "MAIN_EXPERIMENT"
#: The Main slot pool's last Run; the final boundary is the PLANNED count's last Run
#: (PM pm162, :func:`main_final_run_number`), this pool value only as the fallback.
MAIN_FINAL_RUN_NUMBER = 24
OVERLAP_LOG = "already_superseded_boundary_failures.jsonl"
BOUNDARY_REASON = BOUNDARY_CONTACT_FINALITY_REASON


def main_final_run_number(registry) -> int:
    """The last planned Main Run (PM pm162): the attempt registry's planned count (the step-1
    read API, ``eeg.run_count.main_planned_run_count``, which reads the booked record); the
    slot pool's last Run (24) when the registry has no reader or it cannot be read (a state
    read never breaks the page)."""

    reader = getattr(registry, "planned_main_run_count", None)
    if not callable(reader):
        return MAIN_FINAL_RUN_NUMBER
    try:
        return int(reader())
    except Exception:  # noqa: BLE001 - state read must never break the page
        return MAIN_FINAL_RUN_NUMBER


class PairRecoveryError(RuntimeError):
    """The failed pair cannot be identified or superseded; the block stays active."""

    def __init__(self, message: str, *, reason_code: str = "pair_supersession_failed") -> None:
        super().__init__(message)
        self.reason_code = reason_code


def recovery_action(*, purpose: str, kind: Optional[str] = None) -> dict:
    """The single recovery action descriptor the page renders as one button.

    ``kind`` is the active block's kind. For ``post_scan_not_valid`` (a board fault) the button is "Repeat the pair" and takes NO scan of its own
    (``takes_scan`` false) the repeated odd Run's own start scan is the contact
    gate, as for every Run. A contact failure is labelled with the one-Resume remedy (D-158);
    the measured-recovery route it also describes is unchanged.
    """

    not_valid = kind == post_scan_not_valid.KIND
    return {
        "id": ACTION_ID,
        "label": post_scan_not_valid.ACTION_LABEL if not_valid else ACTION_LABEL,
        "takes_scan": not not_valid,
        "method": "POST",
        "route": RESOLVE_ROUTE,
        "payload_fields": ["operator_identity"],
        "payload": {"operator_identity": "<operator identity entered on the page>"},
        "requires_real_device": True,
        "bypasses_acceptance": False,
        # D-158 (Option 1, pm302): a contact failure is cleared by the operator's one
        # Resume (re-gel, then Resume); no separate scan is needed. Additive key for the page.
        "one_resume": None if not_valid else {
            "label": ACTION_LABEL,
            "method": "POST",
            "route": RESUME_ROUTE,
            "payload": {"purpose": purpose},
            "takes_scan": False,
        },
        "then": {
            "id": "rearm_and_resume",
            "label": "Resume (re-collect both Runs of the pair through ordinary admission)",
            "method": "POST",
            "route": RESUME_ROUTE,
            "payload": {"purpose": purpose},
            "requires_operator_acknowledgement": False,
            "purpose": purpose,
        },
    }


def _digest(payload: dict) -> str:
    raw = json.dumps(payload, sort_keys=True, default=str, separators=(",", ":"))
    return "sha256:" + hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _member_label(run_number: int, attempt_id: Optional[str]) -> str:
    return f"Run {run_number}, {attempt_id}" if attempt_id else f"Run {run_number} (not started)"


def _run_number(run_id: str) -> Optional[int]:
    try:
        return int(str(run_id).rsplit("_", 1)[1])
    except (IndexError, ValueError):
        return None


def failure_reason(block: dict, failed_number: int) -> str:
    """The pair-recovery reason for the block after Run ``failed_number``, by its kind.

    The pair is always recorded again from its odd Run: after an odd-Run failure
    the even Run never happened (it is not "repeated"); after an even-Run failure
    both Runs of the pair are recorded again.
    """

    sentence = post_scan_not_valid.pair_repeat_sentence(int(failed_number))
    if post_scan_not_valid.is_not_valid_block(block):
        return f"{post_scan_not_valid.REASON_TEXT}. {sentence}"
    return (
        f"The boundary contact scan after Run {failed_number} failed: "
        f"{boundary_contact.failed_electrodes_text(block)}. {sentence} "
        f"{boundary_contact.CONTACT_REMEDY_TEXT}."
    )


def failed_scan_record(block: dict) -> dict:
    """The pair-recovery status's ``failed_scan``, from the block record: the failed channels,
    the value (kOhm) of each, the rule text and when it was recorded."""

    return {
        "channels": block.get("channels"),
        "values": dict(block.get("values") or {}),
        "rule": block.get("rule"),
        "recorded_at": block.get("recorded_at"),
    }


def _recorded_evidence(base_dir: Path, block: dict) -> tuple[str, str]:
    """Persist the full block as immutable evidence; return ``(ref, digest)``.

    The live schedule drops ``values`` from history when a block is cleared,
    so the complete block is copied, content-addressed, next to it first.
    """

    digest = _digest(block)
    directory = Path(base_dir) / EVIDENCE_DIRNAME
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / (digest.split(":", 1)[1] + ".json")
    if not path.exists():
        temp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
        temp.write_text(json.dumps(block, indent=2, sort_keys=True, default=str), encoding="utf-8")
        os.replace(temp, path)
    return f"{EVIDENCE_DIRNAME}/{path.name}", digest


def _evidence_kind(base_dir, ref) -> Optional[str]:
    """The ``kind`` of the block recorded as evidence at ``ref`` (None if unknown)."""

    if not ref:
        return None
    try:
        block = json.loads((Path(base_dir) / str(ref)).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return block.get("kind") if isinstance(block, dict) else None


def _read_overlaps(base_dir) -> list[dict]:
    path = Path(base_dir) / EVIDENCE_DIRNAME / OVERLAP_LOG
    if not path.exists():
        return []
    try:
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    except (OSError, ValueError) as exc:
        raise PairRecoveryError(
            f"The already-superseded evidence log is unreadable: {exc}",
            reason_code="pair_recovery_evidence_unreadable",
        ) from exc


def _record_overlap(base_dir, failed: dict, reason: str, ref: str, digest: str) -> None:
    """Append-only note that a boundary failure met an already-superseded generation."""

    directory = Path(base_dir) / EVIDENCE_DIRNAME
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / OVERLAP_LOG
    row = {
        "reversal_pair_id": failed["reversal_pair_id"],
        "pair_generation": int(failed["pair_generation"]),
        "already_superseded_by": reason,
        "boundary_evidence_ref": ref,
        "boundary_evidence_digest": digest,
    }
    if any(item.get("boundary_evidence_digest") == digest for item in _read_overlaps(base_dir)):
        return
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(row, sort_keys=True) + "\n")


# ---------------------------------------------------------------------- Main
def _main_members(registry, failed_item: dict) -> list[dict]:
    failed_number = int(failed_item["run_id"].rsplit("_", 1)[1])
    odd_number = failed_number if failed_number % 2 == 1 else failed_number - 1
    pair_id = failed_item.get("reversal_pair_id")
    generation = failed_item.get("pair_generation")
    members = []
    for number, member in ((odd_number, "odd"), (odd_number + 1, "even")):
        items = [
            item
            for item in registry.main_experiment_attempts(number)
            if item.get("reversal_pair_id") == pair_id
            and item.get("pair_generation") == generation
        ]
        latest = max(items, key=lambda item: int(item.get("run_attempt_number") or 0), default=None)
        attempt_id = (latest or {}).get("attempt_id")
        members.append({
            "member": member,
            "formal_run_number": number,
            "run_id": f"run_{number:03d}",
            "attempt_id": attempt_id,
            "attempt_key": (latest or {}).get("attempt_key"),
            "label": _member_label(number, attempt_id),
            "status": (latest or {}).get("status") or "NOT_STARTED",
            "failed_boundary_scan": number == failed_number,
        })
    return members


def _failed_main_attempt(registry, block: dict) -> dict:
    run_id = str(block.get("blocked_after_run_id") or "")
    attempt_id = block.get("blocked_after_attempt_id")
    number = _run_number(run_id)
    if number is None or not attempt_id:
        raise PairRecoveryError(
            "The blocked Run's attempt identity was not recorded; the pair cannot be "
            "identified. The block stays active.",
            reason_code="pair_attempt_identity_missing",
        )
    for item in registry.main_experiment_attempts(number):
        if item.get("attempt_id") == attempt_id:
            if not item.get("reversal_pair_id") or item.get("pair_generation") is None:
                raise PairRecoveryError(
                    "The blocked attempt carries no reversal-pair generation.",
                    reason_code="pair_attempt_identity_missing",
                )
            return item
    raise PairRecoveryError(
        f"Blocked attempt {run_id}/{attempt_id} was not found in the attempt ledger.",
        reason_code="pair_attempt_identity_missing",
    )


def _recoveries(registry) -> list[dict]:
    provenance = getattr(registry, "provenance", None)
    if provenance is None:
        return []
    return provenance.boundary_recovery_generations()


def _overlap_post_recovery(registry, overlaps: list[dict]) -> Optional[dict]:
    if not overlaps:
        return None
    last = overlaps[-1]
    provenance = getattr(registry, "provenance", None)
    try:
        disposition = provenance.pair_generation_disposition(
            last["reversal_pair_id"], int(last["pair_generation"])
        )
    except Exception:  # noqa: BLE001 - state read must never break the page
        return None
    open_repeat = disposition["active_generation_state"] == "active"
    return {
        "reversal_pair_id": last["reversal_pair_id"],
        "superseded_generation": int(last["pair_generation"]),
        "active_generation": disposition["active_generation"],
        "active_generation_state": disposition["active_generation_state"],
        "already_superseded_by": last["already_superseded_by"],
        "boundary_evidence_ref": last["boundary_evidence_ref"],
        "boundary_evidence_digest": last["boundary_evidence_digest"],
        "phase": "recovered" if open_repeat else "recollected",
        "provenance_preserved": True,
        "failed_generation_deleted": False,
        "next_action": NEXT_ACTION_AFTER_RECOVERY if open_repeat else None,
    }


def _post_recovery(registry, recoveries: list[dict]) -> Optional[dict]:
    if not recoveries:
        return None
    last = recoveries[-1]
    try:
        cursor = registry.active_main_acquisition_slot()
    except Exception:  # noqa: BLE001 - state read must never break the page
        cursor = None
    return {
        **last,
        "phase": "recovered" if last["active_generation_state"] == "active" else "recollected",
        "provenance_preserved": True,
        "failed_generation_deleted": False,
        "recollect_both_runs_from": cursor,
        "next_action": NEXT_ACTION_AFTER_RECOVERY
        if last["active_generation_state"] == "active"
        else None,
    }


def main_pair_recovery_state(base_dir, registry) -> dict:
    """The ``pair_recovery`` object for a Main campaign, derived from disk."""

    recoveries = _recoveries(registry)
    try:
        overlaps = _read_overlaps(base_dir)
    except PairRecoveryError:
        overlaps = []
    post = _post_recovery(registry, recoveries) or _overlap_post_recovery(registry, overlaps)
    if post is not None:
        # the superseded block's kind, from its recorded evidence (read only).
        post["block_kind"] = _evidence_kind(base_dir, post.get("technical_evidence_ref") or post.get("boundary_evidence_ref"))
    state = {
        "schema_version": PAIR_RECOVERY_SCHEMA,
        "purpose": "main",
        "offered": False,
        "phase": "recovered" if post and post["phase"] == "recovered" else "none",
        "reason_code": "no_active_boundary_block",
        "reason": None,
        "reversal_pair_id": None,
        "failed_pair_generation": None,
        "next_pair_generation": None,
        "failed_member": None,
        "is_final_boundary": False,
        "affected_attempts": [],
        "action": None,
        "post_recovery": post,
        "recoveries": recoveries,
        "already_superseded_recoveries": overlaps,
        # FR-01 (additive) set when the failed generation was
        # already superseded for another reason (qc_failed, stream loss...).
        "already_superseded_by": None,
        # the active block's kind (``post_scan_not_valid`` or None).
        "block_kind": None,
    }
    block = boundary_contact.active_block(base_dir)
    if block is None:
        if post and post["phase"] == "recovered":
            state["reason_code"] = "pair_recovered_resume_to_recollect"
        return state
    if str(block.get("scientific_purpose") or MAIN_PURPOSE).upper() != MAIN_PURPOSE:
        state["reason_code"] = "block_belongs_to_another_purpose"
        return state
    state["phase"] = "recovery_blocked"
    try:
        failed = _failed_main_attempt(registry, block)
    except PairRecoveryError as exc:
        state.update(reason_code=exc.reason_code, reason=str(exc))
        return state
    members = _main_members(registry, failed)
    failed_number = int(failed["run_id"].rsplit("_", 1)[1])
    provenance = getattr(registry, "provenance", None)
    active_generation = int(failed["pair_generation"]) + 1
    if provenance is not None:
        try:
            disposition = provenance.pair_generation_disposition(
                failed["reversal_pair_id"], int(failed["pair_generation"])
            )
        except Exception:  # noqa: BLE001 - state read must never break the page
            disposition = None
        if disposition and disposition["state"] == "superseded":
            if disposition["reason_class"] != BOUNDARY_REASON:
                state["already_superseded_by"] = disposition["reason_class"]
            active_generation = disposition["active_generation"]
    state.update(
        offered=True,
        phase="recovery_offered",
        reason_code="own_boundary_scan_failed_repeat_pair",
        reason=failure_reason(block, failed_number),
        block_kind=block.get("kind"),
        reversal_pair_id=failed.get("reversal_pair_id"),
        failed_pair_generation=int(failed["pair_generation"]),
        next_pair_generation=active_generation,
        failed_member="odd" if failed_number % 2 == 1 else "even",
        is_final_boundary=failed_number == main_final_run_number(registry),
        affected_attempts=members,
        failed_scan=failed_scan_record(block),
        action=recovery_action(purpose="main", kind=block.get("kind")),
    )
    return state


def supersede_main_pair(base_dir, registry, block: dict) -> dict:
    """Supersede the failed pair generation (idempotent); raise if it cannot be."""

    provenance = getattr(registry, "provenance", None)
    if provenance is None:
        raise PairRecoveryError(
            "No research-provenance store is available.", reason_code="no_provenance_store"
        )
    failed = _failed_main_attempt(registry, block)
    recorded_generation = block.get("pair_generation")
    if recorded_generation is not None and int(recorded_generation) != int(failed["pair_generation"]):
        raise PairRecoveryError(
            "The block's recorded pair generation contradicts its attempt's manifest.",
            reason_code="pair_generation_mismatch",
        )
    members = _main_members(registry, failed)
    ref, digest = _recorded_evidence(base_dir, block)
    attempt_dir = provenance.find_main_attempt(failed["run_id"], failed["attempt_id"])
    try:
        disposition = provenance.pair_generation_disposition(
            failed["reversal_pair_id"], int(failed["pair_generation"])
        )
    except Exception as exc:  # noqa: BLE001
        raise PairRecoveryError(f"Pair supersession refused: {exc}") from exc
    other_reason = disposition["reason_class"]
    if (
        disposition["state"] == "superseded"
        and other_reason != BOUNDARY_REASON
        and disposition["active_generation"] > int(failed["pair_generation"])
        and disposition["active_generation_state"] == "active"
    ):
        # the pair is already scheduled for repeat for another technical
        # reason. Keep the existing finality untouched; record the boundary
        # evidence alongside it.
        _record_overlap(base_dir, failed, other_reason, ref, digest)
        return {
            "performed": True,
            "purpose": "main",
            "reversal_pair_id": failed["reversal_pair_id"],
            "superseded_generation": int(failed["pair_generation"]),
            "active_generation": disposition["active_generation"],
            "affected_attempts": members,
            "preserved_not_deleted": True,
            "already_superseded_by": other_reason,
            "boundary_evidence_ref": ref,
            "boundary_evidence_digest": digest,
            "final_technical_invalidity": None,
        }
    try:
        finality = provenance.supersede_pair_generation_for_boundary_failure(
            attempt_dir, technical_evidence_ref=ref, technical_evidence_digest=digest
        )
    except Exception as exc:  # ResearchProvenanceError and I/O; block stays active
        raise PairRecoveryError(f"Pair supersession refused: {exc}") from exc
    return {
        "performed": True,
        "purpose": "main",
        "reversal_pair_id": failed["reversal_pair_id"],
        "superseded_generation": int(failed["pair_generation"]),
        "active_generation": int(failed["pair_generation"]) + 1,
        "affected_attempts": members,
        "preserved_not_deleted": True,
        "final_technical_invalidity": finality,
    }


# ------------------------------------------------------------------ dispatch
def supersede_for_block(state, block: dict) -> dict:
    """Supersede whatever pair the active ``block`` belongs to, before it is cleared.

    Returns ``{"performed": False, ...}`` when the block names no pair this
    module can act on (legacy blocks, synthetic Runs, no provenance store) --
    the existing resolve behaviour is then unchanged. Raises
    :class:`PairRecoveryError` for a Main/hardware_system_test block that
    cannot be superseded, so the caller leaves the block active (fail closed).
    """

    purpose = str(block.get("scientific_purpose") or "").upper()
    hook = getattr(state, "campaign_pair_recovery", None)
    if hook is not None and hook["applies"](block):
        return hook["supersede"](block)
    if not purpose:
        # no recorded purpose. Fail closed and consistent with the status
        # view: Main only if the blocked attempt is in the Main ledger.
        registry = getattr(state, "attempt_registry", None)
        try:
            if registry is not None:
                _failed_main_attempt(registry, block)
                purpose = MAIN_PURPOSE
        except PairRecoveryError:
            pass
        names_a_pair = bool(
            block.get("blocked_after_attempt_id")
            or block.get("pair_generation") is not None
        )
        if not purpose and not names_a_pair:
            # Legacy/synthetic block: no purpose AND no attempt/generation identity (only the legacy reversal_pair citation, if any), so
            # there is nothing this module could supersede (unchanged behaviour).
            return {"performed": False, "reason_code": "no_pair_identity"}
        if not purpose:
            raise PairRecoveryError(
                "The boundary block records no scientific purpose and its blocked attempt "
                "is not in the Main attempt ledger; the block stays active.",
                reason_code="block_purpose_unknown",
            )
    if purpose == MAIN_PURPOSE:
        registry = getattr(state, "attempt_registry", None)
        if getattr(registry, "provenance", None) is None:
            return {"performed": False, "reason_code": "no_provenance_store"}
        return supersede_main_pair(state.protocols.base_dir, registry, block)
    return {"performed": False, "reason_code": "no_pair_identity"}


# ------------------------------------------------------------ D-158 one Resume
RESUME_CLEAR_REASON_CODE = "contact_block_cleared_by_resume"
NOT_VALID_KEEPS_REPEAT_REASON_CODE = "post_scan_not_valid_needs_repeat_the_pair"
NEXT_ACTION_AFTER_RESUME_CLEAR = "recollect_pair_from_odd_run_with_fresh_start_scan"


def _names_a_pair(block: dict) -> bool:
    return bool(block.get("blocked_after_attempt_id") or block.get("pair_generation") is not None)


# The words for a contact block live with the block (``boundary_contact``).
failed_electrodes = boundary_contact.failed_electrodes
failed_electrodes_text = boundary_contact.failed_electrodes_text


def resume_clears_contact_block(
    state,
    *,
    from_auto_retry: bool,
    operator_identity: Optional[str] = None,
    resume_pressed_at: Optional[float] = None,
    board_state: Optional[dict] = None,
    supersede=None,
) -> dict:
    """D-158: the operator's one Resume after re-gel/reseat clears a contact block.

    Replaces OF-08/FR-01 ("only a separate fresh passing scan clears a block").
    The engine's Resume (both purposes, Main and hardware_system_test) calls this
    once, AFTER any readiness/Continue check and immediately before it starts the
    repeated Run. Methodology conditions (pm293 section 1, accepted by the PM):

    * C5: an automatic retry (``from_auto_retry``) never clears a block: nothing is
      touched and the block is returned, so the engine keeps refusing.
    * A ``post_scan_not_valid`` block (a board fault) is never cleared here: nothing is
      touched; it keeps its own "Repeat the pair".
    * C1: the failed pair generation is superseded FIRST (idempotent: the
      provenance supersession and the TV ``recover_failed_pair`` are both
      idempotent for the same block), then the block is cleared; a crash in
      between leaves the block active and a second press supersedes nothing new.
    * C2: the clear ends the shared boundary scan and pops the cached Continue
      record, and arms the start-scan gate, so the repeated odd Run's start scan
      is a fresh hardware transaction later than this press and the block.
    * C3: a failed or not-valid gate scan aborts that Run before any condition
      (conductor); the block is already cleared, so the next Resume supersedes
      nothing and re-collects the same slot.
    * C4: the history entry says ``resolved_by: "resume_start_scan_gate"``,
      ``scan_taken: False``; the blocked Run stays never accepted.

    ``supersede``: callable(block) -> dict; default :func:`supersede_for_block`
    (the Main attempt registry, or ``state.campaign_pair_recovery`` for a
    hardware_system_test campaign). Raises :class:`PairRecoveryError` (block left
    active) when the pair cannot be superseded or the block changed meanwhile.
    """

    base_dir = state.protocols.base_dir
    block = boundary_contact.active_block(base_dir)
    if block is None:
        return {"performed": False, "reason_code": "no_active_boundary_block", "block": None}
    if from_auto_retry:
        return {"performed": False, "reason_code": "auto_retry_never_clears_block", "block": block}
    if post_scan_not_valid.is_not_valid_block(block):
        return {"performed": False, "reason_code": NOT_VALID_KEEPS_REPEAT_REASON_CODE, "block": block}
    pressed_at = float(resume_pressed_at) if resume_pressed_at is not None else time.time()
    supersession = (supersede or (lambda item: supersede_for_block(state, item)))(block)
    if not (supersession or {}).get("performed") and _names_a_pair(block):
        raise PairRecoveryError(
            "The failed pair could not be superseded "
            f"({(supersession or {}).get('reason_code')}); the block stays active.",
            reason_code="pair_not_superseded",
        )
    discarded = False
    discard = getattr(state.protocols, "discard_pending_preflight_record", None)
    if callable(discard):
        discarded = bool(discard(reason=boundary_contact.RESUME_START_SCAN_GATE))
    cleared = boundary_contact.clear_block_at_resume(
        base_dir,
        expected_block=block,
        resume_record={
            "resume_pressed_at": pressed_at,
            "operator_identity": operator_identity,
            "board_state_at_press": dict(board_state or {}),
            "pair_superseded": bool((supersession or {}).get("performed")),
        },
    )
    if cleared is None:
        raise PairRecoveryError(
            "The contact block changed while Resume was clearing it; nothing was cleared.",
            reason_code="boundary_block_changed",
        )
    return {
        "performed": True,
        "reason_code": RESUME_CLEAR_REASON_CODE,
        "resolved_by": boundary_contact.RESUME_START_SCAN_GATE,
        "scan_taken": False,
        "block": cleared,
        "block_kind": cleared.get("kind"),
        "failed_electrodes": failed_electrodes(cleared),
        "pair_recovery": supersession,
        "continue_record_discarded": discarded,
        "resume_pressed_at": pressed_at,
        "next_action": NEXT_ACTION_AFTER_RESUME_CLEAR,
    }
