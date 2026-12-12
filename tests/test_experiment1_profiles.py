from __future__ import annotations

from dataclasses import FrozenInstanceError
import json

import pytest

from emulators.experiment1 import (
    AcquisitionNoiseConfig,
    Experiment1Profile,
    RefreshComponentConfig,
)


def _components(*, phases=(0.1, 0.2, 0.3), amplitudes=(1.0, 2.0, 3.0)):
    return tuple(
        RefreshComponentConfig(
            harmonic_order=order,
            source_amplitude_uv=amplitudes[order - 1],
            phase_rad=phases[order - 1],
            channel_multipliers=tuple(float(order + channel) for channel in range(16)),
            provenance=f"independent H{order} configuration",
        )
        for order in (1, 2, 3)
    )


def _profile(**overrides):
    values = {
        "profile_id": "phase1-profile",
        "seed": "phase1-seed",
        "refresh_rate_hz": 90,
        "refresh_components": _components(),
        "pure_emi": True,
    }
    values.update(overrides)
    return Experiment1Profile(**values)


def test_profile_requires_exactly_h1_h2_h3():
    with pytest.raises(ValueError, match="exactly H1, H2, and H3"):
        _profile(refresh_components=_components()[:2])
    with pytest.raises(ValueError, match="exactly H1, H2, and H3"):
        _profile(refresh_components=_components() + (_components()[0],))


def test_profile_rejects_generated_h4_or_higher():
    with pytest.raises(ValueError, match="H1, H2, or H3"):
        RefreshComponentConfig(
            harmonic_order=4,
            source_amplitude_uv=1.0,
            phase_rad=0.4,
            provenance="not permitted",
        )


def test_h1_h2_h3_amplitudes_are_independent():
    profile = _profile(refresh_components=_components(amplitudes=(4.0, 0.0, 9.0)))
    assert [item.source_amplitude_uv for item in profile.resolved_components()] == [4.0, 0.0, 9.0]


def test_h1_h2_h3_explicit_phases_are_independent():
    profile = _profile(refresh_components=_components(phases=(0.4, 1.2, 2.8)))
    assert [item.phase_rad for item in profile.resolved_components()] == [0.4, 1.2, 2.8]


def test_missing_component_phases_resolve_deterministically():
    components = _components(phases=(None, None, None))
    first = _profile(refresh_components=components).resolved_components()
    second = _profile(refresh_components=components).resolved_components()
    changed = _profile(seed="different", refresh_components=components).resolved_components()
    assert [item.phase_rad for item in first] == [item.phase_rad for item in second]
    assert [item.phase_rad for item in first] != [item.phase_rad for item in changed]


def test_component_provenance_is_independent_and_serialized():
    profile = _profile()
    metadata = profile.to_metadata()
    assert [item.provenance for item in profile.resolved_components()] == [
        "independent H1 configuration",
        "independent H2 configuration",
        "independent H3 configuration",
    ]
    assert [item["provenance"] for item in metadata["refresh_components"]] == [
        "independent H1 configuration",
        "independent H2 configuration",
        "independent H3 configuration",
    ]


@pytest.mark.parametrize(
    ("field", "value", "message"),
    [
        ("visual_hex", "#000000", "#FFFFFF"),
        ("brightness_percent", 99, "100%"),
        ("display_active", False, "active"),
    ],
)
def test_profile_rejects_nonconstant_display_invariants(field, value, message):
    with pytest.raises(ValueError, match=message):
        _profile(**{field: value})


@pytest.mark.parametrize("rate_hz", [72, 80, 90, 120])
def test_profile_accepts_registered_refresh_rates(rate_hz):
    assert _profile(refresh_rate_hz=rate_hz).refresh_rate_hz == rate_hz


def test_profile_rejects_unregistered_refresh_rate():
    with pytest.raises(ValueError, match="72, 80, 90, or 120"):
        _profile(refresh_rate_hz=60)


def test_refresh_rate_is_the_only_manipulated_factor():
    assert _profile().manipulated_factors == ("refresh_rate_hz",)


def test_profile_contains_rq1_and_rq2_only():
    assert _profile().confirmatory_questions == ("RQ1", "RQ2")


def test_profile_serialization_contains_no_rq3():
    serialized = json.dumps(_profile().to_metadata())
    assert "RQ1" in serialized
    assert "RQ2" in serialized
    assert "RQ3" not in serialized


def test_pure_emi_profile_rejects_noise():
    with pytest.raises(ValueError, match="Pure-EMI"):
        _profile(
            acquisition_noise=AcquisitionNoiseConfig(
                standard_deviation_uv=0.5,
                stream_id="output-noise",
            )
        )


def test_non_pure_profile_accepts_explicit_acquisition_output_noise():
    noise = AcquisitionNoiseConfig(standard_deviation_uv=0.5, stream_id="output-noise")
    assert _profile(pure_emi=False, acquisition_noise=noise).acquisition_noise == noise


def test_profile_marks_hardware_interface_provisional_and_formal_acquisition_disabled():
    metadata = _profile().to_metadata()
    assert metadata["hardware_interface_status"] == "provisional"
    assert metadata["formal_acquisition_allowed"] is False


def test_profile_and_component_dataclasses_are_immutable():
    profile = _profile()
    component = profile.refresh_components[0]
    with pytest.raises(FrozenInstanceError):
        profile.refresh_rate_hz = 120
    with pytest.raises(FrozenInstanceError):
        component.source_amplitude_uv = 10.0


def test_resolved_components_use_condition_rate_and_physical_harmonics():
    components = _profile(refresh_rate_hz=80).resolved_components()
    assert [item.condition_refresh_rate_hz for item in components] == [80.0] * 3
    assert [item.physical_frequency_hz for item in components] == [80.0, 160.0, 240.0]
