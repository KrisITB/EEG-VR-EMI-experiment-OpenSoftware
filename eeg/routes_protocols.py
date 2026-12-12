"""Protocol registry, execution, and operator gate API route registration."""

from __future__ import annotations

import asyncio
import json
import logging
import shutil

from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool

from eeg.app_runtime.protocol_bridge import run_preflight_scan_with_completion
from eeg.app_runtime.ws_manager import broadcast_typed
from eeg.api_models import (
    AcquisitionPurposeSelectPayload,
    BoundaryContactResolvePayload,
    MockExperimentRunStartPayload,
    MainRunAcceptancePayload,
    MainCollectionAbortPayload,
    MainCollectionContinuePayload,
    MainCollectionStartPayload,
    PipelineTestPurposeConfirmPayload,
    MainExperimentAttemptDecisionPayload,
    ProtocolContinuePayload,
    ProtocolStartPayload,
    StudyStateTransitionPayload,
)
from eeg.contracts.purpose import AcquisitionPurpose
from eeg.run_start_purpose import frozen_mismatch_refusal
from eeg.headset_session import (
    attach_headset_restore,
    headset_gate_in_scope,
    headset_gate_reason,
    restore_headset,
    wake_and_verify_headset,
)
from eeg.acquisition.main_experiment import (
    MainExperimentAuthority,
    MainExperimentAuthorityError,
)
from eeg.acquisition.main_collection import (
    CallbackMainCollectionExecutor,
    MainCollectionController,
)
from eeg.acquisition.attempts import AttemptRegistry
from eeg.acquisition.main_collection_storage import check_main_run_storage
from eeg.operational_qc import (
    MainRunOperationalQCError,
    MainRunProgression,
    verify_main_run_operational_qc,
)
from eeg.operational_qc.main_run import MainRunBoundaryRefusalError
from eeg.main_auto_accept import auto_accept_main_run
from eeg.operational_qc.automation import reconcile_main_operational_qc
from eeg.operational_qc.qc_record import live_device_identity
from eeg.contracts.canonical_json import (
    always_full_rehash,
    full_rehash_scope,
    hash_each_file_once,
    run_trusting_unchanged_files,
    trusting_unchanged_files,
)
from eeg.contracts.study_state import StudyStateError
from eeg import freeze_facts, unlock_facts
from eeg.main_readiness_preview import main_readiness_rows
from eeg import allow_freeze, tv_mode
from eeg.acquisition.study_state import build_freeze_preview, build_unlock_preview, planned_vs_collected_text
from eeg.acquisition.continue_readiness import evaluate_continue_readiness
from eeg.operator_flow import ProtocolOperatorFlow, ProtocolOperatorFlowError
from eeg import headset_health_log, pair_recovery
from eeg.protocol_execution import boundary_contact, post_scan_not_valid
from eeg.protocols.run_manager import RunStopIncompleteError
from eeg.routes_pre_run import build_readiness_checks
from eeg.pre_run_readiness import signature_refusal
from eeg.protocol_signing import one_content_build_per_evaluation
from eeg.testing.cyton_daisy_timing_collector import TimingStopRecordNotSaved, stop_timing_recording_owning_run
from eeg.protocol_start_service import (
    DEDICATED_MAIN_AUTHORITY as _DEDICATED_MAIN_AUTHORITY,
    DEDICATED_MAIN_START as _DEDICATED_MAIN_START,
    DEDICATED_MOCK_START as _DEDICATED_MOCK_START,
    EXPERIMENT1_PROTOCOL_IDS,
    abort_started_main_attempt_safely,
    experiment1_acquisition_gate,
    start_protocol_use_case,
    wait_for_run_starts_in_flight,
)

logger = logging.getLogger("eeg-vr-emi")

MAIN_COLLECTION_DISK_USAGE_PROVIDER = shutil.disk_usage

_RESTART_INCOMPLETE_STATUSES = frozenset({"RESERVED", "RECORDING"})
_RESTART_SD_REQUIRED_STATUSES = frozenset({"ACQUISITION_COMPLETE", "AWAITING_SD"})
_RESTART_QC_RECONCILIATION_STATUSES = frozenset(
    {"SD_ATTACHED", "EXTRACTING", "FINALIZING", "QC_RUNNING"}
)



def _ruling2_repeat_pair_refusal(
    block_history: dict,
    *,
    current_slot,
    attempt_id,
    run_id,
    reconciliation_reason: str,
) -> dict:
    """Shared refusal shape (item-3-phase-4 review).

    Built once so the acceptance-cursor check in
    :func:`reconcile_main_collection_attempt` and its defensive
    acquisition-cursor fallback produce byte-identical response shapes.
    """

    reversal_pair = block_history.get("reversal_pair") or {}
    pair_note = ""
    if reversal_pair.get("reversal_pair_id"):
        pair_note = (
            " This boundary scan sits in reversal pair "
            f"{reversal_pair['reversal_pair_id']!r} (Run slot "
            f"{reversal_pair.get('run_slot_id')!r}); BOTH Runs of "
            "that pair must be repeated, not only this one."
        )
    if post_scan_not_valid.is_not_valid_block(block_history):
        # A not-valid end-of-Run contact check (board fault): the pair is recorded
        # again from its odd Run, never "both Runs" after an odd-Run failure.
        reason = (
            post_scan_not_valid.block_text(block_history)
            + " This Run is never offered for hand acceptance."
        )
    else:
        reason = (
            "This Run's own boundary contact scan (after the Run) failed "
            "at least once; it is never offered for hand acceptance, "
            "even if a later fresh scan cleared the block for the "
            "next Run." + pair_note
        )
    return {
        "ready": False,
        "reason_code": "own_boundary_scan_failed_repeat_pair",
        "reason": reason,
        "next_action": "repeat_both_runs_of_reversal_pair",
        # The block's kind and the odd Run the pair is recorded again from: the
        # controller keeps them on its pause so the Main panels can branch.
        "block_kind": post_scan_not_valid.block_kind_fields(block_history)["kind"],
        "repeat_from_run": post_scan_not_valid.block_kind_fields(block_history)["repeat_from_run"],
        "current_slot": current_slot,
        "attempt_id": attempt_id,
        "run_id": run_id,
        "attempt_status": "QC_PASSED",
        "reconciliation_reason": reconciliation_reason,
    }


@always_full_rehash
def reconcile_main_collection_attempt(
    attempt_registry,
    *,
    invocation_reason: str,
    controller_state: dict | None = None,
    boundary_base_dir=None,
) -> dict:
    """Reconcile one current attempt without destroying valid acquired evidence.

    ``boundary_base_dir`` (confirmed by the operator) "A Run whose own
    post-scan failed is never offered for hand acceptance; both Runs of the
    reversal pair are repeated (/OF-08); the Resume screen says so."
    Optional so existing callers/tests that never touch a boundary-contact
    block keep working unchanged; when given (the live route always passes
    ``state.protocols.base_dir``, the one boundary-contact base_dir used
    everywhere else -- see ``eeg.main_auto_accept``/``ProtocolConductor``),
    a ``QC_PASSED`` attempt whose own post-scan was ever blocked is refused
    for ``accept_run_and_advance`` even if a fresh scan has since cleared
    the block for the *next* Run -- clearing only unblocks the next Run's
    pre-phase (``eeg.protocol_execution.boundary_contact`` module
    docstring), it does not retroactively make THIS Run's own failed
    post-scan acceptable.
    """

    reason = str(invocation_reason or "").strip()
    if reason not in {
        "server_restart_recovery",
        "operator_abort_retry",
        # "Pause after this pair", and the "Pause after this Run" code a saved pause may carry.
        "operator_pause_after_pair",
        "operator_pause_after_run",
        "gate_pause_retry",
        "internal_failure_retry",
    }:
        return {
            "ready": False,
            "reason_code": "reconciliation_reason_not_supported",
            "reason": "Main collection reconciliation requires an explicit supported invocation reason.",
            "next_action": "operator_review_required",
        }

    #  (independent review, CHANGES_REQUIRED
    # on item-3-phase-4) The block-history check below only ever ran
    # against `current`, the slot `reconcile_main_collection_attempt` is
    # keyed on. switched that slot from the *acceptance* cursor
    # (`recommended_main_experiment_slot`) to the *acquisition* cursor
    # (`active_main_acquisition_slot`), which by definition skips any slot
    # already in `MAIN_SAFELY_ACQUIRED_STATUSES` -- and `QC_PASSED` is one of
    # those statuses. So after the swap, `current` can never again land on
    # a `QC_PASSED` slot, and the check (which only fires on the
    # `QC_PASSED` branch further down) became permanently unreachable: a Run
    # whose own post-scan failed was silently offered for acceptance once
    # acquisition moved past it. This block runs the check
    # separately, against the *acceptance*-cursor slot -- the earliest slot
    # still awaiting hand-acceptance, which is exactly where an unresolved
    # QC_PASSED-with-a-failed-own-scan attempt sits -- so it fires
    # regardless of which slot the acquisition-cursor logic below is
    # currently reasoning about. This must run before, and independently of,
    # the acquisition-cursor SD-ingest/QC-reconciliation logic below: neither
    # check is allowed to blind the other.
    if boundary_base_dir is not None:
        acceptance_slot = attempt_registry.recommended_main_experiment_slot()
        acceptance_unresolved = (
            attempt_registry.unresolved_main_experiment_attempt(acceptance_slot)
            if acceptance_slot is not None
            else None
        )
        if (
            acceptance_unresolved is not None
            and str(acceptance_unresolved.get("status") or "").upper() == "QC_PASSED"
        ):
            block_history = boundary_contact.find_block_history_for_run(
                boundary_base_dir,
                run_id=str(acceptance_unresolved.get("run_id") or ""),
                attempt_id=acceptance_unresolved.get("attempt_id"),
                scientific_purpose="MAIN_EXPERIMENT",
            )
            if block_history is not None:
                return _ruling2_repeat_pair_refusal(
                    block_history,
                    current_slot=acceptance_slot,
                    attempt_id=acceptance_unresolved.get("attempt_id"),
                    run_id=acceptance_unresolved.get("run_id"),
                    reconciliation_reason=reason,
                )

    # this
    # must reconcile the *acquisition* cursor (the slot actually being
    # recorded/in flight right now), never `recommended_main_experiment_
    # slot`'s *acceptance* cursor (the earliest slot still awaiting
    # hand-acceptance). On a real Cyton overnight campaign every finished
    # Run sits at AWAITING_SD (safely acquired, but not yet hand-accepted)
    # until morning -- using the acceptance cursor here would report that
    # earlier, already safely-acquired Run as the blocker on EVERY later
    # Continue/Resume, even though it isn't blocking anything and the real
    # acquisition has long since moved on. Mirrors B1's abort-target fix
    # (`AttemptRegistry.active_main_acquisition_slot`'s own docstring).
    current = attempt_registry.active_main_acquisition_slot()
    unresolved = (
        attempt_registry.unresolved_main_experiment_attempt(current)
        if current is not None
        else None
    )
    if unresolved is None:
        return {
            "ready": True,
            "reason_code": "no_unresolved_attempt",
            "current_slot": current,
            "reconciliation_reason": reason,
        }

    status = str(unresolved.get("status") or "").upper()
    evidence = {
        "current_slot": current,
        "attempt_id": unresolved.get("attempt_id"),
        "run_id": unresolved.get("run_id"),
        "attempt_status": status,
        "reconciliation_reason": reason,
    }
    if status in _RESTART_SD_REQUIRED_STATUSES:
        return {
            **evidence,
            "ready": False,
            "reason_code": "sd_ingest_required",
            "reason": "Ingest the current Run's SD evidence first.",
            "next_action": "ingest_current_run_sd_evidence",
        }
    if status in _RESTART_QC_RECONCILIATION_STATUSES:
        return {
            **evidence,
            "ready": False,
            "reason_code": "operational_qc_reconciliation_required",
            "reason": "Reconcile the current Run's deterministic operational QC first.",
            "next_action": "reconcile_current_run_operational_qc",
        }
    if status == "QC_PASSED":
        # This branch is reachable only when `current` (the acquisition
        # cursor) itself happens to sit on a QC_PASSED slot; per that
        # docstring QC_PASSED is in MAIN_SAFELY_ACQUIRED_STATUSES, so the
        # acquisition cursor should never actually land here -- the
        # equivalent check above is what now does this work against
        # the acceptance cursor. Kept as a defensive fallback in case that
        # invariant ever changes; it is not dead code to be deleted, since
        # its precondition is enforced elsewhere, not here.
        block_history = None
        if boundary_base_dir is not None:
            block_history = boundary_contact.find_block_history_for_run(
                boundary_base_dir,
                run_id=str(unresolved.get("run_id") or ""),
                attempt_id=unresolved.get("attempt_id"),
                scientific_purpose="MAIN_EXPERIMENT",
            )
        if block_history is not None:
            return _ruling2_repeat_pair_refusal(
                block_history,
                current_slot=current,
                attempt_id=unresolved.get("attempt_id"),
                run_id=unresolved.get("run_id"),
                reconciliation_reason=reason,
            )
        return {
            **evidence,
            "ready": False,
            "reason_code": "human_acceptance_required",
            "reason": "Accept Run and Advance first.",
            "next_action": "accept_run_and_advance",
        }
    if status in _RESTART_INCOMPLETE_STATUSES:
        run_dir = attempt_registry.find_attempt_dir(
            str(unresolved.get("attempt_key") or unresolved["run_id"])
        )
        stop_context = (controller_state or {}).get("terminal_stop_context") or {}
        # The same abort reason the stop-time path writes (abort_collection_current) a stop that
        # names its own abort reason ("Stop this Run now": ``operator_stopped``) keeps it here.
        reason_code = str(
            stop_context.get("abort_reason")
            or stop_context.get("reason_code")
            or "server_restart_interrupted_incomplete_attempt"
        )
        transition_details = {
            "reason": reason_code,
            "abort_reason": reason_code,
            "reconciliation_reason": reason,
            "prior_status": status,
        }
        if stop_context.get("requester") == "live_gate":
            transition_details["live_rail_safety"] = dict(
                stop_context.get("evidence") or {}
            )
        aborted = attempt_registry.transition(
            run_dir,
            "ABORTED",
            **transition_details,
        )
        return {
            **evidence,
            "ready": True,
            "reason_code": "interrupted_attempt_aborted_for_same_slot_retry",
            "attempt_status": str(aborted.get("status") or "ABORTED").upper(),
            "next_action": "retry_same_slot_from_epoch_1",
        }
    return {
        **evidence,
        "ready": False,
        "reason_code": "attempt_state_requires_operator_review",
        "reason": (
            f"Current attempt state {status or 'UNKNOWN'} was preserved and requires operator review."
        ),
        "next_action": "operator_review_required",
    }


