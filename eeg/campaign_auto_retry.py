"""Automatic in-app retry with backoff at Run transitions (Main and technical validation).

(operator) Main campaigns use the same automatic in-app retry
as technical validation (``RETRY_PURPOSES``). When a campaign Run fails for a software-side or link cause, the campaign
pauses exactly as before. With this policy wired, the app then recovers on its own:
it waits (``RETRY_WAITS_S``: 60 s first), runs the recovery (board configuration recovery, EEG reconnect, headset
wake/prepare, a between-sittings contact check when a reconnect needs one (information only, amended), then a full
Arm that continues the SAME campaign). A failed recovery -- or the next Run failing
again for a retryable cause -- waits the next interval and tries again (60, 120, 120,
180, 180, 180 s). adds six further retries, 10 minutes (600 s) apart; after the
twelfth retry the campaign stays paused for a human, as it does today.

What this module decides is only *whether* a pause may be retried and *when*. It
changes no contact rule, acceptance rule, slot/pair repeat rule, threshold or method:

* a contact (impedance) failure that names channels is NEVER retried -- re-scanning
  until it passes would be QC shopping; it needs a re-gel by a person;
* only a Main or a hardware-system-test (technical validation) campaign is retried
  (``RETRY_PURPOSES``); the acceptance, slot-repeat and pair-repeat rules are unchanged;
* an operator Stop ("Stop this Run now"), End, Restart, "Pause after this pair" or
  their own Re-arm cancels or forbids the retry;
* every retry goes through the ordinary Arm and creates a new attempt as today.
* which Run a retry records is the campaign's own decision, never this module's: under the human
  researcher's pair interruption rule a retry after an interruption of a pair's first Run
  re-runs that Run, and a retry after any interruption from the end of the first Run to the end of the
  second re-runs the whole pair (``eeg.campaign`` / ``eeg.acquisition.main_collection``).

Every retry is recorded durably in ``campaign_auto_retries.json`` next to
``campaign_state.json`` (the attempts table reads it) and in the server log.
"""

from __future__ import annotations

import asyncio
import contextvars
import json
import logging
import os
import re
from pathlib import Path
from typing import Any, Awaitable, Callable, Optional, Protocol

logger = logging.getLogger("eeg.campaign.auto_retry")

#: Waits before each automatic retry, in seconds: 1 x 60 s, 2 x 120 s, 3 x 180 s (840 s of
#: waiting; source: amendment, operator), then:
#: 6 further retries 10 minutes (600 s) apart (3,600 s more, 4,440 s in all). After the
#: twelfth failed retry the campaign pauses for a human. Each wait is a fixed interval between
#: Runs set; the operator can cancel it; it is never inside a Run.
RETRY_WAITS_S: tuple[float, ...] = (60.0, 120.0, 120.0, 180.0, 180.0, 180.0) + (600.0,) * 6
MAX_AUTO_RETRIES = len(RETRY_WAITS_S)

#: (operator) automatic retries of a Run stop, and the campaign stays
#: paused for a person, when the same check fails for the same reason twice in a row, or when the
#: automatic retries of that Run have taken 30 minutes in total, whichever comes first. Main and
#: technical validation alike; every other retry rule is unchanged.
RETRY_TIME_LIMIT_S = 1800.0
SAME_FAILURE_TWICE = "repeated_same_failure"
RETRY_TIME_LIMIT_REACHED = "retry_time_limit_reached"
#: each stop leaves the campaign paused under its OWN pause code (shown in the status as
#: ``pause_reason_code``), so it cannot be mistaken for an ordinary pause.
STOP_PAUSE_CODES = {
    SAME_FAILURE_TWICE: "auto_retry_stopped_same_failure_twice",
    RETRY_TIME_LIMIT_REACHED: "auto_retry_stopped_time_limit",
}

LEDGER_FILENAME = "campaign_auto_retries.json"
LEDGER_SCHEMA = "campaign_auto_retry.v1"

# ----------------------------------------------------------------------- causes
SD_FILENAME_ACK_MISSING = "sd_filename_ack_missing"
SD_CLOSE_ACK_MISSING = "sd_close_ack_missing"
BOARD_CONFIGURATION_UNCONFIRMED = "board_configuration_unconfirmed"
RADIO_LOCK = "radio_lock"
STREAM_LOSS = "stream_loss"
HEADSET_NOT_PREPARED = "headset_not_prepared"
IMMERSIVE_ENTRY_UNCONFIRMED = "immersive_entry_unconfirmed"
#: the Arm refusal after a long pause -- the eeg preflight's marker check found the
#: Cyton not provably in default mode ("Cyton pre-command mode query did not prove default
#: mode -- marker never observed", ``eeg.board.establish_stopped_marker_mode``).
CYTON_MODE_UNPROVEN = "cyton_mode_unproven"
#:   (incident, Run 21 attempt 2) the
#: pre-flight impedance measurement itself was non-evaluable (no contact verdict; the app's
#: own text says "recover the known channel configuration before retrying"). Retried with
#: the board configuration recovery ONLY when the abort names no channel and carries no
#: other policy clause; a measured contact failure always wins (never retried).
IMPEDANCE_NON_EVALUABLE = "impedance_non_evaluable"

#: the four headset-timing stops that used to wait for a person. None touches
#: recorded data (the aborted attempt is kept; a new attempt re-records the slot), and a
#: retry still goes through a full Arm and never passes a failed data check.
VR_ACK_TIMEOUT = "vr_ack_timeout"
# The abort-reason prefix the conductor raises when the page does not
# acknowledge WHITE before the first refresh verification.
VR_WHITE_ACK_TIMEOUT_BEFORE_REFRESH_VERIFICATION = "vr_white_ack_timeout_before_refresh_verification"
QUEST_REFRESH_NOT_VERIFIED = "quest_refresh_not_verified"
BOUNDARY_OVER_LIMIT = "boundary_over_limit"
ADHERENCE_STOP = "adherence_stop"
HEADSET_TIMING_CAUSES = (
    VR_ACK_TIMEOUT,
    QUEST_REFRESH_NOT_VERIFIED,
    BOUNDARY_OVER_LIMIT,
    ADHERENCE_STOP,
)

#: the campaign purposes the automatic retry applies to (Main and technical validation).
RETRY_PURPOSES = frozenset({"main", "hardware_system_test"})

