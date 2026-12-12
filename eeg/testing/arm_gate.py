"""Arm-through gate for the campaign/single synthetic-pipeline
harness.

Before this file, ``eeg.testing.service`` synthesized every Run directly,
stamping a hand-set ``"purpose": "PIPELINE_TEST"`` classification without
ever calling ``/api/arm`` -- own description states the campaign
harness "bypasses ``/api/arm`` entirely". This module makes the harness go
through the real Arm sequence first, exactly as an operator would
(``purpose="rehearsal"``), and only proceeds once Arm reports
``ArmState.ARMED``.

``require_rehearsal_arm`` calls ``eeg.routes_arm.attempt_arm`` -- the exact
same single Arm-attempt implementation ``POST /api/arm`` itself calls --
so this is not a second, parallel way to reach Armed. The harness's
internal ``PIPELINE_TEST`` acquisition-purpose classification is now a
*consequence* of the frozen manifest's ``configuration["purpose"]`` (always
``"rehearsal"`` here, since this harness never requests ``purpose="main"``)
rather than a value the service set on its own -- see
``eeg.testing.service``'s call sites.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

from eeg.api_models import ArmSequencePayload
from eeg.routes_arm import attempt_arm


class ArmGateRefused(Exception):
    """Raised with the exact operator-visible refusal text -- the same
    ``error``/failed-step ``message`` text ``POST /api/arm`` puts in front
    of an operator on this same ``state`` -- when the harness's own
    rehearsal Arm attempt does not reach ``ArmState.ARMED``."""


def _first_failed_step_message(body: dict) -> str | None:
    attempts = body.get("attempts") or []
    if not attempts:
        return None
    for step in attempts[-1].get("steps", []) or []:
        if not step.get("passed", True):
            return step.get("message")
    return None


def require_rehearsal_arm(state, bfm, *, drill_timing: bool = True) -> dict:
    """Attempt Arm with ``purpose="rehearsal"`` against ``state``/``bfm``
    and return the frozen session manifest (a plain dict) on success.

    Raises ``ArmGateRefused``, carrying the exact plain-text refusal an
    operator pressing Arm on this exact ``state`` would see, otherwise --
    reused verbatim from ``attempt_arm``'s own response body, never
    paraphrased.
    """

    status_code, body = attempt_arm(
        state,
        bfm,
        ArmSequencePayload(purpose="rehearsal", drill_timing=drill_timing),
        # the in-process synthetic harness has no Pre-run page to sign
        # from; every operator-facing Arm door keeps the signature gate.
        enforce_prerun_signature=False,
    )
    if status_code != 200 or body.get("state") != "armed":
        message = (
            body.get("error")
            or _first_failed_step_message(body)
            or "The pre-run checks did not pass for this rehearsal session."
        )
        raise ArmGateRefused(message)

    manifest = state.arm_manifest_store.current()
    if manifest is None:  # pragma: no cover - defensive; Arm just reported armed above
        raise ArmGateRefused("The pre-run checks reported a pass but no session was frozen.")
    return manifest.to_dict()


async def activate_emulators(state, *, contact_record_root=None) -> None:
    """Switch both device sources to the emulator and activate EEG
    streaming, in-process -- the same sequence
    ``tests/test_rehearsal_qc_thresholds_arm_e2e.py``'s own
    ``_arm_emulators`` HTTP helper performs, called directly against
    ``state`` instead of through HTTP since the caller already holds it.
    """

    await state.request_device_mode("eeg", "emulator")
    await state.activate_eeg_device()
    await state.request_device_mode("vr", "emulator")
    # eeg_preflight's board_streaming sub-check needs a brief real window
    # to record at least one sample batch
    # (the same wait every real-app Arm e2e test in this repository uses).
    await asyncio.sleep(0.3)

    #
    # Arm's contact sub-check now reads a durable contact record for the
    # CURRENT connection instead of measuring live -- an operator would
    # run "Check All" after connecting, before Arm. This harness does the
    # same, in-process, so every caller (a bounded single Run, a full
    # campaign, the browser Diagnostics panel's campaign trigger) gets a
    # real contact record for free, matching how it already gets
    # board-streaming and stream-loss-monitor readiness for free from the
    # lines above.
    #
    # Deliberately calls ``board.simulated_impedance`` directly, NOT
    # ``BrainFlowManager.run_simulated_impedance`` -- the latter adds
    # ``EEG_EMULATOR_IMPEDANCE_CHANNEL_DELAY_S`` (default 5.0 s) x 16
    # channels of real ``asyncio.sleep`` per call, deliberate UI realism
    # for an operator watching a progress bar after pressing "Check All"
    # in the browser. Multiplied across every Arm attempt in a 24-Run
    # campaign that delay turned minutes of test/rehearsal time into
    # over half an hour; this harness needs the same reading, synchronously,
    # with none of that simulated wait -- the exact same call the emulator
    # branch of ``eeg.eeg_preflight._contact_qualification_check`` made
    # before removed live measurement from that gate.
    from eeg.operational_qc.contact_record import ContactRecordError, write_contact_record

    if contact_record_root is not None:
        # Item 4: the harness's contact record goes to its throwaway root, and
        # Arm reads it back from the same ``bfm.contact_record_root`` seam.
        state.bfm.contact_record_root = Path(contact_record_root)

    if hasattr(state.bfm.board, "simulated_impedance"):
        try:
            summary = state.bfm.board.simulated_impedance()
            # thread
            # ``state`` through so this rehearsal-harness record also
            # carries the setup-identity facts, matching the
            # production writer fix in eeg/routes_board.py -- otherwise
            # this record would be equally invisible to
            # find_latest_contact_record_by_identity after a reconnect.
            write_contact_record(state.bfm, summary, state=state)
        except ContactRecordError as exc:  # pragma: no cover - defensive, mirrors routes_board.py
            import logging

            logging.getLogger("eeg-vr-emi").warning(
                "Rehearsal harness could not write a contact record: %s", exc
            )


def build_standalone_emulator_arm_session(runtime_root=None):
    """Construct a dedicated, freshly-built ``AppState`` for one invocation
    of the campaign/single harness and return ``(state, bfm)``, devices not
    yet switched to the emulator -- call ``activate_emulators(state)``
    before ``Arm``.

    This is a **separate, private** ``AppState`` instance -- never the live
    backend's own shared ``main.state`` -- so a CLI-driven synthetic
    rehearsal campaign can never Arm, exhaust the retry budget, or
    interfere with an operator's real, concurrent Arm/session. Every path
    that reaches ``require_rehearsal_arm`` builds one of these dedicated
    sessions this same way -- including a campaign started from the
    browser Diagnostics panel, which runs inside the live backend process
    but still Arms its own private ``AppState``, never ``main.state`` --
    so no invocation of this harness can ever touch or interfere with an
    operator's real Arm session.
    """

    from eeg.app_runtime import AppState

    session_state = AppState() if runtime_root is None else AppState(runtime_root=runtime_root)
    return session_state, session_state.bfm


__all__ = [
    "ArmGateRefused",
    "require_rehearsal_arm",
    "activate_emulators",
    "build_standalone_emulator_arm_session",
]
