"""Shared versioned state conventions for independently managed devices."""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Mapping


DEVICE_STATE_SCHEMA_VERSION = "device_state.v1"


def board_identity_kind(value: Any) -> str | None:
    """The EEG ``board_identity`` (``hardware_identifier``) as it is COMPARED.

    The value is the serial port path the board was opened on (``/dev/ttyUSB0``;
    ``EMULATOR`` for the emulator). operator: "I'd drop that check all togehter, if it only checks its the
    same port its just an extra hoop to jump through". Records keep the port
    path exactly as before; a comparison uses only its kind, so the same board
    on another port path is the same board, while an emulator board never
    passes for a connected one. ``None`` (absent/empty) stays ``None``."""

    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    return "emulator" if text.lower().startswith("emulator") else "connected_board"


class _StringEnum(str, Enum):
    def __str__(self) -> str:
        return self.value


class DeviceMode(_StringEnum):
    EMULATOR = "emulator"
    OFF = "off"
    REAL = "real"


class ActiveSource(_StringEnum):
    EMULATOR = "emulator"
    HARDWARE = "hardware"
    NONE = "none"


class LifecycleStatus(_StringEnum):
    IDLE = "idle"
    SELECTED = "selected"
    STARTING = "starting"
    ACTIVE = "active"
    STOPPING = "stopping"
    UNAVAILABLE = "unavailable"
    ERROR = "error"


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def normalize_mode(value: DeviceMode | str) -> DeviceMode:
    if isinstance(value, DeviceMode):
        return value
    try:
        return DeviceMode(str(value or "").strip().lower())
    except ValueError as exc:
        raise ValueError("selected_mode must be emulator, off, or real") from exc


@dataclass(frozen=True)
class DeviceRuntimeState:
    device: str
    selected_mode: DeviceMode = DeviceMode.OFF
    selection_revision: int = 0
    transition_revision: int = 0
    transition_id: str | None = None
    active_source: ActiveSource = ActiveSource.NONE
    lifecycle_status: LifecycleStatus = LifecycleStatus.IDLE
    available: bool | None = None
    connected: bool = False
    emulated: bool = False
    hardware_identifier: str | None = None
    selected_at: str | None = None
    selected_by: str | None = None
    transition_started_at: str | None = None
    last_transition_at: str | None = None
    last_error: str | None = None
    capabilities: Mapping[str, Any] = field(default_factory=dict)
    schema_version: str = DEVICE_STATE_SCHEMA_VERSION

    def updated(self, **changes: Any) -> "DeviceRuntimeState":
        return replace(self, **changes)

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "device": self.device,
            "selected_mode": self.selected_mode.value,
            "selection_revision": int(self.selection_revision),
            "transition_revision": int(self.transition_revision),
            "transition_id": self.transition_id,
            "active_source": self.active_source.value,
            "lifecycle_status": self.lifecycle_status.value,
            "available": self.available,
            "connected": bool(self.connected),
            "emulated": bool(self.emulated),
            "hardware_identifier": self.hardware_identifier,
            "selected_at": self.selected_at,
            "selected_by": self.selected_by,
            "transition_started_at": self.transition_started_at,
            "last_transition_at": self.last_transition_at,
            "last_error": self.last_error,
            "capabilities": dict(self.capabilities),
        }


__all__ = [
    "DEVICE_STATE_SCHEMA_VERSION",
    "ActiveSource",
    "DeviceMode",
    "DeviceRuntimeState",
    "LifecycleStatus",
    "normalize_mode",
    "utc_now_iso",
]
