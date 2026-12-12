"""Pre-run validation route — draft.

Wires the six-gate ``PreRunValidation`` sequence
(``eeg/acquisition/pre_run_validation.py``) to the existing checks named in
``docs/coordination/PRE_RUN_FLOW_PROPOSAL_2026-09-06.md`` section 3, rather
than reimplementing any of them:

- Gate 1 "Connections" reuses the same connected/active-source state already
  read by the device status snapshot (``GET /api/devices/state``,
  checkpoint 4) and set by EEG connect and Quest ADB (checkpoints 1, 3, 9).
- Gate 2 "Device liveness" reuses the board-configuration authority
  (checkpoint 5, ``bfm.configuration_status``) and the Quest focus check
  (checkpoint 12, ``state.quest.vr_focus_status``).
- Gate 3 "Policy loaded & approved" reuses the same investigator-approval
  records already read by the Main-experiment readiness block (checkpoints
  22-26), via ``MainExperimentAuthority.status``.
- Gate 6 "Protocol readiness" reuses the Main-experiment readiness block
  itself (checkpoint 29) wholesale, exactly as recommends.
- **Gate 5** is wired (DAY BRIEF, — follow-on to) to
  ``eeg.acquisition.link_readiness.build_d16_preflight_check``, reading the
  same connectivity signals gates 1 and 2 already read
  (``state.device_state_payload`` for EEG/VR link presence
  ``bfm.configuration_status["physical_streaming"]`` for EEG data-stream
  presence — gate 2's own ``liveness_check`` already treats this same field
  as the stream-is-flowing signal). **Reconciled with Arm step 7:** once the link is ready, gate 5 now delegates to
  ``eeg.eeg_preflight.evaluate_eeg_preflight`` (the same real check Arm step
  7 uses) via ``build_d16_preflight_check``'s new ``eeg_preflight_source``
  parameter, wired below as ``eeg_preflight_source``. §9
  (``docs/coordination/D16_PAIR_RECOVERY_DESIGN.md``) already records the
  the rule that there is no separate battery
  check to build — a dead battery reports as connection lost, which link
  readiness already catches — so gate 5 blocking on the link fault alone
  when the link is not ready is unchanged and correct; what changes is that
  gate 5 no longer reports a fixed "not yet available" placeholder once the
  link *is* ready and Arm's own preflight has something real to say. Gate 5
  and Arm step 7 read one check, not two independently-maintained ones, so
  they cannot silently disagree the way they did before this.
- **Gate 4 is RETIRED.** The former boundary-calibration gate, its
  durable record (``calibration.boundary`` in ``config/study_config.yaml``)
  and the per-Run ``boundary_calibration`` readiness check are deleted. The
  server keeps six gate keys and numbers so nothing renumbers; gate 4 is a
  pass-through row (``eeg.acquisition.pre_run_validation``) that never
  blocks and is not shown on the operator page.

Gate 5 can now seal once the link is ready and ``eeg_preflight`` itself
passes -- on hardware today
``eeg_preflight``'s contact and marker/AUX sub-checks never evaluate (no
synchronous pre-Arm path exists yet), so gate 5 still cannot seal on real
hardware in any configuration; see ``eeg/eeg_preflight.py``'s own module
docstring for that note.

**Item 3 (round #2 --.1
"one door, real brake"):** the per-gate check callables built below
(``connections_check``, ``liveness_check``, ``policy_check``,
``protocol_readiness_check``, and the raw
link-readiness fact-check underneath gate 5's always-blocking wrapper) are
now assembled by the module-level ``build_readiness_checks(state, bfm)``
function below rather than being private to ``register_pre_run_routes``.
``eeg.acquisition.continue_readiness`` (the canonical Continue-admission
check both ``eeg/routes_pair_state.py`` and ``eeg/routes_protocols.py`` call
on resume) is built from this exact same function, so the pre-run panel and
Continue's readiness gate can never silently drift apart -- there is one
place that decides what "ready" means, not two independently-maintained
copies. ``register_pre_run_routes`` itself is unchanged in behaviour; it now
just calls ``build_readiness_checks`` instead of building its closures
inline.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import contextvars
import threading

from pathlib import Path

from fastapi import Body, Request
from fastapi.responses import JSONResponse

from eeg.acquisition.link_readiness import build_d16_preflight_check, evaluate_link_readiness
from eeg.eeg_preflight import EEG_RECONNECT_ACTION
from eeg.acquisition.main_experiment import MainExperimentAuthority
from eeg.acquisition.pre_run_validation import PreRunValidation
from eeg.headset_session import headset_unprepared_marker_reason
from eeg.eeg_preflight import (  # noqa: F401 -- _contact_qualification_check reused for the read-only Pre-run contact-check step below
    _contact_qualification_check,
    evaluate_eeg_preflight_poll,
    evaluate_setup_evidence_applicability,
)
from eeg.hardware_system_test_qc import (
    HardwareSystemTestQCError,
    propose_refresh_settling_duration,
    read_hardware_qc_thresholds,
)
from eeg.investigator_validation import InvestigatorValidationError, approval_record_digest_refusal
from eeg.operational_qc.contact_then_record import quality_limits_operation_snapshot
from eeg.runtime_carryover import paused_campaign_carryover
from eeg.operational_qc.qc_record import live_device_identity
from eeg.runtime_fingerprint import runtime_currency_matches
from eeg.preregistration_qc import ALIASING_HYPOTHESIS
from eeg.pre_run_refusal_log import log_pre_run_refusals
from eeg import study_config as study_config_module
from eeg.page_snapshot import SharedSnapshot, install_mutation_revision, path_identity, recording_phase
from eeg.pre_run_readiness import VALID_PURPOSES
from eeg.protocol_signing import one_content_build_per_evaluation
from eeg.study_config import OPERATIONAL_QC_THRESHOLD_PLACEHOLDER_SOURCE
from eeg.study_config import OPERATIONAL_QC_THRESHOLD_SOURCE
from eeg.study_config import StudyConfigError
from eeg.study_config import fingerprint as study_config_fingerprint
from eeg.study_config import load as load_study_config
from eeg.study_config import operational_qc_threshold_record_refusal
import vr.refresh_response_check as refresh_response_check_module
from vr.refresh_response_check import (
    D50Progress,
    HeadsetResponseCheckError,
    headset_identity as headset_response_identity,
    find_latest_attempt,
    find_latest_headset_response_check,
    _software_identity as headset_response_software_identity,
    last_successful_duration_s,
    run_headset_response_check_in_immersive,
)
from vr.immersive_check_routes import (
    HeadsetCheckLocks,
    headset_run_active_reason,
    make_send_exit,
    run_holding_lock,
)


def device_sources(state) -> tuple[str, str]:
    """The one place that reads (eeg_source, quest_source) off live device
    state as plain ``"hardware"``/``"emulator"``/``"none"`` strings.

    the Pre-run purpose selector needs to know
    whether both sources are real hardware, without duplicating this
    detection in the front end's JS. This is the same read
    ``build_step8_protocol_readiness_check`` already does (previously a
    private closure there) -- factored out here so both that function and
    ``register_pre_run_routes`` below call one shared reader, not two
    independently-maintained copies.
    """

    return (
        state.eeg_device.state.active_source.value,
        state.vr_device.state.active_source.value,
    )


#: its own hard-coded input-type-per-purpose mapping (J6 fix-
#: forward on; comment corrected, second -- MINOR, not blocking). Two of the three entries
#: mirror exactly what ``eeg/routes_protocols.py`` itself hard-codes at its
#: own Start call sites: ``input_type="watermelon_phantom"`` for the
#: MAIN_EXPERIMENT start routes, ``input_type="synthetic_fixture"`` for the
#: PIPELINE_TEST confirm route. The third, ``TECHNICAL_VALIDATION ->
#: watermelon_phantom``, has NO matching hard-coded call site in
#: ``routes_protocols.py`` -- a TECHNICAL_VALIDATION Run through the
#: generic Start path (``eeg.protocol_start_service``) gets whatever
#: ``input_type`` the operator supplied, or a fallback of
#: ``synthetic_fixture``/``human_or_other`` depending on ``use_emulators``,
#: never a hard-coded ``watermelon_phantom``. That third entry is
#: therefore a deliberate, fail-closed convention for a purpose that has no
#: hard-coded Start ``input_type`` to mirror, not a mirror itself: it can
#: only make the derived ``input_type`` here diverge from what a
#: TECHNICAL_VALIDATION Run actually recorded, which refuses the
#: boundary-scan path (falls through to the setup-scan path) rather than
#: manufacturing a false match -- ``scientific_purpose`` is still matched
#: exactly and independently, so this entry cannot by itself cause a false
#: "applicable". ``input_type`` itself is an operator-supplied Start-payload
#: field in the generic case and is genuinely not knowable before Start for
#: a purpose this mapping does not cover -- an unmapped purpose (or no
#: purpose selected yet) yields ``None``, which
#: ``_contact_qualification_check`` treats as "cannot verify input_type",
#: refusing the boundary-scan path rather than accepting a partial match.
_BOUNDARY_INPUT_TYPE_BY_PURPOSE: dict[str, str] = {
    "MAIN_EXPERIMENT": "watermelon_phantom",
    "TECHNICAL_VALIDATION": "watermelon_phantom",
    "PIPELINE_TEST": "synthetic_fixture",
}


def boundary_contact_lookup_kwargs(state, bfm) -> dict:
    """(OF-07)/ (OF-15)/J6: the optional
    ``eeg.eeg_preflight._contact_qualification_check`` keyword arguments
    that let it (a) try ``eeg.protocol_execution.boundary_contact``'s
    pending shared boundary scan before falling back to the per-connection
    setup contact record -- "Arm reads the latest applicable scan...
    either a Pre-run setup scan (if applicable) or the first boundary
    scan once collection has started" -- and (b) fall back further, within
    the setup-scan path itself, to the identity-keyed lookup so a real
    reconnect does not lose a still-current setup contact record.

    ``base_dir`` comes from ``state.protocols.base_dir`` (the same durable
    per-workspace directory ``eeg.protocol_execution.boundary_contact``
    itself is keyed on -- read-only here, never written). ``hypothesis_
    name`` is this study's one fixed hypothesis constant (Experiment 1 has
    exactly one hypothesis; see ``eeg.preregistration_qc.
    ALIASING_HYPOTHESIS``). ``config_fingerprint`` is
    ``eeg.study_config.fingerprint``, the same value
    ``eeg/routes_arm.py``'s own Start-side config-fingerprint binding
    already uses. Degrades to all-``None`` (falls straight through to the
    setup-scan path, unchanged) if ``state.protocols`` is absent (a bare
    test double) or the study config cannot be read -- this lookup must
    never itself become a new way for Arm's contact gate to fail closed
    for a reason unrelated to contact.

