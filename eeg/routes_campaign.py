"""One-press campaign HTTP routes.

``POST /api/campaign/start`` is the single press behind the Pre-run page's
Start button. It does not add a new way to collect data; it picks the
existing door for the purpose:

- ``purpose="main"`` (the Main planned Run count: 24 by default, set by
  ``design.main_planned_run_count`` and fixed at the first Main booking; PM pm162) delegates to the existing Main full-auto
  controller (``MainCollectionController``, wired in
  ``eeg.routes_protocols``) so the frozen-slot/attempt-registry authority
  stays the only owner of Main progression.
- ``purpose="hardware_system_test"`` (operator run count, even, 2..24) uses
  :class:`eeg.campaign.CampaignOrchestrator` over the same
  ``start_protocol_use_case`` door a plain Start uses, one Run at a time.

Both go through the pair machine and the boundary schedule the
conductor already owns; a documented OF-08 block or a Stopped/Paused pair
PAUSES the campaign. a paused campaign continues ONLY through the
page's Resume (``POST /api/arm`` while paused, see ``eeg.routes_arm``), which
runs every pre-run check and, when they pass, continues the campaign through
``CampaignRearmHook.continue_after_arm`` (after the existing pair-state
Continue, when the pair needs it). There is no readiness-only
Resume route. ``POST /api/campaign/end`` ends a paused hardware_system_test
campaign (terminal ``ended``; completed Runs kept).

No speed/clock field exists on any campaign payload: campaigns run at real
timing. (Accelerated timing stays a rehearsal/emulator start option, refused
with 409 on hardware in ``eeg.protocol_start_service``.)
"""

from __future__ import annotations

import asyncio
import shutil
import threading
import time
import json
import logging
from pathlib import Path
from typing import Any, Literal, Optional

from fastapi import Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from eeg.contracts.canonical_json import run_trusting_unchanged_files
from eeg.api_models import PairStateContinuePayload, ProtocolStartPayload
from eeg import campaign_auto_retry as car
from eeg import headset_health_log, headset_placement, pair_recovery, stop_progress, tv_mode
from eeg import main_test_mode, pair_rerecord, rearm_signature, run_start_checks
from eeg.page_snapshot import SharedSnapshot, install_mutation_revision, recording_phase
from eeg.pre_run_readiness import VALID_PURPOSES, signature_refusal
from eeg.pre_run_refusal_log import log_pre_run_refusals
from eeg.campaign import (
    MAIN_RUN_COUNT,
    CampaignError,
    CampaignOrchestrator,
    CampaignValidationError,
    main_start_planned_count,
    validate_run_count,
)
from eeg.acquisition.study_state import planned_vs_collected_text
from eeg import run_count as run_count_module
from eeg.contracts.study_state import StudyStateError
from eeg.run_count import (
    MainPlannedCountRefused,
    main_planned_run_count,
    recorded_main_planned_run_count,
    validate_operator_main_planned_run_count,
)
from eeg.acquisition.main_collection import ACTIVE_STATES as MAIN_ACTIVE_STATES
from eeg.acquisition.main_collection import PAUSED_STATES as MAIN_PAUSED_STATES
from eeg.acquisition.main_collection import main_resume_report
from eeg.acquisition.main_collection import ENDED_STATE as MAIN_ENDED_STATE
from eeg.acquisition.main_collection import COMPLETE_STATES as MAIN_COMPLETE_STATES
from eeg.acquisition.main_collection_storage import check_main_run_storage
from eeg.pair_state_machine import PairStateMachineError
from eeg.protocol_execution import boundary_contact, post_scan_not_valid
from eeg.protocol_start_service import (
    RUN_START_STOP_REQUESTED,
    RUN_START_STOPPED_AFTER_PRE_RUN_CHECKS,
    start_protocol_use_case,
    stream_release_in_flight_refusal,
)
from eeg.run_start_purpose import frozen_pre_run_purpose
from eeg.routes_run_page import READINESS_SHARE_S, _record_identity
from eeg.routes_pair_state import run_pair_state_continue
from eeg.routes_pre_run import build_readiness_checks
from eeg.live_data_root import live_data_root_for
from eeg.headset_session import (
    attach_headset_restore,
    headset_gate_in_scope,
    restore_headset,
    wake_and_verify_headset,
)

HYPOTHESIS = "aliasing_nyquist_proof"
logger = logging.getLogger("eeg-vr-emi.campaign")

#: The Main collection's state once all planned Runs are acquired and SD/QC/acceptance is deferred.
MAIN_DEFERRED_STATE = "acquisition_complete_deferred_reconciliation"

# The free-disk check at each technical-validation slot start reads the disk
# through this provider (tests replace it). It is Main's own check
# (``check_main_run_storage``) with Main's own constant: 2 GiB free in total.
CAMPAIGN_RUN_DISK_USAGE_PROVIDER = shutil.disk_usage
TV_RESUME_ACTION = "press Resume"

#: review of B phase 7b: the campaign Start's answer carries what the
#: stale-session release dropped or cleared (``release_stale_pre_run_session``), as
#: evidence; absent when it changed nothing.
RELEASE_FIELD = "pre_run_session_release"


class _MainChoiceNotSaved(Exception):
    """Review C1: the Main planned count choice could not be saved by the Start's launch hook."""

    def __init__(self, cause: BaseException) -> None:
        super().__init__(str(cause))
        self.cause = cause


def _with_release(body, reason):
    if reason is None or not isinstance(body, dict):
        return body
    return {**body, RELEASE_FIELD: reason}


def campaign_run_storage_refusal(data_root_of) -> Optional[dict]:
    """None when the Run's data volume has room; else the failed slot outcome.

    Main's slot-start check, measured on the filesystem holding the Run's data
    root. Fail closed: below the line, an unevaluable check, or any exception
    while checking refuses the slot. The operator frees space and presses
    Re-arm and resume (the campaign's own Continue), the same way Main frees
    space and presses Continue Full Auto.
    """

    try:
        storage = check_main_run_storage(
            data_root_of(), disk_usage_provider=CAMPAIGN_RUN_DISK_USAGE_PROVIDER
        )
    except Exception as exc:  # noqa: BLE001 -- fail closed: an error while checking refuses
        storage = {
            "passed": False,
            "status": "not_evaluable",
            "reason_code": "production_storage_capacity_not_evaluable",
            "human_reason": f"{type(exc).__name__}: {exc}",
        }
    if storage.get("passed") is True:
        return None
    if storage.get("reason_code") == "production_storage_capacity_insufficient":
        reason = (
            "Run storage is insufficient: "
            f"available {storage['available_bytes']} bytes; required "
            f"{storage['total_required_free_bytes']} bytes. Free space without "
            f"deleting evidence, then {TV_RESUME_ACTION}."
        )
        code = "production_storage_capacity_insufficient"
    else:
        reason = (
            "Run storage capacity could not be evaluated, so the Run was not started "
            f"({storage.get('human_reason')}). Check the data volume and free space "
            f"without deleting evidence, then {TV_RESUME_ACTION}."
        )
        code = "production_storage_capacity_not_evaluable"
    return {"status": "failed", "reason_code": code, "reason": reason, "storage_check": storage}


class TvSdFileUnusablePayload(BaseModel):
    """Technical-validation re-record: reason_code / reason may be empty; the server fills them (B2)."""

    model_config = ConfigDict(extra="forbid")
    operator_identity: str = Field(min_length=1, max_length=200)
    run_id: str = Field(min_length=1, max_length=200)
    reason_code: Optional[str] = Field(default=None, max_length=64)
    reason: Optional[str] = Field(default=None, max_length=2000)


class CampaignStartPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")
    purpose: Literal["main", "hardware_system_test"]
    # Required for hardware_system_test (even, 2..24); for main it may be omitted (the
    # planned count is used) or must equal the planned count (PM pm162).
    run_count: Optional[int] = None
    operator_identity: str = Field(default="campaign_operator", min_length=1, max_length=200)
    input_type: Literal["dummy_load", "watermelon_phantom", "synthetic_fixture"] = "watermelon_phantom"
    # P9: the id of the campaign the page last showed (``campaign_id`` from
    # GET /api/campaign/status; null when it showed none). When sent, a Start
    # is refused (409) unless it is still the current campaign's id. Omitted =
    # no check (older clients and internal callers, unchanged).
    campaign_id: Optional[str] = Field(default=None, max_length=200)
    # the operator's answer to "starting a new campaign closes the complete one that
    # still waits for card files". Not a hard gate: with it set, Start proceeds exactly as before.
    confirm_closes_campaign: bool = False


class CampaignEndPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reason: str = Field(default="operator_end", min_length=1, max_length=2000)
    # P9: as on CampaignStartPayload -- when sent, End (terminal) is refused
    # (409, nothing ended) unless it names the paused campaign it would end.
    campaign_id: Optional[str] = Field(default=None, max_length=200)
    # End on a paused Main collection (operator) ending Main
    # needs this explicit confirmation, so a stray POST cannot end it. Ignored for
    # technical validation (its End is unchanged).
    confirm: bool = False
    # D-156 (Option 1, pm302): no typed name. Kept for older clients and IGNORED for Main:
    # the End record's ``ended_by`` is the signer of the latest protocol signature.
    operator_identity: Optional[str] = Field(default=None, max_length=200)
    # D-156: the person pressing End confirmed, in the End dialog that names the protocol
    # signer ("End this Main collection as <signer>?"), that they are that signer. Required
    # to end a Main collection; ignored for technical validation.
    confirmed_in_end_dialog: bool = False
    # D-156: the id of the protocol signature the End dialog named. To end a Main collection it
    # must be the latest signature's id at the moment of ending; ignored for technical validation.
    signature_id: Optional[str] = Field(default=None, max_length=200)


class CampaignRestartPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")
    ack_warning: bool = False
    confirm_closes_campaign: bool = False  # see CampaignStartPayload


class CampaignAbortPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reason: str = Field(default="operator_abort", min_length=1, max_length=2000)
    # P9: as on CampaignStartPayload -- when sent, Stop is refused (409, nothing
    # stopped) unless it names the campaign the Stop would act on.
    campaign_id: Optional[str] = Field(default=None, max_length=200)


class CampaignStopRunPayload(BaseModel):
    """"Stop this Run now". ``campaign_id`` as on :class:`CampaignAbortPayload` (P9)."""

    model_config = ConfigDict(extra="forbid")
    campaign_id: Optional[str] = Field(default=None, max_length=200)


CAMPAIGN_CLOSE_REASON = "campaign_close_needs_confirmation"

#: A campaign Start that would make the session waits for a running headset
#: response check (review; the Arm route's guard, Start wording).
START_HEADSET_CHECK_TEXT = "A headset response check is running -- wait for it to finish, then press Start again."


def campaign_close_warning(campaign_id: str, waiting: int) -> str:
    return (
        f"Campaign {campaign_id} still has {waiting} run(s) waiting for their SD card files. "
        "Starting a new campaign closes it: those files can no longer be attached."
    )


CAMPAIGN_CHANGED_REASON = "campaign_changed_since_page_loaded"
CAMPAIGN_CHANGED_RESTART = (
    "The campaign on the server changed while this Restart was being checked "
    "(it may have been started, ended or changed in another tab or window). Nothing was restarted. "
    "Reload the page and check the campaign status before you press Restart."
)
CAMPAIGN_CHANGED_STOP = (
    "This page was showing a different campaign from the one the server is running now "
    "(it may have been started or changed in another tab or window). Nothing was stopped. "
    "Reload the page and check which campaign and Run are shown before you press Stop."
)
CAMPAIGN_CHANGED_END = (
    "This page was showing a different campaign from the one on the server now "
    "(it may have been started, ended or changed in another tab or window). Nothing was ended. "
    "Reload the page and check which campaign is shown before you press End campaign."
)
CAMPAIGN_CHANGED_START = (
    "This page was showing a different campaign from the one on the server now "
    "(it may have been started, ended or changed in another tab or window). Nothing was started. "
    "Reload the page and check the campaign status before you press Start."
)


def campaign_changed_refusal(payload, current_id: Optional[str], message: str) -> Optional[JSONResponse]:
    """P9: 409 when the page named a campaign that is not ``current_id``, else None.

    Only a request that carries ``campaign_id`` is checked (null names "no
    campaign"); a request without the field is unchanged."""

    if "campaign_id" not in payload.model_fields_set:
        return None
    if (payload.campaign_id or None) == (current_id or None):
        return None
    return JSONResponse(
        status_code=409,
        content={
            "reason_code": CAMPAIGN_CHANGED_REASON,
            "error": message,
            "page_campaign_id": payload.campaign_id,
            "current_campaign_id": current_id,
        },
    )


def _decode(response: JSONResponse) -> dict:
    try:
        return json.loads(bytes(response.body).decode("utf-8"))
    except Exception:  # pragma: no cover - defensive
        return {}


