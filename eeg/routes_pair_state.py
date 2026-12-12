"""operator Pause/Continue/Restart HTTP routes.

`eeg/pair_state_machine.py`'s `PairStateMachine` and `eeg/protocols.py`'s
`ProtocolRunManager.continue_after_pair_stop`/`.restart_pair_state` were
wired into the live acquisition path, but that PR
explicitly left two things unbuilt and flagged them in its own "Known
limitations" section:

- "No HTTP route exposes `continue_after_pair_stop`/`restart_pair_state`
  to an operator yet... until one does, a stream loss leaves `start`
  refusing every subsequent Run... until either this is called some other
  way (e.g. a REPL/ops shell against the running process) or the backend is
  restarted."
- "Pre-check retry loop (up to 3 attempts) is not built... Wiring the
  actual retry-on-fail loop into the live acquisition path is real
  behavioural change to a production-critical control path and needs its
  own dispatch/review, not folded in here."

This module is that dispatch. It adds:

- `GET /api/protocols/pair-state` -- current pair state + stop context.
- `POST /api/protocols/pair-state/pause` -- operator Pause (mid-pair only).
- `POST /api/protocols/pair-state/continue` -- operator Continue: requires
  `ack_warning: true` ("no silent retry" -- refused otherwise, 400
  before anything else runs), then re-runs the automatic impedance
  pre-check up to `PRE_CHECK_MAX_ATTEMPTS` (3) times via
  `AppProtocolRuntime.run_preflight_impedance` before resuming into Run
  collection. The digest re-verification, and the hard-stop-on-mismatch
  semantics, are unchanged (`ProtocolRunManager.continue_after_pair_stop`).
- `POST /api/protocols/pair-state/restart` -- operator Restart: also gated
  on `ack_warning: true`, a single-step stand-in.5's full
  multi-step confirmation UX (not built here -- see "Deferred" below).

Deferred, explicitly, to keep this slice bounded and inside 's
owned paths (`CLAUDE.md` role table -- `static/` is the, not this
role's)

- The operator-facing warning **UI** (a confirm dialog/checkbox in
  `static/`, matching whatever warning-language pattern the operator panels
  already use) is not built here. This route enforces the warning
  server-side (`ack_warning` must be `true`) so a UI change is additive --
   wires a confirm control that POSTs `ack_warning: true` only
  after the operator has actually seen and dismissed the warning text.
-.5's full multi-step Restart confirmation is not built; the
  single `ack_warning` boolean here is a real gate (Restart is refused
  without it) but not the richer multi-step guard the design doc describes.

**Resolved, 18:40 Dublin (" --
confirmed", superseding the earlier framing):** Continue's impedance
pre-check now invokes the exact same acceptance decision
`eeg/protocol_execution.py`'s embedded pre-flight impedance call uses --
`ProtocolRunManager.evaluate_impedance_acceptance`
(`eeg/protocols.py`), the same function `record_impedance_baseline`
itself now calls -- for every `input_type`, not only `synthetic_fixture`.
There is no longer a resume-specific acceptance criterion and no more
`UnsupportedResumeInputType` refusal: every `input_type` goes through the
canonical gate (phantom-contact quality warnings and the impedance-method-
authority check for `watermelon_phantom`, no exclusions for `dummy_load`,
the numeric-ceiling policy for anything else). A passed resume check also
caches its measured summary (`ProtocolRunManager.
cache_resume_preflight_record`) so the pair's next `start` consumes it
as its own pre-flight record instead of running a second, unretried
hardware transaction -- see `eeg/protocol_execution.py`'s
`_run_automatic_impedance` and `eeg/protocols.py`'s
`consume_pending_preflight_record`.

**Second (at `03a14a8a`) -- both
BLOCKERs:**

- **:** which acceptance criteria apply on resume is no longer chosen by
  the request body alone -- `input_type`/`scientific_purpose` are verified
  against the pair's own recorded config
  (`ProtocolRunManager.recorded_pair_input_config`, read
  `self._manifest["config"]`, which survives both Stop and Pause) and a
  disagreeing supplied value is refused (409), never silently trusted; an
  omitted value is derived from that recorded config instead of falling
  back to the weakest (`synthetic_fixture`) default.
- **:** a Pause taken from Run collection or Post-check now routes
  Continue through a fresh Pre-check (full <=3-attempt readiness gate)
  instead of resuming straight back into the paused state with zero
  impedance probes run -- fixed at `PairStateMachine.continue_` itself
  (`eeg/pair_state_machine.py`), so every caller gets it; a Pause taken
  from Pre-check (or the one Immediate-pair-retry) is unaffected, since
  that state already IS the readiness gate.
- **:** a digest mismatch at resume now writes its own
  `digest_reverification_resume_mismatch` session-log entry before
  re-raising (`ProtocolRunManager._digest_reverify_for_pair_resume`)
  not only a passing reverification.
- **:** every discard path in `consume_pending_preflight_record`
  (expired, mismatched on any field) now writes a
  `pending_preflight_record_discarded` session-log entry naming why, so a
  fallback to a second, unretried `start`-time check is never silent
  `pause_pair_state` now clears the pending record too (previously only
  `restart_pair_state` did), so a Pause/Continue cycle cannot carry a
  stale passed pre-flight across the 600 s cache window.
- **:** resume refuses `human_or_other` unconditionally (matching the
  fresh-start conductor gate in `eeg/protocol_execution.py`) rather than
  only when `scientific_purpose == MAIN_EXPERIMENT`, which is what the
  canonical `evaluate_impedance_acceptance` alone gives it --
  `evaluate_impedance_acceptance` itself is unchanged (a QC-policy
  change there would need the operator, CLAUDE.md Sec 2 rule 2)
  only this resume-only route is made stricter to match.
"""

