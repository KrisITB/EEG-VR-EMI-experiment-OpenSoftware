"""D-96: B follow-on -- the SD Morlet figure leaves out the not-evaluable SD epoch.

Decision (via the PM, issue #588 comment 6858445414): the not-evaluable SD epoch is
left out of the Morlet figure as it is out of the SD Run spectrum. The live stream is
unchanged (always 24). Each panel saves, and the report shows, the count behind it.
"""

from __future__ import annotations

import numpy as np
import pytest

import eeg.analysis.visualizations as visualizations
from eeg.analysis.contracts import AnalysisError
from eeg.analysis.visualizations import MORLET_FREQUENCIES, policy_snapshot
from eeg.reports import publication_figures

CONDITIONS = (72, 80, 90, 120)
LOST_SEQUENCE_INDEX = 17  # condition 80 Hz (17 % 4 == 1), occurrence 4 (17 // 4)
LOST_CONDITION_INDEX = 1
LOST_OCCURRENCE = 4


@pytest.fixture
def stub_morlet(monkeypatch):
    """Each epoch's power is its sequence index + 1 (live) or + 101 (SD), so means are exact."""

    monkeypatch.setattr(
        visualizations,
        "_continuous_processed_span",
        lambda verified, stream, pipeline: np.zeros((16, 1), dtype=float),
    )
    monkeypatch.setattr(
        visualizations,
        "slice_retained_epoch",
        lambda values, sample_rate, start, stop: np.full((16, 2), float(start)),
    )

    def power(epoch, stream):
        offset = 1.0 if stream == "wireless" else 101.0
        return np.full((len(MORLET_FREQUENCIES[stream]), 2), float(epoch[0, 0]) + offset)

    monkeypatch.setattr(visualizations, "_morlet_epoch_power", power)


def _run(lost: set[int] = frozenset(), *, omit_evaluability: bool = False) -> dict:
    epochs = []
    for index in range(96):
        sd = {"offsets": [index, index + 1]}
        if not omit_evaluability:
            sd["sd_evaluability"] = (
                "not_evaluable_on_sd" if index in lost else "evaluable"
            )
        epochs.append({
            "sequence_index": index,
            "condition_hz": CONDITIONS[index % 4],
            "live": {"offsets": [index, index + 1]},
            "sd": sd,
        })
    return {
        "epochs": epochs,
        "arrays": {"live_values_uv": np.zeros((96, 16)), "sd_values_uv": np.zeros((96, 16))},
    }


def _db(value: float) -> float:
    return 10.0 * np.log10(value)


def _condition_indices(condition_index: int) -> list[int]:
    return [index for index in range(96) if index % 4 == condition_index]


def test_no_lost_epoch_gives_full_counts_and_the_v5_policy(stub_morlet):
    result = visualizations.morlet_power([_run() for _ in range(24)])
    for stream in ("wireless", "sd"):
        assert result["averaged_epoch_count"][stream] == [576] * 4
        assert result["averaged_run_count"][stream] == [24] * 4
        assert result["occurrence_run_count"][stream] == [[24] * 24] * 4
    assert result["sd_not_evaluable_left_out"]["epochs"] == []
    assert result["sd_not_evaluable_left_out"]["live_stream_affected"] is False
    assert visualizations.VISUALIZATION_POLICY_ID.endswith(".v5")
    assert policy_snapshot()["morlet"]["sd_epoch_rule"] == visualizations.MORLET_SD_EPOCH_RULE


def test_the_averaged_sd_panel_leaves_the_lost_epoch_out_of_its_run(stub_morlet):
    runs = [_run({LOST_SEQUENCE_INDEX})] + [_run() for _ in range(23)]
    result = visualizations.morlet_power(runs)
    kept = [index for index in _condition_indices(LOST_CONDITION_INDEX) if index != LOST_SEQUENCE_INDEX]
    full = _condition_indices(LOST_CONDITION_INDEX)
    # Within-Run mean of the 23 evaluable epochs for Run 0, of all 24 for the others,
    # then the equal-weight mean over the 24 Runs.
    run0 = np.mean([index + 101.0 for index in kept])
    others = np.mean([index + 101.0 for index in full])
    expected = (run0 + 23 * others) / 24
    averaged = result["averaged_power_db"]["sd"][LOST_CONDITION_INDEX]
    assert np.allclose(averaged, _db(expected))
    assert not np.allclose(averaged, _db(others))
    assert result["averaged_epoch_count"]["sd"] == [576, 575, 576, 576]
    assert result["averaged_run_count"]["sd"] == [24] * 4