#: True inside an automatic retry's own recovery (and every task it starts), so a resume
#: the retry itself causes is not mistaken for the operator's own Re-arm. Shared by the
#: technical-validation orchestrator (``eeg.campaign``) and the Main collection controller
#: (``eeg.acquisition.main_collection``).
IN_AUTO_RETRY: contextvars.ContextVar[bool] = contextvars.ContextVar("campaign_in_auto_retry", default=False)

RETRYABLE_CAUSES = (
    SD_FILENAME_ACK_MISSING,
    SD_CLOSE_ACK_MISSING,
    BOARD_CONFIGURATION_UNCONFIRMED,
    RADIO_LOCK,
    STREAM_LOSS,
    HEADSET_NOT_PREPARED,
    IMMERSIVE_ENTRY_UNCONFIRMED,
    CYTON_MODE_UNPROVEN,
    IMPEDANCE_NON_EVALUABLE,
    *HEADSET_TIMING_CAUSES,
)

#: Causes whose recovery first restarts the Arm session (``POST /api/arm/restart``) and
#: then runs the board configuration recovery -- what cleared the long-pause Arm refusal
#: by hand; a reconnect follows if the configuration recovery fails.
ARM_RESTART_CAUSES = (CYTON_MODE_UNPROVEN,)

#: Causes whose first recovery step is the board configuration recovery (the logic
#: behind ``POST /api/board/configuration/recover``); a reconnect follows if it fails.
BOARD_RECOVERY_CAUSES = (
    SD_FILENAME_ACK_MISSING,
    SD_CLOSE_ACK_MISSING,
    BOARD_CONFIGURATION_UNCONFIRMED,
    RADIO_LOCK,
    IMPEDANCE_NON_EVALUABLE,
)

#: the pause code recorded when a campaign / Main collection loop task itself dies
#: from an unexpected exception (for example ENOSPC while saving a pause). Never retried:
#: whatever broke the loop needs a person, and a dead loop is never silent.
LOOP_DIED_REASON_CODE = "campaign_loop_died"

#: the two operator controls that
#: replace "Pause after this Run", shared by technical validation (``eeg.campaign``) and Main
#: (``eeg.acquisition.main_collection``).
#: "Stop this Run now": the pause code, and the abort reason the stopped attempt keeps on disk
#: (the existing stop path; it may carry the stop path's own suffixes, e.g.
#: ``; physical_sd_close_failed:...``, but always starts with this code).
OPERATOR_STOPPED_RUN_REASON_CODE = "operator_stopped_run"
OPERATOR_STOPPED_ABORT_REASON = "operator_stopped"
#: The last sentence of every pause text after "Stop this Run now": the stop restores the headset to its
#: normal settings (reason "stop") and Resume only checks it, so the operator reconnects first.
OPERATOR_STOP_RESUME_TEXT = (
    "Stop put the headset back to its normal settings. Press Connect both devices (Preparation step 2), "
    "then Resume. Every pre-run check runs again first; it is not retried automatically."
)
#: "Pause after this pair": a deliberate pause once the current pair's second Run has ended.
PAUSE_AFTER_PAIR_REASON_CODE = "operator_pause_after_pair"
#: The code "Pause after this Run" left; a saved pause may still carry it.
LEGACY_PAUSE_AFTER_RUN_REASON_CODE = "operator_pause_after_run"

#: Pause codes that are never retried, whatever their text says.
NEVER_RETRIED_PAUSE_CODES = frozenset({
    LOOP_DIED_REASON_CODE,
    *STOP_PAUSE_CODES.values(),
    "boundary_contact_blocked",
    # The pause code older code left while an end-of-Run contact re-check waited
    # (the re-check is gone; a not-valid check is now the
    # ``boundary_contact_blocked`` block above). Kept: such a persisted pause is
    # never retried either.
    "end_of_run_contact_not_valid",
    "operator_abort",
    "operator_stop",
    # an operator Stop this Run now / Pause after this pair is never a failure.
    OPERATOR_STOPPED_RUN_REASON_CODE,
    PAUSE_AFTER_PAIR_REASON_CODE,
    LEGACY_PAUSE_AFTER_RUN_REASON_CODE,
    "campaign_cancelled",
    "campaign_internal_error",
    "pair_state_resume_refused",
    "pair_state_stopped",
    "pair_state_paused",
    # P7c: a start refused because an earlier Run's stop never completed
    # (eeg.protocols.run_manager.RUN_STOP_INCOMPLETE_REASON_CODE). Waiting cannot
    # fix it -- the operator finalises that Run with Stop -- and its text may quote
    # a retryable cause, so the code itself is never retried: the campaign pauses.
    "run_stop_incomplete",
})

#: amended (operator, relayed) "it should be only
#: information not blocking anything. pre-run test will validate contacts, and even if they
#: are above 2x from previous pair it doesn't really matter at this stage imho". The
#: between-sittings contact check after a reconnect (technical validation and
#: Main) is measured, recorded (``blocking: False``) and shown with this sentence, but it
#: never stops a resume, a pause or a Run start. Each Run's own contact checks (the 500 kOhm
#: absolute, 3x within-scan and 2x end-of-Run rules) are unchanged. Kept free of channel
#: names so it can never read as a contact failure (``is_contact_qc_failure``).
SITTING_CHECK_INFORMATION_ONLY_TEXT = (
    "The electrode contact check after the reconnect is recorded for information only: "
    "it does not stop the campaign or the next Run. Each Run's own pre-run checks judge "
    "electrode contact before any epoch is recorded."
)

_IMPEDANCE_RE = re.compile(r"impedance for CH\d+ is [0-9.]+ kOhm, above the [0-9.]+ kOhm limit", re.I)
_CHANNEL_RE = re.compile(r"\bCH\d{2}\b")
_CONTACT_WORDS = ("impedance", "kohm", "contact", "lead-off", "lead off", "electrode")
#: ``Quest refresh <status> for <condition>`` -- the conductor's refresh-not-verified abort.
_QUEST_REFRESH_RE = re.compile(r"\bquest refresh \w+ for \w")
_SD_CLOSE_SPLIT = re.compile(r";\s*physical_sd_close_failed")
_MODE_UNPROVEN_TEXT = "pre-command mode query did not prove default mode"
#: The pre-flight abort (``eeg.protocol_execution.conductor``) and the two clauses
#: ``eeg.protocols.run_manager`` writes for a non-evaluable measurement; pinned to the
#: source by ``tests/test_impedance_non_evaluable_retry.py``.
_PREFLIGHT_IMPEDANCE_PREFIX = "Pre-flight impedance failed the declared input-specific policy:"
_NON_EVALUABLE_TEXT = (
    "Impedance measurement is non-evaluable; preserve evidence and recover the known channel "
    "configuration before retrying"
)
_SIXTEEN_CHANNELS_TEXT = "Exactly 16 valid phantom channels are required"
_NON_EVALUABLE_CLAUSES = frozenset(
    c.strip().lower() for c in (_NON_EVALUABLE_TEXT.split(";") + [_SIXTEEN_CHANNELS_TEXT])
)


