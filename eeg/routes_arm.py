""""one button: Arm" HTTP routes -- ``docs/coordination/ARM_SEQUENCE_DESIGN_2026-09-11.md``.

Wires the already-tested ``eeg/arm_sequence.py`` functions
(``run_arm_sequence``, ``SessionManifestStore``/``transition_armed_to_running``,
``evaluate_resume_readiness``, ``restart_session``) to the app. **This module
adds no new sequencing, retry, freeze, or resume logic of its own** -- every
route below assembles the check callables/setup identity those functions
already take, and returns exactly what they return (via ``.to_dict`` or
the plain dict they already produce).

Routes:

- ``POST /api/arm`` -- run the Arm sequence (design section 2/9). Returns
  the per-step/per-attempt results plus final Armed/exhausted state, from
  ``ArmSequenceResult.to_dict`` unmodified.
- ``GET /api/arm`` -- current Armed state + frozen manifest, so the
  front-end can gate showing Start (design section 10) without re-running
  anything.
- ``POST /api/arm/resume`` -- evaluate Resume readiness against the frozen
  manifest and current live rig identity (design section 10); a read-only
  check, exactly like the pre-run panel's own gates -- it transitions
  nothing itself.
- ``POST /api/arm/restart`` -- session-level Restart (design section 10)
  resets the pair-state machine's own Restart path and clears the frozen
  manifest so a fresh Arm is required. ** (fix round):** this
  does NOT yet archive any run-data files to durable storage -- no such
  mechanism exists anywhere in this codebase today (checked
  ``eeg/custom_logging.py`` and ``eeg/research_export/``); CLAUDE.md
  section 2 rule 6's "archive partial data, never delete it" is an open gap
  for a future round, not something this route silently implies is solved.

**Reuse, not reimplementation, of gates 1/2/4/8.** ``eeg.routes_pre_run.
build_readiness_checks(state, bfm)`` is the one shared builder the pre-run
panel and every Continue door (``eeg/routes_pair_state.py``,
``eeg/routes_protocols.py``) already call -- this module calls it too, so
Arm's connections/device-liveness/policy/protocol-readiness gates can never
silently drift from what those other callers mean by "ready" (see that
module's own docstring.1).

**Gates 3 and 5 (impedance, digest reverify) are wired to real evaluators**
(AUD15-01 fix
``coordination/knowledge/specialists/codex-independent-audit/
AUDIT_2026-09-15_CONFIG_ARM_HARDWARE.md``). An earlier
revision of this module left both ``None``, and ``eeg/arm_sequence.py``
recorded that as an honest-looking but fail-open ``passed=True`` "not
evaluated" row -- the audit reproduced Arm reaching ``ArmState.ARMED`` with
both steps never actually checked. Gate 3 now reuses the exact contact-
qualification evaluator EEG preflight's own impedance sub-check uses
(``eeg.eeg_preflight._contact_qualification_check``, checked against the
approved ``phantom_contact_policy`` in ``config/study_config.yaml`` --
never a second, independently maintained pass/fail rule). **+ (close):** gate 3 now also threads ``eeg.routes_pre_run.
boundary_contact_lookup_kwargs(state, bfm)`` through this same call, the
one applicability resolver the Pre-run status route already
uses -- so the literal Arm-press path and the status route can no longer
silently disagree about which scan is "the latest applicable scan" (a
Pre-run setup scan, or the latest boundary scan once collection has
started) or about which identity changed. Gate 5 now reuses
the canonical full-digest-vs-disk re-verification
(``eeg.contracts.digest_reverification.full_digest_reverification``) at its
``pre_run_gate`` scheduled checkpoint, against ``state.attempt_registry.
provenance`` -- the same ``ResearchProvenanceStore`` and the same
evaluator ``eeg.protocols.run_manager``'s own resume-time digest
reverification (and, upstream of that, ``continue_readiness``'s Continue
door) already call, just at a different one of the three scheduled
checkpoints. ``eeg/arm_sequence.py`` now fails a step closed (never
``passed=True``) whenever no evaluator is supplied for it at all -- this
module always supplies both.

**Gate 7 (EEG preflight/battery) has no implementing check anywhere either**
(``eeg/acquisition/pre_run_validation.py``'s own fixed placeholder, gate 5
in that module's numbering). Rather than fabricate a pass Arm cannot
actually back up, this module supplies a check that reports the exact same
honest "not yet available" placeholder text that module already uses --
Arm fails closed on this step, exactly as the six-gate panel already does,
until wires a real one. **This means a real hardware or emulator
run cannot reach ``ArmState.ARMED`` through this route yet** -- the route
itself is complete; the gap is the same pre-existing gap
``ARM_SEQUENCE_DESIGN_2026-09-11.md`` section 2 already names, not a new
one introduced here.

**Step 6 (``refresh_settling``, retired the boundary-calibration
step and its record).** One path for every source: Arm reads the current
signed ``refresh_settling`` line (``_signed_settling_approval`` below --
Main-scoped for ``purpose="main"``, the hardware-system-test/rehearsal reader
for every other purpose; both re-validate the line against the live
headset-response-check record) and ``eeg.arm_sequence`` fixes the settling
window at that value. Hardware and emulator Arm are identical here: no signed
line (or an unsigned/wrong-source one) fails step 6 with a plain-English
message; no value is ever invented for an emulator-sourced attempt.

**Setup identity** (``board_identity``, ``quest_serial``, ``firmware_version``,
``commit_sha``) is read from the same live state gate 1/2 already read
(``state.eeg_device.state.hardware_identifier``,
``state.vr_device.state.hardware_identifier``,
``bfm.configuration_status["firmware_identity"]``) plus the backend's own
immutable boot-time source-identity record
(``state.backend_boot_identity.boot_source_commit`` -- ``eeg/source_identity.py``,
the ``FAIL_STALE_BACKEND_SOURCE_IDENTITY`` guard's own commit field). This
module reads that record; it never re-derives or weakens it.

** -- step 8 (``protocol_readiness``) is purpose-scoped** (human
researcher's the rule, brief).
``ArmSequencePayload.purpose`` (``"main"`` default, or ``"rehearsal"``)
selects which readiness contract step 8 applies --
``eeg.routes_pre_run.build_step8_protocol_readiness_check`` is the one
step-8 implementation this dispatches to; see that function's docstring for
the two branches. ``purpose="main"`` is byte-for-byte the pre-
behaviour (unconditionally the Main lock); ``purpose="rehearsal"`` never
touches the Main lock at all. The resolved ``purpose`` is stamped into
``configuration["purpose"]`` below, overwriting whatever the caller put
there, before the session manifest is frozen (design section 10) -- so
every Armed manifest records the purpose Arm actually enforced.

**Purpose-vocabulary mapping decision (stated explicitly, per this task's
brief).** ``purpose`` here is a **new, Arm-local dial**, deliberately kept
separate from ``eeg.contracts.purpose.AcquisitionPurpose``
(``PIPELINE_TEST`` / ``TECHNICAL_VALIDATION`` / ``MAIN_EXPERIMENT``) and its
``PurposePolicy``/``eeg.acquisition.study_state`` gating machinery --
that enum and its policy validation classify a *scientific acquisition
attempt* for slot-eligibility and report-marking purposes, live in
``eeg/acquisition/`` (not part of the Arm layer), and
re-scoping the acquisition-purpose machinery to add a fifth case is out of scope here. Arm's ``purpose="rehearsal"`` does not attempt
to synthesize or satisfy any ``AcquisitionPurpose`` value at all; it is
purely a step-8 readiness-contract selector at the Arm layer, one level
before any acquisition attempt (with its own, unrelated purpose
classification) is ever opened. A rehearsal-purposed Arm attempt therefore
never interacts with ``AcquisitionPurpose``/``PurposePolicy`` one way or the
other -- it is simply never eligible to reach ``MainExperimentAuthority``'s
"ready" state, by construction of the branch above, which is what keeps the
hard invariant ("a rehearsal session must never become Main-eligible") true
without needing to touch that separate machinery.
"""

