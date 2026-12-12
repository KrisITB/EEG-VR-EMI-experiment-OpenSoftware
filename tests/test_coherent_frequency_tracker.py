from pathlib import Path

import numpy as np
import pytest

from eeg.coherent_frequency import (
    TRACKER_CANDIDATE_BATCH_SIZE,
    TRACKER_CONFIRMATION_TOLERANCE_HZ,
    TRACKER_CONFIRMATION_UPDATES,
    TRACKER_GRID_RESOLUTION_HZ,
    TRACKER_LOCAL_HALF_WIDTH_HZ,
    TRACKER_LOST_AFTER_POOR_UPDATES,
    TRACKER_MIN_DISTINCT_PEAK_MARGIN_DB,
    TRACKER_MIN_PROMINENCE_DB,
    TRACKER_SEARCH_RANGES_HZ,
    TRACKER_UPDATE_HZ,
    TRACKER_WINDOW_SECONDS,
    CoherentFrequencyLockController,
    estimate_coherent_frequencies,
    predict_mains_harmonic_alias_targets,
    refine_log_power_peak,
)
from eeg.phase import PHASE_WINDOW_SECONDS, exact_hann_projection


FS = 125
TRACKER_SAMPLES = int(FS * TRACKER_WINDOW_SECONDS)
ESTIMATE_TOLERANCE_HZ = 0.015


def _multichannel_tone(frequency_hz, *, seed=8128, amplitudes=None, phase_deg=17.0):
    rng = np.random.default_rng(seed)
    indices = np.arange(TRACKER_SAMPLES, dtype=float)
    channel_amplitudes = np.asarray(
        amplitudes if amplitudes is not None else np.linspace(3.0, 10.5, 16),
        dtype=float,
    )
    return np.asarray([
        amplitude * np.cos(
            2.0 * np.pi * frequency_hz * indices / FS
            + np.deg2rad(phase_deg + channel * 3.0)
        ) + rng.normal(0.0, 0.35, TRACKER_SAMPLES)
        for channel, amplitude in enumerate(channel_amplitudes)
    ])


def _candidate(samples, sequence, controller=None):
    return estimate_coherent_frequencies(
        samples,
        sample_rate_hz=FS,
        stream_generation=3,
        tracker_sequence_id=sequence,
        sample_start_index=sequence * FS,
        locked_frequencies_hz=(controller.locked_frequencies_hz if controller else None),
    )


def _lock(controller, samples, nominal_hz):
    published = None
    for sequence in range(1, TRACKER_CONFIRMATION_UPDATES + 1):
        published = controller.update(_candidate(samples, sequence, controller))
    estimate = published["estimates"][f"{nominal_hz:g}"]
    assert estimate["lifecycle_state"] == "LOCKED"
    return published


@pytest.mark.parametrize(
    ("nominal_hz", "actual_hz"),
    [
        (50.0, 49.80), (50.0, 49.98), (50.0, 50.00), (50.0, 50.23),
        (25.0, 24.70), (25.0, 24.97), (25.0, 25.00), (25.0, 25.31),
    ],
)
def test_frequency_candidate_golden_noisy_tones(nominal_hz, actual_hz):
    result = _candidate(_multichannel_tone(actual_hz), 9)
    estimate = result["estimates"][f"{nominal_hz:g}"]
    assert result["status"] == "candidate"
    assert abs(estimate["candidate_frequency_hz"] - actual_hz) <= ESTIMATE_TOLERANCE_HZ
    assert estimate["quality_secure"] is True
    assert estimate["prominence_db"] >= TRACKER_MIN_PROMINENCE_DB
    assert estimate["distinct_peak_margin_db"] >= TRACKER_MIN_DISTINCT_PEAK_MARGIN_DB
    assert estimate["temporary_channel_power_shape"] == [16, 301]


def test_tracker_configuration_is_fixed_and_diagnostic_only():
    assert TRACKER_WINDOW_SECONDS == 20.0
    assert TRACKER_UPDATE_HZ == 1.0
    assert TRACKER_GRID_RESOLUTION_HZ == 0.01
    assert TRACKER_CANDIDATE_BATCH_SIZE == 64
    assert TRACKER_CONFIRMATION_UPDATES == 3
    assert TRACKER_CONFIRMATION_TOLERANCE_HZ == 0.05
    assert TRACKER_MIN_PROMINENCE_DB == 3.0
    assert TRACKER_MIN_DISTINCT_PEAK_MARGIN_DB == 1.0
    assert TRACKER_LOCAL_HALF_WIDTH_HZ == 0.25
    assert TRACKER_LOST_AFTER_POOR_UPDATES == 3
    assert TRACKER_SEARCH_RANGES_HZ == {25.0: (23.5, 26.5), 50.0: (48.5, 51.5)}
    root = Path(__file__).resolve().parents[1] / "eeg"
    callers = []
    for scientific_root in [root / "analysis", root / "extraction", root / "reports"]:
        for path in scientific_root.rglob("*.py"):
            if "coherent_frequency" in path.read_text(encoding="utf-8"):
                callers.append(path.relative_to(root).as_posix())
    assert callers == []


