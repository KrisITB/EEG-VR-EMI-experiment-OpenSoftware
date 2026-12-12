"""the Run-start doors take the ACQUISITION purpose from the PRE-RUN
purpose frozen at Arm.

    rehearsal -> PIPELINE_TEST
    hardware_system_test -> TECHNICAL_VALIDATION (QC-only, never scientific/Main)
    main -> MAIN_EXPERIMENT (dedicated Main start only)

``start_protocol_use_case`` is the one door every Experiment-1 Start converges
on (plain Start, campaign Runs incl. Continue/Resume, mock Run, dedicated Main
start, technical recording), so :func:`apply_frozen_purpose` is called from
there and no path can skip it. The frozen value is read from the Arm session
manifest, never from client input. No Main gate is touched: this module never
activates Main; only the dedicated Main routes do, after ``prepare_start``.
"""

from __future__ import annotations

from fastapi.responses import JSONResponse

from eeg.contracts.purpose import AcquisitionPurpose
from eeg.contracts.study_state import StudyStateError
from eeg.pre_run_readiness import ACQUISITION_TO_GATE_PURPOSE

FROZEN_TO_ACQUISITION = {
    gate: AcquisitionPurpose(acq) for acq, gate in ACQUISITION_TO_GATE_PURPOSE.items()
}
_PLAIN = {
    "rehearsal": "rehearsal",
    "hardware_system_test": "hardware system test",
    "main": "Main",
}


def frozen_pre_run_purpose(state) -> str | None:
    """The pre-run purpose frozen into the Arm manifest, or ``None``."""

    store = getattr(state, "arm_manifest_store", None)
    manifest = store.current() if store is not None else None
    value = (getattr(manifest, "configuration", None) or {}).get("purpose")
    return value if value in FROZEN_TO_ACQUISITION else None


def _refuse(status: int, code: str, message: str, **extra) -> JSONResponse:
    return JSONResponse(status_code=status, content={"reason_code": code, "error": message, **extra})


def frozen_mismatch_refusal(state, wanted: AcquisitionPurpose, action: str) -> JSONResponse | None:
    """For doors that pick their own purpose (Mock Run, technical recording):
    refuse BEFORE selecting anything when the Arm-frozen purpose maps to a
    different acquisition purpose. ``None`` when no Arm is frozen or it agrees."""

    frozen = frozen_pre_run_purpose(state)
    if frozen is None or FROZEN_TO_ACQUISITION[frozen] is wanted:
        return None
    expected = FROZEN_TO_ACQUISITION[frozen]
    # review of B phase 7b: a campaign Start exists only for a hardware
    # system test or Main, so nothing on the page replaces this session for a
    # rehearsal (PIPELINE_TEST); the refusal itself stays.
    next_step = (
        "Nothing was changed. No button on the page replaces these pre-run checks for a rehearsal (a campaign Start is for a hardware "
        "system test or Main only): the Mock Run is available again once the server is restarted."
        if wanted is AcquisitionPurpose.PIPELINE_TEST
        else "Nothing was changed. A campaign Start for the matching purpose replaces the earlier pre-run checks session."
    )
    return _refuse(
        409, "action_disagrees_with_arm",
        f"This session's pre-run checks were made for a {_PLAIN[frozen]} ({expected.value}) but {action} records "
        f"{wanted.value}. " + next_step,
        armed_purpose=frozen, expected_acquisition_purpose=expected.value,
        action_acquisition_purpose=wanted.value,
    )


def apply_frozen_purpose(state) -> JSONResponse | None:
    """Set the acquisition purpose from the Arm-frozen purpose.

    Returns ``None`` when the acquisition purpose now matches (or no Arm is
    frozen, which leaves the pre-existing behaviour unchanged), else a plain
    409. A different already-selected purpose is refused, never overwritten."""

    frozen = frozen_pre_run_purpose(state)
    if frozen is None:
        return None
    wanted = FROZEN_TO_ACQUISITION[frozen]
    controller = state.acquisition_purpose
    status = controller.status()
    selected = status.get("purpose")
    if selected is not None:
        if selected == wanted.value:
            return None
        if selected == AcquisitionPurpose.MAIN_EXPERIMENT.value:
            # Main's own gates (arm-purpose / fingerprint / dedicated start) own
            # this refusal and its reason codes; they are not pre-empted here.
            return None
        return _refuse(
            409, "acquisition_purpose_disagrees_with_arm",
            f"The acquisition purpose left over from earlier pre-run checks ({selected}) does not match these pre-run checks "
            f"({_PLAIN[frozen]}, {wanted.value}). Nothing was changed. A campaign Start replaces the earlier pre-run checks session.",
            armed_purpose=frozen, expected_acquisition_purpose=wanted.value, selected_acquisition_purpose=selected,
        )
    try:
        if wanted is AcquisitionPurpose.PIPELINE_TEST:
            challenge = controller.select(wanted)
            controller.confirm_pipeline_test(challenge["confirmation_token"])
        elif wanted is AcquisitionPurpose.MAIN_EXPERIMENT:
            # Main is only ever activated by the dedicated routes, after
            # prepare_start; never here (would run ahead of the emulator and
            # main-admission refusals). The existing refusal stands.
            return None
        else:
            controller.select(wanted)
    except StudyStateError as exc:
        return JSONResponse(status_code=409, content=exc.to_dict())
    except (RuntimeError, ValueError) as exc:
        return _refuse(409, "acquisition_purpose_not_set", f"Could not set the {wanted.value} acquisition purpose: {exc}")
    return None