from __future__ import annotations

import asyncio
import contextvars
import threading

from fastapi.responses import JSONResponse

from eeg.headset_session import (
    attach_headset_restore,
    headset_gate_in_scope,
    headset_record_block,
    persist_arm_headset_preparation,
    restore_headset,
    verify_headset,
    wake_and_verify_headset,
)
from eeg.api_models import ArmRestartPayload, ArmSequencePayload
from eeg.arm_sequence import (
    SOFTWARE_RUNTIME_UNKNOWN_MESSAGE,
    ArmAttemptsExhausted,
    ArmState,
    SessionManifestAlreadyFrozen,
    _run_fixed_settling_step,
    evaluate_resume_readiness,
    restart_session,
    run_arm_sequence,
)
from eeg.contracts.digest_reverification import DigestMismatchError, full_digest_reverification
from eeg.contracts.run_timing import resolve_run_timing
from eeg.eeg_preflight import _contact_qualification_check, evaluate_eeg_preflight
from eeg.investigator_validation import REFRESH_SETTLING_DIRECT_APPROVAL_SOURCES
from eeg.runtime_carryover import paused_campaign_carryover
from eeg.runtime_fingerprint import is_known_fingerprint
from eeg.pair_state_machine import PairStateMachineError
from eeg.pre_run_readiness import signature_refusal_content
from eeg.pre_run_refusal_log import inspect_arm_result, log_pre_run_refusals
from eeg.routes_pre_run import (
    boundary_contact_lookup_kwargs,
    build_readiness_checks,
    build_step8_protocol_readiness_check,
)
from eeg import study_config, tv_mode
from vr.refresh_response_check import immersive_requirement_refusal_text as immersive_arm_refusal_text
from vr.immersive_check_routes import headset_serial_of, source_of

#: Arm purposes that always need a record showing the immersive entry
#: verified and the white screen seen (no separate immersive-check record).
#: ``rehearsal`` is exempt ONLY when the VR source is emulator (the in-process
#: synthetic harness); a hardware-source rehearsal Arm still needs the check.
IMMERSIVE_CHECK_ARM_PURPOSES = ("hardware_system_test", "main")

# Gate 7
# previously a fixed "not yet available in this version"
# placeholder (see git history for the prior text, reused verbatim from
# eeg.acquisition.pre_run_validation.PLACEHOLDER_MESSAGES[5]). Real four-
# sub-check logic now lives in eeg.eeg_preflight.evaluate_eeg_preflight
# (board streaming on the authoritative source, stream-loss monitor armed,
# contact qualification against the approved phantom contact policy,
# marker/AUX path live) -- this module only supplies live bfm/eeg_mode.




def _known_runtime_fingerprint(state) -> str | None:
    value = getattr(state.backend_boot_identity, "boot_runtime_fingerprint", None)
    return value if is_known_fingerprint(value) else None


def live_current_signature(state) -> dict:
    """Dead-ends fix: the latest protocol signature judged
    live, once (``eeg.pre_run_readiness.signature_current_live``: the stored
    record is current AND the live, non-mutating check agrees). This builds the
    full signing content, so a caller that needs both the frozen protocol and
    the signed runtime computes it once and passes it to both helpers below.
    Never raises."""

    from eeg.pre_run_readiness import signature_current_live

    try:
        return signature_current_live(state)
    except Exception as exc:  # noqa: BLE001 -- no signature authority wired = nothing to freeze
        return {"current": False, "reason": f"{type(exc).__name__}", "signature": None}


def _current_signed_content(state, live: dict | None) -> tuple[dict | None, dict]:
    live = live_current_signature(state) if live is None else live
    latest = live.get("signature") if live.get("current") is True else None
    if not isinstance(latest, dict):
        return None, {}
    return latest, ((latest.get("snapshot") or {}).get("content")) or {}


def _signed_protocol(state, live: dict | None = None) -> dict:
    """the CURRENT protocol signature's methodology digest and id
    read from the durable signature record (never re-derived), for freezing
    into the Arm manifest. Empty values when no signature is current live.
    ``live`` is a :func:`live_current_signature` result already made."""

    latest, content = _current_signed_content(state, live)
    if latest is None:
        return {"methodology_digest": None, "signature_id": None}
    methodology = (content.get("protocol_identity") or {}).get("methodology") or {}
    return {
        "methodology_digest": methodology.get("digest") or None,
        "signature_id": latest.get("signature_id") or None,
    }


def _signed_runtime_fingerprint(state, live: dict | None = None) -> str | None:
    """the runtime the CURRENT protocol signature's snapshot was made on
    (``protocol_identity.software.runtime_fingerprint``), or None."""

    latest, content = _current_signed_content(state, live)
    if latest is None:
        return None
    value = ((content.get("protocol_identity") or {}).get("software") or {}).get("runtime_fingerprint")
    return value if is_known_fingerprint(value) else None


def _setup_identity(state, bfm) -> dict:
    board = bfm.configuration_status()
    firmware_identity = board.get("firmware_identity") or {}
    return {
        "board_identity": state.eeg_device.state.hardware_identifier,
        "quest_serial": state.vr_device.state.hardware_identifier,
        "firmware_version": firmware_identity.get("identity"),
        "commit_sha": state.backend_boot_identity.boot_source_commit,  # provenance only
        "runtime_fingerprint": _known_runtime_fingerprint(state),
    }


FIRMWARE_UNKNOWN_WARNING_CODE = "firmware_identity_unknown"
FIRMWARE_UNKNOWN_WARNING_MESSAGE = (
    "WARNING: the board's firmware version could not be read and is "
    "recorded as UNKNOWN. The pre-run checks allow it. This will be written into the "
    "session evidence."
)


def _live_firmware_identity(bfm) -> dict:
    firmware = (bfm.configuration_status() or {}).get("firmware_identity") or {}
    return {"status": firmware.get("status"), "identity": firmware.get("identity")}


def _arm_warnings(bfm) -> list[dict]:
    """Machine-readable Arm warnings. Arm stays allowed when the firmware
    identity is ``defaulted_unknown``; the warning is loud, never a gate."""

    if _live_firmware_identity(bfm)["status"] == "defaulted_unknown":
        return [
            {
                "code": FIRMWARE_UNKNOWN_WARNING_CODE,
                "message": FIRMWARE_UNKNOWN_WARNING_MESSAGE,
            }
        ]
    return []


def _signed_settling_approval(state, purpose: str):
    """The current signed ``refresh_settling`` line for Arm step 6, or
    ``None``. One reader per purpose, one step for every source:
    ``purpose="main"`` uses the Main-scoped reader
    (``current_approval("refresh_settling")``); every other purpose uses the
    hardware-system-test/rehearsal reader, which accepts the
    ``rehearsal_or_hardware_system_test`` line an emulator-scoped Protocol
    signature writes (and a ``main`` one). Both re-validate the line against
    the live projection, and only a ``headset_response_check``-sourced
    record is returned."""

    validation = getattr(state, "investigator_validation", None)
    if validation is None:
        return None
    if purpose == "main":
        approval = validation.current_approval("refresh_settling")
    else:
        approval = validation.current_hardware_system_test_signed_refresh_settling_approval()
    if (
        isinstance(approval, dict)
        and approval.get("source") in REFRESH_SETTLING_DIRECT_APPROVAL_SOURCES
    ):
        return approval
    return None


#: ``reason_code`` of a 409 refused because the pre-run checks (the Arm route's
#: one-at-a-time lock) are already running. The automatic recovery keys on it
#: (``eeg.campaign_auto_recovery._arm_lock_busy``), never on the text.
PRE_RUN_CHECKS_IN_PROGRESS_REASON_CODE = "pre_run_checks_in_progress"


