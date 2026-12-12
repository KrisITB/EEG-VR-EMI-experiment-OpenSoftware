"""Protocol/VR/board bridge services for the app_runtime package.

Part of the move-only split of the former single-file ``eeg/app_runtime.py``
((a)). No logic
changed: ``ProtocolAckRouter`` and ``AppProtocolRuntime`` moved intact into
one cohesive submodule -- ``AppProtocolRuntime`` is the sole user of
``ProtocolAckRouter`` (it owns one as ``self.ack_router`` and exposes
``prepare_vr_ack``/``wait_for_vr_ack`` as thin wrappers over it), so the two
classes stay together rather than being split across separate files.
"""

from __future__ import annotations

import asyncio
import json
import os
from contextvars import ContextVar
from pathlib import Path
from typing import Optional
from urllib.parse import parse_qs, urlparse

from eeg.board import BrainFlowManager, diagnostics_capture_busy_reason
from eeg.impedance import measure_all
from eeg.protocols import SDDropzoneService, SDIngestService
from vr.quest_control import QuestService

from eeg.app_runtime.shared import _without_binary_content, logger
from eeg.app_runtime.ws_manager import WSClientManager, broadcast_typed
from eeg.acquisition.compact_boundary import PRODUCTION_COMPACT_BOUNDARY_POLICY


#: ``AppProtocolRuntime.sleep`` re-checks the event-loop clock after its wait and
#: waits out any shortfall, at most this many times, each wait at least
#: ``SLEEP_TOPUP_MIN_S``. Under uvicorn[standard] the loop is uvloop, whose
#: ``call_later`` (hence ``asyncio.sleep``) rounds the delay to the NEAREST whole
#: millisecond and whose ``time`` reads whole milliseconds, so a plain
#: ``asyncio.sleep(1.625035)`` can measure 1.625 s on that clock (rig abort
#: "post-restoration minimum settling interval is incomplete").
SLEEP_TOPUP_MAX_SLEEPS = 5
SLEEP_TOPUP_MIN_S = 0.001


async def sleep_at_least(seconds: float, *, clock=None, sleep=None) -> None:
    """Sleep until at least ``seconds`` have passed on the event-loop clock.

    ``clock`` / ``sleep`` default to the running loop's ``time`` and
    ``asyncio.sleep`` (injectable for tests). Bounded: one wait of ``seconds``
    plus at most ``SLEEP_TOPUP_MAX_SLEEPS`` top-up waits, so a clock that never
    advances cannot hang the caller.
    """

    seconds = float(seconds)
    if clock is None:
        clock = asyncio.get_running_loop().time
    if sleep is None:
        sleep = asyncio.sleep
    deadline = float(clock()) + seconds
    await sleep(seconds)
    for _ in range(SLEEP_TOPUP_MAX_SLEEPS):
        remaining = deadline - float(clock())
        if remaining <= 0.0:
            return
        await sleep(max(remaining, SLEEP_TOPUP_MIN_S))

#: the ADB verification limit (``adb_verification_timeout_s``
#: 10.0 s, the same in the production, technical-validation and Main
#: boundary policies because they share one constant; ``adb_verification_timeout_max_s``
#: in the study configuration and quality-limit row 12 is the same number).
#: The re-read stops here; a non-match at this point stays a hard invalid.
ADB_ACTIVE_MODE_VERIFICATION_LIMIT_S = float(
    PRODUCTION_COMPACT_BOUNDARY_POLICY.adb_verification_timeout_s
)

class ProtocolAckRouter:
    """
    Tracks browser display ACKs for backend-driven protocol blocks.
    
    Used to ensure synchronization between the server and remote clients rendering visual paradigms.
    """

    def __init__(self) -> None:
        """
        Initialize the acknowledgement router.

        Parameters
        ----------
        None
        """
        self._lock = asyncio.Lock()
        self._pending: dict[tuple[str, str], asyncio.Future] = {}

    async def prepare(self, run_id: str, condition_id: str) -> None:
        """
        Prepare to receive an acknowledgment for a specific run condition.

        Parameters
        ----------
        run_id : str
            The session run ID.
        condition_id : str
            The specific protocol condition ID.

        Returns
        -------
        None
        """
        async with self._lock:
            key = (str(run_id), str(condition_id))
            old = self._pending.get(key)
            if old is not None and not old.done():
                old.cancel()
            self._pending[key] = asyncio.get_running_loop().create_future()

    async def wait(self, run_id: str, condition_id: str, timeout_s: float) -> Optional[dict]:
        """
        Wait for a specific condition's acknowledgment to arrive.

        Parameters
        ----------
        run_id : str
            The session run ID.
        condition_id : str
            The condition ID to wait for.
        timeout_s : float
            Maximum wait time in seconds.

        Returns
        -------
        dict, optional
            The acknowledgment payload if received, otherwise None if timed out.
        """
        async with self._lock:
            future = self._pending.get((str(run_id), str(condition_id)))
        if future is None:
            return None
        try:
            return await asyncio.wait_for(asyncio.shield(future), timeout=float(timeout_s))
        except (asyncio.TimeoutError, asyncio.CancelledError):
            return None

    async def record(self, data: dict) -> bool:
        """
        Record a received acknowledgment and resolve the corresponding pending future.

        Parameters
        ----------
        data : dict
            The received acknowledgment data payload.

        Returns
        -------
        bool
            True if the acknowledgment successfully resolved a pending future, False otherwise.
        """
        run_id = data.get("run_id") or data.get("session_id")
        condition_id = data.get("condition_id")
        if not run_id or not condition_id:
            return False
        async with self._lock:
            future = self._pending.get((str(run_id), str(condition_id)))
            if future is None or future.done():
                return False
            future.set_result(dict(data))
            return True

