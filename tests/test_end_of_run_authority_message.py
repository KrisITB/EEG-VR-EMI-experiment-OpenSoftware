"""When a recovery-required verdict withdrew the marker authority, say so.

Real rig, Run 6 of 2026-11-15: the operator saw "Physical semantic transmission
requires current-generation marker-mode authority" and "Current connection
generation does not own a physical SD/marker session requiring close" -- true,
but silent about WHY the authority was gone (the board had required
configuration recovery after a CONFIG2 register readback mismatch). Both
messages now name that cause when it is the cause; the SD close itself is now
attempted under that recovery (PM ruling (d), PR #662) and its evidence names it. A real ``BrainFlowManager``
over a fake wire board; no device is touched and nothing reaches the wire.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from eeg.acquisition.semantic_markers import SemanticMarkerTransmitter
from eeg.board import BrainFlowManager, PhysicalMainSessionState

REASON = (
    "Post-impedance lead-off verification failed (register_readback_mismatch): "
    "CONFIG2 read 0xD0, expected 0xC0"
)
CAUSE = "board configuration recovery was required"
WITHDREW = "which withdrew the marker-mode authority"


class _WireBoard:
    def __init__(self) -> None:
        self.wire: list[str] = []

    def config_board(self, command):
        self.wire.append(str(command))
        return ""

    def get_board_data(self, *_args):
        return []

    def stop_stream(self):
        return None


def _manager() -> tuple[BrainFlowManager, _WireBoard]:
    board = _WireBoard()
    manager = BrainFlowManager()
    manager.board = board
    manager.source_mode = "hardware"
    manager.is_streaming = True
    manager._physical_streaming = True
    manager.connection_generation = 7
    manager.connection_identity = "connection-7"
    manager.configuration_authority = SimpleNamespace(known=True, mark_unknown=lambda _reason: None)
    manager.recovery_required = False
    manager.recovery_reason = None
    manager._semantic_marker_mode_generation = 7
    manager.semantic_marker_transport_status = "physical_raw_aux_active"
    manager._physical_main_session_state = PhysicalMainSessionState.SD_OPEN_CONFIRMED
    manager.physical_sd_session = {"connection_generation": 7, "open_state": "acknowledged_open"}
    return manager, board


def test_run_end_refusal_names_the_recovery_that_withdrew_the_authority():
    manager, board = _manager()
    manager.require_configuration_recovery(REASON)
    transmitter = SemanticMarkerTransmitter(manager)

    with pytest.raises(RuntimeError) as info:
        transmitter.run_event("run-6", "RUN_END")

    message = str(info.value)
    assert CAUSE in message and WITHDREW in message, message
    assert "CONFIG2" in message
    assert "requires current-generation marker-mode authority" not in message
    assert board.wire == []


def test_run_end_refusal_without_a_recovery_keeps_the_plain_message():
    manager, board = _manager()
    manager._semantic_marker_mode_generation = None
    transmitter = SemanticMarkerTransmitter(manager)

    with pytest.raises(RuntimeError) as info:
        transmitter.run_event("run-6", "RUN_END")

    assert "requires current-generation marker-mode authority" in str(info.value)
    assert CAUSE not in str(info.value)


def test_sd_close_under_recovery_is_attempted_and_names_the_cause():
    """PM ruling (d), PR #662: this generation owns the open SD session, so the
    close is attempted although recovery withdrew the marker authority (closing
    a file does not change the board configuration). This wire never replies,
    so the `//` probe fails closed as before and `j` is not sent; the close
    evidence names the plain cause, never the old ownership text."""

    manager, board = _manager()
    manager.require_configuration_recovery(REASON)

    with pytest.raises(RuntimeError) as info:
        asyncio.run(manager.close_physical_main_recording(close_delay_s=0.0))

    assert "does not own a physical SD/marker session requiring close" not in str(info.value)
    assert "//" in board.wire, "the close must be attempted under recovery"
    assert "j" not in board.wire, "no `//` reply: `j` is withheld as before"
    note = manager.physical_sd_session.get("closed_while_recovery_required") or ""
    assert CAUSE in note and WITHDREW in note and "CONFIG2" in note, manager.physical_sd_session


def test_sd_close_refusal_without_a_recovery_keeps_the_plain_message():
    manager, board = _manager()
    manager._semantic_marker_mode_generation = None

    with pytest.raises(RuntimeError) as info:
        asyncio.run(manager.close_physical_main_recording(close_delay_s=0.0))

    assert "does not own a physical SD/marker session requiring close" in str(info.value)
    assert CAUSE not in str(info.value)