HEADSET_RESPONSE_NOT_REQUIRED_AT_ARM = (
    "The headset response check is not required by the pre-run checks: each Run checks the headset at its "
    "start (wake, verified entry into the immersive view; the Run stops before any stimulus "
    "if the headset is not lit)."
)


#: The prefixes ``vr.refresh_response_check.immersive_requirement_refusal_text`` puts
#: on its text: the current one (B phase 7b) and the old Arm one (a text made by an
#: older server reads the same). Stripped before the advisory is shown.
HEADSET_RESPONSE_REFUSAL_PREFIXES = ("The pre-run checks do not pass: ", "Arm is refused: ")


def _headset_response_advisory(note: str) -> dict:
    """Audit row 5 "B": the former Arm refusal text, kept as information only."""

    text = str(note or "")
    for prefix in HEADSET_RESPONSE_REFUSAL_PREFIXES:
        if text.startswith(prefix):
            text = text[len(prefix):]
            break
    text = text.split(" Fix:", 1)[0].strip()
    if text:
        text = text[0].upper() + text[1:]
    return {
        "required_at_arm": False,
        "message": HEADSET_RESPONSE_NOT_REQUIRED_AT_ARM
        + (" Latest headset response check (information only): " + text if text else ""),
    }


def _device_modes(state) -> tuple[str, str]:
    return (
        state.eeg_device.state.active_source.value,
        state.vr_device.state.active_source.value,
    )


# ---------------------------------------------------------------------------
# Run-check redesign B, phase 4: the Arm gates as module-level functions.
#
# Each function below is the body of one Arm step or pre-sequence refusal,
# moved out of ``attempt_arm`` unchanged (texts byte for byte), so that Arm and
# the run-check modules (``eeg/run_checks/checks/<name>.py``) call the same
# code. They stay in this module (for now) so every collaborator is still
# looked up on ``eeg.routes_arm`` at call time -- the existing tests that
# monkeypatch ``eeg.routes_arm.<name>`` keep exercising the live path. Each
# returns a readiness-gate mapping (``{"passed", "message", "action"?,
# "detail"}``) or, for the pre-sequence refusals, the exact 409 body Arm
# returns (``None`` when it does not refuse).
# ---------------------------------------------------------------------------


def gate_purpose(acquisition_purpose: str) -> str:
    """The pre-run (Arm) purpose for an acquisition purpose
    (``MAIN_EXPERIMENT`` -> ``main``, ``TECHNICAL_VALIDATION`` ->
    ``hardware_system_test``, ``PIPELINE_TEST`` -> ``rehearsal``); the
    run-check context carries the acquisition purpose. Raises ``KeyError``
    for anything else (a run check that raises fails closed)."""

    from eeg.pre_run_readiness import ACQUISITION_TO_GATE_PURPOSE

    return ACQUISITION_TO_GATE_PURPOSE[str(acquisition_purpose).strip().upper()]


def impedance_gate(state, bfm) -> dict:
    """Arm step 3 (``impedance``) the contact record, information only since
     (fails only with no EEG connection). See ``attempt_arm``."""

    # AUD15-01 fix: step 3 -- reuses the exact same
    # contact-qualification evaluator EEG preflight's own impedance
    # sub-check uses (eeg.eeg_preflight._contact_qualification_check),
    # never a second, independently maintained pass/fail rule. Re-derives
    # eeg_mode fresh, same shape as every other gate check here.
    #
    # + (close
    # adjusted) this call threads the same
    # applicability-resolver kwargs (``boundary_contact_lookup_kwargs``)
    # through that the Pre-run status route (``GET /api/pre-run/status``
    # gate 5) and the Pre-run contact-status route already pass. There is
    # exactly one applicability resolver
    # (``eeg.eeg_preflight._contact_qualification_check`` plus
    # ``eeg.routes_pre_run.boundary_contact_lookup_kwargs``) and two
    # callers -- this one and the status route -- which can no longer
    # silently disagree about which scan is "the latest applicable
    # scan" or about which identity changed.
    current_eeg_mode, _vr_mode = _device_modes(state)
    # (operator, TV and Main) step 3 no longer needs a
    # contact record; each Run's own pre-flight scan at Run start is the gate.
    return _contact_qualification_check(
        bfm, current_eeg_mode,
        investigator_validation=getattr(state, "investigator_validation", None),
        contact_required=False,
        **boundary_contact_lookup_kwargs(state, bfm),
    )


def eeg_preflight_gate(state, bfm) -> dict:
    """Arm step 7 (``eeg_preflight``) all five parts, with the marker/AUX check.

    (old -> successor) the ``run_marker_check=False`` poll form this
    function had for the per-Run check is removed; the per-Run check runs
    ``eeg.eeg_preflight.evaluate_eeg_preflight_per_run`` (two parts) instead."""

    # Re-derives eeg_mode fresh on every call, same shape every other
    # gate check here uses -- never cached across presses.
    #
    # step 7 threads the same
    # applicability-resolver kwargs (``boundary_contact_lookup_
    # kwargs``) through to ``evaluate_eeg_preflight`` that the Pre-run
    # status route's gate 5 (``eeg_preflight_source``,
    # ``eeg/routes_pre_run.py``) already passes.
    current_eeg_mode, _vr_mode = _device_modes(state)
    return evaluate_eeg_preflight(
        bfm, current_eeg_mode,
        investigator_validation=getattr(state, "investigator_validation", None),
        **boundary_contact_lookup_kwargs(state, bfm),
    )


def digest_reverify_gate(state) -> dict:
    """Arm step 5 (``digest_reverify``) full-digest re-verification at
    its ``pre_run_gate`` checkpoint. Fails closed on any error."""

    # AUD15-01 fix: step 5 -- reuses the canonical
    # full-digest-vs-disk re-verification
    # (eeg.contracts.digest_reverification.full_digest_reverification)
    # at its "pre_run_gate" scheduled checkpoint, against the same
    # ResearchProvenanceStore eeg.protocols.run_manager's own
    # resume-time digest reverification uses -- never an independent
    # digest check.
    attempt_registry = getattr(state, "attempt_registry", None)
    store = getattr(attempt_registry, "provenance", None)
    if store is None:
        return {
            "passed": False,
            "message": (
                "No research-provenance store is wired -- digest "
                "reverification cannot be evaluated, so the pre-run checks do not pass."
            ),
            "detail": {"available": True, "reason": "provenance_store_missing"},
        }
    try:
        result = full_digest_reverification(store, checkpoint="pre_run_gate")
    except DigestMismatchError as exc:
        return {
            "passed": False,
            "message": str(exc),
            "detail": exc.to_dict(),
        }
    except Exception as exc:  # noqa: BLE001 -- fail-closed by design
        # (Opus) full_digest_reverification
        # also raises a bare ValueError for a malformed `checkpoint`
        # argument, and, per its own docstring, is not guaranteed to
        # wrap every possible failure (e.g. an unexpected store shape)
        # in DigestMismatchError. Any such exception must still refuse
        # Arm as a failed step, not surface as an uncaught 500 -- the
        # Arm sequence is a fail-closed gate, so an unexpected error
        # here is exactly as disqualifying as a known digest mismatch.
        return {
            "passed": False,
            "message": (
                "Digest re-verification could not be completed "
                f"({type(exc).__name__}: {exc}) -- the pre-run checks do not pass."
            ),
            "detail": {"available": True, "reason": "digest_reverification_error"},
        }
    return {
        "passed": True,
        "message": (
            "Accepted-data checksums re-verified "
            f"({result.get('accepted_entries_checked', 0)} accepted "
            "entries checked)."
        ),
        "detail": result,
    }


