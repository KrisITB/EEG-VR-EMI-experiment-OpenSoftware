"""One-press campaign orchestrator.

One Start press on the Pre-run page runs a whole campaign of ``N`` Runs:

- ``purpose="main"`` runs the Main planned Run count (PM pm162): recorded at the first Main
  booking, configured (``design.main_planned_run_count``) before it, 24 by default.
- ``purpose="hardware_system_test"`` takes an operator run count, an even number 2..24
  (whole reversal pairs).

This module is deliberately a thin loop over the *existing* single-Run
machinery. It owns no acquisition, QC or timing logic and changes no
threshold or acceptance policy:

- Each Run is started and executed by an injected :class:`CampaignExecutor`
  (production: the same ``start_protocol`` door plain Start uses; tests: a
  real ``ProtocolConductor`` on emulators).
- The boundary-contact schedule (N Runs -> N + 1 scans, 25 for 24)
  is *already* enforced inside the conductor and persisted on disk by
  ``eeg.protocol_execution.boundary_contact``; the orchestrator neither
  re-implements nor bypasses it, it only makes sure the next Run is only
  started when the durable state says it may be.
- A documented boundary-contact block (OF-08) and a pair-state Stopped/
  Paused make the campaign PAUSE (state ``paused``, reason code, next
  action) -- they never make it fail and never let a Run start into a
  known block.
-: a paused campaign continues ONLY through Resume (every pre-run
  check, the same attempt Arm ran, then :meth:`continue_after_arm`, which also runs the
  pair-state Continue (through ``executor.resume_pair_state``)
  when the pair needs it) or is ended (:meth:`end`, terminal state ``ended``,
  completed Runs kept). Restart maps to the existing pair-state Restart.
- Progress is durable (``campaign_state.json`` under the data root), so a
  process restart finds an interrupted campaign as ``paused`` rather than
  silently forgetting how many Runs were done.

The human-acceptance step of the *main* attempt-registry flow
(``human_acceptance_required``) belongs to the main executor, not to this
loop -- see the report of the change that introduced this module.
"""

from __future__ import annotations

import asyncio
import contextvars
import functools
import json
import threading
import logging
import os
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Optional, Protocol

from eeg import campaign_attempt_table, campaign_auto_retry, pair_recovery, pair_rerecord, runtime_carryover
from eeg import headset_health_log
from eeg.protocol_execution import boundary_contact, post_scan_not_valid
from eeg.run_count import (
    MAIN_PLANNED_RUN_COUNT_INVALID,
    configured_main_planned_run_count,
    main_planned_run_count,
    main_planned_run_count_refusal,
    study_run_count,
    validate_main_planned_run_count,
)
from eeg.runtime_fingerprint import is_known_fingerprint

logger = logging.getLogger("eeg.campaign")

#: True inside an automatic retry's own recovery (and every task it starts), so a
#: resume the retry itself causes is not mistaken for the operator's own Re-arm.
_IN_AUTO_RETRY: contextvars.ContextVar[bool] = campaign_auto_retry.IN_AUTO_RETRY

CAMPAIGN_SCHEMA = "campaign_one_press.v1"
CAMPAIGN_STATE_FILENAME = "campaign_state.json"
PLACEMENT_CONFIRMATION_REQUIRED = "placement_confirmation_required"
PLACEMENT_CONFIRMATION_REQUIRED_MESSAGE = (
    "Confirm the headset placement first: enter your name and "
    "confirm it. Each Start and each Resume needs a fresh confirmation."
)

#: The Main slot pool and the DEFAULT Main planned count (24; PM pm162). Main plans the
#: configured/recorded count (``eeg.run_count.main_planned_run_count``); this constant is
#: never a gate.
MAIN_RUN_COUNT = study_run_count()
#: A Main Start whose count is not the planned count.
MAIN_RUN_COUNT_NOT_PLANNED = "campaign_main_run_count_not_planned"
MIN_RUN_COUNT = 2
#: The Run sequence allocation holds the study count of slots; no campaign plans more.
MAX_RUN_COUNT = study_run_count()

PURPOSES = ("main", "hardware_system_test")

#: "Stop this Run now" and "Pause after this pair"
#: replace "Pause after this Run". Both are operator actions, never failures (never retried).
OPERATOR_STOPPED_RUN_REASON_CODE = campaign_auto_retry.OPERATOR_STOPPED_RUN_REASON_CODE
OPERATOR_STOP_WHILE_WAITING_TEXT = campaign_auto_retry.OPERATOR_STOP_WHILE_WAITING_TEXT
OPERATOR_STOPPED_ABORT_REASON = campaign_auto_retry.OPERATOR_STOPPED_ABORT_REASON
PAUSE_AFTER_PAIR_REASON_CODE = campaign_auto_retry.PAUSE_AFTER_PAIR_REASON_CODE
#: the operator pair interruption rule: any interruption from the end of a pair's first
#: Run to the end of its second Run re-runs the whole pair; the first Run is kept as a superseded attempt with
#: this reason. An interruption of the first Run re-runs only that Run. Main and technical validation alike.
PAIR_RESTART_REASON_CODE = pair_rerecord.PAIR_INTERRUPTED_REASON
PAIR_RESTART_REASON_TEXT = pair_rerecord.PAIR_INTERRUPTED_TEXT
#: A pause that already leads to the whole pair being repeated through its own recovery (a failed boundary
#: contact scan); the interruption rule is applied when the campaign resumes instead, if still needed.
_PAIR_RESTART_DEFERRED_CODES = frozenset({
    # A failed contact scan, or a not-valid end-of-Run contact check (a board
    # fault, block kind ``post_scan_not_valid``): both are the same block.
    "boundary_contact_blocked",
})


class CampaignError(RuntimeError):
    """Base class; ``reason_code`` is machine-readable for the 409 body."""

    reason_code = "campaign_error"

    def __init__(self, message: str, *, reason_code: Optional[str] = None) -> None:
        super().__init__(message)
        if reason_code:
            self.reason_code = reason_code


class CampaignValidationError(CampaignError, ValueError):
    reason_code = "campaign_invalid_request"


class CampaignStateError(CampaignError):
    reason_code = "campaign_state_conflict"


