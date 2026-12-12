import pytest

import numpy as np
import pytest

from eeg.analysis.processing import (
    PIPELINES,
    filter_continuous,
    processing_policy,
    slice_retained_epoch,
)
from eeg.analysis.spectral import welch_density
from eeg.protocol_execution import (
    FILTER_ISOLATION_CONTEXT_S,
    ProtocolExecutionError,
    validate_filter_isolation_guard,
)


def test_current_formal_pipeline_inventory_is_the_three_d79_forms():
    # D-79 (human researcher, 2026-10-29): raw decides; HP+notch and
    # HP+notch+LP40 support. The no-notch and BrainFlow variants are deleted.
    # The 40 Hz low-pass is a recorded decision, not the retired
    # "scipy_low_pass_trap" (which stays absent).
    assert PIPELINES == (
        "raw",
        "highpass_notch",
        "highpass_notch_lowpass40",
    )
    policy = processing_policy()
    assert policy["pipelines"] == list(PIPELINES)
    assert policy["deciding_pipeline"] == "raw"
    assert policy["deleted_pipelines"] == ["scipy_no_notch", "brainflow_standard_clean"]
    assert policy["scipy"]["lowpass_hz"] == 40.0
    assert "brainflow" not in policy
    assert "scipy_low_pass_trap" not in repr(policy)
    for deleted in ("scipy_no_notch", "brainflow_standard_clean", "scipy_standard_clean"):
        with pytest.raises(ValueError, match="Unknown Experiment 1 processing pipeline"):
            filter_continuous(
                np.zeros((16, 2500)), 250, deleted, source_indices=np.arange(2500)
            )


@pytest.mark.parametrize("sample_rate", [125, 250])
def test_d79_forms_raw_identity_notch_and_lowpass(sample_rate):
    seconds = 14
    times = np.arange(seconds * sample_rate, dtype=float) / sample_rate
    tone = lambda hz: np.sin(2 * np.pi * hz * times)
    continuous = np.tile(tone(20.0) + tone(50.0) + tone(55.0), (16, 1))
    indices = np.arange(continuous.shape[1])
    raw = filter_continuous(continuous, sample_rate, "raw", source_indices=indices)
    assert np.array_equal(raw, continuous)
    notch = filter_continuous(continuous, sample_rate, "highpass_notch", source_indices=indices)
    lowpass = filter_continuous(
        continuous, sample_rate, "highpass_notch_lowpass40", source_indices=indices
    )
    middle = slice(2 * sample_rate, 12 * sample_rate)

    def amplitude(values, hz):
        segment = values[0, middle]
        basis = np.exp(-2j * np.pi * hz * times[middle])
        return 2 * abs(np.mean(segment * basis))

    assert amplitude(notch, 20.0) == pytest.approx(1.0, abs=0.02)
    assert amplitude(notch, 50.0) < 0.05
    assert amplitude(notch, 55.0) == pytest.approx(1.0, abs=0.05)
    assert amplitude(lowpass, 20.0) == pytest.approx(1.0, abs=0.02)
    assert amplitude(lowpass, 55.0) < 0.1


@pytest.mark.parametrize("sample_rate", [125, 250])
def test_full_ten_second_retained_contract_and_four_welch_segments(sample_rate):
    context = int(np.ceil(FILTER_ISOLATION_CONTEXT_S * sample_rate))
    count = 10 * sample_rate
    times = np.arange(count + 2 * context, dtype=float) / sample_rate
    continuous = np.tile(np.sin(2 * np.pi * 20 * times), (16, 1))
    filtered = filter_continuous(
        continuous,
        sample_rate,
        "highpass_notch",
        source_indices=np.arange(500, 500 + continuous.shape[1]),
    )
    retained = slice_retained_epoch(filtered, sample_rate, context, context + count)
    assert retained.shape == (16, count)
    result = welch_density(retained, sample_rate)
    assert result["segment_starts"] == [0, 2 * sample_rate, 4 * sample_rate, 6 * sample_rate]


def test_production_filter_rejects_artificial_retained_slice_concatenation():
    values = np.zeros((16, 2500), dtype=float)
    indices = np.r_[np.arange(1250), np.arange(2500, 3750)]
    with pytest.raises(ValueError, match="gap-free unique source indices"):
        filter_continuous(
            values, 125, "highpass_notch", source_indices=indices
        )


def _guard(duration_s: float = 1.5, **overrides):
    value = {
        "schema_version": "experiment1_filter_isolation_guard.v1",
        "guard_start_host_monotonic_s": 10.0,
        "guard_end_host_monotonic_s": 10.0 + duration_s,
        "duration_s": duration_s,
        "refresh_hz": 90,
        "visual_state": "WHITE",
        "same_refresh_preserved": True,
        "pure_white_preserved": True,
        "invalidating_transition_count": 0,
    }
    value.update(overrides)
    return value


def test_filter_isolation_guard_exact_minimum_and_negative_control():
    assert FILTER_ISOLATION_CONTEXT_S == 1.5
    assert validate_filter_isolation_guard(_guard(1.5))["duration_s"] == 1.5
    with pytest.raises(ProtocolExecutionError, match="shorter than 1.500"):
        validate_filter_isolation_guard(_guard(1.499))


@pytest.mark.parametrize(
    "overrides, message",
    [
        ({"same_refresh_preserved": False}, "same refresh"),
        ({"pure_white_preserved": False}, "pure WHITE"),
        ({"visual_state": "BLACK"}, "pure WHITE"),
        ({"invalidating_transition_count": 1}, "invalidating transition"),
    ],
)
def test_filter_isolation_guard_fails_closed_on_state_change(overrides, message):
    with pytest.raises(ProtocolExecutionError, match=message):
        validate_filter_isolation_guard(_guard(**overrides))
