"""Transport-independent protocol-start use case."""

from __future__ import annotations

import asyncio
import dataclasses
import inspect
import json
import logging
import secrets
import uuid
from contextvars import ContextVar
from typing import Callable, Optional

from fastapi.responses import JSONResponse

from eeg import campaign_auto_retry, run_start_checks, study_config
from eeg.cyton_impedance_transaction import complete_thread_call
from eeg.acquisition.continue_readiness import evaluate_continue_readiness
from eeg.acquisition.attempts import unavailable_main_continuation_claim
from eeg.api_models import ProtocolStartPayload
from eeg.contracts.canonical_json import hash_each_file_once
from eeg.contracts.purpose import AcquisitionPurpose
from eeg.technical_validation.refresh_settling import METHOD_ID as REFRESH_SETTLING_METHOD_ID
from eeg.pre_run_readiness import gate_purpose_for_acquisition, signature_refusal
from eeg.protocols.run_manager import RunStopIncompleteError
from eeg.run_start_purpose import (
    FROZEN_TO_ACQUISITION,
    apply_frozen_purpose,
    frozen_pre_run_purpose,
)
from eeg.contracts.study_state import StudyStateError
from eeg.contracts.virtual_clock import (
    DEFAULT_VIRTUAL_CLOCK_SCALE,
    non_unity_scale_requested,
    resolve_virtual_clock,
)
from eeg.operator_flow import ProtocolOperatorFlow, ProtocolOperatorFlowError
from eeg.routes_pre_run import build_readiness_checks
from eeg.headset_session import headset_gate_reason, record_run_headset_preparation
from emulators.experiment1 import EXPERIMENT1_HARDWARE_INTERFACE_STATUS
from vr.backends import vr_backend_for_headset

logger = logging.getLogger("eeg-vr-emi")

DEDICATED_MAIN_START = ContextVar("dedicated_main_start", default=False)
DEDICATED_MAIN_AUTHORITY = ContextVar("dedicated_main_authority", default=None)
DEDICATED_MOCK_START = ContextVar("dedicated_mock_start", default=False)

EXPERIMENT1_PROTOCOL_IDS = {
    "aliasing_nyquist_proof",
    "experiment1_sampling_path_aliasing",
}

REHEARSAL_PLAIN_START_REFUSAL = (
    "This session's pre-run checks were made for a rehearsal. A rehearsal Run is started with the "
    "Mock Run (Experiment page, with the EEG Emulator and the VR Emulator selected), not with a plain "
    "Start. Nothing was started and nothing was changed."
)


REAL_HEADSET_PURPOSE_REFUSAL = (
    "This start uses the real headset but is not a Main or technical-validation Run. "
    "Only those Runs can check the real headset's refresh rate; any other Run would "
    "stop at its first refresh check. Nothing was started and nothing was sent to the headset. Run the pre-run checks for a "
    "hardware system test, or select the VR Emulator for a rehearsal (Mock Run)."
)

#: The purposes whose start replaces the non-formal refresh verification with the
#: Main refresh procedure, the only procedure that can verify a real headset.
REAL_HEADSET_ACQUISITION_PURPOSES = frozenset({"MAIN_EXPERIMENT", "TECHNICAL_VALIDATION"})


def effective_start_purpose(state) -> str | None:
    """The acquisition purpose a start will run under, read without changing it."""

    frozen = frozen_pre_run_purpose(state)
    if frozen is not None:
        return FROZEN_TO_ACQUISITION[frozen].value
    return (state.acquisition_purpose.status() or {}).get("purpose")


def refresh_procedure_config(
    hypothesis_name: str, payload: ProtocolStartPayload, *, vr_selected_mode: str
) -> dict:
    """The refresh procedure a start asks for (P10, inventory cluster 6).

    Every Experiment 1 boundary is refresh-managed: the non-formal refresh
    verification is on for every aliasing start (a technical-validation or
    Main start then replaces it with the Main refresh procedure). The
    non-managed BLACK boundary is gone, so there is no "off" to choose; an
    explicit ``False`` in the payload is not honoured for Experiment 1.
    """

    managed = str(hypothesis_name) in EXPERIMENT1_PROTOCOL_IDS
    return {
        "phase6b_nonformal_enabled": bool(managed or payload.phase6b_nonformal_enabled),
        "quest_refresh_policy": (
            payload.quest_refresh_policy
            or (
                "synthetic_test_strict"
                if vr_selected_mode == "emulator"
                else "descriptive_only"
            )
        ),
    }


def diagnostics_capture_start_block(bfm) -> JSONResponse | None:
    """a Run never starts while a diagnostics
    operational-QC capture or calibration measurement owns the board --
    the capture's sync pulses switch timestamp mode on, and a marker-
    carrying Run started then would read board time in AUX2/AUX3."""

    from eeg.board import diagnostics_capture_busy_reason

    busy = diagnostics_capture_busy_reason(bfm)
    if busy is None:
        return None
    return JSONResponse(
        status_code=409,
        content={"error": f"{busy} -- a Run cannot start until it finishes."},
    )


def lingering_run_start_refusal(state) -> JSONResponse | None:
    """P7c: refuse a start, before any attempt is reserved, while an
    earlier Run is active but not recording (its stop never completed). The
    lingering Run is never touched here: the operator finalises it with Stop."""

    refusal_of = getattr(getattr(state, "protocols", None), "lingering_run_refusal", None)
    if not callable(refusal_of):
        return None
    refusal = refusal_of()
    if refusal is None:
        return None
    return JSONResponse(status_code=409, content=dict(refusal))


def _admission_token_from_evidence(evidence) -> str | None:
    """(rail) pull the
    per-admission token this call embedded into ``evidence``'s own
    ``pair_binding`` back out, so the caller can bind the execution plan's
    ``admission_token`` field to the same value -- never to anything the
    evidence dict alone could be trusted to carry on its own (a
    hand-built or replayed evidence dict cannot forge the token this
    function reads, since the guard that matters compares against a
    separate plan-level field this function's caller sets from the same
    local variable that produced ``evidence`` in the first place, not from
    this extraction). Returns ``None`` for any non-dict, missing, or
    non-string value -- callers (production and test doubles alike) that
    never attached a token get an unbound plan, which the conductor guard
    (``eeg/protocol_execution/conductor.py``) refuses.
    """
    if not isinstance(evidence, dict):
        return None
    pair_binding = evidence.get("pair_binding")
    if not isinstance(pair_binding, dict):
        return None
    token = pair_binding.get("admission_token")
    return token if isinstance(token, str) and token else None


def physical_main_cleanup_required(board_manager) -> bool:
    """Recognize an invoked physical SD side effect still owned by startup."""

    checker = getattr(board_manager, "physical_main_session_requires_cleanup", None)
    if callable(checker):
        return bool(checker())
    session = dict(getattr(board_manager, "physical_sd_session", {}) or {})
    return session.get("open_state") in {
        "open_invoked_outcome_uncertain",
        "open_unverified",
        "acknowledged_open",
    }


#: eeg-review F1 (realign): the refusal when a release is still in flight at the bound.
EEG_RELEASE_IN_FLIGHT_REASON_CODE = "eeg_release_in_flight"
EEG_RELEASE_IN_FLIGHT_TEXT = (
    "The EEG board is still being released after the Stop. Wait until it is released, "
    "reconnect the EEG board, then start the Run again."
)


async def stream_release_in_flight_refusal(state) -> Optional[JSONResponse]:
    """Wait, bounded, for a release of the board already in flight; None when none is
    (any longer), else the refusal (eeg-review F1, realign).

    An operator Stop releases at once (pm343 Q8), but that release runs after Stop
    returns -- the plain Run's abort watcher, or the campaign/Main Stop's release --
    and clears the board only at its end. Every Run start (the plain door, the
    technical-validation campaign and the Main collection all reach
    ``start_protocol_use_case``) waits here before judging the board, as
    ``wait_for_run_starts_in_flight`` holds a Stop back behind a start; the board is
    then judged freshly ("Board must be streaming" if it was released). A pending
    watcher is waited for only while no Run is running (a running Run's watcher waits
    for that Run's end)."""

    hold = getattr(state, "_eeg_stream_hold", None)
    if not isinstance(hold, campaign_auto_retry.StreamHold):
        return None
    conductor = getattr(state, "protocol_conductor", None)
    is_running = getattr(conductor, "is_running", None)
    running = bool(is_running()) if callable(is_running) else False
    if await hold.wait_for_release_in_flight(
        include_pending=not running, timeout_s=campaign_auto_retry.RELEASE_IN_FLIGHT_WAIT_S,
    ):
        return None
    return JSONResponse(
        status_code=409,
        content={"reason_code": EEG_RELEASE_IN_FLIGHT_REASON_CODE, "error": EEG_RELEASE_IN_FLIGHT_TEXT},
    )


