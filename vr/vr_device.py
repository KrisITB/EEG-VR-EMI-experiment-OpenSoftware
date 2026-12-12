"""Explicit VR selection facade and Quest operation classification."""

from __future__ import annotations

import asyncio
import uuid
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from enum import Enum

from eeg.device_state import (
    ActiveSource,
    DeviceMode,
    DeviceRuntimeState,
    LifecycleStatus,
    normalize_mode,
    utc_now_iso,
)


class QuestOperationClass(str, Enum):
    DISCOVERY = "discovery"
    READ_ONLY_STATUS = "read_only_status"
    ACTIVE_CONTROL = "active_control"
    MUTATING_CONFIGURATION = "mutating_configuration"


QUEST_OPERATION_CLASSES = {
    "adb_status": QuestOperationClass.DISCOVERY,
    "link_status": QuestOperationClass.DISCOVERY,
    "inject_link_fault": QuestOperationClass.MUTATING_CONFIGURATION,
    "emulator_status": QuestOperationClass.DISCOVERY,
    "vr_telemetry": QuestOperationClass.READ_ONLY_STATUS,
    "power_status": QuestOperationClass.READ_ONLY_STATUS,
    "brightness_status": QuestOperationClass.READ_ONLY_STATUS,
    "refresh_rate_status": QuestOperationClass.READ_ONLY_STATUS,
    "vr_focus_status": QuestOperationClass.READ_ONLY_STATUS,
    "screenshot": QuestOperationClass.READ_ONLY_STATUS,
    "enter_immersive": QuestOperationClass.ACTIVE_CONTROL,
    "continue_without_tracking": QuestOperationClass.ACTIVE_CONTROL,
    "stop_browser": QuestOperationClass.ACTIVE_CONTROL,
    "set_refresh_rate": QuestOperationClass.MUTATING_CONFIGURATION,
    "set_brightness": QuestOperationClass.MUTATING_CONFIGURATION,
    "restart_adb": QuestOperationClass.MUTATING_CONFIGURATION,
    "connect_headset": QuestOperationClass.MUTATING_CONFIGURATION,
    "wake": QuestOperationClass.MUTATING_CONFIGURATION,
    "sleep": QuestOperationClass.MUTATING_CONFIGURATION,
    "disable_link": QuestOperationClass.MUTATING_CONFIGURATION,
    "enable_link": QuestOperationClass.MUTATING_CONFIGURATION,
    "link_diagnostics": QuestOperationClass.READ_ONLY_STATUS,
}


class DeviceOperationUnavailable(RuntimeError):
    pass


StateCallback = Callable[[str, DeviceRuntimeState, str], Awaitable[None]]