def is_contact_qc_failure(text: Any) -> bool:
    """True for a contact (impedance) QC failure that names channels.

    Fail closed: any text that both talks about contact/impedance and names a channel
    (``CH01``..``CH16``) counts, so a borderline wording is never retried.
    """

    low = str(text or "")
    if _IMPEDANCE_RE.search(low):
        return True
    lowered = low.lower()
    return bool(_CHANNEL_RE.search(low)) and any(word in lowered for word in _CONTACT_WORDS)


def is_impedance_non_evaluable(text: Any) -> bool:
    """True only for a pre-flight impedance abort whose EVERY clause is the non-evaluable
    measurement text (or the "Exactly 16 valid phantom channels" consequence of it).

    Fail closed: a channel named, a measured value above a limit, a railed/saturated
    channel, a missing method approval, a board-stopped hint or any other clause -> False.
    """

    raw = str(text or "")
    if is_contact_qc_failure(raw) or _CHANNEL_RE.search(raw):
        return False
    low = raw.lower()
    at = low.find(_PREFLIGHT_IMPEDANCE_PREFIX.lower())
    if at < 0:
        return False
    clauses = [c.strip().rstrip(".").strip() for c in low[at + len(_PREFLIGHT_IMPEDANCE_PREFIX):].split(";")]
    clauses = [c for c in clauses if c]
    return (
        bool(clauses)
        and "impedance measurement is non-evaluable" in clauses
        and all(c in _NON_EVALUABLE_CLAUSES for c in clauses)
    )


#: risk 4: an abort that ALSO failed the SD close
#: (``physical_sd_close_failed``, the conductor's abort-path close) or left the board
#: needing configuration recovery (``recovery_required``) is never retried
#: automatically: re-arming cannot fix a board whose registers are wrong (Run 6,
#: CONFIG2 read 0xD0 on both chips; the board's own text says re-sending
#: cannot fix it). The campaign pauses with this power-cycle instruction instead.
POWER_CYCLE_TEXT = (
    "The board needs a power cycle before anything else: switch EEG Off, switch the board "
    "off and on, set EEG back to Real, then press Resume. The app does not retry "
    "this by itself."
)
#: The same instruction as worded before run-check redesign B phase 7 step (a)
#: ("Re-arm and resume" is now "Resume"): a reason already carrying it (a saved
#: pause) is not given the instruction a second time.
LEGACY_POWER_CYCLE_TEXT = (
    "The board needs a power cycle before anything else: switch EEG Off, switch the board "
    "off and on, set EEG back to Real, then press Re-arm and resume. The app does not retry "
    "this by itself."
)
_POWER_CYCLE_RE = re.compile(
    r"physical_sd_close_failed|(?<![a-z_])recovery_required|configuration recovery required", re.I
)


def needs_power_cycle(reason: Any) -> bool:
    """True when the abort text carries ``physical_sd_close_failed`` or ``recovery_required``.

    ``restart_recovery_required`` (the Main controller's backend-restart state) is a
    different thing and does not count.
    """

    return bool(_POWER_CYCLE_RE.search(str(reason or "")))


def with_power_cycle_instruction(reason: Any) -> str:
    """``reason`` with :data:`POWER_CYCLE_TEXT` appended once when :func:`needs_power_cycle`."""

    text = str(reason or "")
    if not needs_power_cycle(text) or POWER_CYCLE_TEXT in text or LEGACY_POWER_CYCLE_TEXT in text:
        return text
    return f"{text.rstrip()} {POWER_CYCLE_TEXT}".strip()


def classify_retry_cause(reason_code: Any, reason: Any) -> Optional[str]:
    """The retryable cause behind a Run failure/abort, or None (not retried).

    Reads only the reason code and the reason text the system already wrote; the
    order mirrors ``eeg.campaign_attempt_table._rule_code``.
    """

    code = str(reason_code or "").strip().lower()
    if code in NEVER_RETRIED_PAUSE_CODES:
        return None
    text = str(reason or "")
    if is_contact_qc_failure(text):
        return None
    if needs_power_cycle(text):
        # risk 4: a power cycle is needed; a re-arm cannot fix it.
        return None
    primary = _SD_CLOSE_SPLIT.split(text, maxsplit=1)[0].strip()
    low = primary.lower()
    if low.startswith(("operator_stop", "operator_abort")) or "stopped by the operator" in low:
        return None
    if is_impedance_non_evaluable(primary):
        return IMPEDANCE_NON_EVALUABLE
    if _MODE_UNPROVEN_TEXT in low or "pre_marker_mode_not_default" in low:
        return CYTON_MODE_UNPROVEN
    if IMMERSIVE_ENTRY_UNCONFIRMED in low or code == IMMERSIVE_ENTRY_UNCONFIRMED:
        return IMMERSIVE_ENTRY_UNCONFIRMED
    if "vr ack timed out" in low or "vr visual ack timed out" in low:
        return VR_ACK_TIMEOUT
    # the WHITE acknowledgement timeout before the first refresh
    # verification is the same VR ack timeout. Its two sibling aborts (block
    # not WHITE; page confirmed another colour) and the missing WHITE-only
    # command still need a person.
    if low.startswith(VR_WHITE_ACK_TIMEOUT_BEFORE_REFRESH_VERIFICATION):
        return VR_ACK_TIMEOUT
    if "retained-adherence escalation requested run abort" in low:
        return ADHERENCE_STOP
    if "compact" in low and "boundary exceeded" in low:
        return BOUNDARY_OVER_LIMIT
    if _QUEST_REFRESH_RE.search(low):
        return QUEST_REFRESH_NOT_VERIFIED
    if "sd filename acknowledgement" in low or "sd filename acknowledgment" in low:
        return SD_FILENAME_ACK_MISSING
    if "radio lock" in low or "radio link" in low or "radiolinkrecoveryfailed" in low:
        return RADIO_LOCK
    if "stream_loss" in low or "stream lost" in low or code == STREAM_LOSS:
        return STREAM_LOSS
    # "EEG stream not running": the Arm liveness wording (follow-up) for the
    # same gate failure that read "Board configuration not yet confirmed" before.
    if ("board configuration not yet confirmed" in low or "configuration recovery" in low
            or "eeg stream not running" in low):
        return BOARD_CONFIGURATION_UNCONFIRMED
    if code == HEADSET_NOT_PREPARED or "headset not prepared" in low or "headset could not be woken" in low:
        return HEADSET_NOT_PREPARED
    # review: a text carrying ``physical_sd_close_failed`` never reaches
    # here (``needs_power_cycle`` returned above), so only
    # the ordinary end-of-Run SD close failure is matched.
    if "sd close" in low and "acknowledg" in low:
        return SD_CLOSE_ACK_MISSING
    return None