@pytest.mark.parametrize(
    ("mains_hz", "left_identity", "right_identity", "separation_hz"),
    [
        (49.9, "H3", "H2", 0.5),
        (50.0, "H2", "H3", 0.0),
        (50.1, "H2", "H3", 0.5),
    ],
)
def test_predicted_h2_h3_aliases_use_canonical_folding_and_frequency_order(
    mains_hz,
    left_identity,
    right_identity,
    separation_hz,
):
    result = predict_mains_harmonic_alias_targets(mains_hz, FS)

    assert result["targets"]["H2"]["identity"] == "H2"
    assert result["targets"]["H3"]["identity"] == "H3"
    assert result["display_order"] == {
        "left_identity": left_identity,
        "right_identity": right_identity,
    }
    assert result["alias_separation_hz"] == pytest.approx(separation_hz)
    if mains_hz == 50.0:
        assert result["targets"]["H2"]["frequency_hz"] == pytest.approx(25.0)
        assert result["targets"]["H3"]["frequency_hz"] == pytest.approx(25.0)


def test_alias_prediction_requires_only_the_locked_mains_tracker():
    controller = CoherentFrequencyLockController()
    result = _lock(controller, _multichannel_tone(49.9, seed=304), 50.0)

    assert result["estimates"]["50"]["lifecycle_state"] == "LOCKED"
    assert result["alias_prediction"] is not None
    assert set(result["alias_prediction"]["targets"]) == {"H2", "H3"}


def test_log_power_peak_refinement_is_bounded_and_deterministic():
    frequencies = np.asarray([49.99, 50.00, 50.01])
    expected = 50.003
    power = np.exp(-9000.0 * (frequencies - expected) ** 2)
    refined = refine_log_power_peak(frequencies, power, 1)
    assert refined == pytest.approx(expected, abs=1e-12)
    assert frequencies[0] <= refined <= frequencies[2]
    assert refine_log_power_peak(frequencies, power, 0) == frequencies[0]


def test_three_consistent_candidates_are_required_before_lock():
    controller = CoherentFrequencyLockController()
    samples = _multichannel_tone(49.98)
    states = []
    for sequence in range(1, 4):
        result = controller.update(_candidate(samples, sequence, controller))
        states.append(result["estimates"]["50"]["lifecycle_state"])
    assert states == ["ACQUIRING", "ACQUIRING", "LOCKED"]
    assert result["estimates"]["50"]["locked_frequency_hz"] == pytest.approx(49.98, abs=ESTIMATE_TOLERANCE_HZ)


def test_one_frame_false_peak_remains_visible_but_does_not_move_lock():
    controller = CoherentFrequencyLockController()
    stable = _multichannel_tone(25.0, seed=41, amplitudes=np.ones(16) * 5.0)
    locked = _lock(controller, stable, 25.0)["estimates"]["25"]["locked_frequency_hz"]
    transient = stable + _multichannel_tone(26.1, seed=42, amplitudes=np.ones(16) * 30.0)
    result = controller.update(_candidate(transient, 4, controller))
    estimate = result["estimates"]["25"]
    assert estimate["candidate_frequency_hz"] == pytest.approx(26.1, abs=ESTIMATE_TOLERANCE_HZ)
    assert estimate["quality_secure"] is False
    assert estimate["lifecycle_state"] == "LOCKED"
    assert estimate["locked_frequency_hz"] == pytest.approx(locked, abs=1e-12)


def test_persistent_shift_is_followed_with_bounded_robust_settling():
    controller = CoherentFrequencyLockController()
    _lock(controller, _multichannel_tone(50.0, seed=11), 50.0)
    shifted = _multichannel_tone(49.9, seed=12)
    settled_update = None
    for update in range(1, 13):
        result = controller.update(_candidate(shifted, update + 3, controller))
        locked = result["estimates"]["50"]["locked_frequency_hz"]
        if abs(locked - 49.9) <= 0.03 and settled_update is None:
            settled_update = update
    assert settled_update is not None
    assert settled_update <= 10
    assert locked == pytest.approx(49.9, abs=0.015)