async def auto_accept_qc_passed_attempt(
    state, attempt: dict, base: dict, phase_changed, *, stop_requested=None
) -> dict:
    """slot outcome for a ``QC_PASSED`` Main attempt (called by the Main slot executor).

    QC passed + this Run's boundary scan passed is accepted automatically
    through the same authority transaction a human accept uses; anything else
    stops with a reason code and next action.

    ``stop_requested``: re-checked immediately before committing the accept
    transaction, not only by the caller earlier in ``execute_collection_slot``
    -- an operator Stop landing in the brief window between QC finishing and
    this commit must not be silently lost. Optional so a caller with no stop
    signal to offer (there is none today) keeps working unchanged.
    """

    if stop_requested is not None and stop_requested.is_set():
        return {**base, "status": "aborted", "reason_code": "stop_requested_before_auto_accept"}
    await phase_changed("accepting", base)
    outcome = await run_in_threadpool(
        auto_accept_main_run,
        progression=MainRunProgression(
            attempt_registry=state.attempt_registry,
            frozen_allocation=state.frozen_allocation,
            study_state=state.experiment1_study_state,
            boundary_base_dir=state.protocols.base_dir,
        ),
        base_dir=state.protocols.base_dir,
        attempt=attempt,
    )
    if outcome.get("status") == "accepted":
        outcome["accepted_count"] = len(state.attempt_registry.accepted_main_experiment_slots())
    return {**base, **outcome}


def _main_runtime_fingerprint(state):
    """the running runtime fingerprint, read the way Arm reads it."""

    from eeg import routes_arm

    return routes_arm._known_runtime_fingerprint(state)


