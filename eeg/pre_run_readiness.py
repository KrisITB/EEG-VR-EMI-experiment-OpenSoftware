"""gate: "Pre-run complete" = a current, valid protocol signature.

Pre-run owns readiness; every Arm and Start door refuses server-side unless
:func:`signature_readiness` reports ``complete`` for the door's purpose. The
rule is the same one ``MainExperimentAuthority`` applies for Main: the latest recorded signature must exist, still be current, and -- for
``main`` only -- be Main-scoped (``signature_main_refusal``). A signature taken
on emulator sources is a valid signature for ``hardware_system_test`` and
``rehearsal`` (its scope is "hardware_system_test_or_rehearsal_only").

This module never invalidates or rewrites the signature record. Since the
dead-ends fix (row 2) currency is checked LIVE at
every door: the stored record must be current AND
``ProtocolSigningService.currency`` (non-mutating) must say ``signed`` for
it (:func:`signature_current_live`, the shared rule
``eeg.protocol_signing.live_signature_refusal``). A live drift refuses while
it lasts and is logged as an event; once the live facts match the signed ones
again the signature is current again. Boundary-scan and setup contact
evidence are outside the compared view (``_currency_view`` drops
``latest_contact``), so they never refuse a running campaign's next Run.

Also holds the server-held Pre-run/Campaign-page purpose : one value
every browser reads; a genuinely running campaign's purpose wins.
"""

from __future__ import annotations

import threading
from datetime import datetime, timezone
from typing import Any, Callable, Optional

from fastapi.responses import JSONResponse

from eeg.protocol_signing import (
    STALE_PROTOCOL_MAIN_MESSAGE,
    live_signature_refusal,
    signature_main_refusal,
)

VALID_PURPOSES = ("rehearsal", "hardware_system_test", "main")
DEFAULT_PURPOSE = "rehearsal"
# eeg.contracts.purpose.AcquisitionPurpose -> Arm/Pre-run purpose vocabulary.
ACQUISITION_TO_GATE_PURPOSE = {
    "MAIN_EXPERIMENT": "main",
    "TECHNICAL_VALIDATION": "hardware_system_test",
    "PIPELINE_TEST": "rehearsal",
}
UNSIGNED_PROTOCOL_MESSAGE = "The Protocol has not been signed; sign it in Preparation before arming or starting."
PRE_RUN_NOT_COMPLETE_MESSAGE = "Preparation not complete — open Preparation"
DIGEST_LENGTH = 12
NO_PURPOSE_READINESS_MESSAGE = (
    "No purpose is set because the EEG board and the headset are not both real hardware or both simulated."
)
# the study phases in which Main may be authorised (Main-scoped
# signature still required); the same set MainExperimentAuthority.status
# uses for "Main collection phase has not started".
MAIN_AUTHORISED_PHASES = ("preregistration_frozen", "collection_active")
_SOURCE_WORD = {"hardware": "real hardware", "emulator": "simulated"}


def _short_digest(snapshot_id: Any) -> str | None:
    """First ``DIGEST_LENGTH`` hex digits of the snapshot id; the real id is
    ``sha256:<64 hex>``, whose algorithm prefix is not a digest digit."""

    text = str(snapshot_id or "")
    if text.startswith("sha256:"):
        text = text[len("sha256:"):]
    return text[:DIGEST_LENGTH] or None


def gate_purpose_for_acquisition(value: Any) -> str:
    """Map an acquisition-purpose value to the gate vocabulary (fail to the
    strictest known mapping: unknown -> main)."""

    value = getattr(value, "value", value)
    return ACQUISITION_TO_GATE_PURPOSE.get(str(value or "").upper(), "main")