``scientific_
    purpose`` is read from ``state.acquisition_purpose.status`` -- the
    Pre-run purpose selector, already selected before Arm is ever
    pressed, so this is a real, verified fact, not a guess.
    ``input_type`` is DERIVED from that same purpose via
    :data:`_BOUNDARY_INPUT_TYPE_BY_PURPOSE` (``None`` for an unmapped or
    unselected purpose) rather than invented -- see that mapping's own
    comment for why. ``setup_contact_
    live_identity``/``setup_contact_config_fingerprint`` are the
    identity facts (``eeg.operational_qc.qc_record.live_device_identity``)
    and the same ``config_fp`` above, letting the setup-scan path find a
    record across a reconnect by identity, not only by the (ephemeral)
    current connection.
    """

    base_dir = getattr(getattr(state, "protocols", None), "base_dir", None)
    try:
        config_fp = study_config_fingerprint()
    except Exception:  # noqa: BLE001 -- degrade to no boundary-scan lookup, not a new failure mode
        config_fp = None
    try:
        scientific_purpose = getattr(state, "acquisition_purpose", None)
        scientific_purpose = (
            scientific_purpose.status().get("purpose") if scientific_purpose is not None else None
        )
    except Exception:  # noqa: BLE001 -- degrade to no boundary-scan lookup, not a new failure mode
        scientific_purpose = None
    input_type = _BOUNDARY_INPUT_TYPE_BY_PURPOSE.get(str(scientific_purpose or "").upper())
    try:
        live_identity = live_device_identity(state, bfm)
    except Exception:  # noqa: BLE001 -- degrade to no identity-keyed fallback, not a new failure mode
        live_identity = None
    # Between-sittings check: a "sitting" contact record counts at step 7 only
    # for the re-arm of the paused campaign it was taken. Unknown -> None
    # which makes a sitting record fail closed (never pass by default).
    try:
        rearm = getattr(state, "campaign_rearm", None)
        paused_campaign_id = rearm.paused_campaign_id() if rearm is not None else None
    except Exception:  # noqa: BLE001 -- fail closed for sitting records only
        paused_campaign_id = None
    return {
        "boundary_contact_base_dir": base_dir,
        "boundary_contact_hypothesis_name": ALIASING_HYPOTHESIS,
        "boundary_contact_config_fingerprint": config_fp,
        "boundary_contact_input_type": input_type,
        "boundary_contact_scientific_purpose": scientific_purpose,
        "setup_contact_live_identity": live_identity,
        "setup_contact_config_fingerprint": config_fp,
        "paused_campaign_id": paused_campaign_id,
    }


def build_readiness_checks(state, bfm) -> dict:
    """Build the shared readiness check callables.

    Returns a dict with keys ``connections``, ``device_liveness``,
    ``policy``, ``protocol_readiness``, ``link_readiness``
    (the raw link-only fact-check, used by Continue's own admission
    decision -- see ``link_readiness_check`` below), ``d16_preflight``
    (gate 5's own display wrapper -- reconciled with Arm step 7's
    ``eeg_preflight`` check: it now
    seals once the link is ready and ``eeg_preflight`` itself passes,
    rather than never sealing). There is no ``boundary_calibration`` key
    any more.

    Every check is re-derived fresh on every call -- nothing here is cached
    across calls, so a caller that evaluates readiness once per Continue
    attempt always sees live state, never a stale snapshot from an earlier
    attempt or an earlier Pause (item 3(b)'s "Pause invalidates any prior
    readiness evidence" is satisfied by this function never caching
    anything to invalidate in the first place).
    """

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

    def main_live_identity() -> dict:
        """ (Opus) the live
        board/Quest/firmware/commit/rate/channel facts, re-derived fresh on
        every call like every other check here -- fed to
        :func:`eeg.study_config.operational_qc_threshold_record_refusal`/
        :func:`eeg.study_config.operational_qc_threshold_authority` so a QC
        threshold record's own ``device_identity`` is actually compared
        against what is live right now, not only its declared ``source``
        label."""

        return live_device_identity(state, bfm)

    def connections_check() -> dict:
        """Gate 1 — same connectivity state as checkpoints 1, 3, 9."""

        payload = state.device_state_payload()
        eeg = payload.get("eeg") or {}
        vr = payload.get("vr") or {}
        eeg_ok = bool(eeg.get("connected")) and eeg.get("active_source") in {
            "hardware",
            "emulator",
        }
        vr_ok = bool(vr.get("connected")) and vr.get("active_source") in {
            "hardware",
            "emulator",
        }
        if eeg_ok and vr_ok:
            return {
                "passed": True,
                "message": "EEG board and Quest headset are both reachable.",
                "detail": {"eeg": eeg, "vr": vr},
            }
        missing = []
        if not eeg_ok:
            missing.append("EEG board is not reachable")
        if not vr_ok:
            missing.append("Quest headset is not reachable")
        action = EEG_RECONNECT_ACTION if not eeg_ok else "Retry Quest connection"
        return {
            "passed": False,
            "message": "; ".join(missing),
            "action": action,
            "detail": {"eeg": eeg, "vr": vr},
        }

    def liveness_check() -> dict:
        """Gate 2 — same liveness state as checkpoints 5, 11, 12."""

        board = bfm.configuration_status()
        board_source = board.get("source")
        board_ok = (
            not board.get("recovery_required")
            and (
                board_source == "emulator"
                or (
                    board_source == "hardware"
                    and bool(board.get("physical_streaming"))
                    and bool((board.get("configuration") or {}).get("known"))
                )
            )
        )

        try:
            focus = state.quest.vr_focus_status()
        except Exception as exc:  # pragma: no cover - defensive, mirrors other routes
            focus = {"status": "error", "message": str(exc)}
        quest_ok = str(focus.get("status")) == "ok"
        # Pre-run step 2 (connect-both-devices): a real headset only counts once
        # Connect has prepared it (marker only; emulator is out of scope).
        unprepared = headset_unprepared_marker_reason(state) if quest_ok else None
        if unprepared:
            quest_ok = False
            focus = {**focus, "message": unprepared}

        if board_ok and quest_ok:
            return {
                "passed": True,
                "message": "EEG channel configuration is acknowledged; Quest is live.",
                "detail": {"board": board, "quest_focus": focus},
            }
        missing = []
        if not board_ok:
            # follow-up: a real board whose configuration is known and not
            # under recovery fails here only because its stream is stopped; say so.
            stream_stopped = (
                board_source == "hardware"
                and not board.get("recovery_required")
                and bool((board.get("configuration") or {}).get("known"))
                and not board.get("physical_streaming")
            )
            missing.append(
                board.get("recovery_reason")
                or ("EEG stream not running" if stream_stopped else "Board configuration not yet confirmed")
            )
        if not quest_ok:
            missing.append(focus.get("message") or "Headset has lost focus")
        action = "Recover configuration" if not board_ok else "Re-check headset"
        return {
            "passed": False,
            "message": "; ".join(str(item) for item in missing),
            "action": action,
            "detail": {"board": board, "quest_focus": focus},
        }

    def policy_check() -> dict:
        """Gate 3 — approvals read directly from ``config/study_config.yaml``
        (migration stage 1) for ``impedance_measurement_method`` and
        ``phantom_contact_policy``; ``technical_validation_set`` is unchanged
        for stage 1 (it moves to ``config.load`` at stage 2).

        ``operational_qc_thresholds`` normally comes from the real,
        human-authored hardware threshold authority
        (``authority.get("threshold_authority")`` -- as
        this is itself sourced from ``config/study_config.yaml``'s
        ``operational_qc_thresholds`` provenance fields via
        ``MainExperimentAuthority.status``/
        ``eeg.study_config.operational_qc_threshold_authority``, with no
        fallback to the legacy investigator-validation/record_refs path
        this gate used before). ("rehearsal-only quality thresholds: yes") adds
        one additive fallback: when that real authority is absent, an
        emulator-derived rehearsal threshold set
        (``config/study_config.yaml``'s
        ``operational_qc_thresholds.rehearsal``, ``source: emulator``) may
        satisfy this approval instead -- but ONLY when both device sources
        (EEG and VR) are emulator. If either device source is hardware, the
        rehearsal set is refused outright with a specific plain-English
        line, never silently accepted and never silently treated as if it
        were the real hardware set (the hardware `thresholds` block, still
        null/unapproved at this stage, is completely untouched by this
        fallback either way).

        (operator recorded category-1 decision
        option A) the hardware
        `thresholds` block may now carry a same-method PLACEHOLDER set
        tagged `source: assumed` (never a hardware measurement) instead of
        being all-null. `operational_qc_threshold_authority` already
        refuses to treat that as the real authority (its own `source` check),
        so `threshold_authority_ok` stays False exactly as it did for the
        all-null state -- this gate additionally reads the raw config
        `source` field directly to give a specific plain-English refusal
        line for it, the same way it already does for the rehearsal-on-
        hardware case just above, rather than falling through to the
        generic "absent" message."""

        eeg_source, quest_source = main_device_sources()
        # `live_identity` must be threaded through THIS
        # `.status` call too, not only `protocol_readiness_check`'s below
        # -- `threshold_authority_ok` derived here gates whether the
        # `record_refusal` check further down even runs at all (it is
        # nested inside `if not threshold_authority_ok`), so a relabelled
        # record that clears this call unchecked would never reach that
        # more specific refusal message.
        authority = main_authority().status(
            eeg_source=eeg_source, quest_source=quest_source,
            live_identity=main_live_identity(),
        )
        both_emulator = eeg_source == "emulator" and quest_source == "emulator"
        try:
            config = load_study_config()
            config_approvals = config["approvals"]
            rehearsal = config["operational_qc_thresholds"]["rehearsal"]
            qc_source = config["operational_qc_thresholds"]["source"]
            config_error: str | None = None
        except StudyConfigError as exc:
            config_approvals = {}
            rehearsal = None
            qc_source = None
            config_error = str(exc)

        threshold_authority = authority.get("threshold_authority")
        threshold_authority_ok = threshold_authority not in (None, "absent")
        # the rehearsal fallback is
        # additive -- it must apply only "when the real authority is absent"
        # (this function's own docstring), so it is gated on
        # `not threshold_authority_ok` too, not just `both_emulator`. Without
        # this, a real authority present on an all-emulator rehearsal session
        # would still be reported as if the emulator set were what satisfied
        # the approval (`operational_qc_thresholds_rehearsal.applied: True`),
        # mislabelling provenance even though the gate's pass/fail outcome
        # itself was unaffected either way (a real authority already passes
        # `threshold_authority_ok` on its own).
        rehearsal_ok = bool(
            rehearsal is not None and both_emulator and not threshold_authority_ok
        )

        approvals = {
            "operational_qc_thresholds": threshold_authority,
            "operational_qc_thresholds_rehearsal": (
                {"source": "emulator", "applied": True} if rehearsal_ok
                else {"source": "emulator", "applied": False} if rehearsal is not None
                else None
            ),
            "phantom_contact_policy": config_approvals.get("phantom_contact_policy"),
            "impedance_measurement_method": config_approvals.get("impedance_measurement_method"),
            "technical_validation_set": authority.get("technical_validation_set"),
        }
        missing = []
        if not threshold_authority_ok and not rehearsal_ok:
            if qc_source == OPERATIONAL_QC_THRESHOLD_PLACEHOLDER_SOURCE:
                # the hardware thresholds are a same-method
                # PLACEHOLDER (never a hardware measurement) -- refused with
                # its own plain-English line, mirroring the rehearsal-on-
                # hardware refusal immediately below rather than falling
                # through to the generic "absent" message.
                missing.append(
                    "Operational QC thresholds are ASSUMED placeholder values, "
                    "not measured — they cannot be used for hardware or "
                    "Main-experiment readiness. Replace them from the "
                    "technical-validation session."
                )
            elif qc_source == OPERATIONAL_QC_THRESHOLD_SOURCE and (
                record_refusal := operational_qc_threshold_record_refusal(
                    config if config_error is None else None,
                    eeg_source=eeg_source,
                    live_identity=main_live_identity(),
                )
            ):
                # (stage 2) `source: technical_validation`
                # but the `record` pointer's digest no longer matches the live
                # file it names (or is missing) -- the operational-QC record
                # fingerprint refusal.
                # Checked BEFORE the generic rehearsal-on-hardware branch below
                # (rehearsal is populated in every real config, so that generic
                # branch would otherwise always win and this specific,
                # more-actionable message would be unreachable whenever
                # hardware is active) -- same "specific line ahead of the
                # generic one" precedent the ASSUMED-placeholder branch above
                # already set.
                missing.append(record_refusal)
            elif rehearsal is not None and not both_emulator:
                missing.append(
                    "Rehearsal-only QC thresholds cannot be used with hardware "
                    "— the study thresholds have not been measured yet."
                )
            else:
                missing.append("Approved operational QC thresholds are absent")
        if config_error is not None:
            missing.append(f"Study configuration is invalid: {config_error}")
        else:
            if not (approvals["phantom_contact_policy"] or {}).get("approved"):
                missing.append("Approved watermelon-phantom contact policy is absent")
            elif digest_refusal := approval_record_digest_refusal(
                "phantom_contact_policy", approvals["phantom_contact_policy"]
            ):
                # AUD15-04: the boolean above is on record, but the approval
                # line's pinned record_digest no longer matches its
                # referenced record's live digest -- checked separately, and
                # only once the boolean itself has already passed, so this
                # gate's message stays specific ("approved, but the record
                # changed") rather than falling back to the generic "absent"
                # line for an approval that IS present.
                missing.append(digest_refusal)
            if not (approvals["impedance_measurement_method"] or {}).get("approved"):
                missing.append("Approved impedance measurement method is absent")
            elif digest_refusal := approval_record_digest_refusal(
                "impedance_measurement_method", approvals["impedance_measurement_method"]
            ):
                missing.append(digest_refusal)
        if not missing:
            return {
                "passed": True,
                "message": "Required policy approvals are on record for this session.",
                "detail": approvals,
            }
        return {
            "passed": False,
            "message": "; ".join(missing),
            "action": "Go to approvals",
            "detail": approvals,
        }

    def link_status_source() -> dict:
        """Gate 5's link-readiness input — the same connectivity signals
        gates 1 and 2 already read, not new QC logic (item 5, follow-on to
        item 64). ``eeg_node_present``/``vr_present`` reuse gate 1's
        connected-and-on-a-real-source test; ``eeg_stream_present`` reuses
        gate 2's own ``physical_streaming`` field.
        """

        payload = state.device_state_payload()
        eeg = payload.get("eeg") or {}
        vr = payload.get("vr") or {}
        board = bfm.configuration_status()
        return {
            "eeg_node_present": bool(eeg.get("connected"))
            and eeg.get("active_source") in {"hardware", "emulator"},
            "eeg_stream_present": bool(board.get("physical_streaming")),
            "vr_present": bool(vr.get("connected"))
            and vr.get("active_source") in {"hardware", "emulator"},
        }

    def eeg_preflight_source() -> dict:
        """Gate 5's real preflight input, once the link is ready --
        reconciled with Arm step 7.
        Re-derives ``eeg_mode`` fresh on every call, the same shape every
        other gate check here uses.
        """

        # / session 11: a page poll only REPORTS -- the physical marker/AUX
        # stop-check-restart cycle runs only inside Arm step 7.
        eeg_mode, _quest_mode = main_device_sources()
        return evaluate_eeg_preflight_poll(
            bfm, eeg_mode,
            investigator_validation=getattr(state, "investigator_validation", None),
            **boundary_contact_lookup_kwargs(state, bfm),
        )

    d16_preflight_check = build_d16_preflight_check(
        link_status_source, eeg_preflight_source
    )

    def link_readiness_check() -> dict:
        """The raw, honest link-only fact-check --
        *not* the fuller gate-5 wrapper above, which also folds in ``eeg_preflight``'s contact and
        marker/AUX sub-checks once the link is ready. Used only by the
        canonical Continue-admission check
        (``eeg.acquisition.continue_readiness``), never by the pre-run
        panel: Continue's own admission decision cares about the one thing
        that matters for resuming an already-running session -- is the
        link actually up right now -- not about a full from-scratch
        preflight (contact qualification, a fresh marker probe) that is
        Arm's and gate 5's concern, not Continue's. See the PR description
        for why Continue does not inherit gate 5's fuller check.
        """

        return evaluate_link_readiness(**link_status_source())

    def protocol_readiness_check() -> dict:
        """Gate 6 — the Main-experiment readiness block itself (checkpoint 29).

        D-WALK-7: reads ``MainExperimentAuthority.provisional_status`` -- the same
        acquisition-cursor view the Main collection controller gates every Run on
        (``eeg.routes_protocols`` ``collection_authority_status``) -- so an earlier Run
        that is safely acquired and only awaits its SD card no longer refuses the next
        Run with "Current slot has an unresolved attempt". Every other blocker, and an
        active or uncertain attempt on the acquisition slot, still refuses; with no
        slot left to acquire the start is refused too. An authority without
        ``provisional_status`` keeps the formal ``status``, as the controller does.
        PM pm174: this is the ONE filter (``provisional_status``, whose safely-acquired
        earlier-slot states come from ``AttemptRegistry.provisional_acquisition_projection``);
        no second state list is kept here."""

        eeg_source, quest_source = main_device_sources()
        authority_service = main_authority()
        provisional_status = getattr(authority_service, "provisional_status", None)
        read_status = provisional_status if callable(provisional_status) else authority_service.status
        authority = read_status(
            eeg_source=eeg_source, quest_source=quest_source,
            live_identity=main_live_identity(),
        )
        blockers = list(authority.get("blocking_reasons") or [])
        if not blockers and authority.get("start_allowed", True) is False:
            blockers = ["Main collection authority is not ready"]
        if not blockers:
            return {
                "passed": True,
                "message": "Protocol is ready.",
                "detail": authority,
            }
        return {
            "passed": False,
            "message": "; ".join(str(item) for item in blockers),
            "action": "Review protocol readiness",
            "detail": authority,
        }

    return {
        "connections": connections_check,
        "device_liveness": liveness_check,
        "policy": policy_check,
        "protocol_readiness": protocol_readiness_check,
        "link_readiness": link_readiness_check,
        "d16_preflight": d16_preflight_check,
        "live_identity": main_live_identity,
    }


def build_step8_protocol_readiness_check(
    state,
    *,
    main_protocol_readiness_check,
    purpose: str,
    live_identity: dict | None = None,
):
    """Arm step 8 (``protocol_readiness``, gate 6), purpose-branched
