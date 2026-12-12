"""D-98: slices placed on the computer's clock from marker send times.

The synthetic world has a known truth: the board samples at 250.4 Hz against the host clock (0.16 %
fast, as measured), the live stamps count 8 ms per live row from the first row (so they run ahead of the
host), and the frames look like the real ones: 34 bytes with values that repeat, sent twice (a 0.1 s gap
between the attempts), 1.42 s before CONDITION_START. Hidden board pauses sit before a frame (60 ms),
inside a frame (20 ms), between a frame and CONDITION_START (120 ms) and inside a slice (300 ms). The
truth start row of a slice is the row sampled at CONDITION_START. The live observations carry a running
command ordinal that starts at 6,678, as in the real recordings, and one live byte is lost.
"""

from __future__ import annotations

import json
import math

import numpy as np
import pytest

from eeg.extraction.contracts import (
    DEFAULT_LATENCY_ALLOWANCE_MS,
    ExtractionError,
    RunExtractionConfig,
)
from eeg.extraction.host_placement import (
    C3_TOLERANCE_S,
    COMPARISON_LATENCY_ALLOWANCES_MS,
    MIN_PAIRED_BYTES,
    LIVE_BRACKET_TOLERANCE_S,
    board_model,
    c3_live_report,
    c3_report,
    guard_consequence,
    live_lag_table,
    live_lags,
    load_send_attempts,
    match_attempts,
    placement_constants,
    placement_sensitivity,
    select_live_host,
    select_sd_host,
    unplaceable_epochs,
)
from eeg.extraction.integrity import SOURCE_MAP_DTYPE, ScientificRows
from eeg.extraction.live_selection import select_live
from eeg.extraction.sd_selection import normalize_fit, select_sd

F_BOARD = 250.4
T0 = 1000.0
EPOCHS = 12
CYCLE_S = 13.0
FIRST_START = 20.0 + T0
FRAME = [108, 79, 57, 95, 57, 41, 79, 44, 40, 103, 77, 95, 111, 110, 57, 102, 57, 40, 57, 57, 41, 95, 57, 57, 57, 107, 57, 111, 41, 103, 40, 104, 79, 108]
ORDINAL_BASE = 6678  # the observation file's command ordinal is a session-wide running count


def _start(i: int) -> float:
    return FIRST_START + i * CYCLE_S


#: (host time after which the board stops, seconds lost). Epoch 3: inside its slice (start unaffected); 5.x: before
#: epoch 9's frame; epoch 6: inside the second attempt of its frame; epoch 7: between the frame and CONDITION_START.
PAUSES = [
    (_start(3) + 5.0, 0.30),
    (_start(6) - 1.80, 0.020),
    (_start(7) - 1.40, 0.12),
    (_start(9) - 3.50, 0.06),
    (_start(10) - 1.42 - 0.15, 0.020),  # inside the last quarter of epoch 10's second attempt
]
BRACKET_EPOCHS = [3, 7, 8]  # a pause lies between the onset frame and the next anchor (epoch 8: the 60 ms before frame 9)


def _row_at(host_time: float) -> float:
    lost = sum(p for after, p in PAUSES if host_time > after)
    return F_BOARD * (host_time - T0 - lost)


def _frame_bytes(i: int) -> list[int]:
    data = list(FRAME)
    for j in (6, 7, 8, 13):
        data[j] = 40 + (7 * j + 3 * i) % 50
    return data