def refresh_settling_gate(state, purpose: str) -> dict:
    """Arm step 6 (``refresh_settling``) the current signed
    settling line for ``purpose`` (a pre-run purpose), judged exactly as
    ``eeg.arm_sequence`` judges it. ``detail`` is the settle boundary Arm
    freezes."""

    step = _run_fixed_settling_step(approval=_signed_settling_approval(state, purpose))
    return {"passed": step.passed, "message": step.message, "detail": dict(step.detail)}


def build_protocol_readiness_check(state, readiness_checks: dict, purpose: str):
    """Arm step 8 (``protocol_readiness``, purpose-scoped) the step-8
    callable for ``purpose``, built from an already built
    ``build_readiness_checks`` dict (the live identity is read now)."""

    return build_step8_protocol_readiness_check(
        state,
        main_protocol_readiness_check=readiness_checks["protocol_readiness"],
        purpose=purpose,
        #  (Opus, narrow
        # admission-safety pass) threads the live
        # device identity through to step 8's hardware_system_test
        # branch so its own QC-threshold-record read can compare
        # the record's device_identity against what is live right
        # now, not only its declared `source` label. A readiness
        # double that has not been updated to carry this key
        # degrades to `None` (schema/source checks alone, no
        # identity comparison), never a crash.
        live_identity=(
            readiness_checks["live_identity"]()
            if "live_identity" in readiness_checks
            else None
        ),
    )


def protocol_readiness_gate(state, bfm, purpose: str) -> dict:
    """Arm step 8, evaluated once (for the run-check module)."""

    return dict(build_protocol_readiness_check(state, build_readiness_checks(state, bfm), purpose)() or {})


def protocol_signature_refusal(state, purpose: str, door: str) -> dict | None:
    """The pre-sequence refusal: the 409 body when Pre-run is not
    complete for ``purpose`` (no current protocol signature), else ``None``."""

    return signature_refusal_content(state, purpose, door)


def headset_in_scope(state, purpose: str, vr_mode: str, *, enforce: bool) -> bool:
    """/ immersive scope: Main, hardware system test, or a real (hardware)
    VR source, on the real Arm path (``enforce``) with a headset present."""

    return enforce and getattr(state, "quest", None) is not None and (
        purpose in IMMERSIVE_CHECK_ARM_PURPOSES or vr_mode == "hardware"
    )


#: D-1 (Main on the TV engine, lane B): settings a Connect press re-applies
#: (``change_headset_connection``: a failed verify runs the full prepare).
_CONNECT_REAPPLIES = ("not_prepared", "guardian_pause", "stay_on_while_plugged_in", "proximity_override")


def resume_headset_wake_text(verdict) -> str:
    """The refusal text when the Resume wake + verify fails: the setting is named and the
    remedy is one that does something (never a button that would only repeat the wake)."""

    setting = getattr(verdict, "failed_setting", None)
    detail = getattr(verdict, "detail", None)
    named = f"{verdict.message}" + (f" ({detail})" if detail else "")
    if setting == "awake":
        return (f"Resume tried to wake the headset and it did not wake: {named}. Check the headset is "
                "switched on and its USB cable is plugged in, then press Resume again (Resume wakes it).")
    if setting == "tracking_dialog":
        return f"{named}. Then press Resume."
    if setting == "different_headset":
        return (f"{named}. Plug in the headset this campaign started with, press Connect both devices "
                "(Preparation step 2), then press Resume.")
    if setting in _CONNECT_REAPPLIES:
        return (f"Resume woke the headset but a setting did not read back: {named}. Press Connect both "
                "devices (Preparation step 2), which re-applies it, then press Resume.")
    return (f"Resume woke the headset but it did not verify: {named}. Press Resume again; if it repeats, "
            "Disconnect and reconnect the headset (Preparation step 2), then press Resume.")


#: D-1: set only while the Resume of a PAUSED campaign (TV and Main) runs its Arm
#: (``_rearm_and_resume``). Under it the Arm's headset gate wakes the headset and then
#: verifies (``wake_and_verify_headset``, the between-Runs wake + the same verify); the
#: software itself sleeps the headset at every Run's end. Plain Arm and the per-Run
#: check keep verify only. ``asyncio.to_thread`` copies the context, so the worker sees it.
RESUME_WAKES_HEADSET: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "resume_wakes_headset", default=False
)


def headset_prepared_refusal(state, purpose: str, vr_mode: str, *, enforce: bool) -> dict | None:
    """The pre-sequence refusal: the 409 body when the headset prepared
    at Connect does not verify, else ``None``. Arm VERIFIES, never applies; under
    :data:`RESUME_WAKES_HEADSET` (a paused campaign's Resume) it first sends the wake."""

    if not headset_in_scope(state, purpose, vr_mode, enforce=enforce):
        return None
    if RESUME_WAKES_HEADSET.get():
        verdict = wake_and_verify_headset(state.quest)
        if verdict is None or verdict.ready:
            return None
        return {
            "error": resume_headset_wake_text(verdict),
            "reason_code": "headset_not_prepared",
            "failed_setting": getattr(verdict, "failed_setting", None),
            "headset_woken_at_resume": True,
            "headset_preparation": verdict.to_dict(),
        }
    headset_verdict = verify_headset(state.quest)
    if headset_verdict is not None and not headset_verdict.ready:
        return {
            "error": f"{headset_verdict.message}. Press Connect both devices (Preparation step 2).",
            "reason_code": "headset_not_prepared",
            "headset_preparation": headset_record_block(state.quest),
        }
    return None


def headset_response_note(state, purpose: str, vr_mode: str) -> str | None:
    """The latest headset response check's former Arm refusal text (audit
    row 5 "B": information only), or ``None`` when it would not refuse or is
    out of scope."""

    if purpose in IMMERSIVE_CHECK_ARM_PURPOSES or vr_mode == "hardware":
        return immersive_arm_refusal_text(headset_serial_of(state), source_of(state))
    return None


def study_config_refusal() -> tuple[str | None, dict | None]:
    """``(fingerprint, None)`` when ``config/study_config.yaml`` validates,
    else ``(None, 409 body)``."""

    try:
        return study_config.fingerprint(), None
    except study_config.StudyConfigError as exc:
        return None, {"error": f"Study configuration is invalid: {exc}"}


def software_runtime_refusal(state) -> str | None:
    """fail closed: the refusal text when the runtime fingerprint is not
    known (git could not answer at boot), else ``None``. Same text as the
    ``software_runtime`` row ``run_arm_sequence`` adds."""

    if _known_runtime_fingerprint(state) is None:
        return SOFTWARE_RUNTIME_UNKNOWN_MESSAGE
    return None


RESUME_REFUSED_ARM_NOT_PASSED = "resume_refused_checks_not_passed"
RESUME_REFUSED_CAMPAIGN = "resume_refused_by_campaign"


def resume_refusal(body: dict) -> dict | None:
    """A2: one summary of why a Resume (Re-arm of a paused campaign) answered 200 without resuming, read
    from the fields the body already carries -- the first failed check's message, or ``campaign_resume``'s
    reason -- so the page reads one field. ``None`` when the campaign resumed. Nothing new is decided."""

    if not isinstance(body, dict):
        return None
    resume = body.get("campaign_resume")
    if isinstance(resume, dict):
        if resume.get("resumed") is not False:
            return None
        return {
            "refused": True,
            "reason_code": RESUME_REFUSED_CAMPAIGN,
            "source_reason_code": resume.get("reason_code"),
            "reason": str(resume.get("reason") or "The campaign did not resume."),
            "failed_step": None,
            "next_action": "campaign_stays_paused_fix_the_reason_then_press_resume",
        }
    if body.get("state") == "armed":
        return None
    failed = None
    for attempt in reversed(body.get("attempts") or []):
        failed = next((step for step in attempt.get("steps") or [] if not step.get("passed")), None)
        if failed is not None:
            break
    return {
        "refused": True,
        "reason_code": RESUME_REFUSED_ARM_NOT_PASSED,
        "source_reason_code": (failed or {}).get("detail", {}).get("reason") if isinstance((failed or {}).get("detail"), dict) else None,
        "reason": str((failed or {}).get("message") or body.get("error") or "The pre-run checks did not pass."),
        "failed_step": (failed or {}).get("name"),
        "next_action": "campaign_stays_paused_fix_the_failed_check_then_press_resume",
    }