TIME_LIMIT_RESUME_REASON = "auto_retry_time_limit"
TIME_LIMIT_STOPPED_TEXT = "stopped at the 30-minute limit of automatic retries"


def is_time_limit_refusal(result: dict) -> bool:
    """True when a recovery result is the retry's own resume refused at the 30-minute deadline."""

    return (result.get("reason_code") == TIME_LIMIT_RESUME_REASON
            or str(result.get("reason") or "").startswith(TIME_LIMIT_RESUME_REASON))


class RetryContinue:
    """``should_continue`` for a recovery: False once the retry is cancelled by a person or the
    Run's 30-minute deadline holds. ``stop_reason()`` says which, so the evidence record never
    attributes a deadline stop to the operator."""

    def __init__(self, cancel_reason, time_is_up_now) -> None:
        self._cancel_reason = cancel_reason
        self._time_is_up_now = time_is_up_now

    def stop_reason(self) -> Optional[str]:
        if self._cancel_reason():
            return "operator"
        if self._time_is_up_now():
            return "time_limit"
        return None

    def __call__(self) -> bool:
        return self.stop_reason() is None


def deadline_wait_text(original: Any, *, wait_s: float, limit_s: float, purpose: str) -> str:
    """The pause text while the LAST wait (cut to the 30-minute deadline) runs."""

    prevent = ("press Cancel automatic retry to stop waiting now" if purpose == "main"
               else "press Stop or End campaign to stop waiting now")
    return (f"{original or ''} Automatic retries stop at the {int(limit_s // 60)}-minute limit in "
            f"{int(wait_s)} s; nothing more will be tried after that ({prevent}).").lstrip()


def retry_pause_text(original: Any, *, wait_s: float, number: int, max_retries: int, cause: str,
                     purpose: str = "hardware_system_test") -> str:
    """The pause text while an automatic retry waits (shared by both campaign paths).

    For the long-pause Arm refusal the recovery refills the 3-press Arm budget before its
    Arm (technical validation: the Arm Restart; Main: the attempt count only), so the text
    says that and states the cap instead of "uses one of the 3 Arm attempts"."""

    # Review: name the control that really works. A paused Main collection has no End
    # (409 main_end_confirm_required without an explicit confirm) and no visible Stop; it has Cancel automatic retry
    # (POST /api/campaign/auto-retry/cancel). Technical validation: Stop or End campaign.
    prevent = ("press Cancel automatic retry to prevent it" if purpose == "main"
               else "press Stop or End campaign to prevent it")
    head = (
        f"{original or ''} The app will try to recover by itself in {int(wait_s)} s "
        f"(automatic retry {number} of {max_retries}); {prevent}. "
    ).lstrip()
    if cause in ARM_RESTART_CAUSES:
        what = ("resets the pre-run checks attempt count only (the pair state and the slot are kept)"
                if purpose == "main" else "restarts the pre-run checks")
        return head + (
            f"This recovery {what}, which refills the 3 pre-run checks attempts; at most {max_retries} automatic "
            f"retries are made, so at most {max_retries} resets and {max_retries} runs of the pre-run checks in this streak."
        )
    return head + "Each automatic run of the pre-run checks that fails uses one of its 3 attempts."


def cause_after_failed_recovery(cause: str, recovery_reason: Any) -> str:
    """The cause the NEXT retry recovers from after a failed recovery.

    when the retry's own re-arm was refused after its wait because the Cyton was
    not provably in default mode, the next retry recovers from that (Arm restart, then
    the configuration recovery). Every other failed recovery keeps its cause. A contact
    failure never reaches here (it stops the retries first)."""

    if classify_retry_cause(None, recovery_reason) == CYTON_MODE_UNPROVEN:
        return CYTON_MODE_UNPROVEN
    return cause