def signature_readiness(state, purpose: str) -> dict[str, Any]:
    """Is Pre-run complete for ``purpose``? Pure read. Any failure to read or
    interpret the stored record (including a malformed one) yields
    ``complete: False`` with ``pre_run_signature_unavailable`` rather than
    an exception."""

    base: dict[str, Any] = {
        "complete": False,
        "purpose": purpose,
        "digest": None,
        "signature_id": None,
        "signed_at": None,
        "signed_by": None,
        "reason_code": None,
        "reason": None,
        "link_message": PRE_RUN_NOT_COMPLETE_MESSAGE,
    }
    if purpose is None:
        return {**base, "reason_code": "pre_run_no_purpose",
                "reason": NO_PURPOSE_READINESS_MESSAGE}
    if purpose not in VALID_PURPOSES:
        return {**base, "reason_code": "pre_run_purpose_unknown",
                "reason": f"Unknown purpose {purpose!r}; expected one of {', '.join(VALID_PURPOSES)}."}
    validation = getattr(state, "investigator_validation", None)
    if validation is None:
        return {**base, "reason_code": "pre_run_signature_unavailable",
                "reason": "Protocol signing is unavailable on this server."}
    try:
        latest = validation.latest_protocol_signature()
    except Exception as exc:  # noqa: BLE001 -- fail closed
        return {**base, "reason_code": "pre_run_signature_unavailable",
                "reason": f"The protocol signature record could not be read ({type(exc).__name__})."}
    try:
        if not isinstance(latest, dict) and latest is not None:
            raise TypeError("signature record is not a mapping")
        if latest is None:
            return {**base, "reason_code": "pre_run_not_signed", "reason": UNSIGNED_PROTOCOL_MESSAGE}
        identity = {
            "digest": _short_digest(latest.get("snapshot_id")),
            "signature_id": latest.get("signature_id"),
            "signed_at": latest.get("at"),
            "signed_by": latest.get("name"),
        }
        if latest.get("current") is not True:
            return {**base, **identity, "reason_code": "pre_run_signature_not_current",
                    "reason": (latest.get("invalidation_reason") or STALE_PROTOCOL_MAIN_MESSAGE)}
        live_refusal = live_signature_refusal(validation, latest, state=state, require_live=purpose == "main")
        if live_refusal is not None:
            return {**base, **identity, "reason_code": "pre_run_signature_not_current",
                    "reason": live_refusal}
        if purpose == "main":
            snapshot = latest.get("snapshot")
            if not isinstance(snapshot, dict):
                raise TypeError("signature snapshot is not a mapping")
            content = snapshot.get("content")
            refusal = signature_main_refusal(content)
            if refusal:
                return {**base, **identity, "reason_code": "pre_run_signature_wrong_scope", "reason": refusal}
        return {**base, **identity, "complete": True, "link_message": None}
    except Exception as exc:  # noqa: BLE001 -- malformed record: fail closed
        return {**base, "reason_code": "pre_run_signature_unavailable",
                "reason": f"The protocol signature record is malformed ({type(exc).__name__})."}


def signature_current_live(state) -> dict[str, Any]:
    """Dead-ends fix: is the latest protocol signature current
    right now, judged live? The one helper a door outside this module calls
    (for example the Arm freeze and Re-arm in ``eeg/routes_arm.py``).

    Returns ``{"current": bool, "reason": str | None, "signature": record | None}``.
    ``current`` is True only when the stored record is current AND the live,
    non-mutating check agrees (``live_signature_refusal``). Purpose-free: the
    Main scope rules stay in :func:`signature_readiness`.
    Never raises (fails closed)."""

    validation = getattr(state, "investigator_validation", None)
    if validation is None:
        return {"current": False, "reason": "Protocol signing is unavailable on this server.", "signature": None}
    try:
        latest = validation.latest_protocol_signature()
    except Exception as exc:  # noqa: BLE001 -- fail closed
        return {"current": False, "signature": None,
                "reason": f"The protocol signature record could not be read ({type(exc).__name__})."}
    reason = live_signature_refusal(validation, latest, state=state)
    return {"current": reason is None, "reason": reason,
            "signature": dict(latest) if isinstance(latest, dict) else None}


def signature_refusal_content(state, purpose: str, door: str) -> Optional[dict[str, Any]]:
    """409 body if Pre-run is not complete for ``purpose``, else None."""

    result = signature_readiness(state, purpose)
    if result["complete"]:
        return None
    return signature_refusal_body(result, door)


def signature_refusal(state, purpose: str, door: str) -> Optional[JSONResponse]:
    """409 response if Pre-run is not complete for ``purpose``, else None."""

    content = signature_refusal_content(state, purpose, door)
    return None if content is None else JSONResponse(status_code=409, content=content)


def signature_refusal_body(result: dict[str, Any], door: str) -> dict[str, Any]:
    return {
        "error": f"{PRE_RUN_NOT_COMPLETE_MESSAGE}: {result['reason']}",
        "reason_code": result["reason_code"],
        "pre_run_complete": False,
        "purpose": result["purpose"],
        "door": door,
    }