def _queue_policy(message: dict) -> dict:
    """protocol_status is a state snapshot (coalesced); everything else is an event."""
    if message.get("type") == "protocol_status":
        return {"kind": "status", "key": "protocol_status"}
    return {"kind": "event"}


#: Set by ``run_preflight_scan_with_completion`` for its own scan; the scan marks it once it has started.
_scan_start_mark: ContextVar[Optional[list]] = ContextVar("scan_start_mark", default=None)


def _note_scan_started() -> None:
    """This scan set the board's running flag or sent progress: it is no longer a refusal."""

    mark = _scan_start_mark.get()
    if mark is not None:
        mark[:] = [True]


async def run_preflight_scan_with_completion(runtime, board_manager, run_id: str, hypothesis_name: str) -> dict:
    """A pre-flight contact scan outside a Run (resume check, boundary resolve), closed with
    ``impedance_complete`` as the conductor closes its own scans, also when the scan fails.

    The scan sends ``impedance_progress``; only this event clears the page's scan-running state. A scan
    refused before it started (board not streaming, another scan or capture holding the board) sends
    nothing: the page would report a board fault, and another scan may still be running.
    """

    mark: list = []
    token = _scan_start_mark.set(mark)
    summary = None
    error = "The contact scan was interrupted before it finished."
    try:
        summary = await runtime.run_preflight_impedance(run_id, hypothesis_name)
        error = None
        if (summary or {}).get("recovery_required"):
            error = summary.get("recovery_reason") or "Board configuration recovery is required"
        return summary
    except Exception as exc:
        error = str(exc) or type(exc).__name__
        raise
    finally:
        _scan_start_mark.reset(token)
        if error is None or mark:
            try:
                await runtime.broadcast_event(
                    {"type": "impedance_complete", "phase": "pre", "automatic": True,
                     "summary": summary, "error": error}
                )
            except Exception:  # noqa: BLE001 - a page event never changes the scan's outcome
                logger.warning("impedance_complete after the %s scan could not be sent", run_id, exc_info=True)