from __future__ import annotations

import asyncio
import json
import logging

from fastapi.responses import JSONResponse

from eeg.api_models import (
    PairStateContinuePayload,
    PairStatePausePayload,
    PairStateRestartPayload,
)
# eeg.acquisition's package __init__ must run to completion before
# eeg.contracts.digest_reverification (-> eeg.research_provenance) is
# imported below, or eeg.research_provenance's own
# `from eeg.acquisition.allocation_runtime import ...` re-enters a
# partially-initialized eeg.research_provenance via
# eeg.acquisition.attempts's `from eeg.research_provenance import
# RETRYABLE_DISPOSITIONS, ...` (a circular import that only resolves in
# this order). eeg/protocols.py avoids the same trap by importing an
# eeg.acquisition submodule first for the same reason -- see that module's
# import block.
import eeg.acquisition  # noqa: F401
from eeg.app_runtime.protocol_bridge import run_preflight_scan_with_completion
from eeg.acquisition.continue_readiness import evaluate_continue_readiness
from eeg.contracts.digest_reverification import DigestMismatchError
from eeg.pair_state_machine import PRE_CHECK_MAX_ATTEMPTS, PairState, PairStateMachineError
from eeg.phantom_impedance_policy import normalize_impedance_input_type
from eeg.routes_pre_run import build_readiness_checks

logger = logging.getLogger("eeg-vr-emi")

_PRECHECK_PROBE_RUN_ID = "pair-state-continue-precheck-probe"


