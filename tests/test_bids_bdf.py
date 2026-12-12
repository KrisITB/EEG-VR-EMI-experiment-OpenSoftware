"""BDF writer/reader: sample-exact round trip through our reader and MNE."""

from __future__ import annotations

from datetime import datetime

import numpy as np
import pytest

from eeg.research_export.bdf import DIGITAL_MAX, DIGITAL_MIN, read_bdf_counts, write_bdf

pytestmark = pytest.mark.tier1
SCALE = 4.5 / (2**23 - 1) / 24 * 1e6
NAMES = [f"CH{i}" for i in range(1, 17)]
START = datetime(2026, 11, 3, 14, 5, 9)


def _counts(n, seed=1):
    rng = np.random.default_rng(seed)
    c = rng.integers(DIGITAL_MIN, DIGITAL_MAX + 1, size=(16, n), dtype=np.int64).astype(np.int32)
    if n:
        c[0, 0], c[1, 0], c[2, 0], c[3, 0] = DIGITAL_MIN, DIGITAL_MAX, 0, -1
    return c


@pytest.mark.parametrize("rate,n", [(250, 250 * 7), (125, 125 * 5), (250, 250 * 3 + 37), (125, 1), (125, 0)])
def test_round_trip_own_reader(tmp_path, rate, n):
    c = _counts(n)
    p = tmp_path / "a.bdf"
    summary = write_bdf(p, c, rate, NAMES, SCALE, START)
    got, info = read_bdf_counts(p)
    assert got.shape == (16, n) and np.array_equal(got, c)
    assert info["true_samples"] == n and info["sampling_rate_hz"] == rate
    assert info["padded_samples"] == summary["padded_samples"] == max(1, -(-n // rate)) * rate - n
    assert info["scale_uv_per_count"] == SCALE
    assert info["labels"] == NAMES and set(info["dimensions"]) == {"uV"}
    assert (info["start_date"], info["start_time"]) == ("03.11.26", "14.05.09")
    assert set(info["digital_min"]) == {DIGITAL_MIN} and set(info["digital_max"]) == {DIGITAL_MAX}


def test_round_trip_mne(tmp_path):
    mne = pytest.importorskip("mne")
    n = 250 * 4 + 100
    c = _counts(n, seed=3)
    p = tmp_path / "m.bdf"
    write_bdf(p, c, 250, NAMES, SCALE, START)
    raw = mne.io.read_raw_bdf(p, preload=True, verbose="ERROR")
    data_uv = raw.get_data() * 1e6
    assert raw.info["sfreq"] == 250 and raw.ch_names == NAMES
    assert data_uv.shape[1] == 250 * 5  # includes the documented zero padding
    assert np.allclose(data_uv[:, :n], c * SCALE, rtol=1e-6, atol=0.02)  # 8-char header limits: <= half a count (0.011 uV)
    assert np.all(np.abs(data_uv[:, n:]) < 0.02)  # digital 0 (header offset of half a count)


def test_rejects_out_of_range_and_floats(tmp_path):
    bad = _counts(250)
    bad = bad.astype(np.int64)
    bad[0, 0] = DIGITAL_MAX + 1
    with pytest.raises(ValueError):
        write_bdf(tmp_path / "x.bdf", bad, 250, NAMES, SCALE, START)
    with pytest.raises(ValueError):
        write_bdf(tmp_path / "x.bdf", _counts(250).astype(float), 250, NAMES, SCALE, START)
    with pytest.raises(ValueError):
        write_bdf(tmp_path / "x.bdf", _counts(250), 250.5, NAMES, SCALE, START)