class AppProtocolRuntime:
    """
    Adapts the protocol conductor to WebSocket, Quest, and board services.
    
    Acts as a bridge allowing the protocol engine to execute actions in the app state.
    """

    def __init__(
        self,
        *,
        ws_manager: WSClientManager,
        quest: QuestService,
        board_manager: BrainFlowManager,
        ack_router: ProtocolAckRouter,
    ) -> None:
        """
        Initialize the application protocol runtime.

        Parameters
        ----------
        ws_manager : WSClientManager
            Manager for WebSocket clients.
        quest : QuestService
            VR interface service.
        board_manager : BrainFlowManager
            Manager for EEG hardware.
        ack_router : ProtocolAckRouter
            Router for tracking condition display ACKs.
        """
        self.ws_manager = ws_manager
        self.quest = quest
        self.board_manager = board_manager
        self.ack_router = ack_router
        self.refresh_coordinator = None
        self.synthetic_display_adapter = None
        self.data_root = Path("data")
        self.device_state_reconciler = None

    async def send_vr_visual_state(self, run_id, block, plan) -> int:
        """Send the block's visual state only, before its refresh verification.

        The page applies the colour and acknowledges it but never requests a
        refresh rate itself (``refresh_managed``): the refresh path owns that.
        """
        return await self.send_vr_condition(run_id, block, plan, visual_only=True)

    async def send_vr_condition(self, run_id, block, plan, *, visual_only: bool = False) -> int:
        """
        Send a new visual protocol condition to connected VR headsets.

        Parameters
        ----------
        run_id : str
            The active protocol run ID.
        block : object
            The current protocol block.
        plan : object
            The overarching protocol plan.
        visual_only : bool, optional
            Apply the visual state only; no rate is requested by the page or emulator.

        Returns
        -------
        int
            The number of clients (including emulator if enabled) that were sent the condition.
        """
        message = {
            "type": "protocol_condition",
            "session_id": run_id,
            "run_id": run_id,
            "hypothesis_name": plan.hypothesis_name,
            "sequence_index": block.index,
            "condition_id": block.condition_id,
            "condition": block.condition_payload(),
            "sequence": plan.sequence(),
            "prng_seed": plan.prng_seed,
            "prng_algorithm": plan.prng_algorithm,
        }
        refresh = self.refresh_coordinator.current() if self.refresh_coordinator is not None else None
        refresh_managed = bool(
            refresh is not None
            and refresh.run_id == run_id
            and refresh.condition_id == block.condition_id
        )
        if visual_only:
            # Old and new pages alike skip their own rate request when
            # ``refresh_managed`` is true (static/vr_runner.js, vr.html).
            message.update({"refresh_managed": True, "visual_only": True})
        if refresh_managed:
            message.update({
                "refresh_managed": True,
                "refresh_revision": refresh.refresh_revision,
                "request_id": refresh.request_id,
                "verified_active_rate_hz": refresh.verified_active_rate_hz,
                "verification_status": refresh.verification_status,
            })
        if self.quest.is_emulator_enabled:
            self.quest.update_emulator_condition(
                visual_state=block.visual_state,
                rate_hz=None if (refresh_managed or visual_only) else block.rate_hz,
            )
            if self.synthetic_display_adapter is not None:
                self.synthetic_display_adapter.sync()
        vr_clients_reached = await self.ws_manager.send_session(run_id, json.dumps(message), role="vr")
        if vr_clients_reached == 0 and not self.quest.is_emulator_enabled:
            # No headset browser is registered under this run's session with
            # role="vr", so the condition has nowhere to go and the ACK will
            # time out. Surface exactly what IS connected so the operator can
            # tell whether the headset page loaded the correct session URL.
            summary = await self.ws_manager.client_summary()
            logger.warning(
                "send_vr_condition: condition %s for run %s was queued for NO VR client: "
                "no headset page is registered under this run session (wrong/absent "
                "session URL, or its socket was dropped after a send stall: reload "
                "the headset page). Connected clients: %s",
                block.condition_id, run_id, summary,
            )
        else:
            logger.info(
                "send_vr_condition: condition %s queued for %d VR client(s) for run %s",
                block.condition_id, vr_clients_reached, run_id,
            )
        sent = vr_clients_reached
        if self.quest.is_emulator_enabled:
            ack = self.quest.emulator_protocol_condition_ack(
                run_id=run_id,
                session_id=run_id,
                hypothesis_name=plan.hypothesis_name,
                condition_id=block.condition_id,
                sequence_index=block.index,
                condition=block.condition_payload(),
                apply_rate=not (refresh_managed or visual_only),
            )
            if ack is not None:
                await self._record_emulator_ack(ack)
                sent += 1
        return sent

    async def send_vr_black(self, run_id: str, reason: str) -> int:
        """
        Send a blackout condition to connected VR headsets.

        Parameters
        ----------
        run_id : str
            The active protocol run ID.
        reason : str
            The reason for the blackout.

        Returns
        -------
        int
            The number of clients notified.
        """
        message = {
            "type": "protocol_blackout",
            "session_id": run_id,
            "run_id": run_id,
            "reason": reason,
            "visual_state": "BLACK",
        }
        if self.quest.is_emulator_enabled:
            self.quest.update_emulator_condition(visual_state="BLACK")
            if self.synthetic_display_adapter is not None:
                self.synthetic_display_adapter.sync()
        sent = await self.ws_manager.send_session(run_id, json.dumps(message), role="vr")
        return sent + (1 if self.quest.is_emulator_enabled else 0)

    async def show_vr_evidence_overlay(self, run_id: str, evidence: dict) -> int:
        message = {
            "type": "protocol_evidence_overlay.v1",
            "session_id": run_id,
            "run_id": run_id,
            "visible": True,
            "visual_state": "WHITE",
            "evidence": dict(evidence),
        }
        if self.quest.is_emulator_enabled:
            self.quest.update_emulator_condition(visual_state="WHITE")
            self._emulator_evidence_overlay(visible=True, run_id=run_id)
            if self.synthetic_display_adapter is not None:
                self.synthetic_display_adapter.sync()
        sent = await self.ws_manager.send_session(run_id, json.dumps(message), role="vr")
        return sent + (1 if self.quest.is_emulator_enabled else 0)

    async def restore_vr_pure_white(self, run_id: str, *, ack_condition_id: Optional[str] = None) -> int:
        """Hide the evidence panel and restore the pure-white scene.

        G6: with ``ack_condition_id`` the page acknowledges the hide on the visual-ACK
        path (``protocol_visual_applied.v1``, ``ack_semantics: evidence_overlay_hidden``,
        the panel's own visible state); the conductor waits for that acknowledgement
        under this id. The emulator answers the same way through the ACK router.
        """

        message = {
            "type": "protocol_evidence_overlay.v1",
            "session_id": run_id,
            "run_id": run_id,
            "visible": False,
            "visual_state": "WHITE",
        }
        if ack_condition_id:
            message["ack_condition_id"] = str(ack_condition_id)
        ack = None
        if self.quest.is_emulator_enabled:
            self.quest.update_emulator_condition(visual_state="WHITE")
            ack = self._emulator_evidence_overlay(
                visible=False, run_id=run_id, ack_condition_id=ack_condition_id,
            )
            if self.synthetic_display_adapter is not None:
                self.synthetic_display_adapter.sync()
        sent = await self.ws_manager.send_session(run_id, json.dumps(message), role="vr")
        if ack is not None:
            await self._record_emulator_ack(ack)
        return sent + (1 if self.quest.is_emulator_enabled else 0)

    async def _record_emulator_ack(self, ack: dict) -> bool:
        """Record an in-process (emulator) ACK on the router and show it to operator pages."""

        if self.ack_router is None:
            return False
        accepted = await self.ack_router.record(ack)
        if accepted:
            await self.ws_manager.broadcast(
                json.dumps({"type": "protocol_ack", "ack": ack}), exclude_roles=("vr",)
            )
        return accepted

    def _emulator_evidence_overlay(self, **kwargs) -> Optional[dict]:
        apply = getattr(self.quest, "emulator_apply_evidence_overlay", None)
        return apply(**kwargs) if callable(apply) else None

    async def set_vr_refresh_rate(self, hz: int) -> dict:
        """
        Request the configured Quest refresh property through the provisional
        ADB adapter. This command is not itself verification of physical mode.

        Blocking adb is offloaded to a thread so it never stalls the event loop.
        For the VR emulator ``force_refresh_rate`` routes to the synthetic runner.
        Best-effort: returns the status dict, never raises.
        """
        loop = asyncio.get_running_loop()
        try:
            return await loop.run_in_executor(None, lambda: self.quest.force_refresh_rate(int(hz)))
        except Exception as exc:  # pragma: no cover - defensive
            return {"status": "error", "message": str(exc)}

    async def read_quest_active_mode_pre_request(self) -> dict:
        """one read-only ADB active-mode read, taken before the first request."""

        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(None, self.quest.refresh_rate_status)

    async def prepare_quest_refresh(
        self, run_id, block, *, same_rate: bool, policy_name: Optional[str] = None,
        evidence_same_rate: bool = False, same_rate_basis: Optional[str] = None,
    ) -> dict:
        """Apply and verify one purpose-labelled Quest refresh revision."""

        if self.refresh_coordinator is None:
            raise RuntimeError("Quest refresh coordinator is unavailable")
        refresh = await self.refresh_coordinator.begin_request(
            run_id=str(run_id),
            condition_id=str(block.condition_id),
            sequence_index=int(block.index),
            requested_target_rate_hz=int(block.rate_hz),
            same_rate=bool(same_rate),
            policy_name=policy_name,
            evidence_same_rate=bool(evidence_same_rate),
            same_rate_basis=same_rate_basis,
        )
        loop = asyncio.get_running_loop()
        # row 12 is measured from the refresh command to the headset's first
        # matching read, on the coordinator's clock.
        command_started = self.refresh_coordinator.monotonic_now()
        command = (
            {"status": "not_applicable", "reason": "same_rate_boundary_skips_refresh_request"}
            if same_rate
            else await loop.run_in_executor(
                None, lambda: self.quest.force_refresh_rate(int(block.rate_hz))
            )
        )
        if self.synthetic_display_adapter is not None:
            self.synthetic_display_adapter.sync()

        # the headset switches its active mode 0.81-1.06 s after the
        # command, so one read straight after it always
        # showed the old rate. Re-read until it matches or the existing ADB
        # verification limit expires; the verdict uses the matching read.
        async def read_refresh() -> dict:
            return await loop.run_in_executor(None, self.quest.refresh_rate_status)

        async def read_snapshot(verdict_read: dict) -> dict:
            return await loop.run_in_executor(
                None, lambda: self.quest.refresh_evidence_snapshot(refresh=verdict_read)
            )

        # The one 10 s limit counts from the command (it applies to the runtime
        # re-read and to row 12 alike), so the time the command itself took is spent first.
        command_elapsed = max(0.0, self.refresh_coordinator.monotonic_now() - command_started)
        _result, snapshot = await self.refresh_coordinator.verify_headset_active_mode(
            refresh.refresh_revision,
            read_refresh=read_refresh,
            read_snapshot=read_snapshot,
            timeout_s=max(0.0, ADB_ACTIVE_MODE_VERIFICATION_LIMIT_S - command_elapsed),
        )
        time_to_match = _result.adb_active_mode_time_to_match_s
        if self.quest.is_emulator_enabled:
            result = await self.refresh_coordinator.synthesize_emulator_evidence(refresh.refresh_revision)
        else:
            timeout_key = "real_same_boundary_seconds" if same_rate else "real_changed_boundary_seconds"
            result = await self.refresh_coordinator.wait_for_result(
                refresh.refresh_revision,
                float(refresh.policy.thresholds[timeout_key]),
            )
        verification_time_s = (
            command_elapsed + float(time_to_match) if time_to_match is not None else None
        )
        return {**result.to_dict(), "adb_verification_time_s": verification_time_s, "refresh_command": _without_binary_content(command), "headset_snapshot": _without_binary_content(snapshot)}

    async def prepare_phase6b_refresh(
        self, run_id, block, *, same_rate: bool, policy_name: Optional[str] = None, **judgement,
    ) -> dict:
        """Compatibility wrapper for the technical/nonformal Phase 6B caller."""

        return await self.prepare_quest_refresh(
            run_id, block, same_rate=same_rate, policy_name=policy_name, **judgement
        )

    async def post_epoch_quest_refresh_audit(self, refresh_revision: int) -> dict:
        """Collect the previous epoch audit before any next refresh request."""

        loop = asyncio.get_running_loop()
        snapshot = await loop.run_in_executor(None, self.quest.refresh_evidence_snapshot)
        result = await self.refresh_coordinator.add_headset_snapshot(refresh_revision, snapshot)
        await self.refresh_coordinator.finalize_retained(
            refresh_revision,
            post_audit_complete=snapshot.get("status") == "ok",
        )
        return {
            "refresh_revision": refresh_revision,
            "post_epoch_audit": _without_binary_content(snapshot),
            "verification_status": result.verification_status,
            "retained_adherence_status": result.retained_adherence_status,
            "invalidation_reasons": list(result.invalidation_reasons),
            "abort_run_requested": bool(result.threshold_status.get("abort_run_requested")),
        }

    async def post_epoch_phase6b_audit(self, refresh_revision: int) -> dict:
        """Compatibility wrapper for the technical/nonformal Phase 6B caller."""

        return await self.post_epoch_quest_refresh_audit(refresh_revision)

    async def start_quest_refresh_retained(self, refresh_revision: int, marker_linkage: dict) -> dict:
        result = await self.refresh_coordinator.start_retained(refresh_revision, marker_linkage)
        return result.to_dict()

    async def start_phase6b_retained(self, refresh_revision: int, marker_linkage: dict) -> dict:
        """Compatibility wrapper for the technical/nonformal Phase 6B caller."""

        return await self.start_quest_refresh_retained(refresh_revision, marker_linkage)

    async def attach_quest_refresh_screenshot(self, refresh_revision: int, screenshot: dict) -> dict:
        return self.refresh_coordinator.attach_screenshot(refresh_revision, screenshot).to_dict()

    async def attach_phase6b_screenshot(self, refresh_revision: int, screenshot: dict) -> dict:
        """Compatibility wrapper for the technical/nonformal Phase 6B caller."""

        return await self.attach_quest_refresh_screenshot(refresh_revision, screenshot)

    async def prepare_vr_ack(self, run_id: str, condition_id: str) -> None:
        """
        Prepare to receive an acknowledgment from the VR headset.

        Parameters
        ----------
        run_id : str
            The session run ID.
        condition_id : str
            The condition ID to expect an ACK for.

        Returns
        -------
        None
        """
        await self.ack_router.prepare(run_id, condition_id)

    async def wait_for_vr_ack(self, run_id: str, condition_id: str, timeout_s: float) -> Optional[dict]:
        """
        Wait for the VR headset to acknowledge a condition.

        Parameters
        ----------
        run_id : str
            The session run ID.
        condition_id : str
            The condition ID.
        timeout_s : float
            Maximum time to wait in seconds.

        Returns
        -------
        dict, optional
            The acknowledgment payload if received.
        """
        return await self.ack_router.wait(run_id, condition_id, timeout_s)

    async def vr_ack_source_ready(self, run_id: str) -> bool:
        """
        Whether the conductor may SKIP immersive entry because the page already
        on screen will ACK this run's conditions.

        True only when the VR emulator is awake, visibly immersive, and showing
        this Run's exact session URL. After baseline sleep/wake, the emulator is
        deliberately not ready until deterministic entry restores those states.
        For a REAL headset we deliberately return False: the
        backend cannot tell from a white screengrab whether the *foreground* page
        is this run's protocol page or something else (e.g. a sandbox page the
        operator launched from the flightdeck, with the protocol page merely
        backgrounded — its A-Frame scene never inits, so `scene.stimulusRunner`
        is null and it silently never ACKs, even though it is a registered VR
        client on this session). A registered VR client is therefore NOT proof
        it can ACK. Returning False makes the deterministic entry (re)launch and
        foreground the protocol's own page, which is the only reliable fix.
        """
        if not self.quest.is_emulator_enabled:
            return False
        status = self.quest.emulator_status()
        visible_immersive = (
            status.get("enabled") is True
            and status.get("browser_running") is True
            and status.get("immersive") is True
            and status.get("browser_is_visible_vr") is True
            and str(status.get("wakefulness") or "").lower() == "awake"
        )
        if not visible_immersive:
            return False
        try:
            sessions = parse_qs(urlparse(str(status.get("current_url") or "")).query).get(
                "session", []
            )
        except (TypeError, ValueError):
            return False
        return len(sessions) == 1 and sessions[0] == str(run_id)

    async def _quest_call(self, fn, *args):
        """Run a Quest control call without blocking the event loop.

        A real headset call is ADB (subprocess plus sleeps), so it goes to a worker
        thread; the emulator's calls are instant in-memory state changes that the
        loop-side display adapter reads, so they stay inline and race-free.
        """

        if self.quest.is_emulator_enabled:
            return fn(*args)
        return await asyncio.to_thread(fn, *args)

    def _sync_board_vr_state_from_quest(self) -> Optional[dict]:
        if self.synthetic_display_adapter is None:
            return None
        return self.synthetic_display_adapter.sync()

    async def disable_screen_timeout_for_experiment(self) -> dict:
        result = await self._quest_call(self.quest.disable_screen_timeout_for_experiment)
        emulator = self._sync_board_vr_state_from_quest()
        if emulator is not None:
            result = {**result, "emulator": emulator}
        return result

    async def restore_screen_timeout_default(self) -> dict:
        result = await self._quest_call(self.quest.restore_screen_timeout_default)
        emulator = self._sync_board_vr_state_from_quest()
        if emulator is not None:
            result = {**result, "emulator": emulator}
        return result

    async def force_vr_sleep(self) -> dict:
        result = await self._quest_call(self.quest.force_sleep)
        emulator = self._sync_board_vr_state_from_quest()
        if emulator is not None:
            result = {**result, "emulator": emulator}
        return result

    async def force_vr_wake(self) -> dict:
        result = await self._quest_call(self.quest.force_wake)
        emulator = self._sync_board_vr_state_from_quest()
        if emulator is not None:
            result = {**result, "emulator": emulator}
        return result

    async def dim_display_for_baseline(self) -> dict:
        """Dim the display for baseline recording without KEYCODE_SLEEP.

        On real hardware: sets brightness to 1 (OLED pixels effectively off)
        to avoid the Quest's clearactivity guard that blocks browser re-entry
        after a sleep/wake cycle. On the emulator: calls force_vr_sleep to
        model display_active=False for the EMI signal model.
        """
        if self.quest.is_emulator_enabled:
            result = await self._quest_call(self.quest.force_sleep)
        else:
            result = await self._quest_call(self.quest.set_brightness, 1)
        emulator = self._sync_board_vr_state_from_quest()
        if emulator is not None:
            result = {**result, "emulator": emulator}
        return result

    async def restore_display_from_baseline(self) -> dict:
        """Restore the display after baseline recording."""
        if self.quest.is_emulator_enabled:
            result = await self._quest_call(self.quest.force_wake)
        else:
            result = await self._quest_call(self.quest.set_brightness, 100)
        emulator = self._sync_board_vr_state_from_quest()
        if emulator is not None:
            result = {**result, "emulator": emulator}
        return result

    async def enter_immersive_for_experiment(
        self,
        launch_url: Optional[str] = None,
        *,
        relaunch: bool = True,
        attempt: int = 1,
    ) -> dict:
        loop = asyncio.get_running_loop()
        if launch_url:
            # Use the SAME verified sequence as the sandbox "Start Over USB"
            # button and the flight-deck button (fresh browser restart +
            # Guardian dismissal + page-reported-button tap + page-reported
            # started-session confirmation;). It is a
            # synchronous method (time.sleep + subprocess.run), so offload to
            # a thread pool so it never blocks the event loop (WS broadcasts,
            # EEG streaming, UI).
            result = await loop.run_in_executor(
                None,
                lambda: self.quest.launch_and_enter_immersive(
                    launch_url, relaunch=relaunch, attempt=attempt,
                    # Each Run opens its own page: never reuse the previous
                    # Run's browser. Only reached before the first stimulus.
                    fresh_browser=True,
                    # The protocol page is black until its first white
                    # condition: the capture cannot confirm the entry.
                    white_scene_gates=False,
                ),
            )
        else:
            # the verified sequence (the blind-tap entry it
            # replaced was deleted before the freeze) -- re-confirms whatever
            # page is already loaded on the headset via a page-reported
            # button tap + page-reported started-session check.
            result = await loop.run_in_executor(
                None,
                self.quest.enter_immersive_verified,
            )
        emulator = self._sync_board_vr_state_from_quest()
        if emulator is not None:
            result = {**result, "emulator": emulator}
        return result

    async def capture_screenshot(self) -> dict:
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(None, self.quest.screenshot_png)

    async def run_preflight_impedance(self, run_id: str, hypothesis_name: str) -> dict:
        return await self._run_automatic_impedance(run_id, hypothesis_name, phase="pre")

    async def run_postflight_impedance(self, run_id: str, hypothesis_name: str) -> dict:
        return await self._run_automatic_impedance(run_id, hypothesis_name, phase="post")

    async def _run_automatic_impedance(self, run_id: str, hypothesis_name: str, *, phase: str) -> dict:
        if not self.board_manager.is_streaming or self.board_manager.board is None:
            raise RuntimeError("Board not streaming")
        if self.board_manager._impedance_running:
            raise RuntimeError("Impedance check already running")
        # the reverse busy-guard, as on the
        # manual impedance routes.
        diagnostics_busy = diagnostics_capture_busy_reason(self.board_manager)
        if diagnostics_busy is not None:
            raise RuntimeError(
                f"{diagnostics_busy} -- the impedance check cannot start until it finishes"
            )

        normalized_phase = str(phase or "post").strip().lower()
        if self.board_manager.is_emulator:
            async def emulated_progress(ch: int, result: dict):
                _note_scan_started()
                await self.ws_manager.broadcast(
                    json.dumps(
                        {
                            "type": "impedance_progress",
                            "phase": normalized_phase,
                            "automatic": True,
                            "channel": ch,
                            "result": result,
                            "emulated": True,
                            "synthetic": True,
                        }
                    )
                )

            summary = await self.board_manager.run_simulated_impedance(progress_callback=emulated_progress)
            # fix round: stamp the synthetic boundary scan with the current
            # method exactly as hardware scans are stamped.
            from eeg.impedance import stamp_emulated_method

            return await asyncio.to_thread(stamp_emulated_method, summary)

        self.board_manager._impedance_running = True
        _note_scan_started()

        async def progress_cb(ch: int, result: dict):
            await self.ws_manager.broadcast(
                json.dumps(
                    {
                        "type": "impedance_progress",
                        "phase": normalized_phase,
                        "automatic": True,
                        "channel": ch,
                        "result": result,
                    }
                )
            )

        try:
            return await measure_all(
                self.board_manager,
                progress_cb,
                skip_channels=set(getattr(self.board_manager, "railed_channels", set()) or set()),
            )
        finally:
            self.board_manager._impedance_running = False

    async def stop_eeg_stream(self) -> dict:
        result = await self.board_manager.stop()
        if self.device_state_reconciler is not None:
            await self.device_state_reconciler("protocol_cleanup")
        return result

    async def prepare_phase7a1_sd_handoff(self, plan, completed_run: Optional[dict]) -> dict:
        """Close emulator SD output and retain its path before board release."""

        if not bool((getattr(plan, "design", {}) or {}).get("phase7a1_attempt")):
            return {"status": "skipped", "reason": "not_phase7a1"}
        if not getattr(self.board_manager, "is_emulator", False):
            return {
                "status": "awaiting_sd",
                "phase": "operator_dropzone_copy_required",
                "reason": SDIngestService.MANUAL_UPLOAD_REASON,
            }
        run_id = str((completed_run or {}).get("run_id") or getattr(plan, "run_id", ""))
        stop_result = await asyncio.to_thread(self.board_manager.stop_emulated_sd_recording)
        source = SDIngestService(close_delay_s=0).emulated_sd_source_path(
            self.board_manager,
            stop_result,
            run_id=run_id,
        )
        if source is None or not source.is_file():
            return {
                "status": "error",
                "phase": "emulator_sd_close",
                "reason": "The emulator closed without reporting a readable SD file",
            }
        return {
            "status": "ready",
            "phase": "emulator_sd_closed",
            "run_id": run_id,
            "source_path": str(source),
            "size_bytes": source.stat().st_size,
            "sd_stop": stop_result,
        }

    async def close_phase7a1_physical_sd(
        self,
        plan,
        *,
        restore_stream: bool = False,
    ) -> dict:
        """Close the current Main physical SD session before Run finalization."""

        if not bool((getattr(plan, "design", {}) or {}).get("phase7a1_attempt")):
            return {"status": "skipped", "reason": "not_phase7a1"}
        if getattr(self.board_manager, "is_emulator", False):
            return {"status": "skipped", "reason": "emulator_handoff_owns_close"}
        closer = getattr(self.board_manager, "close_physical_main_recording", None)
        if not callable(closer):
            raise RuntimeError("Physical board manager lacks the Main SD close authority")
        close_delay_s = float(os.getenv("EEG_SD_CLOSE_DELAY_S", "2.0"))
        evidence = await closer(
            close_delay_s=close_delay_s,
            restore_stream=restore_stream,
        )
        return {
            "status": "awaiting_sd",
            "phase": "operator_dropzone_copy_required",
            "reason": SDIngestService.MANUAL_UPLOAD_REASON,
            "physical_close": evidence,
        }

    async def finalize_phase7a1_sd_handoff(
        self,
        plan,
        completed_run: Optional[dict],
        prepared: Optional[dict],
    ) -> dict:
        """Stream a closed local SD file through signature matching and sealing."""

        state = dict(prepared or {})
        if state.get("status") != "ready":
            return state
        source = Path(str(state["source_path"]))
        result = await asyncio.to_thread(
            SDDropzoneService(data_dir=self.data_root).add_local_file,
            source,
            auto_attach=True,
        )
        uploaded = str(result.get("uploaded_file") or "")
        item = next(
            (entry for entry in result.get("files", []) if entry.get("filename") == uploaded),
            None,
        )
        if not item:
            return {
                **state,
                "status": "error",
                "phase": "dropzone_scan",
                "reason": "The copied emulator SD file was not returned by the dropzone scan",
            }
        attach = item.get("attach_status") or {}
        if item.get("action") != "attached" or attach.get("status") != "complete":
            return {
                **state,
                "status": "manual_review_required",
                "phase": "dropzone_match_review",
                "reason": attach.get("reason") or f"Dropzone action was {item.get('action')}",
                "dropzone_action": item.get("action"),
                "run_signature_match": item.get("run_signature_match"),
                "dropzone_path": result.get("uploaded_path"),
            }
        return {
            **state,
            **attach,
            "status": "complete",
            "phase": "phase7a1_emulator_auto_handoff",
            "dropzone_action": item.get("action"),
            "selected_run_id": item.get("selected_run_id"),
            "run_signature_match": item.get("run_signature_match"),
            "transport": result.get("transport"),
        }

    async def broadcast_event(self, message: dict) -> None:
        """
        Broadcast an event to all WebSocket clients.

        Parameters
        ----------
        message : dict
            The event dictionary payload to send.

        Returns
        -------
        None
        """
        await broadcast_typed(self.ws_manager, json.dumps(message), **_queue_policy(message))

    def vr_command_pending(self, run_id: str) -> bool:
        """Has a command for this Run not been written to a headset socket's transport?

        True while queued or mid-send, and for good once its headset socket was
        dropped before writing it. "Written" means handed to the transport, not
        shown on the headset (the overlay hide has no applied-ACK). Reads
        bookkeeping only; never awaits a socket. Event-loop thread only."""
        return self.vr_command_delivery(run_id)["outstanding"] > 0

    def begin_vr_command_scope(self, run_id: str) -> None:
        """New headset-command bookkeeping scope for this attempt of the Run slot."""
        manager = self.ws_manager
        if isinstance(manager, WSClientManager):
            manager.begin_command_scope(str(run_id), role="vr")

    def vr_command_delivery(self, run_id: str) -> dict:
        """``{"outstanding": n, "discarded_at_drop": m}`` for this Run's headset commands."""
        manager = self.ws_manager
        if isinstance(manager, WSClientManager):
            return manager.command_delivery(str(run_id), role="vr")
        return {"outstanding": 0, "discarded_at_drop": 0}

    async def broadcast_operator_event(self, message: dict) -> None:
        """Broadcast operator-only traffic (protocol status, screenshots).

        The VR page never reads these, so ``role="vr"`` sockets are skipped:
        status traffic must not queue ahead of a VR command on that socket.
        VR commands and ACK paths are unchanged (``send_session``).
        """
        await broadcast_typed(
            self.ws_manager, json.dumps(message), exclude_roles=("vr",), **_queue_policy(message)
        )

    async def sleep(self, seconds: float) -> None:
        """
        Asynchronously sleep for at least a duration on the event-loop clock.

        ``asyncio.sleep`` alone can end up to 0.5 ms short on uvloop (see
        ``sleep_at_least``); callers such as the post-restoration settling wait
        judge the interval on that same clock.

        Parameters
        ----------
        seconds : float
            The duration to sleep.

        Returns
        -------
        None
        """
        await sleep_at_least(float(seconds))
