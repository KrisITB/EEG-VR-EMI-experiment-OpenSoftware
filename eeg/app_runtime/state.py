"""Application composition root for the app_runtime package.

Part of the move-only split of the former single-file ``eeg/app_runtime.py``
((a)). No logic
changed: ``AppState`` moved intact. It wires together every other service
this package (and several sibling packages) define, so it imports the
other four submodules of this package alongside its non-app_runtime
dependencies -- unchanged from what the original single-file module did
at construction time.
"""

from __future__ import annotations

import asyncio
import json
import logging
import threading
from pathlib import Path
from typing import Callable, Optional

from eeg.board import BrainFlowManager, find_openbci_port
from eeg.acquisition import (
    AcquisitionPurposeController,
    AttemptRegistry,
    Experiment1StudyState,
    FrozenAllocationRuntime,
)
from eeg.arm_sequence import ArmAttemptBudget, SessionManifestStore
from eeg.device_state import DeviceMode, normalize_mode
from eeg.dashboard_stream import DEFAULT_UI_DISPLAY_SAMPLE_RATE_HZ
from eeg.eeg_device import EEGDeviceFacade
from eeg.emulator_test_data import EmulatorTestDataRecorder
from eeg.operator_guidance import ProtocolOperatorGateManager
from eeg.operational_notifications import OperationalNotificationService
from eeg.protocol_execution import ProtocolConductor
from eeg.protocols import ProtocolRunManager
from eeg.protocols.manifest_writer import OrderedManifestWriter
from eeg.sandbox import SandboxMarkerService, SandboxSessionManager
from eeg.source_identity import capture_backend_boot_identity
from eeg import page_snapshot as _page_snapshot
from emulators.quest_refresh import QuestSyntheticDisplayAdapter
from vr.quest_control import QuestService, SubprocessCommandRunner
from vr.refresh_verification import QuestRefreshCoordinator
from vr.vr_device import VRDeviceFacade

from eeg.app_runtime.shared import (
    DEFAULT_MAX_WS_CLIENTS,
    DEFAULT_POLL_INTERVAL_S,
    logger,
)
from eeg.app_runtime.ws_manager import WSClientManager
from eeg.app_runtime.stream_service import EEGStreamService
from eeg.app_runtime.protocol_bridge import AppProtocolRuntime, ProtocolAckRouter

async def eeg_connect(owner, *, serial_port: str | None = None, selected_by: str | None = None,
                      request_id: str | None = None):
    """THE one EEG activation: the side-panel Real and Pre-run "Connect both
    devices" (POST /api/devices/eeg/mode) and the flight-deck Connect (POST
    /api/devices/eeg/activate) all start the board here (Session 13d)."""
    return await owner._device_facade("eeg").activate(
        serial_port=serial_port, selected_by=selected_by, request_id=request_id
    )


#: Reconnects that are part of an automatic recovery (Off then Real): they do not end a
#: held stream's pause (D-163); every other Off -- the side-panel EEG Off, the page's
#: "Release the board now" -- releases a held board early and ends its 2 h timer.
AUTOMATIC_RECONNECT_SELECTORS = frozenset({"campaign_auto_retry", "stream_loss_retry"})
STREAM_LOSS_RELEASE_SELECTOR = "stream_loss_released"


async def eeg_release(owner, *, selected_by: str | None = None, request_id: str | None = None):
    """THE one EEG release: the side-panel Off and the flight-deck Disconnect
    (both POST /api/devices/eeg/mode off). Cancels a task-owned impedance check,
    then stops the stream and releases the native session explicitly
    (BrainFlowManager._safe_release; the retained BoardShim is kept).

    D-163 / pm341: this is also the page's "Release the board now": a board held by
    a paused campaign, collection or aborted plain Run is released here at once, and
    the hold and its 2 h timer end (``StreamHold.released_elsewhere``)."""
    await owner._cancel_eeg_impedance_tasks()
    result = await owner._device_facade("eeg").select_mode(
        DeviceMode.OFF, selected_by=selected_by, request_id=request_id
    )
    if selected_by not in AUTOMATIC_RECONNECT_SELECTORS:
        hold = getattr(owner, "_eeg_stream_hold", None)
        if hold is not None and hasattr(hold, "released_elsewhere"):
            reason = "stream_loss" if selected_by == STREAM_LOSS_RELEASE_SELECTOR else "eeg_off"
            hold.released_elsewhere(reason)
    return result


#: plan A1 (pm339 Q7): the automatic reconnects after a stream loss with no Run
#: active: at 10 s and at 30 s after the loss (waits between them), then the board is
#: released. Retry timing is the PM's ruling, not a QC threshold.
STREAM_LOSS_RETRY_WAITS_S: tuple[float, ...] = (10.0, 20.0)
STREAM_LOST_TEXT = "EEG stream lost: the board stopped sending data."
STREAM_LOSS_RETRYING_TEMPLATE = STREAM_LOST_TEXT + " Reconnecting automatically (attempt {n} of {of})."
STREAM_LOSS_RELEASED_TEXT = (
    "EEG not connected: the board stopped sending data and {of} automatic reconnects did not bring "
    "it back, so the board was released. Check that the board is switched on and the dongle is "
    "plugged in, then set EEG to Real."
)
STREAM_LOST_NEXT_STEP_TEXT = (
    STREAM_LOST_TEXT + " Set EEG to Off, check that the board is switched on and the dongle is "
    "plugged in, then set EEG to Real."
)


