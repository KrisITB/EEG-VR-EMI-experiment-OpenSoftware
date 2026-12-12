from __future__ import annotations

import copy

import numpy as np
import pytest

import eeg.analysis.visualizations as visualizations
from eeg.analysis.components import build_component_registry
from eeg.analysis.visualizations import (
    MORLET_FREQUENCIES,
    _interpolate_topomaps,
    _morlet_epoch_power,
    complex_phase_projection,
    policy_snapshot,
    welch_overlay,
)


def _minimal_spatial_topography_inputs(registry: dict) -> dict:
    component = np.ones((24, 2, 4, 16), dtype=float)
    component[:, 0] = 4.0
    component[:, 1] = 16.0
    return {
        "component_registry": registry,
        "run_component_channels_linear": {
            row["component_id"]: component * (index + 1)
            for index, row in enumerate(registry["components"])
        },
        "run_psd_linear_uv2_per_hz": np.ones(  # D-79: mains context from raw
            (24, 2, 4, 16, 1), dtype=float
        ),
        "frequency_hz": np.array([50.0], dtype=float),
    }


def _stub_topomap_interpolation(values: np.ndarray) -> dict:
    return {
        "grid": np.asarray(values, dtype="<f8")[:, :, None],
        "extent": np.array([-1.0, 1.0, -1.0, 1.0], dtype="<f8"),
        "mask": np.ones((16, 1), dtype="u1"),
        "grid_coordinates": np.zeros((2, 16, 1), dtype="<f8"),
        "sensor_coordinates": np.zeros((16, 2), dtype="<f8"),
    }


def _shared_wireless_alias(registry: dict) -> set[str]:
    """Components whose live-stream alias another component shares (read from the registry)."""

    by_alias: dict[float, set[str]] = {}
    for row in registry["components"]:
        by_alias.setdefault(round(float(row["aliases_hz"]["wireless"]), 6), set()).add(row["component_id"])
    return set().union(*(ids for ids in by_alias.values() if len(ids) > 1))


@pytest.mark.parametrize("record", ["nominal", "declared", "committed"])
def test_spatial_topography_covers_all_components_when_alias_is_shared(
    monkeypatch, tmp_path, record,
):
    # pm264 item 6: "declared" is the pinned pm262 placeholder record, where 80 Hz x 3 and
    # 120 Hz x 2 share one live alias exactly (238.974 Hz); a measured final record will almost
    # surely part them, so the shared-alias case keeps its record, and "committed" checks the
    # coverage at whatever record is committed (a shared alias there or not).
    if record == "declared":
        from tests.declared_nominal_helpers import PM262_PLACEHOLDER_RECORD_PATH
        from eeg.analysis import declared_rates as dr

        monkeypatch.setattr(dr, "RECORD_PATH", PM262_PLACEHOLDER_RECORD_PATH)
    # Fix lane (pm256 F): the original pins hold exactly with the declared record forced to the
    # nominal rates and factor 1 (the proof); at the placeholder declared rates of the "declared"
    # case the shared alias moves (90 Hz x 1 and 80 Hz x 2 part; 80 Hz x 3 and 120 Hz x 2 still
    # share one), so that case reads the shared alias from the registry. At the final declared
    # rates that pair parts too (0.005 Hz).
    if record == "nominal":
        from tests.declared_nominal_helpers import write_nominal_record
        from eeg.analysis import declared_rates as dr

        monkeypatch.setattr(dr, "RECORD_PATH", write_nominal_record(tmp_path))
    registry = build_component_registry()
    if record == "nominal":
        wireless_35_hz = {
            row["component_id"]
            for row in registry["components"]
            if np.isclose(float(row["aliases_hz"]["wireless"]), 35.0)
        }
        assert wireless_35_hz >= {"condition_90_h1", "condition_80_h2"}

        selected = next(
            row
            for row in registry["components"]
            if row["component_id"] == "condition_90_h1"
        )
        assert selected["physical_frequency_hz"] == 90
        assert selected["aliases_hz"] == {"wireless": 35.0, "sd": 90.0}
    elif record == "declared":
        assert _shared_wireless_alias(registry) >= {"condition_80_h3", "condition_120_h2"}

    monkeypatch.setattr(
        visualizations, "_interpolate_topomaps", _stub_topomap_interpolation
    )
    result = visualizations.spatial_topographies(
        _minimal_spatial_topography_inputs(registry)
    )

    assert result["component_registry_reference"] == "all_H1_H2_H3_components"
    assert result["grid"].shape[0] == 26
    active = [row for row in result["map_order"] if row["kind"] == "active_target_power"]
    assert len(active) == 24
    assert {row["component_id"] for row in active} == {
        row["component_id"] for row in registry["components"]
    }
    assert {row["stream"] for row in active} == {"wireless", "sd"}