def _world(*, lose_card: tuple[tuple[int, int, int], ...] = (), lose_obs: int | None = None):
    """Attempts, card markers and live observations. ``lose_card``: (epoch, attempt, trailing bytes lost)."""
    starts = [_start(i) for i in range(EPOCHS)]
    attempts, markers, observations = [], [], []
    for i, ts in enumerate(starts):
        for number, begin in ((1, ts - 1.42 - 0.769 - 0.66), (2, ts - 1.42 - 0.66)):
            sends = [begin + 0.02 * k for k in range(34)]
            data = _frame_bytes(i)
            attempts.append({"frame_type": "CONDITION_ONSET", "sequence_index": i, "attempt": number, "sends": sends, "bytes": data})
            lost = next((n for e, a, n in lose_card if (e, a) == (i, number)), 0)
            for k, (send, byte) in enumerate(zip(sends, data)):
                row = math.ceil(_row_at(send))
                if k < len(data) - lost:
                    markers.append((row, byte))
                observations.append({"marker_byte": byte, "host_observation_timestamp_s": T0 + 0.01 + 0.008 * (row // 2)})
    if lose_obs is not None:
        del observations[lose_obs]
    for ordinal, row in enumerate(observations):
        row["command_ordinal"] = ORDINAL_BASE + ordinal
        row["dropped"] = row["missing"] = False
    for item in attempts:
        item["first_send"], item["last_send"] = item["sends"][0], item["sends"][-1]
    return starts, attempts, markers, observations


def _boundaries(starts):
    return [
        {"boundary_status": "identified", "issues": [], "sequence_index": i, "start_time": ts, "start_host_monotonic_s": ts, "end_time": ts + 10.0, "host_clock_domain": "lsl_local_clock.v1"}
        for i, ts in enumerate(starts)
    ]


def _live_rows(count):
    stamps = T0 + 0.01 + 0.008 * np.arange(count)
    return ScientificRows(np.zeros((count, 16)), stamps, np.zeros(count, dtype=SOURCE_MAP_DTYPE), [], [], True)


def _fit():
    return normalize_fit({"primary_fit": {"intercept": T0, "slope": 1.0 / 250.0, "mapping_direction": "sample_to_time", "target_clock_domain": "lsl_local_clock.v1"}})


def _lags(attempts, observations, tmp_path):
    path = tmp_path / "obs.jsonl"
    path.write_text("\n".join(json.dumps(row) for row in observations), encoding="utf-8")
    return live_lags(attempts, path), live_lag_table(attempts, path)


@pytest.fixture()
def world():
    starts, attempts, markers, observations = _world()
    return starts, attempts, markers, observations, board_model(match_attempts(attempts, markers), attempts=attempts)


def _truth_ok(i: int) -> bool:
    return i != 7  # the pause between the frame and CONDITION_START cannot be located (open in D-98)


def test_board_rate_is_recovered_against_the_host_clock(world):
    *_, model = world
    assert model["rate_hz"] == pytest.approx(F_BOARD, abs=0.02)
    steps = [abs(s) for s in model["steps"] if abs(s) > 0.006]
    assert any(abs(s - 0.30) < 0.02 for s in steps) and any(abs(s - 0.12) < 0.02 for s in steps)


def test_repeated_byte_values_pair_to_their_own_rows_in_every_attempt(world):
    """Byte 57 appears 11 times in a frame and 108 at four places; every kept pair must be the right row."""
    _, attempts, _, _, _ = world
    starts, attempts, markers, _ = _world()
    matched = match_attempts(attempts, markers)
    assert len(matched) == 2 * EPOCHS
    by_send = {send: row for a in attempts for send, row in zip(a["sends"], [math.ceil(_row_at(s)) for s in a["sends"]])}
    for item in matched:
        assert len(item["rows"]) >= 30 or (item["sequence_index"], item["attempt"]) in ((6, 2), (10, 2))
        assert all(abs(row - by_send[send]) == 0 for row, send in zip(item["rows"], item["sends"]))


def test_sd_slice_starts_at_condition_start_on_the_host_clock(world):
    starts, _, _, _, model = world
    for boundary in _boundaries(starts):
        selected = select_sd_host(10_000_000, boundary, _fit(), model)
        assert selected["status"] == "selected" and selected["count"] == 2500
        truth = _row_at(boundary["start_time"])
        if not _truth_ok(boundary["sequence_index"]):
            assert selected["start"] - truth == pytest.approx(0.12 * F_BOARD, abs=2.0)
            continue
        assert abs(selected["start"] - truth) <= 1.5, (boundary["sequence_index"], selected["start"], truth)


def test_a_pause_inside_the_frame_places_the_slice_from_the_later_bytes(world):
    starts, _, _, _, model = world
    boundary = _boundaries(starts)[6]
    selected = select_sd_host(10_000_000, boundary, _fit(), model)
    assert abs(selected["start"] - _row_at(boundary["start_time"])) <= 1.5
    assert selected["placement"]["anchor_bytes_dropped"] > 0 and selected["placement"]["c3a_anchor_ok"]


def test_lost_trailing_card_bytes_are_not_paired_to_the_next_attempt(world):
    starts, attempts, markers, *_ = _world(lose_card=((5, 1, 4), (5, 2, 3), (8, 2, 5)))
    model = board_model(match_attempts(attempts, markers))
    for i in (5, 8):
        selected = select_sd_host(10_000_000, _boundaries(starts)[i], _fit(), model)
        assert abs(selected["start"] - _row_at(starts[i])) <= 1.5


def test_a_frame_with_too_few_bytes_is_not_an_anchor():
    starts, attempts, markers, *_ = _world(lose_card=((4, 2, 31),))
    model = board_model(match_attempts(attempts, markers))
    selected = select_sd_host(10_000_000, _boundaries(starts)[4], _fit(), model)
    # attempt 2 has 3 bytes left (under MIN_PAIRED_BYTES): the epoch is placed from attempt 1, not from a stub
    assert MIN_PAIRED_BYTES > 3
    assert selected["status"] == "selected" and abs(selected["start"] - _row_at(starts[4])) <= 1.5
    assert selected["placement"]["anchor_index"] != 2 * 4 + 1 and selected["placement"]["anchor_bytes_kept"] >= MIN_PAIRED_BYTES


def test_legacy_live_clock_placement_starts_early_and_the_new_placement_does_not(world):
    starts, _, _, _, model = world
    boundaries = _boundaries(starts)
    legacy = select_sd(10_000_000, boundaries[2], _fit())
    new = select_sd_host(10_000_000, boundaries[2], _fit(), model)
    truth = _row_at(boundaries[2]["start_time"])
    assert truth - legacy["start"] > 15
    assert abs(new["start"] - truth) <= 1.5


def test_c3a_independent_attempts_and_c3b_pause_in_bracket(world):
    """C3a/C3b, measured from attempts not used to place the slice (attempt 1) and from the next frame."""
    starts, _, _, _, model = world
    boundaries = _boundaries(starts)
    selections = [select_sd_host(10_000_000, b, _fit(), model) for b in boundaries]
    report = c3_report(selections, boundaries)
    assert C3_TOLERANCE_S == 0.008 and report["tolerance_ms"] == 8.0
    assert report["c3a_failures"] == []
    for row in report["epochs"]:
        if row["sequence_index"] in (6, 10):  # a pause inside the frame moves the attempts' offsets apart
            continue
        assert row["independent_error_ms"] is not None and row["independent_error_ms"] <= 8.0
    assert report["c3b_epochs_with_pause_in_bracket"] == BRACKET_EPOCHS
    # the guard is real: a slice placed 200 ms early (a live-clock lag) shows in both readings
    placed = selections[5]["placement"]
    placed["c3a_independent_errors_s"] = [e - 0.2 for e in placed["c3a_independent_errors_s"]]
    assert 5 in c3_report(selections, boundaries)["c3a_attempts_disagree"]


def test_c3a_fails_closed_when_the_anchor_is_not_internally_consistent(world):
    starts, _, _, _, model = world
    boundary = _boundaries(starts)[4]
    k = 2 * 4 + 1
    kept = model["attempts"][k]
    kept["rows"], kept["sends"] = kept["rows"][:3], kept["sends"][:3]
    selected = select_sd_host(10_000_000, boundary, _fit(), model)
    assert selected["status"] == "c3a_failed"
    listed = unplaceable_epochs([selected], [{"status": "selected"}], [boundary])
    assert listed == [{"sequence_index": 4, "reasons": ["sd: c3a_failed"]}]


def test_pause_inside_a_slice_is_unchanged_fixed_length(world):
    starts, _, _, _, model = world
    selected = select_sd_host(10_000_000, _boundaries(starts)[3], _fit(), model)
    assert selected["end"] - selected["start"] == 2500  # no new pause rule: still exactly 2,500 rows


def test_latency_allowance_is_a_named_default_of_zero_and_moves_the_start_earlier(world):
    starts, _, _, _, model = world
    assert DEFAULT_LATENCY_ALLOWANCE_MS == 0.0
    boundary = _boundaries(starts)[2]
    base = select_sd_host(10_000_000, boundary, _fit(), model)
    late = select_sd_host(10_000_000, boundary, _fit(), model, latency_ms=54.0)
    assert base["start"] - late["start"] == pytest.approx(0.054 * F_BOARD, abs=1.01)


def test_live_pairing_is_by_content_not_by_the_session_ordinal(world, tmp_path):
    """The ordinals start at 6,678 and one live byte is lost; the lags must still be the true ones."""
    starts, attempts, _, _, _ = world
    _, _, _, observations = _world(lose_obs=17)
    lags, table = _lags(attempts, observations, tmp_path)
    assert min(o["command_ordinal"] for o in observations) == ORDINAL_BASE
    assert len(lags) == 2 * EPOCHS  # the lost byte costs one attempt a byte, not its lag
    for key, lag in lags.items():
        attempt = next(a for a in attempts if (a["frame_type"], a["sequence_index"], a["attempt"]) == key)
        sends = attempt["sends"][-8:] if key[1:] == (10, 2) else attempt["sends"]  # a pause in its last quarter: the later bytes set the lag
        truth = np.median([T0 + 0.01 + 0.008 * (math.ceil(_row_at(s)) // 2) - s for s in sends])
        assert lag == pytest.approx(truth, abs=0.009)
    assert table[("CONDITION_ONSET", 0, 1)]["n"] >= 32


def test_live_slice_follows_the_computer_clock_and_the_comparison_reports_25_and_54(world, tmp_path):
    starts, attempts, _, _, model = world
    _, _, _, observations = _world(lose_obs=40)
    lags, _ = _lags(attempts, observations, tmp_path)
    boundaries = _boundaries(starts)
    rows = _live_rows(30_000)
    for boundary in boundaries:
        live = select_live_host(rows, boundary, lags, model["rate_hz"], attempts=attempts)
        if not _truth_ok(boundary["sequence_index"]):
            continue
        truth_row = math.ceil(_row_at(boundary["start_time"]) / 2.0)
        assert abs(live["start"] - truth_row) <= 2, (boundary["sequence_index"], live["start"], truth_row)
    legacy = select_live(rows, boundaries[2])
    assert math.ceil(_row_at(boundaries[2]["start_time"]) / 2.0) - legacy["start"] > 5  # the live clock runs ahead
    table = placement_sensitivity(boundaries, _fit(), model, rows, lags, attempts, row_count=10_000_000)
    assert COMPARISON_LATENCY_ALLOWANCES_MS == (0.0, 25.0, 54.0)
    entry = table[2]
    assert set(entry["sd_start_by_allowance_ms"]) == {"0", "25", "54"}
    assert entry["sd_start_by_allowance_ms"]["0"] > entry["sd_start_by_allowance_ms"]["25"] > entry["sd_start_by_allowance_ms"]["54"]
    assert entry["live_start_by_allowance_ms"]["0"] >= entry["live_start_by_allowance_ms"]["54"]


def test_a_live_lag_is_refused_when_too_few_bytes_support_it_or_they_disagree(world, tmp_path):
    starts, attempts, _, observations, _ = world
    # (a) only 3 observed bytes of epoch 2's second attempt: refused
    cut = [o for k, o in enumerate(observations) if not (2 * 34 * 2 + 34 + 3 <= k < 2 * 34 * 2 + 68)]
    lags, _ = _lags(attempts, cut, tmp_path)
    assert ("CONDITION_ONSET", 2, 2) not in lags and ("CONDITION_ONSET", 2, 1) in lags
    # (b) the bytes of epoch 5's first attempt fall in three groups 100 ms apart: they disagree, refused
    skewed = [dict(o) for o in observations]
    for k in range(5 * 68, 5 * 68 + 34):
        skewed[k]["host_observation_timestamp_s"] += 0.1 * (k % 3)
    lags, _ = _lags(attempts, skewed, tmp_path)
    assert ("CONDITION_ONSET", 5, 1) not in lags and ("CONDITION_ONSET", 6, 2) in lags  # refused, and the pairing resumes
    listed = unplaceable_epochs([{"status": "selected"}], [{"status": "host_placement_unavailable"}], _boundaries(starts)[:1])
    assert listed[0]["reasons"] == ["live: no usable lag at the onset frame"]


def test_missing_send_times_fail_closed():
    with pytest.raises(ExtractionError) as caught:
        board_model([])
    assert caught.value.code == "host_send_times_unmatched"


def test_load_send_attempts_orders_bytes(tmp_path):
    path = tmp_path / "evidence.v2.jsonl"
    rows = [
        {"frame_type": "CONDITION_ONSET", "sequence_index": 1, "attempts": [{"attempt_number": 1, "marker_writes": [
            {"host_send_monotonic_time_s": 10.0, "marker_byte": 41}, {"host_send_monotonic_time_s": 10.02, "marker_byte": 42}]}]},
        {"frame_type": "RUN_START", "sequence_index": None, "attempts": [{"attempt_number": 1, "marker_writes": [
            {"host_send_monotonic_time_s": 5.0, "marker_byte": 40}]}, {"attempt_number": 2}]},
    ]
    path.write_text("\n".join(json.dumps(r) for r in rows), encoding="utf-8")
    loaded = load_send_attempts(path)
    assert [a["frame_type"] for a in loaded] == ["RUN_START", "CONDITION_ONSET"]
    assert loaded[1]["first_send"] == 10.0 and loaded[1]["last_send"] == 10.02


def test_the_latency_allowance_is_part_of_the_extraction_config_id():
    default = RunExtractionConfig()
    assert default.effective_extraction_config_id == default.extraction_config_id
    at_25 = RunExtractionConfig(latency_allowance_ms=25.0)
    at_54 = RunExtractionConfig(latency_allowance_ms=54.0)
    assert len({default.effective_extraction_config_id, at_25.effective_extraction_config_id, at_54.effective_extraction_config_id}) == 3
    assert at_25.effective_extraction_config_id.endswith("_lat25ms")


def test_the_placement_constants_are_recorded():
    constants = placement_constants()
    for name in ("PAUSE_STEP_S", "C3_TOLERANCE_S", "MIN_PAIRED_BYTES", "BYTE_OUTLIER_S", "PAIRING_NARROW_CANDIDATES"):
        assert name in constants


def test_a_card_stretch_break_lets_rows_jump_forward_without_losing_the_pairing():
    """Rows across a stream stop/start do not follow host time (the synthetic card lays 150 s of impedance rows between
    RUN_START and the first epoch); the break rows are passed in so the forward bound is waived only there."""
    starts, attempts, markers, *_ = _world()
    jump = 40_000
    split = next(row for row, _ in markers if row > _row_at(starts[0]) - 100) - 1
    moved = [(row + jump if row > split else row, byte) for row, byte in markers]
    unbroken = match_attempts(attempts, moved)
    assert len(unbroken) < 2 * EPOCHS  # without the break the first frames after the jump cannot pair
    broken = match_attempts(attempts, moved, [split + jump])
    assert len(broken) == 2 * EPOCHS
    model = board_model(broken, stretch={"first_row": split + jump, "end_row": 10**8})
    assert select_sd_host(10**8, _boundaries(starts)[2], _fit(), model)["status"] == "selected"


# --- eeg-review round 2 ----------------------------------------------------------------------------------


def test_a_frame_missing_half_its_live_bytes_does_not_borrow_its_identical_second_attempt(world, tmp_path):
    """Run 11 seq 64: attempt 1 lost most of its live observations and took attempt 2's, 0.77 s later."""
    starts, attempts, _, observations, _ = world
    cut = [o for k, o in enumerate(observations) if not (5 * 68 + 4 <= k < 5 * 68 + 26)]  # 22 of epoch 5's 34 attempt-1 bytes lost
    lags, table = _lags(attempts, cut, tmp_path)
    attempt2 = next(a for a in attempts if (a["sequence_index"], a["attempt"]) == (5, 2))
    truth2 = np.median([T0 + 0.01 + 0.008 * (math.ceil(_row_at(s)) // 2) - s for s in attempt2["sends"]])
    assert ("CONDITION_ONSET", 5, 1) not in lags  # refused: under half its bytes
    assert lags[("CONDITION_ONSET", 5, 2)] == pytest.approx(truth2, abs=0.009)
    # and a fully observed attempt 1 gives the same lag as attempt 2 (within the board's gain over 0.77 s)
    assert abs(lags[("CONDITION_ONSET", 4, 1)] - lags[("CONDITION_ONSET", 4, 2)]) < 0.005


def test_the_live_anchor_is_recorded_and_the_live_c3_flags_rows_lost_between_the_frames(world, tmp_path):
    starts, attempts, _, observations, model = world
    lags, _ = _lags(attempts, observations, tmp_path)
    boundaries = _boundaries(starts)
    rows = _live_rows(30_000)
    selections = [select_live_host(rows, b, lags, model["rate_hz"], attempts=attempts) for b in boundaries]
    report = c3_live_report(selections, boundaries)
    assert report["tolerance_ms"] == LIVE_BRACKET_TOLERANCE_S * 1000.0
    assert all(r["anchor_attempt"] == 2 and r["anchor_is_last_attempt"] for r in report["epochs"])
    # the 300 ms (epoch 3), 120 ms (epoch 7) and 60 ms (epoch 8) pauses lie between the onset frame and the next frame
    assert {3, 7, 8} <= set(report["rows_lost_or_pause_in_bracket"])
    assert 0 not in report["rows_lost_or_pause_in_bracket"] and 2 not in report["rows_lost_or_pause_in_bracket"]
    # recorded, not corrected: epoch 7's start still follows the lag at its own frame
    assert selections[7]["placement"]["bracket_deviation_ms"] < -100.0


def test_a_live_lag_that_rises_after_the_frame_refuses_the_epoch(world, tmp_path):
    starts, attempts, _, observations, model = world
    lags, _ = _lags(attempts, observations, tmp_path)
    lags[("CONDITION_ONSET", 3, 1)] += 0.05  # the next frame (epoch 3 attempt 1) now reads 50 ms higher than epoch 2's: impossible
    selected = select_live_host(_live_rows(30_000), _boundaries(starts)[2], lags, model["rate_hz"], attempts=attempts)
    assert selected["status"] == "c3_sign_violation"
    assert unplaceable_epochs([{"status": "selected"}], [selected], _boundaries(starts)[2:3])[0]["reasons"][0].startswith("live: c3_sign_violation")


def test_the_two_attempts_must_give_the_same_live_lag(world, tmp_path):
    starts, attempts, _, observations, model = world
    lags, _ = _lags(attempts, observations, tmp_path)
    lags[("CONDITION_ONSET", 2, 2)] += 0.05
    selected = select_live_host(_live_rows(30_000), _boundaries(starts)[2], lags, model["rate_hz"], attempts=attempts)
    assert selected["status"] == "live_lag_inconsistent"


def test_the_anchor_attempt_number_is_recorded_and_a_non_last_anchor_is_flagged():
    starts, attempts, markers, *_ = _world(lose_card=((4, 2, 31),))  # attempt 2 keeps 3 bytes: dropped from the model
    model = board_model(match_attempts(attempts, markers), attempts=attempts)
    placed = select_sd_host(10_000_000, _boundaries(starts)[4], _fit(), model)["placement"]
    assert placed["anchor_attempt"] == 1 and placed["anchor_is_last_attempt"] is False
    normal = select_sd_host(10_000_000, _boundaries(starts)[1], _fit(), board_model(match_attempts(attempts, markers), attempts=attempts))["placement"]
    assert normal["anchor_attempt"] == 2 and normal["anchor_is_last_attempt"] is True


def test_a_misplaced_anchor_is_caught_by_the_independent_readings(world):
    """R4/R7: shift the anchor attempt's rows; a positive independent reading or a negative backward reading refuses."""
    starts, attempts, markers, *_ = _world()
    model = board_model(match_attempts(attempts, markers), attempts=attempts)
    k = next(i for i, a in enumerate(model["attempts"]) if (a["sequence_index"], a["attempt"]) == (4, 2))
    later_k = model["offsets"].copy()
    # anchor read 10 rows late: its offset is 10 rows smaller; attempt 1 then reads positive beyond tolerance
    model["offsets"][k] = later_k[k] - 10 / F_BOARD
    selected = select_sd_host(10_000_000, _boundaries(starts)[4], _fit(), model)
    assert selected["status"] == "c3_sign_failed"
    assert unplaceable_epochs([selected], [{"status": "selected"}], _boundaries(starts)[4:5])[0]["reasons"] == ["sd: c3_sign_failed"]
    # anchor read 10 rows early: the next frame's reading is then negative beyond tolerance: also refused
    model["offsets"][k] = later_k[k] + 10 / F_BOARD
    assert select_sd_host(10_000_000, _boundaries(starts)[4], _fit(), model)["status"] == "c3_sign_failed"
    # the next frame's reading negative beyond tolerance (before the anchor): impossible
    model["offsets"][k] = later_k[k]
    nxt = k + 1
    model["offsets"][nxt] = later_k[nxt] - 0.05
    assert select_sd_host(10_000_000, _boundaries(starts)[4], _fit(), model)["status"] == "c3_sign_failed"


def test_a_pause_in_the_last_part_of_the_anchor_frame_places_from_the_trailing_bytes(world):
    starts, _, _, _, model = world
    selected = select_sd_host(10_000_000, _boundaries(starts)[10], _fit(), model)
    assert abs(selected["start"] - _row_at(starts[10])) <= 1.5
    assert selected["placement"]["anchor_bytes_dropped"] > 0


# --- eeg-review round 3 (record only) ---------------------------------------------------------------------


def _live_c3(world, tmp_path, tweak=None, extra_attempts=()):
    starts, attempts, _, observations, model = world
    lags, _ = _lags(attempts, observations, tmp_path)
    if tweak:
        tweak(lags)
    attempts = [*attempts, *extra_attempts]
    boundaries = _boundaries(starts)
    selections = [select_live_host(_live_rows(30_000), b, lags, model["rate_hz"], attempts=attempts) for b in boundaries]
    return boundaries, selections, c3_live_report(selections, boundaries)


def test_the_live_bracket_ends_at_the_next_onset_frame_not_at_run_end(world, tmp_path):
    """Seq 95 in the real Runs had RUN_END 345-406 s later on a re-anchored clock and was flagged in every Run."""
    run_end = {"frame_type": "RUN_END", "sequence_index": None, "attempt": 1, "sends": [_start(EPOCHS - 1) + 400.0 + 0.02 * k for k in range(38)], "bytes": [1] * 38}
    run_end["first_send"], run_end["last_send"] = run_end["sends"][0], run_end["sends"][-1]
    _, selections, report = _live_c3(world, tmp_path, lambda lags: lags.update({("RUN_END", -1, 1): 20.0}), [run_end])
    last = selections[EPOCHS - 1]["placement"]
    assert last["bracket_deviation_ms"] is None and not last["rows_lost_or_pause_in_bracket"]
    assert (EPOCHS - 1) not in report["rows_lost_or_pause_in_bracket"]


def test_live_attempts_that_disagree_are_listed(world, tmp_path):
    _, _, report = _live_c3(world, tmp_path, lambda lags: lags.update({("CONDITION_ONSET", 2, 1): lags[("CONDITION_ONSET", 2, 2)] + 0.03}))
    assert 2 in report["attempts_disagree"] and 0 not in report["attempts_disagree"]  # a sibling difference of about -30 ms, as in Run 18 seq 1 (6 and 10: the pauses inside their frames)


def test_the_guard_spare_is_recorded_less_the_pause_and_the_live_loss_and_nothing_is_changed(world, tmp_path):
    starts, _, _, _, model = world
    boundaries, live_selections, c3_live = _live_c3(world, tmp_path, lambda lags: lags.update({("CONDITION_ONSET", 8, 1): lags[("CONDITION_ONSET", 8, 1)] - 0.2}))
    sd_selections = [select_sd_host(10_000_000, b, _fit(), model) for b in boundaries]
    spares = [({"guard_spare_ms": 50.0}, {"guard_spare_ms": 50.0}) for _ in boundaries]
    before = [(s["start"], l["start"]) for s, l in zip(sd_selections, live_selections)]
    consequence = guard_consequence(c3_report(sd_selections, boundaries), c3_live, spares)
    assert before == [(s["start"], l["start"]) for s, l in zip(sd_selections, live_selections)]
    by_seq = {r["sequence_index"]: r for r in consequence["epochs"]}
    assert by_seq[7]["bracket_pause_ms"] == pytest.approx(120.0, abs=15) and by_seq[7]["sd_adjusted_guard_spare_ms"] < 0
    assert {3, 7}.issubset(consequence["sd_guard_spare_negative_after_loss"])
    assert {3, 7}.issubset(consequence["live_guard_spare_negative_after_loss"])
    assert by_seq[2]["sd_adjusted_guard_spare_ms"] == 50.0 and by_seq[2]["live_adjusted_guard_spare_ms"] == 50.0
    # the board paused in epochs 3, 7, 8 and the live rows fell with it: that is not a live-only loss; the 200 ms removed after epoch 7 is
    assert consequence["live_only_row_loss_epochs"] == [7]


def test_the_last_epoch_has_no_bracket_reading_and_is_listed_as_such(world, tmp_path):
    starts, _, _, _, model = world
    boundaries = _boundaries(starts)
    sd = [select_sd_host(10_000_000, b, _fit(), model) for b in boundaries]
    assert c3_report(sd, boundaries)["no_bracket"] == [EPOCHS - 1]
    _, _, report = _live_c3(world, tmp_path)
    assert report["no_bracket"] == [EPOCHS - 1]