def attempt_arm(
    state,
    bfm,
    payload: ArmSequencePayload | None = None,
    *,
    enforce_prerun_signature: bool = True,
) -> tuple[int, dict]:
    """The one Arm-attempt implementation: ``POST /api/arm`` below and
    ``eeg.testing.arm_gate.require_rehearsal_arm`` (the campaign/single
    synthetic-pipeline harness's own Arm-through gate) both call this same
    function -- there is exactly one Arm-attempt code path, HTTP is a thin
    wrapper over it, and the synthetic harness is not a second, parallel
    way to reach ``ArmState.ARMED``.

    Returns ``(status_code, body)`` -- ``body`` is exactly the dict an HTTP
    caller would receive as the JSON response, whichever status code comes
    back. A caller that is not itself an HTTP handler (the testing harness)
    reads ``body["error"]``/the per-step ``message`` fields directly; this
    is the exact same text ``POST /api/arm`` puts in front of an operator.
    """

    payload = payload if payload is not None else ArmSequencePayload()
    readiness_checks = build_readiness_checks(state, bfm)
    eeg_mode, vr_mode = _device_modes(state)

    # Run-check redesign B, phase 4: the step bodies are the module-level gate
    # functions above (shared with the run-check modules); these closures only
    # bind ``state``/``bfm``.
    def _eeg_preflight_check() -> dict:
        return eeg_preflight_gate(state, bfm)

    def _impedance_check() -> dict:
        return impedance_gate(state, bfm)

    def _digest_reverify_check() -> dict:
        return digest_reverify_gate(state)

    if payload.drill_timing and (eeg_mode == "hardware" or vr_mode == "hardware"):
        hardware_device = "EEG" if eeg_mode == "hardware" else "VR"
        return 409, {
            "error": (
                f"drill_timing is not available: the {hardware_device} "
                "device is on hardware source. There is no accelerated "
                "timing on hardware -- only an emulator-backed device "
                "may use drill_timing."
            ),
        }

    # (2nd fix round) a further press while ALREADY
    # Armed must be refused here, before the attempt budget is touched
    # or run_arm_sequence is entered at all. The previous ordering let a
    # further press pass the exhaustion check below, consume a retry
    # attempt, and re-run the whole sequence (including re-running
    # every check) only to have SessionManifestAlreadyFrozen raised from
    # inside run_arm_sequence's own freeze call -- burning the ARM-03
    # retry budget and mis-attributing "checks have failed" to a session
    # that is fine and Armed. Checking the manifest store's own current
    # state first (the same source of truth GET /api/arm already reads)
    # closes the budget-burn, the mis-attribution, and the wasted
    # re-run together, with no attempt consumed and no sequence entered.
    if state.arm_manifest_store.current() is not None:
        return 409, {
            "error": (
                "The pre-run checks have already passed for this session -- "
                "there is nothing to run again."
            ),
        }

    # gate (stage A) Arm refuses server-side unless Pre-run is
    # complete = a current, valid protocol signature for this purpose (Main:
    # scope). Evaluated before the attempt budget is touched (retrying
    # cannot fix an unsigned protocol). The in-process synthetic harness
    # (eeg.testing.arm_gate: private AppState, no Pre-run page to sign)
    # is the only caller that passes enforce_prerun_signature=False.
    if enforce_prerun_signature:
        signature_block = protocol_signature_refusal(state, payload.purpose, "POST /api/arm")
        if signature_block is not None:
            return 409, signature_block

    # Immersive requirement (folded it) Arm needs the NEWEST headset response check record for the
    # CURRENT headset serial and source to show the immersive entry verified
    # and the white screen seen (hardware vs emulator are
    # separate, pattern; identity-bound like; deliberately no
    # expiry), for both purposes. A plain 409 with the fix named, like the
    # other pre-sequence refusals here; evaluated before the attempt budget
    # is touched because retrying cannot fix it. Resume does not repeat it:
    # like the contact gate it is an Arm-time fact, and Resume already
    # refuses a headset serial that differs from the frozen manifest's.
    # Scope: purposes "hardware_system_test" and "main". The in-process
    # synthetic rehearsal harness (purpose="rehearsal", eeg.testing.arm_gate,
    # a private AppState with no Pre-run panel to run the check) is not
    # gated by it.
    #
    # Audit row 5, decision "B" (operator, TV and Main) "Stop
    # requiring it at Arm, as you did for the contact check. Each Run's own
    # headset check at its start becomes the gate." The record verdict is now
    # INFORMATION ONLY (``headset_response_check_advisory`` on the body); the gate
    # is each Run's own wake + verified immersive entry, which aborts the Run
    # before any stimulus (``ProtocolConductor._ensure_immersive_and_settle``).
    # Unchanged: the headset-prepared gate below (a connection fact)
    # and Arm step 6, the signed refresh-settling line (audit row 12).
    immersive_note = headset_response_note(state, payload.purpose, vr_mode)
    headset_response_advisory = (
        _headset_response_advisory(immersive_note) if immersive_note is not None else None
    )

    # headset gate: Arm verifies (never applies) the preparation done at
    # Connect. Plain refusal naming what is missing; before the attempt budget is
    # touched because retrying cannot fix it. Scope: the real Arm path only (the
    # synthetic harness passes enforce_prerun_signature=False).
    # Same scope as the immersive requirement above: Main, hardware system test,
    # or a real (hardware) VR source; emulator rehearsal has no headset to prepare.
    # (headset_gate_in_scope is the shared rule for the other gates)
    headset_block_409 = headset_prepared_refusal(
        state, payload.purpose, vr_mode, enforce=enforce_prerun_signature
    )
    if headset_block_409 is not None:
        return 409, headset_block_409

    # (fix round, ARM-03) the 3-full-press retry budget
    # persists across separate presses on ``state.arm_attempt_budget``
    # (AppState-level, alongside the manifest store) -- a 4th press is
    # refused here, before even building the check callables, rather
    # than resetting on every call the way run_arm_sequence's own
    # internal (per-call) attempt loop does.
    if state.arm_attempt_budget.exhausted:
        return 409, {
            "error": (
                "Readiness checks have failed on all "
                f"{state.arm_attempt_budget.max_attempts} attempts. "
                "A reset is required before they may run again; a campaign "
                "Start or a Resume resets the count."
            ),
        }

    try:
        state.arm_attempt_budget.consume()
    except ArmAttemptsExhausted as exc:
        # Defensive: exhausted is checked immediately above, so this is
        # not reachable in normal operation -- guards against a future
        # caller of this route racing two presses.
        return 409, {"error": str(exc)}

    # stage 1 (docs/coordination/STUDY_CONFIG_DESIGN_2026-09-12.md
    # §d) computed before run_arm_sequence so an invalid on-disk config
    # file is reported as a clean 409, not an uncaught 500, and does not
    # burn an ARM-03 retry attempt on a problem that retrying cannot fix.
    config_fingerprint, config_block = study_config_refusal()
    if config_block is not None:
        return 409, config_block

    # the declared session purpose selects
    # step 8's readiness contract, and is stamped into the frozen
    # manifest's configuration below -- overwriting whatever the caller
    # separately put under "purpose" inside `configuration`, so the
    # manifest always records what Arm actually enforced.
    purpose = payload.purpose
    configuration = dict(payload.configuration)
    configuration["purpose"] = purpose
    # "every run and report produced under it is stamped
    # SYSTEM TEST" -- stamped here into the frozen manifest, the same
    # durable place `purpose` itself is stamped, overwriting whatever the
    # caller separately put under "session_marking". This is the Arm/
    # manifest-layer stamp only; propagating it into a generated results
    # report is `eeg/reports/`-owned and out of this dispatch's
    # scope -- see this dispatch's report.
    #  (Opus, narrow admission-safety pass) `session_marking` used to be set only, never cleared -- a
    # caller could pass `configuration: {"session_marking": "SYSTEM TEST"}`
    # directly on a `purpose="main"` Arm call and it would survive,
    # mislabeling a real run as a system test. It is now set
    # unconditionally, symmetric with how `purpose` itself is always
    # overwritten above: stamped for `hardware_system_test`, cleared for
    # every other purpose regardless of what the caller separately supplied.
    if purpose == "hardware_system_test":
        configuration["session_marking"] = "SYSTEM TEST"
    else:
        configuration.pop("session_marking", None)

    setup_identity_value = _setup_identity(state, bfm)

    # Step 6: the same signed-line read for every source.
    fixed_settling_approval_value = _signed_settling_approval(state, purpose)

    # Arm VERIFIES the headset prepared at Connect (marker + live
    # read-back); it never applies and never restores. The in-process synthetic
    # harness (enforce_prerun_signature=False: private AppState, no operator, no
    # real headset session) is not gated by it. The refusal itself is below,
    # ahead of the attempt budget. The record block is read here and added to
    # the Arm body (additive keys only).
    headset_block = (
        headset_record_block(getattr(state, "quest", None)) if enforce_prerun_signature else None
    )  # (the gate itself is scoped separately, below)

    try:
        result = run_arm_sequence(
            connections_check=readiness_checks["connections"],
            liveness_check=readiness_checks["device_liveness"],
            impedance_check=_impedance_check,
            policy_check=readiness_checks["policy"],
            digest_reverify_check=_digest_reverify_check,
            eeg_preflight_check=_eeg_preflight_check,
            protocol_readiness_check=build_protocol_readiness_check(state, readiness_checks, purpose),
            setup_identity=setup_identity_value,
            signed_protocol=_signed_protocol(state),
            fixed_settling_approval=fixed_settling_approval_value,
            timing_model=resolve_run_timing(drill_timing=payload.drill_timing).to_dict(),
            configuration=configuration,
            config_fingerprint=config_fingerprint,
            manifest_store=state.arm_manifest_store,
            # (fix round, ARM-03) "each time Arm is
            # pressed from the top... consumes one of the 3" (design
            # doc section 9) -- one press is one full attempt at this
            # layer; the persistent, cross-press budget above is what
            # enforces the 3-total cap. run_arm_sequence's own internal
            # max_attempts loop is a separate, per-call concept this
            # route does not use.
            max_attempts=1,
        )
    except SessionManifestAlreadyFrozen as exc:
        # (a) (fix round) a 2nd Arm press while already
        # Armed must be a clean 409, not an uncaught 500 -- Restart is
        # required before a fresh Arm can freeze a new manifest.
        # (2nd fix round) the upfront
        # ``state.arm_manifest_store.current is not None`` check above
        # is what actually prevents re-entering run_arm_sequence on the
        # normal path now -- this except clause is a defensive fallback
        # only, for a manifest that freezes between that check and this
        # call (e.g. a race between two concurrent presses), so it must
        # stay a clean 409 too rather than an uncaught 500.
        # another press holds the session armed -- do NOT restore here.
        return 409, {
            "error": (
                "The pre-run checks have already passed for this session -- "
                "there is nothing to run again."
            ),
            "reason": str(exc),
        }

    if result.state is ArmState.ARMED:
        # ARM-03: a full press that reaches Armed resets the budget --
        # only a run of FAILED presses counts toward the 3-attempt cap.
        state.arm_attempt_budget.reset()

    body = result.to_dict()
    if headset_block is not None:
        # Additive record block (outside the frozen manifest field set).
        body["headset_preparation"] = headset_block
        if result.state is ArmState.ARMED:
            # Durable: the manifest store's sibling (GET /api/arm) and an evidence file.
            if hasattr(state.arm_manifest_store, "set_headset_preparation"):
                state.arm_manifest_store.set_headset_preparation(headset_block)
            persist_arm_headset_preparation(headset_block)
    # Sibling of ``manifest`` (NOT inside the frozen/hashed manifest field
    # set); also kept on the manifest store so GET /api/arm can read it back.
    if result.manifest is not None:
        # Armed: derive from the frozen manifest, not a second live read.
        body["warnings"] = (
            [
                {
                    "code": FIRMWARE_UNKNOWN_WARNING_CODE,
                    "message": FIRMWARE_UNKNOWN_WARNING_MESSAGE,
                }
            ]
            if result.manifest.firmware_version == "UNKNOWN"
            else []
        )
    else:
        body["warnings"] = _arm_warnings(bfm)
    if result.state is ArmState.ARMED:
        state.arm_manifest_store.set_warnings(body["warnings"])
    if headset_response_advisory is not None:
        body["headset_response_check_advisory"] = headset_response_advisory
    return 200, body