# ------------------------------------------------------------- stop rules
def _normalise_reason(raw: Any) -> str:
    text = str(raw or "").strip().lower()
    # Tokens that carry letters but are only identities: uuids, long hex ids, Run ids, card file names.
    text = re.sub(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", "#", text)
    text = re.sub(r"\bobci_[0-9a-f]{2}\.txt\b", "obci_#.txt", text)
    text = re.sub(r"\b(?=[0-9a-f]*\d)[0-9a-f]{8,}\b", "#", text)
    text = re.sub(r"\brun-[0-9a-z-]+\b", "run-#", text)
    text = re.sub(r"\d+(?:\.\d+)?", "#", text)
    return re.sub(r"\s+", " ", text)


def failed_recovery_step(result: dict) -> str:
    """The name of the recovery step that failed (the last step run; recovery stops at the first failure)."""

    steps = [s for s in (result.get("steps") or []) if isinstance(s, dict)]
    return str(steps[-1].get("step") or "unknown") if steps else "unknown"


def failure_signature(candidate: dict) -> tuple[str, str, str]:
    """(check, reason code, reason text) of a failure, for the "same twice in a row" rule.

    A Run failure: the classified cause, the pause code and the normalised reason text.
    A failed recovery step (-11-08: a failed recovery step is a check failing)
    the cause, the step name and the normalised reason the recovery gave."""

    if candidate.get("recovery_step") is not None:
        return (str(candidate.get("cause") or ""),
                "recovery:" + str(candidate["recovery_step"]).strip().lower(),
                _normalise_reason(candidate.get("recovery_reason")))
    return (
        str(candidate.get("cause") or ""),
        str(candidate.get("reason_code") or "").strip().lower(),
        _normalise_reason(candidate.get("raw_reason")),
    )


def reset_stop_rule_state(state: dict) -> None:
    """A person's Resume or Re-arm starts the rules afresh."""

    state["auto_retry_last_failure"] = None
    state["auto_retry_run_started_at"] = {}


def reset_accepted_run(state: dict) -> None:
    """An accepted Run ends the "in a row" streak and the 30-minute window."""

    reset_stop_rule_state(state)


def retry_deadline(state: dict, run_index: Any, now: float, limit_s: float) -> float:
    """The wall-clock deadline of this Run's automatic retries: ``limit_s`` after the START of its
    first automatic retry (registered here on first use). Retried Run time counts."""

    started = state.get("auto_retry_run_started_at")
    if not isinstance(started, dict):
        started = {}
        state["auto_retry_run_started_at"] = started
    key = str(run_index)
    if key not in started:
        started[key] = float(now)
    return float(started[key]) + float(limit_s)


def time_is_up(state: dict, run_index: Any, now: float, limit_s: float) -> bool:
    """True when nothing may start any more: the clock has reached the Run's deadline."""

    started = (state.get("auto_retry_run_started_at") or {}).get(str(run_index))
    return started is not None and float(now) >= float(started) + float(limit_s)


def stop_pause_text(outcome: str, candidate: dict, *, limit_s: float = RETRY_TIME_LIMIT_S) -> str:
    """The plain-English console line for a stop: names the check and the reason."""

    check = str(candidate.get("cause") or "unknown check").replace("_", " ")
    if candidate.get("recovery_step") is not None:
        reason = (f'the recovery step "{str(candidate["recovery_step"]).replace("_", " ")}" '
                  f'failed: {str(candidate.get("recovery_reason") or "").strip() or "no reason was recorded"}')
    else:
        reason = str(candidate.get("raw_reason") or "").strip() or "no reason was recorded"
    if outcome == SAME_FAILURE_TWICE:
        return (f'Automatic retries stopped: the check "{check}" failed twice in a row for the same '
                f"reason ({reason}). Retrying again would not help. It needs you now.")
    return (f"Automatic retries stopped: they have been trying to recover this Run for "
            f"{int(limit_s // 60)} minutes, which is the most allowed. "
            f'The last check that failed was "{check}" ({reason}). It needs you now.')


def retry_stop_rule(state: dict, candidate: dict, *, now: float,
                    time_limit_s: float = RETRY_TIME_LIMIT_S,
                    same_failure_stop: bool = True) -> Optional[tuple[str, str]]:
    """``(outcome, plain text)`` when automatic retrying must stop, else None.

    Called once per failure (a Run failure, or a failed recovery step) before the next retry is
    scheduled. The failure is recorded so the next one can be compared with it. The 30 minutes
    are wall-clock from the start of this Run's first automatic retry (registered on the first
    call)."""

    run_index = candidate.get("run_index")
    signature = list(failure_signature(candidate))
    last = state.get("auto_retry_last_failure")
    state["auto_retry_last_failure"] = {"run_index": run_index, "signature": signature}
    deadline = retry_deadline(state, run_index, now, time_limit_s)
    if (same_failure_stop and isinstance(last, dict) and last.get("run_index") == run_index
            and list(last.get("signature") or []) == signature):
        return (SAME_FAILURE_TWICE, stop_pause_text(SAME_FAILURE_TWICE, candidate))
    if float(now) >= deadline:
        return (RETRY_TIME_LIMIT_REACHED,
                stop_pause_text(RETRY_TIME_LIMIT_REACHED, candidate, limit_s=time_limit_s))
    return None


def shortened_wait(state: dict, run_index: Any, now: float, wait_s: float, limit_s: float) -> float:
    """The wait, cut to the time left before the Run's 30-minute deadline."""

    left = retry_deadline(state, run_index, now, limit_s) - float(now)
    return max(0.0, min(float(wait_s), left))

# ---------------------------------------------------------------- recovery port
class RecoveryActions(Protocol):
    """What a retry runs once its wait is over (production: ``eeg.campaign_auto_recovery``)."""

    async def recover(
        self, *, cause: str, campaign: dict, should_continue: Callable[[], bool]
    ) -> dict:
        """Recover and re-arm. Returns at least ``{"resumed": bool, "steps": [...],
        "reason": str}``; ``"contact_qc_failure": True`` when a contact check (or the
        Arm's contact step) failed naming channels, ``"needs_human": True`` for any
        other refusal that waiting cannot fix. ``should_continue()`` turns False when
        the operator stops/ends the campaign; the recovery then returns without
        re-arming."""


class AutoRetryPolicy:
    """The injectable parts of the retry: the recovery, the waits, sleep and clock."""

    def __init__(
        self,
        actions: RecoveryActions,
        *,
        waits_s: tuple[float, ...] = RETRY_WAITS_S,
        sleep: Optional[Callable[[float], Awaitable[Any]]] = None,
        clock: Optional[Callable[[], float]] = None,
        cancel_wait_s: float = 5.0,
        retry_time_limit_s: float = RETRY_TIME_LIMIT_S,
        same_failure_stop: bool = True,
    ) -> None:
        import time

        if not waits_s:
            raise ValueError("at least one retry wait is required")
        self.actions = actions
        self.waits_s = tuple(float(w) for w in waits_s)
        self.sleep = sleep or asyncio.sleep
        self.clock = clock or time.time
        #: How long an operator Stop/End waits for a recovering retry to notice the cancel.
        self.cancel_wait_s = float(cancel_wait_s)
        #: the cumulative automatic-retry time of one Run after which retrying stops.
        self.retry_time_limit_s = float(retry_time_limit_s)
        #: stop on the same check failing for the same reason twice in a row.
        self.same_failure_stop = bool(same_failure_stop)

    @property
    def max_retries(self) -> int:
        return len(self.waits_s)

    def wait_for(self, retry_number: int) -> float:
        return self.waits_s[retry_number - 1]


# ------------------------------------------------------- held stream (D-163)
#: D-163 (human researcher, 3 Dec; PM ruling pm339 Q8): a pause keeps the board
#: streaming, like technical validation, and the board is released after 2 hours of
#: pause to save its battery. Counted from the START of the pause episode; automatic
#: retries do not restart it; it resets only when a Run starts recording.
PAUSE_STREAM_RELEASE_LIMIT_S = 7200.0
PAUSE_TIME_LIMIT_REASON = "pause_time_limit"
#: eeg-review F5: a failed 2 h release is tried once more after this wait; then the
#: board stays held and the status says the operator must release it.
RELEASE_RETRY_S = 60.0
START_IN_FLIGHT_POLL_S = 5.0
#: eeg-review F1 (realign): a Run start waits at most this long for a release already
#: in flight (an operator Stop's release, pm343 Q8, runs after Stop returns) before it
#: judges the board; past it the start is refused, never run on a board being released.
RELEASE_IN_FLIGHT_WAIT_S = 30.0
RELEASE_FAILED_NEXT_STEP_TEXT = (
    "The EEG board could not be released automatically, so it is still streaming. "
    "Set EEG to Off in the side panel to release it."
)
EEG_OFF_RELEASE_REASON = "eeg_off"
STREAM_LOSS_RELEASE_REASON = "stream_loss"
#: pm339 Q8/Q9: Stop while an automatic retry was waiting (TV and Main). Says what
#: happened and the next step on that page.
OPERATOR_STOP_WHILE_WAITING_TEXT = (
    "Stop was pressed while the campaign was waiting to retry, so the automatic retry was cancelled "
    "and the EEG board was released. The campaign is paused; everything recorded so far is kept. "
    "Stop put the headset back to its normal settings. Press Connect both devices (Preparation step 2), "
    "then press Resume."
)
OPERATOR_STOP_RELEASE_REASON = "operator_stop"
#: pm343 (A1 consistency): when the automatic retry gives up after a stream loss, EEG
#: is set to Off (the board released, as plan A1's reconnect does outside a Run) and
#: the pause says so with the next step. TV and Main alike.
STREAM_LOSS_GIVE_UP_EEG_OFF_TEXT = (
    "EEG was set to Off to release the board. Check that the board is switched on and the "
    "dongle is plugged in, set EEG to Real, then press Resume."
)
_GIVE_UP_EEG_OFF_TASKS: set = set()


def give_up_pause_text(original: Any, reason: str, cause: Any) -> str:
    """The pause line after the automatic retry gave up (TV and Main share it)."""

    text = f"{original or ''} Automatic recovery stopped: {reason}."
    if cause == STREAM_LOSS:
        text = f"{text} {STREAM_LOSS_GIVE_UP_EEG_OFF_TEXT}"
    return f"{text} It needs you now.".strip()


def eeg_off_after_stream_loss_give_up(executor, cause: Any) -> Optional[asyncio.Task]:
    """pm343: after a give-up whose cause is a stream loss, ask the executor to set EEG
    Off (``executor.eeg_off_after_stream_loss``, looked up with ``getattr``; the live
    executors call ``eeg.app_runtime.state.release_eeg_after_stream_loss``, plan A1's
    one release). Scheduled on the running loop, since the give-up is synchronous; a
    failure is logged and never breaks the pause. None when nothing was scheduled."""

    if cause != STREAM_LOSS:
        return None
    hook = getattr(executor, "eeg_off_after_stream_loss", None)
    if not callable(hook):
        return None
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return None

    async def run() -> None:
        try:
            await hook()
        except Exception as exc:  # noqa: BLE001 -- the pause text still gives the step
            logger.error("EEG Off after the stream-loss give-up failed: %s: %s", type(exc).__name__, exc)

    task = loop.create_task(run(), name="eeg-off-after-stream-loss-give-up")
    _GIVE_UP_EEG_OFF_TASKS.add(task)
    task.add_done_callback(_GIVE_UP_EEG_OFF_TASKS.discard)
    return task


class StreamHold:
    """The one owner of a board stream left running between Runs (D-163, plan C2).

    One per application (``eeg.routes_campaign.stream_hold_for``), shared by the
    technical-validation campaign, the Main collection and a plain Run that aborted,
    so the rule is the same everywhere:

    * ``mark_held()`` -- a Run ended and left the board streaming (completed with
      more Runs to follow, or aborted);
    * ``pause_started()`` -- a pause episode begins (or continues): the 2 h timer is
      armed once, from the episode's start; later calls (an automatic retry's pause, a
      refused Resume) keep the same due time;
    * ``run_started_recording()`` -- a Run owns the board: hold, timer and episode end;
    * ``release(reason)`` -- release at once (an operator Stop, campaign end, End);
      Main's strict semantics: on a raise or ``{"status": "error"}`` the hold is KEPT
      and ``release_error`` says so (the page shows "release failed, board still held");
    * on expiry the timer calls ``release(PAUSE_TIME_LIMIT_REASON)``.

    ``stopper`` is the conductor runtime's ``stop_eeg_stream`` (``BrainFlowManager.stop``),
    exactly as a plain Run's end releases. ``sleep``/``clock`` are injectable (the retry
    policy's, ``AutoRetryPolicy.sleep``/``clock``).
    """

    def __init__(
        self,
        stopper: Callable[[], Awaitable[Any]] | None = None,
        *,
        limit_s: float = PAUSE_STREAM_RELEASE_LIMIT_S,
        sleep: Optional[Callable[[float], Awaitable[Any]]] = None,
        clock: Optional[Callable[[], float]] = None,
    ) -> None:
        import time

        self.stopper = stopper
        self.limit_s = float(limit_s)
        self.sleep = sleep or asyncio.sleep
        self.clock = clock or time.time
        self.held = False
        #: a Run start owns the board from before its headset wake to the start door's
        #: return; nothing releases underneath it (eeg-review F4).
        self.start_in_flight = False
        self.episode_started_at: Optional[float] = None
        self.due_at: Optional[float] = None
        self.release_error: Optional[str] = None
        self.last_release: Optional[dict] = None
        self.owner: Optional[str] = None
        self._task: Optional[asyncio.Task] = None
        self._listeners: list[Callable[[dict], Any]] = []
        #: set while ``release()`` awaits its stopper (eeg-review F1, realign).
        self._release_done: Optional[asyncio.Event] = None
        #: tasks that may release shortly (a plain Run's abort watcher).
        self._pending_releases: set = set()

    # -- configuration -----------------------------------------------------
    def configure(self, *, sleep=None, clock=None, stopper=None) -> None:
        if sleep is not None:
            self.sleep = sleep
        if clock is not None:
            self.clock = clock
        if stopper is not None:
            self.stopper = stopper

    def add_listener(self, listener: Callable[[dict], Any]) -> None:
        if listener not in self._listeners:
            self._listeners.append(listener)

    def _notify(self) -> None:
        snapshot = self.status()
        for listener in list(self._listeners):
            try:
                listener(snapshot)
            except Exception:  # noqa: BLE001 -- a listener never breaks the hold
                logger.exception("stream hold listener failed")

    # -- state changes -----------------------------------------------------
    def mark_held(self, owner: Optional[str] = None) -> None:
        self.held = True
        if owner:
            self.owner = str(owner)
        self.last_release = None
        self._notify()

    def run_started_recording(self) -> None:
        """A Run owns the board: the hold, the timer and the pause episode end."""

        self.held = False
        self.release_error = None
        self._cancel_timer()
        self.episode_started_at = None
        self.due_at = None
        self._notify()

    def pause_started(self, *, sleep=None, clock=None) -> Optional[float]:
        """Arm the 2 h release for the current pause episode (idempotent).

        Returns the due time (clock seconds), or None when nothing is held."""

        self.configure(sleep=sleep, clock=clock)
        if not self.held:
            return None
        if self.episode_started_at is None:
            self.episode_started_at = float(self.clock())
            self.due_at = self.episode_started_at + self.limit_s
        if self._task is None or self._task.done():
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                loop = None
            if loop is not None:
                self._task = loop.create_task(self._expire(), name="eeg-stream-hold-2h")
        self._notify()
        return self.due_at

    def cancel_timer(self) -> None:
        """Stop the timer without ending the episode (the due time is kept)."""

        self._cancel_timer()

    def _cancel_timer(self) -> None:
        task, self._task = self._task, None
        if task is not None and not task.done() and task is not asyncio.current_task():
            task.cancel()

    async def _expire(self) -> None:
        """At the due time: release; while a start owns the board, wait for it (a
        start that records ends the episode; a refused one leaves the hold due). A
        failed release is tried ONCE more after ``RELEASE_RETRY_S`` (eeg-review F5);
        if that fails too the hold stays, and the status names the operator's step."""

        try:
            attempts = 0
            while True:
                due = self.due_at
                if due is None or not self.held:
                    return
                remaining = float(due) - float(self.clock())
                if remaining > 0:
                    await self.sleep(remaining)
                    continue
                if self.start_in_flight:
                    await self.sleep(START_IN_FLIGHT_POLL_S)
                    continue
                attempts += 1
                try:
                    await self.release(PAUSE_TIME_LIMIT_REASON)
                except asyncio.CancelledError:
                    raise
                except Exception:  # noqa: BLE001 -- recorded by release()
                    logger.exception("stream hold: the 2 h release failed")
                if not self.held or attempts >= 2:
                    return
                await self.sleep(RELEASE_RETRY_S)
        except asyncio.CancelledError:
            raise

    def track_pending_release(self, task: "asyncio.Future") -> None:
        """Record a task that may release the board shortly (a plain Run's abort
        watcher, ``eeg.routes_campaign.hold_plain_run_after_abort``), so a Run start
        can wait for it (``wait_for_release_in_flight``)."""

        self._pending_releases.add(task)
        task.add_done_callback(self._pending_releases.discard)

    def release_in_flight(self) -> bool:
        done = self._release_done
        return done is not None and not done.is_set()

    async def wait_for_release_in_flight(
        self, *, include_pending: bool = True, timeout_s: float = RELEASE_IN_FLIGHT_WAIT_S,
    ) -> bool:
        """Wait, bounded, for a release already in flight (and, with
        ``include_pending``, for the tracked tasks that may release) to finish.

        eeg-review F1 (realign): an operator Stop's release (pm343 Q8) runs after the
        Stop returns and clears the board only at its end, so a Start judged during it
        would pass "Board must be streaming" and then lose the board. True when nothing
        is (any longer) in flight; False when the bound passed first."""

        loop = asyncio.get_running_loop()
        deadline = loop.time() + max(0.0, float(timeout_s))
        current = asyncio.current_task()
        while True:
            waits: list = []
            created: list = []
            done = self._release_done
            if done is not None and not done.is_set():
                waiter = asyncio.ensure_future(done.wait())
                created.append(waiter)
                waits.append(waiter)
            if include_pending:
                waits.extend(t for t in list(self._pending_releases) if not t.done() and t is not current)
            if not waits:
                return True
            remaining = deadline - loop.time()
            if remaining <= 0:
                for waiter in created:
                    waiter.cancel()
                return False
            # A tracked task is never cancelled here: it belongs to its owner.
            await asyncio.wait(waits, timeout=remaining)
            for waiter in created:
                if not waiter.done():
                    waiter.cancel()

    async def release(self, reason: str) -> Optional[dict]:
        """Release a held stream now. None when nothing is held or a start owns it."""

        if not self.held or self.start_in_flight:
            return None
        if reason != PAUSE_TIME_LIMIT_REASON:
            self._cancel_timer()
        stopper = self.stopper
        if not callable(stopper):
            return None
        self.held = False
        release_done = self._release_done = asyncio.Event()
        try:
            try:
                released = await stopper()
            except BaseException as exc:
                # Not released: keep the hold (and the episode), so the next release tries
                # again; the page says "release failed, board still held".
                self.held = True
                self.release_error = f"{type(exc).__name__}: {exc}"
                self._notify()
                raise
            if isinstance(released, dict) and released.get("status") == "error":
                # eeg-review F2: ``BrainFlowManager.stop`` RETURNS its failure.
                self.held = True
                self.release_error = f"stream stop returned an error: {released.get('error') or 'unknown error'}"
                self._notify()
                return released
            status = released.get("status") if isinstance(released, dict) else released
            self.release_error = None
            self.last_release = {
                "reason": str(reason),
                "status": str(status),
                "at": float(self.clock()),
                "episode_started_at": self.episode_started_at,
            }
            self._cancel_timer()
            self.episode_started_at = None
            self.due_at = None
            self._notify()
            return released
        finally:
            # the bookkeeping above is done: a waiting Run start judges the board now
            release_done.set()

    def released_elsewhere(self, reason: str) -> None:
        """The board was released by another path (the side-panel EEG Off -- the
        page's "Release the board now" -- or the stream-loss release, plan A1): the
        hold and its 2 h timer end, and the release is recorded under ``reason``."""

        if not self.held and self.episode_started_at is None:
            return
        self._cancel_timer()
        self.held = False
        self.release_error = None
        self.last_release = {
            "reason": str(reason),
            "status": "released_elsewhere",
            "at": float(self.clock()),
            "episode_started_at": self.episode_started_at,
        }
        self.episode_started_at = None
        self.due_at = None
        self._notify()

    def status(self) -> dict:
        """Fields the page needs (server times are clock seconds, UTC epoch in production)."""

        if self.held and self.release_error:
            state = "release_failed_still_held"
        elif self.held and self.due_at is not None:
            state = "held_release_due"
        elif self.held:
            state = "held"
        elif self.last_release is not None:
            state = "released"
        else:
            state = "none"
        return {
            "state": state,
            "held": bool(self.held),
            "owner": self.owner,
            "limit_s": self.limit_s,
            "episode_started_at": self.episode_started_at,
            "release_due_at": self.due_at,
            "release_error": self.release_error,
            "next_step": RELEASE_FAILED_NEXT_STEP_TEXT if state == "release_failed_still_held" else None,
            "last_release": dict(self.last_release) if self.last_release else None,
        }


# ---- shared controller helpers (eeg-review F3: one copy for TV and Main) ----------
def releaser_takes_reason(releaser: Callable[..., Any]) -> bool:
    """True when ``releaser`` accepts a positional ``reason`` (eeg-review F4: decided
    from its signature, never by catching a TypeError the stop itself might raise)."""

    import inspect

    try:
        params = list(inspect.signature(releaser).parameters.values())
    except (TypeError, ValueError):
        return False
    return any(
        p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD, p.VAR_POSITIONAL) for p in params
    )