def test_spatial_topography_persists_pooled_robust_stream_domains(
    monkeypatch,
):
    monkeypatch.setattr(
        visualizations, "_interpolate_topomaps", _stub_topomap_interpolation
    )
    registry = build_component_registry()
    result = visualizations.spatial_topographies(
        _minimal_spatial_topography_inputs(registry)
    )
    assert set(result["color_domains_db"]) == {
        "wireless_components", "sd_components", "mains_50_hz"
    }
    assert all(low <= high for low, high in result["color_domains_db"].values())


@pytest.mark.parametrize("record", ["nominal", "declared"])
def test_welch_overlay_aggregates_linear_power_before_db(monkeypatch, tmp_path, record):
    # Fix lane (pm256 F): the 35 Hz pin holds with the record forced to nominal (proof); at the
    # declared rates the 90 Hz marker sits at the registry's own live alias of 90 Hz x 1.
    if record == "nominal":
        from tests.declared_nominal_helpers import write_nominal_record
        from eeg.analysis import declared_rates as dr

        monkeypatch.setattr(dr, "RECORD_PATH", write_nominal_record(tmp_path))
    frequency = np.arange(501, dtype=float) * 0.25
    # Scientific order is SD, Wireless.  Run means are 2.5 and 25 in linear units.
    linear = np.empty((24, 2, 4, 16, 501), dtype=float)
    linear[:12, 0] = 1.0
    linear[12:, 0] = 4.0
    linear[:12, 1] = 10.0
    linear[12:, 1] = 40.0
    result = welch_overlay({
        "run_psd_linear_uv2_per_hz": linear,
        "frequency_hz": frequency,
        "component_registry": build_component_registry(),
    })
    assert result["power_db"].shape == (2, 4, 501)
    np.testing.assert_allclose(result["power_db"][0], 10.0 * np.log10(25.0))
    np.testing.assert_allclose(result["power_db"][1], 10.0 * np.log10(2.5))
    expected_alias = 35.0 if record == "nominal" else next(
        float(row["aliases_hz"]["wireless"]) for row in build_component_registry()["components"]
        if row["component_id"] == "condition_90_h1"
    )
    alias_markers = [
        row for row in result["markers_by_condition"]["90"]
        if np.isclose(row["wireless_alias_hz"], expected_alias)
    ]
    assert len(alias_markers) == 1
    assert result["mains_frequency_hz"] == 50.0


def test_topomap_interpolation_preserves_constant_field_and_geometry_symmetry():
    constant = np.full((1, 16), 7.25)
    result = _interpolate_topomaps(constant)
    inside = result["mask"].astype(bool)
    np.testing.assert_allclose(result["grid"][0][inside], 7.25, atol=1e-10)
    sensors = result["sensor_coordinates"]
    # Paired frontal and temporal coordinates retain the standard montage symmetry.
    np.testing.assert_allclose(sensors[0, 0], -sensors[1, 0], atol=0.01)
    assert sensors[7, 0] < 0 < sensors[11, 0]
    assert result["grid"].shape == (1, 64, 64)
    assert policy_snapshot()["topomap"]["color_domains_db"] == (
        "pooled_finite_q02_q98_per_stream_across_all_active_component_maps"
    )