def register_protocol_routes(app, state, bfm, ws_mgr) -> None:
    """
    Register API routes for protocol registry, execution, and operator gates.

    Parameters
    ----------
    app : FastAPI
        The FastAPI application instance.
    state : AppState
        The global application state.
    bfm : BoardManager
        The board manager handling the EEG hardware/emulator.
    ws_mgr : WebSocketManager
        The WebSocket manager for broadcasting updates.
    """
    # Item 3 (.1, "one door, real brake") built once so every
    # readiness_check call re-derives live state, never a cached snapshot
    # -- same shared builder eeg/routes_pair_state.py's Continue door uses.
    readiness_checks = build_readiness_checks(state, bfm)

    def _operator_flow_readiness_check(pair_binding) -> dict:
        return evaluate_continue_readiness(
            connections_check=readiness_checks["connections"],
            liveness_check=readiness_checks["device_liveness"],
            policy_check=readiness_checks["policy"],
            # Gate 6 (MainExperimentAuthority) deliberately omitted --
            #  (round #2) it is a
            # Main-collection authorization gate, not pair-level readiness,
            # and can never pass while Main is unauthorised (CLAUDE.md §2
            # rule 4). See eeg.acquisition.continue_readiness's module
            # docstring.
            link_readiness_check=readiness_checks.get("link_readiness"),
            pair_binding=pair_binding,
        )

    def operator_flow() -> ProtocolOperatorFlow:
        """
        Create a ProtocolOperatorFlow instance for the current state.

        Returns
        -------
        ProtocolOperatorFlow
            An initialized operator flow instance for managing gates.
        """
        # Instantiate the flow using current gate, conductor, and protocol managers
        return ProtocolOperatorFlow(
            gate_manager=state.operator_gate,
            protocol_conductor=state.protocol_conductor,
            protocol_manager=state.protocols,
            readiness_check=_operator_flow_readiness_check,
        )

    def main_authority() -> MainExperimentAuthority:
        return MainExperimentAuthority(
            study_state=state.experiment1_study_state,
            frozen_allocation=state.frozen_allocation,
            attempt_registry=state.attempt_registry,
            investigator_validation=state.investigator_validation,
            boundary_base_dir=getattr(getattr(state, "protocols", None), "base_dir", None),
        )

    def main_device_sources() -> tuple[str, str]:
        return (
            state.eeg_device.state.active_source.value,
            state.vr_device.state.active_source.value,
        )

    def production_main_storage_check() -> dict:
        return check_main_run_storage(
            state.attempt_registry.data_root,
            disk_usage_provider=MAIN_COLLECTION_DISK_USAGE_PROVIDER,
        )

    def server_live_rail_status() -> dict:
        provider = getattr(bfm, "live_rail_status", None)
        if callable(provider):
            return provider()
        return {
            "schema_version": "experiment1_live_rail_state.v1",
            "status": "unavailable",
            "channels": [],
            "rail_channel_mask": 0,
            "unavailable_reason": "live_rail_authority_not_available",
        }

    def live_rail_start_block() -> dict | None:
        live = server_live_rail_status()
        status = str(live.get("status") or "unavailable")
        if status == "clear":
            return None
        if status == "railed":
            channels = ", ".join(str(value) for value in live.get("channels") or [])
            return {
                "reason_code": "live_wireless_rail_present",
                "message": (
                    "Live Wireless amplifier rail is present"
                    + (f" on {channels}. " if channels else ". ")
                    + "Reapply gel/check contact and wait until the live rail indicator clears before continuing."
                ),
                "live_rail_safety": live,
            }
        return {
            "reason_code": "live_wireless_rail_state_unavailable",
            "message": (
                "The current server-owned live Wireless rail state cannot be evaluated. "
                "Restore the EEG stream and wait for a current clean observation before continuing."
            ),
            "live_rail_safety": live,
        }

    @app.get("/api/acquisition/purpose")
    async def acquisition_purpose_status():
        return state.acquisition_purpose.status()

    @app.post("/api/acquisition/purpose/select")
    async def acquisition_purpose_select(payload: AcquisitionPurposeSelectPayload):
        if payload.purpose == "MAIN_EXPERIMENT":
            return JSONResponse(
                status_code=409,
                content={
                    "reason_code": "main_experiment_dedicated_start_required",
                    "error": "MAIN_EXPERIMENT is implicit on the Campaign page and cannot be client-selected.",
                },
            )
        try:
            result = state.acquisition_purpose.select(payload.purpose)
        except (RuntimeError, ValueError) as exc:
            return JSONResponse(status_code=409, content={"error": str(exc)})
        return result

    @app.post("/api/acquisition/purpose/confirm")
    async def acquisition_purpose_confirm(payload: PipelineTestPurposeConfirmPayload):
        try:
            return state.acquisition_purpose.confirm_pipeline_test(payload.confirmation_token)
        except (RuntimeError, ValueError) as exc:
            return JSONResponse(status_code=409, content={"error": str(exc)})

    @app.delete("/api/acquisition/purpose")
    async def acquisition_purpose_clear():
        try:
            return state.acquisition_purpose.clear()
        except RuntimeError as exc:
            return JSONResponse(status_code=409, content={"error": str(exc)})

    @app.get("/api/experiments/experiment1.v1/study-state")
    async def experiment1_study_state_status():
        status = state.experiment1_study_state.status()
        # D-19: display only; no press comes here. pm622: off the loop (it validates the accepted index).
        accepted = await run_in_threadpool(
            run_trusting_unchanged_files, state.attempt_registry.accepted_main_experiment_slots
        )
        eeg_source, quest_source = main_device_sources()
        live_identity = live_device_identity(state, bfm)

        def authority_one_signing_build() -> dict:
            # pm427/pm431: off the loop, and one Protocol content build serves this one
            # evaluation (it was several). This read is display only: no press comes here.
            with one_content_build_per_evaluation(), trusting_unchanged_files():
                return main_authority().status(
                    eeg_source=eeg_source,
                    quest_source=quest_source,
                    live_identity=live_identity,
                )

        authority = await run_in_threadpool(authority_one_signing_build)
        current_slot = await run_in_threadpool(
            run_trusting_unchanged_files, state.attempt_registry.recommended_main_experiment_slot
        )
        planned = status.get("planned_run_count")
        return {
            **status,
            "accepted_main_runs": len(accepted),
            # PM pm162: the live accepted count beside the planned count (the study-state
            # record carries the accepted slots only from collection completion on).
            "accepted_run_count": len(accepted),
            "planned_vs_collected": (
                planned_vs_collected_text(planned, len(accepted)) if planned is not None else None
            ),
            "accepted_main_experiment_slots": accepted,
            "current_allocation_slot": current_slot,
            "main_experiment_authority": authority,
        }

    @app.get("/api/experiments/experiment1.v1/study-state/freeze-preview")
    async def experiment1_study_state_freeze_preview():
        """Read-only: the freeze record the software would write now, what is
        missing, why it would refuse, and any notes. Writes
        nothing. D4: nothing is typed; ``freeze_record_digest`` is the digest of
        the computed values (``digest_final`` False), because the freeze adds its
        own time, inside the digest."""

        facts = await run_in_threadpool(freeze_facts.collect_freeze_facts, state, bfm)
        current = state.experiment1_study_state.current()
        # pm224: judged on the same facts the press adds (study phase, --allow-freeze),
        # so the preview and the press never disagree.
        freeze_allowed = allow_freeze.enabled()
        preview = build_freeze_preview(
            {**facts, "study_phase": current["study_phase"], "freeze_enabled": freeze_allowed}
        )
        # D6 (pm146): what Main would still refuse after the freeze, as
        # information only (never a freeze refusal). Same read-only status the
        # Main start uses; nothing is written.
        main_readiness = await run_in_threadpool(main_readiness_after_freeze, current.get("record_refs") or {})
        return {
            **preview,
            "study_phase": current["study_phase"],
            "freeze_allowed": freeze_allowed,
            "tv_mode": tv_mode.enabled(),
            "main_readiness": main_readiness,
            # PM pm162: the Main planned Run count the first booking would record (24 by default).
            "planned_run_count": state.experiment1_study_state.status().get("planned_run_count"),
        }

    def main_readiness_after_freeze(record_refs: dict) -> list[dict]:
        from eeg.study_config import StudyConfigError, load as load_study_config

        authority_status = None
        authority_error = None
        try:
            eeg_source, quest_source = main_device_sources()
            authority_status = main_authority().status(
                eeg_source=eeg_source,
                quest_source=quest_source,
                live_identity=live_device_identity(state, bfm),
            )
        except Exception as exc:  # noqa: BLE001 -- an unreadable status is one 'unknown' row
            authority_error = str(exc) or type(exc).__name__
        try:
            study_config = load_study_config()
        except (StudyConfigError, OSError, ValueError):
            study_config = None
        # D1(a): the signed quality-limits line Main's attempt snapshot reads
        # (read-only; ``current_approval`` only loads the store).
        quality_limits_approval = None
        quality_limits_error = None
        try:
            quality_limits_approval = state.investigator_validation.current_approval("operational_qc_policy")
        except Exception as exc:  # noqa: BLE001 -- an unreadable store is one 'unknown' row
            quality_limits_error = str(exc) or type(exc).__name__
        return main_readiness_rows(
            authority_status=authority_status,
            authority_error=authority_error,
            study_config=study_config,
            record_refs=record_refs,
            quality_limits_approval=quality_limits_approval,
            quality_limits_error=quality_limits_error,
        )

    @app.get("/api/experiments/experiment1.v1/study-state/unlock-preview")
    async def experiment1_study_state_unlock_preview():
        """Read-only: the analysis unlock record the software would write now
        (pm144), why it would refuse (reason codes; the Runs without a verified
        extraction are named), and any notes. Writes nothing. Nothing is typed;
        ``analysis_unlock_record`` is the digest of the computed values
        (``digest_final`` False), because the unlock adds its own time."""

        # D-19: the preview records nothing and may trust unchanged files; the POST transition below does not.
        facts = await run_in_threadpool(
            lambda: unlock_facts.collect_unlock_facts(state, trust_unchanged_files=True)
        )
        current = state.experiment1_study_state.current()
        preview = build_unlock_preview(
            {**facts, "study_phase": current["study_phase"], "record_refs": current.get("record_refs", {})}
        )
        return {**preview, "study_phase": current["study_phase"]}

    @app.post("/api/experiments/experiment1.v1/study-state/transitions")
    async def experiment1_study_state_transition(payload: StudyStateTransitionPayload):
        try:
            if payload.new_phase == "analysis_unlocked":
                # pm144: the unlock record is built by the software and takes NO
                # typed input; any record_refs key is a typed override.
                overrides = sorted(payload.record_refs)
                if overrides:
                    raise StudyStateError(
                        "unlock_typed_override_rejected",
                        "The analysis unlock takes no typed values; every unlock field is computed by the software",
                        details={"rejected": overrides},
                    )
                facts = await run_in_threadpool(unlock_facts.collect_unlock_facts, state)
                if payload.software_commit != facts.get("software_head"):
                    raise StudyStateError(
                        "unlock_software_commit_not_head",
                        "The transition commit must be the software HEAD the unlock records",
                        details={"software_head": facts.get("software_head")},
                    )
                return await run_in_threadpool(
                    lambda: state.experiment1_study_state.unlock_analysis(facts=facts, reason=payload.reason)
                )
            if payload.new_phase == "preregistration_frozen" and not allow_freeze.enabled():
                # pm224: refused first, writing nothing and reading no facts.
                raise StudyStateError(allow_freeze.REASON_CODE, allow_freeze.MESSAGE)
            if payload.new_phase == "preregistration_frozen":
                # M1, D4 (pm143): the freeze record is built by the software and
                # takes NO typed input; any record_refs key is a typed override.
                overrides = sorted(payload.record_refs)
                if overrides:
                    raise StudyStateError(
                        "freeze_typed_override_rejected",
                        "The freeze takes no typed values; every freeze field is computed by the software",
                        details={"rejected": overrides},
                    )
                facts = await run_in_threadpool(freeze_facts.collect_freeze_facts, state, bfm)
                if payload.software_commit != facts.get("software_head"):
                    raise StudyStateError(
                        "freeze_software_commit_not_head",
                        "The transition commit must be the software HEAD the freeze records",
                        details={"software_head": facts.get("software_head")},
                    )
                return state.experiment1_study_state.freeze(facts=facts, reason=payload.reason)
            if payload.new_phase == "collection_complete":

                def collection_complete_authority() -> tuple[list, list]:
                    # D-19: a decision point, never trusts the display cache; pm622: one full pass for
                    # both reads (one scope), off the event loop.
                    with full_rehash_scope():
                        return (
                            state.attempt_registry.accepted_main_experiment_slots(),
                            state.attempt_registry.accepted_main_experiment_attempt_records(),
                        )

                accepted, accepted_records = await run_in_threadpool(collection_complete_authority)
                if payload.record_refs.get("accepted_main_experiment_slots") != accepted:
                    raise StudyStateError(
                        "collection_complete_attempt_registry_mismatch",
                        "Collection-completion slots must exactly match accepted attempt authority",
                    )
                if (
                    payload.record_refs.get("accepted_main_experiment_attempt_records")
                    != accepted_records
                ):
                    raise StudyStateError(
                        "collection_complete_attempt_record_mismatch",
                        "Collection-completion records must match accepted attempt authority",
                    )
            transitioned = state.experiment1_study_state.transition(
                payload.new_phase,
                reason=payload.reason,
                software_commit=payload.software_commit,
                methodology_digest=payload.methodology_digest,
                record_refs=payload.record_refs,
            )
            if payload.new_phase == "collection_complete":
                # collection end disconnects (restores) the headset, once.
                restore = await asyncio.to_thread(restore_headset, getattr(state, "quest", None), "campaign_end")
                return attach_headset_restore(transitioned, restore)
            return transitioned
        except (StudyStateError, ValueError) as exc:
            return JSONResponse(
                status_code=409,
                content=(
                    exc.to_dict()
                    if isinstance(exc, StudyStateError)
                    else {"reason_code": "invalid_study_phase", "message": str(exc)}
                ),
            )

    @app.get("/api/experiments/experiment1.v1/main-run")
    async def experiment1_main_run_status():
        reconciliation = await run_in_threadpool(
            reconcile_main_operational_qc,
            data_root=state.attempt_registry.data_root,
            attempt_registry=state.attempt_registry,
        )
        eeg_source, quest_source = main_device_sources()
        live_identity = live_device_identity(state, bfm)
        # pm363: the authority scans the attempt records; off the loop.
        result = await run_in_threadpool(
            run_trusting_unchanged_files,  # D-19: display only; the reconciliation above keeps full re-hash
            lambda: main_authority().status(
                eeg_source=eeg_source,
                quest_source=quest_source,
                live_identity=live_identity,
            ),
        )
        result["operational_qc_reconciliation"] = reconciliation
        return result

    async def collection_authority_status() -> dict:
        eeg_source, quest_source = main_device_sources()
        authority = main_authority()
        provisional_status = getattr(authority, "provisional_status", None)
        live_identity = live_device_identity(state, bfm)
        read = provisional_status if callable(provisional_status) else authority.status
        # pm622: off the event loop (the board streams between Runs), trusting unchanged files. This read
        # (Run boundary, End, the count refresh after a card import, collection start/continue) is not a
        # D-19 point: every Run start re-verifies every accepted raw file in full before it records (the
        # authority's prepare_provisional_start and the reservation), and pre-run and resume do too. A
        # changed file is re-hashed here and a mismatch still raises.
        result = await asyncio.to_thread(
            run_trusting_unchanged_files,
            lambda: read(eeg_source=eeg_source, quest_source=quest_source, live_identity=live_identity),
        )
        # MainExperimentAuthority remains the gate owner. The controller checks
        # this projection before every reservation, never a browser Run number.
        storage = production_main_storage_check()
        result["storage_ready"] = storage["passed"] is True
        result["storage_check"] = storage
        result["live_rail_safety"] = server_live_rail_status()
        if not result["storage_ready"]:
            result["status"] = "blocked"
            result["start_allowed"] = False
            result["blocking_reasons"] = [
                *list(result.get("blocking_reasons") or []),
                storage["human_reason"],
            ]
        return result

    def main_collection_ended_block():
        """End on a paused Main collection: an ended (finished) collection starts no Run."""
        controller = getattr(state, "main_collection_controller", None)
        refusal = getattr(controller, "ended_refusal", None)
        text = refusal() if callable(refusal) else None
        if text is None:
            return None
        return JSONResponse(status_code=409, content={"reason_code": "main_collection_ended", "error": text})

    # PM pm165 ("Keep stream like TV"): True while a completed Main Run left the
    # board streaming for the next Run (the collection releases it on every exit:
    # ``MainCollectionController._release_held_stream`` -> ``release_main_held_stream``).
    # ``start_in_flight``: a Main collection start owns the board from before its
    # headset wake and stop check (eeg-review F4) to the start door's return;
    # nothing releases underneath it.
    from eeg.routes_campaign import release_held_stream, start_plain_run_with_hold, stream_hold_for

    main_stream_hold = stream_hold_for(state)

    async def release_main_held_stream(reason: str = "collection_release"):
        """Release the stream a Main Run left running -- the merged release
        (``eeg.routes_campaign.release_held_stream``, plan C2): stopped and released
        through the conductor runtime's ``stop_eeg_stream`` (``BrainFlowManager.stop``),
        exactly as a plain Run's end does; on a raise or ``{"status": "error"}`` the hold
        is kept (eeg-review F2). None when nothing is held or a start is in flight."""

        return await release_held_stream(state, reason)

    async def start_provisional_main_slot(slot: int, *, operator_label: str, more_runs_follow: bool = False):
        if (ended := main_collection_ended_block()) is not None:
            return ended
        storage = production_main_storage_check()
        if storage["passed"] is not True:
            return JSONResponse(
                status_code=409,
                content={
                    "reason_code": storage["reason_code"],
                    "message": storage["human_reason"],
                    "storage_check": storage,
                },
            )
        live_block = live_rail_start_block()
        if live_block is not None:
            return JSONResponse(status_code=409, content=live_block)
        eeg_source, quest_source = main_device_sources()
        live_identity = live_device_identity(state, bfm)
        with hash_each_file_once():  # pm622: one Run start, one full pass over the accepted raw data
            return await _start_provisional_main_slot(
                slot, eeg_source, quest_source, live_identity,
                operator_label=operator_label, more_runs_follow=more_runs_follow,
            )

    async def _start_provisional_main_slot(
        slot: int, eeg_source: str, quest_source: str, live_identity, *, operator_label: str, more_runs_follow: bool,
    ):
        try:
            # D-19 Run start: a full re-verification (``@always_full_rehash``), off the event loop (pm622);
            # the reservation inside the start below joins this computation, so each raw file is read once.
            prepared = await asyncio.to_thread(
                main_authority().prepare_provisional_start,
                int(slot),
                eeg_source=eeg_source,
                quest_source=quest_source,
                live_identity=live_identity,
            )
            state.acquisition_purpose.activate_main_experiment_for_server()
        except (MainExperimentAuthorityError, StudyStateError, RuntimeError) as exc:
            content = (
                exc.to_dict()
                if isinstance(exc, MainExperimentAuthorityError)
                else {
                    "reason_code": "main_experiment_provisional_start_blocked",
                    "message": str(exc),
                }
            )
            return JSONResponse(status_code=409, content=content)
        payload = ProtocolStartPayload(
            auto_execute=True,
            operator_gated=True,
            use_emulators=False,
            input_type="watermelon_phantom",
            aliasing_run_index=prepared["run_number"],
            operator_label=str(operator_label),
            # PM pm165: only the Main collection's own start asks to keep the
            # stream (the controller's ``more_runs_follow``). It calls the start
            # use case directly, as the technical-validation campaign does
            # (eeg/routes_campaign.py); the HTTP start door keeps stripping the flag.
            more_runs_follow=bool(more_runs_follow),
        )
        token = _DEDICATED_MAIN_START.set(True)
        authority_token = _DEDICATED_MAIN_AUTHORITY.set(prepared)
        try:
            result = await start_protocol_use_case(
                state=state,
                bfm=bfm,
                ws_mgr=ws_mgr,
                hypothesis_name="aliasing_nyquist_proof",
                payload=payload,
            )
        finally:
            _DEDICATED_MAIN_AUTHORITY.reset(authority_token)
            _DEDICATED_MAIN_START.reset(token)
        if isinstance(result, dict):
            result["main_start_authority"] = prepared
        return result

    async def execute_collection_slot(slot, stop_requested, phase_changed) -> dict:
        # OF-08 (one-press campaign) a documented boundary-contact block
        # PAUSES full-auto here, before any Run is started into it, instead
        # of letting the conductor's own pre-phase refuse the Run and the
        # attempt fail. D-158 replaces OF-08/FR-01's "only a fresh passing scan
        # clears it": the operator's one Resume clears it (Option 1, pm302:
        # eeg.routes_campaign _continue_main ->
        # eeg.pair_recovery.resume_clears_contact_block); this slot still only
        # pauses, and an automatic retry never clears it.
        # a not-valid end-of-Run contact check is the same block
        # with its own kind and text (reset the board, then "Repeat the pair").
        # Follow-up audit: an unreadable boundary state pauses full-auto by name
        # (``boundary_state_unreadable``) before any Run starts, never a raw error.
        try:
            block = boundary_contact.active_block(state.protocols.base_dir)
        except boundary_contact.BoundaryContactStateError as exc:
            return {
                "status": "boundary_blocked",
                "reason_code": post_scan_not_valid.BOUNDARY_STATE_UNREADABLE,
                "reason": f"{post_scan_not_valid.BOUNDARY_STATE_UNREADABLE_TEXT} ({exc})",
                "next_action": "restore_boundary_contact_state",
            }
        if post_scan_not_valid.is_not_valid_block(block):
            fields = post_scan_not_valid.block_kind_fields(block)
            return {
                "status": "boundary_blocked",
                "reason_code": "boundary_contact_blocked",
                "reason": post_scan_not_valid.block_text(block),
                "next_action": "resolve_boundary_contact_scan_then_resume",
                "block_kind": fields["kind"],
                "repeat_from_run": fields["repeat_from_run"],
            }
        if block is not None:
            return {
                "status": "boundary_blocked",
                "reason_code": "boundary_contact_blocked",
                "reason": (
                    "The last boundary contact scan failed: "
                    f"{boundary_contact.failed_electrodes_text(block)}. "
                    f"{boundary_contact.CONTACT_REMEDY_TEXT}: Resume supersedes the pair, and "
                    "its odd Run starts with a fresh contact scan."
                ),
                "next_action": "resolve_boundary_contact_scan_then_resume",
            }
        stopped_before_start = {
            "status": "aborted",
            "reason_code": "operator_abort",
            "reason": f"The collection was stopped before Run {slot} started.",
        }
        # eeg-review F4: the next start owns a held stream from HERE (before the
        # wake and the stop check) to the start door's return, in one try/finally,
        # so nothing releases underneath it across any await below.
        main_stream_hold.start_in_flight = True
        try:
            if main_stream_hold.held and headset_gate_in_scope(state, "main"):
                # eeg-review F1 (PM pm165): between Runs only (the previous Run completed
                # and holds the stream). A physical Run ends with the display off by
                # design and the Run start only verifies, so wake the headset and
                # re-verify it (the same verify the start uses) BEFORE the next start,
                # exactly as technical validation does (eeg/routes_campaign.py
                # ``LiveCampaignExecutor._execute_run``). Fail closed: the collection
                # pauses with the headset reason, and that pause releases the hold.
                verdict = await asyncio.to_thread(wake_and_verify_headset, state.quest)
                if verdict is not None and not verdict.ready:
                    return {
                        "status": "failed",
                        "reason_code": "headset_not_prepared",
                        "reason": f"{verdict.message}. The headset could not be woken and re-verified "
                                  f"before Run {slot}; Connect both devices (Preparation step 2), then press Resume.",
                    }
            if stop_requested.is_set() and main_stream_hold.held:
                # A Stop that landed during the wake + verify lands here too.
                # PM pm165: a Stop latched between Runs while the previous Run holds the
                # stream never lets the next Run start (technical validation's
                # ``_stopped_before_start``); the collection's pause then releases the
                # stream. Without a hold the M5 path below is unchanged (start, then stop
                # the conductor: tests/test_admission_conductor_b1_b2_b3.py).
                return stopped_before_start
            await phase_changed("starting", {"epoch_progress": {"completed": 0, "total": 96}})
            if stop_requested.is_set() and main_stream_hold.held:
                # eeg-review F4: a Stop latched during the phase change, re-checked.
                return stopped_before_start
            operator = (
                collection_controller.status().get("manually_started_by")
                or "experiment1_auto_collection_controller"
            )
            follow = collection_controller.more_runs_follow(slot)
            started = await start_provisional_main_slot(
                slot, operator_label=str(operator), more_runs_follow=follow
            )
        finally:
            main_stream_hold.start_in_flight = False
        if not isinstance(started, JSONResponse):
            # The Run now owns the board; a refused start (below) keeps the hold so
            # the collection's pause still owns the stream the last Run left. D-163:
            # the pause episode (and its 2 h release) ends only here.
            main_stream_hold.run_started_recording()
        if isinstance(started, JSONResponse):
            payload = json.loads(bytes(started.body).decode("utf-8"))
            return {
                "status": "start_failed",
                "reason_code": str(payload.get("reason_code") or "main_run_start_failed"),
                "reason": str(payload.get("message") or payload.get("error") or "Main Run start failed"),
                "storage_check": payload.get("storage_check"),
            }
        # a
        # Stop (or a live-rail trip) landing right as this slot's start
        # begins races the *real* `abort_collection_current` path -- that
        # path only calls `state.protocol_conductor.stop` when the
        # conductor `is_running` at the moment it runs, which can be
        # BEFORE `start_provisional_main_slot` above has actually started
        # it. Nothing else ever calls `stop` on the conductor this
        # function just started; the polling loop below only `break`s on
        # `stop_requested`, it never stops the conductor itself. Left
        # unchecked, the just-started Run is collected to completion
        # (real, unwanted data lands as a normal safely-acquired
        # AWAITING_SD attempt) and then misreported as "aborted" below
        # purely because `stop_requested` reads as set. Honour a
        # already-pending Stop here, before any polling, by actually
        # stopping the conductor we just started.
        if stop_requested.is_set() and state.protocol_conductor.is_running():
            await state.protocol_conductor.stop("stop_requested_before_slot_acquisition")
        last_phase = None
        while state.protocol_conductor.is_running():
            conductor = state.protocol_conductor.status()
            raw_phase = str(conductor.get("phase") or "acquiring")
            if "pre" in raw_phase and "impedance" in raw_phase:
                phase = "preflight_impedance"
            elif "post" in raw_phase and "impedance" in raw_phase:
                phase = "postflight_impedance"
            else:
                phase = "acquiring"
            if phase != last_phase:
                await phase_changed(
                    phase,
                    {
                        "preflight_status": "running" if phase == "preflight_impedance" else collection_controller.status().get("preflight_status"),
                        "postflight_status": "running" if phase == "postflight_impedance" else collection_controller.status().get("postflight_status"),
                        "epoch_progress": {
                            "completed": int(conductor.get("completed_blocks") or 0),
                            "total": 96,
                        },
                    },
                )
                last_phase = phase
            if stop_requested.is_set():
                # actually stop the conductor here -- previously this
                # only broke the polling loop and relied on something else
                # (the racy `abort_collection_current` path above) having
                # already stopped it, which it may never have done.
                if state.protocol_conductor.is_running():
                    await state.protocol_conductor.stop("stop_requested_during_slot_acquisition")
                break
            await asyncio.sleep(0.25)
        final = await state.protocol_conductor.wait_until_stopped()
        final_phase = str((final or {}).get("phase") or state.protocol_conductor.status().get("phase") or "")
        if final_phase == "aborted" or follow:
            # The conductor left the stream running: for the next Run
            # (``cleanup_stop_eeg_stream`` skipped: ``more_runs_follow``) or after an
            # abort (it keeps the stream on abort). D-163 (pm339 Q8): the collection
            # owns it either way; a pause then arms the 2 h release.
            main_stream_hold.mark_held("main")
        await run_in_threadpool(
            reconcile_main_operational_qc,
            data_root=state.attempt_registry.data_root,
            attempt_registry=state.attempt_registry,
        )
        attempts = state.attempt_registry.main_experiment_attempts(slot)
        attempt = sorted(attempts, key=lambda item: int(item.get("run_attempt_number") or 0))[-1]
        status = str(attempt.get("status") or "").upper()
        base = {"run_id": attempt.get("run_id"), "attempt_id": attempt.get("attempt_id")}
        if stop_requested.is_set() or status == "ABORTED":
            # of (should-fix 2) a Stop landing during the conductor's end-of-Run
            # cleanup (which waits rather than cancels) or during the reconcile above leaves this attempt
            # safely acquired (AWAITING_SD...), not ABORTED; the attempt's real on-disk status goes with the
            # result so the controller says the Run was completed and kept, not aborted.
            aborted = {**base, "status": "aborted", "attempt_status": status}
            if not stop_requested.is_set():
                # a Run the system aborted carries the attempt's own abort reason, so
                # the controller pauses with that cause (and may retry it) instead of
                # presenting it as an operator abort. Best effort: no reason, no key.
                try:
                    details = (
                        state.attempt_registry.main_experiment_attempt_state(
                            # "<run_id>_<attempt_id>" names exactly this attempt
                            f"{attempt.get('run_id')}_{attempt.get('attempt_id')}"
                            if attempt.get("attempt_id") else str(attempt.get("run_id"))
                        )
                        .get("status_details") or {}
                    )
                    why = str(details.get("abort_reason") or details.get("reason") or "").strip()
                except Exception:  # noqa: BLE001 -- unreadable: paused as before
                    why = ""
                if why:
                    aborted["abort_reason"] = why
            else:
                # follow-up (should-fix 1) an operator stop
                # carries the conductor's own abort reason, so a failed SD close on the
                # stop (``; physical_sd_close_failed:...``) reaches the pause text at once.
                # The controller reads it only for that text (the branch needs no stop).
                conductor_status = state.protocol_conductor.status()
                why = str(conductor_status.get("abort_reason") or "").strip()
                if why and str(conductor_status.get("phase") or "") == "aborted":
                    aborted["abort_reason"] = why
            return aborted
        if status in {"AWAITING_SD", "ACQUISITION_COMPLETE", "SD_ATTACHED", "EXTRACTING", "FINALIZING"}:
            await phase_changed(
                "awaiting_sd",
                {
                    **base,
                    "sd_status": "manual_ingest_required",
                    "epoch_progress": {"completed": 96, "total": 96},
                },
            )
            projection = state.attempt_registry.provisional_acquisition_projection()
            return {
                **base,
                "status": "provisionally_acquired",
                "reason_code": "real_cyton_sd_deferred_reconciliation",
                "reason": (
                    "Acquisition is durably preserved at the reviewed safely-acquired boundary; "
                    "SD ingest, QC, and formal acceptance remain deferred and separate."
                ),
                **projection,
                "acquired_pending_sd_count": projection["pending_sd_count"],
            }
        if status == "QC_PASSED":
            # for Main, QC passed + this Run's boundary scan passed is
            # accepted automatically through the same authority transaction a
            # human accept uses; anything else stops with reason + next action.
            return await auto_accept_qc_passed_attempt(
                state, attempt, base, phase_changed, stop_requested=stop_requested
            )
        if status == "ACCEPTED":
            accepted = len(state.attempt_registry.accepted_main_experiment_slots())
            return {**base, "status": "accepted", "accepted_count": accepted}
        return {
            **base,
            "status": "required_gate_failed",
            "reason_code": f"attempt_{status.lower() or 'not_evaluable'}",
            "reason": f"Current attempt stopped in fail-closed state {status or 'NOT_EVALUABLE'}.",
        }

    async def abort_collection_current(reason: str) -> dict:
        # B1
        # this must target the *acquisition* cursor (the slot actually being
        # recorded/in flight right now), never `recommended_main_experiment_
        # slot`'s *acceptance* cursor (the earliest slot still awaiting
        # hand-acceptance). On a real Cyton overnight campaign every
        # finished Run sits at AWAITING_SD (safely acquired, but not yet
        # hand-accepted) until morning -- using the acceptance cursor here
        # would abort an earlier, already safely-acquired Run's evidence
        # instead of the Run actually running. See
        # AttemptRegistry.active_main_acquisition_slot's own docstring.
        current = state.attempt_registry.active_main_acquisition_slot()
        unresolved_before = (
            state.attempt_registry.unresolved_main_experiment_attempt(current)
            if current else None
        )
        run_dir = None
        if unresolved_before is not None:
            run_dir = state.attempt_registry.find_attempt_dir(
                str(unresolved_before.get("attempt_key") or unresolved_before["run_id"])
            )
        if state.protocol_conductor.is_running():
            result = await state.protocol_conductor.stop(reason)
        else:
            result = {"status": "already_stopped"}
        already_aborted, details_after_stop = False, {}
        if run_dir is not None:
            # ``run_dir`` was chosen BEFORE the
            # stop. Read what the stop actually left on disk (before the registry abort below can
            # change it) a Run that completed as the stop arrived (the conductor's end-of-Run
            # cleanup waits rather than cancels) is safely acquired and is never turned into
            # ABORTED; a Run the conductor already ended as ABORTED keeps every detail it already
            # has (e.g. ``operator_stopped; physical_sd_close_failed:<err>``), never overwritten --
            # only the details it lacks (a live-gate stop's requester and rail evidence) are added.
            try:
                after_stop = state.attempt_registry.provenance.state(run_dir)
                status_after_stop = str(after_stop.get("status") or "").upper()
                details_after_stop = dict(after_stop.get("status_details") or {})
            except Exception:  # noqa: BLE001 -- unreadable: end it as before
                status_after_stop, details_after_stop = "", {}
            if status_after_stop in AttemptRegistry.MAIN_SAFELY_ACQUIRED_STATUSES:
                run_dir = None
            already_aborted = status_after_stop == "ABORTED"
        try:
            state.attempt_registry.abort_active_main_attempt(reason)
        except RuntimeError:
            # The conductor's supported stop path may already have applied
            # the exact same terminal disposition.
            pass
        stop_context = collection_controller.status().get("terminal_stop_context") or {}
        if run_dir is not None:
            # an operator "Stop this Run now" names its own abort reason (``operator_stopped``).
            stopped_as = str(stop_context.get("abort_reason") or stop_context.get("reason_code") or reason)
            details = {
                "reason": stopped_as,
                "abort_reason": stopped_as,
                "terminal_requester": stop_context.get("requester"),
            }
            if stop_context.get("requester") == "live_gate":
                details["live_rail_safety"] = dict(stop_context.get("evidence") or {})
            if already_aborted:
                details = {key: value for key, value in details.items() if key not in details_after_stop}
            try:
                if details or not already_aborted:
                    state.attempt_registry.transition(run_dir, "ABORTED", **details)
            except RuntimeError:
                pass
        state.operator_gate.clear()
        # PM pm165 / eeg-review F3: a stream held between Runs is NOT released
        # here. A latched Stop always ends the collection loop, and the loop's exit
        # (``MainCollectionController._release_held_stream``) is the one releaser,
        # so the release's outcome (or its failure) is saved in the controller state.
        return result

    async def reconcile_collection_restart(
        controller_state: dict,
        invocation_reason: str,
    ) -> dict:
        if state.protocol_conductor.is_running() or bool(getattr(bfm, "_impedance_running", False)):
            return {
                "ready": False,
                "reason_code": "hardware_transaction_still_active",
                "reason": "Wait for the supported hardware transaction to restore before continuing.",
                "next_action": "wait_for_hardware_transaction_to_stop",
                "reconciliation_reason": invocation_reason,
            }
        return reconcile_main_collection_attempt(
            state.attempt_registry,
            invocation_reason=invocation_reason,
            controller_state=controller_state,
            boundary_base_dir=state.protocols.base_dir,
        )

    def invalidate_main_collection_boundary(reason: str) -> None:
        # B3 the
        # Main path's own boundary-contact base_dir is
        # state.protocols.base_dir -- the same base_dir every other
        # boundary-contact call in this file already uses (execute_
        # collection_slot's active_block check above
        # reconcile_collection_restart's boundary_base_dir).
        boundary_contact.invalidate(state.protocols.base_dir, reason=reason)

    async def _release_eeg_after_stream_loss(owner) -> None:
        from eeg.app_runtime.state import release_eeg_after_stream_loss

        await release_eeg_after_stream_loss(owner)

    collection_executor = CallbackMainCollectionExecutor(
        authority_status=collection_authority_status,
        execute_slot=execute_collection_slot,
        abort_current=abort_collection_current,
        reconcile_restart=reconcile_collection_restart,
        invalidate_boundary=invalidate_main_collection_boundary,
        # The pair interruption rule: a pair interrupted after its first Run ended is recorded again.
        restart_interrupted_pair=lambda interruption: state.attempt_registry.restart_pair_after_interruption(
            interruption
        ),
        # the collection does not complete while a boundary-contact
        # block is active (a contact failure or a not-valid end-of-Run check).
        boundary_block=lambda: boundary_contact.active_block(state.protocols.base_dir),
        # PM pm165: the Main release path (every loop exit, End).
        release_held_stream=release_main_held_stream,
        # D-163: a pause keeps the stream and arms the 2 h release (the shared hold).
        hold_stream_for_pause=lambda *, sleep=None, clock=None: main_stream_hold.pause_started(
            sleep=sleep, clock=clock
        ),
        stream_hold_status=main_stream_hold.status,
        # pm343: a give-up after a stream loss sets EEG Off (plan A1's one release).
        eeg_off_after_stream_loss=lambda: _release_eeg_after_stream_loss(state),
    )
    def main_auto_retry_policy():
        """Main uses the same automatic in-app retry as technical validation, through
        the same recovery (``eeg.campaign_auto_recovery``, purpose ``main``). Resolved on
        first use, so ``state.campaign_auto_retry_enabled = False`` set before the first
        pause leaves every pause for a person."""

        if getattr(state, "campaign_auto_retry_enabled", True) is False:
            return None
        from eeg.campaign_auto_recovery import LiveRecoveryActions, asgi_request
        from eeg.campaign_auto_retry import AutoRetryPolicy

        return AutoRetryPolicy(LiveRecoveryActions(state, bfm, asgi_request(app)))

    def end_main_collection():
        """The Main collection's end hook (``collection_complete``) the headset restore.

        The collection never completes over an active boundary block (the
        controller's gate, )."""

        return restore_headset(getattr(state, "quest", None), "campaign_end")

    collection_controller = MainCollectionController(
        state.attempt_registry.data_root,
        collection_executor,
        notifier=getattr(state, "operational_notifications", None),
        on_end=end_main_collection,
        on_failure=lambda: restore_headset(getattr(state, "quest", None), "failure"),
        auto_retry=main_auto_retry_policy,
        # the runtime the collection starts on; a Re-arm on a different one is refused.
        runtime_fingerprint=lambda: _main_runtime_fingerprint(state),
        # part C: headset battery/temperature, read over USB at collection
        # start, between Runs and at collection end; information only, never during a Run
        # (fail closed: an unreadable protocol manager refuses the reading).
        headset_health=lambda phase: headset_health_log.default_capture(getattr(state, "quest", None), phase),
        run_active=lambda: state.protocols.active_run is not None,
    )
    state.main_collection_controller = collection_controller
    stream = getattr(state, "stream", None)
    if stream is not None and hasattr(stream, "set_live_rail_safety_callback"):
        async def trip_main_live_rail(evidence: dict):
            try:
                return await collection_controller.trip_live_rail(evidence)
            except Exception:
                # If durable controller latching itself fails, the same
                # conductor still fails closed rather than allowing acquisition
                # to continue without its safety owner.
                await state.protocol_conductor.stop("live_wireless_rail_safety_owner_failure")
                raise

        stream.set_live_rail_safety_callback(trip_main_live_rail)

    if stream is not None and hasattr(stream, "set_stream_loss_stop_callback"):
        async def stop_run_for_stream_loss(reason: str):
            # fix: route a
            # stream-loss abort through the same supported stop path as the
            # live-rail safety callback above -- ProtocolConductor.stop
            # cancels the conductor's own running execution task before
            # touching the run record, instead of the abort reaching into
            # ProtocolRunManager.stop directly while that task is still
            # executing the master sequence. A Preparation timing recording's Run is
            # stopped through its collector (eeg-review of PR #814, R2-1).
            timing_stop = await stop_timing_recording_owning_run(state, ended_by=reason)
            if timing_stop is not None:
                return timing_stop
            return await state.protocol_conductor.stop(reason)

        stream.set_stream_loss_stop_callback(stop_run_for_stream_loss)

    @app.get("/api/experiments/experiment1.v1/collection-controller")
    async def main_collection_controller_status():
        return collection_controller.status(live_rail_state=server_live_rail_status())

    @app.post("/api/experiments/experiment1.v1/collection-controller/start")
    async def main_collection_controller_start(payload: MainCollectionStartPayload):
        # gate (also enforced per Run in start_protocol_use_case).
        # the live check builds the full signing content; off the loop.
        signature_block = await asyncio.to_thread(
            signature_refusal, state, "main", "POST /api/experiments/experiment1.v1/collection-controller/start"
        )
        if signature_block is not None:
            return signature_block
        try:
            return await collection_controller.start(
                mode=payload.mode, operator_identity=payload.operator_identity
            )
        except (RuntimeError, ValueError) as exc:
            return JSONResponse(status_code=409, content={"reason_code": getattr(exc, "reason_code", "collection_start_blocked"), "error": str(exc)})

    @app.post("/api/experiments/experiment1.v1/collection-controller/continue")
    async def main_collection_controller_continue(payload: MainCollectionContinuePayload):
        # gate (also enforced per Run in start_protocol_use_case).
        # the live check builds the full signing content; off the loop.
        signature_block = await asyncio.to_thread(
            signature_refusal, state, "main", "POST /api/experiments/experiment1.v1/collection-controller/continue"
        )
        if signature_block is not None:
            return signature_block
        # Continue verifies (never re-prepares) the headset.
        if refusal := await asyncio.to_thread(headset_gate_reason, state, "main"):
            return JSONResponse(status_code=409, content={"reason_code": "headset_not_prepared", "error": refusal})
        #  a code change refuses a Main resume on this route too.
        from eeg.routes_campaign import main_runtime_refusal

        if runtime_refusal := main_runtime_refusal(state, collection_controller):
            return JSONResponse(status_code=409, content={"reason_code": "main_runtime_changed", "error": runtime_refusal})
        try:
            return await collection_controller.continue_full_auto(
                operator_identity=payload.operator_identity
            )
        except (RuntimeError, ValueError) as exc:
            return JSONResponse(status_code=409, content={"reason_code": getattr(exc, "reason_code", "collection_continue_blocked"), "error": str(exc)})

    @app.post("/api/experiments/experiment1.v1/collection-controller/abort-current")
    async def main_collection_controller_abort(payload: MainCollectionAbortPayload):
        try:
            aborted = await collection_controller.abort_current(
                operator_identity=payload.operator_identity, reason=payload.reason
            )
            # abort ends the session -- restore the headset (reason "stop").
            restore = await asyncio.to_thread(restore_headset, getattr(state, "quest", None), "stop")
            return attach_headset_restore(aborted, restore)
        except (RuntimeError, ValueError) as exc:
            return JSONResponse(status_code=409, content={"reason_code": "collection_abort_blocked", "error": str(exc)})

    @app.post("/api/experiments/experiment1.v1/boundary-contact/resolve")
    async def resolve_boundary_contact_scan(payload: BoundaryContactResolvePayload):
        """B2 the production path to clear a
         boundary-contact block (``eeg.protocol_execution.boundary_contact
record_block``/``active_block``) -- previously reachable only
        tests. Takes a fresh *measured* contact scan through the same
        measurement path the pre/post-role scans already use
        (``state.protocol_runtime.run_preflight_impedance``), never a
        caller-supplied "just mark it resolved" -- and hands the measured
        summary to ``ProtocolRunManager.resolve_boundary_contact_block``,
        which judges it with the same canonical pre-role acceptance decision
        every other pre-phase scan uses.

        Request: ``{"operator_identity": str}`` -- ``input_type`` is fixed
        server-side to ``"watermelon_phantom"``, never taken from the caller, and the
        board must be a real device, never an emulator (same
        Response: ``{"resolved": bool, "verdict": <acceptance decision dict>,
        "block": <cleared block, or the still-active block if the scan
        failed>, "operator_identity": str, "next_action": str,
        "reversal_pair_repeat_required": bool (only when true),
        "reversal_pair": {...} (only when "reversal_pair_repeat_required")}``.

        Clearing the block here only unblocks the NEXT Run's pre-phase; it
        never retroactively makes an already-blocked Run's own failed
        post-scan acceptable -- that refusal is enforced independently by
        ``reconcile_main_collection_attempt``'s ``boundary_base_dir`` check
 against the same durable block-history record
        which this route's resolve call does not erase (``boundary_contact
find_block_history_for_run`` reads it from ``history`` even after
        the block itself is cleared). When the cleared block named a
        reversal pair, this response says so explicitly
        (``reversal_pair_repeat_required``/``next_action``) rather than
        reading as an unqualified "all clear".
        """

        block = boundary_contact.active_block(state.protocols.base_dir)
        # S3 (software review) an ended (finished) Main collection
        # accepts no recovery press -- neither the fresh-scan path nor "Repeat the
        # pair" without a scan. Nothing is cleared, superseded or scanned. A block
        # explicitly recorded for technical validation is not Main's to refuse.
        block_purpose = str((block or {}).get("scientific_purpose") or "").upper()
        if block_purpose != "TECHNICAL_VALIDATION" and (ended := main_collection_ended_block()) is not None:
            return ended
        if block is None:
            return JSONResponse(
                status_code=409,
                content={
                    "reason_code": "no_boundary_contact_block_active",
                    "error": "No boundary-contact block is currently active.",
                },
            )
        if state.protocol_conductor.is_running() or bool(getattr(bfm, "_impedance_running", False)):
            return JSONResponse(
                status_code=409,
                content={
                    "reason_code": "hardware_transaction_still_active",
                    "error": "Wait for the current hardware transaction to finish before running the recovery scan.",
                },
            )
        # a Main block may
        # only be cleared by a real physical scan, never an emulator's
        # simulated one -- an emulator board would happily "measure" a
        # passing scan regardless of what the real board's contact state
        # actually is.
        if getattr(bfm, "is_emulator", False):
            return JSONResponse(
                status_code=409,
                content={
                    "reason_code": "emulator_source_cannot_resolve_main_block",
                    "error": "Connect the real EEG board -- an emulator-sourced scan cannot clear a Main boundary-contact block.",
                },
            )
        if post_scan_not_valid.is_not_valid_block(block):
            # a not-valid end-of-Run contact check is a
            # board fault. "Repeat the pair" takes NO scan of its own: the repeated
            # odd Run's own start scan is the contact gate, as for every Run.
            return _repeat_pair_without_scan(payload, block)
        try:
            summary = await run_preflight_scan_with_completion(
                state.protocol_runtime, bfm, "boundary_contact_resolve_probe", "aliasing_nyquist_proof"
            )
        except RuntimeError as exc:
            return JSONResponse(
                status_code=409,
                content={
                    "reason_code": "boundary_contact_resolve_scan_unavailable",
                    "error": str(exc),
                },
            )
        # input_type is fixed
        # server-side to the same constant every Main start path already
        # uses (see the two other `input_type="watermelon_phantom"` call
        # sites in this file) -- it is never taken from the caller, so the
        # caller cannot pick a lenient rule (e.g. dummy_load, which always
        # accepts) to judge its own recovery scan.
        # FR-01: the failed reversal-pair generation is SUPERSEDED (kept, never
        # deleted) BEFORE the block is cleared, so a crash or reload midway
        # leaves the block active rather than an unrecovered cleared block.
        supersession: dict = {"performed": False, "reason_code": "scan_did_not_pass"}

        def _supersede_before_clear(active_block: dict) -> None:
            supersession.clear()
            supersession.update(pair_recovery.supersede_for_block(state, active_block))

        try:
            result = state.protocols.resolve_boundary_contact_block(
                summary,
                input_type="watermelon_phantom",
                scientific_purpose="MAIN_EXPERIMENT",
                before_clear=_supersede_before_clear,
            )
        except pair_recovery.PairRecoveryError as exc:
            return JSONResponse(
                status_code=409,
                content={
                    "reason_code": exc.reason_code,
                    "error": str(exc),
                    "block": boundary_contact.active_block(state.protocols.base_dir),
                    "next_action": "resolve_boundary_contact_scan_then_resume",
                },
            )
        resolved = bool(result.get("resolved"))
        resolved_block = result.get("block")
        reversal_pair = (resolved_block or {}).get("reversal_pair") or {}
        response = {
            "resolved": resolved,
            "verdict": result.get("verdict"),
            "block": resolved_block,
            "operator_identity": payload.operator_identity,
        }
        if resolved and reversal_pair.get("reversal_pair_id"):
            response["reversal_pair_repeat_required"] = True
            response["reversal_pair"] = reversal_pair
            response["next_action"] = "repeat_both_runs_of_reversal_pair"
        elif resolved:
            response["next_action"] = "resume"
        else:
            response["next_action"] = "resolve_boundary_contact_scan_then_resume"
        if supersession.get("performed"):
            response["pair_recovery"] = supersession
            response["reversal_pair_repeat_required"] = True
            response["pair_repeat_scheduled"] = True
            response["next_action"] = pair_recovery.NEXT_ACTION_AFTER_RECOVERY
        return response

    def _repeat_pair_without_scan(payload: BoundaryContactResolvePayload, block: dict):
        """"Repeat the pair" for a ``post_scan_not_valid`` block (no scan of its own).

        The failed pair generation is superseded (kept, never deleted) BEFORE the
        block is cleared, exactly as after a passing fresh scan (FR-01 order), so a
        crash midway leaves the block active. The block's own Run stays never
        accepted (its block history, ``boundary_contact.find_block_history_for_run``).
        """

        try:
            supersession = pair_recovery.supersede_for_block(state, block)
        except pair_recovery.PairRecoveryError as exc:
            return JSONResponse(
                status_code=409,
                content={
                    "reason_code": exc.reason_code,
                    "error": str(exc),
                    "block": boundary_contact.active_block(state.protocols.base_dir),
                    "next_action": "repeat_the_pair",
                },
            )
        # E2: provenance only -- the board's state at the press is recorded; the
        # press is not refused on it (the repeated odd Run's own start scan and the
        # Run-start ``recovery_required`` gate stay the gates).
        recovery = getattr(bfm, "recovery_required", None)
        generation = getattr(bfm, "connection_generation", None)
        board_state = {
            "recovery_required": recovery if isinstance(recovery, bool) else None,
            "connection_generation": generation if isinstance(generation, int) else None,
        }
        cleared = boundary_contact.clear_block_for_pair_repeat(
            state.protocols.base_dir, board_state=board_state
        )
        response = {
            "resolved": cleared is not None,
            "verdict": None,
            "scan_taken": False,
            "block": cleared,
            "operator_identity": payload.operator_identity,
            "next_action": "resume",
        }
        reversal_pair = (cleared or {}).get("reversal_pair") or {}
        if cleared is not None and reversal_pair.get("reversal_pair_id"):
            response["reversal_pair_repeat_required"] = True
            response["reversal_pair"] = reversal_pair
            response["next_action"] = "repeat_both_runs_of_reversal_pair"
        if supersession.get("performed"):
            response["pair_recovery"] = supersession
            response["reversal_pair_repeat_required"] = True
            response["pair_repeat_scheduled"] = True
            response["next_action"] = pair_recovery.NEXT_ACTION_AFTER_RECOVERY
        return response

    @app.post("/api/experiments/experiment1.v1/mock-run/start")
    async def start_mock_experiment_run(
        payload: MockExperimentRunStartPayload | None = None,
    ):
        """Start a visibly synthetic Campaign-page rehearsal outside the formal ledger."""

        payload = payload or MockExperimentRunStartPayload()
        # gate: first, before this route mutates the server-wide
        # acquisition purpose below (rehearsal: any current signature).
        # the live check builds the full signing content; off the loop.
        signature_block = await asyncio.to_thread(
            signature_refusal, state, "rehearsal", "POST /api/experiments/experiment1.v1/mock-run/start"
        )
        if signature_block is not None:
            return signature_block
        eeg_source, quest_source = main_device_sources()
        if eeg_source != "emulator" or not bfm.is_emulator or not bfm.is_streaming:
            return JSONResponse(
                status_code=409,
                content={
                    "reason_code": "mock_run_requires_active_eeg_emulator",
                    "error": "Mock Run rehearsal requires the active EEG emulator.",
                },
            )
        if quest_source == "none":
            return JSONResponse(
                status_code=409,
                content={
                    "reason_code": "mock_run_requires_vr_source",
                    "error": "Select and activate the VR Emulator before starting the mock Run.",
                },
            )
        if quest_source != "emulator":
            # VR-2: the Mock Run's emulator refresh policy cannot
            # verify a real headset, so it would stop at its first refresh check
            # after commanding the headset. Refused before anything is sent.
            return JSONResponse(
                status_code=409,
                content={
                    "reason_code": "mock_run_requires_vr_emulator",
                    "error": (
                        "The Mock Run is a rehearsal on the VR Emulator. Select and activate "
                        "the VR Emulator, then start the Mock Run again. Nothing was started "
                        "and nothing was sent to the headset."
                    ),
                },
            )
        if state.protocols.active_run is not None:
            return JSONResponse(
                status_code=409,
                content={
                    "reason_code": "mock_run_protocol_already_active",
                    "error": "Stop the active protocol before starting a mock Run.",
                },
            )
        mismatch = frozen_mismatch_refusal(state, AcquisitionPurpose.PIPELINE_TEST, "a Mock Run")
        if mismatch is not None:
            return mismatch
        try:
            challenge = state.acquisition_purpose.select(
                AcquisitionPurpose.PIPELINE_TEST
            )
            state.acquisition_purpose.confirm_pipeline_test(
                challenge["confirmation_token"]
            )
        except (RuntimeError, ValueError, StudyStateError) as exc:
            return JSONResponse(status_code=409, content={"error": str(exc)})

        rehearsal_slot = (
            state.attempt_registry.recommended_main_experiment_slot() or 1
        )
        start_payload = ProtocolStartPayload(
            operator_label=payload.operator_label,
            sd_duration=payload.sd_duration,
            expected_sd_filename=payload.expected_sd_filename,
            notes=payload.notes,
            repetition_note=payload.repetition_note,
            headset_model=payload.headset_model,
            vr_backend=payload.vr_backend,
            refresh_rate_hz=payload.refresh_rate_hz,
            brightness_percent=payload.brightness_percent,
            adb_serial=payload.adb_serial,
            require_vr_ack=payload.require_vr_ack,
            vr_ack_timeout_s=payload.vr_ack_timeout_s,
            use_emulators=True,
            auto_execute=True,
            operator_gated=True,
            block_duration_s=payload.mock_epoch_duration_s,
            aliasing_run_index=rehearsal_slot,
            acquisition_mode="emulator_validation",
            phase6b_nonformal_enabled=True,
            input_type="synthetic_fixture",
            quest_refresh_policy="synthetic_test_strict",
        )
        token = _DEDICATED_MOCK_START.set(True)
        try:
            result = await start_protocol("aliasing_nyquist_proof", start_payload)
        finally:
            _DEDICATED_MOCK_START.reset(token)
        if isinstance(result, dict):
            result["mock_run_authority"] = {
                "schema_version": "experiment1_mock_run_authority.v1",
                "mode": "mock_run_rehearsal",
                "scientific_purpose": "PIPELINE_TEST",
                "scientific_analysis_performed": False,
                "analysis_action_available": False,
                "main_experiment_slot_eligible": False,
                "formal_slot_effect": "none",
                "rehearsal_sequence_slot": rehearsal_slot,
                "mock_epoch_duration_s": payload.mock_epoch_duration_s,
                "required_marking": "MOCK RUN - SYNTHETIC - NON-SCIENTIFIC",
            }
            if isinstance(result.get("config"), dict):
                result["config"]["mock_run_rehearsal"] = True
                result["config"]["automatic_analysis_enabled"] = False
                result["config"]["main_experiment_slot_eligible"] = False
                result["config"]["formal_slot_effect"] = "none"
        return result

    @app.post("/api/experiments/experiment1.v1/attempts/{run_id}/decision")
    async def experiment1_attempt_decision(
        run_id: str,
        payload: MainExperimentAttemptDecisionPayload,
    ):
        try:
            result = state.attempt_registry.decide_main_experiment_attempt(
                run_id,
                decision=payload.decision,
                operator_identity=payload.operator_identity,
                reason=payload.reason,
                qc_publication_ref=payload.qc_publication_ref,
            )
        except (RuntimeError, ValueError, OSError) as exc:
            return JSONResponse(status_code=409, content={"error": str(exc)})
        return {
            "attempt": result,
            "accepted_main_experiment_slots": state.attempt_registry.accepted_main_experiment_slots(),
            "recommended_next_main_experiment_slot": state.attempt_registry.recommended_main_experiment_slot(),
        }

    def _wireless_packet_skips(attempt: dict) -> dict:
        # T-432, record only: the Run's wireless skip count for the QC panel; no gate reads it.
        from eeg.acquisition.wireless_skip_counter import wireless_skip_summary_for_attempt

        return wireless_skip_summary_for_attempt(state.attempt_registry, attempt)

    def main_run_qc_payload():
        current = state.attempt_registry.recommended_main_experiment_slot()
        attempts = (
            state.attempt_registry.main_experiment_attempts(current)
            if current else []
        )
        attempt = sorted(
            attempts,
            key=lambda item: int(item.get("run_attempt_number") or 0),
        )[-1] if attempts else None
        if not attempt:
            return {
                "schema_version": "main_run_qc_status.v1",
                "status": "not_evaluable",
                "reason": "No unresolved Main Experiment attempt has operational QC",
            }
        qc_ref = attempt.get("qc_publication_ref")
        if not qc_ref:
            return {
                "schema_version": "main_run_qc_status.v1",
                "status": "not_evaluable",
                "attempt": attempt,
                "reason": "Operational QC publication is not yet available",
                "wireless_packet_skips": _wireless_packet_skips(attempt),
            }
        try:
            verified = verify_main_run_operational_qc(qc_ref, trust_unchanged_files=True)  # D-19: display read
        except MainRunOperationalQCError as exc:
            return JSONResponse(
                status_code=409,
                content={"reason_code": "main_run_qc_verification_failed", "error": str(exc)},
            )
        return {
            "schema_version": "main_run_qc_status.v1",
            "status": verified["result"]["overall_status"],
            "attempt": attempt,
            "publication": verified,
            "wireless_packet_skips": _wireless_packet_skips(attempt),
        }

    @app.get("/api/experiments/experiment1.v1/main-run/qc")
    async def experiment1_main_run_qc_status():
        # pm363: scans the attempt records and hashes every raw file; off the loop.
        return await run_in_threadpool(run_trusting_unchanged_files, main_run_qc_payload)

    @app.post("/api/experiments/experiment1.v1/main-run/{run_id}/accept")
    async def accept_main_run_and_advance(
        run_id: str, payload: MainRunAcceptancePayload
    ):
        """Hand-accept a Main Run (``MainRunProgression.accept``).

        Stricter than the progression's own checks (carried over from the
        removed end-of-Run re-check) the hand accept is refused -- 409, nothing
        accepted -- while a ``post_scan_not_valid`` boundary block is active,
        whichever Run it names (the pair of the not-valid check is recorded again,
        so no Run is accepted ahead of that), and while the boundary state cannot
        be read (``boundary_state_unreadable``, fail closed by name). The
        automatic accept refuses every Run while any block is active
        (``eeg.main_auto_accept.auto_accept_main_run``).
        """

        try:
            active = boundary_contact.active_block(state.protocols.base_dir)
        except boundary_contact.BoundaryContactStateError as exc:
            return JSONResponse(status_code=409, content={
                "reason_code": post_scan_not_valid.BOUNDARY_STATE_UNREADABLE,
                "error": f"{post_scan_not_valid.BOUNDARY_STATE_UNREADABLE_TEXT} ({exc})",
            })
        if post_scan_not_valid.is_not_valid_block(active):
            # the run_id in the path is deliberately not compared with the block's Run.
            return JSONResponse(status_code=409, content={
                "reason_code": "boundary_contact_blocked",
                "error": post_scan_not_valid.block_text(active) + " No Run is accepted until then.",
            })
        try:
            return MainRunProgression(
                attempt_registry=state.attempt_registry,
                frozen_allocation=state.frozen_allocation,
                study_state=state.experiment1_study_state,
                boundary_base_dir=state.protocols.base_dir,
            ).accept(
                run_id=run_id,
                qc_publication_path=payload.qc_publication_path,
                operator_identity=payload.operator_identity,
                reason=payload.reason,
            )
        except MainRunBoundaryRefusalError as exc:
            return JSONResponse(
                status_code=409,
                content={"reason_code": exc.reason_code, "error": str(exc)},
            )
        except (MainRunOperationalQCError, RuntimeError, ValueError, OSError) as exc:
            return JSONResponse(
                status_code=409,
                content={"reason_code": "main_run_acceptance_blocked", "error": str(exc)},
            )

    @app.get("/api/protocols")
    async def list_protocols():
        """
        List all available protocols in the registry.

        Returns
        -------
        dict
            A dictionary containing the list of protocols.
        """
        # Fetch the list of registered protocols from the protocol manager
        return {"protocols": state.protocols.list_protocols()}

    @app.get("/api/protocols/status")
    async def protocol_status():
        """
        Retrieve the overall protocol, conductor, and gate status.

        Returns
        -------
        dict
            A consolidated status dictionary.
        """
        # Fetch base protocol status
        protocol = state.protocols.status()
        # Mix in impedance check status if a run is active
        if protocol.get("active_run") is not None:
            protocol["active_run"]["impedance_check_running"] = bool(getattr(bfm, "_impedance_running", False))
        conductor = state.protocol_conductor.status()
        operator_gate = state.operator_gate.status()
        # Flatten conductor status slightly for backward compatibility or easier consumption
        conductor_flat = {key: value for key, value in conductor.items() if key != "active_run"}
        return {**conductor_flat, **protocol, "conductor": conductor, "operator_gate": operator_gate}

    @app.get("/api/protocols/aliasing_nyquist_proof/next_sequence")
    async def next_aliasing_sequence(run_index: int | None = None):
        """
        Get the next sequence for the aliasing nyquist proof protocol.

        Parameters
        ----------
        run_index : int | None, optional
            The run index to compute the sequence for.

        Returns
        -------
        dict | JSONResponse
            The sequence data or an error response.
        """
        try:
            # Query the manager for the next sequence mapping
            return state.protocols.next_aliasing_sequence(run_index=run_index)
        except ValueError as exc:
            return JSONResponse(status_code=400, content={"error": str(exc)})
        except RuntimeError as exc:
            return JSONResponse(status_code=409, content={"error": str(exc)})

    @app.get("/api/protocols/aliasing_nyquist_proof/stimulus_payload")
    async def aliasing_stimulus_payload(run_index: int | None = None):
        """
        Get the stimulus payload for the aliasing nyquist proof protocol.

        Parameters
        ----------
        run_index : int | None, optional
            The run index to compute the payload for.

        Returns
        -------
        dict | JSONResponse
            The stimulus payload or an error response.
        """
        try:
            # Query the manager for the full stimulus payload
            return state.protocols.aliasing_stimulus_payload(run_index=run_index)
        except ValueError as exc:
            return JSONResponse(status_code=400, content={"error": str(exc)})
        except RuntimeError as exc:
            return JSONResponse(status_code=409, content={"error": str(exc)})

    @app.get("/api/protocols/aliasing_nyquist_proof/sequence_cycle")
    async def aliasing_sequence_cycle(run_count: int = 24):
        """
        Get the full sequence cycle for the aliasing nyquist proof protocol.

        Parameters
        ----------
        run_count : int
            The number of runs in the cycle, default is 24.

        Returns
        -------
        dict | JSONResponse
            The sequence cycle data or an error response.
        """
        try:
            # Generate the sequence cycle for the given run count
            return state.protocols.aliasing_sequence_cycle(run_count=run_count)
        except ValueError as exc:
            return JSONResponse(status_code=400, content={"error": str(exc)})
        except RuntimeError as exc:
            return JSONResponse(status_code=409, content={"error": str(exc)})

    @app.post("/api/protocols/{hypothesis_name}/start")
    async def start_protocol(hypothesis_name: str, payload: ProtocolStartPayload | None = None):
        """
        Start a protocol run for the given hypothesis.

        Parameters
        ----------
        hypothesis_name : str
            The name of the protocol to start.
        payload : ProtocolStartPayload | None, optional
            Configuration for the protocol run.

        Returns
        -------
        dict | JSONResponse
            The result of the start operation, including run ID and conductor status.
        """
        if payload is not None and payload.more_runs_follow:
            # Collection-only flag: it leaves the board streaming at a normal
            # Run end for the collection to release. The technical-validation
            # campaign executor and the Main collection's own slot start
            # (start_provisional_main_slot, PM pm165) call the service directly;
            # this HTTP door (a plain Start) never carries it.
            payload = payload.model_copy(update={"more_runs_follow": False})
        # pm224: with TV mode off a plain Start of a TECHNICAL_VALIDATION Run (the
        # purpose selected, or derived from a hardware_system_test session) is TV
        # collection and is refused here, before anything is selected or reserved.
        # Only this HTTP door: the campaign executor calls the service directly.
        from eeg.protocol_start_service import EXPERIMENT1_PROTOCOL_IDS, effective_start_purpose

        if (
            str(hypothesis_name) in EXPERIMENT1_PROTOCOL_IDS
            and effective_start_purpose(state) == "TECHNICAL_VALIDATION"
            and (tv_refused := tv_mode.refusal()) is not None
        ):
            return tv_refused
        # D-163 (pm339 Q8; eeg-review F1): the shared hold owns the start (no release
        # underneath it), and a plain Run that aborts automatically takes the same
        # 2 h hold; an operator Stop releases at once (pm343 Q8).
        return await start_plain_run_with_hold(
            state,
            lambda: start_protocol_use_case(
                state=state,
                bfm=bfm,
                ws_mgr=ws_mgr,
                hypothesis_name=hypothesis_name,
                payload=payload,
            ),
        )

    @app.post("/api/protocols/stop")
    async def stop_protocol():
        """
        Stop the currently active protocol run.

        Returns
        -------
        dict | JSONResponse
            The result of the stop operation or an error response if stopped prematurely.
        """
        # a Run start's board step runs on a worker thread now; a Stop is
        # served once it has returned (the order it had on the loop), and the
        # start's own guard then refuses and closes what it opened.
        await wait_for_run_starts_in_flight(state)
        active = state.protocols.active_run
        # Ensure post-flight impedance check is completed before stopping if required
        if active is not None and active.status == "post_impedance_required":
            return JSONResponse(
                status_code=409,
                content={
                    "error": "Post-flight impedance is required before the protocol can be stopped.",
                    "active_run": active.to_dict(),
                    "operator_gate": state.operator_gate.status(),
                    "conductor": state.protocol_conductor.status(),
                },
            )
        # Stop the conductor if it's running; a Preparation timing recording's Run through
        # its own collector (eeg-review of PR #814, R2-1: never an SD close while one of its
        # frames is on the wire); otherwise just mark protocol as stopped
        failed_status = None
        try:
            if state.protocol_conductor.is_running():
                result = await state.protocol_conductor.stop("operator_stop")
            elif (timing_stop := await stop_timing_recording_owning_run(state)) is not None:
                result = timing_stop
            else:
                result = state.protocols.stop(board_manager=bfm, status="stopped")
        except TimingStopRecordNotSaved as exc:
            # PM pm409 S2: the Run is closed, so the restore steps below still run; the
            # answer is then the plain failure.
            logger.exception("Operator Stop closed the Run; the timing record could not be saved")
            result, failed_status = exc.answer(), 500
        except Exception as exc:
            # P7c fix round: a stop that could not finish leaves the Run active but
            # not recording. Answer with the plain refusal (what happened, what to do),
            # never a bare 500; the exception itself is logged.
            refusal_of = getattr(state.protocols, "lingering_run_refusal", None)
            refusal = refusal_of() if callable(refusal_of) else None
            if refusal is None:
                if not isinstance(exc, RunStopIncompleteError):
                    raise
                # PR #823 review F1: the Run is still open and still marked recording
                refusal = {
                    "reason_code": exc.reason_code, "error": str(exc),
                    "message": str(exc), "run_id": exc.run_id,
                }
            logger.exception("Operator Stop could not finish the Run")
            return JSONResponse(status_code=409, content=dict(refusal))
        # Clear any active operator gates
        state.operator_gate.clear()
        # Restore Quest Link streaming that the hardware run disabled at start.
        link_restore_result = None
        if not state.quest.is_emulator_enabled:
            try:
                link_restore_result = await asyncio.to_thread(state.quest.enable_link_streaming)
            except Exception as exc:  # pragma: no cover - defensive
                link_restore_result = {"status": "error", "message": f"Link re-enable skipped: {exc}"}
        if isinstance(result, dict):
            result = {**result, "link_restore": link_restore_result}
        # an operator stop ends the session -- restore the headset.
        result = attach_headset_restore(
            result, await asyncio.to_thread(restore_headset, getattr(state, "quest", None), "stop"))
        await broadcast_typed(
            ws_mgr,
            json.dumps({"type": "protocol_status", "protocol": state.protocols.status()}),
            kind="status", key="protocol_status",
        )
        if failed_status is not None:
            return JSONResponse(status_code=failed_status, content=result)
        return result

    @app.post("/api/protocols/continue")
    async def continue_protocol(payload: ProtocolContinuePayload | None = None):
        """
        Continue the protocol execution from a gated state.

        Parameters
        ----------
        payload : ProtocolContinuePayload | None, optional
            Empty payload; continuation has no bypass options.

        Returns
        -------
        dict | JSONResponse
            The result of the continuation or an error if invalid.
        """
        try:
            # Event-loop safety (review) the injected readiness check
            # (gate 2 = ADB with a real headset) runs on a worker thread; the
            # gate and the conductor still move on the loop, in the same order.
            status = await operator_flow().continue_protocol_async()
        except ProtocolOperatorFlowError as exc:
            return JSONResponse(status_code=exc.status_code, content=exc.content)
        # Broadcast the updated status
        await broadcast_typed(
            ws_mgr,
            json.dumps({"type": "protocol_status", "protocol": state.protocols.status()}),
            kind="status", key="protocol_status",
        )
        return status
