from __future__ import annotations

import json
import math

import pytest

from emulators.experiment1 import Experiment1Profile, RefreshComponentConfig
from emulators.signal_path import (
    ADJACENT_AVERAGE_MODEL_VERSION,
    ADS1299_MODEL_VERSION,
    CollisionKind,
    PhysicalComponent,
    adjacent_average_gain,
    alias_coordinate_hz,
    ads1299_sinc3_gain,
    build_harmonic_audit,
    classify_collision,
    component_transfer,
    linear_gain_to_db,
)


def _component(
    *,
    refresh_rate_hz: float = 90.0,
    harmonic_order: int = 1,
    amplitude_uv: float = 1.0,
) -> PhysicalComponent:
    return PhysicalComponent(
        component_id=f"refresh_{int(refresh_rate_hz)}_h{harmonic_order}",
        family="refresh",
        condition_refresh_rate_hz=refresh_rate_hz,
        harmonic_order=harmonic_order,
        physical_frequency_hz=refresh_rate_hz * harmonic_order,
        source_amplitude_uv=amplitude_uv,
        phase_rad=0.25,
        channel_multipliers=(1.0,) * 16,
        provenance="unit-test fixture",
    )


def _profile(refresh_rate_hz: int = 90) -> Experiment1Profile:
    return Experiment1Profile(
        profile_id="audit-test",
        seed="audit-seed",
        refresh_rate_hz=refresh_rate_hz,
        refresh_components=tuple(
            RefreshComponentConfig(
                harmonic_order=order,
                source_amplitude_uv=1.0,
                phase_rad=order / 10.0,
                provenance=f"configured H{order}",
            )
            for order in (1, 2, 3)
        ),
        pure_emi=True,
    )


@pytest.mark.parametrize(
    ("frequency_hz", "sample_rate_hz", "expected_hz"),
    [
        (90.0, 125.0, 35.0),
        (270.0, 125.0, 20.0),
        (270.0, 250.0, 20.0),
        (160.0, 250.0, 90.0),
        (480.0, 250.0, 20.0),
        (-90.0, 125.0, 35.0),
    ],
)
def test_alias_coordinate_known_values(frequency_hz, sample_rate_hz, expected_hz):
    assert alias_coordinate_hz(frequency_hz, sample_rate_hz) == expected_hz


@pytest.mark.parametrize(
    ("frequency_hz", "sample_rate_hz"),
    [(math.nan, 250.0), (90.0, math.inf), (90.0, 0.0), (90.0, -1.0)],
)
def test_alias_coordinate_rejects_invalid_inputs(frequency_hz, sample_rate_hz):
    with pytest.raises(ValueError):
        alias_coordinate_hz(frequency_hz, sample_rate_hz)


@pytest.mark.parametrize(
    ("frequency_hz", "expected"),
    [
        (20.0, 0.968846104974),
        (90.0, 0.512082136372),
        (120.0, 0.289903338335),
        (160.0, 0.091139626016),
        (270.0, 0.000393779987011),
        (480.0, 0.0000700844295195),
    ],
)
def test_ads1299_sinc3_known_transfer_values(frequency_hz, expected):
    assert ads1299_sinc3_gain(frequency_hz) == pytest.approx(expected, rel=2e-9)


def test_ads1299_sinc3_dc_is_exact_unity():
    assert ads1299_sinc3_gain(0.0) == 1.0


@pytest.mark.parametrize("frequency_hz", [250.0, 500.0, 750.0, 1000.0])
def test_ads1299_sinc3_nonzero_250hz_multiples_are_exact_zero(frequency_hz):
    assert ads1299_sinc3_gain(frequency_hz) == 0.0


def test_ads1299_sinc3_near_zero_values_remain_nonzero():
    assert ads1299_sinc3_gain(250.0 - 1e-6) > 0.0
    assert ads1299_sinc3_gain(250.0 + 1e-6) > 0.0


def test_ads1299_sinc3_near_zero_is_locally_symmetric():
    below = ads1299_sinc3_gain(250.0 - 1e-6)
    above = ads1299_sinc3_gain(250.0 + 1e-6)
    assert below == pytest.approx(above, rel=5e-8)


@pytest.mark.parametrize(
    ("frequency_hz", "expected"),
    [
        (20.0, 0.968583161129),
        (90.0, 0.425779291565),
        (120.0, 0.0627905195293),
        (125.0, 0.0),
        (270.0, 0.968583161129),
    ],
)
def test_adjacent_average_known_transfer_values(frequency_hz, expected):
    assert adjacent_average_gain(frequency_hz) == pytest.approx(expected, abs=1e-12)


@pytest.mark.parametrize("frequency_hz", [90.0, 160.0, 270.0, 480.0])
def test_adjacent_average_physical_and_250hz_alias_coordinates_agree(frequency_hz):
    alias_hz = alias_coordinate_hz(frequency_hz, 250.0)
    assert adjacent_average_gain(frequency_hz) == pytest.approx(
        adjacent_average_gain(alias_hz), abs=1e-15
    )