async def release_eeg_after_stream_loss(owner) -> None:
    """THE one release after a stream loss the app could not recover (plan A1): EEG Off
    through ``request_device_mode`` with ``selected_by="stream_loss_released"``, so a
    held board's hold ends as ``stream_loss`` (:func:`eeg_release`). Used by
    :class:`StreamLossReconnect` and, after a campaign or Main retry gives up on a
    stream loss (pm343), by the live executors. Raises what the request raises."""

    await owner.request_device_mode("eeg", "off", selected_by=STREAM_LOSS_RELEASE_SELECTOR)


async def reconnect_eeg_off_then(owner, target: str, *, selected_by: str) -> None:
    """THE one automatic EEG reconnect (eeg-review F3): EEG Off, then ``target``
    ("real" or "emulator"), through ``request_device_mode``, under
    ``owner.eeg_reconnect_lock`` so the campaign retry's reconnect
    (``CampaignAutoRecovery._reconnect_eeg``) and the stream-loss reconnect
    (``StreamLossReconnect``) never run together. Raises what the requests raise."""

    lock = getattr(owner, "eeg_reconnect_lock", None)
    if not isinstance(lock, asyncio.Lock):
        lock = None

    async def run() -> None:
        await owner.request_device_mode("eeg", "off", selected_by=selected_by)
        await owner.request_device_mode("eeg", target, selected_by=selected_by)

    if lock is None:
        await run()
        return
    async with lock:
        await run()


def eeg_connection_summary(device_state, *, stream: dict | None = None) -> dict:
    """Plain "Real, connected" / "Real, not connected: <reason>. <fix>" for the side panel.

    ``stream`` (plan A1): ``device_state_payload()["eeg_stream"]``; a lost stream is
    never "connected", and the automatic reconnect's state gives the line."""
    data = device_state.to_dict() if hasattr(device_state, "to_dict") else dict(device_state)
    connected = (data.get("active_source") == "hardware" and data.get("lifecycle_status") == "active"
                 and bool(data.get("connected")))
    reconnect = (stream or {}).get("reconnect") or {}
    if reconnect.get("state") == "retrying" and reconnect.get("message"):
        return {"connected": False, "stream_lost": True, "message": str(reconnect["message"])}
    if connected and (stream or {}).get("lost"):
        return {"connected": False, "stream_lost": True, "message": STREAM_LOST_NEXT_STEP_TEXT}
    if not connected and reconnect.get("state") == "released" and reconnect.get("message"):
        return {"connected": False, "stream_lost": True, "message": str(reconnect["message"])}
    if connected:
        port = data.get("hardware_identifier")
        return {"connected": True, "message": f"Real, connected ({port})" if port else "Real, connected"}
    if data.get("last_error"):
        reason = str(data["last_error"])
    elif data.get("available") is False or not data.get("hardware_identifier"):
        reason = "no OpenBCI dongle was found on any serial port"
    else:
        reason = f"the board is {data.get('lifecycle_status') or 'not active'}"
    return {
        "connected": False,
        "message": (
            f"Real, not connected: {reason}. Plug in the dongle and switch the board on, "
            "then press Real again (or Connect on the EEG flight deck)."
        ),
    }


def eeg_stream_payload(owner) -> dict:
    """The stream-loss latch, the automatic reconnect (plan A1) and a held board's
    2 h release (D-163), with the side-panel line built from them. Works on a bare
    owner (no ``bfm``: no latch, ``lost`` False)."""

    stream: dict = {"lost": bool(getattr(getattr(owner, "bfm", None), "stream_loss_detected", False))}
    reconnect = getattr(owner, "stream_loss_reconnect", None)
    if reconnect is not None and hasattr(reconnect, "status"):
        stream["reconnect"] = reconnect.status()
    hold = getattr(owner, "_eeg_stream_hold", None)
    if hold is not None and hasattr(hold, "status"):
        stream["hold"] = hold.status()
    device = getattr(owner, "eeg_device", None)
    if device is not None and getattr(owner, "bfm", None) is not None:
        try:
            stream["connection"] = eeg_connection_summary(device.state, stream=stream)
        except Exception:  # noqa: BLE001 -- the summary is display only
            pass
    return stream


logger = logging.getLogger("eeg-vr-emi")