def test_the_occurrence_slot_averages_the_runs_that_have_it_and_counts_them(stub_morlet):
    runs = [_run({LOST_SEQUENCE_INDEX})] + [_run() for _ in range(23)]
    result = visualizations.morlet_power(runs)
    counts = result["occurrence_run_count"]["sd"]
    assert counts[LOST_CONDITION_INDEX][LOST_OCCURRENCE] == 23
    assert sum(value for row in counts for value in row) == 24 * 96 - 1
    # Slot width: 2 power columns + 1 separator per occurrence.
    column = LOST_OCCURRENCE * 3
    slot = result["stitched_power_db"]["sd"][LOST_CONDITION_INDEX][:, column:column + 2]
    # Every Run's epoch 17 holds the same value, so the 23-Run mean equals it exactly.
    assert np.allclose(slot, _db(LOST_SEQUENCE_INDEX + 101.0))
    assert np.isfinite(slot).all()
    assert result["sd_not_evaluable_left_out"]["epochs"] == [{
        "run_position": 0,
        "sequence_index": LOST_SEQUENCE_INDEX,
        "condition_hz": 80,
        "occurrence": LOST_OCCURRENCE,
    }]


def test_the_live_panels_are_unchanged_by_an_sd_loss(stub_morlet):
    clean = visualizations.morlet_power([_run() for _ in range(24)])
    lossy = visualizations.morlet_power([_run({LOST_SEQUENCE_INDEX})] + [_run() for _ in range(23)])
    assert np.array_equal(clean["averaged_power_db"]["wireless"], lossy["averaged_power_db"]["wireless"])
    assert np.array_equal(
        clean["stitched_power_db"]["wireless"], lossy["stitched_power_db"]["wireless"], equal_nan=True
    )
    assert lossy["averaged_epoch_count"]["wireless"] == [576] * 4
    assert lossy["occurrence_run_count"]["wireless"] == [[24] * 24] * 4


def test_a_slot_every_run_lost_stays_blank_not_an_error(stub_morlet):
    result = visualizations.morlet_power([_run({LOST_SEQUENCE_INDEX}) for _ in range(24)])
    assert result["occurrence_run_count"]["sd"][LOST_CONDITION_INDEX][LOST_OCCURRENCE] == 0
    column = LOST_OCCURRENCE * 3
    slot = result["stitched_power_db"]["sd"][LOST_CONDITION_INDEX][:, column:column + 2]
    assert np.isnan(slot).all()
    assert result["averaged_epoch_count"]["sd"][LOST_CONDITION_INDEX] == 24 * 23


def test_the_left_out_list_is_the_d96_count_itself():
    run = _run({LOST_SEQUENCE_INDEX, 2})
    assert visualizations.morlet_sd_left_out_indices(run) == {LOST_SEQUENCE_INDEX, 2}


def test_an_epoch_without_d96_evidence_fails_closed(stub_morlet):
    with pytest.raises(AnalysisError) as error:
        visualizations.morlet_power([_run(omit_evaluability=True)] * 24)
    assert error.value.code == "scientific_sd_d96_evidence_missing"


def test_the_report_shows_a_short_count_only_where_it_is_short():
    full = [[24] * 24 for _ in range(4)]
    assert publication_figures._short_occurrences(full, 1, 24) == ""
    assert publication_figures._short_occurrences(None, 1, 24) == ""
    short = [row[:] for row in full]
    short[1][4] = 23
    assert publication_figures._short_occurrences(short, 1, 24) == "occ. 5: 23 Runs"
    assert publication_figures._short_occurrences(short, 0, 24) == ""
