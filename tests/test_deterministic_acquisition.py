from __future__ import annotations

from dataclasses import FrozenInstanceError
import inspect

import numpy as np
import pytest

from emulators.acquisition import (
    ACQUISITION_MODEL_VERSION,
    AUTHORITATIVE_CHANNEL_ORDER,
    Authoritative250HzGenerator,
)
from emulators.deterministic import (
    deterministic_phase_rad,
    indexed_normal,
    indexed_uniform,
)
from emulators.experiment1 import (
    AcquisitionNoiseConfig,
    Experiment1Profile,
    RefreshComponentConfig,
)
from emulators.signal_path import ads1299_sinc3_gain, build_harmonic_audit


def _profile(
    *,
    seed="frame-seed",
    amplitudes=(3.0, 2.0, 1.0),
    phases=(0.1, 0.2, 0.3),
    pure_emi=True,
    acquisition_noise=None,
    multipliers=None,
):
    multipliers = multipliers or tuple((1.0,) * 16 for _ in range(3))
    return Experiment1Profile(
        profile_id="frame-profile",
        seed=seed,
        refresh_rate_hz=90,
        refresh_components=tuple(
            RefreshComponentConfig(
                harmonic_order=order,
                source_amplitude_uv=amplitudes[order - 1],
                phase_rad=phases[order - 1],
                channel_multipliers=multipliers[order - 1],
                provenance=f"H{order} deterministic test",
            )
            for order in (1, 2, 3)
        ),
        pure_emi=pure_emi,
        acquisition_noise=acquisition_noise,
    )


def test_indexed_uniform_is_chunk_invariant():
    whole = indexed_uniform("seed", "uniform", np.arange(100))
    chunked = np.concatenate(
        [
            indexed_uniform("seed", "uniform", np.arange(0, 13)),
            indexed_uniform("seed", "uniform", np.arange(13, 71)),
            indexed_uniform("seed", "uniform", np.arange(71, 100)),
        ]
    )
    assert np.array_equal(whole, chunked)


def test_indexed_normal_is_chunk_invariant():
    whole = indexed_normal("seed", "normal", np.arange(100))
    chunked = np.concatenate(
        [
            indexed_normal("seed", "normal", np.arange(0, 37)),
            indexed_normal("seed", "normal", np.arange(37, 100)),
        ]
    )
    assert np.array_equal(whole, chunked)


def test_indexed_noise_is_request_order_invariant_and_repeatable():
    late_first = indexed_normal("seed", "normal", np.arange(50, 100), channel_index=4)
    early = indexed_normal("seed", "normal", np.arange(0, 50), channel_index=4)
    late_second = indexed_normal("seed", "normal", np.arange(50, 100), channel_index=4)
    assert np.array_equal(late_first, late_second)
    assert not np.array_equal(early, late_first)


def test_indexed_noise_separates_seed_stream_channel_and_lane():
    indices = np.arange(16)
    baseline = indexed_uniform("seed", "stream", indices)
    variants = [
        indexed_uniform("other", "stream", indices),
        indexed_uniform("seed", "other", indices),
        indexed_uniform("seed", "stream", indices, channel_index=1),
        indexed_uniform("seed", "stream", indices, lane=1),
    ]
    assert all(not np.array_equal(baseline, variant) for variant in variants)


def test_component_phase_is_stable_for_seed_and_component():
    assert deterministic_phase_rad("seed", "component") == deterministic_phase_rad(
        "seed", "component"
    )


def test_component_phase_changes_with_seed_or_component():
    baseline = deterministic_phase_rad("seed", "component")
    assert baseline != deterministic_phase_rad("other", "component")
    assert baseline != deterministic_phase_rad("seed", "other")


def test_authoritative_generator_is_fixed_at_250sps():
    generator = Authoritative250HzGenerator(_profile())
    batch = generator.generate_frames(start_index=0, frame_count=4)
    assert batch.sample_rate_hz == 250.0
    assert "sample_rate_hz" not in inspect.signature(generator.generate_frames).parameters


def test_authoritative_generator_has_no_independent_125sps_entrypoint():
    generator = Authoritative250HzGenerator(_profile())
    assert not hasattr(generator, "generate_125")
    with pytest.raises(TypeError):
        generator.generate_frames(start_index=0, frame_count=4, sample_rate_hz=125)


def test_authoritative_frames_use_float64_and_ch1_to_ch16_order():
    multipliers = (
        tuple(float(channel + 1) for channel in range(16)),
        (0.0,) * 16,
        (0.0,) * 16,
    )
    batch = Authoritative250HzGenerator(
        _profile(amplitudes=(1.0, 0.0, 0.0), phases=(np.pi / 2, 0.0, 0.0), multipliers=multipliers)
    ).generate_frames(start_index=0, frame_count=1)
    assert batch.values_uv.dtype == np.float64
    assert batch.values_uv.shape == (16, 1)
    assert batch.channel_order == tuple(f"CH{channel:02d}" for channel in range(1, 17))
    assert batch.channel_order == AUTHORITATIVE_CHANNEL_ORDER
    assert np.all(np.diff(batch.values_uv[:, 0]) > 0.0)


def test_authoritative_batch_is_read_only_and_metadata_is_immutable():
    batch = Authoritative250HzGenerator(_profile()).generate_frames(start_index=0, frame_count=4)
    assert batch.values_uv.flags.writeable is False
    with pytest.raises(ValueError):
        batch.values_uv[0, 0] = 1.0
    with pytest.raises(FrozenInstanceError):
        batch.start_index = 10


