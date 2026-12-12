"""Quest-only VR backend selection and ADB command configuration."""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Optional


QUEST_BACKEND = "quest_adb"
DEFAULT_QUEST_ADB_SLEEP_COMMAND = "input keyevent KEYCODE_SLEEP"
DEFAULT_QUEST_ADB_WAKE_COMMAND = "input keyevent KEYCODE_WAKEUP"
DEFAULT_QUEST_ADB_DISABLE_TIMEOUT_COMMAND = "settings put system screen_off_timeout 86400000"
DEFAULT_QUEST_ADB_RESTORE_TIMEOUT_COMMAND = "settings put system screen_off_timeout 15000"
ADB_COMMAND_BLOCKLIST = ("factory reset", "wipe", "format", "erase", "recovery")


@dataclass(frozen=True)
class QuestAdbCommandConfig:
    """Operator-swappable Quest ADB shell commands used by protocol automation."""

    sleep_command: str = DEFAULT_QUEST_ADB_SLEEP_COMMAND
    wake_command: str = DEFAULT_QUEST_ADB_WAKE_COMMAND
    disable_timeout_command: str = DEFAULT_QUEST_ADB_DISABLE_TIMEOUT_COMMAND
    restore_timeout_command: str = DEFAULT_QUEST_ADB_RESTORE_TIMEOUT_COMMAND

    @classmethod
    def from_env(cls) -> "QuestAdbCommandConfig":
        return cls(
            sleep_command=os.getenv("QUEST_ADB_SLEEP_COMMAND", DEFAULT_QUEST_ADB_SLEEP_COMMAND),
            wake_command=os.getenv("QUEST_ADB_WAKE_COMMAND", DEFAULT_QUEST_ADB_WAKE_COMMAND),
            disable_timeout_command=os.getenv(
                "QUEST_ADB_DISABLE_TIMEOUT_COMMAND",
                DEFAULT_QUEST_ADB_DISABLE_TIMEOUT_COMMAND,
            ),
            restore_timeout_command=os.getenv(
                "QUEST_ADB_RESTORE_TIMEOUT_COMMAND",
                DEFAULT_QUEST_ADB_RESTORE_TIMEOUT_COMMAND,
            ),
        )

    def validate_shell_command(self, command: str) -> str:
        clean = str(command or "").strip()
        if not clean:
            raise ValueError("Configured ADB shell command is empty")
        lowered = clean.lower()
        blocked = next((term for term in ADB_COMMAND_BLOCKLIST if term in lowered), None)
        if blocked is not None:
            raise ValueError(f"Configured ADB shell command contains blocked maintenance term '{blocked}'")
        if lowered.startswith("adb "):
            raise ValueError("Configured Quest commands must omit the adb executable prefix")
        return clean


def vr_backend_for_headset(model: Optional[str]) -> str:
    """Return the single supported runtime backend for the H1 Quest 2 protocol."""
    return QUEST_BACKEND