def register_pair_state_routes(app, state, bfm, ws_mgr) -> None:
    """Registers Pause/Continue/Restart routes for the pair state machine."""

    # Item 3 (.1, "one door, real brake") the same readiness
    # check callables the pre-run panel uses, built once here so every
    # Continue attempt re-derives them fresh (see
    # eeg.acquisition.continue_readiness's module docstring for why this
    # must never be cached/reused across attempts).
    readiness_checks = build_readiness_checks(state, bfm)

    async def _broadcast_pair_state() -> None:
        await ws_mgr.broadcast(
            json.dumps({"type": "pair_state", "pair_state": _pair_state_snapshot()})
        )

    def _pair_state_snapshot() -> dict:
        machine = state.protocols.pair_state_machine
        return {
            "state": machine.state.value,
            "invalid": machine.invalid,
            "precheck_attempts": machine.precheck_attempts,
            "stop_context": machine.stop_context.to_dict() if machine.stop_context else None,
        }

    @app.get("/api/protocols/pair-state")
    async def get_pair_state():
        """Current pair state machine state, for the operator panel."""

        return _pair_state_snapshot()

    @app.post("/api/protocols/pair-state/pause")
    async def pause_pair_state(payload: PairStatePausePayload | None = None):
        """Operator Pause. Rejected (409) from Stopped/Paused/Pair-complete --
        those states resolve only through Continue or Restart."""

        try:
            result = state.protocols.pause_pair_state()
        except PairStateMachineError as exc:
            return JSONResponse(status_code=409, content={"error": str(exc)})
        await _broadcast_pair_state()
        return result

    @app.post("/api/protocols/pair-state/continue")
    async def continue_pair_state(payload: PairStateContinuePayload):
        """Operator Continue: warning ack, then <=3 impedance
        pre-check attempts, then digest re-verification-gated resume.

        Ordering note: the pre-check probe below runs *after* the ack gate
        but the digest re-verification itself (inside
        `PairStateMachine.continue_`, called
        `continue_with_precheck`) runs *before* any probe attempt --
        see `PairStateMachine.continue_with_precheck`'s own docstring.
        A digest mismatch is therefore still a hard stop no probe attempt
        can paper over.
        """

        return await run_pair_state_continue(
            state, bfm, payload, readiness_checks, broadcast=_broadcast_pair_state
        )

    @app.post("/api/protocols/pair-state/restart")
    async def restart_pair_state(payload: PairStateRestartPayload):
        """Operator Restart: guarded whole-session reset. See module
        docstring -- `ack_warning` is a single-step stand-in.5's full multi-step confirmation guard, not that guard itself."""

        if not payload.ack_warning:
            return JSONResponse(
                status_code=400,
                content={
                    "error": (
                        "Restart requires an explicit operator "
                        "acknowledgement (ack_warning=true) -- restarting "
                        "discards the failed pair's resume path."
                    )
                },
            )
        try:
            result = state.protocols.restart_pair_state()
        except PairStateMachineError as exc:
            return JSONResponse(status_code=409, content={"error": str(exc)})
        await _broadcast_pair_state()
        return result



async def run_pair_state_continue(state, bfm, payload, readiness_checks, broadcast=None):
    """The body of ``POST /api/protocols/pair-state/continue``, callable
    without HTTP so the one-press campaign's single Resume
    (``eeg.routes_campaign``) goes through exactly this door -- same
    acknowledgement gate, same recorded-config checks, same digest
    re-verification and readiness/probe attempts. Returns the result dict on
    success or the route's own ``JSONResponse`` refusal, unchanged."""

    if not payload.ack_warning:
        return JSONResponse(
            status_code=400,
            content={
                "error": (
                    "Continue requires an explicit operator "
                    "acknowledgement (ack_warning=true) -- this is never "
                    "a silent retry. The prior Stopped pair's stop "
                    "reason is available at GET /api/protocols/pair-state."
                )
            },
        )

    machine = state.protocols.pair_state_machine
    if machine.state.value not in ("stopped", "paused"):
        return JSONResponse(
            status_code=409,
            content={
                "error": (
                    f"Continue is only valid from Stopped or Paused, not "
                    f"{machine.state.value}"
                ),
            },
        )

    # the resume acceptance criteria are the
    # pair's own recorded declaration, not whatever the request body
    # says -- an omitted field is *derived* from the recorded config,
    # a *supplied* field that disagrees with it is refused outright,
    # never silently trusted. Only when nothing was ever recorded (no
    # run has populated the manifest for this pair) does an omitted
    # field fall back to the historical `synthetic_fixture`/"" default.
    recorded_input_type, recorded_purpose = state.protocols.recorded_pair_input_config()
    if (
        payload.input_type is not None
        and recorded_input_type is not None
        and normalize_impedance_input_type(payload.input_type)
        != normalize_impedance_input_type(recorded_input_type)
    ):
        return JSONResponse(
            status_code=409,
            content={
                "error": (
                    "input_type does not match this pair's recorded "
                    f"configuration ({recorded_input_type!r}) -- Continue "
                    "cannot resume a pair under a different declared "
                    "input_type than the one it was stopped/paused under."
                ),
            },
        )
    if (
        payload.scientific_purpose is not None
        and recorded_purpose is not None
        and payload.scientific_purpose.upper() != recorded_purpose.upper()
    ):
        return JSONResponse(
            status_code=409,
            content={
                "error": (
                    "scientific_purpose does not match this pair's "
                    f"recorded configuration ({recorded_purpose!r})."
                ),
            },
        )
    effective_input_type = (
        payload.input_type if payload.input_type is not None
        else (recorded_input_type or "synthetic_fixture")
    )
    effective_scientific_purpose = (
        payload.scientific_purpose if payload.scientific_purpose is not None
        else (recorded_purpose or "")
    )

    # human_or_other is refused unconditionally
    # on resume, matching `eeg/protocol_execution.py`'s fresh-start
    # conductor gate (`_run_automatic_impedance`), which has always
    # excluded it unconditionally regardless of scientific_purpose.
    # `evaluate_impedance_acceptance` itself only excludes it when
    # scientific_purpose == MAIN_EXPERIMENT -- that function is
    # NOT changed here (a QC-policy change would need the human
    # researcher, CLAUDE.md Sec 2 rule 2); only this resume-only route
    # is made to match the fresh-start gate's own stricter behaviour.
    if normalize_impedance_input_type(effective_input_type) == "human_or_other":
        return JSONResponse(
            status_code=409,
            content={
                "error": (
                    "Human or other input is unsupported for formal "
                    "Experiment 1 collection -- Continue refuses this "
                    "resume outright, matching the fresh-start gate's "
                    "unconditional exclusion."
                ),
            },
        )

    attempts_log: list[dict] = []

    try:
        result = await _continue_then_run_precheck_attempts(
            state, bfm, attempts_log,
            hypothesis_name=payload.hypothesis_name,
            input_type=effective_input_type,
            scientific_purpose=effective_scientific_purpose,
            readiness_checks=readiness_checks,
        )
    except DigestMismatchError as exc:
        return JSONResponse(
            status_code=409,
            content={
                "error": "The recorded files no longer match their checksums at resume -- session invalidated",
                "reason": str(exc),
            },
        )
    except PairStateMachineError as exc:
        return JSONResponse(status_code=409, content={"error": str(exc)})
    except RuntimeError as exc:
        # Board not streaming / impedance already running -- surfaced as
        # a 409 rather than a bare 500, same shape as the existing
        # impedance routes' own error handling.
        return JSONResponse(status_code=409, content={"error": str(exc)})
    result = {**result, "precheck_probe_log": attempts_log}
    if broadcast is not None:
        await broadcast()
    return result


