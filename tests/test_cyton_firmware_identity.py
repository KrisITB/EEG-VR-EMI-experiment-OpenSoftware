from __future__ import annotations

import json
from pathlib import Path

import pytest

from eeg.acquisition import FrozenAllocationRuntime
from eeg.board import BrainFlowManager
from eeg.contracts.purpose import AcquisitionPurpose
from eeg.cyton_firmware import parsed_firmware_versions, query_prepared_cyton_firmware
from eeg.research_provenance import ResearchProvenanceStore


class ResponseBoard:
    def __init__(self, responses):
        self.responses = list(responses)
        self.commands = []

    def config_board(self, command):
        self.commands.append(command)
        return self.responses.pop(0)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("v3.1.2$$$", {"v3.1.2"}),
        ("OpenBCI startup\r\nFirmware: v3.1.2\r\nready$$$", {"v3.1.2"}),
        ("Firmware: v3.1.2\r\nv3.1.2$$$", {"v3.1.2"}),
    ],
)
def test_firmware_parser_accepts_supported_response_shapes(raw, expected):
    assert parsed_firmware_versions(raw) == expected
    board = ResponseBoard([raw])
    result = query_prepared_cyton_firmware(board, sleep=lambda _delay: None)

    assert result["status"] == "established"
    assert result["identity"] == "v3.1.2"
    assert result["raw_response"] == raw
    assert result["raw_responses"] == [raw]


def test_firmware_query_retries_empty_response_then_succeeds():
    board = ResponseBoard(["", "Firmware: v3.1.2"])
    delays = []

    result = query_prepared_cyton_firmware(board, sleep=delays.append)

    assert result["identity"] == "v3.1.2"
    assert result["query_attempts"] == 2
    assert result["raw_responses"] == ["", "Firmware: v3.1.2"]
    assert delays == [0.1]


def test_conflicting_versions_fail_without_retry_or_invention():
    raw = "Firmware: v3.1.2; bootloader v2.0.0"
    board = ResponseBoard([raw, "v3.1.2"])

    result = query_prepared_cyton_firmware(board, sleep=lambda _delay: None)

    assert result["firmware_query_status"] == "not_established"
    assert result["identity"] is None
    assert result["outcome_reason"] == "conflicting_versions"
    assert result["raw_response"] == raw
    assert result["query_attempts"] == 1


def test_three_empty_responses_are_not_established_and_use_uppercase_only():
    board = ResponseBoard(["", "", ""])

    result = query_prepared_cyton_firmware(board, sleep=lambda _delay: None)

    assert result["firmware_query_status"] == "not_established"
    assert result["identity"] is None
    assert result["query_attempts"] == 3
    assert board.commands == ["V", "V", "V"]
    assert "v" not in board.commands


@pytest.mark.parametrize("command", ["v", "d"])
def test_session_command_router_rejects_lowercase_reset_commands(command):
    manager = BrainFlowManager()
    manager.board = ResponseBoard(["should not be reached"])

    with pytest.raises(ValueError, match="prohibited"):
        manager.send_board_command(command, provenance="test")

    assert manager.board.commands == []


@pytest.mark.asyncio
async def test_connection_queries_prepared_board_before_stream_without_second_com_connection(monkeypatch):
    manager = BrainFlowManager()
    events = []
    instances = []

    class PreparedBoardShim:
        @staticmethod
        def enable_dev_board_logger():
            events.append("logger")

        @staticmethod
        def get_eeg_channels(_board_id):
            return list(range(16))

        def __init__(self, _board_id, params):
            instances.append(self)
            self.serial_port = params.serial_port

        def prepare_session(self):
            events.append("prepare")

        def config_board(self, command):
            assert manager.is_streaming is False
            assert manager._physical_streaming is False
            events.append(command)
            return "Firmware: v3.1.2$$$"

        def start_stream(self, _buffer_size):
            events.append("start_stream")

    monkeypatch.setattr("eeg.board.BoardShim", PreparedBoardShim)
    monkeypatch.setattr(manager, "_establish_hardware_configuration", lambda: events.append("configure"))
    monkeypatch.setattr(manager, "_create_lsl_outlets", lambda *args, **kwargs: None)
    monkeypatch.setattr(
        "eeg.board.find_openbci_port",
        lambda: pytest.fail("Explicit COM port must not trigger another serial-port probe"),
    )

    result = await manager.start(serial_port="COM3")

    assert len(instances) == 1
    assert instances[0].serial_port == "COM3"
    assert events.index("prepare") < events.index("V") < events.index("configure") < events.index("start_stream")
    assert result["hardware_identity"]["compact_readout"] == (
        "Cyton + Daisy · COM3 · 16 ch · FW v3.1.2 · BrainFlow 5.22.2"
    )
    assert result["hardware_identity"]["hardware_description"] == (
        "Cyton+Daisy / 16-channel configuration"
    )
    assert result["hardware_identity"]["firmware_identity_source_reference"] == (
        "prepared BoardShim config_board('V') response"
    )
    assert result["hardware_identity"]["firmware_identity_recorded_by"] == (
        "automatic_connection_setup"
    )
    assert result["hardware_identity"]["firmware_physical_query_performed"] is True
    assert result["hardware_identity"]["firmware_query_outcome_reason"] == (
        "one_unique_semantic_version"
    )


def test_ordinary_technical_run_manifest_persists_application_hardware_identity(tmp_path):
    store = ResearchProvenanceStore(tmp_path)
    purpose = AcquisitionPurpose.TECHNICAL_VALIDATION
    allocation = FrozenAllocationRuntime().execution_snapshot(1, purpose)
    state = store.allocate(
        allocation,
        {"purpose": purpose.value, "operator_id": "operator-test", "context_id": "firmware-test"},
    )
    identity = {
        "brainflow_board_id": 2,
        "board_family": "Cyton+Daisy",
        "hardware_description": "Cyton+Daisy / 16-channel configuration",
        "serial_port": "COM3",
        "configured_channel_count": 16,
        "firmware_version": "v3.1.2",
        "firmware_query_status": "established",
        "firmware_raw_response": "Firmware: v3.1.2$$$",
        "firmware_raw_responses": ["Firmware: v3.1.2$$$"],
        "brainflow_version": "5.22.2",
        "compact_readout": "Cyton + Daisy · COM3 · 16 ch · FW v3.1.2 · BrainFlow 5.22.2",
    }

    store.record_hardware_identity(state["run_dir"], identity)
    manifest = json.loads(Path(state["run_dir"], "run_manifest.json").read_text(encoding="utf-8"))

    # pm137 (A) / review F4: the store adds the dongle-firmware "not available" record.
    from eeg.contracts.report_authority import DONGLE_FIRMWARE_NOT_AVAILABLE_REASON, NOT_AVAILABLE

    assert manifest["operational_metadata"]["devices"]["eeg"] == {
        **identity,
        "dongle_firmware": NOT_AVAILABLE,
        "dongle_firmware_reason": DONGLE_FIRMWARE_NOT_AVAILABLE_REASON,
    }
    assert manifest["operational_metadata"]["brainflow_version"] == "5.22.2"