def register_arm_routes(app, state, bfm) -> None:
    # Used by /api/arm/resume below (a read-only check, not an Arm attempt);
    # attempt_arm computes its own fresh copy for /api/arm itself, since
    # it must also be callable standalone (eeg.testing.arm_gate) without a
    # route-registration-time readiness_checks closure.
    readiness_checks = build_readiness_checks(state, bfm)

    # One Arm at a time.  attempt_arm runs on a worker thread, so two presses could
    # otherwise run in parallel with check-then-act on the manifest and the attempt
    # budget.  A refused press consumes no budget and is not logged as a failed Arm
    # attempt (the 409 is marked so the refusal logger skips it).
    arm_in_progress = threading.Lock()
    # Read-only view for the campaign's automatic retry: it never works under an Arm.
    state.arm_in_progress = arm_in_progress.locked
    # Phase 5: a campaign Start makes the session itself under this same lock
    # (``eeg.run_start_checks.ensure_pre_run_session``).
    state.arm_lock = arm_in_progress

    async def _rearm_and_resume(rearm, purpose, payload):
        """a paused campaign continues only through a FULL Arm. Refuse (with
        a plain reason, before any attempt budget is spent) when the re-arm would
        change what the campaign started with; otherwise run the same
        ``attempt_arm`` from a clean slate. A failing Arm puts the prior frozen
        session back and leaves the campaign paused; a passing one continues it."""

        # fix664: the re-arm identity builds the full signing content once, on a
        # worker thread (the P7b pattern of GET /api/campaign/status), so the
        # board's stream poll keeps running; it is used exactly where
        # ``refusal`` would have read it (an error is raised there).
        live = None
        if rearm.paused_purpose() == "hardware_system_test" and purpose == "hardware_system_test":
            try:
                live = ("ok", await asyncio.to_thread(rearm.live_identity, purpose))
            except Exception as exc:  # noqa: BLE001 -- raised where it was used before
                live = ("error", exc)
        refusal = rearm.refusal(purpose, live) if live is not None else rearm.refusal(purpose)
        if refusal is not None:
            return JSONResponse(
                status_code=409,
                content={"error": refusal, "reason_code": "rearm_resume_refused"},
            )
        # (methodology: v1.0 sets no Arm attempt limit)
        # each Re-arm of a paused campaign gets a full 3-press budget, so a paused
        # campaign is never left with only End. Only ``state.arm_attempt_budget`` is
        # refilled (as Main's automatic recovery already does,
        # ``campaign_auto_recovery._reset_arm_budget``) never the pair-state pre-check
        # counter, the automatic-retry counters, the placement confirmation or the Main
        # code-change block, all of which refused above when they apply. Plain Arm
        # (nothing paused) keeps the cap.
        budget = getattr(state, "arm_attempt_budget", None)
        if budget is not None:
            budget.reset()
        store = state.arm_manifest_store
        snapshot = store.snapshot()
        store.clear_for_restart()  # the old frozen manifest is superseded by this Arm
        # only this re-arm of a PAUSED hardware-system-test campaign may use the
        # quality-limits record / headset response check made on the campaign's own
        # earlier runtime (empty for Main and for anything else: exact).
        carry = getattr(rearm, "carryover_runtimes", None)
        carried = carry(purpose) if callable(carry) else frozenset()
        try:
            wake_token = RESUME_WAKES_HEADSET.set(True)  # D-1: this Arm wakes the headset first
            try:
                with paused_campaign_carryover(carried):
                    status_code, body = await asyncio.to_thread(attempt_arm, state, bfm, payload)
            finally:
                RESUME_WAKES_HEADSET.reset(wake_token)
        except BaseException:
            if store.current() is None:
                store.restore(snapshot)  # an Arm that raised did not pass either
            raise
        if status_code != 200 or store.current() is None:
            if store.current() is None:
                store.restore(snapshot)
            if rearm.paused_purpose() == "hardware_system_test":
                # Audit rows 10, 12: TEXT only -- a refusal whose named fix is
                # itself refused while paused names the real way on. No gate changes.
                from eeg.rearm_refusal_text import rewrite_paused_rearm_refusal

                body = rewrite_paused_rearm_refusal(status_code, body)
            if status_code == 200:
                body = dict(body)
                body["refusal"] = resume_refusal(body)  # A2: one field the page reads
                return body  # a full attempt that did not reach Armed: campaign stays paused
            return JSONResponse(status_code=status_code, content=body)
        body = dict(body)
        body["campaign_resume"] = await rearm.continue_after_arm()
        refusal = resume_refusal(body)
        if refusal is not None:
            body["refusal"] = refusal  # A2: a refused Resume never reads as "passed"
        return body

    @app.post("/api/arm")
    @log_pre_run_refusals("Arm", "POST /api/arm", inspect_ok=inspect_arm_result)
    async def arm(payload: ArmSequencePayload | None = None):
        if not arm_in_progress.acquire(blocking=False):
            busy = JSONResponse(
                status_code=409,
                content={
                    "error": "The pre-run checks are already in progress -- wait for them to finish.",
                    "reason_code": PRE_RUN_CHECKS_IN_PROGRESS_REASON_CODE,
                },
            )
            busy.not_a_pre_run_refusal = True  # not a failed Arm attempt; see pre_run_refusal_log
            return busy
        try:
            purpose = (payload.purpose if payload is not None else ArmSequencePayload().purpose)
            # The guards every operator-started Arm attempt passes (shared with a
            # campaign Start that makes the session itself, review) a
            # running headset response check, the Main automatic-retry withdrawal
            # (review), an ended Main collection.
            refused = await arm_preamble_refusal(
                state, purpose, withdraw_reason="operator_arm", headset_check_text=_ARM_HEADSET_CHECK_TEXT,
            )
            if refused is not None:
                return refused
            # Event-loop safety: the Arm sequence does blocking work (serial/board
            # commands, ADB, file/record I/O).  Run it on a worker thread so the stream
            # poll loop keeps reading samples; the 2.0 s board_streaming freshness window
            # is unchanged and would otherwise fail on a blocked loop.  What serialises
            # board access: the board's stream claim is taken only by the marker/AUX
            # cycle and register readback (impedance and recovery take no claim; they are
            # kept apart from it by _impedance_running), and the stream poll honours the
            # claim (no destructive read while one is held).  stop, reopen, start and
            # send_board_command do NOT honour the claim: they are fail-closed only (a
            # ledger follow-up).  The running loop is bound so any coroutine the checks
            # schedule shares the app's loop.
            _bind = getattr(bfm, "bind_running_loop", None)
            if callable(_bind):
                _bind()
            rearm = getattr(state, "campaign_rearm", None)
            if rearm is not None and rearm.paused_purpose() is not None:
                # pm224: the Resume of a paused technical-validation campaign needs TV
                # mode; refused before the frozen session or the budget is touched.
                if rearm.paused_purpose() == "hardware_system_test" and (
                    tv_refused := tv_mode.refusal()
                ) is not None:
                    return tv_refused
                return await _rearm_and_resume(rearm, purpose, payload)
            status_code, body = await asyncio.to_thread(attempt_arm, state, bfm, payload)
            if status_code == 200:
                return body
            return JSONResponse(status_code=status_code, content=body)
        finally:
            arm_in_progress.release()

    @app.get("/api/arm")
    async def arm_status():
        manifest = state.arm_manifest_store.current()
        return {
            "armed": manifest is not None,
            "manifest": manifest.to_dict() if manifest is not None else None,
            # Recorded at the Arm that froze the manifest (sibling, outside
            # the manifest) and the live firmware identity for the UI notice.
            "warnings": state.arm_manifest_store.warnings() if manifest is not None else [],
            "headset_preparation": (
                state.arm_manifest_store.headset_preparation() if manifest is not None else None
            ),
            "firmware_identity": _live_firmware_identity(bfm),
        }

    @app.post("/api/arm/resume")
    async def arm_resume():
        manifest = state.arm_manifest_store.current()
        if manifest is None:
            return JSONResponse(
                status_code=409,
                content={
                    "error": (
                        "Resume is not available -- no pre-run checks session "
                        "is frozen."
                    ),
                },
            )
        # Event-loop safety: Resume re-runs gates 1-3, and gate 2's
        # ``vr_focus_status`` is blocking ADB (and waits on ``_ADB_LOCK``). Run the
        # same read-only evaluation on a worker thread, as Arm itself does.
        return await asyncio.to_thread(_arm_resume_readiness_sync, manifest)

    def _arm_resume_readiness_sync(manifest):
        identity = _setup_identity(state, bfm)
        # AUD15-02: the live configuration fingerprint is resolved fresh on
        # every Resume call (never re-derived from the frozen manifest
        # itself, and never skipped) and always passed through, even when
        # ``None`` -- an invalid on-disk config here means the live
        # fingerprint cannot be resolved, which
        # ``evaluate_resume_readiness``/``verify_config_fingerprint_against_
        # manifest`` then correctly evaluates as "missing" and refuses,
        # rather than this route swallowing the error and silently omitting
        # the check the way the pre-fix code did.
        try:
            live_config_fingerprint = study_config.fingerprint()
        except study_config.StudyConfigError:
            live_config_fingerprint = None
        return evaluate_resume_readiness(
            manifest=manifest,
            current_board_identity=identity["board_identity"],
            current_quest_serial=identity["quest_serial"],
            current_firmware_version=identity["firmware_version"],
            current_commit_sha=identity["commit_sha"],
            current_runtime_fingerprint=identity["runtime_fingerprint"],
            current_config_fingerprint=live_config_fingerprint,
            connections_check=readiness_checks["connections"],
            liveness_check=readiness_checks["device_liveness"],
            policy_check=readiness_checks["policy"],
            link_readiness_check=readiness_checks.get("link_readiness"),
            pair_binding={"context": "arm_resume"},
        )

    @app.post("/api/arm/restart")
    async def arm_restart(payload: ArmRestartPayload):
        # review: Restart shares the Arm lock so it cannot interleave with an
        # Arm or a re-arm (it would clear the manifest / reset the budget mid-attempt).
        if not arm_in_progress.acquire(blocking=False):
            busy = JSONResponse(
                status_code=409,
                content={
                    "error": "The pre-run checks are in progress -- wait for them to finish, then press Restart.",
                    "reason_code": PRE_RUN_CHECKS_IN_PROGRESS_REASON_CODE,
                },
            )
            busy.not_a_pre_run_refusal = True
            return busy
        try:
            # fix/dead-ends-20261115: hiding the button is not a server guard. While a
            # campaign is running, Restart (which clears the frozen manifest, refills
            # the budget and restores the headset) is refused by name, changing nothing.
            if (refused := _restart_running_refusal()) is not None:
                return refused
            # Review: an operator Restart withdraws a waiting Main automatic retry
            # before it can refill the Arm budget the operator is resetting.
            await withdraw_main_auto_retry(state, "operator_arm_restart")
            # MINOR-3: the withdrawal can suspend (it awaits a
            # Main retry's cancel), and a campaign or collection may have started in
            # that window: check again before the frozen Arm record is cleared.
            if (refused := _restart_running_refusal()) is not None:
                return refused
            return await _arm_restart_locked(payload)
        finally:
            arm_in_progress.release()

    def _restart_running_refusal():
        rearm = getattr(state, "campaign_rearm", None)
        running = getattr(rearm, "running_refusal", None)
        running_reason = running() if callable(running) else None
        if running_reason is None:
            return None
        return JSONResponse(
            status_code=409,
            content={
                "error": running_reason,
                "reason_code": "arm_restart_refused_campaign_running",
            },
        )

    async def _arm_restart_locked(payload: ArmRestartPayload):
        if not payload.ack_warning:
            return JSONResponse(
                status_code=400,
                content={
                    "error": (
                        "Restart requires an explicit operator acknowledgement "
                        "(ack_warning=true) -- Restart discards the frozen "
                        "session manifest and requires a fresh run of the pre-run checks."
                    )
                },
            )

        # (fix round) renamed
        # ``_archive_partial_session_data`` -- that name claimed a real
        # archival mechanism this route does not actually have. This
        # function resets the pair-state machine's own Restart path
        # (``ProtocolRunManager.restart_pair_state``, ``eeg/protocols.py``
        # -- the same reset ``POST /api/protocols/pair-state/restart``
        # already performs) and logs a session-level event. It does NOT
        # archive any run-data FILES to durable storage.
        #
        # OPEN GAP (flagged, not fixed here)
        # CLAUDE.md section 2 rule 6 requires partial session data be
        # archived, never deleted, on Restart. No such file-archival
        # mechanism exists anywhere in this codebase today -- checked
        # ``eeg/custom_logging.py::archive_log_file`` (archives rotated LOG
        # files only, not run/session data) and found nothing else under
        # ``eeg/research_export/`` or ``eeg/research_provenance.py`` that
        # this route could wire in for session-level partial-data archival.
        # ``eeg/protocols.py::restart_pair_state``'s own docstring already
        # flags the adjacent gap (no attempt-registry incomplete-marking).
        # Building a real archival mechanism is a data-policy question
        # outside this role's authority to invent (CLAUDE.md section 5) --
        # this is reported to as an open gap for a future round.
        def _reset_pair_state_for_restart() -> None:
            state.protocols.restart_pair_state()

        # (b) (fix round) manifest-clearing and pair-state
        # restartability are deliberately decoupled. Before this fix, a
        # pair state that could not restart from its current state (e.g.
        # still Running) raised ``PairStateMachineError`` from inside
        # ``on_restart_fn`` (named ``archive_fn`` before rename) --
        # which ``restart_session`` runs BEFORE clearing the manifest -- so
        # the exception propagated out here, the manifest was left frozen,
        # and the operator had no way to un-arm short of a process restart.
        # The manifest now clears regardless; a pair-state restart failure
        # is reported back as an informational warning, not a blocking 409.
        pair_state_restart_error: str | None = None

        def _reset_pair_state_for_restart_tolerantly() -> None:
            nonlocal pair_state_restart_error
            try:
                _reset_pair_state_for_restart()
            except PairStateMachineError as exc:
                pair_state_restart_error = str(exc)

        restart_session(
            manifest_store=state.arm_manifest_store,
            on_restart_fn=_reset_pair_state_for_restart_tolerantly,
        )
        # ARM-03: Restart clearing the manifest also resets the persistent
        # attempt budget -- a fresh Arm after Restart gets a full 3
        # presses again.
        state.arm_attempt_budget.reset()
        # clear any acquisition purpose (one derived from the previous Arm
        # or a manual or Mock Run selection) so the next Arm can set its own.
        # While a Run/attempt is active the controller refuses and the purpose
        # stays; the next Start then reports the mismatch in plain words.
        try:
            getattr(state, "acquisition_purpose").clear()
        except (AttributeError, RuntimeError):
            pass

        # disarm without a further Run ends the session -- restore the
        # headset (reason "stop"). A pair-state restart refusal (e.g. a Run still
        # Running) means a Run may be live, so leave the headset prepared and say so.
        if pair_state_restart_error is not None:
            headset_restore = {
                "ok": True, "skipped": True, "reason": "stop",
                "message": (
                    "Restore skipped: the pair-state restart was refused "
                    f"({pair_state_restart_error}); the headset stays prepared until the "
                    "session really ends. Press Restart/Disarm again once the Run has stopped."
                ),
            }
        else:
            headset_restore = await asyncio.to_thread(restore_headset, getattr(state, "quest", None), "stop")

        response: dict = {"armed": False}
        if getattr(state, "quest", None) is not None:
            response = attach_headset_restore(response, headset_restore)
        if pair_state_restart_error is not None:
            response["pair_state_restart_warning"] = pair_state_restart_error
        return response