class StreamLossReconnect:
    """Plan A1 (pm339 Q7, pm341): the ONE owner of the automatic reconnect after a
    stream loss outside a Run.

    On the latch's edge (``BrainFlowManager.stream_loss_listeners``) with no Run
    active and no campaign or collection retry owning the board: reconnect (EEG Off
    then the same source, as ``CampaignAutoRecovery._reconnect_eeg`` does) at 10 s and
    at 30 s after the loss; if neither brings the stream back, request EEG Off
    (``selected_by="stream_loss_released"``) and say "EEG not connected" with the next
    step. Never during a Run (the stream service stops the Run; the campaign's own
    retry owns that reconnect). Stops at once if the operator changes the EEG
    selection meanwhile. A campaign retry's reconnect and this one never run together:
    both take ``state.eeg_reconnect_lock``. A board switched off or a dongle pulled
    never recovers by itself (SIGNATURES.md S1.6), so two retries are enough.
    """

    def __init__(self, state, *, waits_s=STREAM_LOSS_RETRY_WAITS_S, sleep=None, clock=None) -> None:
        import time as _time

        self.state = state
        self.waits_s = tuple(float(w) for w in waits_s)
        self.sleep = sleep or asyncio.sleep
        self.clock = clock or _time.time
        self.task: asyncio.Task | None = None
        self._status: dict = {"state": "idle", "attempt": 0, "of": len(self.waits_s), "message": None, "at": None}
        #: callables returning True while a campaign or collection retry owns the board
        #: (registered by the campaign routes).
        self.owned_elsewhere: list[Callable[[], bool]] = []

    def status(self) -> dict:
        return dict(self._status)

    def _set(self, state: str, *, attempt: int | None = None, message: str | None = None) -> None:
        self._status = {
            "state": state,
            "attempt": int(self._status.get("attempt") or 0) if attempt is None else int(attempt),
            "of": len(self.waits_s),
            "message": message,
            "at": float(self.clock()),
        }
        push = getattr(self.state, "_push_eeg_state", None)
        if callable(push):
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                loop = None
            if loop is not None:
                loop.create_task(push("stream_loss_reconnect"))

    def _run_active(self) -> bool:
        active = getattr(self.state, "_protocol_active", None)
        try:
            return bool(active()) if callable(active) else False
        except Exception:  # noqa: BLE001 -- unknown: do not reconnect
            return True

    def _other_owner(self) -> bool:
        for check in list(self.owned_elsewhere):
            try:
                if check():
                    return True
            except Exception:  # noqa: BLE001 -- unknown: leave it to that owner
                return True
        return False

    def _revision(self):
        device = getattr(self.state, "eeg_device", None)
        return getattr(getattr(device, "state", None), "selection_revision", None)

    def _healthy(self) -> bool:
        bfm = getattr(self.state, "bfm", None)
        return bool(getattr(bfm, "is_streaming", False)) and not bool(getattr(bfm, "stream_loss_detected", False))

    def on_loss_edge(self, _edge: dict | None = None) -> None:
        if self.task is not None and not self.task.done():
            return
        if self._run_active() or self._other_owner():
            self._set("lost", attempt=0, message=STREAM_LOST_NEXT_STEP_TEXT)
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        self.task = loop.create_task(self.run(), name="eeg-stream-loss-reconnect")

    async def _reconnect(self, target: str) -> bool:
        try:
            await reconnect_eeg_off_then(self.state, target, selected_by="stream_loss_retry")
            return self._healthy()
        except Exception as exc:  # noqa: BLE001 -- a failed attempt, recorded
            logger.warning("EEG stream-loss reconnect failed: %s: %s", type(exc).__name__, exc)
            return False

    async def run(self) -> dict:
        target = "emulator" if getattr(getattr(self.state, "bfm", None), "is_emulator", False) else "real"
        revision = self._revision()
        total = len(self.waits_s)
        for number, wait in enumerate(self.waits_s, start=1):
            self._set("retrying", attempt=number, message=STREAM_LOSS_RETRYING_TEMPLATE.format(n=number, of=total))
            await self.sleep(wait)
            if self._revision() != revision:
                self._set("operator_changed", message=None)  # the operator chose; nothing more
                return self.status()
            if self._run_active() or self._other_owner():
                self._set("lost", message=STREAM_LOST_NEXT_STEP_TEXT)
                return self.status()
            if self._healthy():
                self._set("recovered", message=None)
                return self.status()
            ok = await self._reconnect(target)
            revision = self._revision()  # our own change is not the operator's
            if ok:
                self._set("recovered", message=None)
                return self.status()
        try:
            await release_eeg_after_stream_loss(self.state)
        except Exception as exc:  # noqa: BLE001 -- still say so; the next step is the same
            logger.error("EEG stream-loss release failed: %s: %s", type(exc).__name__, exc)
        self._set("released", message=STREAM_LOSS_RELEASED_TEXT.format(of=total))
        return self.status()