def test_three_poor_updates_drop_lock_and_use_nominal_fallback():
    controller = CoherentFrequencyLockController()
    _lock(controller, _multichannel_tone(25.02), 25.0)
    rng = np.random.default_rng(991)
    noise = rng.normal(0.0, 1.0, (16, TRACKER_SAMPLES))
    states = []
    for update in range(3):
        result = controller.update(_candidate(noise, update + 4, controller))
        states.append(result["estimates"]["25"]["lifecycle_state"])
    estimate = result["estimates"]["25"]
    assert states[-1] == "WEAK"
    assert estimate["locked_frequency_hz"] is None
    assert estimate["active_frequency_hz"] == 25.0
    assert estimate["using_nominal_fallback"] is True


def test_search_edge_and_conflicting_channels_do_not_form_secure_lock():
    edge = _candidate(_multichannel_tone(23.5, seed=17), 1)["estimates"]["25"]
    assert edge["candidate_at_search_edge"] is True
    assert edge["quality_secure"] is False

    first = _multichannel_tone(24.9, seed=18, amplitudes=np.ones(16) * 5.0)[:8]
    second = _multichannel_tone(25.4, seed=19, amplitudes=np.ones(16) * 5.0)[8:]
    conflict = _candidate(np.vstack((first, second)), 2)["estimates"]["25"]
    assert conflict["distinct_peak_margin_db"] < TRACKER_MIN_DISTINCT_PEAK_MARGIN_DB
    assert conflict["quality_secure"] is False


def test_equal_channel_profiles_resist_one_channel_100x_amplitude():
    actual_hz = 49.98
    amplitudes = np.ones(16) * 5.0
    balanced = _candidate(_multichannel_tone(actual_hz, seed=91, amplitudes=amplitudes), 1)
    amplitudes[0] *= 100.0
    imbalanced = _candidate(_multichannel_tone(actual_hz, seed=91, amplitudes=amplitudes), 2)
    balanced_hz = balanced["estimates"]["50"]["candidate_frequency_hz"]
    imbalanced_hz = imbalanced["estimates"]["50"]["candidate_frequency_hz"]
    assert abs(balanced_hz - actual_hz) <= ESTIMATE_TOLERANCE_HZ
    assert abs(imbalanced_hz - actual_hz) <= ESTIMATE_TOLERANCE_HZ
    assert abs(imbalanced_hz - balanced_hz) <= ESTIMATE_TOLERANCE_HZ
    assert imbalanced["channel_aggregation"] == "mean_of_per_channel_search_band_normalized_power_profiles"


@pytest.mark.parametrize(
    ("actual_hz", "nominal_hz", "expected_drift_deg_s"),
    [(49.98, 50.0, -7.2), (24.97, 25.0, -10.8)],
)
def test_nominal_phase_drifts_but_tracked_frequency_locks(actual_hz, nominal_hz, expected_drift_deg_s):
    indices = np.arange(FS * 12, dtype=float)
    signal = 8.0 * np.cos(2.0 * np.pi * actual_hz * indices / FS + np.deg2rad(37.0))
    window_samples = int(FS * PHASE_WINDOW_SECONDS)
    starts = np.arange(0, signal.size - window_samples + 1, FS)

    def phases_at(target_hz):
        return np.unwrap(np.asarray([
            exact_hann_projection(
                signal[start:start + window_samples], sample_rate_hz=FS,
                frequency_hz=target_hz, window_seconds=PHASE_WINDOW_SECONDS,
                start_sample_index=int(start),
            ).phase_rad
            for start in starts
        ]))

    nominal_slope = float(np.polyfit(starts / FS, np.rad2deg(phases_at(nominal_hz)), 1)[0])
    tracked_slope = float(np.polyfit(starts / FS, np.rad2deg(phases_at(actual_hz)), 1)[0])
    assert nominal_slope == pytest.approx(expected_drift_deg_s, abs=0.15)
    assert tracked_slope == pytest.approx(0.0, abs=0.05)


def test_incomplete_and_zero_windows_never_lock():
    waiting = _candidate(np.zeros((16, TRACKER_SAMPLES - 1)), 1)
    assert waiting["status"] == "waiting"
    assert waiting["estimates"]["25"]["candidate_frequency_hz"] is None
    zero = _candidate(np.zeros((16, TRACKER_SAMPLES)), 2)
    controller = CoherentFrequencyLockController()
    published = controller.update(zero)
    assert published["estimates"]["50"]["lifecycle_state"] == "ACQUIRING"
    assert published["estimates"]["50"]["locked_frequency_hz"] is None