**One implementation, dispatched on ``purpose``
    -- never a second/parallel Arm code path:**

    - ``purpose == "main"``: delegates to exactly the pre-existing,
      completely unchanged Gate 6 / Main-lock check
      (``main_protocol_readiness_check``, i.e.
      ``MainExperimentAuthority.status``, the same callable
      ``build_readiness_checks(state, bfm)["protocol_readiness"]`` already
      returns) -- byte-for-byte the same blockers a purpose="main" Arm
      attempt required. Nothing about the Main lock itself, or
      steps 1-7, changes for this branch.
    - ``purpose == "rehearsal"``: **never calls ``MainExperimentAuthority``
      at all.** Requires (a) both device sources to be the emulator, (b)
      the rehearsal-tagged operational-QC threshold set
      (``config/study_config.yaml``'s ``operational_qc_thresholds.rehearsal``,
      the same block Gate 3's own rehearsal fallback reads) to be present.
      (the emulator boundary-calibration record requirement is gone
      the signed refresh-settling line is Arm step 6's own concern.) Because this branch never reads or
      can satisfy a single Main-lock blocker (real hardware on both
      sources, the signed technical-validation set, preregistration freeze,
...), a rehearsal-purposed attempt cannot become Main-eligible
      through this check -- see ``tests/test_arm_sequence.py`` /
      ``tests/test_routes_arm.py`` for the direct invariant test, and
      ``eeg/routes_arm.py``'s module docstring for the purpose-vocabulary
      mapping this deliberately does NOT reuse
      (``eeg.contracts.purpose.AcquisitionPurpose``).
    - ``purpose == "hardware_system_test"``
**never calls ``MainExperimentAuthority`` either**
      -- exactly like ``"rehearsal"``, this branch cannot satisfy a single
      Main-lock blocker, so it can never become Main-eligible. Requires
      (a) both device sources to be real hardware, (b) the current study
      phase (``state.experiment1_study_state.current["study_phase"]``
      read-only -- never written here) to be ``development`` or
      ``technical_validation``, never any later phase, (c) a captured
      hardware-tagged operational-QC-threshold record
      (``eeg.hardware_system_test_qc.read_hardware_qc_thresholds`` --
      digest-verified against its own pointer, the same fingerprint
      discipline every other durable record here uses), and (d) an approved
      signed refresh-settling duration. The "steps 6 and 7
      must pass for real on hardware -- no emulator sealing" is enforced at
      requirement (a) (both sources must be real hardware for step 8 to
      pass at all) plus at the QC-capture step itself
      (``eeg.hardware_system_test_qc.capture_hardware_qc_thresholds``
      refuses an emulator-sourced sample outright).
    - any other value: fails closed, naming the bad value, rather than
      silently defaulting to either branch.

    Takes the already-built gate 6 / gate 4 callables as parameters (rather
    than calling ``build_readiness_checks`` itself) so a caller that has
    already built ``readiness_checks = build_readiness_checks(state, bfm)``
    once (``eeg/routes_arm.py`` does, at route-registration time) is not
    made to build it a second time per Arm press -- and so this function
    stays a thin dispatcher over the one existing readiness-check builder,
    not a second entry point into it.

    Callers stamp the same resolved ``purpose`` into the frozen session
    manifest themselves (``eeg/routes_arm.py``) -- this function only
    decides whether step 8 passes, it does not touch the manifest.
    """

    def _rehearsal_check() -> dict:
        eeg_source, quest_source = device_sources(state)
        both_emulator = eeg_source == "emulator" and quest_source == "emulator"
        blockers: list[str] = []
        if not both_emulator:
            blockers.append(
                "Rehearsal requires both the EEG and Quest sources to be "
                "the emulator"
            )
        config_error: str | None = None
        rehearsal = None
        try:
            config = load_study_config()
            rehearsal = config["operational_qc_thresholds"]["rehearsal"]
        except StudyConfigError as exc:
            config_error = str(exc)
        if config_error is not None:
            blockers.append(f"Study configuration is invalid: {config_error}")
        elif rehearsal is None:
            blockers.append("Rehearsal-tagged operational QC thresholds are absent")
        detail = {
            "purpose": "rehearsal",
            "eeg_source": eeg_source,
            "quest_source": quest_source,
            "rehearsal_thresholds": rehearsal,
        }
        if blockers:
            return {
                "passed": False,
                "message": "; ".join(blockers),
                "action": "Review rehearsal readiness",
                "detail": detail,
            }
        return {
            "passed": True,
            "message": (
                "Rehearsal protocol readiness is satisfied (emulator-only; "
                "the Main lock is never evaluated)."
            ),
            "detail": detail,
        }

    def _hardware_system_test_check() -> dict:
        eeg_source, quest_source = device_sources(state)
        both_hardware = eeg_source == "hardware" and quest_source == "hardware"
        blockers: list[str] = []
        if not both_hardware:
            blockers.append(
                "Hardware system test requires both the EEG and Quest "
                "sources to be real hardware"
            )
        study_phase: str | None = None
        try:
            study_phase = state.experiment1_study_state.current().get("study_phase")
        except Exception as exc:  # noqa: BLE001 -- fail-closed, name the study-state failure
            blockers.append(f"Study-state authority is unreadable: {exc}")
        else:
            if study_phase not in {"development", "technical_validation"}:
                blockers.append(
                    "Hardware system test is only permitted in the "
                    "development or technical-validation study phase "
                    f"(current phase: {study_phase!r})"
                )
        hardware_qc: dict | None = None
        qc_error: str | None = None
        try:
            #  (Opus, narrow admission-safety
            # pass) `read_hardware_qc_thresholds` itself now
            # refuses a non-`technical_validation`-sourced or
            # identity-mismatched record; `live_identity` is threaded
            # through here so that comparison actually has live facts to
            # check, the same way every other consumer of
            # `validate_qc_threshold_record` already does.
            hardware_qc = read_hardware_qc_thresholds(live_identity=live_identity)
        except HardwareSystemTestQCError as exc:
            qc_error = str(exc)
        if qc_error is not None:
            blockers.append(qc_error)
        elif hardware_qc is None:
            blockers.append(
                "Hardware-tagged operational QC thresholds are absent -- "
                "capture them from Preparation first"
            )
        # The proposal is re-derived from the fixed config and current
        # device sources. This purpose-specific reader requires the approved
        # value and source pair to match; it never substitutes for the
        # canonical Main ``refresh_settling`` approval.
        #
        # Enforced only when an investigator_validation service is actually
        # wired (the same "absent service degrades the check away" pattern
        # eeg.acquisition.main_experiment.MainExperimentAuthority already
        # uses for its own settling_approval blocker) -- a bare state double
        # with no investigator_validation attribute at all is untouched by
        # this gate.
        investigator_validation = getattr(state, "investigator_validation", None)
        settling_proposal = None
        approved_settling_s = None
        if investigator_validation is not None:
            settling_proposal = propose_refresh_settling_duration(
                eeg_source=eeg_source, quest_source=quest_source,
            )
            approved_settling_s = investigator_validation.approved_hardware_system_test_refresh_settling_duration(
                proposal=settling_proposal,
            )
            if approved_settling_s is None:
                blockers.append("Approved refresh settling duration is absent")
        detail = {
            "purpose": "hardware_system_test",
            "eeg_source": eeg_source,
            "quest_source": quest_source,
            "study_phase": study_phase,
            "hardware_qc_thresholds": hardware_qc,
            "refresh_settling_proposal": settling_proposal,
            "approved_refresh_settling_s": approved_settling_s,
        }
        if blockers:
            return {
                "passed": False,
                "message": "; ".join(blockers),
                "action": "Review hardware system test readiness",
                "detail": detail,
            }
        return {
            "passed": True,
            "message": (
                "Hardware system test protocol readiness is satisfied "
                "(real hardware; never Main-eligible; stamped SYSTEM TEST)."
            ),
            "detail": detail,
        }

    def _check() -> dict:
        if purpose == "main":
            return main_protocol_readiness_check()
        if purpose == "rehearsal":
            return _rehearsal_check()
        if purpose == "hardware_system_test":
            return _hardware_system_test_check()
        return {
            "passed": False,
            "message": (
                f"Unknown session purpose {purpose!r} -- must be 'main', "
                "'rehearsal' or 'hardware_system_test'."
            ),
            "action": "Set a valid session purpose before the pre-run checks",
            "detail": {"purpose": purpose},
        }

    return _check


def setup_evidence_applicability(state, bfm) -> dict:
    """(OF-15)/J6: the applicability verdict + concrete reason for the
    three kinds of setup evidence names -- quality-limits, timing
    setup contact -- for the ``/api/pre-run-validation`` response
    ("the response also carries the applicability verdict and reason for
    each record... not just a pass/fail boolean").

    Every comparison here is identity-based, via
    ``eeg.eeg_preflight.evaluate_setup_evidence_applicability`` --
    board/headset/software identity and the study config fingerprint --
    never a connection or a clock: "Loss or re-establishment of a
    connection does not invalidate them. No clock expiry."
    (verbatim).

    Scoped to the ``hardware_system_test`` purpose's own quality-limits
    (``eeg.hardware_system_test_qc.read_hardware_qc_thresholds``) and
    timing (``propose_refresh_settling_duration``/investigator approval)
    records -- these are the two setup-evidence readers this dispatch's
    owned files (``eeg/routes_pre_run.py``) have a clean accessor for; the
    general ``purpose=main`` operational-QC-threshold record lives behind
    ``eeg.study_config``'s own internal pointer/digest check
    (``_operational_qc_record_check``), which does not expose a plain
    "give me the raw record" reader, and the general capture route lives
    in ``eeg/routes_diagnostics_calibration_qc.py`` (SOFTWARE-owned, not
    this dispatch's file). Flagged for a follow-on dispatch rather than
    reached into here.

    **Known limitation, flagged rather than silently assumed**: the
    operational-QC-threshold record schema
    (``eeg.operational_qc.qc_record.RECORD_KEYS``) does not itself carry a
    ``config_fingerprint`` field, so the quality-limits verdict below
    compares only board/headset/software identity, not config fingerprint
    -- there is nothing recorded to compare the live fingerprint against.
    Adding that field is a schema change to a file outside this dispatch's
    owned paths (``eeg/operational_qc/qc_record.py``) and is flagged here,
    not made.
    """

    eeg_source, quest_source = device_sources(state)
    live_identity = live_device_identity(state, bfm)
    try:
        live_config_fp = study_config_fingerprint()
    except Exception:  # noqa: BLE001 -- degrade to "no comparison", never a new failure
        live_config_fp = None

    quality_limits: dict[str, Any] = {"applicable": None, "reason": "No quality-limits record captured yet."}
    try:
        record = read_hardware_qc_thresholds(live_identity=live_identity)
    except HardwareSystemTestQCError as exc:
        quality_limits = {"applicable": False, "reason": str(exc)}
    else:
        if record is not None:
            quality_limits = evaluate_setup_evidence_applicability(
                record.get("device_identity"), live_identity,
                recorded_config_fingerprint=None,  # not tracked by this record schema -- see docstring
                live_config_fingerprint=live_config_fp,
            )

    settling_proposal = propose_refresh_settling_duration(eeg_source=eeg_source, quest_source=quest_source)
    investigator_validation = getattr(state, "investigator_validation", None)
    timing: dict[str, Any]
    approved_settling_s = None
    approval_reader = getattr(
        investigator_validation, "approved_hardware_system_test_refresh_settling_duration", None,
    )
    if approval_reader is None:
        timing = {
            "applicable": None,
            "reason": "No investigator-validation authority is wired.",
        }
    else:
        try:
            approved_settling_s = approval_reader(proposal=settling_proposal)
        except Exception as exc:  # noqa: BLE001 -- degrade to "no comparison", never a new failure
            timing = {"applicable": None, "reason": f"Refresh-settling approval could not be read: {exc}"}
        else:
            if approved_settling_s is not None:
                timing = {"applicable": True, "reason": None}
            else:
                timing = {
                    "applicable": False,
                    "reason": (
                        "no longer current — no approved refresh-settling duration "
                        "matches the current device sources/config"
                    ),
                }

    try:
        contact_result = _contact_qualification_check(
            bfm, eeg_source,
            investigator_validation=investigator_validation,
            **boundary_contact_lookup_kwargs(state, bfm),
        )
    except Exception as exc:  # noqa: BLE001 -- degrade to "no comparison", never a new failure
        contact_result = {
            "passed": False,
            "message": f"Setup contact applicability could not be evaluated: {exc}",
            "detail": {},
        }
    setup_contact = {
        "applicable": bool(contact_result.get("passed")),
        "reason": None if contact_result.get("passed") else contact_result.get("message"),
        "contact_scan_source": (contact_result.get("detail") or {}).get("contact_scan_source"),
    }

    return {
        "quality_limits": quality_limits,
        "timing": timing,
        "setup_contact": setup_contact,
    }


class _SingleFlightEvaluation:
    """At most one Pre-run validation evaluation in flight (review).

    The Pre-run page and the seals overview poll ``GET /api/pre-run-validation``
    every 5 s. Each evaluation can block for the length of an ADB call (gate 2's
    ``vr_focus_status``; the runner's own timeout is 30 s) and waits on the
    process-wide ``_ADB_LOCK``. One thread per poll let a hung ADB stack polls up
    in the loop's default executor until it was full, and Arm's and the headset
    restore's own ``asyncio.to_thread`` calls then queued behind them.

    Evaluations therefore run on ONE dedicated worker thread (never the default
    executor). A poll shares an evaluation for the same ``purpose`` only while
    that evaluation is still QUEUED -- it will start after the poll arrived, so
    its result is as fresh as the poll's own would have been. A poll that arrives
    while one is already RUNNING queues the next one (shared by later polls)
    instead: a running evaluation may have read state before the poll arrived,
    and the page refreshes right after "Connect both devices", a disconnect and a
    quality-limits press and must see what those left. So every result began
    after its poll arrived, exactly as before; per purpose there is at most one
    running and one queued, all on the one thread; polls that never overlap are
    unchanged. The evaluation itself (``evaluate``) is the same read-only call as
    before, run with the caller's context exactly as ``asyncio.to_thread`` would.
    """

    def __init__(self, evaluate) -> None:
        self._evaluate = evaluate
        self._executor = concurrent.futures.ThreadPoolExecutor(
            max_workers=1, thread_name_prefix="pre-run-validation"
        )
        self._lock = threading.Lock()
        self._in_flight: dict[str, concurrent.futures.Future] = {}

    def _release(self, purpose: str, future: concurrent.futures.Future) -> None:
        with self._lock:
            if self._in_flight.get(purpose) is future:
                del self._in_flight[purpose]

    def _shared_future(self, purpose: str) -> concurrent.futures.Future:
        with self._lock:
            future = self._in_flight.get(purpose)
            # Not yet started (PENDING -> RUNNING is one-way): it starts after now.
            if future is not None and not future.running() and not future.done():
                return future
            context = contextvars.copy_context()
            future = self._executor.submit(context.run, self._evaluate, purpose)
            self._in_flight[purpose] = future
        # Outside the lock: on an already-finished future the callback runs here.
        future.add_done_callback(lambda done, purpose=purpose: self._release(purpose, done))
        return future

    async def __call__(self, purpose: str):
        # shield: one poll's cancellation (a closed page) never cancels the
        # evaluation other polls are sharing.
        inner = asyncio.wrap_future(self._shared_future(purpose))
        # A cancelled poll leaves ``inner`` with no awaiter; retrieve its outcome so an
        # evaluation error is not also logged as "Future exception was never retrieved".
        inner.add_done_callback(lambda done: done.cancelled() or done.exception())
        return await asyncio.shield(inner)


#: fix 3: the Pre-run validation and headset-check answers are shared by every page for at
#: most this long while no Run records (a press bumps the revision, so its page sees the
#: result at once).
PRE_RUN_DISPLAY_SHARE_S = 1.0


# Audit row 20: the Pre-run contact row's answer while a campaign is paused.
CONTACT_CHECK_NOT_NEEDED_WHILE_PAUSED = (
    "Not needed while the campaign is paused: each Run checks electrode contact at its start. "
    'To continue, press "Resume" on the Campaign page.'
)


# Audit row 5, decision "B" (operator, TV and Main) what the
# Pre-run headset response check row is for now. Arm no longer needs the record;
# signing still does (it supplies the signed waiting time; audit row 12 unchanged).
HEADSET_CHECK_ARM_ROLE = (
    "Not needed by the pre-run checks: each Run checks the headset at its start. "
    "Signing (step 5) still needs a passing check: it gives the waiting time you sign."
)


def register_pre_run_routes(app, state, bfm) -> None:
    checks = build_readiness_checks(state, bfm)
    # the run now includes the verified immersive entry and the
    # white-screen check (the separate Headset immersive check and its
    # routes are removed). One lock keeps two presses from driving the
    # headset at once, and one server-held progress object lets a reloaded
    # or second browser see the stage and the n/12 changes.
    headset_locks = HeadsetCheckLocks()
    d50_progress = D50Progress()
    # Arm reads this and refuses while the check drives the headset (an Arm press
    # during a check with nothing paused; the check is refused while paused).
    state.headset_response_check_running = headset_locks.response.locked

    # fix 3 (PM pm385/pm389): the polled reads below are display snapshots
    # (eeg.page_snapshot): built off the loop, encoded on a worker thread, shared
    # by every page, held while a Run records. Arm runs its own gates fresh.
    from eeg.routes_run_page import readiness_display_revision

    install_mutation_revision(app)

    @app.get("/api/pre-run-validation")
    async def pre_run_validation_status(request: Request, purpose: str = "main"):
        """(brief, "Pre-run owns the experiment")
        ``?purpose=main|rehearsal|hardware_system_test`` (default ``"main"``,
        matching the request shape byte-for-byte) scopes gate 6 to
        the *same* evaluator Arm's own step 8 already uses --
        ``build_step8_protocol_readiness_check`` -- rather than a second,
        independently-maintained readiness rule for the Pre-run page. This
        never reuses a stale evaluator instance across requests: a fresh
        dispatcher is built per call, exactly as every other gate here is
        re-derived from live state on every poll (see this module's own
        "Seal expiry" note in ``tests/test_pre_run_validation_route.py``).

        The response also carries ``purpose`` (the value evaluated),
        ``both_sources_hardware`` (true only when the EEG and VR sources are
        both ``"hardware"`` right now -- the one fact the front end needs to
        decide whether ``main``/``hardware_system_test`` may be offered at
        all, so the front end never re-derives source-type detection of its
        own), and ``hardware_system_test_available`` (wired: true only when ``both_sources_hardware`` is true AND the
        current study phase -- read-only, from
        ``state.experiment1_study_state.current`` -- is ``development``
        or ``technical_validation``. This is the OFFER gate only, i.e.
        "should the front end let the operator select this purpose at
        all" -- it does not itself mean step 8 will pass; the QC-threshold
        capture and refresh-settling requirements
        ``build_step8_protocol_readiness_check``'s hardware_system_test
        branch also checks are evaluated separately, on the actual Arm/
        pre-run-validation attempt, exactly like ``main``'s own Main-lock
        blockers are.
        """

        # Event-loop safety (session 13e) this poll (every 5 s from the
        # Pre-run page and the seals overview) does blocking device I/O -- gate 2's
        # ``state.quest.vr_focus_status`` is ``adb devices -l`` plus ``adb shell
        # dumpsys vrfocus``, and it waits on the process-wide ``_ADB_LOCK`` while any
        # other caller (Arm's headset verification) holds it -- plus record/config
        # file reads. Run on the loop it stopped the EEG stream reader polling the
        # board for seconds. The same synchronous evaluation runs on a worker
        # thread, exactly as Arm's ``attempt_arm`` already runs these same gate
        # callables; it is read-only and its result is unchanged. At most one
        # evaluation is in flight; overlapping polls share it (review
        # ``_SingleFlightEvaluation``). fix 3: the answer is a shared display
        # snapshot (``validation_display``), encoded on a worker thread.
        return await validation_display.respond(request, purpose)

    def _pre_run_validation_status_sync(purpose: str) -> dict:
        # while a technical-validation campaign is PAUSED, its own earlier quality-limits record
        # and headset check stay valid for re-arming and re-signing THAT campaign (eeg.runtime_carryover;
        # empty for Main, rehearsal and any other state). The gates shown here are judged inside the same
        # scope Arm and the signing service already use, so the page does not block on a record the
        # re-arm would accept.
        rearm = getattr(state, "campaign_rearm", None)
        carry = getattr(rearm, "carryover_runtimes", None)
        try:
            carried = carry(purpose) if callable(carry) else frozenset()
        except Exception:  # noqa: BLE001 -- unreadable campaign state carries nothing (exact)
            carried = frozenset()
        with paused_campaign_carryover(carried):
            return _pre_run_validation_status_inner(purpose)

    def _pre_run_validation_status_inner(purpose: str) -> dict:
        eeg_source, quest_source = device_sources(state)
        both_sources_hardware = eeg_source == "hardware" and quest_source == "hardware"
        try:
            study_phase = state.experiment1_study_state.current().get("study_phase")
        except Exception:  # noqa: BLE001 -- unavailable study-state authority degrades to "not offered"
            study_phase = None
        hardware_system_test_available = both_sources_hardware and study_phase in {
            "development",
            "technical_validation",
        }
        step8_check = build_step8_protocol_readiness_check(
            state,
            main_protocol_readiness_check=checks["protocol_readiness"],
            purpose=purpose,
            live_identity=checks["live_identity"](),
        )
        validation = PreRunValidation(
            connections_check=checks["connections"],
            liveness_check=checks["device_liveness"],
            policy_check=checks["policy"],
            protocol_readiness_check=step8_check,
            d16_preflight_check=checks["d16_preflight"],
        )
        result = validation.status()
        result["purpose"] = purpose
        result["both_sources_hardware"] = both_sources_hardware
        result["hardware_system_test_available"] = hardware_system_test_available
        # (OF-15)/J6: applicability verdict + reason for reusable setup
        # evidence, not just each gate's own pass/fail boolean -- see
        # setup_evidence_applicability's own docstring for scope.
        result["evidence_applicability"] = setup_evidence_applicability(state, bfm)
        # shared progress of the contact-then-record press, so a
        # reloaded or second browser sees "channel n/16 -> recording" too.
        result["quality_limits_operation"] = quality_limits_operation_snapshot()
        return result

    def _pre_run_validation_one_signing_build(purpose: str) -> dict:
        # fix 3 follow-up: one Protocol content build serves this whole
        # evaluation (it was about 19). Display only: Arm runs its gates itself.
        with one_content_build_per_evaluation():
            return _pre_run_validation_status_sync(purpose)

    pre_run_validation_evaluation = _SingleFlightEvaluation(_pre_run_validation_one_signing_build)

    async def build_validation_display(purpose: str):
        return 200, await pre_run_validation_evaluation(purpose)

    def validation_display_revision(_purpose) -> tuple:
        manifest = getattr(getattr(state, "arm_manifest_store", None), "current", None)
        return (
            readiness_display_revision(state),
            repr(device_sources(state)),
            id(manifest()) if callable(manifest) else None,
            getattr(bfm, "connection_identity", None),
        )

    validation_display = SharedSnapshot(
        "pre-run-validation",
        build_validation_display,
        key=validation_display_revision,
        recording=lambda: recording_phase(state),
        share_s=PRE_RUN_DISPLAY_SHARE_S,
        # Only the known purposes are kept; any other value is answered fresh (fix 3, F6).
        variants=VALID_PURPOSES,
    )

    @app.get("/api/pre-run/contact-check")
    async def pre_run_contact_check_status():
        """("the operator path is the only path")
        read-only contact-check status for the Pre-run checklist.

        Reuses Arm step 3's own evaluator
        (``eeg.eeg_preflight._contact_qualification_check``) against the
        latest durable contact record for the CURRENT connection, judged
        against the frozen phantom contact policy -- never a second,
        independently-maintained verdict. This route builds no new
        evaluation logic; it only exposes the same check Arm already runs.

        **Narrower than it might read** (corrected on
MINOR) this route and gate 5/``eeg_preflight_source``
        thread the SAME boundary-scan/ identity-keyed lookup
        kwargs (``boundary_contact_lookup_kwargs``) through and so agree
        with each other -- but ``eeg/routes_arm.py``'s literal Arm-PRESS
        call site (``attempt_arm``'s ``_impedance_check``, step 3 -- the
        one path used by both HTTP and ``eeg.testing.arm_gate``) does
        **not** pass these kwargs, so it reads only the exact-connection
        setup record, not the boundary scan or the identity
        fallback this route and gate 5 can also. This is fail-CLOSED
        (the Arm press is stricter, never looser), so it is not a safety
        gap, but it means this route and the literal Arm button can
        disagree post-Run-1: this route may report contact qualified from
        the boundary scan while the Arm press itself still asks for a
        fresh setup scan. Wiring ``routes_arm.py``'s call site the same way
        is a named follow-up, not done in this PR.

        The actual contact-check RUN action remains
        ``POST /api/impedance`` (``eeg/routes_board.py``) -- the same
        "Check All" scan the EEG Flightdeck's own button already calls.
        This route is read-only and never triggers a measurement itself.

        Returns ``{"done": bool, "message": str, "action": str | None,
        "detail": {...}}`` -- ``action`` is Arm step 3's own server-authored
        next action (and is ``None`` when the check passes); it is never
        reworded or inferred by this route. The
        ``detail`` carries the full sixteen-channel readout and the frozen
        policy's own limits (``detail.channels``, ``detail.policy``,
        ``detail.failed_channels``) whenever a complete record exists, the
        exact same ``detail`` shape Arm step 3 itself returns.

        J6: this now threads the same boundary-scan
        lookup gate 5 uses (``boundary_contact_lookup_kwargs``) through, so
        this status route and gate 5's own ``eeg_preflight_source`` agree
        on which scan is "the latest applicable scan" and never silently
        disagree about source (``detail.contact_scan_source``:
        ``"boundary_scan_d47"`` vs ``"setup_scan"``) -- see the correction
        above: this agreement is between this route and gate
        5, not between this route and the literal Arm-press call site.

        Audit row 20 (dead-ends plan) while a campaign is
        paused, Arm and Re-arm need no contact record and the next Run
        scans its own contact at its start, so this route offers no action and
        says plainly what to press instead (``required: False``,
        ``paused: True``). An unreadable campaign state falls back to the
        ordinary answer below.
        """

        try:
            rearm = getattr(state, "campaign_rearm", None)
            paused = rearm.paused_purpose() if rearm is not None else None
        except Exception:  # noqa: BLE001 -- unreadable campaign state: the ordinary row
            paused = None
        if paused is not None:
            return {
                "done": False,
                "required": False,
                "paused": True,
                "message": CONTACT_CHECK_NOT_NEEDED_WHILE_PAUSED,
                "action": None,
                "detail": {"contact_status": "not_needed_paused"},
            }

        eeg_source, _quest_source = device_sources(state)
        result = _contact_qualification_check(
            bfm, eeg_source,
            investigator_validation=getattr(state, "investigator_validation", None),
            **boundary_contact_lookup_kwargs(state, bfm),
        )
        return {
            "done": bool(result.get("passed")),
            "message": result.get("message"),
            "action": result.get("action"),
            "detail": result.get("detail") or {},
        }

    def headset_display_revision(_variant) -> tuple:
        try:
            serial = state.vr_device.state.hardware_identifier
        except AttributeError:
            serial = None
        boot = getattr(state, "backend_boot_identity", None)
        return (
            serial,
            path_identity(Path(refresh_response_check_module.DEFAULT_RECORD_ROOT) / str(serial)) if serial else None,
            path_identity(study_config_module.ACTIVE_CONFIG_PATH),
            getattr(boot, "boot_runtime_fingerprint", None),
            getattr(boot, "boot_source_commit", None),
            bool(headset_locks.response.locked()),
            bool(d50_progress.active()),
        )

    async def build_headset_display(_variant):
        # fix 3: every file read of this status (records, the study
        # configuration fingerprint) runs on a worker thread, not the loop.
        return 200, await asyncio.to_thread(_headset_response_check_status_sync)

    headset_display = SharedSnapshot(
        "headset-response-check",
        build_headset_display,
        key=headset_display_revision,
        recording=lambda: recording_phase(state),
        # The running check's n/12 progress and elapsed time move each second.
        share_s=PRE_RUN_DISPLAY_SHARE_S,
    )

    @app.get("/api/pre-run/headset-response-check")
    async def pre_run_headset_response_check_status(request: Request):
        """(operator) read-only status for the Pre-run "Headset response
        check" step -- reports the latest durable record for the CURRENTLY
        connected headset (``vr.refresh_response_check.
        find_latest_headset_response_check``), never triggers a measurement
        itself. The actual check RUN action is
        ``POST /api/pre-run/headset-response-check`` below, matching the
        read/run split the contact-check routes above already use.

        Returns ``{"done": bool, "record": {...} | None, "running": {...} |
        None, "last_failure": {...} | None}``. ``running`` is
        the server-held progress of a run executing right now - stage
        ``changes_done`` of ``changes_total``, elapsed seconds and the
        estimate taken from the last successful check's duration (``null``
        estimate = "no estimate yet") - so a reloaded or second browser sees
        it too. ``last_failure`` names the stage the newest attempt stopped
        at when that attempt is an incomplete record. ``done`` is
        true only when a record exists for the current headset identity, it
        is not blocked, AND it is complete -- a blocked record is real
        evidence (it is returned in ``record``) but is never reported as
        "done", and neither is an incomplete record (``"complete": False`` real-headset fix) a real headset that failed
        partway through the twelve-change sequence writes a partial record
        with the measurements it did collect, and that partial record must
        never be read back as a passed check just because it happens to
        have no ``"blocked"`` key."""

        return await headset_display.respond(request)

    def _headset_response_check_status_sync() -> dict:
        quest_serial = None
        try:
            quest_serial = state.vr_device.state.hardware_identifier
        except AttributeError:
            quest_serial = None
        if not quest_serial:
            quest_serial = headset_response_identity(state).get("quest_serial")
        # Item 3: a check is bound to the study-config
        # fingerprint it was measured. The quality-limits press
        # changes that fingerprint, so a check recorded before it is "not
        # current" and is never reported as done.
        try:
            live_config_fp = study_config_fingerprint()
        except Exception:  # noqa: BLE001 -- no fingerprint = nothing to compare
            live_config_fp = None
        # Same software-commit fact signing compares (protocol_signing.py
        # ``find_latest_headset_response_check(software_identity=...)``).
        live_software = headset_response_software_identity(state)
        record = find_latest_headset_response_check(
            quest_serial, software_identity=live_software, config_fingerprint=live_config_fp
        )
        not_current = None
        if record is None:
            older = find_latest_headset_response_check(quest_serial)
            if older is not None and not older.get("blocked"):
                # the software counts as changed only when the runtime
                # fingerprint differs (or the stored record has none).
                software_changed = not runtime_currency_matches(
                    (older.get("software_identity") or {}).get("runtime_fingerprint"),
                    live_software.get("runtime_fingerprint"),
                )
                stored_fp = older.get("config_fingerprint")
                config_changed = (
                    live_config_fp is not None and stored_fp is not None and stored_fp != live_config_fp
                )
                if software_changed or config_changed:
                    what = []
                    if config_changed:
                        what.append("the study configuration changed after this check "
                                    "(for example when the recording-quality limits were set)")
                    if software_changed:
                        what.append("the software version changed after this check")
                    not_current = {
                        "reason": (
                            "No longer current \u2014 " + " and ".join(what) + ". "
                            "Run the headset response check again."
                        ),
                        "measured_at": older.get("measured_at"),
                    }
        # the running stage and n/12 changes are server-held, so
        # a reloaded or second browser sees the same run. The estimate is the
        # duration of the last successful check ("no estimate yet" when none).
        running = d50_progress.snapshot(last_successful_duration_s(quest_serial))
        if running is None and headset_locks.response.locked():
            running = {"stage": "starting", "changes_done": 0, "changes_total": 7,
                       "started_at": None, "elapsed_s": None, "estimated_total_s": None,
                       "estimated_remaining_s": None, "estimated_finish_at": None}
        # The newest attempt of any kind: if it is an incomplete record, the
        # stage it stopped at is shown even after a page reload.
        attempt = find_latest_attempt(quest_serial)
        last_failure = None
        if attempt is not None and attempt.get("complete", True) is not True:
            last_failure = {
                "failed_stage": attempt.get("failed_stage"),
                "error": attempt.get("error"),
                "measured_at": attempt.get("measured_at"),
                "changes_measured": len(attempt.get("measurements") or []),
            }
        return {
            "done": bool(record) and record.get("complete", True) and not record.get("blocked"),
            "record": record,
            "not_current": not_current,
            "running": running,
            "last_failure": last_failure,
            "arm_role": HEADSET_CHECK_ARM_ROLE,
        }

    @app.post("/api/pre-run/headset-response-check")
    @log_pre_run_refusals("Headset response check", "POST /api/pre-run/headset-response-check")
    async def run_pre_run_headset_response_check():
        """runs the headset-only response check -- drives the twelve
        refresh-rate changes (``vr.refresh_response_check.
        HEADSET_RESPONSE_CHECK_SEQUENCE_HZ``) over the existing DevTools/ADB
        refresh-rate path (``state.quest.set_page_refresh_rate``) and reads
        back the headset's own reported settle for each change (the same
        session-1 method used, now automated as a routine Pre-run
        step). Writes a durable record regardless of outcome (blocked or
        not) and refuses with 409 when the slowest measured settle exceeds
        the cap, naming the value in the error -- never silently
        proceeding with an oversized exclusion window.

         (real-headset fix) a real Quest 2 can fail
        partway through the twelve-change sequence (no verified immersive
        session, a DevTools/ADB forward failure, no report from the page
        within the bounded window -- all
        :class:`vr.browser_devtools.DevToolsError`, itself a
        ``RuntimeError``). ``run_headset_response_check`` now catches this
        as :class:`vr.refresh_response_check.HeadsetResponseSequenceFailed`
        (a :class:`HeadsetResponseCheckError` subclass), writes whatever
        measurements were collected before the failure as an explicit
        incomplete record, and re-raises with that record attached
        (``exc.partial_record``) rather than letting the underlying
        ``DevToolsError`` propagate as a bare, undiagnosable 500. This
        handler returns that partial record alongside the plain-English,
        stage-naming error message so an operator (and Thursday's hardware
        session) sees exactly which stage failed, not just "internal server
        error".

        Hardware session 7 (operator: "Pre-run should
        be self-contained") on the real Quest every press used to answer 409
        "no verified immersive session", because nothing on Pre-run left one
        open. The check now enters a verified immersive session itself, with
        the SAME entry every Run uses, runs the twelve changes, and leaves with
        the page-level exit -- see :func:`vr.refresh_response_check.
        run_headset_response_check_in_immersive`. If preparation or entry
        fails, no refresh-rate change is sent; the 409 ``error`` and the
        incomplete record's ``failed_stage`` name that stage plainly. Refused
        (409, ``reason: "run_active"``) while a protocol run, campaign or
        sandbox session is active, and (409, ``reason: "already_running"``)
        while another press is running. (The old
        ``set_page_refresh_rate is None`` refusal is removed: it could never
        fire on the real QuestService.)

the run also includes the white-screen check (the
        separate Headset immersive check is removed) verified immersive
        entry -> white-screen check -> the twelve changes ->
        page-level exit. A failure names its stage in ``failed_stage`` and in
        the ``error`` text.

        This is a real command sent over the USB cable to the Quest 2
        (keep-awake, immersive entry/exit, refresh-rate changes) -- permitted
        at any time without fresh hardware-session consent
        (``CLAUDE.md`` section 2, rule 3); it never powers, plugs or unplugs
        the device and never touches the EEG board."""

        # Refused while an Arm is in progress (it drives the headset too). Refused while
        # a campaign is paused (TV and Main):, a paused campaign keeps its signed
        # protocol and resumes on the same hardware (operator).
        arm_busy = getattr(state, "arm_in_progress", None)
        if callable(arm_busy) and arm_busy():
            return JSONResponse(
                status_code=409,
                content={
                    "error": "The pre-run checks are in progress; the Headset response check cannot run now.",
                    "reason": "arm_in_progress",
                },
            )
        active_reason = headset_run_active_reason(state)
        if active_reason is not None:
            from eeg.rearm_refusal_text import (
                PAUSED_SAME_HARDWARE_MAIN_TEXT,
                PAUSED_SAME_HARDWARE_TEXT,
            )

            rearm = getattr(state, "campaign_rearm", None)
            try:
                paused = rearm.paused_purpose() if rearm is not None else None
            except Exception:  # noqa: BLE001 -- unreadable: the plain refusal below
                paused = None
            if paused is not None:
                same_hardware = PAUSED_SAME_HARDWARE_MAIN_TEXT if paused == "main" else PAUSED_SAME_HARDWARE_TEXT
                error = "The campaign is paused; the Headset response check cannot run now. " + same_hardware
            else:
                error = (
                    "A protocol run, campaign or sandbox session is active; the Headset "
                    "response check cannot run now."
                )
            return JSONResponse(
                status_code=409,
                content={
                    "error": error,
                    "reason": "run_active",
                    "detail": active_reason,
                },
            )
        if not headset_response_identity(state).get("quest_serial"):
            return JSONResponse(
                status_code=409,
                content={
                    "error": (
                        "No headset identity (serial) is known yet, so the headset response "
                        "check cannot be recorded. Connect the headset (step 2) first."
                    ),
                    "reason": "no_headset_identity",
                },
            )
        mine = headset_locks.response
        if not mine.acquire(blocking=False):
            return JSONResponse(
                status_code=409,
                content={"error": "A headset response check is already running.", "reason": "already_running"},
            )
        try:
            send_exit = make_send_exit(state, asyncio.get_running_loop())
        except BaseException:
            if mine.locked():
                mine.release()
            raise
        try:
            # review: the worker thread owns and releases the lock
            # so a cancelled handler never frees it while the headset is
            # still being driven.
            record = await run_holding_lock(
                mine, run_headset_response_check_in_immersive, state.quest, state=state, send_exit=send_exit,
                progress=d50_progress,
            )
        except HeadsetResponseCheckError as exc:
            content = {"error": str(exc)}
            partial_record = getattr(exc, "partial_record", None)
            failed_stage = getattr(exc, "failed_stage", None)
            if partial_record is not None:
                content["record"] = partial_record
            if failed_stage is not None:
                content["failed_stage"] = failed_stage
            partial_record_error = getattr(exc, "partial_record_error", None)
            if partial_record_error is not None:
                content["partial_record_error"] = partial_record_error
            return JSONResponse(status_code=409, content=content)
        if record.get("blocked"):
            return JSONResponse(
                status_code=409,
                content={"error": record.get("block_message"), "record": record},
            )
        return {"done": True, "record": record}

    @app.post("/api/pre-run/hardware-system-test/qc-thresholds")
    @log_pre_run_refusals("Quality-limits capture", "POST /api/pre-run/hardware-system-test/qc-thresholds")
    async def capture_hardware_system_test_qc_thresholds(payload: dict = Body(default={})):
        """(operator) the quality-limits record is
        only valid when its 30 s recording is made immediately after a fresh
        16-channel contact check, as ONE server-side operation. This route
        and ``POST /api/diagnostics/operational-qc/capture-thresholds`` both
        run :func:`eeg.routes_diagnostics_calibration_qc.run_quality_limits_capture`
        -- no route accepts an earlier contact record or an already-recorded
        sample for this capture (a ``sample_path`` in the request is refused
        with 422, because a sample recorded earlier cannot have been taken
        right after this press's contact check).

        Replaces the "capture from an already-recorded sample file" and
        the "require an existing passing contact scan" with the single
        operation; the recording length stays the frozen value, the
        policy values are untouched.
        """

        if isinstance(payload, dict) and payload.get("sample_path") not in (None, ""):
            return JSONResponse(
                status_code=422,
                content={
                    "error": (
                        "'sample_path' is no longer accepted: the quality-limits "
                        "recording is made by this press itself, right after its own fresh "
                        "contact check. No earlier recording can be used."
                    )
                },
            )
        # Lazy import: the diagnostics module imports this one.
        from eeg.routes_diagnostics_calibration_qc import run_quality_limits_capture

        status, body = await run_quality_limits_capture(state, bfm)
        return JSONResponse(status_code=status, content=body) if status != 200 else body

    @app.get("/api/pre-run/hardware-system-test/qc-thresholds/progress")
    async def get_hardware_system_test_qc_thresholds_progress():
        """shared server-side progress of the contact-then-record
        press (channel n of 16, then the recording, with an elapsed clock and
        an ETA), readable by a reloaded or second browser. Read-only."""

        return quality_limits_operation_snapshot()

    @app.get("/api/pre-run/hardware-system-test/qc-thresholds")
    async def get_hardware_system_test_qc_thresholds():
        """part (b) the fifteen configured values (rows 1-15 of the sixteen quality limits), as captured
        read-only, digest-verified against their own pointer -- for the
        front end to render; this route builds no new UI itself.

`read_hardware_qc_thresholds` now also refuses a
        record whose own declared `source` is not `technical_validation`,
        or whose device identity does not match the live setup
        (`live_identity`, threaded through here the same way every other
        consumer of `validate_qc_threshold_record` already does) -- this
        display route never renders values its own admission gate would
        itself refuse."""

        try:
            record = read_hardware_qc_thresholds(live_identity=live_device_identity(state, bfm))
        except HardwareSystemTestQCError as exc:
            content = {"error": str(exc)}
            if getattr(exc, "record_on_file", None):  # PM pm107: display only; still 409
                content["record_on_file"] = exc.record_on_file
            return JSONResponse(status_code=409, content=content)
        if record is None:
            return {"available": False}
        return {"available": True, **record}

    @app.get("/api/pre-run/hardware-system-test/refresh-settling-proposal")
    async def get_hardware_system_test_refresh_settling_proposal():
        """Return the fixed config value and self-report provenance.

        The helper deliberately does not inspect the retired boundary-
        calibration measurement path.
        """

        eeg_source, quest_source = device_sources(state)
        return propose_refresh_settling_duration(eeg_source=eeg_source, quest_source=quest_source)
