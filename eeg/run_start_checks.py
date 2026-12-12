"""The pre-run checks at each Run's start (run-check redesign B, phase 5).

The B: "removing arm, and integrating its tests
into pre-run" -- every check Arm made runs in each Run's own pre-run phase,
as modules (``eeg/run_checks/checks/``) in one registry, run by one
controller. This module is the one call site: ``start_protocol_use_case``
(the door every Experiment-1 Run start passes) calls
:func:`run_start_refusal` for a technical-validation or Main Run, after the
door's own cheap refusals and before the protocol is loaded, the attempt is
reserved or anything is sent to the board -- for the checks this pass runs.
The four Continue-readiness checks the door decides inline (below) are not
part of this pass: they run later, after the board's Run-start window, and
only for an ``auto_execute`` start (review; an open item, not moved).

What it does not repeat: the checks the same door already decides inline for
every Run (:data:`DECIDED_INLINE_AT_THE_DOOR`: Continue readiness's
connections, device liveness, policy and link readiness, and the
signature). They are listed as not run, never run twice.

Rehearsal (``PIPELINE_TEST``, the Mock Run and the in-process synthetic
harness) is out of scope, as it was for Arm's requirement at Run start
(``require_arm_manifest`` is ``False`` for it).

Phase 6: the door hands this Run start's record to the Run (run config
``pre_run_checks``), and ``ProtocolRunManager`` stamps it top-level in the
Run's manifest. The last pass is also kept on ``state.last_pre_run_checks``
(diagnostics only). What Arm froze (settle boundary, identities, fingerprints,
signature id) stays frozen once per session -- when a campaign Start or a
Resume makes it -- as keeps a paused campaign's signed protocol.

Campaign Start (:func:`ensure_pre_run_session`) with no frozen session for
the campaign's purpose, the Start runs the same Arm attempt the Arm route
runs (``eeg.routes_arm.attempt_arm``) itself, so there is no operator Arm
step. A session already frozen is left as it is when it still fits; phase 7
step (b) (no "Un-arm and reset" any more) with no campaign paused or running
the Start first drops a frozen session made for another purpose, configuration
or signature (:func:`release_stale_pre_run_session`). The Start decides this
under the Arm lock (review) and passes the Arm route's own guards
first (``eeg.routes_arm.arm_preamble_refusal``).

Occasions (review) this per-Run pass presents only ``FIRST_RUN``
(allocation slot 1) and ``EVERY_RUN`` (every other slot); it never presents
``RESUME``. A Resume (and a campaign Start that makes the session) runs the
full Arm attempt instead, which includes Arm step 7 (``eeg_preflight``, all
five parts). This pass runs the ``eeg_preflight`` check at every Run with the
two parts keeps (samples arriving, no stream loss latched); the old
``EEG_PREFLIGHT_EVERY_RUN`` toggle is removed.
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from typing import Any

from eeg.run_checks.contract import Scope
from eeg.run_checks.controller import LiveChecksRecord, RunStartController

logger = logging.getLogger(__name__)

#: Acquisition purposes whose Run start runs the pre-run checks.
PRE_RUN_CHECK_PURPOSES: frozenset[str] = frozenset({"TECHNICAL_VALIDATION", "MAIN_EXPERIMENT"})

#: Checks the Run-start door already decides inline for every Run.
DECIDED_INLINE_AT_THE_DOOR: tuple[str, ...] = (
    "connections",
    "device_liveness",
    "policy_approvals",
    "link_readiness",
    "protocol_signature",
)

#: Audit B row m5 (pm144): the check the board itself enforces at every Run start (its
#: run-start ``?`` register readback, ``eeg.board.RUN_START_ENFORCED_READBACK_NAME``). The live
#: pass skips it (it needs a stopped stream); it runs at the board's own Run start instead.
ENFORCED_BY_THE_BOARD_AT_RUN_START: tuple[str, ...] = ("register_readback",)


def _split_not_run(record: LiveChecksRecord) -> tuple[list[str], list[dict]]:
    """``(not_run, run_elsewhere)``: a check skipped by the live pass is listed as not run only
    when nothing else ran it. The door's inline checks are decided for every Run; the board's
    readback runs only when the Run start goes ahead (not after a refusal)."""

    not_run: list[str] = []
    elsewhere: list[dict] = []
    for name in record.not_run:
        if name in DECIDED_INLINE_AT_THE_DOOR:
            elsewhere.append({"name": name, "where": "run_start_door"})
        elif name in ENFORCED_BY_THE_BOARD_AT_RUN_START and record.stopped_by is None:
            elsewhere.append({"name": name, "where": "board_run_start"})
        else:
            not_run.append(name)
    return not_run, elsewhere


#: ``reason_code`` of a Run start refused by a pre-run check.
PRE_RUN_CHECK_REFUSED_REASON_CODE = "pre_run_check_refused"

#: ``reason_code`` of a campaign Start whose own pre-run checks did not pass.
PRE_RUN_CHECKS_FAILED_REASON_CODE = "pre_run_checks_failed"

#: Campaign-Start purposes (pre-run vocabulary) that make the session themselves.
SESSION_PURPOSES: frozenset[str] = frozenset({"hardware_system_test", "main"})

#: Text of a Start refused because the Arm lock was not held (a defect guard:
#: the Start route always takes it first; review).
ARM_LOCK_NOT_HELD_TEXT = (
    "The pre-run checks were not run: another pre-run action may be in progress. "
    "Nothing was started -- press Start again."
)


def default_controller() -> RunStartController:
    return RunStartController()


def occasion_for(run_index: int | None) -> Scope:
    """Allocation slot 1 is ``FIRST_RUN``; every other slot (and no slot) is
    ``EVERY_RUN``. ``RESUME`` is never returned: a Resume runs the full Arm
    attempt itself (see the module docstring, review)."""

    return Scope.FIRST_RUN if run_index is not None and int(run_index) == 1 else Scope.EVERY_RUN


def _outcome_dict(outcome) -> dict:
    result = outcome.result
    return {
        "name": outcome.name,
        "passed": result.passed,
        "on_fail": outcome.on_fail.value,
        "message": result.message,
        "action": result.operator_action,
        "reason_code": result.reason_code,
        "raised": outcome.raised,
        "evidence": _jsonable(dict(result.evidence or {})),
    }


def _jsonable(value: Any) -> Any:
    """Evidence as plain JSON (it goes into a 409 body and a run record)."""

    return json.loads(json.dumps(value, default=str))


def record_to_dict(record: LiveChecksRecord, *, purpose: str, occasion: Scope, run_index: int | None) -> dict:
    """The durable form of one pass (the run manifest's ``pre_run_checks``)."""

    return {
        "schema": "pre_run_checks.v1",
        "checked_at_utc": datetime.now(timezone.utc).isoformat(),
        "purpose": purpose,
        "occasion": occasion.name,
        "run_index": run_index,
        "passed": record.passed,
        "outcomes": [_outcome_dict(o) for o in record.outcomes],
        "stopped_by": record.stopped_by.name if record.stopped_by is not None else None,
        "advisories": [o.name for o in record.advisories],
        "not_run": _split_not_run(record)[0],
        "run_elsewhere": _split_not_run(record)[1],
        "decided_inline": list(DECIDED_INLINE_AT_THE_DOOR),
    }


def refusal_body(record_dict: dict) -> dict | None:
    """The 409 body of a refused Run start, or ``None`` when the pass passed.
    ``error`` is the refusing check's own text, unchanged."""

    name = record_dict.get("stopped_by")
    if name is None:
        return None
    outcome = next(o for o in record_dict["outcomes"] if o["name"] == name)
    body = {
        "error": outcome["message"],
        "reason_code": PRE_RUN_CHECK_REFUSED_REASON_CODE,
        "run_check": name,
        "run_check_reason_code": outcome["reason_code"],
        "pre_run_checks": record_dict,
    }
    if outcome.get("action"):
        body["action"] = outcome["action"]
    return body


def run_pre_run_checks(state, bfm, *, purpose: str, run_index: int | None) -> dict:
    """Run the live pass for one Run start and keep its record on ``state``.
    The occasion is :func:`occasion_for` (``FIRST_RUN`` at slot 1, else
    ``EVERY_RUN``; never ``RESUME``). Blocking (board/headset reads): call it
    off the event loop."""

    controller = default_controller()
    occasion = occasion_for(run_index)
    ctx = controller.build_context(
        state=state, bfm=bfm, purpose=purpose, occasion=occasion,
        run_index=int(run_index or 0), is_resume=False, campaign_id=None,
    )
    record = controller.run_live_checks(ctx, skip=DECIDED_INLINE_AT_THE_DOOR)
    record_dict = record_to_dict(record, purpose=ctx.purpose, occasion=occasion, run_index=run_index)
    try:
        state.last_pre_run_checks = record_dict
    except AttributeError:  # a read-only state double
        pass
    if not record.passed:
        logger.warning("Run start refused by pre-run check %r", record_dict["stopped_by"])
    return record_dict


def run_start_refusal(
    state, bfm, *, purpose: str | None, run_index: int | None, record_out: dict | None = None,
) -> dict | None:
    """The 409 body when a pre-run check refuses this Run start, else ``None``
    (also ``None`` for a purpose out of scope).

    Phase 6: ``record_out`` (a dict the caller owns) receives this Run start's
    own record under ``"record"``, for the Run's manifest -- never a record an
    earlier Run left on ``state``. Nothing is put there for a purpose out of
    scope."""

    if str(purpose or "").upper() not in PRE_RUN_CHECK_PURPOSES:
        return None
    record = run_pre_run_checks(state, bfm, purpose=str(purpose).upper(), run_index=run_index)
    if record_out is not None:
        record_out["record"] = record
    return refusal_body(record)


def _first_failed_message(body: dict) -> str:
    for attempt in reversed(body.get("attempts") or []):
        for step in attempt.get("steps") or []:
            if not step.get("passed"):
                return str(step.get("message") or "")
    return str(body.get("error") or "The pre-run checks did not pass.")


def needs_pre_run_session(state, purpose: str) -> bool:
    """True when a campaign Start for ``purpose`` will make the session
    itself (no session frozen yet). Cheap; safe on the event loop. The
    answer is current only while the Arm lock is held (a Restart or a
    Resume's ``clear_for_restart`` changes it under that lock) the Start
    reads it under the lock (review)."""

    store = getattr(state, "arm_manifest_store", None)
    return purpose in SESSION_PURPOSES and store is not None and store.current() is None


def _live_config_fingerprint() -> str | None:
    """The live ``config/study_config.yaml`` fingerprint, or ``None`` when it
    cannot be read (the Start's own configuration refusal decides that)."""

    from eeg import study_config

    try:
        return study_config.fingerprint() or None
    except Exception:  # noqa: BLE001 -- not known is not "different"
        return None


def _live_signature_id(state) -> str | None:
    """The id of the protocol signature current right now, or ``None``."""

    from eeg import routes_arm

    try:
        return routes_arm._signed_protocol(state, routes_arm.live_current_signature(state)).get("signature_id")
    except Exception:  # noqa: BLE001 -- not known is not "different"
        return None


def _campaign_or_run_active(state) -> bool:
    """A campaign paused or running, or a plain Run recording outside a campaign
    (review) the release then changes nothing."""

    rearm = getattr(state, "campaign_rearm", None)
    paused = getattr(rearm, "paused_purpose", None)
    running = getattr(rearm, "running_refusal", None)
    if (callable(paused) and paused() is not None) or (callable(running) and running() is not None):
        return True
    return getattr(getattr(state, "protocols", None), "active_run", None) is not None


def _clear_disagreeing_purpose(state, purpose: str) -> str | None:
    """review: clear a selected acquisition purpose that disagrees with
    the one this Start's session maps to (a Mock Run leaves PIPELINE_TEST and
    nothing else clears it; every Run of the campaign would then be refused
    ``acquisition_purpose_disagrees_with_arm``). A selected Main purpose is never
    touched (Main's own gates own it, as in ``apply_frozen_purpose``); an active
    attempt refuses the clear and the Run start says so. Returns the plain reason
    when cleared, else ``None``."""

    from eeg.contracts.purpose import AcquisitionPurpose
    from eeg.run_start_purpose import FROZEN_TO_ACQUISITION

    controller = getattr(state, "acquisition_purpose", None)
    status_fn = getattr(controller, "status", None)
    if not callable(status_fn):
        return None
    try:
        selected = (status_fn() or {}).get("purpose")
    except Exception:  # noqa: BLE001 -- unreadable: leave it to the Run start's own check
        return None
    wanted = FROZEN_TO_ACQUISITION.get(purpose)
    if selected is None or wanted is None or selected == wanted.value:
        return None
    if selected == AcquisitionPurpose.MAIN_EXPERIMENT.value:
        return None
    try:
        controller.clear()
    except (AttributeError, RuntimeError):
        return None
    return (f"The acquisition purpose left over from an earlier Run ({selected}) was cleared; "
            f"this Start sets {wanted.value}.")


def release_stale_pre_run_session(state, purpose: str) -> str | None:
    """Drop a frozen session a campaign Start can no longer use (phase 7 step (b)).

    With no "Un-arm and reset" on the page, a session frozen for an earlier
    campaign would otherwise stay frozen until the server restarts. A campaign
    Start for ``purpose``, with no campaign paused or running and no Run
    recording (review), drops the frozen session when its purpose, its
    configuration fingerprint or its signature id differs from the live one (a
    value that cannot be read live is not "different"); the Start then makes a
    fresh session as for no session (:func:`ensure_pre_run_session`). A session
    that fits is kept; a paused campaign keeps its session (it continues only
    through Resume). A dropped session also clears the acquisition purpose
    it left (as Restart did). With or without a frozen session, a selected
    acquisition purpose that disagrees with this Start's purpose (a Mock Run's
    PIPELINE_TEST, review) is cleared; a selected Main purpose is never
    touched. No data, pair state, headset setting or attempt record is touched.
    Returns the plain reason when something was dropped or cleared, else
    ``None``. Call it holding the Arm lock, off the event loop (the live
    signature read builds the signing content)."""

    if purpose not in SESSION_PURPOSES:
        return None
    if _campaign_or_run_active(state):
        return None
    store = getattr(state, "arm_manifest_store", None)
    manifest = store.current() if store is not None else None
    reasons = []
    if manifest is not None:
        frozen_purpose = (getattr(manifest, "configuration", None) or {}).get("purpose")
        if frozen_purpose != purpose:
            reasons.append(f"it was made for purpose {frozen_purpose!r}, not {purpose!r}")
        live_config = _live_config_fingerprint()
        if live_config is not None and getattr(manifest, "config_fingerprint", None) != live_config:
            reasons.append("the study configuration has changed since it was made")
        live_signature = _live_signature_id(state)
        if live_signature is not None and getattr(manifest, "signature_id", None) != live_signature:
            reasons.append("the protocol signature has changed since it was made")
    if reasons:
        store.clear_for_restart()
        # As the removed "Un-arm and reset" did: clear the acquisition purpose
        # the earlier session left, so the next session sets its own. An active
        # attempt refuses; the purpose then stays and the Run start says so.
        try:
            getattr(state, "acquisition_purpose").clear()
        except (AttributeError, RuntimeError):
            pass
        reason = "The earlier pre-run checks session was replaced: " + "; ".join(reasons) + "."
    else:
        reason = _clear_disagreeing_purpose(state, purpose)
        if reason is None:
            return None
    logger.info("Campaign Start for %s: %s", purpose, reason)
    return reason


def ensure_pre_run_session(state, bfm, purpose: str) -> dict | None:
    """Campaign Start makes the session itself (phase 5: no operator Arm).

    With no frozen session, runs ``eeg.routes_arm.attempt_arm`` for
    ``purpose`` (one full attempt; the attempt budget is refilled first, as a
    Re-arm of a paused campaign does, so a Start is never refused for earlier
    failed attempts). Returns ``None`` when a session is frozen (already, or
    now), else the 409 body: the first failed check's text, reason code
    :data:`PRE_RUN_CHECKS_FAILED_REASON_CODE`, the Arm body under
    ``pre_run_checks``. Blocking: call it off the event loop, holding the Arm
    lock.

    review: when the state has an Arm lock and it is not held, no
    attempt is made and nothing is reset (a refusal with
    :data:`ARM_LOCK_NOT_HELD_TEXT`) ``attempt_arm`` and ``budget.reset``
    never run outside the lock that keeps a Restart or another Arm out."""

    if not needs_pre_run_session(state, purpose):
        return None
    lock = getattr(state, "arm_lock", None)
    if lock is not None and not lock.locked():
        logger.error("Campaign Start reached its Arm attempt without the Arm lock; refused")
        return {
            "error": ARM_LOCK_NOT_HELD_TEXT,
            "reason_code": PRE_RUN_CHECKS_FAILED_REASON_CODE,
            "pre_run_checks": {},
        }
    store = state.arm_manifest_store
    from eeg.api_models import ArmSequencePayload
    from eeg.routes_arm import attempt_arm

    budget = getattr(state, "arm_attempt_budget", None)
    if budget is not None:
        budget.reset()
    status, body = attempt_arm(state, bfm, ArmSequencePayload(purpose=purpose))
    if status == 200 and store.current() is not None:
        return None
    return {
        "error": _first_failed_message(body),
        "reason_code": PRE_RUN_CHECKS_FAILED_REASON_CODE,
        "pre_run_checks": body,
    }


__all__ = [
    "ARM_LOCK_NOT_HELD_TEXT",
    "DECIDED_INLINE_AT_THE_DOOR",
    "PRE_RUN_CHECK_PURPOSES",
    "PRE_RUN_CHECK_REFUSED_REASON_CODE",
    "PRE_RUN_CHECKS_FAILED_REASON_CODE",
    "default_controller",
    "ensure_pre_run_session",
    "needs_pre_run_session",
    "occasion_for",
    "release_stale_pre_run_session",
    "record_to_dict",
    "refusal_body",
    "run_pre_run_checks",
    "run_start_refusal",
]
