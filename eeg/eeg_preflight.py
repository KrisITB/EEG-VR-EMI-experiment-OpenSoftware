"""Arm step 7 -- ``eeg_preflight`` -- ``docs/coordination/ARM_SEQUENCE_DESIGN_2026-09-11.md``
section 2/7 (row 7, "EEG preflight (battery, electrode contact)") and
``docs/coordination/D16_PAIR_RECOVERY_DESIGN.md``.

Replaces the fixed "not yet available in this version" placeholder that
used to live at ``eeg/routes_arm.py``'s ``_eeg_preflight_check`` (gate 5's
own placeholder text, reused verbatim from
``eeg.acquisition.pre_run_validation.PLACEHOLDER_MESSAGES``) with four real,
independently-evaluated sub-checks:

1. **Board streaming, with positive delivery evidence** -- the EEG device's
   currently-selected source (hardware or emulator, never ``none``) has
   ``BrainFlowManager.is_streaming`` and ``_physical_streaming`` both set
   (streaming *intent*) **and** has actually delivered a sample recently:
   ``_stream_loss_last_successful_sample_monotonic`` (the same
   transport-boundary timestamp ``record_sample_batch_result`` maintains,
   ``eeg/board.py``) is not stale against ``stream_loss_threshold_s``.
the two intent flags
   alone are host-side bookkeeping (``eeg/board.py``'s own docstring: "a
   genuine cable/dongle loss never touches" ``_physical_streaming`` --
   it is "set only by our own stop/start calls") and do not, on their own,
   prove a sample is arriving. Pulling the dongle right after ``start``
   leaves both flags ``True`` with nothing arriving until
   ``stream_loss_threshold_s`` elapses; requiring a recent successful-sample
   timestamp closes that gap without inventing a new threshold -- it reuses
   the one its own watchdog already applies.
2. **Stream-loss monitor armed** -- the transport-boundary watchdog
   (``BrainFlowManager.record_sample_batch_result``,
   ``docs/coordination/D16_DESIGN_TO_CODE_PLAN_2026-09-08.md`` S1) is not
   suspended, the board is physically streaming (the same two conditions
   that module's own docstring says arm the watchdog), and no loss is
   already latched from a prior, unacknowledged event.
3. **Contact qualification against the contact-impedance policy limit** --
   reads the live ``phantom_contact_policy`` approval from
   ``config/study_config.yaml`` (never a hardcoded number) and, when
   approved, evaluates a fresh reading against
   ``eeg.phantom_impedance_policy.phase_absolute_max_kohm`` -- the single
   source of truth both the real acquisition path and
   ``emulators.openbci.SyntheticOpenBCIBoard.simulated_impedance`` already
   read -- using the same ``failed_electrodes_from_impedance`` helper
   (``eeg/operator_guidance.py``) the canonical operator contact gate
   applies, rather than a second, independent pass/fail rule. on an emulator source this is a
   genuine **synthetic-fixture** measurement -- ``resolve_impedance_policy``
   (``eeg/phantom_impedance_policy.py``) classifies a synthetic source
   ``evaluable: False, production_eligible: False`` ("Synthetic impedance
   cannot satisfy production policy"), so this sub-check's pass line says
   exactly that, in the same words the canonical gate's own synthetic
   branch already uses ("Synthetic impedance fixture passed the
   contact-impedance policy limit", ``eeg/operator_guidance.py``) rather
   than claiming the approved phantom contact policy itself was satisfied.
   It also applies only the absolute-limit comparison, not the sealed-scan
   evaluability gate or the within-scan max-to-median ratio the real
   ``watermelon_phantom`` branch requires (a v2 sealed scan is not what an
   emulator reading is) -- the detail explicitly records that the ratio was
   not applied, rather than silently omitting it. **The limit itself is
   unchanged and single-sourced**: this narrows the claim the sub-check
   makes about what passing means, it does not relax what "qualified" means
   under the approved policy. On a hardware source there is no synchronous
   pre-Arm hardware impedance measurement path anywhere in the codebase
   today, so this fails closed with a specific, named reason -- the same
   shape the other named fail-closed Arm-step reasons use (design
   doc section 3), not a silent pass, and marked ``detail["available"] =
   False`` (a check that never ran must not read as
   a failed one -- see ``_STEP_NOT_WIRED_MESSAGES`` in ``eeg/arm_sequence.py``
   for the existing contract this reuses).
4. **Marker/AUX path live** -- verifies the emulator's own marker ingestion
   (``SyntheticOpenBCIBoard.ingest_marker``) actually parses and applies a
   real, self-restoring test marker.
this calls ``board.ingest_marker`` **directly** rather than
   ``BrainFlowManager.push_marker`` -- ``push_marker`` writes into the LSL
   marker outlet, ``protocol_recording_service`` and
   ``emulator_test_data_recorder`` before it ever reaches
   ``ingest_marker``, which is a side effect on live/durable transport from
   inside a gate check. ``ingest_marker`` itself only updates the
   emulator's own ``refresh_rate_hz``/``visual_state`` bookkeeping (see its
   own module, ``emulators/openbci.py``) -- a genuinely non-recording probe
   path -- and this sub-check restores ``refresh_rate_hz`` unconditionally
   afterwards. It still **refuses to probe at all**
   whenever a Run is *actively recording* right now (``protocol_recording_
   service.active_run`` or ``emulator_test_data_recorder.active`` -- not
   merely whether those service objects exist, which they always do for
   the life of the running app, nor the LSL marker outlet, which exists as
   soon as the board starts streaming and is passive broadcast
   infrastructure) a momentary rate mutation during a live recording could
   still leak into captured data even though the probe itself no longer
   writes a durable marker. This sub-check restores only
   ``refresh_rate_hz`` -- it does not and cannot "self-restore" a marker
   once pushed, and the docstring no
   longer claims that. Hardware has no live-verifiable marker/AUX path
   before a physical Main session begins
   (``semantic_marker_transport_status`` is only ever
   ``"physical_raw_aux_active"`` mid-protocol, see ``eeg/board.py``) -- this
   also fails closed on hardware today, marked ``detail["available"] =
   False`` for the same reason as sub-check 3.

**Contact qualification and marker/AUX path are honest, not stubbed, on
emulator**: both call the exact same underlying emulator methods
(``simulated_impedance``, ``ingest_marker``) the real UI-driven impedance
check and marker system already use, with the real, approved policy cutoff
-- a broken emulator phantom model or a broken marker parser would make
these sub-checks fail exactly as they would surface a broken real one.

Each sub-check returns its own ``{"passed", "message", "action", "detail"}``
row (design doc section 8's plain-English-failure-line-and-recovery-action
shape); :func:`evaluate_eeg_preflight` folds all four into one
``ArmStepResult``-shaped dict (``passed``/``message``/``detail``) with
``detail["sub_checks"]`` carrying every row so the Arm detail view can
render per-check status instead of one opaque line.

**Hardware note:** sub-checks 3 and 4
never pass on hardware today -- there is no synchronous pre-Arm hardware
impedance path and no live-verifiable pre-Arm marker/AUX path yet, and
``eeg_preflight`` is a **required** Arm step (``eeg/arm_sequence.py``'s
``_ORDERED_STEP_NAMES``). This means Arm cannot currently reach ``ARMED`` on
real hardware in any configuration -- fail-closed is the correct direction,
but this needs surfacing to before the first hardware drill rather
than being discovered on the day; see the PR report for this.

** update:**
sub-checks 3 and 4 are now **capability-gated** rather than gated on the
literal ``eeg_mode`` string. Each checks what ``bfm.board`` can actually do
(``hasattr(board, "simulated_impedance")`` / ``hasattr(board,
"ingest_marker")``) rather than requiring ``eeg_mode == "emulator"``. This
was built and tested only against a simulated transport carrying a
simulated *real-board* identity (``eeg_mode == "hardware"`` while
``bfm.board`` is still ``emulators.openbci.SyntheticOpenBCIBoard``) --
**never against a physical board**, per that brief's own instruction. A
genuinely real BrainFlow-backed board object has neither method today and
still falls through to the same fail-closed branch as before, honestly
reworded (capability language, not a hardcoded mode literal); nothing about
what real hardware can do has changed. This still leaves an open,
/operator-owned mismatch worth recording plainly: the "already
approved" firmware impedance method (``eeg.impedance.measure_gate``) takes
~22 s/channel by its own documented estimate, so a full 16-channel firmware
scan cannot fit inside the 60 s pre-Arm bound this sub-check states -- see
``HARDWARE_IMPEDANCE_BOUND_S`` above. Sub-check 3's live branch therefore
calls the faster lead-off-current model instead (the same one the emulator
branch always used), not the firmware transaction; this is a genuine
scope narrowing, and is called out, not hidden. The marker/AUX sub-check's
live branch never invokes ``establish_stopped_marker_mode`` (the SD-open/
stream-restart sequence that is the only way to reach a live marker/AUX
transport on real Cyton+Daisy firmware today) -- doing so from a routine
pre-Arm gate probe would have physical side effects (stream stop/restart,
SD file open) that this does not consider safe to add without
a separate design decision, so a genuinely real board is still refused,
honestly, rather than made to look live.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import json
import time
from pathlib import Path
from datetime import datetime, timezone
from typing import Any, Mapping

from eeg.arm_timing_log import timed_step
from eeg.campaign_auto_retry import SITTING_CHECK_INFORMATION_ONLY_TEXT
from eeg.operational_qc.contact_record import (
    REQUIRED_CONTACT_CHANNELS,
    ContactRecordError,
    contact_record_scan_completed,
    evaluate_contact_record,
    find_latest_contact_record,
    find_latest_setup_contact_record,
    find_latest_contact_record_by_identity,
    SITTING_PHASE,
    find_pre_scan_for,
)
from eeg.phantom_impedance_policy import PhantomImpedancePolicyError
from eeg.runtime_fingerprint import runtime_currency_matches

#: The complete, fixed Cyton+Daisy channel-label set a contact record must
#: cover for Arm step 7 to treat it as a real "Check All" scan (BLOCKER).
_REQUIRED_CONTACT_CHANNELS = REQUIRED_CONTACT_CHANNELS

#: What the operator is told when the phantom contact policy (or its
#: investigator approval) cannot be read. Nothing
#: the operator does at the electrodes fixes this.
_POLICY_UNAVAILABLE_ACTION = (
    "The phantom contact policy record could not be read, so no Run can start. "
    "Stop here and note the time; everything recorded so far is kept"
)

#: The sentinel refresh-rate marker used to round-trip the marker/AUX path
#: on an emulator source (eeg/eeg_preflight.py's own probe, not a protocol
#: marker) -- one of the four rates ``SyntheticOpenBCIBoard.ingest_marker``'s
#: own regex recognises (``emulators/openbci.py:1170-1173``).
_MARKER_PROBE_RATES = (72, 80, 90, 120)

#: Fallback delivery-evidence window when ``bfm`` does not carry its own
#: ``stream_loss_threshold_s`` (defensive only -- every real
#: ``BrainFlowManager`` sets one; see ``eeg/board.py``'s
#: ``DEFAULT_STREAM_LOSS_THRESHOLD_S``). Kept here, not imported, so this
#: module never has to import ``eeg.board`` for a number it should almost
#: never actually use.
_FALLBACK_DELIVERY_WINDOW_S = 2.0

#: two
#: newly-*stated* bounds for the live/hardware-identity branches of the
#: contact and marker/AUX sub-checks below. Neither is reused from an
#: existing codebase bound, because neither existing candidate fits this
#: gate's shape:
#:  - HARDWARE_IMPEDANCE_BOUND_S: this sub-check's live branch calls
#:    ``board.simulated_impedance`` -- the same lead-off-current model the
#:    emulator branch already uses, and which this module's own docstring
#:    already records as sharing its cutoff comparison with the real
#:    acquisition path (``eeg.phantom_impedance_policy.
#:    phase_absolute_max_kohm``) -- not the full 16-channel firmware
#:    transaction (``eeg.impedance.measure_gate`` /
#:    ``CytonImpedanceTransaction``), whose own documented conservative
#:    estimate is ~22 s per channel / ~352 s for all 16
#:    (docs/CYTON_IMPEDANCE_MEASUREMENT_METHOD.md) -- far over any
#:    one-shot pre-Arm gate budget, so that bound could not be reused
#:    here even though it is the only "already-approved" bound this
#:    codebase states for a Cyton+Daisy impedance measurement. 60 s is a
#:    generous defensive ceiling for the faster path this sub-check
#:    actually calls; it is not a claim that the full firmware
#:    transaction would fit in it. This mismatch is flagged in the round
#:    report for /operator: a future synchronous *firmware*
#:    pre-Arm impedance path (if one is ever built) will need its own,
#:    separately-considered bound.
#:  - MARKER_OBSERVATION_WINDOW_S: no marker-latency bound exists
#:    anywhere in this codebase today (checked eeg/, tests/, docs/ --
#:    CLAUDE.md's own "marker latency" phrase names a Playwright spec
#:    file, tests/e2e/operator-panel.spec.js, that does not exist in this
#:    tree). 2.0 s is newly chosen as a generous ceiling for an in-process
#:    round trip that should complete in well under a millisecond when
#:    healthy -- it exists to make "bounded" a real, checked property of
#:    this sub-check, not a claim about real hardware serial latency.
#:
#:
#: ``HARDWARE_IMPEDANCE_BOUND_S`` above described the live-measurement
#: branch this same sub-check used to call synchronously
#: (``board.simulated_impedance``) -- that branch is retired below. Contact
#: qualification now reads a durable CONTACT RECORD
#: (``eeg.operational_qc.contact_record``) instead of measuring anything
#: inside this (or any) Arm request, so there is no bound left to state
#: for it; the constant is removed rather than left stating a bound nothing
#: enforces any more. ``MARKER_OBSERVATION_WINDOW_S`` (sub-check 4) is
#: untouched by this change.
MARKER_OBSERVATION_WINDOW_S = 2.0

#: Run-check redesign B (phase 2): Arm step 7d is removed. On a real board the
#: marker/AUX sub-check sends no board command and has no bound of its own any
#: more (``HARDWARE_MARKER_MODE_BOUND_S`` / ``HARDWARE_STREAM_CYCLE_BOUND_S`` are
#: deleted with the stop/marker-check/restart cycle they bounded): marker mode
#: and the ``?`` settings readback are checked inside each Run start's single
#: stop window (``BrainFlowManager.prepare_run_start``).


def _run_bounded(func: Any, *args: Any, timeout_s: float, **kwargs: Any) -> tuple[Any, float, bool]:
    """Run ``func`` on a worker thread and enforce a real wall-clock bound
    on how long *this call* waits for it, rather than only measuring
    elapsed time after a synchronous call has already returned (a hanging ``simulated_impedance`` or
    ``ingest_marker`` call would otherwise block Arm forever).

    Plain synchronous Python has no way to forcibly kill a running thread,
    so a genuinely hung ``func`` still leaks a background thread past
    ``timeout_s`` -- but the caller (and Arm above it) is unblocked at
    ``timeout_s`` regardless, which is the property this bound exists to
    guarantee. ``concurrent.futures`` is used rather than ``signal.alarm``
    because the latter is main-thread-only and Unix-only, and this module
    has no other precedent for a synchronous-call timeout to follow
    (checked: the codebase's other ``timeout=`` uses are all
    ``subprocess.run``, which kills a child *process*, not a same-process
    call).

    Returns ``(result, elapsed_s, timed_out)``. Any exception raised
    inside ``func`` propagates to the caller unchanged (via
    ``future.result``), exactly as a direct synchronous call would.
    """
    executor = concurrent.futures.ThreadPoolExecutor(max_workers=1)
    start = time.monotonic()
    try:
        future = executor.submit(func, *args, **kwargs)
        try:
            result = future.result(timeout=timeout_s)
            return result, time.monotonic() - start, False
        except concurrent.futures.TimeoutError:
            return None, time.monotonic() - start, True
    finally:
        executor.shutdown(wait=False)


def _run_bounded_coroutine(
    factory: Any, *, timeout_s: float, bfm: Any = None
) -> tuple[Any, float, bool]:
    """``_run_bounded``'s async counterpart.

    The approved real Cyton+Daisy impedance method (``eeg.impedance.
    measure_all``) is async: ``CytonImpedanceTransaction.acquire_channels``
    paces the real stopped-command protocol with ``asyncio.sleep``/
    ``asyncio.to_thread`` internally, AND awaits ``bfm._lock``/
    ``bfm._impedance_lock`` (``asyncio.Lock``, created in
    ``BrainFlowManager.__init__``) for exclusive board ownership --
    the SAME two locks ``/api/impedance``'s own hardware branch
    (``eeg/routes_board.py``, ``await measure_all(bfm...)`` directly on
    the app's real FastAPI/Uvicorn event loop) awaits.

    **.** The prior version of this function always ran
    ``factory`` via ``asyncio.run`` inside a fresh worker thread --
    a SECOND, independent event loop. ``asyncio.Lock`` lazily binds to
    whichever loop first awaits it (Python 3.10+) once ``/api/impedance``
    has bound these locks to the app's real loop, a preflight scan
    awaiting the SAME lock objects from that second, throwaway loop either
    raises (``got Future <Future> attached to a different loop``) or, if
    it happens to run first, binds the locks to a loop that is destroyed
    the moment ``asyncio.run`` returns -- either way, no real mutual
    exclusion exists across the two call paths, and a hang can leave a
    non-daemon worker thread stuck past process exit.

    **The real fix, and what still has to happen for it to take
    effect.** When ``bfm._event_loop`` is bound (``BrainFlowManager.
    bind_running_loop`` -- see that method's own docstring), this function
    schedules ``factory`` onto THAT SAME loop
    ``asyncio.run_coroutine_threadsafe`` instead of creating a second one,
    so the locks are always awaited from the one loop they are actually
    bound to -- genuine cross-call mutual exclusion, not a parallel
    ``threading.Lock`` band-aid layered on top of the broken scheduling
    (explicitly rejected that shape). This function itself
    still must be called from a thread that is NOT that same loop's own
    thread -- blocking on ``future.result(timeout_s)`` from the loop's own
    thread would deadlock the very loop the scheduled coroutine needs to
    run on.

    **Current state:** ``eeg/routes_arm.py``'s ``POST /api/arm`` binds the
    running loop (``bfm.bind_running_loop``) and runs ``attempt_arm`` off the
    loop on a worker thread (``asyncio.to_thread``), so the precondition above now
    holds for Arm. This function still has NO caller: the contact-qualification
    check that used it was removed (it reads a durable record now, never the
    board), so it is kept, tested, for a future coroutine-based check. If no
    loop is bound, or this function is itself running on the bound loop's
    thread (the deadlock guard below), it falls back to a worker-thread
    ``asyncio.run``.
    """

    loop = getattr(bfm, "_event_loop", None) if bfm is not None else None
    if loop is not None and loop.is_running():
        try:
            current_loop = asyncio.get_running_loop()
        except RuntimeError:
            current_loop = None
        if current_loop is not loop:
            start = time.monotonic()
            future = asyncio.run_coroutine_threadsafe(factory(), loop)
            try:
                result = future.result(timeout=timeout_s)
                return result, time.monotonic() - start, False
            except concurrent.futures.TimeoutError:
                future.cancel()
                return None, time.monotonic() - start, True

    return _run_bounded(lambda: asyncio.run(factory()), timeout_s=timeout_s)


#: The operator's way to reconnect the board: the side panel's EEG source switch.
EEG_RECONNECT_ACTION = "In the side panel, set EEG to Off, then Real"


def _sample_delivery_check(bfm: Any, eeg_mode: str | None = None) -> dict:
    """The delivery half of ``board_streaming``: a sample arrived within
    ``stream_loss_threshold_s``. Alone, it is the per-Run ``sample_delivery``
    part; ``eeg_mode`` only adds ``active_source`` to the detail."""

    is_streaming = bool(getattr(bfm, "is_streaming", False))
    physically_streaming = bool(getattr(bfm, "_physical_streaming", False))
    last_sample_monotonic = getattr(
        bfm, "_stream_loss_last_successful_sample_monotonic", None
    )
    window_s = float(
        getattr(bfm, "stream_loss_threshold_s", _FALLBACK_DELIVERY_WINDOW_S)
        or _FALLBACK_DELIVERY_WINDOW_S
    )
    now = time.monotonic()
    seconds_since_last_sample = (
        now - last_sample_monotonic if last_sample_monotonic is not None else None
    )
    delivering = (
        last_sample_monotonic is not None and seconds_since_last_sample <= window_s
    )
    # Session 13e: the delivery timestamp only moves when the server's stream
    # reader polls.  If the reader itself has not polled within the same
    # window, a stale timestamp says the server stopped reading, not that the
    # board stopped sending.  This changes only the refusal's wording and
    # detail; the pass/fail rule above and its window are unchanged.
    last_reader_poll = getattr(bfm, "_stream_reader_last_poll_monotonic", None)
    seconds_since_last_reader_poll = (
        now - last_reader_poll if isinstance(last_reader_poll, (int, float)) else None
    )
    reader_paused = (
        seconds_since_last_reader_poll is not None
        and seconds_since_last_reader_poll > window_s
    )
    detail = {} if eeg_mode is None else {"active_source": eeg_mode}
    detail.update({
        "is_streaming": is_streaming,
        "physically_streaming": physically_streaming,
        "delivering_samples": delivering,
        "seconds_since_last_sample": (
            round(seconds_since_last_sample, 3)
            if seconds_since_last_sample is not None
            else None
        ),
        "delivery_evidence_window_s": window_s,
        "seconds_since_last_reader_poll": (
            round(seconds_since_last_reader_poll, 3)
            if seconds_since_last_reader_poll is not None
            else None
        ),
        "reader_paused": reader_paused,
    })
    if not delivering and reader_paused:
        return {
            "passed": False,
            "message": (
                "EEG delivery could not be confirmed: the server's EEG stream reader "
                f"has not read from the board for {seconds_since_last_reader_poll:.1f} s. "
                "This is a pause on the server side, not evidence that the board stopped "
                "sending. Run the pre-run checks again. If it happens again, stop here and note "
                "the time; everything recorded so far is kept."
            ),
            "action": "Run the pre-run checks again",
            "detail": detail,
        }
    if not delivering:
        return {
            "passed": False,
            "message": (
                "EEG board is set to stream but has not delivered a sample "
                "recently -- streaming intent is set, but delivery is not "
                "yet confirmed."
            ),
            "action": EEG_RECONNECT_ACTION,
            "detail": detail,
        }
    return {
        "passed": True,
        "message": f"EEG samples arrived within the last {window_s:g} s.",
        "action": None,
        "detail": detail,
    }


def _board_streaming_check(bfm: Any, eeg_mode: str) -> dict:
    """Arm step 7's ``board_streaming``: the intent half (an authoritative
    source with both streaming flags set), then the delivery half
    (:func:`_sample_delivery_check`). Same verdicts and texts as before."""

    delivery = _sample_delivery_check(bfm, eeg_mode)
    detail = delivery["detail"]
    source_ok = (
        eeg_mode in ("hardware", "emulator")
        and detail["is_streaming"]
        and detail["physically_streaming"]
    )
    if not source_ok:
        return {
            "passed": False,
            "message": (
                "EEG board is not streaming on an authoritative source "
                f"(active source: {eeg_mode or 'none'})."
            ),
            "action": EEG_RECONNECT_ACTION,
            "detail": detail,
        }
    if not delivery["passed"]:
        return delivery
    return {
        "passed": True,
        "message": f"EEG board is streaming on the {eeg_mode} source.",
        "action": None,
        "detail": detail,
    }


def _stream_loss_monitor_check(bfm: Any) -> dict:
    suspended = bool(getattr(bfm, "_stream_loss_watchdog_suspended", True))
    physically_streaming = bool(getattr(bfm, "_physical_streaming", False))
    # fail-closed on attribute drift, matching
    # the other two flags above -- a renamed ``stream_loss_detected``
    # attribute must not silently read as "no loss latched".
    already_detected = bool(getattr(bfm, "stream_loss_detected", True))
    armed = physically_streaming and not suspended and not already_detected
    detail = {
        "watchdog_suspended": suspended,
        "physically_streaming": physically_streaming,
        "stream_loss_already_detected": already_detected,
    }
    if armed:
        return {
            "passed": True,
            "message": "Stream-loss monitor is on.",
            "action": None,
            "detail": detail,
        }
    if already_detected:
        message = "A loss of the EEG stream was already detected on this connection and has not been reset."
    elif suspended:
        message = "A loss of the EEG stream cannot be detected now: the check for it is suspended."
    else:
        message = "A loss of the EEG stream cannot be detected now: the board is not physically streaming."
    return {
        "passed": False,
        "message": message,
        "action": EEG_RECONNECT_ACTION,
        "detail": detail,
    }


def _pending_boundary_scan_for(
    base_dir: Any, *,
    hypothesis_name: str | None,
    config_fingerprint: str | None,
    input_type: str | None = None,
    scientific_purpose: str | None = None,
) -> dict | None:
    """J6 (OF-07/OF-15) best-effort, READ-ONLY peek at
    ``eeg.protocol_execution.boundary_contact``'s durable pending
    shared-boundary-scan state, for Arm's "latest applicable scan"
    ("Arm reads the latest applicable scan... either a Pre-run setup scan
    (if applicable) or the first boundary scan once collection has
    started").

    This never imports or calls any of that module's WRITE functions
    (``record_post_scan``/``consume_as_pre_scan``/``invalidate``/
    ``record_block``) -- it only reads the same on-disk JSON file
    ``eeg.protocol_execution.boundary_contact`` itself owns, located via
    that module's own public ``BOUNDARY_STATE_FILENAME`` constant, and only
    ever returns the ``pending`` record verbatim (or ``None``).

``boundary_contact.
    connection_identity(plan)`` binds a scan's applicability to FOUR facts --
    ``hypothesis_name``, ``config_fingerprint``, ``input_type`` and
    ``scientific_purpose``. This function previously compared only the first
    two -- a LOOSER subset, not a stricter one -- which let a scan recorded
    for one connection (e.g. ``PIPELINE_TEST``/``synthetic_fixture``) be
    accepted for an unrelated one (e.g. ``watermelon_phantom``/
    ``TECHNICAL_VALIDATION``) that ``boundary_contact.pending_shared_scan``
    itself would refuse -- a real, reproduced false positive, the opposite
    of the fail-closed property this docstring used to claim. ``input_type``/
    ``scientific_purpose`` are now compared too, matching
    ``connection_identity``'s own four-fact tuple exactly, never a subset
    of it. ``scientific_purpose`` is reliably knowable before Start (the
    Pre-run purpose selector); ``input_type`` is not, in the general
    case, so the caller (``_contact_qualification_check``) only invokes this
    function at all when it has BOTH -- see that function's own docstring.
    A caller that omits either here (``None``) gets a hard refusal
    (``None`` back) rather than a partial match on the remaining facts,
    same as a missing ``hypothesis_name``. Returns ``None`` (fall back to
    the setup-scan path) on any mismatch, missing file, unreadable/
    malformed state, or unset input. This is fail-closed by construction:
    a false negative here just means Arm asks for a setup scan it did not
    strictly need; it can never manufacture a false "applicable" scan.
    """

    if base_dir is None or not hypothesis_name or not input_type or not scientific_purpose:
        return None
    try:
        from eeg.protocol_execution import boundary_contact

        # through that module's cached read accessor (a private copy)
        # not a second full parse of the file. Missing file: empty state.
        state = boundary_contact.read_view(Path(base_dir), "pending")
    except Exception:
        # Read-only best-effort lookup: any failure here (missing module,
        # corrupt file, unexpected shape) falls back to the setup-scan
        # path below rather than raising -- boundary_contact.py itself is
        # the authority on whether its own state is corrupt (it fails
        # closed for ITS OWN callers via BoundaryContactStateError); this
        # sub-check is not that authority and must not block Arm on a
        # different module's storage format changing.
        return None
    if not isinstance(state, dict):
        return None
    pending = state.get("pending")
    if not isinstance(pending, dict):
        return None
    connection = pending.get("connection")
    if not isinstance(connection, dict):
        return None
    if connection.get("hypothesis_name") != hypothesis_name:
        return None
    if connection.get("config_fingerprint") != config_fingerprint:
        return None
    if connection.get("input_type") != input_type:
        return None
    if str(connection.get("scientific_purpose") or "").upper() != str(scientific_purpose).upper():
        return None
    if not boundary_contact.pending_scan_method_qualifies(pending):
        # fix round: legacy / scans never qualify.
        return None
    return pending


def _epoch_seconds(value: Any) -> float | None:
    """Epoch seconds from an epoch number or an ISO-8601 string, else None."""

    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.timestamp()
    return None


def _setup_record_is_newer_than(bfm: Any, boundary_recorded_at: Any) -> bool:
    """True only when the board's current connection has a verified setup
    contact record measured strictly after ``boundary_recorded_at``. Any
    doubt (no connection, no record, unparseable time) is False, so the
    existing boundary-scan path is unchanged."""

    connection_identity = getattr(bfm, "connection_identity", None)
    boundary = _epoch_seconds(boundary_recorded_at)
    if not connection_identity or boundary is None:
        return False
    record = find_latest_setup_contact_record(
        connection_identity, data_root=getattr(bfm, "contact_record_root", None)
    )
    measured = _epoch_seconds((record or {}).get("measured_at"))
    return measured is not None and measured > boundary


#: Identity facts (OF-15) binds reusable setup evidence to: board
#: headset, software (backend commit) identity, and the study config
#: fingerprint. Deliberately NOT ``sample_rate_hz``/``channel_count`` (part
#: of ``eeg.operational_qc.qc_record.DEVICE_IDENTITY_FIELDS`` but not named
#: by its own text) and deliberately NOT a connection/timestamp field --
#: "Loss or re-establishment of a connection does not invalidate
#: them. No clock expiry."
_D48_IDENTITY_LABELS: Mapping[str, str] = {
    "board_identity": "board identity",
    "quest_serial": "headset identity",
    # software currency is the runtime fingerprint, never the commit.
    # ``commit_sha`` is carried by records for provenance only.
    "runtime_fingerprint": "software identity",
}


def evaluate_setup_evidence_applicability(
    recorded_identity: Mapping[str, Any] | None,
    live_identity: Mapping[str, Any] | None,
    *,
    recorded_config_fingerprint: str | None,
    live_config_fingerprint: str | None,
) -> dict:
    """(OF-15, operator, verbatim in this job's
    dispatch) "Setup evidence is bound to device identity, not to a
    connection. Quality-limits, timing and contact records taken during
    setup remain valid while the board identity, the headset identity, the
    software identity and the configuration fingerprint are unchanged. Loss
    or re-establishment of a connection does not invalidate them. No clock
    expiry."

    Generic, record-shape-agnostic: ``recorded_identity``/``live_identity``
    are each a partial mapping over ``_D48_IDENTITY_LABELS``' three keys
    (``board_identity``, ``quest_serial`` -- headset, ``runtime_fingerprint``
    software: the commit is provenance and never compared); a key absent from EITHER side is treated as "nothing to
    compare" for that one identity fact, never as a mismatch (mirrors
    ``eeg.operational_qc.qc_record.validate_qc_threshold_record``'s own
    ``live_identity is None`` skip-comparison convention, extended per-key
    here since a caller may have a partial recorded snapshot). Deliberately
    takes NO timestamp of any kind -- there is no expiry to compute.

    Returns ``{"applicable": bool, "reason": str | None, "changed": [str,
...]}`` -- ``reason`` names every identity that changed ("a
    concrete invalidation reason", never a generic message), formatted
    "no longer current — <label>[, <label>...] changed"; ``changed`` is
    the same list of ``_D48_IDENTITY_LABELS`` keys, machine-readable.
    """

    recorded_identity = recorded_identity or {}
    live_identity = live_identity or {}
    changed: list[str] = []
    for key in _D48_IDENTITY_LABELS:
        recorded_value = recorded_identity.get(key)
        live_value = live_identity.get(key)
        if key == "runtime_fingerprint":
            # a live fingerprint that cannot be computed = nothing to
            # compare; otherwise the record must carry an equal one, so a
            # legacy record without a fingerprint reads as no longer current.
            if not runtime_currency_matches(recorded_value, live_value):
                changed.append(key)
            continue
        if recorded_value is None or live_value is None:
            continue
        if key == "board_identity":
            # (operator) the serial port
            # path is recorded, never compared -- only its kind is.
            from eeg.device_state import board_identity_kind

            recorded_value, live_value = board_identity_kind(recorded_value), board_identity_kind(live_value)
        if recorded_value != live_value:
            changed.append(key)
    if (
        recorded_config_fingerprint is not None
        and live_config_fingerprint is not None
        and recorded_config_fingerprint != live_config_fingerprint
    ):
        changed.append("config_fingerprint")

    if changed:
        labels = [
            _D48_IDENTITY_LABELS.get(key, "configuration fingerprint")
            for key in changed
        ]
        return {
            "applicable": False,
            "reason": "no longer current — " + ", ".join(labels) + " changed",
            "changed": changed,
        }
    return {"applicable": True, "reason": None, "changed": []}


def _contact_record_verdict(
    bfm: Any, eeg_mode: str, *,
    investigator_validation: Any = None,
    boundary_contact_base_dir: Any = None,
    boundary_contact_hypothesis_name: str | None = None,
    boundary_contact_config_fingerprint: str | None = None,
    boundary_contact_input_type: str | None = None,
    boundary_contact_scientific_purpose: str | None = None,
    setup_contact_live_identity: Mapping[str, Any] | None = None,
    setup_contact_config_fingerprint: str | None = None,
    paused_campaign_id: str | None = None,
) -> dict:
    """
    contact qualification is now DATA this sub-check READS -- the latest
    durable CONTACT RECORD for the board's CURRENT connection
    (``eeg.operational_qc.contact_record.find_latest_contact_record``,
    written by a completed "Check All" scan -- see ``eeg/routes_board.py``'s
    impedance-completion handlers) -- never a live measurement taken inside
    this (or any) Arm request.

    This retires the live-measurement branches (the emulator
    ``board.simulated_impedance`` fast path and the real-board fail-closed
    refusal) built here. Those branches are not revived
    this closes the event-loop-blocking/stream-disruption problems
     raised against the live real-board branch a prior
     this same dispatch added and then reverted -- the rule makes that reversal
    permanent by removing the *reason* a synchronous measurement was ever
    attempted here: the data this sub-check needs now comes from a record
    written well before Arm is ever pressed, not from a measurement taken
    during the Arm request itself.

    Ways to fail closed, in order, each naming exactly what the operator
    must do next:

    1. No connection at all (``bfm.connection_identity`` unset) --
       "No EEG connection is established."
    2. A connection exists but carries no contact record yet, or its
       record fails its own digest check -- "run Check electrode contact
       first."
    3. The record is not a complete 16-channel scan.

    A complete record is judged against the FROZEN phantom contact policy
    (which retired the
    separate human-set "phantom contact cutoff") every channel <= 500 kOhm
    absolute, within-scan max/median <= 3x, and -- when the record is a
    post-scan -- post/pre <= 2x against the latest earlier PASSING pre-scan
    on the same connection; a post-scan with no passing pre-scan fails with
    "no passing pre-scan to compare against"
The judgement is ``eeg.operational_qc.contact_record.
    evaluate_contact_record``, which reads every limit from
    ``eeg.phantom_impedance_policy``. A channel that was not evaluable or
    has no usable reading fails and is named; every failing channel is
    named with its value/ratio in the refusal message.

the limits are resolved the way
    the run manager resolves them -- the policy record, with the
    investigator's current ``phantom_contact_policy`` approval applied over
    it (``eeg.phantom_impedance_policy.applied_phantom_limit``).
    ``investigator_validation`` is the app's
    ``InvestigatorValidationService`` (``state.investigator_validation``);
    ``None`` means no approval record, so the policy record's own values
    apply. A policy or approval that cannot be read fails closed.

    J6 (OF-07) ``boundary_contact_base_dir``/
    ``boundary_contact_hypothesis_name``/``boundary_contact_config_
    fingerprint``/``boundary_contact_input_type``/
    ``boundary_contact_scientific_purpose`` are optional -- omitted (the
    default), this function's behaviour is byte-for-byte unchanged from
    before this job: it reads only the latest durable per-connection setup
    contact record, exactly as its "contact qualification is now DATA this
    sub-check READS" design above already describes. When a caller supplies
    ``boundary_contact_base_dir``/``boundary_contact_hypothesis_name``, this
    sub-check first tries ``_pending_boundary_scan_for`` -- "Arm
    reads the latest applicable scan... either a Pre-run setup scan (if
    applicable) or the first boundary scan once collection has
    started" -- and, if a matching boundary scan is currently
    pending, judges Arm's contact qualification from THAT scan's own
    already-recorded post-role verdict instead of the per-connection setup
    record, and names the source it used (``detail.contact_scan_source``:
    ``"boundary_scan_d47"`` vs ``"setup_scan"``) in both the machine detail
    and the human message. This never re-derives or re-judges the QC
    policy itself -- CLAUDE.md Sec 2 rule 2/Sec 5 forbid this module from
    deciding QC policy, and it still decides none here either: the
    boundary scan's verdict was already computed by
    ``ProtocolRunManager.record_impedance_baseline``/
    ``evaluate_boundary_post_role_acceptance`` at the time it was
    recorded (see ``eeg.protocol_execution.boundary_contact.
    record_post_scan``'s callers in ``eeg/protocol_execution/
    conductor.py``); this sub-check only reads that stored verdict's
    ``exclusion_reasons``.

the match used to
    compare only ``hypothesis_name``/``config_fingerprint`` -- a LOOSER
    subset of ``boundary_contact.connection_identity``'s own four-fact
    identity (which also binds ``input_type`` and ``scientific_purpose``),
    so a pending scan recorded for one connection (for example a
    ``PIPELINE_TEST``/``synthetic_fixture`` Run) could be accepted as
    applicable for an unrelated one (a ``watermelon_phantom``/
    ``TECHNICAL_VALIDATION`` connection) that
    ``boundary_contact.pending_shared_scan`` itself would refuse --
    reproduced by the reviewer as a live false positive. ``boundary_contact_
    scientific_purpose`` is reliably knowable before Start (``eeg.
    acquisition.purpose_state.AcquisitionPurposeController.status`` -- the
    Pre-run purpose selector, -- already runs before Arm is pressed)
    so it is now matched as a real, verified fourth fact.
    ``boundary_contact_input_type`` is NOT reliably knowable before Start in
    the general case (``eeg.protocol_start_service``: it is an operator-
    supplied Start-payload field for the generic route) -- this function
    therefore fails closed on it rather than accepting a partial match: a
    caller either supplies the input_type it can independently derive with
    confidence (see ``eeg.routes_pre_run.boundary_contact_lookup_kwargs``,
    which derives it from ``scientific_purpose`` using the SAME mapping
    ``eeg/routes_protocols.py`` itself hard-codes at its own Start call
    sites -- ``MAIN_EXPERIMENT``/``TECHNICAL_VALIDATION`` ->
    ``"watermelon_phantom"``, ``PIPELINE_TEST`` -> ``"synthetic_fixture"``),
    or omits it and this function refuses the boundary-scan path outright
    (falls through to the setup-scan path below) rather than accept on
    hypothesis+fingerprint+purpose alone.
    """

    if (
        boundary_contact_base_dir is not None
        and boundary_contact_hypothesis_name is not None
        and boundary_contact_input_type is not None
        and boundary_contact_scientific_purpose is not None
    ):
        pending_scan = _pending_boundary_scan_for(
            boundary_contact_base_dir,
            hypothesis_name=boundary_contact_hypothesis_name,
            config_fingerprint=boundary_contact_config_fingerprint,
            input_type=boundary_contact_input_type,
            scientific_purpose=boundary_contact_scientific_purpose,
        )
        if pending_scan is not None and _setup_record_is_newer_than(
            bfm, pending_scan.get("recorded_at")
        ):
            # a setup contact record (the press) made
            # after the pending boundary scan is the latest applicable
            # scan; it is judged below instead of the older boundary scan.
            pending_scan = None
        if pending_scan is not None:
            post_role = (pending_scan.get("roles") or {}).get("post") or {}
            post_verdict = post_role.get("verdict") or {}
            exclusion_reasons = list(post_verdict.get("exclusion_reasons") or [])
            produced_by_run_id = pending_scan.get("produced_by_run_id")
            detail = {
                "contact_status": "qualified" if not exclusion_reasons else "out_of_policy",
                "contact_scan_source": "boundary_scan_d47",
                "boundary_scan_id": pending_scan.get("scan_id"),
                "boundary_scan_produced_by_run_id": produced_by_run_id,
                "record_measured_at": pending_scan.get("recorded_at"),
                "exclusion_reasons": exclusion_reasons,
            }
            if not exclusion_reasons:
                return {
                    "passed": True,
                    "message": (
                        "Contact qualified from the boundary contact scan recorded "
                        f"at the boundary after Run {produced_by_run_id!r} "
                        "(source: the between-Runs boundary scan, not a fresh setup scan)."
                    ),
                    "action": None,
                    "detail": detail,
                }
            return {
                "passed": False,
                "message": (
                    "The boundary contact scan recorded at the boundary after Run "
                    f"{produced_by_run_id!r} failed its post-role policy: "
                    + "; ".join(exclusion_reasons) + "."
                ),
                "action": "Re-gel/reseat the named channels and run a fresh "
                "electrode contact check",
                "detail": detail,
            }
        # No matching pending boundary scan (nothing pending, connection-
        # identity facts did not match, or the state could not be read) --
        # fall through to the setup-scan path below, unchanged.

    current_connection_identity = getattr(bfm, "connection_identity", None)
    if not current_connection_identity:
        return {
            "passed": False,
            "message": (
                "Contact qualification requires an active EEG connection "
                f"(active source: {eeg_mode or 'none'})."
            ),
            "action": EEG_RECONNECT_ACTION,
            "detail": {
                "contact_status": "board_unavailable",
                "available": False,
                "contact_scan_source": "none",
            },
        }

    try:
        record = find_latest_contact_record(
            current_connection_identity,
            data_root=getattr(bfm, "contact_record_root", None),
        )
    except ContactRecordError as exc:
        return {
            "passed": False,
            "message": f"Stored electrode-contact record is corrupt: {exc}",
            "action": "Run Check electrode contact again",
            "detail": {
                "contact_status": "record_corrupt",
                "connection_identity": current_connection_identity,
                "contact_scan_source": "setup_scan",
            },
        }
    contact_scan_lookup = "connection_identity"
    if record is None and setup_contact_live_identity is not None:
        # ("Loss or re-establishment of a connection does not invalidate
        # them") is not delivered if this sub-check only ever looks under
        # the CURRENT, just-reassigned connection_identity -- a real
        # reconnect always gets a fresh uuid4 (eeg.board.BrainFlowManager),
        # so a record that would still be current by board/headset/
        # software identity + config fingerprint would otherwise never be
        # found again. This tries the identity-keyed lookup ONLY after the
        # exact-connection lookup above found nothing (never overrides a
        # record that IS found under the current connection, and never
        # masks the corrupt-record refusal above, which returns before
        # reaching here).
        record = find_latest_contact_record_by_identity(
            setup_contact_live_identity,
            config_fingerprint=setup_contact_config_fingerprint,
            data_root=getattr(bfm, "contact_record_root", None),
        )
        if record is not None:
            contact_scan_lookup = "device_identity"
    if record is None:
        return {
            "passed": False,
            "message": (
                "No electrode-contact check has been run on this connection "
                "-- run Check electrode contact first."
            ),
            "action": "Run Check electrode contact",
            "detail": {
                "contact_status": "no_record",
                "connection_identity": current_connection_identity,
                "contact_scan_source": "setup_scan",
            },
        }

    # Between-sittings check (relayed: a reconnect during a paused campaign must not void the
    # protocol signature). A "sitting" record is evidence only for the
    # re-arm of the paused campaign it was taken for; anywhere else (no
    # campaign paused, or a different campaign) it fails closed rather than
    # standing in for a setup contact check.
    if record.get("phase") == SITTING_PHASE:
        record_campaign_id = record.get("campaign_id")
        if not paused_campaign_id or record_campaign_id != paused_campaign_id:
            return {
                "passed": False,
                "message": (
                    "The latest electrode-contact check is a between-sittings check for "
                    f"campaign {record_campaign_id!r}"
                    + (
                        f", not the paused campaign {paused_campaign_id!r}"
                        if paused_campaign_id
                        else ", and no campaign is paused now"
                    )
                    + " -- run Check electrode contact first."
                ),
                "action": "Run Check electrode contact",
                "detail": {
                    "contact_status": "sitting_record_not_applicable",
                    "record_phase": SITTING_PHASE,
                    "record_campaign_id": record_campaign_id,
                    "paused_campaign_id": paused_campaign_id,
                    "record_measured_at": record.get("measured_at"),
                    "contact_scan_source": "setup_scan",
                },
            }

    # tightened by
    # its own: a record with 0, 3 or 15 of 16
    # channels -- or one whose scan never actually completed -- passed
    # this sub-check before, because nothing checked the channel SET or
    # the scan's own outcome, only whether it decoded. A record only
    # counts as a real "Check All" scan when it covers exactly CH01..CH16
    # AND the scan itself reports success. when `scan_status` is
    # PRESENT (the real measure_all/routes_board.py vocabulary --
    # "completed"/"incomplete"/"recovery_required") it must equal
    # "completed" -- `channel_count == 16` is never accepted as a
    # substitute in that case, so a real scan that ended
    # "recovery_required" with all 16 channels still present cannot pass.
    # `channel_count == 16` is only consulted when `scan_status` is
    # ABSENT entirely (the emulator summary shape, which has no
    # scan_status concept at all).
    record_channels = set((record.get("channels") or {}).keys())
    missing_channels = sorted(_REQUIRED_CONTACT_CHANNELS - record_channels)
    unexpected_channels = sorted(record_channels - _REQUIRED_CONTACT_CHANNELS)
    scan_completed = contact_record_scan_completed(record)
    if missing_channels or unexpected_channels or not scan_completed:
        reasons = []
        if missing_channels:
            reasons.append(f"missing {', '.join(missing_channels)}")
        if unexpected_channels:
            reasons.append(f"unexpected {', '.join(unexpected_channels)}")
        if not scan_completed:
            reasons.append(
                f"scan_status={record.get('scan_status')!r}, channel_count={record.get('channel_count')!r}"
            )
        return {
            "passed": False,
            "message": (
                "Contact record is incomplete (" + "; ".join(reasons) + ") -- "
                "run Check electrode contact again."
            ),
            "action": "Run Check electrode contact again",
            "detail": {
                "contact_status": "record_incomplete",
                "missing_channels": missing_channels,
                "unexpected_channels": unexpected_channels,
                "scan_status": record.get("scan_status"),
                "channel_count": record.get("channel_count"),
                "record_measured_at": record.get("measured_at"),
                "contact_scan_source": "setup_scan",
            },
        }

    # judged against the
    # frozen phantom contact policy -- one rule for hardware and emulator
    # connections alike; no separate cutoff and no fallback.
    data_root = getattr(bfm, "contact_record_root", None)
    try:
        investigator_approval = (
            investigator_validation.current_approval("phantom_contact_policy")
            if investigator_validation is not None
            else None
        )
    except Exception as exc:  # fail closed on any unreadable approval record
        return {
            "passed": False,
            "message": f"The phantom contact policy approval could not be read: {exc}",
            "action": _POLICY_UNAVAILABLE_ACTION,
            "detail": {
                "contact_status": "policy_unavailable",
                "record_measured_at": record.get("measured_at"),
                "contact_scan_source": "setup_scan",
            },
        }
    try:
        # (operator) only a PASSING pre-scan
        # on this connection is compared against; none -> step 7 fails.
        pre_record = find_pre_scan_for(
            record, data_root=data_root, investigator_approval=investigator_approval,
        )
        verdict = evaluate_contact_record(
            record, pre_record=pre_record, investigator_approval=investigator_approval,
        )
    except ContactRecordError as exc:
        return {
            "passed": False,
            "message": f"Stored electrode-contact record is corrupt: {exc}",
            "action": "Run Check electrode contact again",
            "detail": {
                "contact_status": "record_corrupt",
                "connection_identity": current_connection_identity,
                "contact_scan_source": "setup_scan",
            },
        }
    except PhantomImpedancePolicyError as exc:
        return {
            "passed": False,
            "message": f"The frozen phantom contact policy could not be read: {exc}",
            "action": _POLICY_UNAVAILABLE_ACTION,
            "detail": {
                "contact_status": "policy_unavailable",
                "record_measured_at": record.get("measured_at"),
                "contact_scan_source": "setup_scan",
            },
        }

    failed_channels = verdict["failed_channels"]
    policy = verdict["policy"]
    detail = {
        "contact_status": "qualified" if verdict["passed"] else "out_of_policy",
        "contact_scan_source": "setup_scan",
        # which lookup found this
        # record -- "connection_identity" (the current, exact connection)
        # or "device_identity" (the identity-keyed fallback, used only
        # when no record exists under the current connection -- see above).
        "contact_scan_lookup": contact_scan_lookup,
        "policy": policy,
        "failures": verdict["failures"],
        "failed_channels": failed_channels,
        "channels": verdict["channels"],
        "median_kohm": verdict["median_kohm"],
        "record_measured_at": record.get("measured_at"),
        "record_phase": record.get("phase"),
        "record_campaign_id": record.get("campaign_id"),
        "record_sitting_number": record.get("sitting_number"),
        "record_source": record.get("source"),
        "record_connection_identity": (record.get("board_identity") or {}).get("connection_identity"),
    }
    limits_text = (
        f"{policy['absolute_max_kohm']:g} kOhm absolute, "
        f"{policy['within_scan_max_to_median_ratio']:g}x within-scan max/median"
        + (
            f", {policy['postflight_to_preflight_max_ratio']:g}x post/pre"
            if policy["pair_checked"]
            else ""
        )
        # A sitting check has no reference scan for the 2x post/pre rule; it
        # is not applied (decision for the operator), and says so.
        + (
            "; 2x post/pre not applied: a between-sittings check has no reference scan"
            if record.get("phase") == SITTING_PHASE
            else ""
        )
    )
    if not verdict["passed"]:
        return {
            "passed": False,
            "message": (
                (
                    f"{len(failed_channels)} channel(s) fail"
                    if failed_channels
                    else "The contact record fails"
                )
                + f" the frozen phantom contact policy ({limits_text}): "
                + "; ".join(failure["text"] for failure in verdict["failures"])
                + "."
            ),
            "action": "Run Check electrode contact again",
            "detail": detail,
        }
    return {
        "passed": True,
        "message": (
            f"Contact record from {record.get('measured_at')} meets the frozen "
            f"phantom contact policy ({limits_text}) on all channels."
        ),
        "action": None,
        "detail": detail,
    }


def _contact_qualification_check(
    bfm: Any, eeg_mode: str, *,
    contact_required: bool = True,
    **kwargs: Any,
) -> dict:
    """Judge the latest contact record (see :func:`_contact_record_verdict`).

    ``contact_required=True`` (the default; the strict verdict) is what the
    Run-start boundary judgement, the contact-then-record read-back and the
    read-only Pre-run contact-status route use: no record, or a record outside
    policy, is a failure.

    ``contact_required=False`` is the Arm/Re-arm/Pre-run gate 5 mode (human
    researcher, TV and Main: "we shouldn't require impedance test
    on arm, it should be triggered when the run starts"). Arm no longer needs
    a contact record on the connection: the gate is each Run's OWN pre-flight
    contact scan at Run start
    (``eeg.protocol_execution.conductor._run_automatic_impedance``), which
    aborts the Run before any stimulus collection when contact fails. In this
    mode every record-derived failure (no record, corrupt/incomplete record,
    out-of-policy record, sitting record for another campaign, unreadable
    policy) passes with an informational message; the strict verdict is kept
    in ``detail.advisory_verdict``. Only "no EEG connection at all"
    (``board_unavailable``) still fails: that is not a contact fact.

    amended (operator, relayed: "it should be
    only information not blocking anything. pre-run test will validate
    contacts, and even if they are above 2x from previous pair it doesn't
    really matter at this stage imho") in this mode a between-sittings
    ("sitting") record of the paused campaign is additionally marked
    ``blocking: False`` / ``sitting_check_information_only: True`` with the
    plain operator sentence ``sitting_check_note``, passing or not. The strict
    verdict itself is unchanged.
    """

    result = _contact_record_verdict(bfm, eeg_mode, **kwargs)
    if contact_required:
        return result
    if result.get("passed"):
        return _sitting_check_information_only(result)
    detail = dict(result.get("detail") or {})
    if detail.get("contact_status") == "board_unavailable":
        return result
    detail["advisory_verdict"] = {
        "passed": False,
        "message": result.get("message"),
        "action": result.get("action"),
        "contact_status": detail.get("contact_status"),
    }
    detail["contact_status"] = "not_required_at_arm"
    detail["contact_required"] = False
    return _sitting_check_information_only({
        "passed": True,
        "message": (
            "Electrode contact is not required by the pre-run checks: each Run checks its own "
            "contact at Run start."
            + (
                ""
                if detail["advisory_verdict"]["contact_status"] == "no_record"
                else " Latest saved contact check (information only): "
                + str(result.get("message") or "none")
            )
        ),
        "action": None,
        "detail": detail,
    })


def _sitting_check_information_only(result: dict) -> dict:
    """Mark a between-sittings record's verdict as information only: the record is kept and shown; ``blocking`` is False. Any other
    record -- and a sitting record of another campaign
    (``sitting_record_not_applicable``) -- is returned unchanged."""

    detail = result.get("detail") or {}
    if detail.get("record_phase") != SITTING_PHASE:
        return result
    if (detail.get("advisory_verdict") or {}).get("contact_status") == "sitting_record_not_applicable":
        return result
    detail = dict(detail)
    detail["blocking"] = False
    detail["sitting_check_information_only"] = True
    detail["sitting_check_note"] = SITTING_CHECK_INFORMATION_ONLY_TEXT
    message = str(result.get("message") or "")
    return {
        **result,
        "message": f"{message} {SITTING_CHECK_INFORMATION_ONLY_TEXT}".strip(),
        "detail": detail,
    }


#: ``marker_aux_status`` of a real board at Arm (redesign B): nothing is sent;
#: the Run start checks marker mode and the settings in its stop window.
MARKER_AUX_CHECKED_AT_RUN_START = "checked_at_run_start"
MARKER_AUX_CHECKED_AT_RUN_START_MESSAGE = (
    "The board's marker mode and settings are checked at the start of each Run."
)


def _marker_aux_checked_at_run_start() -> dict:
    """The marker/AUX sub-check on a real board (run-check redesign B, phase 2).

    Arm step 7d (the stop -> marker mode -> ``/0`` -> restart cycle and
    its ``?`` readback) is removed: it opened the stream only to close it
    again 3 s later at the Run start, which proves the same marker mode (``/4``
    with its ``//`` proof) and now reads the settings back with ``?`` in its
    one stop window (``BrainFlowManager.prepare_run_start``). Arm reports the
    board as checked at Run start and sends nothing.
    """

    return {
        "passed": True,
        "message": MARKER_AUX_CHECKED_AT_RUN_START_MESSAGE,
        "action": None,
        "detail": {"marker_aux_status": MARKER_AUX_CHECKED_AT_RUN_START, "stream_touched": False},
    }


def _is_real_board(board: Any) -> bool:
    """A board exposing the real BrainFlow stopped-command interface
    (``config_board``) but not the emulator's fast ``ingest_marker`` probe."""

    return board is not None and not hasattr(board, "ingest_marker") and hasattr(board, "config_board")


def _marker_aux_path_check(bfm: Any, eeg_mode: str) -> dict:
    if eeg_mode not in ("hardware", "emulator"):
        return {
            "passed": False,
            "message": "EEG board is not connected -- marker never observed.",
            "action": EEG_RECONNECT_ACTION,
            "detail": {"marker_aux_status": "board_unavailable", "available": False},
        }

    board = getattr(bfm, "board", None)
    if board is None:
        return {
            "passed": False,
            "message": "EEG board is not connected -- marker never observed.",
            "action": EEG_RECONNECT_ACTION,
            "detail": {"marker_aux_status": "board_unavailable", "available": False},
        }

    #
    # capability-gated, not mode-string-gated -- see the matching comment
    # in _contact_qualification_check above. A board that exposes
    # ingest_marker (today only SyntheticOpenBCIBoard, under either
    # identity label) runs the fast in-process probe below.
    #
    #  left every
    # other board -- including a genuinely real Cyton+Daisy board -- on
    # the same fail-closed branch regardless of eeg_mode, which the
    # docstring itself already named as an open gap ("doing so
    # from a routine pre-Arm gate probe would have physical side effects
    # ... this does not consider safe to add without a
    # separate design decision"). A board exposing the real BrainFlow
    # stopped-command interface (``config_board``) but not
    # ``ingest_marker`` now runs the real branch below instead of refusing
    # outright.
    has_fast_synthetic_path = hasattr(board, "ingest_marker")
    has_real_brainflow_interface = hasattr(board, "config_board")
    if not has_fast_synthetic_path and not has_real_brainflow_interface:
        return {
            "passed": False,
            "message": (
                "The marker/AUX transport has no live pre-run verification "
                "path on this board driver -- marker never observed."
            ),
            "action": None,
            "detail": {"marker_aux_status": "hardware_not_available", "available": False},
        }

    if not has_fast_synthetic_path:
        # Run-check redesign B: the real board is checked at Run start; Arm
        # sends nothing (step 7d removed).
        return _marker_aux_checked_at_run_start()

    # (BLOCKER) refuse the probe outright
    # whenever a Run is *actively recording* right now -- not merely
    # whenever the recorder service objects exist. eeg/app_runtime.py wires
    # bfm.protocol_recording_service (a real, persistent ProtocolRunManager)
    # and bfm.emulator_test_data_recorder unconditionally at app startup,
    # for the whole life of the process, whether or not a Run is under way
    # -- checking "is not None" on those objects would refuse this
    # sub-check on every genuinely-running app, always, which is not what
    # the review's finding asked for (it is only actual *recorded* data
    # that a transient rate mutation could leak into). ProtocolRunManager's
    # own write_marker is a no-op unless self.active_run is set
    # (eeg/protocols.py); EmulatorTestDataRecorder's write_marker is a
    # no-op unless self.active is True (eeg/emulator_test_data.py) -- those
    # are the two public signals actually checked here. Calling
    # board.ingest_marker directly (below) already never touches either
    # recorder, and never touches the LSL marker outlet -- that outlet is
    # created as soon as the board starts streaming
    # (eeg/board.py's _create_lsl_outlets) and is passive broadcast
    # infrastructure, not a recording.
    protocol_service = getattr(bfm, "protocol_recording_service", None)
    emulator_recorder = getattr(bfm, "emulator_test_data_recorder", None)
    recorder_attached = (
        getattr(protocol_service, "active_run", None) is not None
        or bool(getattr(emulator_recorder, "active", False))
    )
    if recorder_attached:
        return {
            "passed": False,
            "message": (
                "Marker/AUX path cannot be safely probed while a recording "
                "is active -- refusing rather than risking a transient "
                "rate change leaking into recorded data."
            ),
            "action": None,
            "detail": {"marker_aux_status": "recorder_attached"},
        }

    previous_rate = getattr(board, "refresh_rate_hz", None)
    probe_rate = next(
        (rate for rate in _MARKER_PROBE_RATES if rate != previous_rate),
        _MARKER_PROBE_RATES[0],
    )
    sentinel = f"ARM_PREFLIGHT_MARKER_CHECK:RATE:{probe_rate}"
    timed_out = False
    try:
        # (BLOCKER) call the emulator's own
        # ingest_marker directly -- never BrainFlowManager.push_marker,
        # which writes into the LSL marker outlet, the active protocol
        # recorder and the emulator test-data recorder before the marker
        # ever reaches ingest_marker. ingest_marker itself only updates the
        # emulator's own refresh_rate_hz/visual_state bookkeeping
        # (emulators/openbci.py) -- a genuinely non-recording probe path.
        #
        # actually enforce
        # MARKER_OBSERVATION_WINDOW_S as a real bound on this call, not
        # only a post-hoc elapsed-time measurement -- a hanging
        # ingest_marker would otherwise block Arm forever. Run it on a
        # bounded worker thread via _run_bounded; any exception it raises
        # still propagates from future.result below, so the `finally`
        # restore and pytest.raises(...) callers both still see it.
        _, elapsed_s, timed_out = _run_bounded(
            board.ingest_marker, sentinel, timeout_s=MARKER_OBSERVATION_WINDOW_S
        )
        acknowledged = (not timed_out) and getattr(board, "refresh_rate_hz", None) == probe_rate
    finally:
        # restore unconditionally, not only
        # when previous_rate is not None -- setting refresh_rate_hz back to
        # None reproduces the original state exactly when that was the
        # starting value.
        board.refresh_rate_hz = previous_rate

    # "confirm observed on the live stream within a
    # bounded window" -- acknowledgement alone is no longer sufficient;
    # the round trip must also land inside MARKER_OBSERVATION_WINDOW_S.
    observed = acknowledged and not timed_out and elapsed_s <= MARKER_OBSERVATION_WINDOW_S
    detail = {
        "marker_aux_status": "live" if observed else "not_observed",
        "probe_rate_hz": probe_rate,
        "elapsed_s": round(elapsed_s, 6),
        "observation_window_s": MARKER_OBSERVATION_WINDOW_S,
        "timed_out": timed_out,
    }
    if not observed:
        return {
            "passed": False,
            "message": (
                "Marker/AUX path did not observe the test marker within "
                f"the {MARKER_OBSERVATION_WINDOW_S:.1f} second window -- "
                "marker never observed."
            ),
            "action": EEG_RECONNECT_ACTION,
            "detail": detail,
        }
    return {
        "passed": True,
        "message": (
            "Marker/AUX path is live (test marker observed within "
            f"{elapsed_s:.3f}s)."
        ),
        "action": None,
        "detail": detail,
    }


def _record_marker_aux_result(bfm: Any, result: dict) -> None:
    """Remember the latest Arm marker/AUX check result, keyed to the current
    connection, so a poll can REPORT it without ever re-running the cycle."""

    try:
        bfm._last_arm_marker_aux_check = {
            "connection_generation": getattr(bfm, "connection_generation", None),
            "connection_identity": getattr(bfm, "connection_identity", None),
            "recorded_at": datetime.now(timezone.utc).isoformat(),
            "result": {
                "passed": bool(result.get("passed")),
                "message": str(result.get("message") or ""),
                "action": result.get("action"),
                "detail": dict(result.get("detail") or {}),
            },
        }
    except Exception:  # a record that cannot be kept must never fail Arm itself
        pass


def _marker_aux_path_from_record(bfm: Any) -> dict:
    """Poll-safe marker/AUX sub-check: reads the latest Arm check record only.

    Never touches the board.  No record for the CURRENT connection means
    "not run yet" (reported as a fact, not a failure: the physical check runs
    in Arm step 7, which still fails closed on its own).
    """

    if _is_real_board(getattr(bfm, "board", None)):
        # Redesign B: nothing to read back -- the real board is checked at Run start.
        result = _marker_aux_checked_at_run_start()
        result["detail"] = {**result["detail"], "from_record": False}
        return result
    record = getattr(bfm, "_last_arm_marker_aux_check", None)
    if bool(getattr(bfm, "recovery_required", False)):
        record = None  # a recovery requirement outdates any earlier Arm result
    if (
        isinstance(record, dict)
        # a refusal that never touched the stream says nothing about the marker path
        and (
            record["result"]["passed"]
            or (record["result"]["detail"] or {}).get("stream_touched") is True
        )
        and record.get("connection_generation") == getattr(bfm, "connection_generation", None)
        and record.get("connection_identity") == getattr(bfm, "connection_identity", None)
    ):
        result = dict(record["result"])
        result["detail"] = {**result["detail"], "from_record": True}
        return result
    return {
        "passed": True,
        "message": "marker/AUX path not yet checked \u2014 the pre-run checks check it",
        "action": None,
        "detail": {"marker_aux_status": "not_run_yet", "from_record": False},
    }


def _timed_sub_check(name: str, fn: Any, *, log: bool = True) -> dict:
    """Run one eeg_preflight sub-check, logging its ``ARM_TIMING`` start/end lines.

    The end line carries ``seconds_since_last_sample`` (from the check's own detail) so a
    failing ``board_streaming`` names how stale the stream was.  Never changes the result.
    """

    if not log:  # status polls (GET) are not Arm presses: no ARM_TIMING lines
        return fn()
    with timed_step(f"eeg_preflight.{name}") as outcome:
        result = fn()
        outcome["passed"] = bool(result.get("passed"))
        detail = result.get("detail") or {}
        if isinstance(detail, Mapping):
            outcome["seconds_since_last_sample"] = detail.get("seconds_since_last_sample")
            outcome["seconds_since_last_reader_poll"] = detail.get("seconds_since_last_reader_poll")
    return result


def evaluate_eeg_preflight_poll(
    bfm: Any, eeg_mode: str, *,
    investigator_validation: Any = None,
    **contact_kwargs: Any,
) -> dict:
    """The poll / GET variant of :func:`evaluate_eeg_preflight` (gate 5).

    Reports facts only: the board-streaming, stream-loss and contact sub-checks
    (all read-only) plus the latest Arm marker/AUX check result read from its
    record (on a real board: checked at Run start).  It never sends a board
    command.
    """

    return evaluate_eeg_preflight(
        bfm, eeg_mode,
        investigator_validation=investigator_validation,
        _run_marker_check=False,
        **contact_kwargs,
    )


#: The parts the per-Run check keeps, in order.
PER_RUN_SUB_CHECKS: tuple[str, ...] = ("sample_delivery", "stream_loss_monitor")


def evaluate_eeg_preflight_per_run(bfm: Any) -> dict:
    """The ``eeg_preflight`` check at each Run's start: two of Arm
    step 7's five parts.

    the operator: "The simple choice is to keep the last two
    questions and drop the other three. - yes that sounds like the best choice
    we have here". Kept: ``sample_delivery`` (a sample arrived within
    ``stream_loss_threshold_s``) and ``stream_loss_monitor`` (unchanged).
    Dropped here, because the Run's own start covers them: the intent half of
    ``board_streaming``, ``contact_qualification`` and ``marker_aux_path``.
    Arm step 7 (:func:`evaluate_eeg_preflight`) still runs all five. Read-only:
    no board command, no ``ARM_TIMING`` lines (not an Arm press).
    """

    sub_checks = (
        ("sample_delivery", _sample_delivery_check(bfm)),
        ("stream_loss_monitor", _stream_loss_monitor_check(bfm)),
    )
    passed = all(result["passed"] for _, result in sub_checks)
    if passed:
        message = (
            "EEG preflight passed: samples are arriving and no stream loss is latched."
        )
    else:
        message = " ".join(
            str(result["message"]) for _, result in sub_checks if not result["passed"]
        )
    # Same shape as Arm step 7's row: no top-level action (each part carries its own).
    return {
        "passed": passed,
        "message": message,
        "detail": {
            "sub_checks": [
                {
                    "name": name,
                    "passed": result["passed"],
                    "message": result["message"],
                    "action": result.get("action"),
                    "detail": result.get("detail") or {},
                }
                for name, result in sub_checks
            ]
        },
    }


def evaluate_eeg_preflight(
    bfm: Any, eeg_mode: str, *,
    _run_marker_check: bool = True,
    investigator_validation: Any = None,
    boundary_contact_base_dir: Any = None,
    boundary_contact_hypothesis_name: str | None = None,
    boundary_contact_config_fingerprint: str | None = None,
    boundary_contact_input_type: str | None = None,
    boundary_contact_scientific_purpose: str | None = None,
    setup_contact_live_identity: Mapping[str, Any] | None = None,
    setup_contact_config_fingerprint: str | None = None,
    paused_campaign_id: str | None = None,
    contact_required: bool = False,
) -> dict:
    """Run all four eeg_preflight sub-checks and fold them into one
    ``ArmStepResult``-shaped row (``passed``/``message``/``detail``).

    ``eeg_mode`` is the same ``state.eeg_device.state.active_source.value``
    string ``eeg/routes_arm.py``'s ``_device_modes`` already computes for
    every other Arm step -- this module never re-derives device identity of
    its own.

    The ``boundary_contact_*``/``setup_contact_*`` keyword arguments
    (J6; identity-keyed setup-record lookup and the
    four-fact boundary-scan match added by findings
are optional and passed straight through to
    ``_contact_qualification_check`` -- see that function's own docstring.
    Omitted, this function's behaviour is unchanged from before this job.

    ``contact_required`` defaults to ``False`` (operator
    TV and Main) Arm step 7 and Pre-run gate 5 no longer need a contact
    record; each Run's own pre-flight contact scan at Run start is the gate
    (see ``_contact_qualification_check``). ``True`` restores the strict
    verdict for a caller that wants it.
    """

    sub_checks = (
        ("board_streaming", _timed_sub_check("board_streaming", lambda: _board_streaming_check(bfm, eeg_mode), log=_run_marker_check)),
        ("stream_loss_monitor", _timed_sub_check("stream_loss_monitor", lambda: _stream_loss_monitor_check(bfm), log=_run_marker_check)),
        (
            "contact_qualification",
            _timed_sub_check(
                "contact_qualification",
                lambda: _contact_qualification_check(
                    bfm, eeg_mode, investigator_validation=investigator_validation,
                    boundary_contact_base_dir=boundary_contact_base_dir,
                    boundary_contact_hypothesis_name=boundary_contact_hypothesis_name,
                    boundary_contact_config_fingerprint=boundary_contact_config_fingerprint,
                    boundary_contact_input_type=boundary_contact_input_type,
                    boundary_contact_scientific_purpose=boundary_contact_scientific_purpose,
                    setup_contact_live_identity=setup_contact_live_identity,
                    setup_contact_config_fingerprint=setup_contact_config_fingerprint,
                    paused_campaign_id=paused_campaign_id,
                    contact_required=contact_required,
                ),
                log=_run_marker_check,
            ),
        ),
    )
    # The marker/AUX check runs LAST (original order): its stream cycle refreshes
    # the last-sample timestamp, so running it first would make board_streaming
    # pass by construction.
    if _run_marker_check:
        marker_result = _timed_sub_check("marker_aux_path", lambda: _marker_aux_path_check(bfm, eeg_mode), log=True)
        _record_marker_aux_result(bfm, marker_result)
    else:
        marker_result = _timed_sub_check("marker_aux_path", lambda: _marker_aux_path_from_record(bfm), log=False)
    sub_checks = sub_checks + (("marker_aux_path", marker_result),)
    passed = all(result["passed"] for _, result in sub_checks)
    marker_status = (marker_result.get("detail") or {}).get("marker_aux_status")
    not_run_yet = marker_status == "not_run_yet"
    if passed and marker_status == MARKER_AUX_CHECKED_AT_RUN_START:
        message = (
            "EEG preflight passed: board streaming, stream-loss monitor on; marker "
            "mode, board settings and electrode contact are checked at the start of "
            "each Run."
        )
    elif passed and not_run_yet:
        message = (
            "EEG preflight: board streaming, stream-loss monitor on; electrode "
            "contact is checked at each Run start; marker/AUX path not yet checked "
            "\u2014 the pre-run checks check it."
        )
    elif passed:
        message = (
            "EEG preflight passed: board streaming, stream-loss monitor "
            "on, marker/AUX path live; electrode contact is checked at each "
            "Run start."
        )
    else:
        message = " ".join(
            str(result["message"]) for _, result in sub_checks if not result["passed"]
        )
    return {
        "passed": passed,
        "message": message,
        "detail": {
            "sub_checks": [
                {
                    "name": name,
                    "passed": result["passed"],
                    "message": result["message"],
                    "action": result.get("action"),
                    "detail": result.get("detail") or {},
                }
                for name, result in sub_checks
            ]
        },
    }