async def withdraw_main_auto_retry(state, reason: str) -> bool:
    """Review: an OPERATOR Arm or Arm Restart cancels a pending Main automatic retry
    (waiting: at once; recovering: told to stop, it never resumes once cancelled). The
    retry's own in-process Arm runs inside ``IN_AUTO_RETRY`` and is left alone. True when
    a cancel was requested. Never raises (an operator press is never blocked by this)."""

    from eeg import campaign_auto_retry as car

    if car.IN_AUTO_RETRY.get():
        return False
    controller = getattr(state, "main_collection_controller", None)
    cancel = getattr(controller, "cancel_auto_retry", None)
    active = getattr(controller, "_retry_active", None)
    if not callable(cancel) or not callable(active):
        return False
    try:
        if not active():
            return False
        await cancel(reason)
    except Exception:  # noqa: BLE001 -- never blocks the operator's press
        return False
    return True


#: ``reason_code`` of an Arm attempt refused because a headset response check is running.
HEADSET_RESPONSE_CHECK_RUNNING_REASON_CODE = "headset_response_check_running"

_ARM_HEADSET_CHECK_TEXT = "A headset response check is running -- wait for it to finish, then press Resume again."


async def arm_preamble_refusal(state, purpose, *, withdraw_reason: str, headset_check_text: str):
    """The guards an operator-started Arm attempt passes before the attempt, in this
    order: ``POST /api/arm``, and a campaign Start that makes the session itself
    (``eeg.routes_campaign``; review). The caller holds the Arm lock.

    1. A running headset response check: the attempt waits for it rather than drive
       the headset underneath it (409 ``headset_response_check_running``, marked
       ``not_a_pre_run_refusal``: nothing ran, nothing failed).
    2. Review: a waiting Main automatic retry is withdrawn (the retry's own Arm
       inside ``IN_AUTO_RETRY``, is left alone).
    3. An ended Main collection refuses (409 ``main_collection_ended``).

    Returns the refusal, or ``None``."""

    check_running = getattr(state, "headset_response_check_running", None)
    if callable(check_running) and check_running():
        busy = JSONResponse(status_code=409, content={
            "error": headset_check_text,
            "reason_code": HEADSET_RESPONSE_CHECK_RUNNING_REASON_CODE})
        busy.not_a_pre_run_refusal = True
        return busy
    await withdraw_main_auto_retry(state, withdraw_reason)
    rearm = getattr(state, "campaign_rearm", None)
    ended = getattr(rearm, "ended_refusal", None)
    if callable(ended) and (text := ended(purpose)) is not None:
        return JSONResponse(status_code=409, content={"reason_code": "main_collection_ended", "error": text})
    return None


__all__ = ["register_arm_routes", "attempt_arm", "arm_preamble_refusal", "withdraw_main_auto_retry"]