_RUN_STARTS_IN_FLIGHT_ATTR = "_run_starts_in_flight"


def _run_starts_in_flight(state) -> set:
    pending = getattr(state, _RUN_STARTS_IN_FLIGHT_ATTR, None)
    if pending is None:
        pending = set()
        setattr(state, _RUN_STARTS_IN_FLIGHT_ATTR, pending)
    return pending


async def _start_run_off_the_loop(state, bfm, hypothesis_name, config, *, diagnostic_session=None):
    """``state.protocols.start`` on a worker thread; returns
    ``(result, opened_run)``.

    Every Run start goes through here: campaign and plain Runs, and the two
    Preparation timing recordings (the 25-second timing check and the 10-minute
    clock-timing information recording, PM pm405 item 1), which pass their
    ``diagnostic_session`` keyword through to ``start`` unchanged (D-WALK-1).

    On a hardware source that call is the physical start lifecycle; the board
    manager's ``run_start_off_the_loop`` holds the stream claim and its board
    locks around it (the exclusion it had on the loop). ``opened_run`` is read
    on the worker right after the start, so the identity guard below names
    this call's Run even if a Stop is served the moment the worker returns.
    While the worker runs, ``wait_for_run_starts_in_flight`` holds a Stop back.

    The headset identity (one bounded ``getprop``, ADB I/O) is read here, on a
    worker thread, BEFORE the board's stream claim and locks are taken and
    before a Stop is held back, and handed to ``start`` (F2, eeg-review of
    PR #745); ``start`` records it once for the attempt.
    """

    provider = getattr(state.protocols, "headset_identity_provider", None)
    headset_identity = await asyncio.to_thread(provider) if callable(provider) else None

    extra = {}
    if headset_identity is not None:
        extra["headset_identity"] = headset_identity
    if diagnostic_session is not None:
        extra["diagnostic_session"] = diagnostic_session

    def start():
        result = state.protocols.start(hypothesis_name, board_manager=bfm, config=config, **extra)
        return result, getattr(state.protocols, "active_run", None)

    # the writer opened on the worker below captures no loop, so its
    # integrity-failure stop must reach this one through AppState's binding.
    bind_event_loop = getattr(state, "bind_event_loop", None)
    if callable(bind_event_loop):
        bind_event_loop(asyncio.get_running_loop())
    done = asyncio.Event()
    pending = _run_starts_in_flight(state)
    pending.add(done)
    try:
        if inspect.iscoroutinefunction(getattr(type(bfm), "run_start_off_the_loop", None)):
            return await bfm.run_start_off_the_loop(start)
        return await complete_thread_call(start)
    finally:
        pending.discard(done)
        done.set()


async def reserve_main_attempt_off_the_loop(
    state, allocation_snapshot: dict, preview_snapshot: dict, *, provisional: bool, semantic_campaign_id,
) -> tuple[dict, object]:
    """The Run-start reservation (a D-19 point: every accepted raw file is re-hashed in full, ``reserve`` /
    ``reserve_provisional`` carry ``@always_full_rehash``) and, for a Main attempt, the registry's continuation
    claim, on a worker thread (pm622): at 24 accepted Runs that hashing is minutes on the event loop while the
    board streams. One computation (``hash_each_file_once``), so each raw file is read once for both.

    Returns ``(attempt, claim)``; ``claim`` is the exception when it could not be built (the caller records an
    ineligible claim, fail closed, as before) and None when the selected purpose is not Main (not built). A reservation refusal raises as
    before. Thread-safety: the worker touches only the attempt registry and the provenance store, which
    serialise their own writes (``AttemptRegistry._lock``, ``ResearchProvenanceStore._lock`` and the per-
    registry thread + process ``registry_write_lock``) and replace files atomically; it reads the study state
    (its own lock) and writes no in-memory server state. The awaiting start does nothing until it returns."""

    registry = state.attempt_registry

    def reserve() -> tuple[dict, object]:
        with hash_each_file_once():
            if provisional:
                attempt = registry.reserve_provisional(
                    allocation_snapshot, preview_snapshot, semantic_campaign_id=semantic_campaign_id
                )
            else:
                attempt = registry.reserve(
                    allocation_snapshot, preview_snapshot, semantic_campaign_id=semantic_campaign_id
                )
            if preview_snapshot.get("purpose") != "MAIN_EXPERIMENT":
                return attempt, None
            return attempt, _main_continuation_claim_or_error(registry, attempt)

    return await asyncio.to_thread(reserve)


def _main_continuation_claim_or_error(registry, attempt: dict):
    try:
        return registry.main_continuation_claim(attempt)
    except Exception as exc:  # noqa: BLE001 -- fail closed: the caller records an ineligible claim
        return exc


async def wait_for_run_starts_in_flight(state) -> None:
    """Hold an operator Stop until a Run start's worker step has returned.

    While the start ran on the loop a Stop could only be served after it; the
    Stop keeps that order, so it never finalises a Run whose start is still
    sending board commands. Once the step returns, the start's own guard
    (``run_stopped_during_start``) closes any SD session it opened. The loop
    stays free meanwhile.
    """

    for done in list(getattr(state, _RUN_STARTS_IN_FLIGHT_ATTR, None) or ()):
        await done.wait()


async def abort_started_main_attempt_safely(
    state,
    board_manager,
    startup_error: Exception,
) -> dict:
    """Close an opened physical Main session before aborting its Run attempt."""

    primary = f"{type(startup_error).__name__}: {startup_error}"
    close_evidence = None
    close_failure = None
    if physical_main_cleanup_required(board_manager):
        try:
            close_evidence = await board_manager.close_physical_main_recording(
                close_delay_s=float(state.protocols.sd_ingest.close_delay_s),
                restore_stream=True,
            )
        except Exception as exc:
            close_failure = f"{type(exc).__name__}: {exc}"
            if not bool(getattr(board_manager, "recovery_required", False)):
                board_manager.require_configuration_recovery(
                    "Physical Main startup abort could not prove safe session closure"
                )

    details = {
        "startup_failure": primary,
        "physical_close": close_evidence,
        "physical_close_failure": close_failure,
    }
    try:
        state.protocols.record_manifest_event(
            "main_pre_conductor_startup_abort",
            details,
        )
    except Exception:
        logger.exception("Could not append Main pre-conductor startup-abort event")
    reason = primary
    if close_failure is not None:
        reason = f"{reason}; physical_startup_cleanup_failed:{close_failure}"
    return state.protocols.stop(
        board_manager=board_manager,
        status="aborted",
        abort_reason=reason,
    )


def experiment1_acquisition_gate(hypothesis_name: str, acquisition_mode: str) -> dict:
    """Compatibility presentation for the backend-owned study-state gate."""

    normalized_mode = str(acquisition_mode or "nonformal").strip().lower()
    is_experiment1 = str(hypothesis_name) in EXPERIMENT1_PROTOCOL_IDS
    allowed = not (is_experiment1 and normalized_mode == "formal")
    return {
        "allowed": allowed,
        "hypothesis_name": str(hypothesis_name),
        "acquisition_mode": normalized_mode,
        "hardware_interface_status": EXPERIMENT1_HARDWARE_INTERFACE_STATUS,
        "main_experiment_acquisition_allowed": False,
        "reason": (
            None
            if allowed
            else "Acquisition is blocked by the Experiment 1 study-state gate."
        ),
    }


def _default_start_headset(protocol, operator_gated: bool) -> str:
    return protocol.headset


def _requested_clock_scale(payload: ProtocolStartPayload) -> float:
    """The single virtual-clock scale this start request names ("both").

    An explicit ``payload.clock_scale`` always wins. ``drill_timing=True``
    with no explicit ``clock_scale`` is the smoke-test alias into the same
    mechanism, at the design authority's default (``DEFAULT_VIRTUAL_CLOCK_SCALE``,
    10x). Neither set means unity (real timing).
    """
    if payload.clock_scale is not None:
        return float(payload.clock_scale)
    if payload.drill_timing:
        return DEFAULT_VIRTUAL_CLOCK_SCALE
    return 1.0


