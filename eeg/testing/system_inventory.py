"""Read-only software and hardware inventory for the Diagnostic page."""

from __future__ import annotations

from functools import lru_cache
import importlib.metadata
import json
import os
from pathlib import Path
import platform
import re
import shutil
import subprocess
from typing import Any, Mapping

from vr.quest_control import resolve_adb_executable


PROJECT_ROOT = Path(__file__).resolve().parents[2]


def _installed_version(name: str) -> str | None:
    try:
        return importlib.metadata.version(name)
    except importlib.metadata.PackageNotFoundError:
        return None


def _python_dependencies() -> list[dict[str, Any]]:
    path = PROJECT_ROOT / "requirements.txt"
    rows = []
    if not path.is_file():
        return rows
    for raw in path.read_text(encoding="utf-8").splitlines():
        value = raw.strip()
        if not value or value.startswith("#"):
            continue
        match = re.match(r"^([A-Za-z0-9_.-]+)(?:\[[^]]+\])?(.*)$", value)
        if not match:
            continue
        name, requirement = match.groups()
        installed = _installed_version(name)
        rows.append({
            "name": name,
            "required": requirement.strip() or "declared",
            "installed": installed,
            "status": "installed" if installed else "missing",
        })
    return rows


def _frontend_dependencies() -> list[dict[str, Any]]:
    package_path = PROJECT_ROOT / "package.json"
    lock_path = PROJECT_ROOT / "package-lock.json"
    if not package_path.is_file():
        return []
    package = json.loads(package_path.read_text(encoding="utf-8"))
    lock = json.loads(lock_path.read_text(encoding="utf-8")) if lock_path.is_file() else {}
    locked = lock.get("packages") or {}
    rows = []
    for group in ("dependencies", "devDependencies"):
        for name, required in (package.get(group) or {}).items():
            lock_entry = locked.get(f"node_modules/{name}") or {}
            installed_path = PROJECT_ROOT / "node_modules" / Path(*name.split("/"))
            rows.append({
                "name": name,
                "required": str(required),
                "installed": lock_entry.get("version"),
                "status": "installed" if installed_path.is_dir() else "not_installed",
                "scope": "development" if group == "devDependencies" else "runtime",
            })
    return rows


def _command_version(command: str, *args: str, executable: str | None = None) -> dict[str, Any]:
    executable = executable or shutil.which(command)
    if not executable:
        return {"name": command, "available": False, "version": None}
    kwargs: dict[str, Any] = {}
    if os.name == "nt":
        kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
    invocation = [executable, *args]
    if os.name == "nt" and Path(executable).suffix.lower() in {".cmd", ".bat"}:
        invocation = [os.environ.get("COMSPEC", "cmd.exe"), "/d", "/c", "call", executable, *args]
    try:
        completed = subprocess.run(
            invocation,
            cwd=PROJECT_ROOT,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=3,
            check=False,
            **kwargs,
        )
        output = (completed.stdout or completed.stderr).strip().splitlines()
        return {
            "name": command,
            "available": completed.returncode == 0,
            "version": output[0].strip() if output else None,
        }
    except (OSError, subprocess.TimeoutExpired):
        return {"name": command, "available": False, "version": None}


@lru_cache(maxsize=1)
def _software_snapshot() -> dict[str, Any]:
    package = json.loads((PROJECT_ROOT / "package.json").read_text(encoding="utf-8"))
    return {
        "application": {
            "name": package.get("name") or "eeg-vr-emi",
            "version": package.get("version") or "unversioned",
        },
        "runtime": {
            "python": platform.python_version(),
            "python_implementation": platform.python_implementation(),
            "node": _command_version("node", "--version"),
            "npm": _command_version("npm", "--version"),
            "adb": _command_version("adb", "version", executable=resolve_adb_executable()),
        },
        "python_packages": _python_dependencies(),
        "frontend_packages": _frontend_dependencies(),
    }


def _quest_model(vr: Mapping[str, Any], adb_status: Mapping[str, Any]) -> str | None:
    if vr.get("active_source") == "emulator":
        return "Meta Quest 2 Emulator"
    for device in adb_status.get("devices") or []:
        details = str(device.get("details") or "")
        match = re.search(r"(?:^|\s)model:([^\s]+)", details)
        if match:
            return match.group(1).replace("_", " ")
    return None


def system_inventory_snapshot(
    *,
    eeg: Mapping[str, Any],
    vr: Mapping[str, Any],
    aux_probe: Mapping[str, Any],
    adb_status: Mapping[str, Any] | None,
    board_status: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Combine cached project software identity with already-observed devices."""

    software = _software_snapshot()
    adb = dict(adb_status or {})
    board = dict(board_status or {})
    firmware = board.get("firmware_identity") if isinstance(board.get("firmware_identity"), Mapping) else {}
    hardware_identity = board.get("hardware_identity") if isinstance(board.get("hardware_identity"), Mapping) else {}
    configuration = board.get("configuration") if isinstance(board.get("configuration"), Mapping) else {}
    quest_model = _quest_model(vr, adb)
    try:
        import psutil

        memory_gib = round(psutil.virtual_memory().total / (1024 ** 3), 2)
    except (ImportError, OSError):
        memory_gib = None
    return {
        "schema_version": "diagnostic_system_inventory.v1",
        "software": software,
        "host": {
            "operating_system": platform.system(),
            "release": platform.release(),
            "architecture": platform.machine(),
            "processor": platform.processor() or "Not reported by the operating system",
            "logical_cpu_count": os.cpu_count(),
            "memory_gib": memory_gib,
        },
        "hardware": {
            "eeg": {
                "selected_mode": eeg.get("selected_mode"),
                "active_source": eeg.get("active_source"),
                "connected": bool(eeg.get("connected")),
                "identifier": eeg.get("hardware_identifier"),
                "board_id": hardware_identity.get("brainflow_board_id"),
                "board_family": hardware_identity.get("board_family"),
                "hardware_description": hardware_identity.get("hardware_description"),
                "serial_port": hardware_identity.get("serial_port"),
                "configured_channel_count": hardware_identity.get("configured_channel_count"),
                "firmware": firmware.get("identity") or aux_probe.get("firmware"),
                "firmware_status": firmware.get("status") or "not_established",
                "firmware_query_status": hardware_identity.get("firmware_query_status") or "not_established",
                "firmware_raw_response": firmware.get("raw_response"),
                "brainflow_version": hardware_identity.get("brainflow_version"),
                "compact_identity": hardware_identity.get("compact_readout"),
                "configuration_state": "known" if configuration.get("known") is True else "unknown",
                "configuration_generation": configuration.get("generation"),
                "recovery_required": bool(board.get("recovery_required")),
                "recovery_reason": board.get("recovery_reason"),
                "daisy_attached": aux_probe.get("daisy_attached"),
                "sd_enabled": aux_probe.get("sd_enabled"),
                "identity_source": (
                    firmware.get("source_reference")
                    or ("latest Board Clock & Marker Check" if aux_probe.get("firmware") else "not yet recorded")
                ),
            },
            "quest": {
                "selected_mode": vr.get("selected_mode"),
                "active_source": vr.get("active_source"),
                "connected": bool(vr.get("connected")),
                "identifier": vr.get("hardware_identifier"),
                "model": quest_model or ("Not detected" if adb else None),
                "adb_status": adb.get("status") or "not yet fetched",
                "firmware": (
                    adb.get("firmware") or adb.get("android_version") or
                    ("Not reported by cached ADB status" if adb else None)
                ),
                "identity_source": "latest cached ADB status" if adb else "not yet fetched",
            },
        },
    }


__all__ = ["system_inventory_snapshot"]
