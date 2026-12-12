"""P15 / D-130 (T-274): the D-50 headset response check drives ALL TWELVE
directed transitions between 72, 80, 90 and 120 Hz, each exactly once
(an Eulerian circuit over the complete directed graph on four rates).

The settling statistic (max of the measured values x 1.5, block above 2.0 s)
is unchanged and does not depend on how many measurements there are."""
from __future__ import annotations

import itertools

import pytest

from vr.refresh_response_check import (
    HEADSET_RESPONSE_CHECK_SEQUENCE_HZ as SEQ,
    SETTLE_BLOCK_THRESHOLD_S,
    SETTLE_MARGIN,
    TOTAL_CHANGES,
    drive_headset_response_sequence,
    evaluate_headset_response_measurements,
)

RATES = (72, 80, 90, 120)


def test_sequence_is_an_eulerian_circuit_over_all_twelve_ordered_pairs():
    pairs = list(zip(SEQ, SEQ[1:]))
    expected = {(a, b) for a, b in itertools.permutations(RATES, 2)}
    assert len(expected) == 12
    assert len(pairs) == 12
    assert set(pairs) == expected          # every ordered pair ...
    assert len(set(pairs)) == len(pairs)   # ... exactly once
    assert all(a != b for a, b in pairs)   # consecutive entries differ
    assert SEQ[0] == SEQ[-1]               # closed circuit


def test_measurement_plan_drives_twelve_transitions_one_measurement_each():
    calls = []

    def driver(hz):
        calls.append(hz)
        return (0.0, 0.5)

    ms = drive_headset_response_sequence(driver)
    assert TOTAL_CHANGES == 12
    assert len(ms) == 12
    assert calls == list(SEQ)  # pre-roll + 12 commanded changes
    assert [(m["from_hz"], m["to_hz"]) for m in ms] == list(zip(SEQ, SEQ[1:]))
    assert all(set(m) == {"from_hz", "to_hz", "settle_s"} for m in ms)


def test_settling_statistic_is_still_max_times_margin_on_twelve_values():
    values = [0.4, 0.5, 0.6, 0.43, 1.0, 0.55, 0.62, 0.7, 0.45, 0.52, 0.9, 0.48]
    ev = evaluate_headset_response_measurements(values)
    assert ev["slowest_settle_s"] == pytest.approx(1.0)
    assert ev["derived_window_s"] == pytest.approx(1.0 * SETTLE_MARGIN)
    assert SETTLE_MARGIN == 1.5 and SETTLE_BLOCK_THRESHOLD_S == 2.0
    assert ev["blocked"] is False
    assert evaluate_headset_response_measurements(values[:-1] + [2.1])["blocked"] is True
    with pytest.raises(Exception):
        evaluate_headset_response_measurements(values[:7])  # old count refused