def _stamp_campaign_id(snapshot: dict, state) -> dict:
    """Additive: a one-press campaign's id on a non-Main attempt's purpose snapshot."""

    campaign_id = getattr(getattr(state, "protocols", None), "campaign_id", None)
    if campaign_id and snapshot.get("purpose") != "MAIN_EXPERIMENT":
        snapshot["campaign_id"] = str(campaign_id)
    return snapshot


def _semantic_campaign_scope(state) -> str:
    """the campaign id this attempt's marker identity is made.

    A Run inside a campaign (technical validation, rehearsal) takes that
    campaign's id. A Run outside any campaign (a Main slot started by hand) is
    its own scope: a fresh id no other attempt shares, so every Main, technical
    validation and rehearsal Run gets a distinct identity. The id is written
    into the attempt's own record at allocation (before its card opens) and
    read back from that record, never from "the current campaign".
    """

    campaign_id = getattr(getattr(state, "protocols", None), "campaign_id", None)
    if campaign_id:
        return str(campaign_id)
    return f"single-run-{uuid.uuid4().hex}"


def _technical_history_main_start_block(bfm) -> dict | None:
    """ (option a) refuse a Main start BEFORE any
    attempt is reserved when a technical-validation session on this board
    connection would make it fail at the board (stream left stopped, or a
    technical lifecycle not proved closed). The board answers read-only; no
    Main attempt is consumed and Main's board code is unchanged."""

    query = getattr(bfm, "technical_history_main_start_block", None)
    block = query() if callable(query) else None
    if not isinstance(block, dict) or not block:
        return None
    return {**block, "error": block.get("message")}


def _main_start_board_preflight(state, bfm, allocation_snapshot: dict, config: dict) -> dict | None:
    """PM pm158: refuse a Main start BEFORE any attempt is reserved when the
    board would refuse it before sending anything (``BrainFlowManager.main_start_preflight``:
    the start's own board-group refusals, same order, same text, for the attempt the
    reservation would make and the registry's claim for it). Read-only: no attempt
    row, no journal line, no phase change, no file, no board command. Anything this
    question cannot answer (no such board query, an unreadable registry) is ``None``:
    the real start then decides, unchanged."""

    query = getattr(bfm, "main_start_preflight", None)
    registry = getattr(state, "attempt_registry", None)
    if not callable(query) or registry is None:
        return None
    try:
        attempt = registry.next_main_attempt(int(allocation_snapshot["run_number"]))
        try:
            claim = registry.hypothetical_main_continuation_claim(attempt)
        except Exception as exc:  # noqa: BLE001 -- as the real start: an ineligible claim
            claim = unavailable_main_continuation_claim(attempt, exc)
        # the run manager's own recollection rule (``_physical_start_context``)
        recollection = bool(
            config.get("recollection")
            or config.get("pair_recollection")
            or int(config.get("pair_recollection_count") or 0) > 0
        )
        block = query(
            attempt["run_number"],
            attempt["run_attempt_number"],
            attempt_identity=attempt["attempt_key"],
            continuation_claim=claim,
            recollection=recollection,
        )
    except Exception as exc:  # noqa: BLE001 -- a preflight never refuses on its own error
        logger.warning("Main start preflight could not be evaluated: %s", exc)
        return None
    if not isinstance(block, dict) or not block:
        return None
    return {**block, "error": block.get("error") or block.get("message")}


def _start_slot_range_end(state, purpose) -> int:
    """The last Run slot a Start may name (PM pm162): Main's planned count, through the attempt
    registry's read API; the slot pool (24) for every other purpose, or when it cannot be read."""

    from eeg.run_count import main_slot_pool_count

    if purpose is not AcquisitionPurpose.MAIN_EXPERIMENT:
        return main_slot_pool_count()
    reader = getattr(getattr(state, "attempt_registry", None), "planned_main_run_count", None)
    if not callable(reader):
        return main_slot_pool_count()
    try:
        return int(reader())
    except Exception:  # noqa: BLE001 - only the wording of a refusal depends on it
        return main_slot_pool_count()


def _live_rail_start_block(bfm) -> dict | None:
    provider = getattr(bfm, "live_rail_status", None)
    live = provider() if callable(provider) else {
        "schema_version": "experiment1_live_rail_state.v1",
        "status": "unavailable",
        "channels": [],
        "rail_channel_mask": 0,
        "unavailable_reason": "live_rail_authority_not_available",
    }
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


def _operator_flow(state) -> ProtocolOperatorFlow:
    return ProtocolOperatorFlow(
        gate_manager=state.operator_gate,
        protocol_conductor=state.protocol_conductor,
        protocol_manager=state.protocols,
    )


def _build_execution_plan(*args, **kwargs):
    from eeg.protocol_execution import build_execution_plan

    return build_execution_plan(*args, **kwargs)


def main_admission_arm_refusal(state) -> JSONResponse | None:
    """Main admission requires more than an
    Arm manifest that merely exists. The frozen manifest must have been
    armed for purpose "main" (a hardware-system-test or rehearsal Arm in
    the same process must never admit Main) and must carry the live
    study-config fingerprint (an Arm frozen against a since-edited config
    must not admit Main). Fails closed on an unresolvable live fingerprint.
    Returns a 409 ``JSONResponse`` on refusal, else ``None``."""

    arm_manifest = state.arm_manifest_store.current()
    arm_purpose = (getattr(arm_manifest, "configuration", None) or {}).get("purpose")
    if arm_purpose != "main":
        return JSONResponse(
            status_code=409,
            content={
                "error": (
                    "The frozen pre-run checks session was not made for purpose "
                    "'main' -- Main admission requires the Main pre-run checks."
                ),
                "reason_code": "main_admission_arm_purpose_mismatch",
                "arm_purpose": arm_purpose,
            },
        )
    try:
        live_fingerprint = study_config.fingerprint()
    except study_config.StudyConfigError as exc:
        return JSONResponse(
            status_code=409,
            content={
                "error": f"Study configuration is invalid: {exc}",
                "reason_code": "main_admission_config_unavailable",
            },
        )
    if not live_fingerprint or getattr(arm_manifest, "config_fingerprint", None) != live_fingerprint:
        return JSONResponse(
            status_code=409,
            content={
                "error": (
                    "The pre-run checks session's config_fingerprint does not match "
                    "the live study configuration -- run the pre-run checks again before Main."
                ),
                "reason_code": "main_admission_arm_fingerprint_mismatch",
            },
        )
    return None