def test_fixed_complex_projection_recovers_known_four_ms_phase_shift():
    sample_rate = 250.0
    time = np.arange(2000) / sample_rate
    reference = np.cos(2.0 * np.pi * 50.0 * time)
    shifted = np.cos(2.0 * np.pi * 50.0 * time + np.deg2rad(72.0))
    data = np.vstack([reference] * 8 + [shifted] * 8)
    coefficient = complex_phase_projection(data, sample_rate)
    relative = np.angle(np.mean(coefficient[8:]) / np.mean(coefficient[:8]))
    np.testing.assert_allclose(np.degrees(relative), 72.0, atol=0.15)


def test_fixed_complex_projection_zero_shift_is_zero():
    sample_rate = 125.0
    time = np.arange(1250) / sample_rate
    signal = np.cos(2.0 * np.pi * 50.0 * time)
    coefficient = complex_phase_projection(np.vstack([signal] * 16), sample_rate)
    relative = np.angle(coefficient / np.mean(coefficient[:8]))
    np.testing.assert_allclose(relative, 0.0, atol=1e-12)


def test_morlet_golden_shape_frequency_grid_and_known_energy_location():
    sample_rate = 125
    time = np.arange(1250) / sample_rate
    epoch = np.vstack([
        np.sin(2.0 * np.pi * 35.0 * time) for _ in range(16)
    ])
    power = _morlet_epoch_power(epoch, "wireless")
    assert power.shape == (56, 125)
    frequency = MORLET_FREQUENCIES["wireless"]
    target = int(np.flatnonzero(frequency == 35.0)[0])
    off = int(np.flatnonzero(frequency == 15.0)[0])
    assert np.mean(power[target, 20:-20]) > 100 * np.mean(power[off, 20:-20])
    policy = policy_snapshot()["morlet"]
    assert policy["separator_columns"] == 1
    assert policy["baseline"] is None
    assert policy["color_domain_db"] == (
        "pooled_finite_q02_q98_per_stream_across_averaged_and_stitched"
    )


def test_morlet_stitched_atlas_has_exact_23_nan_separator_columns(monkeypatch):
    monkeypatch.setattr(
        visualizations,
        "_continuous_processed_span",
        lambda verified, stream, pipeline: np.zeros((16, 1), dtype=float),
    )
    monkeypatch.setattr(
        visualizations,
        "slice_retained_epoch",
        lambda values, sample_rate, start, stop: np.zeros((16, sample_rate * 10), dtype=float),
    )
    monkeypatch.setattr(
        visualizations,
        "_morlet_epoch_power",
        lambda epoch, stream: np.ones((len(MORLET_FREQUENCIES[stream]), 2), dtype=float),
    )
    epochs = []
    for index in range(96):
        condition = (72, 80, 90, 120)[index % 4]
        epochs.append({
            "sequence_index": index,
            "condition_hz": condition,
            "live": {"offsets": [index, index + 1]},
            # D-96: B follow-on: the Morlet figure reads the D-96 count (fails closed).
            "sd": {"offsets": [index, index + 1], "sd_evaluability": "evaluable"},
        })
    run = {
        "epochs": epochs,
        "arrays": {
            "live_values_uv": np.zeros((96, 16)),
            "sd_values_uv": np.zeros((96, 16)),
        },
    }
    result = visualizations.morlet_power([run] * 24)
    assert result["color_domain_db"] == {"wireless": [0.0, 0.0], "sd": [0.0, 0.0]}
    for stream in ("wireless", "sd"):
        atlas = result["stitched_power_db"][stream]
        assert atlas.shape[-1] == 24 * 2 + 23
        separator_indices = np.arange(2, atlas.shape[-1], 3)
        assert len(separator_indices) == 23
        assert np.isnan(atlas[:, :, separator_indices]).all()
        assert np.isfinite(np.delete(atlas, separator_indices, axis=2)).all()