def more_runs_follow(*, run_index: int, run_count: int, completed_runs: int, rerecord_slots) -> bool:
    """Whether another Run follows the one being started (keeps the stream and the headset wake/verify alive).

    During a re-recorded pair the queued slots come first; Runs not yet recorded follow them only
    when the campaign is still short of ``run_count``.
    """

    slots = list(rerecord_slots or [])
    if slots:
        return len(slots) > 1 or int(completed_runs) < int(run_count)
    return int(run_index) < int(run_count)


def _conductor_stopper(state):
    runtime = getattr(getattr(state, "protocol_conductor", None), "runtime", None)
    stopper = getattr(runtime, "stop_eeg_stream", None)
    return stopper if callable(stopper) else None


def stream_hold_for(state) -> car.StreamHold:
    """The application's one ``StreamHold`` (D-163, plan C2), created on first use.

    Shared by the technical-validation campaign, the Main collection and a plain Run
    that aborted, so a held board has one owner and one 2 h timer. Its stopper is
    the conductor runtime's ``stop_eeg_stream`` (``BrainFlowManager.stop``), resolved
    at release time, exactly as a plain Run's end releases."""

    hold = getattr(state, "_eeg_stream_hold", None)
    if not isinstance(hold, car.StreamHold):
        hold = car.StreamHold()
        try:
            setattr(state, "_eeg_stream_hold", hold)
        except Exception:  # pragma: no cover - a state that refuses attributes
            pass

    async def _stop():
        stopper = _conductor_stopper(state)
        if stopper is None:
            return None
        return await stopper()

    hold.configure(stopper=_stop)
    return hold


async def release_held_stream(state, reason: str = "release") -> Optional[dict]:
    """THE one release of a held stream (plan C2: the TV ``release_between_runs`` and
    Main ``release_main_held_stream`` merged). Main's strict semantics for both: on a
    raise or a returned ``{"status": "error"}`` the hold is kept (and shown as
    "release failed, board still held"). None when nothing is held or a start owns
    the board."""

    return await stream_hold_for(state).release(reason)


_PLAIN_HOLD_WATCHERS: set = set()


async def hold_plain_run_after_abort(state, run_id: Optional[str]) -> bool:
    """A plain Run that aborts leaves the board streaming with no owner (1 Dec, 9 h
    until the battery went flat). D-163: the shared hold owns it and its 2 h release
    starts at the abort; an explicit operator Stop releases at once instead (pm343
    Q8). Bound to the Run this start began (``run_id``): a stale
    phase, or a later Run, never marks a hold. Returns True when it held."""

    conductor = state.protocol_conductor
    try:
        final = await conductor.wait_until_stopped()
    except Exception:  # noqa: BLE001 -- nothing to own
        return False
    final = final or {}
    final_run = final.get("run_id")
    if run_id is not None and final_run is not None and str(final_run) != str(run_id):
        return False
    phase = str(final.get("phase") or "")
    if phase != "aborted":
        return False
    hold = stream_hold_for(state)
    hold.mark_held("plain_run")
    if _is_plain_operator_stop(final.get("abort_reason")):
        # pm343 Q8: an explicit operator Stop releases at once (TV, Main or plain Run
        # alike); only an automatic abort gets the 2 h hold. A failed release keeps
        # the hold (shown as "release failed") and falls back to the 2 h release.
        try:
            await hold.release(car.OPERATOR_STOP_RELEASE_REASON)
        except Exception:  # noqa: BLE001 -- recorded by release() as release_error
            pass
        if not hold.held:
            return False
    hold.pause_started()
    return True


def _is_plain_operator_stop(abort_reason) -> bool:
    """True for the plain Stop route's own reason (``operator_stop``, as it calls
    ``ProtocolConductor.stop``), with or without the conductor's
    ``; physical_sd_close_failed:...`` suffix. Every other abort is automatic."""

    primary = str(abort_reason or "").split(";", 1)[0].strip().lower()
    return primary == car.OPERATOR_STOP_RELEASE_REASON


async def start_plain_run_with_hold(state, start) -> object:
    """A plain Start (the HTTP door) under the shared hold (D-163, eeg-review F1).

    ``start_in_flight`` is set for the whole start, as the campaign and collection
    starts do, so neither the 2 h release nor any other release stops the board
    underneath a Run that is starting. A started Run ends the pause episode, and a
    watcher bound to that Run's id holds the board if the Run aborts."""

    hold = stream_hold_for(state)
    # eeg-review F1 (realign): an operator Stop's release (pm343 Q8) runs after Stop
    # returns; wait for it BEFORE owning the board, so it completes (the board is
    # then judged freshly by the start) instead of being skipped or racing the start.
    release_refusal = await stream_release_in_flight_refusal(state)
    if release_refusal is not None:
        return release_refusal
    hold.start_in_flight = True
    try:
        started = await start()
    finally:
        hold.start_in_flight = False
    if not isinstance(started, JSONResponse):
        hold.run_started_recording()
        run_id = started.get("run_id") if isinstance(started, dict) else None
        watcher = asyncio.get_running_loop().create_task(
            hold_plain_run_after_abort(state, run_id), name="plain-run-stream-hold"
        )
        _PLAIN_HOLD_WATCHERS.add(watcher)
        watcher.add_done_callback(_PLAIN_HOLD_WATCHERS.discard)
        hold.track_pending_release(watcher)
    return started


class LiveCampaignExecutor:
    """Runs one Run at a time through the same door a plain Start uses."""

    def __init__(self, state, bfm, ws_mgr, readiness_checks, *, input_type: str, operator_label: str) -> None:
        self.state = state
        self.bfm = bfm
        self.ws_mgr = ws_mgr
        self.readiness_checks = readiness_checks
        self.input_type = input_type
        self.operator_label = operator_label
        # True while a completed Run left the board streaming for the next one.
        self._stream_held = False
        # the reason of a campaign Stop that landed while
        # this hand-off had no conductor task to cancel (the between-Runs wake +
        # verify, or the next start still in flight). Reset per Run.
        self._abort_requested: Optional[str] = None
        # True while ``start_protocol_use_case`` is in flight. From
        # ``state.protocols.start`` (the Run and, on the physical path, its SD
        # session are open) to ``protocol_conductor.start`` the start owns the
        # Run, and it awaits in between (readiness off the loop). A Stop
        # in that window must not reach the conductor: it has no task and no
        # plan for this Run, so its stop would finalise the Run without closing
        # the physical SD session. The Stop is recorded and applied below once
        # the conductor owns the Run -- the order it had when the readiness
        # evaluation still ran on the loop.
        self._start_in_flight = False

    @property
    def stream_hold(self) -> car.StreamHold:
        return stream_hold_for(self.state)

    async def release_between_runs(self, reason: str = "campaign_release") -> Optional[dict]:
        """Release a stream a Run left running (completed with more to follow, or
        aborted: D-163) -- the merged ``release_held_stream``.

        Called by the campaign when it completes, is ended or the operator stops it,
        and by the 2 h timer of a pause. On a release error the hold is kept.
        Returns the stop result, or None when nothing was held.
        """

        self._stream_held = False
        return await release_held_stream(self.state, reason)

    async def eeg_off_after_stream_loss(self) -> None:
        """pm343: EEG Off after the campaign's automatic retry gave up on a stream loss
        (plan A1's one release)."""

        from eeg.app_runtime.state import release_eeg_after_stream_loss

        await release_eeg_after_stream_loss(self.state)

    def hold_stream_for_pause(self, *, sleep=None, clock=None) -> Optional[float]:
        """D-163: the campaign paused; keep the held stream and arm the 2 h release
        (from the start of the pause episode). Returns the due time or None."""

        return self.stream_hold.pause_started(sleep=sleep, clock=clock)

    def stream_hold_status(self) -> dict:
        return self.stream_hold.status()

    def _stopped_before_start(self, run_index: int) -> dict:
        return {
            "status": "aborted",
            "reason_code": "operator_abort",
            "reason": f"The campaign was stopped by the operator before Run {run_index} started.",
        }

    async def execute_run(self, run_index: int, campaign: dict) -> dict:
        # The conductor stamps this campaign id on a boundary block it records
        # during the Run (a plain Run leaves it None, so owns no block).
        self.state.protocols.campaign_id = (campaign or {}).get("campaign_id")
        try:
            return await self._execute_run(run_index, campaign)
        finally:
            self.state.protocols.campaign_id = None

    async def _execute_run(self, run_index: int, campaign: dict) -> dict:
        self._abort_requested = None
        # Free-disk check at slot start (Main's check, Main's constants), before
        # anything is woken or started. Off the loop: it queries the filesystem.
        refused = await asyncio.to_thread(
            campaign_run_storage_refusal, lambda: self.state.protocols.base_dir
        )
        if refused is not None:
            return refused
        run_started_at = time.time() - 5.0
        run_count = int((campaign or {}).get("run_count") or 0)
        payload = ProtocolStartPayload(
            more_runs_follow=more_runs_follow(
                run_index=run_index,
                run_count=run_count,
                completed_runs=int((campaign or {}).get("completed_runs") or 0),
                rerecord_slots=(campaign or {}).get("rerecord_slots") or [],
            ),
            auto_execute=True,
            operator_gated=True,
            use_emulators=bool(getattr(self.bfm, "is_emulator", False)),
            input_type=self.input_type,
            aliasing_run_index=run_index,
            operator_label=self.operator_label,
            # No drill_timing / clock_scale: real timing, always.
        )
        # Between Runs only (the previous Run completed with more to follow): a
        # physical Run ends with the display off by design, so wake the headset
        # and re-verify it (same verify the start uses) BEFORE the next start.
        # Fail closed: the campaign pauses with the headset reason.
        if self._stream_held and headset_gate_in_scope(self.state, (campaign or {}).get("purpose")):
            verdict = await asyncio.to_thread(wake_and_verify_headset, self.state.quest)
            if verdict is not None and not verdict.ready:
                return {
                    "status": "failed",
                    "reason_code": "headset_not_prepared",
                    "reason": f"{verdict.message}. The headset could not be woken and re-verified "
                              f"before Run {run_index}; Connect both devices (Preparation step 2), then press Resume.",
                }
        if self._abort_requested is not None:
            # A Stop landed during the wake + verify: never start the next Run.
            return self._stopped_before_start(run_index)
        self._start_in_flight = True
        self.stream_hold.start_in_flight = True  # nothing releases under a start (F4)
        # review: the Run start's pre-run pass can take ~20-60 s at a late
        # Main Run (digest hashing), all of it inside the start. The door asks this
        # after the pass, before anything reaches the board, so a Stop that landed
        # during the pass stops the Run before it starts instead of after.
        stop_token = RUN_START_STOP_REQUESTED.set(lambda: self._abort_requested)
        try:
            started = await start_protocol_use_case(
                state=self.state,
                bfm=self.bfm,
                ws_mgr=self.ws_mgr,
                hypothesis_name=HYPOTHESIS,
                payload=payload,
            )
        finally:
            RUN_START_STOP_REQUESTED.reset(stop_token)
            self._start_in_flight = False
            self.stream_hold.start_in_flight = False
        if isinstance(started, JSONResponse):
            body = _decode(started)
            if body.get("reason_code") == RUN_START_STOPPED_AFTER_PRE_RUN_CHECKS and self._abort_requested is not None:
                return self._stopped_before_start(run_index)
            failed = {
                "status": "failed",
                "reason_code": str(body.get("reason_code") or "run_start_refused"),
                "reason": str(body.get("message") or body.get("error") or "The Run could not be started."),
            }
            # review: a Run start refused by a pre-run check keeps the check's
            # own name and reason code. ``reason_code`` stays the door's code, so the
            # classifier sees the same code and text as before (pinned in
            # tests/test_b_phase7a_operator_texts.py).
            for key in ("run_check", "run_check_reason_code"):
                if body.get(key):
                    failed[key] = str(body[key])
            return failed
        # The Run now owns the board; a refused start (above) keeps the hold so
        # the campaign's pause still owns the stream the last Run left. D-163: the
        # pause episode (and its 2 h release) ends only here, when a Run records.
        self._stream_held = False
        self.stream_hold.run_started_recording()
        conductor = self.state.protocol_conductor
        if self._abort_requested is not None and conductor.is_running():
            # A Stop landed while this start was still in flight, before there
            # was a task to cancel: stop the Run it just started (the ordinary
            # abort path; the Run is superseded, never lost).
            await conductor.stop(self._abort_requested)
        while conductor.is_running():
            await asyncio.sleep(0.25)
        final = await conductor.wait_until_stopped()
        run_id = started.get("run_id")
        if str((final or {}).get("phase") or conductor.status().get("phase")) == "complete":
            self._stream_held = bool(payload.more_runs_follow)
            if self._stream_held:
                self.stream_hold.mark_held("technical_validation")
            return {"status": "completed", "run_id": run_id}
        # D-163 (pm339 Q8): an aborted Run leaves the board streaming (the conductor
        # keeps the stream on abort); the campaign owns it like any pause.
        self.stream_hold.mark_held("technical_validation")
        outcome = {
            "status": "aborted",
            "run_id": run_id,
            "reason_code": "run_aborted",
            "reason": str((final or {}).get("abort_reason") or "The Run was aborted."),
        }
        # How far the aborted Run's stimulus got (the conductor's own status),
        # so the campaign can name it "aborted after the full stimulus" or
        # "aborted at condition N" instead of "not started" (Run 6).
        for key in ("conditions_completed", "stimulus_complete"):
            if key in (final or {}):
                outcome[key] = final[key]
        if "planned_blocks" in (final or {}):
            outcome["conditions_planned"] = final["planned_blocks"]
        try:
            # The ABORTED attempt's own session record on disk; no other
            # attempt, tree or context is ever consulted.
            from eeg.campaign_attempt_table import aborted_attempt_sd_file

            sd_file = aborted_attempt_sd_file(
                self.state.attempt_registry.data_root, run_index, run_started_at
            )
            if sd_file:
                outcome["sd_file"] = sd_file
        except Exception:
            pass
        return outcome

    def _base_dir(self):
        return self.state.protocols.base_dir

    def boundary_block(self):
        return boundary_contact.active_block(self._base_dir())

    def last_boundary_verdict(self):
        return latest_boundary_verdict(self._base_dir())

    def invalidate_boundary(self, reason: str) -> None:
        boundary_contact.invalidate(self._base_dir(), reason=reason)

    def archive_boundary_block(self, campaign_id, reason: str):
        return boundary_contact.archive_block(self._base_dir(), campaign_id=campaign_id, reason=reason)

    async def _broadcast_pair_state(self) -> None:
        machine = self.state.protocols.pair_state_machine
        await self.ws_mgr.broadcast(
            json.dumps(
                {
                    "type": "pair_state",
                    "pair_state": {
                        "state": machine.state.value,
                        "invalid": machine.invalid,
                        "precheck_attempts": machine.precheck_attempts,
                        "stop_context": machine.stop_context.to_dict() if machine.stop_context else None,
                    },
                }
            )
        )

    def pair_state(self) -> str:
        return self.state.protocols.pair_state_machine.state.value

    async def resume_pair_state(self) -> dict:
        result = await run_pair_state_continue(
            self.state,
            self.bfm,
            PairStateContinuePayload(ack_warning=True, hypothesis_name=HYPOTHESIS),
            self.readiness_checks,
            broadcast=self._broadcast_pair_state,
        )
        if isinstance(result, JSONResponse):
            body = _decode(result)
            raise RuntimeError(str(body.get("reason") or body.get("error") or "pair-state Continue refused"))
        return result

    async def restart_pair_state(self) -> dict:
        try:
            return self.state.protocols.restart_pair_state()
        except PairStateMachineError as exc:
            raise RuntimeError(str(exc)) from exc

    async def abort_current(self, reason: str):
        # Recorded first: between Runs there may be no task for stop to cancel.
        self._abort_requested = str(reason or "operator_abort")
        if self._start_in_flight:
            # The start owns the Run until the conductor does (see __init__):
            # execute_run stops the Run through the conductor once it starts,
            # or the start's own refusal path cleans up.  The campaign's abort
            # awaits the campaign task, so it still returns only after that.
            return {"status": "stop_deferred_until_run_start_returns", "reason": self._abort_requested}
        return await self.state.protocol_conductor.stop(reason)