class AppState:
    """
    Container for shared application services.
    
    Instantiates and wires together all sub-components and global singletons.
    """

    def __init__(
        self,
        *,
        display_sample_rate_hz: float = DEFAULT_UI_DISPLAY_SAMPLE_RATE_HZ,
        poll_interval_s: float = DEFAULT_POLL_INTERVAL_S,
        max_ws_clients: int = DEFAULT_MAX_WS_CLIENTS,
        research_export_capacity_provider: Callable[[Path], int] | None = None,
        runtime_root: str | Path = ".w",
    ) -> None:
        """
        Initialize and construct the global application state and services.

        Parameters
        ----------
        display_sample_rate_hz : float, optional
            Base sample rate for the UI.
        poll_interval_s : float, optional
            Interval for background hardware polling.
        max_ws_clients : int, optional
            Max concurrent WebSocket connections.
        research_export_capacity_provider : callable, optional
            Explicit composition boundary for export disk preflight. Production
            leaves this unset so the exporter reads host capacity.
        runtime_root : path, optional
            Where the testing/validation services keep their state. Defaults
            to the live, cwd-relative ``.w``; the synthetic harness's private
            session passes a throwaway directory so it never reaches ``.w``.
        """
        # eeg/app_runtime/state.py -> parents[0]=app_runtime, [1]=eeg, [2]=repo root.
        # AUD15-11: this was parents[1] (== eeg/) before the move-only split put
        # this module one level deeper (eeg/app_runtime/ instead of eeg/); fixed
        # to parents[2] so capture_backend_boot_identity resolves the real repo
        # root, not eeg/, when it reads git source identity.
        repository_root = Path(__file__).resolve().parents[2]
        self.backend_boot_identity = capture_backend_boot_identity(repository_root)
        self.operational_notifications = OperationalNotificationService()
        self.bfm = BrainFlowManager()
        # plan A1: one reconnect at a time (the stream-loss reconnect and a campaign
        # retry's reconnect), and the one owner of the stream-loss reconnect.
        self.eeg_reconnect_lock = asyncio.Lock()
        self.stream_loss_reconnect = StreamLossReconnect(self)
        self.bfm.stream_loss_listeners.append(self.stream_loss_reconnect.on_loss_edge)
        self.ws_mgr = WSClientManager(max_clients=max_ws_clients)
        self.quest = QuestService(SubprocessCommandRunner())
        self.experiment1_study_state = Experiment1StudyState()
        self.acquisition_purpose = AcquisitionPurposeController(
            study_state=self.experiment1_study_state
        )
        # holds at
        # most one frozen SessionManifest per session, per
        # eeg/arm_sequence.py -- the seam POST /api/arm freezes into on an
        # all-green Arm, and Resume/Restart read/clear. In-memory only
        # (durable persistence of the manifest is a separate, later concern -- see
        # eeg/arm_sequence.py's own SessionManifestStore docstring).
        self.arm_manifest_store = SessionManifestStore()
        # (fix round) ARM-03's 3-full-press retry
        # budget must persist across separate POST /api/arm calls -- held
        # here alongside arm_manifest_store above for the same reason (a
        # per-request/per-call object cannot remember anything across
        # presses). eeg/routes_arm.py resets this on a successful Arm and
        # on Restart clearing the manifest.
        self.arm_attempt_budget = ArmAttemptBudget()
        self.frozen_allocation = FrozenAllocationRuntime()
        self.attempt_registry = AttemptRegistry(study_state=self.experiment1_study_state)
        self.research_export_capacity_provider = research_export_capacity_provider
        self.protocols = ProtocolRunManager(
            allocation_runtime=self.frozen_allocation,
            attempt_registry=self.attempt_registry,
            purpose_controller=self.acquisition_purpose,
            # P7b: in-Run manifest rewrites leave the event loop.
            manifest_writer=OrderedManifestWriter(),
        )
        # M1 item 4: every attempt-backed Run records the headset identity.
        from eeg.headset_session import headset_identity_snapshot

        self.protocols.headset_identity_provider = lambda: headset_identity_snapshot(self)
        self.emulator_test_data = EmulatorTestDataRecorder(data_dir=self.protocols.base_dir)
        self.operator_gate = ProtocolOperatorGateManager()
        self.bfm.protocol_recording_service = self.protocols
        self.bfm.emulator_test_data_recorder = self.emulator_test_data
        self.protocol_ack_router = ProtocolAckRouter()
        self.protocol_runtime = AppProtocolRuntime(
            ws_manager=self.ws_mgr,
            quest=self.quest,
            board_manager=self.bfm,
            ack_router=self.protocol_ack_router,
        )
        self.protocol_conductor = ProtocolConductor(self.protocols, self.bfm, self.protocol_runtime, self.operator_gate)
        # the orphan-Run watchdog runs on the application loop bound at
        # app start; its overrun margin is ORPHAN_RUN_OVERRUN_MARGIN_S.
        self.protocol_conductor.orphan_watchdog.loop_provider = self._resolve_event_loop
        self._background_tasks: set[asyncio.Task] = set()
        # (OBCI_58 defect A) the application event loop, bound at app
        # start (main.py lifespan) and again by every Run start
        # (protocol_start_service._start_run_off_the_loop), so a recording-
        # integrity failure reported on the writer thread can still schedule
        # the Run stop on the loop. AppState is built at import time, before
        # any loop runs, so it cannot be captured here.
        self._event_loop: asyncio.AbstractEventLoop | None = None
        self.protocols.integrity_failure_callback = self._on_protocol_integrity_failure
        self.stream = EEGStreamService(
            self.bfm,
            self.ws_mgr,
            display_sample_rate_hz=display_sample_rate_hz,
            poll_interval_s=poll_interval_s,
            emulator_test_recorder=self.emulator_test_data,
            protocol_manager=self.protocols,
        )
        self._device_state_revision = 0
        self._device_state_lock = asyncio.Lock()
        self.eeg_device = EEGDeviceFacade(
            self.bfm,
            self.stream,
            availability_detector=find_openbci_port,
            state_callback=self._on_device_state_change,
        )
        self.protocol_runtime.data_root = self.protocols.base_dir
        self.protocol_runtime.device_state_reconciler = self.eeg_device.reconcile_after_external_stop
        self.vr_device = VRDeviceFacade(
            self.quest,
            state_callback=self._on_device_state_change,
        )
        self.synthetic_display_adapter = QuestSyntheticDisplayAdapter(
            self.quest, self.bfm, self.vr_device
        )
        self.refresh_coordinator = QuestRefreshCoordinator(
            quest_service=self.quest,
            vr_device=self.vr_device,
            ws_manager=self.ws_mgr,
            protocol_manager=self.protocols,
            synthetic_display_adapter=self.synthetic_display_adapter,
        )
        self.protocol_runtime.synthetic_display_adapter = self.synthetic_display_adapter
        self.protocol_runtime.refresh_coordinator = self.refresh_coordinator
        self.sessions = SandboxSessionManager()
        self.markers = SandboxMarkerService(self.bfm, self.sessions)
        self.latest_vr_telemetry: Optional[dict] = None
        from eeg.testing import TestingCampaignService
        from eeg.testing.cyton_aux_probe import CytonAuxProbeService
        from eeg.testing.cyton_sd_production_contract import CytonSDProductionContractService
        from eeg.testing.technical_workflows import TechnicalValidationWorkflowService
        from eeg.testing.cyton_daisy_timing_collector import CytonDaisyTimingCollector
        from eeg.testing.clock_timing_information import (
            ClockTimingInformationCollector,
            ClockTimingInformationStore,
        )
        from eeg.investigator_validation import InvestigatorValidationService

        async def broadcast_testing_event(payload: dict) -> None:
            await self.ws_mgr.broadcast(json.dumps(payload))

        self.testing_campaigns = TestingCampaignService(
            workspace_root=Path(runtime_root),
            production_data_root=self.attempt_registry.data_root,
            broadcaster=broadcast_testing_event,
            live_signature_root=Path(runtime_root) / "investigator_validation",
        )
        self.cyton_aux_probe = CytonAuxProbeService(Path(runtime_root) / "cyton_aux_probe")
        self.cyton_sd_production_contract = CytonSDProductionContractService(
            Path(runtime_root) / "cyton_sd_production_contract",
            board_manager=self.bfm,
            stream_service=self.stream,
            repository_root=repository_root,
            backend_boot_identity=self.backend_boot_identity,
            notifier=self.operational_notifications,
        )
        self.technical_validation_workflows = TechnicalValidationWorkflowService(
            Path(runtime_root) / "technical_validation_workflows",
            data_root=self.attempt_registry.data_root,
        )
        # D-WALK-1: a timing-check start is matched to its open record in this store.
        self.protocols.technical_workflow_store = self.technical_validation_workflows
        self.cyton_daisy_timing_collector = CytonDaisyTimingCollector(
            self.technical_validation_workflows,
            protocol_manager=self.protocols,
            board_manager=self.bfm,
            stream_service=self.stream,
            run_start_state=self,
        )
        # pm235: the separate 10-minute clock-timing INFORMATION recording, in its own
        # store (never listed or selected as a timing check).
        self.clock_timing_information_workflows = ClockTimingInformationStore(
            Path(runtime_root) / "clock_timing_information_workflows",
            data_root=self.attempt_registry.data_root,
        )
        self.protocols.information_workflow_store = self.clock_timing_information_workflows
        self.clock_timing_information_collector = ClockTimingInformationCollector(
            self.clock_timing_information_workflows,
            protocol_manager=self.protocols,
            board_manager=self.bfm,
            run_start_state=self,
        )
        self.investigator_validation = InvestigatorValidationService(
            Path(runtime_root) / "investigator_validation",
        )
        self.investigator_validation.result_resolver = (
            self.technical_validation_workflows.result_authority
        )
        self.technical_validation_workflows.investigator_validation = (
            self.investigator_validation
        )
        self.protocols.investigator_validation = self.investigator_validation
        self.protocols.approved_stabilization_provider = (
            self.investigator_validation.approved_refresh_stabilization_duration
        )

    def bind_event_loop(self, loop: asyncio.AbstractEventLoop | None = None) -> None:
        """Record the application event loop; call it on the loop."""

        self._event_loop = loop if loop is not None else asyncio.get_running_loop()

    def _resolve_event_loop(self) -> asyncio.AbstractEventLoop | None:
        """The bound application loop if it can still take a callback, else None."""

        loop = self._event_loop
        if loop is None or loop.is_closed() or not loop.is_running():
            return None
        return loop

    def _on_protocol_integrity_failure(self, reason: str) -> None:
        """Stop the Run after a recording-integrity failure, from ANY thread.

        ``RecordingIntegrityWriter._fail`` calls this on the writer (or stream)
        thread when the writer was opened off the loop (the start
        worker). ``asyncio.create_task`` cannot be used there: it needs a
        running loop in the calling thread, and in OBCI_58 it raised, the error
        was swallowed and ``ProtocolConductor.stop`` was never awaited, so the
        Run never ended and the card was never closed. The stop is now handed
        to the bound application loop with ``call_soon_threadsafe``. If no loop
        can take it, that is logged at ERROR, recorded in the Run's host
        events, and the Run is ended aborted on a dedicated thread (fail
        closed; that fallback cannot run the conductor's physical SD close).
        That fallback is never expected in production: the lifespan and every
        Run start bind the loop, so it is reached only if the loop has already
        closed (shutdown) or was never bound (a non-server composition).
        """

        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        loop = self._resolve_event_loop()
        # Review: schedule directly only on the bound application loop (or
        # when none is bound, on the loop we are already running on). A
        # different thread's own loop may end and take the stop task with it.
        if running is not None and (running is loop or loop is None):
            self._schedule_integrity_stop(reason)
            return
        error: BaseException
        if loop is not None:
            try:
                loop.call_soon_threadsafe(self._schedule_integrity_stop, reason)
                return
            except RuntimeError as exc:  # the loop closed between check and call
                error = exc
        else:
            error = RuntimeError("no running application event loop is bound")
        self._integrity_stop_not_scheduled(reason, error)

    def _schedule_integrity_stop(self, reason: str) -> None:
        """On the loop: start the lifecycle-owned integrity stop task."""

        self.create_background_task(
            self._run_integrity_stop(reason),
            name="protocol-integrity-stop",
        )

    async def _run_integrity_stop(self, reason: str) -> dict:
        logger.error("Recording integrity failure -- stopping the Run: %s", reason)
        # a Preparation timing recording's Run through its collector (eeg-review of PR #814, R2-1)
        from eeg.testing.cyton_daisy_timing_collector import stop_timing_recording_owning_run

        timing_stop = await stop_timing_recording_owning_run(self, ended_by=reason)
        if timing_stop is not None:
            return timing_stop
        return await self.protocol_conductor.stop(reason=reason)

    def _integrity_stop_not_scheduled(self, reason: str, error: BaseException) -> None:
        """Fail closed when the integrity stop cannot reach the loop.

        Never expected in production (see ``_on_protocol_integrity_failure``)
        a last resort that ends the Run aborted without the card close.
        """

        logger.error(
            "Recording integrity failure %r: the Run stop could not be scheduled on "
            "the application event loop (%s: %s); ending the Run aborted from "
            "this thread. The physical SD close (the conductor's) is NOT run.",
            reason,
            type(error).__name__,
            error,
        )
        protocols = self.protocols
        try:
            protocols.record_manifest_event(
                "recording_integrity_stop_not_scheduled",
                {
                    "reason": str(reason),
                    "error_type": type(error).__name__,
                    "message": str(error),
                    "fallback": "protocol_manager_stop_aborted_off_loop",
                    "physical_sd_close": "not_attempted_no_event_loop",
                },
            )
        except Exception as record_exc:
            logger.error(
                "Could not record recording_integrity_stop_not_scheduled: %s: %s",
                type(record_exc).__name__,
                record_exc,
            )
        if getattr(protocols, "active_run", None) is None:
            return
        board_manager = getattr(self.protocol_conductor, "board_manager", None) or self.bfm

        def fail_closed_stop() -> None:
            try:
                if getattr(protocols, "active_run", None) is None:
                    return
                protocols.stop(
                    board_manager=board_manager,
                    status="aborted",
                    abort_reason=f"{reason}; integrity_stop_not_scheduled",
                )
            except Exception:
                logger.error(
                    "Fail-closed Run abort after an unscheduled integrity stop also failed",
                    exc_info=True,
                )

        # Its own thread: the caller is usually the integrity writer's thread,
        # and ProtocolRunManager.stop joins that thread when it closes the
        # writer (a thread cannot join itself).
        threading.Thread(
            target=fail_closed_stop,
            name="protocol-integrity-fail-closed-stop",
            daemon=True,
        ).start()

    def create_background_task(self, coroutine, *, name: str) -> asyncio.Task:
        """Create a lifecycle-owned task whose failure is always observed."""

        task = asyncio.create_task(coroutine, name=name)
        self._background_tasks.add(task)

        def completed(finished: asyncio.Task) -> None:
            self._background_tasks.discard(finished)
            if finished.cancelled():
                return
            try:
                error = finished.exception()
            except asyncio.CancelledError:
                return
            if error is not None:
                logger.error("Background task %s failed: %s", finished.get_name(), error)

        task.add_done_callback(completed)
        return task

    async def _cancel_background_tasks(self) -> int:
        tasks = [task for task in self._background_tasks if not task.done()]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        return len(tasks)

    async def _cancel_eeg_impedance_tasks(self) -> int:
        """Finish rollback for task-owned impedance work before EEG release."""

        prefixes = ("hardware-impedance-", "emulated-impedance-")
        tasks = [
            task
            for task in getattr(self, "_background_tasks", set())
            if not task.done() and task.get_name().startswith(prefixes)
        ]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        return len(tasks)

    def device_state_payload(self) -> dict:
        return {
            "schema_version": "device_state.v1",
            "global_revision": int(self._device_state_revision),
            # Item A: this server process. The revisions restart at 0 with each server; a page
            # loaded before a restart takes a new boot id as a fresh revision guard
            # (static/modules/core/api_and_help.js applyAuthoritativeDeviceState).
            "boot_id": _page_snapshot.PROCESS_NONCE,
            # eeg-review F4: when this server started, so a page refuses a late answer of an older one.
            "boot_started_at": getattr(getattr(self, "backend_boot_identity", None), "backend_started_at_utc", None),
            "eeg": self.eeg_device.state.to_dict(),
            "vr": self.vr_device.state.to_dict(),
            # The server's own stream-loss latch, so the page never reads "already on Real"
            # for a board whose stream is dead.
            "eeg_stream": eeg_stream_payload(self),
            # Marker only (no ADB): the side panel shows "Real · prepared" /
            # "Real · not prepared" and a campaign-end/stop/failure restore.
            "headset": self._headset_marker_state(),
        }

    async def _push_eeg_state(self, reason: str) -> None:
        try:
            await self._on_device_state_change("eeg", self.eeg_device.state, reason)
        except Exception:  # noqa: BLE001 -- display only
            logger.exception("EEG device state push failed")

    def _headset_marker_state(self) -> dict:
        from eeg.headset_session import headset_marker_state

        return headset_marker_state(getattr(self, "quest", None))

    async def _on_device_state_change(self, device: str, _device_state, reason: str) -> None:
        async with self._device_state_lock:
            self._device_state_revision += 1
            payload = {
                "type": "device_state.v1",
                "changed_device": str(device),
                "reason": str(reason),
                **self.device_state_payload(),
            }
        await self.ws_mgr.broadcast(json.dumps(payload))
        adapter = getattr(self, "synthetic_display_adapter", None)
        if adapter is not None and device in {"eeg", "vr"}:
            adapter.sync()

    def _device_facade(self, device: str):
        normalized = str(device or "").strip().lower()
        if normalized == "eeg":
            return self.eeg_device
        if normalized == "vr":
            return self.vr_device
        raise ValueError("device must be eeg or vr")

    def _protocol_active(self) -> bool:
        return bool(self.protocol_conductor.is_running() or self.protocols.active_run is not None)

    async def request_device_mode(
        self,
        device: str,
        selected_mode,
        *,
        selected_by: str | None = None,
        request_id: str | None = None,
        expected_revision: int | None = None,
    ) -> dict:
        facade = self._device_facade(device)
        mode = normalize_mode(selected_mode)
        current = facade.state
        if expected_revision is not None and int(expected_revision) != current.selection_revision:
            raise RuntimeError(
                f"Stale {device} selection revision {expected_revision}; current revision is {current.selection_revision}"
            )
        if self._protocol_active():
            if mode is DeviceMode.OFF:
                reason = f"Emergency {str(device).upper()} Off requested during active nonformal protocol"
                await self.protocol_conductor.stop(reason)
            elif mode is not current.selected_mode:
                raise RuntimeError("Device source changes are blocked while a protocol is active; select Off to abort safely")
            elif (
                str(device or "").strip().lower() == "eeg"
                and bool(getattr(getattr(self, "bfm", None), "stream_loss_detected", False))
            ):
                # A Connect on a stream-lost session opens a fresh board session (EEGDeviceFacade.activate);
                # never under a protocol that did not sequence it (review P2-1).
                raise RuntimeError(
                    "The EEG stream is lost while a protocol is active; a new board session is blocked. "
                    "Select Off to abort safely"
                )
        if str(device or "").strip().lower() == "vr":
            return await self._request_vr_mode_once(
                facade, mode, selected_by=selected_by, request_id=request_id
            )
        # EEG: the side panel is the board Connect / Disconnect, through the
        # SAME pair of functions as the flight deck (eeg_connect / eeg_release).
        if mode is DeviceMode.OFF:
            result = await eeg_release(self, selected_by=selected_by, request_id=request_id)
            return result.to_dict()
        result = await facade.select_mode(
            mode,
            selected_by=selected_by,
            request_id=request_id,
        )
        # EEG deliberately retains BrainFlowManager as the only BoardShim/serial
        # owner; this enters its existing activation path after selection. Real
        # with no detected port is never started (fail-closed): it reads
        # "Real, not connected" with the fix instead.
        if not (mode is DeviceMode.REAL and not result.hardware_identifier):
            result = await eeg_connect(
                self,
                serial_port=result.hardware_identifier if mode is DeviceMode.REAL else None,
                selected_by=selected_by,
                request_id=f"{request_id}:activate" if request_id else None,
            )
        body = result.to_dict()
        if mode is DeviceMode.REAL:
            body["eeg_connection"] = eeg_connection_summary(result, stream=eeg_stream_payload(self))
        return body

    async def _request_vr_mode_once(self, facade, mode: DeviceMode, *, selected_by, request_id) -> dict:
        """an HTTP retry of the same press (same ``request_id``)
        that arrives while the first is still restoring or preparing the
        headset waits for that first answer instead of sending the headset
        commands a second time."""
        if not request_id:
            return await self._request_vr_mode(facade, mode, selected_by=selected_by, request_id=request_id)
        inflight = self.__dict__.setdefault("_vr_mode_requests_in_flight", {})
        key = str(request_id)
        if key in inflight:
            return dict(await asyncio.shield(inflight[key]))
        task = asyncio.ensure_future(
            self._request_vr_mode(facade, mode, selected_by=selected_by, request_id=request_id)
        )
        inflight[key] = task
        try:
            return await asyncio.shield(task)
        finally:
            if task.done():
                inflight.pop(key, None)
            else:
                task.add_done_callback(lambda _t: inflight.pop(key, None))

    async def _request_vr_mode(
        self,
        facade,
        mode: DeviceMode,
        *,
        selected_by: str | None,
        request_id: str | None,
    ) -> dict:
        """Session 13d: the side-panel VR switch is the headset Connect /
        Disconnect, through ``headset_session.change_headset_connection``
        -- the same function as the flight-deck buttons.

        * Leaving a source (Off / Emulator from Real; Off / Real from a prepared
          Emulator) restores the headset FIRST, then changes the mode. A failed
          restore is reported and stays restorable; Off (the emergency stop)
          still goes Off, any other change is refused so the headset that holds
          the preparation stays reachable for Disconnect.
        * Real (also Real pressed again) runs the Connect once the USB Quest is
          the active source; the answer is prepared only after the full read-back.
        Nothing is sent when no source is left and none is connected.
        """
        from eeg import headset_session
        from eeg.device_state import ActiveSource

        current = facade.state
        quest = getattr(self, "quest", None)
        connection: dict | None = None
        # A replayed request_id (an HTTP retry of the same press) is answered
        # from the facade's memory and sends nothing to the headset again.
        if request_id and str(request_id) in getattr(facade, "_request_ids", {}):
            quest = None
        if quest is not None and self._vr_source_needs_restore(current, mode, quest):
            connection = await headset_session.change_headset_connection(self, "disconnect")
            if not connection.get("restored") and mode is not DeviceMode.OFF:
                return {
                    **current.to_dict(),
                    "error": (
                        f"{connection.get('message') or 'headset not restored'}. The VR source was not "
                        "changed. Press Disconnect headset to try again, or select Off."
                    ),
                    "refused": True,
                    "headset_connection": connection,
                    "headset": headset_session.headset_marker_state(quest),
                }
        result = await facade.select_mode(mode, selected_by=selected_by, request_id=request_id)
        if (
            quest is not None
            and mode is DeviceMode.REAL
            and result.active_source is ActiveSource.HARDWARE
            and result.lifecycle_status.value == "active"
        ):
            connection = await headset_session.change_headset_connection(self, "connect")
        body = result.to_dict()
        if connection is not None:
            body["headset_connection"] = connection
        if quest is not None:
            body["headset"] = headset_session.headset_marker_state(quest)
        return body

    @staticmethod
    def _vr_source_needs_restore(current, mode: DeviceMode, quest) -> bool:
        """Does leaving ``current`` for ``mode`` have a headset to restore?
        Real always does (like the flight-deck Disconnect); a source switch away
        from the Emulator only when it was prepared; no source, nothing."""
        from eeg.device_state import ActiveSource

        source = current.active_source
        if source is ActiveSource.HARDWARE:
            return mode is not DeviceMode.REAL
        if source is ActiveSource.EMULATOR and mode is not DeviceMode.EMULATOR:
            try:
                return bool(quest.preparation.is_prepared())
            except Exception:  # noqa: BLE001 -- no readable marker: nothing to restore
                return False
        return False

    async def activate_eeg_device(
        self,
        *,
        serial_port: str | None = None,
        selected_by: str | None = None,
        request_id: str | None = None,
        expected_revision: int | None = None,
    ) -> dict:
        if self._protocol_active():
            raise RuntimeError("New EEG activation is blocked while a protocol is active")
        if expected_revision is not None and int(expected_revision) != self.eeg_device.state.selection_revision:
            raise RuntimeError(
                f"Stale EEG selection revision {expected_revision}; current revision is "
                f"{self.eeg_device.state.selection_revision}"
            )
        state = await eeg_connect(
            self,
            serial_port=serial_port,
            selected_by=selected_by,
            request_id=request_id,
        )
        return state.to_dict()

    async def shutdown(self) -> dict:
        """
        Cleanly shut down all services and tasks managed by the application state.

        Parameters
        ----------
        None

        Returns
        -------
        None
        """
        await self.testing_campaigns.shutdown()
        await self.cyton_daisy_timing_collector.shutdown()
        await self.clock_timing_information_collector.shutdown()
        aux_task = self.cyton_aux_probe._task
        if aux_task is not None and not aux_task.done():
            self.cyton_aux_probe.request_stop()
            try:
                await asyncio.wait_for(asyncio.shield(aux_task), timeout=10.0)
            except asyncio.TimeoutError:
                aux_task.cancel()
                await asyncio.gather(aux_task, return_exceptions=True)
        if self.protocol_conductor.is_running():
            await self.protocol_conductor.stop("Server shutdown")
        if self.protocols.active_run is not None:
            self.protocols.stop(board_manager=self.bfm, status="aborted", abort_reason="Server shutdown")
        # P7b: no manifest bytes left queued on the writer thread (stop already
        # drains; this covers a write made after it). A kept failure is logged.
        try:
            await asyncio.to_thread(self.protocols.drain_manifest_writes)
        except Exception:
            logger.exception("A queued Run manifest write failed before shutdown")
        await self.protocols.sd_ingest.close()
        stopped_session = self.sessions.stop(status="ABORTED")
        if stopped_session is not None:
            self.markers.stop_session(stopped_session, "ABORTED")
        # restore the headset after the Run/conductor have stopped, with the
        # Quest service (and its ADB runner) still alive. Fail-soft.
        from eeg.headset_session import restore_headset

        # Only the LIVE server owns the shared headset marker (set by main.py's
        # lifespan); a throwaway Testing / CLI session never restores it.
        if getattr(self, "owns_headset", False):
            await asyncio.to_thread(restore_headset, getattr(self, "quest", None), "shutdown")
        await self.refresh_coordinator.shutdown()
        cancelled_background_tasks = await self._cancel_background_tasks()
        # Per-client WebSocket senders and pending closes (bounded wait).
        await self.ws_mgr.shutdown()
        eeg_state = await self.eeg_device.shutdown()
        vr_state = await self.vr_device.shutdown()
        notifier = getattr(self, "operational_notifications", None)
        if notifier is not None:
            notifier.shutdown()
        return {
            "status": "error"
            if eeg_state.last_error or vr_state.last_error
            else "stopped",
            "eeg": eeg_state.to_dict(),
            "vr": vr_state.to_dict(),
            "cancelled_background_tasks": cancelled_background_tasks,
        }