def test_linear_gain_to_db_handles_unity_positive_and_zero():
    assert linear_gain_to_db(1.0) == 0.0
    assert linear_gain_to_db(0.5) == pytest.approx(-6.02059991328)
    assert linear_gain_to_db(0.0) == -math.inf
    with pytest.raises(ValueError):
        linear_gain_to_db(-0.1)


def test_component_transfer_keeps_source_ads_sd_and_wireless_stages_separate():
    transfer = component_transfer(_component(refresh_rate_hz=90, harmonic_order=1))

    assert transfer.component.source_amplitude_uv == 1.0
    assert transfer.ads_gain_linear == pytest.approx(0.512082136372, rel=2e-9)
    assert transfer.ads_gain_db < 0.0
    assert transfer.ads_attenuation_db == -transfer.ads_gain_db
    assert transfer.sd_alias_hz == 90.0
    assert transfer.sd_amplitudes_uv[0] == pytest.approx(transfer.ads_gain_linear)
    assert transfer.adjacent_average_gain_linear == pytest.approx(0.425779291565)
    assert transfer.adjacent_average_gain_db < 0.0
    assert transfer.adjacent_average_attenuation_db == -transfer.adjacent_average_gain_db
    assert transfer.wireless_alias_hz == 35.0
    assert transfer.wireless_amplitudes_uv[0] == pytest.approx(
        transfer.ads_gain_linear * transfer.adjacent_average_gain_linear
    )


def test_component_transfer_uses_physical_frequency_for_both_gains():
    transfer = component_transfer(_component(refresh_rate_hz=90, harmonic_order=3))
    assert transfer.component.physical_frequency_hz == 270.0
    assert transfer.ads_gain_linear == pytest.approx(ads1299_sinc3_gain(270.0))
    assert transfer.adjacent_average_gain_linear == pytest.approx(adjacent_average_gain(270.0))


def test_component_transfer_metadata_is_self_describing():
    metadata = component_transfer(_component()).to_metadata()
    assert metadata["condition_refresh_rate_hz"] == 90.0
    assert metadata["provenance"] == "unit-test fixture"
    assert metadata["ads_model_version"] == ADS1299_MODEL_VERSION
    assert metadata["adjacent_average_model_version"] == ADJACENT_AVERAGE_MODEL_VERSION


def test_exact_zero_representation_is_preserved_until_json_serialization():
    transfer = component_transfer(_component(refresh_rate_hz=250, harmonic_order=1))
    assert transfer.ads_gain_linear == 0.0
    assert transfer.ads_gain_db == -math.inf
    assert transfer.ads_attenuation_db == math.inf
    assert transfer.ads_zero_gain is True

    metadata = transfer.to_metadata()
    assert metadata["ads_gain_db"] is None
    assert metadata["ads_attenuation_db"] is None
    assert metadata["ads_zero_gain"] is True
    json.dumps(metadata, allow_nan=False)


@pytest.mark.parametrize(
    ("left_hz", "right_hz", "near_tolerance_hz", "expected"),
    [
        (20.0, 20.0, 0.5, CollisionKind.EXACT),
        (20.0, 20.00000000000005, 0.5, CollisionKind.EXACT),
        (20.0, 20.2, 0.5, CollisionKind.NEAR),
        (20.0, 21.0, 0.5, CollisionKind.NONE),
    ],
)
def test_collision_classification_exact_near_and_none(
    left_hz, right_hz, near_tolerance_hz, expected
):
    assert classify_collision(left_hz, right_hz, near_tolerance_hz) is expected


def test_formal_h4_collision_audit_is_non_generating():
    audit = build_harmonic_audit(_profile(120), max_harmonic_order=4)
    h4 = next(entry for entry in audit if entry.harmonic_order == 4)
    assert h4.physical_frequency_hz == 480.0
    assert h4.sd_alias_hz == 20.0
    assert h4.wireless_alias_hz == 20.0
    assert h4.generated is False
    assert h4.source_amplitude_uv is None


def test_extended_h10_collision_audit_is_non_generating():
    audit = build_harmonic_audit(_profile(), max_harmonic_order=10)
    assert len(audit) == 10
    assert all(entry.generated is False for entry in audit if entry.harmonic_order > 3)
    assert all(entry.source_amplitude_uv is None for entry in audit if entry.harmonic_order > 3)


def test_audit_identifies_80h2_at_wireless_35hz():
    h2 = build_harmonic_audit(_profile(80), max_harmonic_order=4)[1]
    assert h2.generated is True
    assert h2.physical_frequency_hz == 160.0
    assert h2.wireless_alias_hz == 35.0


def test_audit_identifies_120h4_at_20hz_without_generating_h4():
    h4 = build_harmonic_audit(_profile(120), max_harmonic_order=4)[3]
    assert h4.physical_frequency_hz == 480.0
    assert h4.wireless_alias_hz == 20.0
    assert h4.generated is False