#: pm363: the last signer the Main status read parsed (one entry), see ``shared_signer_record``.
_SIGNER_CACHE: dict = {}
_SIGNER_LOCK = threading.Lock()
_signer_clock = time.monotonic


def shared_signer_record(state, validation) -> Optional[dict]:
    """The latest protocol signature's ``name`` and ``signature_id`` for the Main STATUS read only
    (End reads the record itself). Shared for ``READINESS_SHARE_S`` while the record's identity
    (``_record_identity``: path, size, mtime) is unchanged, so a new signing shows at once. A record
    with no file identity (missing) is read every time; a failed read raises and nothing is kept.
    Called on worker threads: the lock covers the entry only, never the parse."""

    read = validation.latest_protocol_signature
    identity = _record_identity(state)
    if identity[1] is None:
        return read()
    key = (identity, read)
    now = _signer_clock()
    with _SIGNER_LOCK:
        hit = _SIGNER_CACHE.get("latest")
        if hit is not None and hit[0] == key and now - hit[1] < READINESS_SHARE_S:
            return dict(hit[2])
    latest = read() or {}
    kept = {"name": latest.get("name"), "signature_id": latest.get("signature_id")}
    with _SIGNER_LOCK:
        _SIGNER_CACHE["latest"] = (key, now, kept)
    return dict(kept)


def latest_boundary_verdict(base_dir) -> Optional[dict]:
    """Read-only view of the newest recorded boundary verdict."""

    try:
        return boundary_contact.latest_post_verdict(base_dir)
    except boundary_contact.BoundaryContactStateError:
        return {"passed": False, "error": "boundary_state_unreadable"}


def campaign_blocking_purpose(system_test_status: Optional[dict], main_state: Optional[str]) -> Optional[str]:
    """Purpose of a campaign that is genuinely active right now, else None.

    Unlike ``active_purpose`` this never reports a finished or idle campaign's
    purpose, so read-only guards (the sandbox controls) are not blocked by a
    completed campaign.
    """
    if system_test_status and system_test_status.get("state") not in (None, "idle", "complete", "ended"):
        return "hardware_system_test"
    if main_state not in (None, "idle", "collection_complete", MAIN_ENDED_STATE):
        return "main"
    return None


def controller_fields(controller, *keys: str) -> dict:
    """A few status fields of a campaign controller, through its no-copy ``read_fields``
    (pm403) where it has one, else out of its ``status()``. An absent field is left out."""

    read = getattr(controller, "read_fields", None)
    if callable(read):
        return read(*keys)
    full = controller.status() or {}
    return {key: full[key] for key in keys if key in full}


def carryover_allowed_for_main_state(main_state: Optional[str]) -> bool:
    """a paused technical-validation campaign's software-update carry-over is
    never offered while a Main collection is paused or active (Main stays exactly as
    strict as before: a code change still blocks a Main campaign from resuming)."""

    return main_state not in MAIN_ACTIVE_STATES and main_state not in MAIN_PAUSED_STATES


def restore_at_campaign_end(state) -> dict:
    """the campaign (all Runs) has ended -- disconnect: restore the headset.
    Nothing restores between Runs; this runs once, after the last Run."""
    return restore_headset(getattr(state, "quest", None), "campaign_end")


def restore_at_campaign_end_by_operator(state) -> dict:
    """the operator ended a paused campaign -- restore the headset
    if it is still prepared (a no-op when a stop/failure already restored it)."""
    return restore_headset(getattr(state, "quest", None), "stop")


def restore_at_campaign_failure(state) -> dict:
    """a Run failed or the campaign hit an internal error -- restore (reason "failure")."""
    return restore_headset(getattr(state, "quest", None), "failure")


def main_runtime_refusal(state, controller) -> Optional[str]:
    """a code change still refuses a Main resume. The runtime fingerprint
 the paused Main collection started on must equal the running one
    either unknown fails closed. The carry-over is technical validation only.
    Shared by the Arm-resume hook and the direct collection-controller Continue."""
    from eeg import routes_arm

    try:
        started = (controller.status() if controller is not None else {}).get("runtime_fingerprint")
    except Exception:  # noqa: BLE001 -- unreadable controller: fail closed
        started = None
    try:
        live = routes_arm._known_runtime_fingerprint(state)
    except Exception:  # noqa: BLE001 -- unknown runtime: fail closed
        live = None
    if started and live and started == live:
        return None
    return (
        "The paused Main collection was started on different software "
        f"(started on {started or 'an unrecorded runtime'}, running "
        f"{live or 'an unknown runtime'}). A code change blocks a Main resume: "
        "End this Main collection; the software update is not carried into Main."
    )



#: Campaign states in which a campaign is finished (nothing left to continue).
_FINISHED_CAMPAIGN_STATES = frozenset({None, "idle", "ended", "complete", "collection_complete", "collection_ended"})


#: fix 3 (PM pm385/pm389): the polled campaign status is shared by every client for at most
#: this long (the Run's progress still shows within it).
CAMPAIGN_STATUS_SHARE_S = 0.5
#: The Main controller's history lists, which grow over a sitting and are not drawn by
#: any polled page: read on demand from ``MAIN_STATUS_DETAILS_URL``; the polled status
#: carries their counts (``controller.details_counts``).
MAIN_STATUS_DETAIL_KEYS = ("auto_retries", "pair_restarts", "auto_retry_run_started_at")
MAIN_STATUS_DETAILS_URL = "/api/campaign/main/details"
MAIN_STATUS_DETAILS_SCHEMA = "experiment1_main_status_details.v1"


def summarise_boundary_verdict(verdict):
    """#886: a boundary verdict's short fields only (``passed``, ``status`` and any other
    short text or number), marked ``summary_only``. The campaign page reads only ``passed``
    and ``status``; the whole record (hundreds of KB after a card import) stays in the
    boundary-contact store. ``None`` and non-dicts are returned unchanged."""

    if not isinstance(verdict, dict):
        return verdict
    kept = {
        key: value for key, value in verdict.items()
        if value is None or isinstance(value, (bool, int, float))
        or (isinstance(value, str) and len(value) <= 200)
    }
    kept["summary_only"] = True
    return kept


def slim_main_status(body: dict) -> dict:
    """The polled Main status without the controller's history lists (``MAIN_STATUS_DETAIL_KEYS``),
    which move to ``MAIN_STATUS_DETAILS_URL``, and with the boundary verdict (top level and the
    controller's copy) reduced to its summary (#886). Every other field is unchanged; Start/Stop/End
    replies still carry the whole controller."""

    if isinstance(body, dict) and "last_boundary_verdict" in body:
        body = {**body, "last_boundary_verdict": summarise_boundary_verdict(body["last_boundary_verdict"])}
    controller = body.get("controller") if isinstance(body, dict) else None
    if not isinstance(controller, dict):
        return body
    if "last_boundary_verdict" in controller:
        controller = {**controller, "last_boundary_verdict": summarise_boundary_verdict(controller["last_boundary_verdict"])}
    moved = {key: controller[key] for key in MAIN_STATUS_DETAIL_KEYS if key in controller}
    slim = {key: value for key, value in controller.items() if key not in moved}
    slim["details_counts"] = {
        key: (len(value) if isinstance(value, (list, dict)) else None) for key, value in moved.items()
    }
    return {**body, "controller": slim, "details_url": MAIN_STATUS_DETAILS_URL}


def with_tv_mode_fields(body: dict) -> dict:
    """pm224: ``tv_mode`` on the campaign status body (additive). With TV mode off a
    technical-validation campaign left paused or unfinished on disk stays visible and
    says how to continue it (``tv_mode_continue_message``); End stays available."""

    if not isinstance(body, dict):
        return body
    on = tv_mode.enabled()
    unfinished_tv = (
        body.get("purpose") == "hardware_system_test" and body.get("state") not in _FINISHED_CAMPAIGN_STATES
    )
    return {
        **body,
        "tv_mode": on,
        "tv_mode_continue_message": tv_mode.CONTINUE_MESSAGE if (not on and unfinished_tv) else None,
    }

def with_stop_progress(body: dict, progress: Any) -> dict:
    """``stop_progress`` on a campaign status body (additive): what the Stop of THIS campaign is
    doing, or did last (eeg/stop_progress.py). Absent when this campaign has had no Stop."""

    snapshot = progress.snapshot() if isinstance(progress, stop_progress.StopProgress) else None
    campaign_id = body.get("campaign_id") if isinstance(body, dict) else None
    if not snapshot or not campaign_id or snapshot.get("campaign_id") != str(campaign_id):
        return body
    return {**body, stop_progress.STATUS_FIELD: snapshot}


