"""Hardware session 9: the contact scan ran on a link already reported dead
(STREAM LOSS 18:57:23, scan from 18:57:33, CH01 4/625). Every path that would
send a board command for a contact scan or the quality-limits press must
refuse FIRST when no samples arrived in the last ~2 s.

Fakes only: no board, no port."""

from __future__ import annotations

import asyncio
import time

import pytest

import eeg.operational_qc.contact_then_record as cthr
from eeg.impedance import measure_all
from eeg.operational_qc.stream_link_guard import (
    STREAM_LOST_MESSAGE,
    StreamLostError,
    stream_lost_reason,
)

pytestmark = pytest.mark.tier1


class _CommandCountingBoard:
    def __init__(self):
        self.commands = []

    def config_board(self, command):
        self.commands.append(command)
        return "Success"

    def stop_stream(self):
        self.commands.append("stop_stream")

    def start_stream(self, *a, **k):
        self.commands.append("start_stream")


class _Bfm:
    """Non-emulator manager with a controllable last-sample age."""

    def __init__(self, age_s, *, detected=False):
        self.board = _CommandCountingBoard()
        self.is_streaming = True
        self.is_emulator = False
        self.source_mode = "hardware"
        self._physical_streaming = True
        self._impedance_running = False
        self._operational_qc_capture_running = False
        self.stream_loss_detected = detected
        self._stream_loss_last_successful_sample_monotonic = (
            None if age_s is None else time.monotonic() - age_s
        )


def test_message_is_the_operator_wording():
    assert STREAM_LOST_MESSAGE == (
        "EEG stream lost — switch the board off and on "
        "(board stopped responding, most likely battery or radio)"
    )


def test_fresh_samples_pass_and_stale_or_missing_or_latched_refuse():
    assert stream_lost_reason(_Bfm(0.2)) is None
    assert stream_lost_reason(_Bfm(10.0)) == STREAM_LOST_MESSAGE
    assert stream_lost_reason(_Bfm(None)) == STREAM_LOST_MESSAGE
    assert stream_lost_reason(_Bfm(0.1, detected=True)) == STREAM_LOST_MESSAGE


def test_emulator_is_not_judged_by_the_hardware_link_guard():
    bfm = _Bfm(10.0)
    bfm.is_emulator = True
    bfm.source_mode = "emulator"
    assert stream_lost_reason(bfm) is None


def test_contact_then_record_refuses_before_any_board_command():
    cthr.OPERATION.reset()
    bfm = _Bfm(10.0)
    called = []

    async def record_fn(identity):
        called.append(identity)
        return 200, {}

    status, body = asyncio.run(
        cthr.run_contact_then_record(
            object(), bfm, recording_duration_s=1.0, record_fn=record_fn
        )
    )
    assert status == 409
    assert body["error"] == STREAM_LOST_MESSAGE
    assert bfm.board.commands == [] and called == []
    assert bfm._impedance_running is False
    assert cthr.OPERATION.snapshot().get("state") in (None, "idle")


def test_measure_all_refuses_before_any_board_command():
    bfm = _Bfm(10.0)
    with pytest.raises(StreamLostError) as info:
        asyncio.run(measure_all(bfm, None, channels=[1]))
    assert str(info.value) == STREAM_LOST_MESSAGE
    assert bfm.board.commands == []


def test_measure_all_refuses_when_loss_is_latched_even_if_timestamp_looks_fresh():
    # The stream loop refreshes the timestamp while IMPEDANCE_TEST is observed,
    # so the latched loss flag must refuse on its own.
    bfm = _Bfm(0.1, detected=True)
    with pytest.raises(StreamLostError):
        asyncio.run(measure_all(bfm, None, channels=[1, 2]))
    assert bfm.board.commands == []


def test_quality_limits_press_refuses_before_any_board_command(monkeypatch):
    import eeg.routes_diagnostics_calibration_qc as routes

    cthr.OPERATION.reset()
    bfm = _Bfm(10.0)
    monkeypatch.setattr(routes, "headset_run_active_reason", lambda state: None)
    monkeypatch.setattr(routes, "_both_hardware_refusal", lambda state: None)
    monkeypatch.setattr(routes, "live_device_identity", lambda state, b: {})
    status, body = asyncio.run(routes.run_quality_limits_capture(object(), bfm))
    assert status == 409 and body["error"] == STREAM_LOST_MESSAGE
    assert bfm.board.commands == []


@pytest.mark.parametrize("path", ["/api/impedance", "/api/impedance/1"])
def test_impedance_routes_refuse_with_409_and_send_no_board_command(path):
    from types import SimpleNamespace

    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from eeg.routes_board import register_board_routes

    bfm = _Bfm(10.0)
    app = FastAPI()
    register_board_routes(app, SimpleNamespace(), bfm, None)
    response = TestClient(app, raise_server_exceptions=False).post(path)
    assert response.status_code == 409
    assert response.json() == {"error": STREAM_LOST_MESSAGE}
    assert bfm.board.commands == [] and bfm._impedance_running is False