async def call_releaser(releaser: Callable[..., Awaitable[Any]], reason: Optional[str]) -> Any:
    if reason is not None and releaser_takes_reason(releaser):
        return await releaser(reason)
    return await releaser()


def record_release_outcome(state: dict, released: Any, *, reason: Optional[str], at: str) -> Optional[str]:
    """Record a release in a controller's durable state. Returns the error text when
    the stop RETURNED its failure (``{"status": "error"}``, eeg-review F2), else None;
    a release of nothing (None) records nothing."""

    if released is None:
        return None
    status = released.get("status") if isinstance(released, dict) else released
    if status == "error":
        text = (released.get("error") if isinstance(released, dict) else None) or "unknown error"
        state["stream_release_error"] = f"stream stop returned an error: {text}"
        return state["stream_release_error"]
    state["stream_release"] = {"status": str(status), "at": at, "reason": reason}
    state.pop("stream_release_error", None)
    return None


def copy_state_fields(state: dict, keys) -> dict:
    """Copies of the named stored fields only (an absent one is left out), normalised
    by the same JSON round trip ``status()`` applies to the whole state."""

    return json.loads(json.dumps({key: state[key] for key in keys if key in state}))


def executor_stream_hold_status(executor) -> Optional[dict]:
    status_fn = getattr(executor, "stream_hold_status", None)
    if not callable(status_fn):
        return None
    try:
        return status_fn()
    except Exception:  # noqa: BLE001 -- evidence only
        return None