def _require_full_readiness_before_collection(
    state,
    bfm,
    *,
    hypothesis_name: str,
    run_id: str,
    scientific_purpose: str | None,
    require_arm_manifest: bool = True,
):
    """
    The audit found ``ProtocolConductor._run`` enters Run collection
    (``pair_state_machine.enter_run_collection``) after preflight
    impedance alone -- never calling the canonical Continue evaluator
    (``eeg.acquisition.continue_readiness.evaluate_continue_readiness``,
    the same one Resume/Continue use.1). This function is the
    start-service half of the fix: it requires a passing full-readiness
    evaluation from that same canonical evaluator before the conductor is
    ever started, and hands the resulting evidence record to the conductor
    (via the execution plan) so ``ProtocolConductor._run`` can refuse to
    enter Run collection without it (the conductor-side half of the fix,
    unconditional as of -- ``eeg/protocol_execution/
    conductor.py``) -- collection entry no longer depends solely on this
    call site remembering to check first, and no caller may reach the
    conductor without this evidence any more, PIPELINE_TEST included.

    Parameters
    ----------
    require_arm_manifest: bool
        Whether a frozen Arm manifest is required before the readiness
        evaluation even runs. ``True`` for every real (non-PIPELINE_TEST)
        Experiment-1 collection start. ``False`` for PIPELINE_TEST (the
        "Mock Run" UI rehearsal route) -- the rehearsal precedent
        (``eeg/routes_arm.py``, ``purpose="rehearsal"``) already treats a
        synthetic pipeline smoke-test as legitimately exempt from the Arm
        gate itself; it is NOT exempt from full-readiness evaluation any
        more (closure) -- the evaluation below still runs and
        must still pass.

    (rail) ``evidence_dict``'s own
    ``pair_binding`` now also carries ``admission_token``, a fresh random
    value generated by this call and never reused -- the call site below
    must copy it onto the execution plan's own ``admission_token`` field
    (never derive it from a caller-supplied value) so the conductor's guard
    can require the two to match, refusing any readiness result -- however
    genuinely passing, pair-bound and fingerprint-bound -- that was not
    produced by the same call that admits the run.

    Returns ``(True, evidence_dict)`` on success, or ``(False,
    JSONResponse)`` with a 409 naming what is missing/failed.
    """

    if require_arm_manifest and state.arm_manifest_store.current() is None:
        return False, JSONResponse(
            status_code=409,
            content={
                "error": (
                    "No pre-run checks session is frozen -- the pre-run checks "
                    "must pass before Run collection may begin."
                ),
            },
        )

    # (second layer; the same check also runs early in
    # start_protocol_use_case, before any attempt is reserved).
    if require_arm_manifest and str(scientific_purpose or "").upper() == "MAIN_EXPERIMENT":
        refusal = main_admission_arm_refusal(state)
        if refusal is not None:
            return False, refusal

    # (rail) same-call binding
    # no clock. The readiness result consumed at collection entry must be
    # the one produced by THIS Continue/Start call -- not merely one that
    # happens to share this call's pair (hypothesis_name/run_id) and
    # config_fingerprint. A per-admission token, generated fresh right
    # here and folded into ``pair_binding`` (so it is covered by the
    # evaluator's own ``evidence_digest``, same as every other
    # pair_binding field), is the call-identity marker: it is never
    # persisted, never reused across calls, and unknown outside this one
    # evaluation. The conductor's execution-boundary guard
    # (``eeg/protocol_execution/conductor.py``) separately requires the
    # plan's own ``admission_token`` (set by this same call, immediately
    # below, from this same local variable -- never derived from the
    # evidence dict a caller could hand-build) to match the token embedded
    # in the evidence's ``pair_binding``. Replaying an earlier call's
    # genuinely-passing, correctly pair/fingerprint-bound evidence at a
    # later call therefore fails: the later call's own admission_token is
    # a fresh random value the earlier evidence cannot contain. This
    # replaces any clock/``checked_at``-based staleness threshold (
    # explicitly rules out inventing one -- see the removed "staleness is
    # caller-enforced, not guard-enforced" language this fix supersedes in
    # ``eeg/protocol_execution/conductor.py`` and ``eeg/protocol_execution/
    # shared.py``); no such threshold existed in code before this fix.
    admission_token = secrets.token_hex(16)
    readiness_checks = build_readiness_checks(state, bfm)
    readiness = evaluate_continue_readiness(
        connections_check=readiness_checks["connections"],
        liveness_check=readiness_checks["device_liveness"],
        policy_check=readiness_checks["policy"],
        # Gate 6 (MainExperimentAuthority) deliberately omitted, same
        # reasoning as eeg/routes_pair_state.py's Continue door
        # (round #2) it is a
        # Main-collection authorization gate, not pair-level readiness.
        link_readiness_check=readiness_checks.get("link_readiness"),
        pair_binding={
            "hypothesis_name": hypothesis_name,
            "run_id": run_id,
            "scientific_purpose": scientific_purpose,
            "attempt": 1,
            "admission_token": admission_token,
        },
    )
    if not readiness["passed"]:
        return False, JSONResponse(
            status_code=409,
            content={
                "error": (
                    "Full readiness is not satisfied -- Run collection "
                    "is refused before any timed interval begins."
                ),
                "reasons": list(readiness["reasons"]),
                "readiness_evidence": readiness["evidence"],
            },
        )
    return True, readiness["evidence"]


def technical_validation_approved_refresh_s(state) -> float | None:
    """The approved refresh settling A a technical-validation Run is built from, or ``None``.

    The approval a real TV rig writes: the signed line, read by the same
    hardware-system-test reader Arm step 6 uses (``eeg.routes_arm._signed_settling_approval``).
    It accepts the ``hardware_system_test_only`` line and a Main line, re-validates
    against the live projection and returns the stored value. ``None`` means no
    approval: the start is refused. There is no default value.
    """

    validation = getattr(state, "investigator_validation", None)
    reader = getattr(validation, "approved_hardware_system_test_refresh_settling_duration", None)
    value = reader() if callable(reader) else None
    return None if value is None else float(value)


#: Set by the campaign executor around one Run start (``eeg.routes_campaign``):
#: a callable returning the reason of a Stop that landed while the start is in
#: flight, else ``None``. Unset (``None``) for every other start door.
RUN_START_STOP_REQUESTED: ContextVar[Optional[Callable[[], Optional[str]]]] = ContextVar(
    "RUN_START_STOP_REQUESTED", default=None,
)

#: ``reason_code`` of a Run start stopped by a campaign Stop during its pre-run pass.
RUN_START_STOPPED_AFTER_PRE_RUN_CHECKS = "run_start_stopped_during_pre_run_checks"


def stopped_after_pre_run_checks_refusal() -> Optional[JSONResponse]:
    """review: the 409 that stops a Run start whose campaign was stopped
    during the pre-run pass, else ``None`` (also ``None`` outside a campaign Run)."""

    asked = RUN_START_STOP_REQUESTED.get()
    reason = asked() if callable(asked) else None
    if reason is None:
        return None
    return JSONResponse(status_code=409, content={
        "reason_code": RUN_START_STOPPED_AFTER_PRE_RUN_CHECKS,
        "error": "The campaign was stopped during this Run's pre-run checks; the Run was not started.",
        "stop_reason": str(reason),
    })


