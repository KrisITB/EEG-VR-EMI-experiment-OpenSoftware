"""Session 13e Arm refusal (2026-10-23): a server-side stream-reader pause
must be visible and must not be reported as a board delivery failure.

Evidence (logs/server_session13e.log, primary checkout): Arm's
``eeg_preflight.board_streaming`` refused with ``seconds_since_last_sample=3.991``
while ``eeg_preflight.stream_loss_monitor`` passed in the same millisecond.  The
watchdog (``BrainFlowManager.record_sample_batch_result``) latches a loss after
``stream_loss_threshold_s`` of zero-row polls, so a passing monitor with a 4 s
stale sample means the stream reader did not poll the board at all for ~4 s --
a host-side pause.  Nothing logged it and the refusal text blamed the board.

These tests pin two things only: the reader's own poll time is recorded and a
pause between polls is logged, and the board_streaming refusal names a reader
pause as such.  The pass/fail rule and the 2.0 s window are unchanged.
"""

from __future__ import annotations

import logging
import time

import pytest

from eeg.board import BrainFlowManager
from eeg.eeg_preflight import _board_streaming_check

pytestmark = pytest.mark.tier1


def _streaming_manager() -> BrainFlowManager:
    manager = BrainFlowManager()
    manager.is_streaming = True
    manager._physical_streaming = True
    manager.stream_loss_threshold_s = 2.0
    return manager


def test_RED_every_watchdog_feed_records_the_reader_poll_time():
    manager = _streaming_manager()
    assert manager._stream_reader_last_poll_monotonic is None

    manager.record_sample_batch_result("NORMAL_EEG", 5, now=10.0)
    assert manager._stream_reader_last_poll_monotonic == 10.0
    # an empty batch is still a poll
    manager.record_sample_batch_result("NORMAL_EEG", 0, now=10.5)
    assert manager._stream_reader_last_poll_monotonic == 10.5
    # a suspended / impedance poll is still a poll
    manager.record_sample_batch_result("IMPEDANCE_TEST", 0, now=11.0)
    assert manager._stream_reader_last_poll_monotonic == 11.0


def test_RED_reset_clears_the_reader_poll_time():
    manager = _streaming_manager()
    manager.record_sample_batch_result("NORMAL_EEG", 5, now=10.0)

    manager.reset_stream_loss_watchdog()

    assert manager._stream_reader_last_poll_monotonic is None
    assert manager.stream_reader_last_pause_s is None


def test_RED_a_gap_between_reader_polls_is_logged_as_a_server_side_pause(caplog):
    manager = _streaming_manager()
    manager.record_sample_batch_result("NORMAL_EEG", 5, now=100.0)

    with caplog.at_level(logging.WARNING, logger="eeg-vr-emi.board"):
        manager.record_sample_batch_result("NORMAL_EEG", 500, now=104.0)

    messages = [r.getMessage() for r in caplog.records if r.name == "eeg-vr-emi.board"]
    assert any("EEG stream reader paused" in m and "4.000 s" in m for m in messages), messages
    assert any("server-side" in m for m in messages), messages
    assert manager.stream_reader_last_pause_s == pytest.approx(4.0)
    # the pause is diagnostic only: rows arrived, so no loss is latched
    assert manager.stream_loss_detected is False


def test_GREEN_normal_poll_spacing_logs_nothing(caplog):
    manager = _streaming_manager()
    with caplog.at_level(logging.WARNING, logger="eeg-vr-emi.board"):
        for i in range(50):
            manager.record_sample_batch_result("NORMAL_EEG", 4, now=200.0 + i * 0.03)

    assert not [r for r in caplog.records if "paused" in r.getMessage()]
    assert manager.stream_reader_last_pause_s is None


def test_RED_board_streaming_names_a_reader_pause_and_still_refuses():
    """The 13e case: last sample 3.99 s old AND the reader has not polled for
    3.99 s.  Still a refusal (policy unchanged), but the message says the
    server stopped reading, not that the board stopped delivering."""

    manager = _streaming_manager()
    stale = time.monotonic() - 3.991
    manager._stream_loss_last_successful_sample_monotonic = stale
    manager._stream_reader_last_poll_monotonic = stale

    result = _board_streaming_check(manager, "hardware")

    assert result["passed"] is False
    assert result["detail"]["delivering_samples"] is False
    assert result["detail"]["reader_paused"] is True
    assert result["detail"]["seconds_since_last_reader_poll"] == pytest.approx(3.991, abs=0.2)
    assert "stream reader" in result["message"]
    assert "not evidence that the board stopped" in result["message"]
    assert "not delivered a sample recently" not in result["message"]
    assert result["action"] == "Run the pre-run checks again"  # Phase 7 step (a) (old -> successor): "Press Arm again"


def test_GREEN_board_silence_while_the_reader_polls_keeps_the_board_message():
    """Dongle pulled: the reader keeps polling (fresh poll time) but no row
    arrives.  The original board-delivery refusal is kept."""

    manager = _streaming_manager()
    manager._stream_loss_last_successful_sample_monotonic = time.monotonic() - 12.0
    manager._stream_reader_last_poll_monotonic = time.monotonic()

    result = _board_streaming_check(manager, "hardware")

    assert result["passed"] is False
    assert result["detail"]["reader_paused"] is False
    assert "not delivered a sample recently" in result["message"]
    assert result["action"] == "In the side panel, set EEG to Off, then Real"


def test_GREEN_fresh_delivery_passes_and_reports_the_reader_poll_age():
    manager = _streaming_manager()
    now = time.monotonic()
    manager._stream_loss_last_successful_sample_monotonic = now
    manager._stream_reader_last_poll_monotonic = now

    result = _board_streaming_check(manager, "hardware")

    assert result["passed"] is True
    assert result["detail"]["reader_paused"] is False
    assert result["detail"]["seconds_since_last_reader_poll"] is not None
