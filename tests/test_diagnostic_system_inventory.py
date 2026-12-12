from __future__ import annotations

import pytest

from eeg.testing import system_inventory
from eeg.testing.system_inventory import _software_snapshot, system_inventory_snapshot

_STAND_IN_ADB = "stand-in-adb"
_STAND_IN_ADB_ROW = {"name": "adb", "available": True, "version": "Android Debug Bridge (stand-in)"}


@pytest.fixture(autouse=True)
def adb_probes(monkeypatch):
    """The host's adb is never resolved or run: its version probe is a stand-in (the software
    snapshot is cached, so every test here gets it, and none of it outlives the test)."""

    probes: list[tuple] = []
    real_command_version = system_inventory._command_version

    def command_version(command, *args, executable=None):
        if command != "adb":
            return real_command_version(command, *args, executable=executable)
        probes.append((args, executable))
        return dict(_STAND_IN_ADB_ROW)

    monkeypatch.setattr(system_inventory, "resolve_adb_executable", lambda: _STAND_IN_ADB)
    monkeypatch.setattr(system_inventory, "_command_version", command_version)
    _software_snapshot.cache_clear()
    yield probes
    _software_snapshot.cache_clear()


def test_system_inventory_reports_declared_versions_without_probing_devices(adb_probes):
    snapshot = system_inventory_snapshot(
        eeg={"selected_mode": "off", "active_source": "none", "connected": False},
        vr={"selected_mode": "emulator", "active_source": "emulator", "connected": True},
        aux_probe={},
        adb_status=None,
    )

    assert snapshot["schema_version"] == "diagnostic_system_inventory.v1"
    assert snapshot["software"]["runtime"]["python"]
    assert snapshot["software"]["runtime"]["adb"] == _STAND_IN_ADB_ROW
    assert adb_probes == [(("version",), _STAND_IN_ADB)]  # the version only, no device command
    python_packages = {row["name"].lower(): row for row in snapshot["software"]["python_packages"]}
    assert python_packages["brainflow"]["required"] == "==5.22.2"
    assert python_packages["brainflow"]["installed"]
    assert snapshot["software"]["frontend_packages"]
    assert snapshot["hardware"]["eeg"]["identity_source"] == "not yet recorded"
    assert snapshot["hardware"]["eeg"]["firmware_status"] == "not_established"
    assert snapshot["hardware"]["eeg"]["configuration_state"] == "unknown"
    assert snapshot["hardware"]["quest"]["model"] == "Meta Quest 2 Emulator"


def test_system_inventory_uses_only_cached_adb_identity():
    snapshot = system_inventory_snapshot(
        eeg={},
        vr={"active_source": "hardware", "connected": True, "hardware_identifier": "quest-serial"},
        aux_probe={"firmware": "OpenBCI V3", "daisy_attached": True, "sd_enabled": True},
        adb_status={
            "status": "authorized",
            "devices": [{"details": "product:hollywood model:Quest_2 device:hollywood"}],
            "android_version": "12",
        },
    )

    assert snapshot["hardware"]["eeg"]["firmware"] == "OpenBCI V3"
    assert snapshot["hardware"]["quest"]["model"] == "Quest 2"
    assert snapshot["hardware"]["quest"]["firmware"] == "12"
    assert snapshot["hardware"]["quest"]["identity_source"] == "latest cached ADB status"


def test_system_inventory_projects_recorded_firmware_and_nested_configuration_state():
    snapshot = system_inventory_snapshot(
        eeg={"active_source": "hardware", "connected": True},
        vr={},
        aux_probe={},
        adb_status=None,
        board_status={
            "configuration": {"known": True, "generation": 7},
            "hardware_identity": {
                "brainflow_board_id": 2,
                "board_family": "Cyton+Daisy",
                "hardware_description": "Cyton+Daisy / 16-channel configuration",
                "serial_port": "COM3",
                "configured_channel_count": 16,
                "firmware_query_status": "established",
                "brainflow_version": "5.22.2",
                "compact_readout": "Cyton + Daisy · COM3 · 16 ch · FW v3.1.2 · BrainFlow 5.22.2",
            },
            "firmware_identity": {
                "status": "established",
                "firmware_query_status": "established",
                "identity": "v3.1.2",
                "source_reference": "prepared BoardShim config_board('V') response",
                "raw_response": "Firmware: v3.1.2$$$",
            },
            "recovery_required": True,
            "recovery_reason": "restoration response ambiguous",
        },
    )

    eeg = snapshot["hardware"]["eeg"]
    assert eeg["firmware_status"] == "established"
    assert eeg["firmware_query_status"] == "established"
    assert eeg["identity_source"] == "prepared BoardShim config_board('V') response"
    assert eeg["board_family"] == "Cyton+Daisy"
    assert eeg["serial_port"] == "COM3"
    assert eeg["configured_channel_count"] == 16
    assert eeg["brainflow_version"] == "5.22.2"
    assert eeg["compact_identity"] == "Cyton + Daisy · COM3 · 16 ch · FW v3.1.2 · BrainFlow 5.22.2"
    assert eeg["configuration_state"] == "known"
    assert eeg["configuration_generation"] == 7
    assert eeg["recovery_required"] is True
    assert eeg["recovery_reason"] == "restoration response ambiguous"
