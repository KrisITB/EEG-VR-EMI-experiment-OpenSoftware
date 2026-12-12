import asyncio
import re
import threading

import numpy as np
import pytest

from eeg.board import BrainFlowManager


pytestmark = pytest.mark.tier1


class RecoveryBoard:
    def __init__(self):
        self.calls = []

    def stop_stream(self):
        self.calls.append("stop")

    def start_stream(self, size):
        self.calls.append("start")
        assert size == 45000

    def get_board_data(self):
        self.calls.append("data")
        return np.zeros((32, 0), dtype=np.float64)

    def config_board(self, command):
        # D-62: recovery sends an acknowledged /0 first
        self.calls.append(command)
        return "Board mode set to default$$$"


class ConfigurationBoard:
    def __init__(self, response_policy=None):
        self.commands = []
        self.response_policy = response_policy

    def config_board(self, command):
        self.commands.append(command)
        selector = command[1]
        channel = "12345678QWERTYUI".index(selector) + 1
        if self.response_policy is not None:
            overridden = self.response_policy(command, str(channel))
            if overridden is not None:
                return overridden
        prefix = "Channel set" if command.startswith("x") else "Lead off set"
        return f"Success: {prefix} for {channel}$$$"


def test_normal_configuration_requires_separate_exact_acknowledgements():
    manager = BrainFlowManager()
    manager.board = ConfigurationBoard()

    manager._establish_hardware_configuration()

    assert manager.configuration_authority.known is True
    assert manager.configuration_authority.generation == 1
    assert manager.configuration_status()["source"] == "idle"
    assert len(manager.board.commands) == 32
    assert manager.board.commands[:2] == ["x1060110X", "z100Z"]
    assert manager.board.commands[-2:] == ["xI060110X", "zI00Z"]


def test_normal_configuration_rejects_corrupt_channel_acknowledgement_and_retains_response():
    response = "Success: Channel set for 1$$$for 1$$$"
    manager = BrainFlowManager()
    manager.board = ConfigurationBoard(
        response_policy=lambda _command, _selector: response
    )

    with pytest.raises(RuntimeError, match="ambiguous") as captured:
        manager._establish_hardware_configuration()

    assert response in str(captured.value)
    assert manager.board.commands == ["x1060110X", "x1060110X"]
    assert manager.configuration_authority.known is False


def test_normal_configuration_rejects_missing_lead_off_acknowledgement():
    manager = BrainFlowManager()
    manager.board = ConfigurationBoard(
        response_policy=lambda command, selector: (
            f"Success: Channel set for {selector}$$$" if command.startswith("x") else ""
        )
    )

    with pytest.raises(RuntimeError, match="normal lead_off: missing"):
        manager._establish_hardware_configuration()

    assert manager.board.commands == ["x1060110X", "z100Z", "z100Z"]
    assert manager.configuration_authority.known is False


def test_normal_configuration_retries_one_ambiguous_response_then_requires_exact_ack():
    attempts = {}

    def policy(command, _channel):
        attempts[command] = attempts.get(command, 0) + 1
        if command == "x1060110X" and attempts[command] == 1:
            return "Success: Channel set for 1$$$delayed reset text$$$"
        return None

    manager = BrainFlowManager()
    manager.board = ConfigurationBoard(response_policy=policy)

    manager._establish_hardware_configuration()

    assert manager.configuration_authority.known is True
    assert manager.board.commands[:3] == ["x1060110X", "x1060110X", "z100Z"]


def test_normal_configuration_retries_one_missing_response_then_requires_exact_ack():
    attempts = {}

    def policy(command, _channel):
        attempts[command] = attempts.get(command, 0) + 1
        if command == "x1060110X" and attempts[command] == 1:
            return ""
        return None

    manager = BrainFlowManager()
    manager.board = ConfigurationBoard(response_policy=policy)

    manager._establish_hardware_configuration()

    assert manager.configuration_authority.known is True
    assert manager.board.commands[:3] == ["x1060110X", "x1060110X", "z100Z"]


@pytest.mark.asyncio
async def test_cancelled_configuration_recovery_remains_blocked_and_owns_buffer():
    manager = BrainFlowManager()
    manager.board = RecoveryBoard()
    manager.source_mode = "hardware"
    manager.is_streaming = True
    manager._physical_streaming = True
    manager.recovery_required = True
    manager.recovery_reason = "test recovery"
    started = threading.Event()
    release = threading.Event()

    def establish(**_kwargs):
        started.set()
        assert release.wait(timeout=2)

    manager._establish_hardware_configuration = establish
    task = asyncio.create_task(manager.recover_normal_configuration())
    assert await asyncio.to_thread(started.wait, 1)
    assert manager._impedance_running is True
    task.cancel()
    await asyncio.sleep(0)
    release.set()
    result = await task

    assert result["status"] == "recovery_required"
    assert manager.recovery_required is True
    assert manager.configuration_authority.known is False
    assert manager._physical_streaming is False
    assert manager._impedance_running is False
    assert "start" not in manager.board.calls