def main_authorised(state) -> bool:
    """has Main been authorised? Reuses only the study-phase set
    (``MAIN_AUTHORISED_PHASES``) and the Main-scoped signature check
    (``signature_readiness`` for ``main``) the study is in the freeze phase
    (or later, collection active) AND the latest protocol signature is
    current and Main-scoped. It does NOT call ``MainExperimentAuthority``, and
    no separate "go-ahead" record exists in the code (to rule whether one
    is wanted). Any failure to read the study state reads as "not authorised"."""

    try:
        phase = state.experiment1_study_state.current().get("study_phase")
    except Exception:  # noqa: BLE001 -- fail closed
        return False
    if phase not in MAIN_AUTHORISED_PHASES:
        return False
    return bool(signature_readiness(state, "main")["complete"])


def _read_sources(state) -> Optional[tuple[Optional[str], Optional[str]]]:
    """(eeg, quest) as "hardware"/"emulator"/None (None = not connected), read
    through the one shared reader ``routes_pre_run.device_sources``. Returns
    None when the read itself fails, so the caller can fail closed."""

    from eeg.routes_pre_run import device_sources  # lazy: routes_pre_run imports this module

    try:
        raw = device_sources(state)
    except Exception:  # noqa: BLE001 -- unreadable device state: fail closed
        return None
    out = []
    for value in raw:
        value = str(getattr(value, "value", value) or "").strip().lower()
        out.append(value if value in _SOURCE_WORD else None)
    return out[0], out[1]


def purpose_policy(state) -> dict[str, Any]:
    """which purposes the current device setup allows. The purpose
    follows the sources; it is never an independent operator setting except
    where two choices are allowed (real hardware after Main is authorised)."""

    sources = _read_sources(state)
    if sources is None:
        return {"eeg_source": None, "quest_source": None, "allowed_purposes": [],
                "default_purpose": None, "selectable": False,
                "explanation": ("The device setup could not be read, so no purpose is set. "
                                "Check that the EEG board and the headset are connected, then reload.")}
    eeg, quest = sources
    if eeg == "emulator" and quest == "emulator":
        allowed, default, why = ["rehearsal"], "rehearsal", (
            "Both the EEG board and the headset are simulated, so this is a rehearsal.")
    elif eeg is None and quest is None:
        # Nothing is connected yet: no real source exists, so nothing can be
        # mislabelled. Same default the page always had before a device is
        # chosen; it flips as soon as the sources are connected.
        allowed, default, why = ["rehearsal"], "rehearsal", (
            "No device is connected yet, so this is a rehearsal. "
            "The purpose changes when you connect real hardware.")
    elif eeg == "hardware" and quest == "hardware":
        if main_authorised(state):
            allowed, default, why = ["main", "hardware_system_test"], "main", (
                "Both devices are real hardware and Main is authorised. "
                "Main is the default; a hardware system test can still be chosen.")
        else:
            allowed, default, why = ["hardware_system_test"], "hardware_system_test", (
                "Both devices are real hardware and Main is not yet authorised, "
                "so this is a hardware system test. Main becomes available after the freeze, "
                "once a signature that covers Main is current.")
    else:
        allowed, default = [], None
        if eeg is None or quest is None:
            missing = "EEG board" if eeg is None else "headset"
            other = "headset" if eeg is None else "EEG board"
            have = _SOURCE_WORD[quest if eeg is None else eeg]
            why = (f"The {other} is {have} but the {missing} is not connected yet. "
                   "No purpose is set. Connect both devices, both real or both simulated.")
        else:
            why = (f"The EEG board is {_SOURCE_WORD[eeg]} but the headset is {_SOURCE_WORD[quest]}. "
                   "No purpose is set. Use two real devices or two simulated ones.")
    return {"eeg_source": eeg, "quest_source": quest, "allowed_purposes": allowed,
            "default_purpose": default, "selectable": len(allowed) > 1,
            "explanation": purpose_explanation_for_mode(why)}