def hold_executor_stream_for_pause(executor, policy) -> bool:
    """D-163: keep the executor's held stream through the pause and arm the 2 h
    release with the retry policy's sleep and clock. False when the executor has no
    pause hold (the caller then keeps the earlier release-at-once rule). Raises when
    the hold could not be kept."""

    holder = getattr(executor, "hold_stream_for_pause", None)
    if not callable(holder) or executor_stream_hold_status(executor) is None:
        return False
    holder(
        sleep=getattr(policy, "sleep", None) if policy is not None else None,
        clock=getattr(policy, "clock", None) if policy is not None else None,
    )
    return True


# ---------------------------------------------------------------------- ledger
def append_ledger(data_root: str | Path, entry: dict) -> None:
    """Append one retry record (durable, atomic). Raises on failure; callers decide."""

    root = Path(data_root)
    path = root / LEDGER_FILENAME
    try:
        entries = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(entries, list):
            entries = []
    except (OSError, ValueError):
        entries = []
    entries.append({"schema": LEDGER_SCHEMA, **entry})
    root.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(entries, indent=2, sort_keys=True), encoding="utf-8")
    os.replace(tmp, path)


def read_ledger(data_root: str | Path) -> list[dict]:
    try:
        entries = json.loads((Path(data_root) / LEDGER_FILENAME).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    return [e for e in entries if isinstance(e, dict)] if isinstance(entries, list) else []


def describe(entry: dict) -> str:
    """One plain line for the attempts table / server log."""

    steps = entry.get("steps") or []
    step_text = ", ".join(
        f"{s.get('step')}={s.get('status')}" for s in steps if isinstance(s, dict)
    ) or "none"
    return (
        f"automatic retry {entry.get('retry_number')} of {entry.get('max_retries')} "
        f"after {entry.get('cause')} (Run {entry.get('run_index')}): waited "
        f"{entry.get('wait_s')} s; recovery: {step_text}; outcome: {entry.get('outcome')}"
        + (f" ({entry.get('reason')})" if entry.get("reason") else "")
    )


__all__ = [
    "ARM_RESTART_CAUSES",
    "ADHERENCE_STOP",
    "AutoRetryPolicy",
    "BOARD_RECOVERY_CAUSES",
    "BOUNDARY_OVER_LIMIT",
    "HEADSET_TIMING_CAUSES",
    "LOOP_DIED_REASON_CODE",
    "CYTON_MODE_UNPROVEN",
    "IMPEDANCE_NON_EVALUABLE",
    "IN_AUTO_RETRY",
    "LEDGER_FILENAME",
    "MAX_AUTO_RETRIES",
    "RETRYABLE_CAUSES",
    "RETRY_TIME_LIMIT_REACHED",
    "RETRY_TIME_LIMIT_S",
    "SAME_FAILURE_TWICE",
    "RetryContinue",
    "is_time_limit_refusal",
    "TIME_LIMIT_RESUME_REASON",
    "OPERATOR_STOP_RELEASE_REASON",
    "PAUSE_STREAM_RELEASE_LIMIT_S",
    "PAUSE_TIME_LIMIT_REASON",
    "StreamHold",
    "RELEASE_RETRY_S",
    "RELEASE_FAILED_NEXT_STEP_TEXT",
    "call_releaser",
    "executor_stream_hold_status",
    "hold_executor_stream_for_pause",
    "record_release_outcome",
    "releaser_takes_reason",
    "OPERATOR_STOP_WHILE_WAITING_TEXT",
    "TIME_LIMIT_STOPPED_TEXT",
    "deadline_wait_text",
    "failed_recovery_step",
    "reset_accepted_run",
    "retry_deadline",
    "shortened_wait",
    "time_is_up",
    "STOP_PAUSE_CODES",
    "failure_signature",
    "reset_stop_rule_state",
    "retry_stop_rule",
    "RETRY_PURPOSES",
    "RETRY_WAITS_S",
    "QUEST_REFRESH_NOT_VERIFIED",
    "RecoveryActions",
    "VR_ACK_TIMEOUT",
    "append_ledger",
    "cause_after_failed_recovery",
    "classify_retry_cause",
    "needs_power_cycle",
    "with_power_cycle_instruction",
    "POWER_CYCLE_TEXT",
    "SITTING_CHECK_INFORMATION_ONLY_TEXT",
    "describe",
    "is_contact_qc_failure",
    "is_impedance_non_evaluable",
    "read_ledger",
    "retry_pause_text",
]