def recorded_run_count(data_root: Any, campaign_id: Any) -> Optional[int]:
    """The planned Run count the campaign recorded at creation, read from ``campaign_state.json`` for that
    campaign id; ``None`` when no campaign id is given or the saved state is another campaign's."""

    if not campaign_id:
        return None
    try:
        saved = json.loads((Path(data_root) / CAMPAIGN_STATE_FILENAME).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    count = saved.get("run_count") if saved.get("campaign_id") == campaign_id else None
    return int(count) if isinstance(count, int) and not isinstance(count, bool) else None


def validate_run_count(purpose: str, run_count: Any, *, main_planned: Optional[int] = None) -> int:
    """Return the effective Run count for ``purpose`` or raise.

    ``main`` runs the Main planned count (PM pm162): ``main_planned`` when given (the caller
    reads it with :func:`main_start_planned_count` -- the count recorded at the first Main
    booking, or the configured ``design.main_planned_run_count`` before it, 24 by default);
    else the configured value. An omitted count means the planned count; any other value
    is refused (``campaign_main_run_count_not_planned``), never silently coerced.
    ``hardware_system_test`` requires an even integer 2..24 (whole reversal pairs). Any
    other purpose has no campaign. The returned count is the campaign's planned Run count.
    """

    if purpose == "main":
        if main_planned is None:
            try:
                main_planned = configured_main_planned_run_count()
            except Exception as exc:  # noqa: BLE001 -- a plain refusal, never a 500
                raise CampaignValidationError(
                    f"The Main planned Run count cannot be read from the study configuration ({exc}).",
                    reason_code=MAIN_PLANNED_RUN_COUNT_INVALID,
                ) from exc
        try:
            planned = validate_main_planned_run_count(main_planned)
        except ValueError as exc:
            raise CampaignValidationError(str(exc), reason_code=MAIN_PLANNED_RUN_COUNT_INVALID) from exc
        if run_count is None or (
            not isinstance(run_count, bool) and isinstance(run_count, int) and run_count == planned
        ):
            return planned
        raise CampaignValidationError(
            f"Main runs the planned count of {planned} Runs (design.main_planned_run_count in the "
            f"study configuration; fixed at the first Main booking); run_count={run_count!r} is not "
            f"accepted. Leave the count out, or send {planned}.",
            reason_code=MAIN_RUN_COUNT_NOT_PLANNED,
        )
    if purpose == "hardware_system_test":
        if (
            isinstance(run_count, bool)
            or not isinstance(run_count, int)
            or not (MIN_RUN_COUNT <= run_count <= MAX_RUN_COUNT)
        ):
            raise CampaignValidationError(
                f"run_count must be a whole number from {MIN_RUN_COUNT} to "
                f"{MAX_RUN_COUNT} for purpose 'hardware_system_test' "
                f"(got {run_count!r}).",
                reason_code="campaign_run_count_out_of_range",
            )
        if run_count % 2:
            # The Runs form odd/even reversal pairs: an odd count leaves a pair incomplete.
            raise CampaignValidationError(
                f"run_count must be an even number of Runs (pairs): {run_count} is odd. "
                f"Use {run_count - 1} or {run_count + 1}.",
                reason_code="campaign_run_count_odd",
            )
        return int(run_count)
    raise CampaignValidationError(
        f"purpose {purpose!r} has no one-press campaign "
        f"(supported: {', '.join(PURPOSES)}).",
        reason_code="campaign_purpose_unsupported",
    )


def main_start_planned_count(study_state: Any) -> int:
    """The Main planned Run count a Main Start must use, read through the step-1 API.

    After the first Main booking: the recorded count, provided the configured value still
    equals it (else refused, ``main_planned_run_count_changed_after_booking``). Before it:
    the configured value (24 by default). Any read failure is a plain refusal."""

    try:
        refusal = main_planned_run_count_refusal(study_state)
        if refusal is None:
            return main_planned_run_count(study_state)
    except Exception as exc:  # noqa: BLE001 -- a plain refusal, never a 500
        raise CampaignValidationError(
            f"The Main planned Run count cannot be read ({exc}).",
            reason_code=getattr(exc, "code", None) or MAIN_PLANNED_RUN_COUNT_INVALID,
        ) from exc
    raise CampaignValidationError(refusal["reason"], reason_code=refusal["code"])


def expected_boundary_scans(run_count: int) -> int:
    """N Runs share their boundaries, giving N + 1 scans (25 for 24)."""

    return int(run_count) + 1


class CampaignExecutor(Protocol):
    """What the loop needs from the surrounding runtime."""

    async def execute_run(self, run_index: int, campaign: dict) -> dict:
        """Start Run ``run_index`` (1-based) and wait until it ends.

        Returns ``{"status": "completed" | "aborted" | "failed",
        "run_id": ..., "reason_code": ..., "reason": ...,
        "boundary_verdict": <optional dict>}``.
        """

    def boundary_block(self) -> Optional[dict]:
        """The active OF-08 boundary-contact block, or None."""

    def last_boundary_verdict(self) -> Optional[dict]:
        """Latest recorded boundary verdict (pass/fail + evidence), or None."""

    def invalidate_boundary(self, reason: str) -> None:
        """End scan sharing (``boundary_contact.invalidate``)."""

    def pair_state(self) -> str:
        """``PairState.value`` of the live pair state machine."""

    async def resume_pair_state(self) -> dict:
        """The existing pair-state Continue (ack given); raises if refused."""

    async def restart_pair_state(self) -> dict:
        """The existing pair-state Restart (ack given)."""

    async def abort_current(self, reason: str) -> Any:
        """Stop the Run in flight through the supported stop path."""

    # Optional (looked up with ``getattr``, like ``release_between_runs``):
    #   def archive_boundary_block(self, campaign_id, reason) -> Optional[dict]
    # moves the active boundary block into the store's history (never deleted).


STREAM_LOSS_NEXT_STEP = (
    "Next: swap the battery or switch the board on, press 'Connect both devices' "
    "(Preparation step 2), then press 'Resume' (the next Run does its own contact check at its start)."
)


def plain_pause_reason(raw_reason: str, sd_file: Optional[str] = None) -> str:
    """Operator-facing wording for a pause; the raw code stays in the state file.

    Only a stream-loss abort is re-worded; any other reason is returned as is.
    """

    text = str(raw_reason or "")
    if "stream_loss" not in text:
        # risk 4: an abort that also failed the SD close or left the board
        # needing configuration recovery names the power cycle (never retried).
        return campaign_auto_retry.with_power_cycle_instruction(text)
    sd = (
        f" The SD file recorded for this Run slot (newest attempt on disk) is {sd_file}."
        if sd_file else ""
    )
    worded = (
        "The EEG board stopped sending data, most likely a flat battery or a lost radio "
        "link. The Run was kept as an aborted attempt." + sd + " " + STREAM_LOSS_NEXT_STEP
    )
    if campaign_auto_retry.needs_power_cycle(text):
        return worded + " " + campaign_auto_retry.POWER_CYCLE_TEXT
    return worded


def _now() -> float:
    return time.time()


class CampaignOrchestrator:
    def __init__(
        self,
        data_root: Path,
        executor: CampaignExecutor,
        *,
        on_complete: Optional[Callable[[], Any]] = None,
        on_failure: Optional[Callable[[], Any]] = None,
        on_end: Optional[Callable[[], Any]] = None,
        confirmation_count: Optional[Callable[[str], int]] = None,
        auto_retry: Optional["campaign_auto_retry.AutoRetryPolicy"] = None,
        headset_health: Optional[Callable[[str], Any]] = None,
        run_active: Optional[Callable[[], bool]] = None,
        signed_content_digest: Optional[Callable[[str], Optional[str]]] = None,
        resign_recorder: Optional[Callable[..., Any]] = None,
    ) -> None:
        # Automatic in-app retry with backoff (Main and technical validation
        # eeg.campaign_auto_retry). None = no automatic retry (pause as before).
        self._auto_retry = auto_retry
        self._retry_task: Optional[asyncio.Task] = None
        self._retry_phase: Optional[str] = None  # None | "waiting" | "recovering"
        self._retry_cancel_reason: Optional[str] = None
        self._retry_candidate: Optional[dict] = None
        # Bumped on every pause: a retry scheduled for one pause never acts on another.
        self._pause_seq = 0
        # how many headset-placement confirmations are recorded for a campaign
        # id. When given, every start and every re-arm-and-resume consumes ONE of
        # them (see :meth:`_consume_confirmation`); None = no confirmation gate
        # (used only by unit tests that build the orchestrator directly).
        self._confirmation_count = confirmation_count
        # (fix/dead-ends-20261115) signature id -> digest of its
        # signed content, read from the stored signature history (current or not).
        # A re-arm compares the signed content, not the id. None = no history wired
        # (unit tests that build the orchestrator directly) ids must then match.
        self._signed_content_digest = signed_content_digest
        # called once when a Re-arm resumes
        # the campaign on a re-signed protocol of identical content (append-only
        # event; the frozen identity keeps the original signature id). None = no log.
        self._resign_recorder = resign_recorder
        # called once when the operator ends a paused campaign -- used to
        # restore the headset if it is not already restored. Never
        # allowed to break the end itself.
        self._on_end = on_end
        # called when a Run fails or the campaign hits an internal error
        # (restore reason "failure"); its result is kept in the state as
        # ``headset_restore``. Never allowed to break the pause itself.
        self._on_failure = on_failure
        # Item 3: called once when the campaign reaches ``complete`` (session
        # end) -- used to restore the headset's saved sleep settings. Never
        # allowed to break the campaign's own close-out.
        self._on_complete = on_complete
        self._path = Path(data_root) / CAMPAIGN_STATE_FILENAME
        # the headset battery/temperature reading, a BLOCKING callable
        # ``(phase) -> dict`` (production: ``vr.headset_health.capture_headset_health``
        # with a 5 s per-call timeout). Taken at campaign start, before each Run and at
        # campaign end; on a worker thread, never on the event loop; never while a Run
        # is active (``run_active``: production reads ``protocol_manager.active_run``).
        # Information only: a failed reading or a failed write is logged and stops
        # nothing; it changes no campaign state. None = no reading (unit tests).
        self._headset_health = headset_health_log.HeadsetHealthLog(self._path.parent, headset_health)
        self._run_active = run_active
        self._headset_health_start_pending = False
        self._headset_health_taken_for: Optional[tuple] = None
        self._executor = executor
        self._task: Optional[asyncio.Task] = None
        self._stop_requested = asyncio.Event()
        # True when the stop in progress is the operator's "Stop this Run now" (its pause
        # code and text); cleared when the loop is launched again.
        self._operator_stop_run = False
        # The attempts-table build (a walk of every attempt folder under data/, about 3 s on the live
        # data) runs on a worker thread when a loop is running; at most one build in flight, with one
        # more queued if another request arrives meanwhile.
        self._attempt_table_task: Optional[asyncio.Future] = None
        self._attempt_table_dirty = False
        # the campaign whose placement confirmation was
        # consumed by a person-initiated Start or Re-arm in THIS backend process (the
        # "current sitting"). In memory only: a backend restart (for example after a
        # code change) is a new sitting. Automatic retries within the sitting are
        # covered by that confirmation; an operator Re-arm consumes a fresh one and
        # starts a new sitting; End/Restart/a new Start clear it.
        self._sitting_campaign_id: Optional[str] = None
        # the last state save that failed (e.g. ENOSPC). The state stays in memory
        # (status reports it) and the save is retried on the next status/Arm.
        self._persist_error: Optional[str] = None
        # pause codes whose save has not completed (named if the loop then dies).
        self._unsaved_pause_codes: list = []
        # the SD button's reopen runs on a worker thread; this lock makes its check-mutate-save
        # atomic against Re-arm and resume's commit to "running" and against any other state save.
        self._state_lock = threading.RLock()
        self._ending = False
        self._loaded_interrupted = False
        self._state = self._load()
        if self._loaded_interrupted:
            # A backend restart is an interruption: a pair whose first Run had ended is recorded again.
            if self._restart_pair_after_interruption(self._interruption()):
                self._try_persist()

    # ------------------------------------------------------------------ state
    @staticmethod
    def _idle_state() -> dict:
        return {
            "schema": CAMPAIGN_SCHEMA,
            # Minted at Start; stamped on every boundary block recorded during
            # the campaign. A legacy saved state has none (``None``).
            "campaign_id": None,
            "state": "idle",
            "purpose": None,
            "run_count": None,
            "completed_runs": 0,
            "current_run": None,
            "expected_boundary_scans": None,
            "run_ids": [],
            "superseded_run_ids": [],
            # Run slot (str index) -> the last attempt of that slot that did not
            # complete: its Run id and how far its stimulus got (Run 6).
            "aborted_runs": {},
            # FR-01: one record per failed pair rewound by recover_failed_pair.
            "pair_recoveries": [],
            # pairs re-recorded because a Run's SD file was missing or unusable.
            # ``rerecord_slots`` are the Run indices still to be re-recorded (odd, then even,
            # before any Run not yet recorded); empty when none is pending.
            "pair_rerecords": [],
            "rerecord_slots": [],
            # The pair interruption rule: one record per pair restarted because it was interrupted between
            # the end of its first Run and the end of its second (the first Run kept as superseded).
            "pair_restarts": [],
            # The last interruption (pause, stop, restart): what a restart at the next Resume records.
            "last_interruption": None,
            "last_boundary_verdict": None,
            "pause_reason_code": None,
            "human_pause_reason": None,
            # The raw machine reason behind human_pause_reason (e.g. stream_loss).
            "pause_raw_reason": None,
            # "Pause after this pair": True from the press until the end of the
            # pair in flight (or a cancel / any other pause / the end).
            "pause_after_pair_requested": False,
            "pause_after_pair_requested_at": None,
            "next_action": "start",
            "operator_identity": None,
            # what a re-arm must find unchanged (purpose, signed protocol
            # software fingerprint, study configuration), recorded at Start.
            "frozen_identity": None,
            # id a confirmation was bound to before this campaign's Start (the
            # next Start adopts it as its campaign_id), and how many confirmations
            # this campaign's starts/resumes have already consumed.
            "pending_campaign_id": None,
            "confirmations_used": 0,
            # Automatic retry: consecutive retries since the last completed Run,
            # the one now waiting (if any), and every retry of this campaign.
            "auto_retry_streak": 0,
            # While a restarted pair's first Run is re-recorded, the retry streak is kept until the
            # interrupted second Run itself completes (its index), so the retry budget is not reset.
            "auto_retry_streak_floor_run": None,
            # the previous Run failure (for "same twice in a row") and the retry time per Run.
            "auto_retry_last_failure": None,
            "auto_retry_run_started_at": {},
            "auto_retry_pending": None,
            "auto_retries": [],
            # each software update this paused technical-validation campaign
            # was carried across (old/new runtime fingerprint, old/new signature id,
            # commit, time). The frozen identity holds the CURRENT runtime.
            "runtime_updates": [],
            "end_reason": None,
            "ended_at": None,
            "started_at": None,
            "updated_at": None,
        }

    def _load(self) -> dict:
        if not self._path.exists():
            return self._idle_state()
        try:
            loaded = json.loads(self._path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            state = self._idle_state()
            state.update(
                state="paused",
                pause_reason_code="campaign_state_unreadable",
                human_pause_reason=(
                    "The saved campaign progress could not be read; end this "
                    "campaign and start a new one rather than trusting a guess."
                ),
                next_action="restart",
            )
            self._invalidate("reconnect", into=state)
            return state
        state = self._idle_state()
        if isinstance(loaded, dict):
            state.update(loaded)
        # "Pause after this Run" became "Pause after this pair"; a state saved before
        # that keeps no pending request (a loaded campaign is never running anyway).
        state.pop("pause_after_run_requested", None)
        state.pop("pause_after_run_requested_at", None)
        if state.get("auto_retry_pending"):
            # A retry never survives a backend restart: the campaign waits for a person.
            stale = dict(state["auto_retry_pending"])
            state["auto_retry_pending"] = None
            if stale.get("original_reason") is not None:
                state["human_pause_reason"] = stale["original_reason"]
            record = {**stale, "outcome": "cancelled", "reason": "backend_restarted", "finished_at": _now()}
            state.setdefault("auto_retries", []).append(record)
            logger.warning(
                "campaign %s: automatic retry %s cancelled: the backend restarted while it was pending",
                stale.get("campaign_id"), stale.get("retry_number"),
            )
            try:
                campaign_auto_retry.append_ledger(self._path.parent, {
                    **record, "campaign_started_at": state.get("started_at"),
                })
            except Exception as exc:  # noqa: BLE001 -- never blocks loading the campaign
                state["auto_retry_ledger_error"] = f"{type(exc).__name__}: {exc}"
        if state["state"] in ("running", "stopping"):
            # The process died mid-campaign: never present that as running.
            state.update(
                state="paused",
                pause_reason_code="campaign_interrupted",
                human_pause_reason=(
                    "The backend restarted while the campaign was running. "
                    "Resume runs all the pre-run checks and continues from "
                    "the last completed Run."
                ),
                next_action="resume",
                current_run=None,
                pause_after_pair_requested=False,
                pause_after_pair_requested_at=None,
            )
            state["last_interruption"] = {
                "reason_code": "campaign_interrupted", "raw_reason": "backend_restarted", "at": _now(),
            }
            self._loaded_interrupted = True
            # a backend restart ends dual-role scan sharing.
            self._invalidate("reconnect", into=state)
        return state

    def _invalidate(self, reason: str, into: Optional[dict] = None) -> bool:
        """End boundary-scan sharing (fail closed: a failure to record
        it is kept in the durable state, and never swallowed silently)."""

        target = self._state if into is None else into
        try:
            self._executor.invalidate_boundary(reason)
        except Exception as exc:  # noqa: BLE001
            target["boundary_invalidate_error"] = f"{type(exc).__name__}: {exc}"
            return False
        return True

    @staticmethod
    def _is_main_block(block: Optional[dict]) -> bool:
        return bool(block) and str(block.get("scientific_purpose") or "").upper() == pair_recovery.MAIN_PURPOSE

    def _archive_block(self, reason: str) -> Optional[str]:
        """Move any active boundary block into the store's history. Returns an
        error text on failure (None otherwise); the caller decides whether that
        is fatal. A Main block is never archived here: it is cleared only
        through the Main recovery path."""

        archiver = getattr(self._executor, "archive_boundary_block", None)
        if not callable(archiver):
            return None
        try:
            if self._is_main_block(self._executor.boundary_block()):
                return None
            archiver(self._state.get("campaign_id"), reason)
        except Exception as exc:  # noqa: BLE001
            return f"{type(exc).__name__}: {exc}"
        return None

    async def _reset_stale_pair_state(self) -> None:
        """A stopped/paused pair state belongs to a campaign that is over; reset
        it through the existing Restart so it cannot pause the next one. Never
        while a Main block is active (that pair state is Main's)."""

        try:
            if self._is_main_block(self._executor.boundary_block()):
                return
            if self._executor.pair_state() not in ("stopped", "paused"):
                return
            await self._executor.restart_pair_state()
        except Exception as exc:  # noqa: BLE001
            self._state["pair_state_reset_error"] = f"{type(exc).__name__}: {exc}"

    def _persist(self) -> None:
        with self._state_lock:
            self._state["updated_at"] = _now()
            self._path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self._state, indent=2, sort_keys=True), encoding="utf-8")
            os.replace(tmp, self._path)
        if self._persist_error is not None:
            logger.warning(
                "campaign %s: state saved again after the earlier failure (%s)",
                self._state.get("campaign_id"), self._persist_error,
            )
            self._persist_error = None

    def _try_persist(self) -> bool:
        """best-effort save. A failure keeps the state in memory (status shows it
        with ``persist_error``), is logged at ERROR, and is retried on the next
        status/Arm. Never raises."""

        try:
            self._persist()
        except Exception as exc:  # noqa: BLE001
            self._persist_error = f"{type(exc).__name__}: {exc}"
            logger.error(
                "campaign %s: the campaign state could not be saved (%s); it is kept in "
                "memory and the save is retried on the next status or the next pre-run checks",
                self._state.get("campaign_id"), self._persist_error,
            )
            return False
        return True

    def _retry_failed_persist(self) -> None:
        if self._persist_error is not None:
            self._try_persist()

    def _record_loop_death(self, exc: BaseException) -> None:
        """the campaign loop task died from an unexpected exception. Record a NAMED
        pause carrying the exception text (in memory first, saved best effort), log it
        at ERROR, and never leave a silent dead task. Never retried automatically."""

        text = f"{type(exc).__name__}: {exc}"
        logger.error(
            "campaign %s: the campaign loop stopped on an unexpected error: %s",
            self._state.get("campaign_id"), text, exc_info=exc,
        )
        unsaved = [c for c in self._unsaved_pause_codes if c]
        self._unsaved_pause_codes = []
        if self._state.get("state") == "complete":
            # The outcome is already recorded; only its save (or the tail) failed.
            self._try_persist()
            return
        reason = (
            f"The campaign stopped unexpectedly: its control loop failed with {text}. "
            "Nothing is running the campaign."
        )
        if unsaved:
            reason += f" It was recording the pause: {', '.join(unsaved)}."
        reason += (
            " Fix the cause (for example free disk space), then press Resume. "
            "It is never retried automatically."
        )
        self._pause_seq += 1
        self._invalidate("pause")
        self._state.update(
            state="paused",
            current_run=None,
            pause_reason_code=campaign_auto_retry.LOOP_DIED_REASON_CODE,
            human_pause_reason=reason,
            pause_raw_reason=text,
            loop_died_at=_now(),
            loop_died_while_pausing=unsaved or None,
            next_action="resume_after_fixing_the_reported_problem",
            pause_after_pair_requested=False,
            pause_after_pair_requested_at=None,
            last_interruption={"reason_code": campaign_auto_retry.LOOP_DIED_REASON_CODE, "raw_reason": text,
                               "at": _now()},
        )
        try:
            self._restart_pair_after_interruption(self._interruption())
        except Exception:  # noqa: BLE001 -- never breaks the named pause
            logger.exception("pair restart after the loop died could not be recorded")
        self._try_persist()
        try:
            self._write_attempt_table()
        except Exception:  # noqa: BLE001 -- best effort, never breaks the pause
            pass

    def _loop_task_done(self, task: "asyncio.Task") -> None:
        """Backstop: an exception that still escapes the loop task is retrieved and named."""

        if task.cancelled():
            return
        exc = task.exception()
        if exc is not None and self._state.get("pause_reason_code") != campaign_auto_retry.LOOP_DIED_REASON_CODE:
            self._record_loop_death(exc)

    def is_running(self) -> bool:
        """True while the campaign is running or stopping, or its loop task is alive."""

        return self._state.get("state") in ("running", "stopping") or (
            self._task is not None and not self._task.done()
        )

    def read_fields(self, *keys: str) -> dict:
        """The named ``status()`` fields without copying the whole state (pm403): stored
        fields, plus ``running``. Like ``status()`` it first retries a failed save."""

        self._retry_failed_persist()
        fields = campaign_auto_retry.copy_state_fields(self._state, keys)
        if "running" in keys:
            fields["running"] = self._task_alive()
        return fields

    def _task_alive(self) -> bool:
        return bool(self._task is not None and not self._task.done())

    def status(self) -> dict:
        self._retry_failed_persist()
        snapshot = json.loads(json.dumps(self._state))
        if self._persist_error is not None:
            snapshot["persist_error"] = self._persist_error
        n = snapshot.get("run_count")
        done = int(snapshot.get("completed_runs") or 0)
        current = snapshot.get("current_run")
        if n:
            shown = current if current else min(done + 1, n) if snapshot["state"] != "complete" else n
            snapshot["run_label"] = f"Run {shown} of {n}"
        else:
            snapshot["run_label"] = None
        snapshot["running"] = self._task_alive()
        hold = campaign_auto_retry.executor_stream_hold_status(self._executor)
        if hold is not None:
            snapshot["stream_hold"] = hold  # D-163: due time / release failed
        # the Run after which a pending "Pause after this pair" pauses (None when none is pending).
        snapshot["pause_after_pair_after_run"] = (
            self._pause_after_pair_boundary() if snapshot.get("pause_after_pair_requested") else None
        )
        return snapshot

    def _next_run_index(self) -> int:
        """The Run the loop starts next: the first queued re-record slot, else the next new Run."""

        slots = list(self._state.get("rerecord_slots") or [])
        return int(slots[0]) if slots else int(self._state.get("completed_runs") or 0) + 1

    def _pause_after_pair_boundary(self) -> Optional[int]:
        """the Run whose end is the end of the pair in flight (a pair is Runs 2k-1 and 2k).

        A Run in flight that is the first of its pair: the next Run; the second: this Run. Between
        Runs with the next Run the first of a pair, the pair boundary is now (the Run just ended)."""

        current = self._state.get("current_run")
        n = int(self._state.get("run_count") or 0)
        if current:
            index = int(current)
            end = index if index % 2 == 0 else index + 1
            return min(end, n) if n else end
        upcoming = self._next_run_index()
        return upcoming - 1 if upcoming % 2 == 1 else upcoming

    async def _restore_and_record(self, hook) -> None:
        try:
            result = await asyncio.to_thread(hook)
            if isinstance(result, dict):
                self._state["headset_restore"] = result
                self._persist()
        except Exception:  # pragma: no cover - defensive
            pass

    async def _headset_restore(self, hook) -> None:
        """Run a restore hook off the event loop and record its result.

        The restore is blocking ADB work, so it runs on a worker thread the
        board stream poll does not share (same as ``end`` below). The
        campaign task is still running meanwhile, so End / Restart / Start stay
        refused until it has finished, exactly as before. A worker thread
        cannot be stopped: if the task is cancelled during the wait, the
        restore is still awaited and recorded before the cancel propagates,
        as it was when the restore ran on the loop itself."""

        if hook is None:
            return
        inner = asyncio.ensure_future(self._restore_and_record(hook))
        try:
            await asyncio.shield(inner)
        except asyncio.CancelledError:
            await inner
            raise

    async def _failure_restore(self) -> None:
        await self._headset_restore(self._on_failure)

    # ------------------------------------------------- headset health
    def _run_is_active(self) -> bool:
        """guard: True while a Run is active. Fail closed: unreadable = active."""

        if self._run_active is None:
            return False
        try:
            return bool(self._run_active())
        except Exception:  # noqa: BLE001 -- unreadable protocol state: refuse the reading
            logger.warning("[headset-health] the active-Run guard could not be read; reading refused",
                           exc_info=True)
            return True

    async def _headset_health_worker(self, fn) -> None:
        try:
            await asyncio.to_thread(fn)
        except Exception:  # noqa: BLE001 -- a failed reading stops nothing
            logger.exception("[headset-health] the reading could not be taken")

    async def _record_headset_health(self, phase: str, *, run_slot: Optional[int] = None) -> None:
        """take one headset health reading off the event loop and append it.

        Never raises (except a cancel of the campaign task itself, which first waits
        for the worker thread, exactly as :meth:`_headset_restore` does). Refused, with
        a ``refused: run_active`` line and no ADB traffic, while a Run is active. It
        never changes the campaign state and never pauses the campaign."""

        if not self._headset_health.enabled:
            return
        try:
            st = self._state
            details = dict(
                campaign_id=st.get("campaign_id"),
                purpose=st.get("purpose"),
                run_slot=run_slot,
                completed_runs=int(st.get("completed_runs") or 0),
            )
            if self._run_is_active():
                fn = functools.partial(
                    self._headset_health.record_refusal, phase, headset_health_log.REFUSED_RUN_ACTIVE, **details
                )
            else:
                fn = functools.partial(self._headset_health.capture_and_record, phase, **details)
        except Exception:  # noqa: BLE001 -- never breaks the campaign
            logger.exception("[headset-health] %s reading could not be prepared", phase)
            return
        inner = asyncio.ensure_future(self._headset_health_worker(fn))
        try:
            await asyncio.shield(inner)
        except asyncio.CancelledError:
            task = asyncio.current_task()
            if inner.cancelled() and not (task is not None and task.cancelling()):
                # Only the reading was cancelled, not the campaign: noted, nothing stops.
                logger.warning("[headset-health] %s reading was cancelled; the campaign continues", phase)
                return
            # The campaign task is being cancelled: a worker thread cannot be stopped, so
            # wait for it (its line is still written) before the cancel propagates.
            try:
                await inner
            except asyncio.CancelledError:
                pass
            raise

    def _write_attempt_table(self) -> None:
        """Best effort: a failure to write the table never blocks the campaign.

        The table is derived output (it reads the attempt folders and the ledgers from disk and
        writes two files), and rebuilding it walks every attempt folder under ``data/``: about 3 s
        on the live data, which held the event loop for 4.6 s after "Stop this Run now" (live log
        2026-11-22). With a loop running it is therefore built on a worker thread, after the
        caller's state is already saved (every caller saves first), and awaited at the end of the
        campaign loop and of an abort (:meth:`_drain_attempt_table`). With no running loop (a
        synchronous caller) it is built inline, as before.
        """

        try:
            asyncio.get_running_loop()
        except RuntimeError:
            campaign_attempt_table.write_outputs_best_effort(self._path.parent)
            return
        self._attempt_table_dirty = True
        task = self._attempt_table_task
        if task is None or task.done():
            self._attempt_table_task = asyncio.ensure_future(self._attempt_table_writer())

    async def _attempt_table_writer(self) -> None:
        while self._attempt_table_dirty:
            self._attempt_table_dirty = False
            # the build only reads disk and writes its own two files (write_outputs_best_effort never
            # raises); it touches none of this object's state.
            await asyncio.to_thread(campaign_attempt_table.write_outputs_best_effort, self._path.parent)

    async def _drain_attempt_table(self) -> None:
        """Wait for a table build in flight (never cancels it; a failure was already logged)."""

        task = self._attempt_table_task
        if task is not None and not task.done():
            try:
                await asyncio.shield(task)
            except Exception:  # noqa: BLE001 -- best effort, never breaks the pause
                logger.exception("campaign attempts table build failed")

    def _interruption(self) -> dict:
        return dict(self._state.get("last_interruption") or {"reason_code": "unknown"})

    def _boundary_block_active(self) -> bool:
        try:
            return self._executor.boundary_block() is not None
        except Exception:  # noqa: BLE001 -- unreadable: defer the restart to the Resume
            return True

    def _end_retry_streak_for_run(self, index: int) -> int:
        floor = self._state.get("auto_retry_streak_floor_run")
        if floor is not None and int(index) < int(floor):
            return int(self._state.get("auto_retry_streak") or 0)
        self._state["auto_retry_streak_floor_run"] = None
        campaign_auto_retry.reset_accepted_run(self._state)
        return 0

    def _restart_pair_after_interruption(self, interruption: dict) -> Optional[dict]:
        """the operator pair interruption rule, technical-validation side (state only).

        Called on every interruption (any pause, a Stop, the loop dying, a backend restart) and again when the
        loop is launched by a Resume. If a pair's first Run has completed and its second has not, the whole pair
        is recorded again: the first Run's id moves to ``superseded_run_ids`` (kept, never deleted) and the
        campaign returns to the first Run (or, inside a card-file re-record, the first Run is queued again
        ahead of the second). The record names the reason and what interrupted the pair; it is also appended
        to the cross-campaign recovery ledger so the attempts table keeps it after the next Start. An
        interrupted first Run is never touched (it is re-run alone). Deferred while a boundary contact block
        is active (its own pair recovery runs first). Idempotent: after a restart the next Run is odd.
        Returns the record, or None. The caller saves the state.
        """

        st = self._state
        n = int(st.get("run_count") or 0)
        if not n or st.get("state") not in ("paused", "running"):
            return None
        if self._boundary_block_active():
            return None
        slots = list(st.get("rerecord_slots") or [])
        run_ids = list(st.get("run_ids") or [])
        if slots:
            even = int(slots[0])
            odd = even - 1
            if even % 2 or odd in slots:
                return None
            kept = run_ids[odd - 1] if 0 < odd <= len(run_ids) else None
            if not kept:
                return None
            run_ids[odd - 1] = None
            st["run_ids"] = run_ids
            st["rerecord_slots"] = [odd] + slots
            rerecord = True
        else:
            done = int(st.get("completed_runs") or 0)
            if done % 2 == 0 or done >= n:
                return None
            odd, even = done, done + 1
            kept = run_ids[odd - 1] if len(run_ids) >= odd else None
            st["run_ids"] = run_ids[: odd - 1]
            st["completed_runs"] = odd - 1
            rerecord = False
        if kept:
            st["superseded_run_ids"] = list(st.get("superseded_run_ids") or []) + [kept]
        record = {
            "kind": "pair_restart",
            "reason_code": PAIR_RESTART_REASON_CODE,
            "reason_text": PAIR_RESTART_REASON_TEXT,
            "pair_start": odd,
            "pair_end": even,
            "interrupted_run_index": even,
            "kept_partner_run_id": kept,
            "rerecord_context": rerecord,
            "interruption": dict(interruption or {}),
            "preserved_not_deleted": True,
            "recovered_at": _now(),
        }
        st.setdefault("pair_restarts", []).append(record)
        st["auto_retry_streak_floor_run"] = even
        if st.get("state") == "paused":
            st["human_pause_reason"] = (
                f"{st.get('human_pause_reason') or ''} Runs {odd} and {even} will both be recorded again, starting "
                f"with Run {odd}, because the pair was interrupted after Run {odd} ended; the earlier Run {odd} "
                "is kept as a set-aside attempt."
            ).strip()
        logger.warning(
            "campaign %s: pair %d-%d interrupted after its first Run (%s); both Runs are recorded again",
            st.get("campaign_id"), odd, even, (interruption or {}).get("reason_code"),
        )
        try:
            self._append_pair_restart_ledger({
                **record, "campaign_id": st.get("campaign_id"), "campaign_started_at": st.get("started_at"),
            })
        except Exception as exc:  # noqa: BLE001 -- the state record is kept; the ledger is best effort
            st["pair_restart_ledger_error"] = f"{type(exc).__name__}: {exc}"
        return record

    def _append_pair_restart_ledger(self, entry: dict) -> None:
        """Append one pair restart to the cross-campaign ledger, once. The ledger is written before the caller
        saves the state, so a crash in between re-applies the same restart on the next load; it is recognised
        by (campaign_id, pair_start, kept_partner_run_id) and not appended twice. Two different restarts of one
        pair keep different kept-partner Run ids (each recording of a Run has its own id)."""

        # With no kept Run id the key also needs the restart's own time, or a second genuine restart of the pair
        # would be dropped (a crash re-apply then may add one extra row: an extra record, never a lost one).
        key = (entry.get("campaign_id"), entry.get("pair_start"), entry.get("kept_partner_run_id"),
               entry.get("recovered_at") if entry.get("kept_partner_run_id") is None else None)
        try:
            existing = json.loads(
                (self._path.parent / campaign_attempt_table.LEDGER_FILENAME).read_text(encoding="utf-8")
            )
        except (OSError, ValueError):
            existing = []
        if isinstance(existing, list) and any(
            isinstance(e, dict) and e.get("kind") == "pair_restart"
            and (e.get("campaign_id"), e.get("pair_start"), e.get("kept_partner_run_id"),
                 e.get("recovered_at") if e.get("kept_partner_run_id") is None else None) == key
            for e in existing
        ):
            return
        campaign_attempt_table.append_recovery_ledger(self._path.parent, entry)

    def _pause(
        self, code: str, reason: str, next_action: str, raw_reason: Optional[str] = None,
        *, detail: Optional[dict] = None,
    ) -> None:
        # Every pause ends sharing, so the resumed Run takes a fresh scan.
        self._pause_seq += 1
        self._invalidate("retry" if code in ("run_aborted", "run_failed", OPERATOR_STOPPED_RUN_REASON_CODE) else "pause")
        self._state.update(
            state="paused",
            current_run=None,
            pause_reason_code=code,
            human_pause_reason=reason,
            pause_raw_reason=raw_reason,
            next_action=next_action,
            pause_after_pair_requested=False,
            pause_after_pair_requested_at=None,
            # ``detail``: what the Run outcome named beyond its code (review: the
            # refusing pre-run check and its own reason code). Never read by a decision.
            last_interruption={**(detail or {}), "reason_code": code, "raw_reason": raw_reason, "reason": reason,
                               "at": _now()},
        )
        if code not in _PAIR_RESTART_DEFERRED_CODES:
            self._restart_pair_after_interruption(self._interruption())
        self._unsaved_pause_codes.append(code)
        self._persist()
        self._unsaved_pause_codes = []
        self._write_attempt_table()

    # -------------------------------------------------------------- operations
    async def start(
        self,
        *,
        purpose: str,
        run_count: Any = None,
        operator_identity: Optional[str] = None,
        frozen_identity: Optional[dict] = None,
    ) -> dict:
        n = validate_run_count(purpose, run_count)
        if self._task is not None and not self._task.done():
            raise CampaignStateError("A campaign is already running.", reason_code="campaign_already_running")
        if self._state["state"] == "paused":
            block = self._executor.boundary_block()
            if block is not None and block.get("campaign_id") and block.get("campaign_id") == self._state.get("campaign_id"):
                raise CampaignStateError(
                    "The previous campaign is still open and is waiting on a failed "
                    "boundary contact scan. End the previous campaign first (End "
                    "campaign), then start a new one.",
                    reason_code="campaign_open_owns_boundary_block",
                )
            raise CampaignStateError(
                "A campaign is paused. Use Resume to continue it, or "
                "End campaign to start a new one; Start never silently discards "
                "its progress.",
                reason_code="campaign_paused_use_resume",
            )
        # a fresh start needs a placement confirmation bound to the id it will adopt.
        pending_id = self._state.get("pending_campaign_id")
        if self._confirmation_count is not None and not (
            pending_id and self._confirmation_count(pending_id) > 0
        ):
            raise CampaignStateError(PLACEMENT_CONFIRMATION_REQUIRED_MESSAGE, reason_code=PLACEMENT_CONFIRMATION_REQUIRED)
        # A fresh campaign never reuses an old scan: refuse BEFORE replacing state.
        failure: dict = {}
        if not self._invalidate("retry", into=failure):
            raise CampaignStateError(
                "Could not end boundary-scan sharing "
                f"({failure['boundary_invalidate_error']}); refusing to start.",
                reason_code="boundary_invalidate_failed",
            )
        # Nothing is open here (running/paused were refused above). A Main block
        # is never this campaign's to clear: refuse. A legacy block with no
        # campaign id (not Main), or one carrying the id of this orchestrator's
        # own ended/complete campaign, is archived, never read as this
        # campaign's. Any other id is left alone (fail closed).
        block = self._boundary_block()
        if self._is_main_block(block):
            raise CampaignStateError(
                "A Main contact block is active; it is cleared only through the "
                "Main recovery path.",
                reason_code="main_contact_block_active",
            )
        if block is not None and (
            not block.get("campaign_id") or block.get("campaign_id") == self._state.get("campaign_id")
        ):
            error = self._archive_block("stale_block_from_ended_campaign")
            if error:
                raise CampaignStateError(
                    "The contact block left by the previous campaign could not be "
                    f"archived ({error}); refusing to start.",
                    reason_code="boundary_archive_failed",
                )
        # A stale pair state only after a previous campaign of this orchestrator.
        if self._state["state"] in ("ended", "complete"):
            await self._reset_stale_pair_state()
        fresh = self._idle_state()
        fresh["campaign_id"] = pending_id if self._confirmation_count is not None else uuid.uuid4().hex
        if self._confirmation_count is not None:
            fresh["confirmations_used"] = 1  # this Start consumes the confirmation
        fresh["superseded_run_ids"] = list(self._state.get("superseded_run_ids") or [])
        fresh["superseded_baseline"] = len(fresh["superseded_run_ids"])
        fresh.update(
            state="running",
            purpose=purpose,
            run_count=n,
            expected_boundary_scans=expected_boundary_scans(n),
            operator_identity=operator_identity,
            frozen_identity=dict(frozen_identity) if frozen_identity else None,
            started_at=_now(),
            next_action="wait",
        )
        self._state = fresh
        self._sitting_campaign_id = fresh["campaign_id"] if self._confirmation_count is not None else None
        self._persist()
        # the campaign-start headset reading is taken by the loop task (off the
        # request), before the first Run.
        self._headset_health_start_pending = True
        self._launch()
        return self.status()

    # ----------------------------------------------------- confirmation
    def _sitting_covers_retry(self) -> bool:
        """an automatic retry is covered by the placement
        confirmation consumed at the start of the current sitting (this process, this
        campaign, no operator Re-arm since -- an operator Re-arm starts a new sitting
        with its own fresh confirmation)."""

        return (
            self._confirmation_count is not None
            and self._sitting_campaign_id is not None
            and self._sitting_campaign_id == self._state.get("campaign_id")
        )

    def _resume_confirmation_ok(self, from_retry: bool) -> bool:
        return self._confirmation_available() or (from_retry and self._sitting_covers_retry())

    def carryover_runtimes(self) -> frozenset:
        """the runtimes an OPEN (paused, running or stopping) hardware-system-test
        campaign has run on (its original one and any it was carried to). Records made on
        one of them stay valid for re-arming THIS campaign and for its own Runs after a
        carried resume (eeg.runtime_carryover). Empty for anything else, including Main."""

        if (
            self._state.get("state") not in ("paused", "running", "stopping")
            or self._state.get("purpose") != "hardware_system_test"
        ):
            return frozenset()
        frozen = self._state.get("frozen_identity")
        if not isinstance(frozen, dict) or frozen.get("purpose") != "hardware_system_test":
            return frozenset()
        runtimes = {frozen.get("runtime_fingerprint")}
        for entry in self._state.get("runtime_updates") or []:
            if isinstance(entry, dict):
                runtimes.add(entry.get("from_runtime_fingerprint"))
                runtimes.add(entry.get("to_runtime_fingerprint"))
        return frozenset(fp for fp in runtimes if is_known_fingerprint(fp))
    def _confirmation_available(self) -> bool:
        """True when this paused campaign has a recorded confirmation no start/resume has used."""

        if self._confirmation_count is None:
            return True
        campaign_id = self._state.get("campaign_id")
        if not campaign_id:
            return False
        return self._confirmation_count(campaign_id) > int(self._state.get("confirmations_used") or 0)

    def confirmation_target(self) -> str:
        """The campaign id a placement confirmation recorded NOW binds to.

        A paused campaign: its own id (the confirmation is for its next resume). No open
        campaign (idle, ended or complete): a pending id, minted once and persisted, that
        the next Start adopts as the campaign's id. A running campaign: refused (there is
        no start or resume for a confirmation to belong to).
        """

        state = self._state["state"]
        if state in ("running", "stopping") or (self._task is not None and not self._task.done()):
            raise CampaignStateError(
                "A campaign is running; there is no start for a confirmation to apply to. Pause "
                "it first (Pause after this pair) and confirm before the next Resume.",
                reason_code="campaign_running",
            )
        if state == "paused":
            return str(self._state["campaign_id"])
        if not self._state.get("pending_campaign_id"):
            self._state["pending_campaign_id"] = uuid.uuid4().hex
            self._persist()
        return str(self._state["pending_campaign_id"])

    def confirmation_state(self) -> dict:
        """Read-only: which campaign id the next confirmation binds to and whether the next start has one."""

        state = self._state["state"]
        if state in ("running", "stopping"):
            return {"campaign_state": state, "campaign_id": self._state.get("campaign_id"), "confirmed_for_next_start": None}
        if state == "paused":
            return {
                "campaign_state": state,
                "campaign_id": self._state.get("campaign_id"),
                "confirmed_for_next_start": self._confirmation_available(),
            }
        pending = self._state.get("pending_campaign_id")
        return {
            "campaign_state": state,
            "campaign_id": pending,
            "confirmed_for_next_start": bool(
                pending and self._confirmation_count is not None and self._confirmation_count(pending) > 0
            ),
        }

    def _launch(self) -> None:
        self._stop_requested.clear()
        self._operator_stop_run = False
        # a carried hardware-system-test campaign's own Runs read the quality-
        # limits record under the same scope its re-arm used (empty for Main: exact).
        context = contextvars.copy_context()
        context.run(runtime_carryover.set_carried_runtimes, self.carryover_runtimes())
        self._task = asyncio.create_task(self._loop(), name="campaign-one-press", context=context)
        self._task.add_done_callback(self._loop_task_done)

    def rearm_resume_refusal(self, live_identity: dict) -> Optional[str]:
        """Plain-English reason "Re-arm and resume" cannot be offered, or None.

        ``live_identity`` carries the same keys as the ``frozen_identity``
        recorded at Start. A re-arm may not change purpose, limits (study
        configuration), hardware or (outside the software-update carry-over)
        the signed protocol content and software fingerprint, or it is ended and a
        new one started. The signed content is compared, not the signature id
        (row 3) signing again with identical content on the same
        runtime continues. The methodology digest is recorded in the carry-over history but
        is not compared: a technical-validation campaign may continue across a
        methodology change.
        """

        if self._state["state"] != "paused":
            return f"The campaign is not paused (it is {self._state['state']}); there is nothing to resume."
        try:
            block = self._boundary_block()
        except CampaignStateError as exc:
            # Follow-up audit: an unreadable boundary store refuses by name.
            return str(exc)
        end_hint =" End this campaign and start a new one."
        frozen = self._state.get("frozen_identity")
        # the hardware the campaign started with. A campaign recorded before
        # lacks these keys and is refused the same way as one.
        hardware_keys = ("headset_serial", "board_firmware_version", "board_has_daisy")
        if not isinstance(frozen, dict) or not frozen or any(k not in frozen for k in hardware_keys):
            return (
                "This campaign was started before this version of the software, so it cannot be "
                "resumed. Use \"End this campaign and start a new one\" (or \"End campaign\"), "
                "then start a new campaign."
            )
        live = live_identity or {}
        if self._software_update_carryover(frozen, live):
            # a paused technical-validation campaign continues across a software
            # update when it was signed again on the new version; every other key below
            # must still be unchanged.
            # The methodology digest is recorded but not compared: a technical-validation
            # campaign may continue across a methodology change (Main has its own
            # branch in the re-arm hook and is unchanged).
            labels = (
                ("purpose", "purpose"),
                ("config_fingerprint", "study configuration (quality limits)"),
            )
        elif (
            frozen.get("purpose") == "hardware_system_test"
            and self._state.get("purpose") == "hardware_system_test"
            and live.get("purpose") == "hardware_system_test"
            and frozen.get("runtime_fingerprint") != live.get("runtime_fingerprint")
        ):
            return (
                "The software has changed since this campaign started. Sign the protocol "
                "again on this version to continue this technical-validation campaign, "
                "or End this campaign and start a new one."
            )
        else:
            labels = (
                ("purpose", "purpose"),
                ("signature_id", "signed protocol"),
                ("runtime_fingerprint", "software"),
                ("config_fingerprint", "study configuration (quality limits)"),
            )
        for key, label in labels:
            if key == "signature_id":
                if (refusal := self._signed_protocol_refusal(frozen, live)) is not None:
                    return refusal
                continue
            if frozen.get(key) != (live_identity or {}).get(key):
                return (
                    f"The {label} has changed since this campaign started, so it cannot "
                    "be resumed." + end_hint
                )
        for key in hardware_keys:
            if frozen.get(key) != (live_identity or {}).get(key):
                return (
                    "The headset/EEG board is not the one this campaign started with. "
                    "End this campaign and start a new one."
                )
        if post_scan_not_valid.is_not_valid_block(block):
            return (
                "A boundary-contact block is still active: "
                + post_scan_not_valid.block_text(block, self._failed_run_index(block))
                + " Resume works once the pair has been set to repeat."
            )
        if block is not None and _IN_AUTO_RETRY.get():
            # D-158 C5: an automatic retry never clears a contact block.
            return (
                "A boundary-contact block is still active: an electrode failed the contact "
                f"check between Runs ({boundary_contact.failed_electrodes_text(block)}). An "
                f"automatic retry never clears it. {boundary_contact.CONTACT_REMEDY_TEXT}."
            )
        # D-158 (Option 1, pm302): a contact block does not refuse the operator's Resume;
        # the re-arm hook's continue_after_arm clears it (pair superseded first, the
        # start-scan gate armed) before the campaign resumes.
        if not self._resume_confirmation_ok(_IN_AUTO_RETRY.get()):
            return PLACEMENT_CONFIRMATION_REQUIRED_MESSAGE
        return None

    def _signed_protocol_refusal(self, frozen: dict, live: dict) -> Optional[str]:
        """the re-arm's current signature must sign the same
        CONTENT as the one the campaign started with (the currency view of the signed
        snapshot), not carry the same ``signature_id``. The frozen signature is found by
        id in the stored history, so a campaign started before this change resumes too.
        Fail closed: no current signature, a frozen record that cannot be found, an
        unreadable record or a failing lookup all refuse."""

        end_hint = " End this campaign and start a new one."
        changed = (
            "The signed protocol has changed since this campaign started, so it cannot "
            "be resumed." + end_hint
        )
        frozen_id, live_id = frozen.get("signature_id"), live.get("signature_id")
        if frozen_id == live_id:
            return None
        if frozen_id and not live_id:
            # NI: no signature is current LIVE right
            # now. That may be a temporary drift (EEG Off, a different port) that
            # clears when put back, so say what drifted and do not send the
            # operator straight to End.
            reason = str(live.get("signature_live_reason") or "").strip()
            lead = (f"The protocol signature is not current right now: {reason}" if reason
                    else "The protocol signature is not current right now.")
            if not lead.endswith((".", "!", "?")):
                lead += "."
            return (
                f"{lead} If the drift is temporary (EEG Off, a different port), put it back "
                "and press Resume again; otherwise End this campaign."
            )
        if not frozen_id or not live_id or self._signed_content_digest is None:
            return changed
        try:
            frozen_digest = self._signed_content_digest(str(frozen_id))
            live_digest = self._signed_content_digest(str(live_id))
        except Exception:  # noqa: BLE001 -- an unreadable history is never "the same"
            logger.warning("campaign %s: signed-content lookup failed", self._state.get("campaign_id"), exc_info=True)
            return changed
        if frozen_digest is None:
            return (
                "The signed protocol this campaign started with is not in the signature "
                "history, so the new signature cannot be checked against it and the "
                "campaign cannot be resumed." + end_hint
            )
        if live_digest is None or live_digest != frozen_digest:
            return changed
        return None

    def _software_update_carryover(self, frozen: dict, live: dict) -> bool:
        """True only for a paused hardware-system-test campaign whose live
        identity differs from the frozen one in the runtime fingerprint, with a known
        live runtime and a fresh current signature (a different signature id)."""

        return (
            self._state.get("purpose") == "hardware_system_test"
            and frozen.get("purpose") == "hardware_system_test"
            and live.get("purpose") == "hardware_system_test"
            and is_known_fingerprint(live.get("runtime_fingerprint"))
            and live.get("runtime_fingerprint") != frozen.get("runtime_fingerprint")
            and bool(live.get("signature_id"))
            and live.get("signature_id") != frozen.get("signature_id")
            # the fresh signature must itself have been made on the live runtime
            and live.get("signed_runtime_fingerprint") == live.get("runtime_fingerprint")
        )

    def _carry_frozen_identity(self, live: Optional[dict], commit: Optional[str]) -> None:
        """after a passing re-arm across a software update, the campaign's frozen
        identity moves to the new runtime and signature; the change is kept in history."""

        frozen = self._state.get("frozen_identity")
        if not isinstance(live, dict) or not isinstance(frozen, dict):
            return
        if not self._software_update_carryover(frozen, live):
            return
        self._state.setdefault("runtime_updates", []).append({
            "from_runtime_fingerprint": frozen.get("runtime_fingerprint"),
            "to_runtime_fingerprint": live.get("runtime_fingerprint"),
            "from_signature_id": frozen.get("signature_id"),
            "to_signature_id": live.get("signature_id"),
            "from_methodology_digest": frozen.get("methodology_digest"),
            "to_methodology_digest": live.get("methodology_digest"),
            "commit": commit,
            "at": _now(),
            "completed_runs": int(self._state.get("completed_runs") or 0),
        })
        self._state["frozen_identity"] = {
            **frozen,
            "runtime_fingerprint": live.get("runtime_fingerprint"),
            "signature_id": live.get("signature_id"),
            "signed_runtime_fingerprint": live.get("signed_runtime_fingerprint"),
            "methodology_digest": live.get("methodology_digest"),
        }
        logger.warning(
            "campaign %s: carried across a software update: runtime %s -> %s, commit %s",
            self._state.get("campaign_id"), frozen.get("runtime_fingerprint"),
            live.get("runtime_fingerprint"), commit,
        )

    async def continue_after_arm(
        self,
        *,
        operator_identity: Optional[str] = None,
        live_identity: Optional[dict] = None,
        commit: Optional[str] = None,
    ) -> dict:
        """Continue a paused campaign from its last completed Run. Called ONLY
        after a full Arm has passed: there is no readiness-only resume."""

        from_retry = _IN_AUTO_RETRY.get()
        self._retry_failed_persist()
        if not from_retry:
            # The operator's own Re-arm: a waiting automatic retry is withdrawn
            # (never awaited here: a recovery in progress finds the campaign
            # running and records itself cancelled).
            self._request_retry_cancel("operator_rearm")
        self._refuse_cancelled_retry_resume(from_retry)
        if self._task is not None and not self._task.done():
            raise CampaignStateError("A campaign is already running.", reason_code="campaign_already_running")
        if self._state["state"] != "paused":
            raise CampaignStateError(
                f"Resume is only valid from paused, not {self._state['state']}.",
                reason_code="campaign_not_paused",
            )
        block = self._boundary_block()
        if post_scan_not_valid.is_not_valid_block(block):
            raise CampaignStateError(
                "A boundary-contact block is still active: "
                + post_scan_not_valid.block_text(block, self._failed_run_index(block))
                + " Resume cannot clear it.",
                reason_code="boundary_contact_blocked",
            )
        if block is not None:
            raise CampaignStateError(
                "A boundary-contact block is still active: an electrode failed the "
                f"contact check between Runs ({boundary_contact.failed_electrodes_text(block)}). "
                f"{boundary_contact.CONTACT_REMEDY_TEXT}.",
                reason_code="boundary_contact_blocked",
            )
        if self._state.get("boundary_invalidate_error"):
            if not self._invalidate("retry", into=(retry := {})):
                self._state["boundary_invalidate_error"] = retry["boundary_invalidate_error"]
                self._persist()
                raise CampaignStateError(
                    "Boundary-scan sharing could not be ended "
                    f"({retry['boundary_invalidate_error']}); resuming is refused until it can.",
                    reason_code="boundary_invalidate_failed",
                )
            self._state.pop("boundary_invalidate_error", None)
            self._persist()
        if self._executor.pair_state() in ("stopped", "paused"):
            # The operator's Resume press is the acknowledgement.
            try:
                await self._executor.resume_pair_state()
            except Exception as exc:  # stays paused, with the recorded reason
                self._pause(
                    "pair_state_resume_refused",
                    f"Resume was refused: {exc}",
                    "resume_after_fixing_the_reported_problem",
                )
                raise CampaignStateError(
                    f"Resume refused: {exc}", reason_code="pair_state_resume_refused"
                ) from exc
        # An operator Stop/End can land while the pair-state Continue above awaited.
        self._refuse_cancelled_retry_resume(from_retry)
        # this resume consumes one placement confirmation (checked again here, so a
        # confirmation used by an earlier press cannot be used twice). an
        # automatic retry within the current sitting is covered by the sitting's own
        # confirmation and neither requires nor consumes a person-recorded one.
        # if "running" cannot be saved, nothing is launched and the pause is kept.
        # The rollback snapshot, the confirmation use and the commit are one step under the state lock (no await).
        with self._state_lock:
            before = json.loads(json.dumps(self._state))
            before_sitting = self._sitting_campaign_id
            if from_retry and self._sitting_covers_retry():
                pass
            elif not self._confirmation_available():
                raise CampaignStateError(PLACEMENT_CONFIRMATION_REQUIRED_MESSAGE, reason_code=PLACEMENT_CONFIRMATION_REQUIRED)
            elif self._confirmation_count is not None:
                self._state["confirmations_used"] = int(self._state.get("confirmations_used") or 0) + 1
                if not from_retry:
                    # A person's Re-arm with a fresh confirmation starts a new sitting.
                    self._sitting_campaign_id = self._state.get("campaign_id")
            resigned_id = self._identical_content_resign(live_identity)
            self._carry_frozen_identity(live_identity, commit)
            if not from_retry:
                # A person resumed: the next failure gets a fresh set of retries.
                self._state["auto_retry_streak"] = 0
                self._state["auto_retry_streak_floor_run"] = None
                campaign_auto_retry.reset_stop_rule_state(self._state)
            # Who continued the campaign (the operator identity itself is kept).
            self._state["resumed_by"] = "campaign_auto_retry" if from_retry else "operator"
            self._state.update(
                state="running",
                auto_retry_pending=None,
                pause_reason_code=None,
                human_pause_reason=None,
                pause_raw_reason=None,
                next_action="wait",
                pause_after_pair_requested=False,
                pause_after_pair_requested_at=None,
                operator_identity=operator_identity or self._state.get("operator_identity"),
            )
            try:
                self._persist()
            except Exception as exc:  # noqa: BLE001
                self._state = before
                self._sitting_campaign_id = before_sitting
                self._persist_error = f"{type(exc).__name__}: {exc}"
                logger.error(
                    "campaign %s: resume refused: the running state could not be saved (%s)",
                    self._state.get("campaign_id"), self._persist_error,
                )
                raise CampaignStateError(
                    f"The campaign state could not be saved ({self._persist_error}); the campaign "
                    "stays paused and nothing was started. Free disk space, then press Resume.",
                    reason_code="campaign_state_not_saved",
                ) from exc
            self._launch()
        if resigned_id is not None:
            self._record_resign(resigned_id)
        return self.status()

    def _identical_content_resign(self, live: Optional[dict]) -> Optional[str]:
        """The new signature id when this resume accepts a re-signed protocol whose
        signed content equals the frozen one (row 3), else None. Not the
         software-update carry-over, which records its own history."""

        frozen = self._state.get("frozen_identity")
        if not isinstance(live, dict) or not isinstance(frozen, dict):
            return None
        frozen_id, live_id = frozen.get("signature_id"), live.get("signature_id")
        if not frozen_id or not live_id or frozen_id == live_id:
            return None
        if self._software_update_carryover(frozen, live):
            return None
        return str(live_id)

    def _record_resign(self, signature_id: str) -> None:
        """Best effort: the event log never changes whether the campaign resumed."""

        if self._resign_recorder is None:
            return
        frozen = self._state.get("frozen_identity") or {}
        try:
            self._resign_recorder(
                signature_id,
                campaign_id=self._state.get("campaign_id"),
                frozen_signature_id=frozen.get("signature_id"),
                timestamp=_now(),
            )
        except Exception:  # noqa: BLE001 -- evidence, never a gate
            logger.warning("campaign %s: re-sign event could not be written",
                           self._state.get("campaign_id"), exc_info=True)

    async def resume_and_report(self, **kwargs: Any) -> dict:
        """``continue_after_arm`` for the Arm press, reporting ``resumed`` only when a
        live loop is running the campaign (or it has already legitimately moved on). The
        fresh loop is given one event-loop turn first, so a loop that dies at once is seen."""

        await self.continue_after_arm(**kwargs)
        await asyncio.sleep(0)
        return resume_report(self.status())

    async def end(self, reason: str = "operator_end") -> dict:
        try:
            return await self._end(reason)
        finally:
            self._ending = False

    async def _end(self, reason: str = "operator_end") -> dict:
        """end a paused campaign. Terminal (``ended``) completed and
        superseded Runs are kept; the board stream is released and the headset
        restored; the next Arm + Start begins a NEW campaign."""

        self._sitting_campaign_id = None

        self._request_retry_cancel("operator_end")
        await self.cancel_auto_retry("operator_end")
        if self._task is not None and not self._task.done():
            raise CampaignStateError(
                "The campaign is running. Press Stop first, then End campaign.",
                reason_code="campaign_running_stop_first",
            )
        current = self._state["state"]
        if current == "ended":
            return self.status()
        if current != "paused":
            raise CampaignStateError(
                f"There is no paused campaign to end (it is {current}).",
                reason_code="campaign_nothing_to_end",
            )
        # from here the campaign is ending; a SD-button reopen racing the awaits below is refused.
        self._ending = True
        self._invalidate("retry")  # fail soft: a failure is recorded in the state
        # The campaign is over: its unresolved block is archived (kept in the
        # store's history, not deleted) and its pair state reset.
        error = self._archive_block("campaign_ended_unresolved")
        if error:
            self._state["block_archive_error"] = error
        await self._reset_stale_pair_state()
        await self._release_held_stream_now("campaign_ended")
        # the commit to "ended" (no await inside) is one step under the state lock, so a SD-button reopen
        # running on a worker thread sees either the paused campaign or the ended one, never a mix.
        with self._state_lock:
            self._state.update(
                state="ended",
                current_run=None,
                pause_reason_code=None,
                human_pause_reason=None,
                pause_raw_reason=None,
                next_action="start",
                end_reason=str(reason or "operator_end"),
                ended_at=_now(),
            )
            self._persist()
        try:
            # the campaign-end headset reading, before the restore; a cancel
            # during the reading still runs the restore (finally).
            await self._record_headset_health(headset_health_log.PHASE_CAMPAIGN_END)
        finally:
            if self._on_end is not None:
                try:
                    # The restore is blocking ADB work: keep it off the event
                    # loop the board stream poll shares (as every route's restore does).
                    result = await asyncio.to_thread(self._on_end)
                    if isinstance(result, dict):
                        self._state["headset_restore"] = result
                        self._persist()
                except Exception:  # pragma: no cover - defensive
                    pass
        return self.status()

    async def restart(self, *, ack_warning: bool) -> dict:
        if ack_warning:
            self._sitting_campaign_id = None
            await self.cancel_auto_retry("operator_restart")
        if self._task is not None and not self._task.done():
            raise CampaignStateError("Stop the running campaign before Restart.", reason_code="campaign_already_running")
        if not ack_warning:
            raise CampaignValidationError(
                "Restart discards the campaign's resume path, so it needs an "
                "explicit acknowledgement (ack_warning=true).",
                reason_code="campaign_restart_needs_ack",
            )
        if self._executor.pair_state() in ("stopped", "paused"):
            await self._executor.restart_pair_state()
        superseded = list(self._state.get("superseded_run_ids") or []) + list(
            self._state.get("run_ids") or []
        )
        failure: dict = {}
        if not self._invalidate("retry", into=failure):
            raise CampaignStateError(
                "Could not end boundary-scan sharing "
                f"({failure['boundary_invalidate_error']}); refusing to restart.",
                reason_code="boundary_invalidate_failed",
            )
        fresh = self._idle_state()
        fresh["superseded_run_ids"] = superseded  # kept, never deleted
        fresh["superseded_baseline"] = len(superseded)
        self._state = fresh
        self._persist()
        return self.status()

    # ----------------------------------------------- FR-01 pair recovery (HST)
    def _failed_run_index(self, block: dict) -> Optional[int]:
        """1-based index of the Run whose own boundary scan failed, or ``None``.

        ``run_ids`` holds the completed Runs in order (``None`` marks a slot waiting to be re-recorded) and is trimmed on every
        pair recovery, so position + 1 is the Run index. A blocked Run that did
        not complete is the last entry of ``superseded_run_ids`` and is the
        Run after the last completed one. Any other blocked Run id is not this campaign's: the
        answer is ``None`` (refuse) -- never a guess from ``completed_runs``.
        """

        run_ids = list(self._state.get("run_ids") or [])
        blocked_run = block.get("blocked_after_run_id")
        if blocked_run in run_ids:
            return run_ids.index(blocked_run) + 1
        superseded = self._own_superseded()
        slots = list(self._state.get("rerecord_slots") or [])
        if blocked_run and superseded and superseded[-1] == blocked_run and slots:
            # A re-recorded slot that did not complete : the loop did not pop it, so it is the
            # first queued slot -- never completed_runs + 1, which is past the end of the campaign.
            return int(slots[0])
        if blocked_run and superseded and superseded[-1] == blocked_run:
            # The Run that did not complete was appended to superseded_run_ids by
            # the loop and is the Run after the last completed one (_pause clears
            # current_run, so completed_runs + 1 is its index).
            return int(self._state.get("completed_runs") or 0) + 1
        return None

    def _recorded_recovery(self, block: dict) -> Optional[dict]:
        """The ``pair_recoveries`` record made for exactly this block, if any."""

        stamp = block.get("recorded_at")
        run = block.get("blocked_after_run_id")
        for record in self._state.get("pair_recoveries") or []:
            if record.get("block_recorded_at") == stamp and record.get("block_run_id", run) == run:
                return record
        return None

    def applies_to_block(self, block: dict) -> bool:
        """Whether ``block`` belongs to this (hardware_system_test) campaign."""

        if self._state.get("purpose") != "hardware_system_test" or self._state.get("state") != "paused":
            return False
        # A real HST block carries TECHNICAL_VALIDATION (or, for legacy blocks,
        # no purpose); only a Main block is never this campaign's. Any other
        # block is matched to this campaign by its Run id below.
        purpose = str(block.get("scientific_purpose") or "").upper()
        if purpose == pair_recovery.MAIN_PURPOSE:
            return False
        if self._recorded_recovery(block) is not None:
            return True
        blocked_run = block.get("blocked_after_run_id")
        return blocked_run in list(self._state.get("run_ids") or []) or blocked_run in (
            self._own_superseded()
        )

    def _own_superseded(self) -> list:
        """superseded_run_ids of THIS campaign (older campaigns' entries are kept
        on disk but are not this campaign's Runs)."""

        baseline = int(self._state.get("superseded_baseline") or 0)
        return list(self._state.get("superseded_run_ids") or [])[baseline:]

    def _hst_pair(self, failed: int) -> tuple[int, int]:
        start = failed if failed % 2 == 1 else failed - 1
        n = int(self._state.get("run_count") or start + 1)
        return start, min(start + 1, n)

    def _aborted_slot(self, index: int) -> Optional[dict]:
        """This campaign's record of the slot's last attempt that did not complete, or ``None``."""

        record = (self._state.get("aborted_runs") or {}).get(str(index))
        if not isinstance(record, dict) or record.get("run_id") not in self._own_superseded():
            return None
        return record

    @staticmethod
    def _aborted_label(index: int, record: dict) -> str:
        done = record.get("conditions_completed")
        planned = record.get("conditions_planned")
        if record.get("stimulus_complete") is True:
            return f"Run {index} (aborted after the full stimulus)"
        if isinstance(done, int) and done <= 0:
            return f"Run {index} (aborted before the first condition)"
        if isinstance(done, int):
            of = f" of {planned}" if isinstance(planned, int) else ""
            return f"Run {index} (aborted at condition {done + 1}{of})"
        return f"Run {index} (aborted)"

    def _hst_members(self, failed: int, start: int, end: int) -> list[dict]:
        run_ids = list(self._state.get("run_ids") or [])
        members = []
        for index, member in ((start, "odd"), (start + 1, "even")):
            run_id = run_ids[index - 1] if 0 < index <= len(run_ids) else None
            aborted = None if run_id else self._aborted_slot(index)
            if aborted is not None:
                run_id = aborted["run_id"]
                label = self._aborted_label(index, aborted)
                status = "ABORTED"
            else:
                label = f"Run {index}" if run_id or index <= end else f"Run {index} (not in this campaign)"
                status = "COMPLETED" if run_id else "NOT_STARTED"
            members.append({
                "member": member,
                "run_index": index,
                "formal_run_number": index,
                "run_id": run_id,
                "attempt_id": None,
                "label": label,
                "status": status,
                "failed_boundary_scan": index == failed,
            })
        return members

    def pair_recovery_state(self) -> dict:
        """The ``pair_recovery`` object for a hardware_system_test campaign (durable)."""

        recoveries = list(self._state.get("pair_recoveries") or [])
        last = recoveries[-1] if recoveries else None
        # P9: an ended (or complete) campaign records no more Runs, so its last
        # recovered pair is never "to be recorded again" any more.
        finished = self._state.get("state") in ("ended", "complete")
        if finished:
            recovered = False
        elif last and last.get("rerecord_context"):
            recovered = bool({int(last["pair_start"]), int(last["pair_end"])} & set(self._state.get("rerecord_slots") or []))
        else:
            recovered = bool(last) and int(self._state.get("completed_runs") or 0) < int(last["pair_end"])
        if recovered:
            post_phase = "recovered"
        elif self._state.get("state") == "ended" and last and (
            int(self._state.get("completed_runs") or 0) < int(last["pair_end"])
            or bool({int(last["pair_start"]), int(last["pair_end"])} & set(self._state.get("rerecord_slots") or []))
        ):
            post_phase = "campaign_ended"  # ended before the pair was recorded again (or while still queued)
        else:
            post_phase = "recollected"
        state = {
            "schema_version": pair_recovery.PAIR_RECOVERY_SCHEMA,
            "purpose": "hardware_system_test",
            "offered": False,
            "phase": "recovered" if recovered else "none",
            "reason_code": "no_active_boundary_block",
            "reason": None,
            "reversal_pair_id": None,
            "failed_pair_generation": None,
            "next_pair_generation": None,
            "failed_member": None,
            "is_final_boundary": False,
            "affected_attempts": [],
            "action": None,
            # the active block's kind (``post_scan_not_valid`` or None).
            "block_kind": None,
            "post_recovery": (
                {**last, "phase": post_phase,
                 "provenance_preserved": True, "failed_generation_deleted": False,
                 "next_action": pair_recovery.NEXT_ACTION_AFTER_RECOVERY if recovered else None}
                if last else None
            ),
            "recoveries": recoveries,
        }
        block = self._executor.boundary_block()
        if block is None:
            if recovered:
                state["reason_code"] = "pair_recovered_resume_to_recollect"
            return state
        state["phase"] = "recovery_blocked"
        if not self.applies_to_block(block):
            state["reason_code"] = "block_belongs_to_another_purpose_or_state"
            state["reason"] = (
                "The failed contact scan belongs to another campaign (or to a "
                "different kind of Run), so it cannot be repeated from this page. "
                "End the previous campaign first, then start a new one."
            )
            return state
        recorded = self._recorded_recovery(block)
        failed = int(recorded["failed_run_index"]) if recorded else self._failed_run_index(block)
        if failed is None:
            state["reason_code"] = "pair_run_identity_missing"
            state["reason"] = (
                "The Run that failed its contact scan cannot be matched to this "
                "campaign, so the pair cannot be repeated from this page."
            )
            return state
        start, end = self._hst_pair(failed)
        n = int(self._state.get("run_count") or 0)
        state.update(
            offered=True,
            phase="recovery_offered",
            reason_code="own_boundary_scan_failed_repeat_pair",
            reason=pair_recovery.failure_reason(block, failed),
            block_kind=block.get("kind"),
            reversal_pair_id=f"hardware_system_test-pair-{(start + 1) // 2:02d}",
            failed_member="odd" if failed % 2 == 1 else "even",
            is_final_boundary=bool(n) and failed == n,
            affected_attempts=self._hst_members(failed, start, end),
            failed_scan=pair_recovery.failed_scan_record(block),
            action=pair_recovery.recovery_action(purpose="hardware_system_test", kind=block.get("kind")),
        )
        return state

    def recover_failed_pair(self, block: dict) -> dict:
        with self._state_lock:
            return self._recover_failed_pair_locked(block)

    def _recover_failed_pair_locked(self, block: dict) -> dict:
        """Rewind the campaign to the start of the failed pair (idempotent).

        Called by the boundary-contact resolve route BEFORE it clears the
        block. The failed pair's Run ids move to ``superseded_run_ids`` (kept,
        never deleted) and ``completed_runs`` drops to the run before the pair,
        so the next Resume re-collects BOTH Runs through the ordinary loop and
        admission. Durable in ``campaign_state.json``.
        """

        stamp = block.get("recorded_at")
        recorded = self._recorded_recovery(block)
        if recorded is not None:
            return {**recorded, "performed": True, "already_recorded": True}
        if not self.applies_to_block(block):
            raise pair_recovery.PairRecoveryError(
                "The campaign is not paused on this boundary block.",
                reason_code="campaign_not_paused_on_block",
            )
        failed = self._failed_run_index(block)
        if failed is None:
            raise pair_recovery.PairRecoveryError(
                "The failed Run of the pair cannot be identified.",
                reason_code="pair_run_identity_missing",
            )
        start, end = self._hst_pair(failed)
        members = self._hst_members(failed, start, end)
        run_ids = list(self._state.get("run_ids") or [])
        done = int(self._state.get("completed_runs") or 0)
        # a failure during a RE-RECORDED pair (later Runs already completed, or slots queued) repeats
        # only that pair; the campaign does not move backwards and later Runs are never superseded.
        rerecord_context = done > end or bool(self._state.get("rerecord_slots"))
        moved = [r for r in run_ids[start - 1:end] if r] if rerecord_context else run_ids[start - 1:]
        record = {
            "performed": True,
            "purpose": "hardware_system_test",
            "reversal_pair_id": f"hardware_system_test-pair-{(start + 1) // 2:02d}",
            "failed_run_index": failed,
            "pair_start": start,
            "pair_end": end,
            "affected_attempts": members,
            "superseded_run_ids": moved,
            "preserved_not_deleted": True,
            "block_recorded_at": stamp,
            "block_run_id": block.get("blocked_after_run_id"),
            "block_kind": block.get("kind"),
            "recovered_at": _now(),
        }
        if rerecord_context:
            record["rerecord_context"] = True
            for i in range(start, end + 1):
                if 0 < i <= min(len(run_ids), done):
                    run_ids[i - 1] = None
            self._state["run_ids"] = run_ids
            self._state["superseded_run_ids"] = list(self._state.get("superseded_run_ids") or []) + moved
            # The failing pair is the one in progress: it goes first; only slots already recorded are queued.
            requeue = [i for i in (start, end) if i <= done]
            self._state["rerecord_slots"] = requeue + [
                i for i in (self._state.get("rerecord_slots") or []) if i not in requeue
            ]
        else:
            self._state["run_ids"] = run_ids[: start - 1]
            self._state["superseded_run_ids"] = list(self._state.get("superseded_run_ids") or []) + moved
            self._state["completed_runs"] = start - 1
        self._state.setdefault("pair_recoveries", []).append(record)
        # The pair is re-collected: its slots' aborted-attempt notes are now history
        # (kept in this record's affected_attempts).
        for i in range(start, end + 1):
            (self._state.get("aborted_runs") or {}).pop(str(i), None)
        self._state.update(
            pause_reason_code="pair_recovered_resume_to_recollect",
            # (software review) the text branches on the block kind
            # a not-valid end-of-Run check is a board fault, not a failed contact scan.
            human_pause_reason=(
                f"Runs {start}-{end} were superseded after a not-valid end-of-Run contact "
                "check (board fault); Resume re-collects both."
                if post_scan_not_valid.is_not_valid_block(block)
                else f"Runs {start}-{end} were superseded after a failed boundary scan; "
                "Resume re-collects both."
            ),
            next_action=pair_recovery.NEXT_ACTION_AFTER_RECOVERY,
        )
        self._persist()
        try:
            campaign_attempt_table.append_recovery_ledger(self._path.parent, {
                **record,
                "campaign_id": self._state.get("campaign_id"),
                "campaign_started_at": self._state.get("started_at"),
            })
        except Exception:
            pass
        self._write_attempt_table()
        return record

    def check_reopen_pair_for_sd_unusable(self, slot: Optional[int] = None) -> None:
        """Raise the ``CampaignStateError`` :meth:`reopen_pair_for_sd_unusable` would raise for ``slot``; change nothing.

        The same checks, in the same order, under the same lock, so the SD button can refuse BEFORE it writes
        its evidence file and the offer list can offer exactly the Runs a press would accept. ``slot=None``
        checks the campaign only (running, boundary block, being ended, paused or complete).
        """

        with self._state_lock:
            self._sd_reopen_precheck(slot, evidence_digest=None)

    def _sd_reopen_precheck(self, slot: Optional[int], *, evidence_digest: Optional[str]) -> Optional[dict]:
        """The refusals of an SD-button reopen (caller holds ``_state_lock``). Returns the existing record when
        ``evidence_digest`` was already applied (idempotent), else ``None``; raises on a refusal."""

        if self._task is not None and not self._task.done():
            raise CampaignStateError(
                "A Run is being recorded; press the button after it ends.", reason_code="campaign_running"
            )
        block = self._executor.boundary_block()
        if block is not None:
            remedy = (
                "Resolve it (repeat the pair)"
                if post_scan_not_valid.is_not_valid_block(block)
                else f"{boundary_contact.failed_electrodes_text(block)}. {boundary_contact.CONTACT_REMEDY_TEXT}"
            )
            raise CampaignStateError(
                f"A boundary contact scan has failed and is not resolved. {remedy} first; then press the button.",
                reason_code="boundary_contact_blocked",
            )
        if self._ending:
            raise CampaignStateError(
                "The campaign is being ended; a pair can no longer be re-recorded in it.",
                reason_code="campaign_not_reopenable",
            )
        if self._state["state"] not in ("complete", "paused"):
            raise CampaignStateError(
                f"The campaign is {self._state['state']}; a pair can only be re-recorded while it is paused or "
                "complete (an ended campaign cannot be reopened).",
                reason_code="campaign_not_reopenable",
            )
        if slot is None:
            return None
        n = int(self._state.get("run_count") or 0)
        done = int(self._state.get("completed_runs") or 0)
        if not isinstance(slot, int) or isinstance(slot, bool) or not 1 <= slot <= min(n, max(done, 0)):
            raise CampaignStateError(
                f"Run {slot} is not a recorded Run of this campaign.", reason_code="campaign_slot_not_recorded"
            )
        if evidence_digest is not None:
            for record in self._state.get("pair_rerecords") or []:
                if record.get("evidence_digest") == evidence_digest:
                    return dict(record)
        start = slot if slot % 2 == 1 else slot - 1
        end = min(start + 1, n)
        if done % 2 == 1 and done < n and start != done:
            # as for Main: a pair already half recorded is finished first, never split.
            raise CampaignStateError(
                f"Run {done} of another pair has been recorded and Run {done + 1} has not. Let that pair "
                "finish, then press the button; the pair you re-record is then recorded next.",
                reason_code="pair_in_flight",
            )
        queued = set(self._state.get("rerecord_slots") or [])
        if queued & {start, end}:
            raise CampaignStateError(
                f"The pair of Runs {start}-{end} is already waiting to be re-recorded.",
                reason_code="pair_already_queued",
            )
        return None

    def reopen_pair_for_sd_unusable(self, slot: int, *, evidence_ref: str, evidence_digest: str) -> dict:
        """Reopen the campaign at the pair holding ``slot`` because a Run's SD file is missing or unusable.

        -(5). The pair's recorded Run ids move to ``superseded_run_ids`` (kept, never
        deleted); both slots (odd, then even) are queued in ``rerecord_slots`` and re-recorded first on the
        next Re-arm and resume, through the same admission, readiness and boundary scans as any Run, then the
        campaign continues or completes again. No limit on how many times a pair is reopened. A finished
        (``complete``) campaign becomes ``paused``; an already paused one keeps its own pause reason. Refused
        while a Run is being recorded and once the campaign has been ended. The caller (eeg.tv_rerecord) has
        already refused after the analysis has started.
        """

        with self._state_lock:
            existing = self._sd_reopen_precheck(slot, evidence_digest=evidence_digest)
            if existing is not None:
                return existing  # idempotent for the same evidence
            n = int(self._state.get("run_count") or 0)
            done = int(self._state.get("completed_runs") or 0)
            start = slot if slot % 2 == 1 else slot - 1
            end = min(start + 1, n)
            queued = set(self._state.get("rerecord_slots") or [])
            slots = [i for i in (start, end) if i <= done]
            run_ids = list(self._state.get("run_ids") or [])
            moved = [run_ids[i - 1] for i in slots if 0 < i <= len(run_ids) and run_ids[i - 1]]
            for i in slots:
                if 0 < i <= len(run_ids):
                    run_ids[i - 1] = None
            record = {
                "pair_start": start,
                "pair_end": end,
                "slots": slots,
                "requested_slot": slot,
                "superseded_run_ids": moved,
                "preserved_not_deleted": True,
                "evidence_ref": evidence_ref,
                "evidence_digest": evidence_digest,
                "reopened_at": _now(),
            }
            before = json.loads(json.dumps(self._state))  # rollback snapshot, as continue_after_arm takes
            try:
                self._state["run_ids"] = run_ids
                self._state["superseded_run_ids"] = list(self._state.get("superseded_run_ids") or []) + moved
                # Arrival order : a half re-recorded pair already queued is finished before a later pair.
                self._state["rerecord_slots"] = list(self._state.get("rerecord_slots") or []) + [
                    i for i in slots if i not in queued
                ]
                self._state.setdefault("pair_rerecords", []).append(record)
                if self._state["state"] == "complete":
                    self._pause(
                        "sd_rerecord_pending",
                        f"Runs {start}-{end} will be recorded again because a Run's SD file was missing or unusable. "
                        "Press Resume to record them.",
                        "resume",
                    )
                else:
                    self._persist()
            except Exception as exc:  # noqa: BLE001 -- nothing may be queued if the state could not be saved
                self._state = before
                self._persist_error = f"{type(exc).__name__}: {exc}"
                raise CampaignStateError(
                    f"The campaign state could not be saved ({self._persist_error}); the pair was not queued "
                    "and nothing was changed.",
                    reason_code="campaign_state_not_saved",
                ) from exc
            return record

    def request_pause_after_pair(self) -> dict:
        """"Pause after this pair": the pair in flight finishes normally, then the campaign
        pauses before the next pair's first Run starts (pressed during a pair's first Run it
        pauses after the next Run; during its second Run, after this Run), so no recorded Run is
        set aside by the pair rule. Nothing is aborted. Idempotent while pending. Valid only while
        the campaign is running."""

        if self._state["state"] != "running" or self._task is None or self._task.done():
            raise CampaignStateError(
                f"Pause after this pair is only possible while the campaign is running (it is {self._state['state']}).",
                reason_code="pause_after_pair_not_running",
            )
        if not self._state.get("pause_after_pair_requested"):
            self._state.update(pause_after_pair_requested=True, pause_after_pair_requested_at=_now())
            self._persist()
        return self.status()

    def cancel_pause_after_pair(self) -> dict:
        """Withdraw a pending "Pause after this pair" before the pair ends.
        A no-op when none is pending (the campaign simply carries on)."""

        if self._state.get("pause_after_pair_requested"):
            self._state.update(pause_after_pair_requested=False, pause_after_pair_requested_at=None)
            self._persist()
        return self.status()

    async def stop_run_now(self, *, on_accepted: Optional[Callable[[], None]] = None) -> dict:
        """"Stop this Run now".

        Ends the running Run at once, gracefully, through the EXISTING stop path (:meth:`abort` ->
        ``executor.abort_current`` -> ``ProtocolConductor.stop``: stimulus stopped, the one physical
        SD close, ``protocols.stop(status="aborted")``). The attempt stays on disk ABORTED with abort
        reason ``operator_stopped``. The campaign pauses (``operator_stopped_run``) with the Run's
        pair queued again by the pair rule (:meth:`_restart_pair_after_interruption`) the first Run
        of a pair is recorded again alone; a stop during the second Run records the whole pair again.
        Never retried automatically: any retry is cancelled and the "same failure twice"
        memory is cleared, because an operator stop is not a failure. Resume runs every pre-run
        check, then the pair. Refused, with nothing stopped, unless a campaign is running.
        ``on_accepted`` is called once the Stop is accepted, before the (long) stop itself."""

        if self._waiting_for_retry():
            return await self._stop_while_waiting_for_retry()
        if self._state["state"] != "running" or self._task is None or self._task.done():
            raise CampaignStateError(
                "Stop this Run now is only possible while a campaign Run is running "
                f"(the campaign is {self._state['state']}). Nothing was stopped.",
                reason_code="stop_run_not_running",
            )
        self._operator_stop_run = True
        campaign_auto_retry.reset_stop_rule_state(self._state)
        if on_accepted is not None:
            on_accepted()
        return await self.abort(OPERATOR_STOPPED_ABORT_REASON)

    def _waiting_for_retry(self) -> bool:
        task = self._retry_task
        return (
            self._state.get("state") == "paused"
            and isinstance(self._state.get("auto_retry_pending"), dict)
            and task is not None
            and not task.done()
        )

    async def _stop_while_waiting_for_retry(self) -> dict:
        """Stop pressed while the campaign waits for an automatic retry (pm339 Q8,
        design guardian 3 Dec item 1): the retry is cancelled, the held board is
        released at once, and the campaign stays paused (not ended)."""

        campaign_auto_retry.reset_stop_rule_state(self._state)
        await self.cancel_auto_retry("operator_stop")
        await self._release_held_stream_now(campaign_auto_retry.OPERATOR_STOP_RELEASE_REASON)
        self._state["human_pause_reason"] = OPERATOR_STOP_WHILE_WAITING_TEXT
        self._persist()
        return self.status()

    def _operator_stop_text(self, index: int, *, aborted: bool) -> str:
        """The plain pause text after "Stop this Run now", before the pair rule's own sentence.

        ``aborted``: a Run was in flight and was ended (``index`` is that Run). Otherwise the stop
        landed between Runs (or as a Run completed) and ``index`` is the Run that did not start:
        nothing was aborted, and only the pair rule (a pair whose first Run has ended) records
        anything again. :meth:`_pause_operator_stop` adds the closing instruction."""

        if aborted:
            text = (
                f"Run {index} was stopped with Stop this Run now. It was ended at once and is kept on disk "
                "as an aborted attempt; nothing was deleted."
            )
            if index % 2 == 1:
                text += f" Run {index} is the first Run of its pair, so it is recorded again."
            return text
        return (
            f"Stop this Run now was pressed between Runs, before Run {index} started, so nothing was aborted."
        )

    def _pause_operator_stop(self, index: int, *, aborted: bool, raw: Optional[str]) -> None:
        """pause for "Stop this Run now"; the pair rule runs inside :meth:`_pause`. The text always
        ends with the instruction to reconnect the headset before Resume (the stop restored it)."""

        restarts_before = len(self._state.get("pair_restarts") or [])
        self._pause(OPERATOR_STOPPED_RUN_REASON_CODE, self._operator_stop_text(index, aborted=aborted),
                    "resume", raw_reason=raw)
        text = str(self._state.get("human_pause_reason") or "")
        if not aborted and len(self._state.get("pair_restarts") or []) == restarts_before:
            text += " Nothing is recorded again."
        if campaign_auto_retry.needs_power_cycle(raw):
            text += " " + campaign_auto_retry.POWER_CYCLE_TEXT
        self._state["human_pause_reason"] = f"{text} {campaign_auto_retry.OPERATOR_STOP_RESUME_TEXT}".strip()
        self._persist()

    async def abort(self, reason: str = "operator_abort") -> dict:
        # An operator Stop never lets an automatic retry continue: the stop flag and the
        # cancel reason are set before anything awaits, so a retry's resume in flight
        # is refused (continue_after_arm) rather than racing the Stop.
        self._stop_requested.set()
        self._request_retry_cancel("operator_stop")
        await self.cancel_auto_retry("operator_stop")
        if self._task is not None and not self._task.done():
            if self._state.get("state") in ("complete", "paused"):
                # The outcome is already recorded; the task is only finishing
                # its tail (the off-loop restore, then the stream
                # release). Before that tail had no await, so a Stop here
                # found the task done and changed nothing: it still changes
                # nothing -- no "stopping" over the outcome, no Run abort -- and
                # returns once the tail has finished.
                await asyncio.wait({self._task})
                return self.status()
            self._state["state"] = "stopping"
            self._persist()
            await self._executor.abort_current(reason)
            try:
                await self._task
            except asyncio.CancelledError:  # pragma: no cover - defensive
                pass
        return self.status()

    # ------------------------------------------------ automatic retry (A/D/E)
    def _retry_candidate_for(
        self, run_index: int, code: str, raw_reason: str, *, operator_pause_requested: bool
    ) -> Optional[dict]:
        """What a retry would recover from, or None when this pause is never retried.

        Never: no policy wired; a purpose outside ``RETRY_PURPOSES`` (Main
        and technical validation are retried alike); an operator Stop or pause
        request; a boundary-contact block (a contact failure needs a re-gel);
        a cause the classifier does not name (contact failures naming channels
        included)."""

        if self._auto_retry is None:
            return None
        if self._state.get("purpose") not in campaign_auto_retry.RETRY_PURPOSES:
            return None
        if self._stop_requested.is_set() or operator_pause_requested:
            return None
        try:
            if self._executor.boundary_block() is not None:
                return None
        except Exception:  # noqa: BLE001 -- fail closed: an unreadable block is not retried
            return None
        cause = campaign_auto_retry.classify_retry_cause(code, raw_reason)
        if cause is None:
            return None
        return {"cause": cause, "run_index": int(run_index), "reason_code": code, "raw_reason": raw_reason}

    def _schedule_retry(self, candidate: dict) -> None:
        """Arm the next automatic retry for the CURRENT pause, or give up for a person."""

        policy = self._auto_retry
        if policy is None or self._state.get("state") != "paused":
            return
        if self._state.get("pause_reason_code") in campaign_auto_retry.NEVER_RETRIED_PAUSE_CODES:
            self._give_up(candidate, "not_retried", "the campaign is now paused for a reason the app may not retry")
            return
        streak = int(self._state.get("auto_retry_streak") or 0)
        original = candidate.get("original_reason")
        if original is None:
            original = self._state.get("human_pause_reason")
        # the same check failing for the same reason twice in a row, or 30 minutes of
        # automatic retries of this Run, stops the retrying and leaves the pause to a person.
        now = float(policy.clock())
        stop = campaign_auto_retry.retry_stop_rule(
            self._state, candidate, now=now, time_limit_s=policy.retry_time_limit_s,
            same_failure_stop=policy.same_failure_stop,
        )
        if stop is not None:
            self._give_up({**candidate, "original_reason": original}, stop[0], stop[1])
            return
        if streak >= policy.max_retries:
            self._give_up({**candidate, "original_reason": original}, "exhausted",
                          f"automatic recovery was tried {policy.max_retries} times and did not succeed")
            return
        number = streak + 1
        # a wait that would cross the Run's 30-minute deadline is cut to the time left.
        wait = campaign_auto_retry.shortened_wait(
            self._state, candidate.get("run_index"), now, policy.wait_for(number), policy.retry_time_limit_s)
        now = float(policy.clock())
        pending = {
            "retry_id": uuid.uuid4().hex,
            "campaign_id": self._state.get("campaign_id"),
            "retry_number": number,
            "max_retries": policy.max_retries,
            "cause": candidate["cause"],
            "run_index": candidate["run_index"],
            "reason_code": candidate.get("reason_code"),
            "wait_s": wait,
            "deadline_wait": wait < policy.wait_for(number),
            "scheduled_at": now,
            "due_at": now + wait,
            "original_reason": original,
        }
        self._state["auto_retry_streak"] = number
        self._state["auto_retry_pending"] = pending
        self._state["human_pause_reason"] = campaign_auto_retry.retry_pause_text(
            original, wait_s=wait, number=number, max_retries=policy.max_retries,
            cause=candidate["cause"], purpose=str(self._state.get("purpose") or "hardware_system_test"),
        )
        if pending["deadline_wait"]:
            self._state["human_pause_reason"] = campaign_auto_retry.deadline_wait_text(
                original, wait_s=wait, limit_s=policy.retry_time_limit_s, purpose=str(self._state.get("purpose") or "hardware_system_test"))
        self._persist()
        logger.warning(
            "campaign %s: automatic retry %d of %d after %s (Run %s) in %.0f s",
            pending["campaign_id"], number, policy.max_retries, pending["cause"], pending["run_index"], wait,
        )
        self._retry_cancel_reason = None
        self._retry_task = asyncio.get_running_loop().create_task(
            self._run_retry(pending, candidate, self._pause_seq), name=f"campaign-auto-retry-{number}"
        )

    def _retry_blocker(self, pending: dict, seq: int) -> Optional[str]:
        if self._retry_cancel_reason:
            return self._retry_cancel_reason
        if self._state.get("state") != "paused":
            return "campaign_no_longer_paused"
        if seq != self._pause_seq:
            return "campaign_paused_again"
        if self._state.get("campaign_id") != pending.get("campaign_id"):
            return "different_campaign"
        if self._state.get("purpose") not in campaign_auto_retry.RETRY_PURPOSES:
            return "purpose_not_retried"
        try:
            if self._executor.boundary_block() is not None:
                return "boundary_contact_block"
        except Exception:  # noqa: BLE001
            return "boundary_state_unreadable"
        return None

    async def _run_retry(self, pending: dict, candidate: dict, seq: int) -> None:
        policy = self._auto_retry
        token = _IN_AUTO_RETRY.set(True)
        entry = dict(pending)
        result: dict = {}
        try:
            self._retry_phase = "waiting"
            try:
                loop_task = self._task
                if loop_task is not None and not loop_task.done() and loop_task is not asyncio.current_task():
                    await asyncio.wait({loop_task})
                await policy.sleep(pending["wait_s"])
            except asyncio.CancelledError:
                self._finish_retry(entry, "cancelled", self._retry_cancel_reason or "cancelled", result)
                return
            blocker = self._retry_blocker(pending, seq)
            if blocker is not None:
                self._finish_retry(entry, "cancelled", blocker, result)
                return
            if pending.get("deadline_wait") or campaign_auto_retry.time_is_up(
                    self._state, pending.get("run_index"), policy.clock(), policy.retry_time_limit_s):
                # no recovery or attempt starts at or after the Run's 30-minute deadline
                # (a wait cut to the time left always ends here, whatever the wall clock says).
                self._finish_retry(entry, campaign_auto_retry.RETRY_TIME_LIMIT_REACHED, campaign_auto_retry.stop_pause_text(
                    campaign_auto_retry.RETRY_TIME_LIMIT_REACHED, candidate, limit_s=policy.retry_time_limit_s), result)
                return
            if not self._resume_confirmation_ok(True):
                # a retry within the current sitting is covered by the
                # sitting's confirmation; otherwise (a new sitting, e.g. after a backend
                # restart) only a person can record one.
                self._finish_retry(entry, "needs_human", PLACEMENT_CONFIRMATION_REQUIRED, result)
                return
            self._retry_phase = "recovering"
            entry["recovery_started_at"] = float(policy.clock())
            logger.warning(
                "campaign %s: automatic retry %d of %d: recovering from %s",
                pending.get("campaign_id"), pending["retry_number"], pending["max_retries"], pending["cause"],
            )
            try:
                result = dict(await policy.actions.recover(
                    cause=pending["cause"],
                    campaign=self.status(),
                    should_continue=campaign_auto_retry.RetryContinue(
                        lambda: self._retry_cancel_reason,
                        lambda: campaign_auto_retry.time_is_up(
                            self._state, pending.get("run_index"), policy.clock(), policy.retry_time_limit_s)),
                ) or {})
            except asyncio.CancelledError:
                self._finish_retry(entry, "cancelled", self._retry_cancel_reason or "cancelled", result)
                return
            except Exception as exc:  # noqa: BLE001 -- a broken recovery is a failed retry
                result = {"resumed": False, "reason": f"{type(exc).__name__}: {exc}", "steps": []}
        finally:
            self._retry_phase = None
            _IN_AUTO_RETRY.reset(token)
        if self._retry_cancel_reason and not result.get("resumed"):
            self._finish_retry(entry, "cancelled", self._retry_cancel_reason, result)
        elif result.get("operator_active"):
            # A person is working on the rig (contact check, Arm, EEG mode change):
            # the retry withdraws and the pause is theirs.
            self._finish_retry(entry, "cancelled", "operator_activity", result)
        elif result.get("resumed"):
            self._finish_retry(entry, "resumed", None, result)
        elif result.get("contact_qc_failure"):
            self._finish_retry(entry, "stopped_contact_qc_failure",
                               result.get("reason") or "a contact check failed naming channels", result)
        elif result.get("needs_human") and not campaign_auto_retry.is_time_limit_refusal(result):
            self._finish_retry(entry, "needs_human", result.get("reason") or "needs a person", result)
        elif campaign_auto_retry.time_is_up(self._state, pending.get("run_index"), policy.clock(),
                                policy.retry_time_limit_s):
            # the deadline passed while recovering and no attempt began.
            self._finish_retry(entry, campaign_auto_retry.RETRY_TIME_LIMIT_REACHED, campaign_auto_retry.stop_pause_text(
                campaign_auto_retry.RETRY_TIME_LIMIT_REACHED, candidate, limit_s=policy.retry_time_limit_s), result)
        else:
            # a re-arm refused after the wait because the Cyton was not provably
            # in default mode is what the NEXT retry recovers.
            next_cause = campaign_auto_retry.cause_after_failed_recovery(candidate["cause"], result.get("reason"))
            self._finish_retry(entry, "recovery_failed", result.get("reason") or "recovery failed", result,
                               next_candidate={**candidate, "cause": next_cause,
                                               "from_failed_recovery": True,
                                               "recovery_step": campaign_auto_retry.failed_recovery_step(result),
                                               "recovery_reason": result.get("reason"),
                                               "original_reason": pending.get("original_reason")})

    def _finish_retry(
        self, entry: dict, outcome: str, reason: Optional[str], result: dict,
        *, next_candidate: Optional[dict] = None,
    ) -> None:
        """Record one retry's outcome (state, ledger, table, server log) and decide what is next."""

        policy = self._auto_retry
        entry = {
            **entry,
            "outcome": outcome,
            "reason": reason,
            "steps": list(result.get("steps") or []),
            "finished_at": float(policy.clock()) if policy is not None else _now(),
        }
        pending = self._state.get("auto_retry_pending")
        own = isinstance(pending, dict) and pending.get("retry_id") == entry.get("retry_id")
        if own:
            self._state["auto_retry_pending"] = None
        self._state.setdefault("auto_retries", []).append(entry)
        still_paused = self._state.get("state") == "paused"
        if own and still_paused and outcome in campaign_auto_retry.STOP_PAUSE_CODES:
            self._state["pause_reason_code"] = campaign_auto_retry.STOP_PAUSE_CODES[outcome]
            self._state["human_pause_reason"] = reason
        if own and still_paused and outcome in ("cancelled", "needs_human", "stopped_contact_qc_failure"):
            self._state["human_pause_reason"] = self._human_reason_after_retry(entry)
        self._persist()
        self._record_retry(entry)
        if outcome == "recovery_failed" and own and still_paused and next_candidate is not None:
            self._schedule_retry(next_candidate)

    def _human_reason_after_retry(self, entry: dict) -> str:
        original = entry.get("original_reason") or ""
        outcome = entry.get("outcome")
        if outcome == "cancelled":
            return original
        if outcome == "stopped_contact_qc_failure":
            why = ("a contact check failed naming channels, it is not retried. "
                   f"{boundary_contact.CONTACT_REMEDY_TEXT}")
        elif entry.get("reason") == PLACEMENT_CONFIRMATION_REQUIRED:
            why = "the headset placement must be confirmed by a person before a resume"
        else:
            why = str(entry.get("reason") or "it needs a person")
        return f"{original} Automatic recovery stopped: {why}. It needs you now.".strip()

    def _give_up(self, candidate: dict, outcome: str, reason: str) -> None:
        """No (further) retry: record why and leave the campaign paused for a person, as today."""

        entry = {
            "retry_id": uuid.uuid4().hex,
            "campaign_id": self._state.get("campaign_id"),
            "retry_number": None,
            "max_retries": self._auto_retry.max_retries if self._auto_retry else None,
            "cause": candidate.get("cause"),
            "run_index": candidate.get("run_index"),
            "reason_code": candidate.get("reason_code"),
            "wait_s": None,
            "scheduled_at": None,
            "outcome": outcome,
            "reason": reason,
            "steps": [],
            "finished_at": float(self._auto_retry.clock()) if self._auto_retry else _now(),
        }
        self._state["auto_retry_pending"] = None
        self._state.setdefault("auto_retries", []).append(entry)
        original = candidate.get("original_reason")
        if original is None:
            original = self._state.get("human_pause_reason") or ""
        self._state["human_pause_reason"] = campaign_auto_retry.give_up_pause_text(
            original, reason, candidate.get("cause"))
        if outcome in campaign_auto_retry.STOP_PAUSE_CODES:
            # its own pause code and a plain line naming the check and the reason.
            self._state["pause_reason_code"] = campaign_auto_retry.STOP_PAUSE_CODES[outcome]
            self._state["human_pause_reason"] = reason
        self._persist()
        self._record_retry(entry)
        # pm343 (A1 consistency): a give-up after a stream loss sets EEG Off.
        campaign_auto_retry.eeg_off_after_stream_loss_give_up(self._executor, candidate.get("cause"))

    def _record_retry(self, entry: dict) -> None:
        """Durable ledger + attempts table + server log. Best effort: never breaks the pause."""

        text = campaign_auto_retry.describe(entry)
        log = logger.info if entry.get("outcome") == "resumed" else logger.warning
        log("campaign %s: %s", entry.get("campaign_id"), text)
        try:
            campaign_auto_retry.append_ledger(self._path.parent, {
                **entry, "campaign_started_at": self._state.get("started_at"),
            })
        except Exception as exc:  # noqa: BLE001
            self._state["auto_retry_ledger_error"] = f"{type(exc).__name__}: {exc}"
            logger.warning("automatic retry ledger not written: %s", exc)
        self._write_attempt_table()

    def _request_retry_cancel(self, reason: str) -> None:
        task = self._retry_task
        if task is None or task.done() or task is asyncio.current_task():
            return
        self._retry_cancel_reason = reason
        if self._retry_phase in (None, "waiting"):
            task.cancel()

    def _refuse_cancelled_retry_resume(self, from_retry: bool) -> None:
        """A retry whose cancel was requested (operator Stop/End/Restart/Re-arm) never
        resumes the campaign, uses a placement confirmation or launches the loop."""

        if from_retry and self._retry_cancel_reason:
            raise CampaignStateError(
                f"The automatic retry was cancelled ({self._retry_cancel_reason}); the campaign "
                "stays paused for the operator.",
                reason_code="auto_retry_cancelled",
            )
        if from_retry and self._retry_deadline_passed():
            # the retry's own resume (the Run attempt) never starts at or after the deadline.
            raise CampaignStateError(
                f"{campaign_auto_retry.TIME_LIMIT_RESUME_REASON}: the automatic retries reached the 30-minute limit; "
                "the campaign stays paused for the operator.",
                reason_code=campaign_auto_retry.TIME_LIMIT_RESUME_REASON,
            )

    def _retry_deadline_passed(self) -> bool:
        policy = self._auto_retry
        pending = self._state.get("auto_retry_pending")
        if policy is None or not isinstance(pending, dict):
            return False
        return campaign_auto_retry.time_is_up(
            self._state, pending.get("run_index"), policy.clock(), policy.retry_time_limit_s)

    async def cancel_auto_retry(self, reason: str = "operator_cancel") -> str:
        """Withdraw any automatic retry (operator Stop / End / Restart).

        Returns ``"cancelled"``, ``"cancel_requested"`` (still winding down) or
        ``"no_retry_pending"`` (no retry was active, so nothing was cancelled).

        A retry still waiting is cancelled at once and recorded. One already recovering
        is told to stop (it checks between steps and on every contact-check poll, and
        can never resume once cancelled -- see ``_refuse_cancelled_retry_resume``); the
        caller waits for it only briefly (``AutoRetryPolicy.cancel_wait_s``), never for
        the whole recovery."""

        task = self._retry_task
        if task is None or task.done() or task is asyncio.current_task():
            return "no_retry_pending"
        if not self._retry_cancel_reason:
            self._request_retry_cancel(reason)
        grace = self._auto_retry.cancel_wait_s if self._auto_retry is not None else 5.0
        await asyncio.wait({task}, timeout=grace)
        if not task.done():
            pending = self._state.get("auto_retry_pending")
            if isinstance(pending, dict):
                pending["cancel_requested"] = self._retry_cancel_reason
                self._persist()
            return "cancel_requested"
        pending = self._state.get("auto_retry_pending")
        if isinstance(pending, dict):
            # Cancelled before its first step ran: record it here instead.
            self._finish_retry(dict(pending), "cancelled", reason, {})
        return "cancelled"


    async def wait(self) -> dict:
        """Await the running loop (tests and shutdown); never used by routes."""

        while True:
            pending = [t for t in (self._task, self._retry_task) if t is not None and not t.done()]
            if not pending:
                break
            await asyncio.wait(pending)
        task = self._task
        if task is not None:
            await task
        return self.status()

    # -------------------------------------------------------------------- loop
    def _record_verdict(self, outcome: dict) -> None:
        verdict = outcome.get("boundary_verdict") or self._executor.last_boundary_verdict()
        if verdict is not None:
            self._state["last_boundary_verdict"] = verdict

    def _boundary_block(self) -> Optional[dict]:
        """The active boundary block, or None.

        An unreadable store (``BoundaryContactStateError``) raises
        :class:`CampaignStateError` with reason code ``boundary_state_unreadable``
        (follow-up audit): every caller refuses or pauses by that name, never on
        a raw error and never as "nothing is blocked".
        """

        try:
            return self._executor.boundary_block()
        except boundary_contact.BoundaryContactStateError as exc:
            raise CampaignStateError(
                post_scan_not_valid.BOUNDARY_STATE_UNREADABLE_TEXT + f" ({exc})",
                reason_code=post_scan_not_valid.BOUNDARY_STATE_UNREADABLE,
            ) from exc

    def _blocked(self) -> bool:
        try:
            block = self._boundary_block()
        except CampaignStateError:
            # Follow-up audit: the store cannot be read, so whether a block is
            # active is unknown -- pause by name (fail closed), never start a Run.
            self._pause(
                post_scan_not_valid.BOUNDARY_STATE_UNREADABLE,
                post_scan_not_valid.BOUNDARY_STATE_UNREADABLE_TEXT,
                "restore_boundary_contact_state",
            )
            return True
        if block is None:
            return False
        self._state["last_boundary_verdict"] = {"passed": False, "block": block}
        if post_scan_not_valid.is_not_valid_block(block):
            # a not-valid end-of-Run contact check (a board fault).
            # No re-check: reset the board, then "Repeat the pair".
            self._pause(
                "boundary_contact_blocked",
                post_scan_not_valid.block_text(block, self._failed_run_index(block)) + " No further Run is started until then.",
                "resolve_boundary_contact_scan_then_resume",
            )
            return True
        self._pause(
            "boundary_contact_blocked",
            (
                "The last boundary contact scan failed: "
                f"{boundary_contact.failed_electrodes_text(block)}. No further Run is started "
                f"until then. {boundary_contact.CONTACT_REMEDY_TEXT}."
            ),
            "resolve_boundary_contact_scan_then_resume",
        )
        return True

    async def _loop(self) -> None:
        # The campaign owns the stream between Runs: whichever way the loop
        # ends (complete, pause, stop, error, cancel) the board is released.
        try:
            await self._loop_body()
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 -- a dead loop is a named pause, never silent
            self._record_loop_death(exc)
            await self._failure_restore()
        finally:
            # D-163 (pm339 Q8): a pause keeps the board streaming and arms the 2 h
            # release from the start of the pause episode; an operator Stop, the
            # campaign's completion or end releases at once.
            await self._settle_held_stream()
            await self._drain_attempt_table()
            candidate, self._retry_candidate = self._retry_candidate, None
            if candidate is not None:
                try:
                    self._schedule_retry(candidate)
                except Exception:  # pragma: no cover - defensive: never break the pause
                    logger.exception("automatic retry could not be scheduled")

    def _hold_releases_at_once(self) -> bool:
        if self._state.get("state") != "paused":
            return True  # complete, ended, idle: the campaign no longer owns a stream
        # pm339 Q8: an explicit operator Stop (Stop this Run now, or the campaign Stop /
        # abort) releases at once.
        return (
            self._stop_requested.is_set()
            or self._state.get("pause_reason_code") == OPERATOR_STOPPED_RUN_REASON_CODE
        )

    def _record_stream_hold(self) -> None:
        hold = campaign_auto_retry.executor_stream_hold_status(self._executor)
        if hold is not None:
            self._state["stream_hold"] = hold

    async def _release_held_stream_now(self, reason: str) -> None:
        """Release a held stream at once (the merged release; on an error the hold is
        kept and the error recorded, never swallowed: the board may still stream).
        Shared pieces: ``campaign_auto_retry.call_releaser`` / ``record_release_outcome``."""

        releaser = getattr(self._executor, "release_between_runs", None)
        if not callable(releaser):
            return
        try:
            released = await asyncio.shield(campaign_auto_retry.call_releaser(releaser, reason))
            campaign_auto_retry.record_release_outcome(self._state, released, reason=reason, at=_now())
        except Exception as exc:  # noqa: BLE001
            self._state["stream_release_error"] = f"{type(exc).__name__}: {exc}"
        self._record_stream_hold()
        try:
            self._persist()
        except Exception:  # pragma: no cover - defensive
            pass

    async def _settle_held_stream(self) -> None:
        if self._hold_releases_at_once():
            reason = (
                campaign_auto_retry.OPERATOR_STOP_RELEASE_REASON
                if self._state.get("state") == "paused"
                else f"campaign_{self._state.get('state') or 'ended'}"
            )
            await self._release_held_stream_now(reason)
            return
        try:
            held = campaign_auto_retry.hold_executor_stream_for_pause(self._executor, self._auto_retry)
        except Exception:  # noqa: BLE001 -- the pause stands; fall back to a release
            logger.exception("the held stream could not be kept for the pause; releasing it")
            await self._release_held_stream_now("hold_failed")
            return
        if held:
            self._record_stream_hold()
            try:
                self._persist()
            except Exception:  # pragma: no cover - defensive
                pass
            return
        # An executor without a pause hold keeps the earlier rule: release at once.
        await self._release_held_stream_now("pause")

    async def _loop_body(self) -> None:
        try:
            # Every launch after Start's first one is a Resume after an interruption: a pair whose first Run has
            # ended and whose second has not (for example a failed contact scan resolved by re-gelling) is
            # recorded again from its first Run.
            if self._restart_pair_after_interruption(self._interruption()):
                self._persist()
                self._write_attempt_table()
            # a fresh Start's campaign-start headset reading (never on a Resume).
            self._headset_health_taken_for = None
            if self._headset_health_start_pending:
                self._headset_health_start_pending = False
                await self._record_headset_health(headset_health_log.PHASE_CAMPAIGN_START)
            n = int(self._state["run_count"])
            while int(self._state["completed_runs"]) < n or self._state.get("rerecord_slots"):
                if self._stop_requested.is_set():
                    if self._operator_stop_run:
                        # Stop this Run now landed between Runs (or a Run completed under it).
                        self._pause_operator_stop(self._next_run_index(), aborted=False,
                                                  raw=OPERATOR_STOPPED_ABORT_REASON)
                        return
                    self._pause("operator_abort", "The campaign was stopped by the operator.", "resume")
                    return
                if self._blocked():
                    return
                pair = self._executor.pair_state()
                if pair in ("stopped", "paused"):
                    self._pause(
                        f"pair_state_{pair}",
                        f"The pair state is {pair}. Resume re-runs the pre-run checks and continues.",
                        "resume",
                    )
                    return
                if self._state.get("pause_after_pair_requested") and self._next_run_index() % 2 == 1:
                    # "Pause after this pair": a pair boundary -- the previous pair (and its
                    # boundary scan, checked by _blocked above) is done; the next pair's first Run
                    # has not started. Inside a pair (the next Run is a second Run) the request
                    # waits for that Run, so the pair rule never sets a recorded Run aside.
                    upcoming = self._next_run_index()
                    ended = upcoming - 1
                    pair = f"Runs {ended - 1} and {ended}" if ended >= 2 else f"Run {ended}"
                    head = (
                        f"The campaign was paused after the pair {pair} at the operator's request (Pause after this pair). "
                        if ended >= 1 else
                        "The campaign was paused before its first Run at the operator's request (Pause after this pair). "
                    )
                    self._pause(
                        PAUSE_AFTER_PAIR_REASON_CODE,
                        head + f"Nothing was lost. Press Resume to continue with Run {upcoming}.",
                        "resume",
                    )
                    return
                pending_slots = list(self._state.get("rerecord_slots") or [])
                rerecording = bool(pending_slots)
                index = pending_slots[0] if rerecording else int(self._state["completed_runs"]) + 1
                # the between-Runs headset reading, before this Run starts (no Run is
                # active here). Once per Run attempt; then the boundary checks above run
                # again, so a Stop or pause requested during the reading is honoured.
                health_key = (self._state.get("campaign_id"), index, len(pending_slots))
                if self._headset_health.enabled and self._headset_health_taken_for != health_key:
                    self._headset_health_taken_for = health_key
                    await self._record_headset_health(headset_health_log.PHASE_BETWEEN_RUNS, run_slot=index)
                    continue
                self._headset_health_taken_for = None
                self._state.update(current_run=index, next_action="wait")
                self._persist()
                outcome = await self._executor.execute_run(index, self.status())
                if outcome.get("status") == "completed":
                    run_id = outcome.get("run_id")
                    if rerecording:
                        # A re-recorded slot: the new Run takes the slot's place; the old Run id was
                        # moved to superseded_run_ids when the pair was reopened (kept, never deleted).
                        run_ids = self._state["run_ids"]
                        while len(run_ids) < index:
                            run_ids.append(None)
                        run_ids[index - 1] = run_id
                        self._state["rerecord_slots"] = pending_slots[1:]
                    else:
                        if run_id:
                            self._state["run_ids"].append(run_id)
                        self._state["completed_runs"] = index
                    (self._state.get("aborted_runs") or {}).pop(str(index), None)
                    self._state["current_run"] = None
                    # A completed Run ends a retry streak, except the restarted first Run of an interrupted pair.
                    self._state["auto_retry_streak"] = self._end_retry_streak_for_run(index)
                    self._record_verdict(outcome)
                    self._persist()
                    continue
                self._record_verdict(outcome)
                if outcome.get("run_id"):
                    # A Run that did not complete is superseded, never lost.
                    self._state["superseded_run_ids"].append(outcome["run_id"])
                    # Its slot keeps the Run id and how far its stimulus got, so
                    # the pair-recovery table names it as aborted, not as never
                    # started (Run 6).
                    self._state.setdefault("aborted_runs", {})[str(index)] = {
                        "run_id": outcome["run_id"],
                        "status": str(outcome.get("status") or "aborted"),
                        "conditions_completed": outcome.get("conditions_completed"),
                        "conditions_planned": outcome.get("conditions_planned"),
                        "stimulus_complete": outcome.get("stimulus_complete"),
                        "at": _now(),
                    }
                # Read BEFORE the pause clears it: an operator pause request
                # forbids an automatic retry.
                operator_pause_requested = bool(self._state.get("pause_after_pair_requested"))
                if self._stop_requested.is_set() and self._operator_stop_run:
                    # Stop this Run now: the operator's stop, whatever the outcome text says
                    # (never classified as a failure, never retried; the pair rule runs in _pause).
                    raw = str(outcome.get("reason") or OPERATOR_STOPPED_ABORT_REASON)
                    code = OPERATOR_STOPPED_RUN_REASON_CODE
                    # No Run id: the stop landed before this Run started (nothing was aborted).
                    self._pause_operator_stop(index, aborted=bool(outcome.get("run_id")), raw=raw)
                elif self._stop_requested.is_set() or outcome.get("status") == "aborted":
                    raw = str(outcome.get("reason") or f"Run {index} was aborted.")
                    code = str(outcome.get("reason_code") or "run_aborted")
                    self._pause(
                        code,
                        plain_pause_reason(raw, outcome.get("sd_file")),
                        "resume",
                        raw_reason=raw,
                    )
                else:
                    raw = str(outcome.get("reason") or f"Run {index} did not complete.")
                    code = str(outcome.get("reason_code") or "run_failed")
                    detail = {k: outcome[k] for k in ("run_check", "run_check_reason_code") if outcome.get(k)}
                    self._pause(code, campaign_auto_retry.with_power_cycle_instruction(raw), "resume", detail=detail)
                    await self._failure_restore()
                self._retry_candidate = self._retry_candidate_for(
                    index, code, raw, operator_pause_requested=operator_pause_requested
                )
                return
            # The last Run's own post-scan is boundary scan N + 1: a failed
            # (or not-valid) one still blocks (OF-08) even though every Run
            # has been taken.
            if self._blocked():
                return
            self._state.update(
                state="complete",
                current_run=None,
                pause_reason_code=None,
                human_pause_reason=None,
                pause_raw_reason=None,
                next_action="campaign_complete",
                pause_after_pair_requested=False,
                pause_after_pair_requested_at=None,
            )
            self._persist()
            self._write_attempt_table()
            try:
                # the campaign-end headset reading, before the restore; a
                # cancel during the reading still runs (and waits) the restore.
                await self._record_headset_health(headset_health_log.PHASE_CAMPAIGN_END)
            finally:
                # Blocking ADB restore: off the loop, as in ``end``.
                await self._headset_restore(self._on_complete)
        except asyncio.CancelledError:
            # A cancel that lands during the headset restore (the only await
            # left once the outcome is recorded) must not overwrite a
            # completed campaign or a recorded pause reason.
            if self._state.get("state") not in ("complete", "paused"):
                self._pause("campaign_cancelled", "The campaign task was cancelled.", "resume")
            raise
        except Exception as exc:  # pragma: no cover - defensive
            self._pause(
                "campaign_internal_error",
                f"{type(exc).__name__}: {exc}",
                "restart",
            )
            await self._failure_restore()