async def start_protocol_use_case(
    *,
    state,
    bfm,
    ws_mgr,
    hypothesis_name: str,
    payload: ProtocolStartPayload | None = None,
):
    """Start a protocol without depending on FastAPI route registration."""

    payload = payload or ProtocolStartPayload()
    # eeg-review F1 (realign): a release already in flight (an operator Stop's, pm343
    # Q8) finishes before anything below judges the board.
    release_refusal = await stream_release_in_flight_refusal(state)
    if release_refusal is not None:
        return release_refusal
    lingering = lingering_run_start_refusal(state)
    if lingering is not None:
        return lingering
    if hypothesis_name == "aliasing_nyquist_proof" and not payload.operator_gated:
        return JSONResponse(
            status_code=400,
            content={"error": "aliasing_nyquist_proof requires the pre-flight operator gate."},
        )
    if payload.operator_gated and not payload.auto_execute:
        return JSONResponse(
            status_code=400,
            content={"error": "Operator-gated protocol starts must auto-execute the pre-flight gate."},
        )
    if (
        str(hypothesis_name) in EXPERIMENT1_PROTOCOL_IDS
        and state.vr_device.state.active_source.value == "none"
    ):
        vr_device = state.vr_device.state
        return JSONResponse(
            status_code=409,
            content={
                "error": (
                    "Select and activate the VR Emulator, or VR Real (VR Real is for Main or technical-validation Runs only), before starting the protocol. "
                    "Unavailable Real hardware is never replaced by the Quest emulator automatically."
                ),
                "vr_device": vr_device.to_dict(),
            },
        )
    phase7a1_attempt = None
    purpose_snapshot = None
    allocation_snapshot = None
    tv_approved_refresh_s = None
    if str(hypothesis_name) in EXPERIMENT1_PROTOCOL_IDS:
        # Q5 = A (the operator, P10) a plain Start under a rehearsal Arm
        # is refused before anything is selected or reserved; a rehearsal Run
        # uses the Mock Run door (DEDICATED_MOCK_START).
        if frozen_pre_run_purpose(state) == "rehearsal" and not DEDICATED_MOCK_START.get():
            return JSONResponse(
                status_code=409,
                content={
                    "reason_code": "rehearsal_plain_start_refused",
                    "error": REHEARSAL_PLAIN_START_REFUSAL,
                },
            )
        # VR-1: on the real headset only Main and technical
        # validation run the Main refresh procedure; the non-formal
        # descriptive_only policy cannot verify a real headset, so any other
        # real-headset start would stop at its first refresh preparation.
        # Refused here, before any purpose selection, reservation, ADB
        # command or marker. VR Emulator starts are unchanged.
        if (
            state.vr_device.state.active_source.value == "hardware"
            # with nothing chosen yet (no Arm, no purpose) the existing
            # "select a purpose" refusal below is the plainer answer.
            and (purpose_now := effective_start_purpose(state)) is not None
            and purpose_now not in REAL_HEADSET_ACQUISITION_PURPOSES
        ):
            return JSONResponse(
                status_code=409,
                content={
                    "reason_code": "real_headset_requires_main_or_technical_validation",
                    "error": REAL_HEADSET_PURPOSE_REFUSAL,
                },
            )
        # the acquisition purpose comes from the pre-run purpose frozen at Arm.
        # Setting it before the later gates is intended: a purpose derived from an
        # Arm is not an operator selection and is cleared on Arm Restart.
        purpose_refusal = apply_frozen_purpose(state)
        if purpose_refusal is not None:
            return purpose_refusal
        purpose_status = state.acquisition_purpose.status()
        if purpose_status.get("purpose") is None:
            return JSONResponse(
                status_code=409,
                content={
                    "error": "Select and confirm an acquisition purpose before starting Experiment 1.",
                    "purpose": purpose_status,
                },
            )
        purpose = AcquisitionPurpose(purpose_status["purpose"])
        if purpose is AcquisitionPurpose.MAIN_EXPERIMENT and (
            bfm.is_emulator
            or state.eeg_device.state.selected_mode.value == "emulator"
            or state.vr_device.state.selected_mode.value == "emulator"
            or state.quest.is_emulator_enabled
        ):
            return JSONResponse(
                status_code=409,
                content={
                    "reason_code": "main_experiment_emulator_forbidden",
                    "error": (
                        "MAIN_EXPERIMENT requires real EEG and real Quest hardware; "
                        "it is never selectable while either emulator is active."
                    ),
                },
            )
        if (
            purpose is AcquisitionPurpose.MAIN_EXPERIMENT
            and not DEDICATED_MAIN_START.get()
        ):
            return JSONResponse(
                status_code=409,
                content={
                    "reason_code": "main_experiment_dedicated_start_required",
                    "error": "Use the dedicated current Main Experiment slot start operation.",
                },
            )
        if (
            purpose is AcquisitionPurpose.MAIN_EXPERIMENT
            and state.arm_manifest_store.current() is not None
        ):
            # refuse a wrong-purpose / stale-fingerprint Arm before any
            # attempt is reserved or run started (the later check in
            # _require_full_readiness_before_collection stays as layer two;
            # a missing manifest is still refused there).
            # pm363: loads and fingerprints the study configuration; off the loop.
            early_refusal = await asyncio.to_thread(main_admission_arm_refusal, state)
            if early_refusal is not None:
                return early_refusal
        # gate (stage A) every Experiment-1 Start door converges
        # here (plain Start, dedicated Main start, Mock Run, campaign Runs,
        # collection controller). Refuse unless Pre-run is complete for this
        # purpose: a current, valid protocol signature (Main: scope).
        # Placed before any attempt is reserved.
        # the live check builds the full signing content; off the loop
        # while the board streams (the P7b pattern).
        signature_block = await asyncio.to_thread(
            signature_refusal, state, gate_purpose_for_acquisition(purpose), f"start {hypothesis_name}"
        )
        if signature_block is not None:
            return signature_block
        try:
            state.experiment1_study_state.assert_acquisition_allowed(purpose)
        except StudyStateError as exc:
            return JSONResponse(status_code=409, content=exc.to_dict())
        if payload.aliasing_run_index is None:
            # PM pm162: Main names its planned range (1 through N); other purposes the pool (24).
            last_slot = _start_slot_range_end(state, purpose)
            return JSONResponse(
                status_code=400,
                content={"error": f"Select an explicit frozen allocation Run slot from 1 through {last_slot}."},
            )
        try:
            allocation_snapshot = state.frozen_allocation.execution_snapshot(
                payload.aliasing_run_index, purpose
            )
        except (KeyError, ValueError) as exc:
            return JSONResponse(status_code=400, content={"error": str(exc)})
        if purpose is AcquisitionPurpose.TECHNICAL_VALIDATION:
            approved_value = await asyncio.to_thread(technical_validation_approved_refresh_s, state)
            if approved_value is None:
                return JSONResponse(
                    status_code=409,
                    content={"error": (
                        "Technical-validation refresh-settling approval is absent; a technical "
                        "Run uses the same approved settling as Main and does not invent one."
                    )},
                )
            tv_approved_refresh_s = float(approved_value)
    selected_purpose = state.acquisition_purpose.status().get("purpose")
    acquisition_gate = experiment1_acquisition_gate(
        hypothesis_name,
        selected_purpose.lower() if selected_purpose else payload.acquisition_mode,
    )
    if not acquisition_gate["allowed"]:
        return JSONResponse(status_code=409, content=acquisition_gate)
    if hypothesis_name == "aliasing_nyquist_proof" and not payload.operator_gated:
        return JSONResponse(
            status_code=400,
            content={"error": "aliasing_nyquist_proof requires the pre-flight operator gate."},
        )
    if payload.operator_gated and not payload.auto_execute:
        return JSONResponse(
            status_code=400,
            content={"error": "Operator-gated protocol starts must auto-execute the pre-flight gate."},
        )

    if payload.use_emulators:
        if bfm.is_streaming and not bfm.is_emulator:
            return JSONResponse(
                status_code=400,
                content={"error": "Stop the physical OpenBCI stream before starting an emulator-backed protocol run."},
            )
        if not bfm.is_streaming:
            return JSONResponse(
                status_code=409,
                content={
                    "error": "Select EEG Emulator and use Start Emulator before launching the protocol."
                },
            )

    if bool(getattr(bfm, "_impedance_running", False)):
        return JSONResponse(
            status_code=409,
            content={"error": "Protocol acquisition is blocked during an impedance transaction."},
        )
    diagnostics_block = diagnostics_capture_start_block(bfm)
    if diagnostics_block is not None:
        return diagnostics_block
    if bool(getattr(bfm, "recovery_required", False)):
        return JSONResponse(
            status_code=409,
            content={
                "error": "Board configuration recovery required before protocol acquisition.",
                "recovery_required": True,
                "recovery_reason": getattr(bfm, "recovery_reason", None),
            },
        )
    if not bfm.is_streaming or bfm.board is None:
        return JSONResponse(
            status_code=400,
            content={"error": "Board must be streaming before starting a protocol run."},
        )

    # Run-check redesign B, phase 5: every Arm check runs in this Run's own
    # pre-run phase (``eeg.run_start_checks``), for a technical-validation or Main
    # Run, after the door's own refusals above and before the protocol is loaded,
    # an attempt is reserved or anything reaches the board -- for the checks this
    # pass runs. The four Continue-readiness checks it skips (decided inline:
    # connections, device liveness, policy, link) run later, after the board's
    # Run-start window, and only for an auto_execute start (review: an
    # open item, not moved here). Off the loop: the
    # checks read the headset (ADB) and the data on disk.
    # Phase 6: this Run start's own record goes into the Run's manifest.
    pre_run_checks_out: dict = {}
    if str(hypothesis_name) in EXPERIMENT1_PROTOCOL_IDS:
        pre_run_block = await asyncio.to_thread(
            run_start_checks.run_start_refusal,
            state, bfm, purpose=selected_purpose, run_index=payload.aliasing_run_index,
            record_out=pre_run_checks_out,
        )
        if pre_run_block is not None:
            return JSONResponse(status_code=409, content=pre_run_block)
        # review: a campaign Stop that landed during the pass (deferred by
        # the executor while this start is in flight) stops the Run here, before
        # the protocol is loaded or anything reaches the board.
        stopped = stopped_after_pre_run_checks_refusal()
        if stopped is not None:
            return stopped

    try:
        protocol = state.protocols.get_protocol(hypothesis_name)
    except ValueError as exc:
        return JSONResponse(status_code=404, content={"error": str(exc)})

    vr_device = state.vr_device.state
    if vr_device.active_source.value == "none":
        return JSONResponse(
            status_code=409,
            content={
                "error": (
                    "Select and activate the VR Emulator, or VR Real (VR Real is for Main or technical-validation Runs only), before starting the protocol. "
                    "Unavailable Real hardware is never replaced by the Quest emulator automatically."
                ),
                "vr_device": vr_device.to_dict(),
            },
        )

    requested_clock_scale = _requested_clock_scale(payload)
    if non_unity_scale_requested(requested_clock_scale):
        eeg_device = state.eeg_device.state
        if eeg_device.active_source.value == "hardware":
            return JSONResponse(
                status_code=409,
                content={
                    "error": (
                        "drill_timing is not available: the EEG device is on hardware "
                        "source. There is no accelerated timing on hardware; a "
                        "rehearsal/drill on hardware always runs the normal experiment "
                        "cycle. Only an emulator-backed device may use drill_timing or "
                        "a non-unity clock_scale."
                    ),
                },
            )
        if vr_device.active_source.value == "hardware":
            return JSONResponse(
                status_code=409,
                content={
                    "error": (
                        "drill_timing is not available: the VR device is on hardware "
                        "source. There is no accelerated timing on hardware; a "
                        "rehearsal/drill on hardware always runs the normal experiment "
                        "cycle. Only an emulator-backed device may use drill_timing or "
                        "a non-unity clock_scale."
                    ),
                },
            )

    headset_model = payload.headset_model or _default_start_headset(
        protocol, payload.operator_gated
    )
    vr_backend = payload.vr_backend or vr_backend_for_headset(headset_model)
    if bfm.is_emulator:
        bfm.update_emulator_headset_model(headset_model)
        state.synthetic_display_adapter.sync()

    use_emulators = bool(
        payload.use_emulators or bfm.is_emulator or state.quest.is_emulator_enabled
    )
    resolved_virtual_clock = resolve_virtual_clock(requested_clock_scale)
    # "both" (virtual clock), fix round:
    # apply_virtual_clock only ever exists on the emulator BOARD
    # (SyntheticOpenBCIBoard, emulators/openbci.py), never on the
    # BrainFlowManager itself -- bfm.board is the only place this can
    # actually land. the resolved scale (including 1.0/unity) is
    # (re-)applied on every start where the board supports it, not only
    # when non-unity, so a prior drill's accelerated cadence can never
    # leak into a later unity-scale run on the same live emulator board.
    board_apply_virtual_clock = (
        getattr(bfm.board, "apply_virtual_clock", None) if bfm.is_emulator else None
    )
    if not resolved_virtual_clock.is_unity and not callable(board_apply_virtual_clock):
        # a non-unity scale that cannot actually reach the resolved
        # board must refuse the start outright -- silently continuing
        # would run only the schedule half of the acceleration (via
        # build_execution_plan) while the acquisition sample clock stayed
        # at real-time cadence, corrupting the on-disk timebase.
        return JSONResponse(
            status_code=409,
            content={
                "error": (
                    "A non-unity clock_scale was requested but the resolved "
                    "EEG board cannot apply a virtual clock (it is not an "
                    "emulator-backed board capable of accelerated sample-clock "
                    "generation). The protocol run was not started, rather than "
                    "silently running only the schedule half of the "
                    "acceleration while the acquisition sample clock stayed "
                    "at real-time cadence."
                ),
            },
        )
    if callable(board_apply_virtual_clock):
        board_apply_virtual_clock(resolved_virtual_clock.sample_clock_scale)

    link_stop_result = None
    brightness_result = None
    resolved_adb_serial = None
    vr_is_real_hardware = vr_device.active_source.value == "hardware"
    if vr_is_real_hardware:
        try:
            adb = await asyncio.to_thread(state.quest.adb_status)
        except Exception as exc:  # pragma: no cover - defensive
            logger.exception("start_protocol: adb_status probe failed")
            adb = {"status": "error", "message": str(exc)}
        target = await asyncio.to_thread(state.quest.resolve_experiment1_usb_target, adb)
        resolved_adb_serial = target.get("serial") if target.get("ready") is True else None
        selected_adb_serial = vr_device.hardware_identifier
        bound_adb_serial = state.quest.bound_real_serial
        supplied_adb_serial = str(payload.adb_serial or "").strip() or None
        identity_matches = bool(
            resolved_adb_serial
            and resolved_adb_serial == selected_adb_serial == bound_adb_serial
        )
        supplied_matches = supplied_adb_serial in {None, resolved_adb_serial}
        if not identity_matches or not supplied_matches:
            logger.error(
                "start_protocol rejected: Experiment-1 USB Quest identity mismatch "
                "(target=%s selected=%s bound=%s supplied=%s).",
                target, selected_adb_serial, bound_adb_serial, supplied_adb_serial,
            )
            return JSONResponse(
                status_code=409,
                content={
                    "reason_code": "experiment1_usb_quest_identity_mismatch",
                    "error": (
                        "Experiment-1 Real requires the same uniquely resolved USB Quest 2 "
                        "serial in the selected VR state, bound command owner, and optional "
                        "client serial assertion. Re-select VR Real after checking USB ADB."
                    ),
                    "adb": adb,
                    "experiment1_usb_target": target,
                    "selected_adb_serial": selected_adb_serial,
                    "bound_adb_serial": bound_adb_serial,
                    "supplied_adb_serial": supplied_adb_serial,
                },
            )
        # a real-headset Run start verifies (never prepares) the headset.
        if refusal := await asyncio.to_thread(headset_gate_reason, state, None):
            return JSONResponse(
                status_code=409, content={"reason_code": "headset_not_prepared", "error": refusal}
            )
        try:
            link_stop_result = await asyncio.to_thread(
                state.quest.disable_link_streaming, attempts=3
            )
        except Exception as exc:  # pragma: no cover - defensive
            link_stop_result = {"status": "error", "message": f"Link disable skipped: {exc}"}
        if link_stop_result.get("status") != "ok":
            message = (
                "Meta Quest Link is still active and could block Oculus Browser/WebXR. "
                "The protocol run was not started because Quest Link could not be disabled "
                "after three attempts. Disable Link on the headset/PC or run Link Diagnostics, "
                "then start the protocol again."
            )
            logger.error(
                "start_protocol rejected: Quest Link disable failed (result=%s)",
                link_stop_result,
            )
            return JSONResponse(
                status_code=409,
                content={
                    "error": message,
                    "meta_link_active": True,
                    "link_stop": link_stop_result,
                },
            )
        requested_brightness = (
            payload.brightness
            if payload.brightness is not None
            else payload.brightness_percent
        )
        try:
            brightness_result = await asyncio.to_thread(
                state.quest.set_brightness,
                int(requested_brightness) if requested_brightness is not None else 100,
            )
        except Exception as exc:  # pragma: no cover - defensive
            brightness_result = {
                "status": "error",
                "message": f"Brightness set skipped: {exc}",
            }

    # AUD15-08(c): every live-Start-path run manifest must carry a
    # config_fingerprint -- from the frozen Arm session manifest
    # (eeg.arm_sequence.SessionManifestStore) when one exists for this
    # session, or freshly from eeg.study_config.fingerprint when it does
    # not (mirrors the existing eeg/routes_data.py "acquire_evidence"
    # threading and the eeg/routes_arm.py Arm-time computation). An invalid
    # on-disk config file fails closed with a 409 here, the same pattern
    # routes_arm.py already uses for the identical StudyConfigError case,
    # rather than starting a Run whose manifest has no config_fingerprint.
    current_arm_manifest = state.arm_manifest_store.current()
    if current_arm_manifest is not None:
        config_fingerprint = current_arm_manifest.config_fingerprint
    else:
        try:
            config_fingerprint = study_config.fingerprint()
        except study_config.StudyConfigError as exc:
            return JSONResponse(
                status_code=409,
                content={"error": f"Study configuration is invalid: {exc}"},
            )
    if not config_fingerprint:
        # Defensive fail-closed: neither source above should ever produce
        # an empty value on a valid config file, but a Run manifest with no
        # config_fingerprint is exactly the AUD15-08(c) gap this closes --
        # refuse rather than silently proceed.
        return JSONResponse(
            status_code=409,
            content={
                "error": (
                    "config_fingerprint could not be resolved for this Run "
                    "(neither the frozen pre-run checks session nor "
                    "eeg.study_config.fingerprint() produced one) -- refusing "
                    "to start a Run whose manifest would have no "
                    "config_fingerprint."
                ),
            },
        )

    config = {
        "operator_label": payload.operator_label,
        "config_fingerprint": config_fingerprint,
        # the runtime fingerprint and signed methodology digest /
        # signature id frozen into the Arm manifest, so run_manifest.json
        # records them next to the config fingerprint. Absent (None) when no
        # Arm manifest exists; ProtocolRunManager records only what is known.
        "runtime_fingerprint": getattr(current_arm_manifest, "runtime_fingerprint", None),
        "methodology_digest": getattr(current_arm_manifest, "methodology_digest", None),
        "signature_id": getattr(current_arm_manifest, "signature_id", None),
        # Run-check redesign B, phase 6: the pre-run checks made at this Run's own
        # start (``eeg.run_start_checks``); None when none ran (rehearsal).
        "pre_run_checks": pre_run_checks_out.get("record"),
        # Tells ProtocolRunManager.start this is the live Start path
        # where a missing config_fingerprint must fail closed rather than
        # silently proceed (AUD15-08(c)) -- unlike eeg.testing.synthetic_
        # runtime's intentionally-optional threading for a session with no
        # frozen Arm manifest yet.
        "require_config_fingerprint": True,
        "sd_duration": payload.sd_duration,
        "expected_sd_filename": payload.expected_sd_filename,
        "use_emulators": use_emulators,
        "notes": payload.repetition_note if payload.repetition_note is not None else payload.notes,
        "repetition_note": payload.repetition_note if payload.repetition_note is not None else payload.notes,
        "headset_model": headset_model,
        "vr_backend": vr_backend,
        "refresh_rate_hz": payload.refresh_rate_hz,
        "brightness": payload.brightness if payload.brightness is not None else payload.brightness_percent,
        "adb_serial": resolved_adb_serial if vr_is_real_hardware else payload.adb_serial,
        "auto_execute": payload.auto_execute,
        "block_duration_s": payload.block_duration_s,
        "drill_timing": payload.drill_timing,
        # "both" (virtual clock) recorded verbatim into the run
        # manifest via ProtocolRunManager._initial_manifest's "config" key,
        # so the scale a Run actually used is durable evidence on disk, not
        # only live process state.
        "clock_scale": resolved_virtual_clock.clock_scale,
        "virtual_clock": resolved_virtual_clock.to_dict(),
        "prng_seed": payload.prng_seed,
        "aliasing_run_index": payload.aliasing_run_index,
        "require_vr_ack": payload.require_vr_ack,
        "vr_ack_timeout_s": payload.vr_ack_timeout_s,
        "operator_gated": payload.operator_gated,
        "acquisition_mode": payload.acquisition_mode,
        "input_type": payload.input_type or (
            "synthetic_fixture" if use_emulators else "human_or_other"
        ),
        "vr_selected_mode": state.vr_device.state.selected_mode.value,
        "eeg_selected_mode": state.eeg_device.state.selected_mode.value,
        **refresh_procedure_config(
            hypothesis_name,
            payload,
            vr_selected_mode=state.vr_device.state.selected_mode.value,
        ),
        "mock_run_rehearsal": bool(DEDICATED_MOCK_START.get()),
    }
    if config["mock_run_rehearsal"]:
        config["formal_slot_effect"] = "none"
        config["automatic_analysis_enabled"] = False
    if allocation_snapshot is not None:
        try:
            preview_snapshot = state.acquisition_purpose.selected_snapshot().to_dict()
            main_start = DEDICATED_MAIN_AUTHORITY.get()
            if (
                preview_snapshot.get("purpose") == "MAIN_EXPERIMENT"
                and isinstance(main_start, dict)
                and isinstance(main_start.get("operational_authorities"), dict)
            ):
                preview_snapshot["operational_authorities"] = main_start[
                    "operational_authorities"
                ]
            _stamp_campaign_id(preview_snapshot, state)
            if preview_snapshot.get("purpose") == "MAIN_EXPERIMENT":
                live_block = _live_rail_start_block(bfm)
                if live_block is not None:
                    return JSONResponse(status_code=409, content=live_block)
                technical_block = _technical_history_main_start_block(bfm)
                if technical_block is not None:
                    return JSONResponse(status_code=409, content=technical_block)
                # PM pm158: the board's own refusals that send nothing, asked before
                # the reservation, so a refused start consumes no attempt (the same
                # status and text the real start's board refusal returns).
                board_block = _main_start_board_preflight(
                    state, bfm, allocation_snapshot, config
                )
                if board_block is not None:
                    return JSONResponse(status_code=400, content=board_block)
            phase7a1_attempt, main_continuation_claim = await reserve_main_attempt_off_the_loop(
                state,
                allocation_snapshot,
                preview_snapshot,
                provisional=(
                    isinstance(main_start, dict)
                    and main_start.get("authority_mode") == "provisional_acquisition"
                ),
                semantic_campaign_id=_semantic_campaign_scope(state),
            )
            purpose_snapshot = state.acquisition_purpose.snapshot_for_attempt(
                phase7a1_attempt["run_id"]
            ).to_dict()
            if "operational_authorities" in preview_snapshot:
                purpose_snapshot["operational_authorities"] = preview_snapshot[
                    "operational_authorities"
                ]
        except (RuntimeError, ValueError, OSError) as exc:
            return JSONResponse(status_code=409, content={"error": str(exc)})
        config.update(
            {
                "phase7a1_attempt": phase7a1_attempt,
                "frozen_allocation": allocation_snapshot,
                "purpose_snapshot": purpose_snapshot,
                "scientific_purpose": purpose_snapshot["purpose"],
                "acquisition_mode": purpose_snapshot["purpose"].lower(),
                "main_experiment_slot_eligible": purpose_snapshot[
                    "main_experiment_slot_eligible"
                ],
                "scientific_analysis_allowed": purpose_snapshot[
                    "scientific_analysis_allowed"
                ],
                "required_report_markings": purpose_snapshot[
                    "required_report_markings"
                ],
            }
        )
        if purpose_snapshot["purpose"] == "MAIN_EXPERIMENT":
            # plan line 2: the registry's continuation claim, read from the
            # attempt records on disk; the board uses it only on a fresh connection
            # after a reconnect, and only with its own proofs (eeg/board.py
            # ``_reconnect_continuation_authority``). A claim that cannot be built is
            # an INELIGIBLE claim naming ``unavailable`` (a reason
            # code, not only a log warning); it grants nothing (fail closed).
            if main_continuation_claim is None:  # the preview was not Main (not expected): built here, off the loop
                main_continuation_claim = await asyncio.to_thread(
                    _main_continuation_claim_or_error, state.attempt_registry, phase7a1_attempt
                )
            if isinstance(main_continuation_claim, Exception):  # fail closed: an ineligible claim
                logger.warning("Main continuation claim could not be built: %s", main_continuation_claim)
                config["main_continuation_claim"] = unavailable_main_continuation_claim(
                    phase7a1_attempt, main_continuation_claim
                )
            else:
                config["main_continuation_claim"] = main_continuation_claim
        if tv_approved_refresh_s is not None:
            # A technical-validation Run exercises Main's refresh-change procedure at the
            # same approved settling value Main reads; only the purpose label differs.
            config.update({
                "refresh_stabilization_s": tv_approved_refresh_s,
                "approved_refresh_stabilization_s": tv_approved_refresh_s,
                "refresh_settling_method_id": REFRESH_SETTLING_METHOD_ID,
                "main_refresh_adherence_enabled": True,
                "phase6b_nonformal_enabled": False,
                "quest_refresh_policy": "experiment1_main_refresh_adherence",
                "tv_main_refresh_procedure": True,
            })
    startup_owns_physical_cleanup = False
    try:
        # off the loop (the physical start lifecycle, 6.7 s on the loop in
        # session 13f, longer with a radio-link recovery at its `//`).
        result, opened_run = await _start_run_off_the_loop(
            state, bfm, hypothesis_name, config
        )
    except RunStopIncompleteError as exc:
        # P7c: the run manager's own refusal (a Run went lingering after the
        # early check above). The lingering Run is NOT this call's Run and is
        # never aborted here; only this call's own reservation is closed.
        if phase7a1_attempt is not None:
            state.acquisition_purpose.finish_attempt(phase7a1_attempt["run_id"])
            state.attempt_registry.transition(
                phase7a1_attempt["run_dir"], "ABORTED", reason=str(exc)
            )
        return JSONResponse(
            status_code=409,
            content={
                "reason_code": exc.reason_code,
                "error": str(exc),
                "message": str(exc),
                "run_id": exc.run_id,
            },
        )
    except ValueError as exc:
        startup_owns_physical_cleanup = physical_main_cleanup_required(bfm)
        if (
            startup_owns_physical_cleanup
            or getattr(state.protocols, "active_run", None) is not None
        ):
            await abort_started_main_attempt_safely(state, bfm, exc)
        elif phase7a1_attempt is not None:
            state.acquisition_purpose.finish_attempt(phase7a1_attempt["run_id"])
            state.attempt_registry.transition(
                phase7a1_attempt["run_dir"], "ABORTED", reason=str(exc)
            )
        return JSONResponse(status_code=404, content={"error": str(exc)})
    except RuntimeError as exc:
        startup_owns_physical_cleanup = physical_main_cleanup_required(bfm)
        if (
            startup_owns_physical_cleanup
            or getattr(state.protocols, "active_run", None) is not None
        ):
            await abort_started_main_attempt_safely(state, bfm, exc)
        elif phase7a1_attempt is not None:
            state.acquisition_purpose.finish_attempt(phase7a1_attempt["run_id"])
            state.attempt_registry.transition(
                phase7a1_attempt["run_dir"], "ABORTED", reason=str(exc)
            )
        return JSONResponse(status_code=400, content={"error": str(exc)})
    except Exception as exc:
        startup_owns_physical_cleanup = physical_main_cleanup_required(bfm)
        if (
            startup_owns_physical_cleanup
            or getattr(state.protocols, "active_run", None) is not None
        ):
            await abort_started_main_attempt_safely(state, bfm, exc)
        elif phase7a1_attempt is not None:
            state.acquisition_purpose.finish_attempt(phase7a1_attempt["run_id"])
            state.attempt_registry.transition(
                phase7a1_attempt["run_dir"], "ABORTED", reason=str(exc)
            )
        return JSONResponse(status_code=400, content={"error": str(exc)})

    startup_owns_physical_cleanup = physical_main_cleanup_required(bfm)
    conductor_owned = False
    # ``opened_run`` is the Run this call opened, read on the start's worker
    # thread before any Stop could be served. Between here and
    # ``protocol_conductor.start`` this call awaits (the record below, the
    # readiness evaluation off the loop), so an operator Stop can
    # finalise the Run in between (the conductor is not running yet, so the
    # stop route ends the Run directly).

    def _stopped_during_start() -> bool:
        # Identity, not presence: a different Run in its place is not this call's
        # Run either, and must never be driven by this call's plan.
        return (
            opened_run is not None
            and getattr(state.protocols, "active_run", None) is not opened_run
        )

    async def _refuse_stopped_during_start() -> JSONResponse:
        # Stopped while this call was awaiting: never hand the conductor a Run
        # that is already over.  This call still owns the physical side effects
        # of the Run it opened, so a physical SD session it opened is closed by
        # the same startup-abort path every other refusal here uses -- but only
        # while no other Run has taken its place (that Run, and any SD session
        # it opened, belong to whoever started it).
        message = (
            "The Run was stopped before it began: Stop was pressed while the "
            "start was still checking readiness. Nothing was collected."
        )
        if (
            getattr(state.protocols, "active_run", None) is None
            and physical_main_cleanup_required(bfm)
        ):
            await abort_started_main_attempt_safely(state, bfm, RuntimeError(message))
        return JSONResponse(
            status_code=409,
            content={
                "reason_code": "run_stopped_during_start",
                "error": message,
                "run_id": result.get("run_id"),
            },
        )

    if str(hypothesis_name) in EXPERIMENT1_PROTOCOL_IDS:
        # additive headset_preparation block on every Run record.
        await asyncio.to_thread(record_run_headset_preparation, state)
    try:
        plan = _build_execution_plan(
            protocol,
            run_id=result["run_id"],
            config=result.get("config") or config,
        )
        if payload.more_runs_follow:
            plan = dataclasses.replace(plan, more_runs_follow=True)
        # AUD15-05(b) fix (closed outright) require a passing canonical
        # full-readiness evaluation before the conductor is ever started --
        # see _require_full_readiness_before_collection's own docstring.
        # Checked here, before either auto_execute branch below, so neither
        # the operator-gated preflight path nor the direct
        # conductor.start path can reach Run collection without it.
        #
        # this now runs for EVERY selected_purpose, PIPELINE_TEST
        # ("Mock Run" UI rehearsal) included -- ProtocolConductor._run no
        # longer accepts a missing full_readiness_evidence at all, so this
        # site must always attach one. Only the frozen-Arm-manifest
        # requirement stays scoped to non-PIPELINE_TEST purposes, matching
        # the rehearsal/real-collection split already drew for Arm
        # itself (eeg/routes_arm.py: purpose="rehearsal" never touches the
        # Main lock or any MAIN_EXPERIMENT-eligibility machinery) --
        # requiring an operator to Arm first for a synthetic pipeline
        # smoke-test would still be a materially new operational
        # requirement this fix does not impose. The full-readiness
        # evaluation itself (connections/liveness/policy/link,
        # against whatever EEG/VR source -- typically emulators -- is
        # actually active) runs and must pass regardless of purpose.
        if payload.auto_execute and str(hypothesis_name) in EXPERIMENT1_PROTOCOL_IDS:
            # Event-loop safety (review) with a real headset gate 2 of
            # this evaluation is ``state.quest.vr_focus_status`` -- two ADB
            # commands plus any wait on the process-wide ``_ADB_LOCK`` -- so the
            # same read-only evaluation runs on a worker thread, as Run start's
            # own headset gate above (``headset_gate_reason``) and the pre-run
            # poll already do. Same call, same arguments, same result; the plan
            # and the conductor are still built and started on the loop below.
            readiness_ok, readiness_result = await asyncio.to_thread(
                _require_full_readiness_before_collection,
                state,
                bfm,
                hypothesis_name=hypothesis_name,
                run_id=result["run_id"],
                scientific_purpose=selected_purpose,
                require_arm_manifest=(selected_purpose or "").upper() != "PIPELINE_TEST",
            )
            if not readiness_ok:
                # A Stop that finalised the Run during the readiness hop is
                # checked first: the readiness refusal below would otherwise
                # take the finish_attempt path (no active Run any more) and
                # leave a physical SD session this call opened unclosed
                # (review).
                if _stopped_during_start():
                    return await _refuse_stopped_during_start()
                if (
                    physical_main_cleanup_required(bfm)
                    or getattr(state.protocols, "active_run", None) is not None
                ):
                    await abort_started_main_attempt_safely(
                        state, bfm, RuntimeError("full readiness not satisfied")
                    )
                elif phase7a1_attempt is not None:
                    state.acquisition_purpose.finish_attempt(phase7a1_attempt["run_id"])
                    state.attempt_registry.transition(
                        phase7a1_attempt["run_dir"],
                        "ABORTED",
                        reason="full readiness not satisfied before Run collection",
                    )
                return readiness_result
            # bind the plan's own admission_token to the token this
            # SAME call just generated (embedded in readiness_result's own
            # pair_binding above) -- never a value a caller could supply
            # independently. A stub/test double that returns evidence with
            # no pair_binding (e.g. ``{"passed": True}``) yields ``None``
            # here, which the conductor guard treats as unbound/refused.
            plan = dataclasses.replace(
                plan,
                full_readiness_evidence=readiness_result,
                admission_token=_admission_token_from_evidence(readiness_result),
            )
        if _stopped_during_start():
            return await _refuse_stopped_during_start()
        if payload.auto_execute and payload.operator_gated:
            _operator_flow(state).start_preflight(
                run_id=result["run_id"],
                hypothesis_name=hypothesis_name,
                plan=plan,
                protocol=protocol.to_dict(),
            )
            state.operator_gate.clear()
            state.protocols.record_manifest_event(
                "operator_preflight_gate_auto_execute",
                {
                    "message": "Master operational wrapper will perform automated sleep baselines and pre/post impedance.",
                    "run_id": result["run_id"],
                    "hypothesis_name": hypothesis_name,
                },
            )
            state.protocol_conductor.start(plan)
            conductor_owned = True
            startup_owns_physical_cleanup = False
        elif payload.auto_execute:
            state.protocol_conductor.start(plan)
            conductor_owned = True
            startup_owns_physical_cleanup = False
    except ProtocolOperatorFlowError as exc:
        if conductor_owned:  # pragma: no cover - ownership boundary guard
            raise
        try:
            state.operator_gate.clear()
        except Exception:
            logger.exception("Could not clear operator gate after Main startup failure")
        if (
            startup_owns_physical_cleanup
            or getattr(state.protocols, "active_run", None) is not None
        ):
            await abort_started_main_attempt_safely(state, bfm, exc)
        return JSONResponse(status_code=exc.status_code, content=exc.content)
    except Exception as exc:
        if conductor_owned:  # pragma: no cover - ownership boundary guard
            raise
        try:
            state.operator_gate.clear()
        except Exception:
            logger.exception("Could not clear operator gate after Main startup failure")
        if (
            startup_owns_physical_cleanup
            or getattr(state.protocols, "active_run", None) is not None
        ):
            await abort_started_main_attempt_safely(state, bfm, exc)
        return JSONResponse(status_code=400, content={"error": str(exc)})

    await ws_mgr.broadcast(
        json.dumps({"type": "protocol_status", "protocol": state.protocols.status()})
    )
    return {
        "status": "started",
        "conductor": state.protocol_conductor.status(),
        "operator_gate": state.operator_gate.status(),
        "link_stop": link_stop_result,
        "brightness": brightness_result,
        **result,
    }
