"""D-59: sync pulses pair each board time with the host MIDPOINT of send and
receive (Cristian's algorithm), not the receive time alone. Verification rule
(>=2 matched anchors, |drift| <= 2000 ppm) is unchanged; no RTT filtering."""

from __future__ import annotations

import random
from dataclasses import replace

import pytest

from eeg.acquisition.board_time import (
    BoardTimeMappingError,
    HostBoardAnchor,
    evaluate_sync_verification,
    fit_host_board_affine,
    match_sync_pulses,
)
from eeg.acquisition.sync_pulse_classification import classify_sync_pulses


def _synthetic_pulses(*, count=15, span_s=30.0, seed=7):
    """True board clock runs at exactly 1 ms per ms (0 ppm). The board stamps
    a pulse at host time send + d_out. Each direction has a SHARED slowly
    growing latency (2 -> 22 ms across the window, e.g. a filling USB queue)
    plus independent +/-1 ms asymmetric jitter."""

    rng = random.Random(seed)
    commands, packets = [], []
    for i in range(count):
        send = 1000.0 + i * span_s / (count - 1)
        common = 0.002 + 0.020 * i / (count - 1)
        d_out = common + rng.uniform(-0.001, 0.001)
        d_back = common + rng.uniform(-0.001, 0.001)
        board_ms = 5_000_000 + round((send + d_out - 1000.0) * 1000.0)
        commands.append({
            "command_identity": f"sync:{i}", "sync_command_id": f"sync:{i}",
            "host_send_monotonic_time": send, "host_send_time_s": send,
            "expected_packet_type": "C5", "serial_write_result": "ok",
        })
        packets.append({
            "packet_ordinal": i, "packet_identity": f"pkt:{i}",
            "board_time_ms": board_ms, "packet_type": "C5",
            "host_receive_monotonic_time": send + d_out + d_back,
            "host_receive_time_s": send + d_out + d_back,
        })
    return commands, packets


def test_anchor_carries_send_receive_midpoint_and_round_trip():
    commands, packets = _synthetic_pulses()
    anchors = match_sync_pulses(commands, packets)
    assert len(anchors) == 15
    for anchor, cmd, pkt in zip(anchors, commands, packets):
        assert anchor.host_send_time_s == pytest.approx(cmd["host_send_monotonic_time"])
        assert anchor.host_time_s == pytest.approx(pkt["host_receive_monotonic_time"])
        assert anchor.host_midpoint_s == pytest.approx(
            (anchor.host_send_time_s + anchor.host_time_s) / 2.0)
        assert anchor.round_trip_ms == pytest.approx(
            (anchor.host_time_s - anchor.host_send_time_s) * 1000.0)


def test_midpoint_fit_recovers_zero_drift_where_receive_time_fit_does_not():
    commands, packets = _synthetic_pulses()
    anchors = match_sync_pulses(commands, packets)
    midpoint_fit = fit_host_board_affine(anchors)
    # A receive-time-only fit == the same anchors with send time := receive time.
    receive_only = [replace(a, host_send_time_s=a.host_time_s) for a in anchors]
    receive_fit = fit_host_board_affine(receive_only)
    assert abs(midpoint_fit.drift_ppm) < 100.0
    assert abs(receive_fit.drift_ppm) > 300.0   # the test must discriminate
    assert abs(receive_fit.drift_ppm) > 5 * abs(midpoint_fit.drift_ppm)
    assert midpoint_fit.host_time_basis == "midpoint_send_receive"
    assert evaluate_sync_verification(anchors).verified is True


def test_fit_records_per_pulse_round_trip():
    commands, packets = _synthetic_pulses()
    fit = fit_host_board_affine(match_sync_pulses(commands, packets))
    assert len(fit.round_trip_ms) == 15
    assert all(rt is not None and rt > 0 for rt in fit.round_trip_ms)


def test_legacy_anchor_without_send_time_fails_closed():
    """Old records have receive time only. A midpoint cannot be invented, and
    silently using receive time would be a second clock-pairing method, so the
    fit raises and sync verification reports not verified with the reason."""

    legacy = [HostBoardAnchor("a", 1000, 1.001), HostBoardAnchor("b", 2000, 2.002)]
    with pytest.raises(BoardTimeMappingError, match="send time"):
        fit_host_board_affine(legacy)
    result = evaluate_sync_verification(legacy)
    assert result.verified is False
    assert "send time" in (result.reason or "")


def test_verification_rule_unchanged_two_anchors_and_2000_ppm():
    a = HostBoardAnchor("a", 1000, 1.010, host_send_time_s=1.000)
    b = HostBoardAnchor("b", 2000, 2.010, host_send_time_s=2.000)
    assert evaluate_sync_verification([a, b]).verified is True
    assert evaluate_sync_verification([a]).verified is False
    # 3000 ppm fast: host advances 1.003 s per board second
    c = HostBoardAnchor("c", 2000, 2.013, host_send_time_s=2.003)
    bad = evaluate_sync_verification([a, c])
    assert bad.verified is False and bad.drift_ppm == pytest.approx(3000.0, rel=1e-3)


def test_classification_records_round_trip_for_matched_pulses():
    commands, packets = _synthetic_pulses(count=4)
    out = classify_sync_pulses({"commands": commands, "packets": packets}, [])
    matched = [p for p in out["per_pulse"] if p["class"] == "matched"]
    assert len(matched) == 4
    assert all(p["round_trip_ms"] > 0 for p in matched)
