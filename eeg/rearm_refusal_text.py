"""Refusal TEXT for a Re-arm of a paused technical-validation campaign
(fix/dead-ends-20261115, Lane B; audit rows 10 and 12).

Some Arm refusals name a fix that is itself refused while a campaign is paused
(the quality-limits press). Audit row 5's rewrite is
gone: since decision "B" Arm no longer refuses for the headset
response check record at all. At the Re-arm layer only,
their text names the real way on instead. **Text only: no gate is changed, added
or skipped here**; the same check refuses, with the same reason, as before. Plain
Arm (nothing paused) and a paused Main collection (which has no End campaign) keep
the original text.
"""

from __future__ import annotations

from typing import Any

END = "End this campaign and start a new one"

PAUSED_POLICY_SUFFIX = (
    " The campaign is paused: changing an approval line changes the study "
    "configuration, which a Resume of this campaign refuses, and the quality-limits "
    "press is refused while a campaign is paused. If the line above cannot be put "
    f"right without either, the only way on is {END}."
)


def paused_policy_text(message: str) -> str:
    """Audit row 10 (Arm step 4, policy approvals): name End when nothing else works."""

    text = str(message or "").rstrip()
    if PAUSED_POLICY_SUFFIX.strip() in text:
        return text
    return text + PAUSED_POLICY_SUFFIX


#: Arm step 6's reason when no signed settling line is current (``eeg.arm_sequence``).
SETTLING_NOT_SIGNED_REASON = "fixed_settling_approval_not_signed"

#: kept (the operator) a paused
#: campaign resumes on the same hardware and keeps its signed protocol, settling time
#: included, so the headset response check is refused while it is paused.
PAUSED_SAME_HARDWARE_MAIN_TEXT = (
    "Resume with the same EEG board and headset; no new headset check is needed."
)
PAUSED_SAME_HARDWARE_TEXT = (
    PAUSED_SAME_HARDWARE_MAIN_TEXT + " If the hardware changed, " + END + "."
)

PAUSED_SETTLING_TEXT = (
    "A signed refresh-settling approval from the headset response check is required "
    "and was not found. Signing writes this approval from the headset response check "
    "already on record. Sign the protocol again on Preparation, then press Resume. "
    + PAUSED_SAME_HARDWARE_TEXT
)


def _failed_step(body: dict) -> dict | None:
    """The failing step of the last attempt in a full Arm body, or None."""

    attempts = body.get("attempts")
    if not isinstance(attempts, list) or not attempts or not isinstance(attempts[-1], dict):
        return None
    steps = attempts[-1].get("steps")
    if not isinstance(steps, list):
        return None
    return next((s for s in steps if isinstance(s, dict) and s.get("passed") is False), None)


def _with_step_message(body: dict, step: dict, message: str) -> dict:
    attempts = list(body["attempts"])
    last = dict(attempts[-1])
    last["steps"] = [({**s, "message": message} if s is step else s) for s in last["steps"]]
    attempts[-1] = last
    return {**body, "attempts": attempts}


def rewrite_paused_rearm_refusal(status_code: int, body: Any) -> Any:
    """The Re-arm layer's text rewrite for a paused technical-validation campaign.
    Returns ``body`` (a new dict when changed); never changes the status code."""

    if not isinstance(body, dict):
        return body
    if status_code != 200:
        return body
    step = _failed_step(body)
    if step is None:
        return body
    if step.get("name") == "policy_approvals":
        return _with_step_message(body, step, paused_policy_text(step.get("message")))
    detail = step.get("detail") if isinstance(step.get("detail"), dict) else {}
    if step.get("name") == "refresh_settling" and detail.get("reason") == SETTLING_NOT_SIGNED_REASON:
        # Audit row 12: the approval is written by signing, so the remedy is to sign
        # again; the headset response check is refused while paused (same hardware).
        return _with_step_message(body, step, PAUSED_SETTLING_TEXT)
    return body


__all__ = [
    "END",
    "PAUSED_POLICY_SUFFIX",
    "PAUSED_SAME_HARDWARE_MAIN_TEXT",
    "PAUSED_SAME_HARDWARE_TEXT",
    "PAUSED_SETTLING_TEXT",
    "SETTLING_NOT_SIGNED_REASON",
    "paused_policy_text",
    "rewrite_paused_rearm_refusal",
]