class VRDeviceFacade:
    def __init__(self, quest_service, *, state_callback: StateCallback | None = None) -> None:
        self.quest_service = quest_service
        self._state_callback = state_callback
        self._lock = asyncio.Lock()
        self._request_ids: OrderedDict[str, tuple[str, str]] = OrderedDict()
        self._last_adb_status: dict | None = None
        self._state = DeviceRuntimeState(
            device="vr",
            available=None,
            capabilities={
                "selection_activates_source": True,
                "adb_discovery": True,
                "synthetic_headset": True,
                "immersive_control": True,
            },
        )

    @property
    def state(self) -> DeviceRuntimeState:
        return self._state

    @property
    def last_adb_status(self) -> dict | None:
        return dict(self._last_adb_status) if self._last_adb_status is not None else None

    @staticmethod
    def operation_class(operation: str) -> QuestOperationClass:
        try:
            return QUEST_OPERATION_CLASSES[str(operation)]
        except KeyError as exc:
            raise ValueError(f"Unclassified Quest operation: {operation}") from exc

    def require_operation(self, operation: str) -> QuestOperationClass:
        category = self.operation_class(operation)
        mode = self._state.selected_mode
        if mode is DeviceMode.OFF and category is not QuestOperationClass.DISCOVERY:
            raise DeviceOperationUnavailable(f"VR is Off; {operation} requires an active VR selection")
        if mode is DeviceMode.REAL and self._state.active_source is not ActiveSource.HARDWARE:
            if category is not QuestOperationClass.DISCOVERY:
                raise DeviceOperationUnavailable(f"VR Real is not available; {operation} cannot run")
        return category

    async def _publish(self, reason: str) -> None:
        if self._state_callback is not None:
            await self._state_callback("vr", self._state, reason)

    def _remember_request(self, request_id: str | None, mode: DeviceMode) -> bool:
        if not request_id:
            return False
        key = str(request_id)
        signature = ("select", mode.value)
        previous = self._request_ids.get(key)
        if previous is not None:
            if previous != signature:
                raise ValueError("request_id cannot be reused for a different device action")
            return True
        self._request_ids[key] = signature
        while len(self._request_ids) > 256:
            self._request_ids.popitem(last=False)
        return False

    def _begin_transition(self, mode: DeviceMode, selected_by: str | None) -> str:
        now = utc_now_iso()
        transition_id = str(uuid.uuid4())
        changed = mode is not self._state.selected_mode
        self._state = self._state.updated(
            selected_mode=mode,
            selection_revision=self._state.selection_revision + (1 if changed else 0),
            transition_revision=self._state.transition_revision + 1,
            transition_id=transition_id,
            selected_at=now if changed or self._state.selected_at is None else self._state.selected_at,
            selected_by=selected_by if changed or selected_by else self._state.selected_by,
            transition_started_at=now,
            last_error=None,
        )
        return transition_id

    def _current_transition(self, transition_id: str) -> bool:
        return self._state.transition_id == transition_id

    async def select_mode(
        self,
        selected_mode: DeviceMode | str,
        *,
        selected_by: str | None = None,
        request_id: str | None = None,
    ) -> DeviceRuntimeState:
        mode = normalize_mode(selected_mode)
        async with self._lock:
            if self._remember_request(request_id, mode):
                return self._state
            if mode is self._state.selected_mode and (
                (mode is DeviceMode.OFF and self._state.active_source is ActiveSource.NONE)
                or (mode is DeviceMode.EMULATOR and self._state.active_source is ActiveSource.EMULATOR)
                or (mode is DeviceMode.REAL and self._state.active_source is ActiveSource.HARDWARE)
            ):
                return self._state

            transition_id = self._begin_transition(mode, selected_by)
            self._state = self._state.updated(
                lifecycle_status=LifecycleStatus.STOPPING
                if self._state.active_source is not ActiveSource.NONE
                else LifecycleStatus.STARTING
            )
            await self._publish("transition_start")
            try:
                previous_source = self._state.active_source
                if previous_source is ActiveSource.EMULATOR and mode is not DeviceMode.EMULATOR:
                    self.quest_service.set_emulator(False)
                    self.quest_service.clear_experiment1_usb_target()
                    self._state = self._state.updated(
                        active_source=ActiveSource.NONE,
                        connected=False,
                        emulated=False,
                        hardware_identifier=None,
                    )
                elif previous_source is ActiveSource.HARDWARE and mode is not DeviceMode.REAL:
                    # Real ADB ownership is command-scoped; no new headset command
                    # is needed to release application ownership.
                    self._state = self._state.updated(
                        active_source=ActiveSource.NONE,
                        connected=False,
                        emulated=False,
                        hardware_identifier=None,
                    )
                    self.quest_service.clear_experiment1_usb_target()
                if mode is DeviceMode.OFF:
                    self.quest_service.clear_experiment1_usb_target()
                    if not self._current_transition(transition_id):
                        return self._state
                    self._state = self._state.updated(
                        active_source=ActiveSource.NONE,
                        lifecycle_status=LifecycleStatus.IDLE,
                        connected=False,
                        emulated=False,
                        hardware_identifier=None,
                        transition_started_at=None,
                        last_transition_at=utc_now_iso(),
                    )
                elif mode is DeviceMode.EMULATOR:
                    self.quest_service.clear_experiment1_usb_target()
                    result = self.quest_service.set_emulator(True)
                    if not self._current_transition(transition_id):
                        return self._state
                    identifier = result.get("serial") if isinstance(result, dict) else None
                    self._state = self._state.updated(
                        active_source=ActiveSource.EMULATOR,
                        lifecycle_status=LifecycleStatus.ACTIVE,
                        available=True,
                        connected=True,
                        emulated=True,
                        hardware_identifier=identifier or "SYNTH-QUEST2-USB",
                        transition_started_at=None,
                        last_transition_at=utc_now_iso(),
                    )
                else:
                    adb = await asyncio.to_thread(self.quest_service.adb_status)
                    self._last_adb_status = dict(adb) if isinstance(adb, dict) else None
                    if not self._current_transition(transition_id):
                        return self._state
                    target = self.quest_service.resolve_experiment1_usb_target(adb)
                    identifier = target.get("serial") if target.get("ready") is True else None
                    if identifier:
                        self.quest_service.bind_experiment1_usb_target(identifier)
                        self._state = self._state.updated(
                            active_source=ActiveSource.HARDWARE,
                            lifecycle_status=LifecycleStatus.ACTIVE,
                            available=True,
                            connected=True,
                            emulated=False,
                            hardware_identifier=identifier,
                            transition_started_at=None,
                            last_transition_at=utc_now_iso(),
                            last_error=None,
                        )
                    else:
                        self.quest_service.clear_experiment1_usb_target()
                        # A failed Real attempt is not an active source choice.
                        # Restore the neutral Off selection while retaining the
                        # failure explanation for the operator.
                        self._state = self._state.updated(
                            selected_mode=DeviceMode.OFF,
                            selection_revision=self._state.selection_revision + 1,
                            active_source=ActiveSource.NONE,
                            lifecycle_status=LifecycleStatus.IDLE,
                            available=False,
                            connected=False,
                            emulated=False,
                            hardware_identifier=None,
                            selected_at=utc_now_iso(),
                            transition_started_at=None,
                            last_transition_at=utc_now_iso(),
                            last_error=(
                                "Experiment-1 Real requires exactly one authorized USB Quest 2 "
                                f"({target.get('reason')}); VR returned to Off"
                            ),
                        )
            except Exception as exc:
                if mode is DeviceMode.REAL:
                    self.quest_service.clear_experiment1_usb_target()
                if self._current_transition(transition_id):
                    source = self._state.active_source
                    self._state = self._state.updated(
                        lifecycle_status=LifecycleStatus.ERROR,
                        connected=source is not ActiveSource.NONE,
                        emulated=source is ActiveSource.EMULATOR,
                        transition_started_at=None,
                        last_transition_at=utc_now_iso(),
                        last_error=str(exc),
                    )
                    await self._publish("transition_error")
                return self._state
            await self._publish("transition_complete")
            return self._state

    async def probe_availability(self) -> DeviceRuntimeState:
        async with self._lock:
            if self._state.selected_mode is DeviceMode.EMULATOR:
                return self._state
            adb = await asyncio.to_thread(self.quest_service.adb_status)
            self._last_adb_status = dict(adb) if isinstance(adb, dict) else None
            target = self.quest_service.resolve_experiment1_usb_target(adb)
            identifier = target.get("serial") if target.get("ready") is True else None
            bound = self.quest_service.bound_real_serial
            available = bool(identifier)
            changes = {"available": available}
            if self._state.selected_mode is DeviceMode.REAL:
                bound_available = bool(identifier and bound and identifier == bound)
                changes.update(
                    available=bound_available,
                    active_source=ActiveSource.HARDWARE if bound_available else ActiveSource.NONE,
                    lifecycle_status=LifecycleStatus.ACTIVE if bound_available else LifecycleStatus.UNAVAILABLE,
                    connected=bound_available,
                    hardware_identifier=bound,
                )
            changed = any(getattr(self._state, key) != value for key, value in changes.items())
            if changed:
                self._state = self._state.updated(**changes, last_transition_at=utc_now_iso())
                await self._publish("availability_change")
            return self._state

    async def shutdown(self) -> DeviceRuntimeState:
        if bool(getattr(self.quest_service, "is_emulator_enabled", False)) and self._state.active_source is ActiveSource.NONE:
            self._state = self._state.updated(
                selected_mode=DeviceMode.EMULATOR,
                active_source=ActiveSource.EMULATOR,
                lifecycle_status=LifecycleStatus.ACTIVE,
                available=True,
                connected=True,
                emulated=True,
                hardware_identifier="SYNTH-QUEST2-USB",
            )
        state = await self.select_mode(
            DeviceMode.OFF,
            selected_by="application_shutdown",
            request_id=f"shutdown-{uuid.uuid4()}",
        )
        try:
            self.quest_service.shutdown()
        except Exception as exc:
            self._state = self._state.updated(
                lifecycle_status=LifecycleStatus.ERROR,
                last_error=str(exc),
                last_transition_at=utc_now_iso(),
            )
            await self._publish("cleanup_error")
        return self._state


__all__ = [
    "DeviceOperationUnavailable",
    "QuestOperationClass",
    "QUEST_OPERATION_CLASSES",
    "VRDeviceFacade",
]