def register_campaign_routes(app, state, bfm, ws_mgr) -> None:
    readiness_checks = build_readiness_checks(state, bfm)

    def _placement_confirmations(campaign_id: str) -> int:
        """Confirmations bound to ``campaign_id`` on disk; an unreadable newest one counts as none (fail closed)."""

        try:
            return headset_placement.count_for_campaign(
                state.attempt_registry.data_root, headset_placement.LIVE_CAMPAIGN_CONTEXT, campaign_id
            )
        except headset_placement.HeadsetPlacementInvalid:
            return 0
    holder: dict = {"orchestrator": None, "executor": None}

    def _auto_retry_policy():
        """The production retry: the operator's own recovery steps, through the app's own routes.

        ``state.campaign_auto_retry_enabled = False`` (set before the first campaign
        call) leaves every pause for a person, as before this feature."""

        if getattr(state, "campaign_auto_retry_enabled", True) is False:
            return None
        from eeg.campaign_auto_recovery import LiveRecoveryActions, asgi_request
        from eeg.campaign_auto_retry import AutoRetryPolicy

        return AutoRetryPolicy(LiveRecoveryActions(state, bfm, asgi_request(app)))

    def orchestrator() -> CampaignOrchestrator:
        if holder["orchestrator"] is None:
            executor = LiveCampaignExecutor(
                state, bfm, ws_mgr, readiness_checks,
                input_type="watermelon_phantom", operator_label="campaign_operator",
            )
            holder["executor"] = executor
            holder["orchestrator"] = CampaignOrchestrator(
                state.attempt_registry.data_root,
                executor,
                # campaign end disconnects (restores) the headset, once.
                on_complete=lambda: restore_at_campaign_end(state),
                on_failure=lambda: restore_at_campaign_failure(state),
                on_end=lambda: restore_at_campaign_end_by_operator(state),
                # each start / re-arm-and-resume consumes one signed placement confirmation.
                confirmation_count=_placement_confirmations,
                # Automatic in-app retry with backoff. This orchestrator runs technical
                # validation; a Main campaign runs through MainCollectionController, which has
                # its own retry (eeg.routes_protocols main_auto_retry_policy).
                auto_retry=_auto_retry_policy(),
                # headset battery/temperature, read over USB at campaign start
                # before each Run and at campaign end; information only, never during a Run.
                headset_health=lambda phase: headset_health_log.default_capture(
                    getattr(state, "quest", None), phase
                ),
                run_active=lambda: getattr(getattr(state, "protocols", None), "active_run", None) is not None,
                # a re-arm compares the signed content, found by
                # signature id in the stored signature history (current or not).
                signed_content_digest=lambda signature_id: rearm_signature.signature_content_digest(
                    getattr(state, "investigator_validation", None), signature_id
                ),
                # accepting an identical-content re-sign at Re-arm
                # writes one append-only event beside the drift events.
                resign_recorder=lambda *a, **k: state.investigator_validation.record_protocol_signature_rearm_resign(*a, **k),
            )
        return holder["orchestrator"]

    class CampaignRearmHook:
        """what the Arm press (``eeg.routes_arm``) needs to know about a
        paused campaign, and the one way it continues one."""

        def orchestrator(self) -> CampaignOrchestrator:
            return orchestrator()

        def paused_purpose(self) -> Optional[str]:
            """Purpose of a campaign that is paused (so an Arm press is a re-arm), else None.
            A paused Main collection is looked at first: its Resume is never answered as a
            technical-validation campaign's (never refused for TV mode)."""
            controller = main_controller()
            if controller is not None and controller_fields(controller, "state").get("state") in MAIN_PAUSED_STATES:
                return "main"
            if controller_fields(orchestrator(), "state").get("state") == "paused":
                return "hardware_system_test"
            return None

        def ended_refusal(self, purpose: Optional[str]) -> Optional[str]:
            """Plain reason an Arm for ``purpose`` is refused because the Main collection
            was ended (finished; it is never re-armed or restarted), else None."""
            if purpose != "main":
                return None
            controller = main_controller()
            refusal = getattr(controller, "ended_refusal", None) if controller is not None else None
            return refusal() if callable(refusal) else None

        def running_refusal(self) -> Optional[str]:
            """Plain reason ``POST /api/arm/restart`` is refused because a campaign is
            running (a technical-validation campaign, or a Main collection in an active
            state), else None. A paused or ended campaign does not refuse it."""
            if orchestrator().is_running():
                return (
                    "Restart is refused: a campaign is running. Restarting would "
                    "discard the pre-run checks session the running campaign uses. To stop, press \"Pause "
                    "after this pair\" in the campaign panel; once it has paused, Resume "
                    "it, or End the campaign."
                )
            controller = main_controller()
            if controller is not None and controller.status().get("state") in MAIN_ACTIVE_STATES:
                return (
                    "Restart is refused: the Main collection is running. Restarting "
                    "would discard the pre-run checks session the running collection uses. Pause or stop the "
                    "Main collection first."
                )
            return None

        def paused_campaign_id(self) -> Optional[str]:
            """Id of the paused campaign a between-sittings contact check
            (``POST /api/impedance?phase=sitting``) binds to, else None:
            the paused Main collection's own session id (Main may continue across
            a reconnect), or the paused hardware-system-test campaign's id.
            Same order as ``paused_purpose``."""
            controller = main_controller()
            if controller is not None:
                main = controller_fields(controller, "state", "controller_session_id")
                if main.get("state") in MAIN_PAUSED_STATES:
                    session_id = main.get("controller_session_id")
                    return str(session_id) if session_id else None
            status = controller_fields(orchestrator(), "state", "campaign_id")
            if status.get("state") == "paused":
                campaign_id = status.get("campaign_id")
                return str(campaign_id) if campaign_id else None
            return None

        def live_identity(self, purpose: Optional[str] = None) -> dict:
            """What a re-arm would freeze right now, in the keys ``frozen_identity`` uses."""
            from eeg import routes_arm, study_config

            # fix664: the live signature check (the full signing content) once.
            current = routes_arm.live_current_signature(state)
            signed = routes_arm._signed_protocol(state, current)
            try:
                config_fingerprint = study_config.fingerprint()
            except study_config.StudyConfigError:
                config_fingerprint = None
            # headset serial, board firmware and Daisy presence, from the same
            # sources Arm records (no new device query).
            try:
                setup = routes_arm._setup_identity(state, bfm)
            except Exception:  # a failed read must not look like "same hardware"
                setup = {"quest_serial": None, "firmware_version": None}
            try:
                board_id = (bfm.hardware_identity() or {}).get("brainflow_board_id")
                has_daisy = None if board_id is None else int(board_id) == 2
            except Exception:
                has_daisy = None
            return {
                "purpose": purpose,
                "headset_serial": setup.get("quest_serial"),
                "board_firmware_version": setup.get("firmware_version"),
                "board_has_daisy": has_daisy,
                "methodology_digest": signed.get("methodology_digest"),
                "signature_id": signed.get("signature_id"),
                # NI: why no signature is current live (None when one is)
                # read by the Re-arm refusal text only, never frozen at Start.
                "signature_live_reason": None if current.get("current") else current.get("reason"),
                "runtime_fingerprint": routes_arm._known_runtime_fingerprint(state),
                # the runtime the current signature was made on.
                "signed_runtime_fingerprint": routes_arm._signed_runtime_fingerprint(state, current),
                "config_fingerprint": config_fingerprint,
            }

        def refusal(self, purpose: Optional[str], live: Optional[tuple] = None) -> Optional[str]:
            """Plain reason a re-arm may not continue the paused campaign, else None.

            ``purpose`` is the purpose the Arm press asked for. ``live`` (P7b) is a
            ``live_identity`` read already made off the loop, as ``("ok", value)``
            or ``("error", exception)``; it is used exactly where
            ``live_identity`` would have been called (an error is raised there)."""
            paused = self.paused_purpose()
            if paused is None:
                return None
            if purpose != paused:
                return (
                    f"The paused campaign is a {paused.replace('_', ' ')} campaign; "
                    f"Run the pre-run checks for that purpose (not {purpose!r}) to continue it, or End this "
                    "campaign and start a new one."
                )
            if paused == "main":
                # An unreadable store refuses by name (follow-up audit), never raises.
                try:
                    block = boundary_contact.active_block(state.protocols.base_dir)
                except boundary_contact.BoundaryContactStateError:
                    return post_scan_not_valid.BOUNDARY_STATE_UNREADABLE_TEXT
                if post_scan_not_valid.is_not_valid_block(block):
                    return (
                        "A boundary-contact block is still active: "
                        + post_scan_not_valid.block_text(block)
                        + " Resume works once the pair has been set to repeat."
                    )
                if block is not None and car.IN_AUTO_RETRY.get():
                    # D-158 C5: an automatic retry never clears a contact block.
                    return (
                        "A boundary-contact block is still active: an electrode failed the "
                        f"contact check between Runs ({pair_recovery.failed_electrodes_text(block)}). An "
                        f"automatic retry never clears it. {boundary_contact.CONTACT_REMEDY_TEXT}."
                    )
                # D-158 (Option 1, pm302): a contact block does not refuse the operator's
                # Resume; ``_continue_main`` clears it after the Arm and the pair-state
                # Continue (pair superseded first, start-scan gate armed).
                # a code change still refuses a Main resume.
                return _main_runtime_refusal()  # the frozen-slot authority re-checks purpose/config at every slot
            if live is not None:
                kind, value = live
                if kind == "error":
                    raise value
                return orchestrator().rearm_resume_refusal(value)
            return orchestrator().rearm_resume_refusal(self.live_identity(purpose))

        def carryover_runtimes(self, purpose: Optional[str] = "hardware_system_test") -> frozenset:
            """the paused hardware-system-test campaign's runtimes, whose quality-
            limits record and headset response check stay valid for re-arming (and
            re-signing) THAT campaign. Empty for any other purpose, when nothing is
            paused, and whenever a Main collection is paused or active."""
            if purpose != "hardware_system_test":
                return frozenset()
            controller = main_controller()
            main_state = controller_fields(controller, "state").get("state") if controller is not None else None
            if not carryover_allowed_for_main_state(main_state):
                return frozenset()
            return orchestrator().carryover_runtimes()

        def status_fields(self, live: Optional[tuple] = None) -> dict:
            refusal = self.refusal("hardware_system_test", live)
            return {"rearm_resume_available": refusal is None, "rearm_resume_refusal": refusal}

        async def continue_after_arm(self, operator_identity: Optional[str] = None) -> dict:
            """Called by the Arm press after a PASSING full Arm. Never raises:
            the campaign stays paused with the reason when it cannot continue."""
            who = operator_identity or "campaign_operator"
            try:
                if self.paused_purpose() == "main":
                    return await _continue_main(who)
                # the identity the passing Arm ran on; a software update is
                # carried into the campaign's frozen identity (with history).
                try:
                    # fix664: off the loop (it builds the full signing content).
                    live = await asyncio.to_thread(self.live_identity, "hardware_system_test")
                except Exception:  # noqa: BLE001 -- no live identity = nothing carried
                    live = None
                commit = getattr(getattr(state, "backend_boot_identity", None), "boot_source_commit", None)
                # D-158 one Resume (Option 1, pm302), TV the same as Main: the operator's
                # Resume clears an active contact block (the campaign rewinds the pair
                # first) before the campaign resumes; an automatic retry never clears it.
                cleared = await _resume_clears_contact_block(who)
                if cleared.get("resumed") is False:
                    return cleared
                # "resumed" only with a live loop running the campaign.
                report = await orchestrator().resume_and_report(
                    operator_identity=who, live_identity=live, commit=commit,
                )
                if cleared.get("performed"):
                    report = {**report, "contact_block_cleared": cleared}
                return report
            except CampaignError as exc:
                return {"resumed": False, "reason_code": exc.reason_code, "reason": str(exc)}
            except (RuntimeError, ValueError) as exc:
                return {"resumed": False, "reason_code": "campaign_continue_refused", "reason": str(exc)}
            except OSError as exc:  # e.g. ENOSPC saving the state: refused by name
                return {"resumed": False, "reason_code": "campaign_state_not_saved",
                        "reason": f"{type(exc).__name__}: {exc}"}

    def _main_runtime_refusal() -> Optional[str]:
        return main_runtime_refusal(state, main_controller())

    async def _continue_main(who: str) -> dict:
        controller = main_controller()
        # Follow-up audit: an unreadable store refuses by its own code (boundary_state_unreadable).
        try:
            boundary_contact.active_block(state.protocols.base_dir)
        except boundary_contact.BoundaryContactStateError as exc:
            return {"resumed": False, "reason_code": post_scan_not_valid.BOUNDARY_STATE_UNREADABLE,
                    "reason": f"{post_scan_not_valid.BOUNDARY_STATE_UNREADABLE_TEXT} ({exc})"}
        # a cancelled automatic retry never reaches the pair-state Continue.
        refusal = controller.retry_resume_refusal() if hasattr(controller, "retry_resume_refusal") else None
        if refusal is not None:
            from eeg import campaign_auto_retry as _car

            code = (_car.TIME_LIMIT_RESUME_REASON if refusal.startswith(_car.TIME_LIMIT_RESUME_REASON)
                    else "auto_retry_cancelled")
            return {"resumed": False, "reason_code": code, "reason": refusal}
        machine = state.protocols.pair_state_machine
        if machine.state.value in ("stopped", "paused"):
            result = await run_pair_state_continue(
                state, bfm,
                PairStateContinuePayload(ack_warning=True, hypothesis_name=HYPOTHESIS),
                readiness_checks,
                broadcast=_broadcast_main_pair_state,
            )
            if isinstance(result, JSONResponse):
                body = _decode(result)
                return {"resumed": False, "reason_code": "pair_state_resume_refused",
                        "reason": str(body.get("reason") or body.get("error") or "pair-state Continue refused")}
        # D-158 one Resume (Option 1, pm302): AFTER the Arm and the pair-state Continue
        # (the readiness checks) and immediately before the controller starts the repeated
        # Run, the operator's Resume supersedes the failed pair and clears an active
        # contact block (resolved_by resume_start_scan_gate, never a passing scan),
        # discarding both reuse paths so the odd Run's start scan is fresh (C1-C5). A
        # not-valid end-of-Run block was refused before the Arm (its "Repeat the pair").
        cleared = await _resume_clears_contact_block(who)
        if cleared.get("resumed") is False:
            return cleared
        await controller.continue_full_auto(operator_identity=who)
        # give the fresh loop one turn; never "resumed" without a live Main loop.
        await asyncio.sleep(0)
        report = main_resume_report(main_status(), controller)
        if cleared.get("performed"):
            report = {**report, "contact_block_cleared": cleared}
        return report

    async def _resume_clears_contact_block(who: str) -> dict:
        """D-158: the one Resume clears an active contact block (``resume_clears_contact_block``).

        Returns its result, or a ``{"resumed": False, ...}`` refusal (the block stays, nothing
        resumes): the pair cannot be superseded, the store is unreadable, or an automatic retry."""
        try:
            cleared = await asyncio.to_thread(
                pair_recovery.resume_clears_contact_block,
                state,
                from_auto_retry=bool(car.IN_AUTO_RETRY.get()),
                operator_identity=who,
                board_state=_board_state_at_press(),
            )
        except pair_recovery.PairRecoveryError as exc:
            return {"resumed": False, "reason_code": exc.reason_code, "reason": str(exc)}
        except boundary_contact.BoundaryContactStateError as exc:
            return {"resumed": False, "reason_code": post_scan_not_valid.BOUNDARY_STATE_UNREADABLE,
                    "reason": f"{post_scan_not_valid.BOUNDARY_STATE_UNREADABLE_TEXT} ({exc})"}
        if cleared.get("reason_code") == "auto_retry_never_clears_block":
            return {"resumed": False, "reason_code": "boundary_contact_blocked",
                    "reason": "An automatic retry never clears a contact block "
                    f"({pair_recovery.failed_electrodes_text(cleared.get('block'))}). "
                    f"{boundary_contact.CONTACT_REMEDY_TEXT}.",
                    "contact_block_cleared": cleared}
        if cleared.get("reason_code") == pair_recovery.NOT_VALID_KEEPS_REPEAT_REASON_CODE:
            return {"resumed": False, "reason_code": "boundary_contact_blocked",
                    "reason": post_scan_not_valid.block_text(cleared["block"])
                    + " Resume works once the pair has been set to repeat.",
                    "contact_block_cleared": cleared}
        return cleared

    def _board_state_at_press() -> dict:
        """E2 provenance only (as "Repeat the pair"): the board's state at the Resume."""
        recovery = getattr(bfm, "recovery_required", None)
        generation = getattr(bfm, "connection_generation", None)
        return {
            "recovery_required": recovery if isinstance(recovery, bool) else None,
            "connection_generation": generation if isinstance(generation, int) else None,
        }

    state.campaign_rearm = CampaignRearmHook()

    # FR-01: lets the boundary-contact resolve route (eeg.routes_protocols)
    # rewind a hardware_system_test campaign before it clears the block.
    state.campaign_pair_recovery = {
        "applies": lambda block: orchestrator().applies_to_block(block),
        "supersede": lambda block: orchestrator().recover_failed_pair(block),
    }

    async def _broadcast_main_pair_state() -> None:
        if holder["executor"] is None:
            orchestrator()
        await holder["executor"]._broadcast_pair_state()

    @app.exception_handler(boundary_contact.BoundaryContactStateError)
    async def _boundary_state_unreadable(request, exc):
        return JSONResponse(
            status_code=409,
            content={"reason_code": "boundary_state_unreadable", "error": str(exc)},
        )

    def main_controller():
        return getattr(state, "main_collection_controller", None)

    def _campaign_owns_reconnect() -> bool:
        """plan A1 (pm341): while a campaign or collection loop runs or its automatic
        retry is pending, that retry owns the board's reconnect, not the stream-loss
        reconnect."""

        orch = holder.get("orchestrator")
        if orch is not None:
            task = getattr(orch, "_retry_task", None)
            if orch.is_running() or (task is not None and not task.done()):
                return True
        controller = main_controller()
        if controller is not None:
            loop_running = getattr(controller, "loop_running", None)
            retry_active = getattr(controller, "_retry_active", None)
            if (callable(loop_running) and loop_running()) or (callable(retry_active) and retry_active()):
                return True
        return False

    supervisor = getattr(state, "stream_loss_reconnect", None)
    owners = getattr(supervisor, "owned_elsewhere", None)
    if isinstance(owners, list):
        owners.append(_campaign_owns_reconnect)

    def error(exc: CampaignError, status: int = 409) -> JSONResponse:
        code = 400 if isinstance(exc, CampaignValidationError) else status
        return JSONResponse(status_code=code, content={"reason_code": exc.reason_code, "error": str(exc)})

    def main_pair_recovery() -> dict:
        try:
            return pair_recovery.main_pair_recovery_state(
                state.protocols.base_dir, state.attempt_registry
            )
        except boundary_contact.BoundaryContactStateError:
            raise
        except Exception as exc:  # noqa: BLE001 - the status read must never 500
            return {
                "schema_version": pair_recovery.PAIR_RECOVERY_SCHEMA,
                "purpose": "main",
                "offered": False,
                "phase": "unreadable",
                "reason_code": "pair_recovery_state_unreadable",
                "reason": f"{type(exc).__name__}: {exc}",
                "affected_attempts": [],
                "action": None,
            }

    def main_study_state():
        """The study-state authority of the Main root in use (the attempt registry's own,
        so Main test mode reads its test root), else the app's."""

        registry = getattr(state, "attempt_registry", None)
        return getattr(registry, "study_state", None) or getattr(state, "experiment1_study_state", None)

    def main_planned(raw: dict) -> int:
        """The Main planned Run count for display (PM pm162): recorded once booked, configured
        before; else the controller's last synced count; else the default (24)."""

        try:
            return int(main_planned_run_count(main_study_state()))
        except Exception:  # noqa: BLE001 -- a status read never fails on it
            value = raw.get("planned_run_count")
            return int(value) if isinstance(value, int) and not isinstance(value, bool) else MAIN_RUN_COUNT

    def main_set_aside_slots() -> list:
        """Read only: ``provisional_acquisition_projection()["set_aside_slots"]`` (both Runs of every
        set-aside pair, ascending); an unreadable store shows none."""

        try:
            registry = getattr(state, "attempt_registry", None)
            return [int(n) for n in registry.provisional_acquisition_projection().get("set_aside_slots") or []]
        except Exception:  # noqa: BLE001 - a status read never fails on it
            return []

    def main_rerecord_current(slot, planned: int) -> Optional[dict]:
        """Display only: when the Run now under way is a re-record (its slot's pair already has a
        superseded generation, ``AttemptRegistry.main_slot_is_rerecord``), the words for it; else None."""

        if not slot:
            return None
        try:
            registry = getattr(state, "attempt_registry", None)
            if not registry.main_slot_is_rerecord(int(slot)):
                return None
        except Exception:  # noqa: BLE001 - a status read never fails on it
            return None
        first = (int(slot) + 1) // 2 * 2 - 1
        return {
            "slot": int(slot), "pair_first": first, "pair_last": first + 1,
            "label": f"Re-recording Run {int(slot)} (pair {first}\u2013{first + 1}) \u00b7 campaign of {planned}",
        }

    def main_rerecord_offer(raw: dict) -> dict:
        """T-451: while the Main collection waits for its cards after the last planned Run
        (``MAIN_DEFERRED_STATE``), the pairs set aside since (failed QC after the import,
        card unusable, repeat-the-pair) are offered to be recorded again through the same
        Start. ``rerecord_slots`` (both Runs of every set-aside pair, ascending: odd Run
        first) uses the technical-validation campaign's field name. Read only; an
        unreadable store offers nothing (fail closed)."""

        offer = {"rerecord_slots": [], "rerecord_offered": False, "rerecord_refusal": None}
        if raw.get("state") != MAIN_DEFERRED_STATE:
            # Display only: while the collection is paused, the pairs set aside so far (the registry
            # projection's own list) so the page names them; nothing here decides anything.
            return {**offer, "set_aside_slots": main_set_aside_slots() if raw.get("state") in MAIN_PAUSED_STATES else []}
        registry = getattr(state, "attempt_registry", None)
        try:
            projection = registry.provisional_acquisition_projection()
            slots = [int(n) for n in projection.get("set_aside_slots") or []]
            cursor = projection.get("acquisition_cursor_slot")
            started = pair_rerecord.AnalysisStartGuard(
                Path(registry.provenance.root) / "main" / pair_rerecord.ANALYSIS_STARTED_FILENAME
            ).started()
        except Exception:  # noqa: BLE001 - a status read never fails on it; nothing is offered
            return {**offer, "rerecord_refusal": "main_rerecord_state_unreadable"}
        if not slots and cursor is not None:
            # Review B1: a slot stopped counting as acquired without its pair being set aside
            # (an operator REJECTED decision, or qc.json written before the pair state, which the
            # next allocation reconciles). Nothing is offered as a re-record, nothing is refused
            # here: the Start behaves as before T-451 (the controller records the cursor slot).
            return {**offer, "main_acquisition_cursor_slot": int(cursor)}
        refusal = None
        if not slots:
            refusal = "main_nothing_to_record_again"
        elif started:
            refusal = "analysis_started"
        elif main_controller() is not None and main_controller().loop_running():
            refusal = "main_run_in_progress"
        return {"rerecord_slots": slots, "rerecord_offered": refusal is None, "rerecord_refusal": refusal,
                "set_aside_slots": slots}

    def main_rerecord_start_refusal() -> Optional[JSONResponse]:
        """T-451: a Main Start while the collection waits for its cards records the set-aside
        pairs again, and only then. Refused (fail closed) when nothing is set aside, after the
        analysis has started, or while a Run is collecting. Any other state: None (unchanged)."""

        controller = main_controller()
        if controller is None:
            return None
        raw = controller.status()
        if raw.get("state") != MAIN_DEFERRED_STATE:
            return None
        offer = main_rerecord_offer(raw)
        if offer["rerecord_offered"] or (
            offer["rerecord_refusal"] is None and offer.get("main_acquisition_cursor_slot") is not None
        ):
            return None
        texts = {
            "main_nothing_to_record_again": (
                "Every planned Main Run is recorded and no pair has been set aside, so there is "
                "nothing to record again. Nothing was started."
            ),
            "analysis_started": (
                "The statistical analysis has already started, so no pair can be recorded again. "
                "Nothing was started."
            ),
            "main_run_in_progress": "A Main Run is being recorded now. Nothing was started.",
            "main_rerecord_state_unreadable": (
                "The set-aside pairs could not be read from the store, so nothing was started."
            ),
        }
        code = offer["rerecord_refusal"] or "main_rerecord_state_unreadable"
        return JSONResponse(status_code=409, content={"reason_code": code, "error": texts.get(code, texts["main_rerecord_state_unreadable"])})

    def main_start_count(run_count) -> tuple[int, Optional[int]]:
        """T-452: the Main Start's planned count, and the operator's choice to save (or None).

        Before the first Main booking an operator count is an even number from 8 to 24 (2 to 8 in
        Main test mode, pm348/pm349; ``validate_operator_main_planned_run_count``) and is saved right before the Start;
        with the count left out the planned count (an earlier choice, else the config fallback
        default, else 24) is used, and it too must be in that range. After the booking the
        recorded count is the only one accepted (unchanged), and PM pm247: it too must be in
        that range (a booked record below the minimum is old or hand-made; it is read, never started on)."""

        study = main_study_state()
        try:
            booked = recorded_main_planned_run_count(study) is not None
        except Exception as exc:  # noqa: BLE001 -- a plain refusal, never a 500
            raise CampaignValidationError(
                f"The Main planned Run count cannot be read ({exc}).",
                reason_code=run_count_module.MAIN_PLANNED_RUN_COUNT_RECORD_INVALID,
            ) from exc
        try:
            if not booked and run_count is not None:
                return validate_operator_main_planned_run_count(run_count), int(run_count)
            count = validate_run_count("main", run_count, main_planned=main_start_planned_count(study))
            validate_operator_main_planned_run_count(count)  # pm247: before AND after the booking
            return count, None
        except MainPlannedCountRefused as exc:
            raise CampaignValidationError(str(exc), reason_code=exc.code) from exc

    def main_count_selector() -> dict:
        """T-452: the Campaign page's Main planned-count selector (open before the first booking)."""

        try:
            selectable = recorded_main_planned_run_count(main_study_state()) is None
        except Exception:  # noqa: BLE001 -- a status read never fails on it; locked (fail closed)
            selectable = False
        return {
            "planned_run_count_selectable": bool(selectable),
            "planned_run_count_min": run_count_module.main_planned_minimum_runs(),
            "planned_run_count_max": run_count_module.main_planned_maximum_runs(),
        }

    _UNSET = object()

    def main_status(raw: Optional[dict] = None, rearm=_UNSET) -> dict:
        """The Main campaign status. ``raw`` (the controller's status) and ``rearm``
        (``(available, refusal)`` while paused) may be read on the loop by the caller,
        so the file reads below can run on a worker thread (B1a,
        ``main_status_off_loop``)."""
        controller = main_controller()
        if raw is None:
            raw = controller.status() if controller is not None else {}
        planned = main_planned(raw)
        slot = raw.get("current_formal_slot")
        done = int(raw.get("accepted_count") or 0)
        acquired = int(raw.get("provisional_acquired_count") or 0)
        shown = int(slot) if slot else min(max(done, acquired) + 1, planned)
        rerecord_current = main_rerecord_current(slot, planned)
        base = state.protocols.base_dir
        human_pause_reason = raw.get("human_pause_reason")
        next_action = raw.get("next_action")
        active_block = boundary_contact.active_block(base)
        if raw.get("state") == MAIN_DEFERRED_STATE and post_scan_not_valid.is_not_valid_block(active_block):
            # all planned Runs are acquired and reconciliation is
            # deferred, but the last Run's end-of-Run contact check was not valid: say
            # so, and name its action first. Read from the store on every status read.
            human_pause_reason = post_scan_not_valid.block_text(active_block)
            next_action = "resolve_boundary_contact_scan_then_resume"
        body = {
            "purpose": "main",
            # P9: the Main collection's own session id is its campaign id (the
            # page sends it back with Stop / Start; see campaign_changed_refusal).
            "campaign_id": raw.get("controller_session_id"),
            "run_count": planned,
            "expected_boundary_scans": planned + 1,
            # PM pm162: the planned and accepted counts (same names on every Main payload).
            "planned_run_count": planned,
            **main_count_selector(),
            "accepted_run_count": done,
            "planned_vs_collected": planned_vs_collected_text(planned, done),
            "state": raw.get("state"),
            "completed_runs": max(done, acquired),
            "accepted_runs": done,
            # End on a paused Main collection: the End record (None until ended).
            "collection_ended": raw.get("collection_ended"),
            # E1/S4: set when the collection ended but its End log could not be written.
            "collection_end_log_error": raw.get("collection_end_log_error"),
            "current_run": slot,
            "run_label": rerecord_current["label"] if rerecord_current else f"Run {shown} of {planned}",
            "rerecord_current": rerecord_current,
            "pause_reason_code": raw.get("pause_reason_code"),
            "human_pause_reason": human_pause_reason,
            "pause_after_pair_requested": bool(raw.get("pause_after_pair_requested")),
            "pause_after_pair_requested_at": raw.get("pause_after_pair_requested_at"),
            "pause_after_pair_after_run": raw.get("pause_after_pair_after_run"),
            "next_action": next_action,
            # Review: the waiting automatic retry (None when none is pending); the UI's
            # Cancel automatic retry posts /api/campaign/auto-retry/cancel.
            "auto_retry_pending": raw.get("auto_retry_pending"),
            "auto_retry_cancel_available": bool(raw.get("auto_retry_pending")),
            "last_boundary_verdict": latest_boundary_verdict(base),
            "boundary_block": active_block,
            # FR-01: the single pair-repeat action ("Fresh contact scan and repeat the
            # pair"; "Repeat the pair" for a not-valid end-of-Run contact check).
            "pair_recovery": main_pair_recovery(),
            # T-451: set-aside pairs offered to be recorded again after the last planned Run.
            **main_rerecord_offer(raw),
            # D-156/D-157 (Option 1, pm302): who End would record, and whether this is a test.
            **main_end_fields(controller),
            "controller": raw,
            **(
                (
                    {"rearm_resume_available": (r := state.campaign_rearm.refusal("main")) is None,
                     "rearm_resume_refusal": r}
                    if rearm is _UNSET
                    else {"rearm_resume_available": rearm is None, "rearm_resume_refusal": rearm}
                )
                if raw.get("state") in MAIN_PAUSED_STATES else {}
            ),
        }
        return with_stop_progress(body, getattr(bfm, "stop_progress", None))

    async def main_status_off_loop() -> dict:
        """B1a (server.md): the controller and the re-arm state are read on the loop
        that owns them; the store reads (boundary block and verdict, pair recovery,
        the signature record, the re-record offer) run on a worker thread."""
        controller = main_controller()
        raw = controller.status() if controller is not None else {}
        rearm = state.campaign_rearm.refusal("main") if raw.get("state") in MAIN_PAUSED_STATES else None
        return await asyncio.to_thread(run_trusting_unchanged_files, main_status, raw, rearm)

    def end_signer(*, shared: bool = False) -> tuple[Optional[dict], Optional[tuple[str, str]]]:
        """D-156: the signer of the latest protocol signature, as ``({name, signature_id}, None)``,
        or ``(None, (reason_code, text))``. A stale (no longer current) signature still gives its
        name; an unreadable store or no signature refuses by name, never a default.
        ``shared`` is the status display only (``shared_signer_record``); End reads fresh."""
        validation = getattr(state, "investigator_validation", None)
        try:
            if validation is None:
                latest = None
            elif shared:
                latest = shared_signer_record(state, validation)
            else:
                latest = validation.latest_protocol_signature()
        except Exception as exc:  # noqa: BLE001 -- refused by name, never a default
            return None, ("end_signer_unreadable",
                          f"The protocol signature record cannot be read ({type(exc).__name__}: {exc}), so End "
                          "cannot record who ended the collection. Nothing was ended.")
        name = str((latest or {}).get("name") or "").strip()
        if not name:
            return None, ("end_signer_missing",
                          "No protocol signature is recorded, so End cannot record who ended the collection. "
                          "Sign the protocol (Preparation), then press End. Nothing was ended.")
        return {"name": name, "signature_id": latest.get("signature_id")}, None

    def main_test_mode_active(controller) -> bool:
        """D-157: this server is in Main test mode AND the collection's data folder is a test
        root's (both, so a real collection is never treated as a test)."""
        data_root = getattr(controller, "data_root", None)
        return bool(main_test_mode.current().enabled and main_test_mode.data_says_test_mode(data_root))

    def main_end_fields(controller) -> dict:
        signer, refusal = end_signer(shared=True)
        return {
            "end_signer": signer,
            "end_signer_refusal": refusal[1] if refusal else None,
            "main_test_mode": main_test_mode_active(controller),
        }

    def system_test_status(live: Optional[tuple] = None) -> dict:
        snapshot = orchestrator().status()
        snapshot["boundary_block"] = boundary_contact.active_block(state.protocols.base_dir)
        snapshot["pair_recovery"] = orchestrator().pair_recovery_state()
        if snapshot.get("state") == "paused":
            snapshot.update(state.campaign_rearm.status_fields(live))
        return with_stop_progress(snapshot, getattr(bfm, "stop_progress", None))

    def active_purpose() -> Optional[str]:
        sysstate = controller_fields(holder["orchestrator"], "state", "purpose") if holder["orchestrator"] else None
        if sysstate and sysstate.get("state") not in (None, "idle", "complete", "ended"):
            return "hardware_system_test"
        controller = main_controller()
        if controller is not None and controller_fields(controller, "state").get("state") not in (None, "idle", "collection_complete", MAIN_ENDED_STATE):
            return "main"
        return sysstate.get("purpose") if sysstate else None

    # Read-only hook: the sandbox controls stay inert while a campaign is active.
    def _blocking_purpose() -> Optional[str]:
        controller = main_controller()
        return campaign_blocking_purpose(
            controller_fields(holder["orchestrator"], "state") if holder["orchestrator"] else None,
            controller_fields(controller, "state").get("state") if controller is not None else None,
        )

    state.campaign_active_purpose = _blocking_purpose

    def _run_live() -> bool:
        """a campaign task or the Main loop is actually running (not merely paused)."""
        if holder["orchestrator"] is not None and controller_fields(holder["orchestrator"], "running").get("running"):
            return True
        controller = main_controller()
        task = getattr(controller, "_task", None) if controller is not None else None
        return task is not None and not task.done()

    state.campaign_run_live = _run_live

    def _current_campaign_id(purpose: Optional[str]) -> Optional[str]:
        """P9: the id of the campaign a Start/Stop for ``purpose`` would act on."""
        if purpose == "main":
            controller = main_controller()
            raw = controller.status() if controller is not None else {}
            session_id = raw.get("controller_session_id")
            return str(session_id) if session_id else None
        campaign_id = orchestrator().status().get("campaign_id")
        return str(campaign_id) if campaign_id else None

    async def build_campaign_status(asked: Optional[str]):
        chosen = asked or active_purpose() or "hardware_system_test"
        # (re)parse the boundary schedule, if it changed, on a worker
        # thread; the status reads below then hit boundary_contact's cache.
        # Only this file-backed, lock-protected read moves off the loop: the
        # orchestrator/controller status reads stay on the loop thread that
        # owns their state.
        await asyncio.to_thread(boundary_contact.warm_cache, state.protocols.base_dir)
        if chosen == "main":
            # fix 3: the rarely changing history lists are behind
            # GET /api/campaign/main/details, not in every poll.
            return 200, with_tv_mode_fields(slim_main_status(await main_status_off_loop()))
        live = None
        if controller_fields(orchestrator(), "state").get("state") == "paused":
            # P7b: while a campaign is paused every poll asked for the
            # re-arm identity on the loop (the signature record parsed twice,
            # the study configuration hashed). That read alone runs on a worker
            # thread; the orchestrator's own state is still read here, on the
            # loop. Its error, if any, is raised only where it was before.
            try:
                live = ("ok", await asyncio.to_thread(
                    state.campaign_rearm.live_identity, "hardware_system_test"))
            except Exception as exc:  # noqa: BLE001 -- raised where it was used before
                live = ("error", exc)
        return 200, with_tv_mode_fields(system_test_status(live))

    install_mutation_revision(app)
    # fix 3 (PM pm385/pm389): every client's poll shares one answer, built off the
    # loop and encoded on a worker thread, at most once per CAMPAIGN_STATUS_SHARE_S.
    # Not held while a Run records: the Run's own progress is what this page shows.
    # Display only: Start, Stop, End, Continue and re-arm read the controller themselves.
    campaign_status_display = SharedSnapshot(
        "campaign-status",
        build_campaign_status,
        key=lambda asked: (asked, tv_mode.enabled()),
        share_s=CAMPAIGN_STATUS_SHARE_S,
        hold_while_recording=False,
        # Never held; read only so the header can say whether anything records (the page
        # clears its held line from a fresh "recording=none", F5).
        recording=lambda: recording_phase(state),
        # Only the known purposes are kept; any other value is answered fresh (F6).
        variants=(None, *VALID_PURPOSES),
    )

    @app.get("/api/campaign/status")
    async def campaign_status(request: Request, purpose: Optional[str] = None):
        # No purpose asked: the active one is resolved inside the shared build
        # (it reads both controllers' status), not once per poll.
        return await campaign_status_display.respond(request, purpose or None)

    async def build_main_details(_variant):
        controller = main_controller()
        raw = controller.status() if controller is not None else {}
        return 200, {
            "schema_version": MAIN_STATUS_DETAILS_SCHEMA,
            "purpose": "main",
            "campaign_id": raw.get("controller_session_id"),
            "controller": {key: raw.get(key) for key in MAIN_STATUS_DETAIL_KEYS if key in raw},
        }

    main_details_display = SharedSnapshot(
        "campaign-main-details",
        build_main_details,
        recording=lambda: recording_phase(state),
        share_s=CAMPAIGN_STATUS_SHARE_S,
    )

    @app.get(MAIN_STATUS_DETAILS_URL)
    async def campaign_main_details(request: Request):
        """fix 3: the Main controller's history lists (automatic retries, pair restarts,
        retry start times), read on demand. The polled status carries their counts."""

        return await main_details_display.respond(request)

    @app.get("/api/campaign/attempts")
    async def campaign_attempts():
        """Read-only: every attempt on disk (Main and technical validation)."""

        from eeg import campaign_attempt_table

        rows = campaign_attempt_table.build_rows(state.attempt_registry.data_root)
        return {
            "columns": list(campaign_attempt_table.COLUMNS),
            "rows": rows,
            "rule_counts": campaign_attempt_table.rule_counts(rows),
        }

    def _close_snapshot(orch) -> tuple:
        """the (campaign id, state) the card-file count is taken. Read on the loop."""

        status = orch.status()
        campaign_id = status.get("campaign_id")
        return (str(campaign_id) if campaign_id else None, status.get("state"))

    def _waiting_count(snapshot, states) -> int:
        """on a worker thread (read-only) Runs of the snapshot's campaign still waiting for card files
        or 0 when the campaign is not in one of ``states``. Start counts only ``complete`` (a paused Start
        is refused by the orchestrator); Restart also ``paused``, because ``restart`` supersedes a paused
        campaign's Runs and discards its resume path. Ended/idle never count."""

        from eeg import tv_rerecord

        campaign_id, campaign_state = snapshot
        if campaign_state not in states or not campaign_id:
            return 0
        return tv_rerecord.waiting_for_card_count(state.attempt_registry, campaign_id, live_data_root_for(state))

    def _close_warning(orch, snapshot, waiting: int, changed_message: str) -> Optional[JSONResponse]:
        """synchronous (no suspension point) a 409 that changes nothing when the campaign is no longer
        the one counted (it changed while the count ran on the worker thread), the close warning when the
        counted campaign still has Runs waiting for card files, else ``None``."""

        if _close_snapshot(orch) != snapshot:
            return JSONResponse(status_code=409, content={
                "reason_code": CAMPAIGN_CHANGED_REASON, "error": changed_message,
                "counted_campaign_id": snapshot[0], "current_campaign_id": _close_snapshot(orch)[0],
            })
        if waiting <= 0:
            return None
        campaign_id = str(snapshot[0])
        text = campaign_close_warning(campaign_id, waiting)
        return JSONResponse(status_code=409, content={
            "reason_code": CAMPAIGN_CLOSE_REASON, "error": text, "warning": text,
            "campaign_id": campaign_id, "waiting_count": waiting, "needs_confirmation": True,
        })

    @app.post("/api/campaign/start")
    @log_pre_run_refusals("Start", "POST /api/campaign/start")
    async def campaign_start(payload: CampaignStartPayload):
        # pm224: TV mode off -- a technical-validation campaign is not started; refused
        # before anything (no session, no campaign state) is made.
        if payload.purpose == "hardware_system_test" and (tv_refused := tv_mode.refusal()) is not None:
            return tv_refused
        main_choice = None  # T-452: the operator's Main planned count, saved right before the Start
        try:
            if payload.purpose == "main":
                count, main_choice = main_start_count(payload.run_count)
            else:
                count = validate_run_count(payload.purpose, payload.run_count)
        except CampaignError as exc:
            return error(exc)
        # gate: refuse before any campaign state is created.
        # P9: a page showing another campaign is refused before anything else.
        # Technical validation: there is no suspension point between this check
        # and ``orch.start`` replacing the campaign state -- ``orch.start`` awaits
        # only ``_reset_stale_pair_state``, which does not suspend today because
        # ``LiveCampaignExecutor.restart_pair_state`` has no await (asserted in
        # tests/test_p9_campaign_stale_page.py). Main's ``controller.start`` may
        # suspend before it mints its session id; Main is not authorised and
        # its id changes only on a fresh Start.
        # the live signature check builds the full signing content, so it
        # runs on a worker thread FIRST; its answer is returned after the stale-page
        # check, in the same order as before, and the stale check stays atomic
        # with ``orch.start`` (no await between them, as described above).
        # the card-file count is read on the same worker thread, for the campaign
        # snapshotted here; after the thread, the synchronous ``_close_warning`` refuses
        # if the campaign is no longer that snapshot (pinned in
        # tests/test_start_warns_campaign_closes.py).
        close_snapshot = None
        if payload.purpose != "main" and not payload.confirm_closes_campaign:
            close_snapshot = _close_snapshot(orchestrator())

        # review: the cheap refusals come before the Start can make (freeze)
        # the session. A stale page and a Main Start with no controller are refused
        # here, on the loop; the stale check is repeated below, atomic with
        # ``orch.start`` as before. The close warning is decided on the worker thread
        # before the session is made. What is still refused only after the session
        # is made (``orch.start``'s own refusals; the signature-identity read) leaves
        # a frozen session the next Start reuses (status file, open item).
        page_refusal = campaign_changed_refusal(payload, _current_campaign_id(payload.purpose), CAMPAIGN_CHANGED_START)
        if page_refusal is not None:
            return page_refusal
        if payload.purpose == "main" and main_controller() is None:
            return JSONResponse(status_code=409, content={"reason_code": "collection_controller_unavailable"})
        if payload.purpose == "main" and (rerecord_refused := main_rerecord_start_refusal()) is not None:
            return rerecord_refused

        def _start_reads():
            block = signature_refusal(state, payload.purpose, "POST /api/campaign/start")
            if block is not None:
                return block, ("ok", None), 0
            waiting = 0
            if payload.purpose != "main" and close_snapshot is not None:
                waiting = _waiting_count(close_snapshot, ("complete",))
            if waiting <= 0:
                # Run-check redesign B, phase 5: no operator Arm step. With no frozen
                # session the Start runs the pre-run checks (the Arm attempt) itself.
                # not when the close warning refuses this Start anyway (waiting > 0:
                # the warning, or the campaign-changed 409, is returned below).
                session_block = run_start_checks.ensure_pre_run_session(state, bfm, payload.purpose)
                if session_block is not None:
                    if release_note["reason"] is not None:  # review: evidence, additive
                        session_block = {**session_block, RELEASE_FIELD: release_note["reason"]}
                    return JSONResponse(status_code=409, content=session_block), ("ok", None), 0
            if payload.purpose == "main":
                return None, ("ok", None), 0
            # what a later re-arm must find unchanged, read here (off the loop)
            # rather than just before ``orch.start``; an error is raised there.
            try:
                return None, ("ok", state.campaign_rearm.live_identity(payload.purpose)), waiting
            except Exception as exc:  # noqa: BLE001 -- raised where it was used before
                return None, ("error", exc), waiting

        # Phase 5 + review: every Start of a session purpose takes the Arm
        # lock (non-blocking), and decides UNDER it whether it makes the session.
        # Deciding on the loop without the lock let a Restart or a Resume's
        # ``clear_for_restart`` land before the worker's re-read, which then ran
        # ``attempt_arm`` and ``budget.reset`` without the lock.
        arm_lock = (
            getattr(state, "arm_lock", None) if payload.purpose in run_start_checks.SESSION_PURPOSES else None
        )
        release_note = {"reason": None}
        if arm_lock is not None and not arm_lock.acquire(blocking=False):
            busy = JSONResponse(status_code=409, content={
                "reason_code": "pre_run_checks_in_progress",
                "error": "The pre-run checks are already running -- wait for them to finish.",
            })
            busy.not_a_pre_run_refusal = True  # nothing ran, nothing failed; see pre_run_refusal_log
            return busy
        try:
            if arm_lock is not None:
                # Phase 7 step (b): no "Un-arm and reset" any more. With nothing paused
                # or running, a frozen session made for another purpose, configuration
                # or signature is dropped here, and this Start makes a fresh one below.
                release_note["reason"] = await asyncio.to_thread(
                    run_start_checks.release_stale_pre_run_session, state, payload.purpose
                )
            if run_start_checks.needs_pre_run_session(state, payload.purpose):
                # the Arm route's own guards, before the Start's Arm attempt.
                from eeg import routes_arm

                refused = await routes_arm.arm_preamble_refusal(
                    state, payload.purpose, withdraw_reason="operator_campaign_start",
                    headset_check_text=START_HEADSET_CHECK_TEXT,
                )
                if refused is not None:
                    return refused
                # As POST /api/arm does before its worker thread.
                _bind = getattr(bfm, "bind_running_loop", None)
                if callable(_bind):
                    _bind()
            signature_block, frozen_read, waiting = await asyncio.to_thread(_start_reads)
        finally:
            if arm_lock is not None:
                arm_lock.release()
        stale = campaign_changed_refusal(payload, _current_campaign_id(payload.purpose), CAMPAIGN_CHANGED_START)
        if stale is not None:
            return stale
        if signature_block is not None:
            return signature_block
        if payload.purpose == "main":
            controller = main_controller()
            if controller is None:
                return JSONResponse(status_code=409, content={"reason_code": "collection_controller_unavailable"})
            # T-451: read again after the worker thread (the cards may have changed meanwhile).
            if (rerecord_refused := main_rerecord_start_refusal()) is not None:
                return rerecord_refused
            start_kwargs = {}
            if main_choice is not None:
                # T-452: before the first booking (the booking records it; locked afterwards).
                # Review C1: saved by the controller only once this Start will launch (after its
                # own refusals: running, paused, ended, gate), so a refused Start leaves the
                # saved choice unchanged.
                def save_choice() -> None:
                    try:
                        main_study_state().select_main_planned_run_count(
                            main_choice, operator_identity=payload.operator_identity
                        )
                    except (StudyStateError, MainPlannedCountRefused, OSError) as exc:
                        raise _MainChoiceNotSaved(exc) from exc

                start_kwargs["before_launch"] = save_choice
            try:
                await controller.start(
                    mode="full_auto", operator_identity=payload.operator_identity, **start_kwargs
                )
            except _MainChoiceNotSaved as wrapped:
                exc = wrapped.cause
                return JSONResponse(status_code=409, content={
                    "reason_code": getattr(exc, "code", None) or "main_planned_run_count_not_saved",
                    "error": f"The Main planned Run count could not be saved ({exc}). Nothing was started.",
                })
            except (RuntimeError, ValueError) as exc:
                return JSONResponse(
                    status_code=409,
                    content={"reason_code": getattr(exc, "reason_code", "collection_start_blocked"), "error": str(exc)},
                )
            return _with_release({**main_status(), "run_count": count}, release_note["reason"])
        if frozen_pre_run_purpose(state) == "rehearsal":
            # (software; Q5 = A) each Run of this campaign would be
            # a plain Start under a rehearsal Arm, which is refused. Refuse here,
            # before the campaign exists or a placement confirmation is used.
            return JSONResponse(
                status_code=409,
                content={
                    "reason_code": "campaign_refused_under_rehearsal_arm",
                    "error": (
                        "This session's pre-run checks were made for a rehearsal. A campaign runs under "
                        "hardware system test (or Main) pre-run checks; a rehearsal Run is started "
                        "with the Mock Run. No campaign was started and nothing was changed."
                    ),
                },
            )
        orch = orchestrator()
        if frozen_read[0] == "error":
            raise frozen_read[1]
        if close_snapshot is not None:
            warn = _close_warning(orch, close_snapshot, waiting, CAMPAIGN_CHANGED_START)
            if warn is not None:
                return warn
        frozen_identity = dict(frozen_read[1] or {})
        frozen_identity.pop("signature_live_reason", None)
        try:
            started = await orch.start(
                purpose=payload.purpose,
                run_count=count,
                operator_identity=payload.operator_identity,
                # what a later re-arm must find unchanged.
                frozen_identity=frozen_identity,
            )
        except CampaignError as exc:
            # P9: a refused Start leaves the running campaign's executor fields alone.
            return error(exc)
        # P9: set only after a successful start. ``start`` launches the campaign
        # task and returns without yielding to the loop, so these are in place
        # before the task's first step (Run 1 reads them).
        holder["executor"].input_type = payload.input_type
        holder["executor"].operator_label = payload.operator_identity
        return _with_release(started, release_note["reason"])

    @app.post("/api/campaign/end")
    async def campaign_end(payload: Optional[CampaignEndPayload] = None):
        reason = payload.reason if payload is not None else "operator_end"
        controller = main_controller()
        main_state = controller.status().get("state") if controller is not None else None
        if main_state in MAIN_PAUSED_STATES or main_state in MAIN_ACTIVE_STATES or main_state == MAIN_ENDED_STATE:
            return await _end_main(controller, payload, reason)
        # D-157: a complete TEST collection (cards still to come, or complete) has an End. A real
        # complete Main collection is never ended (preregistration line 111): unchanged path.
        if main_state in MAIN_COMPLETE_STATES and main_test_mode_active(controller):
            return await _end_main(controller, payload, reason)
        # P9: End is terminal; a page showing another campaign ends nothing.
        if payload is not None:
            stale = campaign_changed_refusal(payload, _current_campaign_id("hardware_system_test"), CAMPAIGN_CHANGED_END)
            if stale is not None:
                return stale
        try:
            return await orchestrator().end(reason)
        except CampaignError as exc:
            return error(exc)

    async def _end_main(controller, payload: Optional[CampaignEndPayload], reason: str):
        """End on a paused Main collection (operator) it ends as
        FINISHED; accepted Runs are kept, nothing is deleted, nothing continues it."""
        busy = getattr(state, "arm_in_progress", None)
        if controller.status().get("state") in MAIN_ACTIVE_STATES or (callable(busy) and busy()):
            return JSONResponse(status_code=409, content={
                "reason_code": "main_end_run_in_progress",
                "error": "A Main Run (or its pre-run checks) is in progress, so the collection cannot be ended. "
                         "Press Stop first; once the collection has paused, End it.",
            })
        if controller.status().get("state") == MAIN_ENDED_STATE:
            return main_status()
        # D-156 (Option 1, pm302): no typed name. The End dialog names the protocol signer and
        # the person pressing End confirms they are that signer.
        signer, refusal = end_signer()
        if payload is None or payload.confirmed_in_end_dialog is not True:
            named = f" as {signer['name']}" if signer else ""
            return JSONResponse(status_code=409, content={
                "reason_code": "main_end_confirm_required",
                "error": f"Ending the Main collection needs the End dialog's confirmation (End{named}). "
                         "Nothing was ended.",
            })
        stale = campaign_changed_refusal(payload, _current_campaign_id("main"), CAMPAIGN_CHANGED_END)
        if stale is not None:
            return stale
        if refusal is not None:
            return JSONResponse(status_code=409, content={"reason_code": refusal[0], "error": refusal[1]})

        def confirmed_signer_refusal() -> Optional[tuple[str, str]]:
            """End records only the signer the person confirmed: the request's ``signature_id``,
            the signer read above and the latest signature now must all be the same one."""
            latest, unread = end_signer()
            if unread is not None:
                return unread
            if payload.signature_id and payload.signature_id == signer["signature_id"] == latest["signature_id"]:
                return None
            return ("end_signature_changed",
                    "The signature confirmed in the End dialog is not the latest protocol signature: a newer "
                    "signature exists, or the request did not name the one shown. Press End again, check the "
                    "signer named, then confirm. Nothing was ended.")

        changed = confirmed_signer_refusal()
        if changed is not None:
            return JSONResponse(status_code=409, content={"reason_code": changed[0], "error": changed[1]})
        test_mode = main_test_mode_active(controller)
        try:
            ended = await controller.end_collection(
                operator_identity=signer["name"],
                reason=reason,
                busy=busy if callable(busy) else None,
                allow_complete=test_mode,
                precondition=confirmed_signer_refusal,
                end_attestation={
                    "operator_identity_source": "protocol_signature",
                    "signature_id": signer["signature_id"],
                    "confirmed_in_end_dialog": True,
                    **({main_test_mode.STAMP_FIELD: True} if test_mode else {}),
                },
            )
        except (RuntimeError, ValueError) as exc:
            return JSONResponse(status_code=409, content={
                "reason_code": getattr(exc, "reason_code", "main_end_refused"), "error": str(exc),
            })
        body = main_status()
        if test_mode:
            body["test_end_package"], body["test_end_package_error"] = await asyncio.to_thread(
                _write_test_end_package, controller, ended.get("collection_ended") or {}
            )
        return body

    def _write_test_end_package(controller, record: dict) -> tuple[Optional[dict], Optional[str]]:
        """D-157: the stamped End report, evidence manifest and clean-up request of a test-mode End
        (``main_test_mode.write_test_end_package``; deletes nothing). The End itself stands even if
        this fails: the failure is reported by name."""
        planned = int(record.get("planned_run_count") or 0)
        accepted = int(record.get("accepted_count") or 0)
        try:
            return main_test_mode.write_test_end_package(
                controller.data_root, end_record=record, planned=planned, accepted=accepted,
                attempts=_main_attempt_rows(controller, planned),
            ), None
        except Exception as exc:  # noqa: BLE001 -- reported, the End stands
            return None, f"{type(exc).__name__}: {exc}"

    def _main_attempt_rows(controller, planned: int) -> list[dict]:
        """Every Main attempt per planned slot (operational record only), when the attempt
        registry is the collection's own; otherwise none (never another folder's attempts)."""
        registry = getattr(state, "attempt_registry", None)
        try:
            if registry is None or Path(registry.data_root).resolve() != Path(controller.data_root).resolve():
                return []
            return [
                {"run_number": number, "attempt_id": item.get("attempt_id"), "status": item.get("status"),
                 "pair_generation": item.get("pair_generation")}
                for number in range(1, planned + 1)
                for item in registry.main_experiment_attempts(number)
            ]
        except Exception:  # noqa: BLE001 -- the report is kept without the attempt table
            return []

    # "Stop this Run now" and "Pause after this
    # pair" replace "Pause after this Run" (whose routes /api/campaign/pause-after-run[/cancel]
    # are gone). /api/campaign/abort is kept unchanged for its existing clients.
    @app.post("/api/campaign/stop-run")
    async def campaign_stop_run(payload: Optional[CampaignStopRunPayload] = None):
        """Stop the Run in flight now through the existing stop path; the campaign pauses with the
        Run's pair queued again (code ``operator_stopped_run``). 409 when nothing is running."""
        payload = payload if payload is not None else CampaignStopRunPayload()
        purpose = active_purpose()
        stale = campaign_changed_refusal(payload, _current_campaign_id(purpose), CAMPAIGN_CHANGED_STOP)
        if stale is not None:
            return stale
        # The request answers only when the whole Stop is done (over a minute when the board's
        # radio has to be reset), so its progress is published while it runs: on the campaign
        # status, and as a message to every open page when the Stop is accepted and finished.
        progress = getattr(bfm, "stop_progress", None)
        if not isinstance(progress, stop_progress.StopProgress):
            progress = stop_progress.StopProgress()
        token = None
        notices: set = set()

        def publish() -> None:
            try:
                notices.add(asyncio.ensure_future(ws_mgr.broadcast(json.dumps(
                    {"type": stop_progress.MESSAGE_TYPE, stop_progress.STATUS_FIELD: progress.snapshot()}))))
            except Exception:  # noqa: BLE001 -- the status polls still carry the progress
                logger.warning("Stop progress could not be sent to the open pages", exc_info=True)

        def accepted() -> None:
            nonlocal token
            try:
                run = getattr(getattr(state, "protocols", None), "active_run", None)
                token = progress.begin(
                    campaign_id=_current_campaign_id(purpose), run_id=getattr(run, "run_id", None))
                if token is not None:
                    publish()
            except Exception:  # noqa: BLE001 -- a progress note never blocks the Stop
                logger.exception("Stop progress could not be started; the Stop continues")

        failed = True
        try:
            if purpose == "main":
                try:
                    await main_controller().stop_run_now(
                        operator_identity="campaign_operator", on_accepted=accepted)
                except RuntimeError as exc:
                    return JSONResponse(status_code=409, content={
                        "reason_code": getattr(exc, "reason_code", "stop_run_not_running"), "error": str(exc)})
                stopped = main_status()
            else:
                try:
                    stopped = await orchestrator().stop_run_now(on_accepted=accepted)
                except CampaignError as exc:
                    return error(exc)
            # the same headset restore (reason "stop") the existing Stop does.
            if token is not None:
                progress.note(stop_progress.HEADSET_RESTORE)
            restore = await asyncio.to_thread(restore_headset, getattr(state, "quest", None), "stop")
            failed = False
        finally:
            if token is not None:
                progress.finish(token, failed=failed)
                publish()
                await asyncio.gather(*notices, return_exceptions=True)
        return attach_headset_restore(with_stop_progress(stopped, progress), restore)

    @app.post("/api/campaign/pause-after-pair")
    async def campaign_pause_after_pair():
        """Pause when the pair in flight ends (no abort). Idempotent while pending."""
        if active_purpose() == "main":
            try:
                await main_controller().request_pause_after_pair()
            except RuntimeError as exc:
                return JSONResponse(
                    status_code=409,
                    content={"reason_code": "pause_after_pair_not_running", "error": str(exc)},
                )
            return main_status()
        try:
            orchestrator().request_pause_after_pair()
        except CampaignError as exc:
            return error(exc)
        return system_test_status()

    @app.post("/api/campaign/pause-after-pair/cancel")
    async def campaign_pause_after_pair_cancel():
        """Withdraw a pending pause-after-pair before the pair ends. A no-op if none is pending."""
        if active_purpose() == "main":
            await main_controller().cancel_pause_after_pair()
            return main_status()
        orchestrator().cancel_pause_after_pair()
        return system_test_status()

    @app.get("/api/campaign/sd-file-unusable")
    async def campaign_sd_file_unusable_status():
        """Read-only: the technical-validation attempts the SD button is offered for, and earlier re-records.

        pm115: no card file is read and no matcher runs here. The offer is the stored result of the last
        Scan (``POST /api/data/sd_dropzone/scan``); the drop zone is only listed (names, sizes, mtimes) to say
        whether it changed since that Scan."""

        from eeg import tv_rerecord
        from eeg.protocols import SDDropzoneService

        return await asyncio.to_thread(
            lambda: tv_rerecord.offered_status(
                registry=state.attempt_registry, orchestrator=orchestrator(),
                data_root=state.attempt_registry.data_root,
                dropzone_dir=SDDropzoneService(data_dir=state.protocols.base_dir).dropzone_dir,
            )
        )

    @app.post("/api/campaign/sd-file-unusable")
    async def campaign_sd_file_unusable(payload: TvSdFileUnusablePayload):
        """a technical-validation Run's SD file is missing or unusable -- re-record the pair.

        Same shared component and rules as Main's button (no limit, reason kept, refused once the analysis
        has started); the pair is re-recorded by Re-arm and resume.
        """

        from eeg import tv_rerecord
        from eeg.protocols import SDDropzoneService
        from eeg.routes_morning_after import match_run_for_tv_link

        if _run_live():
            return JSONResponse(
                status_code=409,
                content={"reason_code": "collection_in_progress",
                         "error": "A Run is being recorded right now; press the button after it ends."},
            )
        base_dir = state.protocols.base_dir
        try:
            result = await asyncio.to_thread(
                lambda: tv_rerecord.report_tv_sd_file_unusable(
                    run_id=payload.run_id,
                    operator_identity=payload.operator_identity,
                    reason_code=payload.reason_code,
                    reason_text=payload.reason,
                    registry=state.attempt_registry,
                    dropzone_dir=SDDropzoneService(data_dir=base_dir).dropzone_dir,
                    matcher=match_run_for_tv_link,  # pm115: the Scan's own linking rule
                    orchestrator=orchestrator(),
                    data_root=state.attempt_registry.data_root,
                )
            )
        except tv_rerecord.TvRerecordError as exc:
            return JSONResponse(status_code=exc.status_code, content={"reason_code": exc.reason_code, "error": str(exc)})
        except (RuntimeError, ValueError, OSError) as exc:
            return JSONResponse(status_code=409, content={"reason_code": "sd_rerecord_blocked", "error": str(exc)})
        await ws_mgr.broadcast(json.dumps({"type": "campaign", "campaign": system_test_status()}))
        return {**result, "campaign": system_test_status()}

    @app.post("/api/campaign/auto-retry/cancel")
    async def campaign_auto_retry_cancel():
        """Review: the operator withdraws a pending automatic retry (Main or technical
        validation). The campaign stays paused for a person; a no-op when none is pending."""
        if active_purpose() == "main":
            outcome = await main_controller().cancel_auto_retry("operator_cancel")
            reply = main_status()
        else:
            outcome = await orchestrator().cancel_auto_retry("operator_cancel")
            reply = system_test_status()
        if outcome not in ("cancelled", "cancel_requested"):
            outcome = "no_retry_pending"  # unknown outcome is never reported as a cancel
        reply["auto_retry_cancel"] = {
            "cancelled": outcome in ("cancelled", "cancel_requested"),
            "reason": outcome,
        }
        return reply

    @app.post("/api/campaign/restart")
    async def campaign_restart(payload: CampaignRestartPayload):
        if active_purpose() == "main":
            return JSONResponse(
                status_code=409,
                content={
                    "reason_code": "main_restart_not_offered",
                    "error": "Main progression is owned by the frozen-slot authority; Restart is not offered here.",
                },
            )
        # pm224: every non-Main Restart restarts a technical-validation campaign.
        if (tv_refused := tv_mode.refusal()) is not None:
            return tv_refused
        if not payload.confirm_closes_campaign:
            # count off the loop for a snapshot, then check synchronously (no await between the
            # check and ``restart``) that the campaign is still the one counted.
            snapshot = _close_snapshot(orchestrator())
            waiting = await asyncio.to_thread(_waiting_count, snapshot, ("complete", "paused"))
            warn = _close_warning(orchestrator(), snapshot, waiting, CAMPAIGN_CHANGED_RESTART)
            if warn is not None:
                return warn
        try:
            return await orchestrator().restart(ack_warning=payload.ack_warning)
        except (CampaignError, RuntimeError) as exc:
            if isinstance(exc, CampaignError):
                return error(exc)
            return JSONResponse(status_code=409, content={"error": str(exc)})

    @app.post("/api/campaign/abort")
    async def campaign_abort(payload: CampaignAbortPayload):
        purpose = active_purpose()
        # P9: a Stop from a page showing another campaign stops nothing. The same
        # check covers both doors below (Main controller, technical-validation
        # orchestrator), against the campaign that door would stop; no await
        # between the check and the abort.
        stale = campaign_changed_refusal(payload, _current_campaign_id(purpose), CAMPAIGN_CHANGED_STOP)
        if stale is not None:
            return stale
        if purpose == "main":
            controller = main_controller()
            try:
                await controller.abort_current(operator_identity="campaign_operator", reason=payload.reason)
            except (RuntimeError, ValueError) as exc:
                return JSONResponse(status_code=409, content={"reason_code": "collection_abort_blocked", "error": str(exc)})
            # abort ends the session -- restore the headset (reason "stop").
            return attach_headset_restore(
                main_status(), await asyncio.to_thread(restore_headset, getattr(state, "quest", None), "stop"))
        aborted = await orchestrator().abort(payload.reason)
        return attach_headset_restore(
            aborted, await asyncio.to_thread(restore_headset, getattr(state, "quest", None), "stop"))


__all__ = ["register_campaign_routes", "LiveCampaignExecutor", "latest_boundary_verdict"]
