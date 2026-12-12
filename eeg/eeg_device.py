"""Explicit EEG selection and lifecycle facade around ``BrainFlowManager``."""

from __future__ import annotations

import asyncio
import inspect
import logging
import uuid
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from typing import Any

import anyio

from eeg.device_state import (
    ActiveSource,
    DeviceMode,
    DeviceRuntimeState,
    LifecycleStatus,
    normalize_mode,
    utc_now_iso,
)


StateCallback = Callable[[str, DeviceRuntimeState, str], Awaitable[None]]

logger = logging.getLogger("eeg-vr-emi.eeg_device")


class EEGDeviceFacade:
    """Own EEG mode intent while retaining the board manager as resource owner."""

    def __init__(
        self,
        board_manager,
        stream_service,
        *,
        availability_detector: Callable[[], str | None],
        state_callback: StateCallback | None = None,
    ) -> None:
        self.board_manager = board_manager
        self.stream_service = stream_service
        self._availability_detector = availability_detector
        self._state_callback = state_callback
        self._lock = asyncio.Lock()
        self._request_ids: OrderedDict[str, tuple[str, str]] = OrderedDict()
        self._state = DeviceRuntimeState(
            device="eeg",
            available=None,
            capabilities={
                "selection_activates_source": True,
                "serial_discovery": True,
                "streaming": True,
                "impedance": True,
            },
        )
        self.reconcile_from_manager()

    @property
    def state(self) -> DeviceRuntimeState:
        return self._state

    def reconcile_from_manager(self, selected_mode: DeviceMode | str | None = None) -> DeviceRuntimeState:
        streaming = bool(getattr(self.board_manager, "is_streaming", False))
        source = str(getattr(self.board_manager, "source_mode", "idle") or "idle")
        if streaming and source == "emulator":
            active_source = ActiveSource.EMULATOR
            inferred_mode = DeviceMode.EMULATOR
        elif streaming:
            active_source = ActiveSource.HARDWARE
            inferred_mode = DeviceMode.REAL
        else:
            active_source = ActiveSource.NONE
            inferred_mode = DeviceMode.OFF
        mode = normalize_mode(selected_mode) if selected_mode is not None else inferred_mode
        self._state = self._state.updated(
            selected_mode=mode,
            active_source=active_source,
            lifecycle_status=LifecycleStatus.ACTIVE if streaming else (
                LifecycleStatus.IDLE if mode is DeviceMode.OFF else LifecycleStatus.SELECTED
            ),
            available=True if active_source is not ActiveSource.NONE else self._state.available,
            connected=streaming,
            emulated=active_source is ActiveSource.EMULATOR,
            hardware_identifier=getattr(self.board_manager, "serial_port", None),
        )
        return self._state

    async def _publish(self, reason: str) -> None:
        if self._state_callback is not None:
            await self._state_callback("eeg", self._state, reason)

    def _remember_request(self, request_id: str | None, action: str, value: str) -> bool:
        if not request_id:
            return False
        key = str(request_id)
        previous = self._request_ids.get(key)
        signature = (str(action), str(value))
        if previous is not None:
            if previous != signature:
                raise ValueError("request_id cannot be reused for a different device action")
            return True
        self._request_ids[key] = signature
        while len(self._request_ids) > 256:
            self._request_ids.popitem(last=False)
        return False

    def _hardware_stream_lost(self) -> bool:
        """The board manager's own stream-loss latch (no new samples for the loss threshold)."""
        return bool(getattr(self.board_manager, "stream_loss_detected", False))

    def _begin_transition(self, *, mode: DeviceMode, selected_by: str | None) -> str:
        now = utc_now_iso()
        transition_id = str(uuid.uuid4())
        selection_changed = mode is not self._state.selected_mode
        self._state = self._state.updated(
            selected_mode=mode,
            selection_revision=self._state.selection_revision + (1 if selection_changed else 0),
            transition_revision=self._state.transition_revision + 1,
            transition_id=transition_id,
            selected_at=now if selection_changed or self._state.selected_at is None else self._state.selected_at,
            selected_by=selected_by if selection_changed or selected_by else self._state.selected_by,
            transition_started_at=now,
            last_error=None,
        )
        return transition_id

    def _current_transition(self, transition_id: str) -> bool:
        return self._state.transition_id == transition_id

    async def _detect_port(self) -> str | None:
        result = self._availability_detector()
        if inspect.isawaitable(result):
            result = await result
        return str(result) if result else None

    async def select_mode(
        self,
        selected_mode: DeviceMode | str,
        *,
        selected_by: str | None = None,
        request_id: str | None = None,
    ) -> DeviceRuntimeState:
        mode = normalize_mode(selected_mode)
        async with self._lock:
            if self._remember_request(request_id, "select", mode.value):
                return self._state
            real_retry_needed = (
                mode is DeviceMode.REAL
                and self._state.selected_mode is DeviceMode.REAL
                and self._state.active_source is not ActiveSource.HARDWARE
                and (
                    not self._state.hardware_identifier
                    or self._state.available is not True
                )
            )
            if mode is self._state.selected_mode and not (
                mode is DeviceMode.OFF and self._state.active_source is not ActiveSource.NONE
            ) and not real_retry_needed:
                return self._state

            transition_id = self._begin_transition(mode=mode, selected_by=selected_by)
            await self._publish("selection")
            if self._state.active_source is not ActiveSource.NONE and (
                mode is DeviceMode.OFF
                or (mode is DeviceMode.EMULATOR and self._state.active_source is not ActiveSource.EMULATOR)
                or (mode is DeviceMode.REAL and self._state.active_source is not ActiveSource.HARDWARE)
            ):
                self._state = self._state.updated(lifecycle_status=LifecycleStatus.STOPPING)
                await self._publish("transition_start")
                if not await self._stop_active(transition_id):
                    return self._state

            if not self._current_transition(transition_id):
                return self._state
            now = utc_now_iso()
            if mode is DeviceMode.OFF:
                self._state = self._state.updated(
                    active_source=ActiveSource.NONE,
                    lifecycle_status=LifecycleStatus.IDLE,
                    connected=False,
                    emulated=False,
                    hardware_identifier=None,
                    transition_started_at=None,
                    last_transition_at=now,
                )
            elif mode is DeviceMode.EMULATOR:
                self._state = self._state.updated(
                    active_source=ActiveSource.NONE,
                    lifecycle_status=LifecycleStatus.SELECTED,
                    available=True,
                    connected=False,
                    emulated=False,
                    hardware_identifier=None,
                    transition_started_at=None,
                    last_transition_at=now,
                )
            else:
                port = await self._detect_port()
                self._state = self._state.updated(
                    active_source=ActiveSource.NONE,
                    lifecycle_status=LifecycleStatus.SELECTED if port else LifecycleStatus.UNAVAILABLE,
                    available=bool(port),
                    connected=False,
                    emulated=False,
                    hardware_identifier=port,
                    transition_started_at=None,
                    last_transition_at=now,
                )
            await self._publish("transition_complete")
            return self._state

    async def activate(
        self,
        *,
        serial_port: str | None = None,
        selected_by: str | None = None,
        request_id: str | None = None,
    ) -> DeviceRuntimeState:
        async with self._lock:
            if self._remember_request(request_id, "activate", str(serial_port or "")):
                return self._state
            mode = self._state.selected_mode
            if mode is DeviceMode.OFF:
                raise ValueError("Select EEG Emulator or Real before starting")
            expected_source = ActiveSource.EMULATOR if mode is DeviceMode.EMULATOR else ActiveSource.HARDWARE
            stale_session = False
            if self._state.lifecycle_status is LifecycleStatus.ACTIVE and self._state.active_source is expected_source:
                # "active on Real" is not proof the stream is alive. When the
                # server's own stream-loss latch is set on the hardware session (the board
                # went silent, or was power-cycled behind the server's back), Connect closes
                # that dead session and opens a fresh one instead of keeping it.
                if not (expected_source is ActiveSource.HARDWARE and self._hardware_stream_lost()):
                    return self._state
                stale_session = True
                logger.warning("EEG Connect on a stream-lost hardware session: closing it and opening a fresh one.")
            transition_id = self._begin_transition(mode=mode, selected_by=selected_by)
            try:
                if stale_session:
                    self._state = self._state.updated(lifecycle_status=LifecycleStatus.STOPPING)
                    await self._publish("transition_start")
                    if not await self._stop_active(transition_id):
                        return self._state
                self._state = self._state.updated(lifecycle_status=LifecycleStatus.STARTING)
                await self._publish("transition_start")
                return await self._bring_up(transition_id, mode, expected_source, serial_port)
            except asyncio.CancelledError:
                # P21: a cancelled connect must end in a definite
                # state, never STARTING with the board left streaming.
                await self._settle_cancelled_connect(transition_id)
                raise

    async def _bring_up(self, transition_id, mode, expected_source, serial_port):
        """The body of ``activate`` after STARTING is published; unchanged (P21 only moved it)."""
        try:
            result = await self.board_manager.start(
                serial_port=serial_port,
                emulator=mode is DeviceMode.EMULATOR,
            )
        except Exception as exc:
            if self._current_transition(transition_id):
                unavailable = mode is DeviceMode.REAL and (
                    "detect" in str(exc).lower() or "unavailable" in str(exc).lower()
                )
                self._state = self._state.updated(
                    active_source=ActiveSource.NONE,
                    lifecycle_status=LifecycleStatus.UNAVAILABLE if unavailable else LifecycleStatus.ERROR,
                    available=False if unavailable else self._state.available,
                    connected=False,
                    emulated=False,
                    transition_started_at=None,
                    last_transition_at=utc_now_iso(),
                    last_error=str(exc),
                )
                await self._publish("transition_error")
            return self._state
        if not self._current_transition(transition_id):
            return self._state
        # Commit the authoritative state and tell consumers "active" here,
        # immediately after hardware/emulator bring-up has genuinely
        # succeeded -- and BEFORE starting the stream service below. The
        # stream service spawns a background task that begins polling and
        # broadcasting samples as soon as it exists; if that happened
        # first, a sample could reach a consumer before the consumer had
        # been told the source was authoritative, which is exactly the
        # eeg_source_payload_rejected race confirmed against the human
        # researcher's 10:59 Dublin real-hardware connect log
        # (T-eeg-connect-race). By the time board_manager.start has
        # returned successfully the connection is already real, so there
        # is no correctness reason to defer this.
        identifier = result.get("serial_port") if isinstance(result, dict) else None
        self._state = self._state.updated(
            active_source=expected_source,
            lifecycle_status=LifecycleStatus.ACTIVE,
            available=True,
            connected=True,
            emulated=expected_source is ActiveSource.EMULATOR,
            hardware_identifier=identifier or getattr(self.board_manager, "serial_port", None),
            transition_started_at=None,
            last_transition_at=utc_now_iso(),
            last_error=None,
        )
        await self._publish("transition_complete")
        try:
            await self.stream_service.start()
        except Exception as exc:
            if self._current_transition(transition_id):
                self._state = self._state.updated(
                    active_source=ActiveSource.NONE,
                    lifecycle_status=LifecycleStatus.ERROR,
                    connected=False,
                    emulated=False,
                    transition_started_at=None,
                    last_transition_at=utc_now_iso(),
                    last_error=str(exc),
                )
                await self._publish("transition_error")
            return self._state
        return self._state

    async def _settle_cancelled_connect(self, transition_id: str) -> None:
        """P21: after a cancelled connect, release the board and settle in a definite state.

        The settle runs as its own task awaited under ``asyncio.shield`` in a
        loop (as P7's ``_complete_worker_call`` does), inside a shielded anyio
        scope, so neither a repeated native ``task.cancel()`` nor an anyio level
        cancel interrupts the release or the state commit. It uses the same
        release the Off path uses (``board_manager.stop``); no new board command.
        The caller re-raises the original CancelledError; further cancels
        delivered while settling are absorbed.
        """
        work = asyncio.ensure_future(self._settle_cancelled_connect_body(transition_id))
        with anyio.CancelScope(shield=True):
            while True:
                try:
                    await asyncio.shield(work)
                except asyncio.CancelledError:
                    if not work.done():
                        continue
                break
        work.result()

    async def _settle_cancelled_connect_body(self, transition_id: str) -> None:
        try:
            await self.stream_service.stop()
        except Exception:  # noqa: BLE001 -- best effort; the board release below is what matters
            pass
        release_error = None
        try:
            result = await self.board_manager.stop()
            if isinstance(result, dict) and result.get("status") == "error":
                release_error = str(result.get("error") or result.get("message") or "board release failed")
        except Exception as exc:  # noqa: BLE001
            release_error = str(exc)
        if not self._current_transition(transition_id):
            return
        if release_error:
            # Like _stop_active: the source follows what the board manager really
            # reports, so a following Off retries the release; never claim idle.
            self.reconcile_from_manager(selected_mode=self._state.selected_mode)
            self._state = self._state.updated(
                lifecycle_status=LifecycleStatus.ERROR,
                transition_started_at=None,
                last_transition_at=utc_now_iso(),
                last_error=f"EEG connect was cancelled; releasing the board failed: {release_error}",
            )
            await self._publish("cleanup_error")
            return
        # IDLE with the selection kept is deliberate: the device is
        # not active and not faulted; the selected mode stays so Connect can retry.
        self._state = self._state.updated(
            active_source=ActiveSource.NONE,
            lifecycle_status=LifecycleStatus.IDLE,
            connected=False,
            emulated=False,
            transition_started_at=None,
            last_transition_at=utc_now_iso(),
            last_error="EEG connect was cancelled before it finished; the board was released and the device is idle",
        )
        await self._publish("transition_error")

    async def _stop_active(self, transition_id: str) -> bool:
        stream_error = None
        try:
            await self.stream_service.stop()
        except Exception as exc:
            stream_error = str(exc)
        try:
            result = await self.board_manager.stop()
        except Exception as exc:
            result = {"status": "error", "error": str(exc)}
        if not self._current_transition(transition_id):
            return False
        if isinstance(result, dict) and result.get("status") == "error":
            source = self._state.active_source
            self._state = self._state.updated(
                lifecycle_status=LifecycleStatus.ERROR,
                connected=True,
                emulated=source is ActiveSource.EMULATOR,
                transition_started_at=None,
                last_transition_at=utc_now_iso(),
                last_error=str(result.get("error") or result.get("message") or "EEG cleanup failed"),
            )
            await self._publish("cleanup_error")
            return False
        if stream_error:
            self._state = self._state.updated(
                active_source=ActiveSource.NONE,
                lifecycle_status=LifecycleStatus.ERROR,
                connected=False,
                emulated=False,
                hardware_identifier=None,
                transition_started_at=None,
                last_transition_at=utc_now_iso(),
                last_error=f"EEG stream-service cleanup failed: {stream_error}",
            )
            await self._publish("cleanup_error")
            return False
        self._state = self._state.updated(
            active_source=ActiveSource.NONE,
            connected=False,
            emulated=False,
            hardware_identifier=None,
        )
        return True

    async def probe_availability(self) -> DeviceRuntimeState:
        async with self._lock:
            if self._state.selected_mode is DeviceMode.EMULATOR:
                return self._state
            port = await self._detect_port()
            changes: dict[str, Any] = {
                "available": bool(port),
                "hardware_identifier": port,
            }
            if self._state.selected_mode is DeviceMode.REAL and self._state.active_source is ActiveSource.NONE:
                changes["lifecycle_status"] = LifecycleStatus.SELECTED if port else LifecycleStatus.UNAVAILABLE
            changed = any(getattr(self._state, key) != value for key, value in changes.items())
            if changed:
                self._state = self._state.updated(**changes, last_transition_at=utc_now_iso())
                await self._publish("availability_change")
            return self._state

    async def reconcile_after_external_stop(self, reason: str = "external_stop") -> DeviceRuntimeState:
        """Publish board state after a protocol-owned stop bypasses the facade."""

        async with self._lock:
            selected_mode = self._state.selected_mode
            self.reconcile_from_manager(selected_mode=selected_mode)
            self._state = self._state.updated(
                transition_started_at=None,
                last_transition_at=utc_now_iso(),
                last_error=None,
            )
            await self._publish(str(reason or "external_stop"))
            return self._state

    async def shutdown(self) -> DeviceRuntimeState:
        if bool(getattr(self.board_manager, "is_streaming", False)) and self._state.active_source is ActiveSource.NONE:
            self.reconcile_from_manager()
        return await self.select_mode(
            DeviceMode.OFF,
            selected_by="application_shutdown",
            request_id=f"shutdown-{uuid.uuid4()}",
        )


__all__ = ["EEGDeviceFacade"]