async def continue_after_pair_stop_reading_off_the_loop(state) -> dict:
    """pm622: the resume re-verification (D-19, full) reads every accepted raw file from disk. That read runs on
    a worker (``resume_reverification_outcome``, with its own recorded re-read after a read error); its outcome
    IS the decision: ``continue_after_pair_stop`` consumes it on the loop, logging the result with its retry
    evidence or re-raising its exception inside the state machine (``invalid`` latch, mismatch entry), before
    any state change and without reading the files a second time."""

    protocols = state.protocols
    read = getattr(protocols, "resume_reverification_outcome", None)
    if read is None:
        return protocols.continue_after_pair_stop()
    outcome = await asyncio.to_thread(read)
    return protocols.continue_after_pair_stop(reverification_outcome=outcome)


async def _continue_then_run_precheck_attempts(
    state, bfm, attempts_log, *, hypothesis_name: str, input_type: str,
    scientific_purpose: str = "", readiness_checks: dict,
) -> dict:
    """digest re-verification first (via the plain, already-tested
    `continue_after_pair_stop`, no `precheck_fn`), *then* up to
    `PRE_CHECK_MAX_ATTEMPTS` real, awaited full-readiness + impedance-probe
    attempts, each recorded one at a time via
    `PairStateMachine.precheck_attempt`.

    Item 3 (.1, "one door, real brake", CON/CON)
    each of the up to `PRE_CHECK_MAX_ATTEMPTS` attempts is now a *full*
    readiness pass, not an impedance-only probe. Per attempt:

    1. `eeg.acquisition.continue_readiness.evaluate_continue_readiness`
       runs first -- the same connections/device-liveness/policy/link/
       protocol-readiness checks the pre-run panel uses. This is what
       closes CON: a disconnected VR device (or any other pre-run gate
       failure) now fails the attempt before any impedance hardware
       transaction runs, with durable evidence recorded either way.
    2. Only if readiness passes does the attempt spend a real impedance
       probe, exactly as before.
    3. A transient exception from the probe itself (board briefly
       unavailable, mid-transaction fault) is now caught here and recorded
       as a *failed attempt* with a plain-English reason -- it no longer
       propagates out of this function and strands the machine in Pre-check
       with nothing recorded (CON's reproduction). `precheck_attempt`
       is always called for a probe attempt that started, whether it
       passed, failed acceptance, or raised, so counting/cancellation of the
       attempt budget stays atomic with the state machine's own bookkeeping
       -- there is no path where an attempt is spent without
       `machine.precheck_attempts` reflecting it, and no path where the
       machine is left outside {Pre-check, Immediate-pair-retry, Run
       collection, Stopped} (the four states `precheck_attempt` can leave
       it).

    This ordering -- reverify before any probe -- means a digest mismatch
    never wastes a hardware impedance attempt, and matches
    `continue_with_precheck`'s own ordering (used by callers that can
    supply a synchronous `precheck_fn`); this route uses `precheck_attempt`
    instead only because its probe is async and must be awaited between
    attempts, not because the policy differs.

     fixes:

    - The probe loop is bounded by the attempt budget *remaining*
      (`PRE_CHECK_MAX_ATTEMPTS - machine.precheck_attempts`), not a fresh
      ``range(1, PRE_CHECK_MAX_ATTEMPTS + 1)`` -- a Paused resume carrying
      spent attempts over (`PairStateMachine.continue_` does not reset
      `precheck_attempts` on that path) previously ran too many probes and
      then called `precheck_attempt` again after the machine had already
      transitioned to Stopped, raising `PairStateMachineError` from the
      wrong state. The loop now also breaks the moment
      the machine leaves the Pre-check states, whether by passing (->
      Run collection) or by exhausting the budget (-> Stopped).
    - The per-attempt session-log write now happens in a ``finally``, so it
      is written even when the loop raises out of a `PairStateMachineError`
      or any other exception -- previously nothing was durably recorded on
      that path ("SESSION LOG EXISTS: False").

      (resolving) every attempt's
    pass/fail is now decided by `ProtocolRunManager.
    evaluate_impedance_acceptance` -- the SAME acceptance decision
    `eeg/protocol_execution.py`'s embedded pre-flight gate and
    `record_impedance_baseline` use, for every `input_type`, not a
    numeric-ceiling-only reimplementation restricted to
    `synthetic_fixture`. A passed attempt also caches its measured summary
    (`ProtocolRunManager.cache_resume_preflight_record`) so the pair's
    next `start` consumes it instead of running a second, unretried
    hardware transaction.

    Superseded by the unified 25-scan boundary-contact schedule for
    the campaign/live collection flow -- see
    ``eeg/protocol_execution/boundary_contact.py``
    (/note on). This producer and the cache it fills are
    still consulted; they are just no longer the primary path.
    """

    pre_result = await continue_after_pair_stop_reading_off_the_loop(state)  # digest reverify; no precheck_fn
    machine = state.protocols.pair_state_machine
    if pre_result.get("pair_state") != "pre_check":
        # Defensive: continue_after_pair_stop without precheck_fn only
        # ever returns "pre_check" on success (or raises). Surfaced as-is.
        return pre_result

    result_state = machine.state.value
    remaining = max(PRE_CHECK_MAX_ATTEMPTS - machine.precheck_attempts, 0)
    try:
        for _ in range(remaining):
            attempt_number = machine.precheck_attempts + 1

            # Event-loop safety (review) gate 2 is
            # ``state.quest.vr_focus_status`` (ADB with a real headset), so
            # the same read-only evaluation runs on a worker thread; the
            # attempt bookkeeping below stays on the loop, in the same order.
            readiness = await asyncio.to_thread(
                evaluate_continue_readiness,
                connections_check=readiness_checks["connections"],
                liveness_check=readiness_checks["device_liveness"],
                policy_check=readiness_checks["policy"],
                # Gate 6 (MainExperimentAuthority) deliberately omitted --
                #  (round #2) it is
                # a Main-collection authorization gate, not pair-level
                # readiness, and can never pass while Main is unauthorised
                # (CLAUDE.md §2 rule 4). See
                # eeg.acquisition.continue_readiness's module docstring.
                link_readiness_check=readiness_checks.get("link_readiness"),
                pair_binding={
                    "hypothesis_name": hypothesis_name,
                    "input_type": input_type,
                    "scientific_purpose": scientific_purpose,
                    "attempt": attempt_number,
                },
            )
            if not readiness["passed"]:
                # CON: fail the attempt before spending an impedance
                # hardware transaction -- a disconnected VR device (or any
                # other pre-run gate failure) never reaches Run collection
                # via Continue just because the impedance probe alone would
                # have passed.
                attempts_log.append(
                    {
                        "attempt": attempt_number,
                        "passed": False,
                        "stage": "full_readiness",
                        "reasons": list(readiness["reasons"]),
                        "readiness_evidence": readiness["evidence"],
                    }
                )
                new_state = machine.precheck_attempt(False)
                result_state = new_state.value
                if new_state not in (PairState.PRE_CHECK, PairState.IMMEDIATE_PAIR_RETRY):
                    break
                continue

            try:
                summary = await _run_precheck_probe_async(state, bfm, hypothesis_name)
            except Exception as exc:
                # CON: a transient probe exception (board briefly
                # unavailable, mid-transaction fault) is a failed attempt
                # with a recorded reason, not a strand -- precheck_attempt
                # still runs, so the budget and state transition stay
                # atomic with every other attempt outcome.
                attempts_log.append(
                    {
                        "attempt": attempt_number,
                        "passed": False,
                        "stage": "impedance_probe",
                        "reasons": [f"probe raised {type(exc).__name__}: {exc}"],
                    }
                )
                new_state = machine.precheck_attempt(False)
                result_state = new_state.value
                if new_state not in (PairState.PRE_CHECK, PairState.IMMEDIATE_PAIR_RETRY):
                    break
                continue

            acceptance = state.protocols.evaluate_impedance_acceptance(
                "pre",
                summary,
                input_type=input_type,
                scientific_purpose=scientific_purpose,
            )
            exclusion_reasons = acceptance["exclusion_reasons"]
            passed = not exclusion_reasons
            attempts_log.append(
                {
                    "attempt": attempt_number,
                    "passed": passed,
                    "stage": "impedance_probe",
                    "exclusion_reasons": list(exclusion_reasons),
                    # durable per-attempt evidence
                    # generalised beyond the
                    # synthetic-fixture-only numeric ceiling to whatever the
                    # canonical acceptance decision produced for this
                    # input_type (phantom quality warnings and method
                    # authority included).
                    "channels": summary.get("channels") if isinstance(summary, dict) else None,
                    "quality_warnings": acceptance["quality_warnings"],
                    "warning_cutoff_kohm": acceptance["warning_cutoff_kohm"],
                    "impedance_policy_status": acceptance["impedance_policy_status"],
                    "measurement_method": acceptance["measurement_method"],
                    "readiness_evidence": readiness["evidence"],
                }
            )
            if passed:
                state.protocols.cache_resume_preflight_record(
                    phase="pre",
                    summary=summary,
                    input_type=input_type,
                    scientific_purpose=scientific_purpose,
                    hypothesis_name=hypothesis_name,
                )
            new_state = machine.precheck_attempt(passed)
            result_state = new_state.value
            if new_state not in (PairState.PRE_CHECK, PairState.IMMEDIATE_PAIR_RETRY):
                break
    finally:
        # always durable, including the 409
        # (budget-exhausted / wrong-state) path -- not only the success path.
        state.protocols._pair_state_session_log(
            "pair_state_continue_precheck",
            {
                "result_state": result_state,
                "precheck_attempts": machine.precheck_attempts,
                "hypothesis_name": hypothesis_name,
                "input_type": input_type,
                "scientific_purpose": scientific_purpose,
                "attempts": list(attempts_log),
            },
        )
    return {"pair_state": result_state, "precheck_attempts": machine.precheck_attempts}


async def _run_precheck_probe_async(state, bfm, hypothesis_name: str) -> dict:
    if not bfm.is_streaming or bfm.board is None:
        raise RuntimeError("Board not streaming -- cannot run the Continue impedance pre-check")
    # the real hypothesis being resumed, not a
    # fixed placeholder -- run_id stays the route's own probe identifier
    # (this is a pre-check probe, not the Run itself, and no Run exists
    # yet at Continue-time).
    return await run_preflight_scan_with_completion(
        state.protocol_runtime, bfm, _PRECHECK_PROBE_RUN_ID, hypothesis_name
    )


__all__ = ["register_pair_state_routes", "run_pair_state_continue"]