def resume_report(status: dict) -> dict:
    """the ``campaign_resume`` block of an Arm press. Never ``resumed`` / ``running``
    without a live loop: a campaign that says ``running`` (or ``stopping``) with no live
    loop task, or that paused because its loop died, is reported not resumed, by name."""

    state = status.get("state")
    if status.get("pause_reason_code") == campaign_auto_retry.LOOP_DIED_REASON_CODE:
        return {
            "resumed": False,
            "reason_code": campaign_auto_retry.LOOP_DIED_REASON_CODE,
            "reason": str(status.get("human_pause_reason") or "The campaign loop stopped."),
            "state": state,
        }
    if state in ("running", "stopping") and not status.get("running"):
        return {
            "resumed": False,
            "reason_code": "campaign_loop_not_running",
            "reason": "The campaign reads as running but no campaign loop is running it.",
            "state": "not_running",
        }
    return {"resumed": True, "state": state}


__all__ = [
    "CampaignExecutor",
    "CampaignOrchestrator",
    "CampaignError",
    "CampaignStateError",
    "CampaignValidationError",
    "MAIN_RUN_COUNT",
    "MAIN_RUN_COUNT_NOT_PLANNED",
    "main_start_planned_count",
    "OPERATOR_STOPPED_ABORT_REASON",
    "OPERATOR_STOPPED_RUN_REASON_CODE",
    "PAUSE_AFTER_PAIR_REASON_CODE",
    "expected_boundary_scans",
    "resume_report",
    "validate_run_count",
]