def test_authoritative_batch_records_stable_component_and_model_order():
    batch = Authoritative250HzGenerator(_profile()).generate_frames(start_index=0, frame_count=4)
    assert batch.model_version == ACQUISITION_MODEL_VERSION
    assert batch.component_order == (
        "refresh_90_h1",
        "refresh_90_h2",
        "refresh_90_h3",
    )


def test_authoritative_frames_apply_ads_gain_before_sampling():
    profile = _profile(amplitudes=(2.0, 0.0, 0.0), phases=(np.pi / 2, 0.0, 0.0))
    sample = Authoritative250HzGenerator(profile).generate_frames(
        start_index=0, frame_count=1
    ).values_uv[0, 0]
    assert sample == pytest.approx(2.0 * ads1299_sinc3_gain(90.0), abs=1e-14)


def test_authoritative_frames_do_not_apply_adjacent_average_gain():
    profile = _profile(amplitudes=(2.0, 0.0, 0.0), phases=(np.pi / 2, 0.0, 0.0))
    sample = Authoritative250HzGenerator(profile).generate_frames(
        start_index=0, frame_count=1
    ).values_uv[0, 0]
    assert sample == pytest.approx(2.0 * ads1299_sinc3_gain(90.0), abs=1e-14)
    assert sample != pytest.approx(
        2.0 * ads1299_sinc3_gain(90.0) * 0.425779291565, abs=1e-8
    )


def test_authoritative_frames_are_chunk_boundary_invariant():
    generator = Authoritative250HzGenerator(_profile())
    whole = generator.generate_frames(start_index=0, frame_count=250).values_uv
    chunks = np.concatenate(
        [
            generator.generate_frames(start_index=0, frame_count=17).values_uv,
            generator.generate_frames(start_index=17, frame_count=94).values_uv,
            generator.generate_frames(start_index=111, frame_count=139).values_uv,
        ],
        axis=1,
    )
    assert np.array_equal(whole, chunks)

def test_authoritative_frames_are_request_order_invariant():
    first = Authoritative250HzGenerator(_profile())
    second = Authoritative250HzGenerator(_profile())
    late_first = first.generate_frames(start_index=100, frame_count=50).values_uv
    first.generate_frames(start_index=0, frame_count=100)
    second.generate_frames(start_index=0, frame_count=100)
    late_second = second.generate_frames(start_index=100, frame_count=50).values_uv
    assert np.array_equal(late_first, late_second)


def test_repeated_profile_and_seed_produce_exactly_equal_frames():
    first = Authoritative250HzGenerator(_profile(seed="repeat"))
    second = Authoritative250HzGenerator(_profile(seed="repeat"))
    assert np.array_equal(
        first.generate_frames(start_index=25, frame_count=400).values_uv,
        second.generate_frames(start_index=25, frame_count=400).values_uv,
    )


@pytest.mark.parametrize("harmonic_index", [0, 1, 2])
def test_h1_h2_h3_toggle_independently(harmonic_index):
    amplitudes = [0.0, 0.0, 0.0]
    amplitudes[harmonic_index] = 1.0
    enabled = Authoritative250HzGenerator(_profile(amplitudes=tuple(amplitudes)))
    disabled = Authoritative250HzGenerator(_profile(amplitudes=(0.0, 0.0, 0.0)))
    assert not np.array_equal(
        enabled.generate_frames(start_index=0, frame_count=250).values_uv,
        disabled.generate_frames(start_index=0, frame_count=250).values_uv,
    )


def test_h4_and_h10_audit_entries_do_not_add_signal_energy():
    profile = _profile()
    generator = Authoritative250HzGenerator(profile)
    before = generator.generate_frames(start_index=0, frame_count=250).values_uv
    build_harmonic_audit(profile, max_harmonic_order=4)
    build_harmonic_audit(profile, max_harmonic_order=10)
    after = generator.generate_frames(start_index=0, frame_count=250).values_uv
    assert np.array_equal(before, after)
    assert generator.component_order == (
        "refresh_90_h1",
        "refresh_90_h2",
        "refresh_90_h3",
    )


def test_pure_emi_frames_equal_exact_sum_of_configured_components():
    profile = _profile(amplitudes=(3.0, 2.0, 1.0), phases=(0.1, 0.2, 0.3))
    generator = Authoritative250HzGenerator(profile)
    indices = np.arange(40, dtype=np.float64)
    expected = np.zeros(40, dtype=np.float64)
    for component in profile.resolved_components():
        expected += (
            component.source_amplitude_uv
            * ads1299_sinc3_gain(component.physical_frequency_hz)
            * np.sin(
                (2.0 * np.pi * component.physical_frequency_hz * indices / 250.0)
                + component.phase_rad
            )
        )
    actual = generator.generate_frames(start_index=0, frame_count=40).values_uv[0]
    assert np.array_equal(actual, expected)


def test_pure_emi_frames_contain_no_unconfigured_noise_or_drift():
    zero = Authoritative250HzGenerator(_profile(amplitudes=(0.0, 0.0, 0.0)))
    values = zero.generate_frames(start_index=1000, frame_count=100).values_uv
    assert np.array_equal(values, np.zeros((16, 100), dtype=np.float64))


def test_configured_indexed_noise_remains_chunk_invariant():
    noise = AcquisitionNoiseConfig(standard_deviation_uv=0.5, stream_id="acquisition-noise")
    generator = Authoritative250HzGenerator(
        _profile(pure_emi=False, acquisition_noise=noise)
    )
    whole = generator.generate_frames(start_index=0, frame_count=100).values_uv
    chunks = np.concatenate(
        [
            generator.generate_frames(start_index=0, frame_count=29).values_uv,
            generator.generate_frames(start_index=29, frame_count=71).values_uv,
        ],
        axis=1,
    )
    assert np.array_equal(whole, chunks)