# --- R20: effect maps (refresh on minus the recording's own controls) --------


def _effect_inputs(registry: dict) -> dict:
    # Linear power rises 10x per condition index, so dB differences are exact.
    base = np.ones((24, 2, 4, 16), dtype=float)
    for condition_index in range(4):
        base[:, :, condition_index] = 10.0 ** condition_index
    return {
        "component_registry": registry,
        "run_component_channels_linear": {
            row["component_id"]: base.copy() for row in registry["components"]
        },
        "run_psd_linear_uv2_per_hz": np.ones((24, 2, 4, 16, 1)),
        "frequency_hz": np.array([50.0]),
    }


def test_effect_maps_are_active_minus_own_recording_controls(monkeypatch):
    from eeg.analysis.components import build_path_screened_control_registry
    from eeg.analysis.scientific_policy import CONDITIONS

    monkeypatch.setattr(
        visualizations, "_interpolate_topomaps", _stub_topomap_interpolation
    )
    registry = build_component_registry()
    path = build_path_screened_control_registry()
    result = visualizations.spatial_topographies(_effect_inputs(registry))
    order = result["effect_map_order"]
    assert len(order) == 24
    assert result["effect_channel_values_db"].shape == (24, 16)
    assert result["effect_grid"].shape[0] == 24
    # Existing power-map set is unchanged.
    assert result["grid"].shape[0] == 26
    by_id = {row["component_id"]: row for row in path["components"]}
    evaluated = unevaluable = 0
    for index, meta in enumerate(order):
        controls = by_id[meta["component_id"]]["by_recording"][meta["stream"]][
            "control_conditions_hz"
        ]
        assert meta["kind"] == "effect_refresh_minus_control"
        assert meta["control_conditions_hz"] == controls
        values = result["effect_channel_values_db"][index]
        if not controls:
            assert meta["status"] == "not_evaluable"
            assert np.all(np.isnan(values))
            assert np.all(np.isnan(result["effect_grid"][index]))
            unevaluable += 1
            continue
        assert meta["status"] == "evaluable"
        active = CONDITIONS.index(meta["active_condition_hz"])
        expected = 10.0 * active - np.mean(
            [10.0 * CONDITIONS.index(value) for value in controls]
        )
        np.testing.assert_allclose(values, expected)
        evaluated += 1
    assert evaluated > 0
    assert evaluated + unevaluable == 24
    low, high = result["effect_color_domain_db"]
    assert low == -high and high > 0


def test_effect_map_not_evaluable_when_no_collision_safe_control(monkeypatch):
    monkeypatch.setattr(
        visualizations, "_interpolate_topomaps", _stub_topomap_interpolation
    )
    registry = build_component_registry()
    path = build_path_screened_control_registry_stub(no_control="condition_90_h1")
    inputs = _effect_inputs(registry)
    inputs["path_screened_control_registry"] = path
    result = visualizations.spatial_topographies(inputs)
    flagged = [
        (i, m) for i, m in enumerate(result["effect_map_order"])
        if m["component_id"] == "condition_90_h1"
    ]
    assert flagged and all(m["status"] == "not_evaluable" for _, m in flagged)
    assert all(np.all(np.isnan(result["effect_channel_values_db"][i])) for i, _ in flagged)


def build_path_screened_control_registry_stub(no_control: str) -> dict:
    from eeg.analysis.components import build_path_screened_control_registry

    registry = copy.deepcopy(build_path_screened_control_registry())
    for row in registry["components"]:
        if row["component_id"] == no_control:
            for recording in row["by_recording"].values():
                recording["control_conditions_hz"] = []
    return registry