def purpose_explanation_for_mode(text: str) -> str:
    """pm224: with TV mode off purpose ``hardware_system_test`` is shown as
    ``Preparation (rig check)`` (the value is unchanged); with it on, today's text."""

    from eeg import tv_mode

    if tv_mode.enabled():
        return text
    label = tv_mode.PREPARATION_LABEL
    for old in ("a hardware system test", "A hardware system test", "hardware system test", "Hardware system test"):
        text = text.replace(old, label)
    return text


class PreRunPurposeHolder:
    """Server-held selected purpose (single source for every browser).

    the held purpose is derived from the device sources (``policy``
    from :func:`purpose_policy`). The operator's own choice is only honoured
    when the policy allows it; otherwise the policy's default applies, so the
    label can never disagree with the sources."""

    def __init__(self, campaign_purpose: Optional[Callable[[], Optional[str]]] = None) -> None:
        self._lock = threading.Lock()
        self._purpose: Optional[str] = None
        self._updated_at: Optional[str] = None
        # the allowed purposes the choice was made among (None: no policy given)
        self._chosen_among: Optional[tuple[str, ...]] = None
        self._campaign_purpose = campaign_purpose

    def snapshot(self, campaign_purpose: Optional[str], policy: Optional[dict[str, Any]] = None) -> dict[str, Any]:
        with self._lock:
            if self._purpose is not None and policy is not None and (
                self._purpose not in policy["allowed_purposes"]
                or (self._chosen_among is not None
                    and len(self._chosen_among) <= 1
                    and tuple(policy["allowed_purposes"]) != self._chosen_among)
            ):
                # a choice the setup no longer allows is forgotten, so it
                # cannot return if the sources later change back. pm215 item 4: so is a
                # choice made among a different set of purposes -- a hardware system test
                # "chosen" while it was the only purpose (before the freeze) does not
                # outlive the freeze: Main is then the default with no click. Review D1: only a
                # choice made when there was one option; an explicit choice made among two
                # (after the freeze) survives a lapse and return of the Main authorisation.
                self._purpose = None
                self._updated_at = None
                self._chosen_among = None
            selected, at = self._purpose, self._updated_at
        locked = campaign_purpose in VALID_PURPOSES
        policy = policy or {"allowed_purposes": list(VALID_PURPOSES), "default_purpose": DEFAULT_PURPOSE,
                            "selectable": True, "explanation": "", "eeg_source": None, "quest_source": None}
        allowed = policy["allowed_purposes"]
        derived = selected if selected in allowed else policy["default_purpose"]
        held = campaign_purpose if locked else derived
        return {
            "purpose": held,
            "source": "campaign" if locked else ("operator" if (at and derived == selected) else "setup"),
            "locked_by_campaign": bool(locked),
            "campaign_purpose": campaign_purpose if locked else None,
            "selected_purpose": derived,
            "updated_at": at,
            "valid_purposes": list(VALID_PURPOSES),
            "allowed_purposes": list(allowed),
            "selectable": bool(policy["selectable"]) and not locked,
            "setup_explanation": policy["explanation"],
            "eeg_source": policy["eeg_source"],
            "quest_source": policy["quest_source"],
        }

    def select(self, purpose: str, campaign_purpose: Optional[str],
               policy: Optional[dict[str, Any]] = None) -> tuple[bool, dict[str, Any]]:
        """(accepted, snapshot). Refused while a different campaign runs, or
        when the device setup does not allow ``purpose``; the caller
        tells the two apart by ``campaign_purpose`` / ``allowed_purposes``."""

        if campaign_purpose in VALID_PURPOSES and purpose != campaign_purpose:
            return False, self.snapshot(campaign_purpose, policy)
        if policy is not None and purpose not in policy["allowed_purposes"] and campaign_purpose != purpose:
            return False, self.snapshot(campaign_purpose, policy)
        with self._lock:
            self._purpose = purpose
            self._updated_at = datetime.now(timezone.utc).isoformat()
            self._chosen_among = tuple(policy["allowed_purposes"]) if policy is not None else None
        return True, self.snapshot(campaign_purpose, policy)


__all__ = [
    "ACQUISITION_TO_GATE_PURPOSE", "DEFAULT_PURPOSE", "PRE_RUN_NOT_COMPLETE_MESSAGE",
    "PreRunPurposeHolder", "VALID_PURPOSES", "main_authorised", "purpose_policy", "gate_purpose_for_acquisition",
    "signature_current_live", "signature_readiness", "signature_refusal", "signature_refusal_content", "signature_refusal_body",
]
